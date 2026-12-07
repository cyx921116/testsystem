from __future__ import annotations

import hashlib
import sys
import types
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers.esp import EsptoolFlasher


class FakeEsp:
    """记录调用序列的假 esp 实例：detect_chip / run_stub / 擦除 / 压缩写 / MD5 / 复位。"""

    CHIP_NAME = "ESP32-S3"
    FLASH_WRITE_SIZE = 512  # 故意调小：强制多块写入
    IS_STUB = True
    secure_download_mode = False

    def __init__(self, image: bytes, md5_ok: bool = True):
        self.image = image
        self.md5_ok = md5_ok
        self.calls: list[Any] = []

    def run_stub(self) -> "FakeEsp":
        self.calls.append("run_stub")
        return self

    def erase_flash(self) -> None:
        self.calls.append("erase_flash")

    def flash_defl_begin(self, uncsize: int, compsize: int, address: int) -> int:
        self.calls.append(("begin", uncsize, compsize, address))
        return (compsize + self.FLASH_WRITE_SIZE - 1) // self.FLASH_WRITE_SIZE

    def flash_defl_block(self, block: bytes, seq: int, timeout: Any = None) -> None:
        self.calls.append(("block", seq))

    def flash_defl_finish(self, reboot: bool = True) -> None:
        self.calls.append("defl_finish")

    def flash_begin(self, size: int, offset: int) -> int:
        self.calls.append(("begin_rom", size, offset))
        return (size + self.FLASH_WRITE_SIZE - 1) // self.FLASH_WRITE_SIZE

    def flash_block(self, block: bytes, seq: int, timeout: Any = None) -> None:
        self.calls.append(("block_rom", seq))

    def flash_finish(self, reboot: bool = True) -> None:
        self.calls.append("flash_finish")

    def flash_md5sum(self, address: int, size: int) -> str:
        self.calls.append(("md5", address, size))
        if not self.md5_ok:
            return "0" * 32
        return hashlib.md5(self.image).hexdigest()

    def hard_reset(self) -> None:
        self.calls.append("hard_reset")

    class _Port:
        def close(self) -> None:
            pass

    _port = _Port()


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "esp_merged_v3.1.0.bin"
    source.write_bytes(bytes((i * 29) % 256 for i in range(2000)))
    register_firmware(source, version="3.1.0")
    return source.read_bytes()


def install_fake_esptool(monkeypatch, esp: FakeEsp | Exception):
    """注入假 esptool 模块树：cmds.detect_chip / util.FatalError / util.flash_size_bytes。"""

    def detect_chip(port: str, baud: int = 115200, connect_mode: str = "default_reset", **kwargs: Any) -> FakeEsp:
        esp.calls.append(("detect", port, baud, connect_mode))
        if isinstance(esp, Exception):
            raise esp
        return esp

    cmds = types.ModuleType("esptool.cmds")
    cmds.detect_chip = detect_chip  # type: ignore[attr-defined]
    cmds.detect_flash_size = lambda esp: "4MB"  # type: ignore[attr-defined]
    util = types.ModuleType("esptool.util")
    util.FatalError = type("FatalError", (Exception,), {})  # type: ignore[attr-defined]
    util.flash_size_bytes = lambda text: {"4MB": 4 * 1024 * 1024}[text]  # type: ignore[attr-defined]
    root = types.ModuleType("esptool")
    root.cmds = cmds  # type: ignore[attr-defined]
    root.util = util  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "esptool", root)
    monkeypatch.setitem(sys.modules, "esptool.cmds", cmds)
    monkeypatch.setitem(sys.modules, "esptool.util", util)


def test_stub_flash_flow(firmware_repo, monkeypatch):
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    import zlib

    flasher = EsptoolFlasher({"port": "COM5", "baudrate": 921600, "base_address": "0x0"})
    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "SN100", "options": {}})

    assert result["ok"] is True
    assert result["details"]["chip"] == "ESP32-S3"
    assert result["details"]["verified"] is True
    assert esp.calls[0] == ("detect", "COM5", 921600, "default_reset")
    assert esp.calls[1] == "run_stub"
    assert "erase_flash" in esp.calls
    begin = next(call for call in esp.calls if call[0] == "begin")
    assert begin[1] == 2000  # 未压缩大小
    assert begin[2] == len(zlib.compress(firmware_repo, 9))  # 压缩后大小
    assert begin[3] == 0x0
    block_calls = [call for call in esp.calls if call[0] == "block"]
    assert len(block_calls) == (begin[2] + 511) // 512
    assert "defl_finish" in esp.calls
    assert ("md5", 0x0, 2000) in esp.calls
    assert "hard_reset" in esp.calls


def test_no_stub_uses_rom_path(firmware_repo, monkeypatch):
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "base_address": "0x10000", "no_stub": True})
    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})
    assert result["ok"] is True
    assert "run_stub" not in esp.calls
    begin = next(call for call in esp.calls if call[0] == "begin_rom")
    assert begin[1] == 2000 and begin[2] == 0x10000
    assert "flash_finish" in esp.calls
    assert "defl_finish" not in esp.calls


def test_md5_mismatch_fails(firmware_repo, monkeypatch):
    esp = FakeEsp(firmware_repo, md5_ok=False)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5"})
    with pytest.raises(FlashError, match="MD5"):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})


def test_image_too_large_rejected(tmp_path, monkeypatch):
    """镜像超出检测到的 Flash 容量：写入开始前直接拒绝。"""
    esp = FakeEsp(b"")
    install_fake_esptool(monkeypatch, esp)
    big = tmp_path / "big5mb.bin"
    big.write_bytes(b"\xFF" * (4 * 1024 * 1024 + 1))
    register_firmware(big, version="1.0")
    flasher = EsptoolFlasher({"port": "COM5"})
    with pytest.raises(FlashError, match="超出芯片容量"):
        flasher.flash({"firmware": "big5mb.bin", "sn": "", "options": {"erase": False, "reset": False}})


def test_connect_failure_readable(firmware_repo, monkeypatch):
    install_fake_esptool(monkeypatch, FlashError("连接失败：没有芯片在下载模式"))
    flasher = EsptoolFlasher({"port": "COM5"})
    with pytest.raises(FlashError):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})


def test_probe_and_resource_key():
    assert EsptoolFlasher({"port": "com3"}).resource_keys() == ["serial:COM3"]
    assert EsptoolFlasher({}).probe()["ok"] is False
