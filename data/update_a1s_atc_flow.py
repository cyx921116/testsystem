# -*- coding: utf-8 -*-
"""脚本 17「Makera A1S ATC机型功能初测」专项优化（基于库内最新定义局部补丁，保留页面其它改动与禁用项）。

覆盖四块：
1. 固件版本核验与在线升级：版本 != 0.0.13.0.0.9 时自动上传聚合升级包到 /sd/firmware.bin 并发 upgrade 在线刷写，
   容忍 ESP32 重启断线跨阶段等待，升级完成后再独立读 version 断言与 0.0.13.0.0.9 一致；已是目标版本直接过。
2. 信号检测一次动作自动判定（signal_check）：弹窗精简为一次「点继续后做一遍动作」，脚本在同一窗口内自动抓
   基线→稳定触发→复位，按触发保持时长、掉回抖动次数、总切换次数与最终复位判定传感器好坏；急停额外核对 H=13 并自动解锁。
3. 弹窗提示精简：所有启用的 confirm/input 主提示压成一句话操作指令，原长解释收进默认折叠的 detail 字段。
4. LED 疲劳：跑前本项内显式回零 + 上盖闭合检查 + 动态读取 anchor1_y/atc_y_limit_offset/soft_endstop.y_min 做坐标上限预检，
   play 带 local_path 强制上传本地无 Z 字纯 XY 安全 NC（修复 SD 旧文件/缺文件 P0 与加工 Y 区 H=10 报警），
   monitor_motion 全程盯 Alarm 精确报 H 码与原因、定时记进度，到点发 abort 停运动但保持 check_led 全红自检，
   待人工点完「是/否」后再下发 check_led off（中途失败/终止仍由 cleanup_actions 兜底关灯）。
5. 激光与集尘器：激光模块改人工装夹确认后标 T8888（不发 M490 自动松夹刀）；激光只进 M321.2+M323 激光测试模式
   回读 test=1 并目视，不发 M325 调 PWM 倍率，目视后 M324+M322 退出；集尘扩展输出 50%/100% 各保持 5s/6s 再关断，
   Auto 标志自测后退出；集尘扩展输入固定 baseline=0/active_value=1，弹窗诊断参数挂 monitor:ext_in。
6. 探针激光（有线 mk1_probe_laser_visual / 无线 mk2_wp_laser）：先关后判——观察弹窗点继续后立即发 M832 / M494.2，
   所有断言与 yes_no 人工目视判定都放在关闭之后；并配 cleanup_actions（M832 关供电 / M494.2 停补发）由执行器在
   终止、重测、失败、调试中止时也强制执行；无线提示明确 M494.2 只停补发、探针靠自身超时熄灭，不要求几秒内确认已熄灭。
7. 按页面调整后的步骤顺序对齐刀具链与判定（只改内容、不改页面顺序）：
   - 刀具链：固件升级 → 空夹头装钨钢棒 T1（M490.1 + 人工拉拔 yes_no）→ 转速前自动核验 T1/停转/非激光（零弹窗）→ 转速/异响/温度
     → 松 T1 取 T1（提示明确是钨钢棒 T1 而非 T0）→ 直接装 T0 夹紧（去掉紧跟的空松刀与重复 set_tool_number）
     → 有线探针信号/激光/风扇等（T0 保持装夹）→ 松 T0 换装激光模块（人工夹紧标 T8888，纠正旧版不松 T0 就让人取的错提示）
     → 激光模式/弱光目视（yes_no 在退出激光后判定，cleanup 兜底 M324/M322）→ 后续项 → LED 前松 T8888 装 T1 → LED 自检/疲劳判否
     → 收尾松 T1。全链去除连续重复的 set_tool_number；感官项（拉刀、异响、吹气、灯条自检、疲劳、激光目视）结果落 yes_no 判定。
"""
from __future__ import annotations

import copy
import importlib.util
import json
import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FW_TARGET_VERSION = "0.0.13.0.0.9"
FW_PKG_PATH = str((ROOT / "src" / "data" / "firmware" / "packages" / "firmware-v0.0.13.0.0.9.bin").resolve())
LED_NC_NAME = "led-fatigue-test-a1s.nc"
LED_NC_REMOTE = f"/sd/gcodes/{LED_NC_NAME}"
LED_NC_LOCAL = str((ROOT / "data" / "nc" / LED_NC_NAME).resolve())


