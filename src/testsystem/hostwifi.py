"""电脑侧 WiFi 扫描与连热点（Windows Native WiFi API：wlanapi.dll，ctypes 调用，无第三方依赖）。

机器自己的 ``wlan -e`` 扫不到机器自己的热点——A1S 固件只输出 ``esp_wifi_scan_get_ap_records``
的结果，ESP32 的 STA 收不到自己 SoftAP 的 beacon（2026-12-22 真机实测）——所以要断言机器热点的
信号强度只能由电脑的无线网卡来扫。流程里的 ``host_wifi_ap_info`` 操作用它：触发一次扫描 → 轮询
BSS 列表 → 按名称找热点（同名多条取信号最强的）或超时。Windows 只在扫描后才填 BSS 列表
（不触发扫描时缓存里往往只有当前连接的那一个），所以不能只读一次列表就下结论。

``host_wifi_connect`` 操作（2026-12-27 新增）用 :func:`connect_hotspot` 自动化「电脑连机器热点」：
生成并写入 WLAN 配置文件（开放网络或 WPA2-PSK）→ ``netsh wlan connect`` → 用 WlanQueryInterface
查当前连接、``ipconfig`` 查本机 IPv4，直到连上目标热点且拿到 192.168.4.x 地址。

记录布局不照抄 MSDN：``WLAN_INTERFACE_INFO`` 实测 GUID 在前、描述在后（文档写反了），这里两种
顺序都试、以系统认哪个 GUID 为准；``WLAN_BSS_ENTRY`` 在 Win11（26300）上是 360 字节的紧凑记录，
IE 数据块放在记录数组之后（记录末尾两个字段是数据块偏移与长度），旧系统是「记录头 + 内联 IE」的
变长记录，字段顺序也不同。两种布局都按数据自检（步长整除、IE 边界、结尾对齐、速率集长度、信号
范围），对不上就明确报错，不拿猜出来的数当信号强度。
"""
from __future__ import annotations

import ctypes
import locale
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Any, Iterator
from xml.sax.saxutils import escape as _xml_sax_escape

# 不 import ctypes.wintypes：它在非 Windows 平台上不一定可用（CI 的 Linux 任务也要能 import 本模块），
# Windows 的 DWORD/WORD/LONG/BOOL 都是定长整数，这里直接用 c_uint32/c_uint16/c_int32。

#: SSID 最长字节数（DOT11_SSID_MAX_LENGTH）
_SSID_MAX = 32
#: WLAN_RATE_SET 里速率个数上限（DOT11_RATE_SET_MAX_LENGTH）
_RATE_SET_MAX = 63
#: 记录头至少这么大：两种布局的记录头都是 356 字节以上
_HEAD_MIN = 320
#: SSID 长度 / SSID / BSSID / PhyType 在记录里的偏移（两种布局相同）
_POS_SSID_LEN = 0
_POS_SSID = 4
_POS_BSSID = 40
_POS_PHY_TYPE = 52
# 紧凑记录（Win11）：记录 352/356 处是 IE 数据块相对记录数组起点的偏移、长度
_COMPACT_IE_OFFSET_POS = 352
_COMPACT_IE_SIZE_POS = 356
# 内联布局（旧系统）：wlanSignalQuality @0x160、ulIeSize @0x164、ucIe @0x168，下一条记录紧跟 IE 数据
_INLINE_IE_SIZE_POS = 0x164
_INLINE_IE_DATA_POS = 0x168
#: 接口列表每条记录：GUID(16) + 描述 WCHAR[256](512) + 状态(4)，共 532 字节
_INTERFACE_STRIDE = 532

#: 记录头的两种字段排布（字节偏移）。compact：Win11 实测（lRssi/uLinkQuality 在速率集之前）；
#: classic：SDK 头文件顺序（速率集在 lRssi 之前）。
_HEAD_LAYOUTS: dict[str, dict[str, int]] = {
    "compact": {"rssi": 56, "quality": 60, "capability": 64, "freq": 92, "rate_len": 96},
    "classic": {"rate_len": 56, "rssi": 0xB8, "quality": 0xBC, "capability": 0xD8, "freq": 0xDC},
}

#: wlanapi 常见错误码 → 人话；其余直接带错误码
_ERROR_HINTS = {
    5: "权限不足（WLAN AutoConfig 拒绝了请求）",
    1062: "WLAN AutoConfig 服务未运行（services.msc 里看 WlanSvc）",
    1168: "没有可用的无线网卡接口（电脑没有 WiFi 网卡，或网卡被禁用/处于飞行模式）",
}

