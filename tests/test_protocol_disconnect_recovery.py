# -*- coding: utf-8 -*-
"""各通讯协议断联/句柄清空回归：不泄漏 AttributeError 或裸驱动异常，统一为 ProtocolError 或自动重连恢复。"""
from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from testsystem import protocols as pm
from testsystem.protocols import (
    CanProtocol,
    CarveraProtocol,
    JLinkProtocol,
    ModbusProtocol,
    MqttProtocol,
    ProtocolError,
    SerialProtocol,
    TcpProtocol,
)


class _FakeSerialPort:
    instances: list[_FakeSerialPort] = []
    fail_open = False
    fail_reset_once = False

    def __init__(self, **kwargs: Any) -> None:
        if type(self).fail_open:
            raise OSError("port gone")
        self.kwargs = kwargs
        self.is_open = True
        self.written: list[bytes] = []
        self.fail_write = False
        type(self).instances.append(self)

    def write(self, data: bytes) -> int:
        if not self.is_open or self.fail_write:
            raise OSError("write failed")
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        if not self.is_open:
            raise OSError("flush failed")

    def read(self, size: int) -> bytes:
        if not self.is_open:
            raise OSError("read failed")
        return b""

    def reset_input_buffer(self) -> None:
        if type(self).fail_reset_once:
            type(self).fail_reset_once = False
            raise OSError("reset transient failure")

    def close(self) -> None:
        self.is_open = False


@pytest.fixture()
def fake_serial_module(monkeypatch: pytest.MonkeyPatch):
    _FakeSerialPort.instances = []
    _FakeSerialPort.fail_open = False
    _FakeSerialPort.fail_reset_once = False
    mod = types.ModuleType("serial")
    mod.Serial = _FakeSerialPort
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(SerialProtocol, "RECONNECT_DELAYS", (0.001, 0.001))
    monkeypatch.setattr(pm._CarveraSerialIO, "RECONNECT_DELAYS", (0.001, 0.001))
    return mod


def test_serial_protocol_none_handle_and_persistent_failure(fake_serial_module) -> None:
    p = SerialProtocol({"port": "COM9", "baudrate": 115200})
    p.connect()
    p.client = None  # 模拟句柄被外部清空但 connected 仍为 True
    p.send("PING")
    assert p.client.written == [b"PING"]

    p.client.fail_write = True
    _FakeSerialPort.fail_open = True
    with pytest.raises(ProtocolError, match="自动重连失败") as info:
        p.send("PING")
    assert not isinstance(info.value, AttributeError)

    _FakeSerialPort.fail_open = False
    p.client = None  # 重连失败后句柄为 None，设备回来后仍可恢复
    p.send("BACK")
    assert _FakeSerialPort.instances[-1].written[-1] == b"BACK"


def test_carvera_serial_none_handle_and_reset_oserror_retry(fake_serial_module) -> None:
    io = pm._CarveraSerialIO({"transport": "serial", "port": "COM9", "baudrate": 115200})
    io._serial = None
    io.write(b"\x86\x68hello")
    assert io._serial.written

    io._serial.is_open = False
    _FakeSerialPort.fail_open = True
    with pytest.raises(ProtocolError, match="自动重连失败"):
        io.write(b"x")
    assert io._serial is None

    _FakeSerialPort.fail_open = False
    _FakeSerialPort.fail_reset_once = True
    io.write(b"y")  # 首次重连 reset_input_buffer 抛 OSError，应继续重试而不是把裸 OSError 抛出去
    assert io._serial is not None and io._serial.is_open


class _FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.queue: list[bytes] = []
        self.closed = False
        self.timeout: float | None = None

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def sendall(self, data: bytes) -> None:
        if self.closed:
            raise OSError("closed socket")
        self.sent.append(bytes(data))

    def recv(self, size: int) -> bytes:
        if self.closed:
            raise OSError("closed socket")
        return self.queue.pop(0) if self.queue else b""

    def close(self) -> None:
        self.closed = True


def test_tcp_protocol_recovers_when_socket_dropped_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeSocket] = []

    def factory(*args: Any, **kwargs: Any) -> _FakeSocket:
        s = _FakeSocket()
        made.append(s)
        return s

    monkeypatch.setattr(pm.socket, "create_connection", factory)
    p = TcpProtocol({"host": "127.0.0.1", "port": 12345, "timeout_ms": 100})
    p.send("one")
    p.client = None
    p.send("two")
    assert made[-1].sent == [b"two"]

    made[-1].queue.append(b"")
    with pytest.raises(ProtocolError, match="对端已关闭"):
        p.receive(timeout_ms=100)
    assert p.client is None

    p.send("after-peer-close")
    assert made[-1].sent == [b"after-peer-close"]
    assert len(made) >= 3


