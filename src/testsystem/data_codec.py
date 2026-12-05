"""数据编解码：低代码页面的十进制输入 ⇄ 设备字节流之间的双向转换。

低代码页面统一用十进制/文本描述数据，协议层按通讯配置决定实际字节格式：
- 下发（encode_payload）：text/json 直接编码；decimal 按 send_type（uint16 等）、
  字节序、缩放系数打包为二进制；hex 为旧版兼容入口；
- 响应（decode_payload）：text/json 直接解析；decimal 按 receive_type/字节序/偏移/
  截取长度解包并缩放，单值返回标量、多值返回列表；hex 输出大写十六进制串。

所有配置错误抛 DataCodecError（ValueError 子类），保存协议配置时由 validate_codec_config 预检。

结构化帧（文件后半部分）：build_frame 按字段表组帧（数值 / HEX / 自动校验 / 自动长度），
parse_frame 按字段表拆帧（帧头与校验核对、多字段命名解析），供测试项动作的
“结构化帧”下发格式与“按字段拆分”响应解析使用。
"""
from __future__ import annotations

import codecs
import json
import math
import re
import struct
from decimal import Decimal, InvalidOperation
from typing import Any

from .carvera import crc16
from .utils import render_template, resolve_path


class DataCodecError(ValueError):
    """编解码配置或数据错误（消息面向用户，可直接展示）。"""


def _encode_text(text: str, charset: str) -> bytes:
    """按配置的字符编码转字节；编码名无效（LookupError）转成可读的配置错误。"""
    try:
        return text.encode(charset)
    except LookupError as exc:
        raise DataCodecError(f"字符编码不支持：{charset!r}（{exc}），请在通讯配置里改用 utf-8/gbk 等常见编码") from exc


def _decode_text(data: bytes, charset: str, errors: str = "strict") -> str:
    """按配置的字符编码解析字节；编码名无效（LookupError）转成可读的配置错误。"""
    try:
        return data.decode(charset, errors=errors)
    except LookupError as exc:
        raise DataCodecError(f"字符编码不支持：{charset!r}（{exc}），请在通讯配置里改用 utf-8/gbk 等常见编码") from exc


# 十进制数值与 struct 打包格式的映射（整数/浮点、位宽、符号）
VALUE_FORMATS = {
    "uint8": "B",
    "int8": "b",
    "uint16": "H",
    "int16": "h",
    "uint32": "I",
    "int32": "i",
    "float32": "f",
    "float64": "d",
}
SEND_FORMATS = {"text", "decimal", "json", "hex"}
RECEIVE_FORMATS = {"text", "decimal", "json", "hex"}

#: 动作级可覆盖的编解码配置键（与通讯配置页“下发编码 / 响应解析”的同名字段）。
#: 测试项的动作可通过 options 临时覆盖其中任意几项，不填就沿用通讯配置。
CODEC_OVERRIDE_KEYS = frozenset({
    "send_format", "send_type", "send_byte_order", "send_scale",
    "receive_format", "receive_type", "receive_byte_order", "receive_offset", "receive_length", "receive_scale",
})
#: 测试项动作可选的下发 / 响应格式；config 表示沿用通讯项里的编解码配置
ACTION_SEND_MODES = frozenset({"config", "decimal", "frame", "text", "json"})
ACTION_RECEIVE_MODES = frozenset({"config", "decimal", "fields", "text", "json", "hex"})


