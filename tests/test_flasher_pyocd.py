from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers.pyocd import PyOCDFlasher


class FakeTarget:
    def __init__(self, image: bytes, verify_ok: bool = True):
        self.image = image
        self.verify_ok = verify_ok
        self.reset_called = False

    def reset(self, reset_type: Any = None) -> None:
        self.reset_called = True

    def read_memory_block8(self, address: int, size: int) -> bytes:
        offset = address - 0x08000000
        if not self.verify_ok:
            data = bytearray(self.image[offset:offset + size])
            if data:
                data[0] ^= 0xFF
            return bytes(data)
        return self.image[offset:offset + size]


class FakeSession:
    """记录 open/close/reset 的假会话（上下文管理器）。"""

    def __init__(self, image: bytes, verify_ok: bool = True):
        self.target = FakeTarget(image, verify_ok)
        self.opened = 0
        self.closed = 0
        self.options: dict[str, Any] | None = None

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *args: Any) -> bool:
        self.closed += 1
        return False

    def open(self) -> None:
        self.opened += 1

    def close(self) -> None:
        self.closed += 1


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "mcu_v1.2.0.bin"
    source.write_bytes(bytes((i * 17) % 256 for i in range(1500)))
    register_firmware(source, version="1.2.0")
    return source.read_bytes()


def install_fake_pyocd(monkeypatch, session: FakeSession | None, program_calls: list[Any]):
    """注入假 pyocd 模块树：helpers.ConnectHelper / flash.file_programmer.FileProgrammer / core.exceptions.Error。"""

    class Error(Exception):
        pass

    exceptions = types.ModuleType("pyocd.core.exceptions")
    exceptions.Error = Error  # type: ignore[attr-defined]

    class ConnectHelper:
        @staticmethod
        def session_with_chosen_probe(**kwargs: Any):
            return session

    helpers = types.ModuleType("pyocd.core.helpers")
    helpers.ConnectHelper = ConnectHelper  # type: ignore[attr-defined]

    file_programmer = types.ModuleType("pyocd.flash.file_programmer")

    class FileProgrammer:
        def __init__(self, session: Any, progress: Any = None, chip_erase: Any = None, smart_flash: bool = True):
            program_calls.append(("init", chip_erase, smart_flash))

        def program(self, path: str, **kwargs: Any) -> None:
            program_calls.append(("program", path, kwargs))

    file_programmer.FileProgrammer = FileProgrammer  # type: ignore[attr-defined]

    core = types.ModuleType("pyocd.core")
    core.exceptions = exceptions  # type: ignore[attr-defined]
    flash = types.ModuleType("pyocd.flash")
    flash.file_programmer = file_programmer  # type: ignore[attr-defined]
    root = types.ModuleType("pyocd")
    root.core = core  # type: ignore[attr-defined]
    root.flash = flash  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyocd", root)
    monkeypatch.setitem(sys.modules, "pyocd.core", core)
    monkeypatch.setitem(sys.modules, "pyocd.core.exceptions", exceptions)
    monkeypatch.setitem(sys.modules, "pyocd.core.helpers", helpers)
    monkeypatch.setitem(sys.modules, "pyocd.flash", flash)
    monkeypatch.setitem(sys.modules, "pyocd.flash.file_programmer", file_programmer)


def test_full_flash_flow(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    program_calls: list[Any] = []
    install_fake_pyocd(monkeypatch, session, program_calls)

    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    result = flasher.flash({"firmware": "mcu_v1.2.0.bin", "sn": "SN200", "options": {}})

    assert result["ok"] is True
    assert result["details"]["target"] == "stm32f103rc"
    assert result["details"]["verified"] is True
    assert session.opened == 1
    assert session.target.reset_called is True  # reset=True 默认复位运行
    assert session.closed >= 1
    init, program = program_calls[0], program_calls[1]
    assert init[0] == "init"
    assert program[2] == {"base_address": 0x08000000}


def test_probe_not_found(firmware_repo, monkeypatch):
    install_fake_pyocd(monkeypatch, None, [])
    flasher = PyOCDFlasher({"target": "lpc1768"})
    with pytest.raises(FlashError, match="未找到 pyOCD 调试探针"):
        flasher.flash({"firmware": "mcu_v1.2.0.bin", "sn": "", "options": {}})


def test_verify_mismatch(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo, verify_ok=False)
    install_fake_pyocd(monkeypatch, session, [])
    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    with pytest.raises(FlashError, match="回读校验失败"):
        flasher.flash({"firmware": "mcu_v1.2.0.bin", "sn": "", "options": {}})


def test_base_address_rejected_for_hex(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    install_fake_pyocd(monkeypatch, session, [])
    hex_source = firmware_repo  # 复用字节内容，但文件名改成 .hex 触发格式分支
    from pathlib import Path
    import os

    source = Path(os.environ["TESTSYSTEM_DATA_DIR"]) / "mcu.hex"
    source.write_bytes(hex_source)
    register_firmware(source, version="1.2.0")
    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    with pytest.raises(FlashError, match="base_address 仅对 .bin"):
        flasher.flash({"firmware": "mcu.hex", "sn": "", "options": {}})


def test_missing_target_rejected():
    assert PyOCDFlasher({}).probe()["ok"] is False
    flasher = PyOCDFlasher({"target": "stm32f103rc"})
    assert flasher.resource_keys() == ["pyocd:default"]
    assert PyOCDFlasher({"target": "lpc1768", "probe_serial": "S3"}).resource_keys() == ["pyocd:S3"]
