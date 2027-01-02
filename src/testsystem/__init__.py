"""应用入口与启动辅助：配置、PID 文件管理、残留服务进程的端口释放、命令行恢复备份与自检。

直接运行 ``python src/main.py``（或 ``python -m testsystem``）时由 ``main()`` 启动 uvicorn。
考虑到生产工作站常被直接断电/关窗，端口可能被上次异常退出的进程占用：启动前先用健康检查
分辨“上次的服务还活着”与“残留进程”——前者不重复启动，后者确认是本系统的进程后结束它；
无法确认归属时给出明确的手动处理提示并退出，不会误杀其他程序。

命令行：``testsystem``（启动测试终端）；``testsystem --hub``（启动主数据服务端，默认 8100 端口、
hub-data/ 数据目录、testsystem-hub.conf 配置）；``testsystem --cloud``（启动云端汇总服务，默认 8200 端口、
cloud-data/ 数据目录、testsystem-cloud.conf 配置）；``--restore <备份文件>``（恢复数据，服务须已停止；
终端恢复 testsystem.db，``--hub --restore`` 恢复 hub.db）；
``--check``（自检后退出，不启动服务）；``--config <文件>``、``--host``、``--port``、``--data-dir``、
``--log-level`` 临时覆盖配置（优先级见 config.py）。

三种角色是同一个程序、同一套启动流程，差别只在配置文件名、默认端口、默认数据目录、PID 文件名、
健康检查里报的服务名和随包的启动脚本名（见 ``_ROLE_MODES``）。发布包只带终端的启动脚本：Hub / 云端已迁到
NAS 容器部署（packaging/docker/），``--hub`` / ``--cloud`` 仍可手动运行，但 ``launcher`` 为 None、没有随包脚本。

目录布局（打包版）：程序在 ``<发布包目录>/testsystem/``，数据目录（``data/``、``hub-data/``、``cloud-data/``）
与配置文件放在发布包目录下、与程序目录并列——在线更新只换程序目录，数据原地不动。0.15.1 及更早的版本
把它们放在程序目录里面，新版本第一次启动时由 ``_migrate_legacy_layout`` 自动迁出来。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import multiprocessing
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from . import config

_PID_FILE_NAME = "testsystem.pid"
_STILL_ACTIVE = 259  # Windows GetExitCodeProcess 的“仍在运行”退出码
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

#: 三种运行角色的差异项：配置文件名、默认端口、默认数据目录名、PID 文件名、健康检查里的服务名、
#: 随包的启动脚本名（启动失败时提示用；Hub / 云端已迁到 NAS 容器部署、发布包不带其启动脚本，为 None）、
#: 数据库文件名（判断数据目录里有没有数据用）
_ROLE_MODES = {
    "terminal": {
        "flag": None,
        "config": config.CONFIG_FILE_NAME,
        "port": config.DEFAULT_PORT,
        "data_dir": config.DATA_DIR_NAME,
        "pid": "testsystem.pid",
        "service": "testsystem",
        "label": "测试终端",
        "launcher": "启动.bat",
        "db": "testsystem.db",
    },
    "hub": {
        "flag": "--hub",
        "config": config.HUB_CONFIG_FILE_NAME,
        "port": config.HUB_DEFAULT_PORT,
        "data_dir": config.HUB_DATA_DIR_NAME,
        "pid": "testsystem-hub.pid",
        "service": "hub",
        "label": "主数据服务端（Hub）",
        "launcher": None,
        "db": "hub.db",
    },
    "cloud": {
        "flag": "--cloud",
        "config": config.CLOUD_CONFIG_FILE_NAME,
        "port": config.CLOUD_DEFAULT_PORT,
        "data_dir": config.CLOUD_DATA_DIR_NAME,
        "pid": "testsystem-cloud.pid",
        "service": "hub",
        "label": "云端汇总服务（Cloud）",
        "launcher": None,
        "db": "hub.db",
    },
}


def _data_dir() -> Path:
    """数据目录（数据库、PID 文件、固件仓、日志所在）：由 config.data_dir() 统一决定。"""
    return config.data_dir()


def _pid_file() -> Path:
    """PID 文件路径，用于下次启动时识别并清理残留进程。"""
    return _data_dir() / _PID_FILE_NAME


def _read_pid_file() -> int | None:
    """读取上次记录的 PID；文件缺失或内容非法时返回 None。"""
    try:
        return int(_pid_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_pid_file() -> None:
    """写入当前进程 PID；失败（如目录无权限）不影响启动。"""
    try:
        path = _pid_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _remove_pid_file() -> None:
    """服务正常退出时删除 PID 文件，避免下次启动误判残留。"""
    try:
        _pid_file().unlink(missing_ok=True)
    except OSError:
        pass


def _port_available(host: str, port: int) -> bool:
    """探测端口是否可绑定（即可用）。通配地址改用回环地址探测，兼容 IPv4/IPv6。"""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    probe_host = host
    if host in {"0.0.0.0", "::"}:
        probe_host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((probe_host, port))
        except OSError:
            return False
    return True


def _wait_port_free(host: str, port: int, timeout: float = 5.0) -> bool:
    """轮询等待端口释放（进程结束后端口可能短暂处于释放延迟中）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _port_available(host, port):
            return True
        time.sleep(0.1)
    return _port_available(host, port)


