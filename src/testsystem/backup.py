"""数据备份：把数据库和数据目录里的全部现网数据打成一个 zip，按需下载或留在数据目录里自动轮换。

为什么需要：测试报告、流程、配置都在一个 SQLite 文件里，产线电脑直接断电、误删文件、
换机迁移都会丢数据；以前完全没有备份手段。

- **备份内容**（清单 ``manifest.json`` 格式 2）：``testsystem.db``（用 SQLite 在线备份接口导出，服务运行中
  也能备）+ 数据目录下**其余全部现网数据**——固件仓 ``firmware/``、终端上报的运行包 ``artifacts/``（Hub）、
  TF 卡整包、NC 文件、报告、摄像头图片、同步外发箱 ``sync-outbox/``，以及以后新增的任何数据目录；
  + 数据目录下的其它文件 + 生效的配置文件（放在 ``conf/`` 下，只留存、恢复时不覆盖现网配置）；
  + 清单（备份时间、程序版本、备份类型、文件清单、跳过了什么）。不进备份的只有备份自己、日志、
  更新包缓存（``updates/``，可以从 Hub / GitHub 重新拿）和恢复留档；
- 三种类型：手动（系统设置页点“立即备份”）、自动（服务启动时距上次自动备份超过设定小时数就备一份，
  只保留最近 N 份）、安装更新前的快照（在线更新安装前自动留一份，只保留最近 3 份；超过 512 MB 的
  单个目录不打进快照，记在清单里）；
- 恢复：先停止服务，再执行 ``python src/main.py --restore <备份文件>``（打包后的 exe 同样带 --restore 参数；
  Hub 带 ``--hub --restore``）。恢复前会校验备份与数据库完整性，清单里登记的每个数据目录都会换成备份里的
  那一份，当前数据先挪到 ``restore-previous/<时间>/``，不会直接覆盖丢掉。旧格式（格式 1：只有数据库和
  固件仓）的备份照样能恢复。
- 迁移到新电脑 / 重装：新机器装好新版本后先别启动，用上面的 --restore 把备份恢复进去即可（数据目录与
  程序目录是分开的，恢复不会动程序）。
"""
from __future__ import annotations

import json
import os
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

from . import config
from .utils import json_dumps, utc_now
from .version import APP_VERSION

BACKUP_DIR_NAME = "backups"
#: 备份文件名：testsystem-YYYYMMDD-HHMMSS.zip，自动备份多一段 auto-，安装更新前的快照多一段 pre-update-；
#: 同一秒内建多份时追加 -2、-3
NAME_PATTERN = re.compile(r"^testsystem-(auto-|pre-update-)?(\d{8})-(\d{6})(?:-(\d+))?\.zip$")
MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 2
FIRMWARE_DIR_NAME = "firmware"
CONF_DIR_NAME = "conf"
DB_FILE_NAME = "testsystem.db"
PID_FILE_NAME = "testsystem.pid"
#: 备份类型：手动 / 自动 / 安装更新前的快照
KINDS = ("manual", "auto", "pre-update")
#: 数据目录下不进备份的子目录：备份自己、日志、更新包缓存、恢复留档
EXCLUDED_DIR_NAMES = frozenset({"backups", "logs", "updates", "restore-previous"})
#: 安装更新前的快照里，单个目录超过这个大小就不打进去（记在清单的 skipped 里），免得装个更新先写几个 GB
SNAPSHOT_DIR_LIMIT = 512 * 1024 * 1024
#: 写备份前确认磁盘剩余空间至少是预估大小的 1.2 倍再加这么多（压缩后体积不好估，宁可多留）
FREE_SPACE_MARGIN = 200 * 1024 * 1024
#: 已经压缩过的文件进备份时不再压缩（省时间，体积一样）
_STORED_SUFFIXES = (".gz", ".zip", ".jpg", ".jpeg", ".png", ".webp", ".7z", ".rar", ".mp4")
_DB_SUFFIXES = ("", "-wal", "-shm", "-journal")


