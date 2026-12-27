"""运行配置：配置文件（testsystem.conf，TOML）、环境变量、命令行参数，按“命令行 > 环境变量 > 配置文件 > 默认”合并。

源码运行时通常没有配置文件，行为和以前一样（TESTSYSTEM_* 环境变量仍然有效）；部署包里附带 testsystem.conf，
把监听地址、端口、数据目录、日志级别写在那里，改完重启服务即可。

数据目录的解析也收敛在这里：数据库、固件仓、PID 文件、日志都通过 data_dir() 取（环境变量 > 配置文件 > 默认值）。

目录布局（打包版）：现网数据与配置文件放在**程序目录外面**，与程序目录并列——

    <发布包目录>/                 ← 启动脚本、说明文档也在这里
      testsystem/                 ← 程序目录（在线更新时整个换掉）
      data/  hub-data/  cloud-data/          数据目录（默认）
      testsystem.conf  testsystem-hub.conf   配置文件

这样在线更新只换 testsystem/ 这一个目录，数据原地不动（见 updater.py）。0.15.1 及更早的版本把数据目录
和配置文件放在程序目录里面，新版本第一次启动时会自动把它们迁出来（``migrate_legacy_layout``）。
源码运行没有“发布包目录”的概念，仍是 <工作目录>/data 与 <工作目录>/testsystem.conf，和以前一样。

终端的 ``[hub]`` 段（和 ``TESTSYSTEM_HUB_*`` 环境变量）预置“数据同步”的几项：主服务端地址、接入码、是否自动查找
主服务端。写了的项每次启动以它为准（页面上锁定），接入包里带上配置文件，终端装好就能连上主服务端。
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .version import APP_VERSION

CONFIG_FILE_NAME = "testsystem.conf"
HUB_CONFIG_FILE_NAME = "testsystem-hub.conf"
ENV_CONFIG = "TESTSYSTEM_CONFIG"
ENV_DATA_DIR = "TESTSYSTEM_DATA_DIR"
ENV_HOST = "TESTSYSTEM_HOST"
ENV_PORT = "TESTSYSTEM_PORT"
ENV_SECURE_COOKIE = "TESTSYSTEM_SECURE_COOKIE"
ENV_LOGIN_HINTS = "TESTSYSTEM_LOGIN_HINTS"
#: 终端预置“数据同步”配置的环境变量（优先于配置文件的 [hub] 段）
ENV_HUB_ENABLED = "TESTSYSTEM_HUB_ENABLED"
ENV_HUB_URL = "TESTSYSTEM_HUB_URL"
ENV_HUB_ENROLL_CODE = "TESTSYSTEM_HUB_ENROLL_CODE"
ENV_HUB_DISCOVERY = "TESTSYSTEM_HUB_DISCOVERY"
ENV_HUB_DISCOVERY_PORT = "TESTSYSTEM_HUB_DISCOVERY_PORT"
ENV_HUB_STATION_CODE = "TESTSYSTEM_HUB_STATION_CODE"
LOG_LEVELS = ("debug", "info", "warning", "error")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
#: 终端的数据目录名（打包版在 <发布包目录>/data，与程序目录并列）
DATA_DIR_NAME = "data"
#: 主数据服务端（Hub）的默认端口与数据目录：与终端同机运行时不抢 8000 端口和 data/ 目录
HUB_DEFAULT_PORT = 8100
HUB_DATA_DIR_NAME = "hub-data"
#: 云端汇总服务（Cloud）的默认端口与数据目录：与厂内 Hub 同机运行时互不冲突
CLOUD_DEFAULT_PORT = 8200
CLOUD_DATA_DIR_NAME = "cloud-data"
CLOUD_CONFIG_FILE_NAME = "testsystem-cloud.conf"
DEFAULT_LOG_LEVEL = "info"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "testsystem.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5


class ConfigError(ValueError):
    """配置文件或参数写错了：消息里带文件路径和键名，启动器打印后退出。"""


@dataclass(frozen=True)
class HubProvision:
    """配置文件 ``[hub]`` 段 / ``TESTSYSTEM_HUB_*`` 环境变量里预置的终端同步项。

    只含写了的项，没写的是 None（仍由「数据同步」页管理）。启动时交给 ``hubsync.hub_settings.apply_provisioning``。
    """

    url: str | None = None
    enabled: bool | None = None
    enroll_code: str | None = None
    discovery: bool | None = None
    discovery_port: int | None = None
    station_code: str | None = None

    def items(self) -> dict[str, Any]:
        """写了的项（键与同步配置的键同名）。"""
        return {key: value for key, value in asdict(self).items() if value is not None}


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
    #: HTTPS 证书与私钥（[server] ssl_certfile / ssl_keyfile）；都没配就是纯 HTTP
    ssl_certfile: Path | None = None
    ssl_keyfile: Path | None = None
    #: 终端预置的“数据同步”项（[hub] 段 / TESTSYSTEM_HUB_*）；一项都没写时各项为 None
    hub: HubProvision = HubProvision()

    @property
    def log_dir(self) -> Path:
        """日志文件所在目录（数据目录下的 logs/）。"""
        return self.data_dir / LOG_DIR_NAME

    @property
    def tls(self) -> bool:
        """是否以 HTTPS 监听（配置了证书与私钥）。"""
        return self.ssl_certfile is not None and self.ssl_keyfile is not None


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
    ssl_certfile: Path | None = None
    ssl_keyfile: Path | None = None
    #: [hub] 段里预置的终端同步项
    hub_url: str | None = None
    hub_enabled: bool | None = None
    hub_enroll_code: str | None = None
    hub_discovery: bool | None = None
    hub_discovery_port: int | None = None
    hub_station_code: str | None = None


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


def data_dir_for(name: str) -> Path:
    """某个角色的默认数据目录（``data`` / ``hub-data`` / ``cloud-data``）。

    打包版放在**程序目录的上一级**、与程序目录并列（``<发布包目录>/data``）：在线更新整个换掉程序目录时
    数据原地不动。源码运行仍是 ``<工作目录>/data``（与以前一致）。
    """
    program = program_dir()
    return (program.parent if is_frozen() else program) / name


def default_data_dir() -> Path:
    """没有显式指定时的终端数据目录（见 ``data_dir_for``）。"""
    return data_dir_for(DATA_DIR_NAME)


def static_dir() -> Path:
    """前端构建产物的目录：打包版在解包目录下的 testsystem/static，源码运行是包内的 static/。"""
    if is_frozen():
        return Path(sys._MEIPASS) / "testsystem" / "static"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "static"


def vendor_dir(name: str) -> Path:
    """随程序分发的第三方工具目录：打包版在程序目录 vendor/<name>/（构建脚本从仓库
    vendor/ 原样拷贝），源码运行是仓库根 vendor/<name>/。目前有 forge_writer（峰岹
    ForgeWriter）、flash_magic（NXP LPC）、cc_tool（TI SmartRF，CC2530）和 cmsis_pack
    （pyOCD 的 CMSIS 器件包，如 STM32G4），Windows 发布包都携带。"""
    if is_frozen():
        return program_dir() / "vendor" / name
    return Path(__file__).resolve().parents[2] / "vendor" / name


def config_file_path(environ: Mapping[str, str] | None = None, name: str = CONFIG_FILE_NAME) -> Path | None:
    """配置文件的位置：TESTSYSTEM_CONFIG 指定的文件（必须存在）；否则程序所在目录的**上一级**下的 ``name``
    （打包版，与启动脚本同级）；再否则程序目录下的 ``name``（老布局）；都没有返回 None。

    ``name`` 供主数据服务端 / 云端使用（testsystem-hub.conf / testsystem-cloud.conf），终端保持默认的 testsystem.conf。
    """
    environ = _environ(environ)
    if environ.get(ENV_CONFIG):
        path = Path(environ[ENV_CONFIG])
        if not path.is_file():
            raise ConfigError(f"{ENV_CONFIG} 指向的配置文件不存在：{path}")
        return path
    if is_frozen():
        beside = program_dir().parent / name
        if beside.is_file():
            return beside
    path = program_dir() / name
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


def _port_or_zero(value: Any, source: str) -> int:
    """自动发现端口的写法：1~65535 的端口，或者 0（Hub 写 0 表示本部署不提供自动发现）。"""
    if isinstance(value, bool):
        raise ConfigError(f"{source} 必须是 0~65535 的整数")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{source} 必须是 0~65535 的整数，现在是 {value!r}") from exc
    if not 0 <= port <= 65535:
        raise ConfigError(f"{source} 必须在 0~65535 之间，现在是 {port}")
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
        data_dir = _resolve_path(data_dir, path, "paths.data_dir")
    ssl_certfile, ssl_keyfile = _ssl_pair(server.get("ssl_certfile"), server.get("ssl_keyfile"), path)
    secure_cookie = security.get("secure_cookie")
    if secure_cookie is not None and not isinstance(secure_cookie, bool):
        raise ConfigError(f"配置文件 {path}：security.secure_cookie 只能是 true 或 false")
    login_hints = security.get("login_hints")
    if login_hints is not None and not isinstance(login_hints, bool):
        raise ConfigError(f"配置文件 {path}：security.login_hints 只能是 true 或 false")
    log_level = log.get("level")
    if log_level is not None and log_level not in LOG_LEVELS:
        raise ConfigError(f"配置文件 {path}：log.level 只能是 {' / '.join(LOG_LEVELS)}，现在是 {log_level!r}")
    hub = _section(document, "hub", path)
    hub_url = hub.get("url")
    if hub_url is not None and (not isinstance(hub_url, str) or not hub_url.strip()):
        raise ConfigError(f"配置文件 {path}：hub.url 应该是主服务端的地址（如 \"http://192.168.1.10:8100\"）")
    hub_enroll_code = hub.get("enroll_code")
    if hub_enroll_code is not None and (not isinstance(hub_enroll_code, str) or not hub_enroll_code.strip()):
        raise ConfigError(f"配置文件 {path}：hub.enroll_code 应该是接入码（向主服务端管理员索取）")
    hub_station_code = hub.get("station_code")
    if hub_station_code is not None and (
        not isinstance(hub_station_code, str) or not hub_station_code.strip()
        or len(hub_station_code.strip()) > 64 or "*" in hub_station_code or any(ch.isspace() for ch in hub_station_code.strip())
    ):
        raise ConfigError(f"配置文件 {path}：hub.station_code 应该是工站编号（1~64 位无空白字符，如 \"001\"）")
    return FileSettings(
        path=path,
        host=host.strip() if host else None,
        port=port,
        data_dir=data_dir,
        secure_cookie=secure_cookie,
        login_hints=login_hints,
        log_level=log_level,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        hub_url=hub_url.strip() if hub_url else None,
        hub_enabled=_optional_bool(hub.get("enabled"), path, "hub.enabled"),
        hub_enroll_code=hub_enroll_code.strip() if hub_enroll_code else None,
        hub_discovery=_optional_bool(hub.get("discovery"), path, "hub.discovery"),
        hub_discovery_port=None if hub.get("discovery_port") is None
        else _port_or_zero(hub["discovery_port"], f"配置文件 {path}：hub.discovery_port"),
        hub_station_code=hub_station_code.strip() if hub_station_code else None,
    )


def _optional_bool(value: Any, path: Path, key: str) -> bool | None:
    """配置文件里的布尔项：没写是 None，写了只能是 true / false。"""
    if value is None or isinstance(value, bool):
        return value
    raise ConfigError(f"配置文件 {path}：{key} 只能是 true 或 false")


def _resolve_path(value: Any, path: Path, key: str) -> Path:
    """配置里的文件/目录路径：必须是非空文本；相对路径按配置文件所在目录算（整个部署目录挪走也不用改）。"""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"配置文件 {path}：{key} 应该是路径")
    resolved = Path(value.strip())
    return resolved if resolved.is_absolute() else (path.parent / resolved).resolve()


def _ssl_pair(certfile: Any, keyfile: Any, path: Path) -> tuple[Path | None, Path | None]:
    """[server] ssl_certfile / ssl_keyfile：要配就两个一起配，返回解析后的（证书, 私钥）。"""
    if certfile is None and keyfile is None:
        return None, None
    if certfile is None or keyfile is None:
        raise ConfigError(f"配置文件 {path}：server.ssl_certfile 与 server.ssl_keyfile 必须同时填写")
    return _resolve_path(certfile, path, "server.ssl_certfile"), _resolve_path(keyfile, path, "server.ssl_keyfile")


# ---------- 合并优先级 ----------

#: 启动器解析好的配置；设置后 data_dir() / secure_cookie() 直接用它（命令行 --data-dir 这类覆盖才对所有模块生效）
_ACTIVE: Settings | None = None


def set_active_settings(settings: Settings) -> None:
    """登记本次启动生效的配置（服务退出时用 reset_active_settings() 清掉）。"""
    global _ACTIVE
    _ACTIVE = settings


def active_settings() -> Settings | None:
    """本次启动生效的配置；尚未登记（例如测试直接导入模块）时返回 None。"""
    return _ACTIVE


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
    """登录页是否显示“仍在用初始密码的默认账号”快捷提示：TESTSYSTEM_LOGIN_HINTS > 配置文件 > 关（缺省关闭）。

    提示会把初始账号和密码明文直接回给未登录的浏览器，缺省一律关闭；仅内网调试确有需要时
    由管理员在 security.login_hints 显式设为 true 开启。
    """
    if _ACTIVE is not None:
        return _ACTIVE.login_hints
    environ = _environ(environ)
    value = environ.get(ENV_LOGIN_HINTS)
    if value is not None and value.strip():
        return value.strip().lower() != "false"
    file_value = load_file_settings(config_file_path(environ)).login_hints
    return False if file_value is None else file_value


def _env_switch(value: str | None, name: str) -> bool | None:
    """布尔型环境变量：没设是 None；设了只认 true / false（大小写不限，1 / 0 / yes / no 也行）。"""
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} 只能是 true 或 false，现在是 {value!r}")


def _hub_provision(environ: Mapping[str, str], file_settings: FileSettings) -> HubProvision:
    """终端预置的同步项：环境变量 > 配置文件 [hub] 段；两处都没写的项是 None。"""
    url = str(environ.get(ENV_HUB_URL, "") or "").strip() or file_settings.hub_url
    if url is not None and not (url.startswith("http://") or url.startswith("https://")):
        raise ConfigError(f"主服务端地址必须以 http:// 或 https:// 开头，现在是 {url!r}")
    enabled = _env_switch(environ.get(ENV_HUB_ENABLED), ENV_HUB_ENABLED)
    discovery = _env_switch(environ.get(ENV_HUB_DISCOVERY), ENV_HUB_DISCOVERY)
    port_text = str(environ.get(ENV_HUB_DISCOVERY_PORT, "") or "").strip()
    return HubProvision(
        url=url,
        enabled=file_settings.hub_enabled if enabled is None else enabled,
        enroll_code=str(environ.get(ENV_HUB_ENROLL_CODE, "") or "").strip() or file_settings.hub_enroll_code,
        discovery=file_settings.hub_discovery if discovery is None else discovery,
        discovery_port=_port_or_zero(port_text, ENV_HUB_DISCOVERY_PORT) if port_text else file_settings.hub_discovery_port,
        station_code=str(environ.get(ENV_HUB_STATION_CODE, "") or "").strip() or file_settings.hub_station_code,
    )


def load_settings(
    overrides: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    config_name: str = CONFIG_FILE_NAME,
    default_port: int = DEFAULT_PORT,
    default_data_dir_value: Path | None = None,
    default_login_hints: bool = False,
) -> Settings:
    """按“命令行 > 环境变量 > 配置文件 > 默认值”合并出本次启动的配置。

    overrides 为命令行参数（config / host / port / data_dir / log_level，没传的键不参与）。
    ``config_name`` / ``default_port`` / ``default_data_dir_value`` / ``default_login_hints`` 供
    主数据服务端与云端汇总服务复用：Hub 用 testsystem-hub.conf、8100、hub-data/；
    云端用 testsystem-cloud.conf、8200、cloud-data/。登录页初始账号明文提示各角色默认均关闭。
    """
    overrides = overrides or {}
    environ = _environ(environ)
    config_path = Path(overrides["config"]) if overrides.get("config") else config_file_path(environ, config_name)
    if config_path is not None and not config_path.is_file():
        raise ConfigError(f"配置文件不存在：{config_path}")
    file_settings = load_file_settings(config_path)

    host = overrides.get("host") or environ.get(ENV_HOST) or file_settings.host or DEFAULT_HOST
    port_value = overrides["port"] if overrides.get("port") is not None else environ.get(ENV_PORT)
    port = _port(port_value, f"端口（命令行或 {ENV_PORT}）") if port_value not in (None, "") else (file_settings.port or default_port)
    data_dir_value = overrides.get("data_dir") or environ.get(ENV_DATA_DIR)
    fallback_dir = default_data_dir_value if default_data_dir_value is not None else default_data_dir()
    data_dir_path = Path(str(data_dir_value)) if data_dir_value else (file_settings.data_dir or fallback_dir)
    cookie_value = environ.get(ENV_SECURE_COOKIE)
    if cookie_value:
        secure = cookie_value.strip().lower() == "true"
    elif file_settings.secure_cookie is not None:
        secure = bool(file_settings.secure_cookie)
    else:
        # 配了证书就是 HTTPS 部署，会话 Cookie 默认带 Secure 标记；纯 HTTP 部署默认不带
        secure = file_settings.ssl_certfile is not None
    hints_value = environ.get(ENV_LOGIN_HINTS)
    if hints_value is not None and hints_value.strip():
        login_hints = hints_value.strip().lower() != "false"
    else:
        login_hints = default_login_hints if file_settings.login_hints is None else file_settings.login_hints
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
        ssl_certfile=file_settings.ssl_certfile,
        ssl_keyfile=file_settings.ssl_keyfile,
        hub=_hub_provision(environ, file_settings),
    )


# ---------- 老布局迁移（程序目录里面的数据目录 / 配置文件 → 程序目录外面） ----------


def _same_path(left: Path | str, right: Path | str) -> bool:
    """两个路径是不是同一个位置（大小写按本平台规则、绝对化以后比较）。"""
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


def migrate_legacy_layout(
    data_dir_name: str,
    config_name: str,
    db_file_name: str,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[str], Path | None]:
    """把老布局（数据目录与配置文件放在程序目录**里面**）迁到程序目录外面。

    0.15.1 及更早的打包版把 ``data/``、``hub-data/`` 和 ``testsystem*.conf`` 放在程序目录里，在线更新换掉
    程序目录时就会连数据一起换掉。新版本第一次启动时在这里把它们挪出来，之后更新只换程序目录。
    只在打包版做，而且只在**没有歧义**的时候做：

    - 配置文件：程序目录里有、外面没有，并且没有用 ``TESTSYSTEM_CONFIG`` 显式指定 → 挪到外面；
    - 数据目录：按（迁移后的）配置算出生效的数据目录，只有它正好是新的默认位置、新位置还没有库、
      而程序目录里的老位置有库时 → 整个目录改名挪过去（同一块磁盘上瞬间完成）。配置把数据目录明确
      指到程序目录里面的（绝对路径）就不动，留给在线更新脚本在换目录时挪（见 updater._preserved_paths）。

    返回（给人看的说明，启动时打印；没挪成时是这次要继续沿用的老数据目录，否则 None）。任何一步失败都不影响启动。
    """
    environ = _environ(environ)
    notes: list[str] = []
    if not is_frozen():
        return notes, None
    program = program_dir()
    root = program.parent
    legacy_data = program / data_dir_name
    target = root / data_dir_name

    if not environ.get(ENV_CONFIG):
        legacy_conf, new_conf = program / config_name, root / config_name
        if legacy_conf.is_file() and not new_conf.exists():
            try:
                os.rename(legacy_conf, new_conf)
            except OSError:
                # 改名不成（被别的程序占用之类）就复制一份出去：外面这份生效，里面那份随程序目录更新时消失
                try:
                    shutil.copy2(legacy_conf, new_conf)
                except OSError:
                    notes.append(f"配置文件 {legacy_conf} 没能迁到程序目录外面，这次仍用原位置")
                else:
                    notes.append(f"配置文件已复制到程序目录外面：{new_conf}")
            else:
                notes.append(f"配置文件已迁到程序目录外面：{legacy_conf} → {new_conf}")

    try:
        effective = load_settings(None, environ, config_name=config_name, default_data_dir_value=target).data_dir
    except ConfigError as exc:
        notes.append(f"读取配置失败（{exc}），没有迁移数据目录")
        return notes, None
    if not _same_path(effective, target):
        if _same_path(effective, legacy_data):
            notes.append(
                f"配置文件把数据目录指到了程序目录里面（{legacy_data}）：建议改成程序目录外面的路径，"
                "否则每次在线更新都要在换目录时挪数据"
            )
        return notes, None
    if (target / db_file_name).exists():
        if legacy_data.is_dir():
            notes.append(
                f"程序目录里还留着一个旧的数据目录 {legacy_data}：现在用的是 {target}，"
                "确认数据无误后可以手工删除旧目录"
            )
        return notes, None
    if not (legacy_data / db_file_name).is_file():
        return notes, None  # 程序目录里没有带数据的目录（全新安装，或只剩日志的空目录）：新位置照常建库
    try:
        os.rename(legacy_data, target)
    except OSError:
        notes.append(
            f"数据目录没能迁到程序目录外面（{legacy_data} 正被占用？），这次仍使用原位置；"
            "关掉占用它的程序后重启服务会再试一次"
        )
        return notes, legacy_data
    notes.append(f"数据目录已迁到程序目录外面：{legacy_data} → {target}（以后在线更新只换程序目录，数据不再搬动）")
    return notes, None


def describe(settings: Settings) -> list[str]:
    """生效配置的可读清单（自检打印和启动日志用）。"""
    scope = "局域网可访问" if settings.host in {"0.0.0.0", "::"} else "仅本机可访问"
    lines = [
        f"程序版本 {APP_VERSION}（{'打包版' if is_frozen() else '源码运行'}）",
        f"配置文件：{settings.config_path or '未使用（取默认值和环境变量）'}",
        f"监听地址：{'https' if settings.tls else 'http'}://{settings.host}:{settings.port}（{scope}）",
        f"数据目录：{settings.data_dir}",
        f"日志文件：{settings.log_dir / LOG_FILE_NAME}（级别 {settings.log_level}）",
    ]
    if settings.tls:
        lines.append(f"HTTPS 证书：{settings.ssl_certfile}")
    lines += [
        f"HTTPS 安全 Cookie：{'开' if settings.secure_cookie else '关'}",
        f"登录页初始账号提示：{'开' if settings.login_hints else '关'}",
    ]
    hub = settings.hub.items()
    conf_name = settings.config_path.name if settings.config_path is not None else ""
    if hub and conf_name not in (HUB_CONFIG_FILE_NAME, CLOUD_CONFIG_FILE_NAME):
        # 接入码是凭据，不打印，只说明有没有预置；[hub] discovery_port 等也是 Hub 自身配置键，不在 Hub/Cloud 下打印成终端预置
        parts = []
        if "enabled" in hub:
            parts.append(f"同步{'启用' if hub['enabled'] else '关闭'}")
        if hub.get("url"):
            parts.append(f"主服务端地址 {hub['url']}")
        if "enroll_code" in hub:
            parts.append("接入码已预置")
        if "discovery" in hub:
            parts.append(f"自动查找主服务端{'开' if hub['discovery'] else '关'}")
        if "discovery_port" in hub:
            parts.append(f"查找端口 {hub['discovery_port']}")
        if "station_code" in hub:
            parts.append(f"工站编号 {hub['station_code']}")
        lines.append("数据同步预置（配置文件 [hub] 段 / 环境变量）：" + "，".join(parts))
    return lines


# ---------- 日志 ----------

_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
#: configure_logging 第一次调用前根日志记录器的级别：reset_logging 时还原，不影响同一进程里的后续代码
_SAVED_ROOT_LEVEL: int | None = None


def configure_logging(settings: Settings) -> Path | None:
    """同时输出到控制台和轮转日志文件（<数据目录>/logs/testsystem.log，5 MB × 5 份，UTF-8）。

    返回日志文件路径；目录建不出来（比如只读介质）时只用控制台并打印提醒，这里不拦着——
    数据目录本身不可写的情况由 main() 启动前先拦下（见 _require_writable_data_dir）。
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
