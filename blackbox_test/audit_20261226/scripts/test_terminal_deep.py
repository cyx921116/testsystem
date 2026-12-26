# -*- coding: utf-8 -*-
"""黑盒测试驱动（第二轮）：终端侧深度业务流程正确性。

主题：工位策略联动 / 产品+工站绑定 / 复测矩阵 / 变量与数据流 / 重试超时 /
报告快照不可变 / MES 自动上传 / 中断恢复 / 备份恢复 CLI / 调试深度 / 交互深度 / 导出一致性。
只用 HTTP + 模拟数据（内置仿真器 / 虚拟设备 / 虚拟 MES / 本地 TCP 记录器），不用 pytest，不改源码。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_terminal_deep.py
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bb_common import BB_DIR, ENVS_DIR, PY, REPO, RESULTS_DIR, Client, Env, Recorder, unique_sn  # noqa: E402
from sandbox import FAILING_FLOW, SIMULATOR_FLOW  # noqa: E402

MODULE = "terminal_deep"
PORT, DEVICE_PORT, MES_PORT = 8835, 8755, 8765
REC_PORT = 8775  # 本地 TCP 记录器：验证 input.send_data 模板替换后实际下发的字节

for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
    p = RESULTS_DIR / name
    if p.exists():
        p.unlink()
shutil.rmtree(ENVS_DIR / MODULE, ignore_errors=True)

rec = Recorder(MODULE)
COUNTS = {"total": 0, "pass": 0, "fail": 0, "boundary": 0}
FAILS: list[str] = []
BUGS: dict[str, dict] = {}


def case(title, cond, expected, actual, *, boundary=False, bug=None, severity=""):
    COUNTS["total"] += 1
    cid = f"TD-{COUNTS['total']:03d}"
    ok = rec.case(cid, title, expected=expected, actual=actual, passed=bool(cond),
                  boundary=boundary, bug=bug, severity=severity)
    COUNTS["pass" if ok else "fail"] += 1
    if boundary:
        COUNTS["boundary"] += 1
    if not ok:
        FAILS.append(f"{cid} {title} | 期望: {expected} | 实际: {actual}")
    return ok


def bug_dict(bid, summary, root_cause, location, reproduce, severity, suggestion):
    d = {"id": bid, "summary": summary, "root_cause": root_cause, "location": location,
         "reproduce": reproduce, "severity": severity, "suggestion": suggestion}
    BUGS[bid] = d
    return d


def detail(body):
    if isinstance(body, dict):
        return str(body.get("detail", body))[:200]
    return str(body)[:200]


# ---- 流程构造 ----
def step(sid, actions, protocol="simulator", **kw):
    base = {"id": sid, "name": sid, "protocol": protocol, "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions}
    base.update(kw)
    return base


def req(data, save=None):
    a = {"type": "request", "data": data}
    if save:
        a["save_as"] = save
    return a


def setv(var, val):
    return {"type": "set", "variable": var, "value": val}


def asrt(actual, op, expected="__none__"):
    a = {"type": "assert", "actual": actual, "operator": op}
    if expected != "__none__":
        a["expected"] = expected
    return a


def v1(name, steps, variables=None, **extra):
    return {"schema_version": 1, "name": name, "product_model": "DEMO-100",
            "variables": variables or {}, "steps": steps, **extra}


def tnode(nid, actions, protocol="simulator", **kw):
    base = {"type": "test", "id": nid, "name": nid, "protocol": protocol,
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop", "actions": actions}
    base.update(kw)
    return base


def v2(name, steps, variables=None, subflows=None, **extra):
    return {"schema_version": 2, "name": name, "product_model": "DEMO-100",
            "variables": variables or {}, "subflows": subflows or {}, "steps": steps, **extra}


# ---- 本地 TCP 记录器（只收不回，验证 send_data 实际下发内容） ----
REC_DATA: list[bytes] = []


def rec_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", REC_PORT))
    srv.listen(8)

    def serve(conn):
        with conn:
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                REC_DATA.append(chunk)

    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


def restart_process(env: Env, wait=60):
    """同数据目录重启服务进程（复用已启动的虚拟设备/MES）。"""
    envv = {**os.environ, "TESTSYSTEM_DATA_DIR": str(env.data_dir), "TESTSYSTEM_PORT": str(env.port),
            "TESTSYSTEM_HOST": "127.0.0.1", "PYTHONUNBUFFERED": "1"}
    env._log_fh = open(env.log_path, "a", encoding="utf-8")
    env.process = subprocess.Popen([PY, "src/main.py"], cwd=str(REPO), env=envv,
                                   stdout=env._log_fh, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if env.process.poll() is not None:
            raise RuntimeError(f"重启失败，日志 {env.log_path}")
        try:
            with urllib.request.urlopen(f"{env.base_url}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("重启后服务未就绪")


def main():
    threading.Thread(target=rec_server, daemon=True).start()
    env = Env(MODULE, PORT, DEVICE_PORT, MES_PORT).start()
    C = Client(env.base_url, MODULE)
    try:
        run_all(env, C)
    finally:
        env.stop()
    print("\n========== 汇总 ==========")
    print(f"用例 {COUNTS['total']}  通过 {COUNTS['pass']}  失败 {COUNTS['fail']}  边界 {COUNTS['boundary']}")
    if FAILS:
        print("失败用例：")
        for f in FAILS:
            print("  " + f)
    if BUGS:
        print("缺陷清单：")
        for bid, d in BUGS.items():
            print(f"[{bid}] ({d['severity']}) {d['summary']} @ {d['location']}")


def run_all(env: Env, C: Client):
    st, body = C.login("admin", "admin123")
    assert st == 200, f"登录失败 {body}"

    # ---------- 准备 ----------
    _, items, _ = C.get("/api/protocols")
    defaults = {i["name"]: i["config"] for i in items if i["builtin"]}

    def mk_comm(protocol, label, config):
        s, b, _ = C.post("/api/protocols", {"protocol": protocol, "label": label})
        assert s == 201, f"建通讯项失败 {b}"
        C.put(f"/api/protocols/{b['name']}", {"config": config})
        return b["name"]

    sim_fast = mk_comm("simulator", "TD-快仿真", {**defaults["simulator"], "latency_ms": 5,
                       "responses": {"AT+VOLTAGE?": 12.3, "AT+READ?": "V=12.34;I=0.56"},
                       "values": {"registers": [100, 200, 300]}})
    sim_bad_cfg = {**defaults["simulator"], "latency_ms": 5, "responses": {"AT+VOLTAGE?": 9.9}}
    sim_bad = mk_comm("simulator", "TD-坏仿真", sim_bad_cfg)
    sim_slow = mk_comm("simulator", "TD-慢仿真", {**defaults["simulator"], "latency_ms": 400})
    rec_comm = mk_comm("tcp", "TD-记录器", {**defaults["tcp"], "host": "127.0.0.1", "port": REC_PORT,
                                            "timeout_ms": 1500, "allow_shared": True})

    def mk_flow(definition):
        s, b, _ = C.post("/api/scripts", {"definition": definition})
        assert s == 201, f"建流程失败 {s}: {detail(b)}"
        return b["id"]

    def sim_named(base, name, **extra):
        d = copy.deepcopy(base)
        d["name"] = name
        for s in d["steps"]:
            s["comm"] = sim_fast
        d.update(extra)
        return d

    # 主数据：同步模拟器（DEMO-100 / STATION-01..20），再建本地产品
    C.post("/api/mes/sync", {"target": "both"})
    C.post("/api/mes/products", {"code": "TD-P-A", "name": "TD产品A", "spec": "A-1"})
    C.post("/api/mes/products", {"code": "TD-P-B", "name": "TD产品B", "spec": "B-1"})

    flow_pass = mk_flow(sim_named(SIMULATOR_FLOW, "TD-通用合格"))
    flow_snap = mk_flow(sim_named(SIMULATOR_FLOW, "TD-快照原始"))
    flow_fail = mk_flow(sim_named(FAILING_FLOW, "TD-必失败默认"))
    flow_fail0 = mk_flow(sim_named(FAILING_FLOW, "TD-必失败0", max_retests=0))
    flow_fail1 = mk_flow(sim_named(FAILING_FLOW, "TD-必失败1", max_retests=1))
    var_def = v1("TD-先坏后好", [step("volt", [req("AT+VOLTAGE?", "v"), asrt("${v}", "between", [11.0, 13.0])],
                                     comm=sim_bad)])
    flow_var = mk_flow(var_def)
    cf_def = v1("TD-人工确认", [step("cf", [{"type": "confirm", "message": "请确认"}], timeout_ms=500),
                                step("st", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_fast)])
    flow_confirm = mk_flow(cf_def)
    flow_long = mk_flow(v1("TD-长运行", [step("wait", [{"type": "sleep", "duration_ms": 8000}], timeout_ms=10000),
                                       step("st", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_fast)]))
    flow_slow = mk_flow(v1("TD-慢超时", [step("slow", [req("AT+VOLTAGE?", "v")], comm=sim_slow, timeout_ms=150, retries=2)]))
    flow_retry_print = mk_flow(v1("TD-重试打印", [step("rp", [{"type": "print", "label": "次", "value": "x"},
                                                              asrt("${nope}", "equals", 1)], retries=2)]))
    flow_cont3 = mk_flow(v1("TD-失败继续3", [
        step("a", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_fast),
        step("b", [asrt("${x}", "equals", 1)], on_fail="continue"),
        step("c", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_fast)], variables={"x": 0}))
    flow_cr = mk_flow(v1("TD-确认重试", [step("cr", [{"type": "confirm", "message": "限时确认", "timeout_ms": 1500}], retries=1)]))
    flow_ct = mk_flow(v1("TD-确认超时", [step("ct", [{"type": "confirm", "message": "x", "timeout_ms": 1}])]))
    flow_isend = mk_flow(v1("TD-输入下发", [step("cal", [
        {"type": "input", "message": "输入校准值", "variable": "cal", "min": 0, "max": 100, "send_data": "AT+CAL=${cal}"},
        asrt("${cal}", "between", [0, 100])], protocol="tcp", comm=rec_comm)]))
    flow_ctpl = mk_flow(v1("TD-确认模板", [step("tpl", [req("AT+VOLTAGE?", "voltage"),
                                                        {"type": "confirm", "message": "电压 ${voltage} V 请确认"}], comm=sim_fast)]))
    flow_dbg = mk_flow(v1("TD-调试三步", [
        step("s1", [req("AT+VOLTAGE?", "voltage"), asrt("${voltage}", "between", [11, 13])], comm=sim_fast),
        step("s2", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_fast),
        step("s3", [{"type": "print", "label": "SN", "value": "${sn}"}], comm=sim_fast)]))
    # 绑定流程
    fa1 = mk_flow({**sim_named(SIMULATOR_FLOW, "TD-A工站1"), "product_model": "TD-P-A", "station_code": "STATION-01"})
    fa2 = mk_flow({**sim_named(SIMULATOR_FLOW, "TD-A工站2"), "product_model": "TD-P-A", "station_code": "STATION-02"})
    fb1 = mk_flow({**sim_named(SIMULATOR_FLOW, "TD-B不限"), "product_model": "TD-P-B"})
    # v2 数据流
    flow_extract = mk_flow(v1("TD-提数链路", [step("ex", [
        req("AT+READ?", "raw"),
        {"type": "extract", "source": "${raw}", "pattern": "V=([0-9.]+)", "variable": "volt"},
        {"type": "print", "label": "电压", "value": "${volt}"},
        asrt("${volt}", "equals", 12.34)], comm=sim_fast)]))
    flow_regs = mk_flow(v1("TD-寄存器", [step("rg", [
        {"type": "execute", "operation": "registers", "params": {}, "save_as": "regs"},
        asrt("${regs.1}", "equals", 200),
        {"type": "print", "label": "寄存器", "value": "${regs}"}], comm=sim_fast)]))
    flow_last = mk_flow(v1("TD-LastResp", [
        step("a", [req("AT+SELFTEST?")], comm=sim_fast),
        step("b", [asrt("${last_response}", "equals", "PASS"), setv("keep", "${last_response}")], comm=sim_fast),
        step("c", [{"type": "print", "label": "留存", "value": "${keep}"}], comm=sim_fast)]))
    flow_sub = mk_flow(v2("TD-子流程输出", [
        {"type": "subflow", "id": "call_x", "name": "调用", "subflow": "calc", "inputs": {"k": "${sn}"}, "on_fail": "stop"},
        tnode("after", [asrt("${subflows.call_x.result}", "equals", 42), asrt("${subflows.call_x.k}", "equals", "${sn}")],
              comm=sim_fast)],
        subflows={"calc": {"name": "计算", "steps": [tnode("sub_set", [setv("result", 42)], comm=sim_fast)]}}))
    flow_par = mk_flow(v2("TD-并行输出", [
        {"type": "parallel", "id": "pa", "name": "并行", "max_workers": 2, "on_fail": "stop", "branches": [
            {"id": "b0", "name": "B0", "steps": [tnode("t0", [setv("v", 7), asrt("${v}", "equals", 7)], comm=sim_fast)]},
            {"id": "b1", "name": "B1", "steps": [tnode("t1", [setv("v", 9), asrt("${v}", "equals", 9)], comm=sim_fast)]}]},
        tnode("after", [asrt("${branches.b0.v}", "equals", 7), asrt("${branches.b1.v}", "equals", 9),
                        asrt("${v}", "equals", 0)], comm=sim_fast)], variables={"v": 0}))
    cond_steps = [{"type": "condition", "id": "gate", "name": "门", "on_fail": "stop",
                   "condition": {"actual": "${g}", "operator": "equals", "expected": 1},
                   "then": [tnode("t_then", [setv("m", "T"), asrt("${m}", "equals", "T")], comm=sim_fast)],
                   "else": [tnode("t_else", [setv("m", "F"), asrt("${m}", "equals", "F")], comm=sim_fast)]}]
    flow_cond_t = mk_flow(v2("TD-条件真", cond_steps, variables={"g": 1}))
    flow_cond_f = mk_flow(v2("TD-条件假", copy.deepcopy(cond_steps), variables={"g": 0}))
    flow_loop = mk_flow(v2("TD-While计数", [
        {"type": "loop", "id": "wl", "name": "循环", "mode": "while",
         "condition": {"actual": "${iteration}", "operator": "lte", "expected": 4},
         "max_iterations": 10, "break_on_fail": True, "on_fail": "stop",
         "steps": [tnode("inner", [setv("seen", "${iteration}"), {"type": "print", "label": "轮", "value": "${iteration}"},
                                   asrt("${iteration}", "gte", 1)], comm=sim_fast)]},
        tnode("after", [asrt("${seen}", "equals", 4)], comm=sim_fast)]))
    flow_pabort = mk_flow(v2("TD-并行终止", [
        {"type": "parallel", "id": "pa", "name": "并行", "max_workers": 2, "on_fail": "stop", "branches": [
            {"id": "b0", "name": "B0", "steps": [tnode("c0", [{"type": "confirm", "message": "分支0确认"}], comm=sim_fast)]},
            {"id": "b1", "name": "B1", "steps": [tnode("c1", [{"type": "confirm", "message": "分支1确认"}], comm=sim_fast)]}]}]))

    # ---- helpers ----
    def scan(sn, fid, station=None):
        p = {"sn": sn, "script_id": fid}
        if station:
            p["station"] = station
        return C.post("/api/test-runs/scan", p)

    def start(sn, fid, station=None, debug=None):
        p = {"sn": sn, "script_id": fid}
        if station:
            p["station"] = station
        if debug is not None:
            p["debug"] = debug
        return C.post("/api/test-runs", p)

    def do_run(sn, fid, station=None):
        scan(sn, fid, station)
        s, b, _ = start(sn, fid, station)
        assert s == 201, f"开始失败 {s}: {detail(b)}"
        return C.wait_run(b["id"], timeout=40)

    def wait_popup(rid, timeout=15, n=1):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state, _ = C.get(f"/api/test-runs/{rid}")
            if len(state.get("interactions") or []) >= n or state.get("status") != "RUNNING":
                return state
            time.sleep(0.05)
        raise TimeoutError(f"{rid} 未弹交互")

    def wait_debug(rid, paused_at=None, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state, _ = C.get(f"/api/test-runs/{rid}")
            dbg = state.get("debug") or {}
            if state.get("status") != "RUNNING":
                return state
            if dbg.get("paused") and (paused_at is None or dbg.get("paused_at") == paused_at):
                return state
            time.sleep(0.05)
        raise TimeoutError(f"{rid} 未到暂停点 {paused_at}")

    def interact(rid, iid, action, value=None):
        p = {"interaction_id": iid, "action": action}
        if value is not None:
            p["value"] = value
        return C.post(f"/api/test-runs/{rid}/interaction", p)

    def abort_run(rid):
        state = wait_popup(rid)
        for it in state.get("interactions", []):
            interact(rid, it["id"], "abort")
        return C.wait_run(rid, timeout=15)

    def mes_config(**over):
        _, cfg, _ = C.get("/api/mes/config")
        return C.put("/api/mes/config", {"config": {**cfg, **over}})

    def report_of(state):
        _, rep, _ = C.get(f"/api/reports/{state.get('report_id')}")
        return rep

    # ================= 1. 工位策略联动 =================
    print("--- 1 工位策略 ---", flush=True)
    s, b, _ = C.put("/api/settings", {"auto_start": True})
    case("PUT settings auto_start=true 持久化", s == 200 and b.get("auto_start") is True,
         "200 GET/返回 auto_start=true", f"{s} auto_start={b.get('auto_start')}")
    sn = unique_sn("TDA")
    s, b, _ = scan(sn, flow_pass)
    _, active, _ = C.get("/api/test-runs/active")
    _, lst, _ = C.get(f"/api/reports?sn={sn}")
    case("auto_start 触发方式：scan 本身不建 run（源码确认为前端触发 ProductionPage.vue:375）",
         s == 200 and b.get("can_start") is True and active == [] and lst.get("total") == 0,
         "scan 200 can_start=true，active=[] 报告 0（后端不自动建 run）",
         f"scan={s} active={len(active)} 报告={lst.get('total')}")
    s, b, _ = start(sn, flow_pass)
    state = C.wait_run(b["id"]) if s == 201 else {}
    case("扫码即测（模拟前端 auto_start 行为：scan 通过后立即 POST）全链路 PASS",
         s == 201 and state.get("status") == "PASS" and state.get("report_id"),
         "201 → PASS + 报告", f"{s} → {state.get('status')}")
    C.put("/api/settings", {"auto_start": False})

    sn1, sn2 = unique_sn("TDP"), unique_sn("TDP")
    scan(sn1, flow_confirm)
    s, r1, _ = start(sn1, flow_confirm)
    wait_popup(r1["id"])
    C.put("/api/settings", {"max_parallel_tests": 1})
    s2, b2, _ = start(sn2, flow_confirm, station="STATION-02")
    s3, b3, _ = scan(sn2, flow_confirm, station="STATION-02")
    case("max_parallel_tests=1：第二个并发 run 被拒（POST 409 / scan 拒绝）",
         s2 == 409 and "最大并行测试数" in detail(b2) and b3.get("can_start") is False,
         "409 已达最大并行测试数(1/1)；scan can_start=false", f"POST={s2} {detail(b2)}", boundary=True)
    C.put("/api/settings", {"max_parallel_tests": 2})
    scan(sn2, flow_confirm, station="STATION-02")
    s2, r2, _ = start(sn2, flow_confirm, station="STATION-02")
    ok2 = s2 == 201
    if ok2:
        wait_popup(r2["id"])
    _, active, _ = C.get("/api/test-runs/active")
    ids = {r["id"] for r in active}
    case("max_parallel_tests=2：第二个工位并发 run 允许，active 含两条",
         ok2 and r1["id"] in ids and r2["id"] in ids,
         "201，两条 RUNNING 都在 active", f"POST={s2} active={len(active)}", boundary=True)
    abort_run(r1["id"])
    if ok2:
        abort_run(r2["id"])
    C.put("/api/settings", {"max_parallel_tests": 8})

    C.put("/api/settings", {"max_retests": 5})
    snp = unique_sn("TDR")
    do_run(snp, flow_fail1)
    _, b, _ = scan(snp, flow_fail1)
    case("复测优先级：流程 max_retests=1 覆盖工位策略 5（max_attempts=2）",
         b.get("max_attempts") == 2, "max_attempts=2（流程级优先，app.py:664-674）",
         f"max_attempts={b.get('max_attempts')}", boundary=True)
    snp2 = unique_sn("TDR")
    do_run(snp2, flow_fail)
    _, b, _ = scan(snp2, flow_fail)
    case("流程未配置 max_retests 跟随工位策略 5（max_attempts=6）",
         b.get("max_attempts") == 6, "max_attempts=6", f"max_attempts={b.get('max_attempts')}")
    C.put("/api/settings", {"max_retests": 3})

    default_pattern = r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$"
    s, b, _ = C.put("/api/settings", {"sn_pattern": "^TD[A-Z0-9]{6}$"})
    s1, b1, _ = scan("TDABC123", flow_pass)
    s2, b2, _ = scan(unique_sn("BB"), flow_pass)
    case("自定义 sn_pattern：匹配 SN 接受、不匹配拒绝",
         s == 200 and s1 == 200 and b1.get("can_start") is True and s2 == 422,
         "TDABC123 通过；默认风格 SN 422", f"设置={s} 匹配={s1} 不匹配={s2}", boundary=True)
    s1, b1, _ = C.put("/api/settings", {"sn_pattern": "[unclosed"})
    s2, b2, _ = C.put("/api/settings", {"sn_pattern": "(a+)+$"})
    C.put("/api/settings", {"sn_pattern": default_pattern})
    case("非法正则 / 灾难性回溯正则均 422", s1 == 422 and s2 == 422,
         "422", f"非法={s1} 回溯={s2}", boundary=True)

    # ================= 2. 产品+工站绑定 =================
    print("--- 2 产品工站绑定 ---", flush=True)
    _, scripts, _ = C.get("/api/scripts")
    match_a1 = [x for x in scripts if x.get("enabled") and x["product_model"] == "TD-P-A"
                and (x.get("station_code") or "") == "STATION-01"]
    case("产品 TD-P-A + 工站 STATION-01 组合唯一带出 fa1（执行台筛选逻辑）",
         len(match_a1) == 1 and match_a1[0]["id"] == fa1,
         "恰好 1 条且为 fa1", f"匹配={[x['name'] for x in match_a1]}")
    snb = unique_sn("TDB")
    s, b, _ = scan(snb, fa1, station="STATION-01")
    state = do_run(snb, fa1, station="STATION-01")
    case("scan 带出绑定产品型号；绑定工站一致可执行 PASS",
         b.get("product_model") == "TD-P-A" and state.get("status") == "PASS" and state.get("station") == "STATION-01",
         "product_model=TD-P-A，PASS@STATION-01", f"{b.get('product_model')} {state.get('status')}@{state.get('station')}")
    snb2 = unique_sn("TDB")
    scan(snb2, fa2, station="STATION-02")
    s1, b1, _ = start(snb2, fa2, station="STATION-01")
    s2, b2, _ = start(snb2, fa2, station="STATION-02")
    st2 = C.wait_run(b2["id"]) if s2 == 201 else {}
    case("fa2 绑定 STATION-02：错工站 409，对工站 PASS",
         s1 == 409 and "绑定工站" in detail(b1) and s2 == 201 and st2.get("status") == "PASS",
         "409 / 201→PASS", f"错={s1} 对={s2}→{st2.get('status')}", boundary=True)
    C.post(f"/api/scripts/{fa1}/disable")
    _, scripts, _ = C.get("/api/scripts")
    enabled_a1 = [x for x in scripts if x.get("enabled") and x["product_model"] == "TD-P-A"
                  and (x.get("station_code") or "") == "STATION-01"]
    s, b, _ = scan(unique_sn("TDB"), fa1)
    case("禁用流程后不再带出（enabled 过滤为空），扫码 404",
         enabled_a1 == [] and s == 404, "组合匹配 0 条；scan 404", f"匹配={len(enabled_a1)} scan={s}", boundary=True)
    _, scripts, _ = C.get("/api/scripts")
    match_b3 = [x for x in scripts if x.get("enabled") and x["product_model"] == "TD-P-B"
                and (x.get("station_code") or "") == "STATION-03"]
    snb3 = unique_sn("TDB")
    scan(snb3, fb1)  # 首扫绑定 TD-P-B
    s, b, _ = scan(snb3, fa2, station="STATION-02")
    case("未绑定组合（P-B+工站3）无流程；已绑 P-B 的 SN 扫 P-A 流程被绑定规则拒绝",
         match_b3 == [] and b.get("can_start") is False and "已绑定产品型号" in b.get("message", ""),
         "匹配 0；can_start=false 提示绑定不一致", f"匹配={len(match_b3)} msg={b.get('message', '')[:60]}", boundary=True)
    s, b, _ = start(snb3, fa2, station="STATION-02")
    case("绑定冲突 SN 强行 POST 409（绑定不可改写）", s == 409 and "已绑定产品型号" in detail(b),
         "409", f"{s} {detail(b)}", boundary=True)

    # ================= 3. 复测矩阵 =================
    print("--- 3 复测矩阵 ---", flush=True)
    snv = unique_sn("TDV")
    s1 = do_run(snv, flow_var)
    _, b, _ = scan(snv, flow_var)
    case("失败后 scan：attempt=2 max_attempts=4（默认策略 3）允许复测",
         s1.get("status") == "FAIL" and b.get("attempt") == 2 and b.get("max_attempts") == 4 and b.get("can_start") is True,
         "FAIL → attempt=2/4 可复测", f"{s1.get('status')} attempt={b.get('attempt')}/{b.get('max_attempts')}")
    C.put(f"/api/protocols/{sim_bad}", {"config": {**sim_bad_cfg, "responses": {"AT+VOLTAGE?": 12.3}}})
    s2 = do_run(snv, flow_var)
    _, lst, _ = C.get(f"/api/reports?sn={snv}")
    case("复测通过：历史 FAIL 留档（FAIL+PASS 两份报告）",
         s2.get("status") == "PASS" and lst.get("total") == 2 and {i["status"] for i in lst["items"]} == {"PASS", "FAIL"},
         "PASS；total=2 {FAIL,PASS}", f"{s2.get('status')} total={lst.get('total')}")
    _, b, _ = scan(snv, flow_var)
    s, bb, _ = start(snv, flow_var)
    case("PASS 锁：已合格 SN 同流程 scan 拒绝 + POST 409",
         b.get("can_start") is False and "已测试合格" in b.get("message", "") and s == 409,
         "can_start=false 已合格；409", f"{b.get('message', '')[:40]} POST={s}", boundary=True)
    _, b, _ = scan(snv, flow_pass)
    case("复测次数按 SN+流程独立：换流程 attempt=1 不受影响",
         b.get("can_start") is True and b.get("attempt") == 1, "attempt=1 可测",
         f"attempt={b.get('attempt')} can_start={b.get('can_start')}", boundary=True)
    snf0 = unique_sn("TD0")
    st0 = do_run(snf0, flow_fail0)
    _, b, _ = scan(snf0, flow_fail0)
    s, _, _ = start(snf0, flow_fail0)
    case("max_retests=0 组：失败一次即禁（max_attempts=1，POST 409）",
         st0.get("status") == "FAIL" and b.get("max_attempts") == 1 and b.get("can_start") is False and s == 409,
         "max_attempts=1 拒绝", f"max={b.get('max_attempts')} POST={s}", boundary=True)
    C.delete(f"/api/reports/{st0['report_id']}")
    _, b, _ = scan(snf0, flow_fail0)
    released = b.get("can_start") is True and b.get("attempt") == 1
    C.post(f"/api/reports/{st0['report_id']}/restore")
    _, b2, _ = scan(snf0, flow_fail0)
    case("回收站删除释放复测次数（attempt 回 1 可再测）；恢复后重新计入再拒",
         released and b2.get("can_start") is False,
         "删除后可测 attempt=1；恢复后拒绝", f"删后={b.get('can_start')}/{b.get('attempt')} 恢复后={b2.get('can_start')}", boundary=True)
    snf1 = unique_sn("TD1")
    do_run(snf1, flow_fail1)
    _, b, _ = scan(snf1, flow_fail1)
    mid = b.get("attempt") == 2 and b.get("max_attempts") == 2 and b.get("can_start") is True
    do_run(snf1, flow_fail1)
    _, b2, _ = scan(snf1, flow_fail1)
    s, _, _ = start(snf1, flow_fail1)
    case("max_retests=1 组：第 2/2 次允许，用完后 scan 拒绝 + POST 409",
         mid and b2.get("can_start") is False and "复测次数已用完" in b2.get("message", "") and s == 409,
         "2/2 允许 → 用完拒绝", f"中={mid} 后={b2.get('message', '')[:40]} POST={s}", boundary=True)
    snfd = unique_sn("TDD")
    do_run(snfd, flow_fail)
    _, b, _ = scan(snfd, flow_fail)
    case("策略默认组（未配置流程级）：max_attempts=4 允许复测",
         b.get("max_attempts") == 4 and b.get("can_start") is True, "max_attempts=4",
         f"max={b.get('max_attempts')}", boundary=True)
    _, lst, _ = C.get(f"/api/reports?sn={snf1}")
    case("复测累计留档：fail1 SN 两份 FAIL 报告都在", lst.get("total") == 2
         and all(i["status"] == "FAIL" for i in lst["items"]), "total=2 全 FAIL", f"total={lst.get('total')}")

    # ================= 4. 变量与数据流 =================
    print("--- 4 变量数据流 ---", flush=True)
    state = do_run(unique_sn("TDE"), flow_extract)
    rep = report_of(state)
    it = rep["items"][0]
    case("extract 正则提数：V=12.34 → 数值 12.34，报告 actual/断言精确",
         state.get("status") == "PASS" and it["actual"] == "12.34"
         and it["assertions"][0]["actual"] == 12.34 and it["assertions"][0]["expected"] == 12.34,
         "actual='12.34'，断言 actual=12.34(float)", f"{state.get('status')} actual={it['actual']} asrt={it['assertions'][:1]}")
    case("print 提数变量进报告（prints 电压=12.34）",
         it["prints"] and it["prints"][0]["label"] == "电压" and it["prints"][0]["value"] == "12.34",
         "prints[0]={电压:12.34}", f"prints={it['prints'][:1]}")
    state = do_run(unique_sn("TDR"), flow_regs)
    rep = report_of(state)
    it = rep["items"][0]
    case("execute registers（values 映射 [100,200,300]）：${regs.1}=200 路径取值正确",
         state.get("status") == "PASS" and it["actual"] == "200" and it["assertions"][0]["actual"] == 200,
         "PASS actual='200'", f"{state.get('status')} actual={it['actual']}")
    case("print 对象变量整体 JSON 进报告", it["prints"] and it["prints"][0]["value"] == "[100, 200, 300]",
         "prints=[100, 200, 300] JSON", f"prints={it['prints'][:1]}")
    state = do_run(unique_sn("TDL"), flow_last)
    rep = report_of(state)
    case("${last_response} 跨动作/跨步骤传递：步2断言=PASS，步3 print 留存值",
         state.get("status") == "PASS" and rep["items"][1]["actual"] == "PASS"
         and rep["items"][2]["prints"][0]["value"] == "PASS",
         "步2 actual=PASS；步3 prints=PASS", f"{state.get('status')} b={rep['items'][1]['actual']} c={rep['items'][2]['prints'][:1]}")
    state = do_run(unique_sn("TDS"), flow_sub)
    rep = report_of(state)
    aft = [i for i in rep["items"] if i["node_id"] == "after"][0]
    case("subflow 输出 ${subflows.call_x.result}=42、inputs 回传 ${sn} 精确核对",
         state.get("status") == "PASS" and aft["assertions"][0]["actual"] == 42
         and aft["assertions"][0]["expected"] == 42 and aft["assertions"][1]["actual"] == state["sn"]
         and all(a["passed"] for a in aft["assertions"]),
         "after 断言 actual=42/42，k=sn 通过", f"{state.get('status')} asrt={aft['assertions']}")
    state = do_run(unique_sn("TDP"), flow_par)
    rep = report_of(state)
    aft = [i for i in rep["items"] if i["node_id"] == "after"][0]
    case("parallel 输出 ${branches.b0.v}=7 / ${branches.b1.v}=9 实际值核对",
         state.get("status") == "PASS" and [a["actual"] for a in aft["assertions"]] == [7, 9, 0]
         and all(a["passed"] for a in aft["assertions"]),
         "after 断言 actual=[7,9,0] 全过", f"{state.get('status')} actuals={[a['actual'] for a in aft['assertions']]}")
    case("并行分支上下文深拷贝隔离：主上下文 v 仍为 0",
         aft["assertions"][2]["actual"] == 0 and aft["assertions"][2]["passed"] is True,
         "主 v=0（control_flow.py:437 deepcopy）", f"v={aft['assertions'][2]['actual']}")
    st_t = do_run(unique_sn("TDC"), flow_cond_t)
    st_f = do_run(unique_sn("TDC"), flow_cond_f)
    ctl_t = [c for c in st_t.get("controls", []) if c["node_id"] == "gate"]
    ctl_f = [c for c in st_f.get("controls", []) if c["node_id"] == "gate"]
    case("condition 按变量走分支：g=1→then(TRUE)，g=0→else(FALSE)",
         st_t.get("status") == "PASS" and st_f.get("status") == "PASS"
         and ctl_t and ctl_t[0]["status"] == "TRUE" and ctl_t[0]["details"]["branch"] == "then"
         and ctl_f and ctl_f[0]["status"] == "FALSE" and ctl_f[0]["details"]["branch"] == "else"
         and any(i["node_id"] == "t_then" for i in st_t["items"]) and any(i["node_id"] == "t_else" for i in st_f["items"]),
         "TRUE/then + FALSE/else，各执行对应分支", f"t={ctl_t[0]['status'] if ctl_t else None} f={ctl_f[0]['status'] if ctl_f else None}")
    state = do_run(unique_sn("TDW"), flow_loop)
    inner = [i for i in state["items"] if i["node_id"] == "inner"]
    aft = [i for i in state["items"] if i["node_id"] == "after"][0]
    case("loop while 计数变量：iteration 1..4 共 4 轮，prints=1/2/3/4，循环后 seen=4",
         state.get("status") == "PASS" and len(inner) == 4
         and [i["prints"][0]["value"] for i in inner] == ["1", "2", "3", "4"]
         and aft["assertions"][0]["actual"] == 4,
         "4 轮 prints 1..4；after seen=4", f"{state.get('status')} n={len(inner)} prints={[i['prints'][0]['value'] for i in inner]} seen={aft['assertions'][0]['actual']}")

    # ================= 5. 重试与超时 =================
    print("--- 5 重试超时 ---", flush=True)
    state = do_run(unique_sn("TDT"), flow_slow)
    it = state["items"][0]
    case("simulator latency 400ms + timeout_ms 150 + retries 2：超时 FAIL，attempts=3",
         state.get("status") == "FAIL" and it["attempts"] == 3 and "超时" in (it.get("message") or ""),
         "FAIL attempts=3 超时文案（executor.py:1229 收尾预算判定）",
         f"{state.get('status')} attempts={it['attempts']} msg={it.get('message', '')[:60]}", boundary=True)
    state = do_run(unique_sn("TDR"), flow_retry_print)
    it = state["items"][0]
    case("重试语义：每次失败立即重试（无间隔），prints 按 attempt 1/2/3 累计",
         state.get("status") == "FAIL" and it["attempts"] == 3
         and [p["attempt"] for p in it["prints"]] == [1, 2, 3],
         "attempts=3 prints attempt=[1,2,3]", f"attempts={it['attempts']} prints={[p['attempt'] for p in it['prints']]}")
    state = do_run(unique_sn("TDC"), flow_cont3)
    rep = report_of(state)
    case("on_fail=continue：中间失败后续仍执行，报告含全部 3 项 [PASS,FAIL,PASS]",
         state.get("status") == "FAIL" and [i["status"] for i in rep["items"]] == ["PASS", "FAIL", "PASS"]
         and rep["summary"] == {"total": 3, "passed": 2, "failed": 1, "skipped": 0},
         "FAIL；items=[PASS,FAIL,PASS] summary 2/1", f"{[i['status'] for i in rep['items']]} summary={rep['summary']}")
    snc = unique_sn("TDW")
    scan(snc, flow_confirm)
    s, rc, _ = start(snc, flow_confirm)
    wait_popup(rc["id"])
    time.sleep(1.1)
    _, state, _ = C.get(f"/api/test-runs/{rc['id']}")
    interact(rc["id"], state["interactions"][0]["id"], "confirm")
    fin = C.wait_run(rc["id"])
    case("交互等待不占测试项时限：timeout_ms=500 等 1.1s 后确认仍 PASS，duration<500",
         fin.get("status") == "PASS" and fin["items"][0]["duration_ms"] < 500,
         "PASS duration_ms<500（paused_ms 扣除）", f"{fin.get('status')} dur={fin['items'][0]['duration_ms']}", boundary=True)
    snr = unique_sn("TDR")
    scan(snr, flow_cr)
    s, rr, _ = start(snr, flow_cr)
    st1 = wait_popup(rr["id"])
    iid1 = st1["interactions"][0]["id"]
    deadline = time.monotonic() + 8
    iid2 = None
    while time.monotonic() < deadline:
        _, st2, _ = C.get(f"/api/test-runs/{rr['id']}")
        its = st2.get("interactions") or []
        if its and its[0]["id"] != iid1:
            iid2 = its[0]["id"]
            break
        if st2.get("status") != "RUNNING":
            break
        time.sleep(0.05)
    if iid2:
        interact(rr["id"], iid2, "confirm")
    fin = C.wait_run(rr["id"], timeout=15)
    case("confirm 超时后 retries 生效：第 1 次弹窗超时，第 2 次及时确认 → PASS attempts=2",
         iid2 is not None and fin.get("status") == "PASS" and fin["items"][0]["attempts"] == 2,
         "第二次弹窗确认 PASS attempts=2", f"iid2={bool(iid2)} {fin.get('status')} attempts={fin['items'][0]['attempts']}", boundary=True)

    # ================= 6. 报告快照不可变 =================
    print("--- 6 报告快照 ---", flush=True)
    sns = unique_sn("TDS")
    state = do_run(sns, flow_snap)
    rid = state["report_id"]
    _, flow_def, _ = C.get(f"/api/scripts/{flow_snap}")
    d = flow_def["definition"]
    d["name"] = "TD-快照改后"
    s, putb, _ = C.put(f"/api/scripts/{flow_snap}", {"definition": d})
    _, rep, _ = C.get(f"/api/reports/{rid}")
    _, dl, hdr = C.get(f"/api/reports/{rid}/download")
    case("运行后 PUT 修改流程：旧报告 script.version/name 快照不变（详情+下载一致）",
         s == 200 and putb.get("version") == 2 and rep["script"]["version"] == 1
         and rep["script"]["name"] == "TD-快照原始" and dl["script"]["name"] == "TD-快照原始"
         and dl["items"][0]["name"] == rep["items"][0]["name"],
         "流程 v2；旧报告仍 v1 原名", f"流程v={putb.get('version')} 报告v={rep['script']['version']} name={dl['script']['name']}")
    need = {"schema_version", "id", "report_no", "sn", "run_id", "product_model", "station", "operator",
            "script", "status", "started_at", "finished_at", "duration_ms", "summary", "items", "controls", "flash_records"}
    case("download JSON 字段齐全（17 个顶层字段）", need.issubset(set(dl)),
         "含全部顶层字段", f"缺失={need - set(dl)}")
    state2 = do_run(unique_sn("TDS"), flow_snap)
    rep2 = report_of(state2)
    case("修改后新运行使用新快照（v2 新名）",
         rep2["script"]["version"] == 2 and rep2["script"]["name"] == "TD-快照改后",
         "version=2 name=TD-快照改后", f"v={rep2['script']['version']} name={rep2['script']['name']}")

    # ================= 7. MES 自动上传 =================
    print("--- 7 MES 自动上传 ---", flush=True)
    mes_config(endpoint=f"http://127.0.0.1:{MES_PORT}/api/mes/test-reports")
    C.put("/api/settings", {"auto_upload": True})
    snm = unique_sn("TDM")
    n0 = len(env.mes.received)
    state = do_run(snm, flow_pass)
    ridm = state["report_id"]
    au = None
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        _, rep, _ = C.get(f"/api/reports/{ridm}")
        au = rep.get("mes_status")
        if au == "SUCCESS":
            break
        time.sleep(0.2)
    got = env.mes.received[-1] if len(env.mes.received) > n0 else {}
    case("auto_upload=true：运行结束自动上传 SUCCESS，虚拟 MES 收到报文 + Idempotency-Key=report_no",
         au == "SUCCESS" and got.get("idempotency_key") == rep["report_no"]
         and got.get("payload", {}).get("event") == "production_test.completed"
         and got.get("payload", {}).get("data", {}).get("report_no") == rep["report_no"]
         and got.get("payload", {}).get("data", {}).get("sn") == snm,
         "SUCCESS；event/data.report_no/data.sn/幂等键正确", f"au={au} key={got.get('idempotency_key')}")
    C.put("/api/settings", {"auto_upload": False})
    n0 = len(env.mes.received)
    state = do_run(unique_sn("TDM"), flow_pass)
    _, rep, _ = C.get(f"/api/reports/{state['report_id']}")
    time.sleep(0.5)
    case("auto_upload=false：报告保持 PENDING，不发送报文",
         rep["mes_status"] == "PENDING" and len(env.mes.received) == n0,
         "PENDING received 不增", f"{rep['mes_status']} 新增={len(env.mes.received) - n0}")
    mes_config(endpoint="http://127.0.0.1:9/unreachable")
    C.put("/api/settings", {"auto_upload": True})
    state = do_run(unique_sn("TDM"), flow_pass)
    ridf = state["report_id"]
    au = None
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        _, rep, _ = C.get(f"/api/reports/{ridf}")
        au = rep.get("mes_status")
        if au == "FAILED":
            break
        time.sleep(0.2)
    _, logs, _ = C.get(f"/api/reports/{ridf}/upload-logs")
    mes_config(endpoint=f"http://127.0.0.1:{MES_PORT}/api/mes/test-reports")
    s, upb, _ = C.post(f"/api/reports/{ridf}/upload")
    _, rep, _ = C.get(f"/api/reports/{ridf}")
    _, logs2, _ = C.get(f"/api/reports/{ridf}/upload-logs")
    C.put("/api/settings", {"auto_upload": False})
    case("自动上传失败链路：不可达→FAILED+失败日志；修复后手动重试 SUCCESS，attempts=2 两条日志",
         au == "FAILED" and logs and logs[0]["success"] is False and s == 200
         and rep["mes_status"] == "SUCCESS" and rep["mes_attempts"] == 2 and len(logs2) == 2,
         "FAILED→SUCCESS attempts=2 logs=2", f"au={au} retry={s} attempts={rep['mes_attempts']} logs={len(logs2)}")
    mes_config(repeat_test_guard={"enabled": False})
    _, b, _ = scan(snv, flow_var)
    n0 = len(env.mes.received)
    state = do_run(snv, flow_var)
    rid2 = state["report_id"]
    s, _, _ = C.post(f"/api/reports/{rid2}/upload")
    _, rep2, _ = C.get(f"/api/reports/{rid2}")
    got2 = env.mes.received[-1] if len(env.mes.received) > n0 else {}
    mes_config(repeat_test_guard={"enabled": True})
    _, b3, _ = scan(snv, flow_var)
    case("repeat_test_guard 关：已合格 SN 可复测，新报告独立上传（幂等键为新 report_no，mes.py 无 guard 逻辑）",
         b.get("can_start") is True and b.get("max_attempts") == 0 and state.get("status") == "PASS"
         and s == 200 and rep2["mes_status"] == "SUCCESS" and got2.get("idempotency_key") == rep2["report_no"]
         and rep2["report_no"] != rep["report_no"] and b3.get("can_start") is False,
         "关时可测 max=0 新报文新键；开后拒绝", f"关={b.get('can_start')}/{b.get('max_attempts')} 上传={s} 开={b3.get('can_start')}", boundary=True)
    n0 = len(env.mes.received)
    s, b, _ = C.post(f"/api/reports/{ridm}/upload")
    case("重复上传幂等：SUCCESS 报告再传直接返回，不新增报文",
         s == 200 and b.get("status") == "SUCCESS" and len(env.mes.received) == n0,
         "SUCCESS received 不增", f"{s} 新增={len(env.mes.received) - n0}", boundary=True)

    # ================= 8. 调试模式深度 =================
    print("--- 8 调试深度 ---", flush=True)
    snd = unique_sn("TDG")
    s, d1, _ = start(snd, flow_dbg, debug={"mode": "breakpoint", "breakpoints": []})
    state = wait_debug(d1["id"], "s1")
    _, da, _ = C.get("/api/test-runs/debug-active")
    _, active, _ = C.get("/api/test-runs/active")
    case("breakpoint 启动即暂停首项；debug-active 找回、active 不含",
         s == 201 and state["debug"]["paused_at"] == "s1" and isinstance(da, dict) and da.get("id") == d1["id"]
         and all(r["id"] != d1["id"] for r in active),
         "paused@s1；debug-active=该运行", f"paused={state['debug'].get('paused_at')} da={da and da.get('id')}")
    C.post(f"/api/test-runs/{d1['id']}/debug", {"command": "step"})
    state = wait_debug(d1["id"], "s2")
    dbg = state["debug"]
    s1item = [i for i in state["items"] if i["item_id"] == "s1"][0]
    case("step 执行当前项后暂停下一项；变量快照含执行后的 voltage=12.3",
         s1item["status"] == "PASS" and dbg.get("paused_at") == "s2" and dbg["variables"].get("voltage") == 12.3,
         "s1 PASS paused@s2 variables.voltage=12.3", f"s1={s1item['status']} paused={dbg.get('paused_at')} v={dbg['variables'].get('voltage')}")
    C.post(f"/api/test-runs/{d1['id']}/debug", {"command": "continue"})
    fin = C.wait_run(d1["id"], timeout=15)
    _, lst, _ = C.get(f"/api/reports?sn={snd}")
    case("continue 跑到结束 PASS；调试不产生正式报告（report_id=null 报告数 0）",
         fin.get("status") == "PASS" and fin.get("report_id") is None and lst.get("total") == 0
         and fin["debug"]["finished"] is True,
         "PASS report=null 报告 0 finished=true", f"{fin.get('status')} report={fin.get('report_id')} n={lst.get('total')}")
    _, b, _ = scan(snd, flow_dbg)
    case("调试不消耗复测次数：调试后正式 scan attempt=1 可测",
         b.get("can_start") is True and b.get("attempt") == 1, "attempt=1", f"attempt={b.get('attempt')}", boundary=True)
    s, d2, _ = start(unique_sn("TDG"), flow_dbg, debug={"mode": "only", "target": "s2"})
    fin2 = C.wait_run(d2["id"], timeout=15)
    its = {i["item_id"]: i for i in fin2["items"]}
    case("only 只执行目标：s2 PASS，s1/s3 保持 PENDING+说明，target_done=true",
         fin2.get("status") == "PASS" and its["s2"]["status"] == "PASS"
         and its["s1"]["status"] == "PENDING" and "只执行选中" in its["s1"]["message"]
         and its["s3"]["status"] == "PENDING" and fin2["debug"]["target_done"] is True and fin2.get("report_id") is None,
         "s2 PASS 其余 PENDING", f"s1={its['s1']['status']} s2={its['s2']['status']} s3={its['s3']['status']}")
    s, d3, _ = start(unique_sn("TDG"), flow_dbg, debug={"mode": "from", "target": "s2"})
    fin3 = C.wait_run(d3["id"], timeout=15)
    its = {i["item_id"]: i for i in fin3["items"]}
    case("from 从目标执行到末尾：s1 跳过 PENDING，s2/s3 PASS",
         fin3.get("status") == "PASS" and its["s1"]["status"] == "PENDING" and "从选中的步骤开始" in its["s1"]["message"]
         and its["s2"]["status"] == "PASS" and its["s3"]["status"] == "PASS",
         "s1 PENDING s2/s3 PASS", f"s1={its['s1']['status']} s2={its['s2']['status']} s3={its['s3']['status']}")
    s, d4, _ = start(unique_sn("TDG"), flow_dbg, debug={"mode": "breakpoint"})
    wait_debug(d4["id"], "s1")
    C.post(f"/api/test-runs/{d4['id']}/debug", {"command": "stop"})
    fin4 = C.wait_run(d4["id"], timeout=15)
    case("stop 中止调试：FAIL error 含中止，无报告",
         fin4.get("status") == "FAIL" and "中止" in (fin4.get("error") or "") and fin4.get("report_id") is None,
         "FAIL 中止 report=null", f"{fin4.get('status')} {fin4.get('error')}")
    s, b, _ = C.post(f"/api/test-runs/{d4['id']}/debug", {"command": "step"})
    case("对已结束调试发命令 409", s == 409, "409", f"{s} {detail(b)}", boundary=True)

    # ================= 9. 交互深度 =================
    print("--- 9 交互深度 ---", flush=True)
    sni = unique_sn("TDI")
    scan(sni, flow_isend)
    s, ri, _ = start(sni, flow_isend)
    state = wait_popup(ri["id"])
    it = state["interactions"][0]
    s, _, _ = interact(ri["id"], it["id"], "input", 20)
    fin = C.wait_run(ri["id"], timeout=15)
    time.sleep(0.3)
    joined = b"".join(REC_DATA)
    rep = report_of(fin)
    case("input send_data 模板替换：填 20 后实际下发 AT+CAL=20（TCP 记录器核对字节），报告 actual='20'",
         fin.get("status") == "PASS" and b"AT+CAL=20" in joined and rep["items"][0]["actual"] == "20",
         "PASS；记录器收到 AT+CAL=20；actual='20'", f"{fin.get('status')} data={joined!r} actual={rep['items'][0]['actual']}")
    state = do_run(unique_sn("TDI"), flow_ct)
    case("confirm timeout_ms=1 极小超时 → FAIL 超时文案",
         state.get("status") == "FAIL" and "超时" in (state["items"][0].get("message") or ""),
         "FAIL 人工确认超时", f"{state.get('status')} {state['items'][0].get('message', '')[:50]}", boundary=True)
    sna = unique_sn("TDI")
    scan(sna, flow_confirm)
    s, ra, _ = start(sna, flow_confirm)
    state = wait_popup(ra["id"])
    interact(ra["id"], state["interactions"][0]["id"], "abort")
    fin = C.wait_run(ra["id"], timeout=15)
    rep = report_of(fin)
    case("abort 终止：运行 FAIL error=操作员终止了测试，正式报告留档（后续项未执行）",
         fin.get("status") == "FAIL" and fin.get("error") == "操作员终止了测试" and rep.get("status") == "FAIL"
         and "本项未执行" in (rep["items"][1].get("message") or ""),
         "FAIL + 报告 FAIL + 后续项未执行", f"{fin.get('error')} rep={rep.get('status')} msg={rep['items'][1].get('message', '')[:30]}")
    snt = unique_sn("TDI")
    scan(snt, flow_ctpl)
    s, rt, _ = start(snt, flow_ctpl)
    state = wait_popup(rt["id"])
    msg = state["interactions"][0]["message"]
    interact(rt["id"], state["interactions"][0]["id"], "confirm")
    fin = C.wait_run(rt["id"], timeout=15)
    case("confirm message 模板渲染实测值：弹窗文案=电压 12.3 V 请确认",
         msg == "电压 12.3 V 请确认" and fin.get("status") == "PASS",
         "message 含渲染后的 12.3", f"msg={msg} {fin.get('status')}")
    snpa = unique_sn("TDI")
    scan(snpa, flow_pabort)
    s, rp, _ = start(snpa, flow_pabort)
    state = wait_popup(rp["id"], n=2)
    its = state.get("interactions") or []
    ok2 = len(its) == 2
    if ok2:
        interact(rp["id"], its[0]["id"], "abort")
    fin = C.wait_run(rp["id"], timeout=15)
    ctl = [c for c in fin.get("controls", []) if c["node_id"] == "pa"]
    case("v2 并行一处 abort 全运行终止：两弹窗、FAIL、控制节点 INTERRUPTED、无残留交互",
         ok2 and fin.get("status") == "FAIL" and fin.get("error") == "操作员终止了测试"
         and ctl and ctl[0]["status"] == "INTERRUPTED" and not fin.get("interactions"),
         "2 弹窗→abort→FAIL INTERRUPTED", f"n={len(its)} {fin.get('status')} ctl={ctl[0]['status'] if ctl else None}", boundary=True)

    # ================= 10. 导出一致性 =================
    print("--- 10 导出一致性 ---", flush=True)
    _, lst, _ = C.get(f"/api/reports?sn={snv}&status=FAIL")
    s, csv, hdr = C.get(f"/api/reports/export.csv?sn={snv}&status=FAIL")
    lines = [ln for ln in csv.split("\r\n") if ln]
    hl = {k.lower(): v for k, v in hdr.items()}
    case("CSV 组合筛选 sn+status=FAIL：BOM+中文表头+行数与列表一致",
         s == 200 and csv.startswith("\ufeff") and "报告编号" in lines[0] and len(lines) == lst["total"] + 1
         and snv in csv and "text/csv" in hl.get("content-type", ""),
         "BOM/中文/行数一致", f"BOM={csv.startswith(chr(0xfeff))} 行={len(lines)} 期望={lst['total'] + 1}")
    _, lst2, _ = C.get("/api/reports?station=STATION-02")
    s, csv2, _ = C.get("/api/reports/export.csv?station=STATION-02")
    lines2 = [ln for ln in csv2.split("\r\n") if ln]
    case("CSV 工站筛选与列表 total 一致", s == 200 and len(lines2) == lst2["total"] + 1,
         "行数=total+1", f"行={len(lines2)} total={lst2['total']}")
    _, allr, _ = C.get("/api/reports?limit=200")
    s, csv3, _ = C.get("/api/reports/export.csv")
    lines3 = [ln for ln in csv3.split("\r\n") if ln]
    case("CSV 全量导出行数=报告总数+表头；中文流程名不乱码",
         len(lines3) == allr["total"] + 1 and "TD-通用合格" in csv3,
         "全量一致；含中文流程名", f"行={len(lines3)} total={allr['total']} 中文名={'TD-通用合格' in csv3}")
    _, dl, _ = C.get(f"/api/reports/{ridm}/download")
    case("download JSON 与详情一致（report_no/sn/items 数）",
         dl.get("report_no") and dl.get("sn") == snm and len(dl.get("items", [])) == 2,
         "report_no/sn/items 一致", f"sn={dl.get('sn')} items={len(dl.get('items', []))}")

    # ================= 11. 中断恢复 =================
    print("--- 11 中断恢复 ---", flush=True)
    snk = unique_sn("TDK")
    scan(snk, flow_long)
    s, rk, _ = start(snk, flow_long)
    deadline = time.monotonic() + 10
    running = False
    while time.monotonic() < deadline:
        _, state, _ = C.get(f"/api/test-runs/{rk['id']}")
        if state["items"][0]["status"] == "RUNNING":
            running = True
            break
        time.sleep(0.05)
    env.process.kill()
    env.process.wait()
    restart_process(env)
    C2 = Client(env.base_url, MODULE)
    C2.login("admin", "admin123")
    _, state, _ = C2.get(f"/api/test-runs/{rk['id']}")
    case("运行中强杀进程→重启：run 标 FAIL error=服务重启导致测试中断（database.recover_interrupted_runs）",
         running and state.get("status") == "FAIL" and state.get("error") == "服务重启导致测试中断",
         "FAIL + 中断文案", f"running={running} {state.get('status')} {state.get('error')}")
    _, lst, _ = C2.get(f"/api/reports?sn={snk}")
    case("中断运行无完整报告（report_id=null 报告数 0），未完成项标 FAIL 可重测提示",
         state.get("report_id") is None and lst.get("total") == 0
         and all(i["status"] == "FAIL" and "服务重启" in (i.get("message") or "") for i in state["items"]),
         "无报告；两项 FAIL 服务重启文案", f"report={state.get('report_id')} n={lst.get('total')} msgs={[i.get('message', '')[:20] for i in state['items']]}")
    _, active, _ = C2.get("/api/test-runs/active")
    _, b, _ = C2.post("/api/test-runs/scan", {"sn": snk, "script_id": flow_pass})
    case("重启后工位释放（active=[]），中断 SN 不消耗次数可重测（attempt=1）",
         active == [] and b.get("can_start") is True and b.get("attempt") == 1,
         "active=[] attempt=1 可测", f"active={len(active)} attempt={b.get('attempt')}", boundary=True)
    s, rr, _ = C2.post("/api/test-runs", {"sn": snk, "script_id": flow_pass})
    fin = C2.wait_run(rr["id"]) if s == 201 else {}
    case("中断 SN 重测全链路 PASS", s == 201 and fin.get("status") == "PASS",
         "201→PASS", f"{s}→{fin.get('status')}")
    C = C2  # 后续用新会话

    # ================= 12. 备份恢复 CLI =================
    print("--- 12 备份恢复 ---", flush=True)
    s, bk, _ = C.post("/api/backup")
    _, allr, _ = C.get("/api/reports?limit=1")
    t0 = allr["total"]
    zip_path = BB_DIR / "envs" / f"{MODULE}_backup.zip"
    raw = b""
    with C._opener.open(C.base_url + f"/api/backup/{bk['name']}/download", timeout=30) as resp:
        raw = resp.read()
    zip_path.write_bytes(raw)
    case("API 创建备份 201 + 下载 zip（含数据库与 manifest）",
         s == 201 and raw[:2] == b"PK" and len(raw) > 1000,
         "201；zip 魔数 PK", f"{s} bytes={len(raw)}")
    # 备份后新增：账号 + 报告（恢复后应消失/失效）
    C.post("/api/auth/users", {"username": "tdafter", "display_name": "备份后账号", "role": "operator",
                               "password": "tdafter123456"})
    CA = Client(env.base_url, MODULE)
    stA, _ = CA.login("tdafter", "tdafter123456")
    do_run(unique_sn("TDB"), flow_pass)
    _, allr, _ = C.get("/api/reports?limit=1")
    case("备份后新增 1 份报告与 1 个账号（制造恢复差异）",
         stA == 200 and allr["total"] == t0 + 1, "登录 200；total=T0+1", f"login={stA} total={allr['total']} t0={t0}")
    # 服务运行中恢复 → 拒绝
    pr = subprocess.run([PY, "src/main.py", "--restore", str(zip_path), "--data-dir", str(env.data_dir)],
                        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=60)
    out = (pr.stdout or "") + (pr.stderr or "")
    case("服务运行中执行 --restore 被拒（提示先停止服务）",
         pr.returncode != 0 and "正在运行" in out, "非 0 退出 + 正在运行", f"rc={pr.returncode} out={out[:80]}", boundary=True)
    # 停服务
    env.process.terminate()
    try:
        env.process.wait(15)
    except subprocess.TimeoutExpired:
        env.process.kill()
    # 损坏 zip 恢复 → 拒绝且不动数据
    bad_zip = BB_DIR / "envs" / f"{MODULE}_bad.zip"
    bad_zip.write_bytes(b"this is not a zip")
    pr = subprocess.run([PY, "src/main.py", "--restore", str(bad_zip), "--data-dir", str(env.data_dir)],
                        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=60)
    out = (pr.stdout or "") + (pr.stderr or "")
    case("损坏 zip 恢复被拒（不是有效的 zip），原数据未动",
         pr.returncode != 0 and "损坏" in out and (env.data_dir / "testsystem.db").exists(),
         "非 0 + 损坏提示；db 仍在", f"rc={pr.returncode} out={out[:80]}", boundary=True)
    # 正式恢复
    pr = subprocess.run([PY, "src/main.py", "--restore", str(zip_path), "--data-dir", str(env.data_dir)],
                        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=120)
    out = (pr.stdout or "") + (pr.stderr or "")
    prev_root = env.data_dir / "restore-previous"
    prev_ok = prev_root.is_dir() and any((p / "testsystem.db").exists() for p in prev_root.iterdir())
    case("CLI --restore 成功：restore-previous/<时间>/ 保存旧库",
         pr.returncode == 0 and prev_ok, "rc=0；restore-previous 含旧 db", f"rc={pr.returncode} prev={prev_ok} out={out[:80]}")
    restart_process(env)
    C3 = Client(env.base_url, MODULE)
    C3.login("admin", "admin123")
    _, allr, _ = C3.get("/api/reports?limit=1")
    _, users, _ = C3.get("/api/auth/users")
    gone = all(u["username"] != "tdafter" for u in users)
    case("恢复后数据回到备份点：报告数=T0，备份后账号消失",
         allr["total"] == t0 and gone, "total=T0；tdafter 不存在", f"total={allr['total']} t0={t0} gone={gone}")
    s, b, _ = CA.get("/api/auth/me")
    case("备份后建立的会话 Cookie 恢复后失效（401）", s == 401, "401", f"{s} {detail(b)}", boundary=True)
    _, b, _ = C3.get("/api/settings")
    case("恢复后服务正常：admin 可登录、设置可读（默认策略回备份点）",
         isinstance(b, dict) and b.get("max_retests") == 3, "settings 可读 max_retests=3", f"max_retests={b.get('max_retests')}")


if __name__ == "__main__":
    main()