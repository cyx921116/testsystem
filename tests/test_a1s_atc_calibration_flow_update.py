"""「Makera A1S ATC机型校准标定」（id=22，原名「Makera A1S 校准标定（副本）」）去重、表格对齐、manual_jog 与改名专项测试。"""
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
from testsystem.protocols import CarveraProtocol, ProtocolError
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "data" / "update_a1s_atc_calibration_flow.py"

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


def _real_atc_initial_def() -> dict:
    db_file = ROOT / "src" / "data" / "testsystem.db"
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT definition_json FROM scripts WHERE id = 23 OR name = 'Makera A1S ATC机型整机功能初测' "
            "ORDER BY CASE WHEN id = 23 THEN 0 ELSE 1 END LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "数据库缺少脚本 23（ATC 整机功能初测）"
    return json.loads(row[0])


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
    return updater.transform_flow(_base_flow(), _real_atc_initial_def())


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
    atc_base = _real_atc_initial_def()
    atc_snapshot = copy.deepcopy(atc_base)
    once = updater.transform_flow(base, atc_base)
    twice = updater.transform_flow(once, atc_base)
    assert base == snapshot and atc_base == atc_snapshot
    assert once == twice
    assert once["schema_version"] == 2
    # 即使底稿仍是旧名「Makera A1S 校准标定（副本）」，也统一改名为正式名
    assert base["name"] == "Makera A1S 校准标定（副本）"
    assert once["name"] == "Makera A1S ATC机型校准标定"
    assert once["product_model"] == "05-MA_A1S"
    assert once["station_code"] == "002"
    assert once["subflows"] == {} and once["max_retests"] == 10

    moved = dict(base, station_code="005")
    assert updater.transform_flow(moved, atc_base)["station_code"] == "005"

    compiled = compile_script(once)
    assert lint_script(compiled) == []
    tests = list(_iter_test_nodes(compiled["steps"]))
    assert all(1 <= len(t["actions"]) <= 50 for t in tests)


def test_dedup_against_atc_initial_and_table_items_alignment():
    flow = _transformed()
    real_atc = _real_atc_initial_def()
    atc_ids = {t["id"] for t in _iter_test_nodes(real_atc["steps"])}
    atc_top_names = {t["name"] for t in real_atc["steps"] if t.get("type") == "test"}

    our_tests = list(_iter_test_nodes(flow["steps"]))
    our_ids = {t["id"] for t in our_tests}
    our_top_names = {t["name"] for t in flow["steps"] if t.get("type") == "test"}
    assert not (our_ids & atc_ids), f"与初测重复的测试项 id：{sorted(our_ids & atc_ids)}"
    assert not (our_top_names & atc_top_names), f"与初测重复的测试项名称：{sorted(our_top_names & atc_top_names)}"

    top_ids = {n["id"] for n in flow["steps"]}
    removed = {
        "mk1_precheck", "mk1_fw_upgrade", "mk1_home", "mk4_usb_charge",
        "mk4_camera_calib", "mk4_factory_defaults", "mk4_leadscrew_comp",
        "mk4_finish_install", "mk4_finish_home", "empty_finish_detect", "empty_finish_cond_is_empty",
    }
    assert not (top_ids & removed), f"应从本流程剔除的项仍存在：{sorted(top_ids & removed)}"
    for t in our_tests:
        assert "VCalStart" not in _raw_cmds(t)
        assert "config_default" not in _ops(t) and "config_restore" not in _ops(t)

    # Excel 流程卡中非初测覆盖、应出现在校准副本的测试项（除三轴丝杆补偿外全部对齐）
    required_top = {
        "mk2_spindle_runout", "mk2_chuck_protrusion",
        "mk2_squareness_x", "mk2_squareness_y", "mk3_calib_repeat",
        "mk3_backlash_xn", "mk3_backlash_xp", "mk3_backlash_yn",
        "mk3_backlash_yp", "mk3_backlash_zn", "mk3_backlash_zp",
        "mk3_x_parallel", "mk3_y_parallel",
        "mk3_home_repeat_x", "mk3_home_repeat_y", "mk3_home_repeat_z", "mk3_screw_noise",
        "mk2_rotary_360", "mk2_rotary_visual", "mk2_rotary_rehome", "mk2_rotary_rehome_visual", "mk2_5th_axis",
        "mk4_motor_block_x", "mk4_motor_block_y", "mk4_motor_block_z", "mk4_axis_loose",
        "mk4_manual_calib", "mk4_anchor_calib", "mk4_atc_toolrack",
        "mk4_probe_repeat", "mk4_x_straightness", "mk4_x_recheck", "mk4_flatness",
    }
    missing = required_top - top_ids
    assert not missing, f"缺少表格要求的测试项：{sorted(missing)}"

    # 导出到 data/ 的正式 JSON 与转换编译结果一致且可导入
    json_file = ROOT / "data" / "Makera A1S ATC机型校准标定.json"
    assert json_file.is_file(), "缺少导出的 ATC 机型校准标定 JSON"
    saved = json.loads(json_file.read_text(encoding="utf-8"))
    compiled_saved = compile_script(saved)
    assert lint_script(compiled_saved) == []
    assert [s["id"] for s in compiled_saved["steps"]] == [s["id"] for s in flow["steps"]]