def _pid_alive(pid: int) -> bool:
    """跨平台判断进程是否存活：Windows 用 OpenProcess + 退出码，其他系统用信号 0。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _process_image(pid: int) -> str:
    """取进程的可执行文件路径/名称，用于确认占用者是不是 python（防止误杀）。"""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buffer))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return buffer.value
            return ""
        finally:
            kernel32.CloseHandle(handle)
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _parse_netstat_pids(output: str, port: int) -> list[int]:
    """解析 Windows netstat -ano 输出，提取监听指定端口的 TCP 进程 PID。"""
    pids: set[int] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[0].upper().startswith("TCP"):
            continue
        if parts[-2].upper() != "LISTENING" or not parts[-1].isdigit():
            continue
        if parts[1].rsplit(":", 1)[-1] == str(port):
            pids.add(int(parts[-1]))
    return sorted(pids)


def _parse_lsof_pids(output: str) -> list[int]:
    """解析 Linux/macOS 的 lsof -tiTCP:<端口> -sTCP:LISTEN 输出（每行一个 PID）。"""
    return sorted({int(token) for token in output.split() if token.isdigit()})


def _listening_pids(port: int) -> list[int]:
    """列出正在监听指定端口的进程 PID：Windows 用 netstat，其他系统用 lsof（没装 lsof 时返回空列表）。"""
    if os.name == "nt":
        command = ["netstat", "-ano"]
    else:
        command = ["lsof", "-nP", f"-tiTCP:{port}", "-sTCP:LISTEN"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="ignore", timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if os.name == "nt":
        return _parse_netstat_pids(result.stdout, port)
    return _parse_lsof_pids(result.stdout)


def _terminate(pid: int) -> bool:
    """发送 SIGTERM 结束进程并等待其退出（最多 5 秒），返回是否已结束。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


def _probe_host(host: str) -> str:
    """健康检查用的地址：通配地址改用回环地址，IPv6 字面量加方括号。"""
    if host in {"0.0.0.0", "::"}:
        return "[::1]" if ":" in host else "127.0.0.1"
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _probe_running_service(
    host: str, port: int, services: tuple[str, ...] = ("testsystem",), tls: bool = False
) -> bool:
    """端口上是否有一个正常应答健康检查的本系统服务（说明上次的服务还活着，不是残留进程）。

    ``services`` 是健康检查里允许出现的服务名：终端报 ``testsystem``，Hub 与云端都报 ``hub``
    （它们本来就是同一个应用，只是角色不同）。``tls`` 为真时改用 HTTPS 探测——自签证书也要能
    认出来，所以这里不校验证书。
    """
    url = f"{'https' if tls else 'http'}://{_probe_host(host)}:{port}/api/health"
    try:
        context = ssl._create_unverified_context() if tls else None  # noqa: SLF001 - 只认“是不是我们的服务”
        with urllib.request.urlopen(url, timeout=3, context=context) as response:
            payload = json.loads(response.read(4096))
            return response.status == 200 and payload.get("service") in services and payload.get("status") == "ok"
    except (OSError, ValueError):
        return False


