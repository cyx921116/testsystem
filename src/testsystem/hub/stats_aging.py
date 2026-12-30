"""老化统计：任务 / 通道 / 台 / 轮次的数量与结果、首个失败轮次的分布、失败原因、监控变量趋势。

口径：

- 台：一个通道上的一台产品（两次清空 / 换绑之间）算一台，取最终状态——通过 / 失败 / 停止或中断。
  区间内的台数按**结束时间**落在区间内算；老化良率 = 通过台数 /（通过 + 失败）。
- 轮次：按开始时间落在区间内算；轮次通过率只看有明确结果的轮次（通过 + 失败）。
- 还在跑的任务 / 通道是当前状态，不受统计区间影响。

逐轮明细体积很大（多通道、秒级间隔时一天几十万行）。``aging_pass_keep_days`` 大于 0 时定期清掉
过了保留期的“通过”轮次；台的最终结果在 aging_segments 里，清理明细不影响良率统计。
"""
from __future__ import annotations

import json
import math
import time
from typing import Any

from fastapi import HTTPException

from ..utils import utc_time_before_days
from .dashboard_parts import UNITS_SQL
from .stats_common import (
    bucket_case,
    bucket_labels,
    count_reasons,
    filter_clause,
    master_names,
    ranked,
    ratio,
    tag_site,
    to_number,
    window_clause,
    zero,
)

#: 首个失败轮次的分档：(名称, 最小轮次, 最大轮次或 None)
FIRST_FAIL_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("1~10 轮", 1, 10), ("11~50 轮", 11, 50), ("51~100 轮", 51, 100), ("100 轮以上", 101, None),
)
#: “台”相关的计数键：台数 / 通过 / 失败 / 停止 / 轮次 / 通过轮次 / 失败轮次 / 老化时长合计
UNIT_KEYS = ("units", "pass", "fail", "stopped", "cycles", "cycles_pass", "cycles_fail", "elapsed_sum")
#: 台的结局归类：状态 → 计数键；不在这张表里的状态（运行中、未开始）没有结果，不计
OUTCOMES = {"PASS": "pass", "FAIL": "fail", "ERROR": "fail", "STOPPED": "stopped", "INTERRUPTED": "stopped"}
_PRUNE_INTERVAL_S = 24 * 3600
_last_prune: dict[str, float] = {}


def _aging_filters(product: str, station: str, alias: str = "c") -> tuple[str, list[Any]]:
    """轮次表的筛选：工站在自己表上，产品型号要经由任务表（任务表别名固定为 j）。"""
    _clause, station_params = filter_clause("", station, alias)
    product_clause = " AND j.product_model = ?" if product else ""
    return f"{product_clause}{_clause}", ([product] if product else []) + station_params


def empty_aging(bounds: dict[str, Any]) -> dict[str, Any]:
    """空的老化原始统计（一个站点都没有时用它输出全 0 的结果）。"""
    return {
        "units": zero(UNIT_KEYS), "cycles": zero(("total", "pass", "fail")),
        "jobs": 0, "running_jobs": 0, "channels": 0, "running_channels": 0,
        "by_job": {}, "by_product": {}, "by_station": {}, "fail_reasons": {}, "first_fail": {},
        "first_fail_sum": 0, "first_fail_n": 0,
        "trend": [zero(("cycles", "pass", "fail")) for _ in range(bounds["count"])],
    }


