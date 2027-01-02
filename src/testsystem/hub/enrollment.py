"""终端自助接入：终端凭接入码（或在开放模式下直接）自己登记，换回它的设备 token。

以前每台终端都要管理员在「终端管理」登记、复制一次性 token，再到终端上粘贴。现在管理员只设置一次：

- **接入方式**（settings 表的 ``enrollment``）：``off`` 关闭（缺省，只能手动登记）/ ``open`` 开放接入
  （能访问到服务端的终端直接登记，不需要任何码）/ ``code`` 接入码；
- **接入码**（``enroll_codes`` 表，只存哈希，明文只在生成时返回一次）：通用接入码全厂共用，任何工站编号
  都能用；专属接入码只为一个工站编号生成，一码只给一台终端——第一次被谁使用就记下它的 device_id，
  之后只有它还能用这个码重新接入。

登记规则（终端调 ``POST /api/v1/enroll``）：

- 终端用自己的工站编号 + 本机 device_id 登记：按本机 device_id 认设备行（已有这行就换发它自己的 token），
  没有则认领未绑定占位行或新建独立设备行；同一工站编号允许多台电脑各自独立接入并存，互不顶替互不挤下线；
- 已停用的终端（按本机 device_id 对应的那一行判定）任何方式都不能自助接入；停用只影响那一台设备；
- 专属接入码 ``scope='station'`` 仍只归第一次使用它的那一个 device_id（一码一机凭据语义不变），
  但凭它接入新电脑时不再踢掉同工站其它已在运行的电脑；
- 接入码不对这类失败按来源地址限流（复用登录限流 ``LoginThrottle``）；“工站编号被占用”“终端被停用”
  是等管理员处理的状态，不计入失败次数；
- 每次接入（成功或被拒）记一条操作日志（操作名「终端自助接入」）。只有一种情况不重复记：等管理员处理的
  那类被拒，同一终端同一原因 ``REJECT_LOG_REPEAT_S`` 秒内只记第一条（终端每分钟重试一次，没人管的话
  一天能记一千多条，见 ``RejectionMemory``）。

token 的生成、哈希、绑定与校验都在 devices.py：自助接入只是多了一条发 token 的路径，终端之后照常用 token。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..utils import _utc_text, utc_now
from ..version import APP_VERSION
from . import devices as device_service
from .audit import write as write_audit
from .config import site_code

SETTING_KEY = "enrollment"
MODES = ("off", "open", "code")
DEFAULT_SETTINGS: dict[str, Any] = {"mode": "off", "discovery": False}
#: 接入码用的字符：去掉 0/O、1/I/L 这些念出来、抄出来容易看错的
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_GROUPS = 4
CODE_GROUP_LENGTH = 4
#: 专属接入码默认多少天内没用就失效（通用接入码长期有效，直到重新生成或关闭）
DEFAULT_CODE_DAYS = 30
#: 操作日志里的操作名与角色
AUDIT_ACTION = "终端自助接入"
AUDIT_ROLE = "终端"
#: 限流用的“账号名”：与登录账号共用一张表，用一个登录时不会出现的名字
THROTTLE_KEY = "<终端自助接入>"
#: 等管理员处理的那些被拒（不计入失败次数的）：同一终端同一原因这么久之内只记第一条操作日志
REJECT_LOG_REPEAT_S = 600.0


# ---------- 设置 ----------


def load_settings(db: Any) -> dict[str, Any]:
    """自助接入设置：默认值 + 已保存值（模式不认识时按关闭处理）。"""
    stored = db.setting(SETTING_KEY, None)
    settings = {**DEFAULT_SETTINGS, **(stored if isinstance(stored, dict) else {})}
    if settings.get("mode") not in MODES:
        settings["mode"] = "off"
    settings["discovery"] = bool(settings.get("discovery"))
    return settings


def save_settings(db: Any, *, mode: str | None = None, discovery: bool | None = None) -> dict[str, Any]:
    """改自助接入设置：没传的项保留原值。"""
    settings = load_settings(db)
    if mode is not None:
        settings["mode"] = mode
    if discovery is not None:
        settings["discovery"] = bool(discovery)
    settings["updated_at"] = utc_now()
    db.save_setting(SETTING_KEY, settings)
    return settings


# ---------- 接入码 ----------


def normalize_code(value: Any) -> str:
    """接入码不分大小写，空格和连字符可有可无：页面上粘贴进来什么样都认。"""
    return "".join(character for character in str(value or "").upper() if character not in " -_")


def new_code() -> str:
    """生成一个新的接入码，形如 ``7KPT-9XRD-2MWF-QHBN``（31^16 ≈ 8.5e23 种）。"""
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_GROUPS * CODE_GROUP_LENGTH))
    return "-".join(raw[start:start + CODE_GROUP_LENGTH] for start in range(0, len(raw), CODE_GROUP_LENGTH))


def hash_code(code: Any) -> str:
    """接入码的存储形式：规范化后的 SHA-256；前面加一段前缀，和设备 token 的哈希撞不到一起。"""
    return hashlib.sha256(f"enroll:{normalize_code(code)}".encode("utf-8")).hexdigest()


def _valid_station(station: str) -> bool:
    station = str(station or "").strip()
    return bool(station) and station != device_service.SITE_WIDE


def global_code(db: Any) -> Any | None:
    """当前有效的通用接入码（没有就是 None）。"""
    return db.one("SELECT * FROM enroll_codes WHERE scope = 'global' AND enabled = 1 ORDER BY id DESC LIMIT 1")


def station_codes(db: Any) -> list[Any]:
    """发出去的专属接入码（新的在前，含已作废 / 已过期的，页面要列出来）。"""
    return db.all("SELECT * FROM enroll_codes WHERE scope = 'station' ORDER BY id DESC")


def code_info(row: Any) -> dict[str, Any]:
    """接入码行 → 页面输出（不含哈希，更不含明文）。"""
    expired = bool(row["expires_at"]) and str(row["expires_at"]) <= utc_now()
    return {
        "id": int(row["id"]),
        "scope": row["scope"],
        "station_code": row["station_code"],
        "note": row["note"] or "",
        "enabled": bool(row["enabled"]) and not expired,
        "expired": expired,
        "expires_at": row["expires_at"],
        "uses": int(row["uses"] or 0),
        "device_id": row["device_id"] or "",
        "created_by": row["created_by"] or "",
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"],
    }


def issue_global_code(db: Any, *, username: str = "") -> str:
    """生成新的通用接入码并作废旧的；明文只在这里返回一次。"""
    code = new_code()
    now = utc_now()
    with db.transaction() as connection:
        connection.execute("UPDATE enroll_codes SET enabled = 0 WHERE scope = 'global' AND enabled = 1")
        connection.execute(
            "INSERT INTO enroll_codes(code_hash, scope, created_by, created_at) VALUES (?, 'global', ?, ?)",
            (hash_code(code), str(username or "")[:64], now),
        )
    return code


def issue_station_code(db: Any, station_code: str, *, note: str = "", days: int = DEFAULT_CODE_DAYS,
                       username: str = "") -> tuple[dict[str, Any], str]:
    """为一个工站编号生成专属接入码；返回（接入码信息、明文）。工站编号为空或保留字时抛 ValueError。"""
    station = str(station_code or "").strip()
    if not _valid_station(station):
        raise ValueError("工站编号不能为空")
    code = new_code()
    now = datetime.now(UTC)
    db.execute(
        "INSERT INTO enroll_codes(code_hash, scope, station_code, note, expires_at, created_by, created_at) "
        "VALUES (?, 'station', ?, ?, ?, ?, ?)",
        (
            hash_code(code), station, str(note or "").strip()[:120],
            _utc_text(now + timedelta(days=max(1, min(365, int(days))))), str(username or "")[:64], _utc_text(now),
        ),
    )
    return code_info(db.one("SELECT * FROM enroll_codes WHERE code_hash = ?", (hash_code(code),))), code


def revoke_code(db: Any, code_id: int) -> dict[str, Any] | None:
    """作废一个接入码（专属码按 id；通用码也是表里的一行）。不存在返回 None。"""
    row = db.one("SELECT * FROM enroll_codes WHERE id = ?", (int(code_id),))
    if row is None:
        return None
    db.execute("UPDATE enroll_codes SET enabled = 0 WHERE id = ?", (int(code_id),))
    return code_info(db.one("SELECT * FROM enroll_codes WHERE id = ?", (int(code_id),)))


def revoke_global_code(db: Any) -> None:
    """作废当前的通用接入码（已接入的终端不受影响，它们手里是 token）。"""
    db.execute("UPDATE enroll_codes SET enabled = 0 WHERE scope = 'global' AND enabled = 1")


def describe(db: Any) -> dict[str, Any]:
    """控制台用的全貌：接入方式、通用接入码的状态、发出去的专属接入码。不含任何明文。"""
    settings = load_settings(db)
    current = global_code(db)
    return {
        "mode": settings["mode"],
        "discovery": settings["discovery"],
        "updated_at": settings.get("updated_at") or "",
        "global_code": code_info(current) if current is not None else None,
        "station_codes": [code_info(row) for row in station_codes(db)],
    }


# ---------- 终端登记 ----------


class EnrollPayload(BaseModel):
    """终端自助接入的请求。``code`` 在接入码方式下必填，开放接入下可以不带。"""

    code: str = Field(default="", max_length=200)
    station_code: str = Field(min_length=1, max_length=64)
    device_id: str = Field(min_length=8, max_length=64)
    app_version: str = Field(default="", max_length=32)
    name: str = Field(default="", max_length=120)


class EnrollDenied(Exception):
    """接入被拒：``status`` 是要返回的状态码，``counted`` 表示是否计入来源地址的失败次数。"""

    def __init__(self, status: int, message: str, *, code: str = "", counted: bool = False, detail: Any = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.counted = counted
        self.detail = detail or {}


def _admit(db: Any, settings: dict[str, Any], payload: EnrollPayload, station: str) -> Any | None:
    """看这次请求带不带得进来：返回命中的接入码行（开放接入时是 None），不合格抛 EnrollDenied。"""
    if settings["mode"] == "off":
        raise EnrollDenied(403, "主服务端没有开放终端自助接入：请管理员在「终端管理」里选择接入方式，或手动登记这台终端")
    if settings["mode"] == "open":
        return None
    if not normalize_code(payload.code):
        raise EnrollDenied(403, "主服务端要求接入码：请在「数据同步」页填写接入码（向管理员索取）")
    digest = hash_code(payload.code)
    row = db.one("SELECT * FROM enroll_codes WHERE code_hash = ?", (digest,))
    if row is None or not hmac.compare_digest(str(row["code_hash"]), digest):
        raise EnrollDenied(403, "接入码不正确", counted=True)
    if not row["enabled"] or (row["expires_at"] and str(row["expires_at"]) <= utc_now()):
        raise EnrollDenied(403, "接入码已失效（已作废、已过期，或管理员重新生成过）", counted=True)
    if row["scope"] != "station":
        return row
    if row["station_code"] != station:
        raise EnrollDenied(403, f"这个接入码只能用于工站 {row['station_code']}，请核对本机的工站编号", counted=True)
    if row["device_id"] and row["device_id"] != payload.device_id.strip():
        raise EnrollDenied(403, "这个接入码已经被另一台终端使用了，请向管理员要一个新的", counted=True)
    return row


class RejectionMemory:
    """记住最近记过日志的“等管理员处理”类被拒（不计入失败次数的那些：被停用、工站编号被占用、还没开放自助接入…）。

    被拒的终端每分钟重试一次，一台没人管的终端（停用了还开着、编号填重了一直没改）每次都记一条操作日志的话
    一天就是一千多条，把「操作日志」刷满。同一终端同一原因在 ``window`` 秒内只记第一条；接入成功、换了原因照常记。
    只在内存里记：服务重启后最多多记一条，无所谓。
    """

    def __init__(self, window: float = REJECT_LOG_REPEAT_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.window = window
        self._clock = clock
        self._seen: dict[tuple[str, str], float] = {}

    def seen_recently(self, device_id: str, reason: str) -> bool:
        """这台终端这个原因是不是刚记过。"""
        last = self._seen.get((device_id, reason))
        return last is not None and self._clock() - last < self.window

    def note(self, device_id: str, reason: str) -> None:
        """记下了这条被拒的日志；顺手清掉过期的。"""
        now = self._clock()
        self._seen = {key: at for key, at in self._seen.items() if now - at < self.window}
        self._seen[(device_id, reason)] = now

    def forget(self, device_id: str) -> None:
        """这台终端接入成功了：之后再被拒要重新记。"""
        self._seen = {key: at for key, at in self._seen.items() if key[0] != device_id}


def enroll(
    db: Any, payload: EnrollPayload, *, ip: str = "", throttle: Any = None, site: str = "",
    memory: RejectionMemory | None = None,
) -> dict[str, Any]:
    """终端自助登记：返回 ``{token, device, hub_id, …}``；被拒抛 EnrollDenied，并记一条操作日志。

    ``memory`` 给了的话，等管理员处理的那类被拒不重复记日志（见 ``RejectionMemory``）。
    """
    site = site or site_code()
    station = payload.station_code.strip()
    device_id = payload.device_id.strip()
    settings = load_settings(db)
    if not _valid_station(station):
        raise EnrollDenied(422, "工站编号不能为空")
    if throttle is not None:
        throttle.guard(ip, THROTTLE_KEY, subject="接入码错误次数过多（含已失效、与工站不匹配的接入码）")
    token = device_service.new_token()
    token_hash = device_service.hash_token(token)
    now = utc_now()
    created = False
    replaced = ""
    try:
        grant = _admit(db, settings, payload, station)
        with db.transaction() as connection:
            # 按本机 device_id 认设备行：同一台电脑重复接入只换它自己那行的 token；
            # 同工站编号下的其它电脑（不同 device_id）各自保留独立设备行与 token，互不顶替、互不挤下线
            existing = connection.execute(
                "SELECT * FROM devices WHERE device_id = ? AND station_code <> ? ORDER BY id LIMIT 1",
                (device_id, device_service.SITE_WIDE),
            ).fetchone()
            if existing is not None and not existing["enabled"]:
                raise EnrollDenied(403, f"工站 {station} 的终端已被管理员停用，不能自助接入")
            if existing is not None:
                device_pk = int(existing["id"])
                connection.execute(
                    "UPDATE devices SET token_hash = ?, station_code = ?, app_version = ?, last_seen_at = ?, "
                    "name = CASE WHEN ? <> '' THEN ? ELSE name END WHERE id = ?",
                    (token_hash, station, str(payload.app_version or "")[:32], now,
                     str(payload.name or "").strip(), str(payload.name or "").strip(), device_pk),
                )
                created = False
            else:
                # 优先认领该工站下管理员预建的未绑定占位行；没有就新建一台设备行
                placeholder = connection.execute(
                    "SELECT * FROM devices WHERE site_code = ? AND station_code = ? "
                    "AND (device_id IS NULL OR device_id = '') ORDER BY id LIMIT 1",
                    (site, station),
                ).fetchone()
                if placeholder is not None:
                    device_pk = int(placeholder["id"])
                    connection.execute(
                        "UPDATE devices SET device_id = ?, token_hash = ?, app_version = ?, last_seen_at = ? WHERE id = ?",
                        (device_id, token_hash, str(payload.app_version or "")[:32], now, device_pk),
                    )
                    created = False
                else:
                    cur = connection.execute(
                        "INSERT INTO devices(station_code, site_code, name, device_id, token_hash, app_version, "
                        "last_seen_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (station, site, str(payload.name or "").strip(), device_id, token_hash,
                         str(payload.app_version or "")[:32], now, now),
                    )
                    device_pk = int(cur.lastrowid)
                    created = True
            if grant is not None:
                # 通用接入码谁都能用，不记是哪台终端；专属接入码仍只归第一次用它的那一台 device_id
                connection.execute(
                    "UPDATE enroll_codes SET uses = uses + 1, last_used_at = ?, "
                    "device_id = CASE WHEN scope = 'station' THEN COALESCE(device_id, ?) ELSE device_id END WHERE id = ?",
                    (now, device_id, int(grant["id"])),
                )
    except EnrollDenied as denied:
        if denied.counted and throttle is not None:
            throttle.record(success=False, ip=ip, username=THROTTLE_KEY)
        # 等管理员处理的那类被拒、这台终端这个原因刚记过：不再重复记
        repeated = memory is not None and not denied.counted and memory.seen_recently(device_id, denied.message)
        if not repeated:
            _audit(db, station=station, device_id=device_id, ip=ip, success=False, mode=settings["mode"],
                   detail={"reason": denied.message, "code": denied.code})
            if memory is not None and not denied.counted:
                memory.note(device_id, denied.message)
        raise
    if throttle is not None:
        throttle.record(success=True, ip=ip, username=THROTTLE_KEY)
    if memory is not None:
        memory.forget(device_id)
    _audit(
        db, station=station, device_id=device_id, ip=ip, success=True, mode=settings["mode"],
        detail={
            "via": "专属接入码" if grant is not None and grant["scope"] == "station"
            else ("通用接入码" if grant is not None else "开放接入"),
            "new": created,
            "replaced": replaced if replaced and replaced != device_id else "",
        },
    )
    row = db.one("SELECT * FROM devices WHERE id = ?", (device_pk,))
    return {
        "token": token,
        "device": device_service._public_device(row),
        "hub_version": APP_VERSION,
        "hub_id": device_service.instance_id(db),
        "server_time": now,
        "created": created,
    }


def _audit(db: Any, *, station: str, device_id: str, ip: str, success: bool, mode: str, detail: dict[str, Any]) -> None:
    """把一次接入尝试记进操作日志：管理员在「操作日志」里能看到谁接入了、谁被拒了、为什么。"""
    write_audit(
        db, action=AUDIT_ACTION, username=f"终端 {station}"[:64], role=AUDIT_ROLE, ip=ip, target=station,
        detail={"device_id": device_id, "mode": mode, **detail}, success=success,
    )


# ---------- 接口 ----------


class EnrollmentSettingsPayload(BaseModel):
    """改自助接入设置：只改传了的项。"""

    mode: Literal["off", "open", "code"] | None = None
    discovery: bool | None = None


class StationCodePayload(BaseModel):
    """为一个工站编号生成专属接入码。"""

    station_code: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=120)
    days: int = Field(default=DEFAULT_CODE_DAYS, ge=1, le=365)


def _client_ip(request: Request) -> str:
    client = request.client
    return str(client.host) if client is not None else ""


def create_device_router(ctx: Any, throttle: Any = None) -> APIRouter:
    """终端侧的自助接入接口（不需要 token，靠接入码或开放接入）。云端汇总服务不提供：终端只连厂内 Hub。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 设备接口"])
    db = ctx.identity
    memory = RejectionMemory()

    @router.post("/enroll")
    def enroll_terminal(payload: EnrollPayload, request: Request) -> dict[str, Any]:
        """终端自助接入：凭接入码（或开放模式下直接）用自己的工站编号登记，换回这台终端的 token。"""
        if ctx.cloud:
            raise HTTPException(403, "云端汇总服务不接受终端接入：测试终端连接厂内的主数据服务端")
        try:
            return enroll(db, payload, ip=_client_ip(request), throttle=throttle, memory=memory)
        except EnrollDenied as denied:
            # 统一成 {message, code, …}：终端要按 code（如 station_taken）决定给操作工看哪句提示、要不要等管理员
            raise HTTPException(
                denied.status, {"message": denied.message, "code": denied.code, **denied.detail}
            ) from denied

    return router


