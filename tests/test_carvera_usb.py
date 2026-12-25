# -*- coding: utf-8 -*-
"""MakeraZ1 (USB) 传输层测试：bulk 收发、超时、重连、占用/未插拔报错、配置与资源键。

用假的 pyusb 设备对象，不需要真实硬件（现场联机验证另做）。
"""
from __future__ import annotations

import pytest
import usb.core

from testsystem import protocols
from testsystem.comm_resources import resource_key
from testsystem.protocols import CARVERA_USB_PID, CARVERA_USB_VID, ProtocolError, _CarveraUsbIO, _usb_id


class FakeEndpoint:
    def __init__(self, address: int) -> None:
        self.bEndpointAddress = address
        self.wMaxPacketSize = 64
        self.written: list[bytes] = []
        self.reads: list[bytes] = []
        self.write_error: Exception | None = None
        self.read_error: Exception | None = None

    def write(self, data, timeout=None):  # noqa: ANN001, ANN201
        if self.write_error is not None:
            error, self.write_error = self.write_error, None
            raise error
        self.written.append(bytes(data))
        return len(data)

    def read(self, size, timeout=None):  # noqa: ANN001, ANN201
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        if not self.reads:
            raise usb.core.USBTimeoutError("timeout")
        return self.reads.pop(0)


class FakeInterface:
    def __init__(self) -> None:
        self.out = FakeEndpoint(0x01)
        self.in_ = FakeEndpoint(0x81)
        self.claimed = False

    def __iter__(self):
        return iter([self.out, self.in_])


class FakeConfiguration:
    def __init__(self, interface: FakeInterface) -> None:
        self.interface = interface

    def __getitem__(self, key):  # noqa: ANN001, ANN201
        assert key == (0, 0)
        return self.interface


class FakeDevice:
    def __init__(self) -> None:
        self.interface = FakeInterface()
        self.configurations = 0
        self.disposed = False

    def set_configuration(self) -> None:
        self.configurations += 1

    def get_active_configuration(self) -> FakeConfiguration:
        return FakeConfiguration(self.interface)


@pytest.fixture
def fake_usb(monkeypatch: pytest.MonkeyPatch):
    """把 usb.core.find / claim / release / dispose 换成假设备；返回可替换的设备工厂。"""
    import usb.util  # 放在函数最前：函数内 import 会让 usb 变成局部名

    created: list[FakeDevice] = []

    def find(**kwargs):  # noqa: ANN003, ANN201
        return created[-1] if created else None

    monkeypatch.setattr(usb.core, "find", find)
    monkeypatch.setattr(protocols, "_usb_backend", lambda: object())
    monkeypatch.setattr(usb.util, "claim_interface", lambda device, interface: setattr(interface, "claimed", True))
    monkeypatch.setattr(usb.util, "release_interface", lambda device, interface: None)
    monkeypatch.setattr(usb.util, "dispose_resources", lambda device: setattr(device, "disposed", True))

    def add() -> FakeDevice:
        device = FakeDevice()
        created.append(device)
        return device

    return add


def test_usb_io_writes_and_reads(fake_usb) -> None:
    device = fake_usb()
    io = _CarveraUsbIO({"transport": "usb", "timeout_ms": 1000})
    io.write(b"\x86\x68payload")
    assert device.interface.out.written == [b"\x86\x68payload"]
    # 没有数据时 read 返回空（超时不当错误）
    assert io.read(0.01) == b""
    device.interface.in_.reads.append(b"\x86\x68reply")
    assert io.read(0.01) == b"\x86\x68reply"
    io.close()
    assert device.disposed is True


def test_usb_io_reconnects_after_device_error(fake_usb) -> None:
    first = fake_usb()
    io = _CarveraUsbIO({"transport": "usb"})
    io.RECONNECT_DELAYS = (0.001,)
    # 设备被重置：第一次写报错，重连会重新 find 到新设备
    first.interface.out.write_error = usb.core.USBError("device disconnected")
    second = fake_usb()
    io.write(b"\x86\x68x")
    assert second.interface.out.written == [b"\x86\x68x"]


