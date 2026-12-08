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

import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..comm_resources import serial_resource_key
from ..config import vendor_dir
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       firmware_address_range, validate_flash_request)
from ..utils import utc_now

#: fm.exe 输出里的关键令牌 → 语义
SUCCESS_TOKEN = "RESULT: File verified"


def _available_ports() -> list[str] | None:
    """当前系统枚举到的串口名；pyserial 不可用时返回 None（查不了就不拦）。"""
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    return [port.device for port in list_ports.comports()]


def _normalize_port(name: str) -> str:
    """统一串口名写法：去掉 Windows 的 ``\\\\.\\`` 前缀，大写比较。"""
    return name.replace("\\\\.\\", "").strip().upper()


def _port_exists(port: str) -> bool:
    """串口当前是否枚举得到。

    注意只查“存在”，不去 open：Windows 上 open 会默认拉起 DTR/RTS，
    可能把目标板复位掉，反而干扰手动进 ISP 的时序（fm.exe 自己会开）。
    """
    ports = _available_ports()
    if ports is None:
        return True
    wanted = _normalize_port(port)
    return any(_normalize_port(item) == wanted for item in ports)


#: fm.exe 逐块输出里的地址行：Programming 0x0007DE00... / Programming (filling memory) 0x... / Verifying 0x...
_ADDRESS_LINE = re.compile(r"(Programming(?: \(filling memory\))?|Verifying) 0x([0-9A-Fa-f]+)")
#: 擦除按扇区/页输出：Erasing sector 12...
_ERASE_LINE = re.compile(r"Erasing (?:sector|page) (\d+)")


#: LPC1768 应用固件的链接基址：前 16KB（0x0–0x4000）留给 bootloader
DEFAULT_APP_BASE = 0x4000


def _firmware_extent(path: Path) -> tuple[int, int] | None:
    """固件地址范围（起, 止）——用于进度换算与 bootloader/应用区分。

    实现在 flasher.firmware_address_range（带缓存，只解析 Intel HEX 记录头）；
    这里保留名字作为后端内部与现代码的入口。
    """
    return firmware_address_range(path)


def _classify_firmware(path: str | Path, app_base: int) -> tuple[str, tuple[int, int] | None]:
    """按 Intel HEX 地址范围判断固件角色：bootloader / application / combined / unknown。

    - 从 0x0 开始且不越过应用基址（LPC1768 = 0x4000）→ bootloader；
    - 从应用基址或更高开始 → application；
    - 从 0x0 开始但跨过应用基址 → combined（单文件整片镜像，含引导程序区）；
    - .bin 或解析失败 → unknown（烧录行为退回“按应用处理”）。
    """
    extent = firmware_address_range(path)
    if extent is None:
        return "unknown", None
    low, high = extent
    if low == 0:
        return ("bootloader" if high <= app_base else "combined"), extent
    if low >= app_base:
        return "application", extent
    return "unknown", extent


def _progress_from_line(line: str, extent: tuple[int, int] | None) -> tuple[int | None, str] | None:
    """把 fm.exe 的一行输出翻译成（进度百分比, 阶段说明）；识别不了返回 None。

    进度区间：擦除 12–28、烧录 30–85、校验 85–95、校验通过 99。擦除阶段 fm.exe
    只报“Erasing device...”，没有地址，具体推进靠调用方的心跳按时间慢慢爬。
    """
    if SUCCESS_TOKEN in line:
        return 99, "校验通过"
    match = _ADDRESS_LINE.search(line)
    if match:
        kind, address_text = match.group(1), match.group(2)
        address = int(address_text, 16)
        fraction = None
        if extent is not None:
            low, high = extent
            fraction = min(1.0, max(0.0, (address - low) / (high - low)))
        if kind == "Verifying":
            percent = 85 + 10 * fraction if fraction is not None else 88
            return int(percent), f"校验 {address:#010x}"
        percent = 30 + 55 * fraction if fraction is not None else 40
        return int(percent), f"烧录 {address:#010x}"
    if "Erasing device" in line:
        return 12, "擦除整片"
    erase = _ERASE_LINE.search(line)
    if erase:
        # 扇区号近似换算进度（LPC1768 共 30 个扇区；别的器件扇区更少，封顶 28%）
        sector = int(erase.group(1))
        return 12 + min(16, sector * 0.5), f"擦除扇区 {sector}"
    return None


