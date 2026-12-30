"""“打印变量”动作与单步调试的变量快照。

对应的使用场景：断言失败时想看到变量到底是什么值——
- print 动作把变量当前的值记到测试项（运行详情、报告）和调试面板，不影响判定；
- 单步调试在每个测试项执行后刷新变量快照，调试结束后保留最终快照与打印输出。
"""
from __future__ import annotations

import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import executor as executor_module
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
# TestExecutor 不在模块级直接导入：pytest 会把 “Test” 开头的名字当成测试类去收集
from testsystem.executor import DEBUG_HISTORY_LIMIT, PRINT_MAX_CHARS, _DebugSession, _resolve_print


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "print-action-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.executor.debug_history.clear()
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    # 收尾：中止遗留的调试会话（执行线程在暂停中等待，不释放会卡死后续测试与进程退出）
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.debug_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    app_module.executor.debug_history.clear()


def v1_script(actions: list[dict], *, retries: int = 0) -> dict:
    """单个测试项的 v1 步骤式流程（内置仿真协议，不触碰硬件）。"""
    return {
        "schema_version": 1,
        "name": "打印变量测试流程",
        "product_model": "DBG-PRINT",
        "variables": {},
        "steps": [{
            "id": "check", "name": "读取版本", "protocol": "simulator", "timeout_ms": 5000,
            "retries": retries, "on_fail": "stop", "actions": actions,
        }],
    }


def start_run(admin: TestClient, definition: dict, sn: str, debug: dict | None = None) -> str:
    """保存流程并启动运行，返回运行 ID；正式运行先扫描绑定 SN（调试运行不需要）。"""
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_print_action"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    payload: dict = {"sn": sn, "script_id": script_id}
    if debug is not None:
        payload["debug"] = debug
    else:
        scanned = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
        assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = admin.post("/api/test-runs", json=payload)
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(admin: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


def wait_debug_pause(admin: TestClient, run_id: str) -> dict:
    """轮询直到调试运行进入暂停（超时 5 秒）。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING" or (run["debug"] or {}).get("paused"):
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试运行未在预期时间内暂停：{run}")


# ---------- 打印动作的取值与格式 ----------


def test_resolve_print_formats_values() -> None:
    """${} / 裸路径按变量取值；对象转 JSON，布尔与空值按 JSON 写法；未定义的变量明确标注。"""
    context = {"state": "Idle", "flags": {"homed": False}, "nothing": None, "text": "Run"}
    assert _resolve_print({"value": "${state}"}, context) == "Idle"
    assert _resolve_print({"value": "${flags}"}, context) == '{"homed": false}'
    assert _resolve_print({"value": "${flags.homed}"}, context) == "false"
    assert _resolve_print({"value": "${nothing}"}, context) == "null"
    assert _resolve_print({"value": "${state} / ${text}"}, context) == "Idle / Run"
    assert _resolve_print({"value": "${text}-${missing}"}, context) == "Run-${missing}（未定义的变量：missing）"
    # 同一个未定义变量出现多次只提示一次
    assert _resolve_print({"value": "${a} ${b} ${a}"}, {}) == "${a} ${b} ${a}（未定义的变量：a、b）"
    # 裸路径取不到就是普通文本（与“想打印一句话”无法区分），不提示未定义
    assert _resolve_print({"value": "hello"}, context) == "hello"
    assert _resolve_print({"value": "flags.count"}, context) == "flags.count"
    # 固定值也能打印
    assert _resolve_print({"value": 12}, context) == "12"
    assert _resolve_print({"value": True}, context) == "true"
    assert _resolve_print({"value": [1, 2]}, context) == "[1, 2]"


def test_print_action_validation() -> None:
    """print 必须有 value；label 只能是文本；v1 与 v2 流程共用同一套校验。"""
    with pytest.raises(ScriptValidationError, match=r"steps\[0\].actions\[0\].value 不能为空"):
        compile_script(v1_script([{"type": "print"}]))
    with pytest.raises(ScriptValidationError, match=r"steps\[0\].actions\[0\].value 不能为空"):
        compile_script(v1_script([{"type": "print", "value": ""}]))
    with pytest.raises(ScriptValidationError, match=r"steps\[0\].actions\[0\].label 必须是文本"):
        compile_script(v1_script([{"type": "print", "value": "${a}", "label": 5}]))
    compiled = compile_script(v1_script([{"type": "print", "value": "${a}", "label": "A"}]))
    assert compiled["steps"][0]["actions"] == [{"type": "print", "value": "${a}", "label": "A"}]

    control_flow = {
        "schema_version": 2, "name": "控制流打印", "product_model": "DBG-PRINT", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "node_print", "name": "打印节点", "protocol": "simulator", "on_fail": "stop",
            "actions": [{"type": "print", "value": "${sn}"}],
        }],
    }
    assert compile_script(control_flow)["steps"][0]["actions"] == [{"type": "print", "value": "${sn}"}]


# ---------- 正式运行：打印内容随测试项保存并进入报告 ----------


def test_print_action_records_variable_values(admin: TestClient) -> None:
    """打印内容记在测试项上（label + 值 + 第几次尝试），并写入报告。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "request", "data": "AT+VERSION?", "encoding": "text", "save_as": "version"},
        {"type": "set", "variable": "state", "value": "Idle"},
        {"type": "set", "variable": "flags", "value": {"homed": False, "count": 3}},
        {"type": "print", "value": "${version}", "label": "固件版本"},
        {"type": "print", "value": "${last_response}"},  # 最近一次设备结果
        {"type": "print", "value": "state"},  # 裸变量路径
        {"type": "print", "value": "状态=${state}"},  # 混排文本
        {"type": "print", "value": "${flags.homed}"},  # 嵌套字段
        {"type": "print", "value": "${flags}"},  # 整个对象
        {"type": "print", "value": "${not_defined}"},  # 未定义的变量
        {"type": "print", "value": "a=${not_defined}"},
        {"type": "assert", "actual": "${version}", "operator": "equals", "expected": "1.0.0"},
    ]), "PRT-1"))
    assert run["status"] == "PASS"
    expected = [
        {"label": "固件版本", "value": "1.0.0", "attempt": 1},
        {"label": "${last_response}", "value": "1.0.0", "attempt": 1},
        {"label": "state", "value": "Idle", "attempt": 1},
        {"label": "状态=${state}", "value": "状态=Idle", "attempt": 1},
        {"label": "${flags.homed}", "value": "false", "attempt": 1},
        {"label": "${flags}", "value": '{"homed": false, "count": 3}', "attempt": 1},
        {"label": "${not_defined}", "value": "null（未定义的变量：not_defined）", "attempt": 1},
        {"label": "a=${not_defined}", "value": "a=${not_defined}（未定义的变量：not_defined）", "attempt": 1},
    ]
    assert run["items"][0]["prints"] == expected
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["items"][0]["prints"] == expected
    # 打印不影响判定，正式运行的调试状态为空
    assert run["items"][0]["message"] == "测试通过"
    assert run["debug"] is None


