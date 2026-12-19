"""CC2530 等 TI CC 系列（SmartRF Flash Programmer 命令行）烧录。

调用 TI SmartRF Flash Programmer 自带的 `SmartRFProgConsole.exe`：
``SmartRFProgConsole.exe S EPV F="<固件.hex>"``（S=通过 USB 调试器烧 SoC，
EPV=擦除+烧录+校验）。工具通过 CC Debugger 自动识别芯片，不需要在命令行指定型号。

工具随 Windows 发布包分发在程序目录 ``vendor/cc_tool/smartrf_flash_programmer/``
（config 的 tool_path 留空即自动加载）；也可以填本机安装目录或 exe 完整路径。
CC Debugger 是 USB 独占设备：一台电脑同时只跑一个通道（``cc2530:local``）。
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..config import vendor_dir
from ..flasher import (
    BaseFlasher,
    FlashError,
    ProgressCallback,
    find_firmware,
    resolve_flash_timeout_ms,
    save_flash_log,
    summarize_tool_error,
    validate_flash_request,
)
from ..utils import utc_now

#: 支持的动作（见 SmartRFProgConsole 帮助）：
#: P 烧录 / EP 擦除+烧录 / EPV 擦除+烧录+校验 / PV 追加烧录+校验 / V 校验 / CE 整片擦除
ALLOWED_ACTIONS = {"P", "EP", "EPV", "PV", "V", "CE"}

#: SmartRF 只接受 Intel HEX（.hex）或 merge 文件（.hem）
ALLOWED_SUFFIXES = {".hex", ".hem"}


class CC2530Flasher(BaseFlasher):
    """CC2530 / CC 系列：调用 SmartRF Flash Programmer 命令行（CC Debugger 自动识别芯片）。

    config 字段：tool_path（SmartRFProgConsole.exe 或它的 bin 安装目录；留空用自带的
    vendor/cc_tool/smartrf_flash_programmer/bin/SmartRFProgConsole.exe）、action
    （烧录动作，默认 auto：按请求的擦除/校验选项选 EPV/EP/PV/P）、board_id（多块
    EB 时填板号，留空任意）、timeout_ms（总超时，默认 60000；显式填写时按保存值
    原样生效）、extra_args（追加参数，可选）。
    """

    name = "cc2530"
    serial_port_key = None

    #: 自带工具相对 vendor/cc_tool/ 的位置
    BUNDLED_TOOL = Path("smartrf_flash_programmer") / "bin" / "SmartRFProgConsole.exe"

    def probe(self) -> dict[str, Any]:
        """检查工具文件存在且能启动（打印 SmartRF 版本横幅即可；不要求接调试器）。"""
        tool, source = self._resolve_tool()
        if tool is None:
            return {
                "ok": False,
                "message": "未找到 SmartRF Flash Programmer：请在通道参数里填 tool_path，"
                "或把工具目录放到程序目录 vendor/cc_tool/smartrf_flash_programmer/ 下",
            }
        if not tool.is_file():
            return {"ok": False, "message": f"SmartRF 工具不存在：{tool}"}
        try:
            completed = subprocess.run(
                [str(tool)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                cwd=str(tool.parent),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "message": f"SmartRF 工具启动失败：{exc}"}
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        if "SmartRF" not in output and completed.returncode not in (0, 1, 2):
            return {
                "ok": False,
                "message": f"SmartRF 工具异常（返回码 {completed.returncode}）："
                f"{summarize_tool_error(output) or '无输出'}",
            }
        prefix = "自带" if source == "bundled" else "已配置"
        return {
            "ok": True,
            "message": f"{prefix}SmartRF Flash Programmer：{tool}；接 CC Debugger 后由工具自动识别芯片",
        }

    def resource_keys(self) -> list[str]:
        """CC Debugger 没有命令行多设备选择：一台电脑同时只跑一个 CC2530 烧录。"""
        return ["cc2530:local"]

    # ---------- 配置与命令行 ----------

    def _resolve_tool(self) -> tuple[Path | None, str]:
        """解析工具路径：显式 tool_path 优先（可填 exe 或安装目录），否则用自带工具。"""
        text = str(self.config.get("tool_path") or "").strip()
        if text:
            path = Path(text)
            if path.is_dir():
                path = path / "SmartRFProgConsole.exe"
            return path, "configured"
        bundled = vendor_dir("cc_tool") / self.BUNDLED_TOOL
        return (bundled, "bundled") if bundled.is_file() else (None, "")

    def _action(self, options: dict[str, Any]) -> str:
        """烧录动作：配置了 action 就用配置；auto 时按请求的擦除/校验选项推导。"""
        configured = str(self.config.get("action") or "auto").strip().upper()
        if configured and configured != "AUTO":
            if configured not in ALLOWED_ACTIONS:
                raise FlashError(f"不支持的 SmartRF 烧录动作：{configured}")
            return configured
        erase = bool(options.get("erase", True))
        verify = bool(options.get("verify", True))
        if erase and verify:
            return "EPV"
        if erase:
            return "EP"
        return "PV" if verify else "P"

    def _target(self) -> str:
        """目标参数：默认 S（USB 调试器烧 SoC）；board_id 用于多块 EB 时指定板号。"""
        text = str(self.config.get("board_id") or "").strip()
        if not text:
            return "S"
        try:
            board = int(text)
        except ValueError as exc:
            raise FlashError(f"board_id 必须是数字（EB 板号）：{text}") from exc
        if board < 0:
            raise FlashError(f"board_id 不能为负数：{board}")
        return f"S({board})"

    def _command_line(self, firmware_path: Path, action: str) -> str:
        """拼命令行：``"<exe>" S EPV F="<hex>"``；路径带空格也能被工具正确解析。"""
        tool, _source = self._resolve_tool()
        if tool is None:
            raise FlashError("未配置 SmartRF 工具路径（tool_path），也找不到自带的 vendor/cc_tool 工具")
        if not tool.is_file():
            raise FlashError(f"SmartRF 工具不存在：{tool}")
        parts = [f'"{tool}"', self._target(), action, f'F="{firmware_path}"']
        extra = str(self.config.get("extra_args") or "").strip()
        if extra:
            parts.append(extra)
        return " ".join(parts)

    # ---------- 执行 ----------

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """烧录一个固件：单次调用 SmartRFProgConsole；返回码 0 且输出带 OK 才算成功。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        firmware_path = Path(firmware["path"]).resolve()
        if firmware_path.suffix.lower() not in ALLOWED_SUFFIXES:
            raise FlashError(
                f"SmartRF 只支持 Intel HEX（.hex / .hem）固件：{firmware['name']} 不是 HEX，"
                "请先把 .bin 转成 .hex 再登记"
            )
        action = self._action(request["options"])
        line = self._command_line(firmware_path, action)
        tool, _source = self._resolve_tool()
        assert tool is not None
        timeout_ms, timeout_source = resolve_flash_timeout_ms(self.config, request["options"], 60000)
        timeout = timeout_ms / 1000
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        started = time.monotonic()
        self._tick(on_progress, 5, "启动 SmartRF Flash Programmer")
        done = threading.Event()

        def heartbeat() -> None:
            # 工具不报逐块进度：每 2 秒刷一次“已 N 秒”，烧录台卡死检测能看到还活着
            while not done.wait(2.0):
                self._tick(on_progress, 30, f"SmartRF 烧录中… 已 {int(time.monotonic() - started)} 秒")

        threading.Thread(target=heartbeat, name="cc2530-heartbeat", daemon=True).start()
        try:
            completed = subprocess.run(
                line,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(tool.parent),  # 工具从自己的目录找 DLL
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raw = b""
            if isinstance(exc.stdout, bytes):
                raw += exc.stdout
            if isinstance(exc.stderr, bytes):
                raw += exc.stderr
            output = raw.decode("utf-8", "replace")
            log_file = save_flash_log(f"{line}\n\n{output}", firmware["name"], self.name)
            raise FlashError(
                f"SmartRF 烧录超时（{timeout_ms} ms）：检查 CC Debugger 是否掉线、"
                "目标板是否上电，确认后重试",
                details={"log_file": log_file, "log_tail": output[-2000:], "action": action,
                         "timeout_ms": timeout_ms, "timeout_source": timeout_source},
            ) from exc
        except OSError as exc:
            raise FlashError(f"SmartRF 工具启动失败：{exc}") from exc
        finally:
            done.set()
        duration_ms = int((time.monotonic() - started) * 1000)
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        code = completed.returncode & 0xFFFFFFFF
        log_file = save_flash_log(f"{line}\n\n{output}", firmware["name"], self.name) if output else ""
        details = {
            "tool": str(tool),
            "action": action,
            # SmartRF 的 V 动作由工具回读校验（EPV/PV/V 含校验，EP/P/CE 无）
            "verified": "V" in action.upper(),
            "returncode": code,
            "timeout_ms": timeout_ms,
            "timeout_source": timeout_source,
            "log_file": log_file,
            "log_tail": output[-2000:],
        }
        lowered = output.lower()
        if code != 0:
            if "could not locate any eb" in lowered:
                raise FlashError(
                    "未检测到 CC Debugger（SmartRF 找不到 EB）——检查调试器 USB 连接、"
                    "驱动是否安装、目标板是否上电",
                    details=details,
                )
            raise FlashError(
                f"SmartRF 烧录失败（返回码 {code}）："
                f"{summarize_tool_error(output) or '工具无输出'}",
                details=details,
            )
        # TI 没有公开返回码表：成功时控制台会打印 “... OK”（如 “Erase, program and verify OK”），
        # 失败也可能返回 0，所以有输出时必须看到 OK 才算成功；完全没输出时才退回看返回码。
        if output and ("error" in lowered or "fail" in lowered or "could not" in lowered):
            raise FlashError(
                f"SmartRF 烧录失败：{summarize_tool_error(output) or output[-500:]}",
                details=details,
            )
        if output and "ok" not in lowered:
            raise FlashError(
                f"SmartRF 没有返回成功标识（输出里没有 OK）：{summarize_tool_error(output) or output[-500:]}",
                details=details,
            )
        self._tick(on_progress, 100, "烧录完成")
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": duration_ms,
            "message": f"CC2530 烧录完成：{firmware['name']} v{firmware.get('version', '?')}（{action}）",
            "details": details,
            "finished_at": utc_now(),
        }