def test_carvera_tcp_io_recovers_from_none_and_closed_read(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeSocket] = []

    def factory(*args: Any, **kwargs: Any) -> _FakeSocket:
        s = _FakeSocket()
        made.append(s)
        return s

    monkeypatch.setattr(pm.socket, "create_connection", factory)
    io = pm._CarveraTcpIO({"host": "127.0.0.1", "tcp_port": 2222, "timeout_ms": 200})
    io._socket = None
    io.write(b"frame1")
    assert made[-1].sent == [b"frame1"]

    with pytest.raises(ProtocolError, match="TCP"):
        io.read(0.05)  # 对端关闭（recv 返回 b""）
    assert io._socket is None

    io.write(b"frame2")  # 下次写直接重连新套接字
    assert made[-1].sent == [b"frame2"]
    io.close()
    with pytest.raises(ProtocolError, match="连接已断开"):
        io.write(b"never")


class _FakeCanError(Exception):
    pass


class _FakeCanBus:
    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.send_errors: list[Exception] = []
        self.recv_errors: list[Exception] = []
        self.shutdown_called = False

    def send(self, message: Any, timeout: float | None = None) -> None:
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.sent.append(message)

    def recv(self, timeout: float | None = None) -> Any:
        if getattr(self, "fail_all_recv", False):
            raise _FakeCanError("persistent recv failure")
        if self.recv_errors:
            raise self.recv_errors.pop(0)
        return None

    def shutdown(self) -> None:
        self.shutdown_called = True


def _install_fake_can(monkeypatch: pytest.MonkeyPatch, buses: list[_FakeCanBus], fail_bus: list[bool]) -> None:
    mod = types.ModuleType("can")

    class Msg:
        def __init__(self, **kwargs: Any) -> None:
            self.data = kwargs.get("data", b"")
            self.arbitration_id = kwargs.get("arbitration_id")

    mod.fail_recv_all = False

    def make_bus(**kwargs: Any) -> _FakeCanBus:
        if fail_bus and fail_bus[0]:
            raise _FakeCanError("PCAN device not present")
        bus = _FakeCanBus()
        bus.fail_all_recv = mod.fail_recv_all
        buses.append(bus)
        return bus

    mod.Bus = make_bus
    mod.Message = Msg
    monkeypatch.setitem(sys.modules, "can", mod)
    monkeypatch.setattr(CanProtocol, "RECONNECT_DELAYS", (0.001, 0.001))


def test_can_protocol_reconnects_on_non_oserror_bus_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    buses: list[_FakeCanBus] = []
    fail_bus = [False]
    _install_fake_can(monkeypatch, buses, fail_bus)

    p = CanProtocol({"interface": "pcan", "channel": "PCAN_USBBUS1"})
    p.connect()
    buses[0].send_errors.append(_FakeCanError("bus off / device disconnected"))
    p.send(b"\x01\x02", encoding="hex")
    assert len(buses) == 2 and len(buses[1].sent) == 1

    fail_bus[0] = True
    buses[1].send_errors.append(_FakeCanError("adapter unplugged"))
    with pytest.raises(ProtocolError, match="CAN 总线通讯中断且自动重连失败"):
        p.send(b"\x03", encoding="hex")
    assert p.bus is None and p.connected is False

    fail_bus[0] = False
    p.send(b"\x04", encoding="hex")
    assert buses[-1].sent


def test_can_protocol_receive_wraps_persistent_driver_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    buses: list[_FakeCanBus] = []
    fail_bus = [False]
    _install_fake_can(monkeypatch, buses, fail_bus)
    monkeypatch.setattr(sys.modules["can"], "fail_recv_all", True)

    p = CanProtocol({"interface": "pcan", "channel": "PCAN_USBBUS1"})
    p.connect()
    with pytest.raises(ProtocolError, match="CAN 接收失败"):
        p.receive(timeout_ms=50)


class _FakeModbusResult:
    def __init__(self, registers: list[int]) -> None:
        self.registers = registers

    def isError(self) -> bool:
        return False


