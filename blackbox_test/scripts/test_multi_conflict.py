# -*- coding: utf-8 -*-
"""multi_conflict 黑盒测试（第二轮深度）：多终端同时接入一个 Hub 时的数据冲突 / 丢失 / 错乱。

环境：1 Hub(8831) + 3 终端(8832/8833/8834)，各自独立数据目录与虚拟设备/MES。
主题覆盖：接入（同工站多台终端并存、不顶替；停用/重置 token 要指定设备）、同 SN 跨工站、报告不可修改、
report-state 归属、主数据 revision 冲突、run.id 跨工站冲突拒收、并发不丢不重、seq 乱序丢弃、停用/恢复、汇总一致性。

只用 HTTP 模拟数据驱动；不修改项目源码；结果写 results/cases_multi_conflict.jsonl、hits_multi_conflict.jsonl。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_multi_conflict.py
"""
from __future__ import annotations

import json
import shutil
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))
from bb_common import (  # noqa: E402
    ENVS_DIR, HUB_ROUTES, RESULTS_DIR, Client, Env, Recorder, unique_sn,
)

MODULE = "multi_conflict"
rec = Recorder(MODULE)
_seq = 0


def cid() -> str:
    global _seq
    _seq += 1
    return f"MC-{_seq:03d}"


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
    if g["n"] == 0:
        g["ok"] = False
        g["fails"].append("组内没有任何断言被执行（可能中途异常）")
    actual = f"{g['n']} 项断言全部通过" if g["ok"] else "；".join(g["fails"])[:500]
    rec.check(cid(), g["title"], g["ok"], f"组内 {g['n']} 项断言全部通过", actual,
              boundary=g["boundary"], bug=g["bug"], severity=g["severity"])


def chk(title, cond, expected, actual, **kw) -> bool:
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


def st(title, resp, want, *, boundary=False, cond=None, desc="") -> bool:
    if len(resp) == 2:
        status, body = resp
    else:
        status, body, _ = resp
    ok = status == want and (cond is None or bool(cond(body)))
    actual = f"HTTP {status}" + (f" | {desc}" if desc else "") + ("" if ok else f" | body={json.dumps(body, ensure_ascii=False)[:220]}")
    return chk(title, ok, f"HTTP {want}" + (f" 且 {desc}" if desc else ""), actual, boundary=boundary)


