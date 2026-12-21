from __future__ import annotations

import hashlib
import sys
import time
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

    def __init__(self, image: bytes, md5_ok: bool = True, fail_block_once: bool = False, fail_finish_once: bool = False,
                 boot_header: int | None = 0xE9):
        self.image = image
        self.md5_ok = md5_ok
        # 模拟 USB 串口偶发丢包：第一次写块时抛 esptool 同款空 StopIteration
        self.fail_block_once = fail_block_once
        # 模拟数据写完但“退出压缩模式”响应丢失
        self.fail_finish_once = fail_finish_once
        # 0x0 处的镜像头首字节（None = 读回全 0xFF，模拟空片/没烧 bootloader）
        self.boot_header = boot_header
        self.calls: list[Any] = []

    def run_stub(self) -> "FakeEsp":
        self.calls.append("run_stub")
        return self

    def change_baud(self, baud: int) -> None:
        self.calls.append(("change_baud", baud))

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

    def read_flash(self, address: int, size: int) -> bytes:
        self.calls.append(("read_flash", address, size))
        if self.boot_header is None:
            return b"\xff" * size
        return bytes([self.boot_header]) + b"\x00" * (size - 1)

    def hard_reset(self) -> None:
        self.calls.append("hard_reset")

    class _Port:
        def __init__(self) -> None:
            self.timeout = None
            self.write_timeout = 10.0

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
    util.NotImplementedInROMError = type("NotImplementedInROMError", (Exception,), {})  # type: ignore[attr-defined]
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
    # 先用 ROM 默认 115200 握手/上传 stub，再切到配置的 921600（官方 esptool 的流程）
    assert esp.calls[0] == ("detect", "COM5", 115200, "default_reset")
    assert esp.calls[1] == "run_stub"
    assert ("change_baud", 921600) in esp.calls
    # 默认按需擦（写入命令按扇区擦镜像覆盖区域）：不整片擦，镜像没覆盖整片也一样
    assert "erase_flash" not in esp.calls
    assert result["details"]["erase"] == "needed"
    begin = next(call for call in esp.calls if call[0] == "begin")
    assert begin[1] == 2000  # 未压缩大小
    assert begin[2] == len(zlib.compress(firmware_repo, 9))  # 压缩后大小
    assert begin[3] == 0x0
    block_calls = [call for call in esp.calls if call[0] == "block"]
    assert len(block_calls) == (begin[2] + 511) // 512
    # 写块超时要显式给足余量（esptool 默认 3 秒在 USB-JTAG 上会偶发读超时）
    assert all(call[2] == EsptoolFlasher.BLOCK_TIMEOUT_S for call in block_calls)
    # 读、写超时都要放宽到块超时：写侧默认 10 秒会在擦除过程中误报 Write timeout
    assert esp._port.timeout == EsptoolFlasher.BLOCK_TIMEOUT_S
    assert esp._port.write_timeout == EsptoolFlasher.BLOCK_TIMEOUT_S
    assert "defl_finish" in esp.calls
    assert ("md5", 0x0, 2000) in esp.calls
    assert "hard_reset" in esp.calls


def test_timeout_defaults_by_size_and_explicit_value(firmware_repo, monkeypatch):
    """ESP32 总超时：留空按固件大小自动估算（stub / no_stub 两套速率），填了原样生效。"""
    flasher = EsptoolFlasher({"port": "COM5"})
    assert flasher._default_timeout_ms(1024 * 1024) == 180_000  # 小固件保底 3 分钟
    big = 16 * 1024 * 1024
    assert flasher._default_timeout_ms(big) == 120_000 + big * 1000 // (32 * 1024)
    assert flasher._default_timeout_ms(big, no_stub=True) == 180_000 + big * 1000 // (8 * 1024)

    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    configured = EsptoolFlasher({"port": "COM5", "timeout_ms": 777_000})
    result = configured.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})
    assert result["details"]["timeout_ms"] == 777_000
    assert result["details"]["timeout_source"] == "config"

    esp2 = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp2)
    auto = EsptoolFlasher({"port": "COM5"})
    result2 = auto.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})
    assert result2["details"]["timeout_ms"] == 180_000  # 2000 字节小镜像走 3 分钟下限
    assert result2["details"]["timeout_source"] == "auto"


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


