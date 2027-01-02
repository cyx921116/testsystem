# -*- coding: utf-8 -*-
"""统一生成 ATC / QTC 整机功能初测 JSON（同源派生，避免旧高亮版/v016 版与数据库母版分叉）。

ATC 统一版口径（来自 build_a1s_script23_tool_auto_json.build_definition）：
- 新文件：machine_files/A1SATC 64 文件 MD5 按需同步（含 Tests_A1SA 的 TANZHEN.nc 与 led-fatigue-test-a1s.nc）+ 包内固件聚合包 machine_files/firmware-v0.0.14.0.0.10.bin；
- 新名字命名：Makera_A1SATC_<SN末6位>（wifi.machine_name 写入回读、softap 刷新、断电验证蓝牙广播 MK_Makera_A1SATC_<SN末6位>、蓝牙配网与自动连热点）；
- 自动换刀：主轴带刀自动检测 + 三路 condition 分支（已带 T1 免换刀 / 空刀提示后 M490.1 / 非 T1 先 M490.2 再换 T1 M490.1）及后续自动松拉刀链；
- 提示高亮与安全警示：**加粗**、[yellow]/[green]/[red] 彩色标签 + 12-30 红色安全警示弹窗、cleanup_actions、mk4_camera_scale 取景 manual_jog；
- LED 疲劳红灯保持到人工判定后再停机关灯；LED 疲劳 NC 随包内置在 Tests_A1SA，play 指向同步后的 /sd/gcodes/Examples/Tests_A1SA/ 路径；6 个摄像头项带 v0.17 算法建议 inspect 配置。

QTC 同步版口径（由上面生成的 ATC 统一版直接派生）：
- 换刀全部改为弹窗提示员工手动松/夹刀（无任何 M490/M841/M842 自动松拉刀或自动换刀指令）；
- 无探针充电：删除 mk2_wp_charge / mk2_wp_voltage / wp_sn 编号输入；
- 其他内容（新文件 61 项 machine_files/A1S（Tests_A1SQ 含 TANZHEN.nc 与 led-fatigue-test-a1s.nc）、下划线机器名前缀 Makera_A1SQTC_、蓝牙配网、高亮提示、安全警示、LED 规则（play 指向 Tests_A1SQ）、摄像头 inspect）与 ATC 统一版一致。

用法（须用 .venv 解释器，避免 update_a1s_initial_flow 子进程重入）：
    .venv/Scripts/python.exe data/build_unified_atc_qtc_flows.py --apply-db --mirror-burner
    .venv/Scripts/python.exe data/build_unified_atc_qtc_flows.py --apply-db --named-dist   # 另出按内容命名的导入副本到 dist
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
import build_a1s_script23_tool_auto_json as atc_auto  # noqa: E402
import build_a1s_qtc_script_json as qtc_builder  # noqa: E402

ATC_NAME = "Makera A1S ATC机型整机功能初测"
QTC_NAME = "Makera A1S QTC机型整机功能初测"
DEFAULT_DB = ROOT / "src" / "data" / "testsystem.db"
#: 按内容命名的导入副本目录（文件名 = JSON 内部 name，便于在软件里直接导入区分；内容除 name 外与 data/ 母版完全一致）
NAMED_DIST_DIR = ROOT / "dist" / "最新流程脚本_20261231_按内容命名"
NAMED_DIST_NAMES = {
    ATC_NAME: f"{ATC_NAME}（自动换刀·高亮提示·新文件同步·下划线命名）",
    QTC_NAME: f"{QTC_NAME}（手动换刀弹窗·无探针充电·新文件同步·下划线命名）",
}


def build_pair(db_path: str | Path = DEFAULT_DB) -> tuple[dict[str, Any], dict[str, Any]]:
    db_path = str(Path(db_path).resolve())
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit(f"数据库 {db_path} 中找不到 ATC 母版 scripts.id=23")
    atc_compiled = ref.compile_for_db(db_path, atc_auto.build_definition(json.loads(row[0])))
    atc_compiled["name"] = ATC_NAME

    qtc_flow = qtc_builder.build_qtc_definition(atc_compiled)
    qtc_compiled = ref.compile_for_db(db_path, qtc_flow)
    qtc_compiled["name"] = QTC_NAME
    return atc_compiled, qtc_compiled


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _upsert_script(db_path: Path, flow_name: str, fallback_id: int, compiled: dict[str, Any]) -> dict[str, Any]:
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master
    from testsystem.utils import json_dumps, utc_now

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT id, version, definition_json FROM scripts WHERE name = ? AND deleted_at IS NULL ORDER BY id LIMIT 1",
            (flow_name,),
        ).fetchone()
    finally:
        conn.close()
    target_id = int(row[0]) if row else fallback_id
    if row and json.loads(row[2]) == compiled:
        return {"script_id": target_id, "name": flow_name, "changed": False, "version": int(row[1])}
    if not row:
        raise SystemExit(f"数据库 {db_path} 中找不到脚本 {flow_name}，无法原地更新")

    raw_def = json.loads(row[2])
    backup = ref._backup_definition(db_path, target_id, flow_name, int(row[1]), raw_def, "unified-atc-qtc-flows")
    db = Database(str(db_path))
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(compiled["steps"]), utc_now(), target_id),
        )
        hub_master.enqueue_flow(connection, target_id)
    return {"script_id": target_id, "name": flow_name, "changed": True, "old_version": int(row[1]),
            "new_version": int(row[1]) + 1, "backup": str(backup)}


def main() -> None:
    parser = argparse.ArgumentParser(description="统一生成 ATC/QTC 整机功能初测（同源派生）")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--apply-db", action="store_true", help="原地更新数据库中的脚本 23 与 QTC 脚本（自动备份并升版本）")
    parser.add_argument("--mirror-burner", action="store_true", help="同步写入 D:\\烧录器 下对应 JSON")
    parser.add_argument("--named-dist", action="store_true",
                        help=f"同时输出按内容命名的导入副本到 {NAMED_DIST_DIR.relative_to(ROOT)}（文件名=内部 name）")
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    atc, qtc = build_pair(db_path)
    summary: dict[str, Any] = {"json": [], "db": []}

    repo_targets = [
        (ROOT / "data" / f"{ATC_NAME}.json", atc),
        (ROOT / "data" / f"{ATC_NAME}_自动装刀高亮版.json", atc),
        (ROOT / "data" / f"{QTC_NAME}.json", qtc),
    ]
    if args.named_dist:
        for flow in (atc, qtc):
            named = json.loads(json.dumps(flow, ensure_ascii=False))
            named["name"] = NAMED_DIST_NAMES[flow["name"]]
            repo_targets.append((NAMED_DIST_DIR / f"{named['name']}.json", named))
    burner_targets = [
        (Path(r"D:\烧录器") / f"{ATC_NAME}.json", atc),
        (Path(r"D:\烧录器") / f"{ATC_NAME}_自动装刀高亮版.json", atc),
        (Path(r"D:\烧录器") / f"{QTC_NAME}.json", qtc),
    ]
    for path, data in repo_targets + (burner_targets if args.mirror_burner else []):
        _write_json(path, data)
        summary["json"].append(str(path))

    if args.apply_db:
        summary["db"].append(_upsert_script(db_path, ATC_NAME, 23, atc))
        summary["db"].append(_upsert_script(db_path, QTC_NAME, 29, qtc))

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