#: 信息元素类型号：RSN（WPA2/WPA3）与厂商私有（WPA 用 OUI 00:50:F2:01:01:01）；
#: DS Parameter Set / HT Operation 里带主信道号
_IE_RSN = 48
_IE_VENDOR = 221
_IE_DS_PARAM = 3
_IE_HT_OPERATION = 61
_WPA_OUI = bytes.fromhex("0050F2010101")
#: WlanQueryInterface 的 opcode：当前连接（WLAN_CONNECTION_ATTRIBUTES）
_WLAN_OPCODE_CURRENT_CONNECTION = 7
#: 机器 SoftAP 网段（固件 SoftAP 固定 192.168.4.1，电脑连上后 DHCP 分 192.168.4.x）
_MACHINE_AP_IP_PREFIX = "192.168.4."
#: ipconfig 输出里带 IPv4 地址的行（中英文 Windows 的地址行都含 IPv4 字样）
_IPV4_LINE_RE = re.compile(r"IPv4[^:：]*[:：]\s*(\d{1,3}(?:\.\d{1,3}){3})")


def _xml_escape(text: str) -> str:
    """XML 元素文本转义（SSID / 密码 / 配置文件名里可能有 & < > 引号）。"""
    return _xml_sax_escape(text, {'"': "&quot;", "'": "&apos;"})


class HostWifiError(Exception):
    """电脑侧 WiFi 扫描做不了（非 Windows、没有无线网卡、系统拒绝、返回数据布局认不出）。"""


@dataclass
class HostAp:
    """电脑侧扫到的一个热点（一条 BSS）。"""

    ssid: str
    bssid: str
    #: 信号强度 dBm；网卡没给时按信号百分比折算（rssi_estimated=True）
    rssi: int
    rssi_estimated: bool
    #: 信号质量百分比 0~100
    signal_pct: int
    channel: int | None
    band: str
    #: 加密方式："RSN"（WPA2/WPA3）/"WPA"/"OPEN"；读不到信息元素为 None
    auth: str | None
    phy_type: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _i32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<i", data, offset)[0]


def _compact_offsets(data: bytes, total: int, count: int, stride: int) -> list[int] | None:
    """按给定步长走一遍紧凑布局的记录，全部自检通过才返回各记录起点。"""
    array_end = 8 + count * stride
    first_blob: int | None = None
    offsets: list[int] = []
    for index in range(count):
        record = 8 + index * stride
        blob_start = record + _u32(data, record + _COMPACT_IE_OFFSET_POS)
        blob_end = blob_start + _u32(data, record + _COMPACT_IE_SIZE_POS)
        if _u32(data, record) > _SSID_MAX or blob_start < array_end or blob_end > total:
            return None
        offsets.append(record)
        first_blob = blob_start if first_blob is None else min(first_blob, blob_start)
    # 排在最前面的信息元素紧跟在记录数组后面：步长猜大了/猜小了这里都对不上
    return offsets if first_blob == array_end else None


