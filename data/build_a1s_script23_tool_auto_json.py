# -*- coding: utf-8 -*-
"""生成脚本 23 自动判刀三路分支 + 彩色高亮提示的可导入 JSON（配合本次前端彩色高亮与分支行过滤）。

刀具自动逻辑（原生 condition 分支，执行台按 controls 隐藏未走分支预览行，不残留 PENDING）：
- 先只读 status 自动判主轴当前刀号 tool.number（无需人点）：
  * 已是 T1（tool.number == 1）：免打刀（M490.2 松刀）也免拉刀（M490.1 夹刀），只读复核 tool.number/laser.mode 后零弹窗直过；
  * 空刀（tool.number == -1）：先弹高亮提示让员工把钨钢棒 T1 插到底托稳点继续 → 再自动 M490.1 拉刀夹紧（空刀不做 M490.2 打刀）→ 标 T1 刀号回读 + 轻拉核验；
  * 非 T1 已带刀（如 T0、其它刀或激光刀 8888）：先确保退出激光模式 → 提示扶稳后 M490.2 松刀（打刀）并清刀号 → 提示换 T1 后 M490.1 拉刀并核验。
- 与后续全流程打刀/拉刀链核对：T1 贯穿 5k/10k/20k/24k/声音后由 mk2_tool_loose 松刀取下 → mk1_probe_install 拉刀装 T0 →
  mk4_laser_tool 松 T0 装激光拉刀标 8888 → 激光测试不打刀拉刀 → mk2_led_tool 松激光拉刀装 T1 → 收尾松 T1，无连续空松/重复拉刀。
- 彩色高亮：弹窗提示支持 **文字**（暖黄高亮）与 [red]/[orange]/[yellow]/[green]/[cyan]/[blue]...[/颜色] 标签，前端安全分段渲染。
- LED 疲劳 NC 随包内置：led-fatigue-test-a1s.nc 放在 machine_files/A1SATC/gcodes/Examples/Tests_A1SA（与 TANZHEN 等测试文件
  同目录），由 mk1_sd_sync_* 按 MD5 同步到机器 /sd/gcodes/Examples/Tests_A1SA/ 后再 play；play 的 local_path 用包内相对路径
  兜底（局部补测只跑本项也能补传），不再依赖开发机绝对路径或人工预置到 SD 卡根目录。
"""
from __future__ import annotations

import argparse
import copy
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

import update_a1s_initial_flow as ref  # noqa: E402
import build_a1s_script23_v016_json as base  # noqa: E402

DEFAULT_OUT = ROOT / "data" / "Makera A1S ATC机型整机功能初测_自动装刀高亮版.json"

#: LED 疲劳 NC 随 machine_files 内置进包（Tests_A1SA 与 TANZHEN 等测试文件同目录），设备端路径 = TF 卡同步步骤的上传目标
LED_NC_NAME = "led-fatigue-test-a1s.nc"
LED_NC_DIR = "gcodes/Examples/Tests_A1SA"
LED_NC_REMOTE = f"/sd/{LED_NC_DIR}/{LED_NC_NAME}"
LED_NC_LOCAL = f"machine_files/A1SATC/{LED_NC_DIR}/{LED_NC_NAME}"


def _m490_exec(command: str, save_as: str) -> list[dict[str, Any]]:
    wait_tag = save_as + "_idle"
    return [
        ref._exec("raw", {"command": command, "timeout_ms": 120000, "include_info": True}, save_as=save_as),
        ref._p(f"${{{save_as}}}", f"{command} 回显"),
        ref._a(f"${{{save_as}}}", "contains", "ok", f"{command} 未应答 ok，请检查主轴气压与打刀/拉刀机构"),
        ref._wf("state", "equals", "Idle", timeout_ms=30000, poll_ms=40, save_as=wait_tag),
        ref._a(f"{wait_tag}.state", "equals", "Idle", f"{command} 执行完成后主轴应回 Idle"),
    ]


