# -*- coding: utf-8 -*-
"""第三轮黑盒测试：多真实终端 老化/烧录/扫码/审计 数据面同步 + Hub→Cloud 实时上行链路。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_sync_data.py
数据全部由真实终端业务流产生（仿真器老化 / 仿真烧录 / 扫码预检 / 正式测试 / MES / 审计），
经 终端事务发件箱 → Hub ingest → Hub 上行日志 → Cloud 同套 ingest 链路验证端到端一致性。
SN 已测记录与型号绑定由 Hub 集中判定（v0.14 起）：跨站同一个 SN 要用同型号的流程接着测，
开测预占的 SN 租约在运行包到达 Hub 后才释放——用例顺序按这个约束排。
禁止 pytest；不修改项目源码；仅 blackbox_test/ 下产生文件。
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import time
import urllib.parse
from pathlib import Path

BB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BB))
from bb_common import (ENVS_DIR, RESULTS_DIR, HUB_ROUTES, CLOUD_ROUTES,  # noqa: E402
                       Client, Env, Recorder, unique_sn)
from sandbox import FAILING_FLOW, SIMULATOR_FLOW  # noqa: E402

MODULE = "sync_data"
REC = Recorder(MODULE)
_N = 0


class C(Client):
    def request(self, method, path, payload=None, **kw):
        status, body, _headers = super().request(method, path, payload, **kw)
        return status, body

    def login(self, username, password):
        return self.post("/api/auth/login", {"username": username, "password": password})

    def wait_run(self, run_id, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state = self.get(f"/api/test-runs/{run_id}")
            if isinstance(state, dict) and state.get("status") != "RUNNING":
                return state
            time.sleep(0.05)
        raise TimeoutError(f"run {run_id} 未在 {timeout}s 内结束")


def nid() -> str:
    global _N
    _N += 1
    return f"SD-{_N:03d}"


def make_bug(summary, root_cause, location, reproduce, severity, suggestion):
    return {"summary": summary, "root_cause": root_cause, "location": location,
            "reproduce": reproduce, "severity": severity, "suggestion": suggestion}


# 第一轮 BUG-01~07（ingest 类型校验缺失 → 500）若复现，按复发引用，不算新缺陷
KNOWN = {
    "run_flow_version": ("BUG-01", "hub/ingest.py run.flow_version 非数字 → 500"),
    "scan_events_int": ("BUG-02", "hub/ingest.py scan events=5 → 500"),
    "scan_id_abc": ("BUG-03", "hub/ingest.py scan events[0].id='abc' → 500"),
    "audit_records_int": ("BUG-04", "hub/ingest.py audit records=5 → 500"),
    "flash_records_int": ("BUG-05", "hub/ingest.py flash records=5 → 500"),
    "flash_job_id_abc": ("BUG-06", "hub/ingest.py flash job.id='abc' → 500"),
    "aging_channel_abc": ("BUG-07", "hub/ingest.py aging channels[0].channel_no='abc' → 500"),
}


def case(title, ok, expected, actual, *, boundary=False, bug=None, severity=""):
    return REC.case(nid(), title, expected=expected, actual=str(actual)[:400], passed=bool(ok),
                    boundary=boundary, bug=bug, severity=severity)


def known_case(title, resp, key, expect_text=None):
    """边界用例：期望 422；若 500 按第一轮已知缺陷复发记录。"""
    st, body = resp
    text = body.get("detail", body) if isinstance(body, dict) else body
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    ok = st == 422 and bool(text) and (expect_text is None or expect_text in text)
    bug = None
    severity = ""
    if st == 500:
        if key:
            bid, desc = KNOWN[key]
            bug = make_bug(f"{title}（第一轮 {bid} 复发）", desc, "src/testsystem/hub/ingest.py",
                           title, "中", "ingest 载荷类型校验统一整改（_field_int/_field_list）")
        else:
            bug = make_bug(title, "待定位（500 未捕获异常）", "src/testsystem/hub/ingest.py",
                           title, "中", "载荷校验前置，异常契约化返回 422")
        severity = "中"
    exp = "HTTP 422" + (f" 且含「{expect_text}」" if expect_text else " 且有明确错误信息")
    return case(title, ok, exp, f"HTTP {st}: {str(text)[:200]}", boundary=True, bug=bug, severity=severity)


def close(a, b, tol=1e-6):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    return a == b


def vals(title, checks, *, boundary=False, bug=None, severity=""):
    ok = all(close(e, a) for _l, e, a in checks)
    expected = "; ".join(f"{l}={e}" for l, e, _a in checks)
    actual = "; ".join(f"{l}={a}" for l, _e, a in checks)
    return case(title, ok, expected, actual, boundary=boundary, bug=bug, severity=severity)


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


def bearer(base_url, token):
    client = C(base_url, MODULE, routes=HUB_ROUTES)
    orig = client.request

    def request(method, path, payload=None, **kw):
        headers = {**(kw.pop("headers", None) or {}), "Authorization": f"Bearer {token}"}
        return orig(method, path, payload, headers=headers, **kw)

    client.request = request
    return client


def cfg(**kw):
    base = {"scan_mode": True, "interval_s": 1, "duration_minutes": 0, "max_cycles": 3,
            "fail_policy": "stop", "fail_limit": 0, "metrics": [],
            "stop_conditions": {"mode": "any", "cycles": 1, "rules": []}}
    base.update(kw)
    return base


def step(sid, name, actions, **extra):
    return {"id": sid, "name": name, "protocol": "simulator", "timeout_ms": 3000,
            "retries": 0, "on_fail": "stop", "actions": actions, **extra}


def wait_ch(c, job_id, no, statuses, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st, job = c.get(f"/api/aging/jobs/{job_id}")
        if st == 200:
            ch = next((x for x in job["channels"] if x["channel_no"] == no), None)
            if ch and ch["status"] in statuses:
                return ch
        time.sleep(0.4)
    return None


def channel(job, no):
    return next(x for x in job["channels"] if x["channel_no"] == no)


def sync_term(c, timeout=45):
    """触发终端立即同步并等发件箱清空。

    审计中间件与报告状态事件在响应返回后才落发件箱，单次 pending==0 可能漏掉迟到行；
    故清空后再静置 0.6s 做二次确认冲刷，保证 MES/删除/恢复/审计等后置事件全部上行。"""
    def empty():
        c.post("/api/hub/sync-now")
        _, st = c.get("/api/hub/status")
        if isinstance(st, dict) and st.get("pending_total", 1) == 0:
            return st
        return None
    r = wait_until(empty, timeout=timeout, interval=0.8)
    time.sleep(0.6)
    wait_until(empty, timeout=12, interval=0.8)
    return r


def main():
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        (RESULTS_DIR / name).unlink(missing_ok=True)
    for env_name in ("sd_hub", "sd_cloud", "sd_t1", "sd_t2"):
        shutil.rmtree(ENVS_DIR / env_name, ignore_errors=True)

    hub = Env("sd_hub", 8848, 8778, 8788, role="hub")
    cloud = Env("sd_cloud", 8849, 8779, 8789, role="cloud")
    t1 = Env("sd_t1", 8850, 8791, 8792)
    t2 = Env("sd_t2", 8851, 8793, 8794)
    try:
        hub.start()
        cloud.start()
        t1.start()
        t2.start()
        run_all(hub, cloud, t1, t2)
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，后面的汇总照常出
        import traceback
        traceback.print_exc()
        case("驱动脚本异常中断（后续用例未执行）", False, "全部用例执行完成", f"{type(exc).__name__}: {exc}")
    finally:
        t2.stop()
        t1.stop()
        cloud.stop()
        hub.stop()

    cases = [json.loads(line) for line in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    failed = sum(1 for c in cases if c["status"] == "FAIL")
    boundary = sum(1 for c in cases if c["boundary"])
    print(f"\n==== 汇总: 用例 {len(cases)} | PASS {passed} | FAIL {failed} | 边界 {boundary} ====")
    for c in cases:
        if c["status"] == "FAIL":
            print(f"[FAIL] {c['id']} {c['title']} | 期望: {c['expected']} | 实际: {c['actual']}")
    return 0


def run_all(hub: Env, cloud: Env, t1: Env, t2: Env):
    ha = C(hub.base_url, MODULE, routes=HUB_ROUTES)
    ca = C(cloud.base_url, MODULE, routes=CLOUD_ROUTES)
    c1 = C(t1.base_url, MODULE)
    c2 = C(t2.base_url, MODULE)
    anon_hub = C(hub.base_url, MODULE, routes=HUB_ROUTES)

    # ================= A. 环境 / 主数据 / 接入 / 上行配置 =================
    print("--- A 环境与接入 ---", flush=True)
    oks = [c.login("admin", "admin123")[0] for c in (ha, ca, c1, c2)]
    case("四环境启动 + 管理员登录（hub/cloud/t1/t2）", oks == [200] * 4, "200×4", str(oks))

    ok = True
    for p in ({"code": "MDL-SD1", "name": "SD产品1"}, {"code": "MDL-SD2", "name": "SD产品2"}):
        ok &= ha.post("/api/mes/products", p)[0] == 201
    for code, model in (("SD-E1", "MDL-SD1"), ("SD-E2", "MDL-SD2"), ("SD-EB", "MDL-SD1")):
        ok &= ha.post("/api/mes/stations", {"code": code, "name": f"工站{code}", "product_model": model, "line": "L1"})[0] == 201
    case("Hub 主数据：2 产品 + 3 工站（含边界虚拟站 SD-EB）", ok, "201×5", f"ok={ok}")

    s, sb = ca.post("/api/hub/sites", {"code": "sd-site", "name": "SD工厂"})
    site_token = sb.get("token") if isinstance(sb, dict) else None
    case("云端创建站点 sd-site（201 + token）", s == 201 and bool(site_token), "201 带 token", f"{s}")

    s1, _ = ha.put("/api/hub/uplink/config", {"url": cloud.base_url, "token": site_token, "interval_seconds": 5})
    s2, tb = ha.post("/api/hub/uplink/test")
    s3, _ = ha.put("/api/hub/uplink/config", {"enabled": True})
    case("Hub 上行指向云端 + 连接测试 + 启用（业务数据前先启用，日志全程记录）",
         s1 == 200 and s2 == 200 and s3 == 200, "200×3", f"{s1}/{s2}/{s3} {tb}")

    enroll_ok, cfg_ok = True, True
    for c, station in ((c1, "SD-E1"), (c2, "SD-E2")):
        c.put("/api/settings", {"station_id": station})
        s, b = ha.post("/api/hub/enrollment/codes", {"station_code": station, "note": "第三轮", "days": 3})
        enroll_ok &= s == 201
        s2, _ = c.put("/api/hub/config", {"enabled": True, "url": hub.base_url, "enroll_code": b.get("enroll_code"),
                                          "station_code": station, "interval_seconds": 5, "discovery": False})
        cfg_ok &= s2 == 200
        c.post("/api/hub/sync-now")

    def enrolled():
        sts = []
        for c in (c1, c2):
            _, st = c.get("/api/hub/status")
            if not (isinstance(st, dict) and st.get("enrolled_at") and st.get("station_code")):
                return None
            sts.append(st["station_code"])
        return sts
    sts = wait_until(enrolled, timeout=60, interval=1.0)
    case("两终端自助接入成功（SD-E1/SD-E2，enrolled_at 非空）",
         enroll_ok and cfg_ok and sts == ["SD-E1", "SD-E2"], "SD-E1/SD-E2", f"{sts}")

    def pulled():
        out = []
        for c in (c1, c2):
            _, st = c.get("/api/hub/status")
            if not (isinstance(st, dict) and st.get("master_cursor", 0) >= 5):
                return None
            out.append(st["master_cursor"])
        return out
    cur = wait_until(pulled, timeout=60, interval=1.0)
    case("终端主数据拉取追平（master_cursor≥5：2产品+3工站）", cur is not None, "cursor≥5×2", f"{cur}")

    # ---- 终端侧基础设施：仿真通讯项 / 流程 / MES ----
    def setup_terminal(c, model):
        _, items = c.get("/api/protocols")
        defaults = {i["name"]: i["config"] for i in items if i["builtin"]}
        s, item = c.post("/api/protocols", {"protocol": "simulator", "label": "SD仿真-好"})
        assert s in (200, 201), f"建通讯项失败 {item}"
        sim_good = item["name"]
        assert c.put(f"/api/protocols/{sim_good}",
                     {"config": {**defaults["simulator"], "latency_ms": 5, "responses": {"AT+VOLTAGE?": 12.3}}})[0] == 200

        def script(defn, name, product=model):
            d = copy.deepcopy(defn)
            d["name"] = name
            d["product_model"] = product
            for stp in d["steps"]:
                stp["comm"] = sim_good
            s2, b2 = c.post("/api/scripts", {"definition": d})
            assert s2 == 201, f"建流程失败 {b2}"
            return b2["id"]

        return sim_good, script

    _, mk1 = setup_terminal(c1, "MDL-SD1")
    _, mk2 = setup_terminal(c2, "MDL-SD2")
    probe1 = mk1(SIMULATOR_FLOW, "SD老化探针-MDL-SD1")
    fail1 = mk1(FAILING_FLOW, "SD必失败-MDL-SD1")
    run1 = mk1(SIMULATOR_FLOW, "SD正式测试-MDL-SD1")
    probe2 = mk2(SIMULATOR_FLOW, "SD老化探针-MDL-SD2")
    fail2 = mk2(FAILING_FLOW, "SD必失败-MDL-SD2")
    run2 = mk2(SIMULATOR_FLOW, "SD正式测试-MDL-SD2")
    # t2 上属于 MDL-SD1 的流程：SN 已测记录与型号绑定由 Hub 集中判定，同一个 SN 要在别的工站接着测，
    # 得用同型号的流程（别的型号的流程扫它会被 Hub 拦）
    run2_sd1 = mk2(SIMULATOR_FLOW, "SD正式测试-MDL-SD1", "MDL-SD1")

    _, mcfg = c1.get("/api/mes/config")
    c1.put("/api/mes/config", {"config": {**mcfg, "endpoint": f"http://127.0.0.1:{t1.mes.port}/api/mes/test-reports"}})
    c1.put("/api/settings", {"auto_upload": True})

    SN_TRACE = unique_sn("SDTR")
    SN_CROSS = unique_sn("SDCR")
    SN_A = unique_sn("SDA")
    SN_B = unique_sn("SDB")
    SN_MESF = unique_sn("SDMF")
    SN_R2 = unique_sn("SDR2")
    SN_DOWN = unique_sn("SDDW")
    SN_INC = unique_sn("SDIN")
    SN_L = unique_sn("SDL")
    SN_F1 = unique_sn("SDF1")
    SN_F2 = unique_sn("SDF2")

    def do_run(c, sn, script_id):
        """开始并等一场正式测试结束。开测被拒（非 201）先记一条失败用例再抛出，由 main 落「异常中断」。"""
        s, b = c.post("/api/test-runs", {"sn": sn, "script_id": script_id})
        if s != 201 or not isinstance(b, dict) or not b.get("id"):
            case(f"开始测试 SN {sn}（流程 {script_id}）→ 201", False, "201", f"HTTP {s}: {str(b)[:300]}")
            raise RuntimeError(f"开始测试失败 {s} {b}")
        return c.wait_run(b["id"], timeout=60)

    def report_of(c, state):
        _, rep = c.get(f"/api/reports/{state['report_id']}")
        return rep

    def wait_mes(c, rid, want, timeout=20):
        def f():
            _, rep = c.get(f"/api/reports/{rid}")
            return rep if isinstance(rep, dict) and rep.get("mes_status") == want else None
        return wait_until(f, timeout=timeout, interval=0.3)

    def hub_report(report_no, deleted=False):
        s, b = ha.get(f"/api/reports/{q(report_no)}")
        return s, b

    def hub_in_trash(report_no, want):
        s, b = ha.get("/api/reports?deleted=true&limit=200")
        items = b.get("items", []) if isinstance(b, dict) else []
        found = any(x.get("report_no") == report_no for x in items)
        return found == want

    def cloud_in_trash(report_no, want):
        s, b = ca.get("/api/reports?deleted=true&site=sd-site&limit=200")
        items = b.get("items", []) if isinstance(b, dict) else []
        return any(x.get("report_no") == report_no for x in items) == want

    def uplink_sync_wait(timeout=90, want_unsynced=True):
        def f():
            ha.post("/api/hub/uplink/sync")
            _, st = ha.get("/api/hub/uplink")
            if not isinstance(st, dict):
                return None
            if st.get("master_cursor", 0) != st.get("master_latest", -1) or st.get("master_latest", 0) <= 0:
                return None
            if st.get("pending_total", 1) != 0:
                return None
            if want_unsynced and st.get("reports_unsynced", 1) != 0:
                return None
            return st
        return wait_until(f, timeout=timeout, interval=1.0)

    def hub_aging():
        _, b = ha.get("/api/hub/stats/aging?range=today")
        return b if isinstance(b, dict) else {}

    def hub_metrics(station, job, ch=None):
        url = f"/api/hub/stats/aging/metrics?station={q(station)}&job={q(job)}"
        if ch is not None:
            url += f"&channel={ch}"
        return ha.get(url)

    def by_job(b, station, job_id):
        return next((x for x in b.get("by_job", []) if x.get("station_code") == station and str(x.get("job_id")) == str(job_id)), None)

    # ================= B. 老化数据面（2 终端 × 1 任务 × 2 通道 × 3 轮，含必失败通道） =================
    print("--- B 老化数据面 ---", flush=True)
    jobs = {}
    for c, station, probe, failing in ((c1, "SD-E1", probe1, fail1), (c2, "SD-E2", probe2, fail2)):
        s, jb = c.post("/api/aging/jobs", {"name": f"SD老化-{station}", "script_id": probe, "channels": 2,
                                           "config": cfg(metrics=["voltage"], max_cycles=3, fail_policy="continue")})
        ok = s == 201
        jid = jb.get("id") if ok else None
        jobs[station] = jid
        if ok:
            ok &= c.put(f"/api/aging/jobs/{jid}/channels/2/script", {"script_id": failing})[0] == 200
            ok &= c.post(f"/api/aging/jobs/{jid}/channels/1/sn", {"sn": SN_TRACE})[0] == 200
            ok &= c.post(f"/api/aging/jobs/{jid}/channels/2/sn", {"sn": SN_F1 if station == "SD-E1" else SN_F2})[0] == 200
            ok &= c.post(f"/api/aging/jobs/{jid}/start-all")[0] == 200
        case(f"{station} 老化任务创建+换绑必失败流程+绑SN+双通道启动", ok, "201/200×4", f"job={jid} ok={ok}")

    term_ch = {}
    for c, station in ((c1, "SD-E1"), (c2, "SD-E2")):
        jid = jobs[station]
        ch1 = wait_ch(c, jid, 1, {"PASS", "FAIL", "ERROR", "STOPPED"})
        ch2 = wait_ch(c, jid, 2, {"PASS", "FAIL", "ERROR", "STOPPED"})
        term_ch[station] = (ch1, ch2)
        ok = (ch1 and ch2 and ch1["status"] == "PASS" and ch1["cycle_count"] == 3 and ch1["pass_count"] == 3
              and ch2["status"] == "FAIL" and ch2["cycle_count"] == 3 and ch2["fail_count"] == 3)
        case(f"{station} 终端本地：好通道 3 轮 PASS / 必失败通道 3 轮 FAIL", ok,
             "ch1 PASS×3 / ch2 FAIL×3", f"ch1={ch1 and (ch1['status'], ch1['cycle_count'])} ch2={ch2 and (ch2['status'], ch2['cycle_count'])}")

    sy1, sy2 = sync_term(c1), sync_term(c2)
    case("两终端 sync-now 后发件箱清空（pending_total=0）", sy1 is not None and sy2 is not None,
         "pending=0×2", f"t1={sy1 and sy1.get('pending_total')} t2={sy2 and sy2.get('pending_total')}")

    ab = wait_until(lambda: (lambda b: b if b.get("summary", {}).get("cycles", 0) >= 12 else None)(hub_aging()), timeout=60)
    ab = ab or hub_aging()
    sm = ab.get("summary", {})
    vals("Hub 老化汇总精确（2任务/4台/12轮/6过6败/通过率50%）", [
        ("jobs", 2, sm.get("jobs")), ("units", 4, sm.get("units")),
        ("units_pass", 2, sm.get("units_pass")), ("units_fail", 2, sm.get("units_fail")),
        ("cycles", 12, sm.get("cycles")), ("cycles_pass", 6, sm.get("cycles_pass")),
        ("cycles_fail", 6, sm.get("cycles_fail")), ("pass_rate", 50.0, sm.get("pass_rate")),
        ("cycle_pass_rate", 50.0, sm.get("cycle_pass_rate")),
    ])

    for station in ("SD-E1", "SD-E2"):
        jb = by_job(ab, station, jobs[station])
        if jb is None:
            case(f"Hub by_job {station} 任务名/通道/轮次精确", False, "by_job 命中", "未找到该任务")
            continue
        vals(f"Hub by_job {station} 任务名/通道/轮次精确", [
            ("name", f"SD老化-{station}", jb.get("name")), ("channels", 2, jb.get("channels")),
            ("bound", 2, jb.get("bound")), ("units", 2, jb.get("units")),
            ("pass", 1, jb.get("pass")), ("fail", 1, jb.get("fail")),
            ("cycles", 6, jb.get("cycles")), ("cycles_pass", 3, jb.get("cycles_pass")),
            ("cycles_fail", 3, jb.get("cycles_fail")), ("pass_rate", 50.0, jb.get("pass_rate")),
        ])

    for c, station in ((c1, "SD-E1"), (c2, "SD-E2")):
        jid = jobs[station]
        _, cyc = c.get(f"/api/aging/jobs/{jid}/channels/1/cycles")
        tvals = {x["cycle_no"]: x["values"].get("voltage") for x in (cyc.get("items") or [])}
        s, mb = hub_metrics(station, jid, 1)
        met = next((m for m in (mb.get("metrics", []) if isinstance(mb, dict) else []) if m["name"] == "voltage"), {})
        pts = {p["cycle"]: p["value"] for p in met.get("points", [])}
        ok = (s == 200 and met.get("n") == 3 and close(met.get("min"), 12.3) and close(met.get("max"), 12.3)
              and close(met.get("mean"), 12.3) and pts == tvals
              and all(p["status"] == "PASS" for p in met.get("points", [])))
        case(f"Hub metrics {station} ch1 监控曲线与终端逐轮值一致（3点=12.3）", ok,
             "n=3 min=max=mean=12.3 逐轮值相等", f"s={s} n={met.get('n')} pts={pts} term={tvals}")

    s, mb = hub_metrics("SD-E1", jobs["SD-E1"], 2)
    ch = (mb.get("channel") or {}) if isinstance(mb, dict) else {}
    ok = s == 200 and ch.get("status") == "FAIL" and ch.get("cycle_count") == 3 and ch.get("fail_count") == 3 and mb.get("cycles") == 3
    case("Hub 必失败通道详情可查（FAIL/3轮/3败）", ok, "status=FAIL cycle=3 fail=3",
         f"s={s} ch={ {k: ch.get(k) for k in ('status', 'cycle_count', 'fail_count')} } cycles={mb.get('cycles') if isinstance(mb, dict) else '?'}")

    bst = {x["station_code"]: x for x in ab.get("by_station", [])}
    vals("Hub 老化按工站合计=终端之和（各 6 轮，合计 12）", [
        ("E1.cycles", 6, bst.get("SD-E1", {}).get("cycles")), ("E2.cycles", 6, bst.get("SD-E2", {}).get("cycles")),
        ("合计", sm.get("cycles"), sum(x.get("cycles", 0) for x in bst.values())),
    ])

    # ================= C. 老化生命周期同步（运行快照→live→停止→删除墓碑） =================
    print("--- C 老化生命周期 ---", flush=True)
    s, jl = c1.post("/api/aging/jobs", {"name": "SD生命周期", "script_id": probe1, "channels": 1,
                                       "config": cfg(metrics=["voltage"], max_cycles=20)})
    jid_l = jl.get("id") if s == 201 else None
    if jid_l:
        c1.post(f"/api/aging/jobs/{jid_l}/channels/1/sn", {"sn": SN_L})
        c1.post(f"/api/aging/jobs/{jid_l}/channels/1/start")

    def live_aging():
        _, b = ha.get("/api/hub/live")
        for item in (b.get("aging", []) if isinstance(b, dict) else []):
            if item.get("station_code") == "SD-E1" and str(item.get("job_id")) == str(jid_l):
                return item
        return None
    lv = wait_until(live_aging, timeout=40, interval=1.0)
    ch_live = (lv or {}).get("channels", [{}])[0]
    case("Hub live 实时看到运行中老化任务（心跳→RUNNING）",
         lv is not None and ch_live.get("status") == "RUNNING" and lv.get("name") == "SD生命周期",
         "live aging RUNNING 任务名一致", f"lv={lv and (lv.get('name'), ch_live.get('status'))}")

    c1_cycle = ch_live.get("cycle", 0)
    lv2 = wait_until(lambda: (lambda x: x if x and x.get("channels", [{}])[0].get("cycle", 0) > c1_cycle else None)(live_aging()),
                     timeout=40, interval=1.0)
    case("Hub live 轮次递增（seq 快照持续刷新）", lv2 is not None,
         f"cycle>{c1_cycle}", f"cycle={lv2 and lv2['channels'][0].get('cycle')}")

    # metrics 走 outbox 同步落库（live 走心跳即时可见），运行中需先推送快照再轮询，避免时序竞态
    c1.post("/api/hub/sync-now")
    run_met = wait_until(lambda: (lambda r: r if r[0] == 200 and (r[1].get("channel") or {}).get("status") == "RUNNING" else None)(
        hub_metrics("SD-E1", jid_l, 1)), timeout=30, interval=1.0)
    s, mb = run_met or hub_metrics("SD-E1", jid_l, 1)
    case("Hub metrics 运行中通道状态 RUNNING", s == 200 and (mb.get("channel") or {}).get("status") == "RUNNING",
         "200 RUNNING", f"{s} {mb.get('channel', {}).get('status') if isinstance(mb, dict) else '?'}")

    c1.post(f"/api/aging/jobs/{jid_l}/channels/1/stop")
    stopped = wait_ch(c1, jid_l, 1, {"STOPPED"}, timeout=30)
    sync_term(c1)
    s, mb = wait_until(lambda: (lambda r: r if r[0] == 200 and (r[1].get("channel") or {}).get("status") == "STOPPED" else None)(
        hub_metrics("SD-E1", jid_l, 1)), timeout=45) or (None, {})
    case("停止通道→Hub 通道状态同步 STOPPED", stopped is not None and s == 200,
         "终端 STOPPED + Hub STOPPED", f"term={stopped and stopped['status']} hub={s}")

    sd, _ = c1.delete(f"/api/aging/jobs/{jid_l}")
    sync_term(c1)

    def tombstoned():
        b = hub_aging()
        if by_job(b, "SD-E1", jid_l) is not None:
            return None
        s2, _ = hub_metrics("SD-E1", jid_l, 1)
        return (b, s2) if s2 == 404 else None
    tb = wait_until(tombstoned, timeout=45)
    case("删除任务→Hub 墓碑（by_job 移除 + metrics 404，轮次/通道清除）",
         sd == 200 and tb is not None, "200 删除；by_job 无；metrics 404",
         f"del={sd} tomb={tb is not None}")
    vals("删除后 Hub 老化汇总回到 2 任务 / 12 轮", [
        ("jobs", 2, (tb[0] if tb else hub_aging()).get("summary", {}).get("jobs")),
        ("cycles", 12, (tb[0] if tb else hub_aging()).get("summary", {}).get("cycles")),
    ])

    # ================= D. 烧录数据面（仿真后端，每终端 1 成功 1 失败，不同固件/芯片） =================
    print("--- D 烧录数据面 ---", flush=True)
    fw_a, fw_b = "sd_fw_a.bin", "sd_fw_b.bin"
    flash_ids = {}
    for c, station, ok_profile_fw, fail_fw in ((c1, "SD-E1", fw_a, fw_b), (c2, "SD-E2", fw_b, fw_a)):
        c.put("/api/flasher/profiles", {"default": "simfast", "profiles": [
            {"name": "simfast", "backend": "simulator", "config": {"step_delay_ms": 5}},
            {"name": "simfail", "backend": "simulator", "config": {"fail_at_stage": "写入固件", "step_delay_ms": 5}}]})
        for fw, content in ((fw_a, b"SD-FW-A" * 64), (fw_b, b"SD-FW-B" * 64)):
            c.request("POST", f"/api/firmware/upload?name={fw}&version=1.0.0",
                      raw_body=content, content_type="application/octet-stream")
        sn_ok = SN_TRACE
        sn_fail = SN_F1 if station == "SD-E1" else SN_F2
        target_ok = "CHIP-A" if station == "SD-E1" else "CHIP-B"
        target_fail = "CHIP-B" if station == "SD-E1" else "CHIP-A"
        s, b = c.post("/api/flash-jobs", {"items": [
            {"profile": "simfast", "firmware": ok_profile_fw, "sn": sn_ok, "target": target_ok},
            {"profile": "simfail", "firmware": fail_fw, "sn": sn_fail, "target": target_fail}], "station": station})
        ids = [x["id"] for x in b] if s == 201 and isinstance(b, list) else []
        flash_ids[station] = ids

        def done():
            _, jobs = c.get("/api/flash-jobs?limit=200")
            mine = [j for j in (jobs or []) if j["id"] in ids]
            if len(mine) == 2 and all(j["status"] not in ("QUEUED", "RUNNING") for j in mine):
                return mine
            return None
        mine = wait_until(done, timeout=40, interval=0.3) or []
        sts = sorted(j["status"] for j in mine)
        case(f"{station} 烧录 2 任务完成（仿真 OK + 写入固件阶段 FAIL）", sts == ["FAIL", "OK"],
             "OK+FAIL", f"{sts}")

    sync_term(c1)
    sync_term(c2)
    fb = wait_until(lambda: (lambda b: b if b.get("summary", {}).get("records", 0) >= 4 else None)(
        (lambda r: r[1] if r[0] == 200 and isinstance(r[1], dict) else {})(ha.get("/api/hub/stats/flash?range=today"))), timeout=60)
    fb = fb or {}
    fs = fb.get("summary", {})
    vals("Hub 烧录汇总精确（4记录2成功/4任务2成2败）", [
        ("records", 4, fs.get("records")), ("ok", 2, fs.get("ok")),
        ("jobs", 4, fs.get("jobs")), ("jobs_ok", 2, fs.get("jobs_ok")), ("jobs_fail", 2, fs.get("jobs_fail")),
    ])
    byfw = fb.get("by_firmware", [])
    fa = next((v for v in byfw if v.get("firmware_name") == fw_a), {})
    fbb = next((v for v in byfw if v.get("firmware_name") == fw_b), {})
    # 失败记录也带固件身份（build_flash_record 在 result.firmware 为空时回退 request.firmware 解析），
    # 所以此处失败记录能归到各自固件名下；早期「失败记录固件身份全空」的缺陷已修，不再挂缺陷说明
    vals("Hub 按固件分组精确（A/B 各 2 记录 1 成功，任务各 2）", [
        ("A.records", 2, fa.get("records")), ("A.ok", 1, fa.get("ok")), ("A.jobs", 2, fa.get("jobs")),
        ("B.records", 2, fbb.get("records")), ("B.ok", 1, fbb.get("ok")), ("B.jobs", 2, fbb.get("jobs")),
    ])
    byt = {x.get("target"): x for x in fb.get("by_target", [])}
    byst = {x.get("station_code"): x for x in fb.get("by_station", [])}
    vals("Hub 按芯片/工站分组精确（CHIP-A/B 各 1 成 1 败；每站 2 记录）", [
        ("A.jobs_ok", 1, byt.get("CHIP-A", {}).get("jobs_ok")), ("A.jobs_fail", 1, byt.get("CHIP-A", {}).get("jobs_fail")),
        ("B.jobs_ok", 1, byt.get("CHIP-B", {}).get("jobs_ok")), ("B.jobs_fail", 1, byt.get("CHIP-B", {}).get("jobs_fail")),
        ("E1.records", 2, byst.get("SD-E1", {}).get("records")), ("E2.records", 2, byst.get("SD-E2", {}).get("records")),
    ])

    # ================= E. 扫码谱系 / 正式测试 / MES / 报告状态 =================
    print("--- E 扫码/测试/MES/报告状态 ---", flush=True)
    # v0.14 起 SN 的已测记录与型号绑定由 Hub 集中判定：SN 第一次到 Hub 时绑定型号，之后别的型号的流程扫它一律拦；
    # 同型号的流程换个工站接着测照常放行（已测按「SN + 流程」算）
    sc1 = [c1.post("/api/test-runs/scan", {"sn": sn, "script_id": run1}) for sn in (SN_TRACE, SN_CROSS, SN_A)]
    case("t1 预检放行：SN_TRACE/SN_CROSS/SN_A（Hub 尚无记录，can_start=true×3）",
         all(s == 200 and b.get("can_start") for s, b in sc1), "true×3", str([b.get("can_start") for _s, b in sc1]))
    # 型号绑定取决于谁先到 Hub：先让 t1 的扫码事件（MDL-SD1）抵达 Hub 完成绑定，再放 t2 扫码
    sync_term(c1)
    wait_until(lambda: (lambda r: r if r[0] == 200 and r[1].get("sites") and
                        r[1]["sites"][0].get("product_model") == "MDL-SD1" else None)(
        ha.get(f"/api/hub/sn/{q(SN_CROSS)}")), timeout=60)
    # t2 先用同型号（MDL-SD1）流程扫跨站的 SN_TRACE：本机与 Hub 的型号绑定一致，放行
    sc_trace = c2.post("/api/test-runs/scan", {"sn": SN_TRACE, "script_id": run2_sd1})
    sc2 = [c2.post("/api/test-runs/scan", {"sn": sn, "script_id": run2}) for sn in (SN_CROSS, SN_B)]
    case("t2 预检放行：同型号流程扫跨站 SN_TRACE、本型号流程扫新 SN_B（can_start=true×2）",
         all(s == 200 and b.get("can_start") for s, b in (sc_trace, sc2[1])), "true×2",
         str([(s, b.get("can_start"), str(b.get("message"))[:50]) for s, b in (sc_trace, sc2[1])]))
    case("t2 用 MDL-SD2 流程扫 t1 已扫过的 SN_CROSS：Hub 集中判定拦截（型号全局绑定 MDL-SD1）",
         sc2[0][0] == 200 and sc2[0][1].get("can_start") is False and "MDL-SD1" in str(sc2[0][1].get("message")),
         "can_start=false 且提示已绑 MDL-SD1",
         f"{sc2[0][0]} can_start={sc2[0][1].get('can_start')} {str(sc2[0][1].get('message'))[:120]}")
    sx, bx = c2.post("/api/test-runs", {"sn": SN_CROSS, "script_id": run2})
    case("跳过扫码直接开测同样被 Hub 拦：SN_CROSS 用 MDL-SD2 流程开始 → 409",
         sx == 409 and "MDL-SD1" in str(bx), "409 且提示已绑 MDL-SD1", f"{sx} {str(bx)[:160]}")

    n0 = len(t1.mes.received)
    st_a = do_run(c1, SN_A, run1)
    rep_a = report_of(c1, st_a)
    au = wait_mes(c1, st_a["report_id"], "SUCCESS")
    got = t1.mes.received[-1] if len(t1.mes.received) > n0 else {}
    case("t1 SN_A 正式测试 PASS + MES 自动上传 SUCCESS（幂等键=report_no）",
         st_a.get("status") == "PASS" and au is not None and got.get("idempotency_key") == rep_a.get("report_no"),
         "PASS SUCCESS key=report_no", f"run={st_a.get('status')} mes={au and au.get('mes_status')} key={got.get('idempotency_key')}")

    sync_term(c1)
    hr = wait_until(lambda: (lambda r: r if r[0] == 200 and r[1].get("mes_status") == "SUCCESS" else None)(
        hub_report(rep_a["report_no"])), timeout=75)
    case("Hub 报告 SN_A mes_status=SUCCESS（真实链路）", hr is not None,
         "200 SUCCESS", f"{hr[0] if hr else '超时'} {hr[1].get('mes_status') if hr else ''}")

    c1.put("/api/mes/config", {"config": {**mcfg, "endpoint": "http://127.0.0.1:9/unreachable"}})
    c1.post("/api/test-runs/scan", {"sn": SN_MESF, "script_id": run1})
    st_f = do_run(c1, SN_MESF, run1)
    rid_f = st_f["report_id"]
    failed = wait_mes(c1, rid_f, "FAILED")
    case("MES 不可达→报告 FAILED", failed is not None, "FAILED", f"{failed and failed.get('mes_status')}")
    c1.put("/api/mes/config", {"config": {**mcfg, "endpoint": f"http://127.0.0.1:{t1.mes.port}/api/mes/test-reports"}})
    s, _ = c1.post(f"/api/reports/{rid_f}/upload")
    retried = wait_mes(c1, rid_f, "SUCCESS")
    case("修复 endpoint 手动重试→SUCCESS attempts=2", s == 200 and retried is not None and retried.get("mes_attempts") == 2,
         "200 SUCCESS attempts=2", f"{s} {retried and (retried.get('mes_status'), retried.get('mes_attempts'))}")
    rep_f = report_of(c1, st_f)
    sync_term(c1)
    hr = wait_until(lambda: (lambda r: r if r[0] == 200 and r[1].get("mes_status") == "SUCCESS" and r[1].get("mes_attempts") == 2 else None)(
        hub_report(rep_f["report_no"])), timeout=75)
    case("Hub 报告 SN_MESF mes_status=SUCCESS attempts=2（MES 状态事件同步）", hr is not None,
         "SUCCESS attempts=2", f"{hr[1].get('mes_status') if hr else '超时'}/{hr[1].get('mes_attempts') if hr else ''}")

    st_t1 = do_run(c1, SN_TRACE, run1)
    sync_term(c1)  # t1 的运行包到达 Hub 后才释放 SN 预占租约，t2 这时才能开测同一个 SN
    st_t2 = do_run(c2, SN_TRACE, run2_sd1)
    st_b = do_run(c2, SN_B, run2)
    case("SN_TRACE 双终端正式测试 PASS（t2 用同型号流程）+ t2 SN_B PASS",
         st_t1.get("status") == "PASS" and st_t2.get("status") == "PASS" and st_b.get("status") == "PASS",
         "PASS×3", f"{st_t1.get('status')}/{st_t2.get('status')}/{st_b.get('status')}")

    s, sb = c1.post("/api/test-runs/scan", {"sn": SN_A, "script_id": run1})
    case("已合格 SN 复扫被拦截（can_start=false）", s == 200 and sb.get("can_start") is False,
         "false", f"{s} {sb.get('can_start')} {sb.get('message')}")

    c1.post("/api/test-runs/scan", {"sn": SN_R2, "script_id": run1})
    st_r2 = do_run(c1, SN_R2, run1)
    rep_r2 = report_of(c1, st_r2)
    sync_term(c1)
    sync_term(c2)

    # 扫码事件计数：t1 = TRACE,CROSS,A,MESF,R2(放行) + A复扫(拦截) = 6；t2 = TRACE(同型号放行),CROSS(Hub 拦截),B(放行) = 3
    def scan_block():
        _, b = ha.get("/api/hub/dashboard?range=today")
        sc = b.get("scans", {}) if isinstance(b, dict) else {}
        return sc if sc.get("total", 0) >= 9 else None
    scb = wait_until(scan_block, timeout=60) or {}
    vals("Hub 扫码事件数=终端预检次数（9 事件 / 7 放行 / 2 拦截）", [
        ("total", 9, scb.get("total")), ("allowed", 7, scb.get("allowed")), ("blocked", 2, scb.get("blocked")),
    ])

    tr = wait_until(lambda: (lambda r: r if r[0] == 200 and r[1].get("sites") else None)(
        ha.get(f"/api/hub/sn/{q(SN_CROSS)}")), timeout=45)
    cross_model = tr[1]["sites"][0].get("product_model") if tr else None
    case("跨站同 SN 不同型号：Hub 谱系首绑生效（MDL-SD1 不被 t2 改写）",
         cross_model == "MDL-SD1", "MDL-SD1", f"{cross_model}")

    # ---- 报告状态：删除→回收站 / 恢复 / 彻底删除，Hub 与 Cloud 全程跟随 ----
    sdel, _ = c1.delete(f"/api/reports/{st_r2['report_id']}")
    sync_term(c1)
    h_trash = wait_until(lambda: hub_in_trash(rep_r2["report_no"], True), timeout=75)
    case("终端删除报告→Hub 回收站可见", sdel == 200 and h_trash is not None, "200 + 回收站命中", f"{sdel} {h_trash is not None}")
    uplink_sync_wait(timeout=60)
    c_trash = wait_until(lambda: cloud_in_trash(rep_r2["report_no"], True), timeout=75)
    case("删除事件经上行链路→Cloud 回收站可见", c_trash is not None, "云端回收站命中", f"{c_trash is not None}")

    sres, _ = c1.post(f"/api/reports/{st_r2['report_id']}/restore")
    sync_term(c1)
    h_live = wait_until(lambda: (lambda r: r if r[0] == 200 and not r[1].get("deleted_at") else None)(hub_report(rep_r2["report_no"])), timeout=75)
    case("恢复报告→Hub 回到存活列表", sres == 200 and h_live is not None, "200 + 存活", f"{sres} {h_live is not None}")
    uplink_sync_wait(timeout=60)
    c_live = wait_until(lambda: (lambda r: r if r[0] == 200 else None)(
        ca.get(f"/api/reports/{q(rep_r2['report_no'])}?site=sd-site")), timeout=75)
    case("恢复事件→Cloud 报告可查", c_live is not None, "200", f"{c_live is not None}")

    c1.delete(f"/api/reports/{st_r2['report_id']}")
    spg, _ = c1.delete(f"/api/reports/{st_r2['report_id']}/purge")
    sync_term(c1)
    h_gone = wait_until(lambda: (lambda r: r if r[0] == 404 else None)(hub_report(rep_r2["report_no"])), timeout=75)
    case("彻底删除→Hub 报告 404", spg == 200 and h_gone is not None, "200 + 404", f"{spg} {h_gone is not None}")
    uplink_sync_wait(timeout=60)
    c_gone = wait_until(lambda: (lambda r: r if r[0] == 404 else None)(
        ca.get(f"/api/reports/{q(rep_r2['report_no'])}?site=sd-site")), timeout=75)
    case("purge 事件→Cloud 报告 404", c_gone is not None, "404", f"{c_gone is not None}")

    # ================= F. Hub→Cloud 全量追平与逐面比对 =================
    print("--- F Hub→Cloud 全量比对 ---", flush=True)
    st_up = uplink_sync_wait(timeout=120)
    case("上行全量追平（master cursor==latest，pending=0，unsynced=0）", st_up is not None,
         "cursor==latest pending0 unsynced0",
         f"cursor={st_up and st_up.get('master_cursor')}/{st_up and st_up.get('master_latest')} pending={st_up and st_up.get('pending_total')} unsynced={st_up and st_up.get('reports_unsynced')}")

    _, hov = ha.get("/api/hub/overview")
    def cloud_overview_match():
        _, hov_now = ha.get("/api/hub/overview")
        _, cov = ca.get("/api/hub/overview")
        site = (cov.get("by_site", {}) if isinstance(cov, dict) else {}).get("sd-site")
        if not site or not isinstance(hov_now, dict):
            return None
        keys = ("runs", "flash_records", "aging_cycles", "audit_logs")
        if site.get("reports", {}).get("count") != hov_now.get("reports", {}).get("count"):
            return None
        if any(site.get(k) != hov_now.get(k) for k in keys):
            return None
        return (cov, hov_now)
    matched = wait_until(cloud_overview_match, timeout=90)
    cov, hov = matched if matched else ({}, hov)
    site = (cov.get("by_site", {}) if cov else {}).get("sd-site", {})
    vals("Cloud 站点总览与 Hub 完全一致（报告/运行/老化轮/烧录/审计）", [
        ("reports", hov.get("reports", {}).get("count"), site.get("reports", {}).get("count")),
        ("runs", hov.get("runs"), site.get("runs")),
        ("aging_cycles", hov.get("aging_cycles"), site.get("aging_cycles")),
        ("flash_records", hov.get("flash_records"), site.get("flash_records")),
        ("audit_logs", hov.get("audit_logs"), site.get("audit_logs")),
    ])
    case("总览基准值正确（存活报告5/运行6/老化12轮/烧录4）",
         hov.get("reports", {}).get("count") == 5 and hov.get("runs") == 6
         and hov.get("aging_cycles") == 12 and hov.get("flash_records") == 4,
         "5/6/12/4", f"{hov.get('reports', {}).get('count')}/{hov.get('runs')}/{hov.get('aging_cycles')}/{hov.get('flash_records')}")

    _, hd = ha.get("/api/hub/dashboard?range=today")
    _, cd = ca.get("/api/hub/dashboard?range=today&site=sd-site")
    hk, ck = (hd.get("kpis", {}) if isinstance(hd, dict) else {}), (cd.get("kpis", {}) if isinstance(cd, dict) else {})
    vals("Cloud 看板 KPI 与 Hub 一致（tests/units/yield/fpy）", [
        ("tests", hk.get("tests"), ck.get("tests")), ("units", hk.get("units"), ck.get("units")),
        ("yield", hk.get("yield"), ck.get("yield")), ("fpy", hk.get("fpy"), ck.get("fpy")),
    ])
    vals("Cloud 看板扩展块与 Hub 一致（扫码/烧录/老化）", [
        ("scans.total", hd.get("scans", {}).get("total"), cd.get("scans", {}).get("total")),
        ("scans.allowed", hd.get("scans", {}).get("allowed"), cd.get("scans", {}).get("allowed")),
        ("flash.total", hd.get("flash", {}).get("total"), cd.get("flash", {}).get("total")),
        ("aging.cycles", hd.get("aging", {}).get("cycles"), cd.get("aging", {}).get("cycles")),
    ])
    s, cl = ca.get("/api/hub/live")
    case("Cloud 不提供实时状态（supported=false，心跳不上云）", s == 200 and cl.get("supported") is False,
         "200 supported=false", f"{s} {cl.get('supported') if isinstance(cl, dict) else '?'}")
    _, cag = ca.get("/api/hub/stats/aging?range=today&site=sd-site")
    cjobs = cag.get("summary", {}).get("jobs") if isinstance(cag, dict) else None
    c_l = by_job(cag if isinstance(cag, dict) else {}, "SD-E1", jid_l)
    case("Cloud 老化墓碑同步（已删任务不在 by_job，任务数=2）", cjobs == 2 and c_l is None,
         "jobs=2 无已删任务", f"jobs={cjobs} deleted_present={c_l is not None}")

    # ================= G. 云端宕机 → 上行报错 → 恢复重试追平 =================
    print("--- G 云端宕机与恢复 ---", flush=True)
    cloud.stop()
    c2.post("/api/test-runs/scan", {"sn": SN_DOWN, "script_id": run2})
    st_down = do_run(c2, SN_DOWN, run2)
    sync_term(c2)
    h_n = wait_until(lambda: (lambda r: r if isinstance(r, dict) and r.get("reports", {}).get("count") == 6 else None)(
        ha.get("/api/hub/overview")[1]), timeout=45)
    case("云端宕机期间新测试照常到 Hub（存活报告 5→6）", st_down.get("status") == "PASS" and h_n is not None,
         "Hub reports=6", f"{h_n and h_n.get('reports', {}).get('count')}")

    ha.post("/api/hub/uplink/sync")
    time.sleep(2)
    _, ups = ha.get("/api/hub/uplink")
    case("上行失败可见（last_error 非空 + 队列积压）",
         isinstance(ups, dict) and bool(ups.get("last_error")) and ups.get("pending_total", 0) > 0,
         "last_error非空 pending>0", f"err={str(ups.get('last_error'))[:80]} pending={ups.get('pending_total')}")

    cloud.start()
    ca = C(cloud.base_url, MODULE, routes=CLOUD_ROUTES)
    ca.login("admin", "admin123")
    st_rec = uplink_sync_wait(timeout=120)
    case("云端恢复后重试/补传自动追平（pending=0 unsynced=0）", st_rec is not None,
         "追平", f"pending={st_rec and st_rec.get('pending_total')} unsynced={st_rec and st_rec.get('reports_unsynced')}")
    _, cov2 = ca.get("/api/hub/overview")
    _, hov2 = ha.get("/api/hub/overview")
    c6 = (cov2.get("by_site", {}).get("sd-site", {}) if isinstance(cov2, dict) else {}).get("reports", {}).get("count")
    case("宕机期间数据零丢失（Cloud 报告数追到 6=Hub）", c6 == 6 and c6 == hov2.get("reports", {}).get("count"),
         "6=6", f"cloud={c6} hub={hov2.get('reports', {}).get('count')}")

    # ================= H. 增量不重不漏 =================
    print("--- H 增量不重不漏 ---", flush=True)
    _, cov3 = ca.get("/api/hub/overview")
    base_n = cov3.get("totals", {}).get("reports", 0)
    c1.post("/api/test-runs/scan", {"sn": SN_INC, "script_id": run1})
    st_inc = do_run(c1, SN_INC, run1)
    sync_term(c1)
    uplink_sync_wait(timeout=90)
    _, cov4 = ca.get("/api/hub/overview")
    n4 = cov4.get("totals", {}).get("reports", 0)
    case("新增一次测试→Cloud 报告数恰好 +1", st_inc.get("status") == "PASS" and n4 == base_n + 1,
         f"{base_n}→{base_n + 1}", f"{base_n}→{n4}")
    _, hd2 = ha.get("/api/hub/dashboard?range=today")
    _, cd2 = ca.get("/api/hub/dashboard?range=today&site=sd-site")
    case("增量后看板 tests Hub==Cloud（=7）",
         hd2.get("kpis", {}).get("tests") == cd2.get("kpis", {}).get("tests") == 7,
         "7=7", f"hub={hd2.get('kpis', {}).get('tests')} cloud={cd2.get('kpis', {}).get('tests')}")

    for _ in range(3):
        ha.post("/api/hub/uplink/sync")
        time.sleep(1)
    _, cov5 = ca.get("/api/hub/overview")
    _, ups5 = ha.get("/api/hub/uplink")
    case("重复上行幂等（报告数不变，pending=0，无重复）",
         cov5.get("totals", {}).get("reports") == n4 and ups5.get("pending_total") == 0,
         f"reports={n4} pending0", f"reports={cov5.get('totals', {}).get('reports')} pending={ups5.get('pending_total')}")
    case("主数据 revision 跳过（cursor==latest 稳定，不重复推送）",
         ups5.get("master_cursor") == ups5.get("master_latest") and ups5.get("master_latest", 0) > 0,
         "cursor==latest", f"{ups5.get('master_cursor')}/{ups5.get('master_latest')}")

    # ================= I. 审计数据面 =================
    print("--- I 审计数据面 ---", flush=True)
    anon_t2 = C(t2.base_url, MODULE)
    s_bad, _ = anon_t2.login("admin", "wrong-password")
    case("t2 登录失败留审计（401/422）", s_bad in (401, 422), "401/422", f"{s_bad}")
    s_pc, _ = c2.post("/api/auth/password", {"current_password": "admin123", "new_password": "SdPass12345"})
    c2.login("admin", "SdPass12345")
    s_pc2, _ = c2.post("/api/auth/password", {"current_password": "SdPass12345", "new_password": "admin123"})
    c2.login("admin", "admin123")
    case("t2 修改密码并改回（审计动作产生）", s_pc == 200 and s_pc2 == 200, "200×2", f"{s_pc}/{s_pc2}")
    # v0.14 起终端账号随主数据同步：t2 上改 admin 密码，t1 长轮询拉到这条账号变更后本机 admin 的会话版本
    # 跟着变，t1 上在此之前登录的 c1 立刻失效（令牌里的 session_version 对不上），密码改回也不会恢复。
    # 这是设计行为：先断言下来，再给 c1 重新登录——不重新登录的话后面读 t1 全是 401
    s_old, _ = wait_until(lambda: (lambda r: r if r[0] == 401 else None)(c1.get("/api/hub/status")),
                          timeout=20, interval=0.5) or (None, None)
    case("账号同步：t2 改 admin 密码后，t1 上同一账号的旧会话失效（401）", s_old == 401, "401", f"{s_old}")
    # 等 t1 同步到「已改回」的版本（能重新登录）再继续；落地前的尝试只会多留几条「登录失败」审计
    s_rl = wait_until(lambda: (lambda r: r[0] if r[0] == 200 else None)(c1.login("admin", "admin123")),
                      timeout=30, interval=1.0)
    case("密码改回后 t1 同步到新版本，admin 重新登录成功", s_rl == 200, "200", f"{s_rl}")

    _, a1 = c1.get("/api/audit-logs?limit=1")
    _, a2 = c2.get("/api/audit-logs?limit=1")
    tot1, tot2 = a1.get("total", 0), a2.get("total", 0)
    sync_term(c1)
    sync_term(c2)

    def audit_match():
        # 审计中间件后置写入：终端总数可能在快照后微增，逐次重读终端真值再与 Hub 比对（只读不产生新审计）
        _, x1 = c1.get("/api/audit-logs?limit=1")
        _, x2 = c2.get("/api/audit-logs?limit=1")
        n1, n2 = x1.get("total", 0), x2.get("total", 0)
        _, b = ha.get("/api/hub/stats/audit?range=today&source=terminal&logins=true&limit=1")
        if isinstance(b, dict) and b.get("summary", {}).get("events") == n1 + n2:
            bst = {x["station_code"]: x["count"] for x in b.get("by_station", [])}
            if bst.get("SD-E1") == n1 and bst.get("SD-E2") == n2:
                return b, n1, n2
        return None
    ab2r = wait_until(audit_match, timeout=90)
    ab2, tot1, tot2 = ab2r if ab2r else ({}, tot1, tot2)
    case("Hub 终端审计总数=两终端审计之和（含登录，逐站光标补传）", ab2r is not None,
         f"{tot1}+{tot2}={tot1 + tot2}",
         f"{ab2.get('summary', {}).get('events') if ab2r else '超时'}（t1={tot1} t2={tot2}）")
    bst_a = {x["station_code"]: x["count"] for x in ab2.get("by_station", [])}
    vals("Hub 审计按工站精确（SD-E1/SD-E2 各自相等）", [
        ("E1", tot1, bst_a.get("SD-E1")), ("E2", tot2, bst_a.get("SD-E2")),
    ])
    case("登录失败计入 failed（≥1）", ab2.get("summary", {}).get("failed", 0) >= 1,
         "failed≥1", f"{ab2.get('summary', {}).get('failed')}")

    # ================= J. 端到端追溯（Hub 与 Cloud 同 SN 全记录） =================
    print("--- J 端到端追溯 ---", flush=True)
    uplink_sync_wait(timeout=90)

    def trace_summary(client, sn, site=""):
        url = f"/api/hub/sn/{q(sn)}" + (f"?site={site}" if site else "")
        s, b = client.get(url)
        if s == 200 and isinstance(b, dict) and b.get("sites"):
            return b["sites"][0]
        return None
    htr = wait_until(lambda: trace_summary(ha, SN_TRACE), timeout=45)
    hsm = (htr or {}).get("summary", {})
    hstations = sorted({x.get("station_code") for x in (htr or {}).get("tests", [])})
    vals("Hub SN_TRACE 全链路追溯（双终端报告2+扫码2+烧录2+老化2台6轮）", [
        ("tests", 2, hsm.get("tests")), ("passed", 2, hsm.get("passed")), ("scans", 2, hsm.get("scans")),
        ("flash", 2, hsm.get("flash")), ("aging_units", 2, hsm.get("aging_units")), ("aging_cycles", 6, hsm.get("aging_cycles")),
    ])
    case("Hub 追溯报告来自两个工站", hstations == ["SD-E1", "SD-E2"], "SD-E1+SD-E2", str(hstations))

    ctr = wait_until(lambda: (lambda x: x if x and x.get("summary", {}).get("tests") == 2 else None)(
        trace_summary(ca, SN_TRACE, "sd-site")), timeout=60)
    csm = (ctr or {}).get("summary", {})
    vals("Cloud SN_TRACE 追溯与 Hub 一致（2测/2扫/2烧/2台6轮）", [
        ("tests", hsm.get("tests"), csm.get("tests")), ("scans", hsm.get("scans"), csm.get("scans")),
        ("flash", hsm.get("flash"), csm.get("flash")), ("aging_units", hsm.get("aging_units"), csm.get("aging_units")),
        ("aging_cycles", hsm.get("aging_cycles"), csm.get("aging_cycles")),
    ])
    ctr2 = trace_summary(ca, SN_CROSS, "sd-site")
    case("Cloud 跨站同 SN 首绑型号一致（MDL-SD1）", ctr2 is not None and ctr2.get("product_model") == "MDL-SD1",
         "MDL-SD1", f"{ctr2 and ctr2.get('product_model')}")
    hta = trace_summary(ha, SN_A)
    cta = trace_summary(ca, SN_A, "sd-site")
    h_scans = (hta or {}).get("summary", {}).get("scans")
    c_scans = (cta or {}).get("summary", {}).get("scans")
    h_blocked = (hta or {}).get("summary", {}).get("scans_blocked")
    case("SN_A 放行+拦截扫码双端可追溯（2 事件 1 拦截，Hub==Cloud）",
         h_scans == 2 and h_blocked == 1 and c_scans == 2 and (cta or {}).get("summary", {}).get("scans_blocked") == 1,
         "scans2 blocked1 双端", f"hub={h_scans}/{h_blocked} cloud={c_scans}/{(cta or {}).get('summary', {}).get('scans_blocked')}")

    # ================= K. 边界与受控重放（边界虚拟站 SD-EB，真实 token 直注） =================
    print("--- K 边界与受控重放 ---", flush=True)
    s, ebc = ha.post("/api/hub/enrollment/codes", {"station_code": "SD-EB", "note": "边界", "days": 3})
    s2, eb2 = anon_hub.post("/api/v1/enroll", {"code": ebc.get("enroll_code"), "station_code": "SD-EB",
                                               "device_id": "sddevbound01", "app_version": "0.9.0", "name": "边界虚拟终端"})
    eb_token = eb2.get("token") if isinstance(eb2, dict) else None
    case("边界虚拟终端 SD-EB 接入取 token", s == 201 and s2 == 200 and bool(eb_token), "201/200 token", f"{s}/{s2}")
    eb = bearer(hub.base_url, eb_token) if eb_token else None

    if eb:
        known_case("边界：老化缺 job.id → 422（非 500）",
                   eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-b1", "job": {}, "channels": [], "cycles": []}),
                   None, "缺少老化任务 id")
        known_case("边界：老化 seq 非整数 → 422（非 500）",
                   eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-b2", "seq": "abc",
                                                    "job": {"id": "SD-NOJOB", "name": "x"}, "channels": [], "cycles": []}),
                   None, "seq")
        known_case("边界：老化 channel_no='abc' → 422（第一轮 BUG-07 不复现）",
                   eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-b3",
                                                    "job": {"id": "SD-NOJOB", "name": "x"},
                                                    "channels": [{"channel_no": "abc", "status": "IDLE"}], "cycles": []}),
                   "aging_channel_abc")
        known_case("边界：烧录 records=5 → 422（第一轮 BUG-05 不复现）",
                   eb.post("/api/v1/ingest/flash", {"station": "SD-EB", "batch_id": "sd-b4", "records": 5}),
                   "flash_records_int")
        known_case("边界：烧录 job.id='abc' → 422（第一轮 BUG-06 不复现）",
                   eb.post("/api/v1/ingest/flash", {"station": "SD-EB", "batch_id": "sd-b5", "records": [], "job": {"id": "abc"}}),
                   "flash_job_id_abc")
        s, b = eb.post("/api/v1/ingest/flash", {"batch_id": "sd-b6", "records": []})
        case("边界：烧录缺 station → 回退设备工站（200，非 500）", s == 200 and isinstance(b, dict) and b.get("ok"),
             "200 ok（回退 SD-EB）", f"{s} {b}")
        known_case("边界：审计 records=5 → 422（第一轮 BUG-04 不复现）",
                   eb.post("/api/v1/ingest/audit", {"station": "SD-EB", "batch_id": "sd-b7", "records": 5}),
                   "audit_records_int")
        known_case("边界：扫码 events=5 → 422（第一轮 BUG-02 不复现）",
                   eb.post("/api/v1/ingest/scan", {"station": "SD-EB", "batch_id": "sd-b8", "events": 5}),
                   "scan_events_int")
        known_case("边界：扫码 events[0].id='abc' → 422（第一轮 BUG-03 不复现）",
                   eb.post("/api/v1/ingest/scan", {"station": "SD-EB", "batch_id": "sd-b9", "events": [{"id": "abc", "sn": "X"}]}),
                   "scan_id_abc")
        known_case("边界：run.flow_version='abc' → 422（第一轮 BUG-01 不复现）",
                   eb.post("/api/v1/ingest/run", {"station": "SD-EB", "batch_id": "sd-b10",
                                                  "run": {"id": "run-sd-bound", "station": "SD-EB", "sn": "SN-BOUND",
                                                          "flow_uid": "f", "flow_version": "abc", "status": "PASS"},
                                                  "report": {"report_no": "RPT-SD-BOUND", "status": "PASS", "report_json": {}}}),
                   "run_flow_version")

        # 受控重放 1：烧录任务快照 seq 乱序防护（旧 RUNNING 晚到不得覆盖新 OK）
        now_ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        s1, _ = eb.post("/api/v1/ingest/flash", {"station": "SD-EB", "batch_id": "sd-flash-new", "seq": 50, "records": [],
                                                 "job": {"id": 990001, "status": "OK", "progress": 100, "backend": "simulator",
                                                         "firmware_name": "sd_fw_a.bin", "sn": SN_F1, "target": "CHIP-A",
                                                         "duration_ms": 100, "created_at": now_ts, "started_at": now_ts,
                                                         "finished_at": now_ts}})
        s2, _ = eb.post("/api/v1/ingest/flash", {"station": "SD-EB", "batch_id": "sd-flash-old", "seq": 30, "records": [],
                                                 "job": {"id": 990001, "status": "RUNNING", "progress": 40, "backend": "simulator",
                                                         "firmware_name": "sd_fw_a.bin", "sn": SN_F1, "target": "CHIP-A"}})
        _, fbs = ha.get("/api/hub/stats/flash?range=today&station=SD-EB")
        bstt = {x.get("status"): x.get("count") for x in (fbs.get("by_status", []) if isinstance(fbs, dict) else [])}
        case("烧录快照 seq 乱序防护：旧 RUNNING 晚到被丢弃（OK 保持）",
             s1 == 200 and s2 == 200 and bstt.get("OK") == 1 and "RUNNING" not in bstt,
             "OK=1 无 RUNNING", f"{s1}/{s2} by_status={bstt}")

        # 受控重放 2：老化墓碑拒收晚到轮次
        eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-aging-state", "seq": 10,
                                         "job": {"id": "SD-GONE", "name": "已删任务"}, "channels": [], "cycles": []})
        eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-aging-del", "seq": 11, "deleted": True,
                                         "job": {"id": "SD-GONE", "name": "已删任务"}, "channels": [], "cycles": []})
        s3, b3 = eb.post("/api/v1/ingest/aging", {"station": "SD-EB", "batch_id": "sd-aging-late", "seq": 12,
                                                  "job": {"id": "SD-GONE", "name": "已删任务"}, "channels": [],
                                                  "cycles": [{"id": 990101, "job_id": "SD-GONE", "channel_no": 1, "cycle_no": 1,
                                                              "status": "PASS", "sn": SN_L}]})
        s4, _ = hub_metrics("SD-EB", "SD-GONE", 1)
        case("老化墓碑：晚到轮次被拒收（dropped≥1，metrics 404）",
             s3 == 200 and isinstance(b3, dict) and b3.get("dropped", 0) >= 1 and s4 == 404,
             "dropped≥1 + 404", f"{s3} dropped={b3.get('dropped') if isinstance(b3, dict) else '?'} metrics={s4}")

        # 受控重放 3：审计重复批次幂等（同 batch 同 local_id 重发不产生重复行）
        rec = {"id": 990201, "username": "admin", "role": "admin", "action": "report.delete",
               "target": "RPT-X", "created_at": now_ts, "status_code": 200, "success": True, "detail": {}}
        p = {"station": "SD-EB", "batch_id": "sd-audit-dup", "records": [rec]}
        eb.post("/api/v1/ingest/audit", p)
        eb.post("/api/v1/ingest/audit", p)
        def eb_audit():
            _, b = ha.get("/api/hub/stats/audit?range=today&source=terminal&logins=true&limit=1")
            entry = next((x for x in (b.get("by_station", []) if isinstance(b, dict) else []) if x["station_code"] == "SD-EB"), None)
            return entry
        ea = wait_until(eb_audit, timeout=45)
        case("审计重复批次幂等（重发后 SD-EB 仍 1 条）", ea is not None and ea.get("count") == 1,
             "count=1", f"{ea}")

    # ================= L. 终态全链路一致性 =================
    print("--- L 终态一致性 ---", flush=True)
    st_fin = uplink_sync_wait(timeout=120)
    case("终态上行追平（边界数据后 pending=0 unsynced=0）", st_fin is not None,
         "追平", f"pending={st_fin and st_fin.get('pending_total')} unsynced={st_fin and st_fin.get('reports_unsynced')}")
    _, hovf = ha.get("/api/hub/overview")
    def final_match():
        _, hovf_now = ha.get("/api/hub/overview")
        _, covf = ca.get("/api/hub/overview")
        # 云端只有会上报的实体（固件、终端账号不上云）：主数据版本拿 Hub「会上报的那部分」的最新版本比，
        # 即上行状态里的 master_latest（与游标同口径）
        _, ups_now = ha.get("/api/hub/uplink")
        sitef = (covf.get("by_site", {}) if isinstance(covf, dict) else {}).get("sd-site")
        if not sitef or not isinstance(ups_now, dict):
            return None
        if sitef.get("reports", {}).get("count") != hovf_now.get("reports", {}).get("count"):
            return None
        if any(sitef.get(k) != hovf_now.get(k) for k in ("runs", "flash_records", "aging_cycles", "audit_logs")):
            return None
        if sitef.get("master", {}).get("latest_revision") != ups_now.get("master_latest"):
            return None
        return (covf, hovf_now)
    matched_f = wait_until(final_match, timeout=90)
    covf, hovf = matched_f if matched_f else ({}, hovf)
    _, ups_f = ha.get("/api/hub/uplink")
    sitef = (covf.get("by_site", {}) if covf else {}).get("sd-site", {})
    vals("终态 Cloud==Hub（报告/运行/老化/烧录/审计/主数据版本 全一致）", [
        ("reports", hovf.get("reports", {}).get("count"), sitef.get("reports", {}).get("count")),
        ("runs", hovf.get("runs"), sitef.get("runs")),
        ("aging_cycles", hovf.get("aging_cycles"), sitef.get("aging_cycles")),
        ("flash_records", hovf.get("flash_records"), sitef.get("flash_records")),
        ("audit_logs", hovf.get("audit_logs"), sitef.get("audit_logs")),
        ("master_rev(会上报部分)", ups_f.get("master_latest") if isinstance(ups_f, dict) else None,
         sitef.get("master", {}).get("latest_revision")),
    ])


if __name__ == "__main__":
    sys.exit(main())