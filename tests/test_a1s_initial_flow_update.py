"""Makera A1S 功能初测流程更新（data/update_a1s_initial_flow.py）与相关仿真行为的测试。"""
from __future__ import annotations

import copy
import importlib.util
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import executor as executor_module
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.protocols import create_protocol

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "data" / "update_a1s_initial_flow.py"
NC_GEN_PATH = ROOT / "data" / "carvera_a1s_nc_files.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = _load_module("update_a1s_initial_flow", UPDATER_PATH)
nc_gen = _load_module("carvera_a1s_nc_files", NC_GEN_PATH)

TARGET_IDS = [
    "mk1_probe_install", "mk2_tool_loose", "mk2_tool_clamp", "mk2_wp_address", "mk2_wp_pair",
    "mk2_wp_voltage", "mk2_spindle_tool", "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual", "mk2_ext_in",
    "mk4_camera_calib", "mk2_led_tool", "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
]


def _fixture_flow() -> dict:
    steps = []
    for index, sid in enumerate(TARGET_IDS):
        if sid == "mk2_wp_address":
            actions = [
                updater._exec("probe_address", {"address": "100", "timeout_ms": 5000}, "wp_set"),
                updater._wf("state", "equals", "Idle", save_as="mk2_wp_address_end"),
            ]
        else:
            actions = [{"type": "print", "value": f"old-{index}", "label": "old"}]
        steps.append({
            "type": "test",
            "id": sid,
            "name": f"原步骤 {sid}",
            "protocol": "carvera",
            "timeout_ms": 60000,
            "retries": 0,
            "on_fail": "stop",
            "retry_ask": True,
            "marker_custom_field": {"keep": sid},
            "actions": actions,
        })
    steps.insert(2, {
        "type": "test", "id": "untouched_step", "name": "不动项", "protocol": "carvera",
        "timeout_ms": 5000, "retries": 0, "on_fail": "continue",
        "actions": [{"type": "assert", "actual": "a", "operator": "equals", "expected": "a"}],
    })
    return {"schema_version": 1, "name": "Makera A1S 功能初测", "product_model": "CARVERA",
            "variables": {}, "steps": steps}


def _step(flow: dict, sid: str) -> dict:
    return next(s for s in flow["steps"] if s["id"] == sid)


def test_transform_is_idempotent_and_preserves_untouched_steps():
    base = _fixture_flow()
    snapshot = copy.deepcopy(base)
    once = updater.transform_flow(base)
    twice = updater.transform_flow(once)

    assert once == twice  # 幂等
    assert base == snapshot  # 不改入参
    assert _step(once, "untouched_step") == _step(base, "untouched_step")
    assert _step(once, "mk1_probe_install")["marker_custom_field"] == {"keep": "mk1_probe_install"}
    assert _step(once, "mk1_probe_install")["retry_ask"] is True

    ids = [s["id"] for s in once["steps"]]
    assert ids.count("mk2_wp_repair") == 1
    assert ids.index("mk2_wp_repair") == ids.index("mk2_wp_pair") + 1
    compiled = compile_script(once)
    assert len(compiled["steps"]) == len(once["steps"])


