"""FastAPI 应用：全部 HTTP API 与静态页面托管。

路由分组：
- /api/auth/*        登录、会话与账号管理（auth.py 提供路由，此处统一鉴权）
- /api/scripts*      测试流程的编译、保存、停用（保存即固化版本）；Excel 表格导入与模板下载
- /api/protocols*    通讯协议配置与连接测试
- /api/firmware*     固件仓登记/上传/校验；/api/flashers 烧录后端
- /api/settings      工位策略；/api/mes/* MES 配置、报文预览与主数据同步维护
- /api/test-runs*    扫码预检、开始测试、运行状态轮询（生产执行核心）
- /api/reports*      报告查询、下载、MES 上传、回收站（删除/恢复/彻底删除，仅管理员）
- /api/aging*        老化测试：多通道并行循环执行流程，每个通道一个子进程（aging.py）
- /api/backup*       数据备份（创建、列表、下载、删除）；/api/maintenance 立即清理过期记录
- /api/audit-logs    操作日志（仅管理员）

鉴权模型：除健康检查与登录外的 /api 请求都经过 authenticate_request 中间件；
操作工只放行生产必需的只读接口与扫码/开始测试，其余写操作要求管理员。

跨功能的协作：
- 通讯资源（串口/设备）同一时刻只能被一方使用：生产测试、单步调试、手动控制在服务进程里登记
  （comm_resources.RESOURCES），老化通道由 aging_manager 统计；建连前互相检查并给出“谁占着”的提示；
- 关键操作写入操作日志（audit.AuditMiddleware 挂在认证中间件内侧，记录所有写请求）。
"""
from __future__ import annotations

import csv
import functools
import io
import json
import math
import os
import re
import sqlite3
import string
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr

from .change_note import require_change_note
from .aging import AgingError, AgingManager
from .audit import AuditLog, AuditMiddleware
from .auth import AuthService, create_auth_router
from .backup import BackupError, BackupManager
from .carvera import (
    COMM_LOG,
    PTYPE_CTRL_MULTI,
    PTYPE_CTRL_SINGLE,
    SINGLE_BYTE_COMMANDS,
    FrameError,
    frame_type_name,
    pack_frame,
    parse_frame,
    parse_hex_bytes,
)
from .comm_resources import RESOURCES, resource_key, resource_label
from .compiler import ScriptValidationError, compile_script, iter_test_nodes, lint_script
from .config import active_settings
from .config import data_dir as config_data_dir
from .config import static_dir
from .data_codec import DataCodecError, build_frame, validate_codec_config
from .database import DEFAULT_FLASHER_CONFIG, DEFAULT_MES_CONFIG, DEFAULT_SETTINGS, Database
from .executor import TestExecutor
from .partial_retest import build_chain_info, build_partial_plan
from .manual_session import ManualCarveraSession
from .serial_ports import describe_serial_error, detection_snapshot, resolve_carvera_port
from .flash_jobs import FlashJobManager
from .hubsync import hub_settings
from .hubsync import ingest as hub_ingest
from .hubsync import master as hub_master
from .hubsync import sn_guard as hub_sn_guard
from .hubsync.manager import SyncManager
from .flasher import (
    FlashError,
    ILLEGAL_FIRMWARE_NAME_CHARS,
    WINDOWS_RESERVED_FILE_NAMES,
    activate_firmware,
    count_component_usage,
    create_flasher,
    delete_flash_record,
    delete_firmware,
    find_firmware,
    flasher_catalog,
    has_flasher,
    load_firmware_index,
    normalize_flasher_profiles,
    purge_flash_records,
    register_firmware,
    rename_component_entries,
    resolve_flasher_profile,
    resolve_firmware_targets,
    serial_port_key,
    with_serial_port,
)
from .flow_table import FlowTableError, export_workbook, import_table, template_workbook
from .maintenance import Maintenance
from .mes import MESUploadError, MESUploadInProgress, MESUploader, build_payload
from .mes_master import MESMasterConflictError, MESMasterData, MESMasterError, MESMasterMissingError, MESSyncError
from .protocol_definitions import DEFAULT_PROTOCOL_CONFIGS, PRESET_COMM_ITEMS, describe_comm_config
from .protocols import ProtocolError, create_protocol, discover_carvera_devices, protocol_type_info
from .signals import SignalError, normalize_signals, read_signals, signal_catalog
from .updater import (
    UpdateError,
    UpdateManager,
    discard_leftover,
    is_newer_version,
    parse_package_name,
    platform_tag,
    receive_upload,
    settle_pending_update,
    updates_dir,
    verify_archive,
)
from .utils import (
    attachment_headers,
    trash_revision,
    json_dumps,
    local_date_bounds_utc,
    local_day_bounds_utc,
    local_time_text,
    log_exception,
    new_id,
    regex_backtracking_risk,
    regex_within_limit,
    utc_now,
    utc_time_before_days,
)
from .version import APP_VERSION

database = Database()
executor = TestExecutor(database)
auth_service = AuthService(database)
aging_manager = AgingManager(database)
# 烧录台：多工位并行手动烧录；老化通道在子进程里占的资源要提交前另行检查
flash_jobs = FlashJobManager(database, occupied_resources=aging_manager.occupied_resources)
# 下面三个都通过函数在用到时才取数据库对象（测试里会整体替换 database，这样它们始终跟着当前库走）
audit_log = AuditLog(lambda: database)
backups = BackupManager(lambda: database)
maintenance = Maintenance(lambda: database, aging_manager, audit_log, backups)
# 主数据/测试数据同步：后台线程按终端设置里的 hub 配置推送与拉取，未启用时只休眠
sync_manager = SyncManager(lambda: database)
# 在线更新：后台线程按周期向 hub 检查新版本并自动下载校验（安装由管理员在「系统更新」页一键触发）
update_manager = UpdateManager(lambda: database)
auth_service.audit_hook = audit_log.record
auth_service.user_changed = lambda op, username: hub_master.enqueue_user_change(database, username, op=op)
# 运行结束（报告与 MES 上传都处理完）后释放它占住的串口/设备
executor.on_finished = lambda run_id: RESOURCES.release(f"run:{run_id}")


