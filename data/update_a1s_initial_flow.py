# -*- coding: utf-8 -*-
"""生成/更新「Makera A1S 功能初测（副本）」（默认不改原「Makera A1S 功能初测」scripts.id=13）。

依据 Makera Studio 真机日志、A1S LPC1768 v0.0.13.0.0.9 与 CC2530 接收机 receiver.hex 反汇编：
1. 探针配对（核心，按 Makera Studio 弹窗状态机与真机日志）：
   - Studio 初始提示为「Press the Wireless Probe until the green LED blinks quickly.」，点 Start Pairing 后才发 M471、
     启动 30s 倒计时，成功行 WP PAIR SUCCESS! 实测在 M471 后约 12~15s 到、配对前后地址不变；
     流程对应为「先长按探针至绿灯快闪 → 点继续下发 M471（无需一直按住针尖）→ 等结果行」；
   - 协议层 _probe_pair 先清滞留帧并记录本次窗口配对结果事件，拦截上一轮被取消窗口迟到的 SUCCESS 旧行；
   - 地址规则与防重复：取 SN 中 R 后 7 位（前 2 位批次 + 后 5 位产品序列号），批次取非零位（01/10 都取 1）、
     序列号去掉一个 0 得 4 位，按顺序拼成 5 位地址（0100017/1000017 → 1+0017 = 10017）。probe_alloc 排除字节
     0x23('#')、0x0A、0x0D 与 0/0xFFFF（如 10019=0x2723 会让接收端 S 帧被截断）；同 SN 复用台账已登记地址，
     不同 SN 撞号自动换其它未占用安全候选（补充组合/哈希/全段扫描兜底），绝不共用地址、无需人工输入。
   - probe_address(verify_receiver=True) 除 get wp 外，还等接收端 S 落盘后真实回报的 WP power 地址一致才放行
     （v0.0.13 二进制 get wp 只回主板 RAM 的 Probe Addr:[%u]，不发 Q 也不读接收端）；
   - 配对 SUCCESS 后先等 3s，再做「按住→自动判 1→提示松开→自动判 0」两段触发验证（证明是本探针学到地址），
     失败 retry_ask 重跑整项即重新配对；已配对探针复配（mk2_wp_repair）保留同一时序；
2. 电压与充电（SerialConsole2 3.6V/4.1V 滞环）：
   - 固件仅在开机第一次主循环发一次 Q，W: 只是最后一次 V 上报缓存；每条 V<=4.2 上报都会跑滞环：
     V<=3.6 且开关关 → 自动开并推 `start charging`；V>=4.1 且开关开 → 自动关并推 `end charging`；
   - 充电项用 probe_charge_test：立即连读 diagnose C:，并用 M841 后的 end charging / M842 后的 start charging
     作为开关确实动作过的固件回执（满电 ≥4.1V 自动停充、低电 ≤3.6V 自动补开都不再误判），结束恢复 M841；
   - 电压范围 2.5~4.2V（固件 >4.2V 的 V 行直接丢弃），靠探针唤醒/充电时的自发 V 上报刷新 W:（get wp 不泵帧）；
3. 操作员只做提示动作、脚本自动判定：
   - 删除 judge_* 填 1/0 输入与手抄读数输入（仅保留 wp_code 的 optional_if_set 空值兜底，正常 SN 永不弹）；
     另按工艺要求在无线探针配对末尾保留一个 wp_sn 文本输入弹窗（员工录入探针底部激光刻字编号，支持字母数字），
     以中文标签「无线探针编号」写入报告 prints 并作为本项实测值 actual 保存，同时同步 wp_id 变量；
   - 信号类先验基线电平再提示触发→自动判触发→提示复位→自动判恢复；
   - 异响项改为主轴真实旋转中提示检查声音、点继续自动停转核验；有线探针激光目视用 M831/M832 供电开关，
     无线探针激光用 M494.0（启动 120s 每秒补发 'L'）/ M494.2（停止补发），不用单次补发的 M472；
     两者都是「先关闭（M832 / M494.2），后判定（yes_no 人工选是/否并断言）」，关闭前不夹 assert，失败也不会带着激光判失败；
     并配置测试项 cleanup_actions 收尾清理（执行器在通过/失败/重测/终止/调试中止/超时退出时强制运行），终止与重测也会自动关灯/停补发；
     提示明确：M832 回读 T 只是供电开关状态；M494.2 只停止主板补发，无线协议无远程关灯命令，探针靠自身超时自灭；
   - VCalStart 标定后用 vcal_wait 自动等 VCAL succeeded（缓存与实时行都看，失败/取消立即报错），不再手填 1/0；
   - 固件版本断言改为升级后的 fw_ver_new（原脚本误断言升级前变量 fw_ver）；
   - 机器命名自动 config_set 并按回读断言；蓝牙/WiFi 步骤自取最新机器名，支持单项独立调试；
4. 换刀/装刀规范：每次换刀都有「松刀前扶稳旧刀提示 → M490.2 并等 Idle → 标记空刀 → 装入新件名称与拿法提示 →
   M490.1 并等 Idle → 设定刀号并轮询回读一致」。激光模块装好后显式标 T8888，laser_enter 用 M321.2 进激光模式
   （子码 2 跳过裸 M321 附带的 M6T8888/M6T-1 与 G92.5Z0 偏移改动）；M321.2/M322 均不松刀，故模式项后刀号保持 T8888，
   目视项后 M490.2 物理松刀并核验 laser.mode=0/test=0、刀号 T-1。主轴转速测试沿用松夹刀的钨钢棒 T1 不换刀；
   LED 疲劳前重新装夹测试刀 T1（核验刀号 1、laser.mode 0），默认直读 SD 预置 NC（不中途 local_path 上传），收尾再松刀取下 T1。
5. 按 Studio 与固件进一步收敛：外部输出 Auto 模式由脚本 M331.0/M332.0 自测并退出（避免 Auto 残留联动后续主轴）、
   机舱风扇用 machine_fan_on/off + diagnose machinefan 功率回读、开机预检先提示确认上盖/急停再自动断言、
   激光模式项纯自动无多余弹窗、出厂恢复不再用 config_default 覆盖 SD 卡出厂默认文件。

用法：
    python data/update_a1s_initial_flow.py                 # 在 src/data/testsystem.db 生成/更新「Makera A1S 功能初测（副本）」
    python data/update_a1s_initial_flow.py --dry-run       # 只编译校验并打印摘要，不写库
    python data/update_a1s_initial_flow.py --in-place --id 13   # 原地更新指定 scripts.id
    python data/update_a1s_initial_flow.py --db <db路径> --source-id 13 --target-name <流程名>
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

from testsystem.compiler import compile_script  # noqa: E402
from testsystem.database import Database  # noqa: E402
from testsystem.utils import json_dumps, new_id, utc_now  # noqa: E402

SCRIPT_ID = 13
TARGET_FLOW_NAME = "Makera A1S 功能初测（副本）"
LED_NC_NAME = "led-fatigue-test-a1s.nc"
LED_NC_REMOTE = f"/sd/gcodes/{LED_NC_NAME}"
REPAIR_STEP_ID = "mk2_wp_repair"
FW_TARGET_VERSION = "0.0.14.0.0.10"
_UNSET = object()


def _t(path: str) -> str:
    return "${" + path + "}"


def _exec(op: str, params: dict | None = None, save_as: str | None = None) -> dict:
    a: dict[str, Any] = {"type": "execute", "operation": op, "params": dict(params or {})}
    if save_as:
        a["save_as"] = save_as
    return a


def _raw(command: str, timeout_ms: int = 10000, save_as: str | None = None, include_info: bool = False) -> dict:
    params: dict[str, Any] = {"command": command, "timeout_ms": timeout_ms}
    if include_info:
        params["include_info"] = True
    return _exec("raw", params, save_as)


def _wf(path: str, operator: str, expected: Any = _UNSET, *, source: str = "status",
        timeout_ms: int = 10000, poll_ms: int = 40, save_as: str) -> dict:
    params: dict[str, Any] = {
        "source": source, "path": path, "operator": operator, "timeout_ms": timeout_ms, "poll_ms": poll_ms,
    }
    if expected is not _UNSET:
        params["expected"] = expected
    return _exec("wait_for", params, save_as)


def _a(actual: str, operator: str, expected: Any = _UNSET, message: str = "") -> dict:
    a: dict[str, Any] = {"type": "assert", "actual": actual, "operator": operator}
    if expected is not _UNSET:
        a["expected"] = expected
    if message:
        a["message"] = message
    return a


def _c(message: str) -> dict:
    return {"type": "confirm", "message": message}


def _cd(message: str, detail: str) -> dict:
    return {"type": "confirm", "message": message, "detail": detail}


def _yes_no(variable: str, message: str, detail: str) -> dict:
    return {"type": "input", "variable": variable, "input_mode": "yes_no", "message": message, "detail": detail}


def _in(variable: str, message: str, lo: float = 0, hi: float = 1, **extra) -> dict:
    return {"type": "input", "variable": variable, "message": message, "min": lo, "max": hi, **extra}


def _probe_number_record_actions() -> list[dict]:
    return [
        {
            "type": "input", "variable": "wp_sn", "input_mode": "text", "label": "无线探针编号",
            "message": "【记录无线探针编号】配对与触发验证已通过。请查看无线探针底部外圈的激光刻字编号（如 WP10112601P03157），完整输入字母和数字后点【提交并记录】，编号将自动写入本次测试报告",
        },
        {"type": "set", "variable": "wp_id", "value": "${wp_sn}"},
    ]


def _sleep(ms: int) -> dict:
    return {"type": "sleep", "duration_ms": ms}


def _p(value: str, label: str) -> dict:
    return {"type": "print", "value": value, "label": label}


def _calc(variable: str, expression: str) -> dict:
    return {"type": "calc", "variable": variable, "expression": expression}


def _ready(sid: str, timeout_ms: int = 15000, do_unlock: bool = True) -> list[dict]:
    tag = f"{sid}_ready"
    actions: list[dict] = []
    if do_unlock:
        actions.append(_exec("unlock"))
    actions += [
        _wf("state", "equals", "Idle", timeout_ms=timeout_ms, save_as=tag),
        _a(f"{tag}.state", "equals", "Idle", "进入本项前设备应处于 Idle：超时说明仍有 Alarm/急停/上盖/限位触发"),
    ]
    return actions


def _end(sid: str, timeout_ms: int = 10000) -> list[dict]:
    tag = f"{sid}_end"
    return [
        _wf("state", "equals", "Idle", timeout_ms=timeout_ms, save_as=tag),
        _a(f"{tag}.state", "equals", "Idle", "本项结束后设备应保持 Idle（出现 Alarm 说明有未处理报警）"),
    ]


def _idle_pair(tag: str, timeout_ms: int = 30000, message: str = "指令执行完成后应回到 Idle") -> list[dict]:
    return [
        _wf("state", "equals", "Idle", timeout_ms=timeout_ms, save_as=tag),
        _a(f"{tag}.state", "equals", "Idle", message),
    ]


def _spindle_stopped(tag: str) -> list[dict]:
    return [
        _wf("spindle.current", "lte", 50, timeout_ms=15000, save_as=tag),
        _a(f"{tag}.spindle.current", "lte", 50, "操作前主轴实际转速应降到 50 rpm 以下"),
        _a(f"{tag}.state", "equals", "Idle", "操作前设备应处于 Idle"),
    ]


def _m490(command: str, save_as: str, label: str) -> list[dict]:
    return [
        _raw(command, timeout_ms=120000, save_as=save_as, include_info=True),
        _p(_t(save_as), f"{command} 回显"),
        _a(_t(save_as), "contains", "ok", f"{command} 松/夹刀未应答 ok，请检查气压与打刀机构"),
        *_idle_pair(f"{save_as}_idle", 30000, f"{command} 执行完成后应回到 Idle"),
    ]


def _set_tool_checked(tool_no: int, tag: str) -> list[dict]:
    return [
        _exec("set_tool_number", {"tool": tool_no}),
        _wf("tool.number", "equals", tool_no, timeout_ms=8000, save_as=tag),
        _a(f"{tag}.tool.number", "equals", tool_no, f"当前刀号回读应为 T{tool_no}"),
    ]


# ---------- 1. 装刀 / 松夹刀（每次换刀必有前后提示） ----------

def _tool_load_actions(sid: str, tool_no: int, item_name: str, before_loose_msg: str, load_msg: str) -> list[dict]:
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _c(f"【换刀准备·目标 {item_name}】{before_loose_msg}。准备好后点【继续】，脚本自动松刀 M490.2"),
        *_m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, f"{sid}_empty"),
        _c(f"【装刀提示·装入 {item_name}】{load_msg}。确认插到底并用手托稳后点【继续】，脚本自动夹紧 M490.1 并核验刀号"),
        *_m490("M490.1", f"{sid}_clamp", "M490.1 夹刀"),
        *_set_tool_checked(tool_no, f"{sid}_tool"),
        *_end(sid),
    ]


def _tool_loose_actions() -> list[dict]:
    return [
        *_ready("mk2_tool_loose"),
        *_spindle_stopped("tool_loose_sp0"),
        _c("【松刀准备】请双手扶稳主轴上的有线探针 T0（防止松开后掉落），点【继续】自动松刀 M490.2"),
        *_m490("M490.2", "clamp_out", "M490.2 松刀"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, "tool_loose_t_minus1"),
        _c("松刀已完成、夹头已标记空刀 T-1：请取下主轴上的有线探针收好（确认主轴内已无刀具），再点【继续】"),
        *_end("mk2_tool_loose"),
    ]


def _tool_clamp_actions() -> list[dict]:
    return [
        *_ready("mk2_tool_clamp"),
        *_spindle_stopped("tool_clamp_sp0"),
        _c("【夹刀准备】主轴现已空刀：请将带套环钨钢棒插入夹头并托住底部，点【继续】自动夹紧 M490.1"),
        *_m490("M490.1", "clamp_in", "M490.1 夹刀"),
        _sleep(800),
        *_set_tool_checked(1, "clamp_tool_chk"),
        _c("夹刀完成且刀号已设为 T1：请轻拉钨钢棒确认拉不出、夹头无异响后点【继续】（脚本已自动核验回显与刀号）"),
        *_end("mk2_tool_clamp"),
    ]


# ---------- 2. 信号触发：先基线、再提示操作、自动判触发与恢复 ----------

def _signal_pair(sid: str, path: str, active_val: Any, idle_val: Any,
                 trigger_msg: str, release_msg: str, t1: str, t0: str,
                 field_label: str) -> list[dict]:
    return [
        *_ready(sid),
        _wf(path, "equals", idle_val, source="diagnose", timeout_ms=10000, poll_ms=100, save_as=f"{sid}_base"),
        _a(_t(f"{sid}_base.{path}"), "equals", idle_val,
           f"测试前{field_label}基线应为 {idle_val}：请先恢复初始状态再开始"),
        _c(trigger_msg),
        _wf(path, "equals", active_val, source="diagnose", timeout_ms=30000, poll_ms=50, save_as=t1),
        _a(_t(f"{t1}.{path}"), "equals", active_val, f"{field_label}动作后信号未变为 {active_val}，请确认已按提示动作并保持"),
        _c(release_msg),
        _wf(path, "equals", idle_val, source="diagnose", timeout_ms=20000, poll_ms=50, save_as=t0),
        _a(_t(f"{t0}.{path}"), "equals", idle_val, f"{field_label}复位后信号应回到 {idle_val}"),
        _p(f"{_t(f'{t1}.{path}')}→{_t(f'{t0}.{path}')}", field_label),
        *_end(sid),
    ]


# ---------- 3. 无线探针：地址、配对、复配、信号、充电、电压、激光 ----------

def _probe_press_verify(t1: str, t0: str, label: str) -> list[dict]:
    return [
        _c(f"【{label}】请用手指按压无线探针活动针尖并保持不动（手持探针即可，无需装上主轴），再点【继续】自动检测触发信号"),
        _wf("probe.probe", "equals", 1, source="diagnose", timeout_ms=30000, poll_ms=50, save_as=t1),
        _a(_t(f"{t1}.probe.probe"), "equals", 1,
           f"{label}配对返回 SUCCESS 后按压探针仍无触发信号（P2.6 保持 0）：可能是探针未学到地址或附近其它探针被抢配；"
           "点「重新测试此测试项」会重新开启 M471 配对后再次验证"),
        _c(f"【{label}】已检测到触发信号（probe=1）：请松开探针针尖，再点【继续】自动确认复位"),
        _wf("probe.probe", "equals", 0, source="diagnose", timeout_ms=15000, poll_ms=50, save_as=t0),
        _a(_t(f"{t0}.probe.probe"), "equals", 0, f"{label}探针松开后触发信号应回到 0"),
    ]


def _pair_hold_confirm(repair: bool) -> str:
    head = "【已配对探针复配】" if repair else "【无线探针配对】"
    tip = "可继续使用刚配对过的这支探针（复配会覆盖双方旧配对信息）。" if repair else ""
    body = (
        "请按 Makera Studio 的 Start Pairing 时序操作：先把无线探针拿到本机附近（远离其它正在配对或充电的机器），"
        "长按探针直到**绿灯快闪**（进入配对模式）后，点【继续】下发 M471 开启约 30 秒配对窗口。"
        "点完后不需要一直按住针尖，把探针放在手边等 10~20 秒让脚本自动等配对结果即可，结果出来后会再提示按压针尖验证。"
        "附近其它机器请勿同时配对（接收端用 0xFFFF 广播监听，可能把旁边处于配对态的探针抢配过来）。" + tip
    )
    return head + body


def _wp_address_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_address"),
        {"type": "probe_alloc", "source": "${sn}", "variable": "wp_code", "save_as": "wp_alloc"},
        _in("wp_code", "探针地址自动分配异常（仅 SN 为空时补录）：请输入 1~65534 的安全整数地址", 1, 65534,
            optional_if_set=True),
        _p("${wp_alloc.summary}", "探针地址自动分配详情"),
        _exec("probe_address", {"address": "${wp_code}", "timeout_ms": 10000, "verify_receiver": True}, "wp_set"),
        _p(_t("wp_set.summary"), "探针地址写入与收发核对"),
        _a("${wp_set.address}", "between", [1, 65534], "主板探针地址应在 1~65534"),
        _a("${wp_set.address}", "equals", "${wp_set.effective}", "主板地址应与写入有效地址一致"),
        _sleep(800),
        *_end("mk2_wp_address"),
    ]


def _pair_base_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_pair"),
        _c(_pair_hold_confirm(False)),
        _exec("probe_pair", {}, "pair_result"),
        _a(_t("pair_result"), "contains", "SUCCESS",
           "M471 窗口内未返回 SUCCESS：确认点继续后一直保持按住探针直到慢闪、探针电量充足（可先充电 3~5 分钟）、"
           "附近没有其它机器或探针在同时配对，然后点重新测试"),
        _sleep(3000),
        *_idle_pair("wp_pair_after_idle", 15000, "配对完成并退出配对监听后机器应保持 Idle"),
        _exec("probe_address", {"timeout_ms": 8000}, "wp_pair_addr"),
        _p(f"配对后地址回读：{_t('wp_pair_addr.address')}（{_t('wp_pair_addr.response')}）", "配对后地址回读"),
        _a(_t("wp_pair_addr.address"), "between", [1, 65534], "配对后主板地址回读应在 1~65534"),
        *_probe_press_verify("dg_pair_t", "dg_pair_r", "首次配对联动"),
        *_end("mk2_wp_pair"),
        *_probe_number_record_actions(),
    ]


def _repair_step(base: dict | None = None) -> dict:
    actions = [
        *_ready(REPAIR_STEP_ID),
        _exec("probe_address", {"timeout_ms": 8000}, "repair_addr_before"),
        _p(f"复配前地址：{_t('repair_addr_before.address')}（{_t('repair_addr_before.response')}）", "复配前地址回读"),
        _c(_pair_hold_confirm(True) + " 可继续使用刚配对过的这支探针（复配会覆盖双方旧配对信息）。"),
        _exec("probe_pair", {}, "repair_pair_result"),
        _a(_t("repair_pair_result"), "contains", "SUCCESS",
           "已配对探针复配未返回 SUCCESS：确认按住探针不松手直到绿灯慢闪，且窗口内没有其它探针抢配后重测"),
        _sleep(3000),
        *_idle_pair("repair_after_idle", 15000, "复配完成并退出配对监听后机器应保持 Idle"),
        _exec("probe_address", {"timeout_ms": 8000}, "repair_addr_after"),
        _p(f"复配后地址：{_t('repair_addr_after.address')}（{_t('repair_addr_after.response')}）", "复配后地址回读"),
        _a(_t("repair_addr_after.address"), "between", [1, 65534], "复配后主板地址回读应在 1~65534"),
        *_probe_press_verify("dg_repair_t", "dg_repair_r", "已配对探针复配联动"),
        *_end(REPAIR_STEP_ID),
    ]
    node = copy.deepcopy(base) if base else {}
    node.update({
        "type": "test",
        "id": REPAIR_STEP_ID,
        "name": "已配对探针重新配对（M471 复配）",
        "protocol": "carvera",
        "timeout_ms": 240000,
        "retries": 0,
        "on_fail": "stop",
        "actions": actions,
        "retry_ask": True,
    })
    return node


def _wp_charge_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_charge"),
        _c("【探针充电测试】请把无线探针放到充电座线圈中心位置，拿起再放下一次唤醒探针，测试全程保持探针在座上不要拿起，然后点【继续】"),
        _exec("probe_charge_test", {"timeout_ms": 8000, "sample_ms": 300, "attempts": 4}, "chg_test"),
        _p(_t("chg_test.summary"), "充电开关与 3.6/4.1V 滞环判定详情"),
        _a(_t("chg_test.on_verified"), "truthy",
           message="M841 开充电未被证实：既未回读到 C=1，也未收到固件开充电后才可能打印的 end charging（满电保护回执）"),
        _a(_t("chg_test.off_verified"), "truthy",
           message="M842 关充电未被证实：既未回读到 C=0，也未收到固件关充电后才可能打印的 start charging（低电压保护回执）"),
        _p("M841/M842 充电开关与滞环测试通过；末尾已恢复 M841 默认开启充电（≥4.1V 自动停充、≤3.6V 自动补开属固件正常逻辑）", "充电测试结论"),
        *_end("mk2_wp_charge"),
    ]


def _wp_voltage_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_voltage"),
        _c("【探针电压读取】请把无线探针放在充电座上（或离座 20cm 内手持），轻按探针针尖一次唤醒，再点【继续】等待探针上报实时电压"),
        _exec("wp_change_power_on"),
        _wf("probe_voltage", "between", [2.5, 4.2], timeout_ms=30000, poll_ms=300, save_as="st_wpchg"),
        _p(f"无线探针电压（最近一次 V 上报缓存）：{_t('st_wpchg.probe_voltage')} V", "探针电压（V）"),
        _a("st_wpchg.state", "equals", "Idle", "读电压时机器应保持 Idle"),
        _a(_t("st_wpchg.probe_voltage"), "between", [2.5, 4.2],
           "探针电压应在 2.5~4.2V（W: 只在收到探针 V 上报时刷新，0.00 说明探针未唤醒/未配对或电池故障；固件丢弃 >4.2V 上报）"),
        _exec("wp_change_power_on"),
        *_end("mk2_wp_voltage"),
    ]


def _wp_laser_segment(judge_var: str = "judge_wp_laser") -> list[dict]:
    return [
        _cd(
            "请取出无线探针拿在手上并保持唤醒，激光口朝安全方向后点【继续】点亮",
            "请把无线探针从充电座取出拿在手上（或放在接收器附近平稳位置），确保探针已唤醒、不要用充电座遮挡激光口，"
            "激光口勿对人和眼睛。点【继续】后下发 M494.0，主板每秒补发一次点亮指令维持激光（最长约 120 秒）。",
        ),
        _raw("M494.0", timeout_ms=8000, save_as="wp_laser_on_raw"),
        _cd(
            "请观察无线探针激光是否点亮，看完后点【继续】停止补发（不会立即熄灭）",
            "M494.0 已下发，主板正以 1Hz 补发点亮指令。正常点【继续】会立即发 M494.2 停止补发，再在下一步判定点亮结果；"
            "若激光不亮也可以直接点【重测】或【终止】——本项已配置收尾清理，重测、终止或失败退出时都会自动补发 M494.2 停止主板补发。"
            "注意：无线探针协议没有远程关灯命令，M494.2 只停止主板补发，探针残余激光靠自身超时慢慢熄灭"
            "（实测停发后数十秒内仍可能亮着，之后自灭），与本次点亮判定无关。",
        ),
        _raw("M494.2", timeout_ms=8000, save_as="wp_laser_off_raw"),
        _a(_t("wp_laser_on_raw"), "contains", "ok", "开启无线探针激光 M494.0 未应答 ok"),
        _a(_t("wp_laser_off_raw"), "contains", "ok", "停止无线探针激光补发 M494.2 未应答 ok"),
        _yes_no(
            judge_var,
            "刚才无线探针激光是否正常点亮过？",
            "这里判定的是刚才点亮阶段的结果，主板补发已由 M494.2 停止。探针残余激光何时自灭与本次判定无关，无需等它熄灭；"
            "正常点亮过选【是】，未点亮或异常选【否】。选【否】本项判失败，重测本项会重新下发 M494.0 开启补发。",
        ),
        _a(judge_var, "equals", 1, "无线探针激光目视不合格（人工目视结果选为「否」）"),
    ]


def _wp_laser_actions(sid: str = "mk2_wp_laser", judge_var: str = "judge_wp_laser") -> list[dict]:
    return [*_ready(sid), *_wp_laser_segment(judge_var), *_end(sid)]


# ---------- 4. 激光模式 / 激光目视 ----------

def _laser_actions(sid: str, *, visual: bool) -> list[dict]:
    scale_base, st = f"{sid}_scale_base", f"{sid}_st"
    pw_base, m325_s, pw5 = f"{sid}_pw_base", f"{sid}_m325_s", f"{sid}_pw5"
    t_off, scale_re, off = f"{sid}_t_off", f"{sid}_scale_restore", f"{sid}_off"
    actions = [
        *_ready(sid),
        *_set_tool_checked(8888, f"{sid}_laser_tool_pre"),
        _exec("laser_enter"),
        _exec("laser_test_enter"),
        _raw("M325 S100", timeout_ms=5000),
        _wf("laser.override", "equals", 100, timeout_ms=5000, save_as=scale_base),
        _wf("laser.test", "equals", 1, timeout_ms=5000, save_as=st),
        _a(f"{st}.state", "equals", "Idle", "激光弱光模式下应保持 Idle"),
        _a(_t(f"{st}.tool.number"), "equals", 8888, "M321.2 进激光模式不应松刀或改刀号，当前刀号应保持 T8888"),
        _a(_t(f"{st}.laser.test"), "equals", 1, "激光测试模式回显 test 应为 1"),
        _a(_t(f"{st}.laser.mode"), "equals", 1, "激光模式回显 mode 应为 1"),
        _wf("laser.power", "gt", 0, timeout_ms=5000, poll_ms=200, save_as=pw_base),
        _a(_t(f"{pw_base}.laser.power"), "between", [0.05, 100], "未读到有效激光弱光基准功率"),
        _calc(m325_s, f"round(500 / max({_t(f'{pw_base}.laser.power')}, 0.1))"),
        _raw(f"M325 S{_t(m325_s)}", timeout_ms=5000, save_as=f"{sid}_m325_cmd"),
        _wf("laser.power", "between", [4.5, 5.5], timeout_ms=8000, poll_ms=200, save_as=pw5),
        _a(_t(f"{pw5}.laser.power"), "between", [4.5, 5.5], "激光功率输出应为 5%（允许 4.5~5.5%）"),
        _a(_t(f"{pw5}.laser.test"), "equals", 1, "调功率过程中应保持激光测试模式 test=1"),
        _p(f"mode={_t(f'{pw5}.laser.mode')} test={_t(f'{pw5}.laser.test')} "
           f"power={_t(f'{pw5}.laser.power')}% scale={_t(f'{pw5}.laser.override')}%", "激光测试功率状态（目标 5%）"),
    ]
    if visual:
        actions.append(_c(f"激光正以 5% 功率输出（实测功率 {_t(f'{pw5}.laser.power')}%）：请确认光点清晰可见、位置正常后点【继续】（若激光异常可直接终止测试）"))
    actions += [
        _exec("laser_test_exit"),
        _wf("laser.test", "equals", 0, timeout_ms=5000, save_as=t_off),
        _a(_t(f"{t_off}.laser.test"), "equals", 0, "退出激光测试模式后 test 应为 0"),
        _raw("M325 S100", timeout_ms=5000),
        _wf("laser.override", "equals", 100, timeout_ms=5000, save_as=scale_re),
        _exec("laser_exit"),
        _wf("laser.mode", "equals", 0, timeout_ms=5000, save_as=off),
        _a(f"{off}.state", "equals", "Idle", "退出激光模式后应回 Idle"),
        _a(_t(f"{off}.laser.mode"), "equals", 0, "退出激光模式后 mode 应为 0"),
    ]
    if not visual:
        # M321.2/M322 都不松刀：激光模块仍物理夹在主轴上，刀号保持 T8888，留给下一项目视测试用
        actions += [
            _a(f"{off}.tool.number", "equals", 8888,
               "退出激光模式后激光模块仍在主轴上，刀号应保持 T8888（不得被 M321 松成 T-1）"),
            *_end(sid),
        ]
        return actions

    loose = f"{sid}_loose"
    actions += [
        *_c_spindle_stopped(sid),
        _c("激光测试已完成、激光模式与测试模式均已退出。夹头即将松开：请用手托住主轴上的激光模块并留意连线，点【继续】自动松刀"),
        *_m490("M490.2", loose, "松刀 M490.2"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, f"{sid}_empty_after"),
        _c("请取下主轴上的激光模块、收好激光连线，确认主轴下方无异物后点【继续】（夹头已标记空刀 T-1，下一项为 LED 疲劳换刀装 T1）"),
        _exec("status", {}, f"{sid}_post_check"),
        _a(_t(f"{sid}_post_check.laser.mode"), "equals", 0, "激光测试后 laser.mode 必须为 0（非激光模式）"),
        _a(_t(f"{sid}_post_check.laser.test"), "equals", 0, "激光测试后 laser.test 必须为 0（测试激光已关）"),
    ]
    return actions


def _c_spindle_stopped(sid: str) -> list[dict]:
    return _spindle_stopped(f"{sid}_sp_before_loose")


# ---------- 5. 其它重点修正项 ----------

def _main_button_actions() -> list[dict]:
    """主按钮短按真实信号：MainButton 模块置 halt_reason=MANUAL(1) 并触发 ON_HALT，不经过急停引脚 I。"""
    return [
        *_ready("mk1_main_button"),
        _exec("diagnose", {}, "dg_btn_base"),
        _a(_t("dg_btn_base.estop"), "equals", 0, "测试前急停引脚 I（diagnose.estop）应为 0（急停未按下）"),
        _c("【主按钮手动停机测试】请轻按一下面板主按钮（短按约 0.5 秒即松开，切勿长按以防触发休眠/断电），"
           "机器进入告警后点【继续】。脚本自动判定主按钮真实信号：运行状态 Alarm + 停机原因码 H=1（MANUAL）"),
        _wf("state", "equals", "Alarm", source="status", timeout_ms=30000, poll_ms=100, save_as="st_alarm"),
        _a(_t("st_alarm.state"), "equals", "Alarm", "短按主按钮后机器应进入 Alarm 状态"),
        _a(_t("st_alarm.halt_reason"), "equals", 1,
           "主按钮手动停机的真实停机原因码应为 H=1（固件 MANUAL=1，Studio 显示 Halt Manually）；若 H=13 是急停，H=11 是上盖"),
        _wf("spindle.current", "lte", 50, source="status", timeout_ms=10000, poll_ms=100, save_as="st_btn_sp0"),
        _a(_t("st_btn_sp0.spindle.current"), "lte", 50, "主按钮停机后主轴转速应降到 50 rpm 以下"),
        _exec("diagnose", {}, "dg_btn_after"),
        _a(_t("dg_btn_after.estop"), "equals", 0,
           "主按钮停机时急停引脚 I（diagnose.estop）应保持 0：若变为 1 说明读到的是急停开关信号而非主按钮"),
        _p(f"主按钮真实信号：state={_t('st_alarm.state')}，H={_t('st_alarm.halt_reason')}（1=MANUAL 主按钮停机），"
           f"急停引脚 I={_t('dg_btn_after.estop')}（保持 0），主轴={_t('st_btn_sp0.spindle.current')} rpm", "主按钮信号判定"),
        _exec("unlock"),
        _wf("state", "equals", "Idle", source="status", timeout_ms=15000, poll_ms=200, save_as="st_btn_recover"),
        _a(_t("st_btn_recover.state"), "equals", "Idle", "解锁恢复后机器应回到 Idle"),
    ]


def _precheck_actions() -> list[dict]:
    return [
        *_ready("mk1_precheck"),
        _c("【开机预检准备】请确认机器上盖已合上、急停旋钮已旋起复位、主轴转速已停且工作区无障碍物，然后点【继续】自动预检"),
        _exec("diagnose", {}, "dg_boot"),
        _a("dg_boot.estop", "equals", 0, "预检失败：急停未复位（diagnose estop 应为 0）"),
        _a("dg_boot.limits.cover", "equals", 1, "预检失败：上盖未闭合（diagnose limits.cover 应为 1）"),
        _wf("spindle.current", "lte", 50, timeout_ms=10000, save_as="dg_boot_sp"),
        _a(_t("dg_boot_sp.spindle.current"), "lte", 50, "预检要求主轴实际转速低于 50 rpm"),
        _p(f"预检通过：estop={_t('dg_boot.estop')}，上盖={_t('dg_boot.limits.cover')}，主轴转速={_t('dg_boot_sp.spindle.current')}", "开机预检"),
        *_end("mk1_precheck"),
    ]


def _spindle_bar_tool_actions() -> list[dict]:
    """主轴转速直接沿用松夹刀测试装好的钨钢棒 T1，不再拆下换测试刀。"""
    return [
        *_ready("mk2_spindle_tool"),
        *_spindle_stopped("mk2_spindle_tool_sp0"),
        _c("【主轴转速准备】下面转速测试直接沿用刚才夹紧的钨钢棒（T1），不需要换刀。请确认钨钢棒夹持牢固、"
           "主轴下方台面与夹具已避让后点【继续】（若主轴仍是空刀，请先把带套环钨钢棒装夹好再点继续）"),
        _exec("set_tool_number", {"tool": 1}),
        *_set_tool_checked(1, "mk2_spindle_tool_tool"),
        _p("主轴转速测试刀具：沿用主轴现有钨钢棒 T1（本项未执行松/夹刀换刀）", "转速测试用刀"),
        *_end("mk2_spindle_tool"),
    ]


def _led_tool_actions() -> list[dict]:
    """激光取下后主轴为空刀 T-1，LED 疲劳前按现场要求重新装夹测试刀 T1 并核验刀号与激光模式。"""
    return [
        *_ready("mk2_led_tool"),
        *_spindle_stopped("mk2_led_tool_sp0"),
        _c("【LED 疲劳换刀准备】主轴当前为空刀 T-1（激光模块已取下；若夹头仍有遗留物请先扶稳）。点【继续】先执行一次松刀确认"),
        *_m490("M490.2", "led_loose", "LED 前松刀 M490.2"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, "led_tool_empty"),
        _c("【LED 疲劳装刀】请把测试刀具 T1（带套环钨钢棒/测试棒）插入主轴夹头并插到底、用手托稳，且主轴微动区"
           "（机床坐标 X≈-50、Y≈-120、Z≈-15）无遮挡后，点【继续】自动夹紧 M490.1"),
        *_m490("M490.1", "led_clamp", "LED 前夹刀 M490.1"),
        *_set_tool_checked(1, "led_tool_t1"),
        _exec("status", {}, "led_tool_st"),
        _a(_t("led_tool_st.laser.mode"), "equals", 0, "LED 疲劳装刀后 laser.mode 必须为 0（激光模式已退出）"),
        _a(_t("led_tool_st.tool.number"), "equals", 1, "LED 疲劳测试前当前刀号应为 T1（不得为空刀或激光刀号）"),
        *_end("mk2_led_tool"),
    ]


def _ext_out_actions() -> list[dict]:
    return [
        *_ready("mk2_ext_out"),
        _c("【集尘器扩展输出】请将集尘器（或测试负载）接到扩展输出接口并打开负载电源，点【继续】后脚本自动测试 50%/100%/0 档位与 Auto 模式，结束时自动复位退出 Auto"),
        _exec("ext_out_on", {"percent": 50}),
        _wf("misc.ext_out_level", "equals", 50, source="diagnose", timeout_ms=8000, save_as="dg_eo50"),
        _a(_t("dg_eo50.misc.ext_out_level"), "equals", 50, "M851 S50 后扩展输出档位应为 50"),
        _a(_t("dg_eo50.misc.ext_out"), "equals", 1, "50% 输出时扩展输出开关回显应为 1"),
        _exec("ext_out_on", {"percent": 100}),
        _wf("misc.ext_out_level", "equals", 100, source="diagnose", timeout_ms=8000, save_as="dg_eo100"),
        _a(_t("dg_eo100.misc.ext_out_level"), "equals", 100, "M851 S100 后扩展输出档位应为 100"),
        _exec("ext_out_off"),
        _wf("misc.ext_out", "equals", 0, source="diagnose", timeout_ms=8000, save_as="dg_eo0"),
        _a(_t("dg_eo0.misc.ext_out"), "equals", 0, "M852 关外部输出后回显应为 0"),
        _exec("set_aux_mode", {"feature": "extout", "enabled": True}),
        _wf("spindle.dust_on", "equals", 1, timeout_ms=8000, save_as="st_ext_auto1"),
        _a(_t("st_ext_auto1.spindle.dust_on"), "equals", 1, "下发 M331.0 进入集尘/外部输出自动模式后 dust_on 应为 1"),
        _exec("set_aux_mode", {"feature": "extout", "enabled": False}),
        _wf("spindle.dust_on", "equals", 0, timeout_ms=8000, save_as="st_ext_auto0"),
        _a(_t("st_ext_auto0.spindle.dust_on"), "equals", 0, "下发 M332.0 退出自动模式后 dust_on 应为 0"),
        _exec("ext_out_off"),
        _p(f"外部输出档位回读 50%={_t('dg_eo50.misc.ext_out_level')}，100%={_t('dg_eo100.misc.ext_out_level')}，关={_t('dg_eo0.misc.ext_out')}；"
           f"Auto 标志 {_t('st_ext_auto1.spindle.dust_on')}→{_t('st_ext_auto0.spindle.dust_on')}，已自动退出 Auto，不影响后续主轴/激光测试", "扩展输出测试结论"),
        *_end("mk2_ext_out"),
    ]


def _fan_stage_actions(sid: str, on_op: str, off_op: str, power_path: str, on_path: str,
                       title: str, prompt_place: str, p50_ms: int = 5000, p100_ms: int = 6000,
                       off_gap_ms: int = 2000) -> list[dict]:
    """物理风扇/风道测试：一次准备提示后按「50% 保持 → 停间隙 → 100% 保持 → 关」自动运行，测试员能真切感到变化。"""
    s50, s100, soff1, soff2 = f"{sid}_fan50", f"{sid}_fan100", f"{sid}_foff1", f"{sid}_foff2"
    return [
        *_ready(sid),
        _c(f"【{title}】{prompt_place}。点【继续】后脚本自动按节拍运行：50% 保持 {p50_ms // 1000} 秒 → 停 {off_gap_ms // 1000} 秒 → "
           f"100% 保持 {p100_ms // 1000} 秒 → 关闭，期间无需点任何按钮"),
        _p(f"第 1 段：{title} 50% 输出，保持 {p50_ms // 1000} 秒请感受/听辨", "风扇 50% 保持"),
        _exec(on_op, {"percent": 50}),
        _wf(power_path, "equals", 50, source="diagnose", timeout_ms=8000, save_as=s50),
        _a(_t(f"{s50}.{power_path}"), "equals", 50, f"{title} 50% 档功率回读应为 50"),
        _sleep(p50_ms),
        _p(f"间歇段：关闭 {off_gap_ms // 1000} 秒，便于对比风力有无变化", "风扇停间隙"),
        _exec(off_op),
        _wf(on_path, "equals", 0, source="diagnose", timeout_ms=8000, save_as=soff1),
        _sleep(off_gap_ms),
        _p(f"第 2 段：{title} 100% 输出，保持 {p100_ms // 1000} 秒请感受最大风力", "风扇 100% 保持"),
        _exec(on_op, {"percent": 100}),
        _wf(power_path, "equals", 100, source="diagnose", timeout_ms=8000, save_as=s100),
        _a(_t(f"{s100}.{power_path}"), "equals", 100, f"{title} 100% 档功率回读应为 100"),
        _sleep(p100_ms),
        _exec(off_op),
        _wf(on_path, "equals", 0, source="diagnose", timeout_ms=8000, save_as=soff2),
        _a(_t(f"{soff2}.{on_path}"), "equals", 0, f"{title} 结束后开关状态应为 0"),
        _p(f"{title} 测试完成：50%={_t(f'{s50}.{power_path}')}，100%={_t(f'{s100}.{power_path}')}，已关闭", f"{title}结论"),
        *_end(sid),
    ]


def _cabin_fan_actions() -> list[dict]:
    return _fan_stage_actions(
        "mk1_cabin_fan", "machine_fan_on", "machine_fan_off", "machinefan.power", "machinefan.on",
        "机舱风扇（M871/M872）", "请站在机箱出风口旁，感受后续两档风力变化与启停声音",
    )


def _spindle_speed_dwell_actions(sid: str, rpm: int, lo: int, hi: int, tol: int,
                                 speed_timeout_ms: int, hold_ms: int) -> list[dict]:
    """主轴转速项：确认近 0 速起步后计时，稳定回读达标先记升速用时并判定，再保持观察一段时间停主轴。"""
    sp = f"{sid}_sp"
    stop_tag = f"{sid}_stop"
    start_tag = f"{sid}_start0"
    actions = [
        *_ready(sid),
        _wf("spindle.current", "lte", 50, timeout_ms=20000, poll_ms=50, save_as=start_tag),
        _a(_t(f"{start_tag}.spindle.current"), "lte", 50, "主轴升速前初始实际转速应 ≤50 rpm（从近 0 速开始计时）"),
        _p(f"主轴从 ≤50 rpm 起步加速到 {rpm} rpm（判定区间 {lo}~{hi}）：稳定判定完成后先记录升速用时，"
           f"再保持运行 {hold_ms // 1000} 秒供听声观察并自动停主轴",
           f"{rpm} rpm 升速与保持"),
        _exec("spindle_speed", {
            "rpm": rpm, "expected": [lo, hi], "tolerance": tol, "samples": 3,
            "poll_ms": 100, "timeout_ms": speed_timeout_ms,
        }, sp),
        _a(_t(f"{sp}.rpm"), "between", [lo, hi], f"{rpm} 档稳定转速应在 {lo}~{hi} rpm"),
    ]
    if rpm == 24000:
        actions += [
            _a(_t(f"{sp}.start_rpm"), "between", [0, 50],
               "spindle_speed 记录的起始转速应 ≤50 rpm，确保本次是 0（近 0 速）→24000 rpm 升速计时"),
            {"type": "set", "variable": "meas_24k_time", "value": _t(f"{sp}.stable_s")},
            _a("meas_24k_time", "between", [0, 180],
               "0→24000 rpm 升速稳定用时应在 0~180 秒（方案要求 3 分钟以内）"),
            _p(f"0→24000 rpm 升速判定用时 meas_24k_time={_t('meas_24k_time')} s（方案标准 ≤180 s）；"
               f"起始转速 {_t(f'{sp}.start_rpm')} rpm，首次进入区间 {_t(f'{sp}.first_ms')} ms，"
               f"连续稳定确认完成 {_t(f'{sp}.stable_ms')} ms，窗口抖动 {_t(f'{sp}.jitter')} rpm", "0→24000 升速用时"),
        ]
    actions += [
        _p(f"升速判定完成，主轴已在 {_t(f'{sp}.rpm')} rpm 稳定运行，继续保持 {hold_ms // 1000} 秒供观察……", "转速保持中"),
        _sleep(hold_ms),
    ]
    actions += [
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=30000, save_as=stop_tag),
        _a(_t(f"{stop_tag}.spindle.current"), "lte", 50, "停主轴后实际转速应降到 50 rpm 以下"),
        _a(_t(f"{stop_tag}.state"), "equals", "Idle", "主轴停止后设备应保持 Idle"),
        *_end(sid),
    ]
    return actions


def _beep_actions() -> list[dict]:
    return [
        *_ready("mk1_beep"),
        _exec("beep_on"),
        _wf("misc.beep", "equals", 1, source="diagnose", timeout_ms=5000, save_as="dg_beep"),
        _a(_t("dg_beep.misc.beep"), "equals", 1, "蜂鸣器 M861 开后回显应为 1"),
        _sleep(1500),
        _exec("beep_off"),
        _wf("misc.beep", "equals", 0, source="diagnose", timeout_ms=5000, save_as="dg_beep2"),
        _a(_t("dg_beep2.misc.beep"), "equals", 0, "蜂鸣器 M862 关后回显应为 0"),
        _p(f"蜂鸣器开保持 1.5 秒回读 1 → 关回读 0（{_t('dg_beep.misc.beep')}→{_t('dg_beep2.misc.beep')}）", "蜂鸣器回显"),
        *_end("mk1_beep"),
    ]


def _probe_sensor_power_actions() -> list[dict]:
    return [
        *_ready("mk1_probe_laser_power"),
        _exec("tool_sensor_power_on"),
        _wf("tool_sensor_pwr", "equals", 1, source="diagnose", timeout_ms=8000, save_as="dg_lsr1"),
        _a(_t("dg_lsr1.tool_sensor_pwr"), "equals", 1, "M831 开传感器供电后诊断 tool_sensor_pwr 应为 1"),
        _exec("tool_sensor_power_off"),
        _wf("tool_sensor_pwr", "equals", 0, source="diagnose", timeout_ms=8000, save_as="dg_lsr2"),
        _a(_t("dg_lsr2.tool_sensor_pwr"), "equals", 0, "M832 关传感器供电后诊断 tool_sensor_pwr 应为 0"),
        _p(f"{_t('dg_lsr1.tool_sensor_pwr')}→{_t('dg_lsr2.tool_sensor_pwr')}", "传感器供电回显"),
        *_end("mk1_probe_laser_power"),
    ]


def _home_led_actions() -> list[dict]:
    return [
        *_ready("mk1_home_led"),
        _exec("diagnose", {}, "dg_home_led"),
        _a("dg_home_led.estop", "equals", 0, "归零后急停应为未按下状态（0）"),
        _a("dg_home_led.limits.cover", "equals", 1, "归零后上盖应闭合（1）"),
        _p(f"归零后 estop={_t('dg_home_led.estop')}，上盖={_t('dg_home_led.limits.cover')}；归零过程无撞限位报警即自动通过", "归零状态复核"),
        *_end("mk1_home_led"),
    ]


def _fw_upgrade_actions() -> list[dict]:
    return [
        *_ready("mk1_fw_upgrade"),
        _exec("version", {}, "fw_ver_before"),
        _p(f"当前固件版本：{_t('fw_ver_before')}，目标版本：{FW_TARGET_VERSION}", "固件版本"),
        _c(f"当前机器固件为 {_t('fw_ver_before')}，目标为 {FW_TARGET_VERSION}。若已是目标版本请直接点【继续】；"
           f"若不是，请在 Makera Studio 中升级固件并重启、待本系统重连机器后点【继续】，脚本自动核验升级后版本"),
        *_idle_pair("fw_after_reboot_idle", 60000, "固件升级/重启后机器应回到 Idle"),
        _exec("version", {}, "fw_ver_new"),
        _p(f"升级后回读固件版本：{_t('fw_ver_new')}", "升级后版本"),
        _a("${fw_ver_new}", "equals", FW_TARGET_VERSION, f"升级后固件版本应为 {FW_TARGET_VERSION}（读取的是升级后的 fw_ver_new）"),
        *_end("mk1_fw_upgrade"),
    ]


def _probe_laser_segment(judge_var: str = "judge_probe_laser_visual") -> list[dict]:
    return [
        _exec("tool_sensor_power_on"),
        _sleep(500),
        _exec("diagnose", {}, "dg_pl_on"),
        _cd(
            "请观察有线探针激光是否点亮，看完后点【继续】先关闭激光再判定结果",
            "脚本已下发 M831 打开探针/对刀传感器供电开关（T 回读为供电开关状态，不等于光路一定正常），点亮情况靠目视。"
            "点【继续】脚本立即发 M832 关闭供电，再在下一步选激光是否点亮正常；若激光不亮也可以直接点【重测】或【终止】——"
            "本项已配置收尾清理（M832 关供电并等 T=0），重测、终止或中途失败退出时都会自动执行关闭供电。"
            "若发生物理断连导致关闭指令未到达机器，可在手动控制页关闭「探针激光/对刀器供电」（M832）。",
        ),
        _exec("tool_sensor_power_off"),
        _wf("tool_sensor_pwr", "equals", 0, source="diagnose", timeout_ms=8000, poll_ms=30, save_as="dg_pl_off"),
        _a(_t("dg_pl_on.tool_sensor_pwr"), "equals", 1, "M831 开启后供电开关回显 T 应为 1"),
        _a(_t("dg_pl_off.tool_sensor_pwr"), "equals", 0, "M832 关闭后供电开关回显 T 应为 0"),
        _yes_no(
            judge_var,
            "刚才目视有线探针激光是否正常点亮？",
            "激光供电已由 M832 关闭。请选择刚才观察到的有线探针前端激光点亮情况：正常点亮选【是】，未点亮或异常选【否】；"
            "选【否】本项判失败（供电已关闭），可按需重测本项。",
        ),
        _a(judge_var, "equals", 1, "有线探针激光目视不合格（人工目视结果选为「否」）"),
    ]


def _probe_laser_visual_actions(sid: str = "mk1_probe_laser_visual", judge_var: str = "judge_probe_laser_visual") -> list[dict]:
    return [*_ready(sid), *_probe_laser_segment(judge_var), *_end(sid)]


def _wired_laser_cleanup_actions() -> list[dict]:
    return [
        _exec("tool_sensor_power_off", {"timeout_ms": 5000}),
        _wf("tool_sensor_pwr", "equals", 0, source="diagnose", timeout_ms=3000, poll_ms=100, save_as="cleanup_wired_off"),
    ]


def _wp_laser_cleanup_actions() -> list[dict]:
    return [_raw("M494.2", timeout_ms=5000)]


def patch_probe_laser_steps(definition: dict, *, include_legacy_script10: bool = False) -> dict:
    """只替换流程里的探针激光测试项/片段并配置收尾清理，保留页面其它步骤改动；被禁用步骤不动。"""
    import copy

    flow = copy.deepcopy(definition)
    for step in flow.get("steps") or []:
        if step.get("disabled"):
            continue
        sid = str(step.get("id") or "")
        if sid == "mk1_probe_laser_visual":
            step["actions"] = _probe_laser_visual_actions(sid)
            step["cleanup_actions"] = _wired_laser_cleanup_actions()
        elif sid == "mk2_wp_laser":
            step["actions"] = _wp_laser_actions(sid)
            step["cleanup_actions"] = _wp_laser_cleanup_actions()
        elif include_legacy_script10 and sid == "mk1_probe_laser":
            step["actions"] = _probe_laser_visual_actions(sid, judge_var="judge_laser_visible")
            step["cleanup_actions"] = _wired_laser_cleanup_actions()
        elif include_legacy_script10 and sid == "mk2_wireless_probe":
            actions = list(step.get("actions") or [])
            already_new = any(
                a.get("operation") == "raw" and a.get("params", {}).get("command") == "M494.0"
                for a in actions if a.get("type") == "execute"
            )
            if not already_new:
                start = next(
                    (i for i, a in enumerate(actions)
                     if a.get("type") == "execute" and a.get("operation") == "probe_laser_on"),
                    None,
                )
                end = next(
                    (i for i, a in enumerate(actions)
                     if start is not None and i > start and a.get("type") == "assert"
                     and "judge_wp_laser" in str(a.get("actual") or "")),
                    None,
                )
                if start is None or end is None:
                    raise ValueError("mk2_wireless_probe 中未找到 probe_laser_on..judge_wp_laser 激光段")
                actions[start:end + 1] = _wp_laser_segment(judge_var="judge_wp_laser")
                step["actions"] = actions
            step["cleanup_actions"] = _wp_laser_cleanup_actions()
    return flow


def _can_actions() -> list[dict]:
    return [
        *_ready("mk1_can"),
        _c("插入 CAN 测试工装并确认接线到位后，点【继续】自动下发 M942"),
        _raw("M942", timeout_ms=30000, save_as="can_resp", include_info=True),
        _p(_t("can_resp"), "M942 回显"),
        _a(_t("can_resp"), "contains", "ok", "M942 回显应包含 ok（部分固件只回 ok）"),
        *_end("mk1_can"),
    ]


def _spindle_sound_actions() -> list[dict]:
    return [
        *_ready("mk2_spindle_sound"),
        _exec("spindle_speed", {"rpm": 10000, "expected": [9000, 12000], "tolerance": 200, "samples": 3,
                                "poll_ms": 500, "timeout_ms": 20000}, "sp_sound"),
        _a(_t("sp_sound.rpm"), "between", [9000, 12000], "主轴异响测试前应先稳定在 10000 rpm"),
        _c(f"主轴当前正在以 {_t('sp_sound.rpm')} rpm 运行：请听运转声音并检查电源接头是否牢固（机器保持旋转中），"
           "检查完毕后点【继续】自动停主轴并核验停转"),
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=30000, poll_ms=300, save_as="sp_sound_stop"),
        _a(_t("sp_sound_stop.spindle.current"), "lte", 50, "停主轴后转速应降到 50 rpm 以下"),
        _a(_t("sp_sound_stop.spindle.temp"), "between", [0, 70], "主轴温度应在正常范围 0~70℃"),
        *_end("mk2_spindle_sound"),
    ]


def _air_visual_actions() -> list[dict]:
    return [
        *_ready("mk4_air_visual"),
        _c("接好出气嘴气路并确认接头插紧后，点【继续】自动打开吹气"),
        _exec("air_blow_on"),
        _wf("air", "equals", 1, source="diagnose", timeout_ms=5000, save_as="dg_air_v"),
        _c("吹气已开启且电磁阀回读为 1：请确认气路畅通无明显漏气，检查后点【继续】自动关闭吹气"),
        _exec("air_blow_off"),
        _wf("air", "equals", 0, source="diagnose", timeout_ms=5000, save_as="dg_air_v0"),
        _a(_t("dg_air_v0.air"), "equals", 0, "关闭吹气后诊断 air 应为 0"),
        _p(f"吹气回读 {_t('dg_air_v.air')}→{_t('dg_air_v0.air')}", "吹气开关核验"),
        *_end("mk4_air_visual"),
    ]


def _usb_charge_actions() -> list[dict]:
    return [
        *_ready("mk4_usb_charge"),
        _c("请将 USB 充电线/负载插到机器后侧 USB 口检查接口与充电接触（完成后点【继续】，脚本自动核验机器通讯与状态；异常可终止测试）"),
        _exec("status", {}, "st_usb"),
        _a("st_usb.state", "equals", "Idle", "检查 USB 充电时机器通讯应保持正常 Idle"),
        *_end("mk4_usb_charge"),
    ]


def _model_info_actions() -> list[dict]:
    return [
        *_ready("mk4_model_info"),
        _exec("model_info", {}, "mi_cfg"),
        _p(f"机型={_t('mi_cfg.model')}，探针地址={_t('mi_cfg.probe_address')}，SN={_t('sn')}", "机型与 SN"),
        _a(_t("mi_cfg.model"), "exists", message="未读到机型信息"),
        {"type": "extract", "source": "${sn}", "pattern": "(\\d{7})\\s*$", "variable": "machine_code7",
         "value_type": "text", "default": ""},
        _a("${machine_code7}", "regex", r"^\d{7}$", "SN 末尾应含至少 7 位数字以提取机器编号（与机器命名规则一致）"),
        _p("${machine_code7}", "机器编号（SN 末 7 位，与机器名一致）"),
        *_end("mk4_model_info"),
    ]


def _machine_name_actions() -> list[dict]:
    return [
        *_ready("mk4_machine_name"),
        _exec("set_machine_name", {"sn": "${sn}", "write": True, "timeout_ms": 15000}, "mn_set"),
        _p(_t("mn_set.summary"), "机器命名写入结果"),
        _a(_t("mn_set.readback"), "equals", _t("mn_set.name"), "config-set 后 SD 配置回读必须与目标机器名完全一致"),
        {"type": "set", "variable": "machine_name_target", "value": "${mn_set.name}"},
        _exec("softap_refresh", {"timeout_ms": 8000, "settle_ms": 600}, "mn_ap_refresh"),
        _p(_t("mn_ap_refresh.message"), "热点名免断电刷新"),
        _a("mn_ap_refresh.ok", "truthy", "机器热点 ap disable/enable 刷新失败"),
        _p("固件机制说明：WiFi 热点名已通过 ap 开关立即按新机器名刷新（无需断电）；但蓝牙广播名（MK_+机器名）"
           "只在开机 BluFi 初始化时读取一次并锁定，config-set 改配置不会改当前广播名，必须重启 ESP32 才会切到新名", "命名生效机制"),
        _c(f"请给机器做整机断电重上电（关闭机器总电源 → 等约 5 秒 → 重新开机），让新蓝牙名 {_t('mn_set.ble_name')} 生效："
           f"目标蓝牙广播名 MK_{_t('mn_set.name')}。注意软件 reset 只走 OTA 触发、LPC 软复位不重启 ESP32，都不能替代整机断电；"
           "待机器重新上电并启动后点【继续】（仿真器直接点【继续】）。点继续后脚本会自动扫蓝牙验证新广播名已出现，没断电假通过不了"),
        _exec("ble_scan", {"device_name": "${mn_set.name}", "timeout_ms": 60000, "scan_window_ms": 5000}, "mn_ble_verify"),
        _p(_t("mn_ble_verify.message"), "新蓝牙广播名实测"),
        _a("mn_ble_verify.found", "truthy",
           "断电重上电后电脑仍未搜到目标蓝牙名 MK_${mn_set.name}（附近蓝牙名见上一条打印，请确认确实整机断电重启过且机器名已写入）"),
        _wf("state", "equals", "Idle", timeout_ms=120000, poll_ms=1000, save_as="mn_reboot_idle"),
        _a(_t("mn_reboot_idle.state"), "equals", "Idle", "断电重启后机器通讯应在 120 秒内恢复并回 Idle（请确认已重新上电）"),
        _exec("config_get", {"key": "wifi.machine_name", "timeout_ms": 15000}, "mn_after_reboot"),
        _p(f"重启后机器名回读：{_t('mn_after_reboot')}（目标 {_t('mn_set.name')}）", "重启后机器名核验"),
        _a(_t("mn_after_reboot"), "equals", _t("mn_set.name"), "重启后配置中的机器名与目标不一致（可能机器未真正重启加载或写入失败）"),
        *_end("mk4_machine_name"),
    ]


def _bt_config_actions(base: dict) -> list[dict]:
    return [
        *_ready("mk4_bt_config"),
        _exec("set_machine_name", {"sn": "${sn}", "write": False, "timeout_ms": 15000}, "bt_expected"),
        _exec("config_get", {"key": "wifi.machine_name", "timeout_ms": 15000}, "bt_name"),
        _p(f"当前配置机器名：{_t('bt_name')}；按 SN 应有机器名：{_t('bt_expected.name')}；广播名：{_t('bt_expected.ble_name')}", "蓝牙配网目标核对"),
        _a(_t("bt_name"), "equals", _t("bt_expected.name"),
           "机器命名未成功或与 SN 不一致：蓝牙配网拒绝按旧机器名/空编号做假通过，请先重跑上一项「机器命名」"),
        _exec("wifi_disconnect", {"timeout_ms": 15000}),
        _sleep(500),
        _exec("ble_scan", {"device_name": "${bt_name}", "timeout_ms": 20000, "scan_window_ms": 4000}, "bt_ble_found"),
        _p(_t("bt_ble_found.message"), "配网前蓝牙广播核对"),
        _a("bt_ble_found.found", "truthy",
           "蓝牙配网前未搜到目标蓝牙广播（目标机器名 ${bt_name}）：请确认机器已完成整机断电重启、蓝牙名为新机器名"),
        _a(_t("bt_ble_found.device_name"), "contains", _t("bt_name"),
           "扫到的蓝牙广播名与目标机器名不符，拒绝继续配网"),
        {
            "type": "ble_provision", "ssid": "MakerA_Test", "password": "12345678",
            "device_name": "${bt_ble_found.device_name}", "device_address": "${bt_ble_found.address}", "save_as": "bt_result",
            "options": {"scan_timeout_ms": 6000, "connect_timeout_ms": 15000,
                        "negotiate_timeout_ms": 20000, "status_timeout_ms": 60000},
        },
        _p(f"蓝牙连接设备广播名：{_t('bt_result.device.name')}（地址 {_t('bt_result.device.address')}）", "蓝牙配网结果"),
        _p(f"设备报告：{_t('bt_result.sta_conn_text')}", "蓝牙配网状态"),
        _a("${bt_result.sta_conn}", "equals", 0, "蓝牙配网未成功：设备未报告连接成功并获取 IP（STA_CONN 应为 SUCCESS=0）"),
        _a(_t("bt_result.device.name"), "contains", _t("bt_name"),
           "实际连接的蓝牙设备名不含目标机器名，可能误连了现场其它机器（广播名应为 MK_ + 新机器名）"),
        _wf("rssi", "lt", 0, source="diagnose", timeout_ms=30000, poll_ms=500, save_as="bt_diag"),
        _p(f"机器 WiFi 信号强度（diagnose RSSI）：{_t('bt_diag.rssi')}", "机器侧 WiFi 状态"),
        _a("bt_diag.rssi", "lt", 0, "配网成功后机器侧 WiFi RSSI 应为负值（已连上 MakerA_Test）"),
        *_end("mk4_bt_config"),
    ]


def _wifi_connect_actions() -> list[dict]:
    return [
        *_ready("mk4_wifi_connect"),
        _exec("config_get", {"key": "wifi.machine_name", "timeout_ms": 15000}, "wifi_ap_name"),
        _a("wifi_ap_name", "not_equals", "", "机器热点名（wifi.machine_name）不能为空"),
        _c(f"请将电脑 WiFi 连接到机器热点：{_t('wifi_ap_name')}（该热点名已在命名项通过 ap 开关刷新/断电重启加载；"
           "连上机器热点后电脑访问外网可能暂时中断，属正常现象。连好后点【继续】，脚本自动确认热点信号并切换 TCP 通讯）"),
        _exec("host_wifi_ap_info", {"ssid": "${wifi_ap_name}", "timeout_ms": 15000}, "wifi_ap_scan"),
        _p(_t("wifi_ap_scan.message"), "电脑侧热点信号核验"),
        _a("wifi_ap_scan.found", "truthy",
           "电脑无线网卡未扫到机器热点 ${wifi_ap_name}：请确认已连上正确热点、机器热点已开启（仿真环境由仿真热点模型判定）"),
        _exec("switch_transport",
              {"transport": "tcp", "host": "192.168.4.1", "tcp_port": 2222,
               "match_name": "${wifi_ap_name}", "timeout_ms": 20000}, "wifi_link"),
        _p(_t("wifi_link.message"), "WiFi 通讯切换"),
        _a(_t("wifi_link.transport"), "equals", "tcp", "切换到 WiFi TCP 通讯未生效"),
        *_end("mk4_wifi_connect"),
    ]


def _camera_calib_actions() -> list[dict]:
    return [
        *_ready("mk4_camera_calib"),
        _c("请将摄像头标定板平整固定在锚点 1（表面清洁、无遮挡），固定好后点【继续】自动标定"),
        _raw("G21", timeout_ms=10000),
        _exec("status", {}, "vcal_fresh_st"),
        *_idle_pair("vcal_pre_idle", 15000, "标定开始前设备应处于公制 Idle（fresh Idle metric status）"),
        _raw("VCalStart", timeout_ms=30000, save_as="vcal", include_info=True),
        _p(_t("vcal"), "VCalStart 启动回显"),
        _a(_t("vcal"), "not_contains", "failed", "VCalStart 启动失败（回显含 failed），请确认已回零、公制 G21、设备 Idle"),
        _sleep(3000),
        _exec("wait_motion", {"timeout_ms": 240000, "settle_ms": 1000, "poll_ms": 300, "tolerance": 0.02}, "vcal_motion"),
        *_idle_pair("vcal_done_idle", 60000, "VCalStart 标定运动结束后设备应回到 Idle"),
        _exec("vcal_wait", {"timeout_ms": 120000, "poll_ms": 1000}, "vcal_result"),
        _p(f"标定终态：{_t('vcal_result.state')}（{_t('vcal_result.response')}）", "摄像头标定自动判定"),
        _a(_t("vcal_result.state"), "equals", "succeeded", "VCAL 标定终态应为 succeeded"),
        *_end("mk4_camera_calib"),
    ]


def _led_check_actions() -> list[dict]:
    return [
        *_ready("mk2_led_check"),
        _exec("home"),
        _exec("wait_motion", {"timeout_ms": 90000, "settle_ms": 500, "poll_ms": 100}, "led_home_home"),
        _a("led_home_home.state", "equals", "Idle", "归零结束后应回到 Idle"),
        {"type": "send", "data": "check_led", "encoding": "text"},
        _sleep(800),
        _c("已下发 check_led 开启灯条自检模式：请查看灯条各段是否点亮、显示是否正常，观察后点【继续】（脚本自动确认机器空闲）"),
        *_end("mk2_led_check"),
    ]


def _led_fatigue_actions(local_path: str | None = None) -> list[dict]:
    play_params: dict[str, Any] = {"path": LED_NC_REMOTE, "timeout_ms": 30000}
    if local_path:
        play_params["local_path"] = local_path
        play_params["timeout_ms"] = 60000
    actions = [
        *_ready("mk2_led_fatigue"),
        _c("请准备观察接下来 2 分钟的 LED 灯条疲劳（灯条在 check_led 模式下应保持全红，中途死灯/变色可终止测试）：点【继续】自动播放并做 6 次运行状态采样"),
        {"type": "send", "data": "check_led", "encoding": "text"},
        _sleep(800),
        _exec("play", play_params),
        _wf("state", "equals", "Run", timeout_ms=15000, save_as="led_run"),
        _a("led_run.state", "equals", "Run", "LED 疲劳文件应进入 Run 状态（请确认 SD 卡已预置 led-fatigue-test-a1s.nc 且已回零）"),
    ]
    for index in range(1, 7):
        tag = f"led_mon_{index}"
        actions += [
            _sleep(20000),
            _exec("status", {}, tag),
            _a(f"{tag}.state", "equals", "Run", f"第 {index} 次采样（约 {index * 20} 秒）疲劳程序应仍在运行 Run"),
        ]
    actions += [
        {"type": "send", "data": "abort", "encoding": "text"},
        _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=500, save_as="led_end"),
        _a("led_end.state", "equals", "Idle", "停止 LED 疲劳并等队列排空后应回 Idle（Wait 排空约 15~30 秒属正常）"),
        {"type": "send", "data": "check_led off", "encoding": "text"},
        _sleep(800),
        _p("LED 疲劳 2 分钟 6 次连续 Run 采样全部通过，已停止程序并退出 check_led 模式", "LED 疲劳结论"),
        *_end("mk2_led_fatigue"),
    ]
    return actions


def _factory_defaults_actions() -> list[dict]:
    # 不调 config_default：它会把当前 /sd/config.txt 覆盖成出厂默认文件，既污染出厂基准又让随后的 restore 变成同义反复
    return [
        *_ready("mk4_factory_defaults"),
        _exec("config_restore"),
        _sleep(1000),
        *_idle_pair("fd_after_restore_idle", 15000, "config_restore 恢复默认文件完成后设备应回 Idle 再回读参数"),
        _exec("config_get", {"key": "stop_on_cover_open"}, "fd_cfg"),
        _p(f"config_restore 后 stop_on_cover_open 回读：{_t('fd_cfg')}（未执行 config-default，SD 卡原出厂默认文件未被覆盖）", "默认配置恢复回读"),
        _a(_t("fd_cfg"), "exists", message="回读配置失败"),
        _a(_t("fd_cfg"), "regex", "(?i)^(true|false)$", "stop_on_cover_open 应为 true/false"),
        *_end("mk4_factory_defaults"),
    ]


def _finish_install_actions() -> list[dict]:
    return [
        *_ready("mk4_finish_install"),
        *_spindle_stopped("fin_sp0"),
        _c("收尾前先松刀：主轴上当前是 LED 疲劳段用的测试刀具 T1（若已是空刀直接点继续即可），请用手扶住刀具，点【继续】自动松刀 M490.2"),
        *_m490("M490.2", "fin_loose", "收尾松刀"),
        _exec("set_tool_number", {"tool": -1}),
        *_set_tool_checked(-1, "fin_tool_minus1"),
        _c("请取下主轴上的测试刀具 T1 收好（确认主轴已为空刀），然后按工艺拆 5 轴驱动、装回钣金并重新上电；"
           "等机器重新上电完成后再点【继续】，脚本自动等回 Idle"),
        _wf("state", "equals", "Idle", timeout_ms=120000, poll_ms=500, save_as="fin_install_idle"),
        _a("fin_install_idle.state", "equals", "Idle", "重新上电后机器通讯应恢复且状态回 Idle"),
        *_end("mk4_finish_install"),
    ]


def _finish_home_actions() -> list[dict]:
    return [
        _wf("state", "equals", "Idle", timeout_ms=120000, poll_ms=300, save_as="fin0"),
        _a("fin0.state", "equals", "Idle", "收尾归零前设备应处于 Idle"),
        _c("确认刀具已取下（或主轴下方无干涉）、钣金已装好且工作区无人手后，点【继续】自动归零并回间隙位"),
        _exec("home"),
        _exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}, "fin_home_home"),
        _a("fin_home_home.state", "equals", "Idle", "收尾归零结束后应回 Idle"),
        _a("fin_home_home.mpos.0", "exists", message="未读到归零后 X 坐标"),
        _a("fin_home_home.mpos.1", "exists", message="未读到归零后 Y 坐标"),
        _a("fin_home_home.mpos.2", "exists", message="未读到归零后 Z 坐标"),
        _p(f"{_t('fin_home_home.mpos.0')},{_t('fin_home_home.mpos.1')},{_t('fin_home_home.mpos.2')}", "收尾归零后机械坐标"),
        _exec("goto", {"target": "clearance"}),
        _sleep(500),
        _exec("wait_motion", {"timeout_ms": 60000, "settle_ms": 500, "poll_ms": 100}, "fin1"),
        _a("fin1.state", "equals", "Idle", "回间隙位完成后应回 Idle"),
        *_end("mk4_finish_home"),
    ]


# ---------- 汇总转换 ----------

def _optimize_waits(flow: dict) -> None:
    """统一收敛全流程（含底稿未重写步骤）的轮询间隔与 30s 级等待上限。

    固件 `?`/`diagnose` 应答为毫秒级，wait_for 一旦命中立即返回；timeout_ms 只是等不到时的失败上限。
    因此：① 普通轮询间隔压到 ≤50ms（诊断信号 ≤30ms，运动等待 ≤50ms）；② 点击继续后信号已就位/已锁存的
    状态与信号等待从 30s/20s 收到 10s；③ 物理惯性停转与 RF 电压上报周期保留 25s 合理余量。
    """
    for step in flow.get("steps") or []:
        for action in step.get("actions") or []:
            if action.get("type") != "execute" or action.get("operation") not in {"wait_for", "wait_motion"}:
                continue
            params = action.setdefault("params", {})
            try:
                poll = int(params.get("poll_ms")) if params.get("poll_ms") not in (None, "") else 40
            except (TypeError, ValueError):
                poll = 40
            source = str(params.get("source", "status"))
            if action["operation"] == "wait_for" and source == "diagnose":
                params["poll_ms"] = min(poll, 30)
            else:
                params["poll_ms"] = min(poll, 50)
            if action["operation"] != "wait_for":
                continue
            try:
                timeout = int(params.get("timeout_ms") or 0)
            except (TypeError, ValueError):
                continue
            path = str(params.get("path", ""))
            if timeout == 20000 and (source == "diagnose" or path == "state"):
                params["timeout_ms"] = 10000
            elif timeout == 30000:
                if path in ("spindle.current", "probe_voltage"):
                    params["timeout_ms"] = 25000
                elif source == "diagnose" or path in ("state", "laser.mode", "laser.test", "tool.number"):
                    params["timeout_ms"] = 10000


CORE_REQUIRED_IDS = {
    "mk1_probe_install", "mk2_spindle_tool", "mk4_laser_tool", "mk2_led_tool",
    "mk2_tool_loose", "mk2_tool_clamp", "mk2_wp_address", "mk2_wp_pair", "mk2_wp_voltage",
    "mk4_laser_mode", "mk4_laser_visual", "mk2_ext_in", "mk4_camera_calib",
    "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
}


def _wp_address_with_settle(step: dict) -> list[dict]:
    return _wp_address_actions()


def transform_flow(definition: dict, led_local_path: str | None = None,
                   target_name: str | None = None) -> dict:
    """返回应用全部修改后的流程定义（深拷贝，不改动入参；幂等，未列出的自定义步骤原样保留）。"""
    flow = copy.deepcopy(definition)
    if target_name:
        flow["name"] = target_name
    variables = dict(flow.get("variables") or {})
    variables.setdefault("machine_code7", "")
    variables.setdefault("wp_code", "")
    variables.setdefault("wp_sn", "")
    variables.setdefault("machine_name_target", "")
    flow["variables"] = variables

    steps = flow.get("steps") or []
    by_id = {s.get("id"): s for s in steps}
    missing = sorted(CORE_REQUIRED_IDS - set(by_id))
    if missing:
        raise ValueError(f"流程缺少预期的测试项 id，无法安全修改：{missing}")

    def patch(step_id: str, actions: list[dict], timeout_ms: int | None = None,
              name: str | None = None, diagnostic_params: list[str] | None = None) -> None:
        if step_id not in by_id:
            return
        node = by_id[step_id]
        node["actions"] = actions
        node["retries"] = 0
        node["retry_ask"] = True
        if timeout_ms is not None:
            node["timeout_ms"] = timeout_ms
        if name:
            node["name"] = name
        if diagnostic_params is not None:
            node["diagnostic_params"] = diagnostic_params

    # 1) 换刀/松夹刀（每次换刀前后都有明确动作提示）
    tool_specs = {
        "mk1_probe_install": (0, "有线探针 T0", "若主轴上有旧刀或旧探针请先用手扶稳（空刀则无需扶件）", "请把有线探针 T0 插入主轴"),
        "mk4_laser_tool": (8888, "激光模块 T8888", "主轴上当前是主轴转速测试用过的钨钢棒 T1，请扶稳钨钢棒", "请先取下钨钢棒收好，再把激光模块装入主轴并接好连线"),
    }
    for sid, (tno, label, old_desc, load_tip) in tool_specs.items():
        patch(sid, _tool_load_actions(sid, tno, label, old_desc, load_tip), timeout_ms=300000, name=f"装刀：{label}")
    patch("mk2_tool_loose", _tool_loose_actions(), timeout_ms=300000)
    patch("mk2_tool_clamp", _tool_clamp_actions(), timeout_ms=300000)
    patch("mk2_spindle_tool", _spindle_bar_tool_actions(), timeout_ms=90000, name="主轴转速准备（沿用钨钢棒 T1，免换刀）")

    # 2) 纯自动 / 少弹窗的状态、信号与供电项
    patch("mk1_precheck", _precheck_actions(), timeout_ms=90000)
    patch("mk1_home_led", _home_led_actions(), timeout_ms=60000, name="归零后安全状态复核")
    patch("mk1_main_button", _main_button_actions(), timeout_ms=120000,
          name="主按钮手动停机信号（Alarm + H:1）",
          diagnostic_params=["monitor:main_button_halt", "info:halt_reason", "monitor:alarm_state"])
    patch("mk1_cabin_fan", _cabin_fan_actions(), timeout_ms=120000)
    patch("mk1_spindle_fan", _fan_stage_actions(
        "mk1_spindle_fan", "spindle_fan_on", "spindle_fan_off", "fan.power", "fan.on",
        "主轴风扇（M811/M812）", "请把手靠近主轴风扇出风口，感受后续风力档位变化"), timeout_ms=120000)
    patch("mk1_power_fan", _fan_stage_actions(
        "mk1_power_fan", "vacuum_on", "vacuum_off", "vacuum.power", "vacuum.on",
        "电源/集尘风扇（M801/M802）", "请在电源箱/集尘出风口旁感受风力变化"), timeout_ms=120000)
    patch("mk1_beep", _beep_actions(), timeout_ms=60000)
    patch("mk4_air_echo", [
        *_ready("mk4_air_echo"),
        _c("【吹气回显测试】请将出气嘴朝安全方向（勿对人/易吹飞物），点【继续】后脚本自动吹气保持 3 秒再关闭"),
        _exec("air_blow_on"),
        _wf("air", "equals", 1, source="diagnose", timeout_ms=5000, save_as="dg_air1"),
        _a(_t("dg_air1.air"), "equals", 1, "M7 吹气开后诊断 air 应为 1"),
        _p("吹气已开启，保持 3 秒供感受气流……", "吹气保持"),
        _sleep(3000),
        _exec("air_blow_off"),
        _wf("air", "equals", 0, source="diagnose", timeout_ms=5000, save_as="dg_air2"),
        _a(_t("dg_air2.air"), "equals", 0, "M9 吹气关后诊断 air 应为 0"),
        _p(f"吹气回读 M7={_t('dg_air1.air')}→M9={_t('dg_air2.air')}（开保持 3 秒）", "吹气回显"),
        *_end("mk4_air_echo"),
    ], timeout_ms=60000)
    patch("mk2_spindle_5k", _spindle_speed_dwell_actions("mk2_spindle_5k", 5000, 4400, 6800, 100, 15000, 5000), timeout_ms=120000)
    patch("mk2_spindle_10k", _spindle_speed_dwell_actions("mk2_spindle_10k", 10000, 9000, 12000, 200, 20000, 5000), timeout_ms=120000)
    patch("mk2_spindle_20k", _spindle_speed_dwell_actions("mk2_spindle_20k", 20000, 18000, 23000, 400, 30000, 5000), timeout_ms=180000)
    patch("mk2_spindle_24k", _spindle_speed_dwell_actions("mk2_spindle_24k", 24000, 22800, 26200, 480, 180000, 10000), timeout_ms=300000)
    patch("mk1_probe_laser_power", _probe_sensor_power_actions(), timeout_ms=90000,
          name="探针/对刀传感器供电（M831/M832）")
    patch("mk2_ext_out", _ext_out_actions(), timeout_ms=90000, diagnostic_params=["control:ext_out"])
    patch("mk1_fw_upgrade", _fw_upgrade_actions(), timeout_ms=180000, name=f"固件版本核验（{FW_TARGET_VERSION}）")
    patch("mk1_probe_laser_visual", _probe_laser_visual_actions(), timeout_ms=90000)
    patch("mk1_can", _can_actions(), timeout_ms=90000)

    patch("mk1_signal_cover", _signal_pair(
        "mk1_signal_cover", "limits.cover", 0, 1,
        "请打开机器上盖并保持开着，再点【继续】自动判定上盖打开信号",
        "已检测到上盖打开信号（cover=0）：请合上机器上盖，再点【继续】自动判定闭合",
        "dg_cov", "dg_cov1", "上盖信号（打开0→闭合1）"), timeout_ms=120000)
    patch("mk1_signal_probe", _signal_pair(
        "mk1_signal_probe", "probe.probe", 1, 0,
        "请按压有线探针针尖并保持不动，再点【继续】自动判定有线探针触发信号",
        "已检测到有线探针触发（probe=1）：请松开探针针尖，再点【继续】自动确认复位",
        "dg_prb", "dg_prb1", "有线探针信号（按压1→松开0）"), timeout_ms=120000)
    patch("mk1_signal_calib", [
        *_ready("mk1_signal_calib"),
        _exec("diagnose", {}, "dg_cal_base"),
        _p(_t("dg_cal_base.probe.calib"), "对刀器未按压基线读数"),
        _c("请按压自动对刀器开关面并保持不动，再点【继续】自动判定信号翻转"),
        _wf("probe.calib", "not_equals", _t("dg_cal_base.probe.calib"), source="diagnose",
            timeout_ms=30000, poll_ms=50, save_as="dg_cal"),
        _a(_t("dg_cal.probe.calib"), "not_equals", _t("dg_cal_base.probe.calib"), "按压对刀器后信号应相对基线翻转"),
        _c("已检测到对刀器信号翻转：请松开对刀器，再点【继续】自动确认恢复基线"),
        _wf("probe.calib", "equals", _t("dg_cal_base.probe.calib"), source="diagnose",
            timeout_ms=20000, poll_ms=50, save_as="dg_cal0"),
        _a(_t("dg_cal0.probe.calib"), "equals", _t("dg_cal_base.probe.calib"), "松开对刀器后信号应恢复基线值"),
        _p(f"{_t('dg_cal_base.probe.calib')}→{_t('dg_cal.probe.calib')}→{_t('dg_cal0.probe.calib')}", "对刀器信号翻转"),
        *_end("mk1_signal_calib"),
    ], timeout_ms=120000)

    # 3) 无线探针专项
    patch("mk2_wp_address", _wp_address_actions(), timeout_ms=90000)
    patch("mk2_wp_pair", _pair_base_actions(), timeout_ms=240000)
    steps_now = [s for s in flow["steps"] if s.get("id") != REPAIR_STEP_ID]
    pair_idx = next(i for i, s in enumerate(steps_now) if s.get("id") == "mk2_wp_pair")
    existing_repair = by_id.get(REPAIR_STEP_ID)
    steps_now.insert(pair_idx + 1, _repair_step(existing_repair))
    flow["steps"] = steps_now
    steps = flow["steps"]
    by_id = {s.get("id"): s for s in steps}

    patch("mk2_wp_wireless_signal", _signal_pair(
        "mk2_wp_wireless_signal", "probe.probe", 1, 0,
        "请按压无线探针活动针尖并保持不动（手持即可），再点【继续】自动判定无线探针信号",
        "已检测到无线探针触发（probe=1）：请松开探针针尖，再点【继续】自动确认复位",
        "dg_wpt", "dg_wpd", "无线探针信号（按压1→松开0）"), timeout_ms=120000)
    patch("mk2_wp_charge", _wp_charge_actions(), timeout_ms=120000)
    patch("mk2_wp_voltage", _wp_voltage_actions(), timeout_ms=90000)
    patch("mk2_wp_laser", _wp_laser_actions(), timeout_ms=60000)

    # 4) 激光、主轴声音、吹气、USB、命名、WiFi、标定、LED、收尾
    patch("mk4_laser_mode", _laser_actions("mk4_laser_mode", visual=False), timeout_ms=150000)
    patch("mk4_laser_visual", _laser_actions("mk4_laser_visual", visual=True), timeout_ms=240000)
    patch("mk2_spindle_sound", _spindle_sound_actions(), timeout_ms=120000)
    patch("mk4_air_visual", _air_visual_actions(), timeout_ms=60000)
    patch("mk4_usb_charge", _usb_charge_actions(), timeout_ms=90000)
    patch("mk4_model_info", _model_info_actions(), timeout_ms=60000)
    patch("mk4_machine_name", _machine_name_actions(), timeout_ms=300000)
    patch("mk4_bt_config", _bt_config_actions(by_id.get("mk4_bt_config") or {}), timeout_ms=240000)
    patch("mk4_wifi_connect", _wifi_connect_actions(), timeout_ms=120000)
    patch("mk4_camera_calib", _camera_calib_actions(), timeout_ms=480000)
    patch("mk2_led_tool", _led_tool_actions(), timeout_ms=300000, name="装刀：LED 疲劳测试刀具 T1")
    patch("mk2_led_check", _led_check_actions(), timeout_ms=120000)
    patch("mk2_led_fatigue", _led_fatigue_actions(led_local_path), timeout_ms=360000)
    patch("mk4_factory_defaults", _factory_defaults_actions(), timeout_ms=120000)
    patch("mk4_finish_install", _finish_install_actions(), timeout_ms=420000)
    patch("mk4_finish_home", _finish_home_actions(), timeout_ms=300000)
    flow = patch_probe_laser_steps(flow)
    _optimize_waits(flow)
    return flow


# ---------- 编译与写库 ----------

def patch_network_steps(definition: dict) -> dict:
    """只补丁「机器命名 / 蓝牙配网 / WiFi 连接」三项（缺其它 CORE 步骤的流程也可安全同步）。"""
    flow = copy.deepcopy(definition)
    variables = dict(flow.get("variables") or {})
    variables.setdefault("machine_name_target", "")
    flow["variables"] = variables
    by_id = {s.get("id"): s for s in flow.get("steps") or []}
    for sid, actions, timeout_ms in (
        ("mk4_machine_name", _machine_name_actions(), 300000),
        ("mk4_bt_config", _bt_config_actions(by_id.get("mk4_bt_config") or {}), 240000),
        ("mk4_wifi_connect", _wifi_connect_actions(), 120000),
    ):
        if sid not in by_id:
            continue
        node = by_id[sid]
        node["actions"] = actions
        node["retries"] = 0
        node["retry_ask"] = True
        node["timeout_ms"] = timeout_ms
    return flow


def update_network_steps_database(db_path: str, script_id: int) -> dict[str, Any]:
    """对指定脚本仅原地更新网络相关三项（保留其它步骤、脚本名/型号/工站与版本历史）。"""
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
    transformed = patch_network_steps(raw_def)
    compiled = compile_for_db(db_path, transformed)
    db_path_obj = Path(db_path)
    backup = _backup_definition(db_path_obj, script_id, row["name"], row["version"], raw_def, "net-steps")
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET version = version + 1, definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    return {
        "script_id": script_id, "name": compiled["name"], "old_version": int(row["version"]),
        "new_version": int(row["version"]) + 1, "backup": backup,
    }


def compile_for_db(db_path: str, flow: dict) -> dict:
    """按 app.py 保存流程时相同的方式（带本库通讯项目录）编译校验。"""
    conn = sqlite3.connect(db_path)
    try:
        comm_types = {row[0]: row[1] or row[0] for row in conn.execute("SELECT name, protocol FROM protocol_configs")}
        comm_configs: dict[str, dict] = {}
        for name, raw in conn.execute("SELECT name, config_json FROM protocol_configs"):
            try:
                comm_configs[name] = json.loads(raw)
            except (TypeError, ValueError):
                comm_configs[name] = {}
    finally:
        conn.close()
    return compile_script(flow, comm_types, comm_configs)


def _backup_definition(db_path: Path, script_id: int, name: str, version: int, raw_def: dict, tag: str) -> str:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("-", "").replace(".", "")
    path = backup_dir / f"script{script_id}-v{version}-before-{tag}-{stamp}.json"
    path.write_text(json.dumps({
        "id": script_id, "name": name, "version": version,
        "backed_up_at": utc_now(), "definition": raw_def,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def update_database(db_path: str, script_id: int = SCRIPT_ID, led_local_path: str | None = None,
                    *, dry_run: bool = False) -> dict[str, Any]:
    """原地更新指定 scripts.id 的已有流程（保留其 uid/版本历史）。"""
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
    transformed = transform_flow(raw_def, led_local_path)
    compiled = compile_for_db(db_path, transformed)
    info: dict[str, Any] = {
        "mode": "in-place", "script_id": script_id, "name": compiled["name"],
        "old_version": row["version"], "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(compiled["steps"]), "dry_run": dry_run,
    }
    if dry_run:
        return info
    db_path_obj = Path(db_path)
    info["backup"] = _backup_definition(db_path_obj, script_id, row["name"], row["version"], raw_def, "update")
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


def upsert_target_database(db_path: str, source_id: int = SCRIPT_ID,
                           target_name: str = TARGET_FLOW_NAME,
                           led_local_path: str | None = None,
                           *, dry_run: bool = False) -> dict[str, Any]:
    """以 source_id 流程为底稿生成/更新独立的「目标名称」流程，原底稿不动（幂等按名称定位）。"""
    from testsystem.hubsync import master as hub_master

    db_path = str(Path(db_path).resolve())
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM scripts WHERE id = ?", (source_id,)).fetchone()
        target = conn.execute(
            "SELECT * FROM scripts WHERE name = ? AND deleted_at IS NULL ORDER BY id LIMIT 1", (target_name,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"数据库 {db_path} 中不存在底稿 scripts.id={source_id}")
    raw_def = json.loads(row["definition_json"])
    transformed = transform_flow(raw_def, led_local_path, target_name=target_name)
    compiled = compile_for_db(db_path, transformed)

    input_popups = sum(
        1 for s in transformed["steps"] for a in s["actions"]
        if a.get("type") == "input" and not a.get("optional_if_set")
    )
    m490_steps = [
        s["id"] for s in compiled["steps"]
        if any(
            a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("M490.")
            for a in s.get("actions", [])
        )
    ]
    info: dict[str, Any] = {
        "mode": "upsert-copy", "target_name": compiled["name"], "source_script_id": source_id,
        "old_target_version": target["version"] if target else None,
        "new_step_count": len(compiled["steps"]),
        "m490_tool_change_steps": m490_steps,
        "non_optional_input_count": input_popups,
        "dry_run": dry_run,
    }
    if dry_run:
        info["script_id"] = target["id"] if target else None
        return info

    db_path_obj = Path(db_path)
    db = Database(db_path)
    if target is not None:
        info["backup"] = _backup_definition(
            db_path_obj, int(target["id"]), target["name"], int(target["version"]),
            json.loads(target["definition_json"]), "copy-update",
        )
    with db.transaction() as connection:
        if target is None:
            now = utc_now()
            cursor = connection.execute(
                "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id("flow"), compiled["name"], compiled["product_model"],
                 str(compiled.get("station_code") or ""), json_dumps(compiled),
                 len(compiled.get("steps") or []), now, now),
            )
            script_id = int(cursor.lastrowid)
        else:
            script_id = int(target["id"])
            connection.execute(
                "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, "
                "enabled = 1, definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
                (compiled["name"], compiled["product_model"],
                 str(compiled.get("station_code") or target["station_code"] or ""),
                 json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
            )
        hub_master.enqueue_flow(connection, script_id)
    info["script_id"] = script_id
    info["new_version"] = (int(target["version"]) + 1) if target is not None else 1
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="生成/更新 Makera A1S 功能初测（副本）流程")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--source-id", type=int, default=SCRIPT_ID, help="底稿 scripts.id（默认 13）")
    parser.add_argument("--target-name", default=TARGET_FLOW_NAME, help=f"目标副本流程名（默认 {TARGET_FLOW_NAME}）")
    parser.add_argument("--in-place", action="store_true", help="不建副本，原地更新 --id 指定的流程")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="--in-place 时要原地更新的 scripts.id")
    parser.add_argument("--led-nc", default="", help="可选：本地 LED 疲劳 NC 路径（默认直接播 SD 卡已预置文件）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验不写库")
    args = parser.parse_args()

    if args.in_place:
        info = update_database(args.db, args.id, args.led_nc or None, dry_run=args.dry_run)
    else:
        info = upsert_target_database(args.db, args.source_id, args.target_name, args.led_nc or None, dry_run=args.dry_run)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