def poll(fn, timeout=30.0, interval=0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


def now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def mkbug(summary, root_cause, location, reproduce, severity, suggestion):
    return {"summary": summary, "root_cause": root_cause, "location": location,
            "reproduce": reproduce, "severity": severity, "suggestion": suggestion}


# ---------------------------------------------------------------- 环境
for name in ("mc_hub", "mc_t1", "mc_t2", "mc_t3"):
    d = ENVS_DIR / name
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
for f in (RESULTS_DIR / f"cases_{MODULE}.jsonl", RESULTS_DIR / f"hits_{MODULE}.jsonl"):
    if f.exists():
        f.unlink()

hub = Env("mc_hub", 8831, 8751, 8761, role="hub")
t1 = Env("mc_t1", 8832, 8752, 8762)
t2 = Env("mc_t2", 8833, 8753, 8763)
t3 = Env("mc_t3", 8834, 8754, 8764)
HUB_URL = "http://127.0.0.1:8831"

hub_admin = anon = None
tadmin = {}          # 1/2/3 -> 终端管理员 Client
TOK = {}             # 协议终端 token：P1/P2/P3/G1
DEV = {}             # 协议终端 device_id
SIDE = {}            # 同工站并存的另一台终端的 token（验证「停用/接入只影响那一台」）
first_pk = None      # MC-P1 第一台设备的行 id
GCODE = ""           # 通用接入码

# 数据账本：用于汇总一致性精确核对
LIVE = {}            # report_no -> station（有效报告）
TRASH = {}           # report_no -> station（回收站）
RUNS = set()         # 已落库 run_id（含调试）
AUDIT_N = 0          # 通过协议上行的审计记录数


def v1(method, path, token=None, payload=None, **kw):
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return hub_admin.request(method, path, payload, headers=headers, **kw)


def fresh_v1():
    """线程安全的独立 v1 客户端（并发用，避免共享 opener）。"""
    c = Client(hub.base_url, MODULE, routes=HUB_ROUTES)

    def call(method, path, token=None, payload=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return c.request(method, path, payload, headers=headers)
    return call


def bundle(run_id, sn, report_no, station, product, dev_id, *, marker=None, debug=False, status="PASS"):
    t = now_iso()
    run = {"id": run_id, "station": station, "sn": sn, "product_model": product,
           "flow_uid": "mc-flow-x", "flow_version": 1, "status": status, "debug": debug,
           "started_at": t, "finished_at": t, "duration_ms": 1000, "operator": "bb"}
    rj = {"sn": sn, "product_model": product, "status": status,
          "items": [{"item_id": "i1", "status": status}]}
    if marker is not None:
        rj["marker"] = marker
    report = {"report_no": report_no, "status": status, "summary": {"total": 1, "passed": 1, "failed": 0},
              "report_json": rj}
    payload = {"device": {"device_id": dev_id, "station": station}, "run": run,
               "items": [{"item_id": "i1", "item_name": "电压", "sequence": 1, "status": status, "duration_ms": 10}],
               "controls": [], "flash_records": [], "batch_id": f"mc-b-{run_id}"}
    if not debug:
        payload["report"] = report
    return payload


def ingest(token, payload, *, ledger=True):
    s, b, _ = v1("POST", "/api/v1/ingest/run", token, payload)
    if ledger and s == 200 and isinstance(b, dict) and b.get("ok") and not b.get("duplicate"):
        run = payload.get("run", {})
        RUNS.add(run.get("id"))
        if not run.get("debug"):
            rp = payload.get("report", {})
            LIVE[rp.get("report_no")] = run.get("station")
    return s, b


def to_trash(no):
    if no in LIVE:
        TRASH[no] = LIVE.pop(no)


def to_live(no):
    if no in TRASH:
        LIVE[no] = TRASH.pop(no)


def purge(no):
    TRASH.pop(no, None)
    LIVE.pop(no, None)


def reports(**qs):
    q = "&".join(f"{k}={v}" for k, v in qs.items())
    _, b, _ = hub_admin.get("/api/reports" + (f"?{q}" if q else "?limit=200"))
    return b if isinstance(b, dict) else {}


def station_total(station):
    return reports(station=station, limit=200).get("total", 0)


def hub_master():
    _, b, _ = hub_admin.get("/api/hub/master")
    return b if isinstance(b, dict) else {}


def tstatus(i):
    _, b, _ = tadmin[i].get("/api/hub/status")
    return b if isinstance(b, dict) else {}


def tproducts(i):
    _, b, _ = tadmin[i].get("/api/mes/products")
    return b.get("items", []) if isinstance(b, dict) else []


def discard_all_conflicts(i):
    for _ in range(8):
        _, lst, _ = tadmin[i].get("/api/hub/conflicts")
        if not isinstance(lst, list) or not lst:
            return
        for c in lst:
            tadmin[i].post(f"/api/hub/conflicts/{c['id']}/resolve", {"action": "discard"})


# ================================================================ 阶段
def phase0():
    global hub_admin, anon
    hub.start(); t1.start(); t2.start(); t3.start()
    hub_admin = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    anon = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    for i, env in ((1, t1), (2, t2), (3, t3)):
        tadmin[i] = Client(env.base_url, MODULE)

    grp("环境健康：Hub role=hub，三终端正常")
    st("Hub health role=hub", hub_admin.get("/api/health"), 200,
       cond=lambda x: x.get("role") == "hub" and x.get("status") == "ok")
    for i in (1, 2, 3):
        st(f"终端 t{i} health", tadmin[i].get("/api/health"), 200, cond=lambda x: x.get("status") == "ok")

    grp("四端管理员登录、终端初始关闭后台同步/发现")
    st("Hub admin 登录", hub_admin.login("admin", "admin123"), 200)
    for i in (1, 2, 3):
        st(f"t{i} admin 登录", tadmin[i].login("admin", "admin123"), 200)
        st(f"t{i} 关闭同步/发现", tadmin[i].put("/api/hub/config", {"enabled": False, "discovery": False}), 200)

    grp("三终端 station_id 改为不同值（MC-E1/E2/E3）")
    for i, code in ((1, "MC-E1"), (2, "MC-E2"), (3, "MC-E3")):
        st(f"t{i} 设 station_id={code}", tadmin[i].put("/api/settings", {"station_id": code}), 200,
           cond=lambda x, c=code: x.get("station_id") == c)
        _, b, _ = tadmin[i].get("/api/settings")
        chk(f"t{i} station_id 已生效", b.get("station_id") == code, code, f"{b.get('station_id')}")

    grp("空库总览为零、未登录/无 token 拒绝")
    st("空库 overview 计数为 0", hub_admin.get("/api/hub/overview"), 200,
       cond=lambda x: x.get("devices", {}).get("total") == 0 and x.get("reports", {}).get("count") == 0 and x.get("runs") == 0)
    st("未登录 overview → 401", anon.get("/api/hub/overview"), 401)
    st("无 token 握手 → 401", v1("POST", "/api/v1/handshake", None, {"device_id": "mcanon01"}), 401)


def phase_enroll():
    global GCODE, first_pk
    grp("接入方式初始关闭：自助接入 403、非法方式 422")
    st("初始 mode=off", hub_admin.get("/api/hub/enrollment"), 200, cond=lambda x: x.get("mode") == "off")
    st("off 模式接入 → 403", hub_admin.post("/api/v1/enroll", {"station_code": "MC-P1", "device_id": "mcp1dev01"}), 403)
    st("非法接入方式 → 422", hub_admin.put("/api/hub/enrollment", {"mode": "whatever"}), 422)

    grp("开放接入：T1 注册成功发 token")
    st("切换 open", hub_admin.put("/api/hub/enrollment", {"mode": "open"}), 200, cond=lambda x: x.get("mode") == "open")
    s, b, _ = hub_admin.post("/api/v1/enroll", {"station_code": "MC-P1", "device_id": "mcp1dev01", "name": "协议终端1"})
    st("T1 开放接入 → 200 created", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("created") is True)
    TOK["P1"] = b.get("token", ""); DEV["P1"] = "mcp1dev01"
    first_pk = (b.get("device") or {}).get("id")

    grp("开放接入同 station_code 第二台 → 200 并存（独立设备行与 token，不顶替）")
    s, b, _ = hub_admin.post("/api/v1/enroll", {"station_code": "MC-P1", "device_id": "mcp1other"})
    st("第二台同工站接入 → 200 created", (s, b, _), 200,
       cond=lambda x: x.get("created") is True and bool(x.get("token")) and x.get("token") != TOK["P1"]
       and (x.get("device") or {}).get("id") != first_pk)
    st("原终端 token 握手仍 200（未被顶替）",
       v1("POST", "/api/v1/handshake", TOK["P1"], {"device_id": DEV["P1"], "station_code": "MC-P1"}), 200)

    grp("T2/T3 各自工站开放接入成功")
    for key, station, dev in (("P2", "MC-P2", "mcp2dev01"), ("P3", "MC-P3", "mcp3dev01")):
        s, b, _ = hub_admin.post("/api/v1/enroll", {"station_code": station, "device_id": dev})
        st(f"{key} 接入 → 200", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
        TOK[key] = b.get("token", ""); DEV[key] = dev

    grp("三终端握手绑定 device_id，hub_id 一致")
    hub_ids = set()
    for key, station in (("P1", "MC-P1"), ("P2", "MC-P2"), ("P3", "MC-P3")):
        s, b, _ = v1("POST", "/api/v1/handshake", TOK[key], {"device_id": DEV[key], "station_code": station})
        st(f"{key} 握手绑定", (s, b, _), 200, cond=lambda x, stn=station: x.get("station_code") == stn and bool(x.get("hub_id")))
        hub_ids.add(b.get("hub_id"))
    chk("三终端连的是同一个 Hub（hub_id 唯一）", len(hub_ids) == 1, "1 个 hub_id", f"{hub_ids}")

    grp("握手工站不一致 409、token 已绑定异设备 409")
    st("握手工站不一致 → 409", v1("POST", "/api/v1/handshake", TOK["P1"], {"device_id": DEV["P1"], "station_code": "MC-P2"}), 409)
    st("握手换 device_id → 409", v1("POST", "/api/v1/handshake", TOK["P1"], {"device_id": "mcsomeone"}), 409)

    grp("通用接入码：三终端各自工站注册成功")
    s, b, _ = hub_admin.post("/api/hub/enrollment")
    st("生成通用码（切 code 模式）", (s, b, _), 200, cond=lambda x: x.get("mode") == "code" and bool(x.get("enroll_code")))
    GCODE = b.get("enroll_code", "")
    for station, dev in (("MC-G1", "mcg1dev01"), ("MC-G2", "mcg2dev01"), ("MC-G3", "mcg3dev01")):
        s, b, _ = hub_admin.post("/api/v1/enroll", {"code": GCODE, "station_code": station, "device_id": dev})
        st(f"通用码接入 {station}", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
        if station == "MC-G1":
            TOK["G1"] = b.get("token", ""); DEV["G1"] = dev

    grp("通用码接入同工站的另一台电脑：200 并存，原终端 token 仍有效")
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": GCODE, "station_code": "MC-P2", "device_id": "mcgrab01"})
    st("通用码接入已有终端的工站 → 200 新 token", (s, b, _), 200,
       cond=lambda x: bool(x.get("token")) and x.get("token") != TOK["P2"])
    SIDE["P2"] = b.get("token", "") if isinstance(b, dict) else ""
    st("原终端 token 握手仍 200（未被顶替）",
       v1("POST", "/api/v1/handshake", TOK["P2"], {"device_id": DEV["P2"], "station_code": "MC-P2"}), 200)

    grp("专属码首次使用：新电脑接入并独占该码；原终端不被顶替、token 仍有效")
    s, b, _ = hub_admin.post("/api/hub/enrollment/codes", {"station_code": "MC-P1", "days": 30})
    st("生成 MC-P1 专属码 → 201", (s, b, _), 201, cond=lambda x: bool(x.get("enroll_code")))
    take_code = b.get("enroll_code", "")
    old_p1 = TOK["P1"]
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": take_code, "station_code": "MC-P1", "device_id": "mcp1take1"})
    st("专属码首次使用 → 200 新 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("token") != old_p1)
    TOK["P1"] = b.get("token", ""); DEV["P1"] = "mcp1take1"
    st("原终端 token 握手仍 200", v1("POST", "/api/v1/handshake", old_p1, {"device_id": "mcp1dev01", "station_code": "MC-P1"}), 200)
    st("原终端 token 上行仍 200", v1("POST", "/api/v1/ingest/scan", old_p1, {"station": "MC-P1", "events": []}), 200)

    grp("已用专属码换设备再接 → 403（一码一机）")
    st("已用专属码异设备 → 403", hub_admin.post("/api/v1/enroll", {"code": take_code, "station_code": "MC-P1", "device_id": "mcp1late"}), 403)

    grp("专属码配错工站 → 403")
    st("专属码错工站 → 403", hub_admin.post("/api/v1/enroll", {"code": take_code, "station_code": "MC-P2", "device_id": "mcwrong1"}), 403)

    grp("token 重置：旧 token 401、新 token 可用、解绑后可重新自助接入")
    old_g1 = TOK["G1"]
    s, b, _ = hub_admin.post("/api/hub/devices/MC-G1/token")
    st("重置 MC-G1 token → 200 新 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("token") != old_g1)
    reset_tok = b.get("token", "")
    st("重置后旧 token → 401", v1("POST", "/api/v1/handshake", old_g1, {"device_id": "mcg1dev01"}), 401)
    st("新 token 握手可用", v1("POST", "/api/v1/handshake", reset_tok, {"device_id": "mcg1new01"}), 200)
    hub_admin.post("/api/hub/devices/MC-G1/token")  # 再重置一次以解绑
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": GCODE, "station_code": "MC-G1", "device_id": "mcg1re001"})
    st("解绑后通用码重新接入 → 200", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
    TOK["G1"] = b.get("token", ""); DEV["G1"] = "mcg1re001"

    grp("接入审计：成功与被拒均留痕")
    _, b, _ = hub_admin.get("/api/hub/audit?action=" + urllib.parse.quote("终端自助接入") + "&limit=200")
    items = b.get("items", []) if isinstance(b, dict) else []
    chk("审计含成功接入", any(x.get("success") for x in items), "有 success=True", f"n={len(items)}")
    chk("审计含被拒接入", any(not x.get("success") for x in items), "有 success=False", f"n={len(items)}")

    grp("接入字段边界：device_id 7/65、station 65/* → 422", )
    st("device_id 7 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "MC-BND", "device_id": "a" * 7}), 422, boundary=True)
    st("device_id 65 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "MC-BND", "device_id": "a" * 65}), 422, boundary=True)
    st("station 65 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "s" * 65, "device_id": "mcbnd001"}), 422, boundary=True)
    st("station=* → 422", hub_admin.post("/api/v1/enroll", {"station_code": "*", "device_id": "mcbnd001"}), 422)


def phase_master():
    grp("Hub 主数据种子：产品 A/B + 9 个工站")
    for code, name in (("MC-PROD-A", "产品A"), ("MC-PROD-B", "产品B")):
        st(f"建产品 {code}", hub_admin.post("/api/mes/products", {"code": code, "name": name}), 201)
    for code in ("MC-P1", "MC-P2", "MC-P3", "MC-G1", "MC-G2", "MC-G3", "MC-E1", "MC-E2", "MC-E3"):
        st(f"建工站 {code}", hub_admin.post("/api/mes/stations", {"code": code, "name": code}), 201)

    grp("T1 推送产品 MC-CPX 版本A → 200 带 revision")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P1"],
                 {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": 0, "payload": {"name": "版本A"}})
    st("T1 推送新产品", (s, b, _), 200, cond=lambda x: int(x.get("revision", 0)) > 0)
    r1 = b.get("revision", 0)

    grp("T2 同产品 base0 版本B → 409 带远端（版本A）")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P2"],
                 {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": 0, "payload": {"name": "版本B"}})
    st("T2 过期基线推送 → 409", (s, b, _), 409,
       cond=lambda x: (x.get("detail") or {}).get("remote", {}).get("payload", {}).get("name") == "版本A")

    grp("T2 按正确基线推版本B 成功；T1 旧基线被拒；Hub 保留版本B")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P2"],
                 {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": r1, "payload": {"name": "版本B"}})
    st("T2 正确基线推送 → 200", (s, b, _), 200, cond=lambda x: int(x.get("revision", 0)) > r1)
    r2 = b.get("revision", 0)
    st("T1 旧基线推版本A → 409", v1("POST", "/api/v1/master/push", TOK["P1"],
       {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": r1, "payload": {"name": "版本A"}}), 409)
    prods = {p["code"]: p for p in hub_master().get("products", [])}
    chk("Hub 保留版本B（旧 revision 不覆盖）", prods.get("MC-CPX", {}).get("name") == "版本B", "版本B", f"{prods.get('MC-CPX', {}).get('name')}")

    grp("T3 同内容重复推送幂等（revision 不变）")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P3"],
                 {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": 0, "payload": {"name": "版本B"}})
    st("同内容幂等", (s, b, _), 200, cond=lambda x: x.get("revision") == r2)

    grp("两终端并发推同一产品（同基线不同内容）：一成一拒，不互相覆盖")
    call = fresh_v1()
    barrier = threading.Barrier(2)
    res = {}

    def pusher(tag, name):
        barrier.wait()
        s, b, _ = call("POST", "/api/v1/master/push", TOK[tag],
                       {"entity": "product", "key": "MC-CPX", "op": "upsert", "base_revision": r2, "payload": {"name": name}})
        res[tag] = (s, b.get("revision") if isinstance(b, dict) else None)

    ths = [threading.Thread(target=pusher, args=("P1", "并发甲")), threading.Thread(target=pusher, args=("P2", "并发乙"))]
    [t.start() for t in ths]; [t.join(20) for t in ths]
    statuses = sorted([res.get("P1", (0,))[0], res.get("P2", (0,))[0]])
    chk("并发推送恰好一成一拒", statuses == [200, 409], "[200,409]", f"{statuses}")
    winner = "并发甲" if res.get("P1", (0,))[0] == 200 else "并发乙"
    prods = {p["code"]: p for p in hub_master().get("products", [])}
    chk("Hub 内容等于成功方（无错乱）", prods.get("MC-CPX", {}).get("name") == winner, winner, f"{prods.get('MC-CPX', {}).get('name')}")

    def flow_def(name, cmd, op, exp):
        return {"schema_version": 1, "name": name, "product_model": "MC-PROD-A", "station_code": "",
                "steps": [{"id": "s1", "name": "项", "protocol": "simulator", "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
                           "actions": [{"type": "request", "data": cmd, "encoding": "text", "save_as": "r"},
                                       {"type": "assert", "actual": "${r}", "operator": op, "expected": exp}]}]}

    def flow_payload(name, ver, definition):
        return {"name": name, "product_model": "MC-PROD-A", "station_code": "", "version": ver, "enabled": True, "definition": definition}

    defA = flow_def("MC流程A", "AT+SELFTEST?", "equals", "PASS")
    defB = flow_def("MC流程B", "AT+VOLTAGE?", "between", [11.5, 12.5])

    grp("两终端推同一 flow_uid：T1 v1 成功，T2 同版本不同内容 409")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P1"],
                 {"entity": "flow", "key": "MC-FLOW-1", "op": "upsert", "base_revision": 0, "payload": flow_payload("MC流程A", 1, defA)})
    st("T1 流程 v1 → 200", (s, b, _), 200, cond=lambda x: int(x.get("revision", 0)) > 0)
    fr1 = b.get("revision", 0)
    st("T2 同版本不同内容 → 409", v1("POST", "/api/v1/master/push", TOK["P2"],
       {"entity": "flow", "key": "MC-FLOW-1", "op": "upsert", "base_revision": 0, "payload": flow_payload("MC流程B", 1, defB)}), 409)

    grp("T2 升版 v2 成功；T1 旧版被拒；T3 拉取到 v2")
    s, b, _ = v1("POST", "/api/v1/master/push", TOK["P2"],
                 {"entity": "flow", "key": "MC-FLOW-1", "op": "upsert", "base_revision": fr1, "payload": flow_payload("MC流程B", 2, defB)})
    st("T2 流程 v2 → 200", (s, b, _), 200, cond=lambda x: int(x.get("revision", 0)) > fr1)
    st("T1 旧版流程 → 409", v1("POST", "/api/v1/master/push", TOK["P1"],
       {"entity": "flow", "key": "MC-FLOW-1", "op": "upsert", "base_revision": fr1, "payload": flow_payload("MC流程A", 1, defA)}), 409)
    s, b, _ = v1("GET", "/api/v1/master/changes?since=0&limit=500", TOK["P3"])
    flow_change = next((c for c in b.get("changes", []) if c.get("key") == "MC-FLOW-1"), {})
    st("T3 增量拉取含流程 v2", (s, b, _), 200, cond=lambda x: flow_change.get("payload", {}).get("version") == 2)

    grp("三真实终端经各自 station_id 接入 Hub（open/code），设备列表共 12 台（同工站并存不合并）")
    for i, code in ((1, "MC-E1"), (2, "MC-E2"), (3, "MC-E3")):
        cfg = {"enabled": True, "url": HUB_URL, "enroll_code": GCODE, "station_code": code,
               "discovery": False, "interval_seconds": 5, "timeout_seconds": 10}
        st(f"t{i} 保存同步配置", tadmin[i].put("/api/hub/config", cfg), 200)
        s, b, _ = tadmin[i].post("/api/hub/test")
        st(f"t{i} 测试连接接入", (s, b, _), 200, cond=lambda x, c=code: x.get("station_code") == c and bool(x.get("hub_id")))
    _, b, _ = hub_admin.get("/api/hub/devices")
    by_station: dict = {}
    for row in b if isinstance(b, list) else []:
        by_station[row.get("station_code")] = by_station.get(row.get("station_code"), 0) + 1
    # MC-P1 三台（开放接入 + 同工站并存 + 专属码新电脑）、MC-P2 两台（开放接入 + 通用码并存），其余各一台
    want = {"MC-P1": 3, "MC-P2": 2, "MC-P3": 1, "MC-G1": 1, "MC-G2": 1, "MC-G3": 1, "MC-E1": 1, "MC-E2": 1, "MC-E3": 1}
    chk("Hub 设备列表共 12 台", by_station == want, "12（P1×3/P2×2/其余×1）", f"{sum(by_station.values())}（{by_station}）")

    grp("t1 下行同步：游标追上、本地含 Hub 产品")
    tadmin[1].post("/api/hub/sync-now")
    latest = hub_master().get("latest_revision") or max((p.get("revision", 0) for p in hub_master().get("products", [])), default=0)
    _, hb, _ = hub_admin.get("/api/hub/overview")
    latest = hb.get("master", {}).get("latest_revision", 0)
    got = poll(lambda: tstatus(1).get("master_cursor", 0) >= latest and any(p.get("code") == "MC-PROD-A" for p in tproducts(1)), 40)
    chk("t1 游标追上且本地有 MC-PROD-A", bool(got), f"cursor>={latest} 且含 MC-PROD-A",
        f"cursor={tstatus(1).get('master_cursor')} has={any(p.get('code') == 'MC-PROD-A' for p in tproducts(1))}")

    grp("终端本地改产品 vs Hub 改产品 → 版本冲突进入终端冲突列表")
    tadmin[1].put("/api/hub/config", {"enabled": False})
    tadmin[1].put("/api/mes/products/MC-CPX", {"name": "终端T1改"})
    hub_admin.put("/api/mes/products/MC-CPX", {"name": "Hub改"})
    tadmin[1].put("/api/hub/config", {"enabled": True})
    tadmin[1].post("/api/hub/sync-now")
    got = poll(lambda: tstatus(1).get("conflicts", 0) >= 1 and tstatus(1).get("pending_total", 1) == 0, 40)
    chk("冲突进入列表且队列处理完", bool(got), "conflicts>=1 且 pending=0",
        f"conflicts={tstatus(1).get('conflicts')} pending={tstatus(1).get('pending_total')}")
    _, lst, _ = tadmin[1].get("/api/hub/conflicts")
    entry = next((c for c in lst if c.get("key") == "MC-CPX"), None) if isinstance(lst, list) else None
    chk("冲突条目含本地/远端载荷", entry is not None and entry.get("local", {}).get("name") == "终端T1改",
        "local.name=终端T1改", f"{entry.get('local') if entry else None}")

    grp("冲突后服务端覆盖本地；fork 另存本地副本 MC-CPX-FORK2")
    items = {p["code"]: p for p in tproducts(1)}
    chk("远端覆盖本地（name=Hub改）", items.get("MC-CPX", {}).get("name") == "Hub改", "Hub改", f"{items.get('MC-CPX', {}).get('name')}")
    if entry:
        st("fork 处理冲突", tadmin[1].post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": "fork"}), 200)
        got = poll(lambda: any(p.get("code") == "MC-CPX-FORK2" for p in tproducts(1)), 20)
        chk("fork 生成本地副本 MC-CPX-FORK2", bool(got), "本地含 MC-CPX-FORK2", "未生成")
    else:
        chk("存在冲突条目可 fork", False, "有冲突条目", "无")

    grp("discard 清零剩余冲突")
    discard_all_conflicts(1)
    chk("冲突清零", tstatus(1).get("conflicts", 0) == 0, "0", f"{tstatus(1).get('conflicts')}")

    grp("主数据推送/拉取边界：key 空、entity=firmware、limit 0/501 → 422")
    st("push key 空 → 422", v1("POST", "/api/v1/master/push", TOK["P1"], {"entity": "product", "key": "", "payload": {}}), 422)
    st("push entity=firmware → 422", v1("POST", "/api/v1/master/push", TOK["P1"], {"entity": "firmware", "key": "x", "payload": {}}), 422, boundary=True)
    st("changes limit=0 → 422", v1("GET", "/api/v1/master/changes?limit=0", TOK["P1"]), 422, boundary=True)
    st("changes limit=501 → 422", v1("GET", "/api/v1/master/changes?limit=501", TOK["P1"]), 422, boundary=True)


def phase_sn():
    global SN_X
    SN_X = unique_sn("MCX")
    grp("同 SN 跨工站：T1 产品A、T2 产品B 各上报一份报告")
    s, b = ingest(TOK["P1"], bundle("mc-sn-run1", SN_X, "MC-RPT-SN1", "MC-P1", "MC-PROD-A", DEV["P1"]))
    st("T1 SN-X 产品A 上报", (s, b, None), 200, cond=lambda x: x.get("ok"))
    s, b = ingest(TOK["P2"], bundle("mc-sn-run2", SN_X, "MC-RPT-SN2", "MC-P2", "MC-PROD-B", DEV["P2"]))
    st("T2 SN-X 产品B 上报", (s, b, None), 200, cond=lambda x: x.get("ok"))

    grp("两份报告都留档，SN 查询可见两条（工站/型号各异）")
    b = reports(sn=SN_X, limit=200)
    chk("SN-X 报告总数=2", b.get("total") == 2, "2", f"{b.get('total')}")
    stations = {i["station"] for i in b.get("items", [])}
    models = {i["product_model"] for i in b.get("items", [])}
    chk("两工站两型号都留档", stations == {"MC-P1", "MC-P2"} and models == {"MC-PROD-A", "MC-PROD-B"},
        "{MC-P1,MC-P2}/{A,B}", f"{stations}/{models}")

    grp("SN 谱系型号绑定只认第一次（产品A）")
    _, b, _ = hub_admin.get(f"/api/hub/sn/{SN_X}")
    site = (b.get("sites") or [{}])[0]
    chk("谱系绑定产品A", site.get("product_model") == "MC-PROD-A", "MC-PROD-A", f"{site.get('product_model')}")
    chk("SN 追溯 tests=2", site.get("summary", {}).get("tests") == 2, "2", f"{site.get('summary', {}).get('tests')}")

    grp("后到扫码（异型号放行/拦截）不改写已绑定型号")
    t = now_iso()
    v1("POST", "/api/v1/ingest/scan", TOK["P3"], {"station": "MC-P3", "batch_id": "mc-scan-x1",
       "events": [{"id": 1, "sn": SN_X, "product_model": "MC-PROD-B", "can_start": True, "created_at": t}]})
    v1("POST", "/api/v1/ingest/scan", TOK["P2"], {"station": "MC-P2", "batch_id": "mc-scan-x2",
       "events": [{"id": 1, "sn": SN_X, "product_model": "MC-PROD-B", "can_start": False, "reason": "model_mismatch", "created_at": t}]})
    _, b, _ = hub_admin.get(f"/api/hub/sn/{SN_X}")
    site = (b.get("sites") or [{}])[0]
    chk("扫码后谱系仍绑定产品A", site.get("product_model") == "MC-PROD-A", "MC-PROD-A", f"{site.get('product_model')}")
    chk("追溯扫码记录>=2", site.get("summary", {}).get("scans", 0) >= 2, ">=2", f"{site.get('summary', {}).get('scans')}")


def phase_imm():
    grp("同 report_no 不同内容跨终端 → 第二个 409，原报告内容不变")
    s, b = ingest(TOK["P1"], bundle("mc-imm-run1", "MC-SN-IMM", "MC-RPT-IMM", "MC-P1", "MC-PROD-A", DEV["P1"], marker="original"))
    st("T1 原报告上报", (s, b, None), 200)
    st("T2 同报告号不同内容 → 409", v1("POST", "/api/v1/ingest/run", TOK["P2"],
       bundle("mc-imm-run2", "MC-SN-IMM", "MC-RPT-IMM", "MC-P2", "MC-PROD-B", DEV["P2"], marker="tampered")), 409)
    _, d, _ = hub_admin.get("/api/reports/MC-RPT-IMM")
    chk("原报告内容未被篡改", d.get("marker") == "original", "original", f"{d.get('marker')}")

    grp("同 report_no 相同内容跨终端 → 幂等 duplicate，不产生双份")
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P2"],
                 bundle("mc-imm-run1", "MC-SN-IMM", "MC-RPT-IMM", "MC-P1", "MC-PROD-A", DEV["P1"], marker="original"))
    st("相同内容重复 → duplicate", (s, b, _), 200, cond=lambda x: x.get("duplicate") is True)
    chk("SN-IMM 报告仍只有 1 份", reports(sn="MC-SN-IMM").get("total") == 1, "1", f"{reports(sn='MC-SN-IMM').get('total')}")

    grp("同工站同 run_id 同报告号不同内容 → 409")
    st("同工站同运行不同内容 → 409", v1("POST", "/api/v1/ingest/run", TOK["P1"],
       bundle("mc-imm-run1", "MC-SN-IMM", "MC-RPT-IMM", "MC-P1", "MC-PROD-A", DEV["P1"], marker="changed")), 409)

    grp("不同工站相同 run_id（不同报告号）→ 409 run_station_conflict，先到的报告保留")
    s, b = ingest(TOK["P1"], bundle("mc-shared-run", "MC-SN-SH1", "MC-RPT-SH1", "MC-P1", "MC-PROD-A", DEV["P1"]))
    st("T1 共享 run_id 上报", (s, b, None), 200)
    s2, b2, _ = v1("POST", "/api/v1/ingest/run", TOK["P2"],
                   bundle("mc-shared-run", "MC-SN-SH2", "MC-RPT-SH2", "MC-P2", "MC-PROD-B", DEV["P2"]))
    st("T2 异工站同 run_id → 409 run_station_conflict", (s2, b2, _), 409,
       cond=lambda x: (x.get("detail") or x).get("code") == "run_station_conflict")
    chk("先到报告 MC-RPT-SH1 仍在", reports(sn="MC-SN-SH1").get("total") == 1, "1", f"{reports(sn='MC-SN-SH1').get('total')}")
    chk("后到报告未留档", reports(sn="MC-SN-SH2").get("total") == 0, "0", f"{reports(sn='MC-SN-SH2').get('total')}")

    grp("同工站相同 run_id 不同报告号 → 409 run_report_conflict，原报告不丢")
    s3, b3, _ = v1("POST", "/api/v1/ingest/run", TOK["P1"],
                   bundle("mc-shared-run", "MC-SN-SH3", "MC-RPT-SH3", "MC-P1", "MC-PROD-A", DEV["P1"]))
    if s3 == 200 and isinstance(b3, dict) and b3.get("ok") and not b3.get("duplicate"):
        LIVE["MC-RPT-SH3"] = "MC-P1"; RUNS.add("mc-shared-run")
    st("同工站同 run_id 换报告号 → 409 run_report_conflict", (s3, b3, _), 409,
       cond=lambda x: (x.get("detail") or x).get("code") == "run_report_conflict")
    chk("原报告仍未丢失", reports(sn="MC-SN-SH1").get("total") == 1, "1", f"{reports(sn='MC-SN-SH1').get('total')}")

    grp("调试运行无报告放行（两工站）；run.id 非法/缺报告 422")
    for key, station in (("P1", "MC-P1"), ("P2", "MC-P2")):
        s, b = ingest(TOK[key], bundle(f"mc-dbg-{station}", "MC-SN-DBG", "", station, "MC-PROD-A", DEV[key], debug=True))
        st(f"{station} 调试运行无报告 → 200", (s, b, None), 200, cond=lambda x: x.get("ok"))
    st("run.id 含 ../ → 422", v1("POST", "/api/v1/ingest/run", TOK["P1"], bundle("../evil", "s", "r", "MC-P1", "MC-PROD-A", DEV["P1"])), 422, boundary=True)
    st("正式运行缺报告 → 422", v1("POST", "/api/v1/ingest/run", TOK["P1"], {"run": {"id": "mc-norep", "station": "MC-P1"}}), 422)


def phase_owner():
    grp("T2 对 T1 报告 delete → ignored 且数据不变")
    s, b, _ = v1("POST", "/api/v1/ingest/report-state", TOK["P2"], {"report_no": "MC-RPT-SN1", "action": "delete"})
    st("越权 delete → ignored", (s, b, _), 200, cond=lambda x: x.get("ignored") is True)
    chk("T1 报告仍有效", "MC-RPT-SN1" in LIVE and reports(sn=SN_X).get("total") == 2, "仍有效", f"LIVE={'MC-RPT-SN1' in LIVE}")

    grp("T2 对 T1 报告 restore → ignored")
    st("越权 restore → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P2"], {"report_no": "MC-RPT-SN1", "action": "restore"}), 200,
       cond=lambda x: x.get("ignored") is True)

    grp("T2 对 T1 报告 purge → ignored 且报告仍在")
    st("越权 purge → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P2"], {"report_no": "MC-RPT-SN1", "action": "purge"}), 200,
       cond=lambda x: x.get("ignored") is True)
    chk("报告未被销毁", reports(sn=SN_X).get("total") == 2, "2", f"{reports(sn=SN_X).get('total')}")

    grp("T2 对 T1 报告 mes → ignored 且 MES 状态不变")
    st("越权 mes → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P2"],
       {"report_no": "MC-RPT-SN1", "action": "mes", "seq": 9, "mes": {"status": "OK", "attempts": 3}}), 200,
       cond=lambda x: x.get("ignored") is True)
    item = next((i for i in reports(sn=SN_X).get("items", []) if i["report_no"] == "MC-RPT-SN1"), {})
    chk("MES 状态未被改写", item.get("mes_status") in ("", None), "空", f"{item.get('mes_status')}")

    grp("越权尝试记入审计（终端越权上报）")
    _, b, _ = hub_admin.get("/api/hub/audit?action=" + urllib.parse.quote("终端越权上报（已拒绝）") + "&limit=200")
    items = b.get("items", []) if isinstance(b, dict) else []
    denied = [x for x in items if x.get("target") == "MC-RPT-SN1"]
    chk("越权审计>=4 条且目标正确", len(denied) >= 4, ">=4", f"{len(denied)}")

    grp("T1 对自己报告 delete→回收站可见→restore→恢复")
    st("T1 delete 自己报告", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-SN1", "action": "delete", "username": "t1op"}), 200,
       cond=lambda x: x.get("ok") and not x.get("ignored"))
    to_trash("MC-RPT-SN1")
    chk("回收站可见该报告", reports(sn=SN_X, deleted="true").get("total") == 1, "1", f"{reports(sn=SN_X, deleted='true').get('total')}")
    st("T1 restore", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-SN1", "action": "restore"}), 200)
    to_live("MC-RPT-SN1")
    chk("恢复后有效报告=2", reports(sn=SN_X).get("total") == 2, "2", f"{reports(sn=SN_X).get('total')}")

    grp("purge 不在回收站的报告 → ignored；delete 后 purge 彻底删除")
    st("未删除直接 purge → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-SN1", "action": "purge"}), 200,
       cond=lambda x: x.get("ignored") is True)
    v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-SN1", "action": "delete"})
    to_trash("MC-RPT-SN1")
    st("回收站内 purge → ok", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-SN1", "action": "purge"}), 200,
       cond=lambda x: x.get("ok") and not x.get("ignored"))
    purge("MC-RPT-SN1")
    st("彻底删除后详情 → 404", hub_admin.get("/api/reports/MC-RPT-SN1"), 404)

    grp("跨工站代传归属：T2 替 MC-P1 传报告，T3 越权 ignored，T2/T1 可管理")
    s, b = ingest(TOK["P2"], bundle("mc-cross-run", "MC-SN-CROSS", "MC-RPT-CROSS", "MC-P1", "MC-PROD-A", DEV["P2"]))
    st("T2 代传 MC-P1 报告 → 200", (s, b, None), 200)
    st("T3 越权 delete → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P3"], {"report_no": "MC-RPT-CROSS", "action": "delete"}), 200,
       cond=lambda x: x.get("ignored") is True)
    st("T2（上传方）delete → ok", v1("POST", "/api/v1/ingest/report-state", TOK["P2"], {"report_no": "MC-RPT-CROSS", "action": "delete"}), 200,
       cond=lambda x: x.get("ok") and not x.get("ignored"))
    to_trash("MC-RPT-CROSS")
    st("T1（工站归属）restore → ok", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-CROSS", "action": "restore"}), 200,
       cond=lambda x: x.get("ok") and not x.get("ignored"))
    to_live("MC-RPT-CROSS")

    grp("report-state 未知报告 ignored、非法 action/缺 report_no 422")
    st("未知报告 → ignored", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-NO-SUCH", "action": "delete"}), 200,
       cond=lambda x: x.get("ignored") is True)
    st("非法 action → 422", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"report_no": "MC-RPT-IMM", "action": "hack"}), 422)
    st("缺 report_no → 422", v1("POST", "/api/v1/ingest/report-state", TOK["P1"], {"action": "delete"}), 422, boundary=True)

    grp("本终端 MES 状态 seq 乱序：旧 seq 不回退")
    st("mes seq=5 OK", v1("POST", "/api/v1/ingest/report-state", TOK["P1"],
       {"report_no": "MC-RPT-IMM", "action": "mes", "seq": 5, "mes": {"status": "OK", "attempts": 1}}), 200)
    st("mes seq=3 FAIL（旧）", v1("POST", "/api/v1/ingest/report-state", TOK["P1"],
       {"report_no": "MC-RPT-IMM", "action": "mes", "seq": 3, "mes": {"status": "FAIL", "attempts": 9}}), 200)
    item = next((i for i in reports(sn="MC-SN-IMM").get("items", []) if i["report_no"] == "MC-RPT-IMM"), {})
    chk("MES 状态仍为 OK（旧 seq 丢弃）", item.get("mes_status") == "OK", "OK", f"{item.get('mes_status')}")


def phase_conc():
    grp("3 终端并发上行 30 份不同报告 → Hub 精确 30、无重复")
    before = {s: station_total(s) for s in ("MC-P1", "MC-P2", "MC-P3")}
    barrier = threading.Barrier(3)
    results = []
    lock = threading.Lock()

    def worker(key, station):
        call = fresh_v1()
        barrier.wait()
        for n in range(10):
            rid = f"mc-cc-{station}-{n}"
            no = f"MC-RPT-CC-{station}-{n}"
            s, b, _ = call("POST", "/api/v1/ingest/run", TOK[key], bundle(rid, f"MC-SN-CC-{station}-{n}", no, station, "MC-PROD-A", DEV[key]))
            with lock:
                results.append((s, no, station, b.get("duplicate") if isinstance(b, dict) else None))

    ths = [threading.Thread(target=worker, args=k) for k in (("P1", "MC-P1"), ("P2", "MC-P2"), ("P3", "MC-P3"))]
    [t.start() for t in ths]; [t.join(60) for t in ths]
    ok_all = all(s == 200 for s, _, _, _ in results)
    chk("30 份并发上行全部 200", ok_all and len(results) == 30, "30x200", f"n={len(results)} codes={sorted(set(s for s, _, _, _ in results))}")
    for s, no, station, dup in results:
        if s == 200 and not dup:
            LIVE[no] = station; RUNS.add(f"mc-cc-{station}-{int(no.rsplit('-', 1)[1])}")
    delta = {s: station_total(s) - before[s] for s in before}
    chk("每工站精确 +10", all(delta[s] == 10 for s in delta), "各 +10", f"{delta}")

    grp("同批次 30 份并发重发 → 全幂等 duplicate，总数不增")
    before_total = sum(station_total(s) for s in ("MC-P1", "MC-P2", "MC-P3"))
    barrier2 = threading.Barrier(3)
    res2 = []

    def resend(key, station):
        call = fresh_v1()
        barrier2.wait()
        for n in range(10):
            rid = f"mc-cc-{station}-{n}"
            no = f"MC-RPT-CC-{station}-{n}"
            s, b, _ = call("POST", "/api/v1/ingest/run", TOK[key], bundle(rid, f"MC-SN-CC-{station}-{n}", no, station, "MC-PROD-A", DEV[key]))
            with lock:
                res2.append((s, b.get("duplicate") if isinstance(b, dict) else None))

    ths = [threading.Thread(target=resend, args=k) for k in (("P1", "MC-P1"), ("P2", "MC-P2"), ("P3", "MC-P3"))]
    [t.start() for t in ths]; [t.join(60) for t in ths]
    chk("重发全部 200 且 duplicate", all(s == 200 and d for s, d in res2), "30x200 duplicate",
        f"codes={sorted(set(s for s, _ in res2))} dup={sum(1 for _, d in res2 if d)}")
    after_total = sum(station_total(s) for s in ("MC-P1", "MC-P2", "MC-P3"))
    chk("重发后总数不增", after_total == before_total, f"{before_total}", f"{after_total}")

    grp("并发首次上行同一新报告号（check-then-insert 竞态）→ 不应 500/重复")
    race_codes = []
    race_no = "MC-RPT-RACE"
    barrier3 = threading.Barrier(2)

    def racer(key):
        call = fresh_v1()
        barrier3.wait()
        s, b, _ = call("POST", "/api/v1/ingest/run", TOK[key], bundle("mc-race-run", "MC-SN-RACE", race_no, "MC-P1", "MC-PROD-A", DEV[key]))
        with lock:
            race_codes.append(s)

    ths = [threading.Thread(target=racer, args=("P1",)), threading.Thread(target=racer, args=("P2",))]
    [t.start() for t in ths]; [t.join(30) for t in ths]
    no500 = all(s < 500 for s in race_codes)
    total_race = reports(sn="MC-SN-RACE").get("total")
    bug = None
    if not no500:
        bug = mkbug("并发首次上行同一报告号偶发 500（幂等检查在写事务外）",
                    "ingest_run 先在事务外 SELECT reports 判重，两个并发请求都查到不存在，各自 save_report 后 INSERT；"
                    "第二个撞 reports.report_no PRIMARY KEY / run_id UNIQUE → sqlite3.IntegrityError 未捕获 → 500。",
                    "src/testsystem/hub/ingest.py:237-243,297-323",
                    "两终端用 Barrier 同时 POST /api/v1/ingest/run 同一新 report_no=MC-RPT-RACE/run_id=mc-race-run",
                    "中", "把判重放进 BEGIN IMMEDIATE 事务，或捕获 IntegrityError 后重读返回 duplicate，避免并发重试冒 500。")
    chk("并发同号无 500", no500, "均 <500", f"{race_codes}", bug=bug, severity="中" if not no500 else "")
    chk("并发同号最终仅 1 份（不重复）", total_race == 1, "1", f"{total_race}")
    if total_race == 1 and no500:
        LIVE[race_no] = "MC-P1"; RUNS.add("mc-race-run")
    elif total_race == 1:
        LIVE[race_no] = "MC-P1"; RUNS.add("mc-race-run")

    grp("老化批次 seq 乱序：先 seq2 后 seq1，旧快照被丢弃")
    ag = {"station": "MC-P1", "batch_id": "mc-ag-1", "seq": 2,
          "job": {"id": "mc-ag-job", "name": "老化", "status": "RUNNING"},
          "channels": [{"channel_no": 1, "sn": "MC-SN-AG", "status": "RUNNING", "cycle_count": 2}], "cycles": []}
    st("seq2 RUNNING → dropped0", v1("POST", "/api/v1/ingest/aging", TOK["P1"], ag), 200, cond=lambda x: x.get("dropped") == 0)
    stale = json.loads(json.dumps(ag)); stale["seq"] = 1; stale["channels"][0]["status"] = "IDLE"; stale["channels"][0]["cycle_count"] = 1; stale["batch_id"] = "mc-ag-0"
    st("seq1 IDLE（旧）→ dropped>=1", v1("POST", "/api/v1/ingest/aging", TOK["P1"], stale), 200, cond=lambda x: x.get("dropped", 0) >= 1)
    _, b, _ = hub_admin.get("/api/hub/sn/MC-SN-AG")
    site = (b.get("sites") or [{}])[0]
    units = site.get("aging", {}).get("units", [])
    chk("通道快照未回退（cycle_count 仍为 2）", any(u.get("cycle_count") == 2 for u in units), "cycle_count=2", f"{[(u.get('status'), u.get('cycle_count')) for u in units]}")

    grp("烧录台任务 seq 乱序：先 seq5 DONE 后 seq4 RUNNING，状态不回退")
    fj = {"station": "MC-P1", "batch_id": "mc-fj-5", "seq": 5, "records": [],
          "job": {"id": 901, "status": "DONE", "progress": 100, "sn": "MC-SN-FL"}}
    st("seq5 DONE", v1("POST", "/api/v1/ingest/flash", TOK["P1"], fj), 200)
    fj2 = json.loads(json.dumps(fj)); fj2["seq"] = 4; fj2["job"]["status"] = "RUNNING"; fj2["batch_id"] = "mc-fj-4"
    st("seq4 RUNNING（旧）", v1("POST", "/api/v1/ingest/flash", TOK["P1"], fj2), 200)
    _, b, _ = hub_admin.get("/api/hub/sn/MC-SN-FL")
    site = (b.get("sites") or [{}])[0]
    jobs = site.get("flash", {}).get("jobs", [])
    chk("烧录台状态仍 DONE（未回退）", any(j.get("status") == "DONE" for j in jobs) and not any(j.get("status") == "RUNNING" for j in jobs),
        "DONE", f"{[j.get('status') for j in jobs]}")

    grp("scan/audit 同 local_id 跨工站不合并（批次键 = 设备前缀 + batch_id）")
    global AUDIT_N
    t = now_iso()
    for key, station in (("P1", "MC-P1"), ("P2", "MC-P2"), ("P3", "MC-P3")):
        v1("POST", "/api/v1/ingest/scan", TOK[key], {"station": station, "batch_id": "mc-dup-batch",
           "events": [{"id": n, "sn": "MC-SN-SC", "product_model": "MC-PROD-A", "can_start": True, "created_at": t} for n in range(1, 6)]})
        s, b, _ = v1("POST", "/api/v1/ingest/audit", TOK[key], {"station": station, "batch_id": "mc-dup-batch",
           "records": [{"id": n, "username": f"mc_aud_{station}", "role": "operator", "action": "login", "success": True, "created_at": t} for n in range(1, 6)]})
        AUDIT_N += 5
    _, b, _ = hub_admin.get("/api/hub/sn/MC-SN-SC")
    site = (b.get("sites") or [{}])[0]
    chk("三工站扫码各 5 条共 15（未合并）", site.get("summary", {}).get("scans") == 15, "15", f"{site.get('summary', {}).get('scans')}")
    _, bb, _ = hub_admin.get("/api/hub/batches?limit=200")
    # 批次表的 batch_id 存成「<设备 device_id>:<终端 batch_id>」、主键 (工站, batch_id)：同一 batch_id 来自
    # 不同终端时各记一行（同一终端的 scan/audit 共用这一行，先到的 kind 记在行上）
    duprows = [r for r in bb if str(r.get("batch_id", "")).endswith(":mc-dup-batch")]
    dup_stations = {r.get("station_code") for r in duprows}
    dup_keys = {r.get("batch_id") for r in duprows}
    chk("同 batch_id 三工站各一行（设备前缀，未合并）",
        len(duprows) == 3 and dup_stations == {"MC-P1", "MC-P2", "MC-P3"} and len(dup_keys) == 3, "3 行 / 3 工站 / 3 个不同键",
        f"{len(duprows)} 行 / {sorted(dup_stations)} / {len(dup_keys)} 个键")

    grp("真实终端 t1 跑仿真测试 → 报告按 MC-E1 自动上行")
    _, sb, _ = tadmin[1].get("/api/scripts")
    scripts = sb.get("items", sb) if isinstance(sb, dict) else sb
    flow = next((s for s in scripts if s.get("uid") == "MC-FLOW-1"), None)
    if flow:
        sn = unique_sn("MCE")
        sid = flow.get("id")
        s, b, _ = tadmin[1].post("/api/test-runs/scan", {"sn": sn, "script_id": sid, "station": "MC-E1"})
        st("t1 扫码预检放行", (s, b, _), 200, cond=lambda x: x.get("can_start") is True)
        s, b, _ = tadmin[1].post("/api/test-runs", {"sn": sn, "script_id": sid, "station": "MC-E1"})
        if s == 201 and b.get("id"):
            state = tadmin[1].wait_run(b["id"], timeout=60)
            chk("t1 仿真测试 PASS", state.get("status") == "PASS", "PASS", f"{state.get('status')}")
            got = poll(lambda: station_total("MC-E1") >= 1, 50)
            chk("报告自动上行到 Hub(MC-E1)", bool(got), ">=1", f"{station_total('MC-E1')}")
            if got:
                item = reports(station="MC-E1", limit=200).get("items", [])[0]
                LIVE[item["report_no"]] = "MC-E1"; RUNS.add(item["run_id"])
        else:
            chk("t1 启动测试 → 201", False, "201", f"HTTP {s}")
    else:
        chk("t1 本地有 MC-FLOW-1", False, "存在流程", "未同步到")


def phase_disable():
    grp("Hub 停用 T2 → ingest/handshake 401，历史数据保留；同工站另一台不受影响")
    before = station_total("MC-P2")
    st("MC-P2 下有两台：不指定设备 → 409", hub_admin.put("/api/hub/devices/MC-P2/enabled", {"enabled": False}), 409)
    st(f"停用 MC-P2 的 {DEV['P2']}", hub_admin.put(f"/api/hub/devices/MC-P2/enabled?device_id={DEV['P2']}", {"enabled": False}), 200,
       cond=lambda x: x.get("device_id") == DEV["P2"] and x.get("enabled") is False)
    st("停用后 ingest → 401", v1("POST", "/api/v1/ingest/scan", TOK["P2"], {"station": "MC-P2", "events": []}), 401)
    st("停用后 handshake → 401", v1("POST", "/api/v1/handshake", TOK["P2"], {"device_id": DEV["P2"]}), 401)
    st("同工站另一台 ingest 仍 200", v1("POST", "/api/v1/ingest/scan", SIDE["P2"], {"station": "MC-P2", "events": []}), 200)
    chk("停用后历史报告保留", station_total("MC-P2") == before, f"{before}", f"{station_total('MC-P2')}")

    grp("被停用的那台自助接入 403；启用后 ingest 恢复")
    st("停用终端接入 → 403", hub_admin.post("/api/v1/enroll", {"code": GCODE, "station_code": "MC-P2", "device_id": DEV["P2"]}), 403)
    st(f"启用 MC-P2 的 {DEV['P2']}", hub_admin.put(f"/api/hub/devices/MC-P2/enabled?device_id={DEV['P2']}", {"enabled": True}), 200,
       cond=lambda x: x.get("device_id") == DEV["P2"] and x.get("enabled") is True)
    st("启用后 ingest 恢复", v1("POST", "/api/v1/ingest/scan", TOK["P2"], {"station": "MC-P2", "events": []}), 200)

    grp("接入方式切 off：新注册 403，已接入终端不受影响")
    st("关闭自助接入", hub_admin.delete("/api/hub/enrollment"), 200, cond=lambda x: x.get("mode") == "off")
    st("off 后新注册 → 403", hub_admin.post("/api/v1/enroll", {"code": GCODE, "station_code": "MC-NEW", "device_id": "mcnew001"}), 403)
    st("已接入 T3 ingest 不受影响", v1("POST", "/api/v1/ingest/scan", TOK["P3"], {"station": "MC-P3", "events": []}), 200)
    tadmin[1].post("/api/hub/sync-now")
    chk("已接入真实终端 t1 同步仍正常", tstatus(1).get("last_error", "x") in ("", None), "无错误", f"{tstatus(1).get('last_error')}")


def phase_consistency():
    grp("总览报告数与账本精确一致")
    _, b, _ = hub_admin.get("/api/hub/overview")
    chk("overview.reports.count == 有效报告账本", b.get("reports", {}).get("count") == len(LIVE), f"{len(LIVE)}", f"{b.get('reports', {}).get('count')}")

    grp("总览运行数/审计数与账本一致")
    chk("overview.runs == 运行账本", b.get("runs") == len(RUNS), f"{len(RUNS)}", f"{b.get('runs')}")
    chk("overview.audit_logs >= 协议上行审计数", b.get("audit_logs", 0) >= AUDIT_N, f">={AUDIT_N}", f"{b.get('audit_logs')}")

    grp("各工站报告数与账本精确一致")
    ledger_by_station = {}
    for no, s in LIVE.items():
        ledger_by_station[s] = ledger_by_station.get(s, 0) + 1
    for s in ("MC-P1", "MC-P2", "MC-P3", "MC-E1"):
        want = ledger_by_station.get(s, 0)
        chk(f"{s} 报告数一致", station_total(s) == want, f"{want}", f"{station_total(s)}")

    grp("设备总数 12、主数据产品/流程/工站计数一致")
    _, d, _ = hub_admin.get("/api/hub/devices")
    chk("设备总数 12", len(d) == 12, "12", f"{len(d)}")
    m = hub_master()
    chk("产品 3（A/B/CPX，FORK2 仅终端本地）", len(m.get("products", [])) == 3, "3", f"{len(m.get('products', []))}")
    chk("流程 1", len(m.get("flows", [])) == 1, "1", f"{len(m.get('flows', []))}")
    chk("工站 9", len(m.get("stations", [])) == 9, "9", f"{len(m.get('stations', []))}")

    grp("批次多类覆盖与 limit 边界")
    _, bb, _ = hub_admin.get("/api/hub/batches?limit=200")
    kinds = {r.get("kind") for r in bb}
    chk("批次含 run/scan/audit/aging/flash", {"run", "scan", "audit", "aging", "flash"} <= kinds, "5 类", f"{sorted(kinds)}")
    st("batches limit=0 → 422", hub_admin.get("/api/hub/batches?limit=0"), 422, boundary=True)
    st("batches limit=201 → 422", hub_admin.get("/api/hub/batches?limit=201"), 422, boundary=True)

    grp("SN-X 最终追溯一致（purge 后剩 1 份有效，谱系仍绑 A）")
    _, b, _ = hub_admin.get(f"/api/hub/sn/{SN_X}")
    site = (b.get("sites") or [{}])[0]
    chk("SN-X 有效报告=1（SN1 已 purge）", site.get("summary", {}).get("tests") == 1, "1", f"{site.get('summary', {}).get('tests')}")
    chk("谱系仍绑产品A", site.get("product_model") == "MC-PROD-A", "MC-PROD-A", f"{site.get('product_model')}")

    grp("报告/追溯查询边界：limit 0、空 SN、未知 SN")
    st("reports limit=0 → 422", hub_admin.get("/api/hub/reports?limit=0"), 422, boundary=True)
    st("空 SN 追溯 → 422", hub_admin.get("/api/hub/sn/%20"), 422, boundary=True)
    st("未知 SN 追溯 → 404", hub_admin.get("/api/hub/sn/MC-NO-SUCH-SN"), 404)

    grp("上行工站不在主数据 → 409 station_missing；老化缺 id/seq 非整 422")
    st("未知工站上行 → 409", v1("POST", "/api/v1/ingest/run", TOK["P1"],
       bundle("mc-stmiss", "s", "MC-RPT-STMISS", "MC-NOPE", "MC-PROD-A", DEV["P1"])), 409,
       cond=lambda x: (x.get("detail") or x).get("code") == "station_missing")
    st("老化缺任务 id → 422", v1("POST", "/api/v1/ingest/aging", TOK["P1"], {"station": "MC-P1", "channels": [{"channel_no": 1}]}), 422)
    st("老化 seq 非整 → 422", v1("POST", "/api/v1/ingest/aging", TOK["P1"],
       {"station": "MC-P1", "seq": "abc", "job": {"id": "mc-ag-x"}}), 422, boundary=True)
    st("scan events 非数组 → 422", v1("POST", "/api/v1/ingest/scan", TOK["P1"], {"station": "MC-P1", "events": 5}), 422, boundary=True)

    grp("三终端并发心跳 → 实时看板在线，汇总一致")
    for key, station in (("P1", "MC-P1"), ("P2", "MC-P2"), ("P3", "MC-P3")):
        v1("POST", "/api/v1/status", TOK[key], {"device_id": DEV[key], "master_cursor": 0, "queue": 0})
    _, b, _ = hub_admin.get("/api/hub/live")
    terms = b.get("terminals", [])
    online = {t.get("station_code") for t in terms if t.get("online")}
    chk("三协议终端在线", {"MC-P1", "MC-P2", "MC-P3"} <= online, "三工站在线", f"{sorted(online)}")
    chk("live 汇总 total == terminals 数", b.get("summary", {}).get("total") == len(terms), f"{len(terms)}", f"{b.get('summary', {}).get('total')}")


def main():
    t0 = time.monotonic()
    try:
        phase0()
        phase_enroll()
        phase_master()
        phase_sn()
        phase_imm()
        phase_owner()
        phase_conc()
        phase_disable()
        phase_consistency()
        flush_grp()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        flush_grp()
        chk("驱动脚本异常中断", False, "全部用例执行完成", f"{type(exc).__name__}: {exc}")
    finally:
        for env in (t1, t2, t3, hub):
            try:
                env.stop()
            except Exception:
                pass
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