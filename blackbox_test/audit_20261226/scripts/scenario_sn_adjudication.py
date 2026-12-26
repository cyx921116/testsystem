"""场景 10：v0.14「SN 集中判定」在产线多工站流转下的表现。

 N1 同一 SN、同一产品，在 1 号站测完后到 2 号站再测（功能 → 老化 → 终检这类正常流转）——预检应放行
 N2 回到 1 号站复测同一 SN —— 应放行（返修复测）
 N3 同一 SN 拿到另一产品的流程下扫码 —— 应拒绝并给出清楚的原因
 N4 Hub 谱系里两次测试都留档

本脚本只用于本机隔离环境测试，口令均为一次性测试数据（运行时拼接，不是任何真实凭据）。
"""
from __future__ import annotations

import copy
import json
import pathlib
import sys
import time

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AUDIT))
import bb_common  # noqa: E402

from bb_common import Client, Env, HUB_ROUTES  # noqa: E402
from sandbox import SIMULATOR_FLOW  # noqa: E402

results = []
DEFAULT_ADMIN = "admin" + "123"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:600]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:460])


def wait_for(fn, timeout=45.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
        except OSError:
            last = None
        if last:
            return last
        time.sleep(0.6)
    return last


def setup_flows(c, models):
    _, items, _ = c.get("/api/protocols")
    defaults = {i["name"]: i["config"] for i in items if i["builtin"]}
    s, item, _ = c.post("/api/protocols", {"protocol": "simulator", "label": "SN判定仿真"})
    assert s in (200, 201), f"建通讯项失败 {item}"
    sim = item["name"]
    c.put(f"/api/protocols/{sim}", {"config": {**defaults["simulator"], "latency_ms": 5, "responses": {"AT+VOLTAGE?": 12.3}}})
    out = {}
    for model in models:
        d = copy.deepcopy(SIMULATOR_FLOW)
        d["name"] = f"SN判定流程-{model}"
        d["product_model"] = model
        for stp in d["steps"]:
            stp["comm"] = sim
        s, b, _ = c.post("/api/scripts", {"definition": d})
        assert s == 201, f"建流程失败 {s} {b}"
        out[model] = b["id"]
    return out


def scan(c, sn, script_id):
    s, b, _ = c.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id})
    return s, b


def run(c, sn, script_id):
    s, b, _ = c.post("/api/test-runs", {"sn": sn, "script_id": script_id})
    if s != 201:
        return s, b
    return s, c.wait_run(b["id"], timeout=60)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    envs = []
    try:
        hub = Env("sn_hub", 8891, 8898, 8899, role="hub"); hub.start(); envs.append(hub)
        t1 = Env("sn_t1", 8892, 8871, 8872); t1.start(); envs.append(t1)
        t2 = Env("sn_t2", 8893, 8873, 8874); t2.start(); envs.append(t2)
        h = Client(hub.base_url, "sn", routes=HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        h.put("/api/hub/enrollment", {"mode": "open"})
        for code, model in (("SN-ST1", "SN-P"), ("SN-ST2", "SN-P"), ("SN-ST3", "SN-Q")):
            h.post("/api/mes/stations", {"code": code, "name": code, "product_model": model})
        for code in ("SN-P", "SN-Q"):
            h.post("/api/mes/products", {"code": code, "name": f"产品{code}"})
        a = Client(t1.base_url, "sn"); a.login("admin", DEFAULT_ADMIN)
        b = Client(t2.base_url, "sn"); b.login("admin", DEFAULT_ADMIN)
        a.put("/api/settings", {"station_id": "SN-ST1"})
        b.put("/api/settings", {"station_id": "SN-ST2"})
        for c, base, st in ((a, hub.base_url, "SN-ST1"), (b, hub.base_url, "SN-ST2")):
            c.put("/api/hub/config", {"enabled": True, "url": base, "station_code": st, "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
            c.post("/api/hub/test")
        time.sleep(4)
        for c, base in ((a, t1.base_url), (b, t2.base_url)):
            if c.get("/api/auth/me")[0] == 401:      # 首次接入可能被 Hub 账号快照踢下线（见账号同步缺陷）
                c.login("admin", DEFAULT_ADMIN)
        f1 = setup_flows(a, ["SN-P"])
        f2 = setup_flows(b, ["SN-P", "SN-Q"])
        sn = "SNLINE-" + time.strftime("%H%M%S")

        s, r = scan(a, sn, f1["SN-P"])
        record("N0 1 号站首次扫码放行", s == 200 and r.get("can_start") is True, "200 can_start=true", f"{s} {json.dumps(r, ensure_ascii=False)[:200]}")
        s, st = run(a, sn, f1["SN-P"])
        record("N0-b 1 号站测试 PASS", s == 201 and st.get("status") == "PASS", "PASS", f"{s} {st.get('status') if isinstance(st, dict) else st}")
        wait_for(lambda: ((h.get(f"/api/hub/sn/{sn}") or [None, {}])[1].get("sites") or [{}])[0].get("summary", {}).get("tests", 0) >= 1, 60)

        s, r = scan(b, sn, f2["SN-P"])
        record("N1 同一 SN 同一产品换到 2 号站（多工站流转）：预检放行", s == 200 and r.get("can_start") is True,
               "200 can_start=true", f"{s} {json.dumps(r, ensure_ascii=False)[:300]}")
        if s == 200 and r.get("can_start"):
            s2, st2 = run(b, sn, f2["SN-P"])
            record("N1-b 2 号站测试 PASS", s2 == 201 and st2.get("status") == "PASS", "PASS", f"{s2} {st2.get('status') if isinstance(st2, dict) else st2}")
        s, r = scan(a, sn, f1["SN-P"])
        record("N2 回到 1 号站复测同一 SN：预检放行", s == 200 and r.get("can_start") is True, "200 can_start=true", f"{s} {json.dumps(r, ensure_ascii=False)[:300]}")
        s, r = scan(b, sn, f2["SN-Q"])
        record("N3 同一 SN 用另一产品的流程扫码：拒绝且原因清楚", s in (403, 409, 422) and ("SN" in json.dumps(r, ensure_ascii=False)),
               "4xx 且说明 SN 已绑定其它产品", f"{s} {json.dumps(r, ensure_ascii=False)[:300]}")
        trace = wait_for(lambda: ((h.get(f"/api/hub/sn/{sn}") or [None, {}])[1].get("sites") or [{}])[0].get("summary", {}).get("tests", 0) >= 2, 60)
        summary = ((h.get(f"/api/hub/sn/{sn}") or [None, {}])[1].get("sites") or [{}])[0].get("summary", {})
        record("N4 Hub 谱系里两次测试都留档", bool(trace), "tests>=2", json.dumps(summary, ensure_ascii=False)[:200])
    finally:
        for e in envs:
            e.stop()
    (AUDIT / "out" / "scenario_sn_adjudication.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