def test_prints_before_failing_assertion_are_kept(admin: TestClient) -> None:
    """断言失败（含重试）时，之前打印的内容仍然保留，并带上是第几次尝试。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "set", "variable": "state", "value": "Idle"},
        {"type": "print", "value": "${state}", "label": "状态"},
        {"type": "assert", "actual": "${state}", "operator": "equals", "expected": "Run"},  # 必失败
    ], retries=1), "PRT-FAIL-1"))
    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["status"] == "FAIL" and item["attempts"] == 2
    assert [(entry["attempt"], entry["value"]) for entry in item["prints"]] == [(1, "Idle"), (2, "Idle")]
    assert "断言失败" in item["message"]


def test_print_truncates_very_long_values(admin: TestClient) -> None:
    """超长值只保留开头并注明原长度，避免整段响应写进数据库和界面。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        {"type": "set", "variable": "blob", "value": "x" * (PRINT_MAX_CHARS + 500)},
        {"type": "print", "value": "${blob}"},
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ]), "PRT-LONG-1"))
    value = run["items"][0]["prints"][0]["value"]
    assert value.startswith("x" * 100)
    assert value.endswith(f"…（共 {PRINT_MAX_CHARS + 500} 字符，已截断）")
    assert len(value) < PRINT_MAX_CHARS + 100


def test_print_action_works_in_control_flow_script(admin: TestClient) -> None:
    """v2 控制流流程的测试节点同样支持打印。"""
    definition = {
        "schema_version": 2, "name": "控制流打印", "product_model": "DBG-PRINT", "variables": {"limit": "2"},
        "subflows": {},
        "steps": [{
            "type": "test", "id": "node_print", "name": "打印节点", "protocol": "simulator", "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "AT+SELFTEST?", "save_as": "self_test"},
                {"type": "print", "value": "${self_test} / ${limit}", "label": "自检"},
                {"type": "assert", "actual": "${self_test}", "operator": "equals", "expected": "PASS"},
            ],
        }],
    }
    run = wait_run_finished(admin, start_run(admin, definition, "PRT-V2-1"))
    assert run["status"] == "PASS"
    assert run["items"][0]["prints"] == [{"label": "自检", "value": "PASS / 2", "attempt": 1}]