def _base():
    spec = importlib.util.spec_from_file_location("upd_base_a1s", ROOT / "data" / "update_a1s_initial_flow.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


_b = _base()
_exec, _a, _p, _wf, _sleep, _t = _b._exec, _b._a, _b._p, _b._wf, _b._sleep, _b._t
_ready, _end = _b._ready, _b._end


def _confirm(message: str, detail: str = "") -> dict[str, Any]:
    action: dict[str, Any] = {"type": "confirm", "message": message}
    if detail.strip():
        action["detail"] = detail.strip()
    return action


def _signal_block(params: dict[str, Any], label: str, summary_label: str) -> list[dict[str, Any]]:
    act = _a("sig.ok", "truthy")
    act["message"] = f"{label}信号未通过检测：详见上方「{summary_label}」实测结论，可点重测本项"
    return [
        _exec("signal_check", {**params, "label": label}, "sig"),
        _p(_t("sig.summary"), summary_label),
        act,
    ]


def _fw_upgrade_actions(step_id: str) -> list[dict[str, Any]]:
    return [
        *_ready(step_id),
        _exec("version", {}, "fw_ver_before"),
        _p(f"当前固件版本：{_t('fw_ver_before')}；目标版本：{FW_TARGET_VERSION}", "固件版本比对"),
        _exec("firmware_upgrade", {
            "target_version": FW_TARGET_VERSION, "package_path": FW_PKG_PATH, "timeout_ms": 540000,
        }, "fw_up"),
        _p(_t("fw_up.summary"), "固件在线升级结果"),
        _a("fw_up.ok", "truthy", "固件在线升级未成功（原因见上方「固件在线升级结果」打印；可重测本项重试）"),
        _exec("version", {}, "fw_ver_after"),
        _p(_t("fw_ver_after"), "升级后版本回读"),
        _a(_t("fw_ver_after"), "equals", FW_TARGET_VERSION, "升级完成后固件版本与目标 0.0.13.0.0.9 不一致（详见上方版本回读）"),
        *_end(step_id),
    ]


def _signal_specs(step_id: str) -> tuple[list[dict[str, Any]], int] | None:
    """返回该信号项替换后的完整动作与步骤 timeout_ms；非目标信号项返回 None。"""
    table: dict[str, tuple[str, str, str, dict[str, Any], int]] = {
        "mk1_signal_cover": (
            "上盖", "点继续后请打开机器上盖再合上（一次做完，不用中途再点确认）。",
            "上盖信号（打开0→合上1）", {
                "path": "limits.cover", "baseline": 1, "active_value": 0,
                "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 200,
            }, 90000,
        ),
        "mk1_signal_probe": (
            "有线探针", "点继续后请轻按主轴上探针的针尖一次再松开（一次做完）。",
            "有线探针信号（触发1→松开0）", {
                "path": "probe.probe", "baseline": 0, "active_value": 1,
                "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 200,
            }, 90000,
        ),
        "mk1_signal_calib": (
            "对刀器", "点继续后请按压自动对刀器顶面一次再松开（一次做完，不用中途再点确认）。",
            "自动对刀器信号翻转", {
                "path": "probe.calib", "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150,
            }, 90000,
        ),
        "mk1_signal_estop": (
            "急停", "点继续后请按下急停按钮再旋起复位（脚本自动判定并解锁回空闲）。",
            "急停信号（按下1→复位0，H=13）", {
                "path": "estop", "baseline": 0, "active_value": 1,
                "timeout_ms": 35000, "poll_ms": 50, "hold_ms": 150,
                "check_halt": True, "expect_halt_reason": 13,
            }, 120000,
        ),
        "mk2_wp_wireless_signal": (
            "无线探针", "点继续后请按压无线探针针尖一次再松开（手持按也可以，一次做完）。",
            "无线探针信号（触发1→松开0）", {
                "path": "probe.probe", "baseline": 0, "active_value": 1,
                "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150,
            }, 90000,
        ),
        "mk2_ext_in": (
            "集尘扩展输入", "点继续后请触发集尘器反馈信号（取下集尘滤芯或拨动测试开关），再恢复原位。",
            "集尘扩展输入信号变化与恢复", {
                "path": "misc.ext_in", "baseline": 0, "active_value": 1,
                "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150,
            }, 90000,
        ),
    }
    if step_id not in table:
        return None
    label, prompt, sum_label, params, step_timeout = table[step_id]
    detail = (
        "【判定说明】点一次继续后脚本连续监测本信号：先确认起始基线稳定，再自动抓取稳定触发（持续保持达标、"
        "无频繁抖动掉回）与松开/装回后的复位，全程记录信号切换次数。中途不需要再点任何确认弹窗。"
    )
    if step_id == "mk1_signal_estop":
        detail += "急停按下时同时核对机器状态为 Alarm 且停机原因 H=13（防止把主按钮或其它开关误当急停），旋起复位后脚本自动下发 $X 解锁并确认回到 Idle。"
    elif step_id == "mk1_signal_calib":
        detail += "对刀器常开/常闭极性自适应：先读 600ms 未按压基线，再判信号翻转并保持、松开回到基线。"
    elif step_id == "mk1_signal_probe":
        detail += (
            "有线探针 T0 当前已夹紧在主轴上，请用手指轻顶针尖使其微动触发后松开（固定判据 0→1→0）；"
            "测试期间请勿触碰旁边的无线探针，以免共用探针信号输入线造成误触发。同时拦截：不触发、保持不住与粘连不复位。"
        )
    elif step_id == "mk2_wp_wireless_signal":
        detail += "同时拦截：不触发（断线/探针坏）、触发保持不住（触点抖动/行程不够）、松开后不复位（粘连/卡针）。"
    elif step_id == "mk2_ext_in":
        detail += "扩展输入（diagnose misc.ext_in）固定正常基线 0、触发值 1：若信号卡在 1 或极性反接，会在基线阶段直接判异常，不再自适应放行。"
    return ([*_ready(step_id), _confirm(prompt, detail), *_signal_block(params, label, sum_label), *_end(step_id)], step_timeout)


def _wp_pair_actions(sid: str = "mk2_wp_pair") -> list[dict[str, Any]]:
    """无线探针配对完整动作：消除旧提示「按住不松手」与「不用按住」互相矛盾，配对后自动信号判定 + 编号录入。"""
    pair_signal_params = {
        "path": "probe.probe", "baseline": 0, "active_value": 1, "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 200,
    }
    return [
        *_ready(sid),
        _confirm(
            "请长按无线探针至绿灯快闪后点【继续】开始配对（远离其它配对机器）。",
            "对齐 Makera Studio 的 Start Pairing 时序：先把无线探针拿到本机附近（远离其它正在配对或充电的机器），"
            "长按探针直到**绿灯快闪**（进入配对模式）后，点【继续】下发 M471 开启约 30 秒配对窗口。"
            "点完后可松手把探针放在接收器附近静候，脚本自动等配对结果并核对地址，无需一直按住针尖，结果出来后会再提示按压针尖验证。",
        ),
        _exec("probe_pair", {}, "pair_result"),
        _a(_t("pair_result"), "contains", "SUCCESS",
           "M471 窗口内未返回 SUCCESS：请确认探针已长按至绿灯快闪后再点【继续】、探针电量充足（可先充电 3~5 分钟）、"
           "附近没有其它机器或探针同时配对，然后点【重测】重新配对"),
        _sleep(3000),
        _wf("state", "equals", "Idle", timeout_ms=15000, save_as="wp_pair_after_idle"),
        _a("wp_pair_after_idle.state", "equals", "Idle", "配对完成并退出配对监听后机器应保持 Idle"),
        _exec("probe_address", {"timeout_ms": 8000}, "wp_pair_addr"),
        _p(f"配对后地址回读：{_t('wp_pair_addr.address')}（{_t('wp_pair_addr.response')}）", "配对后地址回读"),
        _a(_t("wp_pair_addr.address"), "between", [1, 65534], "配对后主板地址回读应在 1~65534"),
        _confirm(
            "配对成功。点【继续】后请按压一次无线探针针尖再松开（自动判触发与复位）。",
            "配对成功且地址回读正常后，本项自动做一次按压→松开监测：确认触发信号变为 1 并稳定保持，再确认松开后回到 0，"
            "无需中途再次点确认。若按压不触发，说明探针未学到地址或附近其它探针被抢配，可点重测重新配对。",
        ),
        *_signal_block(pair_signal_params, "无线探针", "配对后探针触发信号"),
        *_end(sid),
        {
            "type": "input", "variable": "wp_sn", "input_mode": "text", "label": "无线探针编号",
            "message": "请查看探针底部刻字编号并完整输入（含字母，如 WP10112601P03157）。",
            "detail": "【记录无线探针编号】配对与触发验证已通过。请查看无线探针底部外圈的激光刻字编号（如 WP10112601P03157），"
                      "完整输入字母和数字后点【提交并记录】，编号将自动写入本次测试报告并同步到 wp_id 变量",
        },
        {"type": "set", "variable": "wp_id", "value": "${wp_sn}"},
    ]


def _led_fatigue_actions(step_id: str) -> list[dict[str, Any]]:
    detail = (
        "【背景与保护说明】旧版 LED 疲劳 NC 第一条运动是 G53 G0 X-50 Y-120 Z-15：回零后机器在间隙位（Y≈-27，"
        "不在加工 Y 区内），A1S v0.0.13.0.0.9 固件对 ATC 机新增了「文件加工 Y 区」保护（要求加工 Y ≤ anchor1_y + atc_y_limit_offset，"
        "官方配置约 -66.47mm），未进入加工 Y 区就带 Z 变化会被拒绝并报 error，进而置停机原因 H=10（软限位）进 Alarm。\n"
        "【本次改进】①本项内部先显式回零（$H）并等回 Idle，不依赖前一项位置；②检查上盖已闭合（防止 Run 后开盖保护 H=11）；"
        "③读取本机 anchor1_y 与 atc_y_limit_offset 计算加工 Y 上限并断言 NC 坐标在其内、且高于软限位下限；"
        "④强制上传本地修正版 NC（全程不写 Z、首段纯 XY 进加工区、后续 X[-55,-50]/Y[-125,-120] 纯 XY 循环，不触限位也不改 Z），"
        "覆盖 SD 卡旧文件，同时避免 SD 缺文件报 Error:open file failed[P0]；⑤运行中每 1.5 秒查一次状态，一旦进 Alarm 立刻报出具体 H 停机码与含义，"
        "2 分钟跑满自动停止运动，但保持 check_led 全红自检直到您完成是/否判定。"
    )
    return [
        *_ready(step_id),
        _confirm(
            "点继续后自动回零并运行 2 分钟 LED 疲劳，请观察灯条有无灭段/闪烁（异常可终止）。",
            detail + "【结果判定】跑满自动停止运动后灯条仍保持全红自检，脚本弹出是/否按钮；您点选判定后才退出 check_led 自检，判定结果计入本项合格与否。",
        ),
        _exec("home", {"timeout_ms": 120000}),
        _exec("wait_motion", {"timeout_ms": 90000, "settle_ms": 500, "poll_ms": 100}, "led_ft_home"),
        _a("led_ft_home.state", "equals", "Idle", "LED 疲劳前回零结束后机器应回到 Idle（回零失败请先检查限位与急停）"),
        _exec("diagnose", {}, "led_ft_dg"),
        _a("led_ft_dg.limits.cover", "equals", 1, "疲劳运行前上盖必须闭合（cover=1），否则进入 Run 后开盖保护会触发 H=11 停机"),
        _exec("config_get", {"key": "coordinate.anchor1_y", "timeout_ms": 10000}, "cfg_ay"),
        _exec("config_get", {"key": "coordinate.atc_y_limit_offset", "timeout_ms": 10000}, "cfg_ayo"),
        _exec("config_get", {"key": "soft_endstop.y_min", "timeout_ms": 10000}, "cfg_ymin"),
        {"type": "calc", "variable": "mach_y_max", "expression": "${cfg_ay} + ${cfg_ayo}"},
        _p(f"本机加工 Y 上限 {_t('mach_y_max')} mm、Y 软限位下限 {_t('cfg_ymin')} mm；疲劳 NC 路径 Y 范围 -125~-120 mm", "疲劳坐标安全包络"),
        _a(-120, "lte", "${mach_y_max}", "疲劳 NC 最大 Y(-120) 超出本机加工 Y 上限：请检查 anchor1_y / atc_y_limit_offset 配置"),
        _a(-125, "gte", "${cfg_ymin}", "疲劳 NC 最小 Y(-125) 低于本机 Y 软限位下限：请检查 soft_endstop.y_min 配置"),
        {"type": "send", "data": "check_led", "encoding": "text"},
        _sleep(800),
        _exec("play", {"path": LED_NC_REMOTE, "local_path": LED_NC_LOCAL, "timeout_ms": 60000}),
        _exec("monitor_motion", {
            "duration_ms": 120000, "require_running": True, "start_timeout_ms": 10000,
            "poll_ms": 1500, "sample_every_ms": 20000, "stop_at_end": True, "exit_check_led": False,
            "stop_timeout_ms": 45000,
        }, "led_mon"),
        _p(_t("led_mon.summary"), "LED 疲劳运行结果"),
        _a("led_mon.ok", "truthy", "LED 疲劳运行未通过（具体停机码/原因见上方「LED 疲劳运行结果」实测打印，可点重测重跑）"),
        _b._yes_no(
            "judge_led_fatigue",
            "刚才 2 分钟疲劳运行期间灯条显示是否正常？",
            "机器已自动停止运动，灯条目前仍保持全红自检，点选后立即退出自检。运行期间灯条全程正常（无灭段、闪烁、卡死）请选【是】；有灭段/异常闪烁请选【否】，本项判不合格。",
        ),
        {"type": "send", "data": "check_led off", "encoding": "text"},
        _a("judge_led_fatigue", "equals", 1, "LED 疲劳运行灯条目视不合格（人工判定选为「否」）"),
        *_end(step_id),
    ]


def _laser_cleanup_ops() -> list[dict[str, Any]]:
    return [
        _exec("laser_test_exit", {"timeout_ms": 5000}),
        _exec("laser_exit", {"timeout_ms": 5000}),
    ]


def _spindle_tool_clamp_actions(sid: str = "mk2_tool_clamp") -> list[dict[str, Any]]:
    """空夹头装钨钢棒 T1（M490.1 + 刀号 T1 回读 + 人工拉拔 yes_no 判夹紧）。"""
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _confirm(
            "请确认夹头已空，装入钨钢棒 T1 托稳后点【继续】夹刀。",
            "前序固件版本核验已完成，主轴应为空夹头。若夹头内仍留有上次旧刀或旧探针，请先在机器上松刀取下再点继续；"
            "本项直接发 M490.1 夹紧并标记刀号 T1（不在夹头有旧件时强行二次夹紧）。",
        ),
        *_b._m490("M490.1", f"{sid}_clamp_in", "M490.1 夹刀"),
        *_b._set_tool_checked(1, f"{sid}_tool_chk"),
        _b._yes_no(
            "judge_tool_clamp",
            "请轻拉钨钢棒确认夹紧：是否拉不出且夹头无异响？",
            "M490.1 回显 ok 与刀号 T1 只是程序回读，机械夹紧必须人工核验。请轻拉一下钨钢棒：拉不出且无异响选【是】；"
            "拉得动、有松动或夹头异响选【否】（本项判失败，可在确认无危险后重测本项重新夹刀）。",
        ),
        _a("judge_tool_clamp", "equals", 1, "钨钢棒 T1 夹紧人工拉拔核验不合格（选为「否」）"),
        *_end(sid),
    ]


