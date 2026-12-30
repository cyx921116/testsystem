# -*- coding: utf-8 -*-
"""生成 X / Y / Z 轴丝杆导程补偿新版流程 JSON（每轴普通版 + 报警自恢复版各 1 份，共 6 份；只写 JSON 不改数据库）。

本版口径（2026-12-30 与用户逐条确认）：
1. 位置给定全部用 G0 默认速度（不设 F）：
   - 普通版 move_machine 不传 feed，驱动 _move 自动下发 `G91G0<轴><距离>`（不带 F）；
   - 报警自恢复版非抛错预走位用 send 发 `G91G0<轴><d_rel>`（不带 F）；精确补到位 move_machine 也不带 feed。
2. 到位后稳定时间在 1s 内：wait_motion（settle_ms=400）+ sleep 300ms（合计约 0.7~0.9s），再采 4 次去极值均值。
3. 校准前第 1 轮与第 2 轮测试一摸一样原样照抄：每轮都有独立的同构 23 动作准备序列
   （弹窗提示 → 0x41 状态字校验 → manual_jog 员工手调本轮起点 → 记录本轮起点 MPos → 脚本 0x42 清零本轴光栅（强制回读为 0）
     → 实测 4 次去极值均值作本轮基准 g0 → 状态字复核 → 含 +2mm 过冲的软限位预检 → 打印记录）→ 同一点位表测量。
   第 2 轮与第 1 轮各自独立变量（b1_* / b2_*），第 2 轮测完后做两轮均值过原点最小二乘写脉冲、拆工装确认、reset 回零。
4. 校准后校验只测一次：校验点重新取全行程等间距「正向去 + 反向回」序列（X 间隔 40 共 16 点、Y 间隔 30 共 14 点、Z 间隔 20 共 12 点），
   最大行程转折点保留 +2mm 过冲再退回以消除反向回差噪音；判据为单轮最大误差 ≤ tolerance（默认 0.02mm），回差按同位置往返配对正常计算。
5. 光栅尺改为测哪轴读/清哪轴通道：X 读/清 X 通道并校验 X轴小数位，Y 读/清 Y 通道并校验 Y轴小数位，Z 同理；
   manual_jog 弹窗通过 grating_axis=当前轴字母 配置弹窗内光栅实时读数与清零按钮的通道（前端 ManualJogPanel 与后端已支持）。
6. 报警自恢复版在单点循环内仍用非抛错 send + wait_for 走位与 $X 清报警；清不掉才弹 optional_if_set input 让员工拆装夹具（输入 1 确认）
   并 send_data 下发 reset 重启，随后 $H 回零再继续未完成点。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from testsystem.protocols import CarveraProtocol  # noqa: E402


def _load_sibling(mod_name: str, filename: str):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


base = _load_sibling("leadscrew_base_for_v2", "build_a1s_leadscrew_comp_flow.py")

T = base._t
SET = base._set
EXEC = base._exec
CALC = base._calc

DEFAULT_PPM = 640
OVERSHOOT_MM = 2
SETTLE_MS = 400
STABLE_SLEEP_MS = 300
PPM_READ_PATTERN = r"is set to\s+([0-9]+(?:\.[0-9]+)?)"
GR_SAMPLE_PARAMS: dict[str, Any] = {"数值格式": "decimal", "稳定次数": 3, "超时毫秒": 2000, "重试次数": 3}
GR_CLEAR_PARAMS: dict[str, Any] = {"回读校验": True, "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}
AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2}
VERIFY_STEP = {"X": 40, "Y": 30, "Z": 20}
TRIMMED4 = (
    lambda names: (
        lambda a, b, c, d: f"round((({a}+{b}+{c}+{d})-max([{a},{b},{c},{d}])-min([{a},{b},{c},{d}]))/2, 4)"
    )(*(T(n) for n in names))
)


def script_name_for(axis: str, alarm_guard: bool) -> str:
    suffix = "（操作员起点-报警自恢复）" if alarm_guard else "（操作员起点）"
    return f"Makera A1S {axis}轴丝杆误差补偿{suffix}"


def verify_table(axis: str) -> tuple[list[int], list[Any]]:
    """按全行程等间距取正向序列，再对称取反向序列组成一趟「正向去 + 反向回」校验点。"""
    max_pos = int(max(base.AXIS_TABLE[axis]["positions"]))
    step = VERIFY_STEP[axis]
    forward = list(range(0, max_pos + 1, step))
    positions = forward + list(forward[-1::-1])
    labels: list[Any] = list(forward) + [f"{max_pos}（反向）"] + list(forward[-2::-1])
    return positions, labels


def _rev_max_index(positions: list[Any]) -> int:
    turn_idx = max(range(len(positions)), key=lambda i: positions[i])
    return turn_idx + 1


def _ppm_read_actions(stage: str, ppm_key: str, fallback: Any) -> list[dict[str, Any]]:
    return [
        EXEC("raw", {"command": f"config-get sd {ppm_key}", "timeout_ms": 10000}, save_as=f"{stage}_ppm_raw"),
        {
            "type": "extract",
            "source": T(f"{stage}_ppm_raw"),
            "pattern": PPM_READ_PATTERN,
            "variable": f"{stage}_ppm",
            "value_type": "number",
            "default": fallback,
        },
    ]


def _round_prep_actions(
    axis: str, prefix: str, round_title: str, pos_list_var: str, grating_comm: str,
) -> list[dict[str, Any]]:
    """每轮测量前完全同构的准备序列（23 个动作）：确认/0x41 校验 → 手调起点 → 0x42 清零本轴通道 → 实测基准 g0 → 软限位预检。"""
    ax = axis.lower()
    mi = AXIS_INDEX[axis]
    direction = f"{ax}_direction"
    p_st = f"{prefix}_st"
    st_pos = f"{prefix}_start_pos"
    t1 = f"{T(st_pos)}+{T(direction)}*min({T(pos_list_var)})"
    t2 = f"{T(st_pos)}+{T(direction)}*(max({T(pos_list_var)})+{OVERSHOOT_MM})"
    lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS[axis]
    gb_names = [f"{prefix}_gb{i}" for i in (1, 2, 3, 4)]

    return [
        {
            "type": "confirm",
            "message": f"{round_title}准备：请确认光栅尺装夹方向对准 {axis} 轴、信号线插读数器 {axis} 通道（确认后点确认）",
            "detail": (
                f"【{round_title}】① 光栅尺本体安装在 {axis} 轴工装并对准 {axis} 轴运动方向，线缆接读数器 {axis} 通道"
                f"（本脚本只读/清 {axis} 通道，勿插错通道）；"
                f"② 读数器 {axis} 通道已设为 mm、关闭直径模式、小数位 ≥2（建议 3 位）；"
                f"③ 本轮起点由你在下一步手动点动窗口里自己调；最大行程测完会多走 {OVERSHOOT_MM}mm 再退回 {OVERSHOOT_MM}mm 消回差，"
                "起点请预留最大行程 +2mm 过冲余量；关窗后脚本会自动清零一次本轴光栅并实测本轮零点基准。"
            ),
        },
        EXEC("读取全部坐标（0x41 大端）", {"稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}, save_as=f"{prefix}_gr_pre", comm=grating_comm),
        {"type": "assert", "actual": T(f"{prefix}_gr_pre.单位"), "operator": "equals", "expected": 0,
         "message": f"{round_title}开跑前光栅 0x41 状态字校验未通过：单位 bit0 != 0（非 mm），请先在读数器设为 mm 后重试"},
        {"type": "assert", "actual": T(f"{prefix}_gr_pre.直径"), "operator": "equals", "expected": 0,
         "message": f"{round_title}开跑前光栅 0x41 状态字校验未通过：直径模式 bit1 != 0（读数翻倍），请先关闭直径模式后重试"},
        {"type": "assert", "actual": T(f"{prefix}_gr_pre.{axis}轴小数位"), "operator": "between", "expected": [2, 7],
         "message": f"{round_title}开跑前光栅 {axis} 通道小数位不在 2~7，请在读数器设为 ≥2 位小数后重试"},
        {
            "type": "manual_jog",
            "message": f"{round_title}：请手动点动到本轮测量起点，完成后点【完成调整，继续测试】",
            "detail": (
                f"弹窗内光栅区已绑定 {axis} 通道：实时读数显示的就是读数器 {axis} 通道，【清零】按钮也只清 {axis} 通道。"
                f"请把 {axis} 轴调到预留行程充足的本轮起点。点【完成调整，继续测试】关窗后，脚本记录当前机器 {axis} 轴 MPos 为本轮起点，"
                f"随后自动对 {axis} 通道做一次 0x42 清零（强制回读校验），再读 4 次实测值去极值作为本轮零点基准 g0。"
            ),
            "axes": ["X", "Y", "Z"],
            "step": 1,
            "feed": 600,
            "grating_comm": grating_comm,
            "grating_axis": axis,
        },
        EXEC("status", {"timeout_ms": 8000}, save_as=p_st),
        SET(st_pos, T(f"{p_st}.mpos.{mi}")),
        EXEC(f"清零{axis}轴", dict(GR_CLEAR_PARAMS), comm=grating_comm),
        *[EXEC(f"读取{axis}轴坐标", dict(GR_SAMPLE_PARAMS), save_as=vn, comm=grating_comm) for vn in gb_names],
        CALC(f"{prefix}_g0", TRIMMED4(gb_names)),
        EXEC("读取状态解码", {"稳定次数": 3, "重试次数": 3}, save_as=f"{prefix}_gr_st", comm=grating_comm),
        {"type": "assert", "actual": T(f"{prefix}_gr_st.单位"), "operator": "equals", "expected": 0,
         "message": f"{round_title}手动调试后光栅单位不是 mm（bit0!=0），已拒绝测量"},
        {"type": "assert", "actual": T(f"{prefix}_gr_st.直径"), "operator": "equals", "expected": 0,
         "message": f"{round_title}手动调试后光栅直径模式未关闭（bit1!=0），已拒绝测量"},
        {"type": "assert", "actual": T(f"{prefix}_gr_st.{axis}轴小数位"), "operator": "between", "expected": [2, 7],
         "message": f"{round_title}手动调试后光栅 {axis} 通道小数位不在 2~7，已拒绝测量"},
        CALC(f"{prefix}_tm_min", f"min({t1},{t2})"),
        CALC(f"{prefix}_tm_max", f"max({t1},{t2})"),
        {"type": "assert", "actual": T(f"{prefix}_tm_min"), "operator": "between", "expected": [lo, hi],
         "message": f"{round_title}起点叠加行程（含最大行程+2mm过冲）后超出 {axis} 软限位下限 {lo:g}，请把起点往机械零位方向多调一点"},
        {"type": "assert", "actual": T(f"{prefix}_tm_max"), "operator": "between", "expected": [lo, hi],
         "message": f"{round_title}起点叠加行程（含最大行程+2mm过冲）后超出 {axis} 软限位上限 {hi:g}，请调整起点"},
        {
            "type": "print",
            "label": f"{round_title}起点与基准记录",
            "value": (
                f"{round_title}本轮起点 MPos {axis}={T(st_pos)} mm，光栅 {axis} 通道已清零后实测基准 g0={T(f'{prefix}_g0')} mm"
                f"（4 次去极值均值实测值），方向系数={T(direction)}（目标 MPos = 本轮起点 + 方向系数 × 行程）"
            ),
        },
    ]


def _sample_tail(
    axis: str, round_label: str, tm_var: str, g0_var: str, data_var: str, err_var: str,
    prefix_actions: list[dict[str, Any]], grating_comm: str,
) -> list[dict[str, Any]]:
    """G0 到位后稳定 ≤1s + 4 次采样去极值 + 记录点位（无前导采样 2s 静置，稳定等待为 wait_motion(400ms)+sleep(300ms)）。"""
    gm_var = "gm_cur"
    gp_var = "gp_cur"
    ev_var = "ev_cur"
    dev_var = "dev_cur"
    sp_var = "sp_cur"
    sample_vars = ["gx1", "gx2", "gx3", "gx4"]
    samples_block: list[dict[str, Any]] = []
    for i, sv in enumerate(sample_vars):
        if i > 0:
            samples_block.append({"type": "sleep", "duration_ms": 60})
        samples_block.append(EXEC(f"读取{axis}轴坐标", dict(GR_SAMPLE_PARAMS), save_as=sv, comm=grating_comm))
    lit4 = "[" + ",".join(T(v) for v in sample_vars) + "]"
    mi = AXIS_INDEX[axis]
    return [
        *prefix_actions,
        EXEC("wait_motion", {"timeout_ms": 60000, "settle_ms": SETTLE_MS, "poll_ms": 50, "tolerance": 0.01}),
        {"type": "sleep", "duration_ms": STABLE_SLEEP_MS},
        *samples_block,
        CALC(sp_var, f"round(max({lit4})-min({lit4}), 4)"),
        {"type": "assert", "actual": T(sp_var), "operator": "between", "expected": [0, 0.05],
         "message": f"{round_label}单点 4 次光栅采样极差超过 0.05mm（现场振动/干扰噪声过大），已中止"},
        CALC(gm_var, TRIMMED4(sample_vars)),
        CALC(gp_var, "round(abs(" + T(gm_var) + " - " + T(g0_var) + "), 4)"),
        CALC(dev_var, "round(abs(" + T(gp_var) + " - " + T("pos") + "), 4)"),
        CALC(ev_var, "round(" + T("pos") + " - " + T(gp_var) + ", 4)"),
        {
            "type": "print",
            "label": f"{axis}轴逐点走位记录",
            "value": (
                f"{round_label} 序号(从0起)=${{p_idx}}：表格行程=${{pos}} mm，目标MPos=${{{tm_var}}} mm，"
                f"到位MPos={T(f'mv_st.mpos.{mi}')} mm，光栅相对行程(4次去极值均值)=${{{gp_var}}} mm，误差=${{{ev_var}}} mm"
            ),
        },
        {"type": "assert", "actual": T(dev_var), "operator": "between", "expected": [0, 5.0],
         "message": f"{round_label}光栅相对行程与表格行程偏差超过 5mm（见紧邻上方逐点走位记录），已中止"},
        SET(data_var, T(gp_var), append=True),
        SET(err_var, T(ev_var), append=True),
    ]


def _alarm_recovery_prefix(axis: str, tm_var: str, rev_idx: int) -> list[dict[str, Any]]:
    ax = axis.lower()
    mi = AXIS_INDEX[axis]
    direction = f"{ax}_direction"
    return [
        CALC("is_rev_max", f"min(max(1 - abs({T('p_idx')} - {rev_idx}), 0), 1)"),
        CALC("tm_over", f"{T(tm_var)} + {T('is_rev_max')} * {T(direction)} * {OVERSHOOT_MM}"),
        EXEC("status", {"timeout_ms": 8000}, save_as="mv0_st"),
        CALC("d_rel", f"round({T('tm_over')} - {T(f'mv0_st.mpos.{mi}')}, 3)"),
        {"type": "send", "data": f"G91G0{axis}{T('d_rel')}"},
        {"type": "sleep", "duration_ms": 250},
        EXEC("wait_for", {
            "source": "status", "path": "state", "operator": "not_equals", "expected": "Run",
            "timeout_ms": 60000, "poll_ms": 50,
        }, save_as="mv_end_st"),
        {"type": "sleep", "duration_ms": 300},
        EXEC("status", {"timeout_ms": 8000}, save_as="chk_st"),
        {
            "type": "extract", "source": f"{T('chk_st.state')}1", "pattern": r"^Alarm(1)$",
            "variable": "was_alarm", "value_type": "number", "default": 0,
        },
        CALC("alarm_total", f"round({T('alarm_total')} + {T('was_alarm')}, 0)"),
        {"type": "send", "data": "$X"},
        {"type": "sleep", "duration_ms": 1500},
        EXEC("status", {"timeout_ms": 8000}, save_as="u_st"),
        {
            "type": "extract", "source": f"{T('u_st.state')}1", "pattern": r"^Idle(1)$",
            "variable": "rec_input_val", "value_type": "number", "default": "",
        },
        {
            "type": "extract", "source": f"{T('u_st.state')}1", "pattern": r"^Alarm(1)$",
            "variable": "hard_flag", "value_type": "number", "default": 0,
        },
        CALC("hard_rec_total", f"round({T('hard_rec_total')} + {T('hard_flag')}, 0)"),
        {
            "type": "input",
            "variable": "rec_input_val",
            "optional_if_set": True,
            "input_mode": "number",
            "min": 1,
            "max": 1,
            "label": "硬报警拆装确认",
            "message": (
                f"【{axis} 轴报警清不掉】机器经 $X 自动清报警后仍处于 Alarm 状态。"
                "请员工现在拆装夹具排除卡滞、碰撞或干涉后重新装夹妥当，然后在弹窗中输入数字 1 并点确认。"
                "确认后机器将自动重启 MCU 并回零，随后继续未完成的测量任务。"
            ),
            "send_data": "reset",
        },
        {
            "type": "extract", "source": f"$H#{T('u_st.state')}", "pattern": r"\$H(?=#Alarm$)",
            "variable": "home_cmd", "value_type": "text", "default": "$X",
        },
        {"type": "sleep", "duration_ms": 120},
        EXEC("wait_for", {
            "source": "status", "path": "state", "operator": "equals", "expected": "Idle",
            "timeout_ms": 120000, "poll_ms": 200,
        }, save_as="idle_st"),
        {"type": "send", "data": T("home_cmd")},
        {"type": "sleep", "duration_ms": 300},
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": SETTLE_MS, "poll_ms": 100, "tolerance": 0.01}),
        EXEC("move_machine", {
            "axis": axis, "position": T(tm_var),
            "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
        }, save_as="mv_st"),
    ]


def _measure_body(
    axis: str, tm_var: str, start_var: str, g0_var: str, data_var: str, err_var: str,
    positions: list[Any], grating_comm: str, alarm_guard: bool, round_label: str,
) -> list[dict[str, Any]]:
    ax = axis.lower()
    direction = f"{ax}_direction"
    rev_idx = _rev_max_index(positions)
    tm_calc = CALC(tm_var, f"{T(start_var)} + {T(direction)} * {T('pos')}")
    if alarm_guard:
        prefix = [tm_calc, *_alarm_recovery_prefix(axis, tm_var, rev_idx)]
    else:
        move_params = {"axis": axis, "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000}  # 无 feed → G91G0 默认速度
        prefix = [
            tm_calc,
            CALC("is_rev_max", f"min(max(1 - abs({T('p_idx')} - {rev_idx}), 0), 1)"),
            CALC("tm_over", f"{T(tm_var)} + {T('is_rev_max')} * {T(direction)} * {OVERSHOOT_MM}"),
            EXEC("move_machine", {**move_params, "position": T("tm_over")}, save_as="ov_st"),
            EXEC("wait_motion", {"timeout_ms": 60000, "settle_ms": SETTLE_MS, "poll_ms": 50, "tolerance": 0.01}),
            EXEC("move_machine", {**move_params, "position": T(tm_var)}, save_as="mv_st"),
        ]
    body = _sample_tail(axis, round_label, tm_var, g0_var, data_var, err_var, prefix, grating_comm)
    assert len(body) <= 50, f"{axis} 循环体动作数 {len(body)} 超 50"
    return body


def _test_step(step_id: str, name: str, actions: list[dict[str, Any]], charts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    assert len(actions) <= 50, f"{step_id} 顶层动作数 {len(actions)} 超 50"
    return {
        "type": "test", "id": step_id, "name": name, "protocol": "carvera",
        "timeout_ms": 1800000, "retries": 0, "retry_ask": False, "on_fail": "stop",
        "charts": charts or [], "actions": actions,
    }


def build_pre1_step(axis: str, alarm_guard: bool) -> dict[str, Any]:
    ax = axis.lower()
    positions = list(base.AXIS_TABLE[axis]["positions"])
    pos_list = f"pos_list_{ax}"
    actions: list[dict[str, Any]] = [SET(pos_list, positions), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "b1", "补偿前第1轮", pos_list, "sad350")
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "tm_cur", "b1_start_pos", "b1_g0", f"b{ax}_data1", f"b{ax}_err1", positions, "sad350", alarm_guard, "补偿前第1轮"),
    }
    counter_init = [SET("alarm_total", 0), SET("hard_rec_total", 0)] if alarm_guard else []
    full = actions + prep + counter_init + [loop]
    return _test_step(f"lead_comp_{ax}_pre1", f"{axis} 轴丝杆补偿-校准前第1轮测试", full)


def build_pre2_step(axis: str, alarm_guard: bool, tolerance: float = 0.02) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = base.AXIS_TABLE[axis]["ppm_key"]
    positions = list(base.AXIS_TABLE[axis]["positions"])
    pos_list = f"pos_list_{ax}"
    fit_idx = base._fit_indices(positions)
    m_fit = len(fit_idx)
    sl_v, yf_v, ppm_new_v = f"{ax}_sl", f"{ax}_yf", f"{ax}_ppm_new"
    init: list[dict[str, Any]] = [SET(pos_list, positions), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "b2", "补偿前第2轮", pos_list, "sad350")
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "tm_cur", "b2_start_pos", "b2_g0", f"b{ax}_data2", f"b{ax}_err2", positions, "sad350", alarm_guard, "补偿前第2轮"),
    }
    px_fit = [T(f"{pos_list}.{i}") for i in fit_idx]
    y_avg_items = ", ".join(f"(({T(f'b{ax}_data1.{i}')} + {T(f'b{ax}_data2.{i}')}) / 2)" for i in fit_idx)
    sxy0_expr = "+".join(f"{px_fit[k]}*{T(f'{yf_v}.{k}')}" for k in range(m_fit))
    sxx_expr = "+".join(f"{px_fit[k]}**2" for k in range(m_fit))
    tail = [
        *_ppm_read_actions("b", ppm_key, DEFAULT_PPM),
        CALC(yf_v, f"round([{y_avg_items}], 4)"),
        CALC(sl_v, f"round(({sxy0_expr})/({sxx_expr}), 8)"),
        {"type": "assert", "actual": T(sl_v), "operator": "between", "expected": [0.95, 1.05],
         "message": "补偿前两轮正向拟合段过原点斜率超出 [0.95, 1.05]（疑似光栅打滑或读错通道），拒绝写入脉冲"},
        CALC(ppm_new_v, f"round({T('b_ppm')} / {T(sl_v)}, 3)"),
        EXEC("config_set", {"key": ppm_key, "value": T(ppm_new_v), "timeout_ms": 15000}),
        {
            "type": "confirm",
            "message": f"{ppm_key} 脉冲参数已写入，重启 MCU 前请先拆下 {axis} 轴工装与光栅尺（确认拆好后点确认）",
            "detail": (
                f"补偿值已写入 {ppm_key}，但需重启 MCU 才生效；重启后必须 home 回零，工装未拆极易干涉撞轴。"
                f"请拆下光栅尺与 {axis} 轴工装并放到安全位置、确认三轴回零无干涉后点【确认继续】，随后机器 reset 重启并回零。"
            ),
        },
        EXEC("reset", {"timeout_ms": 15000}),
        EXEC("wait_for", {"source": "status", "path": "state", "operator": "equals", "expected": "Idle",
                          "timeout_ms": 120000, "poll_ms": 200}, save_as=f"{ax}_rb_idle"),
        EXEC("home", {"timeout_ms": 120000}),
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": SETTLE_MS, "poll_ms": 100}),
        {
            "type": "print",
            "label": "补偿前两轮完成与脉冲写入",
            "value": (
                f"{axis} 轴补偿前两轮（第1/第2轮各自独立手调起点并清零实测基准：第1轮起点={T('b1_start_pos')} g0={T('b1_g0')}，"
                f"第2轮起点={T('b2_start_pos')} g0={T('b2_g0')}）；过原点 LSQ 斜率 s0={T(sl_v)}，{ppm_key} 由 {T('b_ppm')} 改为 {T(ppm_new_v)}"
                "（已写入并 reset 回零，供校准后校验使用）。"
            ),
        },
    ]
    charts = [
        {
            "title": "${sn} · " + f"{axis}补偿前两轮误差对比", "y_unit": "mm", "auto_open": False,
            "x_labels": list(base.AXIS_TABLE[axis]["labels"]),
            "ref_lines": [
                {"value": tolerance, "label": f"+{tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-{tolerance:g}", "color": "#eab308"},
            ],
            "series": [
                {"name": "补偿前第1轮误差", "values": T(f"b{ax}_err1"), "color": "#ef4444"},
                {"name": "补偿前第2轮误差", "values": T(f"b{ax}_err2"), "color": "#d946ef"},
            ],
        },
    ]
    return _test_step(f"lead_comp_{ax}_pre2", f"{axis} 轴丝杆补偿-校准前第2轮测试与脉冲写入",
                      init + prep + [loop] + tail, charts=charts)


def build_verify_step(axis: str, tolerance: float = 0.02, alarm_guard: bool = False) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = base.AXIS_TABLE[axis]["ppm_key"]
    v_pos, v_labels = verify_table(axis)
    pos_list = f"v_pos_list_{ax}"
    fit_idx = base._fit_indices(v_pos)
    refs = base._backlash_refs(v_pos)
    stats_v = f"{ax}_vstats"
    data_v, err_v = f"v{ax}_data", f"v{ax}_err"

    init = [SET(pos_list, v_pos), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "v", "校准后校验", pos_list, "sad350")
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "tm_cur", "v_start_pos", "v_g0", data_v, err_v, v_pos, "sad350", alarm_guard, "校准后校验"),
    }
    stats_loop_actions = base._stats_loop_actions(axis, v_pos, fit_idx, refs)
    for a in stats_loop_actions:
        if a.get("type") == "set" and a.get("variable") == f"{ax}_stats":
            a["variable"] = stats_v

    blocks = _verify_excel_blocks(axis, v_labels, data_v, err_v, stats_v, tolerance)
    common_xlsx: dict[str, Any] = {"path": f"光栅尺数据/${{sn}}_{axis}轴丝杆.xlsx", "start_row": 1, "start_col": 1}
    tail = [
        SET(stats_v, []),
        {"type": "foreach", "items": [T(err_v)], "variable": "e", "actions": stats_loop_actions},
        *_ppm_read_actions("a", ppm_key, T(f"{ax}_ppm_new")),
        CALC(f"{ax}_fmax", T(f"{stats_v}.0.0")),
        EXEC("write_excel", {**common_xlsx, **blocks}, save_as=f"{ax}_xlsx_verify"),
        {
            "type": "print",
            "label": "校准后单次校验结果",
            "value": (
                f"{axis} 轴校准后单次校验（正向去+反向回等间距布点共 {len(v_pos)} 点，最大行程处 +2mm 过冲退回，测量前已清零实测基准）："
                f"本轮起点 MPos={T('v_start_pos')} mm、基准 g0={T('v_g0')} mm，{ppm_key} 当前={T('a_ppm')} steps/mm；"
                f"最大误差={T(f'{stats_v}.0.0')} mm（判据 ≤{tolerance:g}），最大回差={T(f'{stats_v}.0.1')} mm，"
                f"局部最大幅值={T(f'{stats_v}.0.2')} mm，残差峰谷={T(f'{stats_v}.0.3')} mm。Excel：{T(f'{ax}_xlsx_verify.path')}"
            ),
        },
        {"type": "assert", "actual": T(f"{ax}_fmax"), "operator": "lte", "expected": tolerance,
         "message": f"{axis} 轴校准后校验最大误差应 ≤ {tolerance:g} mm（单趟校验结果已写入 Excel、曲线与报告）"},
    ]
    st_ref = lambda col_i: T(f"{stats_v}.0.{col_i}")  # noqa: E731
    charts = [
        {
            "title": "${sn} · " + f"{axis}校准后校验误差（正向去反向回）", "y_unit": "mm", "auto_open": True,
            "x_labels": v_labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+公差 {tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-公差 {tolerance:g}", "color": "#eab308"},
            ],
            "series": [{"name": "校准后校验误差", "values": T(err_v), "color": "#22c55e"}],
        },
        {
            "title": "${sn} · " + f"{axis}校验每点回差与局部残差", "y_unit": "mm", "auto_open": False,
            "x_labels": v_labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+{tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-{tolerance:g}", "color": "#eab308"},
            ],
            "series": [
                {"name": "每点回差", "values": st_ref(5), "color": "#3b82f6"},
                {"name": "局部去趋势残差", "values": st_ref(6), "color": "#d946ef"},
            ],
        },
        {
            "title": "${sn} · " + f"{axis}校验光栅实测行程", "y_unit": "mm", "auto_open": False,
            "x_labels": v_labels,
            "series": [{"name": "光栅相对行程 gp", "values": T(data_v), "color": "#3b82f6"}],
        },
    ]
    return _test_step(f"lead_comp_{ax}_verify", f"{axis} 轴丝杆补偿-校准后单次校验", init + prep + [loop] + tail, charts=charts)


def _verify_excel_blocks(axis: str, v_labels: list[Any], data_v: str, err_v: str, stats_v: str, tolerance: float) -> dict[str, Any]:
    n = len(v_labels)
    idx_range = range(n)
    rows = [
        [f"${{sn}} · {axis}轴丝杆校准后单次校验（正向去反向回等距点）"],
        ["项目"] + list(v_labels),
        ["光栅相对行程 gp"] + [T(f"{data_v}.{i}") for i in idx_range],
        ["误差 err=pos-gp"] + [T(f"{err_v}.{i}") for i in idx_range],
        ["每点回差 bl"] + [f"${{{stats_v}.0.5.{i}}}" for i in idx_range],
        ["局部去趋势残差 loc"] + [f"${{{stats_v}.0.6.{i}}}" for i in idx_range],
        ["最大误差(mm)", T(f"{stats_v}.0.0"), "公差(mm)", tolerance, "最大回差(mm)", T(f"{stats_v}.0.1")],
    ]
    return {
        "sheet": f"{axis}校验数据", "title_row": 1, "rows": rows, "merges": [],
        "bold_rows": [0, 1], "blue_cols": [], "widths": {"A": 22}, "number_format": "0.0000",
    }


def build_flow(
    axis: str, alarm_guard: bool = False, product_model: str = "05-MA_A1S",
    station_code: str = "", tolerance: float = 0.02,
) -> dict[str, Any]:
    if axis not in ("X", "Y", "Z"):
        raise ValueError(axis)
    variables: dict[str, Any] = {}
    steps = [build_pre1_step(axis, alarm_guard), build_pre2_step(axis, alarm_guard, tolerance=tolerance),
             build_verify_step(axis, tolerance=tolerance, alarm_guard=alarm_guard)]
    flow = {
        "schema_version": 2, "name": script_name_for(axis, alarm_guard),
        "product_model": product_model, "station_code": station_code,
        "variables": variables, "subflows": {}, "max_retests": 10, "steps": steps,
    }
    _self_check(flow, axis)
    return flow


def _self_check(flow: dict[str, Any], axis: str) -> None:
    from testsystem.utils import calc_expression_error, render_template

    ax = axis.lower()
    mi = AXIS_INDEX[axis]
    pre1, pre2, verify = flow["steps"]
    for st in (pre1, pre2, verify):
        assert len(st["actions"]) <= 50
        for a in st["actions"]:
            if a["type"] == "foreach":
                assert len(a["actions"]) <= 50
                assert all(x["type"] != "foreach" for x in a["actions"])
        for a in _walk_actions(st["actions"]):
            if a["type"] == "calc":
                assert len(a["expression"]) <= 500
                assert calc_expression_error(a["expression"]) is None, a["expression"]
            if a["type"] == "assert":
                assert "${" not in str(a.get("message") or "")
    # 校准前第 1、2 轮前 2 个 SET 之后的 23 个准备动作结构完全一摸一样（把 b1_/b2_ 归一化后逐项 JSON 相等）
    def norm(actions: list[dict[str, Any]]) -> str:
        s = json.dumps(actions, ensure_ascii=False)
        return s.replace("b1_", "BX_").replace("b2_", "BX_").replace("补偿前第1轮", "ROUND").replace("补偿前第2轮", "ROUND")
    s1 = norm(pre1["actions"][2:25])
    s2 = norm(pre2["actions"][2:25])
    assert s1 == s2 and len(pre1["actions"][2:25]) == 23 and len(pre2["actions"][2:25]) == 23
    assert len(verify["actions"][2:25]) == 23


def _walk_actions(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk_actions(a.get("actions") or [])


def compile_for_db(db_path: str | Path, flow: dict[str, Any]) -> dict[str, Any]:
    import sqlite3
    from testsystem.compiler import compile_script

    conn = sqlite3.connect(str(db_path))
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


def export_all(out_dir: Path, tolerance: float = 0.02) -> list[dict[str, Any]]:
    from testsystem.compiler import lint_script

    db_path = ROOT / "src" / "data" / "testsystem.db"
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: list[dict[str, Any]] = []
    for axis in ("X", "Y", "Z"):
        for alarm_guard in (False, True):
            flow = build_flow(axis, alarm_guard=alarm_guard, tolerance=tolerance)
            compiled = compile_for_db(db_path, flow)
            warnings = lint_script(compiled)
            out_path = out_dir / f"{compiled['name']}.json"
            out_path.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            summary.append({
                "axis": axis, "alarm_guard": alarm_guard, "json_out": str(out_path),
                "steps": [s["id"] for s in compiled["steps"]],
                "top_actions": [len(s["actions"]) for s in compiled["steps"]],
                "lint_warnings": warnings,
            })
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="生成新版 X/Y/Z 丝杆补偿 6 份 JSON（G0 默认速度、前 2 轮独立手调起点清零、后 1 次正反向等距校验）")
    parser.add_argument("--out-dir", default=str(ROOT / "data"))
    parser.add_argument("--tolerance", type=float, default=0.02)
    args = parser.parse_args()
    print(json.dumps(export_all(Path(args.out_dir).resolve(), args.tolerance), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
