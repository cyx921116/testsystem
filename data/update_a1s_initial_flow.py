# -*- coding: utf-8 -*-
"""更新《Makera A1S 功能初测》流程（src/data/testsystem.db scripts.id=13，幂等可重复执行）。

在原流程（含现场在流程编辑器里的修改）基础上只改目标测试项、原样保留其余测试项与步骤级配置：

1. 补齐「下发指令后等机器执行完再走下一步」：
   - 各装刀步骤（T0/T1/激光）在 M490.2 松刀后先 wait_for state=Idle 再弹窗装刀；M490.1 夹刀后
     等 Idle 并轮询刀号到位（替代单读一次 status）；mk2_tool_loose / mk2_tool_clamp 同样在松/夹刀后先等 Idle；
   - LED 自检 check_led 是 SimpleShell 命令，固件只置 THEKERNEL->checkled 标志、不回任何文本/ok，
     保持 send 仅发送但其后加 800ms 让固件主循环处理完，再弹窗；
   - 无线探针地址 M470 写入后加短延时，让异步地址帧在步末状态轮询里被消化，不带入下一项；
   - 集尘扩展输入取下滤芯验证后，增加「装回滤芯 + 等 ext_in 恢复基准值」；
   - 重置出厂 config_restore 后加短延时并等回 Idle 再 config_get；
   - 摄像头标定 VCalStart：先 G21 公制 + fresh status 查询 + 等 Idle（对应真机报错的
     "VCAL failed: fresh Idle metric status required"），下发后等到标定运动完成且回 Idle，
     再查 VCalStatus 并弹窗判定（不再拿 VCalStart 首行文本当标定完成）。
2. 加强无线探针配对并新增「已配对探针重新配对」步骤 mk2_wp_repair（紧随 mk2_wp_pair）：
   - 配对返回 SUCCESS 后先等 3s（探针绿灯慢闪提示、接收端退出配对分支恢复正常转发），
     回读接收端地址并断言有效；
   - 触发验证改成两段 confirm：先「按住探针再点继续」等 probe=1，再「松开探针点继续」等 probe=0，
     消除按一下太早松开导致 wait_for 漏采的竞争；
   - mk2_wp_repair 覆盖已配对过的探针（本机刚配对的或曾与其它机器配对的）重新长按进配对、M471 复配、
     前后地址回读对比、重配后按压/松开信号验证；
   - 探针电压项延长等待窗口并主动 get wp 查询一次，缓解 W: 电压上报滞后。
3. 激光测试（mk4_laser_mode / mk4_laser_visual）：
   - 进入激光测试模式后先把 M325 倍率归 100% 读出基准弱光功率，再按实测基准用 calc 计算 M325 S 值
     把实际功率输出调到 5%（固件测试态 PWM = laser_test_power × scale，本机基准 1% 时 M325 S500），
     并用 wait_for 验证 status.laser.power 落在 4.5~5.5%；
   - 退出时关闭激光测试、退出激光模式并把 M325 倍率恢复 100%，避免影响后续加工；
   - 激光测试最后一步 mk4_laser_visual 末尾先 M490.2 松开激光（timeout 120s）并等回 Idle、标记空刀 T-1，
     再弹人工确认窗提示取下激光模块（修正原先把「取激光」弹窗放在松刀之前、且末尾 wait_for 参数残缺的问题）。
   （mk4_laser_mode 紧挨着 mk4_laser_visual，若在这一步就拆激光，下一步目视无法做，故只复位刀号 T-1、保留激光模块。）
4. 灯条疲劳观测 mk2_led_fatigue：
   - 播放预置在 SD 卡 /sd/gcodes/ 上的新生成 led-fatigue-test-a1s.nc（G53 机械坐标微幅方环、主轴不转、持续 Run，
     真机实测连续 Run 通过；协议层 upload_file 已修为官方 0xB0 启动帧序列并预传好该文件）；
   - 2 分钟拆成 6×20s，每次采样状态断言仍在 Run；
   - 观测完先 send `abort` 并等回 Idle（60s 上限，覆盖固件队列排空期约 17s 的 Wait 状态）、send `check_led off`
     退出灯条检测模式（清 THEKERNEL->checkled），最后才弹窗录入异常次数并判定。

用法：
    python data/update_a1s_initial_flow.py                  # 更新 src/data/testsystem.db 中 id=13（先备份原定义）
    python data/update_a1s_initial_flow.py --dry-run        # 只编译校验并打印改动摘要，不写库
    python data/update_a1s_initial_flow.py --db <db路径> --id <脚本id>
"""
from __future__ import annotations

