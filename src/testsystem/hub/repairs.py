"""维修登记：不良代码、故障现象、原因、措施、更换物料、维修人与结果。

维修记录是主数据的一部分（``repairs`` 表 + 变更日志里的 ``repair`` 实体）：在主服务端上登记、修改、删除都经
``HubContext.apply``，所以会下发到各终端库，并随变更日志上报云端。看板的“维修统计”一半来自这里
（另一半是按复测记录自动算出的返修）。

查询所有登录用户可用；增删改要有“报告与维修”功能（中间件裁决）。云端汇总服务只读：
查询按站点可用，写一律 403。
"""
from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..utils import utc_now
from .console import _local_day_bounds, _username, require_writable
from .context import HubContext
from .master import REPAIR_RESULTS, entity_payload
from .stats_common import flow_names, master_names

#: 不良代码的写法：大写字母开头，字母 / 数字 / 下划线，最长 64 位（历史记录按它统计，是稳定标识）
_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
#: 跨站点合并时每个站点最多取多少条再合并排序
_FETCH_CAP = 2000


class RepairPayload(BaseModel):
    """维修登记请求体（新建时 sn 必填，其余都可留空；修改时只更新带上的字段）。"""

    sn: str = Field(default="", max_length=120)
    product_model: str = Field(default="", max_length=64)
    station_code: str = Field(default="", max_length=64)
    flow_uid: str = Field(default="", max_length=120)
    report_no: str = Field(default="", max_length=120)
    defect_code: str = Field(default="", max_length=64)
    phenomenon: str = Field(default="", max_length=2000)
    cause: str = Field(default="", max_length=2000)
    action: str = Field(default="", max_length=2000)
    parts: str = Field(default="", max_length=200)
    operator: str = Field(default="", max_length=200)
    result: str = Field(default="PENDING", pattern="^(FIXED|SCRAP|PENDING)$")
    minutes: int = Field(default=0, ge=0, le=100000)
    note: str = Field(default="", max_length=1000)


class RepairCodePayload(BaseModel):
    """一条不良代码：编码是稳定标识，名称只是显示。"""

    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    category: str = Field(default="", max_length=32)
    sort: int = Field(default=0, ge=0, le=9999)


class RepairCodesPayload(BaseModel):
    """不良代码字典的全量保存：没出现在 ``items`` 里的编码会被删掉（仍被维修记录引用的除外）。"""

    items: list[RepairCodePayload] = Field(default_factory=list, max_length=200)


def _require_dictionary_code(db: Any, code: str) -> str:
    """不良代码必须来自字典（登记页是下拉选择）：字典外/乱写的编码会让维修统计按故障码聚合出脏数据。

    返回 strip 后的编码；留空表示不选不良代码，放行。
    """
    code = str(code or "").strip()
    if code and db.one("SELECT 1 FROM repair_codes WHERE code = ?", (code,)) is None:
        raise HTTPException(422, f"不良代码 {code} 不在字典里，请先在「不良代码」里维护，或清空该字段")
    return code


def _names(db: Any) -> dict[str, dict[str, str]]:
    """编号 / 代码 → 显示名（产品、工站、不良代码；流程名按需另查）。"""
    return {
        "products": {code: entry["name"] for code, entry in master_names(db, "products", "name").items()},
        "stations": {code: entry["name"] for code, entry in master_names(db, "stations", "name").items()},
        "codes": {str(row["code"]): str(row["name"] or "") for row in db.all("SELECT code, name FROM repair_codes")},
        "flows": {},
    }


def _view(row: Any, site: str, names: dict[str, dict[str, str]]) -> dict[str, Any]:
    """维修行 → 接口输出（字段与主数据载荷一致，另带显示名）。"""
    item = entity_payload("repair", row)
    item.pop("deleted", None)
    return {
        **item,
        "defect_name": names["codes"].get(str(row["defect_code"] or ""), ""),
        "product_name": names["products"].get(str(row["product_model"] or ""), ""),
        "station_name": names["stations"].get(str(row["station_code"] or ""), ""),
        "flow_name": names["flows"].get(str(row["flow_uid"] or ""), ""),
        "updated_at": row["updated_at"],
        "site": site,
    }


