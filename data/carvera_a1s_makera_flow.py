# -*- coding: utf-8 -*-
"""把《MakeraA1S功能测试方案.xlsx》两条记录表写成测试系统流程（幂等：同名流程已存在则跳过）。

依据 MakeraA1S功能测试方案.xlsx 的两个 sheet（功能测试区 26 项 / 疲劳与加工测试区 4 类 16 行）：
- FUNCTIONAL_FLOW「Makera A1S 功能测试（功能测试区）」：上电归零/诊断信号/风扇/LED 稳定性/
  打刀拉刀/集尘/无线探针/旋转轴/主轴转速/跳动垂直度/重复定位/平行度/初始配置/锚点标定/
  M376 直线度/平整度/电机异常/激光/吹气/WiFi/摄像头/蓝牙/出厂默认/收尾；
- FATIGUE_FLOW「Makera A1S 疲劳与加工测试（疲劳测试区）」：2h 疲劳 + 疲劳后晃量异响/WiFi 强度/
  PCB·激光·旋转轴加工/SN/配置备份/截止电压补录/标签贴片。

设计约定（与方案的差异都写在这里）：
- 需要人工观测/测量的记录项一律 confirm（操作指引）+ input 弹窗按提示录入：
  判定项填 1/0（1=合格）随后 assert；数值项带录入护栏（min/max）并按方案标准 assert
  （2 丝=0.02mm、1.5 丝=0.015mm、平行度 0.2mm、平整度 0.5mm、PCB 0.1mm、激光 0.4mm、
  24000 转升速 ≤180s、LED 异常 ≤2 次、WiFi ≥-60dBm、主轴晃量 ≤0.02mm）；
- 加工文件按方案用 -air 文件名（/sd/gcodes/{pcb,laser,4th}-test-air.nc、fatigue-test-a1s.nc），
  由 data/carvera_a1s_nc_files.py 生成到 data/nc/ 拷到 SD 卡；有 Makera 原版 Examples 文件时
  直接覆盖同名文件即可，流程不改；
- 方案里 flatness-test-a1s.nc + 软件手动的 AutoLevel 5×5，本系统用 set_work_origin +
  do_leveling 指令等价实现，不需要 SD 文件；
- 无线探针截止电压验证方案标注「待疲劳测试后再回来设置」，故放在疲劳区流程末尾补录；
- 设备可自动判定的（状态/坐标/转速/回显/扩展输入）走 carvera 指令 + assert，弹窗只做人工复核；
- PCB/激光加工结束用「等加工结束」模式（confirm + status 回 Idle 断言）：方案文件是 Makera
  原版（时长未知）且换刀提示会暂停，不能按仓库生成文件的估时 abort；疲劳/LED/4 轴空走的
  文件时长明确大于监控时长，到点 abort。

用法：
    python data/carvera_a1s_makera_flow.py               # 注入两条流程（幂等，已存在跳过）
    python data/carvera_a1s_makera_flow.py --replace     # 覆盖更新（版本 +1）
    python data/carvera_a1s_makera_flow.py <db路径>      # 指定数据库（默认仓库根 data）
"""
import os
import subprocess
import sys

