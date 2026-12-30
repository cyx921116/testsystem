"""ATC 机型整机功能初测（种子库脚本 23，早期本机库里是脚本 17）专项优化测试：
固件在线升级、一次动作信号判定、折叠 detail 与 LED 疲劳防限位。
端到端用例从种子库取这条流程的当前定义，挑出相关测试项在仿真器上跑。
"""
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

#: ATC 机型整机功能初测流程在种子库（src/data/testsystem.db）里的脚本 id；早期本机库里它曾是 17
ATC_SCRIPT_ID = 23
SEED_DB = ROOT / "src" / "data" / "testsystem.db"


def seed_script_definition(script_id: int) -> dict | None:
    """只读取种子库里一条流程的定义；库里没有这条返回 None。

    以 immutable 方式打开：不在 src/data 下留下 -wal/-shm 附属文件（只读连接关掉时不会自己清）。
    """
    import sqlite3

    conn = sqlite3.connect(f"file:{SEED_DB.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = ?", (script_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def fake_tfcard_bundle(target_dir: Path) -> Path:
    """造一份 TF 卡整包：条目数与总字节数和流程断言（TFCARD_EXPECTED_FILES / BYTES）一致，内容随意。

    真实的 A1SATC TF 卡包有十几 MB、不入库；端到端仿真只需要它「能解出、能建目录并逐文件传到仿真器、
    数量与字节数对得上」。条目分散在两级子目录里，顺带走到建目录那一段。
    """
    import zipfile

    count, total = int(atc.TFCARD_EXPECTED_FILES), int(atc.TFCARD_EXPECTED_BYTES)
    path = target_dir / "A1SATC-TFcard-sim.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        for index in range(count):
            if index == count - 1:
                size = total - (count - 1)  # 最后一个条目吃掉剩余字节，其余各 1 字节
            else:
                size = 1
            name = f".VCal/VCalInput_{index:03d}.json" if index % 2 else f"gcodes/sample_{index:03d}.nc"
            archive.writestr(name, b"\0" * size)
    return path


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


def test_firmware_upgrade_pulls_registered_repo_firmware(monkeypatch, tmp_path: Path) -> None:
    import testsystem.flasher as flasher_module

    monkeypatch.setattr(flasher_module, "config_data_dir", lambda: tmp_path)
    pkg = tmp_path / "firmware-v0.0.14.0.0.10.bin"
    pkg.write_bytes(b"\xee\x73\x51\x4d" + bytes([2, 0x20, 3, 0]) + b"\x00" * 4096)
    entry = flasher_module.register_firmware(
        pkg, "0.0.14.0.0.10", product_model="MAKERA_A1S", component="主控",
        description="整机在线升级聚合包", set_active=True,
    )
    assert entry["stored_name"] != entry["name"]
    blob_path = tmp_path / "firmware" / "blobs" / entry["stored_name"]
    assert blob_path.is_file() and (tmp_path / "firmware" / "firmware.json").is_file()

    p = create_protocol("carvera", {"transport": "usb", "timeout_ms": 1000})
    monkeypatch.setattr(p, "connect", lambda: None)
    monkeypatch.setattr(protocols_module.time, "sleep", lambda s: None)
    uploads: list[dict] = []
    monkeypatch.setattr(p, "_upload_file", lambda params, t: uploads.append(params) or {"ok": True})

    current_ver = {"v": "0.0.13.0.0.9"}
    monkeypatch.setattr(p, "request", lambda data, encoding=None, timeout_ms=1000, options=None: f"version = {current_ver['v']}")
    script = [(1, 100), (4, 100), (2, 100), (0, 100)]
    calls = {"n": 0}

    def fake_request(data, encoding=None, timeout_ms=1000, include_info=False, *, drain=True):
        cmd = str(data).strip()
        if cmd == "upgrade":
            return "ok"
        item = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        state, prog = item
        if state == 0:
            current_ver["v"] = "0.0.14.0.0.10"
        return {"state": "Idle", "ota": {"state": state, "progress": prog}}

    monkeypatch.setattr(p, "_request", fake_request)
    ref = "firmware-v0.0.14.0.0.10.bin@0.0.14.0.0.10"
    res = p._firmware_upgrade({"target_version": "0.0.14.0.0.10", "firmware": ref, "timeout_ms": 120000})
    assert res["ok"] is True and res["after_version"] == "0.0.14.0.0.10" and res["firmware_ref"] == ref, res
    assert len(uploads) == 1 and Path(uploads[0]["local_path"]) == blob_path, uploads

    miss = p._firmware_upgrade({"firmware": "firmware-v0.0.14.0.0.10.bin@9.9.9", "timeout_ms": 120000})
    assert miss["ok"] is False and "固件仓" in miss["reason"], miss


def test_monitor_motion_catches_alarm_reason_and_stops_cleanly(sim_proto: protocols_module.CarveraProtocol) -> None:
    sim = sim_proto._io.device
    sim.state = "Run"
    ok_res = sim_proto.execute("monitor_motion", {
        "duration_ms": 120000, "sim_duration_ms": 500, "poll_ms": 100, "sample_every_ms": 150,
    })
    assert ok_res["ok"] is True and ok_res["final_state"] == "Idle" and sim.checkled is False

    sim.checkled = True
    sim.state = "Run"
    keep_led = sim_proto.execute("monitor_motion", {
        "duration_ms": 120000, "sim_duration_ms": 500, "poll_ms": 100,
        "exit_check_led": False,
    })
    assert keep_led["ok"] is True and keep_led["final_state"] == "Idle"
    assert sim.checkled is True and "保持 check_led 自检模式" in keep_led["summary"]

    sim.checkled = False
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
    fw_up = next(a for a in fw if a.get("type") == "execute" and a.get("operation") == "firmware_upgrade")
    assert fw_up["params"]["firmware"] == atc.FW_FIRMWARE_REF
    assert fw_up["params"]["target_version"] == "0.0.14.0.0.10"
    assert "package_path" not in fw_up["params"]
    tf_up = next(a for a in fw if a.get("type") == "execute" and a.get("operation") == "upload_tfcard_bundle")
    assert tf_up["params"]["remote_root"] == "/sd"
    assert tf_up["params"]["variant"] == "A1SATC"
    assert tf_up["params"]["bundle"].endswith(".zip")
    assert fw.index(tf_up) > fw.index(fw_up)
    ops = [a.get("operation") for a in fw if a.get("type") == "execute"]
    assert "reset" in ops and ops.index("reset") > ops.index("upload_tfcard_bundle")
    assert "home" in ops and ops.index("home") > ops.index("reset")
    assert by["mk1_fw_upgrade"]["timeout_ms"] == 1800000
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
    mon = next(a for a in ft if a.get("operation") == "monitor_motion")
    assert mon["params"]["exit_check_led"] is False
    input_idx = next(i for i, a in enumerate(ft) if a.get("variable") == "judge_led_fatigue")
    off_idx = next(
        i for i, a in enumerate(ft)
        if a.get("type") == "send" and a.get("data") == "check_led off"
    )
    assert_idx = next(
        i for i, a in enumerate(ft)
        if a.get("type") == "assert" and a.get("actual") == "judge_led_fatigue"
    )
    assert input_idx < off_idx < assert_idx
    assert by["mk2_wp_repair"]["actions"][0]["message"] == "用户禁用的原提示保持不动"


def test_laser_and_dust_collector_overrides() -> None:
    from testsystem.compiler import compile_script

    ids = ("mk2_ext_out", "mk2_ext_in", "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual", "mk2_led_tool")
    fixture = {
        "name": "ATC激光集尘覆盖", "product_model": "MAKERA_A1S",
        "steps": [
            {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "timeout_ms": 120000,
             "diagnostic_params": ["control:ext_out"],
             "actions": [{"type": "confirm", "message": "原提示"}]}
            for sid in ids
        ],
    }
    out = atc.patch_atc_flow(fixture)
    compile_script(out)
    by = {s["id"]: s for s in out["steps"]}

    tool = by["mk4_laser_tool"]
    tool_cmds = [a["params"]["command"] for a in tool["actions"] if a.get("operation") == "raw"]
    # 先 M490.2 松掉 T0，人工装入激光模块后发 M490.1 自动夹刀并标 T8888
    assert "M490.2" in tool_cmds and "M490.1" in tool_cmds
    assert tool_cmds.index("M490.2") < tool_cmds.index("M490.1")
    assert not any(c.startswith("M325") for c in tool_cmds)
    assert [a["params"]["tool"] for a in tool["actions"] if a.get("operation") == "set_tool_number"] == [-1, 8888]
    assert sum(1 for a in tool["actions"] if a["type"] == "confirm") == 2
    clamp_judge_i = next(
        i for i, a in enumerate(tool["actions"])
        if a.get("type") == "input" and a.get("variable") == "judge_laser_clamp" and a.get("input_mode") == "yes_no"
    )
    clamp_cmd_i = next(
        i for i, a in enumerate(tool["actions"])
        if a.get("operation") == "raw" and a.get("params", {}).get("command") == "M490.1"
    )
    assert clamp_cmd_i < clamp_judge_i
    assert any(
        a.get("type") == "assert" and a.get("actual") == "judge_laser_clamp" and a.get("expected") == 1
        for a in tool["actions"][clamp_judge_i + 1:]
    )

    for sid in ("mk4_laser_mode", "mk4_laser_visual"):
        acts = by[sid]["actions"]
        ops = [a.get("operation") for a in acts if a.get("type") == "execute"]
        raw_cmds = [a["params"]["command"] for a in acts if a.get("operation") == "raw"]
        assert not any(c.startswith(("M325", "M490")) for c in raw_cmds)
        assert "set_laser_power" not in ops
        assert not any(a.get("operation") == "set_tool_number" and a.get("params", {}).get("tool") == -1 for a in acts)
        for op in ("laser_enter", "laser_test_enter", "laser_test_exit", "laser_exit"):
            assert op in ops
        assert [a.get("operation") for a in by[sid]["cleanup_actions"]] == ["laser_test_exit", "laser_exit"]
        confirms = [i for i, a in enumerate(acts) if a["type"] == "confirm"]
        if sid == "mk4_laser_mode":
            assert confirms == []
        else:
            on_idx = next(i for i, a in enumerate(acts) if a.get("operation") == "laser_test_enter")
            off_idx = next(i for i, a in enumerate(acts) if a.get("operation") == "laser_test_exit")
            assert len(confirms) == 1 and on_idx < confirms[0] < off_idx
            judge_idx = next(i for i, a in enumerate(acts) if a.get("type") == "input" and a.get("variable") == "judge_laser_visual")
            laser_mode_off_idx = next(i for i, a in enumerate(acts) if a.get("operation") == "laser_exit")
            assert off_idx < laser_mode_off_idx < judge_idx

    ext_out = by["mk2_ext_out"]["actions"]
    on50 = next(i for i, a in enumerate(ext_out) if a.get("operation") == "ext_out_on" and a.get("params", {}).get("percent") == 50)
    on100 = next(i for i, a in enumerate(ext_out) if a.get("operation") == "ext_out_on" and a.get("params", {}).get("percent") == 100)
    off1 = next(i for i, a in enumerate(ext_out) if a.get("operation") == "ext_out_off" and i > on100)
    hold50 = sum(a.get("duration_ms", 0) for a in ext_out[on50 + 1:on100] if a.get("type") == "sleep")
    hold100 = sum(a.get("duration_ms", 0) for a in ext_out[on100 + 1:off1] if a.get("type") == "sleep")
    assert hold50 >= 5000 and hold100 >= 6000
    aux_en = [a for a in ext_out if a.get("operation") == "set_aux_mode"]
    assert [a["params"]["enabled"] for a in aux_en] == [True, False]
    assert any(a.get("operation") == "ext_out_off" for a in ext_out[off1 + 1:])

    ext_in = by["mk2_ext_in"]
    sc = next(a for a in ext_in["actions"] if a.get("operation") == "signal_check")
    assert sc["params"]["baseline"] == 0 and sc["params"]["active_value"] == 1
    assert ext_in["diagnostic_params"] == ["monitor:ext_in"]


def test_tool_chain_follows_reordered_sequence_and_cleans_judgment() -> None:
    from testsystem.compiler import compile_script

    # 按用户调整后的顺序提供步骤，确认 patch 不改动顺序
    ordered_ids = (
        "mk2_tool_clamp", "mk2_spindle_tool", "mk2_spindle_sound", "mk2_tool_loose", "mk1_probe_install",
        "mk4_laser_tool", "mk4_laser_visual", "mk2_led_tool", "mk2_led_check", "mk2_led_fatigue",
        "mk4_air_visual", "mk2_wp_pair",
    )
    fixture = {
        "name": "刀具链顺序", "product_model": "MAKERA_A1S",
        "steps": [
            {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "timeout_ms": 120000,
             "actions": [{"type": "confirm", "message": "旧提示"}]}
            for sid in ordered_ids
        ],
    }
    out = atc.patch_atc_flow(fixture)
    compile_script(out)
    assert [s["id"] for s in out["steps"]] == list(ordered_ids)
    by = {s["id"]: s for s in out["steps"]}

    def raw_cmds(sid):
        return [a["params"]["command"] for a in by[sid]["actions"]
                if a.get("type") == "execute" and a.get("operation") == "raw"]

    def set_tools(sid):
        return [a["params"]["tool"] for a in by[sid]["actions"] if a.get("operation") == "set_tool_number"]

    assert "M490.1" in raw_cmds("mk2_tool_clamp") and "M490.2" not in raw_cmds("mk2_tool_clamp")
    assert set_tools("mk2_tool_clamp") == [1]
    assert any(a.get("variable") == "judge_tool_clamp" and a.get("input_mode") == "yes_no" for a in by["mk2_tool_clamp"]["actions"])

    # 转速准备免换刀零弹窗、无重复写刀号
    assert set_tools("mk2_spindle_tool") == []
    assert not any(a["type"] == "confirm" for a in by["mk2_spindle_tool"]["actions"])

    # 松 T1 提示不再误写有线探针，单写 T-1
    assert "M490.2" in raw_cmds("mk2_tool_loose") and set_tools("mk2_tool_loose") == [-1]
    loose_msgs = [str(a.get("message", "")) for a in by["mk2_tool_loose"]["actions"] if a.get("type") == "confirm"]
    assert all("有线探针" not in m for m in loose_msgs) and any("钨钢棒 T1" in m for m in loose_msgs)

    # 紧接松 T1 后直接装 T0：不重复 M490.2 空松刀、不重复写 T0
    assert "M490.1" in raw_cmds("mk1_probe_install") and "M490.2" not in raw_cmds("mk1_probe_install")
    assert set_tools("mk1_probe_install") == [0]

    # LED 前：先松激光模块再装 T1，提示与动作一致
    led_tools = by["mk2_led_tool"]["actions"]
    assert "M490.2" in raw_cmds("mk2_led_tool") and "M490.1" in raw_cmds("mk2_led_tool")
    assert set_tools("mk2_led_tool") == [-1, 1]
    led_txt = json.dumps(led_tools, ensure_ascii=False)
    assert "激光模块" in led_txt and "主轴当前是空刀" not in led_txt

    # 感官项全部有 yes_no 判定且在安全状态（停主轴/退激光/关气阀/退出 LED 自检）之后
    safe_marker = {
        "mk2_spindle_sound": "spindle_off",
        "mk4_laser_visual": "laser_exit",
        "mk4_air_visual": "air_blow_off",
        "mk2_led_check": None,  # 用 send check_led off 标记
    }
    for sid, op in safe_marker.items():
        acts = by[sid]["actions"]
        judge_i = next(i for i, a in enumerate(acts) if a.get("type") == "input" and a.get("input_mode") == "yes_no")
        final_assert_i = next(i for i, a in enumerate(acts) if i > judge_i and a.get("type") == "assert")
        if op:
            marker_i = next(i for i, a in enumerate(acts) if a.get("operation") == op)
            assert marker_i < judge_i < final_assert_i, sid
        else:
            # 灯条自检弹窗必须保持灯亮才能看灯选答案，退出自检只需在最终断言之前
            off_i = next(i for i, a in enumerate(acts) if a.get("type") == "send" and a.get("data") == "check_led off")
            assert judge_i < off_i < final_assert_i, sid
    assert any(a.get("variable") == "judge_led_fatigue" and a.get("input_mode") == "yes_no" for a in by["mk2_led_fatigue"]["actions"])


def test_atc_probe_laser_steps_close_before_judging() -> None:
    from testsystem.compiler import compile_script

    fixture = {
        "name": "ATC探针激光覆盖", "product_model": "MAKERA_A1S",
        "steps": [
            {"type": "test", "id": "mk1_probe_laser_visual", "name": "有线探针激光目视", "protocol": "carvera",
             "timeout_ms": 90000, "actions": [{"type": "confirm", "message": "旧有线提示"}]},
            {"type": "test", "id": "mk2_wp_laser", "name": "无线探针激光", "protocol": "carvera",
             "timeout_ms": 60000, "actions": [{"type": "confirm", "message": "旧无线提示"}]},
        ],
    }
    out = atc.patch_atc_flow(fixture)
    compile_script(out)
    by = {s["id"]: s for s in out["steps"]}

    w = by["mk1_probe_laser_visual"]["actions"]
    on_i = next(i for i, a in enumerate(w) if a.get("operation") == "tool_sensor_power_on")
    off_i = next(i for i, a in enumerate(w) if a.get("operation") == "tool_sensor_power_off")
    assert off_i > next(i for i, a in enumerate(w) if a.get("type") == "confirm")
    assert all(a["type"] not in ("assert", "input") for a in w[on_i + 1:off_i])
    assert any(a["type"] == "assert" for a in w[off_i:])
    assert "旧有线提示" not in json.dumps(w, ensure_ascii=False)

    wp = by["mk2_wp_laser"]["actions"]
    cmds = [a["params"]["command"] for a in wp if a.get("operation") == "raw"]
    assert cmds == ["M494.0", "M494.2"]
    on_wp = next(i for i, a in enumerate(wp)
                 if a.get("operation") == "raw" and a["params"]["command"] == "M494.0")
    off_wp = next(i for i, a in enumerate(wp)
                  if a.get("operation") == "raw" and a["params"]["command"] == "M494.2")
    assert all(a["type"] not in ("assert", "input") for a in wp[on_wp + 1:off_wp])
    assert any(i > off_wp for i, a in enumerate(wp) if a["type"] == "input")
    assert all(i > off_wp for i, a in enumerate(wp) if a["type"] == "input")
    assert "超时自灭有几秒延迟" not in json.dumps(wp, ensure_ascii=False)
    # 自带精简主提示 + detail 的步骤不应被 SHORT_PROMPTS 二次覆盖
    assert any(a.get("message", "").startswith("请观察无线探针激光是否点亮") and a.get("detail") for a in wp)
    assert by["mk1_probe_laser_visual"]["cleanup_actions"] and by["mk2_wp_laser"]["cleanup_actions"]
    assert all(a["type"] not in ("confirm", "input", "camera_view") for s in by.values() for a in s["cleanup_actions"])


def test_camera_steps_follow_worksheet_and_hold_pose() -> None:
    from testsystem.compiler import compile_script

    ids = ["mk4_camera", "mk4_camera_calib", "mk2_led_tool"]
    fixture = {
        "schema_version": 2, "name": "ATC摄像头流程", "product_model": "05-MA_A1S",
        "variables": {"machine_code7": "0100017"},
        "steps": [
            {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "timeout_ms": 120000,
             "on_fail": "continue", "actions": [{"type": "confirm", "message": "旧提示"}]}
            for sid in ids
        ],
    }
    out = atc.patch_atc_flow(fixture)
    compile_script(out)
    # 幂等：重复打补丁不会重复插入摄像头步骤
    out_twice = atc.patch_atc_flow(out)
    assert [s["id"] for s in out_twice["steps"]] == [s["id"] for s in out["steps"]]

    steps = out["steps"]
    by = {s["id"]: s for s in steps}
    pos = next(i for i, s in enumerate(steps) if s["id"] == "mk4_camera")
    assert [s["id"] for s in steps[pos:pos + 6]] == list(atc.CAMERA_STEP_IDS)
    assert steps[pos + 6]["id"] == "mk4_camera_calib"

    cam_steps = [by[i] for i in atc.CAMERA_STEP_IDS]
    g53_all: list[str] = []
    expected_judges = [
        "judge_cam_normal", "judge_cam_stripe", "judge_cam_table_rack",
        "judge_cam_rack_angle", "judge_cam_scale", "judge_cam_download",
    ]
    for step, jvar in zip(cam_steps, expected_judges):
        assert len(step["actions"]) <= 50
        acts = step["actions"]
        yi = next(i for i, a in enumerate(acts) if a.get("variable") == jvar)
        assert acts[yi]["type"] == "input" and acts[yi]["input_mode"] == "yes_no"
        assert acts[yi + 1].get("type") == "assert" and acts[yi + 1].get("actual") == jvar
        for a in acts:
            if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("G53"):
                g53_all.append(a["params"]["command"])
    assert g53_all == ["G53 G0 X-2 Y-80 Z-2", "G53 G0 X-5 Y-7 Z-3", "G53 G0 X-2 Y-145 Z-2"]

    # 2/6：M822 关灯看条纹 → M821 开灯核验 → 再选是否条纹
    stripe = by["mk4_camera_stripe"]["actions"]
    off_i = next(i for i, a in enumerate(stripe) if a.get("operation") == "light_off")
    view_i = next(i for i, a in enumerate(stripe) if a["type"] == "camera_view")
    on_i = next(i for i, a in enumerate(stripe) if a.get("operation") == "light_on")
    judge_i = next(i for i, a in enumerate(stripe) if a.get("variable") == "judge_cam_stripe")
    assert off_i < view_i < on_i < judge_i
    assert any(a.get("operation") == "light_on" for a in by["mk4_camera_stripe"]["cleanup_actions"])

    # 第 5 项先 G53 到位再提示反向放图卡；第 5 项放卡后及第 6 项全程无任何运动指令
    s5 = by["mk4_camera_scale"]["actions"]
    g53_5_i = next(i for i, a in enumerate(s5) if a.get("params", {}).get("command") == "G53 G0 X-2 Y-145 Z-2")
    card_i = next(i for i, a in enumerate(s5) if a["type"] == "confirm" and "反向放置" in a.get("message", "") and "贴紧刀架" in a.get("message", ""))
    assert g53_5_i < card_i

    def assert_no_motion(actions):
        for a in actions:
            assert a.get("operation") not in ("home", "jog", "play", "move", "spindle_speed")
            if a.get("operation") == "raw":
                cmd = str(a.get("params", {}).get("command", "")).strip().upper()
                assert not cmd.startswith(("G0", "G1", "G53", "$H")), cmd

    assert_no_motion(s5[card_i + 1:])
    dl_acts = by["mk4_camera_download"]["actions"]
    assert_no_motion(dl_acts)
    snap_i = next(i for i, a in enumerate(dl_acts) if a.get("operation") == "camera_snapshot")
    dl_confirm_i = next(i for i, a in enumerate(dl_acts) if a["type"] == "confirm")
    dl_judge_i = next(i for i, a in enumerate(dl_acts) if a.get("variable") == "judge_cam_download")
    assert snap_i < dl_confirm_i < dl_judge_i
    snap_params = dl_acts[snap_i]["params"]
    assert out["variables"]["camera_host"] == "192.168.4.1"
    assert all(a.get("host") == "${camera_host}" for st in cam_steps for a in st["actions"] if a["type"] == "camera_view")
    assert snap_params["sn"] == "${sn}" and snap_params["host"] == "${camera_host}" and snap_params["port"] == 82
    assert dl_acts[snap_i].get("save_as") == "cam_snapshot"
    assert "${cam_snapshot.path}" in dl_acts[dl_confirm_i]["detail"]
    assert "浏览器打开 192.168.4.1 下载图像" not in dl_acts[dl_confirm_i]["message"]

    calib = by["mk4_camera_calib"]["actions"]
    assert any(a.get("params", {}).get("command") == "VCalStart" for a in calib)
    assert any(a.get("operation") == "vcal_wait" for a in calib)
    cal_msg = next(a["message"] for a in calib if a["type"] == "confirm")
    assert "销钉" in cal_msg and "锚点 1" in cal_msg and "平整水平" in cal_msg and "图卡" in cal_msg


def test_all_enabled_prompts_concise_on_local_script23() -> None:
    from testsystem.compiler import compile_script

    definition = seed_script_definition(ATC_SCRIPT_ID)
    if definition is None:
        pytest.skip(f"种子库里没有脚本 {ATC_SCRIPT_ID}")
    out = atc.patch_atc_flow(definition)
    compile_script(out)
    for step in out["steps"]:
        if step.get("disabled"):
            continue
        for a in step.get("actions") or []:
            if a.get("type") not in ("confirm", "input", "camera_view"):
                continue
            msg = str(a.get("message") or "")
            assert 0 < len(msg) <= 65, (step["id"], msg)
            assert "**" not in msg and "一次做完" not in msg, (step["id"], msg)
            if a.get("input_mode") == "yes_no":
                assert msg.endswith(("？", "?")), (step["id"], msg)


def test_camera_and_laser_clamp_end_to_end_sim(atc_sim_client, tmp_path) -> None:
    client, _database = atc_sim_client
    target_ids = [
        "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual",
        *atc.CAMERA_STEP_IDS, "mk4_camera_calib",
    ]
    fixture = {
        "schema_version": 2, "name": "ATC激光与摄像头仿真", "product_model": "MAKERA_A1S",
        "variables": {"machine_code7": "0100017"},
        "steps": [
            {"type": "test", "id": sid, "name": sid, "protocol": "carvera", "timeout_ms": 120000,
             "on_fail": "continue", "actions": [{"type": "confirm", "message": "旧提示"}]}
            for sid in target_ids
        ],
    }
    patched = atc.patch_atc_flow(fixture)
    for step in patched["steps"]:
        for a in step.get("actions") or []:
            if a.get("operation") == "camera_snapshot":
                a["params"]["save_dir"] = str(tmp_path / "cam_imgs")
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_flow_update"}, json={"definition": {
        "schema_version": 2, "name": "ATC激光与摄像头仿真", "product_model": "MAKERA_A1S",
        "variables": patched["variables"], "steps": patched["steps"],
    }})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "A1SA012601R0100017", "script_id": sid})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": "A1SA012601R0100017", "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    answered: set[str] = set()
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] in ("confirm", "camera_view"):
                action, value = ("camera_view" if popup["kind"] == "camera_view" else "confirm"), None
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

    run = client.get(f"/api/test-runs/{run_id}").json()
    failed = [(i["name"], i.get("message")) for i in run.get("items") or [] if i.get("status") not in ("PASS", "SKIP")]
    assert run["status"] == "PASS", f"激光与摄像头仿真失败：{failed}"
    assert len(run["items"]) == len(target_ids)
    saved_img = tmp_path / "cam_imgs" / "0100017.jpg"
    assert saved_img.is_file() and saved_img.read_bytes()[:2] == b"\xff\xd8"
    cam_item = next(i for i in run["items"] if "下载图像" in i["name"])
    assert any(str(saved_img) in str(p.get("value", "")) for p in cam_item.get("prints") or [])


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
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_flow_update"}, json={"definition": flow})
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


