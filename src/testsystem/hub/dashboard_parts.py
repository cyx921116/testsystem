"""看板的扩展统计块：人为终止 / 异常、调试、MES、扫码、烧录、老化、按小时产出、操作员与流程。

每一块都算成“原始统计”（只有能相加的数），由 ``dashboard.compute`` 并进整体、跨站点合并之后
在 ``render_extra`` 里才出比率和排行。口径与看板主指标一致：一次测试 = 一份未删除的正式报告；
单步调试、老化、烧录各算各的，不混进良率。
"""
from __future__ import annotations

from typing import Any

from .stats_common import COUNT_KEYS, add, count_item, filter_clause, first_attempt, flow_names, ranked, ratio, window_clause

#: 终端 executor 写在运行上的错误文本：操作员在人工确认 / 输入弹窗点了“终止测试”
ABORTED_ERROR = "操作员终止了测试"

#: 扫码拦截原因（终端 scan_sn 里的判定）与页面上的说法
SCAN_REASONS: dict[str, str] = {
    "ok": "放行",
    "binding": "SN 已绑定别的产品型号",
    "passed": "本流程已测试合格",
    "max_attempts": "复测次数已用完",
    "busy": "工位正在测试",
    "debug_busy": "工位被单步调试占用",
    "sn_busy": "SN 在其他工位测试中",
    "resource": "串口 / 设备被占用",
    "parallel": "达到最大并行测试数",
}

#: 老化的“一台产品”：通道换绑前归档的台（aging_segments）加上通道行上当前这一台。
#: 通道行与归档行是同一个 SN 时只算归档行（那是这一台的最终结果）；任务已删除（墓碑）的不算。
UNITS_SQL = (
    "SELECT u.station_code, u.job_id, u.channel_no, u.sn, u.status, u.cycle_count, u.pass_count, u.fail_count, "
    "u.first_fail_at, u.first_fail_cycle, u.last_cycle_at, u.last_message, u.elapsed_s, u.started_at, u.finished_at, "
    "j.product_model, j.name AS job_name, j.script_name AS job_script, j.config_json AS job_config "
    "FROM ("
    "SELECT station_code, job_id, channel_no, sn, status, cycle_count, pass_count, fail_count, first_fail_at, "
    "first_fail_cycle, last_cycle_at, last_message, elapsed_s, started_at, finished_at FROM aging_segments "
    "UNION ALL "
    "SELECT c.station_code, c.job_id, c.channel_no, c.sn, c.status, c.cycle_count, c.pass_count, c.fail_count, "
    "c.first_fail_at, c.first_fail_cycle, c.last_cycle_at, c.last_message, c.elapsed_s, c.started_at, c.finished_at "
    "FROM aging_channels c WHERE c.sn IS NOT NULL AND c.sn <> '' AND NOT EXISTS ("
    "SELECT 1 FROM aging_segments s WHERE s.station_code = c.station_code AND s.job_id = c.job_id "
    "AND s.channel_no = c.channel_no AND s.sn = c.sn)"
    ") u JOIN aging_jobs j ON j.station_code = u.station_code AND j.job_id = u.job_id "
    "WHERE j.deleted_at IS NULL"
)

_ACT_KEYS = ("online_s", "busy_s", "testing_s", "debug_s", "aging_s", "flash_s", "heartbeats")
_MES_KEYS = ("reports", "success", "failed", "pending", "retries", "attempts", "pass_not_uploaded")


def _report_source(bounds: dict[str, Any], product: str, station: str, alias: str = "r") -> tuple[str, list[Any]]:
    """未删除的正式报告、落在统计区间内、按产品 / 工站筛选。"""
    window, params = window_clause("finished_at", bounds, alias)
    filters, filter_params = filter_clause(product, station, alias)
    return f"FROM reports {alias} WHERE {alias}.deleted_at IS NULL{window}{filters}", [*params, *filter_params]


def _product_clause(product: str, alias: str) -> tuple[str, list[Any]]:
    """产品筛选（指定表别名：轮次 / 通道表上没有产品型号，要经由任务表筛）。"""
    return (f" AND {alias}.product_model = ?", [product]) if product else ("", [])


