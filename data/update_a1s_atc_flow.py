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
   monitor_motion 全程盯 Alarm 精确报 H 码与原因、定时记进度，到点自动 abort 并退出 check_led。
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
    return [
        _exec("signal_check", params, "sig"),
        _p(_t("sig.summary"), summary_label),
        _a("sig.ok", "truthy", f"{label}信号未通过检测：详见上方「{summary_label}」实测结论，可点重测本项"),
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
            "有线探针", "点继续后请按压有线探针针尖一次再松开（一次做完，不用中途再点确认）。",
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
            "扩展输入", "点继续后请取下集尘滤芯触发开关，再装回原位（一次做完）。",
            "集尘扩展输入信号变化与恢复", {
                "path": "misc.ext_in", "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 150,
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
    elif step_id in ("mk1_signal_probe", "mk2_wp_wireless_signal"):
        detail += "同时拦截：不触发（断线/探针坏）、触发保持不住（触点抖动/行程不够）、松开后不复位（粘连/卡针）。"
    return ([*_ready(step_id), _confirm(prompt, detail), *_signal_block(params, label, sum_label), *_end(step_id)], step_timeout)


def _merge_pair_signal(step: dict[str, Any]) -> None:
    """把 mk2_wp_pair 里配对后的「按压确认→松开确认」两段合并成一次 signal_check（保留 wp_sn 录入与尾部断言）。"""
    actions = list(step.get("actions") or [])
    start_idx = next(
        (i for i, a in enumerate(actions) if a.get("type") == "confirm" and "按压无线探针活动针尖" in str(a.get("message"))),
        None,
    )
    input_idx = next(
        (i for i, a in enumerate(actions) if a.get("type") == "input" and a.get("variable") == "wp_sn"),
        None,
    )
    if start_idx is None or input_idx is None or input_idx <= start_idx:
        return
    end_tail_start = next(
        (i for i, a in enumerate(actions) if a.get("type") == "execute" and a.get("save_as") == "mk2_wp_pair_end"),
        input_idx,
    )
    tail = actions[end_tail_start:input_idx]
    pair_prompt = "点继续后请按压一次无线探针针尖再松开（脚本自动验证触发与复位）。"
    pair_detail = (
        "【判定说明】配对成功且地址回读正常后，本项自动做一次按压→松开监测：确认触发信号变为 1 并稳定保持，"
        "再确认松开后回到 0。无需中途再次点确认。若按压不触发，说明探针未学到地址或附近其它探针被抢配，可重测本项重新配对。"
    )
    params = {"path": "probe.probe", "baseline": 0, "active_value": 1, "timeout_ms": 30000, "poll_ms": 50, "hold_ms": 200}
    new_actions = actions[:start_idx] + [
        _confirm(pair_prompt, pair_detail),
        *_signal_block(params, "无线探针", "配对后探针触发信号"),
    ] + tail + actions[input_idx:]
    for a in new_actions:
        if a.get("type") == "input" and a.get("variable") == "wp_sn":
            orig = str(a.get("message") or "")
            a["detail"] = orig if a.get("detail") in (None, "") else a["detail"]
            a["message"] = "请查看探针底部刻字编号并完整输入（含字母，如 WP10112601P03157）。"
    step["actions"] = new_actions


def _led_fatigue_actions(step_id: str) -> list[dict[str, Any]]:
    detail = (
        "【背景与保护说明】旧版 LED 疲劳 NC 第一条运动是 G53 G0 X-50 Y-120 Z-15：回零后机器在间隙位（Y≈-27，"
        "不在加工 Y 区内），A1S v0.0.13.0.0.9 固件对 ATC 机新增了「文件加工 Y 区」保护（要求加工 Y ≤ anchor1_y + atc_y_limit_offset，"
        "官方配置约 -66.47mm），未进入加工 Y 区就带 Z 变化会被拒绝并报 error，进而置停机原因 H=10（软限位）进 Alarm。\n"
        "【本次改进】①本项内部先显式回零（$H）并等回 Idle，不依赖前一项位置；②检查上盖已闭合（防止 Run 后开盖保护 H=11）；"
        "③读取本机 anchor1_y 与 atc_y_limit_offset 计算加工 Y 上限并断言 NC 坐标在其内、且高于软限位下限；"
        "④强制上传本地修正版 NC（全程不写 Z、首段纯 XY 进加工区、后续 X[-55,-50]/Y[-125,-120] 纯 XY 循环，不触限位也不改 Z），"
        "覆盖 SD 卡旧文件，同时避免 SD 缺文件报 Error:open file failed[P0]；⑤运行中每 1.5 秒查一次状态，一旦进 Alarm 立刻报出具体 H 停机码与含义，"
        "2 分钟跑满自动 abort 停机并退出 check_led。"
    )
    return [
        *_ready(step_id),
        _confirm("点继续后自动回零并运行 2 分钟 LED 灯条疲劳，请观察灯条保持全红（异常可点终止）。", detail),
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
            "poll_ms": 1500, "sample_every_ms": 20000, "stop_at_end": True, "stop_timeout_ms": 45000,
        }, "led_mon"),
        _p(_t("led_mon.summary"), "LED 疲劳运行结果"),
        _a("led_mon.ok", "truthy", "LED 疲劳运行未通过（具体停机码/原因见上方「LED 疲劳运行结果」实测打印，可点重测重跑）"),
        *_end(step_id),
    ]


