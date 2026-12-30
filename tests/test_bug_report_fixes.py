"""审阅报告（docs/BUG_REPORT_2026-12-05.md）修复项的回归测试：H4 / M1 / M2 / M4 / M7 / L9。"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.mes import MESUploader
from testsystem.protocols import create_protocol


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离数据库与数据目录，返回数据库实例（登录用 TestClient 直连应用）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "bugfix.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def admin() -> TestClient:
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    return client


def simple_script(name: str, actions: list[dict], product_model: str = "REVIEW-100") -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "product_model": product_model,
        "variables": {},
        "steps": [
            {
                "id": "step1",
                "name": "判定步骤",
                "protocol": "simulator",
                "timeout_ms": 10000,
                "retries": 0,
                "on_fail": "stop",
                "actions": actions,
            }
        ],
    }


def run_to_completion(client: TestClient, definition: dict, sn: str) -> dict:
    script_id = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_fixes"}, json={"definition": definition}).json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id}).json()["can_start"]
    run = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id}).json()
    for _ in range(400):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError("运行未结束")


def wait_debug_pause(client: TestClient, run_id: str) -> None:
    for _ in range(200):
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING" or (run["debug"] or {}).get("paused"):
            return
        time.sleep(0.05)
    raise AssertionError("调试运行未暂停")


def wait_finished(client: TestClient, run_id: str) -> None:
    for _ in range(200):
        if client.get(f"/api/test-runs/{run_id}").json()["status"] != "RUNNING":
            return
        time.sleep(0.05)
    raise AssertionError("运行未结束")


def test_scan_never_rewrites_first_product_binding(env: Database) -> None:
    """H4：SN 与产品的绑定只写一次——被拒的扫码、另一个产品的流程、调试运行都不改写它。"""
    client = admin()
    script_a = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_fixes"}, json={"definition": simple_script("A 流程", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ], "MODEL-A")}).json()["id"]
    script_b = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_fixes"}, json={"definition": simple_script("B 流程", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ], "MODEL-B")}).json()["id"]
    sn = "SN-BIND-0001"

    assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_a}).json()["can_start"]
    assert run_to_completion(client, simple_script("A 流程", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ], "MODEL-A"), sn)["status"] == "PASS"

    binding = env.one("SELECT product_model, last_tested_at FROM products WHERE sn = ?", (sn,))
    assert binding["product_model"] == "MODEL-A"
    assert binding["last_tested_at"] is not None
    before = binding["last_tested_at"]

    # 用 B 产品的流程扫同一台 SN：拒绝，绑定仍是 MODEL-A
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_b}).json()
    assert scan["can_start"] is False
    assert "MODEL-A" in scan["message"] and "MODEL-B" in scan["message"]
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_b})
    assert started.status_code == 409
    # 已合格在前、绑定冲突在后都算正确拦截，但提示必须是这两个原因之一
    assert "MODEL-A" in started.json()["detail"] or "禁止重复测试" in started.json()["detail"]
    debug_started = client.post("/api/test-runs", json={
        "sn": sn, "script_id": script_b, "debug": {"breakpoints": []},
    })
    assert debug_started.status_code == 409
    assert env.one("SELECT product_model FROM products WHERE sn = ?", (sn,))["product_model"] == "MODEL-A"

    # 调试运行（与绑定一致的产品）结束后不改写最近测试时间
    debug_run = client.post("/api/test-runs", json={
        "sn": sn, "script_id": script_a, "debug": {"breakpoints": []},
    }).json()
    wait_debug_pause(client, debug_run["id"])
    client.post(f"/api/test-runs/{debug_run['id']}/debug", json={"command": "stop"})
    wait_finished(client, debug_run["id"])
    assert env.one("SELECT last_tested_at FROM products WHERE sn = ?", (sn,))["last_tested_at"] == before


def test_production_runs_require_production_feature(env: Database) -> None:
    """M1：只有“流程编排”权限的账号不能开正式测试（调试仍按流程编排权限放行）。"""
    client = admin()
    created = client.post("/api/auth/users", json={
        "username": "flowonly", "display_name": "仅流程编排", "role": "engineer",
        "password": "Passw0rd!x", "features": ["scripts"],
    })
    assert created.status_code == 201, created.text
    script_id = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_fixes"}, json={"definition": simple_script("权限流程", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ])}).json()["id"]

    engineer = TestClient(app_module.app)
    assert engineer.post("/api/auth/login", json={"username": "flowonly", "password": "Passw0rd!x"}).status_code == 200
    assert engineer.post("/api/test-runs/scan", json={"sn": "SN-FLOWONLY-1", "script_id": script_id}).status_code == 403
    assert engineer.post("/api/test-runs", json={"sn": "SN-FLOWONLY-1", "script_id": script_id}).status_code == 403
    # 调试仍然允许：暂停后立即中止，把工位还回来
    debug_run = engineer.post("/api/test-runs", json={
        "sn": "SN-FLOWONLY-2", "script_id": script_id, "debug": {"breakpoints": []},
    })
    assert debug_run.status_code == 201, debug_run.text
    wait_debug_pause(engineer, debug_run.json()["id"])
    engineer.post(f"/api/test-runs/{debug_run.json()['id']}/debug", json={"command": "stop"})
    wait_finished(engineer, debug_run.json()["id"])


def test_auto_upload_does_not_block_next_run(env: Database, monkeypatch) -> None:
    """M2：MES 自动上传在独立线程执行——上传慢时下一台照常执行，不再卡在 PENDING。"""
    client = admin()
    settings = client.get("/api/settings").json()
    assert client.put("/api/settings", json={
        "station_id": settings["station_id"], "operator": settings["operator"],
        "sn_pattern": settings["sn_pattern"], "auto_upload": True, "max_retests": 3,
    }).status_code == 200
    uploaded: list[str] = []

    def slow_send(self, payload, report, config):  # noqa: ANN001, ANN202
        time.sleep(1.0)
        uploaded.append(report["report_no"])
        return "OK"

    monkeypatch.setattr(MESUploader, "_send", slow_send)
    definition = simple_script("上传节拍", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ])
    script_id = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_fixes"}, json={"definition": definition}).json()["id"]
    assert run_to_completion(client, definition, "SN-UPLOAD-0001")["status"] == "PASS"

    # 第二台先扫码再开始：开始接口要求 SN 已登记
    assert client.post("/api/test-runs/scan", json={"sn": "SN-UPLOAD-0002", "script_id": script_id}).json()["can_start"]
    started = time.monotonic()
    second = client.post("/api/test-runs", json={"sn": "SN-UPLOAD-0002", "script_id": script_id}).json()
    progressed_at = None
    for _ in range(60):
        run = client.get(f"/api/test-runs/{second['id']}").json()
        if any(item["status"] in {"RUNNING", "PASS", "FAIL"} for item in run["items"]):
            progressed_at = time.monotonic() - started
            break
        time.sleep(0.05)
    assert progressed_at is not None and progressed_at < 0.9, (
        f"下一台在 MES 上传期间被卡住（{progressed_at:.2f}s 才开始执行）"
    )
    wait_finished(client, second["id"])
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and len(uploaded) < 2:
        time.sleep(0.05)
    assert len(uploaded) == 2


def test_receive_and_execute_respect_step_timeout(env: Database, monkeypatch) -> None:
    """M4：慢动作作为最后一步也要受测试项超时约束，不能以 PASS 超出时限。"""
    from testsystem.executor import StepFailure
    from testsystem.protocols import BaseProtocol as ProtocolBase

    class SlowProtocol(ProtocolBase):
        def receive(self, timeout_ms: int = 1000, size: int = 4096, options=None):  # noqa: ANN001, ANN202
            time.sleep(0.6)
            return "OK"

        def execute(self, operation: str, params: dict):  # noqa: ANN001, ANN202
            time.sleep(0.6)
            return "OK"

    monkeypatch.setattr(app_module.executor, "_protocol", lambda name, cache, context: SlowProtocol({}))
    step = {
        "id": "slow", "name": "慢动作", "protocol": "simulator", "timeout_ms": 100,
        "retries": 0, "on_fail": "stop",
    }
    for actions in (
        [{"type": "receive", "timeout_ms": 5000, "save_as": "reply"}],
        [{"type": "execute", "operation": "noop"}],
    ):
        step["actions"] = actions
        started = time.monotonic()
        with pytest.raises(StepFailure, match="超时限制"):
            app_module.executor._execute_actions(step, {}, {})
        assert time.monotonic() - started < 2


def test_assert_overflow_is_step_failure(env: Database, monkeypatch) -> None:
    """L9：超大数值断言按“断言数据无法比较”失败，不再以 OverflowError 中断整个运行。"""
    from testsystem.executor import StepFailure

    monkeypatch.setattr(app_module.executor, "_protocol", lambda name, cache, context: create_protocol("simulator", {}))
    step = {
        "id": "big", "name": "大数断言", "protocol": "simulator", "timeout_ms": 5000,
        "retries": 0, "on_fail": "stop",
        "actions": [{"type": "assert", "actual": "big", "operator": "gt", "expected": 1}],
    }
    with pytest.raises(StepFailure, match="断言数据无法比较"):
        app_module.executor._execute_actions(step, {"big": 10 ** 400}, {})


def test_zero_item_v2_run_explains_why(env: Database) -> None:
    """M7：条件为假、一个测试项都没执行时，运行失败原因写清“没有执行任何测试项”。"""
    client = admin()
    definition = {
        "schema_version": 2, "name": "零项流程", "product_model": "REVIEW-100", "variables": {},
        "steps": [{
            "type": "condition", "id": "cond", "name": "条件", "on_fail": "stop",
            "condition": {"actual": "A", "operator": "equals", "expected": "B"},
            "then": [{
                "type": "test", "id": "only_test", "name": "唯一测试项", "protocol": "simulator",
                "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
                "actions": [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}],
            }],
            "else": [],
        }],
        "subflows": {},
    }
    run = run_to_completion(client, definition, "SN-ZERO-0001")
    assert run["status"] == "FAIL" and run["items"] == []
    assert "没有执行任何测试项" in (run.get("error") or "")
