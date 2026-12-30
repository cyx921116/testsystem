"""审阅修复的回归与对抗性探针：浮点断言容差、通道管理竞态守卫、异常数据与并发上通道。

覆盖：
- equals / not_equals 在两侧都是数值时按近似相等（容差）比较——设备应答与文本提数带的
  二进制尾数误差（0.1+0.2 与 0.3、文本 "12.300000001"）不再把正常读数误判成不等；
  文本与数值仍严格区分，字符串断言不受影响；
- 通道的通讯项映射 / 流程选择 / 清空 / 移除，在“校验通过 → 写入”之间被并发启动
  （扫码上通道等）插队时，状态守卫让写入清不动并收 409，不给运行中的通道改数据；
- 老化参数与停止条件的越界 / 异常数据（NaN、无穷、超上限）在保存时拦下，不进库；
- 同一个 SN 两把扫码枪并发上通道：锁内串行选通道，一个成功、另一个 409。
"""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.executor import _assert
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS


@pytest.fixture()
def api(tmp_path, monkeypatch):
    database = Database(tmp_path / "audit-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    app_module.aging_manager.shutdown()


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


# ---------- 浮点断言容差 ----------


def test_equals_tolerates_float_precision_noise() -> None:
    """equals/not_equals 对两个数值按近似相等比较：尾数误差不再误判；文本与数值仍严格区分。"""
    # 经典的二进制尾数误差
    assert _assert(0.1 + 0.2, "equals", 0.3) is True
    assert _assert(0.1 + 0.2, "not_equals", 0.3) is False
    # 设备文本提数带出来的尾数（"12.300000001" → float）
    assert _assert(12.300000001, "equals", 12.3) is True
    assert _assert(12.300000001, "not_equals", 12.3) is False
    # 差得远的仍然不等
    assert _assert(12.4, "equals", 12.3) is False
    assert _assert(12.4, "not_equals", 12.3) is True
    # int / float 混用（同一数学值）算相等；相对容差：1e12 量级下 100 的偏差在 1e-9 相对容差内
    assert _assert(12, "equals", 12.0) is True
    assert _assert(1e12 + 100, "equals", 1e12) is True
    assert _assert(1e12 + 100_000, "equals", 1e12) is False
    # 布尔维持 Python 原生语义（True == 1，改动前后一致），不进容差分支
    assert _assert(True, "equals", 1) is True
    # NaN 不等于任何值，包括它自己
    assert _assert(float("nan"), "equals", float("nan")) is False
    # 文本与数值严格区分；字符串断言行为不变
    assert _assert("12.3", "equals", 12.3) is False
    assert _assert("12.3", "equals", "12.3") is True
    assert _assert("PASS", "equals", "PASS") is True


def test_float_tolerance_in_real_test_run(api: TestClient) -> None:
    """端到端：设备回 12.300000001，equals 12.3 的正式测试判通过并出 PASS 报告。"""
    definition = {
        "schema_version": 1, "name": "浮点容差流程", "product_model": "AUDIT-100", "variables": {},
        "steps": [{
            "id": "volt", "name": "电压检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
                {"type": "assert", "actual": "${voltage}", "operator": "equals", "expected": 12.3},
                {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [12.29, 12.31]},
            ],
        }],
    }
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_audit_fixes"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    config = {**DEFAULT_PROTOCOL_CONFIGS["simulator"], "latency_ms": 0, "responses": {"AT+VOLTAGE?": 12.300000001}}
    assert api.put("/api/protocols/simulator", json={"config": config}).status_code == 200

    scan = api.post("/api/test-runs/scan", json={"sn": "SN-AUDIT-0001", "script_id": created.json()["id"]})
    assert scan.status_code == 200 and scan.json()["can_start"] is True, scan.text
    started = api.post("/api/test-runs", json={"sn": "SN-AUDIT-0001", "script_id": created.json()["id"]})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    for _ in range(200):
        run = api.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "PASS", run
    item = run["items"][0]
    assert item["status"] == "PASS" and "12.3" in f"{item['actual']}"


