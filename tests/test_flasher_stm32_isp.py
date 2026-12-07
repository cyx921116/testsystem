from __future__ import annotations

import pytest

from testsystem.database import Database
from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import stm32_isp
from testsystem.flashers.stm32_isp import STM32ISPFlasher, _address_frame, _xor


class ScriptedLink:
    """按脚本应答的假串口：每一步校验主机发的字节，回放预置的应答字节。"""

    def __init__(self) -> None:
        self.steps: list[tuple[bytes, bytes]] = []
        self.pending = bytearray()
        self.sent: list[bytes] = []
        self.entered_boot = False
        self.ran_app = False
        self.closed = False

    def expect(self, sent: bytes, reply: bytes) -> None:
        self.steps.append((sent, reply))

    # _Link 协议
    def write(self, data: bytes) -> None:
        self.sent.append(data)
        if not self.steps:
            return  # 脚本耗尽 = 模拟设备沉默（读会超时）
        expected, reply = self.steps.pop(0)
        assert data == expected, f"主机发送 {data.hex(' ')}，脚本期望 {expected.hex(' ')}"
        self.pending += reply

    def read_exact(self, size: int, timeout_s: float = 2.0) -> bytes:
        if len(self.pending) < size:
            raise FlashError(f"等待 bootloader 响应超时（脚本应答不足：有 {len(self.pending)} 要 {size}）")
        out = bytes(self.pending[:size])
        del self.pending[:size]
        return out

    def read_ack(self, timeout_s: float = 2.0) -> bool:
        return self.read_exact(1, timeout_s)[0] == stm32_isp.ACK

    def expect_ack(self, stage: str, timeout_s: float = 2.0) -> None:
        if not self.read_ack(timeout_s):
            raise FlashError(f"bootloader 在「{stage}」阶段拒绝命令（NAK）")

    def enter_bootloader(self) -> None:
        self.entered_boot = True

    def run_app(self) -> None:
        self.ran_app = True

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "app_v1.0.0.bin"
    source.write_bytes(bytes(range(256)) + b"\xAB\xCD\xEF")  # 259 字节 → 2 个写块
    register_firmware(source, version="1.0.0", product_model="STM32-DEMO")
    return source.read_bytes()


def build_script(fake: ScriptedLink, base: int, data: bytes) -> None:
    """按 AN3155 全流程排布应答：同步 → Get ID → 扩展擦除 → 写块 → 回读 → Go。"""
    fake.expect(bytes([stm32_isp.SYNC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0x02, 0xFD]), bytes([stm32_isp.ACK, 0x01, 0x04, 0x14, 0x01 ^ 0x04 ^ 0x14]))
    fake.expect(bytes([0x44, 0xBB]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0xFF, 0xFF, 0x00]), bytes([stm32_isp.ACK]))
    total = (len(data) + 255) // 256
    for index in range(total):
        chunk = data[index * 256:(index + 1) * 256]
        fake.expect(bytes([0x31, 0xCE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(base + index * 256), bytes([stm32_isp.ACK]))
        frame = bytes([len(chunk) - 1]) + chunk + bytes([_xor(bytes([len(chunk) - 1]) + chunk)])
        fake.expect(frame, bytes([stm32_isp.ACK]))
    for index in range(total):
        chunk = data[index * 256:(index + 1) * 256]
        length = len(chunk) - 1
        fake.expect(bytes([0x11, 0xEE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(base + index * 256), bytes([stm32_isp.ACK]))
        fake.expect(bytes([length, _xor(bytes([length]))]), chunk)
    fake.expect(bytes([0x21, 0xDE]), bytes([stm32_isp.ACK]))
    fake.expect(_address_frame(base), bytes([stm32_isp.ACK]))


def test_full_flash_flow(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    build_script(fake, 0x08000000, firmware_repo)

    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "manual"})
    result = flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "SN001", "options": {}})

    assert result["ok"] is True
    assert result["details"]["chip_id"] == "0x0414"
    assert result["details"]["blocks"] == 2
    assert result["details"]["verified"] is True
    assert fake.closed is True
    # 复位方式：manual 模式走 Go 命令，不用复位线
    assert fake.ran_app is False
    assert bytes([0x21, 0xDE]) in fake.sent


def test_dtr_rts_enters_bootloader_and_resets(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    build_script(fake, 0x08000000, firmware_repo)

    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "dtr_rts"})
    result = flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "", "options": {}})

    assert result["ok"] is True
    assert fake.entered_boot is True
    assert fake.ran_app is True  # dtr_rts 模式烧完用复位线重启应用


def test_standard_erase_fallback_on_nak(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    fake.expect(bytes([stm32_isp.SYNC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0x02, 0xFD]), bytes([stm32_isp.ACK, 0x01, 0x04, 0x14, 0x01 ^ 0x04 ^ 0x14]))
    # 扩展擦除被 NAK：回退标准擦除（0x43，全片 0xFF 0x00）
    fake.expect(bytes([0x44, 0xBB]), bytes([stm32_isp.NAK]))
    fake.expect(bytes([0x43, 0xBC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0xFF, 0x00]), bytes([stm32_isp.ACK]))
    build_script_tail(fake, 0x08000000, firmware_repo, start_at="write")

    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "manual"})
    result = flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "", "options": {}})
    assert result["ok"] is True
    assert result["details"]["erase_command"] == "standard"