def test_highlight_markup_clean_and_all_prompts_highlighted():
    flow = _transformed()
    prompt_count = 0
    for st in _iter_test_nodes(flow["steps"]):
        for a in st["actions"]:
            if a.get("type") not in ("input", "confirm", "manual_jog"):
                continue
            prompt_count += 1
            segs = _parse_segments(str(a["message"]))
            visible = "".join(t for t, _ in segs)
            assert any(h for _, h in segs), (st["id"], a["message"])
            assert "**" not in visible, (st["id"], a["message"])
            assert not re.search(r"\[/?(red|orange|yellow|green|cyan|blue)\]", visible, re.I), (st["id"], a["message"])
            assert 0 < len(visible.strip()) <= 60, (st["id"], len(visible), visible)
            detail = str(a.get("detail") or "")
            assert len(detail) <= 2000
            if detail:
                d_segs = _parse_segments(detail)
                d_vis = "".join(t for t, _ in d_segs)
                assert "**" not in d_vis and not re.search(r"\[/?(red|orange|yellow|green|cyan|blue)\]", d_vis, re.I), (
                    st["id"], detail,
                )
    assert prompt_count > 50


def test_zero_confirm_popups_and_inputs_operator_only():
    flow = _transformed()
    by_id = _all_tests(flow)
    numeric_vars = set()
    for st in by_id.values():
        for a in st["actions"]:
            if a.get("type") == "confirm":
                msg = str(a.get("message", ""))
                assert msg.startswith("[red]") and "警示】" in msg.splitlines()[0], (st["id"], msg)
            if a.get("type") != "input":
                continue
            assert a["input_mode"] in ("number", "yes_no")
            if a["input_mode"] == "yes_no":
                assert a["min"] == 0 and a["max"] == 1
            else:
                assert a.get("unit") == "mm"
                numeric_vars.add(a["variable"])
            direct = any(x.get("type") == "assert" and x.get("actual") == a["variable"] for x in st["actions"])
            used_in_calc = any(
                x.get("type") == "calc" and a["variable"] in str(x.get("expression", ""))
                and any(y.get("type") == "assert" and y.get("actual") == x.get("variable") for y in st["actions"])
                for x in st["actions"]
            )
            assert direct or used_in_calc, (st["id"], a["variable"])
    assert len(numeric_vars) == 29

    # 纯自动项：刀号识别、ATC 刀架偏移回读、已是目标刀/已空刀分支均零弹窗；check_5th 仅 1 个红色安全警示弹窗
    for sid in ("mk4_atc_toolrack", "t1_start_detect", "t1_start_already_t1",
                "t3_mid_detect", "t3_mid_already_t3", "t0_probe_detect", "t0_probe_already_t0",
                "empty_after_t3_detect", "empty_after_t3_already_empty"):
        assert not any(a["type"] in ("input", "confirm", "manual_jog") for a in by_id[sid]["actions"]), sid
    chk5 = by_id["mk2_5th_axis"]["actions"]
    assert not any(a["type"] in ("input", "manual_jog") for a in chk5)
    assert sum(1 for a in chk5 if a["type"] == "confirm") == 1


