# -*- coding: utf-8 -*-
"""第二轮黑盒测试：Hub 汇总数值精度（受控多终端数据集）+ 云端汇总站点隔离。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_hub_aggregation.py
数据全部经 HTTP 注入（enroll 拿终端 token → /api/v1/ingest/*），不触碰项目源码。
受控数据集（期望值全部手算，口径见 docs/HUB_CONSOLE.md 与 stats_common.ratio：百分比四舍五入 1 位）：
  ST-A 6 份(4P2F) / ST-B 5 份(3P2F) / ST-C 4 份(2P2F)，SN 跨站重复，日期 今日/-3天/-10天；
  老化 2 任务×2 通道×3 轮（监控值已知）；烧录 3 条（不同固件/后端/结果）；扫码 4 / 终端审计 3。
"""
from __future__ import annotations

import json
import math
import shutil
import sys
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bb_common import ENVS_DIR, RESULTS_DIR, HUB_ROUTES, CLOUD_ROUTES, Client, Env, Recorder, record_crash  # noqa: E402

MODULE = "hub_aggregation"
REC = Recorder(MODULE)
_SEQ = 0
FLOW = "flowHA"


class C(Client):
    def request(self, method, path, payload=None, **kw):
        status, body, _headers = super().request(method, path, payload, **kw)
        return status, body

    def login(self, username, password):
        return self.post("/api/auth/login", {"username": username, "password": password})


def nid() -> str:
    global _SEQ
    _SEQ += 1
    return f"HA-{_SEQ:03d}"


def case(title, ok, expected, actual, *, boundary=False, bug=None, severity=""):
    return REC.case(nid(), title, expected=expected, actual=str(actual), passed=bool(ok),
                    boundary=boundary, bug=bug, severity=severity)


def close(a, b, tol=1e-6):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    return a == b


def vals(title, checks, *, boundary=False, bug=None, severity=""):
    """checks: [(label, expected, actual)]；数值按 1e-6 容差比较。"""
    ok = all(close(e, a) for _l, e, a in checks)
    expected = "; ".join(f"{l}={e}" for l, e, _a in checks)
    actual = "; ".join(f"{l}={a}" for l, _e, a in checks)
    return case(title, ok, expected, actual, boundary=boundary, bug=bug, severity=severity)


def now_utc():
    return datetime.now(UTC)


def ts(moment):
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def q(value):
    return urllib.parse.quote(str(value), safe="")


