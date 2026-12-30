"""老化通道按通道选连接方式（USB 直连 / 串口 COM / IP），共用任务默认流程。"""

from __future__ import annotations

import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.aging import CHANNEL_ENDPOINT_KEY
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "aging-endpoint-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    RESOURCES.reset()
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    app_module.aging_manager.shutdown()
    RESOURCES.reset()


def make_flow(admin: TestClient, protocol: str, name: str) -> int:
    definition = {
        "schema_version": 1, "name": name, "product_model": "AGING-EP", "variables": {},
        "steps": [{
            "id": "check", "name": "通讯检查", "protocol": protocol, "timeout_ms": 3000, "retries": 0,
            "on_fail": "stop", "actions": [
                {"type": "request", "data": "PING", "save_as": "reply"},
            ],
        }],
    }
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_aging_endpoint"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def make_job(admin: TestClient, script_id: int, channels: int = 3, **config) -> dict:
    created = admin.post("/api/aging/jobs", json={
        "name": "多方式老化", "script_id": script_id, "channels": channels,
        "config": {"scan_mode": False, "interval_s": 1, "max_cycles": 1, **config},
    })
    assert created.status_code == 201, created.text
    return created.json()


def put_endpoint(admin: TestClient, job_id: str, no: int, payload: dict):
    return admin.put(f"/api/aging/jobs/{job_id}/channels/{no}/endpoint", json=payload)


def resolve_channel_steps(job_id: str, no: int) -> tuple[list[dict], dict[str, dict]]:
    manager = app_module.aging_manager
    job = manager._job_row(job_id)
    channel = manager._channel_row(job_id, no)
    return manager._channel_steps(job, channel)


def test_carvera_channels_pick_usb_serial_or_ip_on_shared_flow(admin: TestClient, monkeypatch) -> None:
    script_id = make_flow(admin, "carvera", "Carvera 共用老化流程")
    job = make_job(admin, script_id, channels=3, scan_mode=True)
    job_id = job["id"]
    steps_before = admin.get(f"/api/aging/jobs/{job_id}").json()["steps"]

    r1 = put_endpoint(admin, job_id, 1, {"mode": "serial", "port": "COM21"})
    assert r1.status_code == 200, r1.text
    r2 = put_endpoint(admin, job_id, 2, {"mode": "tcp", "host": "192.168.10.22"})
    assert r2.status_code == 200, r2.text
    r3 = put_endpoint(admin, job_id, 3, {"mode": "usb", "usb_serial": "USB-SN-003"})
    assert r3.status_code == 200, r3.text

    latest = r3.json()
    assert [item["endpoint"]["mode"] for item in latest["channels"]] == ["serial", "tcp", "usb"]
    assert all(not item["flow"]["custom"] for item in latest["channels"])
    assert latest["channels"][1]["endpoint"]["tcp_port"] == 2222

    bound = admin.post(f"/api/aging/jobs/{job_id}/channels/1/sn", json={"sn": "SN-AGING-EP001"})
    assert bound.status_code == 200, bound.text

    fake_ports = [
        {"device": "COM5", "description": "MakeraZ1 (COM5)", "hwid": "USB VID_303A"},
        {"device": "COM21", "description": "MakeraZ1 (COM21)", "hwid": "USB VID_303A"},
    ]
    from testsystem import serial_ports

    monkeypatch.setattr(serial_ports, "list_serial_ports", lambda: fake_ports)
    steps1, items1 = resolve_channel_steps(job_id, 1)
    assert len(items1) == 1 and CHANNEL_ENDPOINT_KEY in items1
    item1 = items1[CHANNEL_ENDPOINT_KEY]
    assert item1["protocol"] == "carvera"
    assert item1["config"]["transport"] == "serial" and item1["config"]["port"] == "COM21"
    assert item1["config"]["expected_sn"] == "SN-AGING-EP001"
    assert all(step["comm"] == CHANNEL_ENDPOINT_KEY and step["protocol"] == "carvera" for step in steps1)

    _s2, items2 = resolve_channel_steps(job_id, 2)
    cfg2 = items2[CHANNEL_ENDPOINT_KEY]["config"]
    assert cfg2["transport"] == "tcp" and cfg2["host"] == "192.168.10.22" and cfg2["tcp_port"] == 2222

    _s3, items3 = resolve_channel_steps(job_id, 3)
    cfg3 = items3[CHANNEL_ENDPOINT_KEY]["config"]
    assert cfg3["transport"] == "usb" and cfg3["usb_serial"] == "USB-SN-003"

    from testsystem.comm_resources import resource_key

    assert len({resource_key(item["protocol"], item["config"]) for item in (items1[CHANNEL_ENDPOINT_KEY], items2[CHANNEL_ENDPOINT_KEY], items3[CHANNEL_ENDPOINT_KEY])}) == 3
    assert admin.get(f"/api/aging/jobs/{job_id}").json()["steps"] == steps_before

    cleared = put_endpoint(admin, job_id, 2, {"mode": ""})
    assert cleared.status_code == 200 and cleared.json()["channels"][1]["endpoint"] == {}


