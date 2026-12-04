"""通讯协议驱动层：统一的发送/接收/请求/设备操作接口与各协议实现。

执行器只面向 ``BaseProtocol`` 的四个动作语义编程：
- send     仅发送（编码由协议配置的 downlink 段决定）
- receive  等待接收（解析由 uplink 段决定）
- request  发送并等待响应（默认 send + receive，部分协议有原子实现）
- execute  设备操作（Modbus 读写寄存器、J-Link 读写内存等协议专属能力）

硬件驱动（pyserial/python-can/pymodbus/bleak/paho-mqtt/pylink）都是可选依赖，
未安装时对应协议在通讯配置页标记“驱动缺失”，调用时给出明确安装提示；
内置仿真器（SimulatorProtocol）无任何依赖，可完整演示测试流程。
CarveraProtocol（Carvera/Makera 雕刻机）自带设备仿真传输，帧编解码见 carvera.py。
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .carvera import (
    CMD_ESTOP,
    CMD_HOLD,
    CMD_RESUME_HOLD,
    CMD_STATUS,
    DEFAULT_FRAME_SIZE_USB,
    DEFAULT_FRAME_SIZE_WIFI,
    PTYPE_ALARM_INFO,
    PTYPE_CTRL_MULTI,
    PTYPE_CTRL_SINGLE,
    PTYPE_DIAG_RES,
    PTYPE_FILE_CAN,
    PTYPE_FILE_DATA,
    PTYPE_FILE_END,
    PTYPE_FILE_QUERY,
    PTYPE_FILE_RETRY,
    PTYPE_FILE_START,
    PTYPE_FILE_VIEW,
    PTYPE_FIRM_VER,
    PTYPE_LOAD_ERROR,
    PTYPE_LOAD_FINISH,
    PTYPE_LOAD_INFO,
    PTYPE_NORMAL_INFO,
    PTYPE_STATUS_RES,
    SINGLE_BYTE_COMMANDS,
    CarveraDeviceSim,
    CarveraFrame,
    FrameParser,
    log_comm,
    pack_frame,
    parse_diag,
    parse_kv_text,
    parse_list_entry,
    parse_model,
    parse_status,
    parse_sys_time,
    parse_udp_broadcast,
    parse_wifi_entry,
)
from .data_codec import decode_payload, encode_payload
from .flasher import jlink_interface
from .protocol_definitions import PROTOCOL_DEFINITIONS


class ProtocolError(RuntimeError):
    """协议连接/收发/操作失败（消息面向用户，可直接展示在测试项与提示中）。"""


def _as_int(value: Any) -> int:
    """把配置值转为整数：字符串支持 0x 前缀十六进制，其余按十进制。"""
    if isinstance(value, str):
        text = value.strip()
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    return int(value)


def _encode(data: Any, encoding: str, charset: str = "utf-8") -> bytes:
    """旧版编码入口（text/hex/json），现由 data_codec.encode_payload 统一处理，此处保留兼容。"""
    if encoding == "hex":
        if not isinstance(data, str):
            raise ProtocolError("HEX 发送数据必须是字符串")
        try:
            return bytes.fromhex(data)
        except ValueError as exc:
            raise ProtocolError(f"HEX 数据格式错误：{exc}") from exc
    if encoding == "json":
        return json.dumps(data, ensure_ascii=False).encode(charset)
    return str(data).encode(charset)


def _decode(data: bytes, charset: str = "utf-8", response_format: str = "text") -> str:
    """旧版解码入口（text/hex），保留兼容；新逻辑见 data_codec.decode_payload。"""
    if response_format == "hex":
        return data.hex(" ").upper()
    return data.decode(charset, errors="replace").strip()


class BaseProtocol:
    """协议基类：持有连接配置，默认实现“连接占位 + request=send+receive”。

    子类按需覆盖 connect/send/receive/execute；不支持的动作抛出 ProtocolError，
    编译期无法知道协议能力，运行期以明确错误暴露配置问题。
    """

    def __init__(self, config: dict[str, Any]):
        """保存连接配置；connected 标记当前是否已建立连接。"""
        self.config = config
        self.connected = False

    def connect(self) -> None:
        """建立连接；基类仅置位标记，子类覆盖为真实连接。"""
        self.connected = True

    def close(self) -> None:
        """关闭连接并复位标记；子类覆盖时在末尾调用 super().close()。"""
        self.connected = False

    def encode_data(self, data: Any, encoding: str | None = None) -> bytes:
        """按协议配置编码下发数据（encoding 为 v1 动作里的旧版覆盖项）。"""
        return encode_payload(data, self.config, encoding)

    def decode_data(self, data: bytes, response_format: str | None = None) -> Any:
        """按协议配置解析响应字节为断言可用的值。"""
        return decode_payload(data, self.config, response_format)

    def send(self, data: Any, encoding: str | None = None) -> None:
        """发送数据（不等响应）；基类默认不支持，子类按需覆盖。"""
        raise ProtocolError("当前协议不支持 send 动作")

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """接收一条响应；基类默认不支持，子类按需覆盖。"""
        raise ProtocolError("当前协议不支持 receive 动作")

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """一问一答：默认实现为 send + receive，子类可覆盖为原子操作。"""
        self.send(data, encoding)
        return self.receive(timeout_ms=timeout_ms)

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """执行结构化设备操作；基类默认不支持，子类按操作名覆盖。"""
        raise ProtocolError(f"当前协议不支持 execute/{operation}")

    def test_connection(self) -> dict[str, Any]:
        """通讯配置页的“测试连接”：默认仅验证能建立连接。"""
        self.connect()
        return {"ok": True, "message": "连接成功"}


class SimulatorProtocol(BaseProtocol):
    """内置仿真器：按“请求响应映射 → 内置 AT 指令 → 回显/默认响应”的顺序应答。

    可通过配置 latency_ms 模拟设备耗时、responses/values 定制应答，
    用于无硬件时验证扫码、执行、报告与 MES 全链路。
    """

    def __init__(self, config: dict[str, Any]):
        """保存配置并初始化运行上下文（SN 等）。"""
        super().__init__(config)
        self.context: dict[str, Any] = {}

    def set_context(self, context: dict[str, Any]) -> None:
        """注入运行上下文（SN 等），内置 AT+SN? 应答会返回当前产品 SN。"""
        self.context = context

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """按“请求响应映射 → 内置 AT 应答 → 回显/默认响应”的顺序生成应答，可模拟设备延迟。"""
        self.connect()
        time.sleep(max(0, int(self.config.get("latency_ms", 30))) / 1000)
        text = str(data).strip()
        responses = self.config.get("responses", {})
        if text in responses:
            return responses[text]
        # 内置应答与演示流程（DEFAULT_SCRIPT）一一对应
        builtins = {
            "AT+SN?": self.context.get("sn", "UNKNOWN"),
            "AT+VERSION?": "1.0.0",
            "AT+VOLTAGE?": "12.0",
            "AT+SELFTEST?": "PASS",
        }
        if text in builtins:
            return builtins[text]
        if self.config.get("loopback"):
            return data
        return self.config.get("default_response", "OK")

    def send(self, data: Any, encoding: str | None = None) -> None:
        """仿真发送：仅确保处于连接状态。"""
        self.connect()

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """仿真接收：返回配置的默认响应。"""
        return self.config.get("default_response", "OK")

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """仿真操作：从 values 映射取结果，缺省返回 OK。"""
        return self.config.get("values", {}).get(operation, "OK")


class SerialProtocol(BaseProtocol):
    """串口（pyserial）：RS-232 / USB 转串口设备；句柄被系统重置（USB 重新枚举等）后自动重连。"""

    #: 掉线重连的退避等待（秒），逐次递增
    RECONNECT_DELAYS = (0.5, 1.0, 2.0)

    def connect(self) -> None:
        """打开串口（端口/波特率等取自配置）；失败抛 ProtocolError。"""
        if self.connected:
            return
        try:
            import serial
        except ImportError as exc:
            raise ProtocolError("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        try:
            self.client = serial.Serial(
                port=self.config["port"],
                baudrate=int(self.config.get("baudrate", 115200)),
                bytesize=int(self.config.get("bytesize", 8)),
                parity=self.config.get("parity", "N"),
                stopbits=float(self.config.get("stopbits", 1)),
                timeout=float(self.config.get("timeout_ms", 1500)) / 1000,
                write_timeout=float(self.config.get("timeout_ms", 1500)) / 1000,
            )
            self.connected = True
        except Exception as exc:
            raise ProtocolError(f"串口连接失败：{exc}") from exc

    def _reconnect(self) -> None:
        """句柄失效后丢弃旧连接并按退避策略重开串口；全部失败抛 ProtocolError。"""
        self.connected = False
        try:
            self.client.close()
        except Exception:
            pass
        last_error: Exception | None = None
        for delay in self.RECONNECT_DELAYS:
            time.sleep(delay)
            try:
                self.connect()
                return
            except ProtocolError as exc:
                last_error = exc
        raise ProtocolError(f"串口 {self.config.get('port', '')} 连接中断，自动重连失败：{last_error}")

    def send(self, data: Any, encoding: str | None = None) -> None:
        """编码后写入串口并 flush；句柄失效自动重连后重发一次。"""
        self.connect()
        payload = self.encode_data(data, encoding)
        try:
            self.client.write(payload)
            self.client.flush()
        except OSError:
            self._reconnect()
            self.client.write(payload)
            self.client.flush()

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """按 timeout_ms 读取至多 size 字节并解码；句柄失效自动重连后继续读取。"""
        self.connect()
        self.client.timeout = timeout_ms / 1000
        try:
            data = self.client.read(size)
        except OSError:
            self._reconnect()
            self.client.timeout = timeout_ms / 1000
            data = self.client.read(size)
        return self.decode_data(data)

    def close(self) -> None:
        """关闭串口并复位连接标记；句柄已被系统销毁时忽略报错。"""
        if self.connected:
            try:
                self.client.close()
            except Exception:
                pass
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """打开串口验证可用性。"""
        self.connect()
        return {"ok": True, "message": f"串口 {self.config['port']} 已打开"}


class TcpProtocol(BaseProtocol):
    """TCP 客户端：文本指令或可配置的二进制数据；WiFi 协议复用本实现。"""

    def connect(self) -> None:
        """建立 TCP 连接并设置超时；失败抛 ProtocolError。"""
        if self.connected:
            return
        try:
            self.client = socket.create_connection(
                (self.config["host"], int(self.config["port"])),
                timeout=float(self.config.get("timeout_ms", 1500)) / 1000,
            )
            self.client.settimeout(float(self.config.get("timeout_ms", 1500)) / 1000)
            self.connected = True
        except OSError as exc:
            raise ProtocolError(f"TCP 连接失败：{exc}") from exc

    def send(self, data: Any, encoding: str | None = None) -> None:
        """编码后发送全部字节。"""
        self.connect()
        self.client.sendall(self.encode_data(data, encoding))

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """接收一段数据并解码；超时或对端关闭抛 ProtocolError。"""
        self.connect()
        self.client.settimeout(timeout_ms / 1000)
        try:
            data = self.client.recv(int(self.config.get("read_size", size)))
        except socket.timeout as exc:
            raise ProtocolError("TCP 接收超时") from exc
        if not data:
            raise ProtocolError("TCP 对端已关闭连接")
        return self.decode_data(data)

    def close(self) -> None:
        """关闭套接字并复位连接标记。"""
        if self.connected:
            self.client.close()
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """建立 TCP 连接验证可达性。"""
        self.connect()
        return {"ok": True, "message": f"已连接 {self.config['host']}:{self.config['port']}"}


class CanProtocol(BaseProtocol):
    """CAN 总线（python-can）：按仲裁 ID 收发帧，可配置响应 ID 过滤。"""

    def connect(self) -> None:
        """打开 CAN 总线（接口/通道/波特率取自配置）；失败抛 ProtocolError。"""
        if self.connected:
            return
        try:
            import can
        except ImportError as exc:
            raise ProtocolError("缺少 python-can，请执行 uv sync --extra hardware") from exc
        try:
            self.can = can
            self.bus = can.Bus(
                interface=self.config.get("interface", "pcan"),
                channel=self.config["channel"],
                bitrate=int(self.config.get("bitrate", 500000)),
            )
            self.connected = True
        except Exception as exc:
            raise ProtocolError(f"CAN 连接失败：{exc}") from exc

    def send(self, data: Any, encoding: str | None = None) -> None:
        """按配置的仲裁 ID 组帧发送。"""
        self.connect()
        message = self.can.Message(
            arbitration_id=_as_int(self.config.get("arbitration_id", "0x701")),
            is_extended_id=bool(self.config.get("extended_id", False)),
            is_fd=bool(self.config.get("can_fd", False)),
            data=self.encode_data(data, encoding),
        )
        self.bus.send(message, timeout=float(self.config.get("timeout_ms", 1500)) / 1000)

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """接收一帧：配置了 response_id 时循环丢弃不匹配的帧直到超时。"""
        self.connect()
        response_id = self.config.get("response_id")
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProtocolError("CAN 接收超时")
            message = self.bus.recv(timeout=remaining)
            if message is None:
                raise ProtocolError("CAN 接收超时")
            if response_id and message.arbitration_id != _as_int(response_id):
                continue
            return self.decode_data(message.data)

    def close(self) -> None:
        """关闭 CAN 总线并复位连接标记。"""
        if self.connected:
            self.bus.shutdown()
        super().close()


class ModbusProtocol(BaseProtocol):
    """Modbus（pymodbus）：TCP/RTU 两种模式，execute 提供寄存器/线圈读写。"""

    def connect(self) -> None:
        """按 mode 建立 TCP 或 RTU 连接；失败抛 ProtocolError。"""
        if self.connected:
            return
        try:
            from pymodbus.client import ModbusSerialClient, ModbusTcpClient
        except ImportError as exc:
            raise ProtocolError("缺少 pymodbus，请执行 uv sync --extra hardware") from exc
        timeout = float(self.config.get("timeout_ms", 1500)) / 1000
        if self.config.get("mode", "tcp") == "rtu":
            self.client = ModbusSerialClient(
                port=self.config.get("serial_port", "COM3"),
                baudrate=int(self.config.get("baudrate", 9600)),
                timeout=timeout,
            )
        else:
            self.client = ModbusTcpClient(
                host=self.config.get("host", "127.0.0.1"),
                port=int(self.config.get("port", 502)),
                timeout=timeout,
            )
        if not self.client.connect():
            raise ProtocolError("Modbus 设备连接失败")
        self.connected = True

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """执行 Modbus 操作：读保持/输入寄存器、读线圈/离散量、写单寄存器/线圈。"""
        self.connect()
        unit = int(self.config.get("unit_id", 1))
        address = _as_int(params.get("address", 0))
        count = int(params.get("count", 1))
        readers = {
            "read_holding_registers": self.client.read_holding_registers,
            "read_input_registers": self.client.read_input_registers,
            "read_coils": self.client.read_coils,
            "read_discrete_inputs": self.client.read_discrete_inputs,
        }
        try:
            # pymodbus 3.9 起把从站关键字 slave= 改名为 device_id=，按实际签名选择
            unit_keyword = "slave" if "slave" in inspect.signature(readers["read_holding_registers"]).parameters else "device_id"
            if operation in readers:
                result = readers[operation](address=address, count=count, **{unit_keyword: unit})
            elif operation == "write_register":
                result = self.client.write_register(address=address, value=_as_int(params.get("value", 0)), **{unit_keyword: unit})
            elif operation == "write_coil":
                result = self.client.write_coil(address=address, value=bool(params.get("value")), **{unit_keyword: unit})
            else:
                raise ProtocolError(f"不支持的 Modbus 操作：{operation}")
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(f"Modbus 操作失败：{exc}") from exc
        if result.isError():
            raise ProtocolError(f"Modbus 返回错误：{result}")
        if hasattr(result, "registers"):
            return result.registers
        if hasattr(result, "bits"):
            return result.bits[:count]
        return "OK"

    def close(self) -> None:
        """关闭 Modbus 客户端并复位连接标记。"""
        if self.connected:
            self.client.close()
        super().close()


class BluetoothProtocol(BaseProtocol):
    """BLE GATT（bleak）：写特征值后读特征值；asyncio 协程在线程池中同步执行。"""

    def _run(self, coroutine: Any) -> Any:
        """同步执行一段 BLE 协程，并把底层异常统一包装为 ProtocolError。"""
        try:
            return asyncio.run(coroutine)
        except Exception as exc:
            if isinstance(exc, ProtocolError):
                raise
            raise ProtocolError(f"BLE 通讯失败：{exc}") from exc

    async def _request(self, data: Any, encoding: str | None, read: bool) -> Any:
        """建立 BLE 连接并写请求特征值；read 为真时再读响应特征值返回。"""
        try:
            from bleak import BleakClient
        except ImportError as exc:
            raise ProtocolError("缺少 bleak，请执行 uv sync --extra hardware") from exc
        timeout = float(self.config.get("timeout_ms", 5000)) / 1000
        async with BleakClient(self.config["address"], timeout=timeout) as client:
            if not client.is_connected:
                raise ProtocolError("BLE 设备未连接")
            await client.write_gatt_char(
                self.config["write_characteristic"],
                self.encode_data(data, encoding),
                response=bool(self.config.get("write_with_response", True)),
            )
            if read:
                value = await client.read_gatt_char(self.config["read_characteristic"])
                return self.decode_data(value)
        return None

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """写请求特征值后读响应特征值（同一次连接内完成）。"""
        return self._run(self._request(data, encoding, True))

    def send(self, data: Any, encoding: str | None = None) -> None:
        """仅写请求特征值，不读响应。"""
        self._run(self._request(data, encoding, False))

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """连接设备并读取一次响应特征值。"""
        async def read() -> str:
            """建立连接并读取响应特征值。"""
            try:
                from bleak import BleakClient
            except ImportError as exc:
                raise ProtocolError("缺少 bleak，请执行 uv sync --extra hardware") from exc
            async with BleakClient(self.config["address"], timeout=timeout_ms / 1000) as client:
                value = await client.read_gatt_char(self.config["read_characteristic"])
                return self.decode_data(value)

        return self._run(read())

    def test_connection(self) -> dict[str, Any]:
        """尝试建立 BLE 连接验证设备可达。"""
        async def connect() -> bool:
            """建立连接并返回是否成功。"""
            try:
                from bleak import BleakClient
            except ImportError as exc:
                raise ProtocolError("缺少 bleak，请执行 uv sync --extra hardware") from exc
            async with BleakClient(
                self.config["address"], timeout=float(self.config.get("timeout_ms", 5000)) / 1000
            ) as client:
                return client.is_connected

        if not self._run(connect()):
            raise ProtocolError("BLE 设备未连接")
        return {"ok": True, "message": "BLE GATT 连接成功"}


class MqttProtocol(BaseProtocol):
    """MQTT（paho-mqtt）：向请求主题发布、在响应主题等待；后台 loop 线程接收消息。"""

    def connect(self) -> None:
        """连接 Broker、启动后台 loop 线程并订阅响应主题。"""
        if self.connected:
            return
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:
            raise ProtocolError("缺少 paho-mqtt，请执行 uv sync --extra hardware") from exc
        self.response_event = threading.Event()
        self.response_lock = threading.Lock()
        self.last_response: bytes | None = None
        # 响应序号：on_message 递增，receive 消费后记录已消费序号，
        # 使 receive 开始等待之前已到达的响应不会被 clear() 丢掉
        self.response_seq = 0
        self.consumed_seq = 0
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.config.get("client_id", ""))
        if self.config.get("username"):
            self.client.username_pw_set(self.config["username"], self.config.get("password", ""))
        if self.config.get("use_tls"):
            self.client.tls_set()

        def on_message(client: Any, userdata: Any, message: Any) -> None:
            """响应主题回调：记录负载并唤醒等待中的 receive/request。"""
            with self.response_lock:
                self.last_response = bytes(message.payload)
                self.response_seq += 1
            self.response_event.set()

        self.client.on_message = on_message
        try:
            self.client.connect(
                self.config["host"],
                int(self.config.get("port", 1883)),
                keepalive=30,
            )
            self.client.loop_start()
            self.client.subscribe(self.config["response_topic"], qos=int(self.config.get("qos", 1)))
            self.connected = True
        except Exception as exc:
            # 连接半途失败：已启动的 loop 线程与已建立的连接必须回收，否则每次重试都会泄漏
            for cleanup in (self.client.loop_stop, self.client.disconnect):
                try:
                    cleanup()
                except Exception:
                    pass
            raise ProtocolError(f"MQTT 连接失败：{exc}") from exc

    def send(self, data: Any, encoding: str | None = None) -> None:
        """向请求主题发布消息并等待发送完成。"""
        self.connect()
        result = self.client.publish(
            self.config["request_topic"], self.encode_data(data, encoding), qos=int(self.config.get("qos", 1))
        )
        result.wait_for_publish(timeout=float(self.config.get("timeout_ms", 3000)) / 1000)

    def _await_response(self, timeout_ms: int) -> Any:
        """等待未被消费的响应并解码；超时抛 ProtocolError。"""
        with self.response_lock:
            if self.response_seq == self.consumed_seq:
                self.response_event.clear()
        if not self.response_event.wait(timeout_ms / 1000):
            raise ProtocolError("MQTT 响应超时")
        with self.response_lock:
            self.consumed_seq = self.response_seq
            return self.decode_data(self.last_response or b"")

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """等待响应主题消息并解码（发送后、调用 receive 前已到达的响应同样返回）；超时抛 ProtocolError。"""
        self.connect()
        return self._await_response(timeout_ms)

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """先清事件再发送，避免把上一次遗留的响应误当本次应答。"""
        self.connect()
        with self.response_lock:
            self.consumed_seq = self.response_seq
            self.response_event.clear()
        self.send(data, encoding)
        return self._await_response(timeout_ms)

    def close(self) -> None:
        """停止 loop 线程、断开 Broker 并复位连接标记。"""
        if self.connected:
            self.client.loop_stop()
            self.client.disconnect()
        super().close()


class JLinkProtocol(BaseProtocol):
    """SEGGER J-Link（pylink-square）：内存/寄存器读写与复位控制，常用于烧录后校验。"""

    def connect(self) -> None:
        """打开 J-Link、选择调试接口并连接目标芯片；失败抛 ProtocolError。"""
        if self.connected:
            return
        try:
            import pylink
        except ImportError as exc:
            raise ProtocolError("缺少 pylink-square，请执行 uv sync --extra hardware") from exc
        try:
            self.pylink = pylink
            self.device = pylink.JLink()
            try:
                self.device.open(self.config.get("dll_path") or None)
                self.device.set_tif(jlink_interface(pylink, self.config.get("interface", "SWD")))
                self.device.connect(
                    self.config.get("chip_name", "Cortex-M4"),
                    speed=int(self.config.get("speed_khz", 4000)),
                )
            except Exception:
                # 打开后连接失败必须释放句柄，否则重试一次泄漏一个 J-Link 会话
                self.close()
                raise
            self.connected = True
        except Exception as exc:
            raise ProtocolError(f"J-Link 连接失败：{exc}") from exc

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """执行 J-Link 操作：read/write_memory、read/write_register、reset/halt/go。"""
        self.connect()
        try:
            if operation == "read_memory":
                values = self.device.memory_read(_as_int(params["address"]), int(params.get("size", 4)))
                return bytes(values).hex(" ").upper()
            if operation == "write_memory":
                values = params.get("data", [])
                if isinstance(values, str):
                    values = list(bytes.fromhex(values))
                self.device.memory_write(_as_int(params["address"]), values)
                return "OK"
            if operation == "read_register":
                return self.device.register_read(int(params["register"]))
            if operation == "write_register":
                self.device.register_write(int(params["register"]), _as_int(params["value"]))
                return "OK"
            if operation in {"reset", "halt", "go"}:
                getattr(self.device, operation)()
                return "OK"
            raise ProtocolError(f"不支持的 J-Link 操作：{operation}")
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(f"J-Link 操作失败：{exc}") from exc

    def close(self) -> None:
        """断开 J-Link 并复位连接标记；打开后未连接成功的句柄同样需要关闭。"""
        device, self.device = getattr(self, "device", None), None
        if device is not None:
            try:
                device.close()
            except Exception:
                pass
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """连接目标芯片并读取 Core ID 验证通讯。"""
        self.connect()
        return {"ok": True, "message": f"J-Link 已连接，Core ID: {self.device.core_id()}"}


class CarveraProtocol(BaseProtocol):
    """Carvera/Makera 雕刻机（规约 V0.16）：0x8668 帧 + 文本指令。

    传输层由 config.transport 选择：simulator（内置设备仿真，无依赖）、
    serial（USB 串口，需 pyserial）、tcp（WiFi，设备经 UDP 3333 广播自身地址与端口）。
    - request("?") / request("diagnose") 返回解析后的状态/诊断字典；
      version、sn-get 等查询返回 0x90 响应文本；ls/wlan/mkdir/rm/mv 聚合
      0x83/0x84/0x85 多帧应答返回信息行列表；
    - execute 覆盖规约 2.3~2.7 全部指令：状态/诊断/版本/型号/SN/时间查询、
      加工控制（play/suspend/resume/abort/estop/hold/unlock/reset/home）、
      坐标与原点（set_work_position/set_work_origin/probe_work_origin/jog）、
      刀具（change_tool/drop_tool/calibrate_tool/set_tool_number）、
      激光（laser_enter/laser_exit/laser_test_enter/laser_test_exit/set_laser_power）、
      倍率与辅助开关（set_feed_override/set_spindle_override/set_aux_mode/
      spindle_on/spindle_fan_on/vacuum_on/light_on/air_blow_on/ext_out_on 等）、
      探测与调平（clear_leveling/do_margin/do_zprobe/do_leveling/goto/config_and_run）、
      目录管理、WiFi 配网、Config 参数（config_set/config_get/config_restore/
      config_default）、延时录像（timelapse_on/timelapse_off）、
      当前加工文件查询（0xB7）、文件上传/下载（0xB0~0xB6）、UDP 发现设备；
    - CRC16 变体由 config.crc16_variant 选择（已联机核对固件 1.0.9 为 XMODEM，默认 xmodem）。
    - 线程安全：request/send/receive/execute 全程持有设备互斥锁（_io_guard），
      状态轮询与指令执行并发时不会互相吞掉响应帧；锁等待超时按“设备正忙”报错。
    """

    #: 以 0x83/0x84/0x85 多帧应答的“收集模式”指令首词（列目录、目录管理、配网）
    COLLECT_COMMANDS = {"ls", "mkdir", "rm", "mv", "wlan"}

    #: 设备互斥锁的获取超时（秒）：超时说明有长操作（如文件传输）正在执行
    IO_LOCK_TIMEOUT_S = 10.0

    def __init__(self, config: dict[str, Any]):
        """保存配置并创建设备互斥锁（一问一答协议，防止并发等待方互相吞掉响应帧）。"""
        super().__init__(config)
        # 一问一答协议：状态轮询与指令执行并发时，响应帧会被并发的等待方互相吞掉
        # （查询指令拿到状态报文）。所有公开 I/O 入口必须经 _io_guard 整段互斥。
        self._io_lock = threading.RLock()

    #: 无参数的固定指令操作（规约 2.3/2.4/2.7）：操作名 → 下行指令文本
    FIXED_COMMANDS = {
        "unlock": "$X",
        "home": "$H",
        "reset": "reset",
        "clear_leveling": "M370",
        "drop_tool": "M6T-1",
        "calibrate_tool": "M491",
        "laser_enter": "M321",
        "laser_exit": "M322",
        "laser_test_enter": "M323",
        "laser_test_exit": "M324",
        "probe_pair": "M471",
        "probe_laser_on": "M472",
        "spindle_off": "M5",
        "spindle_fan_off": "M812",
        "vacuum_off": "M802",
        "light_on": "M821",
        "light_off": "M822",
        "air_blow_on": "M7",
        "air_blow_off": "M9",
        "tool_sensor_power_on": "M831",
        "tool_sensor_power_off": "M832",
        "wp_change_power_on": "M841",
        "wp_change_power_off": "M842",
        "ext_out_off": "M852",
        "beep_on": "M861",
        "beep_off": "M862",
        "timelapse_on": "M951",
        "timelapse_off": "M952",
        "config_restore": "config-restore",
        "config_default": "config-default",
    }

    def connect(self) -> None:
        """按 transport 创建传输层（仿真/串口/TCP），并初始化帧解析器与滞留帧队列。"""
        if self.connected:
            return
        transport = self.config.get("transport", "simulator")
        try:
            if transport == "simulator":
                self._io: Any = _CarveraSimIO(self.config)
            elif transport == "serial":
                self._io = _CarveraSerialIO(self.config)
            elif transport == "tcp":
                self._io = _CarveraTcpIO(self.config)
            else:
                raise ProtocolError(f"未知的 Carvera 连接方式：{transport}")
        except ProtocolError as exc:
            log_comm("ERR", f"连接失败（{transport}）：{exc}")
            raise
        self._variant = str(self.config.get("crc16_variant", "xmodem"))
        self._parser = FrameParser(self._variant)
        self._pending: list[CarveraFrame] = []
        self._dropped_seen = 0
        self.connected = True
        endpoint = {
            "simulator": "内置仿真",
            "serial": f"串口 {self.config.get('port', '')}@{self.config.get('baudrate', '')}",
            "tcp": f"TCP {self.config.get('host', '')}:{self.config.get('tcp_port', '')}",
        }.get(transport, transport)
        log_comm("EVT", f"连接建立：{endpoint}，CRC16 变体={self._variant}")

    #: 上行帧类型 → 日志显示名
    _FRAME_NAMES = {
        PTYPE_STATUS_RES: "状态", PTYPE_DIAG_RES: "诊断", PTYPE_LOAD_INFO: "信息行",
        PTYPE_LOAD_FINISH: "收集结束", PTYPE_LOAD_ERROR: "错误", PTYPE_NORMAL_INFO: "信息",
        PTYPE_ALARM_INFO: "告警", PTYPE_FIRM_VER: "固件版本", PTYPE_FILE_START: "传输开始",
        PTYPE_FILE_VIEW: "文件摘要", PTYPE_FILE_DATA: "数据帧", PTYPE_FILE_END: "传输结束",
        PTYPE_FILE_CAN: "传输取消", PTYPE_FILE_RETRY: "重传请求", PTYPE_FILE_QUERY: "加工文件查询",
    }

    def _tx(self, frame: bytes, note: str) -> None:
        """发送一帧并记录通讯日志（数据帧等大流量帧由调用方决定是否记录）。"""
        log_comm("TX", note, frame.hex(" "))
        self._io.write(frame)

    def _log_rx(self, frame: CarveraFrame) -> None:
        """记录一条上行帧：类型名 + 文本摘要；短负载附 hex 便于核对字节序/CRC。"""
        name = self._FRAME_NAMES.get(frame.type, "未知")
        summary = frame.text[:120] if frame.payload else ""
        detail = frame.payload.hex(" ") if 0 < len(frame.payload) <= 32 else ""
        log_comm("RX", f"0x{frame.type:02X} {name}  {summary}".rstrip(), detail)

    @contextmanager
    def _io_guard(self) -> Iterator[None]:
        """设备访问互斥：整个“发送→收齐响应”过程持有锁，超时按设备忙报错。"""
        if not self._io_lock.acquire(timeout=self.IO_LOCK_TIMEOUT_S):
            raise ProtocolError("设备正忙：上一条指令尚未执行完，请稍后重试")
        try:
            yield
        finally:
            self._io_lock.release()

    def _drain_stale_frames(self) -> None:
        """发送前丢弃滞留帧（上一指令超时后的迟到响应等），避免被当作本指令的响应。"""
        self._pending.clear()
        while True:
            data = self._io.read(0.02)
            if not data:
                return
            for frame in self._parser.feed(data):
                name = self._FRAME_NAMES.get(frame.type, "未知")
                log_comm("EVT", f"丢弃滞留帧 0x{frame.type:02X} {name}  {frame.text[:60]}".rstrip())

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """下发指令并等待响应：? / diagnose 返回解析字典，其余返回 0x90 响应文本。

        ls/mkdir/rm/mv/wlan 为收集模式：聚合 0x83 信息行直到 0x84 结束（0x85 抛错）。
        等待期间收到 0x91 告警帧按设备异常抛出（规约要求客户端弹窗提醒用户）；
        与本指令无关的状态/诊断帧（滞留或设备主动上送）跳过不消费。
        """
        with self._io_guard():
            return self._request(data, encoding, timeout_ms)

    def _request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000) -> Any:
        """request 的无锁实现：发送指令帧并分派响应（状态/诊断/文本/收集模式）。"""
        self.connect()
        self._drain_stale_frames()
        command = str(data).strip()
        msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
        self._tx(pack_frame(msg_type, command.encode(), self._variant), f"指令 {command}")
        deadline = time.monotonic() + timeout_ms / 1000
        if command.partition(" ")[0] in self.COLLECT_COMMANDS:
            return self._collect_load(deadline)
        while True:
            frame = self._wait_frame(deadline)
            if frame.type == PTYPE_STATUS_RES:
                if command == CMD_STATUS:
                    return parse_status(frame.text)
                continue
            if frame.type == PTYPE_DIAG_RES:
                if command == "diagnose":
                    return parse_diag(frame.text)
                continue
            if frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
            if frame.type == PTYPE_LOAD_ERROR:
                raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")
            if frame.type in {PTYPE_NORMAL_INFO, PTYPE_FIRM_VER}:
                return frame.text
            # 其余帧类型（文件传输等）与当前请求无关，丢弃继续等待

    def _collect_load(self, deadline: float) -> Any:
        """收集模式：聚合 0x83 信息行直到 0x84 结束；0x85 抛错并附带已收信息。"""
        lines: list[str] = []
        while True:
            frame = self._wait_frame(deadline)
            if frame.type == PTYPE_LOAD_INFO:
                lines.append(frame.text)
            elif frame.type == PTYPE_LOAD_FINISH:
                return lines if lines else "OK"
            elif frame.type == PTYPE_LOAD_ERROR:
                # 失败原因由 0x83 信息行携带（规约 2.6 节），0x85 仅表示失败
                detail = lines[-1] if lines else (frame.text or "未知原因")
                raise ProtocolError(f"设备返回错误：{detail}")
            elif frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")

    def send(self, data: Any, encoding: str | None = None) -> None:
        """仅发送不等响应（急停、G 代码流等场景）。"""
        with self._io_guard():
            self.connect()
            command = str(data).strip()
            msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
            self._tx(pack_frame(msg_type, command.encode(), self._variant), f"仅发送 {command}")

    def receive(self, timeout_ms: int = 1000, size: int = 4096) -> Any:
        """等待任意上行帧并按类型解析（用于接收设备主动上送）。"""
        with self._io_guard():
            self.connect()
            frame = self._wait_frame(time.monotonic() + timeout_ms / 1000)
            if frame.type == PTYPE_STATUS_RES:
                return parse_status(frame.text)
            if frame.type == PTYPE_DIAG_RES:
                return parse_diag(frame.text)
            return frame.text

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """结构化设备操作，供测试流程 execute 动作按名调用（全程持有设备互斥锁）。"""
        with self._io_guard():
            return self._execute(operation, params)

    def _execute(self, operation: str, params: dict[str, Any]) -> Any:
        """execute 的无锁实现：把结构化操作映射为规约指令并校验参数范围。"""
        self.connect()
        params_text = json.dumps(params, ensure_ascii=False, default=str)
        log_comm("EVT", f"操作 {operation} {params_text[:80]}")
        timeout = int(params.get("timeout_ms", self.config.get("timeout_ms", 2000)))
        if operation == "status":
            return self.request(CMD_STATUS, timeout_ms=timeout)
        if operation == "diagnose":
            return self.request("diagnose", timeout_ms=timeout)
        if operation in {"version", "model", "sn", "sys_time", "ftype"}:
            command = {"sn": "sn-get", "sys_time": "sys-time"}.get(operation, operation.replace("_", "-"))
            text = self.request(command, timeout_ms=timeout)
            pair = parse_kv_text(str(text))
            return pair[1] if pair else text
        if operation == "model_info":
            return parse_model(str(self.request("model", timeout_ms=timeout)))
        if operation == "sys_time_info":
            return parse_sys_time(str(self.request("sys-time", timeout_ms=timeout)))
        if operation == "play":
            path = str(params.get("path", "")).strip()
            if not path:
                raise ProtocolError("play 操作需要 path 参数（设备上的 G 代码绝对路径）")
            self._upload_local_if_given(params, path, timeout)
            return self.request(f"play {path}", timeout_ms=timeout)
        if operation in {"abort", "suspend", "resume"}:
            return self.request(operation, timeout_ms=timeout)
        if operation == "estop":
            return self.request(CMD_ESTOP, timeout_ms=timeout)
        if operation == "hold":
            return self.request(CMD_HOLD, timeout_ms=timeout)
        if operation == "resume_hold":
            return self.request(CMD_RESUME_HOLD, timeout_ms=timeout)
        if operation in {"set_feed_override", "set_spindle_override"}:
            percent = int(params.get("percent", 100))
            if not 50 <= percent <= 200:
                raise ProtocolError("倍率取值范围为 50~200（规约 M220/M223）")
            command = "M220" if operation == "set_feed_override" else "M223"
            return self.request(f"{command} S{percent}", timeout_ms=timeout)
        if operation == "sync_time":
            return self.request(f"time {int(params.get('timestamp') or time.time())}", timeout_ms=timeout)
        if operation == "list_files":
            path = str(params.get("path", "/sd/gcodes")).strip() or "/sd/gcodes"
            command = f"ls -s {path}" if params.get("detailed", True) else f"ls {path}"
            result = self.request(command, timeout_ms=timeout)
            lines = result if isinstance(result, list) else [result]
            return [parse_list_entry(str(line)) for line in lines]
        if operation in {"mkdir", "remove", "rename"}:
            if operation == "mkdir":
                command = f"mkdir {self._required(params, 'path')}"
            elif operation == "remove":
                command = f"rm {self._required(params, 'path')}"
            else:
                command = f"mv {self._required(params, 'src')} {self._required(params, 'dst')}"
            result = self.request(command, timeout_ms=timeout)
            return result if isinstance(result, str) else "；".join(str(line) for line in result)
        if operation == "wifi_scan":
            result = self.request("wlan -e", timeout_ms=max(timeout, 10000))
            lines = result if isinstance(result, list) else [result]
            # 扫描结果可能在一条报文内以 \n 分隔多个热点
            entries = [seg for line in lines for seg in str(line).split("\n") if seg.strip()]
            return [parse_wifi_entry(line) for line in entries]
        if operation == "wifi_connect":
            ssid = self._required(params, "ssid")
            password = str(params.get("password", "")).strip()
            command = f"wlan {ssid} {password} -e" if password else f"wlan {ssid} -e"
            result = self.request(command, timeout_ms=max(timeout, 15000))
            lines = result if isinstance(result, list) else [result]
            ip = ""
            for line in lines:
                _, sep, tail = str(line).partition("ip:")
                if sep:
                    ip = tail.strip().strip(".")
            return {"message": "；".join(str(line) for line in lines), "ip": ip}
        if operation == "wifi_disconnect":
            result = self.request("wlan -d disconnect", timeout_ms=timeout)
            return result if isinstance(result, str) else "；".join(str(line) for line in result)
        # ---- 规约 2.3/2.4/2.7：运动、刀具、激光、辅助开关、探测调平与 Config 指令 ----
        if operation in self.FIXED_COMMANDS:
            return self.request(self.FIXED_COMMANDS[operation], timeout_ms=timeout)
        if operation == "set_work_position":  # G10L20P0<axis><value>（菜单 X=0 / Set X，规约 2.4-8~16）
            return self.request(f"G10L20P0{self._axis(params)}{self._num(params, 'value')}", timeout_ms=timeout)
        if operation == "set_work_origin":  # G10L2P0X<x>Y<y>（Set work origin，规约 2.4-23）
            return self.request(f"G10L2P0X{self._num(params, 'x')}Y{self._num(params, 'y')}", timeout_ms=timeout)
        if operation == "probe_work_origin":  # M495.3 H<h> D<d>（Set By XYZ probe，规约 2.4-23）
            command = f"M495.3 H{self._num(params, 'probe_height')} D{self._num(params, 'tool_diameter')}"
            return self.request(command, timeout_ms=timeout)
        if operation == "jog":  # G91G0<axis><±n>（手动控制点动，规约 2.4-22）
            if float(self._num(params, "distance")) == 0:
                raise ProtocolError("jog 的 distance 不能为 0")
            return self.request(f"G91G0{self._axis(params)}{self._num(params, 'distance')}", timeout_ms=timeout)
        if operation == "set_aux_mode":  # M331/M332(.1/.2/.4)（自动外部输出/吹气/清理平台/静电清除，规约 2.4-18）
            feature = str(params.get("feature", "extout")).strip()
            suffix = {"vacuum": "", "extout": "", "blow": ".1", "bed_clean": ".2", "esd": ".4"}.get(feature)
            if suffix is None:
                raise ProtocolError("feature 仅支持 vacuum/extout/blow/bed_clean/esd")
            enabled = bool(params.get("enabled", True))
            return self.request(f"M33{1 if enabled else 2}{suffix}", timeout_ms=timeout)
        if operation == "change_tool":  # M6T<n>（T0 探针、T8888 激光、T9999 3D 探针、T-1 卸刀，规约 2.4-19）
            tool = int(params.get("tool", -999))
            if tool not in {-1, 8888, 9999} and not 0 <= tool <= 1000:
                raise ProtocolError("tool 取值范围为 0~1000，或 8888（激光）/9999（3D 探针）/-1（卸刀）")
            return self.request(f"M6T{tool}", timeout_ms=timeout)
        if operation == "set_tool_number":  # M493.2T<n>（指定当前刀具号）
            tool = int(params.get("tool", -1))
            if not 0 <= tool <= 1000:
                raise ProtocolError("tool 取值范围为 0~1000")
            return self.request(f"M493.2T{tool}", timeout_ms=timeout)
        if operation == "set_laser_power":  # M325 S<n>（激光输出比率 10~100，规约 2.4-20）
            percent = int(params.get("percent", 100))
            if not 10 <= percent <= 100:
                raise ProtocolError("激光输出比率取值范围为 10~100（规约 M325）")
            return self.request(f"M325 S{percent}", timeout_ms=timeout)
        if operation == "spindle_on":  # M3 S<n>（主轴转速；激光模式下为激光输出功率 0~100，规约 2.4-34）
            rpm = int(params.get("rpm", 0))
            if not 0 <= rpm <= 15000:
                raise ProtocolError("主轴转速取值范围为 0~15000（规约 M3）")
            return self.request(f"M3 S{rpm}", timeout_ms=timeout)
        if operation == "spindle_fan_on":  # M811 S<n>（主轴风扇 20~100）
            percent = int(params.get("percent", 100))
            if not 20 <= percent <= 100:
                raise ProtocolError("主轴风扇取值范围为 20~100（规约 M811）")
            return self.request(f"M811 S{percent}", timeout_ms=timeout)
        if operation == "vacuum_on":  # M801 S<n>（内置集尘/电源风扇 0~100）
            percent = int(params.get("percent", 100))
            if not 0 <= percent <= 100:
                raise ProtocolError("集尘功率取值范围为 0~100（规约 M801）")
            return self.request(f"M801 S{percent}", timeout_ms=timeout)
        if operation == "ext_out_on":  # M851 S<n>（外部输出 0~100）
            percent = int(params.get("percent", 100))
            if not 0 <= percent <= 100:
                raise ProtocolError("外部输出取值范围为 0~100（规约 M851）")
            return self.request(f"M851 S{percent}", timeout_ms=timeout)
        if operation == "do_margin":  # M495 X<x>Y<y>P1 / C<i>D<j>（Do Margin，规约 2.4-23）
            command = f"M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}"
            command += f"C{self._num(params, 'xmax')}D{self._num(params, 'ymax')}" if params.get("scan_margin") else "P1"
            return self.request(command, timeout_ms=timeout)
        if operation == "do_zprobe":  # M495 X<x>Y<y>O<i>F<j>（Config and Do ZProbe，规约 2.4-25）
            command = (f"M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}"
                       f"O{self._num(params, 'probe_x')}F{self._num(params, 'probe_y')}")
            return self.request(command, timeout_ms=timeout)
        if operation == "do_leveling":  # M495 X<x>Y<y>O0F0A<a>B<b>I<i>J<j>H<h>（规约 2.4-26）
            return self.request(self._leveling_command(params, buffered=False), timeout_ms=timeout)
        if operation == "goto":  # M496.1~.5（Goto 菜单，规约 2.4-27）
            target = str(params.get("target", "")).strip()
            fixed = {"clearance": "M496.1", "work_origin": "M496.2", "anchor1": "M496.3", "anchor2": "M496.4"}
            if target in fixed:
                return self.request(fixed[target], timeout_ms=timeout)
            if target == "path_origin":
                return self.request(f"M496.5 X{self._num(params, 'x')}Y{self._num(params, 'y')}", timeout_ms=timeout)
            raise ProtocolError("target 仅支持 clearance/work_origin/anchor1/anchor2/path_origin")
        if operation == "config_and_run":  # buffer … + play（Config and Run，规约 2.4-24、3.5）
            path = self._required(params, "path")
            self._upload_local_if_given(params, path, timeout)
            if params.get("leveling"):
                buffer = self._leveling_command(params, buffered=True)
            elif params.get("z_probe"):
                buffer = (f"buffer M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}"
                          f"O{self._num(params, 'probe_x')}F{self._num(params, 'probe_y')}")
            elif params.get("scan_margin"):
                buffer = (f"buffer M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}"
                          f"C{self._num(params, 'xmax')}D{self._num(params, 'ymax')}")
            else:
                buffer = f"buffer M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}P1"
            self.request(buffer, timeout_ms=timeout)
            return self.request(f"play {path}", timeout_ms=timeout)
        if operation == "query_time":  # time（不带参数查询机器当前时间，规约 2.4-29）
            text = str(self.request("time", timeout_ms=timeout))
            pair = parse_kv_text(text)
            return pair[1] if pair else text
        if operation == "config_set":  # config-set sd <key> <value>（规约 2.7-1）
            command = f"config-set sd {self._required(params, 'key')} {self._required(params, 'value')}"
            return self.request(command, timeout_ms=timeout)
        if operation == "config_get":  # config-get sd <key>（规约 2.7-2）
            text = str(self.request(f"config-get sd {self._required(params, 'key')}", timeout_ms=timeout))
            pair = parse_kv_text(text)
            return pair[1] if pair else text
        if operation == "playing_file":
            return self._playing_file(timeout)
        if operation == "download_file":
            return self._download_file(params, timeout)
        if operation == "upload_file":
            return self._upload_file(params, timeout)
        if operation == "discover":
            return self._discover(params)
        if operation == "raw":
            command = str(params.get("command", "")).strip()
            if not command:
                raise ProtocolError("raw 操作需要 command 参数")
            return self.request(command, timeout_ms=timeout)
        raise ProtocolError(f"不支持的 Carvera 操作：{operation}")

    @staticmethod
    def _required(params: dict[str, Any], key: str) -> str:
        """取必填字符串参数；缺失或空白抛 ProtocolError。"""
        value = str(params.get(key, "")).strip()
        if not value:
            raise ProtocolError(f"缺少参数：{key}")
        return value

    @staticmethod
    def _axis(params: dict[str, Any]) -> str:
        """取轴参数并校验为 X/Y/Z/A。"""
        axis = str(params.get("axis", "")).strip().upper()
        if axis not in {"X", "Y", "Z", "A"}:
            raise ProtocolError("axis 仅支持 X/Y/Z/A")
        return axis

    @staticmethod
    def _num(params: dict[str, Any], key: str) -> str:
        """数值参数格式化为指令文本（拒绝布尔与非数字），如 144.412 → ``144.412``。"""
        value = params.get(key)
        if isinstance(value, bool):
            raise ProtocolError(f"参数 {key} 必须是数字")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ProtocolError(f"参数 {key} 必须是数字") from None
        return f"{number:g}"

    def _leveling_command(self, params: dict[str, Any], buffered: bool) -> str:
        """拼装 M495 自动调平指令（规约 2.4-24/26）；buffered 时加 buffer 前缀（Config and Run）。"""
        command = (f"M495 X{self._num(params, 'x')}Y{self._num(params, 'y')}O0F0"
                   f"A{self._num(params, 'width')}B{self._num(params, 'height')}"
                   f"I{self._num(params, 'x_points')}J{self._num(params, 'y_points')}"
                   f"H{self._num(params, 'clearance')}")
        return f"buffer {command}" if buffered else command

    def _upload_local_if_given(self, params: dict[str, Any], device_path: str, timeout_ms: int) -> None:
        """play/config_and_run 的可选 local_path：给了本地文件就先上传到设备目标路径再执行。"""
        local_path = str(params.get("local_path", "")).strip()
        if local_path:
            self._upload_file({"local_path": local_path, "path": device_path}, timeout_ms)

    def _expect_frame(self, accepted: set[int], deadline: float) -> CarveraFrame:
        """等待指定类型的帧；告警(0x91)/错误(0x85)帧直接抛错，无关帧跳过。"""
        while True:
            frame = self._wait_frame(deadline)
            if frame.type in accepted:
                return frame
            if frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
            if frame.type == PTYPE_LOAD_ERROR:
                raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")

    def _playing_file(self, timeout_ms: int) -> dict[str, Any]:
        """0xB7 查询当前加工文件：应答数据为 ``绝对路径|MD5``（规约 0.1/3.2 节）。"""
        self._tx(pack_frame(PTYPE_FILE_QUERY, b"", self._variant), "查询当前加工文件（0xB7）")
        frame = self._expect_frame({PTYPE_FILE_QUERY}, time.monotonic() + timeout_ms / 1000)
        path, _, md5 = frame.text.partition("|")
        return {"path": path.strip(), "md5": md5.strip()}

    def _file_frame_size(self) -> int:
        """文件传输帧长：配置优先，否则串口/WiFi 取规约默认值；超出单帧上限的配置直接报错。

        数据帧负载 = 4 字节序号 + 帧数据，长度字段再加类型与 CRC16 共 3 字节。
        """
        configured = int(self.config.get("file_frame_size", 0) or 0)
        max_chunk = FrameParser.MAX_FRAME_LENGTH - 7
        if configured > max_chunk:
            raise ProtocolError(f"file_frame_size 不能超过 {max_chunk} 字节（当前 {configured}）")
        if configured > 0:
            return configured
        if self.config.get("transport", "simulator") == "serial":
            return DEFAULT_FRAME_SIZE_USB
        return DEFAULT_FRAME_SIZE_WIFI

    def _download_file(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """下载设备文件：上位机先请求文件摘要（0xB2），再逐帧请求数据（0xB3），最后回结束帧。"""
        remote_path = self._required(params, "path")
        local_path = Path(self._required(params, "local_path"))
        deadline = time.monotonic() + timeout_ms / 1000
        log_comm("EVT", f"开始下载设备文件 {remote_path}")
        self._tx(pack_frame(PTYPE_CTRL_MULTI, f"download {remote_path}".encode(), self._variant), f"指令 download {remote_path}")
        self._expect_frame({PTYPE_FILE_START}, deadline)
        frame_size = self._file_frame_size()
        self._tx(
            pack_frame(PTYPE_FILE_VIEW, (0).to_bytes(4, "big") + frame_size.to_bytes(2, "big"), self._variant),
            f"请求文件摘要（期望帧长 {frame_size}）",
        )
        view = self._expect_frame({PTYPE_FILE_VIEW}, deadline)
        if len(view.payload) < 6:
            raise ProtocolError(f"文件摘要报文格式错误：{view.payload.hex(' ')}")
        total_frames = int.from_bytes(view.payload[0:4], "big")
        data = bytearray()
        seq = 0
        retries = 0
        while seq < total_frames:
            # 每帧单独计算超时：timeout_ms 是单帧应答上限，而不是整段传输的总预算
            deadline = time.monotonic() + timeout_ms / 1000
            self._io.write(pack_frame(PTYPE_FILE_DATA, seq.to_bytes(4, "big"), self._variant))
            frame = self._expect_frame({PTYPE_FILE_DATA, PTYPE_FILE_CAN, PTYPE_FILE_RETRY}, deadline)
            if frame.type == PTYPE_FILE_CAN:
                raise ProtocolError("设备取消了文件下载")
            got_seq = int.from_bytes(frame.payload[0:4], "big") if len(frame.payload) >= 4 else -1
            if frame.type == PTYPE_FILE_RETRY or got_seq != seq:
                retries += 1
                log_comm("ERR", f"下载第 {seq} 帧重传（第 {retries} 次）")
                if retries > 10:
                    raise ProtocolError(f"文件下载重传次数过多（第 {seq} 帧）")
                self._tx(pack_frame(PTYPE_FILE_RETRY, b"", self._variant), f"请求重传第 {seq} 帧")
                continue
            data += frame.payload[4:]
            seq += 1
        self._tx(pack_frame(PTYPE_FILE_END, b"", self._variant), "下载结束帧")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(bytes(data))
        log_comm("EVT", f"下载完成 {remote_path} → {local_path}（{len(data)} 字节，{total_frames} 帧，重传 {retries} 次）")
        return {
            "path": remote_path,
            "local_path": str(local_path),
            "size": len(data),
            "frames": total_frames,
            "md5": hashlib.md5(bytes(data)).hexdigest(),
        }

    def _upload_file(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """上传文件到设备：上位机发送文件摘要（0xB2）后，按设备请求的帧序号逐帧应答（0xB3）。"""
        local_path = Path(self._required(params, "local_path"))
        remote_path = self._required(params, "path")
        try:
            data = local_path.read_bytes()
        except OSError as exc:
            raise ProtocolError(f"本地文件读取失败：{exc}") from exc
        frame_size = self._file_frame_size()
        total_frames = (len(data) + frame_size - 1) // frame_size
        deadline = time.monotonic() + timeout_ms / 1000
        log_comm("EVT", f"开始上传 {local_path} → 设备 {remote_path}（{len(data)} 字节，{total_frames} 帧）")
        self._tx(pack_frame(PTYPE_CTRL_MULTI, f"upload {remote_path}".encode(), self._variant), f"指令 upload {remote_path}")
        self._expect_frame({PTYPE_FILE_START}, deadline)
        self._tx(
            pack_frame(PTYPE_FILE_VIEW, total_frames.to_bytes(4, "big") + frame_size.to_bytes(2, "big"), self._variant),
            f"发送文件摘要（{total_frames} 帧 × {frame_size} 字节）",
        )
        retries = 0
        while True:
            deadline = time.monotonic() + timeout_ms / 1000
            frame = self._expect_frame(
                {PTYPE_FILE_DATA, PTYPE_FILE_RETRY, PTYPE_FILE_END, PTYPE_FILE_CAN}, deadline
            )
            if frame.type == PTYPE_FILE_END:
                break
            if frame.type == PTYPE_FILE_CAN:
                raise ProtocolError("设备取消了文件上传")
            if frame.type == PTYPE_FILE_RETRY:
                retries += 1
                log_comm("ERR", f"上传被请求重传（第 {retries} 次）")
                if retries > 10:
                    raise ProtocolError("文件上传重传次数过多")
            else:
                retries = 0
            seq = int.from_bytes(frame.payload[0:4], "big") if len(frame.payload) >= 4 else 0
            if seq >= total_frames:
                raise ProtocolError(f"设备请求了超出范围的帧序号：{seq}")
            chunk = data[seq * frame_size : (seq + 1) * frame_size]
            self._io.write(pack_frame(PTYPE_FILE_DATA, seq.to_bytes(4, "big") + chunk, self._variant))
        log_comm("EVT", f"上传完成 {remote_path}（{len(data)} 字节，{total_frames} 帧，重传 {retries} 次）")
        return {
            "path": remote_path,
            "local_path": str(local_path),
            "size": len(data),
            "frames": total_frames,
            "md5": hashlib.md5(data).hexdigest(),
        }

    @staticmethod
    def _discover(params: dict[str, Any]) -> list[dict[str, Any]]:
        """监听 UDP 3333 广播发现局域网设备（规约 3.6 节），返回去重后的设备列表。"""
        timeout = int(params.get("timeout_ms", 3000)) / 1000
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            udp_port = int(params.get("udp_port", 3333))
            sock.bind(("", udp_port))
            log_comm("EVT", f"开始监听 UDP {udp_port} 广播发现设备（{int(timeout)} 秒）")
            devices: dict[str, dict[str, Any]] = {}
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    data, addr = sock.recvfrom(2048)
                except (socket.timeout, TimeoutError):
                    break
                text = data.decode("utf-8", errors="replace")
                log_comm("RX", f"UDP 广播 来自 {addr[0]}:{addr[1]}", text.strip()[:120])
                info = parse_udp_broadcast(text)
                if info:
                    devices[info["name"]] = info
            log_comm("EVT", f"发现结束：共 {len(devices)} 台设备" + ("" if devices else "（未收到广播：确认电脑与设备在同一网络，或防火墙放行 UDP）"))
            return list(devices.values())
        finally:
            sock.close()

    def _wait_frame(self, deadline: float) -> CarveraFrame:
        """读字节流并喂给帧解析器，直到凑出完整帧或超时；同批多帧先入队再逐个消费。"""
        while True:
            if self._pending:
                frame = self._pending.pop(0)
                # 文件数据帧流量大不入日志（传输起止与重传另有事件日志）
                if frame.type != PTYPE_FILE_DATA:
                    self._log_rx(frame)
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log_comm("ERR", "等待设备响应超时")
                raise ProtocolError("Carvera 设备响应超时")
            data = self._io.read(max(0.05, min(remaining, 0.2)))
            self._pending.extend(self._parser.feed(data))
            if self._parser.dropped != self._dropped_seen:
                # CRC/帧尾校验失败的丢帧：联机时通常意味着 CRC16 变体选错
                missed = self._parser.dropped - self._dropped_seen
                self._dropped_seen = self._parser.dropped
                log_comm("ERR", f"丢帧 ×{missed}：CRC/帧尾校验失败（当前 CRC16 变体={self._variant}，可尝试切换变体）")

    def close(self) -> None:
        """关闭传输层并复位连接标记。"""
        if self.connected:
            self._io.close()
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """连接设备并查询一次状态验证通讯。"""
        self.connect()
        status = self.request(CMD_STATUS, timeout_ms=int(self.config.get("timeout_ms", 2000)))
        return {"ok": True, "message": f"设备已连接，当前状态：{status['state']}"}


class _CarveraSimIO:
    """仿真传输：写入的下行帧交给 CarveraDeviceSim，响应帧排队等待读取。"""

    def __init__(self, config: dict[str, Any]):
        """初始化仿真设备与帧解析器，清空待读队列。"""
        self.device = CarveraDeviceSim(config)
        self._variant = str(config.get("crc16_variant", "xmodem"))
        self._parser = FrameParser(self._variant)
        self._outbox = bytearray()

    def write(self, data: bytes) -> None:
        """解析下行帧交给仿真设备处理，响应帧打包进入待读队列。"""
        for frame in self._parser.feed(data):
            for response in self.device.handle(frame):
                self._outbox.extend(pack_frame(response.type, response.payload, self._variant))

    def read(self, timeout_s: float) -> bytes:
        """在超时内等待并取出全部待读字节；超时返回空。"""
        deadline = time.monotonic() + timeout_s
        while not self._outbox:
            if time.monotonic() >= deadline:
                return b""
            time.sleep(0.005)
        data = bytes(self._outbox)
        self._outbox.clear()
        return data

    def close(self) -> None:
        """清空待读队列。"""
        self._outbox.clear()


class _CarveraSerialIO:
    """USB 串口传输（pyserial，可选依赖）；句柄被系统重置（USB 重新枚举等）后自动重连。"""

    #: 掉线重连的退避等待（秒），逐次递增
    RECONNECT_DELAYS = (0.5, 1.0, 2.0)

    def __init__(self, config: dict[str, Any]):
        """打开串口；缺少 pyserial 或打开失败抛 ProtocolError。"""
        try:
            import serial
        except ImportError as exc:
            raise ProtocolError("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        self._serial_module = serial
        self._config = config
        self._serial = self._open()

    def _open(self) -> Any:
        """按配置打开串口；失败抛 ProtocolError。"""
        try:
            return self._serial_module.Serial(
                port=self._config["port"],
                baudrate=int(self._config.get("baudrate", 115200)),
                timeout=0.05,
                write_timeout=float(self._config.get("timeout_ms", 2000)) / 1000,
            )
        except Exception as exc:
            raise ProtocolError(f"串口连接失败：{exc}") from exc

    def _reconnect(self, cause: OSError) -> None:
        """句柄失效后丢弃旧连接并按退避策略重开串口；全部失败抛 ProtocolError。"""
        try:
            self._serial.close()
        except Exception:
            pass
        port = self._config.get("port", "")
        log_comm("ERR", f"串口 {port} 通讯中断（{cause}），尝试自动重连…")
        last_error: Exception | None = None
        for delay in self.RECONNECT_DELAYS:
            time.sleep(delay)
            try:
                self._serial = self._open()
                self._serial.reset_input_buffer()
                log_comm("EVT", f"串口 {port} 已自动重连")
                return
            except ProtocolError as exc:
                last_error = exc
        log_comm("ERR", f"串口 {port} 自动重连失败：{last_error}")
        raise ProtocolError(f"串口连接中断且自动重连失败：{last_error}")

    def write(self, data: bytes) -> None:
        """写入全部字节并 flush；句柄失效自动重连后重发一次。"""
        try:
            self._serial.write(data)
            self._serial.flush()
        except OSError as exc:
            self._reconnect(exc)
            self._serial.write(data)
            self._serial.flush()

    def read(self, timeout_s: float) -> bytes:
        """按 timeout_s 读取一段字节；句柄失效自动重连后继续读取。"""
        self._serial.timeout = timeout_s
        try:
            return self._serial.read(4096)
        except OSError as exc:
            self._reconnect(exc)
            self._serial.timeout = timeout_s
            return self._serial.read(4096)

    def close(self) -> None:
        """关闭串口；句柄已被系统销毁时忽略报错。"""
        try:
            self._serial.close()
        except Exception:
            pass


class _CarveraTcpIO:
    """WiFi TCP 传输（设备端口见 UDP 3333 广播，默认 2222）。"""

    def __init__(self, config: dict[str, Any]):
        """建立 TCP 连接；失败抛 ProtocolError。"""
        try:
            self._socket = socket.create_connection(
                (config["host"], int(config.get("tcp_port", 2222))),
                timeout=float(config.get("timeout_ms", 2000)) / 1000,
            )
        except OSError as exc:
            raise ProtocolError(f"TCP 连接失败：{exc}") from exc

    def write(self, data: bytes) -> None:
        """发送全部字节。"""
        self._socket.sendall(data)

    def read(self, timeout_s: float) -> bytes:
        """按 timeout_s 读取一段字节；超时返回空。"""
        self._socket.settimeout(timeout_s)
        try:
            return self._socket.recv(8192)
        except socket.timeout:
            return b""

    def close(self) -> None:
        """关闭套接字。"""
        self._socket.close()


# 协议名 → 驱动类（wifi 复用 TCP 实现）
PROTOCOL_CLASSES = {
    "simulator": SimulatorProtocol,
    "serial": SerialProtocol,
    "can": CanProtocol,
    "tcp": TcpProtocol,
    "wifi": TcpProtocol,
    "modbus": ModbusProtocol,
    "bluetooth": BluetoothProtocol,
    "mqtt": MqttProtocol,
    "jlink": JLinkProtocol,
    "carvera": CarveraProtocol,
}

# 协议名 → 依赖的驱动模块（None 表示无外部依赖），用于“驱动可用”状态展示
DRIVER_MODULES = {
    "simulator": None,
    "serial": "serial",
    "can": "can",
    "tcp": None,
    "wifi": None,
    "modbus": "pymodbus",
    "bluetooth": "bleak",
    "mqtt": "paho",
    "jlink": "pylink",
    "carvera": None,
}


def create_protocol(name: str, config: dict[str, Any]) -> BaseProtocol:
    """按协议名实例化驱动；未知协议抛 ProtocolError。"""
    try:
        return PROTOCOL_CLASSES[name](config)
    except KeyError as exc:
        raise ProtocolError(f"不支持的通讯协议：{name}") from exc


def protocol_catalog() -> list[dict[str, Any]]:
    """通讯配置页的目录数据：字段定义 + 驱动是否可用（按依赖模块能否导入判断）。"""
    catalog = []
    for name, definition in PROTOCOL_DEFINITIONS.items():
        module = DRIVER_MODULES[name]
        catalog.append({
            "name": name,
            **definition,
            "driver_available": module is None or importlib.util.find_spec(module) is not None,
        })
    return catalog
