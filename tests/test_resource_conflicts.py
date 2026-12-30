"""通讯资源占用、老化启动窗口、连接保持、备份与维护（第二轮独立审阅后的修复）。

覆盖：
- 老化通道在“正在拉起进程”的窗口里被停止：界面显示已停止时设备必须真的停了，不再有假停真跑；
- 串口/设备这类独占资源：老化通道、生产测试、单步调试、手动控制、测试连接互相检查并说明是谁占着；
- 删除通讯项时检查老化任务的引用；
- TCP 连接被对端关闭后自动重连；老化通道的连接跨轮保持、失败后重连；
- 老化轮次记录的保留期清理与流式 CSV 导出；
- 数据备份的创建、轮换、恢复；
- 老库迁移的幂等性。
"""
from __future__ import annotations

import json
import multiprocessing
import os
import socket
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import aging_worker
from testsystem.aging_worker import _ParentGone
from testsystem.aging import AgingManager
from testsystem.backup import BackupError, BackupManager, restore_backup
from testsystem.comm_resources import RESOURCES, resource_key
from testsystem.database import Database
from testsystem.protocols import ProtocolError, TcpProtocol
from testsystem.utils import utc_time_before_days


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def api(tmp_path, monkeypatch):
    database = Database(tmp_path / "resource-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    monkeypatch.setattr(app_module.maintenance, "_source", lambda: database)
    RESOURCES.reset()
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    yield admin
    app_module.aging_manager.shutdown()
    RESOURCES.reset()


class EchoDevice(threading.Thread):
    """本机 TCP 设备模拟：每个连接上收到一条指令就回一条应答。

    close_after_reply=True 时应答完就断开（模拟“一条连接一问一答”的设备）。
    """

    def __init__(self, *, close_after_reply: bool = False):
        super().__init__(daemon=True)
        self.close_after_reply = close_after_reply
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.port = self.server.getsockname()[1]
        self.replies = 0
        self.connections = 0
        self.stopped = threading.Event()
        self.start()

    def run(self) -> None:
        self.server.settimeout(0.2)
        while not self.stopped.is_set():
            try:
                client, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            try:
                with client:
                    client.settimeout(0.2)  # 短超时：设备“断电”时要能及时把现有连接也断掉
                    while not self.stopped.is_set():
                        try:
                            data = client.recv(1024)
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        if not data:
                            break
                        self.replies += 1
                        client.sendall(f"OK{self.replies}".encode())
                        if self.close_after_reply:
                            break
            except OSError:
                pass

    def close(self) -> None:
        self.stopped.set()
        self.server.close()


def simulator_flow(name: str) -> dict:
    """一个必然通过、不占任何通讯资源的仿真器流程。"""
    return {
        "schema_version": 1, "name": name, "product_model": "RES-100", "variables": {},
        "steps": [{
            "id": "check", "name": "自检", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}],
        }],
    }


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tcp_flow(name: str, comm: str) -> dict:
    """一个只发一条指令的流程，走指定的 TCP 通讯项。"""
    return {
        "schema_version": 1, "name": name, "product_model": "RES-100", "variables": {},
        "steps": [{
            "id": "ping", "name": "设备应答", "protocol": "tcp", "comm": comm, "timeout_ms": 3000, "retries": 1,
            "on_fail": "stop", "actions": [
                {"type": "request", "data": "PING", "save_as": "reply"},
                {"type": "assert", "actual": "${reply}", "operator": "contains", "expected": "OK"},
            ],
        }],
    }


def make_tcp_comm(client: TestClient, port: int, label: str = "设备 A") -> str:
    created = client.post("/api/protocols", json={"protocol": "tcp", "label": label})
    assert created.status_code == 201, created.text
    name = created.json()["name"]
    config = {
        **created.json()["config"], "host": "127.0.0.1", "port": port, "timeout_ms": 1000,
        "send_format": "text", "receive_format": "text",
    }
    assert client.put(f"/api/protocols/{name}", json={"config": config}).status_code == 200
    return name


