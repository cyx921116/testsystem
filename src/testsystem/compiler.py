"""v1（步骤式）流程编译器：校验 + 规范化低代码流程 JSON，并分派 v2 控制流流程。

保存流程前必须通过编译：
- 编译失败抛出 ``ScriptValidationError``，携带全部错误（前端逐条展示）；
- 编译成功返回规范化后的定义（补默认值、裁剪空白），随后固化版本存入 scripts 表；
- ``schema_version == 2`` 的流程转交 control_compiler（条件/循环/并行/子流程）。
支持的动作类型、断言操作符、协议清单都在这里定义，是前后端共用的协议字典。
"""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Callable, Iterator

from .data_codec import (
    ACTION_RECEIVE_MODES,
    ACTION_SEND_MODES,
    CODEC_OVERRIDE_KEYS,
    DataCodecError,
    validate_codec_config,
    validate_frame_spec,
    validate_parse_spec,
)

from .signals import SIGNAL_KEY_PATTERN, SignalError, signal_catalog
from .utils import calc_expression_error, regex_backtracking_risk

# 支持的通讯协议（与 protocols.py 的驱动一一对应）
SUPPORTED_PROTOCOLS = {
    "simulator",
    "serial",
    "can",
    "tcp",
    "modbus",
    "bluetooth",
    "wifi",
    "mqtt",
    "jlink",
    "carvera",
}
# 动作类型：收发/执行设备操作/读取设备信号/变量赋值/计算表达式/文本提数/探针地址分配/断言/延时/固件烧录/打印变量/人工确认/人工输入/摄像头实时画面
ACTION_TYPES = {"request", "send", "receive", "execute", "read_signals", "set", "calc", "extract", "probe_alloc", "assert", "sleep", "flash", "print", "confirm", "input", "camera_view", "ble_provision", "foreach", "manual_jog"}
# 人工交互（confirm/input）超时上限：1 小时（等员工操作的等待不该受测试项 timeout_ms 那种短时限约束）
INTERACTION_TIMEOUT_MAX_MS = 3600000
#: “文本提数”存入变量的方式：auto 能转成数字的转数值、其余保持文本；number 必须是数值；text 一律保持文本
EXTRACT_VALUE_TYPES = {"auto", "number", "text"}
#: “人工输入数值”的弹窗形式：yes_no 是 / 否 两个按钮（是记 1、否记 0）；number 数值输入框。
#: 不写（或写 auto）由前端按范围 / 单位 / 提示文字自动判断，见前端 lib/inputMode.ts
INPUT_MODES = {"auto", "yes_no", "number", "text"}
# 断言操作符（assert 动作的判定方式）
ASSERT_OPERATORS = {
    "equals",
    "not_equals",
    "contains",
    "not_contains",
    "regex",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "truthy",
    "exists",
}
# 步骤/节点 ID：字母开头，≤40 位
ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
# 人工弹窗设备诊断参数 key：分组前缀（control/monitor/info）+ 参数键
DIAGNOSTIC_PARAM_PATTERN = re.compile(r"^(control|monitor|info):[a-z0-9_]+$")
DIAGNOSTIC_PARAMS_MAX = 64
# 变量名：标准标识符
VARIABLE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 工站编号：与 MES 主数据 code 同规则
STATION_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# 设备地址：IPv4 / 主机名（摄像头画面弹窗的 host 字段；含 ${} 模板的不在此校验）
_HOST_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?$")


class ScriptValidationError(ValueError):
    """编译失败：errors 为逐条错误描述（含字段路径），整体消息用中文分号连接。"""

    def __init__(self, errors: list[str]):
        """保存逐条错误列表；整体消息用中文分号连接。"""
        super().__init__("；".join(errors))
        self.errors = errors


def _normalize_disabled(node: dict[str, Any], path: str, errors: list[str]) -> None:
    """校验并规范化屏蔽标记 ``disabled``（true = 执行时跳过；用于测试项与动作两级）。

    只允许布尔值：缺省或 false 直接去掉这个键，编译后的定义就是执行依据，
    执行端只认 ``disabled is True``，不必处理 0/""/"false" 这类含糊写法。
    """
    value = node.get("disabled")
    if value is None or value is False:
        node.pop("disabled", None)
        return
    if not isinstance(value, bool):
        errors.append(f"{path}.disabled 必须是布尔值（true 表示屏蔽，执行时跳过）")
        return
    node["disabled"] = True


def _normalize_max_retests(script: dict[str, Any], errors: list[str]) -> None:
    """校验并规范化流程级失败复测次数（max_retests 字段）。

    规则：字段可缺省（缺省时执行端回退到工位策略里的全局 max_retests）；
    填写时必须是 0-20 的整数，0 表示该流程失败后不允许复测。
    v1（步骤式）与 v2（控制流）编译器共用本函数，保证两种流程语义一致。
    """
    value = script.get("max_retests")
    if value is None or value == "":
        # 未配置：移除空值字段，执行时回退到工位策略
        script.pop("max_retests", None)
        return
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 20:
        errors.append("max_retests 必须是 0-20 的整数（留空表示跟随工位策略）")
        return
    script["max_retests"] = value


# 首次启动写入空库的演示流程：覆盖 SN 核验、版本检查、区间判定、自检四种典型场景
DEFAULT_SCRIPT: dict[str, Any] = {
    "schema_version": 1,
    "name": "通用电子产品出厂测试",
    "product_model": "DEMO-100",
    "variables": {},
    "steps": [
        {
            "id": "sn_binding",
            "name": "SN 绑定核验",
            "protocol": "simulator",
            "timeout_ms": 5000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "device_sn"},
                {"type": "assert", "actual": "${device_sn}", "operator": "equals", "expected": "${sn}"},
            ],
        },
        {
            "id": "firmware",
            "name": "固件版本检查",
            "protocol": "simulator",
            "timeout_ms": 5000,
            "retries": 1,
            "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "AT+VERSION?", "encoding": "text", "save_as": "firmware"},
                {"type": "assert", "actual": "${firmware}", "operator": "equals", "expected": "1.0.0"},
            ],
        },
        {
            "id": "voltage",
            "name": "电源电压检查",
            "protocol": "simulator",
            "timeout_ms": 5000,
            "retries": 0,
            "on_fail": "continue",
            "actions": [
                {"type": "request", "data": "AT+VOLTAGE?", "encoding": "text", "save_as": "voltage"},
                {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.5, 12.5]},
            ],
        },
        {
            "id": "self_test",
            "name": "产品功能自检",
            "protocol": "simulator",
            "timeout_ms": 8000,
            "retries": 1,
            "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "AT+SELFTEST?", "encoding": "text", "save_as": "self_test"},
                {"type": "assert", "actual": "${self_test}", "operator": "equals", "expected": "PASS"},
            ],
        },
    ],
}