def install_fake_time(monkeypatch):
    """可手动推进的 time 替身：让连接重试的等待立即走完，测试不真睡觉。

    返回替身实例：``.now`` 是已推进到的时刻，``.sleeps`` 记录每次 sleep 的时长——
    断言“重试前真的等了”用它。
    """

    class _FakeTime:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    fake = _FakeTime()
    monkeypatch.setattr("testsystem.flashers.esp.time", fake)
    return fake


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
    assert [call for call in esp.calls if call[0] == "detect"] == [("detect", "COM5", 115200, "default_reset")]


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


#: 真机 2026-12-14 实测的失败输出：ERROR_GEN_FAILURE(31) 期间端口一直在列表里，
#: 只是驱动还没就绪（连开三次全秒败，修复前重试一次没歇、4.2 秒就放弃）
ERR_GEN_FAILURE = RuntimeError(
    "Cannot configure port, something went wrong. Original message: "
    "PermissionError(13, '连到系统上的设备没有发挥作用。', None, 31)"
)


def test_connect_error31_with_port_present_still_waits(firmware_repo, monkeypatch):
    """端口在位但驱动没就绪（ERROR_GEN_FAILURE 31）：重试前也必须真睡满间隔。

    修复前只按“等设备重新出现”等待——端口一直在列表里就秒回，4 次连接重试
    一次不歇连环撞墙。现在固定真睡 2/4/6 秒再重试，驱动就绪后第二次就连上。
    """
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, [ERR_GEN_FAILURE, esp])
    fake_time = install_fake_time(monkeypatch)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})
    monkeypatch.setattr(flasher, "_port_exists", lambda _port: True)  # 设备一直在位

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert fake_time.now >= 2.0  # 第一次重试前真等了 2 秒（修复前是 0）
    assert fake_time.sleeps[0] == 2.0


def test_flash_full_retry_recovers_after_connect_exhausted(firmware_repo, monkeypatch):
    """连接等满一轮仍失败时，整包重试再来一轮：驱动在轮次间隔里恢复即成功。"""
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, [ERR_GEN_FAILURE, ERR_GEN_FAILURE,
                                       ERR_GEN_FAILURE, ERR_GEN_FAILURE, esp])
    fake_time = install_fake_time(monkeypatch)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 1})
    monkeypatch.setattr(flasher, "_port_exists", lambda _port: True)

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    # 异常项不进 esp.calls：成功那次（第一轮 4 次失败连接 + 整包重试后的第 5 次）记录 1 条
    detects = [call for call in esp.calls if call[0] == "detect"]
    assert detects == [("detect", "COM5", 115200, "default_reset")]
    assert fake_time.now >= 12.0  # 重试前真的在等驱动恢复（2+4+6 秒）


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


def test_full_erase_channel_option_runs_chip_erase(firmware_repo, monkeypatch):
    """通道勾 full_erase 且镜像没覆盖整片：先整片擦再写入（显式要求清空整片）。"""
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0, "full_erase": True})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert "erase_flash" in esp.calls
    assert result["details"]["erase"] == "device"


def test_erase_false_records_skipped(firmware_repo, monkeypatch):
    """烧录选项 erase=false：不做整片擦，details 里如实记录 erase=none。"""
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0, "full_erase": True})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {"erase": False}})

    assert result["ok"] is True
    assert "erase_flash" not in esp.calls
    assert result["details"]["erase"] == "none"


def test_flash_auto_follows_esp_native_port(firmware_repo, monkeypatch):
    """配置的串口不在位、系统里恰好一个乐鑫原生口：自动跟随新端口号完成烧录。

    ESP32-S3 在运行/下载模式间切换会重枚举换端口号（真机 COM18↔COM27↔COM28），
    操作员对着旧口提交不该白等一轮重试。
    """
    esp = FakeEsp(firmware_repo)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM28", "retries": 0})

    monkeypatch.setattr(flasher, "_port_exists", lambda port: port == "COM29")
    monkeypatch.setattr(flasher, "_esp_native_ports", lambda: ["COM29"])

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert esp.calls[0] == ("detect", "COM29", 115200, "default_reset")  # 用跟随到的口连接
    assert "自动改用" in result["message"] and "COM29" in result["message"]
    assert result["details"]["port_note"].endswith("COM29")


