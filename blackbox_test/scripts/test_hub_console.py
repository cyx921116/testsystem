# -*- coding: utf-8 -*-
"""Hub 控制台黑盒测试：看板/统计/报告中心/SN追溯/维修/流程发布下发/固件/审计/云端上报。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_hub_console.py
数据全部经 HTTP 注入（enroll 拿终端 token → /api/v1/ingest/*），不触碰项目源码。
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bb_common import BB_DIR, ENVS_DIR, RESULTS_DIR, HUB_ROUTES, Client, Env, Recorder, record_crash  # noqa: E402

MODULE = "hub_console"
REC = Recorder(MODULE)
_SEQ = 0


class C(Client):
    """两元组客户端：request 返回 (status, body)，便于断言。"""

    def request(self, method, path, payload=None, **kw):
        status, body, _headers = super().request(method, path, payload, **kw)
        return status, body

    def login(self, username, password):
        return self.post("/api/auth/login", {"username": username, "password": password})


def nid() -> str:
    global _SEQ
    _SEQ += 1
    return f"HCS-{_SEQ:03d}"


def case(title: str, ok: bool, expected: str, actual: str, *, boundary: bool = False,
         bug: dict | None = None, severity: str = "") -> bool:
    return REC.case(nid(), title, expected=expected, actual=actual, passed=bool(ok),
                    boundary=boundary, bug=bug, severity=severity)


def now_utc() -> datetime:
    return datetime.now(UTC)


def ts(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def main() -> int:
    # 清理旧结果与旧环境数据（均在 blackbox_test/ 下）
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        (RESULTS_DIR / name).unlink(missing_ok=True)
    env_dir = ENVS_DIR / "hub_console_hub"
    if env_dir.exists():
        shutil.rmtree(env_dir, ignore_errors=True)

    env = Env("hub_console_hub", 8828, 8738, 8748, role="hub")
    stub = None
    try:
        env.start()
        admin = C(env.base_url, MODULE, routes=HUB_ROUTES)
        anon = C(env.base_url, MODULE, routes=HUB_ROUTES)
        run_all(env, admin, anon)
        stub = globals().get("_STUB")
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash(MODULE, exc)
    finally:
        if stub is not None:
            stub.shutdown()
        env.stop()

    # 汇总 + 路由覆盖核对
    cases = [json.loads(line) for line in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines()]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    failed = len(cases) - passed
    boundary = sum(1 for c in cases if c["boundary"])
    hits = [json.loads(line) for line in (RESULTS_DIR / f"hits_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines()]
    hit_set = {h["hit"] for h in hits if h.get("hit")}
    templates = {f"{m} {item['path']}" for item in json.loads((BB_DIR / "routes_hub.json").read_text(encoding="utf-8"))
                 for m in item["methods"].split(",")}
    missing = sorted(templates - hit_set)
    print(f"\n==== 汇总: 用例 {len(cases)} | PASS {passed} | FAIL {failed} | 边界 {boundary} ====")
    print(f"==== 路由覆盖: {len(hit_set & templates)}/{len(templates)} ====")
    if missing:
        print("未覆盖路由:", missing)
    for c in cases:
        if c["status"] == "FAIL":
            print(f"[FAIL] {c['id']} {c['title']} | 期望: {c['expected']} | 实际: {c['actual']}")
    return 0


# ---------------------------------------------------------------- 数据与工具

REPORTS: list[dict] = []
TOKENS: dict[str, str] = {}


def dev(env: Env, station: str) -> Client:
    """带终端 token 的客户端（Authorization 头）。"""
    client = C(env.base_url, MODULE, routes=HUB_ROUTES)
    token = TOKENS[station]
    orig = client.request

    def request(method, path, payload=None, **kw):
        headers = {**(kw.pop("headers", None) or {}), "Authorization": f"Bearer {token}"}
        return orig(method, path, payload, headers=headers, **kw)

    client.request = request
    return client


def run_payload(idx: int, station: str, sn: str, model: str, status: str, finished: datetime,
                mes: str = "PENDING", flow_uid: str = "flowbbA") -> dict:
    report_no = f"RPT-BB-{idx:03d}"
    started = finished - timedelta(seconds=30)
    report_json = {
        "report_no": report_no, "sn": sn, "product_model": model, "station": station,
        "result": status, "flow_uid": flow_uid, "started_at": ts(started), "finished_at": ts(finished),
        "items": [
            {"name": "电压检查", "status": status, "message": "" if status == "PASS" else "电压超限"},
            {"name": "自检", "status": "PASS"},
        ],
    }
    return {
        "batch_id": f"bb-run-{idx}",
        "run": {"id": f"run-bb-{idx:03d}", "station": station, "sn": sn, "product_model": model,
                "flow_uid": flow_uid, "flow_version": 1, "operator": "op1", "status": status,
                "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 30000},
        "report": {"report_no": report_no, "status": status, "summary": {"result": status},
                   "report_json": report_json, "started_at": ts(started), "finished_at": ts(finished),
                   "duration_ms": 30000, "mes_status": mes, "mes_attempts": 1 if mes != "PENDING" else 0},
        "items": [
            {"item_id": "volt", "item_name": "电压检查", "sequence": 1, "status": status,
             "expected": "11.0~12.5", "actual": "12.1" if status == "PASS" else "9.8",
             "message": "" if status == "PASS" else "电压超限", "attempts": 1,
             "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 15000},
            {"item_id": "self", "item_name": "自检", "sequence": 2, "status": "PASS",
             "expected": "PASS", "actual": "PASS", "attempts": 1,
             "started_at": ts(started), "finished_at": ts(finished), "duration_ms": 15000},
        ],
    }


def wait_until(fn, timeout: float = 60, interval: float = 1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    return None


class RejectMasterStub:
    """假云端：/api/v1/uplink/master 一律 422（构造上报失败记录），其余 POST 201。"""

    def __init__(self, port: int):
        outer = self
        self.count = 0

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                outer.count += 1
                if self.path.split("?")[0] == "/api/v1/uplink/master":
                    status, body = 422, {"message": "云端拒绝这批主数据（测试构造）"}
                else:
                    status, body = 201, {"ok": True}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="bb-stub").start()

    def shutdown(self):
        self.httpd.shutdown()


# ---------------------------------------------------------------- 主流程

def run_all(env: Env, admin: Client, anon: Client) -> None:
    base = now_utc()
    # “今日”按东八区口径：把今日报告钳制在本地日界之后，避免跨午夜误差
    local = base + timedelta(minutes=480)
    day_start_utc = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(minutes=480)

    def today(seconds_ago: float) -> datetime:
        return max(base - timedelta(seconds=seconds_ago), day_start_utc + timedelta(seconds=5))

    # ---------- 1. 登录与权限 ----------
    status, body = admin.login("admin", "admin123")
    case("管理员 admin/admin123 登录", status == 200 and body.get("user", {}).get("role") == "admin",
         "200 且角色 admin", f"{status} {body}")
    s1, me = admin.get("/api/auth/me")
    s2, feats = admin.get("/api/auth/features")
    s3, hints = admin.get("/api/auth/login-hints")
    s4, health = admin.get("/api/health")
    case("me/features/login-hints/health 基础接口", all(s == 200 for s in (s1, s2, s3, s4)),
         "全部 200", f"{s1}/{s2}/{s3}/{s4}")
    bad = C(env.base_url, MODULE, routes=HUB_ROUTES)
    s_bad, _ = bad.login("admin", "wrong-pass")
    s_anon, _ = anon.get("/api/hub/dashboard")
    case("错误密码登录 401 / 未登录访问看板 401", s_bad == 401 and s_anon == 401,
         "401/401", f"{s_bad}/{s_anon}", boundary=True)

    status, body = admin.post("/api/auth/users", {"username": "bbop", "display_name": "黑盒操作工",
                                                  "role": "operator", "password": "op123456"})
    case("创建操作工账号", status == 201, "201", f"{status} {body}")
    op = C(env.base_url, MODULE, routes=HUB_ROUTES)
    status, _ = op.login("bbop", "op123456")
    s2, _ = op.get("/api/hub/dashboard")
    case("操作工登录且可读看板", status == 200 and s2 == 200, "200/200", f"{status}/{s2}")

    # ---------- 2. 主数据 / 接入 / 注入 ----------
    ok = True
    detail = []
    for payload in ({"code": "BBM-100", "name": "黑盒产品100"}, {"code": "BBM-200", "name": "黑盒产品200"}):
        s, b = admin.post("/api/mes/products", payload)
        ok &= s == 201
        detail.append(f"product {s}")
    for payload in ({"code": "ST01", "name": "工站一", "product_model": "BBM-100", "line": "L1"},
                    {"code": "ST02", "name": "工站二", "product_model": "BBM-200", "line": "L1"}):
        s, b = admin.post("/api/mes/stations", payload)
        ok &= s == 201
        detail.append(f"station {s}")
    s, b = admin.get("/api/mes/products")
    ok &= s == 200 and len(b.get("items", [])) >= 2
    s, b = admin.get("/api/mes/stations")
    ok &= s == 200
    case("创建产品/工站主数据并列表", ok, "201×4 + 列表 200", "; ".join(detail))
    s1, b1 = admin.post("/api/mes/stations", {"code": "BAD CODE!", "name": "x"})
    s2, b2 = admin.post("/api/mes/products", {"code": "", "name": "x"})
    s3, b3 = admin.post("/api/mes/products", {"code": "BBM-100", "name": "重复"})
    case("主数据编号边界：空白/空码/重复", s1 == 422 and s2 == 422 and s3 == 409,
         "422/422/409", f"{s1}/{s2}/{s3}", boundary=True)

    for station, device_id in (("ST01", "bbdev0001"), ("ST02", "bbdev0002")):
        s, b = admin.post("/api/hub/enrollment/codes", {"station_code": station, "note": "黑盒", "days": 3})
        assert s == 201, f"接入码生成失败 {s} {b}"
        s, b = anon.post("/api/v1/enroll", {"code": b["enroll_code"], "station_code": station,
                                            "device_id": device_id, "app_version": "0.9.0", "name": f"终端{station}"})
        assert s == 200 and b.get("token"), f"接入失败 {s} {b}"
        TOKENS[station] = b["token"]
    case("专属接入码生成 + 两台终端自助接入", len(TOKENS) == 2, "201+200 拿到 token", f"tokens={list(TOKENS)}")
    s1, b1 = anon.post("/api/v1/enroll", {"code": "WRONG-CODE", "station_code": "ST01", "device_id": "bbdev0009"})
    s2, b2 = anon.post("/api/v1/enroll", {"code": "x", "station_code": "ST01", "device_id": "short"})
    case("错误接入码 403 / device_id 过短 422", s1 == 403 and s2 == 422, "403/422", f"{s1}/{s2}", boundary=True)

    t1 = dev(env, "ST01")
    t2 = dev(env, "ST02")
    payload = run_payload(1, "ST01", "SN-A1", "BBM-100", "PASS", today(600), "SUCCESS")
    s, b = t1.post("/api/v1/ingest/run", payload)
    s2, b2 = t1.post("/api/v1/ingest/run", payload)
    case("ingest run 正常 + 重复幂等", s == 200 and b.get("ok") and s2 == 200 and b2.get("duplicate"),
         "200 ok / 200 duplicate", f"{s} {b} / {s2} {b2}")
    REPORTS.append(payload)
    tampered = json.loads(json.dumps(payload))
    tampered["report"]["report_json"]["extra"] = "changed"
    s_tam, b_tam = t1.post("/api/v1/ingest/run", tampered)
    bad_id = json.loads(json.dumps(payload))
    bad_id["run"]["id"] = "../evil"
    bad_id["report"]["report_no"] = "RPT-BB-X1"
    s1, b1 = t1.post("/api/v1/ingest/run", bad_id)
    no_report = {"run": {"id": "run-bb-x2", "station": "ST01", "sn": "SN-X", "status": "PASS"}}
    s2, b2 = t1.post("/api/v1/ingest/run", no_report)
    case("同报告号不同内容 409 / run.id 非法 / 正式测试缺报告 422",
         s_tam == 409 and s1 == 422 and s2 == 422, "409/422/422", f"{s_tam}/{s1}/{s2}", boundary=True)
    other = run_payload(90, "NO-ST", "SN-X", "BBM-100", "PASS", today(60))
    s1, b1 = t1.post("/api/v1/ingest/run", other)
    no_token = C(env.base_url, MODULE, routes=HUB_ROUTES)
    s2, b2 = no_token.post("/api/v1/ingest/run", payload)
    case("未知工站 409 station_missing / 无 token 401",
         s1 == 409 and (b1.get("detail") or {}).get("code") == "station_missing" and s2 == 401,
         "409+code / 401", f"{s1} {b1} / {s2}", boundary=True)

    plan = [
        (2, "ST01", "SN-A2", "BBM-100", "FAIL", today(500), "FAILED"),
        (3, "ST01", "SN-A2", "BBM-100", "PASS", today(400), "SUCCESS"),
        (4, "ST01", "SN-A3", "BBM-100", "PASS", today(300), "SUCCESS"),
        (5, "ST01", "SN-A4", "BBM-100", "FAIL", today(200), "PENDING"),
        (6, "ST01", "SN-A5", "BBM-100", "PASS", today(100), "SUCCESS"),
        (7, "ST02", "SN-B1", "BBM-200", "PASS", today(90), "SUCCESS"),
        (8, "ST02", "SN-B2", "BBM-200", "FAIL", today(80), "FAILED"),
        (9, "ST01", "SN-C1", "BBM-100", "PASS", base - timedelta(days=3), "PENDING"),
        (10, "ST01", "SN-C2", "BBM-100", "FAIL", base - timedelta(days=3), "PENDING"),
        (11, "ST01", "SN-D1", "BBM-100", "PASS", base - timedelta(days=10), "PENDING"),
        (12, "ST01", "SN-E1", "BBM-100", "FAIL", base - timedelta(days=40), "PENDING"),
    ]
    ok = True
    for idx, station, sn, model, result, finished, mes in plan:
        p = run_payload(idx, station, sn, model, result, finished, mes)
        client = t1 if station == "ST01" else t2
        s, b = client.post("/api/v1/ingest/run", p)
        ok &= s == 200 and b.get("ok")
        REPORTS.append(p)
    dbg = {"batch_id": "bb-dbg", "run": {"id": "run-dbg-1", "station": "ST01", "sn": "SN-DBG",
                                         "product_model": "BBM-100", "flow_uid": "flowbbA", "debug": True,
                                         "operator": "op1", "status": "PASS", "finished_at": ts(today(70)),
                                         "duration_ms": 5000},
           "items": [{"item_id": "d1", "item_name": "电压检查", "sequence": 1, "status": "PASS",
                      "duration_ms": 5000, "finished_at": ts(today(70))}]}
    s, b = t1.post("/api/v1/ingest/run", dbg)
    ok &= s == 200
    case("批量注入 11 份报告（多产品/工站/日期，PASS+FAIL）+1 调试运行", ok, "全部 200 ok", f"ok={ok}")

    # 老化：两个任务、每轮数据
    aging1 = {
        "station": "ST01", "seq": 10, "batch_id": "bb-aging-1",
        "job": {"id": "AGJ1", "name": "老化任务一", "product_model": "BBM-100", "script_name": "老化循环检查",
                "script_version": 1, "operator": "op1", "config": {}, "created_at": ts(today(3600))},
        "channels": [
            {"channel_no": 1, "sn": "SN-AG1", "status": "PASS", "cycle_count": 3, "pass_count": 3, "fail_count": 0,
             "elapsed_s": 3000, "started_at": ts(today(3600)), "finished_at": ts(today(150)),
             "stats": {}, "values": {"voltage": 12.2}},
            {"channel_no": 2, "sn": "SN-AG2", "status": "FAIL", "cycle_count": 2, "pass_count": 1, "fail_count": 1,
             "first_fail_cycle": 2, "last_message": "电压跌落", "elapsed_s": 2000,
             "started_at": ts(today(3600)), "finished_at": ts(today(120)), "stats": {}, "values": {"voltage": 9.5}},
        ],
        "cycles": [
            {"local_id": 101, "job_id": "AGJ1", "channel_no": 1, "cycle_no": 1, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(3500)), "duration_ms": 60000, "values": {"voltage": 12.0}},
            {"local_id": 102, "job_id": "AGJ1", "channel_no": 1, "cycle_no": 2, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(3000)), "duration_ms": 60000, "values": {"voltage": 12.1}},
            {"local_id": 103, "job_id": "AGJ1", "channel_no": 1, "cycle_no": 3, "sn": "SN-AG1", "status": "PASS",
             "started_at": ts(today(2500)), "duration_ms": 60000, "values": {"voltage": 12.2}},
            {"local_id": 104, "job_id": "AGJ1", "channel_no": 2, "cycle_no": 1, "sn": "SN-AG2", "status": "PASS",
             "started_at": ts(today(3000)), "duration_ms": 60000, "values": {"voltage": 12.0}},
            {"local_id": 105, "job_id": "AGJ1", "channel_no": 2, "cycle_no": 2, "sn": "SN-AG2", "status": "FAIL",
             "started_at": ts(today(2500)), "duration_ms": 60000, "message": "电压跌落", "values": {"voltage": 9.5}},
        ],
    }
    aging2 = {
        "station": "ST02", "seq": 10, "batch_id": "bb-aging-2",
        "job": {"id": "AGJ2", "name": "老化任务二", "product_model": "BBM-200", "script_name": "老化循环检查",
                "script_version": 1, "operator": "op1", "config": {}, "created_at": ts(today(1800))},
        "channels": [{"channel_no": 1, "sn": "SN-AG3", "status": "PASS", "cycle_count": 1, "pass_count": 1,
                      "fail_count": 0, "elapsed_s": 600, "started_at": ts(today(1800)),
                      "finished_at": ts(today(60)), "stats": {}, "values": {"voltage": 12.3}}],
        "cycles": [{"local_id": 201, "job_id": "AGJ2", "channel_no": 1, "cycle_no": 1, "sn": "SN-AG3",
                    "status": "PASS", "started_at": ts(today(1000)), "duration_ms": 60000,
                    "values": {"voltage": 12.3}}],
    }
    s1, b1 = t1.post("/api/v1/ingest/aging", aging1)
    s2, b2 = t2.post("/api/v1/ingest/aging", aging2)
    case("老化注入：2 任务 3 通道 6 轮次", s1 == 200 and b1.get("cycles") == 5 and s2 == 200 and b2.get("cycles") == 1,
         "200 cycles=5 / 200 cycles=1", f"{s1} {b1} / {s2} {b2}")

    flash = {"station": "ST01", "seq": 5, "batch_id": "bb-flash-1",
             "records": [
                 {"local_id": 1, "run_id": "run-bb-001", "sn": "SN-A1", "operator": "op1", "product_model": "BBM-100",
                  "firmware_name": "bbfw.bin", "firmware_version": "1.0", "backend": "jlink", "ok": True,
                  "message": "", "duration_ms": 5000, "finished_at": ts(today(50))},
                 {"local_id": 2, "sn": "SN-A4", "operator": "op1", "product_model": "BBM-100",
                  "firmware_name": "bbfw.bin", "firmware_version": "1.0", "backend": "jlink", "ok": False,
                  "message": "校验失败，读到 0x1F", "duration_ms": 4000, "finished_at": ts(today(40))}],
             "job": {"id": 1, "profile": "默认", "backend": "jlink", "status": "OK", "progress": 100,
                     "firmware_name": "bbfw.bin", "created_at": ts(today(100)), "started_at": ts(today(90)),
                     "finished_at": ts(today(50)), "duration_ms": 40000}}
    scan = {"station": "ST01", "batch_id": "bb-scan-1", "events": [
        {"id": 1, "sn": "SN-A1", "product_model": "BBM-100", "flow_uid": "flowbbA", "username": "op1",
         "can_start": True, "reason": "ok", "created_at": ts(today(650))},
        {"id": 2, "sn": "SN-A2", "product_model": "BBM-100", "flow_uid": "flowbbA", "username": "op1",
         "can_start": False, "reason": "passed", "created_at": ts(today(450))},
        {"id": 3, "sn": "SN-X", "product_model": "BBM-100", "flow_uid": "flowbbA", "username": "op1",
         "can_start": False, "reason": "binding", "created_at": ts(today(440))}]}
    audit = {"station": "ST01", "batch_id": "bb-audit-1", "records": [
        {"id": 1, "created_at": ts(today(600)), "username": "op1", "role": "operator", "action": "test.start",
         "target": "SN-A1", "detail": {}, "ip": "127.0.0.1", "status_code": 200, "success": True},
        {"id": 2, "created_at": ts(today(500)), "username": "op1", "role": "operator", "action": "test.finish",
         "target": "SN-A2", "detail": {}, "ip": "127.0.0.1", "status_code": 500, "success": False}]}
    s1, b1 = t1.post("/api/v1/ingest/flash", flash)
    s2, b2 = t1.post("/api/v1/ingest/scan", scan)
    s3, b3 = t1.post("/api/v1/ingest/audit", audit)
    case("烧录 2 条+任务 / 扫码 3 条 / 终端审计 2 条注入",
         s1 == 200 and b1.get("count") == 2 and s2 == 200 and b2.get("count") == 3 and s3 == 200 and b3.get("count") == 2,
         "200 count=2/3/2", f"{s1} {b1} / {s2} {b2} / {s3} {b3}")

    mes_event = {"report_no": "RPT-BB-005", "action": "mes", "seq": 5,
                 "mes": {"status": "SUCCESS", "attempts": 1, "uploaded_at": ts(today(30)), "response": "OK"},
                 "logs": [{"attempt": 1, "success": True, "response": "OK", "created_at": ts(today(30))}]}
    s, b = t1.post("/api/v1/ingest/report-state", mes_event)
    s2, b2 = admin.get("/api/reports/RPT-BB-005")
    case("MES 状态事件改写报告 mes_status", s == 200 and s2 == 200 and b2.get("mes_status") == "SUCCESS",
         "200 且 mes_status=SUCCESS", f"{s} / {s2} {b2.get('mes_status') if isinstance(b2, dict) else b2}")

    s1, b1 = t1.post("/api/v1/status", {"device_id": "bbdev0001", "app_version": "0.9.0", "master_cursor": 0,
                                        "run": {"run_id": "run-live", "sn": "SN-LIVE", "product_model": "BBM-100",
                                                "flow_uid": "flowbbA", "total": 2, "done": 1, "passed": 1}})
    time.sleep(1.2)
    s2, b2 = t1.post("/api/v1/status", {"device_id": "bbdev0001", "app_version": "0.9.0", "master_cursor": 0})
    s3, b3 = t1.post("/api/v1/handshake", {"device_id": "bbdev0001", "app_version": "0.9.0", "station_code": "ST01"})
    case("终端心跳×2 + 握手", s1 == 200 and s2 == 200 and s3 == 200 and b3.get("station_code") == "ST01",
         "200×3 握手带工站", f"{s1}/{s2}/{s3}")
    s, b = t1.get("/api/v1/master/changes?since=0&limit=500")
    has_master = s == 200 and any(c.get("entity") == "station" for c in b.get("changes", []))
    case("终端拉取主数据变更", has_master, "200 且含 station 变更", f"{s} changes={len(b.get('changes', [])) if isinstance(b, dict) else '?'}")
    s, b = t1.post("/api/v1/master/push", {"entity": "product", "key": "BBM-300", "op": "upsert",
                                           "base_revision": 0, "payload": {"name": "终端推送产品"}})
    case("终端推送主数据（BBM-300）", s == 200 and b.get("revision", 0) > 0, "200 接受", f"{s} {b}")

    # ---------- 3. 看板 ----------
    s, b = admin.get("/api/hub/dashboard?range=today")
    k = b.get("kpis", {}) if isinstance(b, dict) else {}
    ok = (s == 200 and k.get("tests") == 8 and k.get("passed") == 5 and k.get("units") == 7
          and abs((k.get("yield") or 0) - 62.5) < 1e-6 and abs((k.get("fpy") or 0) - 400 / 7) < 0.06)
    case("今日看板指标与注入数据一致", ok, "tests=8 passed=5 units=7 yield=62.5% fpy≈57.1%",
         f"{s} kpis={ {x: k.get(x) for x in ('tests', 'passed', 'units', 'yield', 'fpy')} }")
    auto = (b.get("repairs", {}).get("auto", {}) if isinstance(b, dict) else {})
    case("返修自动统计（首测失败 3 / 复测合格 1）", auto.get("rework") == 3 and auto.get("fixed") == 1,
         "rework=3 fixed=1", f"{auto}")
    s7, b7 = admin.get("/api/hub/dashboard?range=7d")
    s30, b30 = admin.get("/api/hub/dashboard?range=30d")
    s24, b24 = admin.get("/api/hub/dashboard?range=24h")
    case("区间 24h/7d/30d 计数", s7 == 200 and b7["kpis"]["tests"] == 10 and s30 == 200
         and b30["kpis"]["tests"] == 11 and s24 == 200,
         "7d=10 30d=11 24h=200", f"{s7}/{b7.get('kpis', {}).get('tests')} {s30}/{b30.get('kpis', {}).get('tests')} {s24}")
    s1, b1 = admin.get("/api/hub/dashboard?range=90d")
    s2, b2 = admin.get("/api/hub/dashboard?range=")
    case("非法 range 422 / 空 range 默认 today", s1 == 422 and s2 == 200 and b2.get("range") == "today",
         "422 / 200 today", f"{s1} / {s2} {b2.get('range') if isinstance(b2, dict) else ''}", boundary=True)
    sp, bp = admin.get("/api/hub/dashboard?range=today&product=BBM-200")
    ss, bs = admin.get("/api/hub/dashboard?range=today&station=ST01")
    case("看板产品/工站过滤", sp == 200 and bp["kpis"]["tests"] == 2 and ss == 200 and bs["kpis"]["tests"] == 6,
         "BBM-200=2 ST01=6", f"{bp.get('kpis', {}).get('tests')}/{bs.get('kpis', {}).get('tests')}")
    s, b = admin.get("/api/hub/dashboard/settings")
    case("看板设置默认值", s == 200 and b.get("daily_target") == 0 and b.get("aging_pass_keep_days") == 0,
         "200 全 0", f"{s} {b}")
    s, b = admin.put("/api/hub/dashboard/settings", {"daily_target": 100})
    s2, b2 = admin.get("/api/hub/dashboard?range=today")
    ach = b2.get("kpis", {}).get("achievement")
    ok = s == 200 and b.get("daily_target") == 100 and ach is not None and abs(ach - 7.0) < 1e-6
    s0, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": 0})
    ok &= s0 == 200
    case("设置日目标 100 → 达成率 7%，0=不显示", ok, "200 achievement=7.0；0 合法", f"{s} ach={ach} s0={s0}", boundary=True)
    s1, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": -1})
    s2, _ = admin.put("/api/hub/dashboard/settings", {"daily_target": 10000001})
    s3, _ = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 3651})
    s4, b4 = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 3650})
    s5, _ = admin.put("/api/hub/dashboard/settings", {"aging_pass_keep_days": 0})
    case("设置边界：日目标 -1/10000001、保留天数 3651 拒；3650 与 0 合法",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 200 and s5 == 200,
         "422/422/422/200/200", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)
    s, b = admin.get("/api/hub/dashboard?range=today")
    ex = b if isinstance(b, dict) else {}
    ok = (ex.get("scans", {}).get("total") == 3 and ex.get("scans", {}).get("allowed") == 1
          and ex.get("debug", {}).get("runs") == 1 and ex.get("flash", {}).get("total") == 2
          and ex.get("aging", {}).get("cycles") == 6 and ex.get("mes", {}).get("used") is True)
    case("看板扩展块：扫码/调试/烧录/老化/MES", ok, "scans3(1放行) debug1 flash2 aging6轮 mes.used",
         f"scans={ex.get('scans', {}).get('total')} debug={ex.get('debug', {}).get('runs')} "
         f"flash={ex.get('flash', {}).get('total')} aging={ex.get('aging', {}).get('cycles')} mes={ex.get('mes', {}).get('used')}")

    # ---------- 4. 统计 ----------
    s, b = admin.get("/api/hub/stats/aging?range=today")
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    ok = (s == 200 and sm.get("jobs") == 2 and sm.get("units") == 3 and sm.get("units_pass") == 2
          and sm.get("units_fail") == 1 and abs((sm.get("pass_rate") or 0) - 200 / 3) < 0.06
          and sm.get("cycles") == 6 and sm.get("cycles_pass") == 5)
    case("老化统计今日口径（台按结束时间/轮次按开始）", ok,
         "jobs2 units3 pass2 fail1 rate≈2/3 cycles6 pass5", f"{s} {sm}")
    s1, b1 = admin.get("/api/hub/stats/aging?range=7d")
    s2, b2 = admin.get("/api/hub/stats/aging?range=bad")
    s3, b3 = admin.get("/api/hub/stats/aging?range=today&station=NO-ST")
    ok = (s1 == 200 and s2 == 422 and s3 == 200
          and b3.get("summary", {}).get("jobs") == 0 and b3.get("by_job") == [])
    case("老化统计 7d 正常 / 非法 range 422 / 未知工站空结构不 500", ok,
         "200/422/200 空结构", f"{s1}/{s2}/{s3} jobs={b3.get('summary', {}).get('jobs') if isinstance(b3, dict) else '?'}", boundary=True)
    s, b = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&points=100&rows=100")
    metrics = {m["name"]: m for m in b.get("metrics", [])} if isinstance(b, dict) else {}
    ok = s == 200 and "voltage" in metrics and metrics["voltage"]["n"] == 5 and b.get("cycles") == 5
    s2, b2 = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&channel=1")
    ok &= s2 == 200 and (b2.get("channel") or {}).get("sn") == "SN-AG1"
    case("老化监控变量曲线（voltage n=5，通道详情）", ok, "200 voltage.n=5 channel.sn=SN-AG1",
         f"{s} n={metrics.get('voltage', {}).get('n')} / {s2} {b2.get('channel', {}).get('sn') if isinstance(b2, dict) else ''}")
    s1, _ = admin.get("/api/hub/stats/aging/metrics")
    s2, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=NO-JOB")
    s3, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&channel=0")
    s4, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&channel=1025")
    case("曲线缺参 422 / 未知任务 404 / channel 越界 0/1025 → 422",
         s1 == 422 and s2 == 404 and s3 == 422 and s4 == 422, "422/404/422/422", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s1, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&points=9")
    s2, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&points=2001")
    s3, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&rows=20001")
    s4, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ1&points=10&rows=10")
    case("points 9/2001、rows 20001 拒；下界 10 合法", s1 == 422 and s2 == 422 and s3 == 422 and s4 == 200,
         "422/422/422/200", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s, b = admin.get("/api/hub/stats/flash?range=today")
    sm = b.get("summary", {}) if isinstance(b, dict) else {}
    ok = s == 200 and sm.get("records") == 2 and sm.get("ok") == 1 and abs((sm.get("rate") or 0) - 50.0) < 1e-6 and sm.get("jobs") == 1
    case("烧录统计今日（2 条成功率 50%，1 任务）", ok, "records2 ok1 rate50.0 jobs1", f"{s} {sm}")
    s, b = admin.get("/api/hub/stats/items?range=today")
    names = [i.get("item") for i in b.get("items", [])] if isinstance(b, dict) else []
    s2, b2 = admin.get("/api/hub/stats/items?range=today&item=" + q("电压检查"))
    s3, _ = admin.get("/api/hub/stats/items?range=today&item=" + q("不存在的项"))
    case("测试项分析（列表含电压检查/单项明细/未知项 404）",
         s == 200 and "电压检查" in names and s2 == 200 and b2.get("item", {}).get("item") == "电压检查" and s3 == 404,
         "200 含电压检查 / 200 明细 / 404", f"{s} {names} / {s2} / {s3}", boundary=True)
    s, b = admin.get("/api/hub/stats/stations?range=today")
    rows = {r.get("station_code"): r for r in b.get("stations", b.get("items", []))} if isinstance(b, dict) else {}
    ok = s == 200 and "ST01" in rows and "ST02" in rows
    case("工站效率（ST01/ST02 有测试量，心跳后有在线时长）", ok, "200 含两工站", f"{s} keys={list(rows)}")
    s1, b1 = admin.get("/api/hub/stats/audit?range=today&source=terminal")
    s2, b2 = admin.get("/api/hub/stats/audit?range=today&source=console")
    term_ok = s1 == 200 and any(r.get("action") == "test.start" for r in b1.get("events", []))
    cons_ok = s2 == 200 and b2.get("summary", {}).get("events", 0) > 0
    case("操作日志：终端注入记录 + 控制台写操作", term_ok and cons_ok, "terminal 含 test.start；console events>0",
         f"{s1} term_ok={term_ok} / {s2} console_events={b2.get('summary', {}).get('events') if isinstance(b2, dict) else '?'}")
    s1, _ = admin.get("/api/hub/stats/audit?source=bad")
    s2, _ = admin.get("/api/hub/stats/audit?limit=0")
    s3, _ = admin.get("/api/hub/stats/audit?limit=501")
    case("操作日志 source 非法 / limit 0/501 → 422", s1 == 422 and s2 == 422 and s3 == 422,
         "422×3", f"{s1}/{s2}/{s3}", boundary=True)

    stale = json.loads(json.dumps(aging1))
    stale["seq"] = 1
    stale["channels"][0]["status"] = "RUNNING"
    s, b = t1.post("/api/v1/ingest/aging", stale)
    rebind = {"station": "ST01", "seq": 11, "job": aging1["job"],
              "channels": [{"channel_no": 1, "sn": "SN-AG9", "status": "RUNNING", "cycle_count": 0,
                            "pass_count": 0, "fail_count": 0}]}
    s2, b2 = t1.post("/api/v1/ingest/aging", rebind)
    s3, b3 = admin.get("/api/hub/sn/SN-AG1")
    archived = s3 == 200 and any((site.get("aging") or {}).get("cycles") or (site.get("aging") or {}).get("units")
                                 for site in b3.get("sites", []))
    case("老化 seq 陈旧快照丢弃 + 通道换绑归档旧台", s == 200 and b.get("dropped", 0) >= 1 and s2 == 200 and archived,
         "dropped≥1；SN-AG1 追溯仍有老化记录", f"dropped={b.get('dropped')} rebind={s2} archived={archived}", boundary=True)
    j3 = {"station": "ST01", "seq": 1, "job": {"id": "AGJ3", "name": "将被删除", "product_model": "BBM-100",
                                              "created_at": ts(today(100))}, "channels": [], "cycles": []}
    t1.post("/api/v1/ingest/aging", j3)
    tomb = {"station": "ST01", "seq": 2, "job": {"id": "AGJ3"}, "deleted": True}
    s, b = t1.post("/api/v1/ingest/aging", tomb)
    late = {"station": "ST01", "seq": 3, "cycles": [{"local_id": 301, "job_id": "AGJ3", "channel_no": 1,
                                                     "cycle_no": 1, "sn": "SN-X", "status": "PASS",
                                                     "started_at": ts(today(50))}]}
    s2, b2 = t1.post("/api/v1/ingest/aging", late)
    s3, _ = admin.get("/api/hub/stats/aging/metrics?station=ST01&job=AGJ3")
    case("老化任务墓碑：删除后晚到数据拒收、曲线 404",
         s == 200 and s2 == 200 and b2.get("dropped", 0) >= 1 and s3 == 404,
         "dropped≥1 且 metrics 404", f"{s}/{s2} dropped={b2.get('dropped')} metrics={s3}", boundary=True)

    # ---------- 5. 报告中心 ----------
    s, b = admin.get("/api/reports")
    case("报告列表默认 total=12", s == 200 and b.get("total") == 12, "200 total=12", f"{s} total={b.get('total')}")
    s1, b1 = admin.get("/api/reports?sn=SN-A")
    s2, b2 = admin.get("/api/reports?status=FAIL")
    case("SN 模糊 + FAIL 过滤", s1 == 200 and b1.get("total") == 6 and s2 == 200 and b2.get("total") == 5,
         "SN-A=6 FAIL=5", f"{b1.get('total')}/{b2.get('total')}")
    s1, _ = admin.get("/api/reports?status=BAD")
    s2, _ = admin.get("/api/reports?mes_status=BAD")
    case("status/mes_status 非法值 422", s1 == 422 and s2 == 422, "422/422", f"{s1}/{s2}", boundary=True)
    today_str = (base + timedelta(minutes=480)).strftime("%Y-%m-%d")
    s1, b1 = admin.get(f"/api/reports?date_from={today_str}")
    s2, b2 = admin.get("/api/reports?station=ST02")
    s3, b3 = admin.get("/api/reports?product_model=BBM-100&mes_status=SUCCESS")
    case("日期/工站/型号+MES 过滤", s1 == 200 and b1.get("total") == 8 and b2.get("total") == 2 and s3 == 200 and b3.get("total") == 5,
         "今日=8 ST02=2 BBM-100+SUCCESS=5", f"{b1.get('total')}/{b2.get('total')}/{b3.get('total')}")
    s1, b1 = admin.get(f"/api/reports?date_from={today_str}&date_to=2020-01-01")
    s2, _ = admin.get("/api/reports?date_from=2026-13-01")
    s3, _ = admin.get("/api/reports?date_to=2026/12/12")
    case("日期倒置为空 / 非法日期 422", s1 == 200 and b1.get("total") == 0 and s2 == 422 and s3 == 422,
         "空/422/422", f"{b1.get('total')}/{s2}/{s3}", boundary=True)
    s1, _ = admin.get("/api/reports?limit=0")
    s2, _ = admin.get("/api/reports?limit=201")
    s3, _ = admin.get("/api/reports?offset=-1")
    s4, b4 = admin.get("/api/reports?offset=100000")
    s5, b5 = admin.get("/api/reports?limit=1&offset=1")
    s6, b6 = admin.get("/api/reports?limit=1&offset=0")
    ok = (s1 == 422 and s2 == 422 and s3 == 422 and s4 == 200 and b4.get("items") == []
          and s5 == 200 and len(b5.get("items", [])) == 1
          and b5["items"][0]["report_no"] != b6["items"][0]["report_no"])
    case("分页边界：limit 0/201、offset -1 拒；超大 offset 空；limit=1 两页不重叠", ok,
         "422×3 / 空 items / 两页不同报告", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)
    s1, _ = admin.get("/api/reports/RPT-NO-SUCH")
    s2, _ = admin.get("/api/reports/RPT-NO-SUCH/download")
    case("缺失报告详情/下载 404", s1 == 404 and s2 == 404, "404/404", f"{s1}/{s2}", boundary=True)
    s1, b1 = admin.get("/api/reports/RPT-BB-002")
    s2, b2 = admin.get("/api/reports/RPT-BB-002/download")
    original = next(p for p in REPORTS if p["report"]["report_no"] == "RPT-BB-002")["report"]["report_json"]
    ok = s1 == 200 and s2 == 200 and b2 == original and b1.get("sn") == "SN-A2"
    case("报告详情 + 下载 JSON 与注入完全一致", ok, "下载内容==注入 report_json", f"{s1}/{s2} equal={b2 == original}")

    s1, b1 = admin.delete("/api/reports/RPT-BB-010")
    s2, _ = admin.delete("/api/reports/RPT-BB-010")
    s3, b3 = admin.get("/api/reports?deleted=true")
    s4, _ = admin.post("/api/reports/RPT-BB-010/restore")
    s5, _ = admin.post("/api/reports/RPT-BB-010/restore")
    case("回收站链：删除→重复 409→回收站可见→恢复→再恢复 409",
         s1 == 200 and s2 == 409 and b3.get("total") == 1 and s4 == 200 and s5 == 409,
         "200/409/total1/200/409", f"{s1}/{s2}/{b3.get('total')}/{s4}/{s5}", boundary=True)
    s1, _ = admin.delete("/api/reports/RPT-BB-010/purge")
    s2, _ = admin.delete("/api/reports/RPT-BB-010")
    s3, _ = admin.delete("/api/reports/RPT-BB-010/purge")
    s4, _ = admin.get("/api/reports/RPT-BB-010")
    case("未删直接 purge 409 → 删除→purge→详情 404",
         s1 == 409 and s2 == 200 and s3 == 200 and s4 == 404, "409/200/200/404", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    admin.delete("/api/reports/RPT-BB-006")
    s1, b1 = admin.get("/api/hub/dashboard?range=today")
    admin.post("/api/reports/RPT-BB-006/restore")
    s2, b2 = admin.get("/api/hub/dashboard?range=today")
    case("回收站报告不计入看板（删→7 恢复→8）",
         b1.get("kpis", {}).get("tests") == 7 and b2.get("kpis", {}).get("tests") == 8,
         "7 / 8", f"{b1.get('kpis', {}).get('tests')}/{b2.get('kpis', {}).get('tests')}", boundary=True)
    admin.delete("/api/reports/RPT-BB-011")
    admin.delete("/api/reports/RPT-BB-012")
    s1, b1 = admin.post("/api/reports/empty-trash")
    s2, b2 = admin.get("/api/reports?deleted=true")
    s3, b3 = admin.post("/api/reports/empty-trash")
    case("清空回收站 count=2 → 空 → 再清 count=0",
         s1 == 200 and b1.get("count") == 2 and b2.get("total") == 0 and b3.get("count") == 0,
         "2/0/0", f"{b1.get('count')}/{b2.get('total')}/{b3.get('count')}", boundary=True)
    s1, b1 = admin.get("/api/hub/reports?limit=5")
    s2, b2 = admin.get("/api/hub/reports/RPT-BB-001/download")
    case("管理页报告变体列表+下载", s1 == 200 and s2 == 200 and isinstance(b2, dict), "200/200 JSON", f"{s1}/{s2}")
    # 制品文件丢失 → 410（随后恢复文件，避免影响后续补传）
    art_dir = env.data_dir / "artifacts" / "reports"
    report_no = "RPT-BB-008"
    safe = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in report_no)
    art = art_dir / f"{safe}.{hashlib.sha256(report_no.encode()).hexdigest()[:16]}.json.gz"
    saved = art.read_bytes() if art.exists() else None
    if saved is not None:
        art.unlink()
    s, b = admin.get(f"/api/reports/{report_no}/download")
    if saved is not None:
        art.write_bytes(saved)
    case("报告制品文件丢失 → 410", saved is not None and s == 410, "410", f"{s} {b}", boundary=True)

    # ---------- 6. 维修 ----------
    # 前置：登记/修改维修要求 defect_code 已在不良代码字典里（repairs.py:_require_dictionary_code，否则 422）。
    # PUT /api/repair-codes 是全量保存：不在列表里且没被引用的编码（含 database.py 预置的 DEFAULT_REPAIR_CODES）
    # 会被清掉；这里用小写「solder」顺带验证保存时统一转大写。与接入码前置同风格用裸断言。
    s0, b0 = admin.get("/api/repair-codes")
    s1, b1 = admin.put("/api/repair-codes", {"items": [{"code": "VOLT", "name": "电压异常", "category": "电气"},
                                                       {"code": "solder", "name": "焊接不良"}]})
    setup_codes = {c.get("code") for c in b1.get("items", [])} if isinstance(b1, dict) else set()
    assert s0 == 200 and isinstance(b0, list), f"不良代码字典列表失败 {s0} {b0}"
    assert s1 == 200 and {"VOLT", "SOLDER"} <= setup_codes, f"不良代码字典前置失败 {s1} {b1}"
    s, b = admin.post("/api/repairs", {"sn": "SN-A4", "report_no": "RPT-BB-005", "defect_code": "VOLT",
                                       "result": "PENDING", "minutes": 30, "phenomenon": "电压超限", "operator": "修理工"})
    repair_id = b.get("id") if isinstance(b, dict) else None
    ok = s == 201 and b.get("product_model") == "BBM-100" and b.get("station_code") == "ST01" and b.get("flow_uid") == "flowbbA"
    case("登记维修：report_no 自动带出产品/工站/流程", ok, "201 自动填充", f"{s} {b}")
    s2, b2 = admin.post("/api/repairs", {"sn": "SN-B2", "defect_code": "VOLT", "result": "SCRAP", "minutes": 10})
    rid2 = b2.get("id")
    s3, b3 = admin.get(f"/api/repairs/{rid2}")
    s4, b4 = admin.put(f"/api/repairs/{rid2}", {"result": "FIXED", "minutes": 45})
    s5, _ = admin.delete(f"/api/repairs/{rid2}")
    s6, _ = admin.get(f"/api/repairs/{rid2}")
    s7, b7 = admin.get("/api/repairs?sn=SN-A4&result=PENDING")
    case("维修 CRUD + 列表过滤", s2 == 201 and s3 == 200 and s4 == 200 and b4.get("result") == "FIXED"
         and s5 == 200 and s6 == 404 and b7.get("total") == 1,
         "201/200/FIXED/200/404/total1", f"{s2}/{s3}/{s4}/{s5}/{s6}/{b7.get('total')}")
    s1, _ = admin.post("/api/repairs", {"sn": "  ", "result": "FIXED"})
    s2, _ = admin.post("/api/repairs", {"sn": "SN-X", "result": "BAD"})
    s3, _ = admin.post("/api/repairs", {"sn": "SN-X", "minutes": -1})
    s4, _ = admin.post("/api/repairs", {"sn": "SN-X", "minutes": 100001})
    case("维修 sn 空白 / result 非法 / 工时 -1 与 100001 → 422",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 422, "422×4", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s, b = admin.post("/api/repairs", {"sn": "SN-X", "report_no": "RPT-NO-SUCH"})
    case("关联不存在的报告 404", s == 404, "404", f"{s} {b}", boundary=True)
    s, b = admin.post("/api/repairs", {"sn": "SN-X", "defect_code": "不存在的故障码!!"})
    s2, b2 = admin.put(f"/api/repairs/{repair_id}", {"defect_code": "NOPE"})
    ok = (s == 422 and "不在字典里" in str(b) and s2 == 422 and "不在字典里" in str(b2))
    case("字典外故障码登记/修改均 422（提示先维护字典）", ok, "422/422 提示不在字典里",
         f"{s} {b} / {s2} {b2}", boundary=True)
    s0, b0 = admin.get("/api/repair-codes")
    base_codes = {c.get("code"): c for c in b0} if isinstance(b0, list) else {}
    s1, b1 = admin.put("/api/repair-codes", {"items": [{"code": "VOLT", "name": "电压异常", "category": "电气"},
                                                       {"code": "solder", "name": "焊接不良"}]})
    codes = {c.get("code"): c for c in b1.get("items", [])} if isinstance(b1, dict) else {}
    s2, b2 = admin.put("/api/repair-codes", {"items": [{"code": "SOLDER", "name": "焊接不良"}]})
    kept = b2.get("kept_in_use", []) if isinstance(b2, dict) else []
    removed = b2.get("removed", []) if isinstance(b2, dict) else []
    s3, b3 = admin.get("/api/repair-codes")
    still = {c.get("code"): c for c in b3} if isinstance(b3, list) else {}
    ok = (s0 == 200 and base_codes.get("VOLT", {}).get("in_use") == 1
          and base_codes.get("SOLDER", {}).get("in_use") == 0
          and s1 == 200 and "SOLDER" in codes and codes.get("VOLT", {}).get("in_use") == 1
          and s2 == 200 and "VOLT" in kept and removed == []
          and s3 == 200 and "VOLT" in still and still.get("VOLT", {}).get("in_use") == 1)
    case("故障码字典：列表带 in_use / 小写转大写 / 在用编码保留不删", ok,
         "列表 VOLT in_use=1 SOLDER=0；SOLDER 大写；VOLT kept_in_use 且仍在列表 in_use=1",
         f"{s0} in_use={base_codes.get('VOLT', {}).get('in_use')}/{base_codes.get('SOLDER', {}).get('in_use')} / "
         f"{s1} {sorted(codes)} / {s2} kept={kept} removed={removed} / {s3} VOLT_in_use={still.get('VOLT', {}).get('in_use')}")
    s1, _ = admin.put("/api/repair-codes", {"items": [{"code": "A1", "name": "x"}, {"code": "a1", "name": "y"}]})
    s2, _ = admin.put("/api/repair-codes", {"items": [{"code": "A2", "name": " "}]})
    s3, _ = admin.put("/api/repair-codes", {"items": [{"code": "1ABC", "name": "x"}]})
    s4, _ = admin.put("/api/repair-codes", {"items": [{"code": "A" * 65, "name": "x"}]})
    case("字典边界：重复 409 / 空名 422 / 非法码 422 / 超长 422",
         s1 == 409 and s2 == 422 and s3 == 422 and s4 == 422, "409/422/422/422", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    s1, _ = admin.get("/api/repairs?result=BAD")
    s2, _ = admin.get("/api/repairs?date_from=2026-99-99")
    s3, _ = admin.get("/api/repairs?limit=0")
    case("维修列表非法 result/日期/limit → 422", s1 == 422 and s2 == 422 and s3 == 422, "422×3", f"{s1}/{s2}/{s3}", boundary=True)
    s1, b1 = admin.get("/api/reports/RPT-BB-005")
    s2, b2 = admin.get("/api/hub/dashboard?range=today")
    manual = b2.get("repairs", {}).get("manual", {}) if isinstance(b2, dict) else {}
    case("维修联动：报告状态不被改写，看板 manual 计数",
         b1.get("status") == "FAIL" and manual.get("total") == 1,
         "报告仍 FAIL；manual.total=1", f"{b1.get('status')} manual={manual.get('total')}")

    # ---------- 7. SN 追溯 ----------
    s, b = admin.get("/api/hub/sn/SN-A4")
    site0 = (b.get("sites") or [{}])[0] if isinstance(b, dict) else {}
    ok = (s == 200 and site0.get("summary", {}).get("tests") == 1 and site0.get("summary", {}).get("repairs") == 1
          and len(site0.get("timeline", [])) >= 2)
    s2, b2 = admin.get("/api/hub/sn/SN-A2")
    site2 = (b2.get("sites") or [{}])[0] if isinstance(b2, dict) else {}
    ok &= s2 == 200 and site2.get("summary", {}).get("tests") == 2
    case("SN 全链路追溯（测试+维修+时间线；复测 SN 两次测试）", ok,
         "SN-A4 tests1 repairs1 timeline≥2；SN-A2 tests2",
         f"{s} {site0.get('summary')} / {s2} {site2.get('summary', {}).get('tests')}")
    s1, b1 = admin.get("/api/hub/sn/SN-NO-SUCH")
    s2, _ = admin.get("/api/hub/sn/%20%20")
    s3, _ = admin.get("/api/hub/sn/" + "S" * 129)
    case("SN 无记录 404 带提示 / 空白 422 / 超 128 字符 422",
         s1 == 404 and "没有找到" in str(b1) and s2 == 422 and s3 == 422,
         "404/422/422", f"{s1}/{s2}/{s3}", boundary=True)
    special_sn = "SN-特殊#'A&1"
    p = run_payload(95, "ST01", special_sn, "BBM-100", "PASS", today(30))
    s1, _ = t1.post("/api/v1/ingest/run", p)
    s2, b2 = admin.get("/api/hub/sn/" + q(special_sn))
    case("特殊字符 SN 注入并追溯", s1 == 200 and s2 == 200 and b2.get("sn") == special_sn,
         "200/200 原样返回", f"{s1}/{s2}", boundary=True)

    # ---------- 8. 流程发布下发 ----------
    flow_def = {
        "schema_version": 1, "name": "黑盒整机检查", "product_model": "BBM-100", "station_code": "ST01",
        "variables": {},
        "steps": [
            {"id": "volt", "name": "电压检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
             "on_fail": "stop", "actions": [
                 {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
                 {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.0, 12.5]}]},
            {"id": "selftest", "name": "自检", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
             "on_fail": "stop", "actions": [
                 {"type": "request", "data": "AT+SELFTEST?", "save_as": "selftest"},
                 {"type": "assert", "actual": "${selftest}", "operator": "equals", "expected": "PASS"}]},
        ],
    }
    s, b = admin.post("/api/scripts", {"definition": flow_def})
    flow_id = b.get("flow", {}).get("id") if isinstance(b, dict) else None
    if flow_id is None and isinstance(b, dict):
        flow_id = b.get("id")
    s2, _ = admin.post("/api/scripts", {"definition": {"product_model": "BBM-100", "steps": []}})
    case("新建流程草稿（version=0）/ 缺名称 422", s == 201 and b.get("flow", b).get("version") == 0 and s2 == 422,
         "201 v0 / 422", f"{s} id={flow_id} / {s2}", boundary=True)
    s1, b1 = admin.post("/api/scripts/validate", {"definition": flow_def})
    bad_def = json.loads(json.dumps(flow_def))
    bad_def["steps"][0]["protocol"] = "no-such-protocol"
    s2, b2 = admin.post("/api/scripts/validate", {"definition": bad_def})
    case("校验：合法 valid=true / 非法 valid=false+errors",
         s1 == 200 and b1.get("valid") is True and s2 == 200 and b2.get("valid") is False and b2.get("errors"),
         "true / false+errors", f"{b1.get('valid')} / {b2.get('valid')} {b2.get('errors')}")
    s, b = admin.post(f"/api/scripts/{flow_id}/publish")
    ver = b.get("flow", {}).get("version") if isinstance(b, dict) else None
    s2, b2 = admin.get(f"/api/scripts/{flow_id}/distribution")
    case("发布 v1 + 下发进度（2 台均未拉）", s == 200 and ver == 1 and s2 == 200 and b2.get("total") == 2 and b2.get("synced") == 0,
         "v1 total2 synced0", f"{s} v={ver} / {b2}")
    t1.get("/api/v1/master/changes?since=0&limit=500")
    s, b = admin.get(f"/api/scripts/{flow_id}/distribution")
    case("终端拉取后 synced=1", s == 200 and b.get("synced") == 1, "synced=1", f"{s} {b}")
    changed_def = json.loads(json.dumps(flow_def))
    changed_def["name"] = "黑盒整机检查v2"
    s0, b0 = admin.put(f"/api/scripts/{flow_id}", {"definition": changed_def})  # 先落一份草稿
    draft_at = (b0.get("draft") or {}).get("saved_at") if isinstance(b0, dict) else None
    s2, _ = admin.put(f"/api/scripts/{flow_id}", {"definition": changed_def, "expected_draft_at": "1999-01-01T00:00:00.000Z"})
    s3, b3 = admin.put(f"/api/scripts/{flow_id}", {"definition": changed_def, "expected_draft_at": draft_at})
    case("草稿并发保护：expected_draft_at 不符 409 / 相符 200",
         s0 == 200 and s2 == 409 and s3 == 200, "200/409/200", f"{s0}/{s2}/{s3}", boundary=True)
    s1, b1 = admin.post(f"/api/scripts/{flow_id}/publish")
    v2 = b1.get("flow", {}).get("version")
    s2, _ = admin.post(f"/api/scripts/{flow_id}/publish")
    admin.put(f"/api/scripts/{flow_id}", {"definition": changed_def})
    s3, b3 = admin.post(f"/api/scripts/{flow_id}/publish")
    case("再发布 v2 / 无草稿 409 / 内容不变不升版",
         s1 == 200 and v2 == 2 and s2 == 409 and s3 == 200 and b3.get("changed") is False
         and b3.get("flow", {}).get("version") == 2,
         "v2 / 409 / changed=false v2", f"v={v2} {s2} changed={b3.get('changed')} v={b3.get('flow', {}).get('version')}", boundary=True)
    s1, b1 = admin.post(f"/api/scripts/{flow_id}/disable")
    s2, b2 = admin.post(f"/api/scripts/{flow_id}/enable")
    s3, b3 = admin.post("/api/scripts", {"definition": {"schema_version": 1, "name": "未发布流程", "product_model": "BBM-100", "steps": []}})
    unpub_id = b3.get("id")
    s4, _ = admin.post(f"/api/scripts/{unpub_id}/disable")
    case("停用/启用已发布；未发布停用 409",
         s1 == 200 and b1.get("flow", {}).get("enabled") is False and s2 == 200 and s4 == 409,
         "200 false / 200 / 409", f"{s1}/{s2}/{s4}", boundary=True)
    admin.put(f"/api/scripts/{flow_id}", {"definition": changed_def})
    s1, _ = admin.post(f"/api/scripts/{flow_id}/draft/discard")
    s2, b2 = admin.get(f"/api/scripts/{flow_id}?view=published")
    s3, _ = admin.get(f"/api/scripts/{flow_id}?view=bad")
    s4, _ = admin.get("/api/scripts?include=bad")
    s5, b5 = admin.get("/api/scripts?include=definition")
    case("放弃草稿 / view=published / 非法 view+include 422",
         s1 == 200 and s2 == 200 and b2.get("draft") is None and s3 == 422 and s4 == 422 and s5 == 200
         and all("definition" in i for i in b5),
         "200/200 无草稿/422/422/带 definition", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)
    s1, _ = admin.delete(f"/api/scripts/{unpub_id}")
    s2, _ = admin.get(f"/api/scripts/{unpub_id}")
    case("删除未发布流程（连草稿）→ 404", s1 == 200 and s2 == 404, "200/404", f"{s1}/{s2}")
    s1, b1 = admin.delete(f"/api/scripts/{flow_id}")
    s2, b2 = admin.get("/api/scripts")
    s3, b3 = t2.get("/api/v1/master/changes?since=0&limit=500")
    deleted_change = any(c.get("entity") == "flow" and c.get("op") == "delete" for c in b3.get("changes", []))
    case("删除已发布流程：列表消失 + 变更日志下发 delete",
         s1 == 200 and all(i.get("id") != flow_id for i in b2) and deleted_change,
         "200 / 列表无 / delete 变更", f"{s1} deleted_change={deleted_change}")

    # ---------- 9. 固件 ----------
    fw_content = bytes(range(256)) * 8  # 2KB
    fw_sha = hashlib.sha256(fw_content).hexdigest()
    s, b = admin.post("/api/firmware/upload?name=bbfw.bin&version=1.0&product_model=BBM-100",
                      raw_body=fw_content, content_type="application/octet-stream")
    ok = s == 201 and b.get("firmware", {}).get("sha256") == fw_sha
    s2, b2 = admin.get("/api/firmware")
    entry = next((i for i in b2 if i.get("name") == "bbfw.bin"), {}) if isinstance(b2, list) else {}
    ok &= s2 == 200 and entry.get("file_ok") is True
    case("上传合法固件（sha256 一致，file_ok）", ok, "201 sha 一致 / file_ok", f"{s} {b.get('firmware', {}).get('sha256') == fw_sha} / {entry.get('file_ok')}")
    s1, _ = admin.post("/api/firmware/upload?name=empty.bin&version=1.0", raw_body=b"", content_type="application/octet-stream")
    s2, _ = admin.post("/api/firmware/upload?name=" + q("bad:name.bin") + "&version=1.0", raw_body=b"x", content_type="application/octet-stream")
    s3, _ = admin.post("/api/firmware/upload?name=.hidden.bin&version=1.0", raw_body=b"x", content_type="application/octet-stream")
    s4, _ = admin.post("/api/firmware/upload?name=" + "a" * 121 + ".bin&version=1.0", raw_body=b"x", content_type="application/octet-stream")
    case("固件边界：空文件/非法名/点开头/超长名 → 422",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 422, "422×4", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    fw_v2 = fw_content + b"NEWVERSION"
    s, b = admin.post("/api/firmware/upload?name=bbfw.bin&version=1.1", raw_body=fw_v2, content_type="application/octet-stream")
    s2, b2 = admin.get("/api/firmware")
    entry = next((i for i in b2 if i.get("name") == "bbfw.bin"), {}) if isinstance(b2, list) else {}
    case("同名重传 = 新版本（内容 sha 更新）", s == 201 and entry.get("version") == "1.1"
         and entry.get("sha256") == hashlib.sha256(fw_v2).hexdigest(),
         "201 v1.1 新 sha", f"{s} {entry.get('version')}")
    # 超限 512MB+1：服务端应 422；若客户端被提前断连，以服务端访问日志的 422 为准
    oversize_status = None
    oversize_note = ""
    try:
        big = b"\x00" * (512 * 1024 * 1024 + 1)
        oversize_status, _ = admin.post("/api/firmware/upload?name=big.bin&version=1.0", raw_body=big,
                                        content_type="application/octet-stream", timeout=300)
        del big
    except OSError as exc:
        oversize_note = f"客户端连接中断: {exc}"
        log_text = env.log_path.read_text(encoding="utf-8", errors="replace")
        if '"POST /api/firmware/upload' in log_text and " 422 " in log_text.split('"POST /api/firmware/upload')[-1][:200]:
            oversize_status = 422
    case("超限固件 512MB+1 → 422", oversize_status == 422, "422", f"{oversize_status} {oversize_note}", boundary=True)
    s1, b1 = admin.post("/api/firmware/bbfw.bin/verify")
    fw_path = env.data_dir / "firmware" / entry.get("sha256", "")
    original = fw_path.read_bytes() if fw_path.exists() else None
    tampered_status = None
    if original is not None:
        fw_path.write_bytes(original + b"TAMPER")
        tampered_status, _ = admin.post("/api/firmware/bbfw.bin/verify")
        fw_path.write_bytes(original)
    s3, b3 = admin.post("/api/firmware/bbfw.bin/verify")
    case("校验通过 / 篡改后 409 / 恢复后通过",
         s1 == 200 and b1.get("ok") and tampered_status == 409 and s3 == 200,
         "200/409/200", f"{s1}/{tampered_status}/{s3}", boundary=True)
    fw2 = b"FIRMWARE-TWO" * 100
    admin.post("/api/firmware/upload?name=bbfw2.bin&version=2.0&product_model=BBM-100", raw_body=fw2,
               content_type="application/octet-stream")
    flash_def = {
        "schema_version": 1, "name": "黑盒烧录流程", "product_model": "BBM-100", "station_code": "ST01",
        "steps": [{"id": "fl", "name": "固件烧录", "protocol": "simulator", "timeout_ms": 10000, "retries": 0,
                   "on_fail": "stop", "actions": [{"type": "flash", "firmware": "bbfw2.bin", "save_as": "fl"}]}],
    }
    admin.delete("/api/firmware/bbfw2.bin")  # 先删掉，构造“固件未登记”
    s, b = admin.post("/api/scripts", {"definition": flash_def})
    flash_flow_id = b.get("id")
    s1, b1 = admin.post(f"/api/scripts/{flash_flow_id}/publish")
    msg = str(b1)
    case("烧录流程引用未登记固件 → 发布 422", s1 == 422 and ("固件" in msg or "firmware" in msg.lower()),
         "422 固件未登记", f"{s1} {msg[:150]}", boundary=True)
    admin.post("/api/firmware/upload?name=bbfw2.bin&version=2.0&product_model=BBM-100", raw_body=fw2,
               content_type="application/octet-stream")
    s, b = admin.post(f"/api/scripts/{flash_flow_id}/publish")
    case("上传固件后烧录流程发布成功", s == 200 and b.get("flow", {}).get("version") == 1, "200 v1", f"{s} {b.get('flow', {}).get('version')}")
    s1, b1 = admin.delete("/api/firmware/bbfw2.bin")
    case("被发布流程引用的固件删除 → 409", s1 == 409 and "引用" in str(b1), "409", f"{s1} {b1}", boundary=True)
    admin.delete(f"/api/scripts/{flash_flow_id}")
    s1, _ = admin.delete("/api/firmware/bbfw2.bin")
    s2, b2 = t1.get("/api/v1/firmware/bbfw.bin/download")
    s3, _ = t1.get("/api/v1/firmware/no-such.bin/download")
    downloaded = b2 if isinstance(b2, (bytes, bytearray)) else None
    # Client 把 body 解码成文本；二进制比较用原始字节重新请求
    import urllib.request
    req = urllib.request.Request(env.base_url + "/api/v1/firmware/bbfw.bin/download",
                                 headers={"Authorization": f"Bearer {TOKENS['ST01']}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        downloaded = resp.read()
    case("解除引用后删除 200 / 终端下载字节一致 / 未知固件 404",
         s1 == 200 and downloaded == fw_v2 and s3 == 404,
         "200 / 字节一致 / 404", f"{s1} bytes={len(downloaded) if downloaded else 0}/{len(fw_v2)} {s3}")

    # ---------- 10. Excel 导入 ----------
    s, b = admin.get("/api/scripts/import-table/template")
    import urllib.request
    req = urllib.request.Request(env.base_url + "/api/scripts/import-table/template")
    with admin._opener.open(req, timeout=30) as resp:
        template_bytes = resp.read()
    case("导入模板下载（xlsx 魔数）", s == 200 and template_bytes[:2] == b"PK", "200 PK", f"{s} {template_bytes[:2]!r}")
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "测试流程"
    ws.append(["测试项名称", "协议", "动作", "发送数据", "保存为", "判定方式", "期望值"])
    ws.append(["电压检查", "simulator", "发送并等待响应", "AT+VOLTAGE?", "voltage", "数值区间", "11.0~12.5"])
    ws.append(["自检", "simulator", "发送并等待响应", "AT+SELFTEST?", "selftest", "等于", "PASS"])
    buf = io.BytesIO()
    wb.save(buf)
    s, b = admin.post("/api/scripts/import-table", raw_body=buf.getvalue(),
                      content_type="application/octet-stream")
    ok = s == 200 and not b.get("errors") and len(b.get("definition", {}).get("steps", [])) == 2
    s2, b2 = admin.post("/api/scripts/import-table", raw_body=b"", content_type="application/octet-stream")
    s3, b3 = admin.post("/api/scripts/import-table", raw_body=b"not-an-xlsx", content_type="application/octet-stream")
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.title = "测试流程"
    ws2.append(["测试项名称", "协议", "动作", "判定方式"])
    ws2.append(["坏行", "simulator", "结果断言", "等于"])  # 缺期望值
    buf2 = io.BytesIO()
    wb2.save(buf2)
    s4, b4 = admin.post("/api/scripts/import-table", raw_body=buf2.getvalue(), content_type="application/octet-stream")
    case("Excel 导入：正常 2 步 / 空与坏文件 422 / 行错误 200+errors",
         ok and s2 == 422 and s3 == 422 and s4 == 200 and b4.get("errors"),
         "200 2步 / 422 / 422 / 200+errors",
         f"{s} steps={len(b.get('definition', {}).get('steps', []))} {s2}/{s3}/{s4} errors={bool(b4.get('errors'))}", boundary=True)

    # ---------- 11. 审计 ----------
    s_denied, _ = op.post("/api/repairs", {"sn": "SN-AUDIT"})  # 先构造一次越权写，供留痕断言
    s, b = admin.get("/api/hub/audit?limit=200")
    entries = b.get("entries", b.get("items", [])) if isinstance(b, dict) else []
    has_admin = any(e.get("username") == "admin" for e in entries)
    case("控制台写操作留痕（admin 发布/登记等）", s == 200 and has_admin and len(entries) > 5,
         "200 含 admin 记录", f"{s} n={len(entries)}")
    denied = [e for e in entries if "越权" in str(e.get("action", "")) + str(e.get("detail", ""))]
    if not denied:
        s2, b2 = admin.get("/api/hub/audit?limit=500")
        entries2 = b2.get("entries", b2.get("items", [])) if isinstance(b2, dict) else []
        denied = [e for e in entries2 if "越权" in str(e.get("action", "")) + str(e.get("detail", ""))]
    case("操作工越权写被拒并留痕", s_denied == 403 and len(denied) >= 1, "403 且存在越权拒绝记录",
         f"write={s_denied} denied={len(denied)}")
    s1, b1 = admin.get("/api/hub/audit?username=admin&limit=10")
    s2, b2 = admin.get("/api/hub/audit?username=admin&limit=10&offset=10")
    e1 = b1.get("entries", b1.get("items", [])) if isinstance(b1, dict) else []
    e2 = b2.get("entries", b2.get("items", [])) if isinstance(b2, dict) else []
    ok = s1 == 200 and all(e.get("username") == "admin" for e in e1) and s2 == 200
    if e1 and e2:
        ok &= e1[0] != e2[0]
    s3, _ = admin.get("/api/hub/audit?limit=0")
    s4, _ = admin.get("/api/hub/audit?limit=501")
    s5, _ = admin.get("/api/hub/audit?offset=-1")
    case("审计过滤 username + 分页不重叠；limit 0/501、offset -1 → 422",
         ok and s3 == 422 and s4 == 422 and s5 == 422,
         "200 全 admin / 两页不同 / 422×3", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)

    # ---------- 12. 云端上报 ----------
    s, b = admin.get("/api/hub/uplink")
    cfg = b.get("config", {}) if isinstance(b, dict) else {}
    case("上报默认状态（未启用、无 token）", s == 200 and cfg.get("enabled") is False and cfg.get("has_token") is False,
         "200 enabled=false has_token=false", f"{s} {cfg}")
    s1, b1 = admin.post("/api/hub/uplink/sync")
    s2, b2 = admin.post("/api/hub/uplink/test")
    case("未配置：sync 200（disabled）/ test 422", s1 == 200 and s2 == 422, "200/422", f"{s1}/{s2} {b2}", boundary=True)
    s1, _ = admin.put("/api/hub/uplink/config", {"interval_seconds": 4})
    s2, _ = admin.put("/api/hub/uplink/config", {"interval_seconds": 601})
    s3, _ = admin.put("/api/hub/uplink/config", {"timeout_seconds": 2})
    s4, _ = admin.put("/api/hub/uplink/config", {"timeout_seconds": 301})
    s5, b5 = admin.put("/api/hub/uplink/config", {"enabled": True})
    case("配置边界 interval 4/601、timeout 2/301、启用缺 url/token → 422",
         s1 == 422 and s2 == 422 and s3 == 422 and s4 == 422 and s5 == 422,
         "422×5", f"{s1}/{s2}/{s3}/{s4}/{s5}", boundary=True)
    mes_url = f"http://127.0.0.1:{env.mes.port}"
    s, b = admin.put("/api/hub/uplink/config", {"url": mes_url, "token": "bb-site-token", "interval_seconds": 5})
    s2, b2 = admin.post("/api/hub/uplink/test")
    case("配置虚拟 MES + 测试连接（未启用也能测）", s == 200 and s2 == 200 and isinstance(b2, dict),
         "200/200", f"{s}/{s2} {b2}")
    # 保证最新主数据变更不是固件（固件不参与上报，会卡住 cursor==latest 判定）
    admin.put("/api/mes/stations/ST01", {"name": "工站一（改）"})
    before = len(env.mes.received)
    s, b = admin.put("/api/hub/uplink/config", {"enabled": True})

    def synced():
        admin.post("/api/hub/uplink/sync")
        _, st = admin.get("/api/hub/uplink")
        if isinstance(st, dict) and st.get("master_cursor") == st.get("master_latest") and st.get("master_latest", 0) > 0:
            return st
        return None

    st = wait_until(synced, timeout=90)
    ok = s == 200 and st is not None and len(env.mes.received) > before
    case("启用后 sync：主数据追平 + 云端收到报文", ok, "cursor==latest 且 MES 收到",
         f"cursor={st.get('master_cursor') if st else '?'} latest={st.get('master_latest') if st else '?'} mes+{len(env.mes.received) - before}")
    _, st = admin.get("/api/hub/uplink")
    unsynced_before = st.get("reports_unsynced", 0)
    s, b = admin.post("/api/hub/uplink/backfill", {})
    queued = b.get("queued", 0) if isinstance(b, dict) else 0

    def backfilled():
        admin.post("/api/hub/uplink/sync")
        _, st2 = admin.get("/api/hub/uplink")
        if isinstance(st2, dict) and st2.get("reports_unsynced", 1) == 0:
            return st2
        return None

    st2 = wait_until(backfilled, timeout=120)
    case("补传历史报告（启用前的数据）", s == 200 and queued >= 10 and st2 is not None,
         "queued≥10 且 unsynced→0", f"{s} queued={queued} before={unsynced_before} after={st2.get('reports_unsynced') if st2 else '超时'}")
    s1, _ = admin.post("/api/hub/uplink/backfill", {"days": 3651})
    s2, _ = admin.post("/api/hub/uplink/backfill", {"limit": 0})
    s3, b3 = admin.post("/api/hub/uplink/backfill", {"days": 30})
    case("backfill 边界 days 3651/limit 0 → 422；重复补传不重复",
         s1 == 422 and s2 == 422 and s3 == 200 and b3.get("queued") == 0,
         "422/422/queued=0", f"{s1}/{s2}/{b3.get('queued')}", boundary=True)
    # 关闭端口后后台循环握手失败才会写 last_error；先切地址再制造一条待上报主数据，轮询等待
    admin.put("/api/hub/uplink/config", {"url": "http://127.0.0.1:9"})
    admin.post("/api/mes/products", {"code": "BBM-ERR", "name": "构造不可达"})

    def has_last_error():
        _, st_err = admin.get("/api/hub/uplink")
        return st_err.get("last_error") if isinstance(st_err, dict) and st_err.get("last_error") else None

    last_err = wait_until(has_last_error, timeout=45)
    s1, b1 = admin.post("/api/hub/uplink/test")
    s2, b2 = admin.get("/api/hub/uplink")
    case("云端不可达（关闭端口）：test 422 + last_error",
         s1 == 422 and bool(b2.get("last_error")), "422 且 last_error 非空",
         f"{s1} {b1} 后台={str(last_err)[:60]} 手动={str(b2.get('last_error'))[:60]}", boundary=True)
    # 构造真实上报失败：假云端对 /api/v1/uplink/master 回 422
    stub = RejectMasterStub(8838)
    globals()["_STUB"] = stub
    admin.post("/api/mes/products", {"code": "BBM-REJ", "name": "构造拒绝"})
    admin.put("/api/hub/uplink/config", {"url": "http://127.0.0.1:8838", "token": "bb-site-token", "enabled": True})

    def has_error():
        admin.post("/api/hub/uplink/sync")
        _, errs = admin.get("/api/hub/uplink/errors")
        if isinstance(errs, list) and any(e.get("entity") == "master" for e in errs):
            return errs
        return None

    errs = wait_until(has_error, timeout=60)
    case("云端拒绝主数据 → 上报失败列表有记录", errs is not None, "errors 含 master 记录",
         f"{errs if errs else '无记录'}")
    error_id = errs[0]["id"] if errs else 0
    s1, b1 = admin.delete(f"/api/hub/uplink/errors/{error_id}")
    s2, b2 = admin.get("/api/hub/uplink/errors")
    case("忽略失败记录 → 列表移除", s1 == 200 and all(e.get("id") != error_id for e in b2),
         "200 且不再列出", f"{s1} remain={len(b2) if isinstance(b2, list) else '?'}")
    s, b = admin.delete("/api/hub/uplink/errors/999999")
    bug = None
    if s == 200:
        bug = {"summary": "忽略不存在的上报失败记录返回 200「已忽略」而非 404",
               "root_cause": "dismiss_error 直接 UPDATE sync_errors SET resolved_at WHERE id=?，不检查行是否存在",
               "location": "src/testsystem/hub/uplink.py:560 dismiss_error / admin.py:453 dismiss_uplink_error",
               "reproduce": "DELETE /api/hub/uplink/errors/999999 → 200 {message:'已忽略'}",
               "severity": "低", "suggestion": "UPDATE 影响行数为 0 时返回 404，避免调用方误以为操作生效"}
    case("忽略不存在的失败记录应 404", s == 404, "404", f"{s} {b}", boundary=True, bug=bug, severity="低")
    s1, _ = admin.get("/api/hub/uplink/errors?limit=0")
    s2, _ = admin.get("/api/hub/uplink/errors?limit=501")
    case("失败列表 limit 0/501 → 422", s1 == 422 and s2 == 422, "422/422", f"{s1}/{s2}", boundary=True)
    admin.put("/api/hub/uplink/config", {"enabled": False})
    s, b = t1.post("/api/v1/uplink/master", {"since": 0, "latest": 1, "changes": []})
    case("终端 token 调云端主数据转发接口 → 403", s == 403, "403", f"{s} {b}", boundary=True)

    # ---------- 13. 管理页与账号 ----------
    s1, b1 = admin.get("/api/hub/overview")
    s2, b2 = admin.get("/api/hub/master")
    s3, b3 = admin.get("/api/hub/batches?limit=10")
    s4, b4 = admin.get("/api/hub/live")
    ok = s1 == 200 and s2 == 200 and s3 == 200 and s4 == 200 and b4.get("supported") is True
    case("系统概览/主数据/上行批次/实时状态", ok, "全部 200，live.supported", f"{s1}/{s2}/{s3}/{s4}")
    s1, b1 = admin.post("/api/hub/devices", {"station_code": "ST03", "name": "手动登记"})
    manual_token = b1.get("token") if isinstance(b1, dict) else None
    s2, b2 = admin.get("/api/hub/devices")
    s3, b3 = admin.post("/api/hub/devices/ST03/token")
    s4, b4 = admin.put("/api/hub/devices/ST03/enabled", {"enabled": False})
    s5, b5 = admin.put("/api/hub/devices/ST03/enabled", {"enabled": True})
    case("手动登记设备/列表/重置 token/停用启用",
         s1 == 201 and manual_token and s2 == 200 and s3 == 200 and b3.get("token")
         and s4 == 200 and b4.get("device", b4).get("enabled") is False and s5 == 200,
         "201 token / 200 / 新 token / false / 200", f"{s1}/{s2}/{s3}/{s4}/{s5}")
    s1, b1 = admin.get("/api/hub/enrollment")
    s2, b2 = admin.put("/api/hub/enrollment", {"mode": "open"})
    s3, b3 = admin.post("/api/hub/enrollment")
    global_code = b3.get("enroll_code") if isinstance(b3, dict) else None
    s4, b4 = admin.post("/api/hub/enrollment/codes", {"station_code": "ST04", "days": 1})
    code_id = b4.get("item", {}).get("id") if isinstance(b4, dict) else None
    s5, b5 = admin.delete(f"/api/hub/enrollment/codes/{code_id}")
    s6, _ = admin.delete("/api/hub/enrollment/codes/999999")  # 重复作废是幂等 200；不存在才 404
    s7, b7 = admin.delete("/api/hub/enrollment")
    case("自助接入管理：查询/开放/通用码/专属码作废/不存在 404/关闭",
         s1 == 200 and s2 == 200 and b2.get("mode") == "open" and s3 == 200 and global_code
         and s4 == 201 and s5 == 200 and s6 == 404 and s7 == 200 and b7.get("mode") == "off",
         "200/open/通用码/201/200/404/off", f"{s1}/{s2}/{s3}/{s4}/{s5}/{s6}/{s7}", boundary=True)
    s1, b1 = admin.post("/api/comm-items", {"protocol": "serial", "label": "黑盒串口"})
    comm_name = b1.get("name") if isinstance(b1, dict) else None
    s2, b2 = admin.get("/api/comm-items")
    s3, b3 = admin.put(f"/api/comm-items/{comm_name}", {"label": "黑盒串口改"})
    s4, b4 = admin.delete(f"/api/comm-items/{comm_name}")
    case("通讯项 CRUD", s1 == 201 and s2 == 200 and s3 == 200 and s4 == 200, "201/200/200/200", f"{s1}/{s2}/{s3}/{s4}")
    s1, b1 = admin.put("/api/mes/products/BBM-300", {"name": "改名产品"})
    s2, b2 = admin.delete("/api/mes/products/BBM-300")
    s3, _ = admin.delete("/api/mes/products/BBM-100")
    s4, b4 = admin.delete("/api/mes/stations/ST02")
    case("主数据修改/删除；被引用产品删除 409",
         s1 == 200 and s2 == 200 and s3 == 409 and s4 == 200, "200/200/409/200", f"{s1}/{s2}/{s3}/{s4}", boundary=True)

    # 操作工权限复核（写接口 403）——放在数据齐全后
    s1, _ = op.post("/api/repairs", {"sn": "SN-A4"})
    s2, _ = op.delete("/api/reports/RPT-BB-001")
    s3, _ = op.put("/api/hub/uplink/config", {"enabled": True})
    s4, _ = op.post("/api/scripts", {"definition": flow_def})
    s5, _ = op.get("/api/reports?deleted=true")
    s6, _ = op.put("/api/hub/dashboard/settings", {"daily_target": 5})
    case("操作工写接口全部 403（维修/删报告/上报配置/建流程/回收站/看板设置）",
         all(s == 403 for s in (s1, s2, s3, s4, s5, s6)), "403×6", f"{s1}/{s2}/{s3}/{s4}/{s5}/{s6}", boundary=True)

    s1, b1 = op.post("/api/auth/password", {"current_password": "op123456", "new_password": "op654321"})
    s2, b2 = admin.put("/api/auth/users/bbop/features", {"features": ["reports"]})
    s3, _ = op.post("/api/repairs", {"sn": "SN-PERM", "result": "PENDING"})
    s9, _ = op.post("/api/auth/logout")  # 会话仍有效时退出（重置密码/删号会使会话失效）
    s4, b4 = admin.put("/api/auth/users/bbop/enabled", {"enabled": False})
    op_bad = C(env.base_url, MODULE, routes=HUB_ROUTES)
    s5, _ = op_bad.login("bbop", "op654321")
    s6, b6 = admin.put("/api/auth/users/bbop/password", {"password": "op111222"})
    s7, _ = admin.get("/api/auth/users")
    s8, _ = admin.delete("/api/auth/users/bbop")  # 停用状态下才能删除
    case("账号管理：改密/授权后可维修/退出/停用拒登/重置密码/列表/删号",
         s1 == 200 and s2 == 200 and s3 == 201 and s9 == 200 and s4 == 200 and s5 == 401
         and s6 == 200 and s7 == 200 and s8 == 200,
         "改密200 授权后201 退出200 停用401 删号200", f"{s1}/{s2}/{s3}/{s9}/{s4}/{s5}/{s6}/{s7}/{s8}", boundary=True)


if __name__ == "__main__":
    sys.exit(main())