def _set_tool_and_verify(tool: int, tag: str) -> list[dict[str, Any]]:
    w = tag + "_tw"
    return [
        ref._exec("set_tool_number", {"tool": tool}),
        ref._wf("tool.number", "equals", tool, timeout_ms=8000, poll_ms=40, save_as=w),
        ref._a(f"{w}.tool.number", "equals", tool, f"夹紧后刀号回读应为 T{tool}（刀号 {tool}）"),
    ]


def build_tool_branch_nodes() -> list[dict[str, Any]]:
    detect = {
        "type": "test", "id": "sp_tool_auto_detect", "name": "主轴带刀状态自动检测",
        "protocol": "carvera", "timeout_ms": 60000, "retries": 0, "on_fail": "stop",
        "actions": [
            *ref._ready("sp_tool_auto_detect"),
            ref._exec("status", {"timeout_ms": 8000}, save_as="sp_tool_pre"),
            ref._p("主轴当前刀号回读：${sp_tool_pre.tool.number}（-1=空刀，1=已装 T1，其它=非 T1 刀具/模块）", "带刀状态自动判定"),
            ref._a("sp_tool_pre.tool.number", "exists", message="未读到主轴刀号信息"),
            *ref._end("sp_tool_auto_detect"),
        ],
    }

    t1_ok = {
        "type": "test", "id": "sp_tool_already_t1", "name": "T1 已在主轴：免打刀免拉刀核验",
        "protocol": "carvera", "timeout_ms": 60000, "retries": 0, "on_fail": "stop",
        "actions": [
            ref._exec("status", {"timeout_ms": 8000}, save_as="sp_t1_st"),
            ref._a("sp_t1_st.tool.number", "equals", 1, "刀号复核应为 1（T1）"),
            ref._a("sp_t1_st.laser.mode", "equals", 0, "T1 主轴测试前 laser.mode 应为 0"),
            ref._a("sp_t1_st.laser.test", "equals", 0, "T1 主轴测试前 laser.test 应为 0"),
            ref._p("主轴已夹 T1（刀号=1，非激光模式）：不打刀（M490.2）、不重复拉刀（M490.1），零弹窗直接进入主轴测试", "带刀处理结论"),
            {"type": "set", "variable": "sp_tool_branch_msg", "value": "已带 T1：免打刀免拉刀直接测"},
            ref._a("sp_tool_branch_msg", "equals", "已带 T1：免打刀免拉刀直接测", "T1 已有刀逻辑核验未通过"),
            *ref._end("sp_tool_already_t1"),
        ],
    }

    empty_clamp = {
        "type": "test", "id": "sp_tool_empty_clamp", "name": "空刀装 T1：先提示再拉刀夹紧",
        "protocol": "carvera", "timeout_ms": 180000, "retries": 0, "on_fail": "stop", "retry_ask": True,
        "actions": [
            ref._p("判定结果：主轴当前为空刀（刀号 -1），执行装刀拉刀流程（不发 M490.2 空松刀）", "空刀分支"),
            {
                "type": "confirm",
                "message": "**请把钨钢棒 T1 插入主轴**插到底托稳\n点【继续】自动拉刀夹紧（M490.1）",
                "detail": "[green]当前已判定主轴为空刀[/green]，不需要先松刀（不发 M490.2）。请把钨钢棒 T1 插到底并用手托稳防掉落，确认插好后点【继续】，脚本自动发 [yellow]M490.1 拉刀夹紧[/yellow] 并标记刀号 T1、回读核验刀号。",
            },
            *_m490_exec("M490.1", "ec_clamp"),
            *_set_tool_and_verify(1, "ec_tool"),
            {
                "type": "input", "variable": "judge_empty_clamp", "input_mode": "yes_no",
                "message": "轻拉钨钢棒：是否夹紧无松动异响？",
                "detail": "M490.1 拉刀回显 ok 与刀号 T1 回读后，请轻拉钨钢棒确认机械夹紧：拉不出、无松动异响选【是】；拉得动或有异响选【否】（选否本项判失败，可取刀重装后重测）。",
            },
            ref._a("judge_empty_clamp", "equals", 1, "T1 机械夹紧人工轻拉核验不合格"),
            *ref._end("sp_tool_empty_clamp"),
        ],
    }

    switch_clamp = {
        "type": "test", "id": "sp_tool_switch_clamp", "name": "非 T1 已带刀：先松刀再换 T1 拉刀",
        "protocol": "carvera", "timeout_ms": 300000, "retries": 0, "on_fail": "stop", "retry_ask": True,
        "actions": [
            ref._p("判定结果：主轴已带非 T1 刀具/模块（刀号非 1 且非空刀 -1），先退激光模式 → 松刀 → 换 T1 拉刀", "换刀分支"),
            ref._exec("laser_exit", {"timeout_ms": 8000}),
            ref._wf("laser.mode", "equals", 0, timeout_ms=8000, poll_ms=40, save_as="sc_laser_off"),
            ref._a("sc_laser_off.laser.mode", "equals", 0, "换刀前须退出激光模式（laser.mode=0）"),
            {
                "type": "confirm",
                "message": "**主轴上当前不是 T1**，请扶稳刀具/模块\n点【继续】自动松刀（M490.2）",
                "detail": "[orange]当前主轴带有其它刀具或激光模块[/orange]，要换钨钢棒 T1 必须先松刀（打刀）。请先用手扶稳主轴上的刀具/模块防松脱掉落，再点【继续】执行 [yellow]M490.2 松刀[/yellow]。",
            },
            *_m490_exec("M490.2", "sc_loose"),
            ref._exec("set_tool_number", {"tool": -1}),
            ref._wf("tool.number", "equals", -1, timeout_ms=8000, poll_ms=40, save_as="sc_empty_chk"),
            ref._a("sc_empty_chk.tool.number", "equals", -1, "松刀后刀号应清为 -1（空刀标记）"),
            {
                "type": "confirm",
                "message": "**请取下旧刀收好，装入钨钢棒 T1 托稳**\n点【继续】自动拉刀夹紧",
                "detail": "确认主轴松刀且旧刀/模块已取下收好后，把钨钢棒 T1 插到底并托稳，点【继续】自动发 [yellow]M490.1 拉刀夹紧[/yellow] 并标记刀号 T1。",
            },
            *_m490_exec("M490.1", "sc_clamp"),
            *_set_tool_and_verify(1, "sc_tool"),
            {
                "type": "input", "variable": "judge_switch_clamp", "input_mode": "yes_no",
                "message": "轻拉钨钢棒：是否夹紧无松动异响？",
                "detail": "换 T1 拉刀完成后请轻拉钨钢棒核验夹紧力：拉不出、无松动异响选【是】；否则选【否】。",
            },
            ref._a("judge_switch_clamp", "equals", 1, "换刀后 T1 机械夹紧核验不合格"),
            *ref._end("sp_tool_switch_clamp"),
        ],
    }

    cond_empty = {
        "type": "condition", "id": "cond_spindle_empty", "name": "空刀还是其它刀判断",
        "condition": {"actual": "sp_tool_pre.tool.number", "operator": "equals", "expected": -1},
        "then": [empty_clamp], "else": [switch_clamp], "on_fail": "stop",
    }
    cond_t1 = {
        "type": "condition", "id": "cond_spindle_is_t1", "name": "T1 已夹紧判断",
        "condition": {"actual": "sp_tool_pre.tool.number", "operator": "equals", "expected": 1},
        "then": [t1_ok], "else": [cond_empty], "on_fail": "stop",
    }
    return [detect, cond_t1]