def wait_until(predicate, timeout: float = 30.0, message: str = "条件在规定时间内没有满足"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def channel(client: TestClient, job_id: str, number: int) -> dict:
    job = client.get(f"/api/aging/jobs/{job_id}").json()
    return next(item for item in job["channels"] if item["channel_no"] == number)


def create_job(client: TestClient, script_id: int, *, channels: int = 1, name: str = "资源老化") -> str:
    created = client.post("/api/aging/jobs", json={
        "name": name, "script_id": script_id, "channels": channels,
        "config": {"scan_mode": False, "interval_s": 1, "fail_policy": "continue"},
    })
    assert created.status_code == 201, created.text
    return created.json()["id"]


# ---------- 老化：拉起进程的窗口里被停止 ----------


class _DelayedProcess:
    """进程对象的代理：start() 先等一会儿再真正启动。不能直接改真进程对象的属性——
    启动子进程时这个对象要被序列化，带上本地函数子进程那边就解不出来了。"""

    def __init__(self, process, delay: float):
        self.process = process
        self.delay = delay

    def start(self) -> None:
        time.sleep(self.delay)
        self.process.start()

    def __getattr__(self, name: str):
        return getattr(self.process, name)


class _SlowContext:
    """包一层 spawn 上下文：让进程启动慢一点，好把“正在拉起进程”的窗口拉长到能下手。"""

    def __init__(self, real, delay: float):
        self.real = real
        self.delay = delay

    def Pipe(self, *args, **kwargs):
        return self.real.Pipe(*args, **kwargs)

    def Process(self, *args, **kwargs):
        return _DelayedProcess(self.real.Process(*args, **kwargs), self.delay)


def test_stop_during_spawn_window_really_stops_channel(api: TestClient, monkeypatch) -> None:
    """启动一批通道，在进程还在拉起时点“全部停止”：不能出现“界面显示已停止、设备还在跑”。

    监视线程是逐个拉起的（每个 3 秒），通道会先后进入“排队 / 正在拉起 / 刚进运行表”的窗口；
    停在窗口里的通道无论处于哪一步，都必须全部停住，一轮都不能多跑。
    （以前断言“4 个通道同时躺在拉起队列里”，那是特定时序下的巧合：监视线程的第一个空轮询
    恰好给了启动接口把 4 个通道都登记完的时间；启动路径加锁后拉起变成逐个出队，窗口语义不变。）
    """
    manager = app_module.aging_manager
    monkeypatch.setattr(manager, "_ctx", _SlowContext(manager._ctx, 3.0))
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": simulator_flow("慢启动老化")})
    assert created.status_code == 201, created.text
    job_id = create_job(api, created.json()["id"], channels=4, name="慢启动老化")

    started = api.post(f"/api/aging/jobs/{job_id}/start-all")
    assert started.status_code == 200, started.text
    assert started.json()["started"] == [1, 2, 3, 4]
    # 等全部通道都进入“排队 / 正在拉起 / 刚进运行表”的启动窗口（此时还没有任何通道跑出第一轮）
    wait_until(
        lambda: all(manager.is_running(job_id, number) for number in range(1, 5)),
        timeout=20,
        message="通道没有全部进入启动窗口",
    )

    stopped = api.post(f"/api/aging/jobs/{job_id}/stop-all")
    assert stopped.status_code == 200, stopped.text
    assert all(item["status"] == "STOPPED" for item in stopped.json()["channels"])

    # 剩下的进程陆续拉起：每一个一起来就被叫停，没有任何通道进入运行表
    wait_until(lambda: not manager._spawning and not manager._discarding, timeout=60, message="被取消的进程没有回收")
    assert manager._active == {} and manager._pending == []
    time.sleep(2)  # 再给它们一次跑起来的机会：轮次必须一条都没多
    for number in range(1, 5):
        row = channel(api, job_id, number)
        assert row["status"] == "STOPPED" and row["cycle_count"] == 0, row
    assert app_module.database.one("SELECT COUNT(*) AS count FROM aging_cycles")["count"] == 0
    assert manager.occupied_resources() == {}
    children = [child for child in multiprocessing.active_children() if (child.name or "").startswith("aging-")]
    assert not children, "被停止的通道不该留下还在跑的子进程"


def test_stop_single_channel_while_it_is_spawning(api: TestClient, monkeypatch) -> None:
    manager = app_module.aging_manager
    monkeypatch.setattr(manager, "_ctx", _SlowContext(manager._ctx, 1.0))
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": simulator_flow("单通道慢启动")})
    job_id = create_job(api, created.json()["id"], channels=1)
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
    wait_until(lambda: manager._spawning, timeout=20)  # CI 负载高时慢启动可能超过 10s，放宽

    result = api.post(f"/api/aging/jobs/{job_id}/channels/1/stop")
    assert result.status_code == 200
    assert result.json()["channels"][0]["status"] == "STOPPED"
    assert result.json()["channels"][0]["last_message"] == "启动已取消"
    time.sleep(3)
    wait_until(lambda: not manager._discarding, timeout=30)
    time.sleep(1.5)
    assert channel(api, job_id, 1)["cycle_count"] == 0
    assert manager._active == {}
    # 停掉之后可以重新启动，并且照常跑起来
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
    wait_until(lambda: channel(api, job_id, 1)["cycle_count"] >= 1, timeout=60, message="重新启动后没有跑起来")


def test_restart_during_spawn_replaces_cancelled_child(api: TestClient, monkeypatch) -> None:
    """拉起中停止又立刻重启：旧进程被丢弃，新进程照常运行，状态不被旧进程的收尾覆盖。"""
    manager = app_module.aging_manager
    monkeypatch.setattr(manager, "_ctx", _SlowContext(manager._ctx, 1.0))
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": simulator_flow("停了再启")})
    job_id = create_job(api, created.json()["id"], channels=1)
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
    wait_until(lambda: manager._spawning, timeout=20)  # CI 负载高时慢启动可能超过 10s，放宽
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/stop").status_code == 200
    assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
    wait_until(lambda: channel(api, job_id, 1)["cycle_count"] >= 2, timeout=60, message="重启后的通道没有运行")
    wait_until(lambda: not manager._discarding, timeout=30)
    assert channel(api, job_id, 1)["running"] is True
    assert len(manager._active) == 1


def test_shutdown_returns_quickly_when_supervisor_never_started(tmp_path) -> None:
    manager = AgingManager(Database(tmp_path / "x.db"))
    started = time.monotonic()
    manager.shutdown()
    assert time.monotonic() - started < 0.5


# ---------- 通讯资源：谁占着要说清楚 ----------


def test_aging_channel_blocks_production_test_manual_control_and_test_connection(api: TestClient) -> None:
    device = EchoDevice()
    try:
        comm = make_tcp_comm(api, device.port)
        created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("设备应答流程", comm)})
        script_id = created.json()["id"]
        job_id = create_job(api, script_id)
        assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
        wait_until(lambda: channel(api, job_id, 1)["cycle_count"] >= 1, timeout=60, message="老化通道没有跑起来")
        resource = f"tcp:127.0.0.1:{device.port}"
        assert app_module.aging_manager.occupied_resources() == {resource: "老化任务「资源老化」通道 1"}

        # 生产测试：扫码预检就说明是谁占着；强行开始 409
        scan = api.post("/api/test-runs/scan", json={"sn": "SN-RES-0001", "script_id": script_id}).json()
        assert scan["can_start"] is False
        assert "老化任务「资源老化」通道 1" in scan["message"] and f"127.0.0.1:{device.port}" in scan["message"]
        blocked = api.post("/api/test-runs", json={"sn": "SN-RES-0001", "script_id": script_id})
        assert blocked.status_code == 409 and "正被 老化任务「资源老化」通道 1 占用" in blocked.text
        debug = api.post(
            "/api/test-runs", json={"sn": "SN-RES-0001", "script_id": script_id, "debug": {"breakpoints": ["ping"]}}
        )
        assert debug.status_code == 409
        # 没有因此产生运行记录（白跑一次失败会白白生成一份 FAIL 报告）
        assert app_module.database.one("SELECT COUNT(*) AS count FROM test_runs")["count"] == 0

        # 测试连接 / 手动控制连同一个设备
        tested = api.post(f"/api/protocols/{comm}/test", json={"config": {"host": "127.0.0.1", "port": device.port}})
        assert tested.status_code == 409 and "正被 老化任务" in tested.text
        manual = api.post("/api/manual/carvera/connect", json={"transport": "tcp", "host": "127.0.0.1", "tcp_port": device.port})
        assert manual.status_code == 409 and "正被 老化任务" in manual.text

        # 同一个资源不能同时给两个老化通道用（哪怕是不同任务）
        other_job = create_job(api, script_id, name="第二个老化")
        refused = api.post(f"/api/aging/jobs/{other_job}/channels/1/start")
        assert refused.status_code == 409
        assert "每个通道要用自己的串口/设备" in refused.text and "资源老化」通道 1" in refused.text

        # 停掉老化通道后资源放开了
        assert api.post(f"/api/aging/jobs/{job_id}/channels/1/stop").status_code == 200
        wait_until(lambda: channel(api, job_id, 1)["status"] == "STOPPED", timeout=30)
        wait_until(lambda: app_module.aging_manager.occupied_resources() == {}, timeout=10)
        scan = api.post("/api/test-runs/scan", json={"sn": "SN-RES-0001", "script_id": script_id}).json()
        assert scan["can_start"] is True
        assert api.post(f"/api/protocols/{comm}/test", json={"config": {"host": "127.0.0.1", "port": device.port}}).status_code == 200
    finally:
        device.close()


