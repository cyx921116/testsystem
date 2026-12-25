"""在线更新（自更新核心，三种角色共用）：检查新版本 → 自动下载校验 → 管理员一键安装重启。

更新包就是 CI 发布的整包（``testsystem-<版本>-<平台>.zip`` / ``.tar.gz``）。hub 控制台把它
上传或从 GitHub Releases 拉进仓库后，终端通过设备接口轮询 ``GET /api/v1/update/latest``
发现新版本，自动下载到 ``data/updates/`` 并核对 sha256 与大小，随后解包到程序根目录旁的
``update-<版本>/`` 暂存（解包时跳过包里的 ``data/`` 与 ``testsystem.conf``——包里就算带了
注入的数据也绝不能盖掉现网数据）。

「安装」只发生在打包版（PyInstaller）：生成一个更新脚本用分离进程拉起 → 本进程优雅停机
退出 → 脚本等进程退出后换目录（保留 ``data/`` 与 ``testsystem.conf``）→ 用原命令行参数重新
拉起新版本 → 轮询健康检查确认版本已切换；新版本起不来就把旧目录换回去回滚。源码运行不支持
安装（开发机请用 git pull 更新代码）。

分发特意不走主数据 changes 流：更新包动辄几百 MB，没必要让它跟着中继到云端；终端按自己的
节奏轮询，hub 不在线时最多晚一个检查周期发现。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable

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

_STATE_FILE = "state.json"
_PENDING_FILE = "pending.json"
_LAST_INSTALL_FILE = "last-install.json"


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


# ---------- 目录与状态文件（data/updates/ 下） ----------


def updates_dir() -> Path:
    """下载与安装记录所在目录：数据目录下的 ``updates/``。"""
    return config.data_dir() / "updates"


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


# ---------- 解包（发布包 → 暂存目录） ----------


def _entry_relative(name: str, release_root: str) -> str:
    """压缩包条目在发布根目录下的相对路径；越界（zip slip）或不在发布根下就报错。

    条目就是发布根目录本身（tar 的目录成员没有尾斜杠）时返回空串，调用方跳过。
    """
    value = str(name).replace("\\", "/").rstrip("/")
    if value.startswith("/") or ":" in value.split("/", 1)[0] or ".." in value.split("/"):
        raise UpdateError(f"压缩包里有不安全的路径条目：{name!r}，拒绝解包")
    if value == release_root:
        return ""
    prefix = f"{release_root}/"
    if not value.startswith(prefix):
        raise UpdateError(f"压缩包内容与文件名不符（应有 {release_root}/ 前缀）：{name!r}")
    return value[len(prefix):]


def _skip_entry(relative: str) -> bool:
    """这个条目要不要跳过：包里的现网数据（``data/``）与配置文件（``testsystem.conf``）。"""
    if relative == "testsystem/testsystem.conf":
        return True
    return relative == "testsystem/data" or relative.startswith("testsystem/data/")


def stage_package(archive: Path) -> dict[str, Any]:
    """把更新包解包到程序根目录旁的 ``update-<版本>/`` 暂存，返回暂存信息。

    解出的目录结构就是发布包的原样：``update-<版本>/testsystem-<版本>-<平台>/``（里面
    ``testsystem/`` 是新程序目录，旁边是启动脚本与说明文档）。同名暂存目录先清空重建；
    顺带清掉别的版本留下的旧暂存目录。
    """
    parsed = parse_package_name(archive.name)
    if parsed is None:
        raise UpdateError(f"更新包文件名不符合规则：{archive.name}（应为 testsystem-<版本>-<平台>.zip）")
    version, release_root = parsed["version"], f"testsystem-{parsed['version']}-{parsed['platform']}"
    if parsed["platform"] != platform_tag():
        raise UpdateError(f"更新包平台是 {parsed['platform']}，本机是 {platform_tag()}，不能安装")
    staging_root = config.program_dir() / f"update-{version}"
    shutil.rmtree(staging_root, ignore_errors=True)
    staging_root.mkdir(parents=True, exist_ok=True)
    try:
        if parsed["suffix"] == "zip":
            with zipfile.ZipFile(archive) as bundle:
                for info in bundle.infolist():
                    relative = _entry_relative(info.filename, release_root)
                    if not relative or _skip_entry(relative):
                        continue
                    target = staging_root / release_root / relative
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(info) as source, open(target, "wb") as output:
                        shutil.copyfileobj(source, output)
        else:
            with tarfile.open(archive, "r:*") as bundle:
                for member in bundle:
                    relative = _entry_relative(member.name, release_root)
                    if not relative or _skip_entry(relative):
                        continue
                    target = staging_root / release_root / relative
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if not member.isreg():
                        raise UpdateError(f"压缩包里有链接等特殊成员（{member.name!r}），拒绝解包")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = bundle.extractfile(member)
                    if source is None:  # pragma: no cover - isreg() 为真时不会发生
                        raise UpdateError(f"压缩包成员读不出来：{member.name!r}")
                    with source, open(target, "wb") as output:
                        shutil.copyfileobj(source, output)
    except UpdateError:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise UpdateError(f"更新包解包失败：{exc}") from exc
    release_dir = staging_root / release_root
    if not (release_dir / "testsystem").is_dir():
        shutil.rmtree(staging_root, ignore_errors=True)
        raise UpdateError(f"更新包里没有 {release_root}/testsystem/，不像本项目的发布包")
    _cleanup_stale_staging(staging_root)
    return {
        "version": version,
        "platform": parsed["platform"],
        "filename": parsed["filename"],
        "archive": str(archive),
        "dir": str(staging_root),
        "release": release_root,
        "staged_at": utc_now(),
    }


def _cleanup_stale_staging(keep: Path) -> None:
    """清掉其他版本留下的旧暂存目录（``update-*``）。"""
    try:
        for path in config.program_dir().glob("update-*"):
            if path != keep:
                shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


# ---------- 安装（生成更新脚本 → 分离启动 → 优雅停机） ----------


def _inside(base: Path, path: Path) -> bool:
    """path 是否在 base 目录里面（决定换目录时哪些东西要从旧目录挪回新目录）。"""
    try:
        path.resolve().relative_to(base.resolve())
    except (ValueError, OSError):
        return False
    return True


def _preserved_paths() -> list[tuple[Path, str]]:
    """换目录时要从旧程序目录挪回新程序目录的东西：数据目录、配置文件（在程序目录里面的才挪）。

    打包版默认布局里两者都在 ``testsystem/`` 里；Linux 走 install.sh 部署时数据在
    /var/lib/testsystem、配置在 /etc/testsystem/，都在程序目录外，不需要挪。
    """
    program_dir = config.program_dir()
    items: list[tuple[Path, str]] = []
    if _inside(program_dir, config.data_dir()):
        items.append((config.data_dir(), config.data_dir().name))
    conf = config.config_file_path()
    if conf is not None and _inside(program_dir, conf):
        items.append((conf, conf.name))
    return items


def _args_string(arguments: list[str]) -> str:
    """重启命令里的参数串：逐个加双引号（命令行里出现引号的概率可以忽略）。"""
    return " ".join(f'"{argument}"' for argument in arguments)


def _restart_command_lines(program_dir: Path, exe_name: str, arguments: list[str]) -> tuple[str, str, str, str]:
    """三种环境下的重启命令：(Windows, Linux-systemd, Linux-直启) 的脚本行 + 传给脚本的参数串。"""
    args = _args_string(arguments)
    exe = program_dir / exe_name
    if os.name == "nt":
        start = f'start "Pilot 生产测试系统" "{exe}" {args}'.rstrip()
        return start, "", "", args
    unit_lines = (
        'if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] '
        '&& systemctl list-unit-files 2>/dev/null | grep -q "^testsystem\\.service"; then\n'
        '  systemctl restart testsystem\n'
        "else\n"
        f'  cd "{program_dir}"\n'
        f'  nohup "{exe}" {args} >> /dev/null 2>&1 &\n'
        "fi"
    )
    return "", unit_lines, f'nohup "{exe}" {args} >> /dev/null 2>&1 &', args


def build_install_script(
    staged: dict[str, Any],
    *,
    pid: int,
    host: str,
    port: int,
    tls: bool,
    arguments: list[str],
) -> str:
    """生成更新脚本：等旧进程退出 → 换目录（保留数据与配置）→ 重启 → 健康检查 → 失败回滚。

    Windows 生成 .cmd（GBK 编码写入，含中文标题/注释）；Linux 生成 bash 脚本。脚本只写
    ASCII 的失败标记文件（``data/updates/last-install.json``），避免编码问题；成功标记由
    新版本进程启动对账（``settle_pending_update``）写。
    """
    staging_dir = Path(staged["dir"])
    release_root = str(staged["release"])
    program_dir = config.program_dir()
    health_scheme = "https" if tls else "http"
    health_probe = host if host not in {"0.0.0.0", "::"} else "127.0.0.1"
    preserve = _preserved_paths()
    exe_name = "testsystem.exe" if os.name == "nt" else "testsystem"

    if os.name == "nt":
        return _build_windows_script(
            staging_dir, release_root, program_dir, exe_name, preserve,
            staged["version"], pid, health_scheme, health_probe, port, arguments,
        )
    return _build_posix_script(
        staging_dir, release_root, program_dir, exe_name, preserve,
        staged["version"], pid, health_scheme, health_probe, port, arguments,
    )


def _marker_line(status: str, target: str, reason: str) -> str:
    payload = json.dumps({"status": status, "target": target, "reason": reason})
    return payload.replace('"', '\\"')


def _build_windows_script(  # noqa: PLR0913 - 脚本模板需要的参数就是这么多
    staging_dir: Path,
    release_root: str,
    program_dir: Path,
    exe_name: str,
    preserve: list[tuple[Path, str]],
    target: str,
    pid: int,
    scheme: str,
    probe_host: str,
    port: int,
    arguments: list[str],
) -> str:
    updates = updates_dir()
    pending = updates / _PENDING_FILE
    marker = updates / _LAST_INSTALL_FILE
    start, _, _, _ = _restart_command_lines(program_dir, exe_name, arguments)
    curl = f'curl -s -k --max-time 5 "{scheme}://{probe_host}:{port}/api/health"'
    # findstr 的正则里用两个点匹配 JSON 的引号（cmd 里 find 的引号没法转义）："version":"0.9.1"
    health_probe_line = f'{curl} 2>nul | findstr /R "version..%TARGET%" >nul'
    lines = [
        "@echo off",
        "rem Pilot 生产测试系统在线更新脚本（由更新功能生成，勿手工改动）",
        "setlocal EnableExtensions",
        f'set "ROOT={program_dir.parent}"',
        f'set "PROGRAM={program_dir.name}"',
        f'set "STAGING={staging_dir}"',
        f'set "RELEASE={release_root}"',
        f'set "OLD_PID={pid}"',
        f'set "TARGET={target}"',
        f'set "UPDATES={updates}"',
        f'set "PENDING={pending}"',
        f'set "MARKER={marker}"',
        'set "FAILED="',
        "",
        "rem 1) 等旧服务进程退出（最多 90 秒）",
        "set /a WAITED=0",
        ":wait_exit",
        f'tasklist /NH /FI "PID eq %OLD_PID%" 2>nul | find "%OLD_PID%" >nul',
        "if errorlevel 1 goto exited",
        f"if %WAITED% GEQ {WAIT_EXIT_TIMEOUT_S} goto wait_timeout",
        "ping -n 2 127.0.0.1 >nul",
        "set /a WAITED+=1",
        "goto wait_exit",
        ":wait_timeout",
        'set "FAILED=old-process-still-running"',
        "goto write_failed",
        "",
        "rem 2) 换目录：旧程序目录改名保留，新程序目录顶上",
        ":exited",
        'if exist "%ROOT%\\%PROGRAM%.old" rmdir /s /q "%ROOT%\\%PROGRAM%.old"',
        'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.old"',
        "if errorlevel 1 (set \"FAILED=swap-failed\" & goto write_failed)",
        'move "%STAGING%\\%RELEASE%\\%PROGRAM%" "%ROOT%\\%PROGRAM%" >nul',
        "if errorlevel 1 (set \"FAILED=swap-failed\" & goto swap_rollback)",
        "rem 3) 根目录的启动脚本与说明文档换成新版（这些文件不在运行中，不会被锁）",
        'xcopy /y /q /i "%STAGING%\\%RELEASE%\\*.*" "%ROOT%\\" >nul',
        "rem 4) 先清掉新目录里可能存在的同名数据（正常解包不会带上，防御万一），",
        "rem    再把现网数据与配置从旧目录挪回新目录",
    ]
    lines.append('if exist "%ROOT%\\%PROGRAM%\\data" rmdir /s /q "%ROOT%\\%PROGRAM%\\data"')
    lines.append('if exist "%ROOT%\\%PROGRAM%\\testsystem.conf" del /q "%ROOT%\\%PROGRAM%\\testsystem.conf"')
    for source, name in preserve:
        lines.append(f'if exist "%ROOT%\\%PROGRAM%.old\\{name}" move /y "%ROOT%\\%PROGRAM%.old\\{name}" "%ROOT%\\%PROGRAM%\\{name}" >nul')
    lines += [
        'rmdir /s /q "%STAGING%"',
        "",
        "rem 5) 重启新版本",
        start,
        "",
        "rem 6) 轮询健康检查，确认版本切到目标（成功时保留 pending.json：新版本启动对账后记成功）",
        "set /a TRIES=0",
        ":health",
        "ping -n 3 127.0.0.1 >nul",
        health_probe_line,
        "if not errorlevel 1 goto done",
        "set /a TRIES+=1",
        f"if %TRIES% LSS {HEALTH_TRIES} goto health",
        "",
        "rem 7) 超时：新进程还在监听就不能乱动（可能有别的会话在用），记下来让管理员处理",
        f"{curl} --max-time 3 >nul 2>nul",
        "if errorlevel 1 goto rollback",
        'set "FAILED=health-check-wrong-version"',
        "goto write_failed",
        "",
        "rem 8) 新版本没起来：把旧目录换回去，重启旧版本",
        ":rollback",
        'rmdir /s /q "%ROOT%\\%PROGRAM%"',
        'ren "%ROOT%\\%PROGRAM%.old" "%PROGRAM%"',
        start,
        'set "FAILED=health-check-failed-rolled-back"',
        "goto write_failed",
        "",
        "rem 回滚时换目录本身失败：旧目录还在原位，原样重启它",
        ":swap_rollback",
        'if exist "%ROOT%\\%PROGRAM%.old" rmdir /s /q "%ROOT%\\%PROGRAM%.old"',
        start,
        'set "FAILED=swap-failed-rolled-back"',
        "goto write_failed",
        "",
        ":done",
        "exit /b 0",
        "",
        ":write_failed",
        f'echo {{\\"status\\":\\"failed\\",\\"reason\\":\\"%FAILED%\\",\\"target\\":\\"%TARGET%\\"}}>"%MARKER%"',
        f'del "%PENDING%" >nul 2>nul',
        "exit /b 1",
        "",
    ]
    return "\r\n".join(lines)


def _build_posix_script(  # noqa: PLR0913 - 同上
    staging_dir: Path,
    release_root: str,
    program_dir: Path,
    exe_name: str,
    preserve: list[tuple[Path, str]],
    target: str,
    pid: int,
    scheme: str,
    probe_host: str,
    port: int,
    arguments: list[str],
) -> str:
    updates = updates_dir()
    pending = updates / _PENDING_FILE
    marker = updates / _LAST_INSTALL_FILE
    _, unit_lines, _, _ = _restart_command_lines(program_dir, exe_name, arguments)
    preserve_lines = "\n".join(
        f'[ -e "$ROOT/$PROGRAM.old/{name}" ] && mv "$ROOT/$PROGRAM.old/{name}" "$ROOT/$PROGRAM/{name}"'
        for source, name in preserve
    )
    curl = f'curl -s -k --max-time 5 "{scheme}://{probe_host}:{port}/api/health"'
    return f"""#!/usr/bin/env bash
