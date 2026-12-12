"""Excel 表格导入测试流程：把“一行一个测试项”的表格转成 v1 步骤式流程，并生成导入模板。

表格格式（模板的「说明」工作表里写的也是这套约定）：
- 按表头名字识别列，顺序随意；认不出的列忽略（可以放自己的备注）。表头要在前 30 行内，且含「测试项名称」；
- 一行 = 一个测试项，行内动作顺序固定：主动作 → 文本提数 → 结果断言 → 打印变量；
- 「动作」留空时按填了哪些列推断（见 infer_main_action）；「协议」「通讯项」留空沿用上一行；
- 表格只表达按顺序执行的步骤（v1 流程）：条件、循环、并行、子流程和结构化帧等高级设置，导入后在流程编排里补。
"""
from __future__ import annotations

import io
import json
import math
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from typing import Any

from .compiler import VARIABLE_PATTERN, FirmwareResolver, ScriptValidationError, compile_script
from .protocol_definitions import PROTOCOL_DEFINITIONS

#: 单个流程的测试项上限（与 compiler.compile_script 对 v1 流程的上限一致）
MAX_STEPS = 100
#: 表格解压后的总大小上限：xlsx 是 zip 包，防止解压炸弹撑爆内存
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
#: 只在前这么多行里找表头（表格上方可以有标题行）
HEADER_SEARCH_ROWS = 30

TEMPLATE_SHEET = "测试流程"
INFO_SHEET = "流程信息"
HELP_SHEET = "说明"
#: 除这两张辅助工作表外的第一张工作表，默认当作流程表格
_AUX_SHEETS = frozenset({INFO_SHEET, HELP_SHEET})


class FlowTableError(ValueError):
    """表格文件本身没法用（不是 xlsx、解压后过大、找不到表头、工作表不存在），对应接口的 422。"""


@dataclass(frozen=True)
class Column:
    """表格的一列：内部键、模板表头、能识别的别名，以及「说明」工作表里的两段文字。"""

    key: str
    title: str
    aliases: tuple[str, ...] = ()
    required: str = "可选"
    help: str = ""


#: 模板的全部列（顺序即模板里的列顺序）；按表头识别，所以用户的表格里顺序可以不同
COLUMNS: tuple[Column, ...] = (
    Column("name", "测试项名称", ("名称", "步骤名称", "测试项", "步骤", "项目名称"), "必填", "这一行测试项的名字，会显示在测试页面和报告里"),
    Column("id", "步骤ID", ("ID", "节点ID"), "可选", "留空自动生成（step_1、step_2…）；字母开头，可用字母、数字、下划线、连字符"),
    Column(
        "protocol", "协议", ("通讯协议",), "条件必填",
        "内置仿真器 / 串口 / CAN / TCP / WiFi / Modbus / 蓝牙 / MQTT / J-Link / Carvera（填英文代码也行）；留空沿用上一行",
    ),
    Column("comm", "通讯项", ("通讯项名称",), "可选", "通讯配置页里的自定义通讯项，填名字或显示名；留空用该协议的内置通讯项"),
    Column("timeout_ms", "超时(ms)", ("超时", "超时时间", "超时(毫秒)"), "可选", "整个测试项的时间上限（毫秒），默认 5000"),
    Column("retries", "重试次数", ("重试",), "可选", "失败后重试几次，0~10，默认 0"),
    Column("on_fail", "失败后", ("失败处理", "失败策略", "出错后"), "可选", "停止（默认，后面的测试项不再执行）/ 继续（记为失败，继续往下测）"),
    Column(
        "action", "动作", ("动作类型", "主动作"), "可选",
        "发送并等待响应（默认）/ 仅发送 / 等待接收 / 设备操作 / 设置变量 / 文本提数 / 延时等待 / 固件烧录 / 打印变量 / 结果断言；"
        "留空时按填了哪些列判断",
    ),
    Column("data", "发送数据", ("数据", "命令", "发送内容", "指令"), "条件必填", "发给设备的文本或 HEX，可含 ${变量}"),
    Column("encoding", "编码", ("发送编码",), "可选", "文本（默认）/ HEX / JSON"),
    Column("operation", "设备操作", ("操作", "操作名"), "条件必填", "动作是设备操作时填操作名，如 read_holding_registers、status"),
    Column("params", "操作参数", ("参数",), "可选", "写成 名称=值，多个用逗号分开（address=0, count=2），或 JSON 对象（{\"address\": 0}）"),
    Column("variable", "变量名", (), "条件必填", "动作是设置变量：要设置的变量；动作是文本提数：从哪个变量里提取（留空取最近一次应答）"),
    Column("value", "变量值", (), "可选", "设置变量的值；数字、true/false、数组、对象按内容解析，其余按文本；可含 ${变量}"),
    Column("save_as", "保存为", ("保存变量", "存为", "响应保存为", "保存到变量"), "可选", "应答或操作结果存进哪个变量，后面的动作用 ${变量名} 引用"),
    Column("pattern", "提取正则", ("正则", "正则表达式"), "可选", "按正则从应答里取一段，取第 1 个圆括号里的内容，如 V([\\d.]+)"),
    Column("extract_as", "提取存为", ("提取到", "提取结果存为"), "条件必填", "提取到的值存进哪个变量"),
    Column("delay", "延时(ms)", ("延时", "延时时间", "等待(ms)", "等待时间", "延时(毫秒)"), "条件必填", "动作是延时等待时，等多少毫秒；这行的超时留空时自动放宽"),
    Column("firmware", "固件", ("固件名称", "固件名"), "条件必填", "动作是固件烧录时，填固件仓里登记的固件名或 ID"),
    Column("print_value", "打印内容", ("打印", "打印变量"), "条件必填", "写进报告的文字，可含 ${变量}，如 电压=${voltage}"),
    Column("actual", "判定对象", ("实际值", "判断对象", "断言对象"), "可选", "要比较的变量；留空取本行「保存为」的变量（没填则取最近一次应答）"),
    Column(
        "operator", "判定方式", ("比较方式", "比较符", "判定", "断言方式"), "可选",
        "等于 / 不等于 / 包含 / 不包含 / 正则匹配 / 大于 / 大于等于 / 小于 / 小于等于 / 数值区间 / 为真 / 存在且非空",
    ),
    Column(
        "expected", "期望值", ("期望", "期望结果", "预期值"), "条件必填",
        "区间写成 下限~上限（如 3.6~4.2）；通讯应答按文本比较，要按数值比较时在前面加 json:",
    ),
    Column("message", "失败提示", ("失败说明", "提示"), "可选", "判定不通过时显示在报告里的说明"),
)
COLUMN_TITLES = {column.key: column.title for column in COLUMNS}

