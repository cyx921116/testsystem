"""LPC1768 等 LPC17xx 串口 ISP 烧录（NXP UM10360 第 32 章 UART ISP 协议）。

芯片在 P2.10（ISP 引脚）拉低时复位进入 ROM bootloader，自动波特率同步
（发 ``?`` 收 ``Synchronized``），之后全部是 ASCII 命令（``U 23130`` 解锁、
``P`` 准备扇区、``E`` 擦除、``W`` 写 RAM、``C`` 拷贝到 Flash、``R`` 读回、
``G`` 运行），返回码是十进制文本（0 = CMD_SUCCESS）。

数据用 uuencode 传输：每行最多 45 字节（行首是 字节数+32 的长度字符，0 字节
编码成 `` ` ``），每 20 行跟一行两位大写十六进制的校验和（原始字节之和 mod 256），
设备回 ``OK`` 继续、``RESEND`` 则整组重发（UM10360 §32.7.4）。

写路径：固件按 4KB 分块 → ``W`` 写进 RAM 缓冲（0x10001000，避开 ISP 自己用的
低端 RAM）→ ``C`` 拷到对应 Flash 扇区。校验用 ``R`` 回读比对；开了 CRP 的芯片
读回被拒绝时按「无法校验」处理而不是判失败。

进入 bootloader 的三种方式（enter_mode）：
- ``manual``：人工按住 ISP 按键复位（默认）；
- ``dtr_rts``：DTR→ISP、RTS→NRST 自动复位电路（极性用 isp_dtr_low / reset_rts_low 调）；
- ``auto_baud``：直接发 ``?`` 碰运气（芯片已在 bootloader 时用）。
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from typing import Any

from ..comm_resources import serial_resource_key
from ..flasher import BaseFlasher, FlashError, ProgressCallback, find_firmware, validate_flash_request
from ..utils import utc_now
from .intel_hex import load_firmware_image

#: LPC17xx 扇区表：(起始地址, 结束地址含)——0-15 扇区 4KB，16-29 扇区 32KB（UM10360 表 567）
SECTOR_TABLE = [(i, 0x1000 * i, 0x1000 * (i + 1) - 1) for i in range(16)] + [
    (16 + i, 0x10000 + 0x8000 * i, 0x10000 + 0x8000 * (i + 1) - 1) for i in range(14)
]

#: ISP 的 RAM 缓冲地址：避开 ISP 代码占用的低端 RAM（CRP1 下 0x10000200 以下禁写）
RAM_BUFFER = 0x10001000
#: 每块 4KB（C 命令一次最多拷 4096 字节）
CHUNK_SIZE = 4096
#: 每行 uuencode 的最大数据字节数（UM10360：行长 ≤61 字符 = 45 数据字节）
LINE_BYTES = 45
#: 每 20 行发一次校验和（UM10360 §32.7.4）
LINES_PER_CHECKSUM = 20

RETURN_CODES = {
    0: "CMD_SUCCESS", 1: "INVALID_COMMAND", 2: "SRC_ADDR_ERROR", 3: "DST_ADDR_ERROR",
    4: "SRC_ADDR_NOT_MAPPED", 5: "DST_ADDR_NOT_MAPPED", 6: "COUNT_ERROR", 7: "INVALID_SECTOR",
    8: "SECTOR_NOT_BLANK", 9: "SECTOR_NOT_PREPARED_FOR_WRITE_OPERATION", 10: "COMPARE_ERROR",
    11: "BUSY", 12: "PARAM_ERROR", 13: "CODE_READ_PROTECTION_ENABLED", 14: "INVALID_CODE",
    15: "INVALID_BAUD_RATE", 16: "INVALID_STOP_BIT", 17: "CODE_READ_PROTECTION_LEVEL",
}


def _uuencode(data: bytes) -> list[str]:
    """把一段原始字节编码成 uuencode 行（含 CRLF 行尾）：行首长度字符 + 编码体。

    编码规则：每 3 字节转 4 字符，6 位一组（0~63）映射成 值+32 的可打印字符；
    0 编码成 `` ` ``（0x60，经典 uuencode 惯例）。注意是加法不是按位或——6 位值
    最大 63，``32 | 48 == 48`` 会丢掉低位的 32，只有 ``32 + 48 == 80`` 才对。
    """
    lines = []
    for start in range(0, len(data), LINE_BYTES):
        block = data[start:start + LINE_BYTES]
        padded = block + b"\x00" * (-len(block) % 3)

        def enc6(value: int) -> int:
            return 0x60 if value == 0 else value + 32

        chars = bytearray([len(block) + 32])
        for i in range(0, len(padded), 3):
            b0, b1, b2 = padded[i], padded[i + 1], padded[i + 2]
            chars += bytes([
                enc6(b0 >> 2),
                enc6(((b0 & 0x03) << 4) | (b1 >> 4)),
                enc6(((b1 & 0x0F) << 2) | (b2 >> 6)),
                enc6(b2 & 0x3F),
            ])
        lines.append(chars.decode("ascii") + "\r\n")
    return lines


def _uudecode(line: str) -> bytes:
    """解码一行 uuencode（不含行尾）：按行首长度字符取有效字节，剥掉补零。"""
    if not line:
        raise FlashError("收到空的 uuencode 行")
    count = ord(line[0]) - 32
    if count < 1 or count > LINE_BYTES or count > (len(line) - 1) * 3 // 4:
        raise FlashError(f"uuencode 行长度字符非法：{line[:1]!r}（行长 {len(line) - 1}）")
    body = line[1:]
    values = [0x00 if ch == "`" else ord(ch) - 32 for ch in body]
    out = bytearray()
    for i in range(0, len(values) - len(values) % 4, 4):
        c0, c1, c2, c3 = values[i:i + 4]
        out += bytes([
            ((c0 & 0x3F) << 2) | (c1 >> 4),
            ((c1 & 0x0F) << 4) | (c2 >> 2),
            ((c2 & 0x03) << 6) | c3,
        ])
    return bytes(out[:count])


