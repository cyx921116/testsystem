"""测试项统计：每个测试项的执行次数、通过率、平均耗时、重试率，以及数值型断言的 SPC。

口径：

- 一次测试 = 一份未删除的正式报告；单步调试不产生报告，天然不计。
- “执行”不含被跳过的项（流程里屏蔽的、或前序失败导致“未执行”的，``skipped = 1``）；
  通过率 = 通过 /（通过 + 失败）；重试率 = 重试过的次数（``attempts > 1``）/ 执行次数；
  平均耗时只对有耗时记录的项求平均（并行组、容器节点的汇总行耗时是 0）。
- SPC 取统计期内**通过且未跳过**的测试项里数值型的断言（实际值是数）。同一个测试项的每条断言各一个序列，
  按断言的规格（上下限 / 标称值）区分——流程改了规格限就是另一条序列，不混在一起：
  样本数 / 均值 / 标准差 / 最小 / 最大 / Cp / Cpk。规格限来自断言本身：``between`` 有上下限，
  ``gte`` / ``gt`` 只有下限，``lte`` / ``lt`` 只有上限；``equals`` 等没有规格限，只有标称值。
- 样本取最近 ``sample_rows`` 条（全站排行时每个库 4000 条，指定单个测试项时 20000 条），
  所以 SPC 的样本数是抽样数，不等于区间内的执行次数。

整台不合格的报告里，**通过的测试项**的测量值照样计入：测量值本身是有效的，整台不合格是别的项造成的
（或测试被终止），不影响这个值。失败的、被跳过的测试项与回收站里的报告不计。
"""
from __future__ import annotations

import json
import math
from typing import Any

from fastapi import HTTPException

from .stats_common import (
    bucket_case,
    bucket_labels,
    count_reasons,
    filter_clause,
    ratio,
    to_number,
    window_clause,
    zero,
)

#: 每个测试项的计数键：记录数 / 通过 / 失败 / 跳过 / 重试 / 耗时合计 / 有耗时记录的次数
ITEM_KEYS = ("total", "pass", "fail", "skipped", "retries", "duration_sum", "duration_n")
#: 全站排行时每个站点库最多取多少条通过记录算 SPC
SAMPLE_ROWS = 4000
#: 指定单个测试项时最多取多少条
DETAIL_SAMPLE_ROWS = 20000
#: 排行最多列几个测试项；每个测试项最多带几条失败原因 / 产品 / 工站
ITEM_LIMIT = 500
MESSAGE_LIMIT = 3
BREAKDOWN_LIMIT = 20
#: 输出的样本点上限（超出时等距抽稀）
POINT_LIMIT = 2000
#: 趋势桶里累计的计数键
_TREND_KEYS = ("total", "pass", "fail", "skipped")

#: 断言操作符 → 规格限在哪个字段；期望值是数值（between 是两个数的列表）时才有限
_LIMITED = {"gt": ("lsl",), "gte": ("lsl",), "lt": ("usl",), "lte": ("usl",), "between": ("lsl", "usl")}
_SYMBOL = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤", "between": "~", "equals": "=", "not_equals": "≠",
           "contains": "包含", "not_contains": "不含", "regex": "匹配", "truthy": "为真", "exists": "有值"}


def _spec(operator: Any, expected: Any) -> dict[str, Any]:
    """一条断言的规格：页面上的说明、下限、上限、标称值（没有的为 None）。"""
    name = str(operator or "")
    numbers = expected if isinstance(expected, (list, tuple)) else [expected]
    values = [to_number(value) for value in numbers]
    spec: dict[str, Any] = {"lsl": None, "usl": None, "nominal": None, "label": f"{_SYMBOL.get(name, name)} {expected}"}
    if name == "between" and len(values) == 2 and None not in values:
        spec["lsl"], spec["usl"] = values
        spec["label"] = f"{values[0]} ~ {values[1]}"
    elif name in _LIMITED and len(values) == 1 and values[0] is not None:
        spec[_LIMITED[name][0]] = values[0]
        spec["label"] = f"{_SYMBOL[name]} {values[0]}"
    elif name == "equals" and len(values) == 1 and values[0] is not None:
        spec["nominal"] = values[0]
        spec["label"] = f"= {values[0]}"
    return spec


