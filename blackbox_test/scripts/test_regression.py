# -*- coding: utf-8 -*-
"""regression 黑盒测试（第三轮回归专项）：逐条复测 BUG-01~21 的原始触发场景 + 0.11.0 烧录记录删除 + 0.10.0 契约抽查。

环境：1 终端 rg_t1(8861) + 1 Hub rg_hub(8862)，空库独立数据目录。
判定以现行 v0.11.0 文档契约为准（docs/API.md 第 23/24 节、docs/CHANGELOG.md 0.10.0/0.11.0）。
禁止 pytest；不修改项目源码；结果写 results/cases_regression.jsonl、hits_regression.jsonl。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_regression.py
"""
from __future__ import annotations

import copy
import io
import json
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))
from bb_common import (  # noqa: E402
    ENVS_DIR, HUB_ROUTES, RESULTS_DIR, Client, Env, Recorder, unique_sn,
)
from sandbox import FAILING_FLOW, SIMULATOR_FLOW  # noqa: E402

MODULE = "regression"
rec = Recorder(MODULE)
_seq = 0


def cid() -> str:
    global _seq
    _seq += 1
    return f"RG-{_seq:03d}"


def check(title, cond, expected, actual, *, boundary=False, bug=None, severity=""):
    return rec.check(cid(), title, bool(cond), expected, str(actual), boundary=boundary, bug=bug, severity=severity)


def detail_text(body):
    if isinstance(body, dict):
        d = body.get("detail", body)
        return d if isinstance(d, str) else json.dumps(d, ensure_ascii=False)
    return str(body)


def st(title, resp, want, *, contains=None, boundary=False, cond=None, bug=None, severity=""):
    status, body = resp[0], resp[1]
    text = detail_text(body)
    ok = status == want and (contains is None or contains in text) and (cond is None or bool(cond(body)))
    exp = f"HTTP {want}" + (f" 且含「{contains}」" if contains else "")
    act = f"HTTP {status}: {text[:220]}"
    return check(title, ok, exp, act, boundary=boundary, bug=bug, severity=severity)


def poll(fn, timeout=40.0, interval=0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


def now_iso():
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def mkbug(summary, root_cause, location, reproduce, severity, suggestion, related_bug=""):
    return {"summary": summary, "root_cause": root_cause, "location": location, "reproduce": reproduce,
            "severity": severity, "suggestion": suggestion, "related_bug": related_bug}


def raw_get(client, path):
    """取原始字节（二进制下载用；Client.request 会把 body 按 utf-8 解码弄坏 xlsx）。"""
    req = urllib.request.Request(client.base_url + path, method="GET")
    with client._opener.open(req, timeout=60) as resp:
        status, data = resp.status, resp.read()
    from bb_common import _append_jsonl
    hit = client.routes.normalize("GET", path)
    _append_jsonl(RESULTS_DIR / f"hits_{MODULE}.jsonl",
                  {"method": "GET", "path": path.split("?")[0], "hit": hit, "status": status,
                   "table": getattr(client.routes, "table", "main")})
    return status, data


# ---------------------------------------------------------------- 环境
for name in ("rg_t1", "rg_hub"):
    shutil.rmtree(ENVS_DIR / name, ignore_errors=True)
for f in (RESULTS_DIR / f"cases_{MODULE}.jsonl", RESULTS_DIR / f"hits_{MODULE}.jsonl"):
    f.unlink(missing_ok=True)

term = Env("rg_t1", 8861, 8795, 8796)
hub = Env("rg_hub", 8862, 8797, 8798, role="hub")
HUB_URL = hub.base_url

tadmin = Client(term.base_url, MODULE)                      # 终端管理员（MAIN_ROUTES）
hub_admin = Client(hub.base_url, MODULE, routes=HUB_ROUTES)  # Hub 管理员
hub_viewer = Client(hub.base_url, MODULE, routes=HUB_ROUTES)  # Hub 工程师（非管理员）
t_nofeat = Client(term.base_url, MODULE)                    # 终端无功能账号
TOK = {}   # P1/P2 协议终端 token
DEV = {"P1": "rgp1dev01", "P2": "rgp2dev01"}


def v1(method, path, token=None, payload=None, **kw):
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return hub_admin.request(method, path, payload, headers=headers, **kw)


def fresh_v1():
    c = Client(hub.base_url, MODULE, routes=HUB_ROUTES)

    def call(method, path, token, payload):
        return c.request(method, path, payload, headers={"Authorization": f"Bearer {token}"})
    return call


def bundle(run_id, sn, report_no, station, dev_id, *, marker=None, status="PASS", product="RG-PROD"):
    t = now_iso()
    run = {"id": run_id, "station": station, "sn": sn, "product_model": product,
           "flow_uid": "rg-flow-x", "flow_version": 1, "status": status, "debug": False,
           "started_at": t, "finished_at": t, "duration_ms": 1000, "operator": "bb"}
    rj = {"sn": sn, "product_model": product, "status": status,
          "items": [{"item_id": "i1", "status": status}]}
    if marker is not None:
        rj["marker"] = marker
    return {"device": {"device_id": dev_id, "station": station}, "run": run,
            "items": [{"item_id": "i1", "item_name": "电压", "sequence": 1, "status": status, "duration_ms": 10}],
            "controls": [], "flash_records": [], "batch_id": f"rg-b-{run_id}",
            "report": {"report_no": report_no, "status": status,
                       "summary": {"total": 1, "passed": 1, "failed": 0}, "report_json": rj}}


def hub_reports(**qs):
    q = "&".join(f"{k}={v}" for k, v in qs.items())
    _, b, _ = hub_admin.get("/api/reports" + (f"?{q}" if q else "?limit=200"))
    return b if isinstance(b, dict) else {}


def flow_def(name, base=None):
    d = copy.deepcopy(base or SIMULATOR_FLOW)
    d["name"] = name
    d["product_model"] = "RG-PROD"
    return d


def mkscript(defn):
    s, b, _ = tadmin.post("/api/scripts", {"definition": defn})
    assert s == 201, f"建流程失败 {s}: {detail_text(b)[:300]}"
    return b["id"]


def run_test(script_id, sn, station="RG-T1", timeout=60):
    s, b, _ = tadmin.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id, "station": station})
    assert s == 200 and b.get("can_start"), f"扫码被拦 {s}: {detail_text(b)[:200]}"
    s, b, _ = tadmin.post("/api/test-runs", {"sn": sn, "script_id": script_id, "station": station})
    assert s == 201, f"启动测试失败 {s}: {detail_text(b)[:200]}"
    return tadmin.wait_run(b["id"], timeout=timeout)