def _number(value: Any, label: str, errors: list[str], minimum: int, maximum: int) -> None:
    """数值范围校验（拒绝布尔），错误信息带字段路径。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        errors.append(f"{label} 必须是 {minimum}~{maximum} 之间的数字")


def _validate_diagnostic_params(step: dict[str, Any], path: str, errors: list[str]) -> None:
    """测试项的人工弹窗要显示的设备诊断参数（Carvera 的 status/diagnose 快照）。

    ``diagnostic_params`` 为诊断参数 key 数组（如 ``monitor:estop``、``info:rssi``）；
    不填或空数组表示弹窗不显示设备诊断区、也不查询设备诊断；重复项自动去重。
    """
    value = step.get("diagnostic_params")
    if value is None:
        return
    if not isinstance(value, list):
        errors.append(f"{path}.diagnostic_params 必须是诊断参数 key 的字符串数组")
        return
    if not value:
        step.pop("diagnostic_params", None)
        return
    if len(value) > DIAGNOSTIC_PARAMS_MAX:
        errors.append(f"{path}.diagnostic_params 最多 {DIAGNOSTIC_PARAMS_MAX} 项")
        return
    before = len(errors)
    seen: set[str] = set()
    cleaned: list[str] = []
    for index, key in enumerate(value):
        if not isinstance(key, str) or not DIAGNOSTIC_PARAM_PATTERN.fullmatch(key):
            errors.append(f"{path}.diagnostic_params[{index}] 不是合法的诊断参数 key（如 monitor:estop、info:rssi）")
            continue
        if key not in seen:
            seen.add(key)
            cleaned.append(key)
    if len(errors) == before:
        step["diagnostic_params"] = cleaned


def _validate_charts(step: dict[str, Any], path: str, errors: list[str]) -> None:
    """通用测试项曲线配置：配置变量数组即可在测试项旁显示曲线图标并弹窗画折线图。"""
    value = step.get("charts")
    if value is None:
        return
    if not isinstance(value, list):
        errors.append(f"{path}.charts 必须是曲线配置数组")
        return
    if not value:
        step.pop("charts", None)
        return
    if len(value) > 8:
        errors.append(f"{path}.charts 最多配置 8 组曲线")
        return
    for index, chart in enumerate(value):
        cpath = f"{path}.charts[{index}]"
        if not isinstance(chart, dict):
            errors.append(f"{cpath} 必须是 JSON 对象")
            continue
        if chart.get("title") is not None and not isinstance(chart.get("title"), str):
            errors.append(f"{cpath}.title 必须是字符串")
        for key in ("y_unit", "x_title"):
            if chart.get(key) is not None and not isinstance(chart.get(key), str):
                errors.append(f"{cpath}.{key} 必须是字符串")
        for key in ("x_labels",):
            raw = chart.get(key)
            if raw is not None and not isinstance(raw, (str, list)):
                errors.append(f"{cpath}.{key} 必须是数组或变量引用字符串")
        if chart.get("auto_open") is not None and not isinstance(chart.get("auto_open"), bool):
            errors.append(f"{cpath}.auto_open 必须是布尔值")
        lines = chart.get("ref_lines")
        if lines is not None:
            if not isinstance(lines, list) or len(lines) > 8:
                errors.append(f"{cpath}.ref_lines 最多 8 条参考线（数组）")
            else:
                for l_idx, line in enumerate(lines):
                    if isinstance(line, (int, float)) and not isinstance(line, bool):
                        continue
                    if isinstance(line, dict):
                        val = line.get("value")
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            continue
                    errors.append(f"{cpath}.ref_lines[{l_idx}] 必须是数字或含数值 value 的对象")
        series = chart.get("series")
        if not isinstance(series, list) or not series:
            errors.append(f"{cpath}.series 至少配置一条曲线")
            continue
        if len(series) > 16:
            errors.append(f"{cpath}.series 最多 16 条曲线")
        for s_idx, item in enumerate(series):
            spath = f"{cpath}.series[{s_idx}]"
            if isinstance(item, str):
                if not item.strip():
                    errors.append(f"{spath} 变量名不能为空")
            elif isinstance(item, dict):
                vals = item.get("values", item.get("variable"))
                ok_vals = (isinstance(vals, str) and bool(vals.strip())) or isinstance(vals, list)
                if not ok_vals:
                    errors.append(f"{spath}.values 必须是变量名/${{变量}} 引用或数值数组")
                if item.get("name") is not None and not isinstance(item.get("name"), str):
                    errors.append(f"{spath}.name 必须是字符串")
            else:
                errors.append(f"{spath} 必须是变量名字符串或 {{name, values}} 对象")


def _validate_interaction_common(action: dict[str, Any], path: str, errors: list[str]) -> None:
    """人工交互动作（confirm/input）的公共字段校验：提示文案必填，timeout_ms 可选（留空一直等）。"""
    message = action.get("message")
    if not isinstance(message, str) or not message.strip():
        errors.append(f"{path}.message 不能为空（弹窗给员工看的提示文字）")
    else:
        action["message"] = message.strip()
    detail = action.get("detail")
    if detail is not None:
        if not isinstance(detail, str) or len(detail.strip()) > 2000:
            errors.append(f"{path}.detail 必须是 2000 字以内的文本（弹窗默认折叠的详细说明）")
        elif not detail.strip():
            action.pop("detail", None)
        else:
            action["detail"] = detail.strip()
    # 留空的超时统一去掉这个键：执行端只认“有 timeout_ms 键”才计时，免得空串/None 混进去
    if action.get("timeout_ms") in (None, ""):
        action.pop("timeout_ms", None)
    else:
        _number(action["timeout_ms"], f"{path}.timeout_ms", errors, 1, INTERACTION_TIMEOUT_MAX_MS)


def _is_number(value: Any) -> bool:
    """十进制数值（bool 是 int 的子类，不算）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bound_excludes_zero_or_one(low: Any, high: Any) -> bool:
    """人工输入的范围是否把 0 或 1 挡在外面（没填的那一头不限制）。"""
    return (_is_number(low) and low > 0) or (_is_number(high) and high < 1)


def _validate_input_action(action: dict[str, Any], path: str, errors: list[str]) -> None:
    """人工输入数值（弹窗）：员工填一个数（可选范围校验）存进变量；send_data 配了就顺手下发。

    可选字段（unit/min/max/send_data）留空即去掉这个键——执行端与老化/导出等下游只认“键存在”，
    空串混进去会被当成真的限制（min="" 没法比较大小）。
    """
    _validate_interaction_common(action, path, errors)
    if not VARIABLE_PATTERN.fullmatch(str(action.get("variable", ""))):
        errors.append(f"{path}.variable 必须填写合法变量名（输入值存入该变量）")
    unit = action.get("unit")
    if unit is not None and not isinstance(unit, str):
        errors.append(f"{path}.unit 必须是文本")
    for bound in ("min", "max"):
        value = action.get(bound)
        if value is None or value == "":
            action.pop(bound, None)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}.{bound} 必须是十进制数值")
    low, high = action.get("min"), action.get("max")
    if (
        isinstance(low, (int, float)) and not isinstance(low, bool)
        and isinstance(high, (int, float)) and not isinstance(high, bool)
        and low > high
    ):
        errors.append(f"{path}.min 不能大于 max")
    input_mode = action.get("input_mode")
    if input_mode in (None, "", "auto"):
        action.pop("input_mode", None)  # 缺省 / auto = 自动判断（老流程行为不变）
    elif input_mode not in INPUT_MODES:
        errors.append(f"{path}.input_mode 只能是 yes_no（是 / 否 按钮）、number（数值输入框）或 text（文本输入框）")
    elif input_mode == "yes_no" and _bound_excludes_zero_or_one(low, high):
        # 是 / 否 按钮只会提交 1 和 0：配置的范围要把这两个值都放进来，否则点了按钮就被接口拒掉
        errors.append(f"{path}.min / max 需包含 0 和 1（「是」记 1、「否」记 0）")
    elif input_mode == "text" and (low is not None or high is not None):
        errors.append(f"{path}.min / max 在 text（文本输入框）模式下不支持，请去掉数值范围")
    label = action.get("label")
    if label is None or (isinstance(label, str) and not label.strip()):
        action.pop("label", None)
    elif not isinstance(label, str) or len(label.strip()) > 64:
        errors.append(f"{path}.label 必须是不超过 64 字符的文本（输入值在报告里的显示标签）")
    send_data = action.get("send_data")
    if send_data is None or (isinstance(send_data, str) and not send_data.strip()):
        action.pop("send_data", None)  # 留空 = 只存变量不下发
    elif not isinstance(send_data, str):
        errors.append(f"{path}.send_data 必须是下发命令文本（支持 ${{变量}}）")
    optional_if_set = action.get("optional_if_set")
    if optional_if_set is None or optional_if_set is False:
        action.pop("optional_if_set", None)  # 缺省/关闭 = 每次都弹窗（老流程行为不变）
    elif not isinstance(optional_if_set, bool):
        errors.append(f"{path}.optional_if_set 必须是布尔值（true 表示变量已有值时跳过弹窗）")


