"""STM32 串口 ISP 烧录（ST AN3155 USART bootloader 协议，纯 pyserial 实现）。

芯片在 BOOT0=1 下复位后进入系统存储器的 ROM bootloader，通过 USART 按 AN3155 协议
烧录：0x7F 同步 → Get ID → 擦除（扩展 0x44 / 标准 0x43 自动回退）→ 写内存 0x31 →
读回校验 0x11 → Go / 复位运行。偶校验 8E1，ACK=0x79，NAK=0x1F。

进入 bootloader 的两种方式（enter_mode）：
- ``manual``：人工把 BOOT0 拉高再复位（跳线/治具按键），随后点烧录；
- ``dtr_rts``：自动复位电路，DTR→BOOT0、RTS→NRST（一键下载电路），本模块自动拉
  BOOT0、脉冲复位、烧完再放 BOOT0 复位进应用。线路极性因板而异，用
  ``boot0_dtr_high`` / ``reset_rts_low`` 调整。

读保护芯片（读回全是 0xFF/拒绝读）配置 ``unprotect: true``：走 Readout Unprotect
（0x76）后 bootloader 会整片擦除并自动复位，本模块重新同步后继续烧录——解除读保护
等于清空整片 Flash，必须确认业务允许。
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

#: AN3155 固定值
ACK = 0x79
NAK = 0x1F
SYNC = 0x7F

#: Write/Read Memory 每帧的最大字节数（AN3155：N ≤ 256，帧里发 N-1）
FRAME_SIZE = 256

#: 常见 PID（Get ID 返回）→ 芯片名；未收录的以十六进制展示
CHIP_IDS = {
    0x410: "STM32F101/102/103 低密度",
    0x412: "STM32F101/102/103 中密度",
    0x414: "STM32F101/102/103 高密度",
    0x416: "STM32F101/102/103 互联型 HD",
    0x418: "STM32F105/107 互联型",
    0x420: "STM32F100 低密度值线",
    0x422: "STM32F100 中密度值线",
    0x428: "STM32F100 高密度值线",
    0x430: "STM32F101/102/103 超高密度 XL",
    0x440: "STM32F051/052/031",
    0x444: "STM32F0",
    0x447: "STM32F07x",
    0x448: "STM32F37x",
    0x432: "STM32F334/F303",
    0x438: "STM32F334/F303 高密度",
    0x421: "STM32L151/152 中密度",
    0x431: "STM32L151/152 高密度",
    0x435: "STM32L4xx",
    0x470: "STM32L0 中密度",
    0x471: "STM32L0 值线",
    0x457: "STM32F2xx",
    0x419: "STM32F42x/43x",
    0x433: "STM32F401xD/E",
    0x434: "STM32F469/479",
    0x449: "STM32F74x/75x",
    0x451: "STM32F76x/77x",
    0x458: "STM32H7xx",
}


def _xor(data: bytes) -> int:
    """帧校验：全部字节的异或（AN3155 的 checksum）。"""
    value = 0
    for byte in data:
        value ^= byte
    return value


def _address_frame(address: int) -> bytes:
    """4 字节大端地址 + 异或校验（Go/写/读共用的地址帧）。"""
    payload = address.to_bytes(4, "big")
    return payload + bytes([_xor(payload)])


class _Link:
    """烧录期间独占的串口连接：整帧读、按超时报错，DTR/RTS 控制 BOOT0 与复位。"""

    def __init__(self, config: dict[str, Any]):
        try:
            import serial
        except ImportError as exc:
            raise FlashError("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        port = str(config.get("port") or "").strip()
        if not port:
            raise FlashError("未配置串口号（port）")
        self.port = port
        # AN3155 要求 8 位数据 + 偶校验 + 1 停止位（8E1）
        self._serial = serial.Serial(
            port=port,
            baudrate=int(config.get("baudrate", 115200)),
            bytesize=8,
            parity="E",
            stopbits=1,
            timeout=0.05,
            write_timeout=2.0,
        )
        self._boot0_dtr_high = bool(config.get("boot0_dtr_high", True))
        self._reset_rts_low = bool(config.get("reset_rts_low", True))
        self._serial.reset_input_buffer()

    # ---------- BOOT0 / 复位控制（自动复位电路） ----------

    def _boot0(self, high: bool) -> None:
        """设置 BOOT0 电平：按线路极性把 DTR 调到对应状态。"""
        self._serial.dtr = high == self._boot0_dtr_high

    def _reset(self, asserted: bool) -> None:
        """控制复位：按极性把 RTS 调到对应状态（asserted=True 表示按住复位）。"""
        self._serial.rts = asserted != self._reset_rts_low

    def enter_bootloader(self) -> None:
        """拉高 BOOT0 → 脉冲复位 → 放开复位：芯片以 bootloader 模式重启。"""
        self._boot0(True)
        self._reset(True)
        time.sleep(0.06)
        self._reset(False)
        time.sleep(0.06)

    def run_app(self) -> None:
        """放低 BOOT0 → 脉冲复位：正常模式重启进应用。"""
        self._boot0(False)
        self._reset(True)
        time.sleep(0.06)
        self._reset(False)

    # ---------- 收发 ----------

    def write(self, data: bytes) -> None:
        try:
            self._serial.write(data)
        except Exception as exc:
            raise FlashError(f"串口 {self.port} 写入失败：{exc}") from exc

    def read_exact(self, size: int, timeout_s: float) -> bytes:
        """读满 size 字节；超时抛 FlashError（bootloader 没按预期回话）。"""
        deadline = time.monotonic() + timeout_s
        buffer = bytearray()
        while len(buffer) < size:
            chunk = self._serial.read(size - len(buffer))
            if chunk:
                buffer.extend(chunk)
            if time.monotonic() >= deadline:
                raise FlashError(f"等待 bootloader 响应超时（{timeout_s:.1f}s，已收 {len(buffer)} 字节）")
        return bytes(buffer)

    def read_ack(self, timeout_s: float) -> bool:
        """读一个应答字节：ACK 返回 True，NAK 返回 False，其余报错。"""
        byte = self.read_exact(1, timeout_s)[0]
        if byte == ACK:
            return True
        if byte == NAK:
            return False
        raise FlashError(f"bootloader 应答异常：0x{byte:02X}（应为 ACK 0x79 / NAK 0x1F）")

    def expect_ack(self, stage: str, timeout_s: float) -> None:
        """要求 ACK 的场合：NAK 直接给出阶段名便于定位。"""
        if not self.read_ack(timeout_s):
            raise FlashError(f"bootloader 在「{stage}」阶段拒绝命令（NAK）")

    def close(self) -> None:
        try:
            self._serial.close()
        except Exception:
            pass


def _open_link(config: dict[str, Any]) -> _Link:
    """打开串口连接（模块级函数，测试里 monkeypatch 它注入假串口）。"""
    return _Link(config)


class STM32ISPFlasher(BaseFlasher):
    """STM32 串口 ISP 烧录：AN3155 bootloader 协议（同步/擦除/写入/校验/Go）。

    config 字段：port、baudrate（默认 115200）、enter_mode（manual|dtr_rts）、
    base_address（默认 0x08000000）、unprotect（解除读保护，默认 false）、
    erase_timeout_ms（默认 60000）、boot0_dtr_high / reset_rts_low（复位电路极性）。
    """

    name = "stm32_isp"

    def probe(self) -> dict[str, Any]:
        """检查 pyserial 可用且串口号已配置；真实连通性烧录时按协议时序验证。"""
        if importlib.util.find_spec("serial") is None:
            return {"ok": False, "message": "缺少 pyserial，请执行 uv sync --extra hardware"}
        if not str(self.config.get("port") or "").strip():
            return {"ok": False, "message": "未配置串口号（port）"}
        return {"ok": True, "message": f"已配置串口 {self.config['port']}（8E1 @ {self.config.get('baudrate', 115200)}）"}

    def resource_keys(self) -> list[str]:
        """烧录期间独占该串口（与生产测试、手动控制互斥）。"""
        return [serial_resource_key(self.config.get("port"))]

    # ---------- 协议步骤 ----------

    def _sync(self, link: _Link, attempts: int = 3) -> None:
        """发 0x7F 同步：bootloader 收到后回 ACK；重试几次以对齐上电时序。"""
        last = ""
        for _ in range(attempts):
            try:
                link.write(bytes([SYNC]))
                link.expect_ack("同步（0x7F）", 2.0)
                return
            except FlashError as exc:
                last = str(exc)
                time.sleep(0.2)
        raise FlashError(f"同步失败：{last}（确认芯片已进入 bootloader：enter_mode/dtr_rts 或人工 BOOT0=1 复位）")

    def _get_id(self, link: _Link) -> int:
        """Get ID（0x02）：读回 2 字节 PID。"""
        link.write(bytes([0x02, 0xFD]))
        link.expect_ack("Get ID 命令", 2.0)
        count = link.read_exact(1, 2.0)[0] + 1
        payload = link.read_exact(count, 2.0)
        link.read_exact(1, 2.0)  # 帧尾校验字节，不再细究
        if count < 2:
            raise FlashError(f"Get ID 响应异常：仅 {count} 字节")
        return int.from_bytes(payload[-2:], "big")

    def _unprotect(self, link: _Link) -> None:
        """Readout Unprotect（0x76）：bootloader 整片擦除后自动复位，重新同步继续。"""
        link.write(bytes([0x76, 0x89]))
        link.expect_ack("读保护解除命令", 2.0)
        # bootloader 擦除完会复位自身，串口保持打开即可；轮询同步直到它回来（整片擦除可能要几十秒）
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                link.write(bytes([SYNC]))
                link.expect_ack("解除读保护后的重新同步", 1.0)
                return
            except FlashError:
                continue
        raise FlashError("解除读保护后 bootloader 未恢复（60s），请手动复位后重试")

    def _erase(self, link: _Link, erase_timeout_ms: int) -> str:
        """擦除：优先扩展命令 0x44 整片擦，NAK 时回退标准命令 0x43；返回实际用的命令名。"""
        erase_timeout = max(erase_timeout_ms, 1000) / 1000
        link.write(bytes([0x44, 0xBB]))
        if link.read_ack(2.0):
            # 扩展擦除的全片擦除：地址域 0xFFFF，校验 0x00
            link.write(bytes([0xFF, 0xFF, 0x00]))
            link.expect_ack("扩展整片擦除", erase_timeout)
            return "extended"
        link.write(bytes([0x43, 0xBC]))
        if not link.read_ack(2.0):
            raise FlashError("芯片不支持扩展擦除（0x44）也不支持标准擦除（0x43）")
        # 标准擦除的全片擦除：页数域 0xFF，校验 0x00
        link.write(bytes([0xFF, 0x00]))
        link.expect_ack("标准整片擦除", erase_timeout)
        return "standard"

    def _write_all(self, link: _Link, address: int, data: bytes, on_progress: ProgressCallback | None) -> int:
        """按 256 字节帧写入固件，返回帧数；进度从 20% 推进到 88%。"""
        total = (len(data) + FRAME_SIZE - 1) // FRAME_SIZE
        for index in range(total):
            chunk = data[index * FRAME_SIZE:(index + 1) * FRAME_SIZE]
            frame = bytes([len(chunk) - 1]) + chunk + bytes([_xor(bytes([len(chunk) - 1]) + chunk)])
            address_bytes = _address_frame(address + index * FRAME_SIZE)
            for attempt in (1, 2):
                try:
                    link.write(bytes([0x31, 0xCE]))
                    link.expect_ack("写内存命令", 2.0)
                    link.write(address_bytes)
                    link.expect_ack("写内存地址", 2.0)
                    link.write(frame)
                    link.expect_ack("写内存数据", 2.0)
                    break
                except FlashError:
                    if attempt == 2:
                        raise
                    # 偶发线路干扰：整帧重发一次（bootloader 收到坏帧会 NAK，可重试）
            if on_progress:
                BaseFlasher._tick(on_progress, 20 + int((index + 1) / total * 68), f"写入 {index + 1}/{total} 块")
        return total

    def _verify_all(self, link: _Link, address: int, data: bytes, on_progress: ProgressCallback | None) -> None:
        """按 256 字节帧读回比对（Read Memory 0x11）。"""
        total = (len(data) + FRAME_SIZE - 1) // FRAME_SIZE
        for index in range(total):
            chunk = data[index * FRAME_SIZE:(index + 1) * FRAME_SIZE]
            length_byte = len(chunk) - 1
            link.write(bytes([0x11, 0xEE]))
            link.expect_ack("读内存命令", 2.0)
            link.write(_address_frame(address + index * FRAME_SIZE))
            link.expect_ack("读内存地址", 2.0)
            link.write(bytes([length_byte, _xor(bytes([length_byte]))]))
            got = link.read_exact(len(chunk), 2.0)
            if got != chunk:
                offset = index * FRAME_SIZE
                raise FlashError(
                    f"回读校验失败：偏移 0x{offset:X} 处不一致（写 {chunk[:4].hex(' ')} / 读 {got[:4].hex(' ') }）"
                )
            if on_progress:
                BaseFlasher._tick(on_progress, 88 + int((index + 1) / total * 8), f"校验 {index + 1}/{total} 块")

    def _go(self, link: _Link, address: int) -> None:
        """Go（0x21）：bootloader 跳到应用入口。"""
        link.write(bytes([0x21, 0xDE]))
        link.expect_ack("Go 命令", 2.0)
        link.write(_address_frame(address))
        link.expect_ack("Go 地址", 2.0)

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """串口 ISP 烧录主流程：同步 → （去保护）→ 擦除 → 写入 → 校验 → 复位/Go。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        # .hex 按 Intel HEX 解析成二进制（起始地址须与基地址一致，STM32 的 hex 从 0x08000000 起）；.bin 按原始字节
        is_hex = Path(firmware["path"]).suffix.lower() == ".hex"
        data, hex_start = load_firmware_image(firmware["path"])
        if not data:
            raise FlashError(f"固件文件为空：{firmware['name']}")
        if is_hex and hex_start != base_address:
            raise FlashError(
                f"HEX 起始地址 0x{hex_start:X} 与通道基地址 0x{base_address:X} 不一致："
                "确认导出的 hex 版本与烧录位置匹配，或调整通道的 base_address"
            )
        try:
            base_address = int(str(self.config.get("base_address", "0x08000000")), 0)
        except ValueError as exc:
            raise FlashError(f"base_address 不是合法数字：{self.config.get('base_address')}") from exc
        enter_mode = str(self.config.get("enter_mode", "manual")).strip().lower()
        if enter_mode not in {"manual", "dtr_rts"}:
            raise FlashError(f"enter_mode 只支持 manual / dtr_rts，当前是 {enter_mode}")
        erase_timeout_ms = int(self.config.get("erase_timeout_ms", 60000))
        details: dict[str, Any] = {"base_address": base_address, "enter_mode": enter_mode}
        link = _open_link(self.config)
        try:
            self.connected = True
            if enter_mode == "dtr_rts":
                link.enter_bootloader()
            self._tick(on_progress, 5, "同步 bootloader")
            self._sync(link)
            pid = self._get_id(link)
            details["chip_id"] = f"0x{pid:04X}"
            details["chip"] = CHIP_IDS.get(pid, f"PID 0x{pid:04X}")
            self._tick(on_progress, 8, f"已连接 {details['chip']}")
            if bool(self.config.get("unprotect")):
                self._tick(on_progress, 10, "解除读保护（整片擦除）")
                self._unprotect(link)
                self._get_id(link)
                details["unprotected"] = True
            if options["erase"]:
                self._tick(on_progress, 15, "擦除 Flash")
                details["erase_command"] = self._erase(link, erase_timeout_ms)
            blocks = self._write_all(link, base_address, data, on_progress)
            message = f"STM32 串口烧录完成：{firmware['name']} v{firmware['version']}"
            details["verified"] = False
            if options["verify"]:
                self._verify_all(link, base_address, data, on_progress)
                details["verified"] = True
            else:
                message += "（未校验）"
            details["blocks"] = blocks
            if options["reset"]:
                self._tick(on_progress, 97, "复位运行")
                if enter_mode == "dtr_rts":
                    link.run_app()
                else:
                    self._go(link, base_address)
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
            raise FlashError(f"STM32 串口烧录失败：{exc}") from exc
        finally:
            try:
                link.close()
            except Exception:
                pass
            self.connected = False