def aging_cfg(**kw):
    base = {"scan_mode": False, "interval_s": 1, "duration_minutes": 0, "max_cycles": 2,
            "fail_policy": "stop", "fail_limit": 0, "metrics": ["voltage", "temp"],
            "stop_conditions": {"mode": "any", "cycles": 1, "rules": []}}
    base.update(kw)
    return base


def wait_channel(job_id, no, statuses, timeout=60):
    def probe():
        s, job, _ = tadmin.get(f"/api/aging/jobs/{job_id}")
        if s == 200:
            ch = next((x for x in job.get("channels", []) if x["channel_no"] == no), None)
            if ch and ch["status"] in statuses:
                return ch
        return None
    return poll(probe, timeout, 0.5)


# ================================================================ 阶段
def setup():
    term.start(); hub.start()
    assert tadmin.login("admin", "admin123")[0] == 200, "终端 admin 登录失败"
    assert hub_admin.login("admin", "admin123")[0] == 200, "Hub admin 登录失败"
    # Hub 开放接入 + 协议终端 P1/P2
    s, b, _ = hub_admin.put("/api/hub/enrollment", {"mode": "open"})
    assert s == 200 and b.get("mode") == "open", f"开放接入失败 {b}"
    for key, station in (("P1", "RG-P1"), ("P2", "RG-P2")):
        s, b, _ = hub_admin.post("/api/v1/enroll", {"station_code": station, "device_id": DEV[key]})
        assert s == 200 and b.get("token"), f"{key} 接入失败 {s}: {b}"
        TOK[key] = b["token"]
        s, b, _ = v1("POST", "/api/v1/handshake", TOK[key], {"device_id": DEV[key], "station_code": station})
        assert s == 200, f"{key} 握手失败 {s}: {b}"
    # Hub 主数据：产品 + 工站（ingest 需要 station 存在，否则 409 station_missing）
    assert hub_admin.post("/api/mes/products", {"code": "RG-PROD", "name": "回归产品"})[0] == 201
    for code in ("RG-P1", "RG-P2", "RG-T1"):
        assert hub_admin.post("/api/mes/stations", {"code": code, "name": code})[0] == 201, f"工站 {code} 创建失败"
    # 真实终端接入 Hub（open 自助接入）并拉到主数据
    s, b, _ = tadmin.put("/api/hub/config", {"enabled": True, "url": HUB_URL, "station_code": "RG-T1",
                                             "discovery": False, "interval_seconds": 5, "timeout_seconds": 10})
    assert s == 200, f"终端同步配置失败 {b}"
    s, b, _ = tadmin.post("/api/hub/test")
    assert s == 200 and b.get("station_code") == "RG-T1", f"终端接入失败 {s}: {b}"
    tadmin.post("/api/hub/sync-now")

    def has_prod():
        _, b, _ = tadmin.get("/api/mes/products")
        return any(p.get("code") == "RG-PROD" for p in b.get("items", []))
    assert poll(has_prod, 40), "终端未拉到 Hub 产品 RG-PROD"
    # 终端工位与 Hub 工站一致
    assert tadmin.put("/api/settings", {"station_id": "RG-T1"})[0] == 200
    # Hub 非管理员账号（回收站下载权限对照）
    s, b, _ = hub_admin.post("/api/auth/users", {"username": "rg_viewer", "display_name": "查看员",
                                                "role": "engineer", "password": "RgView123!"})
    assert s == 201, f"建 Hub 查看员失败 {b}"
    assert hub_viewer.login("rg_viewer", "RgView123!")[0] == 200
    # 终端无功能账号（烧录记录删除权限边界）
    s, b, _ = tadmin.post("/api/auth/users", {"username": "rg_nofeat", "display_name": "无功能",
                                              "role": "engineer", "password": "RgNoft123!", "features": []})
    assert s == 201, f"建无功能账号失败 {b}"
    assert t_nofeat.login("rg_nofeat", "RgNoft123!")[0] == 200