def test_concurrent_channel_starts_on_same_device_refuse_the_second(api: TestClient) -> None:
    """两个通道映射到同一个独占设备时并发启动（审阅 B5）：资源检查与登记在同一把锁里，后到的 409。

    以前检查与登记之间隔着 spec 组装和写事务，并发毫秒级窗口里两个通道都能通过检查、
    各自拉起子进程去抢同一个串口/设备，出现难以理解的打开失败轮次。
    """
    device = EchoDevice()
    try:
        comm = make_tcp_comm(api, device.port)
        created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("并发启动流程", comm)})
        job_id = create_job(api, created.json()["id"], channels=2, name="并发启动")
        barrier = threading.Barrier(2)
        statuses: dict[int, int] = {}

        def launch(channel_no: int) -> None:
            barrier.wait()
            statuses[channel_no] = api.post(f"/api/aging/jobs/{job_id}/channels/{channel_no}/start").status_code

        threads = [threading.Thread(target=launch, args=(no,)) for no in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(statuses.values()) == [200, 409], statuses
        running = [no for no in (1, 2) if channel(api, job_id, no)["status"] == "RUNNING"]
        assert len(running) == 1
        # 收尾：把启动成功的通道停掉，设备让出来
        assert api.post(f"/api/aging/jobs/{job_id}/channels/{running[0]}/stop").status_code == 200
        wait_until(lambda: channel(api, job_id, running[0])["status"] == "STOPPED", timeout=30)
        wait_until(lambda: app_module.aging_manager.occupied_resources() == {}, timeout=10)
    finally:
        device.close()


def test_production_run_blocks_aging_and_releases_when_finished(api: TestClient) -> None:
    device = EchoDevice()
    try:
        comm = make_tcp_comm(api, device.port)
        created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("设备应答流程", comm)})
        script_id = created.json()["id"]
        job_id = create_job(api, script_id)
        resource = f"tcp:127.0.0.1:{device.port}"

        # 暂停在断点上的调试运行一直占着设备
        api.post("/api/test-runs/scan", json={"sn": "SN-RES-0002", "script_id": script_id})
        started = api.post("/api/test-runs", json={"sn": "SN-RES-0002", "script_id": script_id, "debug": {"breakpoints": ["ping"]}})
        assert started.status_code == 201, started.text
        run_id = started.json()["id"]
        wait_until(lambda: (api.get(f"/api/test-runs/{run_id}").json()["debug"] or {}).get("paused"), timeout=20)
        assert RESOURCES.holder(resource) == "单步调试（SN SN-RES-0002）"
        refused = api.post(f"/api/aging/jobs/{job_id}/channels/1/start")
        assert refused.status_code == 409 and "正被 单步调试（SN SN-RES-0002） 使用" in refused.text

        # 调试结束：占用放开
        assert api.post(f"/api/test-runs/{run_id}/debug", json={"command": "stop"}).status_code == 200
        wait_until(lambda: RESOURCES.holder(resource) is None, timeout=20)
        assert api.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 200
        wait_until(lambda: channel(api, job_id, 1)["cycle_count"] >= 1, timeout=60)

        # 这回换成老化占着：生产测试起不来；老化停了以后正式测试能跑完，占用随之释放
        scan = api.post("/api/test-runs/scan", json={"sn": "SN-RES-0003", "script_id": script_id}).json()
        assert scan["can_start"] is False
        assert api.post(f"/api/aging/jobs/{job_id}/channels/1/stop").status_code == 200
        wait_until(lambda: channel(api, job_id, 1)["status"] == "STOPPED", timeout=30)
        wait_until(lambda: app_module.aging_manager.occupied_resources() == {}, timeout=10)
        assert api.post("/api/test-runs", json={"sn": "SN-RES-0003", "script_id": script_id}).status_code == 201
        wait_until(lambda: api.get("/api/reports?sn=SN-RES-0003").json()["total"] == 1, timeout=30)
        wait_until(lambda: RESOURCES.holder(resource) is None, timeout=20)
        assert RESOURCES.holder(resource) is None
    finally:
        device.close()


