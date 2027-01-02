# -*- coding: utf-8 -*-
"""生成 X / Y / Z 轴丝杆导程补偿新版流程 JSON（每轴普通版 + 报警自恢复版各 1 份，共 6 份；只写 JSON 不改数据库）。

本版口径（2026-12-30 按用户确认的图片点位表与 ISO 选点要求）：
1. 位置给定全部用 G0 默认速度（不设 F）：
   - 普通版 move_machine 不传 feed（驱动下发 `G91G0<轴><距离>`，不带 F）；
   - 报警自恢复版非抛错预走位 send 发 `G91G0<轴><d_rel>`（不带 F），补到位 move_machine 也不带 feed。
2. 每个测量点到位稳定时间 2s：先 wait_motion（settle_ms=500）确认停稳，再固定 sleep 2000ms 静置后采样。
3. 校准前点位严格按用户图片表：预压段前两个值 20、10（走 20 再退回 10 的预压动作）与正向末列过冲 282/182/102 均「只走位、不记入数组、不参与计算」：
   - 每轮先额外执行辅助预压走位 20 → 10（目标 MPos = 起点 + direction*20、起点 + direction*10）；
   - X 正式正向测点 [20,40,…,280]（14 点）→ 额外多走到 282（不记数）→ 退回 2mm 到 280 开始反向测点 [280,260,…,0]（15 点），共 29 个测量值；
   - Y 正式正向测点 [20,40,…,180]（9 点）→ 过冲 182 不记数 → 退回 180 反向 [180,160,…,0]（10 点），共 19 个测量值；
   - Z 正式正向测点 [20,40,60,80,100]（5 点）→ 过冲 102 不记数 → 退回 100 反向 [100,80,60,40,20,0]（6 点），共 11 个测量值。
4. 校准前第 1 轮与第 2 轮一摸一样原样照抄：各自独立的同构 23 动作准备序列
   （弹窗提示 → 0x41 状态字校验 → manual_jog 员工手调本轮起点 → 记录本轮起点 → 0x42 清零本轴通道光栅（回读为 0）
     → 实测 4 次去极值均值作本轮基准 g0 → 状态字复核 → 含 +2mm 过冲的软限位预检 → 打印）→ 同一点位表测一轮。
   第 2 轮测完后，把正、反向全部正式测点（X 29 点、Y 19 点、Z 11 点）的两轮行程均值一起纳入过原点 LSQ（s0=Σxy/Σx²）算脉冲写入
   （仅循环外的预压 20→10 和过冲 282/182/102 辅助走位点不参与计算）。
5. 校准后校验只测一次，按 ISO 230-2 全行程等间距均匀布点（含 0 与满行程端点，整数步距，剔除预压重复点）的一趟正向趋近+反向趋近循环：
   - X 步距 40：正向 0,40,…,280 + 反向 240,…,0（15 点）；
   - Y 步距 30：正向 0,30,…,180 + 反向 150,…,0（13 点）；
   - Z 步距 20：正向 0,20,…,100 + 反向 80,…,0（11 点）。
   该循环无需额外过冲（最大点本身即为转折点直接进入反向趋近），判据为单趟最大误差 ≤ tolerance（默认 0.02mm），同位置往返配对算最大回差。
6. 光栅测哪轴读/清哪轴通道（X/Y/Z 对应 读取/清零<X/Y/Z>轴 与 <X/Y/Z>轴小数位），manual_jog 弹窗 grating_axis=axis。
7. 所有 calc 表达式严格 ≤500 字符（去极值、LSQ 与回差均已按点位数控制长度并经运行时样例渲染校验）。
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
SETTLE_MS = 500
STABLE_SLEEP_MS = 2000  # 每个轴到位稳定 2 秒
PPM_READ_PATTERN = r"is set to\s+([0-9]+(?:\.[0-9]+)?)"
GR_SAMPLE_PARAMS: dict[str, Any] = {"数值格式": "decimal", "稳定次数": 3, "超时毫秒": 2000, "重试次数": 3}
GR_CLEAR_PARAMS: dict[str, Any] = {"回读校验": True, "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}
AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2}

# 图片正向行（最后一格 282/182/102 为 +2mm 过冲指令，不参与测量记录）与反向行（全部实测）
IMAGE_FORWARD_FULL: dict[str, list[int]] = {
    "X": [20, 10, 20, 40, 60, 80, 100, 120, 140, 160, 180, 200, 220, 240, 260, 280, 282],
    "Y": [20, 10, 20, 40, 60, 80, 100, 120, 140, 160, 180, 182],
    "Z": [20, 10, 20, 40, 60, 80, 100, 102],
}
IMAGE_REVERSE: dict[str, list[int]] = {
    "X": [280, 260, 240, 220, 200, 180, 160, 140, 120, 100, 80, 60, 40, 20, 0],
    "Y": [180, 160, 140, 120, 100, 80, 60, 40, 20, 0],
    "Z": [100, 80, 60, 40, 20, 0],
}
ISO_VERIFY_STEP = {"X": 40, "Y": 30, "Z": 20}


def pre_measured_positions(axis: str) -> list[int]:
    # 去掉正向前两格预压 20、10 与末列过冲 282/182/102（这三格均只走位不参与计算）；图片第 3 格 20 为首个正式测点
    fwd = IMAGE_FORWARD_FULL[axis][:-1]
    assert IMAGE_FORWARD_FULL[axis][-1] - fwd[-1] == OVERSHOOT_MM, axis
    assert fwd[0] == 20 and fwd[1] == 10 and fwd[2] == 20, axis
    return list(fwd[2:]) + IMAGE_REVERSE[axis]


def pre_labels(axis: str) -> list[Any]:
    fwd = IMAGE_FORWARD_FULL[axis][2:-1]
    rev = IMAGE_REVERSE[axis]
    return list(fwd) + [f"{rev[0]}（反向）"] + list(rev[1:])


def verify_table(axis: str) -> tuple[list[int], list[Any]]:
    """ISO 230-2 全行程等间距目标点的一趟正向趋近+反向趋近循环（剔除重复端点与预压点，正反向同位置可配对回差）。"""
    max_pos = int(max(IMAGE_REVERSE[axis]))
    step = ISO_VERIFY_STEP[axis]
    forward = list(range(0, max_pos + 1, step))
    reverse = list(forward[-2::-1])
    positions = forward + reverse
    labels: list[Any] = list(forward) + [f"{v}（反向）" for v in reverse]
    return positions, labels


def _rev_max_index(positions: list[Any]) -> int:
    # 存在重复最大点时返回第二个最大点下标（预序列反向首点）；无重复最大点（ISO 校验循环）返回 -1 表示不做额外过冲
    first_max = max(range(len(positions)), key=lambda i: positions[i])
    for i in range(first_max + 1, len(positions)):
        if positions[i] == positions[first_max]:
            return i
    return -1


def _trimmed4_expr(names: list[str]) -> str:
    a, b, c, d = (T(n) for n in names)
    lit = f"[{a},{b},{c},{d}]"
    return f"round((({a}+{b}+{c}+{d})-max({lit})-min({lit}))/2, 4)"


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
    mi = AXIS_INDEX[axis]
    direction = f"{axis.lower()}_direction"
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
                f"③ 本轮起点由你在下一步手动点动窗口里自己调；最大行程测完会多走 {OVERSHOOT_MM}mm 再退回 {OVERSHOOT_MM}mm 消回差（过冲点不参与计算），"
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
        CALC(f"{prefix}_g0", _trimmed4_expr(gb_names)),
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


def _wp1_calc_actions(axis: str, tm_var: str, rev_idx: int) -> list[dict[str, Any]]:
    """计算循环内辅助路点（不记数组）：仅反向首点 rev_idx 去最大行程+2 过冲；其余 wp1 == tm_cur（零位移不重复走位）。"""
    direction = f"{axis.lower()}_direction"
    return [
        CALC("w_over", f"min(max(1 - abs({T('p_idx')} - {rev_idx}), 0), 1)"),
        CALC("tm_wp1", f"round({T(tm_var)}+{T('w_over')}*{T(direction)}*{OVERSHOOT_MM},4)"),
    ]


def _preload_moves(axis: str, start_var: str) -> list[dict[str, Any]]:
    """每轮测量前在循环外完成的预压辅助走位 20 → 10（两个点均只走位、不读数、不进数组；随后循环首个测点从 20 开始）。"""
    direction = f"{axis.lower()}_direction"
    move_params = {"axis": axis, "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000}
    return [
        CALC("pre_pos_20", f"round({T(start_var)}+{T(direction)}*20,4)"),
        CALC("pre_pos_10", f"round({T(start_var)}+{T(direction)}*10,4)"),
        EXEC("move_machine", {**move_params, "position": T("pre_pos_20")}, save_as="pre_mv_st"),
        EXEC("move_machine", {**move_params, "position": T("pre_pos_10")}, save_as="pre_mv_st"),
        EXEC("wait_motion", {"timeout_ms": 60000, "settle_ms": SETTLE_MS, "poll_ms": 50, "tolerance": 0.01}),
    ]


def _alarm_recovery_prefix(axis: str, tm_var: str, wp1_var: str) -> list[dict[str, Any]]:
    mi = AXIS_INDEX[axis]
    return [
        EXEC("status", {"timeout_ms": 8000}, save_as="mv0_st"),
        CALC("d_rel", f"round({T(wp1_var)} - {T(f'mv0_st.mpos.{mi}')}, 3)"),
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
    axis: str, start_var: str, g0_var: str, data_var: str, err_var: str,
    positions: list[Any], grating_comm: str, alarm_guard: bool, round_label: str,
    mpos_var: str, sp_var: str,
) -> list[dict[str, Any]]:
    tm_var = "tm_cur"
    wp1_var = "tm_wp1"
    direction = f"{axis.lower()}_direction"
    rev_idx = _rev_max_index(positions)
    pre_part = [CALC(tm_var, f"{T(start_var)} + {T(direction)} * {T('pos')}"),
                *_wp1_calc_actions(axis, tm_var, rev_idx)]
    if alarm_guard:
        move_part = [*pre_part, *_alarm_recovery_prefix(axis, tm_var, wp1_var)]
    else:
        move_params = {"axis": axis, "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000}  # 无 feed → G91G0 默认速度
        # wp1 为只走位不记数的路点（预压点 10 或过冲 282/182/102）；wp1==tm_cur 时第二次 move_machine 自动零位移跳过
        move_part = [
            *pre_part,
            EXEC("move_machine", {**move_params, "position": T(wp1_var)}, save_as="ov_st"),
            EXEC("wait_motion", {"timeout_ms": 60000, "settle_ms": SETTLE_MS, "poll_ms": 50, "tolerance": 0.01}),
            EXEC("move_machine", {**move_params, "position": T(tm_var)}, save_as="mv_st"),
        ]
    sample_vars = ["gx1", "gx2", "gx3", "gx4"]
    samples_block: list[dict[str, Any]] = []
    for i, sv in enumerate(sample_vars):
        if i > 0:
            samples_block.append({"type": "sleep", "duration_ms": 60})
        samples_block.append(EXEC(f"读取{axis}轴坐标", dict(GR_SAMPLE_PARAMS), save_as=sv, comm=grating_comm))
    lit4 = "[" + ",".join(T(v) for v in sample_vars) + "]"
    mi = AXIS_INDEX[axis]
    body = [
        *move_part,
        EXEC("wait_motion", {"timeout_ms": 60000, "settle_ms": SETTLE_MS, "poll_ms": 50, "tolerance": 0.01}),
        {"type": "sleep", "duration_ms": STABLE_SLEEP_MS},
        *samples_block,
        CALC("sp_cur", f"round(max({lit4})-min({lit4}), 4)"),
        CALC("gm_cur", _trimmed4_expr(sample_vars)),
        CALC("gp_cur", "round(abs(" + T("gm_cur") + " - " + T(g0_var) + "), 4)"),
        CALC("dev_cur", "round(abs(" + T("gp_cur") + " - " + T("pos") + "), 4)"),
        CALC("ev_cur", "round(" + T("pos") + " - " + T("gp_cur") + ", 4)"),
        SET(data_var, T("gp_cur"), append=True),
        SET(err_var, T("ev_cur"), append=True),
        SET(mpos_var, T(f"mv_st.mpos.{mi}"), append=True),
        SET(sp_var, T("sp_cur"), append=True),
        {
            "type": "print",
            "label": f"{axis}轴逐点走位记录",
            "value": (
                f"{round_label} 序号(从0起)=${{p_idx}}：表格行程=${{pos}} mm，目标MPos=${{{tm_var}}} mm，"
                f"到位MPos={T(f'mv_st.mpos.{mi}')} mm，光栅相对行程={T('gp_cur')} mm，误差=${{ev_cur}} mm"
            ),
        },
        {"type": "assert", "actual": T("sp_cur"), "operator": "between", "expected": [0, 0.05],
         "message": f"{round_label}单点 4 次光栅采样极差超过 0.05mm（现场振动/干扰噪声过大），已中止（该点已计入 Excel）"},
        {"type": "assert", "actual": T("dev_cur"), "operator": "between", "expected": [0, 5.0],
         "message": f"{round_label}光栅相对行程与表格行程偏差超过 5mm（见紧邻上方逐点走位记录），已中止（该点已计入 Excel）"},
    ]
    assert len(body) <= 50, f"{axis} 循环体动作数 {len(body)} 超 50"
    return body


def _backlash_calc_actions(err_var: str, refs: list[int], prefix: str) -> list[dict[str, Any]]:
    """紧凑回差/最大误差计算（vsub 数组运算，避免超长标量展开超 500 字符）。"""
    ref_lit = "[" + ",".join(T(f"{err_var}.{r}") for r in refs) + "]"
    return [
        CALC(f"{prefix}_bl", f"round(abs(vsub({T(err_var)},{ref_lit})),4)"),
        CALC(f"{prefix}_me", f"round(max(abs({T(err_var)})),4)"),
        CALC(f"{prefix}_mb", f"round(max({T(f'{prefix}_bl')}),4)"),
    ]


def _test_step(step_id: str, name: str, actions: list[dict[str, Any]], charts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    assert len(actions) <= 50, f"{step_id} 顶层动作数 {len(actions)} 超 50"
    return {
        "type": "test", "id": step_id, "name": name, "protocol": "carvera",
        "timeout_ms": 1800000, "retries": 0, "retry_ask": False, "on_fail": "stop",
        "charts": charts or [], "actions": actions,
    }


def _col_letter(col_1based: int) -> str:
    out = ""
    n = col_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def _excel_cleanup(
    axis: str, sheet: str, title: str, positions: list[Any],
    data_var: str, err_var: str, mpos_var: str, sp_var: str, g0_var: str,
    save_as: str, color: str,
    extra_row: list[Any] | None = None, summary_row: list[Any] | None = None,
    extra_series_row: int | None = None,
) -> list[dict[str, Any]]:
    n = len(positions)
    end_col = _col_letter(n + 1)
    rows = [
        [title],
        ["目标行程(mm)"] + list(positions),
        ["光栅相对行程gp(mm)", T(data_var)],
        ["误差err=pos-gp(mm)", T(err_var)],
        ["到位MPos(mm)", T(mpos_var)],
        ["4次采样极差(mm)", T(sp_var)],
        extra_row or ["本轮光栅清零基准g0(mm)", T(g0_var)],
        summary_row or ["说明", "失败/中止时已测点全部保留；空白列表示尚未测到"],
    ]
    series = [{"title": f"{axis}误差(mm)", "range": f"B4:{end_col}4", "color": color}]
    if extra_series_row is not None:
        series.append({"title": f"{axis}第1轮误差", "range": f"B{extra_series_row}:{end_col}{extra_series_row}", "color": "#ef4444"})
    params = {
        "path": "光栅尺数据/${sn}.xlsx",
        "sheet": sheet,
        "start_row": 1,
        "start_col": 1,
        "clear_range": f"A1:{end_col}40",
        "rows": rows,
        "merges": [f"A1:{end_col}1"],
        "title_row": 1,
        "bold_rows": [1],
        "widths": {"A": 24},
        "number_format": "0.0000",
        "line_charts": [
            {
                "title": f"${{sn}} · {title}误差曲线",
                "y_title": "误差(mm)",
                "x_title": "目标行程(mm)",
                "categories": f"B2:{end_col}2",
                "anchor": "B11",
                "width": 30,
                "height": 14,
                "series": series,
            },
        ],
    }
    return [
        EXEC("write_excel", params, save_as=save_as),
        {
            "type": "print",
            "label": f"{axis}轴Excel表格已生成",
            "value": f"{title}（成功/失败/中止均已落盘已测数据，工作表：{sheet}）。Excel：${{{save_as}.path}}",
        },
    ]


def build_pre1_step(axis: str, alarm_guard: bool) -> dict[str, Any]:
    ax = axis.lower()
    positions = pre_measured_positions(axis)
    pos_list = f"pl_{ax}"
    data1, err1 = f"b{ax}d1", f"b{ax}e1"
    mpos1, sp1 = "b1_mpos", "b1_sp"
    actions: list[dict[str, Any]] = [SET(pos_list, positions), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "b1", "补偿前第1轮", pos_list, "sad350")
    array_init = [SET(v, []) for v in (data1, err1, mpos1, sp1)]
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "b1_start_pos", "b1_g0", data1, err1, positions, "sad350", alarm_guard, "补偿前第1轮", mpos1, sp1),
    }
    counter_init = [SET("alarm_total", 0), SET("hard_rec_total", 0)] if alarm_guard else []
    preload = _preload_moves(axis, "b1_start_pos")
    step = _test_step(
        f"lead_comp_{ax}_pre1", f"{axis} 轴丝杆补偿-校准前第1轮测试",
        actions + prep + array_init + counter_init + preload + [loop],
    )
    step["cleanup_actions"] = _excel_cleanup(
        axis, f"{axis}校准前第1轮", f"{axis}轴补偿前第1轮实测数据", positions,
        data1, err1, mpos1, sp1, "b1_g0", f"xlsx_b1_{ax}", "#ef4444",
    )
    return step


def build_pre2_step(axis: str, alarm_guard: bool, tolerance: float = 0.02) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = base.AXIS_TABLE[axis]["ppm_key"]
    positions = pre_measured_positions(axis)
    pos_list = f"pl_{ax}"
    # 正、反向全部正式测点（X 29 / Y 19 / Z 11）都作为脉冲过原点 LSQ 的计算点；预压 20/10 与过冲 282/182/102 不在 positions 里故不参与
    fit_idx = list(range(len(positions)))
    m_fit = len(fit_idx)
    sl_v, ppm_new_v = f"{ax}_sl", f"{ax}_ppm_new"
    data2, err2 = f"b{ax}d2", f"b{ax}e2"
    mpos2, sp2 = "b2_mpos", "b2_sp"
    init = [SET(pos_list, positions), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "b2", "补偿前第2轮", pos_list, "sad350")
    array_init = [SET(v, []) for v in (data2, err2, mpos2, sp2)]
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "b2_start_pos", "b2_g0", data2, err2, positions, "sad350", alarm_guard, "补偿前第2轮", mpos2, sp2),
    }
    # 两轮行程均值 y_k = (d1_k + d2_k)/2，过原点 s0 = Σ(x_k*y_k)/Σ(x_k²) = Σ x_k*(d1_k+d2_k) / (2*Σ x_k²)。
    # 分子按 ≤380 字符拆段求和，避免超过单条 calc 的 500 字符上限。
    terms = [f"{int(float(positions[i]))}*({T(f'b{ax}d1.{i}')}+{T(f'b{ax}d2.{i}')})" for i in range(m_fit)]
    chunks: list[list[str]] = []
    cur: list[str] = []
    for t_expr in terms:
        cand = "+".join([*cur, t_expr])
        if cur and len(cand) > 380:
            chunks.append(cur)
            cur = [t_expr]
        else:
            cur.append(t_expr)
    if cur:
        chunks.append(cur)
    chunk_vars = [f"sxy_c{i}" for i in range(len(chunks))]
    chunk_calcs = [CALC(chunk_vars[i], "+".join(chunks[i])) for i in range(len(chunks))]
    sxx_num = 2 * sum(int(float(v)) ** 2 for v in positions)
    sl_expr = f"round(({ '+'.join(T(v) for v in chunk_vars) })/{sxx_num},8)"
    assert len(sl_expr) <= 500 and all(len(c["expression"]) <= 500 for c in chunk_calcs)

    tail = [
        *_ppm_read_actions("b", ppm_key, DEFAULT_PPM),
        *chunk_calcs,
        CALC(sl_v, sl_expr),
        {"type": "assert", "actual": T(sl_v), "operator": "between", "expected": [0.95, 1.05],
         "message": "补偿前两轮正向拟合段过原点斜率超出 [0.95, 1.05]（疑似光栅打滑或读错通道），拒绝写入脉冲"},
        CALC(ppm_new_v, f"round({T('b_ppm')}/{T(sl_v)},3)"),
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
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
        {
            "type": "print",
            "label": "补偿前两轮完成与脉冲写入",
            "value": (
                f"{axis} 轴补偿前两轮（第1/2轮各自独立手调起点并清零实测基准：第1轮起点={T('b1_start_pos')} g0={T('b1_g0')}，"
                f"第2轮起点={T('b2_start_pos')} g0={T('b2_g0')}）；正反向共 {m_fit} 个正式测点两轮均值过原点 LSQ 斜率 s0={T(sl_v)}，"
                f"{ppm_key} 由 {T('b_ppm')} 改为 {T(ppm_new_v)}（已写入并 reset 回零；过冲 2mm 未参与计算）。"
            ),
        },
    ]
    charts = [
        {
            "title": "${sn} · " + f"{axis}补偿前两轮误差对比", "y_unit": "mm", "auto_open": False,
            "x_labels": pre_labels(axis),
            "ref_lines": [
                {"value": tolerance, "label": f"+{tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-{tolerance:g}", "color": "#eab308"},
            ],
            "series": [
                {"name": "补偿前第1轮误差", "values": T(f"b{ax}e1"), "color": "#ef4444"},
                {"name": "补偿前第2轮误差", "values": T(f"b{ax}e2"), "color": "#d946ef"},
            ],
        },
    ]
    step = _test_step(f"lead_comp_{ax}_pre2", f"{axis} 轴丝杆补偿-校准前第2轮测试与脉冲写入",
                      init + prep + array_init + _preload_moves(axis, "b2_start_pos") + [loop] + tail, charts=charts)
    step["cleanup_actions"] = _excel_cleanup(
        axis, f"{axis}校准前第2轮", f"{axis}轴补偿前第2轮实测与脉冲记录", positions,
        data2, err2, mpos2, sp2, "b2_g0", f"xlsx_b2_{ax}", "#d946ef",
        extra_row=["补偿前第1轮误差(mm)", T(f"b{ax}e1")],
        summary_row=["第2轮光栅清零基准g0(mm)", T("b2_g0")],
        extra_series_row=7,
    )
    return step


def _excel_scalar_cells(var: str, n: int) -> list[str]:
    return [f"${{{var}.{i}}}" for i in range(n)]


def build_verify_step(axis: str, tolerance: float = 0.02, alarm_guard: bool = False) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = base.AXIS_TABLE[axis]["ppm_key"]
    v_pos, v_labels = verify_table(axis)
    pos_list = f"vpl_{ax}"
    refs = base._backlash_refs(v_pos)
    data_v, err_v = f"vd_{ax}", f"ve_{ax}"
    vpfx = f"v{ax}"

    mpos_v, sp_v = "v_mpos", "v_sp"
    init = [SET(pos_list, v_pos), SET(f"{ax}_direction", -1)]
    prep = _round_prep_actions(axis, "v", "校准后校验", pos_list, "sad350")
    array_init = [SET(v, []) for v in (data_v, err_v, mpos_v, sp_v)]
    loop = {
        "type": "foreach", "items": T(pos_list), "variable": "pos", "index_var": "p_idx",
        "actions": _measure_body(axis, "v_start_pos", "v_g0", data_v, err_v, v_pos, "sad350", alarm_guard, "校准后校验", mpos_v, sp_v),
    }
    n = len(v_labels)

    tail = [
        *_backlash_calc_actions(err_v, refs, vpfx),
        *_ppm_read_actions("a", ppm_key, T(f"{ax}_ppm_new")),
        {
            "type": "print",
            "label": "校准后单次 ISO 校验结果",
            "value": (
                f"{axis} 轴校准后单次校验（ISO 全行程等间距步距 {ISO_VERIFY_STEP[axis]}mm、正反向共 {n} 点，测量前已清零实测基准）："
                f"本轮起点 MPos={T('v_start_pos')} mm、基准 g0={T('v_g0')} mm，{ppm_key} 当前={T('a_ppm')} steps/mm；"
                f"最大误差={T(f'{vpfx}_me')} mm（判据 ≤{tolerance:g}），最大回差={T(f'{vpfx}_mb')} mm。"
                f"Excel 收尾自动写入：光栅尺数据/{T('sn')}.xlsx"
            ),
        },
        {"type": "assert", "actual": T(f"{vpfx}_me"), "operator": "lte", "expected": tolerance,
         "message": f"{axis} 轴校准后 ISO 校验最大误差应 ≤ {tolerance:g} mm（单趟校验结果已写入 Excel、曲线与报告）"},
    ]
    charts = [
        {
            "title": "${sn} · " + f"{axis}校准后 ISO 校验误差（正向趋近+反向趋近）", "y_unit": "mm", "auto_open": True,
            "x_labels": v_labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+公差 {tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-公差 {tolerance:g}", "color": "#eab308"},
            ],
            "series": [{"name": "校准后校验误差", "values": T(err_v), "color": "#22c55e"}],
        },
        {
            "title": "${sn} · " + f"{axis}校验每点回差", "y_unit": "mm", "auto_open": False,
            "x_labels": v_labels,
            "series": [{"name": "每点回差 bl", "values": T(f"{vpfx}_bl"), "color": "#3b82f6"}],
        },
        {
            "title": "${sn} · " + f"{axis}校验光栅实测行程", "y_unit": "mm", "auto_open": False,
            "x_labels": v_labels,
            "series": [{"name": "光栅相对行程 gp", "values": T(data_v), "color": "#3b82f6"}],
        },
    ]
    step = _test_step(f"lead_comp_{ax}_verify", f"{axis} 轴丝杆补偿-校准后 ISO 单次校验",
                      init + prep + array_init + [loop] + tail, charts=charts)
    step["cleanup_actions"] = _excel_cleanup(
        axis, f"{axis}校准后ISO校验", f"{axis}轴校准后ISO校验实测数据", v_pos,
        data_v, err_v, mpos_v, sp_v, "v_g0", f"xlsx_v_{ax}", "#22c55e",
        extra_row=["每点回差bl(mm)", T(f"{vpfx}_bl")],
        summary_row=["最大误差(mm)", T(f"{vpfx}_me"), "公差(mm)", tolerance, "最大回差(mm)", T(f"{vpfx}_mb")],
    )
    return step


def build_atc_off_step(axis: str) -> dict[str, Any]:
    ax = axis.lower()
    actions = [
        EXEC("config_set", {"key": "atc.operating_mode", "value": 0, "timeout_ms": 15000}, save_as=f"{ax}_atc_off_set"),
        EXEC("reset", {"timeout_ms": 15000}),
        {"type": "sleep", "duration_ms": 4500},
        EXEC("wait_for", {"source": "status", "path": "state", "operator": "equals", "expected": "Idle",
                          "timeout_ms": 120000, "poll_ms": 200}, save_as=f"{ax}_atc_off_idle"),
        EXEC("home", {"timeout_ms": 120000}),
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
        {
            "type": "print",
            "label": "ATC运行模式已关闭并重启回零",
            "value": f"已执行 config-set sd atc.operating_mode 0 并重启回零（下发结果 {T(f'{ax}_atc_off_set')}），开始 {axis} 轴丝杆补偿",
        },
    ]
    return _test_step(f"lead_comp_{ax}_atc_off", f"{axis} 轴补偿前关闭 ATC 模式并重启", actions)


def build_atc_restore_step(axis: str) -> dict[str, Any]:
    ax = axis.lower()
    raw_var, val_var = f"{ax}_atc_mode_raw", f"{ax}_atc_mode_val"
    actions = [
        EXEC("config_set", {"key": "atc.operating_mode", "value": 1, "timeout_ms": 15000}, save_as=f"{ax}_atc_on_set"),
        EXEC("raw", {"command": "config-get sd atc.operating_mode", "timeout_ms": 10000}, save_as=raw_var),
        {
            "type": "extract",
            "source": T(raw_var),
            "pattern": r"atc\.operating_mode\s+is set to\s+(-?\d+)",
            "variable": val_var,
            "value_type": "number",
        },
        {"type": "assert", "actual": T(raw_var), "operator": "contains", "expected": "sd: atc.operating_mode is set to 1",
         "message": f"config-get 回显应包含 sd: atc.operating_mode is set to 1（实际回显 {raw_var}）"},
        {"type": "assert", "actual": T(val_var), "operator": "equals", "expected": 1,
         "message": "ATC 运行模式恢复后回读值必须为 1"},
        {
            "type": "confirm",
            "message": (
                f"{axis} 轴丝杆补偿与校准后校验已完成，ATC 运行模式已恢复为 1（sd: atc.operating_mode is set to 1）。\n"
                "请确认现场无干涉后点击【确认】，并将机器拉走离开工位。"
            ),
        },
        {
            "type": "print",
            "label": "ATC运行模式恢复与拉走确认",
            "value": f"config-get sd atc.operating_mode 回显：{T(raw_var)}（已核对为 1，员工已确认拉走机器）",
        },
    ]
    return _test_step(f"lead_comp_{ax}_atc_restore", f"{axis} 轴补偿后恢复 ATC 模式并确认拉走", actions)


def build_flow(
    axis: str, alarm_guard: bool = False, product_model: str = "05-MA_A1S",
    station_code: str = "", tolerance: float = 0.02,
) -> dict[str, Any]:
    if axis not in ("X", "Y", "Z"):
        raise ValueError(axis)
    pre1 = build_pre1_step(axis, alarm_guard)
    pre2 = build_pre2_step(axis, alarm_guard, tolerance=tolerance)
    verify = build_verify_step(axis, tolerance=tolerance, alarm_guard=alarm_guard)
    if axis == "Y":
        verify["cleanup_actions"].append(EXEC("config_set", {"key": "atc.operating_mode", "value": 1, "timeout_ms": 10000}))
        steps = [build_atc_off_step(axis), pre1, pre2, verify, build_atc_restore_step(axis)]
    else:
        steps = [pre1, pre2, verify]
    flow = {
        "schema_version": 2, "name": script_name_for(axis, alarm_guard),
        "product_model": product_model, "station_code": station_code,
        "variables": {}, "subflows": {}, "max_retests": 10, "steps": steps,
    }
    _self_check(flow, axis)
    return flow


def _walk_actions(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk_actions(a.get("actions") or [])


def _self_check(flow: dict[str, Any], axis: str) -> None:
    from testsystem.utils import calc_expression_error, render_template

    ax = axis.lower()
    by_id = {s["id"]: s for s in flow["steps"]}
    pre1 = by_id[f"lead_comp_{ax}_pre1"]
    pre2 = by_id[f"lead_comp_{ax}_pre2"]
    verify = by_id[f"lead_comp_{ax}_verify"]
    all_steps = flow["steps"]
    if axis == "Y":
        assert [s["id"] for s in all_steps] == [
            "lead_comp_y_atc_off", "lead_comp_y_pre1", "lead_comp_y_pre2", "lead_comp_y_verify", "lead_comp_y_atc_restore",
        ]
    plen = len(pre_measured_positions(axis))
    vlen = len(verify_table(axis)[0])
    m_fit = len(base._fit_indices(pre_measured_positions(axis)))
    mpos_sample = [-60.0, -60.0, -60.0]
    sample_ctx: dict[str, Any] = {
        f"{ax}_direction": -1, f"pl_{ax}": pre_measured_positions(axis), f"vpl_{ax}": verify_table(axis)[0],
        "pos": 40.0, "p_idx": 1, "w_over": 0.0, "tm_wp1": -40.0, "tm_cur": -40.0, "d_rel": -40.0, "pre_pos_20": -40.0, "pre_pos_10": -30.0,
        f"{ax}_yf": [float(20 * (k + 1)) for k in range(m_fit)],
        **{f"sxy_c{i}": 1.0 for i in range(20)},
        f"{ax}_sl": 1.0, f"{ax}_ppm_new": 640.0, "b_ppm": 640.0, "a_ppm": 640.0,
        f"b{ax}d1": pre_measured_positions(axis), f"b{ax}d2": pre_measured_positions(axis),
        "b1_g0": 0.0, "b2_g0": 0.0, "v_g0": 0.0, "b1_start_pos": -20.0, "b2_start_pos": -21.0, "v_start_pos": -20.0,
        "gm_cur": 40.0, "gp_cur": 40.0, "sp_cur": 0.001, "ev_cur": 0.0, "dev_cur": 0.0,
        "mv_st": {"mpos": mpos_sample}, "mv0_st": {"mpos": mpos_sample},
        "chk_st": {"state": "Idle"}, "u_st": {"state": "Idle"},
        "alarm_total": 0, "hard_rec_total": 0, "was_alarm": 0, "hard_flag": 0,
        "gx1": 40.0, "gx2": 40.001, "gx3": 39.999, "gx4": 40.0,
        f"v{ax}_bl": [0.001] * vlen, f"v{ax}_me": 0.01, f"v{ax}_mb": 0.002,
        **{f"{p}_{s}": 0.0 for p in ("b1", "b2", "v") for s in ("gb1", "gb2", "gb3", "gb4")},
        **{f"{p}_{s}": -50.0 for p in ("b1", "b2", "v") for s in ("tm_min", "tm_max")},
    }
    for p in ("b1", "b2", "v"):
        sample_ctx[f"{p}_g0"] = 0.0
    for p in ("b1", "b2"):
        sample_ctx[f"{p}_start_pos"] = -20.0
    sample_ctx[f"pl_{ax}"] = pre_measured_positions(axis)
    sample_ctx["b1_tm_min"], sample_ctx["b1_tm_max"] = -280.0, -20.0
    sample_ctx["b2_tm_min"], sample_ctx["b2_tm_max"] = -280.0, -20.0
    sample_ctx["v_tm_min"], sample_ctx["v_tm_max"] = -280.0, -20.0

    for st in all_steps:
        assert len(st["actions"]) <= 50
        for a in st["actions"]:
            if a["type"] == "foreach":
                assert len(a["actions"]) <= 50
                assert all(x["type"] != "foreach" for x in a["actions"])
        for a in _walk_actions(st["actions"]):
            if a["type"] == "calc":
                assert len(a["expression"]) <= 500, (a["variable"], len(a["expression"]))
                assert calc_expression_error(a["expression"]) is None, a["expression"]
                rendered = render_template(a["expression"], sample_ctx)
                assert len(rendered) <= 500, (a["variable"], "运行时超500", len(rendered))
                assert calc_expression_error(rendered) is None, (a["variable"], rendered)
            if a["type"] == "assert":
                assert "${" not in str(a.get("message") or "")

    def norm(actions: list[dict[str, Any]]) -> str:
        s = json.dumps(actions, ensure_ascii=False)
        return s.replace("b1_", "BX_").replace("b2_", "BX_").replace("补偿前第1轮", "ROUND").replace("补偿前第2轮", "ROUND")

    assert len(pre1["actions"][2:25]) == 23 and len(pre2["actions"][2:25]) == 23
    assert norm(pre1["actions"][2:25]) == norm(pre2["actions"][2:25])
    assert plen in (29, 19, 11) and vlen in (15, 13, 11)


def script_name_for(axis: str, alarm_guard: bool) -> str:
    suffix = "（操作员起点-报警自恢复）" if alarm_guard else "（操作员起点）"
    return f"Makera A1S {axis}轴丝杆误差补偿{suffix}"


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
    parser = argparse.ArgumentParser(description="生成新版 X/Y/Z 丝杆补偿 6 份 JSON（图片点位表、2mm 过冲不计数、ISO 校验点、2s 稳定）")
    parser.add_argument("--out-dir", default=str(ROOT / "data"))
    parser.add_argument("--tolerance", type=float, default=0.02)
    args = parser.parse_args()
    print(json.dumps(export_all(Path(args.out_dir).resolve(), args.tolerance), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