# Pilot 生产测试系统在线更新脚本（由更新功能生成，勿手工改动）
set -u
ROOT="{program_dir.parent}"
PROGRAM="{program_dir.name}"
STAGING="{staging_dir}"
RELEASE="{release_root}"
OLD_PID={pid}
TARGET="{target}"
UPDATES="{updates}"
PENDING="{pending}"
MARKER="{marker}"
FAILED=""

# 1) 等旧服务进程退出（最多 {WAIT_EXIT_TIMEOUT_S} 秒）
WAITED=0
while kill -0 "$OLD_PID" 2>/dev/null; do
  if [ "$WAITED" -ge {WAIT_EXIT_TIMEOUT_S} ]; then
    FAILED="old-process-still-running"
    break
  fi
  sleep 1
  WAITED=$((WAITED + 1))
done
if [ "$FAILED" = "old-process-still-running" ]; then
  printf '%s\\n' "{_marker_line('failed', target, 'old-process-still-running')}" > "$MARKER" 2>/dev/null || true
  rm -f "$PENDING" 2>/dev/null || true
  exit 1
fi

# 2) 换目录：旧程序目录改名保留，新程序目录顶上
rm -rf "$ROOT/$PROGRAM.old"
if ! mv "$ROOT/$PROGRAM" "$ROOT/$PROGRAM.old"; then
  printf '%s\\n' "{_marker_line('failed', target, 'swap-failed')}" > "$MARKER" 2>/dev/null || true
  rm -f "$PENDING" 2>/dev/null || true
  exit 1
