"""Carvera 手动控制、设备文件下拉数据源与流程单步调试（断点/单步/中止）测试。"""
from __future__ import annotations

import hashlib
import sys
import threading
import time
import types
from collections import Counter
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CarveraDeviceSim
from testsystem.database import Database
from testsystem.manual_session import ManualCarveraSession
from testsystem.protocols import ProtocolError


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


def test_manual_polling_endpoint_controls_diagnose_polling(admin: TestClient) -> None:
    connect_simulator(admin)
    try:
        resp = admin.post("/api/manual/carvera/polling", json={"diagnose": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["diagnose_polling"] is False
        assert admin.get("/api/manual/carvera/state").json()["diagnose_polling"] is False
        # 关闭 diagnose 后台轮询后 ? 状态查询照常可用
        st = admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}})
        assert st.status_code == 200 and st.json()["result"]["state"] == "Idle"
        resp = admin.post("/api/manual/carvera/polling", json={"diagnose": True})
        assert resp.status_code == 200 and resp.json()["diagnose_polling"] is True
    finally:
        admin.post("/api/manual/carvera/disconnect")
    assert admin.post("/api/manual/carvera/polling", json={"diagnose": True}).status_code == 409


def test_monitor_motion_require_running_default_matches_ui_bool_default(admin: TestClient) -> None:
    connect_simulator(admin)
    proto = app_module._manual_protocol()
    assert proto is not None
    base = {
        "duration_ms": 1600, "sim_duration_ms": 1600, "start_timeout_ms": 1000,
        "poll_ms": 200, "sample_every_ms": 200, "stop_at_end": False, "exit_check_led": False,
    }
    # 不传 require_running 时按前端 boolDefault: true（开始后必须进入 Run）处理：Idle 下应判未进入 Run
    omitted = proto.execute("monitor_motion", dict(base))
    assert omitted["ok"] is False and "未进入 Run" in omitted["reason"]
    explicit_off = proto.execute("monitor_motion", {**base, "require_running": False})
    assert explicit_off["ok"] is True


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
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_debug_and_manual"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def v2_test_node(node_id: str, name: str, variable: str) -> dict:
    """v2 控制流里的测试节点（纯 set/assert，不依赖硬件）。"""
    return {
        "id": node_id,
        "type": "test",
        "name": name,
        "protocol": "simulator",
        "timeout_ms": 5000,
        "retries": 0,
        "on_fail": "stop",
        "actions": [
            {"type": "set", "variable": variable, "value": "1"},
            {"type": "assert", "actual": f"${{{variable}}}", "operator": "equals", "expected": "1"},
        ],
    }


def control_script() -> dict:
    """v2 控制流流程（纯 set/assert）：主流程 → 条件 TRUE 分支 → 计数循环 2 次，供调试测试用。"""
    return {
        "schema_version": 2,
        "name": "调试控制流流程",
        "product_model": "DBG-200",
        "variables": {},
        "steps": [
            v2_test_node("v2_step1", "第一步", "var_v2_a"),
            {
                "id": "v2_cond",
                "type": "condition",
                "name": "条件分支",
                "on_fail": "stop",
                "condition": {"actual": "${var_v2_a}", "operator": "equals", "expected": "1"},
                "then": [v2_test_node("v2_then", "分支内测试", "var_v2_b")],
                "else": [],
            },
            {
                "id": "v2_loop",
                "type": "loop",
                "name": "重复两次",
                "on_fail": "stop",
                "mode": "count",
                "count": 2,
                "max_iterations": 5,
                "break_on_fail": True,
                "steps": [v2_test_node("v2_loop_test", "循环内测试", "var_v2_c")],
            },
        ],
        "subflows": {},
    }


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
    """慢机上"已暂停"可能先于上一项的状态落库可见：等该测试项状态落定再返回。

    v2 的明细在执行时才登记：暂停状态先可见时，明细里可能连这一项都还没有
    （CI 慢 Windows 机实测 IndexError）——没到 index 同样继续轮询。
    """
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        items = run["items"]
        if len(items) > index and items[index]["status"] == expect:
            return run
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


