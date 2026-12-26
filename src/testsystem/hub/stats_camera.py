"""Hub 摄像头专项统计：把一组摄像头测试项（默认名称前缀 ``摄像头测试``）合并成一台机器的整组口径。

口径：
- 只统计未删除的正式报告（reports 里没有单步调试记录）中名称匹配前缀的测试项；
- 执行/通过率分母不含跳过（skipped=1）的项；一次通过指 ``status='PASS'`` 且 ``attempts <= 1``；
- 整组「最终通过率」= 该台所有执行到的摄像头项全部 PASS 的报告占比；「一次通过率 FPY」还要求每一项
  都是第一次尝试就通过（attempts<=1），把“重测几遍才过”单独区分开；
- 画质指标来自 Hub 入库图片时算好存进 ``index.json`` 的 ``quality``（Pillow 客观指标 + 扩展钩子，只统计分布不设限判卡），
  按 ``item_id`` 关联到各测试项，不依赖也不改动测试脚本的人工判定与 prints。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from ..image_quality import QUALITY_LABELS
from .stats_common import bucket_case, bucket_labels, filter_clause, ratio, window_clause

MAX_QUERY_ROWS = 80000
FAIL_MESSAGE_LIMIT = 5


def query_camera_rows(
    db: Any, bounds: dict[str, Any], product: str, station: str, prefix: str, site_code: str
) -> list[dict[str, Any]]:
    """从单个站点库取出区间内的摄像头测试项行（带分桶下标与站点编号）。"""
    escaped = str(prefix or "摄像头测试").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    window, window_params = window_clause("r.finished_at", bounds)
    filters, filter_params = filter_clause(product, station, "r")
    bucket_sql, bucket_params = bucket_case(bounds, "r", "finished_at")
    sql = (
        f"SELECT {bucket_sql} AS bucket, r.run_id, r.report_no, r.sn, r.station_code, r.product_model, t.operator, "
        f"r.finished_at, r.artifact_path, i.item_id, i.item_name, i.status, i.skipped, i.attempts, i.duration_ms, "
        f"i.message, i.prints_json FROM test_items i JOIN reports r ON r.run_id = i.run_id "
        f"JOIN test_runs t ON t.id = r.run_id "
        f"WHERE r.deleted_at IS NULL AND i.item_name LIKE ? ESCAPE '\\'{window}{filters} "
        "ORDER BY r.finished_at DESC LIMIT ?"
    )
    params = [*bucket_params, escaped, *window_params, *filter_params, MAX_QUERY_ROWS]
    rows = []
    for raw in db.all(sql, params):
        row = dict(raw)
        row["site"] = site_code
        rows.append(row)
    return rows


def _percentile(values: list[float], p: float) -> float | None:
    """线性插值分位数（p 取 0~1）；空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * p
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return round(ordered[lower], 2)
    frac = pos - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * frac, 2)


def _metric_stats(values: list[float]) -> dict[str, Any] | None:
    if not values:
        return None
    ordered = sorted(values)
    mean = sum(ordered) / len(ordered)
    variance = sum((v - mean) ** 2 for v in ordered) / (len(ordered) - 1) if len(ordered) > 1 else 0.0
    return {
        "n": len(ordered), "mean": round(mean, 2), "std": round(math.sqrt(variance), 2),
        "min": round(ordered[0], 2), "p10": _percentile(ordered, 0.10), "p50": _percentile(ordered, 0.50),
        "p90": _percentile(ordered, 0.90), "max": round(ordered[-1], 2),
    }


