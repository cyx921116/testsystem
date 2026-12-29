"""测试项通用曲线配置（`charts` 字段）解析：把配置的变量/数组解析成前端通用折线图弹窗数据。

配置示例（写在任意测试节点上，与具体业务无关）：
    "charts": [{
        "title": "补偿前后误差对比",
        "y_unit": "mm",
        "x_labels": "${pos_labels}",
        "auto_open": true,
        "ref_lines": [{"value": 0.02, "label": "+0.02"}, {"value": -0.02, "label": "-0.02"}],
        "series": [
            {"name": "补偿前", "values": "${b_err}", "color": "#f59e0b"},
            {"name": "补偿后", "values": "a_err"}
        ]
    }]

运行结束（通过或失败）时执行器把解析结果以 ``ITEM_CHART_PRINT_LABEL`` 打印项写进 test_items.prints_json，
前端从 prints 提取并在测试项旁显示通用曲线图标、按需弹窗或自动弹窗——不需要额外改表结构或接口。
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

from .utils import render_template, resolve_value

ITEM_CHART_PRINT_LABEL = "__item_chart__"

CHART_PALETTE = ["#ef4444", "#3b82f6", "#22c55e", "#d946ef", "#eab308", "#14b8a6", "#8b5cf6", "#f97316"]
DEFAULT_REF_COLOR = "#eab308"


def _to_number_list(value: Any) -> list[float | None]:
    if value is None:
        return []
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [float(value)] if math.isfinite(float(value)) else [None]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return _to_number_list(parsed)
        if "," in text or "，" in text:
            parts = [p.strip() for p in re.split(r"[,，]", text) if p.strip()]
            out: list[float | None] = []
            for part in parts:
                try:
                    num = float(part)
                    out.append(num if math.isfinite(num) else None)
                except ValueError:
                    out.append(None)
            return out
        try:
            num = float(text)
            return [num if math.isfinite(num) else None]
        except ValueError:
            return []
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, bool) or item is None:
                out.append(None)
            elif isinstance(item, (int, float)):
                f = float(item)
                out.append(f if math.isfinite(f) else None)
            elif isinstance(item, str):
                try:
                    f = float(item.strip())
                    out.append(f if math.isfinite(f) else None)
                except ValueError:
                    out.append(None)
            else:
                out.append(None)
        return out
    return []


def _resolve_field(raw: Any, context: dict[str, Any]) -> Any:
    if isinstance(raw, str):
        return resolve_value(raw, context)
    return render_template(raw, context)


def resolve_item_charts(raw_charts: Any, context: dict[str, Any]) -> list[dict[str, Any]]:
    """解析测试项 charts 配置；单个曲线配置缺变量/非数值时跳过该曲线，不影响测试项判定与落库。"""
    if not isinstance(raw_charts, list):
        return []
    resolved: list[dict[str, Any]] = []
    for idx, spec in enumerate(raw_charts[:8]):
        if not isinstance(spec, dict):
            continue
        raw_series = spec.get("series")
        if not isinstance(raw_series, list) or not raw_series:
            continue
        series: list[dict[str, Any]] = []
        for s_idx, s_spec in enumerate(raw_series[:16]):
            if isinstance(s_spec, str):
                name, raw_values, color = s_spec, s_spec, None
            elif isinstance(s_spec, dict):
                raw_values = s_spec.get("values", s_spec.get("variable"))
                name = str(s_spec.get("name") or (raw_values if isinstance(raw_values, str) else f"曲线{s_idx + 1}"))
                color = s_spec.get("color")
            else:
                continue
            values = _resolve_field(raw_values, context)
            points = _to_number_list(values)
            if not points or all(p is None for p in points):
                continue
            series.append({
                "name": str(render_template(name, context)),
                "points": points,
                "color": str(color) if color else CHART_PALETTE[len(series) % len(CHART_PALETTE)],
            })
        if not series:
            continue

        length = max(len(s["points"]) for s in series)
        for s in series:
            if len(s["points"]) < length:
                s["points"] = list(s["points"]) + [None] * (length - len(s["points"]))

        raw_labels = spec.get("x_labels")
        x_labels: list[str] = []
        if raw_labels not in (None, ""):
            resolved_labels = _resolve_field(raw_labels, context)
            if isinstance(resolved_labels, list):
                x_labels = [str(v) for v in resolved_labels[:length]]
            elif isinstance(resolved_labels, str):
                x_labels = [p.strip() for p in re.split(r"[,，]", resolved_labels) if p.strip()][:length]
        while len(x_labels) < length:
            x_labels.append(str(len(x_labels)))

        ref_lines: list[dict[str, Any]] = []
        for line in spec.get("ref_lines") or []:
            if isinstance(line, (int, float)) and not isinstance(line, bool):
                ref_lines.append({"value": float(line), "label": f"{line:g}", "color": DEFAULT_REF_COLOR})
            elif isinstance(line, dict):
                try:
                    val = float(line.get("value"))
                except (TypeError, ValueError):
                    continue
                ref_lines.append({
                    "value": val,
                    "label": str(render_template(str(line.get("label") or f"{val:g}"), context)),
                    "color": str(line.get("color") or DEFAULT_REF_COLOR),
                })

        resolved.append({
            "title": str(render_template(str(spec.get("title") or f"曲线 {idx + 1}"), context)),
            "y_unit": str(spec.get("y_unit") or spec.get("unit") or ""),
            "x_title": str(render_template(str(spec.get("x_title") or ""), context)),
            "auto_open": bool(spec.get("auto_open", False)),
            "x_labels": x_labels,
            "ref_lines": ref_lines[:8],
            "series": series,
        })
    return resolved