def wait_debug_paused_at(admin: TestClient, run_id: str, paused_at: str) -> dict:
    """轮询直到调试暂停在指定节点（并行分支先后到达暂停点，不能用单次轮询判断）。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        debug = run.get("debug") or {}
        if run["status"] != "RUNNING" or (debug.get("paused") and debug.get("paused_at") == paused_at):
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试没有停在 {paused_at}：{run}")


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
    assert execute("jog", {"axis": "X", "distance": -3}).status_code == 200
    # 常驻连接：上一条 jog 的状态在下次查询中保持（软限位内自由移动）
    status = execute("status").json()["result"]
    assert status["mpos"][0] == -4.0  # 初始 -1.0 - 3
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
    root = admin.get("/api/protocols/carvera/files", params={"path": "/sd"})
    assert root.status_code == 200, root.text
    dir_entries = [entry for entry in root.json()["entries"] if entry["directory"]]
    assert dir_entries and all(entry["path"].endswith("/") for entry in dir_entries)
    missing = admin.get("/api/protocols/carvera/files", params={"path": "/sd/nowhere"})
    assert missing.status_code == 422
    outside = admin.get("/api/protocols/carvera/files", params={"path": "/etc"})
    assert outside.status_code == 422


def test_manual_file_manager_lists_connected_device(admin: TestClient) -> None:
    """手动页文件管理：未连接回 409（不像流程下拉那样临时建连）；连上后列当前目录，目录项带路径、大小与日期。"""
    denied = admin.get("/api/manual/carvera/files")
    assert denied.status_code == 409 and "未连接" in denied.json()["detail"]
    connect_simulator(admin)
    listed = admin.get("/api/manual/carvera/files")
    assert listed.status_code == 200, listed.text
    data = listed.json()
    assert data["path"] == "/sd/gcodes"
    demo = next(entry for entry in data["entries"] if entry["name"] == "demo.nc")
    assert demo["path"] == "/sd/gcodes/demo.nc" and demo["directory"] is False and demo["size"] > 0
    assert demo["date"] == "20260601120000"
    root = admin.get("/api/manual/carvera/files", params={"path": "/sd"}).json()["entries"]
    folders = [entry for entry in root if entry["directory"]]
    assert folders[0]["name"] == "gcodes/" and folders[0]["path"] == "/sd/gcodes/"
    # 路径规范化：末尾 / 与不带开头 / 的写法都接受；跳出 SD 卡、带 .. 与不存在的目录都 422
    assert admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes/"}).json()["path"] == "/sd/gcodes"
    assert admin.get("/api/manual/carvera/files", params={"path": "sd/gcodes"}).json()["path"] == "/sd/gcodes"
    for bad in ("/etc", "/sd/../etc", "/sd/nowhere"):
        assert admin.get("/api/manual/carvera/files", params={"path": bad}).status_code == 422, bad


def test_manual_file_manager_mkdir_and_upload(admin: TestClient, tmp_path) -> None:
    """新建文件夹后空目录也能列出来；上传的文件落到指定目录、大小与 MD5 一致，传完设备仍可下发指令。"""
    connect_simulator(admin)
    created = admin.post("/api/manual/carvera/execute", json={"operation": "mkdir", "params": {"path": "/sd/gcodes/jobs"}})
    assert created.status_code == 200, created.text
    folder = admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes"}).json()["entries"]
    assert any(entry["directory"] and entry["path"] == "/sd/gcodes/jobs/" for entry in folder)
    assert admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes/jobs"}).json()["entries"] == []

    payload = b"G21\nG90\nG0 X-10 Y-10\n"
    uploaded = admin.post("/api/manual/carvera/files/upload", params={"path": "/sd/gcodes/jobs", "name": "part-1.nc"}, content=payload)
    assert uploaded.status_code == 200, uploaded.text
    result = uploaded.json()
    assert result["ok"] is True and result["path"] == "/sd/gcodes/jobs/part-1.nc" and result["size"] == len(payload)
    assert result["result"]["md5"] == hashlib.md5(payload).hexdigest()
    entries = {entry["path"]: entry for entry in admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes/jobs"}).json()["entries"]}
    assert entries["/sd/gcodes/jobs/part-1.nc"]["size"] == len(payload)
    # 文件名带空格：传上去后列表里名称完整、大小与日期不错位
    spaced = b"G21\n"
    upload = admin.post("/api/manual/carvera/files/upload", params={"path": "/sd/gcodes/jobs", "name": "part 2.nc"}, content=spaced)
    assert upload.status_code == 200 and upload.json()["path"] == "/sd/gcodes/jobs/part 2.nc"
    listed = {entry["path"]: entry for entry in admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes/jobs"}).json()["entries"]}
    assert (listed["/sd/gcodes/jobs/part 2.nc"]["name"], listed["/sd/gcodes/jobs/part 2.nc"]["size"]) == ("part 2.nc", len(spaced))
    # 下载回来逐字节一致：上传内容没有在临时文件这一跳里走样
    local = admin.post("/api/manual/carvera/execute", json={
        "operation": "download_file",
        "params": {"path": "/sd/gcodes/jobs/part-1.nc", "local_path": str(tmp_path)},
    })
    assert local.status_code == 200, local.text
    assert (tmp_path / "part-1.nc").read_bytes() == payload
    status = admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}})
    assert status.status_code == 200 and status.json()["result"]["state"] == "Idle"


def test_manual_file_manager_upload_validation(admin: TestClient, monkeypatch) -> None:
    """上传校验：未连接 409；空文件、非法文件名、跳出 SD 卡 422；超过上限 413；操作员无手动控制权限 403。"""
    assert admin.post("/api/manual/carvera/files/upload", params={"name": "a.nc"}, content=b"G21\n").status_code == 409
    connect_simulator(admin)
    assert admin.post("/api/manual/carvera/files/upload", params={"name": "a.nc"}, content=b"").status_code == 422
    for bad_name in (".", "..", ".hidden", "a:b.nc", "a?.nc", "a|b.nc"):
        response = admin.post("/api/manual/carvera/files/upload", params={"name": bad_name}, content=b"G21\n")
        assert response.status_code == 422, bad_name
    assert admin.post("/api/manual/carvera/files/upload", params={"name": "a.nc", "path": "/etc"}, content=b"G21\n").status_code == 422
    original_limit = app_module.MAX_MANUAL_UPLOAD_BYTES
    monkeypatch.setattr(app_module, "MAX_MANUAL_UPLOAD_BYTES", 10)
    too_big = admin.post("/api/manual/carvera/files/upload", params={"name": "big.bin"}, content=b"x" * 64)
    assert too_big.status_code == 413, too_big.text
    monkeypatch.setattr(app_module, "MAX_MANUAL_UPLOAD_BYTES", original_limit)
    # 浏览器给的文件名带相对路径时只取最后一段
    trimmed = admin.post("/api/manual/carvera/files/upload", params={"name": "C:\\fakepath\\ok.nc", "path": "/sd"}, content=b"G21\n")
    assert trimmed.status_code == 200 and trimmed.json()["path"] == "/sd/ok.nc"
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.get("/api/manual/carvera/files").status_code == 403
    assert operator.post("/api/manual/carvera/files/upload", params={"name": "a.nc"}, content=b"G21\n").status_code == 403


def test_manual_file_manager_upload_waits_for_device_finalize(admin: TestClient, monkeypatch) -> None:
    """真机顺序：设备先回 0xB4，文件落盘（刷 FAT/目录项）后才推 upload success，大文件要几百毫秒。
    上传接口要等到落盘再返回，前端紧接着列目录就能看到文件——手动页上传后校验不再误报
    「目录里未找到该文件」。"""
    original_init = CarveraDeviceSim.__init__

    def slow_finalize_init(self, config, *args, **kwargs) -> None:
        original_init(self, config, *args, **kwargs)
        self.upload_finalize_delay_s = 0.6

    monkeypatch.setattr(CarveraDeviceSim, "__init__", slow_finalize_init)
    connect_simulator(admin)
    payload = b"G21\n" * 200
    started = time.monotonic()
    uploaded = admin.post("/api/manual/carvera/files/upload", params={"path": "/sd/gcodes", "name": "pirate.nc"}, content=payload)
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["result"]["finalized"] is True
    assert time.monotonic() - started >= 0.6
    names = [entry["name"] for entry in admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes"}).json()["entries"]]
    assert "pirate.nc" in names
    # 同名再传：设备上已有该文件，上传后目录里就是新内容
    again = admin.post("/api/manual/carvera/files/upload", params={"path": "/sd/gcodes", "name": "pirate.nc"}, content=b"G90\n")
    assert again.status_code == 200 and again.json()["result"]["finalized"] is True
    sizes = {entry["name"]: entry["size"] for entry in admin.get("/api/manual/carvera/files", params={"path": "/sd/gcodes"}).json()["entries"]}
    assert sizes["pirate.nc"] == 4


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


def test_debug_run_step_and_breakpoint(admin: TestClient, monkeypatch) -> None:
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
    # 模拟读取内存快照后、建立数据库快照前，最后一个动作刚好结束。
    original = app_module.executor.debug_state
    stale = [{"finished": False, "paused_at": "step2"}]
    monkeypatch.setattr(app_module.executor, "debug_state",
                        lambda *a, **kw: stale.pop() if stale else original(*a, **kw))
    final = admin.get(f"/api/test-runs/{run['id']}").json()
    assert final["debug"]["finished"] and final["debug"]["paused_at"] is None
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


def test_debug_run_only_selected_step(admin: TestClient) -> None:
    """只执行选中这一步：前后测试项保持 PENDING 并注明未执行，只跑 target，执行完自动结束。"""
    script_id = create_script(admin, step_script())
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-ONLY-1", "script_id": script_id, "debug": {"mode": "only", "target": "step2"},
    })
    assert started.status_code == 201, started.text
    run = wait_run_finished(admin, started.json()["id"])
    assert run["status"] == "PASS"
    statuses = {item["node_id"]: item["status"] for item in run["items"]}
    assert statuses == {"step1": "PENDING", "step2": "PASS", "step3": "PENDING"}
    assert "只执行选中的测试项" in next(item for item in run["items"] if item["node_id"] == "step1")["message"]
    # 调试状态带执行范围，弹窗找回会话时能继续显示“只执行了哪一步”
    assert run["debug"]["start_mode"] == "only"
    assert run["debug"]["target"] == "step2" and run["debug"]["target_done"] is True
    assert run["report_id"] is None


def test_debug_run_from_selected_step(admin: TestClient) -> None:
    """从选中步骤开始：前面的步骤保持 PENDING 并注明未执行，从 target 起正常执行到结束。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-FROM-1", "script_id": script_id, "debug": {"mode": "from", "target": "step2"},
    }).json()
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    statuses = {item["node_id"]: item["status"] for item in run["items"]}
    assert statuses == {"step1": "PENDING", "step2": "PASS", "step3": "PASS"}
    assert "从选中的步骤开始执行" in next(item for item in run["items"] if item["node_id"] == "step1")["message"]
    assert run["debug"]["start_mode"] == "from" and run["debug"]["target"] == "step2"


