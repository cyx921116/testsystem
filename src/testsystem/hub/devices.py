"""设备注册与设备侧鉴权：管理员创建设备拿一次性 token，终端用 Bearer token 访问 /api/v1。

token 只保存 SHA-256 哈希；创建/重置时明文只返回一次，页面提示立即复制到终端。
一台终端一条设备记录：同一站点内允许很多台终端共用一个业务工站编号（station_code 不唯一），
每台终端靠自己的 device_id 与独立 token 区分；token 首次握手时绑定到该 token 所属的那一行。
终端也可以凭接入码自助登记（终端自助接入，见 hub/enrollment.py），登记成功后拿到的就是这样的 token。

云端汇总服务复用同一张表，但含义是「站点接入账号」：一个站点一条记录，station_code 固定为
``SITE_WIDE``，厂内 Hub 用它的 token 上报整个站点的数据（见 create_site）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ..utils import new_id, utc_now
from ..version import APP_VERSION
from .config import valid_site_code

#: 站点接入账号的工站编号：表示「整个站点」，上报数据里的工站可以是该站点的任意工站
SITE_WIDE = "*"
#: 本服务端的固定标识存在 settings 表里的键名（见 instance_id）
INSTANCE_KEY = "hub_instance_id"


def instance_id(db: Any) -> str:
    """本服务端的固定标识（hub_xxxx）：第一次用到时生成，之后随数据库走。

    握手与自助接入的返回里都带上它。终端第一次接入成功后记住这个标识，自动发现服务端时只认它——
    服务端换了 IP 也能自己找回去，不会悄悄连到局域网里另一台服务端。
    """
    value = str(db.setting(INSTANCE_KEY, "") or "")
    if value:
        return value
    value = new_id("hub")
    db.save_setting(INSTANCE_KEY, value)
    return value


def hash_token(token: str) -> str:
    """设备 token 的存储形式：SHA-256 十六进制（token 本身是 32 字节随机串）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    """生成一个新的设备 token（只在创建/重置时返回一次）。"""
    return secrets.token_urlsafe(32)


def _site(site_code: str) -> str:
    return str(site_code or "default").strip() or "default"


def create_device(db: Any, station_code: str, name: str, site_code: str = "default") -> tuple[dict[str, Any], str]:
    """创建设备并返回（设备行、明文 token）；同一工站可有多台终端设备，各自独立 token。"""
    code = str(station_code or "").strip()
    site = _site(site_code)
    if not code or code == SITE_WIDE:
        raise ValueError("工站编号不能为空")
    token = new_token()
    with db.transaction() as connection:
        cur = connection.execute(
            "INSERT INTO devices(station_code, site_code, name, token_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (code, site, str(name or "").strip(), hash_token(token), utc_now()),
        )
        row = connection.execute("SELECT * FROM devices WHERE id = ?", (int(cur.lastrowid),)).fetchone()
    return _public_device(row), token


def create_site(db: Any, site_code: str, name: str) -> tuple[dict[str, Any], str]:
    """云端：登记一个站点，并为它建接入账号；返回（站点接入账号行、明文 token）。

    站点已存在时抛 ValueError——一个站点只有一台厂内 Hub 上报，接入账号也只有一个；
    token 泄露时用 rotate_token 换新，不要再建第二个账号。
    """
    site = str(site_code or "").strip()
    if not valid_site_code(site):
        raise ValueError("站点编号需以字母或数字开头，只能包含字母、数字、点、横线、下划线，最长 64 位")
    if db.one("SELECT 1 FROM sites WHERE code = ?", (site,)) is not None:
        raise ValueError(f"站点 {site} 已经存在")
    token = new_token()
    now = utc_now()
    with db.transaction() as connection:
        connection.execute("INSERT INTO sites(code, name, created_at) VALUES (?, ?, ?)", (site, str(name or "").strip(), now))
        connection.execute(
            "INSERT INTO devices(station_code, site_code, name, token_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (SITE_WIDE, site, str(name or "").strip(), hash_token(token), now),
        )
    return _public_device(find_device(db, SITE_WIDE, site)), token