# ---------- 通道管理的竞态守卫 ----------


def make_aging_job(api: TestClient, name: str = "守卫任务") -> str:
    definition = {
        "schema_version": 1, "name": "守卫流程", "product_model": "AUDIT-100", "variables": {},
        "steps": [{
            "id": "noop", "name": "空检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [{"type": "set", "variable": "ok", "value": 1}],
        }],
    }
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_audit_fixes"}, json={"definition": definition})
    payload = {"name": name, "script_id": created.json()["id"], "channels": 2,
               "config": {"scan_mode": False, "interval_s": 1, "max_cycles": 1}}
    job = api.post("/api/aging/jobs", json=payload)
    assert job.status_code == 201, job.text
    return job.json()["id"]


def test_channel_writes_are_guarded_against_concurrent_start(api: TestClient) -> None:
    """把通道标成 RUNNING 后再调“改通讯项 / 换流程 / 清空 / 移除”：守卫兜底 409，数据不被改动。

    接口层本来就先校验 409；这里模拟的是校验通过之后、写入之前通道被并发启动的窗口
    （扫码上通道在锁内启动，管理接口在锁外校验）——写入语句带状态条件，清不动就要报出来。
    """
    job_id = make_aging_job(api)
    with app_module.database.transaction() as connection:
        connection.execute(
            "UPDATE aging_channels SET status = 'RUNNING' WHERE job_id = ? AND channel_no = 1", (job_id,)
        )
    assert api.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {}}).status_code == 409
    assert api.put(f"/api/aging/jobs/{job_id}/channels/1/script", json={"script_id": None}).status_code == 409
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/reset").status_code == 409
    assert api.delete(f"/api/aging/jobs/{job_id}/channels/1").status_code == 409
    # 数据没被改：状态还是 RUNNING，通讯项映射还在
    row = app_module.database.one(
        "SELECT status, comm_json FROM aging_channels WHERE job_id = ? AND channel_no = 1", (job_id,)
    )
    assert row["status"] == "RUNNING" and row["comm_json"] == "{}"


def test_remove_channel_guard_still_allows_normal_removal(api: TestClient) -> None:
    """守卫不误伤：未启动的通道照常删除（rowcount 正常路径）。"""
    job_id = make_aging_job(api)
    job = api.delete(f"/api/aging/jobs/{job_id}/channels/2")
    assert job.status_code == 200, job.text
    assert [item["channel_no"] for item in job.json()["channels"]] == [1]


# ---------- 异常数据：越界值在保存时拦下 ----------


def test_aging_config_rejects_nan_and_infinity(api: TestClient) -> None:
    """NaN / 无穷顺着 JSON 原文溜进来（python json 允许这两个字面量）时保存必须 422。"""
    definition = {
        "schema_version": 1, "name": "异常数据流程", "product_model": "AUDIT-100", "variables": {},
        "steps": [{
            "id": "noop", "name": "空检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [{"type": "set", "variable": "ok", "value": 1}],
        }],
    }
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_audit_fixes"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    cases = [
        {"name": "nan间隔", "script_id": script_id, "config": {"interval_s": float("nan")}},
        {"name": "inf时长", "script_id": script_id, "config": {"duration_minutes": float("inf")}},
        {"name": "nan阈值", "script_id": script_id, "config": {"stop_conditions": {"mode": "any", "rules": [
            {"variable": "voltage", "operator": "lte", "value": float("nan")}]}}},
        {"name": "inf阈值", "script_id": script_id, "config": {"stop_conditions": {"mode": "any", "rules": [
            {"variable": "voltage", "operator": "gte", "value": float("-inf")}]}}},
        {"name": "nan循环间隔", "script_id": script_id, "config": {"interval_s": float("inf")}},
    ]
    for payload in cases:
        body = json.dumps(payload).encode()
        response = api.post("/api/aging/jobs", content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 422, (payload, response.text)
        assert response.json()["detail"], (payload, response.text)
    assert api.get("/api/aging/jobs").json() == []


def test_job_config_survives_boundary_values(api: TestClient) -> None:
    """合法边界值存得下：阈值为负数、超大数、0；cycle 上限等原样保留。"""
    definition = {
        "schema_version": 1, "name": "边界流程", "product_model": "AUDIT-100", "variables": {},
        "steps": [{
            "id": "noop", "name": "空检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [{"type": "set", "variable": "ok", "value": 1}],
        }],
    }
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_audit_fixes"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    config = {
        "interval_s": 3600, "duration_minutes": 525600, "max_cycles": 100_000_000,
        "stop_conditions": {"mode": "all", "cycles": 10000, "rules": [
            {"variable": "voltage", "operator": "gte", "value": -12.5},
            {"variable": "resp.current", "operator": "lte", "value": 1e9},
        ]},
    }
    job = api.post("/api/aging/jobs", json={"name": "边界任务", "script_id": script_id, "config": config})
    assert job.status_code == 201, job.text
    stop = job.json()["config"]["stop_conditions"]
    assert stop["cycles"] == 10000 and len(stop["rules"]) == 2
    assert stop["rules"][0]["value"] == -12.5 and stop["rules"][1]["value"] == 1e9
    assert job.json()["config"]["max_cycles"] == 100_000_000