import argparse
import copy
import json
import os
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
from testsystem.utils import json_dumps, utc_now  # noqa: E402

SCRIPT_ID = 13
LED_NC_NAME = "led-fatigue-test-a1s.nc"
LED_NC_REMOTE = f"/sd/gcodes/{LED_NC_NAME}"
LED_NC_LOCAL_DEFAULT = ""  # 默认直接 play SD 卡预置文件（NC 已由协议层上传到 /sd/gcodes/led-fatigue-test-a1s.nc）
REPAIR_STEP_ID = "mk2_wp_repair"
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
        timeout_ms: int = 10000, poll_ms: int = 200, save_as: str) -> dict:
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


def _in(variable: str, message: str, lo: float = 0, hi: float = 1, **extra) -> dict:
    return {"type": "input", "variable": variable, "message": message, "min": lo, "max": hi, **extra}


def _judge(var: str, message: str) -> list[dict]:
    return [_in(var, message), _a(var, "equals", 1)]


def _sleep(ms: int) -> dict:
    return {"type": "sleep", "duration_ms": ms}


def _p(value: str, label: str) -> dict:
    return {"type": "print", "value": value, "label": label}


def _ready(sid: str, timeout_ms: int = 15000) -> list[dict]:
    tag = f"{sid}_ready"
    return [
        _exec("unlock"),
        _wf("state", "equals", "Idle", timeout_ms=timeout_ms, save_as=tag),
        _a(f"{tag}.state", "equals", "Idle", "进入本项前设备应处于 Idle：超时说明仍有 Alarm/急停/上盖/限位触发，请排查后重试"),
    ]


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


# ---------- 1. 装刀 / 松夹刀 ----------

TOOL_LOAD_SPECS = {
    "mk1_probe_install": (0, "装入有线探针 T0（点继续夹紧）"),
    "mk2_spindle_tool": (1, "装入测试刀具 T1（点继续夹紧）"),
    "mk4_laser_tool": (1, "装入激光模块并接线（点继续夹紧）"),
    "mk2_led_tool": (1, "装入测试刀具 T1（点继续夹紧）"),
}


def _tool_load_actions(sid: str, tool_no: int, load_msg: str) -> list[dict]:
    loose, clamp = f"{sid}_loose", f"{sid}_clamp"
    tool_tag = f"{sid}_tool"
    return [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        _raw("M490.2", timeout_ms=120000, save_as=loose, include_info=True),
        _p(_t(loose), "M490.2 松刀回显"),
        _a(_t(loose), "contains", "ok", "M490.2 松刀未应答 ok"),
        *_idle_pair(f"{sid}_loose_idle", 30000, "M490.2 松刀执行完成后应回到 Idle 再装刀"),
        _c(load_msg),
        _raw("M490.1", timeout_ms=120000, save_as=clamp, include_info=True),
        _p(_t(clamp), "M490.1 夹刀回显"),
        _a(_t(clamp), "contains", "ok", "M490.1 夹刀未应答 ok"),
        *_idle_pair(f"{sid}_clamp_idle", 30000, "M490.1 夹刀执行完成后应回到 Idle"),
        _exec("set_tool_number", {"tool": tool_no}),
        _wf("tool.number", "equals", tool_no, timeout_ms=5000, save_as=tool_tag),
        _a(f"{tool_tag}.tool.number", "equals", tool_no, f"夹刀后当前刀号应为 T{tool_no}"),
        *_end(sid),
    ]


