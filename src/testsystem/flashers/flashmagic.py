"""LPC1768 等 NXP LPC 系列烧录（Flash Magic 命令行 fm.exe 封装）。

调用 Flash Magic（Embedded Systems Academy）的命令行接口烧录 NXP LPC 系列：
``fm.exe --device LPC1768 --serialport COM3 --baudrate 57600 --hardwareispentry
--erasedevice --program="<hex>" --verify="<hex>" --read="0x0,0x3FF,<tmp>"``。
擦除/烧录/校验/读回（设备级向量表校验）都是同一条命令里的任务，共用一次进
ISP/autobaud 的会话；请求选项 verify 关闭时命令行里没有回读任务。

Flash Magic 对 LPC 系列的 autobaud/握手/校验处理打磨了二十多年，比自行实现
可靠（本系统早期的自实现串口 ISP 在真机写入阶段无法通过校验，已移除）。

工具随 Windows 发布包分发在程序目录 ``vendor/flash_magic/``（config 的
tool_path 留空即自动加载）；LPC1768 实测只在 57600 波特率下 autobaud 可靠。
烧录期间独占该串口（``serial:COMx``）。
"""
from __future__ import annotations

import contextlib
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..comm_resources import serial_resource_key
from ..config import vendor_dir
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       firmware_address_range, firmware_block_count, resolve_flash_timeout_ms,
                       save_flash_log, summarize_tool_error, validate_flash_request)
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


def _gui_running() -> bool:
    """Flash Magic 图形界面是否在运行。

    图形界面连上串口后命令行 fm.exe 一口都打不开（真机踩过：GUI 挂着 COM21，
    烧录台全部任务秒败 Failed to open）——probe 阶段就提醒操作员先关掉它。
    """
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq FlashMagic.exe", "/NH"],
            # errors="replace"：中文 Windows 的 tasklist 输出 GBK，Python UTF-8 模式下
            # text=True 解码会在读取线程里炸（还只留下难看的线程告警）；坏字节替换掉，
            # 要找的 "FlashMagic.exe" 是 ASCII，照样能匹配
            capture_output=True, text=True, errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False  # 查不了就不拦，让 fm.exe 自己报占用
    return "FlashMagic.exe" in (result.stdout or "")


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


#: fm.exe 的烧录/校验块大小（输出行按 0x200 递增）
FLASH_BLOCK = 0x200

#: fm.exe 输出里的“通讯抖动”类错误（小写匹配）：重新进 ISP 再来一次通常就好，值得自动重试
_TRANSIENT_PATTERNS = ("unable to communicate", "transmit/receive", "autobaud", "synchronized")


def _is_transient_failure(output: str) -> bool:
    """通讯抖动类失败（写中途丢通讯/autobaud 失败）可自动重试。

    串口被占用（Failed to open）不在此列：占用不会因为重试消失，白烧时间。
    """
    lowered = output.lower()
    if "failed to open" in lowered:
        return False
    return any(pattern in lowered for pattern in _TRANSIENT_PATTERNS)


def _line_event(line: str) -> tuple[str, int | None, str]:
    """把 fm.exe 的一行输出解析成（类型, 数值, 阶段说明）。

    类型：program / verify（数值=块地址）、erase_device、erase_sector（数值=扇区号）、
    verified。进度不在这里算——调用方按「已完成块数 / 总块数」计算，与 fm.exe 的输出
    顺序无关（真机实测应用固件是从高地址往低地址烧的，按地址比例会一开始就冲到 90%）。
    """
    if SUCCESS_TOKEN in line:
        return "verified", None, "校验通过"
    match = _ADDRESS_LINE.search(line)
    if match:
        kind, address_text = match.group(1), match.group(2)
        address = int(address_text, 16)
        if kind == "Verifying":
            return "verify", address, f"校验 {address:#010x}"
        return "program", address, f"烧录 {address:#010x}"
    if "Erasing device" in line:
        return "erase_device", None, "擦除整片"
    erase = _ERASE_LINE.search(line)
    if erase:
        sector = int(erase.group(1))
        return "erase_sector", sector, f"擦除扇区 {sector}"
    return "", None, ""