def _walk_compact(data: bytes, total: int, count: int) -> list[int] | None:
    """紧凑布局：记录等长，信息元素放在记录数组之后。

    记录 352/356 处是信息元素相对**本条记录起点**的偏移与长度（Win11 实测，步长 360）。每条记录
    的信息元素都在整个数组之后，所以第一条记录的偏移 ÷ 记录数是步长上限；从上限往下逐个步长
    自检，第一个全部通过的就是真实步长——不把 360 写死，系统改了记录头长度也认得。
    """
    if 8 + _COMPACT_IE_SIZE_POS + 4 > total:
        return None
    limit = min(_u32(data, 8 + _COMPACT_IE_OFFSET_POS) // count, (total - 8) // count)
    for stride in range(limit, _HEAD_MIN - 1, -1):
        offsets = _compact_offsets(data, total, count, stride)
        if offsets is not None:
            return offsets
    return None


def _walk_inline(data: bytes, total: int, count: int) -> list[int] | None:
    """内联布局：步长 = 记录头 + ulIeSize（IE 数据可能补齐到 4/8 字节），走完必须正好到结尾。"""
    for pad in (1, 4, 8):
        offsets: list[int] = []
        offset = 8
        for _ in range(count):
            if offset + _INLINE_IE_DATA_POS > total or _u32(data, offset) > _SSID_MAX:
                break
            offsets.append(offset)
            step = _INLINE_IE_DATA_POS + _u32(data, offset + _INLINE_IE_SIZE_POS)
            offset += (step + pad - 1) // pad * pad
        if len(offsets) == count and offset == total:
            return offsets
    return None


def _ie_blob(data: bytes, record: int, layout: str) -> bytes | None:
    """取这条记录携带的信息元素（信标/探测应答里的可选字段：RSN、WPA、信道等）。"""
    if layout == "compact":
        start = record + _u32(data, record + _COMPACT_IE_OFFSET_POS)
        size = _u32(data, record + _COMPACT_IE_SIZE_POS)
    else:
        start = record + _INLINE_IE_DATA_POS
        size = _u32(data, record + _INLINE_IE_SIZE_POS)
    end = start + size
    if start < 0 or end > len(data) or end < start:
        return None
    return data[start:end]


def _iter_ie(ie: bytes) -> Iterator[tuple[int, bytes]]:
    """按「类型 1 字节 + 长度 1 字节 + 内容」逐个走出信息元素；数据坏了就在坏处停。"""
    position = 0
    while position + 2 <= len(ie):
        length = ie[position + 1]
        end = position + 2 + length
        if end > len(ie):
            return
        yield ie[position], ie[position + 2:end]
        position = end


def _auth_from_ie(ie: bytes | None) -> str | None:
    """按信息元素判断加密方式：有 RSN 是 WPA2/WPA3，有微软 WPA OUI 是 WPA，都没有是开放网络。"""
    if ie is None:
        return None
    for element_id, body in _iter_ie(ie):
        if element_id == _IE_RSN:
            return "RSN"
        if element_id == _IE_VENDOR and body[:len(_WPA_OUI)] == _WPA_OUI:
            return "WPA"
    return "OPEN"


def _channel_from_ie(ie: bytes | None, freq_khz: int) -> tuple[int | None, str]:
    """(信道号, 频段)：信道号优先取信标里的主信道字段，频段按中心频率定；都取不到互相兜底。"""
    channel: int | None = None
    for element_id, body in _iter_ie(ie or b""):
        # DS Parameter Set 的第 1 字节、HT Operation 的第 1 字节都是主信道号
        if element_id in (_IE_DS_PARAM, _IE_HT_OPERATION) and body:
            channel = body[0]
    freq_channel, band = _frequency_to_channel(freq_khz)
    # 网卡报的中心频率有几千赫兹的偏差，按频率折算信道会差一格：信标里的主信道才是准的
    if channel is not None and 1 <= channel <= 233:
        return channel, band or ("2.4G" if channel <= 14 else "5G")
    return freq_channel, band


def _frequency_to_channel(freq_khz: int) -> tuple[int | None, str]:
    """中心频率（kHz）→ (信道号, 频段)。认不出返回 (None, "")。"""
    mhz = freq_khz / 1000
    if 2400 <= mhz < 2500:
        return (14 if mhz >= 2480 else max(1, round((mhz - 2407) / 5))), "2.4G"
    if 4900 <= mhz < 5925:
        return max(1, round((mhz - 5000) / 5)), "5G"
    if 5925 <= mhz < 7125:
        return max(1, round((mhz - 5950) / 5)), "6G"
    return None, ""


def _decode_record(data: bytes, record: int, head: str, stride: str) -> dict[str, Any] | None:
    """解一条记录：字段偏移按记录头布局 ``head``，信息元素按步长布局 ``stride``（两者独立判定）。

    速率集长度或信号范围不合理返回 None（说明记录头布局不对）。
    """
    fields = _HEAD_LAYOUTS[head]
    ssid_len = _u32(data, record + _POS_SSID_LEN)
    rate_len = _u16(data, record + fields["rate_len"])
    rssi = _i32(data, record + fields["rssi"])
    quality = _u32(data, record + fields["quality"])
    if not 1 <= rate_len <= _RATE_SET_MAX or rssi > 0 or rssi < -128 or quality > 100:
        return None
    ie = _ie_blob(data, record, stride)
    channel, band = _channel_from_ie(ie, _u32(data, record + fields["freq"]))
    estimated = rssi == 0
    return {
        "ssid": data[record + _POS_SSID:record + _POS_SSID + ssid_len].decode("utf-8", "replace"),
        "bssid": ":".join(f"{byte:02x}" for byte in data[record + _POS_BSSID:record + _POS_BSSID + 6]),
        # 网卡没给 RSSI（0）时按 Windows 信号质量的定义折算：质量 % = 2 × (dBm + 100)
        "rssi": max(-100, min(0, round(quality / 2) - 100)) if estimated else rssi,
        "rssi_estimated": estimated,
        "signal_pct": quality,
        "channel": channel,
        "band": band,
        "auth": _auth_from_ie(ie),
        "phy_type": _u32(data, record + _POS_PHY_TYPE),
    }


def parse_bss_list(data: bytes) -> list[HostAp]:
    """解析 WlanGetNetworkBssList 返回的 WLAN_BSS_LIST 字节块（8 字节头 + 记录）。

    先定记录步长（紧凑 / 内联两种布局各自自检），再按能解通的记录数多的那种记录头布局取字段；
    多数记录都解不通说明系统返回的布局没见过——明确报错，不拿猜出来的数据当信号强度。
    """
    if len(data) < 8:
        raise HostWifiError("Windows 返回的 WiFi 扫描列表数据不完整")
    total = _u32(data, 0)
    count = _u32(data, 4)
    if total > len(data):
        raise HostWifiError(f"Windows 返回的 WiFi 扫描列表不完整（应有 {total} 字节，只拿到 {len(data)}）")
    if count == 0:
        return []
    offsets = _walk_compact(data, total, count)
    stride = "compact"
    if offsets is None:
        offsets = _walk_inline(data, total, count)
        stride = "inline"
    if offsets is None:
        raise HostWifiError(
            f"认不出 Windows 返回的 WiFi 扫描记录布局（{count} 条、{total} 字节）——"
            "请把系统版本反馈给维护人员"
        )
    decoded: dict[str, list[dict[str, Any] | None]] = {
        head: [_decode_record(data, record, head, stride) for record in offsets]
        for head in _HEAD_LAYOUTS
    }
    best = max(decoded, key=lambda head: sum(item is not None for item in decoded[head]))
    rows = [item for item in decoded[best] if item is not None]
    if len(rows) * 4 < count * 3:
        raise HostWifiError(
            f"Windows 返回的 WiFi 扫描记录布局没见过（{count} 条里只有 {len(rows)} 条能解析）——"
            "请把系统版本反馈给维护人员"
        )
    return [HostAp(**row) for row in rows]


def _interface_records(data: bytes, count: int) -> list[tuple[bytes, bytes, int, int]]:
    """接口列表的每条记录拆成 (按「GUID 在前」取的 GUID, 按文档「描述在前」取的 GUID, 状态, 序号)。

    两种顺序下描述 + GUID 都占前 528 字节、状态都紧跟在 528 之后，所以状态不用分顺序。
    """
    records = []
    for index in range(count):
        base = 8 + index * _INTERFACE_STRIDE
        records.append((data[base:base + 16], data[base + 512:base + 528], _u32(data, base + 528), index))
    return records


def _interface_description(data: bytes, index: int, order: str) -> str:
    """某块网卡的描述文字（UTF-16，NUL 结尾）。"""
    base = 8 + index * _INTERFACE_STRIDE
    raw = data[base + 16:base + 528] if order == "guid_first" else data[base:base + 512]
    return raw.decode("utf-16-le", "replace").split("\x00", 1)[0]


def _parse_connection_attributes(data: bytes) -> dict[str, Any] | None:
    """解析 WlanQueryInterface(opcode=7) 返回的 WLAN_CONNECTION_ATTRIBUTES（64 位对齐）。

    Win11 实测 604 字节：0 isState / 4 wlanConnectionMode / 8 strProfileName[512] /
    520 DOT11_SSID（uSSIDLength 4 + ucSSID 32）/ 556 dot11BssType / 560 dot11Bssid[6] /
    568 dot11PhyType / 572 uDot11PhyIndex / 576 wlanSignalQuality / 580 rxRate / 584 txRate。
    """
    if len(data) < 556:
        return None
    state, mode = struct.unpack_from("<II", data, 0)
    profile = data[8:8 + 512].decode("utf-16-le", "replace").split("\x00", 1)[0]
    ssid_len = min(_u32(data, 520), _SSID_MAX)
    ssid = data[524:524 + ssid_len].decode("utf-8", "replace")
    bssid = ":".join(f"{byte:02x}" for byte in data[560:566]) if len(data) >= 566 else ""
    quality = _u32(data, 576) if len(data) >= 580 else None
    return {
        "connected": state == 1, "state": state, "mode": mode, "profile": profile,
        "ssid": ssid, "bssid": bssid, "signal_quality": quality,
    }


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


_ORDERS = (("guid_first", 0), ("description_first", 1))


class _WlanApi:
    """wlanapi.dll 的最小封装：一个句柄 + 第一块无线网卡。"""

    def __init__(self) -> None:
        if sys.platform != "win32":  # pragma: no cover - 只在非 Windows 平台上走到
            raise HostWifiError("电脑侧 WiFi 扫描只支持 Windows（本机没有 wlanapi）")
        try:
            self.dll = ctypes.WinDLL("wlanapi", use_last_error=True)
        except OSError as exc:  # pragma: no cover - 极少见
            raise HostWifiError(f"加载不了 wlanapi.dll：{exc}") from exc
        pointer_type = ctypes.POINTER(ctypes.c_void_p)
        self.dll.WlanOpenHandle.argtypes = [
            ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), pointer_type,
        ]
        self.dll.WlanEnumInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, pointer_type]
        self.dll.WlanScan.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.dll.WlanGetNetworkBssList.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int32, ctypes.c_void_p,
            pointer_type,
        ]
        self.dll.WlanQueryInterface.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32), pointer_type, ctypes.POINTER(ctypes.c_int),
        ]
        self.dll.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        self.dll.WlanCloseHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.handle: ctypes.c_void_p | None = ctypes.c_void_p()
        negotiated = ctypes.c_uint32()
        code = self.dll.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(self.handle))
        if code != 0:
            self.handle = None
            raise HostWifiError(f"WlanOpenHandle：{self._hint(code)}")
        try:
            self.interface, self.guid = self._first_interface()
        except Exception:
            self.close()
            raise

    @staticmethod
    def _hint(code: int) -> str:
        return _ERROR_HINTS.get(code, f"wlanapi 错误码 {code}")

    def _first_interface(self) -> tuple[str, _GUID]:
        """取一块能用的无线网卡（已连接的优先）。

        接口列表里 GUID 与描述的字段顺序文档与实测相反：每种顺序都拿 GUID 去问一次 BSS 列表，
        系统认哪个就是哪个；都认不了（比如网卡关着）就退回能解出可读描述的那种顺序，让后面的
        扫描调用带着真实错误码报出来。
        """
        pointer = ctypes.c_void_p()
        code = self.dll.WlanEnumInterfaces(self.handle, None, ctypes.byref(pointer))
        if code != 0:
            raise HostWifiError(f"WlanEnumInterfaces：{self._hint(code)}")
        try:
            count = _u32(ctypes.string_at(pointer.value, 8), 0)
            data = ctypes.string_at(pointer.value, 8 + count * _INTERFACE_STRIDE)
        finally:
            self.dll.WlanFreeMemory(pointer)
        if not count:
            raise HostWifiError("这台电脑没有无线网卡，做不了电脑侧 WiFi 扫描")
        # 已连接(1) 的网卡排前面：多块网卡（内置 + USB）时优先用正在连着机器/热点的那个
        records = sorted(_interface_records(data, count), key=lambda record: record[2] != 1)
        fallback: tuple[str, _GUID] | None = None
        for guid_first, description_first, _state, index in records:
            for order, position in _ORDERS:
                guid = _GUID.from_buffer_copy((guid_first, description_first)[position])
                probe = ctypes.c_void_p()
                code = self.dll.WlanGetNetworkBssList(
                    self.handle, ctypes.byref(guid), None, 3, False, None, ctypes.byref(probe),
                )
                if code == 0:
                    self.dll.WlanFreeMemory(probe)
                    return _interface_description(data, index, order), guid
                description = _interface_description(data, index, order)
                if fallback is None and description and description.isprintable():
                    fallback = (description, guid)
        if fallback is not None:
            return fallback
        raise HostWifiError("认不出无线网卡的接口标识（WlanEnumInterfaces 返回的数据布局没见过）")

    def scan(self) -> None:
        """触发一次扫描（异步：立即返回，BSS 列表在之后几秒内更新）。"""
        code = self.dll.WlanScan(self.handle, ctypes.byref(self.guid), None, None, None)
        # 上一轮扫描还没结束时系统可能回「忙」(ERROR_BUSY=170 / ERROR_REQUEST_ABORTED=1235)：不算失败，下一轮再触发
        if code not in (0, 170, 1235):
            raise HostWifiError(f"WlanScan：{self._hint(code)}")

    def bss_list_bytes(self) -> bytes | None:
        """当前 BSS 列表的字节块；系统这一刻拿不出列表（如扫描刚触发的瞬间）返回 None。"""
        pointer = ctypes.c_void_p()
        code = self.dll.WlanGetNetworkBssList(
            self.handle, ctypes.byref(self.guid), None, 3, False, None, ctypes.byref(pointer),
        )
        if code != 0:
            return None
        try:
            return ctypes.string_at(pointer.value, _u32(ctypes.string_at(pointer.value, 8), 0))
        finally:
            self.dll.WlanFreeMemory(pointer)

    def current_connection(self) -> dict[str, Any] | None:
        """查询这块无线网卡当前连接（WlanQueryInterface opcode 7）。

        返回 ``{"connected", "state", "mode", "profile", "ssid", "bssid", "signal_quality"}``；
        未连接（ERROR_INVALID_STATE）或查询失败返回 None。布局按 64 位对齐的
        WLAN_CONNECTION_ATTRIBUTES（Win11 实测 604 字节）：0 isState / 4 wlanConnectionMode /
        8 strProfileName[512] / 520 DOT11_SSID（长度 4 + SSID 32）/ 556 bssType / 560 BSSID[6] /
        568 phyType / 572 phyIndex / 576 signalQuality / 580 rxRate / 584 txRate。
        """
        size = ctypes.c_uint32()
        pointer = ctypes.c_void_p()
        value_type = ctypes.c_int()
        code = self.dll.WlanQueryInterface(
            self.handle, ctypes.byref(self.guid), _WLAN_OPCODE_CURRENT_CONNECTION, None,
            ctypes.byref(size), ctypes.byref(pointer), ctypes.byref(value_type),
        )
        if code != 0:
            return None
        try:
            data = ctypes.string_at(pointer.value, size.value)
        finally:
            self.dll.WlanFreeMemory(pointer)
        return _parse_connection_attributes(data)

    def close(self) -> None:
        handle, self.handle = getattr(self, "handle", None), None
        if handle is not None:
            self.dll.WlanCloseHandle(handle, None)


