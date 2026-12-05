"""串口读超时的实现方式：写串口之后不得再改动串口配置。

联机背景（COM5 / Carvera，FTDI 驱动 2.12.36.20，2026-12-04）：pyserial 在 Windows 上给
serial.timeout 赋值会触发 SetCommState，FTDI 驱动会把刚写入、尚未发完的字节丢弃，约 2/3
的请求根本没发到设备。这里的假串口复现该行为：写之后、下一次读之前若被赋值 timeout，
待发字节直接丢弃；同时串口以非阻塞方式打开，读超时由 _read_serial 轮询实现。
"""
from __future__ import annotations

import sys
import threading
import time
import types

import pytest

from testsystem.carvera import FrameParser, pack_frame
from testsystem.protocols import CarveraProtocol, ProtocolError, SerialProtocol, _read_serial

STATUS_FRAME = pack_frame(0x81, b"<Idle|MPos:0.0000,0.0000,0.0000|WPos:0.0000,0.0000,3.0000>")


def echo(data: bytes) -> bytes:
    """通用串口设备：原样回显。"""
    return data


def carvera_status(data: bytes) -> bytes:
    """Carvera 设备：收到完整的 '?' 状态查询帧才应答一帧状态。"""
    frames = FrameParser("xmodem").feed(data)
    return STATUS_FRAME if any(frame.type == 0xA1 and frame.payload == b"?" for frame in frames) else b""


class FakeFtdiSerial:
    """假 FTDI 串口：写入的字节先停留在“待发”状态，下一次 read 才算真正发到设备并收到应答。

    若在写之后、读之前被赋值 timeout（等价于 SetCommState），待发字节被驱动丢弃——与联机
    实测一致。应答逻辑取 default_respond（类属性，测试可替换）。
    """

    #: 设备应答逻辑：收到设备端的字节 → 返回应答字节
    default_respond = staticmethod(echo)

    def __init__(self, port, baudrate=115200, bytesize=8, parity="N", stopbits=1, timeout=None, write_timeout=None):
        self.port = port
        self.baudrate = baudrate
        self._timeout = None
        self.is_open = True
        self._pending_tx = b""
        self._rx = bytearray()
        self.lost_bytes = 0             # 因写后改配置而丢弃的字节数
        self.reconfig_after_write = 0   # 写后改配置的次数
        self.timeout = timeout          # 构造时赋值不算“写后改配置”

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        if self._pending_tx:
            self.reconfig_after_write += 1
            self.lost_bytes += len(self._pending_tx)
            self._pending_tx = b""
        self._timeout = value

    def write(self, data: bytes) -> int:
        self._pending_tx += bytes(data)
        return len(data)

    def flush(self) -> None:
        """数据已交给驱动（尚未发上线），与真实 flush 一致。"""

    def _deliver(self, reply: bytes) -> None:
        self._rx += reply

    def read(self, size: int) -> bytes:
        if self._pending_tx:
            reply, self._pending_tx = self.default_respond(self._pending_tx), b""
            self._deliver(reply)
        data, self._rx = bytes(self._rx[:size]), self._rx[size:]
        return data

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        self.is_open = False


@pytest.fixture
def fake_serial(monkeypatch):
    """注入假 serial 模块；返回“已构造的假串口”列表（协议连接时追加）。"""
    created: list[FakeFtdiSerial] = []

    def build(*args, **kwargs):
        created.append(FakeFtdiSerial(*args, **kwargs))
        return created[-1]

    module = types.ModuleType("serial")
    module.Serial = build
    monkeypatch.setitem(sys.modules, "serial", module)
    return created


def test_carvera_request_is_not_lost_by_post_write_reconfig(fake_serial, monkeypatch) -> None:
    """协议栈发 '?'：请求必须完整到达设备并拿到状态，写后不得改动串口配置。"""
    monkeypatch.setattr(FakeFtdiSerial, "default_respond", staticmethod(carvera_status))
    protocol = CarveraProtocol({"transport": "serial", "port": "COM5", "baudrate": 115200})
    assert protocol.request("?", timeout_ms=500)["state"] == "Idle"
    port = fake_serial[0]
    assert port.lost_bytes == 0
    assert port.reconfig_after_write == 0
    assert port.timeout == 0  # 非阻塞打开，读超时由轮询实现
    protocol.close()


def test_post_write_reconfig_really_loses_request_on_fake_ftdi(fake_serial) -> None:
    """反向校验假串口确实复现了缺陷：写后改一次配置，请求就到不了设备。"""
    port = FakeFtdiSerial("COM5", timeout=0.05)
    port.write(b"PING")
    port.timeout = 0.2
    assert port.lost_bytes == 4
    assert port.read(4096) == b""


