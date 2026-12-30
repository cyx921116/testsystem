"""Hub 固件仓库：清单在数据库（firmware 表），文件按内容哈希存在数据目录的 firmware/<sha256>。

流程里的烧录步骤按**文件名**引用固件（与终端一致），所以固件名就是文件名；同名固件的
多条行 = 它的版本历史（active 标出当前版本，同名恰有一条 live 的 active 行）。重新上传
同一文件的新内容 = 新增一个版本并设为当前，旧版本的行和文件都保留。
同一个文件用两个名字发布时只存一份文件（按内容去重），所以删文件前要先确认没有别的名字还指着它。

控制台在 ``/api/firmware`` 上传、校验、删除、切当前版本（浏览器用户，要有固件管理功能）：上传即释放——
文件收进仓库后经 ``apply_change`` 登记，进变更日志，终端的长轮询被唤醒后来拉清单、下载文件。
终端通过 ``GET /api/v1/firmware/{name}/download`` 拉取**当前版本**的文件，校验 sha256 与大小后登记进自己的
固件仓。流程校验时用 ``firmware_resolver`` 到这个仓库里确认烧录步骤引用的固件确实已经发布。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..change_note import require_change_note
from .config import firmware_dir
from .devices import device_dependency
from ..utils import utc_now

if TYPE_CHECKING:
    from .context import HubContext

logger = logging.getLogger("testsystem")

#: 「未指定部件」的展示口径，不能作为部件名登记（与终端一致）
RESERVED_FIRMWARE_COMPONENT = "通用"


class FirmwareComponentPayload(BaseModel):
    """固件部件新增请求体：部件名（控制台「部件管理」维护，与终端接口同形）。"""

    name: str = Field(min_length=1, max_length=64)


class FirmwareComponentRenamePayload(BaseModel):
    """固件部件改名请求体：新部件名（引用该部件的固件条目会一并更新）。"""

    name: str = Field(min_length=1, max_length=64)

#: 固件名（= 文件名）：不以点开头，不含路径分隔符和 Windows 文件名里的非法字符，最长 120 位。
#: 名字会被终端原样当作磁盘文件名，所以在这里一次限制死
FIRMWARE_NAME_PATTERN = re.compile(r"^[^\x00-\x1f\x7f/\\:*?\"<>|.][^\x00-\x1f\x7f/\\:*?\"<>|]{0,119}$")
#: 与终端固件仓的清单文件重名的固件不能有（会把 firmware.json 盖掉）
RESERVED_NAMES = ("firmware.json",)
#: 单个固件文件的大小上限（MCU / 运控固件通常只有几 MB，512 MB 已远超实际）
MAX_FIRMWARE_BYTES = 512 * 1024 * 1024
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def valid_firmware_name(name: str) -> bool:
    """这个名字能不能当固件名（也就是文件名）用。"""
    value = str(name or "")
    return (
        bool(FIRMWARE_NAME_PATTERN.fullmatch(value))
        and value == value.strip()
        and not value.endswith(".")
        and value.lower() not in RESERVED_NAMES
    )


def valid_sha256(value: str) -> bool:
    return bool(_SHA256_PATTERN.fullmatch(str(value or "").strip().lower()))


class FirmwareStore:
    """固件文件的存取：``<数据目录>/firmware/<sha256>``。只按内容哈希找文件，不看名字。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else firmware_dir()

    def path_for(self, sha256: str) -> Path:
        return self.root / str(sha256)

    def has(self, sha256: str) -> bool:
        return self.path_for(sha256).is_file()

    def save_stream(self, stream: BinaryIO, *, max_bytes: int = MAX_FIRMWARE_BYTES) -> tuple[str, int]:
        """把一个输入流收进仓库，返回（sha256, 大小）。

        边读边算哈希、边写临时文件，读完再改名成 ``<sha256>``：中断不会留下半截的“正式”文件。
        同样内容的文件已经在仓库里时直接丢弃临时文件。
        """
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.root / f".upload-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        digest = hashlib.sha256()
        size = 0
        try:
            with open(temp, "wb") as handle:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(f"固件文件超过 {max_bytes // (1024 * 1024)} MB 上限")
                    digest.update(chunk)
                    handle.write(chunk)
            if size == 0:
                raise ValueError("固件文件是空的")
            sha256 = digest.hexdigest()
            target = self.path_for(sha256)
            if target.is_file():
                temp.unlink()
            else:
                os.replace(temp, target)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return sha256, size

    def open_path(self, sha256: str) -> Path:
        """取文件路径；文件不在（磁盘被清理过、从别的机器迁来时漏了）时报错，而不是返回一个打不开的路径。"""
        path = self.path_for(sha256)
        if not path.is_file():
            raise FileNotFoundError(f"固件文件丢失（sha256 {str(sha256)[:12]}…），请在控制台重新上传")
        return path

    def discard(self, sha256: str) -> bool:
        """删除文件；调用前要确认没有别的固件名还引用这个哈希。返回是否真的删了。"""
        try:
            self.path_for(sha256).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            # 删除清单已经提交，Windows 上正在下载的文件可能仍被占用。
            # 交给后续孤儿清理重新检查引用，避免阻断变更通知或误删重新发布的同内容文件。
            logger.warning("固件文件 %s 暂未清理，等待后续孤儿清理：%s", sha256[:12], exc)
            return False

    def sweep(self, live: set[str], *, min_age_s: int = 3600) -> int:
        """清掉仓库里没有任何固件名引用的文件和上传中断留下的临时文件，返回删除个数。

        只动修改时间早于 ``min_age_s`` 秒的文件：正在上传的临时文件、刚收进仓库还没来得及登记的文件都还“很新”，
        不会被误删。孤儿文件来自“文件收进仓库了，但登记没成功”（校验不过、并发冲突）。
        """
        if not self.root.is_dir():
            return 0
        cutoff = time.time() - max(0, int(min_age_s))
        removed = 0
        for path in self.root.iterdir():
            if not path.is_file() or path.stat().st_mtime >= cutoff:
                continue
            if path.name.startswith((".upload-", ".staging-")) or (valid_sha256(path.name) and path.name not in live):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    logger.warning("清理固件仓库里的孤儿文件失败：%s", path.name)
        return removed

    def verify_file(self, sha256: str, size: int) -> bool:
        """仓库里的文件是否仍是登记时的内容（重算 sha256 与大小）。"""
        try:
            path = self.open_path(sha256)
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except (OSError, ValueError):
            return False
        return digest.hexdigest() == str(sha256).lower() and path.stat().st_size == int(size)

    def sweep_orphans(self, query: Any) -> int:
        """按固件清单清理孤儿文件；``query(sql, params)`` 返回行列表（传 ``db.all``）。"""
        live = {str(row["sha256"]) for row in query("SELECT DISTINCT sha256 FROM firmware WHERE deleted_at IS NULL", ())}
        return self.sweep(live)