fi
if ! mv "$STAGING/$RELEASE/$PROGRAM" "$ROOT/$PROGRAM"; then
  rm -rf "$ROOT/$PROGRAM.old"
  printf '%s\\n' "{_marker_line('failed', target, 'swap-failed-rolled-back')}" > "$MARKER" 2>/dev/null || true
  rm -f "$PENDING" 2>/dev/null || true
  exit 1
fi
# 3) 根目录的启动脚本与说明文档换成新版（这些文件不在运行中，不会被锁）
find "$STAGING/$RELEASE" -maxdepth 1 -type f -exec cp -f {{}} "$ROOT/" \\; 2>/dev/null || true
# 4) 先清掉新目录里可能存在的同名数据（正常解包不会带上，防御万一），再把现网数据与配置挪回来
rm -rf "$ROOT/$PROGRAM/data" 2>/dev/null || true
rm -f "$ROOT/$PROGRAM/testsystem.conf" 2>/dev/null || true
{preserve_lines}
rm -rf "$STAGING"

# 5) 重启新版本
{unit_lines}

# 6) 轮询健康检查，确认版本切到目标（成功时保留 pending.json：新版本启动对账后记成功）
TRIES=0
while [ "$TRIES" -lt {HEALTH_TRIES} ]; do
  sleep {HEALTH_INTERVAL_S}
  if {curl} 2>/dev/null | grep -q "version..$TARGET"; then
    exit 0
  fi
  TRIES=$((TRIES + 1))
