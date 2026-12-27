"""脚本 23 生成 JSON（build_a1s_script23_json.py）的编译、规则与仿真端到端验证。"""
from __future__ import annotations

import importlib.util
import json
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
SEED_DB = ROOT / "src" / "data" / "testsystem.db"
TF_ZIP = ROOT / "src" / "data" / "tfcard" / "A1SATC-TFcard-v0.0.14.0.0.10.zip"
FW_BLOB = ROOT / "src" / "data" / "firmware" / "blobs" / "d06f158ce49bedd4d4c887256be26b0338e4ae7e41f73d472a0c0d448377613a.bin"


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_a1s_script23_json", ROOT / "data" / "build_a1s_script23_json.py")
    m = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(m)
    return m


builder = _load_builder()


@pytest.fixture(scope="module")
def v3_json(tmp_path_factory):
    """用仓库种子库里的脚本 23 底稿 + 随库 TFcard zip / 固件 blob 现场生成，不依赖 D:\\烧录器 本地目录。"""
    source = tmp_path_factory.mktemp("tfcard_a1satc")
    with zipfile.ZipFile(TF_ZIP) as bundle:
        for info in bundle.infolist():
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise AssertionError(f"TFcard zip 含非法路径：{info.filename}")
            bundle.extract(info, source)
    old_root, old_pkg = builder.sd_flow.TF_SOURCE_ROOT, builder.sd_flow.FW_LOCAL_PKG
    builder.sd_flow.TF_SOURCE_ROOT = source
    builder.sd_flow.FW_LOCAL_PKG = str(FW_BLOB)
    try:
        conn = sqlite3.connect(f"file:{SEED_DB}?mode=ro&immutable=1", uri=True)
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
        conn.close()
        assert row is not None, "种子库里没有 scripts.id=23"
        patched = builder.build_definition(json.loads(row[0]))
        compiled = builder.ref.compile_for_db(str(SEED_DB), patched)
    finally:
        builder.sd_flow.TF_SOURCE_ROOT, builder.sd_flow.FW_LOCAL_PKG = old_root, old_pkg
    out = tmp_path_factory.mktemp("script23_v3") / "script23.json"
    out.write_text(json.dumps(compiled, ensure_ascii=False), encoding="utf-8")
    return json.loads(out.read_text(encoding="utf-8"))


def test_generated_json_importable_and_rules(v3_json) -> None:
    d = v3_json
    assert isinstance(d.get("steps"), list) and d["name"] == "Makera A1S ATC机型整机功能初测"
    from testsystem.compiler import compile_script
    compile_script(d)
    assert "machine_code7" not in json.dumps(d, ensure_ascii=False)

    by = {s["id"]: s for s in d["steps"]}
    # 第一个夹刀项去掉 M490.1
    tc_blob = json.dumps(by["mk2_tool_clamp"], ensure_ascii=False)
    assert all(not str(a.get("params", {}).get("command", "")).startswith("M490.1") for a in by["mk2_tool_clamp"]["actions"] if a["type"] in ("raw", "send")) and "mk2_tool_clamp_clamp_in" not in tc_blob
    assert any(a.get("operation") == "set_tool_number" and a.get("params", {}).get("tool") == 1 for a in by["mk2_tool_clamp"]["actions"])
    # 激光两项不强写刀号
    for sid in ("mk4_laser_mode", "mk4_laser_visual"):
        assert all(a.get("operation") != "set_tool_number" for a in by[sid]["actions"])

    # 信号参数与提示
    for s in d["steps"]:
        for i, a in enumerate(s.get("actions") or []):
            if a.get("operation") == "signal_check":
                p = a["params"]
                assert p["poll_ms"] == 20 and p["hold_ms"] == 30 and p["release_hold_ms"] == 80
                assert p["max_trigger_drops"] == 50 and p["max_transitions"] == 200
                prev_confirm = next(x for x in reversed(s["actions"][:i]) if x["type"] == "confirm")
                assert "保持约1秒" in prev_confirm["message"] and len(prev_confirm["message"]) <= 65

    # 所有启用项提示精简规则
    for s in d["steps"]:
        if s.get("disabled"):
            continue
        for a in s.get("actions") or []:
            if a.get("type") in ("confirm", "input"):
                msg = str(a.get("message") or "")
                assert 0 < len(msg) <= 65, (s["id"], msg)
                if a.get("input_mode") == "yes_no":
                    assert msg.endswith(("？", "?")), (s["id"], msg)

    # 机器名与探针无 set_machine_name / probe_alloc
    assert all(a.get("operation") != "set_machine_name" for s in d["steps"] for a in s.get("actions") or [])
    assert all(a.get("type") != "probe_alloc" for s in d["steps"] for a in s.get("actions") or [])


@pytest.fixture()
def v3_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "v3-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC",
            "sn": "A1SA012601R0100017", "version": "0.0.14.0.0.10",
            "latency_ms": 0, "atc_script_delay_s": 0.02, "probe_address_delay_s": 0.02,
            "cover": 1, "probe_signal_cycle_s": 0.3,
        }),),
    )
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.01)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s), 0.0), 0.02)))

    devices = []
    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        devices.append(self)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield client, devices
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def _run_steps(client: TestClient, steps: list[dict]) -> dict:
    flow = {"schema_version": 2, "name": "JSON局部仿真", "product_model": "05-MA_A1S", "variables": {}, "steps": steps}
    created = client.post("/api/scripts", json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    sn = "A1SA012601R0100017"
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": sid})
    assert scan.status_code == 200, scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            kind = popup["kind"]
            if kind == "retry_ask":
                action, value = "skip", None
            elif kind == "confirm":
                action, value = "confirm", None
            elif popup.get("input_mode") == "yes_no":
                action, value = "input", 1
            else:
                action, value = "input", 10017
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


def test_v3_key_steps_sim_end_to_end(v3_sim_client, v3_json) -> None:
    client, devices = v3_sim_client
    d = v3_json
    by = {s["id"]: s for s in d["steps"]}

    # 1. 手动装夹核验项（不含 M490.1）
    run1 = _run_steps(client, [by["mk2_tool_clamp"]])
    assert run1["status"] == "PASS", [(i["name"], i.get("message")) for i in run1["items"]]

    # 2. 信号防漏检参数仿真（上盖信号）
    run2 = _run_steps(client, [by["mk1_signal_cover"]])
    assert run2["status"] == "PASS", [(i["name"], i.get("message")) for i in run2["items"]]

    # 3. 探针 6 位去零 -> 10017 写入与回读
    run3 = _run_steps(client, [by["mk2_wp_address"]])
    assert run3["status"] == "PASS", [(i["name"], i.get("message"), i.get("prints")) for i in run3["items"]]
    assert any(dev.probe_address == 10017 for dev in devices), [dev.probe_address for dev in devices]

    # 4. 6 位机器名 config_set/config_get 前缀段 + 机型与SN（machine_code6）
    mn = dict(by["mk4_machine_name"])
    actions = []
    for a in mn["actions"]:
        if a.get("operation") == "softap_refresh":
            break
        actions.append(a)
    mn["actions"] = actions
    run4 = _run_steps(client, [by["mk4_model_info"], mn])
    assert run4["status"] == "PASS", [(i["name"], i.get("message"), i.get("prints")) for i in run4["items"]]
    assert any(dev.config_store.get("wifi.machine_name") == "Makera-A1SATC-100017" for dev in devices)