def _spindle_tool_prepare_actions(sid: str = "mk2_spindle_tool") -> list[dict[str, Any]]:
    """转速测试前纯自动状态核验（沿用 T1，不再重复写刀号、不加多余弹窗）。"""
    st = f"{sid}_st"
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _exec("status", {}, st),
        _a(f"{st}.tool.number", "equals", 1, "主轴转速测试前当前刀号应为 T1（沿用上一项夹紧的钨钢棒）"),
        _a(f"{st}.laser.mode", "equals", 0, "主轴转速测试前激光模式必须为 0（防止把 M3 当激光输出）"),
        _a(f"{st}.laser.test", "equals", 0, "主轴转速测试前激光测试位必须为 0"),
        _a(f"{st}.state", "equals", "Idle", "主轴转速测试前机器应保持 Idle"),
        _p(f"沿用主轴钨钢棒 T1：刀号={_t(f'{st}.tool.number')}，laser.mode={_t(f'{st}.laser.mode')}，转速={_t(f'{st}.spindle.current')} rpm；本项不换刀", "转速测试用刀核验"),
        *_end(sid),
    ]


def _spindle_sound_actions(sid: str = "mk2_spindle_sound") -> list[dict[str, Any]]:
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _exec("spindle_speed", {
            "rpm": 10000, "expected": [9000, 12000], "tolerance": 200, "samples": 3, "poll_ms": 500, "timeout_ms": 20000,
        }, "sp_sound"),
        _a(_t("sp_sound.rpm"), "between", [9000, 12000], "主轴异响测试前应先稳定在 10000 rpm（允许 9000~12000）"),
        _confirm(
            "主轴正 10000 转运行：请听声音并看接头，听完点【继续】先停主轴再判定。",
            "主轴正在 10000 转旋转：请站在安全距离听运转声音是否正常（有无尖锐啸叫、周期性撞击/摩擦声），并目视电源接头是否牢固无松动打火。"
            "切勿伸手触碰旋转刀具或接头。无论正常与否都请点【继续】让脚本先停主轴（M5）并等转速降到 ≤50 rpm，再在下一步选【是/否】判定。",
        ),
        _exec("spindle_off"),
        _wf("spindle.current", "lte", 50, timeout_ms=20000, save_as="sp_sound_stop"),
        _a(_t("sp_sound_stop.spindle.current"), "lte", 50, "停主轴后转速应降到 50 rpm 以下再结束判定"),
        _a(_t("sp_sound_stop.spindle.temp"), "between", [0, 70], "主轴温度应在正常范围 0~70℃"),
        _b._yes_no(
            "judge_spindle_sound",
            "刚才主轴 10000 转的声音与电源接头是否正常？",
            "主轴已停转。刚才声音正常且接头牢固无异常选【是】；有异常啸叫/异响或接头松动/发烫/异味选【否】，本项判不合格。",
        ),
        _a("judge_spindle_sound", "equals", 1, "主轴异响与接头人工检查不合格（选为「否」）"),
        *_end(sid),
    ]