def test_debug_run_only_selected_step_v2(admin: TestClient) -> None:
    """v2 只执行选中测试项：直接定位节点执行，不受外层条件真假影响。"""
    script_id = create_script(admin, control_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-ONLY-1", "script_id": script_id, "debug": {"mode": "only", "target": "v2_then"},
    }).json()
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    # v2 测试项执行时才登记：只有目标这一项出现在运行明细里
    assert [item["node_id"] for item in run["items"]] == ["v2_then"]
    assert run["items"][0]["status"] == "PASS"
    assert run["debug"]["target_done"] is True


def test_debug_run_from_selected_step_v2(admin: TestClient) -> None:
    """v2 从选中测试项开始：目标之前的测试项跳过，循环/条件等控制节点照常执行。"""
    definition = control_script()
    # 条件用的变量通常由前面的测试项设置；跳过前面的测试项后条件会求值失败，
    # 这里预置在流程变量里，验证“从某一步开始”能正常走到目标并跑完后续。
    definition["variables"] = {"var_v2_a": "1"}
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-FROM-1", "script_id": script_id, "debug": {"mode": "from", "target": "v2_loop_test"},
    }).json()
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run
    node_ids = [item["node_id"] for item in run["items"]]
    assert "v2_step1" not in node_ids and "v2_then" not in node_ids
    # 循环内测试从目标开始执行：两次迭代都跑
    assert node_ids == ["v2_loop_test", "v2_loop_test"]
    assert all(item["status"] == "PASS" for item in run["items"])
    assert run["debug"]["target_done"] is True


def test_debug_stop_interrupts_running_item_v2(admin: TestClient) -> None:
    """v2 控制流调试中止同样立即打断执行中的长 sleep（与 v1 同一套 abort 通道）。"""
    definition = control_script()
    definition["steps"][0]["actions"].insert(0, {"type": "sleep", "duration_ms": 1500})
    script_id = create_script(admin, definition)
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-STOP-1", "script_id": script_id, "debug": {"mode": "only", "target": "v2_step1"},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    time.sleep(0.2)
    stopped_at = time.monotonic()
    stopped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert stopped.status_code == 200, stopped.text
    # 等待预算给足 5 秒：慢机收尾落库可能超过 1.2 秒（CI windows 曾因此误报仍 RUNNING）。
    # 中止若失效，1.5 秒 sleep 自然走完会进入后续动作并 PASS，下面的 FAIL/中止文案断言照样会拦住
    deadline = stopped_at + 5.0
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "FAIL"
    assert "调试已手动中止" in (run["error"] or "")
    item = next(item for item in run["items"] if item["node_id"] == "v2_step1")
    assert item["status"] == "FAIL"
    assert "调试已手动中止" in (item["message"] or "")