def _decimal_values(data: Any) -> list[Decimal]:
    """把输入解析为 Decimal 列表：支持标量、列表、以及逗号/空白分隔的字符串。

    用 Decimal 而不是 float 解析，避免二进制浮点误差在“×缩放系数”后被放大成错值。
    """
    raw_values = data if isinstance(data, (list, tuple)) else None
    if raw_values is None and isinstance(data, str):
        text = data.strip()
        if not text:
            raise DataCodecError("十进制下发数据不能为空")
        raw_values = [part for part in re.split(r"[,，\s]+", text) if part]
    if raw_values is None:
        raw_values = [data]
    if not raw_values:
        raise DataCodecError("十进制下发数据不能为空")
    values = []
    for raw in raw_values:
        if isinstance(raw, bool):
            raise DataCodecError("布尔值不能作为十进制数值下发")
        try:
            value = Decimal(str(raw).strip())
        except (InvalidOperation, ValueError) as exc:
            raise DataCodecError(f"仅支持十进制数值，无法解析：{raw!r}") from exc
        if not value.is_finite():
            raise DataCodecError("数值不能是 NaN 或无穷大")
        values.append(value)
    return values


def _scaled_numbers(data: Any, scale: Any) -> list[Decimal]:
    """解析十进制输入并乘以缩放系数（如温度 25.6℃ × 10 = 256 下发）。"""
    try:
        factor = Decimal(str(scale))
    except InvalidOperation as exc:
        raise DataCodecError("数值缩放系数无效") from exc
    if not factor.is_finite():
        raise DataCodecError("数值缩放系数必须是有限数值")
    return [value * factor for value in _decimal_values(data)]


def encode_payload(data: Any, config: dict[str, Any], legacy_encoding: str | None = None) -> bytes:
    """按协议配置把动作数据编码为待发送字节；legacy_encoding 兼容 v1 流程动作里的 encoding 字段。

    data 已经是 bytes（如结构化帧 build_frame 的结果）时原样返回，不再编码。
    """
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    charset = str(config.get("encoding", "utf-8"))
    data_format = legacy_encoding or str(config.get("send_format", "text"))
    if data_format == "text":
        return _encode_text(str(data), charset)
    if data_format == "json":
        return _encode_text(json.dumps(data, ensure_ascii=False), charset)
    if data_format == "hex":
        if not isinstance(data, str):
            raise DataCodecError("旧版 HEX 发送数据必须是字符串")
        try:
            return bytes.fromhex(data)
        except ValueError as exc:
            raise DataCodecError(f"旧版 HEX 数据格式错误：{exc}") from exc
    if data_format != "decimal":
        raise DataCodecError(f"不支持的下发格式：{data_format}")
    value_type = str(config.get("send_type", "uint16"))
    byte_order = str(config.get("send_byte_order", "big"))
    _validate_type_and_order(value_type, byte_order)
    return _pack_numbers(value_type, byte_order, _scaled_numbers(data, config.get("send_scale", 1)))


def _pack_numbers(value_type: str, byte_order: str, numbers: list[Decimal]) -> bytes:
    """把已缩放的十进制数按类型与字节序打包（整型拒绝非整数，防止 struct 静默截断）。"""
    converted: list[int | float] = []
    if value_type.startswith("float"):
        converted = [float(value) for value in numbers]
    else:
        for value in numbers:
            integer = int(value)
            if value != integer:
                raise DataCodecError(f"{value_type} 不能保存非整数：{value}")
            converted.append(integer)
    try:
        return struct.pack((">" if byte_order == "big" else "<") + VALUE_FORMATS[value_type] * len(converted), *converted)
    except (struct.error, OverflowError) as exc:
        raise DataCodecError(f"数值超出 {value_type} 可表示范围：{exc}") from exc


