"""整机时长统计：统计期内把全部测试项跑完的 SN 机器的单次全流程耗时与按 SN 汇总。

口径：

- 只算未删除的正式报告（单步 / 断点调试不产生报告，天然不计），且 ``duration_ms > 0``。
- “测完全部测试项”指这次运行正常跑完、没有中途终止或漏项：
  运行 ``error`` 为空、状态为 ``PASS`` / ``FAIL``；至少实际执行了 1 个测试项（``skipped = 0``）；
  没有仍处于 ``PENDING`` / ``RUNNING`` 的未屏蔽测试项，也没有 ``message`` 含“未执行”的测试项
  （前序失败中断、操作员终止时后续未跑的项）。流程里主动屏蔽（``skipped = 1``）的项不算漏测。
- 单次整机时长取报告运行时长 ``reports.duration_ms``（整机从开始到收尾的墙钟耗时）。
  同一 SN 多次完整跑完时按（站点, SN, 流程）汇总次数、平均 / 最短 / 最长 / 最近一次时长。

各站点库先取出区间内的完整运行明细列表，云端多站点直接拼接后再统一汇总，不做百分比平均。
"""
from __future__ import annotations

import json
import math
from typing import Any

from .stats_common import filter_clause, flow_names, ratio, window_clause

#: 每个站点库单次最多取出的完整运行条数（防止 30 天全站数据把内存撑爆；超出时 truncated=True）
MAX_RUNS_PER_SITE = 50000
#: SN 明细最多返回的行数（汇总数字仍按全部匹配行计算）
SN_LIMIT = 5000
#: 时长分布直方图的桶数
HISTOGRAM_BUCKETS = 8


