"""操作日志统计：终端上报的操作日志（audit_logs）与主服务端控制台的操作日志（console_audit）。

口径：

- 一条日志 = 一次改动数据的请求或一次被拒绝的访问（登录失败、越权），见终端的 ``audit`` 模块；
  控制台上的写操作记在账号库的 ``console_audit`` 里（``source = console``）。
- “失败” = ``success = 0``：操作没成功，或者被权限 / 登录校验拦下。
- 筛选（账号 / 操作 / 关键字）同时作用于统计与事件列表；事件列表按时间倒序，跨站点合并后截断。

统计部分由 ``compute_*`` 算成原始计数（跨站点相加），``render_audit`` 输出时才排序与截断。
"""
from __future__ import annotations

import json
from typing import Any

from .stats_common import bucket_case, bucket_labels, ranked, window_clause

#: 事件列表最多返回几条
EVENT_LIMIT = 500
#: 单个明细字段最多带多长
_DETAIL_WIDTH = 200
#: 登录成功的记录。默认不计入统计：每人每天登录几次，算进“操作次数”只会把真正的操作挤下去；
#: 登录失败照算（它是一次没成功的操作，也是安全上要盯的）。按操作名“登录”筛选或勾选“包含登录”时才带上
LOGIN_ACTION = "登录"


def _filters(
    username: str, action: str, q: str, alias: str, *, include_logins: bool = False
) -> tuple[str, list[Any]]:
    """按账号 / 操作 / 关键字筛选；关键字匹配操作对象、操作名、账号三处。"""
    clause, params = [], []
    if username:
        clause.append(f" AND {alias}.username = ?")
        params.append(username)
    if action:
        clause.append(f" AND {alias}.action = ?")
        params.append(action)
    elif not include_logins:
        clause.append(f" AND NOT ({alias}.action = '{LOGIN_ACTION}' AND {alias}.success = 1)")
    if q:
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        escape = "ESCAPE '\\'"
        clause.append(
            f" AND ({alias}.target LIKE ? {escape} OR {alias}.action LIKE ? {escape} "
            f"OR {alias}.username LIKE ? {escape})"
        )
        params += [pattern, pattern, pattern]
    return "".join(clause), params


def empty_audit(bounds: dict[str, Any]) -> dict[str, Any]:
    """空的原始统计（一个来源的起点）。"""
    return {
        "summary": {"total": 0, "failed": 0}, "by_action": {}, "by_user": {}, "by_station": {}, "failures": {},
        "trend": [{"total": 0, "failed": 0} for _ in range(bounds["count"])], "events": [],
    }


def _count(
    raw: dict[str, Any], *, action: str, username: str, station_code: str | None, count: int, failed: int, target: str = ""
) -> None:
    """累计一条分组：总数、按操作 / 账号 / 工站（``station_code`` 为 None 表示这个来源没有工站）。"""
    raw["summary"]["total"] += count
    raw["summary"]["failed"] += failed
    for group, key in (("by_action", action), ("by_user", username), ("by_station", station_code)):
        if key is None:
            continue
        entry = raw[group].setdefault(key, {"count": 0, "failed": 0})
        entry["count"] += count
        entry["failed"] += failed
    if failed:
        entry = raw["failures"].setdefault(
            f"{action}|{username}", {"action": action, "username": username, "count": 0, "example": target}
        )
        entry["count"] += failed


def _detail(text: Any) -> dict[str, Any]:
    """日志明细里的短字段（操作对象名称、原因、状态码…）；长值截断，不带配置内容。"""
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    view = {}
    for key, value in data.items():
        text_value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        view[str(key)[:32]] = text_value[:_DETAIL_WIDTH]
        if len(view) >= 8:
            break
    return view


def _event(row: Any, *, source: str, site: str, terminal: bool) -> dict[str, Any]:
    """一行日志 → 事件（终端日志带工站与状态码，控制台日志没有）。"""
    return {
        "source": source, "site": site,
        "created_at": row["created_at"], "username": str(row["username"] or ""), "role": str(row["role"] or ""),
        "action": str(row["action"] or ""), "target": str(row["target"] or ""), "ip": str(row["ip"] or ""),
        "station_code": str(row["station_code"]) if terminal else "",
        "status_code": int(row["status_code"] or 0) if terminal else 0,
        "detail": _detail(row["detail_json"]), "success": bool(row["success"]),
    }


