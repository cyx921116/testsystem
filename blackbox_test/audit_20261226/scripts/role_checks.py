"""工程师角色在终端上的写权限收紧检查（数据同步页相关接口）+ 起一个全新 Hub 供控制台角色巡检。

用法：python role_checks.py terminal <baseUrl>    # 对运行中的终端实例做工程师写权限检查
      python role_checks.py hub                   # 起全新 Hub（8895）、建工程师/操作工账号、停掉前保持 90 秒
口令均为运行时拼接的一次性测试数据。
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

DEFAULT_ADMIN = "admin" + "123"
ROLE_PW = "Ui" + "Role#2026"
results = []


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:400]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:330])


def terminal_checks(base):
    e = Client(base, "eng")
    print("engineer login", e.login("ui_engineer", ROLE_PW)[0])
    s, b, _ = e.put("/api/hub/config", {"enabled": False})
    record("E1 工程师不能修改数据同步配置（接口注明仅管理员）", s == 403, "403", f"{s} {json.dumps(b, ensure_ascii=False)[:160]}")
    s, b, _ = e.put("/api/flasher/config", {"backend": "simulator", "config": {"step_delay_ms": 20}})
    record("E2 工程师可以保存烧录器配置（工程师默认含固件烧录功能）", s == 200, "200", f"{s} {json.dumps(b, ensure_ascii=False)[:120]}")
    s, b, _ = e.put("/api/flasher/profiles", {"default": "sim", "profiles": [{"name": "sim", "backend": "simulator", "config": {"step_delay_ms": 20}}]})
    record("E3 工程师可以保存烧录通道", s == 200, "200", f"{s} {json.dumps(b, ensure_ascii=False)[:120]}")
    o = Client(base, "op")
    print("operator login", o.login("ui_operator", ROLE_PW)[0])
    for label, method, path, payload in (
        ("O1 操作工不能改烧录器配置", "PUT", "/api/flasher/config", {"backend": "simulator", "config": {}}),
        ("O2 操作工不能提交烧录任务", "POST", "/api/flash-jobs", {"items": [{"firmware": "x.bin"}]}),
        ("O3 操作工不能改系统设置", "PUT", "/api/settings", {"daily_target": 1}),
        ("O4 操作工不能建账号", "POST", "/api/auth/users", {"username": "hack_by_op", "display_name": "x", "role": "admin", "password": "abcdefg12345"}),
        ("O5 操作工不能删报告", "DELETE", "/api/reports/NOPE-1", None),
    ):
        s, b, _ = o.request(method, path, payload)
        record(label, s == 403, "403", f"{method} {path} -> {s} {json.dumps(b, ensure_ascii=False)[:120]}")


def hub_for_sweep():
    hub = Env("role_hub", 8895, 8893, 8894, role="hub")
    hub.start()
    h = Client(hub.base_url, "roles", routes=bb_common.HUB_ROUTES)
    print("hub admin login", h.login("admin", DEFAULT_ADMIN)[0])
    for username, display, role in (("ui_engineer", "巡检工程师", "engineer"), ("ui_operator", "巡检操作工", "operator")):
        s, b, _ = h.post("/api/auth/users", {"username": username, "display_name": display, "role": role, "password": ROLE_PW})
        print(username, s, json.dumps(b, ensure_ascii=False)[:200])
    print("HUB_READY", hub.base_url, flush=True)
    time.sleep(240)
    hub.stop()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1] == "hub":
        hub_for_sweep()
        return
    terminal_checks(sys.argv[2])
    (AUDIT / "out" / "scenario_role_checks.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
