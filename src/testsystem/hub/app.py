"""Hub FastAPI 应用：管理员/工程师会话 + 设备 Bearer 两套鉴权，控制台接口与设备侧接口分开。

- ``/api/hub/*``、``/api/scripts*``、``/api/mes/*``、``/api/firmware*``、``/api/repairs*``、``/api/reports*``：
  浏览器用户（会话 Cookie）。按功能授权（见 features.py）：数据查询、流程、固件、维修、
  回收站、终端、站点、上报、更新、系统维护等都由管理员按账号勾选分配；账号权限管理仅 admin；
- ``/api/v1/*``：测试终端 / 厂内 Hub（Bearer 设备 token，由各路由的依赖校验）；
- ``/api/auth/*``：复用终端的登录/改密/账号接口；
- ``/`` 与 ``/static/*``：控制台页面（Vue 构建，厂内主服务端与云端共用；没有构建产物时回退到 ``/legacy``
  的轻量管理页）。

同一个 ``create_app`` 按角色构建两种服务：

- ``hub``（厂内主数据服务端）：一个库；主数据的权威方可写；收到终端数据后记上行日志，后台线程上报给云端；
- ``cloud``（云端汇总服务）：中心库存账号与站点，数据按站点分库；对公网开放，所以只建 admin 默认账号、只读。

登录失败限流两种角色默认都开（``[hub] login_throttle`` 可关）；控制台的写操作记进操作日志。

Hub 不导入执行器、协议驱动或烧录模块，因此可以独立部署到云服务器。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..auth import AuthService, create_auth_router
from ..backup import BackupManager
from .. import config as terminal_config
from ..version import APP_VERSION
from .admin import create_admin_router
from .audit import ConsoleAuditLog, ConsoleAuditMiddleware, create_audit_router, prune as prune_console_audit
from .audit import write as write_audit
from . import config as hub_config
from .config import artifacts_dir, console_dir, hub_static_dir, login_throttle
from .context import HubContext
from .console import create_console_router
from .dashboard import create_dashboard_router
from .database import HubDatabase
from .devices import create_v1_router, instance_id
from .discovery import DiscoveryService
from .enrollment import create_console_router as create_enrollment_router
from .enrollment import create_device_router as create_enroll_router
from .features import FEATURES, ROLE_DEFAULTS, allowed, denied_detail
from .firmware import create_firmware_console_router, create_firmware_router
from .ingest import create_ingest_router
from .live import create_live_router
from .machine_files import create_machine_files_master_router, create_machine_files_router
from .maintenance import Maintenance
from .master import create_flow_draft_router, create_master_router
from .relay import create_relay_router
from .repairs import create_repairs_router
from .stats import create_stats_router
from .storage import ArtifactStorage
from .update import create_update_console_router, create_update_device_router
from .uplink import UplinkManager

logger = logging.getLogger("testsystem")

#: 不需要会话登录的接口（设备侧 /api/v1 另走 Bearer，不在此列）
_PUBLIC_API_PATHS = frozenset({"/api/health", "/api/auth/login", "/api/auth/logout", "/api/auth/login-hints"})

ROLES = ("hub", "cloud")
_TITLES = {"hub": "Pilot 主数据服务端", "cloud": "Pilot 云端汇总服务"}


class LoginThrottle:
    """登录失败限流（两种角色默认都开，``[hub] login_throttle`` 可关）。

    同一 (IP, 用户名) 在 ``window`` 秒内失败满 ``limit`` 次，之后 ``block`` 秒内的登录请求直接
    拒绝（429），不再计算口令哈希。按组合而不是只按 IP：避免某个人猜密码把别的合法用户一起
    锁在门外。反向代理后面的客户端 IP 需要代理透传真实地址（uvicorn 默认信任本机 127.0.0.1
    上的代理发来的 X-Forwarded-For）。
    """

    def __init__(self, limit: int = 8, window: float = 600.0, block: float = 600.0):
        self.limit = max(1, int(limit))
        self.window = float(window)
        self.block = float(block)
        self._failures: dict[tuple[str, str], deque[float]] = {}
        self._blocked: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def guard(self, ip: str, username: str, *, subject: str = "登录失败次数过多") -> None:
        """登录前置检查（AuthService.login_guard）：处于锁定期就抛 429。

        终端自助接入拿它限流接入码错误（见 hub/enrollment.py），``subject`` 换掉提示的前半句。
        """
        now = time.monotonic()
        with self._lock:
            until = self._blocked.get((ip, username), 0.0)
            if until > now:
                raise HTTPException(
                    429,
                    f"{subject}，请在 {max(1, int((until - now) // 60) + 1)} 分钟后再试",
                    headers={"Retry-After": str(int(until - now) + 1)},
                )
            self._sweep(now)

    def record(self, *, success: bool = False, ip: str = "", username: str = "", **_ignored: Any) -> None:
        """登录结果回调（接到 AuthService.audit_hook）：失败计数，成功清零。"""
        now = time.monotonic()
        key = (ip, username)
        with self._lock:
            if success:
                self._failures.pop(key, None)
                return
            attempts = self._failures.get(key)
            if attempts is None:
                attempts = deque()
                self._failures[key] = attempts
            attempts.append(now)
            while attempts and attempts[0] < now - self.window:
                attempts.popleft()
            if len(attempts) >= self.limit:
                self._blocked[key] = now + self.block
                attempts.clear()

    def _sweep(self, now: float) -> None:
        """每分钟清一次过期记录，避免长期运行时字典无限增长。"""
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        for key in [item for item, until in self._blocked.items() if until <= now]:
            self._blocked.pop(key, None)
        for key in [item for item, queue in self._failures.items() if not queue or queue[-1] < now - self.window]:
            self._failures.pop(key, None)


def _login_audit(throttle: LoginThrottle | None, db: Any) -> Any:
    """登录事件的回调：写服务器日志与控制台操作日志；同时喂给失败限流。"""

    def hook(**kwargs: Any) -> None:
        success = bool(kwargs.get("success"))
        username = str(kwargs.get("username") or "")
        ip = str(kwargs.get("ip") or "")
        logger.log(
            logging.INFO if success else logging.WARNING,
            "登录%s：用户 %s，来源 %s",
            "成功" if success else "失败",
            username or "-",
            ip or "-",
        )
        # 登录成功 / 失败记进控制台操作日志（统计页的“失败操作”里能看到谁在反复输错口令）
        write_audit(
            db,
            action="登录" if success else "登录失败",
            username=username,
            role=str(kwargs.get("role") or ""),
            ip=ip,
            target=username,
            success=success,
        )
        if throttle is not None:
            throttle.record(**kwargs)

    return hook


def create_app(
    database: HubDatabase | None = None,
    auth_service: AuthService | None = None,
    storage: ArtifactStorage | None = None,
    *,
    role: str = "hub",
    sites_dir: Any = None,
    firmware_root: Any = None,
    update_root: Any = None,
    exports_dir: Any = None,
    machine_files_root: Any = None,
    uplink_autostart: bool = True,
    discovery_port: int | None = None,
) -> FastAPI:
    """构建 Hub / 云端应用；测试可传入临时数据库/制品目录。

    ``role`` 是 ``hub``（厂内主数据服务端）或 ``cloud``（云端汇总服务）；
    ``sites_dir`` 是云端各站点数据目录的根（默认数据目录下的 sites/）；
    ``firmware_root`` 是固件仓库目录（默认数据目录下的 firmware/，测试传临时目录）；
    ``update_root`` 是在线更新包仓库目录（默认数据目录下的 updates/，测试传临时目录）；
    ``exports_dir`` 是数据导出任务的产物目录（默认数据目录下的 exports/，测试传临时目录）；
    ``machine_files_root`` 是机器文件库根目录（默认数据目录下的 machine_files/，测试传临时目录）；
    ``uplink_autostart=False`` 时不启动上报线程（测试里手动驱动 ``run_once``）；
    ``discovery_port`` 是终端自动发现用的 UDP 端口，缺省取 ``[hub] discovery_port``（再缺省与网页端口同号），
    传 0 表示不提供自动发现（单元测试用它，免得在真实的 UDP 端口上监听）。
    """
    if role not in ROLES:
        raise ValueError(f"未知的运行角色：{role!r}（只能是 {' / '.join(ROLES)}）")
    db = database or HubDatabase()
    # 没有单独传账号服务时用主服务端的功能目录（看板统计 / 流程 / 固件 / 维修 / 系统管理等），不是终端那套
    auth = auth_service or AuthService(db, features=FEATURES, role_defaults=ROLE_DEFAULTS)
    # 与终端区分会话 Cookie 名（浏览器 Cookie 不分端口），Hub / 云端也各自独立
    auth.cookie_name = "pilot_hub_session" if role == "hub" else "pilot_cloud_session"
    artifacts = storage or ArtifactStorage(artifacts_dir())
    ctx = HubContext(db, artifacts, role=role, sites_dir=sites_dir, firmware_root=firmware_root, update_root=update_root)
    # 数据导出中心（P6）：后台任务管理器，导出文件落在数据目录 exports/<task_id>/
    from .export_center import ExportManager, create_export_router

    ctx.exports = ExportManager(db, artifacts, exports_dir or hub_config.artifacts_dir().parent / "exports")
    if role == "hub":
        # 机器文件库（P8）：出厂 TF 卡源文件总库，按机型分目录落在数据目录 machine_files/<机型>/
        from .machine_files import MachineFilesManager

        ctx.machine_files = MachineFilesManager(machine_files_root or hub_config.artifacts_dir().parent / "machine_files")
        ctx.uplink = UplinkManager(db, db.path.parent, artifacts)
        ctx.journal = ctx.uplink.journal
        # 数据备份（在线备份 hub.db + 固件仓，与终端同一个 BackupManager）与后台维护
        # （清超期老化轮次/操作日志、按设置自动备份）：系统页「立即备份 / 立即清理」也走它们
        ctx.backups = BackupManager(db, db_file_name=db.path.name)
        ctx.maintenance = Maintenance(db, ctx.backups)
        # 终端自动发现的 UDP 应答：网址按启动配置里的端口和监听地址（没登记启动配置时按默认端口、全部网卡）
        web = terminal_config.active_settings()
        ctx.discovery = DiscoveryService(
            ctx,
            port=discovery_port if discovery_port is not None else hub_config.discovery_port(web),
            web_port=web.port if web is not None else terminal_config.HUB_DEFAULT_PORT,
            tls=web.tls if web is not None else False,
            web_host=web.host if web is not None else "",
            advertise_url=hub_config.advertise_url(web),
        )
    throttle = LoginThrottle() if login_throttle() else None
    auth.login_guard = throttle.guard if throttle is not None else None
    auth.audit_hook = _login_audit(throttle, db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """启动时建表、初始化账号、做例行清理（与上报线程）；退出时停线程。"""
        # 在线更新的启动对账：上次安装切到目标版本记成功，中途断掉的记失败（终端与 hub/cloud 同一套）
        from ..updater import settle_pending_update

        settle_pending_update()
        if role == "cloud":
            # 公网服务只留 admin 默认账号（operator 默认账号带公开的初始密码，没有留着的理由）
            db.initialize(accounts=("admin",))
            # 已登记的站点库现在就打开：建表/迁移在启动时完成，而不是等第一次请求
            for code in ctx.site_codes():
                ctx.data_for(code)
        else:
            db.initialize()
            # 本服务端的固定标识现在就生成好：握手、自助接入、自动发现的应答里都要带它
            instance_id(db)
            ctx.uplink.reload()
            if uplink_autostart:
                ctx.uplink.start()
            # 「允许终端自动发现本服务端」开着的话，开始应答局域网里的探测
            ctx.discovery.start()
            # 数据维护：启动先跑一轮（清超期数据 + 到期自动备份），之后每 6 小时一轮；
            # run_once 有自己的锁，与「立即清理」按钮并发也排队执行
            ctx.maintenance.start()
        # 例行清理：超期的控制台操作日志；固件仓库里登记没成功留下的孤儿文件和上传中断的临时文件；
        # 更新包清单里文件已经不在的发布（恢复了旧备份之后常见）直接撤销，免得终端去下载一个 410
        prune_console_audit(db)
        if role == "hub":
            ctx.firmware.sweep_orphans(db.all)
        from .update import sweep_missing_packages

        sweep_missing_packages(db, ctx.updates)
        yield
        if role == "hub":
            ctx.uplink.stop()
            ctx.discovery.stop()
            ctx.maintenance.stop()

    hub = FastAPI(title=_TITLES[role], version=APP_VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)
    # 供测试与运维脚本拿到上报管理器/上下文/登录限流器（不在接口里暴露）
    hub.state.uplink = ctx.uplink
    hub.state.context = ctx
    hub.state.login_throttle = throttle
    if role == "hub":
        hub.state.backups = ctx.backups
        hub.state.maintenance = ctx.maintenance

    @hub.middleware("http")
    async def authenticate_request(request: Request, call_next: Any) -> Any:
        """会话鉴权：/api/v1 走 Bearer，其余 /api 必须登录；按功能授权（仅账号权限管理固定仅管理员）。"""
        path = request.url.path
        if path.startswith("/api/v1/"):
            return await call_next(request)
        if not (path == "/api" or path.startswith("/api/")) or path in _PUBLIC_API_PATHS:
            response = await call_next(request)
            if path.startswith(("/static/", "/legacy-static/")):
                # 管理页的脚本和样式升级后要立刻换新：每次都向服务端确认一次（没改就是 304）。
                # 不给 Cache-Control 的话浏览器会按启发式规则缓存一阵子，旧脚本连新接口容易出错
                response.headers["Cache-Control"] = "no-cache"
            return response
        user = auth.user_from_token(request.cookies.get(auth.cookie_name))
        if user is None:
            return JSONResponse(status_code=401, content={"detail": "登录已失效，请重新登录"})
        request.state.user = user
        if not allowed(user, request.method, path):
            # 越权尝试由外侧的操作日志中间件记下（“越权访问（已拒绝）”）
            return JSONResponse(
                status_code=403,
                content={"detail": denied_detail(request.method, path)},
            )
        return await call_next(request)

    @hub.get("/api/health", include_in_schema=False)
    def health() -> dict[str, str]:
        """健康检查：启动器/监控探测用，不需要登录；role 让管理页在登录前就知道该显示哪一套界面。"""
        return {"status": "ok", "service": "hub", "role": role, "version": APP_VERSION}

    @hub.exception_handler(RequestValidationError)
    async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        """参数校验失败统一回 422：不回显用户输入——pydantic 的 input 会把提交的口令明文
        带进响应体（第四轮测试 BUG-28），只保留字段位置、原因、类型与约束值。"""
        errors = [
            {key: item for key, item in error.items() if key not in ("input", "url")}
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    hub.include_router(create_auth_router(auth))
    hub.include_router(create_admin_router(ctx))
    hub.include_router(create_v1_router(ctx))
    # 终端自助接入（不需要 token：凭接入码或开放接入）——云端不提供，路由里直接 403
    hub.include_router(create_enroll_router(ctx, throttle))
    hub.include_router(create_master_router(ctx))
    hub.include_router(create_flow_draft_router(ctx))
    hub.include_router(create_export_router(ctx))
    hub.include_router(create_relay_router(ctx))
    hub.include_router(create_ingest_router(ctx))
    # 实时状态与看板统计：云端本期不转发终端心跳，实时接口在那里只返回“不支持”
    hub.include_router(create_live_router(ctx))
    hub.include_router(create_dashboard_router(ctx))
    # 各统计页：老化、烧录、测试项与 SPC、工站效率、操作日志、SN 追溯
    hub.include_router(create_stats_router(ctx))
    # 控制台可写接口：流程（草稿 / 发布 / 停用 / 删除 / 下发进度）、产品工站、通讯项目录、报告与回收站、
    # 维修登记与不良代码。查询在云端按站点可用，写接口在云端一律 403（见各自的 require_writable）
    hub.include_router(create_console_router(ctx))
    hub.include_router(create_repairs_router(ctx))
    hub.include_router(create_audit_router(ctx))
    if not ctx.cloud:
        # 固件只在厂内 Hub 上保存与分发：设备侧下载 + 控制台的上传 / 校验 / 删除
        hub.include_router(create_firmware_router(ctx))
        hub.include_router(create_firmware_console_router(ctx))
        # 机器文件库（P8）：出厂 TF 卡源文件总库，控制台上传管理 + 终端按 sha256 差异拉取
        hub.include_router(create_machine_files_router(ctx))
        hub.include_router(create_machine_files_master_router(ctx))
        from .sn_guard import create_sn_guard_router
        hub.include_router(create_sn_guard_router(ctx))
        # 在线更新：设备侧的清单与文件下载（终端来拉），控制台的上传 / GitHub 拉取 / 自安装
        hub.include_router(create_update_device_router(ctx))
        # 终端自助接入的设置与接入码（接入方式、自动发现开关、通用 / 专属接入码）
        hub.include_router(create_enrollment_router(ctx))
        from .terminal_accounts import create_terminal_accounts_router, create_terminal_user_features_route
        hub.include_router(create_terminal_accounts_router(ctx))
        hub.include_router(create_terminal_user_features_route())
    hub.include_router(create_update_console_router(ctx))

    # 控制台：Vue 构建产物里的 hub.html（与终端页面同一次构建）。产物缺失时首页回退到随包的轻量管理页，
    # 它始终保留在 /legacy（样式与脚本挂在 /legacy-static）
    legacy_dir = hub_static_dir()
    if legacy_dir.is_dir():
        hub.mount("/legacy-static", StaticFiles(directory=legacy_dir), name="hub-legacy-static")
    console_page = console_dir() / "hub.html"
    if console_page.parent.is_dir():
        hub.mount("/static", StaticFiles(directory=console_page.parent), name="hub-static")

    @hub.get("/", include_in_schema=False)
    def index() -> Any:
        """控制台入口；没有构建产物时回退到轻量管理页，再不行给出明确提示，而不是 404。"""
        if console_page.is_file():
            return FileResponse(console_page, headers={"Cache-Control": "no-cache"})
        page = legacy_dir / "index.html"
        if page.is_file():
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
        return JSONResponse(status_code=500, content={"detail": f"找不到控制台页面文件：{console_page}"})

    @hub.get("/legacy", include_in_schema=False)
    def legacy() -> Any:
        """旧版轻量管理页（无样式表格）：控制台打不开时的备用入口。"""
        page = legacy_dir / "index.html"
        if not page.is_file():
            return JSONResponse(status_code=404, content={"detail": "没有找到旧版管理页文件"})
        return FileResponse(page, headers={"Cache-Control": "no-cache"})

    # 控制台操作日志：路由都登记完之后再建立“实际路径 → 路由模板”的对照，日志里不出现具体 ID 路径。
    # 中间件后注册 = 外层，所以登录用户（认证中间件解析出来的）和被它拒绝的 403 它都看得到
    console_audit = ConsoleAuditLog(db)
    console_audit.attach(hub)
    hub.add_middleware(ConsoleAuditMiddleware, store=console_audit)

    return hub


def build_app(role: str = "hub") -> FastAPI:
    """按角色构建模块级应用（数据库与制品目录取启动配置里的数据目录）。"""
    database = HubDatabase()
    return create_app(
        database,
        AuthService(database, features=FEATURES, role_defaults=ROLE_DEFAULTS),
        ArtifactStorage(artifacts_dir()),
        role=role,
    )


#: 模块级应用：``testsystem --hub`` / ``testsystem --cloud`` 用 uvicorn 直接加载
app = build_app("hub")
cloud_app = build_app("cloud")
