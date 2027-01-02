"""终端实时状态：心跳上报（设备侧）与控制台的实时查询。

终端在测试进行中每 3 秒、空闲时每 30 秒 POST 一次 ``/api/v1/status``：正在跑的测试与进度、
老化概况、待上传队列长度、已经拉取到的主数据版本。控制台每几秒读一次 ``/api/hub/live``，
得到每台终端的在线 / 空闲 / 在测 / 老化状态、在测产品的 SN 与进度、各终端的主数据是否已同步。

心跳另外按小时累计每台终端的活动时长（``device_activity``：在线 / 有活 / 在测 / 调试 / 老化 / 烧录各多少秒），
两次心跳之间的这段时间算作在线，状态取这次心跳报的——利用率、节拍、在线时长这些“时间类”指标从这里算。
两次心跳的间隔超过 ``OFFLINE_AFTER_S`` 就不折算（中间是离线的）。

除此之外实时状态只是“最近一次心跳”的快照：不落历史，也不上报云端（云端看板用上传的运行包算）。
超过 ``OFFLINE_AFTER_S`` 没有任何心跳（握手、拉取、状态上报都算）就判为离线。
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..utils import _utc_text, json_dumps, utc_now
from .context import HubContext
from .devices import SITE_WIDE, device_dependency
from .stats_common import data_generation

#: 超过这么久没有任何心跳就认为离线：空闲时 30 秒一次心跳，90 秒 = 连续漏了两次才判离线
OFFLINE_AFTER_S = 90

logger = logging.getLogger("testsystem")


class RunStatus(BaseModel):
    """一台终端正在跑的那次正式测试（单步调试不算，它不产生报告）。"""

    run_id: str = Field(default="", max_length=64)
    sn: str = Field(default="", max_length=120)
    product_model: str = Field(default="", max_length=64)
    flow_uid: str = Field(default="", max_length=120)
    flow_name: str = Field(default="", max_length=200)
    started_at: str = Field(default="", max_length=64)
    elapsed_ms: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0, le=100000)
    done: int = Field(default=0, ge=0, le=100000)
    passed: int = Field(default=0, ge=0, le=100000)
    failed: int = Field(default=0, ge=0, le=100000)
    skipped: int = Field(default=0, ge=0, le=100000)
    current_item: str = Field(default="", max_length=200)


class AgingChannel(BaseModel):
    """一路老化通道的概况。"""

    channel_no: int = Field(default=0, ge=0)
    sn: str = Field(default="", max_length=120)
    status: str = Field(default="", max_length=32)
    cycle: int = Field(default=0, ge=0)
    cycles: int = Field(default=0, ge=0)


class AgingStatus(BaseModel):
    """一个正在跑的老化任务。"""

    job_id: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=200)
    started_at: str = Field(default="", max_length=64)
    channels: list[AgingChannel] = Field(default_factory=list, max_length=64)


class StatusPayload(BaseModel):
    """终端心跳：正在跑的测试、老化任务、烧录台任务、待上传队列长度与已拉取到的主数据版本。"""

    device_id: str = Field(default="", max_length=64)
    app_version: str = Field(default="", max_length=32)
    master_cursor: int = Field(default=0, ge=0)
    run: RunStatus | None = None
    # 有单步调试在跑（不产生报告，但工位是被占着的）
    debug: bool = False
    # 烧录台排队 / 执行中的任务数
    flash: int = Field(default=0, ge=0, le=1000000)
    queue: int = Field(default=0, ge=0, le=1000000)
    aging: AgingStatus | None = None
    sent_at: str = Field(default="", max_length=64)


def _loads(text: str) -> dict[str, Any]:
    """心跳 JSON → 字典；存坏了（不会，但别让一条坏数据搞挂整个实时页）当空处理。"""
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse(moment: str | None) -> datetime | None:
    """UTC ISO 时刻 → datetime；没有或解析不了返回 None。"""
    if not moment:
        return None
    try:
        value = datetime.fromisoformat(str(moment).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _bucket(moment: datetime) -> str:
    """时刻所在的小时桶（整点，UTC 文本）：device_activity 按它一行一行累计。"""
    return _utc_text(moment.replace(minute=0, second=0, microsecond=0))


def accumulate_activity(
    connection: Any,
    site_code: str,
    station_code: str,
    previous_at: str | None,
    now: datetime,
    *,
    device_pk: int = 0,
    offline_after_s: int = OFFLINE_AFTER_S,
    testing: bool = False,
    debug: bool = False,
    aging: bool = False,
    flash: bool = False,
) -> float:
    """把“上一次心跳到这一次”的时长记进工站活动表，返回记了多少秒。

    状态取这一次心跳报的（在测的测试从开始到结束会连续报很多次，取哪一次都差不多）。
    间隔为负或解析不了的（上一次的时间存坏了）不记；超过离线阈值的只记阈值这么长——中间是离线的，
    计入的窗口是“现在往前这么长”。窗口跨整点时按落在两个桶里的实际时长分开记；心跳次数记在当前桶。
    """
    previous = _parse(previous_at)
    if previous is None:
        return 0.0
    seconds = min(max((now - previous).total_seconds(), 0.0), float(offline_after_s))
    window_start = now - timedelta(seconds=seconds)
    boundary = now.replace(minute=0, second=0, microsecond=0)
    pieces: list[tuple[str, float]] = [(_bucket(now), seconds)]
    if seconds > 0 and window_start < boundary < now:
        tail = (now - boundary).total_seconds()
        pieces = [(_bucket(window_start), seconds - tail), (_bucket(now), tail)]
    for bucket, span in pieces:
        connection.execute(
            "INSERT INTO device_activity(site_code, device_pk, station_code, bucket, online_s, busy_s, testing_s, debug_s, "
            "aging_s, flash_s, heartbeats) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
            "ON CONFLICT(site_code, device_pk, bucket) DO UPDATE SET online_s = device_activity.online_s + excluded.online_s, "
            "busy_s = device_activity.busy_s + excluded.busy_s, station_code = excluded.station_code, "
            "testing_s = device_activity.testing_s + excluded.testing_s, debug_s = device_activity.debug_s + excluded.debug_s, "
            "aging_s = device_activity.aging_s + excluded.aging_s, flash_s = device_activity.flash_s + excluded.flash_s, "
            "heartbeats = device_activity.heartbeats + 1",
            (
                site_code,
                int(device_pk),
                station_code,
                bucket,
                span,
                span if (testing or debug or aging or flash) else 0.0,
                span if testing else 0.0,
                span if debug else 0.0,
                span if aging else 0.0,
                span if flash else 0.0,
            ),
        )
    return seconds


def _seconds_ago(moment: str | None, now: datetime) -> int | None:
    """一个 UTC 时刻距 now 多少秒；没有或解析不了返回 None。"""
    if not moment:
        return None
    try:
        then = datetime.fromisoformat(str(moment).replace("Z", "+00:00"))
        return max(0, int((now - then).total_seconds()))
    except (TypeError, ValueError):
        return None


def _run_view(run: dict[str, Any] | None) -> dict[str, Any] | None:
    """心跳里的运行信息 → 页面用的形状（补上进度百分比；类型不对的字段按 0 / 空处理）。"""
    if not isinstance(run, dict):
        return None

    def count(key: str) -> int:
        try:
            return max(0, int(run.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    total, done = count("total"), count("done")
    view = {
        key: str(run.get(key) or "")
        for key in ("run_id", "sn", "product_model", "flow_uid", "flow_name", "started_at", "current_item")
    }
    view.update(
        elapsed_ms=count("elapsed_ms"),
        total=total,
        done=done,
        passed=count("passed"),
        failed=count("failed"),
        skipped=count("skipped"),
        progress=round(done / total * 100) if total else None,
    )
    return view


def _aging_view(aging: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(aging, dict):
        return None
    channels = []
    for item in aging.get("channels") or []:
        if not isinstance(item, dict):
            continue
        try:
            cycle, cycles = max(0, int(item.get("cycle") or 0)), max(0, int(item.get("cycles") or 0))
        except (TypeError, ValueError):
            cycle, cycles = 0, 0
        channels.append(
            {
                "channel_no": item.get("channel_no"),
                "sn": str(item.get("sn") or ""),
                "status": str(item.get("status") or ""),
                "cycle": cycle,
                "cycles": cycles,
            }
        )
    running = sum(1 for item in channels if item["status"] == "RUNNING")
    failed = sum(1 for item in channels if item["status"] in ("FAIL", "ERROR"))
    return {
        "job_id": str(aging.get("job_id") or ""),
        "name": str(aging.get("name") or ""),
        "started_at": str(aging.get("started_at") or ""),
        "channels": channels,
        "running": running,
        "failed": failed,
    }


def _terminal(row: Any, latest: int, cutoff: str, now: datetime) -> dict[str, Any]:
    """一行设备（左连它的实时状态）→ 页面上的一台终端。离线终端不再显示它最后一次报的在测 / 老化。"""
    online = bool(row["enabled"]) and bool(row["last_seen_at"]) and str(row["last_seen_at"]) >= cutoff
    status = _loads(row["status_json"]) if online else {}
    run = _run_view(status.get("run"))
    aging = _aging_view(status.get("aging"))
    debug = bool(status.get("debug")) if online else False
    try:
        flash = max(0, int(status.get("flash") or 0)) if online else 0
    except (TypeError, ValueError):
        flash = 0
    state = (
        "offline" if not online else "testing" if run else "aging" if aging
        else "debug" if debug else "flash" if flash else "idle"
    )
    cursor = int(row["master_cursor"] or 0)
    try:
        queue = max(0, int(status.get("queue") or 0))
    except (TypeError, ValueError):
        queue = 0
    return {
        "device_pk": int(row["device_pk"]) if row["device_pk"] is not None else 0,
        "station_code": row["station_code"],
        "name": row["name"],
        "site_code": row["site_code"],
        "device_id": row["device_id"] or "",
        "app_version": row["app_version"] or "",
        "enabled": bool(row["enabled"]),
        "online": online,
        "state": state,
        "last_seen_at": row["last_seen_at"],
        "last_seen_s": _seconds_ago(row["last_seen_at"], now),
        "master_cursor": cursor,
        "latest_revision": latest,
        "synced": cursor >= latest,
        "run": run,
        "debug": debug,
        "flash": flash,
        "queue": queue,
        "aging": aging,
    }


def _empty_summary() -> dict[str, int]:
    return dict.fromkeys(
        ("total", "enabled", "online", "offline", "testing", "aging", "debug", "flash", "idle", "synced"), 0
    )


def build_live(db: Any, identity: Any, *, now: datetime | None = None, offline_after_s: int = OFFLINE_AFTER_S) -> dict[str, Any]:
    """全部终端的实时状态与汇总。``db`` 是主数据所在的库（取最新版本），``identity`` 是设备注册表。"""
    now = now or datetime.now(UTC)
    cutoff = _utc_text(now - timedelta(seconds=offline_after_s))
    latest_row = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")
    latest = int(latest_row["revision"] if latest_row else 0)
    rows = identity.all(
        "SELECT d.id AS device_pk, d.station_code, d.name, d.site_code, d.device_id, d.app_version, d.last_seen_at, d.enabled, "
        "s.master_cursor, s.status_json FROM devices d "
        "LEFT JOIN device_status s ON s.device_pk = d.id "
        f"WHERE d.station_code <> ? ORDER BY d.station_code, d.id",
        (SITE_WIDE,),
    )
    terminals = [_terminal(row, latest, cutoff, now) for row in rows]
    states = [item["state"] for item in terminals]
    testing = sorted(
        (
            {**item["run"], "station_code": item["station_code"], "station_name": item["name"]}
            for item in terminals
            if item["run"]
        ),
        key=lambda item: (str(item["started_at"]), str(item["run_id"])),
    )
    aging = [
        {**item["aging"], "station_code": item["station_code"], "station_name": item["name"]}
        for item in terminals
        if item["aging"]
    ]
    return {
        "supported": True,
        "server_time": utc_now(),
        "offline_after_s": offline_after_s,
        "latest_revision": latest,
        "data_revision": data_generation(),
        "terminals": terminals,
        "summary": {
            "total": len(terminals),
            "enabled": sum(1 for item in terminals if item["enabled"]),
            "online": sum(1 for state in states if state != "offline"),
            "offline": states.count("offline"),
            "testing": states.count("testing"),
            "aging": states.count("aging"),
            "debug": states.count("debug"),
            "flash": states.count("flash"),
            "idle": states.count("idle"),
            "synced": sum(1 for item in terminals if item["online"] and item["synced"]),
        },
        "testing": testing,
        "aging": aging,
    }


def create_live_router(ctx: HubContext) -> APIRouter:
    """构建实时状态路由：设备侧的 ``POST /api/v1/status`` 与控制台的 ``GET /api/hub/live``。"""
    router = APIRouter(tags=["Hub 实时状态"])
    require_device = device_dependency(ctx.identity)

    @router.post("/api/v1/status")
    def report(payload: StatusPayload, device: Any = Depends(require_device)) -> dict[str, Any]:
        """终端心跳：上报在测运行与进度、老化概况、队列长度和已拉取到的主数据版本。

        返回服务器当前的主数据版本——终端发现比自己的新就立刻去拉（长轮询之外的第二条路）。
        """
        if device["station_code"] == SITE_WIDE:
            raise HTTPException(403, "站点接入账号不代表某一台终端，不需要上报实时状态")
        if device["device_id"] and payload.device_id and payload.device_id != device["device_id"]:
            raise HTTPException(409, "该设备 token 已经绑定到另一台终端，请让管理员重置 token")
        now = utc_now()
        body = json_dumps(payload.model_dump(exclude_none=True))
        version = payload.app_version.strip()[:32] or str(device["app_version"] or "")
        aging = payload.aging is not None and any(item.status == "RUNNING" for item in payload.aging.channels)
        with ctx.identity.transaction() as connection:
            connection.execute(
                "UPDATE devices SET last_seen_at = ?, app_version = ? WHERE id = ?",
                (now, version, int(device["id"])),
            )
            # 先读上一次心跳的时间再覆盖它：两次心跳之间的时长记进本机活动（按小时累计，同工站多机分行）
            device_pk = int(device["id"])
            previous = connection.execute(
                "SELECT reported_at FROM device_status WHERE device_pk = ?",
                (device_pk,),
            ).fetchone()
            try:
                accumulate_activity(
                    connection,
                    device["site_code"],
                    device["station_code"],
                    previous["reported_at"] if previous is not None else None,
                    datetime.now(UTC),
                    device_pk=device_pk,
                    testing=payload.run is not None,
                    debug=payload.debug,
                    aging=aging,
                    flash=payload.flash > 0,
                )
            except Exception:  # noqa: BLE001 - 活动时长记不上不能影响心跳本身
                logger.exception("累计工站活动时长失败")
            connection.execute(
                "INSERT INTO device_status(site_code, device_pk, station_code, device_id, app_version, master_cursor, "
                "status_json, reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(site_code, device_pk) DO UPDATE SET device_id = excluded.device_id, "
                "station_code = excluded.station_code, "
                "app_version = excluded.app_version, "
                "master_cursor = MAX(device_status.master_cursor, excluded.master_cursor), "
                "status_json = excluded.status_json, reported_at = excluded.reported_at",
                (
                    device["site_code"],
                    device_pk,
                    device["station_code"],
                    payload.device_id or str(device["device_id"] or ""),
                    version,
                    int(payload.master_cursor),
                    body,
                    now,
                ),
            )
            # 在同一个写事务里读：心跳返回的版本一定不早于这次心跳之前提交的任何变更
            latest = int(connection.execute("SELECT COALESCE(MAX(revision), 0) FROM changes").fetchone()[0])
        identity = {
            "station_code": device["station_code"],
            "name": device["name"],
            "flow_scope": device["flow_scope"] if "flow_scope" in device.keys() else "all",
        }
        template_raw = ctx.identity.setting("policy_template")
        try:
            template = json.loads(template_raw) if template_raw else None
        except ValueError:
            template = None
        return {
            "ok": True,
            "server_time": now,
            "latest_revision": latest,
            # 指派身份与全局策略模板随心跳捎带：终端不一致时按这里的内容更新本地（P3）
            "identity": identity,
            "policy_template": template,
            "policy_revision": int(ctx.identity.setting("policy_template_revision") or 0),
        }

    @router.get("/api/hub/live")
    def live() -> dict[str, Any]:
        """实时状态：各终端在线 / 空闲 / 在测 / 老化、在测产品与进度、主数据是否已同步。

        实时状态只在厂内 Hub 上有（终端只连厂内 Hub，云端本期不转发）；云端返回 ``supported=false``。
        ``data_revision`` 是统计数据的代数，有新数据落库就变：控制台据此立刻刷新看板，不等它的刷新周期
        （心跳不算新数据，不会让它变）。
        """
        if ctx.cloud:
            return {
                "supported": False,
                "server_time": utc_now(),
                "offline_after_s": OFFLINE_AFTER_S,
                "latest_revision": 0,
                "data_revision": data_generation(),
                "terminals": [],
                "summary": _empty_summary(),
                "testing": [],
                "aging": [],
            }
        return build_live(ctx.identity, ctx.identity)

    return router
