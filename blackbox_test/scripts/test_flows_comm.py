"""黑盒测试驱动：流程编排 / 编译校验 / 控制流执行 / 通讯配置 / 帧编解码 / Excel 导入。

通过 HTTP 接口以模拟数据驱动被测系统（不使用 pytest，不修改任何源码）。
环境：Env('flows_comm', 8822, 8732, 8742)，admin/admin123 登录。
重点边界值；负向测试得到正确 4xx + 明确错误 = PASS。
"""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))

from bb_common import Client, Env, Recorder, record_crash, unique_sn, RESULTS_DIR  # noqa: E402

import openpyxl  # noqa: E402

MODULE = "flows_comm"
DEVICE_PORT = 8732
REC = Recorder(MODULE)
CLI: Client = None  # type: ignore[assignment]

# 本模块要求命中的接口（方法 + 路由模板）
REQUIRED_ROUTES = [
    "GET /api/scripts", "POST /api/scripts",
    "GET /api/scripts/{script_id}", "PUT /api/scripts/{script_id}", "DELETE /api/scripts/{script_id}",
    "POST /api/scripts/{script_id}/disable", "POST /api/scripts/validate",
    "POST /api/scripts/import-table", "GET /api/scripts/import-table/template",
    "GET /api/protocols", "POST /api/protocols",
    "PUT /api/protocols/{name}", "PATCH /api/protocols/{name}", "DELETE /api/protocols/{name}",
    "POST /api/protocols/{name}/test", "POST /api/protocols/{name}/signals/test",
    "GET /api/protocols/carvera/files",
    "GET /api/comm-items", "GET /api/comm-items/{name}/signals",
    "POST /api/comm/frame-preview", "GET /api/serial-ports", "GET /api/local-files",
]

BUGS: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------
def err_text(body) -> str:
    """从响应体里提取可读错误文字（兼容 detail 字符串 / dict / pydantic 列表）。"""
    if isinstance(body, dict):
        detail = body.get("detail", body)
        if isinstance(detail, dict):
            parts = [str(detail.get("message", ""))]
            parts.extend(str(e) for e in detail.get("errors", []) or [])
            return " ".join(p for p in parts if p).strip()
        if isinstance(detail, list):
            return json.dumps(detail, ensure_ascii=False)
        return str(detail)
    return str(body)


def neg(case_id: str, title: str, status: int, body, *, boundary: bool = True,
        expect_status: int | None = None, steps: str = "") -> bool:
    """负向用例：期望 4xx（或指定状态码）且带明确错误信息。"""
    ok_status = (status == expect_status) if expect_status else (400 <= status < 500)
    msg = err_text(body)
    passed = ok_status and bool(msg.strip()) and status != 500
    return REC.check(case_id, title, passed,
                     expected=f"{expect_status or '4xx'} + 明确错误",
                     actual=f"HTTP {status}: {msg[:200]}", boundary=boundary, steps=steps)


def ok(case_id: str, title: str, condition: bool, expected: str, actual: str, *,
       boundary: bool = False, steps: str = "", bug: dict | None = None, severity: str = "") -> bool:
    return REC.check(case_id, title, condition, expected=expected, actual=actual,
                     boundary=boundary, steps=steps, bug=bug, severity=severity)


def bug_dict(bug_id, summary, root_cause, location, reproduce, severity, suggestion) -> dict:
    d = {"id": bug_id, "summary": summary, "root_cause": root_cause, "location": location,
         "reproduce": reproduce, "severity": severity, "suggestion": suggestion}
    BUGS[bug_id] = d
    return d


# ---- 流程定义构造 ----
def st(sid, actions, name=None, protocol="simulator", **kw):
    base = {"id": sid, "name": sid if name is None else name, "protocol": protocol,
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop", "actions": actions}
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


def v1(name, steps, variables=None):
    return {"schema_version": 1, "name": name, "product_model": "DEMO-100",
            "variables": variables or {}, "steps": steps}


def tnode(nid, actions, name=None, protocol="simulator", **kw):
    base = {"type": "test", "id": nid, "name": nid if name is None else name, "protocol": protocol,
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop", "actions": actions}
    base.update(kw)
    return base


def v2(name, steps, variables=None, subflows=None):
    return {"schema_version": 2, "name": name, "product_model": "DEMO-100",
            "variables": variables or {}, "subflows": subflows or {}, "steps": steps}


def create(definition):
    return CLI.post("/api/scripts", {"definition": definition})


def validate(definition):
    return CLI.post("/api/scripts/validate", {"definition": definition})


def do_run(script_id, timeout=90):
    """扫码 + 开始 + 等待结束，返回运行详情（附带 _sn / _start_status）。"""
    sn = unique_sn()
    s, b, _ = CLI.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id})
    if s != 200 or not b.get("can_start"):
        return {"_start_status": s, "_body": b, "_sn": sn, "status": "SCAN_FAIL"}
    s, b, _ = CLI.post("/api/test-runs", {"sn": sn, "script_id": script_id})
    if s != 201:
        return {"_start_status": s, "_body": b, "_sn": sn, "status": "START_FAIL"}
    state = CLI.wait_run(b["id"], timeout=timeout)
    state["_sn"] = sn
    return state