def test_manual_jog_alignment_logic_and_axis_locks():
    flow = _transformed()
    by_id = _all_tests(flow)

    mjs: list[tuple[str, dict]] = []
    for st in _iter_test_nodes(flow["steps"]):
        for a in st["actions"]:
            if a.get("type") == "manual_jog":
                mjs.append((st["id"], a))
                assert a["message"].startswith("[red]【") and a["message"].splitlines()[0].endswith("[/red]")
                axes = a.get("axes")
                assert isinstance(axes, list) and axes and set(axes) <= {"X", "Y", "Z", "A"}, st["id"]
                assert 0.001 <= a["step"] <= 50 and 1 <= a["feed"] <= 6000
                assert "【完成调整，继续测试】" in a["detail"]
    assert len(mjs) == 13

    # 归零重复精度：弹窗只开放另外两个辅助轴，被测轴锁定；manual_jog 在 h1 之后、读数 1 之前，且中间无机器运动
    for sid, axis, other in (
        ("mk3_home_repeat_x", "X", ["Y", "Z"]),
        ("mk3_home_repeat_y", "Y", ["X", "Z"]),
        ("mk3_home_repeat_z", "Z", ["X", "Y"]),
    ):
        st = by_id[sid]
        acts = st["actions"]
        mj_i = next(i for i, a in enumerate(acts) if a.get("type") == "manual_jog")
        home_is = [i for i, a in enumerate(acts) if a.get("operation") == "home"]
        assert len(home_is) == 2 and home_is[0] < mj_i < home_is[1], sid
        in1_i = next(i for i, a in enumerate(acts) if a.get("type") == "input" and a.get("input_mode") == "number")
        assert mj_i < in1_i < home_is[1], sid
        mj = acts[mj_i]
        assert axis not in mj["axes"] and set(mj["axes"]) == set(other), (sid, mj["axes"])
        between = acts[mj_i + 1:in1_i]
        assert all(a.get("type") in ("status", "assert", "print", "wait_for", "execute") and
                   a.get("operation") not in ("move", "move_machine", "goto", "home", "raw") for a in between), sid

    # 手动对刀器磁吸对位：manual_jog 之后、signal_check 之前机床不得有任何运动指令
    mc = by_id["mk4_manual_calib"]["actions"]
    mc_mj = next(i for i, a in enumerate(mc) if a.get("type") == "manual_jog")
    sig_i = next(i for i, a in enumerate(mc) if a.get("operation") == "signal_check")
    assert mc_mj < sig_i
    for a in mc[mc_mj + 1:sig_i]:
        assert a.get("operation") not in ("move", "move_machine", "goto", "home", "raw", "jog"), a

    # 垂直度 / 平行度：对位关窗后到上端（起点）读数前机床保持不动
    for sid in ("mk2_squareness_x", "mk2_squareness_y", "mk3_x_parallel", "mk3_y_parallel"):
        acts = by_id[sid]["actions"]
        mj_i = next(i for i, a in enumerate(acts) if a.get("type") == "manual_jog")
        in_i = next(i for i, a in enumerate(acts) if a.get("type") == "input" and a.get("input_mode") == "number")
        assert mj_i < in_i
        assert not any(a.get("operation") in ("move", "move_machine", "goto", "home", "raw")
                       for a in acts[mj_i + 1:in_i] if a.get("type") == "execute"), sid

    # M376：manual_jog 关窗后直接发 M376，不在中间自动改点位
    st_m376 = by_id["mk4_x_straightness"]["actions"]
    mj_i = next(i for i, a in enumerate(st_m376) if a.get("type") == "manual_jog")
    m376_i = next(i for i, a in enumerate(st_m376) if a.get("params", {}).get("command") == "M376")
    assert mj_i < m376_i
    assert not any(a.get("operation") in ("move", "move_machine", "goto", "home")
                   for a in st_m376[mj_i + 1:m376_i] if a.get("type") == "execute")

    # 回差每轴首项弹 manual_jog 对位，同轴第二项沿用压表点位不重复弹窗也不重移起点
    for sid in ("mk3_backlash_xn", "mk3_backlash_yn", "mk3_backlash_zn"):
        assert sum(1 for a in by_id[sid]["actions"] if a.get("type") == "manual_jog") == 1
    for sid in ("mk3_backlash_xp", "mk3_backlash_yp", "mk3_backlash_zp"):
        assert not any(a.get("type") == "manual_jog" or a.get("operation") == "move_machine"
                       for a in by_id[sid]["actions"])

    # 执行器层验证 manual_jog 的 axes 锁：被排除轴点动被拒绝，开放轴正常下发 move_machine
    class _FakeProto:
        def __init__(self):
            self.calls = []

        def execute(self, op, params):
            self.calls.append((op, params))
            if op == "status":
                return {"state": "Idle", "mpos": [0.0, -20.0, -10.0, 0.0]}
            if op == "move_machine":
                return {"state": "Idle", "mpos": [0.0, -20.0 + params["position"], -10.0, 0.0]}
            return {}

    proto = _FakeProto()
    ex = ExecutorClass.__new__(ExecutorClass)
    with pytest.raises(ProtocolError, match="不在本弹窗允许点动的轴范围"):
        ex._run_manual_jog_command(proto, "move", {"axis": "X", "distance": 1, "feed": 600}, ["Y", "Z"])
    ok_res = ex._run_manual_jog_command(proto, "move", {"axis": "Y", "distance": 1, "feed": 600}, ["Y", "Z"])
    assert ok_res["state"] == "Idle"
    assert any(op == "move_machine" and p["axis"] == "Y" for op, p in proto.calls)