def scan_networks(
    timeout_ms: int = 15000,
    target: str | None = None,
    *,
    poll_ms: int = 700,
    rescan_ms: int = 5000,
    settle_ms: int = 2500,
) -> list[HostAp]:
    """电脑侧扫描 WiFi，返回最后一次拿到的热点列表。

    给了 ``target``（热点名，精确匹配）时扫到就提前返回；不给时等列表稳定（连续两次条数相同且至少
    扫了 settle_ms）或超时。Windows 只在扫描后更新列表，所以这里每 rescan_ms 触发一次扫描直到结束。
    单次读列表失败（扫描中的瞬间）不中断，按上一轮的列表处理。
    """
    timeout = max(timeout_ms, 1000) / 1000
    api = _WlanApi()
    started = time.monotonic()
    deadline = started + timeout
    aps: list[HostAp] = []
    previous_count = -1
    stable_since: float | None = None
    last_scan = float("-inf")
    try:
        while True:
            now = time.monotonic()
            if now - last_scan >= rescan_ms / 1000:
                api.scan()
                last_scan = now
            time.sleep(min(poll_ms / 1000, max(0.0, deadline - time.monotonic())))
            raw = api.bss_list_bytes()
            if raw is not None:
                aps = parse_bss_list(raw)
            now = time.monotonic()
            settled = now - started >= settle_ms / 1000
            if target is not None:
                if settled and any(ap.ssid == target for ap in aps):
                    return aps
            elif len(aps) != previous_count:
                previous_count = len(aps)
                stable_since = now
            elif settled and stable_since is not None and now - stable_since >= 1.0:
                return aps
            if now >= deadline:
                return aps
    finally:
        api.close()