done

# 7) 超时：新进程还在监听就不能乱动（可能有别的会话在用），记下来让管理员处理
if {curl} --max-time 3 >/dev/null 2>&1; then
  printf '%s\\n' "{_marker_line('failed', target, 'health-check-wrong-version')}" > "$MARKER" 2>/dev/null || true
  rm -f "$PENDING" 2>/dev/null || true
  exit 1
fi

# 8) 新版本没起来：把旧目录换回去，重启旧版本
rm -rf "$ROOT/$PROGRAM"
mv "$ROOT/$PROGRAM.old" "$ROOT/$PROGRAM"
{unit_lines}
printf '%s\\n' "{_marker_line('failed', target, 'health-check-failed-rolled-back')}" > "$MARKER" 2>/dev/null || true
rm -f "$PENDING" 2>/dev/null || true
exit 1
"""


def install_update(staged: dict[str, Any], *, busy_reason: str | None = None) -> dict[str, Any]:
    """用暂存好的更新包安装：生成脚本、分离进程拉起、延迟优雅停机。成功返回提示信息。

    前置条件都在这里拦：源码运行不支持、有任务在执行（``busy_reason`` 非空）、暂存目录丢失、
    平台不符或版本不比当前新。脚本拉起后本进程晚 1 秒优雅停机（响应先发回页面）。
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
    if not (staging_dir / str(staged.get("release") or "") / "testsystem").is_dir():
        raise UpdateError("暂存的更新文件丢失（可能被手工清理），请重新检查更新后再安装")
    if Path("/.dockerenv").is_file() and os.name != "nt":
        raise UpdateError("容器里运行不支持自更新：请拉取新版镜像重建容器")

    settings = config.active_settings()
    arguments = sys.argv[1:]
    script_name = "install-update.cmd" if os.name == "nt" else "install-update.sh"
    script_path = updates_dir() / script_name
    text = build_install_script(
        staged, pid=os.getpid(), host=settings.host if settings else "127.0.0.1",
        port=int(settings.port) if settings else 8000, tls=bool(settings.tls) if settings else False,
        arguments=arguments,
    )
    try:
        updates_dir().mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            script_path.write_text(text, encoding="gbk", newline="\r\n")
        else:
            script_path.write_text(text, encoding="utf-8", newline="\n")
            script_path.chmod(0o755)
    except OSError as exc:
        raise UpdateError(f"写更新脚本失败（{script_path}）：{exc}") from exc
    _write_json(updates_dir() / _PENDING_FILE, {"target": version, "started_at": utc_now()})

    if os.name == "nt":
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(script_path)]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs: dict[str, Any] = {"creationflags": flags}
    else:
        command = ["bash", str(script_path)]
        kwargs = {"start_new_session": True}
    try:
        subprocess.Popen(  # noqa: S603 - 命令与脚本都是我们自己生成的
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, **kwargs,
        )
    except OSError as exc:
        (updates_dir() / _PENDING_FILE).unlink(missing_ok=True)
        raise UpdateError(f"启动更新脚本失败：{exc}") from exc

    logger.info("更新脚本已启动（%s），本服务将在 1 秒后优雅停机并切换到 v%s", script_path, version)
    threading.Timer(1.0, _delayed_shutdown).start()
    return {
        "message": f"正在安装 v{version}：服务将自动重启，页面稍后会自动恢复",
        "target_version": version,
    }


