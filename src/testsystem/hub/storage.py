"""Hub 制品存储：报告 JSON 压缩后落到数据目录 artifacts/ 下。

第一版用本地文件系统；路径与哈希写入 reports 表，因此以后换成 S3/MinIO 时只需要替换本类，
数据库结构不变。所有写入先写临时文件再原子替换，避免半截文件被下载。

读取与删除一律按数据库里存的 ``artifact_path`` 走，不按报告号重新拼路径：报告号清洗成文件名后
并不唯一（``RPT 1`` 与 ``RPT_1``、只差大小写的两个报告号会清洗成同一个名字），按报告号反推的话，
两份报告会读写同一个文件、删其中一份会把另一份的文件一起删掉。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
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

    def discard_report(self, relative_path: str) -> None:
        """删除报告文件（彻底删除报告时调用）；文件不存在不报错。"""
        try:
            self._resolve(relative_path).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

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
