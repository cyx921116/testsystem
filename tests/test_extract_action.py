"""“文本提数”动作（extract）：用正则从应答文本里取出一个值存进变量。

对应的使用场景：设备回的是带前缀的文本（如无线探针模块的 ``V3.85``），数值断言和老化曲线都没法直接用；
先提数得到 3.85，再断言区间、作为监控变量画曲线。

覆盖：编译校验（必填项、正则合法性、灾难性回溯、捕获组范围）、取值规则（类型转换、捕获组选择、
没匹配到时的 default / 失败）、正式运行与报告、v2 控制流、老化任务的监控变量候选与逐轮记录。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.aging import extract_steps
from testsystem.aging_worker import run_channel
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.executor import EXTRACT_TEXT_MAX_CHARS, StepFailure, _extract_value, _text_number
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS
from testsystem.utils import REGEX_MAX_TEXT_CHARS, regex_backtracking_risk, regex_safe_length


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "extract-action-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    app_module.aging_manager.shutdown()


def v1_script(actions: list[dict], *, retries: int = 0) -> dict:
    """单个测试项的 v1 步骤式流程（内置仿真协议，不触碰硬件）。"""
    return {
        "schema_version": 1,
        "name": "文本提数测试流程",
        "product_model": "DBG-EXTRACT",
        "variables": {},
        "steps": [{
            "id": "check", "name": "读取电量", "protocol": "simulator", "timeout_ms": 5000,
            "retries": retries, "on_fail": "stop", "actions": actions,
        }],
    }


def extract_action(**overrides) -> dict:
    """一条合法的文本提数动作，按需覆盖字段。"""
    return {"type": "extract", "source": "${reply}", "pattern": r"V([\d.]+)", "variable": "voltage", **overrides}


def start_run(client: TestClient, definition: dict, sn: str) -> str:
    """保存流程、扫码并启动运行，返回运行 ID。"""
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_extract_action"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


# ---------- 编译校验 ----------


def test_extract_action_validation() -> None:
    """source / pattern / variable 必填；正则要合法、不能有灾难性回溯的写法；捕获组与 value_type 只认合法取值。"""
    def errors_of(action: dict) -> list[str]:
        with pytest.raises(ScriptValidationError) as info:
            compile_script(v1_script([action]))
        return info.value.errors

    assert any("actions[0].source 不能为空" in text for text in errors_of(extract_action(source="")))
    assert any("actions[0].pattern 不能为空" in text for text in errors_of(extract_action(pattern="  ")))
    assert any("actions[0].pattern 正则无效" in text for text in errors_of(extract_action(pattern="V(")))
    # 嵌套的可变长度重复会把执行线程卡死：保存时就拦下（与 SN 规则同一套检查）
    risky = errors_of(extract_action(pattern=r"(a+)+V(\d+)"))
    assert any("actions[0].pattern 有嵌套的可变长度重复" in text for text in risky)
    assert any("actions[0].group 超出范围" in text for text in errors_of(extract_action(group=2)))
    assert any("actions[0].group 超出范围" in text for text in errors_of(extract_action(group="3")))
    assert any("actions[0].group 不存在" in text for text in errors_of(extract_action(group="volt")))
    assert any("actions[0].group 必须是捕获组序号" in text for text in errors_of(extract_action(group=[1])))
    assert any("actions[0].variable 不是合法变量名" in text for text in errors_of(extract_action(variable="1bad")))
    assert any("actions[0].value_type 仅支持" in text for text in errors_of(extract_action(value_type="int")))

    # 合法写法原样保留：捕获组可以是序号（含字符串写法）或命名组，value_type 缺省为 auto
    for action in (
        extract_action(),
        extract_action(group=0, value_type="number"),
        extract_action(group="1"),
        extract_action(pattern=r"(?P<volt>[\d.]+)v\]", group="volt"),
        extract_action(source="电量 ${d.voltage} V，地址 ${d.addr}", default=-1, value_type="text"),
    ):
        assert compile_script(v1_script([action]))["steps"][0]["actions"] == [action]

    # v2 控制流的测试节点走同一套校验
    control_flow = {
        "schema_version": 2, "name": "控制流提数", "product_model": "DBG-EXTRACT", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "node_extract", "name": "提数节点", "protocol": "simulator", "on_fail": "stop",
            "actions": [extract_action(source="V3.85")],
        }],
    }
    assert compile_script(control_flow)["steps"][0]["actions"] == [extract_action(source="V3.85")]
    with pytest.raises(ScriptValidationError, match=r"steps\[0\].actions\[0\].pattern 正则无效"):
        compile_script({**control_flow, "steps": [{**control_flow["steps"][0], "actions": [extract_action(pattern="[")]}]})


def test_backtracking_risk_heuristic() -> None:
    """回溯风险检查：常见的提数写法不误报，嵌套的可变长度重复报出来，写错了的正则交给编译报错。"""
    assert regex_backtracking_risk(r"V([\d.]+)") == ""
    assert regex_backtracking_risk(r"(-?\d+(?:\.\d+)?)") == ""
    assert regex_backtracking_risk(r'"voltage"\s*:\s*([0-9.]+)') == ""
    assert regex_backtracking_risk(r"^(SN-)+\d+$") == ""  # 重复的是固定的三个字符
    assert regex_backtracking_risk(r"^(\w+)\d+$") == ""  # 重复没有嵌套，而且锚定了：只有一个起始位置
    assert regex_backtracking_risk(r"(?:\.(\d+))?V") == ""  # 可选的“0 或 1 次”至多让搜索量翻倍
    assert regex_backtracking_risk(r"(a+)+") == "有嵌套的可变长度重复"
    assert regex_backtracking_risk(r"(\d+\.?)+V") == "有嵌套的可变长度重复"
    assert regex_backtracking_risk(r"(ab*)+C") == "有嵌套的可变长度重复"
    assert regex_backtracking_risk(r"(a+){0,3}$") == "有嵌套的可变长度重复"  # 有上限但不止 1 次，照样会爆
    assert regex_backtracking_risk("(") == ""


ADJACENT = "有相邻的可变长度重复能匹配同样的字符"
AMBIGUOUS_BRANCH = "重复的内容里有多个分支能匹配同样的字符"


def test_backtracking_risk_adjacent_repeats() -> None:
    """不嵌套、但相邻且能匹配同样字符的可变长度片段同样会把回溯量拖垮（``a*a*b`` 在 5000 个 a 上实测 19 秒）。
    按回溯量估算：相乘之后超过预算才报，所以锚定的、首字符不重叠的写法照常通过。"""
    # 并列的可变长度重复：不锚定时每个位置都可能白试一遍；中间夹着能匹配同样字符的固定字符（a*aa*b）链条也不断
    for pattern in (r"a*a*b", r".*\d+x", r"\d+\s*\d+x", r"a*aa*b", r"(\w+)\d+$", r"^a*a*a*b", r"SN\d+.*\d+x"):
        assert regex_backtracking_risk(pattern) == ADJACENT, pattern
    # 一串可选片段：``a?a?…a?b`` 作用在 ``"a"*k`` 上要试 2^k 种分配（与文本长度无关）
    assert regex_backtracking_risk("a?" * 12 + "b") == ""
    assert regex_backtracking_risk("a?" * 13 + "b") == ADJACENT
    assert regex_backtracking_risk("(a?){5}") == ""
    assert regex_backtracking_risk(r"(a?){20}b") == ADJACENT  # 固定次数的重复包着可选片段，就是一串可选片段
    assert regex_backtracking_risk(r"(a?){20}") == ""  # 整个正则能匹配空串：第一个位置就成功，不用往后试
    assert regex_backtracking_risk(r"(?:a|){20}b") == ADJACENT  # 固定次数的重复里带空分支，也是一串可选片段
    assert regex_backtracking_risk("(a?)*") == "有嵌套的可变长度重复"  # 次数不定的嵌套写法按嵌套报，说法更准确
    # 可选片段之间隔着必须匹配的字符，没法互相争字符：个数再多也不报
    assert regex_backtracking_risk(r"(?:\d\d?a?){9}") == ""
    # 锚定、或者前面有必须匹配的字符时，回溯量有限
    for pattern in (r"^\d+\s*\d+$", r"^a*a*b", r"SN\d+.*x", r"\d+\s+\d+x", r"\d?\d?:", r"^\s*(\d*)\s*$"):
        assert regex_backtracking_risk(pattern) == "", pattern
    for pattern in (
        r"^V?\d+(\.\d+)?$",
        r"(\d{1,3}\.){3}\d{1,3}(:\d+)?",
        r"^(?:\w{3}\s+)?\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*(?:AM|PM)?$",
        r"^(?:https?://)?[\w.-]+(?::\d+)?(?:/[^?#]*)?(?:\?[^#]*)?(?:#.*)?$",
    ):
        assert regex_backtracking_risk(pattern) == "", pattern
    # 看着很正常的 URL 正则也会卡：三个可选组里的 ``\S*`` 都能匹配 ? 和 #，实测 803 个字符 0.4 秒、按三次方涨，
    # 5000 个字符要 100 秒左右。让相邻的片段能匹配的字符不重叠（上面那条）就没事
    assert regex_backtracking_risk(r"^(?:https?://)?[\w.-]+(?::\d+)?(?:/\S*)?(?:\?\S*)?(?:#\S*)?$") == ADJACENT


def test_backtracking_risk_alternation_inside_repeat() -> None:
    """重复的内容里几个分支能匹配同样的字符：``(?:aa|a.)*b`` 在 50 个 a 上实测 4.3 秒，每多 3 个字符翻一倍。"""
    for pattern in (r"(?:aa|a.)*b", r"(?:a.|ab)*c"):
        assert regex_backtracking_risk(pattern) == AMBIGUOUS_BRANCH, pattern
    # 重复次数有上限时按倍数算进回溯量；分支从第二个字符起就分叉（in|is|it）的，引擎只试得成一支，不报
    assert regex_backtracking_risk(r"(?:aa|a.){20}b") == ADJACENT
    assert regex_backtracking_risk(r"(?:aa|a.){3}b") == ""
    for pattern in (r"(?:in|is|it)+", r"(?:foo|bar|baz)+", r"(?:ab|cd)*x"):
        assert regex_backtracking_risk(pattern) == "", pattern


def test_regex_safe_length() -> None:
    """每个正则有自己能安全匹配的文本长度：回溯量偏大的写法给出一个更小的长度，指数级的给 0。"""
    assert regex_safe_length(r"^V?\d+") == REGEX_MAX_TEXT_CHARS
    assert regex_safe_length(r"V([\d.]+)") == REGEX_MAX_TEXT_CHARS
    assert regex_safe_length(r"(a+)+") == 0
    assert regex_safe_length("(") == REGEX_MAX_TEXT_CHARS  # 写错的正则交给编译报错
    # 2 个没有上限的片段 + 起始位置数 = 3 次方：309 个字符时刚好不超预算
    assert regex_safe_length(r"a*a*b") == 309
    # 只有次数有上限的可选片段：2^13 × 起始位置数
    assert regex_safe_length("a?" * 13 + "b") == 3661
    assert regex_safe_length(r"(a?){20}b") == 27
    # 整串匹配只有一个起始位置：同样的写法能匹配更长的文本
    assert regex_safe_length(r"\w+\d+$", full=True) == REGEX_MAX_TEXT_CHARS
    # 和 regex_backtracking_risk 对得上：安全长度到顶的写法不报，没到顶的都报
    for pattern in (r"a*a*b", "a?" * 13 + "b", r"(a?){20}b", r"^a*a*a*b", r"\s*(\d*)\s*-\s*(\d*)\s*$"):
        limit = regex_safe_length(pattern)
        assert ADJACENT in regex_backtracking_risk(pattern) and 0 < limit < REGEX_MAX_TEXT_CHARS, pattern


def test_backtracking_risk_other_constructs() -> None:
    """反向引用、环视、忽略大小写、位置断言、能匹配空串的正则。"""
    # 反向引用的长度跟着它引用的分组走：和分组直接挨着时，分组每让出一个字符它都要重新比一遍
    assert regex_backtracking_risk(r"(a*)\1x") == ADJACENT
    assert regex_backtracking_risk(r"(\w+)\s*\1") == ADJACENT
    # 分组和反向引用之间有必须匹配的字符，或者有 \b 把分组的结尾限制住：不报
    assert regex_backtracking_risk(r"(a+)b\1x") == ""
    assert regex_backtracking_risk(r"\b(\w+)\b\s*\1\b") == ""
    # 环视里面也要自己匹配一遍：里面的嵌套重复照样是指数级的
    assert regex_backtracking_risk(r"(?=(a+)+$)a") == "有嵌套的可变长度重复"
    assert regex_backtracking_risk(r"(?!(a+)+$)b") == "有嵌套的可变长度重复"
    assert regex_backtracking_risk(r"(?!(?:ab|a.)*c)x") == AMBIGUOUS_BRANCH
    # 忽略大小写时 [a-z] 和 [A-Z] 是同一批字符
    assert regex_backtracking_risk(r"(?i)[a-z]+\s*[A-Z]+x") == ADJACENT
    assert regex_backtracking_risk(r"(?i:a*)[A-Z]*x") == ADJACENT
    # 整个正则能匹配空串的，搜索在第一个位置就成功，不用乘起始位置数
    assert regex_backtracking_risk("a*a*") == ""
    assert regex_backtracking_risk(r"(a*)\1") == ""


def test_backtracking_risk_check_itself_is_bounded() -> None:
    """检查器自己不能被卡住：挨着的片段太多时两两比较是平方级的，超过上限按“写法太复杂”拦下。"""
    pattern = "(?:" * 14 + "a?" + "){2}" * 14  # 展开不完的固定次数重复
    start = time.perf_counter()
    assert "写法太复杂" in regex_backtracking_risk(pattern)
    assert regex_safe_length(pattern) == 0
    assert time.perf_counter() - start < 2
    # 很长的字面量不受影响
    assert regex_backtracking_risk("x" * 3000 + r"(\d+)") == ""


def test_extract_runtime_guard_for_regexes_saved_before_the_check() -> None:
    """升级前存下的提数正则回溯量会失控（保存时的检查以前看不出这类写法）：不去匹配，按测试项失败处理。

    输入取得很短（旧代码上一瞬间就跑完、报的是“没有匹配”），这样这条用例在旧代码上是干脆的失败而不是把测试进程拖死。
    """
    context = {"reply": "V3.85"}
    with pytest.raises(StepFailure, match="重复的内容里有多个分支能匹配同样的字符"):
        _extract_value(extract_action(source="a" * 12, pattern=r"(?:aa|a.)*b"), context, [])
    # 回溯量偏大但不是指数级的：安全长度以内照常提数，超了才拒绝
    limit = regex_safe_length(r".*?(\d+)")
    assert _extract_value(extract_action(source="a" * (limit - 4) + "1234", pattern=r".*?(\d+)"), context, []) == 1234
    with pytest.raises(StepFailure, match=f"安全长度 {limit} "):
        _extract_value(extract_action(source="a" * limit + "1234", pattern=r".*?(\d+)"), context, [])
    # 没有回溯风险的写法不限制文本长度
    assert _extract_value(extract_action(source="x" * 9000 + " V3.85"), context, []) == 3.85


# ---------- 取值规则（直接调执行器的实现） ----------


def test_text_number_casts_int_and_float_and_rejects_the_rest() -> None:
    assert _text_number("12") == 12 and isinstance(_text_number("12"), int)
    assert _text_number("-3") == -3
    assert _text_number("3.85") == 3.85 and isinstance(_text_number("3.85"), float)
    assert _text_number(".5") == 0.5 and _text_number("4.") == 4.0 and _text_number("1e-3") == 0.001
    assert _text_number("1.0.0") is None
    assert _text_number("nan") is None and _text_number("inf") is None
    assert _text_number("007A") is None and _text_number("") is None


def test_extract_value_converts_numbers_by_default() -> None:
    """auto：像数字的文本转成数值（整数 / 小数），其余保持文本；前后空白不影响判断。"""
    context = {"reply": "V3.85"}
    assert _extract_value(extract_action(), context, []) == 3.85
    assert _extract_value(extract_action(source="count=12", pattern=r"count=(\d+)", variable="count"), context, []) == 12
    assert _extract_value(extract_action(source="版本 1.0.0", pattern=r"版本 (\S+)", variable="version"), context, []) == "1.0.0"
    assert _extract_value(extract_action(source="  V 3.85 V ", pattern=r"V\s*([\d.]+)"), context, []) == 3.85
    # 纯数字的编号默认也会转成数值（007 → 7）：要保留原样得选“存为文本”
    assert _extract_value(extract_action(source="SN-007", pattern=r"SN-(\d+)"), context, []) == 7


def test_extract_value_respects_value_type() -> None:
    context = {"reply": "SN-007"}
    sn_pattern = extract_action(source="${reply}", pattern=r"SN-(\d+)")
    assert _extract_value({**sn_pattern, "value_type": "text"}, context, []) == "007"
    assert _extract_value({**sn_pattern, "value_type": "number"}, context, []) == 7
    with pytest.raises(StepFailure, match=r"提取到的 'SN' 不是数值"):
        _extract_value({**sn_pattern, "value_type": "number", "pattern": r"(SN)-\d+"}, context, [])
    # text：像数字也原样保留
    assert _extract_value(extract_action(value_type="text"), {"reply": "V3.85"}, []) == "3.85"


def test_extract_value_picks_the_requested_group() -> None:
    context = {"reply": "WP power: [3.85v], addr: [1085]"}
    pattern = r"\[([\d.]+)v\], addr: \[(\d+)\]"
    # 不填 group：取第 1 个捕获组
    assert _extract_value(extract_action(pattern=pattern), context, []) == 3.85
    # 0 = 整个匹配
    assert _extract_value(extract_action(pattern=pattern, group=0), context, []) == "[3.85v], addr: [1085]"
    assert _extract_value(extract_action(pattern=pattern, group=2), context, []) == 1085
    assert _extract_value(extract_action(pattern=pattern, group="2"), context, []) == 1085  # 表单里可能存成字符串
    # 命名捕获组
    named = extract_action(pattern=r"\[(?P<volt>[\d.]+)v\]", group="volt")
    assert _extract_value(named, context, []) == 3.85
    # 正则里没有圆括号：整个匹配就是结果
    assert _extract_value(extract_action(source="3.85", pattern=r"[\d.]+"), context, []) == 3.85
    # 多分支正则里没命中的那一组取不到值：明确失败，而不是存进一个 None
    branch = extract_action(pattern=r"\[(?P<volt>[\d.]+)v\]|\[(?P<addr>\d+)\]", group="addr")
    with pytest.raises(StepFailure, match="捕获组 'addr' 没有参与匹配"):
        _extract_value(branch, context, [])
    # 越界的捕获组在保存流程时就会被拦下；这里直接调执行器，验证兜底也会明确失败而不是抛出 IndexError
    with pytest.raises(StepFailure, match="正则里没有捕获组 5"):
        _extract_value(extract_action(source="V3.85", group=5), context, [])


def test_extract_value_source_rules() -> None:
    """source 的取值规则与“打印变量”相同：${} 模板、裸变量路径、混排文本；对象整体转成 JSON 再查找。"""
    context = {"reply": "V3.85", "status": {"probe_voltage": 3.85, "state": "Idle"}, "unit": "V"}
    assert _extract_value(extract_action(source="reply"), context, []) == 3.85
    assert _extract_value(extract_action(source="${reply} ${unit}", pattern=r"V([\d.]+) V"), context, []) == 3.85
    assert _extract_value(extract_action(source="${status}", pattern=r'"probe_voltage": ([\d.]+)'), context, []) == 3.85
    # 固定文本也能提
    assert _extract_value(extract_action(source="V4.20"), context, []) == 4.2
    # ${} 里是不存在的变量：明确失败（拿“未定义”的占位文本去匹配没有意义）
    with pytest.raises(StepFailure, match="未定义的变量：missing"):
        _extract_value(extract_action(source="${missing}"), context, [])
    # 裸路径取不到则按普通文本处理（与打印变量一致）
    assert _extract_value(extract_action(source="V3.7"), {}, []) == 3.7


def test_extract_value_when_nothing_matches() -> None:
    context = {"reply": "OK", "fallback": -1}
    # 没填 default：测试项失败，失败信息带上原文和正则（报告里能对照）
    with pytest.raises(StepFailure) as info:
        _extract_value(extract_action(), context, [])
    assert str(info.value) == "文本提数失败：文本里没有与正则匹配的内容"
    assert info.value.actual == "OK" and info.value.expected == r"V([\d.]+)"
    # 填了 default：存 default（可以是 ${变量}），不判失败
    assert _extract_value(extract_action(default=0), context, []) == 0
    assert _extract_value(extract_action(default="${fallback}"), context, []) == -1
    # 原文很长时只带回开头
    blob = "x" * (EXTRACT_TEXT_MAX_CHARS + 100)
    with pytest.raises(StepFailure) as info:
        _extract_value(extract_action(), {"reply": blob}, [])
    assert info.value.actual.startswith("x" * EXTRACT_TEXT_MAX_CHARS)
    assert info.value.actual.endswith(f"…（共 {EXTRACT_TEXT_MAX_CHARS + 100} 字符）")


# ---------- 正式运行 / 报告 / 老化 ----------


def test_extract_action_in_production_run(admin: TestClient) -> None:
    """设备应答是带前缀的文本：提数后才能做数值断言；提出来的值可以打印、进报告。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "request", "data": "AT+VOLTAGE?", "save_as": "raw"},
        {"type": "extract", "source": "${raw}", "pattern": r"([\d.]+)", "variable": "voltage"},
        {"type": "print", "value": "${voltage}", "label": "电压"},
        {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.5, 12.5]},
    ]), "EXT-1"))
    assert run["status"] == "PASS"
    item = run["items"][0]
    assert item["prints"] == [{"label": "电压", "value": "12.0", "attempt": 1}]
    assert item["assertions"][0]["passed"] is True
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["items"][0]["prints"] == item["prints"]


