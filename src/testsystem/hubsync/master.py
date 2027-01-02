"""主数据同步（终端侧）：本地产品/工站/流程/终端账号双向同步，并应用 Hub 下发的变更。

冲突策略：终端自动推送统一带 ``merge_latest=True``，两边都能改、以最后修改时间 ``updated_at`` 最新
的一份为最终版本自动收敛；当本地版本比 Hub 当前版本更旧（409）时把本地改为 Hub 最新版本并写入
``sync_conflicts`` 留档供页面查看或另存副本（``user`` 冲突同样拉最新版本覆盖本地、不留待办假冲突）。
另首次拉取前会对齐一次 Hub 的终端账号快照（覆盖初始 revision=0 种子账号），之后靠 changes 增量同步；
本地有更新且尚未推送的账号改动（本地 updated_at 更晚且有未确认 outbox）不被旧快照/旧变更覆盖。

下发的变更按 固件 → 产品 → 工站 → 终端账号 → 流程 → 维修 的顺序应用：固件只入队（文件由 ``firmware`` 模块
另行下载校验），引用了还没到位的固件的流程变更先挂起，等固件到位再应用。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from ..compiler import ScriptValidationError, compile_script, iter_test_nodes
from ..protocol_definitions import DEFAULT_PROTOCOL_CONFIGS, PRESET_COMM_ITEMS
from ..utils import flow_content_hash, json_dumps, sha256_json, utc_now
from . import firmware as firmware_sync
from . import outbox
from .client import HubClient, HubResponseError, HubUnreachable

import logging

logger = logging.getLogger(__name__)

MASTER_KINDS = ("master.product", "master.station", "master.flow", "master.user")
_ENTITY_ORDER = {"firmware": 0, "product": 1, "station": 2, "user": 3, "flow": 4, "repair": 5}
#: 维修登记里逐字同步的字段（与主服务端 hub.master._REPAIR_FIELDS 一致）
_REPAIR_FIELDS = (
    "sn", "product_model", "station_code", "flow_uid", "report_no", "defect_code", "phenomenon",
    "cause", "action", "parts", "operator", "result",
)
#: 一次长轮询最多取多少条变更
PULL_BATCH = 200


# ---------- 入队（app.py 在保存事务里调用） ----------


def enqueue_product(connection: sqlite3.Connection, code: str, *, include_mes: bool = False) -> None:
    """把一条本地产品按当前内容入队（同事务调用）。

    MES 同步的行默认不推送（MES 是权威）；首次全量上传时 include_mes=True，
    让 Hub 也拿到完整主数据，流程校验才能通过。
    """
    row = connection.execute("SELECT * FROM mes_products WHERE code = ?", (code,)).fetchone()
    if row is None or (row["source"] == "mes" and not include_mes):
        return
    payload = _product_payload(row)
    outbox.enqueue_master(
        connection, "master.product", code, payload, base_revision=int(row["hub_revision"] or 0)
    )
    if row["source"] != "mes":
        connection.execute("UPDATE mes_products SET sync_state = 'pending' WHERE code = ?", (code,))


def enqueue_station(connection: sqlite3.Connection, code: str, *, include_mes: bool = False) -> None:
    """把一条本地工站按当前内容入队（同事务调用）。"""
    row = connection.execute("SELECT * FROM mes_stations WHERE code = ?", (code,)).fetchone()
    if row is None or (row["source"] == "mes" and not include_mes):
        return
    payload = _station_payload(row)
    outbox.enqueue_master(
        connection, "master.station", code, payload, base_revision=int(row["hub_revision"] or 0)
    )
    if row["source"] != "mes":
        connection.execute("UPDATE mes_stations SET sync_state = 'pending' WHERE code = ?", (code,))


def enqueue_flow(connection: sqlite3.Connection, script_id: int, *, op: str = "upsert") -> None:
    """把一条流程按当前内容入队；删除时 op='delete'（同事务调用）。"""
    row = connection.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
    if row is None:
        return
    uid = row["uid"]
    if not uid:
        return
    payload = _flow_payload(row) if op == "upsert" else {"uid": uid}
    outbox.enqueue_master(
        connection, "master.flow", uid, payload, op=op, base_revision=int(row["hub_revision"] or 0)
    )
    if op == "upsert":
        connection.execute(
            "UPDATE scripts SET sync_state = 'pending', content_hash = ? WHERE uid = ?",
            (payload["content_hash"], uid),
        )
    else:
        connection.execute("UPDATE scripts SET sync_state = 'pending' WHERE uid = ?", (uid,))


def enqueue_delete(connection: sqlite3.Connection, entity: str, key: str, base_revision: int = 0) -> None:
    """产品/工站硬删除前入队墓碑（调用方在同一事务里删除本地行）。"""
    kind = f"master.{entity}"
    outbox.enqueue_master(connection, kind, key, {entity: key}, op="delete", base_revision=base_revision)


# ---------- 载荷 ----------


def _product_payload(row: Any) -> dict[str, Any]:
    return {
        "code": row["code"],
        "name": row["name"],
        "spec": row["spec"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
        "origin": row["source"],
        "updated_at": row["updated_at"],
    }


def _station_payload(row: Any) -> dict[str, Any]:
    return {
        "code": row["code"],
        "name": row["name"],
        "line": row["line"],
        "station_type": row["station_type"],
        "product_model": row["product_model"],
        "enabled": bool(row["enabled"]),
        "origin": row["source"],
        "updated_at": row["updated_at"],
    }


def _flow_payload(row: Any) -> dict[str, Any]:
    definition = json.loads(row["definition_json"])
    return {
        "uid": row["uid"],
        "name": row["name"],
        "product_model": row["product_model"],
        "station_code": row["station_code"],
        "version": int(row["version"]),
        "enabled": bool(row["enabled"]),
        "definition": definition,
        "updated_at": row["updated_at"],
        "content_hash": flow_content_hash(
            row["name"], row["product_model"], row["station_code"], row["version"], row["enabled"], definition
        ),
    }


def _user_payload(row: Any) -> dict[str, Any]:
    return {
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "features": json.loads(row["features"]) if row["features"] else None,
        "password_salt": row["password_salt"],
        "password_hash": row["password_hash"],
        "enabled": bool(row["enabled"]),
        "updated_at": row["updated_at"],
    }


def enqueue_user_change(db: Any, username: str, *, op: str = "upsert") -> None:
    """本地账号/权限/密码变更后入队 master.user（未启用 Hub 同步时不入队，单机本地自管）。"""
    from .hub_settings import load_config as load_hub_config

    try:
        if not load_hub_config(db).get("enabled"):
            return
        if op == "delete":
            payload = {"username": username, "updated_at": utc_now()}
            base_rev = 0
        else:
            row = db.one("SELECT * FROM users WHERE username = ?", (username,))
            if row is None:
                return
            payload = _user_payload(row)
            base_rev = int(row["hub_revision"] or 0)
        with db.transaction() as connection:
            outbox.enqueue_master(connection, "master.user", username, payload, op=op, base_revision=base_rev)
    except Exception:  # noqa: BLE001 - 钩子失败不影响已提交的账号操作
        from ..utils import log_exception

        log_exception()


# ---------- 推送 ----------


def push_outbox_row(db: Any, client: HubClient, row: Any) -> str:
    """推送一条主数据 outbox；返回 ok/conflict/error/retry，调用方据此决定是否继续。"""
    kind = str(row["kind"])
    entity = kind.split(".", 1)[1]
    key = str(row["entity_key"])
    payload = json.loads(row["payload_json"] or "{}")
    try:
        result = client.push_master(
            {
                "entity": entity,
                "key": key,
                "op": row["op"],
                "base_revision": int(row["base_revision"] or 0),
                "payload": payload,
                "merge_latest": True,
            }
        )
    except HubResponseError as exc:
        if exc.status == 409:
            _handle_conflict(db, entity, key, payload, exc.payload)
            outbox.ack(db, int(row["id"]))
            return "conflict"
        if exc.status in (401, 403):
            # 凭据问题（token 被重置、设备被停用）：改好配置就能恢复，改动必须留着等；
            # 丢掉的话重置一次 token 就会清空待推送的流程/产品/工站
            _retry_later(db, row, str(exc))
            return "retry"
        if exc.status in (400, 422):
            # 配置/权限/校验类错误：不无限重试，记录后由页面处理
            _record_error(db, entity, key, 0, str(exc), payload)
            _set_sync_state(db, entity, key, "error")
            outbox.ack(db, int(row["id"]))
            return "error"
        _retry_later(db, row, str(exc))
        return "retry"
    except HubUnreachable as exc:
        _retry_later(db, row, str(exc), kind="unreachable")
        return "retry"

    revision = int((result or {}).get("revision") or 0)
    _apply_ack(db, entity, key, revision)
    _resolve_conflicts_on_ack(db, entity, key)
    outbox.ack(db, int(row["id"]))
    return "ok"


def _resolve_conflicts_on_ack(db: Any, entity: str, key: str) -> None:
    """本地改动被 Hub 接受后，同实体的未解决冲突已过时（本地最新内容已同步上去），自动了结。

    「本地改动被远端覆盖时留档」是 merge_latest 的设计，但落败一方的改动随后按 updated_at
    推上去获胜时，早前留档的冲突与三方真实数据已经对不上，留着只会累积成「僵尸冲突」并诱导
    误操作（如在过时条目上另存副本会凭空多出重复实体，第四轮测试 BUG-27）。
    """
    db.execute(
        "UPDATE sync_conflicts SET resolved_at = ?, resolution = 'auto_synced' "
        "WHERE entity = ? AND entity_key = ? AND resolved_at IS NULL",
        (utc_now(), entity, key),
    )


def _retry_later(db: Any, row: Any, error: str, *, kind: str = "rejected") -> None:
    """按尝试次数退避（5s、10s、20s… 最长 5 分钟），释放领取标记；原因写进同步状态供页面显示。"""
    attempts = int(row["attempts"] or 0) + 1
    delay = min(300, 5 * (2 ** min(attempts, 6)))
    next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    outbox.release_with_error(db, int(row["id"]), error, next_at)
    set_state(db, "last_error", str(error)[:500])
    set_state(db, "last_error_kind", kind)
    set_state(db, "last_error_at", utc_now())


def _apply_ack(db: Any, entity: str, key: str, revision: int) -> None:
    """推送成功后把本地行标记为已同步（flows 按 uid，产品/工站按 code）。"""
    if entity == "flow":
        db.execute(
            "UPDATE scripts SET hub_revision = ?, sync_state = 'synced' WHERE uid = ?",
            (revision, key),
        )
    elif entity == "product":
        db.execute(
            "UPDATE mes_products SET hub_revision = ?, sync_state = 'synced', sync_mode = 'hub' WHERE code = ?",
            (revision, key),
        )
    elif entity == "station":
        db.execute(
            "UPDATE mes_stations SET hub_revision = ?, sync_state = 'synced', sync_mode = 'hub' WHERE code = ?",
            (revision, key),
        )
    elif entity == "user":
        db.execute("UPDATE users SET hub_revision = ? WHERE username = ?", (revision, key))


def _handle_conflict(db: Any, entity: str, key: str, local_payload: dict[str, Any], response: Any) -> None:
    """推送 409：保存冲突，应用远端（服务端为准），本地状态标为 synced。"""
    remote = response.get("remote") if isinstance(response, dict) else None
    if not isinstance(remote, dict) or not isinstance(remote.get("payload"), dict):
        _record_error(db, entity, key, 0, "Hub 返回版本冲突但没有给出远端内容，请稍后重试", local_payload)
        _set_sync_state(db, entity, key, "error")
        return
    remote_payload = remote["payload"]
    if entity == "user":
        # 终端账号冲突按最新版本直接收敛到本地（sync_conflicts 的解决/另存副本逻辑只支持产品/工站/流程）
        revision = int(remote.get("revision") or 0)
        apply_single(db, entity, key, remote_payload, revision, "upsert")
        return
    if _payload_equal(entity, local_payload, remote_payload):
        return
    # 同一实体未处理前只留一条：推送 409 与拉取应用可能先后到达，重复插入只会让
    # 冲突列表越积越多、条目内容与真实数据对不上（第四轮测试 BUG-27）
    if db.one(
        "SELECT 1 FROM sync_conflicts WHERE entity = ? AND entity_key = ? AND resolved_at IS NULL LIMIT 1",
        (entity, key),
    ) is not None:
        return
    db.execute(
        "INSERT INTO sync_conflicts(entity, entity_key, local_json, remote_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (entity, key, json_dumps(local_payload), json_dumps(remote_payload), utc_now()),
    )
    revision = int(remote.get("revision") or 0)
    apply_single(db, entity, key, remote_payload, revision, "upsert")


def _record_error(db: Any, entity: str, key: str, revision: int, message: str, payload: dict[str, Any]) -> None:
    """记录一条应用/校验失败；同一实体只保留最近一条未解决的错误。"""
    db.execute(
        "INSERT INTO sync_errors(entity, entity_key, revision, message, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (entity, key, revision, str(message)[:1000], json_dumps(payload), utc_now()),
    )


def _set_sync_state(db: Any, entity: str, key: str, state: str) -> None:
    if entity == "user":
        return
    table, column = (("scripts", "uid") if entity == "flow" else
                     ("mes_products", "code") if entity == "product" else ("mes_stations", "code"))
    db.execute(f"UPDATE {table} SET sync_state = ? WHERE {column} = ?", (state, key))


# ---------- 拉取与应用 ----------


def pull_and_apply(db: Any, client: HubClient, *, wait: float = 0.0) -> int:
    """拉取一批变更并应用，返回应用的条数。

    ``wait`` > 0 时是长轮询：没有新变更就在服务端挂起这么多秒。调用方发现 ``has_more`` 时应当立刻再拉。
    """
    if not get_state(db, "user_snapshot_done", False) and hasattr(client, "get_terminal_user_snapshot"):
        try:
            snap = client.get_terminal_user_snapshot() or {}
            with db.transaction() as connection:
                for item in snap.get("users") or []:
                    _apply_user(connection, str(item.get("username") or ""), item, int(item.get("revision") or 0), "upsert", from_snapshot=True)
            set_state(db, "user_snapshot_done", True)
        except HubResponseError as exc:
            if exc.status == 404:
                set_state(db, "user_snapshot_done", True)
        except HubUnreachable:
            pass
    since = int(get_state(db, "master_cursor", 0))
    data = client.pull_changes(since, limit=PULL_BATCH, wait=wait) or {}
    changes = data.get("changes") or []
    if changes:
        _apply_changes(db, changes)
    set_state(db, "master_cursor", int(data.get("next_since", since)))
    if data.get("latest") is not None:
        set_state(db, "latest_revision", int(data.get("latest") or 0))
    if changes:
        touch_data_revision(db)
    return len(changes)


def touch_data_revision(db: Any) -> None:
    """本机主数据有变化（应用了下发的变更、固件到位）：版本号 +1，页面靠 ``/api/health`` 发现变化后刷新列表。"""
    set_state(db, "data_revision", int(get_state(db, "data_revision", 0) or 0) + 1)


def data_revision(db: Any) -> int:
    """本机主数据版本（每次下发的变更应用后 +1）。"""
    return int(get_state(db, "data_revision", 0) or 0)


def apply_single(db: Any, entity: str, key: str, payload: dict[str, Any], revision: int, op: str = "upsert") -> None:
    """应用单条远端实体（推送冲突时用）：独立事务。"""
    with db.transaction() as connection:
        _apply_one(connection, entity, key, payload, revision, op)


def _apply_changes(db: Any, changes: list[dict[str, Any]]) -> None:
    """应用一批变更：固件→产品→工站→流程→维修；单条失败记录 sync_errors，不阻塞其余变更。

    引用了还没到位的固件的流程变更先挂到那份固件的记录上，等固件到位后由 ``release_waiting`` 应用。
    """
    ordered = sorted(
        changes, key=lambda item: (_ENTITY_ORDER.get(str(item.get("entity")), 9), int(item.get("revision") or 0))
    )
    with db.transaction() as connection:
        for change in ordered:
            entity = str(change.get("entity") or "")
            key = str(change.get("key") or "")
            payload = change.get("payload") or {}
            revision = int(change.get("revision") or 0)
            op = str(change.get("op") or "upsert")
            try:
                if entity == "flow" and op != "delete":
                    firmware_sync.stage_missing_flow_firmware(connection, payload.get("definition"), revision)
                    needs = firmware_sync.dependencies(payload.get("definition"), firmware_sync.staged_names(connection))
                    if needs:
                        firmware_sync.hold(connection, change, needs)
                        continue
                _apply_one(connection, entity, key, payload, revision, op)
                if entity == "flow":
                    # 这条流程已经按最新内容应用（含删除）：别的固件记录里等它的旧版本作废
                    firmware_sync.unwait(connection, entity, key)
            except (ScriptValidationError, ValueError, KeyError) as exc:
                _record_error_conn(connection, entity, key, revision, str(exc), payload)


def release_waiting(db: Any) -> int:
    """放行等固件的流程变更：依赖的固件都已到位的那些拿来应用，返回应用的条数（固件到位后由同步管理器调用）。

    应用完条目才从等待表移除；挂起期间本机已经有更新版本的，直接作废。
    """
    ready = firmware_sync.due_waiting(db)
    if not ready:
        return 0
    firmware_sync.forget(db, [item for item in ready if not _newer_than_local(db, item)])
    fresh = [item for item in ready if _newer_than_local(db, item)]
    if fresh:
        _apply_changes(db, fresh)
        touch_data_revision(db)
    return len(fresh)


def _newer_than_local(db: Any, change: dict[str, Any]) -> bool:
    """挂起期间本机已经应用过更新的版本时，这条旧的不再应用。"""
    if change.get("entity") != "flow":
        return True
    row = db.one("SELECT hub_revision FROM scripts WHERE uid = ?", (str(change.get("key") or ""),))
    return row is None or int(row["hub_revision"] or 0) <= int(change.get("revision") or 0)


def _apply_one(
    connection: sqlite3.Connection,
    entity: str,
    key: str,
    payload: dict[str, Any],
    revision: int,
    op: str,
) -> None:
    if entity == "product":
        _apply_product(connection, key, payload, revision, op)
    elif entity == "station":
        _apply_station(connection, key, payload, revision, op)
    elif entity == "flow":
        _apply_flow(connection, key, payload, revision, op)
    elif entity == "firmware":
        # 只有清单：文件由 firmware 模块另行下载校验后登记
        firmware_sync.stage(connection, key, payload, revision, op)
    elif entity == "repair":
        _apply_repair(connection, key, payload, revision, op)
    elif entity == "user":
        _apply_user(connection, key, payload, revision, op)


def _deleted_sessions_conn(connection: sqlite3.Connection) -> dict[str, int]:
    from ..auth import DELETED_SESSIONS_KEY

    row = connection.execute("SELECT value_json FROM settings WHERE key = ?", (DELETED_SESSIONS_KEY,)).fetchone()
    try:
        stored = json.loads(row["value_json"]) if row and row["value_json"] else {}
    except (TypeError, ValueError):
        stored = {}
    return dict(stored) if isinstance(stored, dict) else {}


def _save_deleted_sessions_conn(connection: sqlite3.Connection, sessions: dict[str, int]) -> None:
    from ..auth import DELETED_SESSIONS_KEY

    connection.execute(
        "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (DELETED_SESSIONS_KEY, json_dumps(sessions), utc_now()),
    )


def _apply_user(
    connection: sqlite3.Connection,
    username: str,
    payload: dict[str, Any],
    revision: int,
    op: str,
    *,
    from_snapshot: bool = False,
) -> None:
    """把 Hub 的终端账号版本应用到本机 users 表（终端离线也能用该口令哈希登录）。"""
    row = connection.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if op == "delete" or payload.get("deleted"):
        if row is not None:
            edit_ts = str(payload.get("updated_at") or "")
            has_pending = connection.execute(
                "SELECT 1 FROM sync_outbox WHERE kind = 'master.user' AND entity_key = ? AND acked_at IS NULL LIMIT 1",
                (username,),
            ).fetchone()
            if has_pending and edit_ts and str(row["updated_at"] or "") > edit_ts:
                return
            sessions = _deleted_sessions_conn(connection)
            sessions[username] = max(int(sessions.get(username, 0)), int(row["session_version"]) + 1)
            _save_deleted_sessions_conn(connection, sessions)
            connection.execute("DELETE FROM users WHERE username = ?", (username,))
            connection.execute(
                "DELETE FROM sync_outbox WHERE kind = 'master.user' AND entity_key = ? AND acked_at IS NULL",
                (username,),
            )
        return

    pwd_salt = str(payload.get("password_salt") or "")
    pwd_hash = str(payload.get("password_hash") or "")
    if not pwd_salt or not pwd_hash:
        raise ValueError(f"终端账号 {username} 下发缺少密码盐或哈希")
    role = str(payload.get("role") or "operator")
    display_name = str(payload.get("display_name") or username)
    enabled = 1 if payload.get("enabled", True) else 0
    features_json = (
        json_dumps(payload["features"])
        if role != "admin" and payload.get("features") is not None
        else None
    )
    edit_ts = str(payload.get("updated_at") or "") or utc_now()

    if row is not None and not from_snapshot:
        has_pending = connection.execute(
            "SELECT 1 FROM sync_outbox WHERE kind = 'master.user' AND entity_key = ? AND acked_at IS NULL LIMIT 1",
            (username,),
        ).fetchone()
        if has_pending and str(row["updated_at"] or "") > edit_ts:
            return
    if from_snapshot and row is not None and str(row["updated_at"] or "") > edit_ts:
        return

    if row is not None:
        same = (
            row["password_salt"] == pwd_salt
            and row["password_hash"] == pwd_hash
            and row["display_name"] == display_name
            and row["role"] == role
            and str(row["features"] or "") == str(features_json or "")
            and int(row["enabled"]) == enabled
        )
        if same:
            connection.execute("UPDATE users SET hub_revision = ? WHERE username = ?", (revision, username))
            return
        cred_changed = (
            row["password_hash"] != pwd_hash or row["password_salt"] != pwd_salt or int(row["enabled"]) != enabled
        )
        session_version = int(row["session_version"]) + 1 if cred_changed else int(row["session_version"])
        created_at = str(row["created_at"] or edit_ts)
    else:
        sessions = _deleted_sessions_conn(connection)
        session_version = int(sessions.get(username, 0)) + 1
        created_at = edit_ts

    connection.execute(
        "INSERT INTO users(username, display_name, role, features, password_salt, password_hash, enabled, "
        "session_version, created_at, updated_at, hub_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(username) DO UPDATE SET display_name = excluded.display_name, role = excluded.role, "
        "features = excluded.features, password_salt = excluded.password_salt, password_hash = excluded.password_hash, "
        "enabled = excluded.enabled, session_version = excluded.session_version, "
        "updated_at = excluded.updated_at, hub_revision = excluded.hub_revision",
        (
            username, display_name, role, features_json, pwd_salt, pwd_hash, enabled, session_version,
            created_at, edit_ts, revision,
        ),
    )
    connection.execute(
        "DELETE FROM sync_outbox WHERE kind = 'master.user' AND entity_key = ? AND acked_at IS NULL",
        (username,),
    )


def _apply_repair(connection: sqlite3.Connection, key: str, payload: dict[str, Any], revision: int, op: str) -> None:
    """维修登记是主服务端上下发的只读数据：按编号覆盖，删除直接删行。"""
    repair_id = int(str(key).strip() or 0)
    if op == "delete" or payload.get("deleted"):
        connection.execute("DELETE FROM repair_records WHERE id = ?", (repair_id,))
        return
    values = [str(payload.get(field) or "") for field in _REPAIR_FIELDS]
    connection.execute(
        "INSERT INTO repair_records(id, sn, product_model, station_code, flow_uid, report_no, defect_code, "
        "phenomenon, cause, action, parts, operator, result, minutes, note, created_by, created_at, updated_at, "
        "revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET sn = excluded.sn, product_model = excluded.product_model, "
        "station_code = excluded.station_code, flow_uid = excluded.flow_uid, report_no = excluded.report_no, "
        "defect_code = excluded.defect_code, phenomenon = excluded.phenomenon, cause = excluded.cause, "
        "action = excluded.action, parts = excluded.parts, operator = excluded.operator, result = excluded.result, "
        "minutes = excluded.minutes, note = excluded.note, created_by = excluded.created_by, "
        "created_at = excluded.created_at, revision = excluded.revision",
        (
            repair_id,
            *values,
            int(payload.get("minutes") or 0),
            str(payload.get("note") or ""),
            str(payload.get("created_by") or ""),
            str(payload.get("created_at") or utc_now()),
            utc_now(),
            revision,
        ),
    )


def _payload_equal(entity: str, left: dict[str, Any], right: dict[str, Any]) -> bool:
    """比较两份载荷是否等价：等价时（例如自己的改动绕一圈回来）不记冲突。"""
    if entity == "flow":
        return str(left.get("content_hash") or "") == str(right.get("content_hash") or "")
    if entity == "user":
        for field in ("display_name", "role", "password_hash", "enabled"):
            a, b = left.get(field), right.get(field)
            if field == "enabled":
                a, b = bool(a), bool(b)
            if a != b:
                return False
        fa = [str(x) for x in left["features"]] if left.get("features") else []
        fb = [str(x) for x in right["features"]] if right.get("features") else []
        return fa == fb
    if entity == "product":
        keys = ("code", "name", "spec", "description", "enabled")
    else:
        keys = ("code", "name", "line", "station_type", "product_model", "enabled")
    for key in keys:
        a, b = left.get(key), right.get(key)
        if key == "enabled":
            a, b = bool(a if a is not None else True), bool(b if b is not None else True)
        elif isinstance(a, str) or isinstance(b, str):
            a, b = str(a or ""), str(b or "")
        if a != b:
            return False
    return True


def _apply_product(connection: sqlite3.Connection, code: str, payload: dict[str, Any], revision: int, op: str) -> None:
    row = connection.execute("SELECT * FROM mes_products WHERE code = ?", (code,)).fetchone()
    if row is not None and row["source"] == "mes":
        return  # MES 是上游权威，终端保留 MES 版本
    if row is not None and row["sync_state"] == "pending":
        local = _product_payload(row)
        if not _payload_equal("product", local, payload):
            _conflict_conn(connection, "product", code, local, payload, revision)
    if op == "delete":
        if row is not None:
            connection.execute("DELETE FROM mes_products WHERE code = ?", (code,))
        return
    now = utc_now()
    if row is None:
        connection.execute(
            "INSERT INTO mes_products(code, name, spec, description, enabled, source, sync_mode, synced_at, "
            "created_at, updated_at, hub_revision, sync_state) "
            "VALUES (?, ?, ?, ?, ?, 'local', ?, ?, ?, ?, ?, 'synced')",
            (
                code,
                str(payload.get("name") or code),
                str(payload.get("spec") or ""),
                str(payload.get("description") or ""),
                1 if payload.get("enabled", True) else 0,
                "hub",
                now,
                now,
                now,
                revision,
            ),
        )
    else:
        connection.execute(
            "UPDATE mes_products SET code = ?, name = ?, spec = ?, description = ?, enabled = ?, "
            "sync_mode = ?, synced_at = ?, hub_revision = ?, sync_state = 'synced', updated_at = ? WHERE code = ?",
            (
                code,
                str(payload.get("name") or code),
                str(payload.get("spec") or ""),
                str(payload.get("description") or ""),
                1 if payload.get("enabled", True) else 0,
                "hub",
                now,
                revision,
                now,
                code,
            ),
        )


def _apply_station(connection: sqlite3.Connection, code: str, payload: dict[str, Any], revision: int, op: str) -> None:
    row = connection.execute("SELECT * FROM mes_stations WHERE code = ?", (code,)).fetchone()
    if row is not None and row["source"] == "mes":
        return
    if row is not None and row["sync_state"] == "pending":
        local = _station_payload(row)
        if not _payload_equal("station", local, payload):
            _conflict_conn(connection, "station", code, local, payload, revision)
    if op == "delete":
        if row is not None:
            connection.execute("DELETE FROM mes_stations WHERE code = ?", (code,))
        return
    now = utc_now()
    if row is None:
        connection.execute(
            "INSERT INTO mes_stations(code, name, line, station_type, product_model, enabled, source, sync_mode, "
            "synced_at, created_at, updated_at, hub_revision, sync_state) "
            "VALUES (?, ?, ?, ?, ?, ?, 'local', ?, ?, ?, ?, ?, 'synced')",
            (
                code,
                str(payload.get("name") or code),
                str(payload.get("line") or ""),
                str(payload.get("station_type") or ""),
                str(payload.get("product_model") or ""),
                1 if payload.get("enabled", True) else 0,
                "hub",
                now,
                now,
                now,
                revision,
            ),
        )
    else:
        connection.execute(
            "UPDATE mes_stations SET code = ?, name = ?, line = ?, station_type = ?, product_model = ?, enabled = ?, "
            "sync_mode = ?, synced_at = ?, hub_revision = ?, sync_state = 'synced', updated_at = ? WHERE code = ?",
            (
                code,
                str(payload.get("name") or code),
                str(payload.get("line") or ""),
                str(payload.get("station_type") or ""),
                str(payload.get("product_model") or ""),
                1 if payload.get("enabled", True) else 0,
                "hub",
                now,
                revision,
                now,
                code,
            ),
        )


def _setting_text(connection: sqlite3.Connection, key: str, default: str = "") -> str:
    """事务内读 settings 表的字符串值（value_json 是 JSON 编码的）。"""
    row = connection.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        value = json.loads(row["value_json"])
    except (ValueError, TypeError):
        return default
    return default if value is None else str(value)


def _apply_flow(connection: sqlite3.Connection, uid: str, payload: dict[str, Any], revision: int, op: str) -> None:
    # 下发范围（P4b）：station 模式下，非本工站绑定的流程不在本终端落地——
    # 换工位的机器跑不了别的工站的流程（防呆）；范围与工站由心跳里的指派写进 settings。
    if _setting_text(connection, "device_flow_scope", "all") == "station":
        my_station = _setting_text(connection, "station_id")
        flow_station = str(payload.get("station_code") or "")
        if flow_station and my_station and flow_station != my_station:
            logger.info(
                "按工站过滤下发：流程 %s 绑定工站 %s，不属于本机工站 %s，跳过落地",
                uid, flow_station, my_station,
            )
            return
    row = connection.execute("SELECT * FROM scripts WHERE uid = ?", (uid,)).fetchone()
    if row is not None and row["sync_state"] == "pending":
        local = _flow_payload(row)
        if not _payload_equal("flow", local, payload):
            _conflict_conn(connection, "flow", uid, local, payload, revision)
    if op == "delete":
        if row is not None:
            connection.execute(
                "UPDATE scripts SET enabled = 0, deleted_at = ?, sync_state = 'synced', hub_revision = ? WHERE uid = ?",
                (utc_now(), revision, uid),
            )
        return
    definition = payload.get("definition") or {}
    step_count = len(definition.get("steps") or []) if isinstance(definition, dict) else 0
    _ensure_comm_items(connection, definition)
    now = utc_now()
    version = int(payload.get("version") or 1)
    enabled = 1 if payload.get("enabled", True) else 0
    content_hash = str(payload.get("content_hash") or sha256_json(definition))
    try:
        compiled = compile_script(definition, _comm_items(connection), None)
        definition_json = json_dumps(compiled)
        step_count = len(compiled.get("steps") or [])
        content_hash = flow_content_hash(
            payload.get("name") or uid,
            payload.get("product_model") or "",
            payload.get("station_code") or "",
            version,
            enabled,
            compiled,
        )
    except ScriptValidationError as exc:
        definition_json = json_dumps(definition)
        enabled = 0
        _record_error_conn(
            connection,
            "flow",
            uid,
            revision,
            f"流程校验失败，已停用：{exc}",
            payload,
        )
    if row is None:
        connection.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, "
            "step_count, created_at, updated_at, deleted_at, hub_revision, sync_state, content_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 'synced', ?)",
            (
                uid,
                str(payload.get("name") or uid),
                str(payload.get("product_model") or ""),
                str(payload.get("station_code") or ""),
                version,
                enabled,
                definition_json,
                step_count,
                now,
                now,
                revision,
                content_hash,
            ),
        )
    else:
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = ?, enabled = ?, "
            "definition_json = ?, step_count = ?, updated_at = ?, deleted_at = NULL, hub_revision = ?, sync_state = 'synced', "
            "content_hash = ? WHERE uid = ?",
            (
                str(payload.get("name") or uid),
                str(payload.get("product_model") or ""),
                str(payload.get("station_code") or ""),
                version,
                enabled,
                definition_json,
                step_count,
                now,
                revision,
                content_hash,
                uid,
            ),
        )


def _comm_items(connection: sqlite3.Connection) -> dict[str, str]:
    """本地已有通讯项（名字 → 协议类型），供 compile_script 校验引用。"""
    return {row["name"]: row["protocol"] or row["name"] for row in connection.execute("SELECT name, protocol FROM protocol_configs")}


def _ensure_comm_items(connection: sqlite3.Connection, definition: dict[str, Any]) -> None:
    """流程引用的自定义通讯项本地不存在时，按协议类型自动建一条默认配置（端口待工程师填）。"""
    existing = _comm_items(connection)
    for node in iter_test_nodes(definition):
        comm = node.get("comm")
        protocol = node.get("protocol")
        if not comm or not protocol or comm in existing:
            continue
        preset = PRESET_COMM_ITEMS.get(comm)
        default = preset["config"] if preset else DEFAULT_PROTOCOL_CONFIGS.get(str(protocol), {})
        label = preset["label"] if preset else f"{comm}（来自主服务端）"
        connection.execute(
            "INSERT OR IGNORE INTO protocol_configs(name, config_json, updated_at, label, protocol) "
            "VALUES (?, ?, ?, ?, ?)",
            (comm, json_dumps(default), utc_now(), label, protocol),
        )
        existing[comm] = str(protocol)


def _conflict_conn(
    connection: sqlite3.Connection,
    entity: str,
    key: str,
    local: dict[str, Any],
    remote: dict[str, Any],
    revision: int,
) -> None:
    # 同一实体在未处理前只保留一条冲突：推送 409 后应用远端时还会再走到这里一次
    if connection.execute(
        "SELECT 1 FROM sync_conflicts WHERE entity = ? AND entity_key = ? AND resolved_at IS NULL LIMIT 1",
        (entity, key),
    ).fetchone() is not None:
        return
    connection.execute(
        "INSERT INTO sync_conflicts(entity, entity_key, local_json, remote_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (entity, key, json_dumps(local), json_dumps(remote), utc_now()),
    )


def _record_error_conn(
    connection: sqlite3.Connection, entity: str, key: str, revision: int, message: str, payload: dict[str, Any]
) -> None:
    connection.execute(
        "INSERT INTO sync_errors(entity, entity_key, revision, message, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (entity, key, revision, str(message)[:1000], json_dumps(payload), utc_now()),
    )


# ---------- 游标 ----------


def get_state(db: Any, key: str, default: Any = None) -> Any:
    """读取 sync_state 里的 JSON 值。"""
    row = db.one("SELECT value_json FROM sync_state WHERE key = ?", (key,))
    if row is None:
        return default
    try:
        return json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        return default


def set_state(db: Any, key: str, value: Any) -> None:
    """写入 sync_state（值按 JSON 存）。"""
    db.execute(
        "INSERT INTO sync_state(key, value_json) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
        (key, json_dumps(value)),
    )