def strongest(aps: list[HostAp], ssid: str) -> HostAp | None:
    """同名热点里取信号最强的一条（同名多 BSS / 多频段时按 rssi，再按信号百分比）。"""
    hits = [ap for ap in aps if ap.ssid == ssid]
    return max(hits, key=lambda ap: (ap.rssi, ap.signal_pct)) if hits else None


def find_network(ssid: str, timeout_ms: int = 15000) -> tuple[HostAp | None, list[HostAp]]:
    """电脑侧扫描并按名称找热点：返回 (同名里信号最强的一条或 None, 扫到的全部热点)。"""
    aps = scan_networks(timeout_ms, target=ssid)
    return strongest(aps, ssid), aps


# ---------------------------------------------------------------- 电脑连接热点（host_wifi_connect）


def build_profile_xml(ssid: str, password: str = "", *, profile_name: str | None = None) -> str:
    """生成 Windows WLAN 配置文件（WLANProfile XML）文本。

    password 为空 → 开放网络（authentication=open / encryption=none，机器 SoftAP 默认就是开放的）；
    非空 → WPA2-PSK / AES（密码 8~63 字符）。profile_name 留空与 SSID 同名（netsh wlan connect 按
    name= 找配置）。SSID 同时写 <hex>（UTF-8 字节）与 <name>，Windows 两种都认、hex 不怕特殊字符。
    """
    if not ssid:
        raise HostWifiError("热点名称（ssid）不能为空")
    if any(ch in ssid for ch in "\r\n\x00"):
        raise HostWifiError("热点名称不能包含换行或 NUL 控制字符")
    raw = ssid.encode("utf-8")
    if len(raw) > _SSID_MAX:
        raise HostWifiError(f"热点名称过长（{len(raw)} 字节，Windows SSID 最多 {_SSID_MAX} 字节）")
    profile = ssid if profile_name is None else str(profile_name)
    if not profile or any(ch in profile for ch in "\r\n\x00"):
        raise HostWifiError("WLAN 配置文件名不能为空或包含控制字符")
    password = "" if password is None else str(password)
    if any(ch in password for ch in "\r\n\x00"):
        raise HostWifiError("WiFi 密码不能包含换行或 NUL 控制字符")
    if password and not 8 <= len(password) <= 63:
        raise HostWifiError("WPA2 密码长度需为 8~63 字符")
    indent = " " * 12
    if password:
        security = (
            f"{indent}<authEncryption>\n"
            f"{indent}    <authentication>WPA2PSK</authentication>\n"
            f"{indent}    <encryption>AES</encryption>\n"
            f"{indent}    <useOneX>false</useOneX>\n"
            f"{indent}</authEncryption>\n"
            f"{indent}<sharedKey>\n"
            f"{indent}    <keyType>passPhrase</keyType>\n"
            f"{indent}    <protected>false</protected>\n"
            f"{indent}    <keyContent>{_xml_escape(password)}</keyContent>\n"
            f"{indent}</sharedKey>\n"
        )
    else:
        security = (
            f"{indent}<authEncryption>\n"
            f"{indent}    <authentication>open</authentication>\n"
            f"{indent}    <encryption>none</encryption>\n"
            f"{indent}    <useOneX>false</useOneX>\n"
            f"{indent}</authEncryption>\n"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">\n'
        f"    <name>{_xml_escape(profile)}</name>\n"
        "    <SSIDConfig>\n"
        "        <SSID>\n"
        f"            <hex>{raw.hex().upper()}</hex>\n"
        f"            <name>{_xml_escape(ssid)}</name>\n"
        "        </SSID>\n"
        "    </SSIDConfig>\n"
        "    <connectionType>ESS</connectionType>\n"
        "    <connectionMode>manual</connectionMode>\n"
        "    <MSM>\n"
        "        <security>\n"
        f"{security}"
        "        </security>\n"
        "    </MSM>\n"
        "</WLANProfile>\n"
    )


