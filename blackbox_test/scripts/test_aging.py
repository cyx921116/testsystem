# -*- coding: utf-8 -*-
"""老化测试黑盒测试驱动：任务/通道/循环/监控/停止条件/资源冲突/恢复，边界为主。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_aging.py
禁止 pytest；全部通过 HTTP 接口 + 模拟数据（内置仿真器 / TCP 虚拟设备）驱动。
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import time
from pathlib import Path

BB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BB))
from bb_common import BB_DIR, RESULTS_DIR, Client, Env, Recorder, record_crash, unique_sn  # noqa: E402
from sandbox import FAILING_FLOW, SIMULATOR_FLOW, tcp_flow  # noqa: E402

TERMINAL = {"PASS", "FAIL", "STOPPED", "ERROR", "INTERRUPTED"}


def cfg(**kw):
    base = {"scan_mode": False, "interval_s": 1, "duration_minutes": 0, "max_cycles": 3,
            "fail_policy": "stop", "fail_limit": 0, "metrics": [],
            "stop_conditions": {"mode": "any", "cycles": 1, "rules": []}}
    base.update(kw)
    return base


def step(sid, name, protocol, actions, **extra):
    return {"id": sid, "name": name, "protocol": protocol, "timeout_ms": 3000,
            "retries": 0, "on_fail": "stop", "actions": actions, **extra}


def detail_text(body):
    if isinstance(body, dict):
        d = body.get("detail", body)
        return d if isinstance(d, str) else json.dumps(d, ensure_ascii=False)
    return str(body)


class T:
    """用例编号自动生成 + 断言记录。"""

    def __init__(self, rec: Recorder):
        self.rec = rec
        self.n = 0

    def cid(self):
        self.n += 1
        return f"AGE-{self.n:03d}"

    def check(self, title, cond, expected, actual, boundary=False, **kw):
        return self.rec.check(self.cid(), title, bool(cond), expected, str(actual), boundary=boundary, **kw)

    def neg(self, title, resp, code=422, contains=None, boundary=True):
        st, body, _ = resp
        text = detail_text(body)
        ok = st == code and bool(text) and (contains is None or contains in text)
        exp = f"HTTP {code}" + (f" 且错误信息含「{contains}」" if contains else " 且有明确错误信息")
        return self.rec.check(self.cid(), title, ok, exp, f"HTTP {st}: {text[:220]}", boundary=boundary)


def wait_ch(c, job_id, no, statuses, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st, job, _ = c.get(f"/api/aging/jobs/{job_id}")
        if st == 200:
            ch = next((x for x in job["channels"] if x["channel_no"] == no), None)
            if ch and ch["status"] in statuses:
                return ch
        time.sleep(0.5)
    return None


def channel(job, no):
    return next(x for x in job["channels"] if x["channel_no"] == no)


def mkjob(c, name, script_id, channels=1, **kw):
    return c.post("/api/aging/jobs", {"name": name, "script_id": script_id, "channels": channels, "config": cfg(**kw)})


def main():
    # 重跑前清理旧记录与旧数据目录
    for f in (RESULTS_DIR / "cases_aging.jsonl", RESULTS_DIR / "hits_aging.jsonl"):
        f.unlink(missing_ok=True)
    shutil.rmtree(BB_DIR / "envs" / "aging", ignore_errors=True)

    rec = Recorder("aging")
    t = T(rec)
    env = Env("aging", 8824, 8734, 8744)
    try:
        env.start()
        c = Client(env.base_url, "aging")
        st, body = c.login("admin", "admin123")
        assert st == 200, f"admin 登录失败: {body}"

        # ---------------- 基础设施：通讯项与流程 ----------------
        _, items, _ = c.get("/api/protocols")
        defaults = {i["name"]: i["config"] for i in items if i["builtin"]}

        def comm(protocol, label, config):
            st, item, _ = c.post("/api/protocols", {"protocol": protocol, "label": label})
            assert st in (200, 201), f"建通讯项失败 {item}"
            st2, _, _ = c.put(f"/api/protocols/{item['name']}", {"config": {**defaults[protocol], **config}})
            assert st2 == 200
            return item["name"]

        sim_good = comm("simulator", "BB仿真-好", {"latency_ms": 5, "responses": {"AT+VOLTAGE?": 12.3}})
        sim_bad = comm("simulator", "BB仿真-坏", {"latency_ms": 5, "responses": {"AT+VOLTAGE?": 9.9}})
        sim_jitter = comm("simulator", "BB仿真-抖动", {"latency_ms": 5, "responses": {
            "V1": 15, "V2": 5, "V3": 15, "V4": 5, "V5": 15, "V6": 5, "V7": 15, "V8": 5}})
        sim_streak = comm("simulator", "BB仿真-连续", {"latency_ms": 5, "responses": {
            "V1": 15, "V2": 5, "V3": 5, "V4": 5, "V5": 15, "V6": 15, "V7": 5, "V8": 5}})
        tcp_shared = comm("tcp", "BB-TCP-共用", {"host": "127.0.0.1", "port": 8734, "timeout_ms": 1500, "allow_shared": True})
        tcp_excl = comm("tcp", "BB-TCP-独占", {"host": "127.0.0.1", "port": 8734, "timeout_ms": 1500, "allow_shared": False})
        tcp_excl2 = comm("tcp", "BB-TCP-独占2", {"host": "127.0.0.1", "port": 8734, "timeout_ms": 1500, "allow_shared": False})

        def script(defn):
            st, body, _ = c.post("/api/scripts", {"definition": defn})
            assert st == 201, f"建流程失败 {st}: {detail_text(body)[:300]}"
            return body["id"]

        def named(defn, name):
            d = copy.deepcopy(defn)
            d["name"] = name
            return d

        sim_script = script(named(SIMULATOR_FLOW, "BB-老化循环检查"))
        fail_script = script(named(FAILING_FLOW, "BB-必失败"))
        snap_script = script(named(FAILING_FLOW, "BB-快照用必失败"))
        tcp_script_shared = script(named(tcp_flow(tcp_shared), "BB-TCP老化-共用"))
        tcp_script_excl = script(named(tcp_flow(tcp_excl), "BB-TCP老化-独占"))
        tcp_script_excl2 = script(named(tcp_flow(tcp_excl2), "BB-TCP老化-独占2"))

        probe_def = {"schema_version": 1, "name": "BB-监控探针", "product_model": "DEMO-100", "variables": {},
                     "steps": [step("volt", "电压采样", "simulator", [
                         {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
                         {"type": "set", "variable": "temp", "value": 41.5},
                         {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [0, 20]}])]}
        probe_script = script(probe_def)
        strict_def = copy.deepcopy(probe_def)
        strict_def["name"] = "BB-监控探针-严"
        strict_def["steps"][0]["actions"][2]["expected"] = [11, 13]
        strict_script = script(strict_def)
        cycleval_def = {"schema_version": 1, "name": "BB-轮次变量", "product_model": "DEMO-100", "variables": {},
                        "steps": [step("volt", "按轮次取值", "simulator", [
                            {"type": "request", "data": "V${cycle}", "save_as": "voltage"},
                            {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [0, 100]}])]}
        cycleval_script = script(cycleval_def)

        # 慢速 TCP 流程（生产测试占用资源用）：第一步请求后 sleep 3.5s
        slow_def = named(tcp_flow(tcp_excl), "BB-TCP慢速")
        slow_def["steps"][0]["timeout_ms"] = 8000
        slow_def["steps"][0]["actions"].append({"type": "sleep", "duration_ms": 3500})
        slow_script = script(slow_def)

        # 控制流 / 人工交互 / 烧录流程（老化应拒绝）
        tnode = step("t1", "测试节点", "simulator", [{"type": "set", "variable": "x", "value": 1}])
        cond_def = {"schema_version": 2, "name": "BB-条件流程", "product_model": "DEMO-100", "variables": {"limit": 10},
                    "steps": [{"id": "c1", "name": "条件节点", "type": "condition",
                               "condition": {"actual": "${limit}", "operator": "gte", "expected": 5},
                               "then": [copy.deepcopy(tnode)], "else": []}]}
        loop_def = {"schema_version": 2, "name": "BB-循环流程", "product_model": "DEMO-100", "variables": {},
                    "steps": [{"id": "l1", "name": "循环节点", "type": "loop", "mode": "count", "count": 2,
                               "steps": [copy.deepcopy(tnode)]}]}
        par_def = {"schema_version": 2, "name": "BB-并行流程", "product_model": "DEMO-100", "variables": {},
                   "steps": [{"id": "p1", "name": "并行节点", "type": "parallel", "branches": [
                       {"id": "b1", "name": "分支1", "steps": [copy.deepcopy(tnode)]},
                       {"id": "b2", "name": "分支2", "steps": [step("t2", "测试节点2", "simulator",
                           [{"type": "set", "variable": "y", "value": 2}])]}]}]}
        sub_def = {"schema_version": 2, "name": "BB-子流程", "product_model": "DEMO-100", "variables": {},
                   "steps": [{"id": "s1", "name": "子流程调用", "type": "subflow", "subflow": "sub1"}],
                   "subflows": {"sub1": {"name": "子流程1", "steps": [copy.deepcopy(tnode)]}}}
        seq2_def = {"schema_version": 2, "name": "BB-顺序v2", "product_model": "DEMO-100", "variables": {},
                    "steps": [copy.deepcopy(tnode)]}
        confirm_def = {"schema_version": 1, "name": "BB-人工确认", "product_model": "DEMO-100", "variables": {},
                       "steps": [step("cf", "人工确认", "simulator", [{"type": "confirm", "message": "请确认"}])]}
        input_def = {"schema_version": 1, "name": "BB-人工输入", "product_model": "DEMO-100", "variables": {},
                     "steps": [step("in", "人工输入", "simulator", [{"type": "input", "message": "请输入", "variable": "val"}])]}
        flash_def = {"schema_version": 1, "name": "BB-烧录", "product_model": "DEMO-100", "variables": {"fw": "FW1"},
                     "steps": [step("fl", "烧录", "simulator", [{"type": "flash", "firmware": "${fw}"}])]}
        cond_script = script(cond_def)
        loop_script = script(loop_def)
        par_script = script(par_def)
        sub_script = script(sub_def)
        seq2_script = script(seq2_def)
        confirm_script = script(confirm_def)
        input_script = script(input_def)
        flash_script = script(flash_def)

        # ================= 1. 任务创建边界 =================
        st, j1, _ = mkjob(c, "BB-边界-单通道", sim_script, channels=1)
        t.check("创建任务 channels=1（下界合法）", st == 201 and len(j1["channels"]) == 1,
                "201 且 1 个通道", f"{st} channels={len(j1.get('channels', []))}", boundary=True)
        st, j64, _ = mkjob(c, "BB-边界-64通道", sim_script, channels=64)
        t.check("创建任务 channels=64（上界合法）", st == 201 and len(j64["channels"]) == 64,
                "201 且 64 个通道", f"{st} channels={len(j64.get('channels', []))}", boundary=True)
        t.neg("创建任务 channels=0 拒绝", mkjob(c, "BB-非法0", sim_script, channels=0), boundary=True)
        t.neg("创建任务 channels=65 拒绝", mkjob(c, "BB-非法65", sim_script, channels=65), boundary=True)
        t.neg("创建任务 channels=-1 拒绝", mkjob(c, "BB-非法负", sim_script, channels=-1), boundary=True)
        t.neg("创建任务 channels=2.5 非整数拒绝", mkjob(c, "BB-非法小数", sim_script, channels=2.5), boundary=True)
        st, body, _ = mkjob(c, "BB-布尔通道数", sim_script, channels=True)
        t.check("创建任务 channels=true 布尔应拒绝", st == 422,
                "422（布尔不是合法通道数）", f"{st}（pydantic 把 true 强转为 1 后放行）", boundary=True)
        t.neg("创建任务 name 空串拒绝", c.post("/api/aging/jobs", {"name": "", "script_id": sim_script, "channels": 1}), boundary=True)
        st, jn64, _ = mkjob(c, "名" * 64, sim_script)
        t.check("创建任务 name 64 字符（上界合法）", st == 201, "201", st, boundary=True)
        t.neg("创建任务 name 65 字符拒绝", mkjob(c, "名" * 65, sim_script), boundary=True)
        t.neg("创建任务 name 全空白拒绝", mkjob(c, "   ", sim_script), boundary=True)
        st, _, _ = mkjob(c, "BB-边界-单通道", sim_script)
        t.check("创建任务 重名行为（文档无唯一性约束，允许）", st == 201, "201（系统未约束任务名唯一）", st)
        t.neg("创建任务 script_id 不存在 404", mkjob(c, "BB-无流程", 999999), code=404, contains="不存在")
        st, dis_body, _ = c.post(f"/api/scripts/{snap_script}/disable")
        assert st == 200
        t.neg("创建任务 引用已停用流程 404", mkjob(c, "BB-停用流程", snap_script), code=404, contains="停用")
        # 重新启用 snap_script 供后续快照测试（保存通道会重新启用，这里另建一份）
        snap_script = script(named(FAILING_FLOW, "BB-快照用必失败2"))

        t.neg("config interval_s=0 拒绝（下限 1）", mkjob(c, "BB-间隔0", sim_script, interval_s=0), boundary=True)
        t.neg("config interval_s=-1 拒绝", mkjob(c, "BB-间隔负", sim_script, interval_s=-1), boundary=True)
        st, ji1, _ = mkjob(c, "BB-间隔1", sim_script, interval_s=1)
        t.check("config interval_s=1（下界合法）", st == 201 and ji1["config"]["interval_s"] == 1, "201", st, boundary=True)
        st, ji3600, _ = mkjob(c, "BB-间隔3600", sim_script, interval_s=3600)
        t.check("config interval_s=3600（上界合法）", st == 201, "201", st, boundary=True)
        t.neg("config interval_s=3601 拒绝", mkjob(c, "BB-间隔超", sim_script, interval_s=3601), boundary=True)
        t.neg("config duration_minutes=-1 拒绝", mkjob(c, "BB-时长负", sim_script, duration_minutes=-1), boundary=True)
        st, jd, _ = mkjob(c, "BB-时长上界", sim_script, duration_minutes=525600)
        t.check("config duration_minutes=525600（上界合法）", st == 201, "201", st, boundary=True)
        t.neg("config duration_minutes=525601 拒绝", mkjob(c, "BB-时长超", sim_script, duration_minutes=525601), boundary=True)
        t.neg("config duration_minutes=0.5 非整数拒绝（单位为分钟整数）", mkjob(c, "BB-时长小数", sim_script, duration_minutes=0.5), boundary=True)
        t.neg("config max_cycles=-1 拒绝", mkjob(c, "BB-轮次负", sim_script, max_cycles=-1), boundary=True)
        st, jm, _ = mkjob(c, "BB-轮次上界", sim_script, max_cycles=100_000_000)
        t.check("config max_cycles=1e8（上界合法）", st == 201, "201", st, boundary=True)
        t.neg("config max_cycles=1e8+1 拒绝", mkjob(c, "BB-轮次超", sim_script, max_cycles=100_000_001), boundary=True)
        t.neg("config max_cycles=1.5 非整数拒绝", mkjob(c, "BB-轮次小数", sim_script, max_cycles=1.5), boundary=True)
        t.neg("config fail_policy 非法值拒绝", mkjob(c, "BB-策略非法", sim_script, fail_policy="bogus"))
        t.neg("config fail_limit=-1 拒绝", mkjob(c, "BB-失败负", sim_script, fail_limit=-1), boundary=True)
        st, jfl, _ = mkjob(c, "BB-失败上界", sim_script, fail_limit=1_000_000)
        t.check("config fail_limit=1e6（上界合法）", st == 201, "201", st, boundary=True)
        t.neg("config fail_limit=1e6+1 拒绝", mkjob(c, "BB-失败超", sim_script, fail_limit=1_000_001), boundary=True)
        t.neg("config metrics 33 个拒绝（上限 32）", mkjob(c, "BB-监控超", sim_script, metrics=[f"v{i}" for i in range(33)]), boundary=True)
        t.neg("config metrics 非法变量名拒绝", mkjob(c, "BB-监控非法", sim_script, metrics=["1bad"]), boundary=True)
        t.neg("stop_conditions mode 非法拒绝", mkjob(c, "BB-模式非法", sim_script,
              stop_conditions={"mode": "xor", "cycles": 1, "rules": []}), boundary=True)
        t.neg("stop_conditions cycles=0 拒绝（下限 1）", mkjob(c, "BB-连续0", sim_script,
              stop_conditions={"mode": "any", "cycles": 0, "rules": []}), boundary=True)
        t.neg("stop_conditions 9 条规则拒绝（上限 8）", mkjob(c, "BB-规则超", sim_script,
              stop_conditions={"mode": "any", "cycles": 1,
                               "rules": [{"variable": "v", "operator": "gte", "value": 1}] * 9}), boundary=True)
        t.neg("stop_conditions 规则方向非法拒绝", mkjob(c, "BB-方向非法", sim_script,
              stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "v", "operator": "eq", "value": 1}]}), boundary=True)
        t.neg("stop_conditions 阈值 NaN 拒绝", mkjob(c, "BB-阈值NaN", sim_script,
              stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "v", "operator": "gte", "value": float("nan")}]}),
              contains="有效数字", boundary=True)
        t.neg("stop_conditions 变量名非法拒绝", mkjob(c, "BB-变量非法", sim_script,
              stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "bad name!", "operator": "gte", "value": 1}]}), boundary=True)

        # ================= 2. flow-preview =================
        st, pv, _ = c.get(f"/api/aging/flow-preview?script_id={sim_script}")
        t.check("flow-preview 步骤式流程 supported=true 且给出变量候选",
                st == 200 and pv["supported"] and len(pv["steps"]) == 2 and "voltage" in pv["variables"] and "temp" in pv["variables"],
                "supported=true，steps=2，variables 含 voltage/temp", f"{st} {json.dumps(pv, ensure_ascii=False)[:200]}")
        st, pv, _ = c.get(f"/api/aging/flow-preview?script_id={tcp_script_shared}")
        t.check("flow-preview TCP 流程给出通讯项清单",
                st == 200 and pv["supported"] and pv["comms"][0]["name"] == tcp_shared,
                "comms 含 TCP 通讯项", f"{st} {pv.get('comms')}")
        for title, sid, kw in [("含 condition 控制节点", cond_script, "顺序"), ("含 loop 控制节点", loop_script, "顺序"),
                               ("含 parallel 控制节点", par_script, "顺序"), ("含 subflow 控制节点", sub_script, "顺序")]:
            st, pv, _ = c.get(f"/api/aging/flow-preview?script_id={sid}")
            t.check(f"flow-preview {title}的流程拒绝且信息明确",
                    st == 200 and pv["supported"] is False and kw in pv["message"],
                    f"supported=false 且 message 含「{kw}」", f"{st} {pv.get('message', '')[:150]}")
        for title, sid, kw in [("含人工确认", confirm_script, "人工确认"), ("含人工输入", input_script, "人工输入"),
                               ("含烧录动作", flash_script, "烧录")]:
            st, pv, _ = c.get(f"/api/aging/flow-preview?script_id={sid}")
            t.check(f"flow-preview {title}的流程拒绝", st == 200 and pv["supported"] is False and kw in pv["message"],
                    f"supported=false 且 message 含「{kw}」", f"{st} {pv.get('message', '')[:150]}")
        st, pv, _ = c.get(f"/api/aging/flow-preview?script_id={seq2_script}")
        t.check("flow-preview v2 纯测试节点顺序流程可用", st == 200 and pv["supported"] is True, "supported=true", f"{st} {pv.get('message')}")
        t.neg("flow-preview 流程不存在 404", c.get("/api/aging/flow-preview?script_id=999999"), code=404)
        t.neg("创建任务引用含控制节点的流程 422", mkjob(c, "BB-控制流任务", cond_script), contains="顺序")

        # ================= 3. 通道生命周期 =================
        st, jadd, _ = mkjob(c, "BB-追加通道", sim_script, channels=60)
        st, body, _ = c.post(f"/api/aging/jobs/{jadd['id']}/channels", {"count": 4})
        t.check("追加通道 60+4=64（达上界合法）", st == 200 and len(body["channels"]) == 64, "200 且 64 通道", f"{st}", boundary=True)
        t.neg("追加通道 64+1 超上界拒绝", c.post(f"/api/aging/jobs/{jadd['id']}/channels", {"count": 1}), contains="64", boundary=True)
        t.neg("追加通道 count=0 拒绝", c.post(f"/api/aging/jobs/{jadd['id']}/channels", {"count": 0}), boundary=True)
        t.neg("追加通道 count=65 拒绝", c.post(f"/api/aging/jobs/{jadd['id']}/channels", {"count": 65}), boundary=True)
        t.neg("追加通道 count=-1 拒绝", c.post(f"/api/aging/jobs/{jadd['id']}/channels", {"count": -1}), boundary=True)
        st, body, _ = c.delete(f"/api/aging/jobs/{jadd['id']}/channels/64")
        nums = [x["channel_no"] for x in body.get("channels", [])]
        t.check("删除空闲通道 64 成功且其余编号不变", st == 200 and 64 not in nums and 63 in nums and len(nums) == 63,
                "200，63 个通道编号 1~63", f"{st} 剩余 {len(nums)}")
        t.neg("删除不存在的通道 404", c.delete(f"/api/aging/jobs/{jadd['id']}/channels/999"), code=404)

        st, jl, _ = mkjob(c, "BB-生命周期", sim_script, channels=3, max_cycles=0)
        JL = jl["id"]
        st, body, _ = c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {"simulator": sim_bad}})
        t.check("PUT comm 合法映射（simulator→仿真-坏）", st == 200 and channel(body, 1)["comm"] == {"simulator": sim_bad},
                "200 且映射生效", f"{st}")
        t.neg("PUT comm 引用流程里不存在的通讯项 422", c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {"tcp": tcp_excl}}), contains="没有用到")
        t.neg("PUT comm 目标类型不一致 422", c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {"simulator": tcp_excl}}), contains="类型")
        t.neg("PUT comm 目标通讯项不存在 422", c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {"simulator": "no_such_comm"}}), contains="不存在")
        st, body, _ = c.put(f"/api/aging/jobs/{JL}/channels/2/script", {"script_id": snap_script})
        ch2 = channel(body, 2)
        t.check("PUT script 通道另选流程固化快照（custom=true）",
                st == 200 and ch2["flow"]["custom"] is True and ch2["flow"]["script_id"] == snap_script,
                "200 且 flow.custom=true", f"{st} {ch2['flow']}")
        c.post(f"/api/scripts/{snap_script}/disable")
        st, body, _ = c.post(f"/api/aging/jobs/{JL}/channels/2/start")
        ch = wait_ch(c, JL, 2, TERMINAL, timeout=60)
        t.check("已另选流程的通道在原流程停用后仍可启动执行（快照不受影响）",
                st == 200 and ch and ch["status"] == "FAIL" and ch["cycle_count"] == 1,
                "启动成功，按快照跑 1 轮后 FAIL（必失败流程）", f"{st} {ch and (ch['status'], ch['cycle_count'])}")
        st, body, _ = c.put(f"/api/aging/jobs/{JL}/channels/2/script", {"script_id": None})
        t.check("PUT script null 清除另选回到跟随任务", st == 200 and channel(body, 2)["flow"]["custom"] is False,
                "custom=false", f"{st}")
        t.neg("PUT script 流程不存在 404", c.put(f"/api/aging/jobs/{JL}/channels/2/script", {"script_id": 999999}), code=404)
        t.neg("PUT script 含人工确认的流程 422", c.put(f"/api/aging/jobs/{JL}/channels/2/script", {"script_id": confirm_script}), contains="人工确认")

        # 换回好通讯项：通道持续运行并产生轮次记录（供后续 reset 保留记录的断言）
        c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {"simulator": sim_good}})
        st, _, _ = c.post(f"/api/aging/jobs/{JL}/channels/1/start")
        ch = wait_ch(c, JL, 1, {"RUNNING"}, timeout=30)
        t.check("启动通道（不扫码、不限轮次）进入 RUNNING", st == 200 and ch is not None, "RUNNING", f"{st} {ch and ch['status']}")
        t.neg("运行中通道 PUT comm 409", c.put(f"/api/aging/jobs/{JL}/channels/1/comm", {"mapping": {}}), code=409, contains="运行")
        t.neg("运行中通道 PUT script 409", c.put(f"/api/aging/jobs/{JL}/channels/1/script", {"script_id": sim_script}), code=409, contains="运行")
        t.neg("运行中通道 reset 409", c.post(f"/api/aging/jobs/{JL}/channels/1/reset"), code=409, contains="运行")
        t.neg("运行中通道 delete 409", c.delete(f"/api/aging/jobs/{JL}/channels/1"), code=409)
        t.neg("运行中通道重复 start 409", c.post(f"/api/aging/jobs/{JL}/channels/1/start"), code=409, contains="运行")
        t.neg("运行中任务 delete 409", c.delete(f"/api/aging/jobs/{JL}"), code=409, contains="停止")
        t.neg("启动不存在的通道 404", c.post(f"/api/aging/jobs/{JL}/channels/99/start"), code=404)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            _, job, _ = c.get(f"/api/aging/jobs/{JL}")
            if channel(job, 1)["cycle_count"] >= 1:
                break
            time.sleep(0.5)
        c.post(f"/api/aging/jobs/{JL}/channels/1/stop")
        ch = wait_ch(c, JL, 1, {"STOPPED"}, timeout=30)
        t.check("stop 后通道 STOPPED", ch is not None and ch["status"] == "STOPPED", "STOPPED", ch and ch["status"])
        t.neg("删除已有轮次记录的通道 409（须先清空）", c.delete(f"/api/aging/jobs/{JL}/channels/1"), code=409, contains="清空")
        _, cyc_before, _ = c.get(f"/api/aging/jobs/{JL}/channels/1/cycles")
        st, body, _ = c.post(f"/api/aging/jobs/{JL}/channels/1/reset")
        ch1 = channel(body, 1)
        _, cyc_after, _ = c.get(f"/api/aging/jobs/{JL}/channels/1/cycles")
        t.check("reset 清零统计回到 IDLE 且轮次记录保留",
                st == 200 and ch1["status"] == "IDLE" and ch1["cycle_count"] == 0 and ch1["sn"] is None
                and cyc_after["total"] == cyc_before["total"] and cyc_before["total"] > 0,
                "IDLE/计数 0/SN 解绑，cycles 记录不删", f"{st} {ch1['status']} count={ch1['cycle_count']} cycles={cyc_after['total']}")
        st, body, _ = c.delete(f"/api/aging/jobs/{JL}/channels/1")
        t.check("reset 后通道可删除", st == 200 and all(x["channel_no"] != 1 for x in body["channels"]), "200 且通道 1 移除", st)

        # ================= 4. 循环执行 =================
        st, jx, _ = mkjob(c, "BB-循环3轮", sim_script, max_cycles=3)
        # 用数值应答的通讯项（内置仿真器默认 AT+VOLTAGE? 返回字符串 "12.0"，按设计不入监控数值）
        c.put(f"/api/aging/jobs/{jx['id']}/channels/1/comm", {"mapping": {"simulator": sim_good}})
        c.post(f"/api/aging/jobs/{jx['id']}/channels/1/start")
        ch = wait_ch(c, jx["id"], 1, TERMINAL, timeout=60)
        t.check("max_cycles=3 跑满自动停 PASS，计数 3/3/0",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 3 and ch["pass_count"] == 3 and ch["fail_count"] == 0,
                "PASS，cycle=3 pass=3 fail=0", ch and (ch["status"], ch["cycle_count"], ch["pass_count"], ch["fail_count"]))
        st, cyc, _ = c.get(f"/api/aging/jobs/{jx['id']}/channels/1/cycles")
        nos = sorted(i["cycle_no"] for i in cyc["items"])
        t.check("cycles 列表逐轮记录（3 轮、编号 1~3、含监控数值）",
                st == 200 and cyc["total"] == 3 and nos == [1, 2, 3] and all(i["values"] for i in cyc["items"]),
                "total=3，cycle_no=1,2,3，values 非空", f"{st} total={cyc['total']} nos={nos}")
        pass_id = cyc["items"][0]["id"]
        st, det, _ = c.get(f"/api/aging/jobs/{jx['id']}/cycles/{pass_id}")
        # 现行设计（aging._record_cycle）：失败/停止轮才存 steps_json，通过轮只存监控值，
        # docs/API.md 轮次详情行也写明「通过的轮次只存监控值（steps 为 null）」；旧期望「通过轮也带明细」已过时。
        t.check("PASS 轮次详情 200：values 非空、steps=null（通过轮只存监控值，现行设计）",
                st == 200 and det.get("steps") is None and bool(det.get("values")) and det.get("status") == "PASS",
                "200，status=PASS，values 非空，steps 为 null（aging._record_cycle：status=PASS 不存 steps_json）",
                f"{st} steps={det.get('steps')!r} values={bool(det.get('values'))}")
        t.neg("轮次详情不存在 404", c.get(f"/api/aging/jobs/{jx['id']}/cycles/999999"), code=404)
        t.neg("cycles status 非法 422", c.get(f"/api/aging/jobs/{jx['id']}/channels/1/cycles?status=BAD"))
        t.neg("cycles limit=0 422", c.get(f"/api/aging/jobs/{jx['id']}/channels/1/cycles?limit=0"), boundary=True)
        st, page, _ = c.get(f"/api/aging/jobs/{jx['id']}/channels/1/cycles?limit=1&offset=1")
        t.check("cycles limit/offset 分页生效", st == 200 and len(page["items"]) == 1 and page["total"] == 3,
                "items=1 total=3", f"{st} items={len(page['items'])}")

        st, jf, _ = mkjob(c, "BB-失败即停", fail_script, max_cycles=5)
        c.post(f"/api/aging/jobs/{jf['id']}/channels/1/start")
        ch = wait_ch(c, jf["id"], 1, TERMINAL, timeout=60)
        t.check("必失败流程 fail_policy=stop 第 1 轮失败即停",
                ch and ch["status"] == "FAIL" and ch["cycle_count"] == 1 and ch["fail_count"] == 1 and ch["first_fail_cycle"] == 1,
                "FAIL，1 轮，first_fail_cycle=1", ch and (ch["status"], ch["cycle_count"], ch["first_fail_cycle"]))
        st, cyc, _ = c.get(f"/api/aging/jobs/{jf['id']}/channels/1/cycles?status=FAIL")
        fail_id = cyc["items"][0]["id"]
        st, det, _ = c.get(f"/api/aging/jobs/{jf['id']}/cycles/{fail_id}")
        ok = (st == 200 and det["status"] == "FAIL" and det["steps"]
              and det["steps"][0]["status"] == "FAIL" and det["steps"][0]["assertions"])
        t.check("失败轮详情含测试项明细与断言", ok, "steps[0] FAIL 且 assertions 非空", f"{st} {json.dumps(det.get('steps'), ensure_ascii=False)[:200]}")

        st, jc, _ = mkjob(c, "BB-失败继续", fail_script, max_cycles=4, fail_policy="continue")
        c.post(f"/api/aging/jobs/{jc['id']}/channels/1/start")
        ch = wait_ch(c, jc["id"], 1, TERMINAL, timeout=90)
        t.check("fail_policy=continue 跑满 4 轮，最终 FAIL（失败 4 轮）",
                ch and ch["status"] == "FAIL" and ch["cycle_count"] == 4 and ch["fail_count"] == 4 and "老化完成" in ch["last_message"],
                "FAIL，4 轮全失败，消息含老化完成", ch and (ch["status"], ch["cycle_count"], ch["fail_count"], ch["last_message"][:60]))

        st, jfl2, _ = mkjob(c, "BB-失败上限2", fail_script, max_cycles=5, fail_policy="continue", fail_limit=2)
        c.post(f"/api/aging/jobs/{jfl2['id']}/channels/1/start")
        ch = wait_ch(c, jfl2["id"], 1, TERMINAL, timeout=60)
        t.check("fail_limit=2 失败达上限提前停",
                ch and ch["status"] == "FAIL" and ch["fail_count"] == 2 and "上限 2" in ch["last_message"],
                "FAIL，fail=2，消息含上限 2", ch and (ch["status"], ch["fail_count"], ch["last_message"][:60]), boundary=True)
        st, jfl1, _ = mkjob(c, "BB-失败上限1", fail_script, max_cycles=5, fail_policy="continue", fail_limit=1)
        c.post(f"/api/aging/jobs/{jfl1['id']}/channels/1/start")
        ch = wait_ch(c, jfl1["id"], 1, TERMINAL, timeout=60)
        t.check("fail_limit=1（下界）首轮失败即停",
                ch and ch["fail_count"] == 1 and "上限 1" in ch["last_message"],
                "fail=1，消息含上限 1", ch and (ch["fail_count"], ch["last_message"][:60]), boundary=True)
        st, jfs, _ = mkjob(c, "BB-即停优先", fail_script, max_cycles=5, fail_policy="stop", fail_limit=3)
        c.post(f"/api/aging/jobs/{jfs['id']}/channels/1/start")
        ch = wait_ch(c, jfs["id"], 1, TERMINAL, timeout=60)
        t.check("fail_policy=stop 时 fail_limit 不生效（首轮即停）",
                ch and ch["fail_count"] == 1 and "第 1 轮失败" in ch["last_message"],
                "fail=1，消息为第 1 轮失败", ch and (ch["fail_count"], ch["last_message"][:60]))

        st, j1c, _ = mkjob(c, "BB-单轮", sim_script, max_cycles=1)
        c.post(f"/api/aging/jobs/{j1c['id']}/channels/1/start")
        ch = wait_ch(c, j1c["id"], 1, TERMINAL, timeout=60)
        t.check("max_cycles=1（下界）恰好 1 轮", ch and ch["cycle_count"] == 1 and ch["status"] == "PASS",
                "PASS，1 轮", ch and (ch["status"], ch["cycle_count"]), boundary=True)

        st, jmix, _ = mkjob(c, "BB-通道各自通讯", sim_script, channels=2, max_cycles=2)
        c.put(f"/api/aging/jobs/{jmix['id']}/channels/1/comm", {"mapping": {"simulator": sim_bad}})
        c.put(f"/api/aging/jobs/{jmix['id']}/channels/2/comm", {"mapping": {"simulator": sim_good}})
        c.post(f"/api/aging/jobs/{jmix['id']}/start-all")
        ch1 = wait_ch(c, jmix["id"], 1, TERMINAL, timeout=60)
        ch2 = wait_ch(c, jmix["id"], 2, TERMINAL, timeout=60)
        t.check("同任务两通道各用坏/好通讯项：ch1 FAIL ch2 PASS 互不影响",
                ch1 and ch2 and ch1["status"] == "FAIL" and ch2["status"] == "PASS" and ch2["pass_count"] == 2,
                "ch1 FAIL，ch2 PASS 2 轮", f"ch1={ch1 and ch1['status']} ch2={ch2 and ch2['status']}")

        # ================= 6. 运行时长（先启动，后面收结果） =================
        st, jdur, _ = mkjob(c, "BB-时长1分钟", probe_script, max_cycles=0, duration_minutes=1)
        c.put(f"/api/aging/jobs/{jdur['id']}/channels/1/comm", {"mapping": {"simulator": sim_good}})
        c.post(f"/api/aging/jobs/{jdur['id']}/channels/1/start")
        dur_started = time.monotonic()

        # ================= 5. 停止条件 =================
        def stop_job(name, script_id, comm_name, rules, mode="any", cycles=1, max_cycles=5, metrics=("voltage",), **kw):
            st, job, _ = mkjob(c, name, script_id, max_cycles=max_cycles, metrics=list(metrics),
                               stop_conditions={"mode": mode, "cycles": cycles, "rules": rules}, **kw)
            assert st == 201, detail_text(job)
            c.put(f"/api/aging/jobs/{job['id']}/channels/1/comm", {"mapping": {"simulator": comm_name}})
            c.post(f"/api/aging/jobs/{job['id']}/channels/1/start")
            return job["id"]

        jid = stop_job("BB-停-单变量达标", probe_script, sim_bad, [{"variable": "voltage", "operator": "lte", "value": 10}])
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("停止条件：单变量 voltage≤10 实测 9.9 首轮触发，PASS 提前结束",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 1 and "停止条件满足" in ch["last_message"]
                and "实测 9.9" in ch["last_message"],
                "PASS，1 轮，消息含停止条件满足/实测 9.9", ch and (ch["status"], ch["cycle_count"], ch["last_message"][:100]))
        _, cyc, _ = c.get(f"/api/aging/jobs/{jid}/channels/1/cycles")
        t.check("触发轮监控数值入库（values.voltage=9.9）",
                cyc["items"] and cyc["items"][0]["values"].get("voltage") == 9.9,
                "voltage=9.9", cyc["items"] and cyc["items"][0]["values"])

        jid = stop_job("BB-停-不达标", probe_script, sim_good, [{"variable": "voltage", "operator": "gte", "value": 100}], max_cycles=3)
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("停止条件不达标（voltage≥100 实测 12.3）跑满 3 轮正常完成",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 3 and "老化完成" in ch["last_message"],
                "PASS，3 轮，老化完成", ch and (ch["status"], ch["cycle_count"], ch["last_message"][:60]), boundary=True)

        rules2 = [{"variable": "voltage", "operator": "lte", "value": 10}, {"variable": "temp", "operator": "gte", "value": 100}]
        jid = stop_job("BB-停-all部分达标", probe_script, sim_bad, rules2, mode="all", max_cycles=3, metrics=("voltage", "temp"))
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("mode=all 仅一条达标不触发，跑满 3 轮",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 3 and "老化完成" in ch["last_message"],
                "PASS，3 轮", ch and (ch["status"], ch["cycle_count"]))
        jid = stop_job("BB-停-all全达标", probe_script, sim_bad,
                       [{"variable": "voltage", "operator": "lte", "value": 10}, {"variable": "temp", "operator": "lte", "value": 50}],
                       mode="all", metrics=("voltage", "temp"))
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("mode=all 两条全达标首轮触发，消息含两条规则实测值",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 1 and "voltage" in ch["last_message"] and "temp" in ch["last_message"],
                "PASS，1 轮，消息含 voltage 与 temp", ch and (ch["status"], ch["cycle_count"], ch["last_message"][:120]))
        jid = stop_job("BB-停-any一条达标", probe_script, sim_bad, rules2, mode="any")
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("mode=any 一条达标即触发", ch and ch["status"] == "PASS" and ch["cycle_count"] == 1,
                "PASS，1 轮", ch and (ch["status"], ch["cycle_count"]))

        jid = stop_job("BB-停-连续2轮", cycleval_script, sim_streak, [{"variable": "voltage", "operator": "lte", "value": 6}], cycles=2)
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("连续 2 轮满足才停（值 15,5,5 → 第 3 轮触发，消息含连续 2 轮）",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 3 and "连续 2 轮" in ch["last_message"],
                "PASS，3 轮，连续 2 轮", ch and (ch["status"], ch["cycle_count"], ch["last_message"][:100]), boundary=True)
        jid = stop_job("BB-停-抖动不触发", cycleval_script, sim_jitter, [{"variable": "voltage", "operator": "lte", "value": 6}], cycles=2, max_cycles=5)
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=90)
        t.check("瞬时抖动（15,5,15,5,15）连续 2 轮条件不触发，跑满 5 轮",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 5 and "老化完成" in ch["last_message"],
                "PASS，5 轮，老化完成", ch and (ch["status"], ch["cycle_count"], ch["last_message"][:60]), boundary=True)
        jid = stop_job("BB-停-连续1轮", cycleval_script, sim_jitter, [{"variable": "voltage", "operator": "lte", "value": 6}], cycles=1)
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("cycles=1（下界）首次达标即停（第 2 轮值 5）",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 2,
                "PASS，2 轮", ch and (ch["status"], ch["cycle_count"]), boundary=True)
        jid = stop_job("BB-停-失败不洗白", strict_script, sim_bad, [{"variable": "voltage", "operator": "lte", "value": 10}],
                       fail_policy="continue")
        ch = wait_ch(c, jid, 1, TERMINAL, timeout=60)
        t.check("失败轮满足停止条件仍判 FAIL（不把失败洗白成正常结束）",
                ch and ch["status"] == "FAIL" and ch["fail_count"] == 1 and "停止条件满足" in ch["last_message"] and "失败" in ch["last_message"],
                "FAIL，消息含停止条件与失败", ch and (ch["status"], ch["last_message"][:100]))

        # ================= 8. start-all / stop-all =================
        st, jb, _ = mkjob(c, "BB-批量", sim_script, channels=3, max_cycles=0)
        JB = jb["id"]
        st, body, _ = c.post(f"/api/aging/jobs/{JB}/start-all")
        t.check("start-all 启动全部空闲通道", st == 200 and body["started"] == [1, 2, 3] and body["skipped"] == [],
                "started=[1,2,3]", f"{st} {body}")
        for no in (1, 2, 3):
            wait_ch(c, JB, no, {"RUNNING"}, timeout=30)
        st, body, _ = c.post(f"/api/aging/jobs/{JB}/start-all")
        t.check("全运行中再 start-all：started 为空", st == 200 and body["started"] == [], "started=[]", f"{st} {body}")
        st, body, _ = c.post(f"/api/aging/jobs/{JB}/stop-all")
        ok = True
        for no in (1, 2, 3):
            ch = wait_ch(c, JB, no, {"STOPPED"}, timeout=30)
            ok = ok and ch is not None
        t.check("stop-all 停止全部运行通道", st == 200 and ok, "3 通道均 STOPPED", f"{st} ok={ok}")
        st, body, _ = c.post(f"/api/aging/jobs/{JB}/stop-all")
        t.check("无运行通道再 stop-all 幂等 200", st == 200 and all(x["status"] == "STOPPED" for x in body["channels"]),
                "200 状态不变", st)
        st, jscan0, _ = mkjob(c, "BB-批量扫码", sim_script, channels=2, scan_mode=True, max_cycles=2)
        st, body, _ = c.post(f"/api/aging/jobs/{jscan0['id']}/start-all")
        t.check("扫码模式未绑 SN：start-all 全部跳过并说明原因",
                st == 200 and body["started"] == [] and len(body["skipped"]) == 2 and "SN" in body["skipped"][0]["message"],
                "started=[]，skipped 2 条含 SN 提示", f"{st} {body}")
        t.neg("start-all 任务不存在 404", c.post("/api/aging/jobs/aging-nope/start-all"), code=404)
        t.neg("stop-all 任务不存在 404", c.post("/api/aging/jobs/aging-nope/stop-all"), code=404)

        # ================= 3b. 扫码模式 =================
        st, js, _ = mkjob(c, "BB-扫码", sim_script, channels=2, scan_mode=True, max_cycles=2)
        JS = js["id"]
        sn1, sn2, sn3, sn4 = unique_sn("AGE"), unique_sn("AGE"), unique_sn("AGE"), unique_sn("AGE")
        t.neg("扫码模式未绑 SN 直接 start 409", c.post(f"/api/aging/jobs/{JS}/channels/1/start"), code=409, contains="SN")
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn1})
        t.check("scan 自动上第一个空闲通道并启动", st == 200 and channel(body, 1)["sn"] == sn1
                and channel(body, 1)["status"] == "RUNNING", "ch1 绑定 SN 且 RUNNING", f"{st}")
        t.neg("scan 正在老化的 SN 409", c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn1}), code=409, contains="正在通道")
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn2})
        t.check("scan 第二个 SN 上通道 2", st == 200 and channel(body, 2)["sn"] == sn2, "ch2 绑定 sn2", st)
        t.neg("scan 无空闲通道 409", c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn3}), code=409, contains="空闲")
        t.neg("scan SN 格式不符 422", c.post(f"/api/aging/jobs/{JS}/scan", {"sn": "ab"}), contains="格式")
        t.neg("bind_sn 格式不符 422", c.post(f"/api/aging/jobs/{JS}/channels/1/sn", {"sn": "ab"}), contains="格式")
        # 趁 ch1 仍在跑先停掉，构造“已停止通道续跑”场景（避免它先跑满变 PASS）
        c.post(f"/api/aging/jobs/{JS}/channels/1/stop")
        wait_ch(c, JS, 1, {"STOPPED"}, timeout=30)
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn1})
        t.check("scan 已停止通道的同一 SN 视为继续老化（原通道续跑）",
                st == 200 and channel(body, 1)["sn"] == sn1 and channel(body, 1)["status"] == "RUNNING",
                "ch1 继续 RUNNING", f"{st} {channel(body, 1)['status'] if st == 200 else ''}")
        ch1 = wait_ch(c, JS, 1, {"PASS"}, timeout=60)
        ch2 = wait_ch(c, JS, 2, {"PASS"}, timeout=60)
        t.check("扫码通道跑满 2 轮 PASS（续跑后轮次累计到 2）",
                ch1 and ch2 and ch1["status"] == "PASS" and ch2["status"] == "PASS" and ch2["cycle_count"] == 2,
                "双 PASS，ch2 2 轮", f"ch1={ch1 and ch1['status']} ch2={ch2 and ch2['status']}")
        t.neg("scan 已完成老化的 SN 409", c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn2}), code=409, contains="完成")
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/scan", {"sn": sn4})
        ch1 = channel(body, 1)
        t.check("无全新通道时 scan 复用最早空闲通道并换绑重置统计",
                st == 200 and ch1["sn"] == sn4 and ch1["cycle_count"] == 0,
                "ch1 换绑 sn4 且统计清零", f"{st} sn={ch1['sn']} count={ch1['cycle_count']}")
        c.post(f"/api/aging/jobs/{JS}/channels/1/stop")
        wait_ch(c, JS, 1, {"STOPPED"}, timeout=30)
        t.neg("不扫码任务 scan 409", c.post(f"/api/aging/jobs/{JB}/scan", {"sn": sn3}), code=409, contains="不扫码")
        t.neg("不扫码任务 bind_sn 409", c.post(f"/api/aging/jobs/{JB}/channels/1/sn", {"sn": sn3}), code=409, contains="不扫码")
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/channels/2/sn", {"sn": unique_sn("AGE")})
        ch2 = channel(body, 2)
        t.check("bind_sn 换 SN 清空上一台统计回到 IDLE",
                st == 200 and ch2["status"] == "IDLE" and ch2["cycle_count"] == 0 and ch2["pass_count"] == 0,
                "IDLE 且计数 0", f"{st} {ch2['status']} count={ch2['cycle_count']}")
        st, body, _ = c.post(f"/api/aging/jobs/{JS}/channels/1/sn", {"sn": ch2["sn"]})
        t.neg("bind_sn 重复绑定其他通道的 SN 409", (st, body, None), code=409, contains="已绑定")

        # ================= 7. 资源冲突 =================
        st, jt1, _ = mkjob(c, "BB-独占A", tcp_script_excl, channels=2, max_cycles=0)
        st, jt2, _ = mkjob(c, "BB-独占B", tcp_script_excl2, max_cycles=0)
        c.post(f"/api/aging/jobs/{jt1['id']}/channels/1/start")
        wait_ch(c, jt1["id"], 1, {"RUNNING"}, timeout=30)
        st, body, _ = c.post(f"/api/aging/jobs/{jt1['id']}/channels/2/start")
        t.check("同任务第二通道用同一独占 TCP 被拒并说明占用者",
                st == 409 and "通道 1" in detail_text(body) and "老化任务" in detail_text(body),
                "409 且提示被老化任务通道 1 占用", f"{st} {detail_text(body)[:150]}")
        st, body, _ = c.post(f"/api/aging/jobs/{jt2['id']}/channels/1/start")
        t.check("跨任务不同通讯项指向同一 TCP 设备也被拒（资源按 host:port 归一）",
                st == 409 and "老化任务" in detail_text(body),
                "409 且提示占用者", f"{st} {detail_text(body)[:150]}")
        # 手动控制连同一设备 → 拒绝并说明占用者
        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": 8734})
        t.check("手动控制连接被老化占用的 TCP 设备 409 并说明占用者",
                st == 409 and "老化" in detail_text(body), "409 含老化占用提示", f"{st} {detail_text(body)[:150]}")
        # 生产测试抢同一设备 → 拒绝
        st, body, _ = c.post("/api/test-runs", {"sn": unique_sn("RUN"), "script_id": slow_script})
        t.check("老化占用时生产测试启动 409 并说明占用者",
                st == 409 and "老化" in detail_text(body), "409 含老化占用提示", f"{st} {detail_text(body)[:150]}")
        c.post(f"/api/aging/jobs/{jt1['id']}/channels/1/stop")
        wait_ch(c, jt1["id"], 1, {"STOPPED"}, timeout=30)
        st, body, _ = c.post(f"/api/aging/jobs/{jt2['id']}/channels/1/start")
        t.check("通道停止释放资源后另一任务可启动", st == 200, "200", f"{st} {detail_text(body)[:120]}")
        c.post(f"/api/aging/jobs/{jt2['id']}/channels/1/stop")
        wait_ch(c, jt2["id"], 1, {"STOPPED"}, timeout=30)
        # 生产测试占用 → 老化通道拒绝（先扫码预检绑定 SN，再开始测试）
        run_sn = unique_sn("RUN")
        st, body, _ = c.post("/api/test-runs/scan", {"sn": run_sn, "script_id": slow_script})
        assert st == 200, f"扫码预检失败 {body}"
        st, run, _ = c.post("/api/test-runs", {"sn": run_sn, "script_id": slow_script})
        assert st == 201, f"生产测试启动失败 {run}"
        st, body, _ = c.post(f"/api/aging/jobs/{jt1['id']}/channels/1/start")
        t.check("生产测试占用同一 TCP 设备时老化通道启动 409 并说明占用者",
                st == 409 and "生产测试" in detail_text(body), "409 含生产测试占用提示", f"{st} {detail_text(body)[:150]}")
        c.wait_run(run["id"], timeout=60)
        st, body, _ = c.post(f"/api/aging/jobs/{jt1['id']}/channels/1/start")
        t.check("生产测试结束后老化通道可启动", st == 200, "200", st)
        c.post(f"/api/aging/jobs/{jt1['id']}/channels/1/stop")
        wait_ch(c, jt1["id"], 1, {"STOPPED"}, timeout=30)
        # allow_shared=true 多通道共用
        st, jt3, _ = mkjob(c, "BB-共用TCP", tcp_script_shared, channels=2, max_cycles=2)
        st, body, _ = c.post(f"/api/aging/jobs/{jt3['id']}/start-all")
        t.check("allow_shared=true 两通道可同时启动共用虚拟设备",
                st == 200 and body["started"] == [1, 2] and body["skipped"] == [],
                "started=[1,2]", f"{st} {body}")
        ch1 = wait_ch(c, jt3["id"], 1, TERMINAL, timeout=90)
        ch2 = wait_ch(c, jt3["id"], 2, TERMINAL, timeout=90)
        t.check("共用 TCP 的两通道各自跑满 2 轮 PASS",
                ch1 and ch2 and ch1["status"] == "PASS" and ch2["status"] == "PASS",
                "双 PASS", f"ch1={ch1 and ch1['status']} ch2={ch2 and ch2['status']}")

        # ================= 9. 导出 =================
        st, text, hdr = c.get(f"/api/aging/jobs/{jc['id']}/export")
        ok = (st == 200 and isinstance(text, str) and text.startswith("\ufeff")
              and "通道,SN,轮次,状态" in text and "失败" in text and "voltage" not in text.splitlines()[0])
        t.check("export CSV：BOM+中文表头+逐轮数据（必失败任务 4 行失败）",
                ok and text.count("\n") >= 4, "200，BOM，中文表头，≥4 行", f"{st} 前80字={str(text)[:80]!r}")
        st, text, _ = c.get(f"/api/aging/jobs/{jx['id']}/export")
        t.check("export 通过轮次含中文状态“通过”与监控变量列",
                st == 200 and "通过" in text and "voltage" in text.splitlines()[0],
                "含通过/表头含 voltage", f"{st} 表头={text.splitlines()[0] if isinstance(text, str) else ''}")
        st, text, _ = c.get(f"/api/aging/jobs/{jc['id']}/export?status=FAIL&channel_no=1")
        lines = [l for l in text.splitlines()[1:] if l.strip()]
        t.check("export 按 status/channel 筛选", st == 200 and len(lines) == 4 and all("失败" in l for l in lines),
                "4 行全失败", f"{st} 行数={len(lines)}")
        t.neg("export 任务不存在 404", c.get("/api/aging/jobs/aging-nope/export"), code=404)
        t.neg("export status 非法 422", c.get(f"/api/aging/jobs/{jc['id']}/export?status=BAD"))

        # ================= 任务维护 =================
        st, jobs, _ = c.get("/api/aging/jobs")
        t.check("GET jobs 列表含已建任务与汇总", st == 200 and any(j["id"] == jx["id"] for j in jobs)
                and all("summary" in j for j in jobs), "200 且含任务汇总", st)
        st, body, _ = c.patch(f"/api/aging/jobs/{JB}", {"name": "BB-批量-改名", "config": cfg(max_cycles=9, interval_s=2)})
        t.check("PATCH 改名+整体替换 config", st == 200 and body["name"] == "BB-批量-改名"
                and body["config"]["max_cycles"] == 9 and body["config"]["interval_s"] == 2,
                "名称与 config 更新", f"{st}")
        t.neg("PATCH name 空串 422", c.patch(f"/api/aging/jobs/{JB}", {"name": ""}), boundary=True)
        t.neg("PATCH 任务不存在 404", c.patch("/api/aging/jobs/aging-nope", {"name": "x"}), code=404)
        t.neg("GET 任务不存在 404", c.get("/api/aging/jobs/aging-nope"), code=404)
        st, body, _ = c.delete(f"/api/aging/jobs/{jadd['id']}")
        t.check("DELETE 空闲任务成功", st == 200, "200", st)
        st, _, _ = c.get(f"/api/aging/jobs/{jadd['id']}")
        t.check("删除后 GET 404", st == 404, "404", st)
        t.neg("DELETE 任务不存在 404", c.delete("/api/aging/jobs/aging-nope"), code=404)

        # ================= 11. 权限 =================
        st, body, _ = c.post("/api/auth/users", {"username": "bbop1", "display_name": "BB操作工", "role": "operator", "password": "op123456"})
        assert st == 201, detail_text(body)
        st, body, _ = c.post("/api/auth/users", {"username": "bbeng1", "display_name": "BB无老化工程师", "role": "engineer",
                                                "password": "eng123456", "features": ["production"]})
        assert st == 201, detail_text(body)
        op = Client(env.base_url, "aging")
        op.login("bbop1", "op123456")
        st, jp, _ = mkjob(c, "BB-权限", sim_script, max_cycles=0)
        JP = jp["id"]
        st, body, _ = op.post(f"/api/aging/jobs/{JP}/channels/1/start")
        t.check("operator 可启动老化通道", st == 200, "200", f"{st} {detail_text(body)[:100]}")
        wait_ch(c, JP, 1, {"RUNNING"}, timeout=30)
        st, body, _ = op.post(f"/api/aging/jobs/{JP}/channels/1/stop")
        t.check("operator 可停止老化通道", st == 200, "200", st)
        wait_ch(c, JP, 1, {"STOPPED"}, timeout=30)
        st, body, _ = mkjob(op, "BB-操作工建任务", sim_script)
        t.check("operator 有 aging 功能可创建任务（权限矩阵 */api/aging→aging）", st == 201, "201", st)
        if st == 201:
            st, _, _ = op.delete(f"/api/aging/jobs/{body['id']}")
            t.check("operator 可删除老化任务", st == 200, "200", st)
        eng = Client(env.base_url, "aging")
        eng.login("bbeng1", "eng123456")
        st, body, _ = eng.get("/api/aging/jobs")
        t.check("未分配 aging 功能的工程师访问 403", st == 403, "403", st)
        anon = Client(env.base_url, "aging")
        st, body, _ = anon.get("/api/aging/jobs")
        t.check("未登录访问 401", st == 401, "401", st)

        # ================= 6b. 运行时长收结果 =================
        ch = wait_ch(c, jdur["id"], 1, TERMINAL, timeout=120)
        t.check("duration_minutes=1 到时自动停（不限轮次），elapsed≥60s",
                ch and ch["status"] == "PASS" and ch["elapsed_s"] >= 59 and ch["cycle_count"] >= 30
                and "老化完成" in ch["last_message"],
                "PASS，elapsed≥59s，约 60 轮", ch and (ch["status"], ch["elapsed_s"], ch["cycle_count"], ch["last_message"][:50],
                                                   f"墙钟 {time.monotonic() - dur_started:.1f}s"))
        st, body, _ = mkjob(c, "BB-时长0不限", sim_script, duration_minutes=0, max_cycles=2)
        c.post(f"/api/aging/jobs/{body['id']}/channels/1/start")
        ch = wait_ch(c, body["id"], 1, TERMINAL, timeout=60)
        t.check("duration_minutes=0 表示不限（由 max_cycles 收尾）",
                ch and ch["status"] == "PASS" and ch["cycle_count"] == 2, "PASS 2 轮", ch and ch["status"], boundary=True)

        # ================= 10. 中断恢复（最后做，需重启服务） =================
        st, jr, _ = mkjob(c, "BB-恢复", probe_script, max_cycles=0)
        JR = jr["id"]
        c.put(f"/api/aging/jobs/{JR}/channels/1/comm", {"mapping": {"simulator": sim_good}})
        c.post(f"/api/aging/jobs/{JR}/channels/1/start")
        end = time.monotonic() + 60
        ch = None
        while time.monotonic() < end:
            _, job, _ = c.get(f"/api/aging/jobs/{JR}")
            ch = channel(job, 1)
            if ch["cycle_count"] >= 2:
                break
            time.sleep(0.5)
        assert ch and ch["cycle_count"] >= 2, f"恢复前置：通道未跑够 2 轮: {ch}"
        before_count = ch["cycle_count"]
        _, cyc_before, _ = c.get(f"/api/aging/jobs/{JR}/channels/1/cycles")
        shutil.copyfile(env.log_path, RESULTS_DIR / "server_aging_pre_restart.log")  # 重启会截断日志，先留证
        env.stop()          # Windows terminate = 强杀，RUNNING 残留
        env.start()
        c.login("admin", "admin123")   # 重启后会话失效
        st, job, _ = c.get(f"/api/aging/jobs/{JR}")
        ch = channel(job, 1)
        t.check("服务强杀重启后运行中通道标 INTERRUPTED 并提示可续跑",
                st == 200 and ch["status"] == "INTERRUPTED" and "重启" in ch["last_message"],
                "INTERRUPTED，消息含重启", f"{st} {ch['status']} {ch['last_message'][:60]}")
        _, cyc_after, _ = c.get(f"/api/aging/jobs/{JR}/channels/1/cycles")
        t.check("重启后历史轮次记录保留", cyc_after["total"] == cyc_before["total"] and cyc_after["total"] >= 2,
                f"total 不变（{cyc_before['total']}）", cyc_after["total"])
        st, _, _ = c.post(f"/api/aging/jobs/{JR}/channels/1/start")
        end = time.monotonic() + 60
        ch = None
        while time.monotonic() < end:
            _, job, _ = c.get(f"/api/aging/jobs/{JR}")
            ch = channel(job, 1)
            if ch["cycle_count"] >= before_count + 2:
                break
            time.sleep(0.5)
        _, cyc_now, _ = c.get(f"/api/aging/jobs/{JR}/channels/1/cycles")
        max_no = max(i["cycle_no"] for i in cyc_now["items"])
        t.check("重新启动从上次轮次继续（轮次号与计数接续累计）",
                st == 200 and ch and ch["cycle_count"] >= before_count + 2 and max_no >= before_count + 2
                and ch["pass_count"] == ch["cycle_count"],
                f"计数≥{before_count + 2}，轮次号接续", ch and (ch["cycle_count"], max_no))
        c.post(f"/api/aging/jobs/{JR}/channels/1/stop")
        wait_ch(c, JR, 1, {"STOPPED"}, timeout=30)

        # ================= 汇总 =================
        hits = set()
        with open(RESULTS_DIR / "hits_aging.jsonl", encoding="utf-8") as fh:
            for line in fh:
                h = json.loads(line).get("hit")
                if h and "aging" in h:
                    hits.add(h)
        expected = {f"{m} {p}" for m, p in [
            ("GET", "/api/aging/flow-preview"), ("GET", "/api/aging/jobs"), ("POST", "/api/aging/jobs"),
            ("GET", "/api/aging/jobs/{job_id}"), ("PATCH", "/api/aging/jobs/{job_id}"), ("DELETE", "/api/aging/jobs/{job_id}"),
            ("POST", "/api/aging/jobs/{job_id}/channels"), ("DELETE", "/api/aging/jobs/{job_id}/channels/{channel_no}"),
            ("PUT", "/api/aging/jobs/{job_id}/channels/{channel_no}/comm"), ("GET", "/api/aging/jobs/{job_id}/channels/{channel_no}/cycles"),
            ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/reset"), ("PUT", "/api/aging/jobs/{job_id}/channels/{channel_no}/script"),
            ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/sn"), ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/start"),
            ("POST", "/api/aging/jobs/{job_id}/channels/{channel_no}/stop"), ("GET", "/api/aging/jobs/{job_id}/cycles/{cycle_id}"),
            ("GET", "/api/aging/jobs/{job_id}/export"), ("POST", "/api/aging/jobs/{job_id}/scan"),
            ("POST", "/api/aging/jobs/{job_id}/start-all"), ("POST", "/api/aging/jobs/{job_id}/stop-all")]}
        # routes_main.json 中 aging 接口实际共 20 个（任务书写 21，以路由文件为准）
        print(f"\n==== 接口命中 {len(hits)}/{len(expected)} ====")
        missing = expected - hits
        if missing:
            print("未命中:", sorted(missing))
        cases = [json.loads(l) for l in open(rec.path, encoding="utf-8")]
        passed = sum(1 for x in cases if x["status"] == "PASS")
        failed = [x for x in cases if x["status"] == "FAIL"]
        boundary = sum(1 for x in cases if x["boundary"])
        print(f"==== 用例 {len(cases)} 通过 {passed} 失败 {len(failed)} 边界 {boundary} ====")
        for x in failed:
            print(f"FAIL {x['id']} {x['title']} | 期望: {x['expected']} | 实际: {x['actual'][:150]}")
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash("aging", exc)
    finally:
        env.stop()


if __name__ == "__main__":
    main()