def test_patched_steps_end_to_end_on_simulator(atc_sim_client, monkeypatch, tmp_path) -> None:
    client, database = atc_sim_client
    definition = seed_script_definition(ATC_SCRIPT_ID)
    if definition is None:
        # 种子库快照较旧时还没有这条流程（运行时数据不入 CI），跳过
        pytest.skip(f"种子库里没有脚本 {ATC_SCRIPT_ID}（ATC 机型整机功能初测）")
    patched = atc.patch_atc_flow(definition)
    run_ids = {
        "mk1_fw_upgrade", "mk2_tool_clamp", "mk2_spindle_tool", "mk1_spindle_temp", "mk2_spindle_sound",
        "mk2_spindle_temp", "mk2_tool_loose", "mk1_probe_install",
        "mk1_signal_cover", "mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop", "mk1_probe_laser_power",
        "mk2_wp_wireless_signal", "mk2_ext_in", "mk2_ext_out", "mk4_laser_tool", "mk4_laser_mode",
        "mk4_laser_visual", "mk2_wp_pair", "mk2_led_tool", "mk4_air_visual", "mk2_led_check", "mk2_led_fatigue",
        "mk1_probe_laser_visual", "mk2_wp_laser",
    }
    # 固件项每次都会把 A1SATC 整份 TF 卡内容包覆盖上传到 /sd：换成按流程断言造的合成包（真实包不入库）
    bundle = str(fake_tfcard_bundle(tmp_path))
    # 疲劳 2 分钟与人为保持 sleep 在仿真下缩短（保留真实执行顺序、判定与收尾清理逻辑）
    for step in patched["steps"]:
        if step["id"] not in run_ids:
            continue
        for a in step.get("actions") or []:
            if a.get("operation") == "monitor_motion":
                a["params"]["sim_duration_ms"] = 700
            if a.get("type") == "sleep" and a.get("duration_ms", 0) > 100:
                a["duration_ms"] = 100
            if a.get("operation") == "spindle_speed":
                a["params"]["poll_ms"] = 30
                a["params"]["samples"] = 2
            if a.get("operation") == "upload_tfcard_bundle":
                a["params"]["bundle"] = bundle
    selected = [s for s in patched["steps"] if s.get("id") in run_ids and not s.get("disabled")]
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_flow_update"}, json={"definition": {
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
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] == "confirm":
                action, value = "confirm", None
            elif popup["kind"] == "retry_ask":
                # 失败后询问重测：仿真里不重测，按失败策略收场，让用例尽快带着失败项的信息结束
                action, value = "skip", None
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
    failed = [
        (i["name"], i.get("message"), (i.get("prints") or [])[-3:]) for i in run.get("items") or []
        if i.get("status") not in ("PASS", "SKIP")
    ]
    assert run["status"] == "PASS", f"仿真端到端失败：{json.dumps(failed, ensure_ascii=False)[:2000]}"