def _process_command_line(pid: int) -> str:
    """取进程的命令行（判断是不是本系统的服务进程用）；取不到返回空串。"""
    if pid <= 0:
        return ""
    try:
        if os.name == "nt":
            command = [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
            ]
        else:
            command = ["ps", "-o", "args=", "-p", str(int(pid))]
        result = subprocess.run(command, capture_output=True, text=True, errors="ignore", timeout=15, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return (result.stdout or "").strip()


#: 源码运行时，服务进程命令行里一定带有的标记（python src/main.py / uv run testsystem / uvicorn testsystem.app…）
_SOURCE_MARKERS = ("testsystem", "src/main.py", "src\\main.py")


def _is_our_process(pid: int) -> bool:
    """进程是不是本系统的服务进程。

    打包成 exe 后按文件名认（解包运行的子进程与本程序同名）；源码运行时要求是 python，
    且命令行里带本项目的入口——只凭“是 python”就结束，会误杀占用同一端口的其他 Python 服务。
    """
    image = _process_image(pid)
    name = Path(image).name.lower()
    if getattr(sys, "frozen", False):
        return bool(name) and name == Path(sys.executable).name.lower()
    if "python" not in name:
        return False
    command = _process_command_line(pid).lower()
    return any(marker in command for marker in _SOURCE_MARKERS)


def _process_role(pid: int) -> str | None:
    """从进程命令行/镜像名判断它属于哪个角色；判断不了返回 None。

    三种角色共用同一个打包 exe，光看文件名分不开；命令行里的 ``--hub`` / ``--cloud`` 才是角色标记。
    """
    command = _process_command_line(pid)
    if command:
        tokens = [token.strip('"') for token in command.lower().split()]
        if any(token == "--cloud" or token.endswith(("testsystem-cloud", "testsystem-cloud.exe")) for token in tokens):
            return "cloud"
        if any(token == "--hub" or token.endswith(("testsystem-hub", "testsystem-hub.exe")) for token in tokens):
            return "hub"
        return "terminal"
    image_name = Path(_process_image(pid)).name.lower()
    if image_name.startswith("testsystem-cloud"):
        return "cloud"
    if image_name.startswith("testsystem-hub"):
        return "hub"
    return None


def _release_stale_server(
    host: str,
    port: int,
    services: tuple[str, ...] = ("testsystem",),
    tls: bool = False,
    role: str = "",
) -> None:
    """启动前端口被占用时的处理，分三种情况：

    1. 占用者能正常应答本系统的健康检查——上一次启动的服务还在运行：不重复启动，提示后退出
       （以前会把还在跑的那个直接结束掉，正在执行的测试和老化的通道会跟着中断）；
    2. 占用者能确认是**当前角色**的残留进程（PID 文件记录的，或命令行/文件名对得上且不是另一角色）
       但不响应——上次异常退出留下的，结束它并释放端口；
    3. 无法确认归属（其他程序、其他角色，或结束后端口仍不释放）——不结束任何进程，打印手动处理的
       命令后退出。

    ``services`` / ``tls`` 决定怎么认“还在运行的服务”：每种角色只认自己那个服务名——Hub 的端口上
    如果应答的是终端的健康检查，对 Hub 来说就是“别的角色占着端口”，不能当成自己。``role`` 用来
    区分“另一个角色的进程”：打包版三种角色共用同名 exe，不能只看文件名就结束端口占用者，否则
    Hub 误配到终端端口时会直接把正在跑的终端挤下去。
    """
    if _port_available(host, port):
        return
    if _probe_running_service(host, port, services=services, tls=tls):
        url = f"{'https' if tls else 'http'}://{_probe_host(host)}:{port}"
        print(
            f"服务已经在运行，无需重复启动。请直接在浏览器打开：{url}\n"
            "如需重启，请先关闭原来的服务窗口（或在任务管理器里结束它）再启动。",
            flush=True,
        )
        raise SystemExit(0)
    recorded = _read_pid_file()
    for pid in _listening_pids(port):
        if pid == os.getpid() or not _pid_alive(pid):
            continue
        is_recorded = pid == recorded
        if not is_recorded and not _is_our_process(pid):
            continue
        occupant_role = _process_role(pid)
        if role and occupant_role and occupant_role != role:
            label = str(_ROLE_MODES[occupant_role]["label"])
            print(
                f"错误：端口 {port} 被{label}（PID {pid}）占用，不是当前角色的残留进程，不会结束它。\n"
                f"请先关闭那个服务的窗口，或给当前角色换一个端口（例如 --port {port + 10}）后重试。",
                flush=True,
            )
            raise SystemExit(1)
        if role and not is_recorded and occupant_role is None and getattr(sys, "frozen", False):
            # 打包版同名进程无法确认角色时宁可放弃自动清理，也不能误杀正在运行的另一个角色
            print(
                f"端口 {port} 被同为 {Path(sys.executable).name} 的进程（PID {pid}）占用，无法确认它属于哪个角色，"
                "为免误伤不会自动结束。",
                flush=True,
            )
            continue
        print(f"检测到上次异常退出的服务进程仍占用端口 {port}（PID {pid}），正在结束该进程…", flush=True)
        if _terminate(pid) and _wait_port_free(host, port):
            print(f"端口 {port} 已释放，继续启动。", flush=True)
            return
    if os.name == "nt":
        hint = f"  netstat -ano | findstr :{port}\n  taskkill /PID <进程号> /F"
    else:
        hint = f"  lsof -nP -iTCP:{port} -sTCP:LISTEN\n  kill <进程号>"
    raise SystemExit(
        f"错误：端口 {port} 已被其他程序占用，且无法确认为本系统的残留进程，未自动结束。\n"
        f"请手动检查并释放端口后重试：\n{hint}"
    )


def restore_main(arguments: list[str], role: str = "terminal", settings: Any = None) -> None:
    """命令行恢复备份：``python src/main.py --restore <备份文件> [--data-dir <数据目录>]``。

    终端恢复 testsystem.db、Hub 恢复 hub.db（``--hub --restore``；数据目录按 Hub 的配置解析）。
    """
    parser = argparse.ArgumentParser(prog="testsystem", description="用备份文件恢复 Pilot 生产测试系统的数据。")
    parser.add_argument("--restore", metavar="备份文件", required=True, help="系统设置页下载的、或数据目录 backups/ 下的 zip 文件")
    parser.add_argument("--data-dir", metavar="目录", default="", help="数据目录（默认取 TESTSYSTEM_DATA_DIR，否则按配置文件 / 默认位置）")
    args, _unknown = parser.parse_known_args(arguments)
    if args.data_dir:
        data_dir = Path(args.data_dir)
    elif settings is not None and settings.data_dir:
        data_dir = Path(settings.data_dir)
    elif role == "hub":
        data_dir = config.data_dir_for(config.HUB_DATA_DIR_NAME)
    else:
        data_dir = config.data_dir()
    db_file_name = "hub.db" if role == "hub" else "testsystem.db"
    pid_file_name = "testsystem-hub.pid" if role == "hub" else "testsystem.pid"
    from .backup import BackupError, restore_backup

    try:
        result = restore_backup(args.restore, data_dir, db_file_name=db_file_name, pid_file_name=pid_file_name)
    except BackupError as exc:
        print(f"恢复失败：{exc}", flush=True)
        raise SystemExit(1) from exc
    print(
        f"已从 {result['restored_from']} 恢复数据到 {data_dir}。\n"
        f"恢复前的数据已挪到：{result['previous_data']}\n"
        "现在可以启动服务；恢复后所有账号需要重新登录。",
        flush=True,
    )


def _migrate_legacy_layout(mode: dict[str, object], overrides: dict[str, str]) -> list[str]:
    """打包版启动前把老布局（数据目录、配置文件在程序目录里面）迁到程序目录外面。

    说明在控制台打印一遍（调用方再记进日志）；数据目录这次没挪成时，用 --data-dir 覆盖回老位置，
    服务照常起来（见 ``config.migrate_legacy_layout``）。命令行已经指定了数据目录 / 配置文件的听命令行。
    """
    if overrides.get("data_dir") or overrides.get("config"):
        return []
    notes, fallback = config.migrate_legacy_layout(str(mode["data_dir"]), str(mode["config"]), str(mode["db"]))
    for note in notes:
        print(f"  [提示] {note}", flush=True)
    if fallback is not None:
        overrides["data_dir"] = str(fallback)
    return notes


#: 命令行里可以临时覆盖配置的参数 → load_settings 的键
_OVERRIDE_KEYS = {"--config": "config", "--host": "host", "--port": "port", "--data-dir": "data_dir", "--log-level": "log_level"}


def _parse_overrides(arguments: list[str]) -> tuple[dict[str, str], list[str]]:
    """从命令行里取出 --config / --host / --port / --data-dir / --log-level（支持 --key=value 和 --key value）。

    返回（覆盖项、其余参数）；其余参数原样留下（比如 --check，或打包版子进程带的 --multiprocessing-fork）。
    """
    overrides: dict[str, str] = {}
    remaining: list[str] = []
    index = 0
    while index < len(arguments):
        name, separator, inline = arguments[index].partition("=")
        if name not in _OVERRIDE_KEYS:
            remaining.append(arguments[index])
            index += 1
            continue
        if separator:
            value = inline
        else:
            index += 1
            if index >= len(arguments):
                raise config.ConfigError(f"{name} 后面要跟一个值")
            value = arguments[index]
        overrides[_OVERRIDE_KEYS[name]] = value
        index += 1
    return overrides, remaining


def _role_from_arguments(arguments: list[str]) -> tuple[str, dict[str, object]]:
    """按 --hub / --cloud 决定运行角色；两个都带是配置错误。"""
    flags = [flag for flag in ("--hub", "--cloud") if flag in arguments]
    if len(flags) > 1:
        raise SystemExit("--hub 与 --cloud 不能同时使用：一个进程只能是其中一种角色")
    wanted = flags[0] if flags else None
    for name, mode in _ROLE_MODES.items():
        if mode["flag"] == wanted:
            return name, mode
    raise SystemExit(f"未知的运行参数：{wanted}")  # pragma: no cover - 上面只认表格里的标记


#: 自检时顺带确认能否导入的可选驱动：缺了只提示，不影响使用别的硬件
_OPTIONAL_DRIVERS = (
    ("串口（pyserial）", "serial"),
    ("CAN 总线（python-can）", "can"),
    ("Modbus（pymodbus）", "pymodbus"),
    ("蓝牙 BLE（bleak）", "bleak"),
    ("MQTT（paho-mqtt）", "paho.mqtt.client"),
    ("J-Link（pylink-square）", "pylink"),
    ("ESP32 烧录（esptool）", "esptool"),
    ("SWD 烧录（pyOCD）", "pyocd"),
)


def _data_dir_write_error(data_dir: Path) -> OSError | None:
    """数据目录能不能读写：建目录、写一个探针文件再删掉。能写返回 None，不能写返回那个 OSError。"""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / f".write-check-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return exc
    return None


def check_main(settings: config.Settings) -> int:
    """自检：打印生效的配置，逐项检查前端页面文件、数据目录、数据库、依赖和端口。全部通过返回 0，否则 1。

    部署到新机器后先跑一次 ``testsystem --check``：缺文件、没写权限、少依赖、端口被占这些问题在启动前就能看到。
    """
    import importlib
    import io
    import platform
    import sqlite3

    # PyInstaller 冻结模式忽略 PYTHONUTF8：在英文代码页（cp1252）机器上 stdout 编码仍是 cp1252，
    # 直接 print 中文自检报告会 UnicodeEncodeError。进程内固定 UTF-8 + replace（pytest 捕获对象同样是 TextIOWrapper）。
    for _stream in (sys.stdout, sys.stderr):
        if isinstance(_stream, io.TextIOWrapper):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    problems = 0
    print("Pilot 生产测试系统自检", flush=True)
    for line in config.describe(settings):
        print(f"  {line}", flush=True)
    print(f"  Python {platform.python_version()} / {platform.system()} {platform.machine()}", flush=True)
    print(f"  程序位置：{sys.executable}", flush=True)
    print("检查项目", flush=True)

    def ok(message: str) -> None:
        print(f"  [通过] {message}", flush=True)

    def fail(message: str) -> None:
        nonlocal problems
        problems += 1
        print(f"  [问题] {message}", flush=True)

    def note(message: str) -> None:
        print(f"  [提示] {message}", flush=True)

    index_page = config.static_dir() / "index.html"
    if index_page.is_file():
        ok(f"前端页面文件 {index_page}")
    else:
        fail(f"找不到前端页面文件 {index_page}：源码运行请先构建前端，打包版请重新打包")
    write_error = _data_dir_write_error(settings.data_dir)
    if write_error is None:
        ok(f"数据目录可读写：{settings.data_dir}")
    else:
        fail(f"数据目录不可读写：{settings.data_dir}（{write_error}）")
    database_path = settings.data_dir / "testsystem.db"
    if not database_path.is_file():
        note("数据库尚未创建（服务第一次启动时自动建表）")
    else:
        try:
            with sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True) as connection:
                healthy = connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except sqlite3.Error as exc:
            fail(f"数据库打不开：{database_path}（{exc}）")
        else:
            if healthy:
                ok(f"数据库可以打开：{database_path}")
            else:
                fail(f"数据库完整性检查未通过：{database_path}")
    try:
        importlib.import_module("openpyxl")
    except Exception as exc:  # noqa: BLE001 - 任何导入失败都算缺依赖
        fail(f"缺少 openpyxl，Excel 表格导入不可用：{exc}（安装依赖后重启服务：uv sync，或 pip install openpyxl）")
    else:
        ok("Excel 表格导入（openpyxl）可用")
    for module, label in (("numpy", "numpy 数组计算"), ("cv2", "OpenCV 图像算法（opencv-python-headless）")):
        try:
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - 离线打包版若漏收二进制会在这里暴露
            fail(f"缺少或无法加载 {module}，摄像头算法判定依据不可用：{exc}（{label}；发布包需重新打包内置该库）")
        else:
            ok(f"摄像头算法库可用：{label}（{module}）")
    try:
        from .camera_inspect import load_profile

        for profile_name in ("a1s_cam_1_clear", "a1s_cam_2_stripe", "a1s_cam_3_table_rack",
                             "a1s_cam_4_rack_angle", "a1s_cam_5_scale", "a1s_cam_6_chart"):
            load_profile(profile_name)
    except Exception as exc:  # noqa: BLE001
        fail(f"摄像头算法默认 profile 加载失败：{exc}")
    else:
        ok("摄像头算法 6 个默认 profile 加载正常")
    for label, module in _OPTIONAL_DRIVERS:
        try:
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - 驱动导入失败的原因很多（缺 DLL、缺系统库），原样提示
            note(f"{label}驱动导入失败：{exc}（不用这种硬件可以忽略）")
        else:
            note(f"{label}驱动可用")
    if _port_available(settings.host, settings.port):
        ok(f"端口 {settings.port} 空闲，可以启动服务")
    elif _probe_running_service(settings.host, settings.port, tls=settings.tls):
        note(f"端口 {settings.port} 上是本系统正在运行的服务")
    else:
        fail(f"端口 {settings.port} 已被其他程序占用，启动服务会失败")

    print("自检通过，没有发现问题。" if not problems else f"自检发现 {problems} 项问题，请按上面的提示处理。", flush=True)
    return 1 if problems else 0