def _tool_loose_actions() -> list[dict]:
    return [
        *_ready("mk2_tool_loose"),
        *_spindle_stopped("tool_loose_sp0"),
        _c("双手接住刀具，点继续松刀"),
        _raw("M490.2", timeout_ms=120000, save_as="clamp_out", include_info=True),
        _p(_t("clamp_out"), "M490.2 回显"),
        _a(_t("clamp_out"), "contains", "ok", "M490.2 松刀未应答 ok"),
        *_idle_pair("tool_loose_idle", 30000, "松刀动作执行完成并回到 Idle 后再判定"),
        *_judge("judge_clamp_loose", "松刀顺畅、刀具可取出？（1=是，0=否）"),
        *_end("mk2_tool_loose"),
    ]


def _tool_clamp_actions() -> list[dict]:
    return [
        *_ready("mk2_tool_clamp"),
        *_spindle_stopped("tool_clamp_sp0"),
        _c("插入带套环钨钢棒，点继续夹紧"),
        _raw("M490.1", timeout_ms=120000, save_as="clamp_in", include_info=True),
        _p(_t("clamp_in"), "M490.1 回显"),
        _a(_t("clamp_in"), "contains", "ok", "M490.1 夹刀未应答 ok"),
        _sleep(1000),
        *_idle_pair("tool_clamp_idle", 15000, "夹刀后设备应回到 Idle"),
        _exec("set_tool_number", {"tool": 1}),
        _wf("tool.number", "equals", 1, timeout_ms=5000, save_as="clamp_tool_chk"),
        _a("clamp_tool_chk.tool.number", "equals", 1, "夹紧后刀号应为 T1"),
        *_judge("judge_clamp_ok", "拉刀后手动拉不出、无异常撞击？（1=是，0=否）"),
        *_end("mk2_tool_clamp"),
    ]


# ---------- 2. 无线探针 ----------

def _probe_press_verify(prefix: str, save_t: str, save_r: str, *, target_label: str) -> list[dict]:
    return [
        _c(f"{target_label}：请按住探针针尖保持按压不动，再点「继续」（随后自动轮询读取触发信号）"),
        _wf("probe.probe", "equals", 1, source="diagnose", timeout_ms=30000, poll_ms=50, save_as=save_t),
        _a(_t(f"{save_t}.probe.probe"), "equals", 1,
           f"{target_label}后按压探针无信号：多半是配对未真正写入探针（附近两台机器同时配对会串扰），"
           "或按压后提前松开。点重测将重新执行"),
        _c(f"{target_label}后已检测到触发信号：请松开探针针尖，再点「继续」"),
        _wf("probe.probe", "equals", 0, source="diagnose", timeout_ms=15000, poll_ms=50, save_as=save_r),
        _a(_t(f"{save_r}.probe.probe"), "equals", 0, "探针松开后信号应回到 0"),
    ]


def _pair_base_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_pair"),
        _c("无线探针首次配对：请长按探针约 10 秒至绿灯快闪（进入配对模式）后点「继续」，随即下发 M471 "
           "开启约 30 秒配对窗口；附近其它机器请勿同时配对"),
        _exec("probe_pair", {}, "pair_result"),
        _a(_t("pair_result"), "contains", "SUCCESS",
           "配对未返回 SUCCESS：约 30 秒窗口内探针没有完成配对。确认探针已长按到绿灯快闪、附近没有另一台机器同时在配对，然后点重测"),
        _sleep(3000),
        *_idle_pair("wp_pair_after_idle", 15000, "配对完成并退出配对窗口后机器应保持 Idle"),
        _exec("probe_address", {"timeout_ms": 8000}, "wp_pair_addr"),
        _p(f"配对后接收端地址：{_t('wp_pair_addr.address')}（回读：{_t('wp_pair_addr.response')}）", "配对后探针地址回读"),
        _a(_t("wp_pair_addr.address"), "between", [1, 65535], "配对后接收端地址回读应在 1~65535"),
        *_probe_press_verify("wp", "dg_pair_t", "dg_pair_r", target_label="首次配对成功验证"),
        *_end("mk2_wp_pair"),
    ]