def compute_aging(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """一个站点库的老化原始统计。"""
    raw = empty_aging(bounds)
    # 任务与通道的当前状态（不受区间影响）
    station_names = master_names(db, "stations", "name")
    job_filter, job_params = filter_clause(product, station)
    jobs = {
        (row["station_code"], row["job_id"]): dict(row)
        for row in db.all(
            "SELECT station_code, job_id, name, product_model, script_name, created_at, ended_at FROM aging_jobs "
            f"WHERE deleted_at IS NULL{job_filter}",
            tuple(job_params),
        )
    }
    raw["jobs"] = len(jobs)
    job_join_filter, job_join_params = filter_clause(product, station, "j")
    for row in db.all(
        "SELECT j.station_code, j.job_id, COUNT(c.channel_no) AS channels, "
        "COALESCE(SUM(c.status = 'RUNNING'), 0) AS running, COALESCE(SUM(c.sn IS NOT NULL AND c.sn <> ''), 0) AS bound "
        "FROM aging_jobs j LEFT JOIN aging_channels c ON c.station_code = j.station_code AND c.job_id = j.job_id "
        f"WHERE j.deleted_at IS NULL{job_join_filter} GROUP BY 1, 2",
        tuple(job_join_params),
    ):
        info = jobs.get((row["station_code"], row["job_id"]), {})
        entry = raw["by_job"].setdefault(str(row["job_id"]), {
            **zero(UNIT_KEYS), "channels": 0, "running": 0, "bound": 0,
            "station_code": row["station_code"], "job_id": row["job_id"], "name": info.get("name", ""),
            "station_name": station_names.get(str(row["station_code"]), {}).get("name", ""),
            "product_model": info.get("product_model", ""), "script_name": info.get("script_name", ""),
            "created_at": info.get("created_at", ""), "ended_at": info.get("ended_at"),
        })
        entry["channels"] = int(row["channels"] or 0)
        entry["running"] = int(row["running"] or 0)
        entry["bound"] = int(row["bound"] or 0)
        raw["channels"] += entry["channels"]
        raw["running_channels"] += entry["running"]
        raw["running_jobs"] += 1 if entry["running"] else 0

    # 区间内结束的台：结果、循环数、耗时
    window, window_params = window_clause("finished_at", bounds, "u")
    filters, filter_params = filter_clause(product, station, "u")
    for row in db.all(
        "SELECT u.station_code, u.job_id, u.product_model, u.status, COUNT(*) AS n, "
        "COALESCE(SUM(u.cycle_count), 0) AS cycles, COALESCE(SUM(u.pass_count), 0) AS cycles_pass, "
        "COALESCE(SUM(u.fail_count), 0) AS cycles_fail, COALESCE(SUM(u.elapsed_s), 0) AS elapsed, u.last_message "
        f"FROM ({UNITS_SQL}) u WHERE 1 = 1{window}{filters} GROUP BY 1, 2, 3, 4, 10",
        (*window_params, *filter_params),
    ):
        outcome = OUTCOMES.get(str(row["status"]))
        if outcome is None:
            # 还在运行、未开始或状态不明的台没有结果，不计入台数（比如换绑太快、上一台还没跑完）
            continue
        count = int(row["n"])
        counts = {
            "units": count, outcome: count, "cycles": int(row["cycles"] or 0),
            "cycles_pass": int(row["cycles_pass"] or 0), "cycles_fail": int(row["cycles_fail"] or 0),
            "elapsed_sum": float(row["elapsed"] or 0),
        }
        targets = [
            raw["units"], raw["by_job"][str(row["job_id"])],
            _entry(raw["by_product"], str(row["product_model"] or ""), product_model=str(row["product_model"] or "")),
            _entry(raw["by_station"], str(row["station_code"]), station_code=str(row["station_code"]),
                   station_name=station_names.get(str(row["station_code"]), {}).get("name", "")),
        ]
        for target in targets:
            for key, value in counts.items():
                target[key] = target.get(key, 0) + value
        if str(row["status"]) in ("FAIL", "ERROR"):
            count_reasons(raw["fail_reasons"], row["last_message"], count)
    # 失败的台最早在第几轮出问题
    for row in db.all(
        "SELECT u.first_fail_cycle, COUNT(*) AS n "
        f"FROM ({UNITS_SQL}) u WHERE u.status IN ('FAIL', 'ERROR') AND u.first_fail_cycle IS NOT NULL{window}{filters} "
        "GROUP BY 1",
        (*window_params, *filter_params),
    ):
        _count_first_fail(raw, row["first_fail_cycle"], int(row["n"]))

    # 区间内的轮次：结果与趋势
    buckets, bucket_params = bucket_case(bounds, "c", "started_at")
    cycle_filter, cycle_params = _aging_filters(product, station, "c")
    cycle_window, cycle_window_params = window_clause("started_at", bounds, "c")
    cycle_source = (
        "FROM aging_cycles c JOIN aging_jobs j ON j.station_code = c.station_code AND j.job_id = c.job_id "
        f"WHERE j.deleted_at IS NULL{cycle_window}{cycle_filter}"
    )
    cycle_args = (*cycle_window_params, *cycle_params)
    for row in db.all(f"SELECT c.status, COUNT(*) AS n {cycle_source} GROUP BY 1", cycle_args):
        count = int(row["n"])
        raw["cycles"]["total"] += count
        if row["status"] == "PASS":
            raw["cycles"]["pass"] += count
        elif row["status"] == "FAIL":
            raw["cycles"]["fail"] += count
    for row in db.all(f"SELECT {buckets} AS bucket, c.status, COUNT(*) AS n {cycle_source} GROUP BY 1, 2",
                      (*bucket_params, *cycle_args)):
        index = int(row["bucket"])
        if 0 <= index < bounds["count"]:
            point = raw["trend"][index]
            point["cycles"] += int(row["n"])
            if row["status"] == "PASS":
                point["pass"] += int(row["n"])
            elif row["status"] == "FAIL":
                point["fail"] += int(row["n"])
    # 失败轮次的原因：轮次上记着具体是哪个测试项、什么数值不合格，比通道上的“失败即停”有信息量
    for row in db.all(
        f"SELECT c.message, COUNT(*) AS n {cycle_source} AND c.status = 'FAIL' GROUP BY 1 ORDER BY n DESC LIMIT 100",
        cycle_args,
    ):
        count_reasons(raw["fail_reasons"], row["message"], int(row["n"]))
    return raw


def _entry(group: dict[str, Any], key: str, **fields: Any) -> dict[str, Any]:
    if key not in group:
        group[key] = {**zero(UNIT_KEYS), **fields}
    return group[key]


def _count_first_fail(raw: dict[str, Any], cycle: Any, count: int) -> None:
    try:
        value = int(cycle)
    except (TypeError, ValueError):
        return
    raw["first_fail_sum"] += value * count
    raw["first_fail_n"] += count
    for label, low, high in FIRST_FAIL_BUCKETS:
        if value >= low and (high is None or value <= high):
            raw["first_fail"][label] = raw["first_fail"].get(label, 0) + count
            return


#: 任务明细里原样带出的字段
_JOB_FIELDS = (
    "station_code", "station_name", "job_id", "name", "product_model", "script_name", "created_at",
    "ended_at", "channels", "running", "bound",
)
#: 任务明细最多列几条
JOB_LIMIT = 200


def _unit_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: item.get(key, 0) for key in ("units", "pass", "fail", "stopped", "cycles", "cycles_pass", "cycles_fail")},
        "pass_rate": ratio(item.get("pass", 0), item.get("pass", 0) + item.get("fail", 0)),
        "cycle_fail_rate": ratio(item.get("cycles_fail", 0), item.get("cycles", 0)),
        "hours": round((item.get("elapsed_sum") or 0) / 3600, 2),
    }


