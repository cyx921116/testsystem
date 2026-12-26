"""只读还原 scenario_merge_latest 第二次运行 B 组的时序（Hub / t1 / t2 三个库，mode=ro）。"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
KEY = "ML-CONF-B"


def open_ro(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def show(title, rows, keys):
    print(f"  {title}: {len(rows)} 行")
    for r in rows:
        print("     ", {k: (str(r[k])[:70] if r[k] is not None else None) for k in keys if k in r.keys()})


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    for name in ("ml_hub", "ml_t1", "ml_t2"):
        path = AUDIT / "envs" / name / "testsystem.db"
        print(f"== {name}: {path.exists()}")
        if not path.exists():
            continue
        conn = open_ro(path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "mes_products" in tables:
            show("mes_products", conn.execute("SELECT * FROM mes_products").fetchall(),
                 ("code", "name", "updated_at", "hub_revision", "sync_state", "sync_mode", "source"))
        if "products" in tables:
            show("hub products", conn.execute("SELECT * FROM products").fetchall(),
                 ("code", "name", "revision", "updated_at", "client_updated_at"))
        if "changes" in tables:
            rows = conn.execute("SELECT * FROM changes ORDER BY revision").fetchall()
            picked = []
            for r in rows:
                payload = r["payload_json"] if "payload_json" in r.keys() else ""
                if KEY in str(payload) or KEY in str(r["entity_key"] if "entity_key" in r.keys() else ""):
                    try:
                        name = json.loads(payload).get("name")
                    except Exception:  # noqa: BLE001
                        name = "?"
                    picked.append({**dict(r), "_name": name})
            show("changes", picked, ("revision", "entity", "entity_key", "op", "_name", "created_at"))
        for table, order in (("sync_conflicts", "id"), ("sync_outbox", "id"), ("sync_errors", "id")):
            if table in tables:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()]
                rows = [r for r in rows if KEY in json.dumps(r, ensure_ascii=False, default=str)]
                for r in rows:
                    for field in ("local_json", "remote_json", "payload_json"):
                        if field in r and r[field]:
                            try:
                                d = json.loads(r[field])
                                r[field] = {"name": d.get("name"), "updated_at": d.get("updated_at")}
                            except Exception:  # noqa: BLE001
                                pass
                show(table, rows, ("id", "kind", "entity", "entity_key", "local_json", "remote_json", "payload_json", "base_revision", "revision", "created_at", "acked_at", "resolved_at", "resolution", "attempts", "last_error"))
        conn.close()


if __name__ == "__main__":
    main()