def _images_for_row(row: dict[str, Any], storages: dict[str, Any], cache: dict[tuple[str, str], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """取该测试项在报告里对应的已上传抓图（按 item_id 匹配，带单次统计请求内的目录缓存）。"""
    key = (str(row["site"]), str(row.get("artifact_path") or ""))
    if key not in cache:
        storage = storages.get(key[0])
        if storage is None:
            cache[key] = []
        else:
            try:
                cache[key] = storage.list_report_images(key[1])
            except Exception:  # noqa: BLE001 - 图片目录读取失败只影响配图与画质样本，不影响通过率
                cache[key] = []
    item_id = str(row["item_id"] or "")
    if not item_id:
        return []
    return [entry for entry in cache[key] if str(entry.get("item_id") or "") == item_id]


def _step_order(name: str) -> tuple[int, str]:
    match = re.search(r"[（(](\d+)\s*/\s*\d+", name)
    return (int(match.group(1)) if match else 999, name)


def _avg(values: list[float]) -> float:
    return round(sum(values) / len(values)) if values else 0


def _group_breakdown(runs: list[dict[str, Any]], key_field: str, out_key: str) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        groups.setdefault(str(run[key_field] or ""), []).append(run)
    result = []
    for key, members in groups.items():
        n = len(members)
        result.append({
            out_key: key, "runs": n,
            "pass_rate": ratio(sum(1 for r in members if r["pass"]), n),
            "fpy_rate": ratio(sum(1 for r in members if r["fpy"]), n),
            "avg_duration_ms": _avg([r["duration_ms"] for r in members if r["duration_ms"] > 0]),
        })
    result.sort(key=lambda entry: (-entry["runs"], str(entry[out_key])))
    return result


def render_camera(
    rows: list[dict[str, Any]],
    storages: dict[str, Any],
    bounds: dict[str, Any],
    offset_minutes: int,
    prefix: str,
    *,
    failure_limit: int = 24,
) -> dict[str, Any]:
    """把跨站点汇总后的摄像头测试项行聚合成页面输出。"""
    runs_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        runs_map.setdefault((str(row["site"]), str(row["run_id"])), []).append(row)

    run_entries: list[dict[str, Any]] = []
    for members in runs_map.values():
        executed = [m for m in members if not m["skipped"]]
        if not executed:
            continue
        all_pass = all(m["status"] == "PASS" for m in executed)
        all_fpy = all_pass and all(int(m["attempts"] or 1) <= 1 for m in executed)
        first = members[0]
        run_entries.append({
            "site": first["site"], "run_id": first["run_id"], "bucket": int(first["bucket"]),
            "station": first["station_code"] or "", "operator": first["operator"] or "",
            "product": first["product_model"] or "", "pass": all_pass, "fpy": all_fpy,
            "duration_ms": sum(int(m["duration_ms"] or 0) for m in executed),
        })

    total_runs = len(run_entries)
    pass_runs = sum(1 for r in run_entries if r["pass"])
    fpy_runs = sum(1 for r in run_entries if r["fpy"])
    run_durations = [r["duration_ms"] for r in run_entries if r["duration_ms"] > 0]
    summary = {
        "runs": total_runs, "pass_runs": pass_runs, "fail_runs": total_runs - pass_runs, "fpy_runs": fpy_runs,
        "pass_rate": ratio(pass_runs, total_runs), "fail_rate": ratio(total_runs - pass_runs, total_runs),
        "fpy_rate": ratio(fpy_runs, total_runs),
        "avg_duration_ms": _avg(run_durations), "p95_duration_ms": _percentile(run_durations, 0.95) or 0,
    }

    step_groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        step_groups.setdefault(str(row["item_name"] or "未命名测试项"), []).append(row)
    steps: list[dict[str, Any]] = []
    image_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for name in sorted(step_groups, key=_step_order):
        members = step_groups[name]
        executed_rows = [m for m in members if not m["skipped"]]
        executed = len(executed_rows)
        passed = sum(1 for m in executed_rows if m["status"] == "PASS")
        failed = sum(1 for m in executed_rows if m["status"] == "FAIL")
        first_pass = sum(1 for m in executed_rows if m["status"] == "PASS" and int(m["attempts"] or 1) <= 1)
        retries = sum(1 for m in executed_rows if int(m["attempts"] or 0) > 1)
        durations = [int(m["duration_ms"] or 0) for m in executed_rows if int(m["duration_ms"] or 0) > 0]
        quality: dict[str, Any] = {}
        metric_values: dict[str, list[float]] = {key: [] for key in QUALITY_LABELS}
        for m in executed_rows:
            for image_entry in _images_for_row(m, storages, image_cache):
                metrics = image_entry.get("quality")
                if not isinstance(metrics, dict):
                    continue
                for raw_key, value in metrics.items():
                    key = str(raw_key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                        metric_values.setdefault(key, []).append(float(value))
        for key, values in metric_values.items():
            stats = _metric_stats(values)
            if stats is not None:
                quality[key] = stats
        messages: Counter[str] = Counter(str(m["message"] or "") for m in executed_rows if m["status"] == "FAIL")
        steps.append({
            "item": name, "tests": executed, "pass": passed, "fail": failed,
            "skipped": len(members) - executed,
            "pass_rate": ratio(passed, executed), "fail_rate": ratio(failed, executed),
            "first_pass": first_pass, "first_pass_rate": ratio(first_pass, executed),
            "retries": retries, "retry_rate": ratio(retries, executed),
            "avg_duration_ms": _avg(durations), "p95_duration_ms": _percentile(durations, 0.95) or 0,
            "quality": quality,
            "fail_messages": [{"message": msg, "count": count} for msg, count in messages.most_common(FAIL_MESSAGE_LIMIT)],
        })

    bucket_count = bounds["count"]
    bucket_runs: list[list[dict[str, Any]]] = [[] for _ in range(bucket_count)]
    for run in run_entries:
        if 0 <= run["bucket"] < bucket_count:
            bucket_runs[run["bucket"]].append(run)
    trend = {
        "granularity": bounds["granularity"],
        "labels": bucket_labels(bounds, offset_minutes),
        "runs": [len(group) for group in bucket_runs],
        "pass_rate": [ratio(sum(1 for r in group if r["pass"]), len(group)) for group in bucket_runs],
        "fpy_rate": [ratio(sum(1 for r in group if r["fpy"]), len(group)) for group in bucket_runs],
    }

    # 失败图片墙：最近的失败测试项，带上它在该报告里对应的抓图（按 item_id 精确匹配；无匹配项不硬凑别的项的图）
    failures: list[dict[str, Any]] = []
    fail_rows = [
        r for r in rows
        if not r["skipped"] and r["status"] in ("FAIL", "PENDING", "RUNNING")
    ]
    fail_rows.sort(key=lambda r: (str(r["finished_at"] or ""), str(r["report_no"])), reverse=True)
    for row in fail_rows[: max(0, min(int(failure_limit), 100))]:
        matched = _images_for_row(row, storages, image_cache)
        images = [
            {"filename": entry["filename"], "name": entry["name"], "bytes": entry.get("bytes", 0)}
            for entry in matched[:4]
        ]
        failures.append({
            "report_no": str(row["report_no"] or ""), "site": str(row["site"] or ""),
            "item_id": str(row["item_id"] or ""), "item_name": str(row["item_name"] or ""),
            "sn": str(row["sn"] or ""), "station": str(row["station_code"] or ""),
            "finished_at": str(row["finished_at"] or ""), "message": str(row["message"] or ""),
            "status": str(row["status"] or ""), "images": images,
            "quality": (matched[0].get("quality") or {}) if matched else {},
        })

    return {
        "prefix": prefix, "quality_labels": dict(QUALITY_LABELS), "summary": summary, "steps": steps, "trend": trend,
        "by_station": _group_breakdown(run_entries, "station", "station"),
        "by_operator": _group_breakdown(run_entries, "operator", "operator"),
        "by_product": _group_breakdown(run_entries, "product", "product_model"),
        "failures": failures,
    }