def test_usb_io_recovers_from_cleared_endpoints_without_attribute_error(fake_usb, monkeypatch: pytest.MonkeyPatch) -> None:
    """重连失败后 _ep_out/_ep_in 已被清空：不抛 NoneType AttributeError，设备回来后可再连上。"""
    first = fake_usb()
    io = _CarveraUsbIO({"transport": "usb"})
    second = fake_usb()
    io.RECONNECT_DELAYS = (0.001, 0.001)

    present = False
    monkeypatch.setattr("usb.core.find", lambda **kwargs: second if present else None)

    with pytest.raises(ProtocolError, match="自动重连失败"):
        io._reconnect(usb.core.USBError("device disconnected"))
    assert io._ep_out is None and io._ep_in is None

    with pytest.raises(ProtocolError, match="自动重连失败"):
        io.write(b"still-gone")

    present = True
    io.write(b"back-online")
    assert second.interface.out.written == [b"back-online"]
    assert first.disposed is True

    io._ep_in = None
    present = True
    assert io.read(0.01) == b""


def test_usb_io_wraps_persistent_io_failure_in_protocol_error(fake_usb) -> None:
    first = fake_usb()
    io = _CarveraUsbIO({"transport": "usb"})
    io.RECONNECT_DELAYS = (0.001,)
    first.interface.out.write_error = usb.core.USBError("device disconnected")
    second = fake_usb()
    second.interface.out.write_error = usb.core.USBError("still busy")

    with pytest.raises(ProtocolError, match="USB 重连后发送仍失败"):
        io.write(b"payload")


def test_usb_io_reports_missing_device(fake_usb) -> None:
    with pytest.raises(ProtocolError) as excinfo:
        _CarveraUsbIO({"transport": "usb"})
    assert "未检测到 MakeraZ1 USB 设备" in str(excinfo.value)


def test_usb_io_reports_busy_device(fake_usb, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_usb()
    import usb.util

    def busy(device, interface):  # noqa: ANN001, ANN202
        raise usb.core.USBError("Resource busy")

    monkeypatch.setattr(usb.util, "claim_interface", busy)
    with pytest.raises(ProtocolError) as excinfo:
        _CarveraUsbIO({"transport": "usb"})
    assert "被其他程序占用" in str(excinfo.value)


def test_usb_id_parsing() -> None:
    assert _usb_id("", CARVERA_USB_VID) == CARVERA_USB_VID
    assert _usb_id("303A", CARVERA_USB_VID) == 0x303A
    assert _usb_id("0x303a", CARVERA_USB_VID) == 0x303A
    assert _usb_id("比如手滑填错", CARVERA_USB_VID) == CARVERA_USB_VID


def test_usb_transport_resource_key() -> None:
    assert resource_key("carvera", {"transport": "usb"}) == "usb:303a:4002"
    assert resource_key("carvera", {"transport": "usb", "usb_vid": "0x1234", "usb_pid": "AB"}) == "usb:1234:ab"
    assert resource_key("carvera", {"transport": "usb", "usb_serial": "SN-A"}) != resource_key(
        "carvera", {"transport": "usb", "usb_serial": "SN-B"},
    )
    assert resource_key("carvera", {"transport": "usb", "usb_serial": "SN-A"}) == resource_key(
        "carvera", {"transport": "usb", "usb_serial": "SN-A"},
    )


def test_usb_serial_selects_matching_device(monkeypatch: pytest.MonkeyPatch, fake_usb) -> None:
    first = fake_usb()
    first.serial_number = "MK-USB-001"
    second = fake_usb()
    second.serial_number = "MK-USB-002"

    def find(**kwargs):  # noqa: ANN003, ANN202
        return [first, second] if kwargs.get("find_all") else first

    monkeypatch.setattr(usb.core, "find", find)
    io = _CarveraUsbIO({"transport": "usb", "usb_serial": "MK-USB-002"})
    assert second.interface.claimed is True and first.interface.claimed is False
    assert "MK-USB-002" in io.endpoint
    io.close()

    with pytest.raises(ProtocolError, match="MK-USB-003") as excinfo:
        _CarveraUsbIO({"transport": "usb", "usb_serial": "MK-USB-003"})
    assert "MK-USB-001" in str(excinfo.value) and "MK-USB-002" in str(excinfo.value)
