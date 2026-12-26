"""场景 4：现网升级路径「终端先装、Hub 后建」——终端接入时默认账号的会话与口令。

 E1 终端先装（admin/operator 默认口令，admin 已登录；另有本地独有账号 op_x 已登录）
 E2 Hub 后建，管理员在 Hub「终端账号」里把 admin 口令设为强口令
 E3 终端接入 Hub：admin 会话是否被踢？终端 admin 口令是否被静默换成 Hub 的？本地独有账号会话是否受影响？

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
HUB_SET = "HubSet" + "#1"
LOCAL_OP = "LocalOp" + "#5"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:300])


def try_login(base, username, secret):
    return Client(base, "scenario4").login(username, secret)[0]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        # E1 终端先装
        t = Env("upgrade_t", 8892, 8831, 8832); t.start(); envs.append(t)
        a = Client(t.base_url, "scenario4")
        a.login("admin", DEFAULT_ADMIN)
        a.post("/api/auth/users", {"username": "op_x", "display_name": "本地操作工", "role": "operator", "password": LOCAL_OP, "features": ["production"]})
        x = Client(t.base_url, "scenario4"); x.login("op_x", LOCAL_OP)
        time.sleep(2)
        # E2 Hub 后建，并把终端账号 admin 设为强口令
        hub = Env("upgrade_hub", 8891, 8833, 8834, role="hub"); hub.start(); envs.append(hub)
        h = Client(hub.base_url, "scenario4", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        h.post("/api/mes/stations", {"code": "E-ST", "name": "E-ST"})
        s, body, _ = h.put("/api/hub/terminal-users/admin/password", {"password": HUB_SET})
        print("Hub 设终端账号 admin 口令", s, str(body)[:80])
        # E3 终端接入
        s, body, _ = a.put("/api/hub/config", {"enabled": True, "url": hub.base_url, "station_code": "E-ST", "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
        s2, body2, _ = a.post("/api/hub/test")
        print("终端接入", s, s2)
        time.sleep(5)
        s_admin = a.get("/api/auth/me")[0]
        s_op = x.get("/api/auth/me")[0]
        record("E3-a 终端接入 Hub 不应把已登录的 admin 踢下线", s_admin == 200, "200", f"GET /api/auth/me(admin) -> {s_admin}")
        own = try_login(t.base_url, "admin", DEFAULT_ADMIN)
        replaced = try_login(t.base_url, "admin", HUB_SET)
        record("E3-b 终端 admin 原口令在接入后仍应有效（或至少明确提示口令已由 Hub 接管）", own == 200 or replaced != 200,
               "原口令仍可登录，或口令未被替换", f"原默认口令 -> {own}；Hub 上设的口令 -> {replaced}")
        record("E3-c 本地独有账号 op_x 的会话不受影响", s_op == 200, "200", f"GET /api/auth/me(op_x) -> {s_op}")
        op_own = try_login(t.base_url, "op_x", LOCAL_OP)
        record("E3-d 本地独有账号 op_x 仍可登录", op_own == 200, "200", op_own)
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_upgrade_accounts.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
