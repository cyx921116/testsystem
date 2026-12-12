from __future__ import annotations

import hashlib
import sys
import types
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers.esp import EsptoolFlasher, _is_transient_error


class FakeEsp:
    """记录调用序列的假 esp 实例：detect_chip / run_stub / 擦除 / 压缩写 / MD5 / 复位。"""

    CHIP_NAME = "ESP32-S3"
    FLASH_WRITE_SIZE = 512  # 故意调小：强制多块写入
    IS_STUB = True
    secure_download_mode = False

    def __init__(self, image: bytes, md5_ok: bool = True, fail_block_once: bool = False, fail_finish_once: bool = False):
        self.image = image
        self.md5_ok = md5_ok
        # 模拟 USB 串口偶发丢包：第一次写块时抛 esptool 同款空 StopIteration
        self.fail_block_once = fail_block_once
        # 模拟数据写完但“退出压缩模式”响应丢失
        self.fail_finish_once = fail_finish_once
        self.calls: list[Any] = []

    def run_stub(self) -> "FakeEsp":
        self.calls.append("run_stub")
        return self

    def erase_flash(self) -> None:
        self.calls.append("erase_flash")

    def flash_defl_begin(self, uncsize: int, compsize: int, address: int) -> int:
        self.calls.append(("begin", uncsize, compsize, address))
        return (compsize + self.FLASH_WRITE_SIZE - 1) // self.FLASH_WRITE_SIZE

    def flash_defl_block(self, block: bytes, seq: int, timeout: float = 3.0) -> None:
        # timeout 必须是数字：esptool 4.x 收到 None 会在 command() 里 min() 抛 TypeError
        assert isinstance(timeout, (int, float)) and timeout > 0, f"timeout 不合法：{timeout!r}"
        if self.fail_block_once:
            self.fail_block_once = False
            raise StopIteration()
        self.calls.append(("block", seq, timeout))

    def flash_defl_finish(self, reboot: bool = True, timeout: float = 3.0) -> None:
        assert isinstance(timeout, (int, float)) and timeout > 0, f"timeout 不合法：{timeout!r}"
        if self.fail_finish_once:
            self.fail_finish_once = False
            raise StopIteration()
        self.calls.append("defl_finish")

    def flash_begin(self, size: int, offset: int) -> int:
        self.calls.append(("begin_rom", size, offset))
        return (size + self.FLASH_WRITE_SIZE - 1) // self.FLASH_WRITE_SIZE

    def flash_block(self, block: bytes, seq: int, timeout: float = 3.0) -> None:
        assert isinstance(timeout, (int, float)) and timeout > 0, f"timeout 不合法：{timeout!r}"
        self.calls.append(("block_rom", seq, timeout))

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


def install_fake_esptool(monkeypatch, esp: FakeEsp | Exception | list[Any]):
    """注入假 esptool 模块树：cmds.detect_chip / util.FatalError / util.flash_size_bytes。

    esp 也可以是列表：每次 detect_chip 依次取一项，异常项直接抛出（模拟连接重试）。
    """

    sequence = list(esp) if isinstance(esp, list) else None

    def detect_chip(port: str, baud: int = 115200, connect_mode: str = "default_reset", **kwargs: Any) -> FakeEsp:
        item = sequence.pop(0) if sequence is not None else esp
        if isinstance(item, FakeEsp):
            item.calls.append(("detect", port, baud, connect_mode))
        if isinstance(item, Exception):
            raise item
        return item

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
    # 写块超时要显式给足余量（esptool 默认 3 秒在 USB-JTAG 上会偶发读超时）
    assert all(call[2] == EsptoolFlasher.BLOCK_TIMEOUT_S for call in block_calls)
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


def test_image_too_large_rejected(tmp_path, monkeypatch, firmware_repo):
    """镜像超出检测到的 Flash 容量：写入开始前直接拒绝。"""
    # firmware_repo 只为把数据目录指到临时目录（登记固件会写仓库清单，不能写进仓库自己的 data/）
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


