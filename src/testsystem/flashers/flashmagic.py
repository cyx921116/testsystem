"""LPC1768 等 NXP LPC 系列烧录（Flash Magic 命令行 fm.exe 封装）。

调用 Flash Magic（Embedded Systems Academy）的命令行接口烧录 NXP LPC 系列：
``fm.exe --device LPC1768 --serialport COM3 --baudrate 57600 --hardwareispentry
--erasedevice --program="<hex>" --verify="<hex>"``。

Flash Magic 对 LPC 系列的 autobaud/握手/校验处理打磨了二十多年，比自行实现
可靠（本系统早期的自实现串口 ISP 在真机写入阶段无法通过校验，已移除）。

工具随 Windows 发布包分发在程序目录 ``vendor/flash_magic/``（config 的
tool_path 留空即自动加载）；LPC1768 实测只在 57600 波特率下 autobaud 可靠。
烧录期间独占该串口（``serial:COMx``）。
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from ..comm_resources import serial_resource_key
from ..config import vendor_dir
from ..flasher import BaseFlasher, FlashError, ProgressCallback, find_firmware, validate_flash_request
from ..utils import utc_now

#: fm.exe 输出里的关键令牌 → 语义
SUCCESS_TOKEN = "RESULT: File verified"


class FlashMagicFlasher(BaseFlasher):
    """LPC 系列（LPC1768 等）串口烧录：调用 Flash Magic 命令行 fm.exe。

    config 字段：tool_path（fm.exe 完整路径；留空 = 程序自带的
    vendor/flash_magic/fm.exe）、device（器件名，默认 LPC1768）、serialport
    （串口号，必填）、baudrate（默认 57600——LPC1768 实测其他波特率 autobaud
    不可靠）、timeout_ms（默认 300000，整片擦除+烧录+校验需要几分钟）、
    extra_args（追加参数，可选）。
    """

    name = "flashmagic"

    #: 自带工具相对 vendor_dir 的位置
    BUNDLED_TOOL = "fm.exe"

    def probe(self) -> dict[str, Any]:
        """检查工具路径已配置且文件存在。"""
        tool, source = self._resolve_tool()
        if tool is None:
            return {"ok": False, "message": "未找到 Flash Magic 工具：请在通道参数里填 tool_path，"
                    "或把 fm.exe 放到程序目录 vendor/flash_magic/ 下"}
        if not tool.is_file():
            return {"ok": False, "message": f"Flash Magic 工具不存在：{tool}"}
        prefix = "自带" if source == "bundled" else "已配置"
        return {"ok": True, "message": f"{prefix}Flash Magic 工具：{tool}"}

    def resource_keys(self) -> list[str]:
        """烧录走串口：独占该串口（与生产测试、手动控制互斥）。"""
        return [serial_resource_key(self.config.get("serialport"))]

    # ---------- 配置与命令行 ----------

    def _resolve_tool(self) -> tuple[Path | None, str]:
        """解析 fm.exe 路径：显式 tool_path 优先，否则用程序自带的 vendor 工具。"""
        text = str(self.config.get("tool_path") or "").strip()
        if text:
            return Path(text), "configured"
        bundled = vendor_dir("flash_magic") / self.BUNDLED_TOOL
        return (bundled, "bundled") if bundled.is_file() else (None, "")

    def _command_line(self, firmware_path: str | None) -> str:
        """拼 Flash Magic 命令行：擦整个器件 → 烧录 hex → 校验。

        引号包住含空格的路径；整行交给 CreateProcess，避免参数转义吃掉引号。
        """
        tool, _source = self._resolve_tool()
        if tool is None:
            raise FlashError("未找到 Flash Magic 工具（tool_path 或 vendor/flash_magic/fm.exe）")
        if not tool.is_file():
            raise FlashError(f"Flash Magic 工具不存在：{tool}")
        serialport = str(self.config.get("serialport") or "").strip()
        if not serialport:
            raise FlashError("未配置串口号（serialport）")
        baudrate = str(self.config.get("baudrate", 57600)).strip() or "57600"
        device = str(self.config.get("device") or "LPC1768").strip() or "LPC1768"
        parts = [f'"{tool}"', f'--device "{device}"', f'--serialport "{serialport}"',
                 f"--baudrate {baudrate}", "--hardwareispentry"]
        # Flash Magic 按出现顺序执行任务：先擦整个器件，再烧录，再校验
        parts.append("--erasedevice")
        if firmware_path:
            parts.append(f'--program="{firmware_path}"')
            parts.append(f'--verify="{firmware_path}"')
        extra = str(self.config.get("extra_args") or "").strip()
        if extra:
            parts.append(extra)
        return " ".join(parts)

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """Flash Magic 烧录主流程：擦除 → 编程 → 校验（fm.exe 一条命令完成）。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        tool, source = self._resolve_tool()
        if tool is None:
            raise FlashError("未找到 Flash Magic 工具（tool_path 或 vendor/flash_magic/fm.exe）")
        if not tool.is_file():
            raise FlashError(f"Flash Magic 工具不存在：{tool}")
        firmware_path = str(Path(firmware["path"]).resolve())
        line = self._command_line(firmware_path)
        timeout_ms = int(options.get("timeout_ms") or self.config.get("timeout_ms", 300000))
        timeout_s = max(1, timeout_ms) / 1000
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        self._tick(on_progress, 10, "启动 Flash Magic（擦除 → 烧录 → 校验）")
        try:
            completed = subprocess.run(
                line,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                cwd=str(tool.parent),  # fm.exe 从自己的目录加载器件定义
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise FlashError(f"Flash Magic 超时（{timeout_ms} ms）——擦整片 + 烧录 + 校验可能需要更长时间，"
                             "可在通道参数里调大 timeout_ms") from exc
        except OSError as exc:
            raise FlashError(f"Flash Magic 启动失败：{exc}") from exc

        output = (completed.stdout or "") + (completed.stderr or "")
        verified = SUCCESS_TOKEN in output
        details: dict[str, Any] = {"device": str(self.config.get("device") or "LPC1768"),
                                   "serialport": str(self.config.get("serialport") or ""),
                                   "verified": verified}
        output_tail = output.strip()[-600:]
        if output_tail:
            details["log_tail"] = output_tail
        if completed.returncode != 0 or not verified:
            raise FlashError(
                f"Flash Magic 烧录失败（返回码 {completed.returncode}）："
                f"{output.strip()[-400:] or '无输出'}"
            )
        if options.get("reset") is False:
            details["reset_note"] = "Flash Magic 烧录完成后芯片自动复位运行，reset=false 已忽略"
        self._tick(on_progress, 100, "完成")
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": f"Flash Magic 烧录完成：{firmware['name']} v{firmware['version']}（已校验）",
            "details": details,
            "finished_at": utc_now(),
        }