def test_extract_failure_fails_the_step_and_keeps_source_text(admin: TestClient) -> None:
    """没匹配到（也没填 default）：测试项失败，实测值是原文、期望值是正则；重试后仍失败。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "request", "data": "AT+VERSION?", "save_as": "raw"},
        {"type": "extract", "source": "${raw}", "pattern": r"V([\d.]+)", "variable": "voltage"},
        {"type": "assert", "actual": "${voltage}", "operator": "gte", "expected": 3.0},
    ], retries=1), "EXT-FAIL-1"))
    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["status"] == "FAIL" and item["attempts"] == 2
    assert item["message"] == "文本提数失败：文本里没有与正则匹配的内容"
    assert item["actual"] == "1.0.0" and item["expected"] == r"V([\d.]+)"
    # 提数失败后断言没有执行
    assert item["assertions"] == []


def test_extract_default_keeps_the_run_passing(admin: TestClient) -> None:
    """可选字段没匹配到时存的值：这次取不到不算失败，存 0 后面的断言照常执行。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "request", "data": "AT+VERSION?", "save_as": "raw"},
        {"type": "extract", "source": "${raw}", "pattern": r"V([\d.]+)", "variable": "voltage", "default": 0},
        {"type": "assert", "actual": "${voltage}", "operator": "equals", "expected": 0},
    ]), "EXT-DEFAULT-1"))
    assert run["status"] == "PASS"
    assert run["items"][0]["assertions"][0]["actual"] == 0