def test_laser_release_after_release_and_5pct_power_before_judgment():
    flow = updater.transform_flow(_fixture_flow())
    visual = _step(flow, "mk4_laser_visual")
    actions = visual["actions"]

    cmd_indexes = [i for i, a in enumerate(actions)
                   if a.get("type") == "execute" and a.get("operation") == "raw"]
    m490_2_idx = next(i for i in cmd_indexes if actions[i]["params"]["command"] == "M490.2")
    remove_confirm_idx = next(
        i for i, a in enumerate(actions)
        if a.get("type") == "confirm" and "取下" in a.get("message", "") and "激光模块" in a.get("message", "")
    )
    m325_100_idx = next(i for i, a in enumerate(actions)
                        if a.get("operation") == "raw" and a["params"]["command"] == "M325 S100")
    input_idx = next(i for i, a in enumerate(actions) if a.get("type") == "input")

    # 先测 5% 功率并人工判定出光，再退出激光模式，最后 M490.2 松刀、等 Idle、弹窗取激光
    assert m325_100_idx < input_idx < m490_2_idx < remove_confirm_idx
    assert any(a.get("type") == "calc" for a in actions)
    # 松刀后弹窗前有 Idle 等待，且不存在参数残缺的 wait_for（缺 source/operator 导致等不存在的路径）
    loose_to_confirm = actions[m490_2_idx + 1:remove_confirm_idx]
    assert any(a.get("operation") == "wait_for" and a.get("params", {}).get("path") == "state"
               and a.get("params", {}).get("expected") == "Idle" for a in loose_to_confirm)
    for s in flow["steps"]:
        for a in s["actions"]:
            if a.get("operation") == "wait_for":
                p = a.get("params", {})
                assert "path" in p and "expected" in p or p.get("operator") in {"truthy", "exists"}, s["id"]

    # mk4_laser_mode 不在中间拆走激光模块，避免下一步激光目视无模块可用
    mode_actions = _step(flow, "mk4_laser_mode")["actions"]
    assert not any(a.get("params", {}).get("command") == "M490.2" for a in mode_actions)


def test_led_fatigue_uses_uploaded_led_nc_and_cleans_up_before_judgment():
    flow = updater.transform_flow(_fixture_flow())
    fatigue = _step(flow, "mk2_led_fatigue")
    actions = fatigue["actions"]

    play = next(a for a in actions if a.get("operation") == "play")
    assert play["params"]["path"] == updater.LED_NC_REMOTE
    assert "local_path" not in play["params"]  # 默认直接播放已预置到 SD 卡的文件，立即可跑无需重启服务端
    # play 前本项内必须自己发 check_led 点亮 RUN 红灯，且收尾在弹窗判定前发 check_led off
    play_idx = next(i for i, a in enumerate(actions) if a.get("operation") == "play")
    check_on_idx = next(i for i, a in enumerate(actions) if a.get("type") == "send" and a.get("data") == "check_led")
    assert check_on_idx < play_idx and actions[check_on_idx + 1]["type"] == "sleep"

    abort_idx = next(i for i, a in enumerate(actions)
                     if a.get("type") == "send" and a.get("data") == "abort")
    off_send_idx = next(i for i, a in enumerate(actions)
                        if a.get("type") == "send" and a.get("data") == "check_led off")
    input_idx = next(i for i, a in enumerate(actions) if a.get("variable") == "meas_led_faults")
    assert abort_idx < off_send_idx < input_idx
    idle_after_abort = actions[abort_idx + 1]
    assert idle_after_abort.get("operation") == "wait_for" and idle_after_abort["params"]["timeout_ms"] >= 60000

    check = _step(flow, "mk2_led_check")["actions"]
    send_idx = next(i for i, a in enumerate(check) if a.get("type") == "send" and a.get("data") == "check_led")
    assert check[send_idx + 1]["type"] == "sleep"  # 发完 check_led 后等固件主循环生效再弹窗


def test_gen_led_fatigue_nc_safe_envelope_and_no_spindle(tmp_path):
    filename, builder = nc_gen.gen_led_fatigue()
    assert filename == "led-fatigue-test-a1s.nc"
    text = "\r\n".join(builder.lines) + "\r\n"
    nc_gen._validate(filename, text)
    text.encode("ascii")
    assert not [line for line in builder.lines if line.startswith("M3")]  # 不启动主轴
    assert "M5" in builder.lines and "G90" in builder.lines
    # G53 机械坐标闭合方环：所有目标点都落在安全包络 X[-55,-50] / Y[-125,-120] / Z-15（远离软限位边界）
    g1_lines = [line for line in builder.lines if line.startswith("G53 G1 ")]
    assert g1_lines
    for line in g1_lines:
        vals = {k: float(v) for k, v in nc_gen._MOVE_WORD.findall(line)}
        assert -55 <= vals["X"] <= -50 and -125 <= vals["Y"] <= -120 and vals["Z"] == -15
    assert builder.estimate_minutes(nc_gen.LED_FATIGUE_FEED) >= 15.0


