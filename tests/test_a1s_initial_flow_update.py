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
    "mk1_precheck", "mk1_main_button", "mk1_probe_install", "mk1_cabin_fan", "mk1_probe_laser_power",
    "mk1_probe_laser_visual", "mk2_wp_charge", "mk2_wp_laser",
    "mk2_tool_loose", "mk2_tool_clamp", "mk2_wp_address", "mk2_wp_pair",
    "mk2_wp_voltage", "mk2_spindle_tool", "mk2_ext_out", "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual", "mk2_ext_in",
    "mk4_camera_calib", "mk2_led_tool", "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
    "mk4_machine_name", "mk4_bt_config", "mk4_wifi_connect", "mk2_spindle_5k", "mk2_spindle_24k",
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


def test_laser_5pct_auto_power_and_prompt_before_loose_release():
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
    spot_confirm_idx = next(
        i for i, a in enumerate(actions)
        if a.get("type") == "confirm" and "5% 功率输出" in a.get("message", "")
    )
    m325_100_idxs = [i for i, a in enumerate(actions)
                     if a.get("operation") == "raw" and a["params"]["command"] == "M325 S100"]

    # 全程没有让操作员填 1/0 的 input；5% 功率设置 → 目视提示 → 退激光 → M325 恢复 → M490.2 → 取模块提示
    assert not [a for a in actions if a.get("type") == "input"]
    assert max(m325_100_idxs) < m490_2_idx
    assert m325_100_idxs[0] < spot_confirm_idx < m490_2_idx < remove_confirm_idx
    assert any(a.get("type") == "calc" for a in actions)
    loose_to_confirm = actions[m490_2_idx + 1:remove_confirm_idx]
    assert any(a.get("operation") == "wait_for" and a.get("params", {}).get("path") == "state"
               and a.get("params", {}).get("expected") == "Idle" for a in loose_to_confirm)
    for s in flow["steps"]:
        for a in s["actions"]:
            if a.get("operation") == "wait_for":
                p = a.get("params", {})
                assert "path" in p and "expected" in p or p.get("operator") in {"truthy", "exists"}, s["id"]
            assert (a.get("type") != "input" or a.get("optional_if_set") is True
                    or a.get("variable") == "wp_sn" or a.get("input_mode") == "yes_no"), s["id"]

    mode_actions = _step(flow, "mk4_laser_mode")["actions"]
    assert not any(a.get("params", {}).get("command") == "M490.2" for a in mode_actions)


def test_led_fatigue_uses_uploaded_led_nc_and_cleans_up_without_input():
    flow = updater.transform_flow(_fixture_flow())
    fatigue = _step(flow, "mk2_led_fatigue")
    actions = fatigue["actions"]

    play = next(a for a in actions if a.get("operation") == "play")
    assert play["params"]["path"] == updater.LED_NC_REMOTE
    assert "local_path" not in play["params"]
    play_idx = next(i for i, a in enumerate(actions) if a.get("operation") == "play")
    check_on_idx = next(i for i, a in enumerate(actions) if a.get("type") == "send" and a.get("data") == "check_led")
    assert check_on_idx < play_idx and actions[check_on_idx + 1]["type"] == "sleep"

    abort_idx = next(i for i, a in enumerate(actions)
                     if a.get("type") == "send" and a.get("data") == "abort")
    off_send_idx = next(i for i, a in enumerate(actions)
                        if a.get("type") == "send" and a.get("data") == "check_led off")
    assert not [a for a in actions if a.get("type") == "input"]
    assert abort_idx < off_send_idx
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
    # G53 机械坐标纯 XY 闭合方环：全程不写 Z（A1SATC 未进加工 Y 区带 Z 会 H:10），所有目标点 Y ≤ -66.47 加工 Y 上限内
    motion_lines = [line for line in builder.lines if line.startswith(("G53 G0 ", "G53 G1 "))]
    assert motion_lines and all("Z" not in line for line in motion_lines)
    g1_lines = [line for line in builder.lines if line.startswith("G53 G1 ")]
    assert g1_lines
    for line in g1_lines:
        vals = {k: float(v) for k, v in nc_gen._MOVE_WORD.findall(line)}
        assert -55 <= vals["X"] <= -50 and -125 <= vals["Y"] <= -120 and "Z" not in vals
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
    "mk1_precheck", "mk1_probe_install", "mk1_cabin_fan", "mk1_probe_laser_power",
    "mk1_probe_laser_visual", "mk2_wp_charge", "mk2_wp_laser",
    "mk2_tool_loose", "mk2_tool_clamp",
    "mk2_wp_address", "mk2_wp_pair", "mk2_wp_repair", "mk2_wp_voltage",
    "mk2_spindle_tool", "mk2_ext_out",
    "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual",
    "mk4_camera_calib", "mk2_led_tool", "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
    "mk4_machine_name", "mk4_bt_config", "mk4_wifi_connect", "mk2_spindle_5k", "mk2_spindle_24k",
]