def firmware_resolver(db: Any, store: FirmwareStore) -> Any:
    """构造流程校验用的固件解析函数（``compiler.FirmwareResolver``）。

    与终端 ``find_firmware`` 同一套口径：裸固件名 = 当前版本，条目 ID / 名称@版本 = 钉住的具体版本。
    """

    def resolve(name_or_id: str) -> dict[str, Any]:
        needle = str(name_or_id).strip()
        row = db.one(
            "SELECT name, version, sha256, size FROM firmware WHERE name = ? AND deleted_at IS NULL "
            "ORDER BY active DESC, revision DESC LIMIT 1",
            (needle,),
        )
        if row is None:
            row = db.one(
                "SELECT name, version, sha256, size FROM firmware WHERE id = ? AND deleted_at IS NULL", (needle,)
            )
        if row is None and "@" in needle:
            name, _, version = needle.rpartition("@")
            if name:
                row = db.one(
                    "SELECT name, version, sha256, size FROM firmware WHERE name = ? AND version = ? "
                    "AND deleted_at IS NULL ORDER BY revision DESC LIMIT 1",
                    (name, version),
                )
        if row is None:
            raise LookupError(f"固件未登记：{needle}（请先在主服务端的「固件」页上传并释放）")
        if not store.has(row["sha256"]):
            raise LookupError(f"固件文件丢失：{row['name']}（请在主服务端的「固件」页重新上传）")
        return dict(row)

    return resolve