def create_console_router(ctx: Any) -> APIRouter:
    """控制台的管理接口（仅厂内 Hub；需 ``terminals`` 功能，默认仅管理员、可由管理员分配）。"""
    router = APIRouter(prefix="/api/hub/enrollment", tags=["Hub 终端自助接入"])
    db = ctx.identity

    def overview() -> dict[str, Any]:
        """自助接入的全貌 + 自动发现是否真的在监听（页面改完设置后拿到的也是这一份）。"""
        state = describe(db)
        # 自动发现开着但 UDP 口没监听上（端口被占、被防火墙或杀毒软件拦了），页面上要能看出来
        listener = ctx.discovery.status() if ctx.discovery is not None else {
            "listening": False, "port": 0, "error": "", "local_only": False, "advertise_url": "",
        }
        state["discovery_listening"] = bool(listener["listening"])
        state["discovery_port"] = int(listener["port"])
        state["discovery_error"] = str(listener["error"])
        # 网页服务只监听本机地址：局域网里的终端发现不了它，页面上要说清楚
        state["discovery_local_only"] = bool(listener["local_only"])
        # 配置里写死的对外网址（Docker 部署）：应答里报的是它，不是本机地址
        state["discovery_url"] = str(listener["advertise_url"])
        return state

    @router.get("")
    def read() -> dict[str, Any]:
        """自助接入的全貌：接入方式、自动发现开关、通用接入码的状态、发出去的专属接入码（不含明文）。"""
        return overview()

    @router.put("")
    def update(payload: EnrollmentSettingsPayload, request: Request) -> dict[str, Any]:
        """改接入方式 / 自动发现开关。"""
        save_settings(db, mode=payload.mode, discovery=payload.discovery)
        if payload.discovery is not None and ctx.discovery is not None:
            ctx.discovery.reload()
        return overview()

    @router.post("")
    def generate_global(request: Request) -> dict[str, Any]:
        """生成（或重新生成）通用接入码并切到接入码方式。明文只在这次响应里出现；旧码立即作废。"""
        code = issue_global_code(db, username=str(request.state.user.get("username") or ""))
        save_settings(db, mode="code")
        # 字段不叫 code：操作日志中间件会从响应里摘 code 当“操作对象”记下来，明文接入码不能进日志
        return {**overview(), "enroll_code": code}

    @router.delete("")
    def close() -> dict[str, Any]:
        """关闭终端自助接入：方式改为关闭，通用接入码作废。已接入的终端不受影响。"""
        revoke_global_code(db)
        save_settings(db, mode="off")
        return overview()

    @router.post("/codes", status_code=201)
    def generate_station(payload: StationCodePayload, request: Request) -> dict[str, Any]:
        """为一个工站编号生成专属接入码（接入方式会切到接入码）。明文只在这次响应里出现。"""
        try:
            item, code = issue_station_code(
                db, payload.station_code, note=payload.note, days=payload.days,
                username=str(request.state.user.get("username") or ""),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        save_settings(db, mode="code")
        return {"item": item, "enroll_code": code, "mode": "code"}

    @router.delete("/codes/{code_id}")
    def revoke(code_id: int) -> dict[str, Any]:
        """作废一个专属接入码。"""
        item = revoke_code(db, code_id)
        if item is None:
            raise HTTPException(404, "这个接入码不存在")
        return item

    return router
