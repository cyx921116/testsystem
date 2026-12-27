"""修复验收：422 不回显输入（终端 + Hub）、云端 overview totals.master、种子账号时间戳。

不起服务：直接建 app 对象用 TestClient 打请求，库落在临时目录。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.stdout.reconfigure(encoding="utf-8")

TMP = pathlib.Path(tempfile.mkdtemp(prefix="audit-fixverify-"))
CFG = TMP / "audit.toml"
CFG.write_text("", encoding="utf-8")
os.environ["TESTSYSTEM_CONFIG"] = str(CFG)
os.environ["TESTSYSTEM_DATA_DIR"] = str(TMP / "data")
os.environ.setdefault("TESTSYSTEM_HUB_DISCOVERY", "false")
os.environ.setdefault("TESTSYSTEM_HUB_ENABLED", "false")
os.environ.setdefault("TESTSYSTEM_NO_BROWSER", "1")

results = []


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:500]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:380])


def main():
    # ---------- 终端：422 不回显 ----------
    from testsystem.app import app as terminal_app
    from fastapi.testclient import TestClient

    c = TestClient(terminal_app)
    r = c.post("/api/auth/login", json={"username": "admin", "password": "x" * 300})
    body = r.json()
    text = json.dumps(body, ensure_ascii=False)
    record("V1 终端登录 422 不含口令明文", r.status_code == 422 and ("x" * 300) not in text and all("input" not in item for item in body.get("detail", []) if isinstance(item, dict)),
           "422 且 detail 无 input 字段", f"{r.status_code} {text[:220]}")
    # 终端正常登录由 pytest 回归覆盖（此脚本未初始化终端库），这里只验 422 行为

    # ---------- Hub：422 不回显 + 种子账号时间戳 ----------
    from testsystem.hub.database import HubDatabase
    hub_db = HubDatabase(TMP / "hub.db")
    hub_db.initialize()   # 建 Hub 库结构并预置 admin/operator 种子账号
    row = hub_db.one("SELECT username, updated_at, created_at FROM terminal_accounts WHERE username = 'admin'")
    record("V3 种子账号时间戳是固定早时刻（不再晚于任何真实终端）",
           row is not None and str(row["updated_at"]) == "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z",
           dict(row) if row else None)

    from testsystem.hub.app import create_app

    hub_app = create_app(role="hub", database=hub_db, storage=None, uplink_autostart=False, discovery_port=0)
    h = TestClient(hub_app)
    token = h.post("/api/auth/login", json={"username": "admin", "password": "admin" + "123"}).cookies
    r = h.put("/api/hub/terminal-users/admin/password", json={"password": "sh"}, cookies=token)
    body = r.json()
    text = json.dumps(body, ensure_ascii=False)
    record("V4 Hub 终端账号改密 422 不含口令明文", r.status_code == 422 and ('"sh"' not in text or "input" not in text) and all("input" not in item for item in body.get("detail", []) if isinstance(item, dict)),
           "422 且 detail 无 input", f"{r.status_code} {text[:220]}")

    # ---------- 云端 overview totals.master ----------
    cloud_app = create_app(role="cloud", database=hub_db, storage=None, uplink_autostart=False, discovery_port=0)
    cc = TestClient(cloud_app)
    r = cc.post("/api/auth/login", json={"username": "admin", "password": "admin" + "123"})
    r = cc.get("/api/hub/overview")
    body = r.json()
    totals = body.get("totals") or {}
    record("V5 云端 overview totals 含 master 合计", r.status_code == 200 and isinstance(totals.get("master"), dict)
           and all(key in totals["master"] for key in ("flows", "products", "stations", "latest_revision")),
           "totals.master.{flows,products,stations,latest_revision}", json.dumps(totals, ensure_ascii=False)[:240])

    (REPO / "blackbox_test" / "audit_20261226" / "out" / "fix_verify.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