def _integer(value: Any, label: str, errors: list[str], minimum: int, maximum: int) -> None:
    """整数范围校验：执行端会 int() 截断的字段（次数、帧长等）拒绝小数，避免静默取整。"""
    _number(value, label, errors, minimum, maximum)
    if not isinstance(value, bool) and isinstance(value, float) and value != int(value):
        errors.append(f"{label} 必须是整数")


def _can_id(value: Any, label: str, errors: list[str]) -> None:
    """CAN 仲裁 ID：十进制或 0x 前缀的十六进制，范围 0 ~ 0x1FFF_FFFF（覆盖扩展帧）。"""
    text = str(value).strip()
    try:
        number = int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    except ValueError:
        errors.append(f"{label} 必须是十进制整数或 0x 开头的十六进制")
        return
    if not 0 <= number <= 0x1FFFFFFF:
        errors.append(f"{label} 超出 CAN 仲裁 ID 范围（0 ~ 0x1FFFFFFF）")


def _validate_transfer(action: dict[str, Any], path: str, errors: list[str], protocol: Any) -> None:
    """校验动作里的数据转换设置：下发格式、响应解析、覆盖项、结构化帧 / 拆分规则、CAN ID。

    不填或选 config（沿用通讯项配置）时不做检查，所以老流程不受影响。
    """
    action_type = action.get("type")
    send_mode = action.get("send_mode", "config")
    if send_mode not in ACTION_SEND_MODES:
        errors.append(f"{path}.send_mode 不支持：{send_mode!r}")
    receive_mode = action.get("receive_mode", "config")
    if receive_mode not in ACTION_RECEIVE_MODES:
        errors.append(f"{path}.receive_mode 不支持：{receive_mode!r}")
    if action_type == "send" and receive_mode != "config":
        errors.append(f"{path}.receive_mode 无效：仅发送动作没有响应，无需设置响应解析")
    if action_type == "receive" and send_mode != "config":
        errors.append(f"{path}.send_mode 无效：等待接收动作不发送数据，无需设置下发格式")

    codec = action.get("codec")
    if codec is not None and not isinstance(codec, dict):
        errors.append(f"{path}.codec 必须是 JSON 对象")
        codec = None
    if codec:
        # 覆盖项与通讯配置页是同一套字段，按“十进制”配置复用同一套校验（类型 / 字节序 / 缩放 / 偏移 / 字节数）
        for direction in ("send", "receive"):
            overrides = {key: value for key, value in codec.items() if key in CODEC_OVERRIDE_KEYS and key.startswith(f"{direction}_")}
            if overrides:
                try:
                    validate_codec_config({f"{direction}_format": "decimal", **overrides})
                except DataCodecError as exc:
                    errors.append(f"{path}.codec {exc}")
        unknown = sorted(key for key in codec if key not in CODEC_OVERRIDE_KEYS)
        if unknown:
            errors.append(f"{path}.codec 含不支持的设置项：{'、'.join(unknown)}")

    if send_mode == "frame":
        try:
            validate_frame_spec(action.get("frame"), f"{path}.frame")
        except DataCodecError as exc:
            errors.append(str(exc))
    if receive_mode == "fields":
        try:
            validate_parse_spec(action.get("parse"), f"{path}.parse")
        except DataCodecError as exc:
            errors.append(str(exc))
    if protocol == "can":
        for key, label in (("can_id", "发送 ID"), ("response_id", "响应 ID")):
            if str(action.get(key) or "").strip():
                _can_id(action[key], f"{path}.{key}（{label}）", errors)


#: 收尾清理里禁止放的交互弹窗动作类型：清理在中止/终止/重测/失败路径自动执行，放弹窗会把收尾卡死
CLEANUP_FORBIDDEN_TYPES = frozenset({"confirm", "input", "camera_view", "foreach", "manual_jog"})


