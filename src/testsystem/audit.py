"""操作日志：谁在什么时候做了什么。

记录范围（只增不改，管理员在“系统设置 → 操作日志”里查看）：
- 所有改动数据的请求（POST / PUT / PATCH / DELETE）：登录由登录接口自己记（带成功与失败）；
- 被权限拦截的请求（已登录但功能不足，403）：记一条“越权访问”，方便排查“谁动了不该动的东西”；
- 不记请求体（里面可能有密码），只从路径参数和响应里摘标识与名称（流程名、报告编号、账号名…）。

实现上是压在认证中间件内侧的一层 ASGI 中间件：响应发完后再落库，日志写失败不影响请求本身。
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from .database import Database
from .utils import json_dumps, utc_now, utc_time_before_days

#: 写请求里不经过中间件记录的路径：登录由登录接口自己记（带成功与失败）；
#: 扫码预检每台产品一次、组帧预览边输入边请求，都是高频的只读型 POST，记进来只会把日志刷满
SKIPPED_PATHS = {"/api/auth/login", "/api/auth/logout", "/api/test-runs/scan", "/api/comm/frame-preview"}

#: 接口（方法 + 路由模板）→ 日志里显示的操作名；没列的接口按“方法 路径”显示
ACTION_LABELS: dict[tuple[str, str], str] = {
    ("POST", "/api/scripts"): "新建流程",
    ("POST", "/api/scripts/validate"): "编译校验流程",
    ("PUT", "/api/scripts/{script_id}"): "保存流程",
    ("POST", "/api/scripts/{script_id}/disable"): "停用流程",
    ("POST", "/api/scripts/{script_id}/enable"): "启用流程",
    ("DELETE", "/api/scripts/{script_id}"): "删除流程",
    ("POST", "/api/protocols"): "新建通讯项",
    ("PATCH", "/api/protocols/{name}"): "通讯项改名",
    ("DELETE", "/api/protocols/{name}"): "删除通讯项",
    ("PUT", "/api/protocols/{name}"): "保存通讯配置",
    ("POST", "/api/protocols/{name}/test"): "测试通讯连接",
    ("POST", "/api/firmware"): "登记固件",
    ("POST", "/api/firmware/upload"): "上传固件",
    ("POST", "/api/firmware/{name}/verify"): "校验固件",
    ("POST", "/api/firmware/components"): "新增固件部件",
    ("PUT", "/api/firmware/components/{name}"): "固件部件改名",
    ("DELETE", "/api/firmware/components/{name}"): "删除固件部件",
    ("PUT", "/api/flasher/config"): "保存烧录配置",
    ("PUT", "/api/flasher/profiles"): "保存烧录通道",
    ("POST", "/api/flasher/test"): "测试烧录后端",
    ("DELETE", "/api/flash-records/{record_id}"): "删除烧录记录",
    ("DELETE", "/api/flash-records"): "清空烧录记录",
    ("PUT", "/api/settings"): "保存系统设置",
    ("PUT", "/api/mes/config"): "保存 MES 配置",
    ("POST", "/api/mes/sync"): "同步 MES 主数据",
    ("POST", "/api/mes/products"): "添加产品主数据",
    ("PUT", "/api/mes/products/{code}"): "修改产品主数据",
    ("DELETE", "/api/mes/products/{code}"): "删除产品主数据",
    ("POST", "/api/mes/stations"): "添加工站主数据",
    ("PUT", "/api/mes/stations/{code}"): "修改工站主数据",
    ("DELETE", "/api/mes/stations/{code}"): "删除工站主数据",
    ("POST", "/api/test-runs"): "开始测试",
    ("POST", "/api/test-runs/{run_id}/debug"): "单步调试控制",
    ("POST", "/api/reports/{report_id}/upload"): "上传报告到 MES",
    ("DELETE", "/api/reports/{report_id}"): "删除报告",
    ("POST", "/api/reports/{report_id}/restore"): "恢复报告",
    ("DELETE", "/api/reports/{report_id}/purge"): "彻底删除报告",
    ("POST", "/api/reports/empty-trash"): "清空回收站",
    ("POST", "/api/manual/carvera/connect"): "手动控制：连接设备",
    ("POST", "/api/manual/carvera/disconnect"): "手动控制：断开设备",
    ("POST", "/api/manual/carvera/execute"): "手动控制：执行指令",
    ("DELETE", "/api/manual/carvera/comm-log"): "清空通讯调试日志",
    ("POST", "/api/aging/jobs"): "新建老化任务",
    ("PATCH", "/api/aging/jobs/{job_id}"): "修改老化任务",
    ("DELETE", "/api/aging/jobs/{job_id}"): "删除老化任务",
    ("POST", "/api/aging/jobs/{job_id}/channels"): "添加老化通道",
    ("DELETE", "/api/aging/jobs/{job_id}/channels/{channel_no}"): "删除老化通道",
    ("PUT", "/api/aging/jobs/{job_id}/channels/{channel_no}/comm"): "设置通道通讯项",
    ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/sn"): "绑定老化 SN",
    ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/reset"): "清空老化通道",
    ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/start"): "启动老化通道",
    ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/stop"): "停止老化通道",
    ("POST", "/api/aging/jobs/{job_id}/start-all"): "全部启动老化",
    ("POST", "/api/aging/jobs/{job_id}/stop-all"): "全部停止老化",
    ("POST", "/api/aging/jobs/{job_id}/scan"): "扫码上老化通道",
    ("POST", "/api/auth/users"): "创建账号",
    ("PUT", "/api/auth/users/{username}/features"): "分配功能权限",
    ("PUT", "/api/auth/users/{username}/enabled"): "启用/停用账号",
    ("PUT", "/api/auth/users/{username}/password"): "重置密码",
    ("DELETE", "/api/auth/users/{username}"): "删除账号",
    ("POST", "/api/auth/password"): "修改密码",
    ("POST", "/api/backup"): "创建备份",
    ("DELETE", "/api/backup/{name}"): "删除备份",
    ("POST", "/api/maintenance/purge"): "手动清理过期记录",
    ("POST", "/api/update/check"): "检查系统更新",
    ("POST", "/api/update/install"): "安装系统更新",
    ("PUT", "/api/update/config"): "保存更新设置",
    ("POST", "/api/update/upload"): "上传本地更新包",
    ("DELETE", "/api/update/local"): "丢掉本地更新包",
    ("DELETE", "/api/update/leftovers"): "删除更新留下的目录",
}

#: 从响应 JSON 里摘出来当“操作对象”的字段（只摘标识与名称，不摘配置内容）
TARGET_KEYS = ("name", "report_no", "username", "label", "sn")
#: 最多缓存的响应体字节数：只为摘个名称，大响应（文件下载）不缓存
RESPONSE_CAPTURE_LIMIT = 16 * 1024


class AuditLog:
    """操作日志的写入与查询。"""

    def __init__(self, source: Database | Callable[[], Database]):
        # source 可以直接是 Database，也可以是“返回 Database 的函数”（测试会整体替换数据库对象，用时再取）
        self._source = source
        self._templates: dict[int, str] = {}
        self._routes: list[Any] = []

    @property
    def db(self) -> Database:
        return self._source() if callable(self._source) else self._source

    def attach(self, app: Any) -> None:
        """登记接口路由：把处理函数对应到路由模板（/api/reports/{report_id}），日志里不出现具体 ID 路径。"""
        self._routes = [route for route in app.routes if getattr(route, "path", "").startswith("/api/")]
        self._templates = {id(route.endpoint): route.path for route in self._routes}

    def template_of(self, scope: dict[str, Any]) -> str:
        """请求对应的路由模板；找不到（404 等）时退回原始路径。"""
        # 匹配到的路由对象最准：include_router 挂进来的路由（/api/auth/*）在 attach 时还没展开、
        # 不在登记表里，只查登记表会把“启用/停用账号”“重置密码”这类操作记成原始路径
        route_path = getattr(scope.get("route"), "path", "")
        if route_path:
            return route_path
        endpoint = scope.get("endpoint")
        template = self._templates.get(id(endpoint))
        if template:
            return template
        path = scope.get("path", "")
        for route in self._routes:
            if getattr(route, "path_regex", None) and route.path_regex.match(path):
                return route.path
        return path

    def record(
        self, *, action: str, username: str, role: str = "", ip: str = "", target: str = "",
        detail: dict[str, Any] | None = None, status_code: int = 200, success: bool = True,
    ) -> None:
        """写一条日志；任何失败都吞掉（日志不能拖垮业务请求）。"""
        try:
            self.db.execute(
                "INSERT INTO audit_logs(created_at, username, role, action, target, detail_json, ip, status_code, success) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    utc_now(), str(username or "-")[:64], str(role or "")[:16], str(action)[:64], str(target or "")[:200],
                    json_dumps(detail or {}), str(ip or "")[:64], int(status_code or 0), 1 if success else 0,
                ),
            )
        except Exception:
            pass

    def record_request(self, scope: dict[str, Any], status_code: int, response: Any, duration_ms: int) -> None:
        """按一次已完成的写请求落一条日志（中间件在响应发完后调用）。"""
        try:
            user = (scope.get("state") or {}).get("user") or {}
            method = str(scope.get("method", ""))
            template = self.template_of(scope)
            params = {key: str(value)[:64] for key, value in (scope.get("path_params") or {}).items()}
            # 名称既可能在响应顶层，也可能嵌在返回对象里（如删除报告返回 {report: {report_no}}）
            sources: list[dict[str, Any]] = []
            if isinstance(response, dict):
                sources.append(response)
                sources.extend(value for value in response.values() if isinstance(value, dict))
            picked = {
                key: str(source[key])[:120]
                for source in sources for key in TARGET_KEYS
                if source.get(key) not in (None, "")
            }
            names = list(dict.fromkeys(picked.values()))
            if not names:
                names = [f"{key}={value}" for key, value in params.items()]
            client = scope.get("client") or ()
            self.record(
                action=ACTION_LABELS.get((method, template), f"{method} {template}"),
                username=user.get("username", ""), role=user.get("role", ""), ip=client[0] if client else "",
                target="，".join(names), detail={"params": params, **picked, **(scope.get("state") or {}).get("change", {})},
                status_code=status_code, success=200 <= status_code < 400,
            )
        except Exception:
            pass

    def list(
        self, *, username: str = "", action: str = "", limit: int = 50, offset: int = 0,
    ) -> dict[str, Any]:
        """日志查询（新的在前）：按账号、操作名筛选，附带可供筛选的操作名列表。"""
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        conditions: list[str] = []
        params: list[Any] = []
        if username.strip():
            conditions.append("username LIKE ?")
            params.append(f"%{username.strip()}%")
        if action.strip():
            conditions.append("action LIKE ?")
            params.append(f"%{action.strip()}%")
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        total = self.db.one(f"SELECT COUNT(*) AS count FROM audit_logs {where}", tuple(params))["count"]
        rows = self.db.all(
            f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
        )
        actions = [row["action"] for row in self.db.all("SELECT DISTINCT action FROM audit_logs ORDER BY action")]
        return {"total": total, "actions": actions, "items": [self._item(row) for row in rows]}

    @staticmethod
    def _item(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"], "created_at": row["created_at"], "username": row["username"], "role": row["role"],
            "action": row["action"], "target": row["target"], "ip": row["ip"],
            "status_code": row["status_code"], "success": bool(row["success"]),
            "detail": json.loads(row["detail_json"] or "{}"),
        }

    def purge(self, keep_days: int | None = None) -> int:
        """清理过了保留期的日志，返回删掉的行数；keep_days 为 0 表示不清理。"""
        if keep_days is None:
            keep_days = int(self.db.setting("audit_keep_days", 365) or 0)
        if keep_days <= 0:
            return 0
        return self.db.execute("DELETE FROM audit_logs WHERE created_at < ?", (utc_time_before_days(keep_days),))


def _text(value: Any) -> str:
    """ASGI 消息里的头字段是 bytes，转成文本。"""
    return value.decode("latin-1") if isinstance(value, bytes) else str(value)


class AuditMiddleware:
    """ASGI 中间件：写请求的响应发完后，把这次操作记进操作日志。

    必须挂在认证中间件内侧（后注册 = 外层），这样才能拿到已解析的登录用户。
    """

    def __init__(self, app: Any, store: AuditLog):
        self.app = app
        self.store = store

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") not in {"POST", "PUT", "PATCH", "DELETE"}
            or not str(scope.get("path", "")).startswith("/api/")
            or scope.get("path") in SKIPPED_PATHS
        ):
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        state: dict[str, Any] = {"status": 0, "capture": False, "chunks": [], "size": 0}

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                # ASGI 头是 (bytes 键, bytes 值) 列表
                headers = {
                    _text(key).lower(): _text(value).lower() for key, value in message.get("headers", [])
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
            self.store.record_request(scope, state["status"], response, round((time.monotonic() - started) * 1000))