class _FakeModbusClient:
    last: _FakeModbusClient | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.closed = False
        self.mode = "ok"
        type(self).last = self

    def connect(self) -> bool:
        return self.mode != "refuse"

    def close(self) -> None:
        self.closed = True

    def read_holding_registers(self, address: int, count: int, device_id: int) -> Any:
        if self.mode == "none":
            return None
        if self.mode == "raise":
            raise OSError("connection reset")
        return _FakeModbusResult([11] * count)


def _install_fake_modbus(monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = types.ModuleType("pymodbus")
    pkg.__path__ = []
    sub = types.ModuleType("pymodbus.client")
    sub.ModbusSerialClient = _FakeModbusClient
    sub.ModbusTcpClient = _FakeModbusClient
    pkg.client = sub
    monkeypatch.setitem(sys.modules, "pymodbus", pkg)
    monkeypatch.setitem(sys.modules, "pymodbus.client", sub)


def test_modbus_none_response_and_disconnect_become_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_modbus(monkeypatch)
    p = ModbusProtocol({"mode": "tcp", "host": "127.0.0.1", "port": 502})
    assert p.execute("read_holding_registers", {"address": 0, "count": 1}) == [11]

    client = p.client
    client.mode = "none"
    with pytest.raises(ProtocolError, match="无响应"):
        p.execute("read_holding_registers", {"address": 0, "count": 1})
    assert p.connected is False and p.client is None and client.closed is True

    # 下一次操作会重新建客户端恢复；写入/读取期间抛 OSError 也转成 ProtocolError
    assert p.execute("read_holding_registers", {"address": 0, "count": 1}) == [11]
    p.client.mode = "raise"
    with pytest.raises(ProtocolError, match="Modbus 操作失败"):
        p.execute("write_register", {"address": 1, "value": 2})
    assert p.client is None


class _FakeMqttClient:
    rc = 0
    wait_error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.on_message = None

    def username_pw_set(self, *args: Any) -> None:
        pass

    def tls_set(self) -> None:
        pass

    def connect(self, *args: Any, **kwargs: Any) -> None:
        pass

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass

    def subscribe(self, *args: Any, **kwargs: Any) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def publish(self, *args: Any, **kwargs: Any) -> Any:
        rc, err = type(self).rc, type(self).wait_error

        class Info:
            def __init__(self) -> None:
                self.rc = rc

            def wait_for_publish(self, timeout: float | None = None) -> None:
                if err is not None:
                    raise err

        return Info()


def test_mqtt_disconnect_publish_raises_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeMqttClient.rc = 0
    _FakeMqttClient.wait_error = None
    paho_pkg = types.ModuleType("paho")
    paho_pkg.__path__ = []
    mqtt_pkg = types.ModuleType("paho.mqtt")
    mqtt_pkg.__path__ = []
    client_mod = types.ModuleType("paho.mqtt.client")
    client_mod.Client = _FakeMqttClient
    client_mod.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    paho_pkg.mqtt = mqtt_pkg
    mqtt_pkg.client = client_mod
    monkeypatch.setitem(sys.modules, "paho", paho_pkg)
    monkeypatch.setitem(sys.modules, "paho.mqtt", mqtt_pkg)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", client_mod)

    p = MqttProtocol({"host": "127.0.0.1", "request_topic": "req", "response_topic": "rsp"})
    p.send("hello")

    _FakeMqttClient.rc = 4
    with pytest.raises(ProtocolError, match="MQTT 消息未发出"):
        p.send("offline")

    _FakeMqttClient.rc = 0
    _FakeMqttClient.wait_error = RuntimeError("publish timeout")
    with pytest.raises(ProtocolError, match="MQTT 发布失败或超时"):
        p.send("slow")
    p.close()


def test_jlink_null_device_raises_protocol_error() -> None:
    p = JLinkProtocol({"chip_name": "Cortex-M4"})
    p.device = None
    p.connected = True
    with pytest.raises(ProtocolError, match="J-Link 连接已断开"):
        p.execute("read_memory", {"address": "0x0"})


def test_carvera_serial_via_protocol_release_after_reconnect_failure(fake_serial_module) -> None:
    p = CarveraProtocol({"transport": "serial", "port": "COM9", "baudrate": 115200})
    p.send("$X")
    _FakeSerialPort.fail_open = True
    _FakeSerialPort.instances[0].is_open = False
    with pytest.raises(ProtocolError, match="自动重连失败"):
        p.send("$X")
    p.release()
    with pytest.raises(ProtocolError, match="连接已断开"):
        p.send("$X")
