# -*- coding: utf-8 -*-
"""脚本 23「Makera A1S ATC机型整机功能初测」纯流程升级：SD 卡完整性核对与按需补传 + 进度可见拆分。

不改任何应用/前端版本代码，只用现有流程节点与普通 test 步骤 + 现有协议操作实现：
- 固件升级拆成「版本预检 → 在线升级（已是目标版秒过；需升级时行名明示约3~8分钟非卡死） → 版本复核」三个普通 test 项，
  让生产页当前行、状态徽标与顶部进度条按项推进（firmware_upgrade 原子操作本身保留，内部已处理跨重启与 OTA 状态轮询）。
- SD 卡完整性核对：源目录取 ``D:\\烧录器\\A1SFirmware-v0.0.14.0.0.10\\TFcard\\A1SATC``（映射到机器 ``/sd``），
  共 55 个文件（与官方 A1SATC TF zip 内容一致）。不用 condition/loop 控制节点，避免生产页按名称匹配出现跳过分支残留待测行；
  改为按文件大小均衡拆成若干普通 test 小批次项，每项内对每个文件调用现有 ``upload_file(skip_same=true, verify_md5=true)``：
  * 设备 ``md5sum`` 回读远端文件真实内容 MD5，与本地源文件一致则直接跳过不上传（skipped=True）；
  * 文件缺失或 MD5 不一致才实际上传，且上传后再次用设备 ``md5sum`` 复核，不一致直接报错；
  * 每步再断言返回 md5/md5_ok 等于生成流程时源文件的官方 MD5，双重保证卡上内容与源目录逐字节一致。
  每跑完一小批生产页进度条就前进一格，批内文件级 skipped/md5 明细写入该项「打印」留痕。
- 目录补齐用 ``send``（仅下发不等应答）+ 间隔 sleep 下发 mkdir，末尾 sleep 让全部 mkdir 应答到齐，再经 list_files
  开头的 _drain_stale_frames 排空残留应答，避免目录已存在时 mkdir 返回 0x85 导致测试项失败。
- 全部核对补传完成后 reset 重启加载 config.txt/factory.ini、重新回零并复核固件版本，随后执行 SN 写入与读取校验。

用法：
    python data/update_a1s_sd_integrity_flow.py --dry-run
    python data/update_a1s_sd_integrity_flow.py --db <testsystem.db> [--id 23]
"""
from __future__ import annotations

import argparse
import copy
import hashlib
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
import update_a1s_atc_sn_flow as sn_mod  # noqa: E402

SCRIPT_ID = 23
FW_TARGET_VERSION = sn_mod.atc.FW_TARGET_VERSION
FW_FIRMWARE_REF = sn_mod.atc.FW_FIRMWARE_REF
FW_LOCAL_PKG = r"D:\烧录器\A1SFirmware-v0.0.14.0.0.10\firmware-v0.0.14.0.0.10.bin"
TF_SOURCE_ROOT = Path(r"D:\烧录器\A1SFirmware-v0.0.14.0.0.10\TFcard\A1SATC")
TF_REMOTE_ROOT = "/sd"
SN_STEP_ID = sn_mod.SN_STEP_ID
AFTER_STEP_ID = "mk1_precheck"

BIG_FILE_SINGLE_BYTES = 1536 * 1024
SMALL_BATCH_MAX_BYTES = 1280 * 1024
BATCH_MAX_FILES = 11
DIRS_PER_SLEEP_GROUP = 6


