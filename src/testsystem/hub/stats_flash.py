"""烧录统计：烧录记录（真正烧过的每一次）与烧录台任务（提交 / 成功 / 失败 / 取消、排队与执行耗时）。

口径：

- 烧录记录：流程里的烧录步骤和烧录台每次烧录各留一条，按**结束时间**落在区间内算；
  成功率 = 成功次数 / 总次数，平均耗时 = 耗时合计 / 次数。
- 烧录台任务：按**结束时间**落在区间内算（排队 / 执行中的算“进行中”，不受区间影响）。
  排队时长 = 开始 − 提交；执行时长 = 结束 − 开始。没开始就结束的（操作员取消、资源被占用）只有排队时长，
  不计入平均执行时长。
- 失败原因：烧录记录与烧录台任务各自的消息，数字归一化后计数（“校验失败，读到 0x1F”算一类）；
  烧录台任务的取消原因（操作员主动、资源被占用）单独按结局列出。

按固件 / 后端 / 目标芯片分组时各站点合并（同一份固件在哪个站点烧都算一条）；按产品 / 工站 / 操作员
分组时带站点编号，同名的各站点不并成一条（合并前调用 ``prepare_for_merge``）。
"""
from __future__ import annotations

from typing import Any

from .stats_common import (
    average,
    bucket_case,
    bucket_labels,
    count_reasons,
    filter_clause,
    gap_ms,
    master_names,
    normalize_message,
    ranked,
    ratio,
    tag_site,
    window_clause,
    zero,
)

#: 烧录记录的计数键：次数 / 成功 / 耗时合计
RECORD_KEYS = ("records", "records_ok", "records_duration_sum")
#: 烧录台任务的计数键：任务数 / 成功 / 失败 / 取消 / 开始执行过的 / 排队与执行耗时合计 / 手动任务数
JOB_KEYS = ("jobs", "jobs_ok", "jobs_fail", "jobs_cancelled", "jobs_started", "queue_sum", "run_sum", "manual")
#: 每个分组条目都带这两组计数（同一张排行表里既看记录又看任务）
FLASH_KEYS = RECORD_KEYS + JOB_KEYS
#: 任务结局 → 计数键（QUEUED / RUNNING 不进任何键）
JOB_OUTCOMES = {"OK": "jobs_ok", "FAIL": "jobs_fail", "CANCELLED": "jobs_cancelled"}
#: 跨站点合并时各站点的同名条目不并成一条的分组
SITE_GROUPS = {"by_product": "product_model", "by_station": "station_code", "by_operator": "operator"}
#: 统计时最多逐条看多少个烧录台任务（算排队 / 执行耗时要在 Python 里算时间差）
JOB_ROWS = 50000
#: 进行中的任务最多列几条
ACTIVE_LIMIT = 50
#: 固件排行里原样带出的字段
_FIRMWARE_FIELDS = ("firmware_name", "firmware_version", "firmware_sha256")
_TREND_KEYS = ("records", "records_ok", "jobs_ok", "jobs_fail")


def _firmware_key(name: Any, version: Any, sha256: Any) -> str:
    """固件分组的键：名称 + 版本 + 校验值前 16 位（不同站点同名同版本但内容不同的固件不混在一起）。"""
    return f"{name or ''}|{version or ''}|{str(sha256 or '')[:16]}"


def _entry(group: dict[str, Any], key: str, **fields: Any) -> dict[str, Any]:
    if key not in group:
        group[key] = {**zero(FLASH_KEYS), **fields}
    return group[key]


def empty_flash(bounds: dict[str, Any]) -> dict[str, Any]:
    """空的烧录原始统计（一个站点都没有时用它输出全 0 的结果）。"""
    return {
        "summary": zero(FLASH_KEYS), "active": 0, "active_jobs": [],
        "by_firmware": {}, "by_backend": {}, "by_product": {}, "by_station": {}, "by_operator": {}, "by_target": {},
        "by_status": {}, "reasons": {}, "job_reasons": {},
        "trend": [zero(_TREND_KEYS) for _ in range(bounds["count"])],
    }


def _dimension_entries(
    raw: dict[str, Any], row: Any, station_names: dict[str, Any], *, with_target: bool
) -> list[dict[str, Any]]:
    """一条记录 / 任务在各分组里对应的条目：固件、后端、产品、工站、操作员（烧录台任务另有目标芯片）。"""
    code = str(row["station_code"])
    entries = [
        _entry(raw["by_firmware"], _firmware_key(row["firmware_name"], row["firmware_version"], row["firmware_sha256"]),
               **{name: str(row[name] or "") for name in _FIRMWARE_FIELDS}),
        _entry(raw["by_backend"], str(row["backend"] or ""), backend=str(row["backend"] or "")),
        _entry(raw["by_product"], str(row["product_model"] or ""), product_model=str(row["product_model"] or "")),
        _entry(raw["by_station"], code, station_code=code,
               station_name=station_names.get(code, {}).get("name", "")),
        _entry(raw["by_operator"], str(row["operator"] or ""), operator=str(row["operator"] or "")),
    ]
    if with_target:
        entries.append(_entry(raw["by_target"], str(row["target"] or ""), target=str(row["target"] or "")))
    return entries