def _tool_loose_t1_actions(sid: str = "mk2_tool_loose") -> list[dict[str, Any]]:
    """按新顺序松的是转速测试后的钨钢棒 T1（纠正旧提示误写成有线探针 T0）。"""
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _confirm(
            "请扶稳主轴上的钨钢棒 T1，点【继续】自动松刀取下（下一步改装 T0）。",
            "当前主轴上装的是前段转速测试用的钨钢棒 T1（不是有线探针）。松刀前请用手扶稳钨钢棒下端，防止松开后直接掉下磕碰台面；"
            "松开后下一弹窗再取下收好，随后换装有线探针 T0。",
        ),
        *_b._m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        *_b._set_tool_checked(-1, f"{sid}_empty"),
        _confirm(
            "请取下钨钢棒 T1 收好，确认夹头已空后点【继续】（下一项装 T0）。",
            "请把松开的钨钢棒 T1 从夹头中取下收好，确认主轴夹头内无遗留刀具、套环或杂物。下一项将直接夹紧有线探针 T0，不再空松刀头。",
        ),
        *_end(sid),
    ]


def _probe_t0_install_actions(sid: str = "mk1_probe_install") -> list[dict[str, Any]]:
    """紧接松 T1 之后直接装 T0（去掉重复 M490.2 空松刀与重复写刀号）。"""
    st = f"{sid}_st"
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _confirm(
            "请把有线探针 T0 插入主轴插到底并托稳，点【继续】夹紧（夹头已空）。",
            "上一项已松开并取下钨钢棒 T1，本项直接发 M490.1 夹紧有线探针 T0，不再重复空松刀。"
            "请确认夹头已空，把 T0 对准夹头插到底并用手指托稳本体后点继续。若单独调试运行本项且主轴仍有旧件，请先在机器上松刀取下再点继续。",
        ),
        *_b._m490("M490.1", f"{sid}_clamp", "M490.1 夹刀"),
        *_b._set_tool_checked(0, f"{sid}_tool"),
        _exec("tool_sensor_power_off", {"timeout_ms": 5000}),
        _exec("status", {}, st),
        _a(f"{st}.tool.number", "equals", 0, "装刀后当前刀号回读应为 T0（有线探针）"),
        _a(f"{st}.laser.mode", "equals", 0, "装刀后激光模式应保持 0"),
        _p("有线探针 T0 装夹完成：刀号已标 T0，探针供电保持关闭（后续供电/激光项单独开关）", "装刀核验"),
        *_end(sid),
    ]


