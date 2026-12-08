from __future__ import annotations

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import lpc_isp
from testsystem.flashers.lpc_isp import LPCISPFlasher, RAM_BUFFER, _receive_uuencoded, _send_uuencoded, _uuencode, _uudecode


class ScriptedISP:
    """按队列回放应答的假 ISP 链路：记录全部写入用于断言关键命令。"""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.sent: list[str] = []
        self.entered_boot = False
        self.ran_app = False
        self.closed = False

    def queue(self, *lines: str) -> None:
        self.replies.extend(lines)

    def write(self, data: str | bytes) -> None:
        self.sent.append(data.decode("ascii") if isinstance(data, (bytes, bytearray)) else data)

    def read_line(self, timeout_s: float = 2.0) -> str:
        if not self.replies:
            raise FlashError("脚本应答耗尽")
        return self.replies.pop(0)

    def command(self, text: str, timeout_s: float = 2.0) -> str:
        self.write(text + "\r\n")
        return self.read_line(timeout_s)

    def run_command(self, text: str, timeout_s: float = 2.0) -> str:
        reply = self.command(text, timeout_s)
        try:
            code = int(reply.strip())
        except ValueError:
            return reply
        if code != 0:
            raise FlashError(f"ISP 命令「{text}」失败：{code}")
        return reply

    def enter_bootloader(self) -> None:
        self.entered_boot = True

    def run_app(self) -> None:
        self.ran_app = True

    def close(self) -> None:
        self.closed = True


# ---------- uuencode 编码/解码 ----------

def test_uuencode_zero_bytes_use_backtick():
    lines = _uuencode(b"\x00\x00\x00")
    assert lines == ["#" + "`" * 4 + "\r\n"]  # 长度字符 = 3 + 32


def test_uuencode_line_format_45_bytes():
    data = bytes(range(1, 46))  # 45 字节
    lines = _uuencode(data)
    assert len(lines) == 1
    assert lines[0][0] == "M"  # 长度字符：45 + 32
    assert len(lines[0]) == 1 + 60 + 2  # 前缀 + 60 编码字符 + CRLF
    assert _uudecode(lines[0].rstrip("\r\n")) == data


def test_uuencode_roundtrip_various_lengths():
    for size in (1, 2, 3, 4, 44, 45, 46, 90, 135, 4096):
        data = bytes((i * 37 + size) % 256 for i in range(size))
        joined = "".join(_uuencode(data))
        decoded = b"".join(_uudecode(line.strip("\r\n")) for line in joined.split("\r\n")[:-1])
        assert decoded == data


def test_uuencode_4096_line_count():
    lines = _uuencode(bytes(4096))
    assert len(lines) == 92  # 91 行 × 45 + 1 行 × 1


def test_checksum_grouping():
    """校验和按每 20 行的原始字节之和 mod 256（UM10360 §32.7.4）。"""
    data = bytes((i * 13) % 256 for i in range(4096))
    lines = _uuencode(data)
    checksums = []
    group_sum = 0
    for index, line in enumerate(lines, start=1):
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        if index % 20 == 0 or index == len(lines):
            checksums.append(f"{group_sum & 0xFF:02X}")
            group_sum = 0
    assert len(checksums) == 5  # 92 行 → 20+20+20+20+12


# ---------- 数据发送/接收 ----------

def test_send_uuencoded_resend_on_nak():
    link = ScriptedISP()
    data = bytes(range(45))
    link.queue("RESEND", "OK")
    _send_uuencoded(link, data, "测试")
    # 设备回 RESEND 后整组重发：数据行与校验和行各出现两次，应答队列被读空
    assert link.sent.count(link.sent[0]) == 2
    assert link.sent.count(link.sent[1]) == 2
    assert link.replies == []


def test_receive_uuencoded_full_group():
    data = bytes((i * 7) % 256 for i in range(1000))  # 23 行
    lines = _uuencode(data)
    link = ScriptedISP()
    link.queue("0")
    group_sum = 0
    for index, line in enumerate(lines, start=1):
        link.queue(line)
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        if index % 20 == 0 or index == len(lines):
            link.queue(f"{group_sum & 0xFF:02X}")
            group_sum = 0
    link.queue("0")
    got = _receive_uuencoded(link, 1000, "测试")
    assert got == data


# ---------- 完整烧录流程 ----------

@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "lpc_v2.0.0.bin"
    source.write_bytes(bytes((i * 11) % 256 for i in range(300)))
    register_firmware(source, version="2.0.0")
    return source.read_bytes()


def script_full_flow(link: ScriptedISP, data: bytes) -> None:
    """按 UM10360 时序排布全部应答。"""
    padded = data + b"\xFF" * (4096 - len(data))
    lines = _uuencode(padded)
    checksums = []
    group_sum = 0
    for index, line in enumerate(lines, start=1):
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        if index % 20 == 0 or index == len(lines):
            checksums.append(f"{group_sum & 0xFF:02X}")
            group_sum = 0

    link.queue("?Synchronized")  # 回显：? + Synchronized
    link.queue("SynchronizedOK")  # 回显握手
    link.queue("12000OK")
    link.queue("A 0OK")
    link.queue("0")  # U 23130
    link.queue("0", "637615927")  # J：返回码 + Part ID
    link.queue("0")  # P 0 0
    link.queue("0")  # E 0 0（300 字节只占扇区 0）
    link.queue("0")  # W
    link.queue(*(["OK"] * len(checksums)))  # 每组校验和的应答
    link.queue("0")  # P（C 前）
    link.queue("0")  # C
    # 回读：返回码 + 数据流（每 20 行跟校验和）+ 结束返回码
    link.queue("0")
    checksum_index = 0
    group_sum = 0
    for index, line in enumerate(lines, start=1):
        link.queue(line)
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        if index % 20 == 0 or index == len(lines):
            link.queue(checksums[checksum_index])
            checksum_index += 1
            group_sum = 0
    link.queue("0")


