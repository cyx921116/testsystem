"""SWD 调试器烧录（pyOCD 通用后端，覆盖 STM32 / LPC1768 等 Cortex-M 芯片）。

器件支持分两层：pyOCD 内置少量常见型号（STM32F1/F4/F7/H7、LPC1768 等），其余靠厂商的
CMSIS DFP 器件包——随 Windows 发布包分发的 ``vendor/cmsis_pack/*.pack``（STM32G4 系列）
由本后端在烧录前自动查找，通道 ``pack`` 还可指向别的 .pack（文件或目录）；「目标器件」
填包里的器件名即可（大小写不敏感，如 ``STM32G431VBTx``）。认不出时错误消息直接列出
名称相近的可用器件，不用再去翻 ``pyocd list --targets``。
探针支持 CMSIS-DAP（DAPLink）、ST-Link、J-Link 等，多探针时用 ``probe_serial`` 选择。

注意：pyOCD 的编程器写完**不做回读校验**（FlashLoader 里校验仍是 TODO），本后端在
``verify`` 开启时自己按 1KB 块 ``read_memory_block8`` 回读比对——.bin 从基地址起整段，
.hex/.elf 按文件里各数据段的地址逐一比对（解析口径与 pyOCD FileProgrammer 一致）。
"""
from __future__ import annotations

import difflib
import importlib.util
import os
import sys
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..config import vendor_dir
from ..flasher import (BaseFlasher, FlashError, ProgressCallback, find_firmware,
                       resolve_flash_timeout_ms, summarize_tool_error, validate_flash_request)
from ..utils import utc_now

#: 随包分发的 CMSIS 器件包目录（vendor/cmsis_pack/*.pack，Windows 发布包携带）
PACK_DIRECTORY = "cmsis_pack"

#: 本进程里从 .pack 注册进 pyOCD 目标表的器件：归一化器件名 → 包文件名
_PACK_SOURCES: dict[str, str] = {}

#: pyOCD 运行期常见报错（异常文本，不分大小写）→ 现场处置提示，跟在一行摘要后面
_RUNTIME_HINTS = (
    ("target not detected", "SWD 上读不到目标芯片：确认板子已上电、SWDIO/SWCLK/GND 接线，或调低 SWD 频率（frequency）"),
    ("get idcode error", "探针读不到目标芯片的 IDCODE：先查板子供电与 SWD 接线"),
    ("firmware version does not support", "探针固件太旧：先升级 ST-Link / J-Link 固件"),
    ("older firmware version", "探针固件太旧：先升级 ST-Link / J-Link 固件"),
    ("usb error", "探针 USB 通讯失败：换 USB 口/线，或重装探针驱动"),
    ("endpoint", "探针 USB 接口打不开：多为探针驱动没装（ST-Link 工位先装 vendor/st_link 里的驱动安装器）"),
)


def _runtime_hint(text: str) -> str:
    lowered = text.lower()
    for marker, hint in _RUNTIME_HINTS:
        if marker in lowered:
            return f"——{hint}"
    return ""


def pyocd_installed() -> bool:
    if "pyocd" in sys.modules:
        return True
    return importlib.util.find_spec("pyocd") is not None


def bundled_pack_files() -> list[Path]:
    """随包分发的 CMSIS Pack（vendor/cmsis_pack/*.pack，按文件名排序）。"""
    folder = vendor_dir(PACK_DIRECTORY)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.glob("*.pack") if path.is_file())


