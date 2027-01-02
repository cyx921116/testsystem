"""Hub 机器文件库（P8）：出厂 TF 卡源文件集的 Hub 侧总库。

按**机型**分库（如 ``A1S`` / ``A1SATC``），库里的文件路径对应终端 ``machine_files/<机型>/`` 下
的相对路径（tfcard_sync/verify 动作运行时优先读运行数据目录的 machine_files 覆盖，其次读程序内置）。
控制台在 ``/api/hub/machine-files`` 上传（多文件或 zip）、查看清单、删除；文件按原始相对路径落在
数据目录 ``machine_files/<机型>/<相对路径>``，清单 ``manifest.json`` 由磁盘内容扫描派生（磁盘是真相，
清单只是派生索引，缺失/损坏时自动重建）。

终端经设备 token 从 ``/api/v1/machine-files/manifest`` 拉全部机型的清单，按 sha256 比对本机
运行数据目录的 machine_files，只下载缺失/不一致的文件（**只增改不删**：Hub 删掉的文件，终端本机
保留的副本不动，避免误删现场手工放的文件）。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse

from ..utils import utc_now
from .devices import device_dependency

logger = logging.getLogger("testsystem")

#: 机型/库名：允许中文、字母数字、点、连字符、下划线与空格，不允许路径分隔符等危险字符
_MODEL_SAFE = re.compile(r"^[^/\\:*?\"<>|]{1,64}$")

#: 每个机型库的清单文件名（由磁盘扫描派生）
MANIFEST_NAME = "manifest.json"

#: 单个上传文件的大小上限（512 MB；TF 卡整机文件集的单文件远小于此）
MAX_UPLOAD_BYTES = 512 * 1024 * 1024


def valid_model_name(model: str) -> bool:
    return bool(_MODEL_SAFE.match(str(model or "").strip()))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sanitize_rel(raw: str) -> str | None:
    """把上传文件名归一成库内相对路径；拒绝绝对路径 / 盘符 / 当前或上级段 / 空路径。"""
    norm = str(raw or "").strip().replace("\\", "/")
    norm = re.sub(r"^[A-Za-z]:/", "", norm)
    parts = [part for part in norm.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts) or any(":" in part for part in parts):
        return None
    return "/".join(parts)


def _manifest_with_stamp(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["updated_at"] = str(utc_now())
    return manifest


class MachineFilesManager:
    """按机型管理机器文件库：磁盘目录是真相，manifest.json 是派生索引。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------- 路径 ----------

    def model_dir(self, model: str) -> Path:
        return self.root / str(model).strip()

    def manifest_path(self, model: str) -> Path:
        return self.model_dir(model) / MANIFEST_NAME

    # ---------- 清单 ----------

    def rebuild_manifest(self, model: str) -> dict[str, Any]:
        """扫描库目录重建清单：相对路径 → sha256/bytes，按路径排序；revision 在旧值上递增。

        只重建不落盘：写入方（store_files/delete_file）再统一盖 updated_at 并写文件。
        """
        directory = self.model_dir(model)
        files: list[dict[str, Any]] = []
        if directory.is_dir():
            for path in sorted(directory.rglob("*")):
                if not path.is_file() or path.name == MANIFEST_NAME:
                    continue
                rel = path.relative_to(directory).as_posix()
                files.append({"path": rel, "sha256": _sha256_file(path), "bytes": path.stat().st_size})
        try:
            previous = json.loads(self.manifest_path(model).read_text(encoding="utf-8"))
            revision = int(previous.get("revision") or 0)
        except (OSError, ValueError):
            revision = 0
        return {"model": str(model).strip(), "revision": revision + 1, "updated_at": "", "files": files}

    def _write_manifest(self, model: str, manifest: dict[str, Any]) -> None:
        path = self.manifest_path(model)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, path)

    def manifest(self, model: str) -> dict[str, Any] | None:
        """读清单；磁盘有文件而清单缺失/损坏时自动重建后返回。"""
        path = self.manifest_path(model)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("files"), list):
                return data
        except (OSError, ValueError):
            pass
        directory = self.model_dir(model)
        if directory.is_dir() and any(p.is_file() and p.name != MANIFEST_NAME for p in directory.rglob("*")):
            fresh = _manifest_with_stamp(self.rebuild_manifest(model))
            self._write_manifest(model, fresh)
            return fresh
        return None

    def list_models(self) -> list[dict[str, Any]]:
        """全部机型库的清单（按机型名排序；空库不出现）。"""
        items: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return items
        for entry in sorted(self.root.iterdir()):
            if entry.is_dir():
                manifest = self.manifest(entry.name)
                if manifest is not None:
                    items.append(manifest)
        return items

    # ---------- 写入 / 删除 ----------

    def store_files(self, model: str, entries: list[tuple[str, bytes]]) -> dict[str, Any]:
        """按相对路径落文件（原子写），重建清单并返回；返回值带 updated_at。"""
        directory = self.model_dir(model)
        for name, content in entries:
            rel = _sanitize_rel(name)
            if not rel:
                raise HTTPException(422, f"文件名不合法：{name}")
            target = (directory / rel).resolve()
            if directory.resolve() not in target.parents:
                raise HTTPException(422, f"文件路径越界：{name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.tmp")
            temporary.write_bytes(content)
            os.replace(temporary, target)
        manifest = _manifest_with_stamp(self.rebuild_manifest(model))
        self._write_manifest(model, manifest)
        logger.info("机器文件库 %s 收到 %d 个文件，清单 revision=%d", model, len(entries), manifest["revision"])
        return manifest

    def store_zip(self, model: str, data: bytes) -> dict[str, Any]:
        """解 zip 进库（成员路径逐个走同一套清洗），重建清单并返回。"""
        entries: list[tuple[str, bytes]] = []
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                entries.append((info.filename, archive.read(info)))
        if not entries:
            raise HTTPException(422, "压缩包里没有文件")
        return self.store_files(model, entries)

    def delete_file(self, model: str, rel: str) -> dict[str, Any]:
        rel = _sanitize_rel(rel) or ""
        if not rel:
            raise HTTPException(422, "文件路径不合法")
        target = (self.model_dir(model) / rel).resolve()
        directory = self.model_dir(model).resolve()
        if directory not in target.parents or not target.is_file():
            raise HTTPException(404, "库内没有这个文件")
        target.unlink()
        manifest = _manifest_with_stamp(self.rebuild_manifest(model))
        self._write_manifest(model, manifest)
        return manifest

    def delete_model(self, model: str) -> None:
        directory = self.model_dir(model)
        if not directory.is_dir():
            raise HTTPException(404, "机型库不存在")
        shutil.rmtree(directory)


