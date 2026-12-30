"""控制台操作日志：谁在主服务端上改了什么。

流程发布、固件释放、产品 / 工站维护、维修登记、回收站、账号与终端管理这些控制台写操作，以及登录失败、
被拒绝的越权尝试，都记进 ``console_audit``（账号库）。终端上报的操作日志在站点库的 ``audit_logs`` 里，
两边分开存；统计页把它们合成一份“操作日志”。

写日志失败只打服务器日志，不影响业务操作本身；启动时清掉超过保留期的记录。
实现上是一层 ASGI 中间件，压在认证中间件外侧（后注册 = 外层），响应发完后才落库。
不记请求体（里面可能有密码），只从路径参数和响应里摘标识与名称。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Query

from ..utils import json_dumps, utc_now, utc_time_before_days

logger = logging.getLogger("testsystem")

#: 操作日志保留天数
AUDIT_KEEP_DAYS = 365
#: 写请求里不经过中间件记录的路径：登录由登录接口自己记（带成功与失败）；退出登录不算操作
SKIPPED_PATHS = frozenset({"/api/auth/login", "/api/auth/logout"})
#: 不记的只读型 POST：编译校验、解析导入表格是编辑过程中反复点的，记进来只会把日志刷满
SKIPPED_READONLY = frozenset({"/api/scripts/validate", "/api/scripts/import-table", "/api/scripts/export-table"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: 最多缓存的响应体字节数：只为摘个名称，大响应（文件下载）不缓存
RESPONSE_CAPTURE_LIMIT = 16 * 1024

#: 接口（方法 + 路由模板）→ 日志里显示的操作名；没列的接口按“方法 路径”显示
ACTION_LABELS: dict[tuple[str, str], str] = {
    ("POST", "/api/scripts"): "新建流程",
    ("PUT", "/api/scripts/{script_id}"): "保存流程草稿",
    ("POST", "/api/scripts/{script_id}/publish"): "发布流程",
    ("POST", "/api/scripts/{script_id}/draft/discard"): "放弃流程草稿",
    ("POST", "/api/scripts/{script_id}/disable"): "停用流程",
    ("POST", "/api/scripts/{script_id}/enable"): "启用流程",
    ("POST", "/api/scripts/{script_id}/move"): "移动流程到产品/工站",
    ("DELETE", "/api/scripts/{script_id}"): "删除流程",
    ("POST", "/api/mes/products"): "添加产品主数据",
    ("PUT", "/api/mes/products/{code}"): "修改产品主数据",
    ("DELETE", "/api/mes/products/{code}"): "删除产品主数据",
    ("POST", "/api/mes/stations"): "添加工站主数据",
    ("PUT", "/api/mes/stations/{code}"): "修改工站主数据",
    ("DELETE", "/api/mes/stations/{code}"): "删除工站主数据",
    ("POST", "/api/comm-items"): "新建通讯项",
    ("PUT", "/api/comm-items/{name}"): "通讯项改名",
    ("DELETE", "/api/comm-items/{name}"): "删除通讯项",
    ("POST", "/api/firmware/upload"): "上传并释放固件",
    ("POST", "/api/firmware/{name}/verify"): "校验固件",
    ("DELETE", "/api/firmware/{name}"): "删除固件",
    ("POST", "/api/update/upload"): "上传并发布更新包",
    ("DELETE", "/api/update/{platform}"): "撤销更新包",
    ("PUT", "/api/update/github/config"): "保存 GitHub 拉取配置",
    ("POST", "/api/update/github/pull"): "从 GitHub 拉取更新包",
    ("POST", "/api/update/install-self"): "安装本机系统更新",
    ("DELETE", "/api/update/leftovers"): "删除更新留下的目录",
    ("POST", "/api/repairs"): "登记维修",
    ("PUT", "/api/repairs/{repair_id}"): "修改维修登记",
    ("DELETE", "/api/repairs/{repair_id}"): "删除维修登记",
    ("PUT", "/api/repair-codes"): "保存不良代码",
    ("DELETE", "/api/reports/{report_no}"): "删除报告",
    ("POST", "/api/reports/{report_no}/restore"): "恢复报告",
    ("DELETE", "/api/reports/{report_no}/purge"): "彻底删除报告",
    ("POST", "/api/reports/empty-trash"): "清空回收站",
    ("PUT", "/api/hub/dashboard/settings"): "保存看板设置",
    ("POST", "/api/hub/devices"): "创建终端",
    ("POST", "/api/hub/devices/{station_code}/token"): "重置终端 token",
    ("PUT", "/api/hub/devices/{station_code}/enabled"): "启用/停用终端",
    ("PUT", "/api/hub/enrollment"): "修改终端自助接入设置",
    ("POST", "/api/hub/enrollment"): "生成通用接入码",
    ("DELETE", "/api/hub/enrollment"): "关闭终端自助接入",
    ("POST", "/api/hub/enrollment/codes"): "生成专属接入码",
    ("DELETE", "/api/hub/enrollment/codes/{code_id}"): "作废接入码",
    ("POST", "/api/hub/sites"): "新增站点",
    ("POST", "/api/hub/sites/{site_code}/token"): "重置站点 token",
    ("PUT", "/api/hub/sites/{site_code}/enabled"): "启用/停用站点",
    ("PUT", "/api/hub/sites/{site_code}"): "修改站点名称",
    ("PUT", "/api/hub/uplink/config"): "保存云端上报配置",
    ("POST", "/api/hub/uplink/test"): "测试云端连接",
    ("POST", "/api/hub/uplink/sync"): "立即上报云端",
    ("POST", "/api/hub/uplink/backfill"): "补传历史报告",
    ("DELETE", "/api/hub/uplink/errors/{error_id}"): "忽略上报失败",
    ("POST", "/api/auth/users"): "创建账号",
    ("PUT", "/api/auth/users/{username}/features"): "分配功能权限",
    ("PUT", "/api/auth/users/{username}/enabled"): "启用/停用账号",
    ("PUT", "/api/auth/users/{username}/password"): "重置密码",
    ("DELETE", "/api/auth/users/{username}"): "删除账号",
    ("POST", "/api/auth/password"): "修改密码",
}

#: 从响应 JSON 里摘出来当“操作对象”的字段（只摘标识与名称，不摘配置内容）
TARGET_KEYS = ("name", "report_no", "username", "label", "sn", "code", "station_code")
#: 只进明细、不当操作对象的字段
_DETAIL_KEYS = ("version", "uid", "id", "result", "enabled", "site_code")
DENIED_ACTION = "越权访问（已拒绝）"
#: 设备 token 上报的数据被拒绝（例如终端想改不是自己工站的报告）：记下是哪台终端、想改什么
DENIED_DEVICE_ACTION = "终端越权上报（已拒绝）"


def write(
    db: Any,
    *,
    action: str,
    username: str = "",
    role: str = "",
    ip: str = "",
    target: str = "",
    detail: dict[str, Any] | None = None,
    success: bool = True,
) -> None:
    """写一条控制台操作日志；写不进去只打服务器日志，不能让业务操作失败。"""
    try:
        db.execute(
            "INSERT INTO console_audit(created_at, username, role, action, target, detail_json, ip, success) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                utc_now(),
                str(username or "")[:64],
                str(role or "")[:32],
                str(action)[:64],
                str(target)[:200],
                json_dumps(detail or {}),
                str(ip or "")[:64],
                1 if success else 0,
            ),
        )
    except Exception:  # noqa: BLE001 - 日志写不进去不能让业务操作失败
        logger.exception("写控制台操作日志失败")


def record(
    db: Any,
    request: Any,
    action: str,
    target: str = "",
    *,
    detail: dict[str, Any] | None = None,
    success: bool = True,
) -> None:
    """按一次请求记一条控制台操作。``request`` 为 None 记为系统操作（例如启动时的清理）。"""
    user = getattr(getattr(request, "state", None), "user", None) if request is not None else None
    client = getattr(request, "client", None) if request is not None else None
    write(
        db,
        action=action,
        username=str((user or {}).get("username") or ("system" if request is None else "")),
        role=str((user or {}).get("role") or ""),
        ip=str((client[0] if client else "") or ""),
        target=target,
        detail=detail,
        success=success,
    )


def _loads(text: Any) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _template_regex(template: str) -> re.Pattern[str]:
    """路由模板 → 匹配实际路径的正则（``{script_id}`` 这类参数匹配一段不含斜杠的内容）。"""
    parts = re.split(r"\{[^/}]+\}", template)
    return re.compile("^" + "[^/]+".join(re.escape(part) for part in parts) + "$")


def list_entries(
    db: Any, *, username: str = "", action: str = "", limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """操作日志（按时间倒序）与可选的筛选条件；另给出出现过哪些操作，供页面做下拉。"""
    where, params = [], []
    if username.strip():
        where.append("username = ?")
        params.append(username.strip())
    if action.strip():
        where.append("action = ?")
        params.append(action.strip())
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = int(db.one(f"SELECT COUNT(*) AS count FROM console_audit {clause}", tuple(params))["count"])
    rows = db.all(
        f"SELECT id, created_at, username, role, action, target, detail_json, ip, success FROM console_audit {clause} "
        f"ORDER BY id DESC LIMIT ? OFFSET ?",
        (*params, max(1, min(500, limit)), max(0, offset)),
    )
    return {
        "total": total,
        "actions": [str(row["action"]) for row in db.all("SELECT DISTINCT action FROM console_audit ORDER BY action")],
        "items": [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "username": row["username"],
                "role": row["role"],
                "action": row["action"],
                "target": row["target"],
                "detail": _loads(row["detail_json"]),
                "ip": row["ip"],
                "success": bool(row["success"]),
            }
            for row in rows
        ],
    }


def prune(db: Any, days: int = AUDIT_KEEP_DAYS) -> int:
    """清掉超过保留期的记录，返回删除条数（``Database.execute`` 返回的就是受影响行数）。"""
    return int(db.execute("DELETE FROM console_audit WHERE created_at < ?", (utc_time_before_days(max(1, days)),)) or 0)


class ConsoleAuditLog:
    """把控制台的写请求记进操作日志（中间件在响应发完后调用）。"""

    def __init__(self, db: Any):
        self.db = db
        self._routes: list[tuple[re.Pattern[str], str]] = []

    def attach(self, app: Any) -> None:
        """登记接口路由：把实际路径对应到路由模板（/api/scripts/{script_id}），日志里不出现具体 ID 路径。

        这个版本的 FastAPI 把 ``include_router`` 进来的路由包成一个个延迟展开的对象（挂在 ``original_router`` 上、
        前缀在 ``include_context`` 里），所以要两种都走一遍才拿得到全部模板。
        """
        self._routes = []
        for route in app.routes:
            included = getattr(route, "original_router", None)
            prefix = str(getattr(getattr(route, "include_context", None), "prefix", "") or "") if included else ""
            for item in (included.routes if included else [route]):
                template = prefix + str(getattr(item, "path", "") or "")
                if template.startswith("/api/") and not template.startswith("/api/v1/"):
                    self._routes.append((_template_regex(template), template))

    def template_of(self, scope: dict[str, Any]) -> str:
        """请求对应的路由模板；找不到（404 等）时退回原始路径。"""
        matched = str(getattr(scope.get("route"), "path", "") or "")
        if matched:
            return matched
        path = str(scope.get("path", ""))
        for pattern, template in self._routes:
            if pattern.fullmatch(path):
                return template
        return path

    def record_request(self, scope: dict[str, Any], status_code: int, response: Any) -> None:
        """按一次已完成的写请求落一条日志。"""
        try:
            user = (scope.get("state") or {}).get("user") or {}
            username = str(user.get("username") or "")
            if not username:
                # 没过登录这一关的请求（401）不知道是谁，不记；登录成功 / 失败由登录接口自己记
                return
            method = str(scope.get("method", ""))
            template = self.template_of(scope)
            params = {key: str(value)[:64] for key, value in (scope.get("path_params") or {}).items()}
            # 名称既可能在响应顶层，也可能嵌在返回对象里（如发布流程返回 {flow: {name}}）
            sources: list[dict[str, Any]] = []
            if isinstance(response, dict):
                sources.append(response)
                sources.extend(value for value in response.values() if isinstance(value, dict))
            picked = {
                key: str(source[key])[:120]
                for source in sources
                for key in (*TARGET_KEYS, *_DETAIL_KEYS)
                if isinstance(source.get(key), (str, int, float))
                and source.get(key) not in (None, "")
            }
            names = list(dict.fromkeys(picked[key] for key in TARGET_KEYS if key in picked))
            client = scope.get("client") or ()
            denied = status_code == 403
            # 操作对象：响应里的名称与编号；没有名称时（如删除主数据）用路径参数
            target = "，".join(names) or "，".join(f"{key}={value}" for key, value in params.items())
            write(
                self.db,
                action=DENIED_ACTION if denied else ACTION_LABELS.get((method, template), f"{method} {template}"),
                username=username,
                role=str(user.get("role") or ""),
                ip=client[0] if client else "",
                target=f"{method} {template}" if denied else target,
                detail={} if denied else {"params": params, **picked, **(scope.get("state") or {}).get("change", {})},
                success=200 <= status_code < 400,
            )
        except Exception:  # noqa: BLE001
            logger.exception("记控制台操作日志失败")


class ConsoleAuditMiddleware:
    """ASGI 中间件：控制台写请求的响应发完后，把这次操作记进操作日志。

    必须挂在认证中间件外侧（后注册 = 外层）：登录用户是认证中间件解析出来放进 ``scope["state"]`` 的，
    被它拒绝的 403 也要经过这里才到得了浏览器，所以越权尝试同样会被记下。
    """

    def __init__(self, app: Any, store: ConsoleAuditLog):
        self.app = app
        self.store = store

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = str(scope.get("path", ""))
        if (
            scope["type"] != "http"
            or scope.get("method") not in _WRITE_METHODS
            or not path.startswith("/api/")
            or path.startswith("/api/v1/")
            or path in SKIPPED_PATHS
            or path in SKIPPED_READONLY
        ):
            await self.app(scope, receive, send)
            return
        state: dict[str, Any] = {"status": 0, "capture": False, "chunks": [], "size": 0}

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                # ASGI 头是 (bytes 键, bytes 值) 列表
                headers = {
                    (key.decode("latin-1") if isinstance(key, bytes) else str(key)).lower(): (
                        value.decode("latin-1") if isinstance(value, bytes) else str(value)
                    ).lower()
                    for key, value in message.get("headers", [])
                }
                state["capture"] = headers.get("content-type", "").startswith("application/json")
            elif message["type"] == "http.response.body" and state["capture"]:
                body = message.get("body", b"") or b""
                room = RESPONSE_CAPTURE_LIMIT - state["size"]
                if room > 0:
                    state["chunks"].append(body[:room])
                    state["size"] += len(body)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            response: Any = None
            if state["chunks"]:
                try:
                    response = json.loads(b"".join(state["chunks"]))
                except ValueError:
                    response = None
            # 处理过程中抛了异常、没发出响应头时按 500 记
            self.store.record_request(scope, state["status"] or 500, response)


def create_audit_router(ctx: Any) -> APIRouter:
    """构建控制台操作日志路由（/api/hub/audit，所有登录用户可查）。"""
    router = APIRouter(prefix="/api/hub", tags=["Hub 操作日志"])

    @router.get("/audit")
    def entries(
        username: str = Query(default="", max_length=64),
        action: str = Query(default="", max_length=64),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """控制台操作日志：谁、什么时候、从哪个地址、改了什么。"""
        return list_entries(ctx.identity, username=username, action=action, limit=limit, offset=offset)

    return router
