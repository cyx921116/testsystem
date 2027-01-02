"""Hub 控制台的功能目录与接口授权。

除「账号权限」（含账号列表、分配功能、终端账号下发，仅管理员，防止非管理员自行提权）外，
Hub 控制台的页面、数据查询与写操作全部对应可分配的功能键，由管理员在「账号权限」页
按账号勾选分配给工程师或操作工（``users.features``，立即生效）。

角色默认功能只在账号未单独分配（``users.features IS NULL``）时生效；一旦管理员保存过勾选，
就完全按勾选的功能列表裁决。管理员角色恒拥有全部功能，不受勾选限制。
"""
from __future__ import annotations

from typing import Any

#: 可分配的功能（账号权限页的勾选项）。键沿用终端里含义相近的功能键（scripts / firmware），
#: 但只包含 Hub 控制台功能；产线执行类功能只在终端上有
FEATURES: dict[str, str] = {
    "dashboard": "生产看板",
    "aging": "老化统计",
    "flash": "烧录统计",
    "items": "测试项分析",
    "camera": "摄像头统计",
    "stations": "工站效率",
    "audit": "操作日志",
    "trace": "SN 追溯",
    "reports": "测试报告",
    "scripts": "流程与主数据",
    "firmware": "固件管理",
    "repairs": "维修登记",
    "reports_trash": "报告回收站与删除",
    "terminals": "终端管理",
    "sites": "站点管理",
    "uplink": "云端上报",
    "update": "系统更新",
    "system": "系统概览与维护",
}

#: 各角色的默认功能（users.features 为 NULL 时生效）：默认保留原来的可见范围——
#: 工程师默认可看全部数据页并维护流程 / 固件 / 维修，操作工默认可看数据页与报告；
#: 回收站、终端、站点、上报、更新、系统维护等管理权限默认不开放，由管理员按需分配
ROLE_DEFAULTS: dict[str, list[str]] = {
    "engineer": [
        "dashboard", "aging", "flash", "items", "camera", "stations", "audit", "trace", "reports",
        "scripts", "firmware", "repairs",
    ],
    "operator": [
        "dashboard", "aging", "flash", "items", "camera", "stations", "audit", "trace", "reports",
    ],
}

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALL_METHODS = _READ_METHODS | _WRITE_METHODS

#: 账号与权限管理：任何方法都仅管理员（管理员分配权限的唯一入口，非管理员即使被分到别的功能也不能碰）
_ADMIN_PATHS = (
    "/api/auth/users",
    "/api/hub/terminal-users",
    "/api/hub/terminal-user-features",
)
#: 登录即可的写操作：改自己的密码、退出登录
_SELF_SERVICE_PATHS = frozenset({"/api/auth/password", "/api/auth/logout"})