def create_repairs_router(ctx: HubContext) -> APIRouter:
    """构建维修登记与不良代码路由（/api/repairs、/api/repair-codes）。"""
    router = APIRouter(prefix="/api", tags=["Hub 维修登记"])

    def load(repair_id: int, site: str) -> tuple[str, Any, Any]:
        """按 id 取一条维修登记：云端不指定站点时在各站点里找。"""
        matches = []
        for code, db, _storage in ctx.targets(site):
            row = db.one("SELECT * FROM repairs WHERE id = ? AND deleted_at IS NULL", (int(repair_id),))
            if row is not None:
                matches.append((code, db, row))
        if not matches:
            raise HTTPException(404, "维修记录不存在或已删除")
        if len(matches) > 1:
            raise HTTPException(409, f"多个站点都有编号为 {repair_id} 的维修记录，请指定站点（?site=站点编号）")
        return matches[0]

    def detail(repair_id: int, site: str) -> dict[str, Any]:
        code, db, row = load(repair_id, site)
        names = _names(db)
        names["flows"] = flow_names(db, [str(row["flow_uid"])] if row["flow_uid"] else [])
        return _view(row, code, names)

    def code_list(site: str) -> list[dict[str, Any]]:
        """不良代码字典（云端合并各站点）+ 每条被多少条未删除的维修记录用到。"""
        counts: dict[str, int] = {}
        codes: dict[str, dict[str, Any]] = {}
        for _site, db, _storage in ctx.targets(site):
            for row in db.all(
                "SELECT defect_code, COUNT(*) AS n FROM repairs WHERE deleted_at IS NULL GROUP BY defect_code"
            ):
                counts[str(row["defect_code"])] = counts.get(str(row["defect_code"]), 0) + int(row["n"])
            for row in db.all("SELECT code, name, category, sort, updated_at FROM repair_codes ORDER BY sort, code"):
                codes.setdefault(str(row["code"]), dict(row))
        return sorted(
            ({**entry, "in_use": counts.get(code, 0)} for code, entry in codes.items()),
            key=lambda entry: (int(entry["sort"]), str(entry["code"])),
        )

    @router.get("/repairs")
    def list_repairs(
        sn: str = Query(default="", max_length=120),
        product_model: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        result: str = Query(default="", max_length=16),
        defect_code: str = Query(default="", max_length=64),
        date_from: str = Query(default="", max_length=10),
        date_to: str = Query(default="", max_length=10),
        site: str = Query(default="", max_length=64),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """维修登记列表：按 SN / 型号 / 工站 / 结果 / 不良代码 / 登记日期筛选，按登记时间倒序分页。"""
        conditions = ["r.deleted_at IS NULL"]
        params: list[Any] = []
        if sn.strip():
            conditions.append("r.sn LIKE ?")
            params.append(f"%{sn.strip()}%")
        for column, value in (("r.product_model", product_model), ("r.station_code", station),
                              ("r.result", result), ("r.defect_code", defect_code)):
            if value.strip():
                conditions.append(f"{column} = ?")
                params.append(value.strip())
        if result and result.strip() not in REPAIR_RESULTS:
            raise HTTPException(422, f"维修结果只能是 {' / '.join(REPAIR_RESULTS)}")
        for text, operator in ((date_from, ">="), (date_to, "<")):
            bounds = _local_day_bounds(text)
            if text.strip() and bounds is None:
                raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
            if bounds is not None:
                conditions.append(f"r.created_at {operator} ?")
                params.append(bounds[0 if operator == ">=" else 1])
        clause = " AND ".join(conditions)
        total = 0
        merged: list[tuple[str, Any]] = []
        for code, db, _storage in ctx.targets(site):
            total += int(db.one(f"SELECT COUNT(*) AS count FROM repairs r WHERE {clause}", tuple(params))["count"])
            merged.extend(
                (code, row)
                for row in db.all(
                    f"SELECT * FROM repairs r WHERE {clause} ORDER BY r.created_at DESC, r.id DESC LIMIT ?",
                    (*params, min(offset + limit, _FETCH_CAP)),
                )
            )
        merged.sort(key=lambda pair: (str(pair[1]["created_at"] or ""), int(pair[1]["id"])), reverse=True)
        page = merged[offset : offset + limit]
        views: list[tuple[str, dict[str, Any]]] = []
        for code, db, _storage in ctx.targets(site):
            rows = [row for site_code, row in page if site_code == code]
            if not rows:
                continue
            names = _names(db)
            names["flows"] = flow_names(db, sorted({str(row["flow_uid"]) for row in rows if row["flow_uid"]}))
            views.extend((code, _view(row, code, names)) for row in rows)
        views.sort(key=lambda pair: (str(pair[1]["created_at"] or ""), int(pair[1]["id"])), reverse=True)
        return {"total": total, "items": [view for _code, view in views]}

    @router.get("/repairs/{repair_id}")
    def get_repair(repair_id: int, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """单条维修登记。"""
        return detail(repair_id, site)

    @router.post("/repairs", status_code=201)
    def create_repair(payload: RepairPayload, request: Request) -> dict[str, Any]:
        """登记维修（可从失败报告一键登记）：带上 ``report_no`` 时，产品 / 工站 / 流程按报告自动填。"""
        require_writable(ctx)
        db = ctx.data_for("")
        data = payload.model_dump()
        if not str(data.get("sn") or "").strip():
            raise HTTPException(422, "SN 不能为空")
        data["defect_code"] = _require_dictionary_code(db, data.get("defect_code"))
        report_no = str(data.get("report_no") or "").strip()
        if report_no:
            report = db.one(
                "SELECT product_model, station_code, flow_uid FROM reports WHERE report_no = ?", (report_no,)
            )
            if report is None:
                raise HTTPException(404, f"报告 {report_no} 不存在")
            data["report_no"] = report_no
            for field in ("product_model", "station_code", "flow_uid"):
                if not str(data.get(field) or "").strip() and report[field]:
                    data[field] = report[field]
        result = ctx.apply(db, "repair", "", "upsert", data, actor=_username(request))
        return detail(int(result["key"]), "")

    @router.put("/repairs/{repair_id}")
    def update_repair(repair_id: int, payload: RepairPayload, request: Request) -> dict[str, Any]:
        """修改维修登记：只更新请求里带上的字段，登记人与登记时间不变。"""
        require_writable(ctx)
        db = ctx.data_for("")
        _code, _db, row = load(repair_id, "")
        changes = payload.model_dump(exclude_unset=True)
        if not str(changes.get("sn") or "").strip():
            changes.pop("sn", None)
        if "defect_code" in changes:
            changes["defect_code"] = _require_dictionary_code(db, changes["defect_code"])
        ctx.apply(
            db, "repair", str(int(row["id"])), "upsert", {**entity_payload("repair", row), **changes},
            int(row["revision"]), actor=_username(request),
        )
        return detail(repair_id, "")

    @router.delete("/repairs/{repair_id}")
    def delete_repair(repair_id: int, request: Request) -> dict[str, Any]:
        """删除维修登记：各终端与云端同步删除。"""
        require_writable(ctx)
        db = ctx.data_for("")
        _code, _db, row = load(repair_id, "")
        result = ctx.apply(
            db, "repair", str(int(row["id"])), "delete", base_revision=int(row["revision"]), actor=_username(request)
        )
        return {
            "ok": True,
            "sn": row["sn"],
            "message": f"SN {row['sn']} 的维修登记已删除",
            "revision": int(result["revision"]),
        }

    @router.get("/repair-codes")
    def list_repair_codes(site: str = Query(default="", max_length=64)) -> list[dict[str, Any]]:
        """不良代码字典（登记时选，看板按它排行）：按排序号排列，带每条被多少条维修记录用到。"""
        return code_list(site)

    @router.put("/repair-codes")
    def save_repair_codes(payload: RepairCodesPayload) -> dict[str, Any]:
        """保存不良代码字典（全量）：不在列表里的编码删除；仍被维修记录用到的保留并提示。"""
        require_writable(ctx)
        db = ctx.data_for("")
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in payload.items:
            code = item.code.strip().upper()
            name = item.name.strip()
            if not _CODE_PATTERN.fullmatch(code):
                raise HTTPException(422, f"不良代码 {item.code!r} 不合法：大写字母开头，仅含大写字母、数字、下划线")
            if not name:
                raise HTTPException(422, f"不良代码 {code} 的名称不能为空")
            if code in seen:
                raise HTTPException(409, f"不良代码重复：{code}")
            seen.add(code)
            items.append({"code": code, "name": name, "category": item.category.strip(), "sort": item.sort})
        in_use = {
            str(row["defect_code"])
            for row in db.all("SELECT DISTINCT defect_code FROM repairs WHERE deleted_at IS NULL AND defect_code <> ''")
        }
        now = utc_now()
        kept: list[str] = []
        removed: list[str] = []
        with db.transaction() as connection:
            for item in items:
                connection.execute(
                    "INSERT INTO repair_codes(code, name, category, sort, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(code) DO UPDATE SET name = excluded.name, category = excluded.category, "
                    "sort = excluded.sort, updated_at = excluded.updated_at",
                    (item["code"], item["name"], item["category"], item["sort"], now),
                )
            for row in connection.execute("SELECT code FROM repair_codes").fetchall():
                code = str(row["code"])
                if code in seen:
                    continue
                if code in in_use:
                    kept.append(code)
                else:
                    connection.execute("DELETE FROM repair_codes WHERE code = ?", (code,))
                    removed.append(code)
        message = "不良代码已保存"
        if kept:
            message += f"；{len(kept)} 条仍被维修记录引用，没有删除"
        return {"ok": True, "items": code_list(""), "removed": removed, "kept_in_use": kept, "message": message}

    return router