def test_simulator_is_not_an_exclusive_resource(api: TestClient) -> None:
    """内置仿真器谁都能同时用：生产测试和老化通道各跑各的，不互相拦。"""
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": simulator_flow("仿真流程")})
    script_id = created.json()["id"]
    job_id = create_job(api, script_id)
    second = create_job(api, script_id, name="仿真老化 2")
    assert api.post(f"/api/aging/jobs/{job_id}/start-all").status_code == 200
    assert api.post(f"/api/aging/jobs/{second}/start-all").status_code == 200
    scan = api.post("/api/test-runs/scan", json={"sn": "SN-RES-0004", "script_id": script_id}).json()
    assert scan["can_start"] is True
    assert resource_key("simulator", {}) is None
    assert resource_key("carvera", {"transport": "simulator"}) is None
    assert api.post(f"/api/aging/jobs/{job_id}/stop-all").status_code == 200
    assert api.post(f"/api/aging/jobs/{second}/stop-all").status_code == 200


def test_resource_key_normalises_names():
    assert resource_key("serial", {"port": "com5"}) == resource_key("serial", {"port": "\\\\.\\COM5"})
    assert resource_key("serial", {"port": "/dev/ttyUSB0"}) == "serial:TTYUSB0"
    assert resource_key("carvera", {"transport": "serial", "port": "COM9"}) == "serial:COM9"
    assert resource_key("carvera", {"transport": "tcp", "host": "192.168.4.1", "tcp_port": 2222}) == "tcp:192.168.4.1:2222"
    assert resource_key("wifi", {"host": "192.168.4.1", "port": 8080}) == "tcp:192.168.4.1:8080"
    assert resource_key("modbus", {"mode": "rtu", "serial_port": "COM3"}) == "serial:COM3"
    assert resource_key("modbus", {"mode": "tcp", "host": "10.0.0.5", "port": 502}) == "tcp:10.0.0.5:502"
    assert resource_key("can", {"interface": "PCAN", "channel": "PCAN_USBBUS1"}) == "can:pcan:pcan_usbbus1"
    assert resource_key("bluetooth", {"address": "aa:bb:cc:dd:ee:ff"}) == "ble:AA:BB:CC:DD:EE:FF"
    assert resource_key("mqtt", {"host": "127.0.0.1", "port": 1883, "client_id": "a"}) == "mqtt:127.0.0.1:1883/a"
    assert resource_key("mqtt", {"host": "127.0.0.1", "port": 1883, "client_id": "b"}) != "mqtt:127.0.0.1:1883/a"
    assert resource_key("jlink", {}) == "jlink:local"
    assert resource_key("serial", {"port": ""}) is None and resource_key("tcp", {"host": "", "port": 1}) is None