def wait_until(fn, timeout=90, interval=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    return None


TOKENS: dict[str, str] = {}
PAYLOADS: dict[str, dict] = {}


def bearer(base_url, routes, token):
    client = C(base_url, MODULE, routes=routes)
    orig = client.request

    def request(method, path, payload=None, **kw):
        headers = {**(kw.pop("headers", None) or {}), "Authorization": f"Bearer {token}"}
        return orig(method, path, payload, headers=headers, **kw)

    client.request = request
    return client


def dev(env, station):
    return bearer(env.base_url, HUB_ROUTES, TOKENS[station])


def run_payload(idx, station, sn, model, status, finished, primary="volt", mes="SUCCESS"):
    report_no = f"RPT-HA-{idx:03d}"
    started = finished - timedelta(seconds=30)
    name = "电压检查" if primary == "volt" else "焊点检查"
    actual = "12.1" if status == "PASS" else "9.8"
    details = [{"operator": "between", "expected": [11.0, 12.5], "actual": 12.1 if status == "PASS" else 9.8}]
    report_json = {"report_no": report_no, "sn": sn, "product_model": model, "station": station,
                   "result": status, "flow_uid": FLOW, "started_at": ts(started), "finished_at": ts(finished),
                   "items": [{"name": name, "status": status}, {"name": "自检", "status": "PASS"}]}
    return {
        "batch_id": f"ha-run-{idx}",
        "run": {"id": f"run-ha-{idx:03d}", "station": station, "sn": sn, "product_model": model,
                "flow_uid": FLOW, "flow_version": 1, "operator": "op1", "status": status,
                "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 30000},
        "report": {"report_no": report_no, "status": status, "summary": {"result": status},
                   "report_json": report_json, "started_at": ts(started), "finished_at": ts(finished),
                   "duration_ms": 30000, "mes_status": mes, "mes_attempts": 1 if mes != "PENDING" else 0},
        "items": [
            {"item_id": primary, "item_name": name, "sequence": 1, "status": status,
             "expected": "11.0~12.5", "actual": actual, "message": "" if status == "PASS" else f"{name}不良",
             "attempts": 1, "details_json": details,
             "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 15000},
            {"item_id": "self", "item_name": "自检", "sequence": 2, "status": "PASS",
             "expected": "PASS", "actual": "PASS", "attempts": 1,
             "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 15000},
        ],
    }


def kpis(body):
    return body.get("kpis", {}) if isinstance(body, dict) else {}


def main():
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        (RESULTS_DIR / name).unlink(missing_ok=True)
    for env_name in ("ha_hub", "ha_cloud"):
        d = ENVS_DIR / env_name
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    hub = Env("ha_hub", 8836, 8756, 8766, role="hub")
    cloud = Env("ha_cloud", 8837, 8757, 8767, role="cloud")
    try:
        hub.start()
        cloud.start()
        run_all(hub, cloud)
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash(MODULE, exc)
    finally:
        cloud.stop()
        hub.stop()

    cases = [json.loads(line) for line in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines()]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    boundary = sum(1 for c in cases if c["boundary"])
    print(f"\n==== 汇总: 用例 {len(cases)} | PASS {passed} | FAIL {len(cases) - passed} | 边界 {boundary} ====")
    for c in cases:
        if c["status"] == "FAIL":
            print(f"[FAIL] {c['id']} {c['title']} | 期望: {c['expected']} | 实际: {c['actual']}")
    return 0


def run_all(hub: Env, cloud: Env):
    base = now_utc()
    local = base + timedelta(minutes=480)
    day_start_utc = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(minutes=480)

    def today(seconds_ago):
        return max(base - timedelta(seconds=seconds_ago), day_start_utc + timedelta(seconds=5))

    admin = C(hub.base_url, MODULE, routes=HUB_ROUTES)
    anon = C(hub.base_url, MODULE, routes=HUB_ROUTES)
    cadmin = C(cloud.base_url, MODULE, routes=CLOUD_ROUTES)

    # ---------- 0. 登录 / 主数据 / 三台虚拟终端接入 ----------
    s1, b1 = admin.login("admin", "admin123")
    s2, b2 = cadmin.login("admin", "admin123")
    case("Hub/云端管理员登录", s1 == 200 and s2 == 200 and b1.get("user", {}).get("role") == "admin",
         "200/200 admin", f"{s1}/{s2}")

    ok = True
    for p in ({"code": "MDL-A", "name": "产品A"}, {"code": "MDL-B", "name": "产品B"}, {"code": "MDL-C", "name": "产品C"}):
        s, _ = admin.post("/api/mes/products", p)
        ok &= s == 201
    for code, model in (("ST-A", "MDL-A"), ("ST-B", "MDL-B"), ("ST-C", "MDL-C")):
        s, _ = admin.post("/api/mes/stations", {"code": code, "name": f"工站{code}", "product_model": model, "line": "L1"})
        ok &= s == 201
    case("主数据：3 产品 + 3 工站", ok, "201×6", f"ok={ok}")

    for i, station in enumerate(("ST-A", "ST-B", "ST-C")):
        s, b = admin.post("/api/hub/enrollment/codes", {"station_code": station, "note": "受控数据集", "days": 3})
        assert s == 201, f"接入码失败 {s} {b}"
        s, b = anon.post("/api/v1/enroll", {"code": b["enroll_code"], "station_code": station,
                                            "device_id": f"hadev000{i + 1}", "app_version": "0.9.0", "name": f"终端{station}"})
        assert s == 200 and b.get("token"), f"接入失败 {s} {b}"
        TOKENS[station] = b["token"]
    case("三台虚拟终端 ST-A/ST-B/ST-C 接入拿 token", len(TOKENS) == 3, "3 token", f"{list(TOKENS)}")
    tA, tB, tC = dev(hub, "ST-A"), dev(hub, "ST-B"), dev(hub, "ST-C")
    for station, client, devid in (("ST-A", tA, "hadev0001"), ("ST-B", tB, "hadev0002"), ("ST-C", tC, "hadev0003")):
        client.post("/api/v1/status", {"device_id": devid, "app_version": "0.9.0", "master_cursor": 0})

    # ---------- 1. 受控数据集注入 ----------
    # (idx, station, sn, model, status, finished, primary)
    plan = [
        (1, "ST-A", "SN-01", "MDL-A", "PASS", today(3600), "volt"),
        (2, "ST-A", "SN-02", "MDL-A", "FAIL", today(3500), "volt"),
        (3, "ST-A", "SN-02", "MDL-A", "PASS", today(3400), "volt"),
        (4, "ST-A", "SN-03", "MDL-A", "PASS", today(3300), "volt"),
        (5, "ST-A", "SN-04", "MDL-A", "FAIL", today(3200), "solder"),
        (6, "ST-A", "SN-04", "MDL-A", "PASS", today(3100), "solder"),
        (7, "ST-B", "SN-01", "MDL-B", "FAIL", today(3000), "volt"),   # SN 跨站重复（同流程 → 非首测）
        (8, "ST-B", "SN-05", "MDL-B", "PASS", today(2900), "volt"),
        (9, "ST-B", "SN-06", "MDL-B", "PASS", today(2800), "volt"),
        (10, "ST-B", "SN-07", "MDL-B", "FAIL", today(2700), "volt"),
        (11, "ST-B", "SN-07", "MDL-B", "PASS", today(2600), "volt"),
        (12, "ST-C", "SN-08", "MDL-C", "PASS", today(2500), "volt"),
        (13, "ST-C", "SN-09", "MDL-C", "FAIL", today(2400), "solder"),
        (14, "ST-C", "SN-10", "MDL-C", "PASS", base - timedelta(days=3), "volt"),
        (15, "ST-C", "SN-11", "MDL-C", "FAIL", base - timedelta(days=10), "volt"),
    ]
    clients = {"ST-A": tA, "ST-B": tB, "ST-C": tC}
    ok, detail = True, []
    for idx, station, sn, model, status, finished, primary in plan:
        p = run_payload(idx, station, sn, model, status, finished, primary)
        s, b = clients[station].post("/api/v1/ingest/run", p)
        ok &= s == 200 and b.get("ok")
        PAYLOADS[p["report"]["report_no"]] = p
        if s != 200:
            detail.append(f"{idx}:{s}{b}")
    case("注入 15 份报告（6/5/4，4P2F/3P2F/2P2F，今日/-3天/-10天）", ok, "全部 200 ok", "; ".join(detail) or "ok")

    dbg = {"batch_id": "ha-dbg", "run": {"id": "run-ha-dbg", "station": "ST-A", "sn": "SN-01",
                                         "product_model": "MDL-X", "flow_uid": FLOW, "debug": True,
                                         "operator": "op1", "status": "PASS", "finished_at": ts(today(100)),
                                         "duration_ms": 5000},
           "items": [{"item_id": "d1", "item_name": "电压检查", "sequence": 1, "status": "PASS",
                      "duration_ms": 5000, "finished_at": ts(today(100))}]}
    s, b = tA.post("/api/v1/ingest/run", dbg)
    case("调试运行注入（不同型号 MDL-X，验证绑定先到先得）", s == 200, "200", f"{s} {b}")

    aging1 = {
        "station": "ST-A", "seq": 10, "batch_id": "ha-aging-1",
        "job": {"id": "AGH1", "name": "老化任务一", "product_model": "MDL-A", "script_name": "老化循环",
                "script_version": 1, "operator": "op1", "config": {}, "created_at": ts(today(5400))},
        "channels": [
            {"channel_no": 1, "sn": "SN-AG1", "status": "PASS", "cycle_count": 3, "pass_count": 3, "fail_count": 0,
             "elapsed_s": 1800, "started_at": ts(today(5400)), "finished_at": ts(today(600)), "stats": {}, "values": {"voltage": 12.2}},
            {"channel_no": 2, "sn": "SN-AG2", "status": "FAIL", "cycle_count": 3, "pass_count": 2, "fail_count": 1,
             "first_fail_cycle": 3, "last_message": "电压跌落", "elapsed_s": 1800,
             "started_at": ts(today(5400)), "finished_at": ts(today(500)), "stats": {}, "values": {"voltage": 9.5}},
        ],
        "cycles": [
            {"local_id": 101, "job_id": "AGH1", "channel_no": 1, "cycle_no": 1, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(5000)), "duration_ms": 60000, "values": {"voltage": 12.0}},
            {"local_id": 102, "job_id": "AGH1", "channel_no": 1, "cycle_no": 2, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(4800)), "duration_ms": 60000, "values": {"voltage": 12.1}},
            {"local_id": 103, "job_id": "AGH1", "channel_no": 1, "cycle_no": 3, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(4600)), "duration_ms": 60000, "values": {"voltage": 12.2}},
            {"local_id": 104, "job_id": "AGH1", "channel_no": 2, "cycle_no": 1, "sn": "SN-AG2", "status": "PASS",
             "started_at": ts(today(4900)), "duration_ms": 60000, "values": {"voltage": 12.0}},
            {"local_id": 105, "job_id": "AGH1", "channel_no": 2, "cycle_no": 2, "sn": "SN-AG2", "status": "PASS",
             "started_at": ts(today(4700)), "duration_ms": 60000, "values": {"voltage": 11.9}},
            {"local_id": 106, "job_id": "AGH1", "channel_no": 2, "cycle_no": 3, "sn": "SN-AG2", "status": "FAIL",
             "started_at": ts(today(4500)), "duration_ms": 60000, "message": "电压跌落", "values": {"voltage": 9.5}},
        ],
    }
    aging2 = {
        "station": "ST-B", "seq": 10, "batch_id": "ha-aging-2",
        "job": {"id": "AGH2", "name": "老化任务二", "product_model": "MDL-B", "script_name": "老化循环",
                "script_version": 1, "operator": "op1", "config": {}, "created_at": ts(today(5400))},
        "channels": [
            {"channel_no": 1, "sn": "SN-AG3", "status": "PASS", "cycle_count": 3, "pass_count": 3, "fail_count": 0,
             "elapsed_s": 1800, "started_at": ts(today(5400)), "finished_at": ts(today(400)), "stats": {}, "values": {"voltage": 12.5}},
            {"channel_no": 2, "sn": "SN-AG4", "status": "PASS", "cycle_count": 3, "pass_count": 3, "fail_count": 0,
             "elapsed_s": 1800, "started_at": ts(today(5400)), "finished_at": ts(today(300)), "stats": {}, "values": {"voltage": 12.4}},
        ],
        "cycles": [
            {"local_id": 201, "job_id": "AGH2", "channel_no": 1, "cycle_no": 1, "sn": "SN-AG3", "status": "PASS",
             "started_at": ts(today(5000)), "duration_ms": 60000, "values": {"voltage": 12.3}},
            {"local_id": 202, "job_id": "AGH2", "channel_no": 1, "cycle_no": 2, "sn": "SN-AG3", "status": "PASS",
             "started_at": ts(today(4800)), "duration_ms": 60000, "values": {"voltage": 12.4}},
            {"local_id": 203, "job_id": "AGH2", "channel_no": 1, "cycle_no": 3, "sn": "SN-AG3", "status": "PASS",
             "started_at": ts(today(4600)), "duration_ms": 60000, "values": {"voltage": 12.5}},
            {"local_id": 204, "job_id": "AGH2", "channel_no": 2, "cycle_no": 1, "sn": "SN-AG4", "status": "PASS",
             "started_at": ts(today(4900)), "duration_ms": 60000, "values": {"voltage": 12.2}},
            {"local_id": 205, "job_id": "AGH2", "channel_no": 2, "cycle_no": 2, "sn": "SN-AG4", "status": "PASS",
             "started_at": ts(today(4700)), "duration_ms": 60000, "values": {"voltage": 12.3}},
            {"local_id": 206, "job_id": "AGH2", "channel_no": 2, "cycle_no": 3, "sn": "SN-AG4", "status": "PASS",
             "started_at": ts(today(4500)), "duration_ms": 60000, "values": {"voltage": 12.4}},
        ],
    }
    s1, b1 = tA.post("/api/v1/ingest/aging", aging1)
    s2, b2 = tB.post("/api/v1/ingest/aging", aging2)
    case("老化注入：2 任务×2 通道×3 轮=12 轮", s1 == 200 and b1.get("cycles") == 6 and s2 == 200 and b2.get("cycles") == 6,
         "200 cycles=6 / 200 cycles=6", f"{s1} {b1} / {s2} {b2}")

    flash = {"station": "ST-A", "seq": 5, "batch_id": "ha-flash-1",
             "records": [
                 {"local_id": 1, "sn": "SN-AG1", "operator": "op1", "product_model": "MDL-A",
                  "firmware_name": "fwA.bin", "firmware_version": "1.0", "backend": "jlink", "ok": True,
                  "message": "", "duration_ms": 5000, "finished_at": ts(today(200))},
                 {"local_id": 2, "sn": "SN-AG3", "operator": "op1", "product_model": "MDL-B",
                  "firmware_name": "fwB.bin", "firmware_version": "2.0", "backend": "stlink", "ok": True,
                  "message": "", "duration_ms": 6000, "finished_at": ts(today(180))},
                 {"local_id": 3, "sn": "SN-04", "operator": "op1", "product_model": "MDL-A",
                  "firmware_name": "fwA.bin", "firmware_version": "1.0", "backend": "jlink", "ok": False,
                  "message": "校验失败 addr 0x1F", "duration_ms": 4000, "finished_at": ts(today(160))}],
             "job": {"id": 1, "profile": "默认", "backend": "jlink", "target": "CHIP-A", "status": "OK", "progress": 100,
                     "firmware_name": "fwA.bin", "created_at": ts(today(250)), "started_at": ts(today(240)),
                     "finished_at": ts(today(150)), "duration_ms": 40000}}
    scan = {"station": "ST-A", "batch_id": "ha-scan-1", "events": [
        {"id": 1, "sn": "SN-01", "product_model": "MDL-A", "flow_uid": FLOW, "username": "op1",
         "can_start": True, "reason": "ok", "created_at": ts(today(3650))},
        {"id": 2, "sn": "SN-02", "product_model": "MDL-A", "flow_uid": FLOW, "username": "op1",
         "can_start": True, "reason": "ok", "created_at": ts(today(3550))},
        {"id": 3, "sn": "SN-04", "product_model": "MDL-A", "flow_uid": FLOW, "username": "op1",
         "can_start": False, "reason": "failed", "created_at": ts(today(3150))},
        {"id": 4, "sn": "SN-08", "product_model": "MDL-C", "flow_uid": FLOW, "username": "op1",
         "can_start": False, "reason": "binding", "created_at": ts(today(2550))}]}
    audit = {"station": "ST-A", "batch_id": "ha-audit-1", "records": [
        {"id": 1, "created_at": ts(today(3600)), "username": "op1", "role": "operator", "action": "test.start",
         "target": "SN-01", "detail": {}, "ip": "127.0.0.1", "status_code": 200, "success": True},
        {"id": 2, "created_at": ts(today(3500)), "username": "op1", "role": "operator", "action": "test.finish",
         "target": "SN-02", "detail": {}, "ip": "127.0.0.1", "status_code": 500, "success": False},
        {"id": 3, "created_at": ts(today(3700)), "username": "op1", "role": "operator", "action": "登录",
         "target": "", "detail": {}, "ip": "127.0.0.1", "status_code": 200, "success": True}]}
    s1, b1 = tA.post("/api/v1/ingest/flash", flash)
    s2, b2 = tA.post("/api/v1/ingest/scan", scan)
    s3, b3 = tA.post("/api/v1/ingest/audit", audit)
    case("烧录 3 条+任务 / 扫码 4 条 / 终端审计 3 条注入",
         s1 == 200 and b1.get("count") == 3 and s2 == 200 and b2.get("count") == 4 and s3 == 200 and b3.get("count") == 3,
         "200 count=3/4/3", f"{s1} {b1} / {s2} {b2} / {s3} {b3}")

    # ---------- 2. 看板精确数值（今日：13 测试 8P5F，首测 9 台 5 合格） ----------
    s, b = admin.get("/api/hub/dashboard?range=today")
    k = kpis(b)
    vals("今日看板 KPI 精确（tests/passed/failed/retests/units/yield/fpy/avg）", [
        ("status", 200, s), ("tests", 13, k.get("tests")), ("passed", 8, k.get("passed")),
        ("failed", 5, k.get("failed")), ("retests", 4, k.get("retests")), ("units", 9, k.get("units")),
        ("yield%", 61.5, k.get("yield")), ("fpy%", 55.6, k.get("fpy")), ("avg_ms", 30000, k.get("avg_duration_ms")),
    ])
    auto = b.get("repairs", {}).get("auto", {}) if isinstance(b, dict) else {}
    vals("今日自动返修（首测失败 4 / 复测合格 3 / 未修复 1 / 修复率 75%）", [
        ("rework", 4, auto.get("rework")), ("fixed", 3, auto.get("fixed")),
        ("unfixed", 1, auto.get("unfixed")), ("fix_rate%", 75.0, auto.get("fix_rate")),
    ])
    s7, b7 = admin.get("/api/hub/dashboard?range=7d")
    s30, b30 = admin.get("/api/hub/dashboard?range=30d")
    s24, b24 = admin.get("/api/hub/dashboard?range=24h")
    k7, k30, k24 = kpis(b7), kpis(b30), kpis(b24)
    vals("7d/30d/24h 区间计数精确（-3天计入7d，-10天仅30d）", [
        ("7d.tests", 14, k7.get("tests")), ("7d.units", 10, k7.get("units")), ("7d.yield%", 64.3, k7.get("yield")),
        ("7d.fpy%", 60.0, k7.get("fpy")), ("30d.tests", 15, k30.get("tests")), ("30d.units", 11, k30.get("units")),
        ("30d.yield%", 60.0, k30.get("yield")), ("30d.fpy%", 54.5, k30.get("fpy")), ("24h.tests", 13, k24.get("tests")),
    ])
    a30 = b30.get("repairs", {}).get("auto", {}) if isinstance(b30, dict) else {}
    vals("30d 自动返修（含 -10天首测失败：rework5 fixed3）", [
        ("rework", 5, a30.get("rework")), ("fixed", 3, a30.get("fixed")), ("fix_rate%", 60.0, a30.get("fix_rate")),
    ])
    ranking = {r["name"]: r["count"] for r in b.get("fail_ranking", [])} if isinstance(b, dict) else {}
    vals("今日失败排行与注入失败项一致（电压3/焊点2）", [
        ("电压检查", 3, ranking.get("电压检查")), ("焊点检查", 2, ranking.get("焊点检查")), ("条目数", 2, len(ranking)),
    ])
    sp, bp = admin.get("/api/hub/dashboard?range=today&product=MDL-B")
    ss, bs = admin.get("/api/hub/dashboard?range=today&station=ST-A")
    vals("看板产品/工站过滤精确", [
        ("MDL-B.tests", 5, kpis(bp).get("tests")), ("MDL-B.yield%", 60.0, kpis(bp).get("yield")),
        ("ST-A.tests", 6, kpis(bs).get("tests")), ("ST-A.units", 4, kpis(bs).get("units")),
    ])
    ex = b if isinstance(b, dict) else {}
    vals("看板扩展块：扫码4(放行2)/烧录3/老化12轮/MES启用", [
        ("scans.total", 4, ex.get("scans", {}).get("total")), ("scans.allowed", 2, ex.get("scans", {}).get("allowed")),
        ("flash.total", 3, ex.get("flash", {}).get("total")), ("aging.cycles", 12, ex.get("aging", {}).get("cycles")),
        ("mes.used", True, ex.get("mes", {}).get("used")),
    ])
    s1, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": 20})
    s2, b2 = admin.get("/api/hub/dashboard?range=today")
    ach = kpis(b2).get("achievement")
    s3, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": 0})
    s4, b4 = admin.get("/api/hub/dashboard?range=today")
    vals("设置日目标 20 → 达成率 45%（9/20）；归 0 后不显示", [
        ("put", 200, s1), ("achievement%", 45.0, ach), ("reset", 200, s3), ("ach0", None, kpis(b4).get("achievement")),
    ], boundary=True)
    s1, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": -1})
    s2, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": 10000001})
    s3, _ = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 3651})
    s4, _ = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 3650})
    s5, _ = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 0})
    case("设置边界：-1/10000001/3651 拒；3650 与 0 合法",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 200 and s5 == 200,
         "422/422/422/200/200", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)
    s1, _ = admin.get("/api/hub/dashboard?range=90d")
    s2, b2 = admin.get("/api/hub/dashboard?range=")
    case("非法 range 422 / 空 range 默认 today", s1 == 422 and s2 == 200 and b2.get("range") == "today",
         "422 / 200 today", f"{s1}/{s2}", boundary=True)

    # ---------- 3. 统计接口精确数值 ----------
    s, b = admin.get("/api/hub/stats/stations?range=today")
    rows = {r.get("station_code"): r for r in b.get("stations", [])} if isinstance(b, dict) else {}
    ra, rb, rc = rows.get("ST-A", {}), rows.get("ST-B", {}), rows.get("ST-C", {})
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    vals("工站统计精确（ST-A 6/4/2 良率66.7 FPY50；ST-B 5/3/2；ST-C今日2）", [
        ("A.tests", 6, ra.get("tests")), ("A.passed", 4, ra.get("passed")), ("A.failed", 2, ra.get("failed")),
        ("A.yield%", 66.7, ra.get("yield")), ("A.fpy%", 50.0, ra.get("fpy")), ("A.units", 4, ra.get("units")),
        ("A.runtime_s", 180, ra.get("run_time_s")),
        ("B.tests", 5, rb.get("tests")), ("B.yield%", 60.0, rb.get("yield")), ("B.fpy%", 66.7, rb.get("fpy")),
        ("C.tests", 2, rc.get("tests")), ("C.yield%", 50.0, rc.get("yield")),
        ("sum.tests", 13, sm.get("tests")), ("sum.units", 9, sm.get("units")), ("sum.yield%", 61.5, sm.get("yield")),
    ])
    s, b = admin.get("/api/hub/stats/items?range=today")
    items = {i["item"]: i for i in b.get("items", [])} if isinstance(b, dict) else {}
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    volt, solder, self_ = items.get("电压检查", {}), items.get("焊点检查", {}), items.get("自检", {})
    vals("测试项统计精确（电压10执行7过/焊点3执行1过/自检13全过）", [
        ("items数", 3, sm.get("items")), ("总执行", 26, sm.get("tests")), ("总pass", 21, sm.get("pass")),
        ("总fail", 5, sm.get("fail")), ("总rate%", 80.8, sm.get("pass_rate")),
        ("volt.tests", 10, volt.get("tests")), ("volt.pass", 7, volt.get("pass")), ("volt.rate%", 70.0, volt.get("pass_rate")),
        ("solder.tests", 3, solder.get("tests")), ("solder.fail", 2, solder.get("fail")), ("solder.rate%", 33.3, solder.get("pass_rate")),
        ("self.tests", 13, self_.get("tests")), ("self.rate%", 100.0, self_.get("pass_rate")),
    ])
    s2, b2 = admin.get("/api/hub/stats/items?range=today&item=" + q("电压检查"))
    s3, _ = admin.get("/api/hub/stats/items?range=today&item=" + q("不存在"))
    series = (b2.get("item", {}).get("series") or [{}])[0] if isinstance(b2, dict) else {}
    vals("单项明细 SPC 序列（7 个合格样本，规格 11.0~12.5）/ 未知项 404", [
        ("status", 200, s2), ("n", 7, series.get("n")), ("lsl", 11.0, series.get("lsl")), ("usl", 12.5, series.get("usl")),
        ("未知项", 404, s3),
    ], boundary=True)
    s, b = admin.get("/api/hub/stats/flash?range=today")
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    backends = {r.get("backend"): r for r in b.get("by_backend", [])} if isinstance(b, dict) else {}
    fw = b.get("by_firmware", []) if isinstance(b, dict) else []
    fwa = next((r for r in fw if r.get("firmware_name") == "fwA.bin"), {})
    target = b.get("by_target", []) if isinstance(b, dict) else []
    chip = next((r for r in target if r.get("target") == "CHIP-A"), {})
    vals("烧录统计精确（3条2成率66.7；jlink2/1 stlink1/1；fwA2条；CHIP-A任务1）", [
        ("records", 3, sm.get("records")), ("ok", 2, sm.get("ok")), ("rate%", 66.7, sm.get("rate")),
        ("avg_ms", 5000, sm.get("avg_duration_ms")), ("jobs", 1, sm.get("jobs")),
        ("jlink.records", 2, backends.get("jlink", {}).get("records")), ("jlink.ok", 1, backends.get("jlink", {}).get("ok")),
        ("stlink.rate%", 100.0, backends.get("stlink", {}).get("rate")),
        ("fwA.records", 2, fwa.get("records")), ("chip.jobs", 1, chip.get("jobs")),
    ])
    s, b = admin.get("/api/hub/stats/aging?range=today")
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    vals("老化统计精确（台按结束时间4/3/1 率75；轮按开始12/11/1 率91.7）", [
        ("jobs", 2, sm.get("jobs")), ("units", 4, sm.get("units")), ("units_pass", 3, sm.get("units_pass")),
        ("units_fail", 1, sm.get("units_fail")), ("pass_rate%", 75.0, sm.get("pass_rate")),
        ("cycles", 12, sm.get("cycles")), ("cycles_pass", 11, sm.get("cycles_pass")),
        ("cycles_fail", 1, sm.get("cycles_fail")), ("cycle_rate%", 91.7, sm.get("cycle_pass_rate")),
        ("hours", 2.0, sm.get("elapsed_hours")), ("avg_cycles", 3.0, sm.get("avg_cycles")),
    ])
    byjob = {j.get("job_id"): j for j in b.get("by_job", [])} if isinstance(b, dict) else {}
    j1 = byjob.get("AGH1", {})
    vals("老化按任务（AGH1：2台1过1败 率50，6轮5过）", [
        ("units", 2, j1.get("units")), ("pass", 1, j1.get("pass")), ("fail", 1, j1.get("fail")),
        ("rate%", 50.0, j1.get("pass_rate")), ("cycles", 6, j1.get("cycles")), ("cycles_pass", 5, j1.get("cycles_pass")),
    ])
    s, b = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&points=100&rows=100")
    metrics = {m["name"]: m for m in b.get("metrics", [])} if isinstance(b, dict) else {}
    v = metrics.get("voltage", {})
    numbers = [12.0, 12.1, 12.2, 12.0, 11.9, 9.5]
    mean = sum(numbers) / 6
    sigma = math.sqrt(sum((x - mean) ** 2 for x in numbers) / 5)
    points = v.get("points", [])
    pvals = sorted(p["value"] for p in points)
    fail_pts = [p for p in points if p["status"] == "FAIL"]
    vals("老化曲线数值=注入监控值（n6 min9.5 max12.2 mean/sigma 精确，FAIL 点保留）", [
        ("n", 6, v.get("n")), ("min", 9.5, v.get("min")), ("max", 12.2, v.get("max")),
        ("mean", mean, v.get("mean")), ("sigma", sigma, v.get("sigma")), ("last", 9.5, v.get("last")),
        ("点值集合", sorted(numbers), pvals), ("FAIL点数", 1, len(fail_pts)),
    ])
    s2, b2 = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&channel=2")
    v2 = {m["name"]: m for m in b2.get("metrics", [])}.get("voltage", {}) if isinstance(b2, dict) else {}
    vals("单通道曲线（ch2：n3 last9.5，通道 SN-AG2）", [
        ("n", 3, v2.get("n")), ("last", 9.5, v2.get("last")), ("sn", "SN-AG2", (b2.get("channel") or {}).get("sn")),
    ])
    s1, _ = admin.get("/api/hub/stats/aging/metrics")
    s2, _ = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=NO-JOB")
    s3, _ = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&channel=0")
    s4, _ = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&channel=1025")
    s5, _ = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&points=9")
    s6, _ = admin.get("/api/hub/stats/aging/metrics?station=ST-A&job=AGH1&rows=20001")
    case("曲线边界：缺参422/未知任务404/channel 0与1025、points9、rows20001 → 422",
         s1 == 422 and s2 == 404 and s3 == 422 and s4 == 422 and s5 == 422 and s6 == 422,
         "422/404/422/422/422/422", f"{s1}/{s2}/{s3}/{s4}/{s5}/{s6}", boundary=True)
    s1, b1 = admin.get("/api/hub/stats/audit?range=today&source=terminal")
    s2, b2 = admin.get("/api/hub/stats/audit?range=today&source=terminal&logins=true")
    n1 = len(b1.get("events", [])) if isinstance(b1, dict) else -1
    n2 = len(b2.get("events", [])) if isinstance(b2, dict) else -1
    s3, b3 = admin.get("/api/hub/stats/audit?range=today&source=console")
    cons = b3.get("summary", {}).get("events", 0) if isinstance(b3, dict) else 0
    vals("终端审计精确（默认排除成功登录=2；logins=true=3；控制台留痕>0）", [
        ("默认", 2, n1), ("含登录", 3, n2), ("console>0", True, cons > 0),
    ])
    s1, _ = admin.get("/api/hub/stats/audit?source=bad")
    s2, _ = admin.get("/api/hub/stats/audit?limit=0")
    s3, _ = admin.get("/api/hub/stats/audit?limit=501")
    s4, _ = admin.get("/api/hub/stats/aging?range=bad")
    s5, b5 = admin.get("/api/hub/stats/stations?range=today&station=NO-ST")
    case("统计边界：source非法/limit 0与501/range非法 → 422；未知工站空结构",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 422 and s5 == 200
         and b5.get("summary", {}).get("tests") == 0,
         "422×4 / 200 tests=0", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)

    # ---------- 4. SN 追溯 ----------
    s, b = admin.get("/api/hub/sn/SN-01")
    site0 = (b.get("sites") or [{}])[0] if isinstance(b, dict) else {}
    sm0 = site0.get("summary", {})
    stations_seen = sorted({t.get("station_code") for t in site0.get("tests", [])})
    vals("SN-01 跨站追溯（ST-A过+ST-B败，型号绑定先到先得 MDL-A）", [
        ("tests", 2, sm0.get("tests")), ("passed", 1, sm0.get("passed")), ("first", "PASS", sm0.get("first_status")),
        ("rework", False, sm0.get("rework")), ("model", "MDL-A", site0.get("product_model")),
        ("工站集", ["ST-A", "ST-B"], stations_seen), ("scans", 1, sm0.get("scans")),
    ])
    s, b = admin.get("/api/hub/sn/SN-02")
    sm2 = ((b.get("sites") or [{}])[0] if isinstance(b, dict) else {}).get("summary", {})
    vals("SN-02 复测追溯（首测FAIL rework=true 后合格 fixed=true）", [
        ("tests", 2, sm2.get("tests")), ("first", "FAIL", sm2.get("first_status")),
        ("rework", True, sm2.get("rework")), ("fixed", True, sm2.get("fixed")),
    ])
    s, b = admin.get("/api/hub/sn/SN-AG1")
    smg = ((b.get("sites") or [{}])[0] if isinstance(b, dict) else {}).get("summary", {})
    vals("SN-AG1 老化+烧录追溯（1台3轮1烧录，轮次只算本 SN）", [
        ("aging_units", 1, smg.get("aging_units")), ("aging_cycles", 3, smg.get("aging_cycles")),
        ("flash", 1, smg.get("flash")), ("tests", 0, smg.get("tests")),
    ])
    s1, b1 = admin.get("/api/hub/sn/SN-NO-SUCH")
    s2, _ = admin.get("/api/hub/sn/%20%20")
    s3, _ = admin.get("/api/hub/sn/" + "S" * 129)
    case("SN 边界：无记录404带提示/空白422/超128字符422",
         s1 == 404 and "没有找到" in str(b1) and s2 == 422 and s3 == 422,
         "404/422/422", f"{s1}/{s2}/{s3}", boundary=True)

    # ---------- 5. 维修（FIXED/SCRAP/PENDING）与良率语义 ----------
    admin.put("/api/repair-codes", {"items": [{"code": "VOLT", "name": "电压异常"}, {"code": "SOLDER", "name": "焊接不良"}]})
    s1, b1 = admin.post("/api/repairs", {"sn": "SN-04", "report_no": "RPT-HA-005", "defect_code": "VOLT",
                                       "result": "PENDING", "minutes": 30, "phenomenon": "焊点不良", "operator": "修理工"})
    s2, b2 = admin.post("/api/repairs", {"sn": "SN-07", "report_no": "RPT-HA-010", "defect_code": "VOLT",
                                       "result": "FIXED", "minutes": 45})
    s3, b3 = admin.post("/api/repairs", {"sn": "SN-09", "report_no": "RPT-HA-013", "defect_code": "SOLDER",
                                       "result": "SCRAP", "minutes": 10})
    vals("登记 3 条维修（PENDING/FIXED/SCRAP，report_no 自动带出型号工站）", [
        ("s1", 201, s1), ("s2", 201, s2), ("s3", 201, s3),
        ("model", "MDL-A", b1.get("product_model")), ("station", "ST-A", b1.get("station_code")),
        ("flow", FLOW, b1.get("flow_uid")),
    ])
    s, b = admin.get("/api/hub/dashboard?range=today")
    manual = b.get("repairs", {}).get("manual", {}) if isinstance(b, dict) else {}
    defects = {d["code"]: d["count"] for d in manual.get("defects", [])}
    vals("看板手工维修精确（total3 fixed1 scrap1 pending1 平均28分 修复率33.3）", [
        ("total", 3, manual.get("total")), ("fixed", 1, manual.get("fixed")), ("scrap", 1, manual.get("scrap")),
        ("pending", 1, manual.get("pending")), ("avg_min", 28, manual.get("avg_minutes")),
        ("fix_rate%", 33.3, manual.get("fix_rate")), ("VOLT", 2, defects.get("VOLT")), ("SOLDER", 1, defects.get("SOLDER")),
    ])
    s1, b1 = admin.get("/api/reports/RPT-HA-005")
    k = kpis(b)
    vals("维修不改写报告状态/良率（仍 FAIL，yield 仍 61.5）", [
        ("status", "FAIL", b1.get("status")), ("yield%", 61.5, k.get("yield")), ("tests", 13, k.get("tests")),
    ])
    s, b = admin.get("/api/hub/sn/SN-04")
    sm4 = ((b.get("sites") or [{}])[0] if isinstance(b, dict) else {}).get("summary", {})
    vals("SN-04 追溯含维修与烧录失败（repairs1 flash1 flash_failed1）", [
        ("repairs", 1, sm4.get("repairs")), ("flash", 1, sm4.get("flash")), ("flash_failed", 1, sm4.get("flash_failed")),
    ])

    # ---------- 6. 回收站：删除/恢复/彻底删除/清空 的精确剔除 ----------
    s1, _ = admin.delete("/api/reports/RPT-HA-002")   # ST-A 首测FAIL
    s2, _ = admin.delete("/api/reports/RPT-HA-007")   # ST-B 非首测PASS(SN-01)
    s, b = admin.get("/api/hub/dashboard?range=today")
    k = kpis(b)
    auto = b.get("repairs", {}).get("auto", {}) if isinstance(b, dict) else {}
    vals("删 2 份后看板精确剔除（13→11；SN-02 首测改判 R03；rework4→3）", [
        ("del", 200, s1), ("del2", 200, s2), ("tests", 11, k.get("tests")), ("passed", 8, k.get("passed")),
        ("failed", 3, k.get("failed")), ("units", 9, k.get("units")), ("yield%", 72.7, k.get("yield")),
        ("fpy%", 66.7, k.get("fpy")), ("rework", 3, auto.get("rework")), ("fixed", 2, auto.get("fixed")),
    ])
    s, b = admin.get("/api/hub/stats/stations?range=today")
    rows = {r.get("station_code"): r for r in b.get("stations", [])} if isinstance(b, dict) else {}
    s2, b2 = admin.get("/api/hub/sn/SN-02")
    sm2 = ((b2.get("sites") or [{}])[0] if isinstance(b2, dict) else {}).get("summary", {})
    vals("删除联动工站统计与追溯（ST-A 5/4/1 80%；ST-B 4/3/1；SN-02 剩1次）", [
        ("A.tests", 5, rows.get("ST-A", {}).get("tests")), ("A.yield%", 80.0, rows.get("ST-A", {}).get("yield")),
        ("B.tests", 4, rows.get("ST-B", {}).get("tests")), ("B.passed", 3, rows.get("ST-B", {}).get("passed")),
        ("SN-02.tests", 1, sm2.get("tests")),
    ])
    s1, _ = admin.post("/api/reports/RPT-HA-002/restore")
    s2, _ = admin.post("/api/reports/RPT-HA-007/restore")
    s, b = admin.get("/api/hub/dashboard?range=today")
    k = kpis(b)
    vals("恢复后指标完全复原（13/8/5 units9 yield61.5 fpy55.6）", [
        ("restore", 200, s1), ("tests", 13, k.get("tests")), ("passed", 8, k.get("passed")),
        ("units", 9, k.get("units")), ("yield%", 61.5, k.get("yield")), ("fpy%", 55.6, k.get("fpy")),
    ])
    admin.delete("/api/reports/RPT-HA-015")           # -10天 FAIL
    s1, _ = admin.delete("/api/reports/RPT-HA-015/purge")
    s2, _ = admin.get("/api/reports/RPT-HA-015")
    s3, b3 = admin.get("/api/hub/dashboard?range=30d")
    s4, b4 = admin.get("/api/hub/sn/SN-11")
    sm11 = ((b4.get("sites") or [{}])[0] if isinstance(b4, dict) else {}).get("summary", {})
    vals("purge 后报告彻底消失（详情404；30d 15→14；追溯仅剩登记 tests=0）", [
        ("purge", 200, s1), ("detail", 404, s2), ("30d.tests", 14, kpis(b3).get("tests")),
        ("trace.tests", 0, sm11.get("tests")),
    ], boundary=True)
    admin.delete("/api/reports/RPT-HA-014")           # -3天 PASS
    s1, b1 = admin.post("/api/reports/empty-trash")
    s2, b2 = admin.get("/api/reports?deleted=true")
    s3, b3 = admin.post("/api/reports/empty-trash")
    s4, b4 = admin.get("/api/hub/dashboard?range=7d")
    vals("清空回收站（count1→空→再清0；7d 回落到今日13）", [
        ("count", 1, b1.get("count")), ("trash", 0, b2.get("total")), ("again", 0, b3.get("count")),
        ("7d.tests", 13, kpis(b4).get("tests")),
    ], boundary=True)

    # ---------- 7. 幂等：重复注入同一批数据，所有计数不变 ----------
    s0, before = admin.get("/api/hub/dashboard?range=today")
    _, st_before = admin.get("/api/hub/stats/stations?range=today")
    _, ag_before = admin.get("/api/hub/stats/aging?range=today")
    _, fl_before = admin.get("/api/hub/stats/flash?range=today")
    d1 = tA.post("/api/v1/ingest/run", PAYLOADS["RPT-HA-001"])
    d2 = tB.post("/api/v1/ingest/run", PAYLOADS["RPT-HA-010"])
    d3 = tA.post("/api/v1/ingest/aging", aging1)
    d4 = tA.post("/api/v1/ingest/flash", flash)
    d5 = tA.post("/api/v1/ingest/scan", scan)
    d6 = tA.post("/api/v1/ingest/audit", audit)
    s1, after = admin.get("/api/hub/dashboard?range=today")
    _, st_after = admin.get("/api/hub/stats/stations?range=today")
    _, ag_after = admin.get("/api/hub/stats/aging?range=today")
    _, fl_after = admin.get("/api/hub/stats/flash?range=today")
    dup_ok = d1[1].get("duplicate") and d2[1].get("duplicate")
    same = (kpis(before) == kpis(after) and st_before.get("summary") == st_after.get("summary")
            and ag_before.get("summary") == ag_after.get("summary") and fl_before.get("summary") == fl_after.get("summary"))
    case("重复注入 run/aging/flash/scan/audit 幂等（duplicate=true，看板与统计完全不变）",
         all(d[0] == 200 for d in (d1, d2, d3, d4, d5, d6)) and dup_ok and same,
         "200×6 duplicate 计数不变", f"dup={dup_ok} same={same} kpis={kpis(after).get('tests')}")

    # ---------- 8. 报告查询边界与组合过滤 ----------
    s1, b1 = admin.get("/api/hub/reports?limit=200")
    s2, _ = admin.get("/api/hub/reports?limit=201")
    s3, _ = admin.get("/api/hub/reports?limit=0")
    s4, _ = admin.get("/api/hub/reports?offset=-1")
    case("管理页 limit 上界 200 合法 / 201、0、offset-1 → 422",
         s1 == 200 and s2 == 422 and s3 == 422 and s4 == 422, "200/422/422/422", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s1, b1 = admin.get("/api/hub/reports?station=ST-A&status=FAIL")
    s2, b2 = admin.get("/api/hub/reports?station=ST-B&status=PASS")
    s3, b3 = admin.get("/api/hub/reports?sn=SN-04")
    s4, b4 = admin.get("/api/hub/reports?station=ST-C")
    vals("多条件组合过滤精确（ST-A+FAIL=2；ST-B+PASS=3；SN-04=2；ST-C=2）", [
        ("A_FAIL", 2, b1.get("total")), ("B_PASS", 3, b2.get("total")), ("SN-04", 2, b3.get("total")),
        ("ST-C", 2, b4.get("total")),
    ])
    today_str = (base + timedelta(minutes=480)).strftime("%Y-%m-%d")
    s1, b1 = admin.get(f"/api/reports?date_from={today_str}")
    s2, b2 = admin.get(f"/api/reports?date_from={today_str}&date_to=2020-01-01")
    s3, _ = admin.get("/api/reports?date_from=2026-13-01")
    s4, _ = admin.get("/api/reports?date_to=2026/12/12")
    vals("日期边界：今日=13；from>to 为空；非法日期 422", [
        ("today", 13, b1.get("total")), ("inverted", 0, b2.get("total")), ("bad1", 422, s3), ("bad2", 422, s4),
    ], boundary=True)

    # ---------- 9. 云端站点隔离 ----------
    s1, b1 = cadmin.post("/api/hub/sites", {"code": "site-a", "name": "工厂A"})
    s2, b2 = cadmin.post("/api/hub/sites", {"code": "site-b", "name": "工厂B"})
    token_a = b1.get("token") if isinstance(b1, dict) else None
    token_b = b2.get("token") if isinstance(b2, dict) else None
    case("云端创建 site-a / site-b（201 + 站点 token）", s1 == 201 and s2 == 201 and token_a and token_b,
         "201×2 带 token", f"{s1}/{s2}")

    s1, _ = admin.put("/api/hub/uplink/config", {"url": cloud.base_url, "token": token_a, "interval_seconds": 5})
    s2, b2 = admin.post("/api/hub/uplink/test")
    s3, _ = admin.put("/api/hub/uplink/config", {"enabled": True})
    case("Hub 上报配置指向云端 site-a + 连接测试 + 启用", s1 == 200 and s2 == 200 and s3 == 200,
         "200×3", f"{s1}/{s2} {b2}/{s3}")

    def synced():
        admin.post("/api/hub/uplink/sync")
        _, st = admin.get("/api/hub/uplink")
        if isinstance(st, dict) and st.get("master_latest", 0) > 0 and st.get("master_cursor") == st.get("master_latest"):
            return st
        return None

    st = wait_until(synced, timeout=90)
    case("主数据上报追平（cursor==latest>0）", st is not None, "cursor==latest",
         f"cursor={st.get('master_cursor') if st else '?'} latest={st.get('master_latest') if st else '?'}")
    s, b = admin.post("/api/hub/uplink/backfill", {})
    queued = b.get("queued", 0) if isinstance(b, dict) else 0

    def backfilled():
        admin.post("/api/hub/uplink/sync")
        _, st2 = admin.get("/api/hub/uplink")
        if isinstance(st2, dict) and st2.get("reports_unsynced", 1) == 0:
            return st2
        return None

    st2 = wait_until(backfilled, timeout=120)
    case("补传 13 份存活报告（queued=13，unsynced→0）", s == 200 and queued == 13 and st2 is not None,
         "queued=13 unsynced=0", f"queued={queued} after={st2.get('reports_unsynced') if st2 else '超时'}")

    _, hub_ov = admin.get("/api/hub/overview")
    s, ov_a = cadmin.get("/api/hub/overview?site=site-a")
    ma = (ov_a.get("by_site", {}).get("site-a", {})) if isinstance(ov_a, dict) else {}
    vals("云端 site-a 概览=Hub 精确一致（报告13/近24h13过8/产品3/工站3/revision 追平）", [
        ("reports", 13, ma.get("reports", {}).get("count")), ("recent", 13, ma.get("reports", {}).get("recent")),
        ("recent_pass", 8, ma.get("reports", {}).get("recent_pass")),
        ("products", 3, ma.get("master", {}).get("products")), ("stations", 3, ma.get("master", {}).get("stations")),
        ("revision", hub_ov.get("master", {}).get("latest_revision"), ma.get("master", {}).get("latest_revision")),
        ("runs>=13", True, ma.get("runs", 0) >= 13),
    ])
    vals("历史老化/烧录不回补（启用前注入：云端 site-a 均为 0，符合 CLOUD_HUB.md）", [
        ("aging_cycles", 0, ma.get("aging_cycles")), ("flash_records", 0, ma.get("flash_records")),
    ])
    s, ov_all = cadmin.get("/api/hub/overview")
    totals0 = ov_all.get("totals", {}) if isinstance(ov_all, dict) else {}
    case("云端总览（未注入 site-b 前）：sites=2 totals.reports=13",
         s == 200 and totals0.get("sites") == 2 and totals0.get("reports") == 13,
         "sites2 reports13", f"{s} {totals0}")

    # 用 site-b token 直接向云端注入“另一家工厂”的主数据与测试数据
    sb = bearer(cloud.base_url, CLOUD_ROUTES, token_b)
    s, b = sb.post("/api/v1/uplink/master", {"since": 0, "latest": 2, "changes": [
        {"revision": 1, "entity": "product", "key": "MDL-X", "op": "upsert", "payload": {"name": "X产品"}},
        {"revision": 2, "entity": "station", "key": "ST-X", "op": "upsert", "payload": {"name": "X工站", "product_model": "MDL-X"}},
    ]})
    vals("site-b 直报主数据（applied2 skipped0 applied_to2 latest2）", [
        ("status", 200, s), ("applied", 2, b.get("applied")), ("skipped", 0, b.get("skipped")),
        ("applied_to", 2, b.get("applied_to")), ("latest", 2, b.get("latest")),
    ])
    px1 = run_payload(901, "ST-X", "SN-X1", "MDL-X", "PASS", today(120))
    px2 = run_payload(902, "ST-X", "SN-X2", "MDL-X", "FAIL", today(100))
    sx1, bx1 = sb.post("/api/v1/ingest/run", px1)
    sx2, bx2 = sb.post("/api/v1/ingest/run", px2)
    case("site-b token 直注 2 份报告（站点通用账号免工站校验）", sx1 == 200 and sx2 == 200,
         "200×2", f"{sx1} {bx1} / {sx2} {bx2}")
    s, ov_b = cadmin.get("/api/hub/overview?site=site-b")
    mb = ov_b.get("by_site", {}).get("site-b", {}) if isinstance(ov_b, dict) else {}
    s2, ov_a2 = cadmin.get("/api/hub/overview?site=site-a")
    ma2 = ov_a2.get("by_site", {}).get("site-a", {}) if isinstance(ov_a2, dict) else {}
    s3, ov_all2 = cadmin.get("/api/hub/overview")
    totals = ov_all2.get("totals", {}) if isinstance(ov_all2, dict) else {}
    vals("站点隔离：site-b 2份/1过/产品1工站1；site-a 不受影响仍13；totals=15=13+2", [
        ("b.reports", 2, mb.get("reports", {}).get("count")), ("b.recent_pass", 1, mb.get("reports", {}).get("recent_pass")),
        ("b.products", 1, mb.get("master", {}).get("products")), ("b.stations", 1, mb.get("master", {}).get("stations")),
        ("a.reports", 13, ma2.get("reports", {}).get("count")), ("a.products", 3, ma2.get("master", {}).get("products")),
        ("totals.reports", 15, totals.get("reports")), ("totals.runs", ma2.get("runs", 0) + mb.get("runs", 0), totals.get("runs")),
    ])
    s, db_b = cadmin.get("/api/hub/dashboard?range=today&site=site-b")
    kb = kpis(db_b)
    s2, rep_b = cadmin.get("/api/hub/reports?site=site-b")
    s3, rep_all = cadmin.get("/api/hub/reports")
    vals("云端看板/报告按站点隔离（site-b tests2 yield50；报告 b=2 全=15）", [
        ("b.tests", 2, kb.get("tests")), ("b.passed", 1, kb.get("passed")), ("b.yield%", 50.0, kb.get("yield")),
        ("rep_b", 2, rep_b.get("total")), ("rep_all", 15, rep_all.get("total")),
    ])
    s, tr = cadmin.get("/api/hub/sn/SN-01")
    sites_a = [x.get("site") for x in tr.get("sites", [])] if isinstance(tr, dict) else []
    s2, tr2 = cadmin.get("/api/hub/sn/SN-X1")
    sites_b = [x.get("site") for x in tr2.get("sites", [])] if isinstance(tr2, dict) else []
    vals("云端 SN 追溯按站点归属（SN-01 只在 site-a；SN-X1 只在 site-b）", [
        ("SN-01", ["site-a"], sites_a), ("SN-X1", ["site-b"], sites_b),
    ])

    # revision 只前进不后退
    s1, b1 = sb.post("/api/v1/uplink/master", {"since": 2, "latest": 2, "changes": [
        {"revision": 1, "entity": "product", "key": "MDL-X", "op": "upsert", "payload": {"name": "旧版本覆盖"}}]})
    s2, b2 = sb.post("/api/v1/uplink/master", {"since": 2, "latest": 3, "changes": [
        {"revision": 3, "entity": "product", "key": "MDL-Y", "op": "upsert", "payload": {"name": "Y产品"}}]})
    s3, b3 = sb.post("/api/v1/uplink/master", {"since": 5, "latest": 5, "changes": []})
    vals("revision 语义：旧版本 skipped；新版本 applied；空批 applied_to=since", [
        ("old.applied", 0, b1.get("applied")), ("old.skipped", 1, b1.get("skipped")), ("old.latest", 2, b1.get("latest")),
        ("new.applied", 1, b2.get("applied")), ("new.latest", 3, b2.get("latest")),
        ("empty.applied_to", 5, b3.get("applied_to")),
    ])
    s1, _ = sb.post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": [
        {"revision": 0, "entity": "product", "key": "K", "payload": {}}]})
    s2, _ = sb.post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": [
        {"revision": 9, "entity": "bad", "key": "K", "payload": {}}]})
    s3, _ = sb.post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": [
        {"revision": 9, "entity": "product", "key": "", "payload": {}}]})
    case("上报校验：revision0 / entity非法 / key空 → 422", s1 == 422 and s2 == 422 and s3 == 422,
         "422×3", f"{s1}/{s2}/{s3}", boundary=True)
    s1, _ = tA.post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": []})
    bad_tok = bearer(cloud.base_url, CLOUD_ROUTES, "wrong-token")
    s2, _ = bad_tok.post("/api/v1/ingest/run", px1)
    s3, _ = C(cloud.base_url, MODULE, routes=CLOUD_ROUTES).post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": []})
    case("鉴权边界：终端token调hub转发403 / 错token云端401 / 匿名401",
         s1 == 403 and s2 == 401 and s3 == 401, "403/401/401", f"{s1}/{s2}/{s3}", boundary=True)

    # ---------- 10. 站点管理边界 ----------
    s1, b1 = cadmin.post("/api/hub/sites", {"code": "site-a", "name": "重复"})
    s2, _ = cadmin.post("/api/hub/sites", {"code": "bad code!", "name": "x"})
    s3, _ = cadmin.post("/api/hub/sites", {"code": "", "name": "x"})
    s4, _ = cadmin.post("/api/hub/sites", {"code": "-abc", "name": "x"})
    case("站点编号边界：重复409 / 非法字符、空、横线开头 422",
         s1 == 409 and "已经存在" in str(b1) and s2 == 422 and s3 == 422 and s4 == 422,
         "409/422/422/422", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s1, b1 = cadmin.post("/api/hub/sites/site-b/token")
    new_b = b1.get("token") if isinstance(b1, dict) else None
    old_client = bearer(cloud.base_url, CLOUD_ROUTES, token_b)
    s2, _ = old_client.post("/api/v1/uplink/master", {"since": 0, "latest": 0, "changes": []})
    new_client = bearer(cloud.base_url, CLOUD_ROUTES, new_b or "")
    s3, _ = new_client.post("/api/v1/uplink/master", {"since": 0, "latest": 0, "changes": []})
    case("重置站点 token：旧 token 401 / 新 token 可用", s1 == 200 and new_b and s2 == 401 and s3 == 200,
         "200/401/200", f"{s1}/{s2}/{s3}", boundary=True)
    s1, _ = cadmin.put("/api/hub/sites/site-b/enabled", {"enabled": False})
    s2, _ = new_client.post("/api/v1/uplink/master", {"since": 0, "latest": 0, "changes": []})
    s3, _ = cadmin.put("/api/hub/sites/site-b/enabled", {"enabled": True})
    s4, _ = new_client.post("/api/v1/uplink/master", {"since": 0, "latest": 0, "changes": []})
    case("停用站点拒收上报（401/403），启用后恢复", s1 == 200 and s2 in (401, 403) and s3 == 200 and s4 == 200,
         "200/拒/200/200", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s1, b1 = cadmin.put("/api/hub/sites/site-b", {"name": "工厂B改"})
    s2, b2 = cadmin.get("/api/hub/sites")
    name_b = next((x.get("name") for x in b2 if x.get("code") == "site-b"), None) if isinstance(b2, list) else None
    s3, _ = cadmin.put("/api/hub/sites/site-b", {"name": ""})
    case("站点改名生效 / 空名 422", s1 == 200 and name_b == "工厂B改" and s3 == 422,
         "200 新名 / 422", f"{s1} name={name_b} / {s3}", boundary=True)
    s1, _ = cadmin.post("/api/repairs", {"sn": "SN-01"})
    s2, _ = cadmin.post("/api/mes/products", {"code": "HACK", "name": "x"})
    s3, _ = cadmin.post("/api/auth/users", {"username": "opx", "role": "operator", "password": "op123456"})
    case("云端只读：业务写 403 / 不允许创建操作工", s1 == 403 and s2 == 403 and s3 in (403, 422),
         "403/403/拒", f"{s1}/{s2}/{s3}", boundary=True)

    # ---------- 11. 更新接口只读边界（破坏性接口禁止执行） ----------
    s1, b1 = admin.get("/api/update")
    s2, b2 = admin.get("/api/update/windows")
    case("更新总览 200（version/platform）；GET /{platform} 无此路由（404/405）",
         s1 == 200 and b1.get("version") and s2 in (404, 405),
         "200 / 404或405", f"{s1} v={b1.get('version') if isinstance(b1, dict) else '?'} / {s2}", boundary=True)
    s1, b1 = admin.get("/api/update/github/config")
    s2, b2 = admin.put("/api/update/github/config", {"repo": "owner/repo", "proxy": "http://127.0.0.1:1", "token": "tk"})
    s3, b3 = admin.get("/api/update/github/config")
    vals("GitHub 配置：读/写合法（token 只写不读）", [
        ("get", 200, s1), ("put", 200, s2), ("has_token", True, b2.get("has_token")),
        ("回读has_token", True, b3.get("has_token")), ("不回显token", True, "token" not in b3),
    ])
    s1, _ = admin.put("/api/update/github/config", {"repo": "bad repo"})
    s2, _ = admin.put("/api/update/github/config", {"proxy": "ftp://x"})
    s3, b3 = admin.put("/api/update/github/config", {"token": ""})
    s4, b4 = admin.put("/api/update/github/config", {"repo": "owner/repo"})
    case("配置边界：repo非法/proxy非http 422；空串清token；缺省token保留",
         s1 == 422 and s2 == 422 and s3 == 200 and b3.get("has_token") is False and s4 == 200,
         "422/422/清除/200", f"{s1}/{s2}/{s3} {b3.get('has_token')}/{s4}", boundary=True)
    s1, b1 = admin.delete("/api/update/windows")
    case("删除不存在的更新包 → 404", s1 == 404, "404", f"{s1} {b1}", boundary=True)
    REC.case(nid(), "BLOCKED：破坏性更新接口不执行",
             expected="install-self/github/pull/upload 会下载并替换安装，属破坏性操作，按任务约束禁止执行",
             actual="未调用 POST /api/update/install-self、/api/update/github/pull、/api/update/upload（仅测试只读与配置校验边界）",
             passed=True, boundary=True, steps="BLOCKED-by-design")

    # 收尾：关闭上报，避免后台线程持续访问已停的云端
    admin.put("/api/hub/uplink/config", {"enabled": False})


if __name__ == "__main__":
    sys.exit(main())