# 未单独改结构步骤的 (step_id, type, ordinal) -> 精简一句话提示；原 message 全部收进 detail
SHORT_PROMPTS: dict[tuple[str, str, int], str] = {
    ("mk1_precheck", "confirm", 0): "请确认上盖已合上、急停旋钮已旋起、主轴周围无障碍物。",
    ("mk1_main_button", "confirm", 0): "请轻按一下面板主按钮约 0.5 秒就松开（切勿长按），脚本自动判定停机信号。",
    ("mk1_spindle_fan", "confirm", 0): "请把手放在主轴风扇出风口旁感受风力变化（点继续后自动跑约 15 秒）。",
    ("mk1_power_fan", "confirm", 0): "请站在电源箱或集尘出风口旁感受风力变化（点继续后自动跑约 15 秒）。",
    ("mk1_cabin_fan", "confirm", 0): "请站在机箱出风口旁感受机舱风扇风力变化（点继续后自动跑两档风力）。",
    ("mk2_wp_address", "input", 0): "自动分配异常时请手动输入探针地址（1~65534 的整数）。",
    ("mk2_wp_charge", "confirm", 0): "请把无线探针放到充电座线圈中心，拿起再放下一次唤醒后保持放在座上。",
    ("mk2_wp_voltage", "confirm", 0): "请把无线探针放在充电座上（或离座 20cm 内拿着），轻按针尖一次唤醒。",
    ("mk2_ext_out", "confirm", 0): "请将集尘器接到扩展输出接口并通电，点继续后自动测试 50%/100% 输出与关断。",
    ("mk4_air_echo", "confirm", 0): "请将出气嘴朝安全方向（勿对人或易吹飞物品），随后自动吹气 3 秒。",
    ("mk4_usb_charge", "confirm", 0): "请将 USB 充电线或负载插到机器后侧 USB 口，检查接口与充电接触。",
    ("mk4_machine_name", "confirm", 0): "请将机器整机断电 5 秒再重新开机，让新蓝牙名生效（仿真器直接点继续）。",
    ("mk4_wifi_connect", "confirm", 0): "请将电脑 WiFi 连接到机器热点 ${wifi_ap_name}，连好后点继续。",
    ("mk4_camera_calib", "confirm", 0): "请把摄像头标定板擦干净、平整固定在锚点 1 位置（无遮挡）。",
    ("mk4_finish_install", "confirm", 0): "请用手扶住主轴上的测试刀 T1（已是空刀则无需扶），准备自动松刀。",
    ("mk4_finish_install", "confirm", 1): "请取下主轴上的 T1 收好，按工艺拆 5 轴驱动、装回钣金并重新上电。",
    ("mk4_finish_home", "confirm", 0): "请确认刀具已取下、钣金已装好且工作区无人手，准备自动归零。",
}


def _laser_install_actions(sid: str) -> list[dict[str, Any]]:
    """换装激光模块：先扶稳 T0 并 M490.2 松掉前序夹着的有线探针 T0，再人工装夹激光模块并标 T8888。

    激光模块本身仍按约定人工夹紧（不发 M490.1 自动夹，避免夹刀电机反馈超时阻断激光测试）；
    但前序 T0 是由 M490.1 夹紧的，必须先发 M490.2 松刀并标 T-1，不能让人直接手拔夹紧的 T0。
    """
    st = f"{sid}_st"
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _confirm(
            "请扶稳主轴上的有线探针 T0，点【继续】自动松刀取下 T0。",
            "有线探针 T0 在前面装刀项由 M490.1 夹紧后一直留在主轴上，直接手拔会损坏探针或夹头。本项先自动发 M490.2 松刀；"
            "请点继续前用手扶稳 T0 本体，松开后在下一弹窗取下收好。",
        ),
        *_b._m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        *_b._set_tool_checked(-1, f"{sid}_empty"),
        _confirm(
            "请取下 T0 收好，装入激光模块夹紧并接好线后点【继续】标 T8888。",
            "请先取下松开的 T0 收好、确认夹头已空；再把激光模块装入主轴夹头、接好连线并**手动夹紧固定**（托住轻晃确认不松动）。"
            "按约定激光模块不自动发 M490.1 夹刀；点【继续】后脚本标记刀号 T8888 并核验刀号与激光模式为 0。",
        ),
        *_b._set_tool_checked(8888, f"{sid}_tool"),
        _exec("status", {}, st),
        _a(f"{st}.laser.mode", "equals", 0, "装激光模块后未开激光前 laser.mode 应为 0"),
        _p("激光模块已装夹并标记刀号 T8888（人工夹紧确认由前序弹窗完成）", "激光模块装刀核验"),
        *_end(sid),
    ]


def _laser_mode_only_prefix(sid: str) -> list[dict[str, Any]]:
    """只进激光模式+激光测试模式（M321.2 + M323），不改 M325 PWM 倍率。"""
    st = f"{sid}_st"
    return [
        *_ready(sid),
        *_b._set_tool_checked(8888, f"{sid}_tool_pre"),
        _exec("laser_enter"),
        _exec("laser_test_enter"),
        _wf("laser.test", "equals", 1, timeout_ms=5000, save_as=st),
        _a(f"{st}.state", "equals", "Idle", "激光测试模式下应保持 Idle"),
        _a(_t(f"{st}.laser.test"), "equals", 1, "激光测试模式回读 test 应为 1"),
        _a(_t(f"{st}.laser.mode"), "equals", 1, "激光模式回读 mode 应为 1"),
        _a(_t(f"{st}.laser.power"), "gt", 0, "激光测试模式弱光功率回读应大于 0（确认有测试输出）"),
        _p(f"mode={_t(f'{st}.laser.mode')} test={_t(f'{st}.laser.test')} power={_t(f'{st}.laser.power')}%", "激光测试模式回读"),
    ]


def _laser_mode_only_exit(sid: str) -> list[dict[str, Any]]:
    t_off, off = f"{sid}_t_off", f"{sid}_off"
    return [
        _exec("laser_test_exit"),
        _wf("laser.test", "equals", 0, timeout_ms=5000, save_as=t_off),
        _a(_t(f"{t_off}.laser.test"), "equals", 0, "退出激光测试模式后 test 应为 0"),
        _exec("laser_exit"),
        _wf("laser.mode", "equals", 0, timeout_ms=5000, save_as=off),
        _a(_t(f"{off}.laser.mode"), "equals", 0, "退出激光模式后 mode 应为 0"),
    ]