def test_port_missing_lists_available_ports(firmware_repo, monkeypatch):
    """口不在位且没有唯一乐鑫口可跟随：报可读错误并列出当前在位串口。"""
    err = RuntimeError(
        "could not open port 'COM28': FileNotFoundError(2, '系统找不到指定的文件。', None, 2)"
    )
    install_fake_esptool(monkeypatch, [err, err, err, err])
    install_fake_time(monkeypatch)
    flasher = EsptoolFlasher({"port": "COM28", "retries": 0})
    monkeypatch.setattr(flasher, "_port_exists", lambda _port: False)
    monkeypatch.setattr(flasher, "_esp_native_ports", lambda: [])
    monkeypatch.setattr(flasher, "_port_list_text", lambda: "COM21、COM23")

    with pytest.raises(FlashError, match=r"串口 COM28 打不开.*当前在位串口：COM21、COM23"):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})


def test_probe_hints_esp_native_port_when_configured_missing(firmware_repo, monkeypatch):
    """probe 阶段就告诉操作员：配置的口不在位，但检测到乐鑫原生口（换模式换号了）。"""
    flasher = EsptoolFlasher({"port": "COM28"})
    monkeypatch.setattr(flasher, "_port_exists", lambda port: port != "COM28")
    monkeypatch.setattr(flasher, "_esp_native_ports", lambda: ["COM29"])
    monkeypatch.setattr(flasher, "_port_list_text", lambda: "COM21、COM29")

    probe = flasher.probe()

    assert probe["ok"] is False
    assert "COM28 不存在" in probe["message"] and "COM21、COM29" in probe["message"]
    assert "乐鑫原生串口 COM29" in probe["message"]


def test_transient_classification_covers_early_serial_failures():
    """握手/stub/写阶段的偶发串口错误都要触发整包重试，不能直接判 FAIL。"""
    for message in (
        "esptool 烧录失败（SerialTimeoutException）：Write timeout",
        "esptool 烧录失败（SerialTimeoutException）：Read timeout",
        "esptool 烧录失败（FatalError）：Failed to start stub. There was no response.",
    ):
        assert _is_transient_error(FlashError(message)) is True, message


def test_secure_download_mode_skips_stub(firmware_repo, monkeypatch):
    """Secure Download Mode 不支持 stub：不调用 run_stub，直接用 ROM 路径烧录。"""
    esp = FakeEsp(firmware_repo)
    esp.secure_download_mode = True
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "baudrate": 921600})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert result["details"]["stub"] is False
    assert "run_stub" not in esp.calls
    assert any(call[0] == "begin_rom" for call in esp.calls)


def test_silence_heartbeat_broadcasts_last_stage():
    """长阻塞静默期：心跳按最后阶段名续播“已 N 秒”，进度数值不倒退。"""
    from testsystem.flashers.esp import _SilenceHeartbeat

    ticks: list[tuple[int, str]] = []
    beat = _SilenceHeartbeat(lambda percent, message: ticks.append((percent, message)), interval=0.05)
    beat.update(88, "MD5 回读校验中")
    beat.start()
    try:
        time.sleep(0.4)
    finally:
        beat.stop()

    assert ticks, "静默期没有任何播报"
    assert all(percent == 88 for percent, _ in ticks)  # 进度数值不倒退
    assert all("MD5 回读校验中" in message and "已" in message for _, message in ticks)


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


def test_boot_image_health_check_catches_blank_bootloader(firmware_repo, monkeypatch):
    """0x0 不是有效 ESP 镜像（bootloader 缺失/空片）：文件校验通过也判失败，不能假成功。"""
    esp = FakeEsp(firmware_repo, boot_header=0xFF)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})

    with pytest.raises(FlashError, match=r"启动镜像健康检查未通过.*0xFF.*0xE9"):
        flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})


def test_boot_image_check_can_be_disabled(firmware_repo, monkeypatch):
    """verify_boot=false：跳过启动健康检查并在 details 里如实标注（特殊布局逃生口）。"""
    esp = FakeEsp(firmware_repo, boot_header=0xFF)
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0, "verify_boot": False})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert "verify_boot=false" in result["details"]["boot_image_note"]
    assert ("read_flash", 0, 32) not in esp.calls


def test_boot_image_check_skipped_in_secure_download_mode(firmware_repo, monkeypatch):
    """Secure Download Mode 不支持读回命令：健康检查降级跳过，不阻塞烧录。"""
    esp = FakeEsp(firmware_repo)
    esp.secure_download_mode = True
    install_fake_esptool(monkeypatch, esp)
    flasher = EsptoolFlasher({"port": "COM5", "retries": 0})

    result = flasher.flash({"firmware": "esp_merged_v3.1.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert "已跳过" in result["details"]["boot_image_note"]
    assert ("read_flash", 0, 32) not in esp.calls
    assert "hard_reset" in esp.calls