def _series_key(spec: dict[str, Any]) -> str:
    """同一个测试项下，规格相同的断言并成一条序列。"""
    return f"{spec['lsl']}|{spec['usl']}|{spec['nominal']}"


def _source(bounds: dict[str, Any], product: str, station: str, item: str) -> tuple[str, list[Any]]:
    """正式报告里的测试项（区间内、按产品 / 工站 / 测试项名筛选）。"""
    window, window_params = window_clause("finished_at", bounds, "r")
    filters, filter_params = filter_clause(product, station, "r")
    item_sql = " AND i.item_name = ?" if item else ""
    source = f"FROM test_items i JOIN reports r ON r.run_id = i.run_id WHERE r.deleted_at IS NULL{window}{filters}{item_sql}"
    return source, [*window_params, *filter_params, *([item] if item else [])]


def _name(value: Any) -> str:
    return str(value or "未命名测试项")


def empty_items(bounds: dict[str, Any]) -> dict[str, Any]:
    """空的测试项原始统计（一个站点都没有时用它输出全 0 的结果）。"""
    count = bounds["count"]
    return {
        "summary": zero(ITEM_KEYS), "items": {}, "messages": {}, "fail_products": {}, "fail_stations": {}, "spc": {},
        "trend": [zero(_TREND_KEYS) for _ in range(count)],
        # 指定测试项时按桶累计的数值：样本数 / 合计 / 平方合计（出均值趋势与 ±3σ 带）
        "item_trend": [zero((*_TREND_KEYS, "n", "sum", "sumsq")) for _ in range(count)],
    }


def compute_items(
    db: Any, bounds: dict[str, Any], product: str, station: str, item: str = "", *, sample_rows: int = 0
) -> dict[str, Any]:
    """一个站点库的测试项原始统计。``item`` 指定了测试项名时只算这一项（输出明细：趋势与样本序列）。"""
    source, params = _source(bounds, product, station, item)
    count = bounds["count"]
    raw = empty_items(bounds)

    # 每个测试项的计数与整体趋势
    buckets, bucket_params = bucket_case(bounds, "r", "finished_at")
    for row in db.all(
        f"SELECT {buckets} AS bucket, i.item_name, i.status, i.skipped, COUNT(*) AS n, "
        "COALESCE(SUM(i.attempts > 1), 0) AS retries, COALESCE(SUM(i.duration_ms), 0) AS duration_sum, "
        f"COALESCE(SUM(i.duration_ms > 0), 0) AS duration_n {source} GROUP BY 1, 2, 3, 4",
        (*bucket_params, *params),
    ):
        name = _name(row["item_name"])
        total = int(row["n"])
        skipped = bool(row["skipped"])
        passed = not skipped and row["status"] == "PASS"
        counts = {
            "total": total, "skipped": total if skipped else 0, "pass": total if passed else 0,
            "fail": total if not (skipped or passed) else 0, "retries": int(row["retries"] or 0),
            "duration_sum": float(row["duration_sum"] or 0), "duration_n": int(row["duration_n"] or 0),
        }
        for target in (raw["summary"], raw["items"].setdefault(name, zero(ITEM_KEYS))):
            for key, value in counts.items():
                target[key] += value
        index = int(row["bucket"])
        if 0 <= index < count:
            for key in _TREND_KEYS:
                raw["trend"][index][key] += counts[key]
                if item:
                    raw["item_trend"][index][key] += counts[key]

    # 失败原因 / 失败集中在哪些产品与工站
    failing = f"{source} AND i.status = 'FAIL' AND i.skipped = 0"
    for row in db.all(
        f"SELECT i.item_name, i.message, COUNT(*) AS n {failing} GROUP BY 1, 2 ORDER BY n DESC LIMIT 3000", tuple(params)
    ):
        count_reasons(raw["messages"].setdefault(_name(row["item_name"]), {}), row["message"], int(row["n"]))
    for row in db.all(
        f"SELECT i.item_name, r.product_model, COUNT(*) AS n {failing} GROUP BY 1, 2 ORDER BY n DESC LIMIT 5000",
        tuple(params),
    ):
        _bump(raw["fail_products"].setdefault(_name(row["item_name"]), {}), row["product_model"], int(row["n"]))
    for row in db.all(
        f"SELECT i.item_name, r.station_code, COUNT(*) AS n {failing} GROUP BY 1, 2 ORDER BY n DESC LIMIT 5000",
        tuple(params),
    ):
        _bump(raw["fail_stations"].setdefault(_name(row["item_name"]), {}), row["station_code"], int(row["n"]))

    # SPC：最近若干条通过且未跳过的记录里的数值型断言
    for row in db.all(
        f"SELECT {buckets} AS bucket, r.finished_at, i.item_name, i.details_json {source} "
        "AND i.status = 'PASS' AND i.skipped = 0 ORDER BY r.finished_at DESC, r.report_no DESC, i.sequence DESC LIMIT ?",
        (*bucket_params, *params, max(1, int(sample_rows or (DETAIL_SAMPLE_ROWS if item else SAMPLE_ROWS)))),
    ):
        name = _name(row["item_name"])
        first: float | None = None
        for detail in _details(row["details_json"]):
            value = to_number(detail.get("actual")) if isinstance(detail, dict) else None
            if value is None:
                continue
            spec = _spec(detail.get("operator"), detail.get("expected"))
            series = raw["spc"].setdefault(name, {}).get(_series_key(spec))
            if series is None:
                series = {**spec, "n": 0, "sum": 0.0, "sumsq": 0.0, "min": value, "max": value, "samples": []}
                raw["spc"][name][_series_key(spec)] = series
            series["n"] += 1
            series["sum"] += value
            series["sumsq"] += value * value
            series["min"] = min(series["min"], value)
            series["max"] = max(series["max"], value)
            if item:
                series["samples"].append({"at": row["finished_at"], "value": value})
            if first is None:
                first = value
        # 指定了测试项：这一条记录的第一处数值按桶累计
        if item and first is not None:
            point = raw["item_trend"][int(row["bucket"])]
            point["n"] += 1
            point["sum"] += first
            point["sumsq"] += first * first
    return raw