# 未单独改结构步骤的 (step_id, type, ordinal) -> 精简一句话提示；原 message 全部收进 detail
SHORT_PROMPTS: dict[tuple[str, str, int], str] = {
    ("mk1_precheck", "confirm", 0): "请确认上盖已合上、急停旋钮已旋起、主轴周围无障碍物。",
    ("mk2_tool_clamp", "confirm", 0): "请把带套环钨钢棒插入主轴夹头并托稳底部，准备自动夹刀。",
    ("mk2_tool_clamp", "confirm", 1): "请轻拉一下钨钢棒确认已夹紧拉不出、夹头无异响。",
    ("mk2_spindle_tool", "confirm", 0): "请确认主轴上的钨钢棒已夹牢、主轴下方台面与夹具已避让。",
    ("mk2_spindle_sound", "confirm", 0): "主轴正在旋转：请听运转声音是否正常并看电源接头是否牢固（勿伸手触碰）。",
    ("mk2_tool_loose", "confirm", 0): "请双手扶稳主轴上的有线探针 T0，防止松刀后掉落。",
    ("mk2_tool_loose", "confirm", 1): "请取下主轴上的有线探针收好，确认主轴内已无刀具。",
    ("mk1_probe_install", "confirm", 0): "若主轴上有旧刀或旧探针请用手扶稳（空刀则无需扶件），准备自动松刀。",
    ("mk1_probe_install", "confirm", 1): "请把有线探针 T0 插入主轴插到底并用手托稳，准备自动夹紧。",
    ("mk1_main_button", "confirm", 0): "请轻按一下面板主按钮约 0.5 秒就松开（切勿长按），脚本自动判定停机信号。",
    ("mk1_probe_laser_visual", "confirm", 0): "请确认有线探针前端的激光已点亮（不亮请不要点继续，可点终止或重测）。",
    ("mk1_spindle_fan", "confirm", 0): "请把手放在主轴风扇出风口旁感受风力变化（点继续后自动跑约 15 秒）。",
    ("mk1_power_fan", "confirm", 0): "请站在电源箱或集尘出风口旁感受风力变化（点继续后自动跑约 15 秒）。",
    ("mk1_cabin_fan", "confirm", 0): "请站在机箱出风口旁感受机舱风扇风力变化（点继续后自动跑两档风力）。",
    ("mk2_wp_address", "input", 0): "自动分配异常时请手动输入探针地址（1~65534 的整数）。",
    ("mk2_wp_pair", "confirm", 0): "请把探针拿到机器附近，长按至绿灯快闪后点继续开始配对（勿靠近其它配对中的机器）。",
    ("mk2_wp_charge", "confirm", 0): "请把无线探针放到充电座线圈中心，拿起再放下一次唤醒后保持放在座上。",
    ("mk2_wp_voltage", "confirm", 0): "请把无线探针放在充电座上（或离座 20cm 内拿着），轻按针尖一次唤醒。",
    ("mk2_wp_laser", "confirm", 0): "请从充电座取出无线探针拿在手上，让激光口朝安全方向（勿对人和眼睛）。",
    ("mk2_wp_laser", "confirm", 1): "请确认无线探针上的激光已点亮（一直不亮请不要点继续，点终止或重测）。",
    ("mk2_wp_laser", "confirm", 2): "请确认无线探针上的激光已熄灭（超时自灭有几秒延迟）。",
    ("mk2_ext_out", "confirm", 0): "请将集尘器或测试负载接到扩展输出接口并打开负载电源。",
    ("mk4_laser_tool", "confirm", 0): "请扶稳主轴上的钨钢棒 T1，准备自动松刀。",
    ("mk4_laser_tool", "confirm", 1): "请先取下钨钢棒收好，再把激光模块装入主轴接好连线并托稳。",
    ("mk4_laser_visual", "confirm", 0): "激光正低功率输出，请确认光点清晰可见、位置正常。",
    ("mk4_laser_visual", "confirm", 1): "请用手托住主轴上的激光模块并留意连线，准备自动松刀。",
    ("mk4_laser_visual", "confirm", 2): "请取下主轴上的激光模块并收好连线，确认主轴下方无异物。",
    ("mk4_air_echo", "confirm", 0): "请将出气嘴朝安全方向（勿对人或易吹飞物品），随后自动吹气 3 秒。",
    ("mk4_air_visual", "confirm", 0): "请接好出气嘴气路并确认接头插紧，准备自动打开吹气。",
    ("mk4_air_visual", "confirm", 1): "吹气已开启，请检查气路是否畅通、接头处有没有明显漏气。",
    ("mk4_usb_charge", "confirm", 0): "请将 USB 充电线或负载插到机器后侧 USB 口，检查接口与充电接触。",
    ("mk4_machine_name", "confirm", 0): "请将机器整机断电 5 秒再重新开机，让新蓝牙名生效（仿真器直接点继续）。",
    ("mk4_wifi_connect", "confirm", 0): "请将电脑 WiFi 连接到机器热点 ${wifi_ap_name}，连好后点继续。",
    ("mk4_camera_calib", "confirm", 0): "请把摄像头标定板擦干净、平整固定在锚点 1 位置（无遮挡）。",
    ("mk2_led_tool", "confirm", 0): "主轴当前是空刀，请确认夹头没有遗留物（有遗留请先扶稳取出）。",
    ("mk2_led_tool", "confirm", 1): "请把测试钨钢棒 T1 插入主轴插到底并托稳，确认主轴微动区无遮挡。",
    ("mk2_led_check", "confirm", 0): "灯条自检模式已开启，请查看灯条各段是否点亮、显示正常。",
    ("mk4_finish_install", "confirm", 0): "请用手扶住主轴上的测试刀 T1（已是空刀则无需扶），准备自动松刀。",
    ("mk4_finish_install", "confirm", 1): "请取下主轴上的 T1 收好，按工艺拆 5 轴驱动、装回钣金并重新上电。",
    ("mk4_finish_home", "confirm", 0): "请确认刀具已取下、钣金已装好且工作区无人手，准备自动归零。",
}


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
            continue
        if sid == "mk2_led_fatigue":
            step["actions"] = _led_fatigue_actions(sid)
            step["timeout_ms"] = 300000
            continue
        if sid == "mk2_wp_pair":
            _merge_pair_signal(step)

    for step in steps:
        if step.get("disabled"):
            continue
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
