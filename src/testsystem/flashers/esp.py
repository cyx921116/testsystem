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
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable

from ..comm_resources import serial_resource_key
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       resolve_flash_timeout_ms, save_flash_log, summarize_tool_error,
                       validate_flash_request)
from ..utils import utc_now


#: 这些错误来自 USB 串口/驱动层面的偶发断链：整包重烧一次通常能恢复。
#: （esptool 丢包后内部重试会撞上已结束的 slip_reader 生成器，表现为空 StopIteration）
_TRANSIENT_ERROR_MARKERS = (
    "StopIteration",
    "SerialTimeoutException",
    "Write timeout",
    "Read timeout",
    "Failed to start stub",
    "There was no response",
    "Response doesn't match request",
    "通讯中断",
    "丢包",
    "Cannot configure port",
    "设备不识别此命令",
    "设备没有发挥作用",
    "could not open port",
    "拒绝访问",
    "SerialException",
    "No serial data received",
    "Serial data stream stopped",
    "Packet content transfer stopped",
    "Invalid head of packet",
    "Timed out",
    "Failed to connect",
    "The chip stopped responding",
)

#: 端口打不开/刚枚举完还没就绪的 Windows 错误：等一会儿重试通常能恢复
#: （ERROR_BAD_COMMAND 22 设备不识别此命令、ERROR_GEN_FAILURE 31 设备没有发挥作用）
_PORT_OPEN_ERROR_MARKERS = (
    "cannot configure port",
    "could not open port",
    "permissionerror",
    "拒绝访问",
    "系统找不到指定的文件",
    "filenotfounderror",
    "设备不识别此命令",
    "设备没有发挥作用",
    "device attached to the system is not functioning",
)


def _is_transient_error(exc: FlashError) -> bool:
    """是否 USB 串口偶发错误（值得整包重试）；固件/容量/校验错误不会重试。"""
    text = f"{exc} {exc.details.get('error', '')} {exc.details.get('log_tail', '')}".lower()
    return any(marker.lower() in text for marker in _TRANSIENT_ERROR_MARKERS)


def _is_port_open_error(text: str) -> bool:
    """异常文本是否属于“串口打不开”（值得等设备恢复后再试）。"""
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in _PORT_OPEN_ERROR_MARKERS)


#: 乐鑫原生 USB 的 VID：USB-Serial/JTAG（下载模式）与固件里的 USB-CDC（运行模式）
#: 是两个 USB 设备实例，Windows 各分一个端口号——芯片一切换模式端口就换
#: （真机实测 COM18↔COM27↔COM28），操作员对着旧口提交只会白等一轮重试。
#: 端口自动跟随只认这个 VID，避免误抓台架上别的串口设备（FTDI/CP210x/CH340）。
ESP_NATIVE_USB_VID = 0x303A

#: 首次握手与上传 stub 用的 ROM 默认波特率（与官方 esptool CLI 一致：先 115200
#: 连上、传完 stub，再用 change_baud 切到配置的高速波特率）。直接拿 921600 做握手
#: 和 stub 上传，在部分 USB 桥/线缆上会丢包或写超时，表现为卡在 Detecting chip
#: type 或刚连上就失败。
ESP_ROM_BAUD = 115200


class _SilenceHeartbeat:
    """烧录长阶段的心跳：静默超过间隔就按最后阶段名续播“已 N 秒”。

    esptool 的整片擦除、单块扇区擦除、MD5 回读都是一次阻塞调用一停几十秒，
    界面上只剩“N 秒没有新进度”的脉冲，看着像超时；后台线程用最后一次真实
    进度的阶段名续播，进度数值不倒退。真实进度一旦更新就从零重新计时。
    广播上限 150 秒：超过就闭嘴，把“真卡死”留给任务看门狗（默认 180 秒）兜底。
    """

    _MAX_BROADCAST_SECONDS = 150.0

    def __init__(self, emit: Callable[[int, str], None], interval: float = 2.0):
        self._emit = emit
        self._interval = interval
        self._percent = 0
        self._label = ""
        self._last_at = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def update(self, percent: int, message: str) -> None:
        """真实进度：记下阶段名并重置静默计时。"""
        self._percent, self._label = percent, message
        self._last_at = time.monotonic()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            silent = time.monotonic() - self._last_at
            if silent < self._interval or silent > self._MAX_BROADCAST_SECONDS:
                continue  # 刚有真实进度不插嘴；广播太久闭嘴，卡死交给看门狗
            self._emit(self._percent, f"{self._label} · 已 {max(1, int(silent))} 秒")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)


