"""峰岹 FTMCU 串行烧录（Fortior ForgeWriter 命令行工具封装，FU68xx 系列）。

调用峰岹官方烧录工具 FTMcuForgeWriter.exe 的静默命令行模式（操作说明 V1.7 §4.1）：
``FTMcuForgeWriter.exe -q -F<型号索引> -open"<bin>" -act<操作> -auto -exit``，
act0=擦除、act1=烧录、act2=校验（GUI 的 Erase/Program/Verify）。

退出码不是常规的 0=成功：0xFF0000 才是成功，0xFF0001~0xFF000A 是各类失败
（参数/文件/设备/执行步骤），0x0000~0xFFFF 是 ReadCrc 操作返回的 CRC 值——
所以不能复用 external_tool 后端（它只认返回码 0），这里按工具的返回值表逐一翻译。

硬件是「MCU USB Debug Adapter」（USB 仿真器，FICEK/FICED/VDD/GND 四线接目标板）。
工具没有多设备选择参数，一台电脑同时只跑一个 ForgeWriter 烧录（资源标识
``forge_writer:local`` 互斥）；多工位并行请每台电脑各接各的烧录器。

BIN 文件大小必须与芯片匹配（FU68xx/FU6812 为 16KB，FU6813 为 32KB，其余按
实际容量），不符时工具返回 0xFF0003——固件仓里的 bin 请按芯片规格补齐。
"""
from __future__ import annotations

import os
import contextlib
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..config import vendor_dir
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       resolve_flash_timeout_ms, save_flash_log, summarize_tool_error,
                       validate_flash_request)
from ..utils import utc_now

#: 工具退出码 → 含义（Forge Writer 操作说明 V1.7「返回值含义」表）
EXIT_CODES = {
    0xFF0000: "操作执行成功",
    0xFF0001: "-F 芯片型号参数不正确（对照工具界面 Chip Type 下拉的索引）",
    0xFF0002: "烧录文件不存在（-open 路径无效）",
    0xFF0003: "BIN 文件大小与芯片类型不匹配（FU68xx/FU6812 为 16KB、FU6813 为 32KB，按芯片实际容量补齐固件）",
    0xFF0004: "-act 操作参数不正确",
    0xFF0005: "检测不到烧录器（确认 MCU USB Debug Adapter 已插入且驱动正常）",
    0xFF0006: "execute 第一步失败",
    0xFF0007: "execute 第二步失败",
    0xFF0008: "execute 第三步失败",
    0xFF0009: "execute 第四步失败",
    0xFF000A: "execute 第五步失败",
    0xFF0064: "手动退出软件（非自动退出；-q 模式不应出现）",
}

#: 操作 → 命令行 -act 值
ACT_ERASE = 0
ACT_PROGRAM = 1
ACT_VERIFY = 2


def _ensure_auto_update_disabled() -> bool:
    """关掉峰岹工具的在线自动更新检查（HKCU 注册表 AutoCheck=0）。

    真机实测每次启动工具都会先访问 developer.fortiortech.com 检查版本；网络不通时
    界面会停在“擦除中”几十秒到两分半，被误认为烧录卡死。生产环境不应该在烧录时联网
    升级，这里每次烧录前幂等写成 0（工具自己的更新日志也显示它读这个键）。
    """
    if os.name != "nt":
        return False
    try:
        import winreg

        path = r"Software\FortiorTech\FTMcuForgeWriter\Updater"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "AutoCheck", 0, winreg.REG_DWORD, 0)
        return True
    except OSError:
        return False


