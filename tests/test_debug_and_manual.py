"""Carvera 手动控制、设备文件下拉数据源与流程单步调试（断点/单步/中止）测试。"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "debug-manual-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    _reset_manual_session()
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
    _reset_manual_session()


def _reset_manual_session() -> None:
    protocol = app_module._manual_session["protocol"]
    app_module._manual_session["key"] = None
    app_module._manual_session["protocol"] = None
    if protocol is not None:
        try:
            protocol.close()
        except Exception:
            pass


def step_script() -> dict:
    """三个纯 set/assert 测试项的 v1 流程：不触碰硬件，调试行为确定。"""
    def step(step_id: str, name: str) -> dict:
        return {
            "id": step_id,
            "name": name,
            "protocol": "simulator",
            "timeout_ms": 5000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "set", "variable": f"var_{step_id}", "value": "1"},
                {"type": "assert", "actual": f"${{var_{step_id}}}", "operator": "equals", "expected": "1"},
            ],
        }

    return {
        "schema_version": 1,
        "name": "调试演示流程",
        "product_model": "DBG-100",
        "variables": {},
        "steps": [step("step1", "第一步"), step("step2", "第二步"), step("step3", "第三步")],
    }


def create_script(admin: TestClient, definition: dict) -> int:
    created = admin.post("/api/scripts", json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def wait_debug_pause(admin: TestClient, run_id: str) -> dict:
    """轮询直到调试运行进入暂停（超时 5 秒）。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING" or (run["debug"] or {}).get("paused"):
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试运行未在预期时间内暂停：{run}")


def wait_run_finished(admin: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试运行未在预期时间内结束：{run}")


# ---------- 手动控制与设备文件 ----------


def test_manual_control_keeps_device_state(admin: TestClient) -> None:
    execute = lambda operation, params=None: admin.post(  # noqa: E731
        "/api/manual/carvera/execute", json={"operation": operation, "params": params or {}}
    )
    assert execute("status").json()["result"]["state"] == "Idle"
    assert execute("jog", {"axis": "X", "distance": 3}).status_code == 200
    # 常驻连接：上一条 jog 的状态在下次查询中保持
    status = execute("status").json()["result"]
    assert status["mpos"][0] == 2.0  # 初始 -1.0 + 3
    assert execute("change_tool", {"tool": 4}).status_code == 200
    assert execute("status").json()["result"]["tool"]["number"] == 4
    bad = execute("fly")
    assert bad.status_code == 422
    assert "不支持的 Carvera 操作" in bad.json()["detail"]
    disconnected = admin.post("/api/manual/carvera/disconnect")
    assert disconnected.status_code == 200


def test_carvera_device_files_endpoint(admin: TestClient) -> None:
    files = admin.get("/api/protocols/carvera/files")
    assert files.status_code == 200, files.text
    assert files.json()["path"] == "/sd/gcodes"
    entries = {entry["path"]: entry for entry in files.json()["entries"]}
    assert "/sd/gcodes/demo.nc" in entries
    assert entries["/sd/gcodes/demo.nc"]["directory"] is False
    missing = admin.get("/api/protocols/carvera/files", params={"path": "/sd/nowhere"})
    assert missing.status_code == 422
    outside = admin.get("/api/protocols/carvera/files", params={"path": "/etc"})
    assert outside.status_code == 422


def test_local_files_browse(admin: TestClient, tmp_path) -> None:
    """工作站文件浏览：目录列表（目录在前）、上级导航与异常路径。"""
    (tmp_path / "subdir").mkdir()
    (tmp_path / "demo.nc").write_bytes(b"G21\n")
    listed = admin.get("/api/local-files", params={"path": str(tmp_path)})
    assert listed.status_code == 200, listed.text
    data = listed.json()
    assert data["path"] == str(tmp_path)
    assert data["parent"]
    entries = data["entries"]
    assert entries[0]["directory"] is True and entries[0]["name"] == "subdir"
    file_entry = next(entry for entry in entries if entry["name"] == "demo.nc")
    assert file_entry["directory"] is False and file_entry["size"] == 4
    # 上级目录导航
    parent = admin.get("/api/local-files", params={"path": data["parent"]})
    assert parent.status_code == 200
    # 空路径：盘符（Windows）或根目录（POSIX）
    roots = admin.get("/api/local-files").json()
    assert roots["entries"] and all(entry["directory"] for entry in roots["entries"])
    # 不存在的目录 422
    assert admin.get("/api/local-files", params={"path": str(tmp_path / "ghost")}).status_code == 422
    # 文件路径不是目录同样 422
    assert admin.get("/api/local-files", params={"path": str(tmp_path / "demo.nc")}).status_code == 422


def test_local_files_requires_admin(admin: TestClient) -> None:
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.get("/api/local-files").status_code == 403


def test_manual_endpoints_require_admin(admin: TestClient) -> None:
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    denied = operator.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}})
    assert denied.status_code == 403
    assert operator.get("/api/protocols/carvera/files").status_code == 403
    assert operator.post("/api/manual/carvera/disconnect").status_code == 403
    assert operator.get("/api/manual/carvera/comm-log").status_code == 403


