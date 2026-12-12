"""工站效率：每台终端的在线 / 有活 / 利用率（来自心跳累计）、负荷分布，以及各自的测试量与节拍。

口径：

- 活动时长来自心跳：两次心跳之间的时间算作在线，状态取后一次心跳报的（见 ``live.accumulate_activity``）。
  只在厂内 Hub 上有（云端不转发心跳）；终端还没升级到会发心跳时各项为空——“没有数据”，不是“没开机”。
- 利用率 = 有活时长 / 在线时长；节拍 = 有活时长 / 产出台数（首次测试的「SN + 流程」数）。
  在测、调试、老化、烧录可以同时进行，所以这四项的时长可能加起来超过“有活时长”。
- 测试量与良率只算正式报告，与看板同一口径（良率 = 通过 / 总次数，产出 = 首测台数）。

原始统计分三块：``tests``（各工站的测试计数，列表，各站点的同名工站不合并）、``activity``（账号库里的
活动时长，按工站与按小时桶，只有厂内 Hub 有）、``devices``（终端注册表里的名称与在线信息）。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from .devices import SITE_WIDE
from .stats_common import (
    COUNT_KEYS,
    count_item,
    filter_clause,
    first_attempt,
    parse_moment,
    ratio,
    window_clause,
    zero,
)

#: 活动时长的计数键（与 device_activity 的列一一对应）
ACTIVITY_KEYS = ("online_s", "busy_s", "testing_s", "debug_s", "aging_s", "flash_s", "heartbeats")
_TIME_FIELDS = ("online_s", "busy_s", "utilization", "testing_s", "debug_s", "aging_s", "flash_s", "idle_s")


def compute_tests(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """各工站（未删除的正式报告）的测试计数与运行耗时合计。"""
    window, window_params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    groups: dict[str, dict[str, Any]] = {}
    for row in db.all(
        f"SELECT r.station_code, r.status, ({first_attempt('r')}) AS is_first, COUNT(*) AS n, "
        f"COALESCE(SUM(r.duration_ms), 0) AS run_time_sum FROM reports r "
        f"WHERE r.deleted_at IS NULL{window}{filters} GROUP BY 1, 2, 3",
        (*window_params, *filter_params),
    ):
        entry = groups.setdefault(str(row["station_code"]), {**zero(COUNT_KEYS), "run_time_sum": 0.0})
        counts = count_item(row["status"] == "PASS", bool(row["is_first"]), int(row["n"]), 0.0)
        for key in COUNT_KEYS:
            entry[key] += counts[key]
        entry["run_time_sum"] += float(row["run_time_sum"] or 0)
    return {"tests": [{**counts, "station_code": code} for code, counts in groups.items()]}


def compute_activity(identity: Any, bounds: dict[str, Any], station: str) -> dict[str, Any]:
    """账号库里的工站活动时长（按工站、按小时桶）与终端注册信息。只有厂内 Hub 上有数据。"""
    window, window_params = window_clause("bucket", bounds)
    filters, filter_params = filter_clause("", station)
    raw: dict[str, Any] = {"by_station": {}, "by_bucket": {}, "devices": []}
    for row in identity.all(
        "SELECT station_code, bucket, SUM(online_s) AS online_s, SUM(busy_s) AS busy_s, SUM(testing_s) AS testing_s, "
        "SUM(debug_s) AS debug_s, SUM(aging_s) AS aging_s, SUM(flash_s) AS flash_s, SUM(heartbeats) AS heartbeats "
        f"FROM device_activity WHERE 1 = 1{window}{filters} GROUP BY 1, 2",
        (*window_params, *filter_params),
    ):
        for group, key in ((raw["by_station"], str(row["station_code"])), (raw["by_bucket"], str(row["bucket"]))):
            entry = group.setdefault(key, zero(ACTIVITY_KEYS))
            for name in ACTIVITY_KEYS:
                entry[name] += float(row[name] or 0)
    device_filters, device_params = filter_clause("", station)
    raw["devices"] = [
        {"station_code": str(row["station_code"]), "name": str(row["name"] or ""), "enabled": bool(row["enabled"]),
         "last_seen_at": row["last_seen_at"] or ""}
        for row in identity.all(
            f"SELECT station_code, name, enabled, last_seen_at FROM devices WHERE station_code <> ?{device_filters} "
            "ORDER BY station_code",
            (SITE_WIDE, *device_params),
        )
    ]
    return raw


def _activity_row(entry: dict[str, Any] | None) -> dict[str, Any]:
    """一个工站的活动时长（秒）；没有心跳数据时各项是 None。"""
    if not entry:
        return dict.fromkeys(_TIME_FIELDS)
    return {
        "online_s": round(entry["online_s"]),
        "busy_s": round(entry["busy_s"]),
        "utilization": ratio(entry["busy_s"], entry["online_s"]),
        "testing_s": round(entry["testing_s"]),
        "debug_s": round(entry["debug_s"]),
        "aging_s": round(entry["aging_s"]),
        "flash_s": round(entry["flash_s"]),
        "idle_s": round(max(entry["online_s"] - entry["busy_s"], 0.0)),
    }


def _tests_row(counts: dict[str, Any] | None) -> dict[str, Any]:
    counts = counts or {**zero(COUNT_KEYS), "run_time_sum": 0.0}
    tests = counts["tests"]
    return {
        "tests": tests,
        "passed": counts["passed"],
        "failed": counts["failed"],
        "units": counts["first_total"],
        "yield": ratio(counts["passed"], tests),
        "fpy": ratio(counts["first_pass"], counts["first_total"]),
        "run_time_s": round(counts["run_time_sum"] / 1000),
        "avg_duration_ms": round(counts["run_time_sum"] / tests) if tests else 0,
    }


def _hours(seconds: float) -> float:
    return round(seconds / 3600, 2)


def _distribution(buckets: dict[str, dict[str, Any]], bounds: dict[str, Any], offset_minutes: int) -> list[dict[str, Any]]:
    """按本地小时（统计期内每一天的同一个小时加在一起）或按本地日期汇总的在线 / 有活时长。"""
    hourly = bounds["granularity"] == "hour"
    offset = timedelta(minutes=offset_minutes)
    slots: dict[str, dict[str, float]] = {}
    for bucket, entry in buckets.items():
        moment = parse_moment(bucket)
        if moment is None:
            continue
        key = (moment + offset).strftime("%H" if hourly else "%Y-%m-%d")
        slot = slots.setdefault(key, {"online_s": 0.0, "busy_s": 0.0, "testing_s": 0.0, "aging_s": 0.0})
        for name in slot:
            slot[name] += float(entry.get(name) or 0)
    # 没数据的桶也要列出来（显示为 0），横轴才完整；桶按“本地小时”或“本地日期”归并
    hourly = bounds["granularity"] == "hour"
    keys = [f"{hour:02d}" for hour in range(24)] if hourly else [
        (bounds["since"] + index * bounds["step"] + offset).strftime("%Y-%m-%d") for index in range(bounds["count"])
    ]
    name = "hour" if hourly else "day"
    return [
        {
            name: key,
            **{field: round(slots[key][field]) if key in slots else 0
               for field in ("online_s", "busy_s", "testing_s", "aging_s")},
            "utilization": ratio(slots[key]["busy_s"], slots[key]["online_s"]) if key in slots else None,
        }
        for key in keys
    ]


def render_stations(
    raw: dict[str, Any], bounds: dict[str, Any], offset_minutes: int, *, supported: bool
) -> dict[str, Any]:
    """工站效率原始统计 → 接口输出。``supported`` 为 False（云端）时各工站的活动时长为空。"""
    activity = raw.get("activity") or {}
    by_station = activity.get("by_station") or {}
    devices = {item["station_code"]: item for item in activity.get("devices") or []}
    tests = raw.get("tests") or []
    totals: dict[str, Any] = zero((*ACTIVITY_KEYS, *COUNT_KEYS))
    stations = []

    def station_row(site: str, code: str, counts: dict[str, Any] | None) -> dict[str, Any]:
        entry = by_station.get(code) if supported else None
        device = devices.get(code) or {}
        row = {
            "station_code": code, "site": site,
            "name": device.get("name") or code, "enabled": device.get("enabled", True),
            "last_seen_at": device.get("last_seen_at") or "",
            **_activity_row(entry), **_tests_row(counts),
        }
        # 节拍：有活时长 / 产出台数（有多少时间花在每台产品上，含调试、返工）
        row["cycle_s"] = round(row["busy_s"] / row["units"]) if row["busy_s"] and row["units"] else None
        for keys, source in ((ACTIVITY_KEYS, entry), (COUNT_KEYS, counts)):
            if source:
                for key in keys:
                    totals[key] += source[key]
        return row

    for entry in tests:
        stations.append(station_row(str(entry.get("site", "")), str(entry["station_code"]), entry))
    measured = {(row["site"], row["station_code"]) for row in stations}
    stations += [
        station_row("", code, None) for code in by_station if ("", code) not in measured
    ]
    stations.sort(key=lambda row: (-(row["busy_s"] or 0), -row["units"], row["station_code"]))
    measured_time = totals["online_s"] > 0
    units = totals["first_total"]
    return {
        "activity_supported": supported,
        "summary": {
            "stations": len(stations),
            # 区间内有没有收到过心跳（终端还没升级到会发心跳时为 False，页面显示“暂无活动数据”）
            "with_activity": measured_time,
            "online_hours": _hours(totals["online_s"]) if measured_time else None,
            "busy_hours": _hours(totals["busy_s"]) if measured_time else None,
            "utilization": ratio(totals["busy_s"], totals["online_s"]) if measured_time else None,
            "testing_hours": _hours(totals["testing_s"]) if measured_time else None,
            "debug_hours": _hours(totals["debug_s"]) if measured_time else None,
            "aging_hours": _hours(totals["aging_s"]) if measured_time else None,
            "flash_hours": _hours(totals["flash_s"]) if measured_time else None,
            "idle_hours": _hours(max(totals["online_s"] - totals["busy_s"], 0.0)) if measured_time else None,
            "tests": totals["tests"],
            "units": units,
            "yield": ratio(totals["passed"], totals["tests"]),
            "fpy": ratio(totals["first_pass"], units),
            "avg_cycle_s": round(totals["busy_s"] / units) if units and totals["busy_s"] else None,
        },
        "stations": stations,
        "distribution": {
            "granularity": "hour" if bounds["granularity"] == "hour" else "day",
            "points": _distribution(activity.get("by_bucket") or {}, bounds, offset_minutes) if supported else [],
        },
    }
