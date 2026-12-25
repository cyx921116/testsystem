"""Hub 控制台的功能目录与写接口授权。

看数据不需要授权：看板、报告、主数据、终端状态这些查询对所有登录用户开放。
只有“改”才按功能裁决——流程编排（含产品 / 工站主数据与通讯项）、固件管理、报告与维修；
账号、终端、站点、云端上报、看板目标这些管理类写操作仅管理员。
"""
from __future__ import annotations

from typing import Any

#: 可分配的功能（账号权限页的勾选项）。键沿用终端的功能键，方便同一个账号两边含义一致；
#: 没有产线执行类功能——生产测试、老化、手动控制等只在终端上有
FEATURES: dict[str, str] = {
    "scripts": "流程编排",
    "firmware": "固件管理",
    "reports": "报告与维修",
}

#: 各角色的默认功能（users.features 为 NULL 时生效）：工程师默认可以维护流程 / 固件 / 维修登记，操作工只读
ROLE_DEFAULTS: dict[str, list[str]] = {
    "engineer": ["scripts", "firmware", "reports"],
    "operator": [],
}

#: 写接口的功能要求（按路径前缀匹配，先命中先生效）：
#: None 登录即可（不在表里的路径）；空集合仅管理员；集合里任一功能满足即可。
#: 报告的删除 / 恢复会同步到云端，只给管理员
_WRITE_RULES: tuple[tuple[str, frozenset[str]], ...] = (
    ("/api/repairs", frozenset({"reports"})),
    ("/api/repair-codes", frozenset({"reports"})),
    ("/api/firmware", frozenset({"firmware"})),
    ("/api/scripts", frozenset({"scripts"})),
    ("/api/mes/products", frozenset({"scripts"})),
    ("/api/mes/stations", frozenset({"scripts"})),
    ("/api/protocols", frozenset({"scripts"})),
    ("/api/comm-items", frozenset({"scripts"})),
    ("/api/comm/frame-preview", frozenset({"scripts"})),
    ("/api/reports", frozenset()),
    # 在线更新（上传 / GitHub 拉取 / 自安装）：动的是整套程序，只给管理员
    ("/api/update", frozenset()),
)


def required_features(path: str) -> frozenset[str] | None:
    """改这个路径需要哪些功能；返回 None 表示登录即可改（例如改自己的密码）。"""
    for root, features in _WRITE_RULES:
        if path == root or path.startswith(f"{root}/"):
            return features
    return None


#: 任何方法都只有管理员能碰的路径（账号管理：列表、建号、分配功能、停用、重置密码、删号）
_ADMIN_PATHS = ("/api/auth/users", "/api/hub/terminal-users", "/api/hub/terminal-user-features")
#: 登录即可的写操作：改自己的密码、退出登录
_SELF_SERVICE_PATHS = frozenset({"/api/auth/password", "/api/auth/logout"})
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def allowed(user: dict[str, Any], method: str, path: str) -> bool:
    """这个账号能不能访问这个路径。

    看数据不需要授权：所有登录用户的查询都放行。改数据时管理员全部可以，其余角色按功能裁决：
    账号管理只有管理员；功能表里没列到的写接口（终端、站点、云端上报、看板目标这些管理类操作）
    同样只有管理员——新增写接口时默认是收紧的，不会因为忘了加规则而暴露出去。
    """
    if user["role"] == "admin":
        return True
    if any(path == root or path.startswith(f"{root}/") for root in _ADMIN_PATHS):
        return False
    if method in _READ_METHODS or path in _SELF_SERVICE_PATHS:
        return True
    features = required_features(path)
    return bool(features) and bool(features.intersection(user.get("features") or ()))
