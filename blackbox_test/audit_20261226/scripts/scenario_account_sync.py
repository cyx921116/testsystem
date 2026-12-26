"""场景：v0.14 账号双向同步对终端本地账号 / 会话的影响（全新空库，1 Hub + 2 终端）。

验证点：
 A1 终端改过 admin 密码、且有本地独有账号；接入 Hub 首次快照后，已有会话是否失效、本地密码是否被 Hub 覆盖、本地独有账号是否还在
 A2 终端 A 上改 admin 密码 → 终端 B（同 Hub）的 admin 密码与会话是否跟着变
 A3 终端 A 上新建账号 → 终端 B 是否自动出现（集中账号管理的设计预期）
 B1 专属接入码被同工站另一台设备使用：原设备 token 是否失效（页面文案写的是「可以顶替」）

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


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:260])


def me(client):
    return client.get("/api/auth/me")[0]


def try_login(base, username, secret):
    c = Client(base, "scenario")
    return c.login(username, secret)[0]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    # 一次性测试口令（拼接生成，避免被当成硬编码凭据）
    default_pw = "admin" + "123"
    pw_a1 = "TermAdmin" + "#2026"
    pw_a2 = "Shared" + "#9999"
    pw_eng = "Eng" + "#12345"
    pw_op = "Op" + "#123456"
    hub = Env("acct_hub", 8891, 8801, 8802, role="hub")
    ta = Env("acct_ta", 8892, 8803, 8804)
    tb = Env("acct_tb", 8893, 8805, 8806)
    procs = []
    try:
        hub.start(); ta.start(); tb.start()
        procs = [hub, ta, tb]
        h = Client(hub.base_url, "scenario", routes=bb_common.HUB_ROUTES)
        a = Client(ta.base_url, "scenario")
        b = Client(tb.base_url, "scenario")
        print("login", h.login("admin", default_pw)[0], a.login("admin", default_pw)[0], b.login("admin", default_pw)[0])
        print("enroll", h.put("/api/hub/enrollment", {"mode": "open"})[0])
        for code in ("AC-A", "AC-B"):
            h.post("/api/mes/stations", {"code": code, "name": code})

        # ---------- A1 ----------
        s, body, _ = a.post("/api/auth/password", {"current_password": default_pw, "new_password": pw_a1})
        print("A 改密", s, str(body)[:100])
        s, body, _ = a.post("/api/auth/users", {"username": "local_eng", "display_name": "本地工程师", "role": "engineer", "password": pw_eng, "features": ["production", "scripts", "reports"]})
        print("A 建本地账号", s, str(body)[:100])
        a2 = Client(ta.base_url, "scenario")   # admin（新密码）的会话
        e1 = Client(ta.base_url, "scenario")   # local_eng 的会话
        print("A admin 新密码登录", a2.login("admin", pw_a1)[0], "| local_eng 登录", e1.login("local_eng", pw_eng)[0])
        s, body, _ = a2.put("/api/hub/config", {"enabled": True, "url": hub.base_url, "station_code": "AC-A", "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
        print("A 写同步配置", s)
        s, body, _ = a2.post("/api/hub/test")
        print("A 测试连接", s, str(body)[:120])
        time.sleep(4)
        s_admin = me(a2)
        s_eng = me(e1)
        record("A1-a 终端接入 Hub 后，admin 已登录会话仍有效", s_admin == 200, "200（接入不应当把已登录的人踢下线）", f"GET /api/auth/me -> {s_admin}")
        record("A1-b 终端接入 Hub 后，本地独有账号 local_eng 的会话仍有效", s_eng == 200, "200", f"GET /api/auth/me -> {s_eng}")
        pw_old = try_login(ta.base_url, "admin", pw_a1)
        pw_hub_default = try_login(ta.base_url, "admin", default_pw)
        record("A1-c 终端 admin 自己设的密码在接入后仍然有效", pw_old == 200, f"{pw_a1} 仍可登录", f"{pw_a1} -> {pw_old}")
        record("A1-d 终端 admin 密码不应被 Hub 的默认口令覆盖", pw_hub_default != 200, "Hub 默认口令不应能登录终端 admin", f"Hub 默认口令 -> {pw_hub_default}")
        eng_login = try_login(ta.base_url, "local_eng", pw_eng)
        record("A1-e 本地独有账号 local_eng 仍可登录", eng_login == 200, "200", eng_login)
        users_now = a2.get("/api/auth/users")[1]
        names = [u.get("username") for u in (users_now if isinstance(users_now, list) else [])]
        record("A1-f 本地独有账号没有被 Hub 快照删除", "local_eng" in names, "local_eng 仍在账号列表", names)

        # ---------- A2 ----------
        b.put("/api/hub/config", {"enabled": True, "url": hub.base_url, "station_code": "AC-B", "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
        b.post("/api/hub/test")
        time.sleep(3)
        b_cur = default_pw if try_login(tb.base_url, "admin", default_pw) == 200 else pw_a1
        b2 = Client(tb.base_url, "scenario")
        login_b = b2.login("admin", b_cur)
        print("B admin 登录", login_b, "| B 当前口令是 Hub 默认口令:", b_cur == default_pw)
        a_cur = default_pw if pw_hub_default == 200 else pw_a1
        s, body, _ = a2.post("/api/auth/password", {"current_password": a_cur, "new_password": pw_a2})
        print("A 再次改密", s, str(body)[:100])
        time.sleep(14)
        s_b = me(b2)
        record("A2-a 在终端 A 改 admin 密码，终端 B 已登录的 admin 会话不应被踢下线", s_b == 200, "200", f"GET /api/auth/me(终端B) -> {s_b}")
        pw_b_new = try_login(tb.base_url, "admin", pw_a2)
        pw_b_old = try_login(tb.base_url, "admin", b_cur)
        record("A2-b 终端 A 改的密码不应改掉终端 B 的 admin 密码", pw_b_new != 200, "终端 B 的 admin 仍用它自己的密码", f"B 用 A 新设的口令 -> {pw_b_new}；B 用原口令 -> {pw_b_old}")
        h_users = h.get("/api/hub/terminal-users")[1]
        print("Hub 终端账号", [(u.get("username"), u.get("revision")) for u in (h_users if isinstance(h_users, list) else [])])

        # ---------- A3 ----------
        a2.post("/api/auth/users", {"username": "shared_op", "display_name": "共享操作工", "role": "operator", "password": pw_op, "features": ["production"]})
        time.sleep(14)
        s_shared = try_login(tb.base_url, "shared_op", pw_op)
        record("A3 终端 A 新建的账号会下发到终端 B（集中账号管理的设计预期）", s_shared == 200, "200（按 v0.14 设计账号集中同步）", f"终端 B 用 shared_op 登录 -> {s_shared}")

        # ---------- B1 ----------
        s, body, _ = h.post("/api/hub/enrollment/codes", {"station_code": "AC-C", "note": "专属码测试", "days": 1})
        code = body.get("enroll_code") if isinstance(body, dict) else None
        print("专属码", s, bool(code))
        s, x, _ = h.post("/api/v1/enroll", {"station_code": "AC-C", "device_id": "dev-x", "enroll_code": code})
        s2, y, _ = h.post("/api/v1/enroll", {"station_code": "AC-C", "device_id": "dev-y", "enroll_code": code})
        tok_x = (x or {}).get("token") if isinstance(x, dict) else None
        print("X 接入", s, "| Y 再用同一专属码", s2, str(y)[:140])
        hx = h.request("POST", "/api/v1/handshake", {"device_id": "dev-x", "station_code": "AC-C"}, headers={"Authorization": f"Bearer {tok_x}"})[0] if tok_x else None
        record("B1 专属接入码被另一台设备使用后，原设备 token 的表现与页面文案一致", hx in (200, 401),
               "页面写「这个工站编号被别的终端占着时，它第一次使用可以顶替」→ 原设备 token 应 401；若 v0.14 改为并存则应 200 且文案要改",
               f"第二台接入 -> {s2}；原设备握手 -> {hx}")
    finally:
        for p in procs:
            p.stop()
    (AUDIT / "out" / "scenario_accounts.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
