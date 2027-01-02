"""SAD350 光栅尺通讯协议实现（挂在 Modbus 协议类型下，mode=sad350）。

协议来自《英文485调试助手0x41_20240314.doc》：
- 串口 8 数据位、无校验、1 停止位；
- 帧格式：设备 ID + 功能码 + 索引地址 + 数据长度 + 数据 + CRC 低字节 + CRC 高字节；
  CRC 为 CRC16-Modbus（初值 0xFFFF、多项式 0xA001），覆盖 CRC 前的全部字节；
- 0x41 读数据（状态 + X/Y/Z，均为大端 32 位）；
- 0x43 读数据（状态 + X/Y/Z，均为小端 32 位）；
- 0x45 读多轴数据（状态 + N 个轴 × 4 字节，大端，轴顺序 X、Y、Z、U、W；
  数据长度字节 = 4 + N×4）；
- 0x42 清零主界面指定轴数据（索引地址为轴字符 X/Y/Z/U/W，数据长度 0）。

可靠性设计：
- 下发组帧复用 data_codec.build_frame（crc16_modbus 小端），与“结构化帧”同一套现成转换；
- 应答严格校验设备 ID、功能码、索引地址、长度与 CRC，带残帧/噪声重同步；
- 通讯失败按配置重试；读取默认连续 N 次完全一致（stable_reads）才返回，防半帧/干扰跳变；
- 清零后默认回读坐标校验为 0，失败重试并给出回读值。
所有解析结果均为十进制数（int / float），字段名与操作名均为中文。
"""
from __future__ import annotations

import struct
import threading
import time
from dataclasses import dataclass
from typing import Any

from .carvera import crc16
from .data_codec import DataCodecError, build_frame
from .serial_ports import AUTO_VALUES, list_serial_ports


class Sad350Error(RuntimeError):
    """SAD350 光栅尺通讯/协议错误（消息面向用户，可直接展示）。"""


INDEX_MAIN = 0x64
READ_BIG = 0x41
CLEAR = 0x42
READ_LITTLE = 0x43
READ_MULTI = 0x45
AXES = ("X", "Y", "Z", "U", "W")
AXIS_CODES = {"X": 0x58, "Y": 0x59, "Z": 0x5A, "U": 0x55, "W": 0x57}

OP_READ_ALL_BIG = "读取全部坐标（0x41 大端）"
OP_READ_ALL_LITTLE = "读取全部坐标（0x43 小端）"
OP_READ_MULTI = "读取多轴坐标（0x45）"
OP_READ_X = "读取X轴坐标"
OP_READ_Y = "读取Y轴坐标"
OP_READ_Z = "读取Z轴坐标"
OP_READ_U = "读取U轴坐标"
OP_READ_W = "读取W轴坐标"
OP_READ_STATUS = "读取状态字"
OP_READ_STATUS_DECODED = "读取状态解码"
OP_READ_UNIT = "读取单位"
OP_READ_DIAMETER = "读取直径标志"
OP_READ_DECIMALS = "读取各轴小数位"
OP_CLEAR_X = "清零X轴"
OP_CLEAR_Y = "清零Y轴"
OP_CLEAR_Z = "清零Z轴"
OP_CLEAR_U = "清零U轴"
OP_CLEAR_W = "清零W轴"

#: 单值读取操作 → 轴名（X/Y/Z 走 0x41，U/W 走 0x45）
SAD350_SINGLE_READ_OPS: dict[str, str] = {
    OP_READ_X: "X",
    OP_READ_Y: "Y",
    OP_READ_Z: "Z",
    OP_READ_U: "U",
    OP_READ_W: "W",
}
#: 清零操作 → 轴名（0x42 的索引地址为轴字符）
SAD350_CLEAR_OPS: dict[str, str] = {
    OP_CLEAR_X: "X",
    OP_CLEAR_Y: "Y",
    OP_CLEAR_Z: "Z",
    OP_CLEAR_U: "U",
    OP_CLEAR_W: "W",
}
#: 协议支持的全部中文操作名（前后端操作下拉表按这份清单对齐）
SAD350_OPERATIONS: tuple[str, ...] = (
    OP_READ_ALL_BIG,
    OP_READ_ALL_LITTLE,
    OP_READ_MULTI,
    OP_READ_X,
    OP_READ_Y,
    OP_READ_Z,
    OP_READ_U,
    OP_READ_W,
    OP_READ_STATUS,
    OP_READ_STATUS_DECODED,
    OP_READ_UNIT,
    OP_READ_DIAMETER,
    OP_READ_DECIMALS,
    OP_CLEAR_X,
    OP_CLEAR_Y,
    OP_CLEAR_Z,
    OP_CLEAR_U,
    OP_CLEAR_W,
)

