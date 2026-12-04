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


# ---------- 手动控制「断开」：释放后不得自动重连 ----------


def test_carvera_release_never_reopens_the_port() -> None:
    """release() 之后串口立即关闭；之后的指令（含还没返回的轮询）直接报错，不会把串口重新占住。"""
    protocol = CarveraProtocol({"transport": "serial", "port": "COM5", "baudrate": 115200})
    protocol.send("$X")
    io = protocol._io
    protocol.release()
    assert FakeSerial.instances[0].is_open is False  # 串口已释放给其他程序
    # 句柄“失效”发生在释放之后：自动重连路径必须被挡住
    with pytest.raises(ProtocolError, match="连接已断开"):
        io.read(0.05)
    with pytest.raises(ProtocolError, match="连接已断开"):
        io.write(b"x")
    with pytest.raises(ProtocolError, match="连接已断开"):
        protocol.send("$X")
    with pytest.raises(ProtocolError, match="连接已断开"):
        protocol.execute("status", {})
    assert len(FakeSerial.instances) == 1  # 没有新建串口实例


def test_carvera_release_fends_off_reconnect_midway(monkeypatch) -> None:
    """重连退避等待期间连接被释放：不再继续重开串口。"""
    import threading

    release_now = threading.Event()
    monkeypatch.setattr(protocols_module._CarveraSerialIO, "RECONNECT_DELAYS", (0.05, 0.05, 0.05))
    protocol = CarveraProtocol({"transport": "serial", "port": "COM5", "baudrate": 115200})
    protocol.send("$X")
    FakeSerial.instances[0].is_open = False
    threading.Timer(0.02, protocol.release).start()
    with pytest.raises(ProtocolError, match="连接已断开"):
        protocol.send("$X")
    assert len(FakeSerial.instances) == 1


def test_carvera_busy_port_error_mentions_other_programs(fake_serial) -> None:
    """串口被占用时的报错要提示先断开占用它的程序（手动控制页、官方上位机、串口助手）。"""
    class BusySerial:
        def __init__(self, *args, **kwargs):
            raise OSError("could not open port 'COM5': PermissionError(13, '拒绝访问。', None, 5)")

    fake_serial.Serial = BusySerial
    protocol = CarveraProtocol({"transport": "serial", "port": "COM5"})
    with pytest.raises(ProtocolError, match="COM5 可能被其他程序占用"):
        protocol.connect()


def test_carvera_simulator_release_blocks_further_calls() -> None:
    """内置仿真同样遵守释放语义：断开后指令不会悄悄重建连接。"""
    protocol = CarveraProtocol({"transport": "simulator"})
    assert protocol.execute("status", {})["state"] == "Idle"
    protocol.release()
    with pytest.raises(ProtocolError, match="连接已断开"):
        protocol.execute("status", {})
    with pytest.raises(ProtocolError, match="连接已断开"):
        protocol.test_connection()
