"""Hub 控制台的可写接口：流程（草稿 → 发布 → 下发）、产品 / 工站、通讯项目录、报告与回收站。

路由与终端同形（``/api/scripts``、``/api/mes/*``、``/api/comm-items``、``/api/reports``），现有的流程编辑器、
报告弹窗这些组件可以照着用；写法不一样：

- **流程是“草稿 + 发布”**：保存只写 ``flow_drafts``，不动正式版本、不进变更日志，终端看不到；
  发布才经 ``HubContext.apply`` 写进 ``flows``、追加变更日志并唤醒终端的长轮询。
  还没发布过的流程在 ``flows`` 里占一行（``version = 0``，不在变更日志里），这样数字 id 从新建起就稳定。
  草稿记着起草时基于的正式版本（``base_revision``）：起草期间正式版本被别人改过（终端推送、别的同事发布），
  发布时提示冲突；确认要覆盖时带 ``rebase`` 重新保存，即以最新正式版本为基线。
- **产品 / 工站**保存即下发：每条改动都是一条主数据变更。
- **通讯项目录**只是主服务端上的名字表（名称 → 协议类型 / 显示名），不进变更日志：终端应用流程时会按
  流程里引用的通讯项自行补建，端口等本机配置仍由工程师在终端上填。
- **报告**：查询需 ``reports`` 功能；查看回收站与移入回收站 / 恢复 / 彻底删除 / 清空回收站需
  ``reports_trash`` 功能（默认仅管理员，可由管理员分配），状态变化随上行日志同步到云端。

权限在 app 的中间件里按功能裁决（见 features.py），操作日志由中间件统一记（见 audit.py）；这里只管业务。
云端汇总服务是只读的：查询接口按站点可用，写接口一律 403。
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..change_note import require_change_note
from ..compiler import ID_PATTERN, STATION_CODE_PATTERN, ScriptValidationError, compile_script, lint_script
from ..data_codec import DataCodecError, build_frame
from ..flow_table import FlowTableError, export_workbook, import_table, template_workbook
from ..protocol_definitions import DEFAULT_PROTOCOL_CONFIGS, PRESET_COMM_ITEMS
from ..protocols import protocol_type_info
from ..utils import _utc_text, attachment_headers, json_dumps, new_id, trash_revision, utc_now
from .config import utc_offset_minutes
from .context import HubContext
from .devices import SITE_WIDE
from .features import has_feature
from .firmware import firmware_resolver
from .live import OFFLINE_AFTER_S
from .master import _comm_items as flow_comm_items
from .master import checked_draft, next_draft_stamp
from .master import _validate_flow, db_has_products, entity_payload, flow_step_count, next_flow_numeric_id
from .stats_common import flow_names, note_data_changed
from .storage import discard_artifact

#: 内置通讯项的显示名（名字就是协议类型，与终端一致），给流程编辑器的下拉用
_BUILTIN_LABELS = {
    "simulator": "模拟器",
    "serial": "串口",
    "can": "CAN 总线",
    "tcp": "TCP",
    "wifi": "WiFi",
    "carvera": "Carvera",
    "modbus": "Modbus",
    "bluetooth": "蓝牙",
    "mqtt": "MQTT",
    "jlink": "J-Link",
}
#: 内置协议项的排列顺序（与协议定义的顺序一致）
_BUILTIN_ORDER = {key: index for index, key in enumerate(DEFAULT_PROTOCOL_CONFIGS)}
#: 上传的导入表格大小上限（流程表格通常只有几十 KB）
MAX_IMPORT_TABLE_BYTES = 5 * 1024 * 1024
#: 报告列表用到的列（不含完整报告 JSON：详情走制品目录）
_REPORT_COLUMNS = (
    "report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, status, summary_json, "
    "started_at, finished_at, duration_ms, mes_status, mes_attempts, mes_response, uploaded_at, "
    "deleted_at, deleted_by, (SELECT device_id FROM test_runs WHERE id = reports.run_id) AS device_id"
)
_MASTER = {
    # 路由名: (主数据实体, 中文名)
    "products": ("product", "产品"),
    "stations": ("station", "工站"),
}
_WHITESPACE = re.compile(r"[\s\x00-\x1f\x7f]")


class ScriptPayload(BaseModel):
    """流程保存 / 校验请求体：definition 为低代码流程 JSON（v1 步骤式或 v2 控制流）。"""

    definition: dict[str, Any]


class DraftPayload(ScriptPayload):
    """保存草稿：``expected_draft_at`` 是打开时的草稿保存时间，别人在这期间保存过就拒绝（409）；
    ``rebase`` 表示已经和最新正式版本对比过，把草稿的基线换成当前正式版本。"""

    expected_version: int | None = Field(default=None, ge=0)
    expected_draft_at: str | None = Field(default=None, max_length=64)
    rebase: bool = False


class MoveScriptPayload(BaseModel):
    """移动流程归属请求体：只改目标产品与工站。"""

    expected_version: int | None = None
    expected_draft_at: str | None = None
    product_model: str = Field(default="", max_length=64)
    station_code: str = Field(default="", max_length=64)


class MasterItemPayload(BaseModel):
    """产品 / 工站主数据条目请求体（与终端同形）。"""

    code: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=200)
    spec: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    line: str = Field(default="", max_length=200)
    station_type: str = Field(default="", max_length=200)
    product_model: str = Field(default="", max_length=64)
    enabled: bool | None = None


class CommItemCreatePayload(BaseModel):
    """新建自定义通讯项：protocol 为协议类型（serial、can…），label 为显示名（如“串口-主板”）；name 留空自动生成。"""

    name: str = Field(default="", max_length=40)
    protocol: str = Field(min_length=1, max_length=32)
    label: str = Field(min_length=1, max_length=40)


class CommItemLabelPayload(BaseModel):
    """修改通讯项显示名。"""

    label: str = Field(min_length=1, max_length=40)


def require_writable(ctx: HubContext) -> None:
    """云端汇总服务只读：本期不接受在云端改主数据（写回厂内 Hub 是预留项）。"""
    if ctx.cloud:
        raise HTTPException(403, "云端汇总服务是只读的：请在厂内的主服务端上修改")


def _username(request: Request) -> str:
    return str(request.state.user.get("username") or "")


def _loads(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------- 流程 ----------


def _draft_view(row: Any) -> dict[str, Any] | None:
    """草稿行 → 接口输出；没有草稿返回 None。"""
    if row is None:
        return None
    definition = _loads(row["definition_json"])
    return {
        "definition": definition,
        "saved_by": row["saved_by"],
        "saved_at": row["saved_at"],
        "base_revision": int(row["base_revision"]),
        "step_count": flow_step_count(definition),
    }


def _flow_view(row: Any, draft: dict[str, Any] | None, *, site: str, created_at: str = "") -> dict[str, Any]:
    """流程行 → 列表项（不带完整定义）。``draft`` 是 ``_draft_view`` 的结果。"""
    published = int(row["version"]) > 0
    outdated = draft is not None and published and int(draft["base_revision"]) != int(row["revision"])
    return {
        "id": int(row["id"]),
        "uid": row["uid"],
        "name": row["name"],
        "product_model": row["product_model"],
        "station_code": row["station_code"] or "",
        "version": int(row["version"]),
        "enabled": bool(row["enabled"]),
        "step_count": draft["step_count"] if draft else int(row["step_count"]),
        # 与终端的取值对齐：draft = 还没发布过；pending = 有待发布的修改；synced = 与正式版本一致
        "sync_state": "draft" if not published else "pending" if draft else "synced",
        "created_at": created_at or row["updated_at"],
        "updated_at": row["updated_at"],
        "site": site,
        "revision": int(row["revision"]),
        "published": published,
        "has_draft": draft is not None,
        "draft_saved_at": draft["saved_at"] if draft else "",
        "draft_outdated": outdated,
    }


def _terminals(ctx: HubContext) -> list[dict[str, Any]]:
    """已登记的终端与各自拉取到的主数据版本（“已下发到几台”按它算）。云端没有终端概念，返回空列表。"""
    if ctx.cloud:
        return []
    cutoff = _utc_text(datetime.now(UTC) - timedelta(seconds=OFFLINE_AFTER_S))
    return [
        {
            "device_pk": int(row["device_pk"]),
            "station_code": str(row["station_code"]),
            "name": str(row["name"] or ""),
            "enabled": bool(row["enabled"]),
            "online": bool(row["enabled"]) and bool(row["last_seen_at"]) and str(row["last_seen_at"]) >= cutoff,
            "last_seen_at": row["last_seen_at"] or "",
            "app_version": row["app_version"] or "",
            "master_cursor": int(row["master_cursor"] or 0),
        }
        for row in ctx.identity.all(
            "SELECT d.id AS device_pk, d.station_code, d.name, d.enabled, d.last_seen_at, d.app_version, s.master_cursor "
            "FROM devices d LEFT JOIN device_status s ON s.device_pk = d.id "
            "WHERE d.station_code <> ? ORDER BY d.station_code, d.id",
            (SITE_WIDE,),
        )
    ]


def _distribution(row: Any, terminals: list[dict[str, Any]]) -> dict[str, Any]:
    """这份流程下发到各终端的进度：终端拉取到的主数据版本不小于流程的版本，就算已经拿到。"""
    if int(row["version"]) == 0:
        return {"published": False, "total": 0, "synced": 0, "devices": []}
    revision = int(row["revision"])
    devices = [{**item, "synced": item["master_cursor"] >= revision} for item in terminals if item["enabled"]]
    return {
        "published": True,
        "flow_revision": revision,
        "total": len(devices),
        "synced": sum(1 for item in devices if item["synced"]),
        "devices": devices,
    }


def _flow_row(db: Any, script_id: int) -> Any:
    row = db.one("SELECT * FROM flows WHERE id = ? AND deleted_at IS NULL", (int(script_id),))
    if row is None:
        raise HTTPException(404, "流程不存在或已删除")
    return row


def _locate(ctx: HubContext, script_id: int, site: str = "") -> tuple[str, Any, Any]:
    """按数字 id 找流程：厂内 Hub 只有一个库；云端不指定站点时在各站点里找，多于一个站点命中时要带 ``site``。"""
    matches = []
    for code, db, _storage in ctx.targets(site):
        row = db.one("SELECT * FROM flows WHERE id = ? AND deleted_at IS NULL", (int(script_id),))
        if row is not None:
            matches.append((code, db, row))
    if not matches:
        raise HTTPException(404, "流程不存在或已删除")
    if len(matches) > 1:
        raise HTTPException(409, f"多个站点都有编号为 {script_id} 的流程，请指定站点（?site=站点编号）")
    return matches[0]


def _detail(ctx: HubContext, site: str, db: Any, row: Any, *, view: str = "", connection: Any = None) -> dict[str, Any]:
    """单个流程的完整输出：``definition`` 是编辑时该用的那份（有草稿用草稿，否则用正式版本）。"""
    uid = str(row["uid"])
    if connection is None:
        draft = _draft_view(db.one("SELECT * FROM flow_drafts WHERE uid = ?", (uid,)))
    else:
        draft = _draft_view(checked_draft(connection, uid, None))
    created = db.one("SELECT MIN(created_at) AS created_at FROM flow_versions WHERE uid = ?", (uid,))["created_at"]
    item = _flow_view(row, draft, site=site, created_at=created or "")
    published_definition = _loads(row["definition_json"]) if int(row["version"]) > 0 else {}
    if view == "published":
        item["definition"] = published_definition
    else:
        item["definition"] = draft["definition"] if draft else published_definition
    item["draft"] = draft
    item["distribution"] = _distribution(row, _terminals(ctx))
    return item


def _draft_meta(definition: dict[str, Any]) -> dict[str, str]:
    """草稿必须带上的三项（列表显示与发布校验用）。草稿可以是不完整的流程，这里不编译——发布时才完整校验。"""
    name = str(definition.get("name") or "").strip()
    product_model = str(definition.get("product_model") or "").strip()
    station_code = str(definition.get("station_code") or "").strip()
    if not name:
        raise HTTPException(422, "流程名称不能为空")
    if len(name) > 200:
        raise HTTPException(422, "流程名称不能超过 200 个字符")
    if not product_model:
        raise HTTPException(422, "流程必须绑定产品型号")
    if station_code and not STATION_CODE_PATTERN.fullmatch(station_code):
        raise HTTPException(422, "工站编号仅允许字母、数字、点、下划线、连字符，且以字母或数字开头")
    return {"name": name, "product_model": product_model[:64], "station_code": station_code}


def _validation_errors(exc: HTTPException) -> dict[str, Any]:
    """流程校验的错误 → 统一成 ``{message, errors}``（页面直接显示原因）。"""
    detail = exc.detail
    if isinstance(detail, dict):
        return {"message": str(detail.get("message") or "流程校验失败"), "errors": list(detail.get("errors") or [])}
    return {"message": str(detail), "errors": [str(detail)]}


def _any_firmware(name: str) -> dict[str, Any]:
    """云端没有固件仓：校验流程时不去确认固件是否已发布（云端只读，校验只看流程本身）。"""
    return {"name": name}


def _resolver(ctx: HubContext, db: Any) -> Any:
    return _any_firmware if ctx.cloud else firmware_resolver(db, ctx.firmware)


class CommFramePreviewPayload(BaseModel):
    frame: dict[str, Any]
    variables: dict[str, Any] = Field(default_factory=dict)


def create_console_router(ctx: HubContext) -> APIRouter:
    """构建控制台路由（浏览器用户；写权限在中间件里按功能裁决）。"""
    router = APIRouter(prefix="/api", tags=["Hub 控制台"])

    # ---- 流程 ----

    @router.get("/scripts")
    def list_scripts(
        include: str = Query(default=""), site: str = Query(default="", max_length=64)
    ) -> list[dict[str, Any]]:
        """流程列表（启用的在前、按更新时间倒序；已删除的不出现），带“有没有草稿、下发到几台”。

        默认不带完整定义（打开某个流程时再按 id 取）；``include=definition`` 返回带定义的全量。
        """
        if include not in ("", "definition"):
            raise HTTPException(422, "include 仅支持 definition")
        terminals = _terminals(ctx)
        items: list[dict[str, Any]] = []
        for code, db, _storage in ctx.targets(site):
            created = {
                str(row["uid"]): row["created_at"]
                for row in db.all("SELECT uid, MIN(created_at) AS created_at FROM flow_versions GROUP BY uid")
            }
            drafts = {str(row["uid"]): _draft_view(row) for row in db.all("SELECT * FROM flow_drafts")}
            for row in db.all("SELECT * FROM flows WHERE deleted_at IS NULL ORDER BY enabled DESC, updated_at DESC"):
                draft = drafts.get(str(row["uid"]))
                item = _flow_view(row, draft, site=code, created_at=created.get(str(row["uid"]), ""))
                if include == "definition":
                    item["definition"] = draft["definition"] if draft else _loads(row["definition_json"])
                progress = _distribution(row, terminals)
                item["distribution"] = {"total": progress["total"], "synced": progress["synced"]}
                items.append(item)
        return items

    @router.post("/scripts", status_code=201, dependencies=[Depends(require_change_note)])
    def create_script(payload: ScriptPayload, request: Request) -> dict[str, Any]:
        """新建流程：建一条还没发布过的流程和它的草稿。此时终端看不到，发布后才下发。"""
        require_writable(ctx)
        meta = _draft_meta(payload.definition)
        db = ctx.data_for("")
        uid = new_id("flow")
        now = utc_now()
        with db.transaction() as connection:
            # 数字 id 只分配一次：单调递增，删掉的流程占过的号不复用
            flow_id = next_flow_numeric_id(connection)
            connection.execute(
                "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
                "content_hash, revision, step_count, updated_at, deleted_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, '{}', '', 0, ?, ?, NULL)",
                (uid, flow_id, meta["name"], meta["product_model"], meta["station_code"],
                 flow_step_count(payload.definition), now),
            )
            connection.execute(
                "INSERT INTO flow_drafts(uid, name, product_model, station_code, definition_json, base_revision, "
                "saved_by, saved_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (uid, meta["name"], meta["product_model"], meta["station_code"],
                 json_dumps(payload.definition), _username(request), now),
            )
            saved = connection.execute("SELECT * FROM flows WHERE uid = ?", (uid,)).fetchone()
            return _detail(ctx, "", db, saved, connection=connection)

    @router.post("/scripts/validate")
    def validate_script(payload: ScriptPayload) -> dict[str, Any]:
        """发布前的完整校验（不保存）：流程能否编译、产品 / 工站是否在主数据里、烧录步骤引用的固件是否已释放。

        warnings 为编译提醒（不阻断发布）：如动作类指令后紧跟读状态、中间没有等待动作。
        """
        db = ctx.data_for("")
        definition = payload.definition
        warnings = lint_script(definition)
        data = {
            "name": definition.get("name"),
            "product_model": definition.get("product_model"),
            "station_code": definition.get("station_code"),
            "version": 1,
            "enabled": True,
            "definition": definition,
        }
        try:
            _normalized, _content_hash, compiled = _validate_flow(db, "validate", data, _resolver(ctx, db))
        except HTTPException as exc:
            return {"valid": False, **_validation_errors(exc), "warnings": warnings}
        return {"valid": True, "message": f"校验通过，共 {flow_step_count(compiled)} 个测试项", "compiled": compiled, "warnings": warnings}

    @router.get("/scripts/import-table/template")
    def download_import_template() -> Response:
        """下载 Excel 导入模板：示例行 + 流程信息 + 列说明；导入按同一套列定义解析。"""
        try:
            data = template_workbook()
        except FlowTableError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=attachment_headers("测试流程导入模板.xlsx", "flow-table-template.xlsx"),
        )

    @router.post("/scripts/import-table")
    async def import_script_table(
        request: Request, sheet: str | None = Query(default=None, max_length=64)
    ) -> dict[str, Any]:
        """解析上传的 Excel 表格并转成流程定义（只解析和校验，不保存；保存走新建 / 保存草稿接口）。

        请求体是 .xlsx 文件的原始内容；``sheet`` 指定要导入的工作表（不传取第一张流程表格）。
        表格本身读不了返回 422；能读但有行错误时返回 200，errors 里逐条带 Excel 行号与列名。
        """
        data = await request.body()
        if not data:
            raise HTTPException(422, "上传的文件是空的")
        if len(data) > MAX_IMPORT_TABLE_BYTES:
            raise HTTPException(422, "表格文件超过 5 MB 上限")
        db = ctx.data_for("")
        try:
            return import_table(
                data, sheet, comm_items=_comm_types(db), comm_labels=_comm_labels(db),
                firmware_resolver=_resolver(ctx, db),
            )
        except FlowTableError as exc:
            raise HTTPException(422, str(exc)) from exc

    def _excel_response(definition: dict[str, Any], fallback: str) -> Response:
        try:
            data = export_workbook(definition)
        except FlowTableError as exc:
            raise HTTPException(422, str(exc)) from exc
        stem = "".join(
            "_" if character in '\\/:*?"<>|\r\n' else character
            for character in str(definition.get("name") or "flow")
        ).strip() or "flow"
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=attachment_headers(f"{stem}.xlsx", fallback),
        )

    @router.get("/scripts/{script_id}/export-table")
    def export_flow_table_by_id(
        script_id: int, site: str = Query(default="", max_length=64)
    ) -> Response:
        """把流程导出成 v1 详细 Excel 表格（有草稿时导出草稿，否则导出正式版本）；只读也可用。"""
        _code, db, row = _locate(ctx, script_id, site)
        draft = db.one("SELECT * FROM flow_drafts WHERE uid = ?", (str(row["uid"]),))
        definition = _loads(draft["definition_json"] if draft is not None else row["definition_json"])
        return _excel_response(definition, f"flow-{script_id}.xlsx")

    @router.post("/scripts/export-table")
    def export_flow_table_draft(payload: ScriptPayload) -> Response:
        """把编辑器当前草稿导出成 Excel（不落库）。"""
        require_writable(ctx)
        if int((payload.definition or {}).get("schema_version") or 1) != 1:
            raise HTTPException(422, "只有步骤式（v1）流程支持导出 Excel；控制流（v2）请使用 JSON 导出")
        db = ctx.data_for("")
        try:
            definition = compile_script(payload.definition, _comm_types(db), None, _resolver(ctx, db))
        except ScriptValidationError as exc:
            raise HTTPException(422, {"message": "脚本校验失败，无法导出 Excel", "errors": exc.errors}) from exc
        return _excel_response(definition, "flow-table.xlsx")

    @router.get("/scripts/{script_id}")
    def get_script(
        script_id: int,
        site: str = Query(default="", max_length=64),
        view: str = Query(default=""),
    ) -> dict[str, Any]:
        """单个流程详情（含完整定义）。有草稿时 ``definition`` 是草稿的内容；``view=published`` 取正式版本（对比用）。"""
        if view not in ("", "published"):
            raise HTTPException(422, "view 仅支持 published")
        code, db, row = _locate(ctx, script_id, site)
        return _detail(ctx, code, db, row, view=view)

    @router.put("/scripts/{script_id}", dependencies=[Depends(require_change_note)])
    def save_draft(script_id: int, payload: DraftPayload, request: Request) -> dict[str, Any]:
        """保存草稿：只写草稿表，不动正式版本、不下发。多人同时编辑同一份草稿时后保存的会被拒（409）。"""
        require_writable(ctx)
        db = ctx.data_for("")
        row = _flow_row(db, script_id)
        uid = str(row["uid"])
        meta = _draft_meta(payload.definition)
        username = _username(request)
        with db.transaction() as connection:
            # 版本比较和写入使用同一把 SQLite 写锁，包括从无草稿到第一次保存。
            current = connection.execute("SELECT revision, version FROM flows WHERE uid = ? AND deleted_at IS NULL", (uid,)).fetchone()
            if current is None:
                raise HTTPException(404, "流程已删除")
            draft = connection.execute("SELECT * FROM flow_drafts WHERE uid = ?", (uid,)).fetchone()
            stamp = str(draft["saved_at"]) if draft is not None else ""
            if payload.expected_draft_at is not None and stamp != payload.expected_draft_at:
                raise HTTPException(409, {"message": "草稿已被更新或发布，请重新打开后再改", "draft": _draft_view(draft)})
            if payload.expected_version is not None:
                if current["version"] != payload.expected_version:
                    raise HTTPException(409, "正式版本已变化，请先导出本地修改并重新打开流程")
            base = int(current["revision"]) if draft is None or payload.rebase else int(draft["base_revision"])
            now = next_draft_stamp(stamp)
            connection.execute(
                "INSERT INTO flow_drafts(uid, name, product_model, station_code, definition_json, base_revision, "
                "saved_by, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(uid) DO UPDATE SET name = excluded.name, product_model = excluded.product_model, "
                "station_code = excluded.station_code, definition_json = excluded.definition_json, "
                "base_revision = excluded.base_revision, saved_by = excluded.saved_by, saved_at = excluded.saved_at",
                (uid, meta["name"], meta["product_model"], meta["station_code"], json_dumps(payload.definition),
                 base, username, now),
            )
            # 还没发布过的流程，列表里显示的就是草稿的名称 / 绑定；已发布的流程这些等发布时才换
            connection.execute(
                "UPDATE flows SET name = CASE WHEN version = 0 THEN ? ELSE name END, "
                "product_model = CASE WHEN version = 0 THEN ? ELSE product_model END, "
                "station_code = CASE WHEN version = 0 THEN ? ELSE station_code END, "
                "step_count = CASE WHEN version = 0 THEN ? ELSE step_count END, updated_at = ? WHERE uid = ?",
                (meta["name"], meta["product_model"], meta["station_code"],
                 flow_step_count(payload.definition), now, uid),
            )
            saved = connection.execute("SELECT * FROM flows WHERE uid = ?", (uid,)).fetchone()
            return _detail(ctx, "", db, saved, connection=connection)

    def _check_move_target(product_model: str, station_code: str) -> None:
        """未发布流程移动时的主数据校验（草稿可能尚未编译通过，这里只查产品与工站绑定）。"""
        db = ctx.data_for("")
        if db_has_products(db) and db.one(
            "SELECT 1 FROM products WHERE code = ? AND deleted_at IS NULL", (product_model,)
        ) is None:
            raise HTTPException(422, f"产品 {product_model} 不在主数据中，请先同步产品")
        if station_code and db.one("SELECT 1 FROM stations LIMIT 1") is not None:
            station = db.one("SELECT product_model FROM stations WHERE code = ? AND deleted_at IS NULL", (station_code,))
            if station is None:
                raise HTTPException(422, f"工站 {station_code} 不在主数据中，请先同步工站")
            station_product = str(station["product_model"] or "").strip()
            if station_product and station_product != product_model:
                raise HTTPException(422, f"工站 {station_code} 属于产品 {station_product}，与流程产品不一致")

    @router.post("/scripts/{script_id}/move", dependencies=[Depends(require_change_note)])
    def move_script(script_id: int, payload: MoveScriptPayload, request: Request) -> dict[str, Any]:
        """移动流程到其他产品/工站：正式流程立即升版本下发（保留启用状态）；未发布流程直接改草稿归属。

        已有草稿时同步更新草稿的归属并把草稿基线对齐到新正式版本，避免单纯移动让草稿变成“已过期”。
        """
        require_writable(ctx)
        db = ctx.data_for("")
        row = _flow_row(db, script_id)
        uid = str(row["uid"])
        product_model = payload.product_model.strip()
        station_code = payload.station_code.strip()
        if not product_model:
            raise HTTPException(422, "流程必须绑定产品型号")
        if payload.expected_version is not None and payload.expected_version != row["version"]:
            raise HTTPException(409, "正式版本已变化，请刷新后再移动")
        draft = db.one("SELECT * FROM flow_drafts WHERE uid = ?", (uid,))
        stamp = str(draft["saved_at"]) if draft else ""
        if payload.expected_draft_at is not None and payload.expected_draft_at != stamp:
            raise HTTPException(409, "草稿已变更，请刷新后再移动")
        if product_model == str(row["product_model"] or "") and station_code == str(row["station_code"] or ""):
            return {
                "message": "流程归属未变化", "flow": _detail(ctx, "", db, row),
                "revision": int(row["revision"]), "changed": False,
            }
        if int(row["version"]) == 0:
            if draft is None:
                raise HTTPException(409, "未找到草稿，请刷新后再移动")
            now = next_draft_stamp(stamp)
            base_definition = _loads(draft["definition_json"])
            candidate = {**base_definition, "product_model": product_model, "station_code": station_code}
            meta = _draft_meta(candidate)
            _check_move_target(product_model, station_code)
            with db.transaction() as connection:
                checked_draft(connection, uid, stamp)
                moved = connection.execute(
                    "UPDATE flows SET name = ?, product_model = ?, station_code = ?, updated_at = ? "
                    "WHERE uid = ? AND version = 0 AND deleted_at IS NULL",
                    (meta["name"], product_model, station_code, now, uid),
                )
                if not moved.rowcount:
                    raise HTTPException(409, "流程已变化，请刷新后再移动")
                connection.execute(
                    "UPDATE flow_drafts SET name = ?, product_model = ?, station_code = ?, definition_json = ?, "
                    "saved_at = ?, saved_by = ? WHERE uid = ?",
                    (meta["name"], product_model, station_code, json_dumps(candidate), now, _username(request), uid),
                )
            updated = _flow_row(db, script_id)
            return {
                "message": f"流程「{meta['name']}」已移动到 {product_model} / {station_code or '不限工站'}（草稿，发布后下发）",
                "flow": _detail(ctx, "", db, updated), "revision": int(updated["revision"]), "changed": True,
            }

        published_definition = _loads(row["definition_json"])
        published_definition["product_model"] = product_model
        published_definition["station_code"] = station_code
        data = {
            "name": str(row["name"]),
            "product_model": product_model,
            "station_code": station_code,
            "definition": published_definition,
            "version": int(row["version"]) + 1,
            "enabled": bool(row["enabled"]),
        }
        try:
            _validate_flow(db, uid, data, _resolver(ctx, db))
        except HTTPException as exc:
            raise HTTPException(exc.status_code, _validation_errors(exc)) from exc
        result = ctx.apply(db, "flow", uid, "upsert", data, int(row["revision"]),
                           actor=_username(request), move_draft_at=stamp)
        new_revision = int(result["revision"])
        flow = _detail(ctx, "", db, _flow_row(db, script_id))
        return {
            "message": f"流程「{row['name']}」已移动到 {product_model} / {station_code or '不限工站'}（v{flow['version']}），正在下发到各终端",
            "flow": flow, "revision": new_revision, "changed": True,
        }

    @router.post("/scripts/{script_id}/publish", dependencies=[Depends(require_change_note)])
    def publish_script(script_id: int, request: Request, expected_draft_at: str | None = Query(None, max_length=64)) -> dict[str, Any]:
        """发布：完整校验 → 内容变了版本 +1 并启用 → 写变更日志、唤醒终端的长轮询 → 清掉草稿。

        起草之后正式版本被更新过时拒绝（409，带正式版本的信息）；确认要覆盖就带 ``rebase`` 重新保存后再发布。
        """
        require_writable(ctx)
        db = ctx.data_for("")
        row = _flow_row(db, script_id)
        uid = str(row["uid"])
        draft = db.one("SELECT * FROM flow_drafts WHERE uid = ?", (uid,))
        if draft is None:
            raise HTTPException(409, "没有待发布的修改" if int(row["version"]) > 0 else "流程还没有内容：先保存草稿再发布")
        if expected_draft_at is not None and expected_draft_at != str(draft["saved_at"]):
            raise HTTPException(409, "待发布的草稿已改变，请重新打开并复核内容")
        current_version = int(row["version"])
        data = {
            "name": str(draft["name"]),
            "product_model": str(draft["product_model"]),
            "station_code": str(draft["station_code"] or ""),
            "definition": _loads(draft["definition_json"]),
            "version": max(1, current_version),
            "enabled": True,
        }
        try:
            _normalized, same_hash, _compiled = _validate_flow(db, uid, data, _resolver(ctx, db))
        except HTTPException as exc:
            raise HTTPException(422, _validation_errors(exc)) from exc
        # 草稿与正式版本逐字相同（哈希含版本号，所以先按当前版本号算一遍再比）
        unchanged = current_version > 0 and same_hash == str(row["content_hash"])
        if current_version > 0 and int(draft["base_revision"]) != int(row["revision"]) and not unchanged:
            raise HTTPException(
                409,
                detail={
                    "message": "起草之后正式版本被更新过（有人发布或终端推送了新版本）。请先与最新版本对比；"
                               "确认要用这份草稿覆盖时，重新保存草稿后再发布",
                    "remote": {
                        "revision": int(row["revision"]),
                        "version": current_version,
                        "name": row["name"],
                        "updated_at": row["updated_at"],
                    },
                    "draft_base_revision": int(draft["base_revision"]),
                },
            )
        if not unchanged:
            data["version"] = current_version + 1
        result = ctx.apply(db, "flow", uid, "upsert", data, int(row["revision"]),
                           actor=_username(request), publish_draft_at=str(draft["saved_at"]))
        flow = _detail(ctx, "", db, _flow_row(db, script_id))
        changed = not unchanged or not bool(row["enabled"])
        if unchanged and bool(row["enabled"]):
            message = f"流程「{data['name']}」的内容与正式版本（v{current_version}）一致，没有产生新版本"
        elif current_version == 0:
            message = f"流程「{data['name']}」已发布（v{data['version']}），正在下发到各终端"
        else:
            message = f"流程「{data['name']}」已发布新版本（v{data['version']}），正在下发到各终端"
        return {"message": message, "flow": flow, "revision": int(result["revision"]), "changed": changed}

    @router.post("/scripts/{script_id}/draft/discard")
    def discard_draft(script_id: int, expected_draft_at: str | None = None) -> dict[str, Any]:
        """放弃草稿：已发布流程的正式版本不受影响；从没发布过的流程连同草稿行一起从流程库移除，不留空壳。"""
        require_writable(ctx)
        db = ctx.data_for("")
        row = _flow_row(db, script_id)
        uid = str(row["uid"])
        with db.transaction() as connection:
            checked_draft(connection, uid, expected_draft_at)
            current = connection.execute("SELECT * FROM flows WHERE uid = ? AND deleted_at IS NULL", (uid,)).fetchone()
            if current is None or current["revision"] != row["revision"]:
                raise HTTPException(409, "流程已变化，请重新打开后再操作")
            connection.execute("DELETE FROM flow_drafts WHERE uid = ?", (uid,))
            if int(current["version"]) == 0:
                connection.execute("DELETE FROM flows WHERE uid = ? AND version = 0", (uid,))
                return {"ok": True, "deleted": True, "id": script_id, "name": current["name"],
                        "message": f"未发布草稿「{current['name']}」已移除"}
        return {"ok": True, "flow": _detail(ctx, "", db, row)}

    def set_enabled(script_id: int, enabled: bool, request: Request) -> dict[str, Any]:
        row = _flow_row(ctx.data_for(""), script_id)
        if int(row["version"]) == 0:
            raise HTTPException(409, "流程还没有发布，先发布再启用 / 停用")
        payload = entity_payload("flow", row)
        payload.pop("deleted", None)
        payload["enabled"] = enabled
        result = ctx.apply(
            ctx.data_for(""), "flow", str(row["uid"]), "upsert", payload, int(row["revision"]),
            actor=_username(request),
        )
        flow = _detail(ctx, "", ctx.data_for(""), _flow_row(ctx.data_for(""), script_id))
        return {
            "message": f"流程「{row['name']}」已{'启用' if enabled else '停用'}，正在下发到各终端",
            "flow": flow,
            "revision": int(result["revision"]),
        }

    @router.post("/scripts/{script_id}/disable")
    def disable_script(script_id: int, request: Request) -> dict[str, Any]:
        """停用流程：各终端的执行台不再列出它，历史报告保留快照；不升版本。"""
        require_writable(ctx)
        return set_enabled(script_id, False, request)

    @router.post("/scripts/{script_id}/enable")
    def enable_script(script_id: int, request: Request) -> dict[str, Any]:
        """重新启用已停用的流程；不升版本。"""
        require_writable(ctx)
        return set_enabled(script_id, True, request)

    @router.delete("/scripts/{script_id}")
    def delete_script(script_id: int, request: Request) -> dict[str, Any]:
        """删除流程：已发布的进变更日志、各终端同步删除（历史报告保留快照）；从没发布过的直接删掉草稿。"""
        require_writable(ctx)
        db = ctx.data_for("")
        row = _flow_row(db, script_id)
        uid = str(row["uid"])
        if int(row["version"]) == 0 and int(row["revision"]) == 0:
            with db.transaction() as connection:
                connection.execute("DELETE FROM flow_drafts WHERE uid = ?", (uid,))
                connection.execute("DELETE FROM flows WHERE uid = ? AND version = 0", (uid,))
            return {"ok": True, "name": row["name"], "message": f"流程「{row['name']}」还没有发布过，已连同草稿删除"}
        result = ctx.apply(db, "flow", uid, "delete", base_revision=int(row["revision"]), actor=_username(request))
        return {
            "ok": True,
            "name": row["name"],
            "message": f"流程「{row['name']}」已删除，各终端会同步移除；历史报告保留流程快照，不受影响",
            "revision": int(result["revision"]),
        }

    @router.get("/scripts/{script_id}/distribution")
    def script_distribution(
        script_id: int, site: str = Query(default="", max_length=64)
    ) -> dict[str, Any]:
        """这份流程下发到各终端的进度：哪几台已经拿到、哪几台还没拉（离线 / 版本落后）。"""
        _code, _db, row = _locate(ctx, script_id, site)
        return _distribution(row, _terminals(ctx))

    # ---- 通讯项目录 ----

    def _comm_types(db: Any) -> dict[str, str]:
        """通讯项名字 → 协议类型：内置协议项 + 预置通讯项 + 目录里登记的（导入表格、流程校验时确认引用的名字存在）。"""
        types = {key: key for key in DEFAULT_PROTOCOL_CONFIGS}
        for name, preset in PRESET_COMM_ITEMS.items():
            types[name] = str(preset["protocol"])
        for row in db.all("SELECT name, protocol FROM comm_items WHERE deleted_at IS NULL"):
            types[str(row["name"])] = str(row["protocol"] or row["name"])
        return types

    def _comm_labels(db: Any) -> dict[str, str]:
        """通讯项显示名 → 名字：导入表格的「通讯项」列填显示名时据此换成名字（显示名重复时取先建的那个）。"""
        labels = {label: key for key, label in _BUILTIN_LABELS.items() if key in DEFAULT_PROTOCOL_CONFIGS}
        for name, preset in PRESET_COMM_ITEMS.items():
            labels.setdefault(str(preset["label"]), name)
        for row in db.all("SELECT name, label FROM comm_items WHERE deleted_at IS NULL AND label <> ''"):
            labels.setdefault(str(row["label"]), str(row["name"]))
        return labels

    def _flow_usage(db: Any) -> dict[str, dict[str, Any]]:
        """通讯项名字 → {协议类型, 引用它的未删除流程}（按流程定义里测试项的 comm 推断）。"""
        usage: dict[str, dict[str, Any]] = {}
        for row in db.all("SELECT name, definition_json FROM flows WHERE deleted_at IS NULL"):
            for name, protocol in flow_comm_items(_loads(row["definition_json"])).items():
                entry = usage.setdefault(name, {"protocol": protocol, "flows": []})
                entry["flows"].append(str(row["name"]))
        return usage

    @router.post("/comm/frame-preview")
    def preview_frame(payload: CommFramePreviewPayload) -> dict[str, Any]:
        """结构化帧预览：与终端 /api/comm/frame-preview 同形，按字段表和示例变量试算、不落库。"""
        try:
            data = build_frame(payload.frame, payload.variables)
        except (DataCodecError, TypeError, ValueError, KeyError) as exc:
            return {"hex": "", "length": 0, "error": str(exc)}
        return {"hex": data.hex(" ").upper(), "length": len(data), "error": ""}

    @router.get("/comm-items")
    def list_comm_items(site: str = Query(default="", max_length=64)) -> list[dict[str, Any]]:
        """通讯项目录（流程编辑器的下拉用）：内置协议项 + 目录里登记的自定义项 + 流程里引用过但没登记的通讯项。

        不含端口等本机配置（每个工站接的口不一样，在终端的通讯配置页填）。
        """
        items: dict[str, dict[str, Any]] = {
            key: {"name": key, "protocol": key, "label": _BUILTIN_LABELS.get(key, key), "builtin": True,
                  "managed": False, "used_by": 0, "sites": []}
            for key in DEFAULT_PROTOCOL_CONFIGS
        }
        for name, preset in PRESET_COMM_ITEMS.items():
            items[name] = {
                "name": name, "protocol": str(preset["protocol"]), "label": str(preset["label"]),
                "builtin": False, "managed": False, "used_by": 0, "sites": [],
            }
        for code, db, _storage in ctx.targets(site):
            for row in db.all("SELECT name, protocol, label FROM comm_items WHERE deleted_at IS NULL ORDER BY rowid"):
                entry = items.setdefault(str(row["name"]), {
                    "name": str(row["name"]), "protocol": str(row["protocol"] or row["name"]), "label": "",
                    "builtin": False, "managed": False, "used_by": 0, "sites": [],
                })
                entry["managed"] = True
                entry["label"] = str(row["label"] or "")
                entry["protocol"] = str(row["protocol"] or entry["protocol"])
                if code and code not in entry["sites"]:
                    entry["sites"].append(code)
            for name, usage in _flow_usage(db).items():
                # 只在流程里出现、没在目录里登记：终端应用流程时会按协议类型自动建一个默认配置
                entry = items.setdefault(name, {"name": name, "protocol": usage["protocol"], "label": "",
                                                "builtin": False, "managed": False, "used_by": 0, "sites": []})
                entry["used_by"] += len(usage["flows"])
                if code and code not in entry["sites"]:
                    entry["sites"].append(code)
        for entry in items.values():
            entry["label"] = entry["label"] or entry["name"]
            # 与终端 GET /api/comm-items 的 CommItem 结构对齐（summary / protocol_label / driver_available），
            # 同时保留 Hub 目录页用的 managed / used_by / sites 字段；连接参数仍由终端本机维护
            info = protocol_type_info(str(entry["protocol"])) or {}
            entry["protocol_label"] = info.get("label") or str(entry["protocol"])
            entry["driver_available"] = bool(info.get("driver_available", False))
            entry["summary"] = {
                "connection": f"{entry['protocol_label']} · 连接参数在各终端「通讯配置」中设置",
                "send": "",
                "receive": "",
            }
        # 内置协议项按协议定义里的顺序排（与终端一致），其后是目录里登记的，最后是只在流程里出现过的
        return sorted(
            items.values(),
            key=lambda item: (
                not item["builtin"], _BUILTIN_ORDER.get(item["name"], len(_BUILTIN_ORDER)),
                not item["managed"], item["name"],
            ),
        )

    def next_comm_name(db: Any, protocol: str) -> str:
        """给自定义通讯项起名：``<协议类型>_2``、``_3``……（内置项的名字就是协议类型本身）。"""
        taken = {str(row["name"]) for row in db.all("SELECT name FROM comm_items")}
        taken.update(DEFAULT_PROTOCOL_CONFIGS)
        taken.update(PRESET_COMM_ITEMS)
        index = 2
        while f"{protocol}_{index}" in taken:
            index += 1
        return f"{protocol}_{index}"

    @router.post("/comm-items", status_code=201)
    def create_comm_item(payload: CommItemCreatePayload) -> dict[str, Any]:
        """新建自定义通讯项：只登记名字、协议类型与显示名（名字留空自动生成，如 serial_2）；
        配置从该协议类型的默认值开始，端口在终端上填。"""
        require_writable(ctx)
        db = ctx.data_for("")
        protocol = payload.protocol.strip()
        if protocol not in DEFAULT_PROTOCOL_CONFIGS:
            raise HTTPException(422, f"不支持的协议类型：{protocol}")
        name = payload.name.strip() or next_comm_name(db, protocol)
        if not ID_PATTERN.fullmatch(name):
            raise HTTPException(422, "通讯项名字需以字母开头，仅含字母、数字、下划线或连字符，最长 40 位")
        if name in DEFAULT_PROTOCOL_CONFIGS or name in PRESET_COMM_ITEMS:
            raise HTTPException(409, f"{name} 是内置通讯项的名字，请换一个")
        if db.one("SELECT 1 FROM comm_items WHERE name = ? AND deleted_at IS NULL", (name,)) is not None:
            raise HTTPException(409, f"通讯项 {name} 已存在")
        label = payload.label.strip()
        now = utc_now()
        with db.transaction() as connection:
            connection.execute(
                "INSERT INTO comm_items(name, protocol, label, revision, updated_at, deleted_at) VALUES (?, ?, ?, 0, ?, NULL) "
                "ON CONFLICT(name) DO UPDATE SET protocol = excluded.protocol, label = excluded.label, "
                "updated_at = excluded.updated_at, deleted_at = NULL",
                (name, protocol, label, now),
            )
        return {"message": f"通讯项 {name} 已创建，流程里可以按名字引用它",
                "item": {"name": name, "protocol": protocol, "label": label}, "name": name, "label": label}

    @router.put("/comm-items/{name}")
    def rename_comm_item(name: str, payload: CommItemLabelPayload) -> dict[str, Any]:
        """修改通讯项显示名（名字不变，引用它的流程不受影响）。"""
        require_writable(ctx)
        db = ctx.data_for("")
        if db.one("SELECT 1 FROM comm_items WHERE name = ? AND deleted_at IS NULL", (name,)) is None:
            raise HTTPException(404, f"通讯项 {name} 没有在目录里登记")
        label = payload.label.strip()
        db.execute("UPDATE comm_items SET label = ?, updated_at = ? WHERE name = ?", (label, utc_now(), name))
        return {"message": "显示名已更新", "name": name, "label": label}

    @router.delete("/comm-items/{name}")
    def delete_comm_item(name: str) -> dict[str, Any]:
        """从目录里移除通讯项；仍被流程引用时拒绝（409）。"""
        require_writable(ctx)
        db = ctx.data_for("")
        row = db.one("SELECT label FROM comm_items WHERE name = ? AND deleted_at IS NULL", (name,))
        if row is None:
            raise HTTPException(404, f"通讯项 {name} 没有在目录里登记")
        flows = _flow_usage(db).get(name, {}).get("flows", [])
        if flows:
            raise HTTPException(409, f"通讯项 {name} 仍被流程引用（{'、'.join(flows[:3])}），请先改这些流程")
        db.execute("UPDATE comm_items SET deleted_at = ?, updated_at = ? WHERE name = ?", (utc_now(), utc_now(), name))
        return {"ok": True, "name": name, "label": row["label"], "message": f"通讯项 {name} 已从目录移除"}

    # ---- 产品 / 工站 ----

    def register_master(kind: str) -> None:
        entity, label = _MASTER[kind]
        table = "products" if kind == "products" else "stations"

        @router.get(f"/mes/{kind}")
        def list_items(
            include_disabled: bool = True, site: str = Query(default="", max_length=64)
        ) -> dict[str, Any]:
            """主数据列表（流程编辑器的产品 / 工站下拉数据源）；云端不指定站点时列出全部站点的。

            已删除的不出现；``include_disabled=false`` 时连停用的也不出现。
            """
            where = "WHERE deleted_at IS NULL" if include_disabled else "WHERE deleted_at IS NULL AND enabled = 1"
            items: list[dict[str, Any]] = []
            for code, db, _storage in ctx.targets(site):
                for row in db.all(f"SELECT * FROM {table} {where} ORDER BY code"):
                    item = entity_payload(entity, row)
                    item.pop("deleted", None)
                    items.append({**item, "source": "hub", "updated_at": row["updated_at"], "site": code})
            return {"mode": "hub", "items": items}

        def check_code(code: str) -> str:
            code = code.strip()
            if not code:
                raise HTTPException(422, "编号不能为空")
            if len(code) > 64 or _WHITESPACE.search(code):
                raise HTTPException(422, "编号不能超过 64 个字符，且不能含空白字符")
            if kind == "stations" and not STATION_CODE_PATTERN.fullmatch(code):
                raise HTTPException(422, "工站编号仅允许字母、数字、点、下划线、连字符，且以字母或数字开头")
            return code

        @router.post(f"/mes/{kind}", status_code=201)
        def create_item(payload: MasterItemPayload, request: Request) -> dict[str, Any]:
            """添加产品 / 工站：保存即下发到各终端；编号已存在返回 409。"""
            require_writable(ctx)
            code = check_code(payload.code)
            db = ctx.data_for("")
            current = db.one(f"SELECT * FROM {table} WHERE code = ?", (code,))
            if current is not None and current["deleted_at"] is None:
                raise HTTPException(409, f"编号已存在：{code}")
            data = {key: value for key, value in payload.model_dump().items() if value is not None}
            data["code"] = code
            return _save_master(ctx, request, kind, code, data, current=current, creating=True)

        @router.put(f"/mes/{kind}/{{code}}")
        def update_item(code: str, payload: MasterItemPayload, request: Request) -> dict[str, Any]:
            """修改产品 / 工站：只更新请求里带上的字段（页面的启用 / 停用只发 ``{enabled}``）。保存即下发。"""
            require_writable(ctx)
            db = ctx.data_for("")
            current = db.one(f"SELECT * FROM {table} WHERE code = ?", (code,))
            if current is None or current["deleted_at"] is not None:
                raise HTTPException(404, f"编号不存在：{code}")
            changes = payload.model_dump(exclude_unset=True)
            changes.pop("code", None)
            if changes.get("enabled") is None:
                changes.pop("enabled", None)
            return _save_master(ctx, request, kind, code, {**entity_payload(entity, current), **changes}, current=current)

        @router.delete(f"/mes/{kind}/{{code}}")
        def delete_item(code: str, request: Request) -> dict[str, Any]:
            """删除产品 / 工站：仍被流程或工站引用时拒绝（409）。各终端同步删除；历史报告不受影响。"""
            require_writable(ctx)
            db = ctx.data_for("")
            current = db.one(f"SELECT * FROM {table} WHERE code = ?", (code,))
            if current is None:
                raise HTTPException(404, f"编号不存在：{code}")
            if current["deleted_at"] is not None:
                return {"ok": True, "code": code, "name": current["name"], "message": f"{label} {current['name']} 已经删除"}
            result = ctx.apply(
                db, entity, code, "delete", base_revision=int(current["revision"]), actor=_username(request)
            )
            return {
                "ok": True,
                "code": code,
                "name": current["name"],
                "message": f"{label}「{current['name']}」已删除，各终端会同步移除",
                "revision": int(result["revision"]),
            }

    register_master("products")
    register_master("stations")

    # ---- 报告 ----

    def report_filters(
        sn: str, status: str, mes_status: str, product_model: str, station: str, date_from: str, date_to: str
    ) -> tuple[list[str], list[Any]]:
        """报告列表的筛选条件（SQL 片段列表与参数），与终端的筛选一致；日期按统计口径的时区换算成 UTC。"""
        conditions: list[str] = []
        params: list[Any] = []
        if sn.strip():
            conditions.append("sn LIKE ?")
            params.append(f"%{sn.strip()}%")
        if status:
            if status not in {"PASS", "FAIL"}:
                raise HTTPException(422, "报告状态筛选值无效")
            conditions.append("status = ?")
            params.append(status)
        if mes_status:
            if mes_status not in {"PENDING", "UPLOADING", "SUCCESS", "FAILED"}:
                raise HTTPException(422, "MES 状态筛选值无效")
            conditions.append("mes_status = ?")
            params.append(mes_status)
        if product_model.strip():
            conditions.append("product_model = ?")
            params.append(product_model.strip())
        if station.strip():
            conditions.append("station_code = ?")
            params.append(station.strip())
        for text, operator in ((date_from, ">="), (date_to, "<")):
            bounds = _local_day_bounds(text)
            if text.strip() and bounds is None:
                raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
            if bounds is not None:
                conditions.append(f"finished_at {operator} ?")
                params.append(bounds[0 if operator == ">=" else 1])
        return conditions, params

    def report_item(row: Any, site: str, names: dict[str, str]) -> dict[str, Any]:
        """报告行 → 列表项（字段名与终端一致，不含完整报告 JSON）。"""
        return {
            "id": row["report_no"],
            "report_no": row["report_no"],
            "run_id": row["run_id"],
            "site": site,
            "sn": row["sn"],
            "product_model": row["product_model"],
            "station": row["station_code"],
            "station_code": row["station_code"],
            "device_id": row["device_id"] or "",
            "flow_uid": row["flow_uid"],
            "script_name": names.get(str(row["flow_uid"] or ""), ""),
            "script_version": row["flow_version"],
            "status": row["status"],
            "summary": _loads(row["summary_json"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
            "mes_status": row["mes_status"],
            "mes_attempts": row["mes_attempts"],
            "mes_response": row["mes_response"],
            "uploaded_at": row["uploaded_at"],
            "deleted_at": row["deleted_at"],
            "deleted_by": row["deleted_by"],
        }

    @router.get("/reports")
    def list_reports(
        request: Request,
        sn: str = Query(default="", max_length=120),
        status: str = Query(default="", max_length=16),
        mes_status: str = Query(default="", max_length=16),
        product_model: str = Query(default="", max_length=64),
        station: str = Query(default="", max_length=64),
        date_from: str = Query(default="", max_length=10),
        date_to: str = Query(default="", max_length=10),
        deleted: bool = False,
        include_revision: bool = False,
        site: str = Query(default="", max_length=64),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """报告列表：SN 模糊搜索 + 结果 / MES 状态 / 型号 / 工站 / 日期筛选，按完成时间倒序分页。

        ``deleted=true`` 查回收站（需 ``reports_trash`` 功能）。云端不指定站点时跨全部站点查询：各站点各取前
        ``offset + limit`` 条，合并后再排序分页。
        """
        if deleted and not has_feature(request.state.user, "reports_trash"):
            raise HTTPException(403, "没有报告回收站的访问权限，请联系管理员分配")
        if not deleted and not has_feature(request.state.user, "reports"):
            raise HTTPException(403, "没有测试报告的访问权限，请联系管理员分配")
        conditions, params = report_filters(sn, status, mes_status, product_model, station, date_from, date_to)
        conditions.append("deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL")
        clause = " AND ".join(conditions)
        targets = list(ctx.targets(site))
        total = 0
        merged: list[tuple[str, Any]] = []
        page: list[tuple[str, Any]] = []
        extra = {}
        for code, db, _storage in targets:
            with db.session() as connection:
                connection.execute("BEGIN")
                total += connection.execute(f"SELECT COUNT(*) FROM reports WHERE {clause}", tuple(params)).fetchone()[0]
                if len(targets) == 1:
                    page = [
                        (code, row)
                        for row in connection.execute(
                            f"SELECT {_REPORT_COLUMNS} FROM reports WHERE {clause} "
                            "ORDER BY finished_at DESC, report_no DESC LIMIT ? OFFSET ?",
                            (*params, limit, offset),
                        )
                    ]
                else:
                    # 跨站点归并：每个站点各取前 offset+limit 行（不做 2000 硬封顶，否则深分页丢页）
                    merged.extend(
                        (code, row)
                        for row in connection.execute(
                            f"SELECT {_REPORT_COLUMNS} FROM reports WHERE {clause} "
                            "ORDER BY finished_at DESC, report_no DESC LIMIT ?",
                            (*params, offset + limit),
                        )
                    )
                if deleted and include_revision and not ctx.cloud and len(conditions) == 1:
                    extra["trash_revision"] = trash_revision(connection)
        if len(targets) != 1:
            merged.sort(key=lambda pair: (str(pair[1]["finished_at"] or ""), str(pair[1]["report_no"])), reverse=True)
            page = merged[offset : offset + limit]
        names: dict[str, dict[str, str]] = {}
        for code, db, _storage in targets:
            uids = sorted({str(row["flow_uid"]) for site_code, row in page if site_code == code and row["flow_uid"]})
            if uids:
                names[code] = flow_names(db, uids)
        return {"total": total, "items": [report_item(row, code, names.get(code, {})) for code, row in page], **extra}

    def locate_report(report_no: str, request: Request, site: str) -> tuple[str, Any, Any, Any]:
        """按报告号找报告：云端不指定站点时在各站点里找，只有一个站点有就返回它。回收站里的需 ``reports_trash`` 功能。

        行里带 ``artifact_path``：读报告文件按库里存的路径走，不按报告号重新拼。
        """
        matches = []
        for code, db, storage in ctx.targets(site):
            row = db.one(f"SELECT {_REPORT_COLUMNS}, artifact_path FROM reports WHERE report_no = ?", (report_no,))
            if row is not None:
                matches.append((code, db, storage, row))
        if not matches:
            raise HTTPException(404, "报告不存在")
        if len(matches) > 1:
            raise HTTPException(409, f"多个站点都有报告 {report_no}，请指定站点（?site=站点编号）")
        code, db, storage, row = matches[0]
        if row["deleted_at"] and not has_feature(request.state.user, "reports_trash"):
            raise HTTPException(404, "报告不存在")
        return code, db, storage, row

    def journal_state(
        connection: Any, request: Request, report_no: str, action: str, run_id: str
    ) -> None:
        """报告状态变化记进上行日志，云端跟着变（等对应的运行包先送达）。云端没有上行日志，不记。

        带上操作人：云端的回收站里同样能看到这份报告是谁删的。
        """
        journal = ctx.journal
        if journal is not None and journal.active:
            journal.record(
                connection, "report.state", f"{report_no}:{action}",
                {"report_no": report_no, "action": action, "at": utc_now(), "username": _username(request)},
                depends_on=run_id or None,
            )

    @router.get("/reports/{report_no}")
    def get_report(report_no: str, request: Request, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """报告详情：完整报告 JSON（含流程快照、测试项、控制流、烧录记录）+ 列表字段。

        数据库里还有记录但报告文件已经不在了返回 410（磁盘被清理、迁移时丢了文件），其余读取失败才是 500。
        """
        code, _db, storage, row = locate_report(report_no, request, site)
        try:
            report = json.loads(storage.read_report(row["artifact_path"]))
        except FileNotFoundError as exc:
            raise HTTPException(410, f"报告 {report_no} 的文件已经不在服务器上（记录还在，文件可能在清理磁盘或迁移时丢失）") from exc
        except (OSError, EOFError, ValueError) as exc:
            raise HTTPException(500, f"报告文件读取失败：{exc}") from exc
        images = storage.list_report_images(str(row["artifact_path"] or ""))
        attachments = storage.list_report_attachments(str(row["artifact_path"] or ""))
        return {**report, **report_item(row, code, {}), "images": images, "attachments": attachments}

    @router.get("/reports/{report_no}/images/{filename}")
    def report_image(
        report_no: str, filename: str, request: Request, site: str = Query(default="", max_length=64)
    ) -> FileResponse:
        """报告附带的摄像头抓图：权限与回收站可见性同报告详情，只发索引内且真实存在的图片。"""
        _code, _db, storage, row = locate_report(report_no, request, site)
        try:
            path = storage.report_image_file(str(row["artifact_path"] or ""), filename)
        except ValueError:
            raise HTTPException(404, "图片不存在") from None
        media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})

    @router.get("/reports/{report_no}/attachments/{filename}")
    def report_attachment(
        report_no: str, filename: str, request: Request, site: str = Query(default="", max_length=64)
    ) -> FileResponse:
        """报告随附的 Excel 附件（.xlsx）：权限与报告详情一致，只发索引内真实存在的文件。"""
        _code, _db, storage, row = locate_report(report_no, request, site)
        try:
            path = storage.report_attachment_file(str(row["artifact_path"] or ""), filename)
        except ValueError:
            raise HTTPException(404, "附件不存在") from None
        return FileResponse(
            path,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=attachment_headers(path.name, "report-data.xlsx"),
        )

    @router.get("/reports/{report_no}/download")
    def download_report(report_no: str, request: Request, site: str = Query(default="", max_length=64)) -> Response:
        """下载报告 JSON 文件（文件名即报告编号）。"""
        _code, _db, storage, row = locate_report(report_no, request, site)
        try:
            content = storage.read_report(row["artifact_path"])
        except FileNotFoundError as exc:
            raise HTTPException(410, f"报告 {report_no} 的文件已经不在服务器上") from exc
        except (OSError, EOFError) as exc:
            raise HTTPException(500, f"报告文件读取失败：{exc}") from exc
        return Response(
            content=content,
            media_type="application/json",
            headers=attachment_headers(f"{report_no}.json", "report.json"),
        )

    @router.delete("/reports/{report_no}")
    def delete_report(report_no: str, request: Request, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """删除报告（需 ``reports_trash`` 功能）：进回收站而不是直接抹掉，可随时恢复。

        删除后这份报告不再计入复测次数、看板统计；已经上传到 MES 的数据不受影响。
        """
        require_writable(ctx)
        code, db, _storage, row = locate_report(report_no, request, site)
        if row["deleted_at"]:
            raise HTTPException(409, "报告已经在回收站里")
        now = utc_now()
        with db.transaction() as connection:
            changed = connection.execute(
                "UPDATE reports SET deleted_at = ?, deleted_by = ? WHERE report_no = ? AND deleted_at IS NULL",
                (now, _username(request), report_no),
            )
            if not changed.rowcount:
                raise HTTPException(409, "报告状态已变化，请刷新后再操作")
            fresh = connection.execute(f"SELECT {_REPORT_COLUMNS} FROM reports WHERE report_no = ?", (report_no,)).fetchone()
            journal_state(connection, request, report_no, "delete", str(row["run_id"] or ""))
        # 删除后这份报告不再计入统计：看板与统计页的缓存立即失效（恢复 / 彻底删除同理）
        note_data_changed()
        return {"message": f"报告 {report_no} 已移入回收站", "report": report_item(fresh, code, {})}

    @router.post("/reports/{report_no}/restore")
    def restore_report(report_no: str, request: Request, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """从回收站恢复报告（需 ``reports_trash`` 功能）。"""
        require_writable(ctx)
        code, db, _storage, row = locate_report(report_no, request, site)
        if not row["deleted_at"]:
            raise HTTPException(409, "报告不在回收站里")
        with db.transaction() as connection:
            changed = connection.execute(
                "UPDATE reports SET deleted_at = NULL, deleted_by = NULL WHERE report_no = ? AND deleted_at IS NOT NULL",
                (report_no,),
            )
            if not changed.rowcount:
                raise HTTPException(409, "报告状态已变化，请刷新后再操作")
            fresh = connection.execute(f"SELECT {_REPORT_COLUMNS} FROM reports WHERE report_no = ?", (report_no,)).fetchone()
            journal_state(connection, request, report_no, "restore", str(row["run_id"] or ""))
        note_data_changed()
        return {"message": f"报告 {report_no} 已恢复", "report": report_item(fresh, code, {})}

    @router.delete("/reports/{report_no}/purge")
    def purge_report(report_no: str, request: Request, site: str = Query(default="", max_length=64)) -> dict[str, Any]:
        """彻底删除回收站里的报告（需 ``reports_trash`` 功能）：连同报告文件一起删除，不可恢复。

        只能对回收站里的报告执行（移入回收站是第一步确认，这里是第二步）；谁删的哪份会留在操作日志里。
        """
        require_writable(ctx)
        _code, db, storage, row = locate_report(report_no, request, site)
        if not row["deleted_at"]:
            raise HTTPException(409, "只能彻底删除回收站里的报告")
        with db.transaction() as connection:
            changed = connection.execute(
                "DELETE FROM reports WHERE report_no = ? AND deleted_at IS NOT NULL", (report_no,)
            )
            if not changed.rowcount:
                raise HTTPException(409, "报告已移出回收站，请刷新后再操作")
            journal_state(connection, request, report_no, "purge", str(row["run_id"] or ""))
        discard_artifact(db, storage, str(row["artifact_path"] or ""))
        note_data_changed()
        return {"ok": True, "report_no": report_no, "message": f"报告 {report_no} 已彻底删除"}

    @router.post("/reports/empty-trash")
    def empty_trash(
        request: Request, site: str = Query(default="", max_length=64),
        expected_count: int | None = Query(default=None, ge=0),
        expected_revision: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        """清空回收站（需 ``reports_trash`` 功能）：彻底删除全部已删除的报告及其文件。"""
        require_writable(ctx)
        count = 0
        for code, db, storage in ctx.targets(site):
            with db.transaction() as connection:
                rows = connection.execute(
                    "SELECT report_no, run_id, artifact_path FROM reports WHERE deleted_at IS NOT NULL"
                ).fetchall()
                if expected_revision is not None and expected_revision != trash_revision(connection):
                    raise HTTPException(409, "回收站内容已变化，请刷新并重新确认")
                if expected_count is not None and len(rows) != expected_count:
                    raise HTTPException(409, "回收站报告数量已变化，请刷新并重新确认")
                for row in rows:
                    connection.execute("DELETE FROM reports WHERE report_no = ?", (row["report_no"],))
                    journal_state(connection, request, str(row["report_no"]), "purge", str(row["run_id"] or ""))
            for row in rows:
                discard_artifact(db, storage, str(row["artifact_path"] or ""))
            count += len(rows)
        if count:
            note_data_changed()
        return {"message": f"已彻底删除 {count} 份报告", "count": count}

    return router


def _save_master(
    ctx: HubContext,
    request: Request,
    kind: str,
    code: str,
    data: dict[str, Any],
    *,
    current: Any,
    creating: bool = False,
) -> dict[str, Any]:
    """经统一写入入口保存一条产品 / 工站（校验 → 写表 → 变更日志 → 唤醒终端）。"""
    entity, label = _MASTER[kind]
    table = "products" if kind == "products" else "stations"
    name = str(data.get("name") or "").strip()
    if not name:
        raise HTTPException(422, "名称不能为空")
    data = {**data, "name": name}
    if data.get("enabled") is None:
        data.pop("enabled", None)
    db = ctx.data_for("")
    result = ctx.apply(
        db, entity, code, "upsert", data, int(current["revision"]) if current is not None else 0,
        actor=_username(request),
    )
    row = db.one(f"SELECT * FROM {table} WHERE code = ?", (code,))
    item = entity_payload(entity, row)
    item.pop("deleted", None)
    return {
        "message": f"{label}「{name}」已{'添加' if creating else '更新'}，正在下发到各终端",
        "item": {**item, "source": "hub", "updated_at": row["updated_at"], "site": ""},
        "revision": int(result["revision"]),
    }


def _local_day_bounds(text: str) -> tuple[str, str] | None:
    """本地日期（YYYY-MM-DD）→ 这一天在 UTC 里的 [起, 止)。格式不对返回 None。按统计口径的时区偏移换算。"""
    text = text.strip()
    if not text:
        return None
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    start = (day - timedelta(minutes=utc_offset_minutes())).replace(tzinfo=UTC)
    return _utc_text(start), _utc_text(start + timedelta(days=1))