def test_debug_run_stop_direct_mode(admin: TestClient) -> None:
    """直接执行模式没有暂停点，stop 随时受理并立即生效：打断执行中的长 sleep，运行判 FAIL。

    中止不再等当前测试项跑完：正在执行的项按「调试已手动中止」落库（立即中止，
    2 分钟观测项里点中止要马上停下来，而不是干等观测结束）。
    """
    definition = step_script()
    # 让第一步慢一点，保证 stop 到达时它还在 sleep 里（自然结束要走满 1.5s）
    definition["steps"][0]["actions"].insert(0, {"type": "sleep", "duration_ms": 1500})
    script_id = create_script(admin, definition)
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-DIRECT-STOP-1", "script_id": script_id, "debug": {"mode": "only", "target": "step1"},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    time.sleep(0.2)
    stopped_at = time.monotonic()
    stopped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert stopped.status_code == 200, stopped.text
    # 立即生效：sleep 每 0.2s 一段，中止后远在 1.5s 自然结束前就该退出。
    # 等待预算 5 秒：慢机收尾落库可能超过 1.2 秒；中止失效的话 sleep 走完会 PASS，断言照样拦住
    deadline = stopped_at + 5.0
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "FAIL"
    assert "调试已手动中止" in (run["error"] or "")
    assert run["report_id"] is None
    # 正在执行的测试项不再标 PASS：按中止落库，message 说明是被手动停止的
    item = next(item for item in run["items"] if item["node_id"] == "step1")
    assert item["status"] == "FAIL"
    assert "调试已手动中止" in (item["message"] or "")


def test_debug_stop_is_idempotent_while_stopping(admin: TestClient) -> None:
    """停止中重复点「中止」幂等受理（200）而不是 409“不受理命令”，状态里带 aborting 标志。

    第一次 stop 受理后执行线程还卡在长动作里（设备通讯阻塞时最长等一个通道超时）：
    此时再点中止，此前会撞 409“不受理命令”，用户以为点不动而干着急——现在幂等
    受理返回 True，前端据此显示“停止中…等待当前动作返回”。
    """
    definition = step_script()
    definition["steps"][0]["actions"].insert(0, {"type": "sleep", "duration_ms": 1500})
    script_id = create_script(admin, definition)
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-DIRECT-STOP-2", "script_id": script_id, "debug": {"mode": "only", "target": "step1"},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    time.sleep(0.2)
    first = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert first.status_code == 200, first.text
    # 直读执行器会话确认「停止中」标志已立起（不受运行收尾竞态影响）
    session = app_module.executor.debug_sessions.get(run["id"])
    if session is not None:  # 收尾极快时会话已清进历史，标志断言自然跳过
        assert session.aborted is True
    # 立即重复 stop：会话还在时必须幂等受理（200）；已收尾则 409「已结束」也是
    # 中止生效的合法结果——要防的旧缺陷是「还在运行却 409 不受理」
    second = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    if second.status_code == 409:
        assert "已结束" in second.text, f"运行未结束却拒绝 stop：{second.text}"
    else:
        assert second.status_code == 200, second.text
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "FAIL"
    assert "调试已手动中止" in (run["error"] or "")


def test_debug_stop_while_running_breakpoint_mode(admin: TestClient) -> None:
    """断点模式点「继续」后运行中也能中止：以前这时 stop 回 409，现在受理并立即打断。"""
    definition = step_script()
    definition["steps"][0]["actions"].insert(0, {"type": "sleep", "duration_ms": 1500})
    script_id = create_script(admin, definition)
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-RUN-STOP-1", "script_id": script_id, "debug": {"breakpoints": ["step2"]},
    })
    assert started.status_code == 201, started.text
    run = wait_debug_paused_at(admin, started.json()["id"], "step1")
    continued = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"})
    assert continued.status_code == 200, continued.text
    time.sleep(0.2)  # step1 已进入长 sleep
    stopped_at = time.monotonic()
    stopped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert stopped.status_code == 200, stopped.text
    deadline = stopped_at + 5.0
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "FAIL"
    assert "调试已手动中止" in (run["error"] or "")
    item = next(item for item in run["items"] if item["node_id"] == "step1")
    assert item["status"] == "FAIL"
    assert "调试已手动中止" in (item["message"] or "")


def test_debug_run_validates_execution_scope(admin: TestClient) -> None:
    """debug.mode/target 校验：未知模式、缺目标、目标不存在都 422，且不留下运行记录。"""
    script_id = create_script(admin, step_script())
    for payload in (
        {"mode": "bogus", "target": "step1"},
        {"mode": "only"},
        {"mode": "only", "target": "missing"},
        {"mode": "from", "target": "   "},
    ):
        response = admin.post("/api/test-runs", json={"sn": "DBG-BAD-1", "script_id": script_id, "debug": payload})
        assert response.status_code == 422, payload
    assert app_module.database.one("SELECT id FROM test_runs WHERE sn = ?", ("DBG-BAD-1",)) is None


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

    def slow_init(self, breakpoints, *args, **kwargs):
        original_init(self, breakpoints, *args, **kwargs)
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


def test_debug_control_flow_step_and_breakpoints(admin: TestClient) -> None:
    """v2 控制流也能单步调试：起步即暂停，断点按测试节点 ID 命中嵌套节点/循环每一轮。

    v2 的测试项在执行时才登记，起步暂停时运行明细还没有这一项（前端用 paused_at 反查流程定义显示）；
    这里验证暂停位置、逐步执行、循环里的断点重复命中，以及调试运行不生成报告。
    """
    script_id = create_script(admin, control_script())
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-2", "script_id": script_id, "debug": {"breakpoints": ["v2_then", "v2_loop_test"]},
    })
    assert started.status_code == 201, started.text
    run = started.json()
    assert run["debug_run"] is True
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "v2_step1"
    assert run["items"] == [], "v2 测试项在执行时才登记，起步暂停时还没有明细"
    # 单步：执行第一步后停在条件 TRUE 分支的测试项前
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "step"}).status_code == 200
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "v2_then"
    run = wait_item_settled(admin, run)
    assert [item["node_id"] for item in run["items"]] == ["v2_step1"]
    assert run["items"][0]["status"] == "PASS"
    # 继续：命中断点，循环第一轮暂停
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "v2_loop_test"
    assert [item["node_id"] for item in run["items"]] == ["v2_step1", "v2_then"]
    # 继续：同一断点在循环第二轮再次命中（节点 ID 相同、执行路径不同）
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_debug_pause(admin, run["id"])
    assert run["debug"]["paused_at"] == "v2_loop_test"
    # 继续到底
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert [item["name"] for item in run["items"]] == ["第一步", "分支内测试", "循环内测试（第 1 次）", "循环内测试（第 2 次）"]
    assert all(item["status"] == "PASS" for item in run["items"])
    assert run["report_id"] is None