def _details(text: Any) -> list[Any]:
    """测试项的断言明细（JSON 列表）；存坏了当空列表。"""
    try:
        data = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _bump(group: dict[str, int], key: Any, count: int) -> None:
    name = str(key or "")
    group[name] = group.get(name, 0) + count


def _moments(n: int, total: float, total_squares: float) -> tuple[float, float]:
    """样本数、合计、平方合计 →（均值, 样本标准差）。"""
    if n <= 0:
        return 0.0, 0.0
    mean = total / n
    if n < 2:
        return mean, 0.0
    variance = max(total_squares / n - mean * mean, 0.0) * n / (n - 1)
    return mean, math.sqrt(variance)


def _capability(mean: float, sigma: float, lsl: float | None, usl: float | None) -> tuple[float | None, float | None]:
    """工序能力指数：Cp 要有上下限，Cpk 有一侧就能算（单边规格）。

    标准差为 0（测量值完全一样）或没有规格限时都不给——那不是“能力无穷”，是没法判断。
    """
    if sigma <= 0 or (lsl is None and usl is None):
        return None, None
    cp = round((usl - lsl) / (6 * sigma), 2) if lsl is not None and usl is not None else None
    margins = [(usl - mean) / (3 * sigma)] if usl is not None else []
    if lsl is not None:
        margins.append((mean - lsl) / (3 * sigma))
    return cp, round(min(margins), 2)


def _series_view(series: dict[str, Any], *, with_samples: bool) -> dict[str, Any]:
    n = int(series["n"])
    mean, sigma = _moments(n, series["sum"], series["sumsq"])
    cp, cpk = _capability(mean, sigma, series["lsl"], series["usl"])
    view: dict[str, Any] = {
        "label": series["label"], "lsl": series["lsl"], "usl": series["usl"], "nominal": series["nominal"],
        "n": n, "mean": round(mean, 4), "sigma": round(sigma, 4), "min": series["min"], "max": series["max"],
        "cp": cp, "cpk": cpk,
    }
    if with_samples:
        samples = sorted(series.get("samples") or [], key=lambda sample: str(sample["at"]))
        # 等距抽稀，最新的一点一定留着
        step = max(1, math.ceil((len(samples) - 1) / (POINT_LIMIT - 1)))
        view["samples"] = samples[::step] + ([samples[-1]] if len(samples) > 1 and (len(samples) - 1) % step else [])
    return view


