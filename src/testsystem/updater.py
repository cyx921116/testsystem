"""在线更新（自更新核心，三种角色共用）：检查新版本 → 自动下载校验 → 管理员一键安装重启。

更新包就是 CI 发布的整包（``testsystem-<版本>-<平台>.zip`` / ``.tar.gz``）。hub 控制台把它
上传或从 GitHub Releases 拉进仓库后，终端通过设备接口轮询 ``GET /api/v1/update/latest``
发现新版本，自动下载到 ``data/updates/`` 并核对 sha256 与大小，随后解包到**程序目录外面**的
``<发布包目录>/.update/<版本>/`` 暂存（里面就是发布包的内容；解包时跳过包里的现网数据与配置——
包里就算带了也绝不能盖掉现网数据）。没有接入主服务端的终端也可以在更新页上传本地的更新包，
走同一条安装流程。

目录布局（打包版）：程序在 ``<发布包目录>/testsystem/``，数据目录与配置文件在发布包目录下、
与程序目录并列（见 config.py）。「安装」只发生在打包版（PyInstaller）：

1. 安装前先留一份数据快照（备份不了就不装）；
2. 生成安装脚本放在 ``<发布包目录>/.update/``（不在被替换的程序目录里，给程序目录改名后脚本
   还能继续执行）→ 分离进程拉起 → 本进程优雅停机；
3. 脚本等进程退出 → 程序目录改名 ``testsystem.old`` → 暂存的新程序目录顶上（同一个磁盘上就是
   改名，瞬间完成）→ 用原命令行参数重新拉起新版本 → 轮询健康检查确认版本已切换；
4. 任何一步失败都把旧版本重新拉起来；新版本起不来就回滚（程序和数据一起回到安装前）。
   **任何分支都不删除含有数据的目录**：数据目录本来就在程序目录外面，换目录根本碰不到它；
   上一轮留下的旧程序目录只有带着「数据已迁出」标记、且里面确实没有数据时才会被清掉——
   这一清由服务进程在安装前做（``retire_previous_dir``），安装脚本只改名、不删任何目录。

Windows 的 260 字符路径上限按整条路径算，发布包里 Flash Magic 自带的示例工程很深：暂存目录
不再套发布根目录名（几乎与最终位置一样长），解包与删除一律走长路径写法（``_fs_path``）。

老布局（数据目录 / 配置文件还在程序目录里面，比如配置文件把数据目录明确指到程序目录里）下，
脚本会在换目录后把它们从旧目录挪进新目录（挪不动就整体回滚）。源码运行不支持安装（开发机请用
git pull 更新代码）。

分发特意不走主数据 changes 流：更新包动辄几百 MB，没必要让它跟着中继到云端；终端按自己的
节奏轮询，hub 不在线时最多晚一个检查周期发现。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool

from . import config, server_runtime, utils
from .utils import utc_now
from .version import APP_VERSION

logger = logging.getLogger("testsystem")

#: 后台自动检查的间隔（页面可关掉自动检查；「立即检查」不受影响）
CHECK_INTERVAL_S = 1800.0
#: 更新包大小上限（Windows 包带烧录工具，几百 MB 是常态，2GB 从容）
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
#: 更新包命名：版本最多四段数字，平台是 <系统>-<架构>（与 packaging/build.py 的命名一致）
PACKAGE_NAME_PATTERN = re.compile(
    r"^testsystem-(\d+(?:\.\d+){0,3})-([a-z]+-[a-z0-9]+)\.(zip|tar\.gz)$", re.IGNORECASE
)
#: 更新脚本等待旧进程退出的上限；健康检查的轮询秒数与次数
WAIT_EXIT_TIMEOUT_S = 90
HEALTH_TRIES = 60
HEALTH_INTERVAL_S = 2
#: 安装前的数据快照保留几份（与每天的自动备份分开轮换）
PRE_UPDATE_KEEP = 3

_STATE_FILE = "state.json"
_PENDING_FILE = "pending.json"
_LAST_INSTALL_FILE = "last-install.json"

#: 暂存目录与安装脚本所在：程序目录的**上一级**下的 ``.update/``（与程序目录并列）。放在被替换的
#: 程序目录里面的话，目录一改名脚本就读不到下一行了（0.15.1 及更早就是这样装不上的）。
STAGING_DIR_NAME = ".update"
#: 换下来的旧程序目录的后缀，以及它里面「数据已迁出、可以删」的标记文件
PREVIOUS_SUFFIX = ".old"
PREVIOUS_MARKER = ".update-previous"
#: 安装脚本执行过程的输出追加到这里（排查「哪一步没走完」用）
INSTALL_LOG_NAME = "install.log"
#: 换新版时被换下来的发布包根目录文件（启动脚本、说明文档）先存到这里，新版本起不来回滚时还原；
#: 更新新增的根目录文件名记在旁边的清单里，回滚时按它删掉
ROOT_FILES_BACKUP_NAME = "root-previous"
ROOT_FILES_ADDED_NAME = "root-added.txt"
_MARKERS_DIR_NAME = "markers"
_STAMP_FORMAT = "%Y%m%d-%H%M%S"

#: 三种角色各自的配置文件名、数据库文件名、systemd 单元名
ROLE_CONFIG_NAMES = {
    "terminal": config.CONFIG_FILE_NAME,
    "hub": config.HUB_CONFIG_FILE_NAME,
    "cloud": config.CLOUD_CONFIG_FILE_NAME,
}
ROLE_DB_NAMES = {"terminal": "testsystem.db", "hub": "hub.db", "cloud": "hub.db"}
ROLE_UNITS = {"terminal": "testsystem", "hub": "testsystem-hub", "cloud": "testsystem-cloud"}

#: 程序目录下属于现网运行数据、绝不随更新包覆盖的子目录
_RUNTIME_DIR_NAMES = frozenset({
    "data", "hub-data", "cloud-data", "backups", "logs", "updates", "sync-outbox", "restore-previous", "sites",
})


class UpdateError(RuntimeError):
    """更新流程里的业务错误（页面直接显示消息）。"""


def platform_tag() -> str:
    """当前运行平台的包名标签（``windows-x64`` / ``linux-x64`` / ``linux-arm64``），与构建脚本一致。"""
    import platform as platform_module

    system = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if system is None:
        return f"{sys.platform}-{platform_module.machine().lower()}"
    arch = {
        "amd64": "x64",
        "x86_64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform_module.machine().lower(), platform_module.machine().lower())
    return f"{system}-{arch}"


def parse_package_name(filename: str) -> dict[str, str] | None:
    """解析更新包文件名；不符合命名规则返回 None。"""
    match = PACKAGE_NAME_PATTERN.fullmatch(str(filename or "").strip())
    if match is None:
        return None
    return {
        "filename": match.group(0),
        "version": match.group(1),
        "platform": match.group(2).lower(),
        "suffix": match.group(3).lower(),
    }


def _version_key(version: str) -> tuple[int, ...]:
    """版本号比较键：按点分段取数字段，缺的补零；``v`` 前缀与数字后的后缀（如 -beta）忽略。"""
    parts: list[int] = []
    for segment in str(version).strip().lstrip("vV").split("."):
        digits = re.match(r"\d+", segment)
        parts.append(int(digits.group()) if digits else 0)
    return tuple(parts)


def is_newer_version(candidate: str, current: str) -> bool:
    """candidate 的版本号是否比 current 新（只比较点分段里的数字）。"""
    try:
        return _version_key(candidate) > _version_key(current)
    except ValueError:
        return False


# ---------- 目录与状态文件（数据目录下的 updates/ 里） ----------


def updates_dir() -> Path:
    """下载与安装记录所在目录：数据目录下的 ``updates/``（在程序目录外面，换程序目录不影响它）。"""
    return config.data_dir() / "updates"


def staging_root() -> Path:
    """更新暂存与安装脚本的根目录：程序目录的上一级下的 ``.update/``。"""
    return config.program_dir().parent / STAGING_DIR_NAME


def role_from_arguments(arguments: Sequence[str]) -> str:
    """按命令行参数判断运行角色（``--hub`` / ``--cloud`` / 终端）：重启与恢复数据要按角色带参数。"""
    values = list(arguments)
    if "--hub" in values:
        return "hub"
    if "--cloud" in values:
        return "cloud"
    return "terminal"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("写更新状态文件失败 %s：%s", path, exc)


def load_state() -> dict[str, Any]:
    """上次退出时的更新状态（可用版本、暂存进度）。文件坏了当没有状态用。"""
    state = _read_json(updates_dir() / _STATE_FILE)
    return state if state is not None else {}


def save_state(state: dict[str, Any]) -> None:
    _write_json(updates_dir() / _STATE_FILE, state)


def load_last_install() -> dict[str, Any] | None:
    """最近一次安装的结果（成功/失败与原因），给更新页显示。"""
    return _read_json(updates_dir() / _LAST_INSTALL_FILE)


def record_last_install(status: str, target: str, reason: str = "") -> dict[str, Any]:
    """写一条安装结果记录（安装成功/失败/回滚），返回写入的内容。"""
    record = {"status": status, "target": target, "reason": reason, "at": utc_now()}
    _write_json(updates_dir() / _LAST_INSTALL_FILE, record)
    return record


def settle_pending_update() -> dict[str, Any] | None:
    """启动时对账 pending.json：当前版本就是安装目标 → 记成功；还是旧版本 → 记失败（更新被中断）。

    pending.json 在「安装」触发时写下目标版本；更新脚本成功换目录后新版本启动时会走到这里。
    回滚路径由脚本自己写失败记录并删掉 pending，所以这里看到 pending 还在就说明脚本没走完
    （安装中途断电之类）。三种角色启动时都调用，返回对账结果（没有待对账的安装返回 None）。
    """
    path = updates_dir() / _PENDING_FILE
    pending = _read_json(path)
    if pending is None:
        return None
    path.unlink(missing_ok=True)
    target = str(pending.get("target") or "")
    if target == APP_VERSION:
        return record_last_install("ok", target)
    return record_last_install(
        "failed",
        target,
        "interrupted" if is_newer_version(target, APP_VERSION) else "version-mismatch",
    )


# ---------- 解包（发布包 → 程序目录外的暂存目录） ----------


def _fs_path(path: Path | str) -> str:
    """交给系统调用的路径串。Windows 的 260 字符上限（MAX_PATH）按整条路径算，只有带 ``\\\\?\\`` 前缀的
    路径不受限：解包（发布包里 Flash Magic 自带的示例工程很深）和删暂存目录、旧程序目录都必须走这种
    写法，否则建不出来、整棵树也删不掉。其它系统原样返回。"""
    text = os.fspath(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    absolute = os.path.abspath(text)
    return "\\\\?\\UNC" + absolute[1:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute


def _rmtree(path: Path) -> None:
    """删整棵目录树（路径带长路径前缀，见 ``_fs_path``）；已经不存在就什么都不做。

    Windows 上遇到只读文件先去掉只读再删；删不掉的（被占用等）不抛错，留给调用方按「还在不在」处理。
    """
    target = _fs_path(path)
    if not os.path.lexists(target):
        return

    def _force_remove(function: Callable[[str], Any], name: str, _error: BaseException) -> None:
        try:
            os.chmod(name, stat.S_IWRITE)
        except OSError:
            pass
        try:
            function(name)
        except OSError:
            pass

    if os.name == "nt":
        shutil.rmtree(target, onexc=_force_remove)
    else:
        shutil.rmtree(target, ignore_errors=True)


def _entry_relative(name: str, release_root: str) -> str:
    """压缩包条目在发布根目录下的相对路径；越界（zip slip）或不在发布根下就报错。

    条目就是发布根目录本身（tar 的目录成员没有尾斜杠）时返回空串，调用方跳过。
    """
    value = str(name).replace("\\", "/").rstrip("/")
    head = value.split("/", 1)[0]
    parts = value.split("/")
    if value.startswith("/") or ":" in head or os.pardir in parts:
        raise UpdateError(f"压缩包里有不安全的路径条目：{name!r}，拒绝解包")
    if value == release_root:
        return ""
    prefix = f"{release_root}/"
    if not value.startswith(prefix):
        raise UpdateError(f"压缩包内容与文件名不符（应有 {release_root}/ 前缀）：{name!r}")
    return value[len(prefix):]


def _staging_target(staging_dir: Path, relative: str) -> Path:
    """压缩包条目在暂存目录里的落点：规范化之后必须还在暂存目录里面（与 ``_entry_relative`` 双保险）。"""
    root = os.path.normpath(str(staging_dir))
    target = os.path.normpath(os.path.join(root, relative))
    if not target.startswith(root + os.sep):
        raise UpdateError(f"压缩包条目越出了暂存目录，拒绝解包：{relative!r}")
    return Path(target)


def _upload_target(directory: Path, filename: str) -> Path:
    """上传的更新包在 directory 里的落点：只取文件名部分，规范化之后必须还在 directory 里面。"""
    root = os.path.normpath(str(directory))
    target = os.path.normpath(os.path.join(root, os.path.basename(str(filename).replace("\\", "/"))))
    if not target.startswith(root + os.sep):
        raise UpdateError(f"更新包文件名不合法，拒绝保存：{filename!r}")
    return Path(target)


def _skip_entry(relative: str) -> bool:
    """这个条目要不要跳过：包里的现网数据与配置一律不装（包里就算带了也绝不能盖掉现网的）。

    - 任何位置的数据库文件与 PID 文件（``*.db`` / ``*.db-wal`` / ``*.db-shm`` / ``*.pid``）；
    - ``testsystem/`` 下这一层的数据目录（data / hub-data / cloud-data）、备份、日志、更新缓存、
      恢复留档，以及以前版本留在程序目录里的更新暂存（``update-*``）和 ``.update``；
    - ``testsystem/`` 下这一层的 ``*.conf``（现网配置；``.conf.example`` 是程序自带的样例，照装；
      vendor 工具自己子目录里的 ``.conf`` 是工具的文件，也照装），以及发布包目录下与程序并列的
      ``*.conf``（配置文件现在就放在这一层）；
    - 发布包根目录的 ``station-config/``（工站预置配置是现场按需改过的，不用包里的覆盖）。
    """
    parts = relative.split("/")
    lowered = [part.lower() for part in parts]
    name = lowered[-1]
    if name.endswith((".db", ".db-wal", ".db-shm", ".pid")):
        return True
    if len(parts) == 1 and name.endswith(".conf"):
        return True
    if parts[0] == "testsystem" and len(parts) >= 2:
        top = lowered[1]
        if top in _RUNTIME_DIR_NAMES or top == STAGING_DIR_NAME or top.startswith("update-"):
            return True
        if len(parts) == 2 and name.endswith(".conf"):
            return True
    return parts[0] == "station-config"


def verify_archive(path: Path, parsed: dict[str, str]) -> None:
    """压缩包里确实有以 ``testsystem-<版本>-<平台>/`` 开头的条目（防止拿错文件冒充更新包）。"""
    release_root = f"testsystem-{parsed['version']}-{parsed['platform']}"
    try:
        if parsed["suffix"] == "zip":
            with zipfile.ZipFile(path) as bundle:
                names = [info.filename.replace("\\", "/") for info in bundle.infolist() if not info.is_dir()]
        else:
            with tarfile.open(path, "r:*") as bundle:
                names = [member.name.replace("\\", "/") for member in bundle if member.isreg()]
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise UpdateError(f"更新包打不开（{parsed['suffix']} 格式无效）：{exc}") from exc
    if not any(name.startswith(f"{release_root}/") for name in names):
        raise UpdateError(f"压缩包里没有 {release_root}/ 开头的内容，不像本项目的发布包（文件名与内容要一致）")


async def receive_upload(stream: AsyncIterator[bytes], directory: Path, filename: str) -> tuple[int, str]:
    """把上传的更新包边收边写进 directory 下的 filename（不整包读进内存），返回（字节数, sha256）。

    更新包几百 MB 是常态；超限或内容为空抛 UpdateError（调用方转成接口错误，残留文件由调用方删）。
    """
    target = _upload_target(directory, filename)
    digest = hashlib.sha256()
    size = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as handle:
        async for chunk in stream:
            size += len(chunk)
            if size > MAX_PACKAGE_BYTES:
                raise UpdateError(f"更新包超过 {MAX_PACKAGE_BYTES // (1024 * 1024)} MB 上限")
            digest.update(chunk)
            await run_in_threadpool(handle.write, chunk)
    if size == 0:
        raise UpdateError("更新包内容是空的")
    return size, digest.hexdigest()


def _extract_member(source: Any, staging_dir: Path, relative: str) -> None:
    """把压缩包里的一个文件成员写到暂存目录（落点先经 ``_staging_target`` 校验；建目录与写文件走长路径写法）。"""
    target = _staging_target(staging_dir, relative)
    os.makedirs(_fs_path(target.parent), exist_ok=True)
    with source, Path(_fs_path(target)).open("wb") as output:
        shutil.copyfileobj(source, output)


def stage_package(archive: Path) -> dict[str, Any]:
    """把更新包解包到程序目录**外面**的暂存目录，返回暂存信息。

    暂存目录 ``<发布包目录>/.update/<版本>/`` 里就是发布包的内容：``testsystem/`` 是新程序目录，旁边
    是启动脚本与说明文档——不再套一层发布根目录名，暂存路径几乎与最终位置一样长（Windows 的 260
    字符路径上限按整条路径算，发布包里 Flash Magic 自带的示例工程很深，多套一层就解不出来）。
    同名暂存目录先清空重建；顺带清掉别的版本留下的旧暂存目录（包括以前版本留在程序目录里的
    ``update-*``）。包里的现网数据与配置不解（见 ``_skip_entry``）。
    """
    parsed = parse_package_name(archive.name)
    if parsed is None:
        raise UpdateError(f"更新包文件名不符合规则：{archive.name}（应为 testsystem-<版本>-<平台>.zip）")
    version, release_root = parsed["version"], f"testsystem-{parsed['version']}-{parsed['platform']}"
    if parsed["platform"] != platform_tag():
        raise UpdateError(f"更新包平台是 {parsed['platform']}，本机是 {platform_tag()}，不能安装")
    root = staging_root()
    staging_dir = root / version
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(
            f"无法创建更新暂存目录 {staging_dir}（{exc}）。在线更新要在程序目录的上一级（{root.parent}）下暂存新版本："
            "请确认运行服务的账号对它有写权限（发布包不要放在受保护目录里），或者改为手工升级"
        ) from exc
    _rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        if parsed["suffix"] == "zip":
            with zipfile.ZipFile(archive) as bundle:
                for info in bundle.infolist():
                    relative = _entry_relative(info.filename, release_root)
                    if not relative or _skip_entry(relative):
                        continue
                    if info.is_dir():
                        os.makedirs(_fs_path(_staging_target(staging_dir, relative)), exist_ok=True)
                        continue
                    _extract_member(bundle.open(info), staging_dir, relative)
        else:
            with tarfile.open(archive, "r:*") as bundle:
                for member in bundle:
                    relative = _entry_relative(member.name, release_root)
                    if not relative or _skip_entry(relative):
                        continue
                    if member.isdir():
                        os.makedirs(_fs_path(_staging_target(staging_dir, relative)), exist_ok=True)
                        continue
                    if not member.isreg():
                        raise UpdateError(f"压缩包里有链接等特殊成员（{member.name!r}），拒绝解包")
                    source = bundle.extractfile(member)
                    if source is None:  # pragma: no cover - isreg() 为真时不会发生
                        raise UpdateError(f"压缩包成员读不出来：{member.name!r}")
                    _extract_member(source, staging_dir, relative)
    except UpdateError:
        _rmtree(staging_dir)
        raise
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        _rmtree(staging_dir)
        raise UpdateError(f"更新包解包失败：{exc}") from exc
    if not any((staging_dir / "testsystem" / name).is_file() for name in ("testsystem", "testsystem.exe")):
        _rmtree(staging_dir)
        raise UpdateError(f"更新包里没有 {release_root}/testsystem/ 下的主程序，不像本项目的发布包")
    _cleanup_stale_staging(staging_dir)
    return {
        "version": version,
        "platform": parsed["platform"],
        "filename": parsed["filename"],
        "archive": str(archive),
        "dir": str(staging_dir),
        "staged_at": utc_now(),
    }


def _cleanup_stale_staging(keep: Path) -> None:
    """清掉其他版本留下的旧暂存目录：``.update/`` 下的其他版本目录，以及以前版本留在程序目录里的 ``update-*``。"""
    try:
        for path in staging_root().iterdir():
            if path.is_dir() and path != keep and path.name != _MARKERS_DIR_NAME:
                _rmtree(path)
    except OSError:
        pass
    try:
        for path in config.program_dir().glob("update-*"):
            if path.is_dir():
                _rmtree(path)
    except OSError:
        pass


def _inside(base: Path, path: Path) -> bool:
    """path 是否在 base 目录里面（决定换目录时哪些东西要从旧目录挪回新目录）。"""
    try:
        path.resolve().relative_to(base.resolve())
    except (ValueError, OSError):
        return False
    return True


def _preserved_paths() -> list[str]:
    """换目录时要从旧程序目录挪回新程序目录的东西：还在程序目录**里面**的现网数据目录与配置文件（名字）。

    新布局下它们都在程序目录外面，这里返回空表；只有老布局（或配置文件把数据目录明确指到程序目录
    里面）才非空。除了本角色正在用的数据目录，同目录里其它角色的数据目录（data / hub-data /
    cloud-data）也一并带上——同机的终端与 Hub 共用一个发布包目录时，任何一个装更新都不能把对方
    的数据留在旧目录里。
    """
    program = config.program_dir()
    names: set[str] = set()
    data_dir = config.data_dir()
    if _inside(program, data_dir):
        try:
            names.add(data_dir.resolve().relative_to(program.resolve()).parts[0])
        except (ValueError, IndexError):  # pragma: no cover - _inside 为真时不会发生
            pass
    for name in (config.DATA_DIR_NAME, config.HUB_DATA_DIR_NAME, config.CLOUD_DATA_DIR_NAME):
        if (program / name).is_dir():
            names.add(name)
    names.update(path.name for path in program.glob("*.conf") if path.is_file())
    return sorted(names)


def leftover_dirs() -> list[dict[str, str]]:
    """更新过程中留下、需要人工确认后再删的目录：上一版程序目录（数据已迁出的 ``.old``）、含数据的
    旧程序目录（``.old-kept-*``）、回滚下来的新程序目录（``.failed-*``）。更新页把它们列出来。"""
    program = config.program_dir()
    found: list[dict[str, str]] = []
    previous = program.parent / f"{program.name}{PREVIOUS_SUFFIX}"
    if previous.is_dir() and (previous / PREVIOUS_MARKER).is_file():
        found.append({
            "kind": "previous", "path": str(previous),
            "note": "上一版的程序目录（更新成功后留下的，数据已迁出）；确认新版用着没问题后可以删除",
        })
    for path in sorted(program.parent.glob(f"{program.name}{PREVIOUS_SUFFIX}-kept-*")):
        found.append({
            "kind": "kept", "path": str(path),
            "note": "旧程序目录没有删掉（里面还有数据或配置，或有文件被占用），更新时改名保留了；确认数据都在用之后可以手工删除",
        })
    for path in sorted(program.parent.glob(f"{program.name}.failed-*")):
        found.append({
            "kind": "failed", "path": str(path),
            "note": "启动失败、已回滚的那一版程序目录；留作排查，可以直接删除",
        })
    return found


def _previous_dir_is_safe(previous: Path, preserve: Sequence[str]) -> bool:
    """上一轮留下的旧程序目录能不能删：带着「数据已迁出」标记，且里面确实没有现网数据目录、数据库与配置文件。"""
    if not (previous / PREVIOUS_MARKER).is_file():
        return False
    for name in (config.DATA_DIR_NAME, config.HUB_DATA_DIR_NAME, config.CLOUD_DATA_DIR_NAME, *preserve):
        if (previous / name).exists():
            return False
    return not any(previous.glob("*.db")) and not any(previous.glob("*.conf"))


def retire_previous_dir() -> str:
    """安装前处理上一轮更新留下的旧程序目录 ``testsystem.old``，返回改名保留下来的目录（没有就返回空串）。

    带着「数据已迁出」标记、里面确实没有数据的才删；其它情况一律改名成 ``testsystem.old-kept-<时间>``
    保留，绝不删。删也删不掉、改名也做不到（被别的程序占用）就抛 UpdateError——这时服务还没停、什么都
    没改。这一步放在服务进程里做，安装脚本不删除任何目录：cmd 的 rmdir 删不掉深路径（见 ``_fs_path``），
    也不该在没人看着的时候删东西。
    """
    program = config.program_dir()
    previous = program.parent / f"{program.name}{PREVIOUS_SUFFIX}"
    if not previous.exists():
        return ""
    if _previous_dir_is_safe(previous, _preserved_paths()):
        _rmtree(previous)
    if not previous.exists():
        return ""
    kept = program.parent / f"{program.name}{PREVIOUS_SUFFIX}-kept-{datetime.now().strftime(_STAMP_FORMAT)}"
    try:
        previous.rename(kept)
    except OSError as exc:
        raise UpdateError(
            f"上一轮留下的旧程序目录 {previous} 删不掉也改不了名（被别的程序占用？），没有安装；"
            "关掉占用它的窗口（资源管理器、编辑器）后重新安装"
        ) from exc
    logger.warning("旧程序目录 %s 没有删掉，已改名保留为 %s", previous, kept)
    return str(kept)


def discard_leftover(path: str) -> dict[str, str]:
    """删掉一个更新留下的目录（更新页上的「删除」），返回给页面显示的结果。

    只认 ``leftover_dirs`` 列出来的、不带现网数据的那两类：上一版程序目录（``.old``，带「数据已迁出」标记）
    与启动失败已回滚的 ``.failed-*``。含数据或配置的旧目录（``.old-kept-*``）不在这里删——那里面可能是
    现网数据的唯一一份，要人核对过再手工删。路径按字符串归一化比对，不看链接指向哪里。
    返回里的 ``name`` 是目录名：操作日志按它记「删了哪个目录」。
    """
    wanted = os.path.normcase(os.path.normpath(str(path).strip().rstrip("/\\")))
    for item in leftover_dirs():
        if os.path.normcase(os.path.normpath(item["path"])) != wanted:
            continue
        if item["kind"] not in {"previous", "failed"}:
            raise UpdateError(
                f"{item['path']} 里可能还有数据或配置，不能在这里删除（{item['note']}）"
            )
        try:
            _rmtree(Path(item["path"]))
        except OSError as exc:  # noqa: BLE001 - 目录被占用、是个链接之类，都转成页面能显示的一句提示
            raise UpdateError(f"{item['path']} 没有删掉：{exc}") from exc
        if os.path.lexists(_fs_path(item["path"])):
            raise UpdateError(f"{item['path']} 没有删干净（有文件被别的程序占用？）：关掉占用它的窗口后再试")
        logger.info("已删除更新留下的目录 %s", item["path"])
        return {"message": f"已删除 {item['path']}", "path": item["path"], "name": Path(item["path"]).name}
    raise UpdateError(f"{path} 不是更新留下的目录（或者已经删掉了），没有删除任何东西")


# ---------- 安装（环境检查 → 安装前快照 → 生成更新脚本 → 分离启动 → 优雅停机） ----------


def _args_string(arguments: Sequence[str]) -> str:
    """重启命令里的参数串：逐个加双引号（命令行里出现引号的概率可以忽略）。"""
    return " ".join(f'"{argument}"' for argument in arguments)


def _exe_name() -> str:
    return "testsystem.exe" if os.name == "nt" else "testsystem"


def in_container() -> bool:
    """是不是在容器里运行（容器里不支持自更新：镜像换了才算更新）。"""
    return os.name != "nt" and Path("/.dockerenv").is_file()


def _running_unit() -> str | None:
    """本进程是不是由 systemd 服务拉起来的；是则返回单元名（认不出名字时返回空串），否则 None。

    只认「这台机器有 systemd 且本进程带着 systemd 给服务进程设的环境变量」——在终端里手工
    ``nohup`` 起的不算。被 systemd 管着的服务一停，同一个控制组里的其它进程都会被一并结束，
    安装脚本必须放到单独的单元里跑（systemd-run），也只有特权用户才改得了 /opt 下的程序目录。
    """
    if os.name == "nt" or not os.path.isdir("/run/systemd/system"):
        return None
    if not (os.environ.get("INVOCATION_ID") or os.environ.get("JOURNAL_STREAM")):
        return None
    try:
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        name = line.split(":", 2)[-1].rsplit("/", 1)[-1]
        if name.endswith(".service"):
            return name[: -len(".service")]
    return ""


def check_install_environment() -> str:
    """安装前的环境检查：做不到「换了目录还能把服务拉起来」就现在说清楚，别等停了机才发现。

    返回 POSIX 脚本要用的 systemd 单元名（不在 systemd 服务里运行时为空串）。不满足条件抛 UpdateError。
    """
    program = config.program_dir()
    root = program.parent
    if root == program or not root.is_dir():
        raise UpdateError(f"认不出发布包目录（程序目录是 {program}），无法在线更新；请改为手工升级")
    probe = root / f".update-write-check-{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
    except OSError as exc:
        raise UpdateError(
            f"程序目录的上一级不可写（{root}）：在线更新要在它下面暂存新版本、写安装脚本（{exc}）。"
            "请把发布包放在运行服务的账号可写的目录里（比如 C:\\Pilot\\），或者改为手工升级"
        ) from exc
    finally:
        probe.unlink(missing_ok=True)
    if os.name == "nt":
        # 安装脚本靠系统自带的 curl 轮询健康检查；没有它的系统装不了（每次都会当成「新版本没起来」而回滚）
        if not (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe").is_file():
            raise UpdateError("系统里没有自带的 curl.exe（Windows 10 1803 以前的版本不带它），无法确认新版本是否启动，不能在线安装；请改为手工升级")
        return ""
    unit = _running_unit()
    if unit is None:
        return ""
    if os.geteuid() != 0:
        raise UpdateError(
            "本服务由 systemd 以普通用户身份运行，改不了程序目录，无法在线安装。请用新发布包里的 install.sh 升级"
            "（sudo ./install.sh，数据目录和配置文件都会保留），或者由管理员先停服务、替换程序目录再启动"
        )
    if shutil.which("systemd-run") is None:
        raise UpdateError("系统里没有 systemd-run，无法在服务之外启动安装进程；请改为手工升级")
    return unit or ROLE_UNITS[role_from_arguments(sys.argv[1:])]


def pre_update_backup(backups: Any) -> str:
    """安装前留一份数据快照，返回备份文件路径；备份不了就拒绝安装（宁可不装，也不在没退路的情况下换版本）。"""
    if backups is None:
        return ""
    try:
        created = backups.create(kind="pre-update")
    except Exception as exc:  # noqa: BLE001 - 磁盘满、目录无权限… 任何原因都按「备份没成功」处理
        raise UpdateError(f"安装前的数据备份没有成功，为保护数据没有安装：{exc}") from exc
    try:
        backups.prune_pre_update(PRE_UPDATE_KEEP)
    except Exception:  # noqa: BLE001 - 轮换旧快照失败不影响安装
        logger.warning("清理旧的安装前快照失败", exc_info=True)
    logger.info("安装前已备份数据：%s", created.get("path"))
    return str(created.get("path") or "")


class _InstallSpec:
    """生成安装脚本要用的全部参数（两种平台的脚本共用同一份）。"""

    def __init__(
        self,
        staged: dict[str, Any],
        *,
        pid: int,
        host: str,
        port: int,
        tls: bool,
        arguments: Sequence[str],
        role: str = "terminal",
        backup: str = "",
        unit: str = "",
    ) -> None:
        self.root = config.program_dir().parent
        self.program = config.program_dir().name
        self.staging_dir = Path(str(staged["dir"]))
        self.exe = _exe_name()
        self.version = str(staged["version"])
        self.pid = int(pid)
        probe = host if host not in {"0.0.0.0", "::"} else "127.0.0.1"
        self.health_url = f"{'https' if tls else 'http'}://{probe}:{int(port)}/api/health"
        self.arguments = [str(argument) for argument in arguments]
        self.role = role
        self.restore_arguments = [*([] if role == "terminal" else [f"--{role}"]), "--restore"]
        self.backup = backup
        self.unit = unit
        self.candidate_unit = ROLE_UNITS.get(role, "testsystem")
        self.preserve = _preserved_paths()
        self.stamp = datetime.now().strftime(_STAMP_FORMAT)

    @property
    def markers_dir(self) -> Path:
        return staging_root() / _MARKERS_DIR_NAME

    @property
    def root_files_backup(self) -> Path:
        return staging_root() / ROOT_FILES_BACKUP_NAME

    @property
    def root_files_added(self) -> Path:
        return staging_root() / ROOT_FILES_ADDED_NAME

    def failure_details(self) -> dict[str, str]:
        """每种失败原因对应的人话说明（写进失败标记，更新页原样显示）。"""
        old = self.root / f"{self.program}{PREVIOUS_SUFFIX}"
        new = self.root / self.program
        return {
            "old-process-still-running": "旧服务进程没有按预期退出，没有做任何改动",
            "staging-missing": "暂存的新版本文件不见了（可能被手工清理），旧版本已重新启动",
            "program-in-use": "同一个程序目录里还有别的进程在运行（比如同机的主服务端），没有做改动，旧版本已重新启动；"
            "先停掉它再安装",
            "previous-dir-in-use": f"上一轮留下的旧程序目录 {old} 删不掉也改不了名（被别的程序占用？），"
            "没有做改动，旧版本已重新启动；关掉占用它的窗口后重新安装",
            "swap-failed": f"给程序目录改名失败（被占用或没有权限），没有做改动，旧版本已重新启动：{new}",
            "swap-failed-rolled-back": "新程序目录没能就位，旧版本已恢复并重新启动",
            "data-move-failed-rolled-back": "现网数据没能挪进新程序目录，已整体回滚，旧版本已重新启动",
            "health-check-wrong-version": "新版本起来了，但健康检查报的版本与安装目标不一致：没有自动处理（服务仍在运行），请人工检查",
            "health-check-failed-rolled-back": f"新版本没能正常启动，已回滚到旧版本并重新启动（数据已用安装前的快照还原）；"
            f"起不来的那一版程序目录留在 {self.root}\\{self.program}.failed-{self.stamp}，可以删除",
            "rollback-failed": f"回滚没有完成，服务现在没有运行。请手工处理：把 {old} 改回 {new}"
            "（同名目录先改名或删除），然后重新启动服务",
        }

    def failure_marker(self, reason: str) -> str:
        return json.dumps(
            {
                "status": "failed", "reason": reason, "target": self.version,
                "backup": self.backup, "detail": self.failure_details()[reason], "at": utc_now(),
            },
            ensure_ascii=False,
        )

    def markers(self) -> dict[str, str]:
        """安装脚本要用的全部标记文件内容：``<原因>.json`` 是失败记录，``previous.json`` 是给旧程序目录
        放的「数据已迁出」标记。脚本只把它们拷到位，不在 cmd / sh 里拼 JSON（省掉转义与编码问题）。"""
        payload = {f"{reason}.json": self.failure_marker(reason) for reason in self.failure_details()}
        payload["previous.json"] = json.dumps(
            {"previous_version": APP_VERSION, "replaced_by": self.version, "at": utc_now()}, ensure_ascii=False,
        )
        return payload


def _restart_start_line(spec: _InstallSpec) -> str:
    """Windows：拉起程序的 ``start`` 行（带窗口标题；路径与参数都加引号）。"""
    exe = spec.root / spec.program / spec.exe
    return f'start "Pilot 生产测试系统" "{exe}" {_args_string(spec.arguments)}'.rstrip()


#: 安装脚本里外部命令所在的目录由脚本开头的 ``set "SYS=%SystemRoot%\System32"`` 给出：一律写绝对路径，
#: PATH 里可能夹着别的同名程序（比如 Git 自带的 GNU find），而脚本全靠这些命令的退出码判断
#: 「旧进程退了没」「新版本起来了没」
_POWERSHELL = '"%SYS%\\WindowsPowerShell\\v1.0\\powershell.exe"'


def _powershell_stop_line() -> str:
    """只结束从**新程序目录**启动的进程（按可执行文件路径匹配）：回滚时新版本起不来却挂着进程用。
    同机其它目录里的角色（比如另开一份发布包跑的主服务端）不受影响。"""
    return (
        f'{_POWERSHELL} -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue '
        "| Where-Object { $_.ExecutablePath -ieq ($env:NEWDIR + '\\testsystem.exe') } "
        '| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1'
    )


def _powershell_in_use_line() -> str:
    """退出码 = 还从这个程序目录里运行的进程数（旧进程此时已经退出，剩下的都是别的角色或残留）。"""
    return (
        f'{_POWERSHELL} -NoProfile -ExecutionPolicy Bypass -Command "$n = @(Get-CimInstance Win32_Process -ErrorAction '
        "SilentlyContinue | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($env:OLDDIR + '\\', "
        '[System.StringComparison]::OrdinalIgnoreCase) }).Count; exit $n" >nul 2>&1'
    )


def build_install_script(
    staged: dict[str, Any],
    *,
    pid: int,
    host: str,
    port: int,
    tls: bool,
    arguments: Sequence[str],
    role: str = "terminal",
    backup: str = "",
    unit: str = "",
) -> str:
    """生成更新脚本（流程见模块说明）。Windows 是 GBK 编码的 .cmd，Linux 是 bash。"""
    spec = _InstallSpec(
        staged, pid=pid, host=host, port=port, tls=tls, arguments=arguments, role=role, backup=backup, unit=unit,
    )
    return _build_windows_script(spec) if os.name == "nt" else _build_posix_script(spec)


def _build_windows_script(spec: _InstallSpec) -> str:
    start = _restart_start_line(spec)
    curl = f'"%SYS%\\curl.exe" -s -k --max-time 5 "{spec.health_url}"'
    # 健康检查的 JSON 是 "version":"<版本>"：.* 跨过中间的引号与冒号，后面的 [^0-9] 排除 0.15.10 这种前缀相同的版本
    health_probe_line = f'{curl} 2>nul | "%SYS%\\findstr.exe" /R "version.*{spec.version}[^0-9]" >nul'
    preserve = " ".join(f'"{name}"' for name in spec.preserve)
    lines: list[str] = [
        "@echo off",
        "chcp 936 >nul",
        "rem Pilot 生产测试系统在线更新脚本（由更新功能生成，勿手工改动）",
        "rem 本脚本和暂存目录都在程序目录外面（发布包目录下的 .update 里），给程序目录改名后它照样往下执行。",
        "rem 任何一步失败都会把旧版本重新拉起来；任何分支都不删除含有数据的目录。",
        "setlocal EnableExtensions DisableDelayedExpansion",
        "rem 外部命令一律用系统目录下的绝对路径：PATH 里可能夹着别的同名程序（比如 Git 自带的 find）",
        'set "SYS=%SystemRoot%\\System32"',
        f'set "ROOT={spec.root}"',
        f'set "PROGRAM={spec.program}"',
        f'set "STAGING={spec.staging_dir}"',
        f'set "EXE={spec.exe}"',
        f'set "OLD_PID={spec.pid}"',
        f'set "TARGET={spec.version}"',
        f'set "PENDING={updates_dir() / _PENDING_FILE}"',
        f'set "MARKER={updates_dir() / _LAST_INSTALL_FILE}"',
        f'set "MARKERS={spec.markers_dir}"',
        f'set "STAMP={spec.stamp}"',
        f'set "BACKUP={spec.backup}"',
        f'set "PRESERVE={preserve}"',
        f"set RESTORE={_args_string(spec.restore_arguments)}",
        f'set "ROOTOLD={spec.root_files_backup}"',
        f'set "ROOTADDED={spec.root_files_added}"',
        'cd /d "%ROOT%"',
        "echo [更新] 开始安装，等待旧进程退出",
        "",
        f"rem [1] 等旧服务进程退出（最多 {WAIT_EXIT_TIMEOUT_S} 秒）；它不退就不动任何东西",
        "set /a WAITED=0",
        ":wait_exit",
        f'"%SYS%\\tasklist.exe" /NH /FI "PID eq %OLD_PID%" 2>nul | "%SYS%\\find.exe" "%OLD_PID%" >nul',
        "if errorlevel 1 goto exited",
        f"if %WAITED% GEQ {WAIT_EXIT_TIMEOUT_S} goto wait_timeout",
        '"%SYS%\\ping.exe" -n 2 127.0.0.1 >nul',
        "set /a WAITED+=1",
        "goto wait_exit",
        ":wait_timeout",
        "call :fail old-process-still-running",
        "exit /b 1",
        "",
        "rem [2] 暂存的新程序必须在；不在就把旧版本拉起来（它刚才已经退出了）",
        ":exited",
        f'if exist "%STAGING%\\%PROGRAM%\\%EXE%" goto check_in_use',
        "call :fail staging-missing",
        start,
        "exit /b 1",
        "",
        "rem [3] 同一个程序目录里还有别的进程在跑（比如同机的主服务端）：不动，重新拉起旧版本",
        ":check_in_use",
        f'set "OLDDIR=%ROOT%\\%PROGRAM%"',
        _powershell_in_use_line(),
        "if not errorlevel 1 goto rename_old",
        "call :fail program-in-use",
        start,
        "exit /b 1",
        "",
        "rem [4] 上一轮留下的旧程序目录已在安装前处理掉（服务进程里做的：能删的已删，不能删的改名保留）；",
        "rem     这里还冒出一个来就是中途出现的，不动它",
        f'if exist "%ROOT%\\%PROGRAM%.old" goto old_dir_stuck',
        "",
        "rem [5] 换目录：程序目录改名为 .old，暂存的新程序目录顶上（同一个磁盘上就是改名，瞬间完成）",
        ":rename_old",
        f'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.old"',
        "if errorlevel 1 goto swap_failed",
        f'move "%STAGING%\\%PROGRAM%" "%ROOT%\\%PROGRAM%" >nul',
        "if errorlevel 1 goto move_failed",
        "echo [更新] 程序目录已换好",
        "rem 发布包根目录的启动脚本与说明文档换成新版：被换下的旧文件先存一份（新版本起不来回滚时还原）；",
        "rem     上一轮安装留下的备份与清单先清掉，免得回滚时错拿旧的",
        "call :drop_root_files",
        'if not exist "%ROOTOLD%" mkdir "%ROOTOLD%"',
        f'for %%F in ("%STAGING%\\*.*") do call :install_root_file "%%~fF"',
        f'rmdir "%STAGING%" >nul 2>&1',
        "rem 老布局下还在程序目录里面的现网数据与配置：从旧目录挪进新目录（挪不动就整体回滚）",
        "call :move_preserved",
        f'copy /y "%MARKERS%\\previous.json" "%ROOT%\\%PROGRAM%.old\\{PREVIOUS_MARKER}" >nul 2>&1',
        "",
        "rem [6] 启动新版本",
        start,
        "echo [更新] 新版本已拉起，等待健康检查",
        "",
        "rem [7] 轮询健康检查，确认版本切到目标（成功时保留 pending：新版本启动对账后记成功）",
        "set /a TRIES=0",
        ":health",
        '"%SYS%\\ping.exe" -n 3 127.0.0.1 >nul',
        health_probe_line,
        "if not errorlevel 1 goto done",
        "set /a TRIES+=1",
        f"if %TRIES% LSS {HEALTH_TRIES} goto health",
        "echo [更新] 健康检查超时",
        "",
        "rem [8] 超时：有别的服务在监听这个端口就不能乱动",
        f"{curl} >nul 2>&1",
        "if not errorlevel 1 goto wrong_version",
        "goto rollback",
        ":wrong_version",
        "rem 换目录已经完成、服务在跑：这里不动程序，只把根目录文件的备份清掉",
        "call :drop_root_files",
        "call :fail health-check-wrong-version",
        "exit /b 1",
        "",
        "rem [9] 新版本没起来：结束它、换回旧目录、用安装前的快照还原数据、重新启动旧版本",
        ":rollback",
        f'set "NEWDIR=%ROOT%\\%PROGRAM%"',
        _powershell_stop_line(),
        '"%SYS%\\ping.exe" -n 4 127.0.0.1 >nul',
        "call :restore_preserved",
        f'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.failed-%STAMP%"',
        "if errorlevel 1 goto rollback_stuck",
        f'ren "%ROOT%\\%PROGRAM%.old" "%PROGRAM%"',
        "if errorlevel 1 goto rollback_stuck",
        f'del "%ROOT%\\%PROGRAM%\\{PREVIOUS_MARKER}" >nul 2>&1',
        "call :restore_root_files",
        'if "%BACKUP%"=="" goto after_restore',
        f'"%ROOT%\\%PROGRAM%\\%EXE%" %RESTORE% "%BACKUP%" >nul 2>&1',
        ":after_restore",
        "call :fail health-check-failed-rolled-back",
        start,
        "exit /b 1",
        ":rollback_stuck",
        "call :fail rollback-failed",
        "exit /b 1",
        "",
        ":done",
        "echo [更新] 已切换到新版本",
        "call :drop_root_files",
        "exit /b 0",
        "",
        ":old_dir_stuck",
        "call :fail previous-dir-in-use",
        start,
        "exit /b 1",
        ":swap_failed",
        "call :fail swap-failed",
        start,
        "exit /b 1",
        ":move_failed",
        f'ren "%ROOT%\\%PROGRAM%.old" "%PROGRAM%"',
        "if errorlevel 1 goto rollback_stuck",
        "call :fail swap-failed-rolled-back",
        start,
        "exit /b 1",
        ":data_move_failed",
        "call :restore_preserved",
        f'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.failed-%STAMP%"',
        "if errorlevel 1 goto rollback_stuck",
        f'ren "%ROOT%\\%PROGRAM%.old" "%PROGRAM%"',
        "if errorlevel 1 goto rollback_stuck",
        "call :restore_root_files",
        "call :fail data-move-failed-rolled-back",
        start,
        "exit /b 1",
        ":drop_root_files",
        f'if exist "%ROOTADDED%" del /q "%ROOTADDED%" >nul 2>&1',
        f'if not exist "%ROOTOLD%" exit /b 0',
        f'del /q "%ROOTOLD%\\*.*" >nul 2>&1',
        f'rmdir "%ROOTOLD%" >nul 2>&1',
        "exit /b 0",
        ":restore_root_files",
        "rem 发布包根目录的启动脚本与说明文档还原成更新前的：被换下的旧文件放回去，更新新增的文件删掉",
        f'if not exist "%ROOTOLD%" exit /b 0',
        f'for %%F in ("%ROOTOLD%\\*.*") do copy /y "%%~fF" "%ROOT%\\" >nul 2>&1',
        f'if exist "%ROOTADDED%" for /f "usebackq delims=" %%N in ("%ROOTADDED%") do del /q "%ROOT%\\%%N" >nul 2>&1',
        "call :drop_root_files",
        "exit /b 0",
        ":install_root_file",
        "rem 发布包根目录的一个文件（启动脚本 / 说明文档）：原先有的旧文件先存一份，原先没有的记下名字（回滚时删掉）；",
        "rem 再换成新版，拷成功才删暂存里那份。一条一句地写：cmd 里「if exist X A & B」的 B 也属于 if 的分支，",
        "rem 写成一行会漏掉原先不存在的文件",
        f'if exist "%~nx1" goto root_file_replace',
        f'>>"%ROOTADDED%" echo %~nx1',
        "goto root_file_place",
        ":root_file_replace",
        f'copy /y "%~nx1" "%ROOTOLD%\\%~nx1" >nul 2>&1',
        ":root_file_place",
        f'copy /y "%~1" . >nul',
        "if errorlevel 1 exit /b 0",
        f'del /q "%~1" >nul 2>&1',
        "exit /b 0",
        "",
        ":fail",
        "rem 写失败记录（预先写好的文件直接拷过去）、清 pending；参数 1 是原因",
        "echo [更新] 失败：%~1",
        f'copy /y "%MARKERS%\\%~1.json" "%MARKER%" >nul 2>&1',
        f'del "%PENDING%" >nul 2>&1',
        "exit /b 0",
        ":move_preserved",
        'if "%PRESERVE%"=="" exit /b 0',
        "for %%N in (%PRESERVE%) do call :move_one %%N",
        "exit /b 0",
        ":move_one",
        f'if not exist "%ROOT%\\%PROGRAM%.old\\%~1" exit /b 0',
        f'if exist "%ROOT%\\%PROGRAM%\\%~1" goto data_move_failed',
        f'move /y "%ROOT%\\%PROGRAM%.old\\%~1" "%ROOT%\\%PROGRAM%\\%~1" >nul 2>&1',
        "if errorlevel 1 goto data_move_failed",
        "exit /b 0",
        ":restore_preserved",
        'if "%PRESERVE%"=="" exit /b 0',
        "for %%N in (%PRESERVE%) do call :restore_one %%N",
        "exit /b 0",
        ":restore_one",
        f'if not exist "%ROOT%\\%PROGRAM%\\%~1" exit /b 0',
        f'if exist "%ROOT%\\%PROGRAM%.old\\%~1" exit /b 0',
        f'move /y "%ROOT%\\%PROGRAM%\\%~1" "%ROOT%\\%PROGRAM%.old\\%~1" >nul 2>&1',
        "exit /b 0",
    ]
    return "\r\n".join(lines) + "\r\n"


def _build_posix_script(spec: _InstallSpec) -> str:
    args = _args_string(spec.arguments)
    restore_args = _args_string(spec.restore_arguments)
    preserve = "(" + " ".join(f'"{name}"' for name in spec.preserve) + ")"
    return f"""#!/usr/bin/env bash