def phase_ingest_types():
    """BUG-01~07：ingest 类型校验（原 500 → 现 422 带字段名）+ 边界补充。"""
    base = bundle("rg-type-ok", "RG-SN-TYPE", "RG-RPT-TYPE", "RG-P1", DEV["P1"])

    def mut(**kw):
        p = copy.deepcopy(base)
        p["run"]["id"] = f"rg-type-{uuid_hex()}"
        p["report"]["report_no"] = f"RG-RPT-T-{uuid_hex()}"
        for k, v in kw.items():
            p["run"][k] = v
        return p

    import uuid as _uuid
    def uuid_hex():
        return _uuid.uuid4().hex[:8]

    st("BUG-01 run.flow_version='abc' → 422 带字段名", v1("POST", "/api/v1/ingest/run", TOK["P1"], mut(flow_version="abc")),
       422, contains="run.flow_version", boundary=True)
    st("BUG-02 scan events=5 → 422 带字段名", v1("POST", "/api/v1/ingest/scan", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-s1", "events": 5}), 422, contains="events", boundary=True)
    st("BUG-03 scan events[0].id='abc' → 422 带字段名", v1("POST", "/api/v1/ingest/scan", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-s2", "events": [{"id": "abc", "sn": "RG-SN-X", "can_start": True, "created_at": now_iso()}]}),
       422, contains="events[].id", boundary=True)
    st("BUG-04 audit records=5 → 422 带字段名", v1("POST", "/api/v1/ingest/audit", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-a1", "records": 5}), 422, contains="records", boundary=True)
    st("BUG-05 flash records=5 → 422 带字段名", v1("POST", "/api/v1/ingest/flash", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-f1", "records": 5}), 422, contains="records", boundary=True)
    st("BUG-06 flash job.id='abc' → 422 带字段名", v1("POST", "/api/v1/ingest/flash", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-f2", "job": {"id": "abc", "status": "DONE"}}), 422, contains="job.id", boundary=True)
    st("BUG-07 aging channels[0].channel_no='abc' → 422 带字段名", v1("POST", "/api/v1/ingest/aging", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-g1", "job": {"id": "rg-ag-x"},
        "channels": [{"channel_no": "abc", "status": "IDLE"}]}), 422, contains="channels[].channel_no", boundary=True)
    st("补充 scan events=[1] 混非对象元素 → 422 对象数组", v1("POST", "/api/v1/ingest/scan", TOK["P1"],
       {"station": "RG-P1", "batch_id": "rg-s3", "events": [1]}), 422, contains="events", boundary=True)
    st("补充 run.flow_version=true（布尔）→ 422", v1("POST", "/api/v1/ingest/run", TOK["P1"], mut(flow_version=True)),
       422, contains="run.flow_version", boundary=True)
    st("补充 run.flow_version='1.5'（浮点字符串）→ 422", v1("POST", "/api/v1/ingest/run", TOK["P1"], mut(flow_version="1.5")),
       422, contains="run.flow_version", boundary=True)
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P1"], mut(flow_version="7"))
    check("补充 run.flow_version='7'（数字字符串）→ 不冒 500（按数字接收）", s < 500 and (s == 200 and b.get("ok")),
          "200 ok（int('7') 安全转换）", f"HTTP {s}: {detail_text(b)[:150]}", boundary=True)
    # API.md 13.2 文档口径 flash 载荷含 jobs?: [烧录台任务]；实现只读 job 单对象
    s, b, _ = v1("POST", "/api/v1/ingest/flash", TOK["P1"],
                 {"station": "RG-P1", "batch_id": "rg-f3", "jobs": [{"id": "abc", "status": "DONE"}]})
    ok = s == 422 or (s == 200 and isinstance(b, dict) and b.get("count", 0) >= 1)
    bug = None if ok else mkbug(
        "API.md 文档化的 flash 上行 jobs 数组字段被静默忽略（非法 id 也回 200，数据丢弃）",
        "ingest_flash 只读 payload['job']（单对象）并校验其类型；API.md 13.2 写的是 jobs?: [烧录台任务]。"
        "按文档发 jobs=[{'id':'abc'}] 时字段被完全忽略，返回 200 {ok,count:0}，既不做类型校验也不落库——"
        "第三方按文档对接会静默丢数据；BUG-06 的整改只覆盖了 job 单对象路径。",
        "src/testsystem/hub/ingest.py:491-497（ingest_flash）；docs/API.md:396",
        "POST /api/v1/ingest/flash {station:'RG-P1', jobs:[{id:'abc',status:'DONE'}]} → 200 {ok,count:0}",
        "轻微", "按文档支持 jobs 数组并逐元素校验（非法 422 带字段名）；或修订 API.md 为 job 单对象并对未知批量字段给出明确拒绝。",
        related_bug="BUG-06")
    check("BUG-06 关联 文档字段 jobs=[{id:'abc'}] → 422 或被处理（不得静默丢弃）", ok,
          "422 带字段名，或 200 且 count>=1", f"HTTP {s}: {detail_text(b)[:150]}", boundary=True, bug=bug, severity="轻微")


def phase_conflicts():
    """BUG-19/20/21：run_id 冲突新契约（409 code）与并发首传竞态。"""
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P1"], bundle("rg-shared-run", "RG-SN-SH1", "RG-RPT-SH1", "RG-P1", DEV["P1"]))
    assert s == 200 and b.get("ok"), f"首份上行失败 {s}: {b}"
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P2"], bundle("rg-shared-run", "RG-SN-SH2", "RG-RPT-SH2", "RG-P2", DEV["P2"]))
    st("BUG-19 跨工站同 run_id 不同报告号 → 409 run_station_conflict", (s, b, _), 409,
       cond=lambda x: (x.get("detail") or x).get("code") == "run_station_conflict", boundary=True)
    n1 = hub_reports(sn="RG-SN-SH1").get("total")
    item = (hub_reports(sn="RG-SN-SH1").get("items") or [{}])[0]
    n2 = hub_reports(sn="RG-SN-SH2").get("total")
    check("BUG-19 第一份数据完好（SH1 一份、工站 RG-P1；SH2 未留档）",
          n1 == 1 and item.get("station") == "RG-P1" and n2 == 0,
          "SH1=1/RG-P1，SH2=0", f"SH1={n1}/{item.get('station')}，SH2={n2}")
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P1"], bundle("rg-shared-run", "RG-SN-SH3", "RG-RPT-SH3", "RG-P1", DEV["P1"]))
    ok = s == 409 and (b.get("detail") or b).get("code") == "run_report_conflict" and hub_reports(sn="RG-SN-SH1").get("total") == 1
    check("BUG-20 同工站同 run_id 不同报告号 → 409 run_report_conflict，原报告不动", ok,
          "409 run_report_conflict 且 SH1 仍 1 份", f"HTTP {s}: {detail_text(b)[:180]}，SH1={hub_reports(sn='RG-SN-SH1').get('total')}",
          boundary=True)

    # BUG-21 并发首传同一新报告号同内容
    barrier = threading.Barrier(2)
    res = []
    lock = threading.Lock()

    def racer(key, marker):
        call = fresh_v1()
        barrier.wait()
        s, b, _ = call("POST", "/api/v1/ingest/run", TOK[key],
                       bundle("rg-race-run", "RG-SN-RACE", "RG-RPT-RACE", "RG-P1", DEV[key], marker=marker))
        with lock:
            res.append((s, b.get("duplicate") if isinstance(b, dict) else None))

    ths = [threading.Thread(target=racer, args=("P1", None)), threading.Thread(target=racer, args=("P2", None))]
    [t.start() for t in ths]; [t.join(30) for t in ths]
    codes = sorted(s for s, _ in res)
    dups = sum(1 for _, d in res if d)
    total = hub_reports(sn="RG-SN-RACE").get("total")
    check("BUG-21 并发首传同号同内容 → 全 <500、一成一 duplicate、库里精确 1 份",
          len(res) == 2 and all(s < 500 for s, _ in res) and codes == [200, 200] and dups == 1 and total == 1,
          "[200,200] 且 1 duplicate 且 total=1", f"codes={codes} dup={dups} total={total}", boundary=True)

    # 并发同号不同内容 → 一成一 409
    barrier2 = threading.Barrier(2)
    res2 = []

    def racer2(key, marker):
        call = fresh_v1()
        barrier2.wait()
        s, b, _ = call("POST", "/api/v1/ingest/run", TOK[key],
                       bundle(f"rg-race2-{key}", "RG-SN-RACE2", "RG-RPT-RACE2", "RG-P1", DEV[key], marker=marker))
        with lock:
            res2.append((s, marker))

    ths = [threading.Thread(target=racer2, args=("P1", "甲")), threading.Thread(target=racer2, args=("P2", "乙"))]
    [t.start() for t in ths]; [t.join(30) for t in ths]
    codes2 = sorted(s for s, _ in res2)
    total2 = hub_reports(sn="RG-SN-RACE2").get("total")
    check("BUG-21 并发同号不同内容 → 一成一 409、库里 1 份",
          codes2 == [200, 409] and total2 == 1, "[200,409] 且 total=1", f"codes={codes2} total={total2}", boundary=True)


def phase_hub_repairs_uplink():
    """BUG-17 维修故障码字典校验；BUG-18 忽略不存在上报失败 404。"""
    s, b, _ = hub_admin.put("/api/repair-codes", {"items": [{"code": "RG_D01", "name": "虚焊", "category": "焊接"}]})
    assert s == 200, f"故障码字典保存失败 {b}"
    st("BUG-17 defect_code='不存在的故障码!!' → 422", hub_admin.post("/api/repairs",
       {"sn": "RG-SN-RP1", "defect_code": "不存在的故障码!!"}), 422, contains="字典", boundary=True)
    s1, b1, _ = hub_admin.post("/api/repairs", {"sn": "RG-SN-RP2", "defect_code": "RG_D01"})
    s2, b2, _ = hub_admin.post("/api/repairs", {"sn": "RG-SN-RP3"})
    rid = b1.get("id") if isinstance(b1, dict) else None
    check("BUG-17 字典内故障码与留空仍放行（201）", s1 == 201 and s2 == 201,
          "两个 201", f"字典内={s1}，留空={s2}")
    if rid:
        st("BUG-17 修改时字典外故障码同样 422", hub_admin.put(f"/api/repairs/{rid}", {"defect_code": "BAD!!"}),
           422, boundary=True)
    else:
        check("BUG-17 修改时字典外故障码同样 422", False, "有维修记录 id", "登记未返回 id")
    st("BUG-18 DELETE /api/hub/uplink/errors/999999 → 404", hub_admin.delete("/api/hub/uplink/errors/999999"),
       404, boundary=True)


def phase_settings_firmware():
    """BUG-09 设置纯空白；BUG-10/11 固件文件名边界。"""
    st("BUG-09 station_id='   ' → 422", tadmin.put("/api/settings", {"station_id": "   "}), 422, boundary=True)
    st("BUG-09 sn_pattern='  ' → 422", tadmin.put("/api/settings", {"sn_pattern": "  "}), 422, boundary=True)
    st("BUG-09 默认操作员纯空白 → 422", tadmin.put("/api/settings", {"operator": " \t "}), 422, boundary=True)
    s, b, _ = tadmin.put("/api/settings", {"station_id": "RG-T1", "operator": "rgop", "sn_pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$"})
    check("BUG-09 正常值仍 200 且生效", s == 200 and b.get("station_id") == "RG-T1" and b.get("operator") == "rgop",
          "200 station_id=RG-T1 operator=rgop", f"HTTP {s}: {detail_text(b)[:150]}")
    _, cur, _ = tadmin.get("/api/settings")
    check("BUG-09 空白拒收后原设置未被清空", cur.get("sn_pattern") and cur.get("station_id") == "RG-T1",
          "sn_pattern 非空", f"sn_pattern={cur.get('sn_pattern')!r}")

    def upload(name, content=b"RGFW-BYTES-0001"):
        q = urllib.parse.urlencode({"name": name, "version": "1.0.0"})
        return tadmin.request("POST", "/api/firmware/upload?" + q, raw_body=content,
                              content_type="application/octet-stream")

    s, b, _ = upload("L" * 247 + ".bin")  # 251 字符
    check("BUG-10 251 字符文件名 → 不再 500（422 可读或 201）", s in (201, 422),
          "201 或 422 可读错误", f"HTTP {s}: {detail_text(b)[:180]}", boundary=True)
    s, b, _ = upload("L" * 251 + ".bin")  # 255 字符上限
    check("BUG-10 255 字符边界 → 不再 500（422 可读或 201）", s in (201, 422),
          "201 或 422 可读错误", f"HTTP {s}: {detail_text(b)[:180]}", boundary=True)
    st("BUG-11 冒号名 bb:bad.bin → 422", upload("bb:bad.bin"), 422, boundary=True)
    bad_chars = ["bb<a.bin", "bb>a.bin", 'bb"a.bin', "bb|a.bin", "bb?a.bin", "bb*a.bin"]
    codes = [upload(n)[0] for n in bad_chars]
    check("BUG-11 非法字符 < > \" | ? * 全部 422", all(c == 422 for c in codes), "6x422", f"{codes}", boundary=True)
    codes = [upload("bbdot.bin.")[0], upload("bbspace.bin ")[0]]
    check("BUG-11 结尾点/空格 → 422", codes == [422, 422], "[422,422]", f"{codes}", boundary=True)
    codes = [upload("CON.bin")[0], upload("NUL.bin")[0], upload("COM1.bin")[0]]
    check("BUG-11 Windows 保留名 CON/NUL/COM1 → 422", codes == [422, 422, 422], "3x422", f"{codes}", boundary=True)
    fw_dir = term.data_dir / "firmware"
    entries = sorted(p.name for p in fw_dir.iterdir()) if fw_dir.exists() else []
    garbage = [n for n in entries if n not in ("firmware.json", "blobs")]
    check("BUG-11 固件仓无垃圾宿主文件（bb 等 0 字节残留）", not garbage and "bb" not in entries,
          "仅 firmware.json/blobs", f"{entries}", boundary=True)
    st("正常固件上传 rg_fw.bin → 201（后续烧录用）", upload("rg_fw.bin"), 201)


def phase_scripts_excel():
    """BUG-12 between 上下限颠倒：编译期与 Excel 导入都拦。"""
    bad = flow_def("RG-颠倒区间")
    bad["steps"][0]["actions"][2]["expected"] = [10, 1]
    s, b, _ = tadmin.post("/api/scripts", {"definition": bad})
    check("BUG-12 between expected=[10,1] 保存 → 422 且提示下限", s == 422 and "下限" in detail_text(b),
          "422 含「下限」", f"HTTP {s}: {detail_text(b)[:220]}", boundary=True)
    good = flow_def("RG-正常区间")
    good["steps"][0]["actions"][2]["expected"] = [1, 10]
    st("BUG-12 正常 [1,10] 仍可保存 → 201", tadmin.post("/api/scripts", {"definition": good}), 201)

    import openpyxl
    s, tpl = raw_get(tadmin, "/api/scripts/import-table/template")
    assert s == 200 and tpl[:2] == b"PK", f"模板下载失败 {s}"

    def fill(expected_text):
        wb = openpyxl.load_workbook(io.BytesIO(tpl))
        ws = wb["测试流程"]
        titles = [c.value for c in ws[1]]
        col_name = titles.index("测试项名称") + 1
        col_exp = titles.index("期望值") + 1
        for row in range(2, ws.max_row + 1):
            if ws.cell(row, col_name).value == "电源电压检查":
                ws.cell(row, col_exp).value = expected_text
        wb["流程信息"]["B2"] = "RG-PROD"
        buf = io.BytesIO(); wb.save(buf)
        return buf.getvalue()

    s, b, _ = tadmin.request("POST", "/api/scripts/import-table", raw_body=fill("13~11"),
                             content_type="application/octet-stream")
    ok = (s == 200 and isinstance(b, dict) and b.get("valid") is False and "下限" in json.dumps(b.get("errors", []), ensure_ascii=False)) or s == 422
    check("BUG-12 Excel 期望 13~11 → 拒绝/valid=false 且提示下限", ok,
          "200 valid=false（errors 含下限）或 422", f"HTTP {s}: {detail_text(b)[:250]}", boundary=True)
    s, b, _ = tadmin.request("POST", "/api/scripts/import-table", raw_body=fill("11~13"),
                             content_type="application/octet-stream")
    check("BUG-12 Excel 正常 11~13 → valid=true", s == 200 and isinstance(b, dict) and b.get("valid") is True,
          "200 valid=true", f"HTTP {s}: {detail_text(b)[:200]}")


def phase_aging():
    """BUG-13 布尔守卫；BUG-16 PASS 轮 steps=null；BUG-08 导出 404。"""
    sim_sid = mkscript(flow_def("RG-老化循环"))
    fail_sid = mkscript(flow_def("RG-老化必失败", FAILING_FLOW))
    st("BUG-13 channels=true → 422（不再 lax 强转 1）", tadmin.post("/api/aging/jobs",
       {"name": "RG-布尔", "script_id": sim_sid, "channels": True, "config": aging_cfg()}), 422, boundary=True)
    st("BUG-13 duration_minutes=true → 422", tadmin.post("/api/aging/jobs",
       {"name": "RG-布尔2", "script_id": sim_sid, "channels": 1, "config": aging_cfg(duration_minutes=True)}), 422, boundary=True)
    st("BUG-13 script_id='1' 文本数字 → 422（严格整数）", tadmin.post("/api/aging/jobs",
       {"name": "RG-文本", "script_id": str(sim_sid), "channels": 1, "config": aging_cfg()}), 422, boundary=True)
    s, j2, _ = tadmin.post("/api/aging/jobs", {"name": "RG-双通道", "script_id": sim_sid, "channels": 2, "config": aging_cfg()})
    check("BUG-13 channels=2 正常建任务", s == 201 and len(j2.get("channels", [])) == 2,
          "201 且 2 通道", f"HTTP {s} channels={len(j2.get('channels', []))}")

    # PASS 轮：跑满 2 轮
    s, jp, _ = tadmin.post("/api/aging/jobs", {"name": "RG-PASS轮", "script_id": sim_sid, "channels": 1,
                                               "config": aging_cfg(max_cycles=2)})
    assert s == 201, f"PASS 任务创建失败 {jp}"
    pass_job = jp["id"]
    assert tadmin.post(f"/api/aging/jobs/{pass_job}/channels/1/start")[0] == 200
    ch = wait_channel(pass_job, 1, {"PASS", "FAIL", "ERROR"}, 60)
    ok_pass = ch is not None and ch["status"] == "PASS"
    steps_null = values_ok = False
    if ok_pass:
        _, cyc, _ = tadmin.get(f"/api/aging/jobs/{pass_job}/channels/1/cycles")
        items = cyc.get("items", [])
        if items:
            _, det, _ = tadmin.get(f"/api/aging/jobs/{pass_job}/cycles/{items[0]['id']}")
            steps_null = det.get("steps") is None
            values_ok = isinstance(det.get("values"), dict) and bool(det.get("values"))
    check("BUG-16 PASS 轮详情 steps=null 且带监控值（新文档契约）", ok_pass and steps_null and values_ok,
          "PASS 且 steps=null、values 非空", f"status={ch['status'] if ch else None} steps_null={steps_null} values_ok={values_ok}")

    # FAIL 轮：明细仍在（防修复过度）
    s, jf, _ = tadmin.post("/api/aging/jobs", {"name": "RG-FAIL轮", "script_id": fail_sid, "channels": 1,
                                               "config": aging_cfg(max_cycles=1)})
    assert s == 201, f"FAIL 任务创建失败 {jf}"
    fail_job = jf["id"]
    tadmin.post(f"/api/aging/jobs/{fail_job}/channels/1/start")
    chf = wait_channel(fail_job, 1, {"FAIL", "PASS", "ERROR"}, 60)
    steps_ok = False
    if chf is not None and chf["status"] == "FAIL":
        _, cyc, _ = tadmin.get(f"/api/aging/jobs/{fail_job}/channels/1/cycles")
        items = cyc.get("items", [])
        if items:
            _, det, _ = tadmin.get(f"/api/aging/jobs/{fail_job}/cycles/{items[0]['id']}")
            steps_ok = isinstance(det.get("steps"), list) and len(det["steps"]) > 0
    check("BUG-16 关联 FAIL 轮仍带测试项明细（steps 非空）", chf is not None and chf["status"] == "FAIL" and steps_ok,
          "FAIL 且 steps 非空列表", f"status={chf['status'] if chf else None} steps_ok={steps_ok}")

    st("BUG-08 导出不存在任务 /export → 404（响应头前校验）", tadmin.get("/api/aging/jobs/aging-nope/export"), 404)
    st("BUG-08 导出不存在任务 /export.csv → 404", tadmin.get("/api/aging/jobs/aging-nope/export.csv"), 404, boundary=True)
    s, b, h = tadmin.get(f"/api/aging/jobs/{pass_job}/export")
    check("BUG-08 关联 存在任务导出仍 200 且 CSV 非空", s == 200 and isinstance(b, str) and len(b) > 10,
          "200 非空 CSV", f"HTTP {s} len={len(b) if isinstance(b, str) else 'json'}")
    # 清理老化任务，避免后台轮次干扰后续阶段
    for jid in (pass_job, fail_job, j2.get("id")):
        if jid:
            tadmin.post(f"/api/aging/jobs/{jid}/stop-all")
            tadmin.delete(f"/api/aging/jobs/{jid}")


def phase_interaction_source():
    """BUG-14 不存在 run 交互 404；BUG-15 source 枚举 local/mes。"""
    st("BUG-14 不存在 run 提交交互 → 404", tadmin.post("/api/test-runs/run_does_not_exist/interaction",
       {"interaction_id": "ix-x", "action": "confirm"}), 404)
    cf = {"schema_version": 1, "name": "RG-人工确认", "product_model": "RG-PROD", "variables": {},
          "steps": [{"id": "cf", "name": "人工确认", "protocol": "simulator", "timeout_ms": 30000, "retries": 0,
                     "on_fail": "stop", "actions": [{"type": "confirm", "message": "请确认"}]}]}
    cf_sid = mkscript(cf)
    sn = unique_sn("RGCF")
    s, b, _ = tadmin.post("/api/test-runs/scan", {"sn": sn, "script_id": cf_sid, "station": "RG-T1"})
    assert s == 200 and b.get("can_start"), f"扫码失败 {b}"
    s, run, _ = tadmin.post("/api/test-runs", {"sn": sn, "script_id": cf_sid, "station": "RG-T1"})
    assert s == 201, f"启动失败 {run}"
    run_id = run["id"]

    def has_ix():
        _, state, _ = tadmin.get(f"/api/test-runs/{run_id}")
        return state.get("interactions") or None
    ix = poll(has_ix, 30, 0.2)
    assert ix, "人工确认弹窗未出现"
    iid = ix[0]["id"]
    s, b, _ = tadmin.post(f"/api/test-runs/{run_id}/interaction", {"interaction_id": iid, "action": "confirm"})
    check("BUG-14 真实运行交互受理 → 200", s == 200, "200", f"HTTP {s}: {detail_text(b)[:150]}")
    state = tadmin.wait_run(run_id, 30)
    s, b, _ = tadmin.post(f"/api/test-runs/{run_id}/interaction", {"interaction_id": iid, "action": "confirm"})
    check("BUG-14 已处理交互再提交 → 409（与 404 区分）", s == 409 and state.get("status") == "PASS",
          "409 且运行 PASS", f"HTTP {s} run={state.get('status')}", boundary=True)

    s, b, _ = tadmin.post("/api/mes/products", {"code": "RG-LOCAL", "name": "本地产品"})
    src_local = (b.get("item") or {}).get("source") if isinstance(b, dict) else None
    check("BUG-15 本地产品 source='local'（与现行 API.md 一致）", s == 201 and src_local == "local",
          "201 source=local", f"HTTP {s} source={src_local}")
    s, b, _ = tadmin.post("/api/mes/sync", {})
    _, lst, _ = tadmin.get("/api/mes/products")
    mes_rows = [p for p in lst.get("items", []) if p.get("source") == "mes"]
    check("BUG-15 同步产品 source='mes'（与现行 API.md 一致）", s == 200 and len(mes_rows) > 0,
          "200 且存在 source=mes 行", f"HTTP {s} mes_rows={len(mes_rows)}")


def phase_dashboard_scripts():
    """0.10.0 契约抽查：scripts 摘要、dashboard 新字段（先造一份 FAIL 报告）。"""
    fail_sid = mkscript(flow_def("RG-正式必失败", FAILING_FLOW))
    state = run_test(fail_sid, unique_sn("RGFL"))
    assert state.get("status") == "FAIL", f"FAIL 运行未按预期失败: {state.get('status')}"
    s, lst, _ = tadmin.get("/api/scripts")
    no_def = isinstance(lst, list) and lst and all("definition" not in x for x in lst)
    has_cnt = all("step_count" in x for x in lst)
    s2, full, _ = tadmin.get("/api/scripts?include=definition")
    with_def = isinstance(full, list) and full and all("definition" in x for x in full)
    sid = lst[0]["id"]
    s3, one, _ = tadmin.get(f"/api/scripts/{sid}")
    check("0.10.0 GET /api/scripts 默认摘要（无 definition 有 step_count），include=definition/单条才带",
          s == 200 and no_def and has_cnt and s2 == 200 and with_def and s3 == 200 and "definition" in one,
          "默认无 definition；include 与单条有", f"默认 no_def={no_def} cnt={has_cnt}；include={with_def}；单条={'definition' in one}")
    s, d, _ = tadmin.get("/api/dashboard")
    fields = all(k in d for k in ("failed", "today_failed", "today_yield", "fail_ranking", "fail_ranking_days"))
    ok = (s == 200 and fields and d.get("failed", 0) >= 1 and d.get("today_failed", 0) >= 1
          and isinstance(d.get("today_yield"), (int, float)) and 0 <= d["today_yield"] <= 100
          and isinstance(d.get("fail_ranking"), list) and len(d["fail_ranking"]) >= 1)
    check("0.10.0 dashboard 新字段 failed/today_failed/today_yield/fail_ranking 存在且口径合理", ok,
          "failed>=1 today_failed>=1 today_yield∈[0,100] fail_ranking 非空",
          f"HTTP {s} failed={d.get('failed')} today_failed={d.get('today_failed')} today_yield={d.get('today_yield')} rank={len(d.get('fail_ranking') or [])}")


def phase_flash_records():
    """0.11.0 新增：烧录记录单条删除 / 按筛选批量删除 / 权限 / 统计联动 / Hub 副本保留。"""
    sns = ["RG-FL-A1", "RG-FL-A2", "RG-FL-B1", "RG-FL-C1"]
    profiles = ["default", "rgp2", "rgp3", "rgp4"]
    s, b, _ = tadmin.put("/api/flasher/profiles", {"default": "default", "profiles": [
        {"name": n, "backend": "simulator", "config": {"step_delay_ms": 5}} for n in profiles]})
    assert s == 200, f"烧录通道配置失败 {s}: {detail_text(b)[:200]}"
    s, jobs, _ = tadmin.post("/api/flash-jobs", {"items": [{"profile": profiles[i], "firmware": "rg_fw.bin", "sn": x}
                                                           for i, x in enumerate(sns)], "station": "RG-T1"})
    assert s == 201, f"烧录任务提交失败 {s}: {detail_text(jobs)[:200]}"

    def done():
        _, act, _ = tadmin.get("/api/flash-jobs/active")
        _, recs, _ = tadmin.get("/api/flash-records?limit=200")
        return isinstance(act, list) and not act and recs.get("total", 0) >= 4
    assert poll(done, 90, 1), "烧录任务未在 90s 内全部完成"
    _, recs, _ = tadmin.get("/api/flash-records?limit=200")
    by_sn = {r["sn"]: r for r in recs["items"]}
    total0 = recs["total"]
    # 等 Hub 收到烧录记录副本（终端同步开着）
    def hub_has():
        _, b, _ = hub_admin.get("/api/hub/sn/RG-FL-B1")
        sites = b.get("sites") or []
        return sites and sites[0].get("summary", {}).get("flash", 0) >= 1
    hub_synced = bool(poll(hub_has, 45, 1))

    rid_c = by_sn["RG-FL-C1"]["id"]
    s, b, _ = tadmin.delete(f"/api/flash-records/{rid_c}")
    _, after, _ = tadmin.get("/api/flash-records?limit=200")
    check("0.11.0 单条删除 → 200 {ok,record} 且列表减 1", s == 200 and b.get("ok") and b.get("record", {}).get("sn") == "RG-FL-C1"
          and after["total"] == total0 - 1, "200 ok record.sn=RG-FL-C1 total-1",
          f"HTTP {s} total {total0}→{after['total']}")
    st("0.11.0 重复删同一记录 → 404", tadmin.delete(f"/api/flash-records/{rid_c}"), 404, boundary=True)
    st("0.11.0 删不存在记录 999999 → 404", tadmin.delete("/api/flash-records/999999"), 404, boundary=True)
    s1, _, _ = t_nofeat.delete(f"/api/flash-records/{by_sn['RG-FL-B1']['id']}")
    s2, _, _ = t_nofeat.get("/api/flash-records")
    check("0.11.0 无 flash/reports/firmware 功能账号 → 403（删与查）", s1 == 403 and s2 == 403,
          "403/403", f"delete={s1} list={s2}", boundary=True)
    s, b, _ = tadmin.delete("/api/flash-records?sn=RG-FL-A")
    _, after, _ = tadmin.get("/api/flash-records?limit=200")
    left = {r["sn"] for r in after["items"]}
    check("0.11.0 按筛选批量删 sn=RG-FL-A → cleared=2，其余保留", s == 200 and b.get("cleared") == 2 and left == {"RG-FL-B1"},
          "200 cleared=2 剩 RG-FL-B1", f"HTTP {s} cleared={b.get('cleared')} left={left}")
    codes = [tadmin.delete("/api/flash-records?ok=2")[0], tadmin.delete("/api/flash-records?date_from=2026-13-99")[0]]
    check("0.11.0 非法筛选 ok=2 / 坏日期 → 422", codes == [422, 422], "[422,422]", f"{codes}", boundary=True)
    _, cur, _ = tadmin.get("/api/flash-records?limit=200")
    s, csv_text, _ = tadmin.get("/api/flash-records/export.csv")
    rows = len(csv_text.splitlines()) - 1 if isinstance(csv_text, str) else -1
    check("0.11.0 删除后统计联动：export.csv 行数 == 列表 total", s == 200 and rows == cur["total"],
          f"CSV 数据行={cur['total']}", f"HTTP {s} rows={rows} total={cur['total']}")
    _, b, _ = hub_admin.get("/api/hub/sn/RG-FL-B1")
    sites = b.get("sites") or []
    hub_n = sites[0].get("summary", {}).get("flash", 0) if sites else 0
    check("0.11.0 只删终端本地：Hub 已同步副本保留", hub_synced and hub_n >= 1,
          "Hub flash>=1（本地已删 A/C）", f"hub_synced={hub_synced} hub_n={hub_n}")
    s, b, _ = tadmin.delete("/api/flash-records")
    _, after, _ = tadmin.get("/api/flash-records")
    check("0.11.0 不带筛选 = 清空全部", s == 200 and b.get("cleared") == 1 and after["total"] == 0,
          "200 cleared=1 total=0", f"HTTP {s} cleared={b.get('cleared')} total={after['total']}")


def phase_outbox():
    """终端发件箱对 409 的处理：记入同步错误后确认，不再无限重试；retry 语义。"""
    assert tadmin.put("/api/hub/config", {"enabled": False})[0] == 200
    pass_sid = mkscript(flow_def("RG-发件箱PASS"))
    sn = unique_sn("RGOB")
    state = run_test(pass_sid, sn)
    assert state.get("status") == "PASS", f"运行未 PASS: {state.get('status')}"
    run_id = state["id"]
    # 抢先用协议终端把同一 run_id 以别的工站/报告号落库 → 终端上行必撞 run_station_conflict
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P2"],
                 bundle(run_id, "RG-SN-PREEMPT", "RG-RPT-PREEMPT", "RG-P2", DEV["P2"]))
    assert s == 200, f"抢占上行失败 {s}: {b}"
    assert tadmin.put("/api/hub/config", {"enabled": True})[0] == 200
    tadmin.post("/api/hub/sync-now")

    def err_entry():
        _, errs, _ = tadmin.get("/api/hub/errors")
        return next((e for e in errs if e.get("entity") == "run" and e.get("entity_key") == run_id),
                    None) if isinstance(errs, list) else None
    entry = poll(err_entry, 45, 0.5)
    _, status, _ = tadmin.get("/api/hub/status")
    # 创建流程和上报运行包由不同线程处理。先检查当前运行不再待发，再限时等待主数据追平。
    run_acked = isinstance(status.get("pending"), dict) and status["pending"].get("run", 0) == 0
    drained = status.get("pending_total") == 0 or poll(
        lambda: tadmin.get("/api/hub/status")[1].get("pending_total") == 0, 5, 0.2
    )
    check("409 坏数据经真实同步 → 进 /api/hub/errors 且队列确认（pending 不涨）",
          entry is not None and run_acked and drained,
          "当前运行错误可查时 run 队列已确认，5 秒内 pending_total=0",
          f"entry={'有' if entry else '无'} pending={status.get('pending')} drained={drained} msg={str(entry.get('message'))[:120] if entry else ''}",
          boundary=True)
    n_err0 = len(tadmin.get("/api/hub/errors")[1] or [])
    time.sleep(8)
    _, status2, _ = tadmin.get("/api/hub/status")
    n_err1 = len(tadmin.get("/api/hub/errors")[1] or [])
    check("不再无限重试：8s 后 pending 仍 0、错误条数不增长", status2.get("pending_total", -1) == 0 and n_err1 <= n_err0,
          "pending=0 且 errors 不增", f"pending={status2.get('pending_total')} errors {n_err0}→{n_err1}")
    if entry:
        # v0.15 起：没有可重发内容的失败（被 409 拒收、原内容已丢弃的运行包）重试不再假装成功——
        # 回 422 并提示放弃，要用 discard 了结；了结后 pending 仍为 0、错误条目不复活
        s, b, _ = tadmin.post(f"/api/hub/errors/{entry['id']}/retry")
        check("errors retry：run 坏数据无可重发内容 → 422 并提示放弃（不假装已重新排队）",
              s == 422 and "放弃" in str(b), "422 提示放弃", f"HTTP {s} {str(b)[:150]}", boundary=True)
        s2, _b2, _ = tadmin.post(f"/api/hub/errors/{entry['id']}/discard")
        time.sleep(3)
        _, errs, _ = tadmin.get("/api/hub/errors")
        resolved = all(e["id"] != entry["id"] for e in errs)
        _, st3, _ = tadmin.get("/api/hub/status")
        check("errors discard → 200 且失败记录解决（pending=0，不复活风暴）",
              s2 == 200 and resolved and st3.get("pending_total", -1) == 0,
              "200 记录解决 pending=0", f"HTTP {s2} resolved={resolved} pending={st3.get('pending_total')}")
    else:
        check("errors retry/discard → 失败记录被处理", False, "有错误条目", "无")
    st("retry 不存在的失败记录 → 404", tadmin.post("/api/hub/errors/999999/retry"), 404, boundary=True)


def phase_hub_reports_users():
    """0.10.0 抽查：回收站下载仅管理员、文件缺失 410；账号删除边界。"""
    assert hub_admin.delete("/api/reports/RG-RPT-SH1")[0] == 200
    s_view, _, _ = hub_viewer.get("/api/hub/reports/RG-RPT-SH1/download")
    s_adm, _, _ = hub_admin.get("/api/hub/reports/RG-RPT-SH1/download")
    check("0.10.0 回收站报告下载：非管理员 404、管理员 200", s_view == 404 and s_adm == 200,
          "404/200", f"viewer={s_view} admin={s_adm}", boundary=True)
    assert hub_admin.post("/api/reports/RG-RPT-SH1/restore")[0] == 200
    s_view2, _, _ = hub_viewer.get("/api/hub/reports/RG-RPT-SH1/download")
    check("0.10.0 恢复后非管理员可下载", s_view2 == 200, "200", f"{s_view2}")

    # 文件缺失 → 410（牺牲一份报告：删掉环境数据目录里的制品文件）
    art_dir = hub.data_dir / "artifacts"
    before = {p for p in art_dir.rglob("*") if p.is_file()}
    s, b, _ = v1("POST", "/api/v1/ingest/run", TOK["P1"], bundle("rg-gone-run", "RG-SN-GONE", "RG-RPT-GONE", "RG-P1", DEV["P1"]))
    assert s == 200, f"牺牲报告上行失败 {s}: {b}"
    new = [p for p in art_dir.rglob("*") if p.is_file() and p not in before]
    assert new, "未找到新报告制品文件"
    new[0].unlink()
    st("0.10.0 库有记录但制品文件缺失 → 410（原 500）", hub_admin.get("/api/hub/reports/RG-RPT-GONE/download"), 410, boundary=True)

    # 账号删除：启用中 422 → 停用后可删；内置账号只能停用
    s, b, _ = tadmin.post("/api/auth/users", {"username": "rg_tmp", "display_name": "临时", "role": "engineer", "password": "RgTmp123!"})
    assert s == 201, f"建临时账号失败 {b}"
    s1, _, _ = tadmin.delete("/api/auth/users/rg_tmp")
    assert tadmin.put("/api/auth/users/rg_tmp/enabled", {"enabled": False})[0] == 200
    s2, _, _ = tadmin.delete("/api/auth/users/rg_tmp")
    assert tadmin.put("/api/auth/users/operator/enabled", {"enabled": False})[0] == 200
    s3, b3, _ = tadmin.delete("/api/auth/users/operator")
    tadmin.put("/api/auth/users/operator/enabled", {"enabled": True})
    check("0.10.0 账号删除：启用中 422、停用后 200、内置 operator 停用后仍 422",
          s1 == 422 and s2 == 200 and s3 == 422, "422/200/422", f"{s1}/{s2}/{s3}: {detail_text(b3)[:100]}", boundary=True)


def main():
    t0 = time.monotonic()
    try:
        setup()
        phase_ingest_types()
        phase_conflicts()
        phase_hub_repairs_uplink()
        phase_settings_firmware()
        phase_scripts_excel()
        phase_aging()
        phase_interaction_source()
        phase_dashboard_scripts()
        phase_flash_records()
        phase_outbox()
        phase_hub_reports_users()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("驱动脚本异常中断", False, "全部用例执行完成", f"{type(exc).__name__}: {exc}")
    finally:
        for env in (term, hub):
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
                print(f"  BUG {c['bug']['summary']} | {c['bug']['location']} | 严重度 {c['bug']['severity']}")


if __name__ == "__main__":
    main()