def wait_interaction(run_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, state, _ = CLI.get(f"/api/test-runs/{run_id}")
        if isinstance(state, dict):
            if state.get("interactions"):
                return state
            if state.get("status") != "RUNNING":
                return state
        time.sleep(0.05)
    raise TimeoutError(f"run {run_id} 未在 {timeout}s 内弹出交互")


def items_by_node(state, node_id):
    return [it for it in state.get("items", []) if it.get("node_id") == node_id]


def control_by_node(state, node_id):
    return [c for c in state.get("controls", []) if c.get("node_id") == node_id]


# ---------------------------------------------------------------------------
# 1. 流程 CRUD
# ---------------------------------------------------------------------------
def section_crud():
    definition = v1("BB-CRUD流程", [
        st("volt", [req("AT+VOLTAGE?", "v"), asrt("${v}", "between", [11.0, 13.0])]),
        st("self", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")]),
    ])
    s, b, _ = create(definition)
    fid = b.get("id") if isinstance(b, dict) else None
    ok("FLOW-001", "新建步骤式流程返回 201 且版本 1", s == 201 and b.get("version") == 1,
       "201, version=1", f"HTTP {s}, version={b.get('version') if isinstance(b, dict) else b}")
    if fid is None:
        return
    s, b, _ = CLI.get("/api/scripts")
    found = any(x.get("id") == fid for x in b) if isinstance(b, list) else False
    ok("FLOW-002", "流程列表包含新建流程", s == 200 and found, "列表含该 id", f"HTTP {s}, found={found}")
    s, b, _ = CLI.get(f"/api/scripts/{fid}")
    ok("FLOW-003", "流程详情含完整 definition", s == 200 and b.get("definition", {}).get("name") == "BB-CRUD流程",
       "definition.name 一致", f"HTTP {s}, name={b.get('definition', {}).get('name') if isinstance(b, dict) else b}")
    definition["name"] = "BB-CRUD流程-改"
    s, b, _ = CLI.put(f"/api/scripts/{fid}", {"definition": definition})
    ok("FLOW-004", "PUT 修改后版本递增到 2", s == 200 and b.get("version") == 2,
       "version=2", f"HTTP {s}, version={b.get('version') if isinstance(b, dict) else b}")
    s, b, _ = CLI.delete(f"/api/scripts/{fid}")
    ok("FLOW-005", "DELETE 流程成功", s == 200 and b.get("ok") is True, "ok=true", f"HTTP {s}: {err_text(b)[:120]}")
    s, b, _ = CLI.get(f"/api/scripts/{fid}")
    ok("FLOW-006", "删除后详情 404", s == 404, "404", f"HTTP {s}", boundary=True)
    # 不存在的 id：GET/PUT/DELETE/disable 均 404
    s1, b1, _ = CLI.get("/api/scripts/999999")
    s2, b2, _ = CLI.put("/api/scripts/999999", {"definition": definition})
    s3, b3, _ = CLI.delete("/api/scripts/999999")
    s4, b4, _ = CLI.post("/api/scripts/999999/disable")
    ok("FLOW-007", "不存在 id 的 GET/PUT/DELETE/disable 均 404",
       all(x == 404 for x in (s1, s2, s3, s4)), "全 404", f"{s1}/{s2}/{s3}/{s4}", boundary=True)
    # name 空 / product_model 空
    d = v1("", [st("a", [req("AT+SELFTEST?")])])
    s, b, _ = create(d)
    neg("FLOW-008", "name 为空拒绝", s, b)
    d = v1("BB-无型号", [st("a", [req("AT+SELFTEST?")])])
    d["product_model"] = ""
    s, b, _ = create(d)
    neg("FLOW-009", "product_model 为空拒绝", s, b)
    # 超长 name（文档未限制长度，观察行为，不应 500）
    d = v1("长" * 1000, [st("a", [req("AT+SELFTEST?")])])
    s, b, _ = create(d)
    ok("FLOW-010", "超长 name(1000字) 不崩溃", s in (201, 422) and s != 500,
       "201 或明确 4xx（文档未限长）", f"HTTP {s}: {err_text(b)[:120]}", boundary=True)
    if s == 201:
        CLI.delete(f"/api/scripts/{b['id']}")
    # 重复 name（文档未要求唯一，观察行为）
    d = v1("BB-重名", [st("a", [req("AT+SELFTEST?")])])
    s1, b1, _ = create(d)
    s2, b2, _ = create(d)
    ok("FLOW-011", "重复 name 不崩溃（文档未要求唯一）", s1 in (201, 422) and s2 in (201, 409, 422),
       "两次均明确响应", f"第一次 {s1}, 第二次 {s2}", boundary=True)
    for bb in (b1, b2):
        if isinstance(bb, dict) and bb.get("id"):
            CLI.delete(f"/api/scripts/{bb['id']}")
    # validate 正向 / 负向
    s, b, _ = validate(v1("BB-校验", [st("a", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])]))
    ok("FLOW-012", "validate 合法流程 valid=true 且返回 compiled",
       s == 200 and b.get("valid") is True and isinstance(b.get("compiled"), dict),
       "valid=true, compiled 对象", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}")
    s, b, _ = validate(v1("BB-校验坏", []))
    ok("FLOW-013", "validate 非法流程 valid=false 且 errors 非空",
       s == 200 and b.get("valid") is False and b.get("errors"),
       "valid=false, errors 非空", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}")
    s, b, _ = CLI.get("/api/scripts?include=bogus")
    neg("FLOW-014", "include 非法值 422", s, b)
    s, b, _ = CLI.post("/api/scripts", {"definition": [1, 2, 3]})
    neg("FLOW-015", "definition 非对象 422", s, b)


# ---------------------------------------------------------------------------
# 2. 编译校验边界
# ---------------------------------------------------------------------------
def section_compile():
    base_step = st("a", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])

    def post_neg(cid, title, definition, **kw):
        s, b, _ = create(definition)
        neg(cid, title, s, b, **kw)

    def val_neg(cid, title, definition):
        s, b, _ = validate(definition)
        passed = s == 200 and b.get("valid") is False and bool(b.get("errors"))
        ok(cid, title, passed, "valid=false + errors", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}",
           boundary=True)

    d = v1("BB-缺steps", []); d.pop("steps")
    post_neg("VAL-001", "缺 steps 拒绝", d)
    val_neg("VAL-002", "validate 缺 steps 同样拒绝", d)
    post_neg("VAL-003", "空 steps 拒绝", v1("BB-空steps", []))
    d = v1("BB-版本3", [base_step]); d["schema_version"] = 3
    post_neg("VAL-004", "非法 schema_version=3 拒绝", d)
    d = v1("BB-缺id", [st("a", [req("AT+SELFTEST?")])]); d["steps"][0].pop("id")
    post_neg("VAL-005", "step 缺 id 拒绝", d)
    post_neg("VAL-006", "重复 step id 拒绝", v1("BB-重id", [base_step, dict(base_step)]))
    d = v1("BB-坏协议", [st("a", [req("X")], protocol="foobar")])
    post_neg("VAL-007", "非法 protocol 拒绝", d)
    val_neg("VAL-008", "validate 非法 protocol 同样拒绝", d)
    # timeout 边界：0/负数拒绝；旧上限 300000 已放开（测试项时限上限 1 小时，烧录长动作需要）
    results = []
    created_id = None
    for tv, expect_st in ((0, 422), (-1, 422), (300001, 201)):
        d = v1("BB-超时", [st("a", [req("AT+SELFTEST?")], timeout_ms=tv)])
        s, b, _ = create(d)
        results.append((tv, s, expect_st))
        if s == 201 and isinstance(b, dict) and b.get("id"):
            created_id = b["id"]
    if created_id:
        CLI.delete(f"/api/scripts/{created_id}")
    ok("VAL-009", "timeout_ms 0/负数 422；超旧上限 300001 放行 201（超时上限放开）",
       all(s == e for _, s, e in results), "0/-1→422；300001→201",
       "; ".join(f"{tv}->{s}" for tv, s, _ in results), boundary=True)
    d = v1("BB-超时上限", [st("a", [req("AT+SELFTEST?")], timeout_ms=3_600_000)])
    s, b, _ = validate(d)
    d2 = v1("BB-超时超限", [st("a", [req("AT+SELFTEST?")], timeout_ms=3_600_001)])
    s2, b2, _ = validate(d2)
    ok("VAL-010", "timeout_ms 现行上限边界 3600000 合法 / 3600001 拒绝",
       s == 200 and b.get("valid") is True and s2 == 200 and b2.get("valid") is False,
       "3600000 valid=true；3600001 valid=false",
       f"3600000: HTTP {s} valid={b.get('valid')}; 3600001: HTTP {s2} valid={b2.get('valid') if isinstance(b2, dict) else b2}",
       boundary=True)
    results = []
    for rv in (-1, 11):
        d = v1("BB-重试", [st("a", [req("AT+SELFTEST?")], retries=rv)])
        s, b, _ = create(d)
        results.append((rv, s))
    ok("VAL-011", "retries 负/超大(11) 均 422", all(400 <= s < 500 for _, s in results),
       "两者均 4xx", "; ".join(f"{rv}->{s}" for rv, s in results), boundary=True)
    d = v1("BB-重试上限", [st("a", [req("AT+SELFTEST?")], retries=10)])
    s, b, _ = validate(d)
    ok("VAL-012", "retries 上限 10 合法", s == 200 and b.get("valid") is True,
       "valid=true", f"HTTP {s}", boundary=True)
    d = v1("BB-坏策略", [st("a", [req("AT+SELFTEST?")], on_fail="retry")])
    post_neg("VAL-013", "on_fail 非法值拒绝", d)
    val_neg("VAL-014", "validate on_fail 非法同样拒绝", d)
    # steps 101 / actions 51
    d = v1("BB-101步", [st(f"s{i}", [req("AT+SELFTEST?")]) for i in range(101)])
    post_neg("VAL-015", "steps 超过 100 拒绝", d)
    d = v1("BB-51动作", [st("a", [req("AT+SELFTEST?")] * 51)])
    post_neg("VAL-016", "单步 actions 超过 50 拒绝", d)
    # comm 引用
    d = v1("BB-坏comm", [st("a", [req("AT+SELFTEST?")], comm="nope_99")])
    post_neg("VAL-017", "comm 不存在拒绝", d)
    d = v1("BB-comm类型", [st("a", [req("AT+SELFTEST?")], protocol="simulator", comm="tcp")])
    post_neg("VAL-018", "comm 与 protocol 类型不一致拒绝", d)
    d = v1("BB-空步名", [st("a", [req("AT+SELFTEST?")], name="")])
    post_neg("VAL-019", "step name 为空拒绝", d)
    d = v1("BB-坏动作", [st("a", [{"type": "bogus"}])])
    post_neg("VAL-020", "非法动作类型拒绝", d)


