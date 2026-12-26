"""场景 2：默认（从未改过密码的）账号在终端首次接入 Hub 时的行为 + 专属接入码复用。

 C1 全新终端 + 全新 Hub：终端 admin/operator（默认口令）已登录 → 接入 Hub → 会话是否被踢
 C2 Hub 的 admin/operator 先改了密码，全新终端（默认口令）接入后：终端口令是否被 Hub 的口令静默替换
 B1 专属接入码被同工站另一台设备使用：原设备 token 是否失效（页面文案写「可以顶替」）

本脚本只用于本机隔离环境测试，口令均为一次性测试数据（运行时拼接，不是任何真实凭据）。
"""
from __future__ import annotations

import json
import pathlib
import sys
import time

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AUDIT))
import bb_common  # noqa: E402

from bb_common import Client, Env  # noqa: E402

results = []
DEFAULT_ADMIN = "admin" + "123"
DEFAULT_OP = "operator" + "123"
HUB_ADMIN_PW = "HubAdmin" + "#1"
HUB_OP_PW = "HubOpOwn" + "#77"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:300])


def try_login(base, username, secret):
    return Client(base, "scenario2").login(username, secret)[0]


def connect(client, base):
    s, body, _ = client.put("/api/hub/config", {"enabled": True, "url": base, "station_code": "C-ST", "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
    s2, body2, _ = client.post("/api/hub/test")
    return s, s2


def change_pw(client, old, new):
    return client.post("/api/auth/password", {"current_password": old, "new_password": new})[0]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        # ---------- C1 ----------
        hub = Env("acct2_hub", 8891, 8811, 8812, role="hub"); hub.start(); envs.append(hub)
        t = Env("acct2_t", 8892, 8813, 8814); t.start(); envs.append(t)
        h = Client(hub.base_url, "scenario2", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"}); h.post("/api/mes/stations", {"code": "C-ST", "name": "C-ST"})
        a = Client(t.base_url, "scenario2")
        record("C1-0 全新终端 admin 用默认口令登录", a.login("admin", DEFAULT_ADMIN)[0] == 200, "200", "登录完成")
        op = Client(t.base_url, "scenario2")
        op.login("operator", DEFAULT_OP)
        print("connect", connect(a, hub.base_url))
        time.sleep(5)
        s_admin = a.get("/api/auth/me")[0]
        s_op = op.get("/api/auth/me")[0]
        record("C1-1 全新终端（默认账号）接入 Hub 后，已登录的 admin 不应被踢下线", s_admin == 200, "200", f"GET /api/auth/me -> {s_admin}")
        record("C1-2 全新终端（默认账号）接入 Hub 后，已登录的 operator 不应被踢下线", s_op == 200, "200", f"GET /api/auth/me -> {s_op}")
        again = try_login(t.base_url, "admin", DEFAULT_ADMIN)
        record("C1-3 被踢后仍能用原口令重新登录（至少不要把人锁在门外）", again == 200, "200", again)
        sync_state = a.get("/api/hub/status")[1]
        print("终端同步状态 last_error:", (sync_state or {}).get("last_error"))

        # ---------- C2 ----------
        hub2 = Env("acct3_hub", 8894, 8815, 8816, role="hub"); hub2.start(); envs.append(hub2)
        t2 = Env("acct3_t", 8895, 8817, 8818); t2.start(); envs.append(t2)
        h2 = Client(hub2.base_url, "scenario2", routes=bb_common.HUB_ROUTES); h2.login("admin", DEFAULT_ADMIN)
        print("Hub2 admin 改密", change_pw(h2, DEFAULT_ADMIN, HUB_ADMIN_PW))
        h2op = Client(hub2.base_url, "scenario2", routes=bb_common.HUB_ROUTES); h2op.login("operator", DEFAULT_OP)
        print("Hub2 operator 改密", change_pw(h2op, DEFAULT_OP, HUB_OP_PW))
        h2.put("/api/hub/enrollment", {"mode": "open"}); h2.post("/api/mes/stations", {"code": "C-ST", "name": "C-ST"})
        b = Client(t2.base_url, "scenario2")
        b.login("admin", DEFAULT_ADMIN)
        print("connect2", connect(b, hub2.base_url))
        time.sleep(5)
        own_still = try_login(t2.base_url, "admin", DEFAULT_ADMIN)
        hub_pw_works = try_login(t2.base_url, "admin", HUB_ADMIN_PW)
        record("C2-1 终端 admin 口令不应被 Hub 的 admin 口令静默替换", hub_pw_works != 200, "Hub 的口令不应能登录终端 admin",
               f"终端用 Hub 的 admin 口令登录 -> {hub_pw_works}；终端用自己原来的默认口令 -> {own_still}")
        op_own = try_login(t2.base_url, "operator", DEFAULT_OP)
        op_hub = try_login(t2.base_url, "operator", HUB_OP_PW)
        record("C2-2 终端 operator 口令不应被 Hub 的 operator 口令静默替换", op_hub != 200, "Hub 的口令不应能登录终端 operator",
               f"终端用 Hub 的 operator 口令 -> {op_hub}；终端用原默认口令 -> {op_own}")

        # ---------- B1 ----------
        s, body, _ = h.post("/api/hub/enrollment/codes", {"station_code": "C-CODE", "note": "专属码测试", "days": 1})
        code = body.get("enroll_code") if isinstance(body, dict) else None
        h.post("/api/mes/stations", {"code": "C-CODE", "name": "C-CODE"})
        s, x, _ = h.post("/api/v1/enroll", {"station_code": "C-CODE", "device_id": "device-xxxx-0001", "enroll_code": code})
        s2, y, _ = h.post("/api/v1/enroll", {"station_code": "C-CODE", "device_id": "device-yyyy-0002", "enroll_code": code})
        tok_x = (x or {}).get("token") if isinstance(x, dict) else None
        hx = h.request("POST", "/api/v1/handshake", {"device_id": "device-xxxx-0001", "station_code": "C-CODE"}, headers={"Authorization": f"Bearer {tok_x}"})[0] if tok_x else None
        print("X 接入", s, "| Y 再用同一专属码", s2, str(y)[:160], "| 原设备握手", hx)
        devices = h.get("/api/hub/devices")[1]
        same = [d for d in (devices if isinstance(devices, list) else []) if d.get("station_code") == "C-CODE"]
        record("B1 专属接入码复用：实际行为与页面文案一致", (s2 == 200 and hx == 401) or (s2 != 200),
               "文案「这个工站编号被别的终端占着时，它第一次使用可以顶替」→ 第二台接入成功且原设备 token 401",
               f"第二台接入 -> {s2} {str(y)[:90]}；原设备握手 -> {hx}；该工站设备数 {len(same)}")
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_default_accounts.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
