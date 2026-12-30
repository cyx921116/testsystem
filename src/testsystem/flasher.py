"""固件烧录框架。

框架阶段：定义统一的后端接口、固件仓管理和可追溯烧录记录，内置仿真烧录器，
无硬件也能跑通烧录流程。执行器、编译器和前端的接入路线见 docs/FIRMWARE_FLASH.md。
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import data_dir as config_data_dir
from .utils import json_dumps, new_id, render_template, utc_now

ProgressCallback = Callable[[int, str], None]

INDEX_FILE = "firmware.json"

# 固件仓清单的读-改-写互斥（单进程内多线程并发登记时不丢条目）
_INDEX_LOCK = threading.Lock()


class FlashError(RuntimeError):
    """固件烧录相关错误的统一异常。

    ``details`` 是可选的排错信息（工具原始输出尾部、返回码等）：烧录台把它存进
    任务 details 供页面「详情」查看；生产测试流程只取 message，不进测试项消息。
    """

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details or {})


#: 厂商工具输出里不算错误内容的行前缀（横幅、驱动版本清单等）
_NOISE_LINE_PREFIXES = (
    "FlashMagic", "(c) Embedded", "Use -h", "ARM7", "Cortex",
    "External Memory Driver", "CAN Driver", "USB Driver",
)
_NOISE_LINE_PATTERNS = (
    re.compile(r"^[\d.]+\s+build\s+\d+", re.IGNORECASE),
    re.compile(r"^Traceback \(most recent call last\):"),
    re.compile(r'^\s*File "[^"]+", line \d+'),
    re.compile(r"^https?://\S+$"),
)
#: 看起来像错误的关键词（中英文）；USB 串口断链类消息本身不带 error/failed，
#: 也要能命中，否则会被工具最后的进度行（如 “Compressed …”）盖掉
_ERROR_HINTS = (
    "error", "fatal", "exception", "failed", "failure", "unable",
    "missing", "incomplete", "broken",
    "timeout", "timed out", "denied", "refused", "no ack", "not found",
    "serial data stream stopped", "no serial data received",
    "packet content transfer stopped", "invalid head of packet",
    "stopped responding", "cannot configure port",
    "失败", "错误", "异常", "超时", "无法", "未找到", "不一致", "不匹配",
    "设备没有发挥作用", "设备不识别此命令",
)


def summarize_tool_error(text: str, max_length: int = 200) -> str:
    """把厂商工具/库的多行报错压成一行（产线看摘要，完整输出放 details）。

    跳过空行、横幅与驱动版本清单、traceback 头与栈帧、纯 URL 行；优先取像错误的
    那一行（error/fatal/failed/超时/失败…），没有就取最后一条有内容的行。
    """
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(_NOISE_LINE_PREFIXES):
            continue
        if any(pattern.match(line) for pattern in _NOISE_LINE_PATTERNS):
            continue
        line = re.sub(r"\s*See https?://\S+", "", line)
        line = re.sub(r"https?://\S+", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    if not lines:
        return ""
    chosen = next(
        (line for line in lines if any(hint in line.lower() for hint in _ERROR_HINTS)),
        lines[-1],
    )
    if len(chosen) > max_length:
        chosen = chosen[: max_length - 1].rstrip() + "…"
    return chosen


def firmware_dir() -> Path:
    """固件仓目录：<数据目录>/firmware（数据目录由 config.data_dir() 决定）。"""
    return config_data_dir() / "firmware"


#: 新登记固件的内容寻址存储子目录：文件按 SHA-256 命名，同内容只存一份；
#: 老版本登记的文件仍在固件仓根目录按原文件名放（条目没有 stored_name 就走老路径）
FIRMWARE_BLOBS_SUBDIR = "blobs"


def firmware_blob_dir() -> Path:
    """固件 blob 目录：<数据目录>/firmware/blobs，内容寻址（文件名 = SHA-256）。"""
    return firmware_dir() / FIRMWARE_BLOBS_SUBDIR


def firmware_storage_path(entry: dict[str, Any]) -> Path:
    """固件条目对应文件的落盘路径。

    新登记的条目 stored_name 是内容哈希（≠ 文件名），文件在 blobs/ 下按哈希存；
    版本化之前的老条目（以及读取老清单时补的 stored_name = 文件名）沿用固件仓根目录原文件名。
    """
    stored = entry.get("stored_name")
    if stored and str(stored) != str(entry.get("name", "")):
        return firmware_blob_dir() / str(stored)
    return firmware_dir() / str(entry.get("name", ""))


def sha256_file(path: str | Path) -> str:
    """分块计算文件 SHA-256（1MB 一块，固件文件可能很大）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: 固件地址范围缓存：键 =（绝对路径, mtime_ns, size），避免每次列表/烧录都重新解析 MB 级 hex
_ADDRESS_RANGE_CACHE: dict[tuple[str, int, int], tuple[int, int] | None] = {}


def firmware_address_range(path: str | Path) -> tuple[int, int] | None:
    """估算固件的地址范围 (起, 止)，用于区分引导程序/应用程序与烧录进度换算。

    只解析 Intel HEX 的记录头（**不校验内容**；真正烧什么由烧录工具说了算）；
    .bin 没有地址信息，返回 None。扩展地址记录类型 02（段）/04（线性）都支持。
    """
    target = Path(path)
    if target.suffix.lower() not in (".hex", ".ihex"):
        return None
    try:
        stat = target.stat()
    except OSError:
        return None
    key = (str(target.resolve()), stat.st_mtime_ns, stat.st_size)
    if key in _ADDRESS_RANGE_CACHE:
        return _ADDRESS_RANGE_CACHE[key]
    extent: tuple[int, int] | None = None
    try:
        text = target.read_text(encoding="ascii", errors="ignore")
    except OSError:
        text = ""
    base = 0
    low: int | None = None
    high: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith(":"):
            continue
        try:
            payload = bytes.fromhex(line[1:])
        except ValueError:
            extent = None
            break
        if len(payload) < 5:
            extent = None
            break
        count = payload[0]
        offset = (payload[1] << 8) | payload[2]
        record_type = payload[3]
        if record_type == 0:
            address = base + offset
            low = address if low is None else min(low, address)
            high = address + count if high is None else max(high, address + count)
        elif record_type == 2 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 4
        elif record_type == 4 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 16
        elif record_type == 1:
            break
    if low is not None and high is not None and high > low:
        extent = (low, high)
    _ADDRESS_RANGE_CACHE[key] = extent
    return extent


#: 固件块数缓存（键同地址范围缓存）
_BLOCK_COUNT_CACHE: dict[tuple[str, int, int], int] = {}


