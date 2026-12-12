"""统计接口共用的小工具：时间范围、筛选条件、分桶、缓存。

看板（dashboard）和各统计页（stats_*）都用这里的函数，口径只有一份：

- 统计区间 ``range``：today / 24h / 7d / 30d，左闭右开；“今日”“最近 7 天”按产线本地时间算，
  服务器可以部署在任何时区（``[hub] utc_offset_minutes``）；
- 筛选：产品型号 ``product``、工站编号 ``station``，云端角色另有站点 ``site``；
- SQL 只用 SQLite 与 PostgreSQL 都支持的写法（换存储实现时这一层不用重写）。

原始统计（``compute`` 那一层的返回值）里只放“能相加的东西”：计数、时长合计、按维度值分组的字典。
比率、排序、截断都留到输出那一层（``render``），由跨站点合计后的数字重算。
"""
from __future__ import annotations

import math
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException

from ..utils import _utc_text
from .config import DEFAULT_UTC_OFFSET_MINUTES

RANGES = ("today", "24h", "7d", "30d")
#: 同一组筛选条件的统计结果缓存时长：看板每几秒刷新一次，不必每次都重算
CACHE_TTL_S = 8.0
#: 一个缓存实例最多记多少组筛选条件（各种筛选组合不会把内存撑大）
CACHE_MAX_ENTRIES = 32
#: 统计数据的“代数”：每有一批新数据落库就 +1。缓存项记下自己算出来时的代数，对不上就作废，
#: 看板与统计页不必等缓存按秒过期就能看到刚到的报告（上行接口跑在线程池里，用锁保证不丢计数）
_data_generation = 0
_data_generation_lock = threading.Lock()


def note_data_changed() -> None:
    """有新的统计数据落库：运行 / 烧录 / 老化 / 扫码 / 审计到达，维修与主数据变化，报告进回收站或恢复。
    调用后看板与各统计页的缓存全部作废。"""
    global _data_generation
    with _data_generation_lock:
        _data_generation += 1


def data_generation() -> int:
    """当前的统计数据代数。控制台看它变没变来判断有没有新数据到达（随实时状态接口每几秒带回一次）。"""
    with _data_generation_lock:
        return _data_generation


#: 终端时钟可能比服务器快：统计上界留出的容忍量
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)
#: 排行类默认最多列几项
RANKING_LIMIT = 10


def range_bounds(name: str, now: datetime | None = None, offset_minutes: int | None = None) -> dict[str, Any]:
    """统计区间的起止（UTC 时刻，左闭右开）、分桶粒度、步长与桶数。

    上界取“统计期的结束”而不是当前时刻：终端时钟比服务器快几秒时，刚上传的报告时间戳
    可能略晚于服务器的“现在”，按当前时刻截断会把它漏掉。
    """
    if name not in RANGES:
        raise HTTPException(422, f"range 只能是 {' / '.join(RANGES)}")
    now = now or datetime.now(UTC)
    offset = timedelta(minutes=DEFAULT_UTC_OFFSET_MINUTES if offset_minutes is None else offset_minutes)
    if name == "24h":
        start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        return {"since": start, "until": start + timedelta(hours=24), "granularity": "hour",
                "step": timedelta(hours=1), "count": 24}
    days = 1 if name == "today" else 7 if name == "7d" else 30
    local_start = (now + offset).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    start = local_start - offset
    return {"since": start, "until": start + timedelta(days=days), "granularity": "hour" if days == 1 else "day",
            "step": timedelta(hours=1) if days == 1 else timedelta(days=1), "count": 24 if days == 1 else days}


def valid_range(value: str) -> str:
    """规范化 range 参数（空值按 today；不合法抛 422）。"""
    name = (value or "").strip() or "today"
    if name not in RANGES:
        raise HTTPException(422, f"range 只能是 {' / '.join(RANGES)}")
    return name


def filter_clause(
    product: str = "", station: str = "", alias: str = "", station_column: str = "station_code"
) -> tuple[str, list[Any]]:
    """按产品 / 工站筛选的 SQL 片段与参数；alias 为空表示不带表别名。"""
    prefix = f"{alias}." if alias else ""
    clause, params = "", []
    if product:
        clause += f" AND {prefix}product_model = ?"
        params.append(product)
    if station:
        clause += f" AND {prefix}{station_column} = ?"
        params.append(station)
    return clause, params