def test_spindle_clamp_release_condition_logic():
    flow = _transformed()
    top_ids = [n["id"] for n in flow["steps"]]
    assert top_ids.index("t1_start_cond_is_target") < top_ids.index("mk2_spindle_runout")
    assert top_ids.index("mk2_spindle_runout") < top_ids.index("mk2_chuck_protrusion")
    assert top_ids.index("mk2_chuck_protrusion") < top_ids.index("t3_mid_cond_is_target")
    assert top_ids.index("t3_mid_cond_is_target") < top_ids.index("mk2_squareness_x")
    assert top_ids.index("mk2_squareness_x") < top_ids.index("mk2_squareness_y") < top_ids.index("mk3_calib_repeat")
    assert top_ids.index("mk3_calib_repeat") < top_ids.index("empty_after_t3_cond_is_empty")
    empty_start = top_ids.index("empty_after_t3_cond_is_empty")
    empty_end = top_ids.index("t0_probe_cond_is_target")
    empty_window_ids = top_ids[empty_start:empty_end]
    for must_inside in (
        "mk3_backlash_xn", "mk3_backlash_zp", "mk3_x_parallel", "mk3_y_parallel",
        "mk3_home_repeat_x", "mk3_home_repeat_z", "mk3_screw_noise",
        "mk2_rotary_360", "mk2_5th_axis", "mk4_motor_block_x", "mk4_motor_block_z", "mk4_axis_loose",
        "mk4_manual_calib", "mk4_anchor_calib", "mk4_atc_toolrack", "mk4_rotary_clear",
    ):
        assert must_inside in empty_window_ids, must_inside
    assert top_ids.index("mk4_atc_toolrack") < top_ids.index("t0_probe_cond_is_target") < top_ids.index("mk4_probe_repeat")
    assert top_ids.index("mk4_probe_repeat") < top_ids.index("mk4_x_straightness") < top_ids.index("mk4_x_recheck") < top_ids.index("mk4_flatness")
    assert top_ids[-1] == "mk4_flatness"

    # 电机 Z- 阻挡必须在空刀窗口内，避免探针针尖在阻挡时顶撞工装
    assert empty_start < top_ids.index("mk4_motor_block_z") < empty_end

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

    c = _top_cond(flow, "empty_after_t3_cond_is_empty")
    assert c["condition"] == {"actual": "empty_after_t3_st.tool.number", "operator": "equals", "expected": -1}
    al = c["then"][0]
    assert "M490.2" not in _raw_cmds(al) and "M490.1" not in _raw_cmds(al)
    lo = c["else"][0]
    assert _raw_cmds(lo) == ["M490.2"]
    assert [a["params"]["tool"] for a in lo["actions"] if a.get("operation") == "set_tool_number"] == [-1]