def test_registry_is_all_or_nothing():
    RESOURCES.reset()
    assert RESOURCES.bind("a", "甲", ["serial:COM3", "tcp:h:1"]) is None
    assert RESOURCES.holder("serial:COM3") == "甲"
    assert RESOURCES.bind("b", "乙", ["serial:COM4", "serial:COM3"]) == "甲"
    assert RESOURCES.holder("serial:COM4") is None, "部分占用时不该占住任何一个"
    assert RESOURCES.bind("a", "甲", ["serial:COM4"]) is None  # 同一个占用者可以扩充
    RESOURCES.release("a")
    assert RESOURCES.holder("serial:COM3") is None and RESOURCES.holder("serial:COM4") is None
    RESOURCES.release("a")  # 重复释放安全


# ---------- 通讯项删除与老化任务 ----------


def test_comm_item_used_by_aging_job_cannot_be_deleted(api: TestClient) -> None:
    comm = make_tcp_comm(api, free_port())
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("老化用流程", comm)})
    job_id = create_job(api, created.json()["id"])
    # 流程还启用着：先被“流程引用”拦下（原有规则）
    refused = api.delete(f"/api/protocols/{comm}")
    assert refused.status_code == 409 and refused.json()["detail"]["scripts"] == ["老化用流程"]
    # 流程停用后：老化任务存的是建任务时的流程快照，照样引用这个通讯项，仍然不能删
    assert api.delete(f"/api/scripts/{created.json()['id']}").status_code == 200
    refused = api.delete(f"/api/protocols/{comm}")
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert "老化任务" in detail["message"] and detail["aging_jobs"] == ["资源老化"]
    # 任务删掉以后才能删通讯项
    assert api.delete(f"/api/aging/jobs/{job_id}").status_code == 200
    assert api.delete(f"/api/protocols/{comm}").status_code == 200

    # 通道的通讯项映射指向它的也算引用
    flow_comm = make_tcp_comm(api, free_port(), "流程用")
    mapped = make_tcp_comm(api, free_port(), "通道顶替用")
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("映射流程", flow_comm)})
    job_id = create_job(api, created.json()["id"], name="映射老化")
    assert api.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {flow_comm: mapped}}).status_code == 200
    assert api.delete(f"/api/protocols/{mapped}").status_code == 409

    # 通道自己另选的流程（设置时固化的快照）里用到它的也算引用
    channel_comm = make_tcp_comm(api, free_port(), "通道流程用")
    created = api.post("/api/scripts", headers={"X-Change-Note": "Regression: test_resource_conflicts"}, json={"definition": tcp_flow("通道流程", channel_comm)})
    other = created.json()["id"]
    job_id = create_job(api, other, name="通道流程老化")
    assert api.put(f"/api/aging/jobs/{job_id}/channels/1/script", json={"script_id": other}).status_code == 200
    # 原流程删掉也不影响：通道存的是快照，照样引用这个通讯项
    assert api.delete(f"/api/scripts/{other}").status_code == 200
    refused = api.delete(f"/api/protocols/{channel_comm}")
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["aging_jobs"] == ["通道流程老化"]


# ---------- TCP 重连 ----------


def test_tcp_protocol_reconnects_after_peer_closes():
    device = EchoDevice(close_after_reply=True)
    try:
        protocol = TcpProtocol({"host": "127.0.0.1", "port": device.port, "timeout_ms": 1500})
        assert protocol.request("PING") == "OK1"
        # 设备每条应答后断开：下一条指令自动重连，不用手动重建协议对象
        assert protocol.request("PING") == "OK2"
        assert protocol.request("PING") == "OK3"
        assert device.connections == 3
    finally:
        device.close()


def test_tcp_protocol_recovers_after_device_restart():
    device = EchoDevice()
    protocol = TcpProtocol({"host": "127.0.0.1", "port": device.port, "timeout_ms": 800})
    try:
        assert protocol.request("PING") == "OK1"
        # 设备断电重启：连接没了，发出去的指令失败一次；设备回来后自动重连成功
        device.close()
        device.join(timeout=5)
        with pytest.raises(ProtocolError):
            protocol.request("PING")
        assert protocol.connected is False
        revived = EchoDevice()
        try:
            protocol.config["port"] = revived.port  # 重启后端口变了（模拟 DHCP/服务重新监听）
            assert protocol.request("PING") == "OK1"
        finally:
            revived.close()
    finally:
        device.close()


# ---------- 老化通道：连接跨轮保持 ----------


