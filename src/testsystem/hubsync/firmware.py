"""应用主服务端下发的固件变更（终端侧）。

主数据变更里的 ``firmware`` 实体只有清单（名字、版本、大小、sha256），文件要另外下载：

1. 拉取线程看到固件变更时先记进 ``sync_firmware``，游标照常前进——固件再大、下载再慢也不阻塞
   后面的主数据变更；
2. 随后（以及之后每一轮）处理到期的记录：下载 → 校验 sha256 与大小 → ``flasher.register_firmware``
   登记进本机固件仓；删除变更则从本机固件仓移除；
3. 失败按尝试次数退避重试（5 秒起翻倍，最长 5 分钟），连续几次后记一条 ``sync_errors`` 让数据同步页
   能看到，成功后自动关掉。有烧录任务正在用这份固件时也等，不中途换文件；
4. 引用了“还没到位的固件”的流程变更先记进 ``sync_waiting``，固件到位后再应用——流程不会因为固件还没
   下完而被停用，也不会拿着旧固件去跑新流程（挂起与放行见 ``master`` 模块）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from ..flasher import DEFAULT_FIRMWARE_COMPONENTS, FlashError, delete_firmware, find_firmware, load_firmware_index, register_firmware
from ..utils import json_dumps, utc_now
from .client import FirmwareChecksumError, HubClient, HubError

#: 失败后的重试间隔：5 秒起每次翻倍，最长 5 分钟
RETRY_BASE_S = 5.0
RETRY_MAX_S = 300.0
#: 连续失败几次后记一条同步失败：前几次多半是网络抖动，或烧录任务正占着这份固件
ERROR_AFTER_ATTEMPTS = 3


def _flash_refs(definition: Any) -> list[str]:
    from ..compiler import iter_test_nodes

    refs: list[str] = []
    if not isinstance(definition, dict):
        return refs
    for node in iter_test_nodes(definition):
        for action in (node.get("actions") if isinstance(node, dict) else None) or []:
            if not isinstance(action, dict):
                continue
            raw = None
            if action.get("type") == "flash":
                raw = action.get("firmware")
            elif action.get("type") == "execute" and action.get("operation") == "firmware_upgrade":
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                raw = params.get("firmware")
            if isinstance(raw, str) and raw.strip() and "${" not in raw and raw.strip() not in refs:
                refs.append(raw.strip())
    return refs


def stage_missing_flow_firmware(connection: Any, definition: Any, revision: int) -> None:
    """把流程引用、但本机还没有的固件（钉住的 ``名称@版本`` 或本机缺失的裸名）补进下载队列。

    钉住的版本以 ``名称@版本`` 作为队列主键、``op='pinned'`` 存进 ``sync_firmware``：下载时指定版本并以
    ``set_active=False`` 入库，不动本机当前版本指针；同一队列键已在表里时 ``DO NOTHING`` 不重置重试次数。
    """
    refs = _flash_refs(definition)
    if not refs:
        return
    now = utc_now()
    index = load_firmware_index()
    for ref in refs:
        if "@" in ref:
            base, _, version = ref.rpartition("@")
            if not base or not version:
                continue
            try:
                find_firmware(ref)
                continue
            except FlashError:
                pass
            connection.execute(
                "INSERT INTO sync_firmware(name, op, revision, payload_json, attempts, next_attempt_at, last_error, "
                "created_at, updated_at) VALUES (?, 'pinned', ?, ?, 0, NULL, '', ?, ?) ON CONFLICT(name) DO NOTHING",
                (ref, int(revision or 0), json_dumps({"version": version, "base_name": base}), now, now),
            )
        elif not any(item.get("name") == ref for item in index):
            connection.execute(
                "INSERT INTO sync_firmware(name, op, revision, payload_json, attempts, next_attempt_at, last_error, "
                "created_at, updated_at) VALUES (?, 'fetch_current', ?, ?, 0, NULL, '', ?, ?) ON CONFLICT(name) DO NOTHING",
                (ref, int(revision or 0), json_dumps({"version": ""}), now, now),
            )


def dependencies(definition: Any, staged: set[str]) -> list[str]:
    """流程写死引用的固件依赖中还没到位的那几个（``${变量}`` 写法到运行时才知道，不管）。

    裸名按固件名等队列里的发布版变更；``名称@版本`` 还要等对应的钉住版本下载队列项（``staged`` 里的同名键）。
    """
    names: list[str] = []
    if not isinstance(definition, dict) or not staged:
        return names
    for ref in _flash_refs(definition):
        base = ref.rpartition("@")[0] if "@" in ref else ref
        if base in staged and base not in names:
            names.append(base)
        if "@" in ref and ref in staged and ref not in names:
            names.append(ref)
    return names


# ---------- 记录与挂起（都在应用变更的同一个事务里调用） ----------


def staged_names(connection: Any) -> set[str]:
    """还没处理完的固件名。"""
    return {str(row["name"]) for row in connection.execute("SELECT name FROM sync_firmware").fetchall()}


def stage(connection: Any, name: str, payload: dict[str, Any], revision: int, op: str) -> None:
    """固件变更入队：同名固件只留最新的一条（重新发布了就按新的清单重来，重试次数清零）。"""
    now = utc_now()
    row = connection.execute("SELECT name FROM sync_firmware WHERE name = ?", (name,)).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO sync_firmware(name, op, revision, payload_json, attempts, next_attempt_at, last_error, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, 0, NULL, '', ?, ?)",
            (name, op, revision, json_dumps(payload or {}), now, now),
        )
        return
    connection.execute(
        "UPDATE sync_firmware SET op = ?, revision = ?, payload_json = ?, attempts = 0, next_attempt_at = NULL, "
        "last_error = '', updated_at = ? WHERE name = ?",
        (op, revision, json_dumps(payload or {}), now, name),
    )


def hold(connection: Any, change: dict[str, Any], needs: list[str]) -> None:
    """把一条流程变更记为“等固件”；同一个流程只留最新的一条。"""
    now = utc_now()
    connection.execute(
        "INSERT INTO sync_waiting(entity, entity_key, op, revision, payload_json, needs_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(entity, entity_key) DO UPDATE SET op = excluded.op, revision = excluded.revision, "
        "payload_json = excluded.payload_json, needs_json = excluded.needs_json, updated_at = excluded.updated_at",
        (
            str(change.get("entity") or ""),
            str(change.get("key") or ""),
            str(change.get("op") or "upsert"),
            int(change.get("revision") or 0),
            json_dumps(change.get("payload") or {}),
            json_dumps(list(needs)),
            now,
            now,
        ),
    )


def unwait(connection: Any, entity: str, key: str) -> None:
    """这条变更已经直接应用过（含删除）：等它的条目作废。"""
    connection.execute("DELETE FROM sync_waiting WHERE entity = ? AND entity_key = ?", (entity, key))


def due_waiting(db: Any) -> list[dict[str, Any]]:
    """依赖的固件都已到位的流程变更（按 revision 升序）；还要等的留在表里。

    返回的条目不从表里删：调用方应用完再 ``forget``。中途崩溃的话下一次还会再放行一遍——应用是幂等的，
    宁可重复也不能把一条已经越过游标的变更弄丢。
    """
    ready: list[dict[str, Any]] = []
    with db.transaction() as connection:
        staged = staged_names(connection)
        for row in connection.execute("SELECT * FROM sync_waiting ORDER BY revision").fetchall():
            needs = sorted(set(json.loads(row["needs_json"] or "[]")))
            if set(needs) & staged:
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            ready.append(
                {
                    "entity": row["entity"],
                    "key": row["entity_key"],
                    "op": row["op"],
                    "revision": int(row["revision"] or 0),
                    "payload": payload if isinstance(payload, dict) else {},
                    "needs": needs,
                }
            )
    return ready


def forget(db: Any, changes: list[dict[str, Any]]) -> None:
    """这些变更不用再等了（已经应用，或者本机已有更新的版本）：从等待表移除。"""
    with db.transaction() as connection:
        for change in changes:
            unwait(connection, str(change.get("entity") or ""), str(change.get("key") or ""))


# ---------- 处理：下载 → 校验 → 登记 / 删除 ----------


def _next_attempt(attempts: int, now: datetime) -> str:
    delay = min(RETRY_MAX_S, RETRY_BASE_S * (2 ** max(0, attempts - 1)))
    return (now + timedelta(seconds=delay)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _in_use(db: Any, name: str) -> bool:
    """烧录台有排队 / 执行中的任务用着这份固件（按名，或钉住了这个名字的任一版本）：
    这时不能换文件，等任务结束。"""
    version_ids = {str(item.get("id")) for item in load_firmware_index() if item.get("name") == name}
    for row in db.all("SELECT firmware_name, firmware_id FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING')"):
        if str(row["firmware_name"]) == name or str(row["firmware_id"] or "") in version_ids:
            return True
    return False


def _install(db: Any, client: HubClient, name: str, payload: dict[str, Any]) -> None:
    """下载并登记。主服务端上的“部件”是自由填写的，本机只认部件名单里的几类（固件管理页可维护），
    对不上的按通用处理。"""
    component = str(payload.get("component") or "").strip()
    if component and component not in db.firmware_components():
        component = ""
    if not str(payload.get("version") or "").strip() or not str(payload.get("sha256") or "").strip():
        # fetch_current 补拉队列项只记了固件名：先向 Hub 要当前发布版的完整清单再下载校验
        meta = client.get_firmware_manifest(name)
        payload = {**payload, "version": meta["version"], "sha256": meta["sha256"], "size": meta["size"]}
    sha256 = str(payload.get("sha256") or "").strip().lower()
    with client.download_firmware(name, sha256, int(payload.get("size") or 0)) as path:
        entry = register_firmware(
            path,
            str(payload.get("version") or "").strip(),
            str(payload.get("product_model") or ""),
            str(payload.get("description") or ""),
            component,
        )
    if str(entry.get("sha256") or "") != sha256:
        raise FirmwareChecksumError(f"固件 {name} 登记后的内容与清单不一致，请稍后重试")


def _remove(name: str) -> None:
    """从本机固件仓移除；本机本来就没登记的什么都不做。"""
    if any(item.get("name") == name for item in load_firmware_index()):
        delete_firmware(name)


def _record_failure(db: Any, name: str, revision: int, message: str, payload: dict[str, Any]) -> None:
    """同步失败列表里同一固件只留一条未解决的：已经有就更新内容。"""
    now = utc_now()
    row = db.one(
        "SELECT id FROM sync_errors WHERE entity = 'firmware' AND entity_key = ? AND resolved_at IS NULL", (name,)
    )
    if row is not None:
        db.execute(
            "UPDATE sync_errors SET revision = ?, message = ?, payload_json = ?, created_at = ? WHERE id = ?",
            (revision, message, json_dumps(payload), now, int(row["id"])),
        )
        return
    db.execute(
        "INSERT INTO sync_errors(entity, entity_key, revision, message, payload_json, created_at) "
        "VALUES ('firmware', ?, ?, ?, ?, ?)",
        (name, revision, message, json_dumps(payload), now),
    )


def process(db: Any, client: HubClient, row: Any) -> bool:
    """处理一条固件变更：成功返回 True（记录随之删除）；失败记下原因并安排下一次重试。"""
    name = str(row["name"])
    payload = json.loads(row["payload_json"] or "{}")
    revision = int(row["revision"] or 0)
    try:
        if row["op"] == "pinned":
            # 钉住的指定版本：不动当前 active 指针、不替换正在使用的当前版本文件，直接存成非当前版本
            base, _, version = name.rpartition("@")
            version = str(payload.get("version") or version)
            try:
                meta = client.get_firmware_manifest(base, version)
            except HubError:
                meta = {}
            with client.download_firmware_version(base, version) as path:
                register_firmware(
                    path, version, str(meta.get("product_model") or payload.get("product_model") or ""),
                    str(meta.get("description") or ""), str(meta.get("component") or payload.get("component") or ""),
                    set_active=False,
                )
            from . import firmware_push

            firmware_push.mark_synced_name(db, str(payload.get("base_name") or base))
        else:
            if _in_use(db, name):
                raise HubError("有烧录任务正在使用这份固件，等任务结束后自动更新")
            if row["op"] == "delete" or payload.get("deleted"):
                _remove(name)
            else:
                _install(db, client, name, payload)
        from . import firmware_push

        firmware_push.mark_synced_name(db, name)
    except (HubError, FlashError, OSError, ValueError) as exc:
        attempts = int(row["attempts"] or 0) + 1
        message = str(exc)[:500]
        db.execute(
            "UPDATE sync_firmware SET attempts = ?, next_attempt_at = ?, last_error = ?, updated_at = ? WHERE name = ?",
            (attempts, _next_attempt(attempts, datetime.now(UTC)), message, utc_now(), name),
        )
        if attempts >= ERROR_AFTER_ATTEMPTS:
            _record_failure(db, name, revision, message, payload)
        return False
    db.execute("DELETE FROM sync_firmware WHERE name = ?", (name,))
    db.execute(
        "UPDATE sync_errors SET resolved_at = ? WHERE entity = 'firmware' AND entity_key = ? AND resolved_at IS NULL",
        (utc_now(), name),
    )
    return True


def run_due(db: Any, client: HubClient) -> list[str]:
    """处理到期的固件变更，返回这次到位的固件名（调用方据此放行等着它们的流程）。"""
    landed: list[str] = []
    rows = db.all(
        "SELECT * FROM sync_firmware WHERE next_attempt_at IS NULL OR next_attempt_at <= ? ORDER BY created_at, name",
        (utc_now(),),
    )
    for row in rows:
        if process(db, client, row):
            landed.append(str(row["name"]))
    return landed


def has_pending(db: Any) -> bool:
    """还有没处理完的固件变更。"""
    return db.one("SELECT 1 AS hit FROM sync_firmware LIMIT 1") is not None


def retry_now(db: Any, name: str) -> None:
    """不等退避，下一轮立刻重试这条固件变更（数据同步页的“重试”）。"""
    db.execute("UPDATE sync_firmware SET next_attempt_at = NULL WHERE name = ?", (name,))


def pending(db: Any) -> list[dict[str, Any]]:
    """还没到位的固件（状态页展示）：名字、操作、版本、重试次数、最近一次失败原因。"""
    items = []
    for row in db.all("SELECT * FROM sync_firmware ORDER BY created_at, name"):
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        items.append(
            {
                "name": str(payload.get("base_name") or str(row["name"]).rpartition("@")[0]) if row["op"] == "pinned" else row["name"],
                "op": row["op"],
                "version": str(payload.get("version") or ""),
                "revision": int(row["revision"] or 0),
                "attempts": int(row["attempts"] or 0),
                "next_attempt_at": row["next_attempt_at"],
                "last_error": row["last_error"] or "",
                "updated_at": row["updated_at"],
            }
        )
    return items