def rename_site(db: Any, site_code: str, name: str) -> dict[str, Any]:
    """修改站点显示名（站点编号是数据目录名，创建后不能改）。"""
    device = find_device(db, SITE_WIDE, site_code)
    if device is None:
        raise LookupError(f"站点 {site_code} 不存在")
    with db.transaction() as connection:
        connection.execute("UPDATE sites SET name = ? WHERE code = ?", (str(name or "").strip(), site_code))
        connection.execute(
            "UPDATE devices SET name = ? WHERE site_code = ? AND station_code = ?",
            (str(name or "").strip(), site_code, SITE_WIDE),
        )
    return _public_device(find_device(db, SITE_WIDE, site_code))


def _resolve_device_row(
    db: Any,
    station_code: str,
    site_code: str,
    *,
    device_pk: int | None = None,
    device_id: str | None = None,
) -> Any | None:
    """定位要操作的那一台设备：优先 device_pk，其次 device_id；都未给时按工站取（多台则抛 ValueError）。"""
    site = _site(site_code)
    if device_pk is not None and int(device_pk) > 0:
        return db.one("SELECT * FROM devices WHERE id = ? AND site_code = ?", (int(device_pk), site))
    if device_id:
        row = db.one("SELECT * FROM devices WHERE device_id = ? AND site_code = ?", (str(device_id), site))
        if row is not None and str(row["station_code"]) == station_code:
            return row
        return row
    rows = db.all("SELECT * FROM devices WHERE site_code = ? AND station_code = ? ORDER BY id", (site, station_code))
    if len(rows) > 1 and station_code != SITE_WIDE:
        raise ValueError(f"工站 {station_code} 下有多台终端设备，请指定要操作的那一台（device_id）")
    return rows[0] if rows else None