class _FakeProtocol:
    """记录连接打开/关闭次数与请求数的假协议；全局第 2 次请求模拟设备掉线。"""

    instances: list["_FakeProtocol"] = []
    total = 0

    def __init__(self):
        self.opens = 0
        self.closes = 0
        self.requests = 0
        self.instances.append(self)

    def connect(self) -> None:
        self.opens += 1

    def close(self) -> None:
        self.closes += 1

    def request(self, data, encoding=None, timeout_ms=1000, options=None):
        self.requests += 1
        _FakeProtocol.total += 1
        if _FakeProtocol.total == 2:
            raise ProtocolError("模拟掉线")
        return "OK"


def test_aging_worker_keeps_connections_across_pass_cycles_and_reconnects_after_failure(monkeypatch) -> None:
    monkeypatch.setattr(aging_worker, "create_protocol", lambda protocol, config: _FakeProtocol())
    _FakeProtocol.instances.clear()
    _FakeProtocol.total = 0
    step = {
        "id": "ping", "name": "设备应答", "protocol": "tcp", "comm": "dev", "timeout_ms": 2000, "retries": 0,
        "on_fail": "stop", "actions": [
            {"type": "request", "data": "PING", "save_as": "reply"},
            {"type": "assert", "actual": "${reply}", "operator": "contains", "expected": "OK"},
        ],
    }
    spec = {
        "job_id": "aging_x", "channel_no": 1, "sn": "", "steps": [step], "comm_items": {"dev": {"protocol": "tcp", "config": {}}},
        "settings": {"interval_s": 1, "duration_s": 0, "max_cycles": 4, "fail_policy": "continue", "fail_limit": 0},
        "metrics": [], "start_cycle": 1,
    }
    # 第 1 轮通过：连接保持；第 2 轮失败：连接被关掉；第 3、4 轮通过：用重新建立的连接
    result = aging_worker.run_channel(lambda message: None, lambda: False, spec)
    assert result["status"] == "FAIL" and result["fail_count"] == 1 and result["pass_count"] == 3
    assert len(_FakeProtocol.instances) == 2, "失败后应重建连接"
    first, second = _FakeProtocol.instances
    assert first.requests == 2 and first.closes == 1
    assert second.requests == 2 and second.closes == 1  # 通道结束时统一释放


def test_aging_worker_releases_connections_when_parent_disappears(monkeypatch) -> None:
    """服务端退出（管道断开）：子进程结束前必须把串口/设备连接放开。"""
    monkeypatch.setattr(aging_worker, "create_protocol", lambda protocol, config: _FakeProtocol())
    _FakeProtocol.instances.clear()
    _FakeProtocol.total = 0
    step = {
        "id": "ping", "name": "设备应答", "protocol": "tcp", "comm": "dev", "timeout_ms": 2000, "retries": 0,
        "on_fail": "stop", "actions": [{"type": "request", "data": "PING", "save_as": "reply"}],
    }
    spec = {
        "job_id": "aging_x", "channel_no": 1, "sn": "", "steps": [step], "comm_items": {"dev": {"protocol": "tcp", "config": {}}},
        "settings": {"interval_s": 1, "duration_s": 0, "max_cycles": 0, "fail_policy": "continue", "fail_limit": 0},
        "metrics": [], "start_cycle": 1,
    }

    def send(message) -> None:
        # 第一轮照常开始、用上连接；轮次结果上报时才发现服务端已经没了
        if message.get("t") == "cycle":
            raise _ParentGone("服务端已断开")

    with pytest.raises(_ParentGone):
        aging_worker.run_channel(send, lambda: False, spec)
    assert len(_FakeProtocol.instances) == 1
    assert _FakeProtocol.instances[0].requests == 1 and _FakeProtocol.instances[0].closes == 1



# ---------- 轮次记录：保留期清理与流式导出 ----------


def _seed_cycles(database: Database, job_id: str = "aging_seed") -> None:
    now = utc_time_before_days(0)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aging_jobs(id, name, product_model, script_id, script_version, script_name, steps_json, "
            "variables_json, config_json, operator, created_at) VALUES (?, '清理老化', 'P', 1, 1, '流程', '[]', '{}', "
            "'{\"metrics\": [\"v\"]}', 'admin', ?)", (job_id, now),
        )
        connection.execute("INSERT INTO aging_channels(job_id, channel_no) VALUES (?, 1)", (job_id,))
        for index in range(1, 41):
            status = "FAIL" if index % 10 == 0 else "PASS"
            age = 40 if index <= 20 else 1
            connection.execute(
                "INSERT INTO aging_cycles(job_id, channel_no, cycle_no, sn, status, started_at, duration_ms, message, "
                "values_json) VALUES (?, 1, ?, 'SN-1', ?, ?, 100, 'msg', ?)",
                (job_id, index, status, utc_time_before_days(age), json.dumps({"v": index})),
            )


