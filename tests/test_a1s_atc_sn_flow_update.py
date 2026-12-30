"""脚本 23 新增「SN 写入与读取校验」（write_sn 操作、仿真器 sn-set 与流程原地更新）测试。

流程定义取自种子库（src/data/testsystem.db）里的脚本 23；种子库较旧、还没有这条流程时跳过。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import carvera as carvera_sim
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.protocols import CarveraProtocol

import importlib.util

ROOT = Path(__file__).resolve().parents[1]


def _load_update_module():
    spec = importlib.util.spec_from_file_location("update_a1s_atc_sn_flow", ROOT / "data" / "update_a1s_atc_sn_flow.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sn_mod = _load_update_module()


def _make_protocol(sn_seed: str = "") -> CarveraProtocol:
    return CarveraProtocol({"transport": "simulator", "timeout_ms": 2000, "model": "A1SATC", "sn": sn_seed})


def test_simulator_sn_get_and_sn_set_rules() -> None:
    device = carvera_sim.CarveraDeviceSim({"sn": ""})
    frames = device._handle_multi("sn-get")
    assert len(frames) == 1 and frames[0].text == "sn = null"
    assert device._run_command("sn-set") == "The command format is invalid"
    assert device._run_command("sn-set " + "A" * 33) == "Invalid len"
    assert device._run_command("sn-set 序列号001") == "There are some illegal characters in the sn"
    assert device._run_command("sn-set A1SA012601R0100017") == "Success:sn = A1SA012601R0100017"
    assert device._run_command("sn-get") == "sn = A1SA012601R0100017"
    assert device._run_command("sn-set A1SA012601R0199999") == "The value of sn cannot be changed"
    assert device.sn == "A1SA012601R0100017"


def test_write_sn_operation_fresh_write_and_retest() -> None:
    p = _make_protocol("")
    r1 = p.execute("write_sn", {"sn": "A1SA012601R0100017"})
    assert r1["ok"] is True and r1["wrote"] is True
    assert r1["before"] == "" and r1["after"] == "A1SA012601R0100017"
    assert "Success:sn = A1SA012601R0100017" in r1["write_response"]

    r2 = p.execute("write_sn", {"sn": "A1SA012601R0100017"})
    assert r2["ok"] is True and r2["wrote"] is False
    assert "复测免重写" in r2["summary"]

    r3 = p.execute("write_sn", {"sn": "A1SA012601R0100999"})
    assert r3["ok"] is False and r3["wrote"] is False
    assert r3["after"] == "A1SA012601R0100017"
    assert "不可更改" in r3["summary"]


@pytest.mark.parametrize("bad_sn", ["", "   ", "A1S 0001", "SN中文测试001", "A" * 33])
def test_write_sn_operation_rejects_invalid_target(bad_sn: str) -> None:
    p = _make_protocol("")
    r = p.execute("write_sn", {"sn": bad_sn})
    assert r["ok"] is False and r["wrote"] is False
    assert p.execute("sn", {}) == "null"


def _script23_definition() -> dict:
    """只读取种子库里脚本 23 的定义。

    以 immutable 方式打开：不在 src/data 下留 -wal/-shm 附属文件（只读连接关掉时不会自己清）。
    """
    db_path = ROOT / "src" / "data" / "testsystem.db"
    if not db_path.is_file():
        pytest.skip("种子库不存在")
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    finally:
        conn.close()
    if row is None:
        pytest.skip("种子库没有脚本 23")
    return json.loads(row[0])


def test_patch_sn_flow_inserts_after_upgrade_and_idempotent() -> None:
    raw = _script23_definition()
    patched = sn_mod.patch_sn_flow(raw)
    ids = [s["id"] for s in patched["steps"]]
    idx = ids.index("mk1_sn_write")
    assert ids[idx - 1] == sn_mod.AFTER_STEP_ID
    raw_ids = [s["id"] for s in raw["steps"]]
    expected_count = len(raw_ids) if "mk1_sn_write" in raw_ids else len(raw_ids) + 1
    assert len(patched["steps"]) == expected_count
    fw_step = patched["steps"][idx - 1]
    fw_ops = [a.get("operation") for a in fw_step["actions"] if a["type"] == "execute"]
    assert "upload_tfcard_bundle" in fw_ops
    up = next(a for a in fw_step["actions"] if a.get("operation") == "firmware_upgrade")
    assert up["params"]["target_version"] == "0.0.14.0.0.10"
    assert up["params"]["firmware"] == "firmware-v0.0.14.0.0.10.bin@0.0.14.0.0.10"
    step = patched["steps"][idx]
    assert step["name"] == "SN 写入与读取校验" and not step.get("disabled")
    assert not [a for a in step["actions"] if a["type"] in ("confirm", "input")]

    again = sn_mod.patch_sn_flow(patched)
    assert [s["id"] for s in again["steps"]] == ids
    assert compile_script(again) is not None


def test_update_database_writes_backup_and_version(tmp_path: Path) -> None:
    src_db = ROOT / "src" / "data" / "testsystem.db"
    if not src_db.is_file():
        pytest.skip("种子库不存在")
    tmp_db = tmp_path / "testsystem.db"
    shutil.copy2(src_db, tmp_db)
    conn = sqlite3.connect(str(tmp_db))
    row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    seed_def = json.loads(row[0])
    seed_def["steps"] = [s for s in seed_def["steps"] if s["id"] != "mk1_sn_write"]
    seed_ver = 13
    conn.execute(
        "UPDATE scripts SET version = ?, step_count = ?, definition_json = ? WHERE id = 23",
        (seed_ver, len(seed_def["steps"]), json.dumps(seed_def, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()

    dry = sn_mod.update_database(str(tmp_db), 23, dry_run=True)
    assert dry["dry_run"] is True and dry["old_step_count"] == len(seed_def["steps"])
    assert dry["new_step_count"] == len(seed_def["steps"]) + 1
    backups_dir = tmp_path / "backups"
    assert not (backups_dir.exists() and list(backups_dir.glob("*.json")))

    info = sn_mod.update_database(str(tmp_db), 23)
    conn = sqlite3.connect(str(tmp_db))
    row = conn.execute("SELECT version, step_count, definition_json FROM scripts WHERE id = 23").fetchone()
    conn.close()
    assert row[0] == seed_ver + 1
    assert row[1] == dry["new_step_count"] and len(json.loads(row[2])["steps"]) == row[1]
    assert Path(info["backup"]).is_file()
    backup_def = json.loads(Path(info["backup"]).read_text(encoding="utf-8"))["definition"]
    assert all(s["id"] != "mk1_sn_write" for s in backup_def["steps"])

    info2 = sn_mod.update_database(str(tmp_db), 23)
    assert info2["replaced_existing"] is True
    assert info2["new_step_count"] == info["new_step_count"]


@pytest.fixture()
def sn_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "sn-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.02)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s) / 100.0, 0.005), 0.05)))

    def make_client(sim_sn: str) -> TestClient:
        database.execute(
            "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
            (json.dumps({"transport": "simulator", "timeout_ms": 4000, "model": "A1SATC", "sn": sim_sn}),),
        )
        client = TestClient(app_module.app)
        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert login.status_code == 200
        return client

    yield database, make_client

    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def _run_single_sn_step(client: TestClient, step: dict, run_sn: str) -> dict:
    flow = {"schema_version": 2, "name": "SN项仿真", "product_model": "05-MA_A1S", "variables": {}, "steps": [step]}
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_sn_flow_update"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": run_sn, "script_id": sid})
    assert scan.status_code == 200 and scan.json().get("can_start", True), scan.text
    started = client.post("/api/test-runs", json={"sn": run_sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    deadline = time.monotonic() + 30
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


def test_sn_step_end_to_end_sim_fresh_and_retest(sn_sim_client) -> None:
    _, make_client = sn_sim_client
    step = sn_mod.build_sn_step()
    target_sn = "A1SA012601R0100017"

    run1 = _run_single_sn_step(make_client(""), step, target_sn)
    assert run1["status"] == "PASS", run1
    item1 = run1["items"][0]
    prints1 = {p.get("label"): str(p.get("value")) for p in (item1.get("prints") or [])}
    assert target_sn in prints1.get("机器SN回读留痕", "")

    run2 = _run_single_sn_step(make_client(target_sn), step, target_sn)
    assert run2["status"] == "PASS", run2
    prints2 = {p.get("label"): str(p.get("value")) for p in (run2["items"][0].get("prints") or [])}
    assert "复测免重写" in prints2.get("SN写入与回读结果", "")


def test_sn_step_end_to_end_sim_conflict_fails_and_keeps_original(sn_sim_client) -> None:
    _, make_client = sn_sim_client
    original_sn = "A1SA012601R0100017"
    client = make_client(original_sn)
    run = _run_single_sn_step(client, sn_mod.build_sn_step(), "A1SA012601R0199999")
    assert run["status"] == "FAIL", run
    item = run["items"][0]
    assert item["status"] == "FAIL"
    prints = {p.get("label"): str(p.get("value")) for p in (item.get("prints") or [])}
    assert original_sn in prints.get("机器SN回读留痕", "")
    assert "不可更改" in prints.get("SN写入与回读结果", "")