def window_clause(column: str, bounds: dict[str, Any], alias: str = "") -> tuple[str, list[Any]]:
    """某一列落在统计区间内的条件（左闭右开）。"""
    prefix = f"{alias}." if alias else ""
    return f" AND {prefix}{column} >= ? AND {prefix}{column} < ?", [_utc_text(bounds["since"]), _utc_text(bounds["until"])]


def bucket_case(bounds: dict[str, Any], alias: str, column: str) -> tuple[str, list[Any]]:
    """趋势分桶：把 ``alias.column`` 落到 [0, 桶数) 的下标。

    按桶边界逐段判断，不依赖数据库的日期函数。返回 CASE 表达式与它的边界参数（每桶的起止）。
    """
    parts, params = ["CASE"], []
    for index in range(bounds["count"]):
        parts.append(f"WHEN {alias}.{column} >= ? AND {alias}.{column} < ? THEN {index}")
        params += [
            _utc_text(bounds["since"] + index * bounds["step"]),
            _utc_text(bounds["since"] + (index + 1) * bounds["step"]),
        ]
    parts.append("ELSE -1 END")
    return " ".join(parts), params


def bucket_labels(bounds: dict[str, Any], offset_minutes: int) -> list[str]:
    """趋势图横轴：每个桶换算成本地时间。"""
    offset = timedelta(minutes=offset_minutes)
    return [
        (bounds["since"] + index * bounds["step"] + offset).strftime("%H:%M" if bounds["granularity"] == "hour" else "%m-%d")
        for index in range(bounds["count"])
    ]


def local_day(moment: datetime, offset_minutes: int) -> str:
    """一个 UTC 时刻对应的本地日期（YYYY-MM-DD）。"""
    return (moment + timedelta(minutes=offset_minutes)).strftime("%Y-%m-%d")


def parse_moment(text: Any) -> datetime | None:
    """UTC ISO 时刻文本（2026-12-12T08:00:00Z 或 +00:00）→ 带时区的 datetime；没有或解析不了返回 None。"""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def gap_ms(start: Any, end: Any) -> int | None:
    """两个时刻之间有多少毫秒；任一缺失或解析不了返回 None（负数按 0 算）。"""
    begin, finish = parse_moment(start), parse_moment(end)
    if begin is None or finish is None:
        return None
    return max(0, round((finish - begin).total_seconds() * 1000))


def average(total: float, count: int) -> float:
    """合计 / 次数（保留 1 位小数）；没有数据时是 0——“还没烧过”的平均耗时显示 0 而不是报错。"""
    return round(total / count, 1) if count else 0.0


#: 一次测试的计数键：测试数 / 通过 / 失败 / 首测数 / 首测通过 / 复测数 / 耗时合计
COUNT_KEYS = ("tests", "passed", "failed", "first_total", "first_pass", "retests", "duration_sum")

#: 维修登记的计数键：台数 / 修复 / 报废 / 处理中 / 工时合计
REPAIR_COUNT_KEYS = ("total", "fixed", "scrap", "pending", "minutes_sum")


def first_attempt(alias: str) -> str:
    """该报告是同一「SN + 流程」的第一份正式测试（之前没有任何未删除的报告）。

    没有流程标识的老报告按工站归组；先后以 (started_at, report_no) 排序，同一毫秒的两份也能定序。
    片段里只引用表列，不带绑定参数。
    """
    return (
        f"NOT EXISTS (SELECT 1 FROM reports p WHERE p.sn = {alias}.sn "
        f"AND COALESCE(NULLIF(p.flow_uid, ''), p.station_code) = COALESCE(NULLIF({alias}.flow_uid, ''), {alias}.station_code) "
        f"AND p.deleted_at IS NULL AND p.report_no <> {alias}.report_no "
        f"AND (p.started_at < {alias}.started_at "
        f"OR (p.started_at = {alias}.started_at AND p.report_no < {alias}.report_no)))"
    )


def later_pass(alias: str) -> str:
    """同一「SN + 流程」在这份报告之后有过合格记录。"""
    return (
        f"EXISTS (SELECT 1 FROM reports p WHERE p.sn = {alias}.sn "
        f"AND COALESCE(NULLIF(p.flow_uid, ''), p.station_code) = COALESCE(NULLIF({alias}.flow_uid, ''), {alias}.station_code) "
        f"AND p.status = 'PASS' AND p.deleted_at IS NULL AND p.report_no <> {alias}.report_no "
        f"AND (p.started_at > {alias}.started_at OR (p.started_at = {alias}.started_at AND p.report_no > {alias}.report_no)))"
    )


