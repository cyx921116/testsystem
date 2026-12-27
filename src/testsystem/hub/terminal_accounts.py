"""Hub 统一管理的终端账号：存储、种子与控制台 CRUD（经 master 的 user 实体下发到所有终端）。

与 Hub 控制台自身的 ``users`` 表分开：这里的账号是给**各台生产测试终端**登录用的，
密码以 PBKDF2（盐 + 哈希）存储，下发到终端 ``users`` 表后，终端未接 Hub 也能离线校验口令登录。
角色与功能目录采用终端的 ``auth.FEATURES`` / ``ROLE_DEFAULT_FEATURES``。
"""
from __future__ import annotations

import json
import os
import secrets
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import (
    DEFAULT_ACCOUNTS,
    DEFAULT_USERNAMES,
    FEATURES as TERMINAL_FEATURES,
    ROLE_DEFAULT_FEATURES,
    USERNAME_PATTERN,
    _password_hash,
    _validate_password,
)
from ..utils import json_dumps, utc_now


class TerminalUserCreatePayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=64)
    role: str = "operator"
    password: str = Field(min_length=1, max_length=128)
    features: list[str] | None = None


class TerminalUserFeaturesPayload(BaseModel):
    features: list[str]


class TerminalUserEnabledPayload(BaseModel):
    enabled: bool


class TerminalUserPasswordPayload(BaseModel):
    password: str = Field(min_length=1, max_length=128)


def _role_default_features(role: str) -> list[str]:
    return list(ROLE_DEFAULT_FEATURES.get(role, []))