_STATUS_FIELD_KEYS = (
    "状态字", "单位", "直径",
    "X轴小数位", "Y轴小数位", "Z轴小数位", "U轴小数位", "W轴小数位",
)


def _int_value(value: Any, label: str, *, minimum: int | None = None) -> int:
    """把配置/操作参数转成十进制整数；非法值给出带字段名中文错误。"""
    if isinstance(value, bool):
        raise Sad350Error(f"{label}必须是整数：{value!r}")
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError) as exc:
        raise Sad350Error(f"{label}必须是整数：{value!r}") from exc
    if minimum is not None and number < minimum:
        raise Sad350Error(f"{label}不能小于 {minimum}：{number}")
    return number


def _bool_value(value: Any, label: str) -> bool:
    """把操作参数里的“是/否、true/false、1/0”统一成布尔值。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "是"}:
        return True
    if text in {"0", "false", "no", "n", "否"}:
        return False
    raise Sad350Error(f"“{label}”只能是是/否（true/false、1/0）：{value!r}")


def build_request(device_id: int, command: int, index: int, data: bytes = b"") -> bytes:
    """按文档组装一条 SAD350 请求帧；组帧与 CRC 复用 data_codec.build_frame。"""
    device_id = _int_value(device_id, "设备 ID")
    if not 0 <= device_id <= 252:
        raise Sad350Error(f"设备 ID 必须在 0~252 之间：{device_id}")
    if not 0 <= command <= 255 or not 0 <= index <= 255:
        raise Sad350Error("命令码/索引地址必须在 0~255 之间")
    if len(data) > 255:
        raise Sad350Error("数据长度不能超过 255 字节")
    fields: list[dict[str, Any]] = [
        {"type": "uint8", "value": device_id},
        {"type": "uint8", "value": command},
        {"type": "uint8", "value": index},
        {"type": "uint8", "value": len(data)},
    ]
    if data:
        fields.append({"type": "hex", "value": bytes(data).hex()})
    fields.append({
        "type": "checksum",
        "algorithm": "crc16_modbus",
        "from": 0,
        "byte_order": "little",
    })
    try:
        return build_frame({"fields": fields}, {})
    except DataCodecError as exc:
        raise Sad350Error(f"光栅尺请求帧组装失败：{exc}") from exc


def _valid_data_length(command: int, data_length: int) -> bool:
    """校验应答帧长度字节是否与命令匹配（0x41/0x43 固定 16；0x45 为 4+4×轴数）。"""
    if command in (READ_BIG, READ_LITTLE):
        return data_length == 16
    if command == READ_MULTI:
        return 8 <= data_length <= 4 + 4 * len(AXES) and (data_length - 4) % 4 == 0
    return False


def _status_fields(status: int) -> dict[str, int]:
    """按文档状态表解码 32 位状态字（十进制数值，中文键）。"""
    return {
        "状态字": int(status),
        "单位": int(status & 0x1),            # 0=毫米 1=英寸
        "直径": int((status >> 1) & 0x1),     # 0=X轴无直径 1=X轴直径
        "X轴小数位": int((status >> 8) & 0xF),
        "Y轴小数位": int((status >> 12) & 0xF),
        "Z轴小数位": int((status >> 16) & 0xF),
        "U轴小数位": int((status >> 20) & 0xF),
        "W轴小数位": int((status >> 24) & 0xF),
    }


def _display_value(raw: int, decimals: int) -> int | float:
    """按状态字的小数位数把原始坐标换算成显示值；小数位为 0 时仍是整数。"""
    if decimals <= 0:
        return int(raw)
    scaled = raw / (10 ** decimals)
    if scaled == 0:
        return 0.0
    return round(scaled, decimals)


def decode_payload(command: int, payload: bytes) -> tuple[tuple[int, tuple[int, ...]], dict[str, Any]]:
    """解析命令的数据段，返回 (稳定性比较键, 中文键结果字典)。

    结果字典全部是十进制数：状态字、单位、直径、各轴小数位、轴数、各轴坐标、
    以及按小数位换算的“显示值”（小数位为 0 时为 int）。
    """
    data = bytes(payload)
    if command in (READ_BIG, READ_LITTLE):
        if len(data) != 16:
            raise Sad350Error(f"0x{command:02X} 应答数据长度应为 16，实际 {len(data)}")
        order = ">" if command == READ_BIG else "<"
        status, x, y, z = struct.unpack(order + "Iiii", data)
        axes = AXES[:3]
        values = (int(x), int(y), int(z))
    elif command == READ_MULTI:
        if len(data) < 8 or (len(data) - 4) % 4 != 0:
            raise Sad350Error(f"0x45 应答数据长度不合法：{len(data)}（应为 4 + 4×轴数）")
        count = (len(data) - 4) // 4
        if count > len(AXES):
            raise Sad350Error(f"0x45 返回轴数 {count} 超过协议支持的最大 {len(AXES)} 轴")
        status = struct.unpack(">I", data[:4])[0]
        axes = AXES[:count]
        values = tuple(int(item) for item in struct.unpack(f">{count}i", data[4:]))
    else:
        raise Sad350Error(f"不支持解析的功能码：0x{command:02X}")

    fields: dict[str, Any] = _status_fields(status)
    fields["轴数"] = len(axes)
    for axis, raw in zip(axes, values):
        display = _display_value(raw, fields[f"{axis}轴小数位"])
        fields[f"{axis}轴坐标"] = display
        fields[f"{axis}轴原始值"] = raw
        fields[f"{axis}轴显示值"] = display  # 兼容旧字段名，与“轴坐标”同值
    return (int(status), values), fields


def parse_response(frame: bytes, device_id: int, command: int) -> dict[str, Any]:
    """校验并解析一条完整应答帧（测试与诊断可直接调用）。"""
    payload = split_frame(frame, device_id=device_id, command=command)
    return decode_payload(command, payload)[1]


def split_frame(frame: bytes, *, device_id: int, command: int) -> bytes:
    """校验应答帧头、长度与 CRC，返回数据段；失败抛 Sad350Error。"""
    raw = bytes(frame)
    if len(raw) < 6:
        raise Sad350Error(f"应答帧太短（{len(raw)} 字节）")
    if raw[0] != device_id:
        raise Sad350Error(f"应答设备 ID 不符：期望 {device_id}，实际 {raw[0]}")
    if raw[1] != command:
        raise Sad350Error(f"应答功能码不符：期望 0x{command:02X}，实际 0x{raw[1]:02X}")
    if raw[2] != INDEX_MAIN:
        raise Sad350Error(f"应答索引地址不符：期望 0x{INDEX_MAIN:02X}，实际 0x{raw[2]:02X}")
    data_length = raw[3]
    if not _valid_data_length(command, data_length):
        raise Sad350Error(f"0x{command:02X} 应答数据长度不合法：{data_length}")
    expected_length = 4 + data_length + 2
    if len(raw) != expected_length:
        raise Sad350Error(f"应答帧长度不符：期望 {expected_length} 字节，实际 {len(raw)} 字节")
    computed = crc16(raw[:-2], "modbus").to_bytes(2, "little")
    if raw[-2:] != computed:
        raise Sad350Error(
            f"CRC 校验失败：帧内 {raw[-2:].hex(' ').upper()}，计算 {computed.hex(' ').upper()}"
        )
    return raw[4:-2]


@dataclass(frozen=True)
class _RunOptions:
    """一次操作生效的超时/重试/稳定次数/回读/单值格式设置（动作参数可覆盖通讯配置）。"""

    timeout_s: float
    retries: int
    stable_reads: int
    clear_readback: bool
    frame_gap_s: float
    raw_value: bool


_DETECTED_PORT_CACHE: dict[tuple[int, int], str] = {}


def _sad350_port_sort_key(item: dict[str, str]) -> tuple[int, str]:
    text = f"{item.get('description', '')} {item.get('hwid', '')}".lower()
    if any(k in text for k in ("makera", "carvera")):
        rank = 2
    elif any(k in text for k in ("usb", "rs485", "ch340", "ch341", "ftdi", "cp210", "pl2303", "serial")):
        rank = 0
    else:
        rank = 1
    return rank, str(item.get("device") or "")


class Sad350Link:
    """SAD350 串口链路：打开串口、按帧收发、解析并执行全部中文操作。"""

    def __init__(self, config: dict[str, Any]):
        self.config = config or {}
        raw_port = str(self.config.get("serial_port", self.config.get("port", "COM3")) or "").strip()
        self.auto_port = raw_port.lower() in AUTO_VALUES
        self.port = "" if self.auto_port else raw_port
        self._detected_port: str | None = None
        self._reprobe_next = False
        self.baudrate = _int_value(self.config.get("baudrate", 9600), "波特率", minimum=1)
        raw_id = self.config.get("unit_id", self.config.get("device_id", 1))
        self.device_id = _int_value(raw_id, "光栅尺设备 ID")
        if not 0 <= self.device_id <= 252:
            raise Sad350Error(f"光栅尺设备 ID 必须在 0~252 之间：{self.device_id}")
        self.timeout_ms = _int_value(self.config.get("timeout_ms", 1500), "通讯超时（毫秒）", minimum=1)
        self.retries = _int_value(self.config.get("retries", 2), "失败重试次数", minimum=0)
        self.stable_reads = _int_value(self.config.get("stable_reads", 3), "稳定读取次数", minimum=1)
        raw_readback = self.config.get("clear_readback", True)
        self.clear_readback = _bool_value(raw_readback, "清零后回读校验")
        self.frame_gap_ms = _int_value(self.config.get("frame_gap_ms", 10), "帧间隔（毫秒）", minimum=0)
        read_mode = str(self.config.get("read_value_mode", "decimal") or "decimal").strip().lower()
        if read_mode not in {"decimal", "raw"}:
            raise Sad350Error(
                f"单值读取格式（read_value_mode）只能是 decimal（按状态字小数位显示）或 raw（原始整数）：{read_mode!r}"
            )
        self.read_value_mode = read_mode
        self.serial: Any = None
        self._lock = threading.RLock()

    # ---------- 串口连接 ----------

    def is_open(self) -> bool:
        """串口句柄是否仍处于打开状态。"""
        return self.serial is not None and bool(getattr(self.serial, "is_open", True))

    def open(self) -> None:
        """打开 8N1 串口；已打开时直接返回，失败抛出带排查提示的 Sad350Error（全程串行锁保护）。"""
        with self._lock:
            self._open_locked()

    def _open_locked(self, force_probe: bool = False) -> None:
        """内部打开串口实现（调用方须持有 self._lock）；auto 模式或配置口失效时扫描串口握手 SAD350。"""
        if self.is_open() and not force_probe:
            return
        if force_probe:
            self._close_locked()
        reprobe = self._reprobe_next
        self._reprobe_next = False
        try:
            import serial
        except ImportError as exc:
            raise Sad350Error("缺少 pyserial，请执行 uv sync --extra hardware") from exc
        open_kwargs = dict(
            baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1,
            timeout=0, write_timeout=self.timeout_ms / 1000,
        )
        if self.auto_port or reprobe:
            self._scan_sad350_locked(serial, open_kwargs)
            return
        if not self.port:
            raise Sad350Error("光栅尺串口号未配置，请在通讯配置里填写串口或填 auto 自动识别")
        try:
            self.serial = serial.Serial(port=self.port, **open_kwargs)
        except Exception as first_exc:
            self.serial = None
            try:
                self._scan_sad350_locked(serial, open_kwargs)
            except Sad350Error as scan_exc:
                text = str(first_exc)
                hint = "（串口可能被其他程序、手动控制或老化通道占用）" if (
                    "permission" in text.lower() or "access" in text.lower() or "拒绝" in text
                ) else ""
                raise Sad350Error(f"光栅尺串口 {self.port} 打开失败：{first_exc}{hint}；{scan_exc}") from first_exc

    def _scan_sad350_locked(self, serial_module: Any, open_kwargs: dict[str, Any]) -> None:
        """枚举本机串口发只读 0x41 握手，匹配设备 ID 与 CRC 的端口即锁定为当前光栅串口。"""
        ports = list_serial_ports()
        by_dev = {str(p.get("device") or "").strip(): p for p in ports if p.get("device")}
        candidates: list[str] = []

        def add(dev: str | None) -> None:
            text = str(dev or "").strip()
            if text and text in by_dev and all(d.upper() != text.upper() for d in candidates):
                candidates.append(text)

        add(self.port)
        add(_DETECTED_PORT_CACHE.get((self.baudrate, self.device_id)))
        for p in sorted(by_dev.values(), key=_sad350_port_sort_key):
            add(str(p["device"]).strip())
        if not candidates:
            raise Sad350Error("自动识别光栅尺串口失败：本机未检测到任何可用串口（请检查光栅尺 USB-RS485 是否已插上）")

        timeout_s = min(0.35, max(0.12, self.timeout_ms / 1000))
        frame_gap_s = max(self.frame_gap_ms / 1000, 0.01)
        frame = build_request(self.device_id, READ_BIG, INDEX_MAIN)
        errors: list[str] = []
        tried = candidates[:32]
        for dev in tried:
            handle = None
            try:
                handle = serial_module.Serial(port=dev, **open_kwargs)
                self.serial = handle
                self._flush_input()
                time.sleep(frame_gap_s)
                handle.write(frame)
                handle.flush()
                raw = self._read_frame(READ_BIG, timeout_s)
                split_frame(raw, device_id=self.device_id, command=READ_BIG)
                _DETECTED_PORT_CACHE[(self.baudrate, self.device_id)] = dev
                self._detected_port = dev
                self.port = dev
                return
            except Exception as exc:  # noqa: BLE001 - 非光栅口/占用/噪声统一跳过试下一个
                errors.append(f"{dev}（{str(exc)[:50]}）")
                if handle is not None:
                    try:
                        handle.close()
                    except Exception:
                        pass
                self.serial = None
        raise Sad350Error(
            f"自动识别光栅尺串口失败：候选 {len(tried)} 个串口均未收到设备 ID={self.device_id} 的合法 0x41 应答"
            f"（已试 {'、'.join(tried[:8])}；{'；'.join(errors[:2])}）"
        )

    def close(self) -> None:
        """关闭串口句柄；等待当前事务结束再关（可重入），重复关闭与关闭异常都忽略。"""
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        handle, self.serial = self.serial, None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _flush_input(self) -> None:
        """清空接收缓冲，避免上一条应答/回显混进本次读取。"""
        handle = self.serial
        if handle is None:
            return
        try:
            if hasattr(handle, "reset_input_buffer"):
                handle.reset_input_buffer()
        except Exception:
            self.close()

    def _drain_input(self) -> None:
        """非阻塞读走当前缓冲里的残留字节（清零命令可能带回显或应答）。"""
        handle = self.serial
        if handle is None:
            return
        for _ in range(8):
            try:
                chunk = handle.read(64)
            except Exception:
                break
            if not chunk:
                break

    # ---------- 参数解析 ----------

    def _resolve_options(self, options: dict[str, Any] | None) -> _RunOptions:
        """合并通讯配置与动作级中文参数（稳定次数、超时毫秒、重试次数、回读校验）。"""
        values = options or {}

        def pick_int(key: str, fallback: int, minimum: int) -> int:
            raw = values.get(key)
            if raw in (None, ""):
                return fallback
            return _int_value(raw, f"操作参数“{key}”", minimum=minimum)

        timeout_ms = pick_int("超时毫秒", self.timeout_ms, 1)
        retries = pick_int("重试次数", self.retries, 0)
        stable_reads = pick_int("稳定次数", self.stable_reads, 1)
        clear_readback = self.clear_readback
        raw_readback = values.get("回读校验")
        if raw_readback not in (None, ""):
            clear_readback = _bool_value(raw_readback, "操作参数“回读校验”")
        raw_mode = values.get("数值格式")
        if raw_mode in (None, ""):
            raw_value = self.read_value_mode == "raw"
        else:
            mode_text = str(raw_mode).strip().lower()
            if mode_text in {"decimal", "小数显示", "小数", "float"}:
                raw_value = False
            elif mode_text in {"raw", "原始整数", "原始", "int"}:
                raw_value = True
            else:
                raise Sad350Error(
                    f"操作参数“数值格式”只能是小数显示（decimal）或原始整数（raw）：{raw_mode!r}"
                )
        return _RunOptions(
            timeout_s=timeout_ms / 1000,
            retries=retries,
            stable_reads=stable_reads,
            clear_readback=clear_readback,
            frame_gap_s=self.frame_gap_ms / 1000,
            raw_value=raw_value,
        )

    # ---------- 帧收发 ----------

    def _read_frame(self, command: int, timeout_s: float) -> bytes:
        """按长度字节读取一条完整应答帧，跳过噪声并核对 CRC；超时抛 Sad350Error。"""
        deadline = time.monotonic() + timeout_s
        buffer = bytearray()
        last_crc_error = ""
        header = bytes((self.device_id, command, INDEX_MAIN))
        while time.monotonic() < deadline:
            handle = self.serial
            if handle is None:
                raise Sad350Error("光栅尺串口已断开")
            try:
                chunk = handle.read(64)
            except Exception as exc:
                raise Sad350Error(f"光栅尺串口读取失败：{exc}") from exc
            if chunk:
                buffer.extend(chunk)
            if not buffer:
                time.sleep(0.002)
                continue
            while True:
                if len(buffer) >= len(header):
                    position = bytes(buffer).find(header)
                    if position < 0:
                        # 只保留末尾可能组成帧头的 2 个字节
                        if len(buffer) > 2:
                            del buffer[:-2]
                        break
                    if position > 0:
                        del buffer[:position]
                else:
                    break
                if len(buffer) < 4:
                    break
                data_length = buffer[3]
                if not _valid_data_length(command, data_length):
                    del buffer[0]
                    continue
                total = 4 + data_length + 2
                if len(buffer) < total:
                    break
                candidate = bytes(buffer[:total])
                computed = crc16(candidate[:-2], "modbus").to_bytes(2, "little")
                if candidate[-2:] == computed:
                    return candidate
                last_crc_error = (
                    f"CRC 校验失败（帧内 {candidate[-2:].hex(' ').upper()}，"
                    f"计算 {computed.hex(' ').upper()}）"
                )
                del buffer[0]
        detail = f"；{last_crc_error}" if last_crc_error else ""
        received = f"；已收到 {bytes(buffer).hex(' ').upper()}" if buffer else ""
        raise Sad350Error(
            f"等待 0x{command:02X} 应答超时（{int(timeout_s * 1000)} ms）{detail}{received}"
        )

    def _request(self, command: int, opts: _RunOptions, label: str) -> bytes:
        """发送一条读命令并返回已通过校验的数据段；失败按 opts.retries 重试。"""
        frame = build_request(self.device_id, command, INDEX_MAIN)
        last_error: Any = None
        for attempt in range(opts.retries + 1):
            try:
                self._open_locked()
                self._flush_input()
                if opts.frame_gap_s > 0:
                    time.sleep(opts.frame_gap_s)
                handle = self.serial
                if handle is None:
                    raise OSError("串口未打开")
                handle.write(frame)
                handle.flush()
                raw = self._read_frame(command, opts.timeout_s)
                return split_frame(raw, device_id=self.device_id, command=command)
            except (OSError, Sad350Error) as exc:
                last_error = exc
                # 仅真实串口 I/O 故障（或句柄已失效）才关闭重开；纯超时/CRC/残帧只清接收缓冲，
                # 避免 USB-RS485 每次超时就重开串口触发 DTR 抖动、被误判成光栅断联
                io_cause = exc if isinstance(exc, OSError) else getattr(exc, "__cause__", None)
                if isinstance(io_cause, OSError) or not self.is_open():
                    self._close_locked()
                else:
                    self._flush_input()
                if attempt < opts.retries:
                    if self.auto_port or self._detected_port is not None:
                        self._close_locked()
                        self._reprobe_next = True
                    time.sleep(min(0.2, max(opts.frame_gap_s, 0.02)))
        raise Sad350Error(f"光栅尺{label}失败（已重试 {opts.retries} 次）：{last_error}")

    def _send_only(self, command: int, index: int, opts: _RunOptions, label: str) -> None:
        """发送一条无应答数据的命令（0x42 清零）；写失败按 opts.retries 重试。"""
        frame = build_request(self.device_id, command, index)
        last_error: Any = None
        for attempt in range(opts.retries + 1):
            try:
                self._open_locked()
                self._flush_input()
                if opts.frame_gap_s > 0:
                    time.sleep(opts.frame_gap_s)
                handle = self.serial
                if handle is None:
                    raise OSError("串口未打开")
                handle.write(frame)
                handle.flush()
                if opts.frame_gap_s > 0:
                    time.sleep(opts.frame_gap_s)
                self._drain_input()
                return
            except (OSError, Sad350Error) as exc:
                last_error = exc
                io_cause = exc if isinstance(exc, OSError) else getattr(exc, "__cause__", None)
                if isinstance(io_cause, OSError) or not self.is_open():
                    self._close_locked()
                if attempt < opts.retries:
                    time.sleep(min(0.2, max(opts.frame_gap_s, 0.02)))
        raise Sad350Error(f"光栅尺{label}失败（已重试 {opts.retries} 次）：{last_error}")

    # ---------- 读取/稳定性/清零 ----------

    def _stable_reading(
        self, command: int, opts: _RunOptions, label: str, *, stable_axis: str | None = None
    ) -> tuple[Any, dict[str, Any]]:
        """读取一条有效应答；连续 opts.stable_reads 次目标值完全一致才返回，否则重读并在上限时失败。

        指定 stable_axis（单轴读取/单轴清零回读）时只比较该轴原始值与其小数位（X 轴附带单位/直径位），
        不比较未接尺的悬空 Y/Z 通道原始值，避免其他通道跳动拖垮 X 轴稳定判定。
        """
        needed = max(1, opts.stable_reads)
        if needed == 1:
            payload = self._request(command, opts, label)
            return decode_payload(command, payload)
        target_key: Any = None
        target_fields: dict[str, Any] | None = None
        consecutive = 0
        max_attempts = needed * 3 + opts.retries
        for _ in range(max_attempts):
            payload = self._request(command, opts, label)
            key, fields = decode_payload(command, payload)
            if stable_axis:
                raw_key = f"{stable_axis}轴原始值"
                if raw_key not in fields:
                    raise Sad350Error(f"设备只返回 {fields.get('轴数', 0)} 个轴，不包含{stable_axis}轴")
                if stable_axis == "X":
                    key = (fields[raw_key], fields["X轴小数位"], fields["单位"], fields["直径"])
                else:
                    key = (fields[raw_key], fields[f"{stable_axis}轴小数位"])
            if target_key is not None and key == target_key:
                consecutive += 1
                target_fields = fields
            else:
                target_key, target_fields, consecutive = key, fields, 1
            if consecutive >= needed:
                return key, fields
        raise Sad350Error(
            f"光栅尺{label}连续 {needed} 次读数不一致（最后一次：{target_fields}），数据不稳定"
        )

    def _clear_axis(self, axis: str, opts: _RunOptions) -> dict[str, int]:
        """发送 0x42 清零指定轴，默认回读该轴坐标为 0 才算成功，失败重试。"""
        attempts = opts.retries + 1
        last_error = ""
        for attempt in range(1, attempts + 1):
            try:
                self._send_only(CLEAR, AXIS_CODES[axis], opts, f"清零{axis}轴")
                if not opts.clear_readback:
                    return {"清零成功": 1, "回读校验": 0, "尝试次数": attempt}
                command = READ_MULTI if axis in ("U", "W") else READ_BIG
                _, fields = self._stable_reading(command, opts, f"清零{axis}轴回读", stable_axis=axis)
                raw_key = f"{axis}轴原始值"
                if raw_key not in fields:
                    raise Sad350Error(
                        f"回读应答只有 {fields.get('轴数', 0)} 个轴，无法校验{axis}轴是否清零"
                    )
                value = fields[raw_key]
                if value == 0:
                    return {
                        "清零成功": 1,
                        "回读校验": 1,
                        "回读坐标": fields[f"{axis}轴坐标"] if not opts.raw_value else 0,
                        "尝试次数": attempt,
                    }
                last_error = f"回读{axis}轴坐标={fields[f'{axis}轴坐标']}（不为 0）"
            except Sad350Error as exc:
                last_error = str(exc)
            if attempt < attempts:
                time.sleep(min(0.2, max(opts.frame_gap_s, 0.02)))
        raise Sad350Error(f"清零{axis}轴失败（已尝试 {attempts} 次）：{last_error}")

    def probe(self) -> dict[str, Any]:
        """测试连接用：按配置的稳定次数读取一次 0x41 坐标并返回解析结果（串行锁保护）。"""
        with self._lock:
            opts = self._resolve_options({})
            try:
                _, fields = self._stable_reading(READ_BIG, opts, "测试连接读取坐标")
            except Sad350Error:
                self._close_locked()
                raise
            return fields

    def run(self, operation: str, options: dict[str, Any] | None = None) -> Any:
        """执行一条中文光栅尺操作，返回十进制数值或中文键结果字典（整段事务串行锁，防多线程串口交错）。"""
        with self._lock:
            return self._run_locked(operation, options)

    def _run_locked(self, operation: str, options: dict[str, Any] | None = None) -> Any:
        """run 的无锁内部实现（调用方须持有 self._lock）。"""
        opts = self._resolve_options(options)
        try:
            if operation in (OP_READ_ALL_BIG, OP_READ_ALL_LITTLE, OP_READ_MULTI):
                command = {
                    OP_READ_ALL_BIG: READ_BIG,
                    OP_READ_ALL_LITTLE: READ_LITTLE,
                    OP_READ_MULTI: READ_MULTI,
                }[operation]
                return self._stable_reading(command, opts, operation)[1]
            if operation in SAD350_SINGLE_READ_OPS:
                axis = SAD350_SINGLE_READ_OPS[operation]
                command = READ_MULTI if axis in ("U", "W") else READ_BIG
                _, fields = self._stable_reading(command, opts, operation, stable_axis=axis)
                raw_key = f"{axis}轴原始值"
                if raw_key not in fields:
                    raise Sad350Error(
                        f"设备只返回 {fields.get('轴数', 0)} 个轴，不包含{axis}轴"
                    )
                return fields[raw_key] if opts.raw_value else fields[f"{axis}轴坐标"]
            if operation == OP_READ_STATUS:
                return self._stable_reading(READ_BIG, opts, operation)[1]["状态字"]
            if operation == OP_READ_STATUS_DECODED:
                fields = self._stable_reading(READ_BIG, opts, operation)[1]
                return {key: fields[key] for key in _STATUS_FIELD_KEYS}
            if operation == OP_READ_UNIT:
                return self._stable_reading(READ_BIG, opts, operation)[1]["单位"]
            if operation == OP_READ_DIAMETER:
                return self._stable_reading(READ_BIG, opts, operation)[1]["直径"]
            if operation == OP_READ_DECIMALS:
                fields = self._stable_reading(READ_BIG, opts, operation)[1]
                return {key: fields[key] for key in _STATUS_FIELD_KEYS if key.endswith("轴小数位")}
            if operation in SAD350_CLEAR_OPS:
                return self._clear_axis(SAD350_CLEAR_OPS[operation], opts)
            raise Sad350Error(f"不支持的光栅尺操作：{operation}")
        except Sad350Error:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一包装成可展示的中文错误
            raise Sad350Error(f"光栅尺{operation}失败：{exc}") from exc