def test_endpoint_validation_and_simulator_or_serial_flow_limits(admin: TestClient) -> None:
    carvera_job = make_job(admin, make_flow(admin, "carvera", "Carvera 参数校验"), channels=1)["id"]
    assert put_endpoint(admin, carvera_job, 1, {"mode": "serial", "port": ""}).status_code == 422
    assert put_endpoint(admin, carvera_job, 1, {"mode": "tcp", "host": " "}).status_code == 422
    assert put_endpoint(admin, carvera_job, 1, {"mode": "tcp", "host": "10.0.0.2", "tcp_port": True}).status_code == 422
    assert put_endpoint(admin, carvera_job, 1, {"mode": "bad"}).status_code == 422

    sim_job = make_job(admin, make_flow(admin, "simulator", "仿真流程"), channels=1)["id"]
    assert put_endpoint(admin, sim_job, 1, {"mode": "serial", "port": "COM9"}).status_code == 422
    usb_on_sim = put_endpoint(admin, sim_job, 1, {"mode": "usb"})
    assert usb_on_sim.status_code == 422 and "USB 直连" in usb_on_sim.json()["detail"]

    serial_job = make_job(admin, make_flow(admin, "serial", "通用串口流程"), channels=1)["id"]
    assert put_endpoint(admin, serial_job, 1, {"mode": "usb"}).status_code == 422
    assert put_endpoint(admin, serial_job, 1, {"mode": "tcp", "host": "10.0.0.8", "tcp_port": 6000}).status_code == 200
    omitted_port = put_endpoint(admin, serial_job, 1, {"mode": "tcp", "host": "10.0.0.8"})
    assert omitted_port.status_code == 200 and omitted_port.json()["channels"][0]["endpoint"]["tcp_port"] == 2222


def test_endpoint_running_and_concurrent_status_guards(admin: TestClient, monkeypatch) -> None:
    job_id = make_job(admin, make_flow(admin, "carvera", "并发守卫"), channels=1)["id"]
    assert put_endpoint(admin, job_id, 1, {"mode": "serial", "port": "COM31"}).status_code == 200

    manager = app_module.aging_manager
    original_clean = manager._clean_endpoint

    def clean_then_flip(job, channel, endpoint):
        cleaned = original_clean(job, channel, endpoint)
        manager.db.execute("UPDATE aging_channels SET status = 'RUNNING' WHERE job_id = ? AND channel_no = 1", (job_id,))
        return cleaned

    monkeypatch.setattr(manager, "_clean_endpoint", clean_then_flip)
    conflict = put_endpoint(admin, job_id, 1, {"mode": "serial", "port": "COM32"})
    assert conflict.status_code == 409
    row = manager.db.one("SELECT endpoint_json FROM aging_channels WHERE job_id = ? AND channel_no = 1", (job_id,))
    assert "COM31" in row["endpoint_json"] and "COM32" not in row["endpoint_json"]
    manager.db.execute("UPDATE aging_channels SET status = 'IDLE' WHERE job_id = ? AND channel_no = 1", (job_id,))


class _TcpEchoServer(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.port = self.server.getsockname()[1]
        self.stopped = threading.Event()
        self.requests = 0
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
            try:
                with client:
                    client.settimeout(0.2)
                    while not self.stopped.is_set():
                        try:
                            data = client.recv(1024)
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        if not data:
                            break
                        self.requests += 1
                        client.sendall(b"OK")
            except OSError:
                pass

    def close(self) -> None:
        self.stopped.set()
        self.server.close()


def test_generic_serial_flow_channel_runs_over_ip_tcp_in_subprocess(admin: TestClient) -> None:
    device = _TcpEchoServer()
    try:
        script_id = make_flow(admin, "serial", "串口流程走 IP")
        job = make_job(admin, script_id, channels=2, max_cycles=2)
        job_id = job["id"]
        assert put_endpoint(admin, job_id, 1, {"mode": "tcp", "host": "127.0.0.1", "tcp_port": device.port}).status_code == 200
        assert put_endpoint(admin, job_id, 2, {"mode": "tcp", "host": "127.0.0.1", "tcp_port": device.port}).status_code == 200

        started = admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
        assert started.status_code == 200, started.text

        refused = admin.post(f"/api/aging/jobs/{job_id}/channels/2/start")
        assert refused.status_code == 409 and "正被" in refused.json()["detail"]

        deadline = time.monotonic() + 60
        channel = None
        while time.monotonic() < deadline:
            detail = admin.get(f"/api/aging/jobs/{job_id}").json()
            channel = next(item for item in detail["channels"] if item["channel_no"] == 1)
            if channel["status"] != "RUNNING" and not channel["running"] and not channel["pending"]:
                break
            time.sleep(0.2)
        assert channel is not None and channel["status"] == "PASS", channel
        assert channel["cycle_count"] == 2 and device.requests >= 2
        assert channel["endpoint"] == {"mode": "tcp", "host": "127.0.0.1", "tcp_port": device.port}
    finally:
        device.close()