def _apply_colored_tags(flow: dict[str, Any]) -> None:
    replacements = {
        "先点【继续】，再按探针针尖保持约1秒后松开。": "**先点【继续】**，再按探针针尖 [yellow]保持约1秒[/yellow]后松开。",
        "先点【继续】，再按压对刀器保持约1秒后松开。": "**先点【继续】**，再按压对刀器 [yellow]保持约1秒[/yellow]后松开。",
        "先点【继续】，再按急停保持约1秒后旋开复位。": "**先点【继续】**，再按急停 [red]保持约1秒[/red]后旋开复位。",
        "先点【继续】，再按无线探针保持约1秒后松开。": "**先点【继续】**，再按无线探针 [yellow]保持约1秒[/yellow]后松开。",
        "先点【继续】，再触发扩展输入保持约1秒后恢复。": "**先点【继续】**，再触发扩展输入 [yellow]保持约1秒[/yellow]后恢复。",
        "配对成功后先点【继续】，再按探针保持约1秒后松开。": "配对成功后 **先点【继续】**，再按探针 [yellow]保持约1秒[/yellow]后松开。",
        "先点【继续】，再按主按钮约0.5秒后松开。": "**先点【继续】**，再按主按钮 [yellow]约0.5秒[/yellow]后松开。",
        "请整机断电 5 秒后重新上电\n（上电完成后点【继续】，仿真器直接点）": "[yellow]请整机断电 5 秒后重新上电[/yellow]\n**上电完成后再点【继续】**（仿真器直接点）",
        "请扶稳主轴上的钨钢棒 T1，点【继续】自动松刀。": "请**扶稳主轴上的钨钢棒 T1**，点【继续】自动松刀（M490.2）。",
        "请扶稳主轴上的有线探针 T0，点【继续】自动松刀。": "请**扶稳主轴上的有线探针 T0**，点【继续】自动松刀（M490.2）。",
        "请托稳激光模块并扶住电源线，点【继续】自动松刀。": "请**托稳激光模块并扶住电源线**，点【继续】自动松刀（M490.2）。",
    }
    for s in flow["steps"]:
        for a in s.get("actions") or []:
            m = a.get("message")
            if m in replacements and len(replacements[m]) <= 65:
                a["message"] = replacements[m]


