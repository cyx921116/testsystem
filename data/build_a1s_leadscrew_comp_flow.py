# -*- coding: utf-8 -*-
"""构建独立脚本「Makera A1S 机型丝杆误差补偿」最小二乘纯脚本版（不改前后端代码，导出可导入 JSON）。

核心口径与可靠性设计：
1. 唯一一把光栅尺、固定接读数器 X 通道：
   - 员工在每轴测试开始时按 `confirm` 提示把同一把光栅尺换装到当前机器轴（X → Y → Z），
     再用 `manual_jog` 通用手动点动窗微调工装/光栅对位；
   - 脚本所有光栅清零/读数固定调 `清零X轴` / `读取X轴坐标`（动作级 `comm = sad350`），与机器轴号无关。

2. 光栅尺测试前防呆 + 逐点实时防呆：
   - 人工确认弹窗：确认读数器单位为 mm、直径模式关闭、光栅尺已装到本机轴且接 X 通道；
   - 自动状态字校验：`读取状态解码` 后断言 `单位 == 0`（毫米，拦英寸）、`直径 == 0`（拦直径 2 倍显示）、
     `X轴小数位` 在 [2, 7]（分辨率 ≤0.01mm）；
   - 清零防呆：`清零X轴` 显式带 `回读校验: True, 稳定次数: 5, 重试次数: 3`（不受通讯配置关闭回读影响），
     随后 `读取X轴坐标` 用 `数值格式: decimal, 稳定次数: 5` 取零点 `g0`；
   - 逐点防呆（在每个 foreach 测量循环内）：读数本身带 `稳定次数: 5`（数据不稳定直接报错），
     并计算 `gdev = abs(光栅位移 gp - 表格位置 pos)`，断言 `gdev ≤ 5mm`——单位错/直径翻倍/读错轴/尺带打滑
     会在正式写参前立即中止；每轴最后还有补偿后最大误差 ≤0.02mm 断言。

3. 走位与误差（按用户确认口径）：
   - `pos_list_<ax>` 为表格机械位置序列（开头 `set` 可直接改）；循环目标机械坐标 `start_pos + direction * pos`
     （默认起点机械 0、direction=-1：表格 50 发 -50）用 `move_machine` 绝对到位；
   - 光栅相对零点位移 `gp = round(abs(graw - g0), 4)`，误差 `err = round(pos - gp, 4)`（表格位置 − 光栅位置）；
   - 补偿前测两轮、补偿后测两轮，全部写入数组。

4. 最小二乘拟合斜率算脉冲（纯脚本 calc 标量/数组表达式，不新增后端数学函数）：
   - 拟合点取「连续正向单调递增段」（自动跳过开头 `50→30` 预压回退段；X 取 50~280 共 6 点，Y/Z 取各 5 点）；
   - 两轮光栅行程均值 `yf` 做一元线性最小二乘：`mx`、`sxx` 由固定位置预算成常量，脚本算 `my`、`sxy`、
     斜率 `sl = round(sxy/sxx, 8)`、截距 `ib = round(my - sl*mx, 5)`；
   - 防呆断言（写参前拦截）：斜率 `sl ∈ [0.95, 1.05]`，截距 `ib ∈ [-0.05, 0.05]` mm；
   - 新脉冲当量 `ppm_new = round(ppm_old / sl, 3)`，`config_set` 写入后 `reset` + 回零使参数生效再复检两轮。

5. 回差、局部鼓包、周期纹波全部在脚本里算数组并出表/出图/写报告：
   - 每点回差 `bl = abs(vsub(err, err_ref))`（同一机械位置返回误差与正向误差之差的绝对值，等价于返回与正向光栅读数差）；
   - 局部鼓包：对每一行误差序列各自拟合自身线性趋势 `rt`（LSQ），局部残差 `loc = round(vsub(err, rt), 4)`——
     补偿前/后各自去除各自导程线性误差，互不污染；指标含「局部残差最大幅值」与「残差峰谷」；
   - 周期纹波表征：相邻点局部残差绝对差数组 `diff` 与「纹波指数（前 N-1 个间隔平均相邻波动）」；
   - 3 条中文诊断 `print` 进报告详情与导出报告；Excel 含「机台号」模板页 + 每轴「综合数据图表」页
     （4 张数据表 + 4 张 openpyxl 原生折线图：误差对比、每点回差、局部鼓包残差、周期纹波相邻波动）。

6. 图表与 Hub：
   - 每轴 `charts` 配 4 组（误差对比 auto_open=true 自动弹出、局部鼓包残差、周期纹波表征、光栅实测行程值）；
   - JSON 为裸 definition，`charts` 随导入保留；Excel 路径打印被 `collect_run_attachments` 识别上传 Hub。

用法：
    python data/build_a1s_leadscrew_comp_flow.py --dry-run   # 编译校验并写 JSON，不改库
    python data/build_a1s_leadscrew_comp_flow.py             # 备份并更新 id=30，同时写 JSON
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from testsystem.utils import json_dumps, new_id, utc_now  # noqa: E402

SCRIPT_NAME = "Makera A1S 机型丝杆误差补偿"
DEFAULT_SCRIPT_ID = 30
DEFAULT_DB = ROOT / "src" / "data" / "testsystem.db"
DEFAULT_JSON_OUT = ROOT / "data" / f"{SCRIPT_NAME}.json"

AXIS_TABLE: dict[str, dict[str, Any]] = {
    "X": {
        "ppm_key": "alpha_steps_per_mm",
        "start_pos": 0.0,
        "feed": 800,
        "positions": [0, 50, 30, 50, 100, 150, 200, 250, 280, 280, 250, 200, 150, 100, 50, 0],
        "labels": [0, 50, 30, 50, 100, 150, 200, 250, 280, "280（反向）", 250, 200, 150, 100, 50, 0],
        "header_row": 3,
        "fixture_hint": "唯一一把光栅尺安装到 X 轴工装上并对准 X 轴方向，线缆接光栅读数器 X 通道；机械坐标 0 为起点，发 -50/-30/…/-280 走到机械 50/30/…/280",
    },
    "Y": {
        "ppm_key": "beta_steps_per_mm",
        "start_pos": 0.0,
        "feed": 600,
        "positions": [0, 40, 20, 40, 80, 120, 160, 180, 180, 160, 120, 80, 40, 0],
        "labels": [0, 40, 20, 40, 80, 120, 160, 180, "180（反向）", 160, 120, 80, 40, 0],
        "header_row": 8,
        "fixture_hint": "请把同一把光栅尺从上一轴拆下、换装到 Y 轴工装上并对准 Y 轴方向（线缆仍接光栅读数器 X 通道）；机械坐标 0 为起点，发 -40/-20/…/-180 走到机械 40/20/…/180",
    },
    "Z": {
        "ppm_key": "gamma_steps_per_mm",
        "start_pos": 0.0,
        "feed": 300,
        "positions": [0, 20, 10, 20, 40, 60, 80, 100, 100, 80, 60, 40, 20, 0],
        "labels": [0, 20, 10, 20, 40, 60, 80, 100, "100（反向）", 80, 60, 40, 20, 0],
        "header_row": 13,
        "fixture_hint": "请把同一把光栅尺从上一轴拆下、换装到 Z 轴工装上并对准 Z 轴方向（线缆仍接光栅读数器 X 通道）；机械坐标 0 为起点，发 -20/-10/…/-100 走到机械 20/10/…/100",
    },
}

# 光栅读取统一参数：固定小数显示、连续 5 次稳定一致才返回、超时重试防偶发干扰
_AXIS_FEED_TABLE: dict[str, int] = {k: int(v["feed"]) for k, v in AXIS_TABLE.items()}
GR_READ_PARAMS: dict[str, Any] = {"数值格式": "decimal", "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}
GR_CLEAR_PARAMS: dict[str, Any] = {"回读校验": True, "稳定次数": 5, "重试次数": 3}


def _t(expr: str) -> str:
    return "${" + expr + "}"


def _exec(op: str, params: dict[str, Any] | None = None, save_as: str | None = None, comm: str | None = None) -> dict[str, Any]:
    action: dict[str, Any] = {"type": "execute", "operation": op, "params": dict(params or {})}
    if save_as:
        action["save_as"] = save_as
    if comm:
        action["comm"] = comm
    return action


def _set(var: str, value: Any, append: bool = False) -> dict[str, Any]:
    action: dict[str, Any] = {"type": "set", "variable": var, "value": value}
    if append:
        action["append"] = True
    return action


def _calc(var: str, expr: str) -> dict[str, Any]:
    assert len(expr) <= 500, f"calc 表达式超过 500 字符（{len(expr)}）：{expr[:60]}…"
    return {"type": "calc", "variable": var, "expression": expr}


def _fit_indices(positions: list[float]) -> list[int]:
    """连续正向单调段（最后一次位置回退之后到最大行程），用于导程斜率最小二乘拟合。"""
    turn = max(range(len(positions)), key=lambda i: positions[i])
    start_fit = 0
    for i in range(1, turn + 1):
        if float(positions[i]) < float(positions[i - 1]):
            start_fit = i + 1
    if turn - start_fit < 2:
        start_fit = 0 if positions[0] == 0 else 1
        if turn - start_fit < 1:
            start_fit = max(0, turn - 1)
    return list(range(start_fit, turn + 1))


def _backlash_refs(positions: list[float]) -> list[int]:
    n = len(positions)
    turn = max(range(n), key=lambda i: positions[i])
    refs: list[int] = []
    for i in range(n):
        if i <= turn:
            refs.append(i)
        else:
            match = None
            for j in range(turn, -1, -1):
                if abs(float(positions[j]) - float(positions[i])) < 1e-9:
                    match = j
                    break
            refs.append(i if match is None else match)
    return refs


def _measure_body(axis: str, tag: str, pass_idx: int, grating_comm: str) -> list[dict[str, Any]]:
    ax = axis.lower()
    data_var = f"{tag}{ax}_data{pass_idx}"
    err_var = f"{tag}{ax}_err{pass_idx}"
    tm_var = f"{tag}{ax}_tm{pass_idx}"
    gp_var = f"{tag}{ax}_gp{pass_idx}"
    ev_var = f"{tag}{ax}_ev{pass_idx}"
    dev_var = f"{tag}{ax}_dev{pass_idx}"
    return [
        _calc(tm_var, _t(f"{ax}_start_pos") + " + " + _t(f"{ax}_direction") + " * " + _t("pos")),
        _exec("move_machine", {
            "axis": axis, "position": _t(tm_var), "feed": _AXIS_FEED_TABLE[axis],
            "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
        }, save_as="mv_st"),
        {"type": "sleep", "duration_ms": 100},
        _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="graw", comm=grating_comm),
        _calc(gp_var, "round(abs(" + _t("graw") + " - " + _t("g0") + "), 4)"),
        _calc(dev_var, "round(abs(" + _t(gp_var) + " - " + _t("pos") + "), 4)"),
        {"type": "assert", "actual": _t(dev_var), "operator": "between", "expected": [0, 5.0],
         "message": f"{axis} 轴光栅读数与表格机械位置偏差超过 5mm：请检查光栅单位(mm)、直径模式、X通道接线、尺带/读数头是否松动打滑"},
        _set(data_var, _t(gp_var), append=True),
        _calc(ev_var, "round(" + _t("pos") + " - " + _t(gp_var) + ", 4)"),
        _set(err_var, _t(ev_var), append=True),
    ]


def _lsq_actions(axis: str, positions: list[float], fit_idx: list[int]) -> list[dict[str, Any]]:
    """导程最小二乘：横坐标运行时取 `${pos_list_<ax>.i}`，运行期算两轮均值 yf、均值 xm/ym、sxy、sl、ib。"""
    ax = axis.lower()
    m = len(fit_idx)
    d1, d2 = f"b{ax}_data1", f"b{ax}_data2"
    px = [ _t(f"pos_list_{ax}.{i}") for i in fit_idx ]
    y_avg_items = ", ".join(f"(({_t(f'{d1}.{i}')} + {_t(f'{d2}.{i}')}) / 2)" for i in fit_idx)
    mx_expr = "(" + "+".join(px) + f")/{m}"
    my_expr = "(" + "+".join(_t(f"{ax}_yf.{k}") for k in range(m)) + f")/{m}"
    sxy_expr = "+".join(f"({px[k]}-{_t(f'{ax}_xm')})*({_t(f'{ax}_yf.{k}')}-{_t(f'{ax}_ym')})" for k in range(m))
    sxx_expr = "+".join(f"({px[k]}-{_t(f'{ax}_xm')})**2" for k in range(m))
    return [
        _calc(f"{ax}_yf", f"round([{y_avg_items}], 4)"),
        _calc(f"{ax}_xm", f"round({mx_expr},6)"),
        _calc(f"{ax}_ym", f"round({my_expr},6)"),
        _calc(f"{ax}_sxy", sxy_expr),
        _calc(f"{ax}_sl", f"round({_t(f'{ax}_sxy')}/({sxx_expr}),8)"),
        _calc(f"{ax}_ib", f"round({_t(f'{ax}_ym')}-{_t(f'{ax}_sl')}*{_t(f'{ax}_xm')},5)"),
    ]


def _stats_loop_actions(axis: str, positions: list[float], fit_idx: list[int], refs: list[int]) -> list[dict[str, Any]]:
    """对 4 组误差数组逐行算：回差、最大误差、自身 LSQ 拟合误差线、去趋势局部残差、相邻波动与纹波指数。"""
    ax = axis.lower()
    n = len(positions)
    m = len(fit_idx)
    xs = [float(positions[i]) for i in fit_idx]
    mx_val = round(sum(xs) / m, 8)
    sxx_val = round(sum((x - mx_val) ** 2 for x in xs), 8)

    ref_lit = "[" + ",".join(_t(f"e.{r}") for r in refs) + "]"
    my_expr = "(" + "+".join(_t(f"e.{i}") for i in fit_idx) + f")/{m}"
    sxy_expr = "+".join(f"{round(x - mx_val, 8)}*({_t(f'e.{idx}')}-{_t('my')})" for idx, x in zip(fit_idx, xs))
    tr_items = ",".join(f"{round(p, 6)}*{_t('s')}+{_t('b')}" for p in positions)
    diff_items = ",".join(f"abs({_t(f'rl.{k}')}-{_t(f'rl.{k + 1}')})" for k in range(n - 1))
    diff_items += f",abs({_t(f'rl.{n - 1}')}-{_t(f'rl.{n - 2}')})"
    rip_sum = "+".join(_t(f"rd.{k}") for k in range(n - 1))

    pack_vals = [
        _t("me"), _t("mb"), _t("lm"), _t("lp"), _t("ri"),
        _t("bl"), _t("rl"), _t("rd"), _t("tr"),
    ]
    return [
        _calc("my", f"round({my_expr},6)"),
        _calc("sxy", sxy_expr),
        _calc("s", f"round({_t('sxy')}/{sxx_val},8)"),
        _calc("b", f"round({_t('my')}-{_t('s')}*{mx_val},5)"),
        _calc("bl", f"round(abs(vsub({_t('e')},{ref_lit})),4)"),
        _calc("me", f"round(max(abs({_t('e')})),4)"),
        _calc("mb", f"round(max({_t('bl')}),4)"),
        _calc("tr", f"round([{tr_items}],4)"),
        _calc("rl", f"round(vsub({_t('e')},{_t('tr')}),4)"),
        _calc("rd", f"[{diff_items}]"),
        _calc("lm", f"round(max(abs({_t('rl')})),4)"),
        _calc("lp", f"round(max({_t('rl')})-min({_t('rl')}),4)"),
        _calc("ri", f"round(({rip_sum})/{n - 1},4)"),
        _set(f"{ax}_stats", pack_vals, append=True),
    ]


def _workbook_blocks(axis: str, labels: list[Any]) -> dict[str, dict[str, Any]]:
    from openpyxl.utils import get_column_letter

    ax = axis.lower()
    hr = AXIS_TABLE[axis]["header_row"]
    nrows_main = hr + 4
    positions = AXIS_TABLE[axis]["positions"]
    npos = len(positions)
    pad_to_w = max(0, 16 - npos)
    last_col = get_column_letter(6 + npos)

    note_val = (
        f"{axis} 脉冲 " + _t(f"{ax}_ppm_old") + "→" + _t(f"{ax}_ppm_new") + "\n"
        + "LSQ斜率a=" + _t(f"{ax}_sl") + " 截距b=" + _t(f"{ax}_ib") + "\n"
        + "前误差 " + _t(f"{ax}_stats.0.0") + "/" + _t(f"{ax}_stats.1.0") + "\n"
        + "后误差 " + _t(f"{ax}_stats.2.0") + "/" + _t(f"{ax}_stats.3.0") + "\n"
        + "后回差 " + _t(f"{ax}_stats.2.1") + "/" + _t(f"{ax}_stats.3.1")
    )

    main: list[list[Any]] = [[None] * 3 for _ in range(nrows_main)]
    main[0] = [f"${{sn}} · {SCRIPT_NAME}"]
    main[1] = ["序号", "内容", "工具", "具体数据"] + [None] * 20 + ["备注"]
    main[hr - 1] = [None, None, None, f"{axis}轴机械位置", None, None, list(labels)] + [""] * pad_to_w + [
        "最大回差", "最大误差", note_val,
    ]
    if hr == 3:
        main[2][0], main[2][1], main[2][2] = 1, "三轴精度、重复定位精度", "光栅尺"
    for i, (tag, idx) in enumerate([("b", 1), ("b", 2), ("a", 1), ("a", 2)]):
        r_abs = hr + 1 + i
        d_val = "光栅尺数据" if i == 0 else None
        e_val = "补偿前" if i == 0 else ("补偿后" if i == 2 else None)
        main[r_abs - 1] = [None, None, None, d_val, e_val, "第一次" if i % 2 == 0 else "第二次", _t(f"{tag}{ax}_data{idx}")] + [""] * pad_to_w + [
            _t(f"{ax}_stats.{i}.1"), _t(f"{ax}_stats.{i}.0"),
        ]
    main_merges = [
        "A1:X1", "D2:X2", "A3:A17", "B3:B17", "C3:C17",
        f"D{hr}:F{hr}", f"D{hr + 1}:D{hr + 4}", f"E{hr + 1}:E{hr + 2}", f"E{hr + 3}:E{hr + 4}", f"Y{hr}:Y{hr + 4}",
    ]

    st = lambda row_i, col_i: _t(f"{ax}_stats.{row_i}.{col_i}")  # noqa: E731
    comp: list[list[Any]] = [[None] * 3 for _ in range(25)]
    comp[0] = [f"${{sn}} · {SCRIPT_NAME} - {axis}轴补偿综合数据（误差=表格机械位置−光栅读数，单位 mm）"]
    comp[1] = [None, None, None, "机械位置/项目", None, None, list(labels)] + [""] * pad_to_w + ["最大差值/指标", "最大回差"]
    comp[2] = [None, None, None, "误差与拟合趋势", "补偿前", "第一次", _t(f"b{ax}_err1")] + [""] * pad_to_w + [st(0, 0), st(0, 1)]
    comp[3] = [None, None, None, None, None, "第二次", _t(f"b{ax}_err2")] + [""] * pad_to_w + [st(1, 0), st(1, 1)]
    comp[4] = [None, None, None, None, "拟合趋势", "前第1次LSQ", st(0, 8)] + [""] * pad_to_w + [f"LSQ斜率{_t(f'{ax}_sl')}", ""]
    comp[5] = [None, None, None, None, "补偿后", "第一次", _t(f"a{ax}_err1")] + [""] * pad_to_w + [st(2, 0), st(2, 1)]
    comp[6] = [None, None, None, None, None, "第二次", _t(f"a{ax}_err2")] + [""] * pad_to_w + [st(3, 0), st(3, 1)]

    comp[7] = [""]
    comp[8] = [None, None, None, "每点回差值", None, None, list(labels)] + [""] * pad_to_w + ["最大回差", "单位 mm"]
    for i in range(4):
        comp[9 + i] = [None, None, None, "同位置返回差" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 5)] + [""] * pad_to_w + [st(i, 1), ""]

    comp[13] = [""]
    comp[14] = [None, None, None, "局部去趋势残差", None, None, list(labels)] + [""] * pad_to_w + ["残差峰谷", "最大局部幅值"]
    for i in range(4):
        comp[15 + i] = [None, None, None, "局部鼓包残差" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 6)] + [""] * pad_to_w + [st(i, 3), st(i, 2)]

    comp[19] = [""]
    comp[20] = [None, None, None, "相邻波动(纹波表征)", None, None, list(labels)] + [""] * pad_to_w + ["纹波指数", "单位 mm"]
    for i in range(4):
        comp[21 + i] = [None, None, None, "相邻点波动绝对值" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 7)] + [""] * pad_to_w + [st(i, 4), ""]

    comp_merges = [
        f"A1:{last_col}1",
        "D2:F2", "D3:D7", "E3:E4", "E6:E7",
        "D9:F9", "D10:D13", "E10:E11", "E12:E13",
        "D15:F15", "D16:D19", "E16:E17", "E18:E19",
        "D21:F21", "D22:D25", "E22:E23", "E24:E25",
    ]
    # 高对比四主色：红/品红=补偿前两轮，绿/蓝=补偿后两轮；拟合线用中性灰，与四主色分开
    c_pre1, c_pre2, c_post1, c_post2 = "ef4444", "d946ef", "22c55e", "3b82f6"
    c_trend = "94a3b8"
    line_charts = [
        {
            "title": f"${{sn}} · {axis}补偿前后误差对比",
            "y_title": "误差 mm", "x_title": "机械位置 mm",
            "anchor": "B27", "width": 30, "height": 14,
            "categories": f"G2:{last_col}2",
            "series": [
                {"title": "补偿前·第1次", "range": f"G3:{last_col}3", "color": c_pre1},
                {"title": "补偿前·第2次", "range": f"G4:{last_col}4", "color": c_pre2},
                {"title": "补偿前拟合趋势", "range": f"G5:{last_col}5", "color": c_trend},
                {"title": "补偿后·第1次", "range": f"G6:{last_col}6", "color": c_post1},
                {"title": "补偿后·第2次", "range": f"G7:{last_col}7", "color": c_post2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}每点回差值",
            "y_title": "回差 mm", "x_title": "机械位置 mm",
            "anchor": "B58", "width": 30, "height": 14,
            "categories": f"G9:{last_col}9",
            "series": [
                {"title": "回差·补偿前1", "range": f"G10:{last_col}10", "color": c_pre1},
                {"title": "回差·补偿前2", "range": f"G11:{last_col}11", "color": c_pre2},
                {"title": "回差·补偿后1", "range": f"G12:{last_col}12", "color": c_post1},
                {"title": "回差·补偿后2", "range": f"G13:{last_col}13", "color": c_post2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}局部鼓包残差对比",
            "y_title": "局部残差 mm", "x_title": "机械位置 mm",
            "anchor": "B89", "width": 30, "height": 14,
            "categories": f"G15:{last_col}15",
            "series": [
                {"title": "局部残差·补偿前1", "range": f"G16:{last_col}16", "color": c_pre1},
                {"title": "局部残差·补偿前2", "range": f"G17:{last_col}17", "color": c_pre2},
                {"title": "局部残差·补偿后1", "range": f"G18:{last_col}18", "color": c_post1},
                {"title": "局部残差·补偿后2", "range": f"G19:{last_col}19", "color": c_post2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}周期纹波表征",
            "y_title": "相邻波动 mm", "x_title": "机械位置 mm",
            "anchor": "B120", "width": 30, "height": 14,
            "categories": f"G21:{last_col}21",
            "series": [
                {"title": "相邻波动·补偿前1", "range": f"G22:{last_col}22", "color": c_pre1},
                {"title": "相邻波动·补偿前2", "range": f"G23:{last_col}23", "color": c_pre2},
                {"title": "相邻波动·补偿后1", "range": f"G24:{last_col}24", "color": c_post1},
                {"title": "相邻波动·补偿后2", "range": f"G25:{last_col}25", "color": c_post2},
            ],
        },
    ]

    widths = {"A": 6, "B": 14, "C": 8, "D": 17, "E": 10, "F": 10, "Y": 38}
    for col in range(7, 25):
        widths[get_column_letter(col)] = 11.5
    blue_cols = [get_column_letter(col) for col in range(7, 7 + min(16, npos))]
    return {
        "main": {
            "sheet": "机台号", "title_row": 1, "rows": main, "merges": main_merges,
            "bold_rows": [0, 1, hr - 1], "blue_cols": blue_cols, "widths": widths, "number_format": "0.0000",
        },
        "comp": {
            "sheet": f"{axis}综合数据图表", "title_row": 1, "rows": comp, "merges": comp_merges,
            "bold_rows": [0, 1, 8, 14, 20], "blue_cols": blue_cols, "widths": widths, "number_format": "0.0000",
            "line_charts": line_charts,
        },
    }


def build_axis_step(axis: str, tolerance: float = 0.02, grating_comm: str = "sad350") -> dict[str, Any]:
    info = AXIS_TABLE[axis]
    ax = axis.lower()
    positions = list(info["positions"])
    labels = list(info["labels"])
    fit_idx = _fit_indices(positions)
    refs = _backlash_refs(positions)

    actions: list[dict[str, Any]] = [
        _set(f"pos_list_{ax}", positions),
        _set(f"{ax}_start_pos", info["start_pos"]),
        _set(f"{ax}_direction", -1),
        {
            "type": "confirm",
            "message": f"第 {axis} 轴工装与光栅换装提示：请把唯一的光栅尺安装到 {axis} 轴工装上并调节装配工装",
            "detail": f"核对：{info['fixture_hint']}。全程光栅只读取读数器 X 通道。确认后进入手动点动窗口微调位置。",
        },
        {
            "type": "manual_jog",
            "message": f"请手动调节 {axis} 轴工装与光栅对位（可点动各轴、看坐标；下方按钮可 恢复/回零/解锁/暂停），完成后点【完成调整，继续测试】",
            "detail": "关闭本窗后先确认光栅尺设置并做状态字防呆校验，再回机械零点、清零光栅开始补偿测试。",
            "axes": ["X", "Y", "Z"],
            "step": 1,
            "feed": 600,
        },
        {
            "type": "confirm",
            "message": f"{axis} 轴光栅尺设置确认（防呆）：请确认光栅尺读数器设置无误后点确认",
            "detail": "必须满足：① 单位为 毫米 mm（非英寸）；② 直径测量模式已关闭（直径 bit=0，否则读数翻倍）；③ 分辨率小数位 ≥2 位（≤0.01mm，建议 0.001mm）；④ 光栅尺已换装固定在 " + axis + " 轴方向、线缆接 X 通道、无卡滞或线束拉扯。确认后脚本将自动读取状态字复核并执行回读清零。",
        },
        _exec("unlock", {"timeout_ms": 10000}),
    ]
    if axis != "Z":
        actions.append(_exec("move_machine", {"axis": "Z", "position": -10, "feed": 300, "tolerance": 0.1, "timeout_ms": 60000}))

    # 机器回零并到机械起点 → 光栅状态字防呆 → 回读校验清零
    actions += [
        _exec("home", {"timeout_ms": 120000}),
        _exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 400, "poll_ms": 100}),
        _exec("move_machine", {"axis": axis, "position": _t(f"{ax}_start_pos"), "feed": info["feed"], "tolerance": 0.08, "timeout_ms": 60000}),
        _exec("读取状态解码", {"稳定次数": 3, "重试次数": 3}, save_as=f"{ax}_gr_st", comm=grating_comm),
        {"type": "assert", "actual": _t(f"{ax}_gr_st.单位"), "operator": "equals", "expected": 0,
         "message": f"{axis} 轴光栅尺防呆拦截：当前单位不是毫米（状态字单位 bit != 0，疑似英寸模式），已拒绝测量"},
        {"type": "assert", "actual": _t(f"{ax}_gr_st.直径"), "operator": "equals", "expected": 0,
         "message": f"{axis} 轴光栅尺防呆拦截：X 通道直径模式未关闭（直径 bit != 0，读数会翻倍），已拒绝测量"},
        {"type": "assert", "actual": _t(f"{ax}_gr_st.X轴小数位"), "operator": "between", "expected": [2, 7],
         "message": f"{axis} 轴光栅尺防呆拦截：X 轴小数位不在 2~7 范围（分辨率需 ≤0.01mm），已拒绝测量"},
        _exec("清零X轴", dict(GR_CLEAR_PARAMS), save_as=f"{ax}_clr_b", comm=grating_comm),
        _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="g0", comm=grating_comm),
        {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "b", 1, grating_comm)},
        {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "b", 2, grating_comm)},
    ]

    # 最小二乘拟合斜率算脉冲 + 防呆断言
    actions += _lsq_actions(axis, positions, fit_idx)
    actions += [
        {"type": "assert", "actual": _t(f"{ax}_sl"), "operator": "between", "expected": [0.95, 1.05],
         "message": f"{axis} 轴导程拟合斜率超出合理范围 [0.95, 1.05]（疑似光栅打滑、未清零或读错通道），已拒绝写入脉冲"},
        {"type": "assert", "actual": _t(f"{ax}_ib"), "operator": "between", "expected": [-0.05, 0.05],
         "message": f"{axis} 轴导程拟合截距绝对值 >0.05mm（起点清零或预压异常），已拒绝写入脉冲"},
        _exec("config_get", {"key": info["ppm_key"], "timeout_ms": 10000}, save_as=f"{ax}_ppm_old"),
        _calc(f"{ax}_ppm_new", f"round({_t(f'{ax}_ppm_old')} / {_t(f'{ax}_sl')}, 3)"),
        _exec("config_set", {"key": info["ppm_key"], "value": _t(f"{ax}_ppm_new"), "timeout_ms": 15000}),
        _exec("reset", {"timeout_ms": 15000}),
        {"type": "sleep", "duration_ms": 4500},
        _exec("wait_for", {
            "source": "status", "path": "state", "operator": "equals", "expected": "Idle",
            "timeout_ms": 120000, "poll_ms": 200,
        }, save_as=f"{ax}_rb_idle"),
        _exec("home", {"timeout_ms": 120000}),
        _exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
        _exec("move_machine", {"axis": axis, "position": _t(f"{ax}_start_pos"), "feed": info["feed"], "tolerance": 0.08, "timeout_ms": 60000}),
        _exec("清零X轴", dict(GR_CLEAR_PARAMS), save_as=f"{ax}_clr_a", comm=grating_comm),
        _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="g0", comm=grating_comm),
        {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "a", 1, grating_comm)},
        {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "a", 2, grating_comm)},
        _set(f"{ax}_stats", []),
        {"type": "foreach", "items": [_t(f"b{ax}_err1"), _t(f"b{ax}_err2"), _t(f"a{ax}_err1"), _t(f"a{ax}_err2")],
         "variable": "e", "actions": _stats_loop_actions(axis, positions, fit_idx, refs)},
    ]

    blocks = _workbook_blocks(axis, labels)
    xlsx_path = "光栅尺数据/${sn}.xlsx"
    common_xlsx: dict[str, Any] = {"path": xlsx_path, "start_row": 1, "start_col": 1}

    actions += [
        _calc(f"{ax}_fmax", f"max({_t(f'{ax}_stats.2.0')}, {_t(f'{ax}_stats.3.0')})"),
        _exec("write_excel", {**common_xlsx, **blocks["main"]}, save_as=f"{ax}_xlsx_main"),
        _exec("write_excel", {**common_xlsx, **blocks["comp"]}, save_as=f"{ax}_xlsx_comp"),
        {"type": "print", "label": "导程最小二乘拟合与脉冲", "value": f"{axis} 正向拟合段 {len(fit_idx)} 个位置两轮均值最小二乘：斜率a={_t(f'{ax}_sl')}，截距b={_t(f'{ax}_ib')} mm；{info['ppm_key']} 由 {_t(f'{ax}_ppm_old')} 改为 {_t(f'{ax}_ppm_new')} steps/mm（已重启生效）。光栅防呆：单位mm、直径关闭、小数位 {_t(f'{ax}_gr_st.X轴小数位')}、每点偏差≤5mm 均通过。补偿前两轮最大误差 {_t(f'{ax}_stats.0.0')} / {_t(f'{ax}_stats.1.0')} mm → 补偿后 {_t(f'{ax}_stats.2.0')} / {_t(f'{ax}_stats.3.0')} mm（判据 ≤{tolerance:g} mm）"},
        {"type": "print", "label": "回差与局部鼓包分析", "value": f"最大回差：补偿前 {_t(f'{ax}_stats.0.1')} / {_t(f'{ax}_stats.1.1')} mm，补偿后 {_t(f'{ax}_stats.2.1')} / {_t(f'{ax}_stats.3.1')} mm（回差不混入导程脉冲，逐点值见 Excel 回差表）。局部鼓包（各行去自身拟合线残差的最大幅值）：补偿前 {_t(f'{ax}_stats.0.2')} / {_t(f'{ax}_stats.1.2')} mm，补偿后 {_t(f'{ax}_stats.2.2')} / {_t(f'{ax}_stats.3.2')} mm；补偿后残差峰谷 {_t(f'{ax}_stats.2.3')} / {_t(f'{ax}_stats.3.3')} mm。若补偿后误差/鼓包仍偏大，优先检查螺母预紧、联轴器松动、导轨平行度与装配应力（位置分布见残差曲线与表格）"},
        {"type": "print", "label": "周期纹波表征与附件", "value": f"{axis} 周期纹波表征（相邻点去趋势残差平均波动指数，受厘米级测点间距限制反映分段起伏）：补偿前 {_t(f'{ax}_stats.0.4')} / {_t(f'{ax}_stats.1.4')} mm → 补偿后 {_t(f'{ax}_stats.2.4')} / {_t(f'{ax}_stats.3.4')} mm。Excel 已生成（含补偿前后误差原生折线图与局部残差图）并同步 Hub：{_t(f'{ax}_xlsx_main.path')}"},
        {"type": "assert", "actual": _t(f"{ax}_fmax"), "operator": "lte", "expected": tolerance,
         "message": f"{axis} 轴补偿后最大误差应 ≤ {tolerance:g} mm（拟合、回差、鼓包、纹波数据已写入 Excel 与报告）"},
    ]
    assert len(actions) <= 50, f"{axis} 动作数 {len(actions)} 超 50（当前 {len(actions)}）"

    st_ref = lambda row_i, col_i: _t(f"{ax}_stats.{row_i}.{col_i}")  # noqa: E731
    C_PRE1, C_PRE2, C_POST1, C_POST2 = "#ef4444", "#d946ef", "#22c55e", "#3b82f6"
    C_REF = "#eab308"
    charts = [
        {
            "title": f"${{sn}} · {axis}补偿前后误差对比",
            "y_unit": "mm", "auto_open": True, "x_labels": labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+公差 {tolerance:g}", "color": C_REF},
                {"value": -tolerance, "label": f"-公差 {tolerance:g}", "color": C_REF},
            ],
            "series": [
                {"name": "补偿前·第1次", "values": _t(f"b{ax}_err1"), "color": C_PRE1},
                {"name": "补偿前·第2次", "values": _t(f"b{ax}_err2"), "color": C_PRE2},
                {"name": "补偿后·第1次", "values": _t(f"a{ax}_err1"), "color": C_POST1},
                {"name": "补偿后·第2次", "values": _t(f"a{ax}_err2"), "color": C_POST2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}局部鼓包（去趋势残差）",
            "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "ref_lines": [
                {"value": tolerance, "label": f"+{tolerance:g}", "color": C_REF},
                {"value": -tolerance, "label": f"-{tolerance:g}", "color": C_REF},
            ],
            "series": [
                {"name": "补偿前·残差1", "values": st_ref(0, 6), "color": C_PRE1},
                {"name": "补偿前·残差2", "values": st_ref(1, 6), "color": C_PRE2},
                {"name": "补偿后·残差1", "values": st_ref(2, 6), "color": C_POST1},
                {"name": "补偿后·残差2", "values": st_ref(3, 6), "color": C_POST2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}周期纹波表征",
            "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "series": [
                {"name": "补偿前·波动1", "values": st_ref(0, 7), "color": C_PRE1},
                {"name": "补偿前·波动2", "values": st_ref(1, 7), "color": C_PRE2},
                {"name": "补偿后·波动1", "values": st_ref(2, 7), "color": C_POST1},
                {"name": "补偿后·波动2", "values": st_ref(3, 7), "color": C_POST2},
            ],
        },
        {
            "title": f"${{sn}} · {axis}光栅实测行程值",
            "y_unit": "mm", "auto_open": False, "x_labels": labels,
            "series": [
                {"name": "补偿前·第1次", "values": _t(f"b{ax}_data1"), "color": C_PRE1},
                {"name": "补偿前·第2次", "values": _t(f"b{ax}_data2"), "color": C_PRE2},
                {"name": "补偿后·第1次", "values": _t(f"a{ax}_data1"), "color": C_POST1},
                {"name": "补偿后·第2次", "values": _t(f"a{ax}_data2"), "color": C_POST2},
            ],
        },
    ]

    cleanup_actions = [
        _exec(
            "write_excel",
            {**common_xlsx, **blocks["main"]},
            save_as=f"{ax}_xlsx_fb_main",
        ),
        _exec(
            "write_excel",
            {**common_xlsx, **blocks["comp"]},
            save_as=f"{ax}_xlsx_fb_comp",
        ),
        {
            "type": "print",
            "label": f"{axis}轴Excel表格已生成",
            "value": f"{axis} 轴已测数据已收尾写入 Excel（成功/失败/中止均保留已测数据）：{_t(f'{ax}_xlsx_fb_main.path')}",
        },
    ]
    return {
        "type": "test",
        "id": f"lead_comp_{ax}",
        "name": f"{axis} 轴丝杆导程精度补偿（复检 ≤{tolerance:g}mm）",
        "protocol": "carvera",
        "timeout_ms": 2400000,
        "retries": 0,
        "retry_ask": False,
        "on_fail": "continue",
        "charts": charts,
        "actions": actions,
        "cleanup_actions": cleanup_actions,
    }


def build_flow(product_model: str = "05-MA_A1S", station_code: str = "", tolerance: float = 0.02) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "name": SCRIPT_NAME,
        "product_model": product_model,
        "station_code": station_code,
        "variables": {},
        "subflows": {},
        "max_retests": 10,
        "steps": [build_axis_step(axis, tolerance) for axis in ("X", "Y", "Z")],
    }


def compile_for_db(db_path: str | Path, flow: dict[str, Any]) -> dict[str, Any]:
    from testsystem.compiler import compile_script

    conn = sqlite3.connect(str(db_path))
    try:
        comm_types = {row[0]: row[1] or row[0] for row in conn.execute("SELECT name, protocol FROM protocol_configs")}
        comm_configs: dict[str, dict[str, Any]] = {}
        for name, raw in conn.execute("SELECT name, config_json FROM protocol_configs"):
            try:
                comm_configs[name] = json.loads(raw)
            except (TypeError, ValueError):
                comm_configs[name] = {}
    finally:
        conn.close()
    return compile_script(flow, comm_types, comm_configs)


def write_json_script(compiled: dict[str, Any], path: str | Path = DEFAULT_JSON_OUT) -> str:
    out = Path(path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(out)


def update_database(
    db_path: str | Path = DEFAULT_DB,
    script_id: int = DEFAULT_SCRIPT_ID,
    *,
    create_new: bool = False,
    dry_run: bool = False,
    tolerance: float = 0.02,
    json_out: str | Path | None = DEFAULT_JSON_OUT,
) -> dict[str, Any]:
    from testsystem.compiler import lint_script
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master

    db_path = Path(db_path).resolve()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
    finally:
        conn.close()

    if create_new:
        product_model, station_code = "05-MA_A1S", ""
    elif row is not None:
        product_model = row["product_model"] or "05-MA_A1S"
        station_code = row["station_code"] or ""
    else:
        raise SystemExit(f"数据库 {db_path} 中不存在 scripts.id={script_id}")

    raw_def = json.loads(row["definition_json"]) if row is not None else None
    flow = build_flow(product_model, station_code, tolerance)
    compiled = compile_for_db(db_path, flow)
    warnings = lint_script(compiled)

    out_path = write_json_script(compiled, json_out) if json_out is not None else None
    info: dict[str, Any] = {
        "name": compiled["name"],
        "product_model": compiled["product_model"],
        "station_code": compiled.get("station_code", ""),
        "step_count": len(compiled.get("steps") or []),
        "steps": [s["name"] for s in compiled.get("steps") or []],
        "actions_per_step": [len(s.get("actions") or []) for s in compiled.get("steps") or []],
        "lint_warnings": warnings,
        "json_out": out_path,
        "dry_run": dry_run,
        "mode": "create" if create_new else "in-place",
    }
    if dry_run:
        return info

    db = Database(str(db_path))
    now = utc_now()
    with db.transaction() as connection:
        if create_new:
            cursor = connection.execute(
                "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, step_count, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, ?)",
                (
                    new_id("flow"), compiled["name"], compiled["product_model"], compiled.get("station_code", ""),
                    json_dumps(compiled), len(compiled.get("steps") or []), now, now,
                ),
            )
            target_id = int(cursor.lastrowid)
            info["script_id"] = target_id
        else:
            target_id = int(script_id)
            info["script_id"] = target_id
            info["old_version"] = int(row["version"])
            backup_dir = db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = now.replace(":", "").replace("-", "").replace(".", "")
            backup_path = backup_dir / f"script{target_id}-v{row['version']}-before-leadscrew-{stamp}.json"
            backup_path.write_text(
                json.dumps({
                    "id": target_id, "name": row["name"], "version": row["version"],
                    "backed_up_at": now, "definition": raw_def,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            info["backup"] = str(backup_path)
            connection.execute(
                "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
                "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
                (
                    compiled["name"], compiled["product_model"], str(compiled.get("station_code") or ""),
                    json_dumps(compiled), len(compiled.get("steps") or []), now, target_id,
                ),
            )
        try:
            hub_master.enqueue_flow(connection, target_id)
        except Exception as exc:  # noqa: BLE001
            info["hub_enqueue_note"] = str(exc)
    info["new_version"] = 1 if create_new else int(row["version"]) + 1
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="生成/更新独立脚本「Makera A1S 机型丝杆误差补偿」（最小二乘纯脚本版）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径（默认 src/data/testsystem.db）")
    parser.add_argument("--id", type=int, default=DEFAULT_SCRIPT_ID, help="要原地更新的独立脚本 id（默认 30）")
    parser.add_argument("--create", action="store_true", help="在库里新建一条脚本而不是更新 --id 对应脚本")
    parser.add_argument("--tolerance", type=float, default=0.02, help="复检最大误差判据 mm（默认 0.02）")
    parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT), help="导出的可导入 JSON 脚本路径")
    parser.add_argument("--no-json", action="store_true", help="不导出 JSON 文件")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并导出 JSON，不写数据库")
    args = parser.parse_args()
    info = update_database(
        args.db, args.id, create_new=args.create, dry_run=args.dry_run,
        tolerance=args.tolerance, json_out=None if args.no_json else args.json_out,
    )
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