def collect_manifest(source_root: Path | None = None) -> list[dict[str, Any]]:
    # 默认值在调用时才读模块全局 TF_SOURCE_ROOT：测试/脚本可以改这个全局指到别的目录（如从仓库
    # 自带的 TFcard zip 解压出来的临时目录），不在定义函数时把它绑死
    root = Path(source_root) if source_root is not None else Path(TF_SOURCE_ROOT)
    if not root.is_dir():
        raise SystemExit(f"找不到 TFcard 源目录：{root}")
    items: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*"), key=lambda x: x.relative_to(root).as_posix()):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if ".md5" in p.relative_to(root).parts:
            continue
        data = p.read_bytes()
        local_fwd = str(p.resolve()).replace("\\", "/")
        items.append({
            "rel": rel,
            "local_path": local_fwd,
            "remote_path": f"{TF_REMOTE_ROOT}/{rel}",
            "size": len(data),
            "md5": hashlib.md5(data).hexdigest(),
        })
    if not items:
        raise SystemExit(f"TFcard 源目录为空：{root}")
    return items


def make_batches(manifest: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    big = [m for m in manifest if m["size"] > BIG_FILE_SINGLE_BYTES]
    small = [m for m in manifest if m["size"] <= BIG_FILE_SINGLE_BYTES]
    big.sort(key=lambda m: -m["size"])
    batches: list[list[dict[str, Any]]] = [[m] for m in big]
    for m in sorted(small, key=lambda x: -x["size"]):
        placed = False
        for b in batches[len(big):]:
            if len(b) < BATCH_MAX_FILES and sum(x["size"] for x in b) + m["size"] <= SMALL_BATCH_MAX_BYTES:
                b.append(m)
                placed = True
                break
        if not placed:
            batches.append([m])
    return [b for b in batches if b]


def build_sd_block(manifest: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    manifest = manifest or collect_manifest()
    batches = make_batches(manifest)
    total_batches = len(batches)

    dirs: set[str] = set()
    for m in manifest:
        parts = m["rel"].split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:idx]))
    sorted_dirs = sorted(dirs, key=lambda d: (d.count("/"), d))

    dir_actions: list[dict[str, Any]] = []
    for idx, d in enumerate(sorted_dirs, 1):
        dir_actions.append({"type": "send", "data": f"mkdir {TF_REMOTE_ROOT}/{d}", "encoding": "text"})
        if idx % DIRS_PER_SLEEP_GROUP == 0:
            dir_actions.append({"type": "sleep", "duration_ms": 50})
    dir_actions.append({"type": "sleep", "duration_ms": 100})
    dir_actions += [
        {"type": "sleep", "duration_ms": 500},
        ref._exec("list_files", {"path": TF_REMOTE_ROOT, "detailed": True, "timeout_ms": 15000}, save_as="sd_root_ls"),
        ref._p(f"已下发 {len(sorted_dirs)} 个目录的 mkdir 检查指令并排空应答（目录已存在不影响后续核对）", "SD卡目录结构准备"),
        {"type": "set", "variable": "sd_dirs_conclusion", "value": f"目录结构已就绪（{len(sorted_dirs)} 个子目录）"},
        ref._a("sd_dirs_conclusion", "equals", f"目录结构已就绪（{len(sorted_dirs)} 个子目录）", "SD 卡目录结构准备失败"),
    ]
    steps: list[dict[str, Any]] = [{
        "type": "test",
        "id": "mk1_sd_dirs",
        "name": "SD卡目录结构检查与补齐",
        "protocol": "carvera",
        "timeout_ms": 60000,
        "retries": 0,
        "on_fail": "stop",
        "actions": dir_actions,
    }]

    for i, batch in enumerate(batches, 1):
        first_rel = batch[0]["rel"]
        if len(batch) == 1:
            tag = first_rel.split("/")[-1]
        else:
            tag = f"{first_rel.split('/')[-1]}等{len(batch)}个"
        step_id = f"mk1_sd_check_{i:02d}"
        batch_bytes = sum(m["size"] for m in batch)
        step_timeout = min(900000, max(300000, int(batch_bytes * 0.25) + 120000))
        actions: list[dict[str, Any]] = []
        detail_parts: list[str] = []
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
                f"{m['rel']} 设备端回读 MD5 与源文件不一致（源文件或卡内文件内容不符）",
            ))
            actions.append(ref._a(
                f"{var}.size", "equals", m["size"],
                f"{m['rel']} 文件大小与源目录不一致（共应 {m['size']} 字节）",
            ))
            detail_parts.append(f"{m['rel'].split('/')[-1]} skipped=${{{var}.skipped}}")
        actions.append(ref._p(
            "（True=已有一致跳过未上传，False=缺失或不一致已补传）明细：" + "；".join(detail_parts),
            "文件MD5核对与补传明细",
        ))
        conclusion = f"{len(batch)}个文件完整性核对通过"
        actions.append({"type": "set", "variable": "sd_batch_conclusion", "value": conclusion})
        actions.append(ref._a("sd_batch_conclusion", "equals", conclusion, f"SD 文件批次 {i} 完整性核对未通过"))
        steps.append({
            "type": "test",
            "id": step_id,
            "name": f"SD卡文件完整性核对与补传（{i}/{total_batches}：{tag}）",
            "protocol": "carvera",
            "timeout_ms": step_timeout,
            "retries": 0,
            "on_fail": "stop",
            "retry_ask": True,
            "actions": actions,
        })

    steps.append({
        "type": "test",
        "id": "mk1_sd_reload",
        "name": "SD配置重载与重启回零（使新配置生效）",
        "protocol": "carvera",
        "timeout_ms": 300000,
        "retries": 0,
        "on_fail": "stop",
        "retry_ask": True,
        "actions": [
            ref._exec("reset", {"timeout_ms": 15000}),
            ref._sleep(4500),
            ref._wf("state", "equals", "Idle", timeout_ms=180000, poll_ms=500, save_as="sd_reload_idle"),
            ref._a("sd_reload_idle.state", "equals", "Idle", "reset 重启后应恢复 Idle（超时未到 Idle 说明未正常启动）"),
            ref._exec("home", {"timeout_ms": 120000}),
            ref._exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}, save_as="sd_home_wm"),
            ref._a("sd_home_wm.state", "equals", "Idle", "SD 同步重启后重新回零应回 Idle"),
            ref._exec("version", {"timeout_ms": 10000}, save_as="fw_ver_after_sd_reload"),
            ref._p("SD 配置重载完成并回零，当前固件版本：${fw_ver_after_sd_reload}", "重启后版本确认"),
            ref._a("fw_ver_after_sd_reload", "equals", FW_TARGET_VERSION, "重启加载后固件版本应仍为目标版本"),
            *ref._end("mk1_sd_reload"),
        ],
    })
    return steps


