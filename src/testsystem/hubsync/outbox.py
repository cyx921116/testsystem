"""终端侧同步发件箱：把待上行数据与业务写入放在同一个事务里排队。

设计要点：
- 主数据按 (kind, entity_key) 合并：同一实体在未发送前的多次编辑只保留最新载荷；
  已经在发送中的行（claimed_at 非空）不再合并，新的改动会另排一行，避免“发送完把新改动确认掉”。
- base_revision 取该实体最后一次从 Hub 应用的 revision；合并时保留最早的值（并发基线不变）。
- 运行包等大载荷不进数据库，写文件后只存 payload_path。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from ..utils import json_dumps, utc_now


def enqueue_master(
    connection: sqlite3.Connection,
    kind: str,
    entity_key: str,
    payload: dict[str, Any],
    *,
    op: str = "upsert",
    base_revision: int = 0,
    depends_on: str | None = None,
) -> int:
    """主数据入队（调用方负责事务）：同实体未发送的改动合并成一行，返回 outbox id。"""
    now = utc_now()
    row = connection.execute(
        "SELECT id, edit_seq FROM sync_outbox "
        "WHERE kind = ? AND entity_key = ? AND acked_at IS NULL AND claimed_at IS NULL",
        (kind, entity_key),
    ).fetchone()
    if row is not None:
        connection.execute(
            "UPDATE sync_outbox SET payload_json = ?, op = ?, edit_seq = edit_seq + 1, "
            "next_attempt_at = NULL, last_error = NULL, depends_on = COALESCE(?, depends_on) WHERE id = ?",
            (json_dumps(payload), op, depends_on, row["id"]),
        )
        return int(row["id"])
    cursor = connection.execute(
        "INSERT INTO sync_outbox(kind, entity_key, op, payload_json, depends_on, base_revision, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, entity_key, op, json_dumps(payload), depends_on, int(base_revision), now),
    )
    return int(cursor.lastrowid)


def enqueue_bundle(
    connection: sqlite3.Connection,
    kind: str,
    entity_key: str,
    payload_path: str,
    *,
    op: str = "upsert",
) -> int:
    """大载荷（运行包）入队：payload 已写到 payload_path，这里只记路径。

    同一运行已经有未发送的行时更新路径而不是再插一行（补传历史可能碰到仍在排队的运行），
    避免撞上 ``(kind, entity_key)`` 的部分唯一索引。
    """
    row = connection.execute(
        "SELECT id FROM sync_outbox WHERE kind = ? AND entity_key = ? AND acked_at IS NULL AND claimed_at IS NULL",
        (kind, entity_key),
    ).fetchone()
    if row is not None:
        connection.execute(
            "UPDATE sync_outbox SET payload_path = ?, op = ?, next_attempt_at = NULL, last_error = NULL WHERE id = ?",
            (payload_path, op, row["id"]),
        )
        return int(row["id"])
    cursor = connection.execute(
        "INSERT INTO sync_outbox(kind, entity_key, op, payload_path, created_at) VALUES (?, ?, ?, ?, ?)",
        (kind, entity_key, op, payload_path, utc_now()),
    )
    return int(cursor.lastrowid)


def pending_counts(db: Any) -> dict[str, int]:
    """未确认的待发数量（按 kind 分组），同步页展示用。"""
    rows = db.all(
        "SELECT kind, COUNT(*) AS count FROM sync_outbox WHERE acked_at IS NULL GROUP BY kind ORDER BY kind"
    )
    return {row["kind"]: int(row["count"]) for row in rows}


def oldest_pending(db: Any) -> str | None:
    """最早一条待发记录的时间（用于判断断网堆积了多久）。"""
    row = db.one("SELECT created_at FROM sync_outbox WHERE acked_at IS NULL ORDER BY id LIMIT 1")
    return row["created_at"] if row else None


def claim_next(db: Any, kinds: tuple[str, ...], *, strict: bool = False) -> Any | None:
    """领取一条待发记录（先到先发）；返回行，没有可发的返回 None。

    ``strict=True`` 用于主数据：只看最早一条，如果它还在退避等待就返回 None，
    避免后面的流程/工站越过失败的产品先发出去。测试数据的各类事件互不依赖，用默认的
    到期筛选即可。
    """
    if not kinds:
        return None
    placeholders = ",".join("?" for _ in kinds)
    now = utc_now()
    with db.transaction() as connection:
        if strict:
            row = connection.execute(
                f"SELECT * FROM sync_outbox WHERE acked_at IS NULL AND claimed_at IS NULL "
                f"AND kind IN ({placeholders}) AND (depends_on IS NULL OR NOT EXISTS ("
                f"SELECT 1 FROM sync_outbox d WHERE d.kind = 'run' AND d.entity_key = sync_outbox.depends_on "
                f"AND d.acked_at IS NULL)) ORDER BY id LIMIT 1",
                (*kinds,),
            ).fetchone()
            if row is None:
                return None
            next_attempt = row["next_attempt_at"]
            if next_attempt and next_attempt > now:
                return None
        else:
            row = connection.execute(
                f"SELECT * FROM sync_outbox WHERE acked_at IS NULL AND claimed_at IS NULL "
                f"AND kind IN ({placeholders}) AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                f"AND (depends_on IS NULL OR NOT EXISTS ("
                f"SELECT 1 FROM sync_outbox d WHERE d.kind = 'run' AND d.entity_key = sync_outbox.depends_on "
                f"AND d.acked_at IS NULL)) ORDER BY id LIMIT 1",
                (*kinds, now),
            ).fetchone()
        if row is None:
            return None
        connection.execute("UPDATE sync_outbox SET claimed_at = ? WHERE id = ?", (now, row["id"]))
        return db.one("SELECT * FROM sync_outbox WHERE id = ?", (row["id"],))


def release_stale_claims(db: Any, minutes: int = 10) -> None:
    """释放长时间停留在“已领取”状态的行（发送过程中进程崩溃/异常退出留下的）。"""
    from datetime import UTC, datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(minutes=max(0, minutes))).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    db.execute(
        "UPDATE sync_outbox SET claimed_at = NULL WHERE acked_at IS NULL AND claimed_at IS NOT NULL AND claimed_at < ?",
        (cutoff,),
    )


def ack(db: Any, outbox_id: int) -> None:
    """发送成功：标记已确认（保留 7 天便于排查，由维护任务清理）。"""
    db.execute("UPDATE sync_outbox SET acked_at = ?, last_error = NULL WHERE id = ?", (utc_now(), outbox_id))


def release_with_error(db: Any, outbox_id: int, error: str, next_attempt_at: str | None) -> None:
    """发送失败：释放领取标记、累计次数、记录错误并安排下次重试。"""
    db.execute(
        "UPDATE sync_outbox SET claimed_at = NULL, attempts = attempts + 1, last_error = ?, "
        "next_attempt_at = ? WHERE id = ?",
        (str(error)[:500], next_attempt_at, outbox_id),
    )


def claim_state(db: Any, outbox_id: int) -> Any | None:
    """读取一条 outbox 的当前状态（确认前用来判断发送期间是否又有新编辑）。"""
    return db.one("SELECT * FROM sync_outbox WHERE id = ?", (outbox_id,))


def purge_acked(db: Any, days: int = 7) -> int:
    """清理已确认的 outbox 行（保留几天便于排查），返回删除条数。"""
    from datetime import UTC, datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(days=max(0, days))).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return db.execute("DELETE FROM sync_outbox WHERE acked_at IS NOT NULL AND acked_at < ?", (cutoff,))
