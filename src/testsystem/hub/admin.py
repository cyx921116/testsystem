"""Hub 管理接口：总览、设备/站点管理、报告查询、主数据列表、云端上报。

这些接口只给浏览器用户用（会话 Cookie，由 Hub 中间件统一按功能目录裁决，见 features.py），
与设备侧 /api/v1 的 Bearer token 完全分开；管理员可把所有非账号管理类权限分配给工程师或操作工。

厂内 Hub 与云端汇总服务共用：查询类接口在云端多一个 ``?site=`` 参数，省略表示扫全部站点；
设备管理只属于厂内 Hub，站点管理只属于云端，云端上报的配置接口只属于厂内 Hub。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..backup import BackupError
from ..hubsync.client import HubError
from ..utils import _utc_text, attachment_headers
from ..version import APP_VERSION
import json
import re
from . import devices as device_service
from .config import site_code
from .devices import SITE_WIDE
from .features import has_feature
from .storage import ArtifactStorage


class DevicePayload(BaseModel):
    """创建设备请求：工站编号 + 显示名。"""

    station_code: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=120)


class DeviceIdentityPayload(BaseModel):
    """指派终端身份：绑定工站 / 别名 / 脚本下发范围（all=全量 / station=仅本工站）。"""

    station_code: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=120)
    flow_scope: str = Field(default="all", pattern="^(all|station)$")


class PolicyTemplatePayload(BaseModel):
    """全局策略模板：Hub 下发给终端的执行策略默认值（终端工程师可本机覆盖）。"""

    template: dict[str, Any] = Field(default_factory=dict)


class EnabledPayload(BaseModel):
    """启用/停用设备或站点接入。"""

    enabled: bool


class SitePayload(BaseModel):
    """新增站点请求：站点编号 + 显示名。"""

    code: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=120)


class SiteNamePayload(BaseModel):
    """修改站点显示名。"""

    name: str = Field(min_length=1, max_length=120)


class UplinkConfigPayload(BaseModel):
    """保存云端上报配置：没传的字段保持原值（token 不回显，留空表示不改）。"""

    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=300)
    token: str | None = Field(default=None, max_length=200)
    interval_seconds: int | None = Field(default=None, ge=5, le=600)
    timeout_seconds: int | None = Field(default=None, ge=3, le=300)
    verify_tls: bool | None = None


class BackfillPayload(BaseModel):
    """补传历史报告：days 为 0 表示全部。"""

    days: int = Field(default=0, ge=0, le=3650)
    limit: int = Field(default=5000, ge=1, le=20000)


def _online_cutoff(minutes: int = 5) -> str:
    """在线判定截止时间：最近 N 分钟内有握手的设备/站点算在线。"""
    return _utc_text(datetime.now(UTC) - timedelta(minutes=minutes))


def _recent_cutoff() -> str:
    """「近 24 小时」的起点。"""
    return _utc_text(datetime.now(UTC) - timedelta(hours=24))


def _site_metrics(db: Any, storage: ArtifactStorage, recent_since: str) -> dict[str, Any]:
    """一个站点（厂内 Hub 就是它自己）的概览数字。"""
    latest = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")["revision"]
    recent = db.one(
        "SELECT COUNT(*) AS count, COALESCE(SUM(status = 'PASS'), 0) AS passed FROM reports "
        "WHERE deleted_at IS NULL AND finished_at >= ?",
        (recent_since,),
    )
    return {
        "master": {
            "products": db.one("SELECT COUNT(*) AS count FROM products WHERE deleted_at IS NULL")["count"],
            "stations": db.one("SELECT COUNT(*) AS count FROM stations WHERE deleted_at IS NULL")["count"],
            "flows": db.one("SELECT COUNT(*) AS count FROM flows WHERE deleted_at IS NULL")["count"],
            "latest_revision": int(latest),
        },
        "reports": {
            "count": db.one("SELECT COUNT(*) AS count FROM reports WHERE deleted_at IS NULL")["count"],
            "bytes": storage.total_bytes(),
            "recent": int(recent["count"]),
            "recent_pass": int(recent["passed"]),
        },
        "runs": db.one("SELECT COUNT(*) AS count FROM test_runs")["count"],
        "flash_records": db.one("SELECT COUNT(*) AS count FROM flash_records")["count"],
        "aging_cycles": db.one("SELECT COUNT(*) AS count FROM aging_cycles")["count"],
        "audit_logs": db.one("SELECT COUNT(*) AS count FROM audit_logs")["count"],
    }


def _list_sites(db: Any, cutoff: str) -> list[dict[str, Any]]:
    """云端站点列表：注册表 + 各自的接入账号状态。"""
    rows = db.all(
        "SELECT s.code, s.name, s.created_at, d.device_id, d.app_version, d.last_seen_at, d.enabled "
        "FROM sites s LEFT JOIN devices d ON d.site_code = s.code AND d.station_code = ? ORDER BY s.code",
        (SITE_WIDE,),
    )
    return [
        {
            "code": row["code"],
            "name": row["name"],
            "created_at": row["created_at"],
            "device_id": row["device_id"] or "",
            "app_version": row["app_version"] or "",
            "last_seen_at": row["last_seen_at"],
            "enabled": bool(row["enabled"]),
            "online": bool(row["enabled"]) and bool(row["last_seen_at"]) and row["last_seen_at"] >= cutoff,
        }
        for row in rows
    ]


def _report_item(row: Any, site: str) -> dict[str, Any]:
    return {
        "site": site,
        "report_no": row["report_no"],
        "run_id": row["run_id"],
        "station": row["station_code"],
        "sn": row["sn"],
        "product_model": row["product_model"],
        "status": row["status"],
        "summary": row["summary_json"],
        "bytes": row["artifact_bytes"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "received_at": row["received_at"],
    }


def _manager(ctx: Any) -> Any:
    if ctx.uplink is None:
        raise HTTPException(404, "云端汇总服务不需要配置上报")
    return ctx.uplink


def _call(action: Any) -> Any:
    """执行上报管理动作，把配置/连接类错误转成 422（页面直接显示原因）。"""
    try:
        return action()
    except HubError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def create_admin_router(ctx: Any) -> APIRouter:
    """构建 /api/hub 管理路由。"""
    router = APIRouter(prefix="/api/hub", tags=["Hub 管理"])

    @router.get("/overview")
    def overview(site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """管理页总览：设备/站点在线数、主数据数量、报告数量与存储占用。

        厂内 Hub 返回自己这一个库的数字；云端 ``?site=`` 指定站点时返回该站点的明细，
        省略时返回各站点明细（``by_site``）与合计（``totals``）。
        """
        cutoff = _online_cutoff()
        recent_since = _recent_cutoff()
        by_site: dict[str, Any] = {}
        for code, database, storage in ctx.targets(site):
            by_site[code] = _site_metrics(database, storage, recent_since)
        if not ctx.cloud:
            metrics = by_site[""]
            devices_total = ctx.identity.one("SELECT COUNT(*) AS count FROM devices")["count"]
            devices_online = ctx.identity.one(
                "SELECT COUNT(*) AS count FROM devices WHERE enabled = 1 AND last_seen_at >= ?", (cutoff,)
            )["count"]
            return {
                "role": "hub",
                "hub_version": APP_VERSION,
                "site_code": site_code(),
                "devices": {"total": devices_total, "online": devices_online},
                **metrics,
            }
        sites = _list_sites(ctx.identity, cutoff)
        totals: dict[str, Any] = {"sites": len(sites), "online": sum(1 for item in sites if item["online"])}
        # 合计行包含主数据（流程/产品/工站与主数据版本）：页面直接读 totals.master，缺了会整块报错（第四轮 BUG-24）
        master_totals: dict[str, Any] = {"flows": 0, "products": 0, "stations": 0, "latest_revision": 0}
        for metrics in by_site.values():
            for key in ("flows", "products", "stations"):
                master_totals[key] += int(metrics["master"][key])
            master_totals["latest_revision"] = max(
                master_totals["latest_revision"], int(metrics["master"]["latest_revision"])
            )
            totals["reports"] = totals.get("reports", 0) + metrics["reports"]["count"]
            totals["reports_bytes"] = totals.get("reports_bytes", 0) + metrics["reports"]["bytes"]
            totals["reports_recent"] = totals.get("reports_recent", 0) + metrics["reports"]["recent"]
            totals["reports_recent_pass"] = totals.get("reports_recent_pass", 0) + metrics["reports"]["recent_pass"]
            for key in ("runs", "flash_records", "aging_cycles", "audit_logs"):
                totals[key] = totals.get(key, 0) + metrics[key]
        totals["master"] = master_totals
        return {
            "role": "cloud",
            "hub_version": APP_VERSION,
            "site_code": site,
            "sites": sites,
            "by_site": by_site,
            "totals": totals,
        }

    if not ctx.cloud:
        # ---------- 设备管理（厂内 Hub） ----------

        @router.get("/devices")
        def list_devices() -> list[dict[str, Any]]:
            """设备列表（不含 token）。"""
            return device_service.list_devices(ctx.identity, site_code())

        @router.post("/devices", status_code=201)
        def create_device(payload: DevicePayload) -> dict[str, Any]:
            """创建设备并返回一次性 token（同一工站可创建多台设备，各自独立 token）。"""
            try:
                device, token = device_service.create_device(ctx.identity, payload.station_code, payload.name, site_code())
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return {"device": device, "token": token}

        @router.put("/devices/{station_code}/identity")
        def update_device_identity(
            station_code: str,
            payload: DeviceIdentityPayload,
            device_pk: int | None = Query(default=None, gt=0),
            device_id: str = Query(default="", max_length=64),
        ) -> dict[str, Any]:
            """指派终端身份：绑定工站 / 终端别名 / 脚本下发范围。

            工站必须在主数据里且启用（同工站可绑多台终端）；改动即生效——
            终端在下一个心跳（≤15 秒）拿到指派，断链的终端重连握手时对齐。
            """
            master = ctx.data_for(site_code())
            station = master.one("SELECT code, enabled FROM stations WHERE code = ?", (payload.station_code,))
            if station is None or not station["enabled"]:
                raise HTTPException(422, f"目标工站 {payload.station_code} 不存在或已停用：先到「产品与工站」登记并启用")
            try:
                device = device_service.update_identity(
                    ctx.identity,
                    station_code,
                    site_code(),
                    device_pk=device_pk,
                    device_id=device_id,
                    new_station_code=payload.station_code,
                    name=payload.name,
                    flow_scope=payload.flow_scope,
                )
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return device

        @router.get("/policy-template")
        def get_policy_template() -> dict[str, Any]:
            """全局策略模板：Hub 下发给终端的执行策略默认值。"""
            raw = ctx.identity.setting("policy_template")
            template = json.loads(raw) if raw else {}
            return {"template": template, "revision": int(ctx.identity.setting("policy_template_revision") or 0)}

        @router.put("/policy-template")
        def save_policy_template(payload: PolicyTemplatePayload) -> dict[str, Any]:
            """保存全局策略模板：值逐项校验（与终端本机设置同一套约束），保存即在下个心跳下发。"""
            allowed = {"sn_pattern", "max_retests", "sn_hub_guard", "sn_offline_policy", "max_parallel_tests"}
            template = {key: payload.template[key] for key in allowed if key in payload.template}
            if "sn_pattern" in template:
                try:
                    re.compile(str(template["sn_pattern"]))
                except re.error as exc:
                    raise HTTPException(422, f"SN 正则表达式无效：{exc}") from exc
            if "max_retests" in template:
                try:
                    value = int(template["max_retests"])
                except (TypeError, ValueError) as exc:
                    raise HTTPException(422, "失败复测次数上限必须是 0–20 的整数") from exc
                if not 0 <= value <= 20:
                    raise HTTPException(422, "失败复测次数上限必须是 0–20 的整数")
                template["max_retests"] = value
            if "max_parallel_tests" in template:
                try:
                    value = int(template["max_parallel_tests"])
                except (TypeError, ValueError) as exc:
                    raise HTTPException(422, "最大并行测试数必须是 1–32 的整数") from exc
                if not 1 <= value <= 32:
                    raise HTTPException(422, "最大并行测试数必须是 1–32 的整数")
                template["max_parallel_tests"] = value
            if "sn_offline_policy" in template and template["sn_offline_policy"] not in ("local", "allow", "forbid"):
                raise HTTPException(422, "离线 SN 策略仅支持 local / allow / forbid")
            if "sn_hub_guard" in template:
                template["sn_hub_guard"] = bool(template["sn_hub_guard"])
            revision = int(ctx.identity.setting("policy_template_revision") or 0) + 1
            ctx.identity.save_setting("policy_template", json.dumps(template, ensure_ascii=False))
            ctx.identity.save_setting("policy_template_revision", revision)
            return {"ok": True, "template": template, "revision": revision}

        @router.post("/devices/{station_code}/token")
        def rotate_token(
            station_code: str,
            device_pk: int | None = Query(default=None, gt=0),
            device_id: str = Query(default="", max_length=64),
        ) -> dict[str, Any]:
            """重置某一台设备 token：旧 token 立即失效并解除该行绑定（不影响同工站其它终端）。"""
            try:
                device, token = device_service.rotate_token(
                    ctx.identity, station_code, site_code(), unbind=True,
                    device_pk=device_pk, device_id=device_id or None,
                )
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            return {"device": device, "token": token}

        @router.put("/devices/{station_code}/enabled")
        def set_enabled(
            station_code: str,
            payload: EnabledPayload,
            device_pk: int | None = Query(default=None, gt=0),
            device_id: str = Query(default="", max_length=64),
        ) -> dict[str, Any]:
            """启用/停用某一台设备。"""
            try:
                return device_service.set_enabled(
                    ctx.identity, station_code, payload.enabled, site_code(),
                    device_pk=device_pk, device_id=device_id or None,
                )
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    else:
        # ---------- 站点管理（云端） ----------

        @router.get("/sites")
        def list_sites() -> list[dict[str, Any]]:
            """站点列表（含接入账号的在线状态，不含 token）。"""
            return _list_sites(ctx.identity, _online_cutoff())

        @router.post("/sites", status_code=201)
        def create_site(payload: SitePayload) -> dict[str, Any]:
            """新增站点并生成它的接入 token（一次性，复制到该厂 Hub 的「云端上报」页）。"""
            try:
                account, token = device_service.create_site(ctx.identity, payload.code, payload.name)
            except ValueError as exc:
                raise HTTPException(409 if "已经存在" in str(exc) else 422, str(exc)) from exc
            # 站点的数据目录现在就建好：管理页可以马上切到这个站点看（空库）
            ctx.data_for(payload.code.strip())
            return {"site": account, "token": token}

        @router.post("/sites/{site_code}/token")
        def rotate_site_token(site_code: str) -> dict[str, Any]:
            """重置站点接入 token：旧 token 立即失效，需要重新填到该厂的 Hub 上。"""
            try:
                account, token = device_service.rotate_token(ctx.identity, SITE_WIDE, site_code)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            return {"site": account, "token": token}

        @router.put("/sites/{site_code}/enabled")
        def set_site_enabled(site_code: str, payload: EnabledPayload) -> dict[str, Any]:
            """启用/停用站点的接入账号（停用后该厂的 Hub 上报会被拒绝，已上报的数据保留）。"""
            try:
                return device_service.set_enabled(ctx.identity, SITE_WIDE, payload.enabled, site_code)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

        @router.put("/sites/{site_code}")
        def rename_site(site_code: str, payload: SiteNamePayload) -> dict[str, Any]:
            """修改站点显示名。"""
            try:
                return device_service.rename_site(ctx.identity, site_code, payload.name)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

    # ---------- 报告 ----------

    @router.get("/reports")
    def list_reports(
        sn: str = Query(default="", max_length=120),
        station: str = Query(default="", max_length=64),
        status: str = Query(default="", max_length=16),
        site: str = Query(default="", max_length=64),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """报告查询：按 SN/工站/结果过滤，按结束时间倒序。

        云端不指定站点时跨全部站点查询：各站点各取前 ``offset + limit`` 条，合并后再排序分页
        （站点数量是个位数到十几，合并的代价可以忽略）。
        """
        where = ["deleted_at IS NULL"]
        params: list[Any] = []
        if sn.strip():
            where.append("sn LIKE ?")
            params.append(f"%{sn.strip()}%")
        if station.strip():
            where.append("station_code = ?")
            params.append(station.strip())
        if status.strip():
            where.append("status = ?")
            params.append(status.strip().upper())
        clause = " AND ".join(where)
        total = 0
        merged: list[tuple[str, Any]] = []
        fetch = min(offset + limit, 2000)
        for code, database, _storage in ctx.targets(site):
            total += database.one(f"SELECT COUNT(*) AS count FROM reports WHERE {clause}", tuple(params))["count"]
            rows = database.all(
                f"SELECT report_no, run_id, station_code, sn, product_model, status, summary_json, "
                f"artifact_bytes, started_at, finished_at, received_at FROM reports WHERE {clause} "
                f"ORDER BY finished_at DESC, report_no DESC LIMIT ?",
                tuple(params) + (fetch,),
            )
            merged.extend((code, row) for row in rows)
        merged.sort(key=lambda pair: (str(pair[1]["finished_at"] or ""), str(pair[1]["report_no"])), reverse=True)
        return {"total": total, "items": [_report_item(row, code) for code, row in merged[offset : offset + limit]]}

    @router.get("/reports/{report_no}/download")
    def download_report(
        report_no: str, request: Request, site: str = Query(default="", max_length=64)
    ) -> Response:
        """下载完整报告 JSON（从 artifacts 解压后返回）。

        云端不指定站点时在各站点里找：只有一个站点有就返回它，多个站点都有同一个报告号
        则要求带上 ``?site=``（列表里的下载链接都带）。回收站里的报告只有具备 ``reports_trash``
        功能的账号能下载（与控制台一致），其他用户当它不存在。报告文件按库里存的 ``artifact_path`` 读。
        """
        can_trash = has_feature(request.state.user, "reports_trash")
        matches: list[tuple[str, ArtifactStorage, str]] = []
        for code, database, storage in ctx.targets(site):
            row = database.one("SELECT artifact_path, deleted_at FROM reports WHERE report_no = ?", (report_no,))
            if row is not None and (can_trash or not row["deleted_at"]):
                matches.append((code, storage, str(row["artifact_path"] or "")))
        if not matches:
            raise HTTPException(404, "报告不存在")
        if len(matches) > 1:
            raise HTTPException(409, f"多个站点都有报告 {report_no}，请指定站点（?site=站点编号）")
        try:
            content = matches[0][1].read_report(matches[0][2])
        except FileNotFoundError as exc:
            raise HTTPException(410, f"报告 {report_no} 的文件已经不在服务器上") from exc
        except (OSError, EOFError) as exc:
            raise HTTPException(500, f"报告文件读取失败：{exc}") from exc
        return Response(
            content=content,
            media_type="application/json",
            headers=attachment_headers(f"{report_no}.json", "report.json"),
        )

    # ---------- 主数据 ----------

    @router.get("/master")
    def master(site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """主数据列表：产品、工站、流程（含版本与 revision）；云端不指定站点时列出全部站点。"""
        products: list[dict[str, Any]] = []
        stations: list[dict[str, Any]] = []
        flows: list[dict[str, Any]] = []
        for code, database, _storage in ctx.targets(site):
            products.extend(
                {**dict(row), "site": code}
                for row in database.all(
                    "SELECT code, name, spec, enabled, revision, updated_at, deleted_at FROM products ORDER BY code"
                )
            )
            stations.extend(
                {**dict(row), "site": code}
                for row in database.all(
                    "SELECT code, name, line, station_type, product_model, enabled, revision, updated_at, deleted_at "
                    "FROM stations ORDER BY code"
                )
            )
            flows.extend(
                {**dict(row), "site": code}
                for row in database.all(
                    "SELECT uid, name, product_model, station_code, version, enabled, revision, updated_at, deleted_at "
                    "FROM flows ORDER BY updated_at DESC"
                )
            )
        return {"products": products, "stations": stations, "flows": flows}

    @router.get("/batches")
    def batches(
        limit: int = Query(default=50, ge=1, le=200), site: str = Query(default="", max_length=64)
    ) -> list[dict[str, Any]]:
        """最近的上行批次（排障用）；云端不指定站点时合并全部站点。"""
        merged: list[dict[str, Any]] = []
        for code, database, _storage in ctx.targets(site):
            merged.extend(
                {**dict(row), "site": code}
                for row in database.all(
                    "SELECT station_code, batch_id, kind, event_count, received_at FROM ingest_batches "
                    "ORDER BY received_at DESC LIMIT ?",
                    (limit,),
                )
            )
        merged.sort(key=lambda row: str(row["received_at"] or ""), reverse=True)
        return merged[:limit]

    if not ctx.cloud:
        # ---------- 云端上报（厂内 Hub） ----------

        @router.get("/uplink")
        def uplink_status() -> dict[str, Any]:
            """云端上报状态：配置（不含 token）、连接、主数据游标、队列与最近错误。"""
            return _manager(ctx).status()

        @router.put("/uplink/config")
        def uplink_config(payload: UplinkConfigPayload) -> dict[str, Any]:
            """保存云端上报配置；启用时地址与 token 必须齐全。"""
            return _call(lambda: _manager(ctx).update_config(payload.model_dump(exclude_none=True)))

        @router.post("/uplink/test")
        def uplink_test() -> dict[str, Any]:
            """立即和云端握手，返回云端版本、所属站点。"""
            return _call(lambda: _manager(ctx).test_connection())

        @router.post("/uplink/sync")
        def uplink_sync() -> dict[str, Any]:
            """让上报线程立刻跑一轮。"""
            _manager(ctx).wake()
            return _manager(ctx).status()

        @router.post("/uplink/backfill")
        def uplink_backfill(payload: BackfillPayload | None = None) -> dict[str, Any]:
            """把还没有云端确认标记的历史报告加入上报队列（可重复执行）。"""
            body = payload or BackfillPayload()
            return _call(lambda: _manager(ctx).backfill(body.days, body.limit))

        @router.get("/uplink/errors")
        def uplink_errors(limit: int = Query(default=100, ge=1, le=500)) -> list[dict[str, Any]]:
            """上报失败列表。"""
            return _manager(ctx).list_errors(limit)

        @router.delete("/uplink/errors/{error_id}")
        def dismiss_uplink_error(error_id: int) -> dict[str, str]:
            """忽略一条上报失败记录。"""
            if not _manager(ctx).dismiss_error(error_id):
                raise HTTPException(404, "上报失败记录不存在（可能已被忽略或已清理）")
            return {"message": "已忽略"}

        # ---------- 数据维护：备份 / 立即清理（终端同款能力；需 system 功能，默认仅管理员、可由管理员分配） ----------

        @router.get("/backup")
        def list_backups() -> list[dict[str, Any]]:
            """备份列表（新的在前）：名字、大小、时间、是否自动备份。"""
            return ctx.backups.list()

        @router.post("/backup", status_code=201)
        def create_backup() -> dict[str, Any]:
            """立即创建一份备份（hub.db 在线备份 + 固件仓，服务运行中即可进行）。"""
            try:
                return ctx.backups.create()
            except BackupError as exc:
                raise HTTPException(422, str(exc)) from exc

        @router.get("/backup/{name}/download")
        def download_backup(name: str) -> FileResponse:
            """下载备份文件（建议存到 U 盘或网盘，别只留在本机）。"""
            try:
                path = ctx.backups.path(name)
            except BackupError as exc:
                raise HTTPException(404, str(exc)) from exc
            if not path.is_file():
                raise HTTPException(404, "备份文件不存在")
            return FileResponse(path, filename=path.name, media_type="application/zip")

        @router.delete("/backup/{name}")
        def delete_backup(name: str) -> dict[str, str]:
            """删除一份备份。"""
            try:
                ctx.backups.delete(name)
            except BackupError as exc:
                raise HTTPException(404, str(exc)) from exc
            return {"message": "备份已删除"}

        @router.post("/maintenance/purge")
        def run_maintenance() -> dict[str, Any]:
            """立即执行一轮维护：清理超期的老化通过轮次与操作日志，按设置自动备份。"""
            return ctx.maintenance.run_once()

    return router
