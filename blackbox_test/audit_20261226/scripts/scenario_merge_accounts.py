"""场景 3：merge_latest「最新修改优先」对账号口令的影响。

 D1 Hub 上把终端账号 admin 的口令改成强口令，终端 T1 同步后用强口令登录
 D2 一台全新终端 T2（默认口令、时间戳最新）接入同一个 Hub —— T1 的 admin 口令会不会被「合并」回默认口令？
 D3 全新终端接入时，T1 上已登录的会话是否被踢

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
STRONG = "FleetAdmin" + "#2026"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:300])


def try_login(base, username, secret):
    return Client(base, "scenario3").login(username, secret)[0]


def connect(client, base, station):
    s, body, _ = client.put("/api/hub/config", {"enabled": True, "url": base, "station_code": station, "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
    s2, body2, _ = client.post("/api/hub/test")
    return s, s2


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        hub = Env("merge_hub", 8891, 8821, 8822, role="hub"); hub.start(); envs.append(hub)
        t1 = Env("merge_t1", 8892, 8823, 8824); t1.start(); envs.append(t1)
        h = Client(hub.base_url, "scenario3", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        for code in ("D-ST1", "D-ST2"):
            h.post("/api/mes/stations", {"code": code, "name": code})
        a = Client(t1.base_url, "scenario3"); a.login("admin", DEFAULT_ADMIN)
        print("T1 connect", connect(a, hub.base_url, "D-ST1"))
        time.sleep(4)
        # D1：Hub 控制台把终端账号 admin 改成强口令
        s, body, _ = h.put("/api/hub/terminal-users/admin/password", {"password": STRONG})
        print("Hub 改终端账号 admin 口令", s, str(body)[:100])
        time.sleep(12)
        strong_t1 = try_login(t1.base_url, "admin", STRONG)
        default_t1 = try_login(t1.base_url, "admin", DEFAULT_ADMIN)
        record("D1 Hub 上改的终端账号口令已下发到 T1", strong_t1 == 200 and default_t1 != 200, "T1 用强口令可登录、默认口令不可", f"强口令 -> {strong_t1}；默认口令 -> {default_t1}")
        a = Client(t1.base_url, "scenario3"); a.login("admin", STRONG)   # T1 admin 会话

        # D2：全新终端 T2（默认口令）接入
        t2 = Env("merge_t2", 8893, 8825, 8826); t2.start(); envs.append(t2)
        b = Client(t2.base_url, "scenario3"); b.login("admin", DEFAULT_ADMIN)
        print("T2 connect", connect(b, hub.base_url, "D-ST2"))
        time.sleep(14)
        strong_after = try_login(t1.base_url, "admin", STRONG)
        default_after = try_login(t1.base_url, "admin", DEFAULT_ADMIN)
        record("D2-a 新终端接入后，T1 的 admin 口令不应被改回默认口令", default_after != 200, "默认口令不应能登录 T1 admin", f"接入新终端后 T1：默认口令 -> {default_after}；强口令 -> {strong_after}")
        strong_t2 = try_login(t2.base_url, "admin", STRONG)
        record("D2-b 新终端 T2 应拿到 Hub 上设的强口令", strong_t2 == 200, "T2 用强口令可登录", f"T2 强口令 -> {strong_t2}；T2 默认口令 -> {try_login(t2.base_url, 'admin', DEFAULT_ADMIN)}")
        s_a = a.get("/api/auth/me")[0]
        record("D3 新终端接入不应踢掉 T1 已登录的会话", s_a == 200, "200", f"GET /api/auth/me(T1) -> {s_a}")
        h_users = h.get("/api/hub/terminal-users")[1]
        print("Hub 终端账号", [(u.get("username"), u.get("revision"), u.get("updated_at")) for u in (h_users if isinstance(h_users, list) else [])])
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_merge_accounts.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
