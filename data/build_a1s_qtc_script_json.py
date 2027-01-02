# -*- coding: utf-8 -*-
"""基于最新 ATC 整机功能初测 JSON 生成 QTC（快换手动手动夹刀）可导入 JSON。

QTC 与 ATC 的差异（按现场要求）：
1. 无线探针配对（mk2_wp_pair，含地址核对与按压信号自动判定）后不再做充电确认、不检测探针电压、不手写探针编号：
   - 删除 mk2_wp_charge、mk2_wp_voltage 两个测试项；
   - 删除 mk2_wp_pair 末尾 wp_sn 文本录入及 wp_id=${wp_sn} 赋值。
2. 松刀夹刀全部改为弹窗让员工自行手动操作（QTC 手动快换，不发 自动夹刀指令/自动松刀指令 自动拉刀/松刀指令）：
   - 主轴前段自动判刀（读 tool.number）逻辑保留，但三个分支内的松/拉刀动作改为手动弹窗：
     * 已是 T1：零弹窗只读复核直接过（无需松/夹刀）；
     * 空刀（-1）：先弹窗请员工手动装入 T1 并手动夹紧 → 点继续后脚本仅标刀号 1 + 回读核验 + 轻拉确认；
     * 非 T1 带刀：先退激光模式 → 弹窗请员工手动松刀取下当前刀/模块 → 标 -1 → 弹窗请员工手动装 T1 夹紧 → 标 1 + 回读 + 轻拉确认。
   - 主轴松 T1、装有线探针 T0、松 T0 装激光模块 T8888、松激光装 T1、收尾松 T1 等换刀项同步改为手动操作弹窗 + 刀号标记与回读核验。
3. 其它规则与最新 ATC 完全一致：固件先校验版本按需升级（内置进度条）、SD 使用包内 machine_files/A1S（01.02 版 61 个文件，
   Tests_A1SQ 含新增 TANZHEN.nc 与 led-fatigue-test-a1s.nc）核对按需同步（设备端 MD5 断言）、
   LED 疲劳红灯一直亮到判定后再停机关灯（NC 由 SD 同步步骤上传到 /sd/gcodes/Examples/Tests_A1SQ/，play 用包内相对路径兜底）、取掉单独上盖信号项、探针地址后5位非零规则自动写入无人工输入、SN 与机器名取末 6 位
   （QTC 机器名前缀 Makera_A1SQTC_，与原 _set_machine_name 的 QTC 命名前缀一致）、电脑自动连热点、弹窗彩色高亮。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

import update_a1s_initial_flow as ref  # noqa: E402


TF_SOURCE_ROOT = Path(os.environ.get("A1S_QTC_TF_SOURCE_ROOT", str(ROOT / "machine_files" / "A1S")))
TF_REMOTE_ROOT = "/sd"
QTC_SD_BATCH_FILES = 14
#: LED 疲劳 NC 在 QTC 源树 machine_files/A1S 的 Tests_A1SQ 下（对应 ATC 的 Tests_A1SA），设备端路径 = SD 同步步骤的上传目标
LED_NC_NAME = "led-fatigue-test-a1s.nc"
QTC_LED_NC_DIR = "gcodes/Examples/Tests_A1SQ"
QTC_LED_NC_REMOTE = f"{TF_REMOTE_ROOT}/{QTC_LED_NC_DIR}/{LED_NC_NAME}"
QTC_LED_NC_LOCAL = f"machine_files/{TF_SOURCE_ROOT.name}/{QTC_LED_NC_DIR}/{LED_NC_NAME}"


def build_qtc_sd_steps() -> list[dict[str, Any]]:
    """QTC 使用 machine_files/A1S 源目录的全部文件（01.02 版为 61 个）映射到机器 /sd（非 .md5 文件先传，.md5 最后写）。"""
    root = TF_SOURCE_ROOT
    if not root.is_dir():
        raise SystemExit(f"找不到 QTC TFcard 源目录：{root}")
    files = [p for p in root.rglob("*") if p.is_file()]
    files.sort(key=lambda p: (".md5" in p.relative_to(root).parts, p.relative_to(root).as_posix()))
    manifest: list[dict[str, Any]] = []
    for f in files:
        rel = f.relative_to(root).as_posix()
        data = f.read_bytes()
        manifest.append({
            "rel": rel,
            "local_path": f"machine_files/{root.name}/{rel}",
            "remote_path": f"{TF_REMOTE_ROOT}/{rel}",
            "size": len(data),
            "md5": hashlib.md5(data).hexdigest(),
        })

    dirs: set[str] = set()
    for m in manifest:
        parts = m["rel"].split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:idx]))
    sorted_dirs = sorted(dirs, key=lambda d: (d.count("/"), d))

    prep_actions: list[dict[str, Any]] = [
        ref._exec("tfcard_check", {"path": TF_REMOTE_ROOT, "label": "QTC TF卡挂载检测", "timeout_ms": 8000}, save_as="tfcard_mount"),
        ref._p("${tfcard_mount.summary}", "TF卡挂载预检（QTC A1S 模板）"),
        ref._a("tfcard_mount.ok", "equals", True, "TF 卡未挂载或读取失败：请确认卡已插入且格式化为 FAT32"),
    ]
    for idx, d in enumerate(sorted_dirs, 1):
        prep_actions.append({"type": "send", "data": f"mkdir {TF_REMOTE_ROOT}/{d}", "encoding": "text"})
        if idx % 6 == 0:
            prep_actions.append({"type": "sleep", "duration_ms": 50})
    prep_actions += [
        {"type": "sleep", "duration_ms": 500},
        ref._exec("list_files", {"path": TF_REMOTE_ROOT, "detailed": True, "timeout_ms": 15000}, save_as="sd_root_ls"),
        ref._p("QTC TF 卡目录补齐指令已下发并排空应答（目录已存在不影响核对）", "SD目录准备结果"),
        {"type": "set", "variable": "sd_prep_done", "value": "TF卡挂载正常且目录已就绪"},
        ref._a("sd_prep_done", "equals", "TF卡挂载正常且目录已就绪", "SD 目录准备失败"),
    ]
    steps: list[dict[str, Any]] = [_test_step("mk1_sd_prepare", "TF卡挂载检测与目录准备（QTC）", prep_actions, timeout_ms=90000, retry_ask=False)]

    batches = [manifest[i:i + QTC_SD_BATCH_FILES] for i in range(0, len(manifest), QTC_SD_BATCH_FILES)]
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
            actions.append(ref._a(f"${{{var}.device_md5}}", "equals", m["md5"], f"{m['rel']} 设备端回读 MD5 与 QTC 源文件不一致"))
            actions.append(ref._a(f"{var}.size", "equals", m["size"], f"{m['rel']} 文件字节数与 QTC 源文件不一致"))
            details.append(f"{m['rel'].split('/')[-1]}:${{{var}.skipped}}")
        actions.append(ref._p(
            "（True=卡内已有且MD5一致未上传，False=缺失或不一致已上传并复核）" + "；".join(details),
            "文件核对与同步明细",
        ))
        concl = f"{len(batch)}个文件MD5与QTC源一致"
        actions.append({"type": "set", "variable": "sd_batch_ok", "value": concl})
        actions.append(ref._a("sd_batch_ok", "equals", concl, f"QTC SD 文件同步第 {bi} 批核对失败"))
        steps.append(_test_step(f"mk1_sd_sync_{bi:02d}", f"QTC TF卡文件核对与按需同步（{bi}/{nb}）", actions, timeout_ms=600000))
    return steps


DEFAULT_DB = ROOT / "src" / "data" / "testsystem.db"
DEFAULT_OUT = ROOT / "data" / "Makera A1S QTC机型整机功能初测.json"


def _pre(sid: str, spindle_stop: bool = True) -> list[dict[str, Any]]:
    acts = [
        ref._exec("unlock"),
        ref._wf("state", "equals", "Idle", timeout_ms=15000, poll_ms=40, save_as=f"{sid}_ready"),
        ref._a(f"{sid}_ready.state", "equals", "Idle", "进入本项前设备应处于 Idle（有报警/急停请先处理）"),
    ]
    if spindle_stop:
        acts += [
            ref._wf("spindle.current", "lte", 50, timeout_ms=15000, poll_ms=40, save_as=f"{sid}_sp0"),
            ref._a(f"{sid}_sp0.spindle.current", "lte", 50, "操作主轴/刀具前主轴转速应降到 50 rpm 以下"),
        ]
    return acts


def _end(sid: str) -> list[dict[str, Any]]:
    return ref._end(sid, timeout_ms=10000)


def _mark_tool(tool: int, tag: str) -> list[dict[str, Any]]:
    w = f"{tag}_tw"
    return [
        ref._exec("set_tool_number", {"tool": tool}),
        ref._wf("tool.number", "equals", tool, timeout_ms=8000, poll_ms=40, save_as=w),
        ref._a(f"{w}.tool.number", "equals", tool, f"刀号标记后回读应为 {tool}（与手动装夹标记一致）"),
    ]


def _confirm(message: str, detail: str) -> dict[str, Any]:
    return {"type": "confirm", "message": message, "detail": detail}


def _test_step(sid: str, name: str, actions: list[dict[str, Any]], timeout_ms: int = 180000, retry_ask: bool = True) -> dict[str, Any]:
    s: dict[str, Any] = {
        "type": "test", "id": sid, "name": name, "protocol": "carvera",
        "timeout_ms": timeout_ms, "retries": 0, "on_fail": "stop", "actions": actions,
    }
    if retry_ask:
        s["retry_ask"] = True
    assert len(actions) <= 50, (sid, len(actions))
    return s


def _manual_loose_confirm(text: str, detail_extra: str = "") -> dict[str, Any]:
    return _confirm(
        text,
        "[yellow]QTC 为手动快换机型，脚本不执行自动松刀[/yellow]，请员工自行手动操作松刀并取下刀具/模块。"
        f"{detail_extra}完成取下动作后再点【继续】，脚本只同步标记刀号并回读核验。",
    )


def _manual_clamp_confirm(text: str, detail_extra: str = "") -> dict[str, Any]:
    return _confirm(
        text,
        "[yellow]QTC 为手动快换机型，脚本不执行自动夹刀[/yellow]，请员工自行手动装入并手动夹紧。"
        f"{detail_extra}确认已夹紧后再点【继续】，脚本只同步标记刀号并回读核验。",
    )


def build_tool_steps() -> dict[str, dict[str, Any]]:
    t_loose = _test_step("mk2_tool_loose", "主轴手动松刀：取下钨钢棒 T1", [
        *_pre("mk2_tool_loose"),
        _manual_loose_confirm("**请手动松刀并取下钨钢棒 T1**\n取下后点【继续】（脚本不自动松刀）"),
        *_mark_tool(-1, "q_tc_loose"),
        *_end("mk2_tool_loose"),
    ])

    probe_install = _test_step("mk1_probe_install", "手动装刀：有线探针 T0", [
        *_pre("mk1_probe_install"),
        _manual_clamp_confirm("**请手动装入有线探针 T0 并手动夹紧**\n夹紧后点【继续】（脚本不自动夹刀）", "探针插到底后再夹紧。"),
        *_mark_tool(0, "q_tp_tool"),
        ref._exec("tool_sensor_power_off", {"timeout_ms": 5000}),
        ref._exec("status", {"timeout_ms": 8000}, save_as="q_tp_st"),
        ref._a("q_tp_st.tool.number", "equals", 0, "装 T0 后刀号回读应为 0"),
        ref._a("q_tp_st.laser.mode", "equals", 0, "装探针前 laser.mode 应为 0（非激光模式）"),
        *_end("mk1_probe_install"),
    ])

    laser_tool = _test_step("mk4_laser_tool", "手动安装激光模块（手动松 T0 夹激光）", [
        *_pre("mk4_laser_tool"),
        _manual_loose_confirm("**请手动松刀并取下有线探针 T0**\n取下后点【继续】"),
        *_mark_tool(-1, "q_lt_loose"),
        _manual_clamp_confirm("**请手动装入激光模块并手动夹紧**\n夹紧后点【继续】（标记 T8888）", "激光模块插到底后手动夹紧。"),
        *_mark_tool(8888, "q_lt_tool"),
        {
            "type": "input", "variable": "judge_laser_clamp", "input_mode": "yes_no",
            "message": "轻晃激光模块确认：是否夹紧无松动？",
            "detail": "手动夹紧与刀号 T8888 回读后，请轻晃激光模块确认无松动、无碰线：稳固选【是】；松动选【否】（选否可重新手动夹紧后重测）。",
        },
        ref._a("judge_laser_clamp", "equals", 1, "激光模块手动夹紧核验不合格（选为「否」）"),
        ref._exec("status", {"timeout_ms": 8000}, save_as="q_lt_st"),
        ref._a("q_lt_st.laser.mode", "equals", 0, "安装完激光模块后当前 laser.mode 应为 0（未进入激光模式）"),
        *_end("mk4_laser_tool"),
    ], timeout_ms=240000)

    led_tool = _test_step("mk2_led_tool", "手动换装疲劳刀具（松激光装 T1）", [
        *_pre("mk2_led_tool"),
        _manual_loose_confirm("**请手动松刀并取下激光模块**（收好电源线）\n取下后点【继续】"),
        *_mark_tool(-1, "q_led_loose"),
        _manual_clamp_confirm("**请手动装入钨钢棒 T1 并手动夹紧**\n夹紧后点【继续】"),
        *_mark_tool(1, "q_led_t1"),
        ref._exec("status", {"timeout_ms": 8000}, save_as="q_led_st"),
        ref._a("q_led_st.laser.mode", "equals", 0, "疲劳前 laser.mode 应为 0"),
        ref._a("q_led_st.laser.test", "equals", 0, "疲劳前 laser.test 应为 0"),
        ref._a("q_led_st.tool.number", "equals", 1, "疲劳前刀号应为 1（T1）"),
        *_end("mk2_led_tool"),
    ], timeout_ms=240000)

    finish = _test_step("mk4_finish_install", "收尾手动松刀与外观恢复", [
        *_pre("mk4_finish_install"),
        _manual_loose_confirm("**请手动松刀并取下主轴上的钨钢棒 T1**\n取下后点【继续】"),
        *_mark_tool(-1, "q_fin_tool"),
        _confirm("**请装回钣金并整机重新上电**\n全部完成后点【继续】",
                 "取下 T1 收好后，按工艺拆下 5 轴驱动工装并装回钣金，再整机断电重上电；机器启动完成后再点【继续】，下一项自动回零。"),
        ref._wf("state", "equals", "Idle", timeout_ms=120000, poll_ms=50, save_as="fin_install_idle"),
        ref._a("fin_install_idle.state", "equals", "Idle", "重新上电后机器应在 120 秒内恢复 Idle（请确认已上电）"),
    ])

    # 主轴自动判刀分支中的两个装刀分支改手动
    empty_clamp = _test_step("sp_tool_empty_clamp", "空刀手动装 T1（提示后员工夹紧）", [
        ref._p("自动判定主轴为空刀（刀号 -1）：QTC 手动装刀，先提示员工操作", "空刀分支"),
        _manual_clamp_confirm("**主轴当前为空刀（刀号-1）：请手动装入 T1**\n手动夹紧后点【继续】（脚本不自动夹刀）"),
        *_mark_tool(1, "q_ec_tool"),
        {
            "type": "input", "variable": "judge_empty_clamp", "input_mode": "yes_no",
            "message": "轻拉钨钢棒：是否夹紧无松动异响？",
            "detail": "手动装刀夹紧后请轻拉钨钢棒确认机械夹紧：拉不出、无松动异响选【是】；拉得动或有异响选【否】（选否可重新手动装夹后重测）。",
        },
        ref._a("judge_empty_clamp", "equals", 1, "T1 手动装夹轻拉核验不合格"),
        *_end("sp_tool_empty_clamp"),
    ])

    switch_clamp = _test_step("sp_tool_switch_clamp", "非 T1 手动换刀（手动松旧刀装 T1）", [
        ref._p("自动判定主轴已带非 T1 刀具/模块（刀号非 1 且非 -1）：先确保退出激光模式，再弹窗请员工手动换 T1", "换刀分支"),
        ref._exec("laser_exit", {"timeout_ms": 8000}),
        ref._wf("laser.mode", "equals", 0, timeout_ms=8000, poll_ms=40, save_as="q_sc_laser_off"),
        ref._a("q_sc_laser_off.laser.mode", "equals", 0, "手动换刀前 laser.mode 应为 0"),
        _manual_loose_confirm("**主轴上不是 T1：请手动松刀取下当前刀具**\n取下后点【继续】"),
        *_mark_tool(-1, "q_sc_loose"),
        _manual_clamp_confirm("**请手动装入钨钢棒 T1 并手动夹紧**\n夹紧后点【继续】"),
        *_mark_tool(1, "q_sc_tool"),
        {
            "type": "input", "variable": "judge_switch_clamp", "input_mode": "yes_no",
            "message": "轻拉钨钢棒：是否夹紧无松动异响？",
            "detail": "手动换 T1 夹紧后请轻拉钨钢棒确认无松动异响：合格选【是】，不合格选【否】。",
        },
        ref._a("judge_switch_clamp", "equals", 1, "手动换 T1 轻拉核验不合格"),
        *_end("sp_tool_switch_clamp"),
    ], timeout_ms=240000)

    return {
        "mk2_tool_loose": t_loose, "mk1_probe_install": probe_install, "mk4_laser_tool": laser_tool,
        "mk2_led_tool": led_tool, "mk4_finish_install": finish,
        "sp_tool_empty_clamp": empty_clamp, "sp_tool_switch_clamp": switch_clamp,
    }


def _replace_test_nodes(nodes: list[dict[str, Any]], replacements: dict[str, dict[str, Any]], drop_ids: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for n in nodes:
        sid = n.get("id")
        if n.get("type", "test") == "test":
            if sid in drop_ids:
                continue
            out.append(replacements.get(sid, n))
        elif n.get("type") == "condition":
            n = dict(n)
            n["then"] = _replace_test_nodes(n.get("then") or [], replacements, drop_ids)
            n["else"] = _replace_test_nodes(n.get("else") or [], replacements, drop_ids)
            out.append(n)
        else:
            out.append(n)
    return out


def build_qtc_definition(atc_def: dict[str, Any]) -> dict[str, Any]:
    flow = copy.deepcopy(atc_def)
    flow["name"] = "Makera A1S QTC机型整机功能初测"
    flow["product_model"] = "05-MA_A1S"
    flow["station_code"] = "001"

    vars_map = dict(flow.get("variables") or {})
    vars_map.pop("wp_sn", None)
    vars_map.pop("wp_id", None)
    flow["variables"] = vars_map

    replacements = build_tool_steps()
    drop_ids = {"mk2_wp_charge", "mk2_wp_voltage"}

    new_steps: list[dict[str, Any]] = []
    for s in flow["steps"]:
        sid = s.get("id")
        if sid in drop_ids:
            continue
        if sid == "mk2_wp_pair":
            s = dict(s)
            s["actions"] = [
                a for a in s["actions"]
                if not (a.get("variable") == "wp_sn" or a.get("variable") == "wp_id" or "wp_sn" in json.dumps(a, ensure_ascii=False))
            ]
            s["name"] = "无线探针配对与触发验证（QTC）"
            new_steps.append(s)
            continue
        new_steps.append(s)
    flow["steps"] = _replace_test_nodes(new_steps, replacements, set())

    # 已在主轴 T1 分支的文案按 QTC 手动松夹刀措辞调整
    t1_node = next(n for n in flow["steps"] if n.get("id") == "cond_spindle_is_t1")
    t1_step = t1_node["then"][0]
    t1_step["name"] = "T1 已在主轴：免松刀免夹刀核验"
    for a in t1_step["actions"]:
        if a.get("type") == "print":
            a["value"] = "主轴已带 T1（刀号=1，非激光模式）：无需手动松刀/夹刀，直接进入主轴测试"
        if a.get("type") == "set" and a.get("variable") == "sp_tool_branch_msg":
            a["value"] = "已带 T1：直接核验通过"
        if a.get("type") == "assert" and a.get("actual") == "sp_tool_branch_msg":
            a["expected"] = "已带 T1：直接核验通过"

    # SD 卡核对与按需同步改用 QTC 的 machine_files/A1S 源目录（01.02 版 61 个文件）
    qtc_sd_steps = build_qtc_sd_steps()
    kept_steps: list[dict[str, Any]] = []
    sd_insert_idx = None
    for s in flow["steps"]:
        sid = str(s.get("id") or "")
        if sid == "mk1_sd_prepare" or sid.startswith("mk1_sd_sync_"):
            if sd_insert_idx is None:
                sd_insert_idx = len(kept_steps)
            continue
        kept_steps.append(s)
    if sd_insert_idx is None:
        raise RuntimeError("底稿流程中找不到 SD 同步块位置")
    kept_steps[sd_insert_idx:sd_insert_idx] = qtc_sd_steps
    flow["steps"] = kept_steps

    # LED 疲劳 play 跟着 TF 卡源树改指 QTC 的 Tests_A1SQ（ATC 底稿指向 Tests_A1SA）
    _retarget_led_nc_to_qtc(flow)

    # 机器名前缀改为 QTC：Makera_A1SQTC_<SN末6位>（含 mn_set / bt_expected / summary 等）
    flow = _replace_prefix_strings(flow)
    return flow


def _retarget_led_nc_to_qtc(flow: dict[str, Any]) -> None:
    """LED 疲劳 play 的设备路径与 local_path 改为 QTC 源树 Tests_A1SQ 下的同名文件（幂等，其它参数保持原值）。

    led-fatigue-test-a1s.nc 随 machine_files/A1S/gcodes/Examples/Tests_A1SQ 内置进包，mk1_sd_sync_* 按 MD5 同步到
    /sd/gcodes/Examples/Tests_A1SQ/；全流程由同步步骤保证文件在卡上，局部补测只跑本项时 play 按 local_path 从包内补传。
    """
    for step in flow["steps"]:
        if step.get("id") != "mk2_led_fatigue":
            continue
        for a in step["actions"]:
            if a.get("operation") == "play":
                params = dict(a.get("params") or {})
                params["path"] = QTC_LED_NC_REMOTE
                params["local_path"] = QTC_LED_NC_LOCAL
                a["params"] = params


def _replace_prefix_strings(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _replace_prefix_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_replace_prefix_strings(v) for v in obj]
    if isinstance(obj, str):
        return obj.replace("Makera_A1SATC", "Makera_A1SQTC")
    return obj


def load_unified_atc_from_db(db_path: str | Path) -> dict[str, Any]:
    import build_a1s_script23_tool_auto_json as atc_auto

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit(f"数据库 {db_path} 没有脚本 23 作为 ATC 统一母版")
    return atc_auto.build_definition(json.loads(row[0]))


def main() -> None:
    parser = argparse.ArgumentParser(description="基于 ATC 统一母版（默认数据库脚本 23）生成 QTC 手动换刀同步流程 JSON（不写库）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="读取 ATC 脚本 23 的数据库路径")
    parser.add_argument("--in-json", default=None, help="可选：指定 ATC 底稿 JSON 路径；不填则直接读数据库脚本 23")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 QTC JSON 路径")
    args = parser.parse_args()

    if args.in_json:
        atc_def = json.loads(Path(args.in_json).read_text(encoding="utf-8"))
    else:
        atc_def = load_unified_atc_from_db(args.db)
    qtc = build_qtc_definition(atc_def)
    compiled = ref.compile_for_db(args.db, qtc)
    compiled["name"] = qtc["name"]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({
        "out": str(out), "bytes": out.stat().st_size, "top_nodes": len(compiled["steps"]),
        "name": compiled["name"], "product_model": compiled.get("product_model"),
        "station_code": compiled.get("station_code"),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