def build_script_tail(fake: ScriptedLink, base: int, data: bytes, start_at: str) -> None:
    """从写入阶段开始排布（erase 阶段已被单独排布过）。"""
    total = (len(data) + 255) // 256
    for index in range(total):
        chunk = data[index * 256:(index + 1) * 256]
        fake.expect(bytes([0x31, 0xCE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(base + index * 256), bytes([stm32_isp.ACK]))
        frame = bytes([len(chunk) - 1]) + chunk + bytes([_xor(bytes([len(chunk) - 1]) + chunk)])
        fake.expect(frame, bytes([stm32_isp.ACK]))
    for index in range(total):
        chunk = data[index * 256:(index + 1) * 256]
        length = len(chunk) - 1
        fake.expect(bytes([0x11, 0xEE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(base + index * 256), bytes([stm32_isp.ACK]))
        fake.expect(bytes([length, _xor(bytes([length]))]), chunk)
    fake.expect(bytes([0x21, 0xDE]), bytes([stm32_isp.ACK]))
    fake.expect(_address_frame(base), bytes([stm32_isp.ACK]))


def test_unprotect_reensyncs(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    fake.expect(bytes([stm32_isp.SYNC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0x02, 0xFD]), bytes([stm32_isp.ACK, 0x01, 0x04, 0x14, 0x11]))
    # 去保护：0x76 → ACK → 芯片整片擦除后自己复位 → 重新同步 + 重新 Get ID
    fake.expect(bytes([0x76, 0x89]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([stm32_isp.SYNC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0x02, 0xFD]), bytes([stm32_isp.ACK, 0x01, 0x04, 0x14, 0x11]))
    fake.expect(bytes([0x44, 0xBB]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0xFF, 0xFF, 0x00]), bytes([stm32_isp.ACK]))
    build_script_tail(fake, 0x08000000, firmware_repo, start_at="write")

    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "manual", "unprotect": True})
    result = flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "", "options": {}})
    assert result["ok"] is True
    assert result["details"]["unprotected"] is True


def test_sync_failure_is_readable(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    # 脚本为空：任何读取都超时 → 同步重试 3 次后给出可读错误
    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "manual"})
    with pytest.raises(FlashError, match="同步失败"):
        flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "", "options": {}})


def test_verify_mismatch_fails(firmware_repo, monkeypatch):
    fake = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: fake)
    fake.expect(bytes([stm32_isp.SYNC]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0x02, 0xFD]), bytes([stm32_isp.ACK, 0x01, 0x04, 0x14, 0x11]))
    fake.expect(bytes([0x44, 0xBB]), bytes([stm32_isp.ACK]))
    fake.expect(bytes([0xFF, 0xFF, 0x00]), bytes([stm32_isp.ACK]))
    total = (len(firmware_repo) + 255) // 256
    for index in range(total):
        chunk = firmware_repo[index * 256:(index + 1) * 256]
        fake.expect(bytes([0x31, 0xCE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(0x08000000 + index * 256), bytes([stm32_isp.ACK]))
        frame = bytes([len(chunk) - 1]) + chunk + bytes([_xor(bytes([len(chunk) - 1]) + chunk)])
        fake.expect(frame, bytes([stm32_isp.ACK]))
    for index in range(total):
        chunk = firmware_repo[index * 256:(index + 1) * 256]
        length = len(chunk) - 1
        fake.expect(bytes([0x11, 0xEE]), bytes([stm32_isp.ACK]))
        fake.expect(_address_frame(0x08000000 + index * 256), bytes([stm32_isp.ACK]))
        corrupt = bytes([chunk[0] ^ 0xFF]) + chunk[1:] if chunk else chunk
        fake.expect(bytes([length, _xor(bytes([length]))]), corrupt)
    flasher = STM32ISPFlasher({"port": "COM7", "enter_mode": "manual"})
    with pytest.raises(FlashError, match="回读校验失败"):
        flasher.flash({"firmware": "app_v1.0.0.bin", "sn": "", "options": {}})


def test_resource_key_and_probe():
    flasher = STM32ISPFlasher({"port": "com7"})
    assert flasher.resource_keys() == ["serial:COM7"]
    probe = flasher.probe()
    assert probe["ok"] is True
    assert STM32ISPFlasher({}).probe()["ok"] is False


def test_profiles_default_channel_runs(firmware_repo, tmp_path):
    """executor 按通道取烧录器：默认通道（simulator）下 flash 动作端到端可用。"""
    from testsystem.executor import TestExecutor

    database = Database(tmp_path / "profile-test.db")
    database.initialize()
    executor = TestExecutor(database)
    cache: dict = {}
    flasher = executor._flasher(cache, "")
    assert flasher.name == "simulator"
    named = executor._flasher(cache, "")
    assert named is flasher  # 同通道在本次运行里复用
