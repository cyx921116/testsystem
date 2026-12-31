"""Makera A1S 初测（id=23）与校准标定副本（id=22）员工安全红色警示与防护增强专项测试。"""
from __future__ import annotations

import copy
import importlib.util
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import compile_script, lint_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
SEED_DB = ROOT / "src" / "data" / "testsystem.db"


def _load_data_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "data" / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


safety = _load_data_module("a1s_safety_warnings", "a1s_safety_warnings.py")
cal_updater = _load_data_module("update_a1s_atc_calibration_flow", "update_a1s_atc_calibration_flow.py")
safety_updater = _load_data_module("update_a1s_safety_flows", "update_a1s_safety_flows.py")


def _read_db_script(sid: int) -> dict:
    conn = sqlite3.connect(f"file:{SEED_DB.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = ?", (sid,)).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


def _walk_tests(nodes: list[dict]):
    for n in nodes:
        if n.get("type") == "test":
            yield n
        elif n.get("type") == "condition":
            yield from _walk_tests(n.get("then") or [])
            yield from _walk_tests(n.get("else") or [])


def _red_confirms(flow: dict) -> list[tuple[str, dict]]:
    out = []
    for t in _walk_tests(flow["steps"]):
        for a in t["actions"]:
            if a.get("type") == "confirm":
                out.append((t["id"], a))
    return out


def _is_red_warn(a: dict) -> bool:
    return a.get("type") == "confirm" and str(a.get("message", "")).startswith("[red]")


def test_atc_safety_idempotent_structure_and_prompt_rules():
    stored = _read_db_script(23)
    # 库内脚本 23 已经应用过安全增强；再次应用必须完全幂等且不改结构/禁用项
    snapshot = copy.deepcopy(stored)
    again = safety.apply_safety_to_atc(stored)
    assert stored == snapshot, "apply_safety_to_atc 不得原地改传入字典"
    assert again == stored, "脚本 23 已增强定义再次应用安全 pass 应完全幂等"

    assert again["name"] == "Makera A1S ATC机型整机功能初测"
    assert len(again["steps"]) == len(stored["steps"]) == 70
    assert [s["id"] for s in again["steps"]] == [s["id"] for s in stored["steps"]]
    assert [s["name"] for s in again["steps"]] == [s["name"] for s in stored["steps"]]
    assert [bool(s.get("disabled")) for s in again["steps"]] == [bool(s.get("disabled")) for s in stored["steps"]]

    # 禁用项完全不被插入动作或弹窗
    for s0, s1 in zip(stored["steps"], again["steps"]):
        if s0.get("disabled"):
            assert s0 == s1

    compiled = compile_script(again)
    lint = lint_script(compiled)
    # 只允许基线已有的 tool_sensor_power_off 滞后读 1 条提醒（确认我们没引入新 lint）
    base_lint = lint_script(compile_script(stored))
    assert len(lint) <= len(base_lint) and len(lint) <= 1, lint

    red = [a for _, a in _red_confirms(again) if _is_red_warn(a)]
    assert len(red) >= 30
    for a in red:
        safety.check_red_warning_message(str(a["message"]))
        assert a.get("detail") and "**" not in str(a["message"])

    # 所有启用步骤原有非 confirm 弹窗格式仍满足提示精简规则；新增红警 input yes_no 以问号结尾
    for s in again["steps"]:
        if s.get("disabled"):
            continue
        for a in s.get("actions") or []:
            if a.get("type") == "input":
                msg = str(a["message"])
                assert len(msg) <= 65 and "**" not in msg
                if a.get("input_mode") == "yes_no":
                    assert msg.endswith("？")


