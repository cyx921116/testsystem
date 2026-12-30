"""多工位并行：不同工位的运行真正同时在跑，工位策略的并行上限把总数关住。

对应改造：执行器从全局单工作线程改为每次运行独立线程——同工位串行仍由数据库唯一索引
+ app 层事务内复检保证；同一 SN 不允许同时在两个工位测；调试运行全局只允许一个；
执行台活动运行接口从单个对象改为按列表返回。
"""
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
    database = Database(tmp_path / "multi-station-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.executor.debug_history.clear()
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    # 收尾：中止遗留的调试会话（执行线程在暂停中等待，不释放会卡死后续测试与进程退出），
    # 再等所有运行线程结束——执行器是模块级单例，下一个测试会换库，不能留旧线程写旧库
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.debug_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    for thread in list(app_module.executor._run_threads.values()):
        thread.join(timeout=5)
    app_module.executor.debug_history.clear()


def flow(name: str, *, sleep_ms: int) -> dict:
    """单测试项的 v1 步骤式流程：先 sleep 拉出时间窗，再向仿真器问 SN 并断言等于本运行 SN（不触碰硬件）。"""
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "MS-1",
        "variables": {},
        "steps": [{
            "id": "step1", "name": "检查", "protocol": "simulator", "timeout_ms": 10000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "sleep", "duration_ms": sleep_ms},
                {"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "sn_readback"},
                {"type": "assert", "actual": "${sn_readback}", "operator": "equals", "expected": "${sn}"},
            ],
        }],
    }


def create_script(admin: TestClient, definition: dict) -> int:
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_multi_station"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def scan_station(admin: TestClient, script_id: int, sn: str, station: str) -> dict:
    """扫码预检（只断言 HTTP 200）：能否开始、原因由调用方自己断言。"""
    scanned = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id, "station": station})
    assert scanned.status_code == 200, scanned.text
    return scanned.json()


def post_start(admin: TestClient, script_id: int, sn: str, station: str, *, debug: dict | None = None) -> object:
    """直接调开始接口，返回响应对象：状态码由调用方断言（并行上限等 409 场景要用）。"""
    payload: dict = {"sn": sn, "script_id": script_id, "station": station}
    if debug is not None:
        payload["debug"] = debug
    return admin.post("/api/test-runs", json=payload)


def start_station_run(admin: TestClient, script_id: int, sn: str, station: str, *, debug: dict | None = None) -> object:
    """在指定工位正常启动一条运行：正式运行先扫码绑定（调试运行不需要），扫码必须放行。"""
    if debug is None:
        scanned = scan_station(admin, script_id, sn, station)
        assert scanned["can_start"], scanned["message"]
    started = post_start(admin, script_id, sn, station, debug=debug)
    assert started.status_code == 201, started.text
    return started