class BackupError(RuntimeError):
    """备份/恢复过程中的可预期错误（消息直接给页面或命令行看）。"""


def _local_stamp() -> str:
    """当前本地时间戳（备份文件名用）。"""
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _mega(bytes_value: int | float) -> int:
    return int(bytes_value) // (1024 * 1024)


def _plain_name(name: Any) -> bool:
    """是不是一个干净的目录 / 文件名：非空字符串，就是单个名字（不是当前目录、上级目录），不带路径分隔符与盘符。"""
    if not isinstance(name, str) or not name or name.strip() != name:
        return False
    if name in (os.curdir, os.pardir):
        return False
    return not any(token in name for token in ("/", "\\", ":"))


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

    # -- 创建

    def create(self, *, auto: bool = False, kind: str | None = None) -> dict[str, Any]:
        """创建一份备份（先写 .partial，写完再改名，中途失败不会留下半截文件）。

        ``kind`` 是备份类型（见 ``KINDS``），不传时按 ``auto`` 取自动 / 手动。返回备份的说明（多了 ``path``）。
        """
        kind = kind or ("auto" if auto else "manual")
        if kind not in KINDS:
            raise BackupError(f"未知的备份类型：{kind}")
        if not self.db.path.exists():
            raise BackupError("数据库文件还不存在，无法备份")
        with BackupManager._create_lock:
            return self._create_locked(kind=kind)

    def _plan(self, kind: str) -> tuple[list[tuple[str, list[Path]]], list[Path], list[dict[str, Any]]]:
        """要打进备份的（数据目录, 里面的文件）、数据目录下的其它文件，以及跳过了什么。

        数据目录下除排除项之外的每个子目录都进备份（以后新增的数据目录不用改这里就自动被覆盖）；
        安装更新前的快照对超过 ``SNAPSHOT_DIR_LIMIT`` 的目录跳过并记下来（恢复时也不动它）。
        """
        included: list[tuple[str, list[Path]]] = []
        skipped: list[dict[str, Any]] = []
        limit = SNAPSHOT_DIR_LIMIT if kind == "pre-update" else None
        for entry in sorted(self.data_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name in EXCLUDED_DIR_NAMES:
                continue
            files = sorted(path for path in entry.rglob("*") if path.is_file())
            total = sum(path.stat().st_size for path in files)
            if limit is not None and total > limit:
                skipped.append({"name": entry.name, "bytes": total,
                                "reason": f"目录超过 {_mega(limit)} MB，安装更新前的快照没有带上它（恢复时也不会动它）"})
                continue
            included.append((entry.name, files))
        database_names = {f"{self.db_file_name}{suffix}" for suffix in _DB_SUFFIXES}
        top_files = sorted(
            path for path in self.data_dir.iterdir()
            if path.is_file() and not path.is_symlink() and not path.name.endswith(".pid")
            and path.name not in database_names
        )
        return included, top_files, skipped

    def _conf_files(self) -> list[Path]:
        """生效的配置文件（随备份留存，恢复时不覆盖现网配置）。"""
        settings = config.active_settings()
        if settings is None or settings.config_path is None or not settings.config_path.is_file():
            return []
        return [settings.config_path]

    def _create_locked(self, *, kind: str) -> dict[str, Any]:
        self.directory.mkdir(parents=True, exist_ok=True)
        stem = f"testsystem-{kind}-{_local_stamp()}" if kind != "manual" else f"testsystem-{_local_stamp()}"
        # 同一秒内连着建两份时文件名会撞：撞了就在后面加序号（并发创建由类级 _create_lock 排除）
        name = f"{stem}.zip"
        index = 2
        while (self.directory / name).exists():
            name = f"{stem}-{index}.zip"
            index += 1
        target = self.directory / name
        # .partial 名带随机后缀：万一有绕开类级锁的调用方（如未来多进程自动备份）也不至于互踩
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.partial")
        included, top_files, skipped = self._plan(kind)
        conf_files = self._conf_files()
        with tempfile.TemporaryDirectory() as staging:
            staged_db = Path(staging) / self.db_file_name
            db_bytes = self.db.backup_to(staged_db)
            # 磁盘空间保护：压缩后多大不好估，按原大小的 1.2 倍再加余量留够，不够就不写（半截备份没有用）
            estimated = int(
                (db_bytes + sum(path.stat().st_size for _, files in included for path in files)
                 + sum(path.stat().st_size for path in top_files)) * 1.2
            )
            free = shutil.disk_usage(self.directory).free
            if free < estimated + FREE_SPACE_MARGIN:
                raise BackupError(
                    f"磁盘剩余空间不够（剩 {_mega(free)} MB，这次备份大约要 {_mega(estimated)} MB 以上），没有创建备份；"
                    "请先清理磁盘"
                )
            dirs_manifest: list[dict[str, Any]] = []
            firmware_files = 0
            try:
                with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.write(staged_db, self.db_file_name)
                    for path in top_files:
                        archive.write(path, path.name)
                    for dir_name, files in included:
                        base = self.data_dir / dir_name
                        total = 0
                        for path in files:
                            relative = path.relative_to(base).as_posix()
                            compress = zipfile.ZIP_STORED if path.suffix.lower() in _STORED_SUFFIXES else zipfile.ZIP_DEFLATED
                            archive.write(path, f"{dir_name}/{relative}", compress_type=compress)
                            total += path.stat().st_size
                        dirs_manifest.append({"name": dir_name, "files": len(files), "bytes": total})
                        if dir_name == FIRMWARE_DIR_NAME:
                            firmware_files = len(files)
                    for path in conf_files:
                        archive.write(path, f"{CONF_DIR_NAME}/{path.name}")
                    archive.writestr(MANIFEST_NAME, json_dumps({
                        "format": MANIFEST_FORMAT,
                        "created_at": utc_now(),
                        "app_version": APP_VERSION,
                        "kind": kind,
                        "db": {"name": self.db_file_name, "bytes": db_bytes},
                        "firmware_files": firmware_files,
                        "dirs": dirs_manifest,
                        "files": [path.name for path in top_files],
                        "conf": [path.name for path in conf_files],
                        "skipped": skipped,
                    }))
                partial.replace(target)
            except Exception:
                partial.unlink(missing_ok=True)
                raise
        return {**self.describe(target), "path": str(target)}

    # -- 查询与删除

    def path(self, name: str) -> Path:
        """备份文件路径；名字不合规（防止路径穿越之类）按不存在处理。"""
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
        """备份文件的说明：名字、大小、本地时间、类型（手动/自动/安装前快照）、库大小、固件文件数、带了哪些目录。"""
        match = NAME_PATTERN.fullmatch(path.name)
        created = ""
        sort_key = ("", "", 0)
        if match:
            date, clock = match.group(2), match.group(3)
            created = f"{date[:4]}-{date[4:6]}-{date[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}"
            sort_key = (date, clock, int(match.group(4) or 1))
        kind = (match.group(1) or "manual-")[:-1] if match else ""
        info: dict[str, Any] = {
            "name": path.name, "size": path.stat().st_size, "created_at": created,
            "auto": kind == "auto", "kind": kind, "sort_key": sort_key,
        }
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read(MANIFEST_NAME))
            info["db_bytes"] = int((manifest.get("db") or {}).get("bytes") or 0)
            info["firmware_files"] = int(manifest.get("firmware_files") or 0)
            info["dirs"] = [
                str(entry.get("name") or "") for entry in manifest.get("dirs") or [] if isinstance(entry, dict)
            ]
            info["skipped"] = len(manifest.get("skipped") or [])
        except (OSError, ValueError, KeyError, AttributeError, zipfile.BadZipFile):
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

    # -- 轮换

    def prune(self, keep: int) -> int:
        """只保留最近 keep 份自动备份，返回删掉的份数（手动备份与安装前快照不动）。"""
        autos = [item for item in self.list() if item["auto"]]
        removed = 0
        for item in autos[max(0, int(keep)):]:
            try:
                self.delete(item["name"])
            except BackupError:
                continue
            removed += 1
        return removed

    def prune_pre_update(self, keep: int) -> int:
        """只保留最近 keep 份安装更新前的快照，返回删掉的份数。"""
        snapshots = [item for item in self.list() if item.get("kind") == "pre-update"]
        removed = 0
        for item in snapshots[max(0, int(keep)):]:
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