def test_led_fatigue_keeps_checkled_until_judge_answered(atc_sim_client, monkeypatch) -> None:
    import testsystem.executor as executor_module

    client, _database = atc_sim_client
    definition = seed_script_definition(ATC_SCRIPT_ID)
    if definition is None:
        pytest.skip(f"种子库里没有脚本 {ATC_SCRIPT_ID}")

    patched = atc.patch_atc_flow(definition)
    step = next(s for s in patched["steps"] if s["id"] == "mk2_led_fatigue")
    for a in step["actions"]:
        if a.get("operation") == "monitor_motion":
            a["params"]["sim_duration_ms"] = 600
        if a.get("type") == "sleep":
            a["duration_ms"] = 20

    protos: list = []
    orig_create = executor_module.create_protocol

    def track_create(kind, config):
        p = orig_create(kind, config)
        protos.append(p)
        return p

    monkeypatch.setattr(executor_module, "create_protocol", track_create)
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_flow_update"}, json={"definition": {
        "schema_version": 1, "name": "LED疲劳判后关灯测试", "product_model": "MAKERA_A1S", "steps": [step],
    }})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "A1SA012601R0100099", "script_id": sid})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": "A1SA012601R0100099", "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    def sims():
        return [
            p._io.device for p in protos
            if getattr(p, "_io", None) is not None and hasattr(p._io, "device")
        ]

    answered = False
    saw_red_while_prompt = False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["kind"] == "confirm":
                action, value = "confirm", None
            elif popup.get("input_mode") == "yes_no":
                if answered:
                    continue
                devices = sims()
                assert devices and all(d.checkled for d in devices), "判定弹窗出现时不应已退出 check_led"
                assert all(d.state == "Idle" for d in devices), "判定弹窗出现时运动应已停止回 Idle"
                saw_red_while_prompt = True
                action, value = "input", 1
            else:
                action, value = "input", 1
            resp = client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popup["id"], "action": action, "value": value},
            )
            if resp.status_code in (200, 409) and popup.get("input_mode") == "yes_no":
                answered = True
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)

    run = client.get(f"/api/test-runs/{run_id}").json()
    assert run["status"] == "PASS", run
    assert saw_red_while_prompt and answered
    assert sims() and all(not d.checkled for d in sims()), "判定完成后灯条自检应已退出"


