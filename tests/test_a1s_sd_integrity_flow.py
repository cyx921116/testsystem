"""纯流程 SD 卡完整性核对与按需补传（update_a1s_sd_integrity_flow.py）测试。"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CarveraDeviceSim
from testsystem.database import Database

ROOT = Path(__file__).resolve().parents[1]
TF_ZIP = ROOT / "src" / "data" / "tfcard" / "A1SATC-TFcard-v0.0.14.0.0.10.zip"
FW_BLOB = ROOT / "src" / "data" / "firmware" / "blobs" / "d06f158ce49bedd4d4c887256be26b0338e4ae7e41f73d472a0c0d448377613a.bin"


def _load_mod():
    spec = importlib.util.spec_from_file_location(
        "update_a1s_sd_integrity_flow", ROOT / "data" / "update_a1s_sd_integrity_flow.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sd_mod = _load_mod()


@pytest.fixture(autouse=True)
def _repo_sd_sources(tmp_path_factory, monkeypatch):
    """SD 源目录用仓库自带的 TFcard zip 解压出来（与 D:/烧录器 里的 TFcard/A1SATC 逐字节一致），
    CI 和没同步烧录器目录的电脑上都能跑；固件包路径指向仓库里的 blob。"""
    source = tmp_path_factory.mktemp("tfcard_a1satc")
    with zipfile.ZipFile(TF_ZIP) as bundle:
        for info in bundle.infolist():
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise AssertionError(f"TFcard zip 含非法路径：{info.filename}")
            bundle.extract(info, source)
    monkeypatch.setattr(sd_mod, "TF_SOURCE_ROOT", source)
    monkeypatch.setattr(sd_mod, "FW_LOCAL_PKG", str(FW_BLOB))
    return source


def _script23_def() -> dict:
    db_path = ROOT / "src" / "data" / "testsystem.db"
    if not db_path.is_file():
        pytest.skip("本机运行库不存在")
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    conn.close()
    if row is None:
        pytest.skip("本机运行库没有脚本 23")
    return json.loads(row[0])


def test_patch_flow_structure_and_compile() -> None:
    patched = sd_mod.patch_flow(_script23_def())
    ids = [s["id"] for s in patched["steps"]]
    names = [s["name"] for s in patched["steps"]]
    assert len(ids) == len(set(ids)), "步骤 id 重复"
    assert len(names) == len(set(names)), "步骤 name 重复（生产页按 name 匹配行）"

    assert ids[:5] == [
        "mk1_precheck", "mk1_fw_precheck", "mk1_fw_upgrade", "mk1_fw_verify", "mk1_sd_dirs",
    ]
    check_ids = [i for i in ids if str(i).startswith("mk1_sd_check_")]
    assert len(check_ids) >= 5
    reload_idx = ids.index("mk1_sd_reload")
    sn_idx = ids.index("mk1_sn_write")
    # 新版已由自动判刀条件分支取代手动夹刀。校验整块插入位置，不依赖后续刀具步骤的名字。
    original = _script23_def()["steps"]
    anchor = next(s["id"] for s in original[1:] if s["id"] not in {
        "mk1_fw_precheck", "mk1_fw_upgrade", "mk1_fw_verify", "mk1_sn_write", "mk1_sd_dirs", "mk1_sd_reload",
    } and not s["id"].startswith("mk1_sd_check_"))
    after_block = ids.index(anchor)
    assert after_block == sn_idx + 1
    assert ids[ids.index("mk1_sd_check_01"):reload_idx] == check_ids
    assert reload_idx < sn_idx < after_block

    own_steps = [s for s in patched["steps"] if s["id"] != "mk1_precheck" and ids.index(s["id"]) < after_block]
    for s in own_steps:
        assert s["type"] == "test"
        assert len(s["actions"]) <= 50, (s["id"], len(s["actions"]))
        for a in s["actions"]:
            assert a["type"] not in ("confirm", "input")

    from testsystem.compiler import compile_script
    compiled = compile_script(patched)
    assert len(compiled["steps"]) == len(patched["steps"])


@pytest.fixture()
def sd_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "sd-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC",
            "sn": "A1SA012601R0100017", "version": sd_mod.FW_TARGET_VERSION,
            "latency_ms": 0, "atc_script_delay_s": 0.01,
        }),),
    )
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.005)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s), 0.0), 0.01)))

    state: dict = {"seed": None, "devices": []}
    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        if state["seed"] is not None:
            self.files = dict(state["seed"])
            self.md5_store.clear()
        state["devices"].append(self)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)

    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200
    yield client, state

    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def _run_sd_block(client: TestClient, steps: list[dict], run_sn: str = "A1SA012601R0100017") -> dict:
    flow = {"schema_version": 2, "name": "SD完整性仿真", "product_model": "05-MA_A1S", "variables": {}, "steps": steps}
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_sd_integrity_flow"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": run_sn, "script_id": sid})
    assert scan.status_code == 200 and scan.json().get("can_start", True), scan.text
    started = client.post("/api/test-runs", json={"sn": run_sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] == "retry_ask":
                action, value = "skip", None
            elif popup["kind"] == "confirm":
                action, value = "confirm", None
            else:
                action, value = "input", 1
            resp = client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popup["id"], "action": action, "value": value},
            )
            if resp.status_code in (200, 409):
                answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    return client.get(f"/api/test-runs/{run_id}").json()


def _sd_block_steps() -> list[dict]:
    patched = sd_mod.patch_flow(_script23_def())
    by_id = {s["id"]: s for s in patched["steps"]}
    picked = [by_id["mk1_sd_dirs"]]
    picked += [s for s in patched["steps"] if str(s["id"]).startswith("mk1_sd_check_")]
    return picked


def _official_sd_files() -> dict[str, bytes]:
    out = {}
    for m in sd_mod.collect_manifest():
        out[m["remote_path"]] = Path(m["local_path"]).read_bytes()
    return out


def _skip_counts(run: dict) -> tuple[int, int]:
    skip_true = skip_false = 0
    for item in run.get("items") or []:
        for p in item.get("prints") or []:
            if p.get("label") == "文件MD5核对与补传明细":
                val = str(p.get("value") or "")
                skip_true += val.count("skipped=True")
                skip_false += val.count("skipped=False")
    return skip_true, skip_false


def test_sd_block_complete_sd_skips_all_uploads(sd_sim_client) -> None:
    client, state = sd_sim_client
    official = _official_sd_files()
    assert len(official) == 30
    state["seed"] = dict(official)
    run = _run_sd_block(client, _sd_block_steps())
    failed = [(i["name"], i.get("message")) for i in run["items"] if i["status"] != "PASS"]
    assert run["status"] == "PASS" and not failed, failed
    assert _skip_counts(run) == (30, 0)
    dev_files = state["devices"][0].files
    for path, content in official.items():
        assert dev_files.get(path) == content


def test_sd_block_missing_and_corrupt_only_uploads_needed(sd_sim_client) -> None:
    client, state = sd_sim_client
    official = _official_sd_files()
    paths = sorted(official)
    seed = {p: content for p, content in official.items()}
    missing_paths = set(paths[3:8])
    for p in missing_paths:
        del seed[p]
    corrupt_paths = set(paths[10:12])
    for p in corrupt_paths:
        seed[p] = bytes([b ^ 0xFF for b in seed[p]])
    state["seed"] = seed

    run = _run_sd_block(client, _sd_block_steps())
    failed = [(i["name"], i.get("message")) for i in run["items"] if i["status"] != "PASS"]
    assert run["status"] == "PASS" and not failed, failed
    assert _skip_counts(run) == (23, 7)
    dev_files = state["devices"][0].files
    for path, content in official.items():
        assert dev_files.get(path) == content, path


def test_update_database_idempotent_and_backup(tmp_path: Path) -> None:
    src_db = ROOT / "src" / "data" / "testsystem.db"
    if not src_db.is_file():
        pytest.skip("本机运行库不存在")
    tmp_db = tmp_path / "testsystem.db"
    shutil.copy2(src_db, tmp_db)
    dry = sd_mod.update_database(str(tmp_db), 23, dry_run=True)
    assert dry["dry_run"] is True
    info = sd_mod.update_database(str(tmp_db), 23)
    assert Path(info["backup"]).is_file()
    info2 = sd_mod.update_database(str(tmp_db), 23)
    conn = sqlite3.connect(str(tmp_db))
    ver, cnt, raw = conn.execute("SELECT version, step_count, definition_json FROM scripts WHERE id = 23").fetchone()
    conn.close()
    d = json.loads(raw)
    assert cnt == len(d["steps"]) == info2["new_step_count"]
    assert ver == info["new_version"] + 1
    ids = [s["id"] for s in d["steps"]]
    assert len(ids) == len(set(ids)) and ids.count("mk1_sn_write") == 1