def target_support(target: str, pack_files: Sequence[Path]) -> dict[str, str]:
    """判断 pyOCD 认不认识 ``target``、靠什么认识（不连硬件）。

    先查 pyOCD 的目标表（内置型号 + 本进程已注册过的 pack 器件），再逐个翻 .pack；命中
    pack 就把这一个器件注册进目标表（与 pyOCD 自己加载 pack 同一套 ``populate_device``，
    只是不把整包几百个型号都注册进来）。不认识时抛 FlashError，消息里带名称相近的可用器件。
    """
    from pyocd.target import TARGET, normalise_target_type_name
    from pyocd.target.pack.cmsis_pack import CmsisPack, MalformedCmsisPackError
    from pyocd.target.pack.pack_target import PackTargets

    key = normalise_target_type_name(target)
    if key in _PACK_SOURCES:
        return {"part": target, "source": "pack", "pack": _PACK_SOURCES[key]}
    if key in TARGET:
        return {"part": target, "source": "builtin", "pack": ""}
    known: dict[str, str] = {name: name for name in TARGET}
    for pack_file in pack_files:
        try:
            devices = list(CmsisPack(str(pack_file)).devices)
        except (OSError, ValueError, zipfile.BadZipFile, MalformedCmsisPackError) as exc:
            raise FlashError(f"CMSIS Pack 无法解析：{pack_file}（{type(exc).__name__}）") from exc
        for device in devices:
            name = normalise_target_type_name(device.part_number)
            known[name] = device.part_number  # 包里写的器件名大小写更规范，盖掉注册表里的小写键
            if name != key:
                continue
            PackTargets.populate_device(device)
            if key not in TARGET:
                break  # 器件定义残缺时 pyOCD 只告警不注册：当作这个包里没有
            _PACK_SOURCES[key] = pack_file.name
            return {"part": device.part_number, "source": "pack", "pack": pack_file.name}
    close = difflib.get_close_matches(key, list(known), n=4, cutoff=0.5)
    hint = f"；名称相近：{'、'.join(known[name] for name in close)}" if close else ""
    raise FlashError(
        f"pyOCD 不认识目标器件「{target}」：当前可用 {len(known)} 种器件（pyOCD 内置 + 随包/已配置的 "
        f"CMSIS Pack）里没有它{hint}。其它型号：把厂商 .pack 放到 vendor/{PACK_DIRECTORY}/ 目录，"
        "或在通道参数 pack 里填 .pack 路径"
    )


def _boot_address(target: Any) -> int | None:
    """目标启动区起始地址（.bin 没填 base_address 时 pyOCD 就烧到这里）。"""
    memory_map = getattr(target, "memory_map", None)
    if memory_map is None:
        return None
    boot_memory = memory_map.get_boot_memory()
    return boot_memory.start if boot_memory is not None else None


def _image_regions(path: Path, base_address: int | None, boot_address: int | None) -> list[tuple[int, bytes]]:
    """固件要写进目标存储器的 (地址, 数据) 段，解析口径与 pyOCD FileProgrammer 一致：
    .bin 从 base_address（没填就是启动区起始）起整段；.hex 按记录里的连续地址段；
    .elf/.axf 取每个 PT_LOAD 段的加载地址。"""
    suffix = path.suffix.lower()
    if suffix == ".bin":
        data = path.read_bytes()
        address = base_address if base_address is not None else boot_address
        return [(address, data)] if address is not None and data else []
    if suffix == ".hex":
        from intelhex import IntelHex

        hex_object = IntelHex(str(path))
        return [(start, hex_object.tobinstr(start, end - 1))
                for start, end in hex_object.segments() if end > start]
    from elftools.elf.elffile import ELFFile

    with path.open("rb") as stream:
        elf = ELFFile(stream)
        return [(segment["p_paddr"], bytes(segment.data()))
                for segment in elf.iter_segments()
                if segment.header.p_type == "PT_LOAD" and segment.header.p_filesz != 0]