#: fm.exe 启动时的横幅/驱动清单行（失败消息里不展示）
_BANNER_PREFIXES = (
    "FlashMagic", "(c) Embedded", "Use -h", "ARM7", "Cortex",
    "External Memory Driver", "CAN Driver", "USB Driver",
)
_BANNER_VERSION_LINE = re.compile(r"^[\d.]+\s+build\s+\d+", re.IGNORECASE)


def _failure_summary(output: str) -> tuple[str, str]:
    """从 fm.exe 原始输出提炼（一行错误, 处理提示），横幅与驱动清单不进消息。

    真机实测的失败输出形如 ``ERROR: Operation Failed.  Failed to autobaud - step 1. See http://...``，
    前面还跟着十几行驱动版本——直接塞进任务消息会把烧录台的历史表格撑爆。
    """
    for raw in output.splitlines():
        line = raw.strip()
        if not line.upper().startswith("ERROR:"):
            continue
        detail = line.split(":", 1)[1].strip()
        detail = re.sub(r"\s*See https?://\S+", "", detail)  # 网页链接不进消息
        detail = re.sub(r"\s+", " ", detail)
        lowered = detail.lower()
        if "autobaud" in lowered:
            return detail, ("芯片没有应答（autobaud 失败）：确认板子已进入 ISP/bootloader"
                            "（按住 ISP 键复位），LPC1768 用 57600 波特率，并确认串口选对了")
        if "failed to open" in lowered:
            return detail, "串口打不开：多半被 Flash Magic 图形界面、串口助手或本系统另一实例占用"
        return detail, ""
    for raw in reversed(output.splitlines()):
        line = raw.strip()
        if not line or line.startswith(_BANNER_PREFIXES) or _BANNER_VERSION_LINE.match(line):
            continue
        if line.upper().startswith(("STATUS:", "TASK:", "RESULT:")):
            continue
        return line[:160], ""
    return "", ""