def test_debug_parallel_branches_pause_one_at_a_time(admin: TestClient) -> None:
    """v2 并行分支的调试暂停要串行：两个分支同时走到检查点也不会一起等同一个命令事件。

    pause_gate 让同一时刻只有一个测试项停在暂停点上；先到者执行后，后到者在门内重新判断模式，
    “继续”直接放行，“单步”才依次停到下一个分支。
    """
    definition = {
        "schema_version": 2,
        "name": "并行调试流程",
        "product_model": "DBG-200",
        "variables": {},
        "steps": [{
            "id": "p_parallel",
            "type": "parallel",
            "name": "两路并行",
            "on_fail": "stop",
            "max_workers": 2,
            "branches": [
                {"id": "p_a", "name": "分支 A", "steps": [v2_test_node("p_step_a", "分支 A 测试", "var_p_a")]},
                {"id": "p_b", "name": "分支 B", "steps": [v2_test_node("p_step_b", "分支 B 测试", "var_p_b")]},
            ],
        }],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-PAR", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    first = run["debug"]["paused_at"]
    assert first in {"p_step_a", "p_step_b"}
    second = "p_step_b" if first == "p_step_a" else "p_step_a"
    # 单步：先到的分支执行完，后到的分支停在它自己的测试项前（不会两个分支一起卡住）
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "step"}).status_code == 200
    run = wait_debug_paused_at(admin, run["id"], second)
    # 继续：两个分支都跑完，整个运行通过
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert sorted(item["name"] for item in run["items"]) == ["分支 A 测试", "分支 B 测试"]


def test_debug_requires_script_permission(admin: TestClient) -> None:
    """单步调试需要流程编排权限；v2 控制流不再被拒绝。"""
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
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-V2-1", "script_id": v2_id, "debug": {"breakpoints": []},
    })
    assert started.status_code == 201, started.text
    run = wait_debug_pause(admin, started.json()["id"])
    assert run["debug"]["paused_at"] == "t1"
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run["id"])


# ---------- 单步调试：按动作 ----------


def debug_position(run: dict) -> tuple[str | None, int | None]:
    """调试暂停位置：（测试节点 ID, 动作序号）；停在测试项边界时动作序号为 None，没暂停时为 (None, None)。"""
    debug = run.get("debug") or {}
    if not debug.get("paused"):
        return None, None
    return debug.get("paused_at"), debug.get("paused_action")


def wait_debug_moved(admin: TestClient, run_id: str, previous: tuple) -> dict:
    """轮询直到调试暂停位置离开 previous（命令受理后旧暂停状态还会被轮询到一小会儿）；运行结束则直接返回。"""
    deadline = time.monotonic() + 5
    run: dict = {}
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        position = debug_position(run)
        if position not in (previous, (None, None)):
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试没有离开暂停位置 {previous}：{run}")


def step_command(admin: TestClient, run_id: str, command: str) -> dict:
    """下发一条调试命令并等调试离开当前暂停位置。"""
    run = admin.get(f"/api/test-runs/{run_id}").json()
    response = admin.post(f"/api/test-runs/{run_id}/debug", json={"command": command})
    assert response.status_code == 200, response.text
    return wait_debug_moved(admin, run_id, debug_position(run))


def wait_debug_snapshot(admin: TestClient, run_id: str, ready: Any) -> dict:
    """慢机上"暂停位置已移动"可能先于配套状态落库可见（测试项翻 RUNNING、动作结果、变量）：
    轮询等给定快照条件成立再返回（超时 5 秒返回最后的快照，语义断言留在调用方）。

    暂停期间执行器不再推进，条件要么成立要么永远不成立，轮询不会错过窗口。
    """
    deadline = time.monotonic() + 5
    run = admin.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline:
        if ready(run):
            return run
        time.sleep(0.05)
        run = admin.get(f"/api/test-runs/{run_id}").json()
    return run


def test_debug_step_by_action_v1(admin: TestClient) -> None:
    """按动作单步：「单步（动作）」只执行下一个动作就暂停，测试项边界不重复停；「单步」仍是整个测试项。

    测试项边界的暂停就是“第 1 个动作之前”；调试状态带出这一项的动作列表、已执行动作的结果摘要，
    变量快照是最后一个动作执行后的值。
    """
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert debug_position(run) == ("step1", None)
    assert [action["type"] for action in run["debug"]["actions"]] == ["set", "assert"]
    assert run["debug"]["actions_at"] == "step1"
    assert run["debug"]["step_unit"] == "item" and run["debug"]["pausable"] is True
    assert run["debug"]["action_results"] == {}

    # 单步（动作）：只执行 set，停在第 2 个动作（断言）前，测试项还没结束
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 1)
    # 暂停位置先移动、测试项状态与动作结果落库后可见（CI 慢 Windows 机实测）：
    # 等 set 动作的结果与 RUNNING 状态落定再断言
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {"0": "1"}
                              and bool(r["items"]) and r["items"][0]["status"] == "RUNNING")
    assert run["debug"]["step_unit"] == "action"
    assert run["debug"]["variables"]["var_step1"] == "1"
    assert run["debug"]["action_results"] == {"0": "1"}
    assert run["items"][0]["status"] == "RUNNING"

    # 再单步（动作）：执行断言，测试项通过，停在下一项边界（不会先在第 1 个动作前多停一次）
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step2", None)
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {}
                              and (r.get("debug") or {}).get("actions_at") == "step2"
                              and bool(r["items"]) and r["items"][0]["status"] == "PASS")
    assert run["items"][0]["status"] == "PASS"
    assert run["debug"]["action_results"] == {}
    assert [action["type"] for action in run["debug"]["actions"]] == ["set", "assert"] and run["debug"]["actions_at"] == "step2"

    # 「单步」：整个 step2 执行完，单步粒度切回按测试项
    run = step_command(admin, run["id"], "step")
    assert debug_position(run) == ("step3", None)
    run = wait_item_settled(admin, run, index=1)
    # v1 的测试项在开始时就预建 PENDING 行，停在边界时 step3 还没开始执行
    assert [item["status"] for item in run["items"]] == ["PASS", "PASS", "PENDING"]
    assert run["debug"]["step_unit"] == "item"

    # 在边界上点「单步（动作）」：执行 step3 的第 1 个动作
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step3", 1)
    # 继续：剩下的动作跑完，运行通过
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert all(item["status"] == "PASS" for item in run["items"])
    assert run["report_id"] is None


