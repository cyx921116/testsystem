"""运行配置：配置文件（testsystem.conf，TOML）、环境变量、命令行参数，按“命令行 > 环境变量 > 配置文件 > 默认值”合并。

源码运行时通常没有配置文件，行为和以前一样（TESTSYSTEM_* 环境变量仍然有效）；部署包里附带 testsystem.conf，
把监听地址、端口、数据目录、日志级别写在那里，改完重启服务即可。

数据目录的解析也收敛在这里：数据库、固件仓、PID 文件、日志都通过 data_dir() 取（环境变量 > 配置文件 > 默认值）。
打包版默认用程序所在目录下的 data/，不再跟着启动时的工作目录走；源码运行仍是 <工作目录>/data。
"""
from __future__ import annotations

import logging
import os
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .version import APP_VERSION

CONFIG_FILE_NAME = "testsystem.conf"
ENV_CONFIG = "TESTSYSTEM_CONFIG"
ENV_DATA_DIR = "TESTSYSTEM_DATA_DIR"
ENV_HOST = "TESTSYSTEM_HOST"
ENV_PORT = "TESTSYSTEM_PORT"
ENV_SECURE_COOKIE = "TESTSYSTEM_SECURE_COOKIE"
ENV_LOGIN_HINTS = "TESTSYSTEM_LOGIN_HINTS"
LOG_LEVELS = ("debug", "info", "warning", "error")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_LOG_LEVEL = "info"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "testsystem.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5


class ConfigError(ValueError):
    """配置文件或参数写错了：消息里带文件路径和键名，启动器打印后退出。"""


@dataclass(frozen=True)
class Settings:
    """生效的运行配置（已按优先级合并）；config_path 为 None 表示没有使用配置文件。"""

    host: str
    port: int
    data_dir: Path
    secure_cookie: bool
    login_hints: bool
    log_level: str
    config_path: Path | None

    @property
    def log_dir(self) -> Path:
        """日志文件所在目录（数据目录下的 logs/）。"""
        return self.data_dir / LOG_DIR_NAME


@dataclass(frozen=True)
class FileSettings:
    """配置文件里写了的项；没写的保持 None，由下一级（默认值）补。"""

    path: Path | None
    host: str | None = None
    port: int | None = None
    data_dir: Path | None = None
    secure_cookie: bool | None = None
    login_hints: bool | None = None
    log_level: str | None = None


def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def is_frozen() -> bool:
    """是不是 PyInstaller 打包后的可执行程序。"""
    return bool(getattr(sys, "frozen", False))