def test_atc_safety_placements_signal_timing_and_cleanups():
    flow = _read_db_script(23)
    by = {t["id"]: t for t in _walk_tests(flow["steps"])}

    # 精确逐项检查红色警示落在对应危险源之前
    checks = [
        ("mk2_spindle_5k", lambda a: a.get("operation") == "spindle_speed"),
        ("mk2_spindle_24k", lambda a: a.get("operation") == "spindle_speed"),
        ("sp_tool_empty_clamp", lambda a: a.get("params", {}).get("command") == "M490.1"),
        ("sp_tool_switch_clamp", lambda a: a.get("params", {}).get("command") == "M490.2"),
        ("mk2_tool_loose", lambda a: a.get("params", {}).get("command") == "M490.2"),
        ("mk1_probe_install", lambda a: a.get("params", {}).get("command") == "M490.1"),
        ("mk4_laser_tool", lambda a: a.get("params", {}).get("command") == "M490.2"),
        ("mk2_led_tool", lambda a: a.get("params", {}).get("command") == "M490.2"),
        ("mk4_finish_install", lambda a: a.get("params", {}).get("command") == "M490.2"),
        ("mk1_spindle_fan", lambda a: a.get("operation") == "spindle_fan_on"),
        ("mk1_power_fan", lambda a: a.get("operation") == "vacuum_on"),
        ("mk1_cabin_fan", lambda a: a.get("operation") == "machine_fan_on"),
        ("mk2_ext_out", lambda a: a.get("operation") == "ext_out_on"),
        ("mk1_probe_laser_visual", lambda a: a.get("operation") == "tool_sensor_power_on"),
        ("mk2_wp_laser", lambda a: a.get("params", {}).get("command") == "M494.0"),
        ("mk4_laser_mode", lambda a: a.get("operation") == "laser_enter"),
        ("mk4_laser_visual", lambda a: a.get("operation") == "laser_enter"),
        ("mk4_air_echo", lambda a: a.get("operation") == "air_blow_on"),
        ("mk4_air_visual", lambda a: a.get("operation") == "air_blow_on"),
        ("mk1_fw_upgrade", lambda a: a.get("operation") == "firmware_upgrade"),
        ("mk1_sd_reload", lambda a: a.get("operation") == "reset"),
        ("mk1_home", lambda a: a.get("operation") == "home"),
        ("mk4_camera_table_rack", lambda a: a.get("operation") == "home"),
        ("mk4_camera_calib", lambda a: a.get("params", {}).get("command") == "VCalStart"),
        ("mk2_led_fatigue", lambda a: a.get("operation") == "play"),
    ]
    for sid, hazard_pred in checks:
        acts = by[sid]["actions"]
        w_idx = next(i for i, a in enumerate(acts) if _is_red_warn(a))
        h_idx = next(i for i, a in enumerate(acts) if hazard_pred(a))
        assert w_idx < h_idx, f"{sid} 红色警示未在危险动作之前：w={w_idx}, h={h_idx}"

    # 信号监测项：signal_check 紧邻的最近 confirm 仍是「保持约1秒」操作提示（不被红警抢占时序说明）
    for sid in ("mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop", "mk2_wp_wireless_signal", "mk2_ext_in"):
        acts = by[sid]["actions"]
        sc_i = next(i for i, a in enumerate(acts) if a.get("operation") == "signal_check")
        prev_c = next(a for a in reversed(acts[:sc_i]) if a["type"] == "confirm")
        assert "保持约1秒" in str(prev_c["message"]), (sid, prev_c["message"])

    # 主轴 10000 转运行中观察弹窗本身即带红字禁拉电源线警示，且判定在停主轴后
    snd = by["mk2_spindle_sound"]["actions"]
    run_c = next(a for a in snd if a.get("type") == "confirm" and "10000 转" in str(a.get("message")))
    assert run_c["message"].startswith("[red]") and "手拉电源线" in run_c["message"]
    assert "严禁" in str(run_c.get("detail")) and "电源线" in str(run_c.get("detail"))
    off_i = next(i for i, a in enumerate(snd) if a.get("operation") == "spindle_off")
    jdg_i = next(i for i, a in enumerate(snd) if a.get("variable") == "judge_spindle_sound")
    assert off_i < jdg_i

    # cleanup_actions：主轴/风扇/集尘器异常与中止时自动关闭，且不含任何交互弹窗
    expected_cleanup = {
        "mk2_spindle_5k": "spindle_off", "mk2_spindle_10k": "spindle_off",
        "mk2_spindle_20k": "spindle_off", "mk2_spindle_24k": "spindle_off",
        "mk2_spindle_sound": "spindle_off",
        "mk1_spindle_fan": "spindle_fan_off", "mk1_power_fan": "vacuum_off",
        "mk1_cabin_fan": "machine_fan_off", "mk2_ext_out": "ext_out_off",
        "mk4_laser_visual": "laser_exit", "mk4_air_visual": "air_blow_off",
    }
    for sid, op in expected_cleanup.items():
        cl = by[sid].get("cleanup_actions") or []
        assert any(c.get("operation") == op for c in cl), (sid, op, cl)
        assert all(c.get("type") == "execute" for c in cl) and len(cl) <= 20

    # 新功能 manual_jog：摄像头标尺项 G53 停稳后、放图卡前；下一项抓图项无任何运动指令保证图卡不位移
    scale = by["mk4_camera_scale"]["actions"]
    mj_i = next(i for i, a in enumerate(scale) if a.get("type") == "manual_jog")
    g53_i = next(i for i, a in enumerate(scale) if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("G53"))
    wm_i = next(i for i, a in enumerate(scale) if a.get("operation") == "wait_motion")
    place_i = next(i for i, a in enumerate(scale) if a.get("type") == "confirm" and "测试图卡反向放置" in str(a["message"]))
    assert g53_i < wm_i < mj_i < place_i
    dl_ops = [a.get("operation") for a in by["mk4_camera_download"]["actions"] if a.get("type") == "execute"]
    assert not set(dl_ops) & {"move", "move_machine", "goto", "home", "raw"}