#: 测试项本身的列（不属于某个动作）
ITEM_COLUMNS: dict[str, str] = {
    "id": "步骤ID", "name": "测试项名称", "protocol": "协议", "comm": "通讯项",
    "timeout_ms": "超时(ms)", "retries": "重试次数", "on_fail": "失败后",
}
#: 各主动作可以用到的列（判定列和打印列任何主动作都能带，见 ASSERT_COLUMNS / PRINT_COLUMN）
MAIN_COLUMNS: dict[str, frozenset[str]] = {
    "request": frozenset({"data", "encoding", "save_as", "pattern", "extract_as"}),
    "send": frozenset({"data", "encoding"}),
    "receive": frozenset({"save_as", "pattern", "extract_as"}),
    "execute": frozenset({"operation", "params", "save_as", "pattern", "extract_as"}),
    "set": frozenset({"variable", "value"}),
    "extract": frozenset({"pattern", "extract_as", "variable"}),
    "assert": frozenset(),
    "sleep": frozenset({"delay"}),
    "flash": frozenset({"firmware", "save_as", "pattern", "extract_as"}),
    "print": frozenset({"print_value"}),
}
ASSERT_COLUMNS = frozenset({"actual", "operator", "expected", "message"})
PRINT_COLUMN = "print_value"
#: 属于动作的列（测试项的列之外）
ACTION_COLUMN_KEYS = frozenset(COLUMN_TITLES) - frozenset(ITEM_COLUMNS) - {"action"}
#: 结果是数值、对象（而不是文本应答）的主动作：这些行的变量值和期望值按 JSON 解析
STRUCTURED_MAIN_ACTIONS = frozenset({"execute", "flash", "set"})

ACTION_LABELS: dict[str, str] = {
    "request": "发送并等待响应", "send": "仅发送", "receive": "等待接收", "execute": "设备操作",
    "set": "设置变量", "extract": "文本提数", "assert": "结果断言", "sleep": "延时等待",
    "flash": "固件烧录", "print": "打印变量",
}
ACTION_ALIASES = {
    "发送并等待": "request", "发送并等待应答": "request", "请求": "request", "等待响应": "request", "发送": "request",
    "只发送": "send", "不等待响应": "send", "下发": "send",
    "接收": "receive", "读取响应": "receive",
    "执行操作": "execute", "执行": "execute",
    "赋值": "set", "变量赋值": "set",
    "提取": "extract", "正则提取": "extract",
    "断言": "assert", "比较": "assert",
    "延时": "sleep", "等待": "sleep", "暂停": "sleep",
    "烧录": "flash", "烧录固件": "flash",
    "打印": "print", "输出": "print",
}
OPERATOR_LABELS: dict[str, str] = {
    "equals": "等于", "not_equals": "不等于", "contains": "包含", "not_contains": "不包含",
    "regex": "正则匹配", "gt": "大于", "gte": "大于等于", "lt": "小于", "lte": "小于等于",
    "between": "数值区间", "truthy": "为真", "exists": "存在且非空",
}
OPERATOR_ALIASES = {
    "=": "equals", "==": "equals", "≠": "not_equals", "!=": "not_equals", "<>": "not_equals",
    "正则": "regex", "regexp": "regex", "匹配": "regex",
    ">": "gt", ">=": "gte", "≥": "gte", "<": "lt", "<=": "lte", "≤": "lte",
    "区间": "between", "在区间": "between", "介于": "between", "范围": "between",
    "真": "truthy", "非空": "exists", "存在": "exists", "不为空": "exists",
}
ON_FAIL_LABELS = {"stop": "停止", "continue": "继续"}
ON_FAIL_ALIASES = {"失败即停": "stop", "停止后续": "stop", "中断": "stop", "继续执行": "continue", "忽略": "continue", "不中断": "continue"}
ENCODING_LABELS = {"text": "文本", "hex": "HEX", "json": "JSON"}
ENCODING_ALIASES = {"字符串": "text", "十六进制": "hex", "十六进制串": "hex"}
PROTOCOL_LABELS = {name: definition["label"] for name, definition in PROTOCOL_DEFINITIONS.items()}
PROTOCOL_ALIASES = {
    "仿真器": "simulator", "模拟器": "simulator",
    "串口": "serial", "com": "serial",
    "can总线": "can",
    "wi-fi": "wifi", "无线": "wifi",
    "蓝牙": "bluetooth", "ble": "bluetooth",
    "j-link": "jlink", "jlink": "jlink",
    "makera": "carvera",
}


