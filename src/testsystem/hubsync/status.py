"""终端心跳负载：把本机此刻的状态整理成 ``POST /api/v1/status`` 的请求体。

心跳每几秒发一次，所以只做几次很轻的查询：正在跑的正式测试与它的进度、有没有单步调试占着工位、
正在跑的老化任务与各通道轮次、烧录台排队 / 执行中的任务数、待上传的队列长度、已经拉取到的主数据版本。
主服务端的实时看板（在测产品）和工站利用率（在测 / 调试 / 老化 / 烧录时长）都从这里来。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ..utils import utc_now
from ..version import APP_VERSION
from . import hub_settings, master

#: 烧录台“有活在跑”的任务状态
ACTIVE_FLASH_STATES = ("QUEUED", "RUNNING")
#: 一次心跳最多带多少路老化通道（与主服务端 StatusPayload 的上限一致）
MAX_CHANNELS = 64


def _elapsed_ms(started_at: str | None, now: datetime) -> int:
    """开始时刻距 now 多少毫秒；没有或解析不了按 0。"""
    if not started_at:
        return 0
    try:
        value = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return max(0, int((now - value).total_seconds() * 1000))


def _run_view(db: Any, row: Any, now: datetime) -> dict[str, Any]:
    """一条 RUNNING 的正式测试 → 心跳里的 run（带各项计数与已用时）。"""
    total = done = passed = failed = skipped = 0
    counts = db.all(
        "SELECT status, skipped, COUNT(*) AS n FROM test_items WHERE run_id = ? GROUP BY status, skipped", (row["id"],)
    )
    for item in counts:
        count = int(item["n"])
        total += count
        is_skipped = bool(item["skipped"])
        if item["status"] in ("PASS", "FAIL"):
            done += count
        if is_skipped:
            skipped += count
        elif item["status"] == "PASS":
            passed += count
        elif item["status"] == "FAIL":
            failed += count
    return {
        "run_id": str(row["id"]),
        "sn": str(row["sn"] or "")[:120],
        "product_model": str(row["product_model"] or "")[:64],
        "flow_uid": str(row["uid"] or "")[:120],
        "flow_name": str(row["script_name"] or "")[:200],
        "started_at": str(row["started_at"] or "")[:64],
        "elapsed_ms": _elapsed_ms(row["started_at"], now),
        "total": total,
        "done": done,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "current_item": str(row["current_item"] or "")[:200],
    }


def _aging_view(db: Any, now: datetime) -> dict[str, Any] | None:
    """正在跑的老化任务（取最早开始的那个）→ 心跳里的 aging；没有返回 None。"""
    job = db.one(
        "SELECT j.id, j.name, j.config_json, MIN(c.started_at) AS started_at FROM aging_jobs j "
        "JOIN aging_channels c ON c.job_id = j.id WHERE c.status = 'RUNNING' GROUP BY j.id "
        "ORDER BY started_at LIMIT 1"
    )
    if job is None:
        return None
    try:
        cycles = int((json.loads(job["config_json"] or "{}")).get("max_cycles") or 0)
    except (TypeError, ValueError, AttributeError):
        cycles = 0
    channels = [
        {
            "channel_no": int(item["channel_no"]),
            "sn": str(item["sn"] or "")[:120],
            "status": str(item["status"] or ""),
            "cycle": int(item["cycle_count"] or 0),
            "cycles": cycles,
        }
        for item in db.all(
            "SELECT channel_no, sn, status, cycle_count FROM aging_channels "
            "WHERE job_id = ? AND (status <> 'IDLE' OR sn IS NOT NULL) ORDER BY channel_no LIMIT ?",
            (job["id"], MAX_CHANNELS),
        )
    ]
    return {
        "job_id": str(job["id"]),
        "name": str(job["name"] or "")[:200],
        "started_at": str(job["started_at"] or "")[:64],
        "channels": channels,
    }


def build_status(db: Any) -> dict[str, Any]:
    """此刻的心跳请求体（字段与主服务端 hub.live.StatusPayload 一一对应）。"""
    now = datetime.now(UTC)
    run = db.one(
        "SELECT r.id, r.sn, r.product_model, r.started_at, r.current_item, s.uid, s.name AS script_name "
        "FROM test_runs r LEFT JOIN scripts s ON s.id = r.script_id "
        "WHERE r.status = 'RUNNING' AND r.debug = 0 ORDER BY r.started_at LIMIT 1"
    )
    debug = (
        db.one("SELECT 1 AS hit FROM test_runs WHERE status = 'RUNNING' AND debug = 1 LIMIT 1") is not None
    )
    return {
        "device_id": hub_settings.device_id(db),
        "app_version": APP_VERSION,
        "master_cursor": int(master.get_state(db, "master_cursor", 0) or 0),
        "run": _run_view(db, run, now) if run is not None else None,
        "debug": debug,
        "flash": int(
            db.one(
                f"SELECT COUNT(*) AS n FROM flash_jobs WHERE status IN ({','.join('?' * len(ACTIVE_FLASH_STATES))})",
                ACTIVE_FLASH_STATES,
            )["n"]
        ),
        "queue": int(db.one("SELECT COUNT(*) AS n FROM sync_outbox WHERE acked_at IS NULL")["n"]),
        "aging": _aging_view(db, now),
        "sent_at": utc_now(),
    }


def is_busy(payload: dict[str, Any]) -> bool:
    """工位此刻有没有活在跑（在测 / 调试 / 老化 / 烧录）：有的话心跳发密一点。"""
    return bool(payload.get("run") or payload.get("debug") or payload.get("aging") or payload.get("flash"))