def _patch_led_nc_bundled(flow: dict[str, Any]) -> None:
    """LED 疲劳 play 改用包内 machine_files 的 Tests_A1SA 路径（幂等）。

    led-fatigue-test-a1s.nc 已随 machine_files/A1SATC/gcodes/Examples/Tests_A1SA 内置进包，mk1_sd_sync_* 会把它按 MD5
    同步到 /sd/gcodes/Examples/Tests_A1SA/；play 的设备路径与 local_path 都指到同一位置：全流程由同步步骤保证文件在卡上，
    局部补测只跑本项时 play 也会按 local_path 从包内补传。其它参数（如 timeout_ms）保持原值。
    """
    for step in flow["steps"]:
        if step.get("id") != "mk2_led_fatigue":
            continue
        for a in step["actions"]:
            if a.get("operation") == "play":
                params = dict(a.get("params") or {})
                params["path"] = LED_NC_REMOTE
                params["local_path"] = LED_NC_LOCAL
                a["params"] = params


def _patch_led_fatigue(flow: dict[str, Any]) -> None:
    """LED 灯条疲劳红灯一直亮到判定结束：
    原流程 monitor_motion 到 120s 先自动 abort 停机并等回 Idle 才弹判定框，停机后红灯在收尾灭掉，提示却写仍亮红灯。
    改为 monitor_motion(stop_at_end=False, exit_check_led=False) 只计时观测、不停机不关自检灯；
    结束时补发一次幂等 check_led 确保红灯标志为开 → 弹人工判定（此时机器仍在跑、红灯仍亮）→
    判定后才发 abort 停加工、等回 Idle、发 check_led off，最后再按判定计 PASS/FAIL（选否也已安全停机关灯）。
    NC 文件为约 16 分钟纯 XY 轨迹且不含灯控指令，无需改动。
    """
    for step in flow["steps"]:
        if step.get("id") != "mk2_led_fatigue":
            continue
        actions = step["actions"]
        mon_idx = next(i for i, a in enumerate(actions) if a.get("operation") == "monitor_motion")
        head = actions[:mon_idx]
        mon_params = dict(actions[mon_idx]["params"])
        mon_params["stop_at_end"] = False
        mon_params["exit_check_led"] = False
        step["actions"] = head + [
            ref._exec("monitor_motion", mon_params, save_as="led_mon"),
            ref._p("疲劳计时观测满 2 分钟结束（末次状态 ${led_mon.final_state}）：未发停机指令，运动与红灯自检继续保持", "LED 疲劳观测状态"),
            ref._a("led_mon.ok", "truthy", "LED 疲劳 2 分钟观测中报警或未正常启动（停机码见打印记录，异常已由收尾自动停机关灯）"),
            {"type": "send", "data": "check_led", "encoding": "text"},
            {
                "type": "input", "variable": "judge_led_fatigue", "input_mode": "yes_no",
                "message": "2 分钟灯条老化全程亮红灯、显示是否正常？",
                "detail": "[green]现在机器仍在运行疲劳轨迹，灯条仍保持红灯点亮[/green]。请结合这 2 分钟观察结果判定：全程一直亮红灯、无灭段/闪烁/卡死选【是】；曾出现灭灯/闪烁/异常选【否】。点选后脚本会自动发 abort 停机、等回 Idle、再发 check_led off 关红灯，最后记录判定结果。",
            },
            {"type": "send", "data": "abort", "encoding": "text"},
            ref._wf("state", "equals", "Idle", timeout_ms=60000, poll_ms=200, save_as="led_ft_abort_idle"),
            ref._a("led_ft_abort_idle.state", "equals", "Idle", "判定后发送 abort 停机未在 60 秒内回 Idle，请检查机器状态"),
            {"type": "send", "data": "check_led off", "encoding": "text"},
            ref._a("judge_led_fatigue", "equals", 1, "LED 灯条老化目视不合格（人工判定选为「否」，机器与红灯已安全关闭）"),
        ]
        assert len(step["actions"]) <= 50, len(step["actions"])