def _snapshot_names(db: Any, hashes: list[str]) -> dict[str, str]:
    """从运行携带的流程快照里取流程名：flows 里查不到名字时的兜底。"""
    names: dict[str, str] = {}
    for start in range(0, len(hashes), 400):
        chunk = hashes[start:start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in db.all(
            f"SELECT hash, definition_json FROM flow_snapshots WHERE hash IN ({placeholders})", tuple(chunk)
        ):
            try:
                definition = json.loads(row["definition_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(definition, dict) and definition.get("name"):
                names[str(row["hash"])] = str(definition["name"])
    return names


def query_duration(
    db: Any, bounds: dict[str, Any], product: str, station: str, site_code: str
) -> dict[str, Any]:
    """一个站点库里区间内的完整测试运行明细，以及区间内出现过的流程名表。"""
    window, window_params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    rows = [dict(row) for row in db.all(
        f"SELECT r.run_id, r.report_no, r.sn, r.product_model, r.station_code, r.flow_uid, r.flow_version, "
        f"r.status, r.duration_ms, r.finished_at, t.flow_snapshot_hash FROM reports r "
        f"JOIN test_runs t ON t.id = r.run_id WHERE r.deleted_at IS NULL{window}{filters} "
        "AND r.duration_ms > 0 AND COALESCE(t.error, '') = '' AND t.status IN ('PASS', 'FAIL') "
        "AND EXISTS (SELECT 1 FROM test_items i WHERE i.run_id = r.run_id AND i.skipped = 0) "
        "AND NOT EXISTS (SELECT 1 FROM test_items i WHERE i.run_id = r.run_id AND i.skipped = 0 "
        "AND (i.status IN ('PENDING', 'RUNNING') OR i.message LIKE '%未执行%')) "
        "ORDER BY r.finished_at DESC, r.run_id DESC LIMIT ?",
        (*window_params, *filter_params, MAX_RUNS_PER_SITE + 1),
    )]
    truncated = len(rows) > MAX_RUNS_PER_SITE
    if truncated:
        rows = rows[:MAX_RUNS_PER_SITE]

    uids = sorted({str(row["flow_uid"]) for row in rows if row["flow_uid"]})
    names = flow_names(db, uids)
    missing_hashes = sorted({
        str(row["flow_snapshot_hash"]) for row in rows
        if str(row.get("flow_uid") or "") not in names and row.get("flow_snapshot_hash")
    })
    snap_names = _snapshot_names(db, missing_hashes) if missing_hashes else {}

    flow_names_map: dict[str, str] = {}
    for row in rows:
        uid = str(row["flow_uid"] or "")
        hash_key = str(row.get("flow_snapshot_hash") or "")
        row["flow_name"] = str(names.get(uid) or snap_names.get(hash_key) or "")
        row["site"] = site_code
        if uid and uid not in flow_names_map:
            flow_names_map[uid] = row["flow_name"] or uid
        row.pop("flow_snapshot_hash", None)
    return {"rows": rows, "flow_names": flow_names_map, "truncated": truncated}


def merge_duration_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """合并多个站点库的 ``query_duration`` 结果（云端按站点汇总）。"""
    flow_names_map: dict[str, str] = {}
    for part in parts:
        for uid, name in part["flow_names"].items():
            flow_names_map.setdefault(uid, name)
    return {
        "rows": [row for part in parts for row in part["rows"]],
        "flow_names": flow_names_map,
        "truncated": any(part["truncated"] for part in parts),
    }


def _percentile(values: list[float], p: float) -> int | None:
    """线性插值分位数（p 取 0~1），四舍五入到毫秒；空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * p
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return round(ordered[lower])
    frac = pos - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * frac)


def _short_ms(ms: float) -> str:
    if ms >= 60000:
        return f"{ms / 60000:.1f}分"
    if ms >= 10000:
        return f"{ms / 1000:.0f}秒"
    return f"{ms / 1000:.1f}秒"


def _histogram(durations: list[int]) -> list[dict[str, Any]]:
    if not durations:
        return []
    total = len(durations)
    low, high = min(durations), max(durations)
    if high <= low:
        return [{"name": _short_ms(low), "count": total, "sub": "100.0%"}]
    step = (high - low) / HISTOGRAM_BUCKETS
    buckets = [0] * HISTOGRAM_BUCKETS
    for value in durations:
        index = min(int((value - low) / step), HISTOGRAM_BUCKETS - 1)
        buckets[max(index, 0)] += 1
    out = []
    for index, count in enumerate(buckets):
        left = low + index * step
        right = low + (index + 1) * step if index < HISTOGRAM_BUCKETS - 1 else high
        out.append({
            "name": f"{_short_ms(left)} ~ {_short_ms(right)}",
            "count": count,
            "sub": f"{ratio(count, total) or 0:.1f}%",
            "from_ms": round(left),
            "to_ms": round(right),
        })
    return out


def _flow_label(uid: str, name: str) -> str:
    return name or uid or "未关联流程"


def _flow_key(row: dict[str, Any]) -> str:
    return str(row.get("flow_uid") or "") or f"name:{row.get('flow_name') or ''}"


def render_duration(
    raw_flow_names: dict[str, str], rows: list[dict[str, Any]], flow_uid: str, *, truncated: bool = False
) -> dict[str, Any]:
    """完整运行明细汇总成页面输出。``flow_uid`` 非空时只汇总该流程的运行。"""
    options = [
        {"flow_uid": uid, "flow_name": name or uid}
        for uid, name in sorted(raw_flow_names.items(), key=lambda item: (item[1] or item[0], item[0]))
        if uid
    ]
    selected = [row for row in rows if not flow_uid or str(row.get("flow_uid") or "") == flow_uid]
    durations = [int(row["duration_ms"]) for row in selected]
    pass_count = sum(1 for row in selected if row["status"] == "PASS")

    flow_groups: dict[str, list[dict[str, Any]]] = {}
    sn_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in selected:
        flow_key = _flow_key(row)
        flow_groups.setdefault(flow_key, []).append(row)
        sn_groups.setdefault((str(row["site"]), str(row["sn"]), flow_key), []).append(row)

    summary = {
        "runs": len(selected),
        "sns": len({(str(row["site"]), str(row["sn"])) for row in selected}),
        "flows": len(flow_groups),
        "pass": pass_count,
        "pass_rate": ratio(pass_count, len(selected)),
        "avg_ms": round(sum(durations) / len(durations)) if durations else None,
        "p50_ms": _percentile(durations, 0.5),
        "p90_ms": _percentile(durations, 0.9),
        "min_ms": min(durations) if durations else None,
        "max_ms": max(durations) if durations else None,
    }

    def stats_of(group_rows: list[dict[str, Any]]) -> dict[str, Any]:
        vals = [int(r["duration_ms"]) for r in group_rows]
        ok = sum(1 for r in group_rows if r["status"] == "PASS")
        return {
            "runs": len(vals), "pass": ok, "pass_rate": ratio(ok, len(vals)),
            "avg_ms": round(sum(vals) / len(vals)) if vals else None,
            "p50_ms": _percentile(vals, 0.5),
            "min_ms": min(vals) if vals else None,
            "max_ms": max(vals) if vals else None,
        }

    flows = []
    for group_rows in flow_groups.values():
        first = group_rows[0]
        flows.append({
            "flow_uid": str(first.get("flow_uid") or ""),
            "flow_name": _flow_label(str(first.get("flow_uid") or ""), str(first.get("flow_name") or "")),
            "sns": len({(str(r["site"]), str(r["sn"])) for r in group_rows}),
            **stats_of(group_rows),
        })
    flows.sort(key=lambda item: (-item["runs"], -int(item["avg_ms"] or 0), item["flow_name"]))

    sns = []
    for group_rows in sn_groups.values():
        group_rows.sort(key=lambda r: str(r["finished_at"]))
        last = group_rows[-1]
        uid = str(last.get("flow_uid") or "")
        sns.append({
            "sn": str(last["sn"]),
            "site": str(last["site"]),
            "flow_uid": uid,
            "flow_name": _flow_label(uid, str(last.get("flow_name") or "")),
            "product_model": str(last["product_model"] or ""),
            "station_code": str(last["station_code"] or ""),
            "last_ms": int(last["duration_ms"]),
            "last_status": str(last["status"]),
            "last_finished_at": str(last["finished_at"] or ""),
            "last_report_no": str(last["report_no"] or ""),
            **stats_of(group_rows),
        })
    sns.sort(key=lambda item: (-int(item["avg_ms"] or 0), item["sn"], item["flow_name"]))
    sn_total = len(sns)
    return {
        "summary": summary,
        "histogram": _histogram(durations),
        "flow_options": options,
        "flows": flows,
        "sns": sns[:SN_LIMIT],
        "sn_total": sn_total,
        "truncated": truncated,
    }
