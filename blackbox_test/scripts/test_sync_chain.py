# -*- coding: utf-8 -*-
"""sync_chain 黑盒测试（第三轮）：多台真实终端经后台同步线程自动向 Hub 上行数据的全链路可靠性。

环境：1 Hub(8841) + 3 真实终端(8842/8843/8844)，各自独立数据目录与 station_id（SC-E1/E2/E3）。
主题：真实 scan→test-runs→报告 产生数据 + SyncManager/outbox 自动上行；断网/重启/令牌失效/停用/
错误配置/时钟偏移/backfill 重叠/审计同步/并发心跳 下的不丢不重与最终一致。

只用 HTTP 模拟数据驱动（时钟偏移落库核对用只读 sqlite 查询 Hub 数据文件）；不修改项目源码；
结果写 results/cases_sync_chain.jsonl、hits_sync_chain.jsonl。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_sync_chain.py
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))
from bb_common import (  # noqa: E402
    ENVS_DIR, HUB_ROUTES, RESULTS_DIR, Client, Env, Recorder, unique_sn,
)

MODULE = "sync_chain"
rec = Recorder(MODULE)
_seq = 0


def cid() -> str:
    global _seq
    _seq += 1
    return f"SC-{_seq:03d}"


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
for name in ("sc_hub", "sc_t1", "sc_t2", "sc_t3"):
    d = ENVS_DIR / name
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
for f in (RESULTS_DIR / f"cases_{MODULE}.jsonl", RESULTS_DIR / f"hits_{MODULE}.jsonl"):
    if f.exists():
        f.unlink()

hub = Env("sc_hub", 8841, 8771, 8781, role="hub")
t1 = Env("sc_t1", 8842, 8772, 8782)
t2 = Env("sc_t2", 8843, 8773, 8783)
t3 = Env("sc_t3", 8844, 8774, 8784)
HUB_URL = "http://127.0.0.1:8841"
STATIONS = {1: "SC-E1", 2: "SC-E2", 3: "SC-E3"}
PRODUCT = "SC-PROD-A"

hub_admin = None
tadmin = {}          # 1/2/3 -> 终端管理员 Client
GCODE = ""
FLOW_ID = {}         # 终端本地仿真流程 id
SLOW_FLOW_ID = 0     # t1 慢速流程（实时看板在测观察用）

# 数据账本
LIVE = {}            # report_no -> station（有效报告）
RUNS = set()         # 已产生的 run_id（真实运行 + 手工 ingest）
SN_BY_STATION = {}   # station -> [sn,...]
MAN_TOKEN = ""


def tstatus(i):
    _, b, _ = tadmin[i].get("/api/hub/status")
    return b if isinstance(b, dict) else {}


def reports(**qs):
    q = "&".join(f"{k}={v}" for k, v in qs.items())
    _, b, _ = hub_admin.get("/api/reports" + (f"?{q}" if q else "?limit=200"))
    return b if isinstance(b, dict) else {}


def station_total(station):
    return reports(station=station, limit=200).get("total", 0)


def overview():
    _, b, _ = hub_admin.get("/api/hub/overview")
    return b if isinstance(b, dict) else {}


def hub_master():
    _, b, _ = hub_admin.get("/api/hub/master")
    return b if isinstance(b, dict) else {}


def v1(method, path, token=None, payload=None, **kw):
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return hub_admin.request(method, path, payload, headers=headers, **kw)


def restart(env):
    env.stop()
    env.start()
    relogin(env)


def relogin(env):
    # 服务每次启动轮换签名密钥（auth.py:164），重启后旧 Cookie 全部失效，须重新登录
    if env is hub:
        hub_admin.login("admin", "admin123")
    for i, e in ((1, t1), (2, t2), (3, t3)):
        if env is e:
            tadmin[i].login("admin", "admin123")


def flow_def(name, comm=None):
    step = {"id": "s1", "name": "电压", "protocol": "simulator", "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
            "actions": [{"type": "request", "data": "AT+VOLTAGE?", "save_as": "v"},
                        {"type": "assert", "actual": "${v}", "operator": "between", "expected": [11.0, 12.5]}]}
    step2 = {"id": "s2", "name": "自检", "protocol": "simulator", "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+SELFTEST?", "save_as": "s"},
                         {"type": "assert", "actual": "${s}", "operator": "equals", "expected": "PASS"}]}
    if comm:
        step["comm"] = comm
        step2["comm"] = comm
    return {"schema_version": 1, "name": name, "product_model": PRODUCT, "station_code": "", "variables": {},
            "steps": [step, step2]}


def run_test(i, *, expect_pass=True, ledger=True):
    """真实终端业务：扫码预检 → 启动测试 → 等结束 → 取报告号。返回 (state, report_no, sn, run_id)。"""
    sn = unique_sn("SC")
    station = STATIONS[i]
    s1, b1, _ = tadmin[i].post("/api/test-runs/scan", {"sn": sn, "script_id": FLOW_ID[i], "station": station})
    chk(f"t{i} 扫码预检放行", s1 == 200 and b1.get("can_start") is True, "200 can_start", f"HTTP {s1} {json.dumps(b1, ensure_ascii=False)[:120]}")
    s2, b2, _ = tadmin[i].post("/api/test-runs", {"sn": sn, "script_id": FLOW_ID[i], "station": station})
    if s2 != 201 or not b2.get("id"):
        chk(f"t{i} 启动测试", False, "201", f"HTTP {s2} {json.dumps(b2, ensure_ascii=False)[:120]}")
        return None, "", sn, ""
    run_id = b2["id"]
    state = tadmin[i].wait_run(run_id, timeout=60)
    want = "PASS" if expect_pass else "FAIL"
    chk(f"t{i} 测试 {want}（{sn[:18]}…）", state.get("status") == want, want, f"{state.get('status')}")
    _, rb, _ = tadmin[i].get(f"/api/reports?sn={sn}&limit=5")
    item = (rb.get("items") or [{}])[0] if isinstance(rb, dict) else {}
    report_no = item.get("report_no", "")
    if ledger and report_no:
        LIVE[report_no] = station
        RUNS.add(run_id)
        SN_BY_STATION.setdefault(station, []).append(sn)
    return state, report_no, sn, run_id


def wait_station_total(station, want, timeout=60.0):
    return poll(lambda: station_total(station) == want, timeout)


def hub_db_query(sql, params=()):
    path = hub.data_dir / "hub.db"
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def audit_duplicate_keys():
    """Hub 审计表里（工站, local_id）重复的组数。

    故意不带 device_key：本模块一个工站只有一台终端，同一条审计要是先后以不同的设备键落库
    （例如 Hub 重置 token 后终端没重新握手就推数据，被记成 row-N；2026-12-26 全量回归时抓到过），
    按表主键（工站, device_key, local_id）查重看不出来，这里能看出来。
    """
    rows = hub_db_query("SELECT COUNT(*) c FROM (SELECT station_code, local_id FROM audit_logs "
                        "GROUP BY station_code, local_id HAVING COUNT(*) > 1)")
    return rows[0]["c"]


def bundle(run_id, sn, report_no, station, *, started=None, skew=0):
    t = started or now_iso()
    run = {"id": run_id, "station": station, "sn": sn, "product_model": PRODUCT,
           "flow_uid": "sc-flow-man", "flow_version": 1, "status": "PASS", "debug": False,
           "started_at": t, "finished_at": t, "duration_ms": 1000, "operator": "bb", "clock_skew_ms": skew}
    report = {"report_no": report_no, "status": "PASS", "summary": {"total": 1, "passed": 1, "failed": 0},
              "report_json": {"sn": sn, "product_model": PRODUCT, "status": "PASS",
                              "items": [{"item_id": "i1", "status": "PASS"}]}}
    return {"device": {"device_id": "scman0001", "station": station}, "run": run,
            "items": [{"item_id": "i1", "item_name": "电压", "sequence": 1, "status": "PASS", "duration_ms": 10}],
            "controls": [], "flash_records": [], "report": report, "batch_id": f"sc-b-{run_id}"}


def ingest_man(payload, *, ledger=True):
    s, b, _ = v1("POST", "/api/v1/ingest/run", MAN_TOKEN, payload)
    if ledger and s == 200 and isinstance(b, dict) and b.get("ok") and not b.get("duplicate"):
        RUNS.add(payload["run"]["id"])
        LIVE[payload["report"]["report_no"]] = payload["run"]["station"]
    return s, b


# ================================================================ 阶段
def phase0():
    global hub_admin, GCODE
    hub.start(); t1.start(); t2.start(); t3.start()
    hub_admin = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    for i, env in ((1, t1), (2, t2), (3, t3)):
        tadmin[i] = Client(env.base_url, MODULE)

    grp("环境健康：Hub role=hub，三真实终端正常")
    st("Hub health role=hub", hub_admin.get("/api/health"), 200,
       cond=lambda x: x.get("role") == "hub" and x.get("status") == "ok")
    for i in (1, 2, 3):
        st(f"t{i} health", tadmin[i].get("/api/health"), 200, cond=lambda x: x.get("status") == "ok")

    grp("四端管理员登录；终端初始关闭同步/自动发现（防干扰）")
    st("Hub admin 登录", hub_admin.login("admin", "admin123"), 200)
    for i in (1, 2, 3):
        st(f"t{i} admin 登录", tadmin[i].login("admin", "admin123"), 200)
        st(f"t{i} 关闭同步/发现", tadmin[i].put("/api/hub/config", {"enabled": False, "discovery": False}), 200)

    grp("三终端 station_id 设为 SC-E1/E2/E3 并生效")
    for i in (1, 2, 3):
        code = STATIONS[i]
        st(f"t{i} 设 station_id={code}", tadmin[i].put("/api/settings", {"station_id": code}), 200,
           cond=lambda x, c=code: x.get("station_id") == c)
        _, b, _ = tadmin[i].get("/api/settings")
        chk(f"t{i} station_id 已生效", b.get("station_id") == code, code, f"{b.get('station_id')}")

    grp("接入方式初始 off：自助接入 403、非法方式 422", )
    st("初始 mode=off", hub_admin.get("/api/hub/enrollment"), 200, cond=lambda x: x.get("mode") == "off")
    st("off 模式接入 → 403", hub_admin.post("/api/v1/enroll", {"station_code": "SC-X", "device_id": "scxdev001"}), 403)
    st("非法接入方式 → 422", hub_admin.put("/api/hub/enrollment", {"mode": "whatever"}), 422, boundary=True)

    grp("生成通用接入码（切 code 模式）")
    s, b, _ = hub_admin.post("/api/hub/enrollment")
    st("生成通用码", (s, b, _), 200, cond=lambda x: x.get("mode") == "code" and bool(x.get("enroll_code")))
    GCODE = b.get("enroll_code", "")

    grp("三终端本地建主数据与仿真流程（产品/工站/流程，真实业务基础）")
    for i in (1, 2, 3):
        st(f"t{i} 建产品 {PRODUCT}", tadmin[i].post("/api/mes/products", {"code": PRODUCT, "name": "同步链产品A"}), 201)
        st(f"t{i} 建工站 {STATIONS[i]}", tadmin[i].post("/api/mes/stations", {"code": STATIONS[i], "name": STATIONS[i]}), 201)
        s, b, _ = tadmin[i].post("/api/scripts", {"definition": flow_def(f"SC仿真流程{i}")})
        st(f"t{i} 建仿真流程", (s, b, _), 201, cond=lambda x: bool(x.get("id")))
        FLOW_ID[i] = b.get("id")

    # 删除开机自带演示流程（引用 DEMO-100，Hub 无此产品主数据，上行会被拒并记为 sync_error 噪声）
    for i in (1, 2, 3):
        _, sl, _ = tadmin[i].get("/api/scripts")
        for sc in (sl if isinstance(sl, list) else []):
            if sc.get("product_model") == "DEMO-100":
                tadmin[i].delete(f"/api/scripts/{sc['id']}")

    grp("三终端保存同步配置并测试连接：凭接入码自助接入成功")
    hub_ids = set()
    for i in (1, 2, 3):
        cfg = {"enabled": True, "url": HUB_URL, "enroll_code": GCODE, "station_code": STATIONS[i],
               "discovery": False, "interval_seconds": 5, "timeout_seconds": 10}
        st(f"t{i} 保存同步配置", tadmin[i].put("/api/hub/config", cfg), 200)
        s, b, _ = tadmin[i].post("/api/hub/test")
        st(f"t{i} 测试连接接入", (s, b, _), 200,
           cond=lambda x, c=STATIONS[i]: x.get("station_code") == c and bool(x.get("hub_id")))
        hub_ids.add(b.get("hub_id"))
    chk("三终端连同一个 Hub（hub_id 唯一）", len(hub_ids) == 1, "1 个 hub_id", f"{hub_ids}")

    grp("Hub 设备列表 3 台全部启用；接入审计留痕")
    _, b, _ = hub_admin.get("/api/hub/devices")
    chk("设备数=3", len(b) == 3, "3", f"{len(b)}")
    chk("三台均 enabled", all(d.get("enabled") for d in b), "全启用", f"{[d.get('enabled') for d in b]}")
    _, ab, _ = hub_admin.get("/api/hub/audit?action=" + urllib.parse.quote("终端自助接入") + "&limit=200")
    items = ab.get("items", []) if isinstance(ab, dict) else []
    chk("接入审计含成功记录", any(x.get("success") for x in items), "有 success=True", f"n={len(items)}")

    grp("主数据 backfill 上传：Hub 收到产品/工站/流程，终端游标追上")
    for i in (1, 2, 3):
        st(f"t{i} backfill 主数据", tadmin[i].post("/api/hub/backfill"), 200)
    got = poll(lambda: any(p.get("code") == PRODUCT for p in hub_master().get("products", []))
               and {s.get("code") for s in hub_master().get("stations", [])} >= set(STATIONS.values())
               and len(hub_master().get("flows", [])) >= 3, 60)
    chk("Hub 主数据齐全（产品/3工站/3流程）", bool(got), "齐全",
        f"products={len(hub_master().get('products', []))} stations={len(hub_master().get('stations', []))} flows={len(hub_master().get('flows', []))}")
    latest = overview().get("master", {}).get("latest_revision", 0)
    got2 = poll(lambda: all(tstatus(i).get("master_cursor", 0) >= latest for i in (1, 2, 3)), 60)
    chk("三终端 master_cursor 追上 latest_revision", bool(got2), f"cursor>={latest}",
        f"{[tstatus(i).get('master_cursor') for i in (1, 2, 3)]}")


def phase_auto():
    """组1：纯后台线程自动上行（全程不调用 sync-now）。"""
    grp("t1 真实跑 2 个仿真测试（scan→test-runs→报告）")
    for _ in range(2):
        run_test(1)
    grp("t2 真实跑 2 个仿真测试")
    for _ in range(2):
        run_test(2)
    grp("t3 真实跑 2 个仿真测试")
    for _ in range(2):
        run_test(3)

    grp("不手动 sync：后台线程自动上行，三工站各精确 2 份报告")
    for i in (1, 2, 3):
        got = wait_station_total(STATIONS[i], 2, 60)
        chk(f"{STATIONS[i]} 自动到达 2 份", bool(got), "2", f"{station_total(STATIONS[i])}")

    grp("报告工站归属与内容正确（report_no/sn/型号/状态与终端一致）")
    for no, station in list(LIVE.items()):
        item = next((x for x in reports(station=station, limit=200).get("items", []) if x["report_no"] == no), None)
        chk(f"{no} 归属 {station}", item is not None and item.get("station") == station and item.get("product_model") == PRODUCT
            and item.get("status") == "PASS", f"{station}/PASS", f"{item}")
    for station, sns in SN_BY_STATION.items():
        hub_nos = {x["report_no"] for x in reports(station=station, limit=200).get("items", [])}
        local_nos = {no for no, s in LIVE.items() if s == station}
        chk(f"{station} 报告号集合与账本一致", hub_nos == local_nos, f"{len(local_nos)} 份", f"{len(hub_nos)} 份")

    grp("运行与 SN 谱系到达：overview.runs=6，每 SN tests=1")
    chk("overview.runs == 6", overview().get("runs") == len(RUNS), f"{len(RUNS)}", f"{overview().get('runs')}")
    for station, sns in SN_BY_STATION.items():
        for sn in sns:
            _, b, _ = hub_admin.get(f"/api/hub/sn/{sn}")
            site = (b.get("sites") or [{}])[0]
            chk(f"{sn[:18]}… tests=1", site.get("summary", {}).get("tests") == 1, "1", f"{site.get('summary', {}).get('tests')}")

    grp("扫码预检记录经游标补传自动到达（每 SN scans>=1）")
    for station, sns in SN_BY_STATION.items():
        for sn in sns:
            got = poll(lambda s=sn: ((hub_admin.get(f"/api/hub/sn/{s}")[1].get("sites") or [{}])[0]
                                     .get("summary", {}).get("scans", 0)) >= 1, 60)
            chk(f"{sn[:18]}… 扫码到达", bool(got), ">=1", "未到")

    grp("终端 status 语义：pending 清零、last_success 有值、last_error 为空")
    for i in (1, 2, 3):
        got = poll(lambda i=i: tstatus(i).get("pending_total", 1) == 0, 40)
        s = tstatus(i)
        chk(f"t{i} pending_total=0", bool(got), "0", f"{s.get('pending_total')}")
        chk(f"t{i} last_error 空", s.get("last_error", "x") in ("", None), "空", f"{s.get('last_error')}")
        chk(f"t{i} last_success_at 非空", bool(s.get("last_success_at")), "非空", f"{s.get('last_success_at')}")
        chk(f"t{i} oldest_pending 为空", s.get("oldest_pending") in (None, ""), "None", f"{s.get('oldest_pending')}")

    grp("Hub 批次台账：scan/audit 类别齐全且工站归属正确")
    _, bb, _ = hub_admin.get("/api/hub/batches?limit=200")
    kinds = {r.get("kind") for r in bb}
    # run 运行包不带 batch_id（build_run_bundle），_touch_batch 早退，设计上不入批次台账
    chk("批次含 scan/audit", {"scan", "audit"} <= kinds, "scan/audit", f"{sorted(kinds)}")
    bst = {r.get("station_code") for r in bb}
    chk("批次工站覆盖 E1/E2/E3", set(STATIONS.values()) <= bst, "3 工站", f"{sorted(bst)}")

    grp("Hub 报告详情内容与终端报告一致（report_json.sn）")
    for no in list(LIVE)[:3]:
        s, b, _ = hub_admin.get(f"/api/reports/{no}")
        sn_ok = isinstance(b, dict) and (b.get("sn") or (b.get("report_json") or {}).get("sn"))
        chk(f"{no} 详情可读且 sn 一致", s == 200 and bool(sn_ok), "200 且 sn 非空", f"HTTP {s}")

    grp("终端审计（登录等）经 flush_audit 自动到达 Hub 并按工站归属")
    def audit_ok():
        _, b, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&logins=true&limit=500")
        if not isinstance(b, dict):
            return False
        stations = {e.get("station_code") for e in b.get("by_station", [])}
        return set(STATIONS.values()) <= stations
    got = poll(audit_ok, 60)
    chk("三工站终端审计均到达", bool(got), "E1/E2/E3 均有", "缺失")


def phase_load():
    grp("持续负载：三终端各跑 5 个测试（共 15）+ sync-now 加速")
    for i in (1, 2, 3):
        for _ in range(5):
            run_test(i)
        tadmin[i].post("/api/hub/sync-now")

    grp("Hub 精确 +15：每工站 7 份、报告号无重复")
    for i in (1, 2, 3):
        got = wait_station_total(STATIONS[i], 7, 60)
        chk(f"{STATIONS[i]} 精确 7 份", bool(got), "7", f"{station_total(STATIONS[i])}")
    all_nos = [x["report_no"] for x in reports(limit=200).get("items", [])]
    chk("报告号无重复", len(all_nos) == len(set(all_nos)), f"{len(all_nos)} 唯一", f"{len(all_nos)} 行 / {len(set(all_nos))} 唯一")

    grp("重复 sync-now ×3：总数不增（幂等），队列保持清空")
    before = sum(station_total(s) for s in STATIONS.values())
    for _ in range(3):
        for i in (1, 2, 3):
            tadmin[i].post("/api/hub/sync-now")
        time.sleep(1.0)
    time.sleep(3.0)
    after = sum(station_total(s) for s in STATIONS.values())
    chk("重复同步后总数不增", after == before, f"{before}", f"{after}")
    chk("三终端 pending_total=0", all(tstatus(i).get("pending_total", 1) == 0 for i in (1, 2, 3)),
        "全 0", f"{[tstatus(i).get('pending_total') for i in (1, 2, 3)]}")

    grp("outbox 大载荷文件确认后清理（sync-outbox 目录无残留 bundle）")
    for i, env in ((1, t1), (2, t2), (3, t3)):
        d = env.data_dir / "sync-outbox"
        got = poll(lambda d=d: not list(d.glob("*.json.gz")), 20)
        chk(f"t{i} sync-outbox 无残留", bool(got), "0 个 gz", f"{len(list(d.glob('*.json.gz'))) if d.exists() else 0}")

    grp("运行总数精确一致（overview.runs == 账本 21）")
    chk("overview.runs == 账本", overview().get("runs") == len(RUNS), f"{len(RUNS)}", f"{overview().get('runs')}")

    grp("空队列时 oldest_pending=None（积压时长语义）")
    for i in (1, 2, 3):
        chk(f"t{i} oldest_pending=None", tstatus(i).get("oldest_pending") in (None, ""), "None", f"{tstatus(i).get('oldest_pending')}")


def phase_hub_down():
    grp("Hub 停机：终端测试连接明确 502，终端自身不受影响")
    hub.stop()
    s, b, _ = tadmin[1].post("/api/hub/test")
    chk("hub/test → 502 且错误信息明确", s == 502 and bool(b), "502+信息", f"HTTP {s} {json.dumps(b, ensure_ascii=False)[:120]}")
    st("t1 本机仍健康", tadmin[1].get("/api/health"), 200, cond=lambda x: x.get("status") == "ok")

    grp("断网期间 t1 继续真实跑 3 个测试（业务不受同步影响）")
    for _ in range(3):
        run_test(1)

    grp("积压可见：pending_total>=3、last_error 记录连接失败（网络错误走退避重试不丢数据）")
    got = poll(lambda: tstatus(1).get("pending_total", 0) >= 3 and bool(tstatus(1).get("last_error")), 30)
    s = tstatus(1)
    chk("pending>=3 且 last_error 非空", bool(got), ">=3+错误", f"pending={s.get('pending_total')} err={str(s.get('last_error'))[:100]}")
    chk("网络错误不进 sync_errors（可重试不判死）", s.get("errors", 1) == 0, "0", f"{s.get('errors')}")

    grp("Hub 同数据目录重启：历史数据完整保留")
    hub.start()
    relogin(hub)
    st("Hub 重启健康", hub_admin.get("/api/health"), 200, cond=lambda x: x.get("role") == "hub")
    chk("历史报告保留（E2/E3 各 7）", station_total("SC-E2") == 7 and station_total("SC-E3") == 7,
        "7/7", f"{station_total('SC-E2')}/{station_total('SC-E3')}")

    grp("Hub 恢复后纯后台自动补推：积压 3 份全部到达（不手动 sync）")
    got = wait_station_total("SC-E1", 10, 120)
    chk("SC-E1 自动补推至 10 份", bool(got), "10", f"{station_total('SC-E1')}")

    grp("补推后队列清空、错误提示自愈、无重复")
    got = poll(lambda: tstatus(1).get("pending_total", 1) == 0 and tstatus(1).get("last_error", "x") in ("", None), 60)
    chk("t1 pending=0 且 last_error 清空", bool(got), "0/空", f"{tstatus(1).get('pending_total')}/{str(tstatus(1).get('last_error'))[:80]}")
    hub_nos = {x["report_no"] for x in reports(station="SC-E1", limit=200).get("items", [])}
    local_nos = {no for no, s in LIVE.items() if s == "SC-E1"}
    chk("SC-E1 报告号集合精确一致（不丢不重）", hub_nos == local_nos, f"{len(local_nos)}", f"{len(hub_nos)}")


def phase_terminal_restart():
    grp("t2 关同步后跑 2 个测试：pending 积压（outbox 与业务同事务落盘）")
    st("t2 关闭同步", tadmin[2].put("/api/hub/config", {"enabled": False}), 200)
    for _ in range(2):
        run_test(2)
    s = tstatus(2)
    chk("pending_total>=2", s.get("pending_total", 0) >= 2, ">=2", f"{s.get('pending_total')}")
    cursor_before = s.get("master_cursor", 0)

    grp("t2 强杀重启（同数据目录）：outbox/配置/游标持久化不丢")
    restart(t2)
    st("t2 重启健康", tadmin[2].get("/api/health"), 200)
    s = tstatus(2)
    chk("pending 仍在（>=2）", s.get("pending_total", 0) >= 2, ">=2", f"{s.get('pending_total')}")
    chk("配置持久化（has_token/station）", s.get("config", {}).get("has_token") is True and s.get("station_code") == "SC-E2",
        "has_token+SC-E2", f"{s.get('config', {}).get('has_token')}/{s.get('station_code')}")
    chk("master_cursor 不回退", s.get("master_cursor", 0) >= cursor_before, f">={cursor_before}", f"{s.get('master_cursor')}")
    _, sb, _ = tadmin[2].get("/api/settings")
    chk("station_id 持久化", sb.get("station_id") == "SC-E2", "SC-E2", f"{sb.get('station_id')}")

    grp("t2 重新启用同步：积压自动补推，精确 +2")
    st("t2 启用同步", tadmin[2].put("/api/hub/config", {"enabled": True}), 200)
    got = wait_station_total("SC-E2", 9, 90)
    chk("SC-E2 补推至 9 份", bool(got), "9", f"{station_total('SC-E2')}")

    grp("重启不重传已确认数据：SC-E2 报告号集合精确一致")
    got = poll(lambda: tstatus(2).get("pending_total", 1) == 0, 40)
    chk("t2 pending 清零", bool(got), "0", f"{tstatus(2).get('pending_total')}")
    hub_nos = {x["report_no"] for x in reports(station="SC-E2", limit=200).get("items", [])}
    local_nos = {no for no, s in LIVE.items() if s == "SC-E2"}
    chk("SC-E2 无重复无丢失", hub_nos == local_nos, f"{len(local_nos)}", f"{len(hub_nos)}")

    grp("重启后扫码游标续传：新 SN 扫码各到达一次（不重不漏）")
    new_sns = SN_BY_STATION["SC-E2"][-2:]
    for sn in new_sns:
        got = poll(lambda s=sn: ((hub_admin.get(f"/api/hub/sn/{s}")[1].get("sites") or [{}])[0]
                                 .get("summary", {}).get("scans", 0)) >= 1, 60)
        _, b, _ = hub_admin.get(f"/api/hub/sn/{sn}")
        scans = (b.get("sites") or [{}])[0].get("summary", {}).get("scans", 0)
        chk(f"{sn[:18]}… 扫码恰 1 次", bool(got) and scans == 1, "1", f"{scans}")


def phase_mid_restart():
    grp("t3 批量 5 个测试上行过程中重启 Hub（sync-now 触发后立即重启）")
    for _ in range(5):
        run_test(3)
    tadmin[3].post("/api/hub/sync-now")
    restart(hub)
    st("Hub 重启健康", hub_admin.get("/api/health"), 200)

    grp("无半截批次：SC-E3 最终精确 12 份（要么整批要么重试）")
    got = wait_station_total("SC-E3", 12, 120)
    chk("SC-E3 精确 12 份", bool(got), "12", f"{station_total('SC-E3')}")
    hub_nos = {x["report_no"] for x in reports(station="SC-E3", limit=200).get("items", [])}
    local_nos = {no for no, s in LIVE.items() if s == "SC-E3"}
    chk("SC-E3 报告号集合精确一致", hub_nos == local_nos, f"{len(local_nos)}", f"{len(hub_nos)}")

    grp("t3 队列清空、错误自愈")
    got = poll(lambda: tstatus(3).get("pending_total", 1) == 0 and tstatus(3).get("last_error", "x") in ("", None), 60)
    chk("t3 pending=0/last_error 空", bool(got), "0/空", f"{tstatus(3).get('pending_total')}/{str(tstatus(3).get('last_error'))[:80]}")

    grp("Hub 运行总数与账本一致（重启不丢运行）")
    chk("overview.runs == 账本", overview().get("runs") == len(RUNS), f"{len(RUNS)}", f"{overview().get('runs')}")


def phase_token():
    global MAN_TOKEN
    grp("Hub 重置 t2 token：旧 token 立即失效、设备解绑")
    s, b, _ = hub_admin.post("/api/hub/devices/SC-E2/token")
    st("重置 → 200 新 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
    new_tok1 = b.get("token", "")
    chk("设备已解绑（device_id 空）", b.get("device", {}).get("device_id") == "", "空", f"{b.get('device', {}).get('device_id')}")

    grp("t2 令牌失效后跑测试：401 进错误提示，凭接入码自动重新接入并恢复上行")
    run_test(2)
    got = wait_station_total("SC-E2", 10, 150)
    chk("SC-E2 自动恢复至 10 份", bool(got), "10", f"{station_total('SC-E2')}")
    s = tstatus(2)
    chk("enrolled_at 已更新（自动重接入）", bool(s.get("enrolled_at")), "非空", f"{s.get('enrolled_at')}")

    grp("恢复后错误提示清空；Hub 接入审计含 SC-E2 再次接入")
    got = poll(lambda: tstatus(2).get("last_error", "x") in ("", None) and tstatus(2).get("pending_total", 1) == 0, 60)
    chk("t2 last_error 清空/pending=0", bool(got), "空/0", f"{str(tstatus(2).get('last_error'))[:80]}/{tstatus(2).get('pending_total')}")
    _, ab, _ = hub_admin.get("/api/hub/audit?action=" + urllib.parse.quote("终端自助接入") + "&limit=200")
    items = ab.get("items", []) if isinstance(ab, dict) else []
    n_success = sum(1 for x in items if x.get("success"))
    chk("成功接入审计 >= 4（初次3 + 重接入1）", n_success >= 4, ">=4", f"{n_success}")

    grp("第二次重置：手工把新 token 填回终端 → 测试连接成功（人工恢复路径）")
    s, b, _ = hub_admin.post("/api/hub/devices/SC-E2/token")
    new_tok2 = b.get("token", "")
    st("重置 → 200", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
    st("t2 填入新 token", tadmin[2].put("/api/hub/config", {"token": new_tok2}), 200)
    s, b, _ = tadmin[2].post("/api/hub/test")
    st("测试连接 → 200 工站一致", (s, b, _), 200, cond=lambda x: x.get("station_code") == "SC-E2")

    grp("被重置的旧 token 握手 → 401（明确拒绝）")
    st("旧 token 握手 401", v1("POST", "/api/v1/handshake", new_tok1, {"device_id": "scdead001"}), 401, boundary=True)


def phase_disable():
    grp("Hub 停用 t3：同步被拒、数据留队列、历史保留")
    before = station_total("SC-E3")
    st("停用 SC-E3", hub_admin.put("/api/hub/devices/SC-E3/enabled", {"enabled": False}), 200)
    run_test(3)
    got = poll(lambda: tstatus(3).get("pending_total", 0) >= 1 and bool(tstatus(3).get("last_error")), 40)
    chk("pending>=1 且 last_error 非空", bool(got), ">=1+错误", f"{tstatus(3).get('pending_total')}/{str(tstatus(3).get('last_error'))[:80]}")
    chk("历史报告保留", station_total("SC-E3") == before, f"{before}", f"{station_total('SC-E3')}")

    grp("停用终端测试连接 → 502（自助接入被拒，错误明确不崩溃）")
    s, b, _ = tadmin[3].post("/api/hub/test")
    chk("hub/test → 502 带原因", s == 502 and bool(b), "502+原因", f"HTTP {s} {json.dumps(b, ensure_ascii=False)[:120]}")
    st("t3 本机仍健康", tadmin[3].get("/api/health"), 200)

    grp("启用 t3 → 积压自动恢复上行（凭据问题数据不丢）")
    st("启用 SC-E3", hub_admin.put("/api/hub/devices/SC-E3/enabled", {"enabled": True}), 200)
    tadmin[3].put("/api/hub/config", {"enabled": True})  # 触发 config_changed 清掉接入拒绝缓存
    got = wait_station_total("SC-E3", 13, 120)
    chk("SC-E3 恢复至 13 份", bool(got), "13", f"{station_total('SC-E3')}")

    grp("恢复后队列/错误清零，报告号集合精确一致")
    got = poll(lambda: tstatus(3).get("pending_total", 1) == 0 and tstatus(3).get("errors", 1) == 0, 60)
    chk("t3 pending=0/errors=0", bool(got), "0/0", f"{tstatus(3).get('pending_total')}/{tstatus(3).get('errors')}")
    hub_nos = {x["report_no"] for x in reports(station="SC-E3", limit=200).get("items", [])}
    local_nos = {no for no, s in LIVE.items() if s == "SC-E3"}
    chk("SC-E3 无重复无丢失", hub_nos == local_nos, f"{len(local_nos)}", f"{len(hub_nos)}")


def phase_badurl():
    grp("错误配置：hub URL 指向关闭端口 → 测试连接 502 明确报错不崩溃")
    st("t1 改 URL 到关闭端口", tadmin[1].put("/api/hub/config", {"url": "http://127.0.0.1:8899"}), 200)
    s, b, _ = tadmin[1].post("/api/hub/test")
    chk("hub/test → 502 连接失败", s == 502 and bool(b), "502+信息", f"HTTP {s} {json.dumps(b, ensure_ascii=False)[:120]}")
    st("t1 本机仍健康", tadmin[1].get("/api/health"), 200)

    grp("错误地址期间跑测试：数据积压、status 错误明确")
    run_test(1)
    got = poll(lambda: tstatus(1).get("pending_total", 0) >= 1 and bool(tstatus(1).get("last_error")), 30)
    chk("pending>=1 且 last_error 非空", bool(got), ">=1+错误", f"{tstatus(1).get('pending_total')}/{str(tstatus(1).get('last_error'))[:80]}")

    grp("改回正确地址：sync-now 后积压清空、报告到达、错误自愈")
    st("t1 恢复 URL", tadmin[1].put("/api/hub/config", {"url": HUB_URL}), 200)
    tadmin[1].post("/api/hub/sync-now")
    got = wait_station_total("SC-E1", 11, 90)
    chk("SC-E1 至 11 份", bool(got), "11", f"{station_total('SC-E1')}")
    got = poll(lambda: tstatus(1).get("pending_total", 1) == 0 and tstatus(1).get("last_error", "x") in ("", None), 60)
    chk("t1 pending=0/last_error 空", bool(got), "0/空", f"{tstatus(1).get('pending_total')}/{str(tstatus(1).get('last_error'))[:80]}")

    grp("配置边界：interval/timeout 越界 → 422；边界值 600/120 可保存")
    st("interval=1 → 422", tadmin[1].put("/api/hub/config", {"interval_seconds": 1}), 422, boundary=True)
    st("timeout=1 → 422", tadmin[1].put("/api/hub/config", {"timeout_seconds": 1}), 422, boundary=True)
    st("interval=9999 → 422", tadmin[1].put("/api/hub/config", {"interval_seconds": 9999}), 422, boundary=True)
    s, b, _ = tadmin[1].put("/api/hub/config", {"interval_seconds": 600, "timeout_seconds": 120})
    cfg = b.get("config", {})
    chk("边界值 600/120 接受", s == 200 and cfg.get("interval_seconds") == 600 and cfg.get("timeout_seconds") == 120,
        "200 且 600/120", f"HTTP {s} {cfg.get('interval_seconds')}/{cfg.get('timeout_seconds')}", boundary=True)
    tadmin[1].put("/api/hub/config", {"interval_seconds": 5, "timeout_seconds": 10})


def phase_skew():
    global MAN_TOKEN
    grp("手工设备接入：建 SC-MAN 工站与设备，未来时间运行包上行成功")
    st("Hub 建工站 SC-MAN", hub_admin.post("/api/mes/stations", {"code": "SC-MAN", "name": "手工台"}), 201)
    s, b, _ = hub_admin.post("/api/hub/devices", {"station_code": "SC-MAN", "name": "手工台"})
    st("创建设备 → 201 带 token", (s, b, _), 201, cond=lambda x: bool(x.get("token")))
    MAN_TOKEN = b.get("token", "")
    future = (datetime.utcnow() + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    s, b = ingest_man(bundle("sc-skew-fut", "SC-SN-FUT", "SC-RPT-FUT", "SC-MAN", started=future, skew=300000))
    st("未来时间运行包 → 200", (s, b, None), 200, cond=lambda x: x.get("ok"))

    grp("过去时间运行包上行；Hub 落库 clock_skew_ms 精确记录（只读核对 hub.db）")
    past = (datetime.utcnow() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    s, b = ingest_man(bundle("sc-skew-past", "SC-SN-PAST", "SC-RPT-PAST", "SC-MAN", started=past, skew=-300000))
    st("过去时间运行包 → 200", (s, b, None), 200, cond=lambda x: x.get("ok"))
    rows = hub_db_query("SELECT id, clock_skew_ms, started_at FROM test_runs WHERE id IN ('sc-skew-fut','sc-skew-past')")
    m = {r["id"]: r for r in rows}
    chk("未来包 skew=300000", m.get("sc-skew-fut", {}).get("clock_skew_ms") == 300000, "300000", f"{m.get('sc-skew-fut', {}).get('clock_skew_ms')}")
    chk("过去包 skew=-300000", m.get("sc-skew-past", {}).get("clock_skew_ms") == -300000, "-300000", f"{m.get('sc-skew-past', {}).get('clock_skew_ms')}")
    chk("started_at 按终端提交值保留", m.get("sc-skew-fut", {}).get("started_at") == future, future, f"{m.get('sc-skew-fut', {}).get('started_at')}")

    grp("统计归桶按 started_at 口径：今日看板计入落在区间内的偏移运行")
    _, d, _ = hub_admin.get("/api/hub/dashboard?range=today&station=SC-MAN")
    period = d.get("period", {})
    items = reports(station="SC-MAN", limit=200).get("items", [])
    expect = sum(1 for x in items if period.get("since", "") <= x["started_at"] < period.get("until", "9999"))
    chk("今日 kpis.tests == 按 started_at 归桶数", d.get("kpis", {}).get("tests") == expect, f"{expect}", f"{d.get('kpis', {}).get('tests')}")
    chk("SC-MAN 报告共 2 份", len(items) == 2, "2", f"{len(items)}")

    grp("clock_skew_ms 非法类型 → 422；真实终端自动上行 skew 恒为 0（源码口径）")
    bad = bundle("sc-skew-bad", "SC-SN-BAD", "SC-RPT-BAD", "SC-MAN", skew="abc")
    st("skew 非整 → 422", v1("POST", "/api/v1/ingest/run", MAN_TOKEN, bad), 422, boundary=True)
    real_run = next(iter(RUNS))
    rows = hub_db_query("SELECT clock_skew_ms FROM test_runs WHERE id = ?", (str(real_run),))
    chk("真实运行 skew=0", rows and rows[0]["clock_skew_ms"] == 0, "0", f"{rows}")


def phase_backfill():
    grp("t1 全量 backfill-data：与增量重叠无重复（全部已同步 → 幂等）")
    _, lb, _ = tadmin[1].get("/api/reports?limit=200")
    local_total = lb.get("total", 0)
    s, b, _ = tadmin[1].post("/api/hub/backfill-data", {})
    st("backfill-data → 200", (s, b, _), 200, cond=lambda x, n=local_total: x.get("reports") == n)
    before = {s: station_total(s) for s in STATIONS.values()}
    time.sleep(8.0)
    tadmin[1].post("/api/hub/sync-now")
    got = poll(lambda: tstatus(1).get("pending_total", 1) == 0, 60)
    after = {s: station_total(s) for s in STATIONS.values()}
    chk("补传后队列清空", bool(got), "0", f"{tstatus(1).get('pending_total')}")
    chk("各工站总数不增（无重复报告）", after == before, f"{before}", f"{after}")

    grp("backfill 后增量同步仍正常：新跑 1 个测试精确 +1")
    run_test(1)
    tadmin[1].post("/api/hub/sync-now")
    got = wait_station_total("SC-E1", 12, 60)
    chk("SC-E1 至 12 份", bool(got), "12", f"{station_total('SC-E1')}")

    grp("backfill 日期边界：since>until → 0 份不报错")
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    s, b, _ = tadmin[1].post("/api/hub/backfill-data", {"since": today, "until": yesterday})
    st("since>until → 200 且 reports=0", (s, b, _), 200, cond=lambda x: x.get("reports") == 0, boundary=True)

    grp("backfill 非法日期格式 → 422")
    st("since=2026-13-99 → 422", tadmin[1].post("/api/hub/backfill-data", {"since": "2026-13-99"}), 422, boundary=True)
    st("until=abc → 422", tadmin[1].post("/api/hub/backfill-data", {"until": "abc"}), 422, boundary=True)

    grp("backfill 今日范围：数量正确；审计/扫码游标清零重传仍幂等")
    _, ab, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&limit=500")
    audit_before = ab.get("summary", {}).get("events", 0)
    s, b, _ = tadmin[1].post("/api/hub/backfill-data", {"since": today, "until": today})
    st("今日范围 → 200", (s, b, _), 200, cond=lambda x: x.get("reports", -1) >= 1)
    time.sleep(8.0)
    got = poll(lambda: tstatus(1).get("pending_total", 1) == 0, 60)
    _, ab2, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&limit=500")
    chk("队列清空", bool(got), "0", f"{tstatus(1).get('pending_total')}")
    dup = audit_duplicate_keys()
    chk("审计重传无重复键（幂等）", dup == 0, "0 重复键", f"{dup} 重复键")
    # 期间终端自己的操作还会产生新审计，只断言不丢：重传后事件数不少于重传前
    chk("审计重传事件数不少于重传前", ab2.get("summary", {}).get("events", 0) >= audit_before,
        f">={audit_before}", f"{ab2.get('summary', {}).get('events', 0)}")
    chk("SC-E1 总数仍 12", station_total("SC-E1") == 12, "12", f"{station_total('SC-E1')}")


def phase_audit():
    grp("t1 改密操作 → 审计按工站归属自动到达 Hub")
    st("t1 改密", tadmin[1].post("/api/auth/password", {"current_password": "admin123", "new_password": "ScNewPass123"}), 200)
    def pwd_arrived():
        _, b, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&action="
                                + urllib.parse.quote("修改密码") + "&limit=500")
        return any(e.get("station_code") == "SC-E1" for e in b.get("events", []))
    got = poll(pwd_arrived, 60)
    chk("Hub 审计含 SC-E1 修改密码", bool(got), "有记录", "无")
    st("t1 改回原密码", tadmin[1].post("/api/auth/password", {"current_password": "ScNewPass123", "new_password": "admin123"}), 200)

    # v0.14 起终端账号随主数据同步：t1 上改密（含改回）会让 t2/t3 上同一账号在此之前登录的会话失效，
    # 而后面还要用它们的登录态——等各自同步到「已改回」的版本后重新登录
    for idx in (2, 3):
        relogged = poll(lambda i=idx: tadmin[i].login("admin", "admin123")[0] == 200, 30, 1.0)
        chk(f"t{idx} 账号同步后重新登录", bool(relogged), "200", "超时")

    grp("t2 删报告 → 回收站状态同步到 Hub；restore → 恢复")
    no = next(no for no, s in LIVE.items() if s == "SC-E2")
    _, lb, _ = tadmin[2].get("/api/reports?limit=200")
    item = next(x for x in lb.get("items", []) if x["report_no"] == no)
    rid, sn = item["id"], item["sn"]
    st("t2 删除报告", tadmin[2].delete(f"/api/reports/{rid}"), 200)
    got = poll(lambda: reports(sn=sn, deleted="true").get("total") == 1, 60)
    chk("Hub 回收站可见", bool(got), "1", f"{reports(sn=sn, deleted='true').get('total')}")
    st("t2 恢复报告", tadmin[2].post(f"/api/reports/{rid}/restore"), 200)
    got = poll(lambda: reports(station="SC-E2", limit=200).get("total") == 10, 60)
    chk("Hub 有效报告恢复 10 份", bool(got), "10", f"{reports(station='SC-E2', limit=200).get('total')}")

    grp("t2 backfill 重置审计游标重传：批次幂等不产生重复审计")
    _, ab, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&limit=500")
    before = ab.get("summary", {}).get("events", 0)
    tadmin[2].post("/api/hub/backfill-data", {})
    time.sleep(8.0)
    got = poll(lambda: tstatus(2).get("pending_total", 1) == 0, 60)
    _, ab2, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&limit=500")
    chk("队列清空", bool(got), "0", f"{tstatus(2).get('pending_total')}")
    dup = audit_duplicate_keys()
    chk("审计重传无重复键（幂等）", dup == 0, "0 重复键", f"{dup} 重复键")
    chk("审计重传事件数不少于重传前", ab2.get("summary", {}).get("events", 0) >= before, f">={before}",
        f"{ab2.get('summary', {}).get('events', 0)}")
    chk("SC-E2 报告数不增", station_total("SC-E2") == 10, "10", f"{station_total('SC-E2')}")

    grp("Hub 审计按工站汇总：E1/E2/E3 均有归属记录")
    _, b, _ = hub_admin.get("/api/hub/stats/audit?range=7d&source=terminal&limit=500")
    stations = {x.get("station_code") for x in b.get("by_station", [])}
    chk("by_station 覆盖三工站", set(STATIONS.values()) <= stations, "E1/E2/E3", f"{sorted(stations)}")


def phase_live():
    grp("三终端心跳在线：hub live 在线状态正确")
    def all_online():
        _, b, _ = hub_admin.get("/api/hub/live")
        online = {t.get("station_code") for t in b.get("terminals", []) if t.get("online")}
        return set(STATIONS.values()) <= online
    got = poll(all_online, 60)
    _, b, _ = hub_admin.get("/api/hub/live")
    chk("E1/E2/E3 均在线", bool(got), "3 在线", f"{[(t.get('station_code'), t.get('online')) for t in b.get('terminals', [])]}")
    chk("summary.total == terminals 数", b.get("summary", {}).get("total") == len(b.get("terminals", [])),
        f"{len(b.get('terminals', []))}", f"{b.get('summary', {}).get('total')}")

    grp("在测实时可见：t1 慢速流程运行中 live.testing 出现该 SN")
    global SLOW_FLOW_ID
    _, pb, _ = tadmin[1].get("/api/protocols")
    defaults = {x["name"]: x["config"] for x in pb if x.get("builtin")}
    s, cb, _ = tadmin[1].post("/api/protocols", {"protocol": "simulator", "label": "SC-慢仿真"})
    comm = cb.get("name", "")
    tadmin[1].put(f"/api/protocols/{comm}", {"config": {**defaults.get("simulator", {}), "latency_ms": 1500}})
    s, fb, _ = tadmin[1].post("/api/scripts", {"definition": flow_def("SC慢速流程", comm=comm)})
    SLOW_FLOW_ID = fb.get("id")
    sn = unique_sn("SCLIVE")
    tadmin[1].post("/api/test-runs/scan", {"sn": sn, "script_id": SLOW_FLOW_ID, "station": "SC-E1"})
    s, rb, _ = tadmin[1].post("/api/test-runs", {"sn": sn, "script_id": SLOW_FLOW_ID, "station": "SC-E1"})
    if s == 201:
        def seen():
            _, lb, _ = hub_admin.get("/api/hub/live")
            return any(x.get("sn") == sn for x in lb.get("testing", []))
        got = poll(seen, 15)
        chk("live.testing 含在测 SN", bool(got), "可见", "不可见")
        state = tadmin[1].wait_run(rb["id"], timeout=60)
        chk("慢速测试 PASS", state.get("status") == "PASS", "PASS", f"{state.get('status')}")
        _, rrb, _ = tadmin[1].get(f"/api/reports?sn={sn}&limit=5")
        no = (rrb.get("items") or [{}])[0].get("report_no", "")
        if no:
            LIVE[no] = "SC-E1"; RUNS.add(rb["id"]); SN_BY_STATION["SC-E1"].append(sn)
        got = wait_station_total("SC-E1", 13, 60)
        chk("报告自动上行（SC-E1=13）", bool(got), "13", f"{station_total('SC-E1')}")
    else:
        chk("慢速测试启动 201", False, "201", f"HTTP {s}")

    grp("心跳带回主数据版本：三终端 synced 标记为真")
    def all_synced():
        _, b, _ = hub_admin.get("/api/hub/live")
        m = {t.get("station_code"): t.get("synced") for t in b.get("terminals", [])}
        return all(m.get(s) for s in STATIONS.values())
    got = poll(all_synced, 60)
    chk("三终端 synced=true", bool(got), "全真", "有未同步")

    grp("最终一致性：Hub 总览报告/运行与账本精确一致")
    ov = overview()
    chk("reports.count == 有效报告账本", ov.get("reports", {}).get("count") == len(LIVE), f"{len(LIVE)}", f"{ov.get('reports', {}).get('count')}")
    chk("runs == 运行账本", ov.get("runs") == len(RUNS), f"{len(RUNS)}", f"{ov.get('runs')}")
    for s in STATIONS.values():
        want = sum(1 for x in LIVE.values() if x == s)
        chk(f"{s} 报告数精确", station_total(s) == want, f"{want}", f"{station_total(s)}")


def phase_edges():
    grp("Hub 报告查询边界：limit 0/201 → 422")
    st("hub/reports limit=0 → 422", hub_admin.get("/api/hub/reports?limit=0"), 422, boundary=True)
    st("hub/reports limit=201 → 422", hub_admin.get("/api/hub/reports?limit=201"), 422, boundary=True)

    grp("Hub 批次查询边界：limit 0/201 → 422")
    st("batches limit=0 → 422", hub_admin.get("/api/hub/batches?limit=0"), 422, boundary=True)
    st("batches limit=201 → 422", hub_admin.get("/api/hub/batches?limit=201"), 422, boundary=True)

    grp("终端同步页边界：errors/conflicts limit 越界 → 422")
    st("errors limit=0 → 422", tadmin[1].get("/api/hub/errors?limit=0"), 422, boundary=True)
    st("conflicts limit=501 → 422", tadmin[1].get("/api/hub/conflicts?limit=501"), 422, boundary=True)

    grp("未知资源明确 404：SN 追溯 / 报告详情")
    st("未知 SN → 404", hub_admin.get("/api/hub/sn/SC-NO-SUCH-SN"), 404)
    st("未知报告 → 404", hub_admin.get("/api/reports/SC-RPT-NO-SUCH"), 404)

    grp("错误/冲突处理未知 id → 404（可恢复不崩溃）")
    st("retry 未知错误 → 404", tadmin[1].post("/api/hub/errors/999999/retry"), 404)
    st("resolve 未知冲突 → 404", tadmin[1].post("/api/hub/conflicts/999999/resolve", {"action": "discard"}), 404)

    grp("关闭同步时 sync-now 安全无副作用；重新启用正常")
    tadmin[1].put("/api/hub/config", {"enabled": False})
    st("disabled 时 sync-now → 200", tadmin[1].post("/api/hub/sync-now"), 200)
    chk("status.enabled=false", tstatus(1).get("config", {}).get("enabled") is False, "false", f"{tstatus(1).get('config', {}).get('enabled')}")
    tadmin[1].put("/api/hub/config", {"enabled": True})
    st("重新启用", tadmin[1].put("/api/hub/config", {"enabled": True}), 200)

    grp("收尾：三终端队列/错误/冲突全清零")
    for i in (1, 2, 3):
        got = poll(lambda i=i: tstatus(i).get("pending_total", 1) == 0 and tstatus(i).get("errors", 1) == 0
                   and tstatus(i).get("conflicts", 1) == 0, 40)
        s = tstatus(i)
        chk(f"t{i} pending/errors/conflicts=0", bool(got), "0/0/0",
            f"{s.get('pending_total')}/{s.get('errors')}/{s.get('conflicts')}")

    grp("全程无意外 5xx（/api/hub/test 的 502 为预期错误返回）")
    hits = [json.loads(line) for line in (RESULTS_DIR / f"hits_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    bad = [h for h in hits if h["status"] >= 500 and h["path"] != "/api/hub/test"]
    chk("无意外 5xx", not bad, "0 条", f"{len(bad)} 条: {bad[:3]}")


def main():
    t0 = time.monotonic()
    try:
        phase0()
        phase_auto()
        phase_load()
        phase_hub_down()
        phase_terminal_restart()
        phase_mid_restart()
        phase_token()
        phase_disable()
        phase_badurl()
        phase_skew()
        phase_backfill()
        phase_audit()
        phase_live()
        phase_edges()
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