def test_debug_action_breakpoints(admin: TestClient) -> None:
    """动作断点（节点ID#动作序号）：「继续」运行到那个动作前暂停，按测试项粒度的会话同样生效。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ABP-1", "script_id": script_id,
        "debug": {"breakpoints": [], "action_breakpoints": ["step2#1"]},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert debug_position(run) == ("step1", None)  # 起步照旧停在第一个测试项前
    assert run["debug"]["action_breakpoints"] == ["step2#1"]
    # 继续：step1 整项执行、step2 执行第 1 个动作，停在它的第 2 个动作（断言）前
    run = step_command(admin, run["id"], "continue")
    assert debug_position(run) == ("step2", 1)
    # 等 step1 的 PASS、step2 的 RUNNING 与第 1 个动作结果落库（慢机竞态，见 wait_debug_snapshot）
    run = wait_debug_snapshot(admin, run["id"], lambda r: len(r["items"]) > 1
                              and r["items"][0]["status"] == "PASS" and r["items"][1]["status"] == "RUNNING"
                              and (r.get("debug") or {}).get("action_results") == {"0": "1"})
    assert run["items"][0]["status"] == "PASS" and run["items"][1]["status"] == "RUNNING"
    assert run["debug"]["variables"]["var_step2"] == "1"
    assert run["debug"]["action_results"] == {"0": "1"}
    # 继续：后面没有断点了，跑完
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"


def test_debug_step_by_action_retry_pauses_before_first_action(admin: TestClient) -> None:
    """自动重试从第 1 个动作重新开始：第 2 次尝试前照常暂停（动作序号 0），上一次的结果摘要不残留。"""
    definition = step_script()
    first = definition["steps"][0]
    first["retries"] = 1
    first["actions"][1]["expected"] = "2"  # 断言必失败：一次自动重试后按失败收场
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-RETRY-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 1)
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {"0": "1"})
    assert run["debug"]["action_results"] == {"0": "1"}
    # 单步执行失败的断言：自动重试，第 2 次尝试从第 1 个动作前开始暂停
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 0)
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {})
    assert run["debug"]["action_results"] == {}
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 1)
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {"0": "1"})
    assert run["debug"]["action_results"] == {"0": "1"}
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["items"][0]["status"] == "FAIL" and run["items"][0]["attempts"] == 2


def test_debug_action_pause_time_not_counted(admin: TestClient) -> None:
    """按动作暂停多久都不占测试项时限：停到远超剩余预算后再继续，测试项照常通过而不是超时。"""
    definition = step_script()
    first = definition["steps"][0]
    first["timeout_ms"] = 2000
    first["actions"] = [{"type": "sleep", "duration_ms": 1200}, {"type": "set", "variable": "var_step1", "value": "1"}]
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-TIME-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    # 执行 sleep（1.2 秒，占 2 秒预算的一大半），停在 set 前
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 1)
    run = wait_debug_snapshot(admin, run["id"], lambda r: (r.get("debug") or {}).get("action_results") == {"0": "已等待 1200 ms"})
    assert run["debug"]["action_results"] == {"0": "已等待 1200 ms"}
    time.sleep(2.5)  # 剩余预算只有 800ms：暂停时间若算进时限，这一项必超时
    assert debug_position(admin.get(f"/api/test-runs/{run['id']}").json()) == ("step1", 1)
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step2", None)
    run = wait_item_settled(admin, run)
    assert run["items"][0]["status"] == "PASS", run["items"][0]
    assert run["items"][0]["duration_ms"] < 2000
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run["id"])


def test_debug_only_selected_step_by_action(admin: TestClient) -> None:
    """「只执行选中这一步」以按动作粒度启动：先停在目标测试项边界，逐动作执行完自动结束。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-ONLY-1", "script_id": script_id,
        "debug": {"mode": "only", "target": "step2", "step_unit": "action"},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert debug_position(run) == ("step2", None)
    assert run["debug"]["start_mode"] == "only" and run["debug"]["pausable"] is True
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step2", 1)
    run = step_command(admin, run["id"], "step_action")
    assert run["status"] == "PASS"
    statuses = {item["node_id"]: item["status"] for item in run["items"]}
    assert statuses == {"step1": "PENDING", "step2": "PASS", "step3": "PENDING"}