def _present_fortior_devices(vid: str) -> set[str]:
    """枚举当前在位的峰岹烧录器 USB 设备（默认 VID_1B3F 的 USB Debug Adapter）。"""
    if os.name != "nt" or not vid:
        return set()
    try:
        import ctypes
        from ctypes import wintypes

        cfg = ctypes.windll.cfgmgr32
        size = wintypes.ULONG()
        # CM_GETIDLIST_FILTER_PRESENT = 0x100：只枚举当前插着的设备
        if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), None, 0x100) != 0 or size.value <= 0:
            return set()
        buffer = ctypes.create_unicode_buffer(size.value)
        if cfg.CM_Get_Device_ID_ListW(None, buffer, size.value, 0x100) != 0:
            return set()
        wanted = f"VID_{vid}".upper()
        return {device for device in buffer[:].split("\x00") if wanted in device.upper()}
    except OSError:
        return set()


def _start_usb_watcher(initial: set[str], vid: str) -> tuple[threading.Event, list[str]]:
    """烧录期间监看烧录器 USB 设备：适配器被拔掉/掉线就立刻杀掉工具并判失败。

    真机情况：USB 通讯断了以后峰岹工具可能既不写日志也不弹窗、内部一直重试，光看日志
    看不出来；这里按设备实例 ID 每秒对比，设备消失就 taskkill，任务马上 FAIL。
    """
    stop = threading.Event()
    captured: list[str] = []
    if os.name != "nt" or not initial:
        return stop, captured

    def loop() -> None:
        while not stop.wait(1.0):
            current = _present_fortior_devices(vid)
            # 只要还有峰岹设备在位就不算断（工具工作期间可能换 PID 重新枚举）；
            # 全部消失才判定适配器被拔掉
            if not current:
                captured.append("烧录器已从系统移除（USB VID_%s 设备全部消失）" % vid)
                stop.set()
                with contextlib.suppress(Exception):
                    subprocess.Popen(
                        ["taskkill", "/F", "/IM", "FTMcuForgeWriter.exe"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    ).wait(timeout=5)
                return

    threading.Thread(target=loop, name="forge-usb-watch", daemon=True).start()
    return stop, captured


def _start_log_watcher(tool: Path, stall_seconds: float = 60.0) -> tuple[threading.Event, list[str]]:
    """实时盯工具的错误日志：通讯断开/异常时工具会写 log/ErrInfo.log 或 Result.log。

    一旦发现新的错误内容，立刻 taskkill 工具进程（不用等总超时），把日志原文带回
    失败消息——这就是“通讯断了直接报错停”，而不是只调用工具干等。
    """
    stop = threading.Event()
    captured: list[str] = []
    if os.name != "nt":
        return stop, captured
    paths = [tool.parent / "log" / "ErrInfo.log", tool.parent / "Result.log"]
    offsets: dict[Path, int] = {}
    last_activity = time.monotonic()
    for path in paths:
        try:
            offsets[path] = path.stat().st_size if path.is_file() else 0
        except OSError:
            offsets[path] = 0
    failure_hints = ("failed", "failure", "error", "exception", "失败", "错误", "检测不到", "通讯", "无法连接", "断开")

    def decode(data: bytes) -> str:
        text = data.decode("utf-8", errors="replace")
        if "\ufffd" in text:
            text = data.decode("gbk", errors="replace")
        return text

    def kill_tool() -> None:
        with contextlib.suppress(Exception):
            subprocess.Popen(
                ["taskkill", "/F", "/IM", tool.name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).wait(timeout=5)

    def loop() -> None:
        nonlocal last_activity
        while not stop.wait(0.5):
            now = time.monotonic()
            if stall_seconds > 0 and now - last_activity > stall_seconds:
                captured.append(f"工具 {int(stall_seconds)} 秒没有任何日志/弹窗活动，判定通讯中断")
                stop.set()
                kill_tool()
                return
            for path in paths:
                try:
                    if not path.is_file():
                        continue
                    size = path.stat().st_size
                    offset = offsets.get(path, 0)
                    if size <= offset:
                        continue
                    with path.open("rb") as handle:
                        handle.seek(offset)
                        data = handle.read(size - offset)
                    offsets[path] = size
                    last_activity = time.monotonic()
                    text = decode(data).strip()
                    if not text:
                        continue
                    is_error_log = path.name.lower().startswith("errinfo")
                    lowered = text.lower()
                    if is_error_log or any(hint in lowered for hint in failure_hints):
                        captured.append(f"{path.name}：{text[-400:]}")
                        stop.set()
                        kill_tool()
                        return
                except OSError:
                    continue

    threading.Thread(target=loop, name="forge-log-watch", daemon=True).start()
    return stop, captured


def _start_dialog_watcher(tool: Path) -> tuple[threading.Event, list[str]]:
    """Windows 上监看峰岹工具的模态错误框并自动点掉。

    工具在「Read Chip ID Error!」「检测不到烧录器」这类情况下会弹 MessageBox 等人点确定，
    命令行的 subprocess 就永远等不到退出（界面看着就是卡死）。这里按进程可执行文件过滤，
    只处理 FTMcuForgeWriter.exe 的窗口：抓到错误/警告弹窗就把标题与正文记下来并点「确定」，
    工具随即返回错误码，任务能立刻判失败并显示真实原因。非 Windows 直接返回空监看。
    """
    stop = threading.Event()
    captured: list[str] = []
    if os.name != "nt":
        return stop, captured

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    target = tool.name.lower()
    WM_CLOSE = 0x0010
    BM_CLICK = 0x00F5
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def window_text(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value.strip()

    def process_image(pid: int) -> str:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return Path(buffer.value).name.lower()
            return ""
        finally:
            kernel32.CloseHandle(handle)

    def child_texts(hwnd: int) -> list[str]:
        texts: list[str] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum(child, _param):  # noqa: ANN001
            text = window_text(child)
            if text:
                texts.append(text)
            return True

        user32.EnumChildWindows(hwnd, enum, 0)
        return texts

    def click_ok(hwnd: int) -> bool:
        clicked = [False]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum(child, _param):  # noqa: ANN001
            text = window_text(child).strip().lower()
            if text in ("确定", "ok", "是", "yes", "close", "关闭"):
                class_name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(child, class_name, 64)
                if "button" in class_name.value.lower():
                    user32.PostMessageW(child, BM_CLICK, 0, 0)
                    clicked[0] = True
            return True

        user32.EnumChildWindows(hwnd, enum, 0)
        return clicked[0]

    def scan() -> None:
        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum(hwnd, _param):  # noqa: ANN001
            if not user32.IsWindowVisible(hwnd):
                return True
            title = window_text(hwnd)
            if not title:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value or process_image(pid.value) != target:
                return True
            texts = child_texts(hwnd)
            blob = " ".join([title, *texts]).lower()
            if any(hint in blob for hint in ("error", "failed", "warning", "identify chip", "错误", "失败", "警告", "提示")):
                captured.append(" | ".join([title, *texts]))
                if not click_ok(hwnd):
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return True

        user32.EnumWindows(enum, 0)

    def loop() -> None:
        while not stop.wait(0.5):
            with contextlib.suppress(Exception):
                scan()

    threading.Thread(target=loop, name="forge-dialog-watch", daemon=True).start()
    return stop, captured


class ForgeWriterFlasher(BaseFlasher):
    """峰岹 FTMCU ForgeWriter 烧录：调用官方工具的静默命令行做擦除/烧录/校验。

    config 字段：tool_path（FTMcuForgeWriter.exe 完整路径；留空用程序自带的
    vendor/forge_writer/FTMcuForgeWriter.exe——Windows 发布包携带）、chip_index
    （-F 型号索引，对照工具界面下拉顺序，默认 7）、timeout_ms（整个烧录流程
    总预算：擦除+烧录+校验三次调用共用，默认 120000；显式填写时按保存值原样
    生效）、extra_args（追加的命令行参数，可选）。
    """

    name = "forge_writer"

    #: 自带工具相对 vendor_dir 的位置（构建脚本打进 Windows 发布包）
    BUNDLED_TOOL = "FTMcuForgeWriter.exe"

    def probe(self) -> dict[str, Any]:
        """检查工具可用：显式配置的路径要存在；留空时看程序自带的工具。"""
        tool, source = self._resolve_tool()
        if tool is None:
            return {"ok": False, "message": "未找到峰岹烧录工具：请在通道参数里填 tool_path，"
                    f"或把 FTMcuForgeWriter.exe 放到程序目录 vendor/forge_writer/ 下（源码运行在仓库根 vendor/forge_writer/）"}
        if not tool.is_file():
            return {"ok": False, "message": f"烧录工具不存在：{tool}"}
        prefix = "自带" if source == "bundled" else "已配置"
        return {"ok": True, "message": f"{prefix}烧录工具：{tool}"}

    def resource_keys(self) -> list[str]:
        """工具没有多设备选择参数：一台电脑同时只跑一个 ForgeWriter 烧录。"""
        return ["forge_writer:local"]

    # ---------- 配置与命令行 ----------

    def _resolve_tool(self) -> tuple[Path | None, str]:
        """解析工具 exe 路径：显式 tool_path 优先，否则用程序自带的 vendor 工具。

        返回 (路径, 来源)，来源为 configured / bundled；都找不到返回 (None, "")。
        """
        text = str(self.config.get("tool_path") or "").strip()
        if text:
            return Path(text), "configured"
        bundled = vendor_dir("forge_writer") / self.BUNDLED_TOOL
        return (bundled, "bundled") if bundled.is_file() else (None, "")

    def _tool_path(self) -> Path | None:
        """工具 exe 路径；找不到返回 None（probe 用）/由调用方抛错（flash 用）。"""
        tool, _source = self._resolve_tool()
        return tool

    def _chip_index(self) -> int:
        text = str(self.config.get("chip_index", 7)).strip()
        try:
            index = int(text)
        except ValueError as exc:
            raise FlashError(f"chip_index 必须是数字（-F 型号索引）：{text}") from exc
        if index < 0:
            raise FlashError(f"chip_index 不能为负数：{index}")
        return index

    def _command_line(self, act: int, firmware_path: str | None) -> str:
        """拼 ForgeWriter 命令行：``<exe> -F<idx> -q -open"<bin>" -act<n> -auto -exit``。

        按文档语法把引号放在 -open 参数内部（``-open"文件"``），整行作为一条命令行
        交给 CreateProcess，避免 Windows 参数转义把引号吃掉。
        """
        tool = self._tool_path()
        if tool is None:
            raise FlashError("未配置烧录工具路径（tool_path，指向 FTMcuForgeWriter.exe）")
        if not tool.is_file():
            raise FlashError(f"烧录工具不存在：{tool}")
        parts = [f'"{tool}"', f"-F{self._chip_index()}", "-q"]
        if firmware_path:
            parts.append(f'-open"{firmware_path}"')
        parts.append(f"-act{act}")
        parts.extend(["-auto", "-exit"])
        extra = str(self.config.get("extra_args") or "").strip()
        if extra:
            parts.append(extra)
        return " ".join(parts)

    # ---------- 执行 ----------

    def _run_tool(self, act: int, firmware_path: str | None, timeout_ms: int,
                  on_progress: ProgressCallback | None, stage: str) -> tuple[str, str]:
        """跑一次工具调用：成功（0xFF0000）返回（输出尾部, 完整日志文件）；其余按返回值表抛错。"""
        line = self._command_line(act, firmware_path)
        tool = self._tool_path()
        assert tool is not None
        timeout = max(1, int(timeout_ms)) / 1000
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        # 进度按阶段给基础值（擦除 10 / 烧录 40 / 校验 80）：工具本身不报细进度，
        # 卡死判失败时任务进度不会停在 0 让人以为还没开始
        stage_percent = {"擦除": 10, "烧录": 40, "校验": 80}.get(stage, 10)
        self._tick(on_progress, stage_percent, f"{stage}：启动烧录工具")
        started = time.monotonic()
        label = Path(firmware_path).name if firmware_path else f"forge_{stage}"
        done = threading.Event()

        def heartbeat() -> None:
            # 工具不吐进度：每 2 秒刷一次“已 N 秒”，烧录台/卡死检测都能看到还活着
            while not done.wait(2.0):
                self._tick(on_progress, stage_percent, f"{stage}中… 已 {int(time.monotonic() - started)} 秒")

        stops: list[threading.Event] = []
        try:
            vid = str(self.config.get("usb_vid") or "1B3F").strip().upper()
            initial_devices = _present_fortior_devices(vid) if self.config.get("usb_check", True) else set()
            if self.config.get("usb_check", True) and not initial_devices:
                raise FlashError(
                    f"未检测到峰岹烧录器（USB VID_{vid}）——USB Debug Adapter 没插好、被拔出或驱动异常"
                )
            stall_seconds = float(self.config.get("tool_stall_s", 60) or 0)
            dialog_stop, dialogs = _start_dialog_watcher(tool)
            stops.append(dialog_stop)
            log_stop, log_errors = _start_log_watcher(tool, stall_seconds)
            stops.append(log_stop)
            usb_stop, usb_events = _start_usb_watcher(initial_devices, vid)
            stops.append(usb_stop)
            threading.Thread(target=heartbeat, name=f"forge-{stage}-beat", daemon=True).start()
            completed = subprocess.run(
                line,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(tool.parent),  # 工具从自己的目录找 DLL、写 Result.log
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            tail = self._log_tail(tool)
            notes = [*dialogs, *log_errors, *usb_events]
            dialog_note = f"；工具报错：{' / '.join(notes[-2:])}" if notes else ""
            log_file = save_flash_log(
                ("\n".join(notes) + "\n" + tail) if notes else (tail or f"（{stage}超时，工具无输出）"),
                label,
                self.name,
            )
            raise FlashError(
                f"峰岹烧录工具超时（{int(timeout_ms)} ms）：{stage}——检查设备是否掉线/工具是否弹窗卡住"
                f"{dialog_note}",
                details={"log_file": log_file, "log_tail": tail, "stage": stage},
            ) from exc
        except OSError as exc:
            raise FlashError(f"峰岹烧录工具启动失败：{exc}") from exc
        finally:
            for stop in stops:
                stop.set()
            done.set()
        duration = int((time.monotonic() - started) * 1000)
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        tail = self._log_tail(tool)
        notes = [*dialogs, *log_errors, *usb_events]
        dialog_text = "；工具报错：" + " / ".join(notes[-2:]) if notes else ""
        log_text = "\n".join(filter(None, ["\n".join(notes), output, tail]))
        log_file = save_flash_log(log_text, label, self.name) if log_text else ""
        code = completed.returncode & 0xFFFFFFFF  # Windows 退出码按 32 位无符号解读
        if usb_events:
            raise FlashError(
                f"峰岹 ForgeWriter {stage}失败：{usb_events[-1]}（工具已终止，检查适配器连接后重试）",
                details={"log_file": log_file, "log_tail": tail, "stage": stage},
            )
        if log_errors and code == 0xFF0000:
            # 日志已经报了通讯错误，工具却返回成功：不能信
            raise FlashError(
                f"峰岹 ForgeWriter {stage}失败：工具日志报错{dialog_text}",
                details={"log_file": log_file, "log_tail": tail, "stage": stage},
            )
        if code != 0xFF0000:
            known = EXIT_CODES.get(code)
            hint = known or (f"返回值 0x{code:08X}（0x0000~0xFFFF 为 ReadCrc 的 CRC 值，烧录操作不应返回它）" if code <= 0xFFFF else f"未知返回值 0x{code:08X}")
            raise ForgeExitError(f"峰岹 ForgeWriter {stage}失败：{hint}{dialog_text}", code, duration, tail, log_file)
        return tail, log_file

    def _log_tail(self, tool: Path) -> str:
        """收集工具的输出尾部：stdout/stderr 由 subprocess 捕获，这里补上工具目录的 Result.log。"""
        chunks: list[str] = []
        log_path = tool.parent / "Result.log"
        try:
            if log_path.is_file() and time.time() - log_path.stat().st_mtime < 30:
                text = log_path.read_text(encoding="utf-8", errors="replace")
                if "\ufffd" in text:  # 不是 UTF-8（工具用 ANSI 写的）：按 GBK 再试一次
                    text = log_path.read_text(encoding="gbk", errors="replace")
                if text.strip():
                    chunks.append(text.strip()[-300:])
        except OSError:
            pass
        return " | ".join(chunks)

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """ForgeWriter 烧录主流程：按选项组合 Erase/Program/Verify 三次工具调用。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        tool, _source = self._resolve_tool()
        if tool is None:
            raise FlashError(
                "未找到峰岹烧录工具：请在通道参数里填 tool_path，或把 FTMcuForgeWriter.exe 放到程序目录 vendor/forge_writer/ 下"
            )
        if not tool.is_file():
            raise FlashError(f"烧录工具不存在：{tool}")
        self.connected = True
        details: dict[str, Any] = {"chip_index": self._chip_index(), "tool": str(tool), "verified": False}
        if _ensure_auto_update_disabled():
            details["auto_update"] = "disabled"
        log_tail = ""
        log_file = ""
        # 整体预算：擦除+烧录+校验三次调用共用 timeout_ms，任何一步卡住都不会无限等
        budget_ms, budget_source = resolve_flash_timeout_ms(self.config, options, 120000)
        details["timeout_ms"] = budget_ms
        details["timeout_source"] = budget_source
        deadline = time.monotonic() + max(1, budget_ms) / 1000

        def remaining_ms() -> int:
            return max(1, int((deadline - time.monotonic()) * 1000))

        try:
            if options["erase"]:
                log_tail, log_file = self._run_tool(ACT_ERASE, None, remaining_ms(), on_progress, "擦除")
            self._tick(on_progress, 40, f"写入固件 {firmware['name']}")
            log_tail, log_file = self._run_tool(ACT_PROGRAM, firmware["path"], remaining_ms(), on_progress, "烧录")
            message = f"峰岹 ForgeWriter 烧录完成：{firmware['name']} v{firmware['version']}"
            if options["verify"]:
                self._tick(on_progress, 80, "校验")
                verify_tail, verify_log = self._run_tool(ACT_VERIFY, firmware["path"], remaining_ms(), on_progress, "校验")
                details["verified"] = True
                log_tail = verify_tail or log_tail
                log_file = verify_log or log_file
            else:
                message += "（未校验）"
            if not options["reset"]:
                # 工具的 Program 流程结束后芯片直接运行，没有单独的复位控制
                details["reset_note"] = "ForgeWriter 不支持烧录后不复位，reset=false 已忽略"
            if log_tail:
                details["log_tail"] = log_tail
            if log_file:
                details["log_file"] = log_file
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
            detail = summarize_tool_error(str(exc)) or type(exc).__name__
            raise FlashError(f"峰岹烧录失败：{detail}") from exc
        finally:
            self.connected = False

    def _timeout_for(self, options: dict[str, Any]) -> int:
        """整个烧录流程的总预算（擦除+烧录+校验三次调用共用）：请求级 > 配置 > 120s。"""
        return resolve_flash_timeout_ms(self.config, options, 120000)[0]


class ForgeExitError(FlashError):
    """带退出码与日志尾部的 ForgeWriter 失败：调用方（留痕）可取 details。"""

    def __init__(self, message: str, exit_code: int, duration_ms: int, log_tail: str,
                 log_file: str = ""):
        details: dict[str, Any] = {"returncode": exit_code}
        if log_tail:
            details["log_tail"] = log_tail
        if log_file:
            details["log_file"] = log_file
        super().__init__(message, details=details)
        self.exit_code = exit_code
        self.duration_ms = duration_ms
        self.log_tail = log_tail
        self.log_file = log_file