def _hex_bytes(path: Path, start: int, length: int) -> bytes | None:
    """从 Intel HEX 文件里取出 [start, start+length) 的字节；缺失返回 None。"""
    if not path.is_file():
        return None
    memory: dict[int, int] = {}
    base = 0
    for raw in path.read_text(encoding="ascii", errors="ignore").splitlines():
        line = raw.strip()
        if not line.startswith(":"):
            continue
        try:
            payload = bytes.fromhex(line[1:])
        except ValueError:
            return None
        if len(payload) < 5:
            return None
        count = payload[0]
        offset = (payload[1] << 8) | payload[2]
        record_type = payload[3]
        if record_type == 0:
            for index in range(count):
                memory[base + offset + index] = payload[4 + index]
        elif record_type == 2 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 4
        elif record_type == 4 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 16
        elif record_type == 1:
            break
    if any(address not in memory for address in range(start, start + length)):
        return None
    return bytes(memory[address] for address in range(start, start + length))


def _vector_table_problem(table: bytes | None, flash_size_kb: int) -> str:
    """检查 0x0 处的 Cortex-M 向量表；正常返回空串，异常返回可读原因。"""
    if table is None or len(table) < 8:
        return "读不到 0x0 处的向量表"
    if all(byte == 0xFF for byte in table) or all(byte == 0 for byte in table):
        return "0x0 处为空（引导程序缺失？）"
    stack = int.from_bytes(table[0:4], "little")
    reset = int.from_bytes(table[4:8], "little")
    if reset & 1 != 1:
        return f"复位向量 0x{reset:08X} 不是 Thumb 地址"
    if reset >= flash_size_kb * 1024:
        return f"复位向量 0x{reset:08X} 超出 Flash 范围（{flash_size_kb} KB）"
    if not 0x10000000 <= stack < 0x10010000:
        return f"初始栈指针 0x{stack:08X} 不像 LPC 的 SRAM（板子可能没起来）"
    return ""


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
    写中途丢通讯时 fm.exe 先回显执行到哪一步（``ERROR: Executing '--program=...'``），
    真正的原因行跟在后面（``ERROR: Unable to communicate. (transmit/receive)``）——
    摘要跳过命令回显，取原因行，别让操作员对着一条回显排错。
    """
    errors: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line.upper().startswith("ERROR:"):
            continue
        detail = line.split(":", 1)[1].strip()
        detail = re.sub(r"\s*See https?://\S+", "", detail)  # 网页链接不进消息
        detail = re.sub(r"\s+", " ", detail)
        errors.append(detail)
    candidates = [item for item in errors if not item.lower().startswith("executing '")] or errors
    for detail in candidates:
        lowered = detail.lower()
        if "failed to open" in lowered:
            return detail, "串口打不开：多半被 Flash Magic 图形界面、串口助手或本系统另一实例占用"
        if "autobaud" in lowered:
            return detail, ("芯片没有应答（autobaud 失败）：确认板子已进入 ISP/bootloader"
                            "（按住 ISP 键复位），LPC1768 用 57600 波特率，并确认串口选对了")
        if "unable to communicate" in lowered or "transmit/receive" in lowered:
            return detail, ("写中途与芯片失去通讯：多为线缆/供电/干扰等偶发问题，系统会自动重试"
                            "（重新进 ISP）；反复出现请检查串口线质量、共地与板子供电")
    if candidates:
        return candidates[0][:160], ""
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
    不可靠）、timeout_ms（留空 = 按固件大小自动估算：≥5 分钟，约 4 分钟 +
    2 秒/KB——~500KB 应用固件整流程实测 6~8 分钟；显式填写时按保存值原样生效，
    不静默钳制）、retries（通讯中断自动重试次数，默认 2——真机写中途偶发丢通讯，
    重进 ISP 再来一遍通常就好）、extra_args（追加参数，可选）。

    速度相关：擦除+烧录+校验+设备校验（读回向量表）默认拼成**一条** fm.exe
    命令——多个任务共用同一次进 ISP/autobaud 的会话，省掉烧完再单独跑一轮工具
    的重复连接开销；请求选项 verify=false 时不追加 --verify（跳过 57600 波特率下
    的整文件回读，约省一半时间，成功判定改看返回码与 ERROR 行）。
    """

    name = "flashmagic"
    serial_port_key = "serialport"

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
        message = f"{prefix}Flash Magic 工具：{tool}；串口 {serialport} 在位"
        if _gui_running():
            message += "（注意：Flash Magic 图形界面正在运行——它连着串口时命令行烧录打不开，请先关闭）"
        return {"ok": True, "message": message}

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

    def _app_base(self) -> int:
        """应用固件的链接基址（LPC1768 默认 0x4000：前 16KB 是 bootloader 区）。"""
        text = str(self.config.get("app_base_address") or "").strip()
        if text:
            try:
                return int(text, 0)
            except ValueError as exc:
                raise FlashError(f"app_base_address 不是合法数字：{text}") from exc
        return DEFAULT_APP_BASE

    def _default_timeout_ms(self, firmware_path: Path) -> int:
        """按固件大小估算默认超时：擦除 + 烧录 + 校验全流程。

        真机实测 ~500KB 应用固件整流程约 8 分钟；固定 300s 的默认值会在烧到
        一半时被砍成“超时”。按烧录 + 校验各一遍、保守 1KB/s 估算，再加 4 分钟
        基础开销（进 ISP/autobaud/扇区擦除），下限保留原来的 300s。
        """
        path = Path(firmware_path)
        extent = firmware_address_range(path)
        if extent is not None:
            total_bytes = max(0, extent[1] - extent[0] + 1)
        else:
            # .bin 等没有地址信息：按文件大小估
            try:
                total_bytes = max(0, path.stat().st_size)
            except OSError:
                total_bytes = 0
        return max(300_000, 240_000 + (total_bytes * 2 * 1000) // 1024)

    def _check_vector_table(self, tool: Path, timeout_s: float) -> str:
        """单独跑一轮 fm.exe 读回 0x0–0x8 的向量表做设备级校验；正常返回空串，异常返回原因。

        现在只是回退路径：主命令行默认已带 --read 任务（同一次 ISP 会话内读回，快），
        只有主命令没产出读回内容时才到这里（重新进 ISP + autobaud，多花十几秒）。
        """
        device = str(self.config.get("device") or "LPC1768").strip() or "LPC1768"
        serialport = str(self.config.get("serialport") or "").strip()
        baudrate = str(self.config.get("baudrate", 57600)).strip() or "57600"
        flash_size_kb = int(self.config.get("flash_size_kb", 512) or 512)
        for path in list(Path(tempfile.gettempdir()).glob("fm_vector_*.hex")):
            with contextlib.suppress(OSError):
                path.unlink()
        fd, raw_path = tempfile.mkstemp(prefix="fm_vector_", suffix=".hex")
        os.close(fd)
        path = Path(raw_path)
        line = (f'"{tool}" --device "{device}" --serialport "{serialport}" --baudrate {baudrate} '
                f'--hardwareispentry --read="0x0,0x3FF,{path}"')  # LPC ISP 读太小的区间会报传输错误，按 1KB 读
        try:
            reason = ""
            # 读回也要重新进 ISP/autobaud，偶发通讯失败不代表板子坏了：自动再试一次
            for attempt in (1, 2):
                if attempt > 1:
                    time.sleep(1.0)
                returncode, output, timed_out, _elapsed = _run_streaming(
                    line, timeout_s=timeout_s, cwd=str(tool.parent)
                )
                if not timed_out and returncode == 0:
                    return _vector_table_problem(_hex_bytes(path, 0, 8), flash_size_kb)
                reason = summarize_tool_error(output) or "读回失败"
            return f"读回 0x0 失败（{reason}）"
        except OSError as exc:
            return f"读回 0x0 失败（{exc}）"
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    def _command_line(self, firmware_path: str | None, erase: bool = False,
                      verify: bool = True, read_path: str | None = None) -> str:
        """拼 Flash Magic 命令行：擦除 → 烧录 → 校验 → 读回，一个固件一条命令。

        erase=True 用 ``--erasedevice`` 整片擦；False（默认）用 ``--eraseneeded`` 只擦
        固件覆盖的扇区——LPC1768 的 bootloader 在前 16KB，烧应用时整片擦会把引导程序
        一起擦掉。按扇区擦让引导程序和应用可以分别选、分别烧、互不清除。
        verify 参数控制是否生成回读任务行（``--verify``）；read_path 给出时追加
        ``--read`` 任务读回 0x0 向量表——多个任务共用同一次进 ISP/autobaud 的会话，
        比烧完再单独跑一轮 fm.exe 快。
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
        # Flash Magic 按出现顺序执行任务：先擦（整片或按文件覆盖的扇区），再烧录+校验
        if erase:
            parts.append("--erasedevice")
        elif firmware_path:
            parts.append(f'--eraseneeded="{firmware_path}"')
        if firmware_path:
            parts.append(f'--program="{firmware_path}"')
            if verify:
                parts.append(f'--verify="{firmware_path}"')
        # 读回任务排在 extra_args 之前：extra 里可能带 --startapplication 之类的收尾
        # 任务，必须最后跑
        if read_path:
            parts.append(f'--read="0x0,0x3FF,{read_path}"')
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
        # 默认按固件覆盖的扇区擦：烧应用保留引导程序、烧引导程序保留应用。
        # 通道里勾「整片擦除」才用 --erasedevice（会把两半都清掉，之后要按顺序分别烧）。
        full_erase = bool(self.config.get("full_erase"))
        verify_file = bool(options["verify"])
        # 设备级校验（读回 0x0 向量表）直接拼进主命令行：fm.exe 一条命令里的多个任务
        # 共用同一次进 ISP/autobaud 的会话，烧录+校验+读回一次跑完，省掉烧完再单独
        # 跑一轮工具的重复连接（真机每轮 ISP 入口 + autobaud 都要十几秒）。读任务没
        # 产出内容时（fm.exe 版本不支持组合 / 读任务失败）回退到单独读一轮的老路子。
        device_verify = bool(self.config.get("verify_device", True))
        read_path = ""
        if device_verify:
            fd, raw_path = tempfile.mkstemp(prefix="fm_vector_", suffix=".hex")
            os.close(fd)
            read_path = raw_path

        def cleanup_read() -> None:
            if read_path:
                with contextlib.suppress(OSError):
                    Path(read_path).unlink()

        line = self._command_line(main_path, erase=full_erase, verify=verify_file,
                                  read_path=read_path or None)
        # 超时：请求级 > 通道/行配置 > 按固件大小估算。用户显式保存的值原样生效，
        # 不做静默钳制（保存什么就用什么）；没填时按大小估算，避免固定小值把大应用
        # 固件砍在烧到一半（~500KB 应用实测 6~8 分钟）。
        size_timeout_ms = self._default_timeout_ms(Path(main_path))
        timeout_ms, timeout_source = resolve_flash_timeout_ms(self.config, options, size_timeout_ms)
        timeout_s = max(1, timeout_ms) / 1000
        retries = max(0, int(self.config.get("retries", 2)))
        total_blocks = firmware_block_count(Path(main_path), FLASH_BLOCK)
        program_blocks: set[int] = set()
        verify_blocks: set[int] = set()
        state = {"progress": 10, "label": "连接"}

        def tick(percent: float | None, label: str | None = None) -> None:
            # 进度只增不减：擦除/烧录/校验各自阶段内按已完成块数推进
            if percent is not None:
                state["progress"] = max(state["progress"], min(99, int(percent)))
            if label:
                state["label"] = label
            self._tick(on_progress, state["progress"], f"Flash Magic：{state['label']}")

        def block_percent(seen: set[int], base: int, span: int, fallback: int) -> int:
            if total_blocks <= 0:
                return fallback
            return base + int(span * min(1.0, len(seen) / total_blocks))

        def handle_line(raw: str) -> None:
            kind, value, label = _line_event(raw.strip())
            if not label:
                return
            if kind == "program" and value is not None:
                program_blocks.add(value // FLASH_BLOCK)
                tick(block_percent(program_blocks, 30, 55, 40), label)
            elif kind == "verify" and value is not None:
                verify_blocks.add(value // FLASH_BLOCK)
                tick(block_percent(verify_blocks, 85, 10, 88), label)
            elif kind == "erase_device":
                tick(12, label)
            elif kind == "erase_sector" and value is not None:
                tick(12 + min(16, value * 0.5), label)
            elif kind == "verified":
                tick(99, label)

        def heartbeat(elapsed: float) -> None:
            # 擦除整片是 fm.exe 最长的阶段且没有细分输出：按时间缓慢推进 12%→28%
            if state["progress"] < 28 and "擦除" in state["label"]:
                state["progress"] = min(28, state["progress"] + 0.05)
            self._tick(on_progress, state["progress"],
                       f"Flash Magic：{state['label']} · 已 {int(elapsed)} 秒")

        self._tick(on_progress, 10, "启动 Flash Magic（擦除 → 烧录 → 校验）")
        # 真机写中途偶发丢通讯（Unable to communicate / autobaud 失败）：重进 ISP
        # 再来一遍通常就好。整段命令幂等（--eraseneeded 按内容擦，已擦的扇区不会
        # 重复动），重试安全；超时不重试——工具/驱动挂死重试只会白等同样的时间。
        outputs: list[str] = []
        returncode = 1
        timed_out = False
        elapsed = 0.0
        attempt = 0
        try:
            while True:
                attempt += 1
                if attempt > 1:
                    tick(None, f"通讯中断，自动重试（第 {attempt - 1}/{retries} 次）")
                    time.sleep(2.0)
                returncode, output, timed_out, elapsed = _run_streaming(
                    line,
                    timeout_s=timeout_s,
                    cwd=str(tool.parent),  # fm.exe 从自己的目录加载器件定义
                    on_line=handle_line,
                    on_heartbeat=heartbeat,
                )
                outputs.append(output)
                if timed_out:
                    break
                if returncode == 0 and SUCCESS_TOKEN in output:
                    break
                if attempt <= retries and _is_transient_failure(output):
                    outputs.append(f"# —— 第 {attempt} 次尝试通讯中断，自动重试 ——")
                    continue
                break
        except OSError as exc:
            cleanup_read()
            raise FlashError(f"Flash Magic 启动失败：{exc}") from exc
        output = "\n".join(outputs)
        if timed_out:
            cleanup_read()
            raise FlashError(f"Flash Magic 超时（{timeout_ms} ms）——擦整片 + 烧录 + 校验可能需要更长时间，"
                             "可在通道参数里调大 timeout_ms（留空则按固件大小自动估算）")

        # verified 只反映真的做过文件回读比对：命令行里没有回读任务时保持 False，
        # 不被输出里的历史内容误导
        verified = SUCCESS_TOKEN in output if verify_file else False
        # 成功判定：开了文件回读看 RESULT: File verified（工具逐字节比对）；烧录选项
        # verify=false 时命令行里没有回读任务，改看返回码 + ERROR 行（fm.exe 任务
        # 失败会打 ERROR 行并返回非 0）。
        has_error_line = any(raw.strip().upper().startswith("ERROR:") for raw in output.splitlines())
        success = returncode == 0 and (verified if verify_file else not has_error_line)
        # 程序+校验已成功、只有末尾的 --read 任务失败（返回码非 0 但输出里有 File
        # verified）：不算烧录失败，走单独读回退补一遍设备校验
        read_task_failed = verified and not success
        details: dict[str, Any] = {"device": str(self.config.get("device") or "LPC1768"),
                                   "serialport": str(self.config.get("serialport") or ""),
                                   "verified": verified,
                                   "verify_task": verify_file,
                                   "erase": "device" if full_erase else "needed",
                                   "main_role": main_role,
                                   "app_base": f"0x{app_base:X}",
                                   "attempts": attempt,
                                   "timeout_ms": timeout_ms,
                                   "timeout_source": timeout_source}
        if timeout_source == "auto":
            details["timeout_auto_ms"] = size_timeout_ms
        if output.strip():
            # 完整日志落盘（失败也存）：烧录记录按 SN 可追溯、可下载
            details["log_file"] = save_flash_log(output, firmware["name"], self.name)
        if not full_erase and options.get("erase"):
            details["erase_note"] = ("LPC 单文件烧录固定按扇区擦（--eraseneeded）：烧应用保留引导程序、"
                                     "烧引导程序保留应用；要整片擦请在通道里勾选「整片擦除」")
        output_tail = output.strip()[-600:]
        if output_tail:
            details["log_tail"] = output_tail
        if not success and not read_task_failed:
            cleanup_read()
            detail, hint = _failure_summary(output)
            title = f"Flash Magic 烧录失败（返回码 {returncode}"
            if attempt > 1:
                title += f"，已自动重试 {attempt - 1} 次仍失败"
            message = title + f"）：{detail or '无输出'}"
            if hint:
                message += f"；{hint}"
            failure_details = dict(details)
            failure_details["returncode"] = returncode
            failure_details["log_tail"] = output.strip()[-2000:] or "无输出"
            raise FlashError(message, details=failure_details)
        # 文件级校验（RESULT: File verified）只证明写进去的内容等于文件；再读回 0x0 的
        # 向量表做设备级校验，能抓住「应用烧了但引导程序是空的，板子根本不会启动」。
        if device_verify:
            tick(None, "设备校验：读回 0x0 向量表")
            table = _hex_bytes(Path(read_path), 0, 8) if read_path else None
            if table is not None:
                problem = _vector_table_problem(table, int(self.config.get("flash_size_kb", 512) or 512))
                details["device_verify"] = "inline"
            else:
                # 主命令没产出读回内容（--read 组合不支持/读任务失败）：回退单独读一轮
                details["device_verify"] = "separate"
                problem = self._check_vector_table(tool, min(timeout_s, 60.0))
            if problem:
                cleanup_read()
                details["bootloader_present"] = False
                raise FlashError(
                    f"文件已写入并校验，但设备校验未通过：{problem}——板子可能无法启动；"
                    "请先烧录引导程序（bootloader）再烧应用，或确认通道是全片擦除后把两半都烧回去",
                    details={**details, "log_tail": (details.get("log_tail") or "")},
                )
            details["bootloader_present"] = True
        if read_task_failed:
            details["read_task_error"] = f"主命令末尾的读回任务失败（返回码 {returncode}），已单独读回校验"
        if options.get("reset") is False:
            details["reset_note"] = "Flash Magic 烧录完成后芯片自动复位运行，reset=false 已忽略"
        cleanup_read()
        self._tick(on_progress, 100, "完成")
        role_note = {"bootloader": "引导程序 · ", "application": "应用程序 · ",
                     "combined": "整片镜像 · "}.get(main_role, "")
        erase_note = "整片擦除" if full_erase else "按扇区擦除"
        verify_note = "已校验" if verified else "未校验"
        extra_note = f"（{role_note}{erase_note}，{verify_note}）"
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": int(elapsed * 1000),
            "message": f"Flash Magic 烧录完成：{firmware['name']} v{firmware['version']}{extra_note}",
            "details": details,
            "finished_at": utc_now(),
        }