def test_laser_visual_judge_no_exits_laser_before_fail(atc_sim_client, monkeypatch) -> None:
    """激光弱光目视选「否」判失败时，laser.mode / laser.test 必须已经退出为 0。"""
    import testsystem.executor as executor_module

    client, database = atc_sim_client
    definition = seed_script_definition(ATC_SCRIPT_ID)
    if definition is None:
        pytest.skip(f"种子库里没有脚本 {ATC_SCRIPT_ID}")

    protos: list = []
    orig_create = executor_module.create_protocol

    def track_create(kind, config):
        p = orig_create(kind, config)
        protos.append(p)
        return p

    monkeypatch.setattr(executor_module, "create_protocol", track_create)

    patched = atc.patch_atc_flow(definition)
    step = next(s for s in patched["steps"] if s["id"] == "mk4_laser_visual")
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_atc_flow_update"}, json={"definition": {
        "schema_version": 1, "name": "激光判否测试", "product_model": "MAKERA_A1S", "steps": [step],
    }})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "A1SA012601R0100023", "script_id": sid})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": "A1SA012601R0100023", "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    answered: set[str] = set()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] == "confirm":
                action, value = "confirm", None
            elif popup["kind"] == "input":
                action, value = "input", 0  # yes_no 选「否」
            elif popup["kind"] == "retry_ask":
                action, value = "skip", None  # 失败询问弹窗选「不重测」，按 on_fail=continue 记失败收场
            else:
                action, value = "continue", None
            resp = client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popup["id"], "action": action, "value": value},
            )
            if resp.status_code in (200, 409):
                answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)

    run = client.get(f"/api/test-runs/{run_id}").json()
    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["status"] == "FAIL" and "目视不合格" in str(item.get("message") or ""), item.get("message")
    assert protos and all(p._io.device.laser["mode"] == 0 and p._io.device.laser["test"] == 0 for p in protos)