def test_excel_precision_and_archive_rules():
    flow = _transformed()
    tests = _all_tests(flow)

    runout = tests["mk2_spindle_runout"]
    assert "spindle_speed" not in _ops(runout) and "spindle_on" not in _ops(runout)
    assert [(m["axis"], m["distance"]) for m in _moves(runout)] == [("Z", -40), ("Z", 40)]
    r_acts = runout["actions"]
    down_i = next(i for i, a in enumerate(r_acts) if a.get("params", {}).get("distance") == -40)
    in_run_i = next(i for i, a in enumerate(r_acts) if a.get("variable") == "meas_runout")
    up_i = next(i for i, a in enumerate(r_acts) if a.get("params", {}).get("distance") == 40)
    assert down_i < in_run_i < up_i
    assert "手动盘动" in r_acts[in_run_i]["message"]

    for sid in ("mk2_squareness_x", "mk2_squareness_y"):
        st = tests[sid]
        mv = [(m["axis"], m["distance"], m["feed"]) for m in _moves(st)]
        assert ("Z", -50, 200) in mv and ("Z", 50, 200) in mv
        assert any(a.get("expected") == [0, 0.2] for a in _asserts(st))

    cal2 = tests["mk3_calib_repeat"]
    assert _ops(cal2).count("calibrate_tool") == 2
    assert any(a.get("expected") == [0, 0.015] for a in _asserts(cal2))

    for sid in ("mk3_backlash_xn", "mk3_backlash_xp", "mk3_backlash_yn",
                "mk3_backlash_yp", "mk3_backlash_zn", "mk3_backlash_zp"):
        st = tests[sid]
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))
        nums = [a for a in st["actions"] if a.get("type") == "input"]
        assert len(nums) == 2
    for sid in ("mk3_home_repeat_x", "mk3_home_repeat_y", "mk3_home_repeat_z"):
        st = tests[sid]
        assert _ops(st).count("home") == 2
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))

    assert any(m["distance"] == -250 and m["feed"] == 1000 for m in _moves(tests["mk3_x_parallel"]))
    assert any(m["distance"] == -180 and m["feed"] == 1000 for m in _moves(tests["mk3_y_parallel"]))

    pr = tests["mk4_probe_repeat"]
    assert _ops(pr).count("calibrate_tool") == 6
    assert "set_work_position" in _ops(pr)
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
    assert calcs["flat_ox"].endswith("- 10") and calcs["flat_oy"].endswith("+ 0")
    assert "I5J5" in _raw_cmds(flat)[0] and "A250B125" in _raw_cmds(flat)[0]
    assert any(a.get("actual") == "meas_flat_dev" and a.get("expected") == [0, 0.2] for a in _asserts(flat))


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
    "meas_chuck_len": 18.6,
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
}


