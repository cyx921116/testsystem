"""终端同步配置与设备身份。

配置存在 settings 表的 ``hub`` 键里（和 auth_secret 同级），页面可改；token 与接入码只写不读：
状态接口只返回 has_token / has_enroll_code，避免浏览器把凭据再显示出来。

配置文件（``testsystem.conf`` 的 ``[hub]`` 段）和环境变量 ``TESTSYSTEM_HUB_*`` 可以预置其中的项：写了的项每次启动
以它为准，页面上锁定（``managed``）；没写的项仍由页面管理。接入包里带上配置文件，终端装好就能连，不用逐台去填。
"""
from __future__ import annotations

from typing import Any

from ..utils import json_dumps, new_id, utc_now

#: 自动查找主服务端时探测的 UDP 端口：与主服务端的网页端口同号（终端不知道服务端的地址，也就不知道它的端口）
DEFAULT_DISCOVERY_PORT = 8100
#: 由配置文件 / 环境变量预置的项存在 settings 表的这个键里（JSON 数组）
MANAGED_KEY = "hub_managed"
#: 这些项传 None 表示保留原值、传空字符串表示清除（页面不回显，没法原样再提交一遍）
SECRET_KEYS = ("token", "enroll_code")
#: 页面上各项的名字（提示文案用）
LABELS = {
    "enabled": "启用同步",
    "url": "主服务端地址",
    "token": "token",
    "enroll_code": "接入码",
    "station_code": "工站编号",
    "interval_seconds": "同步间隔",
    "timeout_seconds": "超时",
    "verify_tls": "校验证书",
    "discovery": "自动查找主服务端",
    "discovery_port": "查找端口",
}

#: 没保存过配置时的取值。新装的终端**默认不同步、也不自动查找**：装机/调试用的终端落在产线局域网里时，
#: 默认开启 + 自动发现会自己连上生产 Hub，调试数据就污染过去了；要接主服务端的终端由管理员在
#: 「数据同步」页显式开启（或接入包在 testsystem.conf 的 [hub] 段预置 url——写了地址启动时仍会按
#: ``apply_provisioning`` 的规则启用同步）。保存过配置后一直以页面为准。
DEFAULT_HUB_CONFIG: dict[str, Any] = {
    "enabled": False,
    "url": "",
    "token": "",
    "enroll_code": "",
    "station_code": "",
    "interval_seconds": 30,
    "timeout_seconds": 15,
    "verify_tls": True,
    "discovery": False,
    "discovery_port": DEFAULT_DISCOVERY_PORT,
}


class ManagedKeyError(ValueError):
    """想改一个由配置文件管理的项。"""


def _normalize(config: dict[str, Any]) -> dict[str, Any]:
    config["enabled"] = bool(config.get("enabled"))
    config["url"] = str(config.get("url") or "").strip().rstrip("/")
    config["token"] = str(config.get("token") or "").strip()
    config["enroll_code"] = str(config.get("enroll_code") or "").strip()
    config["station_code"] = str(config.get("station_code") or "").strip()
    config["interval_seconds"] = max(5, min(600, int(config.get("interval_seconds") or 30)))
    config["timeout_seconds"] = max(3, min(120, int(config.get("timeout_seconds") or 15)))
    config["verify_tls"] = bool(config.get("verify_tls", True))
    config["discovery"] = bool(config.get("discovery", False))
    config["discovery_port"] = max(1, min(65535, int(config.get("discovery_port") or DEFAULT_DISCOVERY_PORT)))
    return config


def load_config(db: Any) -> dict[str, Any]:
    """读取同步配置：默认值 + 已保存值。"""
    stored = db.setting("hub", None)
    if not isinstance(stored, dict):
        stored = {}
    return _normalize({**DEFAULT_HUB_CONFIG, **stored})


def managed_keys(db: Any) -> list[str]:
    """由配置文件 / 环境变量预置的项（页面上锁定，改了也会在下次启动时被配置覆盖）。"""
    stored = db.setting(MANAGED_KEY, None)
    if not isinstance(stored, list):
        return []
    return [str(key) for key in stored if key in DEFAULT_HUB_CONFIG]


