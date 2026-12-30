# -*- coding: utf-8 -*-
"""一键应用「Makera A1S ATC机型整机功能初测」(id=23) 与「Makera A1S ATC机型校准标定」(id=22) 的安全警示完善。

- 脚本 23：在库内当前定义上直接做幂等 `apply_safety_to_atc`（不跑 patch_atc_flow 重写页面已调提示，不改步骤数/ID/名称/禁用项），
  加入红色警示弹窗、`mk4_camera_scale` 取景 `manual_jog` 与主轴/风扇/集尘 `cleanup_actions` 自动关闭兜底，原地更新并导出可导入 JSON。
- 脚本 22：走 `update_a1s_atc_calibration_flow.update_database`（`transform_flow` 内已集成 `apply_safety_to_cal`）。

用法：
    python data/update_a1s_safety_flows.py --dry-run
    python data/update_a1s_safety_flows.py
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data"))

from testsystem.compiler import lint_script  # noqa: E402
from testsystem.utils import json_dumps, utc_now  # noqa: E402

import update_a1s_atc_calibration_flow as cal_flow  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402
from a1s_safety_warnings import INTERACTIVE_TYPES, apply_safety_to_atc, check_red_warning_message  # noqa: E402

ATC_SCRIPT_ID = 23
ATC_JSON_OUT = ROOT / "data" / "Makera A1S ATC机型整机功能初测.json"
CAL_JSON_OUT = cal_flow.DEFAULT_JSON_OUT


def _count_red_confirms(compiled: dict) -> int:
    return sum(
        1 for st in cal_flow._iter_tests(compiled["steps"])
        for a in st.get("actions") or []
        if a.get("type") == "confirm" and str(a.get("message", "")).startswith("[red]")
    )


def _validate_all_red_confirms(compiled: dict) -> None:
    for st in cal_flow._iter_tests(compiled["steps"]):
        for a in st.get("actions") or []:
            if a.get("type") == "confirm" and str(a.get("message", "")).startswith("[red]"):
                check_red_warning_message(str(a["message"]))


def _apply_safety_script23(db_path: str, *, dry_run: bool) -> dict:
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM scripts WHERE id = ?", (ATC_SCRIPT_ID,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SystemExit(f"数据库 {db_path} 缺少脚本 id={ATC_SCRIPT_ID}")

    raw_def = json.loads(row["definition_json"])
    transformed = apply_safety_to_atc(raw_def)
    compiled = ref.compile_for_db(db_path, transformed)
    _validate_all_red_confirms(compiled)

    for st in cal_flow._iter_tests(compiled["steps"]):
        assert 1 <= len(st["actions"]) <= 50, (st["id"], len(st["actions"]))
    for st in compiled.get("steps") or []:
        for ca in st.get("cleanup_actions") or []:
            assert ca.get("type") not in INTERACTIVE_TYPES, (st["id"], ca)

    # 原有非红色 confirm 数量与ID保持不变（只允许新增红色安全警示 confirm）
    old_confirms = sum(
        1 for t in cal_flow._iter_tests(raw_def.get("steps") or [])
        for a in t.get("actions") or [] if a.get("type") == "confirm"
    )
    non_red_confirms = sum(
        1 for t in cal_flow._iter_tests(compiled["steps"])
        for a in t.get("actions") or [] if a.get("type") == "confirm" and not str(a.get("message", "")).startswith("[red]")
    )
    # mk2_spindle_sound 原运行中 confirm 也改成了 [red] 红警样式，非红色原 confirm 只会减少不会新增
    assert non_red_confirms <= old_confirms

    unchanged = compiled == raw_def
    out_path = cal_flow.write_json_script(compiled, ATC_JSON_OUT)
    info = {
        "script_id": ATC_SCRIPT_ID,
        "name": compiled["name"],
        "old_version": int(row["version"]),
        "old_step_count": row["step_count"],
        "new_step_count": len(compiled.get("steps") or []),
        "red_safety_confirm_total": _count_red_confirms(compiled),
        "non_red_confirm_total": non_red_confirms,
        "manual_jog_total": sum(1 for t in cal_flow._iter_tests(compiled["steps"])
                                for a in t.get("actions") or [] if a.get("type") == "manual_jog"),
        "lint_warning_count": len(lint_script(compiled)),
        "json_out": out_path,
        "dry_run": dry_run,
        "unchanged": unchanged,
    }
    if dry_run or unchanged:
        if unchanged:
            info["new_version"] = int(row["version"])
        else:
            info["new_version"] = int(row["version"]) + 1
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), ATC_SCRIPT_ID, row["name"], int(row["version"]), raw_def, "atc-safety-warn-jog",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), ATC_SCRIPT_ID),
        )
        hub_master.enqueue_flow(connection, ATC_SCRIPT_ID)
    info["new_version"] = int(row["version"]) + 1
    return info


def run(db_path: str, *, dry_run: bool = False) -> dict:
    atc_info = _apply_safety_script23(str(Path(db_path).resolve()), dry_run=dry_run)
    cal_info = cal_flow.update_database(
        str(Path(db_path).resolve()), cal_flow.SCRIPT_ID, dry_run=dry_run, json_out=CAL_JSON_OUT,
    )
    return {"atc_initial_23": atc_info, "calibration_22": cal_info}


def main() -> None:
    parser = argparse.ArgumentParser(description="同时完善 ATC 整机功能初测与校准标定（副本）的红色安全警示与防护")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = run(args.db, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