def _laser_mode_only_suffix(sid: str) -> list[dict[str, Any]]:
    """退出激光测试模式（M324）与激光模式（M322）并核验，不动刀号。"""
    return [*_laser_mode_only_exit(sid), *_end(sid)]


def _laser_mode_actions(sid: str) -> list[dict[str, Any]]:
    return [*_laser_mode_only_prefix(sid), *_laser_mode_only_suffix(sid)]


def _laser_visual_actions(sid: str) -> list[dict[str, Any]]:
    """先退出激光测试模式与激光模式并核验 test=0/mode=0，再让人工选是/否判光点是否合格。"""
    return [
        *_laser_mode_only_prefix(sid),
        _confirm(
            "激光弱光测试已开启，请确认光点清晰、位置正常后点【继续】先退出激光。",
            "当前进入激光测试模式（M321.2 + M323）按默认弱光输出并核验了功率>0，不发送 M325 调功率。"
            "无论光点正常与否都请点【继续】：脚本先执行 M324 退出测试模式、M322 退出激光模式并核验回读为 0，然后在下一步让您选【是/否】判定；"
            "这样即使选【否】判失败，激光也已经关闭。",
        ),
        *_laser_mode_only_exit(sid),
        _b._yes_no(
            "judge_laser_visual",
            "刚才弱光激光的光点是否清晰可见、位置正常？",
            "激光模式与测试模式已退出（回读 test=0、mode=0）。刚才光点清晰可见且位置正常请选【是】；不亮、极暗看不清或位置异常请选【否】判不合格。",
        ),
        _a("judge_laser_visual", "equals", 1, "激光弱光目视不合格（人工判定选为「否」，激光已退出）"),
        *_end(sid),
    ]


def _led_tool_actions(sid: str = "mk2_led_tool") -> list[dict[str, Any]]:
    """LED 疲劳前松掉激光模块（T8888）并装钨钢棒 T1（纠正旧提示「主轴当前是空刀」与实际 M490.2 松刀矛盾）。"""
    st = f"{sid}_st"
    return [
        *_ready(sid),
        *_b._spindle_stopped(f"{sid}_sp0"),
        _confirm(
            "请扶稳主轴上的激光模块并扶好连线，点【继续】松刀取下（换 T1 跑疲劳）。",
            "前面激光测试后主轴上仍是激光模块 T8888，本项先自动发 M490.2 松刀。请用手托稳激光模块并扶住电源线，"
            "防止松开后掉落或拉扯线材；松开后下一弹窗再取下并换装钨钢棒 T1。",
        ),
        *_b._m490("M490.2", f"{sid}_loose", "M490.2 松刀"),
        *_b._set_tool_checked(-1, f"{sid}_empty"),
        _confirm(
            "请取下激光模块收好线，装入钨钢棒 T1 托稳后点【继续】夹刀。",
            "请先取下松开的激光模块收好并收好电源连线，确认夹头已空；再把带套环钨钢棒 T1 插入主轴夹头插到底并用手托稳，"
            "确认主轴微动区无遮挡后点【继续】，脚本自动 M490.1 夹紧并标记刀号 T1。",
        ),
        *_b._m490("M490.1", f"{sid}_clamp", "M490.1 夹刀"),
        *_b._set_tool_checked(1, f"{sid}_t1"),
        _exec("status", {}, st),
        _a(f"{st}.laser.mode", "equals", 0, "LED 疲劳装刀后 laser.mode 必须为 0（激光模式已退出）"),
        _a(f"{st}.laser.test", "equals", 0, "LED 疲劳装刀后 laser.test 必须为 0（激光测试已关闭）"),
        _a(f"{st}.tool.number", "equals", 1, "LED 疲劳测试前当前刀号应为 T1（不得为空刀或激光刀号）"),
        *_end(sid),
    ]


def _led_check_actions(sid: str = "mk2_led_check") -> list[dict[str, Any]]:
    led_off_send = {"type": "send", "data": "check_led off", "encoding": "text"}
    return [
        *_ready(sid),
        _exec("home", {}),
        _exec("wait_motion", {"timeout_ms": 90000, "settle_ms": 500, "poll_ms": 50}, "led_home_home"),
        _a("led_home_home.state", "equals", "Idle", "灯条自检前自动回零结束后应回到 Idle"),
        {"type": "send", "data": "check_led", "encoding": "text"},
        _sleep(800),
        _b._yes_no(
            "judge_led_check",
            "灯条自检下各段是否全部点亮、显示正常？",
            "已自动回零并下发 check_led 进入灯条自检模式，请观察灯条各段是否全部点亮、颜色与段码显示正常。"
            "全部正常选【是】，有灭段/缺段/乱显选【否】。选完后脚本会先自动发 check_led off 退出自检，再判定本项合格与否。",
        ),
        led_off_send,
        _a("judge_led_check", "equals", 1, "LED 灯条自检目视不合格（人工判定选为「否」，已退出自检）"),
        *_end(sid),
    ]


def _air_visual_actions(sid: str = "mk4_air_visual") -> list[dict[str, Any]]:
    """吹气气路检查：先关阀核验 air=0，再让人工选是否通畅无漏气（失败时阀已关）。"""
    return [
        *_ready(sid),
        _confirm(
            "请接好出气嘴气路并确认接头插紧，点【继续】自动打开吹气。",
            "请将出气嘴对准安全方向（勿对人或易吹飞物），接好气路并确认接头插紧后点【继续】；脚本开 M7 并等回读 air=1。",
        ),
        _exec("air_blow_on"),
        _wf("air", "equals", 1, source="diagnose", timeout_ms=5000, save_as="dg_air_v"),
        _confirm(
            "吹气已开启，请检查气路畅通与漏气，检查后点【继续】先关吹气。",
            "吹气已开启且回读 air=1。请确认出气口气流是否正常、各接头处有无明显漏气声。无论是否正常都请点【继续】先关吹气（M9）再判结果。",
        ),
        _exec("air_blow_off"),
        _wf("air", "equals", 0, source="diagnose", timeout_ms=5000, save_as="dg_air_v0"),
        _a(_t("dg_air_v.air"), "equals", 1, "开启吹气后诊断 air 应为 1"),
        _a(_t("dg_air_v0.air"), "equals", 0, "关闭吹气后诊断 air 应为 0"),
        _p(f"吹气开关回读 {_t('dg_air_v.air')}→{_t('dg_air_v0.air')}", "吹气开关核验"),
        _b._yes_no(
            "judge_air_visual",
            "刚才吹气时气路是否畅通、接头处无明显漏气？",
            "吹气阀已关闭（air=0）。刚才气流正常且接头无明显漏气请选【是】；无气、气流很小或接头明显漏气请选【否】判不合格。",
        ),
        _a("judge_air_visual", "equals", 1, "吹气气路人工检查不合格（选为「否」，吹气阀已关）"),
        *_end(sid),
    ]