def save_config(db: Any, updates: dict[str, Any], *, respect_managed: bool = True) -> dict[str, Any]:
    """保存配置：只认认识的项；token / 接入码没传（None）表示保留原值，传空字符串表示清除。

    ``respect_managed`` 为真时，改配置文件管理的项会抛 ``ManagedKeyError``（页面上的保存）；
    启动时应用预置、后台线程自己记下 token 这些内部写入传 False。
    """
    current = load_config(db)
    managed = managed_keys(db) if respect_managed else []
    locked: list[str] = []
    for key, value in updates.items():
        if key not in DEFAULT_HUB_CONFIG or key not in managed:
            continue
        # token / 接入码页面不回显：没传就是不动；传了（哪怕是清除）都是在改配置文件管理的项
        if key in SECRET_KEYS:
            if value is not None:
                locked.append(key)
        elif _normalize({**current, key: value})[key] != current[key]:
            locked.append(key)
    if locked:
        names = "、".join(f"「{LABELS.get(key, key)}」" for key in locked)
        raise ManagedKeyError(f"{names}写在配置文件 testsystem.conf 的 [hub] 段里（或环境变量 TESTSYSTEM_HUB_*），请在那里改")
    for key, value in updates.items():
        if key not in DEFAULT_HUB_CONFIG:
            continue
        if key in SECRET_KEYS and value is None:
            continue
        current[key] = value
    current = _normalize(current)
    db.save_setting("hub", current)
    return current


def public_config(config: dict[str, Any], managed: list[str] | None = None) -> dict[str, Any]:
    """给页面的配置：不返回 token / 接入码明文，只告诉页面有没有；``managed`` 是配置文件管理的项。"""
    return {
        "enabled": bool(config.get("enabled")),
        "url": config.get("url") or "",
        "station_code": config.get("station_code") or "",
        "interval_seconds": int(config.get("interval_seconds") or 30),
        "timeout_seconds": int(config.get("timeout_seconds") or 15),
        "verify_tls": bool(config.get("verify_tls", True)),
        "discovery": bool(config.get("discovery", False)),
        "discovery_port": int(config.get("discovery_port") or DEFAULT_DISCOVERY_PORT),
        "has_token": bool(config.get("token")),
        "has_enroll_code": bool(config.get("enroll_code")),
        "managed": sorted(managed or []),
    }


def apply_provisioning(db: Any, items: dict[str, Any]) -> dict[str, Any]:
    """启动时把配置文件 / 环境变量里预置的同步项写进配置，并记下哪些项归配置文件管。

    ``items`` 只含配置里写了的项（``config.HubProvision.items()``）。写了地址就等于启用同步，
    除非配置里明确写了 ``enabled = false``。每次启动都执行：配置里写了的项以配置为准，页面上改过也会被改回去。
    """
    values = {key: value for key, value in items.items() if key in DEFAULT_HUB_CONFIG and value is not None}
    if str(values.get("url") or "").strip() and "enabled" not in values:
        values["enabled"] = True
    config = save_config(db, values, respect_managed=False)
    if "station_code" in values:
        db.save_setting("station_id", str(values["station_code"]))
    db.save_setting(MANAGED_KEY, sorted(values))
    return config


def device_id(db: Any) -> str:
    """本机设备 ID：首次调用时生成并持久化（Hub 用它把 token 绑定到具体终端）。"""
    row = db.one("SELECT device_id FROM device_profile LIMIT 1")
    if row is not None and row["device_id"]:
        return str(row["device_id"])
    with db.transaction() as connection:
        return ensure_device_id(connection)


def ensure_device_id(connection: Any) -> str:
    """在已有写事务里再查一次，避免首启时同步线程和状态轮询各生成一个不同身份。"""
    row = connection.execute("SELECT device_id FROM device_profile LIMIT 1").fetchone()
    if row is not None and row["device_id"]:
        return str(row["device_id"])
    value = new_id("dev")
    connection.execute("DELETE FROM device_profile WHERE device_id = ''")
    connection.execute(
        "INSERT INTO device_profile(device_id, station_code, created_at) VALUES (?, '', ?)", (value, utc_now())
    )
    return value


def effective_station(db: Any, config: dict[str, Any]) -> str:
    """同步使用的工站编号：配置里填了用配置，否则用系统设置的 station_id。"""
    code = str(config.get("station_code") or "").strip()
    if code:
        return code
    return str(db.setting("station_id", "STATION-01") or "STATION-01")


def record_handshake(db: Any, station_code: str, site_code: str) -> None:
    """握手成功后记录工站与时间，供状态页展示。"""
    db.execute(
        "UPDATE device_profile SET station_code = ?",
        (station_code,),
    )
    db.save_setting("hub_site_code", site_code)


def config_json(config: dict[str, Any]) -> str:
    """调试/日志用的配置 JSON（自动剔除 token 与接入码）。"""
    safe = {key: value for key, value in config.items() if key not in SECRET_KEYS}
    return json_dumps(safe)
