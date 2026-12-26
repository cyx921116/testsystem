# -*- coding: utf-8 -*-
"""黑盒测试驱动：生产测试执行 / 扫码预检 / 复测限制 / 人工交互 / 调试 / 报告中心 / 回收站 / MES 上传与主数据。

只用 HTTP 接口 + 模拟数据（内置仿真器 / TCP 虚拟设备 / 虚拟 MES），不使用 pytest，不改项目源码。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_runs_reports.py
"""
from __future__ import annotations

import copy
import http.server
import json
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bb_common import BB_DIR, ENVS_DIR, RESULTS_DIR, Client, Env, Recorder, unique_sn  # noqa: E402
from sandbox import FAILING_FLOW, SIMULATOR_FLOW, tcp_flow  # noqa: E402

MODULE = "runs_reports"
MES_PORT = 8743
DEVICE_PORT = 8733
STUB_PORT = 8745  # 主数据 HTTP 同步用的本地桩服务（测试自有模拟数据源）

# 重跑前清理旧记录与旧数据目录，保证空库起步
for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
    p = RESULTS_DIR / name
    if p.exists():
        p.unlink()
shutil.rmtree(ENVS_DIR / MODULE, ignore_errors=True)

rec = Recorder(MODULE)
COUNTS = {"total": 0, "pass": 0, "fail": 0, "boundary": 0}
FAILS: list[str] = []


def case(title: str, cond: bool, expected: str, actual: str, *, boundary: bool = False,
         bug: dict | None = None, severity: str = "") -> bool:
    COUNTS["total"] += 1
    cid = f"RUN-{COUNTS['total']:03d}"
    ok = rec.case(cid, title, expected=expected, actual=actual, passed=bool(cond),
                  boundary=boundary, bug=bug, severity=severity)
    COUNTS["pass" if ok else "fail"] += 1
    if boundary:
        COUNTS["boundary"] += 1
    if not ok:
        FAILS.append(f"{cid} {title} | 期望: {expected} | 实际: {actual}")
    return ok


def detail(body) -> str:
    if isinstance(body, dict):
        return str(body.get("detail", body))[:200]
    return str(body)[:200]