def _apply_camera_inspect(flow: dict[str, Any]) -> None:
    from testsystem.camera_inspect import CAMERA_STEP_INSPECT_PROFILES

    by_id = {s.get("id"): s for s in flow.get("steps") or []}
    for sid, profile in CAMERA_STEP_INSPECT_PROFILES.items():
        st = by_id.get(sid)
        if not st:
            continue
        for a in st.get("actions") or []:
            if a.get("type") == "camera_view":
                a["inspect"] = profile
            elif a.get("operation") == "camera_snapshot":
                a.setdefault("params", {})["inspect"] = profile


def _refresh_sd_steps(flow: dict[str, Any]) -> None:
    """已建母版的 SD 同步步骤按当前 machine_files/A1SATC 目录重新生成（幂等）。

    母版里保留的 mk1_sd_prepare / mk1_sd_sync_* 是上次生成时的文件清单，之后往 machine_files 新增文件
    （如 01.02 的 TANZHEN.nc 与 led-fatigue-test-a1s.nc）必须靠这里刷进来，否则只跑统一生成器不会同步新文件。
    与 update_a1s_tf_upload_sources.patch_atc_flow 同口径：只替换这两个前缀的步骤，流程自己的 mk1_sd_reload 保留。
    """
    fresh = base.build_sd_steps()[:-1]  # 末尾的 mk1_sd_reload 不用，流程里已有自己的
    indices = [
        i for i, s in enumerate(flow["steps"])
        if str(s.get("id") or "") == "mk1_sd_prepare" or str(s.get("id") or "").startswith("mk1_sd_sync_")
    ]
    if not indices:
        return
    insert_at = indices[0]
    kept = [s for i, s in enumerate(flow["steps"]) if i not in set(indices)]
    flow["steps"] = kept[:insert_at] + fresh + kept[insert_at:]


def build_definition(raw: dict[str, Any]) -> dict[str, Any]:
    from a1s_safety_warnings import apply_safety_to_atc

    ids = {s.get("id") for s in raw.get("steps", [])}
    if "cond_spindle_is_t1" in ids and "mk2_tool_clamp" not in ids:
        flow = copy.deepcopy(raw)
        _refresh_sd_steps(flow)
    else:
        flow = base.build_definition(raw)
        steps = flow["steps"]
        idx = next(i for i, s in enumerate(steps) if s.get("id") == "mk2_tool_clamp")
        steps[idx:idx + 1] = build_tool_branch_nodes()
    _apply_colored_tags(flow)
    _patch_led_nc_bundled(flow)
    _patch_led_fatigue(flow)
    _apply_camera_inspect(flow)
    return apply_safety_to_atc(flow)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成脚本 23 自动判刀分支+彩色高亮 JSON（不写库）")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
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
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({
        "out": str(out), "bytes": out.stat().st_size,
        "top_steps": len(compiled["steps"]), "name": compiled["name"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
