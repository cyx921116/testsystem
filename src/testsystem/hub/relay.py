"""云端汇总服务的上报接口：厂内 Hub 把主数据变更日志上报到所属站点。

测试数据（运行包、烧录、老化、审计）走与厂内 Hub 相同的 ``/api/v1/ingest/*``（见 ingest.py），
这里只有主数据一条：站点在云端只有它的 Hub 这一个写入方，所以不做版本冲突判定，
直接按变更日志把站点库追平（``master.apply_relayed_changes``）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import master
from .context import HubContext
from .devices import SITE_WIDE, device_dependency


class UplinkChange(BaseModel):
    """一条主数据变更：版本号、实体、键、操作与实体当前内容。"""

    revision: int = Field(ge=1)
    entity: str = Field(pattern="^(product|station|flow|repair)$")
    key: str = Field(min_length=1, max_length=120)
    op: str = Field(default="upsert", pattern="^(upsert|delete)$")
    changed_at: str = Field(default="", max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


class UplinkMasterPayload(BaseModel):
    """一批主数据变更：since 是 Hub 的游标，latest 是 Hub 当前最新版本（仅供排查）。"""

    since: int = Field(default=0, ge=0)
    latest: int = Field(default=0, ge=0)
    changes: list[UplinkChange] = Field(default_factory=list, max_length=2000)


def create_relay_router(ctx: HubContext) -> APIRouter:
    """构建 /api/v1/uplink 路由（只有站点接入账号可用）。"""
    router = APIRouter(prefix="/api/v1/uplink", tags=["Hub 云端上报"])
    require_device = device_dependency(ctx.identity)

    @router.post("/master")
    def uplink_master(payload: UplinkMasterPayload, device: Any = Depends(require_device)) -> dict[str, Any]:
        """接收一批主数据变更并写入所属站点库；重复、乱序、重发都安全。"""
        if device["station_code"] != SITE_WIDE:
            raise HTTPException(403, "只有站点接入账号可以上报主数据")
        db = ctx.data_for(device["site_code"])
        changes = [change.model_dump() for change in payload.changes]
        if not changes:
            return {"ok": True, "applied": 0, "skipped": 0, "applied_to": int(payload.since), "latest": 0}
        result = master.apply_relayed_changes(db, changes)
        highest = max(int(change["revision"]) for change in changes)
        return {
            "ok": True,
            "applied": result["applied"],
            "skipped": result["skipped"],
            "failed": result["failed"],
            "applied_to": highest,
            "latest": result["latest"],
        }

    return router
