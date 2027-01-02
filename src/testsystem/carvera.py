"""Carvera/Makera 设备通讯规约核心：帧编解码、状态/诊断解析与设备仿真。

依据《Carvera-Controller 通讯规约设计》（V0.16，Makera-01-1000000002）实现：

- 帧结构（上下行同构）：``[帧头 0x8668][数据长度 2B][报文类型 1B][数据内容][CRC16 2B][帧尾 0x55AA]``，
  数据长度 = 报文类型 + 数据内容 + CRC16 的总长度；CRC16 覆盖“数据长度+报文类型+数据内容”。
- 下行报文类型：0xA1 单字节指令（? / 0x18 / ! / ~）、0xA2 多字节指令与 G 代码、0xB0-0xB7 文件传输。
- 上行报文类型：0x81 状态查询响应、0x82 诊断查询响应、0x83/0x84/0x85 目录与配网信息、
  0x90 MDI 普通信息、0x91 告警信息、0xB0-0xB7 文件传输、0x71 固件版本上送。

与固件源码（CarveraFirmware-1.0.9）逐项对照后确认、联机（2026-12-04，USB 串口 COM5，
固件 v1.0.9-serfix）实测过的实现细节（规约文档里没写或与固件不一致的地方）：

- CRC16 为 XMODEM 变体（0x1021 / 初值 0），长度与 CRC 均为 big-endian；
- G/M 代码行：模块可能先打印若干 0x90 信息帧，分发器最后统一补一行 ``ok``/``error``，
  所以要等到终帧才算指令结束；``!``/``~``/``time <ts>``/未锁定时的 ``$X`` 没有任何应答；
- 目录项（每条以 \\r\\n 结尾）会多条攒进同一个 0x83 帧，名称里的空格被替换成 0x01；
- 文件传输：``download``/``upload`` 之后设备不发 0xB0，而是 0xB1（MD5）↔ 0xB2（摘要）握手，
  数据帧序号从 1 开始，下载帧长由设备决定（串口 128、WiFi 8192）；
- ``config-get sd <key>`` 应答为 ``sd: <key> is set to <value>``，不是 ``key = value``。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

FRAME_HEADER = b"\x86\x68"
FRAME_TAIL = b"\x55\xAA"
# 多字节字段字节序（长度与 CRC16），待完整规约附录核对
FRAME_BYTE_ORDER = "big"

# 文件传输默认帧长度（规约 2.2 节注 1）：WiFi 通道 8192、USB 串口通道 128
DEFAULT_FRAME_SIZE_WIFI = 8192
DEFAULT_FRAME_SIZE_USB = 128

# 下行报文类型（Controller → 设备）
PTYPE_CTRL_SINGLE = 0xA1  # 单字节状态查询类控制指令
PTYPE_CTRL_MULTI = 0xA2  # 多字节控制指令或 G 代码
# 文件传输（上下行共用类型值；握手流程见 CarveraProtocol._download_file/_upload_file）
PTYPE_FILE_START = 0xB0
PTYPE_FILE_MD5 = 0xB1
PTYPE_FILE_VIEW = 0xB2
PTYPE_FILE_DATA = 0xB3
PTYPE_FILE_END = 0xB4
PTYPE_FILE_CAN = 0xB5
PTYPE_FILE_RETRY = 0xB6
PTYPE_FILE_QUERY = 0xB7

# 上行报文类型（设备 → Controller）
PTYPE_FIRM_VER = 0x71  # LPC1768 上送固件版本号
PTYPE_STATUS_RES = 0x81  # 状态查询响应（? 指令）
PTYPE_DIAG_RES = 0x82  # 诊断查询响应（diagnose 指令）
PTYPE_LOAD_INFO = 0x83  # 目录/WiFi 列表信息
PTYPE_LOAD_FINISH = 0x84  # 目录/WiFi 列表结束
PTYPE_LOAD_ERROR = 0x85  # 目录/WiFi 列表错误
PTYPE_NORMAL_INFO = 0x90  # MDI 窗口显示的普通信息
PTYPE_ALARM_INFO = 0x91  # 需要弹窗提醒的告警信息

#: 报文类型 → 中文名（手动控制页“下发指令”的帧解析展示、通讯日志用）
FRAME_TYPE_NAMES = {
    PTYPE_FIRM_VER: "固件版本",
    PTYPE_STATUS_RES: "状态响应",
    PTYPE_DIAG_RES: "诊断响应",
    PTYPE_LOAD_INFO: "信息行",
    PTYPE_LOAD_FINISH: "收集结束",
    PTYPE_LOAD_ERROR: "错误",
    PTYPE_NORMAL_INFO: "普通信息",
    PTYPE_ALARM_INFO: "告警",
    PTYPE_CTRL_SINGLE: "单字节指令",
    PTYPE_CTRL_MULTI: "多字节指令",
    PTYPE_FILE_START: "传输开始",
    PTYPE_FILE_MD5: "文件 MD5",
    PTYPE_FILE_VIEW: "文件摘要",
    PTYPE_FILE_DATA: "数据帧",
    PTYPE_FILE_END: "传输结束",
    PTYPE_FILE_CAN: "传输取消",
    PTYPE_FILE_RETRY: "重传请求",
    PTYPE_FILE_QUERY: "加工文件查询",
}


def frame_type_name(msg_type: int) -> str:
    """报文类型的中文名；未登记的类型显示成 ``未知(0x..)``。"""
    return FRAME_TYPE_NAMES.get(msg_type, f"未知(0x{msg_type:02X})")


# 单字节指令（0xA1）：状态查询 ?、急停 0x18、Hold !、解除 Hold ~
CMD_STATUS = "?"
CMD_ESTOP = "\x18"
CMD_HOLD = "!"
CMD_RESUME_HOLD = "~"
SINGLE_BYTE_COMMANDS = {CMD_STATUS, CMD_ESTOP, CMD_HOLD, CMD_RESUME_HOLD}

# 固件交给 Player 模块处理的控制台指令：HALT 状态下整组被忽略（不应答）
PLAYER_COMMANDS = {"play", "progress", "abort", "suspend", "resume", "goto", "buffer", "upload", "download"}

# 机器运行状态（规约 3.3 节第 1 字段）
MACHINE_STATES = ("Idle", "Run", "Sleep", "Pause", "Wait", "Tool", "Alarm", "Home", "Hold")

# ---- 通讯调试日志：内存环形缓冲，通讯配置页“通讯日志”面板读取 ----

COMM_LOG: deque = deque(maxlen=500)

#: 硬件交互日志（标准 logging）：testsystem 根记录器的子记录器，跟着 configure_logging 装的
#: 控制台 + 轮转文件（<数据目录>/logs/testsystem.log）走，两处同时输出。
HARDWARE_LOGGER = logging.getLogger("testsystem.hardware")

#: 通讯日志方向 → 标准日志级别：EVT 事件（连接、指令操作、传输起止）INFO、ERR 错误 WARNING
#: 默认 log.level=info 就能在控制台和日志文件里看到；TX/RX 帧级收发是 DEBUG——
#: 状态轮询每 2 秒一问一答，按 INFO 放行会把控制台和日志刷满，要逐帧排障时把 log.level 配成 debug。
_COMM_LOG_LEVELS = {
    "TX": logging.DEBUG,
    "RX": logging.DEBUG,
    "EVT": logging.INFO,
    "ERR": logging.WARNING,
}


def log_comm(direction: str, summary: str, detail: str = "") -> None:
    """追加一条通讯调试日志（TX 发送 / RX 接收 / EVT 事件 / ERR 错误），供联机排障查看。

    同时写进标准日志记录器 ``testsystem.hardware``：由 config.configure_logging 装到根记录器上的
    控制台与轮转文件处理器各输出一份——控制台直接可见，日志文件按标准格式落盘留存。
    """
    COMM_LOG.append({
        "time": time.strftime("%H:%M:%S"),
        "direction": direction,
        "summary": summary,
        "detail": detail,
    })
    message = f"{summary} | {detail}" if detail else summary
    HARDWARE_LOGGER.log(_COMM_LOG_LEVELS.get(direction, logging.INFO), "%s", message)


def _build_crc16_table(poly: int, reflected: bool) -> list[int]:
    """生成查表法 CRC16 表（规约要求查表法以减小单片机开销，此处同样在模块加载时生成）。"""
    table = []
    for byte in range(256):
        if reflected:
            value = byte
            for _ in range(8):
                value = (value >> 1) ^ poly if value & 1 else value >> 1
        else:
            value = byte << 8
            for _ in range(8):
                value = ((value << 1) ^ poly) & 0xFFFF if value & 0x8000 else (value << 1) & 0xFFFF
        table.append(value)
    return table


_CRC16_TABLES = {
    "msb": _build_crc16_table(0x1021, False),
    "lsb": _build_crc16_table(0xA001, True),
}

# CRC16 变体：名称 → (查表, 初值)。已联机核对设备固件（1.0.9）实际使用 XMODEM
CRC16_VARIANTS = {
    "modbus": ("lsb", 0xFFFF),
    "ccitt-false": ("msb", 0xFFFF),
    "xmodem": ("msb", 0x0000),
    "arc": ("lsb", 0x0000),
}


def crc16(data: bytes, variant: str = "xmodem") -> int:
    """查表法计算帧 CRC16（覆盖 数据长度+报文类型+数据内容）。

    已联机核对（固件 1.0.9，USB 串口通道）：设备使用 XMODEM 变体（多项式 0x1021、
    初值 0），其余变体保留以兼容其他固件。
    """
    try:
        table_name, value = CRC16_VARIANTS[variant]
    except KeyError:
        raise ValueError(f"不支持的 CRC16 变体：{variant}") from None
    table = _CRC16_TABLES[table_name]
    for byte in data:
        if table_name == "msb":
            value = ((value << 8) & 0xFFFF) ^ table[((value >> 8) ^ byte) & 0xFF]
        else:
            value = (value >> 8) ^ table[(value ^ byte) & 0xFF]
    return value


@dataclass
class CarveraFrame:
    """一帧已解析的报文：类型 + 数据内容（负载为文本时经 ``text`` 取用）。"""

    type: int
    payload: bytes = b""

    @property
    def text(self) -> str:
        """负载按 UTF-8 解码为文本并去除首尾空白。"""
        return self.payload.decode("utf-8", errors="replace").strip()


def pack_frame(msg_type: int, payload: bytes = b"", variant: str = "xmodem") -> bytes:
    """按规约组帧：帧头 + 长度 + 类型 + 数据 + CRC16 + 帧尾。"""
    length = 1 + len(payload) + 2
    body = length.to_bytes(2, FRAME_BYTE_ORDER) + bytes([msg_type]) + payload
    return FRAME_HEADER + body + crc16(body, variant).to_bytes(2, FRAME_BYTE_ORDER) + FRAME_TAIL


_ARG_ESCAPE_PAIRS = ((" ", "\x01"), ("?", "\x02"), ("*", "\x03"), ("!", "\x04"), ("~", "\x05"))
_SENSITIVE_KEY_RE = re.compile(r"(password|passwd|token|secret|enroll_code|api_key)", re.I)


def escape_arg(text: str, *, path: bool = False) -> str:
    """编码命令参数：空格→0x01、?→0x02、*→0x03、!→0x04、~→0x05（与固件 shift_parameter 互逆）。

    path=True 时先把 Windows 反斜杠归一成 /；WiFi 密码/SSID 不要开 path，保留合法反斜杠。
    """
    value = str(text)
    if path:
        value = value.replace("\\", "/")
    for plain, code in _ARG_ESCAPE_PAIRS:
        value = value.replace(plain, code)
    return value


def unescape_arg(text: str) -> str:
    """把 0x01~0x05 控制码还原为 空格/?/*/!/~（设备目录项、SSID 与 shift_parameter 同款编码）。"""
    value = str(text)
    for plain, code in _ARG_ESCAPE_PAIRS:
        value = value.replace(code, plain)
    return value


def shift_param(params: str) -> tuple[str, str]:
    """对齐固件 shift_parameter：取第一个空格前的词并还原 0x01~0x05，返回（首词, 剩余串）。"""
    text = str(params)
    idx = text.find(" ")
    if idx < 0:
        return unescape_arg(text), ""
    return unescape_arg(text[:idx]), text[idx + 1:]


def redact_command(text: str) -> str:
    """通讯日志展示用脱敏：wlan 密码替换为 ***（兼容“指令 wlan …”等前缀）；0x01 显示为字面 \\x01。"""
    raw = str(text)
    match = re.search(r"\bwlan(?=\s|$)", raw, re.IGNORECASE)
    if match:
        prefix = raw[:match.start()]
        tokens = [token for token in raw[match.end():].strip().split(" ") if token]
        plain_count = 0
        for i, token in enumerate(tokens):
            if token.startswith("-"):
                continue
            plain_count += 1
            if plain_count == 2:
                tokens[i] = "***"
        suffix = (" " + " ".join(tokens)) if tokens else ""
        raw = f"{prefix}wlan{suffix}"
    return raw.replace("\x01", "\\x01")


def redact_params(params: dict[str, Any]) -> dict[str, Any]:
    """返回脱敏后的参数字典副本（password/token/secret 等值置 ***），不修改传入字典。"""
    out: dict[str, Any] = {}
    for key, value in params.items():
        if _SENSITIVE_KEY_RE.search(str(key)):
            out[key] = "***" if value not in (None, "") else value
        elif isinstance(value, dict):
            out[key] = redact_params(value)
        else:
            out[key] = value
    return out


class FrameError(ValueError):
    """帧解析失败（CRC/帧尾校验不通过），FrameParser 内部吞掉并重新同步，不向外抛。"""


def parse_hex_bytes(text: str) -> bytes:
    """把用户粘贴的 HEX 文本转成字节：允许空格、逗号、换行与 0x 前缀。"""
    if not isinstance(text, str) or not text.strip():
        raise FrameError("请输入帧数据（十六进制）")
    tokens = [token for token in re.split(r"[\s,;]+", text.strip()) if token]
    cleaned = "".join(token[2:] if token.lower().startswith("0x") else token for token in tokens)
    if not cleaned:
        raise FrameError("请输入帧数据（十六进制）")
    if len(cleaned) % 2:
        raise FrameError("HEX 字符个数必须是偶数（每个字节两位）")
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        raise FrameError("包含非十六进制字符（只允许 0-9 / A-F）") from None


def parse_frame(raw: bytes, variant: str = "xmodem") -> CarveraFrame:
    """解析一帧完整报文并校验帧头/长度/帧尾/CRC16；不合法抛 FrameError（中文原因）。"""
    if len(raw) < 7:
        raise FrameError(f"帧太短：至少需要 7 字节，实际 {len(raw)} 字节")
    if raw[:2] != FRAME_HEADER:
        raise FrameError("帧头不正确：应以 86 68 开头")
    length = int.from_bytes(raw[2:4], FRAME_BYTE_ORDER)
    total = 2 + 2 + length + 2
    if length < 3 or length > FrameParser.MAX_FRAME_LENGTH:
        raise FrameError(f"长度字段不合法：{length}（至少 3，至多 {FrameParser.MAX_FRAME_LENGTH}）")
    if len(raw) != total:
        raise FrameError(f"帧长度不符：长度字段 {length} 表示共 {total} 字节，实际 {len(raw)} 字节")
    if raw[-2:] != FRAME_TAIL:
        raise FrameError("帧尾不正确：应以 55 AA 结尾")
    expected = crc16(raw[2:total - 4], variant)
    actual = int.from_bytes(raw[total - 4:total - 2], FRAME_BYTE_ORDER)
    if expected != actual:
        raise FrameError(f"CRC16 校验失败：按 {variant} 变体应为 {expected:04X}，帧里是 {actual:04X}")
    return CarveraFrame(type=raw[4], payload=raw[5:total - 4])


class FrameParser:
    """流式帧解析器：串口/TCP 字节流喂入，吐出完整帧；坏帧自动重新同步。

    处理粘包/拆包：不足一帧时缓存等待，CRC 或帧尾错误时丢弃帧头逐字节重扫。
    """

    def __init__(self, variant: str = "xmodem") -> None:
        """校验并保存 CRC16 变体，初始化接收缓冲与丢帧计数。"""
        if variant not in CRC16_VARIANTS:
            raise ValueError(f"不支持的 CRC16 变体：{variant}")
        self.variant = variant
        self._buffer = bytearray()
        # 因 CRC/帧尾/长度校验失败被丢弃的帧数（联机排障时判断变体是否选对）
        self.dropped = 0

    def feed(self, data: bytes) -> list[CarveraFrame]:
        """喂入一段字节流，返回解析出的完整帧列表（坏帧丢弃并计入 dropped）。"""
        self._buffer.extend(data)
        frames = []
        while True:
            try:
                frame = self._extract()
            except FrameError:
                self.dropped += 1
                continue
            if frame is None:
                break
            frames.append(frame)
        return frames

    #: 长度字段上限：数据内容最大 8192 字节，再加报文类型与 CRC16 字段及规约余量
    MAX_FRAME_LENGTH = 8192 + 16

    def _extract(self) -> CarveraFrame | None:
        """从缓冲区尝试取出一帧；数据不足返回 None，校验失败抛 FrameError。

        校验失败（长度非法/帧尾/CRC 不符）时只丢弃帧头 2 字节再重新找帧头，
        保证每次失败缓冲区都至少前进 2 字节（feed 循环必然终止），
        且坏帧后面紧跟的有效帧不会被整段吞掉。
        """
        start = self._buffer.find(FRAME_HEADER)
        if start < 0:
            # 保留可能是帧头前一个 0x86 的字节，其余丢弃
            self._buffer = self._buffer[-1:] if self._buffer.endswith(b"\x86") else bytearray()
            return None
        if start:
            del self._buffer[:start]
        if len(self._buffer) < 4:
            return None
        length = int.from_bytes(self._buffer[2:4], FRAME_BYTE_ORDER)
        total = 2 + 2 + length + 2
        if length < 3 or length > self.MAX_FRAME_LENGTH:
            del self._buffer[:2]
            raise FrameError("数据长度非法")
        if len(self._buffer) < total:
            return None
        raw = bytes(self._buffer[:total])
        if raw[total - 2:] != FRAME_TAIL:
            del self._buffer[:2]
            raise FrameError("帧尾校验失败")
        if crc16(raw[2:total - 4], self.variant) != int.from_bytes(raw[total - 4:total - 2], FRAME_BYTE_ORDER):
            del self._buffer[:2]
            raise FrameError("CRC16 校验失败")
        del self._buffer[:total]
        return CarveraFrame(type=raw[4], payload=raw[5:total - 4])


def _numbers(text: str) -> list[Any]:
    """把逗号分隔字段解析为数值列表（整数值给 int，其余 float，无法解析保留字符串）。"""
    values = []
    for part in text.split(","):
        part = part.strip()
        try:
            values.append(int(part))
        except ValueError:
            try:
                values.append(float(part))
            except ValueError:
                values.append(part)
    return values


def _pick(values: list[Any], names: list[str]) -> dict[str, Any]:
    """按位置把数值列表映射为具名字段；字段数量不足时缺失项补 None。"""
    return {name: values[index] if index < len(values) else None for index, name in enumerate(names)}


def parse_status(text: str) -> dict[str, Any]:
    """解析状态查询响应（规约 3.3）：``<Idle|MPos:...|WPos:...|...>`` → 结构化字典。

    字段随固件版本增减，未识别的字段保留在 ``extra`` 中；``raw`` 保留原始字符串。
    """
    content = text.strip()
    if content.startswith("<") and content.endswith(">"):
        content = content[1:-1]
    segments = [segment for segment in content.split("|") if segment]
    result: dict[str, Any] = {"state": segments[0].strip() if segments else "", "raw": text.strip()}
    extra: dict[str, Any] = {}
    for segment in segments[1:]:
        key, sep, value = segment.partition(":")
        if not sep:
            continue
        key = key.strip()
        values = _numbers(value)
        if key == "MPos":
            result["mpos"] = values
        elif key == "WPos":
            result["wpos"] = values
        elif key == "F":
            # 旧固件可能只上报部分字段（如 F:0.0），缺失项补 None 而不是抛 IndexError
            result["feed"] = _pick(values, ["current", "target", "override"])
        elif key == "S":
            names = ["current", "target", "override", "dust_on", "temp", "cabinet_temp",
                     "auto_blow", "auto_bed_clean", "auto_ext_out", "static_remove"]
            result["spindle"] = dict(zip(names, values))
        elif key == "T":
            tool = {"number": values[0], "tlo": values[1] if len(values) > 1 else None}
            if len(values) > 2:  # 手动换刀/待换刀机型第 3 个参数为下一把（或待确认）刀号
                tool["next_number"] = values[2]
            if len(values) > 3:  # A1S v0.0.13 手动换刀待确认状态第 4 个参数为动作码
                tool["next_action"] = values[3]
            result["tool"] = tool
        elif key == "W":
            result["probe_voltage"] = values[0]
        elif key == "L":
            names = ["mode", "on", "test", "power", "override"]
            result["laser"] = dict(zip(names, values))
        elif key == "P":
            # 第 3 个值：规约 V0.16 为剩余时间；Carvera 固件 1.0.9 给的是已用时间（elapsed_secs）
            result["progress"] = _pick(values, ["line", "percent", "remaining_s"])
        elif key == "A":
            result["atc"] = values[0]
        elif key == "O":
            result["leveling_offset"] = values[0]
        elif key == "H":
            result["halt_reason"] = values[0]
        elif key == "C":
            names = ["machine_code", "factory_code", "inch", "absolute"]
            result["config"] = dict(zip(names, values))
        elif key == "OTA":
            result["ota"] = {"state": values[0], "progress": values[1] if len(values) > 1 else None}
        elif key == "E":
            names = ["file_transfer", "timelapse_auto", "timelapse_recording", "tf_used_mb", "tf_total_mb"]
            result["ext"] = dict(zip(names, values))
        else:
            extra[key] = values
    if extra:
        result["extra"] = extra
    return result


def parse_diag(text: str) -> dict[str, Any]:
    """解析诊断查询响应（规约 3.4）：``{S:...|L:...|...|RSSI:-37}`` → 结构化字典。"""
    content = text.strip()
    if content.startswith("{") and content.endswith("}"):
        content = content[1:-1]
    result: dict[str, Any] = {"raw": text.strip()}
    extra: dict[str, Any] = {}
    for segment in (item for item in content.split("|") if item):
        key, sep, value = segment.partition(":")
        if not sep:
            continue
        key = key.strip()
        values = _numbers(value)
        if key == "S":
            result["spindle"] = {"on": values[0], "rpm": values[1] if len(values) > 1 else None}
        elif key == "L":
            result["laser"] = {"on": values[0], "power": values[1] if len(values) > 1 else None}
        elif key == "V":
            # Carvera 为集尘器，Air/Z1 为电控箱风扇（规约 3.4 第 3 条）
            result["vacuum"] = {"on": values[0], "power": values[1] if len(values) > 1 else None}
        elif key == "F":
            result["fan"] = {"on": values[0], "power": values[1] if len(values) > 1 else None}
        elif key == "G":
            names = ["light", "beep", "ext_in", "ext_out", "ext_out_level"]
            misc = dict(zip(names, values))
            if values:
                # 两台固件的 G 首字段语义不同：A1S 1.0.7 回的是照明 PWM 亮度（开=100/关=0），
                # 1.0.9 / Z1 1.1.4 回的是开关状态（开=1/关=0）；统一归一成布尔状态 1/0，
                # 原始亮度另存 misc.light_level 便于界面/排障区分。
                raw_light = values[0]
                misc["light"] = 1 if raw_light not in (0, None) else 0
                if raw_light not in (0, 1, None):
                    misc["light_level"] = raw_light
            result["misc"] = misc
        elif key == "T":
            result["tool_sensor_pwr"] = values[0]
        elif key == "R":
            result["air"] = values[0]
        elif key == "C":
            result["probe_charge"] = values[0]
        elif key == "E":
            names = ["x_minus", "x_plus", "y_minus", "y_plus", "z_plus", "cover", "a_plus", "c_plus"]
            result["limits"] = dict(zip(names, values))
        elif key == "P":
            result["probe"] = {"probe": values[0], "calib": values[1] if len(values) > 1 else None}
        elif key == "A":
            result["atc"] = {"atc_limit": values[0], "tool_sensor": values[1] if len(values) > 1 else None}
        elif key == "I":
            result["estop"] = values[0]
        elif key == "M":
            # A1S v0.0.13 新增：机舱风扇开关状态 + 功率（PWM %）
            result["machinefan"] = {"on": values[0], "power": values[1] if len(values) > 1 else None}
        elif key == "D":
            # A1S v0.0.13 新增字段（固件当前与 switch air 同源）；字段含义未在固件文档说明，原样保留
            result["diag_d"] = values[0] if values else None
        elif key == "MQL":
            # A1S v0.0.13 新增：MQL 微量润滑模式状态（M331.5 / M332.5）
            result["mql"] = values[0] if values else None
        elif key == "RSSI":
            result["rssi"] = values[0]
        else:
            extra[key] = values
    if extra:
        result["extra"] = extra
    return result


def parse_kv_text(text: str) -> tuple[str, str] | None:
    """解析 ``version = 1.0.7.0.1.4`` 形式的键值文本响应，非键值形式返回 None。"""
    key, sep, value = text.partition("=")
    if not sep:
        return None
    return key.strip(), value.strip()


def _scalar(text: str) -> Any:
    """单值转数值（整数优先，其次浮点），失败保留字符串。"""
    values = _numbers(text)
    return values[0] if values else ""


def parse_model(text: str) -> dict[str, Any]:
    """解析 model 应答（规约 2.4-31）：``model = C1, 1, 4, 1085,Idle``
    → 机型字符串/类型代码/厂内设置码/探针地址/运行状态。"""
    pair = parse_kv_text(text)
    parts = [item.strip() for item in (pair[1] if pair else text).split(",")]
    result: dict[str, Any] = {"raw": text.strip(), "model": parts[0] if parts else ""}
    for name, index in [("type_code", 1), ("config_code", 2), ("probe_address", 3), ("state", 4)]:
        if len(parts) > index and parts[index]:
            result[name] = _scalar(parts[index])
    return result


def parse_sys_time(text: str) -> dict[str, Any]:
    """解析 sys-time 应答（规约 2.4-36）：``sys-time-data = 2026/04/09 16:20,61737,881``
    → 首次开机时间/总开机时间(秒)/总加工时间(秒)。"""
    pair = parse_kv_text(text)
    parts = [item.strip() for item in (pair[1] if pair else text).split(",")]
    result: dict[str, Any] = {"raw": text.strip()}
    for name, index in [("first_power_on", 0), ("total_power_on", 1), ("total_running", 2)]:
        if len(parts) > index and parts[index]:
            result[name] = _scalar(parts[index])
    return result


def parse_list_entry(line: str) -> dict[str, Any]:
    """解析 ls -s 返回的一行（规约 2.5-1）：``名称 大小 日期``，目录名以 / 结尾、大小为 0；不带 -s 时只有名称。

    固件把名称里的空格替换成 0x01（避免与分隔符混淆），收集层（_collect_load）已统一还原成空格，
    所以这里不能按第一个空格切名称：按行尾的「数字大小 + 日期」把名称切出来，带空格的文件名
    （如 ``Y-0-280 (Min-210) - 副本.NC 283 20261223141020``）才不会被截成 ``Y-0-280``。
    日期是固件的 14 位 ``YYYYMMDDhhmmss``，也兼容 ``YYYY-MM-DD HH:MM[:SS]``。
    """
    text = line.strip()
    tokens = text.split(" ")
    if len(tokens) >= 3 and re.fullmatch(r"\d{14}", tokens[-1]) and tokens[-2].isdigit():
        name, size_text, date = " ".join(tokens[:-2]), tokens[-2], tokens[-1]
    elif (len(tokens) >= 4 and tokens[-3].isdigit()
          and re.fullmatch(r"\d{4}-\d{2}-\d{2}", tokens[-2]) and re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", tokens[-1])):
        name, size_text, date = " ".join(tokens[:-3]), tokens[-3], f"{tokens[-2]} {tokens[-1]}"
    else:
        name, _, rest = text.partition(" ")
        size_text, _, date = rest.strip().partition(" ")
    entry: dict[str, Any] = {"name": name.replace("\x01", " "), "raw": text}
    try:
        entry["size"] = int(size_text)
    except ValueError:
        # 不是「名称 大小 日期」格式（不带 -s 的目录项，名称可能带空格）：整行就是名称
        entry["name"] = text.replace("\x01", " ")
        entry["size"] = 0
        entry["date"] = ""
    else:
        entry["date"] = date.strip()
    entry["directory"] = entry["name"].endswith("/")
    return entry


def parse_wifi_entry(line: str) -> dict[str, Any]:
    """解析 wlan -e 扫描结果一行（规约 2.6-1）：``SSID,是否需要密码,信号强度,是否当前连接``。

    固件把 SSID 里的空格替换成 0x01，这里还原为空格。
    """
    parts = [item.strip() for item in line.strip().split(",")]
    entry: dict[str, Any] = {"ssid": parts[0].replace("\x01", " ") if parts else "", "raw": line.strip()}
    if len(parts) > 1:
        entry["auth"] = parts[1] == "1"
    if len(parts) > 2:
        entry["rssi"] = _scalar(parts[2])
    if len(parts) > 3:
        entry["connected"] = parts[3] == "1"
    return entry


def parse_udp_broadcast(text: str) -> dict[str, Any] | None:
    """解析 UDP 3333 广播（规约 3.6）：``名称,IP,TCP端口,busy标志[,运行状态]``，字段不足返回 None。

    运行状态是规约 V0.16 新增的第 5 个字段；Carvera 固件 1.0.9 只广播前 4 个字段。
    """
    parts = [item.strip() for item in text.strip().split(",")]
    if len(parts) < 4:
        return None
    return {
        "name": parts[0],
        "ip": parts[1],
        "port": _scalar(parts[2]),
        "busy": parts[3] == "1",
        "state": parts[4] if len(parts) > 4 and parts[4] else "",
    }


def parse_config_get(text: str) -> str | None:
    """解析 config-get 应答并返回参数值；参数不存在返回 None。

    固件格式（Configurator.cpp，联机实测）：``sd: uart.baud_rate is set to 115200``、
    ``sd: uart.baud_rate is not in config``；``<key> = <value>`` 形式同样接受。
    其他应答（如 ``sd source does not exist``）不是查询结果，原样作为 ValueError 抛出。
    """
    value = text.strip()
    match = re.match(r"^\S+: (.+?) is set to (.*)$", value)
    if match:
        return match[2].strip()
    if re.match(r"^\S+: .+? is not in config$", value):
        return None
    pair = parse_kv_text(value)
    if pair:
        return pair[1]
    raise ValueError(value)


class CarveraDeviceSim:
    """Carvera/Makera 设备仿真器：接收下行帧并生成与固件一致的上行帧。

    三轴软限位（A1S 标称行程，归零位在行程上限、机床坐标为负）：点动/相对移动
    夹紧在 [-行程, 0]，与真机软限位一致。A/B 旋转轴不设限。
    应答行为按 **Makera A1S 新一代固件 v0.0.13**（A1S 固件 bin 字符串 + Z1 1.1.4
    源码对照 + 真机实测）建模，默认身份即 A1S：
    - ``play`` **成功时不应答**（A1S 镜像里没有 ``Playing %s`` 字符串），错误才有帧：
      未回零 ``ERROR:Machine has not been homed,Please home first!``（并置 HALT）、
      文件不存在 ``Error:open file failed[P0]``、正在加工 ``Currently printing, abort print first``；
    - ``!``/``~``/``time <ts>``/未锁定时的 ``$X`` 不回任何帧，``!`` 之后状态为 Hold；
    - **HALT 状态机**：急停/未回零加工置 Alarm 与停机原因（状态帧 ``H:`` 字段），
      Player 指令静默丢弃，G/M 代码回 ``!!``（M999 例外：清 HALT 并提示 HOME），
      ``$X`` 解锁回 ``[Caution: Unlocked]``；
    - ATC 夹爪（M490.0/.1/.2）按固件原文应答（``ATC clamped!``/``Already clamped!``/
      ``ATC loosed!``/``check ATC motor beginning......``），维护夹爪三态；
    - ``ls`` 把多条目录项（\\r\\n 结尾）攒进同一个 0x83 帧，``rm``/``mv``/``mkdir`` 以
      0x84/0x85 结束而原因走 0x90；``wlan`` 只有带 ``-e`` 才回 0x84 结束帧；
    - 传输槽独占：传输期间再来 ``download``/``upload`` 回 ``Other client is currently
      uploading/downloading files. Please try again later.``；
    - 文件传输用 0xB1(MD5)↔0xB2(摘要) 握手，数据帧序号从 1 开始，下载帧长由设备决定。
    规约 V0.16 里旧固件未实现的指令（sn-get、sys-time、0xB7 查询等）按规约应答。

    维护一台虚拟机器的状态机（Idle/Run/Pause/Hold/Alarm）、回零标记、HALT 原因、
    ATC 夹爪状态、加工进度与虚拟 SD 卡文件系统，响应状态/诊断查询、目录管理
    （ls/mkdir/rm/mv）、WiFi 配网（wlan）、当前加工文件查询（0xB7）与文件上传/下载
    （0xB1~0xB6），并跟踪坐标/刀具/主轴/激光/辅助开关等可被 G 代码与 M 代码指令
    改写的状态，用于无硬件验证帧编解码与测试流程。
    配置项：sn、version、model、factory_code、probe_address、latency_ms、
    homed（默认已回零；False 时 play/M 系列按固件拒绝）、
    files（虚拟文件 {路径: 文本内容}）、wifi_list（设备 wlan -e 扫描结果文本）、
    self_ap_rssi（电脑侧扫描 host_wifi_ap_info 仿真时机器自身热点的信号强度，默认 -42；名称取
    wifi.machine_name——真机上设备自己扫不到自己的热点，见 CarveraProtocol._wifi_ap_info）、
    config_store（预置 Config 参数，如把 wifi.machine_name 种成命名后的机器名）。
    """

    #: 文件取消帧负载：固件按 ``char buf[] = "ok\\r\\n"`` 的 sizeof 发送，带结尾 NUL
    CAN_PAYLOAD = b"ok\r\n\x00"

    #: 三轴软限位（A1S 固件软限位，机床坐标为负）：点动/相对移动夹紧在 [-行程, 0]，归零位在行程上限
    SOFT_TRAVEL = {"X": 302.0, "Y": 212.0, "Z": 121.0}

    #: HALT（Alarm）下仍放行的指令：M999 清 HALT、$X 解锁（GcodeDispatch 白名单 + SimpleShell）
    _HALT_ALLOWED = {"M999", "$X", "reset"}

    def __init__(self, config: dict[str, Any] | None = None):
        """按配置初始化虚拟机器状态、虚拟 SD 卡文件与 WiFi 扫描结果。"""
        config = config or {}
        self.sn = str(config.get("sn", "A1SSIM0001"))
        self.version = str(config.get("version", "0.0.13.0.0.9"))
        self.ftype = str(config.get("ftype") or "nc")
        self.model = str(config.get("model", "A1S"))
        self.factory_code = int(config.get("factory_code", 4))
        self.probe_address = int(config.get("probe_address", 1085))
        self.latency_ms = max(0, int(config.get("latency_ms", 0)))
        #: 是否已回零（真实机器上电未回零：play 等加工指令会被固件拒绝并置 HALT）
        self.homed = bool(config.get("homed", True))
        #: HALT 原因代码（状态帧 H: 字段；0 = 未停机，13 急停 / 15 未回零，与 Kernel.H 一致）
        self.halt_reason = 0
        #: ATC 夹爪三态（固件 ATCHandler 的 UNHOMED/LOOSED/CLAMPED）
        self.clamp_status = str(config.get("clamp_status", "LOOSED"))
        #: 设备端下载帧长的默认值（固件：串口 128 / WiFi 8192；仿真取 WiFi 值，上位机可在 0xB2 里指定）
        self.download_frame_size = DEFAULT_FRAME_SIZE_WIFI
        self.state = "Idle"
        self._hold_from = ""
        self.progress = {"line": 0, "percent": 0, "remaining_s": 0}
        self.feed_override = 100
        self.spindle_override = 100
        self.started_at = time.time()
        #: 机器时钟（Unix 秒）；未同步时 ``time`` 返回开机以来的秒数
        self.clock = 0
        self.playing_file = ""
        default_config_txt = (
            "stop_on_cover_open true\n"
            "soft_endstop.enable true\nsoft_endstop.x_min -302.0\nsoft_endstop.y_min -212.0\nsoft_endstop.z_min -121.0\n"
            "spindle.default_rpm 10000\ndefault_seek_rate 3000.0\ndefault_feed_rate 1000\n"
            "coordinate.clearance_x -5.0\ncoordinate.clearance_y -65.0\ncoordinate.clearance_z -3.0\n"
            "coordinate.worksize_x 300.0\ncoordinate.worksize_y 140.0\n"
        )
        files = config.get("files") or {"/sd/gcodes/demo.nc": "G21\nG1 X10 F3000\n", "/sd/config.txt": default_config_txt}
        self.files: dict[str, bytes] = {str(path): str(content).encode() for path, content in files.items()}
        # mkdir 显式建过的目录（不带末尾 /）：里面还没有文件时真机 ls 也列得出来，文件路径隐含不出来，单独记
        self.dirs: set[str] = set()
        self.wifi_list = str(config.get("wifi_list", "MakeraOffice_2L,1,-38,0\nOUCK,1,-70,0\nMakerA_Test,1,-52,0"))
        # 电脑侧扫描（host_wifi_ap_info 仿真）时机器自身热点的信号强度；设备自己的 wlan -e 扫不到自己
        self.self_ap_rssi = int(config.get("self_ap_rssi", -42))
        self.wifi_connected = ""
        # 运动/刀具/主轴/激光/辅助开关等可被指令改写的仿真状态
        self.mpos = {"X": -1.0, "Y": -1.0, "Z": -1.0, "A": 0.0, "B": 0.0}
        self.wpos = {"X": 144.412, "Y": 158.7, "Z": 77.955, "A": 8.001, "B": 0.0}
        self.tool_number = 1
        self.tlo = -15.18
        self.spindle_rpm = 0.0
        self.laser = {"mode": 0, "on": 0, "test": 0, "power": 0.0, "override": 100.0}
        self.laser_test_power = float(config.get("laser_test_power", 0.01))  # 激光测试基础占空比（固件默认 0.01）
        self.checkled = False  # check_led / check_led off 设置的 THEKERNEL->checkled 标志
        self.aux = {"dust_on": 0, "auto_blow": 0, "auto_bed_clean": 0, "auto_ext_out": 0, "static_remove": 0}
        self.timelapse_auto = 1
        self.fan = 0
        self.vacuum = 0
        self.machinefan = 0
        self.machinefan_power = 0
        self.mql = 0
        self.mql_prestart = 0
        self.light = 1
        self.beep = 0
        self.ext_out = 0
        self.ext_out_level = 0
        # 集尘/外部输出自动模式联动时的输出档位（固件取 switch.vacuum.default_on_value，随附配置 80）
        self.vacuum_on_value = int(float(config.get("vacuum_on_value", 80)))
        self.air = 0
        self.tool_sensor_pwr = 0
        self.wp_change_pwr = 0
        # 可选充电滞环仿真：M841 后 V>=max 自动关断、M842 后 V<=min 自动补开并推 WP voltage 回执
        self.probe_charge_hysteresis = bool(config.get("probe_charge_hysteresis", False))
        self.wp_min_voltage = float(config.get("wp_min_voltage", 3.6))
        self.wp_max_voltage = float(config.get("wp_max_voltage", 4.1))
        self.wp_charge_auto_delay_s = max(0.0, float(config.get("probe_charge_auto_delay_s", 0.05)))
        self._wp_auto_pending: list[tuple[float, int]] = []
        self._wp_auto_frames: list[CarveraFrame] = []
        self.wp_laser_keepalive = False
        self.wp_laser_last = 9999
        # 无线探针状态：地址（M470 按 16 位截断写入 / get wp 回读）、充电座开关、电压、触发信号
        self.probe_voltage = float(config.get("probe_voltage", 4.13))
        self.probe_pressed = bool(config.get("probe_pressed", False))
        self.probe_paired = False
        self.probe_pair_started_at = 0.0
        #: 仿真里无法真的手按探针：配对成功后按此时长交替模拟“按下/松开”供交互调试跑通
        self.probe_signal_cycle_s = max(0.0, float(config.get("probe_signal_cycle_s", 1.0)))
        self.config_store = {
            "stop_on_cover_open": "true",
            "coordinate.anchor1_x": "-291.0",
            "coordinate.anchor1_y": "-203.0",
            "coordinate.atc_y_limit_offset": "136.0",
            "coordinate.toolrack_offset_x": "126.0",
            "coordinate.toolrack_offset_y": "196.0",
            "coordinate.toolrack_z": "-101.500",
            "soft_endstop.x_min": "-302.0",
            "soft_endstop.y_min": "-212.0",
            "soft_endstop.z_min": "-121.0",
            "wifi.machine_name": "Makera_A1S_01001",
        }
        # 预置 Config 参数（仿真配置 config_store 键）：验证「机器命名」这类人工改配置的流程时，
        # 直接把机器名种进仿真机，模拟员工已经改完名字的状态
        store_seed = config.get("config_store")
        if isinstance(store_seed, dict):
            self.config_store.update({str(key): str(value) for key, value in store_seed.items()})
        # 热点名与蓝牙广播名的生效状态：config-set 只改 config_store，热点名要 ap enable / 重启才重载，
        # 蓝牙广播名只在开机 BluFi 初始化锁定（ble_broadcast_name 可预置未重启时的旧广播名）
        self.ap_enabled = bool(config.get("ap_enabled", True))
        self.active_ap_ssid = str(config.get("active_ap_ssid") or self.config_store.get("wifi.machine_name", ""))
        # ap get 回读的 SoftAP 参数（固件原文 AP enable=%d ssid=%s password=%s channel=%u；没设密码打印 NULL）
        self.ap_password = str(config.get("ap_password") or "")
        self.ap_channel = int(config.get("ap_channel", 1) or 1)
        self.ble_fixed_name = str(config.get("ble_broadcast_name") or "") or None
        # 信号自动序列覆盖（signal_check 仿真）与 OTA 状态（status 帧末尾 |OTA:state,progress）
        self.signal_overrides: dict[str, int] = {}
        self._signal_events: list[tuple[float, str, int]] = []
        self.ota_state = int(config.get("ota_state", 0))
        self.ota_progress = int(config.get("ota_progress", 0))
        # 文件传输状态（下载/上传互斥）；md5_store 保存上传时上位机告知的 MD5（固件写入 .md5 旁路文件）
        self._download: dict[str, Any] | None = None
        self._upload: dict[str, Any] | None = None
        self.md5_store: dict[str, str] = {}
        # 延时上报帧（M471 配对结果行、ATC 脚本 Done ATC、$H 的 G28 行）：(到期 monotonic 秒, 帧)
        self._scheduled: list[tuple[float, CarveraFrame]] = []
        self.probe_pair_delay_s = max(0.0, float(config.get("probe_pair_delay_s", 2.0)))
        #: ATC 脚本（M6/M491/M495）与 $H 的异步尾行延时：固件实机是几十秒到分钟级（脚本逐步执行），
        #: 仿真给个很小的值，让协议层的“等待异步结果行”路径真被跑到
        self.atc_script_delay_s = max(0.0, float(config.get("atc_script_delay_s", 0.05)))
        #: 上传收尾延时：固件先回 0xB4，fclose 落盘（刷 FAT/目录项）后才推 Info: upload success（Player.cpp
        #: upload_success）；这段窗口里 ls 目录还看不到新文件。仿真默认给个很小的值让协议层「等 upload success」
        #: 的路径真被跑到，要复现慢 SD 卡/大文件就调大
        self.upload_finalize_delay_s = max(0.0, float(config.get("upload_finalize_delay_s", 0.05)))
        self._pending_writes: list[tuple[float, str, bytes]] = []

    def schedule_signal(self, path: str, base: int, active: int, start_delay_s: float = 0.15,
                        hold_s: float = 0.4, release: bool = True) -> None:
        """排一段信号时间线：立即给基线，start_delay 后变 active，再过 hold_s 复位（release=True）。"""
        now = time.monotonic()
        self.signal_overrides[path] = int(base)
        self._signal_events.append((now + start_delay_s, path, int(active)))
        if release:
            self._signal_events.append((now + start_delay_s + hold_s, path, int(base)))
        self._apply_signal_events()

    def _apply_signal_events(self) -> None:
        if self._signal_events:
            now = time.monotonic()
            due = [e for e in self._signal_events if e[0] <= now]
            self._signal_events = [e for e in self._signal_events if e[0] > now]
            for _, path, val in sorted(due, key=lambda item: item[0]):
                self.signal_overrides[path] = int(val)
                if path == "estop" and val:
                    self.state = "Alarm"
                    self.halt_reason = 13
                elif path == "probe.probe":
                    self.probe_pressed = bool(val)

    def _apply_wp_auto(self) -> None:
        if not self._wp_auto_pending:
            return
        now = time.monotonic()
        keep = []
        for at, target in self._wp_auto_pending:
            if at <= now:
                self.wp_change_pwr = target
                tag = "start" if target == 1 else "end"
                self._wp_auto_frames.append(CarveraFrame(
                    PTYPE_NORMAL_INFO,
                    f"WP voltage: [{self.probe_voltage:.2f}V], {tag} charging\r\n".encode(),
                ))
            else:
                keep.append((at, target))
        self._wp_auto_pending = keep

    def _apply_pending_writes(self) -> None:
        """把收尾到期的上传文件落进虚拟文件系统：0xB4 之后、upload success 之前 ls 看不到它（与真机一致）。"""
        if not self._pending_writes:
            return
        now = time.monotonic()
        due = [item for item in self._pending_writes if item[0] <= now]
        self._pending_writes = [item for item in self._pending_writes if item[0] > now]
        for _, path, data in due:
            self.files[path] = data

    def take_due_frames(self) -> list[CarveraFrame]:
        """取出已到期的计划帧（配对结果、ATC 完成、G28 行等延时上报），传输层在 read 时轮询。"""
        self._apply_wp_auto()
        self._apply_pending_writes()
        now = time.monotonic()
        due = [frame for at, frame in self._scheduled if at <= now]
        self._scheduled = [item for item in self._scheduled if item[0] > now]
        due.extend(self._wp_auto_frames)
        self._wp_auto_frames = []
        return due

    def _schedule_text(self, text: str, delay_s: float | None = None) -> None:
        """把一行文本按延时排入计划帧队列（固件在 ok 之后异步推送的行）。"""
        delay = self.atc_script_delay_s if delay_s is None else delay_s
        self._scheduled.append((
            time.monotonic() + delay,
            CarveraFrame(PTYPE_NORMAL_INFO, (text + "\r\n").encode()),
        ))

    def handle(self, frame: CarveraFrame) -> list[CarveraFrame]:
        """处理一帧下行报文，返回零或多帧上行响应（诊断查询走 0x82 独立帧）。"""
        self._apply_signal_events()
        self._apply_wp_auto()
        self._apply_pending_writes()
        if self.latency_ms:
            time.sleep(self.latency_ms / 1000)
        if self._download is not None or self._upload is not None:
            # 传输期间固件的普通指令解析不运行（? 也不应答），只有文件帧交给传输状态机；
            # 此时再来 download/upload 按新代固件回传输槽占用文案
            if frame.type in {PTYPE_FILE_START, PTYPE_FILE_MD5, PTYPE_FILE_VIEW, PTYPE_FILE_DATA,
                              PTYPE_FILE_END, PTYPE_FILE_CAN, PTYPE_FILE_RETRY}:
                return self._handle_transfer(frame)
            if frame.text.strip().partition(" ")[0] in {"download", "upload"}:
                return self._text_response(
                    "Other client is currently uploading/downloading files. Please try again later.\r\n")
            return []
        if frame.type == PTYPE_FILE_START:
            # ESP32 文件传输启动帧：负载为 "upload <路径>" 或 "download <路径>"（与 0xA2 文本指令同路由）
            text = frame.text.strip()
            head = text.partition(" ")[0]
            if head == "upload":
                return self._start_upload(text)
            if head == "download":
                return self._start_download(text)
            return self._can()
        if frame.type == PTYPE_CTRL_SINGLE:
            return self._handle_single(frame.payload[:1])
        if frame.type == PTYPE_CTRL_MULTI:
            return self._handle_multi(frame.text)
        if frame.type == PTYPE_FILE_QUERY:
            if not self.playing_file:
                return [CarveraFrame(PTYPE_FILE_QUERY, b"")]
            md5 = hashlib.md5(self.files.get(self.playing_file, b"")).hexdigest()
            return [CarveraFrame(PTYPE_FILE_QUERY, f"{self.playing_file}|{md5}".encode())]
        return [CarveraFrame(PTYPE_NORMAL_INFO, b"unsupported frame type")]

    def _handle_single(self, command: bytes) -> list[CarveraFrame]:
        """处理单字节指令帧：状态查询（?）、急停（0x18）、Hold（!）/解除 Hold（~）。

        ``!``/``~`` 固件不应答；``?`` 回 0x81 状态帧；急停回一行告警文本。
        """
        if command == CMD_STATUS.encode():
            return [CarveraFrame(PTYPE_STATUS_RES, self._status_text().encode())]
        if command == CMD_ESTOP.encode():
            self.state = "Alarm"
            self.halt_reason = 13  # 急停触发（Kernel.h HALT_REASON）
            self.spindle_rpm = 0.0
            return [CarveraFrame(PTYPE_NORMAL_INFO, b"HALTED, M999 or $X to exit HALT state\r\n")]
        if command == CMD_HOLD.encode():
            if self.state in {"Idle", "Run"}:
                self._hold_from = self.state
                self.state = "Hold"
            return []
        if command == CMD_RESUME_HOLD.encode():
            if self.state == "Hold":
                self.state = self._hold_from or "Idle"
            return []
        return [CarveraFrame(PTYPE_NORMAL_INFO, b"unknown command")]

    def _handle_multi(self, command: str) -> list[CarveraFrame]:
        """处理多字节指令帧：诊断、目录管理、WiFi、文件传输与文本指令。"""
        head = command.strip().partition(" ")[0]
        if head in PLAYER_COMMANDS and self.state == "Alarm":
            return []  # HALT 状态下固件忽略 Player 指令，不应答
        if head == "diagnose":
            return [CarveraFrame(PTYPE_DIAG_RES, self._diag_text().encode())]
        if head == "ls":
            return self._list_dir(command)
        if head in {"mkdir", "rm", "mv"}:
            return self._manage_path(head, command)
        if head == "wlan":
            return self._wlan(command)
        if head == "download":
            return self._start_download(command)
        if head == "upload":
            return self._start_upload(command)
        text = self._run_command(command)
        texts = [text] if isinstance(text, str) else text
        return [CarveraFrame(PTYPE_NORMAL_INFO, item.encode()) for item in texts if item]

    def _run_command(self, command: str) -> str | list[str]:
        """执行多字节指令并返回响应文本（空文本表示固件不应答）。"""
        head, _, argument = command.partition(" ")
        head = head.strip()
        argument = argument.strip()
        if head == "version":
            return f"version = {self.version}"
        if head == "model":
            return f"model = {self.model}, 1, {self.factory_code}, {self.probe_address},{self.state}"
        if head == "sn-get":
            cur_sn = str(self.sn or "").strip()
            if not cur_sn or cur_sn.lower() == "null":
                return "sn = null"
            return f"sn = {cur_sn}"
        if head == "sn-set":
            parts = command.split()
            if len(parts) < 2:
                return "The command format is invalid"
            value = parts[1]
            if not 1 <= len(value) <= 32:
                return "Invalid len"
            if any(not 0x20 <= ord(ch) <= 0x7E for ch in value):
                return "There are some illegal characters in the sn"
            cur_sn = str(self.sn or "").strip()
            if cur_sn and cur_sn.lower() != "null":
                return "The value of sn cannot be changed"
            self.sn = value
            return f"Success:sn = {value}"
        if head == "ftype":
            return f"ftype = {self.ftype}"
        if head == "md5sum":
            target = unescape_arg(argument)
            if not target:
                return "Error: md5sum requires a file path"
            if target not in self.files:
                return f"Error: file not found [{target}]"
            return f"{hashlib.md5(self.files[target]).hexdigest()} {target}"
        if head == "sys-time":
            uptime = int(time.time() - self.started_at)
            return f"sys-time-data = 2026/04/09 16:20,{uptime},{int(uptime / 2)}"
        if head == "time":
            if argument:  # time <ts>：固件只设置时钟，不应答
                self.clock = int(argument)
                return ""
            return f"time = {self.clock or int(time.time() - self.started_at)}"
        if head == "get":
            option = argument.strip().lower()
            if option in {"wp", "wp_state"}:
                # 新固件（A1S v0.0.13 / Z1 1.1.4）SimpleShell：直接打印本地 probe_addr
                return f"Probe Addr:[{self.probe_address}]\r\n"
            return f"error: unknown option {option}\n"
        if head == "switch":
            # SimpleShell switch_command：查询开关状态（如 switch machinefan → switch machinefan is 1）
            name = argument.strip()
            states = {
                "machinefan": self.machinefan, "powerfan": self.vacuum, "vacuum": self.vacuum,
                "spindlefan": self.fan, "light": self.light, "beep": self.beep,
                "extendout": self.ext_out, "toolsensor": self.tool_sensor_pwr,
                "probecharger": self.wp_change_pwr, "air": self.air,
            }
            if name in states:
                return f"switch {name} is {int(bool(states[name]))}"
            return f"unknown switch {name}."
        if head in {"check_5th", "check_4th"}:
            # 5 轴/4 轴工装工厂测试命令：打印开始/结束行（无 ok 终帧；失败时固件置 HALT）
            if self.state == "Alarm":
                return "!!"
            labels = {"check_5th": "5th", "check_4th": "4th"}
            label = labels[head]
            return [f"check_{label} beginning......", f"check_{label} end."]
        if head == "play":
            target_path = unescape_arg(argument)
            if self.state in {"Run", "Pause"}:
                return "Currently printing, abort print first"
            if not self.homed:
                # 未回零：固件拒绝并置 HALT（A1S LPC 实测文案；HALT 原因 15 = 未回零）
                self.state = "Alarm"
                self.halt_reason = 15
                return "ERROR:Machine has not been homed,Please home first!"
            if target_path not in self.files:
                return "Error:open file failed[P0]"
            self.state = "Run"
            self.playing_file = target_path
            self.spindle_rpm = 10000.0
            self.progress = {"line": 0, "percent": 0, "remaining_s": 600}
            return ""  # 新一代固件 play 成功时不应答（A1S 镜像里没有 Playing %s 字符串）
        if head == "progress":
            return ""  # 仿真不在加工中回显进度，与固件空闲时一致
        if head == "suspend":
            if self.state in {"Pause", "Wait"}:
                return "Already suspended!"
            if self.state != "Run":
                return "Can not suspend when not playing file!"
            self.state = "Pause"
            # 固件多帧应答：先“排队等清空”，再存位置，最后终行“已暂停”（1.0.9/1.1.4 一致）
            return [
                "Suspending , waiting for queue to empty...",
                "now save current pos...",
                "Suspended, resume to continue playing",
            ]
        if head == "resume":
            if self.state != "Pause":
                return "Not suspended"
            self.state = "Run"
            return ["Resuming playing...", "Restoring saved XYZ positions and state...", "Playing file resumed"]
        if head == "abort":
            if self.state not in {"Run", "Pause"}:
                return "Not currently playing"
            self.state = "Idle"
            self.spindle_rpm = 0.0
            self.progress = {"line": 0, "percent": 0, "remaining_s": 0}
            # 固件内部先派发 M5（控制台多一帧 ok），再打印终止行（行尾带一个空格）
            return ["ok", "Aborted playing or paused file. "]
        if head == "buffer":
            return f"Command buffered: {argument}"
        if head == "M220":
            self.feed_override = int(argument.lstrip("S") or 100)
            return "ok"
        if head == "M223":
            self.spindle_override = int(argument.lstrip("S") or 100)
            return "ok"
        if head == "upgrade":
            return "ok"
        if head == "ap":  # ESP32 路由 ap 命令：disable/enable 立即按当前 wifi.machine_name 重配 SoftAP
            sub = argument.strip().lower()
            if sub == "disable":
                self.ap_enabled = False
                return ["AP disabled", "ok"]
            if sub == "enable":
                self.ap_enabled = True
                self.active_ap_ssid = str(self.config_store.get("wifi.machine_name", "") or "")
                return ["AP enabled", "ok"]
            if sub.startswith("ssid "):
                return "AP ssid saved, apply on reboot"
            if sub == "get":
                # 固件 sub_4201a3c8 原文：AP enable=%d ssid=%s password=%s channel=%u\r\n（未设密码打印 NULL），
                # 路由层随后再回一行 ok；与真机一致，热点名取当前生效的 active_ap_ssid（改配置后要 ap enable 才刷新）
                password = self.ap_password or "NULL"
                return [
                    f"AP enable={int(self.ap_enabled)} ssid={self.active_ap_ssid} "
                    f"password={password} channel={self.ap_channel}",
                    "ok",
                ]
            return "ERROR: Invalid AP Command!"
        return self._run_gcode(head, argument)

    # 坐标设置/点动（G10、G91G0/G91G1）、归零（$H）、解锁（$X）等 G 代码与 M 代码指令（规约 2.4）
    def _run_gcode(self, head: str, argument: str) -> str:
        """仿真 G 代码与 M 代码指令：改写坐标/刀具/主轴/激光/开关等状态并统一应答。"""
        if self.state == "Alarm" and head not in self._HALT_ALLOWED:
            # HALT 下固件只放行白名单（M999/$X）：其余 G/M 代码一律 “!!”（GcodeDispatch.cpp）
            return "!!"
        if head == "M999":  # 清 HALT：位置已不可信，提示重新回零（固件原文），随后归零标记失效
            if self.state == "Alarm":
                self.state = "Idle"
                self.halt_reason = 0
                self.homed = False
                return ["WARNING: After HALT you should HOME as position is currently unknown", "ok"]
            return "ok"
        match = re.fullmatch(r"G10L20P0([XYZA])(-?\d+(?:\.\d+)?)", head)
        if match:  # 菜单 X=0 / Set X 等：设置轴工作坐标
            self.wpos[match[1]] = float(match[2])
            return "ok"
        match = re.fullmatch(r"G10L2P0X(-?\d+(?:\.\d+)?)Y(-?\d+(?:\.\d+)?)", head)
        if match:  # Set work origin：设置工作原点
            self.wpos["X"], self.wpos["Y"] = float(match[1]), float(match[2])
            return "ok"
        match = re.fullmatch(r"G91G([01])([XYZA])(-?\d+(?:\.\d+)?)(?:F(-?\d+(?:\.\d+)?))?", head)
        if match:  # 手动控制页面点动 / 相对移动：机械坐标与工作坐标同步偏移（仿真即时到位）
            axis, delta = match[2], float(match[3])
            self.mpos[axis] += delta
            self.wpos[axis] += delta
            # 软限位：真机归零位在行程上限（A1S 机床坐标为负，锚点坐标与官方手册一致），
            # 到限位夹紧不再外跑——手动页 3D 坐标模型与机器一样停在限位上；A/B 旋转轴不设限
            limit = self.SOFT_TRAVEL.get(axis)
            if limit is not None:
                self.mpos[axis] = max(-limit, min(0.0, self.mpos[axis]))
            return "ok"
        if head == "$X":  # Unlock：固件只在 HALT 状态下应答 $X，其余时候静默
            if self.state == "Alarm":
                self.state = "Idle"
                self.halt_reason = 0
                return "[Caution: Unlocked]\nok"
            return ""
        if head == "$H":  # 归零：机械坐标清零并恢复“已回零”标记（HALT 清除走 M999/$X）
            self.mpos = dict.fromkeys(self.mpos, 0.0)
            self.homed = True
            # 固件回 ok 后由 ATCHandler::on_main_loop 异步补一行 G28 提示再去间隙位
            self._schedule_text("G28 means goto clearance position on CARVERA")
            return "ok"
        if head == "reset":  # 重启 MCU：固件回显后约 3 秒复位，复位期间不应答；重启归零后位置回原点
            self.state = "Idle"
            self.halt_reason = 0
            self.spindle_rpm = 0.0
            self.mpos = dict.fromkeys(self.mpos, 0.0)
            self.wpos = dict.fromkeys(self.wpos, 0.0)
            self.homed = True
            self.progress = {"line": 0, "percent": 0, "remaining_s": 0}
            return "Rebooting machine in 3 seconds..."
        match = re.fullmatch(r"M33([12])(?:\.(\d))?", head)
        if match:
            # A1S v0.0.13：.0 = 集尘/外部输出自动模式（Kernel 唯一的 vacuum_mode 标志，
            # 状态帧 S: 第 4 段就是它；按机型区分的是联动驱动的开关——model 1 联动内置集尘、
            # A1S/A1SATC 联动外部输出，见 _link_aux_output）。.1 自动吹气、.2 台面清理、
            # .4 静电清除、.5 MQL、.6 MQL 预启动（仅 A1S/A1SATC）；旧固件的 .3 已取消。
            enabled = 1 if match[1] == "1" else 0
            sub = match[2] or ""
            if sub == "":
                self.aux["dust_on"] = enabled
            elif sub == "1":
                self.aux["auto_blow"] = enabled
            elif sub == "2":
                self.aux["auto_bed_clean"] = enabled
            elif sub == "4":
                self.aux["static_remove"] = enabled
            elif sub == "5":
                self.mql = enabled
            elif sub == "6":
                if self._model_code() not in (5, 6):
                    return "error:MQL prestart unavailable"
                self.mql_prestart = enabled
            else:
                return "error:Unsupported command"
            return "ok"
        match = re.fullmatch(r"M493\.2T(-?\d+)", head)
        if match:  # 指定当前刀具号（M493.2T-1 = 先标记空刀）：同步生效
            tool = int(match[1])
            if self.laser["mode"] and tool != 8888:
                return "ERROR: Can not change away from T8888 in laser mode; send M322 first!"
            self.tool_number = tool
            return "ok"
        match = re.fullmatch(r"M6T(-?\d+)", head)
        if match:  # 换刀（M6T-1 为卸刀）：固件入队 ATC 脚本后立即回 ok，结束再异步推 Done ATC
            new_tool = int(match[1])
            old_tool = self.tool_number
            if new_tool == old_tool:
                return "ok"  # 目标刀号就是当前刀号：固件什么都不排，不会再有 Done ATC
            if not self.homed:
                self.state = "Alarm"
                self.halt_reason = 15
                return "ERROR:Machine has not been homed,Please home first!"
            self.tool_number = new_tool
            if old_tool < 0:
                marker = f"Start picking new tool: T{new_tool}"
            elif new_tool < 0:
                marker = f"Start dropping current tool: T{old_tool}"
            else:
                marker = f"Start atc, old tool: T{old_tool}, new tool: T{new_tool}"
            self._schedule_text("Done ATC")
            return [marker, "ok"]
        if head == "M491":
            # Calibrate：入队 ATC 脚本后立即回 ok，结束再异步推 Done ATC
            if not self.homed:
                self.state = "Alarm"
                self.halt_reason = 15
                return "ERROR:Machine has not been homed,Please home first!"
            self._schedule_text("Done ATC")
            return "ok"
        if head == "M495" or head.startswith("M495."):
            # 探针/调平/扫描（M495.3、M495 X…）：入队 ATC 脚本后回起始提示行 + ok，结束再异步推 Done ATC
            if not self.homed:
                self.state = "Alarm"
                self.halt_reason = 15
                return "ERROR:Machine has not been homed,Please home first!"
            self._schedule_text("Done ATC")
            if head == "M495.3":
                return "ok"
            letters = set(re.findall(r"[A-Z]", argument))
            lines: list[str] = []
            if {"C", "D"} <= letters:
                lines.append("Auto scan margin")
            if "O" in letters:
                lines.append("Auto z probe for 4 axis" if "F" not in letters else "Auto z probe, offset: 0.000, 0.000")
            if {"A", "B", "I", "J", "H"} <= letters:
                lines.append("Auto leveling, grid: 5 * 5 height: 2.00")
                lines.append("Max deviation from zero: 0.123")
                lines.append("Max deviation between highest and lowest: 0.123")
            if "P" in letters:
                lines.append("Goto path origin first")
            return [*lines, "ok"] if lines else "ok"
        if head in {"M490.0", "M490.1", "M490.2"}:
            # ATC 夹爪（固件 ATCHandler 真实文案）：UNHOMED 时先回零夹爪再动作
            lines: list[str] = []
            if head == "M490.2":
                if self.clamp_status == "LOOSED":
                    lines.append("Already loosed!")
                else:
                    self.clamp_status = "LOOSED"
                    lines.append("ATC loosed!")
            else:
                if head == "M490.0" or self.clamp_status == "UNHOMED":
                    lines += ["check ATC motor beginning......", "check ATC motor."]
                if head == "M490.1" and self.clamp_status == "CLAMPED":
                    lines.append("Already clamped!")
                else:
                    self.clamp_status = "CLAMPED"
                    lines.append("ATC clamped!")
            return [*lines, "ok"]
        if head in {"M494.0", "M494.1"}:
            # ATC 分支：probe_laser_last=0 → countdown_probe_laser 每秒补发 'L'（持续 120 秒）
            self.wp_laser_last = 0
            self.wp_laser_keepalive = True
            return "ok"
        if head == "M494.2":
            self.wp_laser_last = 9999
            self.wp_laser_keepalive = False
            return "ok"
        if head in {"M492.1", "M492.2", "M497.1", "M497.2", "M497.3"}:
            # ATC/校准脚本的辅助序列（挪位检查、状态标记）：仿真不改状态，统一 ok
            return "ok"
        if head == "M376":
            # A1S v0.0.13：仅接受 I 5~31，要求三轴已回零；成功行 succeed 后用中文逗号接 Max deviation
            arg = argument.strip().replace(" ", "")
            if arg and (not re.fullmatch(r"I\d+", arg) or not 5 <= int(arg[1:]) <= 31):
                return "error:M376 accepts only I (5-31)"
            if not self.homed:
                return "error:M376 requires all axes to be homed"
            return [
                "M376 succeed，Max deviation between highest and lowest: 0.0120 mm",
                "M376 Total Points: 0,-290.000,0.10000",
                "ok",
            ]
        if head == "M942":
            # CAN 接口测试（CANOpenManager M942）：开始/结束提示行 + ok
            return ["start Can testing......", "Can test finish......", "ok"]
        m_laser = re.fullmatch(r"M321(?:\.(\d+))?", head)
        if m_laser:  # 进入激光模式：M321.2 不换刀不改 G92 偏移；裸 M321 按机型附带换刀/偏移
            if self.laser["mode"]:
                return ""  # 固件已在激光模式时静默返回
            self.laser.update(mode=1, test=0)
            if m_laser.group(1) == "2":
                return ["turning laser mode on", "ok"]
            if self._model_code() == 1:
                self.tool_number = -1
                return ["turning laser mode on and change offset", "ok"]
            if self.tool_number == 8888:
                return ["turning laser mode on and change offset", "ok"]
            self.tool_number = 8888
            self._schedule_text("INFO: Please install manual tool T8888, then short-press main button to continue")
            self._schedule_text("Done ATC", self.atc_script_delay_s + 0.02)
            return ["turning laser mode on and change offset", "ok"]
        if head == "M323":  # 激光测试模式：PWM 功率 = laser_test_power × (M325 倍率 / 100)
            self.laser.update(mode=1, test=1)
            self.laser["power"] = round(self.laser_test_power * self.laser["override"], 2)
            return "ok"
        if head == "M322":  # 退出激光模式
            self.laser.update(mode=0, on=0, test=0, power=0.0)
            return "ok"
        if head == "M324":  # 退出激光测试模式
            self.laser.update(test=0, on=0, power=0.0)
            return "ok"
        if head == "M3":  # 开主轴（激光模式下为激光输出，n 为 0~100 的功率比）
            value = float(argument.lstrip("S") or 0)
            if self.laser["mode"]:
                self.laser.update(on=1, power=value, test=0)
            else:
                self.spindle_rpm = value
                self._link_aux_output(True)  # 固件 SpindleControl：开主轴联动集尘/外部输出
            return "ok"
        if head == "M5":  # 关主轴 / 关激光输出
            self.spindle_rpm = 0.0
            self.laser["on"] = 0
            self.laser["power"] = 0.0
            self._link_aux_output(False)  # 固件 M5 分支的联动关断与激光模式无关
            return "ok"
        if head == "M325":  # 激光功率倍率 %（固件未限 10~100：测试态功率 = laser_test_power × S/100）
            self.laser["override"] = float(argument.lstrip("S") or 100)
            if self.laser["test"]:
                self.laser["power"] = round(self.laser_test_power * self.laser["override"], 2)
            return "ok"
        if head == "M811":  # 主轴风扇 20~100
            self.fan = int(argument.lstrip("S") or 0)
            return "ok"
        if head == "M801":  # 内置集尘/电源风扇 0~100
            self.vacuum = int(argument.lstrip("S") or 0)
            return "ok"
        if head == "M851":  # 外部输出 0~100
            self.ext_out = 1
            self.ext_out_level = int(argument.lstrip("S") or 0)
            return "ok"
        if head == "M871":  # 机舱风扇 PWM（0~100，S0 = 关）
            power = int(float(argument.lstrip("S") or 0))
            self.machinefan = 1 if power > 0 else 0
            self.machinefan_power = power if power > 0 else 0
            return "ok"
        if head == "M872":  # 机舱风扇关
            self.machinefan = 0
            self.machinefan_power = 0
            return "ok"
        if head in {"M841", "M842"}:
            target = 1 if head == "M841" else 0
            self._wp_auto_pending = []
            if self.probe_charge_hysteresis:
                auto_target = None
                if target == 1 and self.probe_voltage >= self.wp_max_voltage:
                    auto_target = 0
                elif target == 0 and self.probe_voltage <= self.wp_min_voltage:
                    auto_target = 1
                if auto_target is not None:
                    if self.wp_charge_auto_delay_s <= 0:
                        self.wp_change_pwr = auto_target
                        tag = "start" if auto_target == 1 else "end"
                        return [
                            f"WP voltage: [{self.probe_voltage:.2f}V], {tag} charging",
                            "ok",
                        ]
                    self._wp_auto_pending.append((time.monotonic() + self.wp_charge_auto_delay_s, auto_target))
            self.wp_change_pwr = target
            return "ok"
        switch = {
            "M812": ("fan", 0), "M802": ("vacuum", 0), "M852": ("ext_out", 0),
            "M821": ("light", 1), "M822": ("light", 0),
            "M7": ("air", 1), "M9": ("air", 0),
            "M831": ("tool_sensor_pwr", 1), "M832": ("tool_sensor_pwr", 0),
            "M861": ("beep", 1), "M862": ("beep", 0),
        }.get(head)
        if switch:
            setattr(self, switch[0], switch[1])
            return "ok"
        if head == "M951":  # 加工自动启动延时录像 开/关
            self.timelapse_auto = 1
            return "ok"
        if head == "M952":
            self.timelapse_auto = 0
            return "ok"
        if head == "config-set":  # config-set sd <key> <value>（应答为固件 Configurator.cpp 的原文）
            parts = argument.split(None, 2)
            if len(parts) == 3 and parts[0] == "sd":
                self.config_store[parts[1]] = parts[2]
                return f"sd: {parts[1]} has been set to {parts[2]}"
            return "Usage: config-set source setting value # where source is sd, setting is the key and value is the new value"
        if head == "config-get":  # config-get sd <key>
            parts = argument.split()
            if len(parts) == 2 and parts[0] == "sd":
                key = parts[1]
                if key in self.config_store:
                    return f"sd: {key} is set to {self.config_store[key]}"
                return f"sd: {key} is not in config"
            return ""  # 不带来源的 config-get 要加载整份配置缓存，无 SD 卡的固件 1.0.9 会挂死，不应答
        if head == "config-restore":  # 从 default 恢复
            self.config_store = {
                "stop_on_cover_open": "true",
                "coordinate.anchor1_x": "-291.0",
                "coordinate.anchor1_y": "-203.0",
                "coordinate.atc_y_limit_offset": "136.0",
                "coordinate.toolrack_offset_x": "126.0",
                "coordinate.toolrack_offset_y": "196.0",
                "coordinate.toolrack_z": "-101.500",
                "soft_endstop.x_min": "-302.0",
                "soft_endstop.y_min": "-212.0",
                "soft_endstop.z_min": "-121.0",
                "wifi.machine_name": "Makera_A1S_01001",
            }
            return "Settings restored complete."
        if head == "config-default":  # 当前配置设为 default
            return "Settings save as default complete."
        if head == "check_led":
            # SimpleShell::test_led_command：只置 THEKERNEL->checkled 标志，固件不回任何文本帧（也没有 ok）
            self.checkled = argument.strip().lower() != "off"
            return ""
        if head == "VCalStart":
            return "VCAL running"
        if head == "VCalStatus":
            return "VCAL succeeded"
        if head == "M470":
            # A1S v0.0.13 LPC 固件：uxth 截成 16 位、发 S lo hi # 给接收端、写本地 probe_addr/EEPROM 并回 ok；
            # 接收端 S 落盘完成后异步回 A 行，主板据此打印 WP power: [电压v], addr: [N]（真实接收端地址）
            match = re.fullmatch(r"S(-?\d+(?:\.\d+)?)", argument.strip(), re.IGNORECASE)
            if match:
                requested = int(float(match.group(1)))
                effective = requested & 0xFFFF
                self.probe_address = effective
                self._schedule_text(f"WP power: [{self.probe_voltage:.2f}v], addr: [{effective}]", delay_s=0.02)
                return [f"Change WP address to: [{effective}]", "ok"]
            return "ok"
        if head == "M471":
            # 无线探针配对（§4 配对流程）：主板给接收端发 'P' 后立即回提示行 + ok（进入约 30s
            # 配对监听），配对结果行是之后主板主动推的异步行（成功 SUCCESS / 窗口超时 TIMEOUT）。
            # 仿真在 probe_pair_delay_s 后推成功行——真实节奏取决于人按探针（真机实测约 15s）
            self.probe_paired = True
            self.probe_pair_started_at = time.monotonic()
            self._scheduled.append((
                time.monotonic() + self.probe_pair_delay_s,
                CarveraFrame(PTYPE_NORMAL_INFO, b"WP PAIR SUCCESS!\r\n"),
            ))
            return ["Set WP into pairing mode...", "ok"]
        if head == "M472":
            return ["Open WP Laser...", "ok"]
        if head == "M496.3":  # Goto Anchor1：按机械坐标移到 anchor1_x/y（Z 保持）
            self.mpos["X"] = float(self.config_store.get("coordinate.anchor1_x", "-291.0"))
            self.mpos["Y"] = float(self.config_store.get("coordinate.anchor1_y", "-203.0"))
            return "ok"
        # M370 清调平、其余 M496 Goto、buffer 预置指令：
        # 仿真不改变状态，统一应答 ok
        return "ok"

    # ---------- 目录管理与 WiFi（0x83/0x84/0x85 多帧应答） ----------

    @staticmethod
    def _finish() -> list[CarveraFrame]:
        """生成收集结束帧（0x84，固件负载为 ok\\r\\n）。"""
        return [CarveraFrame(PTYPE_LOAD_FINISH, b"ok\r\n")]

    @staticmethod
    def _load_error(message: str) -> list[CarveraFrame]:
        """生成收集失败帧（0x85），负载为失败原因文本。"""
        return [CarveraFrame(PTYPE_LOAD_ERROR, message.encode())]

    @staticmethod
    def _ls_line(name: str, size: int, detailed: bool) -> str:
        """目录项文本：名称里的空格替换成 0x01；带 -s 时附 ``大小 日期``（日期 YYYYMMDDhhmmss）。"""
        text = name.replace(" ", "\x01")
        return f"{text} {size} 20260601120000" if detailed else text

    def _list_dir(self, command: str) -> list[CarveraFrame]:
        """仿真 ls：目录项以 \\r\\n 结尾、多条攒进同一个 0x83 帧（固件约 4000 字节切一帧）。

        -s 附大小与日期；目录不存在回 0x85（无 SD 卡的固件也是这条应答，且约 1.5 秒后才回）。
        """
        raw_args = command.strip().partition(" ")[2].strip()
        tokens = [item for item in raw_args.split(" ") if item]
        flags = {item for item in tokens if item.startswith("-")}
        detailed = "-s" in flags
        path = unescape_arg(" ".join(item for item in tokens if not item.startswith("-"))) or "/sd"
        prefix = path.rstrip("/") + "/"
        subdirs: set[str] = set()
        files: list[tuple[str, int]] = []
        for file_path, content in sorted(self.files.items()):
            if not file_path.startswith(prefix):
                continue
            rest = file_path[len(prefix):]
            if "/" in rest:
                subdirs.add(rest.split("/", 1)[0])
                continue
            # 真机固件 ls 对点前缀名直接跳过（SimpleShell.cpp:435）——.md5/.VCal 等在真机 ls 里不可见，
            # 校验这类文件要用 md5sum/download（按精确路径，无过滤）
            if rest.startswith("."):
                continue
            files.append((rest, len(content)))
        subdirs.update(item[len(prefix):] for item in self.dirs if item.startswith(prefix) and "/" not in item[len(prefix):])
        subdirs = {name for name in subdirs if not name.startswith(".")}
        if not subdirs and not files:
            if path.rstrip("/") in self.dirs:
                return self._finish()  # 显式建过的空目录：只有结束帧（协议层按空目录处理）
            return self._load_error("Could not open directory!")
        lines = [self._ls_line(f"{name}/", 0, detailed) for name in sorted(subdirs)]
        lines += [self._ls_line(name, size, detailed) for name, size in files]
        frames: list[CarveraFrame] = []
        chunk = ""
        for line in lines:
            chunk += line + "\r\n"
            if len(chunk) >= 4000:
                frames.append(CarveraFrame(PTYPE_LOAD_INFO, chunk.encode()))
                chunk = ""
        if chunk:
            frames.append(CarveraFrame(PTYPE_LOAD_INFO, chunk.encode()))
        return frames + self._finish()

    def _manage_path(self, head: str, command: str) -> list[CarveraFrame]:
        """仿真 mkdir/rm/mv：改写虚拟文件系统。

        与固件一致：成功回 0x84 ``ok``（mv/mkdir 随后用 0x90 回显说明）；失败回 0x85 ``ok``，
        真正的原因走 0x90——rm 在 0x85 之前打印，mv/mkdir 在之后打印。
        """
        rest = command.strip().partition(" ")[2].strip()
        clean = " ".join(item for item in rest.split(" ") if item and item != "-e")
        first, remainder = shift_param(clean)
        if head == "mkdir":
            target = first
            # 目录由文件路径隐含，创建即成功；记下来是为了空目录也能被 ls 列出
            if target:
                self.dirs.add(target.rstrip("/"))
            return self._finish() + self._text_response(f"created directory {target}\r\n")
        if head == "rm" and clean:
            target = first
            prefix = target.rstrip("/") + "/"
            matched = [path for path in self.files if path == target or path.startswith(prefix)]
            empty_dirs = [path for path in self.dirs if path == target.rstrip("/") or path.startswith(prefix)]
            if not matched and not empty_dirs:
                return self._text_response(f"Could not delete {target} \r\n") + self._load_error("ok\r\n")
            for path in matched:
                del self.files[path]
                self.md5_store.pop(path, None)
            self.dirs.difference_update(empty_dirs)
            return self._finish()
        dst, _ = shift_param(remainder.strip())
        if head == "mv" and first and dst:
            src, dst = first, dst
            if src not in self.files:
                return self._load_error("ok\r\n") + self._text_response(f"Could not rename {src} to {dst}\r\n")
            self.files[dst] = self.files.pop(src)
            self.md5_store[dst] = self.md5_store.pop(src, "")
            return self._finish() + self._text_response(f"renamed {src} to {dst}\r\n")
        return self._load_error(f"invalid {head} command")

    def _wlan(self, command: str) -> list[CarveraFrame]:
        """仿真 wlan：扫描（-e）、断开（-d）与连接（按 wifi_list 判定成败）。

        与固件一致：只有带 -e 才回 0x84/0x85 结束帧；不带 -e 时过程提示走 0x90 且没有结束帧。
        """
        arguments = command.strip().split()[1:]
        send_eof = "-e" in arguments
        disconnect = "-d" in arguments
        words = [unescape_arg(item) for item in arguments if not item.startswith("-")]
        ssid = words[0] if words else ""
        if not disconnect and ssid:
            prompt = [] if send_eof else self._text_response(f"Connecting to wifi: {ssid}...\n")
            known = {line.split(",")[0] for line in self.wifi_list.split("\n") if line.strip()}
            if ssid in known:
                self.wifi_connected = ssid
                return prompt + [CarveraFrame(PTYPE_LOAD_INFO, b"Wifi connected, ip: 192.168.4.100\n")] + (
                    self._finish() if send_eof else [])
            return prompt + [CarveraFrame(PTYPE_LOAD_INFO, f"Error: No wifi ssid found: {ssid}!\n".encode())] + (
                self._load_error("Connect or Disconnect error.\r\n") if send_eof else [])
        if disconnect:
            self.wifi_connected = ""
            done = [CarveraFrame(PTYPE_LOAD_INFO, b"Wifi Disconnected!\n")]
            if send_eof:
                return done + self._finish()
            return self._text_response("Disconnecting from wifi...\n") + done
        # 扫描
        prompt = [] if send_eof else self._text_response("Scanning wifi signals...\n")
        if not self.wifi_list.strip():
            return prompt + (self._load_error("No wlan detected\r\n") if send_eof else self._text_response("No wlan detected\n"))
        # 设备扫描不到自己的热点（与真机一致：ESP32 的 STA 收不到自己 SoftAP 的 beacon，A1S v0.0.13
        # 2026-12-22 实测），所以这里不加 wifi.machine_name 那一行——机器自身热点的信号要走电脑侧扫描。
        # 固件在列表最前面先回一行扫描状态「正在扫描WiFi网络…」，按 SSID 长度截断成残缺 UTF-8
        lines = [line for line in self.wifi_list.split("\n") if line.strip()]
        status_line = "正在扫描WiFi网".encode() + b"\xe7"
        return prompt + [CarveraFrame(PTYPE_LOAD_INFO, status_line + b"\n" + "\n".join(lines).encode())] + (self._finish() if send_eof else [])

    # ---------- 文件传输（固件 Player.cpp：0xB1 MD5 ↔ 0xB2 摘要握手，数据帧序号从 1 开始） ----------

    def _start_download(self, command: str) -> list[CarveraFrame]:
        """开始下载：文件存在则进入下载态并先回 0xB1（文件 MD5），否则回 0xB5 并用 0x90 说明原因。"""
        path = unescape_arg(command.strip().partition(" ")[2].strip())
        if path not in self.files:
            self._download = None
            return [self._can()] + self._text_response(f"Error: failed to open file [{path[:30]}]!\r\n")
        self._download = {"path": path, "data": self.files[path], "frame_len": self.download_frame_size, "last": None}
        return [CarveraFrame(PTYPE_FILE_MD5, self._file_md5(path).encode())]

    def _file_md5(self, path: str) -> str:
        """设备端 MD5：上传时上位机告知的值（固件存为 .md5 旁路文件），否则按文件内容计算。"""
        return self.md5_store.get(path) or hashlib.md5(self.files.get(path, b"")).hexdigest()

    def _start_upload(self, command: str) -> list[CarveraFrame]:
        """开始上传：进入上传态等待上位机的 0xB1（MD5），固件此时不发任何帧（不发 0xB0）。"""
        path = unescape_arg(command.strip().partition(" ")[2].strip())
        self._upload = {"path": path, "stage": "md5", "total": 0, "seq": 1, "data": bytearray()}
        return []

    @classmethod
    def _can(cls) -> CarveraFrame:
        """生成取消帧（0xB5）。"""
        return CarveraFrame(PTYPE_FILE_CAN, cls.CAN_PAYLOAD)

    def _handle_transfer(self, frame: CarveraFrame) -> list[CarveraFrame]:
        """文件传输状态机：下载按 1 起始的帧序号供数；上传按序请求并在收齐后写入虚拟文件。"""
        if self._download is not None:
            return self._download_step(frame)
        if self._upload is not None:
            return self._upload_step(frame)
        return []

    def _download_step(self, frame: CarveraFrame) -> list[CarveraFrame]:
        """下载态：0xB2 回摘要（总帧数 + 帧长），0xB3 按序号供数，0xB4 结束，0xB6 重发上一帧。"""
        state = self._download
        if state is None:
            return []
        if frame.type == PTYPE_FILE_VIEW:
            # 负载：4 字节空数据 + 期望帧长；真实固件忽略期望值，按通道固定 128（串口）/8192（WiFi）
            wanted = int.from_bytes(frame.payload[4:6], FRAME_BYTE_ORDER) if len(frame.payload) >= 6 else 0
            if 0 < wanted <= DEFAULT_FRAME_SIZE_WIFI:
                state["frame_len"] = wanted
            size = state["frame_len"]
            total = (len(state["data"]) + size - 1) // size
            return [CarveraFrame(PTYPE_FILE_VIEW, total.to_bytes(4, FRAME_BYTE_ORDER) + size.to_bytes(2, FRAME_BYTE_ORDER))]
        if frame.type == PTYPE_FILE_DATA:
            seq = int.from_bytes(frame.payload[:4], FRAME_BYTE_ORDER)
            size = state["frame_len"]
            chunk = state["data"][(seq - 1) * size : seq * size] if seq >= 1 else b""
            if not chunk:
                self._download = None
                return [self._can()] + self._text_response("Error: Machine read file error!\r\n")
            state["last"] = CarveraFrame(PTYPE_FILE_DATA, seq.to_bytes(4, FRAME_BYTE_ORDER) + chunk)
            return [state["last"]]
        if frame.type == PTYPE_FILE_RETRY:
            return [state["last"]] if state["last"] is not None else []
        if frame.type == PTYPE_FILE_MD5:
            return [CarveraFrame(PTYPE_FILE_MD5, self._file_md5(state["path"]).encode())]
        if frame.type == PTYPE_FILE_END:
            self._download = None
            return [CarveraFrame(PTYPE_FILE_END, b"ok\r\n")] + self._text_response(
                f"Info: download success: {state['path']}.\r\n")
        if frame.type == PTYPE_FILE_CAN:
            self._download = None
            return self._text_response("Info: Download canceled by Controller!\r\n")
        return []

    def _upload_step(self, frame: CarveraFrame) -> list[CarveraFrame]:
        """上传态：等 0xB1(MD5) → 回 0xB2 索取摘要 → 按 0xB2 的总帧数从 1 开始逐帧请求 → 0xB4 结束。"""
        state = self._upload
        if state is None:
            return []
        if frame.type == PTYPE_FILE_CAN:
            self._upload = None
            return self._text_response("Info: Upload canceled by Controller!\r\n")
        if state["stage"] == "md5":
            if frame.type == PTYPE_FILE_MD5:
                self.md5_store[state["path"]] = frame.text[:32]
                state["stage"] = "view"
                return [CarveraFrame(PTYPE_FILE_VIEW, b"ok\r\n")]  # request File view
            return [CarveraFrame(PTYPE_FILE_MD5, b"ok\r\n")]  # request MD5
        if frame.type == PTYPE_FILE_VIEW:
            state["total"], state["seq"], state["stage"] = int.from_bytes(frame.payload[:4], FRAME_BYTE_ORDER), 1, "data"
            return [self._file_request(1)]  # 固件无论总帧数是多少都先请求第 1 帧（空文件则回空数据帧）
        if state["stage"] == "data":
            seq = int.from_bytes(frame.payload[:4], FRAME_BYTE_ORDER)
            if frame.type == PTYPE_FILE_DATA and seq == state["seq"]:
                state["data"] += frame.payload[4:]
                if seq >= state["total"]:
                    return self._finish_upload(bytes(state["data"]))
                state["seq"] = seq + 1
            return [self._file_request(state["seq"])]  # 下一帧，或重发被丢/错序的那一帧请求
        return []

    def _file_request(self, seq: int) -> CarveraFrame:
        """生成“请发第 seq 帧”请求（0xB3，负载为 4 字节帧序号）。"""
        return CarveraFrame(PTYPE_FILE_DATA, seq.to_bytes(4, FRAME_BYTE_ORDER))

    def _finish_upload(self, data: bytes) -> list[CarveraFrame]:
        """上传收尾（与固件 Player.cpp upload_success 同序）：先回 0xB4 ok，文件在收尾延时后落盘，
        落盘后才推成功信息（固件原文）。"""
        state = self._upload
        if state is None:
            return []
        self._upload = None
        path = state["path"]
        end = [CarveraFrame(PTYPE_FILE_END, b"ok\r\n")]
        success = f"Info: upload success: {path}."
        if self.upload_finalize_delay_s > 0:
            self._pending_writes.append((time.monotonic() + self.upload_finalize_delay_s, path, bytes(data)))
            self._schedule_text(success, self.upload_finalize_delay_s)
            return end
        self.files[path] = data
        return end + self._text_response(f"{success}\r\n")

    # ---------- 状态/诊断文本 ----------

    def _tick_progress(self) -> None:
        """加工中每次状态查询推进一次进度，模拟真实加工过程。"""
        if self.state != "Run":
            return
        self.progress["line"] += 25
        self.progress["percent"] = min(100, self.progress["percent"] + 5)
        self.progress["remaining_s"] = max(0, self.progress["remaining_s"] - 30)
        if self.progress["percent"] >= 100:
            self.state = "Idle"
            self.spindle_rpm = 0.0

    def _probe_triggered(self) -> bool:
        """仿真无线探针触发信号：手动配置 probe_pressed，或配对成功后按周期交替模拟按下/松开。"""
        if self.probe_signal_cycle_s > 0:
            if not self.probe_paired:
                return False
            phase = (time.monotonic() - self.probe_pair_started_at) % (self.probe_signal_cycle_s * 2)
            return phase < self.probe_signal_cycle_s
        return self.probe_pressed

    def _status_text(self) -> str:
        """生成状态报文文本（<...> 格式）；加工中每次查询先推进一次进度。"""
        self._tick_progress()
        progress = self.progress
        running = self.state == "Run"
        feed = 3000.0 if running else 0.0
        axes = ("X", "Y", "Z", "A", "B")
        mpos = ",".join(f"{self.mpos[axis]:.4f}" for axis in axes)
        wpos = ",".join(f"{self.wpos[axis]:.4f}" for axis in axes)
        laser = self.laser
        return (
            f"<{self.state}"
            f"|MPos:{mpos}"
            f"|WPos:{wpos}"
            f"|F:{feed},3000.0,{float(self.feed_override)}"
            f"|S:{self.spindle_rpm},10000.0,{float(self.spindle_override)},{self.aux['dust_on']},27.0,25.0"
            f",{self.aux['auto_blow']},{self.aux['auto_bed_clean']},{self.aux['auto_ext_out']},{self.aux['static_remove']}"
            f"|T:{self.tool_number},{self.tlo:.3f}|W:{self.probe_voltage:.2f}"
            f"|L:{laser['mode']},{laser['on']},{laser['test']},{laser['power']:.1f},{laser['override']:.1f}"
            f"|P:{progress['line']},{progress['percent']},{progress['remaining_s']}"
            "|A:1|O:-1.351|" + f"H:{self.halt_reason}"
            f"|C:1,{self.factory_code},0,1"
            f"|E:0,{self.timelapse_auto},0,1234,5678|OTA:{self.ota_state},{self.ota_progress}>\n"
        )

    def _diag_text(self) -> str:
        """生成诊断报文文本（{...} 格式），反映当前各开关与告警状态。"""
        vacuum_on = 1 if self.vacuum else 0
        fan_on = 1 if self.fan else 0
        ov = self.signal_overrides
        cover_v = int(ov.get("limits.cover", 1))
        probe_v = int(ov.get("probe.probe", 1 if self._probe_triggered() else 0))
        calib_v = int(ov.get("probe.calib", 0))
        ext_in_v = int(ov.get("misc.ext_in", 0))
        estop_v = int(ov.get("estop", 1 if self.state == "Alarm" else 0))
        return (
            f"{{S:{1 if self.spindle_rpm else 0},{int(self.spindle_rpm)}"
            f"|L:{self.laser['on']},{self.laser['power']:.1f}"
            f"|V:{vacuum_on},{self.vacuum}"
            f"|F:{fan_on},{self.fan}"
            f"|G:{self.light},{self.beep},{ext_in_v},{self.ext_out},{self.ext_out_level}"
            f"|T:{self.tool_sensor_pwr}|R:{self.air}|C:{1 if self.wp_change_pwr else 0}"
            f"|E:0,0,0,0,0,{cover_v},1,0|P:{probe_v},{calib_v}"
            f"|A:0,0|I:{estop_v}"
            f"|M:{self.machinefan},{self.machinefan_power}|D:{self.air}|MQL:{self.mql}|RSSI:-37}}\n"
        )

    def _model_code(self) -> int:
        """机型名称 → 固件 Machine_Model 枚举（A1S=6 / A1SATC=5；其它按兼容映射）。"""
        name = self.model.strip().upper()
        return {"CA1": 1, "CARVERA": 1, "C1": 1, "Z1": 2, "Z1PRO": 3, "Z1_PRO": 3,
                "A1SATC": 5, "A1S": 6}.get(name, 6)

    def _link_aux_output(self, on: bool) -> None:
        """集尘/外部输出自动模式（M331.0，vacuum_mode）随主轴 M3/M5 的联动。

        固件 SpindleControl 的 M3/M5 分支按机型驱动不同开关：model 1（CARVERA）联动内置
        集尘 vacuum，A1S/A1SATC 联动外部输出 extendout（档位取
        switch.vacuum.default_on_value）；M5 只关状态不改档位，与 M852 关断语义一致。
        """
        if not self.aux["dust_on"]:
            return
        if self._model_code() == 1:
            self.vacuum = self.vacuum_on_value if on else 0
        elif on:
            self.ext_out = 1
            self.ext_out_level = self.vacuum_on_value
        else:
            self.ext_out = 0

    @staticmethod
    def _text_response(text: str) -> list[CarveraFrame]:
        """把文本包成 0x90 普通信息帧返回。"""
        return [CarveraFrame(PTYPE_NORMAL_INFO, text.encode())]