def test_purge_cycles_removes_old_pass_rows_but_keeps_failures(api: TestClient) -> None:
    database = app_module.database
    _seed_cycles(database)
    assert database.one("SELECT COUNT(*) AS count FROM aging_cycles")["count"] == 40
    removed = app_module.aging_manager.purge_cycles(30)
    assert removed == 18  # 20 条旧的里 2 条是失败轮次，保留
    left = database.all("SELECT status, COUNT(*) AS count FROM aging_cycles GROUP BY status")
    assert {row["status"]: row["count"] for row in left} == {"PASS": 18, "FAIL": 4}
    assert app_module.aging_manager.purge_cycles(0) == 0  # 0 = 不清理


def test_maintenance_purges_cycles_and_backs_up(api: TestClient) -> None:
    database = app_module.database
    _seed_cycles(database)
    database.save_setting("aging_keep_days", 7)
    database.save_setting("backup_interval_hours", 1)
    result = app_module.maintenance.run_once()
    assert result["cycles"] == 18 and result["errors"] == []
    assert result["backup"] and result["backup"]["auto"] is True
    # 没到间隔：再跑一次不再备份
    assert app_module.maintenance.run_once()["backup"] is None
    manual = api.post("/api/maintenance/purge")
    assert manual.status_code == 200 and manual.json()["cycles"] == 0
    assert api.get("/api/backup").json()[0]["auto"] is True


def test_cycles_csv_streams_and_filters(api: TestClient) -> None:
    _seed_cycles(app_module.database)
    exported = api.get("/api/aging/jobs/aging_seed/export")
    assert exported.status_code == 200
    assert exported.text.startswith("\ufeff通道,SN,轮次,状态,开始时间,耗时(ms),消息,v\r\n")
    lines = exported.text.strip("\ufeff").splitlines()
    assert len(lines) == 41
    assert lines[1].split(",")[2] == "1" and lines[1].endswith(",1")  # 轮次 1，监控变量 v=1
    failed_only = api.get("/api/aging/jobs/aging_seed/export?status=FAIL")
    assert len(failed_only.text.strip("\ufeff").splitlines()) == 5
    cycles = api.get("/api/aging/jobs/aging_seed/channels/1/cycles?limit=10&offset=10").json()
    assert cycles["total"] == 40 and cycles["failed"] == 4 and len(cycles["items"]) == 10
    assert cycles["items"][0]["cycle_no"] == 30


# ---------- 备份与恢复 ----------


def test_backup_list_download_delete_and_rotation(api: TestClient, tmp_path) -> None:
    data_dir = app_module.database.path.parent
    (data_dir / "firmware" / "v1").mkdir(parents=True)
    (data_dir / "firmware" / "firmware.json").write_text("[]", encoding="utf-8")
    (data_dir / "firmware" / "v1" / "app.bin").write_bytes(b"\x01\x02\x03")
    app_module.database.save_setting("station_id", "STATION-BACKUP")

    created = api.post("/api/backup")
    assert created.status_code == 201, created.text
    info = created.json()
    assert info["name"].startswith("testsystem-") and info["auto"] is False
    assert info["firmware_files"] == 2 and info["db_bytes"] > 0 and info["created_at"]
    listed = api.get("/api/backup").json()
    assert [item["name"] for item in listed] == [info["name"]]
    downloaded = api.get(f"/api/backup/{info['name']}/download")
    assert downloaded.status_code == 200 and downloaded.content[:2] == b"PK"
    # 路径穿越的名字被拒绝；不存在的文件 404
    assert api.get("/api/backup/..%2F..%2Ftestsystem.db/download").status_code in {404, 400}
    assert api.get("/api/backup/testsystem-20200101-000000.zip/download").status_code == 404
    assert api.delete(f"/api/backup/{info['name']}").status_code == 200
    assert api.get("/api/backup").json() == []
    assert not list((data_dir / "backups").glob("*.zip"))

    # 自动备份按份数轮换，手动备份不动
    backups = app_module.backups
    backups.create(auto=True)
    backups.create(auto=True)  # 同一秒内再建一份：文件名加序号，不会覆盖前一份
    backups.create()
    backups.create(auto=True)
    listed = backups.list()
    assert len(listed) == 4
    removed = backups.prune(2)
    assert removed == 1, "只保留 2 份自动备份，第 3 份被清掉；手动备份不动"
    assert sorted(item["auto"] for item in backups.list()) == [False, True, True]
    assert backups.latest_auto_time() is not None
    # 没到间隔不备份；到了就备（间隔 0 = 每次都备）
    assert backups.auto_backup_if_due(interval_hours=24, keep=5) is None
    due = backups.auto_backup_if_due(interval_hours=0, keep=5)
    assert due is not None and due["auto"] is True
    # 备份里的库确实带着当前数据
    restored_dir = tmp_path / "restored"
    restored_dir.mkdir()
    (data_dir / "testsystem.pid").unlink(missing_ok=True)
    restore_backup(manager_path(backups, due["name"]), restored_dir)
    assert Database(restored_dir / "testsystem.db").setting("station_id") == "STATION-BACKUP"
    assert (restored_dir / "firmware" / "v1" / "app.bin").read_bytes() == b""