def test_transient_error_retries_whole_flash(firmware_repo, monkeypatch):
    """USB 串口丢包（空 StopIteration）时按 retries 整包重烧，第二次成功。"""
    esp = FakeEsp(firmware_repo, fail_block_once=True)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 1})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert len([call for call in esp.calls if call[0] == "detect"]) == 2
    assert "defl_finish" in esp.calls


def test_retries_zero_disables_retry(firmware_repo, monkeypatch):
    """retries=0 时通讯中断不重试，直接报可读错误。"""
    esp = FakeEsp(firmware_repo, fail_block_once=True)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})

    with pytest.raises(FlashError, match="通讯中断"):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})
    assert len([call for call in esp.calls if call[0] == "detect"]) == 1


def install_fake_time(monkeypatch) -> None:
    """可手动推进的 time 替身：让连接重试的等待立即走完，测试不真睡觉。"""

    class _FakeTime:
        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    monkeypatch.setattr("testsystem.flashers.esp.time", _FakeTime())


def test_connect_retries_transient_port_error(firmware_repo, monkeypatch):
    """设备掉线重枚举（端口从系统消失）：等串口回来再重试，最终连接成功。"""
    esp = FakeEsp(firmware_repo)
    err = RuntimeError(
        "could not open port 'COM9': FileNotFoundError(2, '系统找不到指定的文件。', None, 2)"
    )
    install_fake_esptool(monkeypatch, [err, err, esp])
    install_fake_time(monkeypatch)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})
    polls: list[str] = []

    def fake_port_exists(port: str) -> bool:
        polls.append(port)
        return len(polls) >= 2  # 第一轮等不到（设备还在重枚举），第二轮回来

    monkeypatch.setattr(flasher, "_port_exists", fake_port_exists)

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert [call for call in esp.calls if call[0] == "detect"] == [("detect", "COM5", 921600, "default_reset")]


def test_connect_port_error_exhausted_readable(firmware_repo, monkeypatch):
    """设备一直不恢复：等满重枚举窗口后报可读错误，而不是只报 Cannot configure port。"""
    err = RuntimeError(
        "Cannot configure port, something went wrong. Original message: "
        "PermissionError(13, '连到系统上的设备没有发挥作用。', None, 31)"
    )
    install_fake_esptool(monkeypatch, [err, err, err, err])
    install_fake_time(monkeypatch)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})
    monkeypatch.setattr(flasher, "_port_exists", lambda _port: False)

    with pytest.raises(FlashError, match="串口 COM5 打不开"):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})


def test_full_image_skips_chip_erase(tmp_path, monkeypatch, firmware_repo):
    """镜像覆盖整片时不再先整片擦除：写入命令按扇区擦即可（整片擦会把 USB 拉掉线）。"""
    # firmware_repo 只为把数据目录指到临时目录（登记固件会写仓库清单，不能写进仓库自己的 data/）
    big = tmp_path / "full4mb.bin"
    big.write_bytes(bytes((i * 7) % 256 for i in range(4 * 1024 * 1024)))
    register_firmware(big, version="1.0")
    esp = FakeEsp(big.read_bytes())
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})

    result = flasher.flash({"firmware": "full4mb.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert "erase_flash" not in esp.calls
    assert "defl_finish" in esp.calls


def test_transient_detection_uses_original_error_text():
    """摘要被工具进度行盖住时，details.error 仍能让断链错误命中重试。"""
    error = FlashError(
        "esptool 烧录失败（FatalError）：Compressed 16777216 bytes to 3513031...",
        details={"error": "No serial data received."},
    )
    assert _is_transient_error(error) is True
    assert _is_transient_error(FlashError("MD5 回读校验失败：Flash 内容与固件不一致")) is False


def test_finish_response_lost_verifies_and_succeeds(firmware_repo, monkeypatch):
    """数据块已全部 ACK、只有结束命令丢响应：重连做 MD5 回读，通过就判成功。"""
    esp = FakeEsp(firmware_repo, fail_finish_once=True)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert result["details"]["verified"] is True
    assert "finish_error" in result["details"]
    assert "结束响应丢失" in result["message"]
    assert "hard_reset" in esp.calls
