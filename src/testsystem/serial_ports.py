"""本机串口枚举与 MakeraZ1 自动识别。

Carvera/Makera 设备的串口号不再需要写死：插上设备后，按串口描述或硬件 ID 里是否含
Makera / Carvera 找到它对应的 COM 口（设备管理器里显示为 MakeraZ1 (USB)）。
识别不到时仍尊重显式配置的串口号（兼容没有标识的 USB 转接板/老机型）；配置留空且
识别不到时，报错里带上本机串口列表，方便现场判断。

资源互斥（``comm_resources``）也用这里的识别结果，避免“配置留空自动连 COM6”却按空串
登记资源、两个流程同时抢同一个物理串口。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

#: 串口描述/硬件 ID 里出现这些词就认为是 Carvera/Makera 设备
MAKERA_HINTS = ("makera", "carvera")

#: 配置里表示“自动识别”的取值（空串、auto、自动）
AUTO_VALUES = {"", "auto", "自动"}


def list_serial_ports() -> list[dict[str, str]]:
    """列出本机串口（按设备名排序）；没装 pyserial 时返回空列表。"""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []

    def port_order(item: Any) -> tuple[str, int]:
        match = re.match(r"^([^0-9]*)(\d+)$", item.device)
        return (match[1], int(match[2])) if match else (item.device, 0)

    ports = sorted(list_ports.comports(), key=port_order)
    return [
        {"device": item.device, "description": item.description or "", "hwid": item.hwid or ""}
        for item in ports
    ]


def makera_ports() -> list[dict[str, str]]:
    """本机串口里描述/硬件 ID 含 Makera、Carvera 的那些。"""
    return [
        item for item in list_serial_ports()
        if any(hint in f"{item['description']} {item['hwid']}".lower() for hint in MAKERA_HINTS)
    ]


def find_makera_port(*, allow_single_fallback: bool = False) -> str | None:
    """识别 MakeraZ1 的串口：名称匹配优先；allow_single_fallback 时本机只有一个串口就用它。

    单串口兜底只在“配置留空、让系统自己找”时启用——配置里写了 COM5 却识别不到 Makera 时，
    不应悄悄换到本机唯一的另一个串口（可能是扫码枪之类）。
    """
    matched = makera_ports()
    if matched:
        return matched[0]["device"]
    if allow_single_fallback:
        ports = list_serial_ports()
        if len(ports) == 1:
            return ports[0]["device"]
    return None


def resolve_carvera_port(configured: Any) -> tuple[str | None, str]:
    """决定这次 Carvera 串口连接用哪个口，返回 (端口, 给人看的原因)。

    优先级：名称识别到的 MakeraZ1 → 配置里的串口号 → （配置留空时）本机唯一串口 → 无。
    识别到设备时优先用它：设备换 USB 口、COM 号变了也不用改配置。
    """
    text = str(configured or "").strip()
    configured_auto = text.lower() in AUTO_VALUES
    detected = find_makera_port(allow_single_fallback=configured_auto)
    if detected:
        if configured_auto:
            return detected, f"自动识别 MakeraZ1（{detected}）"
        if text.upper() == detected.upper():
            return detected, f"自动识别 MakeraZ1（{detected}）"
        return detected, f"自动识别 MakeraZ1（{detected}），忽略配置里的 {text}"
    if not configured_auto:
        return text, f"按配置使用 {text}（未识别到 MakeraZ1）"
    return None, "未识别到 MakeraZ1 USB 串口，也没有配置串口号"


def detection_snapshot() -> dict[str, Any]:
    """给接口/页面用的识别快照：串口列表 + 识别结果 + 配置留空时的最终选择。

    ``usb_devices`` 是 Windows 上名字含 Makera 的 **非串口** USB 设备（如整机的
    MakeraZ1 (USB)：VID_303A&PID_4002、WinUSB、厂商自定义接口）。它不在 COM 列表里，
    串口自动识别不可能命中——页面据此提示“设备在，但不是串口”，而不是笼统说没识别到。
    """
    ports = list_serial_ports()
    matched = makera_ports()
    auto_port, reason = resolve_carvera_port("")
    return {
        "ports": ports,
        "makera": matched[0]["device"] if matched else None,
        "auto_port": auto_port,
        "auto_reason": reason,
        "usb_devices": makera_usb_devices(),
    }


def makera_usb_devices() -> list[dict[str, str]]:
    """Windows：列出名字含 Makera 的 USB 设备（用于解释“为什么没有串口”）。

    只读查询（WMI），失败/超时/非 Windows 返回空列表；不会枚举/打开任何设备。
    """
    if os.name != "nt":
        return []
    script = (
        "Get-CimInstance Win32_PnPEntity | Where-Object { $_.Name -like '*Makera*' } | "
        "Select-Object Name, DeviceID, Service | ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    text = (completed.stdout or "").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except ValueError:
        return []
    items = payload if isinstance(payload, list) else [payload]
    return [
        {
            "name": str(item.get("Name") or "").strip(),
            "device_id": str(item.get("DeviceID") or "").strip(),
            "service": str(item.get("Service") or "").strip(),
        }
        for item in items
        if isinstance(item, dict) and str(item.get("Name") or "").strip()
    ]


def describe_serial_error() -> str:
    """“找不到串口”时的完整提示：优先指出“设备在、但它不是串口”，再列本机串口。"""
    usb_devices = makera_usb_devices()
    if usb_devices:
        names = "、".join(f"{item['name']}（{item['device_id']}）" for item in usb_devices)
        return (
            f"检测到 {names}，但系统没有为它创建串口（WinUSB/厂商自定义接口，不是 CDC 串口）："
            "请改用 WiFi 连接，或在设备管理器的「端口 (COM 和 LPT)」下确认是否有对应的 COM 口"
        )
    ports = list_serial_ports()
    if not ports:
        return (
            "未检测到 MakeraZ1 USB 串口，本机也没有可用串口：请检查 USB 线是否插好、"
            "驱动是否安装（设备管理器 → 通用串行总线设备应出现 MakeraZ1）"
        )
    listed = "、".join(f"{item['device']}（{item['description'] or '无描述'}）" for item in ports)
    return (
        f"未识别到 MakeraZ1 的串口（本机串口：{listed}）："
        "请在通讯配置里把串口号填成实际使用的口，或检查设备是否已插入"
    )
