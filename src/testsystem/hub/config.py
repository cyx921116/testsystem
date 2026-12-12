"""Hub 专属路径与配置：数据库、制品目录、固件仓库、管理页静态文件、站点编号。

Hub 复用终端那套 ``testsystem.conf`` 解析（[server]/[paths]/[security]/[log]），
额外认 ``[hub]`` 段的 ``site_code``（厂区/站点标识）、``utc_offset_minutes``（统计口径的时区）、
``discovery_port`` / ``advertise_url``（终端自动发现）与 ``login_throttle``；
配置文件名由启动器通过 ``config_name`` 指定为 ``testsystem-hub.conf``，
所以几种进程可以共用代码而互不干扰。

云端汇总服务（``testsystem --cloud``）用同一套函数：数据目录换成 cloud-data/，
在其中再按站点分出 ``sites/<站点>/`` 子目录，每个子目录就是一个完整的 Hub 数据目录。
"""
from __future__ import annotations

import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

from .. import config

#: 站点编号规则：字母或数字开头，只含字母、数字、点、横线、下划线，最长 64 位。
#: 编号会作为数据目录名（sites/<编号>/），这样限制后不可能出现路径穿越
SITE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

#: 统计口径（“今日 / 近 7 天”按哪里的日历算）的默认时区偏移：东八区。
#: 服务器放在哪个时区都与它无关；产线不在东八区时在 ``[hub] utc_offset_minutes`` 里改
DEFAULT_UTC_OFFSET_MINUTES = 480


def valid_site_code(code: str) -> bool:
    """站点编号是否合法（能安全地当目录名用）。"""
    return bool(SITE_CODE_PATTERN.fullmatch(str(code or "")))


def hub_static_dir() -> Path:
    """Hub 管理页静态文件目录：打包版在解包目录，源码运行在包内 hub/static/。"""
    if config.is_frozen():
        return Path(sys._MEIPASS) / "testsystem" / "hub" / "static"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "static"


#: 控制台（Vue 构建）产物目录的环境变量：开发期把新构建放到临时目录预览，不动正在运行的那份
ENV_CONSOLE_DIR = "TESTSYSTEM_CONSOLE_DIR"


def console_dir() -> Path:
    """控制台页面的构建产物目录。

    默认就是终端前端的那份 static/：两个页面入口（终端 index.html、控制台 hub.html）是同一次构建产出的。
    ``TESTSYSTEM_CONSOLE_DIR`` 可以指到另一份构建。
    """
    override = str(os.environ.get(ENV_CONSOLE_DIR, "") or "").strip()
    return Path(override).resolve() if override else config.static_dir()


def hub_db_path() -> Path:
    """中心数据库文件：数据目录下的 hub.db（云端在这里存账号与站点接入账号）。"""
    return config.data_dir() / "hub.db"


def artifacts_dir() -> Path:
    """报告等制品目录：数据目录下的 artifacts/（内容按报告号/哈希存放）。"""
    return config.data_dir() / "artifacts"


def sites_dir() -> Path:
    """云端各站点数据目录的根：数据目录下的 sites/，每个站点一个子目录。"""
    return config.data_dir() / "sites"


def uplink_dir() -> Path:
    """厂内 Hub 等待上报云端的运行包文件目录：数据目录下的 sync-outbox/。"""
    return config.data_dir() / "sync-outbox"


def firmware_dir() -> Path:
    """Hub 固件仓库目录：数据目录下的 firmware/（文件按内容哈希存放，清单在数据库里）。"""
    return config.data_dir() / "firmware"


def update_dir() -> Path:
    """在线更新包仓库目录：数据目录下的 updates/（文件按内容哈希存放，清单在 update_packages 表里）。"""
    return config.data_dir() / "updates"


def hub_section(settings: config.Settings | None = None) -> dict[str, Any]:
    """配置文件里的 ``[hub]`` 段；读不了或格式不对时返回空字典，不阻塞启动。

    配置日志会打印出问题，所以这里不抛异常。每次调用都重新读文件：配置文件改了不用重启。
    """
    active = settings or config.active_settings()
    path = active.config_path if active is not None else None
    if path is None:
        return {}
    try:
        with path.open("rb") as handle:
            document = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    section = document.get("hub")
    return dict(section) if isinstance(section, dict) else {}


def site_code(settings: config.Settings | None = None) -> str:
    """读取配置里的 ``[hub] site_code``（厂区/站点标识），缺省为 default。"""
    value = hub_section(settings).get("site_code", "default")
    return str(value).strip() or "default"


def utc_offset_minutes(settings: config.Settings | None = None) -> int:
    """``[hub] utc_offset_minutes``：统计口径用的时区偏移（分钟，东八区 = 480），缺省东八区。

    看板的“今日”“近 7 天”按这个偏移换算，与服务器自己的时区无关。
    """
    value = hub_section(settings).get("utc_offset_minutes", DEFAULT_UTC_OFFSET_MINUTES)
    try:
        return max(-12 * 60, min(14 * 60, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_UTC_OFFSET_MINUTES


#: 登录失败限流默认开启：主服务端对异地同事开放，同一个账号连续输错口令就该被挡一下
DEFAULT_LOGIN_THROTTLE = True
_FALSE_WORDS = ("0", "false", "off", "no")


def login_throttle(settings: config.Settings | None = None) -> bool:
    """``[hub] login_throttle``：登录失败限流开关（缺省开启）。纯内网、怕误锁账号时可以关掉。"""
    value = hub_section(settings).get("login_throttle", DEFAULT_LOGIN_THROTTLE)
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_WORDS
    return bool(value)


def discovery_port(settings: config.Settings | None = None) -> int:
    """``[hub] discovery_port``：终端自动发现用的 UDP 端口。

    缺省与网页端口同号——终端不知道服务端的地址，也就不知道它的端口，默认只探测和网页端口同号的 UDP 端口；
    防火墙要放行它。写 0 表示本部署不提供自动发现；写错了（不是整数、超出范围）按缺省算。
    """
    value = hub_section(settings).get("discovery_port")
    if value is None:
        return settings.port if settings is not None else config.HUB_DEFAULT_PORT
    try:
        port = -1 if isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        port = -1
    if port == 0:
        return 0
    return port if 1 <= port <= 65535 else (settings.port if settings is not None else config.HUB_DEFAULT_PORT)


def advertise_url(settings: config.Settings | None = None) -> str:
    """``[hub] advertise_url``：自动发现的应答里对外公布的本服务端网址，如 ``http://192.168.1.10:8100``。

    用在“服务端自己的地址”不等于“终端能访问到的地址”的时候——最典型的是 Docker 桥接网络里的服务端：
    容器里看到的是 172.17.x.x，终端要连的是宿主机的局域网地址。缺省（空串）按探测的来源自动选本机地址；
    写错了（不是 http:// 或 https:// 开头）按没写处理。
    """
    value = str(hub_section(settings).get("advertise_url") or "").strip().rstrip("/")
    return value if value.startswith(("http://", "https://")) else ""