def count_item(passed: bool, first: bool, count: int, avg_ms: float) -> dict[str, Any]:
    """一组同性质报告（同工站 / 同桶 / 同状态 / 同是否首测）的计数。"""
    return {
        "tests": count,
        "passed": count if passed else 0,
        "failed": 0 if passed else count,
        "first_total": count if first else 0,
        "first_pass": count if first and passed else 0,
        "retests": 0 if first else count,
        "duration_sum": float(avg_ms or 0) * count,
    }


def zero(keys: tuple[str, ...] = ()) -> dict[str, Any]:
    return {key: 0 for key in keys}


def add(target: dict[str, Any], source: dict[str, Any], keys: tuple[str, ...]) -> None:
    """把 source 里的几个计数加到 target 上。"""
    for key in keys:
        target[key] = (target.get(key) or 0) + (source.get(key) or 0)


def ratio(numerator: float, denominator: float) -> float | None:
    """百分比（保留 1 位小数）；分母为 0 时返回 None——“还没有数据”和“全部不合格”不是一回事。"""
    return round(numerator / denominator * 100, 1) if denominator else None


def merge_raw(target: Any, source: Any, *, extreme: str = "") -> Any:
    """把一个站点的原始统计并进合计：数字相加，字典递归合并，列表拼接，其余保留先到的值。

    两个例外：名为 ``min`` / ``max`` 的数字取极值（SPC 的最小值 / 最大值）；规格限（``lsl`` / ``usl`` /
    ``nominal``）各站点应当一致，保留先到的值而不是加起来。
    排行与截断由输出那一层处理；带站点编号的列表（各站点的明细不跨站点合并）在拼接前已经补上 site。
    """
    if isinstance(target, dict) and isinstance(source, dict):
        for key, value in source.items():
            if key in _EXTREME_KEYS:
                target[key] = merge_raw(target.get(key), value, extreme=key)
            elif key not in _SPEC_KEYS or target.get(key) is None:
                target[key] = merge_raw(target.get(key), value)
        return target
    if isinstance(target, list) and isinstance(source, list):
        return target + source
    if target is None:
        return source
    if _number(target) and _number(source):
        if extreme == "min":
            return min(target, source)
        if extreme == "max":
            return max(target, source)
        return target + source
    return target


#: 合并时取极值的键名
_EXTREME_KEYS = frozenset({"min", "max"})
#: 合并时保留先到值的键名（规格限）
_SPEC_KEYS = frozenset({"lsl", "usl", "nominal"})

#: 原始统计里“一个桶一条”的序列键：跨站点合并时按下标逐桶相加，而不是把两个列表接起来
SERIES_KEYS = ("trend", "item_trend")


def merge_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """把各站点的原始统计合成一份：``SERIES_KEYS`` 里的序列逐桶相加，其余按 ``merge_raw``。"""
    merged: dict[str, Any] = {}
    for part in parts:
        rest = part
        for key in SERIES_KEYS:
            series = part.get(key)
            if not isinstance(series, list) or not series or not all(isinstance(point, dict) for point in series):
                continue
            current = merged.get(key)
            if isinstance(current, list) and len(current) == len(series):
                for target, point in zip(current, series, strict=True):
                    merge_raw(target, point)
                rest = {name: value for name, value in rest.items() if name != key}
        merged = merge_raw(merged, rest)
    return merged


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def to_number(value: Any) -> float | None:
    """断言的实际值 / 期望值 → 数值；不是数（文本、布尔、空、NaN、Inf）返回 None。"""
    if _number(value):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def tag_site(raw: dict[str, Any], site: str, groups: dict[str, str]) -> None:
    """云端合并多个站点之前：这几个分组的键带上站点编号，每条明细记下 site。

    ``groups`` 是 {原始统计里的分组名: 该组每条明细里“维度值”的字段名}，例如
    ``{"by_product": "product_model"}``。各站点同名的产品 / 工站 / 操作员不合并成一条。
    """
    for group, name_field in groups.items():
        raw[group] = {
            f"{site}|{item[name_field]}": {**item, "site": site}
            for item in raw.get(group, {}).values()
        }


_DIGITS = re.compile(r"\d+(?:\.\d+)?")


def normalize_message(text: Any, width: int = 80) -> str:
    """把带具体数值的消息归成一类：数字换成 #、压掉多余空白（“实际 11.9”和“实际 12.3”算同一种失败）。"""
    collapsed = " ".join(_DIGITS.sub("#", str(text or "")).split())
    return collapsed[:width] if collapsed else "（无说明）"