class EsptoolFlasher(BaseFlasher):
    """乐鑫 ESP32 系列串口烧录：esptool 库连接、擦除、压缩写入、MD5 回读校验、硬复位。

    config 字段：port、baudrate（默认 921600）、base_address（默认 "0x0"，单文件
    整包烧 0x0；只烧应用镜像填 0x10000）、no_stub（默认 false）、connect_mode
    （默认 default_reset）、timeout_ms（留空 = 按固件大小自动估算：stub 模式
    至少 3 分钟、约 2 分钟 + 1 秒/32KB；no_stub 慢速模式约 3 分钟 + 1 秒/8KB；
    显式填写时按保存值原样生效）、retries（默认 1：USB 串口偶发断链时整包重烧
    次数）、erase_guard（默认 true：检测到 Flash 加密/安全启动时拒绝擦除，防止
    把量产加密芯片刷成砖）、full_erase（默认 false：默认只擦固件覆盖的扇区——
    写入命令 flash_defl_begin/flash_begin 本身按扇区擦，与 esptool CLI 默认行为
    一致；勾选后先整片擦再写入，大容量芯片要多花 1~2 分钟）、verify_boot（默认
    true：烧完读回 0x0 的 ESP 镜像头做启动健康门禁——只烧了应用镜像而 bootloader
    缺失/损坏时文件校验照样通过但板子起不来，这里会判失败；特殊布局可关）。
    """

    name = "esptool"
    serial_port_key = "port"

    #: ESP image 镜像头魔数（0xE9）：bootloader 区（0x0）第一个字节必是它，
    #: merge 整包从 0x0 烧的镜像头也是它。读回不是这个值说明启动区不是有效
    #: 镜像（空/坏/没烧 bootloader）——板子不会启动。
    BOOT_IMAGE_MAGIC = 0xE9

    def probe(self) -> dict[str, Any]:
        """检查 esptool 已安装、串口号已配置且在位。"""
        if importlib.util.find_spec("esptool") is None:
            return {"ok": False, "message": "缺少 esptool，请执行 uv sync --extra hardware"}
        port = str(self.config.get("port") or "").strip()
        if not port:
            return {"ok": False, "message": "未配置串口号（port）"}
        if not self._port_exists(port):
            candidates = self._esp_native_ports()
            hint = ""
            if len(candidates) == 1:
                hint = (f"；检测到乐鑫原生串口 {candidates[0]}——ESP32-S3 在运行/下载模式间切换"
                        "端口号会变，可在烧录台选它")
            return {"ok": False, "message": f"串口 {port} 不存在（当前可用：{self._port_list_text() or '无'}）{hint}"}
        return {"ok": True, "message": f"esptool 可用（串口 {port} @ {self.config.get('baudrate', 921600)}）"}

    def resource_keys(self) -> list[str]:
        """烧录期间独占该串口（与生产测试、手动控制互斥）。"""
        return [serial_resource_key(self.config.get("port"))]

    #: 写 Flash 时单块读超时（秒）。esptool 默认 3 秒：跳过整片擦除后 stub 边写边按
    #: 扇区擦除，个别区域（曾被反复写过的 12MB+ 段实测）单次擦除能停 17~30 秒以上，
    #: 3 秒必然误判断链。给足 60 秒；真死机由外层卡死看门狗（默认 180 秒）兜底。
    #: 并在块循环前把端口超时一次设好，避免每块都触发 Windows 上偶发失败的 SetCommState。
    BLOCK_TIMEOUT_S = 60.0

    #: 连接阶段等设备就绪：刚重启/刚枚举完/上一进程刚释放串口时，Windows 会短暂报
    #: “设备没有发挥作用”（ERROR_GEN_FAILURE 31）或“设备不识别此命令”（22）。
    #: 共 4 次尝试，间隔 2/4/6 秒；整包重试开启时还会再来一轮。
    CONNECT_ATTEMPTS = 4
    CONNECT_RETRY_DELAYS = (2.0, 4.0, 6.0)

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """校验固件后执行烧录；USB 串口偶发断链时按 retries 配置整包重烧。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        data = Path(firmware["path"]).read_bytes()
        if not data:
            raise FlashError(f"固件文件为空：{firmware['name']}")
        started = time.monotonic()
        timeout_ms, timeout_source = self._resolve_timeout_ms(request, data)
        attempts = self._attempts()
        for attempt in range(1, attempts + 1):
            try:
                return self._flash_once(
                    request, firmware, data, started, on_progress,
                    timeout_ms=timeout_ms, timeout_source=timeout_source,
                )
            except FlashError as exc:
                transient = _is_transient_error(exc)
                if attempt >= attempts or not transient:
                    if transient and attempts > 1:
                        raise FlashError(
                            f"{exc}（已自动重试 {attempt - 1} 次仍失败；"
                            "USB 原生串口反复掉线多为供电不足或线缆问题：换直连 USB 口/短粗线缆，或改用 UART 烧录）",
                            details=exc.details,
                        ) from exc
                    raise
                BaseFlasher._tick(on_progress, 0, f"通讯中断，第 {attempt + 1}/{attempts} 次重试")
                time.sleep(1.0)
        raise FlashError("esptool 烧录失败")  # 循环必然 return/raise，兜底

    def _attempts(self) -> int:
        """总尝试次数 = 1 + retries（配置夹在 0~5，默认 1 次重试）。"""
        try:
            retries = int(self.config.get("retries", 1))
        except (TypeError, ValueError):
            retries = 1
        return 1 + max(0, min(retries, 5))

    def _default_timeout_ms(self, size: int, no_stub: bool = False) -> int:
        """按固件大小估算的默认总超时（毫秒）。

        真机 16MB 整包（stub 压缩写 @921600）实测约 150 秒；按 stub 模式
        120s + 1s/32KB（16MB ≈ 10.5 分钟）留足余量。no_stub 走 ROM 慢速路径
        （约 10KB/s 量级），按 180s + 1s/8KB 估算（16MB ≈ 37 分钟）。
        """
        if no_stub:
            return max(300_000, 180_000 + size * 1000 // (8 * 1024))
        return max(180_000, 120_000 + size * 1000 // (32 * 1024))

    def _resolve_timeout_ms(self, request: dict[str, Any], data: bytes) -> tuple[int, str]:
        """解析本次烧录总超时：请求级 > 配置 > 按大小自动估算（显式值原样生效）。"""
        no_stub = bool(self.config.get("no_stub"))
        default_ms = self._default_timeout_ms(len(data), no_stub)
        return resolve_flash_timeout_ms(self.config, request.get("options"), default_ms)

    def _esp_native_ports(self) -> list[str]:
        """当前系统里乐鑫原生 USB 串口（VID 303A）；枚举失败返回空。"""
        try:
            from serial.tools import list_ports
        except ImportError:
            return []
        return [item.device for item in list_ports.comports() if item.vid == ESP_NATIVE_USB_VID]

    def _port_list_text(self) -> str:
        """当前在位的全部串口名（错误消息里给操作员指路）；枚举失败返回空串。"""
        try:
            from serial.tools import list_ports
        except ImportError:
            return ""
        return "、".join(item.device for item in list_ports.comports())

    def _pick_port(self, configured: str) -> tuple[str, str]:
        """选本次连接用的串口，返回（串口, 说明）。

        配置口在位直接用；不在位且系统里恰好有一个乐鑫原生口时自动跟随——
        ESP32-S3 在运行/下载模式间切换会换端口号，对着旧口提交只会白等。
        候选不唯一就不猜（怕误烧到别的板子），交回可读错误让操作员自己选。
        """
        if self._port_exists(configured):
            return configured, ""
        candidates = self._esp_native_ports()
        if len(candidates) == 1 and candidates[0] != configured:
            return candidates[0], f"配置的 {configured} 不在位，自动改用乐鑫串口 {candidates[0]}"
        return configured, ""

    def _connect(self, detect_chip: Any, tick: Any) -> tuple[Any, str]:
        """连接芯片，返回（esp, 端口说明）；串口暂时打不开时等一会儿再试。

        每轮重连前重新选口：设备掉线重枚举后可能换端口号（乐鑫原生 USB 尤其
        如此）。detect_chip 在打开串口阶段抛的 SerialException 没有日志可看，
        单独在这里按“端口打不开”识别并重试；其他连接失败（如芯片不在下载
        模式）原样抛出。
        """
        configured = str(self.config.get("port"))
        baud = int(self.config.get("baudrate", 921600))
        initial_baud = min(ESP_ROM_BAUD, baud) if baud > 0 else ESP_ROM_BAUD
        connect_mode = str(self.config.get("connect_mode", "default_reset"))
        note = ""
        port = configured
        for attempt in range(1, self.CONNECT_ATTEMPTS + 1):
            port, picked_note = self._pick_port(configured)
            if picked_note and picked_note != note:
                note = picked_note
                tick(5, f"{note}（重连 {attempt}/{self.CONNECT_ATTEMPTS}）")
            try:
                return detect_chip(port, baud=initial_baud, connect_mode=connect_mode), note
            except Exception as exc:
                text = str(exc).strip() or type(exc).__name__
                if not _is_port_open_error(text):
                    raise
                if attempt >= self.CONNECT_ATTEMPTS:
                    raise FlashError(
                        f"串口 {port} 打不开：{text}"
                        f"（已等待设备重新枚举仍失败；当前在位串口：{self._port_list_text() or '无'}）"
                        "——ESP32-S3 原生 USB 在运行/下载模式下端口号会变，请在烧录台重新选择；"
                        "确认供电充足（USB 口/线缆），或改用 UART 烧录",
                        details={"error": text},
                    ) from exc
                delay = self.CONNECT_RETRY_DELAYS[min(attempt - 1, len(self.CONNECT_RETRY_DELAYS) - 1)]
                tick(5, f"串口 {port} 暂时不可用，等待设备恢复（{attempt + 1}/{self.CONNECT_ATTEMPTS}）")
                self._settle_before_reconnect(port, delay)
        raise FlashError(f"串口 {port} 打不开")  # 循环必然 return/raise，兜底

    def _apply_baud(self, esp: Any) -> None:
        """连上并（如需要）启动 stub 后，把串口切到配置的高速波特率。

        握手/上传 stub 始终在 ROM 默认 115200 完成（见 ESP_ROM_BAUD）；ROM 不支持
        改波特率时保持 115200 继续烧录（与官方 esptool CLI 一致）。
        """
        try:
            baud = int(self.config.get("baudrate", 921600))
        except (TypeError, ValueError):
            return
        if baud <= ESP_ROM_BAUD:
            return
        try:
            esp.change_baud(baud)
        except Exception as exc:
            from esptool.util import NotImplementedInROMError

            if isinstance(exc, NotImplementedInROMError):
                return
            raise

    def _settle_before_reconnect(self, port: str, delay_s: float) -> None:
        """重连前先真睡满间隔：枚举得到串口 ≠ 驱动能打开。

        Windows 的 ERROR_GEN_FAILURE(31)“设备没有发挥作用”/ERROR_BAD_COMMAND(22)
        在驱动就绪前会持续几秒，而期间端口一直出现在设备列表里——只按“等设备
        重新出现”等待会立刻返回，4 次重试一次不歇连环撞墙（真机实测 4 秒就报
        “已等待设备重新枚举仍失败”）。策略：固定睡满 delay_s；若期间设备真掉线
        （列表里没了），再等它重新枚举回来。
        """
        time.sleep(delay_s)
        if not self._port_exists(port):
            self._wait_port_back(port, delay_s)

    def _wait_port_back(self, port: str, timeout_s: float) -> None:
        """等串口重新出现在系统里（USB 掉线/重枚举最长 timeout_s 秒）再返回。

        掉线后马上重连只会再吃一个 FileNotFoundError；设备重新枚举通常要几秒。
        只处理“设备消失”的场景：设备在位但打不开的等待由 _settle_before_reconnect 负责。
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._port_exists(port):
                time.sleep(0.5)  # 出现在设备列表里不等于驱动已就绪，再给半秒
                return
            time.sleep(0.5)

    def _port_exists(self, port: str) -> bool:
        """串口当前是否出现在本机设备列表里（枚举失败时不阻塞，按原节奏重试）。"""
        try:
            from serial.tools import list_ports
        except ImportError:
            return True
        return any(item.device == port for item in list_ports.comports())

    def _flash_once(
        self,
        request: dict[str, Any],
        firmware: dict[str, Any],
        data: bytes,
        started: float,
        on_progress: ProgressCallback | None,
        timeout_ms: int | None = None,
        timeout_source: str = "auto",
    ) -> dict[str, Any]:
        """一次完整烧录：连接→擦除→写入→校验→复位（失败由 flash() 决定是否重试）。"""
        options = request["options"]
        if timeout_ms is None:
            timeout_ms, timeout_source = self._resolve_timeout_ms(request, data)
        timeout_ms = max(1, int(timeout_ms))
        deadline = started + timeout_ms / 1000

        def check_deadline(stage: str) -> None:
            """总超时到点即终止（不依赖单步超时；提示如何调大）。"""
            if time.monotonic() > deadline:
                raise FlashError(
                    f"esptool 烧录超时（{timeout_ms} ms）：卡在“{stage}”"
                    "——检查串口/供电，或在烧录参数里调大 timeout_ms（留空自动按固件大小估算）"
                )
        try:
            base_address = int(str(self.config.get("base_address", "0x0")), 0)
        except ValueError as exc:
            raise FlashError(f"base_address 不是合法数字：{self.config.get('base_address')}") from exc
        no_stub = bool(self.config.get("no_stub"))
        full_erase = bool(self.config.get("full_erase"))
        log = io.StringIO()
        esp = None
        try:
            import esptool
            from esptool.cmds import detect_chip
            from esptool.util import FatalError
        except ImportError as exc:
            raise FlashError("缺少 esptool，请执行 uv sync --extra hardware") from exc

        def emit(percent: int, message: str) -> None:
            BaseFlasher._tick(on_progress, percent, message)

        # 心跳：整片擦除/单块扇区擦除/MD5 一停几十秒，按最后阶段名续播“已 N 秒”，
        # 别让界面只剩“N 秒没有新进度”的脉冲（看着像超时）
        beat = _SilenceHeartbeat(emit)

        def tick(percent: int, message: str) -> None:
            beat.update(percent, message)
            emit(percent, message)

        beat.start()
        try:
            with contextlib.redirect_stdout(log):
                tick(5, "连接芯片")
                esp, port_note = self._connect(detect_chip, tick)
                check_deadline("连接芯片")
                # Secure Download Mode 不支持 RAM 下载 / stub：与官方 esptool CLI 一致退回 ROM 模式
                if getattr(esp, "secure_download_mode", False) or getattr(esp, "stub_is_disabled", False):
                    no_stub = True
                if not no_stub:
                    esp = esp.run_stub()
                if not getattr(esp, "secure_download_mode", False):
                    self._apply_baud(esp)
                details: dict[str, Any] = {"chip": esp.CHIP_NAME, "stub": not no_stub,
                                           "timeout_ms": timeout_ms, "timeout_source": timeout_source}
                if port_note:
                    details["port_note"] = port_note
                tick(10, f"已连接 {esp.CHIP_NAME}")
                address = base_address
                # esptool 写入前补齐 4 字节对齐（_update_image_flash_params 只在烧
                # bootloader 偏移时改镜像头；merge 整包的头部参数已定好，这里不动镜像）
                if len(data) % 4:
                    data += b"\xFF" * (4 - len(data) % 4)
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
                if options["erase"]:
                    check_deadline("擦除 Flash")
                    self._guarded_erase(esp)
                    covers_whole_flash = flash_end is not None and address + len(data) >= flash_end
                    if not full_erase or covers_whole_flash:
                        # 默认按需擦（esptool CLI 同款行为）：写入命令 flash_defl_begin /
                        # flash_begin 本身按扇区擦掉镜像覆盖的区域，不用先整片擦——16MB
                        # 整片擦是几十秒的高电流窗口（镜像只覆盖一部分时纯属白等），实测
                        # 还会把 USB-Serial/JTAG 拉掉线。镜像覆盖整片时即使勾了 full_erase
                        # 也跳过：写入本来就会擦到全部扇区，结果等价且更安全。
                        details["erase"] = "needed"
                        tick(15, "按需擦除：写入时按扇区擦镜像覆盖的区域")
                    else:
                        details["erase"] = "device"
                        tick(15, "整片擦除中（最长 120 秒，取决于芯片容量）")
                        esp.erase_flash()
                        tick(20, "擦除完成")
                else:
                    details["erase"] = "none"
                compress = not no_stub
                image = zlib.compress(data, 9) if compress else data
                tick(25, f"写入固件 {firmware['name']}")
                if compress:
                    blocks = esp.flash_defl_begin(len(data), len(image), address)
                    timeout = self._prepare_write_timeout(esp)
                    seq = 0
                    while len(image) > 0:
                        check_deadline("写入固件")
                        block = image[0:esp.FLASH_WRITE_SIZE]
                        # timeout 必须是数字：esptool 4.x 的 command() 会 min(timeout, MAX_TIMEOUT)，
                        # 传 None 直接 TypeError（'<' not supported between 'int' and 'NoneType'）。
                        # 端口超时已在上一步设成同值，逐块写入不会再次重配置串口。
                        esp.flash_defl_block(block, seq, timeout=timeout)
                        seq += 1
                        image = image[esp.FLASH_WRITE_SIZE:]
                        # 声明单块预期时长：stub 边写边擦，个别扇区能停 30 秒以上，不是断链
                        tick(25 + int(seq / blocks * 60), f"写入 {seq}/{blocks} 块（单块含扇区擦除，最长 {int(timeout)} 秒）")
                    # 结束命令也按写块超时等待：16MB 压缩数据写完后 stub 可能还要收尾，
                    # 默认 3 秒会在数据已写完时误判断链（表现为空的串口读超时）。
                    # 先把阶段播报出去：这段时间进度条不动是正常的，不是设备没响应
                    check_deadline("等待结束确认")
                    tick(86, f"写入 {seq}/{blocks} 块完成，等待结束确认（最长 {int(timeout)} 秒）")
                    try:
                        esp.flash_defl_finish(reboot=False, timeout=timeout)
                    except Exception as exc:
                        # 数据块已经全部 ACK，丢的只是“退出压缩模式”这条命令的响应：
                        # 不能直接判失败——重连后回读 MD5，内容完整就继续完成复位
                        if not options["verify"]:
                            raise
                        details["finish_error"] = f"{type(exc).__name__}: {exc}"
                        tick(85, "结束命令无响应，重连回读校验")
                        try:
                            esp._port.close()
                        except Exception:
                            pass
                        esp, _port_note = self._connect(detect_chip, tick)
                        if not no_stub:
                            esp = esp.run_stub()
                        if not getattr(esp, "secure_download_mode", False):
                            self._apply_baud(esp)
                else:
                    blocks = esp.flash_begin(len(data), address)
                    timeout = self._prepare_write_timeout(esp)
                    seq = 0
                    while len(image) > 0:
                        check_deadline("写入固件")
                        block = image[0:esp.FLASH_WRITE_SIZE]
                        esp.flash_block(block + b"\xFF" * (esp.FLASH_WRITE_SIZE - len(block)), seq, timeout=timeout)
                        seq += 1
                        image = image[esp.FLASH_WRITE_SIZE:]
                        tick(25 + int(seq / blocks * 60), f"写入 {seq}/{blocks} 块（单块含扇区擦除，最长 {int(timeout)} 秒）")
                    if esp.IS_STUB:
                        check_deadline("结束写入")
                        esp.flash_finish(reboot=False)
                message = f"esptool 烧录完成：{firmware['name']} v{firmware['version']}"
                if "finish_error" in details:
                    message += "（结束响应丢失，已回读校验通过）"
                if port_note:
                    message += f"（{port_note}）"
                details["verified"] = False
                if options["verify"]:
                    # esptool 的 MD5 超时按 8 秒/MB 计：播报预期时长，进度条停住是正常的
                    md5_s = max(3, int(8 * len(data) / 1e6))
                    size_mb = len(data) / 1e6
                    size_text = f"{size_mb:.0f}MB" if size_mb >= 1 else f"{max(1, len(data) // 1024)}KB"
                    check_deadline("MD5 回读校验")
                    tick(88, f"MD5 回读校验中（{size_text} 约 {md5_s} 秒，最长 {md5_s + 15} 秒）")
                    self._prepare_md5_timeout(esp, len(data))
                    try:
                        digest = esp.flash_md5sum(address, len(data))
                    finally:
                        # MD5 回读会把端口读超时压到 3 秒左右；结束后恢复写块超时，
                        # 避免后续复位/重连/下一任务吃旧的小超时
                        self._prepare_write_timeout(esp)
                    if digest != hashlib.md5(data).hexdigest():
                        raise FlashError("MD5 回读校验失败：Flash 内容与固件不一致")
                    details["verified"] = True
                else:
                    message += "（未校验）"
                self._verify_boot_image(esp, details, tick, check_deadline)
                if options["reset"]:
                    check_deadline("复位运行")
                    tick(97, "复位运行")
                    esp.hard_reset()
                tick(100, "完成")
                log_tail = log.getvalue().strip()[-500:]
                if log_tail:
                    details["log_tail"] = log_tail
                    details["log_file"] = save_flash_log(log.getvalue(), firmware["name"], self.name)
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
            error_text = str(exc).strip() or type(exc).__name__
            detail = summarize_tool_error(f"{error_text}\n{raw}") or "未知错误"
            failure_details = {"log_tail": raw[-2000:], "error": error_text,
                               "timeout_ms": timeout_ms, "timeout_source": timeout_source}
            if raw:
                failure_details["log_file"] = save_flash_log(raw, firmware["name"], self.name)
            raise FlashError(f"esptool 烧录失败（{type(exc).__name__}）：{detail}", details=failure_details) from exc
        except Exception as exc:
            raw = log.getvalue().strip()
            if isinstance(exc, StopIteration):
                error_text = "StopIteration"
                detail = "与芯片的串口通讯中断（丢包后 esptool 内部重试无法恢复）"
            else:
                error_text = str(exc).strip() or type(exc).__name__
                detail = summarize_tool_error(f"{error_text}\n{raw}") or type(exc).__name__
            failure_details = {"log_tail": raw[-2000:], "error": error_text,
                               "timeout_ms": timeout_ms, "timeout_source": timeout_source}
            if raw:
                failure_details["log_file"] = save_flash_log(raw, firmware["name"], self.name)
            raise FlashError(f"esptool 烧录失败（{type(exc).__name__}）：{detail}", details=failure_details) from exc
        finally:
            beat.stop()
            if esp is not None:
                try:
                    esp._port.close()
                except Exception:
                    pass
            self.connected = False

    def _prepare_write_timeout(self, esp: Any) -> float:
        """把写阶段的端口读超时一次设好，块循环里不再反复 SetCommState。

        esptool 的 ``command()`` 只在 timeout 与端口当前值不同时才改端口；
        先把 pyserial 的超时设成块超时，后面每块传同一个数字就不会再触发
        Windows 上偶发失败的串口重配置。设置失败直接抛出，交给外层整包重试。
        """
        port = getattr(esp, "_port", None)
        if port is None:  # 极端情况（测试替身）：退回 esptool 默认 3 秒
            return 3.0
        port.timeout = self.BLOCK_TIMEOUT_S
        # 写超时同样要放大：stub 边收边擦扇区时主机侧写也可能被流控/缓冲堵住，
        # 默认 10 秒会在擦除中途抛 SerialTimeoutException("Write timeout")。
        try:
            port.write_timeout = self.BLOCK_TIMEOUT_S
        except (AttributeError, NotImplementedError):
            pass
        return self.BLOCK_TIMEOUT_S

    def _prepare_md5_timeout(self, esp: Any, size: int) -> None:
        """把端口超时对齐 esptool 即将使用的 MD5 超时，少一次 SetCommState。"""
        port = getattr(esp, "_port", None)
        if port is None:
            return
        try:
            from esptool.loader import MAX_TIMEOUT, MD5_TIMEOUT_PER_MB, timeout_per_mb
        except ImportError:  # 测试替身没有 esptool.loader
            return
        port.timeout = min(timeout_per_mb(MD5_TIMEOUT_PER_MB, size), MAX_TIMEOUT)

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

    def _verify_boot_image(self, esp: Any, details: dict[str, Any], tick: Any,
                           check_deadline: Any) -> None:
        """设备级启动健康门禁：读回 0x0 的镜像头，确认启动区是有效的 ESP 镜像。

        文件级校验（MD5）只证明「写进去的内容等于文件」，抓不住「只烧了应用镜像、
        0x0 的 bootloader 缺失/损坏，板子根本不会启动」——这与 FlashMagic 后端的
        向量表校验对称，是最后一道防线（full_erase 也救不了这个场景：擦了更起
        不来）。按 32 字节读镜像头，首字节 magic != 0xE9 判失败。Secure Download
        Mode 不支持读回命令、读回失败（个别 ROM/stub 组合）时降级跳过并在
        details 标注，不阻塞烧录；通道配置 verify_boot=false 可整体关闭。
        """
        if not bool(self.config.get("verify_boot", True)):
            details["boot_image_note"] = "verify_boot=false：未做启动镜像健康检查"
            return
        if getattr(esp, "secure_download_mode", False):
            details["boot_image_note"] = "Secure Download Mode 不支持读回：启动镜像健康检查已跳过"
            return
        check_deadline("启动镜像健康检查")
        tick(92, "启动镜像健康检查（读回 0x0 镜像头）")
        try:
            header = bytes(esp.read_flash(0, 32))
        except Exception as exc:  # noqa: BLE001 - 读回失败不阻塞烧录，如实标注即可
            details["boot_image_note"] = f"读回镜像头失败，健康检查已跳过：{type(exc).__name__}"
            return
        if header[:1] == bytes([self.BOOT_IMAGE_MAGIC]):
            details["boot_image_ok"] = True
            return
        details["boot_image_ok"] = False
        magic_text = f"0x{header[0]:02X}" if header else "（读回为空）"
        raise FlashError(
            f"文件已写入并校验，但启动镜像健康检查未通过：0x0 处不是有效的 ESP 镜像"
            f"（magic={magic_text}，应为 0xE9）——板子可能无法启动。"
            "只烧了应用镜像时请先烧引导程序（bootloader），量产请直接烧 merge 整包；"
            "确认产品就是特殊布局时可在通道里关闭 verify_boot",
        )