def test_network_steps_use_firmware_verified_behavior():
    """改名/蓝牙配网/WiFi 连接按 v0.0.13 固件实测机制：热点 ap 免断电刷新、蓝牙名靠断电重启后真实扫描、按 MAC 直连、热点 IP 切 TCP。"""
    base = updater.patch_network_steps(_fixture_flow())
    mn = _step(base, "mk4_machine_name")
    mn_ops = [a.get("operation") for a in mn["actions"] if a.get("type") == "execute"]
    assert "softap_refresh" in mn_ops and "ble_scan" in mn_ops
    ble_verify = next(a for a in mn["actions"] if a.get("operation") == "ble_scan")
    assert ble_verify["params"]["device_name"] == "${mn_set.name}" and ble_verify["params"]["timeout_ms"] == 60000
    assert mn["timeout_ms"] >= 300000

    bt = _step(base, "mk4_bt_config")
    prov = next(a for a in bt["actions"] if a.get("type") == "ble_provision")
    assert prov["device_address"] == "${bt_ble_found.address}" and prov["device_name"] == "${bt_ble_found.device_name}"

    wc = _step(base, "mk4_wifi_connect")
    sw = next(a for a in wc["actions"] if a.get("operation") == "switch_transport")
    assert sw["params"]["host"] == "192.168.4.1" and sw["params"]["tcp_port"] == 2222
    assert any(a.get("operation") == "host_wifi_ap_info" for a in wc["actions"])

    # 「机型与 SN 读取」的机器编号与命名规则统一取 SN 末 7 位（machine_code7），不再提取 6 位
    mi_actions = updater._model_info_actions()
    ex = next(a for a in mi_actions if a.get("type") == "extract")
    assert ex["pattern"] == r"(\d{7})\s*$" and ex["variable"] == "machine_code7"
    assert not any(a.get("type") == "input" for a in mi_actions)

    # 缺其它 CORE 步骤的流程也能只补丁这三项（如脚本 14）
    partial = updater.patch_network_steps({"name": "partial", "steps": [
        {"type": "test", "id": "mk4_bt_config", "name": "蓝牙", "protocol": "carvera",
         "actions": [{"type": "print", "value": "old"}]},
    ]})
    assert len(partial["steps"]) == 1
    assert any(a.get("type") == "ble_provision" for a in partial["steps"][0]["actions"])


def test_all_waits_have_tight_polling_and_no_slow_30s_signal_poll():
    base = _fixture_flow()
    extra = {
        "type": "test", "id": "extra_legacy_waits", "name": "底稿遗留等待", "protocol": "carvera",
        "actions": [
            updater._wf("probe.probe", "equals", 1, source="diagnose", timeout_ms=30000, poll_ms=500, save_as="w1"),
            updater._wf("spindle.current", "lte", 50, timeout_ms=30000, poll_ms=300, save_as="w2"),
            updater._exec("wait_motion", {"timeout_ms": 30000, "poll_ms": 500}, "wm"),
        ],
    }
    flow = updater.transform_flow({**base, "steps": base["steps"] + [extra]})
    for s in flow["steps"]:
        for a in s["actions"]:
            if a.get("type") != "execute" or a.get("operation") not in ("wait_for", "wait_motion"):
                continue
            p = a["params"]
            assert p.get("poll_ms", 40) <= 50, (s["id"], p)
            if a["operation"] == "wait_for":
                assert p["timeout_ms"] != 30000 or p.get("path") in ("spindle.current", "probe_voltage"), (s["id"], p)


