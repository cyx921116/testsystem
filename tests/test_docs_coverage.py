"""文档与代码的一致性：接口参考（docs/API.md）必须覆盖应用里的每一个接口。

新增接口时忘了写文档，或者删了接口却留着文档，这里都会失败。只认 API.md 里“方法 | `路径` | 权限 | …”这种表格行。

覆盖范围是三个：测试终端、主数据服务端（``testsystem --hub``）、云端汇总服务（``testsystem --cloud``）。
后两个是同一个应用的两种角色，很多接口与终端同名同形——同名的在文档里只写一行，所以这里按“方法 + 路径”合并起来比对。
"""
from __future__ import annotations

import pathlib
import re

import testsystem.app as app_module

API_DOC = pathlib.Path(__file__).resolve().parents[1] / "docs" / "API.md"
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
#: 不带登录态也要能访问、且在 /api 下的接口；文档里标“公开”的必须正好是这些
_ROW = re.compile(r"^\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`\s*\|\s*([^|]+)\|", flags=re.M)


def _documented_rows() -> dict[tuple[str, str], str]:
    rows = _ROW.findall(API_DOC.read_text(encoding="utf-8"))
    seen: dict[tuple[str, str], str] = {}
    for method, path, permission in rows:
        key = (method, path)
        assert key not in seen, f"API.md 里 {method} {path} 写了两遍"
        seen[key] = permission.strip()
    return seen


def _app_routes() -> set[tuple[str, str]]:
    """应用里的全部接口。

    取自 OpenAPI 清单：这一版 FastAPI（0.163）把 include_router 进来的路由（认证那组）放在 _IncludedRouter 里，
    app.routes 顶层看不到；OpenAPI 清单是把两组路由都展开之后的结果。
    """
    schema = app_module.app.openapi()
    routes = {
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        for method in operations
        if method.upper() in METHODS and path.startswith("/api")
    }
    # 顶层路由表里的接口都必须在清单里（防止清单漏掉某一组）
    top_level = {
        (method, route.path)
        for route in app_module.app.routes
        for method in getattr(route, "methods", None) or set()
        if method in METHODS and route.path.startswith("/api")
    }
    assert top_level <= routes, f"OpenAPI 清单漏掉了顶层路由：{sorted(top_level - routes)}"
    return routes


def _service_routes(directory: pathlib.Path) -> set[tuple[str, str]]:
    """主数据服务端与云端汇总服务的接口（两种角色取并集；只在其中一个角色上注册的也在这里）。

    不启动服务：只要 OpenAPI 清单，数据库和文件目录都指到临时目录，不碰本机真实的数据目录。
    """
    from testsystem.hub.app import create_app
    from testsystem.hub.database import HubDatabase
    from testsystem.hub.storage import ArtifactStorage

    routes: set[tuple[str, str]] = set()
    for role in ("hub", "cloud"):
        root = directory / role
        root.mkdir()
        app = create_app(
            HubDatabase(root / "hub.db"),
            storage=ArtifactStorage(root / "artifacts"),
            role=role,
            sites_dir=root / "sites",
            firmware_root=root / "firmware",
            uplink_autostart=False,
        )
        schema = app.openapi()
        routes |= {
            (method.upper(), path)
            for path, operations in schema["paths"].items()
            for method in operations
            if method.upper() in METHODS and path.startswith("/api")
        }
    return routes


def test_api_reference_covers_every_route(tmp_path: pathlib.Path) -> None:
    documented = {(method, path) for method, path in _documented_rows() if path.startswith("/api")}
    actual = _app_routes() | _service_routes(tmp_path)
    missing = sorted(f"{method} {path}" for method, path in actual - documented)
    stale = sorted(f"{method} {path}" for method, path in documented - actual)
    assert not missing, f"这些接口没有写进 docs/API.md：{missing}"
    assert not stale, f"docs/API.md 里有，但应用里已经没有的接口：{stale}"


def test_api_reference_marks_exactly_the_public_routes_as_public() -> None:
    permissions = _documented_rows()
    marked_public = {path for (_method, path), permission in permissions.items() if permission == "公开"}
    marked_public = {path for path in marked_public if path.startswith("/api")}
    assert marked_public == set(app_module._PUBLIC_API_PATHS), (
        f"文档里标“公开”的接口与代码的 _PUBLIC_API_PATHS 不一致：多了 {sorted(marked_public - set(app_module._PUBLIC_API_PATHS))}，"
        f"少了 {sorted(set(app_module._PUBLIC_API_PATHS) - marked_public)}"
    )


def test_api_reference_lists_each_route_once() -> None:
    """文档里每个接口只出现一次（两张表里各写一遍，以后改了一处漏一处）。"""
    _documented_rows()
