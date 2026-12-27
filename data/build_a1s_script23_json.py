# -*- coding: utf-8 -*-
"""生成脚本 23 可导入 JSON（纯流程、不写数据库、不改应用代码）。

包含：
- 固件升级 3 个可见项 + SD 卡 30 个真实文件（不含固件自管的 .md5 旁路缓存）MD5 完整性核对与按需补传分 8 批推进进度；
- 信号检测防漏检参数与操作提示（缩基线等待、20ms 轮询、2 次连续读到即认触发、放宽窗口内重试/跳变容忍、提示保持约 1 秒）；
- 去掉第一个夹刀项里的 M490.1 自动夹刀动作（改手动装夹确认 + 刀号/拉拔核验），去掉激光两项强写 8888 刀号（改为只读回读核验）；
- SN 末 6 位编号；探针按旧版 last6_drop_zero 规则取后 6 位去一个 0 得 5 位地址（含安全字节过滤与空值人工补录）；
  机器名改为 Makera-A1SATC-<SN后6位>（config-set 写入 + config-get 回读，保留原热点刷新/断电蓝牙验证链）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

import update_a1s_initial_flow as ref  # noqa: E402
import update_a1s_sd_integrity_flow as sd_flow  # noqa: E402

DEFAULT_OUT = Path(r"D:\烧录器\Makera A1S ATC机型整机功能初测_含SD完整性核对.json")
PREFIX = "Makera-A1SATC"

SIGNAL_PROMPTS = {
    "mk1_signal_cover": "先点【继续】，再打开上盖保持约1秒合上。",
    "mk1_signal_probe": "先点【继续】，再按探针针尖保持约1秒后松开。",
    "mk1_signal_calib": "先点【继续】，再按压对刀器保持约1秒后松开。",
    "mk1_signal_estop": "先点【继续】，再按急停保持约1秒后旋开复位。",
    "mk2_wp_wireless_signal": "先点【继续】，再按无线探针保持约1秒后松开。",
    "mk2_ext_in": "先点【继续】，再触发扩展输入保持约1秒后恢复。",
}
SIGNAL_DETAIL = (
    "信号物理触发后要经通讯链路传到电脑才会被读到，单次 diagnose 读取本身有真实往返延时。"
    "为避免员工操作完了信号还没被采样到，本项已缩短进入监测前的基线确认时间、轮询间隔加密到 20ms、"
    "连续读到 2 次触发即认（不再死等长保持阈值），并放宽窗口内重试/跳变容忍不再提前报错退出。"
    "请先点【继续】让脚本进入监测后再做动作并保持约 1 秒，确保信号已传到链路被稳定读到；窗口内可重复操作。"
)


def _replace_step(flow: dict[str, Any], step_id: str, fn) -> None:
    for i, s in enumerate(flow.get("steps") or []):
        if s.get("id") == step_id:
            flow["steps"][i] = fn(s)
            return


def _patch_tool_clamp(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    step["name"] = "主轴装夹核验：钨钢棒 T1（手动装夹）"
    kept = []
    for a in step.get("actions") or []:
        if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).strip() == "M490.1":
            continue
        blob = json.dumps(a, ensure_ascii=False)
        if "mk2_tool_clamp_clamp_in" in blob:
            continue
        kept.append(a)
    for a in kept:
        if a.get("type") == "confirm":
            a["message"] = "请确认钨钢棒 T1 已装入主轴并夹紧，点【继续】核验。"
            a["detail"] = "本项不再自动发 M490.1 二次夹刀。请先手动把钨钢棒 T1 装好夹紧（如夹头内还有旧件先松刀取下），确认夹紧后点【继续】；脚本只标记刀号 T1 并做刀号回读和人工轻拉核验，供后续主轴转速测试沿用 T1。"
        if a.get("type") == "input" and a.get("variable") == "judge_tool_clamp":
            a["detail"] = "程序刀号回读只是标记值，机械夹紧须人工核验。请轻拉钨钢棒：拉不出且无松动异响选【是】；拉得动或有异响选【否】。"
    step["actions"] = kept
    return step


def _drop_laser_tool_number_write(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    step["actions"] = [
        a for a in (step.get("actions") or [])
        if not (a.get("type") == "execute" and a.get("operation") == "set_tool_number")
    ]
    return step


def _signal_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    actions = [dict(a) for a in (step.get("actions") or [])]
    for idx, a in enumerate(actions):
        if a.get("operation") != "signal_check":
            continue
        params = dict(a.get("params") or {})
        params.update({
            "poll_ms": 20,
            "hold_ms": 30,
            "release_hold_ms": 80,
            "baseline_ms": 200,
            "max_trigger_drops": 50,
            "max_transitions": 200,
            "timeout_ms": max(45000, int(params.get("timeout_ms") or 30000)),
        })
        a["params"] = params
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


def _main_button_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    actions = []
    for a in step.get("actions") or []:
        a = dict(a)
        if a.get("type") == "confirm":
            a["message"] = "先点【继续】，再按主按钮约0.5秒后松开。"
            a["detail"] = "点【继续】后脚本才开始 10 秒窗口监测 Alarm 与 H=1（主按钮停机码，区别于急停 H=13）。请勿在点继续前提前按主按钮，以免弹窗/确认期间已动作完而漏读状态变化；轻按约 0.5 秒松开（勿长按，避免进入别的长按逻辑），随后脚本自动核对停机状态、复位并解锁回 Idle。"
        actions.append(a)
    step["actions"] = actions
    return step


def _wp_address_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    new_actions = []
    for a in step.get("actions") or []:
        if a.get("type") == "probe_alloc":
            new_actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "(\\d{6})\\s*$",
                 "variable": "machine_code6", "value_type": "text", "default": ""},
                {"type": "extract", "source": "${machine_code6}", "pattern": "^([1-9][^0]*)0(\\d+)$",
                 "group": 1, "variable": "wp_pre", "value_type": "text", "default": ""},
                {"type": "extract", "source": "${machine_code6}", "pattern": "^([1-9][^0]*)0(\\d+)$",
                 "group": 2, "variable": "wp_suf", "value_type": "text", "default": ""},
                {"type": "set", "variable": "wp_code", "value": "${wp_pre}${wp_suf}"},
            ])
            continue
        if a.get("type") == "input" and a.get("variable") == "wp_code":
            a = dict(a)
            a.update({
                "message": "未自动算出安全 5 位探针地址，请手动输入。",
                "detail": "自动规则为取 SN 后 6 位去掉其中一个 0 得 5 位地址；后 6 位无 0 或去零后不满足条件时需手动输入。请输入 10000~65535 的 5 位整数，且高低字节避开 10/13/35（0x0A/0x0D/0x23，防 CC2530 串口截断）。",
                "min": 10000,
                "max": 65535,
                "optional_if_set": True,
            })
            new_actions.append(a)
            b = "${wp_code}"
            low = f"(({b} % 256))"
            high = f"((({b} // 256) % 256))"
            expr = (
                f"({low}-10)*({low}-13)*({low}-35)"
                f"*({high}-10)*({high}-13)*({high}-35)"
            )
            new_actions.extend([
                {"type": "assert", "actual": "${wp_code}", "operator": "regex", "expected": "^\\d{5}$",
                 "message": "探针地址须为 5 位数字（10000~65535）"},
                {"type": "assert", "actual": "${wp_code}", "operator": "between", "expected": [10000, 65535],
                 "message": "探针地址须在 10000~65535 范围内（5 位且不超 16 位）"},
                {"type": "calc", "variable": "wp_byte_bad", "expression": expr},
                {"type": "assert", "actual": "wp_byte_bad", "operator": "not_equals", "expected": 0,
                 "message": "探针地址高/低字节含 10/13/35（0x0A/0x0D/0x23）会被串口当换行截断：请点【重测】并手动输入其它安全 5 位地址"},
            ])
            continue
        if a.get("type") == "print" and "wp_alloc" in str(a.get("value")):
            new_actions.append({
                "type": "print",
                "value": "SN 后 6 位为 ${machine_code6}；按后 6 位去零规则生成 5 位探针地址：${wp_code}（同 SN 重测地址固定不变）",
                "label": "探针地址分配详情",
            })
            continue
        new_actions.append(a)
    step["actions"] = new_actions
    return step


def _model_info_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    actions = []
    for a in step.get("actions") or []:
        a = dict(a)
        if a.get("type") == "extract" and a.get("variable") == "machine_code7":
            a.update({"variable": "machine_code6", "pattern": "(\\d{6})\\s*$", "default": ""})
        elif a.get("type") == "assert" and "machine_code7" in str(a.get("actual")):
            a.update({"actual": "${machine_code6}", "expected": "^\\d{6}$",
                      "message": "SN 末尾应含至少 6 位数字以提取机器编号（与机器命名规则一致）"})
        elif a.get("type") == "print" and "machine_code7" in str(a.get("value")):
            a.update({"value": "${machine_code6}", "label": "机器编号（SN 末 6 位，与机器名一致）"})
        actions.append(a)
    step["actions"] = actions
    return step


def _machine_name_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    new_actions = []
    for a in step.get("actions") or []:
        if a.get("type") == "execute" and a.get("operation") == "set_machine_name":
            new_actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "(\\d{6})\\s*$",
                 "variable": "machine_code6", "value_type": "text", "default": ""},
                {"type": "assert", "actual": "${machine_code6}", "operator": "regex", "expected": "^\\d{6}$",
                 "message": "机器命名需提取 SN 末 6 位数字"},
                {"type": "set", "variable": "mn_set", "value": {
                    "name": f"{PREFIX}-${{machine_code6}}",
                    "ble_name": f"MK_{PREFIX}-${{machine_code6}}",
                    "summary": f"目标机器名 {PREFIX}-${{machine_code6}}（前缀 {PREFIX} + SN 末 6 位编号 ${{machine_code6}}）",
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
            a["message"] = "config-set 后 SD 配置回读必须与目标 6 位机器名完全一致"
        new_actions.append(a)
    step["actions"] = new_actions
    return step


def _bt_config_patch(step: dict[str, Any]) -> dict[str, Any]:
    step = dict(step)
    new_actions = []
    for a in step.get("actions") or []:
        if a.get("type") == "execute" and a.get("operation") == "set_machine_name":
            new_actions.extend([
                {"type": "extract", "source": "${sn}", "pattern": "(\\d{6})\\s*$",
                 "variable": "machine_code6", "value_type": "text", "default": ""},
                {"type": "assert", "actual": "${machine_code6}", "operator": "regex", "expected": "^\\d{6}$",
                 "message": "蓝牙配网目标机器名校验需 SN 末 6 位数字"},
                {"type": "set", "variable": "bt_expected", "value": {
                    "name": f"{PREFIX}-${{machine_code6}}",
                    "ble_name": f"MK_{PREFIX}-${{machine_code6}}",
                }},
            ])
            continue
        new_actions.append(a)
    step["actions"] = new_actions
    return step


def build_definition(raw_definition: dict[str, Any]) -> dict[str, Any]:
    flow = sd_flow.patch_flow(raw_definition)
    vars_map = dict(flow.get("variables") or {})
    vars_map.pop("machine_code7", None)
    vars_map["machine_code6"] = ""
    flow["variables"] = vars_map

    _replace_step(flow, "mk2_tool_clamp", _patch_tool_clamp)
    _replace_step(flow, "mk4_laser_mode", _drop_laser_tool_number_write)
    _replace_step(flow, "mk4_laser_visual", _drop_laser_tool_number_write)
    _replace_step(flow, "mk1_main_button", _main_button_patch)
    _replace_step(flow, "mk2_wp_address", _wp_address_patch)
    _replace_step(flow, "mk4_model_info", _model_info_patch)
    _replace_step(flow, "mk4_machine_name", _machine_name_patch)
    _replace_step(flow, "mk4_bt_config", _bt_config_patch)

    flow["steps"] = [
        _signal_patch(s) if any(a.get("operation") == "signal_check" for a in (s.get("actions") or [])) else s
        for s in flow["steps"]
    ]
    return flow


def main() -> None:
    parser = argparse.ArgumentParser(description="生成脚本 23 纯流程可导入 JSON（不写库）")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="读取底稿脚本 23 的数据库（只读）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 文件路径")
    args = parser.parse_args()

    conn = sqlite3.connect(str(Path(args.db).resolve()))
    row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    conn.close()
    if row is None:
        raise SystemExit("底稿数据库里没有 scripts.id=23")

    patched = build_definition(json.loads(row[0]))
    compiled = ref.compile_for_db(str(Path(args.db).resolve()), patched)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({
        "out": str(out), "bytes": out.stat().st_size, "steps": len(compiled["steps"]),
        "name": compiled["name"], "product_model": compiled.get("product_model"),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