def test_fan_and_spindle_have_perceivable_dwell_before_stop():
    base = _fixture_flow()
    extra_ids = [
        sid for sid in (
            "mk1_spindle_fan", "mk1_power_fan", "mk4_air_echo",
            "mk2_spindle_5k", "mk2_spindle_10k", "mk2_spindle_20k", "mk2_spindle_24k",
        ) if sid not in TARGET_IDS
    ]
    extra_steps = [
        {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "actions": [{"type": "print", "value": "old"}]}
        for sid in extra_ids
    ]
    flow = updater.transform_flow({**base, "steps": base["steps"] + extra_steps})
    for sid in ("mk1_spindle_fan", "mk1_power_fan", "mk1_cabin_fan"):
        acts = _step(flow, sid)["actions"]
        sleeps = [a["duration_ms"] for a in acts if a.get("type") == "sleep"]
        assert sleeps[:3] == [5000, 2000, 6000], (sid, sleeps)
        assert len(acts) <= 50
    air = _step(flow, "mk4_air_echo")["actions"]
    on_idx = next(i for i, a in enumerate(air) if a.get("operation") == "air_blow_on")
    off_idx = next(i for i, a in enumerate(air) if a.get("operation") == "air_blow_off")
    assert sum(a["duration_ms"] for a in air[on_idx:off_idx] if a.get("type") == "sleep") >= 3000
    for sid in ("mk2_spindle_5k", "mk2_spindle_10k", "mk2_spindle_20k", "mk2_spindle_24k"):
        acts = _step(flow, sid)["actions"]
        sp_idx = next(i for i, a in enumerate(acts) if a.get("operation") == "spindle_speed")
        off_idx = next(i for i, a in enumerate(acts) if a.get("operation") == "spindle_off")
        dwell = [a["duration_ms"] for a in acts[sp_idx:off_idx] if a.get("type") == "sleep"]
        assert sum(dwell) >= 5000, (sid, dwell)

    s24 = _step(flow, "mk2_spindle_24k")["actions"]
    sp_save = next(a["save_as"] for a in s24 if a.get("operation") == "spindle_speed")
    set_idx = next(i for i, a in enumerate(s24) if a.get("type") == "set" and a.get("variable") == "meas_24k_time")
    sleep_idx = next(i for i, a in enumerate(s24) if a.get("type") == "sleep")
    assert s24[set_idx]["value"] == "${" + sp_save + ".stable_s}"
    assert set_idx < sleep_idx  # 升速计时录入必须在保持 sleep 之前


def test_main_button_uses_h1_signal_not_estop_diagnostic():
    flow = updater.transform_flow(_fixture_flow())
    step = _step(flow, "mk1_main_button")
    params = step.get("diagnostic_params") or []
    assert "monitor:estop" not in params
    assert "monitor:main_button_halt" in params and "info:halt_reason" in params
    compiled = compile_script({**flow, "schema_version": 1})
    assert compiled["steps"] is not None


def test_pair_step_records_wireless_probe_number_as_text_into_report():
    flow = updater.transform_flow(_fixture_flow())
    actions = _step(flow, "mk2_wp_pair")["actions"]
    inputs = [a for a in actions if a.get("type") == "input"]
    assert len(inputs) == 1
    inp = inputs[0]
    assert inp["variable"] == "wp_sn" and inp["input_mode"] == "text"
    assert inp["label"] == "无线探针编号" and "min" not in inp and "max" not in inp
    # 配对末尾的最后一个非 set 动作就是编号录入，保证本项实测值为录入编号
    non_set = [i for i, a in enumerate(actions) if a.get("type") != "set"]
    assert non_set[-1] == actions.index(inp)
    compile_script({**flow, "schema_version": 1})