def apply_hub_provisioning() -> None:
    """把配置文件 ``[hub]`` 段 / ``TESTSYSTEM_HUB_*`` 预置的同步项（地址、接入码…）写进同步配置。

    每次启动都做，且在同步线程启动之前：配置里写了的项以配置为准（页面上改过也会被改回去），
    一项都没写时全部由「数据同步」页管理。
    """
    settings = active_settings()
    hub_settings.apply_provisioning(database, settings.hub.items() if settings is not None else {})


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动时初始化数据库（建表/迁移/默认数据）并收尾中断的运行；停止时收尾老化通道。"""
    database.initialize()
    apply_hub_provisioning()
    # 在线更新对账：上次安装若已切到目标版本记成功，中途断掉的记失败
    settle_pending_update()
    database.recover_interrupted_runs()
    flash_jobs.recover()
    aging_manager.start()
    maintenance.start()
    sync_manager.start()
    update_manager.start()
    yield
    update_manager.stop()
    sync_manager.stop()
    maintenance.stop()
    aging_manager.shutdown()
    flash_jobs.shutdown()
    executor.shutdown()


app = FastAPI(
    title="Pilot 生产测试系统",
    description="SN 追溯、低代码测试编排、多协议通讯与 MES 报告上传",
    version=APP_VERSION,
    lifespan=lifespan,
)
app.include_router(create_auth_router(auth_service))
# 操作日志压在认证中间件内侧（先注册的在里层）：这样记录时能拿到已解析的登录用户
app.state.change_database = lambda: database
app.add_middleware(AuditMiddleware, store=audit_log)


def _json_safe(value: Any) -> Any:
    """把 NaN / Infinity 这类 JSON 不允许的浮点值换成文本标记，递归处理容器。

    参数校验失败的 422 会把非法输入原样回显；不替换的话，回显那一步自己就序列化失败
    （json.dumps 的 allow_nan=False），客户端收到 500 而不是校验原因。
    """
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if value != value else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """参数校验失败统一回 422：错误里的非法输入（NaN / Infinity 等）先转成 JSON 安全的文本。

    pydantic 的错误条目默认带 input/url：input 会把用户提交的口令等敏感字段原样回显进响应
    （第四轮测试 BUG-28），url 是文档链接，都不外发——只保留字段位置、原因、类型与约束值。
    """
    errors = [
        {key: _json_safe(item) for key, item in error.items() if key not in ("input", "url")}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


# 接口 → 功能映射（自上而下首条命中生效）：
#   None   登录即可访问（多页共用的只读基础数据，如执行台的产品/工站下拉）
#   集合   拥有任一功能即可访问（如流程文件下拉同时服务流程编排与手动控制）
#   未命中  仅管理员（默认拒绝：新增接口不会意外暴露给非管理员）
_FEATURE_RULES: tuple[tuple[str, str, frozenset[str] | None], ...] = (
    ("*", "/api/auth/me", None),
    ("*", "/api/auth/password", None),
    ("*", "/api/auth/users", frozenset()),  # 账号管理与功能分配：仅管理员
    ("GET", "/api/dashboard", None),
    ("GET", "/api/settings", None),
    # 主数据同步：状态/冲突/重试给有 sync 功能的工程师；改配置仅管理员
    ("PUT", "/api/hub/config", frozenset()),
    ("*", "/api/hub", frozenset({"sync"})),
    ("GET", "/api/scripts", None),
    ("*", "/api/scripts", frozenset({"scripts"})),
    # 调试副本：编辑/提交/放弃走流程编排功能（单步调试跑副本也在这里面）
    ("*", "/api/script-copies", frozenset({"scripts"})),
    # 策略来源（本机覆盖 vs Hub 模板）：登录即可读，编辑器/设置页都用来标注
    ("GET", "/api/policy-sources", None),
    # 软件更新（P4 自助更新，按接口粒度开放）：查看/检查/安装给 update 功能（操作员/工程师默认都有）；
    # 上传包 / 清理残留 / 自动检查开关不加规则，仍仅管理员（默认拒绝）
    ("GET", "/api/update/status", frozenset({"update"})),
    ("POST", "/api/update/check", frozenset({"update"})),
    ("POST", "/api/update/install", frozenset({"update"})),
    ("GET", "/api/mes/products", None),
    ("GET", "/api/mes/stations", None),
    ("*", "/api/mes", frozenset({"mes"})),
    # 扫码/开始测试：生产测试与流程编排共用；单步调试的控制接口在处理函数里另外要求流程编排功能。
    # 未结束的调试运行（流程编排页刷新后找回调试窗口）只有流程编排能查：这条要排在上面那条前面才生效（首条命中）
    ("GET", "/api/test-runs/debug-active", frozenset({"scripts"})),
    ("*", "/api/test-runs", frozenset({"production", "scripts"})),
    ("POST", "/api/camera-inspect-frame", frozenset({"production", "scripts"})),
    # 删除报告（移入回收站、彻底删除）与清空回收站、恢复报告：仅管理员。
    # 恢复与清空没法用前缀单独放行，在处理函数里判断角色
    ("DELETE", "/api/reports", frozenset()),
    ("POST", "/api/reports", frozenset({"mes"})),  # 报告重传 MES 属 MES 操作
    ("*", "/api/reports", frozenset({"production", "reports"})),
    ("*", "/api/manual/carvera/comm-log", frozenset({"manual", "protocols"})),
    # 串口列表（只枚举、不连接）：通讯配置/流程编排页用它显示“识别到 MakeraZ1”与端口下拉
    ("GET", "/api/manual/carvera/ports", frozenset({"manual", "protocols", "scripts"})),
    ("*", "/api/manual", frozenset({"manual"})),
    ("*", "/api/protocols/carvera/files", frozenset({"manual", "scripts", "protocols"})),
    ("*", "/api/protocols", frozenset({"protocols"})),
    # 通讯项摘要给流程编辑器用（只读、不含密码）；帧预览由流程编排的动作编辑器调用
    ("GET", "/api/comm-items", frozenset({"scripts", "protocols"})),
    ("POST", "/api/comm/frame-preview", frozenset({"scripts"})),
    # 服务器目录浏览（固件登记、烧录工具路径等页面选择服务器上的文件用）：仅管理员。
    # 它能枚举服务器上任意目录的文件名和大小，不能开放给普通功能角色。
    ("GET", "/api/local-files", frozenset()),
    # 烧录台（flash 功能）要读固件仓清单、烧录通道配置和串口列表：只读接口放宽给 flash；
    # 固件/通道的增删改仍只在固件烧录功能里（GET 规则要排在对应 * 规则前面才生效）
    ("GET", "/api/firmware", frozenset({"firmware", "flash"})),
    ("GET", "/api/flasher/profiles", frozenset({"firmware", "flash", "scripts"})),
    ("*", "/api/firmware", frozenset({"firmware"})),
    # 烧录台行内参数随任务下发，不改写生产流程共用的命名通道；测试连接与后端目录对 flash 放开
    ("POST", "/api/flasher/test", frozenset({"firmware", "flash"})),
    ("GET", "/api/flashers", frozenset({"firmware", "flash"})),
    ("*", "/api/flasher", frozenset({"firmware"})),
    ("*", "/api/flashers", frozenset({"firmware"})),
    # 烧录台工作台状态（已选工位与每行已保存参数）：烧录台功能读写
    ("*", "/api/flash-bench", frozenset({"flash"})),
    # 烧录台（手动批量烧录、多工位并行）：烧录台功能
    ("*", "/api/flash-jobs", frozenset({"flash"})),
    # 删除烧录追溯只允许烧录台功能；reports / firmware 角色只读查询与导出
    ("DELETE", "/api/flash-records", frozenset({"flash"})),
    # 烧录记录（按 SN 追溯、导出 CSV、下载工具日志）：烧录台/报告中心/固件烧录均可查
    ("*", "/api/flash-records", frozenset({"flash", "reports", "firmware"})),
    # 串口列表给烧录通道/通讯配置/手动控制/老化通道的连接下拉用（只读枚举，不建立连接）
    ("GET", "/api/serial-ports", frozenset({"firmware", "flash", "protocols", "manual", "aging"})),
    # 老化测试：任务、通道的启动/停止与记录导出（扫码/不扫码都在这个功能里）
    ("*", "/api/aging", frozenset({"aging"})),
)


def _required_features(method: str, path: str) -> frozenset[str] | None:
    """返回访问接口所需的功能集合：None 登录即可；空集仅管理员；集合任一可满足。"""
    for rule_method, root, features in _FEATURE_RULES:
        if rule_method != "*" and rule_method != method:
            continue
        if path == root or path.startswith(f"{root}/"):
            return features
    return frozenset()


#: 不需要登录的接口：健康检查（启动器探测）、登录/登出、登录页的初始账号提示
_PUBLIC_API_PATHS = frozenset({"/api/health", "/api/auth/login", "/api/auth/logout", "/api/auth/login-hints"})

#: 交互式接口文档与 OpenAPI 清单不在 /api 下，但会把全部接口结构公开出去：同样要求登录
_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})


@app.middleware("http")
async def authenticate_request(request: Request, call_next: Any) -> Any:
    """认证与授权中间件：解析会话 Cookie，未登录 401，无功能权限 403。"""
    path = request.url.path
    if not (path == "/api" or path.startswith("/api/")) or path in _PUBLIC_API_PATHS:
        if path in _DOCS_PATHS and auth_service.user_from_token(request.cookies.get(auth_service.cookie_name)) is None:
            return JSONResponse(status_code=401, content={"detail": "登录后才能查看接口文档"})
        return await call_next(request)
    user = auth_service.user_from_token(request.cookies.get(auth_service.cookie_name))
    if user is None:
        return JSONResponse(status_code=401, content={"detail": "登录已失效，请重新登录"})
    request.state.user = user
    if user["role"] != "admin":
        required = _required_features(request.method, path)
        if required is not None and not required.intersection(user["features"]):
            # 越权尝试留痕：谁想动没权限的功能（被拒的请求到不了里层的操作日志中间件，这里直接记）
            client = request.client or (None,)
            audit_log.record(
                action="越权访问（已拒绝）", username=user["username"], role=user["role"],
                ip=client[0] or "", target=f"{request.method} {path}", status_code=403, success=False,
            )
            return JSONResponse(status_code=403, content={"detail": "没有该功能的访问权限，请联系管理员分配"})
    return await call_next(request)


# ---- SN 正则的安全护栏 ----


def _sn_pattern_risk(pattern: str) -> str:
    r"""SN 规则里有没有会让扫码接口长时间卡住的写法（嵌套的可变长度重复，如 ``(a+)+$``；相邻且能匹配同样字符的可变长度片段，如 ``a*a*b``、``.*\d+x``）；返回空串表示没问题。"""
    risk = regex_backtracking_risk(pattern)
    return f"SN 规则里{risk}（例如 (a+)+、a*a*b、.*\\d+x），遇到不匹配的输入会长时间卡住，请简化写法" if risk else ""


class ScriptPayload(BaseModel):
    """流程保存/校验请求体：definition 为低代码流程 JSON（v1 步骤式或 v2 控制流）。"""

    expected_version: int | None = Field(default=None, ge=0)
    definition: dict[str, Any]


class CopyCreatePayload(BaseModel):
    """调试副本创建请求：从哪条已发布流程复制（每流程同时只保留一份副本）。"""

    script_id: int


class MoveScriptPayload(BaseModel):
    """流程移动请求体：只改归属的产品与工站，不动流程步骤内容。"""

    expected_version: int | None = None

    product_model: str = Field(default="", max_length=64)
    station_code: str = Field(default="", max_length=64)


class SNPayload(BaseModel):
    """扫码预检请求体：station 为执行台选中的测试工站（缺省回退终端工站）。"""

    sn: str = Field(min_length=1, max_length=128)
    script_id: int
    station: str | None = Field(default=None, max_length=64)


class StartPayload(SNPayload):
    """开始测试请求体；operator 字段仅为兼容保留，实际取登录用户名（防伪造）。"""

    operator: str | None = Field(default=None, max_length=64)
    # 单步调试：{"mode": "breakpoint"|"only"|"from", "breakpoints": [步骤ID], "target": 步骤ID,
    # "step_unit": "item"|"action", "action_breakpoints": ["步骤ID#动作序号"]}
    # breakpoint 从头执行按断点暂停；only 只执行 target；from 从 target 开始往后执行。
    # step_unit 为「单步」的初始粒度（默认 item 按测试项；action 按动作，only/from 以此启动才有暂停点）；
    # action_breakpoints 为动作断点（仅断点模式）。调试运行不生成报告、不计复测次数
    debug: dict[str, Any] | None = None
    # 生产执行台发起时打开：on_fail=stop 的测试项失败后弹窗询问操作员「继续后续测试 / 停止」；
    # 未勾选失败后询问重测的测试项也适用（勾了重测的弹窗自带「继续后续测试」按钮）
    ask_on_fail: bool = False
    # 单步调试跑调试副本：给出副本 id 时定义取 script_debug_copies（副本编辑不影响生产脚本）
    copy_id: int = 0


class PartialRetestPayload(BaseModel):
    """正式局部补测范围请求；变量继承只传变量名，取值由服务端从链快照读取。"""

    mode: str
    target_item_id: str | None = None
    item_ids: list[str] = Field(default_factory=list)
    include_prerequisites: bool = False
    inherit_variables: list[str] = Field(default_factory=list)
    confirm_hardware: bool = False
    reason: str = Field(default="", max_length=500)


class ConfigPayload(BaseModel):
    """通用配置请求体：协议通讯、MES 等以 JSON 对象整体读写的配置。"""
    config: dict[str, Any]


class CommItemCreatePayload(BaseModel):
    """新建自定义通讯项：protocol 为协议类型（serial、can…），label 为显示名（如“串口-主板”）。"""

    protocol: str = Field(min_length=1, max_length=32)
    label: str = Field(min_length=1, max_length=40)


class CommItemLabelPayload(BaseModel):
    """修改通讯项显示名。"""

    label: str = Field(min_length=1, max_length=40)


class FramePreviewPayload(BaseModel):
    """结构化帧预览请求：frame 为字段表（与动作里的 frame 相同），variables 为示例变量值（如 {"cmd": 1}）。"""

    frame: dict[str, Any]
    variables: dict[str, Any] = {}


class SettingsPayload(BaseModel):
    """系统设置请求体：所有项都可选，没传的保持原值（工位策略表单和备份策略表单各提交自己那一部分）。"""

    station_id: str | None = Field(default=None, min_length=1, max_length=64)
    operator: str | None = Field(default=None, min_length=1, max_length=64)
    sn_pattern: str | None = Field(default=None, min_length=1, max_length=500)
    sn_hub_guard: bool | None = None
    sn_offline_policy: str | None = Field(default=None, pattern="^(local|allow|forbid)$")
    auto_upload: bool | None = None
    # 调试模式：同步与自动查找强制停用、运行不进同步发包队列，页面顶部常显调试横幅（仅管理员可切）
    debug_mode: bool | None = None
    # 测试报告本地归档目录：相对路径按数据目录解析，空 = 关闭（设置页可以填任意本地/网络盘路径）
    report_save_dir: str | None = Field(default=None, max_length=500)
    max_retests: int | None = Field(default=None, ge=0, le=20)
    max_parallel_tests: int | None = Field(default=None, ge=1, le=32)
    auto_start: bool | None = None
    flash_job_parallel: int | None = Field(default=None, ge=1, le=16)
    flash_stall_timeout_s: int | None = Field(default=None, ge=30, le=3600)
    aging_keep_days: int | None = Field(default=None, ge=0, le=3650)
    auto_backup: bool | None = None
    backup_interval_hours: int | None = Field(default=None, ge=1, le=720)
    backup_keep: int | None = Field(default=None, ge=1, le=100)
    audit_keep_days: int | None = Field(default=None, ge=0, le=3650)


class FirmwareRegisterPayload(BaseModel):
    """固件登记请求体：固件来源路径、版本号、适用产品型号、部件与描述。

    同名固件登记为版本历史里的一条；set_active=False 只入库不改「当前版本」指针。
    """
    source: str = Field(min_length=1, max_length=500)
    version: str = Field(min_length=1, max_length=64)
    product_model: str = Field(default="", max_length=64)
    component: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=500)
    set_active: bool = True


class FirmwareComponentPayload(BaseModel):
    """固件部件新增请求体：部件名（固件管理页「部件管理」维护）。"""
    name: str = Field(min_length=1, max_length=64)


class FirmwareComponentRenamePayload(BaseModel):
    """固件部件改名请求体：新部件名（引用该部件的固件条目会一并更新）。"""
    name: str = Field(min_length=1, max_length=64)


class FlasherConfigPayload(BaseModel):
    """烧录器配置请求体：烧录后端类型及其参数字典。"""
    backend: str = Field(min_length=1, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)


class FlasherProfilePayload(BaseModel):
    """一条烧录通道：名字 + 后端 + 该后端的连接参数（串口/探针/器件名/基地址等）。"""
    name: str = Field(min_length=1, max_length=40)
    backend: str = Field(min_length=1, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)


class FlasherProfilesPayload(BaseModel):
    """烧录通道配置整体保存：default 指默认通道名，profiles 为全部通道。"""
    default: str = Field(min_length=1, max_length=40)
    profiles: list[FlasherProfilePayload] = Field(min_length=1)


class FlashJobItemPayload(BaseModel):
    """一条烧录台任务：烧录方式（backend + 本行参数）或命名通道 + 固件 + 可选 SN/槽位。

    烧录台行内直接选“烧录方式 + 串口”时走 backend/config，串口随任务下发，
    不写进烧录通道配置；按命名通道提交（流程/接口）时仍可只传 profile。
    """
    profile: str = Field(default="", max_length=40)
    backend: str = Field(default="", max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)
    firmware: str = Field(min_length=1, max_length=255)
    sn: str = Field(default="", max_length=64)
    target: str = Field(default="", max_length=64)
    product_model: str = Field(default="", max_length=64)
    # 行级烧录选项（erase/verify/reset/timeout_ms）：None = 全走后端默认；提交时与默认值合并后随任务保存
    options: dict[str, Any] | None = None


class FlashJobsPayload(BaseModel):
    """烧录台批量提交：一次多行（每行一个工位/目标），并行上限由系统设置控制。"""
    items: list[FlashJobItemPayload] = Field(min_length=1, max_length=32)
    station: str = Field(default="", max_length=64)


class FlashBenchRowPayload(BaseModel):
    """烧录台一个工位的持久化状态（已选连接/固件/SN/槽位 + 该行已保存的烧录参数与烧录选项）。"""
    uid: str = Field(default="", max_length=64)
    backend: str = Field(default="", max_length=64)
    param: str = Field(default="", max_length=500)
    product: str = Field(default="", max_length=128)
    firmware: str = Field(default="", max_length=500)
    sn: str = Field(default="", max_length=128)
    target: str = Field(default="", max_length=128)
    config: dict[str, Any] = Field(default_factory=dict)
    # 该行保存的任务级烧录选项（擦除/校验/复位/超时），提交时随任务下发；空 = 全走默认
    options: dict[str, Any] = Field(default_factory=dict)


class FlashBenchStatePayload(BaseModel):
    """烧录台工作台状态整体保存：程序/浏览器重启或切页返回后恢复上次的工位、参数与工位绑定的任务。"""
    rows: list[FlashBenchRowPayload] = Field(default_factory=list, max_length=64)
    # 每个工位当前绑定的任务 ID（null = 空闲）：切到别的页面再回来仍把进度显示在对应工位卡片里
    row_job_ids: list[int | None] = Field(default_factory=list, max_length=64)
    base_revision: int | None = Field(default=None, ge=0)
    client_id: str = Field(default="", max_length=64)


class MasterSyncPayload(BaseModel):
    """MES 主数据同步请求体：target 指定同步产品、工位或两者。"""
    target: str = Field(default="both", pattern="^(products|stations|both)$")


class MasterItemPayload(BaseModel):
    """MES 主数据条目请求体：产品/工位的编码、名称、规格与说明。"""
    code: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=200)
    spec: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)
    line: str = Field(default="", max_length=200)
    station_type: str = Field(default="", max_length=200)
    product_model: str = Field(default="", max_length=64)
    enabled: bool | None = None


class StopRulePayload(BaseModel):
    """停止条件的一条规则：监控变量、比较方向（gte ≥ / lte ≤）、阈值。"""

    variable: str
    operator: str = "gte"
    # 严格数字：JSON true/false 会被 lax 模式强转成 1/0，混进阈值里停止条件就判不对了
    value: StrictInt | StrictFloat


class StopConditionsPayload(BaseModel):
    """按变量值停止：任一/全部规则满足且连续 cycles 轮，通道正常结束（rules 为空 = 不启用）。"""

    mode: str = "any"
    cycles: StrictInt = Field(default=1, ge=1, le=10000)
    rules: list[StopRulePayload] = Field(default_factory=list, max_length=8)


class AgingConfigPayload(BaseModel):
    """老化参数：扫码模式、循环间隔、运行时长/循环次数（0 = 不限）、失败处理、监控变量、停止条件。"""

    scan_mode: bool = True
    interval_s: StrictInt | StrictFloat = Field(default=5, ge=1, le=3600)
    duration_minutes: StrictInt = Field(default=0, ge=0, le=525600)
    max_cycles: StrictInt = Field(default=0, ge=0, le=100_000_000)
    fail_policy: Literal["stop", "continue"] = "stop"
    fail_limit: StrictInt = Field(default=0, ge=0, le=1_000_000)
    metrics: list[str] = Field(default_factory=list, max_length=32)
    stop_conditions: StopConditionsPayload = Field(default_factory=StopConditionsPayload)


class AgingJobPayload(BaseModel):
    """新建老化任务：名称、要循环执行的流程、通道数与老化参数。

    整数字段用严格类型：普通 int 会把 JSON true 按 lax 模式强转成 1，绕过
    ``AgingManager.create_job`` 里的 bool 守卫（HTTP 路径上那道守卫永远轮不到执行）。
    """

    name: str = Field(min_length=1, max_length=64)
    script_id: StrictInt
    channels: StrictInt = Field(default=4, ge=1, le=64)
    config: AgingConfigPayload = Field(default_factory=AgingConfigPayload)


class AgingJobPatchPayload(BaseModel):
    """修改老化任务：名称与整套老化参数（对之后启动的通道生效）；不传的项保持不变。"""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    config: AgingConfigPayload | None = None


class AgingChannelsPayload(BaseModel):
    """给老化任务追加通道。"""

    count: StrictInt = Field(default=1, ge=1, le=64)


class AgingCommPayload(BaseModel):
    """通道的通讯项映射：{流程里的通讯项名字: 本通道实际使用的通讯项名字}，留空表示不替换。"""

    mapping: dict[str, str]


class AgingEndpointPayload(BaseModel):
    """通道连接方式：usb=USB 直连（WinUSB，仅 Carvera 协议流程）、serial=串口 COM、tcp=IP；空串清除。"""

    mode: Literal["", "usb", "serial", "tcp"] = ""
    port: str = Field(default="", max_length=64)
    host: str = Field(default="", max_length=128)
    tcp_port: StrictInt | None = Field(default=None, ge=1, le=65535)
    baudrate: StrictInt | None = Field(default=None, ge=1200, le=4000000)
    usb_serial: str = Field(default="", max_length=128)


class AgingScriptPayload(BaseModel):
    """通道单独选的流程：null 表示清除，回到跟随任务流程。"""

    script_id: int | None = None


class AgingSnPayload(BaseModel):
    """通道绑定 SN / 扫码上通道。"""

    sn: str = Field(min_length=1, max_length=128)


def _aging_errors(handler: Any) -> Any:
    """把老化业务错误转成 HTTP 状态码（422 参数不合法 / 404 不存在 / 409 状态冲突）。"""

    @functools.wraps(handler)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return handler(*args, **kwargs)
        except AgingError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc

    return wrapper


def _script_summary(row: sqlite3.Row) -> dict[str, Any]:
    """scripts 行 → 列表摘要输出：不带完整定义。

    列表接口被执行台下拉、流程库、老化、手动控制共用，一次返回全部流程的完整定义时，
    几百个流程就是十几 MB 的传输与解析，是列表页的主要瓶颈；这些页面只用到元数据，
    测试项数用落库时算好的 step_count，打开某个流程时再按 id 取完整定义（见 get_script）。
    """
    return {
        "id": row["id"],
        "name": row["name"],
        "product_model": row["product_model"],
        "station_code": row["station_code"] or "",
        "version": row["version"],
        "enabled": bool(row["enabled"]),
        "step_count": row["step_count"],
        "uid": row["uid"],
        "sync_state": row["sync_state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _script(row: sqlite3.Row) -> dict[str, Any]:
    """scripts 行 → API 输出（含完整定义）：单个流程的新建/更新/详情响应用。"""
    return {
        **_script_summary(row),
        "definition": json.loads(row["definition_json"]),
    }


def _validate_script_binding(definition: dict[str, Any]) -> str:
    """校验脚本绑定：产品/工站必须来自主数据（主数据非空时）；返回规范化后的工站编号。

    同一个工站可以绑定多个流程（同产品的也可以）：执行台按「产品 + 工站」列出全部候选，由操作员选用哪个。
    """
    product_model = definition["product_model"]
    station_code = str(definition.get("station_code", "")).strip()
    if database.one("SELECT 1 FROM mes_products LIMIT 1"):
        product = database.one("SELECT enabled FROM mes_products WHERE code = ?", (product_model,))
        if product is None:
            raise HTTPException(422, f"产品型号 {product_model} 不在产品主数据中，请先在 MES 页同步或本地添加")
        if not product["enabled"]:
            raise HTTPException(422, f"产品 {product_model} 已停用，不能绑定新流程")
    if station_code and database.one("SELECT 1 FROM mes_stations LIMIT 1"):
        station = database.one("SELECT enabled, product_model FROM mes_stations WHERE code = ?", (station_code,))
        if station is None:
            raise HTTPException(422, f"工站 {station_code} 不在工站主数据中，请先在 MES 页同步或本地添加")
        if not station["enabled"]:
            raise HTTPException(422, f"工站 {station_code} 已停用，不能绑定新流程")
        # 工站归属了某个产品时，只能绑该产品的流程（空 = 通用工站，不限产品）
        station_product = str(station["product_model"] or "").strip()
        if station_product and station_product != product_model:
            raise HTTPException(
                422,
                f"工站 {station_code} 属于产品 {station_product}，与流程产品 {product_model} 不一致："
                "换一个工站，或到 MES 页把该工站改成通用/对应产品",
            )
    return station_code


def _get_script(script_id: int, enabled_only: bool = True) -> sqlite3.Row:
    """取流程行；默认只取启用中的（停用流程不可再执行，历史报告不受影响）；已删除的同样不可见。"""
    row = database.one("SELECT * FROM scripts WHERE id = ? AND deleted_at IS NULL", (script_id,))
    if row is None or (enabled_only and not row["enabled"]):
        raise HTTPException(404, "测试脚本不存在或已停用")
    return row


def _debug_test_nodes(definition: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """流程里的全部测试节点（ID → 节点）：v1 顶层步骤；v2 递归到条件/并行/循环与全部子流程。

    按“流程里有没有这个节点”收集，不按调用关系：目标在被调用到的子流程里时执行器能定位到；
    在没被调用的子流程里会由执行器给出运行错误（好过在选步骤时因为调用顺序误报 422）。
    """
    if int(definition.get("schema_version") or 1) == 1:
        return {
            str(step["id"]): step
            for step in definition.get("steps", [])
            if isinstance(step, dict) and step.get("id")
        }
    found: dict[str, dict[str, Any]] = {}

    def walk(steps: list[dict[str, Any]] | None) -> None:
        """递归收集一段节点序列里的测试节点。"""
        for node in steps or []:
            if not isinstance(node, dict):
                continue
            node_type = node.get("type", "test")
            if node_type == "test":
                if node.get("id"):
                    found[str(node["id"])] = node
            elif node_type == "condition":
                walk(node.get("then"))
                walk(node.get("else"))
            elif node_type == "parallel":
                for branch in node.get("branches") or []:
                    walk(branch.get("steps") if isinstance(branch, dict) else None)
            elif node_type == "loop":
                walk(node.get("steps"))

    walk(definition.get("steps", []))
    for subflow in (definition.get("subflows") or {}).values():
        walk(subflow.get("steps") if isinstance(subflow, dict) else None)
    return found


def _debug_target_exists(definition: dict[str, Any], target: str) -> bool:
    """调试目标节点是否存在于流程定义里（v1 顶层步骤；v2 递归到条件/并行/循环与全部子流程）。"""
    return target in _debug_test_nodes(definition)


#: 动作断点的写法：测试节点 ID + # + 动作序号（从 0 起，与流程里 actions 的下标一致）
_ACTION_BREAKPOINT_PATTERN = re.compile(r"^(?P<node>[^#\s]+)#(?P<index>\d+)$")


def _debug_action_breakpoints(definition: dict[str, Any], raw: Any) -> list[str]:
    """校验并规范化调试的动作断点：每一项写成“节点ID#动作序号”，序号要在该测试项的动作范围内。

    测试项按“流程里有没有这个节点”判断（规则与调试目标一致）；返回去重后的列表，不合法直接 422。
    """
    if not isinstance(raw, list):
        raise HTTPException(422, "debug.action_breakpoints 必须是动作断点列表（写成 测试节点ID#动作序号）")
    nodes = _debug_test_nodes(definition)
    result: list[str] = []
    for item in raw:
        text = str(item).strip()
        match = _ACTION_BREAKPOINT_PATTERN.fullmatch(text)
        node = nodes.get(match.group("node")) if match else None
        if node is None:
            raise HTTPException(
                422, f"动作断点 {text} 不合法：应写成 测试节点ID#动作序号，且测试项要在流程里"
            )
        total = len(node.get("actions") or [])
        if int(match.group("index")) >= total:
            raise HTTPException(422, f"动作断点 {text} 超出该测试项的动作数量（共 {total} 个，序号从 0 起）")
        if text not in result:
            result.append(text)
    return result


def _validate_sn(sn: str) -> str:
    """按工位策略的 SN 正则做完整匹配校验；不合法返回 422，正则配置失效返回 500。"""
    sn = sn.strip()
    pattern = database.setting("sn_pattern", DEFAULT_SETTINGS["sn_pattern"])
    try:
        matched = regex_within_limit(pattern, sn, full=True) is not None
    except re.error:
        raise HTTPException(500, "SN 校验规则配置无效")
    except ValueError as exc:  # 升级前存下的 SN 规则回溯量会失控：不去匹配
        raise HTTPException(500, f"SN 校验规则有回溯风险，请在系统设置里简化：{exc}") from exc
    if not matched:
        raise HTTPException(422, f"SN 格式不符合规则：{pattern}")
    return sn


def _effective_station(station: str | None) -> str:
    """本次测试的执行工站：执行台选中的测试工站即执行工站，未指定时回退到工位策略配置的终端工站。"""
    value = (station or "").strip()
    return value or str(database.setting("station_id", DEFAULT_SETTINGS["station_id"]))


def _effective_max_retests(script: sqlite3.Row) -> int:
    """计算当前流程生效的失败复测次数上限。

    优先取流程定义中的 max_retests（流程级策略，可按产品差异化配置）；
    流程未配置时回退到工位策略中的全局 max_retests 设置。
    """
    definition = json.loads(script["definition_json"])
    value = definition.get("max_retests")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return int(database.setting("max_retests", DEFAULT_SETTINGS["max_retests"]))


def _effective_max_parallel() -> int:
    """多工位并行的上限：全部工位同时 RUNNING 的运行总数（含调试），取工位策略设置。"""
    return int(database.setting("max_parallel_tests", DEFAULT_SETTINGS["max_parallel_tests"]))


# 复测次数按“有效的正式报告”累计，口径是「SN + 流程」：同一台产品先后过几个流程（一个工站可以绑定多个流程）
# 互不影响，同一流程合格后仍禁止重复测。一次测试对应一份报告；服务重启被打断、报告生成失败的运行没有报告，
# 不算这台产品的测试次数；进了回收站的报告也不算。script_id 为空的老报告（快照里没有流程 ID）不计入任何流程。
_ATTEMPTS_SQL = (
    "SELECT COUNT(*) AS count FROM reports WHERE sn = ? AND script_id = ? AND deleted_at IS NULL "
    "AND COALESCE(report_kind, 'FULL') = 'FULL'"
)
_PASSED_SQL = (
    "SELECT 1 FROM reports WHERE sn = ? AND script_id = ? AND status = 'PASS' AND deleted_at IS NULL "
    "AND COALESCE(report_kind, 'FULL') != 'PARTIAL' LIMIT 1"
)


def _repeat_test_guard() -> bool:
    """合格 / 复测限制开关（MES 配置 repeat_test_guard.enabled，缺省开启）。

    开启：同一 SN 在同一流程上已有 PASS 报告禁止再测，正式报告数达到 1 + 复测上限禁止再测；
    关闭：任何 SN 都可以用任意流程反复测试，不管之前是 PASS 还是 FAIL（每次照常生成报告并上传 MES）。
    """
    guard = (database.setting("mes", DEFAULT_MES_CONFIG) or {}).get("repeat_test_guard")
    return not (isinstance(guard, dict) and guard.get("enabled") is False)


def _flow_comm_names(definition: dict[str, Any]) -> list[str]:
    """流程里各测试项引用的通讯项名字（没指定 comm 的就是该协议的内置项），去重并保持出现顺序。

    屏蔽（disabled）的测试项不会执行，不占用通讯资源，也不该因为它们引用的硬件忙而拦住整次运行。
    """
    names: list[str] = []
    def collect_action_comms(actions: Any) -> None:
        for action in actions or []:
            if not isinstance(action, dict):
                continue
            cname = action.get("comm")
            if cname and isinstance(cname, str) and cname not in names:
                names.append(cname)
            if isinstance(action.get("actions"), list):
                collect_action_comms(action["actions"])

    for node in iter_test_nodes(definition):
        if node.get("disabled"):
            continue
        name = str(node.get("comm") or node.get("protocol") or "")
        if name and name not in names:
            names.append(name)
        collect_action_comms(node.get("actions"))
        collect_action_comms(node.get("cleanup_actions"))
    return names


def _flow_flasher_specs(definition: dict[str, Any]) -> list[tuple[str, str]]:
    """流程里 flash 动作要用的（通道名, 运行时串口）：未指定通道走默认通道（空串），
    串口为空表示用通道里保存的串口（旧配置）。按组合去重保序；屏蔽的测试项不占用烧录通道。"""
    specs: list[tuple[str, str]] = []
    for node in iter_test_nodes(definition):
        if node.get("disabled"):
            continue
        for action in node.get("actions") or []:
            if action.get("type") == "flash":
                name = str(action.get("flasher") or "").strip()
                port = str(action.get("serialport") or "").strip()
                pair = (name, port)
                if pair not in specs:
                    specs.append(pair)
    return specs


def _flasher_profile_keys(profiles: Any, specs: list[tuple[str, str]]) -> list[str | None]:
    """按（通道名, 运行时串口）取资源标识；通道不存在时跳过（运行时 executor 会给可读错误）。"""
    keys: list[str | None] = []
    for name, port in specs:
        try:
            backend, config, _ = resolve_flasher_profile(profiles, name)
            keys.extend(
                create_flasher(backend, with_serial_port(backend, config, port)).resource_keys()
            )
        except FlashError:
            continue
    return keys


def _flow_resource_keys(definition: dict[str, Any]) -> list[str | None]:
    """流程运行要独占的通讯资源标识（内置仿真器之类不独占的为 None）。"""
    keys: list[str | None] = []
    for name in _flow_comm_names(definition):
        row = database.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
        if row is not None:
            keys.append(resource_key(row["protocol"] or name, json.loads(row["config_json"])))
    keys.extend(_flasher_profile_keys(database.setting("flasher_profiles", None), _flow_flasher_specs(definition)))
    return keys


def _resource_conflict(protocol_type: str, config: dict[str, Any]) -> str:
    """一个通讯配置指向的资源当前是否被别人占着（老化通道 / 生产测试 / 手动控制）；占着时返回说明文字。"""
    key = resource_key(protocol_type, config)
    if not key:
        return ""
    holder = RESOURCES.holder(key) or aging_manager.occupied_resources().get(key)
    return f"{resource_label(key)} 正被 {holder} 占用，请先停止后再试" if holder else ""


def _flow_resource_conflict(definition: dict[str, Any]) -> str:
    """流程要用的串口/设备是否正被老化通道、别的测试或手动控制占着；占着时返回说明文字。"""
    occupied = aging_manager.occupied_resources()
    for name in _flow_comm_names(definition):
        row = database.one("SELECT label, protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
        if row is None:
            continue
        key = resource_key(row["protocol"] or name, json.loads(row["config_json"]))
        holder = (RESOURCES.holder(key) or occupied.get(key)) if key else None
        if holder:
            return f"{resource_label(key)}（通讯项「{row['label'] or name}」）正被 {holder} 占用，请等它结束或停止后再测"
    profiles = database.setting("flasher_profiles", None)
    for name, port in _flow_flasher_specs(definition):
        if profiles is None:
            break
        try:
            _backend, _config, resolved_name = resolve_flasher_profile(profiles, name)
            effective = with_serial_port(_backend, _config, port)
            port_key = serial_port_key(_backend)
            if port_key and not str(effective.get(port_key) or "").strip():
                return (
                    f"烧录通道「{resolved_name}」没有串口：流程的 flash 动作请在「串口」字段指定本机串口"
                    "（如 COM5）"
                )
            keys = _flasher_profile_keys(profiles, [(name, port)])
        except FlashError:
            continue
        for key in keys:
            holder = (RESOURCES.holder(key) or occupied.get(key)) if key else None
            if holder:
                return f"{resource_label(key)}（烧录通道「{resolved_name}」）正被 {holder} 占用，请等它结束或停止后再测"
    return ""


def _run(run_id: str, debug_actions: bool = False) -> dict[str, Any]:
    """组装运行详情：运行状态 + 逐项结果 + 控制流轨迹 + 烧录记录 + 关联报告，供前端轮询。

    执行中每 450ms 轮询一次，只取输出用得到的列——脚本快照（大流程可达几十 KB）不在其中，
    不让它跟着每一次轮询从库里拖出来。
    debug_actions 为真时调试状态带上当前测试项的动作列表（流程定义内容）：只有流程编排权限的
    调用方才传 True，单步调试面板据此逐动作显示。
    """
    # 先取调试断点，再读同一份 SQLite 快照，避免显示新断点时上一项仍是 RUNNING。
    debug = executor.debug_state(run_id, include_actions=debug_actions)
    with database.session() as connection:
        connection.execute("BEGIN")
        row = connection.execute(
            "SELECT id, sn, product_model, script_id, script_version, station, operator, status, current_item, "
            "error, debug, started_at, finished_at, run_kind, chain_root_run_id, chain_seq, scope_json "
            "FROM test_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "测试运行记录不存在")
        items = connection.execute(
            "SELECT * FROM test_items WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
        report = connection.execute(
            "SELECT id, report_no, mes_status FROM reports WHERE run_id = ? AND deleted_at IS NULL", (run_id,)
        ).fetchone()
        controls = connection.execute("SELECT * FROM control_events WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        flash_records = connection.execute("SELECT * FROM flash_records WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        run_kind = row["run_kind"] or "FULL"
        scope_data: dict[str, Any] = {}
        if row["scope_json"]:
            try:
                parsed_scope = json.loads(row["scope_json"])
                if isinstance(parsed_scope, dict):
                    scope_data = parsed_scope
            except (TypeError, ValueError):
                scope_data = {}
        chain_data = None
        if run_kind == "PARTIAL":
            scope_ids = set(scope_data.get("resolved_item_ids") or [])
            chain_data = build_chain_info(connection, run_id, scope_ids)
    inherited_context = scope_data.pop("inherited_context", None)
    if isinstance(inherited_context, dict) and "inherited_variables" not in scope_data:
        scope_data["inherited_variables"] = list(inherited_context.keys())
    if row["debug"] and row["finished_at"] and debug and not debug.get("finished"):
        # 调试结束与本次轮询交错时，最终变量已先于结束时间写入缓存。
        debug = executor.debug_state(run_id, include_actions=debug_actions)
    return {
        "id": row["id"],
        "sn": row["sn"],
        "product_model": row["product_model"],
        "script_id": row["script_id"],
        "script_version": row["script_version"],
        "station": row["station"],
        "operator": row["operator"],
        "status": row["status"],
        "current_item": row["current_item"],
        "error": row["error"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "report_id": report["id"] if report else None,
        "report_no": report["report_no"] if report else None,
        "mes_status": report["mes_status"] if report else None,
        "debug_run": bool(row["debug"]),
        "run_kind": run_kind,
        "chain_root_run_id": row["chain_root_run_id"] or row["id"],
        "chain_seq": int(row["chain_seq"] or 1),
        "scope": scope_data if run_kind == "PARTIAL" else None,
        "chain": chain_data,
        # 终止已受理、还没落库收尾（「停止测试」点过、当前动作还没返回）：前端据此显示“正在停止”
        "aborting": executor.is_aborting(run_id),
        "debug": debug,
        # 待处理的人工交互（confirm/input 动作弹窗）：前端轮询到非空列表就弹窗等员工操作
        "interactions": executor.interaction_states(run_id),
        "items": [
            {
                "item_id": item["item_id"],
                "node_id": item["node_id"] or item["item_id"],
                "path": item["path"] or item["item_id"],
                "iteration": item["iteration"],
                "name": item["item_name"],
                "sequence": item["sequence"],
                # 屏蔽项（skipped=1）对前端统一显示 SKIP，方便执行台/报告直接展示
                "status": "SKIP" if item["skipped"] else item["status"],
                "skipped": bool(item["skipped"]),
                "expected": item["expected"],
                "actual": item["actual"],
                "message": item["message"],
                "attempts": item["attempts"],
                "assertions": json.loads(item["details_json"]),
                "prints": json.loads(item["prints_json"]),
                "started_at": item["started_at"],
                "finished_at": item["finished_at"],
                "duration_ms": item["duration_ms"],
            }
            for item in items
        ],
        "controls": [
            {
                "node_id": control["node_id"],
                "name": control["node_name"],
                "type": control["node_type"],
                "path": control["path"],
                "status": control["status"],
                "details": json.loads(control["details_json"]),
                "started_at": control["started_at"],
                "finished_at": control["finished_at"],
            }
            for control in controls
        ],
        "flash_records": [
            {
                "item_path": record["item_path"],
                "sn": record["sn"],
                "firmware_name": record["firmware_name"],
                "firmware_version": record["firmware_version"],
                "backend": record["backend"],
                "ok": bool(record["ok"]),
                "message": record["message"],
                "duration_ms": record["duration_ms"],
                "finished_at": record["finished_at"],
            }
            for record in flash_records
        ],
    }


#: 报告列表/导出/看板最近报告共用的列清单：列表场景用不到 report_json（单份十几 KB，
#: 50 条一页就是几百 KB 的无谓读取），详情接口才取整份
_REPORT_LIST_COLUMNS = (
    "id, report_no, run_id, sn, product_model, station, operator, script_name, script_version, script_id, "
    "status, summary_json, started_at, finished_at, duration_ms, mes_status, mes_attempts, mes_response, "
    "uploaded_at, deleted_at, deleted_by, report_kind, chain_root_run_id, scope_json"
)


def _report_list_item(row: sqlite3.Row) -> dict[str, Any]:
    """reports 行 → 列表项输出（不含完整 report_json，详情走 /api/reports/{id}）。"""
    scope_data = None
    if row["scope_json"]:
        try:
            parsed = json.loads(row["scope_json"])
            if isinstance(parsed, dict):
                scope_data = {k: v for k, v in parsed.items() if k != "inherited_context"}
        except (TypeError, ValueError):
            scope_data = None
    return {
        "id": row["id"],
        "report_no": row["report_no"],
        "run_id": row["run_id"],
        "sn": row["sn"],
        "product_model": row["product_model"],
        "station": row["station"],
        "operator": row["operator"],
        "script_name": row["script_name"],
        "script_version": row["script_version"],
        "status": row["status"],
        "summary": json.loads(row["summary_json"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "duration_ms": row["duration_ms"],
        "mes_status": row["mes_status"],
        "mes_attempts": row["mes_attempts"],
        "mes_response": row["mes_response"],
        "uploaded_at": row["uploaded_at"],
        "deleted_at": row["deleted_at"],
        "deleted_by": row["deleted_by"],
        "report_kind": row["report_kind"] or "FULL",
        "chain_root_run_id": row["chain_root_run_id"],
        "scope": scope_data,
    }


def _validate_mes_config(config: dict[str, Any]) -> None:
    """保存 MES 配置前的整体校验：地址/方法/超时/报文模式/复测开关/主数据段逐项检查。"""
    if not str(config.get("endpoint", "")).startswith(("http://", "https://")):
        raise HTTPException(422, "MES 地址必须是 HTTP/HTTPS URL")
    if str(config.get("method", "POST")).upper() not in {"POST", "PUT", "PATCH"}:
        raise HTTPException(422, "MES 请求方法仅支持 POST、PUT、PATCH")
    if not isinstance(config.get("headers", {}), dict):
        raise HTTPException(422, "MES headers 必须是 JSON 对象")
    if config.get("payload_mode", "mapped") not in {"full", "mapped"}:
        raise HTTPException(422, "payload_mode 仅支持 full 或 mapped")
    if config.get("payload_mode", "mapped") == "mapped" and not isinstance(
        config.get("payload_mapping"), (dict, list)
    ):
        raise HTTPException(422, "payload_mapping 必须是 JSON 对象或数组")
    timeout = config.get("timeout_seconds", 10)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 120:
        raise HTTPException(422, "MES 超时时间必须为 1~120 秒")
    guard = config.get("repeat_test_guard")
    if guard is not None:
        if not isinstance(guard, dict):
            raise HTTPException(422, "repeat_test_guard 必须是 JSON 对象")
        if not isinstance(guard.get("enabled", True), bool):
            raise HTTPException(422, "repeat_test_guard.enabled 必须是布尔值")
    master = config.get("master_data")
    if master is None:
        return
    if not isinstance(master, dict):
        raise HTTPException(422, "master_data 必须是 JSON 对象")
    if str(master.get("mode", "simulator")) not in {"simulator", "http"}:
        raise HTTPException(422, "master_data.mode 仅支持 simulator 或 http")
    enabled = master.get("simulator_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(422, "master_data.simulator_enabled 必须是布尔值")
    for entity in ("products", "stations"):
        entity_config = master.get(entity)
        if entity_config is None:
            continue
        if not isinstance(entity_config, dict):
            raise HTTPException(422, f"master_data.{entity} 必须是 JSON 对象")
        url = str(entity_config.get("url", "")).strip()
        if master.get("mode") == "http" and not url.startswith(("http://", "https://")):
            raise HTTPException(422, f"master_data.{entity}.url 必须是 HTTP/HTTPS URL")
        if str(entity_config.get("method", "GET")).upper() not in {"GET", "POST"}:
            raise HTTPException(422, f"master_data.{entity}.method 仅支持 GET 或 POST")
        if not isinstance(entity_config.get("headers", {}), dict):
            raise HTTPException(422, f"master_data.{entity}.headers 必须是 JSON 对象")
        if not isinstance(entity_config.get("field_map", {}), dict):
            raise HTTPException(422, f"master_data.{entity}.field_map 必须是 JSON 对象")
        if not isinstance(entity_config.get("items_path", ""), str):
            raise HTTPException(422, f"master_data.{entity}.items_path 必须是字符串")


@app.get("/api/health")
def health() -> dict[str, Any]:
    """健康检查（免登录）：服务标识（启动器据此分辨“已在运行”与“残留进程”）、状态、时间、终端工站，
    以及本机主数据版本——主服务端下发了新的流程 / 产品 / 工站 / 固件时版本会变，页面据此刷新列表。
    ``debug_mode`` 给页面顶部的调试横幅用（健康检查 5 秒轮询一次，开关后横幅自己跟着变）。"""
    return {
        "status": "ok", "service": "testsystem", "version": APP_VERSION,
        "time": utc_now(), "station": database.setting("station_id"),
        "master_revision": hub_master.data_revision(database),
        "debug_mode": bool(database.setting("debug_mode", False)),
    }


#: 失败项排行统计最近多少天
FAIL_RANKING_DAYS = 7
#: 失败项排行最多列几项
FAIL_RANKING_LIMIT = 5


def _fail_ranking(since: str) -> list[dict[str, Any]]:
    """失败项排行：最近一段时间哪些测试项失败得最多，各涉及哪些产品型号。

    汇总的是失败报告里的测试项；“前序测试失败，本项未执行”的项不算（它不是自己失败的）。
    名字来自落库时写好的 fail_names_json（十几字节/条），只有老报告没有这个字段时才
    解析整份 report_json，并顺手回填——大报告库下看板不该每次都拖着 JSON 跑。
    """
    counter: dict[str, dict[str, Any]] = {}
    backfill: list[tuple[str, str]] = []
    for row in database.iter_rows(
        "SELECT id, product_model, fail_names_json, report_json FROM reports "
        "WHERE deleted_at IS NULL AND COALESCE(report_kind, 'FULL') = 'FULL' AND status = 'FAIL' AND finished_at >= ?",
        (since,),
    ):
        if row["fail_names_json"]:
            names = json.loads(row["fail_names_json"])
        else:
            report = json.loads(row["report_json"])
            names = [
                str(item.get("name") or item.get("item_id") or "未命名测试项")
                for item in report.get("items") or []
                if item.get("status") == "FAIL" and "未执行" not in str(item.get("message") or "")
            ]
            backfill.append((json_dumps(names), row["id"]))
        for name in names:
            entry = counter.setdefault(name, {"name": name, "count": 0, "products": set()})
            entry["count"] += 1
            entry["products"].add(row["product_model"])
    if backfill:
        with database.transaction() as connection:
            connection.executemany("UPDATE reports SET fail_names_json = ? WHERE id = ?", backfill)
    ranking = sorted(counter.values(), key=lambda entry: (-entry["count"], entry["name"]))[:FAIL_RANKING_LIMIT]
    for entry in ranking:
        entry["products"] = sorted(entry["products"])[:4]
    return ranking


@app.get("/api/dashboard")
def dashboard() -> dict[str, Any]:
    """生产页指标卡与最近报告：今日/累计测试、通过率、活动运行与失败项排行。

    “今日”按本地日历日算：库里存的是 UTC 时间，直接截日期会把本地凌晨的测试算到前一天。
    回收站里的报告不计入任何统计。
    """
    today_start, today_end = local_day_bounds_utc()
    totals = database.one(
        "SELECT COUNT(*) AS total, SUM(status = 'PASS') AS passed, SUM(status = 'FAIL') AS failed "
        "FROM reports WHERE deleted_at IS NULL AND COALESCE(report_kind, 'FULL') = 'FULL'"
    )
    today = database.one(
        "SELECT COUNT(*) AS total, SUM(status = 'PASS') AS passed, SUM(status = 'FAIL') AS failed "
        "FROM reports WHERE deleted_at IS NULL AND COALESCE(report_kind, 'FULL') = 'FULL' "
        "AND finished_at >= ? AND finished_at < ?",
        (today_start, today_end),
    )
    recent = database.all(
        f"SELECT {_REPORT_LIST_COLUMNS} FROM reports WHERE deleted_at IS NULL "
        "AND COALESCE(report_kind, 'FULL') = 'FULL' ORDER BY finished_at DESC LIMIT 8"
    )
    # 单步调试不算“工位正在测试”（调试不占工位、也不会在执行台上恢复）
    active = database.one(
        "SELECT id FROM test_runs WHERE status = 'RUNNING' AND debug = 0 ORDER BY started_at DESC LIMIT 1"
    )
    total = totals["total"] or 0
    today_total = today["total"] or 0
    today_passed = today["passed"] or 0
    return {
        "total": total,
        "passed": totals["passed"] or 0,
        "failed": totals["failed"] or 0,
        "today": today_total,
        "today_passed": today_passed,
        "today_failed": today["failed"] or 0,
        "today_yield": round(today_passed / today_total * 100, 1) if today_total else None,
        "yield": round((totals["passed"] or 0) / total * 100, 2) if total else 0,
        "active_run_id": active["id"] if active else None,
        "recent_reports": [_report_list_item(row) for row in recent],
        "fail_ranking": _fail_ranking(utc_time_before_days(FAIL_RANKING_DAYS)),
        "fail_ranking_days": FAIL_RANKING_DAYS,
    }


@app.get("/api/scripts")
def list_scripts(include: str = "") -> list[dict[str, Any]]:
    """流程列表（启用在前、按更新时间倒序），执行台与流程库共用；已删除的不出现。

    默认返回摘要（不含 definition：完整定义按需走 GET /api/scripts/{id}）；
    ``include=definition`` 返回带完整定义的全量（导出全部流程用，大流程库时很重）。
    """
    if include not in ("", "definition"):
        raise HTTPException(422, "include 仅支持 definition")
    rows = database.all(
        "SELECT * FROM scripts WHERE deleted_at IS NULL ORDER BY enabled DESC, updated_at DESC"
    )
    if include == "definition":
        return [_script(row) for row in rows]
    return [_script_summary(row) for row in rows]


@app.get("/api/scripts/{script_id}")
def get_script(script_id: int) -> dict[str, Any]:
    """单个流程详情（含完整定义）：流程编辑器打开、执行台测试项预览按需取这一个。"""
    return _script(_get_script(script_id, enabled_only=False))


@app.post("/api/scripts", status_code=201, dependencies=[Depends(require_change_note)])
def create_script(payload: ScriptPayload) -> dict[str, Any]:
    """新建流程：先编译校验，再校验产品/工站绑定（主数据非空时必须在主数据内）。"""
    try:
        definition = compile_script(payload.definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        raise HTTPException(422, {"message": "脚本校验失败", "errors": exc.errors}) from exc
    station_code = _validate_script_binding(definition)
    now = utc_now()
    cursor = None
    with database.transaction() as connection:
        cursor = connection.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id("flow"), definition["name"], definition["product_model"], station_code,
                json_dumps(definition), len(definition.get("steps") or []), now, now,
            ),
        )
        script_id = cursor.lastrowid
        # 主数据同步：新建流程与 outbox 同一事务，断网/重启都不会漏
        hub_master.enqueue_flow(connection, script_id)
        return _script(connection.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone())


@app.post("/api/scripts/validate")
def validate_script(payload: ScriptPayload) -> dict[str, Any]:
    """仅编译校验不保存：返回是否通过、错误列表或规范化后的定义。

    warnings 是编译提醒（不阻断保存）：如动作类指令后紧跟读状态、中间没有等待动作，文案以节点路径开头，前端可定位。
    """
    warnings = lint_script(payload.definition)
    try:
        compiled = compile_script(payload.definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        return {"valid": False, "errors": exc.errors, "warnings": warnings}
    return {"valid": True, "message": f"校验通过，共 {len(compiled['steps'])} 个测试项", "compiled": compiled, "warnings": warnings}


#: 上传的导入表格大小上限（流程表格通常只有几十 KB）
MAX_IMPORT_TABLE_BYTES = 5 * 1024 * 1024


def _comm_labels() -> dict[str, str]:
    """通讯项显示名 → 名字：导入表格的「通讯项」列填显示名时据此换成名字（显示名重复时取先建的那个）。"""
    return {row["label"]: row["name"] for row in database.all("SELECT name, label FROM protocol_configs") if row["label"]}


@app.get("/api/scripts/import-table/template")
def download_import_template() -> Response:
    """下载 Excel 导入模板：示例行 + 流程信息 + 列说明；导入按同一套列定义解析。"""
    try:
        data = template_workbook()
    except FlowTableError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=attachment_headers("测试流程导入模板.xlsx", "flow-table-template.xlsx"),
    )


def _excel_download(data: bytes, filename: str, fallback: str) -> Response:
    """返回 .xlsx 附件响应：中文文件名走 RFC 5987，同时带 ASCII 兜底文件名。"""
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=attachment_headers(filename, fallback),
    )


def _safe_download_stem(name: str, default: str = "flow") -> str:
    """下载文件名主体：去掉 Windows / Linux 文件名里不能出现的字符。"""
    stem = "".join("_" if character in '\\/:*?"<>|\r\n' else character for character in str(name)).strip()
    return stem or default


@app.get("/api/scripts/{script_id}/export-table")
def export_flow_table_by_id(script_id: int) -> Response:
    """把已保存的 v1 步骤式流程导出成 Excel（详细表格格式），可用于备份或线下编辑后再导入。"""
    row = _get_script(script_id, enabled_only=False)
    definition = json.loads(row["definition_json"])
    try:
        data = export_workbook(definition)
    except FlowTableError as exc:
        raise HTTPException(422, str(exc)) from exc
    stem = _safe_download_stem(definition.get("name") or row["name"], f"flow-{script_id}")
    return _excel_download(data, f"{stem}-v{row['version']}.xlsx", f"flow-{script_id}-v{row['version']}.xlsx")


@app.post("/api/scripts/export-table")
def export_flow_table_draft(payload: ScriptPayload) -> Response:
    """把当前编辑器里的 v1 步骤式流程（含未保存修改）导出成 Excel，不落库。"""
    if int((payload.definition or {}).get("schema_version") or 1) != 1:
        raise HTTPException(422, "只有步骤式（v1）流程支持导出 Excel；控制流（v2）请使用 JSON 导出")
    try:
        definition = compile_script(payload.definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        raise HTTPException(422, {"message": "脚本校验失败，无法导出 Excel", "errors": exc.errors}) from exc
    try:
        data = export_workbook(definition)
    except FlowTableError as exc:
        raise HTTPException(422, str(exc)) from exc
    stem = _safe_download_stem(definition.get("name"), "flow")
    return _excel_download(data, f"{stem}.xlsx", "flow-table.xlsx")


@app.post("/api/scripts/import-table")
async def import_flow_table(request: Request, sheet: str | None = Query(default=None, max_length=64)) -> dict[str, Any]:
    """解析上传的 Excel 表格并转成流程定义（只解析和校验，不保存；保存走新建 / 更新流程接口）。

    请求体是 .xlsx 文件的原始内容；sheet 指定要导入的工作表（不传取第一张流程表格）。
    表格本身读不了返回 422；能读但有行错误时返回 200，errors 里逐条带 Excel 行号与列名。
    """
    data = await request.body()
    if not data:
        raise HTTPException(422, "上传的文件是空的")
    if len(data) > MAX_IMPORT_TABLE_BYTES:
        raise HTTPException(422, "表格文件超过 5 MB 上限")
    try:
        return import_table(data, sheet, comm_items=_comm_item_types(), comm_labels=_comm_labels())
    except FlowTableError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.put("/api/scripts/{script_id}", dependencies=[Depends(require_change_note)])
def update_script(script_id: int, payload: ScriptPayload) -> dict[str, Any]:
    """更新流程：版本号 +1 并重新启用；历史报告仍引用各自的脚本快照。"""
    _get_script(script_id, enabled_only=False)
    try:
        definition = compile_script(payload.definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        raise HTTPException(422, {"message": "脚本校验失败", "errors": exc.errors}) from exc
    station_code = _validate_script_binding(definition)
    with database.transaction() as connection:
        current = connection.execute(
            "SELECT version FROM scripts WHERE id = ? AND deleted_at IS NULL", (script_id,)
        ).fetchone()
        if current is None:
            raise HTTPException(404, "流程已删除，请刷新流程库")
        if payload.expected_version is not None and payload.expected_version != current["version"]:
            raise HTTPException(409, "流程已被更新，请先导出本地修改并重新打开最新版本")
        connection.execute(
            "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (
                definition["name"],
                definition["product_model"],
                station_code,
                json_dumps(definition),
                len(definition.get("steps") or []),
                utc_now(),
                script_id,
            ),
        )
        hub_master.enqueue_flow(connection, script_id)
        return _script(connection.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone())


@app.post("/api/scripts/{script_id}/move", dependencies=[Depends(require_change_note)])
def move_script(script_id: int, payload: MoveScriptPayload) -> dict[str, Any]:
    """移动流程到其他产品/工站：只改归属，保留启用/停用状态（版本 +1），历史报告仍引用原快照。"""
    row = _get_script(script_id, enabled_only=False)
    product_model = payload.product_model.strip()
    station_code = payload.station_code.strip()
    if not product_model:
        raise HTTPException(422, "产品型号不能为空")
    if payload.expected_version is not None and payload.expected_version != row["version"]:
        raise HTTPException(409, "流程已被更新，请刷新后再移动")
    if product_model == row["product_model"] and station_code == (row["station_code"] or ""):
        return {"message": "流程归属未变化", "flow": _script(row), "changed": False}
    definition = json.loads(row["definition_json"])
    definition["product_model"] = product_model
    definition["station_code"] = station_code
    try:
        compiled = compile_script(definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        raise HTTPException(422, {"message": "脚本校验失败", "errors": exc.errors}) from exc
    station_code = _validate_script_binding(compiled)
    with database.transaction() as connection:
        moved = connection.execute(
            "UPDATE scripts SET product_model = ?, station_code = ?, version = version + 1, "
            "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ? AND version = ? AND deleted_at IS NULL",
            (
                compiled["product_model"], station_code, json_dumps(compiled),
                len(compiled.get("steps") or []), utc_now(), script_id, row["version"],
            ),
        )
        if not moved.rowcount:
            raise HTTPException(409, "流程已被更新，请刷新后再移动")
        hub_master.enqueue_flow(connection, script_id)
        updated = connection.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
    return {
        "message": f"流程「{compiled['name']}」已移动到 {compiled['product_model']} / {station_code or '不限工站'}",
        "flow": _script(updated),
        "changed": True,
    }


@app.post("/api/scripts/{script_id}/disable")
def disable_script(script_id: int) -> dict[str, str]:
    """停用流程：执行台不再索引，历史报告保留快照；可随时重新启用（走保存通道，版本 +1）。"""
    _get_script(script_id)
    with database.transaction() as connection:
        connection.execute("UPDATE scripts SET enabled = 0, updated_at = ? WHERE id = ?", (utc_now(), script_id))
        hub_master.enqueue_flow(connection, script_id)
    return {"message": "脚本已停用，历史报告仍保留原脚本快照"}


@app.delete("/api/scripts/{script_id}")
def delete_script(script_id: int) -> dict[str, Any]:
    """删除流程：从流程库移除（deleted_at 标记），历史运行与报告保留快照、不受影响。

    有进行中的老化任务引用该流程时拒绝（409）——先停止老化再删。
    """
    script = _get_script(script_id, enabled_only=False)
    running_aging = database.one(
        "SELECT j.id, j.name FROM aging_jobs j WHERE j.script_id = ? AND EXISTS ("
        "SELECT 1 FROM aging_channels c WHERE c.job_id = j.id AND c.status = 'RUNNING') LIMIT 1",
        (script_id,),
    )
    if running_aging is None:
        # 通道级引用：老化任务建任务后改选过流程，通道按自己的 script_id 跑
        running_aging = database.one(
            "SELECT j.id, j.name FROM aging_jobs j JOIN aging_channels c ON c.job_id = j.id "
            "WHERE c.script_id = ? AND c.status = 'RUNNING' LIMIT 1",
            (script_id,),
        )
    if running_aging is not None:
        raise HTTPException(409, f"流程 {script['name']} 正被进行中的老化任务「{running_aging['name']}」引用，请先停止该老化任务再删除")
    now = utc_now()
    with database.transaction() as connection:
        connection.execute("UPDATE scripts SET deleted_at = ?, enabled = 0, updated_at = ? WHERE id = ?", (now, now, script_id))
        hub_master.enqueue_flow(connection, script_id, op="delete")
    return {"ok": True, "message": f"流程「{script['name']}」已删除；历史报告保留脚本快照，不受影响"}


# ---- 调试副本（终端上编辑调试用：每流程一份，单步调试跑副本；提交后作为草稿写到 Hub，由 Hub 发布）----

def _copy_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "flow_uid": row["flow_uid"],
        "name": row["name"],
        "base_version": row["base_version"],
        "base_hub_revision": row["base_hub_revision"],
        "step_count": row["step_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "submitted_at": row["submitted_at"],
        "state": "submitted" if row["submitted_at"] else "editing",
    }


@app.get("/api/script-copies")
def list_script_copies(flow_uid: str = "") -> list[dict[str, Any]]:
    """调试副本列表（摘要，不含定义）：按流程 uid 过滤时用于编辑器挂副本条。"""
    if flow_uid:
        rows = database.all("SELECT * FROM script_debug_copies WHERE flow_uid = ? ORDER BY updated_at DESC", (flow_uid,))
    else:
        rows = database.all("SELECT * FROM script_debug_copies ORDER BY updated_at DESC")
    return [_copy_summary(row) for row in rows]


@app.get("/api/script-copies/{copy_id}")
def get_script_copy(copy_id: int) -> dict[str, Any]:
    """调试副本详情（含完整定义）：编辑器打开副本时取这一个。"""
    row = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    if row is None:
        raise HTTPException(404, "调试副本不存在")
    result = _copy_summary(row)
    result["definition"] = json.loads(row["definition_json"])
    return result


@app.post("/api/script-copies", status_code=201)
def create_script_copy(payload: CopyCreatePayload) -> dict[str, Any]:
    """从已发布流程创建调试副本：每流程一份（已存在返回 409），内容取该流程当前定义。"""
    script = _get_script(payload.script_id, enabled_only=False)
    flow_uid = script["uid"] or f"local-{script['id']}"
    existing = database.one("SELECT id FROM script_debug_copies WHERE flow_uid = ?", (flow_uid,))
    if existing is not None:
        raise HTTPException(409, "这条流程已有调试副本：每份流程同时只保留一个副本，可继续编辑或放弃后重建")
    definition = compile_script(json.loads(script["definition_json"]), _comm_item_types(), _comm_item_configs())
    now = utc_now()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO script_debug_copies(flow_uid, name, base_version, base_hub_revision, definition_json, "
            "step_count, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                flow_uid,
                script["name"],
                int(script["version"]),
                int(script["hub_revision"] or 0),
                json_dumps(definition),
                int(script["step_count"] or 0),
                now,
                now,
            ),
        )
    row = database.one("SELECT * FROM script_debug_copies WHERE flow_uid = ?", (flow_uid,))
    toast_copy = _copy_summary(row)
    toast_copy["definition"] = definition
    return toast_copy


@app.put("/api/script-copies/{copy_id}")
def save_script_copy(copy_id: int, payload: ScriptPayload) -> dict[str, Any]:
    """保存调试副本：编译校验后写副本行（不升版本、不推送、不影响生产脚本）。已提交的副本仍可继续编辑。"""
    row = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    if row is None:
        raise HTTPException(404, "调试副本不存在")
    try:
        definition = compile_script(payload.definition, _comm_item_types(), _comm_item_configs())
    except ScriptValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    now = utc_now()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE script_debug_copies SET definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
            (json_dumps(definition), len(_debug_test_nodes(definition)), now, copy_id),
        )
    refreshed = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    result = _copy_summary(refreshed)
    result["definition"] = definition
    return result


@app.delete("/api/script-copies/{copy_id}")
def delete_script_copy(copy_id: int) -> dict[str, Any]:
    """放弃调试副本（已提交的相当于撤回提交：Hub 上的草稿删除，未发布的修改不再可取）。"""
    row = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    if row is None:
        raise HTTPException(404, "调试副本不存在")
    if row["submitted_at"]:
        _discard_hub_draft(row["flow_uid"])
    with database.transaction() as connection:
        connection.execute("DELETE FROM script_debug_copies WHERE id = ?", (copy_id,))
    return {"ok": True, "message": "调试副本已放弃" + ("，已同步撤回 Hub 上的草稿" if row["submitted_at"] else "")}


@app.post("/api/script-copies/{copy_id}/submit")
def submit_script_copy(copy_id: int) -> dict[str, Any]:
    """把调试副本提交为 Hub 草稿：写 Hub 的 flow_drafts（saved_by=本终端），由 Hub 侧「发布并下发」生效。

    副本所基于的 hub_revision 落后于 Hub 当前 revision 时照样接收，但响应里 outdated=true——
    发布时 Hub 会要求先对比覆盖（与控制台草稿同一套守卫）。
    """
    row = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    if row is None:
        raise HTTPException(404, "调试副本不存在")
    if not row["flow_uid"] or row["flow_uid"].startswith("local-"):
        raise HTTPException(422, "本地新建的流程还没有同步到 Hub，无法提交草稿；请先在主服务端上创建该流程")
    client = _hub_client_for_sync()
    if client is None:
        raise HTTPException(409, "尚未连接主服务端：提交草稿需要在线（副本内容已保存在本机，连上后再提交）")
    definition = json.loads(row["definition_json"])
    saved_by = _effective_station(None) or "终端"
    try:
        result = client.push_flow_draft(row["flow_uid"], definition, int(row["base_hub_revision"] or 0), saved_by)
    except Exception as error:  # HubUnreachable/HubResponseError：副本留在本机，连上/解决后可再提交
        raise HTTPException(502, f"提交草稿失败：{error}") from error
    now = utc_now()
    with database.transaction() as connection:
        connection.execute("UPDATE script_debug_copies SET submitted_at = ? WHERE id = ?", (now, copy_id))
    message = "已提交为 Hub 草稿：等主服务端「发布并下发」后，新版本几秒内到达全部终端"
    if result.get("outdated"):
        message += "（副本基于的版本已落后：发布前主服务端会让你先对比覆盖）"
    refreshed = database.one("SELECT * FROM script_debug_copies WHERE id = ?", (copy_id,))
    summary = _copy_summary(refreshed)
    summary.update({"ok": True, "message": message, "outdated": bool(result.get("outdated")), "hub_revision": result.get("revision")})
    return summary


def _hub_client_for_sync():
    """按数据同步配置现取现用构造 Hub 客户端；未接入/缺 token 返回 None（调用方给用户明确提示）。"""
    from .hubsync import hub_settings
    from .hubsync.client import HubClient

    config_map = hub_settings.load_config(database.path)
    if not config_map.get("enabled") or not config_map.get("url") or not config_map.get("token"):
        return None
    return HubClient(
        str(config_map["url"]),
        str(config_map["token"]),
        timeout=float(config_map.get("timeout_seconds") or 15),
        verify_tls=bool(config_map.get("verify_tls", True)),
        ca_cert=str(config_map.get("ca_cert") or "") or None,
    )


def _discard_hub_draft(flow_uid: str) -> None:
    """撤回已提交到 Hub 的草稿（放弃已提交副本时调用）；失败不抛——本地删除为主，Hub 侧可由控制台放弃。"""
    try:
        client = _hub_client_for_sync()
        if client is not None:
            client.discard_flow_draft(flow_uid)
    except Exception:  # noqa: BLE001 - 撤回失败不阻塞本地放弃；Hub 侧草稿可在控制台上放弃
        log_exception()


# ---- 通讯项（内置协议项 + 自定义通讯项）----

#: 通讯项总数上限（内置 10 项 + 自定义项），防止误建过多
MAX_COMM_ITEMS = 50


def _comm_item_types() -> dict[str, str]:
    """通讯项名字 → 协议类型；保存流程时据此校验测试项引用的通讯项存在且类型一致。"""
    return {
        row["name"]: row["protocol"] or row["name"]
        for row in database.all("SELECT name, protocol FROM protocol_configs")
    }


def _comm_item_configs() -> dict[str, dict[str, Any]]:
    """通讯项名字 → 配置字典；保存流程时据此校验“读取设备信号”勾选的信号存在。

    配置里可能有密码字段，但只在服务端内部用于信号目录校验，不随接口返回。
    """
    configs: dict[str, dict[str, Any]] = {}
    for row in database.all("SELECT name, config_json FROM protocol_configs"):
        try:
            configs[row["name"]] = json.loads(row["config_json"])
        except (TypeError, ValueError):
            configs[row["name"]] = {}
    return configs


#: 密码类字段在接口里的占位符：前端原样带回表示“不修改”
SECRET_MASK = "••••••••"


def _secret_fields(protocol_type: str) -> list[str]:
    """协议配置里密码类的字段名（接口返回时打码，保存时遇到占位符就沿用库里的值）。"""
    info = protocol_type_info(protocol_type)
    return [field["key"] for field in (info["fields"] if info else []) if field.get("type") == "password"]


def _mask_secrets(protocol_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """把密码类字段换成占位符（返回副本）：接口不再把 MQTT 之类的密码明文发给浏览器。"""
    masked = dict(config)
    for key in _secret_fields(protocol_type):
        if masked.get(key):
            masked[key] = SECRET_MASK
    return masked


def _restore_secrets(protocol_type: str, config: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """提交上来的配置里密码字段仍是占位符的，换回库里已保存的值（返回副本）。"""
    restored = dict(config)
    for key in _secret_fields(protocol_type):
        if restored.get(key) == SECRET_MASK:
            restored[key] = stored.get(key, "")
    return restored


def _comm_item(row: sqlite3.Row) -> dict[str, Any]:
    """把一行通讯项组装成接口返回：字段定义与驱动状态来自它所属的协议类型，并附上已保存的配置（密码打码）和摘要。"""
    protocol_type = row["protocol"] or row["name"]
    config = _mask_secrets(protocol_type, json.loads(row["config_json"]))
    info = protocol_type_info(protocol_type)
    summary = describe_comm_config(protocol_type, config)
    if info is None:
        # 类型已不受支持（例如旧版本的协议被移除）：仍然列出，便于改配置或删除
        return {
            "name": row["name"], "protocol": protocol_type, "protocol_label": protocol_type,
            "label": row["label"] or row["name"], "builtin": False, "description": "该协议类型已不受支持",
            "fields": [], "driver_available": False, "config": config, "summary": summary,
        }
    return {
        "name": row["name"],
        "protocol": protocol_type,
        "protocol_label": info["label"],
        "label": row["label"] or info["label"],
        "builtin": row["name"] == protocol_type or row["name"] in PRESET_COMM_ITEMS,
        "description": info["description"],
        "fields": info["fields"],
        "driver_available": info["driver_available"],
        "config": config,
        "summary": summary,
    }


@app.get("/api/protocols")
def get_protocols() -> list[dict[str, Any]]:
    """通讯项目录：内置协议项（名字即类型）+ 自定义通讯项，按创建顺序；每项带字段定义、驱动可用性与已保存配置。"""
    return [_comm_item(row) for row in database.all("SELECT * FROM protocol_configs ORDER BY rowid")]


@app.get("/api/comm-items")
def list_comm_items() -> list[dict[str, Any]]:
    """通讯项摘要（流程编辑器用）：名字、显示名、协议类型与“连接 / 下发 / 响应”三句话，不含原始配置。"""
    items = []
    for row in database.all("SELECT * FROM protocol_configs ORDER BY rowid"):
        item = _comm_item(row)
        items.append({
            "name": item["name"],
            "label": item["label"],
            "protocol": item["protocol"],
            "protocol_label": item["protocol_label"],
            "builtin": item["builtin"],
            "driver_available": item["driver_available"],
            "summary": describe_comm_config(item["protocol"], item["config"]),
        })
    return items


@app.get("/api/comm-items/{name}/signals")
def comm_item_signals(name: str) -> dict[str, Any]:
    """通讯项的设备信号目录（内置 + 自定义点表）：流程编排的信号下拉与通讯配置页共用。

    只返回信号定义，不返回连接参数/密码；流程编排和通讯配置两个功能都可读。
    """
    row = database.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    protocol_type = row["protocol"] or row["name"]
    try:
        config = json.loads(row["config_json"])
    except (TypeError, ValueError):
        config = {}
    try:
        items = signal_catalog(protocol_type, config)
    except SignalError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"name": name, "protocol": protocol_type, "items": items}


@app.post("/api/protocols", status_code=201)
def create_comm_item(payload: CommItemCreatePayload) -> dict[str, Any]:
    """新建自定义通讯项：配置从该协议类型的默认值开始；名字自动生成（如 serial_2），流程里按名字引用。"""
    info = protocol_type_info(payload.protocol)
    if info is None:
        raise HTTPException(422, f"不支持的协议类型：{payload.protocol}")
    label = payload.label.strip()
    if not label:
        raise HTTPException(422, "显示名不能为空")
    rows = database.all("SELECT * FROM protocol_configs")
    if len(rows) >= MAX_COMM_ITEMS:
        raise HTTPException(422, f"通讯项最多 {MAX_COMM_ITEMS} 个")
    if any((row["protocol"] or row["name"]) == payload.protocol and _comm_item(row)["label"] == label for row in rows):
        raise HTTPException(409, f"{info['label']} 下已有名为“{label}”的通讯项")
    used = {row["name"] for row in rows}
    index = 2
    while f"{payload.protocol}_{index}" in used:
        index += 1
    name = f"{payload.protocol}_{index}"
    database.execute(
        "INSERT INTO protocol_configs(name, config_json, updated_at, label, protocol) VALUES (?, ?, ?, ?, ?)",
        (name, json_dumps(DEFAULT_PROTOCOL_CONFIGS[payload.protocol]), utc_now(), label, payload.protocol),
    )
    return _comm_item(database.one("SELECT * FROM protocol_configs WHERE name = ?", (name,)))


@app.patch("/api/protocols/{name}")
def rename_comm_item(name: str, payload: CommItemLabelPayload) -> dict[str, Any]:
    """修改自定义通讯项的显示名（内置项的名字固定为协议名）；同一类型下显示名不能重复。"""
    row = database.one("SELECT * FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    protocol_type = row["protocol"] or row["name"]
    if protocol_type == name or name in PRESET_COMM_ITEMS:
        raise HTTPException(409, "内置通讯项不能改名")
    label = payload.label.strip()
    if not label:
        raise HTTPException(422, "显示名不能为空")
    for other in database.all("SELECT * FROM protocol_configs WHERE name <> ?", (name,)):
        if (other["protocol"] or other["name"]) == protocol_type and _comm_item(other)["label"] == label:
            raise HTTPException(409, "同一类型下已有同名的通讯项")
    database.execute("UPDATE protocol_configs SET label = ?, updated_at = ? WHERE name = ?", (label, utc_now(), name))
    return _comm_item(database.one("SELECT * FROM protocol_configs WHERE name = ?", (name,)))


def _aging_jobs_using_comm(name: str) -> list[str]:
    """引用了某个通讯项的老化任务名：任务流程快照、某个通道自己另选的流程快照里直接用到它，
    或某个通道的通讯项映射拿它顶替别的通讯项。"""
    jobs: list[str] = []
    for job in database.all("SELECT id, name, steps_json FROM aging_jobs ORDER BY created_at"):
        steps = json.loads(job["steps_json"])
        if any(str(step.get("comm") or step.get("protocol")) == name for step in steps):
            jobs.append(job["name"])
            continue
        for channel in database.all("SELECT comm_json, flow_json FROM aging_channels WHERE job_id = ?", (job["id"],)):
            flow = json.loads(channel["flow_json"] or "null")
            if flow and any(str(step.get("comm") or step.get("protocol")) == name for step in flow.get("steps") or []):
                jobs.append(job["name"])
                break
            if name in (json.loads(channel["comm_json"] or "{}") or {}).values():
                jobs.append(job["name"])
                break
    return jobs


@app.delete("/api/protocols/{name}")
def delete_comm_item(name: str) -> dict[str, Any]:
    """删除自定义通讯项：内置项不能删；被启用中的流程或老化任务引用时拒绝，并列出引用它们。"""
    row = database.one("SELECT * FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    if (row["protocol"] or row["name"]) == name or name in PRESET_COMM_ITEMS:
        raise HTTPException(409, "内置通讯项不能删除")
    referencing = [
        script["name"]
        for script in database.all("SELECT name, definition_json FROM scripts WHERE enabled = 1")
        if any(node.get("comm") == name for node in iter_test_nodes(json.loads(script["definition_json"])))
    ]
    if referencing:
        shown = "、".join(referencing[:5]) + ("等" if len(referencing) > 5 else "")
        raise HTTPException(409, {
            "message": f"有 {len(referencing)} 个启用中的流程引用了通讯项“{row['label']}”，请先修改这些流程：{shown}",
            "scripts": referencing,
        })
    # 老化任务保存的是流程快照，改流程不会跟着变；删掉它引用的通讯项，之后这个任务的通道就都启动不了
    aging_jobs = _aging_jobs_using_comm(name)
    if aging_jobs:
        shown = "、".join(aging_jobs[:5]) + ("等" if len(aging_jobs) > 5 else "")
        raise HTTPException(409, {
            "message": f"有 {len(aging_jobs)} 个老化任务引用了通讯项“{row['label']}”，请先删除这些老化任务"
                       f"或改用别的通讯项：{shown}",
            "aging_jobs": aging_jobs,
        })
    database.execute("DELETE FROM protocol_configs WHERE name = ?", (name,))
    return {"message": "通讯项已删除", "name": name}


@app.post("/api/comm/frame-preview")
def preview_frame(payload: FramePreviewPayload) -> dict[str, Any]:
    """结构化帧预览：按字段表和示例变量试算，返回十六进制与字节数；算不出时返回原因（不是 422）。"""
    try:
        data = build_frame(payload.frame, payload.variables)
    except (DataCodecError, TypeError, ValueError, KeyError) as exc:
        return {"hex": "", "length": 0, "error": str(exc)}
    return {"hex": data.hex(" ").upper(), "length": len(data), "error": ""}


@app.put("/api/protocols/{name}")
def save_protocol(name: str, payload: ConfigPayload) -> dict[str, Any]:
    """保存通讯项配置（先过编解码与信号点表预检）；密码字段带占位符表示不修改。"""
    row = database.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    protocol_type = row["protocol"] or name
    config = _restore_secrets(protocol_type, payload.config, json.loads(row["config_json"]))
    try:
        validate_codec_config(config)
        # 信号点表：校验键名/正则/取值方式；规范化后的结果才是运行期读取依据
        signals = normalize_signals(protocol_type, config.get("signals"))
        if signals:
            config["signals"] = signals
        else:
            config.pop("signals", None)
    except (DataCodecError, SignalError) as exc:
        raise HTTPException(422, str(exc)) from exc
    database.execute(
        "UPDATE protocol_configs SET config_json = ?, updated_at = ? WHERE name = ?",
        (json_dumps(config), utc_now(), name),
    )
    return {"message": "通讯配置已保存", "name": name, "config": _mask_secrets(row["protocol"] or name, config)}


def _resource_conflict(protocol_type: str, config: dict[str, Any]) -> str:
    """通讯配置指向的资源当前是否被别人占着（老化通道 / 生产测试 / 手动控制）；占着时返回说明文字。"""
    key = resource_key(protocol_type, config)
    if not key:
        return ""
    holder = RESOURCES.holder(key) or aging_manager.occupied_resources().get(key)
    return f"{resource_label(key)} 正被 {holder} 占用，请先停止后再试" if holder else ""


@app.post("/api/protocols/{name}/test")
def test_protocol(name: str, payload: ConfigPayload) -> dict[str, Any]:
    """测试连接：用请求体中的配置即时建立连接验证（不落库）；驱动按通讯项所属的协议类型创建。"""
    row = database.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    protocol_type = row["protocol"] or name
    config = _restore_secrets(protocol_type, payload.config, json.loads(row["config_json"]))
    try:
        validate_codec_config(config)
    except DataCodecError as exc:
        raise HTTPException(422, str(exc)) from exc
    conflict = _resource_conflict(protocol_type, config)
    if conflict:
        raise HTTPException(409, f"无法测试连接：{conflict}")
    protocol = create_protocol(protocol_type, config)
    try:
        return protocol.test_connection()
    except (ProtocolError, KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        try:
            protocol.close()
        except Exception:
            pass


class SignalTestPayload(BaseModel):
    """信号试读请求体：用请求体里的（可能尚未保存的）配置临时连接，读取指定信号。"""

    config: dict[str, Any] = {}
    keys: list[str] = Field(min_length=1, max_length=64)


@app.post("/api/protocols/{name}/signals/test")
def test_signals(name: str, payload: SignalTestPayload) -> dict[str, Any]:
    """试读设备信号（不落库）：通讯配置页点表编辑器的“试读”按钮用。

    与“测试连接”一样检查资源占用，避免在生产测试/老化占着设备时抢串口；
    配置先过编解码与点表预检，连上后按信号来源分组查询并返回值。
    """
    row = database.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
    if row is None:
        raise HTTPException(404, "通讯项不存在")
    protocol_type = row["protocol"] or name
    stored = json.loads(row["config_json"])
    config = _restore_secrets(protocol_type, payload.config or stored, stored)
    try:
        validate_codec_config(config)
        normalize_signals(protocol_type, config.get("signals"))
    except (DataCodecError, SignalError) as exc:
        raise HTTPException(422, str(exc)) from exc
    conflict = _resource_conflict(protocol_type, config)
    if conflict:
        raise HTTPException(409, f"无法试读信号：{conflict}")
    try:
        timeout = int(config.get("timeout_ms") or 2000)
    except (TypeError, ValueError):
        timeout = 2000
    protocol = create_protocol(protocol_type, config)
    try:
        values = read_signals(protocol, protocol_type, config, payload.keys, timeout)
    except (SignalError, ProtocolError) as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        try:
            protocol.close()
        except Exception:
            pass
    return {"ok": True, "values": values}


# ---- Carvera 手动控制与设备文件（管理员）：显式连接/断开，连接常驻复用，断开即释放串口 ----

_manual_lock = threading.Lock()
_manual_session: dict[str, Any] = {
    "protocol": None, "session": None, "config": None, "connected_at": None,
    "resource_owner": None, "connect_attempt": None,
}
#: 手动控制在资源占用登记里的名字前缀（每次连接用唯一子 ID 预留，label 仍为“手动控制”）
MANUAL_OWNER = "manual"

#: 手动控制未连接时指令接口的应答（HTTP 409）：前端据此回到“未连接”状态
MANUAL_NOT_CONNECTED = "设备未连接：请先选择串口或 WiFi 并点击「连接」"


def _carvera_saved_config() -> dict[str, Any]:
    """读取已保存的 Carvera 通讯配置（未保存时回退协议默认值，即内置仿真）。"""
    row = database.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    return json.loads(row["config_json"]) if row else dict(DEFAULT_PROTOCOL_CONFIGS["carvera"])


def _release_protocol(protocol: Any) -> None:
    """释放一个手动控制连接：关闭串口/TCP，并保证在途请求不会把它自动重连回来。"""
    if protocol is None:
        return
    try:
        protocol.release()
    except Exception:
        pass


def _manual_session_obj() -> ManualCarveraSession | None:
    """当前活着的手动会话管理器（未连接 / 已释放 / 与 protocol 字段不匹配时返回 None）。调用方需持有 _manual_lock。"""
    session = _manual_session.get("session")
    protocol = _manual_session.get("protocol")
    if session is None or protocol is None or session.protocol is not protocol:
        return None
    if session._closed or getattr(protocol, "_released", False) or not protocol.connected:
        return None
    return session


def _connection_snapshot() -> dict[str, Any]:
    """当前手动控制连接的状态快照（调用方需持有 _manual_lock）。"""
    protocol = _manual_session["protocol"]
    if protocol is None or getattr(protocol, "_released", False):
        return {"connected": False}
    config = _manual_session["config"] or {}
    return {
        "connected": True,
        "transport": config.get("transport"),
        "port": config.get("port", ""),
        "baudrate": config.get("baudrate"),
        "host": config.get("host", ""),
        "tcp_port": config.get("tcp_port"),
        "connected_at": _manual_session["connected_at"],
    }


def _connection_label(config: dict[str, Any]) -> str:
    """连接的可读名称：串口 COM5@115200 / WiFi 192.168.4.1:2222 / 内置仿真。"""
    transport = config.get("transport")
    if transport == "serial":
        return f"串口 {config.get('port')} @ {config.get('baudrate')}"
    if transport == "usb":
        return "USB MakeraZ1"
    if transport == "tcp":
        return f"WiFi {config.get('host')}:{config.get('tcp_port')}"
    return "内置仿真"


class ManualConnectPayload(BaseModel):
    """手动控制连接请求体：transport 为 serial（串口）/ tcp（WiFi）/ simulator（内置仿真）。"""

    transport: str = Field(min_length=1, max_length=16)
    port: str = Field(default="", max_length=128)
    baudrate: int = 115200
    host: str = Field(default="", max_length=255)
    tcp_port: int = 2222
    timeout_ms: int = 2000


def _manual_connect_config(payload: ManualConnectPayload) -> dict[str, Any]:
    """校验连接参数并生成 Carvera 协议配置；参数不合法按 422 报错。"""
    if payload.transport not in {"serial", "usb", "tcp", "simulator"}:
        raise HTTPException(422, "连接方式仅支持串口、USB（MakeraZ1）或 WiFi")
    timeout_ms = min(10000, max(200, payload.timeout_ms))
    if payload.transport == "serial":
        port, reason = resolve_carvera_port(payload.port)
        if not port:
            # 没选串口、也没识别到 MakeraZ1：给出本机串口列表，现场好判断插错口/没装驱动
            raise HTTPException(422, describe_serial_error())
        if not 1200 <= payload.baudrate <= 4_000_000:
            raise HTTPException(422, "波特率超出范围（1200~4000000）")
        return {"transport": "serial", "port": port, "baudrate": payload.baudrate,
                "timeout_ms": timeout_ms, "crc16_variant": "xmodem", "port_source": reason}
    if payload.transport == "usb":
        # 整机的 WinUSB 接口：VID/PID 默认 MakeraZ1，插上即可连，不需要 COM 口
        return {"transport": "usb", "timeout_ms": timeout_ms, "crc16_variant": "xmodem"}
    if payload.transport == "tcp":
        host = payload.host.strip()
        if not host:
            raise HTTPException(422, "请填写设备的 IP 地址")
        if not 1 <= payload.tcp_port <= 65535:
            raise HTTPException(422, "TCP 端口超出范围（1~65535）")
        return {"transport": "tcp", "host": host, "tcp_port": payload.tcp_port,
                "timeout_ms": timeout_ms, "crc16_variant": "xmodem"}
    return {"transport": "simulator", "timeout_ms": timeout_ms, "crc16_variant": "xmodem"}


class ManualExecutePayload(BaseModel):
    """手动控制请求体：设备操作名与参数字典。"""
    operation: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = {}


@app.post("/api/manual/carvera/connect")
def manual_carvera_connect(payload: ManualConnectPayload) -> dict[str, Any]:
    """连接设备（串口 / WiFi / 内置仿真）：先原子预留资源，再建连初始化，成功后发布并释放旧占用。

    要连的串口/设备正被生产测试、烧录或老化通道占用时直接返回 409 说明是谁占着。
    慢初始化期间不持有 ``_manual_lock``，但全程持有 ``RESOURCES`` 预留（owner 为本次唯一 ID、
    label 为“手动控制”），生产/烧录/其它手动连接都无法在窗口内绑定同一资源。
    """
    config = _manual_connect_config(payload)
    key = resource_key("carvera", config)
    keys = [key] if key else []
    attempt_id = uuid.uuid4().hex
    attempt_owner = f"{MANUAL_OWNER}:{attempt_id}"

    with _manual_lock:
        previous = _manual_session["protocol"]
        previous_session = _manual_session.get("session")
        previous_owner = _manual_session.get("resource_owner") or MANUAL_OWNER
        _manual_session.update(
            protocol=None, session=None, config=None, connected_at=None, resource_owner=None,
        )
        if previous_session is not None:
            previous_session.close()
        else:
            _release_protocol(previous)
        RESOURCES.release(previous_owner)
        RESOURCES.release(MANUAL_OWNER)
        occupied = aging_manager.occupied_resources()
        if not RESOURCES.try_bind(
            attempt_owner, "手动控制", keys,
            extra_check=lambda: not any(item in occupied for item in keys),
        ):
            holder = (RESOURCES.holder(key) if key else None) or (
                aging_manager.occupied_resources().get(key) if key else None
            )
            detail = (
                f"{resource_label(key)} 正被 {holder} 占用，请先停止后再试"
                if holder else f"{_connection_label(config)} 正被占用，请先停止后再试"
            )
            raise HTTPException(409, f"无法连接：{detail}")
        _manual_session["connect_attempt"] = attempt_id

    protocol = None
    session = None
    published = False
    try:
        protocol = create_protocol("carvera", config)
        # Makera Studio 式初始化：初始 ?（5s 窗口）→ 下载 /sd/config.txt 解析软限位 → 拉 model/version/sn 等身份
        session = ManualCarveraSession(protocol, config)
        status = session.initialize()
        with _manual_lock:
            still_owner = all(RESOURCES.owner_id(item) == attempt_owner for item in keys)
            if _manual_session.get("connect_attempt") != attempt_id or not still_owner:
                raise HTTPException(409, "无法连接：本次连接已被后续连接或断开操作取代")
            session.start()
            _manual_session.update(
                protocol=protocol, session=session, config=config, connected_at=utc_now(),
                resource_owner=attempt_owner, connect_attempt=None,
            )
            published = True
            state = _connection_snapshot()
    except (ProtocolError, KeyError, ValueError, OSError) as exc:
        raise HTTPException(422, f"连接失败：{exc}") from exc
    finally:
        if not published:
            if session is not None:
                session.close()  # 连不上/被取消都不能留着占串口或留后台轮询线程
            else:
                _release_protocol(protocol)
            RESOURCES.release(attempt_owner)
            with _manual_lock:
                if _manual_session.get("connect_attempt") == attempt_id:
                    _manual_session["connect_attempt"] = None
    return {
        "ok": True,
        "message": f"已连接 {_connection_label(config)}，当前状态：{status.get('state', '—')}",
        "connection": state,
        "status": status,
    }


@app.post("/api/manual/carvera/disconnect")
def manual_carvera_disconnect() -> dict[str, Any]:
    """断开手动控制连接：立即释放串口/TCP 连接与本次预留，之后的指令需要重新点「连接」。"""
    with _manual_lock:
        session = _manual_session.get("session")
        protocol = _manual_session["protocol"]
        was_connected = protocol is not None and not getattr(protocol, "_released", False)
        resource_owner = _manual_session.get("resource_owner") or MANUAL_OWNER
        _manual_session.update(
            protocol=None, session=None, config=None, connected_at=None,
            resource_owner=None, connect_attempt=None,
        )
        if session is not None:
            session.close()
        else:
            _release_protocol(protocol)
        RESOURCES.release(resource_owner)
        RESOURCES.release(MANUAL_OWNER)
        state = _connection_snapshot()
    return {"message": "已断开连接，串口已释放" if was_connected else "当前没有连接", "connection": state}


@app.get("/api/manual/carvera/connection")
def manual_carvera_connection() -> dict[str, Any]:
    """手动控制连接状态：页面刷新或换了标签页后据此恢复显示（未连接时不会自动建连）。"""
    with _manual_lock:
        return _connection_snapshot()


@app.get("/api/manual/carvera/ports")
def manual_carvera_ports() -> dict[str, Any]:
    """列出本机的串口与 MakeraZ1 自动识别结果（手动控制/通讯配置页的串口下拉用；需要 pyserial）。"""
    try:
        import serial.tools.list_ports  # noqa: F401  （只为判断驱动是否可用）
    except ImportError:
        return {"driver_available": False, "ports": [], "message": "缺少 pyserial，无法列出串口：请执行 uv sync --extra hardware"}
    # 串口列表与识别结果用同一个来源，避免“识别到 COM6、列表里却没有”的不一致
    snapshot = detection_snapshot()
    return {
        "driver_available": True,
        "ports": snapshot["ports"],
        # 自动识别结果：页面据此默认选中 MakeraZ1、提示“留空也能连”
        "makera": snapshot["makera"],
        "auto_port": snapshot["auto_port"],
        "auto_reason": snapshot["auto_reason"],
        # 名字含 Makera 的 USB 设备（不是串口）：页面据此提示“设备在、但没暴露 COM 口”
        "usb_devices": snapshot["usb_devices"],
    }


@app.get("/api/manual/carvera/discover")
def manual_carvera_discover(timeout_ms: int = Query(default=3000, ge=200, le=10000)) -> dict[str, Any]:
    """UDP 发现局域网内的 Carvera 设备（不需要先连接；设备每秒向 3333 端口广播名称、IP 与 TCP 端口）。"""
    try:
        return {"devices": discover_carvera_devices(timeout_ms)}
    except OSError as exc:
        raise HTTPException(422, f"UDP 发现设备失败：{exc}") from exc


def _manual_protocol() -> Any:
    """取当前已连接的手动控制协议实例；未连接返回 None（不会自动建连）。"""
    with _manual_lock:
        session = _manual_session_obj()
        if session is not None:
            return session.protocol
        protocol = _manual_session["protocol"]
        if protocol is None or getattr(protocol, "_released", False) or not protocol.connected:
            return None
        return protocol


def _device_entries(protocol: Any, path: str) -> list[dict[str, Any]]:
    """列出设备目录；设备报错（无 SD 卡等）与连接已释放分别转成对应的 HTTP 错误。"""
    try:
        return protocol.execute("list_files", {"path": path, "detailed": True})
    except ProtocolError as exc:
        if str(exc) == protocol.RELEASED_MESSAGE:
            raise HTTPException(409, MANUAL_NOT_CONNECTED) from exc
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/manual/carvera/execute")
def manual_carvera_execute(payload: ManualExecutePayload) -> dict[str, Any]:
    """手动控制：在已连接的会话上执行设备操作；未连接时拒绝（不会悄悄建连占住串口）。"""
    with _manual_lock:
        session = _manual_session_obj()
    if session is not None:
        protocol = session.protocol
        runner = session.execute
    else:
        protocol = _manual_protocol()
        if protocol is None:
            raise HTTPException(409, MANUAL_NOT_CONNECTED)
        runner = protocol.execute
    try:
        result = runner(payload.operation, payload.params)
    except ProtocolError as exc:
        if str(exc) == protocol.RELEASED_MESSAGE:
            raise HTTPException(409, MANUAL_NOT_CONNECTED) from exc
        raise HTTPException(422, str(exc)) from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "operation": payload.operation, "result": result}


class ManualPollingPayload(BaseModel):
    """手动会话轮询开关：diagnose 轮询开关（状态 ? 轮询常驻开启）。"""

    diagnose: bool | None = None


@app.get("/api/manual/carvera/state")
def manual_carvera_state() -> dict[str, Any]:
    """手动会话缓存快照（纯内存读取，不占串口、不触发设备指令）：前端每 500ms 拉取一次刷新界面。"""
    with _manual_lock:
        session = _manual_session_obj()
    if session is None:
        return {"connected": False}
    snap = session.snapshot()
    return snap if snap.get("connected") else {"connected": False}


@app.post("/api/manual/carvera/polling")
def manual_carvera_polling(payload: ManualPollingPayload) -> dict[str, Any]:
    """设置后台轮询（如离开需要诊断回读的界面时关掉 diagnose，状态 ? 仍按 500ms 继续）。"""
    with _manual_lock:
        session = _manual_session_obj()
    if session is None:
        raise HTTPException(409, MANUAL_NOT_CONNECTED)
    return session.set_polling(payload.diagnose)


@app.post("/api/manual/carvera/refresh")
def manual_carvera_refresh() -> dict[str, Any]:
    """手动「刷新」按钮：立即做一次 ? 与 diagnose 轮询（设备锁被长指令占用时安全跳过），返回最新快照。"""
    with _manual_lock:
        session = _manual_session_obj()
    if session is None:
        raise HTTPException(409, MANUAL_NOT_CONNECTED)
    return session.refresh_now()


class ManualFramePayload(BaseModel):
    """手动页“下发指令”的解析请求体：text=文本指令自动组帧，hex=完整帧原文。"""

    mode: Literal["text", "hex"]
    data: str = Field(min_length=1, max_length=20000)


@app.post("/api/manual/carvera/frame")
def manual_carvera_frame(payload: ManualFramePayload) -> dict[str, Any]:
    """解析“下发指令”的输入（不下发、不需要连接）：

    - text：文本指令按固件收包格式组帧（0x8668 + 长度 + 类型 + 数据 + CRC16 + 帧尾），
      返回实际会下发到设备的字节；
    - hex：输入完整帧十六进制，按同一格式校验帧头/长度/帧尾/CRC16，返回解析结果。
    手动控制连接固定使用 XMODEM 变体（见 `_manual_connect_config`）。
    """
    try:
        if payload.mode == "text":
            command = payload.data.strip()
            if not command:
                raise FrameError("指令不能为空")
            msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
            raw = pack_frame(msg_type, command.encode("utf-8"), "xmodem")
        else:
            raw = parse_hex_bytes(payload.data)
        frame = parse_frame(raw, "xmodem")
    except FrameError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "ok": True,
        "mode": payload.mode,
        "frame_hex": raw.hex(" ").upper(),
        "length": len(raw),
        "type": frame.type,
        "type_name": frame_type_name(frame.type),
        "payload_hex": frame.payload.hex(" ").upper(),
        "payload_text": frame.text,
    }


@app.get("/api/manual/carvera/comm-log")
def carvera_comm_log(limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
    """Carvera 通讯调试日志（内存环形缓冲 500 条，最新在后）：收发帧、连接事件、丢帧与传输进度。"""
    entries = list(COMM_LOG)
    return {"entries": entries[-limit:], "total": len(entries)}


@app.delete("/api/manual/carvera/comm-log")
def clear_carvera_comm_log() -> dict[str, Any]:
    """清空通讯调试日志。"""
    COMM_LOG.clear()
    return {"message": "通讯日志已清空"}


@app.get("/api/protocols/carvera/files")
def carvera_device_files(path: str = Query(default="/sd/gcodes", max_length=200)) -> dict[str, Any]:
    """列出 Carvera 设备文件（流程编辑器的文件下拉与手动控制文件管理共用）。

    手动控制页已连接时走会话的串行指令入口（``session.execute``，不绕过 ``_cmd_lock``）；
    未连接时先原子预留资源再临时建连（短超时），列完立即释放——被生产/烧录/老化/手动占用时回 409，不抢设备。
    """
    path = path.strip() or "/sd/gcodes"
    if not path.startswith("/sd"):
        raise HTTPException(422, "设备路径必须以 /sd 开头")
    with _manual_lock:
        session = _manual_session_obj()
    protocol: Any = None
    runner: Any = None
    if session is not None:
        protocol, runner = session.protocol, session.execute
    elif _manual_protocol() is not None:
        protocol, runner = _manual_exec_context()
    if runner is not None:
        try:
            entries = runner("list_files", {"path": path, "detailed": True})
        except ProtocolError as exc:
            if str(exc) == protocol.RELEASED_MESSAGE:
                raise HTTPException(409, MANUAL_NOT_CONNECTED) from exc
            raise HTTPException(422, str(exc)) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
    else:
        temp_config = dict(_carvera_saved_config())
        try:
            temp_config["timeout_ms"] = min(max(int(temp_config.get("timeout_ms") or 2000), 200), 5000)
        except (TypeError, ValueError):
            temp_config["timeout_ms"] = 2000
        key = resource_key("carvera", temp_config)
        keys = [key] if key else []
        temp_owner = f"carvera-files:{uuid.uuid4().hex}"
        occupied = aging_manager.occupied_resources()
        if not RESOURCES.try_bind(
            temp_owner, "设备文件临时读取", keys,
            extra_check=lambda: not any(item in occupied for item in keys),
        ):
            holder = (RESOURCES.holder(key) if key else None) or (
                aging_manager.occupied_resources().get(key) if key else None
            )
            detail = (
                f"{resource_label(key)} 正被 {holder} 占用，请先停止后再试"
                if holder else "目标设备正被占用，请先停止后再试"
            )
            raise HTTPException(409, f"无法读取设备文件：{detail}")
        temporary = None
        try:
            temporary = create_protocol("carvera", temp_config)
            entries = _device_entries(temporary, path)
        finally:
            _release_protocol(temporary)
            RESOURCES.release(temp_owner)
    base = path.rstrip("/")
    # 目录的 name 本身带末尾 /（parse_list_entry 约定），这里保留它让目录路径与文件路径一眼可辨
    return {
        "path": path,
        "entries": [{**entry, "path": f"{base}/{entry['name']}"} for entry in entries],
    }


#: 手动页文件管理「上传」的单文件上限（分块累计到上限即拒绝，再落临时盘传给设备）
MAX_MANUAL_UPLOAD_BYTES = 64 * 1024 * 1024
#: 设备文件名里不允许的字符：路径分隔符、FAT/Windows 都不收的符号与控制字符
_DEVICE_FILE_NAME_BAD_CHARS = re.compile(r'[/\\:<>"|?*\x00-\x1f\x7f]')


def _device_dir_path(raw: str) -> str:
    """手动页文件管理的设备目录：留空取 /sd/gcodes，规范成以 /sd 开头、不带末尾 / 的绝对路径。

    比 /api/protocols/carvera/files 多拦一层 ``..``：设备侧怎么解析它不确定，不让它跳出 SD 卡目录。
    """
    text = raw.strip()
    path = f"/{text.strip('/')}" if text else "/sd/gcodes"
    if path != "/sd" and not path.startswith("/sd/"):
        raise HTTPException(422, "设备路径必须以 /sd 开头")
    if ".." in path.split("/"):
        raise HTTPException(422, "设备路径不能包含 ..")
    return path


def _device_file_name(raw: str) -> str:
    """浏览器选的文件名 → 设备端文件名：只取最后一段（个别浏览器会带相对路径），拒绝空名、点开头与设备不收的字符。

    点开头的文件固件 ``ls`` 不显示，传上去在文件管理里看不到，按不支持处理。
    """
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name.startswith("."):
        raise HTTPException(422, "设备文件名不能为空，也不能以点开头（机器的目录列表不显示点开头的文件）")
    if _DEVICE_FILE_NAME_BAD_CHARS.search(name):
        raise HTTPException(422, '设备文件名不能包含 / \\ : < > " | ? * 或控制字符，请先改名再上传')
    return name


def _manual_exec_context() -> tuple[Any, Any]:
    """当前手动连接的协议实例与指令入口（会话管理器优先）；未连接回 409。

    返回的入口执行期间不要持有 _manual_lock（传输可能跑几分钟，不能挡住状态查询与断开）。
    """
    with _manual_lock:
        session = _manual_session_obj()
    if session is not None:
        return session.protocol, session.execute
    protocol = _manual_protocol()
    if protocol is None:
        raise HTTPException(409, MANUAL_NOT_CONNECTED)
    return protocol, protocol.execute


@app.get("/api/manual/carvera/files")
def manual_carvera_files(path: str = Query(default="/sd/gcodes", max_length=200)) -> dict[str, Any]:
    """手动页文件管理：列出**当前手动连接**设备的一个目录（``ls -s``：名称、大小、修改日期）。

    与 ``/api/protocols/carvera/files`` 的区别：没连接时回 409，不会拿通讯配置页保存的配置临时建连——
    手动页没点「连接」就不该悄悄打开串口。设备忙（文件传输占用设备）时沿用指令互斥的报错（422）。
    """
    target = _device_dir_path(path)
    protocol, runner = _manual_exec_context()
    try:
        entries = runner("list_files", {"path": target, "detailed": True})
    except ProtocolError as exc:
        if str(exc) == protocol.RELEASED_MESSAGE:
            raise HTTPException(409, MANUAL_NOT_CONNECTED) from exc
        raise HTTPException(422, str(exc)) from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    base = target.rstrip("/")
    return {
        "path": target,
        "entries": [{**entry, "path": f"{base}/{entry['name']}"} for entry in entries],
    }


@app.post("/api/manual/carvera/files/upload")
async def manual_carvera_upload(
    request: Request,
    path: str = Query(default="/sd/gcodes", max_length=200),
    name: str = Query(min_length=1, max_length=255),
    timeout_ms: int = Query(default=30000, ge=1000, le=600000),
) -> dict[str, Any]:
    """手动页文件管理「上传」：请求体是文件原始字节，存到当前手动连接设备的 ``path`` 目录、名为 ``name``。

    与 ``/api/firmware/upload`` 同一种直传形式（不走 multipart，不新增依赖）。请求体分块读入并累计大小，
    超过上限立即停止读取（413），不会先把超大请求整体缓冲进内存；正常文件落到临时目录后用手动会话的
    ``upload_file`` 传给设备（同名文件会被设备直接覆盖；设备忙、目录不可写、Alarm 等沿用它的报错），传完即删临时文件。
    ``timeout_ms`` 是握手/单帧的阶段超时：手动会话默认的 2s 对文件传输不够，这里给 30s 起步。
    """
    directory = _device_dir_path(path)
    file_name = _device_file_name(name)
    if _manual_protocol() is None:
        raise HTTPException(409, MANUAL_NOT_CONNECTED)
    declared = request.headers.get("content-length", "").strip()
    if declared.isdigit() and int(declared) > MAX_MANUAL_UPLOAD_BYTES:
        raise HTTPException(413, "文件超过 64 MB 上限")
    buffer = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buffer.extend(chunk)
        if len(buffer) > MAX_MANUAL_UPLOAD_BYTES:
            raise HTTPException(413, "文件超过 64 MB 上限")
    data = bytes(buffer)
    if not data:
        raise HTTPException(422, "上传的文件是空的")
    remote_path = f"{directory}/{file_name}"

    def send_to_device() -> dict[str, Any]:
        """写临时文件并经手动会话上传（同步、耗时，在线程池里执行，不卡事件循环）。"""
        with tempfile.TemporaryDirectory(prefix="carvera-upload-") as staging:
            staged = Path(staging) / "payload"
            try:
                staged.write_bytes(data)
            except OSError as exc:
                raise HTTPException(422, f"上传内容暂存失败：{exc}") from exc
            protocol, runner = _manual_exec_context()
            try:
                result = runner("upload_file", {
                    "local_path": str(staged), "path": remote_path, "timeout_ms": timeout_ms,
                })
            except ProtocolError as exc:
                if str(exc) == protocol.RELEASED_MESSAGE:
                    raise HTTPException(409, MANUAL_NOT_CONNECTED) from exc
                raise HTTPException(422, str(exc)) from exc
            except (KeyError, ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from exc
            return {"ok": True, "path": remote_path, "size": len(data), "result": result}

    return await run_in_threadpool(send_to_device)


@app.get("/api/local-files")
def browse_local_files(path: str = Query(default="", max_length=500)) -> dict[str, Any]:
    """浏览工作站文件系统（管理员）：文件下载/上传的本地路径选择弹窗数据源。

    path 为空时列出可用盘符（Windows）或根目录（POSIX）；目录条目按“目录在前、
    名称不区分大小写”排序，最多返回 500 条；无权限的条目跳过。
    """
    target_text = path.strip()
    if not target_text:
        if os.name == "nt":
            drives = [f"{letter}:\\" for letter in string.ascii_uppercase if Path(f"{letter}:\\").exists()]
            return {"path": "", "parent": "", "entries": [
                {"name": drive, "path": drive, "directory": True, "size": 0} for drive in drives
            ]}
        target_text = "/"
    target = Path(target_text)
    if not target.is_dir():
        raise HTTPException(422, f"目录不存在或不可访问：{target_text}")
    entries: list[dict[str, Any]] = []
    try:
        children = sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except PermissionError as exc:
        raise HTTPException(422, f"目录不可读：{exc}") from exc
    for child in children[:500]:
        try:
            is_dir = child.is_dir()
            entries.append({
                "name": child.name,
                "path": str(child),
                "directory": is_dir,
                "size": 0 if is_dir else child.stat().st_size,
            })
        except OSError:
            continue  # 无权限/已删除的条目直接跳过
    parent = target.parent
    return {
        "path": str(target),
        "parent": "" if parent == target else str(parent),
        "entries": entries,
    }


@app.get("/api/firmware")
def list_firmware() -> list[dict[str, Any]]:
    """固件仓清单（含版本、适用型号、SHA-256 校验和）；清单损坏时返回可读错误而不是 500。"""
    try:
        return load_firmware_index()
    except FlashError as exc:
        raise HTTPException(409, f"{exc}；请修复或移除固件仓目录下的 firmware.json 后重试") from exc


def _check_firmware_component(component: str) -> str:
    """登记固件前的部件校验：非空时必须是本机部件名单（settings，固件管理页可维护）之一。"""
    component = str(component or "").strip()
    if component and component not in database.firmware_components():
        allowed = " / ".join(database.firmware_components())
        raise HTTPException(422, f"固件部件应为 {allowed} 之一，收到：{component}")
    return component


@app.post("/api/firmware", status_code=201, dependencies=[Depends(require_change_note)])
def register_firmware_api(payload: FirmwareRegisterPayload) -> dict[str, Any]:
    """按工作站本地路径登记固件入仓（同名固件登记为版本历史里的一条）。"""
    component = _check_firmware_component(payload.component)
    try:
        return register_firmware(
            payload.source,
            payload.version,
            payload.product_model,
            payload.description,
            component,
            payload.set_active,
        )
    except FlashError as exc:
        raise HTTPException(422, str(exc)) from exc


MAX_FIRMWARE_UPLOAD_BYTES = 256 * 1024 * 1024


@app.post("/api/firmware/upload", status_code=201, dependencies=[Depends(require_change_note)])
async def upload_firmware_api(
    request: Request,
    name: str = Query(min_length=1, max_length=255),
    version: str = Query(min_length=1, max_length=64),
    product_model: str = Query(default="", max_length=64),
    component: str = Query(default="", max_length=64),
    description: str = Query(default="", max_length=500),
    set_active: bool = Query(default=True),
) -> dict[str, Any]:
    """浏览器文件选择上传：请求体为固件原始字节，元信息走查询参数。

    落盘与 SHA-256 计算交给线程池：256 MB 的文件同步做这几步会把事件循环卡住，
    期间所有请求（含健康检查）都无响应。
    """
    filename = Path(name.replace("\\", "/")).name
    if not filename or filename in {".", ".."}:
        raise HTTPException(422, "固件文件名不能为空")
    if ILLEGAL_FIRMWARE_NAME_CHARS.search(filename):
        raise HTTPException(422, "固件文件名含 Windows 不允许的字符（< > : \" | ? * 或控制字符），请先重命名再上传")
    if filename != filename.rstrip(" ."):
        # Windows 落盘时会丢掉结尾的点/空格：登记的名字和仓里的文件对不上，之后按名字找不到
        raise HTTPException(422, "固件文件名不能以点或空格结尾，请先重命名再上传")
    if filename.split(".", 1)[0].upper() in WINDOWS_RESERVED_FILE_NAMES:
        raise HTTPException(422, "固件文件名不能用 Windows 保留设备名（CON、NUL、COM1…），请先重命名再上传")
    _check_firmware_component(component)
    data = await request.body()
    if not data:
        raise HTTPException(422, "固件文件内容为空")
    if len(data) > MAX_FIRMWARE_UPLOAD_BYTES:
        raise HTTPException(422, "固件文件超过 256 MB 上限")

    def stage_and_register() -> dict[str, Any]:
        """把上传内容写到临时目录并登记入仓（同步、耗时，在线程池里执行）。"""
        with tempfile.TemporaryDirectory() as staging:
            staged = Path(staging) / filename
            # Windows 路径上限 260：文件名本身没超限，加上暂存目录也可能超
            if len(str(staged)) >= 260:
                raise HTTPException(422, f"固件文件名过长（{len(filename)} 字符）：加上暂存目录会超过 Windows 的路径上限，请缩短文件名")
            try:
                staged.write_bytes(data)
            except OSError as exc:
                raise HTTPException(422, f"固件暂存失败：{exc}") from exc
            try:
                return register_firmware(staged, version, product_model, description, component, set_active)
            except FlashError as exc:
                raise HTTPException(422, str(exc)) from exc

    return await run_in_threadpool(stage_and_register)


@app.post("/api/firmware/{name}/verify")
def verify_firmware(name: str) -> dict[str, Any]:
    """校验固件版本：文件存在且 SHA-256 与登记一致（防烧入被替换的文件）。

    参数可以是固件名（校验当前版本）、条目 ID 或 名称@版本（校验钉住的版本）。
    """
    try:
        entry = find_firmware(name)
    except FlashError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "ok": True,
        "message": f"固件 {entry['name']}（v{entry.get('version', '?')}）校验通过，SHA-256 与登记一致",
        "firmware": entry,
    }


@app.post("/api/firmware/{entry_id}/activate", dependencies=[Depends(require_change_note)])
def activate_firmware_api(entry_id: str) -> dict[str, Any]:
    """把指定固件版本（按条目 ID）设为其固件名的当前版本。

    流程与烧录台里没钉版本的引用（裸固件名）从此改烧这一版——回滚就用这个。
    """
    try:
        entry = activate_firmware(entry_id)
    except FlashError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "ok": True,
        "message": f"固件 {entry['name']} 的当前版本已切到 v{entry.get('version', '?')}",
        "firmware": entry,
    }


def _firmware_referencing_scripts(
    targets: list[dict[str, Any]], whole_names: set[str]
) -> list[dict[str, str]]:
    """启用的流程里有哪些 flash 动作引用了将被删除的固件版本。

    引用口径与 find_firmware 一致：裸固件名跟「当前版本」，名称@版本钉死具体版本。
    钉住被删版本的引用一律算数；裸固件名引用只在删当前版本或删整个固件名时算数
    （删非当前的历史版本不影响任何流程）。${变量} 模板引用按文本匹配兜底。
    """
    target_names = {str(entry.get("name")) for entry in targets}
    active_names = {str(entry.get("name")) for entry in targets if entry.get("active")}
    blocked_names = target_names & (whole_names | active_names)
    pinned_versions = {(str(entry.get("name")), str(entry.get("version") or "")) for entry in targets}
    referencing: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in database.all("SELECT id, name, definition_json FROM scripts WHERE enabled = 1"):
        try:
            definition = json.loads(row["definition_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        hit = False
        for node in iter_test_nodes(definition):
            for action in node.get("actions") or []:
                if not isinstance(action, dict) or action.get("type") != "flash":
                    continue
                ref = str(action.get("firmware") or "").strip()
                if not ref:
                    continue
                if ref in blocked_names:
                    hit = True
                    break
                if "@" in ref:
                    name, _, version = ref.rpartition("@")
                    if name and (name, version) in pinned_versions:
                        hit = True
                        break
            if hit:
                break
        if hit and (str(row["id"]), str(row["name"])) not in seen:
            seen.add((str(row["id"]), str(row["name"])))
            referencing.append({"id": row["id"], "name": row["name"]})
    return referencing


def _firmware_busy_jobs(targets: list[dict[str, Any]], whole_names: set[str]) -> int:
    """排队/执行中的烧录任务有多少条用着将被删除的固件（钉住 ID 的精确算，按名的看会不会换内容）。"""
    blocked_names = {str(entry.get("name")) for entry in targets if entry.get("active")} | whole_names
    target_ids = [str(entry.get("id")) for entry in targets]
    count = 0
    for entry_id in target_ids:
        count += int(
            database.one(
                "SELECT COUNT(*) AS n FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING') AND firmware_id = ?",
                (entry_id,),
            )["n"]
        )
    for name in blocked_names:
        count += int(
            database.one(
                "SELECT COUNT(*) AS n FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING') AND firmware_name = ?",
                (name,),
            )["n"]
        )
    return count


@app.delete("/api/firmware/{name}")
def delete_firmware_api(name: str) -> dict[str, Any]:
    """删除固件版本：按 ID 或 名称@版本 删单个版本，按裸固件名删该固件名的全部版本。

    被启用中的流程钉住被删版本、或按名引用当前版本/整固件时拒绝（409）；排队/执行中
    的烧录任务占用时同样拒绝。删掉当前版本且还剩其他版本时，当前版本自动移到剩余
    登记最新的一版（返回消息里说明）。历史烧录记录保存快照，删除不影响追溯。
    """
    try:
        targets = resolve_firmware_targets(name)
    except FlashError as exc:
        raise HTTPException(404, str(exc)) from exc
    # 裸固件名删除（目标条目的名字都等于参数本身）= 整个固件名的全部版本一起删
    needle = name.strip()
    whole_names = {str(entry.get("name")) for entry in targets if str(entry.get("name")) == needle}
    referencing = _firmware_referencing_scripts(targets, whole_names)
    if referencing:
        flow_names = "、".join(item["name"] for item in referencing)
        raise HTTPException(409, f"固件 {needle} 正被流程引用（{flow_names}），请先修改或停用这些流程再删除")
    busy_jobs = _firmware_busy_jobs(targets, whole_names)
    if busy_jobs:
        raise HTTPException(409, f"固件 {needle} 有 {busy_jobs} 条排队/执行中的烧录任务正在使用，请等任务结束或取消后再删除")
    active_before = {str(entry.get("name")): entry.get("id") for entry in targets if entry.get("active")}
    try:
        removed = delete_firmware(name)
    except FlashError as exc:
        raise HTTPException(404, str(exc)) from exc
    if len(removed) == 1:
        summary = f"固件 {removed[0]['name']}（v{removed[0].get('version', '?')}）"
    else:
        versions = "、".join(f"v{entry.get('version', '?')}" for entry in removed)
        summary = f"固件 {removed[0]['name']} 的 {len(removed)} 个版本（{versions}）"
    moved: list[str] = []
    index_after = load_firmware_index()
    for firmware_name, old_id in active_before.items():
        remaining = [item for item in index_after if item.get("name") == firmware_name]
        current = next((item for item in remaining if item.get("active")), None)
        if current is not None and current.get("id") != old_id:
            moved.append(f"{firmware_name} 的当前版本已自动切到 v{current.get('version', '?')}")
    message = f"{summary}已从固件仓删除"
    if moved:
        message += "；" + "；".join(moved)
    return {"ok": True, "message": message, "firmware": removed[-1], "removed": removed}


#: 「通用」是部件为空的展示口径，不是名单里的一项：不许建也不许删
RESERVED_FIRMWARE_COMPONENT = "通用"


def _firmware_component_list() -> list[str]:
    components = database.firmware_components()
    if not components:
        raise HTTPException(409, "固件部件名单为空，请先在固件管理页添加部件")
    return components


def _locate_firmware_component(name: str) -> tuple[list[str], int]:
    """按名字定位部件在名单里的下标；不存在返回 404。名字前后空格不参与匹配（与登记口径一致）。"""
    components = _firmware_component_list()
    index = next((i for i, item in enumerate(components) if item == name.strip()), -1)
    if index < 0:
        raise HTTPException(404, f"固件部件不存在：{name}")
    return components, index


@app.get("/api/firmware/components")
def list_firmware_components() -> dict[str, Any]:
    """固件部件名单与各部件的引用数（固件管理页「部件管理」与各处部件下拉的数据源）。"""
    components = database.firmware_components()
    usage = count_component_usage()
    return {"components": components, "usage": {name: usage.get(name, 0) for name in components}}


@app.post("/api/firmware/components", status_code=201)
def add_firmware_component(payload: FirmwareComponentPayload) -> dict[str, Any]:
    """新增固件部件：追加到名单末尾，新部件立即出现在登记与筛选的下拉里。"""
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "固件部件名不能为空")
    if name == RESERVED_FIRMWARE_COMPONENT:
        raise HTTPException(422, f"「{RESERVED_FIRMWARE_COMPONENT}」是未指定部件的展示口径，不能作为部件名")
    components = database.firmware_components()
    if name in components:
        raise HTTPException(409, f"固件部件已存在：{name}")
    database.save_setting("firmware_components", [*components, name])
    return {"ok": True, "message": f"固件部件已添加：{name}", "components": [*components, name]}


@app.put("/api/firmware/components/{name}")
def rename_firmware_component(name: str, payload: FirmwareComponentRenamePayload) -> dict[str, Any]:
    """固件部件改名：名单里的名字更新，固件仓里引用该部件的版本条目一并跟着改。"""
    if name.strip() == RESERVED_FIRMWARE_COMPONENT:
        raise HTTPException(404, f"固件部件不存在：{name}")
    components, index = _locate_firmware_component(name)
    new_name = payload.name.strip()
    if not new_name:
        raise HTTPException(422, "固件部件名不能为空")
    if new_name == RESERVED_FIRMWARE_COMPONENT:
        raise HTTPException(422, f"「{RESERVED_FIRMWARE_COMPONENT}」是未指定部件的展示口径，不能作为部件名")
    if new_name == components[index]:
        return {"ok": True, "message": "部件名未变化", "components": components}
    if new_name in components:
        raise HTTPException(409, f"固件部件已存在：{new_name}")
    changed = rename_component_entries(components[index], new_name)
    components[index] = new_name
    database.save_setting("firmware_components", components)
    detail = f"，{changed} 个固件版本已同步更新" if changed else "（暂无固件使用该部件）"
    return {"ok": True, "message": f"部件 {name} 已改名为 {new_name}{detail}", "components": components}


@app.delete("/api/firmware/components/{name}")
def delete_firmware_component(name: str) -> dict[str, Any]:
    """删除固件部件：仍有固件版本登记在该部件下时拒绝（409），先改这些固件的部件或删除固件。"""
    components, index = _locate_firmware_component(name)
    target = components[index]
    usage = count_component_usage().get(target, 0)
    if usage:
        raise HTTPException(
            409,
            f"固件部件 {target} 正被 {usage} 个固件版本使用，请先在固件仓里修改这些固件的部件（或删除固件）再删除部件",
        )
    components.pop(index)
    database.save_setting("firmware_components", components)
    return {"ok": True, "message": f"固件部件已删除：{target}", "components": components}


@app.get("/api/flashers")
def get_flashers() -> list[dict[str, Any]]:
    """烧录后端目录（名称、描述、驱动可用性）。"""
    return flasher_catalog()


@app.get("/api/flasher/config")
def get_flasher_config() -> dict[str, Any]:
    """读取当前生效的烧录配置：取通道配置里的默认通道（旧字段视图，运行时以此为准）。"""
    profiles = database.setting("flasher_profiles", None)
    if profiles:
        try:
            backend, config, _ = resolve_flasher_profile(profiles, "")
            return {"backend": backend, "config": config}
        except FlashError:
            pass
    return database.setting("flasher", DEFAULT_FLASHER_CONFIG)


@app.put("/api/flasher/config")
def save_flasher_config(payload: FlasherConfigPayload) -> dict[str, Any]:
    """保存烧录后端配置（兼容旧接口）：同步成通道配置里的默认通道，执行器按通道执行。"""
    if not has_flasher(payload.backend):
        raise HTTPException(422, f"不支持的烧录后端：{payload.backend}")
    config = {"backend": payload.backend, "config": payload.config}
    profiles = database.setting("flasher_profiles", None)
    if profiles:
        try:
            normalized = normalize_flasher_profiles(profiles)
        except FlashError as exc:
            raise HTTPException(422, str(exc)) from exc
        default_name = normalized["default"]
        normalized["profiles"] = [
            entry if entry["name"] != default_name else {"name": default_name, "backend": payload.backend, "config": payload.config}
            for entry in normalized["profiles"]
        ]
        database.save_setting("flasher_profiles", normalized)
    database.save_setting("flasher", config)
    return config


@app.post("/api/flasher/test")
def test_flasher(payload: FlasherConfigPayload) -> dict[str, Any]:
    """探测烧录后端可用性（驱动是否安装、命令模板是否配置等）。"""
    if not has_flasher(payload.backend):
        raise HTTPException(422, f"不支持的烧录后端：{payload.backend}")
    flasher = create_flasher(payload.backend, payload.config)
    try:
        return flasher.probe()
    finally:
        try:
            flasher.close()
        except Exception:
            pass


@app.get("/api/flasher/profiles")
def get_flasher_profiles() -> dict[str, Any]:
    """烧录通道配置：默认通道名 + 全部通道（名字、后端、参数）。"""
    return database.setting("flasher_profiles", {"default": "", "profiles": []})


@app.put("/api/flasher/profiles")
def save_flasher_profiles(payload: FlasherProfilesPayload) -> dict[str, Any]:
    """整体保存烧录通道配置：校验名字唯一、后端合法、默认通道存在；旧 flasher 键同步默认通道。"""
    value = {
        "default": payload.default,
        "profiles": [entry.model_dump() for entry in payload.profiles],
    }
    try:
        normalized = normalize_flasher_profiles(value)
    except FlashError as exc:
        raise HTTPException(422, str(exc)) from exc
    database.save_setting("flasher_profiles", normalized)
    # 旧 ``flasher`` 键同步成默认通道：升级前的代码/工具读它也能拿到当前生效配置
    default_profile = next(entry for entry in normalized["profiles"] if entry["name"] == normalized["default"])
    database.save_setting("flasher", {"backend": default_profile["backend"], "config": default_profile["config"]})
    return normalized


@app.get("/api/serial-ports")
def list_serial_ports() -> list[dict[str, Any]]:
    """本机串口列表（烧录通道、通讯配置、手动控制的串口下拉用）：只枚举不连接。"""
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise HTTPException(409, "缺少 pyserial，请执行 uv sync --extra hardware") from exc
    return [
        {"device": port.device, "description": port.description or "", "hwid": port.hwid or ""}
        for port in list_ports.comports()
    ]


def _flash_bench_state_view(stored: Any) -> dict[str, Any]:
    if isinstance(stored, dict) and isinstance(stored.get("rows"), list):
        state = dict(stored)
        if not isinstance(state.get("row_job_ids"), list):
            state["row_job_ids"] = []
        revision = state.get("revision")
        state["revision"] = revision if isinstance(revision, int) and revision >= 0 else 0
        state["client_id"] = str(state.get("client_id") or "")
        state["exists"] = True
        return state
    return {"rows": [], "row_job_ids": [], "revision": 0, "client_id": "", "exists": False}


@app.get("/api/flash-bench")
def get_flash_bench_state() -> dict[str, Any]:
    """读取烧录台上次保存的工位、参数与工位绑定的任务 ID（程序重启/浏览器存储被清后仍可恢复）。"""
    return _flash_bench_state_view(database.setting("flash_bench_state", None))


@app.put("/api/flash-bench")
def save_flash_bench_state(payload: FlashBenchStatePayload) -> dict[str, Any]:
    """保存烧录台状态；带 base_revision 时做原子乐观锁比较，旧快照晚到返回 409 而不覆盖新状态。"""
    rows = []
    for entry in payload.rows:
        item = entry.model_dump()
        if not entry.uid:
            item.pop("uid", None)
        rows.append(item)
    row_job_ids = list(payload.row_job_ids)
    if len(json_dumps({"rows": rows, "row_job_ids": row_job_ids}).encode("utf-8")) > 64 * 1024:
        raise HTTPException(422, "烧录台状态过大（每行参数合计不能超过 64KB）")
    now = utc_now()
    with database.transaction() as connection:
        row = connection.execute("SELECT value_json FROM settings WHERE key = ?", ("flash_bench_state",)).fetchone()
        try:
            stored = json.loads(row["value_json"]) if row else None
        except (TypeError, ValueError):
            stored = None
        current = _flash_bench_state_view(stored)
        if payload.base_revision is not None and payload.base_revision != current["revision"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "flash_bench_conflict",
                    "message": "烧录台工位已在其他页面更新，正在合并最新状态",
                    "state": current,
                },
            )
        state = {
            "rows": rows,
            "row_job_ids": row_job_ids,
            "revision": current["revision"] + 1,
            "client_id": payload.client_id,
            "updated_at": now,
        }
        connection.execute(
            "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            ("flash_bench_state", json_dumps(state), now),
        )
    return _flash_bench_state_view(state)


@app.post("/api/flash-jobs", status_code=201)
def submit_flash_jobs(payload: FlashJobsPayload, request: Request) -> list[dict[str, Any]]:
    """烧录台批量提交：每行一个任务独立执行，并行上限由系统设置 flash_job_parallel 控制。"""
    user = request.state.user
    if user["role"] != "admin" and "firmware" not in (user.get("features") or []):
        if any(item.backend == "external_tool" for item in payload.items):
            raise HTTPException(403, "手动自定义外部命令烧录需要固件管理权限，请使用预置的命名烧录通道")
    items = [entry.model_dump() for entry in payload.items]
    station = payload.station.strip() or _effective_station("")
    try:
        return flash_jobs.submit(items, station, user["username"])
    except FlashError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/flash-jobs/active")
def active_flash_jobs() -> list[dict[str, Any]]:
    """排队与执行中的烧录任务（烧录台轮询进度用）。"""
    return flash_jobs.active()


@app.get("/api/flash-jobs")
def list_flash_jobs(limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
    """最近结束的烧录任务（含失败与取消）。"""
    return flash_jobs.history(limit)


@app.get("/api/flash-jobs/{job_id}")
def get_flash_job(job_id: int) -> dict[str, Any]:
    """按 ID 精确查询一条烧录任务：绑定在工位卡片上的进度不受最近历史条数截断影响。"""
    job = flash_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, f"烧录任务 #{job_id} 不存在")
    return job


@app.post("/api/flash-jobs/{job_id}/cancel")
def cancel_flash_job(job_id: int) -> dict[str, Any]:
    """取消还在排队的烧录任务；执行中的任务不支持中断（串口半砖风险）。"""
    try:
        return flash_jobs.cancel(job_id)
    except FlashError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete("/api/flash-jobs/{job_id}")
def delete_flash_job(job_id: int) -> dict[str, Any]:
    """从烧录台历史删除一条已结束的任务；flash_records 的 SN 追溯保留。"""
    try:
        job = flash_jobs.delete_finished(job_id)
    except FlashError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "message": f"任务 #{job_id} 已从烧录台历史删除（追溯保留）", "job": job}


@app.delete("/api/flash-jobs")
def clear_flash_job_history() -> dict[str, Any]:
    """清空烧录台历史（删除全部已结束的任务行）；flash_records 的 SN 追溯保留。"""
    count = flash_jobs.clear_history()
    return {"ok": True, "cleared": count, "message": f"已清除 {count} 条历史任务（烧录追溯记录保留）"}


def _flash_record_filters(sn: str, ok: str, product: str, date_from: str, date_to: str) -> tuple[list[str], list[Any]]:
    """烧录记录列表/导出共用的筛选条件（SN 模糊、产品、结果、本地日期范围）。"""
    conditions: list[str] = []
    params: list[Any] = []
    if sn.strip():
        literal = sn.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append("sn LIKE ? ESCAPE '\\'")
        params.append(f"%{literal}%")
    if product.strip():
        if product == "-":  # "-" = 通用（未指定产品，老数据/未选产品的记录）
            conditions.append("product_model = ''")
        else:
            conditions.append("product_model = ?")
            params.append(product.strip())
    if ok not in ("", None):
        if ok not in ("0", "1"):
            raise HTTPException(422, "结果筛选值应为 1（成功）或 0（失败）")
        conditions.append("ok = ?")
        params.append(int(ok))
    for text, operator in ((date_from, ">="), (date_to, "<")):
        if text.strip():
            bounds = local_date_bounds_utc(text)
            if bounds is None:
                raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
            conditions.append(f"finished_at {operator} ?")
            params.append(bounds[0 if operator == ">=" else 1])
    return conditions, params


def _flash_record_item(row: sqlite3.Row) -> dict[str, Any]:
    """烧录记录列表项：details 里只取日志文件名，不把两万行工具输出带回前端。"""
    try:
        details = json.loads(row["details_json"] or "{}")
    except (TypeError, ValueError):
        details = {}
    log_file = str(details.get("log_file") or "")
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "item_path": row["item_path"],
        "sn": row["sn"],
        "station": row["station"],
        "operator": row["operator"],
        "product_model": row["product_model"],
        "firmware_name": row["firmware_name"],
        "firmware_version": row["firmware_version"],
        "firmware_sha256": row["firmware_sha256"],
        "backend": row["backend"],
        "ok": bool(row["ok"]),
        "message": row["message"],
        "duration_ms": row["duration_ms"],
        "finished_at": row["finished_at"],
        "log_file": log_file,
        "has_log": bool(log_file),
    }


@app.get("/api/flash-records")
def list_flash_records(
    sn: str = "",
    ok: str = "",
    product: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """烧录追溯记录（flash_records）：按 SN / 产品 / 结果 / 完成日期筛选，最新的在前。"""
    conditions, params = _flash_record_filters(sn, ok, product, date_from, date_to)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    total = database.one(f"SELECT COUNT(*) AS count FROM flash_records {where}", tuple(params))["count"]
    rows = database.all(
        f"SELECT * FROM flash_records {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    return {"total": total, "items": [_flash_record_item(row) for row in rows]}


def _csv_cell(value: Any) -> Any:
    """防止 SN/消息等外部文本在 Excel 里被当成公式执行。"""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


@app.get("/api/flash-records/export.csv")
def export_flash_records(sn: str = "", ok: str = "", product: str = "", date_from: str = "", date_to: str = "") -> PlainTextResponse:
    """导出烧录记录为 CSV（当前筛选条件全部记录，带 BOM，Excel 可直接打开）。"""
    conditions, params = _flash_record_filters(sn, ok, product, date_from, date_to)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = database.iter_rows(f"SELECT * FROM flash_records {where} ORDER BY id DESC", tuple(params))
    buffer = io.StringIO()
    buffer.write("﻿")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([
        "记录号", "SN", "产品", "烧录结果", "固件", "版本", "SHA-256", "通道/后端", "工站", "操作员",
        "耗时(ms)", "完成时间", "日志文件", "消息",
    ])
    for row in rows:
        try:
            details = json.loads(row["details_json"] or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        writer.writerow([
            row["id"], _csv_cell(row["sn"]), _csv_cell(row["product_model"] or "通用"), "成功" if row["ok"] else "失败",
            _csv_cell(row["firmware_name"]), _csv_cell(row["firmware_version"]), _csv_cell(row["firmware_sha256"]),
            _csv_cell(row["backend"]), _csv_cell(row["station"]), _csv_cell(row["operator"]), row["duration_ms"],
            local_time_text(row["finished_at"]), _csv_cell(details.get("log_file", "")), _csv_cell(row["message"]),
        ])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return PlainTextResponse(
        buffer.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="flash-records-{stamp}.csv"'},
    )


@app.get("/api/flash-records/{record_id}/log")
def download_flash_log(record_id: int) -> FileResponse:
    """下载某条烧录记录对应的厂商工具完整日志（flashmagic / external_tool 等）。"""
    row = database.one("SELECT * FROM flash_records WHERE id = ?", (record_id,))
    if row is None:
        raise HTTPException(404, f"烧录记录 #{record_id} 不存在")
    try:
        details = json.loads(row["details_json"] or "{}")
    except (TypeError, ValueError):
        details = {}
    relative = str(details.get("log_file") or "").strip()
    if not relative:
        raise HTTPException(404, "这条记录没有保存工具日志（升级前的记录只有摘要）")
    data_root = config_data_dir().resolve()
    logs_root = (data_root / "logs").resolve()
    path = (data_root / relative).resolve()
    # 只允许下载数据目录 logs/ 下的文件：details_json 是历史数据，不能当成任意路径读
    if not path.is_relative_to(logs_root) or path == logs_root or not path.is_file():
        raise HTTPException(404, "日志文件已不存在（可能被清理）")
    filename = f"{row['sn'] or 'record'}-{row['firmware_name'] or 'flash'}-{record_id}.log"
    return FileResponse(path, filename=filename, media_type="text/plain; charset=utf-8")


@app.delete("/api/flash-records/{record_id}")
def delete_flash_record_by_id(record_id: int) -> dict[str, Any]:
    """删除一条烧录记录（烧录台追溯页单条删除）；只删终端本地，已同步到 Hub 的副本保留。"""
    try:
        row = delete_flash_record(database, record_id)
    except FlashError as exc:
        raise HTTPException(404, str(exc)) from exc
    item = _flash_record_item(row)
    return {"ok": True, "message": f"烧录记录 #{record_id}（{item['sn']}）已删除", "record": item}


@app.delete("/api/flash-records")
def purge_flash_records_by_filter(
    sn: str = "",
    ok: str = "",
    product: str = "",
    date_from: str = "",
    date_to: str = "",
) -> dict[str, Any]:
    """按筛选条件批量删除烧录记录（烧录台追溯页「清空筛选结果」）；不带筛选参数 = 删除全部。

    只删终端本地，已同步到 Hub 的副本保留。
    """
    conditions, params = _flash_record_filters(sn, ok, product, date_from, date_to)
    count = purge_flash_records(database, conditions, params)
    scope = "当前筛选条件下的" if conditions else "全部"
    return {"ok": True, "cleared": count, "message": f"已删除{scope} {count} 条烧录记录（已同步到主服务端的副本保留）"}


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    """读取系统设置（终端工站、默认操作员、SN 正则、自动上传、复测上限、扫码即测、记录保留、自动备份）。"""
    return {key: database.setting(key, value) for key, value in DEFAULT_SETTINGS.items()}


#: 这几项是工位策略的必填项：纯空白 strip 后会变成空串落库，SN 校验失效后所有扫码预检都被拦，生产直接阻断
_REQUIRED_SETTING_LABELS = {"station_id": "终端工位", "operator": "默认操作员", "sn_pattern": "SN 校验规则"}
# 策略类设置项：Hub「策略模板」可下发默认值；本机显式保存过的项标记 source=local，模板不再自动覆盖
POLICY_SETTING_KEYS = ("sn_pattern", "max_retests", "sn_hub_guard", "sn_offline_policy", "max_parallel_tests", "station_id")


@app.put("/api/settings")
def save_settings(payload: SettingsPayload) -> dict[str, Any]:
    """保存系统设置（仅管理员）：只改请求里带上的项；SN 正则先做编译校验，并拦下会灾难性回溯的写法。"""
    changes = payload.model_dump(exclude_none=True)
    if ("sn_hub_guard" in changes or "sn_offline_policy" in changes) and (
        changes.get("sn_offline_policy", hub_sn_guard.offline_policy(database)) == "forbid"
    ):
        changes["sn_hub_guard"] = True
    if "sn_pattern" in changes:
        try:
            re.compile(changes["sn_pattern"])
        except re.error as exc:
            raise HTTPException(422, f"SN 正则表达式无效：{exc}") from exc
        risk = _sn_pattern_risk(changes["sn_pattern"])
        if risk:
            raise HTTPException(422, risk)
    for key, value in changes.items():
        if isinstance(value, str):
            value = value.strip()
            # 先 strip 再复查非空（与 create_user 对 display_name 同一套）：min_length 拦不住纯空白
            if not value and key in _REQUIRED_SETTING_LABELS:
                raise HTTPException(422, f"{_REQUIRED_SETTING_LABELS[key]}不能为空")
        database.save_setting(key, value)
        if key in POLICY_SETTING_KEYS:
            database.save_setting(f"policy_source_{key}", "local")
    if "debug_mode" in changes:
        # 调试模式开关立刻作用于同步后台线程：开了就停推停拉停查找，关了马上恢复（不等下一轮轮询）
        sync_manager.config_changed()
    return get_settings()


@app.get("/api/policy-sources")
def get_policy_sources() -> dict[str, str]:
    """各策略项的来源：default（内置默认）/ hub（Hub 模板下发）/ local（本机显式设置）。"""
    return {key: (database.setting(f"policy_source_{key}") or "default") for key in POLICY_SETTING_KEYS}


@app.get("/api/mes/config")
def get_mes_config() -> dict[str, Any]:
    """读取 MES 配置（报告上传 + 复测开关 repeat_test_guard + master_data 主数据段）。"""
    return database.setting("mes", DEFAULT_MES_CONFIG)


@app.put("/api/mes/config")
def save_mes_config(payload: ConfigPayload) -> dict[str, Any]:
    """保存 MES 配置（先整体校验，含 master_data 段）。

    关闭模拟数据（master_data.simulator_enabled = false）时顺带清掉模拟器同步来的
    产品/工站行（本地数据与 HTTP 同步的数据不动），返回值带清理条数 purged_simulator。
    """
    _validate_mes_config(payload.config)
    database.save_setting("mes", payload.config)
    purged = 0
    master = payload.config.get("master_data")
    if isinstance(master, dict) and master.get("simulator_enabled") is False:
        purged = MESMasterData(database).purge_simulator_rows()
    return {**payload.config, "purged_simulator": purged}


@app.get("/api/mes/preview")
def preview_mes_payload() -> dict[str, Any]:
    """报文预览：用最新一份报告（没有则用内置示例）渲染实际发送结构，不发起网络请求。"""
    row = database.one(
        "SELECT report_json FROM reports WHERE deleted_at IS NULL AND COALESCE(report_kind, 'FULL') != 'PARTIAL' "
        "ORDER BY finished_at DESC LIMIT 1"
    )
    if row:
        report = json.loads(row["report_json"])
    else:
        report = {
            "schema_version": "1.0",
            "report_no": "RPT-YYYYMMDD-DEMO",
            "sn": "SN-DEMO-0001",
            "product_model": "DEMO-100",
            "station": database.setting("station_id"),
            "operator": database.setting("operator"),
            "script": {"id": 1, "name": "示例脚本", "version": 1},
            "status": "PASS",
            "started_at": utc_now(),
            "finished_at": utc_now(),
            "duration_ms": 1200,
            "summary": {"total": 1, "passed": 1, "failed": 0},
            "items": [{"item_id": "self_test", "name": "产品功能自检", "status": "PASS", "actual": "PASS"}],
        }
    try:
        return build_payload(report, database.setting("mes", DEFAULT_MES_CONFIG))
    except MESUploadError as exc:
        raise HTTPException(422, str(exc)) from exc


def _master_error(exc: MESMasterError) -> HTTPException:
    """主数据异常 → HTTP 状态码映射：同步失败 502、不存在 404、冲突 409、参数 422。"""
    if isinstance(exc, MESSyncError):
        return HTTPException(502, str(exc))
    if isinstance(exc, MESMasterMissingError):
        return HTTPException(404, str(exc))
    if isinstance(exc, MESMasterConflictError):
        return HTTPException(409, str(exc))
    return HTTPException(422, str(exc))


@app.get("/api/mes/products")
def list_master_products(include_disabled: bool = True) -> dict[str, Any]:
    """产品主数据列表（操作工只读，执行台/流程编排的产品下拉数据源）。"""
    return MESMasterData(database).list_items("products", include_disabled)


@app.get("/api/mes/stations")
def list_master_stations(include_disabled: bool = True) -> dict[str, Any]:
    """工站主数据列表（操作工只读，执行台工站与工位策略下拉数据源）。"""
    return MESMasterData(database).list_items("stations", include_disabled)


@app.post("/api/mes/sync")
def sync_master_data(payload: MasterSyncPayload) -> dict[str, Any]:
    """手动同步主数据（管理员）：从 MES/模拟器拉取并 upsert，返回新增/更新/停用统计。"""
    try:
        return MESMasterData(database).sync(payload.target)
    except MESMasterError as exc:
        raise _master_error(exc) from exc


@app.post("/api/mes/products", status_code=201)
def create_master_product(payload: MasterItemPayload) -> dict[str, Any]:
    """添加本地产品（管理员）；编号冲突返回 409。"""
    try:
        item = MESMasterData(database).create_item("products", payload.model_dump())
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "本地产品已添加", "item": item}


@app.put("/api/mes/products/{code}")
def update_master_product(code: str, payload: MasterItemPayload) -> dict[str, Any]:
    """更新产品：本地行可改名称/规格，MES 行仅支持启用/停用。

    只更新请求里带上的字段（exclude_unset）：页面的启用/停用只发 `{enabled}`，
    未传的名称不能被 Pydantic 的默认空串覆盖，否则本地行会误报“名称不能为空”。
    """
    try:
        item = MESMasterData(database).update_item("products", code, payload.model_dump(exclude_unset=True))
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "产品已更新", "item": item}


@app.delete("/api/mes/products/{code}")
def delete_master_product(code: str) -> dict[str, str]:
    """删除本地产品；MES 同步行返回 409。"""
    try:
        MESMasterData(database).delete_item("products", code)
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "本地产品已删除"}


@app.post("/api/mes/stations", status_code=201)
def create_master_station(payload: MasterItemPayload) -> dict[str, Any]:
    """添加本地工站（管理员）；编号冲突返回 409。"""
    try:
        item = MESMasterData(database).create_item("stations", payload.model_dump())
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "本地工站已添加", "item": item}


@app.put("/api/mes/stations/{code}")
def update_master_station(code: str, payload: MasterItemPayload) -> dict[str, Any]:
    """更新工站：本地行可改名称/产线/类型，MES 行仅支持启用/停用；只更新请求里带上的字段。"""
    try:
        item = MESMasterData(database).update_item("stations", code, payload.model_dump(exclude_unset=True))
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "工站已更新", "item": item}


@app.delete("/api/mes/stations/{code}")
def delete_master_station(code: str) -> dict[str, str]:
    """删除本地工站；MES 同步行返回 409。"""
    try:
        MESMasterData(database).delete_item("stations", code)
    except MESMasterError as exc:
        raise _master_error(exc) from exc
    return {"message": "本地工站已删除"}


def _record_scan(sn: str, script: sqlite3.Row, station: str, user: dict[str, Any], reason: str) -> None:
    """扫码预检留痕（主数据服务端据此统计拦截率与拦截原因）；写失败不影响预检结果本身。"""
    try:
        database.execute(
            "INSERT INTO scan_events(sn, product_model, flow_uid, script_name, station, username, can_start, reason, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sn, script["product_model"], script["uid"] or "", script["name"], station, user["username"],
             1 if reason == "ok" else 0, reason, utc_now()),
        )
    except Exception:  # noqa: BLE001 - 留痕失败不能挡住扫码
        log_exception()


@app.post("/api/test-runs/scan")
def scan_sn(payload: SNPayload, request: Request) -> dict[str, Any]:
    """扫码预检：判定该 SN 是否允许（复）测。

    SN 格式（sn_pattern 正则）始终由本机校验。已测记录（第 2、3 条按「SN + 流程」判定，受 MES 配置
    repeat_test_guard 开关控制）在开启 sn_hub_guard 且连上 Hub 时由 Hub 按全局已上传报告统一判定，
    其它终端正在测同一 SN 也会被 Hub 预占租约拦截；未接 Hub 时按终端 sn_offline_policy（local/allow/forbid）决定。
    本机规则细则：
    1. SN 已绑定了别的产品型号 → 拒绝（换用对应产品的流程，或由管理员处理）；绑定只在首次扫码时建立，
       不会被后来的扫码改写；
    2. 本流程已有 PASS 报告 → 禁止重复测试（同一台产品可以接着测别的流程）；
    3. 本流程已完成次数（该 SN 在本流程下的正式报告数）达到 1 + 生效复测上限 → 禁止再测；
       失败数据全部保留，不会因复测被清除；
    4. 本工位有正在执行的测试 → 提示等待；工位被暂停的单步调试占着时同样不能开始（提示里说明是谁占的，
       但不把它当作活动运行交给执行台恢复——调试运行不属于执行台）；
    5. 流程要用的串口/设备正被老化通道、手动控制占用 → 提示先停止。
    开关关闭时第 2、3 条不拦截：任何 SN 都可以用任意流程反复测试，不管之前是 PASS 还是 FAIL。
    """
    user = request.state.user
    if user["role"] != "admin" and "production" not in user["features"]:
        # 只有“流程编排”权限的账号不能借预检/开始接口跑正式测试（调试另需流程编排权限）
        raise HTTPException(403, "扫码测试需要生产测试功能权限")
    sn = _validate_sn(payload.sn)
    script = _get_script(payload.script_id)
    station = _effective_station(payload.station)
    bound_station = (script["station_code"] or "").strip()
    if bound_station and bound_station != station:
        _record_scan(sn, script, station, user, "station_mismatch")
        return {
            "sn": sn, "product_model": script["product_model"], "can_start": False,
            "report": None, "active_run_id": None, "attempt": 0, "max_attempts": 0,
            "message": f"该流程绑定工站 {bound_station}，与所选测试工站 {station} 不一致，禁止执行",
        }
    now = utc_now()
    # SN 与产品型号的绑定只写一次：已存在的 SN 不因扫码被改绑，绑定不一致直接拒绝——
    # 被拒绝的操作不该留下副作用，否则追溯链里产品型号会被悄悄换掉
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?) "
            "ON CONFLICT(sn) DO NOTHING",
            (sn, script["product_model"], now),
        )
        # 并发首扫由库中实际胜出的绑定决定，不能让两个不同型号同时预检通过。
        existing = connection.execute("SELECT product_model FROM products WHERE sn = ?", (sn,)).fetchone()
    binding_conflict = (
        existing is not None
        and bool(existing["product_model"])
        and existing["product_model"] != script["product_model"]
    )
    # 合格 / 复测限制按「SN + 流程」判定；开关关闭时这两条不拦截，次数照常统计给执行台显示
    guard = _repeat_test_guard()
    passed = database.one(_PASSED_SQL, (sn, script["id"])) if guard else None
    # 最新一份报告仅用于前端展示“查看已有报告”，不再作为能否复测的依据；
    # 和上面两条一样只看本流程的：判定按「SN + 流程」，链接指到别的流程的报告会让人以为本流程测过
    latest_report = database.one(
        "SELECT id, report_no, status FROM reports WHERE sn = ? AND script_id = ? AND deleted_at IS NULL "
        "AND COALESCE(report_kind, 'FULL') != 'PARTIAL' ORDER BY finished_at DESC, rowid DESC LIMIT 1",
        (sn, script["id"]),
    )
    active = database.one(
        "SELECT id, sn FROM test_runs WHERE status = 'RUNNING' AND station = ? AND debug = 0",
        (station,),
    )
    # 同一工位最多一条 RUNNING（数据库唯一索引保证），所以“活动运行”和“暂停中的调试”至多有一个非空
    debug_active = database.one(
        "SELECT sn FROM test_runs WHERE status = 'RUNNING' AND station = ? AND debug = 1",
        (station,),
    )
    # 同一 SN 不允许同时在两个工位测：多工位并行后各工位互不阻塞，SN 级别要单独挡
    sn_running = database.one(
        "SELECT station FROM test_runs WHERE status = 'RUNNING' AND sn = ? AND station != ?", (sn, station)
    )
    attempts = database.one(_ATTEMPTS_SQL, (sn, script["id"]))["count"]
    # 限制关闭时上限不生效：max_attempts 回 0（执行台据此不显示“第 x/y 次”）
    max_attempts = 1 + _effective_max_retests(script) if guard else 0
    conflict = _flow_resource_conflict(json.loads(script["definition_json"]))
    # 多工位并行上限：全部工位的 RUNNING 总数达到工位策略上限时不能再开新测试
    max_parallel = _effective_max_parallel()
    running_count = database.one("SELECT COUNT(*) AS count FROM test_runs WHERE status = 'RUNNING'")["count"]
    at_parallel_cap = running_count >= max_parallel
    result = {
        "sn": sn,
        "product_model": script["product_model"],
        "can_start": (
            passed is None and (not guard or attempts < max_attempts) and active is None and debug_active is None
            and sn_running is None and not binding_conflict and not conflict and not at_parallel_cap
        ),
        "report": dict(latest_report) if latest_report else None,
        "active_run_id": active["id"] if active else None,
        "attempt": attempts + 1,
        "max_attempts": max_attempts,
        "message": "SN 校验通过，可以开始测试",
    }
    # 拦截原因（留痕用）：哪一条规则挡住的，就记哪一条
    reason = "ok"
    if binding_conflict:
        reason = "binding"
        result["message"] = (
            f"该 SN 已绑定产品型号 {existing['product_model']}，与当前流程的产品 {script['product_model']} 不一致："
            "请改用对应产品的流程测试（绑定不会因扫码被改写，需要改绑请联系管理员）"
        )
    elif passed is not None:
        reason = "passed"
        result["message"] = "该 SN 在本流程已测试合格，禁止重复测试"
    elif guard and attempts >= max_attempts:
        reason = "max_attempts"
        result["message"] = f"该 SN 在本流程复测次数已用完（已测 {attempts}/{max_attempts} 次），禁止重复测试"
    elif active:
        reason = "busy"
        result["message"] = f"工位正在测试 {active['sn']}，请等待完成"
    elif debug_active:
        reason = "debug_busy"
        result["message"] = (
            f"工位被暂停的单步调试占着（{debug_active['sn']}），正式测试无法开始："
            "请等调试结束，或请有流程编排权限的同事到流程编排页中止它"
        )
    elif sn_running is not None:
        reason = "sn_busy"
        result["message"] = f"该 SN 正在其他工位（{sn_running['station']}）测试中，等它结束再测"
    elif conflict:
        reason = "resource"
        result["message"] = f"暂时不能开始测试：{conflict}"
    elif at_parallel_cap:
        reason = "parallel"
        result["message"] = (
            f"已达最大并行测试数（{running_count}/{max_parallel}）：等一台测完再开始，"
            "或让管理员在系统设置→工位策略里调高上限"
        )
    elif attempts > 0 and not guard:
        result["message"] = f"合格与复测限制已关闭：该 SN 在本流程已测过 {attempts} 次，可以继续测试"
    elif attempts > 0:
        result["message"] = f"该 SN 在本流程上次测试失败，允许复测（第 {attempts + 1}/{max_attempts} 次）"
    if hub_sn_guard.hub_guard_active(database):
        hub_state, hub_res = hub_sn_guard.remote_check(
            database,
            sn=sn,
            flow_uid=str(script["uid"] or ""),
            product_model=str(script["product_model"] or ""),
            repeat_guard=guard,
            max_attempts=max_attempts,
        )
        if hub_state == "hub" and hub_res is not None:
            if guard:
                result["attempt"] = int(hub_res.get("attempts") or 0) + 1
            if not hub_res.get("allowed"):
                result["can_start"] = False
                local_busy = active is not None or debug_active is not None or conflict or at_parallel_cap
                if not local_busy:
                    reason = str(hub_res.get("reason") or "sn_busy")
                    result["message"] = str(hub_res.get("message") or "该 SN 未通过 Hub 已测校验")
            else:
                local_ok = (
                    passed is None and (not guard or attempts < max_attempts)
                    and active is None and debug_active is None and sn_running is None
                    and not binding_conflict and not conflict and not at_parallel_cap
                )
                result["can_start"] = bool(local_ok)
                if local_ok:
                    reason = "ok"
                    result["message"] = "SN 校验通过（已测记录已由 Hub 统一核验），可以开始测试"
        elif hub_state == "offline":
            policy = hub_sn_guard.offline_policy(database)
            if policy == "forbid":
                result["can_start"] = False
                reason = "hub_offline"
                result["message"] = "未连接到 Hub：当前终端 SN 策略要求连接 Hub 后才能测试（已测 SN 由 Hub 统一管理）"
            elif policy == "allow":
                local_hw_ok = (
                    active is None and debug_active is None and sn_running is None
                    and not binding_conflict and not conflict and not at_parallel_cap
                )
                result["can_start"] = bool(local_hw_ok)
                if local_hw_ok:
                    reason = "ok"
                    result["message"] = "未连接 Hub：按终端策略放行（SN 已测不作拦截），联网后记录自动补传 Hub"
    _record_scan(sn, script, station, user, reason)
    return result


@app.post("/api/test-runs", status_code=201)
def start_test(payload: StartPayload, request: Request) -> dict[str, Any]:
    """开始测试：在事务内复检所有限制后创建 RUNNING 运行并提交后台执行器。

    执行工站取执行台选中的测试工站（缺省回退终端工站）；流程绑定工站与所选
    工站不一致返回 409。操作员取登录用户名，忽略客户端伪造的 operator 字段。
    """
    sn = _validate_sn(payload.sn)
    script = _get_script(payload.script_id)
    station = _effective_station(payload.station)
    operator = request.state.user["username"]
    definition = json.loads(script["definition_json"])
    # 单步调试可跑调试副本：定义与快照都换成副本内容（副本基于哪一版记在 test_runs.script_version 里，
    # 生产脚本与全厂下发不受影响；md5sum/资源占用等守卫照常生效）
    if payload.copy_id:
        copy_row = database.one(
            "SELECT * FROM script_debug_copies WHERE id = ? AND flow_uid = ?",
            (payload.copy_id, script["uid"] or ""),
        )
        if copy_row is None:
            raise HTTPException(404, "调试副本不存在（可能已被删除或属于别的流程）")
        definition = json.loads(copy_row["definition_json"])
    debug_breakpoints: list[str] | None = None
    debug_mode = "breakpoint"
    debug_target: str | None = None
    debug_step_unit = "item"
    debug_action_breakpoints: list[str] = []
    if payload.debug is not None:
        # 单步调试：需流程编排功能。v1 步骤式与 v2 控制流都支持；调试运行不生成报告、不计复测次数。
        # 执行范围：breakpoint 从头开始按断点暂停；only 只执行 target；from 从 target 开始往后跑。
        if "scripts" not in request.state.user["features"]:
            raise HTTPException(403, "单步调试需要流程编排功能权限")
        debug_mode = str(payload.debug.get("mode") or "breakpoint")
        if debug_mode not in {"breakpoint", "only", "from"}:
            raise HTTPException(422, "debug.mode 只能是 breakpoint / only / from")
        if debug_mode in {"only", "from"}:
            raw_target = payload.debug.get("target")
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise HTTPException(422, "只执行/从选中步骤执行时必须指定 debug.target（测试节点 ID）")
            debug_target = raw_target.strip()
            if not _debug_target_exists(definition, debug_target):
                raise HTTPException(422, f"调试目标测试项 {debug_target} 不在流程里")
        raw_breakpoints = payload.debug.get("breakpoints", [])
        if not isinstance(raw_breakpoints, list):
            raise HTTPException(422, "debug.breakpoints 必须是节点 ID 列表")
        debug_breakpoints = [str(item) for item in raw_breakpoints]
        # 单步粒度：item 按测试项（默认）；action 按动作——only/from 直接执行模式以此启动才有暂停点
        debug_step_unit = str(payload.debug.get("step_unit") or "item")
        if debug_step_unit not in {"item", "action"}:
            raise HTTPException(422, "debug.step_unit 只能是 item（按测试项）/ action（按动作）")
        raw_action_breakpoints = payload.debug.get("action_breakpoints", [])
        if raw_action_breakpoints and debug_mode != "breakpoint":
            raise HTTPException(422, "动作断点只在断点单步模式（debug.mode = breakpoint）下可用")
        debug_action_breakpoints = _debug_action_breakpoints(definition, raw_action_breakpoints)
    elif request.state.user["role"] != "admin" and "production" not in request.state.user["features"]:
        # “流程编排”权限不含正式测试：只分配了流程编排的账号不能消耗 SN、生成正式报告、占工位
        raise HTTPException(403, "正式测试需要生产测试功能权限")
    script_station = (script["station_code"] or "").strip()
    if debug_breakpoints is not None and not (payload.station or "").strip() and script_station:
        # 调试未显式选择工站时跟随流程绑定工站，避免与终端默认工站不一致被误拦
        station = script_station
    if script_station and script_station != station:
        raise HTTPException(409, f"该流程绑定工站 {script_station}，与所选测试工站 {station} 不一致，禁止执行")
    run_id = new_id("run")
    started_at = utc_now()
    # 先查本次运行要用的串口/设备：被老化通道、别的测试或手动控制占着就直接说明是谁，不白跑一次失败的测试
    owner = f"run:{run_id}"
    debug_run = debug_breakpoints is not None
    claimed_on_hub = False
    skip_local_repeat_guard = False
    if not debug_run and hub_sn_guard.hub_guard_active(database):
        max_attempts_for_hub = 1 + _effective_max_retests(script)
        guard_for_hub = _repeat_test_guard()
        hub_state, hub_res = hub_sn_guard.remote_claim(
            database,
            sn=sn,
            flow_uid=str(script["uid"] or ""),
            product_model=str(script["product_model"] or ""),
            run_id=run_id,
            operator=operator,
            station_code=station,
            repeat_guard=guard_for_hub,
            max_attempts=max_attempts_for_hub,
        )
        if hub_state == "hub" and hub_res is not None:
            if not hub_res.get("allowed"):
                raise HTTPException(409, str(hub_res.get("message") or "该 SN 未通过 Hub 已测校验，禁止开测"))
            claimed_on_hub = True
        elif hub_state == "offline":
            policy = hub_sn_guard.offline_policy(database)
            if policy == "forbid":
                raise HTTPException(409, "未连接到 Hub：当前终端 SN 策略要求连接 Hub 后才能开始测试（已测 SN 由 Hub 统一管理）")
            if policy == "allow":
                skip_local_repeat_guard = True
    conflict = _flow_resource_conflict(definition) or RESOURCES.bind(
        owner, f"{'单步调试' if debug_run else '生产测试'}（SN {sn}）", _flow_resource_keys(definition)
    )
    if conflict:
        if claimed_on_hub:
            hub_sn_guard.remote_release(database, run_id=run_id)
        raise HTTPException(409, f"无法开始测试：{conflict}")
    try:
        with database.transaction() as connection:
            # 与扫码预检相同的规则在事务内复检，防止并发请求绕过限制：
            # 1) 本流程已有 PASS 报告禁止再测；2) 本流程的正式报告数达到上限禁止再测（按「SN + 流程」，
            #    MES 配置的 repeat_test_guard 开关关闭时这两条不拦截）；
            # 3) 同工位已有 RUNNING 禁止再测；4) 全部工位 RUNNING 总数达到并行上限禁止再测；
            # 5) 已有调试运行在进行时禁止再开调试。
            # 调试运行跳过前两条限制（开发联调不消耗复测次数），其余限制仍然生效。
            if not debug_run and not skip_local_repeat_guard and _repeat_test_guard():
                if connection.execute(_PASSED_SQL, (sn, script["id"])).fetchone():
                    raise HTTPException(409, "该 SN 在本流程已测试合格，禁止重复测试")
                max_attempts = 1 + _effective_max_retests(script)
                attempts = connection.execute(_ATTEMPTS_SQL, (sn, script["id"])).fetchone()["count"]
                if attempts >= max_attempts:
                    raise HTTPException(
                        409, f"该 SN 在本流程复测次数已用完（已测 {attempts}/{max_attempts} 次），禁止重复测试"
                    )
            blocking = connection.execute(
                "SELECT sn, debug FROM test_runs WHERE station = ? AND status = 'RUNNING'", (station,)
            ).fetchone()
            if blocking is not None:
                if blocking["debug"]:
                    # 调试运行暂停多久由调试的人决定：说清楚是谁占着、去哪里解除，别让人对着“正在执行”干等
                    raise HTTPException(
                        409,
                        f"当前工位有单步调试尚未结束（{blocking['sn']}），请先到流程编排的单步调试里继续运行或中止",
                    )
                raise HTTPException(409, "当前工位有测试正在执行")
            # 多工位并行后不同工位的运行真正同时在跑：同一 SN 不允许两台工位同时测，
            # 否则同一台产品会同时出现在两份报告里（全局串行时代这条被隐式挡住）
            sn_running = connection.execute(
                "SELECT station FROM test_runs WHERE status = 'RUNNING' AND sn = ? AND station != ?", (sn, station)
            ).fetchone()
            if sn_running is not None:
                raise HTTPException(409, f"该 SN 正在其他工位（{sn_running['station']}）测试中，等它结束再测")
            # 多工位并行：执行器为每次运行起独立线程，这里限制全部工位 RUNNING 总数
            # （含调试运行，它们同样占线程和硬件）。检查与下面的 INSERT 同事务，并发提交不会挤破上限。
            max_parallel = _effective_max_parallel()
            running_count = connection.execute(
                "SELECT COUNT(*) AS count FROM test_runs WHERE status = 'RUNNING'"
            ).fetchone()["count"]
            if running_count >= max_parallel:
                raise HTTPException(
                    409,
                    f"已达最大并行测试数（{running_count}/{max_parallel}），等一台测完再开始，"
                    "或让管理员在系统设置→工位策略里调高上限",
                )
            if debug_run:
                # 调试运行全局只允许一个：调试状态接口按单个运行设计，且暂停时长不可控，
                # 并行的多个调试互相不知道对方停在哪里，排查起来混乱
                other_debug = connection.execute(
                    "SELECT sn FROM test_runs WHERE status = 'RUNNING' AND debug = 1 AND id != ? LIMIT 1", (run_id,)
                ).fetchone()
                if other_debug is not None:
                    raise HTTPException(409, f"已有调试运行在进行（{other_debug['sn']}），请先结束它再开始新的调试")
            existing_product = connection.execute(
                "SELECT product_model FROM products WHERE sn = ?", (sn,)
            ).fetchone()
            if existing_product is None:
                if not debug_run:
                    raise HTTPException(422, "请先扫描并绑定 SN，再开始测试")
                connection.execute(
                    "INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
                    (sn, script["product_model"], started_at),
                )
            elif not existing_product["product_model"]:
                # 旧数据里绑定是空的：这里算首次绑定，不是改绑
                connection.execute(
                    "UPDATE products SET product_model = ? WHERE sn = ?",
                    (script["product_model"], sn),
                )
            elif existing_product["product_model"] != script["product_model"]:
                # 绑定不可改写：用另一个产品的流程测同一台 SN 直接拒绝（与扫码预检同一规则）
                raise HTTPException(
                    409,
                    f"该 SN 已绑定产品型号 {existing_product['product_model']}，与当前流程的产品 "
                    f"{script['product_model']} 不一致，禁止执行",
                )
            connection.execute(
                "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
                "station, operator, status, debug, ask_on_fail, started_at, chain_root_run_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?)",
                (
                    run_id,
                    sn,
                    script["product_model"],
                    script["id"],
                    script["version"],
                    # 调试副本：快照写副本内容（执行器从快照取定义），生产脚本不动
                    json.dumps(definition, ensure_ascii=False) if payload.copy_id else script["definition_json"],
                    station,
                    operator,
                    1 if debug_run else 0,
                    1 if (payload.ask_on_fail and not debug_run) else 0,
                    started_at,
                    run_id,
                ),
            )
            if definition.get("schema_version", 1) == 1:
                for sequence, step in enumerate(definition["steps"]):
                    # 屏蔽项在创建时就标 skipped=1：执行器跳过它之前如果运行异常中断，
                    # 收尾阶段不会把它当成“未执行/失败”（报告里始终是 SKIP）
                    disabled = bool(step.get("disabled"))
                    connection.execute(
                        "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, "
                        "status, skipped, message, finished_at) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)",
                        (
                            run_id, step["id"], step["id"], step["id"], step["name"], sequence,
                            1 if disabled else 0,
                            "已屏蔽（流程设置）" if disabled else None,
                            utc_now() if disabled else None,
                        ),
                    )
    except sqlite3.IntegrityError as exc:
        if claimed_on_hub:
            hub_sn_guard.remote_release(database, run_id=run_id)
        RESOURCES.release(owner)
        raise HTTPException(409, "SN 或工位状态冲突，请刷新后重试") from exc
    except Exception:
        if claimed_on_hub:
            hub_sn_guard.remote_release(database, run_id=run_id)
        RESOURCES.release(owner)
        raise
    try:
        if debug_breakpoints is not None:
            # 先注册调试会话再提交执行，起步即可暂停。
            executor.start_debug(
                run_id, debug_breakpoints, debug_mode, debug_target,
                step_unit=debug_step_unit, action_breakpoints=debug_action_breakpoints,
            )
        executor.submit(run_id)
    except Exception as exc:
        # RUNNING 已提交，但没有线程会执行收尾。按中断留痕，不生成报告或扣复测次数。
        log_exception()
        message = "测试任务未能启动，请检查服务状态后重新扫码"
        try:
            with database.transaction() as connection:
                finished = utc_now()
                connection.execute(
                    "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                    "WHERE run_id = ? AND status = 'PENDING' AND skipped = 0", (message, finished, run_id),
                )
                connection.execute(
                    "UPDATE test_runs SET status = 'FAIL', error = ?, finished_at = ? "
                    "WHERE id = ? AND status = 'RUNNING'", (message, finished, run_id),
                )
        finally:
            executor.discard_unstarted(run_id)
            RESOURCES.release(owner)
            if claimed_on_hub:
                hub_sn_guard.remote_release(database, run_id=run_id)
        raise HTTPException(503, message) from exc
    return _run(run_id, debug_actions=debug_run)


def _require_partial_permission(request: Request) -> None:
    user = request.state.user
    if user["role"] != "admin" and "production" not in user["features"]:
        raise HTTPException(403, "局部补测需要生产测试功能权限")


def _partial_root_row(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    anchor = connection.execute("SELECT * FROM test_runs WHERE id = ?", (run_id,)).fetchone()
    if anchor is None:
        raise HTTPException(404, "测试运行记录不存在")
    root_id = anchor["chain_root_run_id"] or anchor["id"]
    root = connection.execute("SELECT * FROM test_runs WHERE id = ?", (root_id,)).fetchone()
    if root is None:
        raise HTTPException(404, "链根测试运行不存在")
    return root


def _validate_partial_chain_state(connection: sqlite3.Connection, root_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
    root = connection.execute("SELECT * FROM test_runs WHERE id = ?", (root_id,)).fetchone()
    if root is None:
        raise HTTPException(404, "链根测试运行不存在")
    if root["debug"]:
        raise HTTPException(422, "调试运行不能发起正式局部补测")
    chain = build_chain_info(connection, root_id)
    assert chain is not None
    if root["chain_closed_at"] or (chain["effective_status"] == "PASS" and chain["partial_count"] > 0):
        raise HTTPException(409, "该补测链已闭环，如需重测请走整机复测")
    if root["status"] == "PASS" and chain["partial_count"] == 0:
        raise HTTPException(422, "根运行已测试合格且未形成补测链，请使用整机复测")
    return root, chain


def _check_partial_plan_scope(plan: dict[str, Any]) -> None:
    if not plan["resolved_item_ids"]:
        raise HTTPException(422, "局部补测范围为空，请选择有效的测试项")
    if plan["missing_variables"]:
        names = "、".join(item["variable"] for item in plan["missing_variables"])
        raise HTTPException(422, f"存在未解决的前序变量依赖：{names}，请补齐前置测试或继承变量")
    blocking = [
        item["message"] for item in plan["hardware_checks"]
        if item.get("blocking") and item.get("ok") is False
    ]
    if blocking:
        raise HTTPException(409, "硬件只读预检未通过：" + "；".join(blocking))


def _compute_partial_plan(
    connection: sqlite3.Connection,
    root: sqlite3.Row,
    payload: PartialRetestPayload,
    hardware_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    definition = json.loads(root["script_snapshot_json"])
    try:
        plan = build_partial_plan(
            connection,
            root["id"],
            payload.model_dump(),
            resource_conflict="" if hardware_checks is not None else _flow_resource_conflict(definition),
            hardware_checks=hardware_checks,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return plan


@app.post("/api/test-runs/{run_id}/partial-plan")
def partial_retest_plan(run_id: str, payload: PartialRetestPayload, request: Request) -> dict[str, Any]:
    """计算局部补测范围、前置依赖、变量继承与设备只读预检（不改任何运行状态）。"""
    _require_partial_permission(request)
    with database.session() as connection:
        root = _partial_root_row(connection, run_id)
        plan = _compute_partial_plan(connection, root, payload)
    return {key: value for key, value in plan.items() if not key.startswith("_")}


@app.post("/api/test-runs/{run_id}/partial", status_code=201)
def start_partial_retest(run_id: str, payload: PartialRetestPayload, request: Request) -> dict[str, Any]:
    """启动正式局部补测：以根运行快照执行服务端重新解析的范围。"""
    _require_partial_permission(request)
    with database.session() as connection:
        initial_root = _partial_root_row(connection, run_id)
        _validate_partial_chain_state(connection, initial_root["id"])
        if not payload.confirm_hardware:
            raise HTTPException(422, "请先确认补测设备状态并勾选 confirm_hardware")
        plan = _compute_partial_plan(connection, initial_root, payload)
        _check_partial_plan_scope(plan)

    root_id = initial_root["id"]
    definition = json.loads(initial_root["script_snapshot_json"])
    new_run_id = new_id("run")
    owner = f"run:{new_run_id}"
    conflict = _flow_resource_conflict(definition) or RESOURCES.bind(
        owner,
        f"局部补测（SN {initial_root['sn']}）",
        _flow_resource_keys(definition),
    )
    if conflict:
        RESOURCES.release(owner)
        raise HTTPException(409, f"无法开始局部补测：{conflict}")

    try:
        with database.transaction() as connection:
            root, chain = _validate_partial_chain_state(connection, root_id)
            chain_running = connection.execute(
                "SELECT id FROM test_runs WHERE (chain_root_run_id = ? OR id = ?) AND status = 'RUNNING' LIMIT 1",
                (root_id, root_id),
            ).fetchone()
            if chain_running is not None:
                raise HTTPException(409, "补测链内有正在执行的运行，请等待完成后再试")
            limit = int(database.setting("partial_retest_limit", 10) or 0)
            partial_count = connection.execute(
                "SELECT COUNT(*) AS count FROM test_runs WHERE (chain_root_run_id = ? OR id = ?) AND run_kind = 'PARTIAL'",
                (root_id, root_id),
            ).fetchone()["count"]
            if limit >= 0 and partial_count >= limit:
                raise HTTPException(409, f"该补测链局部补测次数已达上限（{partial_count}/{limit}）")

            fresh_plan = _compute_partial_plan(connection, root, payload, plan["hardware_checks"])
            _check_partial_plan_scope(fresh_plan)
            station = root["station"]
            sn = root["sn"]
            blocking = connection.execute(
                "SELECT debug FROM test_runs WHERE station = ? AND status = 'RUNNING' LIMIT 1", (station,),
            ).fetchone()
            if blocking is not None:
                raise HTTPException(409, "当前工位有测试或调试正在执行")
            sn_running = connection.execute(
                "SELECT station FROM test_runs WHERE status = 'RUNNING' AND sn = ? AND station != ?",
                (sn, station),
            ).fetchone()
            if sn_running is not None:
                raise HTTPException(409, f"该 SN 正在其他工位（{sn_running['station']}）测试中")
            max_parallel = _effective_max_parallel()
            running_count = connection.execute(
                "SELECT COUNT(*) AS count FROM test_runs WHERE status = 'RUNNING'"
            ).fetchone()["count"]
            if running_count >= max_parallel:
                raise HTTPException(409, f"已达最大并行测试数（{running_count}/{max_parallel}）")
            existing_product = connection.execute(
                "SELECT product_model FROM products WHERE sn = ?", (sn,),
            ).fetchone()
            started_at = utc_now()
            if existing_product is None:
                connection.execute(
                    "INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
                    (sn, root["product_model"], started_at),
                )
            elif existing_product["product_model"] and existing_product["product_model"] != root["product_model"]:
                raise HTTPException(409, "该 SN 已绑定其它产品型号，与根运行不一致")
            elif not existing_product["product_model"]:
                connection.execute(
                    "UPDATE products SET product_model = ? WHERE sn = ?", (root["product_model"], sn),
                )

            next_seq_row = connection.execute(
                "SELECT COALESCE(MAX(chain_seq), 1) + 1 AS next_seq FROM test_runs WHERE chain_root_run_id = ? OR id = ?",
                (root_id, root_id),
            ).fetchone()
            next_seq = int(next_seq_row["next_seq"] or 2)
            scope = {
                "mode": fresh_plan["mode"],
                "target_item_id": fresh_plan["target_item_id"],
                "target_node_id": fresh_plan["target_node_id"],
                "item_ids": list(payload.item_ids),
                "resolved_item_ids": fresh_plan["resolved_item_ids"],
                "resolved_node_ids": fresh_plan["resolved_node_ids"],
                "prerequisite_item_ids": fresh_plan["prerequisite_item_ids"],
                "inherited_context": fresh_plan["_inherited_context"],
                "inherited_variables": fresh_plan["inherited_variables"],
                "inherit_sources": fresh_plan["_inherit_sources"],
                "reason": payload.reason,
                "confirmed_checks": fresh_plan["hardware_checks"],
            }
            scope_text = json_dumps(scope)
            connection.execute(
                "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
                "station, operator, status, debug, ask_on_fail, started_at, run_kind, chain_root_run_id, chain_seq, scope_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', 0, 0, ?, 'PARTIAL', ?, ?, ?)",
                (
                    new_run_id, sn, root["product_model"], root["script_id"], root["script_version"],
                    root["script_snapshot_json"], station, request.state.user["username"], started_at,
                    root_id, next_seq, scope_text,
                ),
            )
            if definition.get("schema_version", 1) == 1:
                resolved_ids = set(fresh_plan["resolved_item_ids"])
                for sequence, step in enumerate(definition.get("steps") or []):
                    if step.get("disabled") or step["id"] not in resolved_ids:
                        continue
                    connection.execute(
                        "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, status) "
                        "VALUES (?, ?, ?, ?, ?, ?, 'PENDING')",
                        (new_run_id, step["id"], step["id"], step["id"], step["name"], sequence),
                    )
    except sqlite3.IntegrityError as exc:
        RESOURCES.release(owner)
        raise HTTPException(409, "补测链或工位状态冲突，请刷新后重试") from exc
    except Exception:
        RESOURCES.release(owner)
        raise

    try:
        executor.submit(new_run_id)
    except Exception as exc:
        log_exception()
        message = "局部补测任务未能启动，请稍后重试"
        try:
            with database.transaction() as connection:
                finished = utc_now()
                connection.execute(
                    "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                    "WHERE run_id = ? AND status = 'PENDING' AND skipped = 0",
                    (message, finished, new_run_id),
                )
                connection.execute(
                    "UPDATE test_runs SET status = 'FAIL', error = ?, finished_at = ? "
                    "WHERE id = ? AND status = 'RUNNING'",
                    (message, finished, new_run_id),
                )
        finally:
            executor.discard_unstarted(new_run_id)
            RESOURCES.release(owner)
        raise HTTPException(503, message) from exc
    return _run(new_run_id)


@app.get("/api/test-runs/{run_id}/chain")
def get_test_run_chain(run_id: str, request: Request) -> dict[str, Any]:
    """查询补测链完整有效结果；路径参数可传链内任意 run id。"""
    _require_partial_permission(request)
    with database.session() as connection:
        root = _partial_root_row(connection, run_id)
        chain = build_chain_info(connection, root["id"])
    if chain is None:
        raise HTTPException(404, "补测链不存在")
    return chain


@app.get("/api/test-runs/active")
def active_runs() -> list[dict[str, Any]]:
    """全部活动正式运行（多工位可并行，执行台按自己选中的工位取用）；调试运行不在执行台恢复。

    上限 50 条只是防御：正常运行数受工位数和工位策略的并行上限约束，远到不了这个数。
    """
    rows = database.all(
        "SELECT id FROM test_runs WHERE status = 'RUNNING' AND debug = 0 ORDER BY started_at DESC LIMIT 50"
    )
    return [_run(row["id"]) for row in rows]


# 必须注册在 /api/test-runs/{run_id} 前面：否则 "debug-active" 会被当成运行 ID 去查
@app.get("/api/test-runs/debug-active")
def active_debug_run() -> dict[str, Any] | None:
    """未结束的调试运行（流程编排页刷新后找回调试窗口用）；无则返回 null。

    调试运行暂停多久由调试的人决定，期间一直占着工位：页面刷新、切换页面后调试窗口里的运行 ID 就没了，
    没有这个接口就只剩重启服务一条路。权限在 _FEATURE_RULES 里限定为流程编排功能。
    """
    row = database.one(
        "SELECT id FROM test_runs WHERE status = 'RUNNING' AND debug = 1 ORDER BY started_at DESC LIMIT 1"
    )
    return _run(row["id"], debug_actions=True) if row else None


@app.get("/api/test-runs/{run_id}")
def get_run(run_id: str, request: Request) -> dict[str, Any]:
    """运行详情（状态 + 逐项结果 + 控制流 + 烧录记录），前端执行中每 450ms 轮询一次。

    调试运行的动作列表（流程定义内容）只带给有流程编排权限的调用方。
    """
    return _run(run_id, debug_actions="scripts" in request.state.user["features"])


class DebugCommandPayload(BaseModel):
    """单步调试指令请求体：continue 继续 / step 执行下一测试项 / step_action 执行下一动作 / stop 中止。"""
    command: str = Field(pattern="^(continue|step|step_action|stop)$")


@app.post("/api/test-runs/{run_id}/debug")
def control_debug_run(run_id: str, payload: DebugCommandPayload, request: Request) -> dict[str, Any]:
    """单步调试控制：continue 继续到下一断点 / step 执行下一测试项 / step_action 执行下一动作 / stop 中止调试。

    需要流程编排功能：只有生产测试权限的操作工不能控制别人正在进行的调试会话。
    step / step_action 只在暂停中受理；stop 运行中随时受理（立即生效，不等当前测试项跑完）。
    不受理的场景：不是调试运行、运行已结束、已中止过或命令交接中。
    """
    if "scripts" not in request.state.user["features"]:
        raise HTTPException(403, "单步调试需要流程编排功能权限")
    if not executor.debug_command(run_id, payload.command):
        raise HTTPException(409, "该调试运行当前不受理命令（已结束、已中止或命令交接中）")
    return _run(run_id, debug_actions=True)


@app.post("/api/test-runs/{run_id}/stop")
def stop_test_run(run_id: str) -> dict[str, Any]:
    """操作员手动停止一次执行中的测试（生产执行台「停止测试」按钮）。

    与人工弹窗上的「终止测试」同一套终止机制：置粘性终止标记并唤醒待处理弹窗，立即打断在途
    设备通讯并下发设备 abort 停机，执行完当前测试项 cleanup_actions 后按“人为终止”落库（FAIL + 报告）。
    权限沿用 /api/test-runs 通配规则（生产测试或流程编排功能即可）：谁在盯这台测试，谁就该能停。
    """
    row = database.one("SELECT status, debug FROM test_runs WHERE id = ?", (run_id,))
    if row is None:
        raise HTTPException(404, "测试运行记录不存在")
    if row["debug"]:
        # 调试运行有自己的中止入口：暂停中直接置终止标记不会生效（等的是命令事件），误导操作员
        raise HTTPException(409, "单步调试请在流程编排页里中止")
    if row["status"] != "RUNNING" or not executor.terminate_run(run_id):
        raise HTTPException(409, "该测试已结束，无需停止")
    return _run(run_id)


class InteractionPayload(BaseModel):
    """人工交互受理请求体：confirm 确认继续 / input 提交输入值 / camera_view 看完摄像头画面确认 /
    retry 重新测试此测试项（当前尝试按失败收场并从头重跑）/ abort 终止测试 /
    retry_ask 失败重测弹窗里选择重测 / skip 不重测按失败策略 / continue 本项失败后继续后续测试。"""

    interaction_id: str = Field(min_length=1, max_length=128)
    action: str = Field(pattern="^(confirm|input|camera_view|manual_jog|abort|retry|skip|retry_ask|continue)$")
    # input 时为员工输入的数值（整数保持整数：填 5 下发就是 5，不是 5.0）；input_mode=text 时为文本字符串
    # （编号类可含字母）；严格类型避免把数字模式下的文本 "12.5" 偷偷转成数值，confirm/abort 不带。
    value: StrictInt | StrictFloat | StrictStr | None = None


@app.post("/api/test-runs/{run_id}/interaction")
def respond_interaction(run_id: str, payload: InteractionPayload) -> dict[str, Any]:
    """受理员工在人工确认/输入弹窗上的操作：confirm 确认继续 / input 提交数值 / retry 重测此项 /
    skip 不重测按失败策略 / continue 失败后继续后续测试 / abort 终止测试。

    权限沿用 /api/test-runs 通配规则（生产测试或流程编排功能即可）：弹窗等谁，谁就该能确认。
    运行不存在返回 404；交互不存在/已处理/命令尚未执行返回 409，输入值越界返回 422（前端拦截后可改了重提）。
    """
    if database.one("SELECT 1 FROM test_runs WHERE id = ?", (run_id,)) is None:
        raise HTTPException(404, "测试运行记录不存在")
    result, detail = executor.interaction_response(run_id, payload.interaction_id, payload.action, payload.value)
    if result in {"gone", "busy"}:
        raise HTTPException(409, detail)
    if result == "invalid":
        raise HTTPException(422, detail)
    return _run(run_id)


class JogCommandPayload(BaseModel):
    """通用手动点动弹窗（manual_jog 交互）内的指令：status 状态 / move 点动 / unlock 解锁 / home 回零 / reset_mcu 重启 MCU / resume 恢复 / hold 暂停 / grating_clear 光栅清零。"""

    interaction_id: str = Field(min_length=1, max_length=128)
    command: str = Field(pattern="^(status|move|unlock|home|reset_mcu|resume|hold|grating_clear)$")
    params: dict[str, Any] = Field(default_factory=dict)


@app.post("/api/test-runs/{run_id}/jog")
def run_manual_jog(run_id: str, payload: JogCommandPayload) -> dict[str, Any]:
    """手动点动弹窗内的点动/状态/解锁/回零/恢复/暂停指令：通过本次运行自己的设备连接下发。

    权限与 /interaction 相同（/api/test-runs 通配规则：生产测试或流程编排）；弹窗关闭后不可再下发。
    """
    from .protocols import ProtocolError

    if database.one("SELECT 1 FROM test_runs WHERE id = ?", (run_id,)) is None:
        raise HTTPException(404, "测试运行记录不存在")
    try:
        result = executor.manual_jog(run_id, payload.interaction_id, payload.command, payload.params)
    except ProtocolError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "status": result}


class CameraInspectFramePayload(BaseModel):
    """实时画面弹窗当前帧算法建议请求体：直接传弹窗已拉到的 JPEG/PNG base64，不另连摄像头 WebSocket。"""

    profile: str | dict[str, Any]
    image_base64: str = Field(min_length=1, max_length=16_000_000)
    overrides: dict[str, Any] | None = None


@app.post("/api/camera-inspect-frame")
def inspect_camera_frame(payload: CameraInspectFramePayload) -> dict[str, Any]:
    """对实时画面弹窗上传的当前帧跑算法 profile，返回「算法建议判定结果与依据」（只作参考，不改测试判定）。

    权限沿用 /api/test-runs（生产测试或流程编排均可调用）：员工在生产执行台看画面时弹窗自动调用。
    图片过大、base64 或图片字节不合法、profile 不存在或判据配置错误一律返回 422，前端弹窗在建议区显示原因。
    """
    import base64
    import binascii

    from .camera_inspect import build_advice, inspect_image

    if len(payload.image_base64) > 14_000_000:
        raise HTTPException(413, "上传帧过大（单张图片不能超过 10 MB）")
    try:
        raw = base64.b64decode(payload.image_base64.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise HTTPException(422, "image_base64 不是有效的 base64 字符串") from None
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise HTTPException(422, "图片为空或超过 10 MB 大小上限")
    try:
        ir = inspect_image(raw, payload.profile, overrides=payload.overrides)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    result = build_advice(ir)
    result["width"] = ir["width"]
    result["height"] = ir["height"]
    return result


# ---- 报告查询与回收站 ----


def _require_admin(request: Request, message: str) -> None:
    """仅管理员可做的操作（回收站的恢复/清空）在处理函数里判断角色。"""
    if request.state.user["role"] != "admin":
        raise HTTPException(403, message)


def _report_filters(
    sn: str = "", status: str = "", mes_status: str = "", product_model: str = "", station: str = "",
    date_from: str = "", date_to: str = "", include_partial: bool = False, report_kind: str = "",
) -> tuple[list[str], list[Any]]:
    """报告列表/导出共用的筛选条件（SQL 片段列表与参数）。"""
    conditions: list[str] = []
    params: list[Any] = []
    kind_filter = report_kind.strip().upper()
    if kind_filter:
        if kind_filter not in {"FULL", "PARTIAL", "CHAIN"}:
            raise HTTPException(422, "report_kind 只能是 FULL / PARTIAL / CHAIN")
        conditions.append("COALESCE(report_kind, 'FULL') = ?")
        params.append(kind_filter)
    elif not include_partial:
        conditions.append("COALESCE(report_kind, 'FULL') != 'PARTIAL'")
    if sn.strip():
        conditions.append("sn LIKE ?")
        params.append(f"%{sn.strip()}%")
    if status:
        if status not in {"PASS", "FAIL"}:
            raise HTTPException(422, "报告状态筛选值无效")
        conditions.append("status = ?")
        params.append(status)
    if mes_status:
        if mes_status not in {"PENDING", "UPLOADING", "SUCCESS", "FAILED"}:
            raise HTTPException(422, "MES 状态筛选值无效")
        conditions.append("mes_status = ?")
        params.append(mes_status)
    if product_model.strip():
        conditions.append("product_model = ?")
        params.append(product_model.strip())
    if station.strip():
        conditions.append("station = ?")
        params.append(station.strip())
    for text, operator in ((date_from, ">="), (date_to, "<")):
        if text.strip():
            # 按本地日期筛：起止换算成 UTC 时刻（库里存的是 UTC）
            bounds = local_date_bounds_utc(text)
            if bounds is None:
                raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
            conditions.append(f"finished_at {operator} ?")
            params.append(bounds[0 if operator == ">=" else 1])
    return conditions, params


@app.get("/api/reports")
def list_reports(
    request: Request,
    sn: str = "",
    status: str = "",
    mes_status: str = "",
    product_model: str = "",
    station: str = "",
    date_from: str = "",
    date_to: str = "",
    deleted: bool = False,
    include_revision: bool = False,
    include_partial: bool = False,
    report_kind: str = "",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """报告列表：SN 模糊搜索 + 结果/MES 状态/型号/工站/日期筛选，按完成时间倒序分页。

    deleted=true 查回收站（仅管理员）；非管理员始终只看得到未删除的报告。
    """
    if deleted:
        _require_admin(request, "只有管理员可以查看回收站")
    conditions, params = _report_filters(
        sn, status, mes_status, product_model, station, date_from, date_to, include_partial, report_kind,
    )
    conditions.append("deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL")
    where = f"WHERE {' AND '.join(conditions)}"
    extra = {}
    with database.session() as connection:
        connection.execute("BEGIN")
        total = connection.execute(f"SELECT COUNT(*) FROM reports {where}", tuple(params)).fetchone()[0]
        rows = connection.execute(
            f"SELECT {_REPORT_LIST_COLUMNS} FROM reports {where} ORDER BY finished_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        if deleted and include_revision:
            extra["trash_revision"] = trash_revision(connection)
    return {"total": total, "items": [_report_list_item(row) for row in rows], **extra}


@app.get("/api/reports/export.csv")
def export_reports(
    sn: str = "",
    status: str = "",
    mes_status: str = "",
    product_model: str = "",
    station: str = "",
    date_from: str = "",
    date_to: str = "",
    include_partial: bool = False,
    report_kind: str = "",
) -> PlainTextResponse:
    """导出报告列表为 CSV（当前筛选条件下的全部报告，每份报告一行，带 BOM，Excel 可直接打开）。"""
    conditions, params = _report_filters(
        sn, status, mes_status, product_model, station, date_from, date_to, include_partial, report_kind,
    )
    conditions.append("deleted_at IS NULL")
    where = f"WHERE {' AND '.join(conditions)}"
    rows = database.iter_rows(f"SELECT {_REPORT_LIST_COLUMNS} FROM reports {where} ORDER BY finished_at DESC", tuple(params))
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([
        "报告编号", "SN", "产品型号", "工站", "操作员", "测试流程", "流程版本", "结果",
        "通过/总数", "开始时间", "完成时间", "耗时(ms)", "MES 状态", "MES 上传次数",
    ])
    for row in rows:
        summary = json.loads(row["summary_json"])
        writer.writerow([
            _csv_cell(row["report_no"]), _csv_cell(row["sn"]), _csv_cell(row["product_model"]),
            _csv_cell(row["station"]), _csv_cell(row["operator"]), _csv_cell(row["script_name"]),
            _csv_cell(row["script_version"]), _csv_cell(row["status"]),
            f"{summary.get('passed', 0)}/{summary.get('total', 0)}",
            local_time_text(row["started_at"]), local_time_text(row["finished_at"]), row["duration_ms"],
            _csv_cell(row["mes_status"]), row["mes_attempts"],
        ])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return PlainTextResponse(
        buffer.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="reports-{stamp}.csv"'},
    )


def _report_row(report_id: str, request: Request) -> sqlite3.Row:
    """取报告行；已进回收站的报告只有管理员能看（非管理员按不存在处理）。"""
    row = database.one("SELECT * FROM reports WHERE id = ?", (report_id,))
    if row is None or (row["deleted_at"] and request.state.user["role"] != "admin"):
        raise HTTPException(404, "报告不存在")
    return row


@app.get("/api/reports/{report_id}")
def get_report(report_id: str, request: Request) -> dict[str, Any]:
    """报告详情：完整报告 JSON（含脚本快照、测试项、控制流、烧录记录）+ MES 状态。"""
    row = _report_row(report_id, request)
    report = json.loads(row["report_json"])
    report.update(_report_list_item(row))
    return report


@app.get("/api/reports/{report_id}/download")
def download_report(report_id: str, request: Request) -> JSONResponse:
    """下载报告 JSON 文件（文件名即报告编号）。"""
    row = _report_row(report_id, request)
    return JSONResponse(
        content=json.loads(row["report_json"]),
        headers={"Content-Disposition": f'attachment; filename="{row["report_no"]}.json"'},
    )


@app.get("/api/reports/{report_id}/upload-logs")
def get_upload_logs(report_id: str, request: Request) -> list[dict[str, Any]]:
    """报告的 MES 上传日志（每次尝试的请求与响应留痕）。"""
    _report_row(report_id, request)
    rows = database.all(
        "SELECT * FROM mes_upload_logs WHERE report_id = ? ORDER BY id DESC", (report_id,)
    )
    return [
        {
            "attempt": row["attempt"],
            "success": bool(row["success"]),
            "request": json.loads(row["request_json"]),
            "response": row["response"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


@app.post("/api/reports/{report_id}/upload")
def upload_report(report_id: str, request: Request) -> dict[str, Any]:
    """手动上传/重试上传报告到 MES；报告不存在 404、正在上传 409、失败 502 并保留响应原文。"""
    row = _report_row(report_id, request)
    user = request.state.user
    if user["role"] != "admin" and "mes" not in user["features"]:
        raise HTTPException(403, "报告重传 MES 需要 MES 操作权限")
    if row["deleted_at"]:
        raise HTTPException(409, "报告已在回收站里，请先恢复再上传 MES")
    if (row["report_kind"] or "FULL") == "PARTIAL":
        raise HTTPException(422, "局部范围报告不能单独上传 MES，请使用补测闭环后的链报告")
    try:
        return MESUploader(database).upload(report_id)
    except MESUploadInProgress as exc:
        raise HTTPException(409, str(exc)) from exc
    except MESUploadError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.delete("/api/reports/{report_id}")
def delete_report(report_id: str, request: Request) -> dict[str, Any]:
    """删除报告（管理员）：进回收站而不是直接抹掉，可随时恢复。

    删除后这份报告不再计入复测次数、看板统计与 MES 预览；已经上传到 MES 的数据不受影响。
    """
    row = _report_row(report_id, request)
    if row["deleted_at"]:
        raise HTTPException(409, "报告已经在回收站里")
    with database.transaction() as connection:
        changed = connection.execute(
            "UPDATE reports SET deleted_at = ?, deleted_by = ? WHERE id = ? "
            "AND deleted_at IS NULL AND mes_status != 'UPLOADING'",
            (utc_now(), request.state.user["username"], report_id),
        )
        if not changed.rowcount:
            raise HTTPException(409, "报告正在上传 MES 或状态已变化，请稍后刷新再操作")
        updated = connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
        hub_ingest.enqueue_report_state(
            connection, row["report_no"], "delete", row["run_id"], username=request.state.user["username"]
        )
    return {
        "message": f"报告 {row['report_no']} 已移入回收站",
        "report": _report_list_item(updated),
        "mes_uploaded": updated["mes_status"] == "SUCCESS",
    }


@app.post("/api/reports/{report_id}/restore")
def restore_report(report_id: str, request: Request) -> dict[str, Any]:
    """从回收站恢复报告（管理员）。"""
    _require_admin(request, "只有管理员可以恢复回收站报告")
    row = _report_row(report_id, request)
    if not row["deleted_at"]:
        raise HTTPException(409, "报告不在回收站里")
    with database.transaction() as connection:
        changed = connection.execute(
            "UPDATE reports SET deleted_at = NULL, deleted_by = NULL WHERE id = ? AND deleted_at IS NOT NULL",
            (report_id,),
        )
        if not changed.rowcount:
            raise HTTPException(409, "报告状态已变化，请刷新后再操作")
        updated = connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
        hub_ingest.enqueue_report_state(
            connection, row["report_no"], "restore", row["run_id"], username=request.state.user["username"]
        )
    return {
        "message": f"报告 {row['report_no']} 已恢复",
        "report": _report_list_item(updated),
    }


def _purge_report(connection: sqlite3.Connection, report_id: str, username: str) -> None:
    """彻底删除一份报告及其运行记录；产品记录在没有别的引用时一并删除。"""
    row = connection.execute(
        "SELECT sn, run_id, report_no FROM reports WHERE id = ? AND deleted_at IS NOT NULL AND mes_status != 'UPLOADING'",
        (report_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(409, "报告正在上传 MES 或已移出回收站，请刷新后再操作")
    # 先告诉 Hub 删除，再取消还没发出的运行包，避免 Hub 上“删了又出现”
    hub_ingest.enqueue_report_state(connection, row["report_no"], "purge", row["run_id"], username=username)
    hub_ingest.cancel_run(connection, config_data_dir(), row["run_id"])
    connection.execute("DELETE FROM reports WHERE id = ?", (report_id,))  # 上传日志随外键级联删除
    run_id = row["run_id"]
    connection.execute("DELETE FROM test_items WHERE run_id = ?", (run_id,))
    connection.execute("DELETE FROM control_events WHERE run_id = ?", (run_id,))
    connection.execute("DELETE FROM flash_records WHERE run_id = ?", (run_id,))
    connection.execute("DELETE FROM test_runs WHERE id = ?", (run_id,))
    sn = row["sn"]
    if (
        sn
        and not connection.execute("SELECT 1 FROM test_runs WHERE sn = ? LIMIT 1", (sn,)).fetchone()
        and not connection.execute("SELECT 1 FROM reports WHERE sn = ? LIMIT 1", (sn,)).fetchone()
    ):
        connection.execute("DELETE FROM products WHERE sn = ?", (sn,))


@app.delete("/api/reports/{report_id}/purge")
def purge_report(report_id: str, request: Request) -> dict[str, Any]:
    """彻底删除回收站里的报告（管理员）：连同这次运行的逐项结果一起删除，不可恢复。

    只能对回收站里的报告执行（移入回收站是第一步确认，这里是第二步）；谁删的哪份会留在操作日志里。
    """
    row = _report_row(report_id, request)
    if not row["deleted_at"]:
        raise HTTPException(409, "只能彻底删除回收站里的报告")
    with database.transaction() as connection:
        _purge_report(connection, report_id, request.state.user["username"])
    return {"message": f"报告 {row['report_no']} 已彻底删除"}


@app.post("/api/reports/empty-trash")
def empty_trash(
    request: Request, expected_count: int | None = Query(default=None, ge=0),
    expected_revision: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    """清空回收站（管理员）：彻底删除全部已删除的报告。"""
    _require_admin(request, "只有管理员可以清空回收站")
    username = request.state.user["username"]
    with database.transaction() as connection:
        rows = connection.execute("SELECT id FROM reports WHERE deleted_at IS NOT NULL").fetchall()
        if expected_revision is not None and expected_revision != trash_revision(connection):
            raise HTTPException(409, "回收站内容已变化，请刷新并重新确认")
        if expected_count is not None and len(rows) != expected_count:
            raise HTTPException(409, "回收站报告数量已变化，请刷新并重新确认")
        for row in rows:
            _purge_report(connection, row["id"], username)
    return {"message": f"已彻底删除 {len(rows)} 份报告", "count": len(rows)}


# ---------------------------------------------------------------- 老化测试
# 多个通道并行地循环执行同一份测试流程，每个通道一个独立子进程（aging.py）。
# 流程在“流程编排”里编辑，这里只选流程、设老化参数、管通道；记录不生成功能测试报告。


@app.get("/api/aging/flow-preview")
@_aging_errors
def aging_flow_preview(script_id: int) -> dict[str, Any]:
    """流程能否用于老化：测试项、用到的通讯项、可作为监控变量的变量名。"""
    return aging_manager.flow_preview(script_id)


@app.get("/api/aging/jobs")
@_aging_errors
def list_aging_jobs() -> list[dict[str, Any]]:
    """老化任务列表（每条带通道汇总计数）。"""
    return aging_manager.list_jobs()


@app.post("/api/aging/jobs", status_code=201)
@_aging_errors
def create_aging_job(payload: AgingJobPayload, request: Request) -> dict[str, Any]:
    """新建老化任务：固化流程快照，按通道数建通道。"""
    return aging_manager.create_job(
        name=payload.name, script_id=payload.script_id, channels=payload.channels,
        config=payload.config.model_dump(), operator=request.state.user["username"],
    )


@app.get("/api/aging/jobs/{job_id}")
@_aging_errors
def get_aging_job(job_id: str) -> dict[str, Any]:
    """老化任务详情：参数、通道实时状态与累计；页面轮询用。"""
    return aging_manager.get_job(job_id)


@app.patch("/api/aging/jobs/{job_id}")
@_aging_errors
def update_aging_job(job_id: str, payload: AgingJobPatchPayload) -> dict[str, Any]:
    """修改任务名称/老化参数：运行中的通道按启动时的参数跑完，新参数对之后启动的通道生效。"""
    return aging_manager.update_job(
        job_id, name=payload.name, config=payload.config.model_dump() if payload.config else None
    )


@app.delete("/api/aging/jobs/{job_id}")
@_aging_errors
def delete_aging_job(job_id: str) -> dict[str, Any]:
    """删除老化任务及其通道与轮次记录；还有通道在运行时 409。"""
    aging_manager.delete_job(job_id)
    return {"message": "老化任务已删除"}


@app.post("/api/aging/jobs/{job_id}/channels")
@_aging_errors
def add_aging_channels(job_id: str, payload: AgingChannelsPayload) -> dict[str, Any]:
    """给任务追加通道（编号接着往后排）。"""
    return aging_manager.add_channels(job_id, payload.count)


@app.delete("/api/aging/jobs/{job_id}/channels/{channel_no}")
@_aging_errors
def remove_aging_channel(job_id: str, channel_no: int) -> dict[str, Any]:
    """删除从未启动过的通道。"""
    return aging_manager.remove_channel(job_id, channel_no)


@app.put("/api/aging/jobs/{job_id}/channels/{channel_no}/comm")
@_aging_errors
def set_aging_comm(job_id: str, channel_no: int, payload: AgingCommPayload) -> dict[str, Any]:
    """设置通道的通讯项映射（这个通道用哪个串口/CAN 通讯项）；通道运行中 409。"""
    return aging_manager.set_comm(job_id, channel_no, payload.mapping)


@app.put("/api/aging/jobs/{job_id}/channels/{channel_no}/endpoint")
@_aging_errors
def set_aging_endpoint(job_id: str, channel_no: int, payload: AgingEndpointPayload) -> dict[str, Any]:
    """设置通道连接方式（USB 直连 / 串口 / IP）及本通道地址参数，共用任务默认流程；运行中 409。"""
    return aging_manager.set_endpoint(job_id, channel_no, payload.model_dump())


@app.put("/api/aging/jobs/{job_id}/channels/{channel_no}/script")
@_aging_errors
def set_aging_script(job_id: str, channel_no: int, payload: AgingScriptPayload) -> dict[str, Any]:
    """给通道单独选流程（null = 恢复跟随任务流程）：设置时固化流程快照，换了流程会清空通讯项映射。"""
    return aging_manager.set_script(job_id, channel_no, payload.script_id)


@app.post("/api/aging/jobs/{job_id}/channels/{channel_no}/sn")
@_aging_errors
def bind_aging_sn(job_id: str, channel_no: int, payload: AgingSnPayload) -> dict[str, Any]:
    """给通道绑定 SN（手工输入代替扫码）；换了 SN 就清掉上一台的统计。"""
    return aging_manager.bind_sn(job_id, channel_no, payload.sn)


@app.post("/api/aging/jobs/{job_id}/channels/{channel_no}/reset")
@_aging_errors
def reset_aging_channel(job_id: str, channel_no: int) -> dict[str, Any]:
    """清空通道：解绑 SN、统计清零、回到未开始（已记录的轮次不删）。"""
    return aging_manager.reset_channel(job_id, channel_no)


@app.post("/api/aging/jobs/{job_id}/channels/{channel_no}/start")
@_aging_errors
def start_aging_channel(job_id: str, channel_no: int, request: Request) -> dict[str, Any]:
    """启动一个通道（拉起子进程循环执行流程）；已结束的通道再次启动即继续老化。"""
    return aging_manager.start_channel(job_id, channel_no, request.state.user["username"])


@app.post("/api/aging/jobs/{job_id}/channels/{channel_no}/stop")
@_aging_errors
def stop_aging_channel(job_id: str, channel_no: int) -> dict[str, Any]:
    """停止一个通道：子进程收尾后通道变为已停止，当前轮不计入。"""
    return aging_manager.stop_channel(job_id, channel_no)


@app.post("/api/aging/jobs/{job_id}/start-all")
@_aging_errors
def start_aging_channels(job_id: str, request: Request) -> dict[str, Any]:
    """全部启动：启动所有没在运行的通道；扫码模式下没绑定 SN 的通道跳过并说明原因。"""
    return aging_manager.start_all(job_id, request.state.user["username"])


@app.post("/api/aging/jobs/{job_id}/stop-all")
@_aging_errors
def stop_aging_channels(job_id: str) -> dict[str, Any]:
    """停止任务的全部通道。"""
    return aging_manager.stop_all(job_id)


@app.post("/api/aging/jobs/{job_id}/scan")
@_aging_errors
def scan_aging_sn(job_id: str, payload: AgingSnPayload, request: Request) -> dict[str, Any]:
    """扫码上通道：SN 绑定到第一个空闲通道并启动；正在老化/已完成的老化 SN 返回 409。"""
    return aging_manager.scan_start(job_id, payload.sn, request.state.user["username"])


@app.get("/api/aging/jobs/{job_id}/channels/{channel_no}/cycles")
@_aging_errors
def list_aging_cycles(
    job_id: str, channel_no: int,
    status: str | None = Query(default=None, pattern="^(PASS|FAIL|STOPPED)$"),
    limit: int = Query(default=200, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """通道的轮次记录（新的在前）：每轮的状态、耗时与监控变量数值。"""
    return aging_manager.cycles(job_id, channel_no, status=status, limit=limit, offset=offset)


@app.get("/api/aging/jobs/{job_id}/cycles/{cycle_id}")
@_aging_errors
def get_aging_cycle(job_id: str, cycle_id: int) -> dict[str, Any]:
    """某一轮的测试项明细（失败/停止的轮次保存了明细）。"""
    return aging_manager.cycle_detail(job_id, cycle_id)


@app.get("/api/aging/jobs/{job_id}/export")
@_aging_errors
def export_aging_cycles(
    job_id: str,
    channel_no: int | None = Query(default=None, ge=1),
    sn: str | None = Query(default=None, max_length=128),
    status: str | None = Query(default=None, pattern="^(PASS|FAIL|STOPPED)$"),
) -> PlainTextResponse:
    """导出轮次记录 CSV（每轮一行，监控变量各占一列；可按通道/SN/状态筛选）。

    记录可能有几十万行，按段流式输出，不把整个文件攒在内存里。
    任务存在性要在流式输出之前校验好：StreamingResponse 一旦开始，生成器里的
    AgingError 已无法改变状态码，客户端会拿到 200 加空内容。
    """
    aging_manager.get_job(job_id)
    return StreamingResponse(
        aging_manager.iter_csv(job_id, channel_no=channel_no, sn=sn, status=status),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="aging-{job_id}.csv"'},
    )


# ---------------------------------------------------------------- 系统维护：备份 / 清理 / 操作日志（仅管理员）


@app.get("/api/backup")
def list_backups() -> list[dict[str, Any]]:
    """备份列表（新的在前）：名字、大小、时间、是否自动备份。"""
    return backups.list()


@app.post("/api/backup", status_code=201)
def create_backup() -> dict[str, Any]:
    """立即创建一份手动备份（数据库 + 固件仓，服务运行中即可进行）。"""
    try:
        return backups.create()
    except BackupError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/backup/{name}/download")
def download_backup(name: str) -> FileResponse:
    """下载备份文件（建议存到 U 盘或网盘，别只留在本机）。"""
    try:
        path = backups.path(name)
    except BackupError as exc:
        raise HTTPException(404, str(exc)) from exc
    if not path.is_file():
        raise HTTPException(404, "备份文件不存在")
    return FileResponse(path, filename=path.name, media_type="application/zip")


@app.delete("/api/backup/{name}")
def delete_backup(name: str) -> dict[str, str]:
    """删除一份备份。"""
    try:
        backups.delete(name)
    except BackupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"message": "备份已删除"}


@app.post("/api/maintenance/purge")
def run_maintenance() -> dict[str, Any]:
    """立即执行一轮维护：清理过期的老化轮次记录与操作日志，按需自动备份。"""
    return maintenance.run_once()


@app.get("/api/audit-logs")
def list_audit_logs(
    username: str = Query(default="", max_length=64),
    action: str = Query(default="", max_length=64),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """操作日志（新的在前）：按账号、操作名筛选。"""
    return audit_log.list(username=username, action=action, limit=limit, offset=offset)


# ---- 主数据同步（终端侧页面） ----


class HubConfigPayload(BaseModel):
    """同步配置更新：只改传了的字段；token / 接入码传空字符串表示清除。

    ``enroll_code`` 是终端自助接入用的接入码：手里没有 token（或 token 失效）时，终端凭它在主服务端上自己登记。
    """

    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=500)
    token: str | None = Field(default=None, max_length=500)
    enroll_code: str | None = Field(default=None, max_length=200)
    station_code: str | None = Field(default=None, max_length=64)
    interval_seconds: int | None = Field(default=None, ge=5, le=600)
    timeout_seconds: int | None = Field(default=None, ge=3, le=120)
    verify_tls: bool | None = None
    discovery: bool | None = None
    discovery_port: int | None = Field(default=None, ge=1, le=65535)


class ConflictResolvePayload(BaseModel):
    """冲突处理：discard=放弃本地改动；fork=把本地载荷另存为副本。"""

    action: Literal["discard", "fork"]


class HubBackfillPayload(BaseModel):
    """补传历史数据：可选本地日期范围（YYYY-MM-DD，含首尾）。"""

    since: str = ""
    until: str = ""


@app.get("/api/hub/status")
def hub_sync_status() -> dict[str, Any]:
    """同步状态：配置、连接、游标、队列、冲突与错误数量。"""
    return sync_manager.status()


@app.put("/api/hub/config")
def update_hub_config(payload: HubConfigPayload) -> dict[str, Any]:
    """保存同步配置（仅管理员）；改完立刻唤醒后台线程（刚填了接入码的话马上就去接入）。"""
    try:
        config = hub_settings.save_config(database, payload.model_dump(exclude_unset=True))
    except hub_settings.ManagedKeyError as exc:
        raise HTTPException(409, str(exc)) from exc
    sync_manager.config_changed()
    return {
        "config": hub_settings.public_config(config, hub_settings.managed_keys(database)),
        "message": "同步配置已保存",
    }


@app.post("/api/hub/test")
def test_hub_connection() -> dict[str, Any]:
    """测试连接：强制握手一次，返回 Hub 版本与站点信息；手里没有可用的 token 时先自助接入（``enrolled``）。"""
    try:
        return sync_manager.test_connection()
    except Exception as exc:  # noqa: BLE001 - 网络/配置/token 错误都原样返回给页面
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/hub/sync-now")
def hub_sync_now() -> dict[str, str]:
    """立即触发一轮同步（后台线程异步执行）。"""
    sync_manager.wake()
    return {"message": "已触发同步"}


@app.get("/api/hub/conflicts")
def hub_conflicts(limit: int = Query(default=100, ge=1, le=500)) -> list[dict[str, Any]]:
    """未解决的主数据冲突。"""
    return sync_manager.list_conflicts(limit)


@app.post("/api/hub/conflicts/{conflict_id}/resolve")
def resolve_hub_conflict(conflict_id: int, payload: ConflictResolvePayload) -> dict[str, str]:
    """处理冲突：放弃本地改动，或把本地载荷另存为副本。"""
    try:
        sync_manager.resolve_conflict(conflict_id, payload.action)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"message": "冲突已处理"}


@app.get("/api/hub/errors")
def hub_sync_errors(limit: int = Query(default=100, ge=1, le=500)) -> list[dict[str, Any]]:
    """未解决的同步失败（例如流程校验不通过）。"""
    return sync_manager.list_errors(limit)


@app.post("/api/hub/errors/{error_id}/retry")
def retry_hub_error(error_id: int) -> dict[str, str]:
    """把一条失败重新排进 outbox。"""
    try:
        sync_manager.retry_error(error_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"message": "已重新排队"}


@app.post("/api/hub/errors/{error_id}/discard")
def discard_hub_error(error_id: int) -> dict[str, str]:
    """放弃一条失败：不再重试；运行包数据一并清掉。"""
    try:
        sync_manager.discard_error(error_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"message": "已放弃"}


@app.post("/api/hub/backfill")
def hub_backfill_master() -> dict[str, Any]:
    """首次上传现有主数据：产品/工站（含 MES 来源，供 Hub 校验）先入队，流程后入队。"""
    with database.transaction() as connection:
        products = [row["code"] for row in connection.execute("SELECT code FROM mes_products ORDER BY code")]
        stations = [row["code"] for row in connection.execute("SELECT code FROM mes_stations ORDER BY code")]
        scripts = [row["id"] for row in connection.execute("SELECT id FROM scripts WHERE deleted_at IS NULL ORDER BY id")]
        for code in products:
            hub_master.enqueue_product(connection, code, include_mes=True)
        for code in stations:
            hub_master.enqueue_station(connection, code, include_mes=True)
        for script_id in scripts:
            hub_master.enqueue_flow(connection, script_id)
    sync_manager.wake()
    return {
        "products": len(products),
        "stations": len(stations),
        "flows": len(scripts),
        "message": "已排入上传队列，后台会按顺序推送",
    }


# ---------- 在线更新 ----------


class UpdateConfigPayload(BaseModel):
    """在线更新设置请求体：自动检查开关（发现新版本自动下载，安装仍要管理员确认）。"""

    auto_check: bool


def _update_busy_reason() -> str | None:
    """有任务在执行时不能装更新（重启会掐断它们）：说出第一个占用的东西，让管理员知道在等谁。"""
    if database.one("SELECT 1 AS hit FROM test_runs WHERE status = 'RUNNING' LIMIT 1", ()) is not None:
        return "有测试正在执行"
    row = database.one("SELECT COUNT(*) AS n FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING')", ())
    if row is not None and int(row["n"]):
        return "烧录台有排队或执行中的任务"
    occupied = aging_manager.occupied_resources()
    if occupied:
        holder = sorted(set(occupied.values()))[0]
        return f"老化通道正在运行（{holder}）"
    return None


@app.get("/api/update/status")
def update_status() -> dict[str, Any]:
    """在线更新状态：当前版本与平台、可用版本、下载/暂存进度、最近一次安装结果（仅管理员）。"""
    return update_manager.status()


@app.post("/api/update/check")
def update_check() -> dict[str, Any]:
    """立即检查一次更新：同步询问主服务端有没有新版本；发现后后台自动下载并解包就绪。"""
    try:
        return update_manager.check_now()
    except UpdateError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/update/install")
def update_install() -> dict[str, Any]:
    """安装已就绪的更新包并重启服务（仅管理员，打包版才支持）。

    安装前先留一份数据快照（数据库 + 数据目录下的全部现网数据，备份不了就不装）；响应先返回，
    随后服务优雅停机，由更新脚本在程序目录外换掉程序目录（数据目录与配置在程序目录旁边，不受影响）
    并拉起新版本；新版本起不来时脚本会自动回滚。页面在响应后轮询健康检查等它回来。
    """
    try:
        return update_manager.install_now(busy_reason=_update_busy_reason(), backups=backups)
    except UpdateError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/update/upload", status_code=201)
async def update_upload(request: Request, name: str = Query(min_length=1, max_length=255)) -> dict[str, Any]:
    """上传本地的更新包给本机安装（仅管理员）：没有接入主服务端的终端也能在线更新。

    请求体是包的原始字节（文件名走查询参数，与主服务端上传同形），边收边落到数据目录的 ``updates/``；
    收完校验压缩包并解包到程序目录外的暂存目录，之后的「安装并重启」与主服务端分发的包走同一条流程。
    文件名要符合规则、平台要与本机一致、版本要比当前新。
    """
    filename = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
    parsed = parse_package_name(filename)
    if parsed is None:
        raise HTTPException(422, f"更新包名 {filename!r} 不符合命名规则（应为 testsystem-<版本>-<平台>.zip 或 .tar.gz）")
    if parsed["platform"] != platform_tag():
        raise HTTPException(422, f"更新包平台是 {parsed['platform']}，本机是 {platform_tag()}，不能安装")
    if not is_newer_version(parsed["version"], APP_VERSION):
        raise HTTPException(409, f"更新包版本（v{parsed['version']}）不比当前版本（v{APP_VERSION}）新")
    archive = updates_dir() / parsed["filename"]
    try:
        await receive_upload(request.stream(), archive.parent, archive.name)
        verify_archive(archive, parsed)
        return await run_in_threadpool(update_manager.stage_local, archive)
    except UpdateError as exc:
        archive.unlink(missing_ok=True)
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/update/local")
def update_local_discard() -> dict[str, Any]:
    """丢掉本地上传的更新包（暂存目录与上传的文件一并删掉），回到空闲状态。"""
    return update_manager.clear_local()


@app.delete("/api/update/leftovers")
def update_leftover_discard(path: str = Query(min_length=1, max_length=1000)) -> dict[str, Any]:
    """删除一个更新留下的目录（仅管理员）：``path`` 要与状态接口列出的残留目录一致。

    只删不带现网数据的两类——上一版程序目录（.old）与启动失败已回滚的那一版（.failed-*）；
    含数据或配置的旧目录（.old-kept-*）不在这里删，要人核对过数据再手工删。
    """
    try:
        return discard_leftover(path)
    except UpdateError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.put("/api/update/config")
def update_config(payload: UpdateConfigPayload) -> dict[str, Any]:
    """保存在线更新设置（仅管理员）：自动检查开关；关掉后仍可手动「检查更新」。"""
    database.save_setting("update_auto_check", bool(payload.auto_check))
    update_manager.wake()
    return update_status()


@app.post("/api/hub/backfill-data")
def hub_backfill_data(payload: HubBackfillPayload, request: Request) -> dict[str, Any]:
    """补传历史测试数据：运行/报告、MES 上传结果、烧录台记录与任务、老化轮次与任务状态、审计日志与扫码记录。

    日期范围按本地日期（含首尾）；不填表示全部。报告与单步调试各一次最多处理 2000 次，
    返回 truncated 表示还有更多，缩小日期范围再补一次即可。
    """
    username = str(request.state.user["username"])
    since_start = None
    until_end = None
    if payload.since.strip():
        bounds = local_date_bounds_utc(payload.since.strip())
        if bounds is None:
            raise HTTPException(422, "起始日期格式应为 YYYY-MM-DD")
        since_start = bounds[0]
    if payload.until.strip():
        bounds = local_date_bounds_utc(payload.until.strip())
        if bounds is None:
            raise HTTPException(422, "结束日期格式应为 YYYY-MM-DD")
        until_end = bounds[1]
    where = ["r.id IS NOT NULL"]
    params: list[Any] = []
    if since_start:
        where.append("reports.finished_at >= ?")
        params.append(since_start)
    if until_end:
        where.append("reports.finished_at < ?")
        params.append(until_end)
    clause = " AND ".join(where)
    total = database.one(
        f"SELECT COUNT(*) AS count FROM reports JOIN test_runs r ON r.id = reports.run_id "
        f"WHERE {clause} AND COALESCE(reports.report_kind, 'FULL') != 'PARTIAL'",
        tuple(params),
    )["count"]
    rows = database.all(
        f"SELECT reports.* FROM reports JOIN test_runs r ON r.id = reports.run_id "
        f"WHERE {clause} AND COALESCE(reports.report_kind, 'FULL') != 'PARTIAL' "
        "ORDER BY reports.finished_at LIMIT 2000",
        tuple(params),
    )
    queued = 0
    skipped = 0
    debug_queued = 0
    deleted_reports: list[tuple[str, str, str]] = []
    with database.transaction() as connection:
        for row in rows:
            try:
                hub_ingest.enqueue_run(
                    connection,
                    config_data_dir(),
                    row["run_id"],
                    report_no=row["report_no"],
                    report_status=row["status"],
                    summary=json.loads(row["summary_json"] or "{}"),
                    report_json=json.loads(row["report_json"] or "{}"),
                    mes_status=row["mes_status"] or "",
                )
                queued += 1
                if row["deleted_at"]:
                    # 谁把它移入回收站的，本地记录里有；老记录没留就记触发补传的这位管理员
                    deleted_reports.append((row["report_no"], row["run_id"], row["deleted_by"] or username))
            except (ValueError, OSError):
                skipped += 1
        for report_no, run_id, deleted_by in deleted_reports:
            hub_ingest.enqueue_report_state(connection, report_no, "delete", run_id, username=deleted_by)
        # 烧录台手动任务（不关联运行）的烧录记录
        for row in connection.execute("SELECT * FROM flash_records WHERE run_id IS NULL ORDER BY id").fetchall():
            hub_ingest.enqueue_flash(
                connection,
                {
                    "sn": row["sn"],
                    "station": row["station"],
                    "operator": row["operator"],
                    "product_model": row["product_model"],
                    "firmware": {
                        "name": row["firmware_name"],
                        "version": row["firmware_version"],
                        "sha256": row["firmware_sha256"],
                    },
                    "backend": row["backend"],
                    "ok": bool(row["ok"]),
                    "message": row["message"],
                    "duration_ms": row["duration_ms"],
                    "details": json.loads(row["details_json"] or "{}"),
                    "finished_at": row["finished_at"],
                },
                int(row["id"]),
            )
        # 老化轮次
        cycles = connection.execute("SELECT id, job_id, channel_no FROM aging_cycles ORDER BY id").fetchall()
        for cycle in cycles:
            hub_ingest.enqueue_aging(connection, cycle["job_id"], cycle["channel_no"], int(cycle["id"]))
        # 老化任务与通道的当前状态（结束时间、通过 / 失败 / 停止、清空与换绑前的归档由服务器补）
        for row in connection.execute("SELECT id FROM aging_jobs ORDER BY created_at").fetchall():
            hub_ingest.enqueue_aging_state(connection, row["id"])
        # 烧录台任务（排队 / 执行 / 成功 / 失败 / 取消）与已有的 MES 上传结果
        for row in connection.execute("SELECT id FROM flash_jobs ORDER BY id").fetchall():
            hub_ingest.enqueue_flash_job(connection, int(row["id"]))
        for row in connection.execute("SELECT id FROM reports WHERE mes_attempts > 0").fetchall():
            hub_ingest.enqueue_mes_state(connection, row["id"])
    # 单步调试不生成报告，按运行单独补（与报告一样一次最多 2000 次，按时间从早到晚）
    debug_rows = database.all(
        "SELECT r.id FROM test_runs r WHERE r.debug = 1 "
        "AND NOT EXISTS (SELECT 1 FROM reports p WHERE p.run_id = r.id) ORDER BY r.started_at LIMIT 2000"
    )
    with database.transaction() as connection:
        for row in debug_rows:
            try:
                hub_ingest.enqueue_run(connection, config_data_dir(), row["id"])
                debug_queued += 1
            except (ValueError, OSError):
                skipped += 1
    # 审计日志与扫码记录用游标补传：清零后由后台线程从最早一条开始批量发送
    hub_master.set_state(database, "audit_cursor", 0)
    hub_master.set_state(database, "scan_cursor", 0)
    sync_manager.wake()
    return {
        "reports": queued,
        "skipped": skipped,
        "cycles": len(cycles),
        "debug_runs": debug_queued,
        "truncated": total > len(rows) or len(debug_rows) >= 2000,
        "total_reports": total,
        "message": "已排入补传队列，后台会按顺序发送",
    }


#: 前端构建产物目录：打包版在解包目录下，源码运行在包内（见 config.static_dir）
STATIC_DIR = static_dir()


class NoCacheStaticFiles(StaticFiles):
    """静态资源统一带 Cache-Control: no-cache：浏览器每次回源校验（ETag 未变则 304），
    避免前端更新后 HTML 已新、CSS/JS 仍是旧缓存导致的页面错乱。"""

    async def get_response(self, path: str, scope: Any) -> Any:
        """在静态资源响应上追加 no-cache 头。"""
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    # no-cache：浏览器每次都回源校验首页，避免服务重启/前端更新后仍展示缓存的旧页面
    """首页：返回前端入口 index.html（no-cache，前端更新后浏览器立即取到新页面）。"""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


# 路由都登记完之后再建立“处理函数 → 路由模板”的对照（操作日志用）
audit_log.attach(app)