def public_account(row: Any) -> dict[str, Any]:
    """对外（Hub 页面）输出：剔除口令盐与哈希。"""
    role = str(row["role"])
    if role == "admin":
        features = list(TERMINAL_FEATURES)
    elif row["features"]:
        features = [key for key in json.loads(row["features"]) if key in TERMINAL_FEATURES]
    else:
        features = _role_default_features(role)
    enabled = bool(row["enabled"])
    return {
        "username": row["username"],
        "display_name": row["display_name"],
        "role": role,
        "features": features,
        "enabled": enabled,
        "deletable": (not enabled) and row["username"] not in DEFAULT_USERNAMES,
        "revision": int(row["revision"] or 0),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


#: 预置账号的固定时间戳：必须早于任何一次真实安装/初始化。「终端先装、Hub 后建」的升级现场，
# 终端本地账号（updated_at 更晚）在首次账号快照里凭 hubsync.master._apply_user 的时间戳豁免
# 保留本地口令与登录会话——此前种子用 utc_now() 打时间戳，后建的 Hub 永远比老终端「新」，
# 终端一接入就被踢下线、种子口令静默覆盖本地（第四轮测试 BUG-26）。
SEED_TIMESTAMP = "2026-01-01T00:00:00.000Z"


def seed_terminal_accounts(db: Any) -> int:
    """厂内 Hub 首次初始化时预置 admin/operator（直接落表 revision=0，不占 changes 主数据序号）。"""
    count = int(db.one("SELECT COUNT(*) AS n FROM terminal_accounts")["n"])
    if count > 0:
        return 0
    now = SEED_TIMESTAMP
    inserted = 0
    with db.transaction() as connection:
        for username, display_name, role, env_name, fallback in DEFAULT_ACCOUNTS:
            password = os.getenv(env_name, fallback)
            salt = secrets.token_hex(16)
            cur = connection.execute(
                "INSERT OR IGNORE INTO terminal_accounts(username, display_name, role, features, password_salt, "
                "password_hash, enabled, revision, client_updated_at, created_at, updated_at, deleted_at) "
                "VALUES (?, ?, ?, NULL, ?, ?, 1, 0, ?, ?, ?, NULL)",
                (username, display_name, role, salt, _password_hash(password, salt), now, now, now),
            )
            inserted += int(cur.rowcount or 0)
    return inserted


def _row_upsert_payload(row: Any, **overrides: Any) -> dict[str, Any]:
    features = json.loads(row["features"]) if row["features"] else None
    payload: dict[str, Any] = {
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "features": features,
        "password_salt": row["password_salt"],
        "password_hash": row["password_hash"],
        "enabled": bool(row["enabled"]),
        "updated_at": utc_now(),
    }
    payload.update(overrides)
    if payload.get("password"):
        payload.pop("password_salt", None)
        payload.pop("password_hash", None)
    return payload


def _live_row(db: Any, username: str) -> Any | None:
    return db.one(
        "SELECT * FROM terminal_accounts WHERE username = ? AND deleted_at IS NULL",
        (username.strip(),),
    )


def _require_live_row(db: Any, username: str) -> Any:
    row = _live_row(db, username)
    if row is None:
        raise HTTPException(404, "终端账号不存在")
    return row


def create_terminal_accounts_router(ctx: Any) -> APIRouter:
    """Hub 控制台的终端账号管理接口（仅 Hub admin 可访问，见 features.py _ADMIN_PATHS）。"""
    router = APIRouter(prefix="/api/hub/terminal-users", tags=["Hub 终端账号"])

    def _actor(request: Request) -> str:
        user = getattr(request.state, "user", None) or {}
        return str(user.get("username") or "hub")

    @router.get("")
    def list_accounts() -> list[dict[str, Any]]:
        db = ctx.data_for("")
        rows = db.all("SELECT * FROM terminal_accounts WHERE deleted_at IS NULL ORDER BY role, username")
        return [public_account(r) for r in rows]

    @router.post("", status_code=201)
    def create_account(payload: TerminalUserCreatePayload, request: Request) -> dict[str, Any]:
        db = ctx.data_for("")
        username = payload.username.strip()
        current = db.one("SELECT * FROM terminal_accounts WHERE username = ? AND deleted_at IS NULL", (username,))
        if current is not None:
            raise HTTPException(409, "用户名已存在")
        tomb = db.one("SELECT * FROM terminal_accounts WHERE username = ?", (username,))
        base_rev = int(tomb["revision"] or 0) if tomb is not None else 0
        body: dict[str, Any] = {
            "username": username,
            "display_name": payload.display_name,
            "role": payload.role,
            "password": payload.password,
            "enabled": True,
            "updated_at": utc_now(),
        }
        if payload.features is not None and payload.role != "admin":
            body["features"] = payload.features
        result = ctx.apply(db, "user", username, "upsert", body, base_revision=base_rev, actor=_actor(request))
        row = _require_live_row(db, username)
        assert int(row["revision"]) == int(result["revision"])
        return public_account(row)

    @router.put("/{username}/features")
    def set_features(username: str, payload: TerminalUserFeaturesPayload, request: Request) -> dict[str, Any]:
        db = ctx.data_for("")
        row = _require_live_row(db, username)
        if row["role"] == "admin":
            raise HTTPException(422, "管理员拥有全部功能，无需分配")
        body = _row_upsert_payload(row, features=payload.features)
        ctx.apply(db, "user", row["username"], "upsert", body, base_revision=int(row["revision"]), actor=_actor(request))
        return public_account(_require_live_row(db, username))

    @router.put("/{username}/enabled")
    def set_enabled(username: str, payload: TerminalUserEnabledPayload, request: Request) -> dict[str, Any]:
        db = ctx.data_for("")
        with db.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM terminal_accounts WHERE username = ? AND deleted_at IS NULL", (username,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "终端账号不存在")
            if row["role"] == "admin" and not payload.enabled:
                others = connection.execute(
                    "SELECT COUNT(*) AS n FROM terminal_accounts WHERE role = 'admin' AND enabled = 1 "
                    "AND deleted_at IS NULL AND username <> ?",
                    (row["username"],),
                ).fetchone()["n"]
                if int(others) < 1:
                    raise HTTPException(422, "至少需要保留一个可用的管理员终端账号")
            base_rev = int(row["revision"])
        body = _row_upsert_payload(row, enabled=payload.enabled)
        ctx.apply(db, "user", row["username"], "upsert", body, base_revision=base_rev, actor=_actor(request))
        return public_account(_require_live_row(db, username))

    @router.put("/{username}/password")
    def reset_password(username: str, payload: TerminalUserPasswordPayload, request: Request) -> dict[str, str]:
        _validate_password(payload.password)
        db = ctx.data_for("")
        row = _require_live_row(db, username)
        body = _row_upsert_payload(row, password=payload.password)
        ctx.apply(db, "user", row["username"], "upsert", body, base_revision=int(row["revision"]), actor=_actor(request))
        return {"message": "密码已重置并下发到各终端"}

    @router.delete("/{username}")
    def delete_account(username: str, request: Request) -> dict[str, Any]:
        db = ctx.data_for("")
        row = _require_live_row(db, username)
        if row["enabled"]:
            raise HTTPException(422, "启用中的账号不能删除，请先停用")
        if username in DEFAULT_USERNAMES:
            raise HTTPException(422, "内置默认账号不能删除，只能停用")
        ctx.apply(db, "user", username, "delete", {}, base_revision=int(row["revision"]), actor=_actor(request))
        return {"message": "账号已删除并同步到各终端", "username": username}

    return router


def create_terminal_user_features_route() -> APIRouter:
    router = APIRouter(prefix="/api/hub", tags=["Hub 终端账号"])

    @router.get("/terminal-user-features")
    def features() -> dict[str, Any]:
        return {
            "features": [{"key": key, "label": label} for key, label in TERMINAL_FEATURES.items()],
            "role_defaults": ROLE_DEFAULT_FEATURES,
        }

    return router
