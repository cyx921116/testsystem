"""串口自动重连：模拟 USB 电源重置导致句柄失效，验证 SerialProtocol 与
Carvera 串口传输在下次读写时自动重建连接并重发，掉线无需人工断开重连。"""
from __future__ import annotations

import sys
import types

import pytest

import testsystem.protocols as protocols_module
from testsystem.protocols import CarveraProtocol, ProtocolError, SerialProtocol


class FakeSerial:
    """假串口：每次构造记录一个实例；is_open=False 后读写抛 OSError，模拟句柄被系统销毁。"""

    instances: list[FakeSerial] = []
    fail_open = False

    def __init__(self, port, baudrate, bytesize=8, parity="N", stopbits=1.0, timeout=None, write_timeout=None):
        if FakeSerial.fail_open:
            raise OSError("端口不存在或正忙")
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.is_open = True
        self.written: list[bytes] = []
        FakeSerial.instances.append(self)

    def _ensure_open(self) -> None:
        if not self.is_open:
            raise OSError("ClearCommError failed (ERROR_INVALID_HANDLE)")

    def write(self, data: bytes) -> None:
        self._ensure_open()
        self.written.append(data)

    def flush(self) -> None:
        self._ensure_open()

    def read(self, size: int) -> bytes:
        self._ensure_open()
        return b""

    def reset_input_buffer(self) -> None:
        self._ensure_open()

    def close(self) -> None:
        self.is_open = False


@pytest.fixture(autouse=True)
def fake_serial(monkeypatch):
    """注入假 serial 模块并把重连退避压缩到毫秒级，保持测试快速。"""
    module = types.ModuleType("serial")
    module.Serial = FakeSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    FakeSerial.instances = []
    FakeSerial.fail_open = False
    monkeypatch.setattr(SerialProtocol, "RECONNECT_DELAYS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(protocols_module._CarveraSerialIO, "RECONNECT_DELAYS", (0.01, 0.01, 0.01))
    return module


def test_serial_protocol_resends_after_handle_drop() -> None:
    """写失败 → 自动重连 → 原数据在新连接上重发成功。"""
    protocol = SerialProtocol({"port": "COM5", "baudrate": 115200})
    protocol.send("PING")
    assert len(FakeSerial.instances) == 1
    FakeSerial.instances[0].is_open = False  # 模拟 USB 电源重置使句柄失效
    protocol.send("PING")
    assert len(FakeSerial.instances) == 2
    assert FakeSerial.instances[1].written == [b"PING"]
    protocol.close()


def test_serial_protocol_receive_reconnects_after_handle_drop() -> None:
    """读失败 → 自动重连 → 继续读取（不再抛异常）。"""
    protocol = SerialProtocol({"port": "COM5"})
    protocol.connect()
    FakeSerial.instances[0].is_open = False
    protocol.receive(timeout_ms=50)
    assert len(FakeSerial.instances) == 2
    protocol.close()


def test_serial_protocol_reports_error_when_reconnect_impossible() -> None:
    """端口已消失（设备拔掉）时重连耗尽退避次数，抛出明确的 ProtocolError。"""
    protocol = SerialProtocol({"port": "COM5"})
    protocol.send("PING")
    FakeSerial.instances[0].is_open = False
    FakeSerial.fail_open = True
    with pytest.raises(ProtocolError, match="自动重连失败"):
        protocol.send("PING")


def test_carvera_serial_io_reconnects_after_handle_drop() -> None:
    """Carvera 串口传输：掉线后下一条指令自动重连并发出，无需手动断开。"""
    protocol = CarveraProtocol({"transport": "serial", "port": "COM5", "baudrate": 115200})
    protocol.send("$X")
    assert len(FakeSerial.instances) == 1
    FakeSerial.instances[0].is_open = False
    protocol.send("$X")
    assert len(FakeSerial.instances) == 2
    assert FakeSerial.instances[1].written  # 指令帧已在新连接上发出
    protocol.close()
