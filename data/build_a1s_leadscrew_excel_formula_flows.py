# -*- coding: utf-8 -*-
"""生成 A1S（ATC）X / Y / Z 轴丝杆补偿「原表公式 + 免写阈值」流程 JSON（只写导出 JSON，不改数据库）。

口径：
- 原表公式：ppm_new = round(b_ppm - (L/T - 1)/(1/b_ppm), 1)，L 取两轮 |err| 最大点的实测行程 gp，T 取该点目标理论行程 pos（排除 pos=0，并列取先出现者）；
- X/Y 免写阈值：两轮全测点 max|err| 的较大值 me_max < 0.03（X）/ < 0.02（Y）时跳过写参与本次重启；
  Z 不设免写阈值，始终写参并重启回零；
- 校准后 ISO 校验只记录数据与表格，不做误差合格判断，图表不带 ref_lines，Excel 无「公差(mm)」栏；
- 刀架屏蔽：X/Z 不写 ATC 参数；Y 保留前置 ATC=0 并重启、后置恢复 ATC=1 确认，以及 verify 收尾恢复 ATC=1。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "dist" / "最新流程脚本_20261231_按内容命名"
SKIP_THRESHOLD: dict[str, float] = {"X": 0.03, "Y": 0.02}
THEORY_TRAVEL: dict[str, float] = {"X": 280.0, "Y": 180.0, "Z": 100.0}


def _load_sibling(mod_name: str, filename: str):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


v2 = _load_sibling("leadscrew_v2_for_excel_formula", "build_a1s_xyz_leadscrew_v2_flows.py")
T = v2.T
SET = v2.SET
EXEC = v2.EXEC
CALC = v2.CALC


def script_name_for(axis: str, alarm_guard: bool = False) -> str:
    suffix = "（原表公式1位小数·只记录不判合格·报警自恢复版）" if alarm_guard else "（原表公式1位小数·只记录不判合格·普通版）"
    return f"Makera A1S {axis}轴丝杆误差补偿{suffix}"


def _ppm_key(axis: str) -> str:
    return v2.base.AXIS_TABLE[axis]["ppm_key"]


def _full_pos_index(axis: str) -> int:
    positions = v2.pre_measured_positions(axis)
    return positions.index(max(positions))


def _ppm_formula_expr(axis: str) -> str:
    ax = axis.lower()
    return f"round({T('b_ppm')} - (({T(f'{ax}_l_mean')} / {T(f'{ax}_t_theory')}) - 1) / (1 / {T('b_ppm')}), 1)"


def _max_err_candidates(axis: str) -> list[list[Any]]:
    positions = v2.pre_measured_positions(axis)
    ax = axis.lower()
    cands: list[list[Any]] = []
    for rnd in (1, 2):
        for i, pos in enumerate(positions):
            if float(pos) <= 0:
                continue
            cands.append([float(pos), T(f"b{ax}d{rnd}.{i}"), T(f"b{ax}e{rnd}.{i}")])
    return cands


def _max_err_point_actions(axis: str) -> list[dict[str, Any]]:
    ax = axis.lower()
    l_mean, t_theory = f"{ax}_l_mean", f"{ax}_t_theory"
    best_abs, cur_ae, cur_w = f"{ax}_best_abs", f"{ax}_cur_ae", f"{ax}_cur_w"
    mp = f"{ax}_mp"
    pick_loop = {
        "type": "foreach", "items": _max_err_candidates(axis), "variable": mp,
        "actions": [
            CALC(cur_ae, f"abs({T(f'{mp}.2')})"),
            CALC(cur_w, f"min(1,max(0,({T(cur_ae)}-{T(best_abs)})*20000))"),
            CALC(l_mean, f"{T(l_mean)}*(1-{T(cur_w)})+{T(f'{mp}.1')}*{T(cur_w)}"),
            CALC(t_theory, f"{T(t_theory)}*(1-{T(cur_w)})+{T(f'{mp}.0')}*{T(cur_w)}"),
            CALC(best_abs, f"max({T(best_abs)},{T(cur_ae)})"),
        ],
    }
    return [
        SET(best_abs, -1),
        SET(l_mean, 0),
        SET(t_theory, THEORY_TRAVEL[axis]),
        pick_loop,
        CALC(l_mean, f"round({T(l_mean)},4)"),
        CALC(t_theory, f"round({T(t_theory)},4)"),
    ]


def _branch_excel_params(axis: str, status_text: str, ppm_value: str, detail: str) -> dict[str, Any]:
    return {
        "path": "光栅尺数据/${sn}.xlsx",
        "sheet": f"{axis}校准前第2轮",
        "start_row": 17,
        "start_col": 1,
        "clear_range": "A17:F20",
        "rows": [
            ["执行结果", status_text],
            ["本次执行后脉冲当量 (steps/mm)", ppm_value],
            ["执行说明", detail],
        ],
        "merges": [],
        "title_row": 0,
        "bold_rows": [],
        "widths": {"A": 28},
        "number_format": "0.0",
    }


def build_pre2_step(axis: str, alarm_guard: bool = False) -> dict[str, Any]:
    ax = axis.lower()
    base_step = v2.build_pre2_step(axis, alarm_guard)
    loop_idx = next(i for i, a in enumerate(base_step["actions"]) if a["type"] == "foreach")
    measure_actions = base_step["actions"][:loop_idx + 1]
    idx = _full_pos_index(axis)
    d1_full, d2_full = T(f"b{ax}d1.{idx}"), T(f"b{ax}d2.{idx}")
    l_mean, t_theory = f"{ax}_l_mean", f"{ax}_t_theory"
    ratio, ppm_new = f"{ax}_ratio", f"{ax}_ppm_new"
    me1, me2, me_max = f"{ax}_me1", f"{ax}_me2", f"{ax}_me_max"

    tail = [
        *v2._ppm_read_actions("b", _ppm_key(axis), v2.DEFAULT_PPM),
        CALC(me1, f"round(max(abs({T(f'b{ax}e1')})),4)"),
        CALC(me2, f"round(max(abs({T(f'b{ax}e2')})),4)"),
        CALC(me_max, f"max({T(me1)},{T(me2)})"),
        *_max_err_point_actions(axis),
        CALC(ratio, f"{T(l_mean)}/{T(t_theory)}"),
        CALC(ppm_new, _ppm_formula_expr(axis)),
    ]
    charts = json.loads(json.dumps(base_step["charts"], ensure_ascii=False))
    for ch in charts:
        ch.pop("ref_lines", None)

    step = v2._test_step(
        f"lead_comp_{ax}_pre2", f"{axis} 轴丝杆补偿-校准前第2轮测试与原表公式脉冲计算",
        measure_actions + tail, charts=charts,
    )
    cleanup = v2._excel_cleanup(
        axis, f"{axis}校准前第2轮", f"{axis}轴补偿前第2轮实测与原表公式脉冲记录", v2.pre_measured_positions(axis),
        f"b{ax}d2", f"b{ax}e2", "b2_mpos", "b2_sp", "b2_g0", f"xlsx_b2_{ax}", "#d946ef",
        extra_row=["补偿前第1轮误差(mm)", T(f"b{ax}e1")],
        summary_row=["第2轮光栅清零基准g0(mm)", T("b2_g0")],
        extra_series_row=7,
    )
    me_row = ["综合最大误差 me_max(mm)", T(me_max)]
    if axis in SKIP_THRESHOLD:
        me_row += ["免写阈值(mm)", SKIP_THRESHOLD[axis]]
    else:
        me_row += ["免写规则", "Z轴始终写参并重启"]
    cleanup[0]["params"]["rows"] += [
        ["原表公式脉冲与免写阈值记录（仅记录，分支执行结果见第 17 行）"],
        ["原脉冲当量 b_ppm (steps/mm)", T("b_ppm")],
        ["正向满行程两轮实测行程参考(mm)：第1轮 / 第2轮", d1_full, d2_full],
        ["最大误差点实测行程 L(mm)", T(l_mean), "最大误差点理论行程 T(mm)", T(t_theory)],
        ["实际行程比值 L / T", T(ratio)],
        ["公式脉冲 ppm_new（候选值，steps/mm）", T(ppm_new)],
        ["第1轮最大误差 me1(mm) / 第2轮最大误差 me2(mm)", T(me1), T(me2)],
        me_row,
    ]
    step["cleanup_actions"] = cleanup
    return step


def build_ppm_write_step(axis: str) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = _ppm_key(axis)
    ppm_new, me_max = f"{ax}_ppm_new", f"{ax}_me_max"
    actions = [
        {"type": "assert", "actual": T(ppm_new), "operator": "between", "expected": [600, 680],
         "message": "按原表公式算出的新脉冲超出安全范围 [600, 680] steps/mm（疑似满行程光栅读数异常），已拒绝写入"},
        EXEC("config_set", {"key": ppm_key, "value": T(ppm_new), "timeout_ms": 15000}),
        {
            "type": "confirm",
            "message": f"{ppm_key} 脉冲参数已写入，重启 MCU 前请拆下 {axis} 轴工装与光栅尺以防干涉（确认拆好后点确认）",
            "detail": (
                f"补偿脉冲已写入 {ppm_key}，需重启 MCU 生效；重启后必须 home 回零，工装或光栅尺未拆极易干涉撞轴。"
                "请拆下工装与光栅尺并放到安全位置、确认三轴回零无干涉后点【确认继续】，随后机器 reset 重启并回零。"
            ),
        },
        EXEC("reset", {"timeout_ms": 15000}),
        EXEC("wait_for", {"source": "status", "path": "state", "operator": "equals", "expected": "Idle",
                          "timeout_ms": 120000, "poll_ms": 200}, save_as=f"{ax}_rb_idle"),
        EXEC("home", {"timeout_ms": 120000}),
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
        SET(f"{ax}_effective_ppm_expected", T(ppm_new)),
        {
            "type": "print",
            "label": "补偿脉冲已写入并重启回零",
            "value": f"{ppm_key} 已写入新脉冲 {T(ppm_new)}（原脉冲 {T('b_ppm')}，me_max={T(me_max)}）并完成 reset 回零，仅记录不判合格。",
        },
    ]
    step = v2._test_step(f"lead_comp_{ax}_ppm_write", f"{axis} 轴写入新脉冲并重启回零", actions)
    step["cleanup_actions"] = [
        EXEC(
            "write_excel",
            _branch_excel_params(
                axis, "已写入新脉冲并重启回零", T(ppm_new),
                f"{ppm_key} 写入 {T(ppm_new)}；me_max={T(me_max)}，原脉冲 b_ppm={T('b_ppm')}",
            ),
            save_as=f"xlsx_b2_write_{ax}",
        )
    ]
    return step


def build_ppm_skip_step(axis: str) -> dict[str, Any]:
    if axis not in SKIP_THRESHOLD:
        raise ValueError(f"{axis} 轴不启用免写跳过")
    ax = axis.lower()
    threshold = SKIP_THRESHOLD[axis]
    ppm_key = _ppm_key(axis)
    me_max = f"{ax}_me_max"
    actions = [
        SET(f"{ax}_effective_ppm_expected", T("b_ppm")),
        {
            "type": "print",
            "label": "误差小于免写阈值，跳过写参",
            "value": (
                f"{axis} 轴 me_max={T(me_max)} mm < 免写阈值 {threshold:g} mm，跳过 {ppm_key} 写参与本次 reset 重启回零，"
                f"保留原脉冲 b_ppm={T('b_ppm')}。"
            ),
        },
    ]
    step = v2._test_step(f"lead_comp_{ax}_ppm_skip", f"{axis} 轴误差小于免写阈值跳过写参", actions)
    step["cleanup_actions"] = [
        EXEC(
            "write_excel",
            _branch_excel_params_skip(axis, threshold),
            save_as=f"xlsx_b2_skip_{ax}",
        )
    ]
    return step


def _branch_excel_params_skip(axis: str, threshold: float) -> dict[str, Any]:
    ax = axis.lower()
    return _branch_excel_params(
        axis, "误差小于阈值，已跳过写参与重启", T("b_ppm"),
        f"{axis} 轴 me_max={T(f'{ax}_me_max')} mm < {threshold:g} mm，未写 {_ppm_key(axis)}，保留原脉冲 b_ppm={T('b_ppm')}，未 reset 重启",
    )


def build_ppm_stage_nodes(axis: str) -> list[dict[str, Any]]:
    ax = axis.lower()
    if axis not in SKIP_THRESHOLD:
        return [build_ppm_write_step(axis)]
    return [{
        "type": "condition",
        "id": f"lead_comp_{ax}_ppm_condition",
        "name": f"{axis} 轴最大误差免写阈值判断",
        "condition": {"actual": T(f"{ax}_me_max"), "operator": "gte", "expected": SKIP_THRESHOLD[axis]},
        "then": [build_ppm_write_step(axis)],
        "else": [build_ppm_skip_step(axis)],
        "on_fail": "stop",
    }]


def build_verify_step(axis: str, alarm_guard: bool = False, *, atc_restore: bool = False) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = _ppm_key(axis)
    base_step = v2.build_verify_step(axis, tolerance=0.02, alarm_guard=alarm_guard)
    loop_idx = next(i for i, a in enumerate(base_step["actions"]) if a["type"] == "foreach")
    measure_actions = base_step["actions"][:loop_idx + 1]
    v_pos, _ = v2.verify_table(axis)
    refs = v2.base._backlash_refs(v_pos)
    vpfx = f"v{ax}"
    data_v, err_v = f"vd_{ax}", f"ve_{ax}"
    tail = [
        *v2._backlash_calc_actions(err_v, refs, vpfx),
        *v2._ppm_read_actions("a", ppm_key, T(f"{ax}_effective_ppm_expected")),
        {
            "type": "print",
            "label": "校准后单次 ISO 校验记录",
            "value": (
                f"{axis} 轴校准后 ISO 单次校验记录：{ppm_key} 当前回读={T('a_ppm')} steps/mm（原脉冲 {T('b_ppm')}，"
                f"公式脉冲 {T(f'{ax}_ppm_new')}）；最大误差={T(f'{vpfx}_me')} mm，最大回差={T(f'{vpfx}_mb')} mm。仅记录数据，不做合格判断。"
            ),
        },
    ]
    charts = json.loads(json.dumps(base_step["charts"], ensure_ascii=False))
    for ch in charts:
        ch.pop("ref_lines", None)

    step = v2._test_step(f"lead_comp_{ax}_verify", f"{axis} 轴丝杆补偿-校准后 ISO 数据记录（不判合格）",
                         measure_actions + tail, charts=charts)
    cleanup = v2._excel_cleanup(
        axis, f"{axis}校准后ISO校验", f"{axis}轴校准后ISO校验实测数据", v_pos,
        data_v, err_v, "v_mpos", "v_sp", "v_g0", f"xlsx_v_{ax}", "#22c55e",
        extra_row=["每点回差bl(mm)", T(f"{vpfx}_bl")],
        summary_row=["最大误差(mm)", T(f"{vpfx}_me"), "最大回差(mm)", T(f"{vpfx}_mb")],
    )
    full_idx = v_pos.index(max(v_pos))
    cleanup[0]["params"]["rows"] += [
        ["补偿参数与校准后记录（仅记录数据，不做合格判断）"],
        ["补偿前原脉冲 b_ppm / 公式脉冲 ppm_new (steps/mm)", T("b_ppm"), T(f"{ax}_ppm_new")],
        ["补偿后当前实际回读脉冲 a_ppm (steps/mm)", T("a_ppm")],
        ["校准后正向满行程实测行程(mm) / 误差(mm)", T(f"{data_v}.{full_idx}"), T(f"{err_v}.{full_idx}")],
    ]
    step["cleanup_actions"] = cleanup
    if axis == "Y" and atc_restore:
        step["cleanup_actions"].append(EXEC("config_set", {"key": "atc.operating_mode", "value": 1, "timeout_ms": 10000}))
    return step


def _iter_test_steps(steps: list[dict[str, Any]]):
    for node in steps:
        if node.get("type") == "test":
            yield node
        elif node.get("type") == "condition":
            yield from _iter_test_steps(node.get("then") or [])
            yield from _iter_test_steps(node.get("else") or [])


def _walk_action_list(actions: list[dict[str, Any]]):
    for action in actions:
        yield action
        if action.get("type") == "foreach":
            yield from _walk_action_list(action.get("actions") or [])


def _self_check(flow: dict[str, Any], axis: str) -> None:
    from testsystem.utils import calc_expression_error, render_template

    ax = axis.lower()
    by_id = {s["id"]: s for s in flow["steps"] if s.get("type") == "test"}
    pre1 = by_id[f"lead_comp_{ax}_pre1"]
    pre2 = by_id[f"lead_comp_{ax}_pre2"]
    verify = by_id[f"lead_comp_{ax}_verify"]
    positions = v2.pre_measured_positions(axis)
    v_pos = v2.verify_table(axis)[0]
    mpos_sample = [-60.0, -60.0, -60.0]
    sample_ctx: dict[str, Any] = {
        f"{ax}_direction": -1, f"pl_{ax}": positions, f"vpl_{ax}": v_pos,
        "pos": 40.0, "p_idx": 1, "w_over": 0.0, "tm_wp1": -40.0, "tm_cur": -40.0, "d_rel": -40.0,
        "pre_pos_20": -40.0, "pre_pos_10": -30.0,
        "b_ppm": 640.0, "a_ppm": 640.0,
        f"{ax}_l_mean": positions[_full_pos_index(axis)], f"{ax}_t_theory": THEORY_TRAVEL[axis],
        f"{ax}_best_abs": 0.02, f"{ax}_cur_ae": 0.03, f"{ax}_cur_w": 1.0,
        f"{ax}_mp": [180.0, 179.929, 0.071],
        f"{ax}_ratio": 1.0, f"{ax}_ppm_new": 640.0,
        f"{ax}_me1": 0.01, f"{ax}_me2": 0.02, f"{ax}_me_max": 0.02,
        f"{ax}_effective_ppm_expected": 640.0,
        f"b{ax}d1": positions, f"b{ax}d2": positions,
        f"b{ax}e1": [0.01] * len(positions), f"b{ax}e2": [0.02] * len(positions),
        f"vd_{ax}": v_pos, f"ve_{ax}": [0.01] * len(v_pos),
        "b1_start_pos": -20.0, "b2_start_pos": -20.0, "v_start_pos": -20.0,
        "b1_g0": 0.0, "b2_g0": 0.0, "v_g0": 0.0,
        "gm_cur": 40.0, "gp_cur": 40.0, "sp_cur": 0.001, "ev_cur": 0.0, "dev_cur": 0.0,
        "mv_st": {"mpos": mpos_sample}, "mv0_st": {"mpos": mpos_sample},
        "chk_st": {"state": "Idle"}, "u_st": {"state": "Idle"},
        "alarm_total": 0, "hard_rec_total": 0, "was_alarm": 0, "hard_flag": 0,
        "gx1": 40.0, "gx2": 40.001, "gx3": 39.999, "gx4": 40.0,
        f"v{ax}_bl": [0.001] * len(v_pos),
        f"v{ax}_me": 0.01, f"v{ax}_mb": 0.002,
        **{f"{p}_{s}": 0.0 for p in ("b1", "b2", "v") for s in ("gb1", "gb2", "gb3", "gb4")},
        **{f"{p}_{s}": -50.0 for p in ("b1", "b2", "v") for s in ("tm_min", "tm_max")},
        **{f"b{s}_gb{i}": 40.0 for s in ("1", "2") for i in (1, 2, 3, 4)},
    }
    sample_ctx["b1_tm_min"], sample_ctx["b1_tm_max"] = -280.0, -20.0
    sample_ctx["b2_tm_min"], sample_ctx["b2_tm_max"] = -280.0, -20.0
    sample_ctx["v_tm_min"], sample_ctx["v_tm_max"] = -280.0, -20.0

    test_steps = list(_iter_test_steps(flow["steps"]))
    ids = [st["id"] for st in test_steps]
    assert len(ids) == len(set(ids)), "测试节点 ID 重复"
    for st in test_steps:
        assert st["retries"] == 0 and st["on_fail"] == "stop"
        assert len(st["actions"]) <= 50, (st["id"], len(st["actions"]))
        for lp in [a for a in st["actions"] if a["type"] == "foreach"]:
            assert len(lp["actions"]) <= 50
        for a in _walk_action_list(list(st.get("actions") or []) + list(st.get("cleanup_actions") or [])):
            if a["type"] == "calc":
                expr = a["expression"]
                assert len(expr) <= 500 and calc_expression_error(expr) is None, expr
                rendered = render_template(expr, sample_ctx)
                assert len(rendered) <= 500 and calc_expression_error(rendered) is None, rendered
            if a["type"] == "assert":
                assert "${" not in str(a.get("message") or "")
        for ch in st.get("charts") or []:
            assert "ref_lines" not in ch

    norm = lambda acts: (
        json.dumps(acts, ensure_ascii=False)
        .replace("b1_", "BX_").replace("b2_", "BX_")
        .replace(f"b{ax}d1", "BD").replace(f"b{ax}d2", "BD")
        .replace(f"b{ax}e1", "BE").replace(f"b{ax}e2", "BE")
        .replace("第1轮", "R").replace("第2轮", "R")
    )
    pre1_loop_idx = next(i for i, a in enumerate(pre1["actions"]) if a["type"] == "foreach")
    pre2_loop_idx = next(i for i, a in enumerate(pre2["actions"]) if a["type"] == "foreach")
    assert pre2_loop_idx + 1 == 35
    assert norm(pre1["actions"][:25]) == norm(pre2["actions"][:25])
    assert norm([pre1["actions"][pre1_loop_idx]]) == norm([pre2["actions"][pre2_loop_idx]])
    assert not any(a.get("operation") in ("config_set", "reset") for a in pre2["actions"])
    verify_loop_idx = next(i for i, a in enumerate(verify["actions"]) if a["type"] == "foreach")
    assert not any(a["type"] == "assert" for a in verify["actions"][verify_loop_idx:])


def build_flow(
    axis: str, alarm_guard: bool = False, product_model: str = "05-MA_A1S", station_code: str = "",
) -> dict[str, Any]:
    if axis not in ("X", "Y", "Z"):
        raise ValueError(axis)
    pre1 = v2.build_pre1_step(axis, alarm_guard)
    pre2 = build_pre2_step(axis, alarm_guard)
    stage = build_ppm_stage_nodes(axis)
    verify = build_verify_step(axis, alarm_guard, atc_restore=True)
    if axis == "Y":
        steps = [v2.build_atc_off_step("Y"), pre1, pre2, *stage, verify, v2.build_atc_restore_step("Y")]
    else:
        steps = [pre1, pre2, *stage, verify]
    flow = {
        "schema_version": 2, "name": script_name_for(axis, alarm_guard),
        "product_model": product_model, "station_code": station_code,
        "variables": {}, "subflows": {}, "max_retests": 10, "steps": steps,
    }
    _self_check(flow, axis)
    if axis != "Y":
        assert "operating_mode" not in json.dumps(flow, ensure_ascii=False)
    return flow


def compile_for_db(db_path: str | Path, flow: dict[str, Any]) -> dict[str, Any]:
    from testsystem.compiler import compile_script

    conn = sqlite3.connect(f"file:{Path(db_path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        comm_types = {row[0]: row[1] or row[0] for row in conn.execute("SELECT name, protocol FROM protocol_configs")}
        comm_configs = {}
        for name, raw in conn.execute("SELECT name, config_json FROM protocol_configs"):
            try:
                comm_configs[name] = json.loads(raw)
            except (TypeError, ValueError):
                comm_configs[name] = {}
    finally:
        conn.close()
    return compile_script(flow, comm_types, comm_configs)


def export_all(out_dir: Path = DEFAULT_OUT_DIR) -> list[dict[str, Any]]:
    from testsystem.compiler import lint_script

    db_path = ROOT / "src" / "data" / "testsystem.db"
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: list[dict[str, Any]] = []
    for ppm_axis in ("X", "Y", "Z"):
        for guard in (False, True):
            flow = build_flow(ppm_axis, alarm_guard=guard)
            compiled = compile_for_db(db_path, flow)
            warnings = lint_script(compiled)
            assert not warnings, warnings
            out_path = out_dir / f"{compiled['name']}.json"
            out_path.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            summary.append({
                "axis": ppm_axis, "alarm_guard": guard, "json_out": str(out_path),
                "steps": [s["id"] for s in compiled["steps"]],
                "lint_warnings": warnings,
            })
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 A1S 原表公式+免写阈值 X/Y/Z 丝杆补偿 6 份 JSON")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = parser.parse_args()
    print(json.dumps(export_all(Path(args.out_dir).resolve()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