def program_dir() -> Path:
    """程序所在目录：打包版是可执行文件所在目录，源码运行是当前工作目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def default_data_dir() -> Path:
    """没有显式指定时的数据目录：打包版在程序所在目录的 data/，源码运行是 <工作目录>/data。"""
    return program_dir() / "data"


def static_dir() -> Path:
    """前端构建产物的目录：打包版在解包目录下的 testsystem/static，源码运行是包内的 static/。"""
    if is_frozen():
        return Path(sys._MEIPASS) / "testsystem" / "static"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "static"


def vendor_dir(name: str) -> Path:
    """随程序分发的第三方工具目录：打包版在程序目录 vendor/<name>/（构建脚本从仓库
    vendor/ 原样拷贝），源码运行是仓库根 vendor/<name>/。目前有 forge_writer（峰岹
    ForgeWriter）、flash_magic（NXP LPC）和 cc_tool（TI SmartRF，CC2530），
    Windows 发布包都携带。"""
    if is_frozen():
        return program_dir() / "vendor" / name
    return Path(__file__).resolve().parents[2] / "vendor" / name


def config_file_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """配置文件的位置：TESTSYSTEM_CONFIG 指定的文件（必须存在）；否则程序所在目录下的 testsystem.conf；都没有返回 None。"""
    environ = _environ(environ)
    if environ.get(ENV_CONFIG):
        path = Path(environ[ENV_CONFIG])
        if not path.is_file():
            raise ConfigError(f"{ENV_CONFIG} 指向的配置文件不存在：{path}")
        return path
    path = program_dir() / CONFIG_FILE_NAME
    return path if path.is_file() else None


# ---------- 读配置文件 ----------

#: 解析结果按（路径、修改时间、大小）缓存：firmware_dir() 这类会在运行中反复调用的函数不必每次都解析
_FILE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError as exc:
        raise ConfigError(f"读不了配置文件 {path}：{exc}") from exc
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _FILE_CACHE.get(key)
    if cached is None:
        try:
            with path.open("rb") as handle:
                cached = tomllib.load(handle)
        except OSError as exc:
            raise ConfigError(f"读不了配置文件 {path}：{exc}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"配置文件 {path} 不是合法的 TOML：{exc}") from exc
        _FILE_CACHE.clear()
        _FILE_CACHE[key] = cached
    return cached


def _section(document: dict[str, Any], name: str, path: Path) -> dict[str, Any]:
    section = document.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"配置文件 {path}：[{name}] 应该是一个段（写成 [{name}] 再换行写键值）")
    return section


def _port(value: Any, source: str) -> int:
    """端口：1~65535 的整数（"8000" 这样的文本也行）。"""
    if isinstance(value, bool):
        raise ConfigError(f"{source} 必须是 1~65535 的整数")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{source} 必须是 1~65535 的整数，现在是 {value!r}") from exc
    if not 1 <= port <= 65535:
        raise ConfigError(f"{source} 必须在 1~65535 之间，现在是 {port}")
    return port


def load_file_settings(path: Path | None) -> FileSettings:
    """解析配置文件里认识的项；不认识的键忽略（旧版本程序也能读新版本的配置文件）。"""
    if path is None:
        return FileSettings(path=None)
    document = _load_toml(path)
    server = _section(document, "server", path)
    paths = _section(document, "paths", path)
    security = _section(document, "security", path)
    log = _section(document, "log", path)

    host = server.get("host")
    if host is not None and (not isinstance(host, str) or not host.strip()):
        raise ConfigError(f"配置文件 {path}：server.host 应该是 IP 地址（如 \"0.0.0.0\"）")
    port = None if server.get("port") is None else _port(server["port"], f"配置文件 {path}：server.port")
    data_dir = paths.get("data_dir")
    if data_dir is not None:
        if not isinstance(data_dir, str) or not data_dir.strip():
            raise ConfigError(f"配置文件 {path}：paths.data_dir 应该是目录路径")
        # 相对路径按配置文件所在目录算：整个部署目录挪到别处也不用改配置
        resolved = Path(data_dir.strip())
        data_dir = resolved if resolved.is_absolute() else (path.parent / resolved).resolve()
    secure_cookie = security.get("secure_cookie")
    if secure_cookie is not None and not isinstance(secure_cookie, bool):
        raise ConfigError(f"配置文件 {path}：security.secure_cookie 只能是 true 或 false")
    login_hints = security.get("login_hints")
    if login_hints is not None and not isinstance(login_hints, bool):
        raise ConfigError(f"配置文件 {path}：security.login_hints 只能是 true 或 false")
    log_level = log.get("level")
    if log_level is not None and log_level not in LOG_LEVELS:
        raise ConfigError(f"配置文件 {path}：log.level 只能是 {' / '.join(LOG_LEVELS)}，现在是 {log_level!r}")
    return FileSettings(
        path=path,
        host=host.strip() if host else None,
        port=port,
        data_dir=data_dir,
        secure_cookie=secure_cookie,
        login_hints=login_hints,
        log_level=log_level,
    )


# ---------- 合并优先级 ----------

#: 启动器解析好的配置；设置后 data_dir() / secure_cookie() 直接用它（命令行 --data-dir 这类覆盖才对所有模块生效）
_ACTIVE: Settings | None = None


def set_active_settings(settings: Settings) -> None:
    """登记本次启动生效的配置（服务退出时用 reset_active_settings() 清掉）。"""
    global _ACTIVE
    _ACTIVE = settings


def reset_active_settings() -> None:
    global _ACTIVE
    _ACTIVE = None


def data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """数据目录（数据库、固件仓、备份、日志都在这里）：启动时登记的配置 > TESTSYSTEM_DATA_DIR > 配置文件 > 默认值。"""
    if _ACTIVE is not None:
        return _ACTIVE.data_dir
    environ = _environ(environ)
    if environ.get(ENV_DATA_DIR):
        return Path(environ[ENV_DATA_DIR])
    return load_file_settings(config_file_path(environ)).data_dir or default_data_dir()


def secure_cookie(environ: Mapping[str, str] | None = None) -> bool:
    """会话 Cookie 是否加 Secure 标记（HTTPS 部署时开）：TESTSYSTEM_SECURE_COOKIE > 配置文件 > 关。"""
    if _ACTIVE is not None:
        return _ACTIVE.secure_cookie
    environ = _environ(environ)
    if environ.get(ENV_SECURE_COOKIE):
        return environ[ENV_SECURE_COOKIE].strip().lower() == "true"
    return bool(load_file_settings(config_file_path(environ)).secure_cookie)


def login_hints_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """登录页是否显示“仍在用初始密码的默认账号”快捷提示：TESTSYSTEM_LOGIN_HINTS > 配置文件 > 开。

    提示会把初始密码直接回给未登录的浏览器：产线内网单机是便利设计；一旦部署到
    跨网段或非可信网络（配合 HTTPS 远程访问），应把它关掉。
    """
    if _ACTIVE is not None:
        return _ACTIVE.login_hints
    environ = _environ(environ)
    value = environ.get(ENV_LOGIN_HINTS)
    if value is not None and value.strip():
        return value.strip().lower() != "false"
    file_value = load_file_settings(config_file_path(environ)).login_hints
    return True if file_value is None else file_value


def load_settings(overrides: Mapping[str, Any] | None = None, environ: Mapping[str, str] | None = None) -> Settings:
    """按“命令行 > 环境变量 > 配置文件 > 默认值”合并出本次启动的配置。

    overrides 为命令行参数（config / host / port / data_dir / log_level，没传的键不参与）。
    """
    overrides = overrides or {}
    environ = _environ(environ)
    config_path = Path(overrides["config"]) if overrides.get("config") else config_file_path(environ)
    if config_path is not None and not config_path.is_file():
        raise ConfigError(f"配置文件不存在：{config_path}")
    file_settings = load_file_settings(config_path)

    host = overrides.get("host") or environ.get(ENV_HOST) or file_settings.host or DEFAULT_HOST
    port_value = overrides["port"] if overrides.get("port") is not None else environ.get(ENV_PORT)
    port = _port(port_value, f"端口（命令行或 {ENV_PORT}）") if port_value not in (None, "") else (file_settings.port or DEFAULT_PORT)
    data_dir_value = overrides.get("data_dir") or environ.get(ENV_DATA_DIR)
    data_dir_path = Path(str(data_dir_value)) if data_dir_value else (file_settings.data_dir or default_data_dir())
    cookie_value = environ.get(ENV_SECURE_COOKIE)
    secure = (cookie_value.strip().lower() == "true") if cookie_value else bool(file_settings.secure_cookie)
    hints_value = environ.get(ENV_LOGIN_HINTS)
    if hints_value is not None and hints_value.strip():
        login_hints = hints_value.strip().lower() != "false"
    else:
        login_hints = True if file_settings.login_hints is None else file_settings.login_hints
    log_level = str(overrides.get("log_level") or file_settings.log_level or DEFAULT_LOG_LEVEL).strip().lower()
    if log_level not in LOG_LEVELS:
        raise ConfigError(f"日志级别只能是 {' / '.join(LOG_LEVELS)}，现在是 {log_level!r}")
    return Settings(
        host=str(host).strip(),
        port=port,
        data_dir=data_dir_path,
        secure_cookie=secure,
        login_hints=login_hints,
        log_level=log_level,
        config_path=config_path,
    )


def describe(settings: Settings) -> list[str]:
    """生效配置的可读清单（自检打印和启动日志用）。"""
    scope = "局域网可访问" if settings.host in {"0.0.0.0", "::"} else "仅本机可访问"
    return [
        f"程序版本 {APP_VERSION}（{'打包版' if is_frozen() else '源码运行'}）",
        f"配置文件：{settings.config_path or '未使用（取默认值和环境变量）'}",
        f"监听地址：http://{settings.host}:{settings.port}（{scope}）",
        f"数据目录：{settings.data_dir}",
        f"日志文件：{settings.log_dir / LOG_FILE_NAME}（级别 {settings.log_level}）",
        f"HTTPS 安全 Cookie：{'开' if settings.secure_cookie else '关'}",
        f"登录页初始账号提示：{'开' if settings.login_hints else '关'}",
    ]


# ---------- 日志 ----------

_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
#: configure_logging 第一次调用前根日志记录器的级别：reset_logging 时还原，不影响同一进程里的后续代码
_SAVED_ROOT_LEVEL: int | None = None


def configure_logging(settings: Settings) -> Path | None:
    """同时输出到控制台和轮转日志文件（<数据目录>/logs/testsystem.log，5 MB × 5 份，UTF-8）。

    返回日志文件路径；目录建不出来（比如只读介质）时只用控制台并打印提醒，服务照常启动。
    重复调用会先撤掉上一次装上的处理器，不会越写越多。
    """
    global _SAVED_ROOT_LEVEL
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_testsystem", False):
            root.removeHandler(handler)
            handler.close()
    if _SAVED_ROOT_LEVEL is None:
        _SAVED_ROOT_LEVEL = root.level
    root.setLevel(settings.log_level.upper())
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    console._testsystem = True  # type: ignore[attr-defined]
    root.addHandler(console)
    log_file = settings.log_dir / LOG_FILE_NAME
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        rotating = RotatingFileHandler(log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8")
    except OSError as exc:
        print(f"警告：日志目录不可用，日志只输出到控制台：{exc}", file=sys.stderr, flush=True)
        return None
    rotating.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    rotating._testsystem = True  # type: ignore[attr-defined]
    root.addHandler(rotating)
    return log_file


def reset_logging() -> None:
    """撤掉 configure_logging 装上的处理器并把根日志级别还原（服务退出和测试时用）。"""
    global _SAVED_ROOT_LEVEL
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_testsystem", False):
            root.removeHandler(handler)
            handler.close()
    if _SAVED_ROOT_LEVEL is not None:
        root.setLevel(_SAVED_ROOT_LEVEL)
        _SAVED_ROOT_LEVEL = None
