"""脚本 17 ATC 功能初测专项优化测试：固件在线升级、一次动作信号判定、折叠 detail 与 LED 疲劳防限位。"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.protocols as protocols_module
from testsystem.carvera import parse_status
from testsystem.database import Database
from testsystem.protocols import ProtocolError, create_protocol

ROOT = Path(__file__).resolve().parent.parent


def _load_atc():
    spec = importlib.util.spec_from_file_location("update_a1s_atc_flow", ROOT / "data" / "update_a1s_atc_flow.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


atc = _load_atc()


@pytest.fixture()
def sim_proto():
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    yield p
    p.close()


def test_parse_status_ota_segment() -> None:
    st = parse_status("<Idle|MPos:0,0,0|OTA:2,45>")
    assert st["ota"] == {"state": 2, "progress": 45}


def test_signal_check_one_touch_sim_all_signals(sim_proto: protocols_module.CarveraProtocol) -> None:
    cases = [
        ("limits.cover", 1, 0, {}),
        ("probe.probe", 0, 1, {}),
        ("probe.calib", None, None, {}),
        ("misc.ext_in", None, None, {}),
        ("estop", 0, 1, {"check_halt": True}),
    ]
    for path, base, act, extra in cases:
        params: dict = {"path": path, "timeout_ms": 6000, "poll_ms": 30, "hold_ms": 100, "baseline_ms": 300, **extra}
        if base is not None:
            params["baseline"] = base
        if act is not None:
            params["active_value"] = act
        res = sim_proto.execute("signal_check", params)
        assert res["ok"] is True and res["triggered"] and res["released"], res
        assert "→" in res["summary"]
        assert sim_proto.execute("status", {})["state"] == "Idle"


def test_signal_check_catches_bad_sensors(sim_proto: protocols_module.CarveraProtocol) -> None:
    sim = sim_proto._io.device
    # 1) 不触发：一直停在基线
    r1 = sim_proto.execute("signal_check", {
        "path": "probe.probe", "baseline": 0, "active_value": 1, "timeout_ms": 2000, "poll_ms": 30, "sim_auto": False,
    })
    assert r1["ok"] is False and r1["stage"] == "trigger" and "未检测到稳定触发" in r1["reason"]

    # 2) 触发后粘连不复位：先给基线窗口留足时间，再变 1 且永不复位
    sim.schedule_signal("probe.probe", 0, 1, start_delay_s=0.8, hold_s=0.2, release=False)
    r2 = sim_proto.execute("signal_check", {
        "path": "probe.probe", "baseline": 0, "active_value": 1, "timeout_ms": 2600, "poll_ms": 30, "hold_ms": 100,
        "sim_auto": False,
    })
    assert r2["ok"] is False and r2["stage"] == "release" and "未在窗口内复位" in r2["reason"]

    # 3) 触发保持不住、反复掉回（接触抖动）：频繁在 0/1 间跳变
    sim.signal_overrides.clear()
    now = time.monotonic()
    sim.signal_overrides["probe.probe"] = 0
    for k in range(80):
        sim._signal_events.append((now + 0.5 + k * 0.04, "probe.probe", 1 if k % 2 == 0 else 0))
    r3 = sim_proto.execute("signal_check", {
        "path": "probe.probe", "baseline": 0, "active_value": 1, "timeout_ms": 3000, "poll_ms": 20, "hold_ms": 250,
        "max_trigger_drops": 5, "sim_auto": False,
    })
    assert r3["ok"] is False and "抖动" in r3["reason"] or "切换次数超标" in r3["reason"] or "未检测到稳定触发" in r3["reason"]


def test_firmware_upgrade_sim_skip_and_upgrade(sim_proto: protocols_module.CarveraProtocol) -> None:
    r_same = sim_proto.execute("firmware_upgrade", {"target_version": "0.0.13.0.0.9"})
    assert r_same["ok"] is True and r_same["upgraded"] is False
    sim_proto._io.device.version = "1.0.7.0.1.4"
    r_up = sim_proto.execute("firmware_upgrade", {"target_version": "0.0.13.0.0.9"})
    assert r_up["ok"] is True and r_up["upgraded"] is True and r_up["after_version"] == "0.0.13.0.0.9"
    r_fail = sim_proto.execute("firmware_upgrade", {"target_version": "9.9.9", "simulate_fail": True})
    assert r_fail["ok"] is False


def test_firmware_upgrade_real_flow_tolerates_reboot_disconnect(monkeypatch, tmp_path: Path) -> None:
    pkg = tmp_path / "pkg.bin"
    pkg.write_bytes(b"\xee\x73\x51\x4d" + bytes([2, 0x20, 3, 0]) + b"\x00" * 4096)
    p = create_protocol("carvera", {"transport": "usb", "timeout_ms": 1000})
    monkeypatch.setattr(p, "connect", lambda: None)
    monkeypatch.setattr(protocols_module.time, "sleep", lambda s: None)

    uploads: list[dict] = []
    monkeypatch.setattr(p, "_upload_file", lambda params, t: uploads.append(params) or {"ok": True})

    current_ver = {"v": "1.0.7.0.1.4"}
    monkeypatch.setattr(p, "request", lambda data, encoding=None, timeout_ms=1000, options=None: f"version = {current_ver['v']}")

    script = [
        (0, 0), (1, 15), (1, 40), None, None,  # ESP32 刷写 → USB 断线
        (1, 100), (4, 100), (2, 20), (2, 80), None, None, (2, 100), (0, 100),
    ]
    calls = {"n": 0, "upgrade_sent": 0, "version_hits": 0}

    def fake_request(data, encoding=None, timeout_ms=1000, include_info=False, *, drain=True):
        cmd = str(data).strip()
        if cmd == "upgrade":
            calls["upgrade_sent"] += 1
            return "ok"
        item = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        if item is None:
            raise ProtocolError(p.TIMEOUT_MESSAGE)
        state, prog = item
        if state == 0 and calls["n"] > 7:
            current_ver["v"] = "0.0.13.0.0.9"
        return {"state": "Idle", "ota": {"state": state, "progress": prog}}

    monkeypatch.setattr(p, "_request", fake_request)
    orig_exec = p._execute

    def wrapped_exec(operation, params):
        if operation == "version":
            calls["version_hits"] += 1
        return orig_exec(operation, params)

    monkeypatch.setattr(p, "_execute", wrapped_exec)
    res = p._firmware_upgrade({"target_version": "0.0.13.0.0.9", "package_path": str(pkg), "timeout_ms": 120000})
    assert res["ok"] is True and res["after_version"] == "0.0.13.0.0.9" and res["before_version"] == "1.0.7.0.1.4", res
    assert len(uploads) == 1 and uploads[0]["path"] == "/sd/firmware.bin"
    assert calls["upgrade_sent"] == 1


def test_monitor_motion_catches_alarm_reason_and_stops_cleanly(sim_proto: protocols_module.CarveraProtocol) -> None:
    sim = sim_proto._io.device
    sim.state = "Run"
    ok_res = sim_proto.execute("monitor_motion", {
        "duration_ms": 120000, "sim_duration_ms": 500, "poll_ms": 100, "sample_every_ms": 150,
    })
    assert ok_res["ok"] is True and ok_res["final_state"] == "Idle" and sim.checkled is False

    sim.state = "Alarm"
    sim.halt_reason = 11
    bad = sim_proto.execute("monitor_motion", {"duration_ms": 120000, "poll_ms": 100})
    assert bad["ok"] is False and bad["halt_reason"] == 11 and "H=11" in bad["reason"] and "舱盖" in bad["halt_text"]


def test_patch_atc_structure_and_prompt_rules() -> None:
    fixture = {
        "name": "Makera A1S ATC机型功能初测", "product_model": "MAKERA_A1S", "station_code": "001",
        "steps": [
            {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "timeout_ms": 120000, "actions": [{"type": "confirm", "message": "原提示：请按一下再点继续"}]}
            for sid in (
                "mk1_fw_upgrade", "mk1_signal_cover", "mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop",
                "mk2_wp_wireless_signal", "mk2_ext_in", "mk2_led_fatigue",
            )
        ] + [
            {"type": "test", "id": "mk2_wp_repair", "name": "复配", "protocol": "carvera", "disabled": True,
             "actions": [{"type": "confirm", "message": "用户禁用的原提示保持不动"}]},
        ],
    }
    out = atc.patch_atc_flow(fixture)
    by = {s["id"]: s for s in out["steps"]}
    fw = by["mk1_fw_upgrade"]["actions"]
    assert any(a.get("operation") == "firmware_upgrade" for a in fw if a.get("type") == "execute")
    assert not any(a.get("type") == "confirm" for a in fw)
    for sid in ("mk1_signal_cover", "mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop", "mk2_wp_wireless_signal", "mk2_ext_in"):
        acts = by[sid]["actions"]
        assert sum(1 for a in acts if a["type"] == "confirm") == 1
        sc = next(a for a in acts if a.get("operation") == "signal_check")
        assert sc is not None
    ft = by["mk2_led_fatigue"]["actions"]
    ops = [a.get("operation") for a in ft if a.get("type") == "execute"]
    assert "home" in ops and "play" in ops and "monitor_motion" in ops and "config_get" in ops
    play = next(a for a in ft if a.get("operation") == "play")
    assert play["params"]["local_path"].endswith("led-fatigue-test-a1s.nc")
    assert by["mk2_wp_repair"]["actions"][0]["message"] == "用户禁用的原提示保持不动"


def test_interaction_detail_reaches_modal(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path / "detail.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "simulator", "timeout_ms": 2000}),),
    )
    flow = {
        "schema_version": 1, "name": "detail折叠测试", "product_model": "MAKERA_A1S",
        "variables": {},
        "steps": [{
            "type": "test", "id": "s1", "name": "确认", "protocol": "carvera", "timeout_ms": 30000,
            "actions": [{"type": "confirm", "message": "一句话操作指令", "detail": "这是默认折叠的详细原理解释"}],
        }],
    }
    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200
    created = client.post("/api/scripts", json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "DETAIL001", "script_id": sid})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": "DETAIL001", "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    detail_seen = None
    for _ in range(60):
        run = client.get(f"/api/test-runs/{run_id}").json()
        popups = run.get("interactions") or []
        if popups:
            detail_seen = popups[0].get("detail")
            client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popups[0]["id"], "action": "confirm", "value": None},
            )
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    run = client.get(f"/api/test-runs/{run_id}").json()
    assert run["status"] == "PASS", run.get("message")
    assert detail_seen == "这是默认折叠的详细原理解释"


@pytest.fixture()
def atc_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "atc-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC", "sn": "A1SA012601R0100017",
            "version": "1.0.7.0.1.4", "probe_pair_delay_s": 0.15, "atc_script_delay_s": 0.02,
            "probe_signal_cycle_s": 0.3, "probe_voltage": 4.13,
        }),),
    )
    database.save_setting("report_save_dir", "")
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.02)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s) / 100.0, 0.005), 0.3)))

    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200
    yield client, database
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def test_patched_steps_end_to_end_on_simulator(atc_sim_client, monkeypatch) -> None:
    client, database = atc_sim_client
    import sqlite3
    real_db = sqlite3.connect(str(ROOT / "src" / "data" / "testsystem.db"))
    row = real_db.execute("SELECT definition_json FROM scripts WHERE id = 17").fetchone()
    real_db.close()
    if row is None:
        # 本机运行库按裁决不入 CI：检出的旧快照里还没有脚本 17（ATC 流程只在本机库），跳过
        pytest.skip("本机运行库没有脚本 17（ATC 初测流程只在本机库，运行时数据不入 CI）")
    patched = atc.patch_atc_flow(json.loads(row[0]))
    run_ids = {
        "mk1_fw_upgrade", "mk1_signal_cover", "mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop",
        "mk2_wp_wireless_signal", "mk2_ext_in", "mk2_wp_pair", "mk2_led_check", "mk2_led_fatigue",
    }
    # LED 疲劳的 2 分钟观测在仿真下缩短（保留 require_running 与停机流程真实逻辑）
    by_id = {s["id"]: s for s in patched["steps"]}
    for a in by_id["mk2_led_fatigue"]["actions"]:
        if a.get("operation") == "monitor_motion":
            a["params"]["sim_duration_ms"] = 700
    selected = [s for s in patched["steps"] if s.get("id") in run_ids and not s.get("disabled")]
    created = client.post("/api/scripts", json={"definition": {
        "schema_version": 1, "name": "ATC专项仿真", "product_model": "MAKERA_A1S", "steps": selected,
    }})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "A1SA012601R0100017", "script_id": sid})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": "A1SA012601R0100017", "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    answered: set[str] = set()
    orig_sleep = time.sleep
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] == "confirm":
                action, value = "confirm", None
            elif popup.get("input_mode") == "text" or popup.get("variable") == "wp_sn":
                action, value = "input", "WP10112601P03157"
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
        orig_sleep(0.05)

    run = client.get(f"/api/test-runs/{run_id}").json()
    failed = [(i["name"], i.get("message"), i.get("prints")) for i in run.get("items") or [] if i.get("status") not in ("PASS", "SKIP")]
    assert run["status"] == "PASS", f"仿真端到端失败：{json.dumps(failed, ensure_ascii=False)[:2000]}"
