"""只读查看黑盒崩溃环境的库（每条 SQL 都内联字面量）。"""
from __future__ import annotations

import contextlib
import pathlib
import sqlite3
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8")


@contextlib.contextmanager
def ro(path: pathlib.Path):
    if not path.exists():
        print(f"   (missing) {path}")
        yield None
        return
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def show(cur, label, limit=40, width=70):
    if cur is None:
        return
    data = [dict(r) for r in cur.fetchall()]
    print(f"\n== {label} ({len(data)} rows)")
    for r in data[:limit]:
        print("  ", {k: (str(v)[:width] if v is not None else None) for k, v in r.items()})


rg_t1 = AUDIT / "envs" / "rg_t1" / "testsystem.db"
rg_hub = AUDIT / "envs" / "rg_hub" / "hub.db"
with ro(rg_t1) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"), "rg_t1 tables", 90, 40)
with ro(rg_t1) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM mes_products LIMIT 40"), "rg_t1 mes_products")
with ro(rg_t1) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM mes_stations LIMIT 20"), "rg_t1 mes_stations", width=40)
with ro(rg_hub) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"), "rg_hub tables", 90, 40)
with ro(rg_hub) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM products LIMIT 40"), "rg_hub products")
with ro(rg_hub) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM master_revision"), "rg_hub master_revision")
with ro(rg_hub) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM master_changes ORDER BY revision"), "rg_hub master_changes", 20, 90)
with ro(rg_hub) as c:
    with contextlib.suppress(sqlite3.Error):
        show(c.execute("SELECT * FROM devices"), "rg_hub devices", 20, 40)