def test_serial_protocol_request_gets_device_response(fake_serial) -> None:
    """通用串口 request：写后读不得丢请求，应答在超时内读回并解码。"""
    protocol = SerialProtocol({"port": "COM5", "baudrate": 115200})
    assert protocol.request("PING", timeout_ms=60) == "PING"
    assert fake_serial[0].lost_bytes == 0
    assert fake_serial[0].timeout == 0
    protocol.close()


def test_read_serial_returns_first_chunk_before_timeout() -> None:
    """有数据时立即返回，不必等满超时。"""
    port = FakeFtdiSerial("COM5", timeout=0)
    port.write(b"OK")
    started = time.monotonic()
    assert _read_serial(port, 5.0) == b"OK"
    assert time.monotonic() - started < 1.0


def test_read_serial_times_out_when_nothing_arrives() -> None:
    """无数据时在超时后返回空串。"""
    port = FakeFtdiSerial("COM5", timeout=0)
    started = time.monotonic()
    assert _read_serial(port, 0.06) == b""
    assert time.monotonic() - started >= 0.05


def test_read_serial_collect_all_waits_until_size_or_timeout() -> None:
    """collect_all：累计到 size 字节立即返回；不足 size 时等到超时，返回已收到的全部字节。"""

    class Dribble(FakeFtdiSerial):
        """设备分两拍应答：先回 AB，30ms 后再回 CD。"""

        def _deliver(self, reply: bytes) -> None:
            self._rx += b"AB"
            threading.Timer(0.03, lambda: self._rx.extend(b"CD")).start()

    port = Dribble("COM5", timeout=0)
    port.write(b"?")
    assert _read_serial(port, 1.0, size=4, collect_all=True) == b"ABCD"   # 攒够 4 字节即返回
    port.write(b"?")
    assert _read_serial(port, 0.12, size=8, collect_all=True) == b"ABCD"  # 不够 8 字节，超时返回已有的


class Dribble(FakeFtdiSerial):
    """设备分两拍应答：先回 AB，20ms 后再回 CD（模拟 USB 转串口把一条应答拆成两次上报）。"""

    def _deliver(self, reply: bytes) -> None:
        self._rx += b"AB"
        threading.Timer(0.02, lambda: self._rx.extend(b"CD")).start()


def test_read_serial_idle_gap_returns_the_whole_reply_without_waiting_for_timeout() -> None:
    """帧间隔判定：两拍应答读齐；线上安静超过 idle_gap_s 立即返回，不等满超时。"""
    port = Dribble("COM5", timeout=0)
    port.write(b"?")
    started = time.monotonic()
    assert _read_serial(port, 2.0, collect_all=True, idle_gap_s=0.06) == b"ABCD"
    assert time.monotonic() - started < 1.0
    # 不传 idle_gap_s 时保持原语义：一直读到超时
    port.write(b"?")
    started = time.monotonic()
    assert _read_serial(port, 0.2, collect_all=True) == b"ABCD"
    assert time.monotonic() - started >= 0.19


def test_serial_receive_returns_as_soon_as_the_line_goes_quiet(fake_serial, monkeypatch) -> None:
    """通用串口 receive：收到应答后很快返回（不等满 timeout_ms），分两拍的应答不丢后半截。

    以前 receive 会读满 timeout_ms 才返回，执行器里 request 的超时取的是测试项剩余时限，
    于是一次接收就耗光时限，同一测试项里后面的断言必然报“超过超时限制”。
    """
    def pong_in_two_beats(data: bytes) -> bytes:
        port = fake_serial[0]
        threading.Timer(0.02, lambda: port._rx.extend(b"NG")).start()
        return b"PO"

    monkeypatch.setattr(FakeFtdiSerial, "default_respond", staticmethod(pong_in_two_beats))
    protocol = SerialProtocol({"port": "COM5", "baudrate": 115200, "idle_gap_ms": 50})
    protocol.send("?")
    started = time.monotonic()
    assert protocol.receive(timeout_ms=3000) == "PONG"
    assert time.monotonic() - started < 1.0


def test_invalid_idle_gap_is_a_clear_configuration_error(fake_serial) -> None:
    protocol = SerialProtocol({"port": "COM5", "idle_gap_ms": "abc"})
    with pytest.raises(ProtocolError, match="帧间隔"):
        protocol.receive(timeout_ms=100)