def decode_payload(data: bytes, config: dict[str, Any], legacy_format: str | None = None) -> Any:
    """把设备返回字节解析为断言可用的值；兼容旧字段名 response_format。

    decimal 模式支持偏移/截取（跳过帧头帧尾）与缩放还原；单值返回标量便于直接断言。
    raw 为内部格式（不出现在通讯配置的选项里）：原样返回字节，供“按字段拆分”的 parse_frame 使用。
    """
    charset = str(config.get("encoding", "utf-8"))
    data_format = legacy_format or str(config.get("receive_format") or config.get("response_format", "text"))
    if data_format == "raw":
        return data
    if data_format == "hex":
        return data.hex(" ").upper()
    if data_format == "text":
        return _decode_text(data, charset, errors="replace").strip()
    if data_format == "json":
        try:
            return json.loads(_decode_text(data, charset).strip())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DataCodecError(f"响应不是合法 JSON：{exc}") from exc
    if data_format != "decimal":
        raise DataCodecError(f"不支持的响应格式：{data_format}")

    value_type = str(config.get("receive_type", "uint16"))
    byte_order = str(config.get("receive_byte_order", "big"))
    _validate_type_and_order(value_type, byte_order)
    offset = _nonnegative_int(config.get("receive_offset", 0), "响应偏移")
    length = _nonnegative_int(config.get("receive_length", 0), "响应截取长度")
    if offset > len(data):
        raise DataCodecError(f"响应偏移 {offset} 超过实际字节数 {len(data)}")
    payload = data[offset:] if length == 0 else data[offset:offset + length]
    if length and len(payload) != length:
        # 配置了截取长度就必须收满：半包/截断时静默按短数据解析会得出“看起来合法”的错误数值
        raise DataCodecError(
            f"响应数据不足：配置截取 {length} 字节，从偏移 {offset} 起实际只有 {len(payload)} 字节"
            "（检查帧间隔/接收超时配置，或设备是否分片发送）"
        )
    item_size = struct.calcsize(VALUE_FORMATS[value_type])
    if not payload or len(payload) % item_size:
        raise DataCodecError(f"响应数据 {len(payload)} 字节，不能按 {value_type}（{item_size} 字节）完整解析")
    order = ">" if byte_order == "big" else "<"
    values = [item[0] for item in struct.iter_unpack(order + VALUE_FORMATS[value_type], payload)]
    try:
        scale = float(config.get("receive_scale", 1))
    except (TypeError, ValueError, OverflowError) as exc:
        raise DataCodecError("响应缩放系数无效") from exc
    if not math.isfinite(scale):
        raise DataCodecError("响应缩放系数必须是有限数值")
    return [_scaled_value(value, scale) for value in values] if len(values) > 1 else _scaled_value(values[0], scale)


def _scaled_value(value: float, scale: float) -> float:
    """响应值 × 缩放系数：按十进制相乘后再转浮点。

    直接用浮点相乘会得到 123 × 0.1 = 12.300000000000001 这类误差，“等于 12.3”的断言就会误判。
    """
    if scale == 1:
        return value
    try:
        return float(Decimal(str(value)) * Decimal(str(scale)))
    except InvalidOperation:
        return value * scale


def _validate_type_and_order(value_type: str, byte_order: str) -> None:
    """校验数值类型与字节序的合法性。"""
    if value_type not in VALUE_FORMATS:
        raise DataCodecError(f"不支持的数据类型：{value_type}")
    if byte_order not in {"big", "little"}:
        raise DataCodecError("字节序仅支持 big 或 little")


def _nonnegative_int(value: Any, label: str) -> int:
    """非负整数校验（拒绝布尔与小数），label 用于错误消息定位字段。"""
    if isinstance(value, bool):
        raise DataCodecError(f"{label}必须是非负整数")
    if isinstance(value, float) and not math.isfinite(value):
        raise DataCodecError(f"{label}必须是非负整数")
    try:
        number = int(value)
        integral = number == value
    except (TypeError, ValueError, OverflowError) as exc:
        raise DataCodecError(f"{label}必须是非负整数") from exc
    if number < 0 or not integral:
        raise DataCodecError(f"{label}必须是非负整数")
    return number


