"""设备信号目录：把设备“对外可读”的测点统一成可枚举、可读取的定义。

两种来源：
- 内置信号：随协议提供（目前只有 Carvera/Makera），键名、中文名、分组、单位与
  取值路径都在代码里维护；协议升级后字段有增减时改这里。
- 自定义点表：存在通讯项 config_json 的 ``signals`` 数组里，任意协议都可以用
  “发送一条指令 / 执行一个设备操作，再按路径或正则取值”的方式定义自己的测点。

流程里用“读取设备信号”动作勾选信号，执行时同一来源（同一个 status/diagnose
操作或同一条自定义指令）只查询一次，把结果写进运行上下文的 ``signals`` 字典，
后续用 ``${signals.键名}`` 引用。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .utils import regex_backtracking_risk, regex_within_limit, resolve_path

#: 信号键名：标准标识符（与流程变量同一套字符规则）
SIGNAL_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
#: 值的转换方式：auto 能转数字就转、number 必须是数值、text 一律按文本
SIGNAL_TYPES = {"auto", "number", "text"}
#: 自定义信号的取值方式
SOURCE_KINDS = {"request", "execute"}
#: 请求类信号的发送格式：文本 / HEX（二进制协议用）
REQUEST_ENCODINGS = {"text", "hex"}
#: 每个通讯项最多允许的自定义信号数量
MAX_CUSTOM_SIGNALS = 100
#: 错误信息里附带设备响应原文的上限
RESPONSE_PREVIEW_CHARS = 200

_INTEGER_TEXT = re.compile(r"^[+-]?\d+$")
_FLOAT_TEXT = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


class SignalError(ValueError):
    """信号定义/读取失败：消息直接面向现场工程师（中文、带信号名与原因）。"""


@dataclass(frozen=True)
class SignalDef:
    """一个设备信号：键名 + 展示信息 + 取值来源。

    ``source`` 结构：
    - ``{"kind": "execute", "operation": "status", "path": "mpos.0", "params": {}}``
    - ``{"kind": "request", "command": "AT+V?", "encoding": "text", "path": "voltage"}``
    ``path`` 与 ``regex`` 二选一；都不填表示取整个响应。
    """

    key: str
    label: str
    group: str
    source: dict[str, Any]
    unit: str = ""
    type: str = "auto"
    description: str = ""
    builtin: bool = False

    def as_dict(self) -> dict[str, Any]:
        """接口返回用的字典（不含内部字段）。"""
        return {
            "key": self.key,
            "label": self.label,
            "group": self.group,
            "unit": self.unit,
            "type": self.type,
            "description": self.description,
            "builtin": self.builtin,
            "source": self.source,
        }


# ---------------------------------------------------------------------------
# Carvera/Makera 内置信号（来源：carvera.parse_status / parse_diag 的解析结果）
# ---------------------------------------------------------------------------

def _carvera_status(
    key: str, label: str, group: str, path: str, unit: str = "", value_type: str = "auto",
    description: str = "",
) -> SignalDef:
    """构造一个来自 ``?`` 状态查询的内置信号。"""
    return SignalDef(
        key=key, label=label, group=group, unit=unit, type=value_type, description=description,
        source={"kind": "execute", "operation": "status", "path": path}, builtin=True,
    )


def _carvera_diag(
    key: str, label: str, group: str, path: str, unit: str = "", value_type: str = "auto",
    description: str = "",
) -> SignalDef:
    """构造一个来自 ``diagnose`` 诊断查询的内置信号。"""
    return SignalDef(
        key=key, label=label, group=group, unit=unit, type=value_type, description=description,
        source={"kind": "execute", "operation": "diagnose", "path": path}, builtin=True,
    )


def _build_carvera_signals() -> tuple[SignalDef, ...]:
    """Carvera 内置信号表：状态/坐标/主轴/刀具/探针/激光/进度 + 诊断。"""
    items: list[SignalDef] = [
        _carvera_status("state", "运行状态", "运行状态", "state", value_type="text"),
        _carvera_status("status_raw", "状态原文", "运行状态", "raw", value_type="text"),
        _carvera_status("halt_reason", "停机原因", "运行状态", "halt_reason"),
    ]
    for index, axis in enumerate("xyzab"):
        items.append(_carvera_status(f"mpos_{axis}", f"机械坐标 {axis.upper()}", "机械坐标", f"mpos.{index}", "mm"))
    for index, axis in enumerate("xyzab"):
        items.append(_carvera_status(f"wpos_{axis}", f"工件坐标 {axis.upper()}", "工件坐标", f"wpos.{index}", "mm"))
    items += [
        _carvera_status("feed_current", "当前进给速度", "进给", "feed.current", "mm/min"),
        _carvera_status("feed_target", "目标进给速度", "进给", "feed.target", "mm/min"),
        _carvera_status("feed_override", "进给倍率", "进给", "feed.override", "%"),
        _carvera_status("spindle_rpm", "主轴实际转速", "主轴", "spindle.current", "rpm"),
        _carvera_status("spindle_target", "主轴目标转速", "主轴", "spindle.target", "rpm"),
        _carvera_status("spindle_override", "主轴倍率", "主轴", "spindle.override", "%"),
        _carvera_status("spindle_dust_on", "主轴集尘开关", "主轴", "spindle.dust_on"),
        _carvera_status("spindle_temp", "主轴温度", "主轴", "spindle.temp", "°C"),
        _carvera_status("cabinet_temp", "电控箱温度", "主轴", "spindle.cabinet_temp", "°C"),
        _carvera_status("auto_blow", "自动吹气", "主轴", "spindle.auto_blow"),
        _carvera_status("auto_bed_clean", "台面自动清理", "主轴", "spindle.auto_bed_clean"),
        _carvera_status("auto_ext_out", "自动外部输出", "主轴", "spindle.auto_ext_out"),
        _carvera_status("static_remove", "静电清除", "主轴", "spindle.static_remove"),
        _carvera_status("tool_number", "当前刀具号", "刀具", "tool.number"),
        _carvera_status("tool_tlo", "刀具长度补偿", "刀具", "tool.tlo", "mm"),
        _carvera_status("tool_next_number", "下一把刀具号", "刀具", "tool.next_number"),
        _carvera_status("probe_voltage", "探针电压", "探针与激光", "probe_voltage", "V"),
        _carvera_status("laser_mode", "激光模式", "探针与激光", "laser.mode"),
        _carvera_status("laser_on", "激光输出", "探针与激光", "laser.on"),
        _carvera_status("laser_test", "激光测试", "探针与激光", "laser.test"),
        _carvera_status("laser_power", "激光功率", "探针与激光", "laser.power", "%"),
        _carvera_status("laser_override", "激光倍率", "探针与激光", "laser.override", "%"),
        _carvera_status("progress_line", "加工行号", "加工进度", "progress.line"),
        _carvera_status("progress_percent", "加工进度", "加工进度", "progress.percent", "%"),
        _carvera_status("progress_remaining_s", "加工剩余时间", "加工进度", "progress.remaining_s", "s"),
        _carvera_status("atc", "ATC 限制", "加工进度", "atc"),
        _carvera_status("leveling_offset", "调平偏移", "加工进度", "leveling_offset", "mm"),
        _carvera_status("config_machine_code", "机器码", "配置与扩展", "config.machine_code"),
        _carvera_status("config_factory_code", "厂内设置码", "配置与扩展", "config.factory_code"),
        _carvera_status("config_inch", "英制单位", "配置与扩展", "config.inch"),
        _carvera_status("config_absolute", "绝对坐标", "配置与扩展", "config.absolute"),
        _carvera_status("ext_file_transfer", "文件传输中", "配置与扩展", "ext.file_transfer"),
        _carvera_status("ext_timelapse_auto", "自动延时录像", "配置与扩展", "ext.timelapse_auto"),
        _carvera_status("ext_timelapse_recording", "延时录像中", "配置与扩展", "ext.timelapse_recording"),
        _carvera_status("ext_tf_used_mb", "SD 卡已用", "配置与扩展", "ext.tf_used_mb", "MB"),
        _carvera_status("ext_tf_total_mb", "SD 卡容量", "配置与扩展", "ext.tf_total_mb", "MB"),
    ]
    items += [
        _carvera_diag("diag_estop", "急停状态", "诊断-安全", "estop"),
        _carvera_diag("diag_rssi", "WiFi 信号强度", "诊断-安全", "rssi", "dBm"),
        _carvera_diag("diag_limit_x_minus", "X 负限位", "诊断-限位", "limits.x_minus"),
        _carvera_diag("diag_limit_x_plus", "X 正限位", "诊断-限位", "limits.x_plus"),
        _carvera_diag("diag_limit_y_minus", "Y 负限位", "诊断-限位", "limits.y_minus"),
        _carvera_diag("diag_limit_y_plus", "Y 正限位", "诊断-限位", "limits.y_plus"),
        _carvera_diag("diag_limit_z_plus", "Z 正限位", "诊断-限位", "limits.z_plus"),
        _carvera_diag("diag_limit_a_plus", "A 正限位", "诊断-限位", "limits.a_plus"),
        _carvera_diag("diag_limit_c_plus", "C 正限位", "诊断-限位", "limits.c_plus"),
        _carvera_diag("diag_limit_cover", "舱盖开关", "诊断-限位", "limits.cover"),
        _carvera_diag("diag_spindle_on", "主轴开关", "诊断-主轴与辅助", "spindle.on"),
        _carvera_diag("diag_spindle_rpm", "主轴转速（诊断）", "诊断-主轴与辅助", "spindle.rpm", "rpm"),
        _carvera_diag("diag_laser_on", "激光开关", "诊断-主轴与辅助", "laser.on"),
        _carvera_diag("diag_laser_power", "激光功率（诊断）", "诊断-主轴与辅助", "laser.power", "%"),
        _carvera_diag("diag_vacuum_on", "集尘开关", "诊断-主轴与辅助", "vacuum.on"),
        _carvera_diag("diag_vacuum_power", "集尘功率", "诊断-主轴与辅助", "vacuum.power", "%"),
        _carvera_diag("diag_fan_on", "风扇开关", "诊断-主轴与辅助", "fan.on"),
        _carvera_diag("diag_fan_power", "风扇功率", "诊断-主轴与辅助", "fan.power", "%"),
        _carvera_diag("diag_machinefan_on", "机舱风扇开关", "诊断-主轴与辅助", "machinefan.on"),
        _carvera_diag("diag_machinefan_power", "机舱风扇功率", "诊断-主轴与辅助", "machinefan.power", "%"),
        _carvera_diag("diag_mql", "MQL 微量润滑", "诊断-主轴与辅助", "mql"),
        _carvera_diag("diag_misc_light", "照明灯", "诊断-主轴与辅助", "misc.light"),
        _carvera_diag("diag_misc_beep", "蜂鸣器", "诊断-主轴与辅助", "misc.beep"),
        # diagnose 的 G 段第 3 位（固件 switch.extendin）：外接集尘器 / 吸尘器的反馈输入，取下滤芯等告警时触发。
        # 与设备诊断页「状态监测」里的「扩展输入（集尘器）」是同一个信号
        _carvera_diag("diag_misc_ext_in", "扩展输入（集尘器）", "诊断-主轴与辅助", "misc.ext_in"),
        _carvera_diag("diag_misc_ext_out", "外部输出", "诊断-主轴与辅助", "misc.ext_out"),
        _carvera_diag("diag_misc_ext_out_level", "外部输出电平", "诊断-主轴与辅助", "misc.ext_out_level"),
        _carvera_diag("diag_air", "吹气", "诊断-主轴与辅助", "air"),
        _carvera_diag("diag_tool_sensor_pwr", "ToolSensor 供电", "诊断-探针与刀具", "tool_sensor_pwr"),
        _carvera_diag("diag_probe", "无线探针连接", "诊断-探针与刀具", "probe.probe"),
        _carvera_diag("diag_probe_calib", "无线探针校准", "诊断-探针与刀具", "probe.calib"),
        _carvera_diag("diag_probe_charge", "无线探针充电", "诊断-探针与刀具", "probe_charge"),
        _carvera_diag("diag_atc_limit", "ATC 限位", "诊断-探针与刀具", "atc.atc_limit"),
        _carvera_diag("diag_atc_tool_sensor", "ATC 刀具传感器", "诊断-探针与刀具", "atc.tool_sensor"),
        _carvera_diag("diag_raw", "诊断原文", "诊断-其他", "raw", value_type="text"),
    ]
    return tuple(items)


#: 协议类型 → 内置信号（目前只有 Carvera；其它协议用自定义点表）
BUILTIN_SIGNALS: dict[str, tuple[SignalDef, ...]] = {
    "carvera": _build_carvera_signals(),
}


# ---------------------------------------------------------------------------
# 自定义点表：校验、规范化与目录合并
# ---------------------------------------------------------------------------

def _text(value: Any, limit: int, label: str) -> str:
    """取一个去首尾空白的文本字段并检查长度。"""
    text = "" if value is None else str(value).strip()
    if len(text) > limit:
        raise SignalError(f"{label}不能超过 {limit} 个字符")
    return text


def _normalize_source(source: Any, label: str) -> dict[str, Any]:
    """校验并规范化一条信号的取值来源（request / execute）。"""
    if not isinstance(source, dict):
        raise SignalError(f"{label}的取值来源必须是 JSON 对象")
    kind = str(source.get("kind") or "request")
    if kind not in SOURCE_KINDS:
        raise SignalError(f"{label}的取值方式仅支持 request（发送请求）或 execute（设备操作）")
    path = _text(source.get("path"), 120, f"{label}的取值路径")
    pattern = _text(source.get("regex"), 200, f"{label}的正则")
    if path and pattern:
        raise SignalError(f"{label}的“取值路径”和“正则”只能填一个")
    normalized: dict[str, Any] = {"kind": kind}
    if kind == "request":
        command = _text(source.get("command"), 200, f"{label}的请求指令")
        if not command:
            raise SignalError(f"{label}需要填写请求指令")
        if "${" in command:
            raise SignalError(f"{label}的请求指令不支持 ${{变量}}（点表在运行时按固定内容发送）")
        encoding = str(source.get("encoding") or "text")
        if encoding not in REQUEST_ENCODINGS:
            raise SignalError(f"{label}的发送格式仅支持 text 或 hex")
        normalized.update({"command": command, "encoding": encoding})
    else:
        operation = _text(source.get("operation"), 64, f"{label}的设备操作名")
        if not operation:
            raise SignalError(f"{label}需要填写设备操作名（如 status、diagnose）")
        params = source.get("params") or {}
        if not isinstance(params, dict):
            raise SignalError(f"{label}的操作参数必须是 JSON 对象")
        normalized.update({"operation": operation, "params": params})
    if path:
        normalized["path"] = path
    if pattern:
        try:
            regexp = re.compile(pattern)
        except re.error as exc:
            raise SignalError(f"{label}的正则无效：{exc}") from exc
        risk = regex_backtracking_risk(pattern)
        if risk:
            raise SignalError(f"{label}的正则{risk}（例如 (a+)+、a*a*b、.*\\d+x），遇到不匹配的文本会长时间卡住，请简化写法")
        group = source.get("group")
        if group in (None, ""):
            group = 1 if regexp.groups else 0
        if isinstance(group, bool) or not isinstance(group, int):
            raise SignalError(f"{label}的捕获组必须是整数")
        if group < 0 or group > regexp.groups:
            raise SignalError(f"{label}的捕获组超出范围：正则里只有 {regexp.groups} 个捕获组（0 表示整个匹配）")
        normalized["regex"] = pattern
        normalized["group"] = group
    return normalized


def normalize_signals(protocol_type: str, signals: Any) -> list[dict[str, Any]]:
    """校验并规范化通讯项里的自定义信号数组；返回可直接存库的列表。

    ``signals`` 为空/None 返回空列表。键名必须唯一且不能与内置信号重名
    （内置信号由协议提供，改了键名会让已保存流程里的 ``${signals.x}`` 取不到值）。
    """
    if signals in (None, ""):
        return []
    if not isinstance(signals, list):
        raise SignalError("信号点表必须是数组")
    if len(signals) > MAX_CUSTOM_SIGNALS:
        raise SignalError(f"每个通讯项最多 {MAX_CUSTOM_SIGNALS} 个自定义信号")
    builtin_keys = {item.key for item in BUILTIN_SIGNALS.get(protocol_type, ())}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(signals):
        if not isinstance(item, dict):
            raise SignalError(f"第 {index + 1} 个信号必须是 JSON 对象")
        key = _text(item.get("key"), 64, f"第 {index + 1} 个信号的键名")
        if not SIGNAL_KEY_PATTERN.fullmatch(key):
            raise SignalError(f"第 {index + 1} 个信号的键名 {key!r} 不合法（字母/下划线开头，只含字母、数字、下划线）")
        if key in seen:
            raise SignalError(f"信号键名 {key} 重复")
        if key in builtin_keys:
            raise SignalError(f"信号键名 {key} 与内置信号重名，请换一个（如 custom_{key}）")
        seen.add(key)
        label = _text(item.get("label"), 80, f"信号 {key} 的显示名")
        if not label:
            raise SignalError(f"信号 {key} 需要填写显示名")
        group = _text(item.get("group"), 40, f"信号 {key} 的分组") or "自定义"
        unit = _text(item.get("unit"), 16, f"信号 {key} 的单位")
        value_type = str(item.get("type") or "auto")
        if value_type not in SIGNAL_TYPES:
            raise SignalError(f"信号 {key} 的类型仅支持 auto、number、text")
        description = _text(item.get("description"), 200, f"信号 {key} 的说明")
        result.append({
            "key": key,
            "label": label,
            "group": group,
            "unit": unit,
            "type": value_type,
            "description": description,
            "source": _normalize_source(item.get("source"), f"信号 {key}"),
        })
    return result


def signal_defs(protocol_type: str, config: dict[str, Any] | None) -> list[SignalDef]:
    """取一个通讯项的完整信号目录：内置信号 + 自定义点表（自定义在后）。"""
    config = config if isinstance(config, dict) else {}
    definitions = list(BUILTIN_SIGNALS.get(protocol_type, ()))
    try:
        custom = normalize_signals(protocol_type, config.get("signals"))
    except SignalError as exc:
        raise SignalError(f"通讯项的信号点表不合法：{exc}") from exc
    for item in custom:
        definitions.append(SignalDef(
            key=item["key"],
            label=item["label"],
            group=item["group"],
            unit=item["unit"],
            type=item["type"],
            description=item["description"],
            source=item["source"],
            builtin=False,
        ))
    return definitions


def signal_catalog(protocol_type: str, config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """接口返回用的信号目录（内置 + 自定义）。"""
    return [item.as_dict() for item in signal_defs(protocol_type, config)]


# ---------------------------------------------------------------------------
# 运行时读取
# ---------------------------------------------------------------------------

def _display(value: Any) -> str:
    """把设备响应转成可读文本（对象/数组转 JSON，字节转 HEX）。"""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex(" ").upper()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _preview(value: Any) -> str:
    """错误信息里的响应预览：截断，避免把整段应答写进数据库。"""
    text = _display(value)
    if len(text) <= RESPONSE_PREVIEW_CHARS:
        return text
    return f"{text[:RESPONSE_PREVIEW_CHARS]}…（共 {len(text)} 字符）"


def _number(value: Any) -> int | float | None:
    """把值转成数值：整数/有限浮点原样，数字文本按十进制解析，其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if _INTEGER_TEXT.fullmatch(text):
            return int(text)
        if _FLOAT_TEXT.fullmatch(text):
            return float(text)
    return None


