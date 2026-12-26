# -*- coding: utf-8 -*-
"""完善「Makera A1S 校准标定（副本）」（scripts.id=22，原地更新）。

依据附件《MakeraA1S 测试流程卡  .xlsx》「MakeraA1S功能测试」页，并拆分复用脚本 23
「Makera A1S ATC机型整机功能初测」已写好的通用/标定步骤（不改动脚本 23）：
- 直接复用（经 update_a1s_atc_flow.patch_atc_flow 打补丁）：mk1_precheck、mk1_home、
  mk4_usb_charge、mk4_camera_calib（VCalStart + vcal_wait 自动判 succeeded）。
- 拆分 mk1_fw_upgrade 的在线固件升级部分（固件仓 firmware ref + fw_up.ok + 版本回读断言），
  去掉 TF 卡整包覆盖上传（包内含 config.txt/config.default，校准阶段覆盖会冲掉已标定的 Anchor1）。
- 按 ATC 与流程卡修正校准项：
  * product_model 跟随脚本 23（05-MA_A1S）、station_code 跟随脚本 23（001），避免同一 SN 已绑
    05-MA_A1S 后因 01-CAR 机型不一致被拒；默认钨钢棒由普通机 T2 改为与初测一致的 T1，加长棒 T3。
  * 台面平整度按流程卡设为 Anchor1 相对 (-8,-8) 原点、AutoLevel 5×5、最大偏差 ≤0.2mm（原 0,0 与 ≤0.5mm 作废）。
  * 手动对刀器信号改为 signal_check 一次窗口自动判「基线→触发保持→松开复位」，去掉中途按压/松开确认弹窗；
    保留手动对刀器直接用于随后的 Anchor1 标定，不再先拆后装。
  * 新增纯自动 mk4_atc_toolrack：config_get 回读 coordinate.toolrack_offset_x / _y 与 coordinate.toolrack_z
    写入报告（流程卡「收集项：ATC刀架偏移 X/Y/Z」），无需人工抄数。
  * 补齐流程卡「三轴丝杆精度补偿」mk4_leadscrew_comp：人工只录补偿后 X/Y/Z 总行程误差，自动判 ≤0.02mm，
    判超差前先提示拆下补偿工装。
  * M376 Total Points 自动归档为 x_calidata/<SN后7位>/<SN后7位>直线度补偿.txt 及同名顶层副本；
    去掉重复 set_tool_number；所有提示词改为 ≤65 字主提示 + detail 折叠说明，yes_no 均为问句且自动断言 1，
    打表项全部只录百分表数值、脚本自动算差值/极差并判限。

用法：
    python data/update_a1s_atc_calibration_flow.py --dry-run
    python data/update_a1s_atc_calibration_flow.py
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

import update_a1s_atc_flow as atc  # noqa: E402
import update_a1s_calibration_flow as cal  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402

SCRIPT_ID = 22
ATC_SOURCE_SCRIPT_ID = 23
ATC_SOURCE_NAME = "Makera A1S ATC机型整机功能初测"
TARGET_FLOW_NAME = "Makera A1S 校准标定（副本）"

_t, _exec, _raw, _wf = ref._t, ref._exec, ref._raw, ref._wf
_a, _sleep, _p, _calc = ref._a, ref._sleep, ref._p, ref._calc
_ready, _end, _spindle_stopped, _m490 = ref._ready, ref._end, ref._spindle_stopped, ref._m490
_set_tool_checked = ref._set_tool_checked
_home_settle, _goto_settle, _move_machine = (
    cal._home_settle, cal._goto_settle, cal._move_machine,
)
_SHARED_FROM_ATC = (
    "mk1_precheck", "mk1_home", "mk4_usb_charge", "mk4_camera_calib",
)


def _c(message: str, detail: str | None = None) -> dict:
    out: dict[str, Any] = {"type": "confirm", "message": message}
    if detail:
        out["detail"] = detail
    return out


def _num(variable: str, message: str, lo: float, hi: float, detail: str | None = None) -> dict:
    out = ref._in(variable, message, lo, hi, input_mode="number", unit="mm")
    if detail:
        out["detail"] = detail
    return out


def _yes_no(variable: str, message: str, detail: str | None = None) -> list[dict]:
    act = ref._in(variable, message, 0, 1, input_mode="yes_no")
    if detail:
        act["detail"] = detail
    return [act, _a(variable, "equals", 1, message)]


def _make_step(sid: str, name: str, actions: list[dict], timeout_ms: int, on_fail: str,
               diagnostic_params: list[str] | None = None) -> dict:
    step: dict[str, Any] = {
        "type": "test",
        "id": sid,
        "name": name,
        "protocol": "carvera",
        "timeout_ms": timeout_ms,
        "retries": 0,
        "on_fail": on_fail,
        "retry_ask": True,
        "actions": actions,
    }
    if diagnostic_params:
        step["diagnostic_params"] = diagnostic_params
    return step


def _load_tool(sid: str, tool_no: int, item_short: str, loose_detail: str, load_detail: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        _c(f"请扶稳主轴旧件并备好{item_short}，点【继续】松刀。", loose_detail),
        *_m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        *_set_tool_checked(-1, f"{sid}_empty"),
        _c(f"请装入{item_short}插到底并托稳，点【继续】夹紧。", load_detail),
        *_m490("M490.1", f"{sid}_clamp", "M490.1 夹刀"),
        *_set_tool_checked(tool_no, f"{sid}_tool"),
        *_end(sid),
    ]


def _spindle_runout_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0_pre"),
        *_home_settle(f"{sid}_home", 120000),
        _exec("move", {"axis": "Z", "distance": -40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_down"),
        _a("runout_down.state", "equals", "Idle", "Z 下降 40mm 后应回 Idle"),
        _c("百分表针压钨钢棒 T1 调零，手离开点【继续】转 200 转。", "Z 已下降 40mm。请把百分表针轻压在钨钢棒 T1 外圆并预压调零，确认手已离开后点【继续】，脚本自动升转速并稳定。"),
        _exec("spindle_speed", {
            "rpm": 200, "expected": [150, 280], "tolerance": 40, "samples": 3, "poll_ms": 300, "timeout_ms": 20000,
        }, "sp_run"),
        _a("sp_run.rpm", "between", [150, 280], "主轴 200 转稳定转速应在 150~280 rpm"),
        _a("sp_run.state", "equals", "Idle", "200 转运转时设备状态应为 Idle"),
        _p(_t("sp_run.rpm"), "主轴实测转速（rpm）"),
        _num("meas_runout", "输入主轴径向跳动值（mm，应 ≤0.02）", 0, 0.5,
             "主轴约 200 转运转中，读取百分表最大与最小读数的差值输入（2 丝以内合格）。判超差前会先自动停主轴并抬 Z。"),
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=15000, save_as="sp_run_stop"),
        _a("sp_run_stop.spindle.current", "lte", 50, "关闭主轴后转速应降到 50 rpm 以下"),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_up"),
        _a("runout_up.state", "equals", "Idle", "停主轴后 Z 上升 40mm 应回 Idle"),
        *_end(sid),
        _a("meas_runout", "between", [0, 0.02], "主轴径向跳动应 ≤0.02 mm（2 丝）"),
    ]


def _squareness_actions(sid: str, v_top: str, v_bot: str, v_diff: str, direction: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c(f"表针按{direction}压加长棒 T3，对零后点【继续】。",
           f"百分表固定块保持不拆，表针按「{direction}」方向预压对准加长钨钢棒 T3。点【继续】后先录上端读数，脚本按 G91G1Z-50F200 下移 50mm 再录下端读数，最后自动升回 50mm。"),
        _num(v_top, f"{direction}：输入上端表读数（mm）", -20, 20, "正负号均可直接输入。"),
        _exec("move", {"axis": "Z", "distance": -50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zdown"),
        _a(f"{sid}_zdown.state", "equals", "Idle", "Z 下移 50mm（F200）后应回 Idle"),
        _num(v_bot, f"{direction}：输入下端表读数（mm）", -20, 20, "录完后脚本自动把 Z 升回 50mm 再判结果。"),
        _calc(v_diff, f"abs({_t(v_bot)} - {_t(v_top)})"),
        _exec("move", {"axis": "Z", "distance": 50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zup"),
        _a(f"{sid}_zup.state", "equals", "Idle", "Z 上升 50mm 恢复后应回 Idle"),
        _p(f"{direction}：上端 {_t(v_top)}，下端 {_t(v_bot)}，差值 {_t(v_diff)} mm（≤0.2mm）", f"Z 垂直度（{direction}）"),
        *_end(sid),
        _a(v_diff, "between", [0, 0.2], f"Z 轴{direction}垂直度 50mm 内应 ≤0.2 mm"),
    ]


def _home_repeat_actions(sid: str, axis: str, v1: str, v2: str, vdiff: str, detail: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c(f"百分表对 {axis} 归零基准，点【继续】测 2 次归零。", detail),
        *_home_settle(f"{sid}_h1", 120000),
        _num(v1, f"输入 {axis} 第 1 次归零表读数（mm）", -10, 10, "正负号直接填，脚本自动算 |第2次−第1次|。"),
        *_home_settle(f"{sid}_h2", 120000),
        _num(v2, f"输入 {axis} 第 2 次归零表读数（mm）", -10, 10),
        _calc(vdiff, f"abs({_t(v1)} - {_t(v2)})"),
        _p(f"{axis} 两次归零读数 {_t(v1)} / {_t(v2)} mm，差值 {_t(vdiff)} mm（≤0.015mm）", f"{axis} 归零重复精度"),
        *_end(sid),
        _a(vdiff, "between", [0, 0.015], f"{axis} 轴两次归零差值应 ≤0.015 mm（1.5 丝）"),
    ]


def _backlash_actions(sid: str, axis: str, first_dist: float, start_mm: float, var: str) -> list[dict]:
    idx = cal._AXIS_INDEX[axis]
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *(_move_machine("Z", -10, f"{sid}_zlift", feed=300) if axis in {"X", "Y"} else []),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=300, tolerance=0.05),
        _exec("status", {}, f"{sid}_at_start"),
        _c(f"{axis} 已到安全起点，表针压基准调零后点【继续】。",
           f"起点机械坐标 {axis}≈{_t(f'{sid}_at_start.mpos.{idx}')} mm（目标 {start_mm:g} mm）。请确认往返回程无干涉后点【继续】，脚本自动往返一次回起点。"),
        _exec("move", {"axis": axis, "distance": first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}),
        _exec("move", {"axis": axis, "distance": -first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_idle"),
        _num(var, f"输入 {axis} 回程表读数（mm）", -2, 2, "已返回起点，正负号直接填；脚本取绝对值判回差 ≤0.015mm。"),
        _calc(f"{var}_abs", f"abs({_t(var)})"),
        _p(f"{axis} 回差表读 {_t(var)} mm，回差 {_t(f'{var}_abs')} mm（≤0.015mm）", f"{axis} 移动回差"),
        *_end(sid),
        _a(f"{var}_abs", "between", [0, 0.015], f"{axis} 轴移动回差应 ≤0.015 mm（1.5 丝）"),
    ]


def _parallel_actions(sid: str, axis: str, start_mm: float, dist: float,
                      v_start: str, v_end: str, v_diff: str) -> list[dict]:
    span_label = f"{abs(dist):g}mm"
    after = _move_machine("Z", -15, f"{sid}_zsafe_after", feed=400, tolerance=0.2) if axis == "Y" else []
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=600, tolerance=0.2),
        _c(f"{axis} 已到测量起点，百分表压台面并避让后点【继续】。",
           f"请确认百分表压在台面铝板有效测量面上、预压适中，{span_label} 行程避开螺丝孔与台边台阶。点【继续】先录起点读数。"),
        _num(v_start, f"输入 {axis} 起点表读数（mm）", -20, 20),
        _exec("move", {"axis": axis, "distance": dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}),
        _num(v_end, f"输入 {axis} 终点表读数（mm）", -20, 20, f"轴已移动 {dist:g}mm；录完自动退回起点再判差值。"),
        _exec("move", {"axis": axis, "distance": -dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_back_idle"),
        _calc(v_diff, f"abs({_t(v_end)} - {_t(v_start)})"),
        _p(f"{axis} 平行度起止读数 {_t(v_start)} / {_t(v_end)}，差值 {_t(v_diff)} mm（{span_label} 内 ≤0.2mm）", f"{axis} 平行度"),
        *after,
        *_end(sid),
        _a(v_diff, "between", [0, 0.2], f"{axis} 轴与台面平行度 {span_label} 内应 ≤0.2 mm"),
    ]


def _manual_calib_signal_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", -50, f"{sid}_zm", feed=300, tolerance=0.2),
        *_move_machine("X", -150, f"{sid}_xm", feed=600, tolerance=0.3),
        *_move_machine("Y", -106, f"{sid}_ym", feed=600, tolerance=0.3),
        _c("手动对刀器吸夹头上侧，点【继续】后按压一次再松开。",
           "三轴已移到中部附近。请把手动对刀器磁座吸附在主轴夹头上侧并接好线；点【继续】后 30 秒内按压触头一次再松开即可，中途不再弹窗，脚本自动判触发、保持与复位。"),
        _exec("signal_check", {
            "path": "probe.calib", "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150, "label": "手动对刀器",
        }, "sig_mc"),
        _p("${sig_mc.summary}", "手动对刀器信号判定"),
        _a("sig_mc.ok", "truthy", "手动对刀器信号未通过：请查看上方判定原因（不触发/抖动/未复位）后重测"),
        *_end(sid),
    ]


def _anchor_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "anc_old_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "anc_old_y"),
        _p(f"标定前 anchor1_x={_t('anc_old_x')}，anchor1_y={_t('anc_old_y')}", "Anchor1 标定前值"),
        _c("请标定 Anchor1、Apply 并重启机器，重连后点【继续】。",
           "在控制软件高级配置中用手动对刀器标定锚点 1（coordinate.anchor1_x / coordinate.anchor1_y），点 Apply 生效并重启机器，待自动归零完成且本系统重连后点【继续】。脚本自动回读记录并验证回 Anchor1 位置，无需手抄。"),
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
        _c("Anchor1 已验证通过，请取下夹头上的手动对刀器。", "取下夹头上的手动对刀器并确认周围无遗留物后点【继续】，后续进入空刀自动测试。"),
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


def _probe_repeat_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        _c("确认对刀器顶面清洁、路径无干涉，点【继续】测探针精度。",
           "有线探针 T0 已装夹接线。点【继续】后自动执行 HOME → 基准 Calibrate → 设 Z=0 → 连续 5 次 Calibrate，自动回读 5 次 TLO 并算极差判 ≤0.02mm，无需人工记录。"),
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
        _c("量块架大理石尺到台面两端，主轴已在大理石上方，点【继续】校准。",
           "请核对：① 台面铝板已清理；② 台面板左右两端避开螺丝孔放两个同厚度量块，上放精度面朝上的大理石直尺（靠 Y 中心、位于探针测量路径下）；③ 有线探针 T0 信号线已接好。脚本自动下发裸 M376 探测补偿并归档。"),
        _raw("M376", timeout_ms=600000, save_as="m376", include_info=True),
        _p(_t("m376"), "M376 执行完整回显"),
        _a("m376", "contains", "succeed", "M376 应报告 succeed（未成功时协议层会直接报错）"),
        {
            "type": "extract", "source": "${m376}",
            "pattern": r"Max deviation between highest and lowest:\s*([0-9]+(?:\.[0-9]+)?)",
            "variable": "meas_m376_dev", "value_type": "number",
        },
        _p(f"M376 Max deviation：{_t('meas_m376_dev')} mm（判据 ≤0.2mm）", "M376 最大偏差"),
        _a("meas_m376_dev", "between", [0, 0.2], "M376 最大偏差应 ≤0.2 mm"),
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
    ]


def _x_recheck_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("百分表装 Z 托板贴大理石面预压，点【继续】自动往返复检。",
           "无需移动 Z 高度，让表针靠在大理石上表面并预压。点【继续】后脚本自动驱动 X 在机械坐标 -30→-270→-30mm 往返一次（F1000），请盯表记录全程最大读数减最小读数的差值。"),
        *_move_machine("X", -30, f"{sid}_xa", feed=600, tolerance=0.3),
        _exec("move", {"axis": "X", "distance": -240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xout"),
        _exec("move", {"axis": "X", "distance": 240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xback"),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as=f"{sid}_idle"),
        _num("meas_x_recheck", "输入 X 复检最大跳动差值（mm，应 ≤0.03）", 0, 1, "填往返全程百分表最大值减最小值的差值。"),
        *_end(sid),
        _a("meas_x_recheck", "between", [0, 0.03], "X 轴直线度补偿后复检跳动应 ≤0.03 mm"),
    ]


def _flatness_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("取走直尺量块百分表、装回密度板，点【继续】测平整度。",
           "请确保台面整洁无物并安装密度板，有线探针 T0 保持装夹接好线。脚本自动抬 Z 到间隙位、把原点设在 Anchor1 相对 (-8,-8) 并执行 5×5 AutoLevel，自动判最大偏差 ≤0.2mm。"),
        *_set_tool_checked(0, f"{sid}_tool"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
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
        _c(f"请在 {axis} 轴{dir_label}前方装好阻挡工装后点【继续】。",
           f"在 {axis} 轴{dir_label}运动前方约 5~20mm 处固定阻挡工装（预期 {code_hint}；勿卡在硬限位开关外侧，不要用 T0 探针针尖硬顶金属块）。点【继续】后下发低速 {cmd}，触发即停。"),
        {"type": "send", "data": cmd, "encoding": "text"},
        _wf("state", "equals", "Alarm", timeout_ms=20000, poll_ms=100, save_as=f"{sid}_alarm"),
        _a(f"{sid}_alarm.state", "equals", "Alarm", f"{axis}{dir_label}阻挡后应进入 Alarm"),
        _a(f"{sid}_alarm.halt_reason", "regex", halt_pattern,
           f"阻挡停机码不符（期望 {halt_pattern}，排除软限位 10）"),
        _a(f"{sid}_alarm.spindle.current", "lte", 50, "阻挡报警后主轴转速应低于 50 rpm"),
        _exec("diagnose", {}, f"{sid}_dg"),
        _a(f"{sid}_dg.estop", "equals", 0, "阻挡报警时急停引脚应为未触发（estop=0）"),
        _p(f"state={_t(f'{sid}_alarm.state')}，H={_t(f'{sid}_alarm.halt_reason')}，主轴={_t(f'{sid}_alarm.spindle.current')} rpm", f"{axis}{dir_label} 阻挡报警实测"),
        _c("阻挡报警已确认，请撤除阻挡工装后点【继续】复位回零。", "撤除工装并确认该轴恢复路径无障碍后点【继续】，脚本自动 reset（等 3s 延迟重启）并重新 HOME。"),
        _exec("reset", {"timeout_ms": 15000}),
        _sleep(4500),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as=f"{sid}_reboot_idle"),
        _a(f"{sid}_reboot_idle.state", "equals", "Idle", "reset 重启后应恢复通讯并回 Idle"),
        *_home_settle(f"{sid}_rehome", 120000),
        *_end(sid),
    ]
    return actions


def _leadscrew_comp_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("请装补偿工装完成三轴丝杆误差补偿，点【继续】录复检值。",
           "按精度补偿测试工装说明分别安装 X、Y、Z 工装，测试丝杆误差并计算、写入补偿值；完成后点【继续】依次输入补偿后各轴总行程最大误差。"),
        _num("meas_lead_x", "输入补偿后 X 总行程误差（mm，应 ≤0.02）", 0, 1),
        _num("meas_lead_y", "输入补偿后 Y 总行程误差（mm，应 ≤0.02）", 0, 1),
        _num("meas_lead_z", "输入补偿后 Z 总行程误差（mm，应 ≤0.02）", 0, 1),
        _p(f"补偿后总行程误差 X={_t('meas_lead_x')}，Y={_t('meas_lead_y')}，Z={_t('meas_lead_z')} mm（判据 ≤0.02mm）", "丝杆精度补偿后误差"),
        _c("误差已记录，请拆下补偿测试工装并清理台面。", "拆下三轴精度补偿测试工装并收好，确认后续行程无遗留工装后点【继续】自动判定结果。"),
        *_end(sid),
        _a("meas_lead_x", "between", [0, 0.02], "补偿后 X 轴总行程误差应 ≤0.02 mm"),
        _a("meas_lead_y", "between", [0, 0.02], "补偿后 Y 轴总行程误差应 ≤0.02 mm"),
        _a("meas_lead_z", "between", [0, 0.02], "补偿后 Z 轴总行程误差应 ≤0.02 mm"),
    ]


def _factory_defaults_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _c("确认当前标定配置无误，点【继续】保存为出厂默认值。",
           "脚本执行 config-default（/sd/config.txt → /sd/config.default）把当前标定保存为出厂设置，并自动校验保存前后 Anchor1 配置未被改动（不会执行 config-restore 覆盖配置）。"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_before"),
        _exec("config_default", {}),
        _sleep(1000),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as="fd_idle"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_after"),
        _calc("fd_anc_delta", f"abs(({_t('fd_anc_before')}) - ({_t('fd_anc_after')}))"),
        _a("fd_anc_delta", "lte", 0.001, "保存 DEFAULT 后 anchor1_x 配置被意外改动"),
        _exec("config_get", {"key": "stop_on_cover_open"}, "fd_cfg"),
        _p(f"已保存 /sd/config.default；anchor1_x={_t('fd_anc_after')}，stop_on_cover_open={_t('fd_cfg')}", "出厂默认保存回读"),
        _a("fd_cfg", "exists", None, "回读 stop_on_cover_open 配置失败"),
        _a("fd_cfg", "regex", r"(?i)^(true|false)$", "stop_on_cover_open 应为 true/false"),
        *_end(sid),
    ]


def _finish_install_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_goto_settle("clearance", f"{sid}_clear", 60000),
        _c("请扶稳主轴上的有线探针 T0，点【继续】自动松刀。", "若主轴已空刀可忽略扶稳；脚本自动发 M490.2 松刀并标记刀号 T-1。"),
        *_m490("M490.2", "fin_loose", "收尾松刀 M490.2"),
        *_set_tool_checked(-1, "fin_tool_empty"),
        _c("请取下 T0，断电拔 5 轴驱动、装背板钣金后上电，点【继续】。",
           "① 关机断电；② 拔掉 5 轴 8825 驱动（只保留 4 轴驱动）；③ 安装 A1S-外框上背板钣金；④ 重新上电开机，等机器启动完成后点【继续】，脚本自动等通讯恢复。"),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="fin_install_idle"),
        _a("fin_install_idle.state", "equals", "Idle", "重新上电后机器通讯应恢复且回 Idle"),
        *_end(sid),
    ]


def _finish_home_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid, timeout_ms=60000),
        *_yes_no("judge_finish_ok", "5 轴驱动已拔、背板已装好且钣金无外观瑕疵？",
                 "请核对：5 轴 8825 驱动已拔掉（仅留 4 轴驱动）、A1S-外框上背板钣金已安装，且无划痕、污点、掉漆、变形。"),
        _c("确认主轴已空刀、周围无人后点【继续】归零回间隙位。"),
        *_home_settle(f"{sid}_home", 120000),
        _p(f"归零后机械坐标：{_t(f'{sid}_home_hm.mpos.0')}, {_t(f'{sid}_home_hm.mpos.1')}, {_t(f'{sid}_home_hm.mpos.2')}", "收尾机械坐标"),
        *_goto_settle("clearance", f"{sid}_final_clear", 60000),
        *_end(sid),
    ]


def _fw_upgrade_without_tf(fw_step: dict) -> dict:
    """拆分脚本 23 的在线固件升级部分，去掉会覆盖 config.txt 的 TF 卡整包上传段。"""
    actions = copy.deepcopy(fw_step["actions"])
    cut = next(
        i for i, a in enumerate(actions)
        if a.get("type") == "execute" and a.get("operation") == "upload_tfcard_bundle"
    )
    keep = actions[:cut]
    for i in range(len(keep) - 1, -1, -1):
        a = keep[i]
        if a.get("type") == "assert" and a.get("actual") == "${fw_ver_after}":
            keep = keep[:i + 1]
            break
    keep += [
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="fw_after_idle"),
        _a("fw_after_idle.state", "equals", "Idle", "固件升级流程结束后设备应回 Idle"),
        *_end("mk1_fw_upgrade"),
    ]
    step = copy.deepcopy(fw_step)
    target = str(fw_step.get("name", "")).split("（")[-1].rstrip("）") or "目标版本"
    step.update({
        "id": "mk1_fw_upgrade",
        "name": f"固件版本核验与在线升级（{target}）",
        "timeout_ms": 900000,
        "on_fail": "stop",
        "actions": keep,
    })
    step.pop("disabled", None)
    return step


def transform_flow(source: dict[str, Any], atc_source: dict[str, Any]) -> dict[str, Any]:
    """以脚本 22 为归属、脚本 23 为拆分来源重建 ATC 校准流程（幂等，不改脚本 23）。"""
    flow = copy.deepcopy(source)
    patched_atc = atc.patch_atc_flow(copy.deepcopy(atc_source))
    atc_by_id = {s["id"]: s for s in patched_atc["steps"]}
    for sid in (*_SHARED_FROM_ATC, "mk1_fw_upgrade"):
        if sid not in atc_by_id:
            raise ValueError(f"脚本 23 缺少可拆分步骤 {sid}")

    flow["name"] = TARGET_FLOW_NAME
    flow["product_model"] = patched_atc.get("product_model") or "05-MA_A1S"
    flow["station_code"] = str(patched_atc.get("station_code") or "001")
    flow["variables"] = {}
    flow.pop("disabled", None)

    shared = {sid: copy.deepcopy(atc_by_id[sid]) for sid in _SHARED_FROM_ATC}
    for s in shared.values():
        s["retries"] = 0
        s["retry_ask"] = True
        s.pop("disabled", None)
    usb = shared["mk4_usb_charge"]
    usb["name"] = "后侧 USB 充电"

    steps: list[dict] = [
        shared["mk1_precheck"],
        _fw_upgrade_without_tf(atc_by_id["mk1_fw_upgrade"]),
        shared["mk1_home"],
        _make_step("mk2_runout_tool", "装工装：百分表与默认钨钢棒 T1", _load_tool(
            "mk2_runout_tool", 1, "默认钨钢棒 T1（带套环）",
            "主轴若有遗留刀具请先扶稳（空刀忽略）；百分表与磁座稍后固定在台面固定块上。",
            "把带套环默认钨钢棒 T1 插入主轴夹头插到底，百分表磁座先吸在台面固定块上（表针稍后对准棒外圆）。"), 300000, "stop"),
        _make_step("mk2_spindle_runout", "主轴径向跳动（200 转 ≤0.02mm）", _spindle_runout_actions("mk2_spindle_runout"), 240000, "stop"),
        _make_step("mk2_square_tool", "装工装：加长钨钢棒 T3（垂直度）", _load_tool(
            "mk2_square_tool", 3, "加长钨钢棒 T3",
            "主轴当前是刚做完跳动的钨钢棒 T1，请扶稳防掉落；百分表固定块按流程卡保留不拆。",
            "换入加长钨钢棒 T3 插到底，百分表固定块保持不拆。"), 300000, "stop"),
        _make_step("mk2_squareness_x", "Z 轴垂直度：左右（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_x", "meas_sq_x_top", "meas_sq_x_bot", "meas_sq_x", "左右方向"), 180000, "stop"),
        _make_step("mk2_squareness_y", "Z 轴垂直度：前后（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_y", "meas_sq_y_top", "meas_sq_y_bot", "meas_sq_y", "前后方向"), 180000, "stop"),
        _make_step("mk2_rotary_360", "4 轴正反 360°（回位 ≤0.1°）", [
            *_ready("mk2_rotary_360"),
            *_move_machine("Z", -5, "rot_pre_z", feed=300, tolerance=0.2),
            _c("请取下百分表、接 4 轴工装并贴箭头，点【继续】转 360°。",
               "确认台面上百分表/磁座已取走、主轴加长棒与 4 轴工装无干涉（必要时先移开）；按流程卡关机断电接好 4 轴工装后开机（已接好可忽略），在卡盘贴箭头指向主轴箱中心。脚本自动全轴回零、正转 360° 再反转 360°。"),
            *_home_settle("rot360_home", 120000),
            _exec("status", {}, "rot0"),
            _a("rot0.mpos.3", "exists", None, "4 轴归零后未读到 A 轴机械坐标"),
            _exec("move", {"axis": "A", "distance": 360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_fwd"),
            _a("rot_fwd.state", "equals", "Idle", "A 正转 360° 后应回 Idle"),
            _exec("move", {"axis": "A", "distance": -360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_back"),
            _exec("status", {}, "rot_back_st"),
            _a("rot_back_st.state", "equals", "Idle", "A 反转 360° 后应回 Idle"),
            _calc("rot_home_err", f"abs(({_t('rot_back_st.mpos.3')}) - ({_t('rot0.mpos.3')}))"),
            _p(f"正反 360° 回位偏差：{_t('rot_home_err')}°", "4 轴回位误差"),
            *_end("mk2_rotary_360"),
            _a("rot_home_err", "lte", 0.1, "正反 360° 后 A 回原位误差应 ≤0.1°"),
        ], 240000, "stop"),
        _make_step("mk2_rotary_visual", "旋转方向与箭头回位目视", [
            *_ready("mk2_rotary_visual"),
            *_yes_no("judge_rot_dir", "正反转方向符合右手螺旋，且箭头已回原位？",
                     "请确认刚才 4 轴正转 360°、反转 360° 的旋转方向正确，卡盘箭头回到初始指向。"),
            *_end("mk2_rotary_visual"),
        ], 60000, "continue"),
        _make_step("mk2_rotary_rehome", "4 轴 45° 设 A=0 重启回 Work Origin", [
            *_ready("mk2_rotary_rehome"),
            _exec("move", {"axis": "A", "distance": 45, "feed": 900, "tolerance": 0.1, "timeout_ms": 30000}, "rot45"),
            _a("rot45.state", "equals", "Idle", "A 转到 45° 后应回 Idle"),
            _c("请在 45° 箭头所指处贴标记线，点【继续】重启回原点。",
               "贴好回位基准标记后点【继续】：脚本将当前位置设为 A=0、reset 重启（等 3s 延迟重启）、重新回零并回 Work Origin，自动核对 A 工作坐标。"),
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
        _make_step("mk2_rotary_rehome_visual", "回工作原点箭头对准目视", [
            *_ready("mk2_rotary_rehome_visual"),
            *_yes_no("judge_rot_rehome", "回工作原点后，箭头与标记线是否对准？",
                     "目视核对卡盘箭头是否与 45° 位置贴的标记线对准（偏差应在 0.1° 内）。"),
            *_end("mk2_rotary_rehome_visual"),
        ], 60000, "continue"),
        _make_step("mk2_5th_axis", "5 轴功能与零点开关（check_5th）", [
            *_ready("mk2_5th_axis"),
            *_spindle_stopped("mk2_5th_axis_sp0"),
            _c("确认 5 轴驱动与零点开关接好且无干涉，点【继续】测 5 轴。",
               "脚本自动执行 check_5th（正转触发零点开关后反转回位），并等 Idle 自动判定；若失败固件会置 H=2 告警，排查后可重测。"),
            _raw("check_5th", timeout_ms=30000, save_as="chk5_head", include_info=True),
            _p(_t("chk5_head"), "check_5th 启动回显"),
            _a("chk5_head", "contains", "check_5th beginning", "check_5th 未输出 beginning（检查 5 轴测试配置或固件支持）"),
            _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=100, save_as="chk5_idle"),
            _a("chk5_idle.state", "equals", "Idle", "check_5th 后应保持 Idle；若 H=2 说明 5 轴零点开关异常"),
            *_end("mk2_5th_axis"),
        ], 120000, "continue"),
        _make_step("mk3_home_repeat_x", "X 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_x", "X", "meas_hx1", "meas_hx2", "meas_hdx",
            "旋转轴项已完成，请移开与回零干涉的 4 轴工装并收好；百分表固定在主轴左前侧对准 X 归零基准，确认全轴 $H 回零不碰表后点【继续】。"), 300000, "stop"),
        _make_step("mk3_home_repeat_y", "Y 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_y", "Y", "meas_hy1", "meas_hy2", "meas_hdy",
            "把百分表对到 Y 轴归零基准面，确认表针在全轴回零移动中不超限、不碰卡爪后点【继续】。"), 300000, "stop"),
        _make_step("mk3_home_repeat_z", "Z 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_z", "Z", "meas_hz1", "meas_hz2", "meas_hdz",
            "把百分表对到 Z 轴归零基准面（Z 顶归零位附近），预留上抬与回落行程后点【继续】。"), 300000, "stop"),
        _make_step("mk3_calib_repeat", "自动对刀器回差（Calibrate 2 次 ≤0.015mm）", [
            *_ready("mk3_calib_repeat"),
            _exec("status", {}, "cal_pre_st"),
            _a("cal_pre_st.tool.number", "between", [1, 99], "Calibrate 需主轴装有钨钢棒（刀号 1~99），当前不能为空刀或激光刀号"),
            _c("确认加长棒 T3 与对刀器就位、路径无干涉，点【继续】测 2 次对刀。",
               "主轴当前为加长棒 T3。请确认自动对刀器顶面清洁、台面百分表/磁座与对刀移动路径无干涉，对刀时勿用手触碰。脚本自动 HOME 后连做 2 次 Calibrate 并自动判 TLO 差 ≤0.015mm。"),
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
            *_end("mk3_calib_repeat"),
            _a("meas_calib_range", "between", [0, 0.015], "两次 Calibrate 回差应 ≤0.015 mm（1.5 丝）"),
        ], 300000, "stop"),
        _make_step("mk3_bar_unload", "取下加长钨钢棒 T3（主轴转空刀）", [
            *_ready("mk3_bar_unload"),
            *_spindle_stopped("mk3_bar_unload_sp0"),
            *_goto_settle("clearance", "mk3_bar_unload_pre_clear", 60000),
            _c("请扶稳加长钨钢棒 T3，点【继续】自动松刀。"),
            *_m490("M490.2", "mk3_bar_unload_loose", "M490.2 松刀"),
            *_set_tool_checked(-1, "mk3_bar_unload_empty"),
            _c("请取下加长棒 T3 收好，确认夹头为空后点【继续】。", "后续回差、平行度与摄像头标定不再需要主轴长棒，取下后可避免干涉。"),
            *_end("mk3_bar_unload"),
        ], 240000, "stop"),
        _make_step("mk3_backlash_xn", "X 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xn", "X", -10, -30, "meas_mv_xn"), 120000, "stop"),
        _make_step("mk3_backlash_xp", "X 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xp", "X", 10, -30, "meas_mv_xp"), 120000, "stop"),
        _make_step("mk3_backlash_yn", "Y 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yn", "Y", -10, -30, "meas_mv_yn"), 120000, "stop"),
        _make_step("mk3_backlash_yp", "Y 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yp", "Y", 10, -30, "meas_mv_yp"), 120000, "stop"),
        _make_step("mk3_backlash_zn", "Z 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zn", "Z", -5, -30, "meas_mv_zn"), 120000, "stop"),
        _make_step("mk3_backlash_zp", "Z 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zp", "Z", 5, -30, "meas_mv_zp"), 120000, "stop"),
        _make_step("mk3_screw_noise", "丝杆异响检查（三轴自动往返听声）", [
            *_ready("mk3_screw_noise"),
            *_spindle_stopped("mk3_screw_noise_sp0"),
            _c("百分表针退开接触，点【继续】三轴自动往返听声。",
               "请先把百分表针退离工件或取下百分表，确认 X/Y/Z 区域无干涉。脚本自动驱动 X/Y 各 50mm、Z 40mm 往返各 2 次供听声。"),
            *_move_machine("X", -30, "screw_x0", feed=800, tolerance=0.3),
            *[
                a for i in (1, 2) for a in (
                    _exec("move", {"axis": "X", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
                    _exec("move", {"axis": "X", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"screw_x_end{i}"),
                )
            ],
            *_move_machine("Y", -30, "screw_y0", feed=800, tolerance=0.3),
            *[
                a for i in (1, 2) for a in (
                    _exec("move", {"axis": "Y", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
                    _exec("move", {"axis": "Y", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"screw_y_end{i}"),
                )
            ],
            *_move_machine("Z", -25, "screw_z0", feed=400, tolerance=0.2),
            _exec("move", {"axis": "Z", "distance": -40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}),
            _exec("move", {"axis": "Z", "distance": 40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}, "screw_z_end"),
            _wf("state", "equals", "Idle", timeout_ms=10000, save_as="screw_move_idle"),
            *_yes_no("judge_screw_noise", "往返过程中丝杆是否无异响、运行平稳？"),
            *_end("mk3_screw_noise"),
        ], 240000, "continue"),
        _make_step("mk3_x_parallel", "X 轴与台面平行度（250mm ≤0.2mm）", _parallel_actions(
            "mk3_x_parallel", "X", -25, -250, "meas_par_x_a", "meas_par_x_b", "meas_par_x"), 180000, "continue"),
        _make_step("mk3_y_parallel", "Y 轴与台面平行度（180mm ≤0.2mm）", _parallel_actions(
            "mk3_y_parallel", "Y", -20, -180, "meas_par_y_a", "meas_par_y_b", "meas_par_y"), 180000, "continue"),
        shared["mk4_usb_charge"],
        _make_step("mk4_manual_calib", "手动对刀器信号（磁吸自动判定）", _manual_calib_signal_actions("mk4_manual_calib"),
                   180000, "continue", ["monitor:calib"]),
        _make_step("mk4_anchor_calib", "锚点 1 标定、重启保持与原点核验", _anchor_calib_actions("mk4_anchor_calib"), 360000, "stop"),
        _make_step("mk4_atc_toolrack", "ATC 刀架偏移自动回读（记录项）", _atc_toolrack_actions("mk4_atc_toolrack"), 90000, "continue"),
        shared["mk4_camera_calib"],
        _make_step("mk4_probe_tool", "装刀：有线探针 T0", _load_tool(
            "mk4_probe_tool", 0, "有线探针 T0（Probe）",
            "主轴当前为空刀（若夹头有遗留物请扶稳）；松刀前已到间隙位，请确认夹头周围干净。",
            "装入有线探针 T0 插到底并接好探针信号线（后续探针精度、M376 直线度与 AutoLevel 都用它）。"), 300000, "stop"),
        _make_step("mk4_probe_repeat", "有线探针精度初测（5 次极差 ≤0.02mm）", _probe_repeat_actions("mk4_probe_repeat"), 360000, "stop"),
        _make_step("mk4_x_straightness", "X 轴直线度校准（M376 ≤0.2mm）", _straightness_actions("mk4_x_straightness"), 900000, "stop"),
        _make_step("mk4_x_recheck", "X 轴直线度复检跳动（≤0.03mm）", _x_recheck_actions("mk4_x_recheck"), 180000, "stop"),
        _make_step("mk4_flatness", "台面平整度（5×5 AutoLevel ≤0.2mm）", _flatness_actions("mk4_flatness"), 600000, "continue"),
        _make_step("mk4_motor_block_x", "电机阻挡报警：X+ 阻挡", _motor_block_actions(
            "mk4_motor_block_x", "X", -10, -120, "G91G1X30F300", r"^(21|22)$", "正方向（X+）", "H=21 硬限位或 H=22 X 电机错误"), 360000, "stop"),
        _make_step("mk4_motor_block_y", "电机阻挡报警：Y+ 阻挡", _motor_block_actions(
            "mk4_motor_block_y", "Y", -10, -90, "G91G1Y30F300", r"^(21|23)$", "正方向（Y+）", "H=21 硬限位或 H=23 Y 电机错误"), 360000, "stop"),
        _make_step("mk4_motor_block_z", "电机阻挡报警：Z- 阻挡", _motor_block_actions(
            "mk4_motor_block_z", "Z", -40, None, "G91G1Z-20F200", r"^(21|24)$", "负方向（Z-）", "H=21 硬限位或 H=24 Z 电机错误"), 360000, "stop"),
        _make_step("mk4_axis_loose", "阻挡后三轴晃量检查（上电状态）", [
            *_ready("mk4_axis_loose"),
            *_yes_no("judge_axis_loose", "上电状态轻晃三轴，是否无明显晃量？",
                     "保持上电 Idle（电机保持），用手前后左右上下轻晃 X/Y/Z 三轴，无明显晃量选【是】。"),
            *_end("mk4_axis_loose"),
        ], 90000, "continue"),
        _make_step("mk4_leadscrew_comp", "三轴丝杆精度补偿（复检 ≤0.02mm）", _leadscrew_comp_actions("mk4_leadscrew_comp"), 900000, "continue"),
        _make_step("mk4_factory_defaults", "保存当前标定配置为出厂默认值", _factory_defaults_actions("mk4_factory_defaults"), 120000, "continue"),
        _make_step("mk4_finish_install", "收尾松刀取探针、拔 5 轴驱动装背板", _finish_install_actions("mk4_finish_install"), 420000, "stop"),
        _make_step("mk4_finish_home", "收尾复核、归零并回间隙位", _finish_home_actions("mk4_finish_home"), 300000, "stop"),
    ]

    ids = [s["id"] for s in steps]
    if len(ids) != len(set(ids)):
        raise AssertionError("步骤 id 重复")
    flow["steps"] = steps
    return flow


def compile_for_db(db_path: str, flow: dict) -> dict:
    return ref.compile_for_db(db_path, flow)


def update_database(db_path: str, script_id: int = SCRIPT_ID, *, dry_run: bool = False) -> dict[str, Any]:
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
        raise SystemExit(f"数据库 {db_path} 中找不到拆分来源脚本「{ATC_SOURCE_NAME}」")

    raw_def = json.loads(row["definition_json"])
    atc_raw = json.loads(atc_row["definition_json"])
    transformed = transform_flow(raw_def, atc_raw)
    compiled = compile_for_db(db_path, transformed)
    input_popups = sum(
        1 for s in transformed["steps"] for a in s["actions"]
        if a.get("type") == "input" and not a.get("optional_if_set")
    )
    info: dict[str, Any] = {
        "mode": "in-place",
        "script_id": script_id,
        "name": compiled["name"],
        "product_model": compiled["product_model"],
        "station_code": compiled.get("station_code", ""),
        "old_version": int(row["version"]),
        "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(compiled["steps"]),
        "input_popup_count": input_popups,
        "dry_run": dry_run,
    }
    if dry_run:
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), script_id, row["name"], int(row["version"]), raw_def, "atc-calibration-split",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (compiled["name"], compiled["product_model"], str(compiled.get("station_code") or ""),
             json_dumps(compiled), len(compiled["steps"]), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    info["new_version"] = int(row["version"]) + 1
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="按流程卡与 ATC 初测脚本完善「Makera A1S 校准标定（副本）」（id=22）")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="要原地更新的 scripts.id（默认 22）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并打印摘要，不写库")
    args = parser.parse_args()
    info = update_database(args.db, args.id, dry_run=args.dry_run)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
