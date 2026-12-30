# -*- coding: utf-8 -*-
"""生成 X 轴丝杆导程补偿「操作员起点版」可导入 JSON（只写 JSON 文件，不改数据库）。

结构（v2 裸 definition，共 2 个顺序执行的测试项，共享同一运行 context）：
1. lead_comp_x_pre（补偿前测量与脉冲写入）：
   - set pos_list_x / x_direction；
   - 与补偿后共用的 _operator_setup_actions("b") 员工调试序列（alpha_steps_per_mm 用 raw 指令容错读取，首次上电读不到按默认 640 计）；
   - 补偿前测 2 轮：第 1 轮按 b_start_pos + x_direction*pos、gp=abs(graw-b_g0)；最大正向点测完后插入一次「多走 2mm → 退回 2mm」消回差再测反向最大点（不增测点数）；
     第 1 轮回到表格 0 点并记录后自动清零光栅（0x42 强制回读为 0）并实测 4 次去极值均值 b_g0_r2，第 2 轮用 b_g0_r2 作基准 → LSQ 算新脉冲；
   - 斜率/截距防呆通过后 config_set 写 alpha_steps_per_mm →【confirm 弹窗提示员工拆下工装（未拆会夹 Z 轴干涉回零）】
     → 员工确认拆好后 reset 重启 MCU → 等 Idle → home 回零 → wait_motion（此时工装已拆，回零安全）。
   - on_fail="stop"：补偿前或写参失败直接停止，不进入补偿后测量。
2. lead_comp_x_after（补偿后员工复调与复检）：
   - 与补偿前完全同构的 _operator_setup_actions("a")：重新弹窗提示重新安装工装并确认/0x41 状态字 → 读当前生效新脉冲并弹窗确认
     → manual_jog（带光栅清零按钮，清零由员工决定）→ 另存补偿后起点 a_start_pos 与光栅基准 a_g0（不覆盖补偿前值）
     → 状态字复核 → 新起点软限位预检 → 起点打印；
   - 补偿后同样：第 1 轮 gp=abs(graw-a_g0)，第 1 轮回 0 记录后清零光栅并实测 a_g0_r2，第 2 轮按 a_g0_r2 计算 → 4 轮统计/回差/鼓包/纹波 → Excel → 4 组曲线 → 最终判据。

算法与降噪优化（2026-12-29 按真实运行数据离线比选后落地）：
- 脉冲计算改用「强制过原点最小二乘」：steps_per_mm 只有一个比例自由度，拟合模型 y = s0*x 不引入自由截距；
  s0 = Σ(x_k*y_k)/Σ(x_k²)，x_k 取正向拟合段运行时 pos_list 值，y_k 取两轮实测光栅行程均值，ppm_new = round(ppm_old/s0, 3)。
  避免自由截距把整体偏短丢进截距、斜率反号误减脉冲的问题（实测旧法 639.798 方向反了，新法在同组数据上为 639.909）。
- 到位稳定加长：move_machine 后 wait_motion（settle_ms=500）+ sleep 2000ms 才开始读光栅。
- 测量点降噪：4 次独立光栅采样（每次内部稳定 3 次），去掉最高/最低各 1 个取中间 2 个均值（去极值削顶均值）；
  同时计算 4 次采样极差 span 并断言 ≤0.05mm，抑制现场振动/干扰离群值进入拟合，逐点打印 span 供观察噪声水平。
- 零点基准 g0 与清零后第 2 轮基准 g0_r2 均采用 4 次去极值均值实测值；起点软限位预检包含最大行程+2mm 过冲目标。
- 新增 x_pred_max 诊断：按乘法模型预估补偿后拟合段理论最大残差（若 >0.02 说明剩余为局部非线性/装夹特性，单脉冲参数无法消除）。

协议与防呆口径：
- 光栅协议《英文485调试助手0x41_20240314》仅定义 0x41/0x43/0x45（读状态与坐标）与 0x42（主界面清零），
  无串口写单位/直径/小数位命令；脚本在员工调试前后各做一次 0x41 状态字校验（mm、直径关、小数位 2~7）；0x42 清零在员工调试初始基准前仅由员工点按钮触发，自动清零固定发生在补偿前/补偿后各自第 1 轮回 0 记录完成之后。
- 补偿前测量全程不自动回零；唯一一次补偿前 home 在写参 reset 之后、补偿后员工调试之前，用于恢复控制器回零许可。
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


def _load_base():
    path = Path(__file__).resolve().with_name("build_a1s_leadscrew_comp_flow.py")
    spec = importlib.util.spec_from_file_location("build_a1s_leadscrew_comp_flow", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


base = _load_base()

SCRIPT_NAME = "Makera A1S X轴丝杆误差补偿（操作员起点）"
DEFAULT_JSON_OUT = ROOT / "data" / f"{SCRIPT_NAME}.json"
T = base._t
SET = base._set
EXEC = base._exec
CALC = base._calc
GR_READ_PARAMS = base.GR_READ_PARAMS
GR_SAMPLE_PARAMS = {"数值格式": "decimal", "稳定次数": 3, "超时毫秒": 2000, "重试次数": 3}
DEFAULT_X_PPM = 640
OVERSHOOT_MM = 2
PPM_READ_PATTERN = r"is set to\s+([0-9]+(?:\.[0-9]+)?)"


def _trimmed4_expr(names: list[str]) -> str:
    a, b, c, d = (T(n) for n in names)
    lit = f"[{a},{b},{c},{d}]"
    return f"round((({a}+{b}+{c}+{d})-max({lit})-min({lit}))/2, 4)"


def _ppm_read_actions(stage: str) -> list[dict[str, Any]]:
    """容错读取 alpha_steps_per_mm：首次上电未补偿时配置不存在，用 raw 拿原文并回退默认 640，避免 config_get 报错中断。"""
    fallback = DEFAULT_X_PPM if stage == "b" else T("x_ppm_new")
    return [
        EXEC("raw", {"command": "config-get sd alpha_steps_per_mm", "timeout_ms": 10000}, save_as=f"{stage}_ppm_raw"),
        {
            "type": "extract",
            "source": T(f"{stage}_ppm_raw"),
            "pattern": PPM_READ_PATTERN,
            "variable": f"{stage}_ppm",
            "value_type": "number",
            "default": fallback,
        },
    ]


def _operator_setup_actions(stage: str, grating_comm: str) -> list[dict[str, Any]]:
    """补偿前（stage='b'）/补偿后（stage='a'）共用的同构员工手动调试与起点记录序列（25 个动作）。"""
    label_word = "补偿前" if stage == "b" else "补偿后复检"
    confirm1_msg = (
        "补偿前第 1 步：请安装 X 轴工装与光栅尺（确认安装完成后点确认）"
        if stage == "b" else
        "补偿后第 1 步：工装已在前一步拆下，请重新安装 X 轴工装与光栅尺（装好后点确认）"
    )
    st_pos = f"{stage}_start_pos"
    pos_list = "pos_list_x"
    direction = "x_direction"
    t1 = f"{T(st_pos)}+{T(direction)}*min({T(pos_list)})"
    t2 = f"{T(st_pos)}+{T(direction)}*(max({T(pos_list)})+{OVERSHOOT_MM})"
    lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS["X"]

    return [
        {
            "type": "confirm",
            "message": confirm1_msg,
            "detail": (
                f"【{label_word}】① 确认光栅尺牢固安装在 X 轴工装上并对准 X 轴方向，线缆接光栅读数器 X 通道；"
                "② 光栅读数器在按键上设为 mm、关闭直径模式、小数位 ≥2（建议 3 位，协议无串口写设置命令）；"
                f"③ 表格行程序列由流程开头 pos_list_x 给定；目标 MPos = 本阶段起点MPos + x_direction × 表格行程（默认 x_direction=-1 向负方向走）；"
                f"④ 最大行程点测完后会多走 {OVERSHOOT_MM}mm 再退回 {OVERSHOOT_MM}mm 消回差，调起点时务必预留这 {OVERSHOOT_MM}mm 过冲余量；"
                "第 1 轮回到 0 点记录完成后脚本会自动清零一次光栅尺并实测第 2 轮新零点基准，再跑第 2 轮。"
            ),
        },
        EXEC("读取全部坐标（0x41 大端）", {"稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}, save_as=f"{stage}_gr_pre", comm=grating_comm),
        {"type": "assert", "actual": T(f"{stage}_gr_pre.单位"), "operator": "equals", "expected": 0,
         "message": f"{label_word}开跑前光栅 0x41 状态字校验未通过：单位 bit0 != 0（非 mm），请先在光栅尺按键设为 mm 后重启测试"},
        {"type": "assert", "actual": T(f"{stage}_gr_pre.直径"), "operator": "equals", "expected": 0,
         "message": f"{label_word}开跑前光栅 0x41 状态字校验未通过：直径模式 bit1 != 0（读数翻倍），请先在光栅尺按键关闭直径模式后重启测试"},
        {"type": "assert", "actual": T(f"{stage}_gr_pre.X轴小数位"), "operator": "between", "expected": [2, 7],
         "message": f"{label_word}开跑前光栅 0x41 状态字校验未通过：X 小数位不在 2~7，请先在光栅尺按键设为 ≥2 位小数后重启测试"},
        *_ppm_read_actions(stage),
        {
            "type": "confirm",
            "message": "光栅读数 ${" + f"{stage}_gr_pre.X轴坐标" + "} mm，alpha_steps_per_mm=${" + f"{stage}_ppm" + "}，请核对后确认进入手动调试",
            "detail": (
                f"【{label_word}】已按协议 0x41 校验状态字通过：单位 mm、直径关闭、X 小数位 ${{{stage}_gr_pre.X轴小数位}}，"
                f"当前光栅读数 ${{{stage}_gr_pre.X轴坐标}} mm；当前机器 alpha_steps_per_mm = ${{{stage}_ppm}} steps/mm"
                f"（首次上电未写入补偿参数读不到时，补偿前自动按出厂默认值 {DEFAULT_X_PPM} steps/mm 计算）。"
                "请目视核对光栅显示屏读数与接线。确认后进入手动调试页面：可点动 X/Y/Z 调到本阶段测量起点，"
                "并按需点击【光栅尺清零】（协议 0x42，带线回读校验，清零与否由你决定）。"
            ),
        },
        {
            "type": "manual_jog",
            "message": f"{label_word}：请手动调试到 X 轴本阶段测量起点，并按需点击【光栅尺清零】，完成后点【完成调整，继续测试】",
            "detail": (
                "弹窗内实时显示机器 MPos/WPos 与光栅 X 通道读数。请把 X 轴调到预留行程充足的起点位置，"
                "需要清零时自己点【光栅尺清零】，不清零也可以。点【完成调整，继续测试】关窗后，脚本立即把当前机器 MPos 记为本阶段起点、"
                "当前光栅读数记为本阶段零点基准 g0（本步不自动回零、不自动清零；第 1 轮回 0 点记录后脚本会自动清零一次光栅再跑第 2 轮）。"
            ),
            "axes": ["X", "Y", "Z"],
            "step": 1,
            "feed": 600,
            "grating_comm": grating_comm,
        },
        EXEC("status", {"timeout_ms": 8000}, save_as=f"{stage}_start_st"),
        SET(f"{stage}_start_pos", T(f"{stage}_start_st.mpos.0")),
        EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=f"{stage}_gb1", comm=grating_comm),
        EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=f"{stage}_gb2", comm=grating_comm),
        EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=f"{stage}_gb3", comm=grating_comm),
        EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=f"{stage}_gb4", comm=grating_comm),
        CALC(f"{stage}_g0", _trimmed4_expr([f"{stage}_gb1", f"{stage}_gb2", f"{stage}_gb3", f"{stage}_gb4"])),
        EXEC("读取状态解码", {"稳定次数": 3, "重试次数": 3}, save_as=f"{stage}_gr_st", comm=grating_comm),
        {"type": "assert", "actual": T(f"{stage}_gr_st.单位"), "operator": "equals", "expected": 0,
         "message": f"{label_word}手动调试后光栅单位不是 mm（bit0!=0），疑似调试期间改动了光栅设置，已拒绝测量"},
        {"type": "assert", "actual": T(f"{stage}_gr_st.直径"), "operator": "equals", "expected": 0,
         "message": f"{label_word}手动调试后光栅直径模式未关闭（bit1!=0，读数翻倍），已拒绝测量"},
        {"type": "assert", "actual": T(f"{stage}_gr_st.X轴小数位"), "operator": "between", "expected": [2, 7],
         "message": f"{label_word}手动调试后光栅 X 轴小数位不在 2~7，疑似调试期间改动了光栅小数位设置，已拒绝测量"},
        CALC(f"{stage}_tm_min", f"min({t1},{t2})"),
        CALC(f"{stage}_tm_max", f"max({t1},{t2})"),
        {"type": "assert", "actual": T(f"{stage}_tm_min"), "operator": "between", "expected": [lo, hi],
         "message": f"{label_word}起点叠加表格行程（含最大行程+2mm过冲）后超出 X 软限位下限 {lo:g}，请把起点往机械零位方向多调一点或调整 x_direction"},
        {"type": "assert", "actual": T(f"{stage}_tm_max"), "operator": "between", "expected": [lo, hi],
         "message": f"{label_word}起点叠加表格行程后超出 X 软限位上限 {hi:g}，请调整起点或 x_direction"},
        {
            "type": "print",
            "label": f"{label_word}起点记录",
            "value": (
                f"{label_word}操作员起点 MPos X={T(f'{stage}_start_pos')} mm（Y={T(f'{stage}_start_st.mpos.1')}，Z={T(f'{stage}_start_st.mpos.2')}），"
                f"光栅零点基准读数 g0={T(f'{stage}_g0')} mm（4 次采样去极值均值，初始基准此处未自动清零，第 1 轮回 0 记录后脚本才自动清零一次），"
                f"当前 alpha_steps_per_mm={T(f'{stage}_ppm')}，方向系数={T('x_direction')}（后续目标 MPos = 起点 + 方向系数 × 表格行程）"
            ),
        },
    ]


def _measure_body_x(
    tag: str, pass_idx: int, start_var: str, g0_var: str, grating_comm: str, dwell_ms: int = 2000
) -> list[dict[str, Any]]:
    data_var = f"{tag}x_data{pass_idx}"
    err_var = f"{tag}x_err{pass_idx}"
    tm_var = f"{tag}x_tm{pass_idx}"
    gm_var = f"{tag}x_gm{pass_idx}"
    gp_var = f"{tag}x_gp{pass_idx}"
    ev_var = f"{tag}x_ev{pass_idx}"
    dev_var = f"{tag}x_dev{pass_idx}"
    sp_var = f"{tag}x_sp{pass_idx}"
    stage_name = "补偿前" if tag == "b" else "补偿后"
    sample_vars = ["gx1", "gx2", "gx3", "gx4"]
    samples_block: list[dict[str, Any]] = []
    for i, sv in enumerate(sample_vars):
        if i > 0:
            samples_block.append({"type": "sleep", "duration_ms": 60})
        samples_block.append(EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=sv, comm=grating_comm))
    lit4 = "[" + ",".join(T(v) for v in sample_vars) + "]"
    positions = list(base.AXIS_TABLE["X"]["positions"])
    rev_idx = max(range(len(positions)), key=lambda i: positions[i]) + 1
    return [
        CALC(tm_var, T(start_var) + " + " + T("x_direction") + " * " + T("pos")),
        CALC("is_rev_max", f"min(max(1 - abs({T('p_idx')} - {rev_idx}), 0), 1)"),
        CALC("tm_over", f"{T(tm_var)} + {T('is_rev_max')} * {T('x_direction')} * {OVERSHOOT_MM}"),
        EXEC("move_machine", {
            "axis": "X", "position": T("tm_over"), "feed": 800,
            "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
        }, save_as="ov_st"),
        EXEC("wait_motion", {
            "timeout_ms": 60000, "settle_ms": 300, "poll_ms": 50, "tolerance": 0.01,
        }),
        EXEC("move_machine", {
            "axis": "X", "position": T(tm_var), "feed": 800,
            "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
        }, save_as="mv_st"),
        EXEC("wait_motion", {
            "timeout_ms": 60000, "settle_ms": 500, "poll_ms": 50, "tolerance": 0.01,
        }),
        {"type": "sleep", "duration_ms": dwell_ms},
        *samples_block,
        CALC(sp_var, f"round(max({lit4})-min({lit4}), 4)"),
        {"type": "assert", "actual": T(sp_var), "operator": "between", "expected": [0, 0.05],
         "message": f"{stage_name}第{pass_idx}轮单点 4 次光栅采样极差超过 0.05mm（现场振动/干扰噪声过大），已中止防止噪声污染数据进入拟合"},
        CALC(gm_var, _trimmed4_expr(sample_vars)),
        CALC(gp_var, "round(abs(" + T(gm_var) + " - " + T(g0_var) + "), 4)"),
        CALC(dev_var, "round(abs(" + T(gp_var) + " - " + T("pos") + "), 4)"),
        CALC(ev_var, "round(" + T("pos") + " - " + T(gp_var) + ", 4)"),
        {
            "type": "print",
            "label": "X逐点走位记录",
            "value": (
                f"{stage_name}第{pass_idx}轮 序号(从0起)=${{p_idx}}：表格行程=${{pos}} mm，起点MPos={T(start_var)} mm，"
                f"目标MPos=${{{tm_var}}} mm，到位MPos={T('mv_st.mpos.0')} mm，光栅相对行程(4次去极值均值)=${{{gp_var}}} mm，"
                f"4次采样噪声峰峰值=${{{sp_var}}} mm，误差=${{{ev_var}}} mm"
            ),
        },
        {"type": "assert", "actual": T(dev_var), "operator": "between", "expected": [0, 5.0],
         "message": f"{stage_name}第{pass_idx}轮光栅相对行程与表格行程偏差超过 5mm（具体目标MPos/到位MPos/光栅读数见紧邻上方 X逐点走位记录），已中止"},
        SET(data_var, T(gp_var), append=True),
        SET(err_var, T(ev_var), append=True),
    ]


def _charts(tolerance: float, labels: list[Any]) -> list[dict[str, Any]]:
    st_ref = lambda row_i, col_i: T(f"x_stats.{row_i}.{col_i}")  # noqa: E731
    return [
        {
            "title": "${sn} · X补偿前后误差对比", "y_unit": "mm", "auto_open": True, "x_labels": labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+公差 {tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-公差 {tolerance:g}", "color": "#eab308"},
            ],
            "series": [
                {"name": "补偿前·第1次", "values": T("bx_err1"), "color": "#ef4444"},
                {"name": "补偿前·第2次", "values": T("bx_err2"), "color": "#d946ef"},
                {"name": "补偿后·第1次", "values": T("ax_err1"), "color": "#22c55e"},
                {"name": "补偿后·第2次", "values": T("ax_err2"), "color": "#3b82f6"},
            ],
        },
        {
            "title": "${sn} · X局部鼓包（去趋势残差）", "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+{tolerance:g}", "color": "#eab308"},
                {"value": -tolerance, "label": f"-{tolerance:g}", "color": "#eab308"},
            ],
            "series": [
                {"name": "补偿前·残差1", "values": st_ref(0, 6), "color": "#ef4444"},
                {"name": "补偿前·残差2", "values": st_ref(1, 6), "color": "#d946ef"},
                {"name": "补偿后·残差1", "values": st_ref(2, 6), "color": "#22c55e"},
                {"name": "补偿后·残差2", "values": st_ref(3, 6), "color": "#3b82f6"},
            ],
        },
        {
            "title": "${sn} · X周期纹波表征", "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "series": [
                {"name": "补偿前·波动1", "values": st_ref(0, 7), "color": "#ef4444"},
                {"name": "补偿前·波动2", "values": st_ref(1, 7), "color": "#d946ef"},
                {"name": "补偿后·波动1", "values": st_ref(2, 7), "color": "#22c55e"},
                {"name": "补偿后·波动2", "values": st_ref(3, 7), "color": "#3b82f6"},
            ],
        },
        {
            "title": "${sn} · X光栅实测行程值（相对各自阶段起点）", "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "series": [
                {"name": "补偿前·第1次", "values": T("bx_data1"), "color": "#ef4444"},
                {"name": "补偿前·第2次", "values": T("bx_data2"), "color": "#d946ef"},
                {"name": "补偿后·第1次", "values": T("ax_data1"), "color": "#22c55e"},
                {"name": "补偿后·第2次", "values": T("ax_data2"), "color": "#3b82f6"},
            ],
        },
    ]


def _clear_grating_actions(stage: str, grating_comm: str) -> list[dict[str, Any]]:
    """第 1 轮已回到 0 点并完成记录后调用：0x42 清零光栅（强制回读为 0 校验），再实测 4 次去极值均值作为第 2 轮新基准 g0_2。"""
    reads = [
        EXEC("读取X轴坐标", dict(GR_SAMPLE_PARAMS), save_as=f"{stage}_r2gb{i}", comm=grating_comm)
        for i in (1, 2, 3, 4)
    ]
    return [
        EXEC("清零X轴", {"回读校验": True, "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}, comm=grating_comm),
        *reads,
        CALC(f"{stage}_g0_r2", _trimmed4_expr([f"{stage}_r2gb{i}" for i in (1, 2, 3, 4)])),
    ]


def build_pre_step(grating_comm: str = "sad350") -> dict[str, Any]:
    positions = list(base.AXIS_TABLE["X"]["positions"])
    actions: list[dict[str, Any]] = [
        SET("pos_list_x", positions),
        SET("x_direction", -1),
    ]
    actions += _operator_setup_actions("b", grating_comm)
    actions += [
        {"type": "foreach", "items": T("pos_list_x"), "variable": "pos", "index_var": "p_idx",
         "actions": _measure_body_x("b", 1, "b_start_pos", "b_g0", grating_comm)},
        *_clear_grating_actions("b", grating_comm),
        {"type": "foreach", "items": T("pos_list_x"), "variable": "pos", "index_var": "p_idx",
         "actions": _measure_body_x("b", 2, "b_start_pos", "b_g0_r2", grating_comm)},
    ]
    fit_idx = base._fit_indices(positions)
    m_fit = len(fit_idx)
    px_fit = [T(f"pos_list_x.{i}") for i in fit_idx]
    y_avg_items = ", ".join(f"(({T(f'bx_data1.{i}')} + {T(f'bx_data2.{i}')}) / 2)" for i in fit_idx)
    sxy0_expr = "+".join(f"{px_fit[k]}*{T(f'x_yf.{k}')}" for k in range(m_fit))
    sxx_expr = "+".join(f"{px_fit[k]}**2" for k in range(m_fit))
    mean_off_expr = "(" + "+".join(f"({T(f'x_yf.{k}')}-{px_fit[k]})" for k in range(m_fit)) + f")/{m_fit}"
    pred_err_items = ",".join(
        f"({px_fit[k]}-{T(f'x_yf.{k}')}*({T('x_ppm_new')}/{T('b_ppm')}))" for k in range(m_fit)
    )
    actions += [
        CALC("x_yf", f"round([{y_avg_items}], 4)"),
        CALC("x_sl", f"round(({sxy0_expr})/({sxx_expr}), 8)"),
        CALC("x_mean_off", f"round({mean_off_expr}, 4)"),
        {"type": "assert", "actual": T("x_sl"), "operator": "between", "expected": [0.95, 1.05],
         "message": "补偿前过原点导程拟合斜率超出合理范围 [0.95, 1.05]（疑似光栅打滑、未按起点读数或读错通道），已拒绝写入脉冲"},
        CALC("x_ppm_new", f"round({T('b_ppm')} / {T('x_sl')}, 3)"),
        CALC("x_pred_max", f"round(max(abs([{pred_err_items}])), 4)"),
        EXEC("config_set", {"key": "alpha_steps_per_mm", "value": T("x_ppm_new"), "timeout_ms": 15000}),
        {
            "type": "confirm",
            "message": "脉冲参数已写入，重启 MCU 前请先拆下 X 轴工装与光栅尺（确认拆好后点确认）",
            "detail": (
                "补偿值已写入机器配置，但 MCU 尚未重启、新参数尚未生效。由于重启 MCU 后机器必须回零（HOME），"
                "而当前工装仍夹着 Z 轴，直接回零会干涉/夹轴甚至触发电机报警。\n"
                "现在请手动拆下光栅尺与 X 轴工装并放到安全位置，确认 X/Y/Z 三轴回零路径完全无干涉后，再点【确认继续】。"
                "点确认后脚本才会 reset 重启 MCU、等待回 Idle 并执行 home 回零；回零完成后下一项会提示你重新安装工装。"
            ),
        },
        EXEC("reset", {"timeout_ms": 15000}),
        EXEC("wait_for", {
            "source": "status", "path": "state", "operator": "equals", "expected": "Idle",
            "timeout_ms": 120000, "poll_ms": 200,
        }, save_as="x_rb_idle"),
        EXEC("home", {"timeout_ms": 120000}),
        EXEC("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
        {
            "type": "print",
            "label": "补偿前完成与脉冲写入",
            "value": (
                f"补偿前正向拟合段 {len(fit_idx)} 点两轮均值过原点最小二乘（s0=Σxy/Σx²，无自由截距）：斜率 s0={T('x_sl')}，"
                f"拟合段平均行程偏差={T('x_mean_off')} mm；第 1 轮回 0 后已清零光栅（第 2 轮实测基准 g0_2={T('b_g0_r2')} mm）；"
                f"alpha_steps_per_mm 由 {T('b_ppm')} 改为 {T('x_ppm_new')} steps/mm"
                f"（已写入，拆工装确认后已 reset 重启并回零）。拟合段补偿后理论最大残差预估={T('x_pred_max')} mm"
                "（若预估值本身>0.02mm，说明误差以局部非线性/装夹特性为主，单靠改一个脉冲当量无法压到 0.02 以下，请勿盲目重复补偿）。"
            ),
        },
    ]
    assert len(actions) <= 50, f"补偿前测试项动作数 {len(actions)} 超 50"
    return {
        "type": "test",
        "id": "lead_comp_x_pre",
        "name": "X 轴丝杆补偿-补偿前测量与脉冲写入",
        "protocol": "carvera",
        "timeout_ms": 1800000,
        "retries": 0,
        "retry_ask": False,
        "on_fail": "stop",
        "charts": [],
        "actions": actions,
    }


def build_after_step(tolerance: float = 0.02, grating_comm: str = "sad350") -> dict[str, Any]:
    positions = list(base.AXIS_TABLE["X"]["positions"])
    labels = list(base.AXIS_TABLE["X"]["labels"])
    fit_idx = base._fit_indices(positions)
    refs = base._backlash_refs(positions)

    actions: list[dict[str, Any]] = []
    actions += _operator_setup_actions("a", grating_comm)
    actions += [
        {"type": "foreach", "items": T("pos_list_x"), "variable": "pos", "index_var": "p_idx",
         "actions": _measure_body_x("a", 1, "a_start_pos", "a_g0", grating_comm)},
        *_clear_grating_actions("a", grating_comm),
        {"type": "foreach", "items": T("pos_list_x"), "variable": "pos", "index_var": "p_idx",
         "actions": _measure_body_x("a", 2, "a_start_pos", "a_g0_r2", grating_comm)},
        SET("x_stats", []),
        {"type": "foreach", "items": [T("bx_err1"), T("bx_err2"), T("ax_err1"), T("ax_err2")],
         "variable": "e", "actions": base._stats_loop_actions("X", positions, fit_idx, refs)},
    ]

    blocks = base._workbook_blocks("X", labels)
    blocks["main"]["rows"][0][0] = f"${{sn}} · {SCRIPT_NAME}"
    blocks["main"]["rows"][2][3] = "X轴相对起点行程"
    blocks["main"]["rows"][2][-1] = (
        "X 脉冲 " + T("b_ppm") + "→" + T("x_ppm_new") + "\n"
        + "过原点斜率s0=" + T("x_sl") + " 平均偏差=" + T("x_mean_off") + "\n"
        + "拟合段理论最大残差预估=" + T("x_pred_max") + "\n"
        + "前误差 " + T("x_stats.0.0") + "/" + T("x_stats.1.0") + "\n"
        + "后误差 " + T("x_stats.2.0") + "/" + T("x_stats.3.0") + " 后回差 " + T("x_stats.2.1") + "/" + T("x_stats.3.1")
    )
    blocks["comp"]["rows"][4][-2] = f"过原点斜率{T('x_sl')}"
    common_xlsx: dict[str, Any] = {"path": "光栅尺数据/${sn}.xlsx", "start_row": 1, "start_col": 1}

    actions += [
        CALC("x_fmax", f"max({T('x_stats.2.0')}, {T('x_stats.3.0')})"),
        EXEC("write_excel", {**common_xlsx, **blocks["main"]}, save_as="x_xlsx_main"),
        EXEC("write_excel", {**common_xlsx, **blocks["comp"]}, save_as="x_xlsx_comp"),
        {
            "type": "print",
            "label": "导程最小二乘拟合与脉冲",
            "value": (
                f"起点均为各阶段员工手动调试决定：补偿前起点 MPos={T('b_start_pos')} mm / g0={T('b_g0')} mm，"
                f"补偿后起点 MPos={T('a_start_pos')} mm / g0={T('a_g0')} mm；方向系数={T('x_direction')}。"
                f"过原点最小二乘斜率 s0={T('x_sl')}（平均行程偏差 {T('x_mean_off')} mm），理论最大残差预估 {T('x_pred_max')} mm；"
                f"alpha_steps_per_mm 由 {T('b_ppm')} 改为 {T('x_ppm_new')}（补偿后当前生效 {T('a_ppm')}）。"
                f"补偿前两轮最大误差 {T('x_stats.0.0')} / {T('x_stats.1.0')} mm → 补偿后 {T('x_stats.2.0')} / {T('x_stats.3.0')} mm（判据 ≤{tolerance:g} mm）"
            ),
        },
        {
            "type": "print",
            "label": "回差与局部鼓包分析",
            "value": f"最大回差：补偿前 {T('x_stats.0.1')} / {T('x_stats.1.1')} mm，补偿后 {T('x_stats.2.1')} / {T('x_stats.3.1')} mm。局部鼓包（各行去自身拟合线残差最大幅值）：补偿前 {T('x_stats.0.2')} / {T('x_stats.1.2')} mm，补偿后 {T('x_stats.2.2')} / {T('x_stats.3.2')} mm；补偿后残差峰谷 {T('x_stats.2.3')} / {T('x_stats.3.3')} mm。回差与鼓包不参与脉冲拟合。",
        },
        {
            "type": "print",
            "label": "周期纹波表征与附件",
            "value": f"X 周期纹波表征：补偿前 {T('x_stats.0.4')} / {T('x_stats.1.4')} mm → 补偿后 {T('x_stats.2.4')} / {T('x_stats.3.4')} mm。Excel 已生成：{T('x_xlsx_main.path')}",
        },
        {"type": "assert", "actual": T("x_fmax"), "operator": "lte", "expected": tolerance,
         "message": f"X 轴补偿后最大误差应 ≤ {tolerance:g} mm（拟合、回差、鼓包、纹波数据已写入 Excel 与报告）"},
    ]
    assert len(actions) <= 50, f"补偿后测试项动作数 {len(actions)} 超 50"
    return {
        "type": "test",
        "id": "lead_comp_x_after",
        "name": "X 轴丝杆补偿-补偿后员工复调与复检",
        "protocol": "carvera",
        "timeout_ms": 1800000,
        "retries": 0,
        "retry_ask": False,
        "on_fail": "stop",
        "charts": _charts(tolerance, labels),
        "actions": actions,
    }


def _self_check(flow: dict[str, Any]) -> None:
    from testsystem.utils import render_template

    positions = flow["steps"][0]["actions"][0]["value"]
    fit_idx = base._fit_indices(positions)
    sample_ctx = {
        "x_direction": -1, "pos_list_x": positions, "x_yf": [50.0 + i * 45.0 for i in range(len(fit_idx))],
        "x_xm": 160.0, "x_ym": 150.0, "x_sl": 1.0001, "x_sxx": 39350.0, "x_sxy0": 39340.0,
        "b_ppm": 640.0, "x_ppm_new": 640.0,
        "bx_data1": positions, "bx_data2": positions, "x_stats": [[0.01, 0.01]] * 4,
        "gx1": 50.0, "gx2": 50.001, "gx3": 49.999, "gx4": 50.0,
        "b_gb1": 0.0, "b_gb2": 0.001, "b_gb3": -0.001, "b_gb4": 0.0,
        "a_gb1": 0.0, "a_gb2": 0.001, "a_gb3": -0.001, "a_gb4": 0.0,
        "b_r2gb1": 0.0, "b_r2gb2": 0.001, "b_r2gb3": -0.001, "b_r2gb4": 0.0,
        "a_r2gb1": 0.0, "a_r2gb2": 0.001, "a_r2gb3": -0.001, "a_r2gb4": 0.0,
        "b_g0": 0.0, "a_g0": 0.0, "b_g0_r2": 0.0, "a_g0_r2": 0.0, "b_start_pos": -20.0, "a_start_pos": -25.0,
        "is_rev_max": 0, "tm_over": -70.0, "p_idx": 0,
        "e": [0.01] * len(positions), "pos": 50, "mv_st": {"mpos": [-70.0, -30.0, -15.0]},
        **{f"{tag}x_tm{p}": -70.0 for tag in "ba" for p in (1, 2)},
        **{f"{tag}x_gp{p}": 50.0 for tag in "ba" for p in (1, 2)},
        **{f"{tag}x_ev{p}": 0.01 for tag in "ba" for p in (1, 2)},
        **{f"{tag}x_sp{p}": 0.002 for tag in "ba" for p in (1, 2)},
    }
    setups = []
    for st in flow["steps"]:
        assert len(st["actions"]) <= 50, f"{st['id']} 动作数超 50"

        def walk(actions):
            for a in actions:
                yield a
                if a.get("type") == "foreach":
                    yield from walk(a.get("actions") or [])

        for act in walk(st["actions"]):
            if act["type"] == "assert" and "${" in str(act.get("message") or ""):
                raise AssertionError(f"assert.message 不支持模板变量：{act['message']}")
            if act["type"] == "calc":
                assert len(act["expression"]) <= 500, f"calc 超 500 字符：{act['variable']}"
                ctx = dict(sample_ctx)
                ctx.update({f"{k}_start_pos": -20.0 for k in "ba"})
                ctx.update({f"{k}_g0": 0.0 for k in "ba"})
                ctx.update({f"{k}_tm_min": -280.0 for k in "ba"})
                ctx.update({f"{k}_tm_max": 0.0 for k in "ba"})
                ctx["pos"] = 50
                rendered = render_template(act["expression"], ctx)
                assert len(rendered) <= 500, f"运行时 calc 超 500 字符：{act['variable']} ({len(rendered)})"
        n_setup = 25
        setup_slice = st["actions"][2:2 + n_setup] if st["id"] == "lead_comp_x_pre" else st["actions"][:n_setup]
        setups.append([(a["type"], a.get("operation")) for a in setup_slice])
    assert setups[0] == setups[1], "补偿前与补偿后的员工手动调试序列结构不一致"


def build_flow(product_model: str = "05-MA_A1S", station_code: str = "", tolerance: float = 0.02) -> dict[str, Any]:
    flow = {
        "schema_version": 2,
        "name": SCRIPT_NAME,
        "product_model": product_model,
        "station_code": station_code,
        "variables": {},
        "subflows": {},
        "max_retests": 10,
        "steps": [build_pre_step(), build_after_step(tolerance=tolerance)],
    }
    _self_check(flow)
    return flow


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


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 X 轴丝杆补偿（补偿前/后双员工手动调试版）JSON，不修改数据库")
    parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT), help="输出的可导入 JSON 路径")
    parser.add_argument("--tolerance", type=float, default=0.02, help="补偿后最大误差判据 mm（默认 0.02）")
    args = parser.parse_args()

    from testsystem.compiler import lint_script

    db_path = ROOT / "src" / "data" / "testsystem.db"
    flow = build_flow(tolerance=args.tolerance)
    compiled = compile_for_db(db_path, flow)
    warnings = lint_script(compiled)
    out = Path(args.json_out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "json_out": str(out),
        "name": compiled["name"],
        "steps": [s["id"] for s in compiled["steps"]],
        "top_actions": [len(s["actions"]) for s in compiled["steps"]],
        "lint_warnings": warnings,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
