"""把既有黑盒框架（bb_common + scripts + 路由基线 + aggregate）复制到审计目录，REPO 指回真实仓库。

目的：重跑 14 个黑盒模块时，结果与环境全部落在 blackbox_test/audit_20261226/ 下，
不覆盖 blackbox_test/results、blackbox_test/envs 里的历史数据。
同时按当前代码重新导出路由覆盖基线 routes_{main,hub,cloud}.json（旧基线是 12-23 的）。
"""
from __future__ import annotations

import json
import pathlib
import shutil

HERE = pathlib.Path(__file__).resolve().parent
AUDIT = HERE.parent
BB = AUDIT.parent
REPO = BB.parent

copied = 0
for item in sorted((BB / "scripts").glob("*.py")):
    if item.name.startswith("annotate_"):
        continue
    target = HERE / item.name
    shutil.copyfile(item, target)
    copied += 1

common = (BB / "bb_common.py").read_text(encoding="utf-8")
old = "REPO = Path(__file__).resolve().parent.parent"
assert common.count(old) == 1, "bb_common.py 的 REPO 定义变了，先核对再改"
common = common.replace(old, f'REPO = Path(r"{REPO}")')
old_bb = "BB_DIR = REPO / \"blackbox_test\""
assert common.count(old_bb) == 1, "bb_common.py 的 BB_DIR 定义变了，先核对再改"
common = common.replace(old_bb, f'BB_DIR = Path(r"{AUDIT}")')
(HERE.parent / "bb_common.py").write_text(common, encoding="utf-8")
shutil.copyfile(BB / "aggregate.py", AUDIT / "aggregate.py")
for name in ("results", "envs", "out", "logs"):
    (AUDIT / name).mkdir(parents=True, exist_ok=True)

# 路由基线：从本轮导出的 OpenAPI 生成（与旧 routes_*.json 同形：path + 逗号分隔 methods）
for role, table in (("terminal", "main"), ("hub", "hub"), ("cloud", "cloud")):
    spec = json.loads((AUDIT / "out" / f"openapi_{role}.json").read_text(encoding="utf-8"))
    rows = []
    for path, item in spec["paths"].items():
        methods = sorted(m.upper() for m in item if m in ("get", "post", "put", "patch", "delete"))
        if methods:
            rows.append({"path": path, "methods": ",".join(methods)})
    (AUDIT / f"routes_{table}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(table, len(rows), "routes")
print("scripts copied:", copied, "->", HERE)
