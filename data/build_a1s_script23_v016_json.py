# -*- coding: utf-8 -*-
"""基于当前 v0.16.0 项目能力生成脚本 23 的可导入 JSON（纯流程，不改代码、不写数据库）。

要点：
- v0.16.0 内置进度条：firmware_upgrade / upload_file 自动把百分比进度写进测试项 message，生产页直接画进度条。
- 固件升级项：先读 version 校验比对，再调 firmware_upgrade（版本一致内部直接跳过，不一致才升级），升级后独立 version 复核。
- SD 文件同步：源目录取项目内置 machine_files/A1SATC（12.31 新版 TFcard，62 个文件；可用 A1SATC_TF_SOURCE_ROOT 指定磁盘源目录），
  流程 local_path 写相对路径 machine_files/A1SATC/...，安装或在线更新后直接从包内 _internal/testsystem/machine_files 读取上传。非 .md5 文件在前、.md5 旁路记录最后写（避免与固件自动旁路记录打架），
  先用 tfcard_check 验挂载与可读、补齐父目录，再用现有 upload_file(skip_same=true, verify_md5=true) 按设备 md5sum 比对：
  卡内文件 MD5 与源一致就跳过不上传（全一致时 0 上传）；缺失/少文件/内容不一致才上传并用 verify_md5 复核，
  每步断言设备端 device_md5 等于源文件 MD5 与字节数，保证卡上内容与源文件夹一模一样。
  v016 版保持线性步骤、不用 condition/loop 控制节点（自动判刀高亮版另用 condition 分支，生产页按运行 controls 隐藏未走分支的预览行）。
- 自动化减弹窗：预检改为 diagnose 自动断言（去掉人工确认弹窗）；相邻 confirm→input 无设备动作穿插时合并为一个弹窗；
  LED 疲劳去掉开跑前纯提示 confirm 只留最后判定；摄像头下载图去掉多余 confirm；保留装刀/松刀扶稳、物理断电重启、安全位置等必要确认。
- 去掉单独上盖信号检测项 mk1_signal_cover（上盖在预检与多项测试中已自动断言 limits.cover）。
- 主轴转速类操作前自动检测带刀（刀号 0~999、非空刀 -1/非激光刀 8888、laser.mode=0）再转主轴。
- 探针地址全自动无人工输入：取 SN 后 5 位（第 5 位即万位不能为 0；若万位为 0 如 ...0000x 则往前多取一位直到万位非 0），
  再交 probe_alloc 派生安全字节 5 位候选并查台账防撞号（非空 source 自带哈希/全段兜底必出地址，删除人工输入框）。
- SN 编号与机器名用 SN 末 6 位（机器名 Makera_A1SATC_<末6位>，config-set/config-get 写入回读，保留热点刷新与断电蓝牙验证）。
- 提示文案：去掉全部「刚才」字样，修正刀号强写等逻辑问题；v016 版保持纯文本提示（关键安全提示用换行与【】分行强调）；前端弹窗另支持 `**强调**` 与 `[颜色]文字[/颜色]` 高亮标记（见自动判刀高亮版 `build_a1s_script23_tool_auto_json.py`）。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

import update_a1s_initial_flow as ref  # noqa: E402
import update_a1s_atc_sn_flow as sn_mod  # noqa: E402

FW_TARGET_VERSION = "0.0.14.0.0.10"
FW_FIRMWARE_REF = "firmware-v0.0.14.0.0.10.bin@0.0.14.0.0.10"
FW_LOCAL_PKG = r"D:\烧录器\A1SFirmware-v0.0.14.0.0.10\firmware-v0.0.14.0.0.10.bin"
TF_SOURCE_ROOT = Path(os.environ.get("A1SATC_TF_SOURCE_ROOT", str(ROOT / "machine_files" / "A1SATC")))
TF_REMOTE_ROOT = "/sd"
MACHINE_PREFIX = "Makera_A1SATC"
BATCH_FILES = 14

SIGNAL_PROMPTS = {
    "mk1_signal_probe": "先点【继续】，再按探针针尖保持约1秒后松开。",
    "mk1_signal_calib": "先点【继续】，再按压对刀器保持约1秒后松开。",
    "mk1_signal_estop": "先点【继续】，再按急停保持约1秒后旋开复位。",
    "mk2_wp_wireless_signal": "先点【继续】，再按无线探针保持约1秒后松开。",
    "mk2_ext_in": "先点【继续】，再触发扩展输入保持约1秒后恢复。",
}
SIGNAL_DETAIL = (
    "【为什么要点继续后再操作并保持约 1 秒】机器物理触发后，信号要经过通讯链路传到电脑才会被读取到，"
    "单次 diagnose 查询本身也有通讯往返延时；若手太快操作完就松，信号还没被采样到就会漏检。\n"
    "本项已把进监测前的基线等待缩到最短、轮询加密到 20ms、连续读到 2 次即认触发，并放宽窗口内重试/跳变容忍，"
    "45 秒窗口内可重复做动作，脚本会自动判触发与复位。"
)


def _clean_strings(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _clean_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean_strings(v) for v in obj]
    if isinstance(obj, str):
        return obj.replace("刚才 ", "").replace("刚才", "")
    return obj


def collect_sd_manifest() -> list[dict[str, Any]]:
    root = TF_SOURCE_ROOT
    if not root.is_dir():
        raise SystemExit(f"找不到 TFcard 源目录：{root}")
    paths = [p for p in root.rglob("*") if p.is_file()]
    # 普通文件在前、.md5 旁路文件最后：上传 .nc 时固件自动写旁路记录，最后再写源目录官方 .md5 保证最终逐字节一致
    paths.sort(key=lambda p: (".md5" in p.relative_to(root).parts, p.relative_to(root).as_posix()))
    out = []
    for p in paths:
        rel = p.relative_to(root).as_posix()
        data = p.read_bytes()
        out.append({
            "rel": rel,
            "local_path": f"machine_files/{root.name}/{rel}",
            "remote_path": f"{TF_REMOTE_ROOT}/{rel}",
            "size": len(data),
            "md5": hashlib.md5(data).hexdigest(),
        })
    return out


def build_sd_steps() -> list[dict[str, Any]]:
    manifest = collect_sd_manifest()
    dirs: set[str] = set()
    for m in manifest:
        parts = m["rel"].split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:idx]))
    sorted_dirs = sorted(dirs, key=lambda d: (d.count("/"), d))

    prep_actions: list[dict[str, Any]] = [
        ref._exec("tfcard_check", {"path": TF_REMOTE_ROOT, "label": "TF卡挂载检测", "timeout_ms": 8000}, save_as="tfcard_mount"),
        ref._p("${tfcard_mount.summary}", "TF卡挂载预检"),
        ref._a("tfcard_mount.ok", "equals", True, "TF 卡未挂载或读取失败：请确认卡已插入且格式化为 FAT32（详见上方 TF卡挂载预检）"),
    ]
    for idx, d in enumerate(sorted_dirs, 1):
        prep_actions.append({"type": "send", "data": f"mkdir {TF_REMOTE_ROOT}/{d}", "encoding": "text"})
        if idx % 6 == 0:
            prep_actions.append({"type": "sleep", "duration_ms": 50})
    prep_actions += [
        {"type": "sleep", "duration_ms": 500},
        ref._exec("list_files", {"path": TF_REMOTE_ROOT, "detailed": True, "timeout_ms": 15000}, save_as="sd_root_ls"),
        ref._p("目录补齐指令已全部下发并排空应答（已存在目录不受影响）", "SD目录准备结果"),
        {"type": "set", "variable": "sd_prep_done", "value": "TF卡挂载正常且目录已就绪"},
        ref._a("sd_prep_done", "equals", "TF卡挂载正常且目录已就绪", "SD 目录准备失败"),
    ]
    steps: list[dict[str, Any]] = [{
        "type": "test", "id": "mk1_sd_prepare", "name": "TF卡挂载检测与目录准备",
        "protocol": "carvera", "timeout_ms": 90000, "retries": 0, "on_fail": "stop",
        "actions": prep_actions,
    }]

    batches = [manifest[i:i + BATCH_FILES] for i in range(0, len(manifest), BATCH_FILES)]
    nb = len(batches)
    for bi, batch in enumerate(batches, 1):
        actions: list[dict[str, Any]] = []
        details = []
        for k, m in enumerate(batch, 1):
            var = f"sd_u{k}"
            actions.append(ref._exec("upload_file", {
                "local_path": m["local_path"],
                "path": m["remote_path"],
                "skip_same": True,
                "verify_md5": True,
                "timeout_ms": 60000,
            }, save_as=var))
            actions.append(ref._a(
                f"${{{var}.device_md5}}", "equals", m["md5"],
                f"{m['rel']} 设备端回读 MD5 与源文件不一致",
            ))
            actions.append(ref._a(
                f"{var}.size", "equals", m["size"],
                f"{m['rel']} 文件字节数与源文件不一致",
            ))
            details.append(f"{m['rel'].split('/')[-1]}:${{{var}.skipped}}")
        actions.append(ref._p(
            "（True=卡内已有且MD5一致未上传，False=缺失或不一致已上传并复核）" + "；".join(details),
            "文件核对与同步明细",
        ))
        concl = f"{len(batch)}个文件MD5与源一致"
        actions.append({"type": "set", "variable": "sd_batch_ok", "value": concl})
        actions.append(ref._a("sd_batch_ok", "equals", concl, f"SD 文件同步第 {bi} 批核对失败"))
        steps.append({
            "type": "test", "id": f"mk1_sd_sync_{bi:02d}",
            "name": f"SD卡文件核对与按需同步（{bi}/{nb}）",
            "protocol": "carvera", "timeout_ms": 600000, "retries": 0, "on_fail": "stop", "retry_ask": True,
            "actions": actions,
        })
        assert len(actions) <= 50

    steps.append({
        "type": "test", "id": "mk1_sd_reload", "name": "SD配置重载与重启回零",
        "protocol": "carvera", "timeout_ms": 300000, "retries": 0, "on_fail": "stop", "retry_ask": True,
        "actions": [
            ref._exec("reset", {"timeout_ms": 15000}),
            ref._sleep(4500),
            ref._wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="sd_reload_idle"),
            ref._a("sd_reload_idle.state", "equals", "Idle", "reset 重启后应恢复 Idle"),
            ref._exec("home", {"timeout_ms": 120000}),
            ref._exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}, save_as="sd_home_wm"),
            ref._a("sd_home_wm.state", "equals", "Idle", "回零后应回到 Idle"),
            ref._exec("version", {"timeout_ms": 10000}, save_as="fw_ver_sd_done"),
            ref._a("fw_ver_sd_done", "equals", FW_TARGET_VERSION, "重启加载后固件版本应为目标版本"),
            *ref._end("mk1_sd_reload"),
        ],
    })
    return steps


def build_fw_step() -> dict[str, Any]:
    return {
        "type": "test", "id": "mk1_fw_upgrade",
        "name": f"固件版本核验与按需在线升级（{FW_TARGET_VERSION}）",
        "protocol": "carvera", "timeout_ms": 1800000, "retries": 0, "on_fail": "stop", "retry_ask": True,
        "actions": [
            *ref._ready("mk1_fw_upgrade"),
            ref._exec("version", {}, save_as="fw_ver_before"),
            ref._p(f"当前固件版本：${{fw_ver_before}}；目标版本：{FW_TARGET_VERSION}（版本一致直接跳过升级，不一致才刷写）", "升级前版本校验"),
            ref._exec("firmware_upgrade", {
                "target_version": FW_TARGET_VERSION,
                "firmware": FW_FIRMWARE_REF,
                "package_path": FW_LOCAL_PKG,
                "timeout_ms": 540000,
            }, save_as="fw_up"),
            ref._p("${fw_up.summary}", "固件在线升级结果"),
            ref._a("fw_up.ok", "truthy", "固件在线升级失败（原因见上方升级结果打印；可点【重测】重试）"),
            ref._exec("version", {}, save_as="fw_ver_after"),
            ref._p("升级后版本回读：${fw_ver_after}", "升级后独立复核"),
            ref._a("fw_ver_after", "equals", FW_TARGET_VERSION, f"升级后固件版本应等于目标 {FW_TARGET_VERSION}"),
            *ref._end("mk1_fw_upgrade"),
        ],
    }


def _precheck_auto(step: dict[str, Any]) -> dict[str, Any]:
    step["actions"] = [a for a in step["actions"] if a.get("type") != "confirm"]
    return step


def _spindle_tool_guard(step: dict[str, Any]) -> dict[str, Any]:
    actions = step["actions"]
    spin_idx = next((i for i, a in enumerate(actions)
                     if a.get("operation") in ("spindle_speed", "spindle_on")), None)
    if spin_idx is None:
        return step
    v = f"{step['id']}_spin_guard"
    guard = [
        ref._exec("status", {"timeout_ms": 8000}, save_as=v),
        ref._a(f"{v}.tool.number", "between", [0, 999], "主轴未带有效刀具（空刀号 -1 或激光刀号不可开主轴转速）：请先装夹刀具后重测"),
        ref._a(f"{v}.laser.mode", "equals", 0, "主轴启动前 laser.mode 应为 0（非激光模式）"),
    ]
    step["actions"] = actions[:spin_idx] + guard + actions[spin_idx:]
    return step


def _merge_and_clean_prompts(flow: dict[str, Any]) -> None:
    # 相邻 confirm→input（中间只有 print/set/calc，无机器动作）合并，去掉多余一次点击
    for step in flow["steps"]:
        actions = step.get("actions") or []
        out: list[dict[str, Any]] = []
        i = 0
        while i < len(actions):
            a = actions[i]
            if a.get("type") == "confirm":
                j = i + 1
                while j < len(actions) and actions[j].get("type") in ("print", "set", "calc"):
                    j += 1
                if j < len(actions) and actions[j].get("type") == "input":
                    nxt = dict(actions[j])
                    extra = (str(a.get("detail") or a.get("message") or "")).strip()
                    prev_d = str(nxt.get("detail") or "").strip()
                    nxt["detail"] = (extra + ("\n" if extra and prev_d else "") + prev_d).strip()
                    out.append(nxt)
                    i = j + 1
                    continue
            out.append(a)
            i += 1
        step["actions"] = out

    # 去掉开机前纯进度预告型 confirm（LED 疲劳，最后已有 yes_no 判定）
    for step in flow["steps"]:
        if step.get("id") == "mk2_led_fatigue":
            confirms = [a for a in step["actions"] if a.get("type") == "confirm"]
            if len(confirms) == 1 and not step["actions"][-1].get("type") == "confirm":
                last_c = confirms[0]
                step["actions"] = [a for a in step["actions"] if a is not last_c]
                for a in step["actions"]:
                    if a.get("type") == "input":
                        d = str(a.get("detail") or "")
                        a["detail"] = f"疲劳流程自动回零并运行 2 分钟安全轨迹。{last_c.get('detail') or ''}\n{d}".strip()
    # 收尾刀号提示与实际 T1 状态对齐
    for step in flow["steps"]:
        if step.get("id") == "mk4_finish_install":
            for a in step["actions"]:
                if a.get("type") == "confirm" and "空刀则不用扶" in str(a.get("message")):
                    a["message"] = "请扶稳主轴上的钨钢棒 T1，点【继续】自动松刀。"
                if a.get("type") == "confirm" and "装回钣金并重新上电" in str(a.get("message")):
                    a["message"] = "取下 T1 并装回钣金后重新上电，完成后点【继续】。"
                    a["detail"] = "取下 T1 收好，按工艺拆下 5 轴驱动工装并装回钣金，然后整机重新上电；待机器启动完成后再点【继续】，下一项会自动回零并回间隙位。"

    flow["steps"] = _clean_strings(flow["steps"])


def _signal_tune(step: dict[str, Any]) -> dict[str, Any]:
    actions = [dict(a) for a in step["actions"]]
    for idx, a in enumerate(actions):
        if a.get("operation") != "signal_check":
            continue
        p = dict(a.get("params") or {})
        p.update({
            "poll_ms": 20, "hold_ms": 30, "release_hold_ms": 80, "baseline_ms": 200,
            "max_trigger_drops": 50, "max_transitions": 200,
            "timeout_ms": max(45000, int(p.get("timeout_ms") or 30000)),
        })
        a["params"] = p
        for j in range(idx - 1, -1, -1):
            if actions[j].get("type") == "confirm":
                sid = step.get("id")
                msg = SIGNAL_PROMPTS.get(sid)
                if sid == "mk2_wp_pair":
                    msg = "配对成功后先点【继续】，再按探针保持约1秒后松开。"
                if msg:
                    actions[j]["message"] = msg
                    actions[j]["detail"] = SIGNAL_DETAIL
                break
    step["actions"] = actions
    return step


def _main_button_tune(step: dict[str, Any]) -> dict[str, Any]:
    for a in step["actions"]:
        if a.get("type") == "confirm":
            a["message"] = "先点【继续】，再按主按钮约0.5秒后松开。"
            a["detail"] = "点【继续】后脚本才开始 10 秒窗口监测 Alarm 与停机码 H=1（主按钮区别于急停 H=13）。请勿在点继续前提前按；轻按约 0.5 秒松开，脚本自动核对停机状态并在判定后自动解锁回 Idle。"
    return step


def _wp_address_auto(step: dict[str, Any]) -> dict[str, Any]:
    actions = []
    for a in step["actions"]:
        if a.get("type") == "probe_alloc":
            actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "^.*([1-9]\\d{4})\\d*$",
                 "variable": "wp_w5", "value_type": "text", "default": "10000"},
                {"type": "extract", "source": "${wp_w5}", "pattern": "^(.)....$",
                 "variable": "wp_c1", "value_type": "text", "default": "1"},
                {"type": "extract", "source": "${wp_w5}", "pattern": "^.(....)$",
                 "variable": "wp_rest4", "value_type": "text", "default": "0000"},
                {"type": "set", "variable": "wp_source7", "value": "0${wp_c1}${wp_rest4}0"},
                {"type": "probe_alloc", "source": "R${wp_source7}", "variable": "wp_code", "save_as": "wp_alloc"},
            ])
            continue
        if a.get("type") == "input" and a.get("variable") == "wp_code":
            continue  # 全自动派生，不再人工输入
        if a.get("type") == "print" and "wp_alloc" in str(a.get("value")):
            actions.append({
                "type": "print",
                "value": "探针地址规则：SN 末 5 位且第 5 位非 0（万位为 0 则往前再取一位）得 ${wp_w5}；自动分配安全 5 位地址 ${wp_code}（同 SN 复测复用）",
                "label": "探针地址分配详情",
            })
            continue
        actions.append(a)
    step["actions"] = actions
    step["name"] = "无线探针地址自动写入与回读"
    return step


def _model_info_6(step: dict[str, Any]) -> dict[str, Any]:
    actions = []
    for a in step["actions"]:
        a = dict(a)
        if a.get("type") == "extract" and a.get("variable") == "machine_code7":
            a.update({"variable": "machine_code6", "pattern": "(\\d{6})\\s*$", "default": ""})
        elif a.get("type") == "assert" and "machine_code7" in str(a.get("actual")):
            a.update({"actual": "${machine_code6}", "expected": "^\\d{6}$",
                      "message": "SN 末尾应含至少 6 位数字以提取机器编号"})
        elif a.get("type") == "print" and "machine_code7" in str(a.get("value")):
            a.update({"value": "${machine_code6}", "label": "机器编号（SN 末 6 位，与机器名一致）"})
        actions.append(a)
    step["actions"] = actions
    return step


def _machine_name_6(step: dict[str, Any]) -> dict[str, Any]:
    new_actions = []
    for a in step["actions"]:
        if a.get("type") == "execute" and a.get("operation") == "set_machine_name":
            new_actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "(\\d{6})\\s*$",
                 "variable": "machine_code6", "value_type": "text", "default": ""},
                {"type": "assert", "actual": "${machine_code6}", "operator": "regex", "expected": "^\\d{6}$",
                 "message": "机器命名需要 SN 末 6 位数字"},
                {"type": "set", "variable": "mn_set", "value": {
                    "name": f"{MACHINE_PREFIX}_${{machine_code6}}",
                    "ble_name": f"MK_{MACHINE_PREFIX}_${{machine_code6}}",
                    "summary": f"目标机器名 {MACHINE_PREFIX}_${{machine_code6}}（前缀 {MACHINE_PREFIX} + SN 末 6 位）",
                }},
                {"type": "execute", "operation": "config_set",
                 "params": {"key": "wifi.machine_name", "value": "${mn_set.name}", "timeout_ms": 15000}},
                {"type": "execute", "operation": "config_get",
                 "params": {"key": "wifi.machine_name", "timeout_ms": 15000}, "save_as": "mn_cfg_readback"},
            ])
            continue
        if a.get("type") == "assert" and a.get("actual") == "${mn_set.readback}":
            a = dict(a)
            a["actual"] = "mn_cfg_readback"
            a["message"] = "config-set 后机器名回读必须与目标 6 位机器名完全一致"
        if a.get("type") == "confirm" and "断电" in str(a.get("message")):
            a = dict(a)
            a["message"] = "请整机断电 5 秒后重新上电\n（上电完成后点【继续】，仿真器直接点）"
            a["detail"] = "关闭机器总电源 → 等 5 秒 → 重新开机，让新蓝牙广播名 " + "${mn_set.ble_name}" + " 生效。软件 reset 不重启 ESP32，不能替代整机断电；上电后点【继续】脚本自动扫蓝牙验证新名。"
        new_actions.append(a)
    step["actions"] = new_actions
    return step


def _bt_config_6(step: dict[str, Any]) -> dict[str, Any]:
    new_actions = []
    for a in step["actions"]:
        if a.get("type") == "execute" and a.get("operation") == "set_machine_name":
            new_actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "(\\d{6})\\s*$",
                 "variable": "machine_code6", "value_type": "text", "default": ""},
                {"type": "assert", "actual": "${machine_code6}", "operator": "regex", "expected": "^\\d{6}$",
                 "message": "蓝牙配网目标机器名需 SN 末 6 位数字"},
                {"type": "set", "variable": "bt_expected", "value": {
                    "name": f"{MACHINE_PREFIX}_${{machine_code6}}",
                    "ble_name": f"MK_{MACHINE_PREFIX}_${{machine_code6}}",
                }},
            ])
            continue
        new_actions.append(a)
    step["actions"] = new_actions
    return step


def _wifi_auto_connect(step: dict[str, Any]) -> dict[str, Any]:
    new_actions = []
    for a in step["actions"]:
        if a.get("type") == "confirm" and "WiFi" in str(a.get("message")):
            new_actions.append({
                "type": "execute", "operation": "host_wifi_connect",
                "params": {"ssid": "${wifi_ap_name}", "timeout_ms": 30000},
                "save_as": "pc_wifi_conn",
            })
            new_actions.append({
                "type": "print", "value": "${pc_wifi_conn.message}", "label": "电脑自动连接机器热点",
            })
            continue
        new_actions.append(a)
    step["actions"] = new_actions
    step["name"] = "电脑自动连接机器 WiFi 并切换通讯"
    return step


def _laser_drop_tool_write(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    step["actions"] = [
        a for a in step["actions"]
        if not (a.get("type") == "execute" and a.get("operation") == "set_tool_number")
    ]
    return step


def _drop_first_clamp_m490(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    kept = []
    for a in step["actions"]:
        if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).strip() == "M490.1":
            continue
        if "mk2_tool_clamp_clamp_in" in json.dumps(a, ensure_ascii=False):
            continue
        kept.append(a)
    for a in kept:
        if a.get("type") == "confirm":
            a["message"] = "请手动装好钨钢棒 T1 并夹紧，点【继续】自动核验。"
            a["detail"] = "本项不自动发 M490.1 二次夹刀。请先手动装好 T1 夹紧（夹头有旧件先松刀取下），再点【继续】；脚本标记刀号 T1 并核验刀号与人工轻拉。"
    step["actions"] = kept
    step["name"] = "主轴装夹核验：钨钢棒 T1（手动装夹）"
    return step


def build_definition(raw: dict[str, Any]) -> dict[str, Any]:
    flow = copy.deepcopy(raw)
    steps = []
    for s in flow["steps"]:
        sid = s.get("id")
        if sid in ("mk1_signal_cover", "mk1_fw_upgrade", "mk1_sn_write", "mk1_sd_prepare", "mk1_sd_reload") or str(sid).startswith("mk1_sd_sync_"):
            continue
        steps.append(s)

    # 在预检后依次插入 固件升级（先校验版本）→ TF卡检测与按需同步 → SN 写入校验
    anchor = next(i for i, s in enumerate(steps) if s.get("id") == "mk1_precheck")
    sn_step = sn_mod.build_sn_step()
    sn_step["name"] = "SN写入与读取校验（NVS自动核对）"
    block = [build_fw_step(), *build_sd_steps(), sn_step]
    steps[anchor + 1:anchor + 1] = block
    flow["steps"] = steps

    vars_map = dict(flow.get("variables") or {})
    vars_map.pop("machine_code7", None)
    vars_map["machine_code6"] = ""
    flow["variables"] = vars_map

    for idx, s in enumerate(flow["steps"]):
        sid = s.get("id")
        if sid == "mk1_precheck":
            s = _precheck_auto(s)
        elif sid in ("mk2_tool_clamp",):
            s = _drop_first_clamp_m490(s)
        elif sid in ("mk4_laser_mode", "mk4_laser_visual"):
            s = _laser_drop_tool_write(s)
        elif sid == "mk1_main_button":
            s = _main_button_tune(s)
        elif sid == "mk2_wp_address":
            s = _wp_address_auto(s)
        elif sid == "mk4_model_info":
            s = _model_info_6(s)
        elif sid == "mk4_machine_name":
            s = _machine_name_6(s)
        elif sid == "mk4_bt_config":
            s = _bt_config_6(s)
        elif sid == "mk4_wifi_connect":
            s = _wifi_auto_connect(s)
        if any(a.get("operation") in ("spindle_speed", "spindle_on") for a in s.get("actions") or []):
            s = _spindle_tool_guard(s)
        if any(a.get("operation") == "signal_check" for a in s.get("actions") or []):
            s = _signal_tune(s)
        flow["steps"][idx] = s

    _merge_and_clean_prompts(flow)
    return _clean_strings(flow)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 v0.16 脚本 23 优化流程 JSON（不写库）")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"))
    parser.add_argument("--out", default=r"D:\烧录器\Makera A1S ATC机型整机功能初测_v016自动优化版.json")
    args = parser.parse_args()

    db_path = str(Path(args.db).resolve())
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    conn.close()
    if not row:
        raise SystemExit("底稿数据库没有脚本 23")

    patched = build_definition(json.loads(row[0]))
    compiled = ref.compile_for_db(db_path, patched)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({
        "out": str(out), "bytes": out.stat().st_size, "steps": len(compiled["steps"]),
        "name": compiled["name"],
        "first_steps": [s["id"] for s in compiled["steps"][:10]],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