def _repair_step() -> dict:
    actions = [
        *_ready(REPAIR_STEP_ID),
        _exec("probe_address", {"timeout_ms": 8000}, "repair_addr_before"),
        _p(f"重配前接收端地址：{_t('repair_addr_before.address')}（{_t('repair_addr_before.response')}）", "重配前地址回读"),
        _c("【已配对过的探针配对】请用一支已经完成配对过的无线探针（可用刚配对成功的这支，或之前已与别的机器配对的探针）："
           "先长按探针约 10 秒重新进入配对模式（绿灯快闪，仅短按不会进配对），再点「继续」开始 30 秒配对窗口；"
           "附近其它机器请勿同时配对"),
        _exec("probe_pair", {}, "repair_pair_result"),
        _a(_t("repair_pair_result"), "contains", "SUCCESS",
           "已配对探针重配未返回 SUCCESS：确认探针已重新长按到绿灯快闪（而不是保持原配对工作状态短按）、"
           "30 秒窗口内未超时，且附近无其它机器同时配对后重测"),
        _sleep(3000),
        *_idle_pair("repair_after_idle", 15000, "重配完成并退出配对窗口后机器应保持 Idle"),
        _exec("probe_address", {"timeout_ms": 8000}, "repair_addr_after"),
        _p(f"重配前地址：{_t('repair_addr_before.address')} → 重配后地址：{_t('repair_addr_after.address')}"
           f"（回读：{_t('repair_addr_after.response')}）", "重配前后地址对比"),
        _a(_t("repair_addr_after.address"), "between", [1, 65535], "重配后接收端地址回读应在 1~65535"),
        *_probe_press_verify("repair", "dg_repair_t", "dg_repair_r", target_label="已配对探针重配验证"),
        *_end(REPAIR_STEP_ID),
    ]
    return {
        "type": "test",
        "id": REPAIR_STEP_ID,
        "name": "已配对探针重新配对（M471 复配）",
        "protocol": "carvera",
        "timeout_ms": 240000,
        "retries": 0,
        "on_fail": "stop",
        "actions": actions,
        "retry_ask": True,
    }


def _wp_address_with_settle(step: dict) -> list[dict]:
    actions = copy.deepcopy(step["actions"])
    end_idx = next(
        (i for i, a in enumerate(actions)
         if a.get("operation") == "wait_for" and a.get("save_as") == "mk2_wp_address_end"),
        len(actions),
    )
    has_settle = any(
        a.get("type") == "sleep" and a.get("duration_ms") == 800 for a in actions[:end_idx]
    )
    if not has_settle:
        actions.insert(end_idx, _sleep(800))
    return actions


def _wp_voltage_actions() -> list[dict]:
    return [
        *_ready("mk2_wp_voltage"),
        _c("探针放入充电座，点继续"),
        _exec("wp_change_power_on"),
        _wf("probe_charge", "equals", 1, source="diagnose", timeout_ms=8000, save_as="dg_wpchg_v"),
        _sleep(3000),
        _exec("probe_address", {"timeout_ms": 8000}, "wp_v_query"),
        _wf("probe_voltage", "between", [2.5, 4.5], timeout_ms=30000, poll_ms=500, save_as="st_wpchg"),
        _p(_t("st_wpchg.probe_voltage"), "探针电压（V）"),
        _a("st_wpchg.state", "equals", "Idle", "充电时应保持 Idle"),
        _a(_t("st_wpchg.probe_voltage"), "between", [2.5, 4.5],
           "探针电压应在 2.5~4.5V（W: 为探针最近上报值，探针休眠未上报时保持 0.0；可确认探针在充电座上再重测）"),
        _exec("wp_change_power_off"),
        _wf("probe_charge", "equals", 0, source="diagnose", timeout_ms=8000, save_as="dg_wpchg_v0"),
        *_end("mk2_wp_voltage"),
    ]


