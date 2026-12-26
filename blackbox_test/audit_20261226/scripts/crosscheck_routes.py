"""路由遍历（app.routes 递归展开 _IncludedRouter）与 OpenAPI paths 交叉核对，只读。"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

AUDIT = pathlib.Path(__file__).resolve().parent.parent
REPO = AUDIT.parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="audit-routes-"))
CFG = TMP / "audit.toml"
CFG.write_text("", encoding="utf-8")
os.environ["TESTSYSTEM_CONFIG"] = str(CFG)
os.environ["TESTSYSTEM_DATA_DIR"] = str(TMP / "data")
os.environ.setdefault("TESTSYSTEM_HUB_DISCOVERY", "false")
os.environ.setdefault("TESTSYSTEM_HUB_ENABLED", "false")
sys.path.insert(0, str(REPO / "src"))

from testsystem.app import app as terminal_app  # noqa: E402
from testsystem import database  # noqa: E402

db = database.Database(TMP / "hub.db")
db.initialize()
from testsystem.hub.app import create_app  # noqa: E402


def walk(routes, prefix=""):
    for r in routes:
        path = getattr(r, "path", None)
        methods = getattr(r, "methods", None)
        if path and methods:
            for m in sorted(methods):
                if m not in ("HEAD", "OPTIONS"):
                    yield f"{m} {prefix}{path}"
            continue
        if type(r).__name__ == "_IncludedRouter":
            inner_prefix = getattr(getattr(r, "include_context", None), "prefix", "") or ""
            yield from walk(r.original_router.routes, prefix + inner_prefix)
            continue
        sub = getattr(r, "routes", None)
        if sub is not None:
            yield from walk(sub, prefix)


hub_app = create_app(role="hub", database=db, storage=None, uplink_autostart=False, discovery_port=0)
cloud_app = create_app(role="cloud", database=db, storage=None, uplink_autostart=False, discovery_port=0)
for role, app in (("terminal", terminal_app), ("hub", hub_app), ("cloud", cloud_app)):
    walked = {x for x in walk(app.routes) if " /api" in f" {x}" or x.split(" ", 1)[1].startswith("/api")}
    walked = {x for x in walked if x.split(" ", 1)[1].startswith("/api")}
    spec = json.loads((AUDIT / "out" / f"openapi_{role}.json").read_text(encoding="utf-8"))
    spec_ops = {f"{m.upper()} {p}" for p, item in spec["paths"].items() for m in item if m in ("get", "post", "put", "patch", "delete")}
    print(role, "walked", len(walked), "openapi", len(spec_ops))
    for x in sorted(walked - spec_ops):
        print("   only in routes:", x)
    for x in sorted(spec_ops - walked):
        print("   only in openapi:", x)