def _open_browser_when_ready(server: object, settings: config.Settings) -> None:
    """起一个守护线程：等服务端启动完成后用系统默认浏览器打开控制台首页。

    uvicorn 启动完（端口开始接收请求）才会把 ``server.started`` 置 True，等它而不是猜时间；
    最多等 30 秒，超时（比如启动失败或测试里 mock 掉了 run）就悄悄退出。打开失败（无图形
    会话、没有默认浏览器）只记日志不报错——不能因为浏览器影响服务本身。
    """
    logger = logging.getLogger("testsystem")

    def open_when_ready() -> None:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if getattr(server, "started", False):
                break
            time.sleep(0.2)
        if not getattr(server, "started", False):
            return
        # 监听 0.0.0.0/:: 时本机用 127.0.0.1 访问；否则按配置的地址（比如绑定了局域网 IP）
        host = "127.0.0.1" if settings.host in {"0.0.0.0", "::"} else settings.host
        scheme = "https" if settings.tls else "http"
        url = f"{scheme}://{host}:{settings.port}/"
        try:
            if webbrowser.open(url, new=2):
                logger.info("已打开浏览器：%s", url)
            else:
                logger.warning("没有可用的默认浏览器，请手动访问：%s", url)
        except Exception as exc:  # webbrowser 在无桌面会话下可能抛各种异常，不影响服务
            logger.warning("打开浏览器失败：%s，请手动访问：%s", exc, url)

    threading.Thread(target=open_when_ready, name="browser-opener", daemon=True).start()