def test_debug_from_selected_step_by_action(admin: TestClient) -> None:
    """「从选中步骤开始」以按动作粒度启动：跳过目标之前的测试项，从目标起逐动作暂停。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-FROM-1", "script_id": script_id,
        "debug": {"mode": "from", "target": "step2", "step_unit": "action"},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert debug_position(run) == ("step2", None)
    # 切回「单步」：step2 整项执行，停在 step3 边界；再继续跑完
    run = step_command(admin, run["id"], "step")
    assert debug_position(run) == ("step3", None)
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    statuses = {item["node_id"]: item["status"] for item in run["items"]}
    assert statuses == {"step1": "PENDING", "step2": "PASS", "step3": "PASS"}


def test_debug_step_by_action_v2(admin: TestClient) -> None:
    """v2 控制流按动作单步：测试项执行时才登记，停在第 2 个动作前时这一项是 RUNNING；循环每轮都逐动作停。"""
    script_id = create_script(admin, control_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-V2-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    assert debug_position(run) == ("v2_step1", None) and run["items"] == []
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("v2_step1", 1)
    # v2 明细在执行时才登记：等这一项登记成 RUNNING 且动作结果落库再断言（慢机竞态）
    run = wait_debug_snapshot(admin, run["id"], lambda r: bool(r["items"])
                              and r["items"][0]["node_id"] == "v2_step1" and r["items"][0]["status"] == "RUNNING"
                              and (r.get("debug") or {}).get("action_results") == {"0": "1"})
    assert [item["node_id"] for item in run["items"]] == ["v2_step1"] and run["items"][0]["status"] == "RUNNING"
    assert run["debug"]["action_results"] == {"0": "1"}
    # 最后一个动作执行完，测试项通过，停在条件 TRUE 分支的测试项边界
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("v2_then", None)
    run = wait_item_settled(admin, run)
    assert run["items"][0]["status"] == "PASS"
    # 「单步」执行整项，停在循环内测试项（第 1 次）边界
    run = step_command(admin, run["id"], "step")
    assert debug_position(run) == ("v2_loop_test", None)
    run = wait_item_settled(admin, run, index=1)
    assert [item["status"] for item in run["items"]] == ["PASS", "PASS"]
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("v2_loop_test", 1)
    # 下一轮循环：同一个节点再次停在边界
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("v2_loop_test", None)
    run = wait_item_settled(admin, run, index=2)
    assert run["items"][2]["status"] == "PASS" and run["items"][2]["name"] == "循环内测试（第 1 次）"
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run["id"])


def test_debug_parallel_branches_step_by_action(admin: TestClient) -> None:
    """v2 并行分支按动作单步：同一时刻仍只有一个分支停在暂停点上，另一个分支在自己的下一个动作前排队。"""
    definition = {
        "schema_version": 2,
        "name": "并行按动作调试流程",
        "product_model": "DBG-200",
        "variables": {},
        "steps": [{
            "id": "p_parallel",
            "type": "parallel",
            "name": "两路并行",
            "on_fail": "stop",
            "max_workers": 2,
            "branches": [
                {"id": "p_a", "name": "分支 A", "steps": [v2_test_node("p_step_a", "分支 A 测试", "var_p_a")]},
                {"id": "p_b", "name": "分支 B", "steps": [v2_test_node("p_step_b", "分支 B 测试", "var_p_b")]},
            ],
        }],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-PAR", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    # 两个分支各有「边界 → 第 2 个动作前」两个暂停点，先后顺序由谁先拿到暂停门决定
    seen = [debug_position(run)]
    for _ in range(3):
        run = step_command(admin, run["id"], "step_action")
        seen.append(debug_position(run))
    run = step_command(admin, run["id"], "step_action")
    assert run["status"] == "PASS", run
    assert sorted(item["name"] for item in run["items"]) == ["分支 A 测试", "分支 B 测试"]
    assert all(item["status"] == "PASS" for item in run["items"])
    # 每个分支内部顺序固定：先边界（动作序号 None）、后第 2 个动作前（序号 1）
    assert Counter(seen) == Counter([("p_step_a", None), ("p_step_a", 1), ("p_step_b", None), ("p_step_b", 1)])
    for node in ("p_step_a", "p_step_b"):
        assert seen.index((node, None)) < seen.index((node, 1))


def test_debug_validates_step_unit_and_action_breakpoints(admin: TestClient) -> None:
    """step_unit / action_breakpoints 校验：未知粒度、断点写法不对、序号越界、直接执行模式带动作断点都 422。"""
    script_id = create_script(admin, step_script())
    for payload in (
        {"mode": "breakpoint", "step_unit": "bogus"},
        {"mode": "breakpoint", "action_breakpoints": "step1#0"},
        {"mode": "breakpoint", "action_breakpoints": ["step1"]},
        {"mode": "breakpoint", "action_breakpoints": ["missing#0"]},
        {"mode": "breakpoint", "action_breakpoints": ["step1#2"]},
        {"mode": "only", "target": "step1", "action_breakpoints": ["step1#0"]},
    ):
        response = admin.post("/api/test-runs", json={
            "sn": "DBG-ACT-BAD-1", "script_id": script_id, "debug": payload,
        })
        assert response.status_code == 422, payload
    assert app_module.database.one("SELECT id FROM test_runs WHERE sn = ?", ("DBG-ACT-BAD-1",)) is None
    # 合法的动作断点去重后原样返回
    started = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-OK-1", "script_id": script_id,
        "debug": {"mode": "breakpoint", "action_breakpoints": ["step1#0", " step1#0 "]},
    })
    assert started.status_code == 201, started.text
    assert started.json()["debug"]["action_breakpoints"] == ["step1#0"]
    assert admin.post(f"/api/test-runs/{started.json()['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, started.json()["id"])


def test_debug_step_action_rejected_when_run_has_no_pause(admin: TestClient) -> None:
    """直接执行模式（没勾逐动作暂停）没有暂停点：运行中发 step_action 不受理（409），运行照常跑完。"""
    definition = step_script()
    definition["steps"][0]["actions"].insert(0, {"type": "sleep", "duration_ms": 1500})
    script_id = create_script(admin, definition)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-NOPIX-1", "script_id": script_id, "debug": {"mode": "only", "target": "step1"},
    }).json()
    time.sleep(0.2)
    assert admin.get(f"/api/test-runs/{run['id']}").json()["debug"]["pausable"] is False
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "step_action"}).status_code == 409
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"


def test_debug_stop_right_after_start_does_not_hang(admin: TestClient, monkeypatch) -> None:
    """开始调试后立刻中止（执行线程还没停到第一个暂停点）：运行必须结束，不能停在暂停点上干等。

    以前中止检查与“标记暂停”之间有个窗口：中止恰好在这中间到达时，接口看它还没暂停，只立了中止
    标记、没置唤醒事件；执行线程随后睡进暂停点，等一条永远不会来的命令，工位一直被占着。
    关掉调试窗口时的后台中止、页面切走时的收尾都是“立刻中止”，撞得上这个窗口。
    """
    executor_module = sys.modules[type(app_module.executor).__module__]
    original_snapshot = executor_module._safe_snapshot

    def slow_snapshot(context: dict) -> dict:
        """把“检查完中止、还没标记暂停”的窗口放大到必然撞上。"""
        time.sleep(0.15)
        return original_snapshot(context)

    monkeypatch.setattr(executor_module, "_safe_snapshot", slow_snapshot)
    script_id = create_script(admin, step_script())
    for index in range(3):
        run = admin.post("/api/test-runs", json={
            "sn": f"DBG-STOP-EARLY-{index}", "script_id": script_id, "debug": {"breakpoints": []},
        }).json()
        assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
        run = wait_run_finished(admin, run["id"])
        assert run["status"] == "FAIL" and "调试已手动中止" in (run["error"] or "")


def test_debug_stop_while_paused_before_action(admin: TestClient) -> None:
    """停在测试项内部某个动作前时点「中止」：正在执行的测试项按中止落库，运行判 FAIL，工位释放。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-STOP-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    run = wait_debug_pause(admin, run["id"])
    run = step_command(admin, run["id"], "step_action")
    assert debug_position(run) == ("step1", 1)
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL" and "调试已手动中止" in (run["error"] or "")
    assert run["items"][0]["status"] == "FAIL" and "调试已手动中止" in (run["items"][0]["message"] or "")
    assert admin.get("/api/test-runs/debug-active").json() is None


