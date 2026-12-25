# -*- coding: utf-8 -*-
"""串口自动识别（MakeraZ1）的单元测试：识别优先级、配置回退、错误提示与资源键。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import serial_ports
from testsystem.comm_resources import resource_key
from testsystem.database import Database


def fake_ports(monkeypatch: pytest.MonkeyPatch, ports: list[dict[str, str]]) -> None:
    """把串口枚举换成固定列表（不依赖本机真实串口/pyserial），USB 探测默认没有。"""
    monkeypatch.setattr(serial_ports, "list_serial_ports", lambda: list(ports))
    monkeypatch.setattr(serial_ports, "makera_usb_devices", lambda: [])


def test_detects_makera_by_description_or_hwid(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [
        {"device": "COM3", "description": "USB-SERIAL CH340 (COM3)", "hwid": "USB VID_1A86&PID_7523"},
        {"device": "COM6", "description": "MakeraZ1 (COM6)", "hwid": "USB VID_0483&PID_5740"},
    ])
    assert serial_ports.find_makera_port() == "COM6"
    assert serial_ports.resolve_carvera_port("")[0] == "COM6"
    # 显式填写的串口优先：多台 Makera 同时插上时不能被识别列表的第一台盖掉
    assert serial_ports.resolve_carvera_port("COM5") == ("COM5", "按配置使用 COM5")
    assert serial_ports.resolve_carvera_port("COM6") == ("COM6", "按配置使用 COM6")


def test_hwid_match_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [
        {"device": "COM7", "description": "USB Serial", "hwid": "USB\\VID_0483&PID_5740&MI_00 Makera"},
    ])
    assert serial_ports.find_makera_port() == "COM7"


def test_falls_back_to_configured_port_when_no_makera(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [
        {"device": "COM3", "description": "USB-SERIAL CH340 (COM3)", "hwid": "USB VID_1A86&PID_7523"},
    ])
    port, reason = serial_ports.resolve_carvera_port("COM5")
    assert (port, reason) == ("COM5", "按配置使用 COM5")
    # 显式配置时不做“唯一串口”兜底（避免悄悄换到扫码枪之类的串口）
    assert serial_ports.find_makera_port(allow_single_fallback=False) is None
    assert serial_ports.find_makera_port(allow_single_fallback=True) == "COM3"


def test_auto_without_detection_uses_single_port_or_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [{"device": "COM4", "description": "USB Serial", "hwid": ""}])
    # 配置留空 + 只有一个串口：按唯一串口自动使用
    assert serial_ports.resolve_carvera_port("")[0] == "COM4"
    assert serial_ports.resolve_carvera_port("auto")[0] == "COM4"
    # 多个串口又没有 Makera 标识：无法判断，交给用户配置
    fake_ports(monkeypatch, [
        {"device": "COM4", "description": "USB Serial", "hwid": ""},
        {"device": "COM8", "description": "USB Serial", "hwid": ""},
    ])
    port, reason = serial_ports.resolve_carvera_port("")
    assert port is None and "未识别到 MakeraZ1" in reason
    # 报错文本带本机串口列表，现场能看出插错口/没装驱动
    message = serial_ports.describe_serial_error()
    assert "COM4" in message and "COM8" in message


def test_no_ports_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [])
    assert serial_ports.resolve_carvera_port("")[0] is None
    assert "本机也没有可用串口" in serial_ports.describe_serial_error()


def test_resource_key_resolves_auto_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """自动配置解析到识别口；显式 COM 口按自己的资源键登记，互不混淆。"""
    fake_ports(monkeypatch, [{"device": "COM6", "description": "MakeraZ1", "hwid": ""}])
    assert resource_key("carvera", {"transport": "serial", "port": ""}) == "serial:COM6"
    assert resource_key("carvera", {"transport": "serial", "port": "COM5"}) == "serial:COM5"
    # 没识别到、配置留空：没有可登记的资源
    fake_ports(monkeypatch, [])
    assert resource_key("carvera", {"transport": "serial", "port": ""}) is None


def test_multiple_makera_ports_keep_explicit_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ports(monkeypatch, [
        {"device": "COM5", "description": "MakeraZ1 (COM5)", "hwid": "USB VID_303A&PID_4002"},
        {"device": "COM8", "description": "MakeraZ1 (COM8)", "hwid": "USB VID_303A&PID_4002"},
        {"device": "COM12", "description": "MakeraZ1 (COM12)", "hwid": "USB VID_303A&PID_4002"},
    ])
    assert serial_ports.resolve_carvera_port("COM8")[0] == "COM8"
    assert serial_ports.resolve_carvera_port("COM12")[0] == "COM12"
    assert serial_ports.resolve_carvera_port("")[0] == "COM5"
    assert serial_ports.resolve_carvera_port("auto")[0] == "COM5"


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "serial-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def admin_client() -> TestClient:
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    return client


def test_ports_endpoint_reports_detection(isolated_api: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """串口列表接口带上识别结果：页面据此显示“已识别 MakeraZ1”。"""
    fake_ports(monkeypatch, [{"device": "COM6", "description": "MakeraZ1 (COM6)", "hwid": "USB VID_0483&PID_5740"}])
    client = admin_client()
    payload = client.get("/api/manual/carvera/ports").json()
    assert payload["makera"] == "COM6"
    assert payload["auto_port"] == "COM6"
    assert [item["device"] for item in payload["ports"]] == ["COM6"]


def test_serial_ports_api_allowed_for_protocols_feature(isolated_api: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """通讯配置权限也能读串口列表（页面上要显示识别结果与端口），但其它手动控制接口仍不给。"""
    fake_ports(monkeypatch, [{"device": "COM6", "description": "MakeraZ1 (COM6)", "hwid": ""}])
    admin = admin_client()
    created = admin.post("/api/auth/users", json={
        "username": "proto_user", "display_name": "协议配置员", "role": "engineer",
        "password": "Passw0rd!", "features": ["protocols"],
    })
    assert created.status_code == 201, created.text
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "proto_user", "password": "Passw0rd!"})
    assert response.status_code == 200, response.text
    assert client.get("/api/manual/carvera/ports").status_code == 200
    # 连接/断开仍属手动控制
    assert client.post("/api/manual/carvera/connect", json={"transport": "simulator"}).status_code == 403


def test_manual_connect_resolves_empty_port_to_detected(isolated_api: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """手动控制允许串口留空：连接配置里直接落成识别到的 MakeraZ1 串口。"""
    fake_ports(monkeypatch, [{"device": "COM6", "description": "MakeraZ1 (COM6)", "hwid": ""}])
    payload = app_module.ManualConnectPayload(transport="serial", port="", baudrate=115200, timeout_ms=2000)
    config = app_module._manual_connect_config(payload)
    assert config["port"] == "COM6"
    assert "自动识别 MakeraZ1" in config["port_source"]
    # 识别不到、又没有配置时给出带串口列表的错误
    fake_ports(monkeypatch, [])
    payload = app_module.ManualConnectPayload(transport="serial", port="", baudrate=115200, timeout_ms=2000)
    with pytest.raises(app_module.HTTPException) as excinfo:
        app_module._manual_connect_config(payload)
    assert excinfo.value.status_code == 422 and "未检测到 MakeraZ1" in excinfo.value.detail


def test_usb_device_without_serial_explains_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """设备管理器里能看到 MakeraZ1 (USB)、但它不是串口（WinUSB/厂商自定义）时，提示要说清原因。"""
    fake_ports(monkeypatch, [])
    monkeypatch.setattr(serial_ports, "makera_usb_devices", lambda: [
        {"name": "MakeraZ1 (USB)", "device_id": "USB\VID_303A&PID_4002\123456", "service": "WinUSB"},
    ])
    message = serial_ports.describe_serial_error()
    assert "MakeraZ1 (USB)" in message and "不是 CDC 串口" in message
    snapshot = serial_ports.detection_snapshot()
    assert snapshot["makera"] is None
    assert snapshot["usb_devices"][0]["service"] == "WinUSB"
    assert snapshot["auto_port"] is None