def test_probe_lasers_use_firmware_verified_power_and_keepalive_commands():
    flow = updater.transform_flow(_fixture_flow())
    wired_step = _step(flow, "mk1_probe_laser_visual")
    wired_actions = wired_step["actions"]
    wired_cmds = [a["params"]["command"] for a in wired_actions if a.get("operation") == "raw"]
    assert "tool_sensor_power_on" in [a.get("operation") for a in wired_actions] and \
        "tool_sensor_power_off" in [a.get("operation") for a in wired_actions]
    assert "M494.1" not in wired_cmds  # ATC 分支 M494.1 不驱动有线探针激光供电脚 0.11

    on_i = next(i for i, a in enumerate(wired_actions) if a.get("operation") == "tool_sensor_power_on")
    off_i = next(i for i, a in enumerate(wired_actions) if a.get("operation") == "tool_sensor_power_off")
    obs_i = next(i for i, a in enumerate(wired_actions)
                 if a.get("type") == "confirm" and "先关闭激光再判定" in a["message"])
    judge_i = next(i for i, a in enumerate(wired_actions)
                   if a.get("type") == "input" and a.get("input_mode") == "yes_no")
    assert on_i < obs_i < off_i < judge_i
    assert all(a["type"] not in ("assert", "input") for a in wired_actions[on_i + 1:off_i])
    assert all(i > off_i for i, a in enumerate(wired_actions) if a["type"] == "input")
    assert any(a.get("operation") == "tool_sensor_power_off" for a in wired_step["cleanup_actions"])

    wp_actions = _step(flow, "mk2_wp_laser")["actions"]
    wp_cmds = [a["params"]["command"] for a in wp_actions if a.get("operation") == "raw"]
    assert wp_cmds == ["M494.0", "M494.2"]  # 先开 1Hz 补发维持窗口，目视确认后再停补发
    wp_step = _step(flow, "mk2_wp_laser")
    assert [a["params"]["command"] for a in wp_step["cleanup_actions"] if a.get("operation") == "raw"] == ["M494.2"]
    on_cmd_i = next(i for i, a in enumerate(wp_actions)
                    if a.get("operation") == "raw" and a["params"]["command"] == "M494.0")
    off_cmd_i = next(i for i, a in enumerate(wp_actions)
                     if a.get("operation") == "raw" and a["params"]["command"] == "M494.2")
    judge_wp_i = next(i for i, a in enumerate(wp_actions)
                      if a.get("type") == "input" and a.get("input_mode") == "yes_no")
    assert on_cmd_i < off_cmd_i < judge_wp_i
    assert all(a["type"] not in ("assert", "input") for a in wp_actions[on_cmd_i + 1:off_cmd_i])
    # 提示不得再要求几秒确认熄灭或引导操作员在激光点亮时直接终止/复测
    prompts = " ".join(str(a.get("message", "")) + str(a.get("detail", "")) for a in wp_actions)
    assert "超时自灭有几秒延迟" not in prompts and "若一直不亮请点终止" not in prompts


def test_patch_probe_laser_steps_preserves_other_steps_and_patches_script10():
    import copy

    other_step = {"type": "test", "id": "other", "name": "页面改过", "protocol": "carvera", "timeout_ms": 1000,
                  "actions": [{"type": "print", "value": "x"}]}
    disabled_laser = {"type": "test", "id": "mk2_wp_laser", "name": "禁用不动", "protocol": "carvera",
                      "disabled": True, "actions": [{"type": "confirm", "message": "旧"}]}
    script10 = {
        "schema_version": 1, "name": "老脚本", "product_model": "MAKERA_A1S",
        "steps": [
            other_step, disabled_laser,
            {"type": "test", "id": "mk1_probe_laser", "name": "有线激光", "protocol": "carvera", "timeout_ms": 120000,
             "actions": [{"type": "execute", "operation": "tool_sensor_power_on", "params": {}}]},
            {"type": "test", "id": "mk2_wireless_probe", "name": "无线复合", "protocol": "carvera", "timeout_ms": 300000,
             "actions": [
                 {"type": "execute", "operation": "wp_change_power_off", "params": {}},
                 {"type": "execute", "operation": "probe_laser_on", "params": {}},
                 {"type": "sleep", "duration_ms": 3000},
                 {"type": "input", "variable": "judge_wp_laser", "min": 0, "max": 1, "message": "旧"},
                 {"type": "assert", "actual": "judge_wp_laser", "operator": "equals", "expected": 1},
                 {"type": "execute", "operation": "wp_change_power_on", "params": {}},
             ]},
        ],
    }
    before = copy.deepcopy(script10)
    patched = updater.patch_probe_laser_steps(script10, include_legacy_script10=True)
    assert script10 == before  # 不改动入参原对象
    assert patched["steps"][0] == other_step and patched["steps"][1] == disabled_laser

    w = patched["steps"][2]["actions"]
    on_i = next(i for i, a in enumerate(w) if a.get("operation") == "tool_sensor_power_on")
    off_i = next(i for i, a in enumerate(w) if a.get("operation") == "tool_sensor_power_off")
    assert all(a["type"] not in ("assert", "input") for a in w[on_i + 1:off_i])
    assert any(a.get("variable") == "judge_laser_visible" and a.get("input_mode") == "yes_no" for a in w)

    comp = patched["steps"][3]["actions"]
    ops = [a.get("operation") for a in comp if a.get("type") == "execute"]
    cmds = [a.get("params", {}).get("command") for a in comp if a.get("operation") == "raw"]
    assert "probe_laser_on" not in ops and cmds == ["M494.0", "M494.2"]
    off_cmd = next(i for i, a in enumerate(comp) if a.get("operation") == "raw" and a["params"]["command"] == "M494.2")
    assert all(i > off_cmd for i, a in enumerate(comp) if a["type"] in ("assert", "input"))
    compile_script({**patched, "schema_version": 1})