# ---------- 业务流程冲突：同一 SN 并发扫码 ----------


def test_concurrent_scan_same_sn_starts_exactly_one_channel(api: TestClient) -> None:
    """两把扫码枪同时扫同一个 SN：锁内串行判定，恰好一个上通道，另一个收到明确的 409。"""
    definition = {
        "schema_version": 1, "name": "扫码流程", "product_model": "AUDIT-100", "variables": {},
        "steps": [{
            "id": "noop", "name": "空检查", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [{"type": "sleep", "duration_ms": 800}],
        }],
    }
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_audit_fixes"}, json={"definition": definition})
    job = api.post("/api/aging/jobs", json={
        "name": "并发扫码", "script_id": created.json()["id"], "channels": 2,
        "config": {"scan_mode": True, "interval_s": 1, "max_cycles": 0},
    })
    assert job.status_code == 201, job.text
    job_id = job.json()["id"]

    results: list[tuple[int, str]] = []
    barrier = threading.Barrier(2)

    def scan() -> None:
        client = TestClient(app_module.app)
        login(client, "admin", "admin123")
        barrier.wait()
        try:
            response = client.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AUDIT-0100"})
            results.append((response.status_code, response.text))
        except Exception as exc:  # noqa: BLE001 - 并发请求本身的异常也算失败
            results.append((0, str(exc)))

    threads = [threading.Thread(target=scan) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    codes = sorted(code for code, _text in results)
    assert codes == [200, 409], results
    ok = json.loads(next(text for code, text in results if code == 200))
    refused = json.loads(next(text for code, text in results if code == 409))
    assert [item["channel_no"] for item in ok["channels"]] == [1, 2] and ok["channels"][0]["sn"] == "SN-AUDIT-0100"
    assert "正在通道" in refused["detail"], refused
    # 只有第一个空闲通道被占用，且跑着这个 SN
    row = app_module.database.one(
        "SELECT channel_no, sn, status FROM aging_channels WHERE sn = 'SN-AUDIT-0100'", ()
    )
    assert row is not None and row["channel_no"] == 1
    app_module.aging_manager.stop_all(job_id)


def test_sql_error_paths_do_not_leak_schema(api: TestClient) -> None:
    """异常输入打不出内部细节：越界 id / 不存在的对象返回 404 文案，不带堆栈或表名。"""
    for path in (
        "/api/aging/jobs/不存在/cycles/1",
        "/api/aging/jobs/99999999",
        "/api/reports/99999999",
    ):
        response = api.get(path)
        assert response.status_code == 404, (path, response.text)
        text = response.text
        assert "SELECT" not in text and "Traceback" not in text and "sqlite" not in text.lower()