def _run_streaming(
    command: str | list[str],
    timeout_s: float,
    cwd: str,
    on_line: Callable[[str], None] | None = None,
    on_heartbeat: Callable[[float], None] | None = None,
) -> tuple[int, str, bool, float]:
    """跑外部命令行，边跑边读输出（fm.exe 是逐行吐的，不缓冲）。

    返回（返回码, 全部输出, 是否超时, 耗时秒）。读管道阻塞在子线程里，主线程
    用队列带超时取行——取不到就调 on_heartbeat（界面据此显示“已 N 秒”，
    不会看着像卡死）。超时用定时器杀进程。
    """
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
    )
    timed_out = threading.Event()
    timer = threading.Timer(timeout_s, lambda: (timed_out.set(), process.kill()))
    timer.daemon = True
    timer.start()

    lines: list[str] = []

    def reader() -> None:
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                pending.put(raw)
        finally:
            pending.put(None)

    pending: "queue.Queue[str | None]" = queue.Queue()
    threading.Thread(target=reader, daemon=True).start()
    started = time.monotonic()
    while True:
        try:
            item = pending.get(timeout=2.0)
        except queue.Empty:
            if on_heartbeat is not None:
                on_heartbeat(time.monotonic() - started)
            continue
        if item is None:
            break
        lines.append(item)
        if on_line is not None:
            on_line(item)
    process.wait()
    timer.cancel()
    return process.returncode, "".join(lines), timed_out.is_set(), time.monotonic() - started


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
        """检查工具路径已配置且文件存在、烧录串口当前在位。"""
        tool, source = self._resolve_tool()
        if tool is None:
            return {"ok": False, "message": "未找到 Flash Magic 工具：请在通道参数里填 tool_path，"
                    "或把 fm.exe 放到程序目录 vendor/flash_magic/ 下"}
        if not tool.is_file():
            return {"ok": False, "message": f"Flash Magic 工具不存在：{tool}"}
        serialport = str(self.config.get("serialport") or "").strip()
        if not serialport:
            return {"ok": False, "message": "未配置串口号（serialport）"}
        if not _port_exists(serialport):
            ports = _available_ports() or []
            listed = "、".join(ports) if ports else "无"
            return {"ok": False, "message": f"串口 {serialport} 不存在（当前可用：{listed}）——"
                    "检查 USB 线缆、板子电源与串口驱动"}
        prefix = "自带" if source == "bundled" else "已配置"
        return {"ok": True, "message": f"{prefix}Flash Magic 工具：{tool}；串口 {serialport} 在位"}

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

    def _extra_firmwares(self) -> list[str]:
        """通道上配置的引导程序名（随应用自动先烧）。支持列表或逗号分隔文本。"""
        value = self.config.get("extra_firmwares") or []
        if isinstance(value, str):
            value = [item.strip() for item in value.split(",")]
        return [str(item).strip() for item in value if str(item).strip()]

    def _app_base(self) -> int:
        """应用固件的链接基址（LPC1768 默认 0x4000：前 16KB 是 bootloader 区）。"""
        text = str(self.config.get("app_base_address") or "").strip()
        if text:
            try:
                return int(text, 0)
            except ValueError as exc:
                raise FlashError(f"app_base_address 不是合法数字：{text}") from exc
        return DEFAULT_APP_BASE

    def _command_line(self, firmware_path: str | list[str] | None, erase: bool = True) -> str:
        """拼 Flash Magic 命令行：擦除 → 按顺序烧录/校验每个固件。

        erase=True 用 ``--erasedevice`` 整片擦；False 用 ``--eraseneeded`` 只擦各固件
        覆盖的扇区（只更新应用程序时保留 bootloader）。传多个文件就是一次任务里先烧
        bootloader 再烧应用——Flash Magic 按任务出现顺序执行，中间不会复位芯片。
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
        paths = [firmware_path] if isinstance(firmware_path, str) else list(firmware_path or [])
        # Flash Magic 按出现顺序执行任务：先擦（或按文件擦扇区），再逐个烧录+校验
        if erase:
            parts.append("--erasedevice")
        else:
            for path in paths:
                parts.append(f'--eraseneeded="{path}"')
        for path in paths:
            parts.append(f'--program="{path}"')
            parts.append(f'--verify="{path}"')
        extra = str(self.config.get("extra_args") or "").strip()
        if extra:
            parts.append(extra)
        return " ".join(parts)

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """Flash Magic 烧录主流程：擦除 → 编程 → 校验（fm.exe 一条命令完成）。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        tool, source = self._resolve_tool()
        if tool is None:
            raise FlashError("未找到 Flash Magic 工具（tool_path 或 vendor/flash_magic/fm.exe）")
        if not tool.is_file():
            raise FlashError(f"Flash Magic 工具不存在：{tool}")
        serialport = str(self.config.get("serialport") or "").strip()
        if not serialport:
            raise FlashError("未配置串口号（serialport）")
        if not _port_exists(serialport):
            ports = _available_ports() or []
            listed = "、".join(ports) if ports else "无"
            raise FlashError(f"串口 {serialport} 不存在（当前可用：{listed}）——请检查 USB 线缆、"
                             "板子电源与串口驱动")
        main_path = str(Path(firmware["path"]).resolve())
        app_base = self._app_base()
        main_role, _main_extent = _classify_firmware(main_path, app_base)
        extra_entries: list[dict[str, Any]] = []
        skipped_extras: list[str] = []
        configured_extras = self._extra_firmwares()
        if main_role in ("bootloader", "combined"):
            # 任务选的就是引导程序/整片镜像：不能再叠通道配置的引导程序（会重复烧同一个区域）
            skipped_extras = configured_extras
        else:
            for name in configured_extras:
                try:
                    entry = find_firmware(name)
                except FlashError as exc:
                    raise FlashError(f"附加固件 {name} 不可用：{exc}") from exc
                role, extent = _classify_firmware(entry["path"], app_base)
                if role in ("application", "combined") and extent is not None:
                    raise FlashError(
                        f"附加固件 {name} 不是引导程序（地址 0x{extent[0]:X}–0x{extent[1]:X}，"
                        f"应用从 0x{app_base:X} 开始）——通道里应选 bootloader 文件"
                    )
                extra_entries.append(entry)
        # 先引导程序、后应用：Flash Magic 按任务顺序执行，中间不复位芯片
        paths = [str(Path(entry["path"]).resolve()) for entry in extra_entries] + [main_path]
        erase = bool(options.get("erase", True))
        erase_note = ""
        if main_role == "application" and not extra_entries:
            # 只烧应用时绝不能整片擦：LPC 的 bootloader 在前 16KB，整片擦会把它一起擦掉，
            # 板子复位后无法启动（变砖）。改用 --eraseneeded 只擦应用覆盖的扇区。
            if erase:
                erase_note = "只烧应用时自动改用按扇区擦除（--eraseneeded），保留 bootloader"
            erase = False
        line = self._command_line(paths, erase=erase)
        timeout_ms = int(options.get("timeout_ms") or self.config.get("timeout_ms", 300000))
        timeout_s = max(1, timeout_ms) / 1000
        extents = [extent for extent in (_firmware_extent(Path(path)) for path in paths) if extent]
        extent = (min(low for low, _ in extents), max(high for _, high in extents)) if extents else None
        state = {"progress": 10, "label": "连接"}

        def tick(percent: float | None, label: str | None = None) -> None:
            # 进度只增不减（烧录/校验的地址整体递增，但填充分区可能回跳）
            if percent is not None:
                state["progress"] = max(state["progress"], min(99, int(percent)))
            if label:
                state["label"] = label
            self._tick(on_progress, state["progress"], f"Flash Magic：{state['label']}")

        def handle_line(raw: str) -> None:
            parsed = _progress_from_line(raw.strip(), extent)
            if parsed and parsed[1]:
                tick(parsed[0], parsed[1])

        def heartbeat(elapsed: float) -> None:
            # 擦除整片是 fm.exe 最长的阶段且没有细分输出：按时间缓慢推进 12%→28%
            if state["progress"] < 28 and "擦除" in state["label"]:
                state["progress"] = min(28, state["progress"] + 0.05)
            self._tick(on_progress, state["progress"],
                       f"Flash Magic：{state['label']} · 已 {int(elapsed)} 秒")

        self._tick(on_progress, 10, "启动 Flash Magic（擦除 → 烧录 → 校验）")
        try:
            returncode, output, timed_out, elapsed = _run_streaming(
                line,
                timeout_s=timeout_s,
                cwd=str(tool.parent),  # fm.exe 从自己的目录加载器件定义
                on_line=handle_line,
                on_heartbeat=heartbeat,
            )
        except OSError as exc:
            raise FlashError(f"Flash Magic 启动失败：{exc}") from exc
        if timed_out:
            raise FlashError(f"Flash Magic 超时（{timeout_ms} ms）——擦整片 + 烧录 + 校验可能需要更长时间，"
                             "可在通道参数里调大 timeout_ms")

        verified = SUCCESS_TOKEN in output
        details: dict[str, Any] = {"device": str(self.config.get("device") or "LPC1768"),
                                   "serialport": str(self.config.get("serialport") or ""),
                                   "verified": verified,
                                   "erase": "device" if erase else "needed",
                                   "main_role": main_role,
                                   "app_base": f"0x{app_base:X}"}
        if extra_entries:
            details["extra_firmwares"] = [
                {"name": entry["name"], "version": entry["version"]} for entry in extra_entries
            ]
        if skipped_extras:
            details["extra_firmwares_skipped"] = skipped_extras
        elif main_role == "application" and not extra_entries:
            details["bootloader_note"] = ("通道未配置引导程序，本次只烧录应用程序"
                                          "（新板需要先烧 bootloader，旧板应用升级可忽略）")
        if erase_note:
            details["erase_note"] = erase_note
        output_tail = output.strip()[-600:]
        if output_tail:
            details["log_tail"] = output_tail
        if returncode != 0 or not verified:
            detail, hint = _failure_summary(output)
            message = f"Flash Magic 烧录失败（返回码 {returncode}）：{detail or '无输出'}"
            if hint:
                message += f"；{hint}"
            failure_details = dict(details)
            failure_details["returncode"] = returncode
            failure_details["log_tail"] = output.strip()[-2000:] or "无输出"
            raise FlashError(message, details=failure_details)
        if options.get("reset") is False:
            details["reset_note"] = "Flash Magic 烧录完成后芯片自动复位运行，reset=false 已忽略"
        self._tick(on_progress, 100, "完成")
        if extra_entries:
            extra_note = f"（含引导程序 {len(extra_entries)} 个 + 应用，已校验）"
        elif main_role == "bootloader":
            extra_note = "（引导程序，已校验）"
        elif main_role == "combined":
            extra_note = "（整片镜像，含引导程序，已校验）"
        elif main_role == "application":
            extra_note = "（仅应用：按扇区擦、保留引导程序，已校验）"
        else:
            extra_note = "（已校验）"
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": int(elapsed * 1000),
            "message": f"Flash Magic 烧录完成：{firmware['name']} v{firmware['version']}{extra_note}",
            "details": details,
            "finished_at": utc_now(),
        }