# ---------- 3. 激光模式 / 激光目视 / 松刀取激光 ----------

def _laser_actions(sid: str, *, visual: bool) -> list[dict]:
    scale_base, st = f"{sid}_scale_base", f"{sid}_st"
    pw_base, m325_s, pw5 = f"{sid}_pw_base", f"{sid}_m325_s", f"{sid}_pw5"
    t_off, scale_re, off = f"{sid}_t_off", f"{sid}_scale_restore", f"{sid}_off"
    actions = [
        *_ready(sid),
        _raw("M493.2T-1", timeout_ms=5000),
        _wf("tool.number", "equals", -1, timeout_ms=5000, save_as=f"{sid}_empty"),
        _a(f"{sid}_empty.tool.number", "equals", -1, "进入激光模式前应标记空刀 T-1"),
        _exec("laser_enter"),
        _exec("laser_test_enter"),
        _raw("M325 S100", timeout_ms=5000),
        _wf("laser.override", "equals", 100, timeout_ms=5000, save_as=scale_base),
        _wf("laser.test", "equals", 1, timeout_ms=5000, save_as=st),
        _a(f"{st}.state", "equals", "Idle", "激光弱光模式下应保持 Idle"),
        _a(_t(f"{st}.laser.test"), "equals", 1, "激光测试模式回显 test 应为 1"),
        _a(_t(f"{st}.laser.mode"), "equals", 1, "激光模式回显 mode 应为 1"),
        _wf("laser.power", "gt", 0, timeout_ms=5000, poll_ms=200, save_as=pw_base),
        _a(_t(f"{pw_base}.laser.power"), "between", [0.05, 100],
           "未读到有效激光弱光基准功率（>0 且 ≤100%）：请检查激光模块接线与测试模式是否开启"),
        {"type": "calc", "variable": m325_s, "expression": f"round(500 / max({_t(f'{pw_base}.laser.power')}, 0.1))"},
        _raw(f"M325 S{_t(m325_s)}", timeout_ms=5000, save_as=f"{sid}_m325_cmd"),
        _wf("laser.power", "between", [4.5, 5.5], timeout_ms=8000, poll_ms=200, save_as=pw5),
        _a(_t(f"{pw5}.laser.power"), "between", [4.5, 5.5],
           "激光功率输出应为 5%（允许 4.5~5.5%），请检查激光模块与 M325 功率倍率是否生效"),
        _a(_t(f"{pw5}.laser.test"), "equals", 1, "调功率过程中应保持激光测试模式 test=1"),
        _p(f"mode={_t(f'{pw5}.laser.mode')} test={_t(f'{pw5}.laser.test')} "
           f"power={_t(f'{pw5}.laser.power')}% scale={_t(f'{pw5}.laser.override')}%（基准弱光 "
           f"{_t(f'{pw_base}.laser.power')}%，M325 S{_t(m325_s)}）", "激光测试功率状态（目标 5%）"),
    ]
    if visual:
        actions += _judge("judge_laser_out", "激光以 5% 功率输出时弱光出光是否正常（光点清晰可见）？（1=是，0=否）")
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
        actions += [
            _raw("M493.2T-1", timeout_ms=5000),
            _wf("tool.number", "equals", -1, timeout_ms=5000, save_as=f"{sid}_after"),
            _a(f"{sid}_after.tool.number", "equals", -1, "退出激光模式后刀号应复位为 T-1（激光模块留给下一项目视继续用）"),
            *_end(sid),
        ]
        return actions

    loose = f"{sid}_loose"
    actions += [
        *_idle_pair(f"{sid}_pre_loose_idle", 15000, "激光测试完成后松开夹头前应处于 Idle"),
        _raw("M490.2", timeout_ms=120000, save_as=loose, include_info=True),
        _p(_t(loose), "松刀 M490.2 回显"),
        _a(_t(loose), "contains", "ok", "松刀 M490.2 未应答 ok，请检查气压与打刀机构后再取激光模块"),
        *_idle_pair(f"{sid}_loose_idle", 30000, "松刀指令执行完成并回到 Idle 后再人工取激光"),
        _exec("set_tool_number", {"tool": -1}),
        _wf("tool.number", "equals", -1, timeout_ms=5000, save_as=f"{sid}_empty_after"),
        _a(f"{sid}_empty_after.tool.number", "equals", -1, "激光模块松开后刀号应标记为空刀 T-1"),
        _c("激光测试已完成并松开夹头（M490.2）：请现在取下主轴上的激光模块、收好激光连线，"
           "确认主轴下方无异物后点击「继续」"),
        *_end(sid),
    ]
    return actions


