"""认证与账号权限：口令哈希、签名会话 Cookie、角色（管理员/工程师/操作工）与账号管理 API。

安全设计：
- 口令使用 PBKDF2-HMAC-SHA256（24 万次迭代 + 随机盐）存储，永不保存明文；
- 会话令牌为自包含的 ``payload.signature`` 结构（类 JWT 的精简实现），
  HMAC-SHA256 签名，有效期 12 小时；
- 令牌携带 ``session_version``，改密/重置/停用时递增版本号，旧令牌立即失效；
- 每次服务启动轮换签名密钥（auth_secret），重启后所有已签发 Cookie 失效，
  强制全员重新登录（产线共用终端的安全策略）；
- 角色分 admin / engineer / operator 三种：admin 拥有全部功能与账号管理；
  engineer / operator 的功能（页面模块）由管理员按账号分配（users.features），
  未分配时按角色默认功能生效，接口级裁决由 app.py 的认证中间件统一执行。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .config import login_hints_enabled, secure_cookie as config_secure_cookie
from .utils import json_dumps, utc_now

if TYPE_CHECKING:
    from .database import Database


SESSION_COOKIE = "pilot_session"          # 会话 Cookie 名称
SESSION_SECONDS = 12 * 60 * 60            # 会话有效期：12 小时
USERNAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,31}$")
ROLES = {"admin", "engineer", "operator"}

#: 可分配的功能（页面模块）目录：键与前端导航/中间件裁决共用，账号权限页不开放分配
FEATURES: dict[str, str] = {
    "production": "生产测试",
    "scripts": "流程编排",
    "protocols": "通讯配置",
    "manual": "手动控制",
    "firmware": "固件烧录",
    "flash": "烧录台",
    "mes": "MES 集成",
    "reports": "报告中心",
    "aging": "老化测试",
}

#: 各角色的默认功能（users.features 为 NULL 时生效）：操作工保持最小生产闭环
#: （生产测试与老化测试都是产线执行类功能），工程师默认开放技术调试类功能（不含 MES 集成与账号管理）
ROLE_DEFAULT_FEATURES: dict[str, list[str]] = {
    "operator": ["production", "reports", "aging"],
    "engineer": ["production", "reports", "aging", "scripts", "protocols", "manual", "firmware", "flash"],
}

#: 默认账号：(用户名, 显示名, 角色, 初始密码环境变量名, 初始密码)。初始化时写入；
#: 登录页只在某个账号的密码仍是初始值时才提示它（见 AuthService.login_hints；
#: 可用 security.login_hints 配置整体关闭，联网部署建议关）。
DEFAULT_ACCOUNTS: tuple[tuple[str, str, str, str, str], ...] = (
    ("admin", "系统管理员", "admin", "TESTSYSTEM_ADMIN_PASSWORD", "admin123"),
    ("operator", "生产操作工", "operator", "TESTSYSTEM_OPERATOR_PASSWORD", "operator123"),
)
LOGIN_HINTS_TTL_S = 30.0  # 登录页提示的缓存时长：免登录接口，别让人刷着算口令哈希


def _b64encode(value: bytes) -> str:
    """URL 安全 Base64 编码并去掉填充（令牌更短，且可直接放入 Cookie）。"""
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    """补齐填充后解码，与 _b64encode 互逆。"""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _password_hash(password: str, salt: str) -> str:
    """PBKDF2-HMAC-SHA256 口令哈希（24 万次迭代），盐为十六进制字符串。"""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 240_000)
    return digest.hex()


def _default_password(username: str, password: str) -> bool:
    """这对账号密码是否仍是某个默认账号的初始密码。"""
    for default_name, _display_name, _role, env_name, fallback in DEFAULT_ACCOUNTS:
        if default_name == username and hmac.compare_digest(password, os.getenv(env_name, fallback)):
            return True
    return False


def _validate_password(password: str) -> None:
    """口令长度校验（8~128 位），不满足时抛 422。"""
    if not 8 <= len(password) <= 128:
        raise HTTPException(422, "密码长度必须为 8~128 位")


class AuthService:
    """账号与会话服务：初始化默认账号、登录校验、令牌签发/校验、账号管理。"""

    def __init__(self, database: Database):
        """绑定数据库实例；audit_hook 由 app.py 接到操作日志（记录登录成功/失败），没接时不记录。"""
        self.db = database
        self.audit_hook: Callable[..., None] | None = None
        self._login_hints: tuple[float, list[dict[str, Any]]] | None = None  # (过期时刻, 提示列表)

    def record_login(self, username: str, success: bool, ip: str = "", role: str = "") -> None:
        """把一次登录尝试记进操作日志（不含密码）。"""
        if self.audit_hook is not None:
            self.audit_hook(
                action="登录" if success else "登录失败", username=username, role=role, ip=ip, target=username,
                detail={"ip": ip}, status_code=200 if success else 401, success=success,
            )

    def initialize(self) -> None:
        """写入默认账号（admin/operator，可用环境变量覆盖初始密码），并轮换会话签名密钥。"""
        now = utc_now()
        with self.db.transaction() as connection:
            for username, display_name, role, env_name, fallback in DEFAULT_ACCOUNTS:
                password = os.getenv(env_name, fallback)
                salt = secrets.token_hex(16)
                connection.execute(
                    "INSERT OR IGNORE INTO users(username, display_name, role, password_salt, password_hash, "
                    "enabled, session_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?)",
                    (username, display_name, role, salt, _password_hash(password, salt), now, now),
                )
        # 每次服务启动都轮换会话签名密钥：重启后此前签发的所有登录 Cookie 立即失效，
        # 强制全员重新登录（产线共用终端的安全策略）。密钥仍持久化在 settings 表中，
        # 供本次运行期间签发/校验 Cookie 使用。
        self.db.save_setting("auth_secret", secrets.token_urlsafe(48))

    def _secret(self) -> bytes:
        """读取会话签名密钥；缺失时（异常场景）即时生成并持久化。"""
        secret = self.db.setting("auth_secret")
        if not secret:
            secret = secrets.token_urlsafe(48)
            self.db.save_setting("auth_secret", secret)
        return str(secret).encode("utf-8")

    def _public_user(self, row: Any) -> dict[str, Any]:
        """输出给前端的用户信息（剔除口令哈希、盐、会话版本等敏感字段）。

        features 为生效功能列表：admin 恒为全部功能；其余角色取 users.features
        （JSON 数组），未分配（NULL）时回退到角色默认功能。
        """
        if row["role"] == "admin":
            features = list(FEATURES)
        elif row["features"]:
            features = [key for key in json.loads(row["features"]) if key in FEATURES]
        else:
            features = list(ROLE_DEFAULT_FEATURES.get(row["role"], []))
        return {
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "features": features,
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        """登录校验：账号存在且启用、口令哈希匹配（常数时间比较防时序攻击）。"""
        row = self.db.one("SELECT * FROM users WHERE username = ?", (username.strip(),))
        if row is None or not row["enabled"]:
            return None
        candidate = _password_hash(password, row["password_salt"])
        if not hmac.compare_digest(candidate, row["password_hash"]):
            return None
        user = self._public_user(row)
        if _default_password(row["username"], password):
            user["default_password"] = True  # 仍在用初始密码：前端提醒尽快修改
        return user

    def login_hints(self) -> list[dict[str, Any]]:
        """仍在使用初始密码、且未被停用的默认账号（登录页快捷填充用）。

        每个默认账号要算一次口令哈希，所以把结果缓存一小会儿；改密/重置/停用后缓存作废。
        联网部署（跨网段/非可信网络）应通过 security.login_hints 配置关闭：未登录的
        浏览器也能调这个接口，开着等于把初始密码主动告诉局域网里的任何人。
        """
        if not login_hints_enabled():
            return []
        now = time.monotonic()
        if self._login_hints is not None and now < self._login_hints[0]:
            return self._login_hints[1]
        hints: list[dict[str, Any]] = []
        for username, display_name, role, env_name, fallback in DEFAULT_ACCOUNTS:
            row = self.db.one("SELECT password_salt, password_hash, enabled FROM users WHERE username = ?", (username,))
            if row is None or not row["enabled"]:
                continue
            password = os.getenv(env_name, fallback)
            if hmac.compare_digest(_password_hash(password, row["password_salt"]), row["password_hash"]):
                hints.append({"username": username, "display_name": display_name, "role": role, "password": password})
        self._login_hints = (now + LOGIN_HINTS_TTL_S, hints)
        return hints

    def issue_token(self, username: str) -> str:
        """签发会话令牌：payload（用户、会话版本、签发/过期时间）+ HMAC-SHA256 签名。"""
        row = self.db.one("SELECT * FROM users WHERE username = ? AND enabled = 1", (username,))
        if row is None:
            raise HTTPException(401, "账号不存在或已停用")
        payload = {
            "sub": username,
            "sv": row["session_version"],
            "iat": int(time.time()),
            "exp": int(time.time()) + SESSION_SECONDS,
        }
        encoded = _b64encode(json_dumps(payload).encode("utf-8"))
        signature = _b64encode(hmac.new(self._secret(), encoded.encode("ascii"), hashlib.sha256).digest())
        return f"{encoded}.{signature}"

    def user_from_token(self, token: str | None) -> dict[str, Any] | None:
        """校验令牌并返回用户：签名合法、未过期、账号仍启用且会话版本一致，任一不满足即无效。"""
        if not token or token.count(".") != 1:
            return None
        try:
            encoded, signature = token.split(".", 1)
            expected = _b64encode(hmac.new(self._secret(), encoded.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(signature, expected):
                return None
            payload = json.loads(_b64decode(encoded))
            if int(payload["exp"]) <= int(time.time()):
                return None
            row = self.db.one("SELECT * FROM users WHERE username = ? AND enabled = 1", (payload["sub"],))
            if row is None or int(payload["sv"]) != row["session_version"]:
                return None
            return self._public_user(row)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def list_users(self) -> list[dict[str, Any]]:
        """账号列表（管理员按角色+用户名排序）。"""
        return [self._public_user(row) for row in self.db.all("SELECT * FROM users ORDER BY role, username")]

    @staticmethod
    def _validate_features(features: list[str]) -> list[str]:
        """校验功能分配列表：键必须在功能目录内；去重并保持目录顺序。"""
        unknown = [key for key in features if key not in FEATURES]
        if unknown:
            raise HTTPException(422, f"未知功能：{'、'.join(unknown)}")
        return [key for key in FEATURES if key in features]

    def create_user(
        self,
        username: str,
        display_name: str,
        role: str,
        password: str,
        features: list[str] | None = None,
    ) -> dict[str, Any]:
        """创建账号：校验用户名格式、显示名、角色与口令强度；重名返回 409。

        features 为 None 时按角色默认功能；显式传入（含空列表）则按分配值存储。
        """
        username = username.strip()
        display_name = display_name.strip()
        if not USERNAME_PATTERN.fullmatch(username):
            raise HTTPException(422, "用户名需以字母开头，2~32 位，仅含字母、数字、点、下划线或连字符")
        if not display_name or len(display_name) > 64:
            raise HTTPException(422, "显示名称不能为空且不能超过 64 个字符")
        if role not in ROLES:
            raise HTTPException(422, "角色仅支持 admin、engineer 或 operator")
        _validate_password(password)
        if self.db.one("SELECT 1 FROM users WHERE username = ?", (username,)):
            raise HTTPException(409, "用户名已存在")
        stored_features = None if features is None or role == "admin" else json_dumps(self._validate_features(features))
        salt = secrets.token_hex(16)
        now = utc_now()
        self.db.execute(
            "INSERT INTO users(username, display_name, role, features, password_salt, password_hash, enabled, "
            "session_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?)",
            (username, display_name, role, stored_features, salt, _password_hash(password, salt), now, now),
        )
        row = self.db.one("SELECT * FROM users WHERE username = ?", (username,))
        return self._public_user(row)

    def set_features(self, username: str, features: list[str]) -> dict[str, Any]:
        """管理员为工程师/操作工分配功能：立即生效（中间件逐请求读取用户功能）。"""
        row = self.db.one("SELECT * FROM users WHERE username = ?", (username,))
        if row is None:
            raise HTTPException(404, "用户不存在")
        if row["role"] == "admin":
            raise HTTPException(422, "管理员拥有全部功能，无需分配")
        validated = self._validate_features(features)
        self.db.execute(
            "UPDATE users SET features = ?, updated_at = ? WHERE username = ?",
            (json_dumps(validated), utc_now(), username),
        )
        return self._public_user(self.db.one("SELECT * FROM users WHERE username = ?", (username,)))

    def set_enabled(self, username: str, enabled: bool, current_username: str) -> dict[str, Any]:
        """启用/停用账号：不能停用自己，且至少保留一个可用管理员；变更后旧会话失效。

        检查与更新放进同一个写事务（BEGIN IMMEDIATE）并在事务内复核数量：
        两个管理员并发互停时都读到“还有 2 个”的竞态会把最后一个管理员停掉，系统锁死。
        """
        with self.db.transaction() as connection:
            row = connection.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row is None:
                raise HTTPException(404, "用户不存在")
            if username == current_username and not enabled:
                raise HTTPException(422, "不能停用当前登录账号")
            if row["role"] == "admin" and not enabled:
                admins = connection.execute(
                    "SELECT COUNT(*) AS count FROM users WHERE role = 'admin' AND enabled = 1"
                ).fetchone()
                if admins["count"] <= 1:
                    raise HTTPException(422, "至少需要保留一个可用的管理员账号")
            connection.execute(
                "UPDATE users SET enabled = ?, session_version = session_version + 1, updated_at = ? WHERE username = ?",
                (int(enabled), utc_now(), username),
            )
        self._login_hints = None
        return self._public_user(self.db.one("SELECT * FROM users WHERE username = ?", (username,)))

    def reset_password(self, username: str, new_password: str) -> None:
        """管理员重置他人密码：无需旧密码，重置后该用户所有会话失效。"""
        if self.db.one("SELECT 1 FROM users WHERE username = ?", (username,)) is None:
            raise HTTPException(404, "用户不存在")
        _validate_password(new_password)
        self._update_password(username, new_password)

    def change_password(self, username: str, current_password: str, new_password: str) -> None:
        """用户改自己的密码：必须先验证当前密码。"""
        if self.authenticate(username, current_password) is None:
            raise HTTPException(422, "当前密码不正确")
        _validate_password(new_password)
        self._update_password(username, new_password)

    def _update_password(self, username: str, password: str) -> None:
        """写入新盐与新哈希，并递增会话版本号使旧令牌全部失效。"""
        self._login_hints = None
        salt = secrets.token_hex(16)
        self.db.execute(
            "UPDATE users SET password_salt = ?, password_hash = ?, session_version = session_version + 1, "
            "updated_at = ? WHERE username = ?",
            (salt, _password_hash(password, salt), utc_now(), username),
        )


class LoginPayload(BaseModel):
    """登录请求体：用户名与密码。"""
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class UserPayload(BaseModel):
    """创建账号请求体：用户名、显示名、角色、初始密码与可选功能分配。"""
    username: str = Field(min_length=2, max_length=32)
    display_name: str = Field(min_length=1, max_length=64)
    role: str
    password: str = Field(min_length=8, max_length=128)
    # 功能分配（可选）：缺省按角色默认功能；仅对 engineer/operator 生效
    features: list[str] | None = None


class FeaturesPayload(BaseModel):
    """功能分配请求体：生效功能 key 列表，整体覆盖。"""
    features: list[str] = Field(max_length=32)


class EnabledPayload(BaseModel):
    """账号启用/停用请求体。"""
    enabled: bool


class PasswordPayload(BaseModel):
    """重置密码请求体：新密码。"""
    password: str = Field(min_length=8, max_length=128)


class ChangePasswordPayload(BaseModel):
    """修改密码请求体：当前密码与新密码。"""
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


def create_auth_router(service: AuthService) -> APIRouter:
    """构建 /api/auth 路由：登录、登出、当前用户、改密与账号管理。

    注意：除 login/logout 外，其余接口都经过 app.py 的认证中间件；
    /users 系列写操作在中间件中仅放行管理员。
    """
    router = APIRouter(prefix="/api/auth", tags=["认证与权限"])

    def set_session(response: Response, username: str) -> None:
        """签发会话 Cookie：HttpOnly（防 XSS 读取）+ SameSite=Strict（防 CSRF）。

        仅在开启 HTTPS 安全 Cookie 时附加 Secure 标记（TESTSYSTEM_SECURE_COOKIE=true 或配置文件
        security.secure_cookie = true），产线 HTTP 内网默认关闭以免 Cookie 无法写入。
        """
        response.set_cookie(
            SESSION_COOKIE,
            service.issue_token(username),
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=config_secure_cookie(),
            samesite="strict",
            path="/",
        )

    @router.post("/login")
    def login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
        """登录：校验口令后签发会话 Cookie；失败统一返回 401，不区分用户不存在或密码错误。"""
        ip = request.client[0] if request.client else ""
        user = service.authenticate(payload.username, payload.password)
        if user is None:
            service.record_login(payload.username.strip(), False, ip)
            raise HTTPException(401, "用户名或密码错误，或账号已停用")
        service.record_login(user["username"], True, ip, user["role"])
        set_session(response, user["username"])
        return {"user": user}

    @router.post("/logout")
    def logout(response: Response) -> dict[str, str]:
        """登出：删除会话 Cookie。"""
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"message": "已退出登录"}

    @router.get("/login-hints")
    def login_hints() -> dict[str, Any]:
        """登录页的初始账号提示（免登录）：只列出密码仍是初始值的默认账号，改过密码后自动消失。"""
        accounts = service.login_hints()
        return {"quick_fill": bool(accounts), "accounts": accounts}

    @router.get("/me")
    def me(request: Request) -> dict[str, Any]:
        # 用户由认证中间件解析并挂到 request.state.user
        """返回当前登录用户信息（由认证中间件解析挂载）。"""
        return {"user": request.state.user}

    @router.post("/password")
    def change_password(payload: ChangePasswordPayload, request: Request, response: Response) -> dict[str, str]:
        """修改当前用户密码；改密后重新签发会话 Cookie，避免当前用户被登出。"""
        username = request.state.user["username"]
        service.change_password(username, payload.current_password, payload.new_password)
        # 改密后旧令牌已因会话版本递增而失效，这里为当前用户重新签发，避免被登出
        set_session(response, username)
        return {"message": "密码已更新"}

    @router.get("/users")
    def users() -> list[dict[str, Any]]:
        """列出全部账号（管理员）。"""
        return service.list_users()

    @router.get("/features")
    def features() -> dict[str, Any]:
        """可分配功能目录与各角色默认功能（账号权限页的功能勾选项数据源）。"""
        return {
            "features": [{"key": key, "label": label} for key, label in FEATURES.items()],
            "role_defaults": ROLE_DEFAULT_FEATURES,
        }

    @router.post("/users", status_code=201)
    def create_user(payload: UserPayload) -> dict[str, Any]:
        """创建账号（管理员）。"""
        return service.create_user(payload.username, payload.display_name, payload.role, payload.password, payload.features)

    @router.put("/users/{username}/features")
    def set_features(username: str, payload: FeaturesPayload) -> dict[str, Any]:
        """整体覆盖指定账号的功能分配（管理员）。"""
        return service.set_features(username, payload.features)

    @router.put("/users/{username}/enabled")
    def set_enabled(username: str, payload: EnabledPayload, request: Request) -> dict[str, Any]:
        """启用/停用指定账号（管理员）。"""
        return service.set_enabled(username, payload.enabled, request.state.user["username"])

    @router.put("/users/{username}/password")
    def reset_password(username: str, payload: PasswordPayload) -> dict[str, str]:
        """重置指定账号密码（管理员）；会话版本递增使该用户旧会话立即失效。"""
        service.reset_password(username, payload.password)
        return {"message": "密码已重置，该用户需要重新登录"}

    return router