def test_cal_safety_structure_and_hazard_order():
    flow = cal_updater.transform_flow(
        {
            "schema_version": 2, "name": "Makera A1S ATC机型校准标定", "product_model": "05-MA_A1S",
            "station_code": "002", "variables": {}, "subflows": {}, "max_retests": 10, "steps": [],
        },
        _read_db_script(23),
    )
    compiled = compile_script(flow)
    assert lint_script(compiled) == []
    all_confirms = [a for st in _walk_tests(compiled["steps"]) for a in st["actions"] if a.get("type") == "confirm"]
    assert len(all_confirms) == 24
    for a in all_confirms:
        assert _is_red_warn(a)
        safety.check_red_warning_message(str(a["message"]))

    # 电机阻挡：红色高危警示紧邻阻挡运动 send 指令之前
    by = {t["id"]: t for t in _walk_tests(compiled["steps"])}
    for sid in ("mk4_motor_block_x", "mk4_motor_block_y", "mk4_motor_block_z"):
        acts = by[sid]["actions"]
        send_i = next(i for i, a in enumerate(acts) if a.get("type") == "send")
        assert acts[send_i - 1]["type"] == "confirm" and _is_red_warn(acts[send_i - 1]), sid

    # 两次生成完全一致（含安全增强）
    again = cal_updater.transform_flow(
        {
            "schema_version": 2, "name": "Makera A1S ATC机型校准标定", "product_model": "05-MA_A1S",
            "station_code": "002", "variables": {}, "subflows": {}, "max_retests": 10, "steps": [],
        },
        _read_db_script(23),
    )
    assert again == flow


def _seed_sim_db(tmp_path: Path, flow: dict) -> tuple[Database, Path, str]:
    db_path = tmp_path / "safety-sim.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg.update({"transport": "simulator", "model": "A1SATC"})
    with db.transaction() as c:
        c.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    compiled = compile_script(flow)
    now = utc_now()
    with db.transaction() as c:
        cur = c.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], compiled["product_model"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)
        c.execute("INSERT INTO products(sn, product_model, first_seen_at) VALUES ('A1SATC0100099', ?, ?)", (compiled["product_model"], now))
        run_id = new_id("run")
        c.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, ?, 1, ?, '001', 'tester', 'RUNNING', 1, 0, ?)",
            (run_id, "A1SATC0100099", compiled["product_model"], script_id, json_dumps(compiled), now),
        )
    return db, db_path, run_id