# ---------- 单步调试：执行后的变量快照与打印输出在调试结束后仍可查看 ----------


def test_debug_keeps_variables_and_prints_after_failing_step(admin: TestClient) -> None:
    """断言失败导致调试结束时，弹窗里仍能看到该测试项执行后的变量和打印输出。"""
    run_id = start_run(admin, v1_script([
        {"type": "request", "data": "AT+VERSION?", "save_as": "version"},
        {"type": "print", "value": "${version}", "label": "固件版本"},
        {"type": "print", "value": "${last_response}"},
        {"type": "assert", "actual": "${version}", "operator": "equals", "expected": "2.0.0"},  # 必失败
    ]), "DBG-PRT-1", debug={"breakpoints": []})
    run = wait_debug_pause(admin, run_id)
    # 暂停在第一个测试项执行前：还没有设备结果，也没有打印输出
    assert run["debug"]["paused"] is True and run["debug"]["finished"] is False
    assert "version" not in run["debug"]["variables"]
    assert run["debug"]["prints"] == []
    # 在暂停处停留一会儿：这段时间不能算进测试项耗时
    time.sleep(0.6)

    stepped = admin.post(f"/api/test-runs/{run_id}/debug", json={"command": "step"})
    assert stepped.status_code == 200, stepped.text
    run = wait_run_finished(admin, run_id)
    assert run["status"] == "FAIL"
    # 耗时不含调试暂停的 0.6s（暂停不计入耗时）；CI 负载下进程调度有波动，只拦明显把
    # 暂停算进去的情况（>1s），不卡紧容差
    assert run["items"][0]["duration_ms"] < 1000
    # 调试已结束：不再处于暂停，但执行后的变量快照与打印输出保留
    assert run["debug"]["paused"] is False and run["debug"]["finished"] is True
    assert run["debug"]["variables"]["version"] == "1.0.0"
    assert run["debug"]["variables"]["last_response"] == "1.0.0"
    expected = [
        {"label": "固件版本", "value": "1.0.0", "attempt": 1, "step": "读取版本"},
        {"label": "${last_response}", "value": "1.0.0", "attempt": 1, "step": "读取版本"},
    ]
    assert run["debug"]["prints"] == expected
    assert run["items"][0]["prints"] == [{key: entry[key] for key in ("label", "value", "attempt")} for entry in expected]
    # 结束后不再接受调试命令
    assert admin.post(f"/api/test-runs/{run_id}/debug", json={"command": "step"}).status_code == 409


def test_debug_history_is_bounded(tmp_path) -> None:
    """调试结束后保留的状态有上限：超出淘汰最早的运行。"""
    database = Database(tmp_path / "history.db")
    database.initialize()
    executor = executor_module.TestExecutor(database)
    try:
        for index in range(DEBUG_HISTORY_LIMIT + 5):
            executor._remember_debug(f"run_{index}", _DebugSession([]))
        assert len(executor.debug_history) == DEBUG_HISTORY_LIMIT
        assert executor.debug_state("run_0") is None
        assert executor.debug_state(f"run_{DEBUG_HISTORY_LIMIT + 4}")["finished"] is True
    finally:
        executor.shutdown()


# ---------- 老数据库升级 ----------


def test_old_database_gets_prints_column(tmp_path) -> None:
    """加入打印动作之前建的库：启动时自动给 test_items 补 prints_json 列，历史数据默认为空列表。"""
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE test_items (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, item_id TEXT NOT NULL, "
        "node_id TEXT, path TEXT, iteration INTEGER, item_name TEXT NOT NULL, sequence INTEGER NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'PENDING', expected TEXT, actual TEXT, message TEXT, "
        "attempts INTEGER NOT NULL DEFAULT 0, details_json TEXT NOT NULL DEFAULT '[]', started_at TEXT, "
        "finished_at TEXT, duration_ms INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute("INSERT INTO test_items(run_id, item_id, item_name, sequence) VALUES ('run_old', 's1', '旧测试项', 0)")
    connection.commit()
    connection.close()
    database = Database(path)
    database.initialize()
    row = database.one("SELECT prints_json FROM test_items WHERE run_id = 'run_old'")
    assert row["prints_json"] == "[]"