# Pilot 生产测试系统在线更新脚本（由更新功能生成，勿手工改动）
# 本脚本和暂存目录都在程序目录外面（发布包目录下的 .update 里），给程序目录改名后它照样往下执行。
# 任何一步失败都会把旧版本重新拉起来；任何分支都不删除含有数据的目录。
set -u
ROOT="{spec.root}"
PROGRAM="{spec.program}"
STAGING="{spec.staging_dir}"
EXE="{spec.exe}"
OLD_PID={spec.pid}
TARGET="{spec.version}"
PENDING="{updates_dir() / _PENDING_FILE}"
MARKER="{updates_dir() / _LAST_INSTALL_FILE}"
MARKERS="{spec.markers_dir}"
STAMP="{spec.stamp}"
BACKUP="{spec.backup}"
UNIT="{spec.unit}"
CANDIDATE="{spec.candidate_unit}"
PRESERVE={preserve}
ROOTOLD="{spec.root_files_backup}"
ROOTADDED="{spec.root_files_added}"
ARGS={args}
RESTORE_ARGS={restore_args}
HEALTH="{spec.health_url}"
exec >>"{staging_root() / INSTALL_LOG_NAME}" 2>&1

fail() {{
  echo "[更新] 失败：$1（$(date '+%Y-%m-%d %H:%M:%S')）"
  cp -f "$MARKERS/$1.json" "$MARKER" 2>/dev/null || true
  rm -f "$PENDING" 2>/dev/null || true
}}
# 拉起当前就位的程序：由 systemd 管着的服务走 systemctl，否则按原来的方式后台启动
start_program() {{
  if [ -n "$UNIT" ]; then
    systemctl start "$UNIT" >/dev/null 2>&1 || true
  else
    (cd "$ROOT" && nohup "$ROOT/$PROGRAM/$EXE" $ARGS >> /dev/null 2>&1 &)
  fi
}}
running_here() {{
  pgrep -f "$ROOT/$PROGRAM/$EXE" >/dev/null 2>&1
}}
stop_new_program() {{
  [ -z "$UNIT" ] || systemctl stop "$UNIT" >/dev/null 2>&1 || true
  pkill -f "$ROOT/$PROGRAM/$EXE" 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    running_here || return 0
    sleep 1
  done
}}
restore_backup() {{
  [ -n "$BACKUP" ] || return 0
  "$ROOT/$PROGRAM/$EXE" $RESTORE_ARGS "$BACKUP" >/dev/null 2>&1 || true
}}
# 老布局下还在程序目录里面的现网数据与配置：旧目录与新目录之间对挪
move_preserved() {{
  for NAME in ${{PRESERVE[@]+"${{PRESERVE[@]}}"}}; do
    [ -e "$OLD/$NAME" ] || continue
    [ -e "$ROOT/$PROGRAM/$NAME" ] && return 1
    mv "$OLD/$NAME" "$ROOT/$PROGRAM/$NAME" || return 1
  done
  return 0
}}
restore_preserved() {{
  for NAME in ${{PRESERVE[@]+"${{PRESERVE[@]}}"}}; do
    if [ -e "$ROOT/$PROGRAM/$NAME" ] && [ ! -e "$OLD/$NAME" ]; then
      mv "$ROOT/$PROGRAM/$NAME" "$OLD/$NAME" || return 1
    fi
  done
  return 0
}}
# 发布包根目录的启动脚本与说明文档还原成更新前的（换目录后已经换成了新版）：被换下的旧文件放回去，
# 更新新增的文件按清单删掉
restore_root_files() {{
  [ -d "$ROOTOLD" ] || return 0
  for FILE in "$ROOTOLD"/*; do
    [ -f "$FILE" ] && cp -f "$FILE" "$ROOT/" || true
  done
  if [ -f "$ROOTADDED" ]; then
    while IFS= read -r NAME; do rm -f "$ROOT/$NAME"; done < "$ROOTADDED"
  fi
  rm -rf "$ROOTOLD" "$ROOTADDED"
}}

echo "[更新] 开始安装 v$TARGET（等待进程 $OLD_PID 退出）"
# [1] 等旧进程退出（最多 {WAIT_EXIT_TIMEOUT_S} 秒）；它不退就不动任何东西
WAITED=0
while kill -0 "$OLD_PID" 2>/dev/null; do
  if [ "$WAITED" -ge {WAIT_EXIT_TIMEOUT_S} ]; then
    fail old-process-still-running
    exit 1
  fi
  sleep 1
  WAITED=$((WAITED + 1))
done
# 不在 systemd 服务里运行、但机器上装着本角色的服务单元时，按单元启停
if [ -z "$UNIT" ] && [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 \\
   && systemctl list-unit-files 2>/dev/null | grep -q "^$CANDIDATE\\.service"; then
  UNIT="$CANDIDATE"
fi
# [2] systemd 的服务先停稳（Restart=always 的单元不会在换目录时被拉起来）
[ -z "$UNIT" ] || systemctl stop "$UNIT" >/dev/null 2>&1 || true
for _ in 1 2 3 4 5; do running_here || break; sleep 1; done
NEW="$STAGING/$PROGRAM"
if [ ! -f "$NEW/$EXE" ]; then
  fail staging-missing
  start_program
  exit 1
fi
# [3] 同一个程序目录里还有别的进程在跑（比如同机的另一个角色）：不动
if running_here; then
  fail program-in-use
  start_program
  exit 1
fi
# [4] 上一轮留下的旧程序目录已在安装前处理掉（服务进程里做的：能删的已删，不能删的改名保留）；
#     这里还冒出一个来就是中途出现的，不动它
OLD="$ROOT/$PROGRAM.old"
if [ -e "$OLD" ]; then fail previous-dir-in-use; start_program; exit 1; fi
# [5] 换目录：程序目录改名为 .old，暂存的新程序目录顶上（同一个文件系统上就是改名，瞬间完成）
if ! mv "$ROOT/$PROGRAM" "$OLD"; then
  fail swap-failed
  start_program
  exit 1
fi
if ! mv "$NEW" "$ROOT/$PROGRAM"; then
  if ! mv "$OLD" "$ROOT/$PROGRAM"; then fail rollback-failed; exit 1; fi
  fail swap-failed-rolled-back
  start_program
  exit 1
fi
echo "[更新] 程序目录已换好"
# 发布包根目录的启动脚本与说明文档换成新版：被换下的旧文件先存一份（新版本起不来回滚时还原），
# 原先没有的文件名记进清单（回滚时删掉）；上一轮安装留下的备份与清单先清掉，免得回滚时错拿旧的
rm -rf "$ROOTOLD" "$ROOTADDED"
mkdir -p "$ROOTOLD"
: > "$ROOTADDED"
for FILE in "$STAGING"/*; do
  [ -f "$FILE" ] || continue
  NAME="$(basename "$FILE")"
  if [ -f "$ROOT/$NAME" ]; then cp -f "$ROOT/$NAME" "$ROOTOLD/$NAME"; else printf '%s\\n' "$NAME" >> "$ROOTADDED"; fi
  cp -f "$FILE" "$ROOT/$NAME"
done
rm -rf "$STAGING"
if ! move_preserved; then
  restore_preserved || true
  if ! mv "$ROOT/$PROGRAM" "$ROOT/$PROGRAM.failed-$STAMP" || ! mv "$OLD" "$ROOT/$PROGRAM"; then
    fail rollback-failed
    exit 1
  fi
  restore_root_files
  fail data-move-failed-rolled-back
  start_program
  exit 1
fi
if [ -e "$OLD" ]; then cp -f "$MARKERS/previous.json" "$OLD/{PREVIOUS_MARKER}" 2>/dev/null; fi
# [6] 重启新版本，轮询健康检查（成功时保留 pending：新版本启动对账后记成功）
start_program
echo "[更新] 新版本已拉起，等待健康检查"
TRIES=0
while [ "$TRIES" -lt {HEALTH_TRIES} ]; do
  sleep {HEALTH_INTERVAL_S}
  if curl -s -k --max-time 5 "$HEALTH" 2>/dev/null | grep -q "version.*$TARGET[^0-9]"; then
    rm -rf "$ROOTOLD" "$ROOTADDED"
    echo "[更新] 已切到 v$TARGET"
    exit 0
  fi
  TRIES=$((TRIES + 1))
done
echo "[更新] 健康检查超时"
# [7] 超时：有别的服务在监听这个端口就不能乱动
if curl -s -k --max-time 5 "$HEALTH" >/dev/null 2>&1; then
  rm -rf "$ROOTOLD" "$ROOTADDED"
  fail health-check-wrong-version
  exit 1
fi
# [8] 新版本没起来：结束它、换回旧目录、用安装前的快照还原数据、重新启动旧版本
stop_new_program
restore_preserved || true
if ! mv "$ROOT/$PROGRAM" "$ROOT/$PROGRAM.failed-$STAMP"; then
  fail rollback-failed
  exit 1
fi
if ! mv "$OLD" "$ROOT/$PROGRAM"; then
  mv "$ROOT/$PROGRAM.failed-$STAMP" "$ROOT/$PROGRAM" || true
  fail rollback-failed
  start_program
  exit 1
fi
rm -f "$ROOT/$PROGRAM/{PREVIOUS_MARKER}"
restore_root_files
restore_backup
fail health-check-failed-rolled-back
start_program
exit 1
"""


def _write_script(spec: _InstallSpec) -> Path:
    """按 ``spec`` 生成安装脚本与标记文件，返回脚本路径（都在 ``.update/`` 下，程序目录外面）。"""
    text = _build_windows_script(spec) if os.name == "nt" else _build_posix_script(spec)
    script_path = staging_root() / ("install-update.cmd" if os.name == "nt" else "install-update.sh")
    try:
        staging_root().mkdir(parents=True, exist_ok=True)
        for name, payload in spec.markers().items():
            marker_path = spec.markers_dir / name
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(payload, encoding="utf-8")
        if os.name == "nt":
            script_path.write_text(text, encoding="gbk", newline="")
        else:
            script_path.write_text(text, encoding="utf-8", newline="\n")
            script_path.chmod(0o755)
    except UnicodeEncodeError as exc:
        raise UpdateError(f"更新脚本里有系统编码（GBK）写不了的字符，无法生成脚本：{exc}") from exc
    except OSError as exc:
        raise UpdateError(f"写更新脚本失败（{script_path}）：{exc}") from exc
    return script_path


def install_update(
    staged: dict[str, Any], *, busy_reason: str | None = None, backups: Any = None,
) -> dict[str, Any]:
    """用暂存好的更新包安装：环境检查 → 清理上一轮的旧程序目录 → 安装前快照 → 生成脚本 → 分离进程拉起
    → 延迟优雅停机。

    前置条件都在这里拦：源码运行不支持、有任务在执行（``busy_reason`` 非空）、暂存目录丢失、平台不符、
    版本不比当前新、程序目录的上一级不可写（Linux 上由非 root 的 systemd 服务运行也不行）。上一轮留下
    的旧程序目录删不掉也改不了名（``retire_previous_dir``）也不装。传入 ``backups``（BackupManager）时
    安装前先留一份数据快照，备份失败就不装。脚本拉起后本进程晚 1 秒优雅停机（响应先发回页面）。
    """
    if not config.is_frozen():
        raise UpdateError("当前是源码运行，不支持在线安装更新；请用 git pull 拉取代码后重启服务")
    if busy_reason:
        raise UpdateError(f"当前有任务在执行，不能安装更新：{busy_reason}（等它结束后再装）")
    version = str(staged.get("version") or "")
    if not is_newer_version(version, APP_VERSION):
        raise UpdateError(f"暂存的版本（v{version}）不比当前版本（v{APP_VERSION}）新")
    if str(staged.get("platform")) != platform_tag():
        raise UpdateError(f"暂存的更新包平台（{staged.get('platform')}）与本机（{platform_tag()}）不符")
    staging_dir = Path(str(staged.get("dir") or ""))
    if not (staging_dir / "testsystem").is_dir():
        raise UpdateError("暂存的更新文件丢失（可能被手工清理），请重新检查更新后再安装")
    if in_container():
        raise UpdateError("容器里运行不支持自更新：请拉取新版镜像重建容器")

    role = role_from_arguments(sys.argv[1:])
    unit = check_install_environment()
    retire_previous_dir()
    settings = config.active_settings()
    arguments = sys.argv[1:]
    backup_path = pre_update_backup(backups)
    spec = _InstallSpec(
        staged, pid=os.getpid(), host=settings.host if settings else "127.0.0.1",
        port=int(settings.port) if settings else 8000, tls=bool(settings.tls) if settings else False,
        arguments=arguments, role=role, backup=backup_path, unit=unit,
    )
    script_path = _write_script(spec)
    _write_json(updates_dir() / _PENDING_FILE, {"target": version, "started_at": utc_now()})

    if os.name == "nt":
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(script_path)]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        popen_kwargs: dict[str, Any] = {"creationflags": flags}
    elif unit:
        # 由 systemd 管着的服务：安装脚本放进独立的临时单元里跑（服务一停，同一控制组里的进程都会被一并结束）
        command = [
            "systemd-run", "--quiet", "--collect", f"--unit={unit}-update-{version.replace('.', '-')}",
            f"--description=Pilot update {version}", "/bin/bash", str(script_path),
        ]
        popen_kwargs = {}
    else:
        command = ["bash", str(script_path)]
        popen_kwargs = {"start_new_session": True}
    pending_path = updates_dir() / _PENDING_FILE
    try:
        if os.name == "nt":
            # 脚本的输出追加到 .update/install.log（排查「哪一步没走完」用）
            log_handle = (staging_root() / INSTALL_LOG_NAME).open("ab")
            try:
                subprocess.Popen(  # noqa: S603 - 命令与脚本都是我们自己生成的
                    command, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
                    close_fds=True, **popen_kwargs,
                )
            finally:
                log_handle.close()
        elif unit:
            launched = subprocess.run(  # noqa: S603 - 同上
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=30, check=False,
            )
            if launched.returncode != 0:
                raise UpdateError(
                    f"无法通过 systemd 启动安装进程（systemd-run 退出码 {launched.returncode}），没有安装；请改为手工升级"
                )
        else:
            subprocess.Popen(  # noqa: S603 - 同上
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, **popen_kwargs,
            )
    except UpdateError:
        pending_path.unlink(missing_ok=True)
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        pending_path.unlink(missing_ok=True)
        raise UpdateError(f"启动更新脚本失败：{exc}") from exc

    logger.info("更新脚本已启动（%s），本服务将在 1 秒后优雅停机并切换到 v%s", script_path, version)
    threading.Timer(1.0, _delayed_shutdown).start()
    message = f"正在安装 v{version}：服务将自动重启，页面稍后会自动恢复"
    if backup_path:
        message += f"（安装前已备份数据：{backup_path}）"
    return {
        "message": message,
        "target_version": version,
        "backup": backup_path,
    }


def _delayed_shutdown() -> None:
    """安装响应发出后的延迟停机：走 uvicorn 优雅停机（lifespan 收尾老化与同步线程）。"""
    if not server_runtime.request_shutdown():
        logger.error("更新已触发但没有登记运行中的 server，无法优雅停机；请手工重启服务完成更新")


# ---------- 终端的后台检查线程（hub / 云端自更新不需要它，走控制台接口） ----------


class UpdateManager:
    """后台线程：按周期向 hub 询问新版本，发现后自动下载并解包就绪；安装由管理员在页面触发。

    hub / 云端角色不启动这个线程（它们的更新源是自己的仓库与控制台），只有终端用它；
    ``db_source`` 与其他管理器一样传 lambda，测试里可以整体换库。没有 hub 时可以在更新页
    上传本地的更新包（``stage_local``），之后的安装流程与 hub 分发的包完全一样。
    """

    def __init__(self, db_source: Callable[[], Any], client_source: Callable[[], Any] | None = None):
        self._db_source = db_source
        self._client_source = client_source or self._client_from_sync_config
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {}

    # -- 生命周期

    def start(self) -> None:
        """加载上次的暂存状态并启动检查线程（幂等）。"""
        with self._lock:
            self._state = load_state()
            # 上次退出时正下载到一半：作废，等下一轮重来；就绪的暂存目录不在了（被手工删了）也一样
            if self._state.get("phase") in {"downloading", "extracting", "installing"}:
                self._state["phase"] = "idle"
            staged = self._state.get("staged")
            if staged and not Path(str(staged.get("dir") or ""), "testsystem").is_dir():
                self._state["staged"] = None
                self._state["phase"] = "idle"
            self._state.setdefault("phase", "idle")
            save_state(self._state)
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="update-check", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    def wake(self) -> None:
        """立刻做一轮检查（后台线程的入口；页面触发同步检查走 ``check_now``）。"""
        self._wake.set()

    # -- 页面接口

    def status(self) -> dict[str, Any]:
        """更新页状态：当前版本、可用版本、暂存进度、最近一次安装结果、数据目录位置与更新留下的目录。"""
        with self._lock:
            state = dict(self._state)
        return self._status_of(state)

    def check_now(self) -> dict[str, Any]:
        """立即检查一次（页面「检查更新」按钮）：同步做完询问，发现新版本后唤醒后台下载。"""
        try:
            summary = self._tick()
        except Exception as exc:
            if isinstance(exc, UpdateError):
                raise
            raise UpdateError(f"检查更新失败：{exc}") from exc
        return summary

    def install_now(self, *, busy_reason: str | None = None, backups: Any = None) -> dict[str, Any]:
        """安装已就绪的更新包（页面「安装并重启」按钮）。"""
        with self._lock:
            staged = self._state.get("staged")
        if not staged:
            raise UpdateError("还没有就绪的更新包：请先「检查更新」，等它自动下载解包完成")
        result = install_update(dict(staged), busy_reason=busy_reason, backups=backups)
        with self._lock:
            self._state["phase"] = "installing"
            save_state(self._state)
        return result

    def stage_local(self, archive: Path) -> dict[str, Any]:
        """用本地上传的更新包解包就绪（不经过 hub）：之后的安装流程与 hub 分发的包完全一样。

        ``archive`` 必须已经在数据目录的 ``updates/`` 下；文件名要符合规则、平台要匹配、版本要比当前新。
        """
        parsed = parse_package_name(archive.name)
        if parsed is None:
            raise UpdateError(f"更新包文件名不符合规则：{archive.name}（应为 testsystem-<版本>-<平台>.zip）")
        if parsed["platform"] != platform_tag():
            raise UpdateError(f"更新包平台是 {parsed['platform']}，本机是 {platform_tag()}，不能安装")
        if not is_newer_version(parsed["version"], APP_VERSION):
            raise UpdateError(f"更新包版本（v{parsed['version']}）不比当前版本（v{APP_VERSION}）新")
        try:
            staged = stage_package(archive)
        except UpdateError:
            raise
        except Exception as exc:  # noqa: BLE001 - 磁盘与压缩包错误统一转成提示
            raise UpdateError(f"解包更新包失败：{exc}") from exc
        package = {
            "version": parsed["version"], "platform": parsed["platform"], "filename": parsed["filename"],
            "size": archive.stat().st_size, "sha256": "", "notes": "", "published_at": "", "source": "local",
        }
        with self._lock:
            self._state["available"] = package
            self._state["staged"] = staged
            self._state["phase"] = "ready"
            self._state["error"] = ""
            self._state["local_package"] = str(archive)
            self._save_locked()
        logger.info("本地上传的更新包 v%s 已解包就绪", parsed["version"])
        return self.status()

    def clear_local(self) -> dict[str, Any]:
        """丢掉本地上传的更新包（暂存目录与上传的文件一并删掉），回到空闲状态。"""
        with self._lock:
            available = self._state.get("available") or {}
            staged: dict[str, Any] = {}
            if available.get("source") == "local":
                staged = dict(self._state.get("staged") or {})
                archive = str(self._state.get("local_package") or "")
                self._state["available"] = None
                self._state["staged"] = None
                self._state["phase"] = "idle"
                self._state["error"] = ""
                self._state.pop("local_package", None)
                self._save_locked()
            else:
                archive = ""
        if staged.get("dir"):
            _rmtree(Path(str(staged["dir"])))
        if archive:
            Path(archive).unlink(missing_ok=True)
        return self.status()

    # -- 内部实现

    def _client_from_sync_config(self) -> Any:
        """按数据同步配置构造 hub 客户端（地址/token 现取现用，改配置立即生效）。"""
        from .hubsync import hub_settings
        from .hubsync.client import HubClient

        config_map = hub_settings.load_config(self._db_source())
        if not config_map.get("enabled") or not config_map.get("url") or not config_map.get("token"):
            return None
        return HubClient(
            str(config_map["url"]),
            str(config_map["token"]),
            timeout=float(config_map.get("timeout_seconds") or 15),
            verify_tls=bool(config_map.get("verify_tls", True)),
            ca_cert=str(config_map.get("ca_cert") or "") or None,
        )

    def _auto_check_enabled(self) -> bool:
        db = self._db_source()
        try:
            return bool(db.setting("update_auto_check", True)) if db is not None else True
        except Exception:  # noqa: BLE001 - 库没准备好时按开着处理
            return True

    def _loop(self) -> None:
        from .hubsync.client import HubError

        while not self._stop.is_set():
            try:
                if self._auto_check_enabled():
                    self._tick()
            except (UpdateError, HubError):
                pass  # 还没接入主服务端或 Hub 暂不可达之类的常态：安静跳过，等下一轮
            except Exception:  # noqa: BLE001 - 后台轮询任何错误都不中断线程
                utils.log_exception()
            self._wake.wait(CHECK_INTERVAL_S)
            self._wake.clear()

    def _tick(self) -> dict[str, Any]:
        """一轮检查：问 hub 有没有新版本；有就（继续）下载解包就绪。本地上传的包就绪时不打扰它。"""
        from .hubsync.client import HubError

        with self._lock:
            available = dict(self._state.get("available") or {})
        if available.get("source") == "local" and self._state.get("phase") == "ready":
            summary = self._summary(available)
            return {"available": summary, "message": f"已就绪本地上传的更新包 v{available.get('version')}，可以安装"}
        client = self._client_source()
        if client is None:
            raise UpdateError("尚未接入主服务端，无法检查更新（请先在「数据同步」页配置并启用，或在上面上传更新包）")
        package = client.latest_update(platform_tag())
        with self._lock:
            self._state["last_check_at"] = utc_now()
        if not package or not is_newer_version(str(package.get("version") or ""), APP_VERSION):
            with self._lock:
                if self._state.get("phase") != "ready":
                    self._state["available"] = None
                    self._state["phase"] = "idle"
                self._save_locked()
            return {"available": None, "message": "已是最新版本"}
        version = str(package.get("version"))
        with self._lock:
            previous = self._state.get("available") or {}
            changed = previous.get("sha256") != package.get("sha256") or previous.get("version") != version
            self._state["available"] = package
            if changed:
                # 换了包（重新发布过）：之前的暂存作废，重新下载解包
                self._state["phase"] = "downloading"
                self._state["staged"] = None
                self._state["error"] = ""
                self._state.pop("local_package", None)
            self._save_locked()
        summary = self._summary(package)
        if self._state.get("phase") == "ready":
            return {"available": summary, "message": f"发现新版本 v{version}（已就绪，可以安装）"}
        try:
            self._prepare(client)
        except Exception as exc:  # noqa: BLE001 - 下载/解包失败留给下一轮重试
            with self._lock:
                self._state["phase"] = "idle"
                self._state["error"] = str(exc)[:300]
                self._save_locked()
            if isinstance(exc, HubError):
                raise UpdateError(f"发现新版本 v{version}，但下载失败：{exc}") from exc
            raise
        with self._lock:
            ready = self._state.get("phase") == "ready"
            error = str(self._state.get("error") or "")
        if ready:
            return {"available": summary, "message": f"发现新版本 v{version}，已下载就绪，可以安装"}
        if error:
            raise UpdateError(error)
        return {"available": summary, "message": f"发现新版本 v{version}"}

    def _prepare(self, client: Any) -> None:
        """把 available 的包下载并解包就绪；已是就绪状态则跳过。"""
        with self._lock:
            package = self._state.get("available")
        if not package or self._state.get("phase") == "ready":
            return
        archive = updates_dir() / str(package.get("filename") or "")
        try:
            self._set_phase("downloading")
            client.download_update(package, archive)
            self._set_phase("extracting")
            staged = stage_package(archive)
        except UpdateError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络与文件错误统一转成提示
            raise UpdateError(f"下载更新包失败：{exc}") from exc
        with self._lock:
            self._state["staged"] = staged
            self._state["phase"] = "ready"
            self._state["error"] = ""
            self._save_locked()

    def _set_phase(self, phase: str) -> None:
        with self._lock:
            self._state["phase"] = phase
            self._save_locked()

    def _save_locked(self) -> None:
        self._state["updated_at"] = utc_now()
        save_state(self._state)

    def _status_of(self, state: dict[str, Any]) -> dict[str, Any]:
        """由一份状态快照拼出更新页要的全部字段。"""
        db = self._db_source()
        try:
            leftovers = leftover_dirs()
        except OSError:  # noqa: BLE001 - 列不出来不影响状态
            leftovers = []
        return {
            "version": APP_VERSION,
            "platform": platform_tag(),
            "frozen": config.is_frozen(),
            "auto_check": bool(db.setting("update_auto_check", True)) if db is not None else True,
            "phase": str(state.get("phase") or "idle"),
            "error": str(state.get("error") or ""),
            "last_check_at": state.get("last_check_at") or "",
            "available": self._summary(state.get("available") or None),
            "staged": state.get("staged") or None,
            "last_install": load_last_install(),
            "program_dir": str(config.program_dir()),
            "data_dir": str(config.data_dir()),
            "leftovers": leftovers,
        }

    @staticmethod
    def _summary(package: dict[str, Any] | None) -> dict[str, Any] | None:
        if not package:
            return None
        return {
            "version": str(package.get("version") or ""),
            "platform": str(package.get("platform") or ""),
            "size": int(package.get("size") or 0),
            "sha256": str(package.get("sha256") or ""),
            "notes": str(package.get("notes") or ""),
            "published_at": str(package.get("published_at") or ""),
            "source": str(package.get("source") or "hub"),
        }