def _sectors_for_range(start: int, size: int, flash_kb: int) -> tuple[int, int]:
    """覆盖 [start, start+size) 的扇区号范围；越界（超出芯片容量）报错。"""
    end_address = start + size - 1
    numbers = [n for n, lo, hi in SECTOR_TABLE if lo <= end_address and hi >= start]
    if not numbers:
        raise FlashError(f"地址范围 0x{start:X}~0x{end_address:X} 不落在任何 LPC17xx 扇区上")
    first, last = min(numbers), max(numbers)
    _, _, last_end = next(row for row in SECTOR_TABLE if row[0] == last)
    if last_end >= flash_kb * 1024:
        raise FlashError(
            f"固件超出芯片容量：写到 0x{last_end:X}，芯片只有 {flash_kb}KB（可在通道配置里把 flash_kb 调大）"
        )
    return first, last


class _IspLink:
    """ASCII 命令链路：按行读应答、按超时报错；DTR/RTS 控制 ISP 与复位引脚。"""

    def __init__(self, config: dict[str, Any]):
        try:
            import serial
        except ImportError as exc:
            raise FlashError("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        port = str(config.get("port") or "").strip()
        if not port:
            raise FlashError("未配置串口号（port）")
        self.port = port
        # ISP 协议是 8N1（无校验），与 STM32 的 8E1 不同
        self._serial = serial.Serial(
            port=port,
            baudrate=int(config.get("baudrate", 115200)),
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=0.05,
            write_timeout=2.0,
        )
        self._isp_dtr_low = bool(config.get("isp_dtr_low", True))
        self._reset_rts_low = bool(config.get("reset_rts_low", True))
        self._serial.reset_input_buffer()

    def _isp(self, low: bool) -> None:
        """设置 ISP(P2.10) 引脚电平：按极性把 DTR 调到对应状态（low=True 表示拉低进 ISP）。"""
        self._serial.dtr = low == self._isp_dtr_low

    def _reset(self, asserted: bool) -> None:
        """控制复位（asserted=True 按住复位）。"""
        self._serial.rts = asserted != self._reset_rts_low

    def enter_bootloader(self) -> None:
        """拉低 ISP → 脉冲复位 → 放开：芯片重启进 bootloader。"""
        self._isp(True)
        self._reset(True)
        time.sleep(0.06)
        self._reset(False)
        time.sleep(0.06)
        self._isp(False)

    def run_app(self) -> None:
        """脉冲复位（ISP 已放开）：正常模式重启进应用。"""
        self._reset(True)
        time.sleep(0.06)
        self._reset(False)

    def write(self, data: str | bytes) -> None:
        try:
            self._serial.write(data.encode("ascii") if isinstance(data, str) else data)
        except Exception as exc:
            raise FlashError(f"串口 {self.port} 写入失败：{exc}") from exc

    def read_line(self, timeout_s: float) -> str:
        """读一行（CRLF 结尾）；超时抛 FlashError。"""
        deadline = time.monotonic() + timeout_s
        chars = bytearray()
        while True:
            byte = self._serial.read(1)
            if byte:
                chars += byte
                if chars.endswith(b"\r\n"):
                    return chars[:-2].decode("ascii", errors="replace")
            if time.monotonic() >= deadline:
                raise FlashError(
                    f"等待 ISP 响应超时（{timeout_s:.1f}s），已收到 {chars!r}"
                )

    def command(self, text: str, timeout_s: float = 2.0) -> str:
        """发一条命令读应答：返回十进制返回码文本（``0`` 即成功）。"""
        self.write(text + "\r\n")
        return self.read_line(timeout_s)

    def run_command(self, text: str, timeout_s: float = 2.0) -> str:
        """发命令并校验返回码为 0，否则抛出带错误码名称的 FlashError。"""
        reply = self.command(text, timeout_s)
        try:
            code = int(reply.strip())
        except ValueError:
            return reply  # 非返回码文本（数据行）交调用方处理
        if code != 0:
            raise FlashError(f"ISP 命令「{text}」失败：{code}（{RETURN_CODES.get(code, '未知错误')}）")
        return reply

    def close(self) -> None:
        try:
            self._serial.close()
        except Exception:
            pass


def _open_link(config: dict[str, Any]) -> _IspLink:
    """打开串口链路（模块级函数，测试里 monkeypatch 它注入假串口）。"""
    return _IspLink(config)


def _synchronize(link: _IspLink, enter_mode: str) -> None:
    """进入 bootloader 并完成自动波特率同步（``?`` → ``Synchronized`` → ``OK``）。

    两种芯片状态都要兼容：
    - 刚复位进 bootloader（自动波特率未锁）：发 ``?`` 触发同步，芯片回 ``Synchronized``；
    - 已被别的工具同步过波特率（自动波特率已锁）：``?`` 被当无效命令回十进制码，
      补发 ``Synchronized`` 握手即可确认同步状态。

    开着回显（默认 ON）时设备会把收到的字符原样回发，所以这里按"读到什么"宽松判定。
    """
    if enter_mode == "dtr_rts":
        link.enter_bootloader()
    deadline = time.monotonic() + 12.0
    synchronized = False
    locked_command_mode = False  # 十进制返回码应答 = 波特率已锁、芯片在 ISP 命令模式
    while time.monotonic() < deadline and not (synchronized or locked_command_mode):
        # "?", "?"：第一个 ? 启动自动波特率测量（芯片静默），第二个 ? 提供测量位模式并
        # 完成同步（回 Synchronized）；随后 Synchronized\r\n 完成握手。已锁命令模式的
        # 芯片对三者都回十进制无效码 → 走命令模式分支
        for attempt_text in ("?", "?", "Synchronized\r\n"):
            link.write(attempt_text)
            try:
                reply = link.read_line(1.0)
            except FlashError:
                continue  # 读超时：换下一个探测词
            if "Synchronized" in reply:
                synchronized = True
                break
            # 回显开启时回复可能是「命令回显+返回码」（如 "?\r1"）：取最后一段判断
            text = reply.strip().rsplit("\r", 1)[-1].strip()
            if text.isdigit() and int(text) <= 17:
                # 十进制码（1 无效命令 ~ 17 范围类）：芯片在 ISP 命令模式且波特率已锁，
                # 不再可能自动波特率同步——直接按命令模式继续烧录
                locked_command_mode = True
                break
    if not synchronized and not locked_command_mode:
        raise FlashError(
            "同步失败：芯片没有回 Synchronized（确认已进入 bootloader：enter_mode=dtr_rts "
            "或人工按住 ISP 键复位；若芯片曾被其他工具同步过波特率，先复位芯片再烧）"
        )
    # 握手确认：只在刚完成自动波特率同步时需要；已锁命令模式的芯片把 Synchronized
    # 也当无效命令，直接跳过
    if synchronized:
        link.write("Synchronized\r\n")
        confirmed = False
        reply = ""
        confirm_deadline = time.monotonic() + 3.0
        while time.monotonic() < confirm_deadline:
            try:
                reply = link.read_line(1.0)
            except FlashError:
                break
            if "OK" in reply:
                confirmed = True
                break
            if "Synchronized" in reply:
                link.write("OK\r\n")
                continue
        if not confirmed:
            raise FlashError(f"同步握手未完成：{reply!r}")
    # 晶振频率（kHz）：ISP 只用它算自身波特率分频，保持当前波特率不变即可；
    # 已锁命令模式下 "12000" 是无效命令（回 1），与我们无关（不改波特率），忽略
    link.write("12000\r\n")
    reply = link.read_line(2.0)
    if not locked_command_mode and "OK" not in reply:
        raise FlashError(f"晶振频率应答异常：{reply!r}")
    # 关回显：回显开启的芯片会先回显命令本体再给返回码（如 "A 0\r0" 或连写的 "A 0OK"），
    # 读到带 OK 或以返回码 0 结尾的行才算关掉；之后的命令应答就是干净的返回码行
    link.write("A 0\r\n")
    confirmed = False
    reply = ""
    for _ in range(4):
        reply = link.read_line(2.0)
        if "OK" in reply or reply.strip().endswith("\r0") or reply.strip() == "0":
            confirmed = True
            break
    if not confirmed:
        raise FlashError(f"关闭回显失败：{reply!r}")


def _send_uuencoded(link: _IspLink, data: bytes, stage: str, checksum_format: str = "hex") -> None:
    """把一段数据按行发出去：每 20 行跟校验和，RESEND 时整组重发一次。

    checksum_format："hex"（默认，两位大写十六进制）或 "dec"（十进制）——个别芯片
    固件/协议实现对校验和行的解析不同，真机联调时用 checksum_format 配置切换。
    """
    lines = _uuencode(data)
    offset = 0
    group_start = 0
    group_sum = 0
    while offset < len(lines):
        line = lines[offset]
        # 校验和按"原始字节"累计：解码本行拿回编码前的字节再求和
        group_sum += sum(_uudecode(line.rstrip("\r\n")))
        link.write(line)
        offset += 1
        if offset % LINES_PER_CHECKSUM == 0 or offset == len(lines):
            checksum_line = f"{group_sum & 0xFF:02X}\r\n" if checksum_format == "hex" else f"{group_sum & 0xFF}\r\n"
            link.write(checksum_line)
            reply = link.read_line(2.0)
            if "OK" in reply:
                group_start = offset
                group_sum = 0
                continue
            if "RESEND" in reply:
                # 整组重发一次（UM10360 §32.7.4：校验和不匹配设备回 RESEND，主机应重传）
                for resend_line in lines[group_start:offset]:
                    link.write(resend_line)
                link.write(checksum_line)
                reply = link.read_line(2.0)
                if "OK" not in reply:
                    raise FlashError(f"{stage} 校验和重发后仍失败：{reply!r}")
                group_start = offset
                group_sum = 0
                continue
            raise FlashError(f"{stage} 数据被拒：{reply!r}")


def _receive_uuencoded(link: _IspLink, total: int, stage: str) -> bytes:
    """读回 total 字节的 uuencode 数据流：校验和行核对后回 OK，最后等返回码 0。

    行分类按长度：校验和行去掉空白后 ≤2 字符，数据行至少 5 字符（1 长度字符 +
    4 个编码字符）；数据行的行首字符本身可能是数字（字节数 16~25 的长度字符
    是 '0'~'9'），不能按首字符是不是数字来分类。
    """
    out = bytearray()
    group_sum = 0
    while True:
        line = link.read_line(2.0)
        text = line.strip()
        if text and len(text) <= 2 and all(c in "0123456789abcdefABCDEF" for c in text):
            # 校验和行（两位十六进制）
            expected = int(text, 16)
            if expected != (group_sum & 0xFF):
                link.write("RESEND\r\n")
                raise FlashError(f"{stage} 回读校验和不匹配（期望 {expected:02X} 实算 {group_sum & 0xFF:02X}）")
            link.write("OK\r\n")
            group_sum = 0
            if len(out) >= total:
                break
            continue
        try:
            raw = _uudecode(line)
        except FlashError:
            raise FlashError(f"{stage} 回读数据行异常：{line!r}") from None
        out += raw
        group_sum += sum(raw)
        if len(out) < total:
            continue
        # 收满后还差最后一段（≤20 行）的校验和：由下一轮循环的校验和分支确认后 break
    link.read_line(2.0)  # 数据流之后的 CMD_SUCCESS 返回码行
    return bytes(out[:total])


class LPCISPFlasher(BaseFlasher):
    """LPC17xx 串口 ISP 烧录：NXP UM10360 协议（同步/解锁/擦除/写 RAM/拷贝/回读/Go）。

    config 字段：port、baudrate（默认 115200）、enter_mode（manual|dtr_rts|auto_baud）、
    base_address（默认 0x0）、flash_kb（芯片容量，默认 512）、crystal_khz（默认 12000）、
    isp_dtr_low / reset_rts_low（自动复位电路极性）。
    """

    name = "lpc_isp"

    def probe(self) -> dict[str, Any]:
        """检查 pyserial 可用且串口号已配置。"""
        if importlib.util.find_spec("serial") is None:
            return {"ok": False, "message": "缺少 pyserial，请执行 uv sync --extra hardware"}
        if not str(self.config.get("port") or "").strip():
            return {"ok": False, "message": "未配置串口号（port）"}
        return {"ok": True, "message": f"已配置串口 {self.config['port']}（8N1 @ {self.config.get('baudrate', 115200)}）"}

    def resource_keys(self) -> list[str]:
        """烧录期间独占该串口（与生产测试、手动控制互斥）。"""
        return [serial_resource_key(self.config.get("port"))]

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """串口 ISP 主流程：同步 → 解锁 → 读 ID → 擦除 → 分块写 → 回读校验 → Go。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        try:
            base_address = int(str(self.config.get("base_address", "0x0")), 0)
        except ValueError as exc:
            raise FlashError(f"base_address 不是合法数字：{self.config.get('base_address')}") from exc
        if base_address % 512:
            raise FlashError(f"base_address 必须在 512 字节边界上（当前 0x{base_address:X}）")
        enter_mode = str(self.config.get("enter_mode", "manual")).strip().lower()
        if enter_mode not in {"manual", "dtr_rts", "auto_baud"}:
            raise FlashError(f"enter_mode 只支持 manual / dtr_rts / auto_baud，当前是 {enter_mode}")
        flash_kb = int(self.config.get("flash_kb", 512))
        # .hex 按 Intel HEX 解析成二进制（LPC 工具链常产出 hex）；.bin 按原始字节。
        # hex 里的起始地址必须与通道基地址一致（LPC 的 hex 从 0x0 起）
        data, hex_start = load_firmware_image(firmware["path"])
        if not data:
            raise FlashError(f"固件文件为空：{firmware['name']}")
        is_hex = Path(firmware["path"]).suffix.lower() == ".hex"
        if is_hex and hex_start != base_address:
            raise FlashError(
                f"HEX 起始地址 0x{hex_start:X} 与通道基地址 0x{base_address:X} 不一致："
                "确认导出的 hex 版本与烧录位置匹配，或调整通道的 base_address"
            )
        details: dict[str, Any] = {
            "base_address": base_address,
            "enter_mode": enter_mode,
            "format": "hex" if is_hex else "bin",
        }
        link = _open_link(self.config)
        try:
            self.connected = True
            self._tick(on_progress, 5, "同步 bootloader")
            _synchronize(link, enter_mode)
            link.run_command("U 23130")  # 解锁写/擦/Go（UM10360 表 571）
            part_id = self._read_part_id(link)
            if part_id:
                details["part_id"] = part_id
                details["chip"] = PART_IDS.get(part_id, f"Part ID {part_id}")
            sector_first, sector_last = _sectors_for_range(base_address, len(data), flash_kb)
            details["sectors"] = [sector_first, sector_last]
            self._tick(on_progress, 10, "准备并擦除扇区")
            link.run_command(f"P {sector_first} {sector_last}")
            # ISP 写 Flash 必须先擦（C 命令不做擦除），erase=False 时也擦目标扇区，仅跳过说明
            link.run_command(f"E {sector_first} {sector_last}", timeout_s=30.0)
            details["erased"] = True
            chunks = (len(data) + CHUNK_SIZE - 1) // CHUNK_SIZE
            for index in range(chunks):
                chunk = data[index * CHUNK_SIZE:(index + 1) * CHUNK_SIZE]
                chunk = chunk + b"\xFF" * (CHUNK_SIZE - len(chunk))  # C 命令要 256 的倍数，统一按 4KB 上传
                flash_addr = base_address + index * CHUNK_SIZE
                link.run_command(f"W {RAM_BUFFER} {CHUNK_SIZE}")
                _send_uuencoded(link, chunk, f"写入块 {index + 1}/{chunks}")
                first, last = _sectors_for_range(flash_addr, CHUNK_SIZE, flash_kb)
                link.run_command(f"P {first} {last}")
                link.run_command(f"C {flash_addr} {RAM_BUFFER} {CHUNK_SIZE}")
                if on_progress:
                    BaseFlasher._tick(on_progress, 10 + int((index + 1) / chunks * 75), f"写入 {index + 1}/{chunks} 块")
            message = f"LPC 串口烧录完成：{firmware['name']} v{firmware['version']}"
            details["verified"] = False
            if options["verify"]:
                # CRP 芯片回读被拒时 _verify_all 返回 False（记为无法校验，不算失败）
                details["verified"] = bool(self._verify_all(link, base_address, data, chunks, on_progress))
                if not details["verified"]:
                    details["verify_note"] = "芯片开启读保护（CRP），无法回读校验"
            if options["reset"]:
                self._tick(on_progress, 97, "复位运行")
                if enter_mode == "dtr_rts":
                    link.run_app()
                else:
                    # Go 之后设备可能不再回话（UM10360：Go 不保证回 CMD_SUCCESS），发完即走
                    link.write(f"G {base_address} T\r\n")
            self._tick(on_progress, 100, "完成")
            return {
                "ok": True,
                "backend": self.name,
                "firmware": firmware,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "message": message,
                "details": details,
                "finished_at": utc_now(),
            }
        except FlashError:
            raise
        except Exception as exc:
            raise FlashError(f"LPC 串口烧录失败：{exc}") from exc
        finally:
            try:
                link.close()
            except Exception:
                pass
            self.connected = False

    def _read_part_id(self, link: _IspLink) -> int:
        """读芯片 Part ID（J 命令）；失败不阻塞烧录（个别型号回码不同）。"""
        try:
            link.run_command("J")
            text = link.read_line(2.0).strip()
            return int(text) if text.isdigit() else 0
        except FlashError:
            return 0

    def _verify_all(self, link: _IspLink, base_address: int, data: bytes, chunks: int, on_progress: ProgressCallback | None) -> bool:
        """按 4KB 块 R 命令回读比对；CRP 开启时读回被拒，返回 False（记为无法校验而不是失败）。"""
        for index in range(chunks):
            flash_addr = base_address + index * CHUNK_SIZE
            want_len = min(CHUNK_SIZE, len(data) - index * CHUNK_SIZE)
            want = data[index * CHUNK_SIZE:index * CHUNK_SIZE + want_len]
            link.write(f"R {flash_addr} {CHUNK_SIZE}\r\n")
            first_line = link.read_line(2.0)
            if first_line.strip() != "0":
                code_text = first_line.strip()
                if code_text.isdigit() and int(code_text) == 13:
                    BaseFlasher._tick(on_progress, 90, "芯片开了读保护（CRP），跳过回读校验")
                    return False
                raise FlashError(f"回读块 {index + 1}/{chunks} 失败：{first_line!r}")
            got = _receive_uuencoded(link, CHUNK_SIZE, f"回读块 {index + 1}/{chunks}")
            if got[:want_len] != want:
                for offset, (a, b) in enumerate(zip(want, got)):
                    if a != b:
                        raise FlashError(
                            f"回读校验失败：块 {index + 1} 偏移 {offset}（0x{flash_addr + offset:X}）"
                            f"写入 0x{a:02X} 读回 0x{b:02X}"
                        )
            if on_progress:
                BaseFlasher._tick(on_progress, 85 + int((index + 1) / chunks * 10), f"校验 {index + 1}/{chunks} 块")
        return True


#: LPC17xx Part ID（J 命令返回的十进制值）→ 芯片名（UM10360 表 583）
PART_IDS = {
    638664503: "LPC1769",
    637615927: "LPC1768",
    637610039: "LPC1767",
    637615923: "LPC1766",
    637613875: "LPC1765",
    637606178: "LPC1764",
    621885239: "LPC1759",
    620838711: "LPC1758",
    620828451: "LPC1756",
    620828450: "LPC1754",
    620761377: "LPC1752",
    620761368: "LPC1751",
}
