"""Carvera 手动控制、设备文件下拉数据源与流程单步调试（断点/单步/中止）测试。"""
from __future__ import annotations

import sys
import threading
import time
import types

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
    app_module._manual_session.update(protocol=None, config=None, connected_at=None)
    app_module._release_protocol(protocol)


def connect_simulator(admin: TestClient) -> None:
    """手动控制改为显式连接：测试里用内置仿真连上（不依赖硬件）。"""
    response = admin.post("/api/manual/carvera/connect", json={"transport": "simulator"})
    assert response.status_code == 200, response.text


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


def wait_item_settled(admin: TestClient, run: dict, index: int = 0, expect: str = "PASS") -> dict:
    """慢机上"已暂停"可能先于上一项的状态落库可见：等该测试项状态落定再返回。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and run["items"][index]["status"] != expect:
        time.sleep(0.05)
        run = admin.get(f"/api/test-runs/{run['id']}").json()
    return run


def wait_run_finished(admin: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试运行未在预期时间内结束：{run}")


# ---------- 手动控制与设备文件 ----------


def test_manual_control_requires_explicit_connect(admin: TestClient) -> None:
    """手动控制：必须先点「连接」才能下发指令；断开后指令被拒绝且串口释放。"""
    denied = admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}})
    assert denied.status_code == 409
    assert "未连接" in denied.json()["detail"]
    assert admin.get("/api/manual/carvera/connection").json() == {"connected": False}
    connect_simulator(admin)
    state = admin.get("/api/manual/carvera/connection").json()
    assert state["connected"] is True and state["transport"] == "simulator" and state["connected_at"]
    assert admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}}).json()["result"]["state"] == "Idle"
    # 断开：会话清空、指令再次被拒，页面能查到“未连接”
    disconnected = admin.post("/api/manual/carvera/disconnect")
    assert disconnected.status_code == 200 and disconnected.json()["connection"] == {"connected": False}
    assert admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}}).status_code == 409
    assert admin.post("/api/manual/carvera/disconnect").json()["message"] == "当前没有连接"


def test_manual_connect_response_reports_device_state(admin: TestClient) -> None:
    """连接接口的提示和 status 字段带真实设备状态（页面首屏直接用，不必再查一次）。"""
    response = admin.post("/api/manual/carvera/connect", json={"transport": "simulator"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert "当前状态：Idle" in data["message"]
    assert data["status"]["state"] == "Idle"
    assert data["connection"]["transport"] == "simulator"


def test_manual_connect_validates_parameters(admin: TestClient) -> None:
    """串口/WiFi 连接参数校验：缺串口、缺 IP、端口越界、未知连接方式都按 422 拒绝且不留下会话。"""
    bad = [
        {"transport": "serial"},
        {"transport": "serial", "port": "COM9", "baudrate": 0},
        {"transport": "tcp"},
        {"transport": "tcp", "host": "192.168.4.1", "tcp_port": 70000},
        {"transport": "bluetooth"},
    ]
    for payload in bad:
        assert admin.post("/api/manual/carvera/connect", json=payload).status_code == 422, payload
    assert admin.get("/api/manual/carvera/connection").json() == {"connected": False}


def test_manual_connect_reports_busy_port(admin: TestClient, monkeypatch) -> None:
    """串口被其他程序占用时连接失败：报错里带占用提示，且不留会话。"""
    class OccupiedSerial:
        def __init__(self, *args, **kwargs):
            raise OSError("could not open port 'COM5': PermissionError(13, '拒绝访问。', None, 5)")

    module = types.ModuleType("serial")
    module.Serial = OccupiedSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    response = admin.post("/api/manual/carvera/connect", json={"transport": "serial", "port": "COM5"})
    assert response.status_code == 422
    assert "连接失败" in response.json()["detail"] and "被其他程序占用" in response.json()["detail"]
    assert admin.get("/api/manual/carvera/connection").json() == {"connected": False}


def test_manual_connect_failure_releases_port(admin: TestClient, monkeypatch) -> None:
    """连不上的串口不能被留着占用：连接失败后会话仍是未连接（之前连着的会话也已被替换掉）。"""
    connect_simulator(admin)
    module = types.ModuleType("serial")
    monkeypatch.setitem(sys.modules, "serial", module)  # 缺 pyserial：打开串口必然失败，不依赖本机端口
    response = admin.post("/api/manual/carvera/connect", json={"transport": "serial", "port": "COM250"})
    assert response.status_code == 422 and "连接失败" in response.json()["detail"]
    assert admin.get("/api/manual/carvera/connection").json() == {"connected": False}


def test_manual_ports_and_discover(admin: TestClient, monkeypatch) -> None:
    """串口列表与 UDP 发现：端口按编号自然排序，发现结果原样返回给页面。"""
    listed = admin.get("/api/manual/carvera/ports")
    assert listed.status_code == 200
    assert {"driver_available", "ports"} <= set(listed.json())
    monkeypatch.setattr(app_module, "discover_carvera_devices", lambda timeout_ms: [
        {"name": "CARVERA_01001", "ip": "192.168.4.10", "port": 2222, "busy": False, "state": ""},
    ])
    found = admin.get("/api/manual/carvera/discover", params={"timeout_ms": 500})
    assert found.status_code == 200 and found.json()["devices"][0]["ip"] == "192.168.4.10"


def test_manual_control_keeps_device_state(admin: TestClient) -> None:
    connect_simulator(admin)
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
    # 空路径：盘符（Windows）或根目录（POSIX）。根下有什么条目是系统相关（POSIX 根下可能混有普通文件），只断言非空
    roots = admin.get("/api/local-files").json()
    assert roots["entries"]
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
    assert operator.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}}).status_code == 403
    assert operator.get("/api/protocols/carvera/files").status_code == 403
    assert operator.post("/api/manual/carvera/disconnect").status_code == 403
    assert operator.get("/api/manual/carvera/comm-log").status_code == 403
    # 连接管理接口同样仅管理员可用：操作员不能建连/断开，也看不到串口列表与局域网设备
    assert operator.post("/api/manual/carvera/connect", json={"transport": "simulator"}).status_code == 403
    assert operator.get("/api/manual/carvera/connection").status_code == 403
    assert operator.get("/api/manual/carvera/ports").status_code == 403
    assert operator.get("/api/manual/carvera/discover").status_code == 403


def test_comm_log_records_frames_and_clears(admin: TestClient) -> None:
    """通讯调试日志：执行指令后记录 TX/RX/EVT，含帧 hex；DELETE 清空。"""
    admin.delete("/api/manual/carvera/comm-log")
    connect_simulator(admin)
    admin.post("/api/manual/carvera/execute", json={"operation": "version", "params": {}})
    data = admin.get("/api/manual/carvera/comm-log").json()
    assert data["total"] > 0
    directions = {entry["direction"] for entry in data["entries"]}
    assert {"TX", "RX", "EVT"} <= directions
    tx = next(entry for entry in data["entries"] if entry["direction"] == "TX")
    assert tx["detail"].startswith("86 68")  # 帧头 hex，便于核对字节序与 CRC
    # 连接时的状态查询应答（0x81）也记在日志里，这里找 version 指令的信息应答（0x90）
    rx = next(entry for entry in data["entries"] if entry["direction"] == "RX" and "0x90" in entry["summary"])
    assert "version" in rx["summary"]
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
    run = wait_item_settled(admin, run)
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


def test_debug_command_during_handoff_is_not_lost(admin: TestClient, monkeypatch) -> None:
    """命令交接进行中不受理新命令。

    执行线程取命令、清事件、解除暂停三步在同一把锁里做完。以前这三步不加锁：一条命令在“读完旧命令、
    还没清事件”的空隙里被受理，它置起的事件随即被清掉——接口返回“已受理”，运行却永远停在下一个测试项，
    而执行器只有一个工作线程，后面的测试都跟着排队。这里用“清事件很慢”的事件对象把这个空隙放大到必然出现。
    """
    class SlowClearEvent(threading.Event):
        def clear(self) -> None:
            time.sleep(0.15)  # 执行线程取完命令后卡在清事件上
            super().clear()

    executor = app_module.executor
    session_class = sys.modules[type(executor).__module__]._DebugSession
    original_init = session_class.__init__

    def slow_init(self, breakpoints):
        original_init(self, breakpoints)
        self.event = SlowClearEvent()

    monkeypatch.setattr(session_class, "__init__", slow_init)
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-HANDOFF-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "step1"
    assert executor.debug_command(run["id"], "step") is True
    time.sleep(0.05)  # 此刻执行线程已经取走 step，正卡在清事件上
    assert executor.debug_command(run["id"], "continue") is False, "交接期间受理的命令会被清事件弄丢"
    run = wait_debug_pause(admin, run["id"])
    run = wait_item_settled(admin, run)
    assert run["debug"]["paused_at"] == "step2" and run["items"][0]["status"] == "PASS"
    assert executor.debug_command(run["id"], "continue") is True
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS" and all(item["status"] == "PASS" for item in run["items"])


def test_debug_command_does_not_overwrite_pending_command(admin: TestClient) -> None:
    """上一条命令还没被执行线程取走时，不接受新命令。

    会话里只放得下一条命令：这时受理新命令等于让它把先到的覆盖掉，接口说“已受理”的那条不会被执行
    （暂停后连点“单步”“继续”就会出现）。直接在会话上构造“暂停中且已有待执行命令”的状态，不依赖线程时序。
    """
    executor = app_module.executor
    session = sys.modules[type(executor).__module__]._DebugSession([])
    executor.debug_sessions["run_pending"] = session
    try:
        session.paused_at = "step1"
        assert executor.debug_command("run_pending", "step") is True
        assert executor.debug_command("run_pending", "continue") is False, "上一条还没被取走，新命令不能覆盖它"
        # 执行线程取走命令、执行完这个测试项、停在下一个检查点之后，下一条命令才被受理
        with executor._debug_lock:
            session.paused_at = None
            session.command = None
            session.event.clear()
        session.paused_at = "step2"
        assert executor.debug_command("run_pending", "continue") is True
    finally:
        executor.debug_sessions.pop("run_pending", None)


def test_paused_debug_session_occupies_station_and_can_be_found(admin: TestClient) -> None:
    """调试暂停期间占着工位：扫码和开始测试都说清楚是谁占的，并且能找回这个调试会话。

    调试暂停多久由调试的人决定，页面刷新后调试窗口里的运行 ID 就没了。以前扫码预检把它当成“活动运行”
    交给执行台恢复（执行台显示的是别人的调试），开始测试只说“当前工位有测试正在执行”，除了重启服务没法解除。
    """
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-LOCK-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])

    # 扫码预检：不能开始，原因里带上是谁占的；不把这个调试运行当成活动运行（执行台不恢复调试运行）
    scan = admin.post("/api/test-runs/scan", json={"sn": "DBG-LOCK-2", "script_id": script_id}).json()
    assert scan["can_start"] is False and scan["active_run_id"] is None
    assert "单步调试" in scan["message"] and "DBG-LOCK-1" in scan["message"]
    started = admin.post("/api/test-runs", json={"sn": "DBG-LOCK-2", "script_id": script_id})
    assert started.status_code == 409
    assert "单步调试" in started.json()["detail"] and "DBG-LOCK-1" in started.json()["detail"]

    # 找回：管理员能查到；只有生产测试权限的操作工查不到
    found = admin.get("/api/test-runs/debug-active")
    assert found.status_code == 200
    assert found.json()["id"] == run["id"] and found.json()["debug"]["paused"] is True
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.get("/api/test-runs/debug-active").status_code == 403

    # 中止后工位释放：查不到调试会话，同一工位可以开始正式测试
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run["id"])
    assert admin.get("/api/test-runs/debug-active").json() is None
    scan = admin.post("/api/test-runs/scan", json={"sn": "DBG-LOCK-2", "script_id": script_id}).json()
    assert scan["can_start"] is True, scan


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
