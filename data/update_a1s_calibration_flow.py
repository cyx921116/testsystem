# -*- coding: utf-8 -*-
"""原地优化「Makera A1S 校准标定」（scripts.id=15，原地更新，不改 id=13/14/16）。

依据：Excel《MakeraA1S功能测试方案.xlsx》功能测试区 R9、R11~R14、R17~R20、R27~R28（另参考产线版判据），
Makera Studio 通讯日志、A1S v0.0.13.0.0.9 固件二进制/LPC 源码、以及
D:\\烧录器\\A1SFirmware-v0.0.13.0.0.9\\TFcard\\A1S 与 A1SATC 出厂配置（config.default / config.txt / factory.ini）。

Excel 精度与标定项逐条对应（方法与判据严格按 Excel）：
- R11 主轴跳动与垂直度：默认钨钢棒 T2，主轴 200 rpm、Z 下降 40（测完关闭主轴再相对上升 +40），
  径向跳动 ≤0.02mm（2 丝）；换加长钨钢棒 T3 后按 Excel 原命令 G91G1Z-50F200 分别测左右/前后 50mm 垂直度，
  上端与下端各录一次表读数，脚本算差值判 ≤0.2mm（百分表固定块不拆）。判超差前先停主轴/退回 Z，避免带转速或低位停留。
- R9 旋转轴（原流程保留项）：4 轴正/反 360°、回位差 ≤0.1°（产线判据），方向与箭头回位目视 yes_no；
  45° 贴标记设 A=0 → reset（固件延迟 3s 重启，sleep 4.5s 避开重启前旧 Idle）→ 归零 → 回 Work Origin 判 WPos A≈0；
  check_5th 用固件起始标记 + 结束 Idle 自动判（失败固件置 H=2 HALT）。进入后续大行程/探测前提示确认 4 轴工装无干涉或移开。
- R12 重复定位与回差：X/Y/Z 各 HOME 两次录入两次表读数，脚本算 |两次差| ≤0.015mm（1.5 丝）；
  HOME→Calibrate 两次取 TLO 差判自动对刀器回差 ≤0.015mm（前置确认主轴刀号 1~99 非空刀 T-1）；
  移动回差 X-/X+/Y-/Y+/Z-/Z+ 六项从安全起点按 ±10（Z ±5）mm 温和 F300 往返回起点，录带符号表读数取绝对值判 ≤0.015mm；
  丝杆异响先提示把百分表退离接触，脚本实际驱动 X/Y/Z 往返供操作员听声后用 yes_no 判，不再原地填 1/0。
- R13/R14 平行度：负坐标安全起点出发（X 从机械 -25 走 -250 到 -275；Y 从机械 -20 走 -180 到 -200，Excel 明确距离可取正负、
  进给 F1000），起点/终点各录一次表读数自动算差值判 ≤0.2mm；替代旧脚本从原点附近 move(+250)/move(+180) 直冲软限位的写法。
- R17 基础坐标参数标定与设置：补齐第 1 项后侧 USB 充电；第 2 项三轴移到中部附近、手动对刀器磁吸主轴夹头上侧，
  按基线自动判 probe.calib 按压翻转与松开恢复，测完提示取下磁铁与对刀器；第 3 项手动对刀器标定 Anchor1 + Apply + 重启后
  自动回读 anchor1_x/y（替代手抄，自动打印出报告），校验在软限位机械坐标域内，并设 Anchor1 偏移后回 Anchor1 验证机械坐标到位；
  第 4 项换 T0 探针后严格 HOME → 首次 Calibrate → 设 Z=0 → 连续 5 次 Calibrate，每次 TLO 打印进报告并算极差判 ≤0.02mm（2 丝）。
- R18 X 轴直线度校准与复检：清理台面、左右量块架大理石（精度面朝上、靠 Y 中心、避螺丝孔）、T0 接线装主轴并移到上方待测区后，
  严格按 Excel 下发裸 `M376`（自动 15 点探测补偿），判回显含 `succeed`、提取 Max deviation ≤0.2mm（与原脚本/固件 0.2mm 一致），
  并自动提取 `M376 Total Points` 数据块经 `write_local_file` 写入 `data/x_calidata/<SN>/x_calidata.txt` 与
  `data/x_calidata/x_calidata.txt`（完成 Excel 第 6 条 x_calidata.txt 存档要求且路径打印进报告）；
  复检按第 5 条百分表装 Z 托板贴大理石面观察行程跳动，录最大跳动差判 ≤0.03mm（沿用原脚本与 Excel ±0.03mm 口径），
  不擅自加未知 Z 高度下的大行程自动扫面。复检后调平前提示撤走大理石/量块/百分表。
- R19 台面平整度：原点设在 Anchor1 相对 0,0（set_work_origin 传回读的 anchor1_x/y，对应 G10 L2 P0 写 G54 偏移；
  旧脚本传 (0,0) 是设到机械零点而非 Anchor1），AutoLevel 用 5×5（I5 J5）：按 Anchor1 回读值动态算起点偏移使 25 个落点在
  机械 X≈-280~-30、Y≈-195~-70（旧 A380 B280 从负坐标起点正向走 380/280mm 会越过 X/Y 上限 0 撞软限位），
  探测前后各做一次间隙位抬 Z（M495 在刀号已是 T0 时脚本起始不抬 Z、结束为 AUTOMATION 也不自动回间隙位），
  自动提取 Max deviation 判 ≤0.5mm。
- R20 电机异常：X+ / Y+ / Z- 阻挡用低速 G1（F300/F200）而非旧脚本两次连发 G0，位置从安全中段起走；
  判进入 Alarm、H 码为硬限位 21 或对应轴电机错误（22/23/24，排除软限位 10）、主轴停转、急停引脚未触发；
  解除按 Kernel.h（21~24 属需 reset 组）先撤阻挡 → `reset`（3s 延迟重启）→ sleep 4.5s → 等 Idle → 显式 `$H` 回零
  （固件提示 After HALT you should HOME，旧脚本只 `$X` 且不回零就继续动轴）；阻挡后上电三轴晃量用 yes_no 判。
- R27/R28 收尾：Excel R27 明确“将当前所有已更改配置保存为出厂设置（DEFAULT）”，用 `config-default`（config.txt → config.default）
  并校验保存前后 anchor1_x 不变；不照搬功能初测副本的 `config_restore`（会把 config.default 覆盖回 config.txt 并冲掉刚标定的 Anchor1，
  真机/仿真器均如此）。去掉原脚本无后续 LED 测试用途的残留装刀步 mk2_led_tool（净增 mk4_usb_charge，总项数仍 41），
  收尾先松刀取下 T0 探针再提示关机拔 5 轴驱动、装两块钣金与重新上电，最后 yes_no 核对外观/钣金并归零回间隙位。

附注：排查中发现 12-20 日志里 1 秒返回的 M376/M495 调试运行，经 audit_logs 核实当时 carvera 通讯 SN 为 `Z1SIM0001`（内置仿真器），
并非真机固件特性，故不据此改动 Excel 指定的裸 `M376` 指令。
协议层配套改动：`CarveraProtocol` 新增本机沙箱写文件操作 `write_local_file`；`_wait_atc_done` 在 Done ATC 后吸收短尾帧并检查
错误/中断行（Studio 真机日志存在 `Done ATC` 同毫秒紧跟 `Aborted by halt` / `ERROR: No tool or probe tool!` 的实录，防止错误帧滞留污染下一条指令）。
仿真器仅补充 M496.3 更新机械坐标，不动既有 G10/M376 仿真约定。

用法：
    python data/update_a1s_calibration_flow.py                 # 原地更新 src/data/testsystem.db 中 id=15
    python data/update_a1s_calibration_flow.py --dry-run       # 只编译校验并打印摘要，不写库
    python data/update_a1s_calibration_flow.py --db <db路径> --id <scripts.id>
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

import update_a1s_initial_flow as ref  # noqa: E402

SCRIPT_ID = 15
TARGET_FLOW_NAME = "Makera A1S 校准标定"
FW_TARGET_VERSION = ref.FW_TARGET_VERSION

_t, _exec, _raw, _wf = ref._t, ref._exec, ref._raw, ref._wf
_a, _c, _in, _sleep, _p, _calc = ref._a, ref._c, ref._in, ref._sleep, ref._p, ref._calc
_ready, _end, _spindle_stopped, _m490, _set_tool_checked = (
    ref._ready, ref._end, ref._spindle_stopped, ref._m490, ref._set_tool_checked,
)
_IDLE_OK = "本项结束后设备应保持 Idle（出现 Alarm 说明有未处理报警）"
_AXIS_INDEX = {"X": "0", "Y": "1", "Z": "2", "A": "3"}


def _home_settle(tag: str, timeout_ms: int = 120000) -> list[dict]:
    return [
        _exec("home", {"timeout_ms": timeout_ms}),
        _exec("wait_motion", {"timeout_ms": timeout_ms, "settle_ms": 500, "poll_ms": 100}, f"{tag}_hm"),
        _a(f"{tag}_hm.state", "equals", "Idle", "归零及回间隙位运动结束后应回 Idle"),
    ]


def _goto_settle(target: str, tag: str, timeout_ms: int = 60000) -> list[dict]:
    return [
        _exec("goto", {"target": target, "timeout_ms": timeout_ms}),
        _sleep(400),
        _exec("wait_motion", {"timeout_ms": timeout_ms, "settle_ms": 500, "poll_ms": 100}, tag),
        _a(f"{tag}.state", "equals", "Idle", f"定位 {target} 完成后应回 Idle"),
    ]


def _move_machine(axis: str, target_mm: float, tag: str, feed: float = 600, tolerance: float = 0.1,
                  timeout_ms: int = 40000) -> list[dict]:
    """绝对机械坐标到位（协议内算差值、已到位免发零位移指令，并校验 TFcard 软限位范围）。"""
    return [
        _exec("move_machine", {
            "axis": axis, "position": target_mm, "feed": feed, "tolerance": tolerance,
            "timeout_ms": timeout_ms, "poll_ms": 50,
        }, f"{tag}_mv"),
        _a(f"{tag}_mv.state", "equals", "Idle", f"{axis} 移到机械坐标 {target_mm:g} 后应回 Idle"),
    ]


def _num_input(variable: str, message: str, lo: float, hi: float, unit: str = "mm") -> dict:
    return _in(variable, message, lo, hi, input_mode="number", unit=unit)


def _yes_no(variable: str, message: str) -> list[dict]:
    return [_in(variable, message, 0, 1, input_mode="yes_no"), _a(variable, "equals", 1, message)]


def _load_tool(sid: str, tool_no: int, item_label: str, before_msg: str, load_msg: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        _c(f"【换刀准备·目标 {item_label}】{before_msg}。准备好后点【继续】，脚本自动松刀 M490.2 并等回 Idle"),
        *_m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, f"{sid}_empty"),
        _c(f"【装刀提示·装入 {item_label}】{load_msg}。确认插到底并用手托稳后点【继续】，脚本自动夹紧 M490.1、等 Idle 并核验刀号"),
        *_m490("M490.1", f"{sid}_clamp", "M490.1 夹刀"),
        *_set_tool_checked(tool_no, f"{sid}_tool"),
        *_end(sid),
    ]


def _home_repeat_actions(sid: str, axis: str, v1: str, v2: str, vdiff: str, prompt: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c(prompt),
        *_home_settle(f"{sid}_h1", 120000),
        _num_input(v1, f"第 1 次归零到位：请读取百分表当前数值并输入（mm，带正负号均可，脚本自动求两次差值）", -2, 2),
        *_home_settle(f"{sid}_h2", 120000),
        _num_input(v2, f"第 2 次归零到位：请读取百分表当前数值并输入（mm），随后自动计算 |第2次−第1次|", -2, 2),
        _calc(vdiff, f"abs({_t(v1)} - {_t(v2)})"),
        _p(f"{axis} 轴两次归零读数 {_t(v1)} / {_t(v2)} mm，差值 {_t(vdiff)} mm（判据 ≤0.015mm）", f"{axis} 归零重复精度"),
        _a(vdiff, "between", [0, 0.015], f"{axis} 轴两次归零差值应 ≤0.015 mm（1.5 丝）"),
        *_end(sid),
    ]


def _backlash_actions(sid: str, axis: str, first_dist: float, start_mm: float, var: str, title: str) -> list[dict]:
    idx = _AXIS_INDEX[axis]
    second_dist = -first_dist
    back_tag = f"{sid}_back"
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *(_move_machine("Z", -10, f"{sid}_zlift", feed=300) if axis in {"X", "Y"} else []),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=300, tolerance=0.05),
        _exec("status", {}, f"{sid}_at_start"),
        _c(f"【{title}】{axis} 已移到安全起点（机械坐标约 {start_mm:g} mm，当前回读 {_t(f'{sid}_at_start.mpos.{idx}')} mm）。"
           f"请将百分表表针预压在该轴基准面并调零、确认前后 ±10mm（Z 向 ±5mm）无干涉后点【继续】自动往返回起点"),
        _exec("move", {"axis": axis, "distance": first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}),
        _exec("move", {"axis": axis, "distance": second_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}, back_tag),
        _sleep(300),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_idle"),
        _num_input(var, f"已返回起点：请输入百分表当前读数（mm，正负号直接填，脚本自动取绝对值；回差判据 ≤0.015mm）", -0.5, 0.5),
        _calc(f"{var}_abs", f"abs({_t(var)})"),
        _p(f"{title}：表读数 {_t(var)} mm，绝对回差 {_t(f'{var}_abs')} mm（≤0.015mm 合格）", title),
        _a(f"{var}_abs", "between", [0, 0.015], f"{title}应 ≤0.015 mm（1.5 丝）"),
        *_end(sid),
    ]


def _motor_block_actions(sid: str, axis: str, start_z: float, start_axis: float | None,
                         cmd: str, halt_pattern: str, dir_label: str, code_hint: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
    ]
    if axis != "Z":
        actions += _move_machine("Z", start_z, f"{sid}_zpos", feed=300, tolerance=0.2)
    else:
        actions += _move_machine("Z", start_z, f"{sid}_zpos", feed=300, tolerance=0.2)
    if start_axis is not None:
        actions += _move_machine(axis, start_axis, f"{sid}_xpos", feed=500, tolerance=0.2)
    actions += [
        _c(f"【{axis} 轴 {dir_label} 阻挡报警】机器已移到安全起始位置。请在 {axis} 轴 {dir_label} 运动前方约 5~20mm 处固定阻挡工装"
           f"（{code_hint}；不要直接卡在硬限位开关外侧，Z 向不要用 T0 探针针尖硬顶金属块）。"
           f"点【继续】后脚本下发低速 `{cmd}`（最多走 30/20mm 缓进挤压，触发即停）"),
        {"type": "send", "data": cmd, "encoding": "text"},
        _wf("state", "equals", "Alarm", timeout_ms=20000, poll_ms=100, save_as=f"{sid}_alarm"),
        _a(f"{sid}_alarm.state", "equals", "Alarm", f"{axis}{dir_label} 阻挡后应进入 Alarm"),
        _a(f"{sid}_alarm.halt_reason", "regex", halt_pattern,
           f"{axis}{dir_label} 阻挡停机原因码不符（期望 {halt_pattern}，即硬限位 21 或本轴电机错误码，排除软限位 10 等）"),
        _a(f"{sid}_alarm.spindle.current", "lte", 50, "阻挡报警后主轴转速应降到 50 rpm 以下"),
        _exec("diagnose", {}, f"{sid}_dg"),
        _a(f"{sid}_dg.estop", "equals", 0, "电机/限位阻挡报警时急停引脚信号应为 0（未按急停）"),
        _p(f"state={_t(f'{sid}_alarm.state')}，H={_t(f'{sid}_alarm.halt_reason')}，主轴={_t(f'{sid}_alarm.spindle.current')} rpm", f"{axis}{dir_label} 阻挡报警实测"),
        _c("已确认阻挡报警：请现在**撤除阻挡工装**并确认该轴恢复路径无障碍后点【继续】，脚本执行整机 reset 并重新回零"),
        _exec("reset", {"timeout_ms": 15000}),
        _sleep(4500),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as=f"{sid}_reboot_idle"),
        _a(f"{sid}_reboot_idle.state", "equals", "Idle", "reset 重启后机器通讯应恢复并回到 Idle"),
        *_home_settle(f"{sid}_rehome", 120000),
        *_end(sid),
    ]
    return actions


# ---------- 各组动作 ----------

def _spindle_runout_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0_pre"),
        *_home_settle(f"{sid}_home", 120000),
        _exec("move", {"axis": "Z", "distance": -40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_down"),
        _a("runout_down.state", "equals", "Idle", "Z 轴下降 40mm 后应回 Idle"),
        _c("【主轴径向跳动】Z 已下降 40mm：请将百分表表针轻压在默认钨钢棒 T2 外圆上并预压/调零，"
           "手离开主轴后点【继续】，脚本自动启动主轴 200 rpm 并稳定转速"),
        _exec("spindle_speed", {
            "rpm": 200, "expected": [150, 280], "tolerance": 40, "samples": 3, "poll_ms": 300, "timeout_ms": 20000,
        }, "sp_run"),
        _a("sp_run.rpm", "between", [150, 280], "主轴 200 转稳定转速应在 150~280 rpm"),
        _a("sp_run.state", "equals", "Idle", "200 转稳定运转时设备状态应为 Idle"),
        _p(_t("sp_run.rpm"), "主轴 200 转实测转速（rpm）"),
        _num_input("meas_runout", "主轴正以约 200 转运转：请读取百分表径向最大与最小读数差（mm，应 ≤0.02）后输入", 0, 0.5),
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=15000, save_as="sp_run_stop"),
        _a("sp_run_stop.spindle.current", "lte", 50, "关闭主轴后转速应降到 50 rpm 以下"),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_up"),
        _a("runout_up.state", "equals", "Idle", "按方案关闭主轴后 Z 轴上升 40mm 应回 Idle"),
        *_end(sid),
        _a("meas_runout", "between", [0, 0.02], "主轴径向跳动应在 2 丝以内（≤0.02 mm）"),
    ]


def _squareness_actions(sid: str, v_top: str, v_bot: str, v_diff: str, direction_prompt: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c(f"【垂直度测量·{direction_prompt}】请确认百分表固定块不拆、表针按「{direction_prompt}」预压对准加长钨钢棒 T3，"
           f"准备好后点【继续】，脚本先记录上端表读，再按 Excel 命令 `G91G1Z-50F200` 下移 50mm 记录下端表读，最后升回 50mm"),
        _num_input(v_top, "移动前上端位置：请读取并输入百分表当前数值（mm，带正负号均可）", -20, 20),
        _exec("move", {"axis": "Z", "distance": -50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zdown"),
        _a(f"{sid}_zdown.state", "equals", "Idle", "G91G1Z-50F200 执行完成后应回 Idle"),
        _num_input(v_bot, "下移 50mm 后下端位置：请读取并输入百分表当前数值（mm），随后脚本自动上升 50mm", -20, 20),
        _calc(v_diff, f"abs({_t(v_bot)} - {_t(v_top)})"),
        _exec("move", {"axis": "Z", "distance": 50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zup"),
        _a(f"{sid}_zup.state", "equals", "Idle", "Z 轴上升 50mm 恢复后应回 Idle"),
        _p(f"{direction_prompt}：上端读数 {_t(v_top)}，下端读数 {_t(v_bot)}，5cm 垂直度误差 {_t(v_diff)} mm（≤0.2mm）", "垂直度结果"),
        _a(v_diff, "between", [0, 0.2], f"{direction_prompt} Z 轴垂直度（移动 5 厘米）误差应在 0.2mm 内"),
        *_end(sid),
    ]


def _parallel_actions(sid: str, axis: str, start_mm: float, dist: float, v_start: str, v_end: str, v_diff: str) -> list[dict]:
    span_label = f"{abs(dist):g}mm"
    after = _move_machine("Z", -15, f"{sid}_zsafe_after", feed=400, tolerance=0.2) if axis == "Y" else []
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=600, tolerance=0.2),
        _c(f"【{axis} 轴平行度】{axis} 已移到测量起点（机械坐标约 {start_mm:g}mm）。请确认百分表压在台面铝板有效测量面上、"
           f"预压适中，且沿测量方向行程 {span_label} 路径无干涉（避开螺丝孔与台边台阶），点【继续】记录起点读数"),
        _num_input(v_start, f"起点读数（{axis}≈{start_mm:g}mm）：输入当前百分表数值（mm）", -20, 20),
        _exec("move", {"axis": axis, "distance": dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}),
        _num_input(v_end, f"终点读数（{axis} 已走 {dist:g}mm）：输入当前百分表数值（mm），随后脚本自动退回起点", -20, 20),
        _exec("move", {"axis": axis, "distance": -dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_back_idle"),
        _calc(v_diff, f"abs({_t(v_end)} - {_t(v_start)})"),
        _p(f"{axis} 平行度起止表读 {_t(v_start)} / {_t(v_end)}，差值 {_t(v_diff)} mm（{span_label} 内应 ≤0.2mm）", f"{axis} 平行度"),
        *after,
        _a(v_diff, "between", [0, 0.2], f"{axis} 轴与台面平行度在 {span_label} 内应 ≤0.2 mm"),
        *_end(sid),
    ]


def _probe_repeat_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        _c("【有线探针精度准备】探针 T0 已装夹接线；请确认自动对刀器顶面清洁无碎屑、探针到对刀器位置的路径无障碍物"
           "（台面百分表/磁座已避让），点【继续】自动执行 HOME → 基准 Calibrate → 设 Z=0 → 连续 5 次 Calibrate"),
        *_home_settle(f"{sid}_home", 120000),
        _exec("calibrate_tool", {"timeout_ms": 120000}),
        _exec("status", {}, f"{sid}_base"),
        _a(f"{sid}_base.state", "equals", "Idle", "基准 Calibrate（Done ATC）后设备应回 Idle"),
        _a(f"{sid}_base.tool.tlo", "exists", None, "基准 Calibrate 未回读到有效 TLO"),
        _p(_t(f"{sid}_base.tool.tlo"), "基准 Calibrate 后 TLO"),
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
            _a(f"{tag}.state", "equals", "Idle", f"第 {i} 次 Calibrate 后设备应回 Idle"),
            _a(f"{tag}.tool.tlo", "exists", None, f"第 {i} 次 Calibrate 未回读 TLO"),
            _p(_t(f"{tag}.tool.tlo"), f"第 {i} 次 TLO"),
        ]
        refs.append(_t(f"{tag}.tool.tlo"))
    actions += [
        _calc("meas_probe5_range", f"max({', '.join(refs)}) - min({', '.join(refs)})"),
        _p(_t("meas_probe5_range"), "5 次 Calibrate TLO 极差（mm）"),
        *_end(sid),
        _a("meas_probe5_range", "between", [0, 0.02], "有线探针 5 次 Calibrate TLO 极差应 ≤0.02 mm（2 丝）"),
    ]
    return actions


def _straightness_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_home_settle(f"{sid}_home", 120000),
        _exec("set_tool_number", {"tool": 0}),
        *_set_tool_checked(0, f"{sid}_tool"),
        *_move_machine("Z", -5, f"{sid}_zsafe", feed=300, tolerance=0.2),
        *_move_machine("X", -150, f"{sid}_xover", feed=600, tolerance=0.3),
        *_move_machine("Y", -120, f"{sid}_yover", feed=600, tolerance=0.3),
        _c("【X 直线度校准准备（Excel R18 步骤 1~3）】主轴已在安全高度移到中部大理石区域上方（X≈-150, Y≈-120, Z≈-5）。请核对：① 清理台面铝板无异物；"
           "② 在台面板左右两端放两个相同厚度量块（精度面朝上、尽量靠近 Y 方向中心、避开螺丝孔），在量块上放大理石直尺（精度面朝上）；"
           "③ 有线探针 T0 已接好信号线并装在主轴上（当前刀号已设 T0），且主轴已移动到**大理石上方待测区域**。"
           "确认无误后点【继续】，脚本按方案在 MDI 等价下发裸 `M376`（自动 15 点探测并补偿）"),
        _raw("M376", timeout_ms=600000, save_as="m376", include_info=True),
        _p(_t("m376"), "M376 执行完整回显"),
        _a("m376", "contains", "succeed", "M376 命令执行后应报告“succeed”（固件报错或异常时协议层会直接抛错）"),
        {
            "type": "extract", "source": "${m376}",
            "pattern": r"Max deviation between highest and lowest:\s*([0-9]+(?:\.[0-9]+)?)",
            "variable": "meas_m376_dev", "value_type": "number",
        },
        _p("Max deviation：${meas_m376_dev} mm", "M376 最大偏差"),
        _a("meas_m376_dev", "between", [0, 0.2], "M376 最大偏差应在 0.2mm 内（与固件 0.2mm 硬阈值及原判据一致）"),
        {
            "type": "extract", "source": "${m376}",
            "pattern": r"(?s)(M376 Total Points:.*?)(?:\r?\nok\s*)?$",
            "variable": "m376_total_block", "group": 1, "value_type": "text",
        },
        {
            "type": "extract", "source": "${sn}", "pattern": r"[A-Za-z0-9_-]+",
            "variable": "m376_sn_dir", "group": 0, "value_type": "text", "default": "unknown",
        },
        _exec("write_local_file", {
            "path": f"{_t('m376_sn_dir')}/x_calidata.txt", "content": _t("m376_total_block"),
        }, "m376_archive_file"),
        _exec("write_local_file", {
            "path": "x_calidata.txt", "content": _t("m376_total_block"),
        }, "m376_latest_file"),
        _p(f"已自动保存到：{_t('m376_archive_file.path')}（最新副本：{_t('m376_latest_file.path')}）", "x_calidata.txt 已保存（第 6 项）"),
        _p(_t("m376_total_block"), "M376 Total Points 归档内容"),
        _a("m376_archive_file.path", "exists", None, "x_calidata.txt 归档文件未生成"),
        *_goto_settle("clearance", f"{sid}_end_clear", 60000),
        *_end(sid),
    ]


def _x_recheck_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("【X 直线度复检（Excel R18 步骤 5）】请将百分表安装在 Z 轴托板上，利用表架/表针微调让表针靠在大理石上表面并预压（无需移动机床 Z）。"
           "点【继续】后脚本自动驱动 X 在机械坐标 -30→-270→-30mm 区间往返一次（F1000），请眼睛盯表记录全程最大与最小读数差"),
        *_move_machine("X", -30, f"{sid}_xa", feed=600, tolerance=0.3),
        _exec("move", {"axis": "X", "distance": -240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xout"),
        _exec("move", {"axis": "X", "distance": 240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xback"),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as=f"{sid}_idle"),
        _num_input("meas_x_recheck", "X 往返复检结束：请输入刚才观察到的百分表最大变化量（mm，判据在 ±0.03mm 内，录入 ≤0.03）", 0, 1),
        *_end(sid),
        _a("meas_x_recheck", "between", [0, 0.03], "复检百分表跳动应在 ±0.03mm 内（≤0.03mm）"),
    ]


def _flatness_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("【AutoLevel 前台面清理】请**取走台面上的大理石直尺、两块量块以及百分表/磁座**，清理并确认台面铝板整洁无异物；"
           "有线探针 T0 保持装夹并接好探针线，点【继续】自动抬 Z 到间隙位、设 Anchor1 工作原点并做 5×5 调平"),
        _exec("set_tool_number", {"tool": 0}),
        *_set_tool_checked(0, f"{sid}_tool"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "flat_anc_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "flat_anc_y"),
        _exec("set_work_origin", {"x": _t("flat_anc_x"), "y": _t("flat_anc_y")}),
        _calc("m495_x", f"round(-280 - ({_t('flat_anc_x')}))"),
        _calc("m495_y", f"round(-195 - ({_t('flat_anc_y')}))"),
        _p(f"Anchor1=({_t('flat_anc_x')}, {_t('flat_anc_y')})，M495 工作起点偏移 X={_t('m495_x')} Y={_t('m495_y')}，"
           f"A=250 B=125 I5 J5 H5 → 25 个落点机械 X≈-280~-30、Y≈-195~-70（均在软限位及 140mm 工作 Y 区内）", "调平网格参数"),
        _raw(f"M495 X{_t('m495_x')}Y{_t('m495_y')}O0F0A250B125I5J5H5",
             timeout_ms=300000, save_as="m495", include_info=True),
        _p(_t("m495"), "M495 自动调平完整回显"),
        _a("m495", "contains", "Auto leveling", "M495 未进入 Auto leveling 脚本（可能未回零、刀号状态不符或被拒入队）"),
        _a("m495", "contains", "Max deviation between highest and lowest:", "AutoLevel 未返回台面最大偏差"),
        _a("m495", "not_contains", "Finding bed failed", "AutoLevel 寻面失败（Finding bed failed），检查探针高度/信号与台面清洁"),
        _a("m495", "not_contains", "Need at least", "AutoLevel 网格参数未满足固件要求"),
        {
            "type": "extract", "source": "${m495}",
            "pattern": r"Max deviation between highest and lowest:\s*([0-9]+(?:\.[0-9]+)?)",
            "variable": "meas_flat_dev", "value_type": "number",
        },
        _p("台面最大偏差：${meas_flat_dev} mm（判据 ≤0.5mm）", "台面平整度最大偏差"),
        *_goto_settle("clearance", f"{sid}_post_clear", 60000),
        *_end(sid),
        _a("meas_flat_dev", "between", [0, 0.5], "台面 AutoLevel 最大偏差应 ≤0.5 mm"),
    ]


def _anchor_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "anc_old_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "anc_old_y"),
        _p(f"标定前配置回读：anchor1_x={_t('anc_old_x')}，anchor1_y={_t('anc_old_y')}", "锚点 1 标定前值"),
        _c("【锚点 1 标定（Excel R17 第 3 条）】请用手动对刀器标定锚点 1 位置并配置到系统 `coordinate.anchor1_x`、`coordinate.anchor1_y`，"
           "配置后点击 **Apply** 生效，并**重启机器**、等自动归零结束且本系统重连后点【继续】。"
           "脚本自动回读重启后的 Anchor1 标定值（记入报告，无需手抄），并验证设原点后回到 Anchor1 的位置正确"),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as=f"{sid}_boot_idle"),
        _a(f"{sid}_boot_idle.state", "equals", "Idle", "重启归零后设备应回 Idle"),
        _exec("wait_motion", {"timeout_ms": 60000, "settle_ms": 500, "poll_ms": 100}, f"{sid}_boot_mv"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "anc_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "anc_y"),
        _p(f"锚点 1 回读标定值：锚点1-X = {_t('anc_x')} mm，锚点1-Y = {_t('anc_y')} mm", "锚点 1-X / 锚点 1-Y（重启后回查）"),
        _a("anc_x", "between", [-302, 0], "锚点 1-X 机械坐标应在行程范围 -302~0 mm 内"),
        _a("anc_y", "between", [-212, 0], "锚点 1-Y 机械坐标应在行程范围 -212~0 mm 内"),
        _exec("set_work_origin", {"x": _t("anc_x"), "y": _t("anc_y")}),
        *_goto_settle("anchor1", f"{sid}_goto_anc", 90000),
        _exec("status", {}, f"{sid}_pos"),
        _calc(f"{sid}_dx", f"abs(({_t(f'{sid}_pos.mpos.0')}) - ({_t('anc_x')}))"),
        _calc(f"{sid}_dy", f"abs(({_t(f'{sid}_pos.mpos.1')}) - ({_t('anc_y')}))"),
        _a(f"{sid}_dx", "lte", 2, "设原点后回 Anchor1 的 X 机械坐标与标定值偏差过大（应 <2mm）"),
        _a(f"{sid}_dy", "lte", 2, "设原点后回 Anchor1 的 Y 机械坐标与标定值偏差过大（应 <2mm）"),
        _p(f"回 Anchor1 位置：MPos X={_t(f'{sid}_pos.mpos.0')} Y={_t(f'{sid}_pos.mpos.1')}，WPos X={_t(f'{sid}_pos.wpos.0')} Y={_t(f'{sid}_pos.wpos.1')}", "Anchor1 原点位置核验"),
        *_goto_settle("clearance", f"{sid}_back_clear", 60000),
        *_end(sid),
    ]


def _manual_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", -50, f"{sid}_zm", feed=300, tolerance=0.2),
        *_move_machine("X", -150, f"{sid}_xm", feed=600, tolerance=0.3),
        *_move_machine("Y", -106, f"{sid}_ym", feed=600, tolerance=0.3),
        _exec("diagnose", {}, "dg_mc_base"),
        _p(f"按压前基线：probe.calib={_t('dg_mc_base.probe.calib')}，probe.probe={_t('dg_mc_base.probe.probe')}", "手动对刀器基线"),
        _c(f"【手动对刀器信号】三轴已移到中部附近（X≈-150, Y≈-106, Z≈-50，机床坐标负域中部高度）。"
           f"请把**手动对刀器磁座吸附在主轴夹头上侧**，按压其触头并保持不动后点【继续】自动判定信号翻转"),
        _wf("probe.calib", "not_equals", _t("dg_mc_base.probe.calib"), source="diagnose", timeout_ms=10000, poll_ms=30, save_as="dg_mc1"),
        _a("dg_mc1.probe.calib", "not_equals", _t("dg_mc_base.probe.calib"), "按压手动对刀器后 probe.calib 信号未相对基线翻转"),
        _c("已检测到对刀器信号翻转：请**松开触头**保持不动，点【继续】自动确认恢复基线"),
        _wf("probe.calib", "equals", _t("dg_mc_base.probe.calib"), source="diagnose", timeout_ms=10000, poll_ms=30, save_as="dg_mc0"),
        _a("dg_mc0.probe.calib", "equals", _t("dg_mc_base.probe.calib"), "松开手动对刀器后信号未恢复基线值"),
        _p(f"信号变化：{_t('dg_mc_base.probe.calib')}→{_t('dg_mc1.probe.calib')}→{_t('dg_mc0.probe.calib')}", "手动对刀器信号"),
        _c("信号验证通过：请**取下磁铁/手动对刀器与连线**，确认夹头周围无遗留物后点【继续】进入锚点 1 标定"),
        *_end(sid),
    ]


def _screw_noise_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c("【丝杆异响听声准备】请先把百分表表针**退开脱离工件接触**（避免大行程往返打弯表针）或取下百分表，"
           "确认 X/Y/Z 往返区域无干涉后点【继续】。脚本将自动驱动 X/Y 各 50mm、Z 40mm 往返各 2 次供听声（约半分钟）"),
        *_move_machine("X", -30, f"{sid}_x0", feed=800, tolerance=0.3),
    ]
    for i in (1, 2):
        actions += [
            _exec("move", {"axis": "X", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
            _exec("move", {"axis": "X", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"{sid}_x_end{i}"),
        ]
    actions += _move_machine("Y", -30, f"{sid}_y0", feed=800, tolerance=0.3)
    for i in (1, 2):
        actions += [
            _exec("move", {"axis": "Y", "distance": -50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}),
            _exec("move", {"axis": "Y", "distance": 50, "feed": 1000, "tolerance": 0.3, "timeout_ms": 30000}, f"{sid}_y_end{i}"),
        ]
    actions += [
        *_move_machine("Z", -25, f"{sid}_z0", feed=400, tolerance=0.2),
        _exec("move", {"axis": "Z", "distance": -40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 600, "tolerance": 0.2, "timeout_ms": 30000}, f"{sid}_z_end"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_move_idle"),
    ]
    actions += _yes_no("judge_screw_noise", "刚才 X/Y/Z 自动往返过程中丝杆无异响、运行平稳？（是=合格）")
    actions += [*_end(sid)]
    return actions


def _factory_defaults_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        _c("【保存标定后的出厂默认值】Excel 要求将当前已标定配置保存为出厂设置（DEFAULT）。点【继续】脚本执行 "
           "`config-default`（把 /sd/config.txt 复制保存为 /sd/config.default），并回读校验 Anchor1 参数未被覆盖"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_before"),
        _exec("config_default", {}),
        _sleep(1000),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as="fd_idle"),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "fd_anc_after"),
        _calc("fd_anc_delta", f"abs(({_t('fd_anc_before')}) - ({_t('fd_anc_after')}))"),
        _a("fd_anc_delta", "lte", 0.001, "保存 DEFAULT 后 anchor1_x 配置被意外改动"),
        _exec("config_get", {"key": "stop_on_cover_open"}, "fd_cfg"),
        _p(f"已保存 /sd/config.default；anchor1_x={_t('fd_anc_after')} 保持，stop_on_cover_open={_t('fd_cfg')}", "出厂默认保存回读"),
        _a("fd_cfg", "exists", None, "回读 stop_on_cover_open 配置失败"),
        _a("fd_cfg", "regex", r"(?i)^(true|false)$", "stop_on_cover_open 应为 true/false"),
        *_end(sid),
    ]


def _finish_install_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_goto_settle("clearance", f"{sid}_clear", 60000),
        _c("【收尾松刀准备】主轴当前为有线探针 T0（若不是探针请用手扶稳当前夹持物）。点【继续】自动松刀 M490.2 并标记空刀"),
        *_m490("M490.2", "fin_loose", "收尾松刀 M490.2"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, "fin_tool_empty"),
        _c("请**取下主轴上的有线探针 T0 并收好连线**（确认主轴已空刀），然后按方案收尾："
           "① **关机断电**；② 拔掉 **5 轴 8825 驱动**（只保留 4 轴驱动）；③ 安装 **A1S 主轴外罩上盖钣金** 与 "
           "**外框上背板钣金**；④ **重新上电开机**并等机器启动完成后点【继续】（脚本自动等通讯与 Idle 恢复）"),
        _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="fin_install_idle"),
        _a("fin_install_idle.state", "equals", "Idle", "重新上电后机器通讯应恢复且状态回 Idle"),
        *_end(sid),
    ]


def _finish_home_calib_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid, timeout_ms=60000),
        *_yes_no("judge_finish_ok", "收尾复核：5 轴 8825 驱动已拔掉（仅留 4 轴驱动），两块新钣金已装好且无划痕/污点/掉漆/变形？（是=合格）"),
        _c("确认主轴已空刀、台面工具已清走且机内无人手后点【继续】，脚本自动做收尾归零并回到间隙位"),
        *_home_settle(f"{sid}_home", 120000),
        _p(f"归零后机械坐标：{_t(f'{sid}_home_hm.mpos.0')}, {_t(f'{sid}_home_hm.mpos.1')}, {_t(f'{sid}_home_hm.mpos.2')}", "收尾机械坐标"),
        *_goto_settle("clearance", f"{sid}_final_clear", 60000),
        *_end(sid),
    ]


# ---------- 组装流程 ----------

def _step_specs() -> list[tuple[str, str, list[dict], int, str]]:
    specs: list[tuple[str, str, list[dict], int, str]] = [
        ("mk1_precheck", "在线预检与解锁", ref._precheck_actions(), 90000, "stop"),
        ("mk1_home", "上电归零", [
            *_ready("mk1_home"), *_home_settle("mk1_home", 120000),
            _a("mk1_home_hm.mpos.0", "exists", None, "归零后缺少 X 机械坐标"),
            _a("mk1_home_hm.mpos.1", "exists", None, "归零后缺少 Y 机械坐标"),
            _a("mk1_home_hm.mpos.2", "exists", None, "归零后缺少 Z 机械坐标"),
            _p(f"{_t('mk1_home_hm.mpos.0')}, {_t('mk1_home_hm.mpos.1')}, {_t('mk1_home_hm.mpos.2')}", "归零后机械坐标 X,Y,Z"),
            *_end("mk1_home"),
        ], 180000, "stop"),
        ("mk1_fw_upgrade", f"固件版本核验（{FW_TARGET_VERSION}）", [
            *_ready("mk1_fw_upgrade"),
            _exec("version", {}, "fw_ver_before"),
            _p(_t("fw_ver_before"), "升级前固件版本"),
            _c(f"当前固件为 {_t('fw_ver_before')}，目标版本 {FW_TARGET_VERSION}。已是目标版本直接点【继续】；"
               f"不是请在 Makera Studio 升级固件并重启、待本系统重连机器后点【继续】，脚本自动核验升级后版本"),
            _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=500, save_as="fw_after_idle"),
            _a("fw_after_idle.state", "equals", "Idle", "固件升级/重启后机器应回到 Idle"),
            _exec("version", {}, "fw_ver_new"),
            _p(_t("fw_ver_new"), "升级后回读固件版本"),
            _a("fw_ver_new", "equals", FW_TARGET_VERSION, f"升级后固件版本应为 {FW_TARGET_VERSION}（断言读升级后的 fw_ver_new）"),
            *_end("mk1_fw_upgrade"),
        ], 180000, "stop"),
        ("mk2_runout_tool", "装工装：百分表与默认钨钢棒 T2", _load_tool(
            "mk2_runout_tool", 2, "默认钨钢棒 T2（带套环）",
            "主轴若有遗留刀具请先用手扶稳（空刀忽略）；注意先抬 Z 已到间隙位，请一并准备固定百分表的磁座/表架",
            "先把百分表吸在台面固定块上（表针稍后对准棒外圆），再把默认钨钢棒 T2 插入主轴夹头插到底")
        , 300000, "stop"),
        ("mk2_spindle_runout", "主轴径向跳动（200 转 ≤0.02mm）", _spindle_runout_actions("mk2_spindle_runout"), 240000, "stop"),
        ("mk2_square_tool", "装工装：加长钨钢棒 T3（垂直度）", _load_tool(
            "mk2_square_tool", 3, "加长钨钢棒 T3",
            "主轴当前是刚做完径向跳动的默认钨钢棒 T2，请用手扶稳防掉落；百分表固定块按方案保留不拆",
            "换入加长钨钢棒 T3 插到底，百分表固定块保持不拆")
        , 300000, "stop"),
        ("mk2_squareness_x", "Z 轴垂直度：左右（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_x", "meas_sq_x_top", "meas_sq_x_bot", "meas_sq_x", "左右方向"), 180000, "stop"),
        ("mk2_squareness_y", "Z 轴垂直度：前后（50mm ≤0.2mm）", _squareness_actions(
            "mk2_squareness_y", "meas_sq_y_top", "meas_sq_y_bot", "meas_sq_y", "前后方向"), 180000, "stop"),
        ("mk2_rotary_360", "4 轴正反 360°（回位 ≤0.1°）", [
            *_ready("mk2_rotary_360"),
            *_move_machine("Z", -5, "rot_pre_z", feed=300, tolerance=0.2),
            _c("【旋转轴工装接入】垂直度/跳动已完成：请**取下百分表及表架**（不得留在台面上），主轴上的加长棒确认不干涉；"
               "按方案关机断电接好 4 轴工装后开机（已接好可直接确认），在卡盘贴好指向主轴箱中心的箭头标签。"
               "点【继续】自动全轴回零并正转 360°、再反转 360°"),
            *_home_settle("rot360_home", 120000),
            _exec("status", {}, "rot0"),
            _a("rot0.mpos.3", "exists", None, "4 轴归零后未读到 A 轴机械坐标"),
            _p(_t("rot0.mpos.3"), "A 轴归零基准机械坐标"),
            _exec("move", {"axis": "A", "distance": 360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_fwd"),
            _a("rot_fwd.state", "equals", "Idle", "A 正转 360° 后应回 Idle"),
            _p(_t("rot_fwd.mpos.3"), "正转 360° 后 A 机械坐标"),
            _exec("move", {"axis": "A", "distance": -360, "feed": 1500, "tolerance": 0.1, "timeout_ms": 90000, "poll_ms": 100}, "rot_back"),
            _exec("status", {}, "rot_back_st"),
            _a("rot_back_st.state", "equals", "Idle", "A 反转 360° 后应回 Idle"),
            _calc("rot_home_err", f"abs(({_t('rot_back_st.mpos.3')}) - ({_t('rot0.mpos.3')}))"),
            _p(f"反转 360° 回位偏差：{_t('rot_home_err')}°", "4 轴回位误差"),
            _a("rot_home_err", "lte", 0.1, "正反 360° 后 A 回原位误差应 ≤0.1°"),
            *_end("mk2_rotary_360"),
        ], 240000, "stop"),
        ("mk2_rotary_visual", "旋转方向与箭头回位目视", [
            *_ready("mk2_rotary_visual"),
            *_yes_no("judge_rot_dir", "目视确认：正反转方向符合右手螺旋定则，且卡盘箭头已回到初始指向？（是=合格）"),
            *_end("mk2_rotary_visual"),
        ], 60000, "continue"),
        ("mk2_rotary_rehome", "4 轴 45° 设 A=0 重启回 Work Origin", [
            *_ready("mk2_rotary_rehome"),
            _exec("move", {"axis": "A", "distance": 45, "feed": 900, "tolerance": 0.1, "timeout_ms": 30000}, "rot45"),
            _a("rot45.state", "equals", "Idle", "A 转到 45° 后应回 Idle"),
            _c("卡盘箭头已随 A 轴转过 45°：请在箭头**当前所指的物理位置贴好标记线**（作为回位基准），点【继续】脚本将当前位置设为 A=0 "
               "（写 EEPROM）并执行 Reset 重启、重新回零后回 Work Origin"),
            _exec("set_work_position", {"axis": "A", "value": 0}),
            _wf("wpos.3", "between", [-0.1, 0.1], timeout_ms=8000, save_as="rot_w0"),
            _a("rot_w0.wpos.3", "between", [-0.1, 0.1], "设置后 A 工作坐标应为 0"),
            _exec("reset", {"timeout_ms": 15000}),
            _sleep(4500),
            _wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="rot_rs_idle"),
            _a("rot_rs_idle.state", "equals", "Idle", "Reset 重启（3 秒延迟）后设备应恢复并回 Idle"),
            *_home_settle("rot_rs_home", 120000),
            *_goto_settle("work_origin", "rot_goto_origin", 90000),
            _exec("status", {}, "rot_origin"),
            _a("rot_origin.wpos.3", "between", [-0.1, 0.1], "回 Work Origin 后 A 工作坐标应在 0±0.1° 内"),
            _p(f"回 Work Origin 后 A：WPos={_t('rot_origin.wpos.3')}°，MPos={_t('rot_origin.mpos.3')}", "A 回工作原点坐标"),
            *_end("mk2_rotary_rehome"),
        ], 300000, "continue"),
        ("mk2_rotary_rehome_visual", "回工作原点箭头对准目视", [
            *_ready("mk2_rotary_rehome_visual"),
            *_yes_no("judge_rot_rehome", "目视确认：回到 Work Origin 后卡盘箭头与刚才贴的标记对准（误差 ≤0.1°）？（是=合格）"),
            *_end("mk2_rotary_rehome_visual"),
        ], 60000, "continue"),
        ("mk2_5th_axis", "5 轴功能与零点开关（check_5th）", [
            *_ready("mk2_5th_axis"),
            *_spindle_stopped("mk2_5th_axis_sp0"),
            _c("【5 轴功能测试】按方案使用 4 轴工装测试 5 轴：请确认 5 轴驱动已接好、零点开关与运动路径无干涉，"
               "点【继续】自动执行 `check_5th`（正转找零点后反转回位）。若失败机器会置 H=2 告警，可在重试时按提示处理"),
            _raw("check_5th", timeout_ms=30000, save_as="chk5_head", include_info=True),
            _p(_t("chk5_head"), "check_5th 启动回显"),
            _a("chk5_head", "contains", "check_5th beginning", "check_5th 未输出 beginning（机器配置未开启 5 轴测试权限或固件不支持）"),
            _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=100, save_as="chk5_idle"),
            _a("chk5_idle.state", "equals", "Idle", "check_5th 后应保持 Idle；进入 Alarm（H=2）说明 5 轴零点未触发或一直触发"),
            _exec("status", {}, "chk5_st"),
            _a("chk5_st.state", "equals", "Idle", "5 轴测试后状态回读应为 Idle"),
            *_end("mk2_5th_axis"),
        ], 120000, "continue"),
        ("mk3_home_repeat_x", "X 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_x", "X", "meas_hx1", "meas_hx2", "meas_hdx",
            "【准备归零重复精度】旋转轴项目已全部完成：请确认台面上的 4 轴工装与全轴归零、对刀器位置均无干涉（有干涉就先拆下/移开并收好，确保后续对刀与探测安全），并在主轴左前侧固定百分表对准 X 归零基准。注意 `$H` 会驱动 X/Y/Z/A 全部回零，"
            "确认全轴与百分表无干涉后点【继续】做第 1 次归零"), 300000, "stop"),
        ("mk3_home_repeat_y", "Y 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_y", "Y", "meas_hy1", "meas_hy2", "meas_hdy",
            "【Y 归零重复精度】请把百分表对到 Y 轴归零基准面（确认 4 轴工装已移开或与回零路径无干涉），确认表针在全轴回零移动中不超限、不碰卡爪后点【继续】"), 300000, "stop"),
        ("mk3_home_repeat_z", "Z 轴归零重复精度（2 次 ≤0.015mm）", _home_repeat_actions(
            "mk3_home_repeat_z", "Z", "meas_hz1", "meas_hz2", "meas_hdz",
            "【Z 归零重复精度】请把百分表对到 Z 轴归零基准面（Z 顶归零位附近），表针预留上抬与回落行程后点【继续】"), 300000, "stop"),
        ("mk3_calib_repeat", "自动对刀器回差（Calibrate 2 次 ≤0.015mm）", [
            *_ready("mk3_calib_repeat"),
            _exec("status", {}, "cal_pre_st"),
            _a("cal_pre_st.tool.number", "between", [1, 99], "本项 Calibrate 需主轴装有钨钢棒/刀具（刀号 1~99），空刀 T-1 或激光刀号会被固件拒绝"),
            _c("【自动对刀器回差】主轴当前为加长棒 T3（用于触碰自动对刀器测刀长）。请确认自动对刀器顶面清洁无遮挡、"
               "台面百分表/磁座与到对刀器位置（AutoLevel/对刀区）的移动路径无干涉，对刀时请勿用手触碰，点【继续】自动 HOME 并连做 2 次 Calibrate"),
            *_home_settle("calrep_home", 120000),
            _exec("calibrate_tool", {"timeout_ms": 120000}),
            _exec("status", {}, "cal1"),
            _a("cal1.state", "equals", "Idle", "第 1 次 Calibrate（Done ATC）后应为 Idle"),
            _a("cal1.tool.tlo", "exists", None, "第 1 次 Calibrate 未回读 TLO"),
            _p(_t("cal1.tool.tlo"), "第 1 次 Calibrate TLO"),
            _exec("calibrate_tool", {"timeout_ms": 120000}),
            _exec("status", {}, "cal2"),
            _a("cal2.state", "equals", "Idle", "第 2 次 Calibrate（Done ATC）后应为 Idle"),
            _a("cal2.tool.tlo", "exists", None, "第 2 次 Calibrate 未回读 TLO"),
            _p(_t("cal2.tool.tlo"), "第 2 次 Calibrate TLO"),
            _calc("meas_calib_range", f"abs(({_t('cal1.tool.tlo')}) - ({_t('cal2.tool.tlo')}))"),
            _p(f"两次 TLO 差值（自动对刀器回差）：{_t('meas_calib_range')} mm", "对刀器回差"),
            _a("meas_calib_range", "between", [0, 0.015], "两次 Calibrate 回差应 ≤0.015 mm（1.5 丝）"),
            *_end("mk3_calib_repeat"),
        ], 300000, "stop"),
        ("mk3_backlash_xn", "X 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xn", "X", -10, -30, "meas_mv_xn", "X- 移动回差"), 120000, "stop"),
        ("mk3_backlash_xp", "X 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_xp", "X", 10, -30, "meas_mv_xp", "X+ 移动回差"), 120000, "stop"),
        ("mk3_backlash_yn", "Y 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yn", "Y", -10, -30, "meas_mv_yn", "Y- 移动回差"), 120000, "stop"),
        ("mk3_backlash_yp", "Y 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_yp", "Y", 10, -30, "meas_mv_yp", "Y+ 移动回差"), 120000, "stop"),
        ("mk3_backlash_zn", "Z 轴负向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zn", "Z", -5, -30, "meas_mv_zn", "Z- 移动回差"), 120000, "stop"),
        ("mk3_backlash_zp", "Z 轴正向移动回差（≤0.015mm）", _backlash_actions(
            "mk3_backlash_zp", "Z", 5, -30, "meas_mv_zp", "Z+ 移动回差"), 120000, "stop"),
        ("mk3_screw_noise", "丝杆异响检查（三轴自动往返听声）", _screw_noise_actions("mk3_screw_noise"), 240000, "continue"),
        ("mk3_x_parallel", "X 轴与台面平行度（250mm ≤0.2mm）", _parallel_actions(
            "mk3_x_parallel", "X", -25, -250, "meas_par_x_a", "meas_par_x_b", "meas_par_x"), 180000, "continue"),
        ("mk3_y_parallel", "Y 轴与台面平行度（180mm ≤0.2mm）", _parallel_actions(
            "mk3_y_parallel", "Y", -20, -180, "meas_par_y_a", "meas_par_y_b", "meas_par_y"), 180000, "continue"),
        ("mk4_usb_charge", "后侧 USB 充电（R17-1）", ref._usb_charge_actions(), 90000, "continue"),
        ("mk4_manual_calib", "手动对刀器信号（中置磁吸按压/松开）", _manual_calib_actions("mk4_manual_calib"), 180000, "continue"),
        ("mk4_anchor_calib", "锚点 1 标定、重启保持与原点核验", _anchor_calib_actions("mk4_anchor_calib"), 360000, "stop"),
        ("mk4_probe_tool", "装刀：有线探针 T0", _load_tool(
            "mk4_probe_tool", 0, "有线探针 T0（Probe）",
            "主轴当前是前序加长棒/工装件，请用手扶稳（若已取下为空刀则忽略）；松刀位置已在间隙位",
            "装入有线探针 T0 并插到底，**接好探针信号线**（探针将用于后续精度、M376 直线度与 AutoLevel）")
        , 300000, "stop"),
        ("mk4_probe_repeat", "有线探针精度初测（5 次极差 ≤0.02mm）", _probe_repeat_actions("mk4_probe_repeat"), 360000, "stop"),
        ("mk4_x_straightness", "X 轴直线度校准（M376 ≤0.2mm）", _straightness_actions("mk4_x_straightness"), 900000, "stop"),
        ("mk4_x_recheck", "X 轴直线度复检跳动（≤0.03mm）", _x_recheck_actions("mk4_x_recheck"), 180000, "stop"),
        ("mk4_flatness", "台面平整度（Anchor1 原点 AutoLevel 5×5 ≤0.5mm）", _flatness_actions("mk4_flatness"), 600000, "continue"),
        ("mk4_motor_block_x", "电机阻挡报警：X+ 阻挡", _motor_block_actions(
            "mk4_motor_block_x", "X", -10, -120, "G91G1X30F300", r"^(21|22)$", "正方向（X+）", "预期 H=21 硬限位或 H=22 X 电机错误"), 360000, "stop"),
        ("mk4_motor_block_y", "电机阻挡报警：Y+ 阻挡", _motor_block_actions(
            "mk4_motor_block_y", "Y", -10, -90, "G91G1Y30F300", r"^(21|23)$", "正方向（Y+）", "预期 H=21 硬限位或 H=23 Y 电机错误"), 360000, "stop"),
        ("mk4_motor_block_z", "电机阻挡报警：Z- 阻挡", _motor_block_actions(
            "mk4_motor_block_z", "Z", -40, None, "G91G1Z-20F200", r"^(21|24)$", "负方向（Z-）", "预期 H=21 硬限位或 H=24 Z 电机错误"), 360000, "stop"),
        ("mk4_axis_loose", "阻挡后三轴晃量检查（上电状态）", [
            *_ready("mk4_axis_loose"),
            *_yes_no("judge_axis_loose", "当前为上电 Idle（电机保持）状态：请用手前后左右上下轻晃 X/Y/Z 三轴，确认无明显晃量？（是=合格）"),
            *_end("mk4_axis_loose"),
        ], 90000, "continue"),
        ("mk4_factory_defaults", "保存当前标定配置为出厂默认值", _factory_defaults_calib_actions("mk4_factory_defaults"), 120000, "continue"),
        ("mk4_finish_install", "收尾松刀取探针、拆 5 轴驱动装钣金", _finish_install_calib_actions("mk4_finish_install"), 420000, "stop"),
        ("mk4_finish_home", "收尾复核与归零回间隙位", _finish_home_calib_actions("mk4_finish_home"), 300000, "stop"),
    ]
    return specs


def transform_flow(source: dict[str, Any]) -> dict[str, Any]:
    """按固定有序目标项重建流程（幂等；删除残留的 mk2_led_tool，补入 mk4_usb_charge）。"""
    flow = copy.deepcopy(source)
    flow["name"] = TARGET_FLOW_NAME
    by_id = {s["id"]: s for s in (flow.get("steps") or []) if isinstance(s, dict) and s.get("id")}
    new_steps: list[dict] = []
    for sid, name, actions, timeout_ms, on_fail in _step_specs():
        step = copy.deepcopy(by_id.get(sid) or {})
        step.pop("diagnostic_params", None)
        step.pop("disabled", None)
        step.update({
            "type": step.get("type") or "test",
            "id": sid,
            "name": name,
            "protocol": step.get("protocol") or "carvera",
            "timeout_ms": timeout_ms,
            "retries": 0,
            "on_fail": on_fail,
            "retry_ask": True,
            "actions": actions,
        })
        new_steps.append(step)
    flow["steps"] = new_steps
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
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"数据库 {db_path} 中不存在 scripts.id={script_id} 的流程")
    raw_def = json.loads(row["definition_json"])
    transformed = transform_flow(raw_def)
    compiled = compile_for_db(db_path, transformed)
    input_popups = sum(
        1 for s in transformed["steps"] for a in s["actions"]
        if a.get("type") == "input" and not a.get("optional_if_set")
    )
    info: dict[str, Any] = {
        "mode": "in-place", "script_id": script_id, "name": compiled["name"],
        "old_version": int(row["version"]), "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(compiled["steps"]), "input_popup_count": input_popups,
        "dry_run": dry_run,
    }
    if dry_run:
        return info
    db_path_obj = Path(db_path)
    info["backup"] = ref._backup_definition(
        db_path_obj, script_id, row["name"], int(row["version"]), raw_def, "calibration-opt",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (compiled["name"], compiled["product_model"],
             str(compiled.get("station_code") or row["station_code"] or ""),
             json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    info["new_version"] = int(row["version"]) + 1
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="优化并原地更新 Makera A1S 校准标定流程（id=15）")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="要原地更新的 scripts.id（默认 15）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并打印摘要，不写库")
    args = parser.parse_args()
    info = update_database(args.db, args.id, dry_run=args.dry_run)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