def _item_row(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    executed = entry["total"] - entry["skipped"]
    return {
        "item": name,
        "tests": executed,
        "pass": entry["pass"],
        "fail": entry["fail"],
        "skipped": entry["skipped"],
        "pass_rate": ratio(entry["pass"], executed),
        "retries": entry["retries"],
        "retry_rate": ratio(entry["retries"], executed),
        "total_ms": round(entry["duration_sum"]),
        "avg_duration_ms": round(entry["duration_sum"] / entry["duration_n"]) if entry["duration_n"] else 0,
    }


def _top(group: dict[str, dict[str, Any]], key: str) -> list[dict[str, Any]]:
    ordered = sorted(group.items(), key=lambda pair: (-pair[1]["count"], pair[0]))
    return [{key: name, "count": value["count"], "example": value["example"]} for name, value in ordered[:MESSAGE_LIMIT]]


def _counted(group: dict[str, int], key: str) -> list[dict[str, Any]]:
    ordered = sorted(group.items(), key=lambda pair: (-pair[1], pair[0]))
    return [{key: name, "count": count} for name, count in ordered[:BREAKDOWN_LIMIT]]


def render_items(raw: dict[str, Any], bounds: dict[str, Any], offset_minutes: int, item: str = "") -> dict[str, Any]:
    """测试项原始统计 → 接口输出：不指定测试项是全部测试项的排行，指定了是这一项的明细。"""
    summary = _item_row("", raw["summary"])
    summary.pop("item")
    summary["items"] = len(raw["items"])
    summary["spc_items"] = sum(1 for series in raw["spc"].values() if series)
    labels = bucket_labels(bounds, offset_minutes)
    trend = {"granularity": bounds["granularity"], "labels": labels, "points": raw["trend"]}

    if not item:
        def worst_first(name: str) -> tuple[int, int, str]:
            entry = raw["items"][name]
            return -entry["fail"], -entry["total"], name

        items = []
        for name in sorted(raw["items"], key=worst_first)[:ITEM_LIMIT]:
            series = next((each for each in raw["spc"].get(name, {}).values() if each), None)
            cp, cpk = (None, None)
            if series is not None:
                cp, cpk = _capability(*_moments(series["n"], series["sum"], series["sumsq"]), series["lsl"], series["usl"])
            items.append({
                **_item_row(name, raw["items"][name]),
                "measure": series["label"] if series is not None else "",
                "mean": round(series["sum"] / series["n"], 4) if series is not None else None,
                "sigma": round(_moments(series["n"], series["sum"], series["sumsq"])[1], 4) if series is not None else None,
                "cp": cp,
                "cpk": cpk,
                "messages": _top(raw["messages"].get(name, {}), "message"),
            })
        return {"summary": summary, "items": items, "trend": trend}

    # 单个测试项的明细
    entry = raw["items"].get(item)
    if entry is None:
        raise HTTPException(404, f"统计区间内没有测试项“{item}”的执行记录")
    series = list(raw["spc"].get(item, {}).values())
    primary = series[0] if series else None
    points = []
    for label, point in zip(labels, raw["item_trend"], strict=True):
        mean, sigma = _moments(int(point["n"]), point["sum"], point["sumsq"])
        executed = int(point["total"] - point["skipped"])
        points.append({
            "label": label, "tests": executed, "pass": int(point["pass"]), "fail": int(point["fail"]),
            "rate": ratio(point["pass"], executed), "n": int(point["n"]),
            "mean": mean, "lower": mean - 3 * sigma, "upper": mean + 3 * sigma,
            "lsl": primary["lsl"] if primary else None, "usl": primary["usl"] if primary else None,
        })
    cp, cpk = (None, None)
    if primary is not None:
        cp, cpk = _capability(*_moments(primary["n"], primary["sum"], primary["sumsq"]), primary["lsl"], primary["usl"])
    return {
        "summary": summary,
        "item": {
            **_item_row(item, entry),
            "cp": cp,
            "cpk": cpk,
            "series": [_series_view(each, with_samples=True) for each in series],
            "points": points,
            "messages": _top(raw["messages"].get(item, {}), "message"),
            "fail_products": _counted(raw["fail_products"].get(item, {}), "product_model"),
            "fail_stations": _counted(raw["fail_stations"].get(item, {}), "station_code"),
        },
        "trend": trend,
    }