def _typed(signal: SignalDef, value: Any) -> Any:
    """按信号声明的类型转换取值；number 取不到数值时抛 SignalError。"""
    if signal.type == "text":
        return "" if value is None else _display(value)
    if signal.type == "number":
        number = _number(value)
        if number is None:
            raise SignalError(f"信号“{signal.label}”的值 {_preview(value)} 不是数值")
        return number
    if isinstance(value, str):
        number = _number(value)
        if number is not None:
            return number
    return value


def extract_signal(signal: SignalDef, result: Any) -> Any:
    """从一个设备响应里按信号定义取值（路径 / 正则 / 整个结果）。"""
    source = signal.source
    path = str(source.get("path") or "")
    pattern = str(source.get("regex") or "")
    if path:
        root = result if isinstance(result, (dict, list)) else {"value": result}
        try:
            value = resolve_path(root, path)
        except KeyError:
            raise SignalError(
                f"信号“{signal.label}”的取值路径 {path} 在设备响应里不存在（响应：{_preview(result)}）"
            ) from None
    elif pattern:
        text = _display(result)
        try:
            match = regex_within_limit(pattern, text)
        except ValueError as exc:  # 升级前存下的正则回溯量会失控：不去匹配
            raise SignalError(f"信号“{signal.label}”的{exc}") from exc
        if match is None:
            raise SignalError(f"信号“{signal.label}”的正则没有匹配到内容（响应：{_preview(result)}）")
        group = source.get("group")
        group = int(group) if isinstance(group, int) else (1 if match.re.groups else 0)
        try:
            value = match.group(group)
        except (IndexError, re.error):
            raise SignalError(f"信号“{signal.label}”的正则捕获组 {group} 不可用") from None
        if value is None:
            raise SignalError(f"信号“{signal.label}”的捕获组 {group} 没有参与匹配")
    else:
        value = result
    return _typed(signal, value)