def wait_run_finished(client: TestClient, run_id: str, *, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


@pytest.mark.parametrize("debug", [None, {"breakpoints": []}])
def test_submit_rejected_does_not_lock_station_or_charge_retest(admin, monkeypatch, debug):
    """服务停止接单的瞬间创建运行，执行器拒收后不应留下幽灵工位或调试会话。"""
    script_id = create_script(admin, flow("拒收后重试", sleep_ms=10))
    sn, station = "SN-SUBMIT-0001", "STATION-01"
    assert scan_station(admin, script_id, sn, station)["can_start"]
    with monkeypatch.context() as patch:
        patch.setattr(app_module.executor, "_shutting_down", True)
        rejected = post_start(admin, script_id, sn, station, debug=debug)
    assert rejected.status_code == 503, rejected.text
    assert admin.get("/api/test-runs/active").json() == []
    assert admin.get("/api/test-runs/debug-active").json() is None
    assert not app_module.executor.debug_sessions
    assert admin.get("/api/reports", params={"sn": sn}).json()["total"] == 0
    assert scan_station(admin, script_id, sn, station)["attempt"] == 1
    created = start_station_run(admin, script_id, sn, station).json()
    assert wait_run_finished(admin, created["id"])["status"] == "PASS"


def wait_debug_paused(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING" or (run["debug"] or {}).get("paused"):
            return run
        time.sleep(0.05)
    raise AssertionError(f"调试运行未在预期时间内暂停：{run}")


# ---------- 并行执行 ----------


def test_two_stations_run_in_parallel(admin: TestClient) -> None:
    """工位 A 慢流程运行时，工位 B 的快流程不等 A、直接测完——全局串行时代 B 要排队等 A。"""
    slow_id = create_script(admin, flow("慢流程", sleep_ms=1500))
    fast_id = create_script(admin, flow("快流程", sleep_ms=0))

    run_a = start_station_run(admin, slow_id, "SN-MS-0001", "STATION-A")
    assert run_a.status_code == 201, run_a.text
    run_a_id = run_a.json()["id"]
    run_b = start_station_run(admin, fast_id, "SN-MS-0002", "STATION-B")
    assert run_b.status_code == 201, run_b.text
    run_b_id = run_b.json()["id"]

    # B 不排队：在 A 还在跑（sleep 1500ms）的时候 B 就该测完（仿真动作毫秒级）
    finished_b = wait_run_finished(admin, run_b_id, timeout=1.2)
    assert finished_b["status"] == "PASS", finished_b
    still_a = admin.get(f"/api/test-runs/{run_a_id}").json()
    assert still_a["status"] == "RUNNING", still_a

    # 活动运行接口返回列表：A、B 两台同时可见，各自带正确的工位
    active = admin.get("/api/test-runs/active").json()
    by_id = {item["id"]: item for item in active}
    assert run_a_id in by_id and by_id[run_a_id]["station"] == "STATION-A"

    finished_a = wait_run_finished(admin, run_a_id)
    assert finished_a["status"] == "PASS", finished_a
    assert admin.get("/api/test-runs/active").json() == []


def test_parallel_cap_blocks_extra_start(admin: TestClient) -> None:
    """并行上限：全部工位 RUNNING 总数达到工位策略上限时，新工位的测试拒绝开始。"""
    assert admin.put("/api/settings", json={"max_parallel_tests": 1}).status_code == 200
    slow_id = create_script(admin, flow("占位流程", sleep_ms=800))
    fast_id = create_script(admin, flow("被挡流程", sleep_ms=0))

    run_a = start_station_run(admin, slow_id, "SN-MS-0101", "STATION-A")
    run_a_id = run_a.json()["id"]

    scanned = scan_station(admin, fast_id, "SN-MS-0102", "STATION-B")
    assert scanned["can_start"] is False
    assert "已达最大并行测试数" in scanned["message"], scanned["message"]
    blocked = post_start(admin, fast_id, "SN-MS-0102", "STATION-B")
    assert blocked.status_code == 409, blocked.text
    assert "已达最大并行测试数" in blocked.json()["detail"], blocked.text

    # A 测完腾出名额后，B 可以正常开始并测完
    assert wait_run_finished(admin, run_a_id)["status"] == "PASS"
    run_b = start_station_run(admin, fast_id, "SN-MS-0102", "STATION-B")
    assert wait_run_finished(admin, run_b.json()["id"])["status"] == "PASS"


def test_same_sn_cannot_run_on_two_stations(admin: TestClient) -> None:
    """同一 SN 不允许同时在两个工位测：扫码预检直接说明原因，硬闯开始接口也被 409 拦住。"""
    slow_id = create_script(admin, flow("慢流程", sleep_ms=1500))
    run_a = start_station_run(admin, slow_id, "SN-MS-0201", "STATION-A")
    run_a_id = run_a.json()["id"]

    scanned = scan_station(admin, slow_id, "SN-MS-0201", "STATION-B")
    assert scanned["can_start"] is False
    assert "其他工位" in scanned["message"], scanned["message"]

    hard_way = post_start(admin, slow_id, "SN-MS-0201", "STATION-B")
    assert hard_way.status_code == 409
    assert "其他工位" in hard_way.json()["detail"]

    assert wait_run_finished(admin, run_a_id)["status"] == "PASS"


def test_same_station_still_serial(admin: TestClient) -> None:
    """同一工位同时仍只能测一台：B 提交被 409（数据库唯一索引 + 事务内复检）。"""
    slow_id = create_script(admin, flow("慢流程", sleep_ms=1200))
    run_a = start_station_run(admin, slow_id, "SN-MS-0301", "STATION-9")
    run_a_id = run_a.json()["id"]

    scanned = scan_station(admin, slow_id, "SN-MS-0302", "STATION-9")
    assert scanned["can_start"] is False
    assert "正在测试" in scanned["message"], scanned["message"]
    run_b = post_start(admin, slow_id, "SN-MS-0302", "STATION-9")
    assert run_b.status_code == 409
    assert "正在执行" in run_b.json()["detail"]

    assert wait_run_finished(admin, run_a_id)["status"] == "PASS"
    run_c = start_station_run(admin, slow_id, "SN-MS-0302", "STATION-9")
    assert wait_run_finished(admin, run_c.json()["id"])["status"] == "PASS"


# ---------- 调试互斥 ----------


def test_only_one_debug_run_at_a_time(admin: TestClient) -> None:
    """调试运行全局只允许一个：另一台工位上开第二个调试也被 409（调试状态接口按单个运行设计）。"""
    script_id = create_script(admin, flow("调试流程", sleep_ms=0))
    run_a = start_station_run(admin, script_id, "SN-MS-0401", "STATION-01", debug={"breakpoints": []})
    assert run_a.status_code == 201, run_a.text
    run_a_id = run_a.json()["id"]
    assert wait_debug_paused(admin, run_a_id)["status"] == "RUNNING"

    second = post_start(admin, script_id, "SN-MS-0402", "STATION-02", debug={"breakpoints": []})
    assert second.status_code == 409, second.text
    assert "已有调试运行在进行" in second.json()["detail"]

    # 收尾：中止调试（调试运行不生成报告，结束时状态 FAIL 属预期）
    assert admin.post(f"/api/test-runs/{run_a_id}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, run_a_id)