def test_atc_safety_subset_end_to_end_sim_with_red_popups(tmp_path: Path, monkeypatch):
    full = _read_db_script(23)
    subset_ids = [
        "mk2_spindle_5k", "mk2_spindle_sound", "mk2_tool_loose", "mk1_probe_install",
        "mk1_spindle_fan", "mk1_power_fan", "mk1_cabin_fan",
        "mk1_signal_probe", "mk1_signal_calib", "mk1_signal_estop",
        "mk2_wp_laser", "mk2_ext_out",
        "mk4_laser_tool", "mk4_laser_mode", "mk4_laser_visual", "mk4_air_visual",
        "mk4_camera_scale",
    ]
    subset = copy.deepcopy(full)
    subset["steps"] = [s for s in full["steps"] if s.get("id") in subset_ids and s.get("type") == "test"]
    assert len(subset["steps"]) == len(subset_ids)

    # 仿真提速与机位/相机快照控制（不改变动作顺序与判定语义）
    for st in subset["steps"]:
        for a in st["actions"]:
            if a.get("type") == "sleep":
                a["duration_ms"] = max(30, int(a["duration_ms"]) // 20)
            if a.get("operation") == "spindle_speed":
                a["params"]["poll_ms"] = 20
                a["params"]["samples"] = 2
            if a.get("operation") == "signal_check":
                a["params"]["poll_ms"] = 15
            if a.get("type") == "camera_view":
                a["save_snapshot"] = False

    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        self.tool_number = 1
        self.clamp_status = "CLAMPED"

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    db, _, run_id = _seed_sim_db(tmp_path, subset)
    tests_by_id = {t["id"]: t for t in _walk_tests(subset["steps"])}

    executor = ExecutorClass(db)
    stop = threading.Event()
    confirm_msgs: list[str] = []
    mj_count = 0
    failures: list[str] = []
    errors: list[str] = []

    def answer_loop():
        nonlocal mj_count
        seen = set()
        try:
            while not stop.is_set():
                for item in executor.interaction_states(run_id):
                    if item["id"] in seen:
                        continue
                    seen.add(item["id"])
                    kind = item["kind"]
                    if kind in ("confirm", "camera_view"):
                        if kind == "confirm":
                            confirm_msgs.append(str(item["message"]))
                        executor.interaction_response(run_id, item["id"], kind, None)
                    elif kind == "manual_jog":
                        executor.manual_jog(run_id, item["id"], "status", {})
                        executor.interaction_response(run_id, item["id"], "manual_jog", None)
                        mj_count += 1
                    elif kind == "retry_ask":
                        failures.append(str(item.get("message")))
                        executor.interaction_response(run_id, item["id"], "skip", None)
                    elif kind == "continue_ask":
                        failures.append(str(item.get("message")))
                        executor.interaction_response(run_id, item["id"], "continue", None)
                    elif kind == "input":
                        msg = str(item.get("message", ""))
                        step_id = str(item.get("item_path", "")).split("/")[-1]
                        ins = [a for a in tests_by_id.get(step_id, {}).get("actions", []) if a.get("type") == "input"]
                        matched = next((a for a in ins if a["message"] == msg), None)
                        if matched and matched.get("input_mode") == "text":
                            val: object = "WP10112601P03157"
                        elif item.get("input_mode") == "text":
                            val = "WP10112601P03157"
                        else:
                            val = 1
                        executor.interaction_response(run_id, item["id"], "input", val)
                time.sleep(0.03)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    th = threading.Thread(target=answer_loop, daemon=True)
    th.start()
    try:
        executor._run_safely(run_id)
    finally:
        stop.set()
        th.join(timeout=3)

    run = db.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    items = db.all("SELECT item_id, status, message FROM test_items WHERE run_id = ?", (run_id,))
    failed = [tuple(r) for r in items if r["status"] != "PASS"]
    assert not errors and not failures and not failed and run["status"] == "PASS", (
        errors, failures, failed, run["error"],
    )
    expected_red = sum(
        1 for st in subset["steps"] for a in st["actions"] if _is_red_warn(a)
    )
    expected_all_confirms = sum(
        1 for st in subset["steps"] for a in st["actions"] if a.get("type") == "confirm"
    )
    red_msgs = [m for m in confirm_msgs if m.startswith("[red]")]
    assert expected_red >= 15
    assert len(confirm_msgs) == expected_all_confirms, (len(confirm_msgs), expected_all_confirms)
    assert len(red_msgs) == expected_red, (len(red_msgs), expected_red)
    for m in red_msgs:
        safety.check_red_warning_message(m)
    assert mj_count == 1