def _cell_text(value: Any) -> str:
    """单元格的值统一转成文本：整数不带小数点，布尔转 true/false，空单元格是空串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value).strip()


def _keyword(text: str) -> str:
    """关键字比较前的归一：全角转半角、去掉全部空白、转小写。"""
    return "".join(unicodedata.normalize("NFKC", text).split()).lower()


def _keyword_table(labels: dict[str, str], aliases: dict[str, str]) -> dict[str, str]:
    """把“内部键 ↔ 中文名”和别名汇成一张归一化后的查找表（归一化后的写法 → 内部键）。"""
    table = {label: key for key, label in labels.items()}
    table.update({key: key for key in labels})
    table.update(aliases)
    return {_keyword(name): key for name, key in table.items()}


ACTION_TABLE = _keyword_table(ACTION_LABELS, ACTION_ALIASES)
OPERATOR_TABLE = _keyword_table(OPERATOR_LABELS, OPERATOR_ALIASES)
ON_FAIL_TABLE = _keyword_table(ON_FAIL_LABELS, ON_FAIL_ALIASES)
ENCODING_TABLE = _keyword_table(ENCODING_LABELS, ENCODING_ALIASES)
PROTOCOL_TABLE = _keyword_table(PROTOCOL_LABELS, PROTOCOL_ALIASES)
#: 表头 → 列（标题与别名都认）
_HEADER_TABLE = {
    _keyword(name): column
    for column in COLUMNS
    for name in (column.title, *column.aliases)
}


def _resolve(text: str, table: dict[str, str]) -> str | None:
    """把表格里的关键字（中文名、英文代码或别名）换成内部键；不认识返回 None。"""
    return table.get(_keyword(text))


def _openpyxl() -> Any:
    """延迟导入 openpyxl：只有导入模板 / 表格时才需要它，缺了给出明确的安装提示。"""
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 测试环境一定装了 openpyxl
        raise FlowTableError("服务器没有安装 openpyxl，无法读写 Excel 表格：请安装依赖后重启服务（uv sync，或 pip install openpyxl）") from exc
    return openpyxl


# ---------- 读表 ----------


@dataclass
class SheetTable:
    """一张流程表格：工作表名、数据行（Excel 行号 + 各列文本）、认不出的表头。"""

    name: str
    rows: list[tuple[int, dict[str, str]]]
    unknown_headers: list[str]


@dataclass
class WorkbookTables:
    """工作簿里和导入有关的内容：工作表清单、流程表格、「流程信息」工作表给出的默认值。"""

    sheets: list[str]
    table: SheetTable
    meta: dict[str, Any]


def _check_container(data: bytes) -> None:
    """确认是 zip 容器（xlsx 的外层格式），并检查解压后的总大小。"""
    if not data.startswith(b"PK"):
        raise FlowTableError("这不是 Excel 的 .xlsx 文件：旧版 .xls 或 CSV 请先在 Excel 里另存为 .xlsx")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile as exc:
        raise FlowTableError("文件已损坏或不是 Excel 的 .xlsx 文件") from exc
    if total > MAX_UNCOMPRESSED_BYTES:
        raise FlowTableError("表格解压后超过 50 MB，文件可能有问题")


#: 「流程信息」工作表第一列的可识别写法 → 定义里的键
_INFO_KEYS = {
    "流程名称": "name", "名称": "name",
    "产品型号": "product_model", "型号": "product_model",
    "工站代码": "station_code", "工站": "station_code",
    "失败复测次数": "max_retests", "最大复测次数": "max_retests", "复测次数": "max_retests",
}


def _read_info(raw_rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    """解析「流程信息」工作表（两列：项目、值）；没有这张表或没填的项不出现。"""
    meta: dict[str, Any] = {}
    for row in raw_rows:
        if len(row) < 2:
            continue
        key = _INFO_KEYS.get(_keyword(_cell_text(row[0])))
        value = _cell_text(row[1])
        if key and value:
            meta[key] = value
    if "max_retests" in meta:
        try:
            meta["max_retests"] = int(float(_keyword(str(meta["max_retests"])).replace(",", "")))
        except ValueError:
            pass  # 不是数字：原样交给编译校验报错
    return meta


def _find_header(raw_rows: list[tuple[Any, ...]]) -> tuple[int, dict[int, Column]] | None:
    """在前 HEADER_SEARCH_ROWS 行里找表头行：含有「测试项名称」的那一行。返回（行下标、列号 → 列），找不到返回 None。

    同一列出现两次（比如两个「期望值」）时取左边那个。
    """
    for index, row in enumerate(raw_rows[:HEADER_SEARCH_ROWS]):
        columns: dict[int, Column] = {}
        for position, cell in enumerate(row):
            column = _HEADER_TABLE.get(_keyword(_cell_text(cell)))
            if column is not None and column.key not in {item.key for item in columns.values()}:
                columns[position] = column
        if any(column.key == "name" for column in columns.values()):
            return index, columns
    return None


def read_workbook(data: bytes, sheet: str | None = None) -> WorkbookTables:
    """读出工作簿里的流程表格与流程信息。sheet 指定工作表名；不指定时取第一张非辅助工作表。"""
    _check_container(data)
    openpyxl = _openpyxl()
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl 的异常类型很多，统一换成带提示的 FlowTableError
        raise FlowTableError(f"无法读取这个文件，请确认它是 Excel 2007 以上的 .xlsx 表格：{exc}") from exc
    try:
        sheets = list(workbook.sheetnames)
        name = sheet or next((item for item in sheets if item not in _AUX_SHEETS), None)
        if name is None:
            raise FlowTableError("工作簿里没有流程表格：请保留模板里的「测试流程」工作表")
        if name not in sheets:
            raise FlowTableError(f"工作簿里没有名为「{name}」的工作表（现有：{'、'.join(sheets)}）")
        raw_rows = [tuple(row) for row in workbook[name].iter_rows(values_only=True)]
        meta = _read_info([tuple(row) for row in workbook[INFO_SHEET].iter_rows(values_only=True)]) if INFO_SHEET in sheets else {}
    finally:
        workbook.close()

    found = _find_header(raw_rows)
    if found is None:
        raise FlowTableError(f"没找到表头：请在前 {HEADER_SEARCH_ROWS} 行内放一行表头，且至少有「测试项名称」这一列（可以参考下载的模板）")
    header_index, columns = found
    header_row = raw_rows[header_index]
    known = {_keyword(_cell_text(header_row[position])) for position in columns}
    unknown_headers = [
        _cell_text(cell) for cell in header_row
        if _cell_text(cell) and _keyword(_cell_text(cell)) not in known
    ]
    rows: list[tuple[int, dict[str, str]]] = []
    for offset, raw in enumerate(raw_rows[header_index + 1:]):
        cells = {column.key: _cell_text(raw[position]) if position < len(raw) else "" for position, column in columns.items()}
        if any(cells.values()):
            rows.append((header_index + offset + 2, cells))  # Excel 行号从 1 数：表头下第一行是 header_index + 2
    return WorkbookTables(sheets=sheets, table=SheetTable(name=name, rows=rows, unknown_headers=unknown_headers), meta=meta)


# ---------- 表格 → 流程定义 ----------


@dataclass
class BuildResult:
    """表格转流程的结果：有错误时 definition 为 None，errors 逐条带 Excel 行号与列名。"""

    definition: dict[str, Any] | None
    errors: list[dict[str, Any]]
    warnings: list[str]
    rows: list[dict[str, Any]]
    comm_refs: list[dict[str, Any]]


def infer_main_action(cells: dict[str, str]) -> str | None:
    """「动作」留空时按填了哪些列推断主动作；哪列都没填返回 None。

    填了发送数据时：带了保存为、判定、提取或打印，说明要等应答（发送并等待响应）；否则按仅发送处理。
    """
    if cells.get("data"):
        has_followup = any(cells.get(key) for key in ("save_as", "operator", "pattern", PRINT_COLUMN))
        return "request" if has_followup else "send"
    for key, action in (
        ("operation", "execute"), ("pattern", "extract"), ("variable", "set"), ("delay", "sleep"),
        ("firmware", "flash"), (PRINT_COLUMN, "print"), ("operator", "assert"),
    ):
        if cells.get(key):
            return action
    return None


def _number(text: str) -> int | float | None:
    """文本转数值（整数去掉小数点）；不是有限数值返回 None。"""
    try:
        value = float(_keyword(text).replace(",", ""))
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return int(value) if value.is_integer() else value


def _integer(text: str) -> int | None:
    """文本转整数（“500.0”也算 500）；不是整数返回 None。"""
    value = _number(text)
    return value if isinstance(value, int) else None


_FULLWIDTH_PUNCTUATION = str.maketrans({
    "，": ",", "；": ";", "：": ":", "（": "(", "）": ")", "［": "[", "］": "]", "｛": "{", "｝": "}",
    "＝": "=", "～": "~", "\u3000": " ",
})


def _machine_text(text: str) -> str:
    """“机器读”的内容（参数、区间）里的全角标点转半角；发送数据、提示语等保持原样。"""
    return text.translate(_FULLWIDTH_PUNCTUATION)


def _typed(text: str, *, structured: bool) -> tuple[Any, str | None]:
    """单元格里的值 → 定义里的值，返回（值、错误说明）。

    默认按文本；带 json: 前缀时按 JSON 解析；structured 为 True（结果是数值或对象的行）时，
    数字、true/false/null、数组、对象按 JSON 解析，带英文双引号的按 JSON 字符串（即去掉引号的文本），
    其余（如 OK、1.0.0）仍是文本。
    """
    if text.startswith("json:"):
        try:
            return json.loads(text[len("json:"):].strip()), None
        except ValueError as exc:
            return text, f"json: 后面不是合法的 JSON：{exc}"
    if structured and re.match(r'[-0-9\[{tfn"]', text):
        try:
            return json.loads(text), None
        except ValueError:
            return text, None
    return text, None


_RANGE_SEPARATORS = re.compile(r"[~～〜,，;；]")


def _range(text: str, fail: Any) -> list[int | float] | None:
    """“3.6~4.2”“[3.6, 4.2]”→ [下限, 上限]；写法不对时记一条错误并返回 None。

    下限大于上限也在这里拦下（与编译器的 between 校验一致）：颠倒的区间执行时恒判失败。
    """
    parts = [part.strip() for part in _RANGE_SEPARATORS.split(_machine_text(text).strip().strip("[]"))]
    numbers = [_number(part) for part in parts]
    if len(parts) == 2 and all(number is not None for number in numbers):
        low, high = numbers
        if low > high:
            fail("期望值", f"区间下限不能大于上限（现在是「{text}」）")
            return None
        return [low, high]
    fail("期望值", f"数值区间要写成“下限~上限”，如 3.6~4.2（现在是「{text}」）")
    return None


def _params(text: str) -> dict[str, Any]:
    """操作参数：JSON 对象，或“名称=值”用逗号分开（值按内容解析，其余按文本）。写法不对抛 ValueError。"""
    body = _machine_text(text).strip()
    if body.startswith("{"):
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError("JSON 格式的参数必须是一个对象，如 {\"address\": 0, \"count\": 2}")
        return value
    params: dict[str, Any] = {}
    for part in re.split(r"[,;\n]+", body):
        if not part.strip():
            continue
        key, separator, raw = part.partition("=")
        if not separator:
            raise ValueError(f"参数要写成 名称=值（多个用逗号分开），「{part.strip()}」里没有 =")
        params[key.strip()] = _typed(raw.strip(), structured=True)[0]
    if not params:
        raise ValueError("没有解析到任何参数")
    return params


def _expected_value(text: str, operator: str, *, structured: bool, fail: Any) -> Any:
    """期望值按判定方式定类型：区间 → [下限, 上限]；数值比较 → 数值；其余按文本（或按内容解析）。"""
    if operator == "between":
        return _range(text, fail)
    if operator in {"gt", "gte", "lt", "lte"}:
        number = _number(text)
        return number if number is not None else text  # ${limit} 这类模板留到执行时再转数值
    value, problem = _typed(text, structured=structured)
    if problem:
        fail("期望值", problem)
    return value


def _summary(actions: list[dict[str, Any]]) -> str:
    """把一行的动作写成一句预览文字，如“发送并等待响应 AT+SN? → device_sn；${device_sn} 等于 ${sn}”。"""
    parts: list[str] = []
    for action in actions:
        kind = action["type"]
        saved = f" → {action['save_as']}" if action.get("save_as") else ""
        if kind in {"request", "send"}:
            parts.append(f"{ACTION_LABELS[kind]} {action.get('data', '')}{saved}")
        elif kind == "receive":
            parts.append(f"等待接收{saved}")
        elif kind == "execute":
            parts.append(f"设备操作 {action['operation']}{saved}")
        elif kind == "set":
            parts.append(f"{action['variable']} = {action['value']}")
        elif kind == "extract":
            parts.append(f"{action['variable']} ← /{action['pattern']}/")
        elif kind == "sleep":
            parts.append(f"延时 {action['duration_ms']} ms")
        elif kind == "flash":
            parts.append(f"烧录 {action['firmware']}{saved}")
        elif kind == "print":
            parts.append(f"打印 {action['value']}")
        elif kind == "assert":
            parts.append(f"{action['actual']} {OPERATOR_LABELS[action['operator']]} {action.get('expected', '')}".strip())
    return "；".join(parts)


_STEP_ERROR = re.compile(r"^steps\[(\d+)\](?:\.actions\[(\d+)\])?(?:\.([A-Za-z_]+))?\s*(.*)$")


def _map_compile_errors(
    messages: list[str], step_rows: list[int], action_columns: list[list[dict[str, str]]],
) -> list[dict[str, Any]]:
    """把编译错误里的 steps[i].actions[j].字段 换算成 Excel 行号和列名；和具体测试项无关的错误原样保留。"""
    mapped: list[dict[str, Any]] = []
    for message in messages:
        generic = {"row": None, "column": "", "message": message}
        match = _STEP_ERROR.match(message)
        if not match or int(match.group(1)) >= len(step_rows):
            mapped.append(generic)
            continue
        index = int(match.group(1))
        action_index = None if match.group(2) is None else int(match.group(2))
        field_name, rest = match.group(3) or "", match.group(4)
        if action_index is None:
            column = ITEM_COLUMNS.get(field_name, "")
        else:
            fields = action_columns[index][action_index] if action_index < len(action_columns[index]) else {}
            column = fields.get(field_name, "")
        mapped.append({"row": step_rows[index], "column": column, "message": rest or message})
    return mapped


def build_definition(
    tables: WorkbookTables,
    comm_items: dict[str, str] | None = None,
    comm_labels: dict[str, str] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> BuildResult:
    """流程表格 → v1 流程定义，并做编译校验。行错误一次性收集；有任何错误时不返回定义。

    comm_items 为“通讯项名字 → 协议类型”，comm_labels 为“通讯项显示名 → 名字”（都来自通讯配置）；
    不传 comm_items 时不检查通讯项是否存在（与 compile_script 的约定一致）；
    firmware_resolver 用于确认“固件烧录”动作引用的固件存在（不传时查本机固件仓，Hub 传它自己的固件仓库）。
    """
    known_comms = comm_items or {}
    labels = {_keyword(label): name for label, name in (comm_labels or {}).items()}
    table = tables.table
    errors: list[dict[str, Any]] = []
    warnings = [f"「{header}」列不是模板里的列，已忽略" for header in table.unknown_headers]
    steps: list[dict[str, Any]] = []
    step_rows: list[int] = []
    action_columns: list[list[dict[str, str]]] = []
    summaries: list[dict[str, Any]] = []
    comm_refs: dict[str, dict[str, Any]] = {}
    reported_comms: set[str] = set()  # 不存在的通讯项只报一次：后面的行沿用它，逐行重复报没有意义
    last_protocol = last_comm = ""
    data_rows = table.rows

    if len(data_rows) > MAX_STEPS:
        errors.append({"row": None, "column": "", "message": f"单个流程最多 {MAX_STEPS} 行测试项，现在有 {len(data_rows)} 行，请拆成多个流程"})
    elif not data_rows:
        errors.append({"row": None, "column": "", "message": "表格里没有测试项：表头下面要有数据行"})

    for order, (row_number, cells) in enumerate(data_rows[:MAX_STEPS], start=1):
        errors_before = len(errors)

        def fail(column: str, message: str, row: int = row_number) -> None:
            errors.append({"row": row, "column": column, "message": message})

        def get(key: str) -> str:
            return cells.get(key, "")

        name = get("name")
        if not name:
            if any(get(key) for key in ACTION_COLUMN_KEYS):
                fail("测试项名称", "这一行填了动作或判定内容，但没有测试项名称")
            continue

        # 协议与通讯项：留空沿用上一行；通讯项填的是显示名时换成名字，并据此反推协议
        comm = ""
        if get("comm"):
            comm = get("comm") if get("comm") in known_comms else labels.get(_keyword(get("comm")), get("comm"))
            if comm_items is not None and comm not in known_comms:
                if comm not in reported_comms:
                    reported_comms.add(comm)
                    fail("通讯项", f"通讯项「{get('comm')}」不存在：请填通讯配置里的名字或显示名，或先到通讯配置页新建")
                comm = ""  # 这一条已经报过：不再写进步骤，免得编译阶段对沿用它的每一行重复报
        if get("protocol"):
            protocol = _resolve(get("protocol"), PROTOCOL_TABLE) or ""
            if not protocol:
                fail("协议", f"不认识的协议「{get('protocol')}」，可填：{'、'.join(PROTOCOL_LABELS.values())}")
        elif comm in known_comms:
            protocol = known_comms[comm]
        else:
            protocol = last_protocol
            if not protocol:
                fail("协议", "「协议」留空时沿用上一行；这是第一行，请填写协议或通讯项")
        if not get("comm") and protocol == last_protocol:
            comm = last_comm
        if protocol:
            last_protocol = protocol
        last_comm = comm

        step_id = get("id") or f"step_{order}"
        timeout_ms: int | None = None
        if get("timeout_ms"):
            timeout_ms = _integer(get("timeout_ms"))
            if timeout_ms is None:
                fail("超时(ms)", f"要填整数（毫秒），现在是「{get('timeout_ms')}」")
        retries = _integer(get("retries")) if get("retries") else 0
        if retries is None:
            fail("重试次数", f"要填整数，现在是「{get('retries')}」")
            retries = 0
        on_fail = "stop"
        if get("on_fail"):
            on_fail = _resolve(get("on_fail"), ON_FAIL_TABLE) or ""
            if not on_fail:
                on_fail = "stop"
                fail("失败后", f"只能填“停止”或“继续”，现在是「{get('on_fail')}」")

        action_text = get("action")
        main = _resolve(action_text, ACTION_TABLE) if action_text else infer_main_action(cells)
        if not main:
            fail(
                "动作" if action_text else "测试项名称",
                f"不认识的动作「{action_text}」，可填：{'、'.join(ACTION_LABELS.values())}" if action_text
                else "这一行没有可识别的内容：请填写发送数据、设备操作、判定方式等至少一列",
            )
            continue
        structured = main in STRUCTURED_MAIN_ACTIONS
        actions: list[dict[str, Any]] = []
        columns: list[dict[str, str]] = []
        saved = ""
        latest = ""  # 本行最近产出的变量（提取存为 / 保存为 / 设置的变量）：判定对象留空时用它

        def variable_name(key: str, *, required: bool) -> str:
            """读一列变量名并校验；required 时没填记一条错误。"""
            text = get(key)
            if not text:
                if required:
                    fail(COLUMN_TITLES[key], f"动作是「{ACTION_LABELS[main]}」时需要填写「{COLUMN_TITLES[key]}」")
                return ""
            if not VARIABLE_PATTERN.fullmatch(text):
                fail(COLUMN_TITLES[key], f"要是合法的变量名（字母或下划线开头，只用字母、数字、下划线）：{text!r}")
                return ""
            return text

        def build_assert(source: str) -> None:
            """按判定列生成结果断言；判定对象留空取 source（本行刚产出的变量），没有就取最近一次应答。"""
            operator_text = get("operator")
            operator = _resolve(operator_text, OPERATOR_TABLE) if operator_text else ""
            if not operator:
                fail(
                    "判定方式",
                    f"不认识的判定方式「{operator_text}」，可填：{'、'.join(OPERATOR_LABELS.values())}" if operator_text
                    else "判定需要填写「判定方式」",
                )
                return
            action: dict[str, Any] = {
                "type": "assert",
                "actual": get("actual") or (f"${{{source}}}" if source else "last_response"),
                "operator": operator,
            }
            if operator not in {"truthy", "exists"}:
                if not get("expected"):
                    fail("期望值", f"判定方式是「{OPERATOR_LABELS[operator]}」时需要填写「期望值」")
                else:
                    action["expected"] = _expected_value(get("expected"), operator, structured=structured, fail=fail)
            if get("message"):
                action["message"] = get("message")
            actions.append(action)
            columns.append({"actual": "判定对象", "operator": "判定方式", "expected": "期望值", "message": "失败提示"})

        if main in {"request", "send"}:
            data = get("data")
            if not data:
                fail("发送数据", f"动作是「{ACTION_LABELS[main]}」时需要填写「发送数据」")
            encoding = "text"
            if get("encoding"):
                encoding = _resolve(get("encoding"), ENCODING_TABLE) or ""
                if not encoding:
                    encoding = "text"
                    fail("编码", "只能填“文本”“HEX”或“JSON”")
            action = {"type": main, "data": data, "encoding": encoding}
            fields = {"data": "发送数据", "encoding": "编码"}
            if main == "request":
                saved = variable_name("save_as", required=False)
                if saved:
                    action["save_as"] = saved
                    fields["save_as"] = "保存为"
            actions.append(action)
            columns.append(fields)
        elif main == "receive":
            saved = variable_name("save_as", required=True)
            actions.append({"type": "receive", "save_as": saved or "response"})
            columns.append({"save_as": "保存为"})
        elif main == "execute":
            operation = get("operation")
            if not operation:
                fail("设备操作", "动作是「设备操作」时需要填写「设备操作」（操作名，如 read_holding_registers）")
            action: dict[str, Any] = {"type": "execute", "operation": operation or "unknown", "params": {}}
            fields = {"operation": "设备操作", "params": "操作参数"}
            if get("params"):
                try:
                    action["params"] = _params(get("params"))
                except ValueError as exc:
                    fail("操作参数", str(exc))
            saved = variable_name("save_as", required=False)
            if saved:
                action["save_as"] = saved
                fields["save_as"] = "保存为"
            actions.append(action)
            columns.append(fields)
        elif main == "set":
            variable = variable_name("variable", required=True)
            value, problem = _typed(get("value"), structured=True) if get("value") else ("", None)
            if problem:
                fail("变量值", problem)
            actions.append({"type": "set", "variable": variable or "value", "value": value})
            columns.append({"variable": "变量名", "value": "变量值"})
            latest = variable
        elif main == "extract":
            pattern = get("pattern")
            if not pattern:
                fail("提取正则", "动作是「文本提数」时需要填写「提取正则」")
            target = variable_name("extract_as", required=True)
            source_variable = variable_name("variable", required=False)
            actions.append({
                "type": "extract",
                "source": f"${{{source_variable}}}" if source_variable else "last_response",
                "pattern": pattern,
                "variable": target or "value",
            })
            columns.append({"source": "变量名", "pattern": "提取正则", "variable": "提取存为"})
            latest = target
        elif main == "sleep":
            delay_text = get("delay")
            delay = _integer(delay_text) if delay_text else None
            if delay is None:
                fail(
                    "延时(ms)",
                    f"要填整数（毫秒），现在是「{delay_text}」" if delay_text else "动作是「延时等待」时需要填写「延时(ms)」",
                )
            if timeout_ms is None:
                # sleep 不能超过测试项时限：没填超时时按“延时 + 1 秒”放宽，至少 5 秒
                timeout_ms = max(5000, (delay or 0) + 1000)
            actions.append({"type": "sleep", "duration_ms": delay or 0})
            columns.append({"duration_ms": "延时(ms)"})
        elif main == "flash":
            firmware = get("firmware")
            if not firmware:
                fail("固件", "动作是「固件烧录」时需要填写「固件」")
            action = {"type": "flash", "firmware": firmware}
            fields = {"firmware": "固件"}
            saved = variable_name("save_as", required=False)
            if saved:
                action["save_as"] = saved
                fields["save_as"] = "保存为"
            actions.append(action)
            columns.append(fields)
        elif main == "print":
            text = get(PRINT_COLUMN)
            if not text:
                fail("打印内容", "动作是「打印变量」时需要填写「打印内容」")
            actions.append({"type": "print", "value": text})
            columns.append({"value": "打印内容"})
        else:  # main == "assert"
            build_assert("")
        latest = latest or saved

        # 和这个主动作放不到一行的列：明确报错，不悄悄忽略
        allowed = MAIN_COLUMNS[main] | ASSERT_COLUMNS | {PRINT_COLUMN}
        disallowed = {key for key in ACTION_COLUMN_KEYS if get(key) and key not in allowed}
        for key in (column.key for column in COLUMNS if column.key in disallowed):
            fail(COLUMN_TITLES[key], f"动作是「{ACTION_LABELS[main]}」时，「{COLUMN_TITLES[key]}」不应填写")
        if not get("operator") and (get("expected") or get("actual") or get("message")):
            fail("判定方式", "填了期望值、判定对象或失败提示时，需要填写「判定方式」")

        # 后续动作（顺序固定）：文本提数 → 结果断言 → 打印变量
        if main != "extract" and "pattern" not in disallowed and get("pattern"):
            extracted = variable_name("extract_as", required=True)
            actions.append({
                "type": "extract",
                "source": f"${{{saved}}}" if saved else "last_response",
                "pattern": get("pattern"),
                "variable": extracted or "value",
            })
            columns.append({"pattern": "提取正则", "variable": "提取存为"})
            latest = extracted
        if main != "assert" and get("operator"):
            build_assert(latest)
        if main != "print" and get(PRINT_COLUMN):
            actions.append({"type": "print", "value": get(PRINT_COLUMN)})
            columns.append({"value": "打印内容"})

        if len(errors) > errors_before:
            continue
        step: dict[str, Any] = {
            "id": step_id,
            "name": name,
            "protocol": protocol,
            "timeout_ms": 5000 if timeout_ms is None else timeout_ms,
            "retries": retries,
            "on_fail": on_fail,
        }
        if comm:
            step["comm"] = comm
            comm_refs.setdefault(comm, {"name": comm, "protocol": known_comms.get(comm, ""), "exists": comm in known_comms})
        step["actions"] = actions
        steps.append(step)
        step_rows.append(row_number)
        action_columns.append(columns)
        summaries.append({"row": row_number, "name": name, "summary": _summary(actions)})

    meta = tables.meta
    definition: dict[str, Any] = {
        "schema_version": 1,
        "name": meta.get("name", ""),
        "product_model": meta.get("product_model", ""),
        "station_code": meta.get("station_code", ""),
        "variables": {},
        "steps": steps,
    }
    if "max_retests" in meta:
        definition["max_retests"] = meta["max_retests"]

    # 编译校验：对能构建出来的步骤照常编译（即使别的行有错误），一次把问题列全
    if steps:
        # 流程名称、产品型号在导入弹窗里还要确认：这里先用占位值编译，只校验表格内容
        probe = dict(definition, name=definition["name"] or "表格导入", product_model=definition["product_model"] or "表格导入")
        try:
            compiled = compile_script(probe, comm_items, None, firmware_resolver)
        except ScriptValidationError as exc:
            errors.extend(_map_compile_errors(exc.errors, step_rows, action_columns))
        else:
            if not errors:  # 表格行全部有效且编译通过：用编译规范化后的定义
                compiled["name"], compiled["product_model"] = definition["name"], definition["product_model"]
                definition = compiled
    return BuildResult(
        definition=None if errors else definition,
        errors=errors,
        warnings=warnings,
        rows=summaries,
        comm_refs=list(comm_refs.values()),
    )


def import_table(
    data: bytes,
    sheet: str | None = None,
    *,
    comm_items: dict[str, str] | None = None,
    comm_labels: dict[str, str] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> dict[str, Any]:
    """读表 + 转流程 + 编译校验，得到接口直接返回的结果（不落库）。"""
    tables = read_workbook(data, sheet)
    result = build_definition(tables, comm_items, comm_labels, firmware_resolver)
    return {
        "sheet": tables.table.name,
        # 可切换的工作表：「流程信息」「说明」是辅助表，列出来只会让人选到“没找到表头”
        "sheets": [name for name in tables.sheets if name not in _AUX_SHEETS],
        "meta": tables.meta,
        "rows": result.rows,
        "comm_items": result.comm_refs,
        "definition": result.definition,
        "valid": not result.errors,
        "errors": result.errors,
        "warnings": result.warnings,
    }


# ---------- 模板 ----------

#: 模板里的示例行：全部用内置仿真器，导入后不改也能直接跑通
TEMPLATE_EXAMPLES: tuple[dict[str, str], ...] = (
    {"name": "SN 绑定核验", "protocol": "内置仿真器", "data": "AT+SN?", "save_as": "device_sn", "operator": "等于", "expected": "${sn}"},
    {"name": "固件版本检查", "data": "AT+VERSION?", "save_as": "firmware", "retries": "1", "operator": "等于", "expected": "1.0.0"},
    {"name": "电源电压检查", "data": "AT+VOLTAGE?", "save_as": "voltage", "on_fail": "继续", "operator": "数值区间", "expected": "11~13"},
    {"name": "电源电压（文本提数）", "data": "AT+VOLTAGE?", "pattern": "([\\d.]+)", "extract_as": "voltage_num", "operator": "大于", "expected": "0"},
    {"name": "设备操作示例", "action": "设备操作", "operation": "selftest", "save_as": "result", "operator": "等于", "expected": "OK"},
    {"name": "记录测试次数", "action": "设置变量", "variable": "test_count", "value": "3"},
    {"name": "等待稳定", "action": "延时等待", "delay": "500"},
    {"name": "打印电压", "action": "打印变量", "print_value": "电压=${voltage}"},
)

_TEMPLATE_RULES = (
    "一行 = 一个测试项；行内的动作顺序固定：主动作 → 文本提数 → 结果断言 → 打印变量。",
    "表头按名字识别，列的顺序可以随意调整；不是模板里的列会被忽略，可以放自己的备注。",
    "「协议」「通讯项」留空时沿用上一行（合并单元格也可以）；「动作」留空时按填了哪些列判断。",
    "通讯应答的期望值按文本比较；设备操作 / 固件烧录 / 设置变量的结果按内容解析（数字、true/false、数组、对象）。"
    " 任何值前面加 json: 都可以强制按 JSON 解析，如 json:123。",
    "「数值区间」写成 下限~上限，如 3.6~4.2；「大于」「小于」等按数值比较。",
    "表格只能表达按顺序执行的步骤；条件、循环、并行、子流程和结构化帧等，导入后在“流程编排”的画布里添加。",
    f"单个流程最多 {MAX_STEPS} 行测试项。示例行都使用内置仿真器，不改也能直接导入并运行。",
)


def template_workbook() -> bytes:
    """生成导入模板（.xlsx 文件内容）：「测试流程」示例行、「流程信息」默认值、「说明」列文档。"""
    openpyxl = _openpyxl()
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = TEMPLATE_SHEET
    sheet.append([column.title for column in COLUMNS])
    for example in TEMPLATE_EXAMPLES:
        sheet.append([example.get(column.key, "") for column in COLUMNS])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="FFF1CC")
    sheet.freeze_panes = "A2"
    dropdowns = {
        "protocol": list(PROTOCOL_LABELS.values()),
        "on_fail": list(ON_FAIL_LABELS.values()),
        "action": list(ACTION_LABELS.values()),
        "encoding": list(ENCODING_LABELS.values()),
        "operator": list(OPERATOR_LABELS.values()),
    }
    for index, column in enumerate(COLUMNS, start=1):
        letter = get_column_letter(index)
        width = max(len(column.title), *(len(example.get(column.key, "")) for example in TEMPLATE_EXAMPLES))
        sheet.column_dimensions[letter].width = min(40, max(10, width * 2))
        if column.key in dropdowns:
            # 下拉只是方便选择：填英文代码或别名也要能通过，所以用“警告”级别而不是直接拒绝
            validation = DataValidation(
                type="list", formula1=f'"{",".join(dropdowns[column.key])}"', allow_blank=True,
                errorStyle="warning", errorTitle="不在下拉列表里", error="可以从下拉列表选择，也可以填英文代码。",
            )
            sheet.add_data_validation(validation)
            validation.add(f"{letter}2:{letter}201")

    info = workbook.create_sheet(INFO_SHEET)
    for row in (
        ("流程名称", "示例流程（导入后可以修改）", "必填"),
        ("产品型号", "", "必填：要和系统里“MES 集成”页的产品型号一致"),
        ("工站代码", "", "可选：绑定后只在对应工站可选；一个工站可以绑定多个流程，留空表示不限工站"),
        ("失败复测次数", "", "可选：0~20，留空跟随工位策略"),
    ):
        info.append(list(row))
    info.column_dimensions["A"].width = 16
    info.column_dimensions["B"].width = 40
    info.column_dimensions["C"].width = 60

    help_sheet = workbook.create_sheet(HELP_SHEET)
    for rule in _TEMPLATE_RULES:
        help_sheet.append([rule])
    help_sheet.append([])
    help_sheet.append(["列名", "必填", "说明"])
    for column in COLUMNS:
        help_sheet.append([column.title, column.required, column.help])
    help_sheet.column_dimensions["A"].width = 60
    help_sheet.column_dimensions["B"].width = 12
    help_sheet.column_dimensions["C"].width = 90

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
