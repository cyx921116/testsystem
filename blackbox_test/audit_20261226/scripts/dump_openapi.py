"""导出终端 / hub / cloud 三个角色的 OpenAPI 契约（只建 app 对象，不起服务，临时数据目录）。

输出到 blackbox_test/audit_20261226/out/openapi_{terminal,hub,cloud}.json。
用法：PYTHONUTF8=1 .venv/Scripts/python.exe blackbox_test/audit_20261226/scripts/dump_openapi.py
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[3]
OUT = REPO / "blackbox_test" / "audit_20261226" / "out"
OUT.mkdir(parents=True, exist_ok=True)

TMP = pathlib.Path(tempfile.mkdtemp(prefix="audit-openapi-"))
CFG = TMP / "audit.toml"
CFG.write_text("", encoding="utf-8")
os.environ["TESTSYSTEM_CONFIG"] = str(CFG)
os.environ["TESTSYSTEM_DATA_DIR"] = str(TMP / "data")
os.environ.setdefault("TESTSYSTEM_HUB_DISCOVERY", "false")
os.environ.setdefault("TESTSYSTEM_HUB_ENABLED", "false")
os.environ.setdefault("TESTSYSTEM_NO_BROWSER", "1")
sys.path.insert(0, str(REPO / "src"))

from testsystem.app import app as terminal_app  # noqa: E402
from testsystem import database  # noqa: E402

hub_db_path = TMP / "hub.db"
hub_db = database.Database(hub_db_path)
hub_db.initialize()
from testsystem.hub.app import create_app  # noqa: E402

hub_app = create_app(role="hub", database=hub_db, storage=None, uplink_autostart=False, discovery_port=0)
cloud_app = create_app(role="cloud", database=hub_db, storage=None, uplink_autostart=False, discovery_port=0)


def count_ops(spec: dict) -> int:
    methods = ("get", "post", "put", "patch", "delete")
    return sum(1 for item in spec.get("paths", {}).values() for m in item if m in methods)


result = {}
for role, app in (("terminal", terminal_app), ("hub", hub_app), ("cloud", cloud_app)):
    spec = app.openapi()
    (OUT / f"openapi_{role}.json").write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    result[role] = {"ops": count_ops(spec), "schemas": len(spec.get("components", {}).get("schemas", {}))}
    print(role, result[role])

# 路由清单（扁平），与 OpenAPI 对不上时以路由为准做对照
sys.exit(0)
