from __future__ import annotations

import pytest

from testsystem.flasher import FlashError
from testsystem.flashers.intel_hex import load_firmware_image, parse_intel_hex


def record(count: int, address_hi: int, address_lo: int, record_type: int, data: bytes) -> str:
    """按 Intel HEX 规则生成一行：校验和 = 使全部字节和的低 8 位为 0。"""
    payload = bytes([count, address_hi, address_lo, record_type]) + data
    checksum = (-sum(payload)) & 0xFF
    return ":" + (payload + bytes([checksum])).hex().upper()


EOF_RECORD = ":00000001FF"


def write_hex(tmp_path, lines: list[str]) -> str:
    target = tmp_path / "fw.hex"
    target.write_text(chr(10).join(lines) + chr(10), encoding="ascii")
    return str(target)


def test_parse_contiguous_hex_from_zero(tmp_path):
    """头两行抄自真实的 bench_serfix_0x0.hex（LPC1768 向量表）。"""
    target = write_hex(tmp_path, [
        ":1000000000800010B1290200E12902002708020047",
        ":100010002B0802002F080200330802000000000035",
        EOF_RECORD,
    ])
    parsed = parse_intel_hex(target)
    assert parsed["start_address"] == 0x0
    assert parsed["data"][:4] == bytes([0x00, 0x80, 0x00, 0x10])  # LPC1768 初始 SP
    assert parsed["gaps_filled"] == 0


def test_parse_extended_linear_address(tmp_path):
    """STM32 的 hex 带 04 类型线性地址记录（数据字段 0x0800 → 起始 0x08000000）。"""
    target = write_hex(tmp_path, [
        record(2, 0, 0, 4, bytes([0x08, 0x00])),
        record(4, 0, 0, 0, bytes([0x01, 0x02, 0x03, 0x04])),
        EOF_RECORD,
    ])
    parsed = parse_intel_hex(target)
    assert parsed["start_address"] == 0x08000000
    assert parsed["data"][:4] == bytes([0x01, 0x02, 0x03, 0x04])


def test_gap_filled_with_ff(tmp_path):
    """两段数据之间有空洞：按擦除态 0xFF 补齐并计数。"""
    target = write_hex(tmp_path, [
        record(4, 0, 0, 0, bytes([0xAA, 0xBB, 0xCC, 0xDD])),
        record(2, 0, 0, 4, bytes([0x00, 0x01])),  # 线性地址 0x0001（段基 = 0x00010000）
        record(4, 0, 0xC0, 0, bytes([0x11, 0x22, 0x33, 0x44])),  # 段内偏移 0xC0 → 绝对 0x100C0
        EOF_RECORD,
    ])
    parsed = parse_intel_hex(target)
    assert parsed["start_address"] == 0x0
    assert parsed["gaps_filled"] == 1
    assert parsed["data"][:4] == bytes([0xAA, 0xBB, 0xCC, 0xDD])
    assert len(parsed["data"]) == 0x100C4  # 中间的空洞按擦除态 0xFF 补齐
    assert parsed["data"][-4:] == bytes([0x11, 0x22, 0x33, 0x44])


def test_bad_checksum_rejected(tmp_path):
    target = write_hex(tmp_path, [":1000000000800010B1290200E12902002708020000"])
    with pytest.raises(FlashError, match="校验和"):
        parse_intel_hex(target)


def test_load_firmware_image_dispatch(tmp_path):
    bin_target = tmp_path / "fw.bin"
    bin_target.write_bytes(b"")
    data, start = load_firmware_image(str(bin_target))
    assert data == b"" and start == 0

    hex_target = write_hex(tmp_path, [
        record(2, 0, 0, 4, bytes([0x08, 0x00])),
        record(4, 0, 0, 0, bytes([0x01, 0x02, 0x03, 0x04])),
        EOF_RECORD,
    ])
    data, start = load_firmware_image(str(hex_target))
    assert start == 0x08000000 and data[:4] == b""