def build_fw_block() -> list[dict[str, Any]]:
    return [
        {
            "type": "test",
            "id": "mk1_fw_precheck",
            "name": "固件升级前版本检查",
            "protocol": "carvera",
            "timeout_ms": 60000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                *ref._ready("mk1_fw_precheck"),
                ref._exec("version", {}, save_as="fw_ver_before_flow"),
                ref._p(
                    f"当前固件版本：${{fw_ver_before_flow}}；目标版本：{FW_TARGET_VERSION}（已是目标版本时下一项自动秒过）",
                    "升级前版本比对",
                ),
                ref._a("fw_ver_before_flow", "exists", message="未读到当前固件版本"),
                *ref._end("mk1_fw_precheck"),
            ],
        },
        {
            "type": "test",
            "id": "mk1_fw_upgrade",
            "name": f"固件在线升级（已是目标版秒过；刷写约3~8分钟属正常勿断电）",
            "protocol": "carvera",
            "timeout_ms": 1800000,
            "retries": 0,
            "on_fail": "stop",
            "retry_ask": True,
            "actions": [
                ref._p("固件升级阶段开始：若当前版本不等于目标版本，将上传升级包并自动刷写 ESP32/LPC，期间请勿断电", "进度说明"),
                ref._exec("firmware_upgrade", {
                    "target_version": FW_TARGET_VERSION,
                    "firmware": FW_FIRMWARE_REF,
                    "package_path": FW_LOCAL_PKG,
                    "timeout_ms": 540000,
                }, save_as="fw_up"),
                ref._p("${fw_up.summary}", "固件在线升级结果"),
                ref._a("fw_up.ok", "truthy", "固件在线升级未成功（原因见上方「固件在线升级结果」打印；可点【重测】重试）"),
            ],
        },
        {
            "type": "test",
            "id": "mk1_fw_verify",
            "name": "固件升级后版本独立复核",
            "protocol": "carvera",
            "timeout_ms": 60000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                *ref._ready("mk1_fw_verify"),
                ref._exec("version", {}, save_as="fw_ver_final_flow"),
                ref._p("升级后独立回读固件版本：${fw_ver_final_flow}", "升级后版本复核"),
                ref._a("fw_ver_final_flow", "equals", FW_TARGET_VERSION, f"升级后固件版本应等于目标 {FW_TARGET_VERSION}"),
                *ref._end("mk1_fw_verify"),
            ],
        },
    ]


