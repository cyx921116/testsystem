"""报告测试项展示格式化（PDF 归档等 Python 侧使用，与前端 reportItemView.ts 同一口径）。"""
from __future__ import annotations

import json
import math
import re
from typing import Any

HIDDEN_PRINT_LABELS = {"__item_chart__", "误差曲线图"}
_AXES = ("X", "Y", "Z", "U", "W")
_NUM_TEXT = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")

_OP_SYMBOLS = {
    "equals": "=",
    "not_equals": "≠",
    "contains": "包含",
    "not_contains": "不包含",
    "regex": "匹配",
    "gt": ">",
    "gte": "≥",
    "lt": "<",
    "lte": "≤",
    "between": "∈",
    "truthy": "为真",
    "exists": "非空",
}


def parse_maybe_json(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                return value
    return value


def _is_machine_status(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("state"), str) and (
        isinstance(value.get("mpos"), list) or isinstance(value.get("raw"), str)
    )


def _is_num(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    if isinstance(value, str):
        text = value.strip()
        if not _NUM_TEXT.match(text):
            return False
        try:
            return math.isfinite(float(text))
        except (ValueError, OverflowError):
            return False
    return False


def _fmt_num(value: Any) -> str:
    try:
        return str(float(value) if isinstance(value, str) and "." in value else int(float(value))) if float(value).is_integer() else str(float(value))
    except (TypeError, ValueError, OverflowError):
        return str(value or "")


def format_machine_status(value: dict[str, Any]) -> str:
    parts = [f"状态 {value.get('state')}"]
    mpos = value.get("mpos")
    if isinstance(mpos, list) and mpos:
        coords = [f"{_AXES[i] if i < len(_AXES) else i}={_fmt_num(v)}" for i, v in enumerate(mpos[:3])]
        parts.append("MPos " + ", ".join(coords))
    return " · ".join(parts)


def _short(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_short(v) for v in value) + "]"
    if isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) <= 80 else text[:80] + "…"
    return str(value)


def format_report_actual(value: Any) -> str:
    """实测值展示：机器状态大字典压成一行状态摘要，长对象/长数组压成短概览，不再整串 JSON 刷屏。"""
    if value is None or value == "":
        return "—"
    parsed = parse_maybe_json(value)
    if parsed is None or parsed == "":
        return "—"
    if _is_machine_status(parsed):
        return format_machine_status(parsed)
    if isinstance(parsed, list):
        full = _short(parsed)
        if len(full) <= 120:
            return full
        head = ", ".join(_short(v) for v in parsed[:4])
        return f"[{head} …]（共 {len(parsed)} 项）"
    if isinstance(parsed, dict):
        entries = list(parsed.items())
        scalars = [
            f"{k}={_short(v)}"
            for k, v in entries
            if v is None or isinstance(v, (str, int, float, bool))
        ][:3]
        if not scalars:
            return f"对象（{len(entries)} 个字段）"
        return f"{'，'.join(scalars)} 等 {len(entries)} 个字段" if len(entries) > 3 else "，".join(scalars)
    return str(parsed)


def format_report_expected(value: Any) -> str:
    if value is None or value == "":
        return ""
    parsed = parse_maybe_json(value)
    if parsed is None or parsed == "":
        return ""
    if isinstance(parsed, list):
        return _short(parsed)
    return format_report_actual(parsed)


def format_item_expected(item: dict[str, Any]) -> str:
    """整项期望值：实测是机器状态快照时不存在对应单一判据，不显示残留的旧期望值。"""
    if _is_machine_status(parse_maybe_json(item.get("actual"))):
        return ""
    return format_report_expected(item.get("expected"))


def summary_sentences(text: Any) -> list[str]:
    raw = str(text if text is not None else "").strip()
    if not raw:
        return []
    parts = [s.strip() for s in re.split(r"[；。\n]+", raw) if s.strip()]
    return parts or [raw]


def _is_point_label(label: str) -> bool:
    return "逐点" in label or "走位记录" in label or "采样记录" in label


def _is_prompt_label(label: str) -> bool:
    return label in ("人工确认", "手动点动调节", "人工输入") or label.startswith("运行收尾")


def _is_summary_label(label: str) -> bool:
    if _is_point_label(label) or _is_prompt_label(label):
        return False
    return bool(re.search(r"拟合|脉冲|校验结果|补偿结果|测量结果|测试结果|回差与局部鼓包|周期纹波|起点.*记录|基准记录", label))


def _print_value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return format_report_actual(value)
    return str(value)


def item_print_sections(item: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """打印输出分组：(kind, 标题, 行列表)。所有打印行都保留（供 PDF 完整留档），只改变组织与断句。"""
    entries = [
        e for e in (item.get("prints") or [])
        if isinstance(e, dict) and str(e.get("label") or "") not in HIDDEN_PRINT_LABELS
    ]
    attempts = int(item.get("attempts") or 0)

    def line_of(entry: dict[str, Any], with_label: bool) -> str:
        text = _print_value_text(entry.get("value"))
        attempt = int(entry.get("attempt") or 0)
        if attempts > 1 and attempt:
            text += f"（第 {attempt} 次）"
        label = str(entry.get("label") or "").strip()
        return f"{label} = {text}" if with_label and label else text

    sections: list[tuple[str, str, list[str]]] = []
    point_groups: dict[str, list[str]] = {}
    normal_items: list[tuple[str, str]] = []
    prompts: list[str] = []
    for entry in entries:
        label = str(entry.get("label") or "").strip()
        if _is_point_label(label):
            point_groups.setdefault(label, []).append(line_of(entry, False))
        elif _is_prompt_label(label):
            prompts.append(line_of(entry, True))
        elif _is_summary_label(label):
            sections.append(("summary", label or "结果摘要", summary_sentences(_print_value_text(entry.get("value")))))
        else:
            normal_items.append((label, line_of(entry, True)))

    # 保持普通打印与摘要相对顺序中的可读性：摘要在前、普通测量打印紧跟、逐点与提示在后
    ordered_summary = [s for s in sections if s[0] == "summary"]
    normal_blocks = [("normal", "", [line]) for _, line in normal_items]
    point_blocks = [("points", f"{label}（共 {len(lines)} 条）", lines) for label, lines in point_groups.items()]
    prompt_blocks = [("prompt", f"操作提示与收尾记录（共 {len(prompts)} 条）", prompts)] if prompts else []
    return ordered_summary + normal_blocks + point_blocks + prompt_blocks


def _criterion_text(operator: str, expected: Any) -> str:
    sym = _OP_SYMBOLS.get(operator, operator or "判定")
    if operator in ("truthy", "exists"):
        return sym
    if operator == "between" and isinstance(expected, list) and len(expected) == 2:
        return f"∈ [{_short(expected[0])}, {_short(expected[1])}]"
    return f"{sym} {_short(expected)}".strip()


def summarize_assertions(assertions: Any) -> list[str]:
    """断言明细压成按判据聚合的中文摘要行，不再输出大段原始 JSON。"""
    if not isinstance(assertions, list) or not assertions:
        return []
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in assertions:
        if not isinstance(raw, dict):
            continue
        label = str(raw.get("label") or "").strip() or str(raw.get("message") or "").strip()
        expr = str(raw.get("expr") or "").strip()
        operator = str(raw.get("operator") or "").strip()
        criterion = _criterion_text(operator, raw.get("expected"))
        if operator == "between":
            anon_kind = "区间判定"
        elif operator in ("equals", "not_equals"):
            anon_kind = "相等判定"
        elif operator in ("gt", "gte", "lt", "lte"):
            anon_kind = "阈值比较"
        else:
            anon_kind = "断言检查"
        name = label or expr or anon_kind
        key = (label or expr, operator, json.dumps(raw.get("expected"), ensure_ascii=False, sort_keys=True) if operator else "")
        g = groups.setdefault(key, {"name": name, "criterion": criterion, "n": 0, "ok": 0, "nums": [], "all_num": True, "vals": []})
        g["n"] += 1
        passed = raw.get("passed") if isinstance(raw.get("passed"), bool) else raw.get("ok")
        if passed is not False:
            g["ok"] += 1
        av = raw.get("actual")
        if _is_num(av):
            g["nums"].append(float(av))
        else:
            g["all_num"] = False
            txt = _short(av)
            if txt not in g["vals"] and len(g["vals"]) < 3:
                g["vals"].append(txt)

    lines = []
    for g in groups.values():
        if g["nums"]:
            lo, hi = min(g["nums"]), max(g["nums"])
            num_txt = _fmt_num(lo) if lo == hi else f"{_fmt_num(round(lo, 6))} ~ {_fmt_num(round(hi, 6))}"
            actual_txt = num_txt if g["all_num"] else f"{num_txt}（另含非数值：{' / '.join(g['vals']) or '—'}）"
        else:
            actual_txt = " / ".join(g["vals"]) or "—"
        if g["n"] == 1:
            verdict = "通过" if g["ok"] == 1 else "未通过"
        else:
            verdict = f"通过 {g['ok']}/{g['n']}"
        lines.append(f"• {g['name']}：判据 {g['criterion']}，实测 {actual_txt}（{verdict}）")
    return lines
