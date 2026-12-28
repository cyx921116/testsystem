"""「Makera A1S 校准标定（副本）」（id=22）高亮+条件夹松刀+全自动判定专项测试。"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import compile_script, lint_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.protocols import CarveraProtocol
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "data" / "update_a1s_atc_calibration_flow.py"

# 与 src/testsystem/frontend/src/lib/promptFormat.ts 的 TOKEN_RE 完全一致（非捕获组内 backref \1）
TOKEN_RE = re.compile(r"\[(red|orange|yellow|green|cyan|blue)\]([\s\S]*?)\[\/(?:\1)?\]|\*\*([\s\S]*?)\*\*", re.I)


def _load_updater():
    spec = importlib.util.spec_from_file_location("update_a1s_atc_calibration_flow", UPDATER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


updater = _load_updater()


def _atc_fixture() -> dict:
    return json.loads(
        (ROOT / "tests" / "fixtures" / "a1s_atc_script23_shared.json").read_text(encoding="utf-8")
    )["definition"]


def _base_flow() -> dict:
    return {
        "schema_version": 2,
        "name": "Makera A1S 校准标定（副本）",
        "product_model": "05-MA_A1S",
        "station_code": "002",
        "variables": {},
        "subflows": {},
        "max_retests": 10,
        "steps": [],
    }


def _transformed() -> dict:
    return updater.transform_flow(_base_flow(), _atc_fixture())


def _iter_test_nodes(nodes: list[dict]):
    for n in nodes:
        if n.get("type") == "test":
            yield n
        elif n.get("type") == "condition":
            yield from _iter_test_nodes(n.get("then") or [])
            yield from _iter_test_nodes(n.get("else") or [])


def _all_tests(flow: dict) -> dict[str, dict]:
    return {n["id"]: n for n in _iter_test_nodes(flow["steps"])}


def _top_test(flow: dict, sid: str) -> dict:
    return next(s for s in flow["steps"] if s.get("type") == "test" and s["id"] == sid)


def _top_cond(flow: dict, cid: str) -> dict:
    return next(s for s in flow["steps"] if s.get("type") == "condition" and s["id"] == cid)


def _ops(step: dict) -> list[str]:
    return [a["operation"] for a in step["actions"] if a.get("type") == "execute"]


def _raw_cmds(step: dict) -> list[str]:
    return [
        a["params"]["command"] for a in step["actions"]
        if a.get("type") == "execute" and a.get("operation") == "raw"
    ]


def _moves(step: dict) -> list[dict]:
    return [a["params"] for a in step["actions"] if a.get("type") == "execute" and a.get("operation") == "move"]


def _asserts(step: dict) -> list[dict]:
    return [a for a in step["actions"] if a.get("type") == "assert"]


def _parse_segments(text: str) -> list[tuple[str, bool]]:
    segs: list[tuple[str, bool]] = []
    last = 0
    for m in TOKEN_RE.finditer(text):
        if m.start() > last:
            segs.append((text[last:m.start()], False))
        segs.append((m.group(2) if m.group(1) is not None else m.group(3), True))
        last = m.end()
    if last < len(text):
        segs.append((text[last:], False))
    return segs or [(text, False)]


def test_transform_idempotent_and_station_binding_preserved():
    base = _base_flow()
    snapshot = copy.deepcopy(base)
    atc_base = _atc_fixture()
    atc_snapshot = copy.deepcopy(atc_base)
    once = updater.transform_flow(base, atc_base)
    twice = updater.transform_flow(once, atc_base)
    assert base == snapshot and atc_base == atc_snapshot
    assert once == twice
    assert once["schema_version"] == 2
    assert once["name"] == "Makera A1S 校准标定（副本）"
    assert once["product_model"] == "05-MA_A1S"
    assert once["station_code"] == "002"
    assert once["subflows"] == {} and once["max_retests"] == 10

    # 若来源流程工站被改为其它工站，必须保留来源的工站归属而不是覆盖成脚本 23 的 001
    moved = dict(base, station_code="005")
    assert updater.transform_flow(moved, atc_base)["station_code"] == "005"

    compiled = compile_script(once)
    assert lint_script(compiled) == []
    tests = list(_iter_test_nodes(compiled["steps"]))
    assert all(1 <= len(t["actions"]) <= 50 for t in tests)


def test_highlight_markup_clean_and_all_prompts_highlighted():
    flow = _transformed()
    prompt_count = 0
    for st in _iter_test_nodes(flow["steps"]):
        for a in st["actions"]:
            if a.get("type") not in ("input", "confirm"):
                continue
            prompt_count += 1
            segs = _parse_segments(str(a["message"]))
            visible = "".join(t for t, _ in segs)
            assert any(h for _, h in segs), (st["id"], a["message"])
            assert "**" not in visible, (st["id"], a["message"])
            assert not re.search(r"\[/?(red|orange|yellow|green|cyan|blue)\]", visible, re.I), (st["id"], a["message"])
            assert 0 < len(visible.strip()) <= 60, (st["id"], len(visible), visible)
            detail = str(a.get("detail") or "")
            if detail:
                d_vis = "".join(t for t, _ in _parse_segments(detail))
                assert "**" not in d_vis and not re.search(r"\[/?(red|orange|yellow|green|cyan|blue)\]", d_vis, re.I)
    assert prompt_count > 50


def test_zero_confirm_popups_and_inputs_operator_only():
    flow = _transformed()
    by_id = _all_tests(flow)
    numeric_vars = set()
    for st in by_id.values():
        for a in st["actions"]:
            assert a.get("type") != "confirm", (st["id"], a.get("message"))
            if a.get("type") != "input":
                continue
            assert a["input_mode"] in ("number", "yes_no")
            if a["input_mode"] == "yes_no":
                assert a["min"] == 0 and a["max"] == 1
            else:
                assert a.get("unit") == "mm"
                numeric_vars.add(a["variable"])
            # 同一测试项内必须有直接断言，或参与 calc 求差/求绝对值后由 calc 结果统一判限
            direct = any(x.get("type") == "assert" and x.get("actual") == a["variable"] for x in st["actions"])
            used_in_calc = any(
                x.get("type") == "calc" and a["variable"] in str(x.get("expression", ""))
                and any(y.get("type") == "assert" and y.get("actual") == x.get("variable") for y in st["actions"])
                for x in st["actions"]
            )
            assert direct or used_in_calc, (st["id"], a["variable"])
    assert len(numeric_vars) == 31

    # 纯自动项：预检、固件升级、归零、刀号识别、摄像头标定外的刀架偏移、5轴、出厂默认保存均 0 弹窗
    for sid in ("mk1_precheck", "mk1_fw_upgrade", "mk1_home", "mk2_5th_axis", "mk4_atc_toolrack",
                "mk4_factory_defaults", "t1_start_detect", "t3_mid_detect", "empty_after_t3_detect",
                "t0_probe_detect", "empty_finish_detect", "t1_start_already_t1", "empty_after_t3_already_empty",
                "empty_finish_already_empty"):
        assert not any(a["type"] in ("input", "confirm") for a in by_id[sid]["actions"]), sid


def test_spindle_clamp_release_condition_logic():
    flow = _transformed()
    tests = _all_tests(flow)

    # 全流程刀序拓扑：T1 → T3（垂直度+对刀回差连用）→ 空刀窗口 → T0 → 收尾空刀
    top_ids = [n["id"] for n in flow["steps"]]
    assert top_ids.index("t1_start_cond_is_target") < top_ids.index("mk2_spindle_runout")
    assert top_ids.index("mk2_spindle_runout") < top_ids.index("t3_mid_cond_is_target")
    assert top_ids.index("t3_mid_cond_is_target") < top_ids.index("mk2_squareness_x")
    assert top_ids.index("mk2_squareness_x") < top_ids.index("mk2_squareness_y") < top_ids.index("mk3_calib_repeat")
    assert top_ids.index("mk3_calib_repeat") < top_ids.index("empty_after_t3_cond_is_empty")
    empty_start = top_ids.index("empty_after_t3_cond_is_empty")
    empty_end = top_ids.index("t0_probe_cond_is_target")
    empty_window_ids = top_ids[empty_start:empty_end]
    for must_inside in (
        "mk3_backlash_xn", "mk3_backlash_zp", "mk3_x_parallel", "mk3_y_parallel",
        "mk3_home_repeat_x", "mk3_home_repeat_z", "mk3_screw_noise",
        "mk2_rotary_360", "mk2_5th_axis", "mk4_usb_charge", "mk4_manual_calib",
        "mk4_anchor_calib", "mk4_atc_toolrack", "mk4_camera_calib",
    ):
        assert must_inside in empty_window_ids, must_inside
    assert top_ids.index("mk4_camera_calib") < top_ids.index("t0_probe_cond_is_target") < top_ids.index("mk4_probe_repeat")
    assert top_ids.index("mk4_factory_defaults") < top_ids.index("empty_finish_cond_is_empty") < top_ids.index("mk4_finish_install")

    # 三个目标刀识别：condition 引用前置 status 的 tool.number，三分支齐全
    for tag, target in (("t1_start", 1), ("t3_mid", 3), ("t0_probe", 0)):
        c = _top_cond(flow, f"{tag}_cond_is_target")
        assert c["condition"] == {"actual": f"{tag}_st.tool.number", "operator": "equals", "expected": target}
        assert len(c["then"]) == 1
        al = c["then"][0]
        assert "M490.2" not in _raw_cmds(al) and "M490.1" not in _raw_cmds(al)
        assert not any(a["type"] in ("input", "confirm") for a in al["actions"])
        assert any(a.get("actual", "").endswith(".tool.number") and a.get("expected") == target for a in _asserts(al))

        c2 = c["else"][0]
        assert c2["type"] == "condition"
        assert c2["condition"]["operator"] == "equals" and c2["condition"]["expected"] == -1

        ec = c2["then"][0]
        assert "M490.1" in _raw_cmds(ec) and "M490.2" not in _raw_cmds(ec)
        m4901_i = next(i for i, a in enumerate(ec["actions"]) if a.get("params", {}).get("command") == "M490.1")
        assert any(a.get("type") == "input" and a.get("input_mode") == "yes_no"
                   for a in ec["actions"][:m4901_i])
        assert [a["params"]["tool"] for a in ec["actions"] if a.get("operation") == "set_tool_number"] == [target]

        sw_step = c2["else"][0]
        cmds = _raw_cmds(sw_step)
        assert cmds.count("M490.2") == 1 and cmds.count("M490.1") == 1
        assert cmds.index("M490.2") < cmds.index("M490.1")
        acts = sw_step["actions"]
        loose_i = next(i for i, a in enumerate(acts) if a.get("params", {}).get("command") == "M490.2")
        clamp_i = next(i for i, a in enumerate(acts) if a.get("params", {}).get("command") == "M490.1")
        # 移表（手离主轴）在机床 goto 之前；扶稳在 M490.2 之前；换新刀在 M490.1 之前，且紧跟 ==1 安全断言
        goto_i = next(i for i, a in enumerate(acts) if a.get("operation") == "goto")
        for var, before_i in (
            (f"{tag}_sw_clear_gauge", goto_i),
            (f"{tag}_sw_hold_old", loose_i),
            (f"{tag}_sw_swap_in", clamp_i),
        ):
            in_i = next(i for i, a in enumerate(acts) if a.get("variable") == var)
            assert in_i < before_i
            assert acts[in_i + 1].get("type") == "assert" and acts[in_i + 1]["actual"] == var and acts[in_i + 1]["expected"] == 1
        assert [a["params"]["tool"] for a in acts if a.get("operation") == "set_tool_number"] == [-1, target]

    # 两处卸刀转空刀：已空刀零动作，非空刀只发一次 M490.2 松刀不夹刀
    for tag in ("empty_after_t3", "empty_finish"):
        c = _top_cond(flow, f"{tag}_cond_is_empty")
        assert c["condition"] == {"actual": f"{tag}_st.tool.number", "operator": "equals", "expected": -1}
        al = c["then"][0]
        assert "M490.2" not in _raw_cmds(al) and "M490.1" not in _raw_cmds(al)
        assert not any(a["type"] in ("input", "confirm") for a in al["actions"])
        lo = c["else"][0]
        assert _raw_cmds(lo) == ["M490.2"]
        assert [a["params"]["tool"] for a in lo["actions"] if a.get("operation") == "set_tool_number"] == [-1]
        _ = tests


def test_excel_precision_and_archive_rules():
    flow = _transformed()
    tests = _all_tests(flow)

    runout = tests["mk2_spindle_runout"]
    assert [a["params"]["rpm"] for a in runout["actions"] if a.get("operation") == "spindle_speed"] == [200]
    assert [(m["axis"], m["distance"]) for m in _moves(runout)] == [("Z", -40), ("Z", 40)]
    off_idx = _ops(runout).index("spindle_off")
    out_idx = next(i for i, a in enumerate(runout["actions"]) if a.get("actual") == "meas_runout")
    assert off_idx < out_idx

    for sid in ("mk2_squareness_x", "mk2_squareness_y"):
        st = tests[sid]
        mv = [(m["axis"], m["distance"], m["feed"]) for m in _moves(st)]
        assert ("Z", -50, 200) in mv and ("Z", 50, 200) in mv
        assert any(a.get("expected") == [0, 0.2] for a in _asserts(st))

    cal2 = tests["mk3_calib_repeat"]
    assert _ops(cal2).count("calibrate_tool") == 2
    assert any(a.get("expected") == [0, 0.015] for a in _asserts(cal2))

    for sid in ("mk3_backlash_xn", "mk3_backlash_xp", "mk3_backlash_yn", "mk3_backlash_yp",
                "mk3_backlash_zn", "mk3_backlash_zp"):
        st = tests[sid]
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))
        nums = [a for a in st["actions"] if a.get("type") == "input"]
        assert len(nums) == 2  # 起止两次打表读数自动相减
    for sid in ("mk3_home_repeat_x", "mk3_home_repeat_y", "mk3_home_repeat_z"):
        st = tests[sid]
        assert _ops(st).count("home") == 2
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))

    assert any(m["distance"] == -250 and m["feed"] == 1000 for m in _moves(tests["mk3_x_parallel"]))
    assert any(m["distance"] == -180 and m["feed"] == 1000 for m in _moves(tests["mk3_y_parallel"]))

    pr = tests["mk4_probe_repeat"]
    assert _ops(pr).count("calibrate_tool") == 6
    assert any(a.get("expected") == [0, 0.02] for a in _asserts(pr))

    m376 = tests["mk4_x_straightness"]
    assert _raw_cmds(m376) == ["M376"]
    assert [a["params"]["tool"] for a in m376["actions"] if a.get("operation") == "set_tool_number"] == [0]
    writes = [a["params"]["path"] for a in m376["actions"] if a.get("operation") == "write_local_file"]
    assert len(writes) == 2 and all("直线度补偿.txt" in p and "${m376_sn7}" in p for p in writes)
    assert any(a.get("expected") == [0, 0.2] for a in _asserts(m376))
    assert any(a.get("expected") == [0, 0.03] for a in _asserts(tests["mk4_x_recheck"]))

    flat = tests["mk4_flatness"]
    swo = next(a for a in flat["actions"] if a.get("operation") == "set_work_origin")
    assert swo["params"] == {"x": "${flat_ox}", "y": "${flat_oy}"}
    calcs = {a["variable"]: a["expression"] for a in flat["actions"] if a["type"] == "calc"}
    assert calcs["flat_ox"].endswith("- 8") and calcs["flat_oy"].endswith("- 8")
    assert "I5J5" in _raw_cmds(flat)[0] and "A250B125" in _raw_cmds(flat)[0]
    assert any(a.get("actual") == "meas_flat_dev" and a.get("expected") == [0, 0.2] for a in _asserts(flat))

    cam = _top_test(flow, "mk4_camera_calib")
    assert "VCalStart" in _raw_cmds(cam) and "vcal_wait" in _ops(cam)
    assert any(a.get("actual") == "${vcal_result.state}" and a.get("expected") == "succeeded" for a in _asserts(cam))

    lead = tests["mk4_leadscrew_comp"]
    lead_err_asserts = [a for a in _asserts(lead) if a.get("expected") == [0, 0.02]]
    assert len(lead_err_asserts) == 3

    all_exec_ops = [op for t in tests.values() for op in _ops(t)]
    assert "config_default" in all_exec_ops and "config_restore" not in all_exec_ops
    assert "upload_tfcard_bundle" not in all_exec_ops


def test_move_machine_soft_limits_and_m490_idle():
    flow = _transformed()
    for st in _iter_test_nodes(flow["steps"]):
        for i, a in enumerate(st["actions"]):
            if a.get("operation") == "move_machine":
                ax, pos = a["params"]["axis"], a["params"]["position"]
                if ax in CarveraProtocol.MACHINE_SOFT_LIMITS:
                    lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS[ax]
                    assert lo <= pos <= hi, (st["id"], ax, pos)
            if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("M490."):
                following = st["actions"][i + 1:i + 6]
                assert any(x.get("operation") == "wait_for" and x["params"].get("path") == "state"
                           and x["params"].get("expected") == "Idle" for x in following), st["id"]


def _seed_sim_protocol(db: Database, export_root: Path) -> None:
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg.update({
        "transport": "simulator",
        "version": "0.0.14.0.0.10",
        "model": "A1SATC",
        "local_export_root": str(export_root),
    })
    with db.transaction() as connection:
        connection.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))


def _scaled_flow(compiled: dict) -> dict:
    flow = copy.deepcopy(compiled)
    for st in _iter_test_nodes(flow["steps"]):
        for a in st["actions"]:
            if a.get("type") == "sleep":
                a["duration_ms"] = max(5, int(a["duration_ms"]) // 200)
            if a.get("operation") == "signal_check":
                a["params"]["poll_ms"] = 20
            if a.get("operation") == "vcal_wait":
                a["params"]["poll_ms"] = 200
    return flow


def _install_sim_patches(monkeypatch, stats: dict, start_tool: int) -> None:
    orig_init = CarveraDeviceSim.__init__
    orig_send = CarveraProtocol.send
    orig_exec = CarveraProtocol.execute
    blocks = {
        "G91G1X30F300": ("X", 8.0, 22),
        "G91G1Y30F300": ("Y", 8.0, 23),
        "G91G1Z-20F200": ("Z", -8.0, 24),
    }

    def wrapped_init(self, config):
        orig_init(self, config)
        self.tool_number = start_tool
        self.clamp_status = "LOOSED" if start_tool == -1 else "CLAMPED"

    def sim_send(self, data, encoding=None, options=None):
        res = orig_send(self, data, encoding, options)
        cmd = str(data).strip()
        if cmd in blocks:
            axis, delta, code = blocks[cmd]
            dev = self._io.device
            dev.mpos[axis] += delta
            dev.state = "Alarm"
            dev.halt_reason = code
            dev.block_test_alarm = True
            stats.setdefault("blocks", 0)
            stats["blocks"] += 1
        if cmd == "M490.2":
            stats["m490_2"] = stats.get("m490_2", 0) + 1
        if cmd == "M490.1":
            stats["m490_1"] = stats.get("m490_1", 0) + 1
        return res

    def sim_exec(self, operation, params):
        if operation == "diagnose":
            res = orig_exec(self, operation, params)
            if getattr(self._io, "device", None) is not None and getattr(self._io.device, "block_test_alarm", False):
                res = {**res, "estop": 0}
            return res
        if operation == "reset" and getattr(self._io, "device", None) is not None:
            self._io.device.block_test_alarm = False
        return orig_exec(self, operation, params)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    monkeypatch.setattr(CarveraProtocol, "send", sim_send)
    monkeypatch.setattr(CarveraProtocol, "execute", sim_exec)


NUMERIC_INPUTS = {
    "meas_runout": 0.01,
    "meas_sq_x_top": 0.10, "meas_sq_x_bot": 0.14,
    "meas_sq_y_top": -0.20, "meas_sq_y_bot": -0.14,
    "meas_hx1": 0.0, "meas_hx2": 0.005,
    "meas_hy1": 0.0, "meas_hy2": 0.006,
    "meas_hz1": 0.0, "meas_hz2": 0.004,
    "meas_mv_xn_b": 0.0, "meas_mv_xn_a": -0.004,
    "meas_mv_xp_b": 0.01, "meas_mv_xp_a": 0.005,
    "meas_mv_yn_b": -0.01, "meas_mv_yn_a": -0.007,
    "meas_mv_yp_b": 0.02, "meas_mv_yp_a": 0.006,
    "meas_mv_zn_b": -0.03, "meas_mv_zn_a": -0.035,
    "meas_mv_zp_b": 0.04, "meas_mv_zp_a": 0.044,
    "meas_par_x_a": 0.20, "meas_par_x_b": 0.28,
    "meas_par_y_a": -0.10, "meas_par_y_b": -0.03,
    "meas_x_recheck": 0.02,
    "meas_lead_x": 0.012, "meas_lead_y": 0.015, "meas_lead_z": 0.011,
}


@pytest.mark.parametrize("start_tool", [-1, 1])
def test_full_compiled_flow_simulation_end_to_end(tmp_path, monkeypatch, start_tool: int):
    db_path = tmp_path / f"testsystem-{start_tool}.db"
    export_root = tmp_path / f"exports-{start_tool}"
    db = Database(db_path)
    db.initialize()
    _seed_sim_protocol(db, export_root)

    compiled = updater.compile_for_db(str(db_path), _transformed())
    for st in _iter_test_nodes(compiled["steps"]):
        if "reset" in _ops(st):
            assert all(a["duration_ms"] >= 4000 for a in st["actions"]
                       if a.get("type") == "sleep" and a["duration_ms"] >= 1000), st["id"]

    now = utc_now()
    with db.transaction() as connection:
        cur = connection.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, '002', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], compiled["product_model"],
             json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    stats: dict = {}
    _install_sim_patches(monkeypatch, stats, start_tool)

    snapshot = _scaled_flow(compiled)
    run_id = new_id("run")
    sn = "A1SATC0100017"
    with db.transaction() as connection:
        connection.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
                           (sn, compiled["product_model"], now))
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, ?, ?, ?, '002', 'tester', 'RUNNING', 1, 0, ?)",
            (run_id, sn, compiled["product_model"], script_id, 1, json_dumps(snapshot), now),
        )

    tests_by_id = {n["id"]: n for n in _iter_test_nodes(snapshot["steps"])}
    executor = ExecutorClass(db)
    stop = threading.Event()
    answered = {"numeric": 0, "yes_no": 0, "confirm": 0}
    failure_popups: list[str] = []

    def answer_loop():
        seen = set()
        while not stop.is_set():
            try:
                pending = executor.interaction_states(run_id)
            except Exception:
                pending = []
            for item in pending:
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                kind = item["kind"]
                if kind in {"confirm", "camera_view"}:
                    answered["confirm"] += 1
                    executor.interaction_response(run_id, item["id"], kind, None)
                    continue
                if kind == "retry_ask":
                    failure_popups.append(str(item.get("message")))
                    executor.interaction_response(run_id, item["id"], "skip", None)
                    continue
                if kind == "continue_ask":
                    failure_popups.append(str(item.get("message")))
                    executor.interaction_response(run_id, item["id"], "continue", None)
                    continue
                msg = str(item.get("message", ""))
                step_id = str(item.get("item_path", "")).split("/")[-1]
                st_inputs = [a for a in tests_by_id.get(step_id, {}).get("actions", []) if a.get("type") == "input"]
                matched = next((a for a in st_inputs if a["message"] == msg), None) or next(
                    (a for a in st_inputs if msg.startswith(str(a["message"]).split("${")[0])), None
                )
                assert matched is not None, (step_id, msg)
                if item.get("input_mode") == "yes_no" or matched.get("input_mode") == "yes_no":
                    val = 1
                    answered["yes_no"] += 1
                else:
                    val = NUMERIC_INPUTS[matched["variable"]]
                    answered["numeric"] += 1
                executor.interaction_response(run_id, item["id"], "input", val)
            time.sleep(0.05)

    worker = threading.Thread(target=answer_loop, daemon=True)
    worker.start()
    try:
        executor._run_safely(run_id)
    finally:
        stop.set()
        worker.join(timeout=3)

    run = db.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    item_rows = db.all("SELECT item_id, item_name, status, message FROM test_items WHERE run_id = ?", (run_id,))
    failed = [tuple(r) for r in item_rows if r["status"] != "PASS"]
    assert not failed and not failure_popups, f"失败项：{failed}; 失败弹窗={failure_popups}; error={run['error']}"
    assert run["status"] == "PASS", f"run status={run} error={run['error']}"
    assert answered["confirm"] == 0, f"不应出现任何纯确认弹窗，实际 {answered['confirm']}"
    assert answered["numeric"] == 31, f"每次运行固定 31 个数值打表输入，实际 {answered['numeric']}"
    assert stats.get("blocks") == 3

    # 运行时条件分支真实按初始刀号路由
    executed_leaf_ids = {str(r["item_id"]).split("/")[-1] for r in item_rows}
    if start_tool == -1:
        assert "t1_start_empty_clamp_t1" in executed_leaf_ids
        assert "t1_start_already_t1" not in executed_leaf_ids and "t1_switch_clamp_t1" not in executed_leaf_ids
    else:
        assert "t1_start_already_t1" in executed_leaf_ids
        assert "t1_start_empty_clamp_t1" not in executed_leaf_ids and "t1_switch_clamp_t1" not in executed_leaf_ids
    # 其余分支两种初态应一致：T1→T3 先松后夹、T3→空松刀、空→T0 只夹不松、T0→空收尾松刀
    for expected_branch in ("t3_mid_switch_clamp_t3", "empty_after_t3_do_loose",
                            "t0_probe_empty_clamp_t0", "empty_finish_do_loose"):
        assert expected_branch in executed_leaf_ids, expected_branch
    # 空刀转 T0 不空松：T0 空刀分支没有 M490.2（可通过 input 数量与结果 PASS 一并验证）

    sn7 = "0100017"
    archived = export_root / "x_calidata" / sn7 / f"{sn7}直线度补偿.txt"
    latest = export_root / "x_calidata" / f"{sn7}直线度补偿.txt"
    assert archived.exists() and latest.exists()
    assert "M376 Total Points:" in archived.read_text(encoding="utf-8")


def test_export_json_matches_definition_and_importable(tmp_path):
    flow = _transformed()
    compiled = compile_script(flow)
    out = tmp_path / f"{compiled['name']}.json"
    updater.write_json_script(compiled, out)
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == compiled and isinstance(loaded["steps"], list)
    assert "definition" not in loaded  # 裸 definition，前端 ScriptImportModal 直接识别
    assert len(compile_script(loaded)["steps"]) == len(compiled["steps"])


def test_update_database_in_place_preserves_identity_binding_and_others(tmp_path):
    dst = tmp_path / "testsystem.db"
    Database(dst).initialize()
    dst_conn = sqlite3.connect(dst)
    dst_conn.row_factory = sqlite3.Row
    template = dict(dst_conn.execute("SELECT * FROM scripts LIMIT 1").fetchone())
    dst_conn.execute("DELETE FROM scripts")
    cols = list(template.keys())

    base_def = _base_flow()
    atc_def = _atc_fixture()
    rows = []
    for sid, name, definition in (
        (22, base_def["name"], base_def),
        (23, atc_def["name"], atc_def),
        (24, "其他流程 24", {"name": "其他流程 24", "product_model": "01-CAR", "steps": []}),
    ):
        row = dict(template)
        row.update({
            "id": sid,
            "uid": f"flow_fixture_{sid}",
            "name": name,
            "product_model": definition.get("product_model", "05-MA_A1S"),
            "station_code": definition.get("station_code", ""),
            "version": 3 if sid == 22 else 1,
            "enabled": 1,
            "deleted_at": None,
            "definition_json": json.dumps(definition, ensure_ascii=False),
            "step_count": len(definition.get("steps", [])),
        })
        rows.append(tuple(row[c] for c in cols))
    dst_conn.executemany(f"INSERT INTO scripts ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", rows)
    dst_conn.commit()

    other_before = [tuple(r) for r in dst_conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (23, 24)").fetchall()]
    uid_before = dst_conn.execute("SELECT uid FROM scripts WHERE id = 22").fetchone()[0]
    dst_conn.close()

    json_out = tmp_path / "exported.json"
    dry = updater.update_database(str(dst), 22, dry_run=True, json_out=json_out)
    assert dry["dry_run"] is True and dry["confirm_popup_total"] == 0 and dry["lint_warning_count"] == 0
    assert Path(dry["json_out"]).is_file()

    info = updater.update_database(str(dst), 22, json_out=json_out)
    assert info["new_version"] == dry["old_version"] + 1
    assert Path(info["backup"]).exists()

    conn = sqlite3.connect(dst)
    row = conn.execute("SELECT version, definition_json, uid, product_model, station_code FROM scripts WHERE id = 22").fetchone()
    other_after = conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (23, 24)").fetchall()
    conn.close()
    assert row[0] == info["new_version"] and row[2] == uid_before
    assert row[3] == "05-MA_A1S" and row[4] == "002"
    assert other_after == other_before
    assert json.loads(row[1]) == json.loads(Path(json_out).read_text(encoding="utf-8"))