def read_signals(
    protocol: Any,
    protocol_type: str,
    config: dict[str, Any] | None,
    keys: list[str],
    timeout_ms: int = 2000,
) -> dict[str, Any]:
    """读取一组设备信号：按来源分组，每组只查询一次，返回 ``{键名: 值}``。

    - 同一个 status / diagnose / 自定义指令在一次读取里只发一次；
    - 任一信号取不到值都按失败抛出 SignalError（带信号中文名与设备响应预览），
      避免流程拿着 None 继续断言；
    - timeout_ms 是每次查询的时限（由调用方按测试项剩余预算传入）。
    """
    if not isinstance(keys, list) or not keys:
        raise SignalError("至少选择一个设备信号")
    definitions = {item.key: item for item in signal_defs(protocol_type, config)}
    requested: list[SignalDef] = []
    seen: set[str] = set()
    for key in keys:
        name = str(key)
        if name in seen:
            continue
        seen.add(name)
        signal = definitions.get(name)
        if signal is None:
            raise SignalError(f"信号 {name} 不存在（通讯项的信号点表可能已被修改，请在流程里重新选择）")
        requested.append(signal)

    groups: dict[tuple[Any, ...], list[SignalDef]] = {}
    for signal in requested:
        source = signal.source
        if source.get("kind") == "execute":
            source_key = (
                "execute",
                str(source.get("operation") or ""),
                json.dumps(source.get("params") or {}, ensure_ascii=False, sort_keys=True, default=str),
            )
        else:
            source_key = ("request", str(source.get("command") or ""), str(source.get("encoding") or "text"))
        groups.setdefault(source_key, []).append(signal)

    timeout = max(1, int(timeout_ms))
    values: dict[str, Any] = {}
    for source_key, group in groups.items():
        labels = "、".join(f"“{item.label}”" for item in group[:3]) + ("等" if len(group) > 3 else "")
        if source_key[0] == "execute":
            operation = source_key[1]
            params = json.loads(source_key[2]) if source_key[2] else {}
            # 协议各自读取 timeout_ms（Carvera 用它控制应答等待；不认识的协议会忽略这个键）
            params = {**params, "timeout_ms": timeout}
            try:
                result = protocol.execute(operation, params)
            except Exception as exc:  # noqa: BLE001 - 统一转成现场可读的信号错误
                raise SignalError(f"读取信号 {labels} 失败（{operation}）：{exc}") from exc
        else:
            command = source_key[1]
            encoding = source_key[2] or "text"
            try:
                result = protocol.request(command, encoding, timeout)
            except Exception as exc:  # noqa: BLE001
                raise SignalError(f"读取信号 {labels} 失败（{command}）：{exc}") from exc
        for signal in group:
            values[signal.key] = extract_signal(signal, result)
    return values