# ---- 主数据 HTTP 同步桩：返回标准列表结构 ----
class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/products"):
            data = {"data": {"list": [{"itemCode": "HTTP-100", "itemName": "HTTP 同步产品", "specification": "HS-1"}]}}
        elif self.path.startswith("/stations"):
            data = {"data": {"list": [{"stationCode": "HTTP-ST", "stationName": "HTTP 工站", "lineCode": "L09", "stationType": "FCT"}]}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


def step(sid, name, actions, protocol="simulator", **extra):
    return {"id": sid, "name": name, "protocol": protocol, "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions, **extra}


def main() -> None:
    env = Env(MODULE, 8823, DEVICE_PORT, MES_PORT).start()
    stub = http.server.ThreadingHTTPServer(("127.0.0.1", STUB_PORT), StubHandler)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    C = Client(env.base_url, MODULE)
    try:
        run_all(env, C)
    finally:
        try:
            stub.shutdown()
            stub.server_close()
        finally:
            env.stop()


def run_all(env: Env, C: Client) -> None:
    st, body = C.login("admin", "admin123")
    assert st == 200, f"admin 登录失败: {body}"

    # ---------- 准备：通讯项 / 流程 / 操作工账号 ----------
    st, items, _ = C.get("/api/protocols")
    defaults = {i["name"]: i["config"] for i in items if i["builtin"]}
    st, tcp_item, _ = C.post("/api/protocols", {"protocol": "tcp", "label": "TCP 设备"})
    tcp_comm = tcp_item["name"]
    C.put(f"/api/protocols/{tcp_comm}", {"config": {**defaults["tcp"], "host": "127.0.0.1", "port": DEVICE_PORT,
                                                    "timeout_ms": 1500, "allow_shared": True}})
    st, excl_item, _ = C.post("/api/protocols", {"protocol": "tcp", "label": "TCP-独占"})
    excl_comm = excl_item["name"]
    C.put(f"/api/protocols/{excl_comm}", {"config": {**defaults["tcp"], "host": "127.0.0.1", "port": DEVICE_PORT,
                                                     "timeout_ms": 1500, "allow_shared": False}})
    st, var_item, _ = C.post("/api/protocols", {"protocol": "simulator", "label": "仿真-可变"})
    var_comm = var_item["name"]
    C.put(f"/api/protocols/{var_comm}", {"config": {**defaults["simulator"], "latency_ms": 10,
                                                    "responses": {"AT+VOLTAGE?": 9.9}}})

    def mk_flow(definition) -> int:
        st, body, _ = C.post("/api/scripts", {"definition": definition})
        assert st == 201, f"建流程失败 {st}: {detail(body)}"
        return body["id"]

    def named(base, name, **extra):
        d = copy.deepcopy(base)
        d["name"] = name
        d.update(extra)
        return d

    sim_id = mk_flow(named(SIMULATOR_FLOW, "黑盒-仿真合格流程"))
    tcp_id = mk_flow(tcp_flow(tcp_comm))
    fail_id = mk_flow(named(FAILING_FLOW, "黑盒-必失败"))
    fail1_id = mk_flow(named(FAILING_FLOW, "黑盒-失败复测1", max_retests=1))
    fail0_id = mk_flow(named(FAILING_FLOW, "黑盒-失败复测0", max_retests=0))
    excl_id = mk_flow(named(tcp_flow(excl_comm), "黑盒-TCP独占流程"))
    var_def = named(SIMULATOR_FLOW, "黑盒-先失败后通过")
    for s in var_def["steps"]:
        s["comm"] = var_comm
    var_id = mk_flow(var_def)
    stop_def = {"schema_version": 1, "name": "黑盒-失败即停", "product_model": "DEMO-100", "variables": {},
                "steps": [step("bad", "必失败项", [{"type": "request", "data": "WHO", "save_as": "who"},
                                                  {"type": "assert", "actual": "${who}", "operator": "equals", "expected": "B"}]),
                          step("after", "后续项", [{"type": "request", "data": "AT+SELFTEST?", "save_as": "st"},
                                                  {"type": "assert", "actual": "${st}", "operator": "equals", "expected": "PASS"}])]}
    stop_id = mk_flow(stop_def)
    cont_def = copy.deepcopy(stop_def)
    cont_def["name"] = "黑盒-失败继续"
    cont_def["steps"][0]["on_fail"] = "continue"
    cont_id = mk_flow(cont_def)
    cf_def = {"schema_version": 1, "name": "黑盒-人工确认", "product_model": "DEMO-100", "variables": {},
              "steps": [step("confirm1", "人工确认", [{"type": "confirm", "message": "请确认指示灯已亮"}]),
                        step("selftest", "自检", [{"type": "request", "data": "AT+SELFTEST?", "save_as": "st"},
                                                 {"type": "assert", "actual": "${st}", "operator": "equals", "expected": "PASS"}])]}
    cf_id = mk_flow(cf_def)
    if_def = {"schema_version": 1, "name": "黑盒-人工输入", "product_model": "DEMO-100", "variables": {},
              "steps": [step("cal", "校准输入", [{"type": "input", "message": "请输入校准值", "variable": "cal_value",
                                                "unit": "V", "min": 10, "max": 20},
                                               {"type": "assert", "actual": "${cal_value}", "operator": "between",
                                                "expected": [10, 20]}])]}
    if_id = mk_flow(if_def)
    tf_def = {"schema_version": 1, "name": "黑盒-确认超时", "product_model": "DEMO-100", "variables": {},
              "steps": [step("tconfirm", "限时确认", [{"type": "confirm", "message": "请尽快确认", "timeout_ms": 200}],
                             retries=1)]}
    tf_id = mk_flow(tf_def)
    dis_id = mk_flow(named(SIMULATOR_FLOW, "黑盒-停用流程"))
    C.post(f"/api/scripts/{dis_id}/disable")

    st, body, _ = C.post("/api/auth/users", {"username": "bbop", "display_name": "黑盒操作工",
                                             "role": "operator", "password": "bbop123456"})
    assert st in (200, 201), f"建操作工失败: {body}"
    OP = Client(env.base_url, MODULE)
    st, body = OP.login("bbop", "bbop123456")
    assert st == 200

    # ----------  helpers ----------
    def scan(sn, script_id, station=None, client=None):
        payload = {"sn": sn, "script_id": script_id}
        if station is not None:
            payload["station"] = station
        return (client or C).post("/api/test-runs/scan", payload)

    def start(sn, script_id, station=None, debug=None, client=None):
        payload = {"sn": sn, "script_id": script_id}
        if station is not None:
            payload["station"] = station
        if debug is not None:
            payload["debug"] = debug
        return (client or C).post("/api/test-runs", payload)

    def do_run(sn, script_id, station=None, prescan=True):
        if prescan:
            scan(sn, script_id, station)
        st, body, _ = start(sn, script_id, station)
        assert st == 201, f"开始测试失败 {st}: {detail(body)}"
        return C.wait_run(body["id"], timeout=30)

    def wait_popup(run_id, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state, _ = C.get(f"/api/test-runs/{run_id}")
            if state.get("interactions") or state.get("status") != "RUNNING":
                return state
            time.sleep(0.05)
        raise TimeoutError(f"run {run_id} 未弹出交互")

    def wait_debug(run_id, paused_at=None, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state, _ = C.get(f"/api/test-runs/{run_id}")
            dbg = state.get("debug") or {}
            if state.get("status") != "RUNNING":
                return state
            if dbg.get("paused") and (paused_at is None or dbg.get("paused_at") == paused_at):
                return state
            time.sleep(0.05)
        raise TimeoutError(f"run {run_id} 未到调试暂停点 {paused_at}")

    def interact(run_id, iid, action, value=None, client=None):
        payload = {"interaction_id": iid, "action": action}
        if value is not None:
            payload["value"] = value
        return (client or C).post(f"/api/test-runs/{run_id}/interaction", payload)

    def abort_run(run_id):
        state = wait_popup(run_id)
        for it in state.get("interactions", []):
            interact(run_id, it["id"], "abort")
        return C.wait_run(run_id, timeout=15)

    def mes_config(**over):
        _, cfg, _ = C.get("/api/mes/config")
        cfg = {**cfg, **over}
        return C.put("/api/mes/config", {"config": cfg})

    # ================= 1. 扫码预检与 SN 边界 =================
    sn_ok = "DEMO-20261205-0001"
    st, b, _ = scan(sn_ok, sim_id)
    case("扫码合法 SN（DEMO-20261205-0001）预检通过",
         st == 200 and b.get("can_start") is True and b.get("attempt") == 1 and b.get("max_attempts") == 4
         and b.get("product_model") == "DEMO-100" and b.get("report") is None,
         "200 can_start=true attempt=1 max_attempts=4(默认复测3)", f"{st} {b}")

    st, b, _ = scan("demo-20261205-0001", sim_id)
    st2, b2, _ = scan("  AB12  ", sim_id)
    case("小写 SN 与首尾空白：默认正则允许小写、自动 strip",
         st == 200 and b.get("can_start") is True and st2 == 200 and b2.get("sn") == "AB12",
         "200（正则 ^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$ 允许小写；strip 后校验）",
         f"小写 {st}；带空白 {st2} sn={b2.get('sn') if isinstance(b2, dict) else b2}", boundary=True)

    st, b, _ = scan("AB12", sim_id)
    st2, b2, _ = scan("A" * 64, sim_id)
    case("SN 长度下界 4 与上界 64 均合法", st == 200 and st2 == 200,
         "200（4 位与 64 位都在规则内）", f"len4={st} len64={st2}", boundary=True)

    st, b, _ = scan("AB1", sim_id)
    st2, b2, _ = scan("A" * 65, sim_id)
    case("SN 长度 3 与 65 越界拒绝", st == 422 and st2 == 422 and "SN 格式" in detail(b),
         "422 SN 格式不符合规则", f"len3={st} len65={st2} {detail(b)}", boundary=True)

    st, b, _ = scan("", sim_id)
    st2, b2, _ = scan("A" * 129, sim_id)
    case("SN 空串与超 128 字符拒绝", st == 422 and st2 == 422,
         "422（请求体校验 min_length=1 max_length=128）", f"空={st} 129={st2}", boundary=True)

    bad1 = scan("SN#0001", sim_id)
    bad2 = scan("_ABC1", sim_id)
    bad3 = scan("DEMO 2026 0001", sim_id)
    case("SN 特殊字符/下划线开头/含空格拒绝",
         bad1[0] == bad2[0] == bad3[0] == 422,
         "422（# 非法、首字符必须字母数字、内部空格非法）",
         f"#={bad1[0]} _开头={bad2[0]} 空格={bad3[0]}", boundary=True)

    st, b, _ = scan(unique_sn(), 999999)
    st2, b2, _ = scan(unique_sn(), dis_id)
    case("流程不存在 / 已停用扫码 404", st == 404 and st2 == 404,
         "404 测试脚本不存在或已停用", f"不存在={st} 停用={st2}", boundary=True)

    # ================= 2. 执行全链路 =================
    sn_pass = unique_sn("BBP")
    state = do_run(sn_pass, sim_id)
    rid_pass = state.get("report_id")
    st, rep, _ = C.get(f"/api/reports/{rid_pass}")
    items_ok = (isinstance(rep, dict) and len(rep.get("items", [])) == 2
                and all(i.get("status") == "PASS" and i.get("actual") not in (None, "")
                        and i.get("expected") not in (None, "") and isinstance(i.get("duration_ms"), int)
                        and i.get("assertions") for i in rep.get("items", [])))
    case("仿真流程全链路 PASS：报告生成、明细实际值/期望/耗时齐全",
         state.get("status") == "PASS" and rid_pass and st == 200 and items_ok
         and rep.get("summary", {}).get("passed") == 2,
         "PASS + 报告 items 含 actual/expected/duration_ms/assertions",
         f"run={state.get('status')} report={st} items_ok={items_ok}")

    sn_tcp = unique_sn("BBT")
    state_tcp = do_run(sn_tcp, tcp_id)
    case("TCP 虚拟设备流程（AA55 协议）PASS",
         state_tcp.get("status") == "PASS" and state_tcp.get("report_id"),
         "PASS（电压≈12.3 / 温度≈41 / 自检=1 全部断言通过）",
         f"{state_tcp.get('status')} error={state_tcp.get('error')}")

    sn_fail = unique_sn("BBF")
    state_f = do_run(sn_fail, fail_id)
    st, rep_f, _ = C.get(f"/api/reports/{state_f.get('report_id')}")
    case("必失败流程 FAIL 且报告留档",
         state_f.get("status") == "FAIL" and st == 200 and rep_f.get("status") == "FAIL"
         and rep_f["items"][0]["status"] == "FAIL" and "断言失败" in rep_f["items"][0]["message"],
         "FAIL + FAIL 报告保留断言失败明细", f"{state_f.get('status')} 报告={st}")

    state_stop = do_run(unique_sn("BBS"), stop_id)
    it2 = state_stop["items"][1]
    case("on_fail=stop：失败后后续项标记未执行",
         state_stop.get("status") == "FAIL" and it2["status"] == "FAIL" and "前序测试失败" in (it2.get("message") or ""),
         "整体 FAIL，第二项 FAIL+前序测试失败本项未执行", f"{it2['status']} {it2.get('message')}")

    state_cont = do_run(unique_sn("BBC"), cont_id)
    itc = state_cont["items"]
    case("on_fail=continue：失败项之后继续执行",
         state_cont.get("status") == "FAIL" and itc[0]["status"] == "FAIL" and itc[1]["status"] == "PASS",
         "整体 FAIL 但第二项 PASS", f"{[i['status'] for i in itc]}")

    sn_var = unique_sn("BBV")
    s1 = do_run(sn_var, var_id)
    C.put(f"/api/protocols/{var_comm}", {"config": {**defaults["simulator"], "latency_ms": 10,
                                                    "responses": {"AT+VOLTAGE?": 12.3}}})
    s2 = do_run(sn_var, var_id)
    case("失败后复测通过（修改仿真响应 9.9→12.3）",
         s1.get("status") == "FAIL" and s2.get("status") == "PASS",
         "第一次 FAIL，第二次 PASS", f"{s1.get('status')} → {s2.get('status')}")
    st, lst, _ = C.get(f"/api/reports?sn={sn_var}")
    case("复测通过后历史 FAIL 报告仍保留",
         lst.get("total") == 2 and {i["status"] for i in lst["items"]} == {"PASS", "FAIL"},
         "两份报告（FAIL+PASS）都留档", f"total={lst.get('total')}")

    # ================= 3. 复测边界 =================
    st, b, _ = scan(sn_pass, sim_id)
    st2, b2, _ = start(sn_pass, sim_id)
    case("已 PASS 的 SN 同流程禁止再测（scan 与 POST 都拒绝）",
         b.get("can_start") is False and "已测试合格" in b.get("message", "") and st2 == 409,
         "scan can_start=false 已合格；POST 409", f"scan={b.get('message')} POST={st2}", boundary=True)

    st, b, _ = scan(sn_pass, tcp_id)
    case("已 PASS 的 SN 换其他流程仍可测（按 SN+流程判定）",
         b.get("can_start") is True and b.get("attempt") == 1,
         "can_start=true attempt=1", f"{b.get('can_start')} attempt={b.get('attempt')}", boundary=True)

    sn_f1 = unique_sn("BFR")
    do_run(sn_f1, fail1_id)
    st, b, _ = scan(sn_f1, fail1_id)
    case("流程 max_retests=1：失败后允许第 2/2 次",
         b.get("can_start") is True and b.get("attempt") == 2 and b.get("max_attempts") == 2
         and "允许复测" in b.get("message", ""),
         "attempt=2 max_attempts=2 允许复测", f"{b}", boundary=True)
    do_run(sn_f1, fail1_id, prescan=False)
    st, b, _ = scan(sn_f1, fail1_id)
    st2, b2, _ = start(sn_f1, fail1_id)
    case("达到 1+max_retests 上限后拒绝（scan 与 POST）",
         b.get("can_start") is False and "复测次数已用完" in b.get("message", "") and st2 == 409,
         "scan 拒绝 + POST 409 复测次数已用完", f"scan={b.get('message')} POST={st2}", boundary=True)

    st, b, _ = scan(sn_f1, sim_id)
    case("复测次数按流程独立累计（另一流程不受影响）",
         b.get("can_start") is True and b.get("attempt") == 1,
         "另一流程 attempt=1 可测", f"attempt={b.get('attempt')}", boundary=True)

    sn_f0 = unique_sn("BF0")
    do_run(sn_f0, fail0_id)
    st, b, _ = scan(sn_f0, fail0_id)
    st2, _, _ = start(sn_f0, fail0_id)
    case("max_retests=0：失败一次即禁止复测",
         b.get("can_start") is False and b.get("max_attempts") == 1 and st2 == 409,
         "max_attempts=1，失败后拒绝", f"max={b.get('max_attempts')} POST={st2}", boundary=True)

    sn_fd = unique_sn("BFD")
    do_run(sn_fd, fail_id)
    st, b, _ = scan(sn_fd, fail_id)
    case("流程未配置 max_retests 时跟随工位策略（默认 3）",
         b.get("max_attempts") == 4 and b.get("can_start") is True,
         "max_attempts=4(1+3)", f"max={b.get('max_attempts')}", boundary=True)
    C.put("/api/settings", {"max_retests": 0})
    st, b, _ = scan(sn_fd, fail_id)
    C.put("/api/settings", {"max_retests": 3})
    st2, b2, _ = scan(sn_fd, fail_id)
    case("工位策略 max_retests=0 语义：失败后不可复测；改回 3 恢复",
         b.get("max_attempts") == 1 and b.get("can_start") is False and b2.get("can_start") is True,
         "0→max_attempts=1 拒绝；3→可复测", f"0时={b.get('max_attempts')}/{b.get('can_start')} 3时={b2.get('can_start')}",
         boundary=True)

    st, lst, _ = C.get(f"/api/reports?sn={sn_f1}")
    fail_rpt = [i for i in lst["items"] if i["status"] == "FAIL"][0]["id"]
    C.delete(f"/api/reports/{fail_rpt}")
    st, b, _ = scan(sn_f1, fail1_id)
    released = b.get("can_start") is True and b.get("attempt") == 2
    C.post(f"/api/reports/{fail_rpt}/restore")
    st, b2, _ = scan(sn_f1, fail1_id)
    case("删除报告进回收站释放复测次数，恢复后重新计入",
         released and b2.get("can_start") is False,
         "删除后可复测；恢复后再次拒绝", f"删除后={b.get('can_start')} 恢复后={b2.get('can_start')}", boundary=True)

    # ================= 4. 工位占用 / 并发 =================
    sn_a, sn_c = unique_sn("BCA"), unique_sn("BCC")
    scan(sn_a, cf_id)
    st, r1, _ = start(sn_a, cf_id)
    wait_popup(r1["id"])
    st2, b2, _ = start(unique_sn("BCB"), cf_id)
    case("同一工位已有运行时再开测试 409", st2 == 409 and "正在执行" in detail(b2),
         "409 当前工位有测试正在执行", f"{st2} {detail(b2)}")

    st, b, _ = scan(sn_a, cf_id)
    case("运行中再扫同 SN：提示工位忙并带回 active_run_id",
         b.get("can_start") is False and b.get("active_run_id") == r1["id"] and "工位正在测试" in b.get("message", ""),
         "can_start=false active_run_id=运行中ID", f"{b.get('message')} active={b.get('active_run_id')}")

    scan(sn_c, cf_id, station="STATION-02")
    st, r2, _ = start(sn_c, cf_id, station="STATION-02")
    wait_popup(r2["id"])
    st, active, _ = C.get("/api/test-runs/active")
    ids = {r["id"] for r in active}
    case("不同工位并行运行，active 列表包含两条",
         st == 200 and r1["id"] in ids and r2["id"] in ids and len(active) >= 2,
         "两个工位的 RUNNING 都在 active 列表", f"active={len(active)}")

    st, b, _ = start(sn_a, cf_id, station="STATION-04")
    st2, b2, _ = scan(sn_a, cf_id, station="STATION-04")
    case("同一 SN 不允许同时在两个工位测（POST 409 / scan 拒绝）",
         st == 409 and "其他工位" in detail(b) and b2.get("can_start") is False,
         "409 该 SN 正在其他工位测试中", f"POST={st} {detail(b)}", boundary=True)

    C.put("/api/settings", {"max_parallel_tests": 2})
    sn_d = unique_sn("BCD")
    st, b, _ = start(sn_d, cf_id, station="STATION-03")
    st2, b2, _ = scan(sn_d, cf_id, station="STATION-03")
    C.put("/api/settings", {"max_parallel_tests": 8})
    case("达到 max_parallel_tests 上限拒绝新运行（POST 409 / scan 拒绝）",
         st == 409 and "最大并行测试数" in detail(b) and b2.get("can_start") is False,
         "409 已达最大并行测试数（2/2）", f"POST={st} {detail(b)}", boundary=True)

    f1 = abort_run(r1["id"])
    f2 = abort_run(r2["id"])
    st, active, _ = C.get("/api/test-runs/active")
    case("终止后工位释放，active 列表清空",
         f1.get("status") == "FAIL" and f2.get("status") == "FAIL" and active == [],
         "两次运行 FAIL（人为终止），active=[]", f"{f1.get('status')}/{f2.get('status')} active={len(active)}")

    # TCP 独占资源被暂停中的调试占用
    st, dbg_ex, _ = start(unique_sn("DBG"), excl_id, debug={"mode": "breakpoint", "breakpoints": []})
    wait_debug(dbg_ex["id"], "volt")
    sn_res = unique_sn("BRS")
    # 换到空闲工位，绕开工位占用判定，单独验证 TCP 独占资源冲突
    st, b, _ = scan(sn_res, excl_id, station="STATION-06")
    st2, b2, _ = start(sn_res, excl_id, station="STATION-06")
    case("独占 TCP 设备被调试占用：scan 拒绝 / POST 409",
         b.get("can_start") is False and "占用" in b.get("message", "") and st2 == 409 and "占用" in detail(b2),
         "scan 提示设备被占；POST 409 无法开始测试", f"scan={b.get('message')} POST={st2}", boundary=True)
    C.post(f"/api/test-runs/{dbg_ex['id']}/debug", {"command": "stop"})
    C.wait_run(dbg_ex["id"], timeout=15)

    # ================= 5. 人工交互 =================
    sn_i1 = unique_sn("BI1")
    scan(sn_i1, cf_id)
    st, ri1, _ = start(sn_i1, cf_id)
    state = wait_popup(ri1["id"])
    it = (state.get("interactions") or [{}])[0]
    case("confirm 动作暂停运行并给出待交互信息",
         state.get("status") == "RUNNING" and it.get("kind") == "confirm"
         and it.get("message") == "请确认指示灯已亮" and it.get("timeout_ms") is None,
         "RUNNING + interactions[confirm] 含提示文案", f"status={state.get('status')} it={it}")
    time.sleep(1.2)  # 故意让员工等一会儿，验证等待不计入测试项耗时
    st, b, _ = interact(ri1["id"], it["id"], "confirm")
    final = C.wait_run(ri1["id"], timeout=15)
    case("POST interaction confirm 后继续执行并 PASS",
         st == 200 and final.get("status") == "PASS",
         "200 → 运行 PASS", f"{st} → {final.get('status')}")
    dur = final["items"][0]["duration_ms"]
    case("人工确认等待时间不计入测试项 duration_ms",
         isinstance(dur, int) and dur < 1000,
         "等待 1.2s 后确认，项耗时 <1000ms", f"duration_ms={dur}", boundary=True)
    st, b, _ = interact(ri1["id"], it["id"], "confirm")
    st2, b2, _ = interact(ri1["id"], "no-such-interaction", "confirm")
    case("重复提交 / 不存在的交互 ID 返回 409（幂等拒绝）",
         st == 409 and st2 == 409 and "已被处理" in detail(b),
         "409 该交互不存在或已被处理", f"重复={st} 不存在={st2}", boundary=True)

    sn_i2 = unique_sn("BI2")
    scan(sn_i2, if_id)
    st, ri2, _ = start(sn_i2, if_id)
    state = wait_popup(ri2["id"])
    it2 = state["interactions"][0]
    ok_meta = it2.get("kind") == "input" and it2.get("min") == 10 and it2.get("max") == 20 and it2.get("unit") == "V"
    st1, b1, _ = interact(ri2["id"], it2["id"], "input", "15")
    st2, b2, _ = interact(ri2["id"], it2["id"], "input", True)
    st3, b3, _ = interact(ri2["id"], it2["id"], "confirm")
    case("input 弹窗元数据齐全；非数值/布尔/操作类型不符均 422",
         ok_meta and st1 == st2 == st3 == 422 and "操作类型与弹窗不符" in detail(b3),
         "kind/min/max/unit 正确；字符串、bool、confirm 都 422",
         f"meta={ok_meta} str={st1} bool={st2} confirm={st3} {detail(b3)}", boundary=True)
    st_lo, blo, _ = interact(ri2["id"], it2["id"], "input", 9.99)
    st_hi, bhi, _ = interact(ri2["id"], it2["id"], "input", 20.01)
    case("input 越界拒绝：9.99<min 与 20.01>max 均 422",
         st_lo == 422 and "不能小于 10" in detail(blo) and st_hi == 422 and "不能大于 20" in detail(bhi),
         "422 输入值不能小于 10 / 不能大于 20", f"{st_lo} {detail(blo)}；{st_hi} {detail(bhi)}", boundary=True)
    st, b, _ = interact(ri2["id"], it2["id"], "input", 10)
    fin2 = C.wait_run(ri2["id"], timeout=15)
    case("input 下边界 min=10 可提交并 PASS", st == 200 and fin2.get("status") == "PASS",
         "200 → PASS", f"{st} → {fin2.get('status')}", boundary=True)

    sn_i3 = unique_sn("BI3")
    scan(sn_i3, if_id)
    st, ri3, _ = start(sn_i3, if_id)
    it3 = wait_popup(ri3["id"])["interactions"][0]
    st, b, _ = interact(ri3["id"], it3["id"], "input", 20)
    fin3 = C.wait_run(ri3["id"], timeout=15)
    st_r, rep3, _ = C.get(f"/api/reports/{fin3.get('report_id')}")
    case("input 上边界 max=20 可提交；整数保持整数写入报告",
         st == 200 and fin3.get("status") == "PASS" and rep3["items"][0]["actual"] == "20",
         "PASS，报告实际值为 '20'（不是 20.0）", f"{fin3.get('status')} actual={rep3['items'][0]['actual']}", boundary=True)

    st, b, _ = interact("run_does_not_exist", "whatever", "confirm")
    case("对不存在的 run 提交交互应 404（API.md 约定）",
         st == 404, "404 运行不存在", f"{st} {detail(b)}", boundary=True,
         severity="low",
         bug={
             "summary": "对不存在的运行提交人工交互返回 409「该交互不存在或已被处理」，而非 API.md 约定的 404「运行不存在」",
             "root_cause": "respond_interaction 不校验 run 是否存在；executor.interaction_response 只查交互登记表，"
                           "查不到一律返回结果码 gone，接口层把 gone/busy 统一映射成 409，无法区分「运行不存在」与「交互已处理」",
             "location": "src/testsystem/app.py:2835-2837; src/testsystem/executor.py:679-682",
             "reproduce": "POST /api/test-runs/run_does_not_exist/interaction {interaction_id:'whatever',action:'confirm'} → 409",
             "severity": "low",
             "suggestion": "在 respond_interaction 里先校验运行存在（不存在抛 404 运行不存在），再走交互受理，符合 docs/API.md:207 的错误约定",
         })

    sn_i4 = unique_sn("BI4")
    scan(sn_i4, cf_id)
    st, ri4, _ = start(sn_i4, cf_id)
    it4 = wait_popup(ri4["id"])["interactions"][0]
    st, b, _ = interact(ri4["id"], it4["id"], "abort")
    fin4 = C.wait_run(ri4["id"], timeout=15)
    msgs = [i.get("message") or "" for i in fin4["items"]]
    case("abort 终止整次测试：FAIL + 终止文案",
         st == 200 and fin4.get("status") == "FAIL" and fin4.get("error") == "操作员终止了测试"
         and "操作员终止测试" in msgs[0] and "本项未执行" in msgs[1],
         "FAIL error=操作员终止了测试，后续项未执行", f"{fin4.get('error')} msgs={msgs}")

    sn_i5 = unique_sn("BI5")
    state_t = do_run(sn_i5, tf_id)
    titem = state_t["items"][0]
    case("confirm 超时（timeout_ms=200，retries=1）：两次弹窗均超时判 FAIL",
         state_t.get("status") == "FAIL" and titem["attempts"] == 2 and "超时" in (titem.get("message") or ""),
         "FAIL attempts=2 超时文案", f"{state_t.get('status')} attempts={titem['attempts']} {titem.get('message')}",
         boundary=True)

    # ================= 6. 调试模式 =================
    sn_dbg = unique_sn("DBG")
    st, d1, _ = start(sn_dbg, sim_id, debug={"mode": "breakpoint", "breakpoints": ["selftest"]})
    state = wait_debug(d1["id"], "volt")
    case("断点调试启动即暂停在第一个测试项前",
         st == 201 and state["debug_run"] is True and state["debug"]["paused"] is True
         and state["debug"]["paused_at"] == "volt" and state["debug"]["start_mode"] == "breakpoint",
         "201 debug_run=true paused@volt", f"{st} paused_at={state['debug'].get('paused_at')}")

    st, da, _ = C.get("/api/test-runs/debug-active")
    st2, active, _ = C.get("/api/test-runs/active")
    case("debug-active 找回调试运行；active 列表不含调试",
         isinstance(da, dict) and da.get("id") == d1["id"] and all(r["id"] != d1["id"] for r in active),
         "debug-active=该运行；active 不含它", f"debug-active={da and da.get('id')} active={len(active)}")

    st, b, _ = scan(unique_sn("BSY"), sim_id)
    st2, b2, _ = start(unique_sn("BSY"), sim_id)
    case("暂停中的调试占着工位：scan 拒绝且不给 active_run_id，POST 409",
         b.get("can_start") is False and b.get("active_run_id") is None and "单步调试" in b.get("message", "")
         and st2 == 409 and "单步调试" in detail(b2),
         "scan 提示调试占用 active_run_id=null；POST 409", f"scan={b.get('message')} POST={st2}", boundary=True)

    st, b, _ = start(unique_sn("DB2"), sim_id, station="STATION-05", debug={"mode": "breakpoint"})
    case("已有调试运行时再开调试 409", st == 409 and "已有调试运行" in detail(b),
         "409 已有调试运行在进行", f"{st} {detail(b)}", boundary=True)

    st, b, _ = C.post(f"/api/test-runs/{d1['id']}/debug", {"command": "step"})
    state = wait_debug(d1["id"], "selftest")
    volt_item = [i for i in state["items"] if i["item_id"] == "volt"][0]
    case("单步 step：执行当前项后暂停在下一项",
         st == 200 and state["debug"]["paused_at"] == "selftest" and volt_item["status"] == "PASS",
         "volt PASS，暂停@selftest", f"paused_at={state['debug'].get('paused_at')} volt={volt_item['status']}")

    st, b, _ = C.post(f"/api/test-runs/{d1['id']}/debug", {"command": "continue"})
    fin = C.wait_run(d1["id"], timeout=15)
    st2, lst, _ = C.get(f"/api/reports?sn={sn_dbg}")
    case("继续 continue：命中断点后继续到结束；调试不生成报告",
         fin.get("status") == "PASS" and fin.get("report_id") is None and lst.get("total") == 0
         and fin["debug"]["finished"] is True,
         "PASS report_id=null 报告数 0 debug.finished=true",
         f"{fin.get('status')} report={fin.get('report_id')} 报告数={lst.get('total')}")

    st, d2, _ = start(unique_sn("DB3"), sim_id, debug={"mode": "breakpoint"})
    wait_debug(d2["id"], "volt")
    st, b, _ = C.post(f"/api/test-runs/{d2['id']}/debug", {"command": "stop"})
    fin2 = C.wait_run(d2["id"], timeout=15)
    case("stop 中止调试：按操作员终止收尾，无报告",
         st == 200 and fin2.get("status") == "FAIL" and "中止" in (fin2.get("error") or "")
         and fin2.get("report_id") is None,
         "FAIL error 含中止，report_id=null", f"{fin2.get('status')} {fin2.get('error')}")

    st, b, _ = C.post(f"/api/test-runs/{ri1['id']}/debug", {"command": "step"})
    st2, b2, _ = C.post(f"/api/test-runs/{d2['id']}/debug", {"command": "step"})
    case("对非调试运行 / 已结束的调试发命令 409", st == 409 and st2 == 409,
         "409 该运行当前未处于调试暂停状态", f"正式运行={st} 已结束={st2}", boundary=True)

    st1, b1, _ = C.post(f"/api/test-runs/{d2['id']}/debug", {"command": "fast"})
    sn_tmp = unique_sn("DBX")
    st2, b2, _ = start(sn_tmp, sim_id, debug={"mode": "bogus"})
    st3, b3, _ = start(sn_tmp, sim_id, debug={"mode": "only"})
    st4, b4, _ = start(sn_tmp, sim_id, debug={"mode": "only", "target": "nope"})
    case("非法调试参数 422：command/mode/缺 target/target 不存在",
         st1 == st2 == st3 == st4 == 422,
         "全部 422", f"command={st1} mode={st2} 缺target={st3} 坏target={st4}", boundary=True)

    st, d3, _ = start(unique_sn("DB4"), sim_id, debug={"mode": "only", "target": "selftest"})
    fin3 = C.wait_run(d3["id"], timeout=15)
    volt3 = [i for i in fin3["items"] if i["item_id"] == "volt"][0]
    case("only 模式只执行选中测试项",
         fin3.get("status") == "PASS" and volt3["status"] == "PENDING" and "只执行选中" in (volt3.get("message") or "")
         and fin3["debug"]["target_done"] is True and fin3.get("report_id") is None,
         "selftest 执行，volt 保持 PENDING+说明", f"{fin3.get('status')} volt={volt3['status']} {volt3.get('message')}")

    st, d4, _ = start(unique_sn("DB5"), sim_id, debug={"mode": "from", "target": "selftest"})
    fin4 = C.wait_run(d4["id"], timeout=15)
    volt4 = [i for i in fin4["items"] if i["item_id"] == "volt"][0]
    case("from 模式跳过目标之前的测试项",
         fin4.get("status") == "PASS" and volt4["status"] == "PENDING" and "从选中的步骤开始" in (volt4.get("message") or ""),
         "volt 跳过，selftest 起执行", f"{fin4.get('status')} volt={volt4['status']}")

    st, d5, _ = start(sn_pass, sim_id, debug={"mode": "only", "target": "selftest"})
    ok_dbg = st == 201
    if ok_dbg:
        C.wait_run(d5["id"], timeout=15)
    case("调试不受已合格限制（同一 PASS SN 可调试）", ok_dbg,
         "201（调试跳过合格/复测闸门）", f"{st} {detail(b) if not ok_dbg else ''}", boundary=True)

    st, b, _ = OP.post("/api/test-runs", {"sn": unique_sn("OPD"), "script_id": sim_id, "debug": {"mode": "breakpoint"}})
    st2, b2, _ = OP.get("/api/test-runs/debug-active")
    case("操作工无流程编排权限：调试启动与 debug-active 均 403", st == 403 and st2 == 403,
         "403", f"启动={st} debug-active={st2}")
    st, b, _ = scan(unique_sn("OPS"), sim_id, client=OP)
    case("操作工有生产测试权限可扫码", st == 200 and b.get("can_start") is True,
         "200 can_start=true", f"{st}")

    # ================= 7. 报告中心 =================
    st, allr, _ = C.get("/api/reports")
    total_all = allr["total"]
    sorted_ok = allr["items"] == sorted(allr["items"], key=lambda x: x["finished_at"], reverse=True)
    case("报告列表返回全部报告并按完成时间倒序", st == 200 and total_all >= 10 and sorted_ok,
         "200 total>=10 倒序", f"total={total_all} sorted={sorted_ok}")

    st, b, _ = C.get(f"/api/reports?sn={sn_pass}")
    case("SN 模糊筛选", st == 200 and b["total"] >= 1 and all(sn_pass in i["sn"] for i in b["items"]),
         "只含该 SN 的报告", f"total={b.get('total')}")

    stp, bp, _ = C.get("/api/reports?status=PASS")
    stf, bf, _ = C.get("/api/reports?status=FAIL")
    case("结果筛选 PASS / FAIL",
         all(i["status"] == "PASS" for i in bp["items"]) and all(i["status"] == "FAIL" for i in bf["items"])
         and bp["total"] + bf["total"] == total_all,
         "PASS+FAIL 数量之和=总数", f"PASS={bp['total']} FAIL={bf['total']} 总={total_all}")

    st, b, _ = C.get("/api/reports?status=BAD")
    st2, b2, _ = C.get("/api/reports?mes_status=BOGUS")
    case("非法 status / mes_status 筛选值 422", st == 422 and st2 == 422,
         "422 筛选值无效", f"status={st} mes_status={st2}", boundary=True)

    st, b, _ = C.get("/api/reports?mes_status=PENDING")
    case("mes_status=PENDING 筛选（尚未上传）",
         st == 200 and b["total"] >= 1 and all(i["mes_status"] == "PENDING" for i in b["items"]),
         "全部 PENDING", f"total={b.get('total')}")

    stm, bm, _ = C.get("/api/reports?product_model=DEMO-100")
    sts, bs, _ = C.get("/api/reports?station=STATION-02")
    case("产品型号 / 工站筛选",
         all(i["product_model"] == "DEMO-100" for i in bm["items"]) and bs["total"] >= 1
         and all(i["station"] == "STATION-02" for i in bs["items"]),
         "型号全匹配；STATION-02 有并发阶段报告", f"型号={bm['total']} 工站={bs['total']}")

    today = time.strftime("%Y-%m-%d")
    yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    st1, b1, _ = C.get(f"/api/reports?date_from={today}")
    st2, b2, _ = C.get(f"/api/reports?date_to={yesterday}")
    case("本地日期筛选：今天起=全部，昨天止=0",
         b1["total"] == total_all and b2["total"] == 0,
         "date_from=今天 全量；date_to=昨天 0", f"from={b1['total']} to={b2['total']}", boundary=True)
    st, b, _ = C.get("/api/reports?date_from=2026-13-99")
    case("非法日期格式 422", st == 422 and "YYYY-MM-DD" in detail(b),
         "422 日期格式应为 YYYY-MM-DD", f"{st} {detail(b)}", boundary=True)

    st, b, _ = C.get(f"/api/reports?sn={sn_var}&status=FAIL")
    case("组合筛选 sn+status", b["total"] == 1 and b["items"][0]["status"] == "FAIL",
         "1 条 FAIL", f"total={b.get('total')}")

    s0 = C.get("/api/reports?limit=0")
    s201 = C.get("/api/reports?limit=201")
    sneg = C.get("/api/reports?offset=-1")
    case("分页边界 limit=0 / limit=201 / offset=-1 均 422",
         s0[0] == s201[0] == sneg[0] == 422,
         "422（limit 1~200，offset>=0）", f"{s0[0]}/{s201[0]}/{sneg[0]}", boundary=True)
    s200 = C.get("/api/reports?limit=200")
    sbig = C.get("/api/reports?offset=999999")
    sp1 = C.get("/api/reports?limit=1&offset=1")
    case("分页边界 limit=200 合法 / 超大 offset 空页 / offset 翻页一致",
         s200[0] == 200 and sbig[1]["items"] == [] and sbig[1]["total"] == total_all
         and sp1[1]["items"][0]["id"] == allr["items"][1]["id"],
         "200；空 items 但 total 不变；第 2 条一致",
         f"limit200={s200[0]} 大offset={len(sbig[1]['items'])} 翻页一致={sp1[1]['items'][0]['id'] == allr['items'][1]['id']}",
         boundary=True)

    st, csv_text, hdr = C.get("/api/reports?status=FAIL".replace("/api/reports?", "/api/reports/export.csv?"))
    hl = {k.lower(): v for k, v in hdr.items()}  # uvicorn 响应头为小写
    lines = [ln for ln in csv_text.split("\r\n") if ln]
    case("export.csv 带 BOM、中文表头不乱码、行数与筛选一致",
         st == 200 and csv_text.startswith("\ufeff") and "报告编号" in lines[0] and "测试流程" in lines[0]
         and len(lines) == bf["total"] + 1 and "text/csv" in hl.get("content-type", ""),
         "BOM+中文表头+FAIL 行数一致", f"st={st} BOM={csv_text.startswith(chr(0xfeff))} 行={len(lines)} 期望={bf['total'] + 1} ct={hl.get('content-type')}")
    st, csv2, _ = C.get(f"/api/reports/export.csv?sn={sn_var}")
    case("export.csv 跟随 sn 筛选", st == 200 and len([ln for ln in csv2.split("\r\n") if ln]) == 3 and sn_var in csv2,
         "表头+2 行（该 SN 两份报告）", f"行数={len([ln for ln in csv2.split(chr(13) + chr(10)) if ln])}")

    st, dl, hdr = C.get(f"/api/reports/{rid_pass}/download")
    disp = {k.lower(): v for k, v in hdr.items()}.get("content-disposition", "")
    case("download 返回完整报告 JSON 附件",
         st == 200 and dl.get("report_no") and dl.get("items") and dl.get("sn") == sn_pass
         and ".json" in disp,
         "JSON 含 report_no/sn/items + attachment 文件名", f"{st} disp={disp}")

    st, rep, _ = C.get(f"/api/reports/{rid_pass}")
    case("报告详情结构完整（脚本快照/汇总/明细）",
         st == 200 and rep.get("script", {}).get("id") == sim_id and rep.get("summary", {}).get("total") == 2
         and rep.get("report_no") and rep.get("station"),
         "script.id/summary/report_no/station 齐全", f"{st}")

    g1 = C.get("/api/reports/rpt_not_exist")
    g2 = C.get("/api/reports/rpt_not_exist/download")
    g3 = C.get("/api/reports/rpt_not_exist/upload-logs")
    case("不存在的报告：详情/下载/上传日志均 404", g1[0] == g2[0] == g3[0] == 404,
         "404", f"{g1[0]}/{g2[0]}/{g3[0]}", boundary=True)

    # ================= 8. 回收站 =================
    st, b, _ = C.delete(f"/api/reports/{state_f['report_id']}")
    rid_f = state_f["report_id"]
    st2, lst, _ = C.get("/api/reports?deleted=true")
    st3, lst3, _ = C.get(f"/api/reports?sn={sn_fail}")
    case("DELETE 进回收站：deleted=true 可见、普通列表不可见",
         st == 200 and b["report"]["deleted_at"] and any(i["id"] == rid_f for i in lst["items"])
         and lst3["total"] == 0,
         "回收站可见，正常列表消失", f"del={st} 回收站={lst['total']} 正常={lst3['total']}")
    st, b, _ = C.delete(f"/api/reports/{rid_f}")
    case("重复 DELETE 409 已在回收站", st == 409, "409", f"{st} {detail(b)}", boundary=True)
    st, b, _ = C.post(f"/api/reports/{rid_f}/restore")
    st2, b2, _ = C.post(f"/api/reports/{rid_f}/restore")
    case("restore 恢复；对未删除报告 restore 409",
         st == 200 and b["report"]["deleted_at"] is None and st2 == 409,
         "200 恢复；再恢复 409 不在回收站", f"{st}/{st2}", boundary=True)
    st, b, _ = C.delete(f"/api/reports/{rid_f}/purge")
    case("彻底删除未进回收站的报告 409", st == 409 and "只能彻底删除回收站" in detail(b),
         "409", f"{st} {detail(b)}", boundary=True)
    C.delete(f"/api/reports/{rid_f}")
    st, b, _ = C.delete(f"/api/reports/{rid_f}/purge")
    g1 = C.get(f"/api/reports/{rid_f}")
    g2 = C.get(f"/api/test-runs/{state_f['id']}")
    case("purge 彻底删除：报告与运行记录都 404",
         st == 200 and g1[0] == 404 and g2[0] == 404,
         "200 → 报告 404、运行 404", f"purge={st} report={g1[0]} run={g2[0]}")

    et1, et2 = unique_sn("BET"), unique_sn("BET")
    r_et1 = do_run(et1, fail0_id)
    r_et2 = do_run(et2, fail0_id)
    C.delete(f"/api/reports/{r_et1['report_id']}")
    C.delete(f"/api/reports/{r_et2['report_id']}")
    st, b, _ = C.post("/api/reports/empty-trash")
    st2, lst, _ = C.get("/api/reports?deleted=true")
    case("empty-trash 批量清空回收站", st == 200 and b.get("count") == 2 and lst["total"] == 0,
         "count=2，回收站空", f"count={b.get('count')} 剩余={lst['total']}")

    st_del = OP.delete(f"/api/reports/{rid_pass}")
    st_purge = OP.delete(f"/api/reports/{rid_pass}/purge")
    st_rest = OP.post(f"/api/reports/{rid_pass}/restore")
    st_empty = OP.post("/api/reports/empty-trash")
    case("非管理员 DELETE/purge/restore/empty-trash 均 403",
         st_del[0] == st_purge[0] == st_rest[0] == st_empty[0] == 403,
         "全部 403", f"{st_del[0]}/{st_purge[0]}/{st_rest[0]}/{st_empty[0]}")
    st, b, _ = OP.get("/api/reports?deleted=true")
    case("非管理员查回收站 403", st == 403, "403", f"{st}")
    rid_stop = state_stop["report_id"]
    C.delete(f"/api/reports/{rid_stop}")
    st, b, _ = OP.get(f"/api/reports/{rid_stop}")
    C.post(f"/api/reports/{rid_stop}/restore")
    case("回收站中的报告对非管理员按 404 处理", st == 404, "404", f"{st}", boundary=True)

    st, logs, _ = C.get("/api/audit-logs?limit=500")
    actions = {i["action"] for i in logs["items"]}
    need = {"删除报告", "恢复报告", "彻底删除报告", "清空回收站"}
    case("回收站各步操作均有审计记录", need.issubset(actions),
         "审计含删除/恢复/彻底删除/清空回收站", f"缺失={need - actions}")

    # ================= 9. MES 上传 =================
    st, b, _ = C.post(f"/api/reports/{rid_pass}/upload")
    st2, rep, _ = C.get(f"/api/reports/{rid_pass}")
    st3, logs, _ = C.get(f"/api/reports/{rid_pass}/upload-logs")
    case("默认 endpoint 不可达：上传 502、状态 FAILED、日志留痕",
         st == 502 and rep["mes_status"] == "FAILED" and logs and logs[0]["success"] is False
         and "网络连接失败" in logs[0]["response"],
         "502 + FAILED + upload-logs 错误原文", f"{st} {rep['mes_status']} log={logs[0]['response'][:60] if logs else None}")

    mes_config(endpoint=f"http://127.0.0.1:{MES_PORT}/api/mes/test-reports")
    n_before = len(env.mes.received)
    st, b, _ = C.post(f"/api/reports/{rid_pass}/upload")
    got = env.mes.received[-1] if len(env.mes.received) > n_before else {}
    st2, rep, _ = C.get(f"/api/reports/{rid_pass}")
    case("修复 endpoint 后重试成功：SUCCESS + 虚拟 MES 收到报文 + Idempotency-Key",
         st == 200 and b.get("status") == "SUCCESS" and rep["mes_status"] == "SUCCESS"
         and got.get("idempotency_key") == rep["report_no"]
         and got.get("payload", {}).get("event") == "production_test.completed"
         and got.get("payload", {}).get("data", {}).get("report_no") == rep["report_no"],
         "SUCCESS；报文 event/idempotencyKey/data 正确", f"{st} key={got.get('idempotency_key')}")
    n_before = len(env.mes.received)
    st, b, _ = C.post(f"/api/reports/{rid_pass}/upload")
    case("重复上传幂等：直接返回 SUCCESS 不再发报文",
         st == 200 and b.get("status") == "SUCCESS" and len(env.mes.received) == n_before,
         "SUCCESS 且 received 不增加", f"{st} {b} 新增={len(env.mes.received) - n_before}", boundary=True)

    st, pv, _ = C.get("/api/mes/preview")
    case("preview 报文结构（event/idempotencyKey/data，不发送）",
         st == 200 and pv.get("event") == "production_test.completed" and pv.get("idempotencyKey")
         and isinstance(pv.get("data"), dict) and pv["data"].get("report_no"),
         "mapped 模板渲染最新报告", f"{st} keys={list(pv) if isinstance(pv, dict) else pv}")

    bad_cfgs = [
        mes_config(endpoint="ftp://x/y"),
        mes_config(method="GET"),
        mes_config(timeout_seconds=0),
        mes_config(timeout_seconds=121),
        mes_config(payload_mode="xml"),
        mes_config(repeat_test_guard={"enabled": "yes"}),
    ]
    case("MES 配置边界：非法 endpoint/method/超时 0 与 121/payload_mode/guard 类型均 422",
         all(s == 422 for s, _, _ in bad_cfgs),
         "全部 422", f"{[s for s, _, _ in bad_cfgs]}", boundary=True)

    C.delete(f"/api/reports/{rid_pass}")
    st, b, _ = C.post(f"/api/reports/{rid_pass}/upload")
    C.post(f"/api/reports/{rid_pass}/restore")
    case("回收站中的报告禁止上传 409", st == 409 and "回收站" in detail(b),
         "409 请先恢复再上传", f"{st} {detail(b)}", boundary=True)

    C.put("/api/settings", {"auto_upload": True})
    sn_au = unique_sn("BAU")
    state_au = do_run(sn_au, sim_id)
    deadline = time.monotonic() + 10
    au_status = None
    while time.monotonic() < deadline:
        _, rep_au, _ = C.get(f"/api/reports/{state_au['report_id']}")
        au_status = rep_au.get("mes_status")
        if au_status == "SUCCESS":
            break
        time.sleep(0.2)
    C.put("/api/settings", {"auto_upload": False})
    case("auto_upload=true：报告完成后自动上传 SUCCESS", au_status == "SUCCESS",
         "10s 内 mes_status=SUCCESS", f"{au_status}")

    mes_config(payload_mode="full")
    rid_tcp = state_tcp["report_id"]
    n_before = len(env.mes.received)
    st, b, _ = C.post(f"/api/reports/{rid_tcp}/upload")
    got = env.mes.received[-1] if len(env.mes.received) > n_before else {}
    mes_config(payload_mode="mapped")
    case("payload_mode=full：直接发送完整报告 JSON",
         st == 200 and got.get("payload", {}).get("report_no") and "items" in got.get("payload", {}),
         "报文顶层即报告字段", f"{st} keys={list(got.get('payload', {}))[:5]}")

    # ================= 10. MES 主数据 =================
    st, b, _ = C.post("/api/mes/products", {"code": "BB-PROD", "name": "黑盒产品", "spec": "BB-1"})
    case("新增本地产品", st == 201 and b["item"]["source"] == "本地" and b["item"]["enabled"] is True,
         "201 source=本地 enabled=true（API.md:195 约定 source:\"MES\"|\"本地\"）", f"{st} {b.get('item')}",
         severity="low",
         bug={
             "summary": "主数据接口 source 字段实际返回 'local'/'mes'，与 API.md 约定的 \"本地\"/\"MES\" 枚举不一致（文档契约缺陷）",
             "root_cause": "_serialize 直接透传数据库 source 枚举 local/mes；中文枚举只在前端 MesPage.vue:553 显示层映射，"
                           "API.md:195 却把显示值写成了接口返回值，按文档对接的第三方会解析失败",
             "location": "src/testsystem/mes_master.py:311; docs/API.md:195",
             "reproduce": "POST /api/mes/products {code:'BB-PROD',name:'黑盒产品'} → 201 item.source='local'（文档约定 '本地'）",
             "severity": "low",
             "suggestion": "修订 API.md 明确 source 枚举为 local/mes（或后端序列化时映射为中文），保持文档与接口一致",
         })
    st, b, _ = C.post("/api/mes/products", {"code": "BB-PROD", "name": "重复"})
    case("产品编号重复 409", st == 409 and "已存在" in detail(b), "409", f"{st} {detail(b)}", boundary=True)
    s1 = C.post("/api/mes/products", {"code": "", "name": "x"})
    s2 = C.post("/api/mes/products", {"code": "BB-X", "name": ""})
    s3 = C.post("/api/mes/products", {"code": "C" * 65, "name": "x"})
    case("产品编号空 / 名称空 / 编号超 64 均 422",
         s1[0] == s2[0] == s3[0] == 422, "422", f"{s1[0]}/{s2[0]}/{s3[0]}", boundary=True)
    st, b, _ = C.put("/api/mes/products/BB-PROD", {"name": "黑盒产品改"})
    st2, b2, _ = C.put("/api/mes/products/BB-PROD", {"enabled": False})
    case("本地产品改名；只发 enabled 不覆盖名称（exclude_unset）",
         st == 200 and b["item"]["name"] == "黑盒产品改" and st2 == 200
         and b2["item"]["enabled"] is False and b2["item"]["name"] == "黑盒产品改",
         "改名成功；停用后名称保留", f"{b['item']['name']} / {b2['item']}")
    s1 = C.put("/api/mes/products/NO-SUCH", {"name": "x"})
    s2 = C.delete("/api/mes/products/NO-SUCH")
    st, b, _ = C.delete("/api/mes/products/BB-PROD")
    s3 = C.delete("/api/mes/products/BB-PROD")
    case("不存在的产品 PUT/DELETE 404；本地产品可删、重复删 404",
         s1[0] == s2[0] == 404 and st == 200 and s3[0] == 404,
         "404/404/200/404", f"{s1[0]}/{s2[0]}/{st}/{s3[0]}", boundary=True)

    st, b, _ = C.post("/api/mes/stations", {"code": "BB-ST", "name": "黑盒工站", "line": "L01"})
    st2, b2, _ = C.post("/api/mes/stations", {"code": "BB-ST", "name": "重复"})
    st3, b3, _ = C.put("/api/mes/stations/BB-ST", {"line": "L02"})
    st4, b4, _ = C.delete("/api/mes/stations/BB-ST")
    case("工站 CRUD：新增/重复 409/改产线/删除",
         st == 201 and st2 == 409 and st3 == 200 and b3["item"]["line"] == "L02" and st4 == 200,
         "201/409/200/200", f"{st}/{st2}/{st3}/{st4}")

    st, b, _ = C.post("/api/mes/sync", {"target": "both"})
    st2, prods, _ = C.get("/api/mes/products")
    codes = {i["code"] for i in prods["items"]}
    case("模拟器同步主数据：25 产品 + 20 工站",
         st == 200 and b["products"]["added"] == 25 and b["stations"]["added"] == 20
         and "DEMO-100" in codes and "STATION-01" in {i["code"] for i in C.get("/api/mes/stations")[1]["items"]},
         "added=25/20，含 DEMO-100/STATION-01", f"{st} {b}")
    st, b, _ = C.post("/api/mes/sync", {"target": "products"})
    st2, b2, _ = C.post("/api/mes/sync", {"target": "bogus"})
    case("sync 只同步 products 时只返回该键；非法 target 422",
         st == 200 and set(b) == {"products"} and st2 == 422,
         "仅 products 键；422", f"keys={list(b) if isinstance(b, dict) else b} bogus={st2}", boundary=True)

    st, b, _ = C.put("/api/mes/products/DEMO-100", {"name": "改名"})
    st2, b2, _ = C.put("/api/mes/products/DEMO-100", {"enabled": False})
    st3, b3, _ = C.delete("/api/mes/products/DEMO-100")
    C.put("/api/mes/products/DEMO-100", {"enabled": True})
    case("MES 同步行：改名 422、仅可启停、禁止本地删除 409",
         st == 422 and st2 == 200 and b2["item"]["enabled"] is False and st3 == 409,
         "422/200/409", f"{st}/{st2}/{st3}", boundary=True)

    C.put("/api/mes/products/SIM-200", {"enabled": False})
    st, b, _ = C.post("/api/scripts", {"definition": named(SIMULATOR_FLOW, "黑盒-停用产品流程", product_model="SIM-200")})
    C.put("/api/mes/products/SIM-200", {"enabled": True})
    case("停用产品不能绑定新流程 422", st == 422 and "已停用" in detail(b),
         "422 产品已停用", f"{st} {detail(b)}", boundary=True)
    st, b, _ = C.post("/api/scripts", {"definition": named(SIMULATOR_FLOW, "黑盒-未知产品流程", product_model="NO-PROD")})
    case("主数据非空时未知产品不能绑定 422", st == 422 and "不在产品主数据" in detail(b),
         "422", f"{st} {detail(b)}", boundary=True)

    bound_def = named(SIMULATOR_FLOW, "黑盒-绑定工站流程", station_code="STATION-02")
    bound_id = mk_flow(bound_def)
    sn_bf = unique_sn("BBF")
    scan(sn_bf, bound_id, station="STATION-02")
    st, b, _ = start(sn_bf, bound_id, station="STATION-01")
    case("流程绑定工站与所选工站不一致 409", st == 409 and "绑定工站" in detail(b),
         "409", f"{st} {detail(b)}", boundary=True)
    st, b, _ = scan(sn_bf, bound_id, station="STATION-02")
    state_bf = do_run(sn_bf, bound_id, station="STATION-02", prescan=False)
    case("绑定工站一致可执行；scan 带出主数据产品型号",
         b.get("product_model") == "DEMO-100" and state_bf.get("status") == "PASS"
         and state_bf.get("station") == "STATION-02",
         "PASS@STATION-02 product_model=DEMO-100", f"{state_bf.get('status')}@{state_bf.get('station')}")

    _, cfg, _ = C.get("/api/mes/config")
    cfg["master_data"] = {**cfg["master_data"], "mode": "http",
                          "products": {**cfg["master_data"]["products"], "url": f"http://127.0.0.1:{STUB_PORT}/products"},
                          "stations": {**cfg["master_data"]["stations"], "url": f"http://127.0.0.1:{STUB_PORT}/stations"}}
    C.put("/api/mes/config", {"config": cfg})
    st, b, _ = C.post("/api/mes/sync", {"target": "both"})
    st2, prods, _ = C.get("/api/mes/products")
    http_row = next((i for i in prods["items"] if i["code"] == "HTTP-100"), None)
    case("HTTP 模式同步（本地桩 MES）：按 items_path/field_map 拉取",
         st == 200 and b["products"]["added"] == 1 and b["stations"]["added"] == 1
         and http_row and http_row["name"] == "HTTP 同步产品" and http_row["source"] == "MES",
         "added=1/1，字段映射正确，source=MES（API.md:195）", f"{st} {b} row={http_row}",
         severity="low",
         bug={
             "summary": "HTTP 同步行 source 返回 'mes' 而非 API.md 约定的 'MES'（与 RUN-090 同一文档契约缺陷）",
             "root_cause": "_serialize 透传数据库枚举 local/mes，中文值仅前端显示层映射，API.md:195 描述与接口不符",
             "location": "src/testsystem/mes_master.py:311; docs/API.md:195",
             "reproduce": "master_data.mode=http 同步后 GET /api/mes/products → HTTP-100 行 source='mes'",
             "severity": "low",
             "suggestion": "同 RUN-090：修订文档枚举或后端统一映射",
         })
    cfg["master_data"]["stations"]["url"] = "http://127.0.0.1:9/stations"
    C.put("/api/mes/config", {"config": cfg})
    st, b, _ = C.post("/api/mes/sync", {"target": "stations"})
    case("HTTP 同步上游不可达 502", st == 502 and "网络失败" in detail(b),
         "502 查询网络失败", f"{st} {detail(b)}", boundary=True)

    cfg["master_data"] = {**cfg["master_data"], "mode": "simulator", "simulator_enabled": False}
    st, saved, _ = C.put("/api/mes/config", {"config": cfg})
    st2, b2, _ = C.post("/api/mes/sync", {"target": "both"})
    case("关闭模拟数据：清掉模拟器同步行（purged_simulator=45）且禁止同步 422",
         st == 200 and saved.get("purged_simulator") == 45 and st2 == 422 and "模拟数据已关闭" in detail(b2),
         "purged=45；sync 422", f"purged={saved.get('purged_simulator')} sync={st2}", boundary=True)
    cfg["master_data"]["simulator_enabled"] = True
    C.put("/api/mes/config", {"config": cfg})
    st, b, _ = C.post("/api/mes/sync", {"target": "both"})
    st2, prods, _ = C.get("/api/mes/products")
    case("重新打开模拟数据再同步灌回；HTTP 同步行不受清理影响",
         b["products"]["added"] == 25 and any(i["code"] == "HTTP-100" for i in prods["items"]),
         "added=25，HTTP-100 仍在", f"added={b['products']['added']}")

    C.post("/api/mes/products", {"code": "BB-REF", "name": "被引用产品"})
    ref_id = mk_flow(named(SIMULATOR_FLOW, "黑盒-引用产品流程", product_model="BB-REF"))
    st, b, _ = C.delete("/api/mes/products/BB-REF")
    _, flow_def, _ = C.get(f"/api/scripts/{ref_id}")
    st2, b2, _ = C.put(f"/api/scripts/{ref_id}", {"definition": flow_def["definition"]})
    case("删除被流程引用的产品：删除放行，但再保存流程被主数据校验拦截",
         st == 200 and st2 == 422 and "不在产品主数据" in detail(b2),
         "删除 200（无引用保护）；保存 422", f"del={st} save={st2} {detail(b2)}", boundary=True)

    # ================= 11. 合格与复测总开关 =================
    mes_config(repeat_test_guard={"enabled": False})
    st, b, _ = scan(sn_pass, sim_id)
    st2, b2, _ = start(sn_pass, sim_id)
    ok_run = None
    if st2 == 201:
        ok_run = C.wait_run(b2["id"], timeout=30)
    mes_config(repeat_test_guard={"enabled": True})
    st3, b3, _ = scan(sn_pass, sim_id)
    case("关闭 repeat_test_guard：已合格 SN 可再测且 max_attempts=0；重开后立即恢复拦截",
         b.get("can_start") is True and b.get("max_attempts") == 0 and st2 == 201
         and ok_run and ok_run.get("status") == "PASS" and b3.get("can_start") is False,
         "关闭时可测 max_attempts=0；开启后拒绝", f"关={b.get('can_start')}/{b.get('max_attempts')} 开={b3.get('can_start')}",
         boundary=True)

    # ---------- 汇总 ----------
    hits = set()
    with open(RESULTS_DIR / f"hits_{MODULE}.jsonl", encoding="utf-8") as fh:
        for line in fh:
            h = json.loads(line).get("hit")
            if h:
                hits.add(h)
    required = {
        "POST /api/test-runs", "POST /api/test-runs/scan", "GET /api/test-runs/active",
        "GET /api/test-runs/debug-active", "GET /api/test-runs/{run_id}",
        "POST /api/test-runs/{run_id}/debug", "POST /api/test-runs/{run_id}/interaction",
        "GET /api/reports", "GET /api/reports/export.csv", "GET /api/reports/{report_id}",
        "GET /api/reports/{report_id}/download", "DELETE /api/reports/{report_id}",
        "POST /api/reports/{report_id}/restore", "DELETE /api/reports/{report_id}/purge",
        "POST /api/reports/{report_id}/upload", "GET /api/reports/{report_id}/upload-logs",
        "POST /api/reports/empty-trash", "GET /api/mes/config", "PUT /api/mes/config",
        "GET /api/mes/preview", "GET /api/mes/products", "POST /api/mes/products",
        "PUT /api/mes/products/{code}", "DELETE /api/mes/products/{code}",
        "GET /api/mes/stations", "POST /api/mes/stations",
        "PUT /api/mes/stations/{code}", "DELETE /api/mes/stations/{code}", "POST /api/mes/sync",
    }
    missing = required - hits
    print("\n========== 汇总 ==========")
    print(f"用例 {COUNTS['total']}  通过 {COUNTS['pass']}  失败 {COUNTS['fail']}  边界 {COUNTS['boundary']}")
    print(f"任务要求接口命中 {len(required & hits)}/{len(required)}；缺失: {sorted(missing) if missing else '无'}")
    if FAILS:
        print("失败用例：")
        for f in FAILS:
            print("  " + f)


if __name__ == "__main__":
    main()