@pytest.mark.parametrize("start_tool", [-1, 1, 2])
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
    answered = {"numeric": 0, "yes_no": 0, "confirm": 0, "manual_jog": 0}
    failure_popups: list[str] = []
    confirm_msgs: list[str] = []
    loop_errors: list[str] = []

    def answer_loop():
        seen = set()
        try:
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
                    if kind == "manual_jog":
                        # 真正走一次手动点动弹窗的状态通道（与 ManualJogPanel 同源），再点【完成调整，继续测试】关窗
                        snap = executor.manual_jog(run_id, item["id"], "status", {})
                        assert isinstance(snap, dict) and "state" in snap, snap
                        executor.interaction_response(run_id, item["id"], "manual_jog", None)
                        answered["manual_jog"] += 1
                        continue
                    if kind in {"confirm", "camera_view"}:
                        if kind == "confirm":
                            confirm_msgs.append(str(item.get("message", "")))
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
        except Exception as exc:  # noqa: BLE001
            loop_errors.append(repr(exc))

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
    assert not loop_errors, f"应答线程异常：{loop_errors}"
    assert not failed and not failure_popups, f"失败项：{failed}; 失败弹窗={failure_popups}; error={run['error']}"
    assert run["status"] == "PASS", f"run status={run} error={run['error']}"
    assert all(m.startswith("[red]") and "警示】" in m.splitlines()[0] for m in confirm_msgs), confirm_msgs
    assert answered["numeric"] == 29, f"每次运行固定 29 个数值打表/记录输入，实际 {answered['numeric']}"
    assert answered["manual_jog"] == 13, f"每次运行固定 13 个手动点动对位弹窗，实际 {answered['manual_jog']}"
    assert stats.get("blocks") == 3

    executed_leaf_ids = {str(r["item_id"]).split("/")[-1] for r in item_rows}
    expected_safety_confirms = sum(
        1 for lid in executed_leaf_ids for a in tests_by_id[lid]["actions"] if a.get("type") == "confirm"
    )
    assert answered["confirm"] == expected_safety_confirms and expected_safety_confirms >= 20, (
        answered["confirm"], expected_safety_confirms,
    )
    if start_tool == -1:
        assert "t1_start_empty_clamp_t1" in executed_leaf_ids
        assert "t1_start_already_t1" not in executed_leaf_ids and "t1_start_switch_clamp_t1" not in executed_leaf_ids
    elif start_tool == 1:
        assert "t1_start_already_t1" in executed_leaf_ids
        assert "t1_start_empty_clamp_t1" not in executed_leaf_ids and "t1_start_switch_clamp_t1" not in executed_leaf_ids
    else:
        assert "t1_start_switch_clamp_t1" in executed_leaf_ids
        assert "t1_start_already_t1" not in executed_leaf_ids and "t1_start_empty_clamp_t1" not in executed_leaf_ids

    for expected_branch in ("t3_mid_switch_clamp_t3", "empty_after_t3_do_loose", "t0_probe_empty_clamp_t0"):
        assert expected_branch in executed_leaf_ids, expected_branch
    for excluded in ("mk1_precheck", "mk1_fw_upgrade", "mk1_home", "mk4_usb_charge", "mk4_camera_calib",
                     "mk4_leadscrew_comp", "mk4_factory_defaults", "mk4_finish_install", "mk4_finish_home"):
        assert excluded not in executed_leaf_ids, excluded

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
    assert "definition" not in loaded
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
    assert dry["dry_run"] is True and dry["lint_warning_count"] == 0
    assert dry["confirm_popup_total"] == dry["safety_warning_confirm_total"] == 24
    assert dry["manual_jog_total"] == 13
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
    assert json.loads(row[1])["name"] == "Makera A1S ATC机型校准标定"
    assert other_after == other_before
    assert json.loads(row[1]) == json.loads(Path(json_out).read_text(encoding="utf-8"))