def test_comm_log_records_frames_and_clears(admin: TestClient) -> None:
    """通讯调试日志：执行指令后记录 TX/RX/EVT，含帧 hex；DELETE 清空。"""
    admin.delete("/api/manual/carvera/comm-log")
    admin.post("/api/manual/carvera/execute", json={"operation": "version", "params": {}})
    data = admin.get("/api/manual/carvera/comm-log").json()
    assert data["total"] > 0
    directions = {entry["direction"] for entry in data["entries"]}
    assert {"TX", "RX", "EVT"} <= directions
    tx = next(entry for entry in data["entries"] if entry["direction"] == "TX")
    assert tx["detail"].startswith("86 68")  # 帧头 hex，便于核对字节序与 CRC
    rx = next(entry for entry in data["entries"] if entry["direction"] == "RX")
    assert "0x90" in rx["summary"] and "version" in rx["summary"]
    cleared = admin.delete("/api/manual/carvera/comm-log")
    assert cleared.status_code == 200
    assert admin.get("/api/manual/carvera/comm-log").json()["total"] == 0


# ---------- 单步调试（断点 / 单步 / 中止） ----------


def test_debug_run_step_and_breakpoint(admin: TestClient) -> None:
    script_id = create_script(admin, step_script())
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-STEP-1", "script_id": script_id, "debug": {"breakpoints": ["step2"]},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    assert run["debug_run"] is True
    # 起步即暂停在第一个测试项（单步模式），变量快照包含 SN
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused"] is True
    assert run["debug"]["paused_at"] == "step1"
    assert run["debug"]["variables"]["sn"] == "DBG-STEP-1"
    assert run["debug"]["breakpoints"] == ["step2"]
    # 暂停时逐项状态仍未执行
    assert all(item["status"] == "PENDING" for item in run["items"])
    # 单步：执行 step1 后停在断点 step2 前
    stepped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "step"})
    assert stepped.status_code == 200, stepped.text
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "step2"
    assert run["items"][0]["status"] == "PASS"
    assert "var_step1" in run["debug"]["variables"]
    # 继续：跳过剩余断点直接跑完
    continued = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"})
    assert continued.status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert all(item["status"] == "PASS" for item in run["items"])
    # 调试运行不生成报告
    assert run["report_id"] is None
    reports = admin.get("/api/reports", params={"sn": "DBG-STEP-1"}).json()
    assert reports["total"] == 0
    assert reports["items"] == []


def test_debug_run_does_not_consume_retest_attempts(admin: TestClient) -> None:
    failing = step_script()
    failing["steps"][0]["actions"][1]["expected"] = "2"  # 必失败
    script_id = create_script(admin, failing)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-FAIL-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    wait_debug_pause(admin, run["id"])
    admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"})
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["report_id"] is None
    # 失败调试运行不计复测次数，正式测试仍可开始
    scan = admin.post("/api/test-runs/scan", json={"sn": "DBG-FAIL-1", "script_id": script_id})
    assert scan.status_code == 200
    assert scan.json()["can_start"] is True
    assert scan.json()["attempt"] == 1


def test_debug_stop_aborts_run(admin: TestClient) -> None:
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-STOP-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused"] is True
    stopped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert stopped.status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert "调试已手动中止" in (run["error"] or "")
    assert run["report_id"] is None


def test_debug_command_rejected_when_not_paused(admin: TestClient) -> None:
    response = admin.post("/api/test-runs/run_missing/debug", json={"command": "step"})
    assert response.status_code == 409


def test_debug_follows_script_bound_station(admin: TestClient) -> None:
    """流程绑定工站与终端默认工站不同时：调试未指定工站自动跟随流程绑定工站，正式执行仍拦截。"""
    definition = step_script()
    definition["station_code"] = "AUD-01"
    script_id = create_script(admin, definition)
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-STATION-1", "script_id": script_id, "debug": {"breakpoints": []},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    assert run["station"] == "AUD-01"
    wait_debug_pause(admin, run["id"])
    admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    wait_run_finished(admin, run["id"])
    # 正式执行不带工站仍按终端默认工站校验并拦截
    blocked = admin.post("/api/test-runs", json={"sn": "DBG-STATION-2", "script_id": script_id})
    assert blocked.status_code == 409
    assert "AUD-01" in blocked.json()["detail"]


def test_debug_requires_admin_and_v1_script(admin: TestClient) -> None:
    script_id = create_script(admin, step_script())
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    denied = operator.post("/api/test-runs", json={
        "sn": "DBG-AUTH-1", "script_id": script_id, "debug": {"breakpoints": []},
    })
    assert denied.status_code == 403
    v2_script = {
        "schema_version": 2,
        "name": "控制流流程",
        "product_model": "DBG-100",
        "variables": {},
        "steps": [{
            "id": "t1", "type": "test", "name": "测试项", "protocol": "simulator",
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
            "actions": [{"type": "set", "variable": "a", "value": "1"}],
        }],
        "subflows": {},
    }
    v2_id = create_script(admin, v2_script)
    rejected = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-1", "script_id": v2_id, "debug": {"breakpoints": []},
    })
    assert rejected.status_code == 422
    assert "v1" in rejected.json()["detail"]
