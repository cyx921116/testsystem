# -*- coding: utf-8 -*-
"""完善「Makera A1S ATC机型校准标定」（scripts.id=22，原名「Makera A1S 校准标定（副本）」，原地改名更新并输出可导入 JSON）。

依据《MakeraA1S 测试流程卡  .xlsx》功能测试页、脚本 23「Makera A1S ATC机型整机功能初测」当前测试项，
以及项目当前版本已支持的能力编写：

1. 与初测脚本 23 彻底去重（初测已做的不在本流程重复出现）：
   - 移除：在线预检、固件升级、上电归零（独立测试项）、后侧 USB 充电、摄像头测试与 VCalStart 摄像头标定、
     激光测试、吹气/集尘/无线探针/主轴转速温度/LED 疲劳、机器命名与 WiFi、蓝牙配网、重置出厂默认值、
     测试收尾（拔 5 轴驱动、装背板、收尾松刀归零）。
   - 同时按用户要求移除「三轴丝杆精度补偿」（已有独立丝杆补偿流程承接）。
   - 保留脚本 22 自身的机床安全准备（各测量项内部按需自动 HOME / 回间隙位 / 停主轴），不单列与初测重复的测试项。
   - 主轴打刀/拉刀动作已由初测多次覆盖，本流程仅补充初测未记录的表格收集项「夹头深出距离」（T1 夹紧时测量记录）。
2. 测试项按《MakeraA1S 测试流程卡》剩余未测项对齐：
   主轴径向跳动（T1）与夹头深出距离 → Z 轴垂直度左右/前后（T3）→ 自动对刀器回差（趁 T3 在主轴连做）
   → 空刀 T-1 窗口（6 向回差、X/Y 平行度、X/Y/Z 归零重复、丝杆异响、4/5 轴旋转、旋转工装撤除、电机阻挡与晃量、
      手动对刀器信号、锚点 1 标定与重启保持、ATC 刀架偏移回读）
   → 装有线探针 T0（有线探针 5 次精度、M376 直线度校准与归档、百分表复检 ≤0.03mm、台面 5×5 AutoLevel ≤0.2mm）。
3. `manual_jog` 手动控制点动页面（弹窗内员工自己点动调坐标对齐点位）：
   - 垂直度、回差（每轴首项）、平行度、手动对刀器三轴找中、M376 探针对准大理石起点、X 复检装表：
     先自动到位到安全名义点，再弹 `manual_jog` 让员工在页面里看 MPos/WPos 自己点动对齐表针/探针点位，
     关窗后校验坐标落在安全窗口内，且关窗后不再盲目改变已对齐的测量点位。
   - 归零重复精度：弹 `manual_jog` 时**锁定被测轴**（axes 只给另外两个辅助轴），被测轴始终停留在第 1 次归零位，
     员工只点动辅助轴把表针压到基准面，关窗直接录读数 1，再第 2 次 HOME 录读数 2，两次读数严格同基准。
4. 主轴夹/松刀三分支逻辑（v2 condition 按实时 status 的 tool.number 判断）：
   已是目标刀免动作零弹窗 / 空刀只夹不松 / 其它刀先移表离手 → 间隙位 → 扶稳 → M490.2 松刀 → 换新刀 → M490.1 夹刀。
   电机 Z- 阻挡放在空刀窗口，避免有线探针尖在阻挡时顶撞工装。
5. 高亮与弹窗规范：`**重点**` 与 `[green]/[yellow]/[orange]/[red]` 不嵌套；全篇 0 个 `confirm` 纯确认弹窗；
   数值打表为 number、安全/目视判定为 yes_no（均带 assert 判限），改完机器坐标前先保证安全。
6. 保留脚本 22 当前 `product_model` 与 `station_code`（当前本机为 05-MA_A1S / 002），不动脚本 23。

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
from a1s_safety_warnings import apply_safety_to_cal  # noqa: E402

import update_a1s_calibration_flow as cal  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402

SCRIPT_ID = 22
ATC_SOURCE_SCRIPT_ID = 23
ATC_SOURCE_NAME = "Makera A1S ATC机型整机功能初测"
TARGET_FLOW_NAME = "Makera A1S ATC机型校准标定"
LEGACY_TARGET_FLOW_NAME = "Makera A1S 校准标定（副本）"
DEFAULT_JSON_OUT = ROOT / "data" / f"{TARGET_FLOW_NAME}.json"

_t, _exec, _raw, _wf = ref._t, ref._exec, ref._raw, ref._wf
_a, _sleep, _p, _calc = ref._a, ref._sleep, ref._p, ref._calc
_ready, _end, _spindle_stopped, _m490 = ref._ready, ref._end, ref._spindle_stopped, ref._m490
_set_tool_checked = ref._set_tool_checked
_home_settle, _goto_settle, _move_machine = (
    cal._home_settle, cal._goto_settle, cal._move_machine,
)

# 脚本 23（初测）已覆盖、本流程严禁再出现的顶层测试项 id（用于构建期自检与测试断言）
DUPLICATED_IN_ATC_IDS = (
    "mk1_precheck", "mk1_fw_upgrade", "mk1_home",
    "mk2_led_check", "mk2_led_fatigue",
    "mk2_spindle_5k", "mk2_spindle_10k", "mk2_spindle_20k", "mk2_spindle_24k",
    "mk4_usb_charge", "mk4_machine_name", "mk4_bt_config",
    "mk4_laser_mode", "mk4_laser_visual", "mk4_air_echo", "mk4_air_visual",
    "mk4_camera", "mk4_camera_stripe", "mk4_camera_table_rack",
    "mk4_camera_rack_angle", "mk4_camera_scale", "mk4_camera_download",
    "mk4_camera_calib", "mk4_factory_defaults", "mk4_finish_install", "mk4_finish_home",
)

# 按要求从本流程剔除、转由独立丝杆补偿流程承接的项
EXCLUDED_LEADSCREW_IDS = ("mk4_leadscrew_comp",)

TOOL_PLAN_TEXT = (
    "本流程刀序规划：T1(主轴径向跳动+夹头深出距离) → T3(垂直度左右/前后+自动对刀器回差，长棒连用) → "
    "空刀T-1(6向回差/平行度/归零重复/丝杆听声/4·5轴/电机阻挡/手动对刀器/Anchor1标定/刀架偏移，全程不换刀) → "
    "T0有线探针(5次精度/M376直线度/X复检/5×5平整度)；每次按实时刀号自动判：已是目标刀免动作、空刀只夹不松、其它刀先松后夹"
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


def _mjog(message: str, detail: str, axes: list[str] | None = None,
          step: float = 1, feed: float = 600) -> dict:
    return {
        "type": "manual_jog",
        "message": message,
        "detail": detail,
        "axes": list(axes or ["X", "Y", "Z"]),
        "step": step,
        "feed": feed,
    }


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
            f"[green]已判主轴空刀·免松刀[/green]\n**请装入 {label}** 插到底托稳后选【是】",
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
        _p("主轴保持停转：本项改为员工手动盘动主轴测跳动（200 rpm 低档固件不转，不自动开主轴）", "手动盘动测量方式"),
        _num(
            "meas_runout",
            "[yellow]请用手缓慢手动盘动主轴转一圈以上[/yellow]\n**读表最大最小差值**，输入**跳动值** (mm)",
            0, 0.5,
            "主轴 200 rpm 低档不会转，本项已取消自动开主轴（全程主轴不转）。Z 已下降 40mm 到位，请先确认百分表针轻压在默认钨钢棒 T1 外圆上，"
            "用手捏住钨钢棒/夹头外侧缓慢均匀地盘动主轴一整圈以上，目视百分表记录径向最大读数与最小读数之差（判据 ≤0.02mm，即 2 丝内），填入 mm 数值后提交。"
            "提交后脚本自动把 Z 升回 40mm 恢复原高度再判合格；盘动时手指勿伸入夹头夹缝、勿碰百分表针架。",
        ),
        _exec("move", {"axis": "Z", "distance": 40, "feed": 300, "tolerance": 0.2, "timeout_ms": 30000, "poll_ms": 100}, "runout_up"),
        _a("runout_up.state", "equals", "Idle", "手动盘动录数后 Z 上升 40mm 应回 Idle"),
        _p(f"主轴径向跳动（手动盘动）录入值：{_t('meas_runout')} mm（判据 ≤0.02mm）", "主轴径向跳动结果"),
        *_end(sid),
        _a("meas_runout", "between", [0, 0.02], "主轴径向跳动应 ≤0.02 mm（2 丝）"),
    ]


def _chuck_protrusion_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _num(
            "meas_chuck_len",
            "[yellow]数据收集项[/yellow] 主轴已停转，请测**夹头深出距离**并填数值 (mm)",
            0, 80,
            "默认钨钢棒 T1 保持夹紧、主轴已停止。用深度尺/游标卡尺按工艺基准测量夹头深出（伸出）距离，填入实测毫米值（记录范围 0~80mm，本项为数据收集，不与初测的松拉刀动作重复）。",
        ),
        _p(f"夹头深出距离实测记录：{_t('meas_chuck_len')} mm", "夹头深出距离（收集项）"),
        *_end(sid),
        _a("meas_chuck_len", "between", [0, 80], "夹头深出距离收集值应在 0~80 mm 合理测量范围内"),
    ]


def _squareness_actions(sid: str, v_top: str, v_bot: str, v_diff: str, direction: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", -10, f"{sid}_zpre", feed=300, tolerance=0.2),
        _mjog(
            f"[green]垂直度·{direction}[/green] **请点动机器调坐标，让表针压准 T3 测点**",
            f"百分表固定块沿用跳动测试位置不拆（主轴已换好 [yellow]加长钨钢棒 T3[/yellow]）。请在下方手动控制页面点动 X/Y/Z（步距可切 10/1/0.1/0.05mm），把表针调整到 {direction} 测量姿态，预压在 T3 外圆上端测点。"
            f"\n\n要求关窗前 Z 机械坐标在 **-65~-5 mm** 之间（当前上方已预留 Z-50mm 下移空间，弹窗内可见实时 MPos）。点【完成调整，继续测试】后，**机床保持当前位置不动**直接录上端读数，随后脚本自动下发 G91G1Z-50F200 下移 50mm。",
            step=0.5,
        ),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_pos0"),
        _a(f"{sid}_pos0.mpos.2", "between", [-65, -5], "表针对位后 Z 机械坐标应在 -65~-5 mm（预留 50mm 下移且不超软限位）"),
        _num(
            v_top,
            f"[green]{direction}[/green] **表针位置保持不动**，输入**上端读数** (mm)",
            -20, 20,
            f"关窗后机床未再移动，直接读取当前百分表读数（正负号均可填）。提交后脚本自动按 G91G1Z-50F200 下移 50mm 再弹窗录下端读数。",
        ),
        _exec("move", {"axis": "Z", "distance": -50, "feed": 200, "tolerance": 0.2, "timeout_ms": 40000, "poll_ms": 100}, f"{sid}_zdown"),
        _a(f"{sid}_zdown.state", "equals", "Idle", "Z 下移 50mm（F200）后应回 Idle"),
        _num(v_bot, f"[green]{direction}[/green] **Z 已下移 50mm**，输入**下端读数** (mm)", -20, 20,
             "录完提交后脚本自动把 Z 升回 50mm 再计算 |下端−上端| 判 ≤0.2mm。"),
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
            detail="主轴当前沿用垂直度用的 [yellow]加长棒 T3[/yellow]（趁长棒在主轴一次做完自动对刀器回差，避免二次装卸长棒）。请把百分表/磁座移出对刀移动区域、确认自动对刀器顶面清洁后选【是】，脚本自动 HOME 并连做 2 次 Calibrate。",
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


def _backlash_actions(sid: str, axis: str, first_dist: float, start_mm: float,
                      v_before: str, v_after: str, *, jog: bool, mpos_idx: int) -> list[dict]:
    v_abs = f"{v_after}_abs"
    lo, hi = start_mm - 8, start_mm + 8
    setup: list[dict]
    if jog:
        setup = [
            *(_move_machine("Z", -10, f"{sid}_zlift", feed=300) if axis in {"X", "Y"} else []),
            *_move_machine(axis, start_mm, f"{sid}_start", feed=300, tolerance=0.05),
            _mjog(
                f"[green]{axis} 回差对位[/green] **请点动机器调坐标，把表针压到测量基准**",
                f"{axis} 轴已预置到机械坐标约 {start_mm:g} mm。请在下方手动控制页面点动调坐标（可切 0.1mm 步距精调），把百分表针压到 {axis} 轴测量基准面上并留出预压量。\n\n"
                f"请让 **{axis} 机械坐标保持在 {lo:g}~{hi:g} mm** 区间内（保证随后 ±{abs(first_dist):g}mm 往返不碰软限位、表针不脱开基准）。点【完成调整，继续测试】后机床不再移动，直接弹窗录起始读数；回程会自动回到同一起点。",
                step=0.5,
            ),
            _exec("status", {"timeout_ms": 8000}, f"{sid}_jog_pos"),
            _a(f"{sid}_jog_pos.mpos.{mpos_idx}", "between", [lo, hi],
               f"手动对位后 {axis} 机械坐标应在 {lo:g}~{hi:g} mm 区间内（预留回差往返行程）"),
        ]
    else:
        setup = [
            _exec("status", {"timeout_ms": 8000}, f"{sid}_keep_pos"),
            _a(f"{sid}_keep_pos.mpos.{mpos_idx}", "between", [start_mm - 12, start_mm + 12],
               f"沿用前一项 {axis} 压表起点位置，坐标应保持在基准点附近"),
            _p(f"沿用 {axis} 前一项已压好的百分表位置，不重复弹窗手动对位", "回差点位说明"),
        ]
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *setup,
        _num(
            v_before,
            f"**{axis} 已在回差起点压表就位**，输入**起始表读数** (mm)",
            -5, 5,
            f"直接读取百分表当前值（正负号均可填，脚本用两次读数相减，无需手动调零）。提交后脚本自动往返移动 {abs(first_dist):g}mm（{axis} 相对运动）。",
        ),
        _exec("move", {"axis": axis, "distance": first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}),
        _exec("move", {"axis": axis, "distance": -first_dist, "feed": 300, "tolerance": 0.05, "timeout_ms": 30000, "poll_ms": 50}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_idle"),
        _num(v_after, f"**{axis} 已返回原起点**，输入**回程表读数** (mm)", -5, 5, "提交后脚本自动算 |回程−起始| 并判 ≤0.015mm。"),
        _calc(v_abs, f"abs(({_t(v_after)}) - ({_t(v_before)}))"),
        _p(f"{axis} 起始/回程读数 {_t(v_before)} / {_t(v_after)} mm，回差 {_t(v_abs)} mm（≤0.015mm）", f"{axis} 移动回差"),
        *_end(sid),
        _a(v_abs, "between", [0, 0.015], f"{axis} 轴移动回差应 ≤0.015 mm（1.5 丝）"),
    ]


def _parallel_actions(sid: str, axis: str, start_mm: float, dist: float,
                      v_start: str, v_end: str, v_diff: str, mpos_idx: int) -> list[dict]:
    span_label = f"{abs(dist):g}mm"
    face = "台面铝板前侧平面" if axis == "X" else "台面侧面基准面"
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_move_machine("Z", -10, f"{sid}_zpre", feed=300, tolerance=0.2),
        *_move_machine(axis, start_mm, f"{sid}_start", feed=300, tolerance=0.2),
        _mjog(
            f"[green]{axis} 平行度对位[/green] **请点动机器调坐标，让表针压准{face}**",
            f"请在下方手动控制页面点动调坐标，把百分表磁座固定好后让表针预压在 [yellow]{face}[/yellow] 的起点位置，确认沿 {axis} 向负方向 {span_label} 路径无干涉（避开螺丝孔与台边台阶）。\n\n"
            f"关窗前请保持 **{axis} 机械坐标在 {start_mm - 5:g}~{start_mm + 5:g} mm** 之间（本机 {axis} 软限位内安全区间，保证走 {dist:g}mm 不超限、表针不滑出台面）。点【完成调整，继续测试】后机床不再移动，直接录起点读数。",
            step=1,
        ),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_pos0"),
        _a(f"{sid}_pos0.mpos.{mpos_idx}", "between", [start_mm - 5, start_mm + 5],
           f"{axis} 平行度起点机械坐标应在 {start_mm - 5:g}~{start_mm + 5:g} mm（保证 {span_label} 行程安全）"),
        _num(v_start, f"**{axis} 起点表针已压稳不动**，输入**起点读数** (mm)", -20, 20,
             f"百分表读数（正负号均可）。提交后脚本自动走 G91 相对位移 {dist:g}mm（F1000）。"),
        _exec("move", {"axis": axis, "distance": dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_run"),
        _a(f"{sid}_run.state", "equals", "Idle", f"{axis} 走完 {dist:g}mm 后应回 Idle"),
        _num(v_end, f"**{axis} 已走完 {dist:g}mm**，输入**终点表读数** (mm)", -20, 20, "提交后脚本自动退回起点并判平行度 ≤0.2mm。"),
        _exec("move", {"axis": axis, "distance": -dist, "feed": 1000, "tolerance": 0.2, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_back"),
        _wf("state", "equals", "Idle", timeout_ms=10000, save_as=f"{sid}_back_idle"),
        _calc(v_diff, f"abs({_t(v_end)} - {_t(v_start)})"),
        _p(f"{axis} 平行度起止读数 {_t(v_start)} / {_t(v_end)}，差值 {_t(v_diff)} mm（{span_label} 内 ≤0.2mm）", f"{axis} 平行度"),
        *_end(sid),
        _a(v_diff, "between", [0, 0.2], f"{axis} 轴与台面平行度 {span_label} 内应 ≤0.2 mm"),
    ]


def _home_repeat_actions(sid: str, axis: str, mpos_idx: int, other_axes: list[str],
                         v1: str, v2: str, vdiff: str, detail: str) -> list[dict]:
    other_txt = "、".join(other_axes)
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_home_settle(f"{sid}_h1", 120000),
        _mjog(
            f"[green]{axis} 归零压表[/green] **点动 {other_txt} 轴，把表针压到 {axis} 归零基准面**",
            f"已完成第 1 次 HOME 归零。为保护已归零坐标，本弹窗**只允许点动 {other_txt} 轴，被测轴 {axis} 已锁定不能点动**。\n\n"
            f"{detail}\n\n请在下方手动控制页面点动 {other_txt} 轴，把百分表针移到 {axis} 归零基准面并预压到位。点【完成调整，继续测试】后，{axis} 仍停留在第 1 次归零位置不动，脚本直接录**表读数 1**，随后自动执行第 2 次 HOME 归零再录**表读数 2**，保证两次读数同一基准。",
            axes=other_axes,
            step=0.1,
        ),
        _num(v1, f"**{axis} 第 1 次归零位未动**，输入**当前表读数 1** (mm)", -10, 10,
             "直接读百分表当前数值（正负号直接填）。提交后脚本自动做第 2 次 HOME 归零（中途请勿碰百分表），再弹窗录表读数 2。"),
        *_home_settle(f"{sid}_h2", 120000),
        _num(v2, f"**{axis} 第 2 次归零已到位**，输入**表读数 2** (mm)", -10, 10,
             "正负号直接填；提交后自动计算 |读数2−读数1| 并判 ≤0.015mm（1.5 丝）。"),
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
            detail=f"主轴当前为空刀 T-1（无探针/刀具针尖干涉）。在 {axis} 轴{dir_label}运动前方约 5~20mm 处固定阻挡工装（预期 {code_hint}；勿卡在硬限位开关外侧，直接以主轴/滑块刚性部位或工装受压面承接）。选【是】后自动下发低速 {cmd}，触发即停。",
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


def _manual_calib_signal_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_tool_st"),
        _a(f"{sid}_tool_st.tool.number", "equals", -1, "手动对刀器磁座需吸在夹头上侧，主轴必须为空刀 T-1"),
        _mjog(
            "[green]三轴移到中间位置[/green] **请点动调坐标并磁吸手动对刀器到夹头上侧**",
            "按流程卡在下方手动控制页面点动 X/Y/Z，把**机器三轴都移到中间位置**方便操作的高度与平面位置；再将手动对刀器**磁座吸附在主轴夹头上侧**、接好信号线并理顺线材（不碰运动件、不缠绕主轴）。\n\n"
            "完成后点【完成调整，继续测试】：**关窗后机床保持当前坐标完全不动**，脚本立即开启 30 秒信号自动监测，请在这 30 秒内**手动按压手动对刀器触头一次再松开**（自动判基线、触发保持与松开复位，中途无弹窗）。",
            step=1,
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
            "[green]Anchor1 标定[/green] **用手动对刀器标定锚点 1、点 Apply 并重启机器**，重连后选【是】",
            detail="主轴上磁吸的手动对刀器保持不动，机器当前位置可由你在控制软件手动页微调。请在控制软件中用手动对刀器标定锚点 1 位置并配置到系统（coordinate.anchor1_x / coordinate.anchor1_y），点 **Apply** 生效并**重启机器**；待机器自动归零完成且本系统重连后选【是】。脚本自动回读锚点 1-X/Y 坐标并验证回 Anchor1 位置，无需手抄坐标。",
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


def _probe_repeat_actions(sid: str) -> list[dict]:
    actions = [
        *_ready(sid),
        *_yn_in(
            f"{sid}_clear",
            "**取下手动对刀器磁座与台面杂物、清洁对刀器并接好探针线**后选【是】",
            detail="有线探针 T0 已装夹（下方对刀路径与锚点 1 周围请勿遗留标定板、磁座或表架）；请再次确认主轴夹头上的手动对刀器磁座已取下、自动对刀器顶面清洁、探针信号线接好。选【是】后脚本自动执行 HOME → 基准 Calibrate → 设 Z=0 → 连续 5 次 Calibrate 并自动算 5 次极差判 ≤0.02mm（2 丝内）。",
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
            _p(_t(f"{tag}.tool.tlo"), f"有线探针精度第 {i} 次 TLO（mm）"),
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
        *_set_tool_checked(0, f"{sid}_tool"),
        *_home_settle(f"{sid}_home", 120000),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        *_yn_in(
            f"{sid}_ready_in",
            "[yellow]摆放量块大理石尺[/yellow] **台面板两端避开螺丝孔垫量块、上架大理石尺**后选【是】",
            detail="当前主轴为 [yellow]有线探针 T0[/yellow]，机器已先停在间隙位安全高度（不会在放尺时撞探针）。请核对：① 台面板左右两端避开螺丝孔放同厚度量块；② 上方架精度面朝上的大理石直尺，靠 Y 向测量路径并留出全程行程；③ 探针信号线接好。选【是】后脚本先粗移到直尺上方，再弹手动控制页面由你精调起点。",
        ),
        *_move_machine("Z", -5, f"{sid}_zsafe", feed=300, tolerance=0.2),
        *_move_machine("X", -30, f"{sid}_xover", feed=600, tolerance=0.3),
        *_move_machine("Y", -120, f"{sid}_yover", feed=600, tolerance=0.3),
        _mjog(
            "[green]探针手动对位[/green] **点动三轴把探针尖移到大理石尺上方测量起点**",
            "请在下方手动控制页面查看实时 MPos/WPos，自己点动调坐标把有线探针尖移到**大理石直尺测量起点正上方**：X 建议保持在 **-45~-15 mm**（当前预置 -30mm，便于紧接的百分表复检共用基准），Y 对准大理石尺中心线，Z 点动到探针尖距尺面有合适安全接近间隙的位置（保持 Z 机械坐标在 -15~-2mm 区间，勿把探针压死在大理石上）。\n\n"
            "完成后点【完成调整，继续测试】：关窗后脚本**不再自动移动机器坐标**，直接下发 M376 由固件执行全程直线度自动校准。",
            step=0.5,
        ),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_jog_st"),
        _a(f"{sid}_jog_st.mpos.0", "between", [-45, -15], "M376 起点 X 机械坐标应在 -45~-15 mm 区间"),
        _a(f"{sid}_jog_st.mpos.2", "between", [-15, -2], "M376 起点 Z 机械坐标应在 -15~-2 mm 安全接近区间"),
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
        _p(f"已自动保存：{_t('m376_archive_file.path')}（同时另存 <SN后7位>直线度补偿.txt）", "直线度补偿数据文件路径"),
        *_goto_settle("clearance", f"{sid}_end_clear", 60000),
        *_end(sid),
        _a("meas_m376_dev", "between", [0, 0.2], "M376 最大偏差应 ≤0.2 mm"),
    ]


def _x_recheck_actions(sid: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_tool_st"),
        _a(f"{sid}_tool_st.tool.number", "equals", 0, "复检前主轴应保持有线探针 T0 已夹紧（刀号=0）"),
        *_goto_settle("clearance", f"{sid}_pre_clear", 60000),
        *_move_machine("X", -30, f"{sid}_xstart", feed=600, tolerance=0.3),
        *_move_machine("Z", -10, f"{sid}_zstart", feed=300, tolerance=0.2),
        _mjog(
            "[yellow]X 复检装表对位[/yellow] **点动调坐标把百分表压在大理石尺面并留好行程**",
            "请把百分表磁座固定牢靠、表针压在大理石直尺上表面。用下方手动控制页面微调 Z（保持 **-40~-2 mm** 且主轴 T0 探针针尖不碰大理石面）和 X 起点（保持 **-40~-20 mm**，当前预置 -30mm，确保向 X- 走 240mm 往返不碰软限位、表针不出大理石尺面）。\n\n"
            "点【完成调整，继续测试】后：脚本先校验上述坐标区间，再自动驱动 X 从当前起点往返 240mm（F1000）并回到原位，停稳后再弹窗录入百分表全程最大值减最小值的差值。",
            step=0.5,
        ),
        _exec("status", {"timeout_ms": 8000}, f"{sid}_pos0"),
        _a(f"{sid}_pos0.mpos.0", "between", [-40, -20], "复检起点 X 机械坐标应在 -40~-20 mm 内（预留 240mm 往返行程）"),
        _a(f"{sid}_pos0.mpos.2", "between", [-40, -2], "复检起点 Z 机械坐标应在 -40~-2 mm 内（防探针/表架干涉）"),
        _exec("move", {"axis": "X", "distance": -240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xout"),
        _exec("move", {"axis": "X", "distance": 240, "feed": 1000, "tolerance": 0.5, "timeout_ms": 60000, "poll_ms": 100}, f"{sid}_xback"),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as=f"{sid}_idle"),
        _num("meas_x_recheck", "**X 往返复检已停稳**，输入全程**最大跳动差值** (mm，≤0.03)", 0, 1,
             "填刚才 X 往返全程百分表最大值减最小值的差值（判据 ≤0.03mm；若两次以上不满足，需重新调整台面板平整度）。"),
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
            detail="请确保台面整洁无物并安装密度板，有线探针 T0 保持装夹接好线（已自动抬 Z 到间隙位）。选【是】后脚本自动把原点设在 [green]Anchor1 相对 (-10, 0)[/green] 并做 5×5 AutoLevel，自动判最大偏差 ≤0.2mm。",
        ),
        _exec("config_get", {"key": "coordinate.anchor1_x"}, "flat_anc_x"),
        _exec("config_get", {"key": "coordinate.anchor1_y"}, "flat_anc_y"),
        _calc("flat_ox", f"{_t('flat_anc_x')} - 10"),
        _calc("flat_oy", f"{_t('flat_anc_y')} + 0"),
        _exec("set_work_origin", {"x": _t("flat_ox"), "y": _t("flat_oy")}),
        _calc("m495_x", f"round(-280 - ({_t('flat_ox')}))"),
        _calc("m495_y", f"round(-195 - ({_t('flat_oy')}))"),
        _p(f"工作原点机械坐标=({_t('flat_ox')}, {_t('flat_oy')})（Anchor1 相对 -10,0），M495 相对起点偏移=({_t('m495_x')},{_t('m495_y')})，25 点仍落机械 X≈-280~-30、Y≈-195~-70 安全域", "调平网格参数"),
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


def _yn_tail_step(sid: str, name: str, var: str, message: str, timeout_ms: int = 60000,
                  on_fail: str = "continue", detail: str | None = None) -> dict:
    ins, ass = _yn_tail(var, message, detail)
    return _test(sid, name, [*_ready(sid), *ins, *_end(sid), ass], timeout_ms, on_fail)


def _iter_tests(nodes: list[dict]):
    for n in nodes:
        if n.get("type") == "test":
            yield n
        elif n.get("type") == "condition":
            yield from _iter_tests(n.get("then") or [])
            yield from _iter_tests(n.get("else") or [])


def transform_flow(source: dict[str, Any], atc_source: dict[str, Any]) -> dict[str, Any]:
    """以脚本 22 当前归属为基准重建 ATC 校准流程（与脚本 23 去重，含 manual_jog，幂等，不改脚本 23）。"""
    flow = copy.deepcopy(source)
    flow["schema_version"] = 2
    flow["name"] = TARGET_FLOW_NAME
    flow["product_model"] = str(source.get("product_model") or atc_source.get("product_model") or "05-MA_A1S")
    flow["station_code"] = str(
        source["station_code"] if source.get("station_code") is not None else (atc_source.get("station_code") or "")
    )
    flow["variables"] = {}
    flow.setdefault("subflows", {})
    flow.setdefault("max_retests", 10)
    flow.pop("disabled", None)

    nodes: list[dict] = [
        *_ensure_tool_nodes("t1_start", 1, "默认钨钢棒 T1",
                            "把带套环默认钨钢棒 T1 插入主轴夹头插到底（初测已做上电归零与信号检查，本流程不再重复）；百分表磁座稍后固定在台面上用于径向跳动。",
                            extra_print=TOOL_PLAN_TEXT),
        _test("mk2_spindle_runout", "主轴径向跳动（手动盘动 ≤0.02mm）",
              _spindle_runout_actions("mk2_spindle_runout"), 240000, "stop"),
        _test("mk2_chuck_protrusion", "夹头深出距离测量（数据收集）",
              _chuck_protrusion_actions("mk2_chuck_protrusion"), 180000, "continue"),
        *_ensure_tool_nodes("t3_mid", 3, "加长钨钢棒 T3",
                            "换入加长钨钢棒 T3 插到底（百分表固定块不拆，但表针先退离不碰主轴）；T3 接下来连续用于 Z 垂直度与自动对刀器回差。"),
        _test("mk2_squareness_x", "Z 轴垂直度：左右（50mm ≤0.2mm）",
              _squareness_actions("mk2_squareness_x", "meas_sq_x_top", "meas_sq_x_bot", "meas_sq_x", "左右方向"), 240000, "stop"),
        _test("mk2_squareness_y", "Z 轴垂直度：前后（50mm ≤0.2mm）",
              _squareness_actions("mk2_squareness_y", "meas_sq_y_top", "meas_sq_y_bot", "meas_sq_y", "前后方向"), 240000, "stop"),
        _test("mk3_calib_repeat", "自动对刀器回差（Calibrate 2 次 ≤0.015mm）",
              _calib_repeat_actions("mk3_calib_repeat"), 300000, "stop"),
        *_ensure_empty_nodes("empty_after_t3", "卸下加长棒 T3 转空刀"),
        _test("mk3_backlash_xn", "X 轴负向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_xn", "X", -10, -30, "meas_mv_xn_b", "meas_mv_xn_a", jog=True, mpos_idx=0), 240000, "stop"),
        _test("mk3_backlash_xp", "X 轴正向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_xp", "X", 10, -30, "meas_mv_xp_b", "meas_mv_xp_a", jog=False, mpos_idx=0), 180000, "stop"),
        _test("mk3_backlash_yn", "Y 轴负向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_yn", "Y", -10, -30, "meas_mv_yn_b", "meas_mv_yn_a", jog=True, mpos_idx=1), 240000, "stop"),
        _test("mk3_backlash_yp", "Y 轴正向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_yp", "Y", 10, -30, "meas_mv_yp_b", "meas_mv_yp_a", jog=False, mpos_idx=1), 180000, "stop"),
        _test("mk3_backlash_zn", "Z 轴负向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_zn", "Z", -5, -30, "meas_mv_zn_b", "meas_mv_zn_a", jog=True, mpos_idx=2), 240000, "stop"),
        _test("mk3_backlash_zp", "Z 轴正向移动回差（≤0.015mm）",
              _backlash_actions("mk3_backlash_zp", "Z", 5, -30, "meas_mv_zp_b", "meas_mv_zp_a", jog=False, mpos_idx=2), 180000, "stop"),
        _test("mk3_x_parallel", "X 轴与台面平行度（250mm ≤0.2mm）",
              _parallel_actions("mk3_x_parallel", "X", -25, -250, "meas_par_x_a", "meas_par_x_b", "meas_par_x", 0), 240000, "continue"),
        _test("mk3_y_parallel", "Y 轴与台面平行度（180mm ≤0.2mm）",
              _parallel_actions("mk3_y_parallel", "Y", -20, -180, "meas_par_y_a", "meas_par_y_b", "meas_par_y", 1), 240000, "continue"),
        _test("mk3_home_repeat_x", "X 轴归零重复精度（2 次 ≤0.015mm）",
              _home_repeat_actions("mk3_home_repeat_x", "X", 0, ["Y", "Z"], "meas_hx1", "meas_hx2", "meas_hdx",
                                   "百分表固定在主轴左前侧基准架（固定块不拆）。"), 300000, "stop"),
        _test("mk3_home_repeat_y", "Y 轴归零重复精度（2 次 ≤0.015mm）",
              _home_repeat_actions("mk3_home_repeat_y", "Y", 1, ["X", "Z"], "meas_hy1", "meas_hy2", "meas_hdy",
                                   "主轴保持空刀；把百分表对到 Y 轴归零基准面，确认表针行程不超限。"), 300000, "stop"),
        _test("mk3_home_repeat_z", "Z 轴归零重复精度（2 次 ≤0.015mm）",
              _home_repeat_actions("mk3_home_repeat_z", "Z", 2, ["X", "Y"], "meas_hz1", "meas_hz2", "meas_hdz",
                                   "主轴保持空刀；把百分表对到 Z 轴归零基准面，确认表针预压不触底。"), 300000, "stop"),
        _test("mk3_screw_noise", "丝杆异响检查（三轴自动往返听声）",
              _screw_noise_actions("mk3_screw_noise"), 240000, "continue"),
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
        _yn_tail_step("mk4_rotary_clear", "旋转工装与量具撤除（台面清空）", "judge_rot_cleared",
                      "**4 轴工装已拆下、台面百分表/量具已收走、主轴为空刀**？完成后选【是】",
                      90000, "stop",
                      "下一项起做三轴电机阻挡与手动对刀器磁吸，必须把台面 4 轴工装、表架与杂物全部清空（主轴保持空刀）后再选【是】。"),
        _test("mk4_motor_block_x", "电机阻挡报警：X+ 阻挡",
              _motor_block_actions("mk4_motor_block_x", "X", -10, -120, "G91G1X30F300", r"^(21|22)$", "正方向（X+）", "H=21 硬限位或 H=22 X 电机错误"), 360000, "stop"),
        _test("mk4_motor_block_y", "电机阻挡报警：Y+ 阻挡",
              _motor_block_actions("mk4_motor_block_y", "Y", -10, -90, "G91G1Y30F300", r"^(21|23)$", "正方向（Y+）", "H=21 硬限位或 H=23 Y 电机错误"), 360000, "stop"),
        _test("mk4_motor_block_z", "电机阻挡报警：Z- 阻挡",
              _motor_block_actions("mk4_motor_block_z", "Z", -40, None, "G91G1Z-20F200", r"^(21|24)$", "负方向（Z-）", "H=21 硬限位或 H=24 Z 电机错误"), 360000, "stop"),
        _yn_tail_step("mk4_axis_loose", "阻挡后三轴晃量检查（上电状态）", "judge_axis_loose",
                      "保持上电 Idle，用手前后左右上下轻晃三轴：**是否无明显晃量**？", 90000, "continue"),
        _test("mk4_manual_calib", "手动对刀器信号（三轴找中磁吸自动判定）",
              _manual_calib_signal_actions("mk4_manual_calib"), 180000, "continue", ["monitor:calib"]),
        _test("mk4_anchor_calib", "锚点 1 标定、重启保持与原点核验",
              _anchor_calib_actions("mk4_anchor_calib"), 360000, "stop"),
        _test("mk4_atc_toolrack", "ATC 刀架偏移自动回读（收集项 X/Y/Z）",
              _atc_toolrack_actions("mk4_atc_toolrack"), 90000, "continue"),
        *_ensure_tool_nodes("t0_probe", 0, "有线探针 T0（Probe）",
                            "**先取下主轴夹头上的手动对刀器磁座**，再把有线探针 T0 插入主轴夹头插到底并**接好探针信号线**（探针将用于精度、M376 与 AutoLevel）；探针激光供电保持关闭。"),
        _test("mk4_probe_repeat", "有线探针精度初测（5 次极差 ≤0.02mm）",
              _probe_repeat_actions("mk4_probe_repeat"), 360000, "stop"),
        _test("mk4_x_straightness", "X 轴直线度校准（M376 ≤0.2mm）",
              _straightness_actions("mk4_x_straightness"), 900000, "stop"),
        _test("mk4_x_recheck", "X 轴直线度复检跳动（≤0.03mm）",
              _x_recheck_actions("mk4_x_recheck"), 300000, "stop"),
        _test("mk4_flatness", "台面平整度（5×5 AutoLevel ≤0.2mm）",
              _flatness_actions("mk4_flatness"), 600000, "continue"),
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

    # 与初测脚本 23 去重自检（测试节点 id 及顶层测试项名称均不得与初测重复）
    atc_tests = list(_iter_tests(atc_source.get("steps") or []))
    atc_test_ids = {str(t.get("id")) for t in atc_tests}
    atc_top_names = {str(t.get("name")) for t in (atc_source.get("steps") or []) if t.get("type") == "test"}
    our_tests = list(_iter_tests(nodes))
    overlap_ids = sorted({t["id"] for t in our_tests} & atc_test_ids)
    overlap_names = sorted({
        str(s["name"]) for s in nodes if s.get("type") == "test"
    } & atc_top_names)
    forbidden = set(DUPLICATED_IN_ATC_IDS) | set(EXCLUDED_LEADSCREW_IDS)
    forbidden_present = sorted({n["id"] for n in nodes if n.get("id") in forbidden})
    if overlap_ids or overlap_names or forbidden_present:
        raise AssertionError(
            f"校准副本与初测脚本 23 存在重复或含已剔除项：ids={overlap_ids}, names={overlap_names}, forbidden={forbidden_present}"
        )

    flow["steps"] = nodes
    flow = apply_safety_to_cal(flow)
    return flow


def compile_for_db(db_path: str, flow: dict) -> dict:
    return ref.compile_for_db(db_path, flow)


def write_json_script(compiled: dict, path: str | Path = DEFAULT_JSON_OUT) -> str:
    """按前端「导出」格式（裸 definition，带 steps 数组）写出可直接导入的 JSON 脚本。"""
    out = Path(path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(out)


def _count_interactions(compiled: dict) -> tuple[int, int, int, int]:
    num = yes_no = confirm = manual_jog = 0

    def walk(nodes: list[dict]) -> None:
        nonlocal num, yes_no, confirm, manual_jog
        for n in nodes:
            for a in n.get("actions") or []:
                if a.get("type") == "confirm":
                    confirm += 1
                elif a.get("type") == "manual_jog":
                    manual_jog += 1
                elif a.get("type") == "input":
                    if a.get("input_mode") == "yes_no":
                        yes_no += 1
                    else:
                        num += 1
            if n.get("type") == "condition":
                walk(n.get("then") or [])
                walk(n.get("else") or [])

    walk(compiled["steps"])
    return num, yes_no, confirm, manual_jog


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
        raise SystemExit(f"数据库 {db_path} 中找不到去重参照脚本「{ATC_SOURCE_NAME}」")

    raw_def = json.loads(row["definition_json"])
    atc_raw = json.loads(atc_row["definition_json"])
    transformed = transform_flow(raw_def, atc_raw)
    compiled = compile_for_db(db_path, transformed)
    num_in, yn_in, confirm_cnt, manual_jog_cnt = _count_interactions(compiled)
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
        "safety_warning_confirm_total": sum(
            1 for t in _iter_tests(compiled["steps"]) for a in t.get("actions") or []
            if a.get("type") == "confirm" and str(a.get("message", "")).startswith("[red]")
        ),
        "manual_jog_total": manual_jog_cnt,
        "lint_warning_count": len(warnings),
        "json_out": out_path,
        "dry_run": dry_run,
    }
    if dry_run:
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), script_id, row["name"], int(row["version"]), raw_def, "atc-cal-dedup-jog",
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
    parser = argparse.ArgumentParser(description="去重并按表格对齐「Makera A1S ATC机型校准标定」（id=22，改名并导出 JSON），含手动对位与红色安全警示")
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
