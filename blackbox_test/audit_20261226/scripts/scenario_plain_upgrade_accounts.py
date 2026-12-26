"""场景 5：「终端先装、Hub 后建、Hub 侧从未改过终端账号」——口令没变，会话是否仍被踢。

 F1 终端先装并登录 admin / operator
 F2 Hub 后建（终端账号用 Hub 默认种子），终端接入
 F3 两个默认账号的会话是否被踢、口令是否仍可用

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


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:300])


def try_login(base, username, secret):
    return Client(base, "scenario5").login(username, secret)[0]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        t = Env("plain_t", 8892, 8841, 8842); t.start(); envs.append(t)
        a = Client(t.base_url, "scenario5"); a.login("admin", DEFAULT_ADMIN)
        o = Client(t.base_url, "scenario5"); o.login("operator", DEFAULT_OP)
        before = a.get("/api/auth/users")[1]
        time.sleep(2)
        hub = Env("plain_hub", 8891, 8843, 8844, role="hub"); hub.start(); envs.append(hub)
        h = Client(hub.base_url, "scenario5", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        h.post("/api/mes/stations", {"code": "F-ST", "name": "F-ST"})
        s, body, _ = a.put("/api/hub/config", {"enabled": True, "url": hub.base_url, "station_code": "F-ST", "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
        s2, body2, _ = a.post("/api/hub/test")
        print("终端接入", s, s2)
        time.sleep(6)
        s_admin = a.get("/api/auth/me")[0]
        s_op = o.get("/api/auth/me")[0]
        record("F3-a Hub 侧没改过任何终端账号，终端接入后 admin 会话不应被踢", s_admin == 200, "200", f"GET /api/auth/me(admin) -> {s_admin}")
        record("F3-b Hub 侧没改过任何终端账号，终端接入后 operator 会话不应被踢", s_op == 200, "200", f"GET /api/auth/me(operator) -> {s_op}")
        la = try_login(t.base_url, "admin", DEFAULT_ADMIN)
        lo = try_login(t.base_url, "operator", DEFAULT_OP)
        record("F3-c 口令没变：原默认口令仍可登录", la == 200 and lo == 200, "200/200", f"admin -> {la}；operator -> {lo}")
        # 同步状态/日志里有没有任何「账号被接管」的提示
        st = a2 = Client(t.base_url, "scenario5"); a2.login("admin", DEFAULT_ADMIN)
        status = a2.get("/api/hub/status")[1]
        text = json.dumps(status, ensure_ascii=False)
        record("F3-d 终端同步状态里能看到「账号已由 Hub 接管」之类的提示", ("账号" in text) or ("account" in text.lower()) or ("user" in text.lower()), "有可追溯提示", text[:300])
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_plain_upgrade_accounts.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