def test_tungsten_bar_reused_for_spindle_and_led_loads_t1_and_laser_clears_tool():
    flow = updater.transform_flow(_fixture_flow())

    def has_m490(actions):
        return any(a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("M490")
                   for a in actions)

    spindle_tool = _step(flow, "mk2_spindle_tool")
    assert "钨钢棒" in spindle_tool["name"] and not has_m490(spindle_tool["actions"])
    assert any(a.get("type") == "confirm" and "钨钢棒" in a.get("message", "") and "不需要换刀" in a.get("message", "")
               for a in spindle_tool["actions"])

    # LED 疲劳前恢复装测试刀 T1（不从激光刀号 T8888 或空刀直接跑疲劳）
    led_tool = _step(flow, "mk2_led_tool")
    assert has_m490(led_tool["actions"])
    assert any(a.get("operation") == "set_tool_number" and a.get("params", {}).get("tool") == 1
               for a in led_tool["actions"])

    # 激光两项收尾：M321.2/M322 不松刀，模式项后模块仍在主轴上刀号保持 T8888；目视项后松刀标空刀 -1
    mode_tool_vals = [a.get("params", {}).get("tool") for a in _step(flow, "mk4_laser_mode")["actions"]
                      if a.get("operation") == "set_tool_number"]
    assert mode_tool_vals[-1] == 8888
    visual_actions = _step(flow, "mk4_laser_visual")["actions"]
    visual_tool_vals = [a.get("params", {}).get("tool") for a in visual_actions if a.get("operation") == "set_tool_number"]
    assert visual_tool_vals[-1] == -1
    assert any(".laser.mode" in a.get("actual", "") and a.get("expected") == 0 for a in visual_actions)

    finish = _step(updater.transform_flow({**_fixture_flow(), "steps": _fixture_flow()["steps"] + [
        {"type": "test", "id": "mk4_finish_install", "name": "收尾", "protocol": "carvera",
         "actions": [{"type": "print", "value": "old"}]},
    ]}), "mk4_finish_install")
    assert has_m490(finish["actions"])

    ext_out = _step(flow, "mk2_ext_out")["actions"]
    assert any(a.get("operation") == "set_aux_mode" and a.get("params", {}).get("enabled") is False for a in ext_out)
    assert any(a.get("params", {}).get("path") == "spindle.dust_on" for a in ext_out)
    assert not any(a.get("type") == "input" for a in ext_out)

    fd = _step(flow, "mk4_factory_defaults")["actions"]
    assert any(a.get("operation") == "config_restore" for a in fd)
    assert not any(a.get("operation") == "config_default" for a in fd)
    assert not any(a.get("type") == "confirm" for a in _step(flow, "mk4_laser_mode")["actions"])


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
            "version": updater.FW_TARGET_VERSION, "probe_pair_delay_s": 0.2, "atc_script_delay_s": 0.03,
            "probe_signal_cycle_s": 0.3, "probe_voltage": 4.13,
            "probe_charge_hysteresis": True, "probe_charge_auto_delay_s": 0.0,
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
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_initial_flow_update"}, json={"definition": definition})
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
                if popup.get("input_mode") == "text" or popup.get("variable") == "wp_sn":
                    action, value = "input", "WP10112601P03157"
                else:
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

    # 无线探针编号以文本弹窗录入（含字母 WP），写入本项实测值与报告 prints
    pair_item = by_item_id["mk2_wp_pair"]
    assert pair_item.get("actual") == "WP10112601P03157", pair_item
    assert {"label": "无线探针编号", "value": "WP10112601P03157", "attempt": 1} in (pair_item.get("prints") or [])
