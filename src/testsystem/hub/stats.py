"""统计页接口：老化、烧录、测试项（含 SPC）、工站效率、操作日志、SN 追溯。

每个接口都按 ``range``（today / 24h / 7d / 30d）、``product``、``station`` 筛选，云端角色另有 ``site``。
做法与看板一致：逐站点算成原始统计（只有能相加的计数）→ 合并 → 输出时才算比率与排行，
所以不会出现“对各站点的百分比取平均”这种数。

结果缓存几秒（与看板同一套 ``ResultCache``），页面每几秒刷新一次不必每次重算。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..utils import _utc_text, utc_now
from .config import utc_offset_minutes
from .context import HubContext
from .dashboard import aging_keep_days
from .stats_aging import compute_aging, empty_aging
from .stats_aging import metric_series, prune_pass_cycles, render_aging
from .stats_aging import prepare_for_merge as prepare_aging
from .stats_audit import compute_console, compute_terminal, empty_audit, render_audit
from .stats_camera import query_camera_rows, render_camera
from .stats_common import ResultCache, merge_parts, merge_raw, range_bounds, valid_range
from .stats_duration import merge_duration_parts, query_duration, render_duration
from .stats_flash import compute_flash, empty_flash, render_flash
from .stats_flash import prepare_for_merge as prepare_flash
from .stats_items import compute_items, empty_items, render_items
from .stats_stations import compute_activity, compute_tests, render_stations
from .stats_trace import trace_sn

#: 一个站点都没有时各接口的“空结果”（输出层对全 0 的原始统计照常出全 0 的页面数据）
_EMPTY = {"aging": empty_aging, "flash": empty_flash, "items": empty_items}


def _nothing(_bounds: dict[str, Any]) -> dict[str, Any]:
    """一个站点都没有时的空统计：工站效率的输出层对缺的键按 0 处理。"""
    return {}


def create_stats_router(ctx: HubContext) -> APIRouter:
    """构建统计路由（/api/hub/stats/* 与 /api/hub/sn/{sn}，所有登录用户可查）。"""
    router = APIRouter(prefix="/api/hub", tags=["Hub 统计"])
    cache = ResultCache()

    def merged(site: str, empty: Any, bounds: dict[str, Any], compute: Any) -> dict[str, Any]:
        """逐站点调用 ``compute(站点编号, 数据库)`` 得到原始统计并合并；一个站点都没有时用 ``empty``。"""
        parts = [compute(code, data) for code, data, _storage in ctx.targets(site)]
        return merge_parts(parts) if parts else empty(bounds)

    def meta(result: dict[str, Any], bounds: dict[str, Any], **filters: Any) -> dict[str, Any]:
        """补上每个统计接口共有的筛选条件、统计区间与生成时间。"""
        return {
            **result, **filters, "generated_at": utc_now(),
            "period": {"since": _utc_text(bounds["since"]), "until": _utc_text(bounds["until"])},
        }

    def scope(
        range: str, product: str, station: str, site: str
    ) -> tuple[str, str, str, str, int, dict[str, Any]]:
        """规范化四个公共查询参数，返回 (range, product, station, site, 时区偏移, 统计区间)。"""
        range_name = valid_range(range)
        offset_minutes = utc_offset_minutes()
        bounds = range_bounds(range_name, datetime.now(UTC), offset_minutes)
        return range_name, product.strip(), station.strip(), site.strip(), offset_minutes, bounds

    @router.get("/stats/aging")
    def aging(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """老化统计：台数与良率、轮次通过率、按任务 / 产品 / 工站、失败原因、首个失败轮次分布、趋势。

        按看板设置里“老化通过轮次明细保留天数”清理过期的通过轮次（每库每天最多一次；0 = 永久保留）。
        """
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        key = ("aging", range_name, product, station, site, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached

        def compute(code: str, data: Any) -> dict[str, Any]:
            prune_pass_cycles(data, aging_keep_days(data))
            part = compute_aging(data, bounds, product, station)
            prepare_aging(part, code)
            return part

        result = render_aging(merged(site, _EMPTY["aging"], bounds, compute), bounds, offset_minutes)
        result["site"] = site
        return cache.put(key, meta(result, bounds, range=range_name, product=product, station=station))

    @router.get("/stats/aging/metrics")
    def aging_metrics(
        station: str = Query(max_length=64),
        job: str = Query(max_length=64),
        channel: int | None = Query(default=None, ge=1, le=1024),
        points: int = Query(default=200, ge=10, le=2000),
        rows: int = Query(default=5000, ge=10, le=20000),
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """一个老化任务（或其中一个通道）最近若干轮的监控变量：每个变量的统计值、趋势序列与停机限值。"""
        code, data, _storage = ctx.pick(site)
        result = metric_series(data, station.strip(), job.strip(), channel, points=points, rows=rows)
        return {**result, "site": code, "generated_at": utc_now()}

    @router.get("/stats/flash")
    def flash(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """烧录统计：烧录记录与烧录台任务的成功率、平均耗时、排队时长，按固件 / 后端 / 目标 / 产品 / 工站 / 操作员。"""
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        key = ("flash", range_name, product, station, site, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached

        def compute(code: str, data: Any) -> dict[str, Any]:
            part = compute_flash(data, bounds, product, station)
            prepare_flash(part, code)
            return part

        result = render_flash(merged(site, _EMPTY["flash"], bounds, compute), bounds, offset_minutes)
        result["site"] = site
        return cache.put(key, meta(result, bounds, range=range_name, product=product, station=station))

    @router.get("/stats/items")
    def items(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
        item: str = Query(default="", max_length=128),
    ) -> dict[str, Any]:
        """测试项统计。不带 ``item``：全部测试项的通过率 / 耗时 / 重试率排行（含 SPC 概要）；
        带上 ``item``：这一个测试项的明细（均值趋势、±3σ 带、规格限、样本序列、失败原因）。
        """
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        name = item.strip()
        key = ("items", range_name, product, station, site, name, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached
        raw = merged(
            site, _EMPTY["items"], bounds,
            lambda code, data: compute_items(data, bounds, product, station, name),
        )
        result = render_items(raw, bounds, offset_minutes, name)
        result["site"] = site
        return cache.put(key, meta(result, bounds, range=range_name, product=product, station=station))

    @router.get("/stats/sn-duration")
    def sn_duration(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
        flow_uid: str = Query(default="", max_length=128),
    ) -> dict[str, Any]:
        """整机时长统计：区间内把全部测试项完整跑完的 SN 机器的整机耗时、时长分布、按流程与按 SN 汇总。

        复用 ``测试项分析``（items）功能权限；可另传 ``flow_uid`` 只看某一套测试流程。
        """
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        flow = flow_uid.strip()
        key = ("sn-duration", range_name, product, station, site, flow, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached
        parts = [
            query_duration(data, bounds, product, station, code)
            for code, data, _storage in ctx.targets(site)
        ]
        raw = merge_duration_parts(parts)
        result = render_duration(raw["flow_names"], raw["rows"], flow, truncated=raw["truncated"])
        result["site"] = site
        return cache.put(
            key, meta(result, bounds, range=range_name, product=product, station=station, flow_uid=flow)
        )

    @router.get("/stats/camera")
    def camera(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
        prefix: str = Query(default="摄像头测试", max_length=64),
        failure_limit: int = Query(default=24, ge=1, le=100),
    ) -> dict[str, Any]:
        """摄像头专项统计：整组最终通过率 / 一次通过率 FPY / 失败率、各步失败率与耗时、
        工站 / 操作员 / 产品对比、Pillow 画质指标分布与失败抓图墙（``prefix`` 指定测试项名称前缀）。"""
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        clean_prefix = prefix.strip() or "摄像头测试"
        key = ("camera", range_name, product, station, site, clean_prefix, failure_limit, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached
        combined: list[dict[str, Any]] = []
        storages: dict[str, Any] = {}
        for code, data, storage in ctx.targets(site):
            combined.extend(query_camera_rows(data, bounds, product, station, clean_prefix, code))
            storages[code] = storage
        result = render_camera(combined, storages, bounds, offset_minutes, clean_prefix, failure_limit=failure_limit)
        result["site"] = site
        return cache.put(key, meta(result, bounds, range=range_name, product=product, station=station))

    @router.get("/stats/stations")
    def stations(
        range: str = Query(default="today", max_length=8),
        product: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """工站效率：每台终端的在线 / 有活 / 利用率、在测 / 调试 / 老化 / 烧录时长、测试量、良率与节拍。

        活动时长来自终端心跳，只有厂内 Hub 上有（云端 ``activity_supported`` 为 false，各项为空）。
        """
        range_name, product, station, site, offset_minutes, bounds = scope(range, product, station, site)
        key = ("stations", range_name, product, station, site, offset_minutes)
        cached = cache.get(key)
        if cached is not None:
            return cached

        def compute(code: str, data: Any) -> dict[str, Any]:
            part = compute_tests(data, bounds, product, station)
            for entry in part["tests"]:
                entry["site"] = code
            if not ctx.cloud:
                # 工站活动时长（心跳累计）只在厂内 Hub 的账号库里；云端不转发心跳
                part["activity"] = compute_activity(ctx.identity, bounds, station)
            return part

        result = render_stations(merged(site, _nothing, bounds, compute), bounds, offset_minutes, supported=not ctx.cloud)
        result["site"] = site
        return cache.put(key, meta(result, bounds, range=range_name, product=product, station=station))

    @router.get("/stats/audit")
    def audit(
        range: str = Query(default="today", max_length=8),
        username: str = Query(default="", max_length=64),
        action: str = Query(default="", max_length=64),
        q: str = Query(default="", max_length=64),
        source: str = Query(default="all", pattern="^(all|terminal|console)$"),
        limit: int = Query(default=100, ge=1, le=500),
        logins: bool = False,
        site: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        """操作日志：终端上报的与控制台上的操作日志——次数、按操作 / 账号 / 工站、失败（被拒绝）排行、事件列表。

        登录成功的记录默认不计（``logins=true`` 才带上）；登录失败照算。
        ``site`` 指定站点时（云端不存在的站点返回 404）：终端审计只统计该站点的日志；``console_audit`` 是不归属具体站点的
        控制台全局日志，仅在未指定 ``site`` 且 ``source != "terminal"`` 时并入，指定 ``site`` 时返回的就是该站点范围的记录。
        """
        range_name, _product, _station, site, offset_minutes, bounds = scope(range, "", "", site)
        ctx.targets(site)  # 校验未知站点（云端不存在的 site 抛 404）
        username, action, keyword = username.strip(), action.strip(), q.strip()
        key = ("audit", site, range_name, username, action, keyword, source, limit, offset_minutes, logins)
        cached = cache.get(key)
        if cached is not None:
            return cached
        raw: dict[str, Any] = {}
        if source != "console":
            raw = merged(
                site, empty_audit, bounds,
                lambda code, data: compute_terminal(
                    data, bounds, username=username, action=action, q=keyword, site=code, limit=limit,
                    include_logins=logins,
                ),
            )
        if source != "terminal" and not site:
            merge_raw(
                raw,
                compute_console(
                    ctx.identity, bounds, username=username, action=action, q=keyword, limit=limit,
                    include_logins=logins,
                ),
            )
        result = render_audit(raw, bounds, offset_minutes, limit=limit)
        result["site"] = site
        result["source"] = source
        result["logins"] = logins
        return cache.put(key, meta(result, bounds, range=range_name, site=site, username=username, action=action, q=keyword))

    @router.get("/sn/{sn}")
    def trace(sn: str, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """SN 追溯：扫码、测试、烧录、老化、维修、调试的时间线与各类明细（SN 精确匹配）。

        云端角色不指定站点时逐站点查找，命中的站点各出一份。
        """
        number = sn.strip()
        if not number or len(number) > 128:
            raise HTTPException(422, "SN 不能为空，且不超过 128 个字符")
        sites = [item for item in (trace_sn(data, number, site=code) for code, data, _storage in ctx.targets(site)) if item]
        if not sites:
            raise HTTPException(404, f"没有找到 SN {number} 的任何记录")
        return {"sn": number, "generated_at": utc_now(), "sites": sites}

    return router
