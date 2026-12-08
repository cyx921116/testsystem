"""Intel HEX 解析：把 .hex 固件文件还原成二进制镜像。

支持的记录类型：00 数据、01 文件结束、02 段地址（ Segmented Address）、
04 线性地址（Extended Linear Address）、03/05 起始地址（烧录用不到，忽略）。
镜像从最小数据地址起连续展开；地址有空洞（未写区域）时按擦除态补 0xFF 并
在返回值里说明——LPC/STM32 的 Flash 擦除态就是 0xFF，补零即等价。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..flasher import FlashError

FF_FILL = 0xFF


def parse_intel_hex(path: str | Path, max_size: int = 16 * 1024 * 1024) -> dict[str, Any]:
    """解析 Intel HEX 文件，返回 {"data": bytes, "start_address": int, "gaps_filled": int}。

    data 从镜像最小地址起连续；start_address 是最小地址（调用方应把烧录基地址对齐到它）。
    max_size 是镜像展开上限：某些芯片（峰岹 FU68xx）的 hex 带映射区/配置区的超长地址段，
    全展开会爆内存——落在 [start, start + max_size) 之外的段忽略并计入 ignored_high_segments。
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise FlashError(f"固件文件不存在：{file_path}")
    try:
        lines = file_path.read_text(encoding="ascii", errors="strict").splitlines()
    except UnicodeDecodeError as exc:
        raise FlashError(f"不是合法的 Intel HEX 文件（含非 ASCII 内容）：{file_path}") from exc

    segments: list[tuple[int, bytes]] = []
    upper = 0  # 02/04 记录给出的地址高位
    started = False
    for line_number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise FlashError(f"HEX 第 {line_number} 行不以冒号开头：{line[:40]!r}")
        try:
            payload = bytes.fromhex(line[1:])
        except ValueError as exc:
            raise FlashError(f"HEX 第 {line_number} 行不是合法十六进制：{exc}") from exc
        if len(payload) < 5:
            raise FlashError(f"HEX 第 {line_number} 行过短")
        count, address_hi, address_lo, record_type = payload[0], payload[1], payload[2], payload[3]
        if len(payload) != count + 5:
            raise FlashError(f"HEX 第 {line_number} 行长度与声明不符（声明 {count} 字节数据，实际 {len(payload) - 5}）")
        if sum(payload) & 0xFF != 0:
            raise FlashError(f"HEX 第 {line_number} 行校验和不对")
        data = payload[4:-1]  # 末字节是校验和，不属于数据
        address = (address_hi << 8) | address_lo
        if record_type == 0x00:  # 数据
            segments.append((upper << 16 | address, data))
            started = True
        elif record_type == 0x01:  # 文件结束
            break
        elif record_type == 0x02:  # 段地址：数据字段（2 字节）× 16 = 高位地址
            upper = int.from_bytes(data, "big") << 12
        elif record_type == 0x04:  # 线性地址：数据字段（2 字节）= 地址高 16 位
            upper = int.from_bytes(data, "big")
        elif record_type in (0x03, 0x05):  # 起始地址：烧录用不到
            continue
        else:
            raise FlashError(f"HEX 第 {line_number} 行是未支持的记录类型 0x{record_type:02X}")
    if not started:
        raise FlashError("HEX 里没有数据记录（类型 00），无法还原固件")

    segments.sort(key=lambda item: item[0])
    start = segments[0][0]
    in_range = [(address, data) for address, data in segments if address < start + max_size]
    ignored_high = len(segments) - len(in_range)
    end = max(address + len(data) for address, data in in_range)
    image = bytearray([FF_FILL]) * (end - start)
    previous_end = start
    gaps = 0
    for address, data in in_range:
        if address > previous_end:
            gaps += 1  # 空洞按擦除态 0xFF 补齐（image 初始值就是 0xFF）
        offset = address - start
        image[offset:offset + len(data)] = data
        previous_end = max(previous_end, address + len(data))
    return {
        "data": bytes(image),
        "start_address": start,
        "gaps_filled": gaps,
        "ignored_high_segments": ignored_high,
    }


def load_firmware_image(path: str | Path) -> tuple[bytes, int]:
    """按扩展名读取固件：.hex 走 Intel HEX 解析，其余按原始二进制。

    返回 (数据, 起始地址)：.bin 的起始地址是 0（相对基地址）；.hex 是解析出的
    绝对起始地址（STM32 的 hex 通常从 0x08000000 起，LPC 从 0x0 起），调用方
    用它与基地址配置核对是否匹配。
    """
    if str(path).lower().endswith(".hex"):
        parsed = parse_intel_hex(path)
        return parsed["data"], parsed["start_address"]
    return Path(path).read_bytes(), 0
