"""Hub 固件仓库：清单在数据库（firmware 表），文件按内容哈希存在数据目录的 firmware/<sha256>。

流程里的烧录步骤按**文件名**引用固件（与终端一致），所以固件名就是文件名，也是这张表的主键。
同一个文件用两个名字发布时只存一份文件（按内容去重），所以删文件前要先确认没有别的名字还指着它。

控制台在 ``/api/firmware`` 上传、校验、删除（浏览器用户，要有固件管理功能）：上传即释放——文件收进仓库后
经 ``apply_change`` 登记，进变更日志，终端的长轮询被唤醒后来拉清单、下载文件。
终端通过 ``GET /api/v1/firmware/{name}/download`` 拉取文件，校验 sha256 与大小后登记进自己的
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

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from .config import firmware_dir
from .devices import device_dependency

if TYPE_CHECKING:
    from .context import HubContext

logger = logging.getLogger("testsystem")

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
    """构造流程校验用的固件解析函数（``compiler.FirmwareResolver``）：按名称查 Hub 的固件仓库。"""

    def resolve(name: str) -> dict[str, Any]:
        row = db.one(
            "SELECT name, version, sha256, size FROM firmware WHERE name = ? AND deleted_at IS NULL", (name,)
        )
        if row is None:
            raise LookupError(f"固件未登记：{name}（请先在主服务端的「固件」页上传并释放）")
        if not store.has(row["sha256"]):
            raise LookupError(f"固件文件丢失：{name}（请在主服务端的「固件」页重新上传）")
        return dict(row)

    return resolve


def _flash_uses(document: Any, name: str) -> bool:
    """流程定义里是否有烧录步骤引用这份固件（只看固定固件名；``${变量}`` 写法的要到运行时才知道）。"""
    from ..compiler import iter_test_nodes

    if not isinstance(document, dict):
        return False
    for node in iter_test_nodes(document):
        for action in node.get("actions") or []:
            if (
                isinstance(action, dict)
                and action.get("type") == "flash"
                and str(action.get("firmware") or "").strip() == name
            ):
                return True
    return False


def flows_using_firmware(query: Any, name: str) -> list[dict[str, Any]]:
    """哪些未删除的流程里有烧录步骤引用这份固件（删除固件前用它拦一下）。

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
        if _flash_uses(document, name):
            used.append({"uid": row["uid"], "name": row["name"], "version": int(row["version"])})
    return used


