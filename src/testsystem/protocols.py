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
import math
import os
import re
import select
import socket
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .camera_ws import CameraWsError, fetch_camera_jpeg, jpeg_size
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
    PTYPE_FILE_MD5,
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
    escape_arg,
    frame_type_name,
    log_comm,
    pack_frame,
    parse_config_get,
    parse_diag,
    parse_frame,
    parse_hex_bytes,
    parse_kv_text,
    parse_list_entry,
    parse_model,
    parse_status,
    parse_sys_time,
    parse_udp_broadcast,
    parse_wifi_entry,
    redact_command,
    redact_params,
)
from .config import data_dir
from .data_codec import CODEC_OVERRIDE_KEYS, decode_payload, encode_payload
from .flasher import jlink_interface
from .hostwifi import HostAp, HostWifiError, connect_hotspot, find_network, strongest
from .protocol_definitions import PROTOCOL_DEFINITIONS
from .sad350 import SAD350_OPERATIONS, Sad350Error, Sad350Link
from .serial_ports import describe_serial_error, resolve_carvera_port
from .utils import log_exception, resolve_path


class CommandInterrupted(BaseException):
    """运行/调试中止触发的在途通讯中断：继承 BaseException，避免被协议内部重试的 except Exception 吞掉。"""


_SIM_CAMERA_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5aYVpQYEpRUk//"
    "wAALCAAwAEABAREA/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/9oACAEBAAA/ANJm1nUPEeqWlnrH2OCz8rav2ZJM70yeTz1B/OrH9leIv+ho/wDJCP8Axo/srxF/0NH/AJIR/wCNH9leIv8AoaP/ACQj/wAajt7HXbq2iuIPFW6KZA6N/Z6DKkZB59qk/srxF/0NH/khH/jR/ZXiL/oaP/JCP/Gq6trOn+I9LtLzWPtkF55u5fsyR42JkcjnqR+VWNH/AORu8Q/9u3/os1v0UVneHf8AkW9L/wCvOL/0AVzuv/8ACEf2zcf21/x/fL5v+u/ujH3eOmOlZ3/Ftf8AP2mtyf7N/bnhT7D/AMevkzeT1+55Q29eemOvNWdH/wCRu8Q/9u3/AKLNb9FFZ3h3/kW9L/684v8A0AVW1DUtcgvZIrLw99rgXG2b7ake7gZ+UjIwcj8Kr/2v4l/6FT/yox/4Ul+8sniXwy88XkyslwXj3BtjGMZGR1weM0afbwXXijxHDcwxzRN9l3JIoZT8hPIPvWl/YGi/9AfT/wDwGT/Cj+wNF/6A+n/+Ayf4Uf2Bov8A0B9P/wDAZP8ACqGg6JpEugadLLpVi8j2sTMzW6EsSgyScdaqah4Pae9klsrnT7SBsbYf7Jhk28DPzHk5OT+NV/8AhCbv/oKaf/4JYKsy2MWneIfDVvEkKsBceY0UKxCR/KUFtq8AnFW9H/5G7xD/ANu3/os1v0UVneHf+Rb0v/rzi/8AQBXO6/8A8IR/bNx/bX/H98vm/wCu/ujH3eOmOlZ3/Ftf8/aa3J/s39ueFPsP/Hr5M3k9fueUNvXnpjrzSsus6f4j1S7s9H+2QXnlbW+0pHjYmDweepP5VY/tXxF/0K//AJPx/wCFH9q+Iv8AoV//ACfj/wAKP7V8Rf8AQr/+T8f+FQ2V5r1lZQWkXhljHBGsaltQjyQowM8deKm/tXxF/wBCv/5Px/4Uf2r4i/6Ff/yfj/wquq6zqHiPS7u80f7HBZ+bub7Skmd6YHA56gfnX//Z"
)


def _local_basename(raw_path: str) -> str:
    """跨平台取文件名：Windows 反斜杠和 POSIX 斜杠都能正确取到末段（Linux 跑含 Windows 路径的流程配置也适用）。"""
    return str(raw_path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _bundled_nc_dir() -> Path:
    """随程序分发的内置 NC 目录：PyInstaller 冻结版在 ``_MEIPASS/testsystem/nc``（即程序目录 _internal 下），源码运行用 ``src/data/nc``。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "testsystem" / "nc"
    return Path(__file__).resolve().parents[1] / "data" / "nc"


def _bundled_machine_files_dir() -> Path:
    """随程序分发的机器文件目录（TF 卡源文件与聚合固件包）：冻结版在 ``_MEIPASS/testsystem/machine_files``，源码在仓库根 ``machine_files``。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "testsystem" / "machine_files"
    return Path(__file__).resolve().parents[2] / "machine_files"


def _machine_files_rel(raw_path: str) -> str | None:
    """把 ``machine_files/...``、``A1SATC/...`` 或旧 TFcard 绝对路径归一成 machine_files 下的相对路径。"""
    norm = str(raw_path).strip().replace("\\", "/")
    if "/TFcard/" in norm:
        rel = norm.split("/TFcard/", 1)[1]
    else:
        clean = norm
        while clean.startswith("./"):
            clean = clean[2:]
        if clean.startswith("machine_files/"):
            rel = clean[len("machine_files/"):]
        else:
            m = re.match(r"^(?:[A-Za-z]:/)?(A1SATC|A1S)/(.+)$", clean)
            if not m:
                return None
            rel = f"{m.group(1)}/{m.group(2)}"
    parts = [part for part in rel.split("/") if part]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _resolve_machine_files_path(raw_path: str) -> Path | None:
    """按 machine_files 相对路径找源文件：运行数据目录 machine_files/（现场覆盖）优先，其次程序内置 machine_files。"""
    rel = _machine_files_rel(raw_path)
    if not rel:
        return None
    for root in (Path(data_dir()) / "machine_files", _bundled_machine_files_dir()):
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def _missing_windows_drive(raw_path: str) -> bool:
    """形如 X:/ 或 X:\\ 的 Windows 盘符路径：在 Windows 上判断该盘是否存在；在非 Windows 系统上视为不存在该盘。"""
    m = re.match(r"^\s*([A-Za-z]):[\\/]", str(raw_path))
    if not m:
        return False
    if sys.platform != "win32":
        return True
    return not Path(f"{m.group(1).upper()}:/").exists()


class ProtocolError(RuntimeError):
    """协议连接/收发/操作失败（消息面向用户，可直接展示在测试项与提示中）。"""


#: wait_for 支持的比较操作符（与流程断言操作符同一套命名）
_WAIT_OPERATORS = frozenset({
    "equals", "not_equals", "contains", "not_contains",
    "gt", "gte", "lt", "lte", "between", "truthy", "exists",
})

#: get wp 地址回读行：新固件 Probe Addr:[%u]；旧固件异步推送行 WP power: [3.61v], addr: [%u]
_PROBE_ADDRESS_RE = re.compile(r"(?:Probe\s+Addr|addr)\s*:\s*\[(\d+)\]", re.IGNORECASE)
#: M471 配对结果异步行（P 行触发）：WP PAIR SUCCESS! / WP PAIR TIMEOUT!
_PAIR_RESULT_RE = re.compile(r"WP\s+PAIR\s+(?:SUCCESS|TIMEOUT)\b", re.IGNORECASE)
#: SerialConsole2 充电滞环提示：仅在开关由关转开 / 由开转关时打印
_WP_CHARGE_AUTO_RE = re.compile(
    r"^WP\s+voltage:\s*\[[^\]]*\]\s*,\s*(start|end)\s+charging\b", re.IGNORECASE
)

#: 本机进程内的 M471 配对互斥：配对窗口互不重叠，避免接收端把隔壁工位正在配对的探针抓走。
#: 只覆盖同一终端（跨终端是两台各自接机的机器，距离远，靠流程里的配对后按压验证兜底）。
_probe_pairing_lock = threading.Lock()


def _parse_probe_address(text: Any) -> int | None:
    """从 get wp 应答文本里提取无线探针地址（兼容新旧固件两种行格式）。"""
    match = _PROBE_ADDRESS_RE.search(str(text or ""))
    return int(match.group(1)) if match else None


def _coerce_wait_expected(value: Any) -> Any:
    """把 UI/JSON 里可能以文本保存的期望值转成合适的类型（数字、[下限, 下限]、布尔）。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    if text.startswith(("[", "{", '"')):
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return value
    if "," in text:
        parts = [part.strip() for part in text.split(",")]
        if parts and all(re.fullmatch(r"-?\d+(?:\.\d+)?", part) for part in parts):
            return [float(part) if "." in part else int(part) for part in parts]
        return value
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", text):
        return float(text)
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    return value


def _wait_match(actual: Any, operator: str, expected: Any) -> bool:
    """判断设备当前值是否满足等待条件（数值近似相等、区间、文本包含等）。"""
    if operator in {"equals", "not_equals"}:
        # 数值字段允许期望值以 UI 文本保存（"1" 与 1 等价）；文本字段保留原文比较，
        # 不要把文本 "1" 强制转成数字后再去和字符串比较（那样永远不相等）。
        actual_number = isinstance(actual, (int, float)) and not isinstance(actual, bool)
        if actual_number:
            coerced = _coerce_wait_expected(expected)
            if isinstance(coerced, (int, float)) and not isinstance(coerced, bool):
                equal = math.isclose(float(actual), float(coerced), rel_tol=1e-9, abs_tol=1e-12)
            else:
                equal = actual == expected
        elif isinstance(actual, bool):
            equal = actual == _coerce_wait_expected(expected)
        else:
            equal = actual == expected
        return equal if operator == "equals" else not equal
    if operator in {"contains", "not_contains"}:
        # contains/not_contains 是文本（或容器）包含判断：期望值保持用户输入原文，
        # 不能把 "1" 先转成整数 1 再 `1 in "<Idle|...>"`（TypeError 被吞成 False）。
        if isinstance(actual, str):
            if expected is None:
                found = False
            elif isinstance(expected, str):
                found = expected in actual
            else:
                found = str(expected) in actual
        else:
            raw_expected = expected
            coerced = _coerce_wait_expected(expected)
            try:
                found = raw_expected in actual or coerced in actual
            except TypeError:
                found = False
        return found if operator == "contains" else not found
    if operator in {"gt", "gte", "lt", "lte", "between"}:
        expected = _coerce_wait_expected(expected)
        try:
            number = float(actual)
            if operator == "between":
                return (
                    isinstance(expected, (list, tuple)) and len(expected) == 2
                    and float(expected[0]) <= number <= float(expected[1])
                )
            target = float(expected)
        except (TypeError, ValueError, OverflowError):
            return False
        return {
            "gt": number > target,
            "gte": number >= target,
            "lt": number < target,
            "lte": number <= target,
        }[operator]
    if operator == "truthy":
        return bool(actual)
    if operator == "exists":
        return actual is not None and actual != ""
    return False


#: 打开串口失败且错误文本含这些关键词时，提示串口可能被别的连接占用
SERIAL_BUSY_MARKERS = ("permission", "access is denied", "access denied", "拒绝访问", "being used by another process")


def serial_open_error(exc: Exception, config: dict[str, Any]) -> str:
    """串口打开失败的报错文本：被占用时附上可能占着它的是谁、该怎么办。"""
    message = f"串口连接失败：{exc}"
    if any(marker in str(exc).lower() for marker in SERIAL_BUSY_MARKERS):
        message += (
            f"（串口 {config.get('port', '')} 可能被其他程序占用：手动控制页、老化通道、生产测试或串口助手，请先断开）"
        )
    return message


def _merged_config(config: dict[str, Any], options: dict[str, Any] | None) -> dict[str, Any]:
    """把动作级覆盖项（只取编解码键）合并到协议配置之上；没有覆盖项时原样返回配置。

    options 由测试项的动作传入（见 executor._execute_actions），除了编解码键还可能带
    CAN ID 等协议专属项，那些由各协议类自行读取，不参与这里的合并。
    """
    if not options:
        return config
    overrides = {key: value for key, value in options.items() if key in CODEC_OVERRIDE_KEYS}
    return {**config, **overrides} if overrides else config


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


#: 非阻塞串口的轮询间隔（秒）：响应到达后最多再等这么久就被读走
SERIAL_POLL_INTERVAL_S = 0.002
#: 串口一帧的默认判定间隔（毫秒）：收到数据后线上连续这么久没有新字节即认为一帧结束
#: （要大于 USB 转串口的批量上报间隔，常见为 1~16 ms，分几次到达的同一条应答才不会被截断）
DEFAULT_SERIAL_IDLE_GAP_MS = 30


def _read_serial(
    serial: Any, timeout_s: float, size: int = 4096, collect_all: bool = False, idle_gap_s: float | None = None
) -> bytes:
    """从非阻塞（timeout=0）串口读取数据；读超时在 Python 侧轮询实现，超时返回 b""。

    collect_all=False：返回 timeout_s 内到达的第一批字节（调用方按帧自行续读）；
    collect_all=True：持续读到累计 size 字节或超时（即“至多 size 字节”的阻塞读语义）。
    idle_gap_s：收到数据后，线上连续这么久没有新字节就认为一帧结束，立即返回（不再等满超时）；
    需与 collect_all=True 搭配，用于“把一帧完整读回来”：分几次到达的同一条应答不会被截断。

    不给 serial.timeout 赋值来实现超时：Windows 上 pyserial 的 timeout 赋值会触发 SetCommState，
    FTDI 驱动（联机实测 2.12.36.20）会把刚写入、尚未发完的字节丢弃——请求根本没发到设备，
    设备自然不应答（Carvera COM5 联机实测约 2/3 的请求因此丢失）。
    """
    deadline = time.monotonic() + timeout_s
    data = bytearray()
    last_arrival = 0.0
    while True:
        chunk = serial.read(size - len(data))
        if chunk:
            data += chunk
            last_arrival = time.monotonic()
            if not collect_all or len(data) >= size:
                return bytes(data)
        elif data and idle_gap_s is not None and time.monotonic() - last_arrival >= idle_gap_s:
            return bytes(data)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return bytes(data)
        time.sleep(min(SERIAL_POLL_INTERVAL_S, remaining))


def _serial_idle_gap_s(config: dict[str, Any]) -> float:
    """串口“帧间隔”配置（毫秒）转秒；填了非数字时给出明确的配置错误。"""
    try:
        return max(0.0, float(config.get("idle_gap_ms", DEFAULT_SERIAL_IDLE_GAP_MS)) / 1000)
    except (TypeError, ValueError) as exc:
        raise ProtocolError("串口配置“帧间隔（idle_gap_ms）”无效，请填写毫秒数") from exc


class BaseProtocol:
    """协议基类：持有连接配置，默认实现“连接占位 + request=send+receive”。

    子类按需覆盖 connect/send/receive/execute；不支持的动作抛出 ProtocolError，
    编译期无法知道协议能力，运行期以明确错误暴露配置问题。
    """

    def __init__(self, config: dict[str, Any]):
        """保存连接配置；connected 标记当前是否已建立连接。"""
        self.config = config
        self.connected = False
        #: 长操作（文件传输、固件升级）的进度回调 ``(percent, message)``；默认不挂，由执行器 / 手动会话按需设置
        self._progress_reporter: Callable[[int, str], None] | None = None

    def set_progress_reporter(self, reporter: Callable[[int, str], None] | None) -> None:
        """挂上长操作的进度回调（传 None 摘掉）：percent 为 0~100，message 为阶段说明（如「已发送 12/80 帧」）。"""
        self._progress_reporter = reporter

    def report_progress(self, percent: int, message: str) -> None:
        """上报一次进度：没挂回调时什么都不做；回调自己出错也不会打断正在进行的设备操作。"""
        reporter = self._progress_reporter
        if reporter is None:
            return
        try:
            reporter(max(0, min(100, int(percent))), message)
        except Exception:  # noqa: BLE001 - 进度只是给人看的，不能反过来打断设备操作
            pass

    def interrupt(self, send_abort: bool = True) -> None:
        """可选中止钩子：打断本连接的在途等待并按需下发设备停机；默认无操作。"""

    def begin_cleanup(self) -> None:
        """可选收尾保护钩子：清理动作执行期间忽略中止取消标记；默认无操作。"""

    def end_cleanup(self) -> None:
        """退出收尾保护钩子；默认无操作。"""

    def connect(self) -> None:
        """建立连接；基类仅置位标记，子类覆盖为真实连接。"""
        self.connected = True

    def close(self) -> None:
        """关闭连接并复位标记；子类覆盖时在末尾调用 super().close()。"""
        self.connected = False

    def encode_data(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> bytes:
        """按协议配置编码下发数据（encoding 为 v1 动作里的旧版覆盖项；options 为动作级覆盖项，优先于配置）。"""
        return encode_payload(data, _merged_config(self.config, options), encoding)

    def decode_data(self, data: bytes, response_format: str | None = None, options: dict[str, Any] | None = None) -> Any:
        """按协议配置解析响应字节为断言可用的值；options 为动作级覆盖项（类型/字节序/偏移/缩放等）。"""
        return decode_payload(data, _merged_config(self.config, options), response_format)

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """发送数据（不等响应）；基类默认不支持，子类按需覆盖。"""
        raise ProtocolError("当前协议不支持 send 动作")

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """接收一条响应；基类默认不支持，子类按需覆盖。"""
        raise ProtocolError("当前协议不支持 receive 动作")

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000, options: dict[str, Any] | None = None) -> Any:
        """一问一答：默认实现为 send + receive，options 同时作用于两端（下发键与响应键互不重叠）。

        没有覆盖项时按旧参数形式调用 send / receive，兼容未加 options 形参的旧版子类。
        """
        if not options:
            self.send(data, encoding)
            return self.receive(timeout_ms=timeout_ms)
        self.send(data, encoding, options)
        return self.receive(timeout_ms=timeout_ms, options=options)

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

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000, options: dict[str, Any] | None = None) -> Any:
        """按“请求响应映射 → 内置 AT 应答 → 回显/默认响应”的顺序生成应答，可模拟设备延迟。

        options 仅为与真实协议保持同一签名，仿真器不使用。
        """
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

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """仿真发送：仅确保处于连接状态。"""
        self.connect()

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """仿真接收：返回配置的默认响应。"""
        return self.config.get("default_response", "OK")

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """仿真操作：从 values 映射取结果，缺省返回 OK。"""
        return self.config.get("values", {}).get(operation, "OK")


class SerialProtocol(BaseProtocol):
    """串口（pyserial）：RS-232 / USB 转串口设备；句柄被系统重置（USB 重新枚举等）后自动重连。"""

    #: 掉线重连的退避等待（秒），累计约 25.5s，覆盖 USB 转串口拔插/重启后较慢的重新枚举
    RECONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 5.0, 5.0)

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.client: Any = None

    def connect(self) -> None:
        """打开串口（端口/波特率等取自配置）；失败抛 ProtocolError（被占用时附处理提示）。"""
        if self.connected and self.client is not None:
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
                # 非阻塞打开：读超时由 _read_serial 轮询实现（见该函数说明）
                timeout=0,
                write_timeout=float(self.config.get("timeout_ms", 1500)) / 1000,
            )
            self.connected = True
        except Exception as exc:
            raise ProtocolError(serial_open_error(exc, self.config)) from exc

    def _reconnect(self) -> None:
        """句柄失效后丢弃旧连接并按退避策略重开串口；全部失败抛 ProtocolError。"""
        self.connected = False
        old, self.client = self.client, None
        if old is not None:
            try:
                old.close()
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

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """编码后写入串口并 flush；句柄失效自动重连后重发一次。"""
        self.connect()
        payload = self.encode_data(data, encoding, options)
        if self.client is None:
            self._reconnect()
        client = self.client
        if client is None:
            raise ProtocolError(f"串口 {self.config.get('port', '')} 连接未恢复，无法发送")
        try:
            client.write(payload)
            client.flush()
        except OSError as exc:
            self._reconnect()
            retry = self.client
            if retry is None:
                raise ProtocolError(f"串口 {self.config.get('port', '')} 重连后句柄仍为空") from exc
            try:
                retry.write(payload)
                retry.flush()
            except OSError as retry_exc:
                raise ProtocolError(f"串口 {self.config.get('port', '')} 发送失败（重连后仍异常）：{retry_exc}") from retry_exc

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """读回一条完整应答（至多 size 字节）并解码；句柄失效自动重连后继续读取。

        应答分几次到达也要读齐：收到数据后线上安静超过 idle_gap_ms 即认为一帧结束，立即返回；
        不能等满 timeout_ms——否则一次接收就耗尽测试项的剩余时限，后面的断言必然超时。
        """
        self.connect()
        gap = _serial_idle_gap_s(self.config)
        if self.client is None:
            self._reconnect()
        client = self.client
        if client is None:
            raise ProtocolError(f"串口 {self.config.get('port', '')} 连接未恢复，无法读取")
        try:
            data = _read_serial(client, timeout_ms / 1000, size, collect_all=True, idle_gap_s=gap)
        except OSError as exc:
            self._reconnect()
            retry = self.client
            if retry is None:
                raise ProtocolError(f"串口 {self.config.get('port', '')} 重连后句柄仍为空") from exc
            try:
                data = _read_serial(retry, timeout_ms / 1000, size, collect_all=True, idle_gap_s=gap)
            except OSError as retry_exc:
                raise ProtocolError(f"串口 {self.config.get('port', '')} 读取失败（重连后仍异常）：{retry_exc}") from retry_exc
        return self.decode_data(data, None, options)

    def close(self) -> None:
        """关闭串口并复位连接标记；句柄已被系统销毁时忽略报错。"""
        client, self.client = self.client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """打开串口验证可用性。"""
        self.connect()
        return {"ok": True, "message": f"串口 {self.config['port']} 已打开"}


class TcpProtocol(BaseProtocol):
    """TCP 客户端：文本指令或可配置的二进制数据；WiFi 协议复用本实现。

    连接断了不用重建协议对象，下一次收发会自动重连：
    - 发送失败：重连并重发一次（指令还没送到对方，重发是安全的）；
    - 接收时发现对端关闭、连接被重置或等待应答超时：丢掉当前连接，下一条指令前重连；
    - 设备每应答一条就断开：应答后稍等片刻看关闭通知，来了就记下，下一条指令直接重连。
    """

    #: 收到应答后等关闭通知的时间（秒）：只为识别“应答完就断开”的设备，对常驻连接是这几毫秒的额外等待
    FIN_GRACE_S = 0.005

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.client: socket.socket | None = None
        self._closed_by_peer = False

    def connect(self) -> None:
        """建立 TCP 连接并设置超时；失败抛 ProtocolError。"""
        if self.connected:
            if not self._closed_by_peer and not self._closed_notice_pending(0):
                return
            self._drop()  # 对端已经关了连接（设备重启、上一条应答后断开）：重连
        try:
            self.client = socket.create_connection(
                (self.config["host"], int(self.config["port"])),
                timeout=float(self.config.get("timeout_ms", 1500)) / 1000,
            )
            try:
                self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except (OSError, AttributeError):
                pass
            self.client.settimeout(float(self.config.get("timeout_ms", 1500)) / 1000)
            self.connected = True
            self._closed_by_peer = False
        except OSError as exc:
            raise ProtocolError(f"TCP 连接失败：{self.config.get('host')}:{self.config.get('port')}（{exc}）") from exc

    def _drop(self) -> None:
        """丢弃当前套接字并标记为未连接（下次收发前由 connect 重建）。"""
        self.connected = False
        self._closed_by_peer = False
        client, self.client = self.client, None
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """编码后发送全部字节；发送失败（连接已断）重连一次再发。"""
        self.connect()
        payload = self.encode_data(data, encoding, options)
        if self.client is None:
            self._drop()
            self.connect()
        sock = self.client
        if sock is None:
            raise ProtocolError(f"TCP 连接未建立（{self.config.get('host')}:{self.config.get('port')}），无法发送")
        try:
            sock.sendall(payload)
        except OSError:
            self._drop()
            self.connect()
            retry = self.client
            if retry is None:
                raise ProtocolError("TCP 重连后套接字未建立，发送失败")
            try:
                retry.sendall(payload)
            except OSError as exc:
                self._drop()
                raise ProtocolError(f"TCP 发送失败（重连后仍异常）：{exc}") from exc

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """接收一段数据并解码；超时或对端关闭抛 ProtocolError。

        动作里配置了 size（0 < size < 4096，明确的期望字节数）时循环读满为止：TCP 是字节流，
        一次 recv 可能只拿到半包，静默按短数据解析会得出“看起来合法”的错误数值。没配置
        （默认 4096）保持一次读取——文本应答多短算完只有设备自己知道，等满只会白耗测试项时限。
        超时和对端关闭都会丢掉当前连接：下一次发送前重连。
        """
        self.connect()
        expect = 0 < size < 4096
        deadline = time.monotonic() + timeout_ms / 1000
        chunks: list[bytes] = []
        while True:
            if self.client is None:
                self._drop()
                raise ProtocolError("TCP 连接已断开（套接字为空）")
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if expect and remaining_ms <= 0:
                received = sum(len(item) for item in chunks)
                self._drop()
                raise ProtocolError(
                    f"TCP 接收超时：期望 {size} 字节，实际收到 {received} 字节" if chunks else "TCP 接收超时"
                )
            self.client.settimeout(max(0.001, remaining_ms / 1000))
            try:
                buffer = int(self.config.get("read_size", size))
                if expect:
                    buffer = min(buffer, max(1, size - sum(len(item) for item in chunks)))
                data = self.client.recv(buffer)
            except socket.timeout as exc:
                self._drop()
                if expect and chunks:
                    received = sum(len(item) for item in chunks)
                    raise ProtocolError(f"TCP 接收超时：期望 {size} 字节，实际收到 {received} 字节") from exc
                raise ProtocolError("TCP 接收超时") from exc
            except OSError as exc:
                self._drop()
                raise ProtocolError(f"TCP 连接中断：{exc}") from exc
            if not data:
                # 对端关闭了连接：记下断线，下一次发送前重连（设备重启、WiFi 短暂掉线的常见表现）
                self._drop()
                raise ProtocolError("TCP 对端已关闭连接")
            if not expect:
                # 有的设备每应答一条就断开：应答之后稍等一下看关闭通知是否紧跟着到，到了就记下来，
                # 下一条指令直接重连，而不是把指令发到一个已经关掉的连接上再等到超时
                self._closed_by_peer = self._closed_notice_pending(self.FIN_GRACE_S)
                return self.decode_data(data, None, options)
            chunks.append(data)
            if sum(len(item) for item in chunks) >= size:
                self._closed_by_peer = self._closed_notice_pending(self.FIN_GRACE_S)
                return self.decode_data(b"".join(chunks), None, options)

    def _closed_notice_pending(self, wait_s: float) -> bool:
        """wait_s 内是否收到对端的关闭通知（套接字可读但一个字节也读不到）。"""
        if self.client is None:
            return True
        try:
            readable, _, _ = select.select([self.client], [], [], wait_s)
            return bool(readable) and self.client.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError, TypeError):
            return True

    def close(self) -> None:
        """关闭套接字并复位连接标记。"""
        self._drop()
        super().close()

    def test_connection(self) -> dict[str, Any]:
        """建立 TCP 连接验证可达性。"""
        self.connect()
        return {"ok": True, "message": f"已连接 {self.config['host']}:{self.config['port']}"}


class CanProtocol(BaseProtocol):
    """CAN 总线（python-can）：按仲裁 ID 收发帧，可配置响应 ID 过滤；USB-CAN 掉线自动重连一次。"""

    #: USB-CAN 适配器重插/重新枚举退避（秒），累计约 9.7s
    RECONNECT_DELAYS = (0.2, 0.5, 1.0, 2.0, 3.0, 3.0)

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.can: Any = None
        self.bus: Any = None

    def connect(self) -> None:
        """打开 CAN 总线（接口/通道/波特率取自配置）；失败抛 ProtocolError。"""
        if self.connected and self.bus is not None:
            return
        try:
            import can
        except ImportError as exc:
            raise ProtocolError("缺少 python-can，请执行 uv sync --extra hardware") from exc
        try:
            bus = can.Bus(
                interface=self.config.get("interface", "pcan"),
                channel=self.config["channel"],
                bitrate=int(self.config.get("bitrate", 500000)),
            )
            self.can = can
            self.bus = bus
            self.connected = True
        except Exception as exc:
            self.connected = False
            raise ProtocolError(f"CAN 连接失败：{exc}") from exc

    def _drop(self) -> None:
        bus, self.bus = self.bus, None
        self.connected = False
        if bus is not None:
            try:
                bus.shutdown()
            except Exception:
                pass

    def _reconnect(self, cause: Exception) -> None:
        self._drop()
        last_error: Exception | None = None
        for delay in self.RECONNECT_DELAYS:
            time.sleep(delay)
            try:
                self.connect()
                return
            except ProtocolError as exc:
                last_error = exc
        raise ProtocolError(
            f"CAN 总线通讯中断且自动重连失败（{self.config.get('interface')} {self.config.get('channel')}）：{cause}；{last_error}"
        ) from cause

    def _send_once(self, message: Any) -> None:
        if self.bus is None:
            raise OSError("CAN 总线句柄为空")
        self.bus.send(message, timeout=float(self.config.get("timeout_ms", 1500)) / 1000)

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """按仲裁 ID 组帧发送：动作里指定了 can_id 就用它，否则用通讯配置里的 arbitration_id。"""
        self.connect()
        message = self.can.Message(
            arbitration_id=_as_int((options or {}).get("can_id", self.config.get("arbitration_id", "0x701"))),
            is_extended_id=bool(self.config.get("extended_id", False)),
            is_fd=bool(self.config.get("can_fd", False)),
            data=self.encode_data(data, encoding, options),
        )
        try:
            self._send_once(message)
        except Exception as exc:
            self._reconnect(exc)
            try:
                self._send_once(message)
            except Exception as retry_exc:
                self._drop()
                raise ProtocolError(f"CAN 发送失败（重连后仍异常）：{retry_exc}") from retry_exc

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """接收一帧：按响应 ID 过滤（动作里的 response_id 优先，其次通讯配置；0 表示不过滤），丢弃不匹配的帧直到超时。"""
        self.connect()
        response_id = _as_int((options or {}).get("response_id", self.config.get("response_id") or 0))
        deadline = time.monotonic() + timeout_ms / 1000
        reconnected = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProtocolError("CAN 接收超时")
            if self.bus is None:
                self._reconnect(OSError("CAN 总线句柄为空"))
                reconnected = True
                continue
            try:
                message = self.bus.recv(timeout=remaining)
            except Exception as exc:
                if reconnected:
                    self._drop()
                    raise ProtocolError(f"CAN 接收失败（设备可能断联）：{exc}") from exc
                self._reconnect(exc)
                reconnected = True
                continue
            if message is None:
                raise ProtocolError("CAN 接收超时")
            if response_id and message.arbitration_id != response_id:
                continue
            return self.decode_data(message.data, None, options)

    def close(self) -> None:
        """关闭 CAN 总线并复位连接标记。"""
        self._drop()
        super().close()


class ModbusProtocol(BaseProtocol):
    """Modbus（pymodbus）：TCP/RTU 两种模式，execute 提供寄存器/线圈读写；
    工作模式为 ``sad350`` 时改走 SAD350 光栅尺规约（中文操作名、CRC16-Modbus 帧）。"""

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.client: Any = None
        self.sad350: Sad350Link | None = None

    def _is_sad350_mode(self) -> bool:
        """当前通讯项是否配置为光栅尺模式。"""
        return str(self.config.get("mode", "tcp")).strip().lower() == "sad350"

    def _sad350_link(self) -> Sad350Link:
        """懒创建 SAD350 串口链路（配置键复用 Modbus 的串口/波特率/设备 ID/超时）。"""
        if self.sad350 is None:
            try:
                self.sad350 = Sad350Link(self.config)
            except Sad350Error as exc:
                raise ProtocolError(str(exc)) from exc
        return self.sad350

    def connect(self) -> None:
        """按 mode 建立 TCP/RTU/光栅尺串口连接；失败抛 ProtocolError。"""
        if self._is_sad350_mode():
            link = self._sad350_link()
            try:
                link.open()
            except Sad350Error as exc:
                raise ProtocolError(str(exc)) from exc
            self.connected = True
            return
        if self.connected and self.client is not None:
            return
        try:
            from pymodbus.client import ModbusSerialClient, ModbusTcpClient
        except ImportError as exc:
            raise ProtocolError("缺少 pymodbus，请执行 uv sync --extra hardware") from exc
        timeout = float(self.config.get("timeout_ms", 1500)) / 1000
        if self.config.get("mode", "tcp") == "rtu":
            client = ModbusSerialClient(
                port=self.config.get("serial_port", "COM3"),
                baudrate=int(self.config.get("baudrate", 9600)),
                timeout=timeout,
            )
        else:
            client = ModbusTcpClient(
                host=self.config.get("host", "127.0.0.1"),
                port=int(self.config.get("port", 502)),
                timeout=timeout,
            )
        self.client = client
        try:
            ok = client.connect()
        except Exception as exc:
            self.close()
            raise ProtocolError(f"Modbus 设备连接异常：{exc}") from exc
        if not ok:
            self.close()
            raise ProtocolError("Modbus 设备连接失败")
        self.connected = True

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        """执行 Modbus 操作；光栅尺模式走 SAD350 中文操作（读坐标/状态/单位、清零回读等）。"""
        if operation in SAD350_OPERATIONS or self._is_sad350_mode():
            if operation not in SAD350_OPERATIONS:
                raise ProtocolError(
                    f"当前通讯项是光栅尺模式（SAD350），不支持 Modbus 操作：{operation}；请选择中文光栅尺操作"
                )
            link = self._sad350_link()
            try:
                return link.run(operation, params or {})
            except Sad350Error as exc:
                self.close()
                raise ProtocolError(str(exc)) from exc
            except Exception as exc:
                self.close()
                raise ProtocolError(f"光栅尺操作失败（设备可能断联）：{exc}") from exc
        self.connect()
        client = self.client
        if client is None:
            raise ProtocolError("Modbus 客户端未连接或已断开")
        unit = int(self.config.get("unit_id", 1))
        address = _as_int(params.get("address", 0))
        count = int(params.get("count", 1))
        read_ops = {
            "read_holding_registers", "read_input_registers", "read_coils", "read_discrete_inputs",
        }
        try:
            # pymodbus 3.9 起把从站关键字 slave= 改名为 device_id=，按目标方法实际签名选择（读写都要取）
            unit_keyword = None
            if operation in read_ops or operation in ("write_register", "write_coil"):
                method = getattr(client, operation)
                unit_keyword = "slave" if "slave" in inspect.signature(method).parameters else "device_id"
            if operation in read_ops:
                result = method(address=address, count=count, **{unit_keyword: unit})
            elif operation == "write_register":
                result = method(address=address, value=_as_int(params.get("value", 0)), **{unit_keyword: unit})
            elif operation == "write_coil":
                result = method(address=address, value=bool(params.get("value")), **{unit_keyword: unit})
            else:
                raise ProtocolError(f"不支持的 Modbus 操作：{operation}")
            if result is None:
                raise ProtocolError("Modbus 设备无响应（连接可能已断开或设备响应超时）")
        except ProtocolError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise ProtocolError(f"Modbus 操作失败（设备可能断联）：{exc}") from exc
        if result.isError():
            raise ProtocolError(f"Modbus 返回错误：{result}")
        if hasattr(result, "registers"):
            return result.registers
        if hasattr(result, "bits"):
            return result.bits[:count]
        return "OK"

    def test_connection(self) -> dict[str, Any]:
        """测试连接：光栅尺模式实际读取一次坐标并回显 X/Y/Z，普通 Modbus 验证连接。"""
        if self._is_sad350_mode():
            link = self._sad350_link()
            try:
                fields = link.probe()
            except Sad350Error as exc:
                self.close()
                raise ProtocolError(str(exc)) from exc
            return {
                "ok": True,
                "message": (
                    f"光栅尺通讯正常：X轴={fields.get('X轴坐标')}，"
                    f"Y轴={fields.get('Y轴坐标')}，Z轴={fields.get('Z轴坐标')}"
                ),
            }
        self.connect()
        return {"ok": True, "message": "Modbus 连接成功"}

    def close(self) -> None:
        """关闭 Modbus 客户端/光栅尺串口并复位连接标记。"""
        link, self.sad350 = self.sad350, None
        if link is not None:
            try:
                link.close()
            except Exception:
                pass
        client, self.client = self.client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        super().close()


class BluetoothProtocol(BaseProtocol):
    """BLE GATT（bleak）：写特征值后读特征值；asyncio 协程在线程池中同步执行。"""

    def _run(self, coroutine: Any, timeout_ms: Any = None) -> Any:
        """同步执行一段 BLE 协程，并把底层异常统一包装为 ProtocolError。

        连接类错误（没扫到广播 / 扫得到但连不上 / 超时）带中文排查方向，与蓝牙配网共用同一套说法；
        ``timeout_ms`` 是这次连接用的超时（不传取通讯项的 timeout_ms），只用于组织提示文字。
        """
        try:
            return asyncio.run(coroutine)
        except Exception as exc:
            if isinstance(exc, ProtocolError):
                raise
            from .blufi import describe_ble_error

            timeout = float(self.config.get("timeout_ms", 5000)) if timeout_ms is None else float(timeout_ms)
            raise ProtocolError(
                "BLE 通讯失败："
                + describe_ble_error(str(self.config.get("address", "")), exc, timeout_s=timeout / 1000)
            ) from exc

    async def _request(self, data: Any, encoding: str | None, read: bool, options: dict[str, Any] | None = None) -> Any:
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
                self.encode_data(data, encoding, options),
                response=bool(self.config.get("write_with_response", True)),
            )
            if read:
                value = await client.read_gatt_char(self.config["read_characteristic"])
                return self.decode_data(value, None, options)
        return None

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000, options: dict[str, Any] | None = None) -> Any:
        """写请求特征值后读响应特征值（同一次连接内完成）。"""
        return self._run(self._request(data, encoding, True, options))

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """仅写请求特征值，不读响应。"""
        self._run(self._request(data, encoding, False, options))

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """连接设备并读取一次响应特征值。"""
        async def read() -> str:
            """建立连接并读取响应特征值。"""
            try:
                from bleak import BleakClient
            except ImportError as exc:
                raise ProtocolError("缺少 bleak，请执行 uv sync --extra hardware") from exc
            async with BleakClient(self.config["address"], timeout=timeout_ms / 1000) as client:
                value = await client.read_gatt_char(self.config["read_characteristic"])
                return self.decode_data(value, None, options)

        return self._run(read(), timeout_ms=timeout_ms)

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

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """向请求主题发布消息并等待发送完成；Broker 断连或发布超时统一抛 ProtocolError。"""
        self.connect()
        client = self.client
        if client is None:
            raise ProtocolError("MQTT 客户端未连接")
        try:
            result = client.publish(
                self.config["request_topic"], self.encode_data(data, encoding, options), qos=int(self.config.get("qos", 1))
            )
            rc = getattr(result, "rc", 0)
            if rc not in (0, None):
                raise ProtocolError(f"MQTT 消息未发出（与 Broker 的连接已断开，rc={rc}）")
            result.wait_for_publish(timeout=float(self.config.get("timeout_ms", 3000)) / 1000)
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(f"MQTT 发布失败或超时（Broker 可能断连）：{exc}") from exc

    def _await_response(self, timeout_ms: int, options: dict[str, Any] | None = None) -> Any:
        """等待未被消费的响应并解码；超时抛 ProtocolError。"""
        with self.response_lock:
            if self.response_seq == self.consumed_seq:
                self.response_event.clear()
        if not self.response_event.wait(timeout_ms / 1000):
            raise ProtocolError("MQTT 响应超时")
        with self.response_lock:
            self.consumed_seq = self.response_seq
            return self.decode_data(self.last_response or b"", None, options)

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """等待响应主题消息并解码（发送后、调用 receive 前已到达的响应同样返回）；超时抛 ProtocolError。"""
        self.connect()
        return self._await_response(timeout_ms, options)

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000, options: dict[str, Any] | None = None) -> Any:
        """先清事件再发送，避免把上一次遗留的响应误当本次应答。"""
        self.connect()
        with self.response_lock:
            self.consumed_seq = self.response_seq
            self.response_event.clear()
        self.send(data, encoding, options)
        return self._await_response(timeout_ms, options)

    def close(self) -> None:
        """停止 loop 线程、断开 Broker 并复位连接标记。"""
        client, self.client = getattr(self, "client", None), None
        if client is not None:
            for cleanup in (client.loop_stop, client.disconnect):
                try:
                    cleanup()
                except Exception:
                    pass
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
            device = getattr(self, "device", None)
            if device is None:
                raise ProtocolError("J-Link 连接已断开或未建立")
            if operation == "read_memory":
                values = device.memory_read(_as_int(params["address"]), int(params.get("size", 4)))
                return bytes(values).hex(" ").upper()
            if operation == "write_memory":
                values = params.get("data", [])
                if isinstance(values, str):
                    values = list(bytes.fromhex(values))
                device.memory_write(_as_int(params["address"]), values)
                return "OK"
            if operation == "read_register":
                return device.register_read(int(params["register"]))
            if operation == "write_register":
                device.register_write(int(params["register"]), _as_int(params["value"]))
                return "OK"
            if operation in {"reset", "halt", "go"}:
                getattr(device, operation)()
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


def capture_camera_snapshot(
    params: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    is_simulator: bool | None = None,
) -> dict[str, Any]:
    """纯电脑侧抓一帧摄像头 JPEG 并原子保存到本机，返回路径与图片信息（不占串口/TCP 指令通道）。

    与 ``CarveraProtocol._camera_snapshot`` 同一实现：既供 ``camera_snapshot`` 协议动作调用，也供
    ``camera_view`` 确认后的自动抓帧直接调用（无需实例化/连接串口协议驱动）。只保存图片，不计算画质指标
    （画质分析统一在 Hub 图片入库时做）。
    """
    import os
    import subprocess

    cfg = config or {}
    is_sim = (str(cfg.get("transport", "simulator")) == "simulator") if is_simulator is None else bool(is_simulator)
    host = str(params.get("host") or "192.168.4.1").strip()
    port = int(params.get("port") or 82)
    timeout_ms = int(params.get("timeout_ms") or 15000)
    skip_frames = int(params.get("skip_frames", 1))
    min_bytes = max(64, int(params.get("min_bytes") or 512))

    if params.get("simulate_fail"):
        raise ProtocolError("摄像头抓图模拟失败（simulate_fail=True）")
    frames_seen = 0
    if is_sim:
        import base64
        jpg = base64.b64decode(_SIM_CAMERA_JPEG_B64)
        width, height = jpeg_size(jpg)
        frames_seen = skip_frames + 1
    else:
        try:
            jpg, frames_seen = fetch_camera_jpeg(
                host, port, timeout_ms=timeout_ms, skip_frames=skip_frames, min_bytes=min_bytes,
            )
        except CameraWsError as exc:
            err = ProtocolError(
                f"摄像头图像自动抓取失败（ws://{host}:{port}/ws_video）：{exc}。"
                "请确认电脑已连接机器 WiFi 热点，且浏览器等其它页面没有占用摄像头画面（同一时刻只服务一个观众）"
            )
            err.stage = exc.stage  # type: ignore[attr-defined]  # 供 camera_view 自动抓帧区分连不上与取流抢占重试
            raise err from exc
        width, height = jpeg_size(jpg)

    raw_name = str(params.get("filename") or "").strip()
    if not raw_name:
        sn = str(params.get("sn") or "").strip()
        if not sn:
            raise ProtocolError("camera_snapshot 缺少 sn 或 filename 参数，无法命名保存图片")
        if sn.lower() in {"null", "none", "undefined"}:
            raise ProtocolError(f"机器 SN 无效（回读/输入为 {sn}）：无法按 SN 后 7 位命名图片，请检查扫码 SN")
        raw_name = sn[-7:]
    safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(". ")
    safe_stem = re.sub(r"\.(jpe?g)$", "", safe_stem, flags=re.IGNORECASE).strip(". ")
    if not safe_stem:
        raise ProtocolError(f"摄像头图片文件名无效：{raw_name!r}")

    base_dir = Path(str(cfg.get("camera_save_root") or data_dir()))
    raw_dir = str(params.get("save_dir") or "").strip()
    target_dir = Path(raw_dir) if raw_dir else base_dir / "camera_images"
    if not target_dir.is_absolute():
        target_dir = base_dir / target_dir
    target = (target_dir / f"{safe_stem}.jpg").resolve()

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(jpg)
        os.replace(tmp, target)
    except OSError as exc:
        raise ProtocolError(f"摄像头图像保存失败（{target}）：{exc}") from None

    inspection = None
    raw_inspect = params.get("inspect")
    if raw_inspect:
        inspection = run_snapshot_inspection(jpg, target, raw_inspect, params)

    want_open = bool(params.get("open_file", True)) and not is_sim
    opened = False
    if want_open:
        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opened = True
        except Exception:
            opened = False

    message = f"摄像头图像已自动保存：{target}（{len(jpg)} 字节"
    if width and height:
        message += f"，{width}x{height}"
    message += "）"
    message += "，已自动打开图片" if opened else "，可在上述路径查看"
    log_comm("EVT", message)
    result = {
        "ok": True, "path": str(target), "dir": str(target.parent), "filename": target.name,
        "bytes": len(jpg), "width": width, "height": height, "frames_seen": frames_seen,
        "host": host, "port": port, "opened": opened, "message": message,
    }
    if inspection is not None:
        result["inspection"] = inspection
    return result


def run_snapshot_inspection(jpg: bytes, target: Path, profile: Any, params: dict[str, Any]) -> dict[str, Any]:
    """对已保存的摄像头 JPEG 跑算法建议：只作参考依据，任何算法异常都降级成提示，绝不影响抓图与流程。"""
    try:
        from .camera_inspect import build_advice, inspect_image

        ir = inspect_image(
            jpg, profile, overrides=params.get("inspect_overrides"),
            annotate=bool(params.get("inspect_annotate", True)),
        )
        advice = build_advice(ir)
        if ir.get("annotated_jpeg"):
            ann_target = target.with_name(f"{target.stem}_annotated.jpg")
            try:
                ann_tmp = ann_target.with_name(ann_target.name + ".tmp")
                ann_tmp.write_bytes(ir["annotated_jpeg"])
                os.replace(ann_tmp, ann_target)
                advice["annotated_path"] = str(ann_target)
            except OSError:
                pass
        return advice
    except Exception as exc:  # noqa: BLE001 - 建议功能异常不能影响抓图保存和原人工判定流程
        log_exception()
        return {
            "pass": False, "suggest": 0, "judge": 0, "verdict": "ERROR", "verdict_label": "算法分析未完成",
            "summary": f"算法判定依据计算失败（不影响流程）：{str(exc)[:120]}",
            "checks": [], "note": "算法建议仅供参考，请结合实时画面人工判定",
        }


def run_camera_inspect(params: dict[str, Any], *, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """``camera_inspect`` 协议操作：读已有图片或现场抓一帧保存后跑算法建议，返回顶层可直接断言的结构。"""
    profile = params.get("profile") or params.get("inspect")
    if not profile:
        raise ProtocolError("camera_inspect 缺少 profile 参数（profile 名称或内联 JSON 对象）")
    image_path = str(params.get("image_path") or "").strip()
    overrides = params.get("overrides") if isinstance(params.get("overrides"), dict) else params.get("inspect_overrides")
    if image_path:
        path = Path(image_path)
        if path.suffix.lower() not in {".jpg", ".jpeg", ".png"} or not path.is_file():
            raise ProtocolError(f"camera_inspect 指定的图片不存在或不是 jpg/png：{image_path}")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ProtocolError(f"读取待检测图片失败（{image_path}）：{exc}") from None
        from .camera_inspect import build_advice, inspect_image, public_result

        try:
            ir = inspect_image(raw, profile, overrides=overrides, annotate=bool(params.get("annotate", True)))
        except ValueError as exc:
            raise ProtocolError(f"摄像头图像算法检测配置或图片错误：{exc}") from None
        ann_path = ""
        if ir.get("annotated_jpeg"):
            ann_target = path.with_name(f"{path.stem}_annotated.jpg")
            try:
                ann_target.write_bytes(ir["annotated_jpeg"])
                ann_path = str(ann_target)
            except OSError:
                pass
        clean = public_result(ir)
        advice = build_advice(ir)
        clean["inspection"] = advice
        clean["annotated_path"] = ann_path
        clean["message"] = f"{advice['summary']}（图片：{path}）"
        return clean
    snap_params = dict(params)
    snap_params["inspect"] = profile
    if overrides:
        snap_params["inspect_overrides"] = overrides
    snap_params["inspect_annotate"] = bool(params.get("annotate", True))
    snap = capture_camera_snapshot(snap_params, config=config)
    advice = snap.get("inspection") or {}
    return {
        **advice,
        "ok": bool(snap.get("ok", True)),
        "path": snap.get("path"), "filename": snap.get("filename"), "bytes": snap.get("bytes"),
        "width": snap.get("width"), "height": snap.get("height"), "host": snap.get("host"), "port": snap.get("port"),
        "inspection": advice,
        "annotated_path": advice.get("annotated_path", ""),
        "message": f"{advice.get('summary', '')}（图片：{snap.get('path')}）",
    }


class CarveraProtocol(BaseProtocol):
    """Carvera/Makera 雕刻机（规约 V0.16）：0x8668 帧 + 文本指令。

    传输层由 config.transport 选择：simulator（内置设备仿真，无依赖）、
    serial（USB 串口，需 pyserial）、usb（整机 MakeraZ1 的 WinUSB bulk，需 pyusb + libusb_package）、
    tcp（WiFi，设备经 UDP 3333 广播自身地址与端口）。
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
    - 应答时序按 Carvera 固件 1.0.9 的实际行为处理（源码对照 + 联机实测，2026-12-04）：
      G/M 代码行等到分发器补充的终帧 ok/error 才返回；设备以 error/ALARM 开头的应答按
      ProtocolError 抛出；!/~、time <ts>、未锁定时的 $X 不应有应答，改用状态查询或回读校验；
      文件传输走 0xB1(MD5)↔0xB2(摘要) 握手、数据帧序号从 1 开始。
    - 线程安全：request/send/receive/execute 全程持有设备互斥锁（_io_guard），
      状态轮询与指令执行并发时不会互相吞掉响应帧；锁等待超时按“设备正忙”报错。
    """

    #: 以 0x83/0x84/0x85 多帧应答的“收集模式”指令首词（列目录、目录管理、配网）
    COLLECT_COMMANDS = {"ls", "mkdir", "rm", "mv", "wlan"}

    #: 设备互斥锁的获取超时（秒）：超时说明有长操作（如文件传输）正在执行
    IO_LOCK_TIMEOUT_S = 10.0

    #: G/M 代码行：固件把这些行交给 GcodeDispatch，模块处理完后统一补一行 ok/error
    GCODE_LINE_PREFIXES = "GMTSN"

    #: 设备信息帧里的失败标志（固件各模块打印，多数随后进入 HALT 状态）
    FAILURE_TEXT = re.compile(r"^(error|Error|ERROR|ALARM)\b")

    #: G/M 代码行的成功终帧：ok 或 “ok <附加文本>”（如 M114 的 ok C: X:… Y:… Z:…）
    TERMINAL_OK = re.compile(r"^ok\b", re.IGNORECASE)

    #: 等待设备响应超时的错误文本
    TIMEOUT_MESSAGE = "Carvera 设备响应超时"

    #: 固件按“上一条执行完才回 ok”串行处理指令（GcodeDispatch 内联执行 M 代码，M490.1 这类
    #: 还要 wait_for_idle 等运动队列排空）——执行期间新指令躺在接收缓冲里得不到任何应答。
    #: 这些状态说明设备还在执行上一条指令（? 状态帧由固件轮询应答，忙时通常仍能回答）
    BUSY_STATES = frozenset({"RUN", "HOLD", "SUSPEND", "WAIT", "TOOL", "HOME"})

    #: 判定设备是否仍在执行上一条指令：状态探测的超时（毫秒）。健康链路 ? 应答只要几十毫秒，
    #: 探测失败也别把长等待拖在超时路径上
    BUSY_PROBE_TIMEOUT_MS = 1500

    #: M3 开主轴默认应答超时：真机固件要等主轴升到目标转速才回 ok（实测 M3 S10000 约 2.5s），
    #: 不能被普通指令的 2s 默认超时误判为未应答；调用方显式传 timeout_ms 时仍尊重
    SPINDLE_ON_TIMEOUT_MS = 15000
    #: M5 关主轴同样实测约 2.5~3.2s 才回 ok（主轴停转确认/内部同步），给 10s 默认预算避免误报超时
    SPINDLE_OFF_TIMEOUT_MS = 10000

    #: 忙时也必须放行的指令：状态/诊断是探测手段本身；Player 族（play/abort/suspend/resume/
    #: goto/buffer/progress/upload/download）与 estop 是“内联应答命令”——固件的串口分发
    #: 在加工中照样运行，play 会回「Currently printing, abort print first」这类拒绝而不是
    #: 无应答，abort/estop 恰恰是加工中最需要的中止手段；$X/reset 是解锁与重启的逃生通道；
    #: M5 是关主轴逃生指令——A1S 主轴转动期间 ? 状态就是 RUN，若把 RUN 当运动忙拦截 M5 会永远关不掉主轴。
    #: 这些指令不参与“未应答拦截”，超时也不进未应答标记（否则一台正在加工的机器会把
    #: 唯一能停它的命令拦在门外）
    ALWAYS_ALLOWED = frozenset({
        CMD_STATUS, "diagnose", CMD_ESTOP, "$X", "M999", "reset", "M5",
        "play", "progress", "abort", "suspend", "resume", "goto", "buffer", "upload", "download",
    })

    #: 固件在特定状态下不应答的指令首词 → 超时错误里附带的提示（避免误判为通讯故障）
    SILENT_HINTS = {
        "play": "play 仅在已回零、未处于 HALT 状态且文件存在时才有应答",
        "abort": "HALT 状态下固件忽略 abort/suspend/resume/play 等加工指令",
        "suspend": "HALT 状态下固件忽略 abort/suspend/resume/play 等加工指令",
        "resume": "HALT 状态下固件忽略 abort/suspend/resume/play 等加工指令",
        "download": "HALT 状态下固件忽略 download/upload；设备忙或文件不存在时回 0xB5 取消帧",
        "upload": "HALT 状态下固件忽略 download/upload；设备忙或建不了文件时回 0xB5 取消帧",
        "config-get": "设备没有 SD 卡（或卡上没有 config.txt）时不应答 config-get sd",
    }

    #: 状态帧 H: 停机原因代码 → 中文说明（固件 Kernel.h 的 HALT_REASON 枚举）
    HALT_REASON_LABELS = {
        1: "主按钮手动停机(MANUAL)", 2: "回零失败", 3: "探测失败", 4: "标定失败",
        5: "换刀回零失败", 6: "刀号无效", 7: "无刀具", 8: "主轴上已有刀具",
        9: "主轴过热", 10: "软限位", 11: "舱盖打开", 12: "探针无效",
        13: "急停触发", 14: "电源过热", 15: "未回零",
        21: "硬限位", 22: "X 轴电机错误", 23: "Y 轴电机错误", 24: "Z 轴电机错误",
        25: "主轴堵转", 26: "SD 卡错误", 41: "主轴报警（需断电重启）",
    }

    #: 设备在结束帧/取消帧之后还可能紧跟打印原因（mv/mkdir 的回显、取消传输的原因），再收这么久
    TAIL_READ_S = 0.15

    #: 固件在传输出错或被取消后固定盲等 1 秒（Player.cpp 的 safe_delay_ms(1000)），期间收到的指令会丢
    TRANSFER_ABORT_SETTLE_S = 1.1

    #: 发出 upload 后稍等再发首帧：设备要先把指令派发给 Player 并切入传输态，早到的 0xB1 会被丢弃
    TRANSFER_START_DELAY_S = 0.05

    #: 上传收尾等「Info: upload success」的预算：基础时长 + 每 MB 追加，封顶（秒）。
    #: 固件是先回 0xB4、再 fclose 落盘、最后才打印这一行（Player.cpp upload_success）——0xB4 只说明
    #: 数据帧收齐，此时紧接着 ls 目录里还没有这个文件（大文件刷 FAT/目录项要几百毫秒）。
    TRANSFER_FINALIZE_BASE_S = 1.0
    TRANSFER_FINALIZE_PER_MB_S = 0.5
    TRANSFER_FINALIZE_MAX_S = 10.0
    UPLOAD_SUCCESS_RE = re.compile(r"upload\s+success", re.IGNORECASE)

    #: 文件传输单帧最大重试次数
    TRANSFER_MAX_RETRIES = 10

    #: 默认单文件传输字节上限（防设备异常返回超大 total_frames 把上位机内存撑爆），可用 max_transfer_bytes 覆盖
    DEFAULT_MAX_TRANSFER_BYTES = 256 * 1024 * 1024

    #: 连接被 release() 之后的调用一律报这个错（手动控制页据此回到“未连接”状态）
    RELEASED_MESSAGE = "连接已断开，请重新连接设备"
    _released = False

    #: 设备已自行结束当前文件传输（收到 0xB5）：出错收尾时不必再发取消帧
    _transfer_closed = False

    def __init__(self, config: dict[str, Any]):
        """保存配置并创建设备互斥锁（一问一答协议，防止并发等待方互相吞掉响应帧）。"""
        super().__init__(config)
        # 一问一答协议：状态轮询与指令执行并发时，响应帧会被并发的等待方互相吞掉
        # （查询指令拿到状态报文）。所有公开 I/O 入口必须经 _io_guard 整段互斥。
        self._io_lock = threading.RLock()
        # 写帧互斥：手动会话的实时急停（0x18）可不持 _io_lock 直写，但必须保证单帧字节不与其他写帧交错
        self._tx_lock = threading.Lock()
        # 中止取消事件：置位后 _wait_frame / 协议内 sleep 轮询立即抛 CommandInterrupted 释放 _io_lock；
        # _in_cleanup 期间忽略取消，保证收尾清理（关灯/停补发）不被反复点中止打断
        self._cancel_event = threading.Event()
        self._in_cleanup = threading.Event()
        self._cleanup_depth = 0  # 收尾保护重入计数：重叠 begin/end 时只有全部结束才解除保护
        self._io_state_lock = threading.Lock()
        self._io_holders = 0  # 当前持有 _io_lock 的 I/O 段计数（RLock 无 locked()，用计数判定是否有在途通讯）
        # 手动会话后台轮询时置 True：静默 ? / diagnose 的常规收发帧不刷通讯日志（对齐 Makera Studio 静默轮询）
        self._poll_quiet = False
        # 最近一次见到的状态 / 诊断帧解析结果（含命令执行期间读到的 0x81/0x82，不再白白丢弃）
        self._last_status: dict[str, Any] | None = None
        self._last_diag: dict[str, Any] | None = None
        self._last_status_ts = 0.0
        self._last_diag_ts = 0.0
        self._last_rx_monotonic = time.monotonic()
        # 异步 0x90 文本事件：即使被状态轮询/下一指令的滞留帧清理跳过，也在这里留档供探针地址与标定判定复核
        self._wp_power_events: deque[tuple[float, int, str]] = deque(maxlen=32)
        self._vcal_events: deque[tuple[float, str]] = deque(maxlen=32)
        self._pair_result_events: deque[tuple[float, str]] = deque(maxlen=16)
        self._wp_charge_events: deque[tuple[float, str, str]] = deque(maxlen=32)
        # 最近一条超时放弃等待的指令（固件执行完才回 ok，放弃等待 ≠ 设备执行完了）：
        # 下次下发非探测指令前先查状态——仍忙就拒绝下发，别把新指令打进无应答的黑洞
        self._unacked_command = ""
        self._unacked_since = 0.0
        # 0x71 周期版本推送缓存与告警行留档（避免被误当普通指令应答）
        self._pushed_version = ""
        self._pushed_version_ts = 0.0
        self._alarm_events: deque[tuple[float, str]] = deque(maxlen=32)
        self._io_reconnect_seen = 0
        self._transfer_in_progress = False
        self._sn_verified = False

    #: M471 配对结果行的等待上限：配对窗口约 30s（协议文档 pairDuration=30000000），留 5s 裕量
    PAIR_RESULT_WAIT_S = 35.0

    #: 固件主动推送的异步行（不是或不只是对当前指令的应答）：等待普通文本应答时遇到要跳过，
    #: 否则会被当成当前指令的响应返回给流程。来源（固件 1.0.9 / MakeraZ1 1.1.4 / A1S v0.0.13 一致）：
    #: - SerialConsole2（无线探针接收端）：WP voltage 充放电提示、WP power 电压/地址、RF Received Data；
    #: - ATCHandler::on_main_loop：Done ATC / Abort from ATC / Kernel is halted! / G28 means…；
    #: - Player：Aborted by halt / Suspend cleared / Job restarted / Done printing file / File size。
    #: 这些行有自己的归属指令（probe_pair、ATC 类指令、home、abort/suspend/resume），
    #: 其它指令等待应答时遇到一律跳过并记日志。
    ASYNC_PUSH_PATTERNS = (
        re.compile(r"^WP voltage: \["),
        re.compile(r"^WP power: \["),
        re.compile(r"^WP\s+PAIR\s+(?:SUCCESS|TIMEOUT)\b", re.IGNORECASE),
        re.compile(r"^RF Received Data: "),
        re.compile(r"^Done ATC\b"),
        re.compile(r"^Abort from ATC\b"),
        re.compile(r"^Kernel is halted!"),
        re.compile(r"^G28 means goto clearance position on CARVERA\b"),
        re.compile(r"^Aborted by halt\b"),
        re.compile(r"^Suspend cleared\b"),
        re.compile(r"^Job restarted: "),
        re.compile(r"^Done printing file\b"),
        re.compile(r"^File size \d+$"),
    )

    #: ATC 异步脚本指令（固件 ATCHandler 把步骤塞进 script_queue，由 on_main_loop 逐步执行）：
    #: ok 只是“脚本已入队”的确认，完成信号是之后异步推送的 “Done ATC” 行。
    #: M6Tn 换刀/卸刀、M491 Calibrate、M495 探针/调平/扫描（M495.3 等）
    ATC_COMMAND_RE = re.compile(r"^(?:M6(?![0-9])|M491(?![0-9])|M495(?![0-9]))")

    #: ATC 指令同步应答里表明“脚本已入队”的行（固件 ATCHandler::on_gcode_received 在 ok 前打印）；
    #: 没有这些标记说明固件什么都没排（如 M6T 目标刀号就是当前刀号），不会再有 Done ATC。
    ATC_START_MARKERS = (
        "Start picking new tool:",
        "Start dropping current tool:",
        "Start atc, old tool:",
        "Please change the tool to:",
        "Change to probe tool first!",
        "Auto scan margin",
        "Auto z probe",
        "Auto leveling",
        "goto x and y clearance first",
        "Goto path origin first",
        "ATC already begun",
    )

    #: ATC 脚本完成行的等待上限（秒）：换刀/校准/探针/调平脚本经 on_main_loop 逐步执行，
    #: 实机耗时几十秒到数分钟（M491 校准、M495 调平 5×5 等）
    ATC_RESULT_WAIT_S = 300.0

    #: ATC 脚本被中断（停机 / 被 abort 打断）时固件推的行 → 按设备错误抛出
    ATC_ABORT_TEXT = re.compile(r"^(Kernel is halted!|Abort from ATC\b|Aborted by halt\b)")

    #: ATC 脚本完成行
    ATC_DONE_LINE = re.compile(r"^Done ATC\b")

    #: 裸 M321 进激光模式：A1S v0.0.13 二进制 Laser.cpp 分支会附带换刀（M6T8888 / M6T-1）与 G92.5Z0，
    #: ok 只是受理；laser_enter 操作使用 M321.2（子码 2 跳过换刀与 G92 偏移），下面的观察窗口只管裸 M321
    LASER_ENTER_RE = re.compile(r"^M321(?:\s|$)")

    #: raw M321 的 ok 之后观察多久：换刀脚本由 on_main_loop 异步执行，脚本行 / 换刀提示行会跟出来，
    #: 但实机上头几步（走位）可能好几秒不出文本，所以这段时间里既听文本行、也隔一会儿查一次状态
    #: （离开 Idle = 换刀已经开始）；一直安静且 Idle 才算没排脚本
    LASER_ATC_WATCH_S = 5.0
    LASER_ATC_POLL_INTERVAL_S = 0.3
    LASER_ATC_PROBE_MS = 800
    LASER_ATC_ANY_LINE = re.compile(r".")
    #: laser_enter 下发前读一次状态的超时：健康链路 ? 应答只要几十毫秒，查不到就退回直发 M321
    LASER_PRECHECK_TIMEOUT_MS = 5000

    #: 解锁时等 “[Caution: Unlocked] ok” 的上限：解锁是即时的，等不到多半是回读滞后（其实已经解锁）
    UNLOCK_REPLY_WAIT_MS = 3000

    #: 真机（A1SATC，固件 0.0.13.0.0.10，ESP32 + LPC 双 MCU）的回读滞后在固件侧：指令的 ok 回来之后，状态串 /
    #: 诊断串要过一会儿才反映——M493.2 的刀号、M32x 的激光位、G10 L20 的工作坐标 20~140ms，照明 / 蜂鸣 / 风扇 /
    #: 扩展输出 / 吹气 / 探针供电这类开关量 110~450ms（2026-12-19 逐条实测；? / diagnose 本身往返稳定 20ms）。
    #: 流程里「发指令 → 立刻读状态 → 断言」因此时好时坏地读到旧值：这几条指令下发后等回读与期望一致再返回，
    #: Done ATC 之后等回读稳定再放行（_settle_atc_readback），其余开关量由流程的 wait_for 轮询兜底
    READBACK_SETTLE_MS = 3000
    READBACK_POLL_S = 0.08
    READBACK_PROBE_MS = 1000
    #: Done ATC 之后隔多久再读一次状态、最多读到什么时候；探测用短超时，读不到就放过
    ATC_READBACK_GAP_S = 0.2
    ATC_READBACK_SETTLE_S = 3.0
    ATC_READBACK_PROBE_MS = 300
    SET_TOOL_RE = re.compile(r"^M493\.2T(-?\d+)(?:\s|$)")
    #: 激光指令下发后期望马上能读到的状态位（操作名 → [(路径, 期望值)]）；laser_enter 的在 _laser_enter 里
    LASER_READBACK = {
        "laser_exit": (("laser.mode", 0), ("laser.test", 0)),
        "laser_test_enter": (("laser.test", 1),),
        "laser_test_exit": (("laser.test", 0),),
    }

    #: $H / G28 的异步尾行：固件回 ok 后由 ATCHandler::on_main_loop 打印并执行去间隙位的移动
    HOME_G28_LINE = re.compile(r"^G28 means goto clearance position on CARVERA\b")

    #: $H / G28 后等该尾行的时限（秒）：固件回 ok 后的下一次主循环立即打印；
    #: grbl 模式下 $H 发 G28.2 不触发该行，等不到放过（记日志）不当作失败
    HOME_G28_WAIT_S = 10.0

    #: $H 归零从下发到固件回 ok 的等待上限（毫秒）：三轴回零实测可达数十秒，
    #: 不能用通讯项默认超时（常见 2s）判定失败并留下“未应答”标记
    HOME_TIMEOUT_MS = 120000

    #: Player 控制指令（abort/suspend/resume）的应答是多帧文本，结果在最后的终行；
    #: 中途还有进度行与内部派发 M5 产生的 ok 帧（固件 1.0.9 / 1.1.4 一致）
    PLAYER_RESULT_PATTERNS = {
        "abort": re.compile(r"^Aborted playing or paused file\.?$"),
        "suspend": re.compile(r"^Suspended, resume to continue playing$"),
        "resume": re.compile(r"^Playing file resumed$"),
    }

    #: 同上：设备拒绝执行（未在加工/已暂停等）的应答行（与 REFUSAL_MARKERS 语义一致；原样返回，execute 操作由 _checked_request 按设备拒绝抛错）
    PLAYER_REFUSAL_PATTERNS = {
        "abort": re.compile(r"^Not currently playing$"),
        "suspend": re.compile(r"^(Already suspended!|Can not suspend when not playing file!)$"),
        "resume": re.compile(r"^Not suspended$"),
    }

    #: 同上：被 HALT 打断的应答行
    PLAYER_ABORT_PATTERNS = {
        "abort": re.compile(r"^Aborted by halt$"),
        "suspend": re.compile(r"^Suspend aborted by halt$"),
        "resume": re.compile(r"^Resume aborted by kill$"),
    }

    #: 无参数的固定指令操作（规约 2.3/2.4/2.7）：操作名 → 下行指令文本
    FIXED_COMMANDS = {
        "unlock": "$X",
        "home": "$H",
        "reset": "reset",
        "clear_leveling": "M370",
        "drop_tool": "M6T-1",
        "calibrate_tool": "M491",
        "laser_enter": "M321.2",
        "laser_exit": "M322",
        "laser_test_enter": "M323",
        "laser_test_exit": "M324",
        "probe_pair": "M471",  # 结果行等待见 _probe_pair：ok 只是进入监听，结果行延后主动推
        "probe_laser_on": "M472",
        "spindle_off": "M5",
        "spindle_fan_off": "M812",
        "machine_fan_off": "M872",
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
        if self._released:
            raise ProtocolError(self.RELEASED_MESSAGE)
        if self.connected:
            return
        transport = self.config.get("transport", "simulator")
        try:
            if transport == "simulator":
                self._io: Any = _CarveraSimIO(self.config)
            elif transport == "serial":
                self._io = _CarveraSerialIO(self.config)
            elif transport == "usb":
                self._io = _CarveraUsbIO(self.config)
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
        self._transfer_closed = False
        self._transfer_in_progress = False
        self._unacked_command = ""  # 新连接上没有历史未应答指令
        self._io_reconnect_seen = int(getattr(self._io, "reconnect_count", 0) or 0)
        self._last_status = None
        self._last_diag = None
        self._last_status_ts = 0.0
        self._last_diag_ts = 0.0
        self._last_rx_monotonic = time.monotonic()
        self.connected = True
        endpoint = {
            "simulator": "内置仿真",
            "serial": f"串口 {getattr(self._io, 'port', '') or self.config.get('port', '')}@{self.config.get('baudrate', '')}",
            "usb": f"USB MakeraZ1 {getattr(self._io, 'endpoint', '')}",
            "tcp": f"TCP {self.config.get('host', '')}:{self.config.get('tcp_port', '')}",
        }.get(transport, transport)
        log_comm("EVT", f"连接建立：{endpoint}，CRC16 变体={self._variant}")
        expected_sn = str(self.config.get("expected_sn") or "").strip()
        if expected_sn and not self._sn_verified:
            timeout_ms = min(8000, max(1000, int(self.config.get("timeout_ms", 2000) or 2000)))
            try:
                raw_sn = self.request("sn-get", timeout_ms=timeout_ms)
            except ProtocolError as exc:
                self.close()
                raise ProtocolError(f"已连上设备但读取 SN 失败，按 expected_sn 配置拒绝使用：{exc}") from None
            pair = parse_kv_text(str(raw_sn))
            device_sn = (pair[1] if pair else str(raw_sn)).strip()
            if not device_sn or device_sn.lower() == "null" or device_sn != expected_sn:
                self.close()
                raise ProtocolError(
                    f"设备 SN 核对不一致：期望 {expected_sn}，实际 {device_sn or '空'}，已断开以防连错机器"
                )
            self._sn_verified = True
            log_comm("EVT", f"设备 SN 核对通过：{device_sn}")

    #: 上行帧类型 → 日志显示名
    _FRAME_NAMES = {
        PTYPE_STATUS_RES: "状态", PTYPE_DIAG_RES: "诊断", PTYPE_LOAD_INFO: "信息行",
        PTYPE_LOAD_FINISH: "收集结束", PTYPE_LOAD_ERROR: "错误", PTYPE_NORMAL_INFO: "信息",
        PTYPE_ALARM_INFO: "告警", PTYPE_FIRM_VER: "固件版本", PTYPE_FILE_START: "传输开始",
        PTYPE_FILE_VIEW: "文件摘要", PTYPE_FILE_DATA: "数据帧", PTYPE_FILE_END: "传输结束",
        PTYPE_FILE_CAN: "传输取消", PTYPE_FILE_RETRY: "重传请求", PTYPE_FILE_QUERY: "加工文件查询",
    }

    def _sync_io_generation(self) -> None:
        """底层传输自动重连后清空帧解析缓冲与待处理队列，避免旧半帧字节拼进新连接数据流。"""
        count = int(getattr(self._io, "reconnect_count", 0) or 0)
        if count and count != self._io_reconnect_seen:
            self._io_reconnect_seen = count
            self._parser = FrameParser(self._variant)
            self._pending.clear()
            self._dropped_seen = 0
            log_comm("EVT", "传输层已自动重连：已重置帧解析缓冲，丢弃旧连接残余字节")

    def _tx(self, frame: bytes, note: str) -> None:
        """发送一帧并记录通讯日志（敏感指令脱敏，且不落含密码的 hex 负载）。"""
        self._sync_io_generation()
        masked = bool(re.search(r"\bwlan\b", note, re.IGNORECASE))
        safe_note = redact_command(note)
        if not self._poll_quiet:
            log_comm("TX", safe_note, "<负载已脱敏>" if masked else frame.hex(" "))
        with self._tx_lock:
            self._io.write(frame)
        self._sync_io_generation()

    def _log_rx(self, frame: CarveraFrame) -> None:
        """记录一条上行帧：类型名 + 文本摘要；短负载附 hex 便于核对字节序/CRC。"""
        if self._poll_quiet:
            return
        name = self._FRAME_NAMES.get(frame.type, "未知")
        raw_text = frame.text[:120] if frame.payload else ""
        masked = bool(re.search(r"\bwlan\b", raw_text, re.IGNORECASE))
        summary = redact_command(raw_text)
        detail = "<负载已脱敏>" if masked else (frame.payload.hex(" ") if 0 < len(frame.payload) <= 32 else "")
        log_comm("RX", f"0x{frame.type:02X} {name}  {summary}".rstrip(), detail)

    def _note_rx_frame(self, frame: CarveraFrame) -> None:
        """任何上行帧到达都刷新最后收包时刻；状态/诊断帧顺便存入缓存供手动会话读取。"""
        self._last_rx_monotonic = time.monotonic()
        if frame.type == PTYPE_FIRM_VER:
            self._pushed_version = frame.text
            self._pushed_version_ts = self._last_rx_monotonic
        elif frame.type == PTYPE_STATUS_RES:
            try:
                self._last_status = parse_status(frame.text)
                self._last_status_ts = self._last_rx_monotonic
            except Exception:
                pass
        elif frame.type == PTYPE_DIAG_RES:
            try:
                self._last_diag = parse_diag(frame.text)
                self._last_diag_ts = self._last_rx_monotonic
            except Exception:
                pass
        elif frame.type == PTYPE_NORMAL_INFO and frame.text:
            for line in (part.strip() for part in frame.text.splitlines() if part.strip()):
                if re.match(r"^ALARM\b", line, re.IGNORECASE):
                    self._alarm_events.append((self._last_rx_monotonic, line))
                if re.match(r"^WP\s+power\s*:", line, re.IGNORECASE):
                    addr = _parse_probe_address(line)
                    if addr is not None:
                        self._wp_power_events.append((self._last_rx_monotonic, addr, line))
                if "VCAL" in line.upper() or line.startswith("VCalStatus"):
                    self._vcal_events.append((self._last_rx_monotonic, line))
                if _PAIR_RESULT_RE.search(line):
                    self._pair_result_events.append((self._last_rx_monotonic, line.strip()))
                chg = _WP_CHARGE_AUTO_RE.search(line)
                if chg:
                    self._wp_charge_events.append((self._last_rx_monotonic, chg.group(1).lower(), line.strip()))

    def _raise_if_cancelled(self) -> None:
        if self._cancel_event.is_set() and not self._in_cleanup.is_set():
            raise CommandInterrupted("设备通讯已被中止")

    def _sleep(self, seconds: float) -> None:
        """协议内部可中断 sleep：取消事件一置位立即抛 CommandInterrupted，不必等满轮询间隔。"""
        seconds = max(0.0, float(seconds))
        if self._cancel_event.wait(seconds) and not self._in_cleanup.is_set():
            raise CommandInterrupted("设备通讯已被中止")
        self._raise_if_cancelled()

    def begin_cleanup(self) -> None:
        """进入收尾清理保护：忽略并清掉中止取消标记，收尾指令照常下发（按深度计数，避免重叠清理提前解除保护）。"""
        with self._io_state_lock:
            self._cleanup_depth += 1
            self._in_cleanup.set()
        self._cancel_event.clear()

    def end_cleanup(self) -> None:
        with self._io_state_lock:
            self._cleanup_depth = max(0, self._cleanup_depth - 1)
            if self._cleanup_depth == 0:
                self._in_cleanup.clear()

    def interrupt(self, send_abort: bool = True) -> None:
        """立即停止在途等待并在设备正执行指令时实时下发停机（不持有 _io_lock，可跨线程调用）。

        文件传输期间不往 0xB1~0xB4 数据流里插文本 abort：本地取消事件会让传输线程抛出并在
        收尾里发 0xB5 取消帧。默认下发 abort（A1S 加工中内联应答、停 SD 播放且留在 Idle）；
        需要连非播放运动一起硬停时可将 config.interrupt_estop 设为 True（改发 0x18，设备进 Alarm）。
        """
        if self._in_cleanup.is_set():
            return  # 收尾保护期间不置取消标记：否则 end_cleanup 后残留的取消事件会误杀后续指令
        self._cancel_event.set()
        if self._transfer_in_progress:
            log_comm("EVT", "文件传输中收到中止：本地取消已生效，将由传输收尾发送 0xB5 取消帧")
            return
        with self._io_state_lock:
            in_flight = self._io_holders > 0
        if send_abort and in_flight and not self._in_cleanup.is_set() and not self._released:
            command = CMD_ESTOP if self.config.get("interrupt_estop") else "abort"
            try:
                self.send_realtime(command)
            except Exception as exc:  # noqa: BLE001 - 本地中断已置位，设备侧停机下发失败只记日志
                log_comm("EVT", f"中止时实时下发 {command!r} 停机失败（忽略，本地仍立即退出）：{exc}")

    @contextmanager
    def _io_guard(self) -> Iterator[None]:
        """设备访问互斥：整个“发送→收齐响应”过程持有锁，超时按设备忙报错。"""
        self._raise_if_cancelled()
        if not self._io_lock.acquire(timeout=self.IO_LOCK_TIMEOUT_S):
            self._raise_if_cancelled()
            raise ProtocolError("设备正忙：上一条指令尚未执行完，请稍后重试")
        with self._io_state_lock:
            self._io_holders += 1
        try:
            self._raise_if_cancelled()
            yield
        finally:
            with self._io_state_lock:
                self._io_holders -= 1
            self._io_lock.release()

    def _drain_quick(self) -> None:
        """高频连续轮询之间的轻量清缓冲：只收已到达字节（1ms 超时、最多 3 轮），不做每轮 20ms 阻塞等待。

        清掉的异步文本（WP power / VCAL 等）照常经 _note_rx_frame 记入事件缓存，不丢判据事件。
        """
        self._pending.clear()
        deadline = time.monotonic() + 0.005
        for _ in range(3):
            data = self._io.read(0.001)
            self._sync_io_generation()
            if not data:
                break
            for frame in self._parser.feed(data):
                self._note_rx_frame(frame)
            if time.monotonic() >= deadline:
                break

    def _drain_stale_frames(self) -> None:
        """发送前丢弃滞留帧（上一指令超时后的迟到响应等），避免被当作本指令的响应。"""
        self._pending.clear()
        while True:
            try:
                data = self._io.read(0.02)
                self._sync_io_generation()
            except ProtocolError as exc:
                # TCP 连接已被设备断开：下一次发送会自动重连
                log_comm("EVT", f"读取滞留帧时连接已失效（下次发送自动重连）：{exc}")
                return
            if not data:
                return
            for frame in self._parser.feed(data):
                self._note_rx_frame(frame)
                self._note_late_ok(frame)
                if self._poll_quiet and frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                    continue
                name = self._FRAME_NAMES.get(frame.type, "未知")
                log_comm("EVT", f"丢弃滞留帧 0x{frame.type:02X} {name}  {frame.text[:60]}".rstrip())

    def request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000, options: dict[str, Any] | None = None) -> Any:
        """下发指令并等待响应：? / diagnose 返回解析字典，其余返回 0x90 响应文本。

        - G/M 代码行等到固件分发器补充的终帧（通常为 ok）才返回；
        - ls/mkdir/rm/mv/wlan 为收集模式：聚合 0x83 信息行直到 0x84 结束（0x85 抛错）；
        - 设备以 error/ALARM 开头的应答、0x85 错误帧、0x91 告警帧都按 ProtocolError 抛出；
        - 与本指令无关的状态/诊断帧（滞留或设备主动上送）跳过不消费。

        options 仅为与通用协议保持同一签名，Carvera 规约自带组帧，不使用。
        """
        with self._io_guard():
            return self._request(data, encoding, timeout_ms)

    def _request(self, data: Any, encoding: str | None = None, timeout_ms: int = 1000,
                 include_info: bool = False, *, drain: bool | str = True) -> Any:
        """request 的无锁实现：发送指令帧并分派响应（状态/诊断/文本/G 代码/收集模式）。

        include_info=True 时 G/M 代码把分发器终帧之前的信息行一并返回（按行拼接），
        供 raw 动作在弹窗/报告里展示固件原文（如 ATC loosed!、M376 结果行、M942 提示行）。
        drain=False 用于连续轮询间隔：只做毫秒级快清缓冲，省去每轮 20ms 阻塞清理；
        drain="none" 仅限调用方刚完成预清理并建立事件时间戳基线后的内部原子序列。
        """
        self.connect()
        if drain == "none":
            pass
        elif drain:
            self._drain_stale_frames()
        else:
            self._drain_quick()
        command = str(data).strip()
        if command.upper() == "VCALSTART":
            self._vcal_events.clear()
        # 白名单按首词匹配（ALWAYS_ALLOWED 放的是指令头，多词指令如 “play /sd/x.nc” 取首词判断）
        head = command.partition(" ")[0]
        probe = head in self.ALWAYS_ALLOWED
        if not probe:
            self._settle_unacked(command)
        msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
        self._tx(pack_frame(msg_type, command.encode(), self._variant), f"指令 {command}")
        # 应答预算从帧真正写完后开始算：避免底层慢重连耗尽 deadline 导致刚发完就判超时
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            if head in self.COLLECT_COMMANDS:
                return self._collect_load(deadline)
            if command[:1] in self.GCODE_LINE_PREFIXES:
                terminal, info = self._request_gcode(deadline)
                if self._atc_queued(command, info):
                    atc_info: list[str] = []
                    terminal = self._wait_atc_done(atc_info)
                    if include_info and atc_info:
                        # ATC 脚本执行期间固件打印的进度/结果行（如调平 Max deviation）也并入原文
                        info.extend(atc_info)
                elif self.LASER_ENTER_RE.match(command):
                    done = self._wait_laser_atc(info)
                    if done is not None:
                        terminal = done
                elif re.match(r"^G28(?:\s|$)", command):
                    self._wait_home_tail()
                set_tool = self.SET_TOOL_RE.match(command)
                if set_tool:
                    # 刀号已写进固件，等 ? 回读跟上（真机状态串刷新滞后）再返回，后面紧跟的读状态才是新值
                    self._settle_readback(
                        lambda: self._status_probe(self.READBACK_PROBE_MS),
                        [("tool.number", int(set_tool.group(1)))], f"M493.2T{set_tool.group(1)}", timeout_ms,
                    )
                if include_info and info:
                    return "\n".join([*info, str(terminal)])
                return terminal
            if head in {"abort", "suspend", "resume"}:
                return self._player_request(head, deadline)
            if command == "$H":
                result = self._request_text(deadline, command)
                # 固件回 ok 后由 ATCHandler::on_main_loop 补一行 “G28 means goto clearance position…” 并去间隙位：
                # 这行是 $H 的异步尾行，等它到达再返回，别留到下一次请求里污染应答
                self._wait_home_tail()
                return result
            return self._request_text(deadline, command)
        except ProtocolError as exc:
            timed_out = str(exc).startswith(self.TIMEOUT_MESSAGE)
            if timed_out and not probe:
                # 没等到终帧：设备可能还在执行它（固件执行完才回 ok），记下来供下次下发前判定
                self._unacked_command, self._unacked_since = command, time.monotonic()
            hint = self.SILENT_HINTS.get(head)
            # 固件在特定状态下对个别指令不应答：超时不是通讯故障，把原因带出来
            if timed_out and hint:
                raise ProtocolError(f"{exc}（{hint}）") from None
            if timed_out and not probe:
                # 探测一次状态：设备忙（仍在执行）/Alarm（被忽略）/空闲未应答（可能不支持）分开说。
                # 逃生命令（abort/estop/$X/reset）超时不做忙闲分类——它们超时就是真的无响应
                raise self._classify_timeout(exc) from None
            raise

    def _is_async_push(self, text: str) -> bool:
        """文本帧是否全部由固件主动推送的异步行组成（见 ASYNC_PUSH_PATTERNS）。"""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return bool(lines) and all(
            any(pattern.match(line) for pattern in self.ASYNC_PUSH_PATTERNS) for line in lines
        )

    def _expects_push_line(self, command: str, text: str) -> bool:
        """当前指令是否本身就在等这类异步行（get wp 在旧固件上靠 Q 查询，应答就是 WP power 行）。"""
        if command.startswith("get wp"):
            return text.startswith(("WP power:", "WP voltage:"))
        return False

    def _request_text(self, deadline: float, command: str) -> Any:
        """普通文本指令：返回第一个 0x90 应答；? / diagnose 返回解析后的字典。

        固件会主动推送异步 0x90 行（WP 电压/地址、Done ATC、G28 means… 等，见 ASYNC_PUSH_PATTERNS），
        等待时跳过并记日志；?/diagnose 由专门帧类型应答，任何 0x90 文本帧都跳过并继续等对应帧。
        get wp 特地等到带地址的应答行：新固件 Probe Addr:[%u]，旧固件 WP power: [...], addr: [%u]；
        中间的 ok/提示行跳过（防止把 ok 当回读结果导致地址提取失败）。
        """
        seen: list[str] = []
        while True:
            try:
                frame = self._wait_frame(deadline)
            except ProtocolError as exc:
                if command.startswith("get wp") and seen:
                    raise ProtocolError(f"{exc}（设备已输出：{' / '.join(seen[-3:])}）") from None
                raise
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
            if frame.type == PTYPE_FIRM_VER:
                # 固件每 5 秒主动推送的 0x71 版本帧（负载形如 1.1.4），只作版本缓存，绝不当指令应答
                continue
            if frame.type == PTYPE_NORMAL_INFO:
                text = frame.text
                if command in {CMD_STATUS, "diagnose"}:
                    self._note_late_ok(frame)
                    if text:
                        log_comm("EVT", f"跳过异步/无关文本帧：{text[:80]}")
                    continue
                if command.startswith("get wp"):
                    if re.match(r"^error\b", text, re.IGNORECASE):
                        raise ProtocolError(f"设备返回错误：{text}")
                    if _parse_probe_address(text) is not None:
                        return text.strip()
                    if text.strip():
                        seen.append(text.strip()[:60])
                        log_comm("EVT", f"跳过 get wp 非地址行：{text[:80]}")
                    continue
                if text and self._is_async_push(text) and not self._expects_push_line(command, text):
                    log_comm("EVT", f"跳过异步推送行：{text[:80]}")
                    continue
                # SimpleShell 的失败应答以 error: 开头；0x90 的 ALARM: 告警行同样不能当成功结果返回
                # （急停在 GRBL 模式下固件回的 ALARM: Abort during cycle 例外，它是停机的正常确认）
                if re.match(r"^ALARM\b", text, re.IGNORECASE):
                    if command == CMD_ESTOP:
                        return text
                    raise ProtocolError(f"设备返回错误：{text}")
                if re.match(r"^error\b", text, re.IGNORECASE):
                    raise ProtocolError(f"设备返回错误：{text}")
                return text
            # 其余帧类型（文件传输等）与当前请求无关，丢弃继续等待

    def _request_gcode(self, deadline: float) -> tuple[str, list[str]]:
        """G/M 代码行：等到分发器补充的终帧（ok/error）再返回，而不是第一个信息帧。

        固件各模块可能先打印若干 0x90 信息帧（如 M6 的“Start atc, old tool: T3, new tool: T5”、
        M220 的“Speed factor at 100.00 %”），最后由 GcodeDispatch 统一回一行 ok。返回 (终帧文本,
        信息行列表)——终帧通常为 ok；信息帧以 error/ALARM 开头说明执行失败，直接按设备错误抛出。
        信息行供调用方判断 ATC 脚本是否已入队（见 ATC_START_MARKERS）。
        """
        info: list[str] = []
        while True:
            try:
                frame = self._wait_frame(deadline)
            except ProtocolError as exc:
                seen = f"（设备已输出：{' / '.join(info[:3])}）" if info else ""
                raise ProtocolError(f"{exc}{seen}") from None
            if frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                continue  # 滞留的状态/诊断帧与当前指令无关
            if frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
            if frame.type == PTYPE_LOAD_ERROR:
                raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")
            if frame.type != PTYPE_NORMAL_INFO:
                continue
            lines = [line.strip() for line in frame.text.splitlines() if line.strip()]
            failure = next((line for line in lines if self.FAILURE_TEXT.match(line)), None)
            if failure:
                raise ProtocolError(f"设备返回错误：{failure}")
            terminal = next((line for line in lines if self.TERMINAL_OK.match(line)), None)
            if terminal:
                return terminal, info
            info.extend(lines)

    def _atc_queued(self, command: str, info: list[str]) -> bool:
        """ATC 类指令是否真的把脚本排入了固件队列（决定要不要等 Done ATC）。"""
        if not self.ATC_COMMAND_RE.match(command):
            return False
        if command.startswith(("M491", "M495.3")):
            return True
        return any(marker in line for line in info for marker in self.ATC_START_MARKERS)

    def _wait_async_line(
        self, deadline: float, matcher: re.Pattern[str], timeout_message: str,
        abort_pattern: re.Pattern[str] | None = None,
        info_out: list[str] | None = None,
        quiet: bool = False,
    ) -> str:
        """等待固件异步推送的结果/终行（0x90 文本帧）：跳过状态/诊断帧与无关行，命中返回该行。

        失败/中断行（FAILURE_TEXT，或 abort_pattern 命中的行如 Kernel is halted!）按设备错误抛出；
        超时抛 ProtocolError(timeout_message + 期间输出的前几行)。
        info_out 非空时把等待期间收到的无关行也按原顺序追加进去（ATC 脚本执行输出供 include_info 展示/解析）。
        quiet=True 时超时不写“等待设备响应超时”错误日志（超时本身是正常结果的探测窗口）。
        """
        info: list[str] = []
        while True:
            try:
                frame = self._wait_frame(deadline, quiet=quiet)
            except ProtocolError as exc:
                if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise
                seen = f"（期间设备输出：{' / '.join(info[:3])}）" if info else ""
                raise ProtocolError(f"{timeout_message}{seen}") from None
            if frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                continue  # 主动上送的状态/诊断帧与等待无关
            if frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
            if frame.type == PTYPE_LOAD_ERROR:
                raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")
            if frame.type != PTYPE_NORMAL_INFO:
                continue
            for line in (part.strip() for part in frame.text.splitlines() if part.strip()):
                if matcher.search(line):
                    return line
                if abort_pattern is not None and abort_pattern.match(line):
                    raise ProtocolError(f"设备返回错误：{line}")
                if self.FAILURE_TEXT.match(line):
                    raise ProtocolError(f"设备返回错误：{line}")
                info.append(line)
                if len(info) > 20:  # 只留最近若干行做诊断输出
                    info.pop(0)
                if info_out is not None:
                    info_out.append(line)
                    if len(info_out) > 200:
                        info_out.pop(0)

    def _wait_atc_done(self, info_out: list[str] | None = None) -> str:
        """ATC 脚本（M6T/M491/M495…）入队后等固件异步推送 “Done ATC”，返回该行。

        固件 ATCHandler::on_main_loop 逐步执行 script_queue：每一步把脚本行与它自己的 ok 打到
        控制台，队列清空且回到间隙位后打 “Done ATC”。ok 只是入队确认，Done ATC 才是完成信号。
        info_out 非空时收集脚本执行期间打印的所有行（如调平的 Max deviation）。
        等到之后还要等一次回读稳定（_settle_atc_readback）：流程常在换刀/校准后立刻读刀号或 TLO。
        """
        deadline = time.monotonic() + self.ATC_RESULT_WAIT_S
        done = self._wait_async_line(
            deadline, self.ATC_DONE_LINE,
            f"等待 ATC 脚本完成超时：{self.ATC_RESULT_WAIT_S:.0f}s 内未收到 Done ATC 完成行",
            abort_pattern=self.ATC_ABORT_TEXT,
            info_out=info_out,
        )
        tail: list[str] = []
        self._read_tail(tail, self.TAIL_READ_S)
        tail_lines = [part.strip() for text in tail for part in text.splitlines() if part.strip()]
        if info_out is not None and tail_lines:
            info_out.extend(tail_lines[-50:])
        trailing_error = next(
            (line for line in tail_lines if self.FAILURE_TEXT.match(line) or self.ATC_ABORT_TEXT.match(line)),
            None,
        )
        if trailing_error:
            raise ProtocolError(f"ATC 脚本 Done ATC 后设备报错：{trailing_error}")
        self._settle_atc_readback()
        return done

    def _laser_atc_started(self, first: str, info: list[str]) -> str:
        """换刀脚本的首行到手后的收尾：失败/中断行直接报错，Done ATC 直接收工，否则等到 Done ATC。"""
        info.append(first)
        # 首行本身是失败/中断行时等不到 Done ATC 了（_wait_async_line 命中即返回，没走这两项检查）
        if self.ATC_ABORT_TEXT.match(first) or self.FAILURE_TEXT.match(first):
            raise ProtocolError(f"设备返回错误：{first}")
        if self.ATC_DONE_LINE.match(first):
            return first
        return self._wait_atc_done(info)

    def _status_probe(self, timeout_ms: int) -> dict[str, Any] | None:
        """持锁期间查一次状态（? 属逃生命令，忙时也应答）；超时返回 None。"""
        self._tx(pack_frame(PTYPE_CTRL_SINGLE, CMD_STATUS.encode(), self._variant), f"指令 {CMD_STATUS}")
        try:
            result = self._request_text(time.monotonic() + timeout_ms / 1000, CMD_STATUS)
        except ProtocolError as exc:
            if str(exc).startswith(self.TIMEOUT_MESSAGE):
                return None
            raise
        return result if isinstance(result, dict) else None

    def _settle_atc_readback(self) -> None:
        """Done ATC 之后等 ? 回读稳定再放行后面的指令 / 读状态。

        换刀脚本的末尾常是 M493.2 改刀号，而真机 ? 里的刀号 / TLO 要在 ok 之后几十到一百多毫秒才刷新
        （2026-12-19 A1SATC 实测 20~111ms）：紧跟的 status 会读到换刀前的旧值，流程里「换刀后刀号应为 T2」
        时好时坏，对刀回差这类比较两次 TLO 的项还会拿旧值算出偏小的极差。这里隔 ATC_READBACK_GAP_S 读两次，
        状态与刀号 / TLO 两次一致才算稳定；读不到（老固件 / 链路忙）就放过，回读不让换刀指令本身报错。
        内置仿真器的状态即时生效，不必等。
        """
        if self.config.get("transport", "simulator") == "simulator":
            return
        deadline = time.monotonic() + self.ATC_READBACK_SETTLE_S
        previous = self._status_probe(self.ATC_READBACK_PROBE_MS)
        while previous is not None:
            self._sleep(self.ATC_READBACK_GAP_S)
            current = self._status_probe(self.ATC_READBACK_PROBE_MS)
            if current is None or self._readback_signature(current) == self._readback_signature(previous):
                return
            previous = current
            if time.monotonic() >= deadline:
                return

    @staticmethod
    def _readback_signature(status: dict[str, Any]) -> tuple[Any, Any]:
        """回读稳定判定看的字段：机器状态与刀号 / TLO（换刀脚本只改这些）。"""
        return status.get("state"), status.get("tool")

    def _fixed_command(self, operation: str, timeout: int) -> Any:
        """FIXED_COMMANDS 直发；激光模式 / 测试模式位在真机 ? 回读里有零点几秒滞后，等回读跟上再返回。"""
        result = self.request(self.FIXED_COMMANDS[operation], timeout_ms=timeout)
        expected = self.LASER_READBACK.get(operation)
        if expected:
            self._settle_readback(
                lambda: self.request(CMD_STATUS, timeout_ms=min(timeout, self.READBACK_PROBE_MS)),
                expected, operation, timeout,
            )
        return result

    def _settle_readback(self, read: Callable[[], dict[str, Any] | None], expected: list[tuple[str, Any]],
                         what: str, timeout_ms: int) -> None:
        """等 ? 回读与期望一致（真机状态串刷新滞后）：全部满足即返回。

        该固件的状态里没有这个字段时无从等待，直接放过。超时抛错并带上最后读到的值：指令已应答 ok
        却迟迟读不到，多半是设备没执行——别让流程后面的断言去读旧值、报一条看不懂的失败。
        """
        limit_s = min(timeout_ms, self.READBACK_SETTLE_MS) / 1000
        deadline = time.monotonic() + limit_s
        last: dict[str, Any] = {}
        while True:
            try:
                status = read()
            except ProtocolError as exc:
                if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise
                status = None
            if status is not None:
                pending = []
                last = {}
                for path, want in expected:
                    try:
                        actual = resolve_path(status, path)
                    except (KeyError, IndexError, TypeError):
                        continue
                    last[path] = actual
                    if actual != want:
                        pending.append(path)
                if not pending:
                    return
            if time.monotonic() >= deadline:
                raise ProtocolError(
                    f"{what}：固件已应答，但 {limit_s:.1f}s 内状态回读没变成期望值"
                    f"（期望 {dict(expected)}，最后读到 {last or '无'}）"
                )
            self._sleep(self.READBACK_POLL_S)

    def _wait_laser_atc(self, info: list[str]) -> str | None:
        """M321 之后固件有没有顺带排换刀脚本：排了就等到 Done ATC（返回该行），没排返回 None。

        刀号不是 8888 时固件在 M321 里附带下发 M6T8888，ATCHandler 把换刀脚本排进队列后立即回 ok，
        脚本由 on_main_loop 异步执行、结束才推 Done ATC（手动换刀机型实测 80s 左右，要等操作员按主按钮）。
        M6T8888 以 NullStream 派发，ATC_START_MARKERS 那些起始行收不到；而且实机上脚本头几步（走位）
        可能好几秒不出文本（2026-12-19 真机：1~3s 后才见第一行）。所以在 LASER_ATC_WATCH_S 里分片盯：
        ① 等到文本行（脚本行 / 换刀提示）→ 已入队，等脚本跑完，输出并入 info（raw 带 include_info 时能看到
        “Please install manual tool T8888…”原文）；
        ② 一片安静就查一次状态：离开 Idle（Tool/Run）→ 换刀已经开始，同样等到 Done ATC；Alarm → 报错。
        全程安静且 Idle 才算没排（刀号本来就是 8888，M6T 是空操作）。首行是 ALARM/中断行按设备错误抛出。
        """
        deadline = time.monotonic() + self.LASER_ATC_WATCH_S
        while True:
            slice_deadline = min(deadline, time.monotonic() + self.LASER_ATC_POLL_INTERVAL_S)
            try:
                # quiet：安静是正常结果（刀号已是 8888），不记超时错误日志
                return self._laser_atc_started(
                    self._wait_async_line(slice_deadline, self.LASER_ATC_ANY_LINE, self.TIMEOUT_MESSAGE, quiet=True),
                    info,
                )
            except ProtocolError as exc:
                if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise
            status = self._status_probe(self.LASER_ATC_PROBE_MS)
            if status is not None:
                state = str(status.get("state", "")).strip().upper()
                spindle = status.get("spindle") if isinstance(status.get("spindle"), dict) else {}
                spindle_on = float(spindle.get("current") or 0) > 50  # 主轴真在转时 Run 不算换刀走位
                if state == "ALARM":
                    raise ProtocolError(f"进入激光模式后设备进入 Alarm 状态（停机原因代码 {status.get('halt_reason')}）")
                if state in self.BUSY_STATES and not spindle_on:
                    return self._wait_atc_done(info)  # 离开 Idle：换刀脚本已经在跑，等它结束
            if time.monotonic() >= deadline:
                return None

    def _laser_enter(self, timeout: int) -> str:
        """进激光模式（M321.2）：子码 2 跳过固件裸 M321 附带的 M6T8888/M6T-1 换刀和 G92.5Z0 偏移改动。

        A1S v0.0.13 二进制 0x28df0 实证：子码==2 直接打印 turning laser mode on 并返回，不改刀号、
        不排换刀脚本；刀号 T8888 由上层装刀/流程按需显式设定，协议层不再私自改刀号。
        """
        try:
            status = self.request(CMD_STATUS, timeout_ms=min(timeout, self.LASER_PRECHECK_TIMEOUT_MS))
            laser = status.get("laser") if isinstance(status, dict) else None
        except ProtocolError as exc:
            if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                raise
            laser = None
        if isinstance(laser, dict) and laser.get("mode"):
            log_comm("EVT", "laser_enter：设备已在激光模式，不重复下发 M321.2")
            return "ok"
        result = self.request(self.FIXED_COMMANDS["laser_enter"], timeout_ms=timeout)
        self._settle_readback(
            lambda: self.request(CMD_STATUS, timeout_ms=min(timeout, self.READBACK_PROBE_MS)),
            [("laser.mode", 1)], "laser_enter", timeout,
        )
        return result

    def _wait_home_tail(self) -> None:
        """消费 $H / G28 的异步尾行 “G28 means goto clearance position on CARVERA”。

        带 deadline 等待；超时视为该固件不打印这行（如 grbl 模式 $H 发 G28.2），记日志不报错。
        """
        timeout_message = f"未收到 $H 间隙位提示行（G28 means…；{self.HOME_G28_WAIT_S:.0f}s 超时）"
        try:
            self._wait_async_line(
                time.monotonic() + self.HOME_G28_WAIT_S, self.HOME_G28_LINE, timeout_message,
            )
        except ProtocolError as exc:
            if not str(exc).startswith(timeout_message):
                raise
            log_comm("EVT", f"未收到 $H 异步尾行（已放过）：{exc}")

    def _player_request(self, command: str, deadline: float) -> str:
        """abort/suspend/resume：应答是多帧文本，结果在最后的终行（固件 1.0.9 / 1.1.4 一致）。

        - abort：内部派发 M5 先产生一帧 ok，随后 “Aborted playing or paused file. ”；
        - suspend：“Suspending , waiting for queue to empty...” … “Suspended, resume to continue playing”；
        - resume：“Resuming playing...” … “Playing file resumed”。
        指令已由 _request 发出；这里等到终行再返回（返回终行文本）。拒绝行（Not currently playing 等）
        原样作为结果返回（execute 操作由 _checked_request 按设备拒绝抛错；raw 指令可自行忽略，
        如加工可能已自然结束时的兜底 abort）；HALT 中断行（Aborted by halt 等）按错误抛出。
        """
        result_pattern = self.PLAYER_RESULT_PATTERNS[command]
        refusal_pattern = self.PLAYER_REFUSAL_PATTERNS[command]
        abort_pattern = self.PLAYER_ABORT_PATTERNS[command]
        info: list[str] = []
        while True:
            try:
                frame = self._wait_frame(deadline)
            except ProtocolError as exc:
                seen = f"（设备已输出：{' / '.join(info[:3])}）" if info else ""
                raise ProtocolError(f"{exc}{seen}") from None
            if frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                continue
            if frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
            if frame.type == PTYPE_LOAD_ERROR:
                raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")
            if frame.type != PTYPE_NORMAL_INFO:
                continue
            for line in (part.strip() for part in frame.text.splitlines() if part.strip()):
                if result_pattern.match(line) or refusal_pattern.match(line):
                    return line
                if abort_pattern.match(line):
                    raise ProtocolError(f"设备返回错误：{line}")
                if self.FAILURE_TEXT.match(line):
                    raise ProtocolError(f"设备返回错误：{line}")
                info.append(line)

    def _estop_now(self, timeout_ms: int) -> str:
        """实时急停（0x18 单字节）：调用方已持 _io_lock，发完帧后收停机文本回执或确认进入 Alarm。

        固件在 GRBL 模式下回 ``ALARM: Abort during cycle``，非 GRBL 回 ``HALTED, M999 or $X...``；
        两种都认作停机回执，不把它误判成指令错误。超时只说明回执没等到，0x18 本身已经发出。
        """
        self._drain_stale_frames()
        self.send_realtime(CMD_ESTOP)
        deadline = time.monotonic() + max(500, min(int(timeout_ms), 5000)) / 1000
        while True:
            try:
                frame = self._wait_frame(deadline, quiet=True)
            except ProtocolError:
                break
            if frame.type == PTYPE_NORMAL_INFO:
                text = frame.text
                if self._is_async_push(text):
                    continue
                return text
            if frame.type == PTYPE_STATUS_RES:
                state = str(self._last_status.get("state", "")).upper() if self._last_status else ""
                if state == "ALARM":
                    return "HALTED, M999 or $X to exit HALT state"
            elif frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")
        return "急停指令（0x18）已实时下发，未收到停机文本回执，请核对设备当前状态"

    def _spindle_speed(self, params: dict[str, Any]) -> dict[str, Any]:
        """设置主轴转速，轮询固件反馈的 spindle.current 直到稳定，再判断转速区间。

        固件转速上升需要时间且实际转速会抖动：不能拿“第一次进入区间”当达标（升速途中
        必然穿过区间边缘）。这里连续取 ``samples`` 次状态读数，全部落在 ``expected``
        范围内且极差 ≤ ``tolerance`` 才算稳定；同时记录首次进入范围的耗时 ``first_ms``
        与稳定完成耗时 ``stable_ms``（从下发 M3 指令起按固件反馈计算，用于 0→24000 升速时间）。
        """
        raw_rpm = params.get("rpm")
        if isinstance(raw_rpm, bool) or raw_rpm in (None, ""):
            raise ProtocolError("spindle_speed 需要 rpm 参数")
        try:
            rpm_float = float(raw_rpm)
            if not rpm_float.is_integer():
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ProtocolError("spindle_speed 的 rpm 必须是整数") from None
        rpm = int(rpm_float)
        if not 0 <= rpm <= 30000:
            raise ProtocolError("spindle_speed 的 rpm 范围为 0~30000")
        raw_expected = params.get("expected")
        if raw_expected in (None, ""):
            low, high = (0.0, 50.0) if rpm == 0 else (rpm * 0.95, rpm * 1.05)
        else:
            expected = _coerce_wait_expected(raw_expected)
            if (
                not isinstance(expected, (list, tuple)) or len(expected) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in expected)
            ):
                raise ProtocolError("spindle_speed 的 expected 必须是 [下限, 上限]（留空按目标 ±5%）")
            low, high = float(expected[0]), float(expected[1])
            if low > high:
                raise ProtocolError("spindle_speed 的 expected 下限不能大于上限")
        try:
            tolerance_value = params.get("tolerance")
            if tolerance_value in (None, ""):
                tolerance = max(50.0, rpm * 0.02)
            else:
                tolerance = abs(float(tolerance_value))
            if tolerance <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ProtocolError("spindle_speed 的 tolerance 必须大于 0") from None
        try:
            samples_value = params.get("samples")
            samples = 3 if samples_value in (None, "") else int(samples_value)
        except (TypeError, ValueError):
            raise ProtocolError("spindle_speed 的 samples 必须是整数") from None
        if not 1 <= samples <= 20:
            raise ProtocolError("spindle_speed 的 samples 范围为 1~20")
        poll_ms = params.get("poll_ms")
        if poll_ms in (None, ""):
            poll_ms = 500
        try:
            poll_s = max(20, min(5000, int(poll_ms))) / 1000
        except (TypeError, ValueError):
            raise ProtocolError("spindle_speed 的 poll_ms 必须是整数") from None
        timeout_value = params.get("timeout_ms")
        if timeout_value in (None, ""):
            timeout_ms = 60000
        else:
            try:
                timeout_ms = int(timeout_value)
            except (TypeError, ValueError):
                raise ProtocolError("spindle_speed 的 timeout_ms 必须是整数") from None
        if timeout_ms <= 0:
            raise ProtocolError("spindle_speed 的 timeout_ms 必须大于 0")

        initial = self.request(CMD_STATUS, timeout_ms=min(timeout_ms, 5000))
        initial_state = str(initial.get("state", "")).strip()
        if initial_state.upper() == "ALARM":
            raise ProtocolError(
                f"设备处于 Alarm 状态{self._halt_detail(initial.get('halt_reason'))}，无法设置主轴转速"
            )
        start_rpm = initial.get("spindle", {}).get("current")
        try:
            start_rpm = float(start_rpm) if start_rpm is not None else None
        except (TypeError, ValueError):
            start_rpm = None
        started_at = time.monotonic()
        self.request(f"M3 S{rpm}", timeout_ms=timeout_ms)
        deadline = started_at + timeout_ms / 1000
        window: list[float] = []
        recent: list[float] = []
        first_ms: int | None = None
        stable_ms: int | None = None
        last_state = initial_state
        last_error = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                status = self.request(CMD_STATUS, timeout_ms=max(1, min(int(remaining * 1000), 1000)))
            except ProtocolError as exc:
                last_error = str(exc)
                wait_s = min(poll_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    self._sleep(wait_s)
                continue
            state = str(status.get("state", "")).strip()
            last_state = state or last_state
            if state.upper() == "ALARM":
                raise ProtocolError(
                    f"设置主轴 {rpm} 转过程中设备进入 Alarm 状态{self._halt_detail(status.get('halt_reason'))}"
                )
            current = status.get("spindle", {}).get("current")
            if isinstance(current, bool) or not isinstance(current, (int, float)):
                last_error = f"状态报文缺少主轴实际转速（S 字段）：{current!r}"
                wait_s = min(poll_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    self._sleep(wait_s)
                continue
            current = float(current)
            elapsed_ms = int((time.monotonic() - started_at) * 1000)
            recent.append(current)
            if len(recent) > 8:
                recent.pop(0)
            if low <= current <= high:
                if first_ms is None:
                    first_ms = elapsed_ms
                window.append(current)
                if len(window) > samples:
                    window.pop(0)
                if len(window) == samples and (max(window) - min(window)) <= tolerance:
                    stable_ms = elapsed_ms
                    break
            else:
                window.clear()  # 脱离目标范围：重新累计连续稳定样本
            wait_s = min(poll_s, max(0.0, deadline - time.monotonic()))
            if wait_s > 0:
                self._sleep(wait_s)
        if stable_ms is None:
            span = f"{max(window) - min(window):.1f}" if len(window) >= 2 else "未知"
            detail = (
                f"目标 {rpm} rpm，范围 {low:g}~{high:g}，稳定要求连续 {samples} 次极差 ≤{tolerance:g} rpm；"
                f"最近读数 {[round(v, 1) for v in recent[-6:]]}（当前窗口极差 {span}），"
                f"最后状态 {last_state or '未知'}"
            )
            if last_error:
                detail += f"，最后错误 {last_error}"
            raise ProtocolError(f"等待主轴转速稳定超时（{timeout_ms} ms）：{detail}")
        final_rpm = window[-1]
        jitter = max(window) - min(window) if len(window) >= 2 else 0.0
        return {
            "target": rpm,
            "rpm": round(final_rpm, 1),
            "start_rpm": None if start_rpm is None else round(start_rpm, 1),
            "expected": [low, high],
            "tolerance": tolerance,
            "samples": samples,
            "values": [round(value, 1) for value in window],
            "jitter": round(jitter, 1),
            "first_ms": first_ms,
            "stable_ms": stable_ms,
            "stable_s": round(stable_ms / 1000, 2),
            "elapsed_ms": stable_ms,
            "state": last_state,
            "temp": status.get("spindle", {}).get("temp"),
        }

    #: M470 / 接收端 S 命令帧禁用的地址值：0 与 0xFFFF(广播) 保留；字节含 0x23('#') 会让接收端 S 状态机
    #: 提前当结束符处理并丢弃整条改址命令；0x0A/0x0D 会截断 A 回报行。
    _PROBE_RESERVED_ADDRESSES = {0, 0xFFFF}
    _PROBE_FRAME_BREAK_BYTES = {0x0A, 0x0D, 0x23}

    def _probe_address(self, params: dict[str, Any]) -> dict[str, Any]:
        """无线探针地址设置/回读（M470 S<addr> + get wp），可选核对真实接收端回报的 WP power 地址。

        A1S v0.0.13 的 get wp 只打印主板本地 RAM 的 probe_addr（M470 写完本地立即就变），并不能证明
        无线接收模块真的收到了 S 改址；接收端 S 处理完成后会异步回 A 行，主板打印 WP power: [..], addr: [N]。
        verify_receiver=True 时同时等到这条来自接收端的 WP power 地址回报（与期望一致）才算通过。
        """
        raw_timeout = params.get("timeout_ms")
        if raw_timeout in (None, ""):
            timeout_ms = 5000
        else:
            try:
                timeout_ms = int(raw_timeout)
            except (TypeError, ValueError):
                raise ProtocolError("probe_address 的 timeout_ms 必须是整数毫秒") from None
            if timeout_ms <= 0:
                raise ProtocolError("probe_address 的 timeout_ms 必须大于 0")
        verify_receiver = bool(params.get("verify_receiver", False))
        raw_address = params.get("address")
        requested: int | None = None
        effective: int | None = None
        t0 = 0.0
        if raw_address not in (None, ""):
            if isinstance(raw_address, bool):
                raise ProtocolError("probe_address 的 address 必须是整数")
            try:
                value = float(raw_address)
                if not value.is_integer():
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise ProtocolError("probe_address 的 address 必须是整数") from None
            requested = int(value)
            if not 0 <= requested <= 0xFFFFFFFF:
                raise ProtocolError("probe_address 的 address 必须在 0~4294967295 之间")
            effective = requested & 0xFFFF
            lo, hi = effective & 0xFF, (effective >> 8) & 0xFF
            if effective in self._PROBE_RESERVED_ADDRESSES or lo in self._PROBE_FRAME_BREAK_BYTES or hi in self._PROBE_FRAME_BREAK_BYTES:
                raise ProtocolError(
                    f"探针地址 {requested}（16 位 0x{effective:04X}，低/高字节 0x{lo:02X}/0x{hi:02X}）"
                    "不适合 M470：不能用 0 或 0xFFFF(配对广播)，且低/高字节不能为 0x23('#'，会截断接收端 S 改址帧)"
                    "或 0x0A/0x0D(换行符，会截断地址回报行)；请换一个地址重试"
                )
            t0 = time.monotonic()
            self.request(f"M470 S{requested}", timeout_ms=timeout_ms)
        deadline = time.monotonic() + timeout_ms / 1000
        actual: int | None = None
        last_line = ""
        last_error = ""
        receiver_line = ""
        receiver_addr: int | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                line = str(self.request("get wp", timeout_ms=max(1, min(int(remaining * 1000), 3000))))
            except ProtocolError as exc:
                last_error = str(exc)
                if deadline - time.monotonic() <= 0:
                    break
                self._sleep(0.1)
                continue
            last_line = line.strip()
            parsed = _parse_probe_address(last_line)
            for ev_ts, ev_addr, ev_line in list(self._wp_power_events):
                if requested is not None and ev_ts >= t0 - 0.05 and effective is not None and ev_addr == effective:
                    receiver_addr, receiver_line = ev_addr, ev_line
            if receiver_addr is None and requested is not None and parsed is not None and re.match(r"^WP\s+power\s*:", last_line, re.IGNORECASE):
                if effective is not None and parsed == effective:
                    receiver_addr, receiver_line = parsed, last_line
            if parsed is None:
                last_error = f"get wp 应答里没有地址：{last_line!r}"
                self._sleep(0.1)
                continue
            actual = parsed
            local_ok = requested is None or actual == effective
            receiver_ok = not (verify_receiver and requested is not None) or receiver_addr == effective
            if local_ok and receiver_ok:
                break
            if not local_ok:
                last_error = f"回读地址 {actual} 与期望 16 位地址 {effective} 不一致"
            else:
                recent_addrs = [a for _, a, _ in list(self._wp_power_events)[-5:]]
                last_error = (
                    f"主板本地地址已是 {effective}，但还没收到接收端确认的 WP power 地址 {effective} "
                    f"（近期收到接收端回报地址：{recent_addrs or '无'}）"
                )
            self._sleep(0.1)
        if actual is None:
            raise ProtocolError(f"探针地址回读失败：{last_error or '无应答'}")
        if requested is not None and actual != effective:
            raise ProtocolError(
                f"探针地址校验失败：输入 {requested}（16 位地址应为 {effective}），"
                f"回读 {actual}（{last_line}）"
            )
        if verify_receiver and requested is not None and receiver_addr != effective:
            recent = [
                (a, ln) for ts, a, ln in list(self._wp_power_events) if ts >= t0 - 0.05
            ]
            raise ProtocolError(
                f"探针地址已写主板但未被接收端确认：期望接收端地址 {effective}，超时内未收到匹配的 WP power 回报"
                f"（期间接收端回报：{recent[-3:] or '无'}；get wp 末次：{last_line}）。"
                "请确认探针附近无干扰、地址字节不含 '#'，或稍后重测"
            )
        wrapped = requested is not None and requested != effective
        if requested is None:
            summary = f"固件回读地址 {actual}"
        elif verify_receiver:
            summary = f"输入地址 {requested}，主板回读 {actual}，接收端 WP power 确认 {receiver_addr}（{receiver_line}）"
        elif wrapped:
            summary = f"输入 {requested} 超出 16 位，固件按低 16 位地址 {actual} 写入（{requested} & 0xFFFF）"
        else:
            summary = f"输入地址 {requested}，固件回读 {actual}"
        result = {
            "requested": requested,
            "effective": actual if requested is None else effective,
            "address": actual,
            "wrapped": wrapped,
            "response": last_line,
            "summary": summary,
        }
        if verify_receiver and requested is not None:
            result["receiver_address"] = receiver_addr
            result["receiver_response"] = receiver_line
        return result

    def _device_sn_value(self, timeout_ms: int) -> tuple[str, str]:
        """发 sn-get 读取机器 NVS 内的 SN，返回 (归一化 SN, 应答原文)；sn = null 归一化为空串。"""
        raw = str(self.request("sn-get", timeout_ms=timeout_ms)).strip()
        pair = parse_kv_text(raw)
        value = (pair[1] if pair and pair[0].strip().lower() == "sn" else raw).strip()
        if value.lower() == "null":
            return "", raw
        return value, raw

    def _write_sn(self, params: dict[str, Any]) -> dict[str, Any]:
        """写入并回读校验机器出厂 SN（ESP32 NVS factory:machine_sn，sn-get / sn-set）。

        固件规则（A1S 固件二进制核实）：
        - sn-get 回 ``sn = <值>``（未写入回 ``sn = null``）；sn-set <SN> 成功回 ``Success:sn = <SN>``。
        - SN 长度须 1~32 且为非空白可打印 ASCII（0x21~0x7E；固件按空白分词，含空格会被截断）。
        - NVS 中一旦已有非空 machine_sn，sn-set 一律回 ``The value of sn cannot be changed``（不可覆盖）。
        本操作幂等：空机先 sn-set 再独立 sn-get 回读；已等于目标值直接通过不再写；已存其它值判失败不覆盖。
        """
        timeout_ms = int(params.get("timeout_ms", 15000) or 15000)
        target = str(params.get("sn") or "").strip()
        result: dict[str, Any] = {
            "ok": False, "expected": target, "before": "", "after": "",
            "wrote": False, "write_response": "", "summary": "",
        }
        if not target or not 1 <= len(target) <= 32 or any(not 0x21 <= ord(ch) <= 0x7E for ch in target):
            result["summary"] = (
                f"目标 SN「{target or '空'}」不符合机器 SN 格式要求：须为 1~32 位非空格可打印 ASCII 字符"
                "（字母/数字/常用符号，不含中文与空格）"
            )
            return result

        before, _ = self._device_sn_value(timeout_ms)
        result["before"] = before
        if before == target:
            result.update({
                "ok": True, "after": before,
                "summary": f"机器内 SN 已是目标值且回读一致（复测免重写）：{before}",
            })
            return result
        if before:
            result.update({
                "after": before,
                "summary": (
                    f"机器内已存有其它 SN（{before}），与本次扫码 SN（{target}）不一致；"
                    "固件 SN 写入后不可更改，拒绝覆盖。请核对是否连错机器或机身标签贴错"
                ),
            })
            return result

        resp = str(self.request(f"sn-set {target}", timeout_ms=timeout_ms)).strip()
        after, _ = self._device_sn_value(timeout_ms)
        result.update({"wrote": True, "write_response": resp, "after": after})
        result["ok"] = after == target
        if result["ok"]:
            result["summary"] = f"SN 首次写入成功并回读一致：目标 {target}，sn-set 应答「{resp}」，sn-get 回读 {after}"
        else:
            result["summary"] = (
                f"SN 写入后回读不一致：目标 {target}，sn-set 应答「{resp}」，实际回读「{after or '空'}」"
            )
        return result

    def _set_machine_name(self, params: dict[str, Any]) -> dict[str, Any]:
        """按规则计算/写入机器名，默认 ATC = Makera_A1SATC_<SN末7位>、QTC = Makera_A1SQTC_<SN末7位>。

        分隔符用可选参数 separator（默认 "_"，传 "-" 即 Makera-A1SATC-<SN末7位>），prefix 可整体覆盖默认前缀，
        脚本改命名风格只需传参，不必改后端。前缀优先看 config `atc.operating_mode`（LPC 内嵌注释：1 = A1SATC，
        0 = ATCQTC），读不到再按 model 字符串与 FuncSetting bit2（ATC 位）回退。蓝牙广播名 = "MK_" + 机器名，
        广播包名字段上限 29 字节，因此机器名限制 ≤26 字节。write=False 只计算不写配置（供蓝牙配网项独立核对目标名）。
        """
        timeout_ms = self._poll_timeout_ms(params)
        write_param = params.get("write", True)
        write = write_param if isinstance(write_param, bool) else str(write_param).strip().lower() not in {"0", "false", "no"}
        sn = str(params.get("sn") or "").strip()
        m7 = re.search(r"(\d{7})\s*$", sn)
        if m7:
            code = m7.group(1)
        else:
            digits = re.sub(r"\D", "", sn)
            if not digits:
                raise ProtocolError(f"机器命名需要 SN 中含数字以提取末 7 位编号（当前 SN：{sn or '空'}）")
            code = digits[-7:].zfill(7)

        mode_cfg: str | None = None
        try:
            mode_cfg = str(self._execute("config_get", {"key": "atc.operating_mode", "timeout_ms": timeout_ms})).strip()
        except ProtocolError:
            mode_cfg = None
        mi = parse_model(str(self.request("model", timeout_ms=timeout_ms)))
        model_name = str(mi.get("model") or "")
        if mode_cfg in ("0", "1"):
            atc = mode_cfg == "1"
        else:
            func_bits = int(mi.get("config_code") or 0)
            atc = model_name.upper() == "A1SATC" or bool(func_bits & 4)
        sep = str(params.get("separator") or "_")
        if any(ch.isspace() for ch in sep) or len(sep) > 4:
            raise ProtocolError(f"机器名分隔符 separator 不能含空白且长度不超过 4 位（当前 {sep!r}）")
        model_tag = "A1SATC" if atc else "A1SQTC"
        prefix = str(params.get("prefix") or f"Makera{sep}{model_tag}").strip()
        if not prefix or any(ch.isspace() for ch in prefix):
            raise ProtocolError(f"机器名前缀 prefix 不能为空且不能含空白（当前 {prefix!r}）")
        name = f"{prefix}{sep}{code}"
        if len(name.encode("utf-8")) > 26:
            raise ProtocolError(f"机器名 {name} 超过 26 字节，蓝牙 MK_ 前缀广播包放不下")

        previous_name = ""
        try:
            previous_name = str(self._execute("config_get", {"key": "wifi.machine_name", "timeout_ms": timeout_ms}))
        except ProtocolError:
            previous_name = ""

        after_name = previous_name
        if write:
            self._execute("config_set", {"key": "wifi.machine_name", "value": name, "timeout_ms": timeout_ms})
            after_name = str(self._execute("config_get", {"key": "wifi.machine_name", "timeout_ms": timeout_ms}))
            if after_name != name:
                raise ProtocolError(
                    f"机器名写入后 SD 配置回读不一致：目标 {name!r}，回读 {after_name!r}（旧名 {previous_name!r}）"
                )
        summary = (
            f"目标机器名 {name}（前缀 {prefix}{sep} + SN 末 7 位 {code}），原配置名 {previous_name or '无'}；"
            f"SD 配置回读 {after_name}，广播名 MK_{name}。重启设备后 WiFi 热点名与蓝牙广播名加载新名字"
        )
        return {
            "name": name,
            "ble_name": f"MK_{name}",
            "code": code,
            "prefix": prefix,
            "separator": sep,
            "model": model_name,
            "atc": atc,
            "previous_name": previous_name,
            "readback": after_name,
            "applied": write,
            "summary": summary,
        }

    def _vcal_wait(self, params: dict[str, Any]) -> dict[str, Any]:
        """摄像头标定自动判定：轮询 VCalStatus 并核对缓存/新到的 VCAL 终态行，成功才返回。

        固件标定终态可能以异步 0x90（VCAL succeeded / VCAL failed: …）推送，且常在运动状态轮询期间
        被当作普通文本帧跳过——_note_rx_frame 已把这些行留档到 _vcal_events，这里一并检索。
        """
        timeout_ms = self._poll_timeout_ms(params)
        poll_ms = int(params.get("poll_ms", 1000) or 1000)
        poll_ms = max(100, min(poll_ms, 5000))
        deadline = time.monotonic() + timeout_ms / 1000
        last_status = ""
        last_error = ""
        while time.monotonic() < deadline:
            for _, line in list(self._vcal_events)[::-1]:
                ll = line.lower()
                if "vcal" not in ll:
                    continue
                if "failed" in ll or "cancelled" in ll:
                    raise ProtocolError(f"摄像头标定失败：{line}")
                if "succeeded" in ll:
                    return {"state": "succeeded", "response": line}
                break
            try:
                reply = str(self.request("VCalStatus", timeout_ms=min(5000, max(1, int((deadline - time.monotonic()) * 1000)))))
            except ProtocolError as exc:
                last_error = str(exc)
                self._sleep(min(poll_ms / 1000, max(0.05, deadline - time.monotonic())))
                continue
            last_status = reply.strip()
            low = last_status.lower()
            if "succeeded" in low and "fail" not in low:
                return {"state": "succeeded", "response": last_status}
            if any(word in low for word in ("failed", "cancelled", "error")):
                raise ProtocolError(f"VCalStatus 返回标定失败：{last_status}")
            self._sleep(min(poll_ms / 1000, max(0.05, deadline - time.monotonic())))
        raise ProtocolError(
            f"等待标定成功结果超时（{timeout_ms} ms）：VCalStatus 末次返回 {last_status or '无'}，"
            f"{last_error or '未收到 VCAL succeeded'}。请确认标定板固定在锚点 1 且无遮挡后重测"
        )

    def _probe_pair(self, timeout_ms: int) -> str:
        """M471 无线探针配对：等 ok 后继续收本次窗口的配对结果行（WP PAIR SUCCESS!/TIMEOUT!）。

        先显式清一次滞留帧再清空 _pair_result_events，避免上一次被取消/超时窗口迟到的 SUCCESS 行
        被当成这次配对的结果（真机曾出现 M471 后 3s 返回 SUCCESS、探针却完全未配对）；
        结果行经 _note_rx_frame 留档，即使它先于 M471 的 ok 到也不会丢。
        """
        with _probe_pairing_lock, self._io_guard():
            self.connect()
            self._drain_stale_frames()
            self._pair_result_events.clear()
            t0 = time.monotonic()
            self._request(self.FIXED_COMMANDS["probe_pair"], timeout_ms=timeout_ms, drain="none")
            deadline = time.monotonic() + self.PAIR_RESULT_WAIT_S
            while True:
                for ts, line in list(self._pair_result_events):
                    if ts >= t0 and _PAIR_RESULT_RE.search(line):
                        return line
                try:
                    frame = self._wait_frame(deadline)
                except ProtocolError as exc:
                    if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                        raise
                    raise ProtocolError(
                        f"{self.PAIR_RESULT_WAIT_S:.0f}s 内未收到配对结果行"
                        f"（WP PAIR SUCCESS!/TIMEOUT!，配对窗口约 30s）"
                    ) from None
                if frame.type == PTYPE_ALARM_INFO:
                    raise ProtocolError(f"设备告警：{frame.text}")
                if frame.type == PTYPE_LOAD_ERROR:
                    raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")

    def _probe_charge_test(self, params: dict[str, Any]) -> dict[str, Any]:
        """无线探针充电开关 M841/M842 测试：避开 3.6/4.1V 自动滞环抢状态，满电/低电边界也不误判。

        SerialConsole2 每收到一条 V<=4.2 的电压上报就执行滞环：V<=wp.min_voltage(默认3.6) 且开关关 →
        开开关并推 `WP voltage: [..], start charging`；V>=wp.max_voltage(默认4.1) 且开关开 →
        关开关并推 `WP voltage: [..], end charging`（仅状态真的翻转才打印，因此能反证刚才开关动作过）。
        所以每轮「清滞留→清事件→下发 M841/M842→立即连读 diagnose」：
        - 手动开验证：读到 C=1，或 M841 后收到 end charging（证明已开、被满电保护关掉）；
        - 手动关验证：读到 C=0，或 M842 后收到 start charging（证明已关、被低电压保护重新打开）。
        每项最多重试 attempts 次；结束恢复 M841 默认开充电（后续由固件滞环自行管理）。
        """
        raw_timeout = params.get("timeout_ms")
        timeout_ms = 5000 if raw_timeout in (None, "") else int(raw_timeout)
        cmd_timeout = max(500, min(int(timeout_ms), 8000))
        sample_s = max(0.05, min(float(params.get("sample_ms", 300)) / 1000.0, 2.0))
        attempts = max(1, min(int(params.get("attempts", 4)), 10))
        seen_diag_errors: list[str] = []

        with self._io_guard():
            self.connect()
            try:
                st0 = self._request(CMD_STATUS, timeout_ms=cmd_timeout)
                initial_v = st0.get("probe_voltage") if isinstance(st0, dict) else None
            except ProtocolError:
                initial_v = None

            def run_phase(cmd: str, target: int, auto_kind: str) -> tuple[bool, str, list[int]]:
                states: list[int] = []
                last_detail = "未采到开关状态"
                for attempt in range(1, attempts + 1):
                    self._drain_stale_frames()
                    self._wp_charge_events.clear()
                    t0 = time.monotonic()
                    self._request(cmd, timeout_ms=cmd_timeout, drain="none")
                    window_end = time.monotonic() + sample_s
                    while True:
                        for ts, kind, line in list(self._wp_charge_events):
                            if ts >= t0 and kind == auto_kind:
                                proof = (
                                    f"固件自动回执反证动作成功：{line}"
                                    f"（V≥max 自动关断前的确已被 {cmd} 打开）"
                                    if auto_kind == "end" else
                                    f"固件自动回执反证动作成功：{line}"
                                    f"（V≤min 自动补开前的确已被 {cmd} 关闭）"
                                )
                                return True, f"第 {attempt} 次：{proof}", states
                        try:
                            diag = self._request("diagnose", timeout_ms=min(cmd_timeout, 2000), drain="none")
                        except ProtocolError as exc:
                            if str(exc).startswith(self.TIMEOUT_MESSAGE):
                                diag = {}
                                seen_diag_errors.append(str(exc)[:60])
                            else:
                                raise
                        state = diag.get("probe_charge") if isinstance(diag, dict) else None
                        if state is not None:
                            iv = int(state)
                            states.append(iv)
                            last_detail = f"{cmd} 后 diagnose.probe_charge={iv}（期望先观察到 {target}）"
                            if iv == target:
                                return True, f"第 {attempt} 次：{cmd} 后回读到 C={iv}", states
                        if time.monotonic() >= window_end:
                            break
                        self._sleep(min(0.03, max(0.0, window_end - time.monotonic())))
                    last_detail = f"{last_detail}（第 {attempt}/{attempts} 次）"
                return False, last_detail, states

            on_ok, on_detail, on_states = run_phase("M841", 1, "end")
            off_ok, off_detail, off_states = run_phase("M842", 0, "start")
            self._request("M841", timeout_ms=cmd_timeout, drain="none")
            voltage = initial_v
            try:
                st1 = self._request(CMD_STATUS, timeout_ms=cmd_timeout, drain=False)
                if isinstance(st1, dict) and st1.get("probe_voltage") is not None:
                    voltage = st1.get("probe_voltage")
            except ProtocolError:
                pass

        summary = (
            f"M841 开充电：{'通过' if on_ok else '未通过'}（{on_detail}）；"
            f"M842 关充电：{'通过' if off_ok else '未通过'}（{off_detail}）；"
            f"W: 电压 {voltage} V（缓存值，随探针 V 上报刷新），已恢复 M841 开充电"
        )
        return {
            "ok": bool(on_ok and off_ok),
            "on_verified": bool(on_ok),
            "off_verified": bool(off_ok),
            "on_detail": on_detail,
            "off_detail": off_detail,
            "on_samples": on_states,
            "off_samples": off_states,
            "probe_voltage": voltage,
            "summary": summary,
        }

    def _collect_load(self, deadline: float) -> Any:
        """收集模式：聚合 0x83 信息行直到 0x84 结束；0x85 抛错并附带原因。

        固件把多条目录项（每条以 \\r\\n 结尾）攒进同一个 0x83 帧，这里按行拆开；名称/SSID 里的
        空格被固件换成 0x01，这里还原。rm/mv/mkdir 失败时 0x85 的负载只是“ok”，真正的原因在
        相邻的 0x90 信息帧里（rm 在 0x85 之前打印，mv/mkdir 在之后打印），一并收集。
        """
        lines: list[str] = []
        notes: list[str] = []
        while True:
            frame = self._wait_frame(deadline)
            if frame.type == PTYPE_LOAD_INFO:
                lines += [part.replace("\x01", " ") for part in re.split(r"\r\n|\r|\n", frame.text) if part.strip()]
            elif frame.type == PTYPE_LOAD_FINISH:
                return lines if lines else "OK"
            elif frame.type == PTYPE_LOAD_ERROR:
                self._read_tail(notes, self.TAIL_READ_S)
                reason = next((item for item in reversed(notes) if re.search(r"could not|fail|error", item, re.I)), "")
                detail = reason or (lines[-1] if lines else "")
                if not detail or detail == "ok":
                    detail = frame.text if frame.text and frame.text != "ok" else ""
                raise ProtocolError(f"设备返回错误：{detail or '未知原因'}")
            elif frame.type == PTYPE_NORMAL_INFO:
                notes.append(frame.text)  # rm 的失败原因、配网过程提示
            elif frame.type == PTYPE_ALARM_INFO:
                raise ProtocolError(f"设备告警：{frame.text}")

    def _read_tail(self, notes: list[str], seconds: float) -> None:
        """再收一小段时间内的信息帧（0x90）加入 notes：收集 0x85/0xB5 之后才打印的原因。"""
        deadline = time.monotonic() + seconds
        while True:
            try:
                frame = self._wait_frame(deadline, quiet=True)
            except ProtocolError:
                return
            if frame.type == PTYPE_NORMAL_INFO:
                notes.append(frame.text)

    def _classify_timeout(self, exc: ProtocolError) -> ProtocolError:
        """指令超时后探测一次状态，把“还在执行”与“真不应答”分开（协议：执行完才回 ok）。

        固件串行处理指令：上一条没执行完，后续指令只能躺在接收缓冲里等——超时多数不是
        “设备死了”，而是“还在执行”（M490.1 夹刀、$H 回零这类动作要几秒到几分钟）。
        状态帧由固件轮询应答、忙时通常仍能回答，用它给出可行动的结论；
        状态也问不动才是真的无响应，维持原“设备响应超时”。
        """
        try:
            status = self.request(CMD_STATUS, timeout_ms=self.BUSY_PROBE_TIMEOUT_MS)
        except ProtocolError:
            return exc
        state = str(status.get("state", "")).strip()
        upper = state.upper()
        if upper == "ALARM":
            reason = status.get("halt_reason")
            label = self.HALT_REASON_LABELS.get(reason) if isinstance(reason, int) else None
            detail = f"（{label}，代码 {reason}）" if label else (f"（代码 {reason}）" if reason is not None else "")
            return ProtocolError(
                f"{exc}：设备处于 Alarm/HALT 状态{detail}——该指令被固件忽略，先 $X 解锁（未回零时再 $H）"
            )
        if upper == "HOME":
            return ProtocolError(
                f"{exc}：设备正在归零（状态 HOME）——归零完成前固件不会应答新指令，"
                "请等待归零完成后重试"
            )
        if upper in self.BUSY_STATES:
            return ProtocolError(
                f"{exc}：设备忙，仍在执行该指令（状态 {state}）——固件要等它执行完才回 ok，"
                "可加大 timeout_ms 继续等待；期间下发的新指令也不会得到应答"
            )
        return ProtocolError(
            f"{exc}：设备在线但空闲（状态 {state or '未知'}）、未应答该指令"
            "——可能被当前固件静默丢弃或不支持，确认指令与设备状态后再试"
        )

    def _note_late_ok(self, frame: CarveraFrame) -> None:
        """上一条超时未应答的指令，其迟到的 ok 在后续清理/轮询时被吸收：确认已收尾，清掉未应答标记。"""
        if not self._unacked_command or frame.type != PTYPE_NORMAL_INFO:
            return
        lines = [line.strip() for line in frame.text.splitlines() if line.strip()]
        if any(self.TERMINAL_OK.match(line) for line in lines):
            log_comm("EVT", f"收到上一条指令 {self._unacked_command} 迟到的 ok，清除未应答标记")
            self._unacked_command = ""

    def _settle_unacked(self, command: str) -> None:
        """上一条指令还没等到应答时按协议拦住新下发：固件执行完上一条之前不应答新指令。

        超时放弃等待不代表设备执行完了——上一条已记成“未应答”；本次（非探测）下发前先查
        状态：仍忙就拒绝（一个字节都不发，避免把新指令打进无应答的黑洞再误报超时）；
        空闲则视为上一条已结束（它的 ok 已被滞留帧清理掉，或本就无应答），清掉标记照常下发；
        Alarm 说明上一条已被固件忽略，同样清标记并提示先解锁。
        """
        if not self._unacked_command:
            return
        pending = self._unacked_command
        try:
            status = self.request(CMD_STATUS, timeout_ms=self.BUSY_PROBE_TIMEOUT_MS)
        except ProtocolError as exc:
            raise ProtocolError(
                f"设备无响应：上一条指令 {pending} 尚未回 ok，状态查询也无应答（{exc}）"
                "——检查串口连接与设备供电，必要时重新连接"
            ) from None
        state = str(status.get("state", "")).strip().upper()
        waited = max(1, int(time.monotonic() - self._unacked_since))
        if state == "HOME":
            log_comm("EVT", f"设备正在归零（状态 HOME，{waited} 秒），拦截新指令 {command} 不下发")
            raise ProtocolError(
                f"设备正在归零（状态 HOME，上次 {pending} 已执行 {waited} 秒），"
                f"{command} 本次未下发；请等待归零完成，无需重复操作"
            )
        if state in self.BUSY_STATES:
            log_comm("EVT", f"设备忙（状态 {state}），拦截新指令 {command} 不下发")
            raise ProtocolError(
                f"设备忙：上一条指令 {pending}（已发出 {waited} 秒）仍在执行（状态 {state}）"
                f"——固件在它回 ok 之前不应答新指令，{command} 本次未下发；等执行完成后再试"
            )
        self._unacked_command = ""
        if state == "ALARM":
            raise ProtocolError(
                f"设备处于 Alarm/HALT 状态：上一条指令 {pending} 已被固件忽略，"
                "先 $X 解锁（未回零时再 $H）再下发"
            )

    def _busy_note(self) -> str:
        """原始帧没有收到任何应答时，附一句状态判定（忙 / Alarm），帮操作员定性。"""
        try:
            state = str(self.request(CMD_STATUS, timeout_ms=self.BUSY_PROBE_TIMEOUT_MS).get("state", "")).strip()
        except ProtocolError:
            return ""
        upper = state.upper()
        if upper == "HOME":
            return "设备正在归零（状态 HOME）：归零完成前不应答新指令，请等待归零完成"
        if upper in self.BUSY_STATES:
            return f"设备忙（状态 {state}）：固件在当前动作执行完之前不应答新帧，稍等再试"
        if upper == "ALARM":
            return "设备处于 Alarm/HALT 状态：多数指令被固件忽略，先 $X 解锁（未回零时再 $H）"
        return ""

    #: 收尾屏障（settle_device）：两次状态探测的间隔；发 abort 后留给它生效的时间；急停后等设备进 Alarm 的上限
    SETTLE_POLL_S = 0.1
    SETTLE_ABORT_GRACE_S = 3.0
    SETTLE_ESTOP_WAIT_S = 2.0
    #: 这些状态说明固件此刻不受理新指令（与有没有未应答的指令无关）：归零由串口线程内联执行，
    #: 换刀脚本在后台逐步执行——收尾动作发过去要么没有应答，要么插进脚本中间
    SETTLE_ALWAYS_BLOCKING = frozenset({"HOME", "TOOL"})

    def settle_device(self, timeout_ms: int, *, hard: bool = False) -> dict[str, Any]:
        """收尾屏障：等设备把在执行的指令做完（或把它停下），之后的收尾动作才会被固件受理。

        超时放弃等待 ≠ 设备执行完了——超时的指令还在设备上跑，这时下发的收尾动作要么被
        ``_settle_unacked`` 拦住不发，要么躺在固件接收缓冲里迟迟没有应答。所以测试项的收尾清理、
        整场运行的收尾动作之前先来这里等一等：

        - 只在“固件确实不受理新指令”时等：归零（HOME）/ 换刀脚本（TOOL）进行中，或上一条指令
          还没回 ok（``_unacked_command`` 非空）且状态仍忙。主轴旋转、规划器排空、SD 播放期间的
          Run 控制台是空闲的，指令照常受理，不等；
        - 等满 ``timeout_ms`` 仍忙：发 abort（加工中内联应答、停 SD 播放；对归零、夹刀这类内联
          指令没有作用但无害）再留一小会儿；
        - 仍不停：``hard=True``（操作员终止 / 调试中止）时下发实时急停 0x18 让设备进 Alarm；
          否则放弃等待交回收尾动作，由调用方把情况记进报告。

        返回 ``{"state", "pending", "waited_ms", "escalated", "settled"}``。本方法不抛错：
        状态探测失败按 ``settled=False`` 返回，绝不阻断收尾。
        """
        started = time.monotonic()
        try:
            return self._settle_loop(timeout_ms, hard=hard, started=started)
        except (CommandInterrupted, Exception) as exc:  # noqa: BLE001 - 收尾路径绝不外抛：等待被打断等情况按未落定返回
            log_comm("EVT", f"收尾屏障：等待被打断（{exc}）")
            return {
                "state": "", "pending": self._unacked_command, "waited_ms": int((time.monotonic() - started) * 1000),
                "escalated": "", "settled": False,
            }

    def _settle_loop(self, timeout_ms: int, *, hard: bool, started: float) -> dict[str, Any]:
        outcome = {"state": "", "pending": "", "waited_ms": 0, "escalated": "", "settled": True}
        deadline = started + max(0, int(timeout_ms)) / 1000
        escalated = ""
        while True:
            status = self._settle_probe()
            if status is None:
                outcome.update(waited_ms=int((time.monotonic() - started) * 1000), escalated=escalated, settled=False)
                return outcome
            state = str(status.get("state", "")).strip()
            upper = state.upper()
            pending = self._unacked_command
            outcome.update(state=state, pending=pending)
            if upper == "ALARM" or not self._settle_blocking(upper, pending):
                break
            if time.monotonic() < deadline:
                self._sleep(self.SETTLE_POLL_S)
                continue
            if not escalated:
                log_comm("EVT", f"收尾屏障：等待 {int(timeout_ms) / 1000:.0f} 秒设备仍在执行 {pending or '指令'}（状态 {state}），下发 abort")
                escalated = "abort"
                self._settle_abort()
                deadline = time.monotonic() + self.SETTLE_ABORT_GRACE_S
                continue
            if not hard:
                outcome["settled"] = False
                break
            log_comm("EVT", f"收尾屏障：操作员终止后设备仍未停下（{pending or '指令'}，状态 {state}），下发实时急停 0x18")
            escalated = "estop"
            self._settle_estop()
            deadline = time.monotonic() + self.SETTLE_ESTOP_WAIT_S
            while time.monotonic() < deadline:
                self._sleep(self.SETTLE_POLL_S)
                status = self._settle_probe()
                if status is None or str(status.get("state", "")).strip().upper() == "ALARM":
                    if status is not None:
                        outcome["state"] = str(status.get("state", "")).strip()
                    break
            break
        outcome.update(waited_ms=int((time.monotonic() - started) * 1000), escalated=escalated)
        return outcome

    def _settle_blocking(self, upper_state: str, pending: str) -> bool:
        """设备此刻是否不受理新指令：归零 / 换刀脚本进行中，或有指令没回 ok 且状态仍忙。"""
        if upper_state in self.SETTLE_ALWAYS_BLOCKING:
            return True
        return bool(pending) and upper_state in self.BUSY_STATES

    def _settle_probe(self) -> dict[str, Any] | None:
        """收尾屏障的状态探测：走常规请求路径，顺带把上一条指令迟到的 ok 收掉（清未应答标记）。"""
        try:
            status = self.request(CMD_STATUS, timeout_ms=self.BUSY_PROBE_TIMEOUT_MS)
        except (CommandInterrupted, Exception) as exc:  # noqa: BLE001 - 收尾路径不抛错：探测失败交给后续收尾动作自己报原因
            log_comm("EVT", f"收尾屏障：状态探测失败（{exc}）")
            return None
        return status if isinstance(status, dict) else None

    def _settle_abort(self) -> None:
        """收尾屏障的软停：发 abort 停 SD 播放；内联指令执行期间固件不应答，超时忽略。"""
        try:
            self.request("abort", timeout_ms=3000)
        except (CommandInterrupted, Exception) as exc:  # noqa: BLE001 - abort 没得到应答不算失败，后面还有急停升级
            log_comm("EVT", f"收尾屏障：abort 未得到应答（忽略）：{exc}")

    def _settle_estop(self) -> None:
        """收尾屏障的硬停：实时急停 0x18 不持 _io_lock 直写，固件在接收层立即置 halt_flag。"""
        try:
            self.send_realtime(CMD_ESTOP)
        except (CommandInterrupted, Exception) as exc:  # noqa: BLE001 - 急停下发失败只记日志，本地收尾照常进行
            log_comm("ERR", f"收尾屏障：实时急停下发失败（忽略，本地收尾照常进行）：{exc}")

    def send(self, data: Any, encoding: str | None = None, options: dict[str, Any] | None = None) -> None:
        """仅发送不等响应（急停、G 代码流等场景）；options 仅为统一签名，不使用。"""
        with self._io_guard():
            self.connect()
            command = str(data).strip()
            msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
            self._tx(pack_frame(msg_type, command.encode(), self._variant), f"仅发送 {command}")

    def send_realtime(self, data: str) -> None:
        """不持 ``_io_lock`` 直接写一帧（仅用于固件在串口接收层立即处理的实时字符如 0x18 急停、!、~）。

        长指令（如 $H）持有 ``_io_lock`` 等应答时，Makera Studio 仍能让急停立刻到达机器
        （SerialConsole 对 PTYPE_CTRL_SINGLE 直接置 halt_flag）。这里用 ``_tx_lock`` 保证帧字节不与其他
        写帧交错，但不等应答也不清接收缓冲——后续应答由当前持锁的读帧循环或下一次轮询自然吸收。
        ``_tx_lock`` 最多等 0.8s：底层写失败进入自动重连时 ``_tx`` 会持锁睡眠重试十几秒，实时打断不能被它卡死。
        """
        if self._released:
            raise ProtocolError(self.RELEASED_MESSAGE)
        self.connect()
        command = str(data).strip()
        msg_type = PTYPE_CTRL_SINGLE if command in SINGLE_BYTE_COMMANDS else PTYPE_CTRL_MULTI
        frame = pack_frame(msg_type, command.encode(), self._variant)
        note = f"实时指令 {command!r}"
        self._sync_io_generation()
        if not self._tx_lock.acquire(timeout=0.8):
            raise ProtocolError("实时指令通道忙（设备正在重连或写入阻塞），本次未发出")
        try:
            if not self._poll_quiet:
                log_comm("TX", note, frame.hex(" "))
            self._io.write(frame)
        finally:
            self._tx_lock.release()

    def receive(self, timeout_ms: int = 1000, size: int = 4096, options: dict[str, Any] | None = None) -> Any:
        """等待任意上行帧并按类型解析（用于接收设备主动上送）；options 仅为统一签名，不使用。"""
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

    #: 设备以普通文本应答的“拒绝执行”场景（固件对这些场景不回 error: 前缀，只回一句说明）：
    #: 出现这些字样按设备错误抛出，而不是把说明文本当成功结果回显给页面/断言
    REFUSAL_MARKERS = (
        "File not found",
        "Can not suspend",
        "Currently printing, abort print first",
        "Not currently playing",
    )

    def _refusal(self, result: Any) -> str | None:
        """应答文本是不是设备拒绝执行的说明；是则返回原文，否则 None。"""
        if isinstance(result, str) and any(marker in result for marker in self.REFUSAL_MARKERS):
            return result
        return None

    def _checked_request(self, command: str, timeout_ms: int) -> Any:
        """下发一条文本指令并核对拒绝应答：play/suspend 这类指令被设备拒绝时按错误抛出。"""
        result = self.request(command, timeout_ms=timeout_ms)
        refusal = self._refusal(result)
        if refusal:
            raise ProtocolError(f"设备拒绝执行：{refusal}")
        return result

    def _require_not_halted(self, timeout_ms: int, action: str, hint: str = "") -> None:
        """执行交给 Player 模块的指令（play/download/upload…）前确认设备不在 HALT（Alarm）状态。

        固件 Player::on_console_line_received 开头就是 ``if is_halted(): return``——HALT 状态下
        这些指令被**静默丢弃**（连 0xB5 取消帧都不会回），上位机只能干等出超时，看起来像通讯故障。
        这里先花一次状态查询（约 20ms）把真实原因直接报出来，页面据此引导用户先解锁/回零。
        预检的状态查询最多等 5 秒：健康链路上 ? 应答只要几十毫秒，传输出于其它原因失败时
        不应让这次预检把配置里很长的传输超时（如 800s）原样用在等待上。
        """
        try:
            status = self.request(CMD_STATUS, timeout_ms=min(timeout_ms, 5000))
        except ProtocolError as exc:
            text = str(exc)
            if text.startswith(self.TIMEOUT_MESSAGE):
                extra = f"；{hint}" if hint else ""
                raise ProtocolError(f"{text}（下发{action}前的状态查询未应答{extra}）") from None
            raise
        if str(status.get("state", "")).strip().lower() != "alarm":
            return
        reason = status.get("halt_reason")
        label = self.HALT_REASON_LABELS.get(reason) if isinstance(reason, int) else None
        detail = f"（{label}，代码 {reason}）" if label else (f"（原因代码 {reason}）" if reason is not None else "")
        raise ProtocolError(
            f"设备处于 Alarm 状态{detail}：固件此时会忽略{action}，请先执行解锁 $X 排除告警"
            "（未回零时再执行回零 $H）后重试"
        )

    #: play 应答首等窗口：老固件（1.0.9）会很快回 “Playing …”；新固件（A1S v0.0.13 起）成功时不应答
    PLAY_REPLY_WINDOW_S = 1.0

    #: play 静默后轮询状态确认加工是否开始的总时长
    PLAY_VERIFY_WINDOW_S = 6.0

    def _play_request(self, path: str, timeout_ms: int) -> Any:
        """下发 ``play <path>`` 并按两代固件的差异确认结果。

        反推自固件包（2026-12-14，只读字符串/源码核对）：

        - 1.0.9（旧台架）：Player::play_command 打开文件后回 “Playing <路径>\\r\\n”；
        - A1S v0.0.13 / MakeraZ1 1.1.4（新一代，ESP32 接管 SD）：ESP32 处理 play、把 G 代码
          以 0xF1~0xF3 帧喂给 LPC1768，**成功时对主机一句都不回**；失败时回错误帧
          （“Error:open file failed[P0]”/“ERROR:Machine has not been homed…”/“Currently printing…”）。

        所以不能只等应答：先等一个短窗口收错误/Playing；静默说明走了新一代路径，
        再轮询状态确认加工真的开始了（state→Run/Hold/SUSPEND…），避免把“成功但不应答”
        误报成超时、也避免把“没执行”误报成成功。
        """
        try:
            # 只等一个短窗口收错误/Playing：调用方 timeout_ms（通讯项默认可能长达十几分钟）
            # 不能用作等待静默应答的时长，否则新一代固件静默成功时整条流程会被卡住十几分钟。
            reply_window_ms = max(1, min(int(timeout_ms), int(self.PLAY_REPLY_WINDOW_S * 1000)))
            result = self.request(f"play {self._path_arg(path)}", timeout_ms=reply_window_ms)
        except ProtocolError as exc:
            if str(exc).startswith(self.TIMEOUT_MESSAGE):
                result = None  # 新一代固件成功时静默
            else:
                raise
        if result is not None:
            refusal = self._refusal(result)
            if refusal:
                raise ProtocolError(f"设备拒绝执行：{refusal}")
            return result
        deadline = time.monotonic() + self.PLAY_VERIFY_WINDOW_S
        last_state = ""
        while time.monotonic() < deadline:
            try:
                status = self.request(CMD_STATUS, timeout_ms=1000)
            except ProtocolError:
                status = {}
            state = str(status.get("state", "")).strip()
            last_state = state or last_state
            if state.upper() in {"RUN", "HOLD", "SUSPEND", "WAIT", "TOOL", "HOME"}:
                return f"加工已开始（当前状态 {state}；新一代固件 play 成功时无应答）"
            if state.upper() == "ALARM":
                reason = status.get("halt_reason")
                label = self.HALT_REASON_LABELS.get(reason) if isinstance(reason, int) else None
                detail = f"（{label}，代码 {reason}）" if label else (f"（代码 {reason}）" if reason is not None else "")
                raise ProtocolError(
                    f"play 后设备进入 Alarm 状态{detail}：文件未执行，请先解锁 $X（未回零时再 $H）后重试"
                )
            self._sleep(0.3)
        raise ProtocolError(
            "设备未开始加工：新一代固件 play 成功时无应答，而状态一直保持 "
            f"{last_state or 'Idle'}——请确认文件在设备 SD 上（可先「列出文件目录」核对路径）与机器已回零"
        )

    def _execute(self, operation: str, params: dict[str, Any]) -> Any:
        """execute 的无锁实现：把结构化操作映射为规约指令并校验参数范围。"""
        if operation == "ble_scan":
            return self._ble_scan(params)  # 纯电脑侧蓝牙扫描，不依赖串口/USB 已连上（重启期间也能扫）
        if operation == "camera_snapshot":
            return self._camera_snapshot(params)  # 纯电脑侧走 WiFi 摄像头流抓图保存，不占用串口/指令通道
        if operation == "camera_inspect":
            return run_camera_inspect(params, config=self.config)  # 纯电脑侧图像算法检测（建议或独立断言用）
        if operation == "host_wifi_connect":
            return self._host_wifi_connect(params)  # 纯电脑侧连机器热点（写 profile + netsh），不依赖设备链路
        self.connect()
        if operation == "signal_check":
            return self._signal_check(params)
        if operation == "firmware_upgrade":
            return self._firmware_upgrade(params)
        if operation == "monitor_motion":
            return self._monitor_motion(params)
        params_text = json.dumps(redact_params(params), ensure_ascii=False, default=str)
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
            self._require_remote_file_path(path, "加工（play）")
            self._require_not_halted(timeout, "加工（play）", self.SILENT_HINTS["play"])
            self._upload_local_if_given(params, path, timeout)
            return self._play_request(path, timeout)
        if operation in {"abort", "suspend", "resume"}:
            return self._checked_request(operation, timeout)
        if operation == "estop":
            return self._estop_now(timeout)
        if operation == "hold":
            self.send(CMD_HOLD)  # 固件对 ! 不应答，用状态查询确认
            return self._wait_state(lambda state: state == "Hold", timeout, "设备未进入 Hold 状态（固件可能未启用进给保持）")
        if operation == "resume_hold":
            self.send(CMD_RESUME_HOLD)
            return self._wait_state(lambda state: state != "Hold", timeout, "设备未解除 Hold 状态")
        if operation in {"set_feed_override", "set_spindle_override"}:
            percent = int(params.get("percent", 100))
            if not 50 <= percent <= 200:
                raise ProtocolError("倍率取值范围为 50~200（规约 M220/M223）")
            command = "M220" if operation == "set_feed_override" else "M223"
            return self.request(f"{command} S{percent}", timeout_ms=timeout)
        if operation == "sync_time":
            # 固件收到 time <ts> 只设置时钟、不应答：发完后用 time 回读校验
            timestamp = int(params.get("timestamp") or time.time())
            self.send(f"time {timestamp}")
            device_time = self._machine_time(timeout)
            if abs(device_time - timestamp) > 5:
                raise ProtocolError(f"时间同步校验失败：下发 {timestamp}，设备回读 {device_time}")
            return {"timestamp": timestamp, "device_time": device_time}
        if operation == "list_files":
            path = str(params.get("path", "/sd/gcodes")).strip() or "/sd/gcodes"
            esc_path = self._path_arg(path)
            e_flag = self._collect_e_flag(params)
            if params.get("detailed", True):
                command = f"ls -e -s {esc_path}" if e_flag else f"ls -s {esc_path}"
            else:
                command = f"ls -e {esc_path}" if e_flag else f"ls {esc_path}"
            result = self.request(command, timeout_ms=timeout)
            if not isinstance(result, list):
                return []  # 空目录：固件只回结束帧
            return [parse_list_entry(str(line)) for line in result]
        if operation in {"mkdir", "remove", "rename"}:
            suffix = " -e" if self._collect_e_flag(params) else ""
            if operation == "mkdir":
                command = f"mkdir {self._path_arg(self._required(params, 'path'))}{suffix}"
            elif operation == "remove":
                command = f"rm {self._path_arg(self._required(params, 'path'))}{suffix}"
            else:
                src = self._path_arg(self._required(params, 'src'))
                dst = self._path_arg(self._required(params, 'dst'))
                command = f"mv {src} {dst}{suffix}"
            result = self.request(command, timeout_ms=timeout)
            return result if isinstance(result, str) else "；".join(str(line) for line in result)
        if operation == "wifi_scan":
            result = self.request("wlan -e", timeout_ms=max(timeout, 10000))
            lines = result if isinstance(result, list) else []
            # 扫描结果可能在一条报文内以 \n 分隔多个热点（收集模式已按行拆开）
            entries = [seg for line in lines for seg in str(line).split("\n") if seg.strip()]
            return [parse_wifi_entry(line) for line in entries]
        if operation == "wifi_connect":
            raw_ssid = params.get("ssid")
            if raw_ssid is None or not str(raw_ssid).strip():
                raise ProtocolError("缺少参数：ssid")
            ssid = str(raw_ssid)
            # WiFi 密码合法范围 8~63 字符且允许空格/符号：绝不能 strip 首尾空格
            password = "" if params.get("password") is None else str(params.get("password"))
            if any(ch in ssid or ch in password for ch in ("\r", "\n", "\x00")):
                raise ProtocolError("WiFi SSID/密码不能包含换行或 NUL 控制字符")
            command = f"wlan {escape_arg(ssid)} {escape_arg(password)} -e" if password else f"wlan {escape_arg(ssid)} -e"
            result = self.request(command, timeout_ms=max(timeout, 15000))
            lines = result if isinstance(result, list) else [result]
            ip = ""
            for line in lines:
                _, sep, tail = str(line).partition("ip:")
                if sep:
                    ip = tail.strip().strip(".")
            return {"message": "；".join(str(line) for line in lines), "ip": ip}
        if operation == "wifi_disconnect":
            # 带 -e 固件才回 0x84 结束帧（规约里的 wlan -d disconnect 在固件 1.0.9 上没有结束帧）
            result = self.request("wlan -d disconnect -e", timeout_ms=timeout)
            return result if isinstance(result, str) else "；".join(str(line) for line in result)
        if operation == "wifi_ap_info":
            return self._wifi_ap_info(params, timeout)
        if operation == "host_wifi_ap_info":
            return self._host_wifi_ap_info(params, timeout)
        if operation == "softap_refresh":
            return self._softap_refresh(params, timeout)
        if operation == "switch_transport":
            return self._switch_transport(params)
        # ---- 规约 2.3/2.4/2.7：运动、刀具、激光、辅助开关、探测调平与 Config 指令 ----
        if operation == "unlock":
            return self._unlock(timeout)
        if operation in {"config_restore", "config_default"}:
            text = str(self.request(self.FIXED_COMMANDS[operation], timeout_ms=timeout))
            # 固件成功时回 Settings restored complete. / Settings save as default complete.，
            # 失败时回 Default file not found: … 等（无 SD 卡时）
            if not re.search(r"complete|^ok\b", text, re.IGNORECASE):
                raise ProtocolError(f"设备返回错误：{text}")
            return "ok"
        if operation == "probe_pair":
            # 覆盖 FIXED_COMMANDS 的直发路径：要跨 ok 继续等配对结果行，见 _probe_pair
            return self._probe_pair(timeout)
        if operation == "laser_enter":
            # 覆盖 FIXED_COMMANDS 的直发路径：先把刀号标记成 T8888，固件才不会在 M321 里自己发起换刀
            return self._laser_enter(timeout)
        if operation == "home":
            # $H 会等三轴回零跑完才回 ok，不能用通讯项默认 2s 超时；显式 timeout_ms 才覆盖
            home_timeout = timeout if params.get("timeout_ms") not in (None, "") else max(timeout, self.HOME_TIMEOUT_MS)
            return self.request(self.FIXED_COMMANDS["home"], timeout_ms=home_timeout)
        if operation == "spindle_off":
            # M5 物理停主轴很快但固件回 ok 要 2.5~3.2s：超时内等住 ok 返回成功，避免前端误判失败回滚开关；
            # M5 首词在 ALWAYS_ALLOWED 里，即使上一条未回 ok 或状态为 RUN 也照常直达设备
            m5_timeout = int(params.get("timeout_ms") or max(timeout, self.SPINDLE_OFF_TIMEOUT_MS))
            return self.request(self.FIXED_COMMANDS["spindle_off"], timeout_ms=m5_timeout)
        if operation in self.FIXED_COMMANDS:
            return self._fixed_command(operation, timeout)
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
        if operation == "set_aux_mode":  # M331/M332（A1S v0.0.13 辅助模式）
            feature = str(params.get("feature", "extout")).strip()
            # A1S v0.0.13：.0 按机型区分（model 1=集尘，A1S/A1SATC=外部输出模式）；.1 自动吹气、
            # .2 台面清理、.4 静电清除、.5 MQL、.6 MQL 预启动（仅 model 5/6）；旧固件 .3 已取消。
            suffix = {"vacuum": "", "extout": "", "blow": ".1", "bed_clean": ".2",
                      "esd": ".4", "mql": ".5", "mql_prestart": ".6"}.get(feature)
            if suffix is None:
                raise ProtocolError("feature 仅支持 vacuum/extout/blow/bed_clean/esd/mql/mql_prestart")
            enabled = bool(params.get("enabled", True))
            return self.request(f"M33{1 if enabled else 2}{suffix}", timeout_ms=timeout)
        if operation in {"change_tool", "set_tool_number"}:
            # M6T<n> 换刀 / M493.2T<n> 指定当前刀具号（规约 2.4-19）。两个操作的刀号口径相同：
            # T0 探针、T8888 激光、T9999 探针模式（固件据此打开有线探针激光）、T-1 卸刀 / 标记空刀；
            # 固件对这两个指令的刀号不做范围限制，0~1000 只是规约里普通刀号的范围
            raw = params.get("tool")
            try:
                tool = -999 if isinstance(raw, bool) else int(raw)
            except (TypeError, ValueError):
                tool = -999  # 没填或不是整数：按越界报错
            if tool not in {-1, 8888, 9999} and not 0 <= tool <= 1000:
                raise ProtocolError("tool 取值范围为 0~1000，或 8888（激光）/9999（探针模式）/-1（卸刀）")
            command = f"M6T{tool}" if operation == "change_tool" else f"M493.2T{tool}"
            return self.request(command, timeout_ms=timeout)
        if operation == "set_laser_power":  # M325 S<n>（激光输出比率 10~100，规约 2.4-20）
            percent = int(params.get("percent", 100))
            if not 10 <= percent <= 100:
                raise ProtocolError("激光输出比率取值范围为 10~100（规约 M325）")
            return self.request(f"M325 S{percent}", timeout_ms=timeout)
        if operation == "spindle_on":  # M3 S<n>（主轴转速；激光模式下为激光输出功率 0~100，规约 2.4-34）
            rpm = int(params.get("rpm", 0))
            if not 0 <= rpm <= 15000:
                raise ProtocolError("主轴转速取值范围为 0~15000（规约 M3）")
            m3_timeout = int(params.get("timeout_ms") or max(timeout, self.SPINDLE_ON_TIMEOUT_MS))
            return self.request(f"M3 S{rpm}", timeout_ms=m3_timeout)
        if operation == "spindle_speed":
            return self._spindle_speed(params)
        if operation == "spindle_fan_on":  # M811 S<n>（主轴风扇 20~100）
            percent = int(params.get("percent", 100))
            if not 20 <= percent <= 100:
                raise ProtocolError("主轴风扇取值范围为 20~100（规约 M811）")
            return self.request(f"M811 S{percent}", timeout_ms=timeout)
        if operation == "machine_fan_on":  # M871 S<n>（机舱风扇 0~100）
            percent = int(params.get("percent", 100))
            if not 0 <= percent <= 100:
                raise ProtocolError("机舱风扇功率取值范围为 0~100（M871）")
            return self.request(f"M871 S{percent}", timeout_ms=timeout)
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
            self._require_remote_file_path(path, "加工（config_and_run）")
            self._require_not_halted(timeout, "加工（config_and_run）", self.SILENT_HINTS["play"])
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
            return self._play_request(path, timeout)
        if operation == "query_time":  # time（不带参数查询机器当前时间，规约 2.4-29）
            text = str(self.request("time", timeout_ms=timeout))
            pair = parse_kv_text(text)
            return pair[1] if pair else text
        if operation == "config_set":  # config-set sd <key> <value>（规约 2.7-1）
            command = f"config-set sd {self._required(params, 'key')} {self._required(params, 'value')}"
            text = str(self.request(command, timeout_ms=timeout))
            # 固件成功时回 “sd: <key> has been set to <value>”，失败时回 not enough space / source does not exist
            if not re.search(r"has been set to|^ok\b", text, re.IGNORECASE):
                raise ProtocolError(f"设备返回错误：{text}")
            return "ok"
        if operation == "config_get":  # config-get sd <key>（规约 2.7-2）
            key = self._required(params, "key")
            text = str(self.request(f"config-get sd {key}", timeout_ms=timeout))
            try:
                value = parse_config_get(text)
            except ValueError as exc:
                raise ProtocolError(f"设备返回错误：{exc}") from None
            if value is None:
                raise ProtocolError(f"Config 参数不存在：{key}")
            return value
        if operation == "playing_file":
            try:
                return self._playing_file(timeout)
            except ProtocolError as exc:
                if str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise ProtocolError(
                        "设备未应答 0xB7 加工文件查询：Carvera 固件 1.0.9 尚未实现该指令（规约 V0.16 新增）"
                    ) from None
                raise
        if operation == "download_file":
            self._require_not_halted(timeout, "文件下载（download）", self.SILENT_HINTS["download"])
            return self._download_file(params, timeout)
        if operation == "upload_file":
            self._require_not_halted(timeout, "文件上传（upload）", self.SILENT_HINTS["upload"])
            return self._upload_file(params, timeout)
        if operation == "upload_tfcard_bundle":
            self._require_not_halted(timeout, "TF 卡整包上传（upload）", self.SILENT_HINTS["upload"])
            return self._upload_tfcard_bundle(params, timeout)
        if operation == "tfcard_sync":
            self._require_not_halted(timeout, "TF 卡清单同步（sync）", self.SILENT_HINTS["upload"])
            return self._tfcard_sync(params, timeout)
        if operation == "tfcard_verify":
            self._require_not_halted(timeout, "TF 卡校验（verify）", self.SILENT_HINTS["upload"])
            return self._tfcard_verify(params, timeout)
        if operation == "tfcard_check":
            return self._tfcard_check(params)
        if operation == "discover":
            return self._discover(params)
        if operation == "probe_address":
            return self._probe_address(params)
        if operation == "probe_charge_test":
            return self._probe_charge_test(params)
        if operation == "set_machine_name":
            return self._set_machine_name(params)
        if operation == "write_sn":
            return self._write_sn(params)
        if operation == "vcal_wait":
            return self._vcal_wait(params)
        if operation == "wait_for":
            return self._wait_for(params)
        if operation == "wait_motion":
            return self._wait_motion(params)
        if operation == "move":
            return self._move(params)
        if operation == "move_machine":
            return self._move_machine(params)
        if operation == "raw":
            command = str(params.get("command", "")).strip()
            if not command:
                raise ProtocolError("raw 操作需要 command 参数")
            return self._request(command, timeout_ms=timeout, include_info=bool(params.get("include_info")))
        if operation == "raw_frame":
            return self._raw_frame(params, timeout)
        if operation == "write_local_file":
            return self._write_local_file(params)
        if operation == "write_excel":
            from .excel_table import ExcelTableError, write_excel_file

            base = Path(str(self.config.get("local_export_root") or (Path(__file__).resolve().parents[2] / "data")))
            try:
                return write_excel_file(params, base / "excel_tables")
            except ExcelTableError as exc:
                raise ProtocolError(str(exc)) from exc
        raise ProtocolError(f"不支持的 Carvera 操作：{operation}")

    def _write_local_file(self, params: dict[str, Any]) -> dict[str, Any]:
        """把标定文本结果保存到本机 data/x_calidata/ 下（路径沙箱限制在该目录内，仅写 .txt）。"""
        base = Path(str(self.config.get("local_export_root") or (Path(__file__).resolve().parents[2] / "data")))
        root = (base / "x_calidata").resolve()
        rel = str(params.get("path") or "x_calidata.txt").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/"):
            raise ProtocolError(f"本地保存路径不合法（仅允许 x_calidata 目录内相对路径）：{rel!r}")
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise ProtocolError(f"本地保存路径越界（必须在 {root} 内）：{rel!r}") from None
        if not target.name.lower().endswith(".txt"):
            raise ProtocolError(f"本地标定归档文件必须为 .txt：{target.name}")
        content = str(params.get("content") or "")
        if content and not content.endswith("\n"):
            content += "\n"
        encoded = content.encode("utf-8")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
        except OSError as exc:
            raise ProtocolError(f"本地标定文件写入失败（{target}）：{exc}") from None
        return {"path": str(target), "bytes": len(encoded)}

    def _camera_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        """从设备 WiFi 摄像头流（ws://host:82/ws_video）抓一帧 JPEG 自动保存到本机。

        纯电脑侧操作，不依赖也不占用串口/TCP 指令通道；默认按 sn 参数的最后 7 个字符命名为
        ``<SN后7位>.jpg``（也可传 filename 指定），默认存到 ``<data_dir>/camera_images/``
        （相对 save_dir 按数据目录解析）。保存后用系统默认看图软件打开（仿真模式不弹窗），
        抓完立即断开摄像头 WebSocket，不抢占后续实时画面。
        """
        return capture_camera_snapshot(params, config=self.config)

    def _raw_frame(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """按固件收包格式解析用户输入的完整帧并原样下发，收集应答帧。

        与 raw（文本指令由驱动组帧）互补：这里输入的就是下位机接收的字节
        （帧头 86 68 / 长度 / 报文类型 / 数据 / CRC16 / 帧尾 55 AA），
        下发前按当前 CRC16 变体校验，避免把坏帧打进设备。
        """
        raw = parse_hex_bytes(str(params.get("frame", "")))
        try:
            frame = parse_frame(raw, self._variant)
        except ValueError as exc:
            raise ProtocolError(f"帧解析失败：{exc}") from exc
        self._drain_stale_frames()
        self._settle_unacked(frame.text.strip() or "原始帧")
        self._tx(raw, f"原始帧 0x{frame.type:02X} {frame_type_name(frame.type)}")
        received = self._collect_raw_responses(timeout_ms)
        result = {
            "sent": {
                "type": frame.type,
                "type_name": frame_type_name(frame.type),
                "frame_hex": raw.hex(" ").upper(),
                "payload_hex": frame.payload.hex(" ").upper(),
                "payload_text": frame.text,
            },
            "received": [self._raw_frame_entry(item) for item in received],
            "timeout_ms": timeout_ms,
        }
        note = "" if received else self._busy_note()
        if note:
            result["note"] = note
        return result

    @staticmethod
    def _raw_frame_entry(frame: CarveraFrame) -> dict[str, Any]:
        """应答帧的展示结构：类型名 + 文本 + HEX；状态/诊断帧附带解析后的字典。"""
        entry: dict[str, Any] = {
            "type": frame.type,
            "type_name": frame_type_name(frame.type),
            "payload_hex": frame.payload.hex(" ").upper(),
            "text": frame.text,
        }
        if frame.type == PTYPE_STATUS_RES:
            entry["parsed"] = parse_status(frame.text)
        elif frame.type == PTYPE_DIAG_RES:
            entry["parsed"] = parse_diag(frame.text)
        return entry

    def _collect_raw_responses(self, timeout_ms: int) -> list[CarveraFrame]:
        """收集原始帧的应答：在时限内读取，收到数据后一直收到线上安静下来。

        原始帧的应答类型不固定（0x81/0x82/0x90/0x84…），不能像指令那样等某个
        终帧；以“线上安静 250ms”作为收口，超时前没有任何数据则返回空列表。
        """
        deadline = time.monotonic() + max(1, int(timeout_ms)) / 1000
        frames: list[CarveraFrame] = []
        last_rx = 0.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            data = self._io.read(min(remaining, 0.3))
            self._sync_io_generation()
            if data:
                parsed = self._parser.feed(data)
                for frame in parsed:
                    self._log_rx(frame)
                frames.extend(parsed)
                last_rx = time.monotonic()
            elif frames and time.monotonic() - last_rx >= 0.25:
                break
        return frames

    @staticmethod
    def _required(params: dict[str, Any], key: str) -> str:
        """取必填字符串参数；缺失、为 null 或空白抛 ProtocolError。

        值为 None 多半是参数写成了 ``${变量}`` 而变量不存在（render_template 对独占整串的未定义占位符
        给 None）——比如单步调试只跑本项，前序测试项写入的变量不在。不能 str() 成 "None" 当成合法值
        发给设备（曾出现拿着热点名 "None" 去扫描结果里找），按缺失报错并点明原因。
        """
        value = params.get(key, "")
        if value is None:
            raise ProtocolError(f"缺少参数：{key}（取到的是 null：引用的变量未定义）")
        value = str(value).strip()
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

    @staticmethod
    def _resolve_local_existing_file(raw_path: str, subdir: str | Path) -> Path:
        """本地源文件（NC / 固件包）查找：原路径 → <data_dir>/<subdir>/ → 发布包内置 NC 目录 → 旧兼容目录。

        机器 TF 卡源文件与聚合包推荐写 ``machine_files/...`` 相对路径，从程序内置 machine_files 目录解析。
        流程推荐写相对路径 ``nc/<文件名>``：开发机源码运行命中 <data_dir>/nc/（默认 data/nc），产线全新电脑
        数据目录为空时自动命中发布包内置 ``_internal/testsystem/nc/``。也兼容旧流程存下的开发机绝对路径
        （原路径不存在时同样按文件名回退查找）。都找不到时返回原路径，由调用方原有报错抛出。
        """
        machine_file = _resolve_machine_files_path(raw_path)
        if machine_file is not None:
            return machine_file
        p = Path(str(raw_path))
        if p.is_file():
            return p
        rel = Path(str(subdir).replace("\\", "/")) / _local_basename(raw_path)
        candidates = [Path(data_dir()) / rel]
        subdir_name = Path(str(subdir).replace("\\", "/")).name
        if subdir_name == "nc":
            candidates.append(_bundled_nc_dir() / _local_basename(raw_path))
        elif subdir_name == "packages":
            candidates.append(_bundled_machine_files_dir() / _local_basename(raw_path))
        candidates += [
            Path(sys.executable).resolve().parent / "data" / rel,
            Path(__file__).resolve().parents[2] / "src" / "data" / rel,
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return p

    def _upload_local_if_given(self, params: dict[str, Any], device_path: str, timeout_ms: int) -> None:
        """play/config_and_run 的可选 local_path：给了本地文件就先上传到设备目标路径再执行。"""
        local_raw = str(params.get("local_path", "")).strip()
        if local_raw:
            local_path = str(self._resolve_local_existing_file(local_raw, "nc"))
            upload_params = {
                "local_path": local_path,
                "path": device_path,
                "skip_same": bool(params.get("skip_same", False)),
                "verify_md5": bool(params.get("verify_md5", False)),
            }
            self._upload_file(upload_params, timeout_ms)

    def _halt_detail(self, reason: Any) -> str:
        """状态帧 H: 停机原因码 → 带中文说明的括号文本（无原因返回空串）。"""
        if not isinstance(reason, int) or isinstance(reason, bool):
            return f"（代码 {reason}）" if reason not in (None, "") else ""
        label = self.HALT_REASON_LABELS.get(reason)
        return f"（{label}，代码 {reason}）" if label else f"（代码 {reason}）"

    def _poll_timeout_ms(self, params: dict[str, Any]) -> int:
        """读取等待操作的 timeout_ms（缺省用通讯项配置超时）并校验为正数。"""
        value = params.get("timeout_ms")
        if value in (None, ""):
            value = self.config.get("timeout_ms", 2000)
        try:
            timeout_ms = int(value)
        except (TypeError, ValueError):
            raise ProtocolError("timeout_ms 必须是整数毫秒") from None
        if timeout_ms <= 0:
            raise ProtocolError("timeout_ms 必须大于 0")
        return timeout_ms

    def _poll_interval_s(self, params: dict[str, Any], minimum_ms: int = 10, maximum_ms: int = 5000) -> float:
        """轮询间隔（毫秒参数 → 秒），限制在安全范围内。"""
        value = params.get("poll_ms")
        if value in (None, ""):
            value = 40
        try:
            interval_ms = int(value)
        except (TypeError, ValueError):
            raise ProtocolError("poll_ms 必须是整数毫秒") from None
        return max(minimum_ms, min(maximum_ms, interval_ms)) / 1000

    def _wait_for(self, params: dict[str, Any]) -> dict[str, Any]:
        """轮询 status / diagnose，直到指定字段满足条件；返回满足条件时的完整快照。

        用于等固件异步变化/诊断回读滞后：诊断位在开关指令后约 0.2~0.5 秒才更新，
        固定 sleep 要么白等要么不够；这里每次重新查询，条件成立立即返回，超时报最后值。
        """
        source = str(params.get("source", "status")).strip().lower()
        if source not in {"status", "diagnose"}:
            raise ProtocolError("wait_for 的 source 仅支持 status 或 diagnose")
        path = str(params.get("path", "")).strip()
        if not path:
            raise ProtocolError("wait_for 需要 path 参数（如 state、spindle.current、probe.probe）")
        operator = str(params.get("operator", "equals")).strip()
        if operator not in _WAIT_OPERATORS:
            raise ProtocolError(f"wait_for 不支持的操作符：{operator}")
        if operator not in {"truthy", "exists"} and "expected" not in params:
            raise ProtocolError("wait_for 需要 expected 参数")
        expected = params.get("expected")
        timeout_ms = self._poll_timeout_ms(params)
        interval_s = self._poll_interval_s(params)
        command = CMD_STATUS if source == "status" else "diagnose"
        deadline = time.monotonic() + timeout_ms / 1000
        last_value: Any = None
        has_value = False
        last_error = ""
        need_full_drain = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with self._io_guard():
                    data = self._request(command, timeout_ms=max(1, min(int(remaining * 1000), 1500)),
                                         drain=need_full_drain)
                need_full_drain = False
                actual = resolve_path(data, path)
                last_value = actual
                has_value = True
                last_error = ""
                if _wait_match(actual, operator, expected):
                    return data
            except ProtocolError as exc:
                # 超时或通讯异常后下一轮做完整清理，避免迟到应答污染下一次采样
                need_full_drain = True
                last_error = str(exc)
            except (KeyError, IndexError, TypeError):
                last_error = f"响应里没有路径 {path}"
            wait_s = min(interval_s, max(0.0, deadline - time.monotonic()))
            if wait_s > 0:
                self._sleep(wait_s)
        target = f"{source}.{path} {operator} {expected!r}" if operator not in {"truthy", "exists"} else f"{source}.{path} {operator}"
        detail = f"最后值 {last_value!r}" if has_value else f"未读到该字段（{last_error or '无响应'}）"
        if has_value and last_error:
            detail += f"，{last_error}"
        raise ProtocolError(f"等待设备条件超时（{timeout_ms} ms）：{target}；{detail}")

    def _wait_motion(self, params: dict[str, Any]) -> dict[str, Any]:
        """等待设备运动停止：先让固件开始执行，再轮询到状态 Idle 且机械坐标连续两次不变。

        用于 home / goto 这类 ok 之后才真正运动的指令：固件回 ok 只代表已接受，
        立即查状态可能还是 Idle（运动尚未开始）；先等 settle_ms 再要求相邻两次位置一致。
        """
        timeout_ms = self._poll_timeout_ms(params)
        interval_s = self._poll_interval_s(params)
        try:
            settle_value = params.get("settle_ms")
            settle_ms = 250 if settle_value in (None, "") else int(settle_value)
            tolerance_value = params.get("tolerance")
            tolerance = 0.01 if tolerance_value in (None, "") else abs(float(tolerance_value))
        except (TypeError, ValueError):
            raise ProtocolError("settle_ms / tolerance 必须是数字") from None
        deadline = time.monotonic() + timeout_ms / 1000
        if settle_ms > 0:
            initial_wait = min(settle_ms / 1000, max(0.0, deadline - time.monotonic()))
            if initial_wait > 0:
                self._sleep(initial_wait)
        last_state = ""
        last_mpos: list[float] | None = None
        prev_mpos: list[float] | None = None
        last_error = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                status = self.request(CMD_STATUS, timeout_ms=max(1, min(int(remaining * 1000), 1000)))
            except ProtocolError as exc:
                last_error = str(exc)
                prev_mpos = None
                wait_s = min(interval_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    self._sleep(wait_s)
                continue
            state = str(status.get("state", "")).strip()
            last_state = state or last_state
            mpos = status.get("mpos")
            if (
                isinstance(mpos, list)
                and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in mpos)
            ):
                last_mpos = [float(value) for value in mpos]
            if state.upper() == "ALARM":
                raise ProtocolError(f"等待运动停止时设备进入 Alarm 状态{self._halt_detail(status.get('halt_reason'))}")
            if state.upper() == "IDLE" and last_mpos is not None:
                if (
                    prev_mpos is not None and len(prev_mpos) == len(last_mpos)
                    and all(abs(a - b) <= tolerance for a, b in zip(last_mpos, prev_mpos))
                ):
                    return status
                prev_mpos = list(last_mpos)
            else:
                prev_mpos = None
            wait_s = min(interval_s, max(0.0, deadline - time.monotonic()))
            if wait_s > 0:
                self._sleep(wait_s)
        detail = f"最后状态 {last_state or '未知'}，位置 {last_mpos if last_mpos is not None else '未知'}"
        if last_error:
            detail += f"，最后错误 {last_error}"
        raise ProtocolError(f"等待运动停止超时（{timeout_ms} ms）：{detail}")

    def _move(self, params: dict[str, Any]) -> dict[str, Any]:
        """相对移动并等待到位：G91G1<轴><距离>F<进给>（无 feed 时 G91G0），轮询确认真正走到目标。

        固件对 G0/G1 先回 ok 再入运动规划，ok 不代表到位；这里先读初始机械坐标，
        再等待状态回 Idle 且该轴坐标到达 初始+距离（容差 tolerance），超时/报警都按错误抛出。
        """
        axis = self._axis(params)
        distance_text = self._num(params, "distance")
        distance = float(distance_text)
        if distance == 0:
            raise ProtocolError("move 的 distance 不能为 0")
        feed = params.get("feed")
        if feed not in (None, ""):
            try:
                feed_value = float(feed)
            except (TypeError, ValueError):
                raise ProtocolError("move 的 feed 必须是数字") from None
            if feed_value <= 0:
                raise ProtocolError("move 的 feed 必须大于 0")
            command = f"G91G1{axis}{distance_text}F{feed_value:g}"
        else:
            command = f"G91G0{axis}{distance_text}"
        timeout_ms = self._poll_timeout_ms(params)
        interval_s = self._poll_interval_s(params)
        try:
            tolerance_value = params.get("tolerance")
            tolerance = 0.2 if tolerance_value in (None, "") else abs(float(tolerance_value))
        except (TypeError, ValueError):
            raise ProtocolError("move 的 tolerance 必须是数字") from None
        index = {"X": 0, "Y": 1, "Z": 2, "A": 3}[axis]
        initial = self.request(CMD_STATUS, timeout_ms=min(timeout_ms, 5000))
        mpos = initial.get("mpos")
        if not isinstance(mpos, list) or len(mpos) <= index:
            raise ProtocolError("状态报文缺少机械坐标 MPos，无法等待运动到位")
        try:
            start = float(mpos[index])
        except (TypeError, ValueError):
            raise ProtocolError(f"状态报文里的 {axis} 轴坐标不是数字：{mpos[index]!r}") from None
        target = start + distance
        deadline = time.monotonic() + timeout_ms / 1000
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        self.request(command, timeout_ms=remaining_ms)
        last_state = ""
        last_pos: float | None = None
        last_error = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                status = self.request(CMD_STATUS, timeout_ms=max(1, min(int(remaining * 1000), 1000)))
            except ProtocolError as exc:
                last_error = str(exc)
                wait_s = min(interval_s, max(0.0, deadline - time.monotonic()))
                if wait_s > 0:
                    self._sleep(wait_s)
                continue
            state = str(status.get("state", "")).strip()
            last_state = state or last_state
            mpos = status.get("mpos")
            if isinstance(mpos, list) and len(mpos) > index:
                try:
                    last_pos = float(mpos[index])
                except (TypeError, ValueError):
                    pass
            if state.upper() == "ALARM":
                pos_text = f"{last_pos:.3f}" if last_pos is not None else "未知"
                raise ProtocolError(
                    f"{axis} 轴移动过程中设备进入 Alarm 状态{self._halt_detail(status.get('halt_reason'))}："
                    f"目标 {target:.3f}，当前位置 {pos_text}"
                )
            if state.upper() == "IDLE" and last_pos is not None and abs(last_pos - target) <= tolerance:
                return status
            wait_s = min(interval_s, max(0.0, deadline - time.monotonic()))
            if wait_s > 0:
                self._sleep(wait_s)
        pos_text = f"{last_pos:.3f}" if last_pos is not None else "未知"
        detail = f"目标 {target:.3f}，最后状态 {last_state or '未知'}，位置 {pos_text}"
        if last_error:
            detail += f"，最后错误 {last_error}"
        raise ProtocolError(f"等待 {axis} 轴移动到位超时（{timeout_ms} ms）：{detail}")

    MACHINE_SOFT_LIMITS = {"X": (-302.0, 0.0), "Y": (-212.0, 0.0), "Z": (-121.0, 0.0)}

    def _move_machine(self, params: dict[str, Any]) -> dict[str, Any]:
        """绝对机械坐标到位：目标减当前 mpos 算相对差，已到位免发零位移指令；X/Y/Z 先按 TFcard 软限位预检。"""
        axis = self._axis(params)
        raw_pos = params.get("position")
        if isinstance(raw_pos, bool) or raw_pos in (None, ""):
            raise ProtocolError("move_machine 需要数值参数 position（目标机械坐标 mm）")
        try:
            position = float(raw_pos)
            tolerance = 0.1 if params.get("tolerance") in (None, "") else abs(float(params["tolerance"]))
        except (TypeError, ValueError):
            raise ProtocolError("move_machine 的 position / tolerance 必须是数字") from None
        if not math.isfinite(position) or tolerance <= 0:
            raise ProtocolError("move_machine 的 position 必须有限且 tolerance 必须大于 0")
        if axis in self.MACHINE_SOFT_LIMITS:
            lo, hi = self.MACHINE_SOFT_LIMITS[axis]
            if not lo <= position <= hi:
                raise ProtocolError(
                    f"move_machine 目标 {axis}={position:g} mm 超出 TFcard 软限位范围 [{lo:g}, {hi:g}] mm，已拒绝下发"
                )
        timeout_ms = self._poll_timeout_ms(params)
        poll_ms = int(params.get("poll_ms") or 50)
        initial = self.request(CMD_STATUS, timeout_ms=min(timeout_ms, 5000))
        mpos = initial.get("mpos")
        index = {"X": 0, "Y": 1, "Z": 2, "A": 3}[axis]
        if not isinstance(mpos, list) or len(mpos) <= index:
            raise ProtocolError("状态报文缺少机械坐标 MPos，无法定位到机械坐标")
        distance = position - float(mpos[index])
        if abs(distance) <= tolerance:
            if str(initial.get("state", "")).strip().upper() == "IDLE":
                return initial
            return self._wait_motion({"timeout_ms": timeout_ms, "settle_ms": 250, "poll_ms": poll_ms})
        return self._move({
            "axis": axis, "distance": distance, "feed": params.get("feed"),
            "tolerance": tolerance, "timeout_ms": timeout_ms, "poll_ms": poll_ms,
        })

    def _wait_state(self, reached: Any, timeout_ms: int, message: str) -> str:
        """轮询状态查询直到条件满足（用于 ! / ~ 这类没有应答帧的指令），超时按设备错误抛出。"""
        deadline = time.monotonic() + timeout_ms / 1000
        last_seen = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                state = str(self.request(CMD_STATUS, timeout_ms=max(1, int(remaining * 1000))).get("state", ""))
                if reached(state):
                    return "ok"
                last_seen = f"（当前状态 {state or '未知'}）"
            except ProtocolError as exc:
                last_seen = f"（{exc}）"
            self._sleep(0.05)
        raise ProtocolError(message + last_seen)

    def _machine_time(self, timeout_ms: int) -> int:
        """查询机器时钟（time，无参数）：返回整数秒，应答不是 time = <整数> 时按设备错误抛出。"""
        text = str(self.request("time", timeout_ms=timeout_ms))
        pair = parse_kv_text(text)
        value = pair[1] if pair and pair[0].strip() == "time" else ""
        if not value.isdigit():
            raise ProtocolError(f"设备返回错误：{text}")
        return int(value)

    def _unlock(self, timeout_ms: int) -> str:
        """$X 解锁：固件只在 HALT（Alarm）状态下应答 “[Caution: Unlocked]\\nok”，其余时候静默。

        所以先查状态：已锁定就发 $X 等应答；未锁定时 $X 是空操作，只发不等。
        真机的 ? 回读有滞后（A1SATC 实测 0.1~2.5s）：刚解锁完状态里还是 Alarm，这时再发 $X 不会有应答，
        等一小会儿没等到就再读一次状态——已经不是 Alarm 就当解锁成功，别干等到通讯超时。
        """
        state = self.request(CMD_STATUS, timeout_ms=timeout_ms).get("state")
        if state != "Alarm":
            self.send("$X")
            return "ok"
        with self._io_guard():
            self._tx(pack_frame(PTYPE_CTRL_MULTI, b"$X", self._variant), "指令 $X")
            try:
                self._wait_async_line(
                    time.monotonic() + min(timeout_ms, self.UNLOCK_REPLY_WAIT_MS) / 1000,
                    self.TERMINAL_OK, self.TIMEOUT_MESSAGE, quiet=True,
                )
            except ProtocolError as exc:
                if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise
                if self.request(CMD_STATUS, timeout_ms=timeout_ms).get("state") != "Alarm":
                    return "ok"
                raise
            return "ok"

    @staticmethod
    def _require_remote_file_path(path: str, action: str) -> None:
        """拒绝以 / 结尾的目录路径直接当文件加工/下载，以及带换行注入的路径。"""
        if path.endswith("/"):
            raise ProtocolError(
                f"{action} 的设备路径指向目录（以 / 结尾）：{path}——请指定目录内的具体文件名"
            )
        if any(ch in path for ch in ("\r", "\n", "\x00")):
            raise ProtocolError(f"{action} 的设备路径包含非法换行或控制字符")

    @staticmethod
    def _path_arg(path: str) -> str:
        """把远端路径编码成固件可正确切词的参数（空格→0x01 等、\\ → /），并拒绝控制字符注入。"""
        text = str(path)
        if any(ch in text for ch in ("\r", "\n", "\x00")):
            raise ProtocolError("设备路径包含非法换行或 NUL 控制字符")
        return escape_arg(text.strip(), path=True)

    def _collect_e_flag(self, params: dict[str, Any]) -> bool:
        """ls/mkdir/rm/mv 是否追加 -e 旗标：A1S ESP32 固件默认不带已足够（0x83~0x85 帧照发），留给需 -e 的固件开启。"""
        return bool(params.get("collect_e_flag", self.config.get("collect_e_flag", False)))

    def _max_transfer_bytes(self, params: dict[str, Any]) -> int:
        raw = params.get("max_file_bytes") or self.config.get("max_transfer_bytes") or self.DEFAULT_MAX_TRANSFER_BYTES
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ProtocolError(f"max_file_bytes 必须是整数：{raw}") from None
        if value <= 0:
            raise ProtocolError("max_file_bytes 必须大于 0")
        return value

    def _remote_md5_hex(self, remote_path: str, timeout_ms: int) -> tuple[str | None, str]:
        """调用设备 md5sum 计算远端文件真实内容 MD5（区别于 0xB1 可能过期的旁路 MD5），返回（32位hex或None, 原文）。"""
        text = self.request(f"md5sum {self._path_arg(remote_path)}", timeout_ms=max(3000, int(timeout_ms)))
        raw = "\n".join(str(item) for item in text) if isinstance(text, list) else str(text)
        match = re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", raw)
        return (match.group(0).lower() if match else None), raw

    def _expect_frame(
        self, accepted: set[int], deadline: float, notes: list[str] | None = None,
    ) -> CarveraFrame:
        """等待指定类型的文件传输帧；告警/错误/取消帧直接抛错，其余说明性文本收进 notes 供超时诊断。"""
        while True:
            frame = self._wait_frame(deadline)
            if frame.type in accepted:
                return frame
            if frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                continue
            if frame.type != PTYPE_NORMAL_INFO:
                self._raise_transfer_error(frame)
            if notes is not None and frame.text:
                prefix = "" if frame.type == PTYPE_NORMAL_INFO else f"0x{frame.type:02X} "
                notes.append(f"{prefix}{frame.text.strip()}")
                if len(notes) > 20:
                    del notes[:-20]

    def _raise_transfer_error(self, frame: CarveraFrame) -> None:
        """文件传输中收到告警/错误/取消帧：带上设备给出的原因抛错；其他类型由调用方继续等待。"""
        if frame.type == PTYPE_ALARM_INFO:
            raise ProtocolError(f"设备告警：{frame.text}")
        if frame.type == PTYPE_LOAD_ERROR:
            raise ProtocolError(f"设备返回错误：{frame.text or '未知原因'}")
        if frame.type == PTYPE_FILE_CAN:
            notes: list[str] = []
            # 真机 0.0.14 的 0xB5 帧负载本身就是错误文本（如 Error: failed to open file [/sd/x]!），
            # 0.0.13/旧固件另有随后的 0x90 行；"ok" 是仿真的占位负载不算原因
            cancel_text = frame.text.replace("\x00", "").strip()
            if cancel_text and cancel_text.lower() != "ok":
                notes.append(cancel_text)
            self._read_tail(notes, self.TAIL_READ_S)  # 固件在取消帧之后才打印原因
            self._settle_after_abort()
            self._transfer_closed = True  # 设备已自行退出传输态，不必再发取消帧
            raise ProtocolError("设备取消了文件传输" + (f"：{' / '.join(notes)}" if notes else ""))

    def _settle_after_abort(self) -> None:
        """传输出错/取消后固件盲等 1 秒才恢复指令处理，等它结束再放行下一条指令。"""
        self._sleep(self.TRANSFER_ABORT_SETTLE_S)

    def _cancel_transfer(self) -> None:
        """给设备发取消帧（0xB5），让它退出传输态——否则设备最长 29 秒不处理普通指令。"""
        if self._transfer_closed:
            self._transfer_closed = False
            return
        self._transfer_closed = False
        try:
            self._tx(pack_frame(PTYPE_FILE_CAN, b"", self._variant), "取消文件传输（0xB5）")
        except Exception as exc:  # 取消失败不能盖住原始错误
            log_comm("ERR", f"发送取消帧失败：{exc}")
            return
        self._settle_after_abort()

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
        # 串口与 USB（MakeraZ1 整机的 WinUSB 接口）都按 USB 通道的 128 字节；WiFi 用 8192
        if self.config.get("transport", "simulator") in {"serial", "usb"}:
            return DEFAULT_FRAME_SIZE_USB
        return DEFAULT_FRAME_SIZE_WIFI

    def _download_file(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """下载设备文件（固件 Player.cpp 的 download 流程，序号从 1 开始）。

        ``download <path>`` → 设备先回 0xB1（文件 MD5）→ 上位机 0xB2 索取摘要 → 设备 0xB2
        （总帧数 4B + 帧长 2B，帧长由设备决定：串口 128 / WiFi 8192）→ 上位机逐帧发 0xB3
        索取（序号从 1 开始）→ 上位机 0xB4 → 设备 0xB4 ok。
        设备busy或文件不存在时回 0xB5 取消帧，原因在随后的 0x90 里。
        ``timeout_ms`` 为单次握手/单帧应答超时上限；``local_path`` 指向目录（或带路径分隔符结尾）
        时自动在目录下以远端文件名保存。超时错误会附带当前阶段与期间收到的设备文本。
        """
        remote_path = self._required(params, "path")
        self._require_remote_file_path(remote_path, "下载文件（download）")
        remote_name = remote_path.rstrip("/").rsplit("/", 1)[-1] or "download.nc"
        local_raw = self._required(params, "local_path")
        raw_text = str(local_raw)
        local_path = Path(raw_text)
        if _missing_windows_drive(raw_text) or (local_path.is_absolute() and not Path(local_path.anchor).exists()):
            # 流程写死了本机盘符绝对路径（如开发机 D:\...），产线机器无该盘符时回退到数据目录 download 下
            local_path = Path(data_dir()) / "download" / _local_basename(raw_text)
        if local_raw.endswith(("/", "\\")) or local_path.is_dir():
            local_path = local_path / remote_name
        local_root = params.get("local_root") or self.config.get("download_root")
        if local_root:
            root_path = Path(str(local_root)).resolve()
            resolved = local_path.resolve()
            try:
                resolved.relative_to(root_path)
            except ValueError:
                raise ProtocolError(f"下载保存路径越出允许的根目录（{root_path}）：{local_path}") from None
            local_path = resolved
        max_bytes = self._max_transfer_bytes(params)
        esc_remote = self._path_arg(remote_path)
        notes: list[str] = []
        stage = "等待设备返回文件 MD5（0xB1 握手帧）"
        log_comm("EVT", f"开始下载设备文件 {remote_path}")
        self._transfer_closed = False
        self._transfer_in_progress = True
        try:
            self._drain_stale_frames()
            deadline = time.monotonic() + timeout_ms / 1000
            self._tx(
                pack_frame(PTYPE_CTRL_MULTI, f"download {esc_remote}".encode(), self._variant),
                f"指令 download {remote_path}",
            )
            device_md5 = self._expect_frame({PTYPE_FILE_MD5}, deadline, notes).text
            preferred = self._file_frame_size()
            stage = "索取文件摘要后等待设备回 0xB2（总帧数与帧长）"
            self._tx(
                pack_frame(PTYPE_FILE_VIEW, (0).to_bytes(4, "big") + preferred.to_bytes(2, "big"), self._variant),
                f"索取文件摘要（期望帧长 {preferred}）",
            )
            view = self._expect_frame({PTYPE_FILE_VIEW}, deadline, notes)
            if len(view.payload) < 6:
                raise ProtocolError(f"文件摘要报文格式错误：{view.payload.hex(' ')}")
            total_frames = int.from_bytes(view.payload[0:4], "big")
            frame_size = int.from_bytes(view.payload[4:6], "big")
            if total_frames and not frame_size:
                raise ProtocolError("文件摘要报文格式错误：帧长为 0")
            max_chunk = FrameParser.MAX_FRAME_LENGTH - 7
            if frame_size > max_chunk:
                raise ProtocolError(f"设备返回的文件帧长 {frame_size} 超出上限 {max_chunk}")
            if total_frames and total_frames * frame_size > max_bytes:
                raise ProtocolError(
                    f"文件声明大小（{total_frames} 帧 × {frame_size} 字节）超过最大允许传输字节数 {max_bytes}"
                )
            data = bytearray()
            retries = 0
            seq = 1
            while seq <= total_frames:
                stage = f"等待第 {seq}/{total_frames} 帧数据（0xB3）"
                self._io.write(pack_frame(PTYPE_FILE_DATA, seq.to_bytes(4, "big"), self._variant))
                self._sync_io_generation()
                # 每帧单独计算超时，且从请求真正发出后起算（底层慢重连不吃单帧应答预算）
                deadline = time.monotonic() + timeout_ms / 1000
                frame = self._expect_frame({PTYPE_FILE_DATA, PTYPE_FILE_RETRY}, deadline, notes)
                got_seq = int.from_bytes(frame.payload[0:4], "big") if len(frame.payload) >= 4 else -1
                chunk = frame.payload[4:] if frame.type == PTYPE_FILE_DATA and got_seq == seq else b""
                # 非末帧必须足长，否则后续字节整体错位拼接；长度异常按坏帧重发而不是收下错位数据
                chunk_ok = bool(chunk) and (len(chunk) == frame_size if seq < total_frames else len(chunk) <= frame_size)
                if frame.type == PTYPE_FILE_RETRY or got_seq != seq or not chunk_ok:
                    retries += 1
                    log_comm("ERR", f"下载第 {seq} 帧未收到有效数据，重发请求（第 {retries} 次）")
                    if retries > self.TRANSFER_MAX_RETRIES:
                        raise ProtocolError(f"文件下载重传次数过多（第 {seq} 帧）")
                    continue
                data += chunk
                seq += 1
            deadline = time.monotonic() + timeout_ms / 1000
            stage = "发送下载结束帧后等待设备回 0xB4 确认"
            self._tx(pack_frame(PTYPE_FILE_END, b"", self._variant), "下载结束帧")
            self._expect_frame({PTYPE_FILE_END}, deadline, notes)
        except BaseException as exc:
            self._cancel_transfer()
            if isinstance(exc, ProtocolError) and str(exc).startswith(self.TIMEOUT_MESSAGE):
                detail = f"{self.TIMEOUT_MESSAGE}（下载 {remote_path}：{stage}，超时上限 {timeout_ms} ms）"
                if notes:
                    detail += f"；期间设备返回：{' / '.join(notes[-5:])}"
                detail += "；请确认远端路径是存在的具体文件（不是目录），可先用 list_files 核对"
                log_comm("ERR", detail)
                raise ProtocolError(detail) from None
            raise
        finally:
            self._transfer_in_progress = False
        md5 = hashlib.md5(bytes(data)).hexdigest()
        # 设备的 0xB1 MD5 来自上传时存的旁路文件，可能过期或为空：默认只记录 md5_ok；
        # 开启 strict_md5 时不一致直接判失败，且不把坏文件写到目标路径
        md5_ok = device_md5.lower() == md5 if re.fullmatch(r"[0-9a-fA-F]{32}", device_md5) else None
        if md5_ok is False:
            log_comm("ERR", f"下载文件 MD5 与设备不一致：本地 {md5}，设备 {device_md5}")
            if params.get("strict_md5", False):
                raise ProtocolError(f"下载文件 MD5 校验失败（strict_md5 已开启）：本地 {md5}，设备 {device_md5}")
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(bytes(data))
        except OSError as exc:
            raise ProtocolError(f"文件已从设备收完，但本地保存失败（{local_path}）：{exc}") from exc
        log_comm(
            "EVT",
            f"下载完成 {remote_path} → {local_path}（{len(data)} 字节，{total_frames} 帧 × {frame_size}，重试 {retries} 次）",
        )
        return {
            "path": remote_path,
            "local_path": str(local_path),
            "size": len(data),
            "frames": total_frames,
            "frame_size": frame_size,
            "md5": md5,
            "device_md5": device_md5,
            "md5_ok": md5_ok,
        }

    #: 传输循环里进度上报的最小间隔（秒）：帧很多时不逐帧回调；0% 与 100% 不受限制
    PROGRESS_MIN_INTERVAL_S = 0.4

    def _transfer_progress(self, label: str) -> Callable[[int, int], None]:
        """生成传输循环用的进度上报函数 ``report(done, total)``：换算成百分比、限频后交给 report_progress。"""
        last = {"percent": -1, "at": 0.0}

        def report(done: int, total: int) -> None:
            percent = min(100, int(done * 100 / max(int(total), 1)))
            now = time.monotonic()
            if percent == last["percent"] or (percent not in (0, 100) and now - last["at"] < self.PROGRESS_MIN_INTERVAL_S):
                return
            last["percent"], last["at"] = percent, now
            self.report_progress(percent, f"{label}：{done}/{total} 帧")

        return report

    @contextmanager
    def _remap_progress(self, mapper: Callable[[int, str], tuple[int, str]]) -> Iterator[None]:
        """内层操作报的 0~100 进度经 mapper 换算后转交给外层回调（整包上传、固件升级这类多段操作用）。

        mapper 返回（换算后的百分比，阶段说明）；限频规则与单文件传输一致，但换算后百分比变了就一定报。
        """
        outer = self._progress_reporter
        if outer is not None:
            last = {"percent": -1, "at": 0.0}

            def relay(percent: int, message: str) -> None:
                mapped_percent, mapped_message = mapper(percent, message)
                now = time.monotonic()
                if mapped_percent == last["percent"] or (
                    mapped_percent not in (0, 100) and now - last["at"] < self.PROGRESS_MIN_INTERVAL_S
                ):
                    return
                last["percent"], last["at"] = mapped_percent, now
                try:
                    outer(mapped_percent, mapped_message)
                except Exception:  # noqa: BLE001 - 同 report_progress：展示失败不打断设备操作
                    pass

            self._progress_reporter = relay
        try:
            yield
        finally:
            self._progress_reporter = outer

    def _tfcard_check(self, params: dict[str, Any]) -> dict[str, Any]:
        """TF 卡快速检测：对目标目录发 ls，验证卡已挂载可读（已格式化的空卡 ls 返回空目录也算通过）。

        未插卡/未格式化 FAT32/卡损坏时设备对 ls 会 0x85 报错或不应答，这里归一成 ok=False + 原因，
        不抛异常（供流程断言 ok 并把 reason 展示给产线）。典型用法：固件升级后、TF 整包上传前先排
        一项，把「卡没挂上」与「上传/升级失败」区分开（固件侧 format_if_mount_failed=0，裸卡永不
        自动挂载，只能人工格式化，见 docs/A1S_TFCARD_UPGRADE.md §5）。
        """
        path = str(params.get("path") or "/sd").strip() or "/sd"
        if not path.startswith("/") or path == "/" or ".." in path.split("/"):
            raise ProtocolError(f"TF 卡检测目录非法：{path!r}（应为 /sd 之类的 SD 绝对路径）")
        label = str(params.get("label") or "TF 卡检测").strip()
        timeout_ms = max(2000, min(int(params.get("timeout_ms", 8000) or 8000), 120000))
        try:
            res = self.request(f"ls {self._path_arg(path)}", timeout_ms=timeout_ms)
        except ProtocolError as exc:
            text = str(exc)
            hint = "请确认卡已插入并格式化为 FAT32（固件不会自动格式化），或检查设备连接"
            if text.startswith(self.TIMEOUT_MESSAGE):
                reason = f"{label}：设备未应答 ls {path}（卡未挂载、未插卡或连接异常）——{hint}"
            else:
                reason = f"{label}：设备拒绝读取 {path}（{text}）——{hint}"
            return {"ok": False, "mounted": False, "path": path, "reason": reason, "summary": reason}
        entries = res if isinstance(res, list) else ([] if res == "OK" else [str(res)])
        reason = f"{label}：卡已挂载，{path} 可读（{len(entries)} 项）"
        return {"ok": True, "mounted": True, "path": path, "entries": len(entries),
                "reason": reason, "summary": reason}

    def _upload_tfcard_bundle(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """把本地 TF 卡内容 zip 整包解压并覆盖上传到 SD 卡（默认 /sd），卡上已有同名文件直接替换。

        包放在数据目录 ``tfcard/`` 下（也可传 ``bundle`` 绝对路径）；条目路径按 zip 内相对路径落到
        ``remote_root`` 下（例如包内 ``config.txt`` → ``/sd/config.txt``、``gcodes/x.nc`` → ``/sd/gcodes/x.nc``，
        隐藏目录如 ``.VCal/VCalInput.json`` 也会一并上传）。只增改覆盖，不删除卡上其它原有文件。
        """
        import tempfile
        import zipfile

        variant = str(params.get("variant") or "A1SATC").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", variant):
            raise ProtocolError(f"TF 卡变体名称非法：{variant!r}")
        remote_root = str(params.get("remote_root") or "/sd").strip().rstrip("/")
        if not remote_root.startswith("/") or remote_root == "/" or ".." in remote_root.split("/"):
            raise ProtocolError(f"TF 卡目标根目录非法：{remote_root!r}（应为 /sd 之类的 SD 子目录）")
        self._path_arg(remote_root)

        tfcard_dir = Path(data_dir()) / "tfcard"
        bundle_raw = str(params.get("bundle") or "").strip()
        bundle_path: Path | None = None
        if bundle_raw:
            direct = Path(bundle_raw)
            if direct.is_file():
                bundle_path = direct
            else:
                candidate = tfcard_dir / _local_basename(bundle_raw)
                if candidate.is_file():
                    bundle_path = candidate
        else:
            matches = sorted(tfcard_dir.glob(f"{variant}-TFcard*.zip")) if tfcard_dir.is_dir() else []
            if matches:
                bundle_path = matches[-1]
        if bundle_path is None or not bundle_path.is_file():
            raise ProtocolError(
                f"找不到 TF 卡文件包（bundle={bundle_raw or f'{variant}-TFcard*.zip'}，查找目录 {tfcard_dir}）"
            )

        try:
            zf = zipfile.ZipFile(bundle_path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ProtocolError(f"TF 卡文件包读取失败（{bundle_path}）：{exc}") from exc

        with zf:
            files: list[tuple[str, int]] = []
            seen: set[str] = set()
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename.replace("\\", "/")
                parts = rel.split("/")
                if (
                    not rel or rel.startswith("/")
                    or any(part in ("", ".", "..") for part in parts)
                    or ":" in parts[0]
                    or any(ord(ch) < 32 for ch in rel)
                ):
                    raise ProtocolError(f"TF 卡文件包含非法路径条目：{info.filename!r}")
                if rel in seen:
                    raise ProtocolError(f"TF 卡文件包含重复条目：{rel}")
                seen.add(rel)
                files.append((rel, int(info.file_size)))
            if not files:
                raise ProtocolError(f"TF 卡文件包为空：{bundle_path}")
            total_bytes = sum(size for _, size in files)
            max_total = int(params.get("max_total_bytes") or 1024 * 1024 * 1024)
            if total_bytes > max_total:
                raise ProtocolError(f"TF 卡文件包总大小 {total_bytes} 字节超过上限 {max_total} 字节")

            dirs: set[str] = set()
            for rel, _ in files:
                parts = rel.split("/")[:-1]
                for idx in range(1, len(parts) + 1):
                    dirs.add("/".join(parts[:idx]))

            budget_ms = int(params.get("timeout_ms") or max(timeout_ms, 1500000))
            per_ms = int(params.get("per_file_timeout_ms") or 180000)
            # 建目录前先快速确认卡已挂载可读：未插卡/未格式化时 mkdir 与上传只会以含糊的设备报错收场，
            # 这里直接给「卡没挂上」的明确失败原因（流程里已单独排 tfcard_check 时这一步几乎零开销）
            probe = self._tfcard_check({"path": remote_root, "label": "TF 卡整包上传前检测", "timeout_ms": 8000})
            if not probe.get("ok"):
                raise ProtocolError(f"TF 卡整包上传中止：{probe.get('reason')}")
            deadline = time.monotonic() + budget_ms / 1000.0
            for d in sorted(dirs, key=lambda s: (s.count("/"), s)):
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise ProtocolError(f"TF 卡整包上传超时（建目录阶段超过总预算 {budget_ms} ms）")
                try:
                    self.request(
                        f"mkdir {self._path_arg(f'{remote_root}/{d}')}",
                        timeout_ms=min(8000, max(1000, remaining_ms)),
                    )
                except ProtocolError as exc:
                    if str(exc).startswith(self.TIMEOUT_MESSAGE):
                        raise

            log_comm("EVT", f"开始 TF 卡整包覆盖上传 {bundle_path} → {remote_root}（{len(files)} 个文件，共 {total_bytes} 字节）")
            uploaded = 0
            uploaded_bytes = 0
            # 整体进度按字节算：progress_state 记着「当前文件之前已完成多少字节、当前文件多大、显示用标签」，
            # 由 bundle_progress 把单文件的 0~100 换算成整包的百分比
            progress_state = {"before": 0, "size": 0, "label": ""}

            def bundle_progress(percent: int, message: str) -> tuple[int, str]:
                done_bytes = progress_state["before"] + int(progress_state["size"] * percent / 100)
                # 最后一个文件也要核对了字节数才算完，这里最多报到 99
                overall = min(99, int(done_bytes * 100 / max(total_bytes, 1)))
                return overall, f"{progress_state['label']}：{message}"

            self.report_progress(0, f"共 {len(files)} 个文件、{total_bytes} 字节，开始上传")
            tmp_dir = tempfile.TemporaryDirectory(prefix="tfcard-up-")
            try:
                for rel, expected_size in sorted(files):
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        raise ProtocolError(
                            f"TF 卡整包上传超时（已完成 {uploaded}/{len(files)} 个文件，超过总预算 {budget_ms} ms）"
                        )
                    target = f"{remote_root}/{rel}"
                    tmp_path = Path(tmp_dir.name) / f"{uploaded}.bin"
                    tmp_path.write_bytes(zf.read(rel))
                    progress_state.update(
                        before=uploaded_bytes, size=expected_size, label=f"（{uploaded + 1}/{len(files)}）{rel}"
                    )
                    try:
                        with self._remap_progress(bundle_progress):
                            res = self._upload_file(
                                {
                                    "local_path": str(tmp_path),
                                    "path": target,
                                    "skip_same": False,
                                    "timeout_ms": per_ms,
                                },
                                max(30000, min(per_ms, remaining_ms)),
                            )
                    except ProtocolError as exc:
                        raise ProtocolError(f"TF 卡文件上传失败（{rel} → {target}）：{exc}") from exc
                    finally:
                        tmp_path.unlink(missing_ok=True)
                    size = int(res.get("size") or 0)
                    if size != expected_size:
                        raise ProtocolError(
                            f"TF 卡文件上传字节数不一致（{rel}：上传 {size} 字节，源包 {expected_size} 字节）"
                        )
                    uploaded += 1
                    uploaded_bytes += size
            finally:
                tmp_dir.cleanup()

        log_comm("EVT", f"TF 卡整包覆盖上传完成 {uploaded}/{len(files)} 个文件到 {remote_root}（{uploaded_bytes} 字节）")
        self.report_progress(100, f"已上传 {uploaded}/{len(files)} 个文件（{uploaded_bytes} 字节）")
        return {
            "ok": True,
            "bundle": str(bundle_path),
            "variant": variant,
            "remote_root": remote_root,
            "files": uploaded,
            "bytes": uploaded_bytes,
            "summary": f"TF 卡文件包已覆盖上传到 {remote_root}：{uploaded}/{len(files)} 个文件全部成功，共 {uploaded_bytes} 字节（卡上同名文件已直接替换）",
        }

    # ---- 出货 TF 卡清单同步/校验（P7）：machine_files/<机型>/ 为唯一事实源，逐文件 md5sum 比对 ----
    # 固件实证（docs/A1S_TFCARD_UPGRADE.md + 1.0.9/master 源码 SimpleShell.cpp:435）：ls 对点前缀名
    # 直接跳过（.md5/.lz/.VCal 等永远不可见），而 md5sum/download 按精确路径无任何过滤——所以逐文件
    # 校验统一走 md5sum（点前缀文件同样可校验），ls 只承担「卡已挂载」粗检（tfcard_check）。

    def _tfcard_manifest(self, variant: str, source_dir_raw: str) -> list[tuple[str, Path, int, str]]:
        """扫描出货卡源目录生成清单：[(相对路径, 本地路径, 字节数, md5)]。"""
        import hashlib

        if source_dir_raw:
            root = Path(source_dir_raw)
        else:
            # machine_files/<机型>/ 下取机型子目录；现场覆盖目录（data/machine_files）优先
            root = None
            for base in (Path(data_dir()) / "machine_files", _bundled_machine_files_dir()):
                candidate = base / variant
                if candidate.is_dir():
                    root = candidate
                    break
            if root is None:
                raise ProtocolError(
                    f"找不到出货 TF 卡源目录 machine_files/{variant}（数据目录与程序内置都没有）；"
                    "把文件放到该目录后重试"
                )
        if not root.is_dir():
            raise ProtocolError(f"出货 TF 卡源目录不存在：{root}")
        manifest: list[tuple[str, Path, int, str]] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            data = path.read_bytes()
            manifest.append((rel, path, len(data), hashlib.md5(data).hexdigest()))
        if not manifest:
            raise ProtocolError(f"出货 TF 卡源目录为空：{root}")
        return manifest

    def _tfcard_sync(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """出货 TF 卡清单同步：扫描 machine_files/<机型>/，逐文件与卡上 md5sum 比对，差异才上传。

        只增改不删（卡上多余的文件原样保留并计入报告的 extra 提示），重复执行幂等——
        同一套流程既用于空卡初始化也用于复测。逐文件校验走 md5sum（点前缀文件同样可校验）；
        进度按文件数上报。卡未挂载时直接给出 tfcard_check 的明确原因。
        """
        import time as _time

        variant = str(params.get("variant") or "A1SATC").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", variant):
            raise ProtocolError(f"TF 卡变体名称非法：{variant!r}")
        remote_root = str(params.get("remote_root") or "/sd").strip().rstrip("/")
        if not remote_root.startswith("/") or remote_root == "/" or ".." in remote_root.split("/"):
            raise ProtocolError(f"TF 卡目标根目录非法：{remote_root!r}")
        self._path_arg(remote_root)
        source_dir = str(params.get("source_dir") or "").strip()
        manifest = self._tfcard_manifest(variant, source_dir)
        total_bytes = sum(size for _, _, size, _ in manifest)

        probe = self._tfcard_check({"path": remote_root, "label": "TF 卡清单同步前检测", "timeout_ms": 8000})
        if not probe.get("ok"):
            raise ProtocolError(f"TF 卡清单同步中止：{probe.get('reason')}")

        per_ms = int(params.get("per_file_timeout_ms") or 180000)
        budget_ms = int(params.get("timeout_ms") or max(timeout_ms, 1500000))
        deadline = _time.monotonic() + budget_ms / 1000.0
        dirs_ready: set[str] = set()
        results: list[dict[str, Any]] = []
        uploaded = skipped = failed = 0
        uploaded_bytes = 0
        log_comm("EVT", f"开始 TF 卡清单同步 machine_files/{variant} → {remote_root}（{len(manifest)} 个文件）")
        self.report_progress(0, f"共 {len(manifest)} 个文件，开始逐文件比对")

        for index, (rel, local_path, size, md5) in enumerate(manifest):
            remaining_ms = int((deadline - _time.monotonic()) * 1000)
            if remaining_ms <= 0:
                results.append({"path": rel, "action": "failed", "detail": f"超总预算 {budget_ms} ms，剩余文件未处理"})
                failed += 1
                break
            target = f"{remote_root}/{rel}"
            label = f"（{index + 1}/{len(manifest)}）{rel}"
            self.report_progress(int(index * 100 / len(manifest)), f"{label}：比对中")
            action = "uploaded"
            detail = ""
            try:
                remote_md5, _text = self._remote_md5_hex(target, min(per_ms, max(5000, remaining_ms)))
                if remote_md5 == md5:
                    action = "skipped"
                    detail = "md5 一致"
                else:
                    detail = "md5 不一致" if remote_md5 else "卡上不存在"
            except ProtocolError as exc:
                # md5sum 读不出来（文件不存在/目录还没建）视为需要上传；其他错误记失败。
                # 文案两代固件/仿真器不同：file not found（仿真）· open file failed[P0]（真机）
                text = str(exc)
                lower = text.lower()
                if "not exist" not in lower and "no such" not in lower and "file not found" not in lower and "open file failed" not in lower:
                    results.append({"path": rel, "action": "failed", "detail": f"md5sum 失败：{text}"})
                    failed += 1
                    continue
                remote_md5 = None
                detail = "卡上不存在"
            if action == "skipped":
                results.append({"path": rel, "action": "skipped", "detail": "md5 一致，跳过"})
                skipped += 1
                continue
            # 需要上传：父目录按深度补建（同一轮只建一次）
            parts = rel.split("/")[:-1]
            for idx in range(1, len(parts) + 1):
                d = "/".join(parts[:idx])
                if d not in dirs_ready:
                    try:
                        self.request(
                            f"mkdir {self._path_arg(f'{remote_root}/{d}')}",
                            timeout_ms=min(8000, max(1000, int((deadline - _time.monotonic()) * 1000))),
                        )
                    except ProtocolError as exc:
                        if str(exc).startswith(self.TIMEOUT_MESSAGE):
                            raise ProtocolError(f"TF 卡清单同步建目录失败（{d}）：{exc}") from exc
                    dirs_ready.add(d)
            progress_state = {"size": size, "label": label}

            def file_progress(percent: int, message: str) -> tuple[int, str]:
                overall = int((index + percent / 100) * 100 / len(manifest))
                return min(99, overall), f"{label}：{message}"

            try:
                with self._remap_progress(file_progress):
                    res = self._upload_file(
                        {
                            "local_path": str(local_path),
                            "path": target,
                            "skip_same": False,
                            "timeout_ms": per_ms,
                        },
                        max(30000, min(per_ms, int((deadline - _time.monotonic()) * 1000))),
                    )
            except ProtocolError as exc:
                results.append({"path": rel, "action": "failed", "detail": f"上传失败：{exc}"})
                failed += 1
                continue
            got_size = int(res.get("size") or 0)
            verify_md5, _ = self._remote_md5_hex(target, min(per_ms, max(5000, int((deadline - _time.monotonic()) * 1000))))
            if got_size != size or (verify_md5 and verify_md5 != md5):
                results.append({"path": rel, "action": "failed", "detail": "上传后复核不一致"})
                failed += 1
                continue
            uploaded += 1
            uploaded_bytes += size
            results.append({"path": rel, "action": "uploaded", "detail": f"{detail}，已上传并复核"})

        ok = failed == 0
        summary = (
            f"TF 卡清单同步完成：共 {len(manifest)} 个文件，新传/覆盖 {uploaded}，一致跳过 {skipped}"
            + (f"，失败 {failed}" if failed else "")
            + f"（源 machine_files/{variant}，共 {total_bytes} 字节）"
        )
        log_comm("EVT", f"TF 卡清单同步收尾 {summary}")
        self.report_progress(100, summary)
        return {
            "ok": ok,
            "variant": variant,
            "remote_root": remote_root,
            "total": len(manifest),
            "uploaded": uploaded,
            "skipped": skipped,
            "failed": failed,
            "bytes": uploaded_bytes,
            "results": results,
            "summary": summary,
        }

    def _tfcard_verify(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """出货 TF 卡全量校验：对清单内每个文件做 md5sum 读回比对（兜底留证，不做任何写入）。"""
        variant = str(params.get("variant") or "A1SATC").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", variant):
            raise ProtocolError(f"TF 卡变体名称非法：{variant!r}")
        remote_root = str(params.get("remote_root") or "/sd").strip().rstrip("/")
        if not remote_root.startswith("/") or remote_root == "/" or ".." in remote_root.split("/"):
            raise ProtocolError(f"TF 卡目标根目录非法：{remote_root!r}")
        self._path_arg(remote_root)
        source_dir = str(params.get("source_dir") or "").strip()
        manifest = self._tfcard_manifest(variant, source_dir)
        per_ms = int(params.get("per_file_timeout_ms") or 60000)
        rows: list[dict[str, Any]] = []
        mismatch: list[str] = []
        for index, (rel, _local_path, size, md5) in enumerate(manifest):
            self.report_progress(int(index * 100 / len(manifest)), f"校验（{index + 1}/{len(manifest)}）{rel}")
            target = f"{remote_root}/{rel}"
            try:
                remote_md5, _text = self._remote_md5_hex(target, per_ms)
            except ProtocolError as exc:
                rows.append({"path": rel, "ok": False, "detail": f"读取失败：{exc}"})
                mismatch.append(rel)
                continue
            if remote_md5 == md5:
                rows.append({"path": rel, "ok": True, "detail": "md5 一致"})
            else:
                rows.append({"path": rel, "ok": False, "detail": f"md5 不一致（卡上 {remote_md5 or "—"}）"})
                mismatch.append(rel)
        ok = not mismatch
        summary = (
            f"TF 卡校验完成：{len(manifest) - len(mismatch)}/{len(manifest)} 个文件一致"
            if ok
            else f"TF 卡校验不一致：{len(mismatch)} 个文件异常（{'、'.join(mismatch[:5])}{'…' if len(mismatch) > 5 else ''}）"
        )
        self.report_progress(100, summary)
        return {
            "ok": ok,
            "variant": variant,
            "remote_root": remote_root,
            "total": len(manifest),
            "mismatch": mismatch,
            "rows": rows,
            "summary": summary,
        }

    def _upload_file(self, params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        """上传文件到设备（固件 Player.cpp 的 upload 流程，数据帧序号从 1 开始）。

        ``upload <path>``（设备此时不应答）→ 上位机 0xB1（文件 MD5，32 字节）→ 设备 0xB2 索取摘要 →
        上位机 0xB2（总帧数 4B + 帧长 2B）→ 设备逐帧发 0xB3 请求序号（从 1 开始）→ 上位机逐帧回
        0xB3（序号 4B + 数据）→ 收齐后设备 0xB4 ok。设备中途重发 0xB1/0xB2/0xB3 表示没收到对应内容，
        上位机照发即可；机器 busy 或建不了文件时设备回 0xB5 取消帧。
        """
        local_raw = self._required(params, "local_path")
        machine_file = _resolve_machine_files_path(local_raw)
        local_path = machine_file if machine_file is not None else Path(local_raw)
        if not local_path.is_file():
            subdirs = [str(params["fallback_subdir"])] if params.get("fallback_subdir") else []
            subdirs += ["nc", str(Path("firmware") / "packages")]
            for sub in subdirs:
                candidate = Path(data_dir()) / str(sub).replace("\\", "/") / _local_basename(local_raw)
                if candidate.is_file():
                    local_path = candidate
                    break
        if not local_path.is_file():
            bundled = _bundled_nc_dir() / _local_basename(local_raw)
            if bundled.is_file():
                local_path = bundled
        remote_path = self._required(params, "path")
        try:
            data = local_path.read_bytes()
        except OSError as exc:
            raise ProtocolError(f"本地文件读取失败：{exc}") from exc
        configured_fs = int(self.config.get("file_frame_size", 0) or 0)
        max_chunk = FrameParser.MAX_FRAME_LENGTH - 7
        frame_size = configured_fs if configured_fs > 0 else 8192
        if frame_size > max_chunk:
            raise ProtocolError(f"file_frame_size 不能超过 {max_chunk} 字节（当前 {frame_size}）")
        max_bytes = self._max_transfer_bytes(params)
        if len(data) > max_bytes:
            raise ProtocolError(f"本地文件 {len(data)} 字节超过最大允许上传字节数 {max_bytes}")
        total_frames = (len(data) + frame_size - 1) // frame_size
        md5 = hashlib.md5(data).hexdigest()
        esc_remote = self._path_arg(remote_path)
        if params.get("skip_same", False):
            try:
                remote_md5, _ = self._remote_md5_hex(remote_path, timeout_ms)
            except ProtocolError as exc:
                remote_md5 = None
                log_comm("EVT", f"远端 MD5 预查询未命中（文件可能不存在，继续上传）：{exc}")
            if remote_md5 and remote_md5 == md5.lower():
                log_comm("EVT", f"设备文件 {remote_path} MD5 与本地一致（{md5[:12]}…），跳过重复上传")
                return {
                    "path": remote_path,
                    "local_path": str(local_path),
                    "size": len(data),
                    "frames": 0,
                    "frame_size": frame_size,
                    "md5": md5,
                    "device_md5": remote_md5,
                    "md5_ok": True,
                    "skipped": True,
                }
        notes: list[str] = []
        log_comm("EVT", f"开始上传 {local_path} → 设备 {remote_path}（{len(data)} 字节，{total_frames} 帧 × {frame_size}）")
        self._transfer_closed = False
        md5_frame = pack_frame(PTYPE_FILE_MD5, md5.encode(), self._variant)
        stage = "发送 upload 与首份 MD5（0xB1）后，等待设备回 0xB2 文件摘要请求或 0xB1 索要 MD5"
        self._transfer_in_progress = True
        try:
            self._drain_stale_frames()
            for start_mode in ("0xb0", "0xa2"):
                deadline = time.monotonic() + min(timeout_ms, 8000) / 1000
                stage = "发送 0xB0 upload 启动帧与 MD5（0xB1）后，等待设备回 0xB2 文件摘要请求"
                if start_mode == "0xb0":
                    # A1S v0.0.13 / ESP32 接管文件传输：0xB0 帧 + ASCII 负载 "upload <远端路径>" 才进入上传态，
                    # 发 0xA2 文本 upload 会被路由静默忽略（与 Makera Studio 实测一致）
                    self._tx(
                        pack_frame(PTYPE_FILE_START, f"upload {esc_remote}".encode(), self._variant),
                        f"启动帧 upload {remote_path}（0xB0）",
                    )
                else:
                    self._tx(
                        pack_frame(PTYPE_CTRL_MULTI, f"upload {esc_remote}".encode(), self._variant),
                        f"指令 upload {remote_path}（兼容旧固件 0xA2）",
                    )
                self._sleep(self.TRANSFER_START_DELAY_S)
                self._io.write(md5_frame)
                try:
                    while True:
                        frame = self._expect_frame({PTYPE_FILE_VIEW, PTYPE_FILE_MD5}, deadline, notes)
                        if frame.type == PTYPE_FILE_VIEW:
                            break  # 设备：request File view
                        stage = "设备索要文件 MD5 已重发（0xB1），等待设备回 0xB2 文件摘要请求"
                        log_comm("EVT", "设备回 0xB1 请求重发文件 MD5，立即重发")
                        self._io.write(md5_frame)
                    break
                except ProtocolError as exc:
                    if start_mode == "0xb0" and str(exc).startswith(self.TIMEOUT_MESSAGE):
                        log_comm("EVT", "0xB0 启动帧未获应答，回退尝试 0xA2 文本 upload 指令")
                        continue
                    raise
            view = total_frames.to_bytes(4, "big") + frame_size.to_bytes(2, "big")
            self._tx(pack_frame(PTYPE_FILE_VIEW, view, self._variant), f"发送文件摘要（{total_frames} 帧 × {frame_size} 字节）")
            retries = 0
            sent = 0
            report = self._transfer_progress(f"上传 {remote_path}")
            report(0, total_frames)
            while True:
                deadline = time.monotonic() + timeout_ms / 1000
                stage = f"等待设备数据帧请求（已发送 {sent}/{total_frames} 帧）或 0xB4 结束确认"
                frame = self._expect_frame(
                    {PTYPE_FILE_DATA, PTYPE_FILE_END, PTYPE_FILE_MD5, PTYPE_FILE_VIEW, PTYPE_FILE_RETRY},
                    deadline, notes,
                )
                if frame.type == PTYPE_FILE_END:
                    break
                if frame.type == PTYPE_FILE_MD5:  # 设备（重新）索要 MD5
                    self._io.write(md5_frame)
                    continue
                if frame.type == PTYPE_FILE_VIEW:  # 设备（重新）索要文件摘要
                    self._tx(pack_frame(PTYPE_FILE_VIEW, view, self._variant), "重发文件摘要")
                    continue
                if frame.type == PTYPE_FILE_RETRY:  # 设备长时间没收到数据：把上一帧再发一次
                    if not sent:
                        continue
                    seq = sent
                else:
                    seq = int.from_bytes(frame.payload[0:4], "big") if len(frame.payload) >= 4 else 0
                # 空文件时设备仍会请求第 1 帧，回一个空数据帧即可
                if not 1 <= seq <= max(total_frames, 1):
                    raise ProtocolError(f"设备请求了超出范围的帧序号：{seq}")
                if seq <= sent:
                    retries += 1
                    log_comm("ERR", f"设备没有收到第 {seq} 帧，重发（第 {retries} 次）")
                    if retries > self.TRANSFER_MAX_RETRIES:
                        raise ProtocolError("文件上传重传次数过多")
                self._io.write(
                    pack_frame(PTYPE_FILE_DATA, seq.to_bytes(4, "big") + data[(seq - 1) * frame_size : seq * frame_size], self._variant)
                )
                sent = max(sent, seq)
                report(sent, total_frames)
        except BaseException as exc:
            self._cancel_transfer()
            if isinstance(exc, ProtocolError) and str(exc).startswith(self.TIMEOUT_MESSAGE):
                detail = f"{self.TIMEOUT_MESSAGE}（上传 {remote_path}：{stage}，单阶段超时上限 {timeout_ms} ms）"
                if notes:
                    detail += f"；期间设备返回：{' / '.join(notes[-5:])}"
                detail += "；请确认设备 SD 卡目录可写、没有其它客户端正在传输文件（传输槽残留占用时可先取消传输或重启机器）"
                log_comm("ERR", detail)
                raise ProtocolError(detail) from None
            raise
        finally:
            self._transfer_in_progress = False
        self._transfer_closed = False
        self.report_progress(100, f"上传 {remote_path}：设备已确认收齐 {sent}/{total_frames} 帧，正在写入 SD 卡")
        # 0xB4 只说明数据帧收齐：固件这之后才 fclose 落盘、再推一行 Info: upload success（0x90），
        # 等到这一行再返回——紧接着的 ls / play 才看得到文件（见 _await_upload_finalized）
        finalized = self._await_upload_finalized(remote_path, len(data))
        self._drain_stale_frames()
        device_md5: str | None = None
        md5_ok: bool | None = None
        if params.get("verify_md5", False):
            device_md5, raw_md5 = self._remote_md5_hex(remote_path, timeout_ms)
            md5_ok = bool(device_md5 and device_md5 == md5.lower())
            if not md5_ok:
                raise ProtocolError(
                    f"上传后 MD5 复核不一致：本地 {md5}，设备 md5sum 返回 {device_md5 or raw_md5}"
                )
        log_comm(
            "EVT",
            f"上传完成 {remote_path}（{len(data)} 字节，{total_frames} 帧，重发 {retries} 次，"
            f"{'设备已回 upload success' if finalized else '未等到 upload success 行'}）",
        )
        return {
            "path": remote_path,
            "local_path": str(local_path),
            "size": len(data),
            "frames": total_frames,
            "frame_size": frame_size,
            "md5": md5,
            "device_md5": device_md5,
            "md5_ok": md5_ok,
            "skipped": False,
            "finalized": finalized,
        }

    def _await_upload_finalized(self, remote_path: str, size: int) -> bool:
        """收到 0xB4 后等设备推「Info: upload success」，返回是否等到。

        固件 upload_success 是先回 0xB4、再 fclose 落盘（刷 FAT 与目录项，大文件要几百毫秒）、最后才打印
        这一行（Player.cpp）。0xB4 时紧接着 ls，目录里还没有这个文件——手动页文件管理上传后校验
        误报「目录里未找到该文件」就是这么来的。预算按文件大小放宽；没等到不判失败（按收齐处理，
        个别固件不回这行），期间的 0xB5 取消 / 错误 / 告警帧照常抛错（.lz 解压失败走这条）。
        """
        budget = min(self.TRANSFER_FINALIZE_MAX_S,
                     self.TRANSFER_FINALIZE_BASE_S + size / (1024 * 1024) * self.TRANSFER_FINALIZE_PER_MB_S)
        started = time.monotonic()
        deadline = started + budget
        while True:
            try:
                frame = self._wait_frame(deadline, quiet=True)
            except ProtocolError as exc:
                if not str(exc).startswith(self.TIMEOUT_MESSAGE):
                    raise  # 连接读失败等真错误照常抛出，只有「没等到」才按收齐处理
                log_comm("EVT", f"上传 {remote_path}：{budget:.1f} 秒内未收到设备的 upload success 行，按 0xB4 收齐处理")
                return False
            if frame.type in {PTYPE_STATUS_RES, PTYPE_DIAG_RES}:
                continue  # 轮询应答与收尾无关
            if frame.type == PTYPE_NORMAL_INFO:
                if self.UPLOAD_SUCCESS_RE.search(frame.text):
                    log_comm("EVT", f"设备已写完 {remote_path}（{frame.text.strip()}，0xB4 后 {(time.monotonic() - started) * 1000:.0f} ms）")
                    return True
                log_comm("EVT", f"上传收尾期间收到说明行：{frame.text.strip()[:80]}")
                continue
            if frame.type in {PTYPE_FILE_CAN, PTYPE_LOAD_ERROR, PTYPE_ALARM_INFO}:
                self._raise_transfer_error(frame)
            log_comm("EVT", f"上传收尾期间丢弃滞留帧 0x{frame.type:02X} {self._FRAME_NAMES.get(frame.type, '未知')}")

    @staticmethod
    def _discover(params: dict[str, Any]) -> list[dict[str, Any]]:
        """监听 UDP 3333 广播发现局域网设备（规约 3.6 节），返回去重后的设备列表。"""
        return discover_carvera_devices(
            int(params.get("timeout_ms", 3000)), int(params.get("udp_port", 3333)),
        )

    def _wifi_ap_info(self, params: dict[str, Any], timeout: int) -> dict[str, Any]:
        """在设备 wlan -e 扫描结果里找指定热点，返回其信息（含信号强度 rssi）。

        找不到不抛错（found=False），把扫到的热点名放进 message，断言失败时员工能直接看出是
        「没扫到」还是「信号弱」。注意这是**设备眼里**的 WiFi 列表：真机（A1S v0.0.13，2026-12-22
        实测）扫不到设备自己的热点——固件只输出 esp_wifi_scan_get_ap_records 的结果，ESP32 的 STA
        收不到自己 SoftAP 的 beacon。要断言机器自身热点的信号强度得从电脑侧扫。
        """
        ssid = self._required(params, "ssid")
        result = self.request("wlan -e", timeout_ms=max(timeout, 10000))
        lines = result if isinstance(result, list) else []
        # 扫描结果可能在一条报文内以 \n 分隔多个热点（收集模式已按行拆开）
        entries = [seg for line in lines for seg in str(line).split("\n") if seg.strip()]
        # 固件在列表最前面先回一行扫描状态（「正在扫描WiFi网…」，按 SSID 长度截断）：
        # 不是「SSID,是否加密,信号强度,是否已连接」格式的行不算热点
        parsed = [
            item for item in (parse_wifi_entry(line) for line in entries)
            if isinstance(item.get("rssi"), int)
        ]
        entry = next((item for item in parsed if str(item.get("ssid", "")).strip() == ssid), None)
        if entry is None:
            if parsed:
                scanned = "、".join(str(item.get("ssid") or "") for item in parsed[:10])
                note = f"（共扫到 {len(parsed)} 个：{scanned}）"
            else:
                # 一个热点行都没有（如没装 WiFi 模块时固件只回 No wlan detected）：把固件原话带出来
                note = f"（设备只回了：{'；'.join(entries)[:200] or '空'}）"
            return {
                "ssid": ssid, "found": False, "rssi": None, "auth": None, "connected": False,
                "scan_count": len(parsed),
                "message": f"扫描结果里没有热点「{ssid}」{note}",
            }
        return {
            **entry, "found": True, "scan_count": len(parsed),
            "message": f"找到热点「{ssid}」，信号强度 {entry.get('rssi')} dBm（共扫到 {len(parsed)} 个热点）",
        }

    def _signal_check(self, params: dict[str, Any]) -> dict[str, Any]:
        """一次人工动作的信号质量判定：同一窗口内自动抓「基线 → 稳定触发 → 复位」，无需中途弹窗。

        拦截坏件/接线问题：基线抖动、不触发、触发保持不住（抖动/触点差）、触发过程反复掉回超限、
        触发后不复位（粘连/卡死）、全程跳变次数超标；check_halt=True（急停）还核对机器进 Alarm 且
        halt_reason=13，复位后自动 $X 解锁回 Idle，防止把主按钮/上盖开关误当急停（或反之）假通过。
        返回 ok=False 不抛异常（通讯断开/参数错误才抛 ProtocolError），由流程断言 ok 并打印 reason。
        """
        path = str(params.get("path") or "").strip()
        if not path or path.lower() == "null":
            raise ProtocolError("signal_check 需要 path 参数（diagnose 信号路径，如 probe.probe / limits.cover）")
        label = str(params.get("label") or path).strip()
        timeout_ms = max(2000, min(int(params.get("timeout_ms", 30000) or 30000), 120000))
        poll_s = max(20, min(int(params.get("poll_ms", 50) or 50), 500)) / 1000.0
        hold_ms = max(0, min(int(params.get("hold_ms", 200) or 0), 5000))
        release_hold_ms = max(50, min(int(params.get("release_hold_ms", min(hold_ms, 200)) or 100), 2000))
        baseline_ms = max(200, min(int(params.get("baseline_ms", 600) or 600), 3000))
        max_transitions = max(4, min(int(params.get("max_transitions", 30) or 30), 500))
        max_trigger_drops = max(1, min(int(params.get("max_trigger_drops", 6) or 6), 50))
        check_halt = bool(params.get("check_halt", False))
        expect_halt_reason = int(params.get("expect_halt_reason", 13))

        def num_opt(key: str) -> Any:
            v = params.get(key)
            if v is None or v == "" or (isinstance(v, str) and v.strip().lower() == "null"):
                return None
            fv = float(v)
            return int(fv) if fv.is_integer() else fv

        base_param = num_opt("baseline")
        active_param = num_opt("active_value")

        def norm_val(v: Any) -> Any:
            if isinstance(v, bool):
                return int(v)
            return v

        def read_one() -> Any:
            diag = self._request("diagnose", timeout_ms=1500, drain=False)
            cur: Any = diag
            for part in path.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    raise ProtocolError(f"diagnose 结果中不存在信号路径「{path}」（返回顶层键：{list(diag)[:12]}）")
            return norm_val(cur)

        with self._io_guard():
            self.connect()
            sim = (
                getattr(getattr(self, "_io", None), "device", None)
                if str(self.config.get("transport", "simulator")) == "simulator" else None
            )

            stats = {"n": 0, "trans": 0, "prev": None, "last": None}
            t_start = time.monotonic()
            deadline = t_start + timeout_ms / 1000.0

            def tick() -> Any:
                v = read_one()
                stats["n"] += 1
                if stats["prev"] is not None and v != stats["prev"]:
                    stats["trans"] += 1
                stats["prev"] = v
                stats["last"] = v
                return v

            def nap() -> None:
                rem = deadline - time.monotonic()
                if rem > 0:
                    self._sleep(min(poll_s, rem))

            def out(ok: bool, stage: str, reason: str, **extra: Any) -> dict[str, Any]:
                elapsed_ms = int((time.monotonic() - t_start) * 1000)
                if ok:
                    summary = (
                        f"{label}信号正常：{extra.get('baseline')}→{extra.get('active_value')}→"
                        f"{extra.get('baseline')}（触发保持 {extra.get('hold_ms')} ms，"
                        f"切换 {stats['trans']} 次，用时 {elapsed_ms} ms）"
                    )
                else:
                    summary = f"{label}信号异常（{stage}）：{reason}"
                return {
                    "ok": bool(ok), "path": path, "stage": stage, "reason": reason, "summary": summary,
                    "triggered": bool(extra.get("triggered", False)),
                    "released": bool(extra.get("released", False)),
                    "baseline": extra.get("baseline"), "active_value": extra.get("active_value"),
                    "final": stats["last"], "hold_ms": extra.get("hold_ms"),
                    "trigger_wait_ms": extra.get("trigger_wait_ms"),
                    "transitions": stats["trans"], "trigger_drops": extra.get("trigger_drops", 0),
                    "samples": stats["n"], "elapsed_ms": elapsed_ms,
                }

            if base_param is not None:
                base = base_param
                b_end = min(deadline, time.monotonic() + min(8000.0, timeout_ms / 3) / 1000.0)
                rel_since: float | None = None
                rel_hits = 0
                b_ok = False
                while time.monotonic() < b_end:
                    v = tick()
                    now = time.monotonic()
                    if v == base:
                        if rel_since is None:
                            rel_since = now
                        rel_hits += 1
                        if (now - rel_since) * 1000 >= release_hold_ms and rel_hits >= 2:
                            b_ok = True
                            break
                    else:
                        rel_since = None
                        rel_hits = 0
                    nap()
                if not b_ok:
                    return out(False, "baseline", f"起始信号未稳定在基线 {base}（当前值 {stats['last']}），请先恢复初始状态", baseline=base)
            else:
                b_end = min(deadline, time.monotonic() + baseline_ms / 1000.0)
                vals: list[Any] = []
                while time.monotonic() < b_end:
                    vals.append(tick())
                    nap()
                if len(vals) < 3:
                    vals.append(tick())
                base = max(set(vals), key=lambda item: vals.count(item))
                share = vals.count(base) / len(vals)
                if share < 0.8:
                    return out(
                        False, "baseline",
                        f"初始信号不稳定（基线期 {len(vals)} 次采样切换 {stats['trans']} 次，主值占比仅 {int(share*100)}%），传感器可能抖动或接触不良",
                        baseline=base,
                    )

            if sim is not None and params.get("sim_auto", True) is not False:
                a_guess = active_param if active_param is not None else (
                    (1 - base) if base in (0, 1) else (0 if base else 1)
                )
                sim.schedule_signal(
                    path, base, a_guess, start_delay_s=0.12,
                    hold_s=max(0.45, hold_ms * 2.5 / 1000.0),
                )

            active_desc = active_param if active_param is not None else f"非基线值（≠{base}）"
            cand_since: float | None = None
            cand_hits = 0
            trigger_drops = 0
            act_seen: Any = active_param if active_param is not None else base
            trig_cand_since: float | None = None
            trigger_t0 = time.monotonic()
            triggered = False
            while time.monotonic() < deadline:
                v = tick()
                now = time.monotonic()
                is_act = (v == active_param) if active_param is not None else (v != base)
                if is_act:
                    if cand_since is None:
                        cand_since = now
                        act_seen = v
                    cand_hits += 1
                    if (now - cand_since) * 1000 >= hold_ms and cand_hits >= 2:
                        triggered = True
                        trig_cand_since = cand_since
                        break
                else:
                    if cand_since is not None:
                        trigger_drops += 1
                    cand_since = None
                    cand_hits = 0
                if stats["trans"] > max_transitions:
                    return out(False, "trigger", f"信号切换次数超标（{stats['trans']} 次 > {max_transitions}），传感器抖动或接触不良", baseline=base)
                if trigger_drops > max_trigger_drops:
                    return out(
                        False, "trigger",
                        f"触发过程中信号反复掉回（{trigger_drops} 次仍无法稳定保持 {hold_ms} ms），触点抖动/接触不良",
                        baseline=base, trigger_drops=trigger_drops,
                    )
                nap()

            trigger_wait_ms = int((time.monotonic() - trigger_t0) * 1000)
            if not triggered:
                return out(
                    False, "trigger",
                    f"{int(timeout_ms / 1000)} 秒内未检测到稳定触发（末次值 {stats['last']}，基线 {base}，期望动作目标 {active_desc}）——传感器未动作、断线或信号卡死",
                    baseline=base, trigger_drops=trigger_drops, trigger_wait_ms=trigger_wait_ms,
                )

            if check_halt:
                st_h = self._request(CMD_STATUS, timeout_ms=1500, drain=False)
                hr = st_h.get("halt_reason") if isinstance(st_h, dict) else None
                if st_h.get("state") != "Alarm" or hr != expect_halt_reason:
                    return out(
                        False, "halt",
                        f"信号触发但机器停机状态不符（state={st_h.get('state')}，H={hr}，期望 Alarm 且 H={expect_halt_reason}），检查急停接线或按钮是否接错",
                        baseline=base, active_value=act_seen, triggered=True, trigger_drops=trigger_drops,
                    )

            rel_since = None
            rel_hits = 0
            rel_start_at: float | None = None
            released = False
            while time.monotonic() < deadline:
                v = tick()
                now = time.monotonic()
                if v == base:
                    if rel_since is None:
                        rel_since = now
                        rel_start_at = now
                    rel_hits += 1
                    if (now - rel_since) * 1000 >= release_hold_ms and rel_hits >= 2:
                        released = True
                        break
                else:
                    rel_since = None
                    rel_hits = 0
                if stats["trans"] > max_transitions:
                    return out(False, "release", f"复位过程中信号跳变次数超标（{stats['trans']} 次），触点抖动严重", baseline=base, active_value=act_seen, triggered=True)
                nap()

            hold_actual_ms = int((rel_start_at - trig_cand_since) * 1000) if (rel_start_at and trig_cand_since) else hold_ms
            if not released:
                return out(
                    False, "release",
                    f"已触发但未在窗口内复位到基线 {base}（当前值 {stats['last']}）——触点粘连、机械卡滞或未完全松开/恢复",
                    baseline=base, active_value=act_seen, triggered=True, hold_ms=hold_actual_ms, trigger_drops=trigger_drops,
                )

            if check_halt:
                self._unlock(5000)
                u_end = time.monotonic() + 8.0
                idle_st: dict[str, Any] = {}
                while time.monotonic() < u_end:
                    st_u = self._request(CMD_STATUS, timeout_ms=1500, drain=False)
                    idle_st = st_u if isinstance(st_u, dict) else {}
                    if idle_st.get("state") == "Idle":
                        break
                    self._sleep(0.2)
                else:
                    return out(
                        False, "unlock",
                        f"复位并自动 $X 解锁后机器未回 Idle（state={idle_st.get('state')}，H={idle_st.get('halt_reason')}）",
                        baseline=base, active_value=act_seen, triggered=True, released=True, hold_ms=hold_actual_ms,
                    )

            return out(
                True, "done", "", baseline=base, active_value=act_seen, triggered=True, released=True,
                hold_ms=hold_actual_ms, trigger_drops=trigger_drops, trigger_wait_ms=trigger_wait_ms,
            )

    def _firmware_upgrade(self, params: dict[str, Any]) -> dict[str, Any]:
        """固件版本在线升级：版本一致直接返回；不一致则上传聚合包到 /sd/firmware.bin、发 upgrade 并跨重启轮询复核版本。

        固件来源优先级：firmware（固件仓登记引用：名称 / 名称@版本 / fw_ ID，走 find_firmware 校验 SHA-256 后取 blob）
        > package_path（本地聚合包路径；推荐 ``machine_files/firmware-v*.bin`` 从程序内置机器文件目录解析，也支持运行数据目录 firmware/packages 回退）。
        固件仓未登记 fw_ref 但 package_path 能解析到包内聚合包时，自动回退用 package_path 升级。

        依据 A1S v0.0.13 / v0.0.14 ESP32 二进制（app_upgrade / cmd_router）：
        - upload /sd/firmware.bin 完成后仅对 v3(头长40) 包自动触发；v2 包（头长 32、magic ee73514d）
          上传后需显式发控制台命令 `upgrade`（与 `reset` 同分支调 0x42022a3c 唤醒 app_upgrade 任务）。
        - 状态从 `?` 状态帧尾部 `|OTA:state,progress>` 读取：0 空闲 / 1 刷 ESP32 / 2 刷 LPC / 3 失败 / 4 成功。
        - set_success(0x42022840) 写 state=4/progress=100 后约 3 秒定时器自动重启 ESP32，重启后 app_main 续跑
          phase=2 用 /sd/lpc1768.bin 刷 LPC；升级期间 USB 断线/超时不算失败，持续重连到版本读回一致为止。
        """
        from .flasher import FlashError, find_firmware

        fw_ref = str(params.get("firmware") or "").strip()
        timeout_ms = max(120000, int(params.get("timeout_ms", 600000) or 600000))
        remote_path = str(params.get("remote_path") or "/sd/firmware.bin").strip()

        sim = (
            getattr(getattr(self, "_io", None), "device", None)
            if str(self.config.get("transport", "simulator")) == "simulator" else None
        )
        if sim is not None:
            target_version = str(params.get("target_version") or "0.0.13.0.0.9").strip()
            before_version = str(self._execute("version", {"timeout_ms": 10000}))
            upgraded = before_version != target_version
            if params.get("simulate_fail"):
                return {
                    "ok": False, "before_version": before_version, "after_version": before_version,
                    "upgraded": False, "simulated": True, "reason": "仿真模拟升级失败",
                    "summary": f"固件升级失败（仿真）：版本仍为 {before_version}",
                }
            sim.version = target_version
            return {
                "ok": True, "before_version": before_version, "after_version": sim.version,
                "upgraded": upgraded, "simulated": True, "reason": "",
                "summary": (
                    f"固件版本已是目标 {target_version}，无需升级" if not upgraded
                    else f"固件已在线升级：{before_version} → {sim.version}（仿真模拟）"
                ),
            }

        before_version = str(self._execute("version", {"timeout_ms": 10000}))
        fw_entry: dict[str, Any] | None = None
        if fw_ref:
            try:
                fw_entry = find_firmware(fw_ref)
            except FlashError as exc:
                pkg_param = str(params.get("package_path") or "").strip()
                fallback_pkg = self._resolve_local_existing_file(pkg_param, Path("firmware") / "packages") if pkg_param else None
                if fallback_pkg is None or not fallback_pkg.is_file():
                    return {
                        "ok": False, "before_version": before_version, "after_version": before_version,
                        "upgraded": False, "simulated": False,
                        "reason": f"固件仓调取失败：{exc}",
                        "summary": f"固件升级失败：固件仓未找到或校验失败（{fw_ref}）：{exc}；内置机器文件目录也未找到可用聚合包 {pkg_param}",
                        "firmware_ref": fw_ref,
                    }
                log_comm("EVT", f"固件仓未登记 {fw_ref}（{exc}），改用包内 machine_files 聚合包：{fallback_pkg}")
        target_version = str(
            params.get("target_version") or (fw_entry.get("version") if fw_entry else "") or "0.0.13.0.0.9"
        ).strip()
        if before_version == target_version:
            return {
                "ok": True, "before_version": before_version, "after_version": before_version,
                "upgraded": False, "simulated": False, "reason": "",
                "summary": f"固件版本已是目标 {target_version}，无需升级",
            }

        pkg_path = str(fw_entry["path"]) if fw_entry is not None else str(params.get("package_path") or "").strip()
        if pkg_path and not Path(pkg_path).is_file():
            pkg_path = str(self._resolve_local_existing_file(pkg_path, Path("firmware") / "packages"))
        if not pkg_path or pkg_path.lower() == "null":
            return {
                "ok": False, "before_version": before_version, "after_version": before_version,
                "upgraded": False, "simulated": False, "reason": "未配置升级包路径 package_path",
                "summary": "固件升级未执行：缺少 package_path",
            }
        pkg_path = str(self._resolve_local_existing_file(pkg_path, Path("firmware") / "packages"))
        try:
            header = Path(pkg_path).read_bytes()[:32]
        except OSError as exc:
            return {
                "ok": False, "before_version": before_version, "after_version": before_version,
                "upgraded": False, "simulated": False, "reason": f"读取本地固件包失败：{exc}",
                "summary": f"固件升级失败：本地固件包读取失败（{pkg_path}）",
            }
        if len(header) < 32 or header[:4] != b"\xee\x73\x51\x4d":
            return {
                "ok": False, "before_version": before_version, "after_version": before_version,
                "upgraded": False, "simulated": False, "reason": "固件包文件头 magic 不是 ee73514d（请使用官方聚合升级包）",
                "summary": f"固件升级失败：{pkg_path} 不是有效的聚合固件包",
            }

        started = time.monotonic()
        deadline = started + timeout_ms / 1000.0
        upload_ms = max(60000, min(int(params.get("upload_timeout_ms", 180000) or 180000), int(timeout_ms * 0.4)))

        def result(ok: bool, reason: str, after: str, summary: str, **extra: Any) -> dict[str, Any]:
            return {
                "ok": ok, "before_version": before_version, "after_version": after,
                "upgraded": after != before_version, "simulated": False, "reason": reason,
                "summary": summary, "elapsed_ms": int((time.monotonic() - started) * 1000),
                "firmware_ref": fw_ref, "package_path": pkg_path, **extra,
            }

        # 页面进度的分段：上传固件包占 0~70%，机器刷 ESP32 占 70~87%，刷 LPC 占 87~97%，重启后复核版本占 97~100%。
        # 同一百分比不重复上报（机器卡在某个进度时每 1.5 秒轮询一次，不必每次都往外报）
        reported = [-1]

        def report(percent: int, message: str) -> None:
            if percent != reported[0]:
                reported[0] = percent
                self.report_progress(percent, message)

        def phase_progress(state: int, prog: int) -> tuple[int, str] | None:
            """机器上报的 OTA 阶段刷写进度 → 页面百分比与说明；不在刷写阶段返回 None。"""
            prog = max(0, min(100, prog))
            if state == 1:
                return 70 + int(prog * 17 / 100), f"机器正在写入主控（ESP32）{prog}%"
            if state == 2:
                return 87 + int(prog * 10 / 100), f"机器正在写入运动控制板（LPC）{prog}%"
            return None

        with self._io_guard():
            report(0, f"正在上传固件包到机器 {remote_path}")
            try:
                with self._remap_progress(lambda percent, message: (int(percent * 0.7), f"上传固件包 {percent}%（{message}）")):
                    self._upload_file({"local_path": pkg_path, "path": remote_path}, upload_ms)
            except ProtocolError as exc:
                return result(False, f"固件包上传失败：{exc}", before_version, f"固件升级失败：上传包到机器失败（{exc}）")
            log_comm("EVT", f"固件包已上传至 {remote_path}，发送 upgrade 命令启动在线升级")
            report(70, "固件包已上传，通知机器开始升级")

            def read_ota() -> tuple[int, int] | None:
                try:
                    st = self._request(CMD_STATUS, timeout_ms=3000, drain=False)
                except ProtocolError:
                    return None
                ota = st.get("ota") if isinstance(st, dict) else None
                if not isinstance(ota, dict):
                    return None
                try:
                    return int(ota.get("state") or 0), int(ota.get("progress") or 0)
                except (TypeError, ValueError):
                    return None

            initial_ota = read_ota()
            saw_active = False
            if initial_ota is not None and initial_ota[0] in (1, 2):
                saw_active = True
            else:
                try:
                    self._request("upgrade", timeout_ms=5000, drain=True)
                except ProtocolError as exc:
                    log_comm("EVT", f"发送 upgrade 触发命令未获常规应答（继续轮询 OTA 状态）：{exc}")

            state3_since: float | None = None
            max_progress = 0
            last_state = 0
            ota_succeeded = False

            while time.monotonic() < deadline:
                ota = read_ota()
                now = time.monotonic()
                if ota is not None:
                    state, prog = ota
                    last_state = state
                    if prog > max_progress:
                        max_progress = prog
                    if state in (1, 2) or (state != 3 and prog > 0 and prog < 100):
                        saw_active = True
                        state3_since = None
                        phase = phase_progress(state, prog)
                        if phase is not None:
                            report(*phase)
                    elif state == 4 or (saw_active and state == 0):
                        ota_succeeded = True
                        break
                    elif state == 3 and saw_active:
                        if state3_since is None:
                            state3_since = now
                        elif now - state3_since > 10.0:
                            return result(
                                False, f"设备报告固件升级失败（OTA 状态 3，最高进度 {max_progress}%）",
                                before_version, "固件在线升级失败：机器报告 OTA 状态 3（升级失败）",
                                max_progress=max_progress,
                            )
                self._sleep(min(1.5, max(0.0, deadline - time.monotonic())))

            if not ota_succeeded:
                return result(
                    False,
                    f"{int(timeout_ms/1000)} 秒内未完成在线升级（最后 OTA 状态 {last_state}，最高进度 {max_progress}%）",
                    before_version, f"固件升级超时：最后 OTA 状态 {last_state}，最高进度 {max_progress}%",
                    max_progress=max_progress,
                )

            report(97, "机器已重启，正在回读版本复核")
            after_version = before_version
            stable_hits = 0
            while time.monotonic() < deadline:
                self._sleep(min(4.0, max(0.0, deadline - time.monotonic())))
                try:
                    self._request(CMD_STATUS, timeout_ms=4000, drain=True)
                    after_version = str(self._execute("version", {"timeout_ms": 6000}))
                except ProtocolError as exc:
                    log_comm("EVT", f"升级重启后等待设备重连：{str(exc)[:80]}")
                    continue
                if after_version == target_version:
                    stable_hits += 1
                    if stable_hits >= 2:
                        report(100, f"固件已升级：{before_version} → {after_version}")
                        return result(
                            True, "", after_version,
                            f"固件在线升级完成并复核一致：{before_version} → {after_version}（OTA 最终状态 {last_state}）",
                        )
                    report(97 + stable_hits, f"版本回读为 {after_version}，再确认一次")
                else:
                    stable_hits = 0

            return result(
                False,
                f"升级流程结束后版本回读为 {after_version}，与目标 {target_version} 不一致（可能机器仍在重启刷 LPC 或刷写未生效）",
                after_version,
                f"固件版本复核不一致：目标 {target_version}，回读 {after_version}（升级前 {before_version}）",
                max_progress=max_progress,
            )

    def _monitor_motion(self, params: dict[str, Any]) -> dict[str, Any]:
        """按设定时长观测机器 Run 运行（如 LED 疲劳 2 分钟），高频查状态、定时记进度快照。

        运行中一旦进 Alarm 立刻提前返回 ok=False 与精确 halt_reason/中文说明（不空等）；
        正常到点发 abort 停加工程序并轮询回 Idle（兼容文件提前自然结束），返回完整采样明细。
        exit_check_led=False 时到点不退出 check_led 自检灯效，留给后续人工判定动作后再关闭。
        """
        duration_ms = max(1000, int(params.get("duration_ms", 120000) or 120000))
        sim = (
            getattr(getattr(self, "_io", None), "device", None)
            if str(self.config.get("transport", "simulator")) == "simulator" else None
        )
        if sim is not None:
            duration_ms = min(duration_ms, max(300, int(params.get("sim_duration_ms", 1500) or 1500)))
        poll_s = max(0.2, min(float(params.get("poll_ms", 1500) or 1500) / 1000.0, 5.0))
        sample_every_s = max(0.1, min(float(params.get("sample_every_ms", 20000) or 20000) / 1000.0, 60.0))
        stop_at_end = bool(params.get("stop_at_end", True))
        exit_check_led = bool(params.get("exit_check_led", True))
        require_running = bool(params.get("require_running", True))
        start_timeout_s = max(1.0, min(float(params.get("start_timeout_ms", 10000) or 10000) / 1000.0, 60.0))
        stop_timeout_s = max(5.0, min(float(params.get("stop_timeout_ms", 45000) or 45000) / 1000.0, 90.0))

        checkpoints: list[dict[str, Any]] = []
        started = time.monotonic()
        start_deadline = started + start_timeout_s
        deadline = started + duration_ms / 1000.0
        saw_run = False
        next_sample_at = started + sample_every_s
        last_st: dict[str, Any] = {}
        comm_errors = 0
        halt_info: tuple[int | None, str] | None = None

        with self._io_guard():
            self.connect()
            while time.monotonic() < deadline:
                try:
                    st = self._request(CMD_STATUS, timeout_ms=3000, drain=False)
                    if isinstance(st, dict):
                        last_st = st
                    comm_errors = 0
                except ProtocolError as exc:
                    comm_errors += 1
                    if comm_errors >= 6:
                        return {
                            "ok": False, "final_state": "DISCONNECTED", "halt_reason": None, "halt_text": "",
                            "checkpoints": checkpoints, "reason": f"疲劳运行中通讯连续中断：{exc}",
                            "summary": f"运行观测失败：机器通讯中断（{exc}）", "elapsed_ms": int((time.monotonic() - started) * 1000),
                        }
                    self._sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                    continue

                state = str(last_st.get("state") or "")
                now = time.monotonic()
                if state == "Run":
                    saw_run = True
                if require_running and not saw_run and now >= start_deadline:
                    if exit_check_led:
                        self.send("check_led off")
                    return {
                        "ok": False, "final_state": state, "halt_reason": last_st.get("halt_reason"),
                        "halt_text": "", "checkpoints": checkpoints,
                        "reason": f"下发 play 后 {int(start_timeout_s)} 秒内机器未进入 Run（当前 state={state}）",
                        "summary": f"LED 疲劳文件未能启动加工（当前 state={state}）",
                        "elapsed_ms": int((now - started) * 1000),
                    }
                if now >= next_sample_at:
                    prog = last_st.get("progress") if isinstance(last_st.get("progress"), dict) else {}
                    checkpoints.append({
                        "t_s": round((now - started) / 1000.0, 1), "state": state,
                        "percent": prog.get("percent"), "line": prog.get("line"),
                        "halt_reason": last_st.get("halt_reason"),
                    })
                    next_sample_at = now + sample_every_s
                if state == "Alarm":
                    hr = last_st.get("halt_reason")
                    hr_i = int(hr) if isinstance(hr, (int, float)) and not isinstance(hr, bool) else None
                    halt_text = self.HALT_REASON_LABELS.get(hr_i, "未知停机原因") if hr_i is not None else "未给出 H 码"
                    hint = ""
                    if hr_i == 10:
                        hint = "（A1SATC 跑文件触发：检查是否越过加工 Y 上限 anchor1_y+atc_y_limit_offset 或软限位）"
                    elif hr_i == 11:
                        hint = "（运行中检测到上盖打开：请确认上盖已合严、舱盖传感器正常）"
                    return {
                        "ok": False, "final_state": "Alarm", "halt_reason": hr_i, "halt_text": halt_text,
                        "checkpoints": checkpoints,
                        "reason": f"运行中进入 Alarm，停机原因 H={hr_i}（{halt_text}）{hint}",
                        "summary": f"疲劳运行提前报警：H={hr_i}（{halt_text}）{hint}，已采样 {len(checkpoints)} 次",
                        "elapsed_ms": int((now - started) * 1000),
                    }
                self._sleep(min(poll_s, max(0.0, deadline - time.monotonic())))

            final_state = str(last_st.get("state") or "")
            stop_note = ""
            if stop_at_end:
                if final_state in ("Run", "Pause", "Hold"):
                    try:
                        self.send("abort")
                        stop_note = "，已下发 abort 停止加工程序"
                    except (ProtocolError, OSError) as exc:
                        stop_note = f"，abort 下发异常（继续查 Idle）：{str(exc)[:50]}"
                idle_deadline = time.monotonic() + stop_timeout_s
                while time.monotonic() < idle_deadline:
                    try:
                        st = self._request(CMD_STATUS, timeout_ms=3000, drain=False)
                        if isinstance(st, dict):
                            last_st = st
                    except (ProtocolError, OSError):
                        pass
                    final_state = str(last_st.get("state") or "")
                    if final_state == "Idle":
                        break
                    self._sleep(0.5)
                if exit_check_led:
                    self.send("check_led off")
                self._drain_quick()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            ok = final_state == "Idle" or not stop_at_end
            reason = "" if ok else f"停止疲劳后机器未回到 Idle（当前 state={final_state}）"
            end_desc = "已停止加工并退出 check_led 模式" if exit_check_led else "已停止加工（保持 check_led 自检模式，待人工判定后退出）"
            summary = (
                f"疲劳观测 {int(duration_ms/1000)} 秒完成：全程未报警（{len(checkpoints)} 次进度采样），"
                f"{end_desc}，机器 {final_state}"
                if ok else reason
            )
            return {
                "ok": ok, "final_state": final_state, "halt_reason": last_st.get("halt_reason"),
                "halt_text": "", "checkpoints": checkpoints, "reason": reason, "summary": summary + stop_note,
                "elapsed_ms": elapsed_ms,
            }

    def _ble_scan(self, params: dict[str, Any]) -> dict[str, Any]:
        """电脑蓝牙扫描目标广播名（支持轮询至 timeout_ms）：验证新 MK_ 广播名真的在广播。

        目标名 device_name 可填机器名（自动匹配固件 MK_ 前缀广播名）或完整 MK_ 广播名；
        找不到不抛错（found=False），message 带附近扫到的 Makera 广播名，便于识别「还是旧蓝牙名」。
        仿真传输不扫真蓝牙：广播名按仿真机当前生效的 ble_broadcast_name（未锁定时取 wifi.machine_name）。
        """
        target = str(params.get("device_name") or "").strip()
        if target.lower() == "null":
            target = ""
        raw_timeout = params.get("timeout_ms")
        timeout_ms = 15000 if raw_timeout in (None, "") else max(500, int(raw_timeout))
        scan_window_ms = max(1000, min(int(params.get("scan_window_ms", 5000) or 5000), 15000))
        min_rssi = int(params.get("min_rssi", -100))
        poll_ms = max(0, min(int(params.get("poll_ms", 300) or 0), 5000))
        deadline = time.monotonic() + timeout_ms / 1000.0

        def is_match(name: str) -> bool:
            n = name.lower()
            t = target.lower()
            return bool(n) and (not t or n == t or n.endswith(t))

        if str(self.config.get("transport", "simulator")) == "simulator":
            self.connect()
            sim = getattr(self._io, "device", None)
            fixed = getattr(sim, "ble_fixed_name", None)
            bname = str(fixed or f"MK_{sim.config_store.get('wifi.machine_name', '')}").strip()
            matched = is_match(bname)
            return {
                "found": matched, "target": target,
                "device_name": bname if matched else "",
                "address": "SIM-BLE" if matched else "", "rssi": -45 if matched else None,
                "nearby_names": [bname] if bname else [], "simulated": True,
                "message": (
                    f"仿真蓝牙：已找到广播名「{bname}」" if matched
                    else f"仿真蓝牙：当前广播名「{bname}」与目标「{target}」不一致（蓝牙广播名在开机时锁定，改名后需整机断电重启生效）"
                ),
            }

        from .blufi import scan_devices

        last_nearby: list[str] = []
        best_match: dict[str, Any] | None = None
        last_error = ""
        started = time.monotonic()
        while True:
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                break
            round_s = min(scan_window_ms / 1000.0, remaining_s)
            try:
                devices = scan_devices(name_exact="", min_rssi=min_rssi, timeout_s=max(0.5, round_s))
                last_error = ""
            except Exception as exc:
                devices = []
                last_error = str(exc)
            last_nearby = [str(d.get("name") or "") for d in devices if str(d.get("name") or "").strip()]
            candidates = [d for d in devices if is_match(str(d.get("name") or ""))]
            if candidates:
                best_match = max(candidates, key=lambda d: d.get("rssi") if isinstance(d.get("rssi"), int) else -999)
                break
            if time.monotonic() >= deadline:
                break
            if poll_ms:
                self._sleep(min(poll_ms / 1000.0, max(0.0, deadline - time.monotonic())))

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if best_match is not None:
            name = str(best_match.get("name") or "")
            address = str(best_match.get("address") or "")
            rssi = best_match.get("rssi")
            return {
                "found": True, "target": target, "device_name": name, "address": address, "rssi": rssi,
                "nearby_names": last_nearby, "elapsed_ms": elapsed_ms, "simulated": False,
                "message": f"已搜到目标蓝牙「{name}」（地址 {address}，RSSI {rssi} dBm，用时 {elapsed_ms} ms）",
            }
        nearby_text = "、".join(last_nearby[:10]) or "无"
        hint = (
            f"附近看到其它 Makera 蓝牙名（{nearby_text}）——机器名可能未重启生效（蓝牙广播名只在开机 BluFi 初始化时锁定），"
            "请确认整机已断电重上电"
            if last_nearby else "附近未扫到任何 Makera 蓝牙广播（请确认机器已上电、蓝牙适配器正常）"
        )
        err_note = f"；最近扫描异常：{last_error}" if last_error else ""
        return {
            "found": False, "target": target, "device_name": "", "address": "", "rssi": None,
            "nearby_names": last_nearby, "elapsed_ms": elapsed_ms, "simulated": False,
            "message": f"{timeout_ms} ms 内未搜到目标蓝牙「{target or '任意 Makera 设备'}」。{hint}{err_note}",
        }

    def _softap_refresh(self, params: dict[str, Any], timeout: int) -> dict[str, Any]:
        """USB/串口下用 ap disable → ap enable 免断电刷新机器热点 SSID（立即按当前 wifi.machine_name 生效）。

        固件 ap 命令内部回复与路由层 ok 可能分帧也可能合帧：这里自收帧到 AP disabled/AP enabled 文本后
        短静窗收尾，避免把尾随 ok 留给下一条指令。
        """
        current = str(self.config.get("transport", "simulator")).strip().lower()
        force = bool(params.get("force", False))
        if current == "tcp" and not force:
            raise ProtocolError("softap_refresh 会关闭并重开机器热点，当前通讯正走 WiFi TCP（会自断链路）；请在 USB/串口通讯下执行")
        step_timeout_ms = max(2000, min(int(params.get("step_timeout_ms", timeout or 8000) or 8000), 20000))
        quiet_ms = max(50, min(int(params.get("quiet_ms", 200) or 200), 1000))
        settle_ms = max(0, min(int(params.get("settle_ms", 600) or 0), 5000))

        def run_cmd(cmd: str, token: str) -> str:
            self._drain_stale_frames()
            deadline = time.monotonic() + step_timeout_ms / 1000.0
            self._tx(pack_frame(PTYPE_CTRL_MULTI, cmd.encode(), self._variant), f"指令 {cmd}")
            parts: list[str] = []
            saw_token_at: float | None = None
            saw_ok_at: float | None = None
            while True:
                now = time.monotonic()
                end_at = deadline
                if saw_token_at is not None:
                    end_at = min(end_at, saw_token_at + quiet_ms / 1000.0)
                elif saw_ok_at is not None:
                    end_at = min(end_at, saw_ok_at + max(quiet_ms, 300) / 1000.0)
                if now >= end_at:
                    break
                try:
                    frame = self._wait_frame(end_at, quiet=True)
                except ProtocolError as exc:
                    if str(exc).startswith(self.TIMEOUT_MESSAGE):
                        break
                    raise
                if frame.type in {PTYPE_ALARM_INFO, PTYPE_LOAD_ERROR}:
                    raise ProtocolError(f"{cmd} 设备返回错误：{frame.text}")
                if frame.type not in {PTYPE_NORMAL_INFO, PTYPE_FIRM_VER}:
                    continue
                text = frame.text
                lines = [line.strip() for line in text.replace("\r", "\n").split("\n") if line.strip()]
                if not lines or self._is_async_push(text):
                    continue
                for line in lines:
                    if re.match(r"^error\b", line, re.IGNORECASE) or "Failed to enable AP" in line or "Failed to disable AP" in line:
                        raise ProtocolError(f"{cmd} 失败：{line}")
                    parts.append(line)
                    if token in line and saw_token_at is None:
                        saw_token_at = time.monotonic()
                    if line == "ok" and saw_ok_at is None:
                        saw_ok_at = time.monotonic()
            reply = " | ".join(parts)
            if token not in reply and "ok" not in parts:
                raise ProtocolError(f"{cmd} 未收到成功应答（期望 {token} 或 ok，实际：{reply or '无'}）")
            return reply

        disable_reply = run_cmd("ap disable", "AP disabled")
        enable_reply = run_cmd("ap enable", "AP enabled")
        if settle_ms:
            self._sleep(settle_ms / 1000.0)
        expected_ssid = str(params.get("ssid") or "").strip()
        if not expected_ssid:
            try:
                expected_ssid = str(self._execute("config_get", {"key": "wifi.machine_name", "timeout_ms": 5000}))
            except ProtocolError:
                expected_ssid = ""
        return {
            "ok": True, "ssid": expected_ssid,
            "disable_reply": disable_reply, "enable_reply": enable_reply,
            "message": f"热点已免断电重启（ap disable → ap enable），当前热点名：{expected_ssid or '已按机器名刷新'}",
        }

    def _host_wifi_ap_info(self, params: dict[str, Any], timeout: int) -> dict[str, Any]:
        """让**电脑的无线网卡**扫描并按名称找热点，返回信号强度（dBm）等信息——用来断言机器自己热点的信号。

        机器的 wlan -e 扫不到机器自己的热点（见 _wifi_ap_info），所以「机器 WiFi 信号强度」只能
        电脑侧扫（Windows Native WiFi API：触发扫描 + 轮询，给的是真实 dBm）。找不到不抛错
        （found=False），message 带电脑扫到的前 10 个热点名。传输层为内置仿真时没有真实网卡：
        按仿真器的当前热点名（active_ap_ssid，ap enable 后按 wifi.machine_name 刷新）与 self_ap_rssi
        模拟「电脑扫到了机器热点」，让流程在仿真环境能走通。
        """
        ssid = self._required(params, "ssid")
        io = getattr(self, "_io", None)
        sim = getattr(io, "device", None) if str(self.config.get("transport", "simulator")) == "simulator" else None
        if sim is not None:
            return self._host_wifi_result(ssid, self._simulated_host_wifi(sim, ssid))
        try:
            return self._host_wifi_result(
                ssid, find_network(ssid, timeout_ms=max(int(timeout or 0), 3000)),
            )
        except HostWifiError as exc:
            raise ProtocolError(f"电脑侧 WiFi 扫描失败：{exc}") from exc

    @staticmethod
    def _simulated_host_wifi(sim: Any, ssid: str) -> tuple[HostAp | None, list[HostAp]]:
        """仿真电脑侧扫描：结果 = 仿真器 wifi_list 里的热点 + 机器自己的热点（名称 = wifi.machine_name）。"""
        aps: list[HostAp] = []
        lines = [line for line in str(getattr(sim, "wifi_list", "") or "").split("\n") if line.strip()]
        for index, line in enumerate(lines):
            entry = parse_wifi_entry(line)
            rssi = entry.get("rssi")
            if not isinstance(rssi, int):
                continue
            aps.append(HostAp(
                ssid=str(entry.get("ssid") or ""), bssid=f"02:00:00:00:00:{index + 2:02x}", rssi=rssi,
                rssi_estimated=False, signal_pct=max(0, min(100, (rssi + 100) * 2)), channel=1 + index,
                band="2.4G", auth="RSN" if entry.get("auth") else "OPEN", phy_type=7,
            ))
        ap_enabled = bool(getattr(sim, "ap_enabled", True))
        name = str(getattr(sim, "active_ap_ssid", None) or getattr(sim, "config_store", {}).get("wifi.machine_name", "") or "").strip()
        if ap_enabled and name and strongest(aps, name) is None:
            rssi = int(getattr(sim, "self_ap_rssi", -42))
            aps.append(HostAp(
                ssid=name, bssid="02:00:00:00:00:01", rssi=rssi, rssi_estimated=False,
                signal_pct=max(0, min(100, (rssi + 100) * 2)), channel=6, band="2.4G", auth="OPEN", phy_type=7,
            ))
        return strongest(aps, ssid), aps

    @staticmethod
    def _host_wifi_result(ssid: str, outcome: tuple[HostAp | None, list[HostAp]]) -> dict[str, Any]:
        """电脑侧扫描结果 → 流程用的字典：found 断言 + rssi 断言，找不到时 message 带扫到的热点名。"""
        best, aps = outcome
        if best is None:
            scanned = "、".join(ap.ssid or "(隐藏)" for ap in aps[:10])
            return {
                "ssid": ssid, "found": False, "rssi": None, "rssi_estimated": False, "signal_pct": None,
                "bssid": None, "channel": None, "band": None, "auth": None, "scan_count": len(aps),
                "message": f"电脑扫描结果里没有热点「{ssid}」（共扫到 {len(aps)} 个：{scanned or '无'}）",
            }
        where = f"信道 {best.channel} {best.band}，" if best.channel else ""
        return {
            **best.to_dict(), "ssid": ssid, "found": True, "scan_count": len(aps),
            "message": (
                f"电脑扫描找到热点「{ssid}」，信号强度 {best.rssi} dBm"
                f"（信号 {best.signal_pct}%，{where}共扫到 {len(aps)} 个热点）"
            ),
        }

    def _host_wifi_connect(self, params: dict[str, Any]) -> dict[str, Any]:
        """让电脑的无线网卡连上机器热点（把「员工手动在 WiFi 列表点机器热点」自动化）。

        参数：ssid（必填，支持 ${变量}，如 ${cfg_name} 或 raw `ap get` 读出的当前热点名）、
        password（留空=机器默认的开放热点；设了 AP 密码时填 WPA2 密码）、timeout_ms（默认 20000，
        含写配置、建连与等 DHCP）、ip_prefix（本机要拿到的网段前缀，默认 192.168.4.）、
        interface（可选，netsh 的无线网卡接口名，如 WLAN；单网卡不用填）。
        电脑侧实现见 hostwifi.connect_hotspot：生成并写入 WLAN profile → netsh wlan connect →
        轮询当前连接与 ipconfig，连上目标热点并拿到 ip_prefix 网段地址才返回成功；超时抛
        ProtocolError（带最后连接状态、本机地址与扫到的热点名）。
        纯电脑侧操作、不依赖设备链路（和 ble_scan 一样在 connect 之前分发）；传输层为内置仿真时
        没有真实网卡：按仿真器当前热点状态（ap_enabled / active_ap_ssid）模拟，热点未开或名称不符
        直接报错，让流程在仿真环境也能验证命名 / softap_refresh 的顺序。
        """
        ssid = self._required(params, "ssid")
        raw_password = params.get("password")
        password = "" if raw_password is None else str(raw_password)
        raw_timeout = params.get("timeout_ms")
        timeout_ms = 20000 if raw_timeout in (None, "") else max(3000, int(raw_timeout))
        interface = str(params.get("interface") or "").strip() or None
        ip_prefix = str(params.get("ip_prefix") or "").strip() or "192.168.4."
        if not re.match(r"^(?:\d{1,3}\.){3}$", ip_prefix):
            raise ProtocolError(f"ip_prefix 需是形如 192.168.4. 的三段网段前缀，收到：{ip_prefix!r}")
        if str(self.config.get("transport", "simulator")) == "simulator":
            self.connect()
            sim = getattr(self._io, "device", None)
            name = str(
                getattr(sim, "active_ap_ssid", None)
                or getattr(sim, "config_store", {}).get("wifi.machine_name", "")
                or ""
            ).strip()
            if not bool(getattr(sim, "ap_enabled", True)):
                raise ProtocolError(f"仿真：机器热点未开启（AP 已关闭），无法连接「{ssid}」")
            if name != ssid:
                raise ProtocolError(f"仿真：机器当前热点名是「{name}」，与要连接的「{ssid}」不一致")
            log_comm("EVT", f"host_wifi_connect：仿真传输不切换真实 WiFi（目标 {ssid}）")
            return {
                "connected": True, "already": False, "ssid": ssid, "ip": f"{ip_prefix}2",
                "profile": ssid, "interface": "仿真无线网卡", "elapsed_ms": 0, "simulated": True,
                "message": f"仿真传输：未真实连接电脑 WiFi（目标热点「{ssid}」，按已连接 {ip_prefix}2 继续）",
            }
        try:
            return connect_hotspot(
                ssid, password, timeout_ms=timeout_ms, interface=interface, ip_prefix=ip_prefix,
            )
        except HostWifiError as exc:
            raise ProtocolError(f"电脑连接 WiFi 热点失败：{exc}") from exc

    def _switch_transport(self, params: dict[str, Any]) -> dict[str, Any]:
        """测试中段切换上位机 ↔ 设备的通讯链路（串口 → WiFi TCP），切换后做一次状态探测验证。

        典型用法：前段测试项走串口（USB）通讯，员工把电脑连上机器热点后切到 WiFi，
        后面的测试项（摄像头、标定等）全部走 WiFi 通讯。host 留空时先听 UDP 3333 广播
        自动发现设备（设备向自身 AP 网段 192.168.4.255 与 STA 网段各广播一份），发现不到
        再用通讯项配置里的地址；match_name 填机器名时按名字精确匹配广播设备，匹配不到
        绝不连广播里的其它设备（产线电脑同时连工厂网时广播里会混进别家机器）。
        传输层为内置仿真时只记录参数不切链路：仿真环境没有真实网络，流程要能走完后续项。
        """
        current = str(self.config.get("transport", "simulator"))
        target = str(params.get("transport", "tcp") or "tcp").strip() or "tcp"
        timeout = int(params.get("timeout_ms", 15000) or 15000)
        match_name = str(params.get("match_name", "") or "").strip()
        if current == "simulator":
            log_comm("EVT", f"switch_transport：仿真传输不切真实链路（目标 {target}）")
            return {
                "message": "仿真传输：未建立真实 WiFi 链路，按 WiFi 通讯继续（仅仿真环境如此）",
                "transport": target,
                "host": str(self.config.get("host", "") or ""),
                "port": int(self.config.get("tcp_port", 2222) or 0),
                "state": "",
            }
        if target != "tcp":
            raise ProtocolError(f"switch_transport 目前只支持切换到 tcp（WiFi），收到：{target!r}")
        host = str(params.get("host", "") or "").strip()
        try:
            port = int(params.get("tcp_port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not host:
            # 电脑连上机器热点后，设备每秒向 AP 网段（192.168.4.255）与 STA 网段各广播一次自身地址：
            # 先听广播发现，失败再用配置地址。match_name 给了机器名时按名字精确匹配——产线电脑可能
            # 同时连着工厂网与机器热点，广播里会混进别家机器，名字对不上的一律不连，防止切错设备
            try:
                devices = discover_carvera_devices(timeout_ms=min(max(timeout, 1000), 5000))
            except Exception as exc:  # noqa: BLE001 - 广播监听失败（端口被占等）不算切换失败
                log_comm("ERR", f"switch_transport：UDP 发现失败（{exc}），改用通讯项配置地址")
                devices = []
            if match_name:
                matched = [item for item in devices if str(item.get("name") or "").strip() == match_name]
                if len(matched) == 1:
                    host = str(matched[0].get("ip") or "").strip()
                    if not port:
                        port = int(matched[0].get("port") or 0)
                else:
                    names = "、".join(str(item.get("name") or "?") for item in devices[:5]) or "无"
                    log_comm(
                        "EVT",
                        f"switch_transport：广播里没有名为 {match_name} 的设备（发现：{names}），改用通讯项配置地址",
                    )
            elif len(devices) == 1:
                host = str(devices[0].get("ip") or "").strip()
                if not port:
                    port = int(devices[0].get("port") or 0)
            elif len(devices) > 1:
                names = "、".join(str(item.get("name") or "?") for item in devices[:5])
                raise ProtocolError(
                    f"当前网络里发现多台设备（{names}），请在 switch_transport 的 host 参数里明确设备 IP"
                )
        if host:
            self.config["host"] = host
        if port:
            self.config["tcp_port"] = port
        if not str(self.config.get("host") or "").strip():
            raise ProtocolError(
                "switch_transport 没有可用的设备地址：未提供 host、UDP 未发现设备且通讯项配置里"
                "也没有 host——请确认电脑已连上机器热点后重测"
            )
        # 关旧链路再按新配置重连：复位 connected 后 connect() 按配置重建传输层
        if self.connected:
            try:
                self._io.close()
            except Exception:  # noqa: BLE001 - 旧链路关闭失败不拦新链路建立
                pass
            self.connected = False
        self.connect()
        try:
            status = self.request(CMD_STATUS, timeout_ms=min(max(timeout, 1000), 8000))
        except ProtocolError as exc:
            raise ProtocolError(
                f"已连到 WiFi {self.config.get('host')}:{self.config.get('tcp_port', 2222)} "
                f"但设备无应答（{exc}）——请确认电脑已连上机器热点、设备 WiFi 服务正常后重测"
            ) from None
        endpoint = f"{self.config.get('host')}:{self.config.get('tcp_port', 2222)}"
        return {
            "message": f"通讯已切换到 WiFi {endpoint}，设备状态 {status.get('state', '')}",
            "transport": "tcp",
            "host": str(self.config.get("host", "") or ""),
            "port": int(self.config.get("tcp_port", 2222) or 0),
            "state": str(status.get("state", "") or ""),
        }

    def _wait_frame(self, deadline: float, quiet: bool = False) -> CarveraFrame:
        """读字节流并喂给帧解析器，直到凑出完整帧或超时；同批多帧先入队再逐个消费。

        quiet=True 时超时不写错误日志（用于可选的尾随帧收取）。
        """
        while True:
            self._raise_if_cancelled()
            if self._pending:
                frame = self._pending.pop(0)
                self._note_rx_frame(frame)
                # 文件数据帧流量大不入日志（传输起止与重传另有事件日志）
                if frame.type != PTYPE_FILE_DATA:
                    self._log_rx(frame)
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not quiet:
                    log_comm("ERR", "等待设备响应超时")
                raise ProtocolError(self.TIMEOUT_MESSAGE)
            data = self._io.read(max(0.05, min(remaining, 0.2)))
            self._sync_io_generation()
            self._pending.extend(self._parser.feed(data))
            if self._parser.dropped != self._dropped_seen:
                # CRC/帧尾校验失败的丢帧：联机时通常意味着 CRC16 变体选错
                missed = self._parser.dropped - self._dropped_seen
                self._dropped_seen = self._parser.dropped
                log_comm("ERR", f"丢帧 ×{missed}：CRC/帧尾校验失败（当前 CRC16 变体={self._variant}，可尝试切换变体）")

    def close(self) -> None:
        """关闭传输层并复位连接标记（之后第一次调用会按配置重新建连）。"""
        io = getattr(self, "_io", None)
        if self.connected and io is not None:
            try:
                io.close()
            except Exception:
                pass
        super().close()

    def release(self) -> None:
        """断开并标记为已释放：之后的调用直接报错，在途请求也不会触发自动重连。

        手动控制页「断开」用它而不是 close()：close() 之后下一次调用（或一条还没返回的轮询
        遇到串口失效时的自动重连）会把串口重新打开，端口实际上没有让出来。
        """
        self._released = True
        self._unacked_command = ""
        try:
            self.close()
        except Exception:
            pass

    def test_connection(self) -> dict[str, Any]:
        """连接设备并查询一次状态验证通讯；无帧应答时额外识别老式纯文本固件给出明确提示。"""
        self.connect()
        try:
            status = self.request(CMD_STATUS, timeout_ms=int(self.config.get("timeout_ms", 2000)))
        except ProtocolError as exc:
            if str(exc).startswith(self.TIMEOUT_MESSAGE) and self.config.get("transport") in {"serial", "tcp", "usb"}:
                if self._looks_like_legacy_text_firmware():
                    raise ProtocolError(
                        "设备未应答 0x8668 协议帧，但纯文本 version 探测有字符回显：疑似老式纯文本固件"
                        "（规约之外的旧版本），请先用烧录工位升级主板/ESP32 固件后再测试"
                    ) from None
            raise
        return {"ok": True, "message": f"设备已连接，当前状态：{status['state']}"}

    def _looks_like_legacy_text_firmware(self) -> bool:
        """在普通文本口上发 ``version\\n`` 读原始字节（不经帧解析），判断是不是老式纯文本控制台。"""
        self._parser = FrameParser(self._variant)
        self._pending.clear()
        try:
            with self._tx_lock:
                self._io.write(b"version\n")
            collected = bytearray()
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline:
                data = self._io.read(0.15)
                if data:
                    collected.extend(data)
                    if len(collected) >= 256:
                        break
            return b"version" in collected.lower() or b"ok" in collected.lower() or b"=" in collected
        except ProtocolError:
            return False
        finally:
            self._parser = FrameParser(self._variant)
            self._pending.clear()


class _CarveraSimIO:
    """仿真传输：写入的下行帧交给 CarveraDeviceSim，响应帧排队等待读取。"""

    def __init__(self, config: dict[str, Any]):
        """初始化仿真设备与帧解析器，清空待读队列。"""
        self.device = CarveraDeviceSim(config)
        self._variant = str(config.get("crc16_variant", "xmodem"))
        self._parser = FrameParser(self._variant)
        self._outbox = bytearray()
        self._released = False

    def _check_released(self) -> None:
        """连接已释放：后续读写直接报错，而不是继续驱动仿真设备。"""
        if self._released:
            raise ProtocolError(CarveraProtocol.RELEASED_MESSAGE)

    def write(self, data: bytes) -> None:
        """解析下行帧交给仿真设备处理，响应帧打包进入待读队列。"""
        self._check_released()
        for frame in self._parser.feed(data):
            for response in self.device.handle(frame):
                self._outbox.extend(pack_frame(response.type, response.payload, self._variant))

    def read(self, timeout_s: float) -> bytes:
        """在超时内等待并取出全部待读字节；超时返回空。

        每轮先收一次仿真设备到期的计划帧（M471 的配对结果行是写入后才延时上报的）。
        """
        self._check_released()
        deadline = time.monotonic() + timeout_s
        while not self._outbox:
            for frame in self.device.take_due_frames():
                self._outbox.extend(pack_frame(frame.type, frame.payload, self._variant))
            if self._outbox:
                break
            if time.monotonic() >= deadline:
                return b""
            time.sleep(0.005)
        data = bytes(self._outbox)
        self._outbox.clear()
        return data

    def close(self) -> None:
        """清空待读队列并标记为已释放。"""
        self._released = True
        self._outbox.clear()


class _CarveraSerialIO:
    """USB 串口传输（pyserial，可选依赖）；句柄被系统重置（USB 重新枚举等）后自动重连。

    显式填写串口号时固定用该口（多台设备同时接入不会串机）；配置留空或填 auto 时才自动识别
    MakeraZ1（换 USB 口、COM 号变了也不用改配置）。
    close() 之后不再自动重连：断开连接必须让出串口，不能被在途请求的重连重新占住。
    """

    #: 掉线重连的退避等待（秒），累计约 25.5s，覆盖 USB 重新枚举后 COM 口重出较慢的场景
    RECONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 5.0, 5.0)

    def __init__(self, config: dict[str, Any]):
        """打开串口；缺少 pyserial 或打开失败抛 ProtocolError。"""
        try:
            import serial
        except ImportError as exc:
            raise ProtocolError("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        self._serial_module = serial
        self._config = config
        self._released = False
        self.reconnect_count = 0
        #: 实际打开的串口（自动识别时可能与配置里的不同；连接状态与日志用它）
        self.port = ""
        self._serial = self._open()

    def _open(self) -> Any:
        """解析串口并打开（显式配置优先，留空/auto 自动识别）；失败给出带串口列表的错误。"""
        port, reason = resolve_carvera_port(self._config.get("port"))
        if not port:
            raise ProtocolError(describe_serial_error())
        try:
            handle = self._serial_module.Serial(
                port=port,
                baudrate=int(self._config.get("baudrate", 115200)),
                # 非阻塞打开：读超时由 _read_serial 轮询实现（见该函数说明）
                timeout=0,
                write_timeout=float(self._config.get("timeout_ms", 2000)) / 1000,
            )
            try:
                handle.reset_input_buffer()
            except OSError:
                pass  # 首次清缓冲失败不拦建连，重连路径仍会显式清理
        except Exception as exc:
            raise ProtocolError(serial_open_error(exc, {**self._config, "port": port})) from exc
        self.port = port
        log_comm("EVT", f"串口 {reason}")
        return handle

    def _check_released(self) -> None:
        """连接已释放：不再读写，更不能自动重连把串口重新占住。"""
        if self._released:
            raise ProtocolError(CarveraProtocol.RELEASED_MESSAGE)

    def _reconnect(self, cause: object) -> None:
        """句柄失效或句柄为空后丢弃旧连接并按退避策略重开串口；全部失败抛 ProtocolError。"""
        self._check_released()
        old, self._serial = self._serial, None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        previous = self.port
        log_comm("ERR", f"串口 {previous} 通讯中断（{cause}），尝试自动重连…")
        last_error: Exception | None = None
        for delay in self.RECONNECT_DELAYS:
            time.sleep(delay)
            self._check_released()
            try:
                # 每次重连都重新解析串口：自动模式下 USB 重枚举后 COM 号可能已变；显式模式固定回原口
                handle = self._open()
                handle.reset_input_buffer()
                self._serial = handle
                self.reconnect_count += 1
                log_comm("EVT", f"串口 {self.port} 已自动重连" + (f"（原 {previous}）" if self.port != previous else ""))
                return
            except (ProtocolError, OSError) as exc:
                self._serial = None
                last_error = exc
        log_comm("ERR", f"串口 {previous} 自动重连失败：{last_error}")
        raise ProtocolError(f"串口连接中断且自动重连失败：{last_error}")

    def write(self, data: bytes) -> None:
        """写入全部字节并 flush；句柄为空先重连再写。

        写到一半抛 OSError 时旧连接上可能已送达部分甚至全部字节：默认重连后**不盲目重发**非幂等数据，
        抛 ProtocolError 让协议层按未应答处理（重连后下一次发送走新连接）。调试被动查询场景可用
        config.resend_after_reconnect=True 恢复旧的自动重发行为。
        """
        self._check_released()
        if self._serial is None:
            self._reconnect("串口句柄为空")
        elif not getattr(self._serial, "is_open", True):
            # 句柄已被系统关闭（is_open=False）：旧句柄不可能写出任何字节，重连后直接发不会重复执行
            self._reconnect("串口句柄已关闭")
        handle = self._serial
        if handle is None:
            raise ProtocolError("串口连接未恢复，无法发送数据")
        try:
            handle.write(data)
            handle.flush()
        except OSError as exc:
            self._reconnect(exc)
            if not self._config.get("resend_after_reconnect", False):
                raise ProtocolError(
                    f"串口 {self.port or self._config.get('port', '')} 发送过程中断（已重建连接），"
                    f"本次数据是否送达未知，未自动重发以避免指令重复执行：{exc}"
                ) from exc
            retry = self._serial
            if retry is None:
                raise ProtocolError("串口重连后句柄仍为空，发送失败") from exc
            try:
                retry.write(data)
                retry.flush()
            except OSError as retry_exc:
                raise ProtocolError(f"串口 {self.port or self._config.get('port', '')} 重连后发送仍失败：{retry_exc}") from retry_exc

    def read(self, timeout_s: float) -> bytes:
        """在 timeout_s 内读取到达的第一批字节（无数据返回 b""）；句柄失效或为空时自动重连后继续读取。"""
        self._check_released()
        if self._serial is None:
            self._reconnect("串口句柄为空")
        handle = self._serial
        if handle is None:
            raise ProtocolError("串口连接未恢复，无法读取数据")
        try:
            return _read_serial(handle, timeout_s)
        except OSError as exc:
            self._reconnect(exc)
            retry = self._serial
            if retry is None:
                raise ProtocolError("串口重连后句柄仍为空，读取失败") from exc
            try:
                return _read_serial(retry, timeout_s)
            except OSError as retry_exc:
                raise ProtocolError(f"串口 {self.port or self._config.get('port', '')} 重连后读取仍失败：{retry_exc}") from retry_exc

    def close(self) -> None:
        """关闭串口（释放给其他程序）；句柄已被系统销毁时忽略报错。"""
        self._released = True
        handle, self._serial = self._serial, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


#: MakeraZ1 整机的 USB 接口（ESP32 TinyUSB，厂商自定义接口 + WinUSB 驱动）
CARVERA_USB_VID = 0x303A
CARVERA_USB_PID = 0x4002


def _usb_id(value: Any, default: int) -> int:
    """解析 USB VID/PID：支持 "0x303A"/"303A"/十进制；空或非法用默认值。"""
    text = str(value or "").strip()
    if not text:
        return default
    try:
        return int(text, 0) if text.lower().startswith("0x") else int(text, 16)
    except (TypeError, ValueError):
        return default


def _usb_backend() -> Any:
    """pyusb 的 libusb 后端：优先 libusb_package 自带的 DLL（发布包不依赖系统安装 libusb）。"""
    try:
        import libusb_package
        backend = libusb_package.get_libusb1_backend()
        if backend is not None:
            return backend
    except Exception:
        pass
    try:
        import usb.backend.libusb1

        return usb.backend.libusb1.get_backend()
    except Exception:
        return None


class _CarveraUsbIO:
    """MakeraZ1 (USB) 传输：WinUSB 设备的 bulk OUT/IN 上直接跑 0x8668 帧。

    整机的 USB 口是 ESP32（TinyUSB）暴露的厂商自定义接口（设备管理器显示 “MakeraZ1 (USB)”，
    VID 303A / PID 4002，WinUSB 驱动）——它不是串口，不能按 COM 打开；bulk 端点
    （OUT 0x01 / IN 0x81，64 字节包）上跑的就是与串口 / WiFi 相同的 0x8668 帧。
    """

    #: 掉线重连的退避等待（秒），累计约 25.5s，覆盖设备重启后较慢的 USB 重新枚举
    RECONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 5.0, 5.0)

    def __init__(self, config: dict[str, Any]):
        """打开 USB 设备；缺 pyusb/libsub、设备没插或被占用时抛 ProtocolError。"""
        try:
            import usb.core  # noqa: F401
        except ImportError as exc:
            raise ProtocolError("缺少 pyusb，请执行 uv sync --extra hardware") from exc
        self._config = config
        self._released = False
        self.reconnect_count = 0
        self._device: Any = None
        self._interface: Any = None
        self._ep_out: Any = None
        self._ep_in: Any = None
        self._open()

    @property
    def endpoint(self) -> str:
        """给连接状态/日志显示的设备标识（VID:PID，配置 usb_serial 时附上序列号）。"""
        vid = _usb_id(self._config.get("usb_vid"), CARVERA_USB_VID)
        pid = _usb_id(self._config.get("usb_pid"), CARVERA_USB_PID)
        serial_no = str(self._config.get("usb_serial") or "").strip()
        return f"{vid:04X}:{pid:04X}" + (f"（{serial_no}）" if serial_no else "")

    def _find_device(self, vid: int, pid: int) -> Any:
        """按 VID/PID 找 USB 设备；配置 usb_serial 时在同型号设备里按描述符序列号精确匹配。"""
        import usb.core

        serial_no = str(self._config.get("usb_serial") or "").strip()
        if not serial_no:
            return usb.core.find(idVendor=vid, idProduct=pid, backend=_usb_backend())
        devices = list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid, backend=_usb_backend()) or [])
        seen: list[str] = []
        for item in devices:
            try:
                candidate = str(item.serial_number or "").strip()
            except Exception:
                candidate = ""
            seen.append(candidate or "（无序列号）")
            if candidate == serial_no:
                return item
        detail = f"，当前同 VID/PID 设备序列号：{'、'.join(seen)}" if seen else ""
        raise ProtocolError(
            f"未找到 USB 序列号为「{serial_no}」的 MakeraZ1 USB 设备（{vid:04X}:{pid:04X}）{detail}"
        )

    def _open(self) -> None:
        """找到设备、claim 接口、取 bulk 端点；失败抛 ProtocolError（占用/没插都说明原因）。"""
        import usb.core
        import usb.util

        vid = _usb_id(self._config.get("usb_vid"), CARVERA_USB_VID)
        pid = _usb_id(self._config.get("usb_pid"), CARVERA_USB_PID)
        device = self._find_device(vid, pid)
        if device is None:
            raise ProtocolError(
                f"未检测到 MakeraZ1 USB 设备（{vid:04X}:{pid:04X}）：请确认 USB 线已插好"
                "（设备管理器 → 通用串行总线设备 应出现 MakeraZ1 (USB)）"
            )
        try:
            device.set_configuration()
        except usb.core.USBError:
            pass  # 已经配置过
        try:
            interface = device.get_active_configuration()[(0, 0)]
        except (usb.core.USBError, KeyError) as exc:
            raise ProtocolError(f"读取 MakeraZ1 USB 配置失败：{exc}") from exc
        try:
            usb.util.claim_interface(device, interface)
        except usb.core.USBError as exc:
            raise ProtocolError(
                f"MakeraZ1 USB 设备被其他程序占用（可能开着 Makera Studio、厂商工具或另一个连接）：{exc}"
            ) from exc
        ep_out = usb.util.find_descriptor(
            interface,
            custom_match=lambda item: usb.util.endpoint_direction(item.bEndpointAddress) == usb.util.ENDPOINT_OUT,
        )
        ep_in = usb.util.find_descriptor(
            interface,
            custom_match=lambda item: usb.util.endpoint_direction(item.bEndpointAddress) == usb.util.ENDPOINT_IN,
        )
        if ep_out is None or ep_in is None:
            raise ProtocolError("MakeraZ1 USB 设备没有可用的 bulk 端点（固件可能不是整机版本）")
        self._device, self._interface, self._ep_out, self._ep_in = device, interface, ep_out, ep_in
        log_comm(
            "EVT",
            f"USB 连接建立：MakeraZ1（{vid:04X}:{pid:04X}，"
            f"bulk {int(ep_out.bEndpointAddress):#04x}/{int(ep_in.bEndpointAddress):#04x}）",
        )

    def _check_released(self) -> None:
        """连接已释放：不再读写，更不能自动重连把设备重新占住。"""
        if self._released:
            raise ProtocolError(CarveraProtocol.RELEASED_MESSAGE)

    def write(self, data: bytes) -> None:
        """写入全部字节（libusb 按 64 字节包自动分段）；设备失效或端点已清空时重连后重发一次。"""
        self._check_released()
        timeout = int(self._config.get("timeout_ms", 2000))
        if self._ep_out is None:
            self._reconnect(ProtocolError("USB 输出端点为空（上次连接未恢复）"))
        ep = self._ep_out
        if ep is None:
            raise ProtocolError("USB 连接未恢复，无法发送数据")
        try:
            ep.write(data, timeout=timeout)
        except OSError as exc:  # pyusb 的 USBError 是 OSError 子类
            transferred = int(getattr(exc, "bytes_transferred", 0) or 0)
            self._reconnect(exc)
            # USB bulk 失败但已传出部分字节（bytes_transferred > 0）时不自动重发，防非幂等数据错位重复
            if transferred > 0 and not self._config.get("resend_after_reconnect", False):
                raise ProtocolError(
                    f"USB 发送过程中断且已传出 {transferred} 字节（已重建连接），本次数据未自动重发以避免重复：{exc}"
                ) from exc
            ep = self._ep_out
            if ep is None:
                raise ProtocolError("USB 重连后输出端点仍不可用，发送失败") from exc
            try:
                ep.write(data, timeout=timeout)
            except OSError as retry_exc:
                raise ProtocolError(f"USB 重连后发送仍失败：{retry_exc}") from retry_exc

    def read(self, timeout_s: float) -> bytes:
        """在 timeout_s 内读一批到达的字节（无数据返回 b""）；设备失效或端点已清空时重连后重试一次。"""
        self._check_released()
        import usb.core

        if self._ep_in is None:
            self._reconnect(ProtocolError("USB 输入端点为空（上次连接未恢复）"))
        ep = self._ep_in
        if ep is None:
            raise ProtocolError("USB 连接未恢复，无法读取数据")
        packet = max(64, int(getattr(ep, "wMaxPacketSize", 64)))
        size = packet * 64
        wait_ms = max(1, int(timeout_s * 1000))
        try:
            return bytes(ep.read(size, timeout=wait_ms))
        except usb.core.USBTimeoutError:
            return b""
        except OSError as exc:
            self._reconnect(exc)
            ep = self._ep_in
            if ep is None:
                raise ProtocolError("USB 重连后输入端点仍不可用，读取失败") from exc
            try:
                return bytes(ep.read(size, timeout=wait_ms))
            except usb.core.USBTimeoutError:
                return b""
            except OSError as retry_exc:
                raise ProtocolError(f"USB 重连后读取仍失败：{retry_exc}") from retry_exc

    def _reconnect(self, cause: Exception) -> None:
        """设备被拔/重置/重新枚举后：关闭旧句柄，按退避重新查找并 claim。"""
        self._check_released()
        self._close_device()
        log_comm("ERR", f"MakeraZ1 USB 通讯中断（{cause}），尝试自动重连…")
        last_error: Exception | None = None
        for delay in self.RECONNECT_DELAYS:
            time.sleep(delay)
            self._check_released()
            try:
                self._open()
                self.reconnect_count += 1
                log_comm("EVT", "MakeraZ1 USB 已自动重连")
                return
            except ProtocolError as exc:
                last_error = exc
        log_comm("ERR", f"MakeraZ1 USB 自动重连失败：{last_error}")
        raise ProtocolError(f"USB 连接中断且自动重连失败：{last_error}")

    def _close_device(self) -> None:
        """释放接口与设备句柄（忽略关闭期错误）。"""
        try:
            import usb.util

            if self._device is not None and self._interface is not None:
                usb.util.release_interface(self._device, self._interface)
            if self._device is not None:
                usb.util.dispose_resources(self._device)
        except Exception:
            pass
        self._device = None
        self._interface = None
        self._ep_out = None
        self._ep_in = None

    def close(self) -> None:
        """关闭设备并释放接口；之后的调用需要重新建连（由协议层决定）。"""
        self._released = True
        self._close_device()


class _CarveraTcpIO:
    """WiFi TCP 传输（设备端口见 UDP 3333 广播，默认 2222）。

    固件把 TCP 服务器设成“客户端 10 秒无通讯即自动断开”（wifi.tcp_timeout_s），所以
    空闲超过 IDLE_RECONNECT_S 后的下一次发送先重建连接；发送/读取失败也重连一次再试。
    """

    #: 空闲多久后视为设备已断开链接（固件 10 秒无通讯自动断开，留 2 秒余量）
    IDLE_RECONNECT_S = 8.0

    #: TCP 建连超时上限（秒）：通讯项配置的 timeout_ms 是“指令应答”预算（现场可配到十几分钟），
    #: 拿它当 connect 超时会让“IP 配错/不可达”的切换卡住整个动作；建连在局域网内秒级完成，
    #: 10 秒足够宽裕
    CONNECT_TIMEOUT_S = 10.0

    def __init__(self, config: dict[str, Any]):
        """保存配置并建立 TCP 连接；失败抛 ProtocolError。"""
        self._config = config
        self._released = False
        self.reconnect_count = 0
        self._last_io = time.monotonic()
        self._socket = self._open()

    def _open(self) -> Any:
        """建立 TCP 连接并设置 TCP_NODELAY/SO_KEEPALIVE；失败抛 ProtocolError。"""
        try:
            timeout_s = min(float(self._config.get("timeout_ms", 2000)) / 1000, self.CONNECT_TIMEOUT_S)
            sock = socket.create_connection(
                (self._config["host"], int(self._config.get("tcp_port", 2222))),
                timeout=timeout_s,
            )
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except (OSError, AttributeError):
                pass
            return sock
        except OSError as exc:
            raise ProtocolError(f"TCP 连接失败：{exc}") from exc

    def _check_released(self) -> None:
        """连接已释放：后续读写直接报错，不再自动重连。"""
        if self._released:
            raise ProtocolError(CarveraProtocol.RELEASED_MESSAGE)

    def _discard_socket(self) -> None:
        sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _reconnect(self, cause: object = None) -> None:
        """丢弃旧连接并重连；失败抛 ProtocolError（套接字保持 None，下次调用仍会尝试重连）。"""
        self._check_released()
        self._discard_socket()
        log_comm("EVT", f"TCP 重新连接 {self._config['host']}:{self._config.get('tcp_port', 2222)}"
                 + (f"（{cause}）" if cause else "（空闲超时，设备端已自动断开）"))
        self._socket = self._open()
        self.reconnect_count += 1
        self._last_io = time.monotonic()

    def write(self, data: bytes) -> None:
        """发送全部字节；套接字为空/空闲超时先重连，发送失败重连后重发一次。"""
        self._check_released()
        if self._socket is None:
            self._reconnect("套接字未连接")
        elif getattr(self._socket, "closed", False) or getattr(self._socket, "_closed", False):
            # 本地已关闭的套接字不可能再写出数据：先重连再发，不会重复执行
            self._reconnect("套接字已本地关闭")
        if time.monotonic() - self._last_io > self.IDLE_RECONNECT_S:
            self._reconnect()
        sock = self._socket
        if sock is None:
            raise ProtocolError("TCP 连接未建立，无法发送数据")
        try:
            sock.sendall(data)
        except OSError as exc:
            self._reconnect(exc)
            if not self._config.get("resend_after_reconnect", False):
                raise ProtocolError(
                    f"TCP 发送过程中断（已重连），本次数据是否送达未知，未自动重发以避免指令重复执行：{exc}"
                ) from exc
            retry = self._socket
            if retry is None:
                raise ProtocolError("TCP 重连后套接字未建立，发送失败") from exc
            try:
                retry.sendall(data)
            except OSError as exc2:
                raise ProtocolError(f"TCP 重连后发送仍失败：{exc2}") from exc2
        self._last_io = time.monotonic()

    def read(self, timeout_s: float) -> bytes:
        """按 timeout_s 读取一段字节；超时返回空；套接字失效或被设备关闭时清理死连接并抛 ProtocolError。"""
        self._check_released()
        if self._socket is None:
            self._reconnect("套接字未连接")
        sock = self._socket
        if sock is None:
            raise ProtocolError("TCP 连接未建立，无法读取数据")
        try:
            sock.settimeout(timeout_s)
            data = sock.recv(8192)
        except socket.timeout:
            return b""
        except OSError as exc:
            self._discard_socket()
            raise ProtocolError(f"TCP 连接中断：{exc}") from exc
        if not data:
            self._discard_socket()
            raise ProtocolError("TCP 连接已被设备关闭")
        self._last_io = time.monotonic()
        return data

    def close(self) -> None:
        """关闭套接字并标记为已释放。"""
        self._released = True
        self._discard_socket()


def discover_carvera_devices(timeout_ms: int = 3000, udp_port: int = 3333) -> list[dict[str, Any]]:
    """监听 UDP 广播发现局域网内的 Carvera 设备（规约 3.6 节），按 (IP, TCP端口) 去重返回。

    设备每秒向 udp_port 广播“名称,IP,TCP端口,busy[,运行状态]”；不需要先建立连接，
    手动控制页连 WiFi 前用它找出设备的地址。同名（如未改名的默认机器名）但不同 IP 的多台设备都会保留；
    负载里的 IP 与实际发包来源不一致时优先用来源 IP（结果里保留 reported_ip 供提示）。
    """
    timeout = timeout_ms / 1000
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", udp_port))
        log_comm("EVT", f"开始监听 UDP {udp_port} 广播发现设备（{timeout:g} 秒）")
        devices: dict[tuple[str, Any], dict[str, Any]] = {}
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
                reported_ip = str(info.get("ip") or "").strip()
                actual_ip = str(addr[0] or "").strip()
                if actual_ip and reported_ip and actual_ip != reported_ip:
                    info["reported_ip"] = reported_ip
                    info["ip_mismatch"] = True
                    info["ip"] = actual_ip
                devices[(str(info.get("ip") or ""), info.get("port"))] = info
        log_comm(
            "EVT",
            f"发现结束：共 {len(devices)} 台设备"
            + ("" if devices else "（未收到广播：确认电脑与设备在同一网络，或防火墙放行 UDP）"),
        )
        return list(devices.values())
    finally:
        sock.close()


def find_busy_broadcast(host: str, *, timeout_s: float = 1.2, udp_port: int = 3333) -> dict[str, Any] | None:
    """被动听一小段 UDP 3333 广播，返回指定 IP 的 busy=1 广播（正被其它上位机占用/忙）；听不到返回 None。

    仅供连接前给出冲突提示，不做硬拦截（广播 busy 位可能是对端自己上一次会话刚断开尚未清零）。
    """
    target = str(host or "").strip()
    if not target:
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", udp_port))
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(2048)
            except (socket.timeout, TimeoutError):
                return None
            info = parse_udp_broadcast(data.decode("utf-8", errors="replace"))
            if info and info.get("busy") and target in {str(info.get("ip") or "").strip(), str(addr[0]).strip()}:
                return info
    except OSError:
        return None
    finally:
        sock.close()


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


def protocol_type_info(name: str) -> dict[str, Any] | None:
    """单个协议类型的目录数据（字段定义 + 驱动是否可用，按依赖模块能否导入判断）；未知类型返回 None。"""
    definition = PROTOCOL_DEFINITIONS.get(name)
    if definition is None:
        return None
    module = DRIVER_MODULES[name]
    return {
        "name": name,
        **definition,
        "driver_available": module is None or importlib.util.find_spec(module) is not None,
    }


def protocol_catalog() -> list[dict[str, Any]]:
    """协议类型目录：每种协议的字段定义 + 驱动可用性（通讯配置页按它渲染各通讯项的表单）。"""
    return [protocol_type_info(name) for name in PROTOCOL_DEFINITIONS]