def count_reasons(target: dict[str, dict[str, Any]], message: Any, count: int = 1) -> None:
    """按归一化后的消息累计失败原因，同时留一条原文做示例。"""
    key = normalize_message(message)
    entry = target.setdefault(key, {"count": 0, "example": str(message or "")[:200]})
    entry["count"] += count


def flow_names(db: Any, uids: list[str]) -> dict[str, str]:
    """流程 uid → 名称。流程之后被删了名字也还在（flows 是软删）；老报告没有 uid 的归不到流程上。"""
    names: dict[str, str] = {}
    for start in range(0, len(uids), 400):
        chunk = uids[start:start + 400]
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        for row in db.all(f"SELECT uid, name FROM flows WHERE uid IN ({placeholders})", tuple(chunk)):
            names[str(row["uid"])] = str(row["name"] or "")
    return names


def ranked(groups: dict[str, Any], *, by: str = "count", limit: int = RANKING_LIMIT) -> list[dict[str, Any]]:
    """{维度值: 计数或计数字典} → 按某个计数倒序的列表（同数按维度值排，输出稳定）。

    维度值放在 ``key`` 里；明细自己带 ``name``（比如流程名）时保留明细的，否则 ``name`` 也是维度值。
    """
    items = [
        {"key": name, "name": name, **(value if isinstance(value, dict) else {"count": value})}
        for name, value in groups.items()
    ]
    items.sort(key=lambda item: (-(item.get(by) or 0), str(item["key"])))
    return items[:limit]


def master_names(db: Any, table: str, *columns: str) -> dict[str, dict[str, str]]:
    """主数据（产品 / 工站）里未删除的条目：{编号: {字段: 值}}。没有这几张表的库上返回空。"""
    if table not in ("products", "stations") or not columns or any(not name.isidentifier() for name in columns):
        raise ValueError("只能查 products / stations 的字段")
    try:
        rows = db.all(f"SELECT code, {', '.join(columns)} FROM {table} WHERE deleted_at IS NULL")
    except Exception:
        return {}
    return {str(row["code"]): {name: str(row[name] or "") for name in columns} for row in rows}


class ResultCache:
    """按查询条件缓存几秒：看板每几秒刷新一次，不必每次都重算。

    最多记 ``max_entries`` 组条件；线程安全（请求跑在线程池里）。命中时返回原结果并带上
    ``cache_age_s``，页面能看出这是几秒前算的。期间有新数据落库（``note_data_changed``）的缓存项
    立即作废，不必等到过期。

    缓存项按**开始算之前**的代数登记，而不是算完那一刻的：算的过程中（约 0.1 秒）如果有新数据落库，
    这份结果多半没算进去，登记成最新就会被当作最新再缓存若干秒（看板上表现为一次测试结束后数字
    晚几秒才跳）。按旧代数登记，下一次请求自然重算。
    """

    def __init__(self, ttl: float = CACHE_TTL_S, max_entries: int = CACHE_MAX_ENTRIES):
        self.ttl = float(ttl)
        self.max_entries = max(2, int(max_entries))
        # 条目: (算出来的时刻, 开始算时的统计数据代数, 结果)
        self._entries: dict[Any, tuple[float, int, dict[str, Any]]] = {}
        self._lock = threading.Lock()
        # 本线程最近一次未命中的 (键, 当时的代数)：同一线程里 get 未命中 → 计算 → put 是一次请求
        self._missed = threading.local()

    def get(self, key: Any) -> dict[str, Any] | None:
        """命中且未过期：返回缓存的值（带 cache_age_s）；否则 None。"""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                at, generation, value = entry
                age = time.monotonic() - at
                if age < self.ttl and generation == _data_generation:
                    return {**value, "cache_age_s": round(age, 1)}
                del self._entries[key]
        self._missed.key_generation = (key, data_generation())
        return None

    def put(self, key: Any, value: dict[str, Any]) -> dict[str, Any]:
        """记下结果并返回带 ``cache_age_s=0`` 的副本；满了先丢最旧的。"""
        missed = getattr(self._missed, "key_generation", None)
        generation = missed[1] if missed is not None and missed[0] == key else data_generation()
        with self._lock:
            if len(self._entries) >= self.max_entries and key not in self._entries:
                del self._entries[min(self._entries, key=lambda item: self._entries[item][0])]
            self._entries[key] = (time.monotonic(), generation, value)
        return {**value, "cache_age_s": 0}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