def _ensure_temp_print(step: dict[str, Any]) -> None:
    """给温度检查步骤补实测数值打印（只留回读范围断言不记录读数，报告看不到具体温度）。"""
    table = {
        "mk1_spindle_temp": ("st_temp.spindle.temp", "主轴温度（旋转前基准，℃）"),
        "mk2_spindle_temp": ("st_stemp.spindle.temp", "主轴温度（旋转后，℃）"),
        "mk1_cabinet_temp": ("st_cabtmp.spindle.cabinet_temp", "电控箱/电源温度（℃）"),
    }
    sid = str(step.get("id") or "")
    if sid not in table:
        return
    path, label = table[sid]
    actions = step.get("actions") or []
    if any(a.get("type") == "print" and a.get("label") == label for a in actions):
        return
    insert_at = next(
        (i for i in range(len(actions) - 1, -1, -1)
         if actions[i].get("type") == "execute" and actions[i].get("operation") == "wait_for"),
        len(actions),
    )
    actions.insert(insert_at, _p(f"{_t(path)} ℃（范围断言见上方）", label))
    step["actions"] = actions


def _dedupe_tool_set(step: dict[str, Any]) -> None:
    """去掉连续重复的 set_tool_number（同刀号连写两次无意义，早期构建器叠加导致）。"""
    out: list[dict[str, Any]] = []
    for a in step.get("actions") or []:
        if (
            out and a.get("type") == "execute" and a.get("operation") == "set_tool_number"
            and out[-1].get("type") == "execute" and out[-1].get("operation") == "set_tool_number"
            and a.get("params") == out[-1].get("params")
        ):
            continue
        out.append(a)
    step["actions"] = out


def _ext_out_actions() -> list[dict[str, Any]]:
    """集尘器扩展输出：50%/100% 保持足够时长让外接集尘器真正启动，再关断并测 Auto 标志。"""
    return [
        *_ready("mk2_ext_out"),
        _confirm(
            "请将集尘器接到扩展输出接口并通电，点继续后自动测试 50%/100% 输出与关断。",
            "脚本按 50% 保持 5 秒 → 100% 保持 6 秒 → 关闭（停 2 秒）运行并回读扩展输出开关与档位，"
            "最后自测 Auto 模式标志并自动退出 Auto（主轴转动才会触发 Auto 联动输出）。",
        ),
        _p("第 1 段：扩展输出 50% 保持 5 秒，请听/看集尘器是否启动", "集尘输出 50%"),
        _exec("ext_out_on", {"percent": 50}),
        _wf("misc.ext_out", "equals", 1, source="diagnose", timeout_ms=8000, poll_ms=100, save_as="dg_eo50_sw"),
        _wf("misc.ext_out_level", "equals", 50, source="diagnose", timeout_ms=8000, poll_ms=100, save_as="dg_eo50"),
        _a(_t("dg_eo50_sw.misc.ext_out"), "equals", 1, "50% 输出时扩展输出开关回读应为 1"),
        _a(_t("dg_eo50.misc.ext_out_level"), "equals", 50, "M851 S50 后扩展输出档位应为 50"),
        _sleep(5000),
        _p("第 2 段：扩展输出 100% 保持 6 秒，请感受吸力增强", "集尘输出 100%"),
        _exec("ext_out_on", {"percent": 100}),
        _wf("misc.ext_out_level", "equals", 100, source="diagnose", timeout_ms=8000, poll_ms=100, save_as="dg_eo100"),
        _a(_t("dg_eo100.misc.ext_out_level"), "equals", 100, "M851 S100 后扩展输出档位应为 100"),
        _a(_t("dg_eo100.misc.ext_out"), "equals", 1, "100% 输出时扩展输出开关回读应为 1"),
        _sleep(6000),
        _exec("ext_out_off"),
        _wf("misc.ext_out", "equals", 0, source="diagnose", timeout_ms=8000, poll_ms=100, save_as="dg_eo0"),
        _a(_t("dg_eo0.misc.ext_out"), "equals", 0, "M852 关外部输出后开关回读应为 0"),
        _sleep(2000),
        _exec("set_aux_mode", {"feature": "extout", "enabled": True}),
        _wf("spindle.dust_on", "equals", 1, timeout_ms=8000, save_as="st_ext_auto1"),
        _a(_t("st_ext_auto1.spindle.dust_on"), "equals", 1, "下发 M331.0 进入集尘/外部输出自动模式后 Auto 标志应为 1"),
        _exec("set_aux_mode", {"feature": "extout", "enabled": False}),
        _wf("spindle.dust_on", "equals", 0, timeout_ms=8000, save_as="st_ext_auto0"),
        _a(_t("st_ext_auto0.spindle.dust_on"), "equals", 0, "下发 M332.0 退出自动模式后 Auto 标志应为 0"),
        _exec("ext_out_off"),
        _wf("misc.ext_out", "equals", 0, source="diagnose", timeout_ms=8000, poll_ms=100, save_as="dg_eo_final"),
        _a(_t("dg_eo_final.misc.ext_out"), "equals", 0, "收尾扩展输出应保持关闭"),
        _p(
            f"档位回读 50%={_t('dg_eo50.misc.ext_out_level')}（保持 5s）→ "
            f"100%={_t('dg_eo100.misc.ext_out_level')}（保持 6s）→ 关={_t('dg_eo0.misc.ext_out')}；"
            f"Auto 标志 {_t('st_ext_auto1.spindle.dust_on')}→{_t('st_ext_auto0.spindle.dust_on')} 已退出",
            "集尘扩展输出测试结论",
        ),
        *_end("mk2_ext_out"),
    ]


