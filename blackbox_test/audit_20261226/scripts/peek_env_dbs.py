"""只读查看黑盒崩溃环境的库，定位 sync_chain SC-065 与 regression RG-001 的原因。"""
from __future__ import annotations

import pathlib
import sqlite3
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8")


def open_ro(path: pathlib.Path):
    if not path.exists():
        print("   (missing)", path)
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def rows(conn, cursor, limit=40):
    if conn is None:
        return
    data = [dict(r) for r in cursor.fetchall()]
    for r in data[:limit]:
        print("  ", {k: (str(v)[:60] if v is not None else None) for k, v in r.items()})
    conn.close()


envs = AUDIT / "envs"
print("envs:", sorted(p.name for p in envs.iterdir()))

t2 = envs / "sc_t2" / "testsystem.db"
print("\n== sc_t2 reports (latest 12)")
rows(open_ro(t2), open_ro(t2).execute("SELECT id, report_no, sn, station, deleted_at FROM reports ORDER BY id DESC LIMIT 12"))
print("\n== sc_t2 reports by station/deleted")
rows(open_ro(t2), open_ro(t2).execute("SELECT station, deleted_at IS NOT NULL AS del, COUNT(*) c FROM reports GROUP BY station, del"))
hub = envs / "sc_hub" / "hub.db"
print("\n== hub reports SC-E2")
rows(open_ro(hub), open_ro(hub).execute("SELECT report_no, sn, station_code, deleted_at FROM reports WHERE station_code='SC-E2' ORDER BY rowid DESC LIMIT 15"))
print("\n== hub reports by station/deleted")
rows(open_ro(hub), open_ro(hub).execute("SELECT station_code, deleted_at IS NOT NULL AS del, COUNT(*) c FROM reports GROUP BY station_code, del"))

rg_t1 = envs / "rg_t1" / "testsystem.db"
print("\n== rg_t1 sync_state")
rows(open_ro(rg_t1), open_ro(rg_t1).execute("SELECT * FROM sync_state"))
print("\n== rg_t1 products")
rows(open_ro(rg_t1), open_ro(rg_t1).execute("SELECT code, name, source, enabled FROM products ORDER BY code"), 40)
rg_hub = envs / "rg_hub" / "hub.db"
print("\n== rg_hub products")
rows(open_ro(rg_hub), open_ro(rg_hub).execute("SELECT code, name, enabled, updated_at FROM products ORDER BY code"), 40)
print("\n== rg_hub master_revision")
rows(open_ro(rg_hub), open_ro(rg_hub).execute("SELECT * FROM master_revision"))
print("\n== rg_hub devices")
rows(open_ro(rg_hub), open_ro(rg_hub).execute("SELECT id, station_code, device_id, enabled, last_seen_at FROM devices"))
print("\n== rg_hub master_changes (last 12)")
rows(open_ro(rg_hub), open_ro(rg_hub).execute("SELECT * FROM master_changes ORDER BY rowid DESC LIMIT 12"))