def validate_codec_config(config: dict[str, Any]) -> None:
    """保存协议配置前的预检：格式合法、数值类型/字节序/偏移/缩放可用（用样例值试算）、字符编码存在。"""
    send_format = str(config.get("send_format", "text"))
    receive_format = str(config.get("receive_format") or config.get("response_format", "text"))
    if send_format not in SEND_FORMATS:
        raise DataCodecError("下发格式仅支持 text、decimal 或 json")
    if receive_format not in RECEIVE_FORMATS:
        raise DataCodecError("响应格式仅支持 text、decimal、json 或 hex")
    charset = str(config.get("encoding", "utf-8"))
    try:
        codecs.lookup(charset)
    except LookupError as exc:
        # 编码名错了保存时不拦，运行期才会抛 LookupError 并中断整条流程
        raise DataCodecError(f"字符编码不支持：{charset!r}（{exc}），请改用 utf-8/gbk 等常见编码") from exc
    if send_format == "decimal":
        _validate_type_and_order(str(config.get("send_type", "uint16")), str(config.get("send_byte_order", "big")))
        _scaled_numbers(0, config.get("send_scale", 1))
    if receive_format == "decimal":
        _validate_type_and_order(
            str(config.get("receive_type", "uint16")), str(config.get("receive_byte_order", "big"))
        )
        _nonnegative_int(config.get("receive_offset", 0), "响应偏移")
        _nonnegative_int(config.get("receive_length", 0), "响应截取长度")
        try:
            scale = float(config.get("receive_scale", 1))
        except (TypeError, ValueError, OverflowError) as exc:
            raise DataCodecError("响应缩放系数无效") from exc
        if not math.isfinite(scale):
            raise DataCodecError("响应缩放系数必须是有限数值")


# ---------- 结构化帧：按字段表组帧 / 按字段表拆帧 ----------

#: 结构化帧的字段类型：数值类型 + HEX 字节 + 自动计算的校验与长度
FRAME_FIELD_TYPES = set(VALUE_FORMATS) | {"hex", "checksum", "length"}
#: CRC16 校验算法名 → carvera.crc16 的变体名（共用同一份查表实现）
CRC16_ALGORITHMS = {
    "crc16_modbus": "modbus",
    "crc16_xmodem": "xmodem",
    "crc16_ccitt_false": "ccitt-false",
    "crc16_arc": "arc",
}
#: 校验算法 → 占用字节数（1 字节的累加和/异或；2 字节的 CRC16）
CHECKSUM_SIZES = {"sum8": 1, "xor8": 1, **{name: 2 for name in CRC16_ALGORITHMS}}
#: 字段表里最多容纳的字段数与单帧最大字节数（防止误配置拼出超长帧）
FRAME_MAX_FIELDS = 64
FRAME_MAX_BYTES = 4096
# 拆帧结果的键（字段名）：标识符；raw_hex 为系统保留，存放原始数据的十六进制
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RESERVED_FIELD_NAME = "raw_hex"
_PLACEHOLDER = re.compile(r"\$\{([^{}]+)\}")


