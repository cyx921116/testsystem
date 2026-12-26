"""场景 7：merge_latest 在「后改的人先推送」时结果是否确定（带时间戳插桩）。

 t1 在 T 时刻改成「T1改」，t2 在 T+1.5s 改成「T2改」（t2 是最后修改）。
 先让 t2 恢复同步并推上去，再让 t1 恢复同步。
 按「最后修改优先」，最终三方都应是「T2改」。重复 ROUNDS 轮看是否稳定。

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
ROUNDS = 3


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:700]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:520])


def row(admin, code):
    _, b, _ = admin.get("/api/mes/products")
    items = b.get("items", []) if isinstance(b, dict) else (b if isinstance(b, list) else [])
    return next((i for i in items if i.get("code") == code), {})


def hub_row(h, code):
    _, b, _ = h.get("/api/hub/master")
    items = b.get("products", []) if isinstance(b, dict) else []
    return next((i for i in items if i.get("code") == code), {})


def brief(d):
    keep = ("name", "updated_at", "client_updated_at", "revision", "hub_revision", "sync_state", "sync_mode", "origin")
    return {k: d.get(k) for k in keep if k in d}


def conflicts(admin):
    _, b, _ = admin.get("/api/hub/conflicts")
    return b if isinstance(b, list) else []


def wait_for(fn, timeout=30.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
        except OSError:
            last = None
        if last:
            return last
        time.sleep(0.5)
    return last


def sync(admin, enabled):
    admin.post("/api/hub/sync-now")
    time.sleep(0.5)
    admin.put("/api/hub/config", {"enabled": enabled})


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        hub = Env("ml2_hub", 8891, 8882, 8883, role="hub"); hub.start(); envs.append(hub)
        t1 = Env("ml2_t1", 8892, 8884, 8885); t1.start(); envs.append(t1)
        t2 = Env("ml2_t2", 8893, 8886, 8887); t2.start(); envs.append(t2)
        h = Client(hub.base_url, "ml2", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        for code in ("M7-ST1", "M7-ST2"):
            h.post("/api/mes/stations", {"code": code, "name": code})
        codes = [f"M7-P{idx}" for idx in range(1, ROUNDS + 1)]
        for code in codes:
            h.post("/api/mes/products", {"code": code, "name": "原始"})
        a = Client(t1.base_url, "ml2"); a.login("admin", DEFAULT_ADMIN)
        b = Client(t2.base_url, "ml2"); b.login("admin", DEFAULT_ADMIN)
        for admin, base, st in ((a, hub.base_url, "M7-ST1"), (b, hub.base_url, "M7-ST2")):
            admin.put("/api/hub/config", {"enabled": True, "url": base, "station_code": st, "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
            admin.post("/api/hub/test")
        wait_for(lambda: all(row(a, c) and row(b, c) for c in codes))
        for admin, base in ((a, t1.base_url), (b, t2.base_url)):
            if admin.get("/api/auth/me")[0] == 401:
                admin.login("admin", DEFAULT_ADMIN)
        for idx, code in enumerate(codes, 1):
            sync(a, False); sync(b, False)
            time.sleep(2)
            a.put(f"/api/mes/products/{code}", {"name": f"R{idx}-T1改(先改)"})
            time.sleep(1.5)
            b.put(f"/api/mes/products/{code}", {"name": f"R{idx}-T2改(后改)"})
            print(f"--- 第 {idx} 轮 {code} | 编辑后 t1={brief(row(a, code))} | t2={brief(row(b, code))}")
            sync(b, True)
            wait_for(lambda: hub_row(h, code).get("name", "").endswith("(后改)"))
            print(f"    t2 先推后 Hub={brief(hub_row(h, code))} | t1={brief(row(a, code))} | t2={brief(row(b, code))}")
            sync(a, True)
            timeline = []
            for tick in range(9):
                time.sleep(2)
                timeline.append((2 * (tick + 1), hub_row(h, code).get("name"), hub_row(h, code).get("revision"), row(a, code).get("name"), len(conflicts(a)), len(conflicts(b))))
            final_hub, final_t1, final_t2 = hub_row(h, code).get("name"), row(a, code).get("name"), row(b, code).get("name")
            print(f"    收敛过程(秒, Hub, rev, t1本地, t1冲突, t2冲突): {timeline}")
            print(f"    最终 Hub={final_hub} | t1={final_t1} | t2={final_t2} | Hub行={brief(hub_row(h, code))}")
            record(f"R{idx} 后改的人(t2)先推送 → 最终应是最后修改的版本", {final_hub, final_t1, final_t2} == {f"R{idx}-T2改(后改)"},
                   "三方都是 T2改(后改)", {"hub": final_hub, "t1": final_t1, "t2": final_t2})
            record(f"R{idx} 三方一致", len({final_hub, final_t1, final_t2}) == 1, "三方同名", {"hub": final_hub, "t1": final_t1, "t2": final_t2})
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_merge_latest_order.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