def abnormal_runs(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, int]:
    """正式测试里被操作员人为终止的次数，以及带其它执行错误（异常 / 超时 / 没执行任何测试项）的次数。

    两者在终端上都算失败报告；这里单独数出来，看良率时知道有多少不是产品本身的问题。
    """
    source_window, params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    row = db.one(
        "SELECT COALESCE(SUM(t.error = ?), 0) AS aborted, "
        "COALESCE(SUM(COALESCE(t.error, '') <> '' AND t.error <> ?), 0) AS abnormal "
        f"FROM reports r JOIN test_runs t ON t.id = r.run_id WHERE r.deleted_at IS NULL{source_window}{filters}",
        (ABORTED_ERROR, ABORTED_ERROR, *params, *filter_params),
    )
    return {"aborted": int(row["aborted"] or 0), "abnormal": int(row["abnormal"] or 0)}


def debug_runs(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """单步调试：次数与耗时，按流程 / 操作员 / 工站分。"""
    window, params = window_clause("finished_at", bounds, "t")
    filters, filter_params = filter_clause(product, station, "t")
    raw: dict[str, Any] = {"runs": 0, "duration_sum": 0.0, "by_flow": {}, "by_operator": {}, "by_station": {}}
    for row in db.all(
        "SELECT t.flow_uid, t.operator, t.station_code, COUNT(*) AS runs, COALESCE(SUM(t.duration_ms), 0) AS duration_sum "
        f"FROM test_runs t WHERE t.debug = 1{window}{filters} GROUP BY 1, 2, 3",
        (*params, *filter_params),
    ):
        runs, duration = int(row["runs"]), float(row["duration_sum"] or 0)
        raw["runs"] += runs
        raw["duration_sum"] += duration
        groups = (("by_flow", row["flow_uid"] or ""), ("by_operator", row["operator"] or ""),
                  ("by_station", row["station_code"]))
        for group, key in groups:
            entry = raw[group].setdefault(str(key), {"runs": 0, "duration_sum": 0.0})
            entry["runs"] += runs
            entry["duration_sum"] += duration
    names = flow_names(db, [uid for uid in raw["by_flow"] if uid])
    for uid, entry in raw["by_flow"].items():
        entry["name"] = names.get(uid, "")
    return raw


def mes_status(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """MES 上传：成功 / 失败 / 还没传（含上传中）、重试过的报告数、合格了却还没传成功的报告数。"""
    source, params = _report_source(bounds, product, station)
    raw: dict[str, Any] = {**{key: 0 for key in _MES_KEYS}, "by_station": {}}
    for row in db.all(
        "SELECT r.station_code, r.mes_status, COUNT(*) AS n, COALESCE(SUM(r.mes_attempts > 1), 0) AS retries, "
        "COALESCE(SUM(r.mes_attempts), 0) AS attempts, "
        "COALESCE(SUM(r.status = 'PASS' AND r.mes_status <> 'SUCCESS'), 0) AS pass_not_uploaded "
        f"{source} GROUP BY 1, 2",
        tuple(params),
    ):
        state = str(row["mes_status"] or "").upper()
        counts = {
            "reports": int(row["n"]),
            "success": int(row["n"]) if state == "SUCCESS" else 0,
            "failed": int(row["n"]) if state == "FAILED" else 0,
            "pending": int(row["n"]) if state not in ("SUCCESS", "FAILED") else 0,
            "retries": int(row["retries"] or 0),
            "attempts": int(row["attempts"] or 0),
            "pass_not_uploaded": int(row["pass_not_uploaded"] or 0),
        }
        add(raw, counts, _MES_KEYS)
        add(raw["by_station"].setdefault(str(row["station_code"]), {key: 0 for key in _MES_KEYS}), counts, _MES_KEYS)
    return raw


def scan_events(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """扫码预检：扫了多少、放行多少、被什么规则拦下。"""
    window, params = window_clause("created_at", bounds, "s")
    filters, filter_params = filter_clause(product, station, "s")
    raw: dict[str, Any] = {"total": 0, "allowed": 0, "blocked": 0, "reasons": {}, "by_station": {}}
    for row in db.all(
        f"SELECT s.station_code, s.can_start, s.reason, COUNT(*) AS n FROM scan_events s WHERE 1 = 1{window}{filters} "
        "GROUP BY 1, 2, 3",
        (*params, *filter_params),
    ):
        count, allowed = int(row["n"]), bool(row["can_start"])
        reason = str(row["reason"] or ("ok" if allowed else "other"))
        raw["total"] += count
        raw["allowed" if allowed else "blocked"] += count
        raw["reasons"][reason] = raw["reasons"].get(reason, 0) + count
        entry = raw["by_station"].setdefault(str(row["station_code"]), {"total": 0, "blocked": 0})
        entry["total"] += count
        entry["blocked"] += 0 if allowed else count
    return raw


def flash_summary(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """烧录：真正烧过的次数（烧录记录）与烧录台任务的结局。"""
    window, params = window_clause("finished_at", bounds, "f")
    filters, filter_params = filter_clause(product, station, "f")
    record = db.one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(f.ok), 0) AS ok, COALESCE(SUM(f.duration_ms), 0) AS duration_sum "
        f"FROM flash_records f WHERE 1 = 1{window}{filters}",
        (*params, *filter_params),
    )
    raw: dict[str, Any] = {
        "total": int(record["total"] or 0), "ok": int(record["ok"] or 0),
        "duration_sum": float(record["duration_sum"] or 0),
        "jobs": 0, "jobs_ok": 0, "jobs_fail": 0, "jobs_cancelled": 0, "jobs_duration_sum": 0.0, "jobs_active": 0,
    }
    window, params = window_clause("finished_at", bounds, "j")
    filters, filter_params = filter_clause(product, station, "j")
    for row in db.all(
        "SELECT j.status, COUNT(*) AS n, COALESCE(SUM(j.duration_ms), 0) AS duration_sum FROM flash_jobs j "
        f"WHERE j.status NOT IN ('QUEUED', 'RUNNING'){window}{filters} GROUP BY 1",
        (*params, *filter_params),
    ):
        count = int(row["n"])
        raw["jobs"] += count
        raw["jobs_duration_sum"] += float(row["duration_sum"] or 0)
        key = {"OK": "jobs_ok", "FAIL": "jobs_fail", "CANCELLED": "jobs_cancelled"}.get(str(row["status"]))
        if key:
            raw[key] += count
    active_filters, active_params = filter_clause(product, station, "j")
    raw["jobs_active"] = int(db.one(
        f"SELECT COUNT(*) AS n FROM flash_jobs j WHERE j.status IN ('QUEUED', 'RUNNING'){active_filters}",
        tuple(active_params),
    )["n"])
    return raw


def aging_summary(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """老化：区间内跑了多少轮、过了多少台，以及此刻还在跑的任务 / 通道 / 台数。"""
    product_clause, product_params = _product_clause(product, "j")
    _station_clause, station_params = filter_clause("", station, "c")
    raw: dict[str, Any] = {"cycles": 0, "cycles_pass": 0, "cycles_fail": 0, "units": 0, "units_pass": 0,
                           "units_fail": 0, "units_stopped": 0, "units_elapsed_sum": 0.0,
                           "running_channels": 0, "running_units": 0, "running_jobs": 0}
    window, params = window_clause("started_at", bounds, "c")
    for row in db.all(
        "SELECT c.status, COUNT(*) AS n FROM aging_cycles c JOIN aging_jobs j "
        f"ON j.station_code = c.station_code AND j.job_id = c.job_id "
        f"WHERE j.deleted_at IS NULL{window}{product_clause}{_station_clause} GROUP BY 1",
        (*params, *product_params, *station_params),
    ):
        raw["cycles"] += int(row["n"])
        if row["status"] == "PASS":
            raw["cycles_pass"] += int(row["n"])
        elif row["status"] == "FAIL":
            raw["cycles_fail"] += int(row["n"])
    window, params = window_clause("finished_at", bounds, "u")
    filters, filter_params = filter_clause(product, station, "u")
    for row in db.all(
        f"SELECT u.status, COUNT(*) AS n, COALESCE(SUM(u.elapsed_s), 0) AS elapsed FROM ({UNITS_SQL}) u "
        f"WHERE 1 = 1{window}{filters} GROUP BY 1",
        (*params, *filter_params),
    ):
        count = int(row["n"])
        raw["units"] += count
        raw["units_elapsed_sum"] += float(row["elapsed"] or 0)
        key = {"PASS": "units_pass", "FAIL": "units_fail", "ERROR": "units_fail",
               "STOPPED": "units_stopped", "INTERRUPTED": "units_stopped"}.get(str(row["status"]))
        if key:
            raw[key] += count
    # 当前状态（不受统计区间影响）
    running = db.one(
        "SELECT COUNT(*) AS channels, COALESCE(SUM(c.sn IS NOT NULL AND c.sn <> ''), 0) AS units, "
        "COUNT(DISTINCT c.job_id) AS jobs FROM aging_channels c JOIN aging_jobs j "
        f"ON j.station_code = c.station_code AND j.job_id = c.job_id "
        f"WHERE j.deleted_at IS NULL AND c.status = 'RUNNING'{product_clause}{_station_clause}",
        (*product_params, *station_params),
    )
    raw.update(running_channels=int(running["channels"] or 0), running_units=int(running["units"] or 0),
               running_jobs=int(running["jobs"] or 0))
    return raw


def breakdown(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """按操作员、按流程的测试计数（与看板主指标同一套计数键），外加调试次数。

    操作员记在运行上（reports 表没有这一列），所以经 test_runs 关联。
    """
    raw: dict[str, Any] = {"by_operator": {}, "by_flow": {}}

    def entry(group: dict[str, Any], key: str) -> dict[str, Any]:
        return group.setdefault(key, {**{name: 0 for name in COUNT_KEYS}, "debug_runs": 0})

    window, params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    for row in db.all(
        f"SELECT t.operator, r.flow_uid, r.status, ({first_attempt('r')}) AS is_first, COUNT(*) AS n, "
        f"AVG(r.duration_ms) AS avg_ms FROM reports r JOIN test_runs t ON t.id = r.run_id "
        f"WHERE r.deleted_at IS NULL{window}{filters} GROUP BY 1, 2, 3, 4",
        (*params, *filter_params),
    ):
        item = count_item(row["status"] == "PASS", bool(row["is_first"]), int(row["n"]), float(row["avg_ms"] or 0))
        add(entry(raw["by_operator"], str(row["operator"] or "")), item, COUNT_KEYS)
        add(entry(raw["by_flow"], str(row["flow_uid"] or "")), item, COUNT_KEYS)
    debug_window, debug_params = window_clause("finished_at", bounds, "t")
    debug_filters, debug_filter_params = filter_clause(product, station, "t")
    for row in db.all(
        "SELECT t.operator, t.flow_uid, COUNT(*) AS n FROM test_runs t "
        f"WHERE t.debug = 1{debug_window}{debug_filters} GROUP BY 1, 2",
        (*debug_params, *debug_filter_params),
    ):
        entry(raw["by_operator"], str(row["operator"] or ""))["debug_runs"] += int(row["n"])
        entry(raw["by_flow"], str(row["flow_uid"] or ""))["debug_runs"] += int(row["n"])
    names = flow_names(db, [uid for uid in raw["by_flow"] if uid])
    for uid, item in raw["by_flow"].items():
        item["name"] = names.get(uid, "")
    return raw


def hourly_output(db: Any, bounds: dict[str, Any], product: str, station: str, offset_minutes: int) -> dict[str, Any]:
    """按本地小时分布的产出：统计期内每一天的同一个小时加在一起，看一天里哪几个小时产出最多。

    先按 UTC 的 15 分钟粒度分组，再整体平移到本地时区（偏移量是 15 分钟的整数倍时精确，
    否则退化为按整小时平移）。
    """
    window, params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    slots: dict[int, dict[str, int]] = {}
    for row in db.all(
        "SELECT CAST(substr(r.finished_at, 12, 2) AS INTEGER) AS h, CAST(substr(r.finished_at, 15, 2) AS INTEGER) AS m, "
        f"COUNT(*) AS n, COALESCE(SUM(r.status = 'PASS'), 0) AS passed, COALESCE(SUM({first_attempt('r')}), 0) AS units "
        f"FROM reports r WHERE r.deleted_at IS NULL{window}{filters} GROUP BY 1, 2",
        (*params, *filter_params),
    ):
        hour, minute = int(row["h"] or 0), int(row["m"] or 0)
        if offset_minutes % 15 == 0:
            local_hour = ((hour * 4 + minute // 15 + offset_minutes // 15) % 96) // 4
        else:
            local_hour = (hour + offset_minutes // 60) % 24
        item = slots.setdefault(local_hour, {"tests": 0, "passed": 0, "units": 0})
        item["tests"] += int(row["n"])
        item["passed"] += int(row["passed"] or 0)
        item["units"] += int(row["units"] or 0)
    return {"hours": {str(hour): slots.get(hour, {"tests": 0, "passed": 0, "units": 0}) for hour in range(24)}}


def station_activity(db: Any, bounds: dict[str, Any], station: str) -> dict[str, Any]:
    """按工站汇总的活动时长（来自心跳）：在线 / 有活 / 在测 / 调试 / 老化 / 烧录。

    只在厂内 Hub 上有数据（云端不转发心跳）；终端还没升级到会发心跳时表是空的，各项都是 0。
    """
    window, params = window_clause("bucket", bounds)
    filters, filter_params = filter_clause("", station)
    raw: dict[str, Any] = {}
    for row in db.all(
        "SELECT station_code, SUM(online_s) AS online_s, SUM(busy_s) AS busy_s, SUM(testing_s) AS testing_s, "
        "SUM(debug_s) AS debug_s, SUM(aging_s) AS aging_s, SUM(flash_s) AS flash_s, SUM(heartbeats) AS heartbeats "
        f"FROM device_activity WHERE 1 = 1{window}{filters} GROUP BY 1",
        (*params, *filter_params),
    ):
        raw[str(row["station_code"])] = {key: float(row[key] or 0) for key in _ACT_KEYS}
    return raw


def empty_extra() -> dict[str, Any]:
    """扩展块的全 0 版本：一个站点都没有时（云端刚部署）用它，输出层照常出全 0 的页面数据。"""
    return {
        "abnormal": {"aborted": 0, "abnormal": 0},
        "mes": {**{key: 0 for key in _MES_KEYS}, "by_station": {}},
        "scans": {"total": 0, "allowed": 0, "blocked": 0, "reasons": {}, "by_station": {}},
        "flash": {
            "total": 0, "ok": 0, "duration_sum": 0.0, "jobs": 0, "jobs_ok": 0, "jobs_fail": 0, "jobs_cancelled": 0,
            "jobs_duration_sum": 0.0, "jobs_active": 0,
        },
        "debug": {"runs": 0, "duration_sum": 0.0, "by_flow": {}, "by_operator": {}, "by_station": {}},
        "aging": {
            "cycles": 0, "cycles_pass": 0, "cycles_fail": 0, "units": 0, "units_pass": 0, "units_fail": 0,
            "units_stopped": 0, "units_elapsed_sum": 0.0, "running_channels": 0, "running_units": 0, "running_jobs": 0,
        },
        "hourly": {"hours": {str(hour): {"tests": 0, "passed": 0, "units": 0} for hour in range(24)}},
        "by_operator": {},
        "by_flow": {},
    }


def compute_extra(db: Any, bounds: dict[str, Any], product: str, station: str, offset_minutes: int) -> dict[str, Any]:
    """看板的全部扩展块（一个站点库）。工站活动时长在 Hub 的账号库里，由调用方另外并入 ``activity``。"""
    return {
        "abnormal": abnormal_runs(db, bounds, product, station),
        "mes": mes_status(db, bounds, product, station),
        "scans": scan_events(db, bounds, product, station),
        "flash": flash_summary(db, bounds, product, station),
        "debug": debug_runs(db, bounds, product, station),
        "aging": aging_summary(db, bounds, product, station),
        "hourly": hourly_output(db, bounds, product, station, offset_minutes),
        **breakdown(db, bounds, product, station),
    }


def _div(total: float, count: int) -> int:
    return round(total) // count if count else 0


def _hours(seconds: float) -> float:
    return round(seconds / 3600, 2)


def _debug_ranking(groups: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in item.items() if key != "duration_sum"}
        | {"total_ms": round(item["duration_sum"]), "avg_duration_ms": _div(item["duration_sum"], item["runs"])}
        for item in ranked(groups, by="runs")
    ]


def render_extra(raw: dict[str, Any]) -> dict[str, Any]:
    """扩展块的原始统计 → 看板输出（这一层才出现百分比与排行）。"""
    mes, scans, debug, flash, aging = raw["mes"], raw["scans"], raw["debug"], raw["flash"], raw["aging"]
    return {
        "aborted": raw["abnormal"]["aborted"],
        "abnormal": raw["abnormal"]["abnormal"],
        "mes": {
            **{key: mes[key] for key in _MES_KEYS},
            "rate": ratio(mes["success"], mes["success"] + mes["failed"]),
            # 这个区间里有没有传过：一次都没传（没启用 MES）时成功率显示为“未使用”而不是 0%
            "used": mes["attempts"] > 0,
            "by_station": [
                {**{key: item[key] for key in ("reports", "success", "failed", "retries", "pass_not_uploaded")},
                 "station_code": item["name"], "rate": ratio(item["success"], item["success"] + item["failed"])}
                for item in ranked(mes["by_station"], by="reports", limit=500)
            ],
        },
        "scans": {
            "total": scans["total"],
            "allowed": scans["allowed"],
            "blocked": scans["blocked"],
            "block_rate": ratio(scans["blocked"], scans["total"]),
            "reasons": [
                {"reason": item["name"], "label": SCAN_REASONS.get(item["name"], "其它原因"), "count": item["count"]}
                for item in ranked(scans["reasons"])
            ],
            "by_station": [
                {"station_code": item["name"], "total": item["total"], "blocked": item["blocked"],
                 "block_rate": ratio(item["blocked"], item["total"])}
                for item in ranked(scans["by_station"], by="total", limit=500)
            ],
        },
        "debug": {
            "runs": debug["runs"],
            "total_ms": round(debug["duration_sum"]),
            "avg_duration_ms": _div(debug["duration_sum"], debug["runs"]),
            "by_flow": _debug_ranking(debug["by_flow"]),
            "by_operator": _debug_ranking(debug["by_operator"]),
            "by_station": [{**item, "station_code": item["name"]} for item in ranked(debug["by_station"], by="runs", limit=500)],
        },
        "flash": {
            "total": flash["total"],
            "ok": flash["ok"],
            "fail": flash["total"] - flash["ok"],
            "rate": ratio(flash["ok"], flash["total"]),
            "avg_duration_ms": _div(flash["duration_sum"], flash["total"]),
            "jobs": flash["jobs"],
            "jobs_ok": flash["jobs_ok"],
            "jobs_fail": flash["jobs_fail"],
            "jobs_cancelled": flash["jobs_cancelled"],
            "jobs_active": flash["jobs_active"],
            "avg_job_duration_ms": _div(flash["jobs_duration_sum"], flash["jobs"]),
        },
        "aging": {
            "cycles": aging["cycles"],
            "cycles_pass": aging["cycles_pass"],
            "cycles_fail": aging["cycles_fail"],
            "cycle_rate": ratio(aging["cycles_pass"], aging["cycles_pass"] + aging["cycles_fail"]),
            "units": aging["units"],
            "units_pass": aging["units_pass"],
            "units_fail": aging["units_fail"],
            "units_stopped": aging["units_stopped"],
            "pass_rate": ratio(aging["units_pass"], aging["units_pass"] + aging["units_fail"]),
            "hours": _hours(aging["units_elapsed_sum"]),
            "running_jobs": aging["running_jobs"],
            "running_channels": aging["running_channels"],
            "running_units": aging["running_units"],
        },
        "hourly": [{"hour": hour, **raw["hourly"]["hours"][str(hour)]} for hour in range(24)],
    }


def activity_view(raw: dict[str, Any], station_code: str) -> dict[str, Any]:
    """某台终端的活动时长（页面用的形状）；没有心跳数据时各项是 None 而不是 0（“没数据”不等于“没开机”）。"""
    entry = raw.get(station_code)
    if not entry:
        return {"online_s": None, "busy_s": None, "utilization": None, "testing_s": None, "debug_s": None,
                "aging_s": None, "flash_s": None, "online_hours": None, "busy_hours": None}
    return {
        "online_s": round(entry["online_s"]),
        "busy_s": round(entry["busy_s"]),
        "utilization": ratio(entry["busy_s"], entry["online_s"]),
        "testing_s": round(entry["testing_s"]),
        "debug_s": round(entry["debug_s"]),
        "aging_s": round(entry["aging_s"]),
        "flash_s": round(entry["flash_s"]),
        "online_hours": _hours(entry["online_s"]),
        "busy_hours": _hours(entry["busy_s"]),
    }
