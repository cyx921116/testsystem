# -*- coding: utf-8 -*-
"""给脚本 23「Makera A1S ATC机型整机功能初测」同步新固件+TF卡升级项并新增「SN 写入与读取校验」。

1. 固件升级项 ``mk1_fw_upgrade`` 对齐 ``update_a1s_atc_flow.py`` 最新配置：固件仓
   ``firmware-v0.0.14.0.0.10.bin@0.0.14.0.0.10`` 在线升级 + ``upload_tfcard_bundle`` 覆盖上传
   ``A1SATC-TFcard-v0.0.14.0.0.10.zip`` 到 /sd + reset 重启回零并复核版本。
2. 紧接其后新增 ``mk1_sn_write``「SN 写入与读取校验」。

原地更新（保留 uid/版本历史与页面其它改动），自动备份到 <db目录>/backups/、编译校验、bump 版本
并写 Hub 流程同步队列。重复执行幂等（按固定步骤 id 替换，不重复插入）。

用法：
    python data/update_a1s_atc_sn_flow.py --dry-run
    python data/update_a1s_atc_sn_flow.py
    python data/update_a1s_atc_sn_flow.py --db path/to/testsystem.db --id 23

升级注意：新步骤用到 Carvera 协议新操作 ``write_sn``，首次应用需重启 8000 服务进程加载 protocols.py 改动。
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

from testsystem.utils import json_dumps, utc_now  # noqa: E402
import update_a1s_initial_flow as ref  # noqa: E402
import update_a1s_atc_flow as atc  # noqa: E402

SCRIPT_ID = 23
SCRIPT_NAME = "Makera A1S ATC机型整机功能初测"
SN_STEP_ID = "mk1_sn_write"
SN_STEP_NAME = "SN 写入与读取校验"
AFTER_STEP_ID = "mk1_fw_upgrade"


def build_sn_step() -> dict[str, Any]:
    return {
        "type": "test",
        "id": SN_STEP_ID,
        "name": SN_STEP_NAME,
        "protocol": "carvera",
        "timeout_ms": 90000,
        "retries": 0,
        "on_fail": "stop",
        "retry_ask": True,
        "actions": [
            *ref._ready(SN_STEP_ID),
            ref._exec("write_sn", {"sn": "${sn}", "timeout_ms": 15000}, save_as="sn_write"),
            ref._p("${sn_write.summary}", "SN写入与回读结果"),
            ref._p("写入前机器SN=${sn_write.before}；写入后回读SN=${sn_write.after}", "机器SN回读留痕"),
            ref._a("sn_write.ok", "truthy", message="SN 写入与回读校验未通过（原因见上方「SN写入与回读结果」打印；核对机器/标签后可点【重测】）"),
            ref._a("${sn_write.after}", "equals", "${sn}", "机器 sn-get 回读 SN 必须与本次运行扫码 SN 完全一致"),
            *ref._end(SN_STEP_ID),
        ],
    }


def patch_sn_flow(definition: dict[str, Any]) -> dict[str, Any]:
    flow = copy.deepcopy(definition)
    steps = [s for s in (flow.get("steps") or []) if s.get("id") != SN_STEP_ID]
    anchor_idx = next((i for i, s in enumerate(steps) if s.get("id") == AFTER_STEP_ID), None)
    if anchor_idx is None:
        raise SystemExit(f"流程「{flow.get('name')}」中找不到固件升级锚点步骤 {AFTER_STEP_ID}")
    fw_step = steps[anchor_idx]
    fw_step["name"] = f"固件版本核验、TF卡同步与在线升级（{atc.FW_TARGET_VERSION}）"
    fw_step["actions"] = atc._fw_upgrade_actions(AFTER_STEP_ID)
    fw_step["timeout_ms"] = 1800000
    steps.insert(anchor_idx + 1, build_sn_step())
    flow["steps"] = steps
    return flow


def update_database(db_path: str, script_id: int = SCRIPT_ID, *, dry_run: bool = False) -> dict[str, Any]:
    from testsystem.database import Database
    from testsystem.hubsync import master as hub_master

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
    transformed = patch_sn_flow(raw_def)
    compiled = ref.compile_for_db(db_path, transformed)
    old_ids = [s.get("id") for s in (raw_def.get("steps") or [])]
    new_ids = [s.get("id") for s in (compiled.get("steps") or [])]
    info: dict[str, Any] = {
        "mode": "in-place",
        "script_id": script_id,
        "name": row["name"],
        "old_version": int(row["version"]),
        "new_version": int(row["version"]) + 1,
        "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(compiled.get("steps") or []),
        "fw_target_version": atc.FW_TARGET_VERSION,
        "tfcard_bundle": atc.TFCARD_BUNDLE_NAME,
        "insert_after": AFTER_STEP_ID,
        "inserted_index": new_ids.index(SN_STEP_ID) if SN_STEP_ID in new_ids else None,
        "replaced_existing": SN_STEP_ID in old_ids,
        "dry_run": dry_run,
    }
    if dry_run:
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), script_id, row["name"], int(row["version"]), raw_def, "sn-write-read",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(compiled.get("steps") or []), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="给脚本 23 ATC机型整机功能初测在固件升级后加一项 SN 写入与读取校验")
    parser.add_argument("--db", default=str(ROOT / "src" / "data" / "testsystem.db"), help="数据库路径")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="要原地更新的 scripts.id（默认 23）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并打印摘要，不写库")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    info = update_database(args.db, args.id, dry_run=args.dry_run)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