# ---------- 4. 扩展输入 / 摄像头标定 / LED 灯条 / 出厂配置 ----------

def _ext_in_actions() -> list[dict]:
    base = "dg_ein_base"
    return [
        *_ready("mk2_ext_in"),
        _exec("diagnose", {}, base),
        _p(_t(f"{base}.misc.ext_in"), "扩展输入基准"),
        _c("取下滤芯，点继续测取下状态（本项内随后提示装回）"),
        _wf("misc.ext_in", "not_equals", _t(f"{base}.misc.ext_in"), source="diagnose",
            timeout_ms=30000, poll_ms=100, save_as="dg_ein"),
        _a(_t("dg_ein.misc.ext_in"), "not_equals", _t(f"{base}.misc.ext_in"), "取下滤芯后扩展输入应变化"),
        _p(f"{_t(f'{base}.misc.ext_in')}→{_t('dg_ein.misc.ext_in')}", "扩展输入变化"),
        _c("请装回集尘滤芯，点继续后自动确认扩展输入恢复基准值"),
        _wf("misc.ext_in", "equals", _t(f"{base}.misc.ext_in"), source="diagnose",
            timeout_ms=20000, poll_ms=200, save_as="dg_ein_restore"),
        _a(_t("dg_ein_restore.misc.ext_in"), "equals", _t(f"{base}.misc.ext_in"), "装回滤芯后扩展输入应恢复基准值"),
        *_end("mk2_ext_in"),
    ]


def _camera_calib_actions() -> list[dict]:
    return [
        *_ready("mk4_camera_calib"),
        _c("固定标定板在锚点 1，点继续"),
        _raw("G21", timeout_ms=10000),
        _exec("status", {}, "vcal_fresh_st"),
        *_idle_pair("vcal_pre_idle", 15000, "标定开始前设备应处于公制 Idle（fresh Idle metric status）"),
        _raw("VCalStart", timeout_ms=30000, save_as="vcal", include_info=True),
        _p(_t("vcal"), "VCalStart 启动回显"),
        _a(_t("vcal"), "not_contains", "failed",
           "VCalStart 启动失败（回显含 failed，例如 fresh Idle metric status required）：请确认已回零、公制 G21、设备 Idle 后重测"),
        _sleep(3000),
        _exec("wait_motion", {"timeout_ms": 240000, "settle_ms": 1000, "poll_ms": 300, "tolerance": 0.02},
              "vcal_motion"),
        *_idle_pair("vcal_done_idle", 60000, "VCalStart 标定运动结束后设备应回到 Idle"),
        _raw("VCalStatus", timeout_ms=15000, save_as="vcal_status"),
        _p(_t("vcal_status"), "VCalStatus 标定状态"),
        *_judge("judge_vcal",
                f"标定已执行并回 Idle（启动回显：{_t('vcal')}；状态查询：{_t('vcal_status')}）。"
                "请确认 MDI/屏幕标定结果为成功（VCAL succeeded），成功填 1、失败填 0"),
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
        _p("check_led 已下发并生效（RUN 期间灯条将保持全红用于疲劳观测）", "LED 自检"),
        *_judge("judge_led_check", "已下发 check_led 开启灯条检测模式：当前待机灯色/显示是否正常？（1=正常，0=异常）"),
        *_end("mk2_led_check"),
    ]


