"""ESP32-S3 等乐鑫芯片串口烧录（esptool 4.x 库封装）。

固件用「单文件整包」：ESP-IDF 构建后用 ``idf.py merge-bin``（或 esptool
``merge_bin``）把 bootloader / 分区表 / 应用合成一个完整镜像，烧到通道配置的
基地址（默认 0x0 整包地址或 0x10000 应用地址）。镜像头里的 flash 模式/频率/容量
在 merge 时已定好，烧录侧不再改动。

进入下载模式由 esptool 的复位时序自动完成（DTR/RTS 控制 EN/IO0 的经典电路，
connect_mode 可换 ``no_reset`` 适配手动进 boot 或 USB-CDC）。

默认走 ROM loader + 高速 stub：stub 下载用 deflate 压缩，4MB 镜像约几十秒；
配置 ``no_stub: true`` 时退回 ROM 模式（慢但兼容某些自制下载电路）。
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import time
import zlib
from pathlib import Path
from typing import Any

from ..comm_resources import serial_resource_key
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       save_flash_log, summarize_tool_error, validate_flash_request)
from ..utils import utc_now


class EsptoolFlasher(BaseFlasher):
    """乐鑫 ESP32 系列串口烧录：esptool 库连接、擦除、压缩写入、MD5 回读校验、硬复位。

    config 字段：port、baudrate（默认 921600）、base_address（默认 "0x0"，单文件
    整包烧 0x0；只烧应用镜像填 0x10000）、no_stub（默认 false）、connect_mode
    （默认 default_reset）、erase_guard（默认 true：检测到 Flash 加密/安全启动
    时拒绝擦除，防止把量产加密芯片刷成砖）。
    """

    name = "esptool"

    def probe(self) -> dict[str, Any]:
        """检查 esptool 已安装且串口号已配置。"""
        if importlib.util.find_spec("esptool") is None:
            return {"ok": False, "message": "缺少 esptool，请执行 uv sync --extra hardware"}
        if not str(self.config.get("port") or "").strip():
            return {"ok": False, "message": "未配置串口号（port）"}
        return {"ok": True, "message": f"esptool 可用（串口 {self.config['port']} @ {self.config.get('baudrate', 921600)}）"}

    def resource_keys(self) -> list[str]:
        """烧录期间独占该串口（与生产测试、手动控制互斥）。"""
        return [serial_resource_key(self.config.get("port"))]

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """esptool 烧录主流程，镜像 esptool CLI write_flash 的 ROM/默认路径。

        esptool 内部会 print 进度/日志：这里重定向到内存缓冲，出错时截尾附进
        错误消息，正常时截尾放进 details（页面上可见芯片型号等关键信息）。
        """
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        data = Path(firmware["path"]).read_bytes()
        if not data:
            raise FlashError(f"固件文件为空：{firmware['name']}")
        try:
            base_address = int(str(self.config.get("base_address", "0x0")), 0)
        except ValueError as exc:
            raise FlashError(f"base_address 不是合法数字：{self.config.get('base_address')}") from exc
        no_stub = bool(self.config.get("no_stub"))
        connect_mode = str(self.config.get("connect_mode", "default_reset"))
        log = io.StringIO()
        esp = None
        try:
            import esptool
            from esptool.cmds import detect_chip
            from esptool.util import FatalError
        except ImportError as exc:
            raise FlashError("缺少 esptool，请执行 uv sync --extra hardware") from exc

        def tick(percent: int, message: str) -> None:
            BaseFlasher._tick(on_progress, percent, message)

        try:
            with contextlib.redirect_stdout(log):
                tick(5, "连接芯片")
                esp = detect_chip(str(self.config.get("port")), baud=int(self.config.get("baudrate", 921600)), connect_mode=connect_mode)
                details: dict[str, Any] = {"chip": esp.CHIP_NAME, "stub": not no_stub}
                if not no_stub:
                    esp = esp.run_stub()
                tick(10, f"已连接 {esp.CHIP_NAME}")
                if options["erase"]:
                    self._guarded_erase(esp)
                    tick(15, "擦除 Flash")
                    esp.erase_flash()
                    tick(20, "擦除完成")
                address = base_address
                # esptool 写入前补齐 4 字节对齐（_update_image_flash_params 只在烧
                # bootloader 偏移时改镜像头；merge 整包的头部参数已定好，这里不动镜像）
                if len(data) % 4:
                    data += b"\xFF" * (4 - len(data) % 4)
                compress = not no_stub
                image = zlib.compress(data, 9) if compress else data
                flash_end = None
                if not esp.secure_download_mode:
                    with contextlib.suppress(Exception):
                        from esptool.cmds import detect_flash_size
                        from esptool.util import flash_size_bytes
                        flash_end = flash_size_bytes(detect_flash_size(esp))
                if flash_end is not None and address + len(data) > flash_end:
                    raise FlashError(
                        f"固件超出芯片容量：0x{address:X}+{len(data)} 字节 > {flash_end // 1024 // 1024}MB"
                        "（确认 merge-bin 的目标容量与芯片一致）"
                    )
                tick(25, f"写入固件 {firmware['name']}")
                if compress:
                    blocks = esp.flash_defl_begin(len(data), len(image), address)
                    seq, timeout = 0, None
                    while len(image) > 0:
                        block = image[0:esp.FLASH_WRITE_SIZE]
                        esp.flash_defl_block(block, seq, timeout=timeout)
                        seq += 1
                        image = image[esp.FLASH_WRITE_SIZE:]
                        tick(25 + int(seq / blocks * 60), f"写入 {seq}/{blocks} 块")
                    esp.flash_defl_finish(reboot=False)
                else:
                    blocks = esp.flash_begin(len(data), address)
                    seq = 0
                    while len(image) > 0:
                        block = image[0:esp.FLASH_WRITE_SIZE]
                        esp.flash_block(block + b"\xFF" * (esp.FLASH_WRITE_SIZE - len(block)), seq)
                        seq += 1
                        image = image[esp.FLASH_WRITE_SIZE:]
                        tick(25 + int(seq / blocks * 60), f"写入 {seq}/{blocks} 块")
                    if esp.IS_STUB:
                        esp.flash_finish(reboot=False)
                message = f"esptool 烧录完成：{firmware['name']} v{firmware['version']}"
                details["verified"] = False
                if options["verify"]:
                    tick(88, "MD5 回读校验")
                    digest = esp.flash_md5sum(address, len(data))
                    if digest != hashlib.md5(data).hexdigest():
                        raise FlashError("MD5 回读校验失败：Flash 内容与固件不一致")
                    details["verified"] = True
                else:
                    message += "（未校验）"
                if options["reset"]:
                    tick(97, "复位运行")
                    esp.hard_reset()
                tick(100, "完成")
                log_tail = log.getvalue().strip()[-500:]
                if log_tail:
                    details["log_tail"] = log_tail
                    details["log_file"] = save_flash_log(log.getvalue(), firmware["name"])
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
        except FatalError as exc:
            raw = log.getvalue().strip()
            detail = summarize_tool_error(f"{exc}\n{raw}") or "未知错误"
            failure_details = {"log_tail": raw[-2000:]}
            if raw:
                failure_details["log_file"] = save_flash_log(raw, firmware["name"])
            raise FlashError(f"esptool 烧录失败：{detail}", details=failure_details) from exc
        except Exception as exc:
            raw = log.getvalue().strip()
            detail = summarize_tool_error(str(exc)) or type(exc).__name__
            failure_details = {"log_tail": raw[-2000:]}
            if raw:
                failure_details["log_file"] = save_flash_log(raw, firmware["name"])
            raise FlashError(f"esptool 烧录失败：{detail}", details=failure_details) from exc
        finally:
            if esp is not None:
                try:
                    esp._port.close()
                except Exception:
                    pass
            self.connected = False

    def _guarded_erase(self, esp: Any) -> None:
        """擦除保护：检测到 Flash 加密或安全启动时拒绝（防止量产加密芯片被刷砖）。"""
        if not bool(self.config.get("erase_guard", True)):
            return
        try:
            if esp.CHIP_NAME == "ESP8266" or esp.secure_download_mode:
                return
            if esp.get_flash_encryption_enabled() or esp.get_secure_boot_enabled():
                raise FlashError(
                    "检测到 Flash 加密或安全启动已启用，擦除被拒绝（erase_guard）；"
                    "确认业务允许时可在通道配置里关闭 erase_guard"
                )
        except FlashError:
            raise
        except Exception:
            pass  # 个别芯片不支持这些查询：按不保护处理