def firmware_block_count(path: str | Path, block_size: int = 0x200) -> int:
    """固件覆盖的烧录块数（默认 512 字节/块），用于按完成块数算烧录进度。

    fm.exe 的 Programming/Verifying 行只给块起始地址，而且**不保证按地址升序**输出；
    用「地址范围的比例」会把进度算错（实测应用固件会从高地址往低地址走，进度一下子就
    冲到 90% 然后不动）。按已见块数 / 总块数统计与顺序无关，进度才和实际工作量一致。
    .bin 没有地址信息，按文件大小估算。
    """
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return 0
    key = (str(target.resolve()), stat.st_mtime_ns, stat.st_size)
    if key in _BLOCK_COUNT_CACHE:
        return _BLOCK_COUNT_CACHE[key]
    if target.suffix.lower() not in (".hex", ".ihex"):
        count = (stat.st_size + block_size - 1) // block_size
        _BLOCK_COUNT_CACHE[key] = count
        return count
    try:
        text = target.read_text(encoding="ascii", errors="ignore")
    except OSError:
        return 0
    base = 0
    blocks: set[int] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith(":"):
            continue
        try:
            payload = bytes.fromhex(line[1:])
        except ValueError:
            return 0
        if len(payload) < 5:
            return 0
        count = payload[0]
        offset = (payload[1] << 8) | payload[2]
        record_type = payload[3]
        if record_type == 0 and count:
            start = base + offset
            end = start + count
            blocks.update(range(start // block_size, (end - 1) // block_size + 1))
        elif record_type == 2 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 4
        elif record_type == 4 and len(payload) >= 6:
            base = ((payload[4] << 8) | payload[5]) << 16
        elif record_type == 1:
            break
    result = len(blocks)
    _BLOCK_COUNT_CACHE[key] = result
    return result


def load_firmware_index() -> list[dict[str, Any]]:
    """读取固件仓清单（firmware.json）；文件不存在视为空仓，格式错误抛 FlashError。

    版本管理之前的旧条目（没有 stored_name / active 标志）在这里补齐内存视图：
    stored_name 沿用原文件名，每个固件名把登记最新的一条标成当前版本——只补内存里的
    返回结果，下次登记/删除重写清单时自然落盘。
    """
    index_path = firmware_dir() / INDEX_FILE
    if not index_path.exists():
        return []
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FlashError(f"固件清单读取失败：{exc}") from exc
    if not isinstance(data, list):
        raise FlashError("固件清单格式错误：firmware.json 应为数组")
    for position, entry in enumerate(data):
        # 逐项校验：清单被手工改坏（元素不是对象、缺名字）时给出可读错误，
        # 而不是让 find_firmware/接口在 entry.get 上抛 AttributeError 变成 500
        if not isinstance(entry, dict):
            raise FlashError(f"固件清单格式错误：第 {position + 1} 项不是对象，请修复或删除 firmware.json")
        if not isinstance(entry.get("name"), str) or not entry["name"]:
            raise FlashError(f"固件清单格式错误：第 {position + 1} 项缺少固件名称，请修复或删除 firmware.json")
    # 旧条目补 stored_name / active：每个固件名保证恰有一条当前版本（标志被手工删掉时
    # 取登记最新的一条），否则 find_firmware 按「当前版本」解析会没有着落
    versions_by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in data:
        entry.setdefault("stored_name", str(entry["name"]))
        versions_by_name.setdefault(str(entry["name"]), []).append(entry)
    for versions in versions_by_name.values():
        if not any(entry.get("active") for entry in versions):
            newest = max(versions, key=lambda item: str(item.get("registered_at") or ""))
            newest["active"] = True
    # 升级前登记的老条目没有地址范围：按仓里的文件补算一次，前端据此区分引导程序与应用程序
    for entry in data:
        if entry.get("start_address") is None:
            extent = firmware_address_range(firmware_storage_path(entry))
            if extent is not None:
                entry["start_address"], entry["end_address"] = extent
    return data


def save_firmware_index(index: list[dict[str, Any]]) -> None:
    """把固件仓清单写回 firmware.json：先写临时文件再原子替换，崩溃不会留下半截清单。"""
    directory = firmware_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / INDEX_FILE
    temp_path = directory / f"{INDEX_FILE}.{os.getpid()}.tmp"
    temp_path.write_text(json_dumps(index), encoding="utf-8")
    os.replace(temp_path, target)


#: 固件按整机部件分类（产品主索引下的二级索引）：登记、固件仓展示、烧录台/流程选固件都用这一份口径。
#: 这只是**种子默认名单**——运行时名单存 settings（可增删改，见 Database.firmware_components / app.py 部件管理端点）
DEFAULT_FIRMWARE_COMPONENTS = ("运控", "主控", "整机", "主轴电机", "打刀电机", "3D探针无线通讯模块")

#: Windows 文件名的非法字符（< > : " | ? * 与控制字符；/ \ 由调用方先按路径分隔符剥掉）。
#: 冒号在 NTFS 上是交换数据流（``bb:bad.bin`` 会写出 0 字节宿主文件 ``bb``），必须整个拒掉
ILLEGAL_FIRMWARE_NAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
#: Windows 保留设备名：当成文件名建不出文件（``CON.bin`` 这种也算）
WINDOWS_RESERVED_FILE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{digit}" for digit in range(1, 10)), *(f"LPT{digit}" for digit in range(1, 10))}
)


def register_firmware(
    source: str | Path,
    version: str,
    product_model: str = "",
    description: str = "",
    component: str = "",
    set_active: bool = True,
) -> dict[str, Any]:
    """把固件文件复制进固件仓并登记为一个版本，返回清单条目。

    固件以文件名为身份做版本管理：同名但内容（SHA-256）不同 = 新增一个版本条目，
    旧版本条目与文件原样保留；同名同内容 = 只更新那条登记的版本/产品/部件/描述，
    不另增历史。**版本号唯一**：同名固件的同一版本号只能对应一份内容——
    版本号已被另一份内容占用时拒绝登记（防止 名称@版本 引用随时间悄悄指向不同内容）。
    文件按内容寻址存进 firmware/blobs/<SHA-256><原扩展名>（保留扩展名，
    烧录后端靠它判断固件格式），同内容同扩展名的固件共享同一份 blob。
    set_active=True（默认）把这条登记设为该固件名的当前版本——
    流程与烧录台里没钉版本的引用烧的就是当前版本；False 只入库不动当前指针。

    文件名与清单文件 firmware.json 相同（不区分大小写）的固件会被拒绝，防止覆盖清单；
    Windows 起不出来的文件名（非法字符 / 结尾的点或空格 / 保留设备名）也会被拒绝——
    否则要么写不进去当场 500，要么落盘的名字和登记的名字对不上，之后按名字找不到。
    component 为固件所属部件的自由标签（合法性由调用方按本机部件名单校验），按产品+部件二级索引；留空 = 通用。
    """
    source_path = Path(source)
    if not source_path.is_file():
        raise FlashError(f"固件文件不存在：{source_path}")
    if not str(version).strip():
        raise FlashError("固件版本不能为空")
    name = source_path.name
    if ILLEGAL_FIRMWARE_NAME_CHARS.search(name):
        raise FlashError(f'固件文件名含 Windows 不允许的字符（< > : " | ? * 或控制字符）：{name}')
    if name != name.rstrip(" ."):
        raise FlashError("固件文件名不能以点或空格结尾（Windows 落盘时会丢掉它们，之后按名字找不到文件）")
    if name.split(".", 1)[0].upper() in WINDOWS_RESERVED_FILE_NAMES:
        raise FlashError(f"固件文件名不能用 Windows 保留设备名（CON、NUL、COM1…）：{name}")
    component = str(component or "").strip()
    if name.lower() == INDEX_FILE:
        raise FlashError(f"固件文件名不能为 {INDEX_FILE}（与固件清单文件冲突）")
    with _INDEX_LOCK:
        directory = firmware_dir()
        directory.mkdir(parents=True, exist_ok=True)
        content_sha = sha256_file(source_path)
        index = load_firmware_index()
        # 版本号唯一约束：同名同版本号已被另一份内容占用时拒绝（先于 blob 复制，拒绝不留孤儿文件）。
        # 同名同内容的重复登记不受影响——那条登记改版本号时同样不能撞上别的版本。
        version_text = str(version).strip()
        clash = next(
            (
                item for item in index
                if item.get("name") == name
                and str(item.get("version") or "").strip() == version_text
                and item.get("sha256") != content_sha
            ),
            None,
        )
        if clash is not None:
            raise FlashError(
                f"版本号已存在：{name} 的 v{version_text} 已登记过另一份内容"
                f"（SHA-256 {str(clash.get('sha256') or '')[:12]}…）。"
                "同一固件的版本号不能复用，请改用新版本号；确要替换内容请先删除该版本再登记"
            )
        # blob 保留原始扩展名（<sha256><后缀>）：烧录后端按扩展名判断固件格式（.hex 走 Intel HEX、
        # .bin 走基地址烧录），内容寻址的去重键仍然是完整 stored_name；同内容同扩展名只存一份
        stored_name = f"{content_sha}{source_path.suffix.lower()}"
        blob_path = firmware_blob_dir() / stored_name
        if not blob_path.exists():
            # 先写临时文件再原子替换：复制中途失败（磁盘满、路径超长等）不留半截固件，
            # 失败时清理临时文件并把 OSError 转成可读的 FlashError；同内容重复登记直接复用 blob
            blob_dir = firmware_blob_dir()
            blob_dir.mkdir(parents=True, exist_ok=True)
            temporary = blob_dir / f".{stored_name}.{os.getpid()}.tmp"
            try:
                shutil.copy2(source_path, temporary)
                os.replace(temporary, blob_path)
            except OSError as exc:
                temporary.unlink(missing_ok=True)
                raise FlashError(f"固件复制进固件仓失败：{exc}") from exc
        entry = {
            "id": new_id("fw"),
            "name": name,
            "version": str(version),
            "product_model": product_model,
            "component": component,
            "description": description,
            "size": blob_path.stat().st_size,
            "sha256": content_sha,
            "stored_name": stored_name,
            "active": False,
            "registered_at": utc_now(),
        }
        extent = firmware_address_range(source_path)
        if extent is not None:
            # Intel HEX 的地址范围：引导程序从 0x0 开始，应用从链接基址开始（LPC1768 是 0x4000）
            entry["start_address"], entry["end_address"] = extent
        relabel = next(
            (item for item in index if item.get("name") == name and item.get("sha256") == content_sha), None
        )
        if relabel is not None:
            # 同名同内容重复登记：视为改登记信息（比如补版本号/部件），不另增一条历史
            for key in ("version", "product_model", "component", "description", "registered_at"):
                relabel[key] = entry[key]
            if set_active:
                _mark_active(index, relabel)
            save_firmware_index(index)
            return relabel
        siblings = [item for item in index if item.get("name") == name]
        if set_active:
            for item in siblings:
                item["active"] = False
            entry["active"] = True
        elif siblings and not any(item.get("active") for item in siblings):
            # 不抢当前指针时这个固件名恰好没有当前版本（标志被手工删过）：既有最新一版继续生效
            newest = max(siblings, key=lambda item: str(item.get("registered_at") or ""))
            newest["active"] = True
        elif not siblings:
            entry["active"] = True  # 该固件名的第一个版本只能是当前版本
        index.append(entry)
        save_firmware_index(index)
        return entry


def _mark_active(index: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    """把 entry 设为其固件名的当前版本（同名的其余条目全部让位）。"""
    for item in index:
        if item.get("name") == entry.get("name"):
            item["active"] = item is entry
    entry["active"] = True


def validate_firmware(entry: dict[str, Any]) -> dict[str, Any]:
    """确认固件文件存在且 SHA-256 与登记一致，返回附带实际路径的清单条目。"""
    path = firmware_storage_path(entry)
    if not path.is_file():
        raise FlashError(f"固件文件丢失：{entry.get('name', '')}")
    if sha256_file(path) != entry.get("sha256"):
        raise FlashError(f"固件校验和不匹配：{entry.get('name', '')}")
    return {**entry, "path": str(path)}


def _current_entry(index: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """某固件名的当前版本：active 标志优先，缺失（老清单）时取登记最新的一条。"""
    versions = [item for item in index if item.get("name") == name]
    active = next((item for item in versions if item.get("active")), None)
    if active is not None:
        return active
    return max(versions, key=lambda item: str(item.get("registered_at") or ""))


def find_firmware(name_or_id: str) -> dict[str, Any]:
    """按名称（当前版本）、ID（精确版本）或 名称@版本（钉住版本）查找固件并校验文件完整性。

    三种写法的解析优先级：精确文件名 > ID > 名称@版本，文件名本身含 @ 不受影响（精确名先命中）。
    """
    needle = str(name_or_id).strip()
    index = load_firmware_index()
    if any(item.get("name") == needle for item in index):
        return validate_firmware(_current_entry(index, needle))
    exact = next((item for item in index if item.get("id") == needle), None)
    if exact is not None:
        return validate_firmware(exact)
    if "@" in needle:
        name, _, version = needle.rpartition("@")
        if name:
            matches = [
                item for item in index if item.get("name") == name and str(item.get("version") or "") == version
            ]
            if matches:
                # 老数据可能同名同版本号登记过多份内容（唯一约束上线前的试产期复用）：取登记最新的一份；
                # 新登记已不允许版本号复用，这里只为兼容历史清单
                newest = max(matches, key=lambda item: str(item.get("registered_at") or ""))
                return validate_firmware(newest)
    raise FlashError(f"固件未登记：{name_or_id}")


def activate_firmware(entry_id: str) -> dict[str, Any]:
    """把指定条目（按 ID）设为其固件名的当前版本并返回；ID 未登记抛 FlashError。"""
    with _INDEX_LOCK:
        index = load_firmware_index()
        entry = next((item for item in index if item.get("id") == entry_id), None)
        if entry is None:
            raise FlashError(f"固件未登记：{entry_id}")
        if not entry.get("active"):
            _mark_active(index, entry)
            save_firmware_index(index)
        return entry


def count_component_usage() -> dict[str, int]:
    """统计固件仓里各部件被多少个版本条目引用（部件管理的删除保护与引用数展示用）。"""
    usage: dict[str, int] = {}
    for item in load_firmware_index():
        component = str(item.get("component") or "").strip()
        if component:
            usage[component] = usage.get(component, 0) + 1
    return usage


def rename_component_entries(old: str, new: str) -> int:
    """把固件清单里所有登记为 old 部件的条目改成 new（部件改名时引用跟随），返回改动的条目数。"""
    with _INDEX_LOCK:
        index = load_firmware_index()
        changed = 0
        for item in index:
            if str(item.get("component") or "").strip() == old:
                item["component"] = new
                changed += 1
        if changed:
            save_firmware_index(index)
        return changed


def _match_delete_targets(index: list[dict[str, Any]], name_or_id: str) -> list[dict[str, Any]]:
    """把 名称 / ID / 名称@版本 解析成删除目标条目（裸名称 = 该固件名的全部版本）。"""
    needle = str(name_or_id).strip()
    exact = next((item for item in index if item.get("id") == needle), None)
    if exact is not None:
        return [exact]
    if "@" in needle:
        name, _, version = needle.rpartition("@")
        if name:
            matches = [
                item for item in index if item.get("name") == name and str(item.get("version") or "") == version
            ]
            if matches:
                return [max(matches, key=lambda item: str(item.get("registered_at") or ""))]
    return [item for item in index if item.get("name") == needle]


def resolve_firmware_targets(name_or_id: str) -> list[dict[str, Any]]:
    """删除前的引用检查用：与 delete_firmware 同一套目标解析规则，未登记抛 FlashError。"""
    with _INDEX_LOCK:
        return _match_delete_targets(load_firmware_index(), name_or_id)


def delete_firmware(name_or_id: str) -> list[dict[str, Any]]:
    """删除固件条目并清掉不再被引用的仓内文件，返回被删的条目列表；未登记抛 FlashError。

    按 ID 或 名称@版本 删单个版本；按裸文件名删该固件名的全部版本（Hub 下发删除就是这种）。
    删掉的是当前版本且还剩其他版本时，当前版本指针自动移到剩余登记最新的一版——接口层
    会把这一点提示给操作者。历史烧录记录（flash_records）保存的是名称/版本/校验和的
    快照，不受删除影响。
    """
    removed: list[dict[str, Any]] = []
    with _INDEX_LOCK:
        index = load_firmware_index()
        targets = _match_delete_targets(index, name_or_id)
        if not targets:
            raise FlashError(f"固件未登记：{name_or_id}")
        for entry in targets:
            index.remove(entry)
            removed.append(entry)
        names = {str(entry.get("name")) for entry in removed}
        for name in names:
            remaining = [item for item in index if item.get("name") == name]
            if remaining and not any(item.get("active") for item in remaining):
                newest = max(remaining, key=lambda item: str(item.get("registered_at") or ""))
                newest["active"] = True
        save_firmware_index(index)
    for entry in removed:
        _discard_firmware_file(index, entry)
    return removed


def _discard_firmware_file(index: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    """条目删干净后回收仓内文件：还有别的条目共用这份内容（blob 去重）就保留。"""
    stored_name = str(entry.get("stored_name") or "")
    if not stored_name or any(item.get("stored_name") == stored_name for item in index):
        return
    path = firmware_storage_path(entry)
    try:
        if path.is_file():
            path.unlink()
    except OSError as exc:
        raise FlashError(f"固件已从清单移除，但文件删除失败（可手动删）：{path}：{exc}") from exc


def default_flash_options() -> dict[str, Any]:
    """烧录默认选项：擦除、校验、复位开启；超时未指定时由烧录后端配置决定。"""
    return {"erase": True, "verify": True, "reset": True}


def validate_flash_request(request: dict[str, Any]) -> dict[str, Any]:
    """规范化烧录请求：固件必须已登记，选项与默认值合并；请求级 timeout_ms 必须为正数。"""
    if not isinstance(request, dict):
        raise FlashError("烧录请求必须是对象")
    firmware = request.get("firmware")
    if not isinstance(firmware, str) or not firmware.strip():
        raise FlashError("烧录请求缺少固件名称或 ID")
    raw_options = request.get("options")
    if raw_options is None:
        raw_options = {}
    if not isinstance(raw_options, dict):
        raise FlashError("烧录选项必须是对象")
    options = {**default_flash_options(), **raw_options}
    if "timeout_ms" in options:
        try:
            options["timeout_ms"] = int(options["timeout_ms"])
        except (TypeError, ValueError) as exc:
            raise FlashError("烧录超时必须是数字") from exc
        if options["timeout_ms"] <= 0:
            raise FlashError("烧录超时必须大于 0")
    for key in ("erase", "verify", "reset"):
        options[key] = bool(options.get(key))
    variables = request.get("variables")
    return {
        "firmware": firmware.strip(),
        "sn": str(request.get("sn") or ""),
        "target": str(request.get("target") or ""),
        "options": options,
        "variables": variables if isinstance(variables, dict) else {},
    }


def _positive_timeout_ms(value: Any) -> int:
    """把配置/请求里的超时值收成正整数毫秒；空值、0、非数字一律按“未配置”。"""
    if value is None or value == "" or isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def resolve_flash_timeout_ms(
    config: dict[str, Any] | None,
    options: dict[str, Any] | None,
    default_ms: int,
) -> tuple[int, str]:
    """烧录总超时的统一解析：请求级 options.timeout_ms > 通道/行配置 timeout_ms > 默认值。

    明确填写的值原样生效（不做静默钳制或改写——保存什么就用什么）；只有没填时
    才由各后端按固件大小/器件估算一个合适的默认值。返回 (毫秒, 来源)。
    """
    requested = _positive_timeout_ms((options or {}).get("timeout_ms"))
    if requested:
        return requested, "request"
    configured = _positive_timeout_ms((config or {}).get("timeout_ms"))
    if configured:
        return configured, "config"
    return max(1, int(default_ms)), "auto"


def build_flash_record(
    request: dict[str, Any],
    result: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成可追溯的烧录记录（哪个 SN 烧了什么固件、结果如何），供后续持久化。

    result 里没带固件身份（失败收尾路径）时，尽力按请求里的固件引用（名称 / ID /
    名称@版本）解析补齐；解析不出（固件被删、文件丢失）至少把引用本身记下来，
    失败记录也能按固件分组与追溯。
    """
    context = context or {}
    firmware = dict(result.get("firmware") or {})
    if not firmware.get("name"):
        reference = str(request.get("firmware") or "").strip()
        if reference:
            try:
                resolved = find_firmware(reference)
            except FlashError:
                firmware["name"] = reference
            else:
                firmware.setdefault("name", resolved.get("name", reference))
                firmware.setdefault("version", resolved.get("version", ""))
                firmware.setdefault("sha256", resolved.get("sha256", ""))
    return {
        "run_id": context.get("run_id", ""),
        "item": context.get("item", ""),
        "sn": request.get("sn", ""),
        "station": context.get("station", ""),
        "operator": context.get("operator", ""),
        "product_model": str(result.get("product_model") or context.get("product_model") or ""),
        "firmware": firmware,
        "backend": result.get("backend", ""),
        "ok": bool(result.get("ok")),
        "message": result.get("message", ""),
        "duration_ms": result.get("duration_ms", 0),
        "details": result.get("details", {}),
        "finished_at": result.get("finished_at", utc_now()),
    }


def next_auto_sn(db: Any) -> str:
    """未输入 SN 时按实际顺序生成编号：AUTO-000001、AUTO-000002……

    用一张只增不减的序号表（INSERT 取 lastrowid），并发提交也不会重号；编号顺序就是
    提交/写入的实际顺序，之后在 flash_records 里按 sn 能直接查。
    """
    sequence = db.insert("INSERT INTO flash_auto_numbers(created_at) VALUES (?)", (utc_now(),))
    return f"AUTO-{int(sequence):06d}"


def save_flash_log(text: str, label: str, backend: str = "") -> str:
    """把厂商工具的完整输出写到数据目录 logs/flash/，返回相对数据目录的路径。

    文件名带烧录方式（backend）：每种烧录方式各自一份日志，按文件名即可归组。
    flash_records 的 details_json 里存这个路径，烧录记录页按 SN 查到记录后可直接下载
    完整日志；数据库里仍保留 log_tail 摘要（页面列表/详情不必读大文件）。
    """
    directory = config_data_dir() / "logs" / "flash"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", Path(str(label)).stem)[:60] or "flash"
    prefix = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(backend))[:40] or "flash"
    name = f"{stamp}-{prefix}-{safe}-{new_id('log')}.log"
    (directory / name).write_text(str(text or ""), encoding="utf-8", errors="replace")
    return f"logs/flash/{name}"


def _insert_flash_record_on_connection(
    connection: Any,
    record: dict[str, Any],
    sn: str | None = None,
) -> int:
    """在给定写事务连接上插入 flash_records 并入队 Hub；sn 为空时不另开连接取号。"""
    firmware = record.get("firmware") or {}
    resolved_sn = str(record.get("sn") or sn or "").strip()
    if not resolved_sn:
        raise FlashError("烧录记录缺少 SN")
    cursor = connection.execute(
        "INSERT INTO flash_records(run_id, item_path, sn, station, operator, product_model, firmware_name, "
        "firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            record.get("run_id") or None,
            record.get("item", ""),
            resolved_sn,
            record.get("station", ""),
            record.get("operator", ""),
            str(record.get("product_model") or ""),
            firmware.get("name", ""),
            firmware.get("version", ""),
            firmware.get("sha256", ""),
            record.get("backend", ""),
            int(record.get("ok", False)),
            record.get("message", ""),
            int(record.get("duration_ms", 0)),
            json_dumps(record.get("details") or {}),
            record.get("finished_at") or utc_now(),
        ),
    )
    try:
        from .hubsync import ingest as hub_ingest

        hub_ingest.enqueue_flash(connection, {**record, "sn": resolved_sn}, int(cursor.lastrowid))
    except Exception:  # noqa: BLE001 - 同步入队失败不能影响烧录记录落库
        pass
    return int(cursor.lastrowid)


def insert_flash_record(db: Any, record: dict[str, Any]) -> None:
    """把 build_flash_record() 的结果写入 flash_records 表（流程烧录与烧录台共用）。

    run_id 为空（烧录台手动任务不关联测试运行）时存 NULL：该列带外键，空字符串会违约。
    """
    sn = str(record.get("sn") or "").strip() or next_auto_sn(db)
    with db.transaction() as connection:
        _insert_flash_record_on_connection(connection, record, sn=sn)


def _record_log_paths(details_json: str) -> list[Path]:
    """从记录的 details_json 里取日志文件路径；只认数据目录 logs/ 下的文件。

    details_json 是历史数据，不能当成任意路径删文件——校验规则与日志下载接口
    （app.py 的 download_flash_log）一致：resolve 后必须还在数据目录的 logs/ 里。
    """
    try:
        details = json.loads(details_json or "{}")
    except (TypeError, ValueError):
        return []
    relative = str(details.get("log_file") or "").strip()
    if not relative:
        return []
    data_root = config_data_dir().resolve()
    logs_root = (data_root / "logs").resolve()
    path = (data_root / relative).resolve()
    if path == logs_root or not path.is_relative_to(logs_root):
        return []
    return [path]


def _unlink_record_logs(paths: list[Path]) -> None:
    """删掉记录引用的日志文件（best-effort：文件没了或被占用都不影响记录删除）。"""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def delete_flash_record(db: Any, record_id: int) -> dict[str, Any]:
    """删除一条烧录记录（烧录台追溯页的单条删除），返回被删的行。

    只删终端本地：已同步到主服务端（Hub）的副本保留，与烧录台历史删除同一口径。
    记录引用的工具日志文件一并清理（只认数据目录 logs/ 下的文件）。
    """
    with db.transaction() as connection:
        row = connection.execute("SELECT * FROM flash_records WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            raise FlashError(f"烧录记录 #{record_id} 不存在")
        connection.execute("DELETE FROM flash_records WHERE id = ?", (record_id,))
    _unlink_record_logs(_record_log_paths(row["details_json"]))
    return dict(row)


def purge_flash_records(db: Any, conditions: list[str], params: list[Any]) -> int:
    """按筛选条件批量删除烧录记录（烧录台追溯页的「清空筛选结果」），返回删除数。

    conditions/params 由 app 层的 _flash_record_filters() 拼出（与列表/导出同一套筛选）；
    conditions 为空表示不限条件、删除全部。日志文件清理规则同 delete_flash_record。
    """
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with db.transaction() as connection:
        rows = connection.execute(f"SELECT details_json FROM flash_records {where}", tuple(params)).fetchall()
        count = connection.execute(f"DELETE FROM flash_records {where}", tuple(params)).rowcount
    _unlink_record_logs([path for row in rows for path in _record_log_paths(row["details_json"])])
    return int(count)


class BaseFlasher:
    """烧录后端统一接口。config 为该后端的连接参数，结构与协议配置一致为普通 dict。"""

    name = "base"
    #: 运行时串口写进 config 用的字段名（通道配置不保存串口）；非串口后端为 None
    serial_port_key: str | None = None

    def __init__(self, config: dict[str, Any] | None = None):
        """保存后端配置；connected 标记烧录器连接状态。"""
        self.config = config or {}
        self.connected = False

    def probe(self) -> dict[str, Any]:
        """检查驱动与烧录器是否可用，返回 {"ok": bool, "message": str}。"""
        raise NotImplementedError

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """执行烧录并返回结果字典；子类必须实现。"""
        raise NotImplementedError

    def resource_keys(self) -> list[str]:
        """烧录时要独占的通讯资源标识（``serial:COM7`` 等），经 comm_resources 与
        生产测试/手动控制/老化通道互斥；不占共享资源的后端返回空列表。"""
        return []

    def close(self) -> None:
        """复位连接标记；持有真实句柄的子类覆盖时先释放资源。"""
        self.connected = False

    @staticmethod
    def _tick(on_progress: ProgressCallback | None, percent: int, message: str) -> None:
        """上报一次进度（百分比 + 阶段消息）；无回调时跳过。"""
        if on_progress:
            on_progress(percent, message)


class SimulatorFlasher(BaseFlasher):
    """仿真烧录器：不访问硬件，分阶段模拟烧录过程，可用 fail_at_stage 注入失败。"""

    name = "simulator"

    def probe(self) -> dict[str, Any]:
        """仿真后端始终可用。"""
        return {"ok": True, "message": "仿真烧录器就绪"}

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """按选项组合出阶段序列逐段模拟；fail_at_stage 命中的阶段抛错，用于演示失败路径。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        stages = ["连接烧录器"]
        if options["erase"]:
            stages.append("擦除 Flash")
        stages.append("写入固件")
        if options["verify"]:
            stages.append("校验")
        if options["reset"]:
            stages.append("复位运行")
        fail_at = str(self.config.get("fail_at_stage", ""))
        delay = float(self.config.get("step_delay_ms", 50)) / 1000
        started = time.monotonic()
        done: list[str] = []
        for index, stage in enumerate(stages):
            self._tick(on_progress, int((index + 1) / len(stages) * 100), stage)
            if delay > 0:
                time.sleep(delay)
            if fail_at == stage:
                raise FlashError(f"仿真烧录在阶段“{stage}”失败")
            done.append(stage)
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": f"仿真烧录完成：{firmware['name']} v{firmware['version']}",
            "details": {"stages": done},
            "finished_at": utc_now(),
        }


def jlink_interface(pylink: Any, name: Any) -> Any:
    """把接口名（SWD/JTAG/ICSP/FINE...，不区分大小写）解析为 pylink 的接口枚举值。

    pylink-square 的 JLinkInterfaces 是普通类而非 Enum，只能用属性访问；未知名称抛 ValueError。
    """
    try:
        interface = getattr(pylink.enums.JLinkInterfaces, str(name).upper())
    except AttributeError as exc:
        raise ValueError(f"不支持的 J-Link 接口：{name}") from exc
    if isinstance(interface, int):
        return interface
    raise ValueError(f"不支持的 J-Link 接口：{name}")


class JLinkFlasher(BaseFlasher):
    """J-Link 烧录：连接、擦除、下载、复位的骨架。

    Flash 下载使用 SEGGER J-Link 自带设备算法；量产前需按芯片确认
    安全解锁、量产校验和复位时序，详见 docs/FIRMWARE_FLASH.md。
    """

    name = "jlink"

    def resource_keys(self) -> list[str]:
        """同一台 J-Link 同一时刻只能被一方使用（与通讯层的 jlink 资源标识一致）。"""
        return ["jlink:local"]

    def probe(self) -> dict[str, Any]:
        """检查 pylink-square 是否已安装。"""
        module = DRIVER_MODULES[self.name]
        if module and importlib.util.find_spec(module) is None:
            return {"ok": False, "message": "缺少 pylink-square，请执行 uv sync --extra hardware"}
        return {"ok": True, "message": "pylink-square 可用"}

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """J-Link 烧录主流程：连接 → 擦除 → 下载 → 校验 → 复位；设备句柄在 finally 中关闭。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        options = request["options"]
        started = time.monotonic()
        timeout_ms, timeout_source = resolve_flash_timeout_ms(self.config, options, 120000)
        deadline = started + timeout_ms / 1000

        def check_deadline(stage: str) -> None:
            if time.monotonic() > deadline:
                raise FlashError(f"J-Link 烧录超时（{timeout_ms} ms）：卡在“{stage}”")

        try:
            import pylink
        except ImportError as exc:
            raise FlashError("缺少 pylink-square，请执行 uv sync --extra hardware") from exc
        device = None
        details: dict[str, Any] = {"chip": self.config.get("chip_name", "Cortex-M4"), "verified": False,
                                   "timeout_ms": timeout_ms, "timeout_source": timeout_source}
        try:
            check_deadline("连接")
            device = pylink.JLink()
            device.open(self.config.get("dll_path") or None)
            device.set_tif(jlink_interface(pylink, self.config.get("interface", "SWD")))
            device.connect(details["chip"], speed=int(self.config.get("speed_khz", 4000)))
            self.connected = True
            self._tick(on_progress, 5, "J-Link 已连接")
            # TODO: 安全解锁（RDP/TrustZone 回退等）按芯片封装。
            if options["erase"]:
                check_deadline("擦除 Flash")
                self._tick(on_progress, 15, "擦除 Flash")
                device.erase_chip()
            base_address = int(str(self.config.get("base_address", "0x0")), 0)
            check_deadline("下载固件")
            self._tick(on_progress, 30, f"下载固件 {firmware['name']}")
            device.flash_file(firmware["path"], base_address)
            message = f"J-Link 烧录完成：{firmware['name']} v{firmware['version']}"
            if options["verify"]:
                check_deadline("校验 Flash")
                self._tick(on_progress, 85, "校验 Flash")
                # TODO: 量产校验按芯片封装（CRC 或回读比对），当前明确标记为未校验。
                details["verify_note"] = "校验尚未按芯片封装，已跳过"
                message += "（未校验：verify 尚未按芯片封装实现）"
            if options["reset"]:
                check_deadline("复位运行")
                self._tick(on_progress, 95, "复位运行")
                device.reset()
            check_deadline("收尾")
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
            raise FlashError(f"J-Link 烧录失败：{detail}") from exc
        finally:
            if device is not None:
                device.close()
            self.connected = False


class ExternalToolFlasher(BaseFlasher):
    """外部命令行工具烧录：通过命令模板调用 STM32_Programmer_CLI、openocd 等。

    config 字段：command（命令模板，支持 ${firmware}、${sn}、${target} 及变量）、
    timeout_ms（默认 120000）、success_text（返回码为 0 且输出包含该文本才成功，空则只看返回码）。
    """

    name = "external_tool"

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._process: subprocess.Popen[str] | None = None
        self._process_lock = threading.Lock()

    @staticmethod
    def _stop_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        with contextlib.suppress(Exception):
            process.terminate()
        try:
            process.wait(timeout=3.0)
        except Exception:
            with contextlib.suppress(Exception):
                process.kill()

    def close(self) -> None:
        with self._process_lock:
            process = self._process
        if process is not None:
            self._stop_process(process)
        super().close()

    def resource_keys(self) -> list[str]:
        from .comm_resources import serial_resource_key

        port = self.config.get("serialport") or self.config.get("port")
        key = serial_resource_key(port) if port else None
        return [key] if key else []

    def probe(self) -> dict[str, Any]:
        """检查是否已配置烧录命令模板。"""
        if not str(self.config.get("command", "")).strip():
            return {"ok": False, "message": "未配置烧录命令模板"}
        return {"ok": True, "message": "已配置外部烧录命令"}

    def flash(self, request: dict[str, Any], on_progress: ProgressCallback | None = None) -> dict[str, Any]:
        """渲染命令模板并执行外部工具：返回码为 0 且输出含 success_text（若配置）才算成功。"""
        request = validate_flash_request(request)
        firmware = find_firmware(request["firmware"])
        command_template = str(self.config.get("command", ""))
        if not command_template.strip():
            raise FlashError("未配置烧录命令模板")
        context = {
            "firmware": firmware["path"],
            "sn": request["sn"],
            "target": request["target"],
            **request["variables"],
        }
        command = render_template(command_template, context)
        # 请求级 timeout_ms（流程动作里填写）优先，其次才是烧录后端配置
        timeout_ms, timeout_source = resolve_flash_timeout_ms(self.config, request["options"], 120000)
        self._tick(on_progress, 10, "启动外部烧录工具")
        started = time.monotonic()
        process: subprocess.Popen[str] | None = None
        try:
            process = subprocess.Popen(
                _split_command(command),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            with self._process_lock:
                self._process = process
            try:
                stdout, stderr = process.communicate(timeout=timeout_ms / 1000)
            except subprocess.TimeoutExpired as exc:
                self._stop_process(process)
                process.communicate()
                raise FlashError(f"外部烧录工具超时（{timeout_ms} ms）") from exc
        except FlashError:
            raise
        except OSError as exc:
            raise FlashError(f"外部烧录工具启动失败：{exc}") from exc
        finally:
            with self._process_lock:
                if self._process is process:
                    self._process = None
        output = (stdout or "") + (stderr or "")
        returncode = process.returncode
        success_text = str(self.config.get("success_text", ""))
        log_file = save_flash_log(output, firmware["name"], self.name) if output.strip() else ""
        if returncode != 0 or (success_text and success_text not in output):
            # 消息只放一行（历史表格不被厂商工具的整段输出撑爆），完整尾部进 details
            last_line = ""
            for raw in reversed(output.splitlines()):
                if raw.strip():
                    last_line = raw.strip()[:160]
                    break
            message = f"外部烧录工具失败（返回码 {returncode}）"
            if last_line:
                message += f"：{last_line}"
            failure_details = {"returncode": returncode,
                               "timeout_ms": timeout_ms, "timeout_source": timeout_source,
                               "output_tail": output.strip()[-2000:]}
            if log_file:
                failure_details["log_file"] = log_file
            raise FlashError(message, details=failure_details)
        return {
            "ok": True,
            "backend": self.name,
            "firmware": firmware,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": "外部烧录工具执行成功",
            "details": {"returncode": returncode, "timeout_ms": timeout_ms,
                        "timeout_source": timeout_source, "output_tail": output.strip()[-500:],
                        **({"log_file": log_file} if log_file else {})},
            "finished_at": utc_now(),
        }


def _split_command(command: str) -> list[str]:
    # Windows 路径含反斜杠，POSIX 拆分规则会把反斜杠当转义符，因此按非 POSIX 规则拆分后去掉引号。
    """拆分命令行：Windows 按非 POSIX 规则（保留路径反斜杠）再去引号，其余平台按 POSIX 规则。"""
    if os.name == "nt":
        return [part.strip('"') for part in shlex.split(command, posix=False)]
    return shlex.split(command)


# 烧录后端注册表。simulator/jlink/external_tool 的实现就在本文件；esptool /
# pyOCD / 峰岹 ForgeWriter / Flash Magic 在 flashers 子包里，这里只登记
# （模块路径, 类名）按需导入——直接在文件底部 from .flashers.x import 会形成
# 循环导入（先导入子包模块时：子包 → flasher → 子包还没执行完，类还不存在）。
LAZY_FLASHERS: dict[str, tuple[str, str]] = {
    "esptool": ("testsystem.flashers.esp", "EsptoolFlasher"),
    "pyocd": ("testsystem.flashers.pyocd", "PyOCDFlasher"),
    "forge_writer": ("testsystem.flashers.forge_writer", "ForgeWriterFlasher"),
    "flashmagic": ("testsystem.flashers.flashmagic", "FlashMagicFlasher"),
    "cc2530": ("testsystem.flashers.cc2530", "CC2530Flasher"),
}

FLASHER_CLASSES: dict[str, type[BaseFlasher]] = {
    "simulator": SimulatorFlasher,
    "jlink": JLinkFlasher,
    "external_tool": ExternalToolFlasher,
}

#: 全部后端名（目录顺序即前端下拉顺序）
FLASHER_NAME_ORDER = ("simulator", "esptool", "pyocd", "forge_writer", "flashmagic", "cc2530", "jlink", "external_tool")

# 后端 → 依赖的驱动模块（None 表示无外部依赖），用于目录中的“驱动可用”标记
DRIVER_MODULES = {
    "simulator": None,
    "esptool": "esptool",
    "pyocd": "pyocd",
    "forge_writer": None,
    "flashmagic": None,
    "cc2530": None,
    "jlink": "pylink",
    "external_tool": None,
}


def has_flasher(name: str) -> bool:
    """名字是否是已注册的烧录后端（含 flashers 子包里按需导入的那批）。"""
    return name in FLASHER_CLASSES or name in LAZY_FLASHERS


def _flasher_class(name: str) -> type[BaseFlasher]:
    """取后端实现类：子包后端首次取用时导入对应模块并缓存。"""
    if name not in FLASHER_CLASSES:
        module_name, class_name = LAZY_FLASHERS[name]
        module = importlib.import_module(module_name)
        FLASHER_CLASSES[name] = getattr(module, class_name)
    return FLASHER_CLASSES[name]


def create_flasher(name: str, config: dict[str, Any] | None = None) -> BaseFlasher:
    """按名称实例化烧录后端；未知名称抛 FlashError。"""
    if not has_flasher(name):
        raise FlashError(f"不支持的烧录后端：{name}")
    return _flasher_class(name)(config)


def serial_port_key(backend: str) -> str | None:
    """该后端的串口参数字段名；不是串口后端（或未知后端）返回 None。"""
    if not has_flasher(backend):
        return None
    return getattr(_flasher_class(backend), "serial_port_key", None)


def with_serial_port(
    backend: str, config: dict[str, Any] | None, serial_port: Any
) -> dict[str, Any]:
    """把运行时选定的串口合并进通道配置（通道本身不保存串口）。

    串口类后端用各自的字段名（Flash Magic: ``serialport``、esptool: ``port``）；
    SWD/仿真等非串口后端忽略。返回新 dict，不修改调用方传入的配置。
    """
    merged = dict(config or {})
    port = str(serial_port or "").strip()
    if not port:
        return merged
    key = serial_port_key(backend)
    if key:
        merged[key] = port
    return merged


# ---------- 烧录通道（profiles） ----------
#
# 一条通道 = 名字 + 后端 + 该后端的连接参数（串口/探针/器件名/基地址……）。
# settings 表 ``flasher_profiles`` 键存 {"default": 名, "profiles": [...]}；
# 测试流程的 flash 动作用 ``flasher`` 字段按名字选通道，烧录台多工位并行时
# 每个工位一条通道。旧部署只有一个全局 ``flasher`` 键：数据库初始化时迁移成
# 名为 default 的通道，executor 找不到 profiles 时也回退到旧键，行为不变。

DEFAULT_FLASHER_PROFILES = {
    "default": "default",
    "profiles": [{"name": "default", "backend": "simulator", "config": {"step_delay_ms": 50}}],
}


def normalize_flasher_profiles(value: Any) -> dict[str, Any]:
    """校验并规范化通道配置；不合法抛 FlashError（API 层转 422）。

    校验：default 名字必须存在；每个通道名字非空且唯一、backend 在注册表里、
    config 是字典。返回 {"default": 名, "profiles": [{"name","backend","config"}]}。
    """
    if not isinstance(value, dict):
        raise FlashError("烧录通道配置必须是对象")
    profiles = value.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise FlashError("烧录通道配置里至少要有一条通道（profiles 不能为空）")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, entry in enumerate(profiles):
        if not isinstance(entry, dict):
            raise FlashError(f"第 {position + 1} 条通道必须是对象")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise FlashError(f"第 {position + 1} 条通道缺少名字")
        if len(name) > 40:
            raise FlashError(f"通道名字过长（{len(name)} > 40）：{name}")
        if name in seen:
            raise FlashError(f"通道名字重复：{name}")
        backend = str(entry.get("backend") or "").strip()
        if not has_flasher(backend):
            raise FlashError(f"通道 {name} 的后端不支持：{backend or '（空）'}")
        config = entry.get("config")
        if not isinstance(config, dict):
            raise FlashError(f"通道 {name} 的参数必须是对象")
        seen.add(name)
        normalized.append({"name": name, "backend": backend, "config": config})
    default = str(value.get("default") or "").strip()
    if default not in seen:
        raise FlashError(f"默认通道 {default or '（空）'} 不在通道列表里")
    return {"default": default, "profiles": normalized}


def resolve_flasher_profile(profiles: Any, name: str = "") -> tuple[str, dict[str, Any], str]:
    """按名字找通道，返回 (backend, config, 通道名)；name 为空用默认通道。

    profiles 为 None/空（旧库尚未迁移）时抛 FlashError——executor 调用前会先
    回退到旧 ``flasher`` 键，这里只处理 profiles 里找不到名字的情况。
    """
    normalized = normalize_flasher_profiles(profiles)
    wanted = name.strip()
    profile_name = wanted or normalized["default"]
    for entry in normalized["profiles"]:
        if entry["name"] == profile_name:
            return entry["backend"], entry["config"], entry["name"]
    available = "、".join(entry["name"] for entry in normalized["profiles"])
    raise FlashError(
        f"烧录通道 {profile_name or '（空）'} 不存在（可用通道：{available}）；"
        "检查流程里 flash 动作的 flasher 字段，或在固件烧录页新增通道"
    )


def flasher_catalog() -> list[dict[str, Any]]:
    """烧录后端目录（固件烧录页下拉用）：描述取类 docstring 首行，并标记驱动可用性。

    单个后端模块加载失败（打包漏收、依赖损坏）时降级为"不可用"条目，
    不让一个后端把整个目录接口打成 500。
    """
    catalog = []
    for name in FLASHER_NAME_ORDER:
        module = DRIVER_MODULES[name]
        try:
            description = (_flasher_class(name).__doc__ or "").strip()
            description = description.splitlines()[0] if description else ""
            available = module is None or importlib.util.find_spec(module) is not None
        except Exception as exc:
            description = f"后端模块加载失败：{exc}"
            available = False
        catalog.append({
            "name": name,
            "description": description,
            "driver_available": available,
        })
    return catalog