def _require_writable_data_dir(settings: config.Settings, mode: dict[str, object]) -> None:
    """启动前确认数据目录可写；不可写就说明原因和处理办法后退出（退出码 1）。

    数据库、固件仓、日志都在数据目录里，没有写权限服务本来就起不来。以前要等到 uvicorn 的
    lifespan 里建表失败才退出：控制台上是一百多行调用栈，真正的原因在最后一行，默认窗口高度下
    根本看不到。最常见的情况是发布包放进了 ``C:\\Program Files``，又没有用管理员身份运行。
    """
    exc = _data_dir_write_error(settings.data_dir)
    if exc is None:
        return
    if os.name == "nt":
        cause = "常见原因：程序放在 C:\\Program Files 这类受保护目录下，又没有用管理员身份运行。"
        launcher = mode["launcher"]
        run_as_admin = (
            f"  2. 右键「{launcher}」选「以管理员身份运行」；" if launcher
            else "  2. 以管理员身份打开命令提示符后再运行本命令（Hub / 云端已改为 NAS 容器部署，发布包不再附带其启动脚本）；"
        )
        options = [
            "  1. 把整个发布包拷到当前登录用户可写的普通目录再启动——推荐，数据目录会跟着一起走"
            "（比如在 C 盘根目录新建 C:\\Pilot\\，或放 C:\\Users\\Public\\ 下面）；",
            run_as_admin,
            "  3. 程序留在原处，启动时加 --data-dir <可写目录>（或改配置文件 [paths] 里的 data_dir）；"
            "新目录是空库，原数据目录里的内容要先拷过去。",
        ]
    else:
        cause = "常见原因：数据目录属于别的用户（比如用 sudo 启动过一次），或者所在介质只读。"
        options = [
            "  1. 把发布包放到运行服务的账号可写的目录（比如 ~/pilot）再启动——推荐，数据目录会跟着一起走；",
            "  2. 程序留在原处，启动时加 --data-dir <可写目录>（或改配置文件 [paths] 里的 data_dir）；"
            "新目录是空库，原数据目录里的内容要先拷过去。",
        ]
    raise SystemExit(
        "\n".join(
            [
                f"数据目录不可写，{mode['label']}无法启动：{settings.data_dir}",
                f"  原因：{exc}",
                f"  {cause}",
                "数据库、固件仓和日志都放在数据目录里，没有写权限服务起不来。处理办法（任选其一）：",
                *options,
            ]
        )
    )


