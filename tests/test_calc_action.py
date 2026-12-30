"""“计算表达式”动作（calc）与人工输入 `optional_if_set`：把读数/回读转成自动判定，减少人工换算与弹窗。"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.utils import CalcError, calc_expression_error, evaluate_calc


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "calc-action-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        time.sleep(0.05)


def v1_script(actions: list[dict], *, sn_source: bool = False) -> dict:
    return {
        "schema_version": 1,
        "name": "计算与可选输入流程",
        "product_model": "CALC-100",
        "variables": {},
        "steps": [{
            "id": "calc_step", "name": "自动计算判定", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


def start_run(client: TestClient, definition: dict, sn: str) -> str:
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_calc_action"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"] is True, scanned.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 10
    run = client.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline and run["status"] == "RUNNING":
        time.sleep(0.05)
        run = client.get(f"/api/test-runs/{run_id}").json()
    assert run["status"] != "RUNNING", run
    return run


# ---------- 表达式求值 ----------


def test_evaluate_calc_arithmetic_and_functions() -> None:
    assert evaluate_calc("abs(0.012 - 0.004)") == pytest.approx(0.008)
    assert evaluate_calc("max(1, 5, 3) - min(1, 5, 3)") == 4
    assert evaluate_calc("sqrt(16) + round(1.234, 2)") == pytest.approx(5.23)
    assert evaluate_calc("(1 + 2) * 3 / 2") == pytest.approx(4.5)
    for bad in ("", "a + 1", "__import__('os')", "1 / 0", "1 +"):
        with pytest.raises(CalcError):
            evaluate_calc(bad)


def test_evaluate_calc_rejects_overflow_and_huge_power_safely() -> None:
    """超范围大数/大指数只能抛 CalcError（不能泄漏原生 OverflowError 或卡死服务）。"""
    for bad in ("10**400", "2**1024", "1e308 * 10", "9" * 400):
        with pytest.raises(CalcError):
            evaluate_calc(bad)
    started = time.monotonic()
    with pytest.raises(CalcError, match="指数"):
        evaluate_calc("9**9**9")
    assert time.monotonic() - started < 1.0, "大指数幂运算在校验阶段就应被拒绝，不能真的去算"
    assert evaluate_calc("2**1000") > 1e300
    assert calc_expression_error("10**400")
    with pytest.raises(ScriptValidationError) as excinfo:
        compile_script(v1_script([{"type": "calc", "variable": "x", "expression": "10**400"}]))
    assert "expression" in str(excinfo.value)


def test_compile_validates_calc_and_optional_input() -> None:
    good = v1_script([
        {"type": "set", "variable": "a", "value": 0.01},
        {"type": "set", "variable": "b", "value": 0.004},
        {"type": "calc", "variable": "diff", "expression": "abs(${a} - ${b})"},
        {"type": "input", "variable": "code", "message": "补录编号", "optional_if_set": True},
    ])
    compiled = compile_script(good)
    assert compiled["steps"][0]["actions"][2] == {
        "type": "calc", "variable": "diff", "expression": "abs(${a} - ${b})",
    }
    assert compiled["steps"][0]["actions"][3]["optional_if_set"] is True

    bad_cases = [
        ([{"type": "calc", "variable": "1bad", "expression": "1 + 1"}], "variable 不是合法变量名"),
        ([{"type": "calc", "variable": "ok", "expression": "abs(${a} - ${b}))"}], "expression"),
        ([{"type": "calc", "variable": "ok", "expression": "eval('1')"}], "expression"),
        ([{"type": "input", "variable": "code", "message": "补录", "optional_if_set": "yes"}], "optional_if_set 必须是布尔值"),
    ]
    for actions, fragment in bad_cases:
        with pytest.raises(ScriptValidationError) as excinfo:
            compile_script(v1_script(actions))
        assert fragment in str(excinfo.value), excinfo.value.errors


def test_calc_action_computes_range_and_asserts(admin: TestClient) -> None:
    definition = v1_script([
        {"type": "set", "variable": "a", "value": 0.0123},
        {"type": "set", "variable": "b", "value": 0.0041},
        {"type": "calc", "variable": "diff", "expression": "abs(${a} - ${b})"},
        {"type": "assert", "actual": "${diff}", "operator": "between", "expected": [0, 0.01]},
        {"type": "calc", "variable": "span", "expression": "max(${a}, ${b}, 0.02) - min(${a}, ${b}, 0.02)"},
        {"type": "assert", "actual": "${span}", "operator": "between", "expected": [0, 0.02]},
    ])
    run = wait_run_finished(admin, start_run(admin, definition, "CALC-OK-1"))
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]


def test_calc_action_accepts_numeric_text_and_rejects_expression_injection(admin: TestClient) -> None:
    """set 赋值的数字文本可参与计算；把运算符藏进变量值（如 9**9**9）必须按非数值失败。"""
    good = v1_script([
        {"type": "set", "variable": "a", "value": "0.012"},
        {"type": "set", "variable": "b", "value": "0.004"},
        {"type": "set", "variable": "code", "value": "007"},
        {"type": "calc", "variable": "diff", "expression": "abs(${a} - ${b})"},
        {"type": "assert", "actual": "${diff}", "operator": "between", "expected": [0.007, 0.009]},
        {"type": "calc", "variable": "from_zero_padded", "expression": "abs(${code} - 5)"},
        {"type": "assert", "actual": "${from_zero_padded}", "operator": "between", "expected": [1.9, 2.1]},
    ])
    run = wait_run_finished(admin, start_run(admin, good, "CALC-TEXT-1"))
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]

    bad = v1_script([
        {"type": "set", "variable": "x", "value": "9**9**9"},
        {"type": "calc", "variable": "out", "expression": "abs(${x} - 1)"},
    ])
    started = time.monotonic()
    run = wait_run_finished(admin, start_run(admin, bad, "CALC-INJECT-1"))
    assert time.monotonic() - started < 5
    assert run["status"] == "FAIL"
    assert "不是数值" in run["items"][0]["message"]


def test_calc_action_reports_undefined_variable(admin: TestClient) -> None:
    definition = v1_script([
        {"type": "calc", "variable": "diff", "expression": "abs(${missing} - 1)"},
    ])
    run = wait_run_finished(admin, start_run(admin, definition, "CALC-BAD-1"))
    assert run["status"] == "FAIL"
    assert "未定义的变量" in run["items"][0]["message"]


def test_optional_input_skips_when_variable_already_set(admin: TestClient) -> None:
    definition = v1_script([
        {"type": "extract", "source": "${sn}", "pattern": r"(\d{1,5})\s*$", "variable": "wp_code", "default": ""},
        {"type": "input", "variable": "wp_code", "message": "SN 非数字结尾，请手动输入探针地址",
         "min": 1, "max": 99999, "optional_if_set": True},
        {"type": "assert", "actual": "${wp_code}", "operator": "equals", "expected": 67890},
    ])
    run = wait_run_finished(admin, start_run(admin, definition, "SN-1234567890"))
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]
    assert any("已有值，跳过弹窗" in entry["label"] for entry in run["items"][0]["prints"])


def test_optional_input_prompts_when_variable_missing(admin: TestClient) -> None:
    definition = v1_script([
        {"type": "extract", "source": "${sn}", "pattern": r"(\d{1,5})\s*$", "variable": "wp_code", "default": ""},
        {"type": "input", "variable": "wp_code", "message": "SN 非数字结尾，请手动输入探针地址",
         "min": 1, "max": 99999, "optional_if_set": True},
        {"type": "assert", "actual": "${wp_code}", "operator": "equals", "expected": 12345},
    ])
    run_id = start_run(admin, definition, "DEBUG-ABC")
    deadline = time.monotonic() + 5
    popup = None
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["interactions"]:
            popup = run["interactions"][0]
            break
        time.sleep(0.05)
    assert popup is not None and popup["kind"] == "input"
    response = admin.post(
        f"/api/test-runs/{run_id}/interaction",
        json={"interaction_id": popup["id"], "action": "input", "value": 12345},
    )
    assert response.status_code == 200, response.text
    run = wait_run_finished(admin, run_id)
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]
