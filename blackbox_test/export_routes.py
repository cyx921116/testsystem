# -*- coding: utf-8 -*-
"""导出三个角色（终端 / 厂内 Hub / 云端汇总）的路由表：routes_main.json / routes_hub.json / routes_cloud.json。

黑盒汇总（aggregate.py）拿这三份表算接口覆盖率：应用新增或删除接口后要重新导出，否则覆盖率会失真
（漏掉的新接口不算「未覆盖」，已删的接口一直挂在「未覆盖」里）。

在独立进程里做：配置与数据目录全部指到临时目录（不碰本机真实数据目录），只构建应用对象、不启动服务、
不监听自动发现端口。运行（仓库根目录）：

    .venv/Scripts/python.exe blackbox_test/export_routes.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent
REPO = next(root for root in BB_DIR.parents if (root / "src" / "main.py").is_file() and (root / "pyproject.toml").is_file())
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def walk(routes, prefix: str = ""):
    """递归展开路由表，产出 (方法, 完整路径)。

    FastAPI 这版把 include_router 进来的路由放在 _IncludedRouter 里，应用顶层路由表里看不到，要往下钻；
    挂载的静态目录（Mount）没有 methods，跳过。
    """
    for route in routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path and methods:
            for method in methods:
                if method in METHODS:
                    yield method, prefix + path
            continue
        if type(route).__name__ == "_IncludedRouter":
            inner_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            yield from walk(route.original_router.routes, prefix + inner_prefix)
            continue
        sub = getattr(route, "routes", None)
        if sub is not None:
            yield from walk(sub, prefix)


def export(app) -> list[dict]:
    """应用 → 路由表条目（只收 /api 下的接口；一个接口一条，按路径、方法排序）。"""
    operations = sorted({(path, method) for method, path in walk(app.routes) if path.startswith("/api")})
    return [{"path": path, "methods": method} for path, method in operations]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="bb-routes-"))
    # 必须在导入应用之前设好：终端应用在导入时就按这些变量定位数据目录
    os.environ["TESTSYSTEM_CONFIG"] = str(tmp / "testsystem.conf")
    os.environ["TESTSYSTEM_DATA_DIR"] = str(tmp / "data")
    os.environ["TESTSYSTEM_HUB_DISCOVERY"] = "false"
    os.environ["TESTSYSTEM_HUB_ENABLED"] = "false"
    sys.path.insert(0, str(REPO / "src"))
    try:
        from testsystem.app import app as terminal_app
        from testsystem.hub.app import create_app
        from testsystem.hub.database import HubDatabase
        from testsystem.hub.storage import ArtifactStorage

        def service(role: str):
            root = tmp / role
            root.mkdir()
            return create_app(
                HubDatabase(root / "hub.db"),
                storage=ArtifactStorage(root / "artifacts"),
                role=role,
                sites_dir=root / "sites",
                firmware_root=root / "firmware",
                uplink_autostart=False,
                discovery_port=0,
            )

        apps = {
            "routes_main.json": terminal_app,
            "routes_hub.json": service("hub"),
            "routes_cloud.json": service("cloud"),
        }
        changed = []
        for name, app in apps.items():
            table = export(app)
            target = BB_DIR / name
            old = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
            if old != table:
                target.write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                before = len(old) if old is not None else 0
                changed.append(f"{name}: {before} → {len(table)} 个接口")
            print(f"{name}: {len(table)} 个接口")
        for line in changed:
            print("已更新", line)
        if not changed:
            print("三份路由表都与当前应用一致")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