class PyOCDFlasher(BaseFlasher):
    """pyOCD SWD 烧录：连接探针、擦除、编程、回读校验、复位运行。

    config 字段：target（器件名，如 stm32f103rc / lpc1768 / STM32G431VBTx，必填，
    大小写不敏感）、probe_serial（探针序列号，多个探针时选一个）、frequency（SWD 频率 Hz，
    默认 4000000）、base_address（.bin 烧录基地址，默认空 = 目标 Flash 起始）、pack
    （CMSIS Pack 路径，.pack 文件或放 .pack 的目录，可选；vendor/cmsis_pack/ 下随包的
    会自动查找）、chip_erase（auto|sector|chip，默认 auto）、connect_mode（默认 halt：
    烧前停在复位向量，个别板子用 under_reset）、timeout_ms（总超时，默认 180000；
    显式填写时按保存值原样生效）。
    """

    name = "pyocd"

    def probe(self) -> dict[str, Any]:
        """检查 pyOCD 已安装、器件名已配置且认得出（内置或 .pack 里有）；不连硬件。"""
        if not pyocd_installed():
            return {"ok": False, "message": "缺少 pyocd，请执行 uv sync --extra hardware"}
        target = str(self.config.get("target") or "").strip()
        if not target:
            return {"ok": False, "message": "未配置目标器件（target），如 stm32f103rc / lpc1768 / STM32G431VBTx"}
        try:
            support = target_support(target, self.pack_files())
        except FlashError as exc:
            return {"ok": False, "message": str(exc)}
        source = "内置支持" if support["source"] == "builtin" else f"CMSIS Pack {support['pack']}"
        return {"ok": True, "message": f"pyOCD 可用（目标 {support['part']}，{source}）"}

    def resource_keys(self) -> list[str]:
        """同一调试探针同一时刻只能被一方使用。"""
        serial = str(self.config.get("probe_serial") or "").strip()
        return [f"pyocd:{serial or 'default'}"]

    def pack_files(self) -> list[Path]:
        """要查找的 CMSIS Pack：通道 ``pack`` 指定的（文件或目录下的 *.pack）在前，随包分发的在后。"""
        files: list[Path] = []
        explicit = os.path.expandvars(os.path.expanduser(str(self.config.get("pack") or "").strip()))
        if explicit:
            path = Path(explicit)
            if path.is_dir():
                files.extend(sorted(item for item in path.glob("*.pack") if item.is_file()))
                if not files:
                    raise FlashError(f"CMSIS Pack 目录里没有 .pack 文件：{explicit}")
            elif path.is_file():
                files.append(path)
            else:
                raise FlashError(f"CMSIS Pack 不存在：{explicit}")
        files.extend(bundled_pack_files())
        return files

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """pyOCD 烧录主流程：器件解析 → 探针会话 → FileProgrammer → 回读校验 → 复位。"""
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
        if not is_bin and base_address is not None:
            raise FlashError("base_address 仅对 .bin 固件生效；.hex/.elf 按文件内地址烧录")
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

        # 器件解析放在连探针之前：配置错了不碰硬件就报出来
        pack_files = self.pack_files()
        support = target_support(target, pack_files)

        session_options: dict[str, Any] = {
            "target_override": support["part"],
            "frequency": int(self.config.get("frequency", 4000000)),
            "hide_programming_progress": True,  # 进度走我们自己的回调（进度窗口按块合成）
        }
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
                tick(10, f"已连接目标 {support['part']}")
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
                if options["erase"]:
                    tick(12, "擦除/编程（pyOCD 按需擦除）")
                check_deadline("写入固件")
                programmer.program(str(firmware_path), **kwargs)
                check_deadline("写入固件完成")
                message = f"pyOCD 烧录完成：{firmware['name']} v{firmware['version']}"
                details: dict[str, Any] = {
                    "target": target,
                    "target_part": support["part"],
                    "target_source": "builtin" if support["source"] == "builtin" else f"pack:{support['pack']}",
                    "verified": False,
                    "timeout_ms": timeout_ms, "timeout_source": timeout_source,
                }
                regions = _image_regions(firmware_path, base_address, _boot_address(session.target))
                if options["verify"]:
                    tick(85, "回读校验")
                    verified_bytes = self._verify(session, regions, on_progress, check_deadline)
                    if verified_bytes:
                        details["verified"] = True
                        details["verified_bytes"] = verified_bytes
                    else:
                        details["verify_note"] = "固件没有落在目标可写区域的数据，无可校验内容"
                if not details["verified"]:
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
            if "not recognized" in str(exc):
                # 解析时找得到、建会话时 pyOCD 仍不认：按当前器件表重新给一次带提示的消息
                try:
                    target_support(target, pack_files)
                except FlashError as hint_exc:
                    raise FlashError(str(hint_exc)) from exc
            detail = summarize_tool_error(str(exc)) or "未知错误"
            raise FlashError(f"pyOCD 烧录失败：{detail}{_runtime_hint(str(exc))}") from exc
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

    def _verify(self, session: Any, regions: list[tuple[int, bytes]], on_progress: ProgressCallback | None,
                check_deadline: Any = None) -> int:
        """按 1KB 块回读比对（pyOCD 编程器本身不带校验），返回校验过的字节数。

        只比对落在目标可写区域里的数据——pyOCD 写入时同样把映射外的数据段丢掉只告警。"""
        target = session.target
        memory_map = getattr(target, "memory_map", None)
        chunk_size = 1024
        chunks: list[tuple[int, bytes]] = []
        for address, region_data in regions:
            for offset in range(0, len(region_data), chunk_size):
                chunk_address = address + offset
                if memory_map is not None:
                    region = memory_map.get_region_for_address(chunk_address)
                    if region is None or not region.is_writable:
                        continue
                chunks.append((chunk_address, region_data[offset:offset + chunk_size]))
        for index, (chunk_address, chunk) in enumerate(chunks):
            if check_deadline is not None:
                check_deadline("回读校验")
            got = bytes(target.read_memory_block8(chunk_address, len(chunk)))
            if got != chunk:
                raise FlashError(
                    f"回读校验失败：偏移 0x{chunk_address:X}（写 {chunk[:4].hex(' ')} / 读 {got[:4].hex(' ')}）"
                )
            if on_progress:
                BaseFlasher._tick(on_progress, 85 + int((index + 1) / len(chunks) * 10), f"校验 {index + 1}/{len(chunks)} 块")
        return sum(len(chunk) for _, chunk in chunks)