def _delayed_shutdown() -> None:
    """安装响应发出后的延迟停机：走 uvicorn 优雅停机（lifespan 收尾老化与同步线程）。"""
    if not server_runtime.request_shutdown():
        logger.error("更新已触发但没有登记运行中的 server，无法优雅停机；请手工重启服务完成更新")


# ---------- 终端的后台检查线程（hub / 云端自更新不需要它，走控制台接口） ----------


class UpdateManager:
    """后台线程：按周期向 hub 询问新版本，发现后自动下载并解包就绪；安装由管理员在页面触发。

    hub / 云端角色不启动这个线程（它们的更新源是自己的仓库与控制台），只有终端用它；
    ``db_source`` 与其他管理器一样传 lambda，测试里可以整体换库。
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
            if staged and not Path(str(staged.get("dir") or ""), str(staged.get("release") or ""), "testsystem").is_dir():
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
        """更新页状态：当前版本、可用版本、暂存进度、最近一次安装结果。"""
        db = self._db_source()
        with self._lock:
            state = dict(self._state)
        available = state.get("available") or None
        staged = state.get("staged") or None
        return {
            "version": APP_VERSION,
            "platform": platform_tag(),
            "frozen": config.is_frozen(),
            "auto_check": bool(db.setting("update_auto_check", True)) if db is not None else True,
            "phase": str(state.get("phase") or "idle"),
            "error": str(state.get("error") or ""),
            "last_check_at": state.get("last_check_at") or "",
            "available": self._summary(available),
            "staged": staged,
            "last_install": load_last_install(),
        }

    def check_now(self) -> dict[str, Any]:
        """立即检查一次（页面「检查更新」按钮）：同步做完询问，发现新版本后唤醒后台下载。"""
        try:
            summary = self._tick()
        except Exception as exc:
            if isinstance(exc, UpdateError):
                raise
            raise UpdateError(f"检查更新失败：{exc}") from exc
        return summary

    def install_now(self, *, busy_reason: str | None = None) -> dict[str, Any]:
        """安装已就绪的更新包（页面「安装并重启」按钮）。"""
        with self._lock:
            staged = self._state.get("staged")
        if not staged:
            raise UpdateError("还没有就绪的更新包：请先「检查更新」，等它自动下载解包完成")
        result = install_update(dict(staged), busy_reason=busy_reason)
        with self._lock:
            self._state["phase"] = "installing"
            save_state(self._state)
        return result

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
        """一轮检查：问 hub 有没有新版本；有就（继续）下载解包就绪。"""
        from .hubsync.client import HubError

        client = self._client_source()
        if client is None:
            raise UpdateError("尚未接入主服务端，无法检查更新（请先在「数据同步」页配置并启用）")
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
        }