# ---------- 控制台路由（/api/hub/machine-files，浏览器用户） ----------


def create_machine_files_router(ctx: Any) -> APIRouter:
    """机器文件库控制台路由：上传（多文件/zip）、清单、删除；权限走 hub/features 的路径规则。"""
    router = APIRouter(prefix="/api/hub/machine-files", tags=["Hub 机器文件库"])

    def _manager() -> MachineFilesManager:
        return ctx.machine_files

    def _require_model(model: str) -> str:
        model = str(model or "").strip()
        if not valid_model_name(model):
            raise HTTPException(422, "机型名不合法（不能包含路径分隔符等字符，最长 64 字）")
        return model

    @router.get("")
    def list_collections() -> list[dict[str, Any]]:
        return _manager().list_models()

    @router.get("/{model}")
    def get_manifest(model: str) -> dict[str, Any]:
        model = _require_model(model)
        manifest = _manager().manifest(model)
        if manifest is None:
            raise HTTPException(404, "机型库不存在或为空")
        return manifest

    @router.put("/{model}/file")
    async def upload_file(
        model: str,
        request: Request,
        path: str = Query(min_length=1, max_length=512),
    ) -> dict[str, Any]:
        """上传单个文件（请求体是原始字节，路径走查询参数，与固件上传同形）。"""
        model = _require_model(model)
        length = int(request.headers.get("content-length") or 0)
        if length > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"文件超过大小上限（{MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")
        content = await request.body()
        if not content:
            raise HTTPException(422, "没有收到文件内容")
        return _manager().store_files(model, [(str(path), content)])

    @router.post("/{model}/zip")
    async def upload_zip(model: str, request: Request) -> dict[str, Any]:
        """上传压缩包进库（请求体是 zip 原始字节，成员路径逐个清洗后解包落库）。"""
        model = _require_model(model)
        length = int(request.headers.get("content-length") or 0)
        if length > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"压缩包超过大小上限（{MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")
        content = await request.body()
        if not content:
            raise HTTPException(422, "没有收到压缩包内容")
        return _manager().store_zip(model, content)

    @router.delete("/{model}")
    def remove_model(model: str) -> dict[str, Any]:
        model = _require_model(model)
        _manager().delete_model(model)
        return {"ok": True, "message": f"机型库 {model} 已删除"}

    @router.delete("/{model}/file")
    def remove_file(model: str, path: str = Query(min_length=1)) -> dict[str, Any]:
        model = _require_model(model)
        return _manager().delete_file(model, path)

    return router


# ---------- 设备侧路由（/api/v1/machine-files，终端设备 token） ----------


def create_machine_files_master_router(ctx: Any) -> APIRouter:
    """终端拉取清单与文件的设备侧路由（只有厂内 Hub 注册；云端不注册）。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 机器文件分发"])
    require_device = device_dependency(ctx.identity)

    @router.get("/machine-files/manifest")
    def all_manifests(device: Any = Depends(require_device)) -> dict[str, Any]:
        """全部机型库的清单：终端按 sha256 比对，只拉缺失/不一致的文件。"""
        _ = device
        return {"collections": _manager_of(ctx).list_models()}

    @router.get("/machine-files/file")
    def download_file(
        model: str = Query(min_length=1),
        path: str = Query(min_length=1),
        device: Any = Depends(require_device),
    ) -> FileResponse:
        """下载库内一个文件；路径必须出现在该机型清单里（防止借道读任意文件）。"""
        _ = device
        manager = _manager_of(ctx)
        manifest = manager.manifest(str(model).strip())
        wanted = _sanitize_rel(path)
        if manifest is None or not wanted or wanted not in {entry["path"] for entry in manifest["files"]}:
            raise HTTPException(404, "文件不在机器文件库里")
        target = manager.model_dir(str(model).strip()) / wanted
        if not target.is_file():
            raise HTTPException(404, "库文件不存在")
        entry = next(entry for entry in manifest["files"] if entry["path"] == wanted)
        return FileResponse(
            target,
            media_type="application/octet-stream",
            headers={"X-Machine-File-Sha256": str(entry["sha256"]), "X-Machine-File-Size": str(entry["bytes"])},
        )

    return router


def _manager_of(ctx: Any) -> MachineFilesManager:
    manager = getattr(ctx, "machine_files", None)
    if manager is None:
        raise HTTPException(503, "机器文件库未启用")
    return manager