def create_firmware_router(ctx: HubContext) -> APIRouter:
    """构建设备侧的固件分发路由（只有厂内 Hub 有固件；云端不注册）。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 固件分发"])
    require_device = device_dependency(ctx.identity)

    @router.get("/firmware/{name}/download")
    def download(name: str, device: Any = Depends(require_device)) -> FileResponse:
        """下载一份已发布的固件文件（流式返回）；响应头带 sha256 与大小，终端据此校验。"""
        db = ctx.data_for(device["site_code"])
        row = db.one(
            "SELECT name, size, sha256 FROM firmware WHERE name = ? AND deleted_at IS NULL", (name,)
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

    return router


# ---------- 控制台：上传 / 校验 / 删除 ----------

#: 列表里每份固件最多带几个引用它的流程名
USED_BY_LIMIT = 20


def _entry(row: Any) -> dict[str, Any]:
    """固件行 → 控制台接口输出（与终端固件仓清单的条目同形，另带版本来源信息）。"""
    return {
        "name": row["name"],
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
    """固件名 → 引用它的未删除流程（按烧录动作里的固定固件名；``${变量}`` 写法的要到运行时才知道）。"""
    from ..compiler import iter_test_nodes

    used: dict[str, list[str]] = {}
    for flow in db.all("SELECT name, definition_json FROM flows WHERE deleted_at IS NULL ORDER BY name"):
        try:
            document = json.loads(flow["definition_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        for node in iter_test_nodes(document):
            for action in node.get("actions") or []:
                if isinstance(action, dict) and action.get("type") == "flash":
                    used.setdefault(str(action.get("firmware") or "").strip(), []).append(str(flow["name"]))
    return used


def create_firmware_console_router(ctx: HubContext) -> APIRouter:
    """构建控制台的固件管理路由（/api/firmware；浏览器用户，写操作要有固件管理功能，由中间件裁决）。"""
    router = APIRouter(prefix="/api/firmware", tags=["Hub 固件管理"])
    store = ctx.firmware

    def live_row(name: str) -> Any:
        row = ctx.data_for("").one("SELECT * FROM firmware WHERE name = ? AND deleted_at IS NULL", (name,))
        if row is None:
            raise HTTPException(404, f"固件 {name} 没有发布到服务器")
        return row

    @router.get("")
    def list_firmware() -> list[dict[str, Any]]:
        """固件清单（与终端的 /api/firmware 同形）：版本、适用产品、大小、sha256，另带被哪些流程引用、文件是否完好。"""
        db = ctx.data_for("")
        used = _firmware_usage(db)
        return [
            {
                **_entry(row),
                "used_by": sorted(set(used.get(str(row["name"]), ())))[:USED_BY_LIMIT],
                "file_ok": store.has(row["sha256"]),
            }
            for row in db.all("SELECT * FROM firmware WHERE deleted_at IS NULL ORDER BY updated_at DESC, name")
        ]

    @router.post("/upload", status_code=201)
    async def upload_firmware(
        request: Request,
        name: str = Query(min_length=1, max_length=255),
        version: str = Query(min_length=1, max_length=64),
        product_model: str = Query(default="", max_length=64),
        component: str = Query(default="", max_length=64),
        description: str = Query(default="", max_length=500),
    ) -> dict[str, Any]:
        """上传并释放到全部终端：请求体是固件原始字节，元信息走查询参数（与终端的上传接口同形）。

        文件边收边落到仓库目录下的临时文件（不把整个文件读进内存），收完再交给仓库算哈希、按内容归档，
        最后经统一写入入口登记。同名固件重新上传 = 换一个版本：内容变了会产生新的主数据版本，各终端随之重新下载。
        """
        filename = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not valid_firmware_name(filename):
            raise HTTPException(
                422,
                f"固件名 {filename!r} 不能用作文件名（不能以点开头或结尾，不能含 / \\ : * ? \" < > |，最长 120 位）",
            )
        db = ctx.data_for("")
        current = db.one("SELECT revision FROM firmware WHERE name = ?", (filename,))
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
            },
            int(current["revision"]) if current is not None else 0,
            actor=str(request.state.user.get("username") or ""),
        )
        # 这次没收进去的文件（登记没成功时留下的）下次再清，这里顺带扫一遍之前的
        await run_in_threadpool(store.sweep_orphans, db.all)
        row = live_row(filename)
        return {
            "message": f"固件 {filename}（v{row['version']}）已释放，正在下发到各终端",
            "firmware": _entry(row),
            "revision": int(result["revision"]),
            "size": stored,
        }

    @router.post("/{name}/verify")
    def verify_firmware(name: str) -> dict[str, Any]:
        """校验固件：文件在仓库里，且 sha256 与大小和登记的一致（磁盘被清理过、文件被替换时会查出来）。"""
        row = live_row(name)
        try:
            store.open_path(row["sha256"])
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not store.verify_file(row["sha256"], int(row["size"])):
            raise HTTPException(409, f"固件 {name} 的文件与登记不一致（sha256 或大小不符），请重新上传")
        return {"ok": True, "message": f"固件 {name} 校验通过，SHA-256 与登记一致", "firmware": _entry(row)}

    @router.delete("/{name}")
    def delete_firmware(name: str, request: Request) -> dict[str, Any]:
        """删除固件：被未删除的流程引用时拒绝（409）。历史烧录记录保存的是名称 / 版本 / 校验和快照，删除不影响追溯。"""
        row = live_row(name)
        entry = _entry(row)
        result = ctx.apply(
            ctx.data_for(""),
            "firmware",
            name,
            "delete",
            base_revision=int(row["revision"]),
            actor=str(request.state.user.get("username") or ""),
        )
        return {
            "ok": True,
            "name": name,
            "message": f"固件 {name}（v{entry['version']}）已删除，各终端会同步移除",
            "firmware": entry,
            "revision": int(result["revision"]),
        }

    return router