def test_full_flash_flow(firmware_repo, monkeypatch):
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    script_full_flow(link, firmware_repo)

    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "manual"})
    result = flasher.flash({"firmware": "lpc_v2.0.0.bin", "sn": "SN002", "options": {}})

    assert result["ok"] is True
    assert result["details"]["part_id"] == 637615927
    assert result["details"]["chip"] == "LPC1768"
    assert result["details"]["sectors"] == [0, 0]
    assert result["details"]["verified"] is True
    sent_text = "".join(link.sent)
    assert "U 23130" + chr(13) + chr(10) in sent_text
    assert f"W {RAM_BUFFER} 4096\r\n" in sent_text
    assert f"C 0 {RAM_BUFFER} 4096\r\n" in sent_text
    assert "R 0 4096\r\n" in sent_text
    assert "G 0 T\r\n" in sent_text  # manual 模式用 Go 命令启动应用
    assert link.ran_app is False


def test_dtr_rts_resets_after_flash(firmware_repo, monkeypatch):
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    script_full_flow(link, firmware_repo)

    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "dtr_rts"})
    result = flasher.flash({"firmware": "lpc_v2.0.0.bin", "sn": "", "options": {}})
    assert result["ok"] is True
    assert link.entered_boot is True
    assert link.ran_app is True


def test_verify_skipped_under_crp(firmware_repo, monkeypatch):
    """开了 CRP 的芯片 R 命令回 13：跳过回读校验而不是判失败。"""
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    padded = firmware_repo + b"\xFF" * (4096 - len(firmware_repo))
    lines = _uuencode(padded)
    checksums = []
    group_sum = 0
    for index, line in enumerate(lines, start=1):
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        if index % 20 == 0 or index == len(lines):
            checksums.append(f"{group_sum & 0xFF:02X}")
            group_sum = 0
    link.queue("?Synchronized", "SynchronizedOK", "12000OK", "A 0OK")
    link.queue("0")  # U
    link.queue("0", "637615927")  # J
    link.queue("0", "0")  # P、E
    link.queue("0")  # W
    link.queue(*(["OK"] * len(checksums)))
    link.queue("0", "0")  # P、C
    link.queue("13")  # R 被读保护拒绝
    # 手动模式下复位走 G 命令（无应答）

    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "manual"})
    result = flasher.flash({"firmware": "lpc_v2.0.0.bin", "sn": "", "options": {}})
    assert result["ok"] is True
    assert result["details"]["verified"] is False


def test_locked_command_mode_resumes_flashing(firmware_repo, monkeypatch):
    """波特率已被先前工具锁定（探测回十进制码）：跳过握手直接继续烧录全流程。"""
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    script_full_flow(link, firmware_repo)
    # 锁定状态：同步探测（? / Synchronized）与 12000 都回十进制无效码 1，A 0 回 0
    link.replies[0:4] = ["1", "1", "0"]  # 原同步段 4 条应答换成 3 条（跳过握手）

    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "auto_baud"})
    result = flasher.flash({"firmware": "lpc_v2.0.0.bin", "sn": "SN-LOCKED", "options": {}})
    assert result["ok"] is True
    assert result["details"]["part_id"] == 637615927
    assert result["details"]["verified"] is True
    sent_text = "".join(link.sent)
    assert "U 23130" + chr(13) + chr(10) in sent_text


def test_sector_overflow_rejected(tmp_path, monkeypatch):
    """flash_kb 配小了：固件超出容量直接报错，不越界擦写。"""
    import os
    from pathlib import Path
    from testsystem.flasher import register_firmware as register

    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    big = Path(tmp_path) / "big.bin"
    big.write_bytes(b"\x00" * (70 * 1024))  # 70KB > 64KB 配置容量
    register(big, version="1.0")
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    link.queue("?Synchronized", "SynchronizedOK", "12000OK", "A 0OK")
    link.queue("0")
    link.queue("0", "637615927")

    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "manual", "flash_kb": 64})
    with pytest.raises(FlashError, match="超出芯片容量"):
        flasher.flash({"firmware": "big.bin", "sn": "", "options": {}})
    assert "E " not in "".join(link.sent)  # 越界前就拦下，没发擦除命令


def test_sync_timeout_readable(firmware_repo, monkeypatch):
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    flasher = LPCISPFlasher({"port": "COM8", "enter_mode": "auto_baud"})
    with pytest.raises(FlashError, match="同步失败"):
        flasher.flash({"firmware": "lpc_v2.0.0.bin", "sn": "", "options": {}})


def test_resource_key():
    assert LPCISPFlasher({"port": "com9"}).resource_keys() == ["serial:COM9"]