def _restore_scope(manifest: dict[str, Any], names: list[str]) -> tuple[set[str], set[str]]:
    """备份里哪些顶层目录与文件允许恢复：以清单为准（清单没登记的一律不动）。

    格式 1 的老备份没有 dirs / files 字段，按原来的行为只恢复固件仓。
    """
    present = {name.split("/", 1)[0] for name in names if "/" in name}
    if manifest.get("format", 1) < MANIFEST_FORMAT:
        return {FIRMWARE_DIR_NAME} & present, set()
    dirs = {
        str(entry.get("name") or "") for entry in manifest.get("dirs") or [] if isinstance(entry, dict)
    }
    files = {str(name) for name in manifest.get("files") or []}
    allowed_dirs = {name for name in dirs if _plain_name(name) and name not in EXCLUDED_DIR_NAMES and name in present}
    allowed_files = {name for name in files if _plain_name(name) and name in set(names)}
    return allowed_dirs, allowed_files


def restore_backup(
    archive_path: str | Path,
    data_dir: str | Path,
    db_file_name: str = DB_FILE_NAME,
    pid_file_name: str = PID_FILE_NAME,
) -> dict[str, Any]:
    """用备份文件恢复数据目录。调用前必须已停止服务（这里会再检查一次 PID 文件）。

    ``db_file_name`` 是备份 zip 里的库条目名，也是恢复后的库文件名：终端 testsystem.db、
    Hub hub.db（清单里记录的名字必须一致，跨角色的备份拒绝恢复）。
    流程：校验 zip 与库完整性 → 当前数据挪到 ``restore-previous/<时间>/`` → 换成备份里的。
    清单里登记的每个数据目录与文件都会被替换成备份里的那一份（备份时没有的目录恢复后也没有，
    原来的在 restore-previous 里）；配置文件（``conf/``）只留存不恢复；任何一步出错都在动原文件之前退出。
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
                # 只解压数据库与清单登记的数据目录 / 文件；每个条目都必须落在临时目录里（防止压缩包里夹带越界的条目）
                allowed_dirs, allowed_files = _restore_scope(manifest, names)
                for name in names:
                    if name.endswith("/"):
                        continue
                    top = name.split("/", 1)[0]
                    if name != db_file_name and top not in allowed_dirs and name not in allowed_files:
                        continue
                    member_path = (staging_dir / name).resolve()
                    if not member_path.is_relative_to(staging_dir.resolve()):
                        raise BackupError("备份文件内容不合法")
                    member_path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name) as source, member_path.open("wb") as output:
                        shutil.copyfileobj(source, output)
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
        for suffix in _DB_SUFFIXES:
            source = data_dir / f"{db_file_name}{suffix}"
            if source.exists():
                shutil.move(str(source), str(previous / source.name))
        for name in sorted(allowed_files):
            current = data_dir / name
            if current.is_file():
                shutil.move(str(current), str(previous / name))
            staged_file = staging_dir / name
            if staged_file.is_file():
                shutil.copy2(staged_file, current)
        for name in sorted(allowed_dirs):
            current = data_dir / name
            if current.exists():
                shutil.move(str(current), str(previous / name))
            staged_dir = staging_dir / name
            if staged_dir.is_dir():
                shutil.copytree(staged_dir, current)
        # 解压出来的文件挪到位
        shutil.copy2(staging_dir / db_file_name, data_dir / db_file_name)
        return {
            "restored_at": utc_now(),
            "restored_from": archive_path.name,
            "format": int(manifest.get("format") or 1),
            "previous_data": str(previous),
            "firmware_files": int(manifest.get("firmware_files") or 0),
            "dirs": sorted(allowed_dirs),
            "files": sorted(allowed_files),
        }
