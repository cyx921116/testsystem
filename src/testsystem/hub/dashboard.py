"""看板统计：测试量、良率、一次通过率、产能、维修、失效项排行与趋势，以及各数据类的概况。

口径（一次测试 = 一份正式报告；单步调试不产生报告；回收站里的报告不计）：

- 良率       = 通过次数 / 总次数
- 一次通过率 = 首测即合格的「SN + 流程」数 / 已测「SN + 流程」数
- 产出       = 统计期内**首次测试**的「SN + 流程」数（同一台产品在同一流程上只算一台）
- 返修（自动）= 首测不合格的「SN + 流程」数；之后出现过合格记录的算“复测合格”
- 维修（登记）= 维修记录里的台数、修复 / 报废数与工时

“是否首测”看的是全部历史而不只是统计区间：昨天首测失败、今天复测的，算今天的一次复测。
被操作员人为终止的测试（``aborted``）和带执行错误的测试（``abnormal``）在终端上是失败报告，
这里单独数出来，不另算一套良率。

其它数据类（调试、MES 上传、扫码预检、烧录、老化、工站活动时长、按操作员 / 流程 / 小时）在
``dashboard_parts`` 里算，同样是“原始计数 → 跨站点合并 → 输出时才算比率”。

统计日按 ``[hub] utc_offset_minutes`` 换算——服务器可以部署在任何时区，“今日”始终按产线本地时间算。

云端角色支持 ``?site=``：逐站点计算后合并；比率一律由合并后的计数重算，不对各站点的百分比取平均。
SQL 只用 SQLite 与 PostgreSQL 都支持的写法（换存储实现时这一层不用重写）。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from ..utils import _utc_text, utc_now
from .config import utc_offset_minutes
from .context import HubContext
from .dashboard_parts import activity_view, compute_extra, empty_extra, render_extra, station_activity
from .stats_common import (
    CACHE_TTL_S,
    CLOCK_SKEW_TOLERANCE,
    COUNT_KEYS,
    RANGES,
    REPAIR_COUNT_KEYS,
    ResultCache,
    add,
    bucket_case,
    bucket_labels,
    count_item,
    data_generation,
    filter_clause,
    first_attempt,
    later_pass,
    master_names,
    merge_raw,
    ranked,
    range_bounds,
    ratio,
    valid_range,
    zero,
)

#: 失效项排行最多列几项
FAIL_RANKING_LIMIT = 10
#: 每个失效项最多带几个产品型号
FAIL_RANKING_PRODUCTS = 4
#: 实时结果最多带几条
LATEST_LIMIT = 14
#: 按操作员 / 按流程最多列几行
BREAKDOWN_LIMIT = 50

__all__ = ["RANGES", "CACHE_TTL_S", "range_bounds", "compute", "merge", "render", "daily_target"]


# ---------- 单个站点库的统计 ----------


def _aggregate(
    db: Any, bounds: dict[str, Any], product: str, station: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """一次分组查询得到区间内的全部计数：合计、按桶、按工站 / 产品。

    返回（合计, {桶下标: 计数}, {维度值: 计数}）；其中 by 是 {"station": {...}, "product": {...}} 两张表。
    """
    buckets, params = bucket_case(bounds, "r", "finished_at")
    filter_sql, filter_params = filter_clause(product, station, "r")
    rows = db.all(
        f"SELECT {buckets} AS bucket, r.station_code, r.product_model, r.status, "
        f"({first_attempt('r')}) AS is_first, COUNT(*) AS n, AVG(r.duration_ms) AS avg_ms "
        f"FROM reports r WHERE r.deleted_at IS NULL AND r.finished_at >= ? AND r.finished_at < ?{filter_sql} "
        f"GROUP BY 1, 2, 3, 4, 5",
        (*params, _utc_text(bounds["since"]), _utc_text(bounds["until"]), *filter_params),
    )
    totals: dict[str, Any] = zero(COUNT_KEYS)
    trend: dict[int, dict[str, Any]] = {}
    by: dict[str, dict[str, dict[str, Any]]] = {"station": {}, "product": {}}
    for row in rows:
        item = count_item(row["status"] == "PASS", bool(row["is_first"]), int(row["n"]), float(row["avg_ms"] or 0))
        add(totals, item, COUNT_KEYS)
        bucket = int(row["bucket"])
        if 0 <= bucket < bounds["count"]:
            add(trend.setdefault(bucket, zero(COUNT_KEYS)), item, COUNT_KEYS)
        for dimension, value in (("station", row["station_code"]), ("product", row["product_model"])):
            add(by[dimension].setdefault(str(value), zero(COUNT_KEYS)), item, COUNT_KEYS)
    return totals, trend, by


def _uph(db: Any, now: datetime, product: str, station: str) -> int:
    """最近 1 小时的产出：首次测试的「SN + 流程」数。"""
    filter_sql, filter_params = filter_clause(product, station, "r")
    row = db.one(
        f"SELECT COUNT(*) AS n FROM reports r WHERE r.deleted_at IS NULL AND r.finished_at >= ? AND r.finished_at < ? "
        f"AND ({first_attempt('r')}){filter_sql}",
        (_utc_text(now - timedelta(hours=1)), _utc_text(now + CLOCK_SKEW_TOLERANCE), *filter_params),
    )
    return int(row["n"]) if row else 0


def _auto_repairs(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, Any]:
    """返修（自动）：首测不合格的台数，以及其中之后有过合格记录的台数。"""
    filter_sql, filter_params = filter_clause(product, station, "f")
    row = db.one(
        f"SELECT COUNT(*) AS n, COALESCE(SUM({later_pass('f')}), 0) AS fixed FROM reports f "
        f"WHERE f.deleted_at IS NULL AND f.status = 'FAIL' AND f.finished_at >= ? AND f.finished_at < ? "
        f"AND ({first_attempt('f')}){filter_sql}",
        (_utc_text(bounds["since"]), _utc_text(bounds["until"]), *filter_params),
    )
    return {"rework": int(row["n"]) if row else 0, "fixed": int(row["fixed"] or 0) if row else 0}


def _manual_repairs(
    db: Any, bounds: dict[str, Any], product: str, station: str
) -> tuple[dict[str, Any], dict[str, int]]:
    """维修登记：台数、修复 / 报废 / 处理中、工时合计与不良代码计数。"""
    filter_sql, filter_params = filter_clause(product, station)
    since, until = _utc_text(bounds["since"]), _utc_text(bounds["until"])
    totals: dict[str, Any] = zero(REPAIR_COUNT_KEYS)
    for row in db.all(
        f"SELECT result, COUNT(*) AS n, AVG(minutes) AS avg_minutes FROM repairs "
        f"WHERE deleted_at IS NULL AND created_at >= ? AND created_at < ?{filter_sql} GROUP BY result",
        (since, until, *filter_params),
    ):
        count = int(row["n"])
        totals["total"] += count
        totals[{"FIXED": "fixed", "SCRAP": "scrap"}.get(str(row["result"]), "pending")] += count
        totals["minutes_sum"] += float(row["avg_minutes"] or 0) * count
    defects = {
        str(row["defect_code"]): int(row["n"])
        for row in db.all(
            f"SELECT defect_code, COUNT(*) AS n FROM repairs WHERE deleted_at IS NULL AND defect_code <> '' "
            f"AND created_at >= ? AND created_at < ?{filter_sql} GROUP BY defect_code ORDER BY n DESC LIMIT 20",
            (since, until, *filter_params),
        )
    }
    return totals, defects


def _fail_ranking(db: Any, bounds: dict[str, Any], product: str, station: str) -> dict[str, dict[str, Any]]:
    """失效项排行：失败报告里自己失败的测试项（“前序失败、本项未执行”的不算）。"""
    filter_sql, filter_params = filter_clause(product, station, "r")
    ranking: dict[str, dict[str, Any]] = {}
    for row in db.all(
        f"SELECT i.item_name, r.product_model, COUNT(*) AS n FROM test_items i JOIN reports r ON r.run_id = i.run_id "
        f"WHERE r.deleted_at IS NULL AND r.status = 'FAIL' AND r.finished_at >= ? AND r.finished_at < ? "
        f"AND i.status = 'FAIL' AND i.skipped = 0 AND i.message NOT LIKE '%未执行%'{filter_sql} "
        f"GROUP BY i.item_name, r.product_model ORDER BY n DESC LIMIT 300",
        (_utc_text(bounds["since"]), _utc_text(bounds["until"]), *filter_params),
    ):
        name = str(row["item_name"] or "未命名测试项")
        entry = ranking.setdefault(name, {"name": name, "count": 0, "products": set()})
        entry["count"] += int(row["n"])
        entry["products"].add(str(row["product_model"]))
    return ranking


def _latest(db: Any, product: str, station: str) -> list[dict[str, Any]]:
    filter_sql, filter_params = filter_clause(product, station)
    return [
        {
            "report_no": row["report_no"],
            "sn": row["sn"],
            "product_model": row["product_model"],
            "station_code": row["station_code"],
            "status": row["status"],
            "finished_at": row["finished_at"],
            "flow_uid": row["flow_uid"] or "",
        }
        for row in db.all(
            f"SELECT report_no, sn, product_model, station_code, status, finished_at, flow_uid FROM reports "
            f"WHERE deleted_at IS NULL{filter_sql} ORDER BY finished_at DESC, report_no DESC LIMIT ?",
            (*filter_params, LATEST_LIMIT),
        )
    ]


def compute(
    db: Any,
    *,
    range_name: str = "today",
    now: datetime | None = None,
    offset_minutes: int | None = None,
    product: str = "",
    station: str = "",
) -> dict[str, Any]:
    """一个站点库的原始统计（全部是计数，跨站点合并时直接相加，比率在输出时再算）。"""
    now = now or datetime.now(UTC)
    bounds = range_bounds(range_name, now, offset_minutes)
    product, station = product.strip(), station.strip()

    totals, trend, by = _aggregate(db, bounds, product, station)
    previous, _trend, _by = _aggregate(
        db, {**bounds, "since": bounds["since"] - (bounds["until"] - bounds["since"]), "until": bounds["since"]},
        product, station,
    )
    # 主数据里有、统计期内没产出的工站 / 产品也要列出来（看板上显示为 0，而不是凭空消失）
    stations = master_names(db, "stations", "name", "line", "station_type")
    products = master_names(db, "products", "name")
    by_station = [
        {**counts, "station_code": code, **stations.get(code, {"name": code, "line": "", "station_type": ""})}
        for code, counts in by["station"].items()
    ]
    by_station += [
        {**zero(COUNT_KEYS), "station_code": code, **info} for code, info in stations.items() if code not in by["station"]
    ]
    by_product = [
        {**counts, "product_model": code, "name": products.get(code, {}).get("name") or code}
        for code, counts in by["product"].items()
    ]
    by_product += [
        {**zero(COUNT_KEYS), "product_model": code, "name": info["name"]} for code, info in products.items()
        if code not in by["product"]
    ]

    manual, defects = _manual_repairs(db, bounds, product, station)
    return {
        "totals": totals,
        "previous": previous,
        "trend": [trend.get(index, zero(COUNT_KEYS)) for index in range(bounds["count"])],
        "by_station": by_station,
        "by_product": by_product,
        "uph": _uph(db, now, product, station),
        "auto": _auto_repairs(db, bounds, product, station),
        "manual": manual,
        "defects": defects,
        "fail_ranking": _fail_ranking(db, bounds, product, station),
        "latest": _latest(db, product, station),
        "code_names": {row["code"]: row["name"] for row in db.all("SELECT code, name FROM repair_codes")},
        # 各数据类的概况（调试 / MES / 扫码 / 烧录 / 老化 / 按小时 / 按操作员 / 按流程）
        "extra": compute_extra(db, bounds, product, station, DEFAULT_OFFSET if offset_minutes is None else offset_minutes),
        # 工站活动时长只在厂内 Hub 的账号库里，由路由并进来（云端没有心跳数据）
        "activity": {},
    }


#: compute 拿不到配置里的时区偏移时用的默认值（路由总是传真实值，这里只兜底）
DEFAULT_OFFSET = 480


def merge(parts: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """合并多个站点的原始统计：计数相加；按工站 / 产品的明细各带站点编号，不跨站点合并同名编号。"""
    merged: dict[str, Any] = {
        "totals": zero(COUNT_KEYS),
        "previous": zero(COUNT_KEYS),
        "trend": [],
        "by_station": [],
        "by_product": [],
        "uph": 0,
        "auto": {"rework": 0, "fixed": 0},
        "manual": zero(REPAIR_COUNT_KEYS),
        "defects": {},
        "fail_ranking": {},
        "latest": [],
        "code_names": {},
        # 扩展块先摆好全 0 的骨架：一个站点都没有时（云端刚部署）输出层同样有东西可读
        "extra": empty_extra(),
        "activity": {},
    }
    for site, part in parts:
        add(merged["totals"], part["totals"], COUNT_KEYS)
        add(merged["previous"], part["previous"], COUNT_KEYS)
        if not merged["trend"]:
            merged["trend"] = [zero(COUNT_KEYS) for _ in part["trend"]]
        for index, bucket in enumerate(part["trend"]):
            add(merged["trend"][index], bucket, COUNT_KEYS)
        merged["by_station"].extend({**item, "site": site} for item in part["by_station"])
        merged["by_product"].extend({**item, "site": site} for item in part["by_product"])
        merged["uph"] += part["uph"]
        add(merged["auto"], part["auto"], ("rework", "fixed"))
        add(merged["manual"], part["manual"], REPAIR_COUNT_KEYS)
        for code, count in part["defects"].items():
            merged["defects"][code] = merged["defects"].get(code, 0) + count
        for name, entry in part["fail_ranking"].items():
            target = merged["fail_ranking"].setdefault(name, {"name": name, "count": 0, "products": set()})
            target["count"] += entry["count"]
            target["products"] |= entry["products"]
        merged["latest"].extend({**item, "site": site} for item in part["latest"])
        merged["code_names"].update(part["code_names"])
        merge_raw(merged["extra"], part["extra"])
        merge_raw(merged["activity"], part.get("activity") or {})
    merged["latest"].sort(key=lambda item: (str(item["finished_at"]), str(item["report_no"])), reverse=True)
    merged["latest"] = merged["latest"][:LATEST_LIMIT]
    return merged


def _rates(counts: dict[str, Any]) -> dict[str, Any]:
    """计数 → 带“良率 / 一次通过率 / 平均节拍 / 产出”的一行。"""
    tests = counts.get("tests") or 0
    first_total = counts.get("first_total") or 0
    return {
        "tests": tests,
        "passed": counts.get("passed") or 0,
        "failed": counts.get("failed") or 0,
        "retests": counts.get("retests") or 0,
        "units": first_total,
        "yield": ratio(counts.get("passed") or 0, tests),
        "fpy": ratio(counts.get("first_pass") or 0, first_total),
        "avg_duration_ms": (round(counts.get("duration_sum") or 0) // tests) if tests else 0,
    }


def render(
    raw: dict[str, Any], *, range_name: str, product: str, station: str,
    now: datetime, offset_minutes: int, daily_target: int = 0,
) -> dict[str, Any]:
    """原始统计 → 看板接口的输出（这一层才出现百分比）。"""
    bounds = range_bounds(range_name, now, offset_minutes)
    kpis = _rates(raw["totals"])
    previous = _rates(raw["previous"])
    is_today = range_name == "today" and daily_target > 0
    kpis["uph"] = int(raw["uph"])
    kpis["daily_target"] = int(daily_target) if is_today else None
    kpis["achievement"] = ratio(kpis["units"], daily_target) if is_today else None
    kpis["aborted"] = raw["extra"]["abnormal"]["aborted"]
    kpis["abnormal"] = raw["extra"]["abnormal"]["abnormal"]
    auto, manual = raw["auto"], raw["manual"]
    defects = sorted(raw["defects"].items(), key=lambda item: (-item[1], item[0]))[:FAIL_RANKING_LIMIT]
    ranking = sorted(raw["fail_ranking"].values(), key=lambda entry: (-entry["count"], entry["name"]))[:FAIL_RANKING_LIMIT]
    repaired = manual["total"] or 0

    def with_activity(item: dict[str, Any]) -> dict[str, Any]:
        """给一行工站明细补上活动时长与利用率（没有心跳数据时各项为 None）。"""
        view = activity_view(raw["activity"], str(item["station_code"]))
        run_time_s = round((item.get("duration_sum") or 0) / 1000)
        return {
            **_rates(item), "run_time_s": run_time_s,
            **{key: item.get(key, "") for key in ("station_code", "name", "line", "station_type", "site")},
            **view,
        }

    return {
        "range": range_name,
        "product": product,
        "station": station,
        "offset_minutes": offset_minutes,
        "generated_at": utc_now(),
        "period": {"since": _utc_text(bounds["since"]), "until": _utc_text(bounds["until"])},
        "kpis": kpis,
        "previous": {"tests": previous["tests"], "yield": previous["yield"], "fpy": previous["fpy"], "units": previous["units"]},
        "trend": {
            "granularity": bounds["granularity"],
            "labels": bucket_labels(bounds, offset_minutes),
            "points": [_rates(bucket) for bucket in raw["trend"]],
        },
        "by_station": sorted(
            (with_activity(item) for item in raw["by_station"]),
            key=lambda item: (-item["units"], str(item["station_code"])),
        ),
        "by_product": sorted(
            (
                {**_rates(item), **{key: item.get(key, "") for key in ("product_model", "name", "site")}}
                for item in raw["by_product"]
            ),
            key=lambda item: (-item["units"], str(item["product_model"])),
        ),
        "by_operator": [
            {**_rates(item), "operator": item["key"], "debug_runs": item["debug_runs"]}
            for item in ranked(raw["extra"]["by_operator"], by="tests", limit=BREAKDOWN_LIMIT)
        ],
        "by_flow": [
            {**_rates(item), "flow_uid": item["key"], "name": item.get("name", ""), "debug_runs": item["debug_runs"]}
            for item in ranked(raw["extra"]["by_flow"], by="tests", limit=BREAKDOWN_LIMIT)
        ],
        "fail_ranking": [
            {**entry, "products": sorted(entry["products"])[:FAIL_RANKING_PRODUCTS]} for entry in ranking
        ],
        "repairs": {
            "auto": {
                "rework": auto["rework"],
                "fixed": auto["fixed"],
                "unfixed": auto["rework"] - auto["fixed"],
                "fix_rate": ratio(auto["fixed"], auto["rework"]),
            },
            "manual": {
                "total": repaired,
                "fixed": manual["fixed"],
                "scrap": manual["scrap"],
                "pending": manual["pending"],
                "fix_rate": ratio(manual["fixed"], repaired),
                "avg_minutes": round(manual["minutes_sum"] / repaired) if repaired else 0,
                "defects": [
                    {"code": code, "name": raw["code_names"].get(code, code), "count": count} for code, count in defects
                ],
            },
        },
        "latest": raw["latest"],
        **render_extra(raw["extra"]),
    }


# ---------- 看板设置 ----------

SETTING_KEY = "dashboard"


def daily_target(db: Any) -> int:
    """日产能目标（台；0 = 未设置，看板不显示达成率）。"""
    try:
        return max(0, int((db.setting(SETTING_KEY, None) or {}).get("daily_target") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def aging_keep_days(db: Any) -> int:
    """老化“通过”轮次明细的保留天数（0 = 永久保留）。台档案（aging_segments）不受影响，良率统计不丢。"""
    try:
        return max(0, int((db.setting(SETTING_KEY, None) or {}).get("aging_pass_keep_days") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def dashboard_settings(db: Any) -> dict[str, Any]:
    return {"daily_target": daily_target(db), "aging_pass_keep_days": aging_keep_days(db)}


def save_dashboard_settings(db: Any, updates: dict[str, Any]) -> dict[str, Any]:
    """保存看板设置：没传的项保留原值。"""
    current = db.setting(SETTING_KEY, None)
    current = dict(current) if isinstance(current, dict) else {}
    for key in ("daily_target", "aging_pass_keep_days"):
        if key in updates:
            current[key] = max(0, int(updates[key]))
    db.save_setting(SETTING_KEY, current)
    return dashboard_settings(db)


class DashboardSettingsPayload(BaseModel):
    """看板设置：日产能目标（台）、老化通过轮次明细保留天数（0 = 永久）。"""

    daily_target: int | None = Field(default=None, ge=0, le=10000000)
    aging_pass_keep_days: int | None = Field(default=None, ge=0, le=3650)


# ---------- 路由 ----------


def create_dashboard_router(ctx: HubContext) -> APIRouter:
    """构建看板统计路由（/api/hub/dashboard 与看板设置）。"""
    router = APIRouter(prefix="/api/hub", tags=["Hub 看板"])
    cache = ResultCache()

    @router.get("/dashboard/settings")
    def get_settings() -> dict[str, Any]:
        """看板设置。"""
        return dashboard_settings(ctx.identity)

    @router.put("/dashboard/settings")
    def put_settings(payload: DashboardSettingsPayload) -> dict[str, Any]:
        """保存看板设置（需 ``system`` 功能；未授权的请求在鉴权中间件里就被拦下）。"""
        result = save_dashboard_settings(ctx.identity, payload.model_dump(exclude_none=True))
        cache.clear()
        return result

    @router.get("/dashboard")
    def dashboard(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """看板数据：指标卡（含上一周期对比）、趋势、按工站 / 产品 / 操作员 / 流程 / 小时、失效项排行、
        维修、MES、扫码、调试、烧录、老化与实时结果。

        云端角色不指定站点时合并全部站点（各站点分别计算后相加，比率由合计重算）。

        ``data_revision`` 是算这份看板时的统计数据代数：控制台拿它和实时状态里的代数比，
        不一致说明有新数据刚到，立刻再拉一次。
        """
        range_name = valid_range(range)
        now = datetime.now(UTC)
        offset_minutes = utc_offset_minutes()
        product, station, site = product.strip(), station.strip(), site.strip()
        key = (range_name, product, station, site, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached
        # 先记下代数再算：算的过程中有新数据落库时，这份结果仍按旧代数返回，控制台会再拉一次
        revision = data_generation()

        targets = ctx.targets(site)
        parts = []
        for code, data, _storage in targets:
            part = compute(data, range_name=range_name, now=now, offset_minutes=offset_minutes, product=product, station=station)
            if not ctx.cloud:
                # 工站活动时长（心跳累计）只在厂内 Hub 的账号库里；云端不转发心跳
                part["activity"] = station_activity(
                    ctx.identity, range_bounds(range_name, now, offset_minutes), station
                )
            parts.append((code, part))
        # 产能目标是厂内 Hub 自己的设置；云端各站点口径不同，不合并
        target = 0 if ctx.cloud else max(daily_target(data) for _code, data, _storage in targets)
        result = render(
            merge(parts), range_name=range_name, product=product, station=station, now=now,
            offset_minutes=offset_minutes, daily_target=target,
        )
        result["site"] = site
        result["data_revision"] = revision
        return cache.put(key, result)

    return router