def _led_fatigue_actions(local_path: str | None = None) -> list[dict]:
    """LED 灯条疲劳观测 2 分钟步骤动作。

    播放 SD 卡已预置的 led-fatigue-test-a1s.nc（默认不带 local_path：已用修复后的 0xB0 上传协议
    把 NC 上传到设备 /sd/gcodes/，直接 play 立即可跑且不依赖服务端内存版本；显式传 local_path 时才每次先上传）。
    停止用 send abort + 等回 Idle（60s）：固件 abort 会等队列里积压运动段排空（期间 state=Wait，实测约 17s），
    用 raw abort 等终帧 10s 会抛超时错误打断清理。
    """
    play_params: dict[str, Any] = {"path": LED_NC_REMOTE, "timeout_ms": 30000}
    if local_path:
        play_params["local_path"] = local_path
        play_params["timeout_ms"] = 60000
    actions = [
        *_ready("mk2_led_fatigue"),
        # 本项内、play 前必须自己下发 check_led 点亮 RUN 红灯（不能只靠上一项 mk2_led_check，
        # 否则单项调试或前项未跑时 checkled 仍为 false，RUN 默认显示绿灯而非红灯）
        {"type": "send", "data": "check_led", "encoding": "text"},
        _sleep(800),
        _exec("play", play_params),
        _wf("state", "equals", "Run", timeout_ms=15000, save_as="led_run"),
        _a("led_run.state", "equals", "Run", "LED 疲劳文件应进入 Run 状态（未进入请确认已回零、SD 卡上存在该 NC 文件）"),
    ]
    for index in range(1, 7):
        tag = f"led_mon_{index}"
        actions += [
            _sleep(20000),
            _exec("status", {}, tag),
            _a(f"{tag}.state", "equals", "Run",
               f"第 {index} 次观测采样（约 {index * 20} 秒）时疲劳程序应仍在运行（Run），中途停机会导致灯色改变"),
        ]
    actions += [
        {"type": "send", "data": "abort", "encoding": "text"},
        _wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=500, save_as="led_end"),
        _a("led_end.state", "equals", "Idle",
           "停止 LED 疲劳文件并等待队列排空后应回 Idle（排空过程约 15~30 秒，期间显示 Wait 属正常）"),
        {"type": "send", "data": "check_led off", "encoding": "text"},
        _sleep(800),
        _in("meas_led_faults", "2 分钟观测灯条状态（运行中应一直亮红）的异常次数：死灯/闪烁/变色/灭灯 ≤2 合格", 0, 10, unit="次"),
        _a("meas_led_faults", "between", [0, 2], "LED 异常次数应 ≤2"),
        *_end("mk2_led_fatigue"),
    ]
    return actions


def _factory_defaults_actions() -> list[dict]:
    return [
        *_ready("mk4_factory_defaults"),
        _exec("config_default"),
        _exec("config_restore"),
        _sleep(1000),
        *_idle_pair("fd_after_restore_idle", 15000, "config_restore 配置恢复完成后设备应回 Idle 再回读参数"),
        _exec("config_get", {"key": "stop_on_cover_open"}, "fd_cfg"),
        _p(_t("fd_cfg"), "stop_on_cover_open 回读"),
        _a(_t("fd_cfg"), "exists", message="回读配置失败"),
        _a(_t("fd_cfg"), "regex", "(?i)^(true|false)$", "stop_on_cover_open 应为 true/false"),
        *_end("mk4_factory_defaults"),
    ]


# ---------- 汇总转换 ----------