def _validate_cleanup_actions(
    step: dict[str, Any],
    path: str,
    errors: list[str],
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> None:
    """校验测试项可选的收尾清理动作 cleanup_actions（非空数组、最多 20 条、禁交互弹窗）。"""
    value = step.get("cleanup_actions")
    if value is None:
        return
    if not isinstance(value, list):
        errors.append(f"{path}.cleanup_actions 必须是动作数组")
        return
    if not value:
        step.pop("cleanup_actions", None)
        return
    if len(value) > 20:
        errors.append(f"{path}.cleanup_actions 最多 20 个动作")
    for action_index, action in enumerate(value):
        action_path = f"{path}.cleanup_actions[{action_index}]"
        _validate_action(
            action, action_path, errors,
            step.get("protocol"), step.get("comm"), comm_configs, firmware_resolver,
        )
        if isinstance(action, dict) and action.get("type") in CLEANUP_FORBIDDEN_TYPES:
            errors.append(
                f"{action_path} 收尾清理不支持 {action.get('type')} 交互弹窗动作（终止/重测/失败自动执行时不能等人点弹窗）"
            )


#: 运行结束的默认收尾动作（只对含 Carvera 测试项的流程生效）：关主轴 / 退出激光模式 / 关外部输出。
#: 测试项自己的收尾清理漏写、被设备忙拦住或没生效时，整场运行结束前再把这三路输出关掉
DEFAULT_FINISH_ACTIONS: tuple[dict[str, Any], ...] = (
    {"type": "execute", "operation": "spindle_off"},
    {"type": "execute", "operation": "laser_exit"},
    {"type": "execute", "operation": "ext_out_off"},
)


def _first_carvera_comm(script: dict[str, Any]) -> str:
    """流程里第一个 Carvera 测试项用的通讯项（没写 comm 就是内置项 carvera）；没有 Carvera 测试项返回空串。"""
    for node in iter_test_nodes(script):
        if isinstance(node, dict) and node.get("protocol") == "carvera":
            return str(node.get("comm") or "carvera")
    return ""


def resolve_finish_actions(script: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """运行结束时执行的动作与默认通讯项（执行器与编辑器共用同一口径）。

    - 没写 finish_actions：流程里有 Carvera 测试项 → 默认关主轴 / 退出激光模式 / 关外部输出，用第一个
      Carvera 测试项的通讯项；没有 Carvera 测试项 → 运行结束什么都不做；
    - ``finish_actions: []``：运行结束什么都不做；
    - 自定义列表：动作自带的 comm 优先，否则用第一个 Carvera 测试项的通讯项（没有就退回内置项 carvera）。
    """
    value = script.get("finish_actions")
    comm = _first_carvera_comm(script)
    if value is None:
        return ([dict(action) for action in DEFAULT_FINISH_ACTIONS], comm) if comm else ([], "")
    return ([action for action in value if isinstance(action, dict)], comm or "carvera")


def _validate_finish_actions(
    script: dict[str, Any],
    errors: list[str],
    comm_items: dict[str, str] | None = None,
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> None:
    """校验流程级运行收尾动作 finish_actions（v1 步骤式与 v2 控制流共用）。

    可缺省（缺省 = 对含 Carvera 测试项的流程关主轴 / 退出激光模式 / 关外部输出）；空数组表示运行结束
    什么都不做；最多 20 条、禁交互弹窗（整场运行结束时自动执行，没人守着弹窗）；动作可用 comm 指定通讯项。
    """
    value = script.get("finish_actions")
    if value is None:
        script.pop("finish_actions", None)
        return
    if not isinstance(value, list):
        errors.append("finish_actions 必须是动作数组（空数组 = 运行结束不执行收尾动作）")
        return
    if not value:
        script["finish_actions"] = []
        return
    if len(value) > 20:
        errors.append("finish_actions 最多 20 个动作")
    default_comm = _first_carvera_comm(script)
    for index, action in enumerate(value):
        path = f"finish_actions[{index}]"
        explicit_comm = action.get("comm") if isinstance(action, dict) else None
        comm = str(explicit_comm or default_comm or "carvera")
        if explicit_comm and comm_items is not None and comm not in comm_items:
            errors.append(f"{path}.comm 不存在：{comm}（请先在通讯配置页新建该通讯项）")
        _validate_action(
            action, path, errors, (comm_items or {}).get(comm, "carvera"), comm, comm_configs, firmware_resolver,
        )
        if isinstance(action, dict) and action.get("type") in CLEANUP_FORBIDDEN_TYPES:
            errors.append(f"{path} 运行收尾不支持 {action.get('type')} 交互弹窗动作（整场运行结束时自动执行，不能等人点弹窗）")


def _validate_action(
    action: Any,
    path: str,
    errors: list[str],
    protocol: Any = None,
    comm: Any = None,
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
    _allow_foreach: bool = True,
) -> None:
    """按动作类型逐项校验字段；path 为字段路径（如 steps[0].actions[1]），用于错误定位。

    protocol 为所属测试项的通讯协议，用于校验 CAN ID 这类协议专属设置；
    comm 为所选通讯项名字，comm_configs 为“通讯项名字 → 配置”，传入时
    校验“读取设备信号”勾选的信号在该通讯项的目录（内置 + 自定义点表）里存在；
    firmware_resolver 用来确认烧录动作引用的固件存在（见 FirmwareResolver，缺省查本机固件仓）。
    """
    if not isinstance(action, dict):
        errors.append(f"{path} 必须是对象")
        return
    # 屏蔽的动作同样参与字段校验：屏蔽是“暂时不执行”，字段本身仍要合法，取消屏蔽后立即可用
    _normalize_disabled(action, path, errors)
    action_type = action.get("type")
    if action_type not in ACTION_TYPES:
        errors.append(f"{path}.type 不支持：{action_type!r}")
        return

    if action.get("comm") not in (None, ""):
        action_comm = action.get("comm")
        if not isinstance(action_comm, str) or not ID_PATTERN.fullmatch(action_comm):
            errors.append(f"{path}.comm 不是合法的通讯项名字：{action_comm!r}")
        elif comm_configs is not None and action_comm not in comm_configs:
            errors.append(f"{path}.comm 不存在：{action_comm}（请先在通讯配置页新建该通讯项）")
    if action_type == "set" and action.get("append") is not None and not isinstance(action.get("append"), bool):
        errors.append(f"{path}.append 必须是布尔值")
    if action_type == "foreach":
        if not _allow_foreach:
            errors.append(f"{path} 暂不支持在 foreach 内再嵌套 foreach")
            return
        variable = action.get("variable", "item")
        if not isinstance(variable, str) or not VARIABLE_PATTERN.fullmatch(variable):
            errors.append(f"{path}.variable 循环变量名不合法：{variable!r}")
        index_var = action.get("index_var")
        if index_var not in (None, "") and (not isinstance(index_var, str) or not VARIABLE_PATTERN.fullmatch(index_var)):
            errors.append(f"{path}.index_var 下标变量名不合法：{index_var!r}")
        items = action.get("items")
        if isinstance(items, list):
            if not items or len(items) > 500:
                errors.append(f"{path}.items 字面量数组长度必须在 1~500 之间")
        elif not isinstance(items, str) or not items.strip():
            errors.append(f"{path}.items 必须是数组、${{数组变量}} 引用或逗号分隔列表")
        sub_actions = action.get("actions")
        if not isinstance(sub_actions, list) or not sub_actions:
            errors.append(f"{path}.actions 循环体至少需要一个动作")
        else:
            if len(sub_actions) > 50:
                errors.append(f"{path}.actions 循环体最多 50 个动作")
            for sub_index, sub_action in enumerate(sub_actions):
                _validate_action(
                    sub_action, f"{path}.actions[{sub_index}]", errors,
                    protocol, comm, comm_configs, firmware_resolver, _allow_foreach=False,
                )
        return

    if action_type in {"request", "send"}:
        send_mode = action.get("send_mode", "config")
        # 结构化帧：发送内容由字段表生成，不填 data；JSON 格式允许直接填对象 / 数组
        data = action.get("data")
        data_ok = isinstance(data, (str, int, float)) or (
            send_mode == "json" and isinstance(data, (dict, list))
        )
        if send_mode != "frame" and not data_ok:
            errors.append(f"{path}.data 不能为空")
        if action.get("encoding", "text") not in {"text", "hex", "json"}:
            errors.append(f"{path}.encoding 仅支持 text、hex、json")
        if "save_as" in action and not VARIABLE_PATTERN.fullmatch(str(action["save_as"])):
            errors.append(f"{path}.save_as 不是合法变量名")
        _validate_transfer(action, path, errors, protocol)
    elif action_type == "receive":
        if not VARIABLE_PATTERN.fullmatch(str(action.get("save_as", ""))):
            errors.append(f"{path}.save_as 必须填写合法变量名")
        _number(action.get("timeout_ms", 1000), f"{path}.timeout_ms", errors, 1, 300000)
        _integer(action.get("size", 4096), f"{path}.size", errors, 1, 1048576)
        _validate_transfer(action, path, errors, protocol)
    elif action_type == "execute":
        if not str(action.get("operation", "")).strip():
            errors.append(f"{path}.operation 不能为空")
        if not isinstance(action.get("params", {}), dict):
            errors.append(f"{path}.params 必须是 JSON 对象")
    elif action_type == "read_signals":
        # 读取设备信号：勾选的信号键名写进动作，执行时按来源分组查询一次
        keys = action.get("signals")
        if not isinstance(keys, list) or not keys:
            errors.append(f"{path}.signals 至少选择一个设备信号")
        elif len(keys) > 64:
            errors.append(f"{path}.signals 最多选择 64 个设备信号")
        else:
            cleaned: list[str] = []
            for index, key in enumerate(keys):
                if not isinstance(key, str) or not SIGNAL_KEY_PATTERN.fullmatch(key):
                    errors.append(f"{path}.signals[{index}] 不是合法信号名")
                elif key not in cleaned:
                    cleaned.append(key)
            action["signals"] = cleaned
            if comm_configs is not None and cleaned and not errors and protocol:
                name = str(comm or protocol)
                try:
                    available = {
                        item["key"] for item in signal_catalog(str(protocol), comm_configs.get(name) or {})
                    }
                except SignalError as exc:
                    errors.append(f"{path}.signals {exc}")
                else:
                    missing = [key for key in cleaned if key not in available]
                    if missing:
                        errors.append(
                            f"{path}.signals 中的信号不存在：{'、'.join(missing)}"
                            "（请在通讯配置页给该通讯项添加信号点表）"
                        )
    elif action_type == "set":
        if not VARIABLE_PATTERN.fullmatch(str(action.get("variable", ""))):
            errors.append(f"{path}.variable 不是合法变量名")
    elif action_type == "calc":
        if not VARIABLE_PATTERN.fullmatch(str(action.get("variable", ""))):
            errors.append(f"{path}.variable 不是合法变量名")
        expression = action.get("expression")
        problem = calc_expression_error(expression)
        if problem:
            errors.append(f"{path}.expression {problem}")
    elif action_type == "assert":
        if "actual" not in action:
            errors.append(f"{path}.actual 不能为空")
        operator = action.get("operator")
        if operator not in ASSERT_OPERATORS:
            errors.append(f"{path}.operator 不支持：{operator!r}")
        # truthy/exists 只需实际值，其余操作符必须有期望值
        if operator not in {"truthy", "exists"} and "expected" not in action:
            errors.append(f"{path}.expected 不能为空")
        if operator == "between":
            expected = action.get("expected")
            if not isinstance(expected, list) or len(expected) != 2:
                errors.append(f"{path}.expected 必须是 [下限, 上限]")
            elif any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in expected):
                errors.append(f"{path}.expected 上下限必须是十进制数值")
            elif expected[0] > expected[1]:
                # 执行期按 下限 ≤ 实际值 ≤ 上限 判定：颠倒的区间恒为 False，保存时不拦运行就每一轮都失败
                errors.append(f"{path}.expected 下限不能大于上限（现在是 {expected[0]} ~ {expected[1]}）")
        if operator == "regex":
            expected_pattern = str(action.get("expected", ""))
            try:
                re.compile(expected_pattern)
            except re.error as exc:
                errors.append(f"{path}.expected 正则无效：{exc}")
            else:
                # 与“文本提数”同一道检查：回溯量会失控的写法（如 (a+)+、.*\d+x）在执行时握着 GIL 不放，
                # 匹配期间整个终端服务的线程都停住，连健康检查都不响应
                risk = regex_backtracking_risk(expected_pattern)
                if risk:
                    errors.append(f"{path}.expected {risk}（例如 (a+)+、a*a*b、.*\\d+x），遇到不匹配的文本会长时间卡住，请简化写法")
    elif action_type == "sleep":
        _number(action.get("duration_ms"), f"{path}.duration_ms", errors, 0, 60000)
    elif action_type == "confirm":
        # 人工确认（弹窗）：运行到此处暂停，等员工在页面上点“确认继续”；timeout_ms 留空表示一直等
        _validate_interaction_common(action, path, errors)
    elif action_type == "manual_jog":
        _validate_interaction_common(action, path, errors)
        axes = action.get("axes")
        if axes is not None:
            if not isinstance(axes, list) or not axes or len(axes) > 4 or any(a not in ("X", "Y", "Z", "A") for a in axes):
                errors.append(f"{path}.axes 必须是 X/Y/Z/A 轴名数组（如 ['X','Y','Z']，最多 4 轴）")
        _number(action.get("step", 1), f"{path}.step", errors, 0.001, 50)
        _number(action.get("feed", 600), f"{path}.feed", errors, 1, 6000)
        gr_comm = action.get("grating_comm")
        if gr_comm not in (None, ""):
            if not isinstance(gr_comm, str) or not ID_PATTERN.fullmatch(gr_comm):
                errors.append(f"{path}.grating_comm 不是合法的通讯项名字：{gr_comm!r}")
            elif comm_configs is not None and gr_comm not in comm_configs:
                errors.append(f"{path}.grating_comm 通讯项不存在：{gr_comm}（请先在通讯配置页新建该通讯项）")
        gr_axis = action.get("grating_axis")
        if gr_axis in (None, ""):
            action.pop("grating_axis", None)
        elif not isinstance(gr_axis, str) or gr_axis.strip().upper() not in ("X", "Y", "Z", "U", "W"):
            errors.append(f"{path}.grating_axis 必须是 X/Y/Z/U/W 之一（光栅读数通道，缺省为 X）")
        else:
            action["grating_axis"] = gr_axis.strip().upper()
    elif action_type == "input":
        _validate_input_action(action, path, errors)
    elif action_type == "camera_view":
        # 摄像头实时画面（弹窗）：运行到此处暂停并弹窗显示设备摄像头实时流，员工看画面后确认继续
        _validate_interaction_common(action, path, errors)
        host = action.get("host")
        if host is None or (isinstance(host, str) and not host.strip()):
            # 留空的设备地址去掉这个键：执行端按“键存在”才认填写的值，缺省走自动发现
            action.pop("host", None)
        elif not isinstance(host, str):
            errors.append(f"{path}.host 必须是文本（设备 IP，留空则自动发现）")
        elif "${" not in host and not _HOST_PATTERN.fullmatch(host.strip()):
            errors.append(f"{path}.host 不是合法的 IP 或主机名")
        inspect_spec = action.get("inspect")
        if inspect_spec is None or (isinstance(inspect_spec, str) and not inspect_spec.strip()):
            action.pop("inspect", None)
        elif not isinstance(inspect_spec, (str, dict)):
            errors.append(f"{path}.inspect 必须是 profile 名称字符串或内联 JSON 对象")
        elif isinstance(inspect_spec, str):
            action["inspect"] = inspect_spec.strip()
        if action.get("overrides") is not None and not isinstance(action.get("overrides"), dict):
            errors.append(f"{path}.overrides 必须是 JSON 对象")
    elif action_type == "ble_provision":
        # 蓝牙配网（规约第 4 章）：给设备配 WiFi。ssid 必填（支持 ${变量}），密码可空（开放网络）；
        # device_name/device_address 留空则自动扫描取信号最强的 Makera 设备（前缀 MK_/MAKERA_Z1_）
        if "ssid" not in action or not str(action.get("ssid", "")).strip():
            errors.append(f"{path}.ssid 不能为空（WiFi 名称，支持 ${{变量}}）")
        for field in ("ssid", "password", "device_name", "device_address"):
            if field in action and not isinstance(action[field], str):
                errors.append(f"{path}.{field} 必须是文本")
        if "save_as" in action and not VARIABLE_PATTERN.fullmatch(str(action["save_as"])):
            errors.append(f"{path}.save_as 不是合法变量名")
        options = action.get("options", {})
        if not isinstance(options, dict):
            errors.append(f"{path}.options 必须是 JSON 对象")
        else:
            for key in ("scan_timeout_ms", "connect_timeout_ms", "negotiate_timeout_ms", "status_timeout_ms"):
                if key in options:
                    _number(options[key], f"{path}.options.{key}", errors, 1000, 300000)
            if "wifi_list" in options and not isinstance(options["wifi_list"], bool):
                errors.append(f"{path}.options.wifi_list 必须是布尔值（是否顺带返回扫描到的热点列表）")
    elif action_type == "print":
        # 打印变量：value 填 ${变量名} 或变量路径（也可是固定值）；label 为可选的显示名
        if action.get("value") is None or action.get("value") == "":
            errors.append(f"{path}.value 不能为空（填 ${{变量名}} 或变量路径）")
        if not isinstance(action.get("label", ""), str):
            errors.append(f"{path}.label 必须是文本")
    elif action_type == "extract":
        _validate_extract(action, path, errors)
    elif action_type == "probe_alloc":
        # 探针地址分配（R 后 7 位批次非零位+序列去零 + 台账防重复不共用）：地址变量必填；SN 来源/详情变量可选
        if not VARIABLE_PATTERN.fullmatch(str(action.get("variable", ""))):
            errors.append(f"{path}.variable 不是合法变量名")
        mode = action.get("mode", "batch_serial_drop_zero")
        if mode not in ("batch_serial_drop_zero", "last6_drop_zero"):
            errors.append(f"{path}.mode 仅支持 batch_serial_drop_zero")
        if "source" in action and not isinstance(action["source"], str):
            errors.append(f"{path}.source 必须是文本（支持 ${{变量}} 模板）")
        if "save_as" in action and not VARIABLE_PATTERN.fullmatch(str(action["save_as"])):
            errors.append(f"{path}.save_as 不是合法变量名")
    elif action_type == "flash":
        firmware = action.get("firmware")
        if not isinstance(firmware, str) or not firmware.strip():
            errors.append(f"{path}.firmware 不能为空，需填写已登记的固件名称或 ID")
        elif "${" not in firmware:
            # 固定固件名（非模板）在编译期就检查固件仓，尽早暴露配置错误；
            # 含 ${} 的留到执行时按变量解析后再校验
            try:
                (firmware_resolver or _default_firmware_resolver)(firmware.strip())
            except Exception as exc:  # noqa: BLE001 - 固件仓给出的任何失败都等于“这份固件现在用不了”
                errors.append(f"{path}.firmware {exc}")
        if "save_as" in action and not VARIABLE_PATTERN.fullmatch(str(action["save_as"])):
            errors.append(f"{path}.save_as 不是合法变量名")
        if "flasher" in action:
            # 烧录通道（固件烧录页配置的通道名）：编译期只查形态，名字是否存在留到
            # 运行时报错（通道配置随时可改，编译期校验会把合法流程误拦在保存时）
            if not isinstance(action["flasher"], str) or not action["flasher"].strip():
                errors.append(f"{path}.flasher 必须是非空文本（烧录通道名，在固件烧录页配置）")
        if "serialport" in action:
            # 运行时串口覆盖：通道不再保存串口，流程烧录可在这里指定本机串口。
            # 不做 ${变量}：开始测试前要按串口申请资源占用，变量要到运行中才知道是哪台设备
            if not isinstance(action["serialport"], str) or not action["serialport"].strip():
                errors.append(f"{path}.serialport 必须是非空文本（本机串口，如 COM5）")
            elif "${" in action["serialport"]:
                errors.append(
                    f"{path}.serialport 请填写本机实际串口（如 COM5），不支持 ${{变量}}"
                    "（开始测试前要确定占用哪个串口）"
                )
        options = action.get("options", {})
        if not isinstance(options, dict):
            errors.append(f"{path}.options 必须是 JSON 对象")
        else:
            for key in ("erase", "verify", "reset"):
                if key in options and not isinstance(options[key], bool):
                    errors.append(f"{path}.options.{key} 必须是布尔值")
            if "timeout_ms" in options:
                # 烧录总超时上限 1 小时（LPC 大应用固件实测 6~8 分钟，10 分钟上限不够用）
                _number(options["timeout_ms"], f"{path}.options.timeout_ms", errors, 1, 3_600_000)
        if "variables" in action and not isinstance(action["variables"], dict):
            errors.append(f"{path}.variables 必须是 JSON 对象")


def _validate_extract(action: Any, path: str, errors: list[str]) -> None:
    """校验“文本提数”动作：source / pattern / variable 必填；正则要合法、不能有灾难性回溯的写法，捕获组要在范围内。"""
    if action.get("source") is None or action.get("source") == "":
        errors.append(f"{path}.source 不能为空（填 ${{变量名}} 或要查找的文本）")
    pattern = action.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        errors.append(f"{path}.pattern 不能为空（填正则表达式，如 V([\\d.]+)）")
    else:
        try:
            regexp = re.compile(pattern)
        except re.error as exc:
            errors.append(f"{path}.pattern 正则无效：{exc}")
        else:
            _validate_extract_group(action.get("group"), regexp, path, errors)
            risk = regex_backtracking_risk(pattern)
            if risk:
                errors.append(f"{path}.pattern {risk}（例如 (a+)+、a*a*b、.*\\d+x），遇到不匹配的文本会长时间卡住，请简化写法")
    if not VARIABLE_PATTERN.fullmatch(str(action.get("variable", ""))):
        errors.append(f"{path}.variable 不是合法变量名")
    if action.get("value_type", "auto") not in EXTRACT_VALUE_TYPES:
        errors.append(f"{path}.value_type 仅支持 auto、number、text")


def _validate_extract_group(group: Any, regexp: re.Pattern[str], path: str, errors: list[str]) -> None:
    """捕获组：不填取第 1 个（没有捕获组则取整个匹配）；填了必须是范围内的序号（0 = 整个匹配）或正则里的命名组。"""
    if group is None or group == "":
        return
    if isinstance(group, bool) or not isinstance(group, (int, str)):
        errors.append(f"{path}.group 必须是捕获组序号（0 表示整个匹配）或捕获组名称")
        return
    name = str(group).strip()
    if name.isdigit():
        if int(name) > regexp.groups:
            errors.append(f"{path}.group 超出范围：正则里只有 {regexp.groups} 个捕获组（0 表示整个匹配）")
    elif name not in regexp.groupindex:
        errors.append(f"{path}.group 不存在：正则里没有名为 {name!r} 的捕获组")


def _validate_comm(step: dict[str, Any], path: str, errors: list[str], comm_items: dict[str, str] | None) -> None:
    """校验测试项引用的通讯项（comm）：名字合法；保存流程时（传入 comm_items）还须存在且类型一致。

    comm_items 为“通讯项名字 → 协议类型”；不填 comm 表示用该协议的内置通讯项。
    """
    comm = step.get("comm")
    if comm is None or comm == "":
        return
    if not isinstance(comm, str) or not ID_PATTERN.fullmatch(comm):
        errors.append(f"{path}.comm 需以字母开头，仅含字母、数字、下划线或连字符")
        return
    if comm_items is None:
        return
    if comm not in comm_items:
        errors.append(f"{path}.comm 不存在：{comm}（请先在通讯配置页新建该通讯项）")
    elif comm_items[comm] != step.get("protocol"):
        errors.append(f"{path}.comm 与通讯协议不一致：{comm} 是 {comm_items[comm]} 类型的通讯项")


def iter_test_nodes(definition: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """遍历流程里的全部测试节点：v1 为各步骤；v2 含嵌套的分支、循环体与子流程。供检查引用关系用。"""
    if definition.get("schema_version", 1) == 1:
        yield from definition.get("steps", [])
        return

    def walk(nodes: Any) -> Iterator[dict[str, Any]]:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            node_type = node.get("type", "test")
            if node_type == "test":
                yield node
            elif node_type == "condition":
                yield from walk(node.get("then"))
                yield from walk(node.get("else"))
            elif node_type == "parallel":
                for branch in node.get("branches") or []:
                    if isinstance(branch, dict):
                        yield from walk(branch.get("steps"))
            elif node_type == "loop":
                yield from walk(node.get("steps"))

    yield from walk(definition.get("steps"))
    for subflow in (definition.get("subflows") or {}).values():
        if isinstance(subflow, dict):
            yield from walk(subflow.get("steps"))


# ---------- 编译提醒（lint）：动作类指令后紧跟读状态、中间没有等待 ----------
# 不阻断保存，只在「编译校验」结果里列出来。Carvera 固件串行处理指令：运动 / 换刀 / 回零这类指令先回 ok
# （或排队后台执行）动作还要跑一会儿，开关量（蜂鸣 / 照明 / 风扇 / 扩展输出 / 吹气）ok 后 0.1~0.5 秒才反映到
# diagnose —— 紧跟着读状态读到的是旧值。流程里发完这类指令要先 wait_for / wait_motion（或 move 等自带等待的操作）再读。

#: 返回时动作未必结束的 Carvera 设备操作（运动 / 定位类）。换刀 / 对刀 / 探测（change_tool、calibrate_tool、
#: probe_work_origin、do_leveling…）和原始指令 M6T / M491 / M495.x 由驱动等到 “Done ATC” 才返回，不在此列
_LINT_MOTION_OPS = frozenset({"goto", "home", "jog", "config_and_run"})
#: 返回时状态回读还没跟上的开关量操作
_LINT_SWITCH_OPS = frozenset({
    "light_on", "light_off", "beep_on", "beep_off", "air_blow_on", "air_blow_off", "vacuum_on", "vacuum_off",
    "spindle_fan_on", "spindle_fan_off", "machine_fan_on", "machine_fan_off", "ext_out_on", "ext_out_off",
    "timelapse_on", "timelapse_off", "tool_sensor_power_on", "tool_sensor_power_off", "wp_change_power_on",
    "wp_change_power_off", "probe_laser_on", "set_laser_power", "laser_test_enter", "laser_test_exit", "set_aux_mode",
    "set_feed_override", "set_spindle_override", "set_work_position", "set_work_origin", "clear_leveling",
})
#: 整体读取设备此刻状态的操作（版本号、SN、文件列表这类查询不受动作影响，不算）
_LINT_READING_OPS = frozenset({"status", "diagnose", "config_get", "read_signals"})
#: 返回时设备已落定的操作（内部等待到位 / 等 Done ATC / 等回读校验）：经过它们，前面的动作指令已经执行完
_LINT_WAITING_OPS = frozenset({
    "move", "move_machine", "wait_for", "wait_motion", "spindle_speed", "spindle_on", "spindle_off", "probe_work_origin",
    "do_margin", "do_zprobe", "do_leveling", "set_tool_number", "laser_enter", "laser_exit", "monitor_motion",
    "vcal_wait", "probe_charge_test", "probe_pair", "probe_address", "home", "change_tool", "drop_tool", "calibrate_tool",
})
#: 要等人操作 / 本身就很长的动作类型：经过它们设备早已落定
_LINT_SLOW_ACTION_TYPES = frozenset({"confirm", "input", "camera_view", "manual_jog", "flash", "ble_provision"})
#: 原始指令里的运动 / 定位类指令头：G0~G3（前面可带 G20/G21/G90/G91 模式字，如 G91G0X10）、G28 回零、
#: G92/G10 设坐标（回读滞后）、M496.x Goto、$H
_LINT_RAW_MOTION_RE = re.compile(
    r"^(?:(?:G(?:20|21|90|91)(?![.\d]))*G0?[0-3](?![.\d])|G28(?![.\d])|G(?:92|10)(?![.\d])|M496(?:\.\d+)?(?!\d)|\$H)",
    re.IGNORECASE,
)
#: 原始指令里的开关量指令头：M7xx / M8xx（冷却、集尘、照明、吹气、扩展输出、风扇、探针供电与补发，不含 M89x
#: 配置读写）、M494.x 探针补发、M322~M325 激光开关与功率（M321 进入激光模式由驱动等 ATC 完成）
_LINT_RAW_SWITCH_RE = re.compile(
    r"^(?:M[78][0-8]\d(?:\.\d+)?(?!\d)|M494(?:\.\d+)?(?!\d)|M32[2-5](?![.\d]))",
    re.IGNORECASE,
)
#: 原始指令里整体读取状态的查询
_LINT_RAW_READING_RE = re.compile(r"^(?:\?|diagnose(?!\w)|config-get(?!\w))", re.IGNORECASE)
#: 显式延时多久视为作者已等过：运动 / 换刀类靠延时并不可靠，只有开关量认可短延时
_LINT_SWITCH_SLEEP_MS = 500
_LINT_MOTION_SLEEP_MS = 2000
_LINT_MAX_WARNINGS = 50

#: 动作分类：wait=返回时设备已落定；delayed=先应答动作还在跑 / 回读滞后；read=读取设备此刻状态；neutral=不涉及
_LintKind = tuple[str, str, str]


def _lint_classify_text(text: str) -> LintKind:
    """原始指令（可多行）的分类：有动作类指令按动作算（运动 / 换刀优先于开关量），否则有只读查询按读取算。"""
    motion = ""
    switch = ""
    reading = False
    for raw_line in re.split(r"[\r\n]+", str(text or "")):
        segment = raw_line.split(";", 1)[0].strip()
        if not segment:
            continue
        if _LINT_RAW_MOTION_RE.match(segment):
            motion = motion or segment[:24]
        elif _LINT_RAW_SWITCH_RE.match(segment):
            switch = switch or segment[:24]
        elif _LINT_RAW_READING_RE.match(segment):
            reading = True
    if motion:
        return "delayed", motion, "motion"
    if switch:
        return "delayed", switch, "switch"
    return ("read", str(text or "").strip()[:24], "") if reading else ("neutral", "", "")


def _lint_classify(action: dict[str, Any]) -> LintKind:
    action_type = action.get("type")
    if action_type == "foreach":
        return "wait", "", ""
    if action_type == "sleep":
        try:
            duration = int(float(action.get("duration_ms") or 0))
        except (TypeError, ValueError):
            duration = 0
        if duration >= _LINT_MOTION_SLEEP_MS:
            return "wait", "", ""
        if duration >= _LINT_SWITCH_SLEEP_MS:
            return "sleep", "", ""
        return "neutral", "", ""
    if action_type in _LINT_SLOW_ACTION_TYPES:
        return "wait", "", ""
    if action_type in {"request", "send"}:
        return _lint_classify_text(str(action.get("data") or ""))
    if action_type != "execute":
        return "neutral", "", ""
    operation = str(action.get("operation") or "")
    if operation == "raw":
        return _lint_classify_text(str((action.get("params") or {}).get("command") or ""))
    if operation in _LINT_READING_OPS:
        return "read", operation, ""
    if operation in _LINT_WAITING_OPS:
        # home 两者都是：进去先等前面的运动停下，返回后自己去间隙位的移动又是后台的
        return ("delayed", operation, "motion") if operation in _LINT_MOTION_OPS else "wait", "", ""
    if operation in _LINT_MOTION_OPS:
        return "delayed", operation, "motion"
    if operation in _LINT_SWITCH_OPS:
        return "delayed", operation, "switch"
    return "neutral", "", ""


def _lint_test_node(node: dict[str, Any], path: str, warnings: list[str], pending: tuple[str, str, str, str] | None):
    """检查一个测试项的动作序列；返回带出给下一个兄弟测试项的「未等完的动作」（动作路径, 说明, 类别, 空）。"""
    for index, action in enumerate(node.get("actions") or []):
        if not isinstance(action, dict) or action.get("disabled") is True:
            continue
        kind, label, category = _lint_classify(action)
        action_path = f"{path}.actions[{index}]"
        if kind == "wait":
            pending = None
        elif kind == "sleep" and pending is not None and pending[2] == "switch":
            pending = None  # 开关量回读滞后只有零点几秒：延时半秒以上算等过；运动 / 换刀类不认短延时
        if kind == "read" and pending is not None:
            if len(warnings) < _LINT_MAX_WARNINGS:
                where = "" if pending[0].split(".actions")[0] == path else f"上一步 {pending[0]} 的 "
                if pending[2] == "switch":
                    warnings.append(
                        f"{action_path}：开关量指令（{where}{pending[1]}）后立刻读取设备状态——真机回读滞后约 0.1~0.5 秒，"
                        "容易读到旧值；建议先用 wait_for 轮询目标状态（或延时 ≥ 0.5 秒）再读"
                    )
                else:
                    warnings.append(
                        f"{action_path}：紧跟在动作类指令（{where}{pending[1]}）之后读取设备状态，中间没有等待动作——"
                        "固件先回 ok、动作可能还在执行，容易读到旧值；建议在两者之间加 wait_for / wait_motion（或 move 等自带等待的操作）"
                    )
            pending = None  # 同一个未等完的动作只提醒一次
        if kind == "delayed":
            pending = (action_path, label, category, "")
    return pending


def _lint_sequence(nodes: Any, prefix: str, warnings: list[str], pending: tuple[str, str, str, str] | None):
    """按文档顺序检查一段节点序列（主流程 / 分支 / 循环体 / 子流程体共用）。

    「未等完的动作」只沿兄弟节点往下带：条件、并行之后不知道实际走了哪一支，不带过去。
    """
    for index, node in enumerate(nodes or []):
        if not isinstance(node, dict):
            continue
        path = f"{prefix}[{index}]"
        node_type = node.get("type", "test")
        if node_type == "test":
            if node.get("protocol") == "carvera" and not node.get("disabled"):
                pending = _lint_test_node(node, path, warnings, pending)
        elif node_type == "condition":
            _lint_sequence(node.get("then"), f"{path}.then", warnings, pending)
            _lint_sequence(node.get("else"), f"{path}.else", warnings, pending)
            pending = None
        elif node_type == "parallel":
            for branch_index, branch in enumerate(node.get("branches") or []):
                if isinstance(branch, dict):
                    _lint_sequence(branch.get("steps"), f"{path}.branches[{branch_index}].steps", warnings, None)
            pending = None
        elif node_type == "loop":
            _lint_sequence(node.get("steps"), f"{path}.steps", warnings, pending)
            pending = None
        else:
            pending = None
    return pending


def lint_script(definition: Any) -> list[str]:
    """编译提醒（不阻断保存）：动作类指令后紧跟读状态、中间没有等待动作的位置。

    每条文案以节点路径开头（``steps[3].actions[5]``、``steps[0].then[1].actions[2]``、``subflows.x.steps[0].actions[1]``），
    与校验错误同一套路径写法，前端可以定位。定义不合法时返回空列表（交给编译校验报错）。
    """
    if not isinstance(definition, dict):
        return []
    warnings: list[str] = []
    _lint_sequence(definition.get("steps"), "steps", warnings, None)
    if definition.get("schema_version", 1) == 2:
        subflows = definition.get("subflows")
        if isinstance(subflows, dict):
            for name, subflow in subflows.items():
                if isinstance(subflow, dict):
                    _lint_sequence(subflow.get("steps"), f"subflows.{name}.steps", warnings, None)
    return warnings


#: 固件解析函数：按名称或 ID 确认一份固件可用，查不到就抛异常（异常消息原样进校验错误）。
#: 终端默认查本机固件仓（data/firmware）；Hub 没有终端磁盘上那个目录，校验流程时传它自己的固件仓库
FirmwareResolver = Callable[[str], Any]


def _default_firmware_resolver(name: str) -> Any:
    """终端默认的固件解析：按名称或 ID 查本机固件仓并校验文件完整性。"""
    from .flasher import find_firmware

    return find_firmware(name)


def compile_script(
    source: dict[str, Any],
    comm_items: dict[str, str] | None = None,
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> dict[str, Any]:
    """编译入口：校验并规范化流程定义，失败抛 ScriptValidationError（含全部错误）。

    v2 控制流流程分派给 control_compiler；v1 步骤式流程逐项校验步骤与动作，
    通过后补默认值（超时/重试/失败策略）并裁剪空白，返回可固化的定义。
    comm_items 为现有通讯项（名字 → 协议类型），传入时校验测试项引用的通讯项存在；
    comm_configs 为通讯项配置（名字 → 配置），传入时校验“读取设备信号”勾选的信号存在。
    不传入（如初始化写入演示流程）则只检查名字格式。
    firmware_resolver 为烧录动作的固件解析函数，不传时查本机固件仓。
    """
    if not isinstance(source, dict):
        raise ScriptValidationError(["脚本根节点必须是 JSON 对象"])
    if source.get("schema_version") == 2:
        from .control_compiler import compile_control_script

        return compile_control_script(source, comm_items, comm_configs, firmware_resolver)

    script = deepcopy(source)
    errors: list[str] = []

    if script.get("schema_version", 1) != 1:
        errors.append("schema_version 当前仅支持 1")
    if not str(script.get("name", "")).strip():
        errors.append("脚本名称不能为空")
    if not str(script.get("product_model", "")).strip():
        errors.append("产品型号不能为空")
    station_code = str(script.get("station_code", "")).strip()
    if station_code and not STATION_CODE_PATTERN.fullmatch(station_code):
        errors.append("station_code 仅允许字母、数字、点、下划线、连字符，且以字母或数字开头")
    _normalize_max_retests(script, errors)
    _validate_finish_actions(script, errors, comm_items, comm_configs, firmware_resolver)
    if not isinstance(script.get("variables", {}), dict):
        errors.append("variables 必须是 JSON 对象")
    steps = script.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("至少需要一个测试项")
        steps = steps if isinstance(steps, list) else []
    if len(steps) > 100:
        errors.append("单个脚本最多 100 个测试项")

    seen_ids: set[str] = set()
    for index, step in enumerate(steps):
        path = f"steps[{index}]"
        if not isinstance(step, dict):
            errors.append(f"{path} 必须是对象")
            continue
        step_id = step.get("id")
        if not isinstance(step_id, str) or not ID_PATTERN.fullmatch(step_id):
            errors.append(f"{path}.id 需以字母开头，仅含字母、数字、下划线或连字符")
        elif step_id in seen_ids:
            errors.append(f"{path}.id 重复：{step_id}")
        else:
            seen_ids.add(step_id)
        if not str(step.get("name", "")).strip():
            errors.append(f"{path}.name 不能为空")
        if step.get("protocol") not in SUPPORTED_PROTOCOLS:
            errors.append(f"{path}.protocol 不受支持")
        _validate_comm(step, path, errors, comm_items)
        # 测试项时限上限 1 小时：烧录（LPC 应用固件 6~8 分钟）等长动作需要超过 5 分钟
        _number(step.get("timeout_ms", 5000), f"{path}.timeout_ms", errors, 1, 3_600_000)
        _integer(step.get("retries", 0), f"{path}.retries", errors, 0, 10)
        if step.get("on_fail", "stop") not in {"stop", "continue"}:
            errors.append(f"{path}.on_fail 仅支持 stop 或 continue")
        _normalize_disabled(step, path, errors)
        value = step.get("retry_ask")
        if value is None or value is False:
            step.pop("retry_ask", None)
        elif value is True:
            step["retry_ask"] = True
        else:
            errors.append(f"{path}.retry_ask 必须是布尔值（true 表示失败后询问操作员是否重测）")
        _validate_diagnostic_params(step, path, errors)
        _validate_charts(step, path, errors)
        actions = step.get("actions")
        if not isinstance(actions, list) or not actions:
            errors.append(f"{path}.actions 至少需要一个动作")
            actions = actions if isinstance(actions, list) else []
        if len(actions) > 50:
            errors.append(f"{path} 最多 50 个动作")
        for action_index, action in enumerate(actions):
            _validate_action(
                action, f"{path}.actions[{action_index}]", errors,
                step.get("protocol"), step.get("comm"), comm_configs, firmware_resolver,
            )
        _validate_cleanup_actions(step, path, errors, comm_configs, firmware_resolver)

    if errors:
        raise ScriptValidationError(errors)

    # 规范化：裁剪空白、补默认值，保证执行端读到的字段齐全
    script["schema_version"] = 1
    script["name"] = str(script["name"]).strip()
    script["product_model"] = str(script["product_model"]).strip()
    script["station_code"] = station_code
    script.setdefault("variables", {})
    for step in script["steps"]:
        step.setdefault("timeout_ms", 5000)
        step.setdefault("retries", 0)
        step.setdefault("on_fail", "stop")
        if step.get("comm") == "":
            step.pop("comm", None)  # 空字符串表示用该协议的内置通讯项
    return script
