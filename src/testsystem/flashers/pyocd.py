"""SWD 调试器烧录（pyOCD 通用后端，覆盖 STM32 / LPC1768 等 Cortex-M 芯片）。

pyOCD 内置 Cortex-M 目标支持（STM32F1、LPC1768 等无需 Pack，开箱即用）；
其它型号给 ``pack`` 配 CMSIS Pack（.pack 文件）或 ``target`` 直接填器件名。
探针支持 CMSIS-DAP（DAPLink）、ST-Link、J-Link 等，多探针时用 ``probe_serial``
选择（``pyocd list`` 可查）。

注意：pyOCD 的编程器写完**不做回读校验**（FlashLoader 里校验仍是 TODO），本后端
在 ``verify`` 开启时自己按块 ``read_memory_block8`` 回读比对；.hex/.elf 固件按
格式自带地址，回读校验仅对 .bin（配 base_address）生效，其余格式明确标记未校验。
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from typing import Any

from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       resolve_flash_timeout_ms, summarize_tool_error, validate_flash_request)
from ..utils import utc_now


class PyOCDFlasher(BaseFlasher):
    """pyOCD SWD 烧录：连接探针、擦除、编程、回读校验（bin）、复位运行。

    config 字段：target（器件名，如 stm32f103rc / lpc1768，必填）、probe_serial
    （探针序列号，多个探针时选一个）、frequency（SWD 频率 Hz，默认 4000000）、
    base_address（.bin 烧录基地址，默认空 = 目标 Flash 起始）、pack（CMSIS Pack
    路径，可选）、chip_erase（auto|sector|chip，默认 auto）、connect_mode（默认
    halt：烧前停在复位向量，个别板子用 under_reset）、timeout_ms（总超时，
    默认 180000；显式填写时按保存值原样生效）。
    """

    name = "pyocd"

    def probe(self) -> dict[str, Any]:
        """检查 pyOCD 已安装且器件名已配置。"""
        if importlib.util.find_spec("pyocd") is None:
            return {"ok": False, "message": "缺少 pyocd，请执行 uv sync --extra hardware"}
        if not str(self.config.get("target") or "").strip():
            return {"ok": False, "message": "未配置目标器件（target），如 stm32f103rc / lpc1768"}
        return {"ok": True, "message": f"pyOCD 可用（目标 {self.config['target']}）"}

    def resource_keys(self) -> list[str]:
        """同一调试探针同一时刻只能被一方使用。"""
        serial = str(self.config.get("probe_serial") or "").strip()
        return [f"pyocd:{serial or 'default'}"]

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """pyOCD 烧录主流程：探针会话 → FileProgrammer → 回读校验 → 复位。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        timeout_ms, timeout_source = resolve_flash_timeout_ms(self.config, options, 180000)
        deadline = started + timeout_ms / 1000

        def check_deadline(stage: str) -> None:
            """总超时到点即终止（不依赖单步操作/外层看门狗）。"""
            if time.monotonic() > deadline:
                raise FlashError(
                    f"pyOCD 烧录超时（{timeout_ms} ms）：卡在“{stage}”"
                    "——检查探针/连接线，或在烧录参数里调大 timeout_ms"
                )

        target = str(self.config.get("target") or "").strip()
        if not target:
            raise FlashError("未配置目标器件（target）")
        firmware_path = Path(firmware["path"])
        is_bin = firmware_path.suffix.lower() == ".bin"
        try:
            base_address = int(str(self.config.get("base_address", "0")), 0) if str(self.config.get("base_address") or "").strip() else None
        except ValueError as exc:
            raise FlashError(f"base_address 不是合法数字：{self.config.get('base_address')}") from exc
        data = firmware_path.read_bytes()
        if not data:
            raise FlashError(f"固件文件为空：{firmware['name']}")

        def tick(percent: int, message: str) -> None:
            BaseFlasher._tick(on_progress, percent, message)

        try:
            from pyocd.core.exceptions import Error as PyOCDError
            from pyocd.core.helpers import ConnectHelper
        except ImportError as exc:
            raise FlashError("缺少 pyocd，请执行 uv sync --extra hardware") from exc

        session_options: dict[str, Any] = {
            "target_override": target,
            "frequency": int(self.config.get("frequency", 4000000)),
            "hide_programming_progress": True,  # 进度走我们自己的回调（进度窗口按块合成）
        }
        pack = str(self.config.get("pack") or "").strip()
        if pack:
            session_options["pack"] = pack
        connect_mode = str(self.config.get("connect_mode") or "").strip()
        if connect_mode:
            session_options["connect_mode"] = connect_mode
        session = None
        try:
            check_deadline("连接调试探针")
            tick(5, "连接调试探针")
            session = ConnectHelper.session_with_chosen_probe(
                blocking=False, return_first=True,
                unique_id=str(self.config.get("probe_serial") or "").strip() or None,
                options=session_options,
            )
            if session is None:
                raise FlashError("未找到 pyOCD 调试探针（确认 CMSIS-DAP / ST-Link 已插好且驱动正常）")
            with session:
                tick(10, f"已连接目标 {target}")
                session.open()

                def progress(fraction: float) -> None:
                    """pyOCD 的进度回调：0.0~1.0 的比例，折算进 15%~80% 区间。"""
                    tick(15 + int(max(0.0, min(fraction, 1.0)) * 65), "写入固件")

                from pyocd.flash.file_programmer import FileProgrammer

                programmer = FileProgrammer(
                    session,
                    progress=progress,
                    chip_erase=str(self.config.get("chip_erase") or "auto") or None,
                    smart_flash=bool(self.config.get("smart_flash", True)),
                )
                kwargs: dict[str, Any] = {}
                if is_bin and base_address is not None:
                    kwargs["base_address"] = base_address
                elif not is_bin and base_address is not None:
                    raise FlashError("base_address 仅对 .bin 固件生效；.hex/.elf 按文件内地址烧录")
                if options["erase"]:
                    tick(12, "擦除/编程（pyOCD 按需擦除）")
                check_deadline("写入固件")
                programmer.program(str(firmware_path), **kwargs)
                check_deadline("写入固件完成")
                message = f"pyOCD 烧录完成：{firmware['name']} v{firmware['version']}"
                details: dict[str, Any] = {"target": target, "verified": False,
                                           "timeout_ms": timeout_ms, "timeout_source": timeout_source}
                if options["verify"] and is_bin and base_address is not None:
                    tick(85, "回读校验")
                    self._verify(session, base_address, data, on_progress, check_deadline)
                    details["verified"] = True
                elif options["verify"]:
                    details["verify_note"] = ".hex/.elf 固件按文件内地址烧录，未做回读校验"
                    message += "（未校验）"
                if options["reset"]:
                    check_deadline("复位运行")
                    tick(97, "复位运行")
                    session.target.reset()
                tick(100, "完成")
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
        except PyOCDError as exc:
            detail = summarize_tool_error(str(exc)) or "未知错误"
            raise FlashError(f"pyOCD 烧录失败：{detail}") from exc
        except Exception as exc:
            detail = summarize_tool_error(str(exc)) or type(exc).__name__
            raise FlashError(f"pyOCD 烧录失败：{detail}") from exc
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            self.connected = False

    def _verify(self, session: Any, address: int, data: bytes, on_progress: ProgressCallback | None,
                check_deadline: Any = None) -> None:
        """按 1KB 块回读比对（pyOCD 编程器本身不带校验）；注：erase=True 时 smart_flash 关掉逐页比对。"""
        target = session.target
        chunk_size = 1024
        total = (len(data) + chunk_size - 1) // chunk_size
        for index in range(total):
            if check_deadline is not None:
                check_deadline("回读校验")
            chunk = data[index * chunk_size:(index + 1) * chunk_size]
            got = bytes(target.read_memory_block8(address + index * chunk_size, len(chunk)))
            if got != chunk:
                offset = index * chunk_size
                raise FlashError(f"回读校验失败：偏移 0x{address + offset:X}（写 {chunk[:4].hex(' ')} / 读 {got[:4].hex(' ')}）")
            if on_progress:
                BaseFlasher._tick(on_progress, 85 + int((index + 1) / total * 10), f"校验 {index + 1}/{total} 块")