#: 路径授权规则（先命中先生效）：(适用方法集合, 路径前缀, 需要的功能集合)。
#: 需要的功能集合里任一命中即放行；空集合表示仅管理员（非管理员一律拒绝）。
_PATH_RULES: tuple[tuple[frozenset[str], str, frozenset[str]], ...] = (
    # 报告：查看详情/下载/图片需 reports；删除、恢复、彻底删除、清空回收站统一需 reports_trash
    (_ALL_METHODS, "/api/reports/empty-trash", frozenset({"reports_trash"})),
    (_WRITE_METHODS, "/api/reports", frozenset({"reports_trash"})),
    (_READ_METHODS, "/api/reports", frozenset({"reports", "reports_trash"})),
    (_READ_METHODS, "/api/hub/reports", frozenset({"reports"})),

    # 维修登记与不良代码
    (_ALL_METHODS, "/api/repairs", frozenset({"repairs"})),
    (_ALL_METHODS, "/api/repair-codes", frozenset({"repairs"})),

    # 流程、产品与工站、通讯项：写需 scripts；流程与通讯项目录查询也需 scripts
    # （/api/mes/products、/api/mes/stations 的 GET 留给各数据页共用筛选下拉，登录即可读）
    (_ALL_METHODS, "/api/scripts", frozenset({"scripts"})),
    (_ALL_METHODS, "/api/comm-items", frozenset({"scripts"})),
    (_ALL_METHODS, "/api/comm", frozenset({"scripts"})),
    (_WRITE_METHODS, "/api/protocols", frozenset({"scripts"})),
    (_WRITE_METHODS, "/api/mes", frozenset({"scripts"})),

    # 固件：上传/释放/删除等写操作需 firmware；列表与部件元数据允许有 scripts 的流程编辑页读取
    (_WRITE_METHODS, "/api/firmware", frozenset({"firmware"})),
    (_READ_METHODS, "/api/firmware", frozenset({"firmware", "scripts"})),

    # 机器文件库（P8）：出厂 TF 卡源文件总库，归流程编排（scripts）——上传/删除/清单都给流程编排功能
    (_WRITE_METHODS, "/api/hub/machine-files", frozenset({"scripts"})),
    (_READ_METHODS, "/api/hub/machine-files", frozenset({"scripts"})),

    # 看板与系统概览设置：PUT /dashboard/settings 在系统概览页改，归 system
    (_WRITE_METHODS, "/api/hub/dashboard/settings", frozenset({"system"})),
    (_READ_METHODS, "/api/hub/dashboard/settings", frozenset({"dashboard", "system"})),
    (_READ_METHODS, "/api/hub/dashboard", frozenset({"dashboard"})),
    (_READ_METHODS, "/api/hub/live", frozenset({"dashboard", "terminals"})),

    # 各统计页与 SN 追溯、操作日志
    (_READ_METHODS, "/api/hub/stats/aging", frozenset({"aging"})),
    (_READ_METHODS, "/api/hub/stats/flash", frozenset({"flash"})),
    (_READ_METHODS, "/api/hub/stats/items", frozenset({"items"})),
    (_READ_METHODS, "/api/hub/stats/sn-duration", frozenset({"items"})),
    (_READ_METHODS, "/api/hub/stats/camera", frozenset({"camera"})),
    (_READ_METHODS, "/api/hub/stats/stations", frozenset({"stations"})),
    (_READ_METHODS, "/api/hub/stats/audit", frozenset({"audit"})),
    (_ALL_METHODS, "/api/hub/audit", frozenset({"audit"})),
    (_READ_METHODS, "/api/hub/sn", frozenset({"trace"})),

    # 终端管理与自助接入（设备列表 GET 也给系统更新页读取终端版本用；写只给 terminals）
    (_WRITE_METHODS, "/api/hub/devices", frozenset({"terminals"})),
    (_READ_METHODS, "/api/hub/devices", frozenset({"terminals", "update"})),
    # 全局策略模板（Hub → 终端下发执行策略默认值）：管理与查看同终端管理
    (_WRITE_METHODS, "/api/hub/policy-template", frozenset({"terminals"})),
    (_READ_METHODS, "/api/hub/policy-template", frozenset({"terminals"})),
    # 数据导出中心（P6）：建任务/下载/删除给报告功能持有者（拍板：工程师可导）
    (_WRITE_METHODS, "/api/exports", frozenset({"reports"})),
    (_READ_METHODS, "/api/exports", frozenset({"reports"})),
    (_ALL_METHODS, "/api/hub/enrollment", frozenset({"terminals"})),

    # 站点（站点清单 GET 留给云端顶栏站点切换下拉，登录即可读；增删改需 sites）、上报、更新、系统维护
    (_WRITE_METHODS, "/api/hub/sites", frozenset({"sites"})),
    (_ALL_METHODS, "/api/hub/uplink", frozenset({"uplink"})),
    (_ALL_METHODS, "/api/update", frozenset({"update"})),
    (_READ_METHODS, "/api/hub/overview", frozenset({"system"})),
    (_READ_METHODS, "/api/hub/batches", frozenset({"system"})),
    (_ALL_METHODS, "/api/hub/backup", frozenset({"system"})),
    (_ALL_METHODS, "/api/hub/maintenance", frozenset({"system"})),
    (_READ_METHODS, "/api/hub/master", frozenset({"scripts", "system"})),
)


def _matches(path: str, root: str) -> bool:
    return path == root or path.startswith(f"{root}/")


def has_feature(user: dict[str, Any], feature: str) -> bool:
    """账号是否拥有某项功能：管理员恒有；其余角色看 features 列表。"""
    return user.get("role") == "admin" or feature in (user.get("features") or ())


def required_features(path: str, method: str = "GET") -> frozenset[str] | None:
    """访问该路径需要的功能集合（任一满足即可）。

    - 返回空集合：仅管理员；
    - 返回 None：登录即可（例如查共用下拉资料、改自己的密码、未单列的只读接口）；
    - 未单列的写接口：按管理员默认收紧，返回空集合。
    """
    if any(_matches(path, root) for root in _ADMIN_PATHS):
        return frozenset()
    if path in _SELF_SERVICE_PATHS:
        return None
    method = method.upper()
    for methods, root, features in _PATH_RULES:
        if method in methods and _matches(path, root):
            return features
    if method not in _READ_METHODS:
        return frozenset()
    return None


def is_admin_only(path: str, method: str = "GET") -> bool:
    """这个路径的非管理员访问是否一律视为管理员专属（用于 403 提示文案）。"""
    required = required_features(path, method)
    return required is not None and not required


def allowed(user: dict[str, Any], method: str, path: str) -> bool:
    """这个账号能不能访问这个路径。

    管理员全部放行；非管理员不能访问账号管理接口，其余按功能集合裁决：
    命中的规则集合非空时任一功能满足即可，未匹配到的 GET 查询登录即可、未匹配到的写接口仅管理员。
    """
    if user.get("role") == "admin":
        return True
    required = required_features(path, method)
    if required is None:
        return True
    if not required:
        return False
    features = user.get("features") or ()
    return any(key in features for key in required)


def denied_detail(method: str, path: str) -> str:
    """403 响应给前端的可读原因。"""
    if is_admin_only(path, method):
        return "该操作仅管理员可执行"
    return "没有该功能的访问权限，请联系管理员分配"
