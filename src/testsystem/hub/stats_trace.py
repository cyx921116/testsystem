"""SN 追溯：一个 SN 从扫码、测试、烧录、老化到维修的全部记录，按时间排成一条线。

数据都在站点库里（终端上报的运行包、烧录记录、老化批次、扫码事件，以及主服务端上登记的维修记录）。
云端角色不指定站点时逐站点查找，命中的站点各出一份（同一个 SN 正常只在一个站点出现过）。
"""
from __future__ import annotations

import json
from typing import Any

from .dashboard_parts import SCAN_REASONS
from .stats_common import flow_names, master_names

#: 各类记录最多带几条
LIST_LIMIT = 200
#: 最近的调试运行 / 老化轮次最多带几条
RECENT_LIMIT = 300
#: 时间线最多带几个事件
TIMELINE_LIMIT = 1000
#: 老化台的结果归类（与老化统计一致）
_AGING_OUTCOME = {"PASS": "PASS", "FAIL": "FAIL", "ERROR": "FAIL", "STOPPED": "STOP", "INTERRUPTED": "STOP"}


def _loads(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _aging_status(status: Any) -> str:
    return _AGING_OUTCOME.get(str(status or ""), "")


def trace_sn(db: Any, sn: str, *, site: str = "") -> dict[str, Any] | None:
    """一个站点库里这个 SN 的全部记录；这个站点没有它的任何记录时返回 None。"""
    reports = [dict(row) for row in db.all(
        "SELECT report_no, run_id, station_code, product_model, flow_uid, flow_version, status, started_at, finished_at, "
        "duration_ms, mes_status, deleted_at FROM reports WHERE sn = ? AND deleted_at IS NULL "
        "ORDER BY started_at DESC, report_no DESC LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    scans = [dict(row) for row in db.all(
        "SELECT station_code, device_key, flow_uid, script_name, username, can_start, reason, created_at FROM scan_events "
        "WHERE sn = ? ORDER BY created_at DESC, local_id DESC LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    flash_records = [dict(row) for row in db.all(
        "SELECT station_code, device_key, firmware_name, firmware_version, firmware_sha256, backend, operator, ok, message, duration_ms, "
        "finished_at FROM flash_records WHERE sn = ? ORDER BY finished_at DESC, local_id DESC LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    flash_jobs = [dict(row) for row in db.all(
        "SELECT station_code, device_key, local_id, firmware_name, firmware_version, backend, operator, status, message, duration_ms, "
        "created_at, started_at, finished_at FROM flash_jobs WHERE sn = ? "
        "ORDER BY created_at DESC, local_id DESC LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    segments = [dict(row) for row in db.all(
        "SELECT station_code, job_id, channel_no, status, cycle_count, pass_count, fail_count, first_fail_cycle, last_message, "
        "elapsed_s, started_at, finished_at FROM aging_segments WHERE sn = ? ORDER BY started_at LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    channels = [dict(row) for row in db.all(
        "SELECT station_code, job_id, channel_no, status, cycle_count, pass_count, fail_count, first_fail_cycle, last_message, "
        "elapsed_s, started_at, finished_at FROM aging_channels WHERE sn = ? LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    cycle_groups = [dict(row) for row in db.all(
        "SELECT station_code, job_id, channel_no, COUNT(*) AS cycles, COALESCE(SUM(status = 'PASS'), 0) AS passes, "
        "COALESCE(SUM(status = 'FAIL'), 0) AS fails, MIN(cycle_no) AS first_cycle, MAX(cycle_no) AS last_cycle, "
        "MIN(started_at) AS started_at, MAX(started_at) AS last_at FROM aging_cycles WHERE sn = ? GROUP BY 1, 2, 3",
        (sn,),
    )]
    recent_cycles = [dict(row) for row in db.all(
        "SELECT station_code, device_key, job_id, channel_no, cycle_no, status, started_at, duration_ms, message, values_json "
        "FROM aging_cycles WHERE sn = ? ORDER BY started_at DESC, cycle_no DESC LIMIT ?",
        (sn, RECENT_LIMIT),
    )]
    repairs = [dict(row) for row in db.all(
        "SELECT id, station_code, flow_uid, report_no, defect_code, phenomenon, cause, action, parts, operator, result, "
        "minutes, note, created_by, created_at, updated_at, deleted_at FROM repairs WHERE sn = ? AND deleted_at IS NULL "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (sn, LIST_LIMIT),
    )]
    debug_runs = [dict(row) for row in db.all(
        "SELECT id, station_code, flow_uid, operator, status, started_at, finished_at, duration_ms FROM test_runs "
        "WHERE sn = ? AND debug = 1 ORDER BY started_at DESC LIMIT ?",
        (sn, RECENT_LIMIT),
    )]
    registry = db.one("SELECT product_model, first_seen_at, last_seen_at, last_station_code FROM sn_registry WHERE sn = ?", (sn,))
    live_repairs = [row for row in repairs if not row["deleted_at"]]
    if not any((reports, scans, flash_records, flash_jobs, segments, channels, cycle_groups, debug_runs, repairs, registry)):
        return None

    # 名称：流程 / 产品 / 工站 / 不良代码 / 老化任务
    flow_uids = sorted({
        *(str(row["flow_uid"]) for row in reports + scans + repairs + debug_runs if row["flow_uid"]),
    })
    flows = flow_names(db, flow_uids)
    stations = master_names(db, "stations", "name")
    codes = {str(row["code"]): str(row["name"]) for row in db.all("SELECT code, name FROM repair_codes")}
    jobs = {str(row["job_id"]): str(row["name"] or "") for row in db.all("SELECT job_id, name FROM aging_jobs")}
    product_model = str(registry["product_model"]) if registry else next(
        (str(row["product_model"]) for row in reports if row["product_model"]), ""
    )
    product_name = master_names(db, "products", "name").get(product_model, {}).get("name", "")

    def flow_name(uid: Any) -> str:
        return flows.get(str(uid or ""), "")

    def station(code: Any) -> dict[str, Any]:
        code = str(code or "")
        return {"station_code": code, "station_name": stations.get(code, {}).get("name", "")}

    # 全量未删报告统计（不受下方 200 条明细分页截断影响）；首末按 (started_at, report_no) 排
    totals = db.one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'PASS'), 0) AS passed FROM reports "
        "WHERE sn = ? AND deleted_at IS NULL",
        (sn,),
    )
    first_row = db.one(
        "SELECT report_no, status, started_at FROM reports WHERE sn = ? AND deleted_at IS NULL "
        "ORDER BY started_at ASC, report_no ASC LIMIT 1",
        (sn,),
    )
    last_row = db.one(
        "SELECT status FROM reports WHERE sn = ? AND deleted_at IS NULL "
        "ORDER BY started_at DESC, report_no DESC LIMIT 1",
        (sn,),
    )
    later_pass = db.one(
        "SELECT 1 AS ok FROM reports WHERE sn = ? AND deleted_at IS NULL AND status = 'PASS' "
        "AND (started_at > ? OR (started_at = ? AND report_no > ?)) LIMIT 1",
        (sn, first_row["started_at"], first_row["started_at"], first_row["report_no"]),
    ) if first_row else None
    tests_total = int(totals["total"] or 0) if totals else 0
    passed = int(totals["passed"] or 0) if totals else 0
    first = str(first_row["status"]) if first_row else ""

    # 最近一份不合格报告里失败的测试项（最想看的信息放最前面，从全量未删报告里找）
    fail_row = db.one(
        "SELECT report_no, run_id, status, started_at, finished_at FROM reports "
        "WHERE sn = ? AND deleted_at IS NULL AND status != 'PASS' "
        "ORDER BY started_at DESC, report_no DESC LIMIT 1",
        (sn,),
    )
    latest_fail = dict(fail_row) if fail_row else None
    failed_items = [
        {**dict(row), "report_no": latest_fail["report_no"]}
        for row in db.all(
            "SELECT item_name, status, expected, actual, message, attempts FROM test_items "
            "WHERE run_id = ? AND status = 'FAIL' ORDER BY sequence LIMIT 200",
            (latest_fail["run_id"],),
        )
    ] if latest_fail else []

    # 老化的“台”：归档的台，加上通道上还没换绑的当前这台
    archived = {(row["station_code"], row["job_id"], row["channel_no"]) for row in segments}
    units = segments + [
        row for row in channels if (row["station_code"], row["job_id"], row["channel_no"]) not in archived
    ]

    timeline: list[dict[str, Any]] = []
    for row in scans:
        allowed = bool(row["can_start"])
        reason = str(row["reason"] or ("ok" if allowed else "other"))
        timeline.append({
            "at": row["created_at"], "type": "scan", "station_code": row["station_code"],
            "status": "PASS" if allowed else "FAIL", "title": "扫码放行" if allowed else "扫码拦截",
            "detail": (row["script_name"] or "") if allowed else SCAN_REASONS.get(reason, "其它原因"), "ref": "",
        })
    for row in reports:
        version = f"v{row['flow_version']}" if row["flow_version"] else ""
        timeline.append({
            "at": row["finished_at"] or row["started_at"], "type": "test", "station_code": row["station_code"],
            "status": "PASS" if row["status"] == "PASS" else "FAIL",
            "title": " ".join(part for part in (flow_name(row["flow_uid"]) or "测试", version) if part),
            "detail": row["report_no"], "ref": row["report_no"], "deleted": bool(row["deleted_at"]),
            "mes_status": str(row["mes_status"] or ""),
        })
    for row in flash_records:
        timeline.append({
            "at": row["finished_at"], "type": "flash", "station_code": row["station_code"],
            "status": "PASS" if row["ok"] else "FAIL",
            "title": f"烧录 {row['firmware_name']} {row['firmware_version']}".strip(),
            "detail": str(row["message"] or ""), "ref": "",
        })
    for row in flash_jobs:
        if str(row["status"]) in ("QUEUED", "RUNNING"):
            continue
        timeline.append({
            "at": row["finished_at"] or row["created_at"], "type": "flash", "station_code": row["station_code"],
            "status": "PASS" if row["status"] == "OK" else "FAIL",
            "title": f"烧录台 {row['firmware_name']} {row['firmware_version']}".strip(),
            "detail": str(row["message"] or ""), "ref": f"job:{row['local_id']}",
        })
    for row in units:
        status = _aging_status(row["status"]) or "RUNNING"
        job = jobs.get(str(row["job_id"]), "") or str(row["job_id"])
        timeline.append({
            "at": row["finished_at"] or row["started_at"] or "", "type": "aging", "station_code": row["station_code"],
            "status": status, "title": f"老化 {job} {row['cycle_count'] or 0} 轮",
            "detail": str(row["last_message"] or ""), "ref": str(row["job_id"]),
        })
    for row in live_repairs:
        result = str(row["result"] or "")
        timeline.append({
            "at": row["created_at"], "type": "repair", "station_code": row["station_code"],
            "status": result if result in ("FIXED", "SCRAP") else "PENDING",
            "title": f"维修登记 {row['defect_code']} {codes.get(str(row['defect_code']), '')}".strip(),
            "detail": str(row["phenomenon"] or ""), "ref": str(row["id"]),
        })
    for row in debug_runs:
        timeline.append({
            "at": row["started_at"], "type": "debug", "station_code": row["station_code"],
            "status": "PASS" if row["status"] == "PASS" else "FAIL",
            "title": f"单步调试 {flow_name(row['flow_uid'])}".strip(), "detail": str(row["operator"] or ""),
            "ref": str(row["id"]),
        })
    timeline.sort(key=lambda event: (str(event["at"]), str(event["type"])), reverse=True)

    aging_units = [{**row, "status": _aging_status(row["status"]) or "RUNNING", "job_name": jobs.get(str(row["job_id"]), "")}
                   for row in units]
    return {
        "site": site,
        "product_model": product_model,
        "product_name": product_name,
        "first_seen_at": registry["first_seen_at"] if registry else "",
        "last_seen_at": registry["last_seen_at"] if registry else "",
        "summary": {
            "tests": tests_total,
            "passed": passed,
            "failed": tests_total - passed,
            "first_status": first,
            "last_status": str(last_row["status"]) if last_row else "",
            "first_pass": first == "PASS" if first_row else None,
            "rework": bool(first_row) and first != "PASS",
            "fixed": later_pass is not None,
            "scans": len(scans),
            "scans_blocked": sum(1 for row in scans if not row["can_start"]),
            "flash": len(flash_records),
            "flash_failed": sum(1 for row in flash_records if not row["ok"]),
            "aging_units": len(aging_units),
            "aging_failed": sum(1 for row in aging_units if row["status"] == "FAIL"),
            "aging_cycles": sum(int(row["cycles"] or 0) for row in cycle_groups),
            "repairs": len(live_repairs),
            "repair_result": str(live_repairs[0]["result"] or "") if live_repairs else "",
            "debug_runs": len(debug_runs),
        },
        "tests_total": tests_total,
        "latest_fail": latest_fail,
        "tests": [
            {**row, **station(row["station_code"]), "flow_name": flow_name(row["flow_uid"]), "deleted": bool(row["deleted_at"])}
            for row in reports
        ],
        "failed_items": failed_items,
        "scans": [
            {**row, **station(row["station_code"]), "flow_name": flow_name(row["flow_uid"]), "allowed": bool(row["can_start"]),
             "reason": str(row["reason"] or ("ok" if row["can_start"] else "other"))}
            for row in scans
        ],
        "flash": {
            "records": [{**row, **station(row["station_code"]), "ok": bool(row["ok"])} for row in flash_records],
            "jobs": [{**row, **station(row["station_code"])} for row in flash_jobs],
        },
        "aging": {
            "units": [{**row, **station(row["station_code"])} for row in aging_units],
            "cycles": [dict(row) for row in cycle_groups],
            "recent": [{**row, "values": _loads(row.pop("values_json"))} for row in reversed(recent_cycles)],
        },
        "repairs": [
            {**row, **station(row["station_code"]), "flow_name": flow_name(row["flow_uid"]),
             "defect_name": codes.get(str(row["defect_code"]), ""), "deleted": bool(row["deleted_at"])}
            for row in repairs
        ],
        "debug_runs": [{**row, **station(row["station_code"]), "flow_name": flow_name(row["flow_uid"])} for row in debug_runs],
        "timeline": timeline[:TIMELINE_LIMIT],
    }
