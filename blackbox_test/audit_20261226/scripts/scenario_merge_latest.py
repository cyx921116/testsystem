"""场景 6：v0.14 merge_latest「最后修改优先」三方收敛。

 A 组（先改的人先推送）：t1 改 → 1.5s → t2 改；t1 先恢复同步推上去，t2 再恢复
 B 组（后改的人先推送）：顺序反过来
 每组看：Hub / t1 / t2 三方的名字是否一致、是否残留冲突条目、残留条目上点「放弃本地」后的走向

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


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:500]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:380])


def product(admin, code):
    _, b, _ = admin.get("/api/mes/products")
    items = b.get("items", []) if isinstance(b, dict) else (b if isinstance(b, list) else [])
    return next((i for i in items if i.get("code") == code), {})


def hub_product(h, code):
    _, b, _ = h.get("/api/hub/master")
    items = b.get("products", []) if isinstance(b, dict) else []
    return next((i for i in items if i.get("code") == code), {})


def conflicts(admin):
    _, b, _ = admin.get("/api/hub/conflicts")
    return b if isinstance(b, list) else []


def status(admin):
    _, b, _ = admin.get("/api/hub/status")
    return b if isinstance(b, dict) else {}


def sync(admin, enabled):
    admin.post("/api/hub/sync-now")
    time.sleep(0.5)
    admin.put("/api/hub/config", {"enabled": enabled})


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


def snapshot(h, a, b, code):
    return {"hub": hub_product(h, code).get("name"), "t1": product(a, code).get("name"), "t2": product(b, code).get("name")}


def codes(admin):
    _, b, _ = admin.get("/api/mes/products")
    items = b.get("items", []) if isinstance(b, dict) else (b if isinstance(b, list) else [])
    return sorted(i.get("code") for i in items)


def hub_codes(h):
    _, b, _ = h.get("/api/hub/master")
    items = b.get("products", []) if isinstance(b, dict) else []
    return sorted(i.get("code") for i in items)


def run_group(tag, h, a, b, code, first_pusher, settle=22.0, stale_action="discard"):
    """first_pusher = 't1'（先改的人先推）或 't2'（后改的人先推）。"""
    sync(a, False); sync(b, False)
    a.put(f"/api/mes/products/{code}", {"name": f"{tag}-T1改"})
    time.sleep(1.5)
    b.put(f"/api/mes/products/{code}", {"name": f"{tag}-T2改"})
    later = f"{tag}-T2改"   # t2 改得晚，按「最后修改优先」应当是它赢
    second = a if first_pusher == "t2" else b
    first = a if first_pusher == "t1" else b
    sync(first, True)
    got = wait_for(lambda: hub_product(h, code).get("name") == (f"{tag}-T1改" if first_pusher == "t1" else later))
    print(f"[{tag}] 先推方 {first_pusher} 推上去:", got, "| Hub =", hub_product(h, code).get("name"))
    sync(second, True)
    time.sleep(settle)
    snap = snapshot(h, a, b, code)
    ca, cb = conflicts(a), conflicts(b)
    sa, sb = status(a), status(b)
    print(f"[{tag}] 收敛后:", snap, "| 冲突 t1={len(ca)} t2={len(cb)} | 错误 t1={sa.get('errors')} t2={sb.get('errors')}")
    record(f"{tag}-a 自动收敛后 Hub/t1/t2 三方一致", len(set(snap.values())) == 1, "三方同名", snap)
    record(f"{tag}-b 自动收敛结果是「最后修改」的那一版（t2 改）", set(snap.values()) == {later}, f"三方都是 {later}", snap)
    stale = [(who, lst) for who, lst in (("t1", ca), ("t2", cb)) if lst]
    record(f"{tag}-c 自动收敛后不残留冲突条目", not stale, "冲突 0 条", f"t1={len(ca)} t2={len(cb)}" + (f" 例: {json.dumps(stale[0][1][0], ensure_ascii=False)[:220]}" if stale else ""))
    if stale:
        who, lst = stale[0]
        admin = a if who == "t1" else b
        entry = next((c for c in lst if c.get("key") == code), lst[0])
        print(f"[{tag}] 对残留条目点「{'另存副本' if stale_action == 'fork' else '放弃本地'}」: key={entry.get('key')} local={json.dumps(entry.get('local'), ensure_ascii=False)[:120]} remote={json.dumps(entry.get('remote'), ensure_ascii=False)[:120]}")
        admin.post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": stale_action})
        time.sleep(18)
        snap2 = snapshot(h, a, b, code)
        print(f"[{tag}] 处理后:", snap2, "| 冲突 t1={len(conflicts(a))} t2={len(conflicts(b))}")
        record(f"{tag}-d 对残留条目点「{'另存副本' if stale_action == 'fork' else '放弃本地'}」后三方仍一致", len(set(snap2.values())) == 1, "三方同名", snap2)
        if stale_action == "fork":
            extra = {"hub": [c for c in hub_codes(h) if code in c], "t1": [c for c in codes(a) if code in c], "t2": [c for c in codes(b) if code in c]}
            record(f"{tag}-e 僵尸条目上「另存副本」不应产生多余的产品副本", extra == {"hub": [code], "t1": [code], "t2": [code]}, "只有原产品一个编码", extra)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        hub = Env("ml_hub", 8891, 8861, 8862, role="hub"); hub.start(); envs.append(hub)
        t1 = Env("ml_t1", 8892, 8863, 8864); t1.start(); envs.append(t1)
        t2 = Env("ml_t2", 8893, 8865, 8866); t2.start(); envs.append(t2)
        h = Client(hub.base_url, "ml", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        for code in ("ML-ST1", "ML-ST2"):
            h.post("/api/mes/stations", {"code": code, "name": code})
        h.post("/api/mes/products", {"code": "ML-CONF-A", "name": "原始"})
        h.post("/api/mes/products", {"code": "ML-CONF-B", "name": "原始"})
        a = Client(t1.base_url, "ml"); a.login("admin", DEFAULT_ADMIN)
        b = Client(t2.base_url, "ml"); b.login("admin", DEFAULT_ADMIN)
        for admin, base, st in ((a, hub.base_url, "ML-ST1"), (b, hub.base_url, "ML-ST2")):
            admin.put("/api/hub/config", {"enabled": True, "url": base, "station_code": st, "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
            admin.post("/api/hub/test")
        wait_for(lambda: product(a, "ML-CONF-A") and product(b, "ML-CONF-A") and product(a, "ML-CONF-B") and product(b, "ML-CONF-B"))
        # 会话可能被 Hub 账号快照顶掉（场景 4/5 的现象），重新登录兜底
        for admin, base in ((a, t1.base_url), (b, t2.base_url)):
            if admin.get("/api/auth/me")[0] == 401:
                admin.login("admin", DEFAULT_ADMIN)
        run_group("A组", h, a, b, "ML-CONF-A", "t1", stale_action="fork")
        run_group("B组", h, a, b, "ML-CONF-B", "t2", stale_action="fork")
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_merge_latest.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
