# -*- coding: utf-8 -*-
"""sync_master 黑盒测试（第三轮）：Hub→多终端主数据/流程/固件/通讯项下发同步、报告生命周期、配置预置。

环境：Hub(8845/8775/8785, role=hub) + 终端 t1(8846/8776/8786, SM-E1) + t2(8847/8777/8787, SM-E2)。
全部经 HTTP 模拟数据驱动；不修改项目源码；结果写 results/cases_sync_master.jsonl、hits_sync_master.jsonl。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_sync_master.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))
from bb_common import (  # noqa: E402
    ENVS_DIR, HUB_ROUTES, RESULTS_DIR, Client, Env, Recorder, unique_sn,
)

MODULE = "sync_master"
rec = Recorder(MODULE)
_seq = 0


def cid() -> str:
    global _seq
    _seq += 1
    return f"SM-{_seq:03d}"


_grp = None


def grp(title: str) -> None:
    global _grp
    flush_grp()
    _grp = {"title": title, "ok": True, "n": 0, "boundary": False, "fails": [], "bug": None, "severity": ""}


def flush_grp() -> None:
    global _grp
    g, _grp = _grp, None
    if not g:
        return
    actual = f"{g['n']} 项断言全部通过" if g["ok"] else "；".join(g["fails"])[:400]
    rec.check(cid(), g["title"], g["ok"], f"组内 {g['n']} 项断言全部通过", actual,
              boundary=g["boundary"], bug=g["bug"], severity=g["severity"])


def chk(title: str, cond: bool, expected: str, actual: str, **kw) -> bool:
    if _grp is not None:
        g = _grp
        g["n"] += 1
        g["boundary"] = g["boundary"] or bool(kw.get("boundary"))
        if not cond:
            g["ok"] = False
            g["fails"].append(f"{title}（期望 {expected}，实际 {actual}）")
            if kw.get("bug") and not g["bug"]:
                g["bug"] = kw["bug"]
            if kw.get("severity") and not g["severity"]:
                g["severity"] = kw["severity"]
        return bool(cond)
    return rec.check(cid(), title, cond, expected, actual, **kw)


def st(title: str, resp, want: int, *, boundary: bool = False, cond=None, desc: str = "") -> bool:
    if len(resp) == 2:
        status, body = resp
    else:
        status, body, _ = resp
    ok = status == want and (cond is None or bool(cond(body)))
    actual = f"HTTP {status}" + (f" | {desc}" if desc else "") + ("" if ok else f" | body={json.dumps(body, ensure_ascii=False)[:220]}")
    return chk(title, ok, f"HTTP {want}" + (f" 且 {desc}" if desc else ""), actual, boundary=boundary)


def poll(fn, timeout: float = 30.0, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
        except (urllib.error.URLError, OSError, TimeoutError):
            last = None
        if last:
            return last
        time.sleep(interval)
    return last


def q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ResilientClient(Client):
    """对连接级瞬时故障（Windows 连接超时/拒绝）自动重试，避免单次网络抖动中断整轮测试。

    只在请求未能送达（连接建立失败）时重试；HTTP 错误码由父类正常返回，不重试。
    """

    def request(self, method, path, payload=None, **kw):
        last = None
        for attempt in range(4):
            try:
                return super().request(method, path, payload, **kw)
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last = exc
                time.sleep(1.0 + attempt)
        raise last


# ---------------------------------------------------------------- 环境
for name in ("sm_hub", "sm_t1", "sm_t2"):
    d = ENVS_DIR / name
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
for f in (RESULTS_DIR / f"cases_{MODULE}.jsonl", RESULTS_DIR / f"hits_{MODULE}.jsonl"):
    if f.exists():
        f.unlink()

hub = Env("sm_hub", 8845, 8775, 8785, role="hub")
t1 = Env("sm_t1", 8846, 8776, 8786)
t2 = Env("sm_t2", 8847, 8777, 8787)
HUB_URL = "http://127.0.0.1:8845"

hub_admin = t1_admin = t2_admin = anon = None
MAN_TOKEN = ""
MAN_DEV = "smman001"
TOKENS: dict[str, str] = {}


def v1(method: str, path: str, token: str | None = None, payload=None, **kw):
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return hub_admin.request(method, path, payload, headers=headers, **kw)


def restart_env(env: Env, extra: dict | None = None) -> bool:
    """重启服务进程（数据目录、虚拟设备/MES 不动，隔离环境变量照常带上）；extra 附加环境变量（如 TESTSYSTEM_CONFIG）。"""
    return env.restart(extra)


# ---------------------------------------------------------------- 小工具
def products(admin) -> list:
    _, b, _ = admin.get("/api/mes/products")
    return b.get("items", []) if isinstance(b, dict) else []


def has_product(admin, code: str) -> bool:
    return any(i.get("code") == code for i in products(admin))


def has_station(admin, code: str) -> bool:
    _, b, _ = admin.get("/api/mes/stations")
    items = b.get("items", []) if isinstance(b, dict) else []
    return any(i.get("code") == code for i in items)


def product(admin, code: str) -> dict:
    return next((i for i in products(admin) if i.get("code") == code), {})


def scripts(admin) -> list:
    _, b, _ = admin.get("/api/scripts")
    return b if isinstance(b, list) else []


def script_by_uid(admin, uid: str) -> dict:
    return next((s for s in scripts(admin) if s.get("uid") == uid), {})


def script_by_name(admin, name: str) -> dict:
    return next((s for s in scripts(admin) if s.get("name") == name), {})


def status(admin) -> dict:
    _, b, _ = admin.get("/api/hub/status")
    return b if isinstance(b, dict) else {}


def sync_now(admin) -> None:
    admin.post("/api/hub/sync-now")


def hub_master() -> dict:
    _, b, _ = hub_admin.get("/api/hub/master")
    return b if isinstance(b, dict) else {}


def hub_has(entity: str, key: str, field: str = "code") -> bool:
    return any(str(i.get(field)) == key for i in hub_master().get(entity, []))


def hub_report(report_no: str):
    return hub_admin.get(f"/api/reports/{q(report_no)}")


def flow_def(name: str, product: str, station: str = "", comm: str | None = None,
             steps: list | None = None) -> dict:
    protocol = "simulator"
    if steps is None:
        steps = [
            {"id": "sn", "name": "SN绑定", "protocol": protocol, "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "dsn"},
                         {"type": "assert", "actual": "${dsn}", "operator": "equals", "expected": "${sn}"}]},
            {"id": "volt", "name": "电压", "protocol": protocol, "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+VOLTAGE?", "encoding": "text", "save_as": "v"},
                         {"type": "assert", "actual": "${v}", "operator": "between", "expected": [11.5, 12.5]}]},
            {"id": "self", "name": "自检", "protocol": protocol, "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+SELFTEST?", "encoding": "text", "save_as": "r"},
                         {"type": "assert", "actual": "${r}", "operator": "equals", "expected": "PASS"}]},
        ]
    if comm:
        for s in steps:
            s["comm"] = comm
    return {"schema_version": 1, "name": name, "product_model": product, "station_code": station,
            "variables": {}, "steps": steps}


def run_test(admin, script_id: int, station: str, sn: str) -> dict:
    admin.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id, "station": station})
    s, b, _ = admin.post("/api/test-runs", {"sn": sn, "script_id": script_id, "station": station})
    if s != 201 or not isinstance(b, dict) or not b.get("id"):
        return {"status": f"START_FAIL_{s}", "body": b}
    try:
        return admin.wait_run(b["id"], timeout=60)
    except TimeoutError:
        return {"status": "TIMEOUT"}


def run_bundle(run_id: str, sn: str, report_no: str, station: str = "SM-MAN", **over):
    t = now_iso()
    run = {"id": run_id, "station": station, "sn": sn, "product_model": "SM-P1",
           "flow_uid": "flow-sm-man", "flow_version": 1, "status": "PASS", "debug": False,
           "started_at": t, "finished_at": t, "duration_ms": 1200, "operator": "bb"}
    run.update(over.pop("run", {}))
    report = {"report_no": report_no, "status": "PASS", "summary": {"total": 1, "passed": 1, "failed": 0},
              "report_json": {"sn": sn, "product_model": "SM-P1", "status": "PASS",
                              "items": [{"item_id": "i1", "status": "PASS"}]}}
    report.update(over.pop("report", {}))
    payload = {"device": {"device_id": MAN_DEV, "station": station}, "run": run,
               "items": [{"item_id": "i1", "item_name": "电压", "sequence": 1, "status": "PASS", "duration_ms": 10}],
               "controls": [], "flash_records": [], "report": report, "batch_id": f"sm-batch-{run_id}"}
    payload.update(over)
    return payload


def flush_pending(admin, timeout=30):
    poll(lambda: status(admin).get("pending_total", 1) == 0, timeout)


def disable_sync(admin):
    flush_pending(admin)
    admin.put("/api/hub/config", {"enabled": False})


def enable_sync(admin):
    admin.put("/api/hub/config", {"enabled": True})
    sync_now(admin)


def conflicts(admin) -> list:
    _, b, _ = admin.get("/api/hub/conflicts")
    return b if isinstance(b, list) else []


def resolve_all(admin, action="discard"):
    for _ in range(8):
        lst = conflicts(admin)
        if not lst:
            return
        for c in lst:
            admin.post(f"/api/hub/conflicts/{c['id']}/resolve", {"action": action})


# ================================================================ 阶段
def phase0_setup():
    global hub_admin, t1_admin, t2_admin, anon, MAN_TOKEN
    hub.start()
    t1.start()
    t2.start()
    hub_admin = ResilientClient(hub.base_url, MODULE, routes=HUB_ROUTES)
    t1_admin = ResilientClient(t1.base_url, MODULE)
    t2_admin = ResilientClient(t2.base_url, MODULE)
    anon = ResilientClient(hub.base_url, MODULE, routes=HUB_ROUTES)

    grp("环境健康检查与三端管理员登录")
    st("Hub health role=hub", hub_admin.get("/api/health"), 200, cond=lambda x: x.get("role") == "hub")
    st("t1 health", t1_admin.get("/api/health"), 200, cond=lambda x: x.get("status") == "ok")
    st("t2 health", t2_admin.get("/api/health"), 200, cond=lambda x: x.get("status") == "ok")
    st("Hub admin 登录", hub_admin.login("admin", "admin123"), 200)
    st("t1 admin 登录", t1_admin.login("admin", "admin123"), 200)
    st("t2 admin 登录", t2_admin.login("admin", "admin123"), 200)

    grp("三端 health 带版本号与服务标识")
    for admin, tag in ((hub_admin, "hub"), (t1_admin, "t1"), (t2_admin, "t2")):
        s, b, _ = admin.get("/api/health")
        chk(f"{tag} health 版本非空", s == 200 and bool(b.get("version")), "version 非空", f"{s} version={b.get('version')}")
    chk("终端 service=testsystem", (t1_admin.get("/api/health")[1] or {}).get("service") == "testsystem",
        "service=testsystem", f"{(t1_admin.get('/api/health')[1] or {}).get('service')}")

    grp("终端工位编号改为 SM-E1/E2，初始关闭同步与发现")
    st("t1 station_id=SM-E1", t1_admin.put("/api/settings", {"station_id": "SM-E1"}), 200)
    st("t2 station_id=SM-E2", t2_admin.put("/api/settings", {"station_id": "SM-E2"}), 200)
    st("t1 初始关闭同步/发现", t1_admin.put("/api/hub/config", {"enabled": False, "discovery": False}), 200)
    st("t2 初始关闭同步/发现", t2_admin.put("/api/hub/config", {"enabled": False, "discovery": False}), 200)

    grp("Hub 建产品 SM-P1/SM-P2 与工站 SM-E1/E2/SM-MAN")
    st("产品 SM-P1", hub_admin.post("/api/mes/products", {"code": "SM-P1", "name": "同步产品一"}), 201)
    st("产品 SM-P2", hub_admin.post("/api/mes/products", {"code": "SM-P2", "name": "同步产品二"}), 201)
    st("工站 SM-E1", hub_admin.post("/api/mes/stations", {"code": "SM-E1", "name": "终端一", "line": "L1"}), 201)
    st("工站 SM-E2", hub_admin.post("/api/mes/stations", {"code": "SM-E2", "name": "终端二", "line": "L1"}), 201)
    st("工站 SM-MAN", hub_admin.post("/api/mes/stations", {"code": "SM-MAN", "name": "手工台"}), 201)

    grp("专属接入码 + 两终端配置接入（自动 enroll）")
    for env, admin, station in ((t1, t1_admin, "SM-E1"), (t2, t2_admin, "SM-E2")):
        s, b, _ = hub_admin.post("/api/hub/enrollment/codes", {"station_code": station, "days": 3})
        code = b.get("enroll_code", "") if isinstance(b, dict) else ""
        chk(f"{station} 专属码生成", s == 201 and bool(code), "201 有码", f"{s}")
        cfg = {"enabled": True, "url": HUB_URL, "enroll_code": code, "station_code": station,
               "discovery": False, "interval_seconds": 5, "timeout_seconds": 10}
        st(f"{station} 保存同步配置", admin.put("/api/hub/config", cfg), 200)
        st(f"{station} 测试连接接入", admin.post("/api/hub/test"), 200, cond=lambda x: x.get("station_code") == station)
    s, b, _ = hub_admin.get("/api/hub/devices")
    st("Hub 设备列表含 SM-E1/E2", (s, b, _), 200,
       cond=lambda x: {"SM-E1", "SM-E2"} <= {d.get("station_code") for d in x})


def setup_manual_device():
    """手动设备 SM-MAN：token + 握手 + 注入一份报告（供 v1 推送/报告状态事件归属校验）。"""
    global MAN_TOKEN
    grp("手动设备 SM-MAN token + 握手 + 注入一份报告")
    s, b, _ = hub_admin.post("/api/hub/devices", {"station_code": "SM-MAN", "name": "手工测试台"})
    MAN_TOKEN = b.get("token", "") if isinstance(b, dict) else ""
    st("手动设备创建发 token", (s, b, _), 201, cond=lambda x: bool(x.get("token")))
    st("SM-MAN 握手", v1("POST", "/api/v1/handshake", MAN_TOKEN, {"device_id": MAN_DEV, "station_code": "SM-MAN"}), 200)
    sn = unique_sn("SM-MAN")
    st("SM-MAN 注入运行包", v1("POST", "/api/v1/ingest/run", MAN_TOKEN,
       run_bundle("sm-man-run1", sn, "RPT-SM-MAN-1")), 200, cond=lambda x: x.get("ok"))


def phase1_master():
    grp("sync-now 后两终端产品/工站与 Hub 一致")
    sync_now(t1_admin)
    sync_now(t2_admin)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: has_product(admin, "SM-P1") and has_product(admin, "SM-P2"), 30)
        chk(f"{tag} 产品 SM-P1/P2 下行", bool(got), "含 SM-P1/P2", f"codes={[i.get('code') for i in products(admin)][:12]}")
        chk(f"{tag} 产品名一致", product(admin, "SM-P1").get("name") == "同步产品一", "name=同步产品一",
            f"name={product(admin, 'SM-P1').get('name')}")
        _, sb, _ = admin.get("/api/mes/stations")
        codes = {i.get("code") for i in sb.get("items", [])} if isinstance(sb, dict) else set()
        chk(f"{tag} 工站 SM-E1/E2 下行", {"SM-E1", "SM-E2"} <= codes, "含 SM-E1/E2", f"codes={sorted(codes)[:12]}")

    grp("纯后台自动下发：Hub 建 SM-AUTO 不点 sync-now，两终端长轮询自动拿到")
    st("Hub 建 SM-AUTO", hub_admin.post("/api/mes/products", {"code": "SM-AUTO", "name": "自动下发产品"}), 201)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: has_product(admin, "SM-AUTO"), 20)
        chk(f"{tag} 自动拿到 SM-AUTO", bool(got), "含 SM-AUTO", "超时未自动同步")

    grp("Hub 修改产品名/规格下行到两终端")
    st("Hub 改 SM-P1", hub_admin.put("/api/mes/products/SM-P1", {"name": "同步产品一改", "spec": "SPEC-A"}), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: product(admin, "SM-P1").get("name") == "同步产品一改", 20)
        chk(f"{tag} 产品名更新", bool(got), "name=同步产品一改", f"name={product(admin, 'SM-P1').get('name')}")
        chk(f"{tag} 规格更新", product(admin, "SM-P1").get("spec") == "SPEC-A", "spec=SPEC-A",
            f"spec={product(admin, 'SM-P1').get('spec')}")

    grp("Hub 修改工站名/产线下行到两终端")
    st("Hub 改工站 SM-E1", hub_admin.put("/api/mes/stations/SM-E1", {"name": "终端一改", "line": "L9"}), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        def station_ok():
            _, sb, _ = admin.get("/api/mes/stations")
            row = next((i for i in sb.get("items", []) if i.get("code") == "SM-E1"), {})
            return row.get("name") == "终端一改" and row.get("line") == "L9" or None
        got = poll(station_ok, 20)
        chk(f"{tag} 工站名/产线更新", bool(got), "name=终端一改 line=L9", "未更新")
    hub_admin.put("/api/mes/stations/SM-E1", {"name": "终端一", "line": "L1"})

    grp("Hub 删除无引用工站 SM-STDEL 下行到两终端")
    hub_admin.post("/api/mes/stations", {"code": "SM-STDEL", "name": "待删工站"})
    poll(lambda: has_station(t1_admin, "SM-STDEL") and has_station(t2_admin, "SM-STDEL"), 20)
    st("Hub 删除工站 SM-STDEL", hub_admin.delete("/api/mes/stations/SM-STDEL"), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: not has_station(admin, "SM-STDEL"), 20)
        chk(f"{tag} 工站删除下行", bool(got), "不再含 SM-STDEL", "仍存在")

    grp("Hub 停用产品 SM-P2 下行；终端新绑定被拒、已有流程扫码仍放行（源码语义）")
    st("Hub 停用 SM-P2", hub_admin.put("/api/mes/products/SM-P2", {"enabled": False}), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: product(admin, "SM-P2").get("enabled") is False, 20)
        chk(f"{tag} SM-P2 停用下行", bool(got), "enabled=false", f"enabled={product(admin, 'SM-P2').get('enabled')}")
    s, b, _ = t1_admin.post("/api/scripts", {"definition": flow_def("SM停用绑定", "SM-P2")})
    st("停用产品上新建流程绑定 → 422", (s, b, _), 422, boundary=True)
    st("Hub 重新启用 SM-P2", hub_admin.put("/api/mes/products/SM-P2", {"enabled": True}), 200)
    poll(lambda: product(t1_admin, "SM-P2").get("enabled") is True, 20)

    grp("Hub 删除无引用产品 SM-DEL 下行到两终端")
    hub_admin.post("/api/mes/products", {"code": "SM-DEL", "name": "待删产品"})
    poll(lambda: has_product(t1_admin, "SM-DEL") and has_product(t2_admin, "SM-DEL"), 20)
    st("Hub 删除 SM-DEL", hub_admin.delete("/api/mes/products/SM-DEL"), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: not has_product(admin, "SM-DEL"), 20)
        chk(f"{tag} SM-DEL 删除下行", bool(got), "不再含 SM-DEL", "仍存在")

    grp("产品主数据边界：重复 409 / 空码 422 / 65 位 422 / 删除不存在 404")
    st("重复建 SM-P1 → 409", hub_admin.post("/api/mes/products", {"code": "SM-P1", "name": "x"}), 409)
    st("空码 → 422", hub_admin.post("/api/mes/products", {"code": "", "name": "x"}), 422, boundary=True)
    st("65 位码 → 422", hub_admin.post("/api/mes/products", {"code": "P" * 65, "name": "x"}), 422, boundary=True)
    st("删除不存在产品 → 404", hub_admin.delete("/api/mes/products/SM-NOPE"), 404, boundary=True)

    grp("通讯项目录 CRUD（目录不进变更日志，终端按流程引用自动补建）")
    s, b, _ = hub_admin.post("/api/comm-items", {"protocol": "simulator", "label": "SM仿真自定义"})
    comm_name = b.get("name") if isinstance(b, dict) else ""
    st("Hub 建自定义通讯项", (s, b, _), 201, cond=lambda x: bool(x.get("name")))
    st("Hub 通讯项改名", hub_admin.put(f"/api/comm-items/{comm_name}", {"label": "SM仿真自定义改"}), 200)
    st("Hub 删通讯项", hub_admin.delete(f"/api/comm-items/{comm_name}"), 200)
    chk("目录通讯项不直接下行到终端", not any(i.get("name") == comm_name for i in
        (t1_admin.get("/api/protocols")[1] or [])), "终端无该目录项", "终端出现了目录项")


def phase2_flow():
    grp("Hub 新建流程草稿 F1（v0）终端不可见")
    s, b, _ = hub_admin.post("/api/scripts", {"definition": flow_def("SM整机检查", "SM-P1")})
    f1 = b if isinstance(b, dict) else {}
    f1_id, f1_uid = f1.get("id"), f1.get("uid")
    st("新建草稿 201 version=0", (s, b, _), 201, cond=lambda x: x.get("version") == 0)
    sync_now(t1_admin)
    sync_now(t2_admin)
    time.sleep(2)
    chk("草稿未下发到 t1", not script_by_uid(t1_admin, f1_uid), "t1 无 F1", "t1 出现了草稿")
    chk("草稿未下发到 t2", not script_by_uid(t2_admin, f1_uid), "t2 无 F1", "t2 出现了草稿")

    grp("发布 F1 v1 + 下发进度 total=2 → synced=2")
    s, b, _ = hub_admin.post(f"/api/scripts/{f1_id}/publish")
    st("发布 v1", (s, b, _), 200, cond=lambda x: x.get("flow", {}).get("version") == 1)
    s, b, _ = hub_admin.get(f"/api/scripts/{f1_id}/distribution")
    st("下发进度结构 total=2", (s, b, _), 200, cond=lambda x: x.get("published") and x.get("total") == 2)
    got = poll(lambda: (hub_admin.get(f"/api/scripts/{f1_id}/distribution")[1] or {}).get("synced") == 2, 30)
    chk("两终端拉取后 synced=2", bool(got), "synced=2",
        f"synced={(hub_admin.get(f'/api/scripts/{f1_id}/distribution')[1] or {}).get('synced')}")

    grp("下发进度 devices 明细：两终端各自 synced 标记")
    _, dist, _ = hub_admin.get(f"/api/scripts/{f1_id}/distribution")
    devices = {d.get("station_code"): d for d in (dist.get("devices") or [])}
    chk("devices 含 SM-E1/E2", {"SM-E1", "SM-E2"} <= set(devices), "含两终端", f"keys={sorted(devices)}")
    chk("SM-E1 synced=true", devices.get("SM-E1", {}).get("synced") is True, "synced=true",
        f"synced={devices.get('SM-E1', {}).get('synced')}")
    chk("SM-E2 synced=true", devices.get("SM-E2", {}).get("synced") is True, "synced=true",
        f"synced={devices.get('SM-E2', {}).get('synced')}")

    grp("两终端 F1 的 uid/version/enabled 与 Hub 一致")
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        sc = script_by_uid(admin, f1_uid)
        chk(f"{tag} F1 uid 匹配", bool(sc), "存在该 uid", "未找到")
        chk(f"{tag} F1 version=1", sc.get("version") == 1, "version=1", f"version={sc.get('version')}")
        chk(f"{tag} F1 enabled", sc.get("enabled") is True, "enabled=true", f"enabled={sc.get('enabled')}")

    grp("t1 用下发的 F1 实测 PASS，报告自动上行 Hub")
    sc = script_by_uid(t1_admin, f1_uid)
    sn1 = unique_sn("SM-R1")
    state = run_test(t1_admin, sc.get("id"), "SM-E1", sn1)
    chk("t1 F1 测试 PASS", state.get("status") == "PASS", "status=PASS", f"status={state.get('status')}")
    got = poll(lambda: (hub_admin.get(f"/api/hub/reports?sn={sn1}")[1] or {}).get("total", 0) >= 1, 40)
    chk("t1 报告自动上行 Hub", bool(got), "Hub 含该 SN 报告", "未上行")
    globals()["_SN1"] = sn1

    grp("修改草稿再发布 F1 v2，两终端版本跟进；t2 实测 PASS")
    changed = flow_def("SM整机检查v2", "SM-P1")
    hub_admin.put(f"/api/scripts/{f1_id}", {"definition": changed})
    s, b, _ = hub_admin.post(f"/api/scripts/{f1_id}/publish")
    st("再发布 v2", (s, b, _), 200, cond=lambda x: x.get("flow", {}).get("version") == 2)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: script_by_uid(admin, f1_uid).get("version") == 2, 25)
        chk(f"{tag} F2 版本=2", bool(got), "version=2", f"version={script_by_uid(admin, f1_uid).get('version')}")
    sc2 = script_by_uid(t2_admin, f1_uid)
    sn2 = unique_sn("SM-R2")
    state = run_test(t2_admin, sc2.get("id"), "SM-E2", sn2)
    chk("t2 F1 v2 测试 PASS", state.get("status") == "PASS", "status=PASS", f"status={state.get('status')}")
    poll(lambda: (hub_admin.get(f"/api/hub/reports?sn={sn2}")[1] or {}).get("total", 0) >= 1, 40)
    globals()["_SN2"] = sn2

    grp("重复发布相同内容：changed=false 版本不增")
    hub_admin.put(f"/api/scripts/{f1_id}", {"definition": changed})
    s, b, _ = hub_admin.post(f"/api/scripts/{f1_id}/publish")
    st("相同内容发布 changed=false", (s, b, _), 200,
       cond=lambda x: x.get("changed") is False and x.get("flow", {}).get("version") == 2)
    chk("终端版本仍为 2", script_by_uid(t1_admin, f1_uid).get("version") == 2, "version=2",
        f"version={script_by_uid(t1_admin, f1_uid).get('version')}")

    grp("未发布草稿流程直接删除：终端始终不可见")
    s, b, _ = hub_admin.post("/api/scripts", {"definition": flow_def("SM未发布即删", "SM-P1")})
    f0_id = b.get("id") if isinstance(b, dict) else None
    f0_uid = b.get("uid") if isinstance(b, dict) else ""
    st("新建草稿 201", (s, b, _), 201)
    st("删除未发布流程", hub_admin.delete(f"/api/scripts/{f0_id}"), 200)
    sync_now(t1_admin)
    sync_now(t2_admin)
    time.sleep(2)
    chk("t1 从未见到 F0", not script_by_uid(t1_admin, f0_uid), "t1 无 F0", "出现了")
    chk("t2 从未见到 F0", not script_by_uid(t2_admin, f0_uid), "t2 无 F0", "出现了")

    grp("草稿保存后放弃：正式版本不受影响；无草稿发布 409")
    hub_admin.put(f"/api/scripts/{f1_id}", {"definition": flow_def("SM整机检查v3草稿", "SM-P1")})
    st("放弃草稿", hub_admin.post(f"/api/scripts/{f1_id}/draft/discard"), 200)
    chk("放弃后终端仍 v2", script_by_uid(t1_admin, f1_uid).get("version") == 2, "version=2",
        f"version={script_by_uid(t1_admin, f1_uid).get('version')}")
    st("无草稿发布 → 409", hub_admin.post(f"/api/scripts/{f1_id}/publish"), 409, boundary=True)

    grp("草稿并发保护 expected_draft_at 不符 409 / 相符 200")
    s0, b0, _ = hub_admin.put(f"/api/scripts/{f1_id}", {"definition": changed})
    draft_at = (b0.get("draft") or {}).get("saved_at") if isinstance(b0, dict) else None
    st("expected_draft_at 不符 → 409", hub_admin.put(f"/api/scripts/{f1_id}",
       {"definition": changed, "expected_draft_at": "1999-01-01T00:00:00.000Z"}), 409, boundary=True)
    st("expected_draft_at 相符 → 200", hub_admin.put(f"/api/scripts/{f1_id}",
       {"definition": changed, "expected_draft_at": draft_at}), 200)
    hub_admin.post(f"/api/scripts/{f1_id}/draft/discard")

    grp("停用 F1 下行：终端 enabled=false，扫码 404")
    st("Hub 停用 F1", hub_admin.post(f"/api/scripts/{f1_id}/disable"), 200)
    got = poll(lambda: script_by_uid(t1_admin, f1_uid).get("enabled") is False, 25)
    chk("t1 F1 停用下行", bool(got), "enabled=false", f"enabled={script_by_uid(t1_admin, f1_uid).get('enabled')}")
    sc = script_by_uid(t1_admin, f1_uid)
    st("停用流程扫码 → 404", t1_admin.post("/api/test-runs/scan", {"sn": unique_sn(), "script_id": sc.get("id"), "station": "SM-E1"}), 404, boundary=True)

    grp("启用 F1 下行：终端恢复 enabled，扫码放行")
    st("Hub 启用 F1", hub_admin.post(f"/api/scripts/{f1_id}/enable"), 200)
    got = poll(lambda: script_by_uid(t1_admin, f1_uid).get("enabled") is True, 25)
    chk("t1 F1 启用下行", bool(got), "enabled=true", "仍停用")
    sc = script_by_uid(t1_admin, f1_uid)
    st("启用后扫码放行", t1_admin.post("/api/test-runs/scan", {"sn": unique_sn(), "script_id": sc.get("id"), "station": "SM-E1"}), 200,
       cond=lambda x: x.get("can_start") is True)

    grp("自定义通讯项流程 F2 下发：终端自动补建 protocol_configs")
    s, b, _ = hub_admin.post("/api/comm-items", {"protocol": "simulator", "label": "SM流程通讯"})
    comm = b.get("name") if isinstance(b, dict) else ""
    f2def = flow_def("SM自定义通讯流程", "SM-P1", comm=comm,
                     steps=[{"id": "self", "name": "自检", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
                             "on_fail": "stop", "actions": [
                                 {"type": "request", "data": "AT+SELFTEST?", "encoding": "text", "save_as": "r"},
                                 {"type": "assert", "actual": "${r}", "operator": "equals", "expected": "PASS"}]}])
    s, b, _ = hub_admin.post("/api/scripts", {"definition": f2def})
    f2_id = b.get("id") if isinstance(b, dict) else None
    f2_uid = b.get("uid") if isinstance(b, dict) else ""
    st("发布 F2", hub_admin.post(f"/api/scripts/{f2_id}/publish"), 200)
    got = poll(lambda: script_by_uid(t1_admin, f2_uid).get("enabled") is True, 30)
    chk("t1 F2 下发并启用", bool(got), "F2 enabled", "未下发")
    protos = t1_admin.get("/api/protocols")[1] or []
    auto = next((p for p in protos if p.get("name") == comm), {})
    chk("t1 自动补建通讯项", bool(auto) and "主服务端" in str(auto.get("label", "")), "含来自主服务端标签",
        f"label={auto.get('label')}")

    grp("删除已发布流程 F2：Hub 列表消失 + 两终端同步移除")
    st("Hub 删除 F2", hub_admin.delete(f"/api/scripts/{f2_id}"), 200)
    chk("Hub 列表无 F2", not script_by_uid(hub_admin, f2_uid), "Hub 无 F2", "仍在")
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: not script_by_uid(admin, f2_uid), 25)
        chk(f"{tag} F2 删除下行", bool(got), "终端无 F2", "仍存在")
    hub_admin.delete(f"/api/comm-items/{comm}")
    globals()["_F1_ID"], globals()["_F1_UID"] = f1_id, f1_uid


def phase3_uplink_conflict():
    setup_manual_device()
    grp("终端新建本地流程 F3 上行 Hub → 另一终端拉取")
    s, b, _ = t1_admin.post("/api/scripts", {"definition": flow_def("SM终端本地流程", "SM-P1")})
    f3_uid = b.get("uid") if isinstance(b, dict) else ""
    f3_id = b.get("id") if isinstance(b, dict) else None
    st("t1 建本地流程 201", (s, b, _), 201)
    got = poll(lambda: script_by_uid(hub_admin, f3_uid), 30)
    chk("F3 上行到 Hub", bool(got), "Hub 含 F3 uid", "未上行")
    got = poll(lambda: script_by_uid(t2_admin, f3_uid), 30)
    chk("F3 分发到 t2", bool(got), "t2 含 F3 uid", "未分发")

    grp("同 uid 冲突：终端本地流程 vs Hub 同 uid 流程，服务端为准")
    disable_sync(t1_admin)
    s, b, _ = t1_admin.post("/api/scripts", {"definition": flow_def("SM冲突本地", "SM-P1")})
    f4_uid = b.get("uid") if isinstance(b, dict) else ""
    chk("t1 建冲突流程", s == 201 and bool(f4_uid), "201 有 uid", f"{s}")
    hub_def = flow_def("SM冲突Hub版", "SM-P1")
    s, b, _ = v1("POST", "/api/v1/master/push", MAN_TOKEN,
                 {"entity": "flow", "key": f4_uid, "op": "upsert", "base_revision": 0,
                  "payload": {"uid": f4_uid, "name": "SM冲突Hub版", "product_model": "SM-P1", "station_code": "",
                              "version": 1, "enabled": True, "definition": hub_def}})
    st("Hub 同 uid 流程推送接受", (s, b, _), 200, cond=lambda x: x.get("revision", 0) > 0)
    enable_sync(t1_admin)
    got = poll(lambda: status(t1_admin).get("conflicts", 0) >= 1, 30)
    chk("t1 推送 409 进入冲突列表", bool(got), "conflicts>=1", f"conflicts={status(t1_admin).get('conflicts')}")
    sc = script_by_uid(t1_admin, f4_uid)
    chk("服务端内容覆盖本地（名称）", sc.get("name") == "SM冲突Hub版", "name=SM冲突Hub版", f"name={sc.get('name')}")

    grp("冲突列表含本地/远端载荷；非法 action 422；fork 生成冲突副本")
    entry = next((c for c in conflicts(t1_admin) if c.get("key") == f4_uid), None)
    chk("冲突条目存在", entry is not None, "含 F4 冲突", "未找到")
    if entry:
        chk("本地载荷名", (entry.get("local") or {}).get("name") == "SM冲突本地", "local=SM冲突本地",
            f"local={(entry.get('local') or {}).get('name')}")
        remote = entry.get("remote") or {}
        rname = remote.get("name") or (remote.get("payload") or {}).get("name")
        chk("远端载荷名", rname == "SM冲突Hub版", "remote=SM冲突Hub版", f"remote={rname}")
        st("非法 action overwrite → 422", t1_admin.post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": "overwrite"}), 422, boundary=True)
        st("fork 处理 → 200", t1_admin.post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": "fork"}), 200)
        chk("fork 生成冲突副本（新 uid 停用）", any("冲突副本" in s.get("name", "") and s.get("enabled") is False
            for s in scripts(t1_admin)), "存在冲突副本", f"names={[s.get('name') for s in scripts(t1_admin)][:12]}")
    st("处理不存在冲突 → 404", t1_admin.post("/api/hub/conflicts/999999/resolve", {"action": "discard"}), 404, boundary=True)
    resolve_all(t1_admin)

    grp("终端删除本地流程 F3 → Hub 删除 → t2 同步移除")
    st("t1 删除 F3", t1_admin.delete(f"/api/scripts/{f3_id}"), 200)
    got = poll(lambda: not script_by_uid(hub_admin, f3_uid), 30)
    chk("F3 删除上行 Hub", bool(got), "Hub 无 F3", "仍在")
    got = poll(lambda: not script_by_uid(t2_admin, f3_uid), 30)
    chk("F3 删除分发 t2", bool(got), "t2 无 F3", "仍在")

    grp("终端新建本地产品 SM-LOCAL 上行 Hub → t1 拉取")
    st("t2 建本地产品", t2_admin.post("/api/mes/products", {"code": "SM-LOCAL", "name": "终端本地产品"}), 201)
    got = poll(lambda: hub_has("products", "SM-LOCAL"), 30)
    chk("SM-LOCAL 上行 Hub", bool(got), "Hub 含 SM-LOCAL", "未上行")
    got = poll(lambda: has_product(t1_admin, "SM-LOCAL"), 30)
    chk("SM-LOCAL 分发 t1", bool(got), "t1 含 SM-LOCAL", "未分发")


def phase4_firmware():
    content = (b"SM-FIRMWARE-CONTENT-0123456789\n" * 64)
    sha = hashlib.sha256(content).hexdigest()
    grp("Hub 上传固件 smfw.bin v1 → 两终端自动下载 SHA 一致")
    s, b, _ = hub_admin.post("/api/firmware/upload?name=smfw.bin&version=1.0&product_model=SM-P1",
                             raw_body=content, content_type="application/octet-stream")
    st("上传 201 sha 一致", (s, b, _), 201, cond=lambda x: x.get("firmware", {}).get("sha256") == sha)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        def fw_ok():
            lst = admin.get("/api/firmware")[1] or []
            e = next((i for i in lst if i.get("name") == "smfw.bin"), {})
            return e.get("sha256") == sha or None
        got = poll(fw_ok, 40)
        chk(f"{tag} 自动下载固件 sha 一致", bool(got), "sha 一致", "未同步或 sha 不符")

    grp("Hub 与终端固件校验 verify 通过")
    st("Hub verify", hub_admin.post("/api/firmware/smfw.bin/verify"), 200, cond=lambda x: x.get("ok"))
    st("t1 verify", t1_admin.post("/api/firmware/smfw.bin/verify"), 200, cond=lambda x: x.get("ok"))

    grp("v1 固件下载响应头 SHA/大小与登记一致")
    content3 = b"SM-FIRMWARE-THREE-ABCDEF" * 50
    sha3 = hashlib.sha256(content3).hexdigest()
    hub_admin.post("/api/firmware/upload?name=smfw3.bin&version=3.0", raw_body=content3,
                   content_type="application/octet-stream")
    s, _body, hdrs = v1("GET", "/api/v1/firmware/smfw3.bin/download", MAN_TOKEN)
    lh = {k.lower(): v for k, v in hdrs.items()}
    chk("下载 200 且 SHA 头一致", s == 200 and lh.get("x-firmware-sha256") == sha3,
        f"200 sha={sha3[:12]}…", f"{s} sha={str(lh.get('x-firmware-sha256'))[:12]}")
    chk("下载大小头一致", lh.get("x-firmware-size") == str(len(content3)),
        f"size={len(content3)}", f"size={lh.get('x-firmware-size')}")
    st("删除 smfw3.bin", hub_admin.delete("/api/firmware/smfw3.bin"), 200)

    grp("同名重传 v2 新内容 → 两终端当前版本 SHA 更新")
    content2 = content + b"NEWVERSION"
    sha2 = hashlib.sha256(content2).hexdigest()
    st("重传 v2", hub_admin.post("/api/firmware/upload?name=smfw.bin&version=1.1", raw_body=content2,
       content_type="application/octet-stream"), 201)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        def fw_v2():
            lst = admin.get("/api/firmware")[1] or []
            e = next((i for i in lst if i.get("name") == "smfw.bin" and i.get("active")), {})
            return e.get("sha256") == sha2 or None
        got = poll(fw_v2, 40)
        chk(f"{tag} 当前版本更新到 v2", bool(got), "sha=v2", "未更新")

    grp("烧录流程引用未登记固件发布 422；上传后发布成功并下发")
    fw2 = b"SM-FIRMWARE-TWO" * 100
    flash_def = {"schema_version": 1, "name": "SM烧录流程", "product_model": "SM-P1", "station_code": "",
                 "variables": {},
                 "steps": [{"id": "fl", "name": "固件烧录", "protocol": "simulator", "timeout_ms": 10000, "retries": 0,
                            "on_fail": "stop", "actions": [{"type": "flash", "firmware": "smfw2.bin", "save_as": "fl"}]}]}
    s, b, _ = hub_admin.post("/api/scripts", {"definition": flash_def})
    f5_id = b.get("id") if isinstance(b, dict) else None
    f5_uid = b.get("uid") if isinstance(b, dict) else ""
    st("引用未登记固件发布 → 422", hub_admin.post(f"/api/scripts/{f5_id}/publish"), 422, boundary=True)
    hub_admin.post("/api/firmware/upload?name=smfw2.bin&version=2.0&product_model=SM-P1", raw_body=fw2,
                   content_type="application/octet-stream")
    st("上传固件后发布成功", hub_admin.post(f"/api/scripts/{f5_id}/publish"), 200)
    got = poll(lambda: script_by_uid(t1_admin, f5_uid).get("enabled") is True, 40)
    chk("t1 烧录流程下发（等固件到后放行）", bool(got), "F5 enabled", "未下发")
    chk("t1 smfw2.bin 已下载", any(i.get("name") == "smfw2.bin" for i in (t1_admin.get("/api/firmware")[1] or [])),
        "含 smfw2.bin", "未下载")

    grp("被引用固件删除 409；删流程后删固件下行到终端")
    st("被引用固件删除 → 409", hub_admin.delete("/api/firmware/smfw2.bin"), 409, boundary=True)
    hub_admin.delete(f"/api/scripts/{f5_id}")
    st("解除引用后删固件 200", hub_admin.delete("/api/firmware/smfw2.bin"), 200)
    got = poll(lambda: not any(i.get("name") == "smfw2.bin" for i in (t1_admin.get("/api/firmware")[1] or [])), 40)
    chk("t1 smfw2.bin 删除下行", bool(got), "终端无 smfw2.bin", "仍存在")

    grp("Hub 删除 smfw.bin 下行到两终端")
    st("Hub 删 smfw.bin", hub_admin.delete("/api/firmware/smfw.bin"), 200)
    for admin, tag in ((t1_admin, "t1"), (t2_admin, "t2")):
        got = poll(lambda: not any(i.get("name") == "smfw.bin" for i in (admin.get("/api/firmware")[1] or [])), 40)
        chk(f"{tag} smfw.bin 删除下行", bool(got), "终端无 smfw.bin", "仍存在")

    grp("固件边界：空文件/非法名/超长名 422；下载未知固件 404")
    st("空文件 → 422", hub_admin.post("/api/firmware/upload?name=smempty.bin&version=1.0", raw_body=b"",
       content_type="application/octet-stream"), 422, boundary=True)
    st("非法名 → 422", hub_admin.post("/api/firmware/upload?name=" + q("bad:name.bin") + "&version=1.0",
       raw_body=b"x", content_type="application/octet-stream"), 422, boundary=True)
    st("121 字符名 → 422", hub_admin.post("/api/firmware/upload?name=" + "a" * 121 + ".bin&version=1.0",
       raw_body=b"x", content_type="application/octet-stream"), 422, boundary=True)
    st("下载未知固件 → 404", v1("GET", "/api/v1/firmware/no-such.bin/download", MAN_TOKEN), 404, boundary=True)


def phase5_reports():
    grp("t1 报告 MES 上传成功 → Hub mes_status 同步")
    sn1 = globals().get("_SN1")
    _, lst, _ = t1_admin.get(f"/api/reports?sn={sn1}")
    rep = (lst.get("items") or [{}])[0] if isinstance(lst, dict) else {}
    rid, rno = rep.get("id"), rep.get("report_no")
    chk("t1 报告存在", bool(rid) and bool(rno), "有 id/report_no", f"{rep}")
    mes = t1_admin.get("/api/mes/config")[1] or {}
    st("t1 配置 MES  endpoint", t1_admin.put("/api/mes/config",
       {"config": {**mes, "endpoint": f"http://127.0.0.1:{t1.mes.port}/api/mes/test-reports"}}), 200)
    st("t1 上传报告到 MES", t1_admin.post(f"/api/reports/{rid}/upload"), 200, cond=lambda x: x.get("status") == "SUCCESS")
    got = poll(lambda: (hub_report(rno)[1] or {}).get("mes_status") == "SUCCESS", 40)
    chk("Hub mes_status 同步 SUCCESS", bool(got), "mes_status=SUCCESS",
        f"mes_status={(hub_report(rno)[1] or {}).get('mes_status')}")
    globals()["_R1_ID"], globals()["_R1_NO"] = rid, rno

    grp("t1 删除报告 → Hub 回收站（deleted_by 归属 admin）")
    st("t1 删除报告", t1_admin.delete(f"/api/reports/{rid}"), 200)
    got = poll(lambda: (hub_report(rno)[1] or {}).get("deleted_at"), 40)
    hb = hub_report(rno)[1] or {}
    chk("Hub 报告进回收站", bool(got), "deleted_at 非空", f"deleted_at={hb.get('deleted_at')}")
    chk("Hub deleted_by=admin", hb.get("deleted_by") == "admin", "deleted_by=admin", f"deleted_by={hb.get('deleted_by')}")

    grp("t1 恢复报告 → Hub 恢复")
    st("t1 恢复报告", t1_admin.post(f"/api/reports/{rid}/restore"), 200)
    got = poll(lambda: not (hub_report(rno)[1] or {}).get("deleted_at"), 40)
    chk("Hub 报告恢复", bool(got), "deleted_at 为空", f"deleted_at={(hub_report(rno)[1] or {}).get('deleted_at')}")

    grp("t1 删除并彻底删除 → Hub 报告消失")
    t1_admin.delete(f"/api/reports/{rid}")
    st("t1 彻底删除", t1_admin.delete(f"/api/reports/{rid}/purge"), 200)
    got = poll(lambda: hub_report(rno)[0] == 404, 40)
    chk("Hub 报告彻底删除 404", bool(got), "404", f"status={hub_report(rno)[0]}")
    chk("t1 报告已删除", (t1_admin.get(f"/api/reports/{rid}")[0]) == 404, "404", "仍在")

    grp("Hub 侧删除报告不下行：t2 报告不受影响（文档语义）")
    sn2 = globals().get("_SN2")
    _, lst2, _ = t2_admin.get(f"/api/reports?sn={sn2}")
    rep2 = (lst2.get("items") or [{}])[0] if isinstance(lst2, dict) else {}
    rid2, rno2 = rep2.get("id"), rep2.get("report_no")
    chk("t2 报告存在", bool(rid2), "有 id", f"{rep2}")
    st("Hub 删除该报告", hub_admin.delete(f"/api/reports/{q(rno2)}"), 200)
    sync_now(t2_admin)
    time.sleep(3)
    t2rep = t2_admin.get(f"/api/reports/{rid2}")[1] or {}
    chk("t2 报告未被下行删除", not t2rep.get("deleted_at"), "deleted_at 为空", f"deleted_at={t2rep.get('deleted_at')}")
    st("Hub 恢复报告", hub_admin.post(f"/api/reports/{q(rno2)}/restore"), 200)
    globals()["_R2_NO"] = rno2

    grp("Hub 回收站链：重复删除 409 / 重复恢复 409 / 未删 purge 409")
    rno2 = globals().get("_R2_NO")
    st("Hub 删除", hub_admin.delete(f"/api/reports/{q(rno2)}"), 200)
    st("重复删除 → 409", hub_admin.delete(f"/api/reports/{q(rno2)}"), 409, boundary=True)
    st("恢复", hub_admin.post(f"/api/reports/{q(rno2)}/restore"), 200)
    st("重复恢复 → 409", hub_admin.post(f"/api/reports/{q(rno2)}/restore"), 409, boundary=True)
    st("未删直接 purge → 409", hub_admin.delete(f"/api/reports/{q(rno2)}/purge"), 409, boundary=True)

    grp("终端回收站列表与清空：deleted=true 可见，empty-trash 后彻底消失")
    f1_local = script_by_uid(t1_admin, globals().get("_F1_UID", ""))
    sn_trash = unique_sn("SM-TRASH")
    state = run_test(t1_admin, f1_local.get("id"), "SM-E1", sn_trash)
    chk("trash 用例测试 PASS", state.get("status") == "PASS", "PASS", f"{state.get('status')}")
    _, tl, _ = t1_admin.get(f"/api/reports?sn={sn_trash}")
    trep = (tl.get("items") or [{}])[0] if isinstance(tl, dict) else {}
    trid = trep.get("id")
    chk("trash 报告存在", bool(trid), "有 id", f"{trep}")
    t1_admin.delete(f"/api/reports/{trid}")
    _, dl, _ = t1_admin.get("/api/reports?deleted=true")
    chk("回收站列表含该报告", any(i.get("id") == trid for i in (dl.get("items") or [])), "含 trid",
        f"n={len(dl.get('items') or [])}")
    st("清空回收站", t1_admin.post("/api/reports/empty-trash"), 200)
    chk("清空后报告 404", t1_admin.get(f"/api/reports/{trid}")[0] == 404, "404",
        f"{t1_admin.get(f'/api/reports/{trid}')[0]}")

    grp("v1 report-state action=mes 改写 Hub 报告 MES 状态；旧 seq 丢弃")
    rno = "RPT-SM-MAN-1"
    evt = {"report_no": rno, "action": "mes", "seq": 50,
           "mes": {"status": "SUCCESS", "attempts": 1, "uploaded_at": now_iso(), "response": "OK"},
           "logs": [{"attempt": 1, "success": True, "response": "OK", "created_at": now_iso()}]}
    st("mes 事件 → 200", v1("POST", "/api/v1/ingest/report-state", MAN_TOKEN, evt), 200)
    chk("Hub mes_status=SUCCESS", (hub_report(rno)[1] or {}).get("mes_status") == "SUCCESS", "SUCCESS",
        f"{(hub_report(rno)[1] or {}).get('mes_status')}")
    stale = json.loads(json.dumps(evt))
    stale["seq"] = 1
    stale["mes"]["status"] = "FAILED"
    v1("POST", "/api/v1/ingest/report-state", MAN_TOKEN, stale)
    chk("旧 seq 状态被丢弃", (hub_report(rno)[1] or {}).get("mes_status") == "SUCCESS", "仍 SUCCESS",
        f"{(hub_report(rno)[1] or {}).get('mes_status')}", boundary=True)

    grp("report-state 边界：未知报告 ignored / 非法 action 422 / 未删 purge ignored")
    st("未知报告 → ignored", v1("POST", "/api/v1/ingest/report-state", MAN_TOKEN,
       {"report_no": "RPT-NO-SUCH", "action": "delete"}), 200, cond=lambda x: x.get("ignored"), boundary=True)
    st("非法 action → 422", v1("POST", "/api/v1/ingest/report-state", MAN_TOKEN,
       {"report_no": rno, "action": "hack"}), 422, boundary=True)
    st("未删 purge → ignored", v1("POST", "/api/v1/ingest/report-state", MAN_TOKEN,
       {"report_no": rno, "action": "purge"}), 200, cond=lambda x: x.get("ignored"), boundary=True)


def phase6_provision():
    grp("配置文件预置 [hub] 覆盖页面编辑（managed 锁定）")
    st("先把页面 url 改成错误地址", t2_admin.put("/api/hub/config", {"url": "http://127.0.0.1:9"}), 200)
    conf = t2.data_dir / "testsystem.conf"
    conf.write_text(f'[hub]\nurl = "{HUB_URL}"\nenabled = true\n', encoding="utf-8")
    chk("t2 带 TESTSYSTEM_CONFIG 重启", restart_env(t2, {"TESTSYSTEM_CONFIG": str(conf)}), "health 200", "重启失败")
    t2_admin.login("admin", "admin123")
    cfg = status(t2_admin).get("config", {})
    chk("文件 url 覆盖页面错误值", cfg.get("url") == HUB_URL, f"url={HUB_URL}", f"url={cfg.get('url')}")
    chk("managed 含 url/enabled", {"url", "enabled"} <= set(cfg.get("managed") or []), "managed 含 url/enabled",
        f"managed={cfg.get('managed')}")

    grp("managed 键页面编辑 409；未写键页面可改")
    st("改 managed url → 409", t2_admin.put("/api/hub/config", {"url": "http://127.0.0.1:9"}), 409, boundary=True)
    st("改 managed enabled → 409", t2_admin.put("/api/hub/config", {"enabled": False}), 409, boundary=True)
    st("改未管理 interval → 200", t2_admin.put("/api/hub/config", {"interval_seconds": 8}), 200)

    grp("预置后同步仍工作：Hub 建 SM-PROV 自动下行 t2")
    st("Hub 建 SM-PROV", hub_admin.post("/api/mes/products", {"code": "SM-PROV", "name": "预置验证产品"}), 201)
    got = poll(lambda: has_product(t2_admin, "SM-PROV"), 30)
    chk("t2 自动拿到 SM-PROV", bool(got), "含 SM-PROV", "未同步")

    grp("撤销预置（无 TESTSYSTEM_CONFIG 重启）：url/enabled 不再受管，页面恢复可改")
    chk("t2 普通重启", restart_env(t2), "health 200", "重启失败")
    t2_admin.login("admin", "admin123")
    cfg = status(t2_admin).get("config", {})
    # 隔离环境始终带 TESTSYSTEM_HUB_DISCOVERY=false（bb_common.ISOLATED_ENV），discovery 一直归环境变量管；
    # 这里只看配置文件预置的 url/enabled 是否已放开
    chk("url/enabled 已不在 managed", not ({"url", "enabled"} & set(cfg.get("managed") or [])), "managed 不含 url/enabled",
        f"managed={cfg.get('managed')}")
    st("页面改 url 恢复 200", t2_admin.put("/api/hub/config", {"url": HUB_URL}), 200)
    st("页面改 interval 恢复 200", t2_admin.put("/api/hub/config", {"interval_seconds": 5}), 200)


def phase7_cursor_order():
    grp("终端重启游标持久化：不全量重拉，主数据保留")
    before = status(t1_admin).get("master_cursor", 0)
    chk("t1 重启", restart_env(t1), "health 200", "重启失败")
    t1_admin.login("admin", "admin123")
    after = status(t1_admin).get("master_cursor", -1)
    chk("重启后游标保持", after == before and before > 0, f"cursor={before}", f"cursor={after}")
    chk("重启后产品保留", has_product(t1_admin, "SM-P1"), "含 SM-P1", "丢失")
    sync_now(t1_admin)
    time.sleep(1.5)
    chk("增量同步无错误", status(t1_admin).get("errors", 0) == 0, "errors=0", f"errors={status(t1_admin).get('errors')}")

    grp("Hub 多次变更一次同步按版本序应用到最新")
    for name in ("SM序A", "SM序B", "SM序C"):
        hub_admin.put("/api/mes/products/SM-P1", {"name": name})
    sync_now(t1_admin)
    got = poll(lambda: product(t1_admin, "SM-P1").get("name") == "SM序C", 25)
    chk("t1 应用到最新名 SM序C", bool(got), "name=SM序C", f"name={product(t1_admin, 'SM-P1').get('name')}")
    hub_admin.put("/api/mes/products/SM-P1", {"name": "同步产品一改"})

    grp("changes 载荷为实体当前内容（非历史快照）")
    _, ch, _ = v1("GET", "/api/v1/master/changes?since=0&limit=500", MAN_TOKEN)
    cur_name = product(hub_admin, "SM-P1").get("name")
    p1_changes = [c for c in (ch.get("changes") or []) if c.get("entity") == "product" and c.get("key") == "SM-P1"
                  and c.get("op") == "upsert"]
    chk("存在 SM-P1 变更", bool(p1_changes), "含 SM-P1 upsert", "无")
    chk("载荷名等于当前名", all(c.get("payload", {}).get("name") == cur_name for c in p1_changes),
        f"name={cur_name}", f"names={ {c.get('payload', {}).get('name') for c in p1_changes} }")

    grp("changes 边界：since/limit/wait 非法 422；limit=1 分页 has_more")
    st("since=-1 → 422", v1("GET", "/api/v1/master/changes?since=-1", MAN_TOKEN), 422, boundary=True)
    st("limit=0 → 422", v1("GET", "/api/v1/master/changes?limit=0", MAN_TOKEN), 422, boundary=True)
    st("limit=501 → 422", v1("GET", "/api/v1/master/changes?limit=501", MAN_TOKEN), 422, boundary=True)
    st("wait=-1 → 422", v1("GET", "/api/v1/master/changes?wait=-1", MAN_TOKEN), 422, boundary=True)
    s, b, _ = v1("GET", "/api/v1/master/changes?since=0&limit=1", MAN_TOKEN)
    st("limit=1 分页 has_more", (s, b, _), 200,
       cond=lambda x: len(x.get("changes", [])) == 1 and x.get("has_more") is True and x.get("next_since", 0) > 0, boundary=True)

    grp("长轮询 wait=0 立即返回；wait=1000 有变更立即返回")
    latest = (v1("GET", "/api/v1/master/changes?since=0&limit=500", MAN_TOKEN)[1] or {}).get("latest", 0)
    t0 = time.monotonic()
    s, b, _ = v1("GET", f"/api/v1/master/changes?since={latest}&wait=0", MAN_TOKEN)
    st("wait=0 立即空返回", (s, b, _), 200, cond=lambda x: x.get("changes") == [] and time.monotonic() - t0 < 5, boundary=True)
    st("wait=1000 有变更立即返回", v1("GET", "/api/v1/master/changes?since=0&wait=1000", MAN_TOKEN), 200,
       cond=lambda x: len(x.get("changes", [])) > 0, boundary=True)
    globals()["_LATEST"] = latest

    grp("长轮询 wait 期间新变更立即唤醒")
    latest = globals().get("_LATEST", 0)
    holder = {}

    def long_poll():
        t = time.monotonic()
        s2, b2, _ = v1("GET", f"/api/v1/master/changes?since={latest}&wait=8", MAN_TOKEN)
        holder["elapsed"] = time.monotonic() - t
        holder["body"] = b2
        holder["status"] = s2

    th = threading.Thread(target=long_poll, daemon=True)
    th.start()
    time.sleep(0.8)
    hub_admin.post("/api/mes/products", {"code": "SM-WAKE", "name": "唤醒产品"})
    th.join(15)
    ok = (holder.get("status") == 200 and holder.get("elapsed", 99) < 6
          and any(c.get("key") == "SM-WAKE" for c in (holder.get("body") or {}).get("changes", [])))
    chk("wait 期间新变更立即唤醒", ok, "200 且 <6s 含 SM-WAKE",
        f"status={holder.get('status')} elapsed={holder.get('elapsed', -1):.2f}", boundary=True)


def phase8_boundaries():
    grp("v1 push 边界：entity 非法 / key 空 / key 121 / base_revision -1 → 422")
    st("entity=firmware → 422", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "firmware", "key": "x", "op": "upsert", "base_revision": 0, "payload": {}}), 422, boundary=True)
    st("key 空 → 422", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "product", "key": "", "op": "upsert", "base_revision": 0, "payload": {}}), 422, boundary=True)
    st("key 121 → 422", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "product", "key": "k" * 121, "op": "upsert", "base_revision": 0, "payload": {}}), 422, boundary=True)
    st("base_revision=-1 → 422", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "product", "key": "SM-BOUND", "op": "upsert", "base_revision": -1, "payload": {"name": "x"}}), 422, boundary=True)

    grp("v1 push 幂等与版本过期 409 带 remote")
    s, b, _ = v1("POST", "/api/v1/master/push", MAN_TOKEN,
                 {"entity": "product", "key": "SM-PUSH", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品"}})
    rev = b.get("revision", 0) if isinstance(b, dict) else 0
    st("推送新产品 200", (s, b, _), 200, cond=lambda x: x.get("revision", 0) > 0)
    st("同内容重复幂等", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "product", "key": "SM-PUSH", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品"}}), 200,
       cond=lambda x: x.get("revision") == rev)
    st("过期 base_revision 不同内容 → 409 带 remote", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "product", "key": "SM-PUSH", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品改"}}), 409,
       cond=lambda x: "remote" in (x.get("detail") or x), boundary=True)
    v1("POST", "/api/v1/master/push", MAN_TOKEN, {"entity": "product", "key": "SM-PUSH", "op": "delete", "base_revision": rev})

    grp("v1 工站推送 upsert/delete 正常链路")
    s, b, _ = v1("POST", "/api/v1/master/push", MAN_TOKEN,
                 {"entity": "station", "key": "SM-STV", "op": "upsert", "base_revision": 0, "payload": {"name": "推送工站"}})
    strev = b.get("revision", 0) if isinstance(b, dict) else 0
    st("工站 upsert 200", (s, b, _), 200, cond=lambda x: x.get("revision", 0) > 0)
    st("工站 delete 200", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "station", "key": "SM-STV", "op": "delete", "base_revision": strev}), 200)

    grp("流程版本规则：同版本不同内容 409；内容变版本号不增 409")
    fdef = flow_def("SM版本规则", "SM-P1")
    s, b, _ = v1("POST", "/api/v1/master/push", MAN_TOKEN,
                 {"entity": "flow", "key": "flow-sm-ver", "op": "upsert", "base_revision": 0,
                  "payload": {"uid": "flow-sm-ver", "name": "SM版本规则", "product_model": "SM-P1", "station_code": "",
                              "version": 1, "enabled": True, "definition": fdef}})
    vrev = b.get("revision", 0) if isinstance(b, dict) else 0
    chk("流程 v1 推送接受", s == 200 and vrev > 0, "200", f"{s}")
    fdef2 = flow_def("SM版本规则改", "SM-P1")
    st("过期基线同版本不同内容 → 409", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "flow", "key": "flow-sm-ver", "op": "upsert", "base_revision": 0,
        "payload": {"uid": "flow-sm-ver", "name": "SM版本规则改", "product_model": "SM-P1", "station_code": "",
                    "version": 1, "enabled": True, "definition": fdef2}}), 409, boundary=True)
    st("内容变版本号不增 → 409", v1("POST", "/api/v1/master/push", MAN_TOKEN,
       {"entity": "flow", "key": "flow-sm-ver", "op": "upsert", "base_revision": vrev,
        "payload": {"uid": "flow-sm-ver", "name": "SM版本规则改", "product_model": "SM-P1", "station_code": "",
                    "version": 1, "enabled": True, "definition": fdef2}}), 409, boundary=True)
    v1("POST", "/api/v1/master/push", MAN_TOKEN, {"entity": "flow", "key": "flow-sm-ver", "op": "delete", "base_revision": vrev})

    grp("Hub 删除被流程引用的产品 → 409")
    st("删除被 F1 引用的 SM-P1 → 409", hub_admin.delete("/api/mes/products/SM-P1"), 409, boundary=True)

    grp("产品删除后终端引用流程扫码仍放行（源码不校验产品存在）+ 推送被拒记错误")
    disable_sync(t2_admin)
    s, b, _ = t2_admin.post("/api/scripts", {"definition": flow_def("SM引用P2流程", "SM-P2")})
    f6_uid = b.get("uid") if isinstance(b, dict) else ""
    chk("t2 建引用 SM-P2 流程", s == 201, "201", f"{s}")
    st("Hub 删除 SM-P2（无 Hub 流程引用）", hub_admin.delete("/api/mes/products/SM-P2"), 200)
    enable_sync(t2_admin)
    got = poll(lambda: not has_product(t2_admin, "SM-P2"), 30)
    chk("t2 SM-P2 删除下行", bool(got), "t2 无 SM-P2", "仍在")
    sc = script_by_uid(t2_admin, f6_uid)
    s, b, _ = t2_admin.post("/api/test-runs/scan", {"sn": unique_sn(), "script_id": sc.get("id"), "station": "SM-E2"})
    chk("缺失产品流程扫码仍放行（源码语义）", s == 200 and b.get("can_start") is True, "can_start=true",
        f"{s} can_start={b.get('can_start') if isinstance(b, dict) else b}", boundary=True)
    got = poll(lambda: status(t2_admin).get("errors", 0) >= 1, 30)
    chk("引用缺失产品的流程推送被拒记错误", bool(got), "errors>=1", f"errors={status(t2_admin).get('errors')}")
    resolve_all(t2_admin)


def phase9_concurrent():
    # 现行冲突策略（v0.14 起）：终端自动推送带 merge_latest，按修改时间 updated_at 最新者胜出自动收敛；
    # 只有本地版本比 Hub 当前版本更旧时才 409——以 Hub 版本覆盖本地，并留档到冲突列表（可另存副本）
    def hub_name(code: str):
        return next((p.get("name") for p in hub_master().get("products", []) if p.get("code") == code), None)

    grp("两终端先后改同一产品：后改者按修改时间胜出并三端收敛；本地比 Hub 旧的推送 409、服务端为准")
    hub_admin.post("/api/mes/products", {"code": "SM-CONF", "name": "冲突产品"})
    poll(lambda: has_product(t1_admin, "SM-CONF") and has_product(t2_admin, "SM-CONF"), 25)
    disable_sync(t1_admin)
    disable_sync(t2_admin)
    t1_admin.put("/api/mes/products/SM-CONF", {"name": "T1改"})
    time.sleep(0.05)  # 比较的是毫秒级 updated_at：两次修改之间留出先后
    t2_admin.put("/api/mes/products/SM-CONF", {"name": "T2改"})
    enable_sync(t1_admin)
    got = poll(lambda: hub_name("SM-CONF") == "T1改", 30)
    chk("t1 先推成功 Hub=T1改", bool(got), "Hub name=T1改", f"Hub name={hub_name('SM-CONF')}")
    enable_sync(t2_admin)
    got = poll(lambda: hub_name("SM-CONF") == "T2改", 30)
    chk("t2 后改：推送被接受 Hub=T2改（不 409）", bool(got), "Hub name=T2改", f"Hub name={hub_name('SM-CONF')}")
    got = poll(lambda: product(t1_admin, "SM-CONF").get("name") == "T2改"
               and product(t2_admin, "SM-CONF").get("name") == "T2改", 30)
    chk("两终端都收敛到 T2改", bool(got), "t1/t2 name=T2改",
        f"t1={product(t1_admin, 'SM-CONF').get('name')} t2={product(t2_admin, 'SM-CONF').get('name')}")
    flush_pending(t2_admin)
    chk("后改者不留冲突", not any(c.get("key") == "SM-CONF" for c in conflicts(t2_admin))
        and not any(c.get("key") == "SM-CONF" for c in conflicts(t1_admin)), "两端都无 SM-CONF 冲突",
        f"t2={[c.get('key') for c in conflicts(t2_admin)]} t1={[c.get('key') for c in conflicts(t1_admin)]}")

    # 本地版本比 Hub 旧：t2 断开同步期间改了 SM-CONF2，之后 Hub 控制台又改了同一个产品
    hub_admin.post("/api/mes/products", {"code": "SM-CONF2", "name": "冲突产品二"})
    poll(lambda: has_product(t1_admin, "SM-CONF2") and has_product(t2_admin, "SM-CONF2"), 25)
    disable_sync(t2_admin)
    t2_admin.put("/api/mes/products/SM-CONF2", {"name": "T2改二"})
    time.sleep(0.05)
    hub_admin.put("/api/mes/products/SM-CONF2", {"name": "Hub改二"})
    enable_sync(t2_admin)
    got = poll(lambda: any(c.get("key") == "SM-CONF2" for c in conflicts(t2_admin)), 30)
    chk("本地比 Hub 旧：推送 409 进冲突", bool(got), "t2 冲突含 SM-CONF2", f"keys={[c.get('key') for c in conflicts(t2_admin)]}")
    flush_pending(t2_admin)  # 等那条被拒的推送出队，再核对最终状态
    chk("服务端为准覆盖本地", product(t2_admin, "SM-CONF2").get("name") == "Hub改二", "name=Hub改二",
        f"name={product(t2_admin, 'SM-CONF2').get('name')}")
    chk("Hub 保持控制台改的值", hub_name("SM-CONF2") == "Hub改二", "Hub name=Hub改二", f"Hub name={hub_name('SM-CONF2')}")

    grp("冲突条目 local/remote 载荷；fork 把本地改动另存为副本 SM-CONF2-FORK2")
    entry = next((c for c in conflicts(t2_admin) if c.get("key") == "SM-CONF2"), None)
    chk("冲突条目存在", entry is not None, "含 SM-CONF2", "未找到")
    if entry:
        chk("local=T2改二", (entry.get("local") or {}).get("name") == "T2改二", "local=T2改二",
            f"local={(entry.get('local') or {}).get('name')}")
        remote = entry.get("remote") or {}
        rname = remote.get("name") or (remote.get("payload") or {}).get("name")
        chk("remote=Hub改二", rname == "Hub改二", "remote=Hub改二", f"remote={rname}")
        st("fork → 200", t2_admin.post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": "fork"}), 200)
        forked = product(t2_admin, "SM-CONF2-FORK2")
        chk("fork 副本 SM-CONF2-FORK2 保留本地改动", forked.get("name") == "T2改二", "name=T2改二",
            f"codes={[i.get('code') for i in products(t2_admin)][:15]} name={forked.get('name')}")
        chk("副本只在本机，不上行 Hub", not hub_has("products", "SM-CONF2-FORK2"), "Hub 无副本", "Hub 出现了副本")
    resolve_all(t2_admin)

    grp("第三产品冲突 discard 处理：冲突清零，Hub 权威不变，不生成副本")
    hub_admin.post("/api/mes/products", {"code": "SM-CONF3", "name": "冲突产品三"})
    poll(lambda: has_product(t1_admin, "SM-CONF3") and has_product(t2_admin, "SM-CONF3"), 25)
    disable_sync(t2_admin)
    t2_admin.put("/api/mes/products/SM-CONF3", {"name": "T2改三"})
    time.sleep(0.05)
    hub_admin.put("/api/mes/products/SM-CONF3", {"name": "Hub改三"})
    enable_sync(t2_admin)
    got = poll(lambda: any(c.get("key") == "SM-CONF3" for c in conflicts(t2_admin)), 30)
    chk("SM-CONF3 冲突条目存在", bool(got), "含 SM-CONF3", f"keys={[c.get('key') for c in conflicts(t2_admin)]}")
    flush_pending(t2_admin)
    entry3 = next((c for c in conflicts(t2_admin) if c.get("key") == "SM-CONF3"), None)
    if entry3:
        st("discard → 200", t2_admin.post(f"/api/hub/conflicts/{entry3['id']}/resolve", {"action": "discard"}), 200)
    resolve_all(t2_admin)
    chk("discard 后冲突清零", status(t2_admin).get("conflicts", 0) == 0, "conflicts=0",
        f"conflicts={status(t2_admin).get('conflicts')}")
    chk("Hub 保持 Hub改三", hub_name("SM-CONF3") == "Hub改三", "Hub=Hub改三", f"Hub name={hub_name('SM-CONF3')}")
    chk("discard 不生成副本", not has_product(t2_admin, "SM-CONF3-FORK2"), "无 FORK2", "出现了副本")
    chk("本地保持 Hub 版本", product(t2_admin, "SM-CONF3").get("name") == "Hub改三", "name=Hub改三",
        f"name={product(t2_admin, 'SM-CONF3').get('name')}")


def phase10_audit():
    # 先排空两终端发件箱，避免空闲长轮询期间有推送产生新变更提前唤醒
    flush_pending(t1_admin)
    flush_pending(t2_admin)
    # 空闲长轮询 wait=25（无变更）后台线程，与只读审计断言并行，最后 join
    latest = (v1("GET", "/api/v1/master/changes?since=0&limit=500", MAN_TOKEN)[1] or {}).get("latest", 0)
    idle = {}

    def idle_poll():
        t = time.monotonic()
        s2, b2, _ = v1("GET", f"/api/v1/master/changes?since={latest}&wait=25", MAN_TOKEN)
        idle["elapsed"] = time.monotonic() - t
        idle["status"] = s2
        idle["body"] = b2

    th = threading.Thread(target=idle_poll, daemon=True)
    th.start()

    grp("Hub 控制台审计：发布/固件/产品/报告操作留痕")
    s, b, _ = hub_admin.get("/api/hub/audit?limit=500")
    actions = set(b.get("actions", [])) if isinstance(b, dict) else set()
    items = b.get("items", []) if isinstance(b, dict) else []
    chk("审计含发布流程", "发布流程" in actions, "含发布流程", f"actions={sorted(actions)[:15]}")
    chk("审计含上传并释放固件", "上传并释放固件" in actions, "含固件上传", "缺")
    chk("审计含修改产品主数据", "修改产品主数据" in actions, "含产品修改", "缺")
    chk("审计含删除报告", "删除报告" in actions, "含删除报告", "缺")
    chk("审计 admin 记录充足", s == 200 and sum(1 for e in items if e.get("username") == "admin") > 5,
        "admin 记录>5", f"n={len(items)}")

    grp("审计按 action/username 过滤精确")
    s, b, _ = hub_admin.get(f"/api/hub/audit?action={q('发布流程')}&limit=500")
    items = b.get("items", []) if isinstance(b, dict) else []
    chk("action 过滤只含发布流程", s == 200 and items and all(e.get("action") == "发布流程" for e in items),
        "全部 action=发布流程", f"n={len(items)} actions={ {e.get('action') for e in items} }")
    s, b, _ = hub_admin.get("/api/hub/audit?username=admin&limit=500")
    items = b.get("items", []) if isinstance(b, dict) else []
    chk("username 过滤只含 admin", s == 200 and items and all(e.get("username") == "admin" for e in items),
        "全部 username=admin", f"n={len(items)}")

    grp("终端审计上行到 Hub（source=terminal 有记录）")
    got = poll(lambda: (hub_admin.get("/api/hub/stats/audit?source=terminal&range=30d")[1] or {}).get("summary", {}).get("events", 0) > 0, 30)
    chk("Hub 收到终端审计", bool(got), "terminal events>0",
        f"events={(hub_admin.get('/api/hub/stats/audit?source=terminal&range=30d')[1] or {}).get('summary', {}).get('events')}")

    grp("审计分页边界 limit 0/501、offset -1 → 422")
    st("limit=0 → 422", hub_admin.get("/api/hub/audit?limit=0"), 422, boundary=True)
    st("limit=501 → 422", hub_admin.get("/api/hub/audit?limit=501"), 422, boundary=True)
    st("offset=-1 → 422", hub_admin.get("/api/hub/audit?offset=-1"), 422, boundary=True)

    th.join(35)
    grp("长轮询 wait=25 无变更超时返回空")
    ok = idle.get("status") == 200 and (idle.get("body") or {}).get("changes") == [] and 20 <= idle.get("elapsed", 0) <= 32
    chk("wait=25 空闲约 25s 返回空", ok, "200 空 changes 且约 25s",
        f"status={idle.get('status')} elapsed={idle.get('elapsed', -1):.1f} n={len((idle.get('body') or {}).get('changes', []))}", boundary=True)


def main():
    t0 = time.monotonic()
    phases = [phase0_setup, phase1_master, phase2_flow, phase3_uplink_conflict, phase4_firmware,
              phase5_reports, phase6_provision, phase7_cursor_order, phase8_boundaries,
              phase9_concurrent, phase10_audit]
    try:
        for ph in phases:
            try:
                ph()
                flush_grp()
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                flush_grp()
                chk(f"{ph.__name__} 阶段异常中断", False, "该阶段全部用例执行完成",
                    f"{type(exc).__name__}: {exc}")
    finally:
        for env in (t1, t2):
            try:
                env.stop()
            except Exception:
                pass
        hub.stop()
    cases = [json.loads(line) for line in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    failed = sum(1 for c in cases if c["status"] == "FAIL")
    boundary = sum(1 for c in cases if c.get("boundary"))
    print("\n========== 汇总 ==========")
    print(f"用例 {len(cases)} | PASS {passed} | FAIL {failed} | 边界 {boundary} | 耗时 {time.monotonic() - t0:.0f}s")
    for c in cases:
        if c["status"] == "FAIL":
            print(f"FAIL {c['id']} {c['title']} | 期望 {c['expected']} | 实际 {c['actual']}")
            if c.get("bug"):
                print(f"  BUG {c['bug']['summary']} | {c['bug']['root_cause']} | {c['bug']['location']} | 严重度 {c['bug']['severity']}")


if __name__ == "__main__":
    main()