def test_debug_actions_hidden_without_script_permission(admin: TestClient) -> None:
    """调试状态里的动作列表是流程内容：只有生产测试权限的账号看运行详情时不带（变量快照等其余照旧）。"""
    script_id = create_script(admin, step_script())
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-ACT-PERM-1", "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    wait_debug_pause(admin, run["id"])
    assert len(admin.get(f"/api/test-runs/{run['id']}").json()["debug"]["actions"]) == 2
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    debug = operator.get(f"/api/test-runs/{run['id']}").json()["debug"]
    assert debug["actions"] == [] and debug["paused"] is True and debug["paused_at"] == "step1"
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run["id"])


def test_manual_files_list_respects_session_transfer_lock(admin: TestClient) -> None:
    """手动列目录走会话互斥入口：文件传输占用 _cmd_lock 时回 422 忙，而不是绕过会话直接往设备发 ls。

    只读查询平时会等占用设备的指令收尾，但文件传输可能持续几分钟、读了也得不到应答：传输期间照旧立即报忙。
    """
    connect_simulator(admin)
    assert admin.get("/api/manual/carvera/files", params={"path": "/sd"}).status_code == 200
    assert admin.get("/api/manual/carvera/files", params={"path": "/sdcard"}).status_code == 422

    with app_module._manual_lock:
        session = app_module._manual_session_obj()
    assert session is not None
    session._cmd_lock.acquire()
    session._current_op = "upload_file"
    session._transferring = True
    try:
        t0 = time.monotonic()
        busy = admin.get("/api/manual/carvera/files")
        assert busy.status_code == 422 and "设备正在传输文件" in busy.json()["detail"]
        assert time.monotonic() - t0 < 2.0  # 传输期间不干等
        up_busy = admin.post("/api/manual/carvera/files/upload", params={"name": "busy.nc"}, content=b"G21\n")
        assert up_busy.status_code == 422 and "设备正在传输文件" in up_busy.json()["detail"]
    finally:
        session._transferring = False
        session._current_op = None
        session._cmd_lock.release()


def test_manual_read_ops_wait_for_running_command_instead_of_rejecting(admin: TestClient, monkeypatch) -> None:
    """只读查询（config_get / status / 列目录…）被另一条指令挡住时等它收尾再执行，不再直接报「设备忙」；
    会改设备的指令（jog）照旧立即拒绝、不排队；等满上限才报忙，文案说明是等超了。"""
    connect_simulator(admin)
    with app_module._manual_lock:
        session = app_module._manual_session_obj()
    original_execute = session.protocol.execute
    release = threading.Event()
    started = threading.Event()

    def slow_home(operation: str, params: dict):
        if operation == "home":
            started.set()
            release.wait(timeout=5.0)
        return original_execute(operation, params)

    monkeypatch.setattr(session.protocol, "execute", slow_home)
    errors: list[Exception] = []

    def run_home() -> None:
        try:
            session.execute("home", {})
        except Exception as exc:  # pragma: no cover - 线程异常汇总到主线程断言
            errors.append(exc)

    worker = threading.Thread(target=run_home)
    worker.start()
    try:
        assert started.wait(timeout=2.0)
        results: dict[str, Any] = {}

        def read_config() -> None:
            try:
                results["config_get"] = session.execute("config_get", {"key": "wifi.machine_name"})
            except Exception as exc:  # pragma: no cover
                results["config_get"] = exc

        reader = threading.Thread(target=read_config)
        reader.start()
        time.sleep(0.3)
        assert reader.is_alive(), "只读查询应当等归零结束，而不是立即返回"
        jog = admin.post("/api/manual/carvera/execute", json={"operation": "jog", "params": {"axis": "X", "distance": -1}})
        assert jog.status_code == 422 and "已拦截本次 jog" in jog.json()["detail"]
    finally:
        release.set()
        worker.join(timeout=5.0)
        reader.join(timeout=5.0)
    assert not errors and isinstance(results.get("config_get"), str), results  # 归零结束后读到了 Config 值
    assert admin.get("/api/manual/carvera/state").json()["busy"] is False

    # 等满上限：报忙并说明等了多久（上限调小，免得用例干等）
    monkeypatch.setattr(ManualCarveraSession, "READ_LOCK_TIMEOUT_S", 0.3)
    session._cmd_lock.acquire()
    session._current_op = "home"
    try:
        t0 = time.monotonic()
        with pytest.raises(ProtocolError, match="设备忙：指令（home）.*已等待 0.3 秒放弃本次 config_get"):
            session.execute("config_get", {"key": "wifi.machine_name"})
        # Windows 的 monotonic 时钟粒度约 15.6ms（GetTickCount64），量出来的等待可能比上限短十几毫秒：留出容差
        assert time.monotonic() - t0 >= 0.3 - 0.05
        with pytest.raises(ProtocolError, match="已拦截本次 jog 避免排队堆积"):
            session.execute("jog", {"axis": "X", "distance": -1})
    finally:
        session._current_op = None
        session._cmd_lock.release()

    assert admin.get("/api/manual/carvera/files").status_code == 200