def _bump(targets: list[dict[str, Any]], counts: dict[str, Any]) -> None:
    for target in targets:
        for key, value in counts.items():
            target[key] += value


def compute_flash(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """一个站点库的烧录原始统计。"""
    raw = empty_flash(bounds)
    station_names = master_names(db, "stations", "name")

    # 烧录记录：按结束时间落在区间内
    buckets, bucket_params = bucket_case(bounds, "f", "finished_at")
    window, window_params = window_clause("finished_at", bounds, "f")
    filters, filter_params = filter_clause(product, station, "f")
    record_args = (*window_params, *filter_params)
    for row in db.all(
        f"SELECT {buckets} AS bucket, f.station_code, f.product_model, f.firmware_name, f.firmware_version, "
        "f.firmware_sha256, f.backend, f.operator, f.ok, COUNT(*) AS n, "
        "COALESCE(SUM(f.duration_ms), 0) AS duration_sum "
        f"FROM flash_records f WHERE 1 = 1{window}{filters} GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9",
        (*bucket_params, *record_args),
    ):
        total = int(row["n"])
        counts = {
            "records": total, "records_ok": total if row["ok"] else 0,
            "records_duration_sum": float(row["duration_sum"] or 0),
        }
        index = int(row["bucket"])
        if 0 <= index < bounds["count"]:
            for key in ("records", "records_ok"):
                raw["trend"][index][key] += counts[key]
        _bump([raw["summary"], *_dimension_entries(raw, row, station_names, with_target=False)], counts)
    for row in db.all(
        f"SELECT f.message, COUNT(*) AS n FROM flash_records f WHERE f.ok = 0{window}{filters} "
        "GROUP BY 1 ORDER BY n DESC LIMIT 300",
        record_args,
    ):
        count_reasons(raw["reasons"], row["message"], int(row["n"]))

    # 烧录台任务：按结束时间落在区间内（最新的若干条，逐条算排队 / 执行耗时）
    job_window, job_window_params = window_clause("finished_at", bounds, "j")
    job_filters, job_filter_params = filter_clause(product, station, "j")
    for row in db.all(
        "SELECT j.station_code, j.device_key, j.product_model, j.firmware_name, j.firmware_version, j.firmware_sha256, j.backend, "
        "j.operator, j.target, j.status, j.manual, j.message, j.duration_ms, j.created_at, j.started_at, j.finished_at "
        f"FROM flash_jobs j WHERE 1 = 1{job_window}{job_filters} "
        "ORDER BY j.finished_at DESC, j.station_code, j.device_key, j.local_id LIMIT ?",
        (*job_window_params, *job_filter_params, JOB_ROWS),
    ):
        status = str(row["status"] or "")
        started = row["started_at"] is not None
        counts = {
            "jobs": 1, "jobs_started": 1 if started else 0,
            "queue_sum": float(gap_ms(row["created_at"], row["started_at"] or row["finished_at"]) or 0),
            "run_sum": float(int(row["duration_ms"] or 0) or gap_ms(row["started_at"], row["finished_at"]) or 0)
            if started else 0.0,
            "manual": 1 if row["manual"] else 0,
        }
        outcome = JOB_OUTCOMES.get(status)
        if outcome:
            counts[outcome] = 1
        _bump([raw["summary"], _entry(raw["by_status"], status, status=status),
               *_dimension_entries(raw, row, station_names, with_target=True)], counts)
        if outcome in ("jobs_fail", "jobs_cancelled"):
            reason = raw["job_reasons"].setdefault(
                f"{status}|{normalize_message(row['message'])}",
                {"count": 0, "example": str(row["message"] or "")[:200], "status": status},
            )
            reason["count"] += 1
    # 任务结局的趋势：按桶一条 GROUP BY 就够
    job_buckets, job_bucket_params = bucket_case(bounds, "j", "finished_at")
    for row in db.all(
        f"SELECT {job_buckets} AS bucket, j.status, COUNT(*) AS n FROM flash_jobs j "
        f"WHERE j.status NOT IN ('QUEUED', 'RUNNING'){job_window}{job_filters} GROUP BY 1, 2",
        (*job_bucket_params, *job_window_params, *job_filter_params),
    ):
        index = int(row["bucket"])
        if 0 <= index < bounds["count"]:
            if row["status"] == "OK":
                raw["trend"][index]["jobs_ok"] += int(row["n"])
            elif row["status"] == "FAIL":
                raw["trend"][index]["jobs_fail"] += int(row["n"])

    # 进行中的任务（当前状态，不受区间影响）
    active_filters, active_params = filter_clause(product, station, "j")
    raw["active"] = int(db.one(
        f"SELECT COUNT(*) AS n FROM flash_jobs j WHERE j.status IN ('QUEUED', 'RUNNING'){active_filters}",
        tuple(active_params),
    )["n"])
    raw["active_jobs"] = [
        {
            "site": "", "station_code": row["station_code"], "device_key": row["device_key"], "sn": row["sn"] or "",
            "firmware_name": row["firmware_name"] or "", "firmware_version": row["firmware_version"] or "",
            "backend": row["backend"] or "", "product_model": row["product_model"] or "",
            "status": row["status"], "progress": int(row["progress"] or 0), "message": row["message"] or "",
            "operator": row["operator"] or "", "created_at": row["created_at"], "started_at": row["started_at"],
        }
        for row in db.all(
            "SELECT j.station_code, j.device_key, j.sn, j.firmware_name, j.firmware_version, j.backend, j.product_model, j.status, "
            "j.progress, j.message, j.operator, j.created_at, j.started_at "
            f"FROM flash_jobs j WHERE j.status IN ('QUEUED', 'RUNNING'){active_filters} "
            "ORDER BY j.created_at DESC LIMIT ?",
            (*active_params, ACTIVE_LIMIT),
        )
    ]
    return raw


def prepare_for_merge(raw: dict[str, Any], site: str) -> None:
    """云端合并多个站点之前调用：分组键带上站点编号、每条明细记下 site。"""
    tag_site(raw, site, SITE_GROUPS)
    for item in raw["active_jobs"]:
        item["site"] = site


def _row(item: dict[str, Any]) -> dict[str, Any]:
    """一个分组的计数 → 带“成功率 / 平均耗时”的一行。"""
    records, jobs = item["records"], item["jobs"]
    return {
        "records": records,
        "ok": item["records_ok"],
        "fail": records - item["records_ok"],
        "rate": ratio(item["records_ok"], records),
        "avg_duration_ms": round(average(item["records_duration_sum"], records)),
        "jobs": jobs,
        "jobs_ok": item["jobs_ok"],
        "jobs_fail": item["jobs_fail"],
        "jobs_cancelled": item["jobs_cancelled"],
        "job_rate": ratio(item["jobs_ok"], item["jobs_ok"] + item["jobs_fail"]),
        "avg_queue_ms": round(average(item["queue_sum"], jobs)),
        "avg_run_ms": round(average(item["run_sum"], item["jobs_started"])),
    }


def _listing(groups: dict[str, Any], *, by: str, limit: int, fields: tuple[str, ...]) -> list[dict[str, Any]]:
    """分组 → 排行列表；``fields`` 是每个条目里原样带出的字段（维度值等）。"""
    return [
        {**_row(item), "site": item.get("site", ""), **{name: item.get(name, "") for name in fields}}
        for item in ranked(groups, by=by, limit=limit)
    ]


def render_flash(raw: dict[str, Any], bounds: dict[str, Any], offset_minutes: int) -> dict[str, Any]:
    """烧录原始统计 → 接口输出。"""
    summary = raw["summary"]
    reasons = sorted(raw["reasons"].items(), key=lambda pair: (-pair[1]["count"], pair[0]))
    job_reasons = sorted(raw["job_reasons"].items(), key=lambda pair: (-pair[1]["count"], pair[0]))
    return {
        "summary": {
            **_row(summary),
            "active": raw["active"],
            "manual_jobs": summary["manual"],
            "auto_jobs": summary["jobs"] - summary["manual"],
        },
        "active_jobs": sorted(
            raw["active_jobs"], key=lambda item: (str(item["created_at"]), str(item["station_code"])), reverse=True
        )[:ACTIVE_LIMIT],
        "trend": {
            "granularity": bounds["granularity"],
            "labels": bucket_labels(bounds, offset_minutes),
            "points": [
                {**point, "fail": point["records"] - point["records_ok"],
                 "rate": ratio(point["records_ok"], point["records"])}
                for point in raw["trend"]
            ],
        },
        "by_firmware": _listing(raw["by_firmware"], by="records", limit=200, fields=_FIRMWARE_FIELDS),
        "by_backend": _listing(raw["by_backend"], by="records", limit=100, fields=("backend",)),
        "by_target": _listing(raw["by_target"], by="jobs", limit=100, fields=("target",)),
        "by_product": _listing(raw["by_product"], by="records", limit=200, fields=("product_model",)),
        "by_station": _listing(raw["by_station"], by="records", limit=500, fields=("station_code", "station_name")),
        "by_operator": _listing(raw["by_operator"], by="records", limit=200, fields=("operator",)),
        "by_status": [
            {"status": item["status"], "count": item["jobs"]} for item in ranked(raw["by_status"], by="jobs", limit=50)
        ],
        "reasons": [{"message": key, "count": value["count"], "example": value["example"]} for key, value in reasons[:20]],
        "job_reasons": [
            {"status": value["status"], "message": key.split("|", 1)[1], "count": value["count"],
             "example": value["example"]}
            for key, value in job_reasons[:20]
        ],
    }