def test_extract_action_works_in_control_flow_script(admin: TestClient) -> None:
    """v2 控制流：循环体里的测试节点每一轮都提数、断言。"""
    definition = {
        "schema_version": 2, "name": "控制流提数", "product_model": "DBG-EXTRACT", "variables": {"reply": "V11.9"},
        "subflows": {},
        "steps": [{
            "type": "loop", "id": "loop_read", "name": "读两次", "on_fail": "stop",
            "mode": "count", "count": 2, "max_iterations": 5, "break_on_fail": True,
            "steps": [{
                "type": "test", "id": "node_extract", "name": "提数节点", "protocol": "simulator", "on_fail": "stop",
                "actions": [
                    {"type": "extract", "source": "${reply}", "pattern": r"V([\d.]+)", "variable": "voltage"},
                    {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.0, 12.5]},
                ],
            }],
        }],
    }
    run = wait_run_finished(admin, start_run(admin, definition, "EXT-V2-1"))
    assert run["status"] == "PASS", run
    assert [item["status"] for item in run["items"] if item["node_id"] == "node_extract"] == ["PASS", "PASS"]
    assert [item["iteration"] for item in run["items"] if item["node_id"] == "node_extract"] == [1, 2]


def test_aging_offers_and_records_the_extracted_variable(admin: TestClient) -> None:
    """老化任务：监控变量候选里有文本提数存的变量；逐轮记录的是提出的数值。"""
    definition = v1_script([
        {"type": "request", "data": "AT+VOLTAGE?", "save_as": "raw"},
        {"type": "extract", "source": "${raw}", "pattern": r"([\d.]+)", "variable": "voltage"},
        {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.0, 12.5]},
    ])
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_extract_action"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    preview = admin.get(f"/api/aging/flow-preview?script_id={created.json()['id']}").json()
    assert preview["supported"] is True
    assert preview["variables"] == ["raw", "voltage"]

    # 不起子进程，直接跑通道主循环：仿真器回带前缀的文本，提数后的数值进入逐轮记录
    messages: list[dict] = []
    spec = {
        "job_id": "aging_unit", "channel_no": 7, "sn": "SN-UNIT-0001", "product_model": "DBG-EXTRACT",
        "steps": extract_steps(compile_script(definition)), "variables": {},
        "comm_items": {"simulator": {
            "protocol": "simulator",
            "config": {**DEFAULT_PROTOCOL_CONFIGS["simulator"], "latency_ms": 0, "responses": {"AT+VOLTAGE?": "V12.3"}},
        }},
        "settings": {"interval_s": 0, "duration_s": 0, "max_cycles": 2, "fail_policy": "stop", "fail_limit": 0},
        "metrics": ["voltage"], "start_cycle": 1, "pass_count": 0, "fail_count": 0, "elapsed_s": 0, "stats": {},
    }
    result = run_channel(messages.append, lambda: False, spec)
    assert result["status"] == "PASS" and result["pass_count"] == 2
    # 记录的是数值 12.3（不是文本 "V12.3"），统计随之可用
    assert result["values"] == {"voltage": 12.3}
    assert result["stats"]["voltage"] == {"min": 12.3, "max": 12.3, "sum": 24.6, "count": 2}
    # 不指定监控变量时，自动收集也会带上它
    result = run_channel(lambda _message: None, lambda: False, {**spec, "metrics": []})
    assert result["values"]["voltage"] == 12.3
