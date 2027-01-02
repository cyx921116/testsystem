# -*- coding: utf-8 -*-
"""将 ATC / QTC 整机功能初测的上传源更新为项目内置 ``machine_files/``（随发布包与在线更新包分发）。

只替换流程里的 ``mk1_sd_prepare`` 与 ``mk1_sd_sync_*`` 步骤并把 ``firmware_upgrade.package_path`` 指向包内聚合包，
保留现有 ``mk1_sd_reload`` 及所有后续测试项不变：
- ATC 源文件：``machine_files/A1SATC``（64 个文件，含 Tests_A1SA 9 个），流程写相对路径 ``machine_files/A1SATC/...``
- QTC 源文件：``machine_files/A1S``（61 个文件，含 Tests_A1SQ 9 个、无 2 个 ATC 专用 atc-test 文件），流程写 ``machine_files/A1S/...``
- 聚合包：``machine_files/firmware-v0.0.14.0.0.10.bin``

用法：
    python data/update_a1s_tf_upload_sources.py --dry-run
    python data/update_a1s_tf_upload_sources.py --db src/data/testsystem.db
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

import update_a1s_initial_flow as ref  # noqa: E402
import build_a1s_script23_v016_json as atc_builder  # noqa: E402
import build_a1s_qtc_script_json as qtc_builder  # noqa: E402

ATC_FLOW_NAME = "Makera A1S ATC机型整机功能初测"
QTC_FLOW_NAME = "Makera A1S QTC机型整机功能初测"
FW_PACKAGE_REL = "machine_files/firmware-v0.0.14.0.0.10.bin"

REPO_JSON_TARGETS: list[tuple[Path, str]] = [
    (ROOT / "data" / f"{ATC_FLOW_NAME}.json", ATC_FLOW_NAME),
    (ROOT / "data" / f"{ATC_FLOW_NAME}_自动装刀高亮版.json", ATC_FLOW_NAME),
    (ROOT / "data" / f"{QTC_FLOW_NAME}.json", QTC_FLOW_NAME),
]

LOCAL_BURNER_JSON_TARGETS: list[tuple[Path, str]] = [
    (Path(r"D:\烧录器") / f"{ATC_FLOW_NAME}_v016自动优化版.json", ATC_FLOW_NAME),
    (Path(r"D:\烧录器") / f"{ATC_FLOW_NAME}_自动装刀高亮版.json", ATC_FLOW_NAME),
    (Path(r"D:\烧录器") / f"{QTC_FLOW_NAME}.json", QTC_FLOW_NAME),
]


def _is_sd_block_node(node: dict[str, Any]) -> bool:
    sid = str(node.get("id") or "")
    return sid == "mk1_sd_prepare" or sid.startswith("mk1_sd_sync_")


def replace_sd_steps(definition: dict[str, Any], sd_steps: list[dict[str, Any]]) -> dict[str, Any]:
    flow = copy.deepcopy(definition)
    steps = list(flow.get("steps") or [])
    indices = [i for i, s in enumerate(steps) if _is_sd_block_node(s)]
    if not indices:
        raise ValueError(f"流程「{flow.get('name')}」中找不到 mk1_sd_prepare / mk1_sd_sync_* 步骤")
    insert_at = indices[0]
    kept = [s for i, s in enumerate(steps) if i not in set(indices)]
    flow["steps"] = kept[:insert_at] + copy.deepcopy(sd_steps) + kept[insert_at:]
    return flow


def _patch_fw_package(flow: dict[str, Any]) -> dict[str, Any]:
    for step in flow.get("steps") or []:
        for action in step.get("actions") or []:
            if action.get("operation") == "firmware_upgrade":
                action.setdefault("params", {})["package_path"] = FW_PACKAGE_REL
    return flow


def patch_atc_flow(definition: dict[str, Any]) -> dict[str, Any]:
    # build_sd_steps 末尾会带一个 mk1_sd_reload；目标流程已有自己的 reload 步骤，保留原项
    return _patch_fw_package(replace_sd_steps(definition, atc_builder.build_sd_steps()[:-1]))


def patch_qtc_flow(definition: dict[str, Any]) -> dict[str, Any]:
    return _patch_fw_package(replace_sd_steps(definition, qtc_builder.build_qtc_sd_steps()))


def _patch_for_kind(kind: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return patch_atc_flow if kind == "atc" else patch_qtc_flow


def _kind_for_name(name: str) -> str | None:
    if name == ATC_FLOW_NAME or name == f"{ATC_FLOW_NAME}_自动装刀高亮版":
        return "atc"
    if name == QTC_FLOW_NAME:
        return "qtc"
    return None


def update_json_file(path: Path, flow_name: str, *, dry_run: bool = False) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    kind = "qtc" if flow_name == QTC_FLOW_NAME else "atc"
    patched = _patch_for_kind(kind)(raw)
    compiled = ref.compile_script(patched)
    compiled["name"] = raw.get("name") or compiled["name"]
    ups = [a["params"] for s in compiled["steps"] if s.get("type", "test") == "test" for a in s.get("actions") or [] if a.get("operation") == "upload_file"]
    info = {
        "json": str(path),
        "old_steps": len(raw.get("steps") or []),
        "new_steps": len(compiled["steps"]),
        "upload_count": len(ups),
        "source_root": ups[0]["local_path"].split("/.VCal/")[0] if ups else "",
        "dry_run": dry_run,
    }
    if not dry_run:
        backup_dir = ROOT / "data" / "backups" / "tf-upload-e-drive"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / path.name
        if not backup_path.exists():
            shutil.copy2(path, backup_path)
        path.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return info


def update_database_scripts(db_path: str, *, dry_run: bool = False) -> list[dict[str, Any]]:
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master
    from testsystem.utils import json_dumps, utc_now

    resolved = str(Path(db_path).resolve())
    conn = sqlite3.connect(resolved)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, name, version, definition_json FROM scripts WHERE name IN (?, ?) ORDER BY id",
            (ATC_FLOW_NAME, QTC_FLOW_NAME),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        raise SystemExit(f"数据库 {resolved} 中找不到 ATC/QTC 整机功能初测流程")

    results: list[dict[str, Any]] = []
    for row in rows:
        kind = _kind_for_name(row["name"]) or ("qtc" if "QTC" in row["name"] else "atc")
        raw_def = json.loads(row["definition_json"])
        patched = _patch_for_kind(kind)(raw_def)
        compiled = ref.compile_for_db(resolved, patched)
        ups = [
            a["params"] for s in compiled["steps"] for a in (s.get("actions") or [])
            if a.get("operation") == "upload_file"
        ]
        info: dict[str, Any] = {
            "db": resolved,
            "script_id": int(row["id"]),
            "name": row["name"],
            "old_version": int(row["version"]),
            "new_version": int(row["version"]) + 1,
            "old_steps": len(raw_def.get("steps") or []),
            "new_steps": len(compiled["steps"]),
            "upload_count": len(ups),
            "local_path_sample": ups[0]["local_path"] if ups else "",
            "dry_run": dry_run,
        }
        if not dry_run:
            info["backup"] = ref._backup_definition(
                Path(resolved), int(row["id"]), row["name"], int(row["version"]), raw_def, "tf-upload-e-drive",
            )
            db = Database(resolved)
            with db.transaction() as connection:
                connection.execute(
                    "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
                    (json_dumps(compiled), len(compiled["steps"]), utc_now(), int(row["id"])),
                )
                hub_master.enqueue_flow(connection, int(row["id"]))
        results.append(info)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="更新 ATC/QTC 初测脚本的上传文件源到包内 machine_files 目录")
    parser.add_argument("--db", action="append", default=[], help="要更新的数据库路径（默认 src/data/testsystem.db）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并打印摘要，不写文件和数据库")
    parser.add_argument("--include-local-burner-copies", action="store_true", help="同时更新 D:\\烧录器 下已生成的同名 JSON 副本")
    args = parser.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    out: dict[str, Any] = {"json": [], "db": []}
    for path, flow_name in REPO_JSON_TARGETS:
        if path.is_file():
            out["json"].append(update_json_file(path, flow_name, dry_run=args.dry_run))
    if args.include_local_burner_copies:
        for path, flow_name in LOCAL_BURNER_JSON_TARGETS:
            if path.is_file():
                out["json"].append(update_json_file(path, flow_name, dry_run=args.dry_run))
    dbs = args.db or [str(ROOT / "src" / "data" / "testsystem.db")]
    for db_path in dbs:
        out["db"].extend(update_database_scripts(db_path, dry_run=args.dry_run))
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
