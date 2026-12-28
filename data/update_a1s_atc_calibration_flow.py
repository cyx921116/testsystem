# -*- coding: utf-8 -*-
"""完善「Makera A1S 校准标定（副本）」（scripts.id=22，原地更新并输出可导入 JSON）。

依据《MakeraA1S 测试流程卡  .xlsx》功能测试页、脚本 23 v16 的 v2 条件分支与高亮风格，以及当前项目前端
`promptFormat.ts` / `InteractionModal.vue` / `control_flow.py` 的实际能力：

1. 高亮精准提示语：
   - 使用 `**关键动作/读数项**`（暖黄底纹加粗）与 `[green]/[yellow]/[orange]/[red]` 颜色标签标出目标刀具、
     表针位置、判据与当前分支结论；标记互不嵌套（前端正则不支持嵌套解析）。
   - 主提示保持一句话可看懂，展开说明放 detail（同样支持高亮）。
2. 全流程主轴夹/松刀逻辑判断（v2 `condition` 节点按实时 `status` 的 `tool.number` 三分支）：
   - 已是目标刀 → 纯自动复核刀号与激光模式，免发 M490.2/M490.1、零弹窗；
   - 空刀 T-1 → 跳过空松刀 M490.2，只发 M490.1 夹刀并标记刀号；
   - 其它刀/模块 → 先提示退开百分表针（机床不动）→ 自动到间隙位 → 提示扶稳旧刀（机床不动）→ 退激光模式 +
     M490.2 松刀 → 提示换新刀 → M490.1 夹刀；全部自动回读刀号与 Idle 断言。
   刀序按全流程物理逻辑优化，减少换刀并避免长棒干涉：
     T1 钨钢棒（径向跳动）→ T3 加长棒（垂直度 X/Y + 自动对刀器回差，趁 T3 在主轴一次做完）
     → 空刀 T-1（6 向回差、X/Y 平行度、X/Y/Z 归零重复、丝杆听声、4/5 轴旋转、USB、手动对刀器、
        Anchor1 标定、ATC 刀架偏移回读、VCalStart 摄像头标定——全程不再装卸刀）
     → T0 有线探针（5 次精度、M376 直线度与复检、5×5 平整度）→ 收尾松刀转空刀。
3. 全篇 0 个 `confirm` 纯确认弹窗：人工只做数值打表/填误差（number）与必要的安全确认/目视判读（yes_no），
   其余全部由脚本自动发指令、自动等终态、自动断言判限。输入框本身即到位闸门（例如平方度、回差、平行度、
   归零重复直接先录读数再自动运动），不再在数字输入前重复插「点继续」。
4. 判超差前先恢复安全状态（停主轴抬 Z / Z 升回 / 退回起点 / 提示撤工装）；自动回读 Anchor1、ATC 刀架偏移、
   TLO、M376/M495 偏差；M376 数据按 `<SN后7位>直线度补偿.txt` 归档；DEFAULT 用 `config-default` 零弹窗自动保存。
5. 保留脚本 22 当前 `product_model` 与 `station_code`（当前本机为 05-MA_A1S / 002）。

用法：
    python data/update_a1s_atc_calibration_flow.py --dry-run   # 只编译并写 JSON，不改数据库
    python data/update_a1s_atc_calibration_flow.py             # 备份并原地更新库中 id=22，同时导出 JSON
    python data/update_a1s_atc_calibration_flow.py --json-out <输出.json>
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

VENV_PYTHON = r"D:\PythonPro\PythonPro-test\.venv\Scripts\python.exe"
if sys.executable.lower() != VENV_PYTHON.lower() and os.path.exists(VENV_PYTHON):
    result = subprocess.run([VENV_PYTHON, "-I", os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(result.returncode)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

from testsystem.utils import json_dumps, utc_now  # noqa: E402

import update_a1s_calibration_flow as cal  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402

SCRIPT_ID = 22
ATC_SOURCE_SCRIPT_ID = 23
ATC_SOURCE_NAME = "Makera A1S ATC机型整机功能初测"
TARGET_FLOW_NAME = "Makera A1S 校准标定（副本）"
DEFAULT_JSON_OUT = ROOT / f"{TARGET_FLOW_NAME}.json"

_t, _exec, _raw, _wf = ref._t, ref._exec, ref._raw, ref._wf
_a, _sleep, _p, _calc = ref._a, ref._sleep, ref._p, ref._calc
_ready, _end, _spindle_stopped, _m490 = ref._ready, ref._end, ref._spindle_stopped, ref._m490
_set_tool_checked = ref._set_tool_checked
_home_settle, _goto_settle, _move_machine = (
    cal._home_settle, cal._goto_settle, cal._move_machine,
)

_SHARED_FROM_ATC = ("mk1_precheck", "mk1_fw_upgrade", "mk1_home")
TOOL_PLAN_TEXT = (
    "全流程用刀规划：T1(径向跳动) → T3(垂直度+对刀器回差，长棒连用不重复装卸) → "
    "空刀T-1(6向回差/平行度/归零重复/丝杆听声/4·5轴/USB/手动对刀器/Anchor1/刀架偏移/摄像头标定) → "
    "T0(探针精度/M376/复检/平整度) → 收尾松空刀；每次按实时刀号自动判：已是目标刀免动作、空刀只夹不松、其它刀先松后夹"
)


def _input(variable: str, message: str, input_mode: str, lo: float, hi: float,
           unit: str | None = None, detail: str | None = None) -> dict:
    out: dict[str, Any] = {
        "type": "input", "variable": variable, "message": message,
        "input_mode": input_mode, "min": lo, "max": hi,
    }
    if unit:
        out["unit"] = unit
    if detail:
        out["detail"] = detail
    return out


def _num(variable: str, message: str, lo: float = -10, hi: float = 10, detail: str | None = None) -> dict:
    return _input(variable, message, "number", lo, hi, unit="mm", detail=detail)


def _yn_in(variable: str, message: str, detail: str | None = None) -> list[dict]:
    return [
        _input(variable, message, "yes_no", 0, 1, detail=detail),
        _a(variable, "equals", 1, message),
    ]


def _yn_tail(variable: str, message: str, detail: str | None = None) -> tuple[list[dict], dict]:
    """输入与断言分离：先执行收尾动作再判失败，适合结尾需回安全位的场景。"""
    act = _input(variable, message, "yes_no", 0, 1, detail=detail)
    return [act], _a(variable, "equals", 1, message)


def _test(sid: str, name: str, actions: list[dict], timeout_ms: int = 120000, on_fail: str = "stop",
          diagnostic_params: list[str] | None = None) -> dict:
    if len(actions) > 50:
        raise ValueError(f"测试节点 {sid} 动作数 {len(actions)} 超过 50 上限")
    step: dict[str, Any] = {
        "type": "test", "id": sid, "name": name, "protocol": "carvera",
        "timeout_ms": timeout_ms, "retries": 0, "on_fail": on_fail, "retry_ask": True,
        "actions": actions,
    }
    if diagnostic_params:
        step["diagnostic_params"] = diagnostic_params
    return step


def _cond(cid: str, name: str, actual: str, operator: str, expected: Any,
          then: list[dict], else_: list[dict] | None = None) -> dict:
    return {
        "type": "condition", "id": cid, "name": name, "on_fail": "stop",
        "condition": {"actual": actual, "operator": operator, "expected": expected},
        "then": then, "else": else_ or [],
    }


def _ensure_tool_nodes(tag: str, target: int, label: str, load_detail: str,
                      extra_print: str | None = None) -> list[dict]:
    """按实时刀号自动生成三分支：已是目标刀免动作 / 空刀只夹不松 / 其它刀先松后夹。"""
    det = f"{tag}_detect"
    st_save = f"{tag}_st"
    det_actions = [
        *_ready(det),
        *_spindle_stopped(f"{det}_sp0"),
        _exec("status", {"timeout_ms": 8000}, st_save),
        _p(f"当前刀号 T={_t(f'{st_save}.tool.number')}（-1=空刀），laser.mode={_t(f'{st_save}.laser.mode')}，目标 {label}（刀号 {target}）", "主轴带刀识别"),
        _a(f"{st_save}.tool.number", "exists", None, "未读到主轴当前刀号"),
    ]
    if extra_print:
        det_actions.append(_p(extra_print, "全流程主轴用刀规划"))
    det_actions += _end(det)

    det_step = _test(det, f"{label}：主轴带刀状态自动识别", det_actions, 90000, "stop")

    al = f"{tag}_al_st"
    already_step = _test(f"{tag}_already_t{target}", f"已是 {label}：免松刀免夹刀", [
        _exec("status", {"timeout_ms": 8000}, al),
        _a(f"{al}.tool.number", "equals", target, f"刀号复核应为 {target}"),
        _a(f"{al}.laser.mode", "equals", 0, "主轴非激光模式（laser.mode=0）"),
        _a(f"{al}.laser.test", "equals", 0, "激光测试位关闭（laser.test=0）"),
        _p(f"主轴当前已是目标刀 {label}（刀号={_t(f'{al}.tool.number')}），按全流程判断：不发 M490.2 松刀、不发 M490.1 夹刀，直接进入测量", "带刀处理结论"),
        *_end(f"{tag}_already_t{target}"),
    ], 60000, "stop")

    ep = f"{tag}_empty_in"
    empty_step = _test(f"{tag}_empty_clamp_t{target}", f"空刀装夹 {label}：只夹不松", [
        *_ready(f"{tag}_empty_clamp_t{target}"),
        *_spindle_stopped(f"{tag}_empty_sp0"),
        *_goto_settle("clearance", f"{tag}_empty_clear", 60000),
        *_yn_in(
            ep,
            f"[green]已判主轴空刀·免松刀[/green]\n**请装入 {label}** 插到底并托稳，装好后选【是】",
            detail=f"{load_detail}\n\n本分支由脚本自动判定当前为空刀（tool.number=-1），**跳过 M490.2 松刀**，点【是】后直接发 [yellow]M490.1 拉刀夹紧[/yellow]。",
        ),
        *_m490("M490.1", f"{tag}_ec_clamp", "M490.1 夹刀"),
        *_set_tool_checked(target, f"{tag}_ec_tool"),
        _a(f"{tag}_ec_tool.laser.mode", "equals", 0, "夹刀后激光模式应为 0"),
        *_end(f"{tag}_empty_clamp_t{target}"),
    ], 300000, "stop")

    sw = f"{tag}_sw"
    switch_step = _test(f"{tag}_switch_clamp_t{target}", f"带非目标刀：自动先松后夹换 {label}", [
        *_ready(f"{tag}_switch_clamp_t{target}"),
        *_spindle_stopped(f"{tag}_sw_sp0"),
        *_yn_in(
            f"{sw}_clear_gauge",
            "**请先移开百分表压针、双手离开主轴**，移好后选【是】",
            detail="机床马上要移动到换刀间隙位，为避免表针打弯或碰手，先确认百分表针已脱离主轴、手已离开后再选【是】。",
        ),
        *_goto_settle("clearance", f"{sw}_clear", 60000),
        *_yn_in(
            f"{sw}_hold_old",
            f"[orange]主轴带非目标刀[/orange] **请用手扶稳旧刀/模块**，扶稳后选【是】松刀",
            detail=f"脚本识别到当前刀号既不是目标 {label} 也不是空刀。机床已停在间隙位且不再移动，请扶稳旧刀防松脱掉落，选【是】后自动退激光模式并发 [yellow]M490.2 松刀[/yellow]。",
        ),
        _exec("laser_exit", {"timeout_ms": 8000}),
        _wf("laser.mode", "equals", 0, timeout_ms=8000, save_as=f"{sw}_laser_off"),
        _a(f"{sw}_laser_off.laser.mode", "equals", 0, "松刀前激光模式必须退出（laser.mode=0）"),
        *_m490("M490.2", f"{sw}_loose", "M490.2 松刀"),
        *_set_tool_checked(-1, f"{sw}_empty"),
        *_yn_in(
            f"{sw}_swap_in",
            f"[yellow]松刀完成[/yellow] **取下旧刀、装入 {label}** 托稳后选【是】",
            detail=f"{load_detail}\n\n选【是】后脚本自动发 [yellow]M490.1 拉刀夹紧[/yellow] 并标记刀号 T{target}。",
        ),
        *_m490("M490.1", f"{sw}_clamp", "M490.1 夹刀"),
        *_set_tool_checked(target, f"{sw}_tool"),
        _a(f"{sw}_tool.laser.mode", "equals", 0, "夹刀后激光模式应为 0"),
        *_end(f"{tag}_switch_clamp_t{target}"),
    ], 360000, "stop")

    return [
        det_step,
        _cond(
            f"{tag}_cond_is_target", f"刀号是否已是 T{target} 判断",
            f"{st_save}.tool.number", "equals", target,
            [already_step],
            [
                _cond(
                    f"{tag}_cond_is_empty", f"主轴是否空刀 T-1 判断",
                    f"{st_save}.tool.number", "equals", -1,
                    [empty_step], [switch_step],
                ),
            ],
        ),
    ]


def _ensure_empty_nodes(tag: str, item_name: str) -> list[dict]:
    """按实时刀号自动判断是否需要松刀转空刀：已空刀免动作，非空刀先松后取。"""
    det = f"{tag}_detect"
    st_save = f"{tag}_st"
    det_step = _test(det, f"{item_name}：主轴空刀自动检测", [
        *_ready(det),
        *_spindle_stopped(f"{det}_sp0"),
        _exec("status", {"timeout_ms": 8000}, st_save),
        _p(f"当前刀号 T={_t(f'{st_save}.tool.number')}（-1 表示已是空刀，免发松刀）", "空刀状态识别"),
        _a(f"{st_save}.tool.number", "exists", None, "未读到主轴当前刀号"),
        *_end(det),
    ], 90000, "stop")

    already_step = _test(f"{tag}_already_empty", f"{item_name}：已是空刀免松刀", [
        _exec("status", {"timeout_ms": 8000}, f"{tag}_ae_st"),
        _a(f"{tag}_ae_st.tool.number", "equals", -1, "当前刀号应为 -1（空刀）"),
        _p("主轴已是空刀（刀号=-1）：跳过 M490.2 松刀与取刀提示，直接进入后续测试", "空刀核验结论"),
        *_end(f"{tag}_already_empty"),
    ], 60000, "stop")

    sid = f"{tag}_do_loose"
    loose_step = _test(sid, f"{item_name}：自动松刀并取下刀具", [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_clear_gauge",
            "**请先将百分表针退离主轴、双手离开运动区**，完成后选【是】",
            detail="检测到主轴带有刀具需要松刀。接下来机床会移动到间隙位，请先确认表针已退开且手已离开。",
        ),
        *_goto_settle("clearance", f"{sid}_clear", 60000),
        _exec("laser_exit", {"timeout_ms": 8000}),
        _wf("laser.mode", "equals", 0, timeout_ms=8000, save_as=f"{sid}_laser_off"),
        _a(f"{sid}_laser_off.laser.mode", "equals", 0, "松刀前激光模式必须为 0"),
        *_yn_in(
            f"{sid}_hold",
            "[orange]主轴当前非空刀[/orange] **请用手扶稳待松刀具**，扶稳后选【是】松刀",
            detail="机床已停在间隙位不再移动。扶稳刀具下端防松脱掉落，选【是】后自动执行 M490.2 松刀并标记刀号 -1。",
        ),
        *_m490("M490.2", f"{sid}_m490", "M490.2 松刀"),
        *_set_tool_checked(-1, f"{sid}_empty"),
        *_yn_in(
            f"{sid}_removed",
            "**请取下松开的刀具收好**，确认夹头已空后选【是】",
            detail="旧刀已松开并标记空刀 T-1，把刀具从夹头中完全取出收好、确认夹头内无遗留套环后再选【是】。",
        ),
        *_end(sid),
    ], 300000, "stop")

    return [
        det_step,
        _cond(
            f"{tag}_cond_is_empty", f"主轴是否已是空刀 T-1（{item_name}）",
            f"{st_save}.tool.number", "equals", -1,
            [already_step], [loose_step],
        ),
    ]


def _spindle_runout_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0_pre"),
        *_home_settle(f"{sid}_home", 120000),
        _exec("move", {"axis": "Z", "distance": -40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_down"),
        _a("runout_down.state", "equals", "Idle", "Z 下降 40mm 后应回 Idle"),
        _exec("spindle_speed", {
            "rpm": 200, "expected": [150, 280], "tolerance": 40, "samples": 3, "poll_ms": 300, "timeout_ms": 20000,
        }, "sp_run"),
        _a("sp_run.rpm", "between", [150, 280], "主轴 200 转稳定转速应在 150~280 rpm"),
        _a("sp_run.state", "equals", "Idle", "200 转运转时设备状态应为 Idle"),
        _p(_t("sp_run.rpm"), "主轴实测转速（rpm）"),
        _num(
            "meas_runout",
            "[yellow]主轴正以 200 转运转[/yellow] **表针轻压 T1 外圆**，输入**跳动差值** (mm)",
            0, 0.5,
            "读百分表径向最大与最小读数的差值输入（判据 ≤0.02mm，2 丝内）。提交后脚本自动停主轴、抬 Z 升回 40mm，再判合格。",
        ),
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=15000, save_as="sp_run_stop"),
        _a("sp_run_stop.spindle.current", "lte", 50, "关闭主轴后转速应降到 50 rpm 以下"),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_up"),
        _a("runout_up.state", "equals", "Idle", "停主轴后 Z 上升 40mm 应回 Idle"),
        _p(f"主轴径向跳动录入值：{_t('meas_runout')} mm（判据 ≤0.02mm）", "主轴径向跳动结果"),
        *_end(sid),
        _a("meas_runout", "between", [0, 0.02], "主轴径向跳动应 ≤0.02 mm（2 丝）"),
    ]


def _squareness_actions(sid: str, v_top: str, v_bot: str, v_diff: str, direction: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _num(
            v_top,
            f"[green]{direction}[/green] **表针压 T3 加长棒外圆对好位置**，输入**上端读数** (mm)",
            -20, 20,
            f"百分表固定块不拆，表针按「{direction}」预压对准加长棒 T3（正负号均可填）。提交后脚本自动按 G91G1Z-50F200 下移 50mm。",
        ),
        _exec("move", {"axis": "Z", "distance": -50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zdown"),
        _a(f"{sid}_zdown.state", "equals", "Idle", "Z 下移 50mm（F200）后应回 Idle"),
        _num(v_bot, f"[green]{direction}[/green] **Z 已下移 50mm**，输入**下端读数** (mm)", -20, 20,
             "录完提交后脚本自动把 Z 升回 50mm 再计算差值判 ≤0.2mm。"),
        _calc(v_diff, f"abs({_t(v_bot)} - {_t(v_top)})"),
        _exec("move", {"axis": "Z", "distance": 50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zup"),
        _a(f"{sid}_zup.state", "equals", "Idle", "Z 上升 50mm 恢复后应回 Idle"),
        _p(f"{direction}：上端 {_t(v_top)}，下端 {_t(v_bot)}，差值 {_t(v_diff)} mm（≤0.2mm）", f"Z 垂直度（{direction}）"),
        *_end(sid),
        _a(v_diff, "between", [0, 0.2], f"Z 轴{direction}垂直度 50mm 内应 ≤0.2 mm"),
    ]


def _calib_repeat_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _exec("status", {}, "cal_pre_st"),
        _a("cal_pre_st.tool.number", "between", [1, 99], "Calibrate 需主轴装有钨钢棒（当前应为 T3），不能为空刀或激光刀号"),
        *_yn_in(
            "judge_calib_gauge_clear",
            "**移开垂直度百分表避让对刀路径**，确认对刀器清洁后选【是】",
            detail="主轴当前沿用垂直度用的 [yellow]加长棒 T3[/yellow]（本步与垂直度连用，避免二次装卸长棒）。请把百分表/磁座移出对刀移动区域、确认自动对刀器顶面清洁后选【是】，脚本自动 HOME 并连做 2 次 Calibrate。",
        ),
        *_home_settle("calrep_home", 120000),
        _exec("calibrate_tool", {"timeout_ms": 120000}),
        _exec("status", {}, "cal1"),
        _a("cal1.state", "equals", "Idle", "第 1 次 Calibrate 后应为 Idle"),
        _a("cal1.tool.tlo", "exists", None, "第 1 次 Calibrate 未回读 TLO"),
        _p(_t("cal1.tool.tlo"), "第 1 次 TLO（mm）"),
        _exec("calibrate_tool", {"timeout_ms": 120000}),
        _exec("status", {}, "cal2"),
        _a("cal2.state", "equals", "Idle", "第 2 次 Calibrate 后应为 Idle"),
        _a("cal2.tool.tlo", "exists", None, "第 2 次 Calibrate 未回读 TLO"),
        _p(_t("cal2.tool.tlo"), "第 2 次 TLO（mm）"),
        _calc("meas_calib_range", f"abs(({_t('cal1.tool.tlo')}) - ({_t('cal2.tool.tlo')}))"),
        _p(f"两次 TLO 差值（自动对刀器回差）：{_t('meas_calib_range')} mm（≤0.015mm）", "对刀器回差"),
        *_end(sid),
        _a("meas_calib_range", "between", [0, 0.015], "两次 Calibrate 回差应 ≤0.015 mm（1.5 丝）"),
    ]


def _backlash_actions(sid: str, axis: str, first_dist: float, start_mm: float, v_before: str, v_after: str) -> list[dict]:
    v_abs = f"{v_after}_abs"
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *(_move_machine("Z", -10, f"{sid}_zlift", feed=300) if axis in {"X", "Y"} else []),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=300, tolerance=0.05),
        _num(
            v_before,
            f"**{axis} 已到安全起点（{start_mm:g}mm）** 压表对基准，输入**起始读数** (mm)",
            -5, 5,
            f"表针预压对准 {axis} 轴基准面（正负号均可填，脚本用两次读数相减，无需手动调零），行程 ±{abs(first_dist):g}mm 确认无干涉后提交。",
        ),
        _exec("move", {"axis": axis, "distance": first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}),
        _exec("move", {"axis": axis, "distance": -first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_idle"),
        _num(v_after, f"**{axis} 已返回起点** 输入**回程表读数** (mm)", -5, 5, "提交后脚本自动算 |回程−起始| 并判 ≤0.015mm。"),
        _calc(v_abs, f"abs(({_t(v_after)}) - ({_t(v_before)}))"),
        _p(f"{axis} 起始/回程读数 {_t(v_before)} / {_t(v_after)} mm，回差 {_t(v_abs)} mm（≤0.015mm）", f"{axis} 移动回差"),
        *_end(sid),
        _a(v_abs, "between", [0, 0.015], f"{axis} 轴移动回差应 ≤0.015 mm（1.5 丝）"),
    ]


def _parallel_actions(sid: str, axis: str, start_mm: float, dist: float,
                      v_start: str, v_end: str, v_diff: str) -> list[dict]:
    span_label = f"{abs(dist):g}mm"
    after = _move_machine("Z", -15, f"{sid}_zsafe_after", feed=400, tolerance=0.2) if axis == "Y" else []
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=600, tolerance=0.2),
        _num(v_start, f"**{axis} 已到测量起点（{start_mm:g}mm）** 压表铝台面，输入**起点读数** (mm)", -20, 20,
             f"百分表压在台面铝板有效测量面上，确认 {span_label} 行程避开螺丝孔与台边台阶。提交后脚本自动走 {dist:g}mm（F1000）。"),
        _exec("move", {"axis": axis, "distance": dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}),
        _num(v_end, f"**{axis} 已走完 {dist:g}mm** 输入**终点表读数** (mm)", -20, 20, "提交后脚本自动退回起点并判平行度 ≤0.2mm。"),
        _exec("move", {"axis": axis, "distance": -dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_back_idle"),
        _calc(v_diff, f"abs({_t(v_end)} - {_t(v_start)})"),
        _p(f"{axis} 平行度起止读数 {_t(v_start)} / {_t(v_end)}，差值 {_t(v_diff)} mm（{span_label} 内 ≤0.2mm）", f"{axis} 平行度"),
        *after,
        *_end(sid),
        _a(v_diff, "between", [0, 0.2], f"{axis} 轴与台面平行度 {span_label} 内应 ≤0.2 mm"),
    ]


def _home_repeat_actions(sid: str, axis: str, v1: str, v2: str, vdiff: str, detail: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_home_settle(f"{sid}_h1", 120000),
        _num(
            v1,
            f"**{axis} 第 1 次归零已到位** 对准基准压表，输入**表读数 1** (mm)",
            -10, 10,
            detail + f"\n\n第 1 次归零已停稳，可安全装表/预压；预压量请预留第 2 次回零脱离开关的行程，脚本自动算 |读数2−读数1|。",
        ),
        *_home_settle(f"{sid}_h2", 120000),
        _num(v2, f"**{axis} 第 2 次归零已到位** 输入**表读数 2** (mm)", -10, 10,
             "正负号直接填；提交后自动计算两次归零差值判 ≤0.015mm（1.5 丝）。"),
        _calc(vdiff, f"abs(({_t(v2)}) - ({_t(v1)}))"),
        _p(f"{axis} 两次归零读数 {_t(v1)} / {_t(v2)} mm，差值 {_t(vdiff)} mm（≤0.015mm）", f"{axis} 归零重复精度"),
        *_end(sid),
        _a(vdiff, "between", [0, 0.015], f"{axis} 轴两次归零差值应 ≤0.015 mm（1.5 丝）"),
    ]


def _screw_noise_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_ready_in",
            "**百分表针已退离接触、往返区域无障碍**，选【是】开始自动往返",
            detail="脚本将自动驱动 X/Y 各 50mm、Z 40mm 往返各 2 次供听声，运动结束后请选择是否有异响。",
        ),
        *_move_machine("X", -30, "screw_x0", feed=800, tolerance=0.3),
    ]
    for i in (1, 2):
        actions += [
            _exec("move", {"axis": "X", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
            _exec("move", {"axis": "X", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"screw_x_end{i}"),
        ]
    actions += _move_machine("Y", -30, "screw_y0", feed=800, tolerance=0.3)
    for i in (1, 2):
        actions += [
            _exec("move", {"axis": "Y", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
            _exec("move", {"axis": "Y", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"screw_y_end{i}"),
        ]
    actions += [
        *_move_machine("Z", -25, "screw_z0", feed=400, tolerance=0.2),
        _exec("move", {"axis": "Z", "distance": -40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}, "screw_z_end"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as="screw_move_idle"),
        *_yn_in("judge_screw_noise", "自动往返听声完成：**丝杆是否无异响、运行平稳**？"),
        *_end(sid),
    ]
    return actions


def _manual_calib_signal_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", -50, f"{sid}_zm", feed=300, tolerance=0.2),
        *_move_machine("X", -150, f"{sid}_xm", feed=600, tolerance=0.3),
        *_move_machine("Y", -106, f"{sid}_ym", feed=600, tolerance=0.3),
        *_yn_in(
            f"{sid}_attached",
            "**手动对刀器磁座已吸附在主轴夹头上侧并接好线**？吸稳后选【是】",
            detail="点【是】后 30 秒内自动进入信号监测：请手动按压触头一次再松开，中途无需任何弹窗，脚本自动判基线、触发保持与松开复位。",
        ),
        _exec("signal_check", {
            "path": "probe.calib", "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150, "label": "手动对刀器",
        }, "sig_mc"),
        _p("${sig_mc.summary}", "手动对刀器信号自动判定"),
        _a("sig_mc.ok", "truthy", "手动对刀器信号未通过：请查看上方判定原因（不触发/抖动/未复位）后重测"),
        *_end(sid),
    ]


def _anchor_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "anc_old_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "anc_old_y"),
        _p(f"标定前 anchor1_x={_t('anc_old_x')}，anchor1_y={_t('anc_old_y')}", "Anchor1 标定前值"),
        *_yn_in(
            f"{sid}_done",
            "[green]Anchor1 标定[/green] **请用手动对刀器标定、点 Apply 并重启机器**，重连归零后选【是】",
            detail="在控制软件高级配置中用手动对刀器标定锚点 1（coordinate.anchor1_x / coordinate.anchor1_y），点 Apply 生效并重启机器，待自动归零完成且本系统重连后选【是】。脚本自动回读记录并验证回 Anchor1 位置，无需手抄坐标。",
        ),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as=f"{sid}_boot_idle"),
        _a(f"{sid}_boot_idle.state", "equals", "Idle", "重启归零后设备应回 Idle"),
        _exec("wait_motion", {"timeout_ms": 60000, "settle_ms": 500, "poll_ms": 100}, f"{sid}_boot_mv"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "anc_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "anc_y"),
        _p(f"锚点 1-X = {_t('anc_x')} mm，锚点 1-Y = {_t('anc_y')} mm", "锚点 1-X / 锚点 1-Y（重启后自动回读）"),
        _a("anc_x", "between", [-302, 0], "锚点 1-X 机械坐标应在 -302~0 mm 行程内"),
        _a("anc_y", "between", [-212, 0], "锚点 1-Y 机械坐标应在 -212~0 mm 行程内"),
        _exec("set_work_origin", {"x": _t("anc_x"), "y": _t("anc_y")}),
        *_goto_settle("anchor1", f"{sid}_goto_anc", 90000),
        _exec("status", {}, f"{sid}_pos"),
        _calc(f"{sid}_dx", f"abs(({_t(f'{sid}_pos.mpos.0')}) - ({_t('anc_x')}))"),
        _calc(f"{sid}_dy", f"abs(({_t(f'{sid}_pos.mpos.1')}) - ({_t('anc_y')}))"),
        _a(f"{sid}_dx", "lte", 2, "回 Anchor1 的 X 机械坐标与标定值偏差应 <2mm"),
        _a(f"{sid}_dy", "lte", 2, "回 Anchor1 的 Y 机械坐标与标定值偏差应 <2mm"),
        *_goto_settle("clearance", f"{sid}_back_clear", 60000),
        *_end(sid),
    ]


def _atc_toolrack_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _exec("config_get", {"key": "coordinate.toolrack_offset_x"}, "tr_x"),
        _exec("config_get", {"key": "coordinate.toolrack_offset_y"}, "tr_y"),
        _exec("config_get", {"key": "coordinate.toolrack_z"}, "tr_z"),
        _p(f"ATC刀架偏移：X={_t('tr_x')} mm，Y={_t('tr_y')} mm，Z={_t('tr_z')} mm", "ATC刀架偏移 X / Y / Z"),
        _a("tr_x", "between", [-302, 302], "刀架偏移 X（coordinate.toolrack_offset_x）应能正常回读且在合理行程内"),
        _a("tr_y", "between", [-212, 300], "刀架偏移 Y（coordinate.toolrack_offset_y）应能正常回读且在合理范围内"),
        _a("tr_z", "between", [-121, 0], "刀架 Z（coordinate.toolrack_z）机械坐标应在 -121~0 mm 行程内"),
        *_end(sid),
    ]


def _camera_calib_from_atc(base_step: dict) -> dict:
    """取脚本 23 的 VCalStart 自动标定步骤：唯一 confirm 换成带高亮的 yes_no 输入，并加空刀自动核验。"""
    step = copy.deepcopy(base_step)
    actions: list[dict] = []
    for a in step["actions"]:
        if a.get("type") == "confirm":
            actions += _yn_in(
                "judge_vcal_ready",
                "[green]摄像头标定[/green] **取下夹头手动对刀器，标定板用销钉固定在锚点 1**，完成后选【是】",
                detail="请清理台面（无图卡/杂物），用手动对刀器标定完成后已把夹头上的对刀器取下；再用销钉把标定板固定在 [yellow]锚点 1[/yellow]，确保标定板**平整、水平**且**不遮挡摄像头**。选【是】后脚本自动判 cover=1 与主轴空刀，执行 VCalStart 并等 VCAL succeeded，无需再点确认。",
            )
            continue
        actions.append(a)
        if a.get("save_as") == "vcal_fresh_st":
            actions.append(_a("vcal_fresh_st.tool.number", "equals", -1,
                              "摄像头标定前主轴必须为空刀 T-1（防止刀具碰撞标定板）"))
    step.update({"actions": actions, "retries": 0, "retry_ask": True})
    step.pop("disabled", None)
    return step


def _probe_repeat_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_clear",
            "**取下台面标定板、清洁自动对刀器并确认探针接线**，完成后选【是】",
            detail="有线探针 T0 已装夹；本项测完后紧接 M376 直线度，这里一并把锚点 1 上的标定板取下收好。确认对刀移动路径无障碍后选【是】，脚本自动执行 HOME → 基准 Calibrate → 设 Z=0 → 连续 5 次 Calibrate 并自动算极差判 ≤0.02mm。",
        ),
        *_home_settle(f"{sid}_home", 120000),
        _exec("calibrate_tool", {"timeout_ms": 120000}),
        _exec("status", {}, f"{sid}_base"),
        _a(f"{sid}_base.state", "equals", "Idle", "基准 Calibrate 后应回 Idle"),
        _a(f"{sid}_base.tool.tlo", "exists", None, "基准 Calibrate 未回读到有效 TLO"),
        _p(_t(f"{sid}_base.tool.tlo"), "基准 Calibrate TLO"),
        _exec("set_work_position", {"axis": "Z", "value": 0}),
        _sleep(300),
        _wf("wpos.2", "between", [-0.1, 0.1], timeout_ms=8000, save_as=f"{sid}_z0"),
        _a(f"{sid}_z0.wpos.2", "between", [-0.1, 0.1], "设置 Z=0 后 Z 工作坐标应为 0"),
    ]
    refs = []
    for i in range(1, 6):
        tag = f"{sid}_p{i}"
        actions += [
            _exec("calibrate_tool", {"timeout_ms": 120000}),
            _exec("status", {}, tag),
            _a(f"{tag}.state", "equals", "Idle", f"第 {i} 次 Calibrate 后应回 Idle"),
            _a(f"{tag}.tool.tlo", "exists", None, f"第 {i} 次 Calibrate 未回读 TLO"),
            _p(_t(f"{tag}.tool.tlo"), f"第 {i} 次 TLO（mm）"),
        ]
        refs.append(_t(f"{tag}.tool.tlo"))
    actions += [
        _calc("meas_probe5_range", f"max({', '.join(refs)}) - min({', '.join(refs)})"),
        _p(f"5 次 TLO 极差：{_t('meas_probe5_range')} mm（判据 ≤0.02mm）", "有线探针精度极差"),
        *_end(sid),
        _a("meas_probe5_range", "between", [0, 0.02], "有线探针 5 次 Calibrate TLO 极差应 ≤0.02 mm（2 丝）"),
    ]
    return actions


def _straightness_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_home_settle(f"{sid}_home", 120000),
        *_set_tool_checked(0, f"{sid}_tool"),
        *_move_machine("Z", -5, f"{sid}_zsafe", feed=300, tolerance=0.2),
        *_move_machine("X", -150, f"{sid}_xover", feed=600, tolerance=0.3),
        *_move_machine("Y", -120, f"{sid}_yover", feed=600, tolerance=0.3),
        *_yn_in(
            f"{sid}_ready_in",
            "[yellow]M376 直线度校准[/yellow] **台面板两端放同厚量块、上架大理石尺**，架好后选【是】",
            detail="核对：① 台面铝板已清理；② 台面板左右两端避开螺丝孔放两个同厚度量块，精度面朝上；③ 上放精度面朝上的大理石直尺（靠 Y 中心、位于探针测量路径下，当前主轴已在 X≈-150, Y≈-120, Z≈-5 上方，确认探针与大理石间隙安全）；④ T0 探针信号线接好。选【是】后自动下发裸 M376 补偿并保存 <SN后7位>直线度补偿.txt。",
        ),
        _raw("M376", timeout_ms=600000, save_as="m376", include_info=True),
        _p(_t("m376"), "M376 执行完整回显"),
        _a("m376", "contains", "succeed", "M376 应报告 succeed（未成功时协议层会直接报错）"),
        {
            "type": "extract", "source": "${m376}",
            "pattern": r"Max deviation between highest and lowest:\s*([0-9]+(?:\.[0-9]+)?)",
            "variable": "meas_m376_dev", "value_type": "number",
        },
        _p(f"M376 Max deviation：{_t('meas_m376_dev')} mm（判据 ≤0.2mm）", "M376 最大偏差"),
        {
            "type": "extract", "source": "${m376}",
            "pattern": r"(?s)(M376 Total Points:.*?)(?:\r?\nok\s*)?$",
            "variable": "m376_total_block", "group": 1, "value_type": "text",
        },
        {
            "type": "extract", "source": "${sn}",
            "pattern": r"(\d{7})\s*$", "variable": "m376_sn7", "group": 1,
            "value_type": "text", "default": "unknown",
        },
        _exec("write_local_file", {
            "path": f"{_t('m376_sn7')}/{_t('m376_sn7')}直线度补偿.txt",
            "content": _t("m376_total_block"),
        }, "m376_archive_file"),
        _exec("write_local_file", {
            "path": f"{_t('m376_sn7')}直线度补偿.txt", "content": _t("m376_total_block"),
        }, "m376_latest_file"),
        _p(f"已自动保存：{_t('m376_archive_file.path')}", "直线度补偿数据文件路径"),
        _p(_t("m376_total_block"), "M376 Total Points 归档内容"),
        _a("m376_archive_file.path", "exists", None, "直线度补偿归档文件未生成"),
        *_goto_settle("clearance", f"{sid}_end_clear", 60000),
        *_end(sid),
        _a("meas_m376_dev", "between", [0, 0.2], "M376 最大偏差应 ≤0.2 mm"),
    ]


def _x_recheck_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_gauge_on",
            "**百分表装在 Z 托板、表针预压大理石上表面** 后选【是】开始复检往返",
            detail="无需移动 Z 高度。选【是】后脚本自动驱动 X 在机械坐标 -30→-270→-30mm 往返一次（F1000），请盯表记录全程最大值减最小值的差值。",
        ),
        *_move_machine("X", -30, f"{sid}_xa", feed=600, tolerance=0.3),
        _exec("move", {"axis": "X", "distance": -240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xout"),
        _exec("move", {"axis": "X", "distance": 240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xback"),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as=f"{sid}_idle"),
        _num("meas_x_recheck", "**X 往返复检已完成** 输入全程**最大跳动差值** (mm，≤0.03)", 0, 1,
             "填往返全程百分表最大值减最小值的差值。"),
        _p(f"X 直线度补偿后复检跳动：{_t('meas_x_recheck')} mm（判据 ≤0.03mm）", "X 直线度复检"),
        *_end(sid),
        _a("meas_x_recheck", "between", [0, 0.03], "X 轴直线度补偿后复检跳动应 ≤0.03 mm"),
    ]


def _flatness_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_set_tool_checked(0, f"{sid}_tool"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        *_yn_in(
            f"{sid}_ready_in",
            "[yellow]AutoLevel 平整度[/yellow] **取走直尺量块与百分表、铺好密度板**，完成后选【是】",
            detail="请确保台面整洁无物并安装密度板，有线探针 T0 保持装夹接好线（已自动抬 Z 到间隙位）。选【是】后脚本自动把原点设在 [green]Anchor1 相对 (-8,-8)[/green] 并做 5×5 AutoLevel，自动判最大偏差 ≤0.2mm。",
        ),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "flat_anc_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "flat_anc_y"),
        _calc("flat_ox", f"{_t('flat_anc_x')} - 8"),
        _calc("flat_oy", f"{_t('flat_anc_y')} - 8"),
        _exec("set_work_origin", {"x": _t("flat_ox"), "y": _t("flat_oy")}),
        _calc("m495_x", f"round(-280 - ({_t('flat_ox')}))"),
        _calc("m495_y", f"round(-195 - ({_t('flat_oy')}))"),
        _p(f"工作原点机械坐标=({_t('flat_ox')}, {_t('flat_oy')})（Anchor1-8,-8），25 点落机械 X≈-280~-30、Y≈-195~-70", "调平网格参数"),
        _raw(f"M495 X{_t('m495_x')}Y{_t('m495_y')}O0F0A250B125I5J5H5",
             timeout_ms=300000, save_as="m495", include_info=True),
        _p(_t("m495"), "M495 自动调平完整回显"),
        _a("m495", "contains", "Auto leveling", "M495 未进入 Auto leveling 脚本（请确认已回零、刀号 T0）"),
        _a("m495", "contains", "Max deviation between highest and lowest:", "AutoLevel 未返回最大偏差"),
        _a("m495", "not_contains", "Finding bed failed", "AutoLevel 寻面失败（Finding bed failed），检查探针高度/信号与密度板"),
        _a("m495", "not_contains", "Need at least", "AutoLevel 网格参数未满足固件要求"),
        {
            "type": "extract", "source": "${m495}",
            "pattern": r"Max deviation between highest and lowest:\s*([0-9]+(?:\.[0-9]+)?)",
            "variable": "meas_flat_dev", "value_type": "number",
        },
        _p(f"台面最大偏差：{_t('meas_flat_dev')} mm（判据 ≤0.2mm）", "台面平整度最大偏差"),
        *_goto_settle("clearance", f"{sid}_post_clear", 60000),
        *_end(sid),
        _a("meas_flat_dev", "between", [0, 0.2], "台面 AutoLevel 5×5 最大偏差应 ≤0.2 mm"),
    ]


def _motor_block_actions(sid: str, axis: str, start_z: float, start_axis: float | None,
                         cmd: str, halt_pattern: str, dir_label: str, code_hint: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", start_z, f"{sid}_zpos", feed=300, tolerance=0.2),
    ]
    if start_axis is not None:
        actions += _move_machine(axis, start_axis, f"{sid}_axis_pos", feed=500, tolerance=0.2)
    actions += [
        *_yn_in(
            f"{sid}_placed",
            f"[orange]{axis} 轴{dir_label}阻挡测试[/orange] **工装已固定在运动前方 5~20mm 处**？装好后选【是】",
            detail=f"在 {axis} 轴{dir_label}运动前方约 5~20mm 处固定阻挡工装（预期 {code_hint}；勿卡在硬限位开关外侧，不要用 T0 探针针尖硬顶金属块）。选【是】后自动下发低速 {cmd}，触发即停。",
        ),
        {"type": "send", "data": cmd, "encoding": "text"},
        _wf("state", "equals", "Alarm", timeout_ms=20000, poll_ms=100, save_as=f"{sid}_alarm"),
        _a(f"{sid}_alarm.state", "equals", "Alarm", f"{axis}{dir_label}阻挡后应进入 Alarm"),
        _a(f"{sid}_alarm.halt_reason", "regex", halt_pattern,
           f"阻挡停机码不符（期望 {halt_pattern}，排除软限位 10）"),
        _a(f"{sid}_alarm.spindle.current", "lte", 50, "阻挡报警后主轴转速应低于 50 rpm"),
        _exec("diagnose", {}, f"{sid}_dg"),
        _a(f"{sid}_dg.estop", "equals", 0, "阻挡报警时急停引脚应为未触发（estop=0）"),
        _p(f"state={_t(f'{sid}_alarm.state')}，H={_t(f'{sid}_alarm.halt_reason')}，主轴={_t(f'{sid}_alarm.spindle.current')} rpm", f"{axis}{dir_label} 阻挡报警实测"),
        *_yn_in(
            f"{sid}_removed",
            "[green]阻挡报警已自动确认[/green] **阻挡工装已撤除、恢复路径无障碍**？撤好后选【是】",
            detail="选【是】后脚本自动 reset（等 3s 延迟重启）并重新 HOME 回零，无需再点其它确认。",
        ),
        _exec("reset", {"timeout_ms": 15000}),
        _sleep(4500),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as=f"{sid}_reboot_idle"),
        _a(f"{sid}_reboot_idle.state", "equals", "Idle", "reset 重启后应恢复通讯并回 Idle"),
        *_home_settle(f"{sid}_rehome", 120000),
        *_end(sid),
    ]
    return actions


def _leadscrew_comp_actions(sid: str) -> list[dict]:
    in_lead, a_lead_off = _yn_tail(
        f"{sid}_off",
        "**三轴补偿测试工装已全部拆下并清理台面**？拆完后选【是】判结果",
    )
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_comp_done",
            "**已装精度工装完成三轴丝杆误差测试并写入补偿值**？完成后选【是】",
            detail="按精度补偿测试工装说明分别安装 X、Y、Z 工装，测出丝杆误差并计算、写入补偿值；完成后选【是】依次录入补偿后各轴总行程最大误差。",
        ),
        _num("meas_lead_x", "**补偿后总行程误差** 输入 [green]X 轴数值[/green]（判据 ≤0.02mm）", 0, 1),
        _num("meas_lead_y", "**补偿后总行程误差** 输入 [green]Y 轴数值[/green]（判据 ≤0.02mm）", 0, 1),
        _num("meas_lead_z", "**补偿后总行程误差** 输入 [green]Z 轴数值[/green]（判据 ≤0.02mm）", 0, 1),
        _p(f"补偿后总行程误差 X={_t('meas_lead_x')}，Y={_t('meas_lead_y')}，Z={_t('meas_lead_z')} mm（判据 ≤0.02mm）", "丝杆精度补偿后误差"),
        *in_lead,
        *_end(sid),
        _a("meas_lead_x", "between", [0, 0.02], "补偿后 X 轴总行程误差应 ≤0.02 mm"),
        _a("meas_lead_y", "between", [0, 0.02], "补偿后 Y 轴总行程误差应 ≤0.02 mm"),
        _a("meas_lead_z", "between", [0, 0.02], "补偿后 Z 轴总行程误差应 ≤0.02 mm"),
        a_lead_off,
    ]


def _factory_defaults_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _p("开始零弹窗自动保存当前标定配置为出厂默认值（config-default）", "保存出厂默认"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_before"),
        _exec("config_default", {}),
        _sleep(1000),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as="fd_idle"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_after"),
        _calc("fd_anc_delta", f"abs(({_t('fd_anc_before')}) - ({_t('fd_anc_after')}))"),
        _a("fd_anc_delta", "lte", 0.001, "保存 DEFAULT 后 anchor1_x 配置被意外改动"),
        _exec("config_get", {"key": "stop_on_cover_open"}, "fd_cfg"),
        _p(f"已自动保存 /sd/config.default；anchor1_x={_t('fd_anc_after')} 保持，stop_on_cover_open={_t('fd_cfg')}", "出厂默认保存回读"),
        _a("fd_cfg", "exists", None, "回读 stop_on_cover_open 配置失败"),
        _a("fd_cfg", "regex", r"(?i)^(true|false)$", "stop_on_cover_open 应为 true/false"),
        *_end(sid),
    ]


def _finish_install_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_yn_in(
            f"{sid}_hw_done",
            "[red]收尾硬件作业[/red] **断电拔掉 5 轴 8825 驱动、装好背板钣金并重新上电** 后选【是】",
            detail="主轴已自动松刀取空。请按流程卡：① 关机断电；② 拔掉 **5 轴 8825 驱动**（只保留 4 轴驱动）；③ 安装 **A1S-外框上背板钣金**；④ 重新上电开机并等机器启动完成后选【是】，脚本自动等通讯恢复。",
        ),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="fin_install_idle"),
        _a("fin_install_idle.state", "equals", "Idle", "重新上电后机器通讯应恢复且回 Idle"),
        *_end(sid),
    ]


def _finish_home_actions(sid: str) -> list[dict]:
    in_ok, a_ok = _yn_tail(
        f"{sid}_judge_ok",
        "5 轴驱动已拔、背板已装好，且钣金**无划痕/污点/掉漆/变形**？",
        detail="符合要求选【是】，有外观问题选【否】。",
    )
    return [
        *_ready(sid, timeout_ms=60000),
        *in_ok,
        *_home_settle(f"{sid}_home", 120000),
        _p(f"归零后机械坐标：{_t(f'{sid}_home_hm.mpos.0')}, {_t(f'{sid}_home_hm.mpos.1')}, {_t(f'{sid}_home_hm.mpos.2')}", "收尾机械坐标"),
        *_goto_settle("clearance", f"{sid}_final_clear", 60000),
        *_end(sid),
        a_ok,
    ]


def _yn_tail_step(sid: str, name: str, var: str, message: str, timeout_ms: int = 60000,
                  on_fail: str = "continue", detail: str | None = None) -> dict:
    ins, ass = _yn_tail(var, message, detail)
    return _test(sid, name, [*_ready(sid), *ins, *_end(sid), ass], timeout_ms, on_fail)


def transform_flow(source: dict[str, Any], atc_source: dict[str, Any]) -> dict[str, Any]:
    """以脚本 22 当前归属为基准重建 ATC 校准流程（v2 控制流，幂等，不改脚本 23）。"""
    flow = copy.deepcopy(source)
    atc_by_id = {s["id"]: copy.deepcopy(s) for s in (atc_source.get("steps") or []) if s.get("id")}
    for sid in (*_SHARED_FROM_ATC, "mk4_camera_calib"):
        if sid not in atc_by_id:
            raise ValueError(f"脚本 23 缺少可复用步骤 {sid}")

    flow["schema_version"] = 2
    flow["name"] = str(source.get("name") or TARGET_FLOW_NAME).strip() or TARGET_FLOW_NAME
    flow["product_model"] = str(source.get("product_model") or atc_source.get("product_model") or "05-MA_A1S")
    flow["station_code"] = str(
        source["station_code"] if source.get("station_code") is not None else (atc_source.get("station_code") or "")
    )
    flow["variables"] = {}
    flow.setdefault("subflows", {})
    flow.setdefault("max_retests", 10)
    flow.pop("disabled", None)

    shared = {sid: atc_by_id[sid] for sid in _SHARED_FROM_ATC}
    for s in shared.values():
        s.pop("disabled", None)
        s["retries"] = 0

    nodes: list[dict] = [
        shared["mk1_precheck"],
        shared["mk1_fw_upgrade"],
        shared["mk1_home"],
        *_ensure_tool_nodes("t1_start", 1, "默认钨钢棒 T1", "把带套环默认钨钢棒 T1 插入主轴夹头插到底；百分表稍后固定在台面固定块上。",
                            extra_print=TOOL_PLAN_TEXT),
        _test("mk2_spindle_runout", "主轴径向跳动（200 转 ≤0.02mm）", _spindle_runout_actions("mk2_spindle_runout"), 240000, "stop"),
        *_ensure_tool_nodes("t3_mid", 3, "加长钨钢棒 T3",
                            "换入加长钨钢棒 T3 插到底（百分表固定块不拆，但表针已退离不碰主轴）；T3 接下来连续用于垂直度与自动对刀器回差。"),
        _test("mk2_squareness_x", "Z 轴垂直度：左右（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_x", "meas_sq_x_top", "meas_sq_x_bot", "meas_sq_x", "左右方向"), 180000, "stop"),
        _test("mk2_squareness_y", "Z 轴垂直度：前后（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_y", "meas_sq_y_top", "meas_sq_y_bot", "meas_sq_y", "前后方向"), 180000, "stop"),
        _test("mk3_calib_repeat", "自动对刀器回差（Calibrate 2 次 ≤0.015mm）", _calib_repeat_actions("mk3_calib_repeat"), 300000, "stop"),
        *_ensure_empty_nodes("empty_after_t3", "卸下加长棒 T3 转空刀"),
        _test("mk3_backlash_xn", "X 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xn", "X", -10, -30, "meas_mv_xn_b", "meas_mv_xn_a"), 120000, "stop"),
        _test("mk3_backlash_xp", "X 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xp", "X", 10, -30, "meas_mv_xp_b", "meas_mv_xp_a"), 120000, "stop"),
        _test("mk3_backlash_yn", "Y 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yn", "Y", -10, -30, "meas_mv_yn_b", "meas_mv_yn_a"), 120000, "stop"),
        _test("mk3_backlash_yp", "Y 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yp", "Y", 10, -30, "meas_mv_yp_b", "meas_mv_yp_a"), 120000, "stop"),
        _test("mk3_backlash_zn", "Z 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zn", "Z", -5, -30, "meas_mv_zn_b", "meas_mv_zn_a"), 120000, "stop"),
        _test("mk3_backlash_zp", "Z 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zp", "Z", 5, -30, "meas_mv_zp_b", "meas_mv_zp_a"), 120000, "stop"),
        _test("mk3_x_parallel", "X 轴与台面平行度（250mm ≤0.2mm）", _parallel_actions(
            "mk3_x_parallel", "X", -25, -250, "meas_par_x_a", "meas_par_x_b", "meas_par_x"), 180000, "continue"),
        _test("mk3_y_parallel", "Y 轴与台面平行度（180mm ≤0.2mm）", _parallel_actions(
            "mk3_y_parallel", "Y", -20, -180, "meas_par_y_a", "meas_par_y_b", "meas_par_y"), 180000, "continue"),
        _test("mk3_home_repeat_x", "X 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_x", "X", "meas_hx1", "meas_hx2", "meas_hdx",
            "当前主轴为空刀，台面无 4 轴工装干涉；百分表固定在主轴左前侧对准 X 归零基准。"), 300000, "stop"),
        _test("mk3_home_repeat_y", "Y 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_y", "Y", "meas_hy1", "meas_hy2", "meas_hdy",
            "主轴保持空刀；把百分表对到 Y 轴归零基准面，确认表针行程不超限、不碰卡爪。"), 300000, "stop"),
        _test("mk3_home_repeat_z", "Z 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_z", "Z", "meas_hz1", "meas_hz2", "meas_hdz",
            "主轴保持空刀；把百分表对到 Z 轴归零基准面（Z 顶归零位附近），预留回零脱离开关行程。"), 300000, "stop"),
        _test("mk3_screw_noise", "丝杆异响检查（三轴自动往返听声）", _screw_noise_actions("mk3_screw_noise"), 240000, "continue"),
        _test("mk2_rotary_360", "4 轴正反 360°（回位 ≤0.1°）", [
            *_ready("mk2_rotary_360"),
            *_spindle_stopped("mk2_rotary_sp0"),
            _exec("status", {}, "rot_tool_chk"),
            _a("rot_tool_chk.tool.number", "equals", -1, "旋转轴测试前主轴必须为空刀 T-1（由前置自动松刀保证）"),
            *_yn_in(
                "judge_rot_setup",
                "[yellow]4 轴工装准备[/yellow] **接好 4 轴工装、卡盘贴好指向主轴箱的箭头**，完成后选【是】",
                detail="主轴已是空刀。按流程卡连接 4 轴工装（若需断电接线，接好后重新上电归零，确认本系统已连上机器再选【是】），在卡盘贴好箭头标签并确认路径无干涉。",
            ),
            *_home_settle("rot360_home", 120000),
            _exec("status", {}, "rot0"),
            _a("rot0.mpos.3", "exists", None, "4 轴归零后未读到 A 轴机械坐标"),
            _exec("move", {"axis": "A", "distance": 360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_fwd"),
            _a("rot_fwd.state", "equals", "Idle", "A 正转 360° 后应回 Idle"),
            _exec("move", {"axis": "A", "distance": -360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_back"),
            _exec("status", {}, "rot_back_st"),
            _a("rot_back_st.state", "equals", "Idle", "A 反转 360° 后应回 Idle"),
            _calc("rot_home_err", f"abs(({_t('rot_back_st.mpos.3')}) - ({_t('rot0.mpos.3')}))"),
            _p(f"正反 360° 回位偏差：{_t('rot_home_err')}°（判据 ≤0.1°）", "4 轴回位误差"),
            *_end("mk2_rotary_360"),
            _a("rot_home_err", "lte", 0.1, "正反 360° 后 A 回原位误差应 ≤0.1°"),
        ], 240000, "stop"),
        _yn_tail_step("mk2_rotary_visual", "旋转方向与箭头回位目视", "judge_rot_dir",
                      "正反转方向符合 [green]右手螺旋定则[/green]，且卡盘箭头已回初始位置？", 60000, "continue"),
        _test("mk2_rotary_rehome", "4 轴 45° 设 A=0 重启回 Work Origin", [
            *_ready("mk2_rotary_rehome"),
            _exec("move", {"axis": "A", "distance": 45, "feed": 900, "tolerance": 0.1, "timeout_ms": 30000}, "rot45"),
            _a("rot45.state", "equals", "Idle", "A 转到 45° 后应回 Idle"),
            *_yn_in(
                "judge_rot_mark",
                "**箭头已随 A 转到 45°，请在当前箭头位置贴好标记线**？贴好后选【是】",
                detail="贴好回位基准标记线后选【是】，脚本自动设 A=0、reset 重启（等 3s 延迟重启）、重新回零并回 Work Origin，自动核对 A 工作坐标在 0±0.1° 内。",
            ),
            _exec("set_work_position", {"axis": "A", "value": 0}),
            _wf("wpos.3", "between", [-0.1, 0.1], timeout_ms=8000, save_as="rot_w0"),
            _a("rot_w0.wpos.3", "between", [-0.1, 0.1], "设置后 A 工作坐标应为 0"),
            _exec("reset", {"timeout_ms": 15000}),
            _sleep(4500),
            _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="rot_rs_idle"),
            _a("rot_rs_idle.state", "equals", "Idle", "Reset 重启后设备应恢复并回 Idle"),
            *_home_settle("rot_rs_home", 120000),
            *_goto_settle("work_origin", "rot_goto_origin", 90000),
            _exec("status", {}, "rot_origin"),
            _a("rot_origin.wpos.3", "between", [-0.1, 0.1], "回 Work Origin 后 A 工作坐标应在 0±0.1° 内"),
            _p(f"回 Work Origin 后 A：WPos={_t('rot_origin.wpos.3')}°，MPos={_t('rot_origin.mpos.3')}", "A 回工作原点坐标"),
            *_end("mk2_rotary_rehome"),
        ], 300000, "continue"),
        _yn_tail_step("mk2_rotary_rehome_visual", "回工作原点箭头对准目视", "judge_rot_rehome",
                      "回工作原点后，卡盘箭头与刚才的标记线**是否对准**？", 60000, "continue"),
        _test("mk2_5th_axis", "5 轴功能与零点开关（check_5th）", [
            *_ready("mk2_5th_axis"),
            *_spindle_stopped("mk2_5th_axis_sp0"),
            _p("零弹窗自动执行 check_5th：正转触发零点开关后反转回位（请确认 5 轴驱动在测试期保持连接）", "5 轴自动测试"),
            _raw("check_5th", timeout_ms=30000, save_as="chk5_head", include_info=True),
            _p(_t("chk5_head"), "check_5th 启动回显"),
            _a("chk5_head", "contains", "check_5th beginning", "check_5th 未输出 beginning（检查 5 轴驱动/零点开关接线）"),
            _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=100, save_as="chk5_idle"),
            _a("chk5_idle.state", "equals", "Idle", "check_5th 后应保持 Idle；若 H=2 说明 5 轴零点开关异常"),
            *_end("mk2_5th_axis"),
        ], 120000, "continue"),
        _test("mk4_usb_charge", "后侧 USB 充电", [
            *_ready("mk4_usb_charge"),
            *_yn_in(
                "judge_usb_plugged",
                "**USB 充电线/测试负载已插到机器后侧 USB 口**？插紧确认后选【是】",
                detail="检查后侧 USB 口接触与充电情况；提交后脚本自动核验机器通讯保持正常 Idle（机器通讯不受 USB 负载接入影响）。",
            ),
            _exec("status", {}, "st_usb"),
            _a("st_usb.state", "equals", "Idle", "检查 USB 充电时机器通讯应保持正常 Idle"),
            *_end("mk4_usb_charge"),
        ], 90000, "continue"),
        _yn_tail_step("mk4_rotary_clear", "旋转工装与量具撤除（台面清空）", "judge_rot_cleared",
                      "**4 轴工装已拆下、台面百分表/磁座已收走**，主轴为空刀？完成后选【是】",
                      90000, "stop",
                      "下一项起三轴要移动到中部并做自动探测，必须把台面与主轴上的工装、表架全部清空后再选【是】。"),
        _test("mk4_manual_calib", "手动对刀器信号（磁吸自动判定）", _manual_calib_signal_actions("mk4_manual_calib"),
              180000, "continue", ["monitor:calib"]),
        _test("mk4_anchor_calib", "锚点 1 标定、重启保持与原点核验", _anchor_calib_actions("mk4_anchor_calib"), 360000, "stop"),
        _test("mk4_atc_toolrack", "ATC 刀架偏移自动回读（记录项）", _atc_toolrack_actions("mk4_atc_toolrack"), 90000, "continue"),
        _camera_calib_from_atc(atc_by_id["mk4_camera_calib"]),
        *_ensure_tool_nodes("t0_probe", 0, "有线探针 T0（Probe）",
                            "把有线探针 T0 插入主轴夹头插到底并**接好探针信号线**（探针将用于精度、M376 与 AutoLevel）；探针激光供电保持关闭。"),
        _test("mk4_probe_repeat", "有线探针精度初测（5 次极差 ≤0.02mm）", _probe_repeat_actions("mk4_probe_repeat"), 360000, "stop"),
        _test("mk4_x_straightness", "X 轴直线度校准（M376 ≤0.2mm）", _straightness_actions("mk4_x_straightness"), 900000, "stop"),
        _test("mk4_x_recheck", "X 轴直线度复检跳动（≤0.03mm）", _x_recheck_actions("mk4_x_recheck"), 180000, "stop"),
        _test("mk4_flatness", "台面平整度（5×5 AutoLevel ≤0.2mm）", _flatness_actions("mk4_flatness"), 600000, "continue"),
        _test("mk4_motor_block_x", "电机阻挡报警：X+ 阻挡", _motor_block_actions(
            "mk4_motor_block_x", "X", -10, -120, "G91G1X30F300", r"^(21|22)$", "正方向（X+）", "H=21 硬限位或 H=22 X 电机错误"), 360000, "stop"),
        _test("mk4_motor_block_y", "电机阻挡报警：Y+ 阻挡", _motor_block_actions(
            "mk4_motor_block_y", "Y", -10, -90, "G91G1Y30F300", r"^(21|23)$", "正方向（Y+）", "H=21 硬限位或 H=23 Y 电机错误"), 360000, "stop"),
        _test("mk4_motor_block_z", "电机阻挡报警：Z- 阻挡", _motor_block_actions(
            "mk4_motor_block_z", "Z", -40, None, "G91G1Z-20F200", r"^(21|24)$", "负方向（Z-）", "H=21 硬限位或 H=24 Z 电机错误"), 360000, "stop"),
        _yn_tail_step("mk4_axis_loose", "阻挡后三轴晃量检查（上电状态）", "judge_axis_loose",
                      "保持上电 Idle，用手前后左右上下轻晃三轴：**是否无明显晃量**？", 90000, "continue"),
        _test("mk4_leadscrew_comp", "三轴丝杆精度补偿（复检 ≤0.02mm）", _leadscrew_comp_actions("mk4_leadscrew_comp"), 900000, "continue"),
        _test("mk4_factory_defaults", "自动保存当前配置为出厂默认值", _factory_defaults_actions("mk4_factory_defaults"), 120000, "continue"),
        *_ensure_empty_nodes("empty_finish", "收尾卸下主轴刀具转空刀"),
        _test("mk4_finish_install", "收尾断电、拔 5 轴驱动并装背板", _finish_install_actions("mk4_finish_install"), 420000, "stop"),
        _test("mk4_finish_home", "收尾外观复核、归零并回间隙位", _finish_home_actions("mk4_finish_home"), 300000, "stop"),
    ]

    all_ids: list[str] = []

    def _collect(ns: list[dict]) -> None:
        for n in ns:
            all_ids.append(n["id"])
            if n.get("type") == "condition":
                _collect(n.get("then") or [])
                _collect(n.get("else") or [])

    _collect(nodes)
    if len(all_ids) != len(set(all_ids)):
        dup = sorted({i for i in all_ids if all_ids.count(i) > 1})
        raise AssertionError(f"节点 id 重复：{dup}")
    flow["steps"] = nodes
    return flow


def compile_for_db(db_path: str, flow: dict) -> dict:
    return ref.compile_for_db(db_path, flow)


def write_json_script(compiled: dict, path: str | Path = DEFAULT_JSON_OUT) -> str:
    """按前端「导出」格式（裸 definition，带 steps 数组）写出可直接导入的 JSON 脚本。"""
    out = Path(path).resolve()
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(out)


def _count_inputs(compiled: dict) -> tuple[int, int, int]:
    num = yes_no = confirm = 0

    def walk(nodes: list[dict]) -> None:
        nonlocal num, yes_no, confirm
        for n in nodes:
            for a in n.get("actions") or []:
                if a.get("type") == "confirm":
                    confirm += 1
                elif a.get("type") == "input":
                    if a.get("input_mode") == "yes_no":
                        yes_no += 1
                    else:
                        num += 1
            if n.get("type") == "condition":
                walk(n.get("then") or [])
                walk(n.get("else") or [])

    walk(compiled["steps"])
    return num, yes_no, confirm


def update_database(db_path: str, script_id: int = SCRIPT_ID, *, dry_run: bool = False,
                    json_out: str | Path | None = DEFAULT_JSON_OUT) -> dict[str, Any]:
    from testsystem.compiler import lint_script
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master

    db_path = str(Path(db_path).resolve())
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
        atc_row = conn.execute("SELECT definition_json FROM scripts WHERE id = ?", (ATC_SOURCE_SCRIPT_ID,)).fetchone()
        if atc_row is None:
            atc_row = conn.execute(
                "SELECT definition_json FROM scripts WHERE name = ? AND deleted_at IS NULL ORDER BY id DESC LIMIT 1",
                (ATC_SOURCE_NAME,),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"数据库 {db_path} 中不存在 scripts.id={script_id} 的流程")
    if atc_row is None:
        raise SystemExit(f"数据库 {db_path} 中找不到复用来源脚本「{ATC_SOURCE_NAME}」")

    raw_def = json.loads(row["definition_json"])
    atc_raw = json.loads(atc_row["definition_json"])
    transformed = transform_flow(raw_def, atc_raw)
    compiled = compile_for_db(db_path, transformed)
    num_in, yn_in, confirm_cnt = _count_inputs(compiled)
    warnings = lint_script(compiled)

    out_path = write_json_script(compiled, json_out) if json_out is not None else None
    info: dict[str, Any] = {
        "mode": "in-place",
        "script_id": script_id,
        "name": compiled["name"],
        "product_model": compiled["product_model"],
        "station_code": compiled.get("station_code", ""),
        "old_version": int(row["version"]),
        "old_step_count": row["step_count"],
        "top_level_node_count": len(compiled["steps"]),
        "number_input_branch_total": num_in,
        "yes_no_input_branch_total": yn_in,
        "confirm_popup_total": confirm_cnt,
        "lint_warning_count": len(warnings),
        "json_out": out_path,
        "dry_run": dry_run,
    }
    if dry_run:
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), script_id, row["name"], int(row["version"]), raw_def, "atc-cal-auto-v2",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (compiled["name"], compiled["product_model"], str(compiled.get("station_code") or ""),
             json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    info["new_version"] = int(row["version"]) + 1
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="按高亮+条件夹松刀+全自动判定完善「Makera A1S 校准标定（副本）」（id=22）并导出 JSON")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="要原地更新的 scripts.id（默认 22）")
    parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT), help="导出的 JSON 脚本路径（裸 definition，可直接导入）")
    parser.add_argument("--no-json", action="store_true", help="不导出 JSON 文件")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并导出 JSON，不写数据库")
    args = parser.parse_args()
    info = update_database(
        args.db, args.id, dry_run=args.dry_run, json_out=None if args.no_json else args.json_out,
    )
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