def _flash_refs(document: Any) -> list[str]:
    from ..compiler import iter_test_nodes

    refs: list[str] = []
    if not isinstance(document, dict):
        return refs
    for node in iter_test_nodes(document):
        actions = node.get("actions") if isinstance(node, dict) else None
        for action in actions or []:
            if not isinstance(action, dict):
                continue
            raw = None
            if action.get("type") == "flash":
                raw = action.get("firmware")
            elif action.get("type") == "execute" and action.get("operation") == "firmware_upgrade":
                params = action.get("params") if isinstance(action.get("params"), dict) else {}
                raw = params.get("firmware")
            if isinstance(raw, str) and raw.strip() and "${" not in raw and raw.strip() not in refs:
                refs.append(raw.strip())
    return refs


def _ref_targets_firmware(ref: str, name: str) -> bool:
    """一条固件引用是否指向这个固件名（裸名称跟当前版本；名称@版本钉住具体版本，名字部分相同）。"""
    if "@" in ref:
        base, _, _ = ref.rpartition("@")
        return base == name
    return ref == name


def flows_using_firmware(query: Any, name: str) -> list[dict[str, Any]]:
    """哪些未删除的流程里有烧录步骤引用这个固件名（删整个固件前用它拦一下）。

    裸名称与 名称@版本 两种写法都算——删整个固件名会把钉住的具体版本一并带走。
    ``query(sql, params)`` 返回行列表：传 ``db.all``，或者事务里的
    ``lambda sql, params: connection.execute(sql, params).fetchall()``。
    """
    used: list[dict[str, Any]] = []
    for row in query(
        "SELECT uid, name, version, definition_json FROM flows "
        "WHERE deleted_at IS NULL AND definition_json LIKE ? ORDER BY name",
        (f"%{name}%",),
    ):
        try:
            document = json.loads(row["definition_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if any(_ref_targets_firmware(ref, name) for ref in _flash_refs(document)):
            used.append({"uid": row["uid"], "name": row["name"], "version": int(row["version"])})
    return used


def flows_pinning_firmware_version(db: Any, name: str, version: str) -> list[dict[str, Any]]:
    """哪些未删除的流程用 名称@版本 钉住了这一版（单独删除这个版本前拦一下）。"""
    pinned = f"{name}@{version}"
    used: list[dict[str, Any]] = []
    for row in db.all(
        "SELECT uid, name, version, definition_json FROM flows WHERE deleted_at IS NULL ORDER BY name"
    ):
        try:
            document = json.loads(row["definition_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if pinned in _flash_refs(document):
            used.append({"uid": row["uid"], "name": row["name"], "version": int(row["version"])})
    return used


def create_firmware_router(ctx: HubContext) -> APIRouter:
    """构建设备侧的固件分发路由（只有厂内 Hub 有固件；云端不注册）。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 固件分发"])
    require_device = device_dependency(ctx.identity)

    @router.get("/firmware/{name}/manifest")
    def manifest(
        name: str,
        version: str = Query(default="", max_length=64),
        device: Any = Depends(require_device),
    ) -> dict[str, Any]:
        """设备侧只读固件清单：默认当前发布版；``?version=x.y`` 取指定版本（含版本号、sha256、大小）。"""
        db = ctx.data_for(device["site_code"])
        ver = str(version or "").strip()
        if ver:
            row = db.one(
                "SELECT name, version, active, size, sha256, product_model, component, description FROM firmware WHERE name = ? AND version = ? "
                "AND deleted_at IS NULL ORDER BY revision DESC LIMIT 1",
                (name, ver),
            )
        else:
            row = db.one(
                "SELECT name, version, active, size, sha256, product_model, component, description FROM firmware WHERE name = ? AND deleted_at IS NULL "
                "ORDER BY active DESC, revision DESC LIMIT 1",
                (name,),
            )
        if row is None:
            raise HTTPException(404, f"固件 {name} 没有发布到服务器")
        return {
            "name": str(row["name"]), "version": str(row["version"]), "active": bool(row["active"]),
            "size": int(row["size"]), "sha256": str(row["sha256"]),
            "product_model": str(row["product_model"] or ""), "component": str(row["component"] or ""),
            "description": str(row["description"] or ""),
        }

    @router.get("/firmware/{name}/download")
    def download(
        name: str,
        version: str = Query(default="", max_length=64),
        device: Any = Depends(require_device),
    ) -> FileResponse:
        """下载固件文件（流式返回）：默认当前发布版；``?version=x.y`` 取指定版本（流程钉住 名称@版本 用）。"""
        db = ctx.data_for(device["site_code"])
        ver = str(version or "").strip()
        if ver:
            row = db.one(
                "SELECT name, size, sha256 FROM firmware WHERE name = ? AND version = ? AND deleted_at IS NULL "
                "ORDER BY revision DESC LIMIT 1",
                (name, ver),
            )
        else:
            row = db.one(
                "SELECT name, size, sha256 FROM firmware WHERE name = ? AND deleted_at IS NULL "
                "ORDER BY active DESC, revision DESC LIMIT 1",
                (name,),
            )
        if row is None:
            raise HTTPException(404, f"固件 {name} 没有发布到服务器")
        try:
            path = ctx.firmware.open_path(row["sha256"])
        except FileNotFoundError as exc:
            raise HTTPException(410, str(exc)) from exc
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename=name,
            headers={
                # 响应头只能是 ASCII：固件名与版本可能是中文，只放哈希和大小（名字在下载地址里）
                "X-Firmware-Sha256": str(row["sha256"]),
                "X-Firmware-Size": str(int(row["size"])),
                # 地址按名字而不是按内容：同名固件重新发布后内容会变，所以每次都要重新确认
                "Cache-Control": "private, no-cache",
            },
        )

    @router.post("/firmware/upload")
    async def device_upload_firmware(
        request: Request,
        name: str = Query(min_length=1, max_length=255),
        version: str = Query(min_length=1, max_length=64),
        product_model: str = Query(default="", max_length=64),
        component: str = Query(default="", max_length=64),
        description: str = Query(default="", max_length=500),
        set_active: bool = Query(default=True),
        device: Any = Depends(require_device),
    ) -> dict[str, Any]:
        """终端把本地新登记的固件上传到 Hub 固件仓并发布下发（与控制台上传同规则，双向同步用）。"""
        import os

        filename = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not valid_firmware_name(filename):
            raise HTTPException(422, f"固件名 {filename!r} 不能用作文件名")
        db = ctx.data_for(device["site_code"])
        store = ctx.firmware
        store.root.mkdir(parents=True, exist_ok=True)
        staging = store.root / f".staging-dev-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        size = 0
        try:
            with open(staging, "wb") as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_FIRMWARE_BYTES:
                        raise HTTPException(422, f"固件文件超过 {MAX_FIRMWARE_BYTES // (1024 * 1024)} MB 上限")
                    await run_in_threadpool(handle.write, chunk)
            if size == 0:
                raise HTTPException(422, "固件文件内容是空的")
            with open(staging, "rb") as handle:
                sha256, stored = await run_in_threadpool(store.save_stream, handle)
        finally:
            staging.unlink(missing_ok=True)
        current = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM firmware WHERE name = ?", (filename,))
        actor = f"终端 {device['name'] or device['station_code']}"
        result = ctx.apply(
            db,
            "firmware",
            filename,
            "upsert",
            {
                "version": version.strip(),
                "product_model": product_model.strip(),
                "component": component.strip(),
                "description": description.strip(),
                "size": stored,
                "sha256": sha256,
                "set_active": set_active,
                "updated_at": utc_now(),
            },
            int(current["revision"]),
            actor=actor,
            merge_latest=True,
        )
        await run_in_threadpool(store.sweep_orphans, db.all)
        return {"revision": int(result["revision"]), "sha256": sha256, "size": stored}

    @router.post("/firmware/activate-sha")
    def device_activate_firmware(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """终端切换当前版本指针后同步到 Hub（按名称 + sha256 找到 Hub 版本行设为当前并广播）。"""
        db = ctx.data_for(device["site_code"])
        name = str(payload.get("name") or "").strip()
        sha256 = str(payload.get("sha256") or "").strip().lower()
        row = db.one(
            "SELECT id, version FROM firmware WHERE name = ? AND sha256 = ? AND deleted_at IS NULL "
            "ORDER BY revision DESC LIMIT 1",
            (name, sha256),
        )
        if row is None:
            raise HTTPException(404, f"固件 {name} 的该版本不在 Hub 固件仓中")
        actor = f"终端 {device['name'] or device['station_code']}"
        ctx.apply_activate_firmware(db, str(row["id"]), actor=actor)
        return {"ok": True, "version": str(row["version"])}

    @router.delete("/firmware/{name}")
    def device_delete_firmware(name: str, device: Any = Depends(require_device)) -> dict[str, Any]:
        """终端删除本地固件后同步删除到 Hub（Hub 上会校验是否仍被流程引用）。"""
        db = ctx.data_for(device["site_code"])
        current = db.one(
            "SELECT revision FROM firmware WHERE name = ? ORDER BY (deleted_at IS NULL) DESC, active DESC LIMIT 1",
            (name,),
        )
        if current is None:
            return {"ok": True, "deleted": False}
        actor = f"终端 {device['name'] or device['station_code']}"
        ctx.apply(
            db, "firmware", name, "delete", {"updated_at": utc_now()},
            int(current["revision"]), actor=actor, merge_latest=True,
        )
        return {"ok": True, "deleted": True}


    return router


# ---------- 控制台：上传 / 校验 / 删除 ----------

#: 列表里每份固件最多带几个引用它的流程名
USED_BY_LIMIT = 20


def _entry(row: Any) -> dict[str, Any]:
    """固件版本行 → 控制台接口输出（与终端固件仓清单的条目同形，另带版本来源信息）。"""
    return {
        "id": row["id"],
        "name": row["name"],
        "active": bool(row["active"]),
        "version": row["version"],
        "product_model": row["product_model"],
        "component": row["component"],
        "description": row["description"],
        "size": int(row["size"]),
        "sha256": row["sha256"],
        "released_by": row["released_by"],
        "revision": int(row["revision"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _firmware_usage(db: Any) -> dict[str, list[str]]:
    """固件名 → 引用它的未删除流程（按烧录动作里的固定固件名，名称@版本 记到名字部分；
    ``${变量}`` 写法的要到运行时才知道）。"""
    used: dict[str, list[str]] = {}
    for flow in db.all("SELECT name, definition_json FROM flows WHERE deleted_at IS NULL ORDER BY name"):
        try:
            document = json.loads(flow["definition_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        for ref in _flash_refs(document):
            base = ref.rpartition("@")[0] if "@" in ref else ref
            used.setdefault(base, []).append(str(flow["name"]))
    return used


def create_firmware_console_router(ctx: HubContext) -> APIRouter:
    """构建控制台的固件管理路由（/api/firmware；浏览器用户，写操作要有固件管理功能，由中间件裁决）。"""
    router = APIRouter(prefix="/api/firmware", tags=["Hub 固件管理"])
    store = ctx.firmware

    def resolve_firmware_rows(name_or_id: str) -> tuple[list[Any], str]:
        """解析固件参数，返回（命中的版本行, 模式）。模式 ``name`` = 整个固件名（当前版本行代表），
        ``version`` = 单个版本行。优先级与终端一致：精确固件名 > 条目 ID > 名称@版本。"""
        needle = str(name_or_id).strip()
        db = ctx.data_for("")
        live = db.one(
            "SELECT * FROM firmware WHERE name = ? AND deleted_at IS NULL ORDER BY active DESC, revision DESC LIMIT 1",
            (needle,),
        )
        if live is not None:
            return [live], "name"
        exact = db.one("SELECT * FROM firmware WHERE id = ? AND deleted_at IS NULL", (needle,))
        if exact is not None:
            return [exact], "version"
        if "@" in needle:
            name, _, version = needle.rpartition("@")
            if name:
                row = db.one(
                    "SELECT * FROM firmware WHERE name = ? AND version = ? AND deleted_at IS NULL "
                    "ORDER BY revision DESC LIMIT 1",
                    (name, version),
                )
                if row is not None:
                    return [row], "version"
        raise HTTPException(404, f"固件 {name_or_id} 没有发布到服务器")

    def active_row(name: str) -> Any:
        row = ctx.data_for("").one(
            "SELECT * FROM firmware WHERE name = ? AND deleted_at IS NULL AND active = 1 LIMIT 1", (name,)
        )
        if row is None:
            raise HTTPException(404, f"固件 {name} 没有发布到服务器")
        return row

    @router.get("")
    def list_firmware() -> list[dict[str, Any]]:
        """固件版本清单（每个版本一行，active 标当前版本）：版本、适用产品、大小、sha256，
        另带引用它的流程、文件是否完好。前端按固件名分组展示版本历史。"""
        db = ctx.data_for("")
        used = _firmware_usage(db)
        return [
            {
                **_entry(row),
                "used_by": sorted(set(used.get(str(row["name"]), ())))[:USED_BY_LIMIT],
                "file_ok": store.has(row["sha256"]),
            }
            for row in db.all(
                "SELECT * FROM firmware WHERE deleted_at IS NULL ORDER BY name, active DESC, updated_at DESC"
            )
        ]

    @router.post("/upload", status_code=201, dependencies=[Depends(require_change_note)])
    async def upload_firmware(
        request: Request,
        name: str = Query(min_length=1, max_length=255),
        version: str = Query(min_length=1, max_length=64),
        product_model: str = Query(default="", max_length=64),
        component: str = Query(default="", max_length=64),
        description: str = Query(default="", max_length=500),
        set_active: bool = Query(default=True),
    ) -> dict[str, Any]:
        """上传并（默认）释放到全部终端：请求体是固件原始字节，元信息走查询参数（与终端的上传接口同形）。

        文件边收边落到仓库目录下的临时文件（不把整个文件读进内存），收完再交给仓库算哈希、按内容归档，
        最后经统一写入入口登记。同名固件重新上传 = 登记一个新版本：内容变了会新增版本行并设为当前，
        旧版本的行与文件保留，各终端随之重新下载；内容相同只改登记信息，不另增历史。
        ``set_active=false`` 只把这一版存进仓库不动当前版本（暂不发布）。
        """
        filename = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not valid_firmware_name(filename):
            raise HTTPException(
                422,
                f"固件名 {filename!r} 不能用作文件名（不能以点开头或结尾，不能含 / \\ : * ? \" < > |，最长 120 位）",
            )
        db = ctx.data_for("")
        current = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM firmware WHERE name = ?", (filename,))
        store.root.mkdir(parents=True, exist_ok=True)
        staging = store.root / f".staging-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        size = 0
        try:
            with open(staging, "wb") as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_FIRMWARE_BYTES:
                        raise HTTPException(422, f"固件文件超过 {MAX_FIRMWARE_BYTES // (1024 * 1024)} MB 上限")
                    await run_in_threadpool(handle.write, chunk)
            if size == 0:
                raise HTTPException(422, "固件文件内容是空的")
            with open(staging, "rb") as handle:
                sha256, stored = await run_in_threadpool(store.save_stream, handle)
        finally:
            staging.unlink(missing_ok=True)
        result = ctx.apply(
            db,
            "firmware",
            filename,
            "upsert",
            {
                "version": version.strip(),
                "product_model": product_model.strip(),
                "component": component.strip(),
                "description": description.strip(),
                "size": stored,
                "sha256": sha256,
                "set_active": set_active,
            },
            int(current["revision"]),
            actor=str(request.state.user.get("username") or ""),
        )
        # 这次没收进去的文件（登记没成功时留下的）下次再清，这里顺带扫一遍之前的
        await run_in_threadpool(store.sweep_orphans, db.all)
        published = active_row(filename)
        count = int(db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = ? AND deleted_at IS NULL", (filename,))["n"])
        if set_active:
            message = f"固件 {filename}（v{published['version']}，第 {count} 个版本）已释放，正在下发到各终端"
        else:
            message = (
                f"固件 {filename}（v{version.strip()}）已存入仓库（第 {count} 个版本），"
                f"当前发布版本仍是 v{published['version']}"
            )
        uploaded = db.one("SELECT * FROM firmware WHERE sha256 = ? AND name = ? AND deleted_at IS NULL ORDER BY revision DESC LIMIT 1", (sha256, filename))
        return {
            "message": message,
            "firmware": _entry(uploaded if uploaded is not None else published),
            "revision": int(result["revision"]),
            "size": stored,
        }

    @router.post("/{name}/verify")
    def verify_firmware(name: str) -> dict[str, Any]:
        """校验固件版本：文件在仓库里，且 sha256 与大小和登记的一致（磁盘被清理过、文件被替换时会查出来）。

        参数可以是固件名（校验当前版本）、条目 ID 或 名称@版本（校验钉住的版本）。
        """
        row = resolve_firmware_rows(name)[0][0]
        try:
            store.open_path(row["sha256"])
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not store.verify_file(row["sha256"], int(row["size"])):
            raise HTTPException(409, f"固件 {row['name']}（v{row['version']}）的文件与登记不一致（sha256 或大小不符），请重新上传")
        return {
            "ok": True,
            "message": f"固件 {row['name']}（v{row['version']}）校验通过，SHA-256 与登记一致",
            "firmware": _entry(row),
        }

    @router.post("/{entry_id}/activate", dependencies=[Depends(require_change_note)])
    def activate_firmware(entry_id: str, request: Request) -> dict[str, Any]:
        """把一个历史版本设回当前版本（回滚）：进变更日志，各终端随之把这一版重新下载为当前版本。"""
        ctx.apply_activate_firmware(
            ctx.data_for(""),
            entry_id.strip(),
            actor=str(request.state.user.get("username") or ""),
        )
        row = ctx.data_for("").one("SELECT * FROM firmware WHERE id = ?", (entry_id.strip(),))
        if row is None:  # pragma: no cover - activate 成功后行必然存在
            raise HTTPException(404, f"固件版本不存在：{entry_id}")
        return {
            "ok": True,
            "message": f"固件 {row['name']} 的当前版本已切到 v{row['version']}，正在下发到各终端",
            "firmware": _entry(row),
        }

    @router.delete("/{name}")
    def delete_firmware(name: str, request: Request) -> dict[str, Any]:
        """删除固件：按固件名删 = 整个固件名的全部版本一起删（下发墓碑，各终端同步移除）；
        按条目 ID 或 名称@版本 删 = 只删这一个历史版本（仅本地清理，不下发终端）。

        被未删除的流程引用时拒绝（409）；当前版本不能单独删除（先激活其他版本或按固件名删）。
        历史烧录记录保存的是名称 / 版本 / 校验和快照，删除不影响追溯。
        """
        rows, mode = resolve_firmware_rows(name)
        db = ctx.data_for("")
        actor = str(request.state.user.get("username") or "")
        if mode == "name":
            name = str(rows[0]["name"])
            count = int(db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = ? AND deleted_at IS NULL", (name,))["n"])
            base = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM firmware WHERE name = ?", (name,))
            result = ctx.apply(
                db,
                "firmware",
                name,
                "delete",
                base_revision=int(base["revision"]),
                actor=actor,
            )
            return {
                "ok": True,
                "name": name,
                "message": f"固件 {name}（{count} 个版本）已删除，各终端会同步移除",
                "firmware": _entry(rows[0]),
                "revision": int(result["revision"]),
            }
        row = rows[0]
        if int(row["active"] or 0):
            raise HTTPException(
                409,
                f"固件 {row['name']}（v{row['version']}）是当前版本，不能单独删除：先激活其他版本，或按固件名删除整个固件",
            )
        pinned = flows_pinning_firmware_version(db, str(row["name"]), str(row["version"]))
        if pinned:
            names = "、".join(f"{item['name']}（v{item['version']}）" for item in pinned[:3])
            more = "" if len(pinned) <= 3 else f" 等 {len(pinned)} 个流程"
            raise HTTPException(409, f"固件 {row['name']}（v{row['version']}）被流程钉住引用，不能删除：{names}{more}")
        with db.transaction() as connection:
            connection.execute("DELETE FROM firmware WHERE id = ?", (row["id"],))
        # 没有任何在用的固件还指向这份文件时才真删（同内容可能被别的名字/版本共用）
        if db.one("SELECT 1 FROM firmware WHERE sha256 = ? AND deleted_at IS NULL LIMIT 1", (row["sha256"],)) is None:
            store.discard(str(row["sha256"]))
        return {
            "ok": True,
            "name": str(row["name"]),
            "message": f"固件 {row['name']} 的历史版本 v{row['version']} 已删除（当前版本不变，终端不受影响）",
            "firmware": _entry(row),
        }

    # ---------- 固件部件（与终端的部件管理同形：名单存 settings，改名引用跟随、被引用不能删） ----------

    def component_usage() -> dict[str, int]:
        """统计固件仓里各部件被多少个版本引用（删除保护与引用数展示用）。"""
        usage: dict[str, int] = {}
        for row in ctx.data_for("").all(
            "SELECT component, COUNT(*) AS n FROM firmware WHERE deleted_at IS NULL GROUP BY component"
        ):
            name = str(row["component"] or "").strip()
            if name:
                usage[name] = int(row["n"])
        return usage

    def _locate_component(name: str) -> tuple[list[str], int]:
        """按名字定位部件在名单里的下标；不存在返回 404。名字前后空格不参与匹配（与登记口径一致）。"""
        components = ctx.data_for("").firmware_components()
        index = next((i for i, item in enumerate(components) if item == name.strip()), -1)
        if index < 0:
            raise HTTPException(404, f"固件部件不存在：{name}")
        return components, index

    @router.get("/components")
    def list_firmware_components() -> dict[str, Any]:
        """固件部件名单与各部件的引用数（部件管理弹窗与各处部件下拉的数据源，与终端接口同形）。"""
        db = ctx.data_for("")
        components = db.firmware_components()
        usage = component_usage()
        return {"components": components, "usage": {name: usage.get(name, 0) for name in components}}

    @router.post("/components", status_code=201)
    def add_firmware_component(payload: FirmwareComponentPayload) -> dict[str, Any]:
        """新增固件部件：追加到名单末尾，立即出现在上传与筛选的下拉里。"""
        name = payload.name.strip()
        if not name:
            raise HTTPException(422, "固件部件名不能为空")
        if name == RESERVED_FIRMWARE_COMPONENT:
            raise HTTPException(422, f"「{RESERVED_FIRMWARE_COMPONENT}」是未指定部件的展示口径，不能作为部件名")
        db = ctx.data_for("")
        components = db.firmware_components()
        if name in components:
            raise HTTPException(409, f"固件部件已存在：{name}")
        db.save_setting("firmware_components", [*components, name])
        return {"ok": True, "message": f"固件部件已添加：{name}", "components": [*components, name]}

    @router.put("/components/{name}")
    def rename_firmware_component(name: str, payload: FirmwareComponentRenamePayload) -> dict[str, Any]:
        """固件部件改名：名单里的名字更新，固件仓里引用该部件的版本条目一并跟着改（只改服务端清单；
        各终端已登记的部件是它们自己的名单口径，不受影响，与终端改名只改本地仓一致）。"""
        if name.strip() == RESERVED_FIRMWARE_COMPONENT:
            raise HTTPException(404, f"固件部件不存在：{name}")
        components, index = _locate_component(name)
        new_name = payload.name.strip()
        if not new_name:
            raise HTTPException(422, "固件部件名不能为空")
        if new_name == RESERVED_FIRMWARE_COMPONENT:
            raise HTTPException(422, f"「{RESERVED_FIRMWARE_COMPONENT}」是未指定部件的展示口径，不能作为部件名")
        if new_name == components[index]:
            return {"ok": True, "message": "部件名未变化", "components": components}
        if new_name in components:
            raise HTTPException(409, f"固件部件已存在：{new_name}")
        db = ctx.data_for("")
        changed = 0
        with db.transaction() as connection:
            changed = connection.execute(
                "UPDATE firmware SET component = ? WHERE component = ? AND deleted_at IS NULL",
                (new_name, components[index]),
            ).rowcount
        components[index] = new_name
        db.save_setting("firmware_components", components)
        detail = f"，{changed} 个固件版本已同步更新" if changed else "（暂无固件使用该部件）"
        return {"ok": True, "message": f"部件 {name} 已改名为 {new_name}{detail}", "components": components}

    @router.delete("/components/{name}")
    def delete_firmware_component(name: str) -> dict[str, Any]:
        """删除固件部件：仍有固件版本登记在该部件下时拒绝（409），先改这些固件的部件或删除固件。"""
        components, index = _locate_component(name)
        target = components[index]
        usage = component_usage().get(target, 0)
        if usage:
            raise HTTPException(
                409,
                f"固件部件 {target} 正被 {usage} 个固件版本使用，请先在固件仓里修改这些固件的部件（或删除固件）再删除部件",
            )
        db = ctx.data_for("")
        components.pop(index)
        db.save_setting("firmware_components", components)
        return {"ok": True, "message": f"固件部件已删除：{target}", "components": components}

    return router