def patch_atc_flow(definition: dict[str, Any]) -> dict[str, Any]:
    flow = copy.deepcopy(definition)
    steps = flow.get("steps") or []
    for step in steps:
        sid = str(step.get("id") or "")
        if step.get("disabled"):
            continue
        if sid == "mk1_fw_upgrade":
            step["name"] = "固件版本核验与在线升级（0.0.13.0.0.9）"
            step["actions"] = _fw_upgrade_actions(sid)
            step["timeout_ms"] = 600000
            continue
        sig_spec = _signal_specs(sid)
        if sig_spec is not None:
            step["actions"], step["timeout_ms"] = sig_spec
            if sid == "mk2_ext_in":
                step["diagnostic_params"] = ["monitor:ext_in"]
            continue
        if sid == "mk2_ext_out":
            step["actions"] = _ext_out_actions()
            step["timeout_ms"] = 120000
            continue
        if sid == "mk4_laser_tool":
            step["name"] = "安装激光模块 T8888"
            step["actions"] = _laser_install_actions(sid)
            step["timeout_ms"] = 300000
            continue
        if sid == "mk4_laser_mode":
            step["name"] = "激光测试模式（进出检查）"
            step["actions"] = _laser_mode_actions(sid)
            step["timeout_ms"] = 120000
            step["cleanup_actions"] = _laser_cleanup_ops()
            continue
        if sid == "mk4_laser_visual":
            step["name"] = "激光弱光目视"
            step["actions"] = _laser_visual_actions(sid)
            step["timeout_ms"] = 240000
            step["cleanup_actions"] = _laser_cleanup_ops()
            continue
        if sid == "mk2_led_fatigue":
            step["actions"] = _led_fatigue_actions(sid)
            step["timeout_ms"] = 300000
            step["cleanup_actions"] = [
                {"type": "send", "data": "abort", "encoding": "text"},
                {"type": "send", "data": "check_led off", "encoding": "text"},
            ]
            continue
        if sid in ("mk1_probe_laser_visual", "mk2_wp_laser"):
            if sid == "mk1_probe_laser_visual":
                step["actions"] = _b._probe_laser_visual_actions(sid)
                step["cleanup_actions"] = _b._wired_laser_cleanup_actions()
            else:
                step["actions"] = _b._wp_laser_actions(sid)
                step["cleanup_actions"] = _b._wp_laser_cleanup_actions()
            continue
        if sid == "mk2_tool_clamp":
            step["name"] = "主轴夹刀：钨钢棒 T1"
            step["actions"] = _spindle_tool_clamp_actions(sid)
            step["timeout_ms"] = 300000
            step.pop("cleanup_actions", None)
            continue
        if sid == "mk2_spindle_tool":
            step["name"] = "主轴转速准备核验（沿用 T1 免换刀）"
            step["actions"] = _spindle_tool_prepare_actions(sid)
            step["timeout_ms"] = 90000
            step.pop("cleanup_actions", None)
            continue
        if sid == "mk2_spindle_sound":
            step["actions"] = _spindle_sound_actions(sid)
            step["timeout_ms"] = 120000
            step["cleanup_actions"] = [_exec("spindle_off", {"timeout_ms": 5000})]
            continue
        if sid == "mk2_tool_loose":
            step["name"] = "主轴松刀：取下钨钢棒 T1"
            step["actions"] = _tool_loose_t1_actions(sid)
            step["timeout_ms"] = 300000
            step.pop("cleanup_actions", None)
            continue
        if sid == "mk1_probe_install":
            step["actions"] = _probe_t0_install_actions(sid)
            step["timeout_ms"] = 300000
            step.pop("cleanup_actions", None)
            continue
        if sid == "mk2_led_tool":
            step["name"] = "换装疲劳刀具：松激光模块装 T1"
            step["actions"] = _led_tool_actions(sid)
            step["timeout_ms"] = 300000
            step.pop("cleanup_actions", None)
            continue
        if sid == "mk2_led_check":
            step["actions"] = _led_check_actions(sid)
            step["timeout_ms"] = 120000
            step["cleanup_actions"] = [{"type": "send", "data": "check_led off", "encoding": "text"}]
            continue
        if sid == "mk4_air_visual":
            step["actions"] = _air_visual_actions(sid)
            step["timeout_ms"] = 60000
            step["cleanup_actions"] = [_exec("air_blow_off", {"timeout_ms": 5000})]
            continue
        if sid == "mk4_air_echo":
            step["cleanup_actions"] = [_exec("air_blow_off", {"timeout_ms": 5000})]
            continue
        if sid == "mk1_probe_laser_power":
            step["cleanup_actions"] = [_exec("tool_sensor_power_off", {"timeout_ms": 5000})]
            continue
        if sid == "mk2_wp_pair":
            step["actions"] = _wp_pair_actions(sid)
            continue

    for step in steps:
        if step.get("disabled"):
            continue
        # 主轴各转速档步骤若有历史弹窗参数保持原样，只做刀号去重与温度实测留痕
        _dedupe_tool_set(step)
        _ensure_temp_print(step)
        ordinals: dict[str, int] = {}
        for action in step.get("actions") or []:
            kind = action.get("type")
            if kind not in ("confirm", "input"):
                continue
            ord_n = ordinals.get(kind, 0)
            ordinals[kind] = ord_n + 1
            if action.get("detail") and len(str(action.get("message") or "")) <= 65:
                continue
            key = (str(step.get("id") or ""), str(kind), ord_n)
            orig = str(action.get("message") or "")
            short = SHORT_PROMPTS.get(key)
            if not short:
                head, sep, tail = orig.partition("：")
                short = tail.strip() if sep and tail.strip().startswith("请") else orig.split("。")[0].strip()
                short = short[:70]
            action["message"] = short
            if orig.strip() and orig.strip() != short:
                prev_detail = str(action.get("detail") or "").strip()
                action["detail"] = prev_detail or orig.strip()
    return flow


def update_atc_database(db_path: str, script_id: int = 17, *, dry_run: bool = False) -> dict[str, Any]:
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master
    from testsystem.utils import json_dumps, utc_now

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
    transformed = patch_atc_flow(raw_def)
    compiled = _b.compile_for_db(db_path, transformed)
    info: dict[str, Any] = {
        "script_id": script_id, "name": compiled["name"], "old_version": int(row["version"]),
        "new_version": int(row["version"]) + 1, "step_count": len(compiled.get("steps") or []), "dry_run": dry_run,
    }
    if dry_run:
        return info
    db_path_obj = Path(db_path)
    info["backup"] = _b._backup_definition(
        db_path_obj, script_id, row["name"], row["version"], raw_def, "atc-fw-signal-led-prompts",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    return info
