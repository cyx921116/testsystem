"""通讯资源标识与占用登记：同一个物理资源同一时刻只能被一方使用。

生产测试、单步调试、手动控制和老化通道都会去连产品/治具：串口在 Windows 上是独占打开的，
TCP 设备通常也只接受一个客户端，CAN 适配器、BLE、J-Link 同理。以前这几处各开各的，
撞上了操作工只能看到一句系统报错（``PermissionError(13)`` 之类），不知道是谁占着。

这里做两件事：
- ``resource_key()``：把一个通讯项的配置归一成资源标识（如 ``serial:COM5``、``tcp:192.168.1.100:5025``），
  不同名字的通讯项只要指向同一个串口/设备，就是同一个资源；
- ``ResourceRegistry``：服务进程内的占用登记（生产测试、单步调试、手动控制）。老化通道在子进程里，
  没法共用这份登记，由老化管理器按通道的流程快照另外统计（``AgingManager.occupied_resources``），
  两边在“启动前”互相检查，给出“谁占着什么”的明确提示。
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any

from .serial_ports import AUTO_VALUES, resolve_carvera_port

#: 通讯项配置里指向同一类资源的键
RESOURCE_LABELS: dict[str, str] = {
    "serial": "串口", "tcp": "TCP 设备", "usb": "USB 设备", "can": "CAN 通道", "ble": "蓝牙设备", "mqtt": "MQTT 连接", "jlink": "J-Link",
    "pyocd": "调试探针",
}


def _serial_key(port: Any) -> str | None:
    """串口名归一：去掉 ``\\\\.\\`` 前缀与路径（``\\\\.\\COM10``、``/dev/ttyUSB0``），统一大写（COM5 与 com5 是同一个口）。"""
    text = str(port or "").strip()
    if not text:
        return None
    name = text.replace("\\", "/").rsplit("/", 1)[-1].upper()
    return f"serial:{name}"


def serial_resource_key(port: Any) -> str | None:
    """串口号 → 资源标识的公开入口：烧录通道等非通讯项的配置也用同一套键互斥。"""
    return _serial_key(port)


def _tcp_key(host: Any, port: Any) -> str | None:
    text = str(host or "").strip().lower()
    if not text:
        return None
    return f"tcp:{text}:{int(port or 0)}"


def resource_key(protocol: str, config: dict[str, Any]) -> str | None:
    """通讯项（协议类型 + 配置）→ 资源标识；不会与别的连接冲突的资源返回 None。

    内置仿真器天然不冲突；TCP/WiFi/Modbus TCP 通讯项勾选了“允许多个连接共用”（模拟器、网关）时也不算独占。
    """
    protocol = str(protocol or "").lower()
    config = config or {}
    if protocol == "serial":
        return _serial_key(config.get("port"))
    if protocol in {"tcp", "wifi"}:
        return None if config.get("allow_shared") else _tcp_key(config.get("host"), config.get("port"))
    if protocol == "carvera":
        transport = str(config.get("transport") or "simulator").lower()
        if transport == "serial":
            # 串口号可以留空自动识别 MakeraZ1：资源键要落到实际会打开的那个口，
            # 否则两个流程都写“自动”时不会互斥、同时抢同一个物理串口
            port, _ = resolve_carvera_port(config.get("port"))
            return _serial_key(port)
        if transport == "usb":
            # WinUSB 设备同样独占：键里带 VID/PID（默认 303A:4002）
            def part(value: Any, default: str) -> str:
                text = str(value or "").strip().lower()
                text = text[2:] if text.startswith("0x") else text
                return text or default
            key = f"usb:{part(config.get('usb_vid'), '303a')}:{part(config.get('usb_pid'), '4002')}"
            serial_no = str(config.get("usb_serial") or "").strip()
            return f"{key}:{serial_no}" if serial_no else key
        if transport == "tcp":
            return _tcp_key(config.get("host"), config.get("tcp_port"))
        return None
    if protocol == "modbus":
        if str(config.get("mode", "tcp")).lower() in {"rtu", "sad350"}:
            port = config.get("serial_port")
            if str(config.get("mode", "tcp")).lower() == "sad350" and str(port or "").strip().lower() in AUTO_VALUES:
                return "serial:sad350-auto"
            return _serial_key(port)
        return None if config.get("allow_shared") else _tcp_key(config.get("host"), config.get("port"))
    if protocol == "can":
        interface = str(config.get("interface") or "").strip().lower()
        channel = str(config.get("channel") or "").strip().lower()
        return f"can:{interface}:{channel}" if channel else None
    if protocol == "bluetooth":
        address = str(config.get("address") or "").strip().upper()
        return f"ble:{address}" if address else None
    if protocol == "mqtt":
        host = str(config.get("host") or "").strip().lower()
        if not host:
            return None
        # 同一个 client_id 的两条连接会互相把对方挤下线，所以客户端 ID 也是资源的一部分；
        # 前缀用 mqtt 而不是 tcp：连同一个 broker 的多条连接本来是允许的
        return f"mqtt:{host}:{int(config.get('port') or 0)}/{str(config.get('client_id') or '').strip()}"
    if protocol == "jlink":
        return "jlink:local"
    return None


def resource_label(key: str | None) -> str:
    """资源标识 → 给人看的说法（``serial:COM5`` → ``串口 COM5``）。"""
    if not key:
        return "通讯资源"
    kind, _, name = key.partition(":")
    return f"{RESOURCE_LABELS.get(kind, kind)} {name}".strip()


class ResourceRegistry:
    """服务进程内的资源占用登记：一个资源同一时刻只属于一个占用者（一次运行 / 手动控制）。"""

    def __init__(self) -> None:
        # 可重入锁：bind 里会调用 release
        self._lock = threading.RLock()
        self._holders: dict[str, str] = {}  # 资源标识 → 占用者 ID
        self._owners: dict[str, tuple[str, set[str]]] = {}  # 占用者 ID → (说明, 占用的资源)

    def holder(self, key: str) -> str | None:
        """资源被谁占着：返回占用者的说明文字；没人占用返回 None。"""
        with self._lock:
            owner = self._holders.get(key)
            return self._owners[owner][0] if owner else None

    def owner_id(self, key: str) -> str | None:
        """资源当前占用者的内部 ID（如 ``flashjob:12``）；空闲返回 None。"""
        with self._lock:
            return self._holders.get(key)

    def try_bind(
        self,
        owner: str,
        label: str,
        keys: Iterable[str | None],
        extra_check: Callable[[], bool] | None = None,
    ) -> bool:
        """原子尝试绑定全部资源；任一资源被别人占用或 extra_check 不通过则一个也不绑。"""
        wanted = {key for key in keys if key}
        with self._lock:
            for key in wanted:
                other = self._holders.get(key)
                if other is not None and other != owner:
                    return False
            if extra_check is not None and not extra_check():
                return False
            self.release(owner)
            self._owners[owner] = (label, wanted)
            for key in wanted:
                self._holders[key] = owner
            return True

    def bind(self, owner: str, label: str, keys: Iterable[str | None]) -> str | None:
        """为占用者一次性占住一组资源。

        只要其中任何一个已被别人占用，就一个都不占，并返回那个占用者的说明（给接口拼 409 提示）；
        全部占住返回 None。
        """
        wanted = {key for key in keys if key}
        with self._lock:
            for key in wanted:
                other = self._holders.get(key)
                if other is not None and other != owner:
                    return self._owners[other][0]
            self.release(owner)
            self._owners[owner] = (label, wanted)
            for key in wanted:
                self._holders[key] = owner
            return None

    def release(self, owner: str) -> None:
        """占用者结束：释放它占住的全部资源（重复调用、没占用过都安全）。"""
        with self._lock:
            entry = self._owners.pop(owner, None)
            if entry is None:
                return
            for key in entry[1]:
                if self._holders.get(key) == owner:
                    del self._holders[key]

    def reset(self) -> None:
        """清空登记（测试用）。"""
        with self._lock:
            self._holders.clear()
            self._owners.clear()


#: 服务进程内共用的占用登记
RESOURCES = ResourceRegistry()