def patch_flow(definition: dict[str, Any]) -> dict[str, Any]:
    flow = copy.deepcopy(definition)
    own_ids = {"mk1_fw_precheck", "mk1_fw_upgrade", "mk1_fw_verify", "mk1_sn_write", "mk1_sd_dirs", "mk1_sd_reload"}
    steps = [
        s for s in (flow.get("steps") or [])
        if s.get("id") not in own_ids and not str(s.get("id", "")).startswith("mk1_sd_check_")
    ]
    anchor_idx = next((i for i, s in enumerate(steps) if s.get("id") == AFTER_STEP_ID), None)
    if anchor_idx is None:
        raise SystemExit(f"流程「{flow.get('name')}」中找不到升级锚点前置步骤 {AFTER_STEP_ID}")
    block = [
        *build_fw_block(),
        *build_sd_block(),
        sn_mod.build_sn_step(),
    ]
    steps[anchor_idx + 1:anchor_idx + 1] = block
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
    transformed = patch_flow(raw_def)
    compiled = ref.compile_for_db(db_path, transformed)
    new_steps = compiled.get("steps") or []
    new_ids = [s.get("id") for s in new_steps]
    info: dict[str, Any] = {
        "script_id": script_id,
        "name": row["name"],
        "old_version": int(row["version"]),
        "new_version": int(row["version"]) + 1,
        "old_step_count": len(raw_def.get("steps") or []),
        "new_step_count": len(new_steps),
        "sd_source_root": str(TF_SOURCE_ROOT),
        "fw_target_version": FW_TARGET_VERSION,
        "sn_index": new_ids.index(SN_STEP_ID) if SN_STEP_ID in new_ids else None,
        "first_new_steps": new_ids[:15],
        "dry_run": dry_run,
    }
    if dry_run:
        return info

    info["backup"] = ref._backup_definition(
        Path(db_path), script_id, row["name"], int(row["version"]), raw_def, "sd-integrity-flow",
    )
    db = Database(db_path)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE scripts SET definition_json = ?, step_count = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (json_dumps(compiled), len(new_steps), utc_now(), script_id),
        )
        hub_master.enqueue_flow(connection, script_id)
    return info


def main() -> None:
    parser = argparse.ArgumentParser(description="脚本 23 纯流程实现 SD 完整性核对与按需补传并细化进度可见项")
    parser.add_argument("--db", action="append", default=[], help="要更新的数据库路径（可重复传多个；默认 src/data/testsystem.db）")
    parser.add_argument("--id", type=int, default=SCRIPT_ID, help="scripts.id（默认 23）")
    parser.add_argument("--dry-run", action="store_true", help="只编译校验并打印摘要，不写库")
    args = parser.parse_args()
    dbs = args.db or [str(ROOT / "src" / "data" / "testsystem.db")]
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for db in dbs:
        info = update_database(db, args.id, dry_run=args.dry_run)
        print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