def _decode_console(raw: bytes) -> str:
    """netsh / ipconfig 输出解码：先 UTF-8，再系统 ANSI 代码页，最后 GBK 兜底，坏字节替换。"""
    for encoding in ("utf-8", locale.getpreferredencoding(False), "mbcs", "gbk"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _run_console_command(argv: list[str], *, cwd: str | None = None, timeout_s: float = 30.0) -> tuple[int, str]:
    """在隐藏窗口里跑一条控制台命令（参数列表、不经 shell），返回 (退出码, 合并输出文本)。"""
    if sys.platform != "win32":  # pragma: no cover - 只在非 Windows 平台上走到
        raise HostWifiError("电脑侧连接 WiFi 只支持 Windows（本机没有 netsh / ipconfig）")
    try:
        proc = subprocess.run(
            argv, capture_output=True, timeout=timeout_s, cwd=cwd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostWifiError(f"执行系统命令失败（{argv[0] if argv else ''}）：{exc}") from exc
    return proc.returncode, _decode_console(proc.stdout + proc.stderr)


def local_ipv4_addresses() -> list[str]:
    """本机各网卡的 IPv4 地址（解析 ipconfig 输出里带 IPv4 的行，中英文 Windows 通用）。"""
    code, output = _run_console_command(["ipconfig"], timeout_s=15.0)
    if code != 0:
        raise HostWifiError(f"ipconfig 失败（退出码 {code}）：{output.strip()[:200]}")
    addresses: list[str] = []
    for line in output.splitlines():
        match = _IPV4_LINE_RE.search(line)
        if match and match.group(1) not in addresses:
            addresses.append(match.group(1))
    return addresses


def add_wlan_profile(
    ssid: str, password: str = "", *, profile_name: str | None = None, interface: str | None = None,
) -> str:
    """写入（同名覆盖）当前用户的 Windows WLAN 配置文件，返回配置文件名。

    配置文件放临时目录、以相对文件名 filename=<名> 交给 netsh（cwd 设临时目录，避开用户名
    带空格时路径引号被拆坏）。同名配置已存在时 netsh 也返回 0（覆盖写入）。
    """
    profile = ssid if profile_name is None else str(profile_name)
    xml = build_profile_xml(ssid, password, profile_name=profile)
    with tempfile.TemporaryDirectory(prefix="ts_wlan_") as tmp_dir:
        with tempfile.NamedTemporaryFile(
            "w", dir=tmp_dir, prefix="profile_", suffix=".xml", encoding="utf-8", newline="\n", delete=False,
        ) as handle:
            handle.write(xml)
            file_name = os.path.basename(handle.name)
        argv = ["netsh", "wlan", "add", "profile", f"filename={file_name}", "user=current"]
        if interface:
            argv.append(f"interface={interface}")
        code, output = _run_console_command(argv, cwd=tmp_dir, timeout_s=30.0)
    if code != 0:
        raise HostWifiError(
            f"写入 WiFi 配置文件失败（netsh wlan add profile 退出码 {code}）：{output.strip()[:200]}"
        )
    return profile


def connect_wlan(profile: str, ssid: str, interface: str | None = None) -> tuple[int, str]:
    """发起连接请求（netsh wlan connect name=<配置> ssid=<热点>），返回 (退出码, 输出)。"""
    argv = ["netsh", "wlan", "connect", f"name={profile}", f"ssid={ssid}"]
    if interface:
        argv.append(f"interface={interface}")
    return _run_console_command(argv, timeout_s=30.0)


def connect_hotspot(
    ssid: str,
    password: str = "",
    *,
    timeout_ms: int = 20000,
    interface: str | None = None,
    profile_name: str | None = None,
    ip_prefix: str = _MACHINE_AP_IP_PREFIX,
    poll_ms: int = 500,
) -> dict[str, Any]:
    """让电脑的无线网卡连上指定热点，并等到拿到 ``ip_prefix`` 网段（默认 192.168.4.x）的 IPv4 地址。

    步骤：已连着目标热点且拿到该网段地址直接返回（already=True）→ 生成并写入 WLAN 配置文件
    （password 留空=开放网络，否则 WPA2-PSK）→ netsh wlan connect（未连上时每 3 秒重发）→
    轮询 WLAN API 当前连接 + ipconfig 地址，直到连上目标热点且地址落在 ip_prefix 网段。
    超时抛 HostWifiError（带最后连接状态、本机地址与扫到的热点名）。
    成功返回 ``{"connected": True, "already": bool, "ssid", "ip", "profile", "interface",
    "signal_quality"?, "bssid"?, "elapsed_ms", "message"}``。
    """
    password = "" if password is None else str(password)
    profile = ssid if profile_name is None else str(profile_name)
    build_profile_xml(ssid, password, profile_name=profile)  # 参数非法直接报错，不写系统配置
    timeout_s = max(1.0, int(timeout_ms) / 1000.0)
    started = time.monotonic()
    deadline = started + timeout_s
    poll_s = max(50, int(poll_ms)) / 1000.0
    api = _WlanApi()
    try:
        def matched_ip(addresses: list[str]) -> str | None:
            return next((address for address in addresses if address.startswith(ip_prefix)), None)

        connection = api.current_connection()
        if connection and connection.get("connected") and connection.get("ssid") == ssid:
            ip = matched_ip(local_ipv4_addresses())
            if ip:
                return {
                    "connected": True, "already": True, "ssid": ssid, "ip": ip,
                    "profile": connection.get("profile") or profile, "interface": api.interface,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "message": f"电脑已连接热点「{ssid}」，本机地址 {ip}（原本已连接，未重新配置）",
                }
        add_wlan_profile(ssid, password, profile_name=profile, interface=interface)
        last_connect_at = float("-inf")
        last_connect_error = ""
        last_connection: dict[str, Any] | None = connection
        while time.monotonic() < deadline:
            now = time.monotonic()
            on_target = bool(
                last_connection and last_connection.get("connected") and last_connection.get("ssid") == ssid
            )
            if not on_target and now - last_connect_at >= 3.0:
                last_connect_at = now
                code, output = connect_wlan(profile, ssid, interface)
                if code != 0:
                    last_connect_error = output.strip()[:200]
            last_connection = api.current_connection()
            if last_connection and last_connection.get("connected") and last_connection.get("ssid") == ssid:
                ip = matched_ip(local_ipv4_addresses())
                if ip:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    return {
                        "connected": True, "already": False, "ssid": ssid, "ip": ip,
                        "profile": last_connection.get("profile") or profile,
                        "interface": api.interface,
                        "signal_quality": last_connection.get("signal_quality"),
                        "bssid": last_connection.get("bssid"),
                        "elapsed_ms": elapsed_ms,
                        "message": f"电脑已连接热点「{ssid}」，本机地址 {ip}（用时 {elapsed_ms} ms）",
                    }
            time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
        # 超时：做一次诊断（当前状态 + 本机地址 + 不触发新扫描的 BSS 缓存里有没有目标热点）
        try:
            host_ips = local_ipv4_addresses()
        except HostWifiError:
            host_ips = []
        state = last_connection or {}
        if state.get("connected"):
            state_text = f"已连接「{state.get('ssid')}」（状态码 {state.get('state')}）"
        elif state:
            state_text = f"未连接（状态码 {state.get('state')}）"
        else:
            state_text = "未连接"
        visible_text = ""
        try:
            aps = parse_bss_list(api.bss_list_bytes() or b"")
            names = [ap.ssid for ap in aps if ap.ssid][:8]
            visible_text = f"；当前可见热点：{'、'.join(names) or '无'}"
            if not any(ap.ssid == ssid for ap in aps):
                visible_text += f"（列表里没有目标热点「{ssid}」，请确认机器热点已开、电脑在信号范围内）"
        except HostWifiError:
            pass
        error_text = f"；最近一次 netsh connect 报错：{last_connect_error}" if last_connect_error else ""
        raise HostWifiError(
            f"{int(timeout_s * 1000)} ms 内未连上热点「{ssid}」并拿到 {ip_prefix} 网段地址："
            f"最后状态 {state_text}，本机 IPv4：{'、'.join(host_ips) or '无'}{visible_text}{error_text}"
        )
    finally:
        api.close()