def render_aging(raw: dict[str, Any], bounds: dict[str, Any], offset_minutes: int) -> dict[str, Any]:
    """老化原始统计 → 接口输出。"""
    units, cycles = raw["units"], raw["cycles"]
    jobs = sorted(raw["by_job"].values(), key=lambda item: (str(item["created_at"]), str(item["job_id"])), reverse=True)
    reasons = sorted(raw["fail_reasons"].items(), key=lambda pair: (-pair[1]["count"], pair[0]))
    finished = units["pass"] + units["fail"] + units["stopped"]
    return {
        "summary": {
            "jobs": raw["jobs"],
            "running_jobs": raw["running_jobs"],
            "channels": raw["channels"],
            "running_channels": raw["running_channels"],
            "units": finished,
            "units_pass": units["pass"],
            "units_fail": units["fail"],
            "units_stopped": units["stopped"],
            "pass_rate": ratio(units["pass"], units["pass"] + units["fail"]),
            "cycles": cycles["total"],
            "cycles_pass": cycles["pass"],
            "cycles_fail": cycles["fail"],
            "cycle_pass_rate": ratio(cycles["pass"], cycles["pass"] + cycles["fail"]),
            "elapsed_hours": round(units["elapsed_sum"] / 3600, 2),
            "avg_cycles": round(units["cycles"] / finished, 1) if finished else None,
            "avg_first_fail_cycle": round(raw["first_fail_sum"] / raw["first_fail_n"], 1) if raw["first_fail_n"] else None,
        },
        "trend": {
            "granularity": bounds["granularity"],
            "labels": bucket_labels(bounds, offset_minutes),
            "points": raw["trend"],
        },
        "by_job": [
            {**_unit_row(item), "site": item.get("site", ""), **{key: item.get(key) for key in _JOB_FIELDS}}
            for item in jobs[:JOB_LIMIT]
        ],
        "by_product": [
            {**_unit_row(item), "product_model": item["product_model"], "site": item.get("site", "")}
            for item in ranked(raw["by_product"], by="units", limit=100)
        ],
        "by_station": [
            {**_unit_row(item), "station_code": item["station_code"], "station_name": item.get("station_name", ""),
             "site": item.get("site", "")}
            for item in ranked(raw["by_station"], by="units", limit=200)
        ],
        "fail_reasons": [
            {"message": key, "count": value["count"], "example": value["example"]} for key, value in reasons[:20]
        ],
        "first_fail": [{"bucket": label, "count": raw["first_fail"].get(label, 0)} for label, _low, _high in FIRST_FAIL_BUCKETS],
    }


#: 跨站点合并时各站点的同名条目不并成一条的分组（键要带上站点编号）
SITE_GROUPS = {"by_product": "product_model", "by_station": "station_code", "by_job": "job_id"}


