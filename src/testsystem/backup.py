"""数据备份：把数据库和固件仓打成一个 zip，按需下载或留在数据目录里自动轮换。

为什么需要：测试报告、流程、配置都在一个 SQLite 文件里，产线电脑直接断电、误删文件、
换机迁移都会丢数据；以前完全没有备份手段。

- 备份内容：``testsystem.db``（用 SQLite 在线备份接口导出，服务运行中也能备）+ ``firmware/``（固件仓文件）
  + ``manifest.json``（备份时间、程序版本、文件清单）；
- 手动备份：系统设置页点“立即备份”，或下载到别处（U 盘、网盘）保存；
- 自动备份：服务启动时距上次自动备份超过设定小时数就备一份，只保留最近 N 份；
- 恢复：先停止服务，再执行 ``python src/main.py --restore <备份文件>``（打包后的 exe 同样带 --restore 参数）。
  恢复前会校验备份完整性，并把当前数据先挪到 ``restore-previous/``，不会直接覆盖丢掉。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .utils import json_dumps, utc_now

BACKUP_DIR_NAME = "backups"
#: 备份文件名：testsystem-YYYYMMDD-HHMMSS.zip，自动备份多一段 auto-；同一秒内建多份时追加 -2、-3
NAME_PATTERN = re.compile(r"^testsystem-(auto-)?(\d{8})-(\d{6})(?:-(\d+))?\.zip$")
MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1
FIRMWARE_DIR_NAME = "firmware"
DB_FILE_NAME = "testsystem.db"
PID_FILE_NAME = "testsystem.pid"


class BackupError(RuntimeError):
    """备份/恢复过程中的可预期错误（消息直接给页面或命令行看）。"""


def _local_stamp() -> str:
    """当前本地时间戳（备份文件名用）。"""
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def service_pid(data_dir: Path, pid_file_name: str = PID_FILE_NAME) -> int | None:
    """数据目录对应的服务进程 PID：PID 文件存在且进程还活着时返回，否则 None。

    ``pid_file_name``：终端 testsystem.pid、Hub testsystem-hub.pid（角色各有各的，互不误判）。
    """
    try:
        pid = int((data_dir / pid_file_name).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    from . import _pid_alive  # 局部导入：启动器模块不依赖本模块，不会循环

    return pid if _pid_alive(pid) else None


class BackupManager:
    """备份文件的创建、列表、删除与轮换。"""

    # 创建过程全程串行（类级锁，多个实例也互斥）：同一秒并发建备份时，最终名的去重循环
    # 都在别人落盘前跑完、算出同一个 zip 名，Windows 上并发 os.replace 同一目标会
    # PermissionError（审阅 B4）。备份是低频操作（手动点击 / 每日自动），串行没有代价。
    _create_lock = threading.Lock()

    def __init__(self, source: Callable[[], Any] | Any, db_file_name: str = DB_FILE_NAME):
        # 数据库对象的提供者：可以是 Database 本身，也可以是返回它的函数（与 AuditLog 同样的做法）
        self._source = source
        # zip 里的库条目名跟库文件同名：终端是 testsystem.db，Hub 是 hub.db（恢复时按同一个名字落回）
        self.db_file_name = db_file_name or DB_FILE_NAME

    @property
    def db(self) -> Any:
        return self._source() if callable(self._source) else self._source

    @property
    def data_dir(self) -> Path:
        return self.db.path.parent

    @property
    def directory(self) -> Path:
        return self.data_dir / BACKUP_DIR_NAME

    def create(self, *, auto: bool = False) -> dict[str, Any]:
        """创建一份备份（先写 .partial，写完再改名，中途失败不会留下半截文件）。"""
        if not self.db.path.exists():
            raise BackupError("数据库文件还不存在，无法备份")
        with BackupManager._create_lock:
            return self._create_locked(auto=auto)

    def _create_locked(self, *, auto: bool) -> dict[str, Any]:
        self.directory.mkdir(parents=True, exist_ok=True)
        stem = f"testsystem-{'auto-' if auto else ''}{_local_stamp()}"
        # 同一秒内连着建两份时文件名会撞：撞了就在后面加序号（并发创建由类级 _create_lock 排除）
        name = f"{stem}.zip"
        index = 2
        while (self.directory / name).exists():
            name = f"{stem}-{index}.zip"
            index += 1
        target = self.directory / name
        # .partial 名带随机后缀：万一有绕开类级锁的调用方（如未来多进程自动备份）也不至于互踩
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.partial")
        firmware_dir = self.data_dir / FIRMWARE_DIR_NAME
        firmware_files = 0
        with tempfile.TemporaryDirectory() as staging:
            staged_db = Path(staging) / self.db_file_name
            db_bytes = self.db.backup_to(staged_db)
            try:
                with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.write(staged_db, self.db_file_name)
                    if firmware_dir.is_dir():
                        for path in sorted(firmware_dir.rglob("*")):
                            if path.is_file():
                                archive.write(path, f"{FIRMWARE_DIR_NAME}/{path.relative_to(firmware_dir).as_posix()}")
                                firmware_files += 1
                    archive.writestr(MANIFEST_NAME, json_dumps({
                        "format": MANIFEST_FORMAT,
                        "created_at": utc_now(),
                        "db": {"name": self.db_file_name, "bytes": db_bytes},
                        "firmware_files": firmware_files,
                    }))
                partial.replace(target)
            except Exception:
                partial.unlink(missing_ok=True)
                raise
        return self.describe(target)

    def path(self, name: str) -> Path:
        """备份文件路径；名字不合规（防止 ../ 之类路径穿越）按不存在处理。"""
        if not NAME_PATTERN.fullmatch(name or ""):
            raise BackupError("备份文件名不合法")
        return self.directory / name

    def list(self) -> list[dict[str, Any]]:
        """全部备份（新的在前；同一秒内的按序号排）。"""
        if not self.directory.is_dir():
            return []
        items = [self.describe(path) for path in self.directory.glob("*.zip") if NAME_PATTERN.fullmatch(path.name)]
        items.sort(key=lambda item: item.pop("sort_key"), reverse=True)
        return items

    def describe(self, path: Path) -> dict[str, Any]:
        """备份文件的说明：名字、大小、本地时间、是否自动备份、库大小、固件文件数。"""
        match = NAME_PATTERN.fullmatch(path.name)
        created = ""
        sort_key = ("", "", 0)
        if match:
            date, clock = match.group(2), match.group(3)
            created = f"{date[:4]}-{date[4:6]}-{date[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}"
            sort_key = (date, clock, int(match.group(4) or 1))
        info: dict[str, Any] = {
            "name": path.name, "size": path.stat().st_size, "created_at": created,
            "auto": bool(match and match.group(1)), "sort_key": sort_key,
        }
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read(MANIFEST_NAME))
            info["db_bytes"] = int((manifest.get("db") or {}).get("bytes") or 0)
            info["firmware_files"] = int(manifest.get("firmware_files") or 0)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            info["broken"] = True
        return info

    def delete(self, name: str) -> None:
        """删除一份备份。"""
        path = self.path(name)
        if not path.exists():
            raise BackupError("备份文件不存在")
        path.unlink()

    def latest_auto_time(self) -> datetime | None:
        """最近一份自动备份的时间（按文件名）；没有自动备份返回 None。"""
        for item in self.list():
            if item["auto"]:
                try:
                    return datetime.strptime(item["created_at"], "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    return None
        return None

    def prune(self, keep: int) -> int:
        """只保留最近 keep 份自动备份，返回删掉的份数（手动备份不动）。"""
        autos = [item for item in self.list() if item["auto"]]
        removed = 0
        for item in autos[max(0, int(keep)):]:
            try:
                self.delete(item["name"])
            except BackupError:
                continue
            removed += 1
        return removed

    def auto_backup_if_due(self, interval_hours: float, keep: int) -> dict[str, Any] | None:
        """距上次自动备份超过 interval_hours 小时就备一份，并按 keep 轮换；未到期返回 None。"""
        latest = self.latest_auto_time()
        if latest is not None and (datetime.now() - latest).total_seconds() < float(interval_hours) * 3600:
            return None
        created = self.create(auto=True)
        self.prune(keep)
        return created


def restore_backup(
    archive_path: str | Path,
    data_dir: str | Path,
    db_file_name: str = DB_FILE_NAME,
    pid_file_name: str = PID_FILE_NAME,
) -> dict[str, Any]:
    """用备份文件恢复数据目录。调用前必须已停止服务（这里会再检查一次 PID 文件）。

    ``db_file_name`` 是备份 zip 里的库条目名，也是恢复后的库文件名：终端 testsystem.db、
    Hub hub.db（清单里记录的名字必须一致，跨角色的备份拒绝恢复）。
    流程：校验 zip 与库完整性 → 当前数据挪到 ``restore-previous/<时间>/`` → 解压新数据。
    任何一步出错都在动原文件之前退出，不会把现有数据弄坏。
    """
    archive_path = Path(archive_path)
    data_dir = Path(data_dir)
    db_file_name = db_file_name or DB_FILE_NAME
    if not archive_path.is_file():
        raise BackupError(f"备份文件不存在：{archive_path}")
    pid = service_pid(data_dir, pid_file_name)
    if pid is not None:
        raise BackupError(f"服务正在运行（PID {pid}），请先停止服务再恢复")
    with tempfile.TemporaryDirectory() as staging:
        staging_dir = Path(staging)
        try:
            with zipfile.ZipFile(archive_path) as archive:
                names = archive.namelist()
                manifest = json.loads(archive.read(MANIFEST_NAME)) if MANIFEST_NAME in names else {}
                recorded = str((manifest.get("db") or {}).get("name") or "")
                if db_file_name not in names:
                    if recorded and recorded != db_file_name:
                        raise BackupError(f"这是 {recorded} 的备份，不能恢复到 {db_file_name}（角色不同）")
                    raise BackupError("备份文件里没有数据库，不是本系统的备份")
                # 只解压数据库、固件仓与清单；每个条目都必须落在临时目录里（防止压缩包里夹带路径穿越的条目）
                for name in names:
                    if name != db_file_name and name != MANIFEST_NAME and not name.startswith(f"{FIRMWARE_DIR_NAME}/"):
                        continue
                    if not (staging_dir / name).resolve().is_relative_to(staging_dir.resolve()):
                        raise BackupError("备份文件内容不合法")
                    archive.extract(name, staging_dir)
        except zipfile.BadZipFile as exc:
            raise BackupError("备份文件已损坏（不是有效的 zip）") from exc
        recorded = str((manifest.get("db") or {}).get("name") or "")
        if recorded and recorded != db_file_name:
            raise BackupError(f"这是 {recorded} 的备份，不能恢复到 {db_file_name}（角色不同）")
        # 库完整性：备份里的数据库必须能打开且自检通过
        try:
            connection = sqlite3.connect(staging_dir / db_file_name)
            try:
                result = connection.execute("PRAGMA integrity_check").fetchall()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise BackupError(f"备份里的数据库无法打开：{exc}") from exc
        if result != [("ok",)]:
            raise BackupError("备份里的数据库未通过完整性校验")
        # 原数据先挪走而不是直接删
        previous = data_dir / "restore-previous" / _local_stamp()
        previous.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm", "-journal"):
            source = data_dir / f"{db_file_name}{suffix}"
            if source.exists():
                shutil.move(str(source), str(previous / source.name))
        firmware_target = data_dir / FIRMWARE_DIR_NAME
        if firmware_target.exists():
            shutil.move(str(firmware_target), str(previous / FIRMWARE_DIR_NAME))
        # 解压出来的文件挪到位
        shutil.copy2(staging_dir / db_file_name, data_dir / db_file_name)
        if (staging_dir / FIRMWARE_DIR_NAME).is_dir():
            shutil.copytree(staging_dir / FIRMWARE_DIR_NAME, firmware_target)
        return {
            "restored_at": utc_now(),
            "restored_from": archive_path.name,
            "previous_data": str(previous),
            "firmware_files": int(manifest.get("firmware_files") or 0),
        }