def _hex_bytes(value: Any, label: str) -> bytes:
    """解析 HEX 字段（如 "AA 55"）：忽略空格与逗号，字符数必须是偶数。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DataCodecError(f"{label}不能为空")
    text = re.sub(r"[\s,，]", "", str(value))
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise DataCodecError(f"{label}不是合法的 HEX（如 AA 55）：{value!r}") from exc


def _field_label(field: dict[str, Any], index: int) -> str:
    """字段在报错消息里的称呼：优先用用户填的名称，否则“第 N 个字段”。"""
    return str(field.get("label") or field.get("name") or f"第 {index + 1} 个字段")


def _field_value(field: dict[str, Any], context: dict[str, Any], label: str) -> Any:
    """取字段的值并解析 ${变量}；变量未定义时明确报错，而不是留空拼出一个错的帧。"""
    raw = field.get("value")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise DataCodecError(f"{label}的值不能为空")
    if isinstance(raw, str):
        for match in _PLACEHOLDER.finditer(raw):
            name = match.group(1).strip()
            try:
                resolve_path(context, name)
            except KeyError:
                raise DataCodecError(f"{label}引用的变量 {name} 未定义") from None
        raw = render_template(raw, context)
        if raw is None:
            raise DataCodecError(f"{label}的值不能为空")
    return raw


def _checksum_bytes(covered: bytes, algorithm: str, byte_order: str = "big") -> bytes:
    """按算法计算校验值：sum8 / xor8 得 1 字节，CRC16 各变体得 2 字节（按字节序排列）。"""
    if algorithm == "sum8":
        return bytes([sum(covered) & 0xFF])
    if algorithm == "xor8":
        value = 0
        for byte in covered:
            value ^= byte
        return bytes([value])
    if algorithm in CRC16_ALGORITHMS:
        return crc16(covered, CRC16_ALGORITHMS[algorithm]).to_bytes(2, "big" if byte_order == "big" else "little")
    raise DataCodecError(f"不支持的校验算法：{algorithm}")


def _byte_order(field: dict[str, Any], label: str) -> str:
    order = str(field.get("byte_order", "big"))
    if order not in {"big", "little"}:
        raise DataCodecError(f"{label}的字节序仅支持 big 或 little")
    return order


def build_frame(frame: dict[str, Any], context: dict[str, Any]) -> bytes:
    """按字段表组帧（测试项“结构化帧”下发格式的执行入口，预览接口也用它）。

    数值字段按类型/字节序/缩放打包，HEX 字段原样写入；checksum / length 字段根据前面已生成的
    字节自动计算（from 指定从第几个字节开始算，默认从 0 开始）。value 支持 ${变量}。
    """
    fields = frame.get("fields") if isinstance(frame, dict) else None
    if not isinstance(fields, list) or not fields:
        raise DataCodecError("结构化帧至少需要一个字段")
    buffer = bytearray()
    for index, field in enumerate(fields):
        if not isinstance(field, dict):
            raise DataCodecError(f"第 {index + 1} 个字段必须是对象")
        label = _field_label(field, index)
        kind = str(field.get("type", "uint8"))
        if kind not in FRAME_FIELD_TYPES:
            raise DataCodecError(f"{label}的字段类型不支持：{kind}")
        start = 0
        if kind in {"checksum", "length"}:
            start = _nonnegative_int(field.get("from", 0), f"{label}的起始字节")
            if start >= len(buffer):
                raise DataCodecError(f"{label}的起始字节 {start} 超出它前面可用的 {len(buffer)} 个字节")
        if kind == "hex":
            buffer += _hex_bytes(_field_value(field, context, label), label)
        elif kind == "checksum":
            buffer += _checksum_bytes(bytes(buffer[start:]), str(field.get("algorithm", "sum8")), _byte_order(field, label))
        elif kind == "length":
            length = len(buffer) - start
            if length > 255:
                raise DataCodecError(f"{label}：要统计的字节数 {length} 超过 255")
            buffer.append(length)
        else:
            order = _byte_order(field, label)
            numbers = _scaled_numbers(_field_value(field, context, label), field.get("scale", 1))
            if len(numbers) != 1:
                raise DataCodecError(f"{label}只能填一个数值")
            buffer += _pack_numbers(kind, order, numbers)
        if len(buffer) > FRAME_MAX_BYTES:
            raise DataCodecError(f"结构化帧超过 {FRAME_MAX_BYTES} 字节")
    return bytes(buffer)


def parse_frame(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """按字段表拆解响应帧：先核对帧头与校验字节，再把各字段按类型/字节序/缩放解成命名数值。

    返回 {字段名: 数值, …, raw_hex: "AA 55 …"}；帧头或校验不符、字段超出响应长度都抛
    DataCodecError，由执行器转为该测试项失败（消息即原因）。
    """
    if not isinstance(spec, dict):
        raise DataCodecError("拆分规则必须是 JSON 对象")
    if not data:
        raise DataCodecError("没有收到数据，无法按字段拆分")
    cursor = 0
    header = spec.get("header")
    if header not in (None, ""):
        expected = _hex_bytes(header, "帧头")
        if not data.startswith(expected):
            raise DataCodecError(
                f"响应帧头不符：期望 {expected.hex(' ').upper()}，实际 {data[:len(expected)].hex(' ').upper()}"
            )
        cursor = len(expected)
    checksum = spec.get("checksum")
    if checksum:
        algorithm = str(checksum.get("algorithm") or "")
        if algorithm not in CHECKSUM_SIZES:
            raise DataCodecError(f"不支持的校验算法：{algorithm}")
        size = CHECKSUM_SIZES[algorithm]
        position = len(data) - size if int(checksum.get("offset", -1)) < 0 else int(checksum.get("offset", -1))
        if position < 0 or position + size > len(data):
            raise DataCodecError(f"校验字节的位置 {position} 超出响应长度 {len(data)}")
        start = _nonnegative_int(checksum.get("from", 0), "校验起始字节")
        if start > position:
            raise DataCodecError(f"校验起始字节 {start} 不能在校验位置 {position} 之后")
        order = str(checksum.get("byte_order", "big"))
        if order not in {"big", "little"}:
            raise DataCodecError("校验字节序仅支持 big 或 little")
        computed = _checksum_bytes(data[start:position], algorithm, order)
        actual = data[position:position + size]
        if computed != actual:
            raise DataCodecError(
                f"响应校验不符：按 {algorithm} 计算得 {computed.hex(' ').upper()}，帧内为 {actual.hex(' ').upper()}"
            )
    result: dict[str, Any] = {}
    fields = spec.get("fields")
    if not isinstance(fields, list) or not fields:
        raise DataCodecError("拆分规则至少需要一个字段")
    for index, field in enumerate(fields):
        if not isinstance(field, dict):
            raise DataCodecError(f"第 {index + 1} 个字段必须是对象")
        name = str(field.get("name") or f"field_{index + 1}")
        kind = str(field.get("type", "uint8"))
        if kind not in VALUE_FORMATS:
            raise DataCodecError(f"字段 {name} 的类型不支持：{kind}")
        order = _byte_order(field, f"字段 {name}")
        if field.get("offset") not in (None, ""):
            cursor = _nonnegative_int(field["offset"], f"字段 {name} 的位置")
        size = struct.calcsize(VALUE_FORMATS[kind])
        if cursor + size > len(data):
            raise DataCodecError(f"字段 {name} 超出响应长度：位置 {cursor} 需要 {size} 字节，实际共 {len(data)} 字节")
        (value,) = struct.unpack((">" if order == "big" else "<") + VALUE_FORMATS[kind], data[cursor:cursor + size])
        cursor += size
        try:
            scale = float(field.get("scale", 1))
        except (TypeError, ValueError, OverflowError) as exc:
            raise DataCodecError(f"字段 {name} 的缩放系数无效") from exc
        if not math.isfinite(scale):
            raise DataCodecError(f"字段 {name} 的缩放系数必须是有限数值")
        result[name] = _scaled_value(value, scale)
    result[RESERVED_FIELD_NAME] = data.hex(" ").upper()
    return result


def validate_frame_spec(frame: Any, path: str) -> None:
    """保存流程时校验结构化帧的字段表；固定值会试算一次，提前暴露超范围、非整数等错误。"""
    fields = frame.get("fields") if isinstance(frame, dict) else None
    if not isinstance(fields, list) or not fields:
        raise DataCodecError(f"{path} 至少需要一个字段")
    if len(fields) > FRAME_MAX_FIELDS:
        raise DataCodecError(f"{path} 最多 {FRAME_MAX_FIELDS} 个字段")
    for index, field in enumerate(fields):
        where = f"{path}.fields[{index}]"
        if not isinstance(field, dict):
            raise DataCodecError(f"{where} 必须是对象")
        kind = str(field.get("type", "uint8"))
        if kind not in FRAME_FIELD_TYPES:
            raise DataCodecError(f"{where}.type 不支持：{kind}")
        if kind in {"checksum", "length"}:
            _nonnegative_int(field.get("from", 0), f"{where}.from（起始字节）")
            if kind == "checksum":
                if str(field.get("algorithm", "sum8")) not in CHECKSUM_SIZES:
                    raise DataCodecError(f"{where}.algorithm 不支持：{field.get('algorithm')!r}")
                _byte_order(field, where)
            continue
        value = field.get("value")
        if value is None or (isinstance(value, str) and not value.strip()):
            raise DataCodecError(f"{where}.value 不能为空")
        if isinstance(value, str) and "${" in value:
            continue  # 变量留到运行时解析
        try:
            if kind == "hex":
                _hex_bytes(value, "字段")
            else:
                numbers = _scaled_numbers(value, field.get("scale", 1))
                if len(numbers) != 1:
                    raise DataCodecError("只能填一个数值")
                _pack_numbers(kind, _byte_order(field, where), numbers)
        except DataCodecError as exc:
            raise DataCodecError(f"{where}（{_field_label(field, index)}）：{exc}") from exc


def validate_parse_spec(parse: Any, path: str) -> None:
    """保存流程时校验“按字段拆分”的规则：帧头 HEX、校验算法与位置、字段名与类型。"""
    if not isinstance(parse, dict):
        raise DataCodecError(f"{path} 必须是 JSON 对象")
    header = parse.get("header")
    if header not in (None, ""):
        _hex_bytes(header, f"{path}.header（帧头）")
    checksum = parse.get("checksum")
    if checksum:
        if not isinstance(checksum, dict):
            raise DataCodecError(f"{path}.checksum 必须是 JSON 对象")
        algorithm = str(checksum.get("algorithm") or "")
        if algorithm not in CHECKSUM_SIZES:
            raise DataCodecError(f"{path}.checksum.algorithm 不支持：{checksum.get('algorithm')!r}")
        offset = checksum.get("offset", -1)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < -1:
            raise DataCodecError(f"{path}.checksum.offset 必须是不小于 -1 的整数（-1 表示帧尾）")
        if offset != -1:
            _nonnegative_int(offset, f"{path}.checksum.offset（校验位置）")
        start = _nonnegative_int(checksum.get("from", 0), f"{path}.checksum.from（校验起始字节）")
        if offset != -1 and start > offset:
            raise DataCodecError(f"{path}.checksum.from 不能大于校验位置 offset")
        if str(checksum.get("byte_order", "big")) not in {"big", "little"}:
            raise DataCodecError(f"{path}.checksum.byte_order 仅支持 big 或 little")
    fields = parse.get("fields")
    if not isinstance(fields, list) or not fields:
        raise DataCodecError(f"{path}.fields 至少需要一个字段")
    if len(fields) > FRAME_MAX_FIELDS:
        raise DataCodecError(f"{path}.fields 最多 {FRAME_MAX_FIELDS} 个字段")
    for index, field in enumerate(fields):
        where = f"{path}.fields[{index}]"
        if not isinstance(field, dict):
            raise DataCodecError(f"{where} 必须是对象")
        name = str(field.get("name", "")).strip()
        if not FIELD_NAME_PATTERN.fullmatch(name):
            raise DataCodecError(f"{where}.name 需以字母或下划线开头，仅含字母、数字、下划线")
        if name == RESERVED_FIELD_NAME:
            raise DataCodecError(f"{where}.name 不能用 {RESERVED_FIELD_NAME}（系统保留，存放原始数据）")
        kind = str(field.get("type", "uint8"))
        if kind not in VALUE_FORMATS:
            raise DataCodecError(f"{where}.type 不支持：{kind}")
        _byte_order(field, where)
        if field.get("offset") not in (None, ""):
            _nonnegative_int(field["offset"], f"{where}.offset（字节位置）")
        try:
            scale = float(field.get("scale", 1))
        except (TypeError, ValueError, OverflowError) as exc:
            raise DataCodecError(f"{where}.scale 无效") from exc
        if not math.isfinite(scale):
            raise DataCodecError(f"{where}.scale 必须是有限数值")