def selector_loop() -> asyncio.AbstractEventLoop:
    """uvicorn 的事件循环工厂（``uvicorn.Config(loop="testsystem:selector_loop")``）：建一个 Selector 循环。

    Windows 默认的 Proactor 循环在 0.0.0.0 上监听时一直挂着一个 AcceptEx；这台机器的网卡地址一变
    （DHCP 换址、Wi-Fi 重连、睡眠唤醒、虚拟网卡增减），这个 accept 会以 WinError 64「指定的网络名不再可用」
    失败，asyncio 随即把监听套接字关掉且不再重开——进程和窗口都还在，但再也接不了新连接，只能重启
    （CPython gh-93821，3.14.11 / 3.15.3 起才修；3.12、3.13 没有）。Selector 循环没有挂着的 accept，
    监听套接字不随网卡变化失效；代价是 select() 同时照看的套接字数有上限（Windows 上一千个左右），
    对终端 / 主服务端这种连接数的 Web 服务绰绰有余。项目里没有用到 Proactor 独有的功能（事件循环子进程、管道）。
    """
    return asyncio.SelectorEventLoop()


def _loop_options() -> dict[str, str]:
    """uvicorn 的事件循环选项：Windows 上用 Selector 循环（见 ``selector_loop``），其他平台不动 uvicorn 的默认。"""
    if sys.platform == "win32":
        return {"loop": "testsystem:selector_loop"}
    return {}