def prepare_for_merge(raw: dict[str, Any], site: str) -> None:
    """云端合并多个站点之前调用：分组键带上站点编号、每条明细记下 site。"""
    tag_site(raw, site, SITE_GROUPS)


def prune_pass_cycles(db: Any, keep_days: int) -> int:
    """清掉过了保留期的“通过”轮次明细（台档案不受影响），返回删除条数；每个库每天最多跑一次。"""
    if keep_days <= 0:
        return 0
    now = time.monotonic()
    last = _last_prune.get(str(db.path))
    if last is not None and now - last < _PRUNE_INTERVAL_S:
        return 0
    _last_prune[str(db.path)] = now
    return int(db.execute(
        "DELETE FROM aging_cycles WHERE status = 'PASS' AND started_at < ?", (utc_time_before_days(keep_days),)
    ))


# ---------- 监控变量趋势 ----------


def _limits(config: dict[str, Any], metric: str) -> list[dict[str, Any]]:
    """停机条件里针对这个变量的规则（画限值线用）。"""
    rules = (config.get("stop_conditions") or {}).get("rules") or []
    return [
        {"operator": str(rule.get("operator") or ""), "value": rule.get("value")}
        for rule in rules if isinstance(rule, dict) and rule.get("variable") == metric
    ]


def metric_series(
    db: Any, station_code: str, job_id: str, channel_no: int | None = None, *, points: int = 200, rows: int = 5000
) -> dict[str, Any]:
    """一个任务（或其中一个通道）最近若干轮的监控变量：每个变量的统计值与一条趋势序列。

    序列抽稀时失败的轮次一定保留；停机条件的阈值一并带出来画限值线。
    """
    job = db.one(
        "SELECT name, product_model, script_name, config_json FROM aging_jobs "
        "WHERE station_code = ? AND job_id = ? AND deleted_at IS NULL",
        (station_code, job_id),
    )
    if job is None:
        raise HTTPException(404, "老化任务不存在（或已删除）")
    config = _loads(job["config_json"])
    sql = (
        "SELECT cycle_no, channel_no, sn, status, started_at, values_json FROM aging_cycles "
        "WHERE station_code = ? AND job_id = ?"
    )
    params: list[Any] = [station_code, job_id]
    if channel_no is not None:
        sql += " AND channel_no = ?"
        params.append(int(channel_no))
    sql += " ORDER BY started_at DESC, cycle_no DESC, local_id DESC, device_key DESC LIMIT ?"
    params.append(max(1, min(20000, int(rows))))
    cycles = [dict(row) for row in reversed(db.all(sql, tuple(params)))]

    samples: dict[str, list[tuple[dict[str, Any], float]]] = {}
    for cycle in cycles:
        for name, value in _loads(cycle["values_json"]).items():
            number = to_number(value)
            if number is not None:
                samples.setdefault(str(name), []).append((cycle, number))
    cap = max(1, min(2000, int(points)))
    step = max(1, math.ceil(len(cycles) / cap))
    metrics = []
    for name in sorted(samples):
        numbers = [number for _cycle, number in samples[name]]
        mean = sum(numbers) / len(numbers)
        sigma = math.sqrt(sum((number - mean) ** 2 for number in numbers) / (len(numbers) - 1)) if len(numbers) > 1 else 0.0
        series = [
            {"cycle": int(cycle["cycle_no"] or 0), "channel_no": cycle["channel_no"], "sn": cycle["sn"] or "",
             "at": cycle["started_at"], "value": number, "status": cycle["status"]}
            for index, (cycle, number) in enumerate(samples[name])
            if index % step == 0 or index == len(numbers) - 1 or cycle["status"] != "PASS"
        ]
        metrics.append({
            "name": name, "n": len(numbers), "min": min(numbers), "max": max(numbers), "mean": mean,
            "sigma": sigma, "last": numbers[-1], "points": series[: cap * 4], "limits": _limits(config, name),
        })
    channel = None
    if channel_no is not None:
        row = db.one(
            "SELECT sn, status, cycle_count, pass_count, fail_count, started_at, finished_at, stats_json FROM aging_channels "
            "WHERE station_code = ? AND job_id = ? AND channel_no = ?",
            (station_code, job_id, channel_no),
        )
        if row is not None:
            channel = dict(row)
            channel["stats"] = _loads(channel.pop("stats_json"))
    return {
        "station_code": station_code,
        "job": {"id": job_id, "name": job["name"], "product_model": job["product_model"],
                "script_name": job["script_name"], "config": config},
        "channel_no": channel_no,
        "channel": channel,
        "cycles": len(cycles),
        "metrics": metrics,
    }


def _loads(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