def test_restore_backup_roundtrip_and_guards(tmp_path) -> None:
    data_dir = tmp_path / "data"
    database = Database(data_dir / "testsystem.db")
    database.initialize()
    database.save_setting("station_id", "STATION-ORIG")
    manager = BackupManager(database)
    archive = manager.path(manager.create()["name"])

    # 服务在运行（PID 文件指向一个活着的进程）时拒绝恢复
    (data_dir / "testsystem.pid").write_text(str(os.getpid()), encoding="utf-8")
    with pytest.raises(BackupError, match="正在运行"):
        restore_backup(archive, data_dir)
    (data_dir / "testsystem.pid").unlink()

    database.save_setting("station_id", "STATION-CHANGED")
    result = restore_backup(archive, data_dir)
    assert result["restored_from"] == archive.name
    assert Database(data_dir / "testsystem.db").setting("station_id") == "STATION-ORIG"
    assert Path(result["previous_data"]).is_dir() and list(Path(result["previous_data"]).glob("testsystem.db"))

    with pytest.raises(BackupError, match="不存在"):
        restore_backup(tmp_path / "nope.zip", data_dir)
    (tmp_path / "bad.zip").write_bytes(b"not a zip")
    with pytest.raises(BackupError, match="损坏"):
        restore_backup(tmp_path / "bad.zip", data_dir)
    (tmp_path / "empty.zip").write_bytes(_zip_without_db())
    with pytest.raises(BackupError, match="不是本系统"):
        restore_backup(tmp_path / "empty.zip", data_dir)


def test_concurrent_backup_creates_do_not_collide(tmp_path) -> None:
    """同一秒并发建备份（审阅 B4）：.partial 临时名带随机后缀，Windows 上不再互相踩出 PermissionError。"""
    data_dir = tmp_path / "data"
    database = Database(data_dir / "testsystem.db")
    database.initialize()
    database.save_setting("station_id", "STATION-CONC")
    manager = BackupManager(database)
    barrier = threading.Barrier(4)
    created: list[str] = []
    errors: list[Exception] = []

    def worker() -> None:
        barrier.wait()
        try:
            created.append(manager.create()["name"])
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], errors
    assert len(set(created)) == 4, "同一秒的四份备份都成功且互不覆盖"
    assert sorted(item["name"] for item in manager.list()) == sorted(created)


def manager_path(manager: BackupManager, name: str) -> Path:
    return manager.path(name)


def _zip_without_db() -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "hello")
    return buffer.getvalue()


# ---------- 老库迁移 ----------


def test_initialize_is_idempotent_and_backfills_only_empty_rows(tmp_path) -> None:
    database = Database(tmp_path / "migrate.db")
    database.initialize()
    # 老库：一行 test_items 没有 node_id/path（升级前写入的数据）
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO products(sn, product_model, first_seen_at) VALUES ('SN-M-1', 'DEMO-100', '2026-01-01T00:00:00.000Z')"
        )
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
            "operator, status, started_at, finished_at) VALUES ('run_m', 'SN-M-1', 'DEMO-100', 1, 1, '{}', 'S', 'op', "
            "'PASS', '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:01.000Z')"
        )
        connection.execute(
            "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, status) "
            "VALUES ('run_m', 'step_b', NULL, 'kept-path', 'B', 1, 'PASS')"
        )
    # 再初始化两次：只补空值，已有的 path 不被覆盖
    database.initialize()
    database.initialize()
    row = database.one("SELECT node_id, path FROM test_items WHERE run_id = 'run_m'")
    assert (row["node_id"], row["path"]) == ("step_b", "kept-path")

    # 升级后的库与全新建的库结构一致
    fresh = Database(tmp_path / "fresh.db")
    fresh.initialize()
    def columns(db: Database) -> dict[str, list[tuple]]:
        with db.session() as connection:
            return {
                table: sorted((row["name"], row["type"], row["notnull"]) for row in connection.execute(f"PRAGMA table_info({table})"))
                for table in ("reports", "audit_logs", "test_items", "aging_cycles", "users", "protocol_configs")
            }
    assert columns(database) == columns(fresh)


def test_old_reports_table_gets_recycle_bin_columns(tmp_path) -> None:
    """老版本的 reports 表（没有回收站列）启动时自动补列。"""
    database = Database(tmp_path / "old-reports.db")
    database.initialize()
    with database.session() as connection:
        # 看板统计的覆盖索引建在 deleted_at 上：老库没有这一列，自然也不会有这个索引，先删掉才能删列
        connection.execute("DROP INDEX idx_reports_deleted_finished")
        connection.execute("ALTER TABLE reports DROP COLUMN deleted_at")
        connection.execute("ALTER TABLE reports DROP COLUMN deleted_by")
    database.initialize()
    with database.session() as connection:
        names = {row["name"] for row in connection.execute("PRAGMA table_info(reports)")}
        indexes = {row["name"] for row in connection.execute("PRAGMA index_list(reports)")}
    assert {"deleted_at", "deleted_by"} <= names
    assert "idx_reports_deleted_finished" in indexes