def main(argv: list[str] | None = None) -> None:
    """服务入口：读配置 → 释放残留端口占用 → 记录 PID → 启动 uvicorn → 退出时清理 PID 文件。

    监听地址、端口、数据目录、日志级别由“命令行 > 环境变量 > 配置文件 > 默认值”决定（见 config.py）。
    带 ``--restore <备份文件>`` 时不启动服务，而是用备份恢复数据（服务须已停止）；
    带 ``--check`` 时做自检后退出，不启动服务；带 ``--hub`` / ``--cloud`` 时以主数据服务端 /
    云端汇总服务的角色启动（各自的配置文件、数据目录、默认端口）。终端角色默认在服务就绪后
    自动用系统默认浏览器打开控制台首页（终端机点开即用），带 ``--no-browser`` 关闭该行为。
    """
    # 打包成可执行程序后，老化通道的子进程会带着 --multiprocessing-fork 参数重新启动本程序，
    # 必须先交给 freeze_support 处理，否则每个子进程都会再启动一个服务；源码运行时这一行什么都不做
    multiprocessing.freeze_support()
    arguments = list(sys.argv[1:] if argv is None else argv)
    role, mode = _role_from_arguments(arguments)
    # --no-browser / 环境变量 TESTSYSTEM_NO_BROWSER=1：启动后不自动打开浏览器（服务部署、自动化跑批场景）；
    # 终端角色默认打开
    open_browser = "--no-browser" not in arguments and os.environ.get("TESTSYSTEM_NO_BROWSER", "") != "1"
    arguments = [argument for argument in arguments if argument not in ("--hub", "--cloud", "--no-browser")]
    # 各角色即使误用同一个数据目录，也不会互相覆盖 PID 文件；
    # 每次启动都按角色重设，避免同一进程里先后以不同角色启动时沿用上一次的名字。
    # 退出时还原上一次的名字：同一进程先后跑过 hub/terminal（测试、工具脚本）时，
    # 角色切换不能把 PID 文件名漏给后面的调用，否则 _read_pid_file 会找错文件
    global _PID_FILE_NAME
    previous_pid_name = _PID_FILE_NAME
    _PID_FILE_NAME = str(mode["pid"])
    if "--restore" in arguments:
        if role == "cloud":
            _PID_FILE_NAME = previous_pid_name
            raise SystemExit("云端汇总服务不支持 --restore：数据目录是中心库 + 每个站点一份数据，请按站点手工恢复")
        try:
            overrides, _rest = _parse_overrides(arguments)
            _migrate_legacy_layout(mode, overrides)
            if role == "terminal":
                settings = config.load_settings(overrides)
            else:
                settings = config.load_settings(
                    overrides,
                    config_name=str(mode["config"]),
                    default_port=int(mode["port"]),  # type: ignore[arg-type]
                    default_data_dir_value=config.data_dir_for(str(mode["data_dir"])),
                    default_login_hints=False,
                )
        except config.ConfigError as exc:
            _PID_FILE_NAME = previous_pid_name
            raise SystemExit(f"配置错误：{exc}") from exc
        restore_main(arguments, role=role, settings=settings)
        _PID_FILE_NAME = previous_pid_name
        return
    try:
        overrides, arguments = _parse_overrides(arguments)
        # 打包版首次启动：老布局（数据目录、配置文件在程序目录里面）迁到程序目录外面
        layout_notes = _migrate_legacy_layout(mode, overrides)
        if role == "terminal":
            settings = config.load_settings(overrides)
        else:
            settings = config.load_settings(
                overrides,
                config_name=str(mode["config"]),
                default_port=int(mode["port"]),  # type: ignore[arg-type]
                default_data_dir_value=config.data_dir_for(str(mode["data_dir"])),
                # 云端对公网开放：登录页的初始账号提示默认关闭（配置文件里显式写 true 才开）
                default_login_hints=False,
            )
    except config.ConfigError as exc:
        raise SystemExit(f"配置错误：{exc}") from exc
    if "--check" in arguments:
        if role == "terminal":
            raise SystemExit(check_main(settings))
        from .hub import check_main as hub_check_main

        raise SystemExit(hub_check_main(settings, role))

    import uvicorn

    from . import server_runtime

    # 先登记配置再导入应用：数据库、固件仓在导入时就要确定数据目录（含命令行 --data-dir 的覆盖）
    config.set_active_settings(settings)
    log_file = None
    try:
        # 数据目录不可写就到此为止：先说清楚原因和处理办法，不进 lifespan 里打一屏调用栈
        _require_writable_data_dir(settings, mode)
        log_file = config.configure_logging(settings)
        if role == "cloud":
            from .hub.app import cloud_app as app
        elif role == "hub":
            from .hub.app import app
        else:
            from .app import app

        logger = logging.getLogger("testsystem")
        logger.info("运行模式：%s", mode["label"])
        for line in config.describe(settings):
            logger.info(line)
        for note in layout_notes:
            logger.warning(note)
        if log_file is None:
            logger.warning("日志文件不可用，本次运行只输出到控制台")
        if role == "cloud":
            from .hub import cloud_security_warnings

            for warning in cloud_security_warnings(settings):
                logger.warning("云端安全提醒：%s", warning)
        _release_stale_server(settings.host, settings.port, services=(str(mode["service"]),), tls=settings.tls, role=role)
        _write_pid_file()
        tls_options: dict[str, str] = {}
        if settings.tls:
            tls_options = {"ssl_certfile": str(settings.ssl_certfile), "ssl_keyfile": str(settings.ssl_keyfile)}
        try:
            # log_config=None：uvicorn 不再自建日志处理器，访问日志和错误日志跟着进同一个文件
            server_config = uvicorn.Config(
                app,
                host=settings.host,
                port=settings.port,
                timeout_graceful_shutdown=3,
                log_config=None,
                **tls_options,
                **_loop_options(),
            )
            server = uvicorn.Server(server_config)
            # 登记运行中的 server：在线更新安装完要先回响应、再由 server_runtime.request_shutdown()
            # 优雅停机，进程退出后外部更新脚本接管换目录与重启
            server_runtime.set_server(server)
            # 终端角色默认在服务就绪后用系统默认浏览器打开控制台首页（--no-browser 关掉；
            # hub/cloud 是部署在服务器上的服务，不替管理员弹浏览器）
            if open_browser and role == "terminal":
                _open_browser_when_ready(server, settings)
            server.run()
        finally:
            _remove_pid_file()
    finally:
        _PID_FILE_NAME = previous_pid_name
        config.reset_logging()
        config.reset_active_settings()


__all__ = ["main"]