def transform_flow(definition: dict, led_local_path: str | None = None) -> dict:
    """返回应用全部修改后的流程定义（深拷贝，不改动入参；幂等）。"""
    flow = copy.deepcopy(definition)
    steps = flow.get("steps") or []
    by_id = {s.get("id"): s for s in steps}
    required = {
        "mk1_probe_install", "mk2_spindle_tool", "mk4_laser_tool", "mk2_led_tool",
        "mk2_tool_loose", "mk2_tool_clamp", "mk2_wp_address", "mk2_wp_pair", "mk2_wp_voltage",
        "mk4_laser_mode", "mk4_laser_visual", "mk2_ext_in", "mk4_camera_calib",
        "mk2_led_check", "mk2_led_fatigue", "mk4_factory_defaults",
    }
    missing = sorted(required - set(by_id))
    if missing:
        raise ValueError(f"流程缺少预期的测试项 id，无法安全修改：{missing}")

    def patch(step_id: str, actions: list[dict], timeout_ms: int | None = None) -> None:
        by_id[step_id]["actions"] = actions
        if timeout_ms is not None:
            by_id[step_id]["timeout_ms"] = timeout_ms

    for step_id, (tool_no, msg) in TOOL_LOAD_SPECS.items():
        patch(step_id, _tool_load_actions(step_id, tool_no, msg), timeout_ms=300000)
    patch("mk2_tool_loose", _tool_loose_actions(), timeout_ms=300000)
    patch("mk2_tool_clamp", _tool_clamp_actions(), timeout_ms=300000)

    patch("mk2_wp_address", _wp_address_with_settle(by_id["mk2_wp_address"]))
    patch("mk2_wp_pair", _pair_base_actions(), timeout_ms=240000)
    patch("mk2_wp_voltage", _wp_voltage_actions(), timeout_ms=90000)

    # 幂等插入/替换已配对探针重配步骤：紧随 mk2_wp_pair（若已存在则原地更新其内容与位置）
    steps = [s for s in steps if s.get("id") != REPAIR_STEP_ID]
    pair_idx = next(i for i, s in enumerate(steps) if s.get("id") == "mk2_wp_pair")
    steps.insert(pair_idx + 1, _repair_step())
    flow["steps"] = steps
    by_id = {s.get("id"): s for s in steps}

    patch("mk4_laser_mode", _laser_actions("mk4_laser_mode", visual=False), timeout_ms=150000)
    patch("mk4_laser_visual", _laser_actions("mk4_laser_visual", visual=True), timeout_ms=240000)
    patch("mk2_ext_in", _ext_in_actions(), timeout_ms=90000)
    patch("mk4_camera_calib", _camera_calib_actions(), timeout_ms=420000)
    patch("mk2_led_check", _led_check_actions())
    patch("mk2_led_fatigue", _led_fatigue_actions(led_local_path if led_local_path else None), timeout_ms=360000)
    patch("mk4_factory_defaults", _factory_defaults_actions())
    return flow


def compile_for_db(db_path: str, flow: dict) -> dict:
    """按 app.py 保存流程时相同的方式（带本库通讯项目录）编译校验。"""
    import sqlite3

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


def update_database(db_path: str, script_id: int = SCRIPT_ID, led_local_path: str | None = None,
                    *, dry_run: bool = False) -> dict[str, Any]:
    import sqlite3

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

    result = {
        "script_id": script_id,
        "name": compiled["name"],
        "old_version": row["version"],
        "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(compiled["steps"]),
        "dry_run": dry_run,
    }
    if dry_run:
        result["compiled"] = compiled
        return result

    backup_dir = Path(db_path).parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("-", "").replace(".", "")
    backup_path = backup_dir / f"script{script_id}-v{row['version']}-before-update-{stamp}.json"
    backup_path.write_text(json.dumps({
        "id": row["id"], "name": row["name"], "version": row["version"],
        "backed_up_at": utc_now(), "definition": raw_def,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    result["backup"] = str(backup_path)

    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (
                compiled["name"], compiled["product_model"],
                str(compiled.get("station_code") or row["station_code"] or ""),
                json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id,
            ),
        )
        hub_master.enqueue_flow(connection, script_id)
    result["new_version"] = int(row["version"]) + 1
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="更新 Makera A1S 功能初测流程")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="scripts.id（默认 13）")
    parser.add_argument("--led-nc", default="", help="可选：本地 LED 疲劳 NC 路径（给定时 play 前自动上传；默认直接播 SD 卡已预置文件）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验不写库")
    args = parser.parse_args()

    info = update_database(args.db, args.id, args.led_nc, dry_run=args.dry_run)
    info.pop("compiled", None)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
