"""Hub 制品存储：报告 JSON 压缩后落到数据目录 artifacts/ 下。

第一版用本地文件系统；路径与哈希写入 reports 表，因此以后换成 S3/MinIO 时只需要替换本类，
数据库结构不变。所有写入先写临时文件再原子替换，避免半截文件被下载。

读取与删除一律按数据库里存的 ``artifact_path`` 走，不按报告号重新拼路径：报告号清洗成文件名后
并不唯一（``RPT 1`` 与 ``RPT_1``、只差大小写的两个报告号会清洗成同一个名字），按报告号反推的话，
两份报告会读写同一个文件、删其中一份会把另一份的文件一起删掉。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

from ..utils import json_dumps

_SAFE_NAME = re.compile(r"[^0-9A-Za-z_.-]+")
#: Windows 的保留设备名（``CON.json.gz`` 这样的也算）：当成文件名时建不出文件
_RESERVED_FILE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{digit}" for digit in range(1, 10)), *(f"LPT{digit}" for digit in range(1, 10))}
)


class ArtifactStorage:
    """本地制品仓库：按报告号存放，返回相对路径与 sha256。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def relative_path(self, report_no: str) -> str:
        """新报告在 artifacts/ 下的相对路径（存进 reports.artifact_path）。

        文件名 = 报告号的安全形式 + 报告号 SHA-256 的前 16 位：不同的报告号不会落到同一个文件上
        （只差大小写的报告号在 Windows 上也一样），同时仍能从文件名看出是哪份报告。
        可读部分截到 60 个字符：Windows 的路径上限是 260 个字符，数据目录本身可能就很深，
        临时文件名还要再长出二十来个。
        """
        text = str(report_no).strip()
        name = (_SAFE_NAME.sub("_", text)[:60] or "report") + f".{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
        if name.split(".", 1)[0].upper() in _RESERVED_FILE_NAMES:
            name = f"_{name}"
        return f"reports/{name}.json.gz"

    def _resolve(self, relative_path: str) -> Path:
        """相对路径对应的绝对路径；必须仍在 artifacts 根目录下。"""
        target = (self.root / relative_path).resolve()
        if self.root.resolve() not in target.parents:
            raise ValueError("报告路径越界")
        return target

    def save_report(self, report_no: str, report: dict | str) -> tuple[str, str, int]:
        """保存一份报告：返回（相对路径、明文 sha256、压缩后字节数）。

        哈希按明文 JSON 计算，便于和终端侧的内容校验对齐；落盘的是 gzip。
        """
        text = report if isinstance(report, str) else json_dumps(report)
        raw = text.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        relative = self.relative_path(report_no)
        target = self._resolve(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = gzip.compress(raw, mtime=0)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        temporary.write_bytes(payload)
        os.replace(temporary, target)
        return relative, digest, len(payload)

    def read_report(self, relative_path: str) -> bytes:
        """读取并解压报告明文（下载接口用）；``relative_path`` 是 reports.artifact_path。"""
        return gzip.decompress(self._resolve(relative_path).read_bytes())

    def _images_dir(self, relative_path: str) -> Path:
        """某份报告抓图所在的目录（与报告 JSON 同级的 ``<文件名去后缀>_images/``）。"""
        if not relative_path:
            raise ValueError("报告路径为空")
        report_file = self._resolve(relative_path)
        name = report_file.name
        base = name[:-len(".json.gz")] if name.endswith(".json.gz") else report_file.stem
        directory = (report_file.parent / f"{base}_images").resolve()
        if self.root.resolve() not in directory.parents:
            raise ValueError("图片目录越界")
        return directory

    def _image_file(self, relative_path: str, filename: str) -> Path:
        name = str(filename or "")
        if not name or name in {".", ".."} or Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError("图片文件名不合法")
        directory = self._images_dir(relative_path)
        target = (directory / name).resolve()
        if directory not in target.parents:
            raise ValueError("图片路径越界")
        return target

    def save_report_images(self, relative_path: str, images: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把已解码校验过的报告抓图（``raw`` 字节）原子写入图片目录并落 ``index.json``。"""
        if not images:
            return []
        directory = self._images_dir(relative_path)
        directory.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = self.list_report_images(relative_path)
        used: set[str] = {str(entry["filename"]).casefold() for entry in entries}
        for item in images:
            raw = item.get("raw")
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                continue
            raw = bytes(raw)
            original_name = str(item.get("name") or "image.jpg").strip()[:120]
            suffix = Path(original_name).suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png"}:
                suffix = ".jpg"
            stem = _SAFE_NAME.sub("_", Path(original_name).stem).strip(". ")[:60] or "image"
            candidate = f"{stem}{suffix}"
            counter = 2
            while candidate.casefold() in used or (directory / candidate).exists():
                candidate = f"{stem}_{counter}{suffix}"
                counter += 1
            used.add(candidate.casefold())
            target = self._image_file(relative_path, candidate)
            temporary = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            temporary.write_bytes(raw)
            os.replace(temporary, target)
            quality = item.get("quality")
            entries.append({
                "filename": candidate,
                "name": original_name or candidate,
                "item_id": str(item.get("item_id") or "")[:128],
                "bytes": len(raw),
                "sha256": str(item.get("sha256") or hashlib.sha256(raw).hexdigest()),
                "quality": quality if isinstance(quality, dict) else {},
            })
        index_target = directory / "index.json"
        index_tmp = index_target.with_name(f".index.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        index_tmp.write_text(json_dumps(entries), encoding="utf-8")
        os.replace(index_tmp, index_target)
        return entries

    def list_report_images(self, relative_path: str) -> list[dict[str, Any]]:
        """报告抓图清单（只读索引与现存文件，不读图片字节）；无索引或目录不存在返回空列表。"""
        try:
            index_path = self._images_dir(relative_path) / "index.json"
            if not index_path.is_file():
                return []
            raw_index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return []
        if not isinstance(raw_index, list):
            return []
        result: list[dict[str, Any]] = []
        for entry in raw_index:
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("filename") or "")
            try:
                path = self._image_file(relative_path, filename)
                if not path.is_file():
                    continue
                size = path.stat().st_size
            except (OSError, ValueError):
                continue
            result.append({
                "filename": filename,
                "name": str(entry.get("name") or filename),
                "item_id": str(entry.get("item_id") or ""),
                "bytes": size,
                "sha256": str(entry.get("sha256") or ""),
                "quality": entry.get("quality") if isinstance(entry.get("quality"), dict) else {},
            })
        return result

    def report_image_file(self, relative_path: str, filename: str) -> Path:
        """供下载的图片绝对路径：必须在索引内且文件真实存在，否则抛 ``ValueError``。"""
        allowed = {entry["filename"] for entry in self.list_report_images(relative_path)}
        if filename not in allowed:
            raise ValueError("图片不在报告索引中")
        target = self._image_file(relative_path, filename)
        if not target.is_file():
            raise ValueError("图片文件不存在")
        return target

    def read_report_images(self, relative_path: str) -> list[dict[str, Any]]:
        """按上行包 ``images`` 格式读回图片字节（厂内 Hub 补传历史报告到云端时用）。"""
        encoded: list[dict[str, Any]] = []
        for entry in self.list_report_images(relative_path):
            try:
                raw = self._image_file(relative_path, entry["filename"]).read_bytes()
            except (OSError, ValueError):
                continue
            encoded.append({
                "item_id": entry["item_id"],
                "name": entry["name"],
                "bytes": len(raw),
                "data": base64.b64encode(raw).decode("ascii"),
            })
        return encoded

    def discard_report(self, relative_path: str) -> None:
        """删除报告文件及其抓图/附件目录（彻底删除报告时调用）；文件不存在不报错。"""
        try:
            self._resolve(relative_path).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        try:
            shutil.rmtree(self._images_dir(relative_path), ignore_errors=True)
        except (OSError, ValueError):
            pass
        try:
            shutil.rmtree(self._attachments_dir(relative_path), ignore_errors=True)
        except (OSError, ValueError):
            pass

    # ---------- 报告附件（Excel 等 .xlsx 文件） ----------

    def _attachments_dir(self, relative_path: str) -> Path:
        report_file = self._resolve(relative_path)
        name = report_file.name
        base = name[:-len(".json.gz")] if name.endswith(".json.gz") else report_file.stem
        directory = (report_file.parent / f"{base}_attachments").resolve()
        if self.root.resolve() not in directory.parents:
            raise ValueError("附件目录越界")
        return directory

    def _attachment_file(self, relative_path: str, filename: str) -> Path:
        name = str(filename or "")
        if not name or name in {".", ".."} or Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError("附件文件名不合法")
        directory = self._attachments_dir(relative_path)
        target = (directory / name).resolve()
        if directory not in target.parents:
            raise ValueError("附件路径越界")
        return target

    def save_report_attachments(self, relative_path: str, attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """保存校验过的报告附件（``raw`` 字节，仅 .xlsx）并写 ``index.json``；保留中文文件名主体。"""
        if not attachments:
            return []
        directory = self._attachments_dir(relative_path)
        directory.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = self.list_report_attachments(relative_path)
        used: set[str] = {str(entry["filename"]).casefold() for entry in entries}
        for item in attachments:
            raw = item.get("raw")
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                continue
            raw = bytes(raw)
            original_name = str(item.get("name") or "data.xlsx").strip()[:120]
            stem_clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(original_name).stem).strip(". ")[:60] or "data"
            suffix = ".xlsx"
            candidate = f"{stem_clean}{suffix}"
            counter = 2
            while candidate.casefold() in used or (directory / candidate).exists():
                candidate = f"{stem_clean}_{counter}{suffix}"
                counter += 1
            used.add(candidate.casefold())
            target = self._attachment_file(relative_path, candidate)
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, target)
            entries.append({
                "filename": candidate,
                "name": original_name or candidate,
                "item_id": str(item.get("item_id") or "")[:128],
                "bytes": len(raw),
                "sha256": str(item.get("sha256") or hashlib.sha256(raw).hexdigest()),
            })
        index_path = directory / "index.json"
        index_tmp = index_path.with_name(f".index.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        index_tmp.write_text(json_dumps(entries), encoding="utf-8")
        os.replace(index_tmp, index_path)
        return entries

    def list_report_attachments(self, relative_path: str) -> list[dict[str, Any]]:
        try:
            index_path = self._attachments_dir(relative_path) / "index.json"
            if not index_path.is_file():
                return []
            raw_index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return []
        if not isinstance(raw_index, list):
            return []
        out: list[dict[str, Any]] = []
        for entry in raw_index:
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("filename") or "")
            try:
                p = self._attachment_file(relative_path, filename)
                if not p.is_file():
                    continue
                size = p.stat().st_size
            except (OSError, ValueError):
                continue
            out.append({
                "filename": filename,
                "name": str(entry.get("name") or filename),
                "item_id": str(entry.get("item_id") or ""),
                "bytes": size,
                "sha256": str(entry.get("sha256") or ""),
            })
        return out

    def report_attachment_file(self, relative_path: str, filename: str) -> Path:
        allowed = {entry["filename"] for entry in self.list_report_attachments(relative_path)}
        if filename not in allowed:
            raise ValueError("附件不在报告索引中")
        target = self._attachment_file(relative_path, filename)
        if not target.is_file():
            raise ValueError("附件文件不存在")
        return target

    def read_report_attachments(self, relative_path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self.list_report_attachments(relative_path):
            try:
                raw = self._attachment_file(relative_path, entry["filename"]).read_bytes()
            except (OSError, ValueError):
                continue
            out.append({
                "item_id": entry["item_id"],
                "name": entry["name"],
                "bytes": len(raw),
                "sha256": entry["sha256"],
                "data": base64.b64encode(raw).decode("ascii"),
            })
        return out

    def exists(self, relative_path: str) -> bool:
        """相对路径对应的文件是否存在。"""
        try:
            target = self._resolve(relative_path)
        except ValueError:
            return False
        return target.is_file()

    def total_bytes(self) -> int:
        """artifacts 目录占用字节数（总览页展示）。"""
        if not self.root.is_dir():
            return 0
        return sum(path.stat().st_size for path in self.root.rglob("*") if path.is_file())

    @staticmethod
    def load_json(raw: bytes) -> dict:
        """把下载/校验用的明文解析回字典。"""
        return json.loads(raw.decode("utf-8"))


def discard_artifact(db: Any, storage: ArtifactStorage, artifact_path: str) -> None:
    """报告行已经从库里删掉之后，删它的报告文件。

    还有别的报告行指着同一个文件时留着不删：升级前存下来的报告是按报告号清洗出文件名的，
    ``RPT 1`` 与 ``RPT_1`` 这种两份报告共用一个文件的情况已经可能存在，彻底删除其中一份不能把另一份的文件带走。
    """
    if db.one("SELECT 1 FROM reports WHERE artifact_path = ? LIMIT 1", (artifact_path,)) is not None:
        return
    storage.discard_report(artifact_path)