# ---------------------------------------------------------------------------
# 3. 断言边界（实际执行验证）
# ---------------------------------------------------------------------------
def section_asserts():
    # 正向：一个流程覆盖各 operator 正例 + 数值容差 + between 闭区间
    pos = v1("BB-断言正例", [
        st("eq", [setv("x", 5), asrt("${x}", "equals", 5)]),
        st("neq", [setv("y", 6), asrt("${y}", "not_equals", 5)]),
        st("cont", [setv("s", "hello world"), asrt("${s}", "contains", "world")]),
        st("rx", [setv("t", "V3.85"), asrt("${t}", "regex", "^V[0-9.]+$")]),
        st("gt", [setv("g", 5), asrt("${g}", "gt", 4)]),
        st("lt", [setv("l", 5), asrt("${l}", "lt", 6)]),
        st("btw", [setv("b", 5), asrt("${b}", "between", [5, 5])]),
        st("tru", [setv("flag", True), asrt("${flag}", "truthy")]),
        st("exi", [setv("e", "ok"), asrt("${e}", "exists")]),
        st("tol", [setv("z", 0.30000000000000004), asrt("${z}", "equals", 0.3)]),
    ])
    s, b, _ = create(pos)
    if s == 201:
        state = do_run(b["id"])
        all_pass = state.get("status") == "PASS" and all(it["status"] == "PASS" for it in state.get("items", []))
        ok("ASRT-001", "各 operator 正例 + between 闭区间 + 数值容差 全 PASS",
           all_pass and len(state.get("items", [])) == 10,
           "运行 PASS 且 10 项全 PASS", f"status={state.get('status')}, items={len(state.get('items', []))}",
           boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ASRT-001", "各 operator 正例流程创建", False, "201", f"HTTP {s}: {err_text(b)[:150]}")

    # 负向：每个 operator 反例单独运行，期望 FAIL + 断言失败
    negatives = [
        ("ASRT-002", "equals 反例判 FAIL", [setv("x", 5), asrt("${x}", "equals", 6)]),
        ("ASRT-003", "not_equals 反例判 FAIL", [setv("x", 5), asrt("${x}", "not_equals", 5)]),
        ("ASRT-004", "contains 反例判 FAIL", [setv("s", "abc"), asrt("${s}", "contains", "z")]),
        ("ASRT-005", "regex 反例判 FAIL", [setv("t", "abc"), asrt("${t}", "regex", "^z")]),
        ("ASRT-006", "gt 相等边界判 FAIL", [setv("g", 5), asrt("${g}", "gt", 5)]),
        ("ASRT-007", "lt 相等边界判 FAIL", [setv("l", 5), asrt("${l}", "lt", 5)]),
        ("ASRT-008", "between 区间外判 FAIL", [setv("b", 5), asrt("${b}", "between", [6, 10])]),
        ("ASRT-009", "truthy 假值判 FAIL", [setv("flag", 0), asrt("${flag}", "truthy")]),
        ("ASRT-010", "exists 空串判 FAIL", [setv("e", ""), asrt("${e}", "exists")]),
    ]
    for cid, title, actions in negatives:
        d = v1("BB-" + cid, [st("a", actions)])
        s, b, _ = create(d)
        if s != 201:
            ok(cid, title, False, "运行 FAIL", f"创建失败 HTTP {s}: {err_text(b)[:120]}", boundary=True)
            continue
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        passed = state.get("status") == "FAIL" and "断言失败" in (item.get("message") or "")
        ok(cid, title, passed, "运行 FAIL + 断言失败",
           f"status={state.get('status')}, msg={item.get('message', '')[:80]}", boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")

    # between 上下限颠倒：编译期应报错（与 input min/max 校验一致）
    d = v1("BB-颠倒区间", [st("a", [setv("b", 5), asrt("${b}", "between", [10, 1])])])
    s, b, _ = create(d)
    if 400 <= s < 500:
        ok("ASRT-011", "between 上下限颠倒编译期拒绝", True, "4xx", f"HTTP {s}", boundary=True)
        reversed_id = None
    else:
        bug = bug_dict(
            "BUG-FLOW-01",
            "between 断言上下限颠倒（如 [10,1]）编译期不校验，保存成功后运行恒判失败",
            "compile_script 的 assert 校验只检查 expected 为含两个数值的列表，未校验 下限<=上限；"
            "执行期 _assert 按 low<=x<=high 判定，颠倒区间恒为 False。input 动作的 min/max 却有编译期大小校验，二者不一致。",
            "src/testsystem/compiler.py:387-392（校验缺失）；src/testsystem/executor.py:454-455（恒假判定）；"
            "src/testsystem/flow_table.py:416-423（Excel 入口同样不校验顺序）",
            "POST /api/scripts definition 含 assert operator=between expected=[10,1] → 201 保存成功；执行该流程 → 该项恒 FAIL；"
            "POST /api/scripts/import-table 期望值填「13~11」→ 200 valid=true",
            "low",
            "编译期校验 expected[0] <= expected[1]（与 _validate_input_action 的 min/max 校验一致）；flow_table._range 同步校验上下限顺序",
        )
        ok("ASRT-011", "between 上下限颠倒编译期拒绝", False, "4xx 明确错误",
           f"HTTP {s}（编译通过，未校验上下限顺序）", boundary=True, bug=bug, severity="low")
        reversed_id = b.get("id")
    if reversed_id:
        state = do_run(reversed_id)
        item = state.get("items", [{}])[0]
        ok("ASRT-012", "between 颠倒区间运行恒 FAIL 但不崩溃",
           state.get("status") == "FAIL" and "断言失败" in (item.get("message") or ""),
           "运行 FAIL（恒假）无 500", f"status={state.get('status')}, msg={item.get('message', '')[:80]}", boundary=True)
        CLI.delete(f"/api/scripts/{reversed_id}")

    # between 单元素 / 非数值 / 非法正则 / 不支持的 nonempty
    d = v1("BB-单元素", [st("a", [asrt("${x}", "between", [1])])])
    s, b, _ = create(d); neg("ASRT-013", "between 单元素拒绝", s, b)
    d = v1("BB-非数值", [st("a", [asrt("${x}", "between", ["a", "b"])])])
    s, b, _ = create(d); neg("ASRT-014", "between 非数值上下限拒绝", s, b)
    d = v1("BB-坏正则", [st("a", [asrt("${x}", "regex", "[unclosed")])])
    s, b, _ = create(d); neg("ASRT-015", "regex 非法正则编译报错不崩溃", s, b)
    d = v1("BB-nonempty", [st("a", [asrt("${x}", "nonempty")])])
    s, b, _ = create(d); neg("ASRT-016", "不支持的 nonempty operator 拒绝", s, b)


# ---------------------------------------------------------------------------
# 4. 控制流 v2
# ---------------------------------------------------------------------------
def section_control():
    # condition TRUE / FALSE
    for cid, gate, expect_status, branch in (("CTRL-001", 1, "TRUE", "then"), ("CTRL-002", 0, "FALSE", "else")):
        d = v2("BB-条件" + cid, [
            {"type": "condition", "id": "gate", "name": "门", "on_fail": "stop",
             "condition": {"actual": "${g}", "operator": "equals", "expected": 1},
             "then": [tnode("t_then", [setv("m", "T"), asrt("${m}", "equals", "T")])],
             "else": [tnode("t_else", [setv("m", "F"), asrt("${m}", "equals", "F")])]},
        ], variables={"g": gate})
        s, b, _ = create(d)
        if s != 201:
            ok(cid, f"condition {expect_status} 分支", False, "201+运行PASS", f"创建 HTTP {s}: {err_text(b)[:120]}")
            continue
        state = do_run(b["id"])
        ctl = control_by_node(state, "gate")
        taken = any(f".{branch}" in it.get("path", "") for it in state.get("items", []))
        passed = (state.get("status") == "PASS" and ctl and ctl[0]["status"] == expect_status and taken)
        ok(cid, f"condition {expect_status} 走向 {branch} 分支", passed,
           f"controls={expect_status}, 执行 {branch}, 运行 PASS",
           f"status={state.get('status')}, ctl={ctl[0]['status'] if ctl else None}, taken={taken}")
        CLI.delete(f"/api/scripts/{b['id']}")

    # loop count 1 / 100
    for cid, count in (("CTRL-003", 1), ("CTRL-004", 100)):
        d = v2("BB-循环" + cid, [
            {"type": "loop", "id": "lp", "name": "循环", "mode": "count", "count": count,
             "max_iterations": 100, "break_on_fail": True, "on_fail": "stop",
             "steps": [tnode("inner", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])]},
        ])
        s, b, _ = create(d)
        if s != 201:
            ok(cid, f"loop count={count} 执行", False, "201+运行PASS", f"创建 HTTP {s}: {err_text(b)[:120]}", boundary=True)
            continue
        state = do_run(b["id"], timeout=120)
        inner = items_by_node(state, "inner")
        passed = state.get("status") == "PASS" and len(inner) == count and all(it["status"] == "PASS" for it in inner)
        ok(cid, f"loop count={count} 执行 {count} 次", passed, f"{count} 项全 PASS",
           f"status={state.get('status')}, inner={len(inner)}", boundary=(count == 100))
        CLI.delete(f"/api/scripts/{b['id']}")

    # loop count 0 / 101 编译拒绝
    res = []
    for cv in (0, 101):
        d = v2("BB-循环界", [{"type": "loop", "id": "lp", "name": "L", "mode": "count", "count": cv,
                            "on_fail": "stop", "steps": [tnode("i", [req("AT+SELFTEST?")])]}])
        s, b, _ = create(d); res.append((cv, s))
    ok("CTRL-005", "loop count 0/101 编译拒绝（上限100）", all(400 <= s < 500 for _, s in res),
       "两者均 4xx", "; ".join(f"{cv}->{s}" for cv, s in res), boundary=True)

    # while lte 3 → 3 次；while 恒真 max_iterations 2 → 2 次
    d = v2("BB-while3", [{"type": "loop", "id": "wl", "name": "W", "mode": "while",
                         "condition": {"actual": "${iteration}", "operator": "lte", "expected": 3},
                         "max_iterations": 10, "break_on_fail": True, "on_fail": "stop",
                         "steps": [tnode("i", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])]}])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("CTRL-006", "while 条件 iteration<=3 执行 3 次",
           state.get("status") == "PASS" and len(items_by_node(state, "i")) == 3,
           "3 次迭代 PASS", f"status={state.get('status')}, n={len(items_by_node(state, 'i'))}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("CTRL-006", "while 条件循环", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    d = v2("BB-while保险", [{"type": "loop", "id": "wl", "name": "W", "mode": "while",
                           "condition": {"actual": 1, "operator": "equals", "expected": 1},
                           "max_iterations": 2, "break_on_fail": True, "on_fail": "stop",
                           "steps": [tnode("i", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])]}])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("CTRL-007", "while 恒真被 max_iterations=2 截断",
           state.get("status") == "PASS" and len(items_by_node(state, "i")) == 2,
           "2 次后终止 PASS", f"status={state.get('status')}, n={len(items_by_node(state, 'i'))}", boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("CTRL-007", "while 保险丝", False, "201", f"HTTP {s}: {err_text(b)[:120]}", boundary=True)

    # parallel 2 / 8 + 分支输出
    for cid, n in (("CTRL-008", 2), ("CTRL-009", 8)):
        branches = [{"id": f"b{i}", "name": f"分支{i}",
                     "steps": [tnode(f"t{i}", [setv("v", i), asrt("${v}", "equals", i)])]} for i in range(n)]
        steps = [{"type": "parallel", "id": "par", "name": "并行", "max_workers": n, "branches": branches, "on_fail": "stop"}]
        if n == 2:
            steps.append(tnode("after", [asrt("${branches.b0.v}", "equals", 0), asrt("${branches.b1.v}", "equals", 1)]))
        d = v2("BB-并行" + cid, steps)
        s, b, _ = create(d)
        if s != 201:
            ok(cid, f"parallel {n} 路执行", False, "201+运行PASS", f"创建 HTTP {s}: {err_text(b)[:150]}", boundary=(n == 8))
            continue
        state = do_run(b["id"], timeout=120)
        ctl = control_by_node(state, "par")
        passed = state.get("status") == "PASS" and ctl and ctl[0]["status"] == "PASS"
        ok(cid, f"parallel {n} 路合法执行" + ("（含分支输出 ${branches.*}）" if n == 2 else ""),
           passed, "运行 PASS, 控制事件 PASS", f"status={state.get('status')}, ctl={ctl[0]['status'] if ctl else None}",
           boundary=(n == 8))
        CLI.delete(f"/api/scripts/{b['id']}")
    res = []
    for n in (1, 9):
        branches = [{"id": f"b{i}", "name": f"B{i}", "steps": [tnode(f"t{i}", [req("AT+SELFTEST?")])]} for i in range(n)]
        d = v2("BB-并行界", [{"type": "parallel", "id": "par", "name": "P", "branches": branches, "on_fail": "stop"}])
        s, b, _ = create(d); res.append((n, s))
    ok("CTRL-010", "parallel 1/9 路编译拒绝（2~8）", all(400 <= s < 500 for _, s in res),
       "两者均 4xx", "; ".join(f"{n}->{s}" for n, s in res), boundary=True)

    # subflow 输入输出
    d = v2("BB-子流程", [
        {"type": "subflow", "id": "call_sub", "name": "调用", "subflow": "identity",
         "inputs": {"expected_sn": "${sn}"}, "on_fail": "stop"},
        tnode("after", [asrt("${subflows.call_sub.result}", "equals", "OK"),
                        asrt("${subflows.call_sub.expected_sn}", "equals", "${sn}")]),
    ], subflows={"identity": {"name": "身份子流程", "steps": [
        tnode("sub_t", [req("AT+SELFTEST?", "result"), asrt("${result}", "equals", "PASS"),
                        setv("result", "OK")]),
    ]}})
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("CTRL-011", "subflow 输入 ${sn} 与输出 ${subflows.节点.变量}",
           state.get("status") == "PASS", "运行 PASS（输出可引用）",
           f"status={state.get('status')}, err={state.get('error')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("CTRL-011", "subflow 输入输出", False, "201", f"HTTP {s}: {err_text(b)[:150]}")

    # 嵌套容器 condition > loop > test
    d = v2("BB-嵌套", [
        {"type": "condition", "id": "c1", "name": "C", "on_fail": "stop",
         "condition": {"actual": 1, "operator": "equals", "expected": 1},
         "then": [{"type": "loop", "id": "l1", "name": "L", "mode": "count", "count": 2,
                   "max_iterations": 5, "on_fail": "stop",
                   "steps": [tnode("leaf", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])]}],
         "else": []},
    ])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        leaf = items_by_node(state, "leaf")
        path_ok = all("c1.then" in it["path"] and "l1[" in it["path"] for it in leaf)
        ok("CTRL-012", "嵌套容器 condition>loop>test 路径正确",
           state.get("status") == "PASS" and len(leaf) == 2 and path_ok,
           "2 项 PASS 且路径含 c1.then/l1[N]", f"status={state.get('status')}, paths={[it['path'] for it in leaf]}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("CTRL-012", "嵌套容器", False, "201", f"HTTP {s}: {err_text(b)[:150]}")

    # 编译负向：非法节点类型 / 循环引用 / 缺失引用 / 深度 / 嵌套 / 重复 id
    d = v2("BB-坏类型", [{"type": "bogus", "id": "x", "name": "X", "on_fail": "stop"}])
    s, b, _ = create(d); neg("CTRL-013", "非法节点类型拒绝", s, b)
    d = v2("BB-循环引用", [{"type": "subflow", "id": "c1", "name": "C", "subflow": "s1", "on_fail": "stop"}],
           subflows={"s1": {"name": "S1", "steps": [{"type": "subflow", "id": "c2", "name": "C2", "subflow": "s2", "on_fail": "stop"}]},
                     "s2": {"name": "S2", "steps": [{"type": "subflow", "id": "c3", "name": "C3", "subflow": "s1", "on_fail": "stop"}]}})
    s, b, _ = create(d); neg("CTRL-014", "子流程循环引用拒绝", s, b)
    d = v2("BB-缺失引用", [{"type": "subflow", "id": "c1", "name": "C", "subflow": "nope", "on_fail": "stop"}])
    s, b, _ = create(d); neg("CTRL-015", "子流程缺失引用拒绝", s, b)
    # 7 层调用链
    subs = {}
    for i in range(1, 8):
        nxt = f"s{i+1}" if i < 7 else None
        steps = [{"type": "subflow", "id": f"c{i}", "name": f"C{i}", "subflow": nxt, "on_fail": "stop"}] if nxt else [tnode(f"t{i}", [req("AT+SELFTEST?")])]
        subs[f"s{i}"] = {"name": f"S{i}", "steps": steps}
    d = v2("BB-深链", [{"type": "subflow", "id": "c0", "name": "C0", "subflow": "s1", "on_fail": "stop"}], subflows=subs)
    s, b, _ = create(d); neg("CTRL-016", "子流程调用超过 6 层拒绝", s, b)
    # 7 层结构嵌套
    inner = [tnode("leaf", [req("AT+SELFTEST?")])]
    node = inner
    for i in range(7):
        node = [{"type": "condition", "id": f"c{i}", "name": f"C{i}", "on_fail": "stop",
                 "condition": {"actual": 1, "operator": "equals", "expected": 1}, "then": node, "else": []}]
    d = v2("BB-深嵌套", node)
    s, b, _ = create(d); neg("CTRL-017", "结构嵌套超过 6 层拒绝", s, b)
    d = v2("BB-重节点id", [
        {"type": "parallel", "id": "par", "name": "P", "on_fail": "stop", "branches": [
            {"id": "b0", "name": "B0", "steps": [tnode("dup", [req("AT+SELFTEST?")])]},
            {"id": "b1", "name": "B1", "steps": [tnode("dup", [req("AT+SELFTEST?")])]},
        ]},
    ])
    s, b, _ = create(d); neg("CTRL-018", "跨分支重复节点 id 拒绝", s, b)
    # 501 节点拒绝 / 500 节点合法
    d = v2("BB-501", [tnode(f"t{i}", [req("AT+SELFTEST?")]) for i in range(501)])
    s, b, _ = create(d); neg("CTRL-019", "控制流节点超过 500 拒绝", s, b)
    d = v2("BB-500", [tnode(f"t{i}", [req("AT+SELFTEST?")]) for i in range(500)])
    s, b, _ = validate(d)
    ok("CTRL-020", "控制流 500 节点上限合法", s == 200 and b.get("valid") is True,
       "valid=true", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}", boundary=True)
    # break_on_fail true/false
    for cid, brk, expect_n in (("CTRL-021", True, 1), ("CTRL-022", False, 3)):
        d = v2("BB-失败循环" + cid, [
            {"type": "loop", "id": "lp", "name": "L", "mode": "count", "count": 3,
             "max_iterations": 5, "break_on_fail": brk, "on_fail": "stop",
             "steps": [tnode("bad", [asrt("${x}", "equals", 1)])]},
        ], variables={"x": 0})
        s, b, _ = create(d)
        if s != 201:
            ok(cid, f"break_on_fail={brk}", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
            continue
        state = do_run(b["id"])
        n = len(items_by_node(state, "bad"))
        ok(cid, f"break_on_fail={brk} 失败后{'停止' if brk else '继续'}循环（{expect_n} 次）",
           state.get("status") == "FAIL" and n == expect_n, f"运行 FAIL, {expect_n} 次迭代",
           f"status={state.get('status')}, n={n}")
        CLI.delete(f"/api/scripts/{b['id']}")
    # on_fail continue（v1）：第一步失败仍执行第二步
    d = v1("BB-继续策略", [
        st("bad", [asrt("${x}", "equals", 1)], on_fail="continue"),
        st("good", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")]),
    ], variables={"x": 0})
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        good = items_by_node(state, "good")
        ok("CTRL-023", "on_fail=continue 失败后继续执行后续项",
           state.get("status") == "FAIL" and good and good[0]["status"] == "PASS",
           "运行 FAIL 但第二步 PASS", f"status={state.get('status')}, good={good[0]['status'] if good else None}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("CTRL-023", "on_fail=continue", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    # max_iterations 101 拒绝
    d = v2("BB-迭代上限", [{"type": "loop", "id": "lp", "name": "L", "mode": "while",
                          "condition": {"actual": 1, "operator": "equals", "expected": 1},
                          "max_iterations": 101, "on_fail": "stop", "steps": [tnode("i", [req("AT+SELFTEST?")])]}])
    s, b, _ = create(d); neg("CTRL-024", "max_iterations 超过 100 拒绝", s, b)


# ---------------------------------------------------------------------------
# 5. 动作类型
# ---------------------------------------------------------------------------
def section_actions():
    # 组合动作流程：request/send/set/extract/print/sleep/assert
    d = v1("BB-动作组合", [
        st("combo", [
            req("AT+VOLTAGE?", "reply"),
            {"type": "send", "data": "AT+LED=ON"},
            setv("base", 10),
            {"type": "extract", "source": "${reply}", "pattern": "([0-9.]+)", "variable": "volt"},
            {"type": "print", "value": "${volt}", "label": "电压"},
            {"type": "sleep", "duration_ms": 10},
            asrt("${volt}", "between", [11.0, 13.0]),
            asrt("${base}", "equals", 10),
        ]),
    ])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        prints = item.get("prints", [])
        passed = (state.get("status") == "PASS" and prints and prints[0]["label"] == "电压"
                  and str(prints[0]["value"]).startswith("12"))
        ok("ACT-001", "request/send/set/extract/print/sleep/assert 组合执行",
           passed, "运行 PASS, print 记录电压≈12", f"status={state.get('status')}, prints={prints[:1]}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-001", "动作组合创建", False, "201", f"HTTP {s}: {err_text(b)[:150]}")

    # extract 不匹配 → FAIL；带 default → PASS
    d = v1("BB-提数失败", [st("a", [req("AT+SELFTEST?", "r"),
                                  {"type": "extract", "source": "${r}", "pattern": "V([0-9.]+)", "variable": "v"}])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        ok("ACT-002", "extract 正则不匹配按测试项失败",
           state.get("status") == "FAIL" and "文本提数失败" in (item.get("message") or ""),
           "FAIL + 文本提数失败", f"status={state.get('status')}, msg={item.get('message', '')[:80]}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-002", "extract 不匹配", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    d = v1("BB-提数默认", [st("a", [req("AT+SELFTEST?", "r"),
                                  {"type": "extract", "source": "${r}", "pattern": "V([0-9.]+)", "variable": "v", "default": 9.9},
                                  asrt("${v}", "equals", 9.9)])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("ACT-003", "extract 不匹配时存 default 值", state.get("status") == "PASS",
           "运行 PASS（default=9.9）", f"status={state.get('status')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-003", "extract default", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    # 灾难性回溯正则拒绝
    d = v1("BB-回溯", [st("a", [{"type": "extract", "source": "${r}", "pattern": "(a+)+$", "variable": "v"}])])
    s, b, _ = create(d); neg("ACT-004", "extract 灾难性回溯正则拒绝", s, b)
    # sleep 负数拒绝 / 0 合法
    d = v1("BB-负延时", [st("a", [{"type": "sleep", "duration_ms": -5}])])
    s, b, _ = create(d); neg("ACT-005", "sleep 负数拒绝", s, b)
    d = v1("BB-零延时", [st("a", [{"type": "sleep", "duration_ms": 0}, req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("ACT-006", "sleep 0 边界合法且可执行", state.get("status") == "PASS", "运行 PASS",
           f"status={state.get('status')}", boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-006", "sleep 0 边界", False, "201", f"HTTP {s}: {err_text(b)[:120]}", boundary=True)
    # delay 不是合法动作类型
    d = v1("BB-delay", [st("a", [{"type": "delay", "duration_ms": 10}])])
    s, b, _ = create(d); neg("ACT-007", "非法动作类型 delay 拒绝（应为 sleep）", s, b)
    # ${sn}/${station} 替换
    d = v1("BB-内置变量", [st("a", [{"type": "print", "value": "${sn}", "label": "SN"},
                                   {"type": "print", "value": "${station}", "label": "工站"},
                                   asrt("${sn}", "equals", "${sn}")])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        prints = {p["label"]: p["value"] for p in item.get("prints", [])}
        passed = (state.get("status") == "PASS" and prints.get("SN") == state.get("_sn")
                  and prints.get("工站") == state.get("station"))
        ok("ACT-008", "${sn}/${station} 模板替换为运行实际值", passed,
           "print SN=运行SN, 工站=运行工站", f"prints={prints}, sn={state.get('_sn')}, station={state.get('station')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-008", "内置变量替换", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    # 未定义变量：assert FAIL（不崩溃）；print 标注未定义但不失败
    d = v1("BB-未定义断言", [st("a", [asrt("${nope}", "equals", "x")])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        ok("ACT-009", "未定义变量断言判 FAIL 不崩溃", state.get("status") == "FAIL",
           "运行 FAIL（无 500）", f"status={state.get('status')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-009", "未定义变量断言", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    d = v1("BB-未定义打印", [st("a", [{"type": "print", "value": "${nope}", "label": "缺失"},
                                     req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        prints = item.get("prints", [])
        passed = (state.get("status") == "PASS" and prints and "未定义的变量" in prints[0]["value"])
        ok("ACT-010", "print 未定义变量标注且不判失败", passed, "PASS + 未定义的变量标注",
           f"status={state.get('status')}, prints={prints[:1]}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-010", "print 未定义变量", False, "201", f"HTTP {s}: {err_text(b)[:120]}")

    # confirm 交互 → PASS
    d = v1("BB-确认", [st("a", [{"type": "confirm", "message": "请确认", "timeout_ms": 60000},
                               req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])])
    s, b, _ = create(d)
    if s == 201:
        sn = unique_sn()
        CLI.post("/api/test-runs/scan", {"sn": sn, "script_id": b["id"]})
        _, run, _ = CLI.post("/api/test-runs", {"sn": sn, "script_id": b["id"]})
        state = wait_interaction(run["id"])
        inter = state.get("interactions", [{}])[0]
        s2, b2, _ = CLI.post(f"/api/test-runs/{run['id']}/interaction",
                             {"interaction_id": inter.get("id"), "action": "confirm"})
        final = CLI.wait_run(run["id"])
        ok("ACT-011", "confirm 弹窗受理后继续执行 PASS",
           s2 == 200 and final.get("status") == "PASS", "受理 200 + 运行 PASS",
           f"interaction HTTP {s2}, status={final.get('status')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-011", "confirm 交互", False, "201", f"HTTP {s}: {err_text(b)[:120]}")

    # input 交互：越界 422 → 合法值 PASS
    d = v1("BB-输入", [st("a", [{"type": "input", "message": "输入电压", "variable": "cal", "unit": "V",
                               "min": 0, "max": 100}, asrt("${cal}", "between", [0, 100])])])
    s, b, _ = create(d)
    if s == 201:
        sn = unique_sn()
        CLI.post("/api/test-runs/scan", {"sn": sn, "script_id": b["id"]})
        _, run, _ = CLI.post("/api/test-runs", {"sn": sn, "script_id": b["id"]})
        state = wait_interaction(run["id"])
        inter = state.get("interactions", [{}])[0]
        s_bad, b_bad, _ = CLI.post(f"/api/test-runs/{run['id']}/interaction",
                                   {"interaction_id": inter.get("id"), "action": "input", "value": 101})
        neg("ACT-012", "input 越界值(101>max100) 拒绝 422", s_bad, b_bad)
        s_ok, b_ok, _ = CLI.post(f"/api/test-runs/{run['id']}/interaction",
                                 {"interaction_id": inter.get("id"), "action": "input", "value": 50})
        final = CLI.wait_run(run["id"])
        ok("ACT-013", "input 合法值受理后 PASS", s_ok == 200 and final.get("status") == "PASS",
           "受理 200 + 运行 PASS", f"HTTP {s_ok}, status={final.get('status')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-012", "input 越界拒绝", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
        ok("ACT-013", "input 合法值", False, "201", f"HTTP {s}")
    # confirm 超时 1ms → FAIL
    d = v1("BB-确认超时", [st("a", [{"type": "confirm", "message": "请确认", "timeout_ms": 1}])])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        ok("ACT-014", "confirm 超时(1ms)判 FAIL", state.get("status") == "FAIL" and "超时" in (item.get("message") or ""),
           "FAIL + 人工确认超时", f"status={state.get('status')}, msg={item.get('message', '')[:80]}", boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-014", "confirm 超时", False, "201", f"HTTP {s}: {err_text(b)[:120]}", boundary=True)
    # input min>max 编译拒绝
    d = v1("BB-输入界", [st("a", [{"type": "input", "message": "x", "variable": "v", "min": 10, "max": 1}])])
    s, b, _ = create(d); neg("ACT-015", "input min>max 编译拒绝", s, b)
    # retries：必失败项 retries=2 → attempts=3
    d = v1("BB-重试次数", [st("a", [asrt("${x}", "equals", 1)], retries=2)], variables={"x": 0})
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        ok("ACT-016", "retries=2 必失败项共尝试 3 次", state.get("status") == "FAIL" and item.get("attempts") == 3,
           "FAIL, attempts=3", f"status={state.get('status')}, attempts={item.get('attempts')}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-016", "retries 尝试次数", False, "201", f"HTTP {s}: {err_text(b)[:120]}")
    # timeout_ms=1 + sleep 50 → 超时 FAIL
    d = v1("BB-项超时", [st("a", [{"type": "sleep", "duration_ms": 50}], timeout_ms=1)])
    s, b, _ = create(d)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        ok("ACT-017", "sleep 超出测试项时限判超时 FAIL",
           state.get("status") == "FAIL" and "超时" in (item.get("message") or ""),
           "FAIL + 超时限制", f"status={state.get('status')}, msg={item.get('message', '')[:80]}", boundary=True)
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("ACT-017", "测试项超时", False, "201", f"HTTP {s}: {err_text(b)[:120]}", boundary=True)


# ---------------------------------------------------------------------------
# 6. Excel 导入
# ---------------------------------------------------------------------------
def _xlsx_bytes(rows, headers, info=None, sheet_name="测试流程"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(headers)
    for r in rows:
        ws.append(r)
    if info is not None:
        ws2 = wb.create_sheet("流程信息")
        for k, v in info.items():
            ws2.append([k, v])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _import(data, sheet=None):
    from urllib.parse import quote
    path = "/api/scripts/import-table" + (f"?sheet={quote(str(sheet))}" if sheet else "")
    return CLI.request("POST", path, raw_body=data,
                       content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def section_excel():
    # 模板下载（二进制 xlsx）：Client.get 记录命中并查响应头；原始字节另取以便 openpyxl 校验
    s, b, h = CLI.get("/api/scripts/import-table/template")
    ctype = h.get("content-type", "")
    raw = b""
    try:
        with CLI._opener.open(CLI.base_url + "/api/scripts/import-table/template", timeout=30) as resp:
            raw = resp.read()
    except Exception:
        raw = b""
    readable = False
    sheets = []
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw))
        sheets = wb.sheetnames
        readable = True
    except Exception:
        readable = False
    ok("XLS-001", "模板下载 200 且 openpyxl 可读（三张工作表）",
       s == 200 and "spreadsheetml" in ctype and readable and {"测试流程", "流程信息", "说明"} <= set(sheets),
       "200, xlsx 类型, 含 测试流程/流程信息/说明", f"HTTP {s}, ctype={ctype[:40]}, readable={readable}, sheets={sheets}")

    headers = ["测试项名称", "协议", "发送数据", "保存为", "判定方式", "期望值"]
    # 1 行有效 → 保存 → 执行
    data = _xlsx_bytes([["电压检查", "内置仿真器", "AT+VOLTAGE?", "voltage", "数值区间", "11~13"]],
                       headers, info={"流程名称": "BB-表格1行", "产品型号": "DEMO-100"})
    s, b, _ = _import(data)
    valid = isinstance(b, dict) and b.get("valid") is True and b.get("definition")
    ok("XLS-002", "1 行有效数据导入 valid=true 含 definition", s == 200 and valid,
       "200, valid=true", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}, errors={b.get('errors') if isinstance(b, dict) else ''}")
    if valid:
        definition = b["definition"]
        definition["name"] = "BB-表格1行"
        definition["product_model"] = "DEMO-100"
        sc, sb, _ = create(definition)
        if sc == 201:
            state = do_run(sb["id"])
            ok("XLS-003", "导入的流程可实际执行 PASS", state.get("status") == "PASS",
               "运行 PASS", f"status={state.get('status')}")
            CLI.delete(f"/api/scripts/{sb['id']}")
        else:
            ok("XLS-003", "导入流程保存执行", False, "201", f"HTTP {sc}: {err_text(sb)[:120]}")
    else:
        ok("XLS-003", "导入流程执行", False, "valid=true", "导入未通过")
    # 多行有效
    data = _xlsx_bytes([
        ["电压", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "11~13"],
        ["设置变量", "", "", "", "", ""],
        ["打印", "", "", "", "", ""],
    ], headers)
    # 用更明确的多行（set/print 需要对应列）——改用完整列
    headers2 = ["测试项名称", "协议", "动作", "发送数据", "保存为", "判定方式", "期望值", "变量名", "变量值", "打印内容"]
    data = _xlsx_bytes([
        ["电压", "内置仿真器", "发送并等待响应", "AT+VOLTAGE?", "v", "数值区间", "11~13", "", "", ""],
        ["赋值", "", "设置变量", "", "", "", "", "base", "10", ""],
        ["打印", "", "打印变量", "", "", "", "", "", "", "电压=${v}"],
    ], headers2, info={"流程名称": "BB-表格多行", "产品型号": "DEMO-100"})
    s, b, _ = _import(data)
    valid = isinstance(b, dict) and b.get("valid") is True
    ok("XLS-004", "多行(3行)有效数据导入 valid=true", s == 200 and valid,
       "200, valid=true, 3 行", f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}, rows={len(b.get('rows', [])) if isinstance(b, dict) else 0}, errors={b.get('errors') if isinstance(b, dict) else ''}")
    if valid:
        definition = b["definition"]; definition["name"] = "BB-表格多行"; definition["product_model"] = "DEMO-100"
        sc, sb, _ = create(definition)
        if sc == 201:
            state = do_run(sb["id"])
            ok("XLS-005", "多行导入流程执行 PASS", state.get("status") == "PASS", "运行 PASS", f"status={state.get('status')}")
            CLI.delete(f"/api/scripts/{sb['id']}")
        else:
            ok("XLS-005", "多行导入执行", False, "201", f"HTTP {sc}: {err_text(sb)[:120]}")
    else:
        ok("XLS-005", "多行导入执行", False, "valid=true", "导入未通过")
    # 0 数据行
    data = _xlsx_bytes([], headers, info={"流程名称": "BB-空表", "产品型号": "DEMO-100"})
    s, b, _ = _import(data)
    passed = s == 200 and b.get("valid") is False and any("没有测试项" in e.get("message", "") for e in b.get("errors", []))
    ok("XLS-006", "0 数据行导入返回明确错误", passed, "valid=false + 没有测试项",
       f"HTTP {s}, errors={b.get('errors') if isinstance(b, dict) else b}", boundary=True)
    # 未知列 → 警告忽略
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "11~13", "备注X"]],
                       headers + ["备注"], info={"流程名称": "BB-未知列", "产品型号": "DEMO-100"})
    s, b, _ = _import(data)
    passed = s == 200 and b.get("valid") is True and any("备注" in w for w in b.get("warnings", []))
    ok("XLS-007", "未知列被忽略并给出警告", passed, "valid=true + 警告含备注",
       f"HTTP {s}, warnings={b.get('warnings') if isinstance(b, dict) else b}")
    # 缺必填表头（无 测试项名称）
    data = _xlsx_bytes([["x", "y"]], ["协议", "发送数据"])
    s, b, _ = _import(data)
    neg("XLS-008", "缺「测试项名称」表头 422", s, b)
    # 非法数值 timeout
    headers3 = ["测试项名称", "协议", "发送数据", "超时(ms)"]
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "abc"]], headers3)
    s, b, _ = _import(data)
    passed = s == 200 and b.get("valid") is False and any(e.get("column") == "超时(ms)" for e in b.get("errors", []))
    ok("XLS-009", "非法数值超时列给出带行号列名错误", passed, "valid=false + 超时(ms) 列错误",
       f"HTTP {s}, errors={b.get('errors') if isinstance(b, dict) else b}")
    # retries 11 越界
    headers4 = ["测试项名称", "协议", "发送数据", "重试次数"]
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "11"]], headers4)
    s, b, _ = _import(data)
    passed = s == 200 and b.get("valid") is False and b.get("errors")
    ok("XLS-010", "retries=11 越界导入报错", passed, "valid=false + 错误",
       f"HTTP {s}, errors={b.get('errors') if isinstance(b, dict) else b}", boundary=True)
    # 超长单元格（30000 字符 name）观察不崩溃
    data = _xlsx_bytes([["名" * 30000, "内置仿真器", "AT+VOLTAGE?"]], ["测试项名称", "协议", "发送数据"])
    s, b, _ = _import(data)
    ok("XLS-011", "超长单元格(30000字)不崩溃", s in (200, 422) and s != 500,
       "200/422 明确响应", f"HTTP {s}", boundary=True)
    # 非法区间
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "abc~def"]], headers)
    s, b, _ = _import(data)
    passed = s == 200 and b.get("valid") is False and any(e.get("column") == "期望值" for e in b.get("errors", []))
    ok("XLS-012", "非法区间期望值报错", passed, "valid=false + 期望值列错误",
       f"HTTP {s}, errors={b.get('errors') if isinstance(b, dict) else b}")
    # 非法上传体：非 xlsx / 空 / multipart
    s1, b1, _ = _import(b"this is not excel")
    s2, b2, _ = _import(b"")
    s3, b3, _ = CLI.upload("/api/scripts/import-table", "t.xlsx", data, field="file")
    ok("XLS-013", "非xlsx/空体/multipart 均 422", all(400 <= x < 500 for x in (s1, s2, s3)),
       "三者均 4xx", f"{s1}/{s2}/{s3}", boundary=True)
    # 超过 5MB
    s, b, _ = _import(b"\x00" * (5 * 1024 * 1024 + 1))
    neg("XLS-014", "超过 5MB 上限 422", s, b)
    # sheet 不存在
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "11~13"]], headers)
    s, b, _ = _import(data, sheet="不存在的工作表")
    neg("XLS-015", "指定不存在的工作表 422", s, b)
    # 行错误：缺名称 / 第一行缺协议 / 非法判定方式
    data = _xlsx_bytes([["", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "11~13"]], headers)
    s, b, _ = _import(data)
    p1 = s == 200 and b.get("valid") is False
    data = _xlsx_bytes([["电压", "", "AT+VOLTAGE?", "v", "数值区间", "11~13"]], headers)
    s, b, _ = _import(data)
    p2 = s == 200 and b.get("valid") is False and any(e.get("column") == "协议" for e in b.get("errors", []))
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "v", "不等于X", "11"]], headers)
    s, b, _ = _import(data)
    p3 = s == 200 and b.get("valid") is False and any(e.get("column") == "判定方式" for e in b.get("errors", []))
    ok("XLS-016", "缺名称/首行缺协议/非法判定方式 均行级报错", p1 and p2 and p3,
       "三者 valid=false 带列名", f"缺名称={p1}, 缺协议={p2}, 坏判定={p3}")
    # 颠倒区间：Excel 入口与 JSON 编译入口应一致拒绝（BUG-FLOW-01 同源）
    data = _xlsx_bytes([["电压", "内置仿真器", "AT+VOLTAGE?", "v", "数值区间", "13~11"]], headers)
    s, b, _ = _import(data)
    rejected = s == 200 and b.get("valid") is False and any(e.get("column") == "期望值" for e in b.get("errors", []))
    ok("XLS-017", "Excel 期望值上下限颠倒(13~11)应报错", rejected,
       "valid=false + 期望值列错误",
       f"HTTP {s}, valid={b.get('valid') if isinstance(b, dict) else b}, errors={b.get('errors') if isinstance(b, dict) else ''}",
       boundary=True, bug=BUGS.get("BUG-FLOW-01"), severity="low")


# ---------------------------------------------------------------------------
# 7. 通讯配置
# ---------------------------------------------------------------------------
def section_comm():
    s, b, _ = CLI.get("/api/protocols")
    builtins = [x for x in b if x.get("builtin")] if isinstance(b, list) else []
    protocols = {"simulator", "serial", "can", "tcp", "wifi", "carvera", "modbus", "bluetooth", "mqtt", "jlink"}
    expected = {**{key: key for key in protocols}, "sad350": "modbus"}
    actual = {item["name"]: item["protocol"] for item in builtins}
    ok("COMM-001", "内置通讯项包含各基础协议和 SAD350 光栅尺", s == 200 and actual == expected,
       str(expected), f"HTTP {s}, builtin={actual}")
    # 创建 simulator / tcp 项
    s, b, _ = CLI.post("/api/protocols", {"protocol": "simulator", "label": "BB仿真"})
    sim_name = b.get("name") if isinstance(b, dict) else None
    ok("COMM-002", "新建 simulator 通讯项 201", s == 201 and sim_name, "201, name 生成",
       f"HTTP {s}, name={sim_name}")
    s, b, _ = CLI.post("/api/protocols", {"protocol": "tcp", "label": "BB_TCP"})
    tcp_name = b.get("name") if isinstance(b, dict) else None
    ok("COMM-003", "新建 tcp 通讯项 201", s == 201 and tcp_name, "201, name 生成", f"HTTP {s}, name={tcp_name}")
    if tcp_name:
        s, b, _ = CLI.put(f"/api/protocols/{tcp_name}", {"config": {
            "host": "127.0.0.1", "port": DEVICE_PORT, "timeout_ms": 1500, "allow_shared": True}})
        ok("COMM-004", "PUT 修改 tcp 配置指向虚拟设备", s == 200 and b.get("config", {}).get("port") == DEVICE_PORT,
           "200, port=8732", f"HTTP {s}: {err_text(b)[:120]}")
    # 配置 simulator_2 自定义信号点表
    if sim_name:
        s, b, _ = CLI.put(f"/api/protocols/{sim_name}", {"config": {
            "default_response": "OK", "loopback": False, "latency_ms": 0,
            "responses": {"AT+VOLTAGE?": 12.3}, "values": {},
            "signals": [{"key": "volt", "label": "电压", "type": "number",
                         "source": {"kind": "request", "command": "AT+VOLTAGE?"}}]}})
        ok("COMM-005", "PUT simulator 配置含自定义信号点表", s == 200, "200", f"HTTP {s}: {err_text(b)[:150]}")
    # label 边界
    s, b, _ = CLI.post("/api/protocols", {"protocol": "simulator", "label": "BB仿真"})
    neg("COMM-006", "同类型重复 label 409", s, b, expect_status=409)
    s, b, _ = CLI.post("/api/protocols", {"protocol": "simulator", "label": "   "})
    neg("COMM-007", "空白 label 422", s, b)
    s, b, _ = CLI.post("/api/protocols", {"protocol": "simulator", "label": "长" * 41})
    neg("COMM-008", "label 超过 40 字 422", s, b)
    s, b, _ = CLI.post("/api/protocols", {"protocol": "foobar", "label": "BB坏协议"})
    neg("COMM-009", "不支持的协议类型 422", s, b)
    # PATCH 改名
    if sim_name:
        s, b, _ = CLI.patch(f"/api/protocols/{sim_name}", {"label": "BB仿真改"})
        ok("COMM-010", "PATCH 自定义项改名成功", s == 200 and b.get("label") == "BB仿真改",
           "200, label 更新", f"HTTP {s}, label={b.get('label') if isinstance(b, dict) else b}")
    s, b, _ = CLI.patch("/api/protocols/simulator", {"label": "改内置"})
    neg("COMM-011", "PATCH 内置项改名 409", s, b, expect_status=409)
    s, b, _ = CLI.patch(f"/api/protocols/{sim_name}", {"label": "  "})
    neg("COMM-012", "PATCH 空 label 422", s, b)
    # 同类型重复改名：另建一个 simulator 项，改成 sim 已有的显示名 → 409
    s, b, _ = CLI.post("/api/protocols", {"protocol": "simulator", "label": "BB仿真B"})
    sim3 = b.get("name") if isinstance(b, dict) else None
    if sim3:
        s, b, _ = CLI.patch(f"/api/protocols/{sim3}", {"label": "BB仿真改"})
        neg("COMM-013", "PATCH 同类型重复 label 409", s, b, expect_status=409)
        CLI.delete(f"/api/protocols/{sim3}")
    else:
        neg("COMM-013", "PATCH 同类型重复 label 409", s, b, expect_status=409)
    s, b, _ = CLI.patch("/api/protocols/nope_99", {"label": "x"})
    neg("COMM-014", "PATCH 不存在项 404", s, b, expect_status=404)
    # PUT 非法编解码
    s, b, _ = CLI.put(f"/api/protocols/{tcp_name}", {"config": {"host": "127.0.0.1", "port": DEVICE_PORT, "send_format": "decimal", "send_type": "uint24"}})
    neg("COMM-015", "PUT 非法编解码类型 422", s, b)
    # 连接测试
    s, b, _ = CLI.post("/api/protocols/simulator/test", {"config": {"default_response": "OK", "latency_ms": 0}})
    ok("COMM-016", "simulator 连接测试 ok=true", s == 200 and b.get("ok") is True, "ok=true",
       f"HTTP {s}: {err_text(b)[:120]}")
    s, b, _ = CLI.post(f"/api/protocols/{tcp_name}/test", {"config": {"host": "127.0.0.1", "port": DEVICE_PORT, "timeout_ms": 1500, "allow_shared": True}})
    ok("COMM-017", "tcp 虚拟设备连接测试 ok=true", s == 200 and b.get("ok") is True, "ok=true",
       f"HTTP {s}: {err_text(b)[:120]}")
    s, b, _ = CLI.post(f"/api/protocols/{tcp_name}/test", {"config": {"host": "127.0.0.1", "port": 8799, "timeout_ms": 800, "allow_shared": True}})
    neg("COMM-018", "tcp 不存在端口连接测试失败有明确错误", s, b)
    s, b, _ = CLI.post("/api/protocols/nope_99/test", {"config": {}})
    neg("COMM-019", "连接测试不存在项 404", s, b, expect_status=404)
    # 信号试读
    if sim_name:
        s, b, _ = CLI.post(f"/api/protocols/{sim_name}/signals/test",
                           {"config": {"latency_ms": 0, "responses": {"AT+VOLTAGE?": 12.3},
                                       "signals": [{"key": "volt", "label": "电压", "type": "number",
                                                    "source": {"kind": "request", "command": "AT+VOLTAGE?"}}]},
                            "keys": ["volt"]})
        ok("COMM-020", "simulator 信号试读返回数值", s == 200 and b.get("ok") is True and b.get("values", {}).get("volt") == 12.3,
           "ok=true, volt=12.3", f"HTTP {s}: {err_text(b)[:150]}")
        s, b, _ = CLI.post(f"/api/protocols/{sim_name}/signals/test", {"config": {}, "keys": ["nope"]})
        neg("COMM-021", "试读不存在信号 422", s, b)
        s, b, _ = CLI.post(f"/api/protocols/{sim_name}/signals/test", {"config": {}, "keys": []})
        neg("COMM-022", "试读空 keys 422", s, b)
    # 删除边界
    s, b, _ = CLI.delete("/api/protocols/simulator")
    neg("COMM-023", "删除内置项 409", s, b, expect_status=409)
    # 被启用流程引用 → 409
    ref_flow = v1("BB-引用通讯", [st("a", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")], comm=sim_name)])
    sc, sb, _ = create(ref_flow)
    ref_id = sb.get("id") if sc == 201 else None
    if sim_name and ref_id:
        s, b, _ = CLI.delete(f"/api/protocols/{sim_name}")
        detail = b.get("detail", {}) if isinstance(b, dict) else {}
        passed = s == 409 and isinstance(detail, dict) and "scripts" in detail
        ok("COMM-024", "删除被启用流程引用的通讯项 409 并列出流程", passed,
           "409 + detail.scripts", f"HTTP {s}, detail={str(detail)[:150]}")
        CLI.delete(f"/api/scripts/{ref_id}")
        s, b, _ = CLI.delete(f"/api/protocols/{sim_name}")
        ok("COMM-025", "解除引用后删除通讯项成功", s == 200, "200", f"HTTP {s}: {err_text(b)[:120]}")
    else:
        ok("COMM-024", "删除被引用通讯项", False, "409", f"创建引用流程失败 {sc}")
        ok("COMM-025", "解除引用后删除", False, "200", "前置失败")
    s, b, _ = CLI.delete("/api/protocols/nope_99")
    neg("COMM-026", "删除不存在项 404", s, b, expect_status=404)
    # comm-items 与 signals 目录
    s, b, _ = CLI.get("/api/comm-items")
    struct_ok = s == 200 and isinstance(b, list) and all({"name", "label", "protocol", "summary"} <= set(x) for x in b)
    ok("COMM-027", "comm-items 列表结构正确", struct_ok, "含 name/label/protocol/summary", f"HTTP {s}, n={len(b) if isinstance(b, list) else 0}")
    s, b, _ = CLI.get(f"/api/comm-items/{tcp_name}/signals")
    ok("COMM-028", "comm-items/{name}/signals 返回结构", s == 200 and "items" in b and b.get("name") == tcp_name,
       "200 + items", f"HTTP {s}")
    s, b, _ = CLI.get("/api/comm-items/carvera/signals")
    c_items = b.get("items", []) if isinstance(b, dict) else []
    c_keys = {it.get("key") for it in c_items}
    # 关键信号抽样：状态/坐标/主轴/进度/诊断（含 v0.13 新增的机舱风扇、扩展输入、SD 卡容量）
    key_signals = {"state", "mpos_x", "wpos_z", "spindle_rpm", "progress_percent",
                   "diag_estop", "diag_machinefan_power", "diag_misc_ext_in", "ext_tf_total_mb"}
    ok("COMM-029", "carvera 内置信号目录 83 个且关键信号齐备",
       s == 200 and len(c_items) == 83 and key_signals <= c_keys
       and all(it.get("builtin") for it in c_items),
       "83 个内置信号（builtin=true）+ 关键键名存在", f"HTTP {s}, n={len(c_items)}")
    s, b, _ = CLI.get("/api/comm-items/nope_99/signals")
    neg("COMM-030", "不存在通讯项 signals 404", s, b, expect_status=404)
    # carvera 设备文件
    s, b, _ = CLI.get("/api/protocols/carvera/files")
    entries = b.get("entries", []) if isinstance(b, dict) else []
    ok("COMM-031", "carvera 设备文件列表（仿真）200", s == 200 and isinstance(entries, list),
       "200 + entries 列表", f"HTTP {s}, n={len(entries)}")
    s, b, _ = CLI.get("/api/protocols/carvera/files?path=/etc")
    neg("COMM-032", "carvera 设备路径非 /sd 开头 422", s, b)
    # PUT 非法信号点表（重复键）
    s, b, _ = CLI.put(f"/api/protocols/{tcp_name}", {"config": {"host": "127.0.0.1", "port": DEVICE_PORT,
        "signals": [{"key": "a", "label": "A", "source": {"kind": "request", "command": "X"}},
                    {"key": "a", "label": "A2", "source": {"kind": "request", "command": "Y"}}]}})
    neg("COMM-033", "PUT 重复信号键名 422", s, b)


# ---------------------------------------------------------------------------
# 8. 帧编解码预览
# ---------------------------------------------------------------------------
def _preview(frame, variables=None):
    return CLI.post("/api/comm/frame-preview", {"frame": frame, "variables": variables or {}})


def _frm_ok(cid, title, frame, expect_hex, variables=None, boundary=False):
    s, b, _ = _preview(frame, variables)
    passed = s == 200 and b.get("error") == "" and b.get("hex") == expect_hex
    ok(cid, title, passed, f"hex={expect_hex}", f"HTTP {s}, hex={b.get('hex')}, err={b.get('error')}", boundary=boundary)


def _frm_err(cid, title, frame, variables=None, boundary=True):
    s, b, _ = _preview(frame, variables)
    passed = s == 200 and bool(b.get("error")) and b.get("hex") == ""
    ok(cid, title, passed, "200 + error 非空（预览契约）", f"HTTP {s}, err={b.get('error')}", boundary=boundary)


def section_frame():
    aa55 = {"type": "hex", "value": "AA 55"}
    _frm_ok("FRM-001", "sum8 校验帧 AA55+cmd1", {"fields": [aa55, {"type": "uint16", "value": 1}, {"type": "checksum", "algorithm": "sum8"}]}, "AA 55 00 01 00")
    _frm_ok("FRM-002", "xor8 校验", {"fields": [aa55, {"type": "uint16", "value": 1}, {"type": "checksum", "algorithm": "xor8"}]}, "AA 55 00 01 FE")
    # 4 种 crc16 标准向量 "123456789"
    msg = {"type": "hex", "value": "31 32 33 34 35 36 37 38 39"}
    crc_cases = [("crc16_modbus", "4B 37"), ("crc16_xmodem", "31 C3"), ("crc16_ccitt_false", "29 B1"), ("crc16_arc", "BB 3D")]
    results = []
    for algo, tail in crc_cases:
        s, b, _ = _preview({"fields": [msg, {"type": "checksum", "algorithm": algo}]})
        results.append((algo, b.get("hex"), b.get("error")))
    passed = all(h == "31 32 33 34 35 36 37 38 39 " + t and e == "" for (_, h, e), (_, t) in zip(results, crc_cases))
    ok("FRM-003", "4 种 crc16 算法标准向量正确", passed, "modbus/xmodem/ccitt_false/arc 校验值正确",
       "; ".join(f"{a}={h}" for a, h, _ in results))
    _frm_ok("FRM-004", "变量替换 uint16 ${cmd}", {"fields": [aa55, {"type": "uint16", "value": "${cmd}"}, {"type": "checksum", "algorithm": "sum8"}]}, "AA 55 00 03 02", variables={"cmd": 3})
    _frm_ok("FRM-005", "length 自动长度字段", {"fields": [aa55, {"type": "uint8", "value": 7}, {"type": "length", "from": 0}]}, "AA 55 07 03")
    _frm_err("FRM-006", "uint16 65536 溢出报错", {"fields": [{"type": "uint16", "value": 65536}]})
    _frm_err("FRM-007", "int16 -32769 溢出报错", {"fields": [{"type": "int16", "value": -32769}]})
    _frm_ok("FRM-008", "int16 下限 -32768 / uint16 上限 65535 合法",
            {"fields": [{"type": "int16", "value": -32768}, {"type": "uint16", "value": 65535}]}, "80 00 FF FF", boundary=True)
    _frm_err("FRM-009", "非法 hex / 奇数长度报错", {"fields": [{"type": "hex", "value": "GG"}]})
    s, b, _ = _preview({"fields": [{"type": "hex", "value": "ABC"}]})
    ok("FRM-010", "奇数长度 hex 报错", s == 200 and bool(b.get("error")), "error 非空", f"err={b.get('error')}", boundary=True)
    _frm_err("FRM-011", "未知校验算法报错", {"fields": [aa55, {"type": "checksum", "algorithm": "md5"}]})
    _frm_err("FRM-012", "未知字段类型报错", {"fields": [{"type": "uint24", "value": 1}]})
    _frm_err("FRM-013", "空字段表报错", {"fields": []})
    _frm_err("FRM-014", "未定义变量报错", {"fields": [{"type": "uint16", "value": "${nope}"}]})
    _frm_err("FRM-015", "int16 非整数 1.5 报错", {"fields": [{"type": "int16", "value": 1.5}]})
    _frm_err("FRM-016", "checksum 起始字节超出可用范围报错", {"fields": [aa55, {"type": "checksum", "algorithm": "sum8", "from": 9}]})


# ---------------------------------------------------------------------------
# 9. 串口 / 本地文件 / 禁用 / TCP 执行
# ---------------------------------------------------------------------------
def section_misc():
    s, b, _ = CLI.get("/api/serial-ports")
    ok("MISC-001", "无硬件 serial-ports 返回 200 列表", s == 200 and isinstance(b, list),
       "200 + 列表（可空）", f"HTTP {s}, type={type(b).__name__}")
    s, b, _ = CLI.get("/api/local-files")
    ok("MISC-002", "local-files 空路径列盘符/根目录", s == 200 and "entries" in b,
       "200 + entries", f"HTTP {s}")
    s, b, _ = CLI.get("/api/local-files?path=" + str(BB_DIR))
    ok("MISC-003", "local-files 有效目录列出条目", s == 200 and isinstance(b.get("entries"), list),
       "200 + entries", f"HTTP {s}, n={len(b.get('entries', [])) if isinstance(b, dict) else 0}")
    s, b, _ = CLI.get("/api/local-files?path=" + str(BB_DIR / "no_such_dir_xyz"))
    neg("MISC-004", "local-files 不存在目录 422", s, b)
    s, b, _ = CLI.get("/api/local-files?path=" + str(BB_DIR) + "/../")
    ok("MISC-005", "local-files 路径穿越 ../ 由管理员解析（设计允许）", s == 200 and "entries" in b,
       "200（管理员可浏览任意目录）", f"HTTP {s}", boundary=True)
    s, b, _ = CLI.get("/api/local-files?path=" + "x" * 501)
    neg("MISC-006", "local-files 超长路径(>500) 422", s, b)


def section_disable():
    d = v1("BB-禁用流程", [st("a", [req("AT+SELFTEST?", "s"), asrt("${s}", "equals", "PASS")])])
    s, b, _ = create(d)
    if s != 201:
        ok("DIS-001", "禁用流程前置创建", False, "201", f"HTTP {s}")
        return
    fid = b["id"]
    s, b, _ = CLI.post(f"/api/scripts/{fid}/disable")
    s2, b2, _ = CLI.get(f"/api/scripts/{fid}")
    ok("DIS-001", "disable 后详情仍可取且 enabled=false",
       s == 200 and s2 == 200 and b2.get("enabled") is False, "200 + enabled=false",
       f"disable HTTP {s}, enabled={b2.get('enabled') if isinstance(b2, dict) else b2}")
    sn = unique_sn()
    s, b, _ = CLI.post("/api/test-runs/scan", {"sn": sn, "script_id": fid})
    neg("DIS-002", "禁用后扫码预检 404", s, b, expect_status=404)
    s, b, _ = CLI.post("/api/test-runs", {"sn": sn, "script_id": fid})
    neg("DIS-003", "禁用后开始测试 404", s, b, expect_status=404)
    s, b, _ = CLI.put(f"/api/scripts/{fid}", {"definition": d})
    sn2 = unique_sn()
    s2, b2, _ = CLI.post("/api/test-runs/scan", {"sn": sn2, "script_id": fid})
    ok("DIS-004", "PUT 重新启用后版本递增且可扫码",
       s == 200 and b.get("version") == 2 and b.get("enabled") is True and s2 == 200 and b2.get("can_start") is True,
       "version=2, enabled=true, can_start=true",
       f"PUT HTTP {s} v={b.get('version') if isinstance(b, dict) else b}, scan can_start={b2.get('can_start') if isinstance(b2, dict) else b2}")
    CLI.delete(f"/api/scripts/{fid}")


def section_tcp():
    tcp_name = "tcp_2"
    definition = {
        "schema_version": 1, "name": "BB-TCP整机", "product_model": "DEMO-100",
        "variables": {"cmd_volt": 1, "cmd_self": 2, "cmd_temp": 3},
        "steps": [
            st("volt", [
                {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp",
                 "frame": {"fields": [{"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_volt}"}, {"type": "checksum", "algorithm": "sum8"}]},
                 "parse": {"header": "AA 55", "fields": [{"name": "status", "type": "uint16"}, {"name": "voltage", "type": "int16", "scale": 0.1}]}},
                asrt("${resp.voltage}", "between", [11.0, 12.8]),
            ], protocol="tcp", comm=tcp_name),
            st("temp", [
                {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp_temp",
                 "frame": {"fields": [{"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_temp}"}, {"type": "checksum", "algorithm": "sum8"}]},
                 "parse": {"header": "AA 55", "fields": [{"name": "status", "type": "uint16"}, {"name": "temp", "type": "int16", "scale": 0.1}]}},
                asrt("${resp_temp.temp}", "between", [0, 60]),
            ], protocol="tcp", comm=tcp_name),
            st("selftest", [
                {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp_self",
                 "frame": {"fields": [{"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_self}"}, {"type": "checksum", "algorithm": "sum8"}]},
                 "parse": {"header": "AA 55", "fields": [{"name": "cmd", "type": "uint16"}, {"name": "status", "type": "uint16"}]}},
                asrt("${resp_self.status}", "equals", 1),
            ], protocol="tcp", comm=tcp_name),
        ],
    }
    s, b, _ = create(definition)
    if s == 201:
        state = do_run(b["id"])
        ok("TCP-001", "TCP 虚拟设备 AA55 帧流程执行 PASS",
           state.get("status") == "PASS" and len(state.get("items", [])) == 3,
           "运行 PASS, 3 项", f"status={state.get('status')}, err={state.get('error')}, n={len(state.get('items', []))}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("TCP-001", "TCP 帧流程", False, "201", f"HTTP {s}: {err_text(b)[:150]}")
    # 帧头不符 → 拆分失败
    bad = json.loads(json.dumps(definition))
    bad["name"] = "BB-TCP坏帧头"
    bad["steps"] = [bad["steps"][0]]
    bad["steps"][0]["actions"][0]["parse"]["header"] = "BB 66"
    s, b, _ = create(bad)
    if s == 201:
        state = do_run(b["id"])
        item = state.get("items", [{}])[0]
        ok("TCP-002", "TCP 响应帧头不符按拆分失败判 FAIL",
           state.get("status") == "FAIL" and "响应拆分失败" in (item.get("message") or ""),
           "FAIL + 响应拆分失败", f"status={state.get('status')}, msg={item.get('message', '')[:80]}")
        CLI.delete(f"/api/scripts/{b['id']}")
    else:
        ok("TCP-002", "TCP 坏帧头", False, "201", f"HTTP {s}: {err_text(b)[:150]}")


# ---------------------------------------------------------------------------
# 覆盖率统计
# ---------------------------------------------------------------------------
def coverage_report():
    hits_file = RESULTS_DIR / f"hits_{MODULE}.jsonl"
    hits = set()
    if hits_file.exists():
        for line in hits_file.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("hit"):
                    hits.add(rec["hit"])
            except ValueError:
                pass
    missing = [r for r in REQUIRED_ROUTES if r not in hits]
    print(f"\n=== 接口覆盖：要求 {len(REQUIRED_ROUTES)} 个，命中 {len(REQUIRED_ROUTES) - len(missing)} 个 ===")
    if missing:
        print("未命中：", missing)
    return missing


def reset_leftovers():
    """清理上一轮遗留的 BB-* 流程与自定义通讯项，保证重跑可复现（先删流程再删通讯项，避免引用 409）。"""
    s, b, _ = CLI.get("/api/scripts")
    for row in b if isinstance(b, list) else []:
        if str(row.get("name", "")).startswith("BB"):
            CLI.delete(f"/api/scripts/{row['id']}")
    s, b, _ = CLI.get("/api/protocols")
    for row in b if isinstance(b, list) else []:
        if not row.get("builtin") and str(row.get("label", "")).startswith("BB"):
            CLI.delete(f"/api/protocols/{row['name']}")


def main():
    global CLI
    # 重跑前清理旧结果，保证同 id 只有最终结果
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        p = RESULTS_DIR / name
        if p.exists():
            p.unlink()
    env = Env(MODULE, 8822, DEVICE_PORT, 8742)
    try:
        env.start()
        CLI = Client(env.base_url, MODULE)
        s, b = CLI.login("admin", "admin123")
        if s != 200:
            raise RuntimeError(f"登录失败 HTTP {s}: {b}")
        print("环境就绪，开始测试……", flush=True)
        reset_leftovers()
        for section in (section_crud, section_compile, section_asserts, section_control,
                        section_actions, section_excel, section_comm, section_frame,
                        section_misc, section_disable, section_tcp):
            print(f"\n--- {section.__name__} ---", flush=True)
            try:
                section()
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                REC.case(f"ERR-{section.__name__}", f"{section.__name__} 异常中断",
                         expected="无异常", actual=str(exc), passed=False)
        missing = coverage_report()
        # 汇总
        cases = REC.count
        passed = failed = skipped = boundary = 0
        cp = RESULTS_DIR / f"cases_{MODULE}.jsonl"
        for line in cp.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("status") == "PASS":
                passed += 1
            elif rec.get("status") == "SKIP":  # 环境不具备：单独计数，不算失败
                skipped += 1
            else:
                failed += 1
            if rec.get("boundary"):
                boundary += 1
        print(f"\n=== 汇总：用例 {cases}，通过 {passed}，失败 {failed}，跳过 {skipped}，边界 {boundary} ===")
        if BUGS:
            print("=== 缺陷清单 ===")
            for bid, d in BUGS.items():
                print(f"[{bid}] ({d['severity']}) {d['summary']} @ {d['location']}")
        if missing:
            print("警告：存在未命中接口", missing)
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash(MODULE, exc)
    finally:
        env.stop()


if __name__ == "__main__":
    main()
