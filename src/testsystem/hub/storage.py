"""Hub 制品存储：报告 JSON 压缩后落到数据目录 artifacts/ 下。

第一版用本地文件系统；路径与哈希写入 reports 表，因此以后换成 S3/MinIO 时只需要替换本类，
数据库结构不变。所有写入先写临时文件再原子替换，避免半截文件被下载。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from ..utils import json_dumps

_SAFE_NAME = re.compile(r"[^0-9A-Za-z_.-]+")


class ArtifactStorage:
    """本地制品仓库：按报告号存放，返回相对路径与 sha256。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _safe(self, report_no: str) -> str:
        """报告号转安全文件名：只保留字母数字和 ``_.-``，防止路径穿越。"""
        name = _SAFE_NAME.sub("_", str(report_no).strip())
        return name[:120] or "report"

    def relative_path(self, report_no: str) -> str:
        """报告在 artifacts/ 下的相对路径（存进 reports.artifact_path）。"""
        return f"reports/{self._safe(report_no)}.json.gz"

    def report_path(self, report_no: str) -> Path:
        """报告文件的绝对路径；确保仍在 artifacts 根目录下。"""
        target = (self.root / self.relative_path(report_no)).resolve()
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
        target = self.report_path(report_no)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = gzip.compress(raw, mtime=0)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        temporary.write_bytes(payload)
        os.replace(temporary, target)
        return self.relative_path(report_no), digest, len(payload)

    def read_report(self, report_no: str) -> bytes:
        """读取并解压报告明文（下载接口用）。"""
        return gzip.decompress(self.report_path(report_no).read_bytes())

    def discard_report(self, report_no: str) -> None:
        """删除报告文件（彻底删除报告时调用）；文件不存在不报错。"""
        try:
            self.report_path(report_no).unlink(missing_ok=True)
        except OSError:
            pass

    def exists(self, relative_path: str) -> bool:
        """相对路径对应的文件是否存在。"""
        target = (self.root / relative_path).resolve()
        return self.root.resolve() in target.parents and target.is_file()

    def total_bytes(self) -> int:
        """artifacts 目录占用字节数（总览页展示）。"""
        if not self.root.is_dir():
            return 0
        return sum(path.stat().st_size for path in self.root.rglob("*") if path.is_file())

    @staticmethod
    def load_json(raw: bytes) -> dict:
        """把下载/校验用的明文解析回字典。"""
        return json.loads(raw.decode("utf-8"))
