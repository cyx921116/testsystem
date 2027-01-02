# -*- coding: utf-8 -*-
"""由「Makera A1S ATC机型校准标定」（scripts.id=22）派生「Makera A1S QTC机型校准标定」可导入 JSON。

原则（按现场要求）：
1. 与 ATC 版完全一致的部分原样保留：相同的 42 个顶层节点顺序、相同的测量项 ID/名称/动作（精度判限、
   200 转径向跳动、Z 垂直度、6 向回差、平行度、归零重复、4/5 轴、电机阻挡、手动对刀器、锚点 1、
   有线探针 5 次精度、M376 直线度归档与复检、5×5 AutoLevel），相同的 13 个 `manual_jog` 手动对位弹窗
   与非换刀项的红色安全警示弹窗。
2. 仅把换刀相关部分改为 QTC 手动快换模式（参照项目 `build_a1s_qtc_script_json.py` 的手动换刀规范）：
   - 主轴刀号自动识别 detect 与三分支 `condition` 拓扑保留：读实时 `tool.number` 判「已是目标刀 / 空刀 / 其它刀」；
   - 已是目标刀分支：保持零弹窗只读复核刀号与 laser.mode/test=0，免换刀；
   - 空刀装目标刀分支：先确认百分表针退开/手离主轴 → 自动到间隙位停稳 → 红色手动夹紧警示 → 弹窗提示员工
     **手动装入并手动夹紧** → 员工点继续后脚本只下发 `set_tool_number`（M493.2T<n>，指定刀号标记，非换刀指令）
     并回读核验 → 员工轻拉/轻晃确认夹紧（yes_no）；
   - 带非目标刀分支：先退表离手确认到间隙位 → 先退激光模式（laser.mode=0）→ 红色手动松刀防坠警示 → 弹窗提示
     **手动松刀取下旧刀** → 标刀号 -1 → 弹窗提示**手动装入新刀并手动夹紧** → 标目标刀号 → 轻拉/轻晃夹紧核验；
   - 卸下加长棒 T3 转空刀同理改为提示员工手动松刀取棒 + 标 -1 + 夹头空置确认。
   全流程 **0 个 M490.1/M490.2 自动松拉刀指令、0 个 M6T 自动换刀指令、0 个 change_tool/drop_tool 操作**。
3. 输出为前端可直接导入的裸 `definition` JSON（带 `steps`），不改数据库脚本 23；本脚本默认只写 QTC JSON 文件。

用法：
    python data/build_a1s_qtc_calibration_flow.py
    python data/build_a1s_qtc_calibration_flow.py --json-out "data/Makera A1S QTC机型校准标定.json"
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

import update_a1s_atc_calibration_flow as atc_cal  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402
from a1s_safety_warnings import check_red_warning_message  # noqa: E402

QTC_FLOW_NAME = "Makera A1S QTC机型校准标定"
ATC_FLOW_NAME = "Makera A1S ATC机型校准标定"
DEFAULT_JSON_OUT = ROOT / "data" / f"{QTC_FLOW_NAME}.json"

_t, _exec, _wf, _a, _p = ref._t, ref._exec, ref._wf, ref._a, ref._p
_ready, _end, _spindle_stopped = ref._ready, ref._end, ref._spindle_stopped
_test, _yn_in, _goto_settle = atc_cal._test, atc_cal._yn_in, atc_cal._goto_settle

QTC_TOOL_PLAN_TEXT = (
    "QTC 手动快换流程用刀规划：T1(主轴径向跳动+夹头深出距离) → T3(垂直度左右/前后+自动对刀器回差) → "
    "空刀T-1(6向回差/平行度/归零重复/丝杆听声/4·5轴/电机阻挡/手动对刀器/Anchor1标定/刀架偏移) → "
    "T0有线探针(5次精度/M376直线度/X复检/5×5平整度)；脚本自动判当前刀号：已是目标刀免换刀、需换刀时弹窗提示员工手动快换并标记刀号"
)


def _mark_tool(tool: int, tag: str) -> list[dict]:
    w = f"{tag}_tw"
    return [
        _exec("set_tool_number", {"tool": tool}),
        _wf("tool.number", "equals", tool, timeout_ms=8000, save_as=w),
        _a(f"{w}.tool.number", "equals", tool, f"手动换刀后刀号标记回读应为 {tool}"),
    ]


def _red_confirm(message: str, detail: str) -> dict:
    check_red_warning_message(message)
    return {"type": "confirm", "message": message, "detail": detail}


def _laser_off_check(tag: str) -> list[dict]:
    return [
        _exec("laser_exit", {"timeout_ms": 8000}),
        _wf("laser.mode", "equals", 0, timeout_ms=8000, save_as=f"{tag}_laser_off"),
        _a(f"{tag}_laser_off.laser.mode", "equals", 0, "手动换刀前必须退出激光模式（laser.mode=0）"),
    ]


def _clamp_check_input(var: str, tool_no: int, label: str) -> tuple[list[dict], str]:
    is_probe = tool_no == 0
    if is_probe:
        msg = "**轻晃探针主体**（勿拉针尖）：是否夹紧无松动？"
        detail = (
            f"{label} 已手动装入并夹紧、刀号已标记为 T{tool_no}。请用手轻晃探针金属外壳（**切勿拉拽探针针尖**，防针尖弯折）："
            "夹持牢固无松动选【是】；有晃动/松动选【否】重新手动夹紧后再测。选否或确认不牢前请勿直接进行对刀下压。"
        )
    else:
        msg = "手动装夹后**轻拉刀具**：是否夹紧无松动？"
        detail = (
            f"{label} 已手动装入并夹紧、刀号已标记为 T{tool_no}。请轻拉刀具下端确认快换夹紧可靠："
            "拉不出且无松动异响选【是】；能拉动或有松旷感选【否】（选【否】会判本项不合格，可重测本项重新手动夹紧）。"
        )
    return _yn_in(var, msg, detail=detail), msg


def _qtc_empty_clamp_step(tag: str, target: int, label: str, load_detail: str) -> dict:
    sid = f"{tag}_empty_clamp_t{target}"
    judge_in, _ = _clamp_check_input(f"{tag}_manual_clamp_ok", target, label)
    return _test(sid, f"空刀手动装夹 {label}（员工手动夹紧）", [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{tag}_qtc_prep",
            "[green]QTC 手动快换准备[/green] **表针退开、手离主轴**后选【是】",
            detail="接下来脚本会把主轴移动到间隙位（安全换刀高度）方便手工操作。请先确认百分表针已离开主轴、双手已退出机内运动区域，选【是】后再自动移机。",
        ),
        *_goto_settle("clearance", f"{tag}_empty_clear", 60000),
        _red_confirm(
            "[red]【手动夹紧夹伤警示】快换夹头防夹手[/red]\n手指勿伸入夹头孔，托稳刀具再锁紧",
            f"{load_detail}\n\nQTC 为手动快换机型，脚本不发送任何自动松刀/拉刀指令。主轴已停在间隙位且处于停转 Idle 状态，请放心用手操作；"
            "但仍须注意快换夹头/锁紧螺母手动闭合时会夹持压紧：手指严禁伸入夹头内孔，手扶刀具外圆下部，插到底并锁紧到位。",
        ),
        {
            "type": "confirm",
            "message": f"**请手动装入 {label} 并手动夹紧**\n确认夹紧后点【继续】（标记刀号）",
            "detail": f"{load_detail}\n\n请员工按 QTC 快换机构说明把刀具插入主轴到底并**手动锁紧夹头**。确认已锁紧后点【继续】，"
                      f"脚本只把当前刀号标记为 T{target} 并回读核验，随后弹窗让你轻拉/轻晃确认夹紧度。",
        },
        *_mark_tool(target, f"{tag}_ec_tool"),
        *judge_in,
        *_laser_mode_idle_check(sid),
        *_end(sid),
    ], 360000, "stop")


def _laser_mode_idle_check(tag: str) -> list[dict]:
    st_var = f"{tag}_manual_st"
    return [
        _exec("status", {"timeout_ms": 8000}, st_var),
        _a(f"{st_var}.laser.mode", "equals", 0, "手动装夹后激光模式应为关闭（laser.mode=0）"),
        _a(f"{st_var}.laser.test", "equals", 0, "手动装夹后激光测试位应为关闭（laser.test=0）"),
    ]


def _qtc_switch_step(tag: str, target: int, label: str, load_detail: str) -> dict:
    sid = f"{tag}_switch_clamp_t{target}"
    sw = f"{tag}_qsw"
    judge_in, _ = _clamp_check_input(f"{tag}_manual_clamp_ok", target, label)
    return _test(sid, f"带非目标刀：手动松旧刀换 {label}", [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{tag}_qsw_prep",
            "[green]QTC 手动换刀准备[/green] **表针退开、手离主轴**后选【是】",
            detail="识别到主轴带的不是目标刀。先请确认百分表压针已退离主轴、双手离开运动区，选【是】后脚本才把主轴移到间隙位并确保退出激光模式。",
        ),
        *_goto_settle("clearance", f"{sw}_clear", 60000),
        *_laser_off_check(sw),
        _red_confirm(
            "[red]【手动松刀防坠警示】先扶稳旧刀再松[/red]\n托稳刀具下端，手指严禁入夹头孔",
            "QTC 手动快换需要先由员工手动松开主轴夹头。松刀前必须一手托住当前刀具/模块的下段外圆（防松开后直接掉下砸手或磕台面），"
            "另一只手操作快换锁紧机构；整个松刀与取刀过程手指都不要伸入夹头内孔或夹缝。",
        ),
        {
            "type": "confirm",
            "message": "**请手动松刀并取下旧刀/模块**\n取下后点【继续】（标记空刀）",
            "detail": "请员工自行手动松开主轴快换夹头，把旧刀具/模块从主轴上取下并放到安全位置，确认主轴夹头内已无刀具后点【继续】。"
                      "脚本不会发自动松刀指令，点继续后仅把当前刀号标记为空刀（T-1）并回读核验。",
        },
        *_mark_tool(-1, f"{sw}_empty"),
        _red_confirm(
            "[red]【手动装刀夹伤警示】装新刀锁紧防夹[/red]\n插到底手扶外侧，锁紧前远离夹头孔",
            f"即将请员工装入目标刀 {label}。装刀前再次确认夹头内无残留套环/杂物；{load_detail}",
        ),
        {
            "type": "confirm",
            "message": f"**请手动装入 {label} 并手动夹紧**\n确认夹紧后点【继续】（标记刀号）",
            "detail": f"{load_detail}\n\n请员工手动把 {label} 插入主轴插到底并按 QTC 快换机构手动夹紧锁固。确认已手动夹紧后点【继续】，"
                      f"脚本将刀号标记为 T{target} 并回读核验，接着弹窗做人工夹紧确认。",
        },
        *_mark_tool(target, f"{sw}_tool"),
        *judge_in,
        *_laser_mode_idle_check(sid),
        *_end(sid),
    ], 360000, "stop")


def _qtc_manual_unload_step() -> dict:
    sid = "empty_after_t3_do_loose"
    return _test(sid, "卸下加长棒 T3 转空刀：手动松刀并取下加长棒", [
        *_ready(sid),
        *_spindle_stopped(f"{sid}_sp0"),
        *_yn_in(
            f"{sid}_qun_prep",
            "[green]卸下加长棒准备[/green] **移开表针与双手**后选【是】到间隙位",
            detail="接下来主轴会移到间隙位（安全高度）供你手动卸棒。请先确认百分表针已退开、双手不在机内运动区，选【是】后继续。",
        ),
        *_goto_settle("clearance", f"{sid}_clear", 60000),
        *_laser_off_check(sid),
        _red_confirm(
            "[red]【卸长棒防坠夹伤警示】双手托稳防掉[/red]\n长棒较重，松刀时手远离夹头缝隙",
            "加长钨钢棒 T3 较长较重，手动松开快换夹头时若未托稳会直接坠落砸伤手或磕坏大理石/铝台面。请先用双手托住棒体外圆，"
            "再由辅助操作或换手稳住后松开夹头锁紧，全程手指勿伸入夹头孔。",
        ),
        {
            "type": "confirm",
            "message": "**请手动松刀并取下加长钨钢棒 T3**\n取棒收好后点【继续】（标记空刀）",
            "detail": "QTC 手动快换：请员工手动松开夹头、把加长钨钢棒 T3 取下收好放进保护套/托架。脚本不发自动松刀指令；"
                      "确认刀具已完全取出后点【继续】，脚本标记刀号为 T-1 并回读核验。",
        },
        *_mark_tool(-1, f"{sid}_empty"),
        *_yn_in(
            f"{sid}_removed_ok",
            "**确认夹头内已无任何刀具与遗留套环**后选【是】",
            detail="手动卸棒后目视确认主轴夹头内孔已空、无遗留套环或异物，确认后选【是】。随后进入三轴回差/平行度/归零等空刀测试窗口。",
        ),
        *_end(sid),
    ], 360000, "stop")


def _replace_print_values(step: dict, new_value_sub: str | None = None, full_value: str | None = None) -> dict:
    out = copy.deepcopy(step)
    for a in out.get("actions") or []:
        if a.get("type") == "print" and "M490" in str(a.get("value", "")):
            a["value"] = full_value if full_value is not None else new_value_sub
    for a in out.get("actions") or []:
        if a.get("type") == "assert" and "M490" in str(a.get("message", "")):
            a["message"] = "主轴刀号与激光模式状态应符合非激光测量要求"
    return out


def _map_nodes(nodes: list[dict], fn) -> list[dict]:
    out: list[dict] = []
    for n in nodes:
        if n.get("type") == "condition":
            c = dict(n)
            c["then"] = _map_nodes(n.get("then") or [], fn)
            c["else"] = _map_nodes(n.get("else") or [], fn)
            out.append(c)
        else:
            out.append(fn(n))
    return out


def build_qtc_calibration_flow(atc_flow: dict[str, Any]) -> dict[str, Any]:
    """把 ATC 校准标定流程（未编译或已编译 definition 均可）转换为 QTC 手动快换校准标定流程。"""
    flow = copy.deepcopy(atc_flow)
    flow["schema_version"] = 2
    flow["name"] = QTC_FLOW_NAME
    flow.setdefault("product_model", "05-MA_A1S")
    flow.setdefault("station_code", atc_flow.get("station_code", "002"))
    flow.setdefault("variables", {})
    flow.setdefault("subflows", {})
    flow.setdefault("max_retests", 10)
    flow.pop("disabled", None)

    specs = {
        1: ("t1_start", "默认钨钢棒 T1", "带套环默认钨钢棒 T1 插入主轴夹头插到底后锁紧。"),
        3: ("t3_mid", "加长钨钢棒 T3", "加长钨钢棒 T3 插到底并手动锁紧（百分表固定块不拆、表针先退开）。"),
        0: ("t0_probe", "有线探针 T0（Probe）",
            "**先取下夹头上的手动对刀器磁座（若有）**，再把有线探针 T0 插到底并手动夹紧、**接好探针信号线**（勿夹针尖）。"),
    }

    def convert(node: dict) -> dict:
        sid = str(node.get("id") or "")
        for target, (tag, label, load_detail) in specs.items():
            if sid == f"{tag}_empty_clamp_t{target}":
                return _qtc_empty_clamp_step(tag, target, label, load_detail)
            if sid == f"{tag}_switch_clamp_t{target}":
                return _qtc_switch_step(tag, target, label, load_detail)
            if sid == f"{tag}_already_t{target}":
                return _replace_print_values(
                    node,
                    full_value=f"主轴当前已是目标刀 {label}（刀号 T{target}），QTC 手动快换无需松/夹刀，直接核验进入测量",
                )
            if sid == f"{tag}_detect" and tag == "t1_start":
                out = copy.deepcopy(node)
                for a in out["actions"]:
                    if a.get("type") == "print" and a.get("label") == "全流程主轴用刀规划":
                        a["value"] = QTC_TOOL_PLAN_TEXT
                        a["label"] = "QTC 手动快换用刀规划"
                return out
        if sid == "empty_after_t3_do_loose":
            return _qtc_manual_unload_step()
        if sid == "empty_after_t3_already_empty":
            out = copy.deepcopy(node)
            for a in out["actions"]:
                if a.get("type") == "print":
                    a["value"] = "主轴已是空刀（刀号=-1）：QTC 无需手动松刀，直接进入后续空刀测试"
            return out
        if sid == "mk2_rotary_360":
            out = copy.deepcopy(node)
            for a in out["actions"]:
                if a.get("type") == "assert" and "由前置自动松刀保证" in str(a.get("message", "")):
                    a["message"] = "旋转轴测试前主轴必须为空刀 T-1（由前置卸刀节点保证）"
            return out
        return node

    flow["steps"] = _map_nodes(flow["steps"], convert)

    # 硬性防呆：QTC 全脚本不得残留任何自动松拉刀/自动换刀指令字样或指令操作
    blob = json.dumps(flow, ensure_ascii=False)
    assert "M490" not in blob, "QTC 流程仍残留 M490 自动松拉刀字样/指令"
    for st in atc_cal._iter_tests(flow["steps"]):
        for a in st.get("actions") or []:
            assert a.get("operation") not in ("change_tool", "drop_tool"), (st["id"], a)
            cmd = str((a.get("params") or {}).get("command", "")).strip().upper()
            assert not cmd.startswith("M6T"), (st["id"], cmd)
    return flow


def build_from_database(db_path: str | Path = ROOT / "src" / "data" / "testsystem.db") -> tuple[dict, dict]:
    """从当前数据库读取脚本 22 归属与脚本 23 去重基准，生成 ATC 权威版并派生 QTC 版，返回（编译后 QTC, 统计）。"""
    db_path = str(Path(db_path).resolve())
    conn = sqlite3.connect(db_path)
    try:
        row22 = conn.execute("SELECT definition_json FROM scripts WHERE id = 22").fetchone()
        row23 = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    finally:
        conn.close()
    if row22 is None or row23 is None:
        raise SystemExit("数据库缺少脚本 id=22 或 id=23")
    raw22 = json.loads(row22[0])
    raw23 = json.loads(row23[0])
    atc_json_path = ROOT / "data" / f"{ATC_FLOW_NAME}.json"
    if raw22.get("name") == ATC_FLOW_NAME:
        atc_source = raw22
    elif atc_json_path.is_file():
        atc_source = json.loads(atc_json_path.read_text(encoding="utf-8"))
    else:
        atc_source = raw22
    atc_transformed = atc_cal.transform_flow(atc_source, raw23)
    qtc_flow = build_qtc_calibration_flow(atc_transformed)
    compiled = atc_cal.compile_for_db(db_path, qtc_flow)
    return compiled, qtc_flow


def write_json(compiled: dict, path: str | Path = DEFAULT_JSON_OUT) -> str:
    return atc_cal.write_json_script(compiled, path)


def update_database(
    db_path: str | Path = ROOT / "src" / "data" / "testsystem.db",
    script_id: int = 22,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """把指定脚本（默认 id=22 原校准标定）原地升级为 QTC 手动快换校准标定，保留 uid/工站并入队 Hub 同步。"""
    from testsystem.compiler import lint_script
    from testsystem.hubsync import master as hub_master

    db_path = Path(db_path).resolve()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"数据库 {db_path} 中不存在 scripts.id={script_id}")

    pm = row["product_model"] or "05-MA_A1S"
    sc = row["station_code"] or ""
    atc_json_path = ROOT / "data" / f"{ATC_FLOW_NAME}.json"
    raw22_now = json.loads(row["definition_json"])
    if raw22_now.get("name") == ATC_FLOW_NAME:
        atc_source = raw22_now
    elif atc_json_path.is_file():
        atc_source = json.loads(atc_json_path.read_text(encoding="utf-8"))
    else:
        atc_source = raw22_now
    conn = sqlite3.connect(str(db_path))
    try:
        raw23 = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()[0]
    finally:
        conn.close()
    flow = build_qtc_calibration_flow(atc_cal.transform_flow(atc_source, json.loads(raw23)))
    flow["product_model"], flow["station_code"] = pm, sc
    compiled = atc_cal.compile_for_db(db_path, flow)
    warnings = lint_script(compiled)

    info = {
        "script_id": script_id, "name": compiled["name"], "product_model": pm, "station_code": sc,
        "old_version": int(row["version"]), "new_version": int(row["version"]) + 1,
        "step_count": len(compiled["steps"]), "lint_warnings": warnings, "dry_run": dry_run,
    }
    if dry_run:
        return info

    from testsystem.utils import utc_now

    now = utc_now()
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.replace(":", "").replace("-", "").replace(".", "")
    backup_path = backup_dir / f"script{script_id}-v{row['version']}-before-qtc-cal-{stamp}.json"
    backup_path.write_text(
        json.dumps({
            "id": script_id, "name": row["name"], "version": row["version"], "backed_up_at": now,
            "definition": json.loads(row["definition_json"]),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    info["backup"] = str(backup_path)

    with __import__("testsystem.database", fromlist=["Database"]).Database(db_path).transaction() as tconn:
        tconn.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (compiled["name"], pm, sc, json.dumps(compiled, ensure_ascii=False), len(compiled["steps"]), now, script_id),
        )
        hub_master.enqueue_flow(tconn, script_id)
    info["json_out"] = write_json(compiled, DEFAULT_JSON_OUT)
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="由 ATC 校准标定生成 QTC 手动换刀版校准标定 JSON；--apply-db 原地更新数据库校准脚本")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"))
    parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT))
    parser.add_argument("--apply-db", action="store_true", help="把数据库中指定脚本原地更新为 QTC 校准标定")
    parser.add_argument("--script-id", type=int, default=22, help="--apply-db 要原地更新的脚本 id（默认 22）")
    parser.add_argument("--dry-run", action="store_true", help="配合 --apply-db 只校验不落库")
    args = parser.parse_args()
    if args.apply_db:
        print(json.dumps(update_database(args.db, args.script_id, dry_run=args.dry_run), ensure_ascii=False, indent=2))
        return
    compiled, _ = build_from_database(args.db)
    out = write_json(compiled, args.json_out)
    from testsystem.compiler import lint_script
    num = sum(1 for t in atc_cal._iter_tests(compiled["steps"])
              for a in t["actions"] if a.get("type") == "input" and a.get("input_mode") != "yes_no")
    mj = sum(1 for t in atc_cal._iter_tests(compiled["steps"]) for a in t["actions"] if a.get("type") == "manual_jog")
    print(json.dumps({
        "name": compiled["name"], "product_model": compiled["product_model"],
        "station_code": compiled.get("station_code"), "top_level_nodes": len(compiled["steps"]),
        "number_inputs": num, "manual_jog": mj, "m490_count": 0,
        "lint_warnings": lint_script(compiled), "json_out": out,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