def rotate_token(
    db: Any,
    station_code: str,
    site_code: str = "default",
    *,
    unbind: bool = False,
    device_pk: int | None = None,
    device_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    """给指定设备换一个新 token（旧 token 立即失效），返回（设备行、明文 token）。

    ``unbind=True`` 同时解除该行 device_id 的绑定（只影响这一台设备行，不影响同工站其它终端）。
    """
    target = _resolve_device_row(db, station_code, site_code, device_pk=device_pk, device_id=device_id)
    if target is None:
        raise LookupError(f"工站 {station_code} 没有注册设备")
    token = new_token()
    db.execute(
        "UPDATE devices SET token_hash = ?, device_id = CASE WHEN ? THEN NULL ELSE device_id END WHERE id = ?",
        (hash_token(token), 1 if unbind else 0, int(target["id"])),
    )
    row = db.one("SELECT * FROM devices WHERE id = ?", (int(target["id"]),))
    return _public_device(row), token


def set_enabled(
    db: Any,
    station_code: str,
    enabled: bool,
    site_code: str = "default",
    *,
    device_pk: int | None = None,
    device_id: str | None = None,
) -> dict[str, Any]:
    """启用/停用一台设备；停用后它的 token 立即不可用（历史数据与同工站其它设备保留）。"""
    target = _resolve_device_row(db, station_code, site_code, device_pk=device_pk, device_id=device_id)
    if target is None:
        raise LookupError(f"工站 {station_code} 没有注册设备")
    db.execute("UPDATE devices SET enabled = ? WHERE id = ?", (1 if enabled else 0, int(target["id"])))
    row = db.one("SELECT * FROM devices WHERE id = ?", (int(target["id"]),))
    return _public_device(row)


def update_identity(
    db: Any,
    station_code: str,
    site_code: str = "default",
    *,
    device_pk: int | None = None,
    device_id: str | None = None,
    new_station_code: str,
    name: str,
    flow_scope: str = "all",
) -> dict[str, Any]:
    """指派终端身份：改绑定工站 / 别名 / 脚本下发范围（终端在下一个心跳拿到指派）。"""
    if flow_scope not in ("all", "station"):
        raise ValueError("flow_scope 仅支持 all / station")
    target = _resolve_device_row(db, station_code, site_code, device_pk=device_pk, device_id=device_id)
    if target is None:
        raise LookupError(f"工站 {station_code} 没有注册设备")
    db.execute(
        "UPDATE devices SET station_code = ?, name = ?, flow_scope = ? WHERE id = ?",
        (new_station_code, name, flow_scope, int(target["id"])),
    )
    row = db.one("SELECT * FROM devices WHERE id = ?", (int(target["id"]),))
    return _public_device(row)


def find_device(db: Any, station_code: str, site_code: str = "default") -> Any | None:
    """按（站点, 工站编号）取设备行。"""
    return db.one("SELECT * FROM devices WHERE site_code = ? AND station_code = ?", (_site(site_code), station_code))


def list_devices(db: Any, site_code: str | None = None) -> list[dict[str, Any]]:
    """设备列表（不含 token 哈希）；给了站点编号就只列该站点的。"""
    if site_code is None:
        rows = db.all("SELECT * FROM devices ORDER BY site_code, station_code")
    else:
        rows = db.all("SELECT * FROM devices WHERE site_code = ? ORDER BY station_code", (site_code,))
    return [_public_device(row) for row in rows]


def device_from_token(db: Any, token: str | None) -> Any | None:
    """按 Bearer token 查设备；token 为空/不匹配/已停用都返回 None。"""
    if not token:
        return None
    digest = hash_token(token)
    row = db.one("SELECT * FROM devices WHERE token_hash = ? AND enabled = 1", (digest,))
    if row is None:
        return None
    # 查询已经按哈希命中；这里再做一次常量时间比较，避免时序侧信道（哈希本身不是秘密）
    return row if hmac.compare_digest(row["token_hash"], digest) else None


def _public_device(row: Any) -> dict[str, Any]:
    """设备行 → 页面/接口输出（剔除 token_hash）。"""
    return {
        "id": int(row["id"]),
        "station_code": row["station_code"],
        "site_code": row["site_code"],
        "name": row["name"],
        "device_id": row["device_id"] or "",
        "app_version": row["app_version"] or "",
        "last_seen_at": row["last_seen_at"],
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
    }


class HandshakePayload(BaseModel):
    """终端握手请求：终端本地生成的 device_id + 程序版本 + 工站编号（可省略）。"""

    device_id: str = Field(min_length=8, max_length=64)
    app_version: str = Field(default="", max_length=32)
    station_code: str = Field(default="", max_length=64)


def device_dependency(db: Any) -> Any:
    """构造 FastAPI 依赖：从 Authorization: Bearer <token> 解析设备；失败统一 401。"""

    def require_device(authorization: str = Header(default="")) -> Any:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(401, "缺少设备 token（Authorization: Bearer ...）")
        row = device_from_token(db, token.strip())
        if row is None:
            raise HTTPException(401, "设备 token 无效或设备已停用")
        return row

    return require_device


def create_v1_router(ctx: Any, site_default: str = "default") -> APIRouter:
    """构建 /api/v1 设备侧路由（目前只有握手，主数据与数据上行在各自模块追加）。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 设备接口"])
    require_device = device_dependency(ctx.identity)
    db = ctx.identity

    @router.post("/handshake")
    def handshake(payload: HandshakePayload, device: Any = Depends(require_device)) -> dict[str, Any]:
        """终端握手：校验 token、绑定 device_id、返回站点与当前主数据 revision。

        站点接入账号（工站编号为 ``*``）代表整个站点，不校验请求里的工站编号。
        """
        station_code = device["station_code"]
        if station_code != SITE_WIDE and payload.station_code and payload.station_code != station_code:
            raise HTTPException(409, f"token 属于工站 {station_code}，与请求中的 {payload.station_code} 不一致")
        bound = device["device_id"]
        if bound and bound != payload.device_id:
            raise HTTPException(409, "该设备 token 已经绑定到另一台终端，请让管理员重置 token")
        now = utc_now()
        with db.transaction() as connection:
            connection.execute(
                "UPDATE devices SET device_id = ?, app_version = ?, last_seen_at = ? WHERE id = ?",
                (payload.device_id, str(payload.app_version or "")[:32], now, int(device["id"])),
            )
        data = ctx.data_for(device["site_code"])
        latest = data.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")
        return {
            "hub_version": APP_VERSION,
            "station_code": station_code,
            "site_code": device["site_code"] or site_default,
            "device_id": payload.device_id,
            "latest_revision": int(latest["revision"] if latest else 0),
            "server_time": now,
            # 本服务端的固定标识：终端记住它，自动发现服务端时只认这一台
            "hub_id": instance_id(db),
        }

    return router