def test_simulator_check_led_silent_and_laser_test_5pct():
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 3000})
    p.connect()
    # check_led 真机不回任何帧：send 后再发 M323 等请求不会读到残留 ok
    p.send("check_led", "text")
    assert p.execute("laser_test_enter", {}) == "ok"
    assert p.execute("status", {})["laser"]["power"] == 1.0
    assert p.execute("raw", {"command": "M325 S500"}) == "ok"
    assert p.execute("status", {})["laser"]["power"] == 5.0
    p.send("check_led off", "text")
    assert p.execute("laser_test_exit", {}) == "ok"
    assert p.execute("laser_exit", {}) == "ok"
    st = p.execute("status", {})["laser"]
    assert st["mode"] == 0 and st["test"] == 0 and st["power"] == 0.0
    assert p.execute("raw", {"command": "M325 S100"}) == "ok"


# ---------- 仿真器端到端运行全部改动的可仿真测试项 ----------

E2E_RUN_IDS = [
    "mk1_probe_install", "mk2_tool_loose", "mk2_tool_clamp",
    "mk2_wp_address", "mk2_wp_pair", "mk2_wp_repair", "mk2_wp_voltage",
    "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual",
    "mk4_camera_calib", "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
]


@pytest.fixture()
def carvera_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "a1s-init.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    local_led_nc = (ROOT / "data" / "nc" / updater.LED_NC_NAME).read_text(encoding="ascii")
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 8000, "model": "A1S", "sn": "A1S2026000017",
            "version": "0.0.13.0.0.9", "probe_pair_delay_s": 0.2, "atc_script_delay_s": 0.03,
            "probe_signal_cycle_s": 0.3, "probe_voltage": 4.1,
            "files": {"/sd/gcodes/led-fatigue-test-a1s.nc": local_led_nc},
        }),),
    )
    database.save_setting("report_save_dir", "")
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda seconds: orig_sleep(min(max(float(seconds), 0.0), 0.03)))
    monkeypatch.setattr(
        executor_module, "_sleep",
        lambda seconds, cancel=None, abort=None: orig_sleep(min(max(float(seconds) / 50.0, 0.01), 2.0)),
    )

    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200, login.text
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


def test_modified_steps_pass_end_to_end_on_simulator(carvera_sim_client):
    client, database = carvera_sim_client
    transformed = updater.transform_flow(_fixture_flow())
    selected = [s for s in transformed["steps"] if s["id"] in E2E_RUN_IDS]
    definition = {
        "schema_version": 1, "name": "功能初测改动项仿真验证", "product_model": "CARVERA",
        "variables": {}, "steps": selected,
    }
    created = client.post("/api/scripts", json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    sn = "A1S2026000017"
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    answered: set[str] = set()
    orig_sleep = time.sleep
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] == "confirm":
                action, value = "confirm", None
            elif popup["kind"] == "input":
                action, value = "input", (0 if popup.get("variable") == "meas_led_faults" else 1)
            else:
                action, value = "camera_view", None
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
    durations = {item["item_id"]: item.get("duration_ms") for item in run.get("items") or []}
    failed = [(item["name"], item.get("message"), item.get("status")) for item in run.get("items") or []
              if item.get("status") not in ("PASS", "SKIP")]
    assert run["status"] == "PASS", f"运行结果 {run['status']}，失败项：{failed}，耗时：{durations}"

    # 验证探针配对 + 已配对探针复配 + 触发判定都真实执行了
    by_item_id = {item.get("item_id"): item for item in run["items"]}
    assert "mk2_wp_repair" in by_item_id
    repair = by_item_id["mk2_wp_repair"]
    pair_values = [d.get("actual") for d in repair.get("assertions") or []]
    assert "WP PAIR SUCCESS!" in pair_values

    # 激光目视最后已松刀、退出激光模式；后续装刀步骤能正常从空刀状态执行
    visual_values = [d.get("actual") for d in by_item_id["mk4_laser_visual"].get("assertions") or []]
    assert -1 in visual_values