#: 系统 python 没装项目依赖（fastapi 等）：不是仓库 venv 解释器时，改用 venv 重新执行本脚本
VENV_PYTHON = r"D:\PythonPro\PythonPro-test\.venv\Scripts\python.exe"
if sys.executable.lower() != VENV_PYTHON.lower() and os.path.exists(VENV_PYTHON):
    result = subprocess.run([VENV_PYTHON, "-I", os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(result.returncode)

sys.path.insert(0, r"D:\PythonPro\PythonPro-test\src")

from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.utils import json_dumps, utc_now

#: SD 卡上的加工测试文件（方案疲劳区引用的 -air 文件名，生成后拷到 SD 卡 gcodes/）
NC_FATIGUE = "/sd/gcodes/fatigue-test-a1s.nc"
NC_PCB_AIR = "/sd/gcodes/pcb-test-air.nc"
NC_LASER_AIR = "/sd/gcodes/laser-test-air.nc"
NC_4TH_AIR = "/sd/gcodes/4th-test-air.nc"


# ---------- 动作快捷构造（保持编译器要求的字典形态） ----------

def _j(var: str, message: str) -> list[dict]:
    """人工判定项：弹窗按提示填 1/0（1=合格），assert 必须为 1。"""
    return [
        {"type": "input", "variable": var, "message": message, "min": 0, "max": 1},
        {"type": "assert", "actual": var, "operator": "equals", "expected": 1},
    ]


def _m(var: str, message: str, lo: float, hi: float, ok_lo: float, ok_hi: float, unit: str | None = None) -> list[dict]:
    """人工测量项：弹窗录入实测值（lo~hi 为录入护栏），assert 方案判定区间 ok_lo~ok_hi。"""
    action = {"type": "input", "variable": var, "message": message, "min": lo, "max": hi}
    if unit:
        action["unit"] = unit
    return [action, {"type": "assert", "actual": var, "operator": "between", "expected": [ok_lo, ok_hi]}]


def _rec(var: str, message: str, lo: float, hi: float, unit: str | None = None) -> list[dict]:
    """人工记录项：方案只要求记录数值、无判定标准，只录入不 assert。"""
    action = {"type": "input", "variable": var, "message": message, "min": lo, "max": hi}
    if unit:
        action["unit"] = unit
    return [action]


def _c(message: str) -> dict:
    """人工确认：操作指引弹窗（点继续往下走）。"""
    return {"type": "confirm", "message": message}


def _x(operation: str, save_as: str | None = None, **params) -> dict:
    """execute 设备操作。"""
    action = {"type": "execute", "operation": operation, "params": params}
    if save_as:
        action["save_as"] = save_as
    return action


def _raw(command: str, save_as: str | None = None, timeout_ms: int | None = None) -> dict:
    """raw 指令（MDI/诊断命令）。"""
    params: dict = {"command": command}
    if timeout_ms:
        params["timeout_ms"] = timeout_ms
    action = {"type": "execute", "operation": "raw", "params": params}
    if save_as:
        action["save_as"] = save_as
    return action


def _sleep(ms: int) -> dict:
    return {"type": "sleep", "duration_ms": ms}


def _p(value: str, label: str) -> dict:
    return {"type": "print", "value": value, "label": label}


def _a(actual: str, operator: str, expected=None, message: str | None = None) -> dict:
    action = {"type": "assert", "actual": actual, "operator": operator}
    if expected is not None:
        action["expected"] = expected
    if message:
        action["message"] = message
    return action


def _step(sid: str, name: str, actions: list[dict], timeout_ms: int = 120000, on_fail: str = "continue", retries: int = 0) -> dict:
    return {
        "id": sid,
        "name": name,
        "protocol": "carvera",
        "timeout_ms": timeout_ms,
        "retries": retries,
        "on_fail": on_fail,
        "actions": actions,
    }


# ---------- 功能测试区（sheet 1） ----------

FUNCTIONAL_FLOW = {
    "schema_version": 1,
    "name": "Makera A1S 功能测试（功能测试区）",
    "product_model": "A1S",
    "variables": {},
    "steps": [
        # ==== 在线预检 ====
        _step("mk1_precheck", "在线预检与解锁", [
            _x("status", save_as="boot"),
            _a("boot.state", "equals", "Idle", "设备未就绪：可能正在加工或处于告警（HALT）状态"),
            _x("unlock"),
        ], on_fail="stop"),
        # ==== 1、上电归零 限位信号 失电报警 风力测试及自动对刀器信号测试 ====
        _step("mk1_power_home", "记录2.1-2.5 上电归零与指示灯", [
            _c("请领用新的有线探针装到机器上（快速换刀机型）；自动换刀机型装临时有线探针，"
               "打开机器电源（照明灯应点亮）"),
            _x("light_on"),
            _x("diagnose", save_as="dg_light"),
            _a("dg_light.misc.light", "equals", 1, "照明灯点亮后诊断回显应为 1（M821）"),
            *_j("judge_light", "2.1 照明灯是否正常？（1=是，0=否）"),
            _x("home"),
            _x("status", save_as="st_home"),
            _a("st_home.mpos.0", "between", [-0.01, 0.01], "归零后 X 机械坐标应在 ±0.01mm 内"),
            _a("st_home.mpos.1", "between", [-0.01, 0.01], "归零后 Y 机械坐标应在 ±0.01mm 内"),
            _a("st_home.mpos.2", "between", [-0.01, 0.01], "归零后 Z 机械坐标应在 ±0.01mm 内"),
            *_j("judge_led_color", "2.2 指示灯是否正常（归零黄→空闲蓝）？（1=是，0=否）"),
            *_j("judge_home_ok", "2.3 归零是否正常（各轴到位无撞/卡）？（1=是，0=否）"),
            _c("若归零曾不正常：调整限位开关后重新上电归零再确认；一直正常则直接点继续"),
            *_j("judge_home_fixed", "2.5 调整限位开关后归零是否正常（从未异常也算 1）？（1=是，0=否）"),
        ], timeout_ms=180000, on_fail="stop"),
        _step("mk1_fw_upgrade", "记录3.1 固件升级到最新", [
            _x("version", save_as="fw_ver"),
            _p("${fw_ver}", "设备固件版本回读"),
            _c("连接 USB 打开控制软件，与测试负责人确认最新版本号，升级固件并重启机器，"
               "重新连接后点继续"),
            *_j("judge_fw_latest", "3.1 固件是否已升级到负责人确认的最新版本（回读见上方打印）？"
               "（1=是，0=否）"),
            _x("status", save_as="st_fw"),
            _a("st_fw.state", "exists", None, "重启后应能重新读到设备状态"),
        ], on_fail="stop", retries=1),
        _step("mk1_main_button", "记录4.1-4.2 主按钮与蜂鸣器", [
            _x("beep_on"),
            _x("diagnose", save_as="dg_beep"),
            _a("dg_beep.misc.beep", "equals", 1, "蜂鸣器开启回显应为 1"),
            *_j("judge_buzzer", "4.2 蜂鸣器是否正常（响声清晰）？（1=是，0=否）"),
            _x("beep_off"),
            _x("diagnose", save_as="dg_beep2"),
            _a("dg_beep2.misc.beep", "equals", 0, "蜂鸣器关闭回显应为 0"),
            _c("按下主按钮：控制软件应弹出告警窗口、蜂鸣器长响 2 声、指示灯变红；观察后点继续"),
            *_j("judge_main_btn", "4.1 主按钮告警链路（弹窗+蜂鸣2声+红灯）是否正常？（1=是，0=否）"),
            _x("unlock"),
            _x("status", save_as="st_btn"),
            _a("st_btn.state", "equals", "Idle", "解锁后应恢复空闲"),
        ], on_fail="stop"),
        _step("mk1_diag_signals", "记录5.1-5.4 诊断信号（上盖/探针/对刀器/急停）", [
            _c("诊断①：用工装触发上盖限位开关并保持，点继续读取"),
            _x("diagnose", save_as="dg_cov"),
            _p("${dg_cov.limits.cover}", "上盖限位读数"),
            *_j("judge_sig_cover", "5.1 上盖限位开关信号随触发翻转？（1=是，0=否）"),
            _c("请恢复上盖，点继续"),
            _c("诊断②：按压有线探针触头并保持，点继续读取"),
            _x("diagnose", save_as="dg_prb"),
            _p("${dg_prb.probe.probe}", "有线探针读数"),
            *_j("judge_sig_probe", "5.2 有线探针信号随触发翻转？（1=是，0=否）"),
            _c("请松开探针，点继续"),
            _c("诊断③：按压自动对刀器触头并保持，点继续读取"),
            _x("diagnose", save_as="dg_cal"),
            _p("${dg_cal.probe.calib}", "自动对刀器读数"),
            *_j("judge_sig_calib", "5.3 自动对刀器信号随触发翻转？（1=是，0=否）"),
            _c("请松开对刀器，点继续"),
            _c("诊断④：按下急停按钮并保持，点继续读取"),
            _x("diagnose", save_as="dg_est"),
            _p("${dg_est.estop}", "急停信号读数"),
            *_j("judge_sig_estop", "5.4 急停信号随触发翻转？（1=是，0=否）"),
            _x("unlock"),
            _c("请复位急停旋钮并解锁恢复，点继续"),
            _x("status", save_as="st_diag"),
            _a("st_diag.state", "equals", "Idle", "急停复位解锁后应恢复空闲"),
        ], timeout_ms=180000, on_fail="stop"),
        _step("mk1_diag_power", "记录5.5-5.7/5.12 诊断：风扇/温度/照明", [
            _x("spindle_fan_on", save_as="sf50", percent=50),
            _x("diagnose", save_as="dg_sf50"),
            _p("${dg_sf50.fan.power}", "主轴风扇 50% 回显"),
            _x("spindle_fan_on", save_as="sf100", percent=100),
            _x("diagnose", save_as="dg_sf100"),
            _p("${dg_sf100.fan.power}", "主轴风扇 100% 回显"),
            _x("spindle_fan_off"),
            *_j("judge_spindle_fan", "5.5 主轴风扇 50%/100% 两档是否正常（风量差异明显）？（1=是，0=否）"),
            _x("vacuum_on", save_as="vf50", percent=50),
            _x("diagnose", save_as="dg_vf50"),
            _p("${dg_vf50.vacuum.power}", "电源风扇 50% 回显"),
            _x("vacuum_on", save_as="vf100", percent=100),
            _x("diagnose", save_as="dg_vf100"),
            _p("${dg_vf100.vacuum.power}", "电源风扇 100% 回显"),
            _x("vacuum_off"),
            *_j("judge_power_fan", "5.6 电源风扇 50%/100% 两档是否正常？（1=是，0=否）"),
            _x("status", save_as="st_temp"),
            _p("${st_temp.spindle.temp}", "电源温度读数（℃）"),
            *_rec("meas_power_temp", "5.7 电源温度记录（℃）", 0, 120, unit="℃"),
            _x("light_on"),
            _x("diagnose", save_as="dg_lt1"),
            _a("dg_lt1.misc.light", "equals", 1, "照明开回显应为 1"),
            _x("light_off"),
            _x("diagnose", save_as="dg_lt2"),
            _a("dg_lt2.misc.light", "equals", 0, "照明关回显应为 0"),
            *_j("judge_diag_light", "5.12 诊断页照明灯开关是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("mk1_probe_laser", "记录6.1 有线探针激光输出", [
            _x("tool_sensor_power_on"),
            _x("diagnose", save_as="dg_lsr1"),
            _a("dg_lsr1.tool_sensor_pwr", "equals", 1, "M831 开启后回显应为 1"),
            *_j("judge_laser_visible", "6.1 有线探针激光输出是否正常（目视可见）？（1=是，0=否）"),
            _x("tool_sensor_power_off"),
            _x("diagnose", save_as="dg_lsr2"),
            _a("dg_lsr2.tool_sensor_pwr", "equals", 0, "M832 关闭后回显应为 0"),
        ], on_fail="continue"),
        _step("mk1_cabin_fan", "记录7.1 机舱风扇（M871 三档）", [
            _raw("M871 S50"),
            _sleep(1000),
            _raw("M871 S100"),
            _sleep(1000),
            _raw("M871 S0"),
            *_j("judge_cabin_fan", "7.1 机舱风扇 S50/S100/S0 三档是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("mk1_can", "记录8.1 CAN 接口（M942）", [
            _c("请将 CAN 测试工装插入机器 CAN 接口，点继续执行 M942"),
            _raw("M942", save_as="can_resp", timeout_ms=30000),
            _p("${can_resp}", "M942 测试回显"),
            *_j("judge_can_ok", "8.1 CAN 接口工作是否正常？（1=是，0=否）"),
            _c("测试完成，请拔下 CAN 工装"),
        ], on_fail="continue"),
        # ==== 2、LED 灯条稳定性测试 ====
        _step("mk2_led_stability", "LED 灯条稳定性（check_led + 疲劳文件观测 2min）", [
            _raw("check_led", save_as="led_resp"),
            _p("${led_resp}", "check_led 回显"),
            *_j("judge_led_check", "执行 check_led：整条灯带是否全段点亮、无死灯/明显色差？（1=是，0=否）"),
            _x("play", path=NC_FATIGUE),
            _x("status", save_as="led_run"),
            _a("led_run.state", "equals", "Run", "疲劳测试文件应进入加工状态（正常应一直亮红灯）"),
            _sleep(55000),
            _sleep(55000),
            _sleep(10000),
            _x("status", save_as="led_obs"),
            _a("led_obs.state", "not_equals", "Alarm", "观测期间不应进入告警"),
            *_m("meas_led_faults", "观测 2 分钟 LED 灯异常次数（异常 ≤2 次合格）", 0, 10, 0, 2, unit="次"),
            _raw("abort"),
            _x("status", save_as="led_end"),
            _a("led_end.state", "equals", "Idle", "停止后应回空闲"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 3、主轴打刀功能测试 ====
        _step("mk2_tool_clamp", "主轴打刀/拉刀（M490.2 / M490.1）", [
            _c("双人确认：操作工手持工具准备接住夹头中的铣刀，复核人在旁确认，点继续松刀"),
            _raw("M490.2", save_as="clamp_out"),
            *_j("judge_clamp_out", "打刀（松刀）是否顺畅、刀具可取出？（1=是，0=否）"),
            _c("请放入带套环的钨钢棒，点继续拉刀"),
            _raw("M490.1", save_as="clamp_in"),
            _sleep(1000),
            *_j("judge_clamp_in", "拉刀后刀具是否被夹牢（手动拉不出、无异常撞击声）？（1=是，0=否）"),
        ], on_fail="stop"),
        # ==== 4、集尘器控制测试 ====
        _step("mk2_vacuum_ext", "集尘器控制（扩展输出/扩展输入）", [
            _c("请将测试用集尘器信号线接入扩展插头，集尘器上电并切换到 Auto 模式，点继续"),
            _x("ext_out_on", save_as="eo50", percent=50),
            _x("diagnose", save_as="dg_eo50"),
            _p("${dg_eo50.misc.ext_out_level}", "扩展输出 50% 回显"),
            _x("ext_out_on", save_as="eo100", percent=100),
            _x("diagnose", save_as="dg_eo100"),
            _p("${dg_eo100.misc.ext_out_level}", "扩展输出 100% 回显"),
            _x("ext_out_off"),
            *_j("judge_ext_suction", "2.1 扩展输出 0%/50%/100% 三档集尘吸力差异是否明显？（1=是，0=否）"),
            _c("请拿掉集尘滤芯（人为触发告警），点继续读扩展输入"),
            _x("diagnose", save_as="dg_ein"),
            _p("${dg_ein.misc.ext_in}", "扩展输入读数"),
            *_j("judge_ext_in", "2.2 扩展输入是否正常触发？（1=是，0=否）"),
            _c("请装回集尘滤芯，点继续"),
        ], on_fail="continue"),
        # ==== 5、无线探针设置及测试 ====
        _step("mk2_wireless_probe", "无线探针设置与测试（M470/M471/M841）", [
            *_rec("wp_code", "输入机器编号后 5 位（去掉开头的零，作为无线探针接收端地址）", 1, 99999),
            _raw("M470 S${wp_code}", save_as="m470"),
            _raw("get wp", save_as="wp_query"),
            _p("${wp_query}", "get wp 回读"),
            *_j("judge_wp_addr", "1 无线探针接收端地址设置是否成功（对照上方 get wp 回读）？（1=是，0=否）"),
            _x("probe_pair"),
            _c("M471 已下发：请长按无线探针进行配对，观察是否成功，点继续"),
            *_j("judge_wp_pair", "2 无线探针配对是否正常？（1=是，0=否）"),
            _c("请手动按压无线探针，诊断界面观察触发，点继续读取"),
            _x("diagnose", save_as="dg_wpt"),
            _p("${dg_wpt.probe.probe}", "无线探针触发读数"),
            *_j("judge_wp_trigger", "3 无线探针触发是否正常？（1=是，0=否）"),
            _c("请手动按压有线探针，诊断界面观察触发，点继续读取"),
            _x("diagnose", save_as="dg_wpd"),
            _p("${dg_wpd.probe.probe}", "有线探针触发读数"),
            *_j("judge_wp_wired", "4 有线探针触发是否正常？（1=是，0=否）"),
            _c("请将无线探针放入刀架（充电座），点继续运行 M841 充电"),
            _x("wp_change_power_on"),
            _x("status", save_as="st_wpchg"),
            _p("${st_wpchg.probe_voltage}", "探针电压读数（V）"),
            *_j("judge_wp_charge", "5 无线探针充电是否正常（充电 LED 点亮）？（1=是，0=否）"),
            _x("wp_change_power_off"),
            *_rec("wp_id", "6a 无线探针编号记录（见探针标签）", 0, 999999),
            *_j("judge_wp_laser", "6b 无线探针激光输出是否正常？（1=是，0=否）"),
            *_rec("meas_wp_voltage", "6c 探针电压记录（V）", 3, 4.5, unit="V"),
            _c("6d 截止充电电压验证需待探针充满电之后观察（按方案在疲劳测试区流程末尾补录），"
               "此处先跳过"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 6、旋转轴功能测试 ====
        _step("mk2_rotary_360", "旋转轴：4 轴正反 360°（记录1/2/3）", [
            _c("请关机连接 4 轴工装，开机并连上控制软件，等待 4 轴自动归零完成；"
               "在卡盘上贴箭头标签指向主轴箱中心点，点继续"),
            _x("status", save_as="rot0"),
            _a("rot0.state", "equals", "Idle", "4 轴工装就绪后应回空闲"),
            _x("jog", save_as=None, axis="A", distance=360),
            _sleep(3000),
            _x("status", save_as="rot360"),
            _p("${rot360.mpos.3}", "A 轴正转 360° 后坐标"),
            *_j("judge_rot_dir", "1/3 旋转轴正转 360°、反转 360°：方向是否符合右手螺旋、箭头回位？"
               "（1=是，0=否）"),
            _x("jog", save_as=None, axis="A", distance=-360),
            _sleep(3000),
            _x("status", save_as="rot360b"),
            _a("rot360b.mpos.3", "between", [-0.1, 0.1], "反转 360° 应回原位（误差 ≤0.1°）"),
            *_j("judge_rot_angle", "2 旋转角度是否正常（360° 到位）？（1=是，0=否）"),
        ], timeout_ms=240000, on_fail="stop"),
        _step("mk2_rotary_rehome", "旋转轴：45° 与回工作原点（记录4）", [
            _x("jog", save_as=None, axis="A", distance=45),
            _sleep(2000),
            _x("status", save_as="rot45"),
            _a("rot45.mpos.3", "between", [44.9, 45.1], "旋转 45° 到位误差应 ≤0.1°"),
            _c("请把箭头标签移动到当前位置标记，点继续设置 A=0 并重启机器"),
            _x("set_work_position", save_as=None, axis="A", value=0),
            _c("请 Reset 重启机器并等待归零结束，点继续"),
            _x("status", save_as="rot_rs"),
            _a("rot_rs.state", "equals", "Idle", "重启归零后应回空闲"),
            _x("goto", save_as=None, target="work_origin"),
            _sleep(3000),
            *_j("judge_rot_rehome", "4 点击回到 Work Origin 后旋转轴是否正确回到工作原点"
               "（箭头对准标记）？（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="continue"),
        _step("mk2_5th_axis", "旋转轴：5 轴功能（check_5th，记录5）", [
            _c("请使用 4 轴工装装好 5 轴，在 MDI 运行 check_5th：观察正转、触发零点开关后反转"
               "一个角度，点继续"),
            *_j("judge_5th_run", "5 check_5th 正转/零点触发/反转动作是否正常？（1=是，0=否）"),
            *_j("judge_5th_alarm", "5 轴全程是否无报警？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 7、主轴旋转测试及温度传感器测试 ====
        _step("mk2_spindle_speeds", "主轴旋转测试与温度传感器（5000~24000 转）", [
            _c("请用手拧主轴确认旋转顺畅并装上测试刀具，点继续"),
            _x("spindle_on", save_as=None, rpm=5000),
            _sleep(2000),
            _x("status", save_as="sp5k"),
            _a("sp5k.spindle.current", "between", [4750, 5250], "5000 转实际转速应 ±5%"),
            _sleep(20000),
            _x("spindle_on", save_as=None, rpm=10000),
            _sleep(2000),
            _x("status", save_as="sp10k"),
            _a("sp10k.spindle.current", "between", [9500, 10500], "10000 转实际转速应 ±5%"),
            _sleep(20000),
            _raw("M3 S20000"),
            _sleep(2000),
            _x("status", save_as="sp20k"),
            _a("sp20k.spindle.current", "between", [19000, 21000], "20000 转实际转速应 ±5%"),
            _sleep(20000),
            _raw("M3 S24000"),
            *_m("meas_24k_time", "24000 转升速用时（秒，方案要求 3 分钟以内）", 0, 600, 0, 180, unit="秒"),
            _x("status", save_as="sp24k"),
            _a("sp24k.spindle.current", "between", [22800, 25200], "24000 转实际转速应 ±5%"),
            _sleep(15000),
            _x("spindle_off"),
            *_j("judge_spindle_noise", "3 各档转速运行是否无异响、声音不大？（1=是，0=否）"),
            _c("请在主轴旋转后（可再启动低转速）来回拉扯主轴电源线，观察接头处，点继续"),
            _x("spindle_off"),
            *_j("judge_spindle_cable", "4 主轴电源线接头是否无松动接触不良？（1=是，0=否）"),
            _x("status", save_as="st_stemp"),
            _p("${st_stemp.spindle.temp}", "主轴旋转结束后温度读数（℃）"),
            *_rec("meas_spindle_temp", "5 主轴旋转结束后温度记录（℃）", 0, 120, unit="℃"),
            *_j("judge_temp_sensor", "5 温度传感器是否正常（旋转后温度有上升）？（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 8、主轴跳动与垂直度测试 ====
        _step("mk2_spindle_runout", "主轴径向跳动（200 转，≤2 丝）", [
            _c("请安装百分表到台面，主轴装默认钨钢棒，点继续后主轴 200 转、Z 从限位处下降 40"),
            _raw("M3 S200"),
            _sleep(2000),
            {"type": "send", "data": "G91G1Z-40F300", "encoding": "text"},
            _sleep(3000),
            *_m("meas_runout", "主轴径向跳动表读数（mm，应在 2 丝以内）", 0, 0.5, 0, 0.02, unit="mm"),
            _raw("M5"),
            {"type": "send", "data": "G91G1Z40F300", "encoding": "text"},
            _sleep(2000),
        ], timeout_ms=180000, on_fail="stop"),
        _step("mk2_squareness", "Z 轴垂直度（加长棒，5cm ≤0.2mm）", [
            _c("请手动更换加长钨钢棒（百分表固定块不拆），表针压左右方向，点继续"),
            {"type": "send", "data": "G91G1Z-50F200", "encoding": "text"},
            _sleep(5000),
            *_m("meas_sq_x", "左右方向 Z 轴垂直度（移动 5cm 误差 mm，应 ≤0.2）", 0, 2, 0, 0.2, unit="mm"),
            {"type": "send", "data": "G91G1Z50F200", "encoding": "text"},
            _sleep(4000),
            _c("请把表针换到前后方向，点继续"),
            {"type": "send", "data": "G91G1Z-50F200", "encoding": "text"},
            _sleep(5000),
            *_m("meas_sq_y", "前后方向 Z 轴垂直度（移动 5cm 误差 mm，应 ≤0.2）", 0, 2, 0, 0.2, unit="mm"),
            {"type": "send", "data": "G91G1Z50F200", "encoding": "text"},
            _sleep(4000),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 9、重复定位精度测试 ====
        _step("mk3_home_repeat", "重复定位精度：三轴归零 2 次 + 回差（≤1.5 丝）", [
            _c("请固定百分表（表针分别对 X/Y/Z 归零位置），先测试归零后移动到锚点 1 点 Work Origin"
               "最快归零；点继续开始 X 轴"),
            _x("home"),
            *_rec("meas_hx1", "X 轴归零 1 表读数（mm）", -1, 1, unit="mm"),
            _x("home"),
            *_rec("meas_hx2", "X 轴归零 2 表读数（mm）", -1, 1, unit="mm"),
            *_m("meas_hdx", "X 轴两次归零回差（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("home"),
            *_rec("meas_hy1", "Y 轴归零 1 表读数（mm）", -1, 1, unit="mm"),
            _x("home"),
            *_rec("meas_hy2", "Y 轴归零 2 表读数（mm）", -1, 1, unit="mm"),
            *_m("meas_hdy", "Y 轴两次归零回差（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("home"),
            *_rec("meas_hz1", "Z 轴归零 1 表读数（mm）", -1, 1, unit="mm"),
            _x("home"),
            *_rec("meas_hz2", "Z 轴归零 2 表读数（mm）", -1, 1, unit="mm"),
            *_m("meas_hdz", "Z 轴两次归零回差（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
        ], timeout_ms=300000, on_fail="stop"),
        _step("mk3_calib_repeat", "自动对刀器回差（HOME+Calibrate 两次）", [
            _c("请 HOME 后用对刀器 Calibrate 设 Z=0，点继续连测 2 次"),
            _x("home"),
            _x("calibrate_tool"),
            _x("status", save_as="cal1"),
            _p("${cal1.tool.tlo}", "第 1 次 Calibrate TLO"),
            _x("calibrate_tool"),
            _x("status", save_as="cal2"),
            _p("${cal2.tool.tlo}", "第 2 次 Calibrate TLO"),
            *_m("meas_calib_range", "自动对刀器回差（两次差值 mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
        ], timeout_ms=300000, on_fail="stop"),
        _step("mk3_move_backlash", "三轴移动回差与丝杆异响", [
            _x("jog", save_as=None, axis="X", distance=-10),
            _x("jog", save_as=None, axis="X", distance=10),
            _sleep(1000),
            *_m("meas_mv_xn", "移动回差 X-（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("jog", save_as=None, axis="X", distance=10),
            _x("jog", save_as=None, axis="X", distance=-10),
            _sleep(1000),
            *_m("meas_mv_xp", "移动回差 X+（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("jog", save_as=None, axis="Y", distance=-10),
            _x("jog", save_as=None, axis="Y", distance=10),
            _sleep(1000),
            *_m("meas_mv_yn", "移动回差 Y-（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("jog", save_as=None, axis="Y", distance=10),
            _x("jog", save_as=None, axis="Y", distance=-10),
            _sleep(1000),
            *_m("meas_mv_yp", "移动回差 Y+（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("jog", save_as=None, axis="Z", distance=-5),
            _x("jog", save_as=None, axis="Z", distance=5),
            _sleep(1000),
            *_m("meas_mv_zn", "移动回差 Z-（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            _x("jog", save_as=None, axis="Z", distance=5),
            _x("jog", save_as=None, axis="Z", distance=-5),
            _sleep(1000),
            *_m("meas_mv_zp", "移动回差 Z+（mm，应 ≤1.5 丝）", 0, 1, 0, 0.015, unit="mm"),
            *_j("judge_screw_noise", "5 测试回差过程中丝杆是否无异响？（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 10/11、X 轴与 Y 轴和台面平行度 ====
        _step("mk3_x_parallel", "X 轴与台面平行度（25cm ≤0.2mm）", [
            _c("请将百分表打在台面铝板前侧，确认 X 行程路径无干涉，点继续"),
            {"type": "send", "data": "G91G1X250F1000", "encoding": "text"},
            _sleep(20000),
            *_m("meas_par_x", "X 轴平行度偏差（25cm 行程 mm，应 ≤0.2）", 0, 2, 0, 0.2, unit="mm"),
            {"type": "send", "data": "G91G1X-250F1000", "encoding": "text"},
            _sleep(20000),
        ], timeout_ms=240000, on_fail="continue"),
        _step("mk3_y_parallel", "Y 轴与台面平行度（18cm ≤0.2mm）", [
            _c("请将百分表打在台面侧面，点继续走 Y 180mm"),
            {"type": "send", "data": "G91G1Y180F1000", "encoding": "text"},
            _sleep(15000),
            *_m("meas_par_y", "Y 轴平行度偏差（18cm 行程 mm，应 ≤0.2）", 0, 2, 0, 0.2, unit="mm"),
            {"type": "send", "data": "G91G1Y-180F1000", "encoding": "text"},
            _sleep(15000),
        ], timeout_ms=180000, on_fail="continue"),
        # ==== 初始配置 ====
        _step("mk4_initial_config", "初始配置：USB 连接与机器命名", [
            _x("model_info", save_as="mi_cfg"),
            _p("${mi_cfg.model}", "机型信息"),
            _p("${sn}", "当前连接机器 SN"),
            *_j("judge_usb_conn", "1 USB 方式连接机器是否成功？（1=是，0=否）"),
            _c("请在控制软件高级配置里修改机器名：Makera-A1SATC-机器编号后 6 位"
               "（快速换刀机型为 Makera-A1SQTC-编号后 6 位），WiFi 名会自动同步，点继续"),
            *_rec("machine_code6", "机器编号后 6 位记录", 0, 999999),
            *_j("judge_name_set", "3 机器名设置是否成功？（1=是，0=否）"),
            *_j("judge_wifi_name", "2 WiFi 名设置是否成功（与机器名相同）？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 基础坐标参数标定与设置 ====
        _step("mk4_anchor_usb", "后侧 USB 充电与手动对刀器信号", [
            _c("请用 USB 工装测试机器后侧 USB 充电，点继续"),
            *_j("judge_usb_charge", "1 后侧 USB 充电是否正常？（1=是，0=否）"),
            _c("请把三轴移动到中间位置，磁吸手动对刀器到主轴夹头上侧，点继续测试信号"),
            *_j("judge_manual_sensor", "2 手动对刀器信号与反应是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("mk4_anchor_calib", "锚点 1 标定与生效", [
            _c("请用手动对刀器标定锚点 1 位置并配置到系统，点 Apply 生效后重启机器，"
               "等归零结束再点继续"),
            *_rec("meas_anchor_x", "锚点 1-X 记录（mm）", -400, 400, unit="mm"),
            *_rec("meas_anchor_y", "锚点 1-Y 记录（mm）", -400, 400, unit="mm"),
            _x("status", save_as="st_anc"),
            _a("st_anc.state", "equals", "Idle", "重启归零后应回空闲"),
            *_j("judge_anchor_apply", "3 锚点 1 配置是否生效（重启后标定值保持）？（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="stop"),
        _step("mk4_probe_repeat", "有线探针精度初测（Calibrate 5 次 ≤2 丝）", [
            _x("change_tool", save_as=None, tool=0),
            _c("已换探针：请 HOME 后 Calibrate 设 Z=0，点继续连测 5 次（精度应 2 丝以内）"),
            _x("calibrate_tool"),
            _x("status", save_as="pr1"),
            _p("${pr1.tool.tlo}", "第 1 次 Calibrate TLO"),
            _x("calibrate_tool"),
            _x("status", save_as="pr2"),
            _p("${pr2.tool.tlo}", "第 2 次 Calibrate TLO"),
            _x("calibrate_tool"),
            _x("status", save_as="pr3"),
            _p("${pr3.tool.tlo}", "第 3 次 Calibrate TLO"),
            _x("calibrate_tool"),
            _x("status", save_as="pr4"),
            _p("${pr4.tool.tlo}", "第 4 次 Calibrate TLO"),
            _x("calibrate_tool"),
            _x("status", save_as="pr5"),
            _p("${pr5.tool.tlo}", "第 5 次 Calibrate TLO"),
            *_m("meas_probe5_range", "有线探针精度：5 次 Calibrate 极差（mm，应 ≤2 丝）", 0, 1, 0, 0.02, unit="mm"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== X 轴直线度校准与复检 ====
        _step("mk4_x_straightness", "X 轴直线度校准（M376）与复检", [
            _c("请清理台面：台面板左右两端放两个相同厚度量块（精度面朝上，靠 Y 向中心、避开螺丝"
               "孔），量块上放大理石直尺；有线探针装主轴并移到大理石上方待测区域，点继续"),
            _raw("M376", save_as="m376", timeout_ms=240000),
            _p("${m376}", "M376 回显（应报 succeed 与 Total Points/Max deviation）"),
            *_j("judge_m376_ok", "4 M376 是否执行成功报 succeed？（1=是，0=否）"),
            *_rec("meas_m376_dev", "4 Max deviation 记录（mm）", 0, 2, unit="mm"),
            _c("请将百分表装到 Z 轴托板上、表针靠在大理石上表面，检查 X 加工行程内跳动，点继续"),
            *_m("meas_x_recheck", "5 复检百分表跳动（mm，应在 ±0.03 内）", 0, 1, 0, 0.03, unit="mm"),
            *_j("judge_archive", "6 是否已把 M376 Total Points 行拷贝到 x_calidata.txt 并存档？"
               "（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 台面平整度测试 ====
        _step("mk4_flatness", "台面平整度（AutoLevel 5×5 ≤0.5mm）", [
            _c("请清理台面并确保无异物；原点将设在锚点 1 相对 0,0（流程自动设置），点继续"),
            _x("set_work_origin", save_as=None, x=0, y=0),
            _x("do_leveling", save_as=None, x=10, y=10, width=380, height=280, x_points=5, y_points=5, clearance=5),
            _x("status", save_as="st_flat"),
            _p("${st_flat.leveling_offset}", "调平偏移读数"),
            *_m("meas_flat_dev", "平整度最大偏差（mm，应 ≤0.5）", 0, 3, 0, 0.5, unit="mm"),
        ], timeout_ms=300000, on_fail="continue"),
        # ==== 电机异常测试 ====
        _step("mk4_motor_block", "电机异常：三轴阻挡报警与晃量", [
            _c("请将阻挡工装装到 X+ 向行程中段，点继续后自动点动 X+5"),
            {"type": "send", "data": "G91G0X5", "encoding": "text"},
            _sleep(1500),
            _x("diagnose", save_as="blk_dg_x"),
            _p("${blk_dg_x.limits}", "限位读数"),
            *_j("judge_block_xp", "1 X+ 阻挡是否立即报警停机？（1=是，0=否）"),
            _c("请拆除阻挡工装，点继续解锁恢复"),
            _x("unlock"),
            _x("status", save_as="blk_rec_x"),
            _a("blk_rec_x.state", "equals", "Idle", "解锁后应恢复空闲"),
            _c("请将阻挡工装装到 Y+ 向行程中段，点继续后自动点动 Y+5"),
            {"type": "send", "data": "G91G0Y5", "encoding": "text"},
            _sleep(1500),
            _x("diagnose", save_as="blk_dg_y"),
            _p("${blk_dg_y.limits}", "限位读数"),
            *_j("judge_block_yp", "1 Y+ 阻挡是否立即报警停机？（1=是，0=否）"),
            _c("请拆除阻挡工装，点继续解锁恢复"),
            _x("unlock"),
            _x("status", save_as="blk_rec_y"),
            _a("blk_rec_y.state", "equals", "Idle", "解锁后应恢复空闲"),
            _c("请将阻挡工装垫到 Z 轴下方，点继续后自动点动 Z-5"),
            {"type": "send", "data": "G91G0Z-5", "encoding": "text"},
            _sleep(1500),
            _x("diagnose", save_as="blk_dg_z"),
            _p("${blk_dg_z.limits}", "限位读数"),
            *_j("judge_block_zn", "1 Z- 阻挡是否立即报警停机？（1=是，0=否）"),
            _c("请拆除阻挡工装，点继续解锁恢复"),
            _x("unlock"),
            _x("status", save_as="blk_rec_z"),
            _a("blk_rec_z.state", "equals", "Idle", "解锁后应恢复空闲"),
            *_j("judge_axis_loose", "2 阻挡测试后上电用手晃动三轴：是否无明显晃量？（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="stop"),
        # ==== 激光功能测试 ====
        _step("mk4_laser_func", "激光功能（弱光测试）", [
            _c("请将测试用激光模块装到主轴上并接好激光连线，点继续"),
            _x("laser_enter"),
            _x("laser_test_enter"),
            _sleep(1000),
            *_j("judge_laser_out", "1 激光是否正常出光（弱光可见）？（1=是，0=否）"),
            _x("laser_test_exit"),
            _x("laser_exit"),
        ], on_fail="continue"),
        # ==== 吹气及电磁阀功能测试 ====
        _step("mk4_air_solenoid", "吹气与电磁阀（M7/M9）", [
            _c("请先把主轴侧面出气嘴紧闭，接上气路（慢慢接以免漏气过快），点继续开 M7"),
            _x("air_blow_on"),
            _x("diagnose", save_as="dg_air1"),
            _a("dg_air1.air", "equals", 1, "M7 开启后吹气回显应为 1"),
            *_j("judge_air_flow", "1 气路是否畅通且无明显漏气？（1=是，0=否）"),
            *_j("judge_air_adjust", "2 出气嘴是否可顺畅调节出气量？（1=是，0=否）"),
            _x("air_blow_off"),
            _x("diagnose", save_as="dg_air2"),
            _a("dg_air2.air", "equals", 0, "M9 关闭后吹气回显应为 0"),
            *_j("judge_solenoid", "3 电磁阀动作与气密性是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 机器内置 Wifi 测试 ====
        _step("mk4_wifi_machine", "机器内置 WiFi", [
            _x("wifi_scan", save_as="wifi_list", timeout_ms=15000),
            _p("${wifi_list}", "WiFi 扫描结果"),
            *_j("judge_wifi_conn", "1 电脑 WiFi 连到机器 WiFi 名并添加连接是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 摄像头测试 / 摄像头标定 ====
        _step("mk4_camera", "摄像头清晰度与焦距", [
            {"type": "camera_view", "message": "请观察摄像头实时画面：四角无虚焦、无污点后点确认", "timeout_ms": 120000},
            *_j("judge_camera", "1 摄像头画面是否清晰正常？（1=是，0=否）"),
            *_m("meas_focus", "2 摄像头焦距实测（cm，应 38cm 左右）", 20, 60, 35, 41, unit="cm"),
        ], on_fail="continue"),
        _step("mk4_camera_calib", "摄像头标定（VCalStart）", [
            _c("请清理台面密度板：标定板用销钉固定在锚点 1 位置（保持平整水平），摄像头无遮挡，"
               "点继续"),
            {"type": "camera_view",
             "message": "请观察摄像头实时画面：标定板识别与画面正常后点确认，确认后执行 VCalStart"
                        "（标定期间可在设备屏幕观察输出）",
             "timeout_ms": 300000},
            _raw("VCalStart", save_as="vcal", timeout_ms=240000),
            _p("${vcal}", "VCalStart 回显"),
            *_j("judge_vcal", "1 摄像头标定是否成功（MDI 显示 success，fail 排查后重试成功也算）？"
               "（1=是，0=否）"),
        ], timeout_ms=300000, on_fail="continue"),
        # ==== 测试蓝牙配网 ====
        _step("mk4_bt_config", "蓝牙配网", [
            _c("请打开控制软件蓝牙配网功能，找到对应机器名的蓝牙记录，选择测试 WiFi 配网"
               "（便于下一步疲劳/加工测试），点继续"),
            *_j("judge_bt", "1 蓝牙配网是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 重置出厂默认值 ====
        _step("mk4_factory_defaults", "重置出厂默认值", [
            _x("config_default"),
            _x("config_get", save_as="fd_cfg", key="stop_on_cover_open"),
            _p("${fd_cfg}", "恢复后抽查 stop_on_cover_open"),
            *_j("judge_defaults", "1 是否已把当前配置保存为出厂设置（DEFAULT），抽查一致？"
               "（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 测试收尾 ====
        _step("mk4_finish", "测试收尾：拆 5 轴驱动/装钣金/外观", [
            _c("请关机拔掉测试用 5 轴 8825 驱动（只保留 4 轴驱动），安装 A1S 主轴外罩上盖钣金"
               "与外框上背板钣金，重新上电开机，点继续"),
            _x("status", save_as="fin0"),
            _a("fin0.state", "equals", "Idle", "重新上电后应回空闲"),
            _x("home"),
            *_j("judge_no5alarm", "1 拔 5 轴驱动后上电是否无报警、4 轴归零正常？（1=是，0=否）"),
            *_j("judge_sheet_look", "4 新装钣金是否无划痕/污点/掉漆/变形？（1=是，0=否）"),
            _x("goto", save_as=None, target="clearance"),
            _x("status", save_as="fin1"),
            _a("fin1.state", "equals", "Idle", "收尾应回空闲"),
        ], timeout_ms=300000, on_fail="stop"),
    ],
}


# ---------- 疲劳与加工测试区（sheet 2） ----------

#: 疲劳监控：33 步 × 每步 4 次（55s + 状态采样）≈ 2h01；文件时长 132min > 监控时长，末步 abort
FATIGUE_MONITOR_STEPS = 33
FATIGUE_SAMPLES_PER_STEP = 4

#: PCB 监控：5 步 × 每步 4 次（55s）≈ 18min；20 次状态查询后等加工自然结束（等结束模式）
PCB_MONITOR_STEPS = 5
PCB_SAMPLES_PER_STEP = 4

#: 激光监控：4 步 × 每步 5 次（20s）≈ 6.7min；同样等加工自然结束
LASER_MONITOR_STEPS = 4
LASER_SAMPLES_PER_STEP = 5

#: 4 轴空走监控：5 次 × 55s ≈ 5min（方案：空走 5 分钟），文件 5.5min > 监控时长，到点 abort
DRYRUN_SAMPLES = 5


def _monitor_actions(prefix: str, index: int, samples: int, sleep_ms: int, last: bool) -> list[dict]:
    """一段监控动作：N 次（sleep + 状态采样 + 未告警断言）；last 时收尾。"""
    actions: list[dict] = []
    for k in range(1, samples + 1):
        actions.append(_sleep(sleep_ms))
        actions.append(_x("status", save_as=f"{prefix}_{index:02d}{k}"))
        actions.append(_a(f"{prefix}_{index:02d}{k}.state", "not_equals", "Alarm", "运行中进入告警状态"))
    if last:
        actions.append(_raw("abort"))
        actions.append(_x("status", save_as=f"{prefix}_end"))
        actions.append(_a(f"{prefix}_end.state", "equals", "Idle", "停止后应回空闲"))
    return actions


def _fatigue_monitor() -> list[dict]:
    """2h 疲劳运行监控步骤（每步 ≤5min：4×55s + 采样）。"""
    steps = []
    for i in range(1, FATIGUE_MONITOR_STEPS + 1):
        minutes = i * FATIGUE_SAMPLES_PER_STEP * 55 // 60
        steps.append(_step(
            f"ft1_mon{i:02d}",
            f"疲劳运行监控 {i}/{FATIGUE_MONITOR_STEPS}（约 {minutes} 分钟）",
            _monitor_actions("fm", i, FATIGUE_SAMPLES_PER_STEP, 55000, last=i == FATIGUE_MONITOR_STEPS),
            timeout_ms=300000,
            on_fail="stop",
        ))
    return steps


def _pcb_monitor() -> list[dict]:
    """PCB 加工监控：换 2/3 号刀提示判定插在监控块之间，末步等加工自然结束。"""
    steps = []
    for i in range(1, PCB_MONITOR_STEPS + 1):
        actions = _monitor_actions("pm", i, PCB_SAMPLES_PER_STEP, 55000, last=False)
        if i == 2:
            actions += _j("judge_pcb_t2", "1 换 2 号铣刀提示与指示灯刀号是否一致？（1=是，0=否）")
        if i == 3:
            actions += _j("judge_pcb_t3", "1 换 3 号铣刀提示与指示灯刀号是否一致？（1=是，0=否）")
        if i == PCB_MONITOR_STEPS:
            actions += [
                _c("请等待 PCB 加工自然结束（或确认已结束），点继续"),
                _x("status", save_as="pm_done"),
                _a("pm_done.state", "equals", "Idle", "加工应已结束回空闲"),
            ]
        steps.append(_step(f"ft7_pcb_mon{i:02d}", f"PCB 加工监控 {i}/{PCB_MONITOR_STEPS}", actions,
                           timeout_ms=300000, on_fail="stop"))
    return steps


def _laser_monitor() -> list[dict]:
    """激光加工监控（短间隔采样），末步等加工自然结束。"""
    steps = []
    for i in range(1, LASER_MONITOR_STEPS + 1):
        actions = _monitor_actions("lm", i, LASER_SAMPLES_PER_STEP, 20000, last=False)
        if i == LASER_MONITOR_STEPS:
            actions += [
                _c("请等待激光加工自然结束（或确认已结束），点继续"),
                _x("status", save_as="lm_done"),
                _a("lm_done.state", "equals", "Idle", "加工应已结束回空闲"),
            ]
        steps.append(_step(f"ft8_laser_mon{i:02d}", f"激光加工监控 {i}/{LASER_MONITOR_STEPS}", actions,
                           timeout_ms=300000, on_fail="continue"))
    return steps


FATIGUE_FLOW = {
    "schema_version": 1,
    "name": "Makera A1S 疲劳与加工测试（疲劳测试区）",
    "product_model": "A1S",
    "variables": {},
    "steps": [
        _step("ft1_precheck", "在线预检与解锁", [
            _x("status", save_as="boot2"),
            _a("boot2.state", "equals", "Idle", "设备未就绪：可能正在加工或处于告警状态"),
            _x("unlock"),
        ], on_fail="stop"),
        # ==== 1、疲劳测试 ====
        _step("ft1_fatigue_start", "疲劳测试启动（fatigue-test-a1s.nc）", [
            _c("请确认机器与工装状态正常，点继续启动疲劳测试（约 2 小时，不能有报错；"
               "期间无线探针可放刀架充电）"),
            _x("play", path=NC_FATIGUE),
            _x("status", save_as="ft_run"),
            _a("ft_run.state", "equals", "Run", "疲劳测试文件应进入加工状态"),
        ], timeout_ms=60000, on_fail="stop"),
        *_fatigue_monitor(),
        _step("ft1_fatigue_judge", "疲劳测试判定（无报错/无异响）", [
            *_j("judge_fatigue_noerr", "1 疲劳测试约 2 小时运行是否无报错？（1=是，0=否）"),
            *_j("judge_fatigue_noise", "2 疲劳测试过程是否无异响？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft2_axis_loose", "疲劳后三轴晃量", [
            _c("请在上电情况下用手前后左右上下晃动三轴，点继续"),
            *_j("judge_axis_loose2", "1 疲劳测试后三轴是否无明显晃量？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft3_spindle_wobble", "疲劳后主轴晃量（≤2 丝）", [
            _c("请用手前后左右推主轴上的钨钢棒，点继续"),
            *_j("judge_wobble_visible", "1 主轴是否无明显晃动量？（1=是，0=否）"),
            *_m("meas_wobble", "2 主轴晃动量（mm，应小于 2 丝）", 0, 0.5, 0, 0.02, unit="mm"),
        ], on_fail="continue"),
        _step("ft4_spindle_noise", "疲劳后主轴异响（3000/7000/14000 转）", [
            _x("spindle_on", save_as=None, rpm=3000),
            _sleep(15000),
            _x("spindle_on", save_as=None, rpm=7000),
            _sleep(15000),
            _raw("M3 S14000"),
            _sleep(15000),
            _x("spindle_off"),
            *_j("judge_noise2", "1 三档转速下主轴是否无明显异响？（1=是，0=否）"),
        ], timeout_ms=180000, on_fail="stop"),
        _step("ft5_wifi_rssi", "WiFi 信号强度（≥-60）", [
            _c("请用精准测速 APP 把手机放置于机器旁测 WiFi 信号强度，点继续录入"),
            {"type": "input", "variable": "meas_rssi", "message": "1 WiFi 信号强度（dBm，应不低于 -60）",
             "min": -100, "max": 0, "unit": "dBm"},
            {"type": "assert", "actual": "meas_rssi", "operator": "gte", "expected": -60,
             "message": "WiFi 信号强度不应低于 -60dBm"},
        ], on_fail="continue"),
        # ==== 2、加工测试 ====
        _step("ft6_prep", "加工准备（工装/集尘罩/PCB）", [
            _c("请把加工测试工装固定到台面、扣上集尘罩、用 5mm 宽双面胶把 PCB 板固定到工装上，"
               "点继续"),
            *_j("judge_prep", "1 换上测试工装、扣上集尘罩、固定好 PCB 板？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft7_pcb_start", "PCB 加工启动（原点=锚点1+X40 Y55，扫描边框+自动探平）", [
            _x("change_tool", save_as=None, tool=0),
            _c("已下发换有线探针：请按机器提示装好探针；随后流程按方案设置工作原点"
               "（相对锚点 1，X=40，Y=55）、扫描边框与自动探平（探测高度 2mm、5×5），点继续"),
            _x("set_work_origin", save_as=None, x=40, y=55),
            _raw("buffer M495 X0Y0 C10D10"),
            _raw("buffer M495 X0Y0 O0F0 A100 B80 I5 J5 H2"),
            _x("play", path=NC_PCB_AIR),
            _x("status", save_as="pcb_run"),
            _a("pcb_run.state", "equals", "Run", "PCB 加工文件应进入加工状态"),
        ], timeout_ms=60000, on_fail="stop"),
        *_pcb_monitor(),
        _step("ft7_pcb_block", "PCB 精度方块（20/12/1 ±0.1）", [
            _c("请用吸尘器清理台面和集尘罩，再用卡尺/深度尺测量加工方块（标称长 20、宽 12、"
               "槽深 1），点继续录入"),
            *_m("meas_block_len", "3a 方块长度实测（mm，标称 20，误差 ≤0.1）", 15, 25, 19.9, 20.1, unit="mm"),
            *_m("meas_block_width", "3b 方块宽度实测（mm，标称 12，误差 ≤0.1）", 8, 16, 11.9, 12.1, unit="mm"),
            *_m("meas_block_depth", "3c 槽深实测（mm，标称 1，误差 ≤0.1）", 0.5, 2, 0.9, 1.1, unit="mm"),
            *_j("judge_pcb_mark", "4 是否已在加工好的 PCB 背面写上机器编号？（1=是，0=否）"),
        ], timeout_ms=120000, on_fail="stop"),
        _step("ft8_laser_start", "激光加工启动（贴美纹纸、原点不动）", [
            _c("请在上步加工完的 PCB 中间位置贴 1.5cm 宽美纹纸；工作原点不动（取消扫描边框、"
               "取消 Z 对刀、取消自动探平），点继续"),
            _x("change_tool", save_as=None, tool=8888),
            _c("已下发换测试激光头：请按机器提示装好激光头，点继续执行加工"),
            _x("play", path=NC_LASER_AIR),
            _x("status", save_as="lsr_run"),
            _a("lsr_run.state", "equals", "Run", "激光加工文件应进入加工状态"),
        ], timeout_ms=60000, on_fail="continue"),
        *_laser_monitor(),
        _step("ft8_laser_judge", "激光清晰度判定（双方向 ≤0.4mm）", [
            *_m("meas_laser_y", "1 Y 方向清晰度实测（mm，应 ≤0.4）", 0, 2, 0, 0.4, unit="mm"),
            *_m("meas_laser_x", "2 X 方向清晰度实测（mm，应 ≤0.4）", 0, 2, 0, 0.4, unit="mm"),
            _c("请拆下测试工装，点继续"),
        ], on_fail="continue"),
        _step("ft9_rotary_prep", "旋转轴加工准备（4th-test-air.nc）", [
            _c("请按提示装上有线探针，原点设为相对 4 轴（X=50，Y=0），选中扫描边框与 Z 轴对刀，"
               "点继续"),
            _x("change_tool", save_as=None, tool=0),
            _c("请完成 Z 轴对刀，按提示换上 6 号铣刀（钨钢棒），点继续"),
            _x("change_tool", save_as=None, tool=6),
            _x("play", path=NC_4TH_AIR),
            _x("status", save_as="rot_run"),
            _a("rot_run.state", "equals", "Run", "旋转轴加工文件应进入加工状态"),
        ], timeout_ms=120000, on_fail="continue"),
        _step("ft9_rotary_mon", "旋转轴空走监控（5 分钟）",
              _monitor_actions("rm", 1, DRYRUN_SAMPLES, 55000, last=True),
              timeout_ms=300000, on_fail="continue"),
        _step("ft9_rotary_judge", "旋转轴加工判定", [
            *_j("judge_rot_mach", "1 空走 5 分钟：旋转轴运行是否正常？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft10_cleanup", "测试清理", [
            _c("请清理台面、集尘罩与机器内灰尘，点继续"),
            *_j("judge_tool6", "1 是否确认机器上是 6 号钨钢棒？（1=是，0=否）"),
            *_j("judge_dust", "2 加工灰尘是否已清理？（1=是，0=否）"),
            *_j("judge_cover_back", "3 集尘罩是否已装回？（1=是，0=否）"),
        ], on_fail="continue"),
        # ==== 3、测试准备 ====
        _step("ft11_sn_set", "设置机器编码（SN 只能设一次）", [
            _p("${sn}", "扫码 SN（与铭牌核对）"),
            _c("请核对铭牌后在 MDI 执行 sn-set <机器完整编码>；SN 只能设置一次，务必仔细输入"
               "（改码需擦除并重烧主板固件），点继续"),
            *_j("judge_sn_set", "1 sn-set 是否已成功设置机器编码？（1=是，0=否）"),
            *_j("judge_sn_verify", "2 sn-get 检查编码是否与铭牌一致？（1=是，0=否）"),
            *_j("judge_sn_once", "3 再次 sn-set 是否被拒绝（只允许设置一次）？（1=是，0=否）"),
        ], on_fail="stop"),
        _step("ft12_config_backup", "保存配置文件并移到锚点 1", [
            _x("download_file", save_as="dl_cfg",
               path="/sd/config.txt", local_path=r"D:\PythonPro\PythonPro-test\data\download\config_a1s.txt"),
            _p("${dl_cfg}", "config.txt 下载结果（按 config_a1s_<编号>.txt 归档改名）"),
            *_j("judge_cfg_saved", "1 配置文件是否已按 config_a1s_<编号>.txt 归档保存？（1=是，0=否）"),
            _x("goto", save_as=None, target="anchor1"),
            _sleep(3000),
            _x("status", save_as="st_anc2"),
            _a("st_anc2.state", "equals", "Idle", "移动到锚点后应回空闲"),
            *_j("judge_anchor_move", "2 主轴是否已移动到锚点 1？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft13_probe_cutoff", "无线探针截止电压补录（疲劳充电后）", [
            _c("无线探针已在刀架充电约 2 小时：请确认探针充满电，点继续读取"),
            _x("wp_change_power_on"),
            _x("status", save_as="st_cut"),
            _p("${st_cut.probe_voltage}", "探针电压读数（V）"),
            *_rec("meas_wp_v_now", "6c 探针当前电压记录（V）", 3, 4.5, unit="V"),
            *_rec("meas_cutoff_v", "6d 截止充电电压设置值记录（V）", 3, 4.5, unit="V"),
            *_j("judge_cutoff", "6 截止充电电压设置与激光输出是否正常？（1=是，0=否）"),
            _x("wp_change_power_off"),
        ], on_fail="continue"),
        # ==== 4、粘贴标签与前后贴片 ====
        _step("ft14_labels", "粘贴标签", [
            _c("请粘贴电源切换标签、机器铭牌标签与机器编码，点继续"),
            *_j("judge_label_power", "1 电源切换标签是否已贴？（1=是，0=否）"),
            *_j("judge_label_plate", "2 机器铭牌是否已贴？（1=是，0=否）"),
            *_j("judge_label_code", "3 机器编码是否已贴？（1=是，0=否）"),
        ], on_fail="continue"),
        _step("ft15_stickers", "粘贴前后贴片", [
            _c("请粘贴机器前后贴片，点继续"),
            *_j("judge_sticker_front", "1 前贴片是否已贴？（1=是，0=否）"),
            *_j("judge_sticker_back", "2 后贴片是否已贴？（1=是，0=否）"),
        ], on_fail="continue"),
    ],
}

def inject(db_path: str, replace: bool = False) -> list[int]:
    """编译并写入两条流程，返回 scripts.id 列表；已存在且未指定 replace 时跳过不改动。"""
    ids = []
    db = Database(db_path)
    db.initialize()  # 幂等迁移：补列、合并默认配置；scripts 非空不会重复写内置演示流程
    for flow in (FUNCTIONAL_FLOW, FATIGUE_FLOW):
        compiled = compile_script(flow)
        existed = db.one("SELECT id, version FROM scripts WHERE name = ?", (flow["name"],))
        if existed:
            if not replace:
                print(f"SKIP: 「{flow['name']}」已存在（scripts.id={existed['id']}），--replace 可覆盖更新")
                ids.append(existed["id"])
                continue
            with db.transaction() as connection:
                connection.execute(
                    "UPDATE scripts SET definition_json = ?, version = version + 1, updated_at = ? WHERE id = ?",
                    (json_dumps(compiled), utc_now(), existed["id"]),
                )
            print(f"OK: 已更新「{flow['name']}」scripts.id={existed['id']} → v{existed['version'] + 1}，"
                  f"共 {len(compiled['steps'])} 个测试项")
            ids.append(existed["id"])
            continue
        with db.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO scripts(name, product_model, station_code, definition_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (compiled["name"], compiled["product_model"], compiled.get("station_code", ""),
                 json_dumps(compiled), utc_now(), utc_now()),
            )
        print(f"OK: 已写入「{flow['name']}」scripts.id={cursor.lastrowid}，共 {len(compiled['steps'])} 个测试项"
              f"（库：{db_path}）")
        ids.append(cursor.lastrowid)
    return ids


def main() -> None:
    """数据库路径取第 1 个非选项参数；不传默认仓库根 data（从 src 启动的实例用 src\\data，注意区分）。"""
    args = [item for item in sys.argv[1:] if not item.startswith("--")]
    db_path = args[0] if args else r"D:\PythonPro\PythonPro-test\data\testsystem.db"
    inject(db_path, replace="--replace" in sys.argv)


if __name__ == "__main__":
    main()