def compute_terminal(
    db: Any, bounds: dict[str, Any], *, username: str = "", action: str = "", q: str = "", site: str = "",
    limit: int = 200, include_logins: bool = False
) -> dict[str, Any]:
    """一个站点库里终端上报的操作日志。"""
    raw = empty_audit(bounds)
    window, window_params = window_clause("created_at", bounds, "a")
    filters, filter_params = _filters(username, action, q, "a", include_logins=include_logins)
    buckets, bucket_params = bucket_case(bounds, "a", "created_at")
    args = (*window_params, *filter_params)
    for row in db.all(
        f"SELECT {buckets} AS bucket, a.station_code, a.username, a.action, a.success, COUNT(*) AS n, "
        f"MAX(a.target) AS target FROM audit_logs a WHERE 1 = 1{window}{filters} GROUP BY 1, 2, 3, 4, 5",
        (*bucket_params, *args),
    ):
        count = int(row["n"])
        failed = count if not row["success"] else 0
        _count(raw, action=str(row["action"]), username=str(row["username"] or ""), station_code=str(row["station_code"]),
               count=count, failed=failed, target=str(row["target"] or ""))
        index = int(row["bucket"])
        if 0 <= index < bounds["count"]:
            raw["trend"][index]["total"] += count
            raw["trend"][index]["failed"] += failed
    raw["events"] = [
        _event(row, source="terminal", site=site, terminal=True)
        for row in db.all(
            "SELECT a.station_code, a.local_id, a.created_at, a.username, a.role, a.action, a.target, a.detail_json, "
            f"a.ip, a.status_code, a.success FROM audit_logs a WHERE 1 = 1{window}{filters} "
            "ORDER BY a.created_at DESC, a.local_id DESC LIMIT ?",
            (*args, max(1, min(EVENT_LIMIT, limit))),
        )
    ]
    return raw


def compute_console(
    identity: Any, bounds: dict[str, Any], *, username: str = "", action: str = "", q: str = "", limit: int = 200,
    include_logins: bool = False
) -> dict[str, Any]:
    """主服务端控制台上的操作日志（账号库；只有一份，不属于哪个站点）。"""
    raw = empty_audit(bounds)
    window, window_params = window_clause("created_at", bounds, "a")
    filters, filter_params = _filters(username, action, q, "a", include_logins=include_logins)
    buckets, bucket_params = bucket_case(bounds, "a", "created_at")
    args = (*window_params, *filter_params)
    for row in identity.all(
        f"SELECT {buckets} AS bucket, a.username, a.action, a.success, COUNT(*) AS n, MAX(a.target) AS target "
        f"FROM console_audit a WHERE 1 = 1{window}{filters} GROUP BY 1, 2, 3, 4",
        (*bucket_params, *args),
    ):
        count = int(row["n"])
        failed = count if not row["success"] else 0
        _count(raw, action=str(row["action"]), username=str(row["username"] or ""), station_code=None, count=count,
               failed=failed, target=str(row["target"] or ""))
        index = int(row["bucket"])
        if 0 <= index < bounds["count"]:
            raw["trend"][index]["total"] += count
            raw["trend"][index]["failed"] += failed
    raw["events"] = [
        _event(row, source="console", site="", terminal=False)
        for row in identity.all(
            "SELECT a.id, a.created_at, a.username, a.role, a.action, a.target, a.detail_json, a.ip, a.success "
            f"FROM console_audit a WHERE 1 = 1{window}{filters} ORDER BY a.created_at DESC, a.id DESC LIMIT ?",
            (*args, max(1, min(EVENT_LIMIT, limit))),
        )
    ]
    return raw


def render_audit(raw: dict[str, Any], bounds: dict[str, Any], offset_minutes: int, *, limit: int = 200) -> dict[str, Any]:
    """操作日志原始统计 → 接口输出。"""
    summary = raw["summary"]
    total, failed = summary["total"], summary["failed"]

    def listing(group: dict[str, Any], key: str, limit: int = 200) -> list[dict[str, Any]]:
        return [
            {key: item["key"], "count": item["count"], "failed": item["failed"]}
            for item in ranked(group, by="count", limit=limit)
        ]

    events = sorted(
        (event for event in raw["events"] if isinstance(event, dict)),
        key=lambda event: (str(event["created_at"]), event["source"], str(event.get("station_code", ""))),
        reverse=True,
    )[:max(1, min(EVENT_LIMIT, limit))]
    failures = sorted(raw["failures"].values(), key=lambda item: (-item["count"], item["action"], item["username"]))
    return {
        "summary": {
            "events": total, "failed": failed, "users": len(raw["by_user"]), "actions": len(raw["by_action"]),
            "stations": len(raw["by_station"]),
        },
        "by_action": listing(raw["by_action"], "action"),
        "by_user": listing(raw["by_user"], "username"),
        "by_station": listing(raw["by_station"], "station_code"),
        "failures": failures[:50],
        "trend": {"granularity": bounds["granularity"], "labels": bucket_labels(bounds, offset_minutes), "points": raw["trend"]},
        "events": events,
        "users": sorted(raw["by_user"]),
        "actions": sorted(raw["by_action"]),
    }
