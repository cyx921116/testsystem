"""通用工具函数：时间戳、ID 生成、JSON 序列化，以及流程变量模板解析。

模板语法约定（测试流程的动作参数、MES 报文映射等大量使用）：
- ``${变量}`` / ``${a.b.0}``：从上下文按点路径取值，路径段支持字典键和列表下标；
- 整个字符串恰好是一个占位符时保留原始类型（数字/布尔/对象），否则替换为字符串拼接；
- 裸路径（不含 ${} 的 ``flash_result.ok`` 形式）仅在断言取值时启用，见 ``resolve_value``。
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import re
import sys
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import quote


def trash_revision(connection: Any) -> str:
    """在列表读取或清空事务中计算回收站的版本，涵盖未显示的其他页。"""
    digest = hashlib.sha256()
    for row in connection.execute(
        "SELECT report_no, run_id, deleted_at FROM reports WHERE deleted_at IS NOT NULL ORDER BY report_no"
    ):
        digest.update(json_dumps(list(row)).encode("utf-8"))
    return digest.hexdigest()


def utc_now() -> str:
    """返回 UTC 当前时间的 ISO-8601 字符串（毫秒精度，Z 后缀），全系统统一的时间格式。"""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _utc_text(value: datetime) -> str:
    """带时区的 datetime → 与 utc_now() 同格式的 UTC 文本（库里的时间按字符串比较，格式必须一致）。"""
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_time_before_days(days: float) -> str:
    """几天前的 UTC 文本：清理过期记录（老化轮次、操作日志等）时的截止时刻。"""
    return _utc_text(datetime.now(UTC) - timedelta(days=days))


def local_day_bounds_utc(day_start_hour: int = 0) -> tuple[str, str]:
    """本地“统计日”的起止时刻（UTC 文本，左闭右开），供按 finished_at 区间统计今天/某天。

    库里存的是 UTC，直接截日期前 10 位会把本地 0~8 点的测试算到前一天；这里按本地日历日换算。
    day_start_hour 可指定日切时刻（如早班 6 点交接的产线传 6）。
    """
    now_local = datetime.now().astimezone()
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    if now_local.hour < day_start_hour:
        start -= timedelta(days=1)
    start += timedelta(hours=day_start_hour)
    return _utc_text(start), _utc_text(start + timedelta(days=1))


def local_date_bounds_utc(date_text: str, day_start_hour: int = 0) -> tuple[str, str] | None:
    """本地日期文本（YYYY-MM-DD）→ 那一天的起止 UTC 文本；日期格式不对返回 None。"""
    try:
        start = datetime.strptime(date_text.strip(), "%Y-%m-%d").astimezone()
    except ValueError:
        return None
    start = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=day_start_hour)
    return _utc_text(start), _utc_text(start + timedelta(days=1))


def local_time_text(value: str | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """库里的 UTC ISO 时间 → 本地时间文本（Excel、CSV 等给人看的地方用）；空值或无法解析时原样返回。"""
    if not value:
        return ""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().strftime(fmt)
    except ValueError:
        return str(value)


def new_id(prefix: str) -> str:
    """生成带业务前缀的全局唯一 ID，如 ``run_9f3c...``、``rpt_...``，便于日志辨认。"""
    return f"{prefix}_{uuid.uuid4().hex}"


def json_dumps(value: Any) -> str:
    """紧凑 JSON 序列化：保留中文（ensure_ascii=False）、无空白、非标准类型兜底为字符串。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def sha256_json(value: Any) -> str:
    """对 JSON 值做内容哈希：用统一的紧凑序列化，终端与 Hub 算出的结果一致。"""
    return hashlib.sha256(json_dumps(value).encode("utf-8")).hexdigest()


def flow_content_hash(
    name: Any, product_model: Any, station_code: Any, version: Any, enabled: Any, definition: Any
) -> str:
    """流程内容哈希：名称、产品、工站、版本与定义一起算（启用状态不算，``enabled`` 参数只为兼容保留）。

    只算定义会把“改名/换工站”误判为内容未变，Hub 会把这些推送当成幂等请求忽略。
    启用状态是元数据开关而不是内容：Hub 规定“内容变了版本号必须递增”，把启停算进内容的话，
    停用 / 启用一个流程就得升版本，终端停用后推送还会因为“同一版本号对应不同内容”被 Hub 拒绝、
    再被远端的启用状态覆盖回来。启停前后的哈希相同，是否真的有变化由调用方另外比较启用状态。
    """
    return sha256_json(
        {
            "name": str(name or ""),
            "product_model": str(product_model or ""),
            "station_code": str(station_code or ""),
            "version": int(version or 0),
            "definition": definition,
        }
    )


def attachment_headers(filename: str, fallback: str = "download") -> dict[str, str]:
    """Content-Disposition：文件名含中文等非 ASCII 字符时用 RFC 5987 的 filename*，并给一个纯 ASCII 的 filename 兜底。

    fallback 只保留字母、数字、点、下划线和连字符，保证不认 filename* 的浏览器和下载工具拿到的文件名不乱码。
    """
    ascii_name = "".join(
        character if character.isascii() and (character.isalnum() or character in "._-") else "_"
        for character in fallback
    ).strip("._")
    return {
        "Content-Disposition": f"attachment; filename=\"{ascii_name or 'download'}\"; filename*=UTF-8''{quote(filename, safe='')}",
    }


def log_exception() -> None:
    """把当前异常的堆栈记进日志；没配置 logging（或日志写不出去）时退回直接写标准错误。

    给后台线程的兜底 except 用：记日志这个动作本身不能再抛异常（比如终端是 GBK 编码、
    堆栈里有写不出的字符），否则线程会直接退出。
    """
    if logging.getLogger().handlers:
        try:
            logging.getLogger("testsystem").error("后台任务出错", exc_info=True)
            return
        except Exception:  # noqa: BLE001 - 兜底：日志系统自身出问题时退回写标准错误
            pass
    text = "".join(traceback.format_exception(*sys.exc_info()))
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - 兜底：换成只含 ASCII 的文本再试一次
        try:
            sys.stderr.write(text.encode("ascii", "backslashreplace").decode("ascii"))
            sys.stderr.flush()
        except Exception:
            pass


# ${...} 占位符；花括号内不允许再嵌套花括号
_TEMPLATE_PATTERN = re.compile(r"\$\{([^{}]+)\}")
# 裸变量路径：标识符加若干点分段（如 flash_result.ok），用于断言的免 ${} 取值
_BARE_PATH_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*")

#: 正则回溯量的预算。Python 的 ``re`` 没有超时，匹配期间还占着 GIL：回溯一旦失控，整个进程都卡住。
#: ``regex_backtracking_risk`` 按最坏情况估算回溯量 ``K × (文本长度 + 1) ** D``（见 ``_RegexBacktrack``），
#: 在 ``REGEX_MAX_TEXT_CHARS`` 个字符的文本上超过 ``_REGEX_BACKTRACK_BUDGET`` 的写法，保存前就拦下。
#: 预算按实测定：回溯每秒约 0.2~2.5 亿次（``^\d+\s*\d+$`` 这类最快，被重复包着的可选片段最慢），
#: 所以放行的写法最坏卡 1.3 秒以内，之后自己恢复。锚定的两段并列（2.5×10⁷）刚好在预算以内。
REGEX_MAX_TEXT_CHARS = 5000
_REGEX_BACKTRACK_BUDGET = 30_000_000


def resolve_path(context: dict[str, Any], path: str) -> Any:
    """按点路径从嵌套上下文中取值；路径不存在时抛 KeyError，由调用方决定兜底策略。"""
    value: Any = context
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise KeyError(path)
    return value


def render_template(value: Any, context: dict[str, Any]) -> Any:
    """递归渲染模板：dict/list 逐元素处理；字符串按 ${} 占位符替换。

    整个字符串是单个占位符时返回原始类型（保留数字/布尔/对象）；
    混合文本中的占位符替换为字符串；路径解析失败时保留占位符原文（混排）
    或返回 None（独占整串），避免静默产出错误数据。
    """
    if isinstance(value, dict):
        return {key: render_template(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [render_template(item, context) for item in value]
    if not isinstance(value, str):
        return value

    stripped = value.strip()
    exact = _TEMPLATE_PATTERN.fullmatch(stripped)
    if exact:
        try:
            return resolve_path(context, exact.group(1).strip())
        except KeyError:
            return None

    def replace(match: re.Match[str]) -> str:
        """替换单个占位符：路径解析失败保留原文，None 转空串，对象转 JSON。"""
        try:
            resolved = resolve_path(context, match.group(1).strip())
        except KeyError:
            return match.group(0)
        if resolved is None:
            return ""
        if isinstance(resolved, (dict, list)):
            return json.dumps(resolved, ensure_ascii=False)
        return str(resolved)

    return _TEMPLATE_PATTERN.sub(replace, value)


def resolve_value(value: Any, context: dict[str, Any]) -> Any:
    """断言取值：裸变量路径（如 flash_result.ok）能解析时按变量取值，否则按 ${} 模板或字面量处理。"""
    if isinstance(value, str) and "${" not in value:
        candidate = value.strip()
        if _BARE_PATH_PATTERN.fullmatch(candidate):
            try:
                return resolve_path(context, candidate)
            except KeyError:
                pass
    return render_template(value, context)


#: 计算表达式里允许的函数（只开放纯数学函数，不能访问内建 eval/属性/下标）
CALC_FUNCTIONS: dict[str, Any] = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "sqrt": math.sqrt,
}
# 数组扩展函数（供逐点误差/回差等通用向量计算）：vsub(a,b) 对应元素相减；
# abs/max/min/round 在传入数组时也支持逐项 abs/round 与整组求 max/min。
CALC_FUNCTION_NAMES = frozenset({*CALC_FUNCTIONS.keys(), "vsub"})


class CalcError(ValueError):
    """计算表达式非法或无法求值：消息直接面向现场工程师。"""


#: 计算表达式允许的最大整数位宽（约 1e308，超过后 float 已无法表示）与幂指数绝对值上限
_CALC_MAX_BITS = 1024
_CALC_MAX_EXPONENT = 1000


class _CalcSample(list):
    """编译期校验用的样例值：既可当数组又可参与标量四则运算，长度/类型均不构成误判。"""

    def __init__(self) -> None:
        super().__init__([1.0])

    def _other(self, v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, list) else 1.0

    def __add__(self, other: Any) -> float: return 1.0 + self._other(other)
    def __radd__(self, other: Any) -> float: return self._other(other) + 1.0
    def __sub__(self, other: Any) -> float: return 1.0 - self._other(other)
    def __rsub__(self, other: Any) -> float: return self._other(other) - 1.0
    def __mul__(self, other: Any) -> float: return 1.0 * self._other(other)
    def __rmul__(self, other: Any) -> float: return self._other(other) * 1.0
    def __truediv__(self, other: Any) -> float: return 1.0 / (self._other(other) or 1.0)
    def __rtruediv__(self, other: Any) -> float: return self._other(other) / 1.0
    def __floordiv__(self, other: Any) -> float: return 1.0 // (self._other(other) or 1.0)
    def __rfloordiv__(self, other: Any) -> float: return self._other(other) // 1.0
    def __mod__(self, other: Any) -> float: return 1.0 % (self._other(other) or 1.0)
    def __rmod__(self, other: Any) -> float: return self._other(other) % 1.0
    def __pow__(self, other: Any) -> float: return 1.0
    def __rpow__(self, other: Any) -> float: return 1.0


def evaluate_calc(expression: str, *, allow_sample: bool = False) -> Any:
    """安全求值“计算表达式”动作里的算式：数字或一维数值数组、四则运算/幂、括号与白名单数学函数。

    标量返回有限 int/float，数组返回有限数值列表（布尔不算）。支持数组 abs/max/min/round 与 vsub(a,b)。
    每个中间结果都限制在可表示的有限范围内：幂指数过大直接拒绝（如 9**9**9 会卡死解释器），
    大整数也不会在最后转 float 时抛原生 OverflowError。
    """
    if not isinstance(expression, str) or not expression.strip():
        raise CalcError("表达式不能为空")
    if len(expression) > 500:
        raise CalcError("表达式不能超过 500 个字符")
    text = expression.strip()
    if "${" in text:
        raise CalcError("表达式里还有未替换的变量占位符（请检查变量是否已定义）")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise CalcError(f"表达式语法错误：{exc.msg}") from None

    def bounded(value: Any) -> int | float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CalcError("计算结果不是有限的数值")
        if isinstance(value, int):
            if value.bit_length() > _CALC_MAX_BITS:
                raise CalcError("计算结果超出可表示范围（绝对值不能超过约 1e308）")
            return value
        if not math.isfinite(value):
            raise CalcError("计算结果不是有限的数值")
        return value

    binary_ops = {
        ast.Add: lambda a, b: a + b,
        ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b,
        ast.FloorDiv: lambda a, b: a // b,
        ast.Mod: lambda a, b: a % b,
    }

    def visit(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise CalcError("表达式里只能出现数字常量")
            return bounded(node.value)
        if isinstance(node, ast.Name) and allow_sample and node.id.startswith("_csample"):
            return _CalcSample()
        if isinstance(node, ast.List):
            items = [visit(el) for el in node.elts]
            if allow_sample and any(isinstance(v, _CalcSample) for v in items):
                items = [1.0 if isinstance(v, _CalcSample) else v for v in items]
            if len(items) > 2000 or any(isinstance(v, list) for v in items):
                raise CalcError("数组字面量只支持一维且最多 2000 个数值元素")
            return list(items)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return bounded(value if isinstance(node.op, ast.UAdd) else -value)
        if isinstance(node, ast.BinOp) and type(node.op) in binary_ops:
            left, right = visit(node.left), visit(node.right)
            return bounded(binary_ops[type(node.op)](left, right))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            left, right = visit(node.left), visit(node.right)
            if isinstance(right, (int, float)) and abs(right) > _CALC_MAX_EXPONENT:
                raise CalcError(f"幂指数绝对值不能超过 {_CALC_MAX_EXPONENT}")
            if isinstance(left, int) and isinstance(right, int) and abs(left) > 1 and right > 1:
                # 先按 log2 估算位宽，避免先算出超大整数再被拒绝（2**1000 约 1001 位，仍属允许范围）
                if int(right * math.log2(abs(left))) + 1 > _CALC_MAX_BITS:
                    raise CalcError("计算结果超出可表示范围（绝对值不能超过约 1e308）")
            return bounded(left ** right)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in CALC_FUNCTION_NAMES:
                raise CalcError("表达式只支持函数 abs、min、max、round、sqrt、vsub")
            if node.keywords:
                raise CalcError("表达式函数不支持关键字参数")
            fname = node.func.id
            args = [visit(arg) for arg in node.args]
            if allow_sample and any(isinstance(a, _CalcSample) for a in args):
                if fname in {"abs", "round"} and args and isinstance(args[0], list):
                    return args[0]
                return 1.0
            if fname == "vsub":
                if len(args) != 2 or not isinstance(args[0], list) or not isinstance(args[1], list):
                    raise CalcError("vsub(a, b) 需要两个等长的一维数组")
                if isinstance(args[0], _CalcSample) or isinstance(args[1], _CalcSample):
                    return [1.0, 1.0]
                if len(args[0]) != len(args[1]):
                    raise CalcError("vsub(a, b) 需要两个等长的一维数组")
                return [bounded(a - b) for a, b in zip(args[0], args[1])]
            if fname == "abs" and len(args) == 1 and isinstance(args[0], list):
                return [bounded(abs(v)) for v in args[0]]
            if fname in {"max", "min"} and len(args) == 1 and isinstance(args[0], list):
                if not args[0]:
                    raise CalcError(f"{fname} 统计的数组不能为空")
                return bounded((max if fname == "max" else min)(args[0]))
            if fname == "round" and args and isinstance(args[0], list):
                if len(args) > 2 or (len(args) == 2 and isinstance(args[1], list)):
                    raise CalcError("round 数组用法只支持 round(数组, 位数)")
                digits = int(args[1]) if len(args) == 2 else 0
                return [bounded(round(v, digits)) for v in args[0]]
            if any(isinstance(a, list) for a in args):
                raise CalcError(f"函数 {fname} 的该用法不支持数组参数")
            return bounded(CALC_FUNCTIONS[fname](*args))
        raise CalcError("表达式只支持数字/数组、+ - * / // % **、括号与函数 abs/min/max/round/sqrt/vsub；变量请写成 ${变量名}")

    def bounded_result(value: Any) -> Any:
        if isinstance(value, list):
            if len(value) > 2000:
                raise CalcError("结果数组不能超过 2000 个元素")
            for item in value:
                bounded(item)
            return value
        return bounded(value)

    try:
        return bounded_result(visit(tree))
    except CalcError:
        raise
    except (ZeroDivisionError, ValueError, OverflowError, TypeError) as exc:
        raise CalcError(f"表达式计算失败：{exc}") from None


def calc_expression_error(expression: Any) -> str | None:
    """编译期校验计算表达式：把 ${变量} 占位符替换成 1 后做一次安全求值，返回错误说明或 None。"""
    if not isinstance(expression, str) or not expression.strip():
        return "不能为空（如 abs(${a} - ${b})）"
    if len(expression) > 500:
        return "不能超过 500 个字符"
    counter = 0

    def repl(_m: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return f"_csample{counter}"

    sample = _TEMPLATE_PATTERN.sub(repl, expression)
    try:
        evaluate_calc(sample, allow_sample=True)
        return None
    except CalcError as exc:
        return str(exc)


# 字符类别（\d、\w、\s 及其取反）里两两没有交集的组合：互为取反的三对，以及 \d 与 \s、\d 与 \W、\s 与 \w
_DISJOINT_CATEGORIES = {
    frozenset(pair)
    for pair in (("digit", "not_digit"), ("word", "not_word"), ("space", "not_space"), ("digit", "space"), ("digit", "not_word"), ("space", "word"))
}
# 类别之间的包含关系：\d 都在 \w 里
_CATEGORY_CONTAINS = {("word", "digit")}


def _category_name(value: Any) -> str:
    r"""\d 这类字符类别在解析树里的名字（``CATEGORY_UNI_NOT_DIGIT``）→ ``uni_not_digit``。"""
    return str(getattr(value, "name", value)).upper().removeprefix("CATEGORY_").lower()


def _category_base(name: str) -> str:
    return name.removeprefix("uni_").removeprefix("loc_")


def _in_category(name: str, char: str) -> bool:
    r"""字符是否属于某个字符类别；``loc_`` 开头的是 ASCII 模式下的 ``\d`` ``\w`` ``\s``。"""
    ascii_only = name.startswith("loc_")
    base = _category_base(name)
    negated = base.startswith("not_")
    kind = base.removeprefix("not_")
    if kind == "digit":
        matched = char in "0123456789" if ascii_only else char.isdecimal()
    elif kind == "word":
        matched = (char.isalnum() or char == "_") and (not ascii_only or char.isascii())
    elif kind == "space":
        matched = char.isspace() and (not ascii_only or char in " \t\n\r\f\v")
    elif kind == "linebreak":
        matched = char == "\n"
    else:
        matched = True  # 不认识的类别按能匹配算
    return matched != negated


# 首字符集合用原子表示：("lit", 码点)、("range", (下界, 上界))、("cat", 类别名)
def _atom_intersects(left: tuple, right: tuple) -> bool:
    kinds = {left[0], right[0]}
    if kinds == {"lit"}:
        return left[1] == right[1]
    if kinds == {"range"}:
        return left[1][0] <= right[1][1] and right[1][0] <= left[1][1]
    if kinds == {"cat"}:
        return frozenset((_category_base(left[1]), _category_base(right[1]))) not in _DISJOINT_CATEGORIES
    for one, other in ((left, right), (right, left)):
        if one[0] == "lit" and other[0] == "range" and other[1][0] <= one[1] <= other[1][1]:
            return True
        if one[0] == "lit" and other[0] == "cat" and _in_category(other[1], chr(one[1])):
            return True
        if one[0] == "range" and other[0] == "cat":
            low, high = one[1]
            if high - low > 256 or any(_in_category(other[1], chr(code)) for code in range(low, high + 1)):
                return True  # 区间很宽时不逐个试，按有交集算
    return False


def _atom_covered(atom: tuple, excluded: tuple) -> bool:
    """``atom`` 能匹配的字符是否全都落在 ``excluded``（取反的类所排除的那部分）里。"""
    for other in excluded:
        if atom[0] == "lit" and other[0] == "lit" and atom[1] == other[1]:
            return True
        if atom[0] == "lit" and other[0] == "range" and other[1][0] <= atom[1] <= other[1][1]:
            return True
        if atom[0] == "lit" and other[0] == "cat" and _in_category(other[1], chr(atom[1])):
            return True
        if atom[0] == "range" and other[0] == "range" and other[1][0] <= atom[1][0] and atom[1][1] <= other[1][1]:
            return True
        if atom[0] == "range" and other[0] == "cat" and atom[1][1] - atom[1][0] <= 256:
            if all(_in_category(other[1], chr(code)) for code in range(atom[1][0], atom[1][1] + 1)):
                return True
        if atom[0] == "cat" and other[0] == "cat":
            bases = (_category_base(atom[1]), _category_base(other[1]))
            if bases[0] == bases[1] or bases in _CATEGORY_CONTAINS:
                return True
    return False


def _has_cased(atoms: tuple) -> bool:
    """这些原子里有没有区分大小写的字符：忽略大小写的正则里，写法不同的类也可能匹配同一个字符。"""
    for atom in atoms:
        if atom[0] == "lit":
            char = chr(atom[1])
            if char != char.lower() or char != char.upper():
                return True
        elif atom[0] == "range":
            low, high = atom[1]
            if high > 0x7F or (low <= 90 and high >= 65) or (low <= 122 and high >= 97):
                return True  # 非 ASCII 的区间拿不准，按有算；ASCII 里只有 A-Z、a-z 区分大小写
        elif atom[0] == "cat":
            if _category_base(atom[1]) in {"word", "not_word", "not_digit", "not_space", "not_linebreak"}:
                return True
    return False


class _RegexTooComplex(Exception):
    """正则节点太多，回溯量估算走不完；按有风险处理。"""


class _RegexBacktrack:
    r"""估算一个正则的最坏回溯量：``K × (文本长度 + 1) ** D``。

    正则引擎从一个起始位置开始逐个片段地匹配，走不通就退回上一个片段换一种匹配长度重来，
    所以回溯量 ≈ 每个起始位置要试的组合数 × 起始位置数。
    - “匹配长度不定”的片段有 ``*``、``+``、``?``、``{m,n}``、反向引用（长度跟着它引用的分组走），还有几个分支能匹配同样字符的多选一。
      相邻的两个片段如果能匹配同样的字符（``a*a*``、``.*\d+``、``\w+\d+``），它们之间怎么划分文本都行，
      引擎会挨个试，可选取值数要相乘，这样首尾相接的片段连成一条链；首字符不重叠（``\d+\s+``）时分界由
      文本决定，不成链。中间夹着的固定字符如果也落在两边能匹配的范围里（``a*aa*b``）链条不断，
      夹着的是“可以不匹配”的片段（``\d+\s*\d+`` 里的 ``\s*``）时也不断；夹着位置断言（``\b``、``$``）时断开。
    - ``D`` 是链里匹配长度没有上限的片段个数（见 :meth:`cost`），不锚定时再加 1 个起始位置数
      （每个位置都可能白试一遍；整个正则能匹配空串的除外，那在第一个位置就成功了）；``K`` 是长度有上限的
      那部分相乘（``a?`` 算 2 种，``(a?){20}`` 算 2 的 20 次方种）。

    嵌套的可变长度重复（``(a+)+``）和“重复的内容里几个分支能匹配同样的字符”（``(?:aa|a.)*``）是指数级的，
    不在估算范围之内，由 ``regex_backtracking_risk`` 直接拦下。估算偏保守：只按首字符判断，不看引擎的实际优化。
    """

    _UNROLL = 3  # 固定次数的重复最多实际走几遍（后面几遍接着上一遍剩下的片段走，才看得出跨迭代的相邻），再多按最后一遍的增长倍数外推
    _MAX_VISITS = 20000  # 走查时访问节点、比较首字符的次数上限，超过说明正则太复杂
    _MAX_BRANCHES = 256  # 多选一最多两两比较多少个分支，再多直接按“分支能匹配同样的字符”算
    _SKELETON_DEPTH = 8  # 比较分支时最多看到第几个字符

    class Exponential(Exception):
        """指数级回溯的写法；``str()`` 是给用户看的说明。"""

    def __init__(self) -> None:
        try:
            import re._parser as sre_parse  # noqa: SLF001 - 标准库没有公开接口
        except ImportError:  # pragma: no cover
            import sre_parse  # type: ignore[no-redef]
        self.sre = sre_parse
        self.repeat_ops = (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT)
        self.records: list[dict[str, Any]] = []  # 走查时记下的片段，按出现先后
        self.choices: dict[int, int] = {}
        self.ambiguous: set[int] = set()
        self.group_first: dict[int, Any] = {}  # 各捕获分组开头能匹配的首字符，给反向引用用
        self.visits = 0
        self.depth = 0
        self.anchored = False
        self.single_start = False
        self.fold = False

    def estimate(self, pattern: str) -> tuple[float, int, bool]:
        """返回 ``(log K, D, 回溯量里有没有“正则一开头”的那部分)``；``D`` 不含起始位置数，见 ``_backtrack_estimate``。正则写错了抛 ``re.error``。"""
        tree = self.sre.parse(pattern)
        flags = getattr(getattr(tree, "state", None), "flags", 0)
        sre = self.sre
        # 开头就锚定的写法只有一个起始位置（多行模式下 ^ 在每个换行后都算开头，不算锚定）
        self.anchored = bool(tree) and tree[0][0] == sre.AT and (
            tree[0][1] == sre.AT_BEGINNING_STRING or (tree[0][1] == sre.AT_BEGINNING and not flags & re.MULTILINE)
        )
        # 整个正则可以匹配空串时，搜索在第一个位置就成功了，不会换下一个位置重试
        self.single_start = self.anchored or all(self.nullable(node) for node in tree)
        if self.nested(tree):
            raise self.Exponential("有嵌套的可变长度重复")
        self.fold = bool(flags & re.IGNORECASE) or self.ignores_case_somewhere(tree)
        self.scan(tree)
        self.walk(tree, [], True)
        log_k, degree, at_start = self.cost(self.records, 0)
        return log_k, degree, at_start and not self.single_start

    def fixed_length(self, nodes: Any) -> int | None:
        """一段正则树固定匹配几个字符；长度可变返回 None。"""
        sre = self.sre
        total = 0
        for opcode, args in nodes:
            if opcode in {sre.LITERAL, sre.NOT_LITERAL, sre.IN, sre.ANY, sre.ANY_ALL}:
                total += 1
            elif opcode == sre.SUBPATTERN:
                length = self.fixed_length(args[3])
                if length is None:
                    return None
                total += length
            elif opcode == sre.BRANCH:
                lengths = {self.fixed_length(branch) for branch in args[1]}
                if len(lengths) != 1 or None in lengths:
                    return None
                total += lengths.pop()
            elif opcode in {sre.ATOMIC_GROUP, sre.POSSESSIVE_REPEAT}:
                return None  # 保守处理：少见写法，一律按可变看待
            elif opcode in self.repeat_ops:
                low, high, sub = args
                length = self.fixed_length(sub)
                if low != high or length is None:
                    return None
                total += low * length
            elif opcode in {sre.AT, sre.ASSERT, sre.ASSERT_NOT}:
                continue  # 零宽断言不占字符
            else:
                return None  # 反向引用、条件等：拿不准就按可变看待
        return total

    def nested(self, nodes: Any) -> bool:
        """有没有“长度可变的片段再被重复”（如 ``(a+)+``）。"""
        for opcode, args in nodes:
            if opcode in self.repeat_ops:
                low, high, sub = args
                # 可选的“出现 0 或 1 次”（如 (?:\.\d+)?）至多让搜索量翻倍，不会组合爆炸；其余次数可变的重复才要查
                if low != high and high != 1 and self.fixed_length(sub) is None:
                    return True
                if self.nested(sub):
                    return True
            elif opcode == self.sre.SUBPATTERN:
                if self.nested(args[3]):
                    return True
            elif opcode == self.sre.BRANCH:
                if any(self.nested(branch) for branch in args[1]):
                    return True
            elif opcode in (self.sre.ASSERT, self.sre.ASSERT_NOT, self.sre.ATOMIC_GROUP):
                # 环视、原子组里面也要自己匹配一遍，同样会指数级回溯
                if self.nested(args[1] if opcode != self.sre.ATOMIC_GROUP else args):
                    return True
            elif opcode == self.sre.GROUPREF_EXISTS and (self.nested(args[1]) or self.nested(args[2] or [])):
                return True
        return False

    def ignores_case_somewhere(self, nodes: Any) -> bool:
        """有没有哪个分组单独开了忽略大小写（``(?i:…)``）。"""
        for opcode, args in nodes:
            if opcode == self.sre.SUBPATTERN:
                if args[1] & self.sre.SRE_FLAG_IGNORECASE or self.ignores_case_somewhere(args[3]):
                    return True
            elif opcode == self.sre.BRANCH:
                if any(self.ignores_case_somewhere(branch) for branch in args[1]):
                    return True
            elif opcode in self.repeat_ops and self.ignores_case_somewhere(args[2]):
                return True
            elif opcode in (self.sre.ASSERT, self.sre.ASSERT_NOT) and self.ignores_case_somewhere(args[1]):
                return True
            elif opcode == self.sre.ATOMIC_GROUP and self.ignores_case_somewhere(args):
                return True
        return False

    # ---- 首字符集合：(是否取反, 原子列表)；None 表示拿不准，按“什么都能匹配”算 ----

    def first_set(self, node: Any) -> tuple[bool, tuple[Any, ...]] | None:
        opcode, args = node
        sre = self.sre
        if opcode == sre.LITERAL:
            return (False, (("lit", args),))
        if opcode == sre.NOT_LITERAL:
            return (True, (("lit", args),))
        if opcode == sre.IN:
            negated = bool(args) and args[0][0] == sre.NEGATE
            atoms = tuple(
                ("lit", value) if op == sre.LITERAL else ("range", value) if op == sre.RANGE else ("cat", _category_name(value))
                for op, value in args
                if op != sre.NEGATE
            )
            return (negated, atoms)
        if opcode == sre.ANY:  # 不开 DOTALL 时“.”只是不含换行
            return (True, (("lit", 10),))
        if opcode == sre.SUBPATTERN:
            return self.first_of(args[3])
        if opcode == sre.BRANCH:
            return self.union(self.first_of(branch) for branch in args[1])
        if opcode in self.repeat_ops:
            return self.first_of(args[2])
        return None

    def union(self, sets: Any) -> tuple[bool, tuple[Any, ...]] | None:
        result: tuple[bool, tuple[Any, ...]] | None = (False, ())
        for item in sets:
            if item == (False, ()):
                continue  # 空集不影响并集（否则下面会把单个取反的类也当成“什么都能匹配”）
            if item is None or result is None or (item[0] and result != (False, ())) or (result[0] and item != (False, ())):
                result = None  # 带取反的类和别的并起来说不清，按什么都能匹配算
            else:
                result = item if result == (False, ()) else (False, result[1] + item[1])
        return result

    def first_of(self, nodes: Any) -> tuple[bool, tuple[Any, ...]] | None:
        """一段正则开头能匹配的首字符：依次看每个节点，到第一个必须匹配字符的节点为止。"""
        result: tuple[bool, tuple[Any, ...]] | None = (False, ())
        for node in nodes:
            result = self.union([result, self.first_set(node)])
            if not self.nullable(node):
                break
        return result

    def nullable(self, node: Any) -> bool:
        opcode, args = node
        sre = self.sre
        if opcode in (sre.AT, sre.ASSERT, sre.ASSERT_NOT):
            return True
        if opcode == sre.SUBPATTERN:
            return all(self.nullable(item) for item in args[3])
        if opcode == sre.BRANCH:
            return any(all(self.nullable(item) for item in branch) for branch in args[1])
        if opcode in self.repeat_ops:
            return args[0] == 0 or all(self.nullable(item) for item in args[2])
        if opcode == sre.ATOMIC_GROUP:
            return all(self.nullable(item) for item in args)
        if opcode == sre.GROUPREF:
            return True  # 分组匹配到空时，反向引用也是空
        return False

    def intersects(self, left: tuple[bool, tuple[Any, ...]] | None, right: tuple[bool, tuple[Any, ...]] | None) -> bool:
        if left is None or right is None:
            return True
        (neg_left, atoms_left), (neg_right, atoms_right) = left, right
        if self.fold and _has_cased(atoms_left) and _has_cased(atoms_right):
            return True
        if neg_left and neg_right:
            return True
        if neg_left or neg_right:
            atoms, excluded = (atoms_right, atoms_left) if neg_left else (atoms_left, atoms_right)
            return not all(_atom_covered(atom, excluded) for atom in atoms)
        return any(_atom_intersects(a, b) for a in atoms_left for b in atoms_right)

    def skeleton(self, nodes: Any) -> list[Any] | None:
        """一段正则从头起“每个字符能匹配什么”；遇到可以不匹配或长度不定的东西返回 None（后面拿不准）。"""
        steps: list[Any] = []
        sre = self.sre
        for node in nodes:
            self.visits += 1
            if self.visits > self._MAX_VISITS:
                raise _RegexTooComplex
            opcode, args = node
            if opcode in (sre.AT, sre.ASSERT, sre.ASSERT_NOT):
                continue
            if self.nullable(node):
                return None
            if opcode == sre.SUBPATTERN:
                inner = self.skeleton(args[3])
                if inner is None:
                    return None
                steps.extend(inner)
            elif opcode == sre.BRANCH:
                parts = [self.skeleton(branch) for branch in args[1]]
                if not parts or any(part is None for part in parts) or len({len(part) for part in parts}) != 1:
                    return None
                steps.extend(self.union(part[index] for part in parts) for index in range(len(parts[0])))
            elif opcode in self.repeat_ops:  # 固定次数的重复：内容按次数排开
                inner = self.skeleton(args[2])
                if inner is None or args[0] * len(inner) >= self._SKELETON_DEPTH:
                    return None
                for _ in range(args[0]):
                    steps.extend(inner)
            else:
                steps.append(self.first_set(node))
            if len(steps) >= self._SKELETON_DEPTH:
                return None
        return steps

    def branches_agree(self, left: list[Any] | None, right: list[Any] | None) -> bool:
        """两个分支从同一个位置开始，能不能都匹配上一段（长度可以不同）。"""
        if left is None or right is None:
            return True
        return all(self.intersects(a, b) for a, b in zip(left, right))

    def branch_ambiguous(self, branches: list) -> bool:
        """多选一的几个分支里，有没有两个在同一个位置都能匹配上（那样引擎会两种都试）。"""
        if len(branches) > self._MAX_BRANCHES:
            return True
        if any(all(self.nullable(item) for item in branch) for branch in branches):
            return True  # 有可以不匹配的分支：(?:a|) 就是“要不要匹配 a”的一次选择
        heads = [self.first_of(branch) for branch in branches]
        shapes = [self.skeleton(branch) for branch in branches]
        for index in range(len(branches)):
            for other in range(index):
                # 第一个字符就不一样的分支（in|is|it）在同一个位置只可能匹配上一支，不用往后比
                if self.intersects(heads[index], heads[other]) and self.branches_agree(shapes[index], shapes[other]):
                    return True
        return False

    def scan(self, nodes: Any) -> int:
        """预先走一遍：记下每个多选一是不是“几个分支能匹配同样的字符”、各分组的首字符，并算出各节点里这类多选一带来的倍数。"""
        total = 1
        sre = self.sre
        for node in nodes:
            self.visits += 1
            if self.visits > self._MAX_VISITS:
                raise _RegexTooComplex
            opcode, args = node
            if opcode == sre.BRANCH:
                own = math.prod(self.scan(branch) for branch in args[1])
                if self.branch_ambiguous(args[1]):
                    self.ambiguous.add(id(node))
                    own *= len(args[1])
            elif opcode == sre.SUBPATTERN:
                self.group_first.setdefault(args[0], self.first_of(args[3]))
                own = self.scan(args[3])
            elif opcode in self.repeat_ops:
                own = self.scan(args[2])
            elif opcode in (sre.ASSERT, sre.ASSERT_NOT):
                own = self.scan(args[1])
            elif opcode == sre.ATOMIC_GROUP:
                own = self.scan(args)
            elif opcode == sre.GROUPREF_EXISTS:
                own = self.scan(args[1]) * self.scan(args[2] or [])
            else:
                own = 1
            self.choices[id(node)] = own
            total *= own
        return total

    # ---- 按顺序走查 ----

    @staticmethod
    def merge(*groups: list) -> list:
        """把几组片段并成一组：保持先后顺序，同一个片段只留一个。"""
        seen: set[int] = set()
        merged: list = []
        for group in groups:
            for unit in group:
                if id(unit) not in seen:
                    seen.add(id(unit))
                    merged.append(unit)
        return merged

    def add_unit(self, first: Any, log_k: float, degree: int, active: list, leading: bool) -> dict[str, Any]:
        """记下一个“匹配长度不定”的片段，并和前面还挨着的片段比首字符。

        ``log_k`` 是长度有上限的那部分取值数的对数，``degree`` 是长度没有上限的维度数（``a*`` 是 1，``a?`` 是 0）。
        """
        unit = {
            "first": first,
            "log_k": log_k,
            "degree": degree,
            "at_start": leading and self.depth == 0,
            "depth": self.depth,
            "virtual": False,
            "links": [],
        }
        for other in active:
            self.visits += 1
            if self.visits > self._MAX_VISITS:
                raise _RegexTooComplex  # 挨着的片段太多时两两比较本身就是平方级的，先停下来
            if self.intersects(first, other["first"]):
                unit["links"].append(other)
                other["links"].append(unit)
        self.records.append(unit)
        return unit

    def add_virtual(self, log_k: float, degree: int, at_start: bool, links: list | None = None) -> None:
        """不对应某个片段的回溯量（次数有上限的多选一、外推出来的重复、环视内部的回溯），记成一个虚拟片段。"""
        unit = {
            "first": None,
            "log_k": log_k,
            "degree": degree,
            "at_start": at_start,
            "depth": self.depth,
            "virtual": True,
            "links": list(links or ()),
        }
        for other in unit["links"]:
            other["links"].append(unit)
        self.records.append(unit)

    def cost(self, records: list, depth: int) -> tuple[float, int, bool]:
        """第 ``depth`` 层走查结果的最坏回溯量 ``(log K, D)``，以及其中有没有“正则一开头”的那部分。

        首尾相接的片段连成一条链，链内可选取值数相乘。链与链之间隔着必须匹配上的字符：前一条链试过的大多数
        组合到这儿就失败了，能走到后一条链的只有“正好划分到边界”的那 N 的（链长-1）次方种，所以 ``D`` 取
        “前面各条的（链长-1）之和 + 当前链长”的最大值，而不是各条链相乘。
        """
        seen: set[int] = set()
        log_k, prefix, degree, at_start = 0.0, 0, 0, False
        for unit in records:
            if id(unit) in seen or unit["depth"] != depth or not (unit["links"] or unit["virtual"]):
                continue
            stack, members = [unit], []
            seen.add(id(unit))
            while stack:
                item = stack.pop()
                members.append(item)
                for neighbour in item["links"]:
                    if id(neighbour) not in seen:
                        seen.add(id(neighbour))
                        stack.append(neighbour)
            log_k += sum(item["log_k"] for item in members)
            length = sum(item["degree"] for item in members)
            degree = max(degree, prefix + length)
            prefix += max(length - 1, 0)
            at_start = at_start or any(item["at_start"] for item in members)
        return log_k, degree, at_start

    def walk(self, nodes: Any, active: list, leading: bool) -> tuple[list, bool]:
        """按顺序走一段正则，返回走完之后的 ``(active, leading)``。

        ``active`` 是到这儿为止还能和后面的片段争字符的片段；``leading`` 表示到这里为止还没有必须匹配的字符
        （也就是正则一开头的地方，不锚定时每个位置都可能是起点）。
        """
        sre = self.sre
        for node in nodes:
            self.visits += 1
            if self.visits > self._MAX_VISITS:
                raise _RegexTooComplex
            opcode, args = node
            if opcode in self.repeat_ops:
                active, leading = self.walk_repeat(node, active, leading)
            elif opcode == sre.SUBPATTERN:
                active, leading = self.walk(args[3], active, leading)
            elif opcode in (sre.BRANCH, sre.GROUPREF_EXISTS):
                branches = list(args[1]) if opcode == sre.BRANCH else [args[1]] + ([args[2]] if args[2] else [])
                saved = list(active)
                unit = None
                if opcode == sre.BRANCH and id(node) in self.ambiguous:
                    unit = self.add_unit(self.first_of([node]), math.log(len(branches)), 0, active, leading)  # 选哪一支也是一次选择
                base = saved + ([unit] if unit else [])
                ends = [self.walk(branch, list(base), leading)[0] for branch in branches]
                optional = self.nullable(node)
                active = self.merge(base if optional else ([unit] if unit else []), *ends)
                leading = leading and optional
            elif opcode in (sre.ASSERT, sre.ASSERT_NOT):
                self.sub_walk(args[1], leading)  # 环视不占字符，但里面自己也会回溯
            elif opcode == sre.ATOMIC_GROUP:
                self.sub_walk(args, leading)
                active, leading = [], leading and self.nullable(node)
            elif opcode == sre.POSSESSIVE_REPEAT:
                active, leading = [], False  # 独占的重复不回溯：后面的片段没法和它争字符
            elif opcode == sre.GROUPREF:
                # 反向引用的长度由前面的分组匹配到多少决定，按长度没有上限的片段算；它可能为空，前面的片段照样留在链上
                active = active + [self.add_unit(self.group_first.get(args), 0.0, 1, active, leading)]
            elif opcode == sre.AT:
                # ^ $ \b 这类位置断言把前面片段的结尾限制在少数几个位置上，它没法再随便让出字符：链条到此为止
                active = []
            else:  # 固定消耗字符的节点：前面和它首字符不重叠的片段到此为止，重叠的（a*aa*b 里的 a）链条不断
                first = self.first_set(node)
                self.visits += len(active)
                if self.visits > self._MAX_VISITS:
                    raise _RegexTooComplex
                active = [unit for unit in active if self.intersects(unit["first"], first)]
                leading = False
        return active, leading

    def walk_repeat(self, node: Any, active: list, leading: bool) -> tuple[list, bool]:
        sre = self.sre
        low, high, sub = node[1]
        first = self.first_of(sub)
        at_start = leading and self.depth == 0
        if low == high:
            mark = len(self.records)
            rounds = min(low, self._UNROLL)
            for _ in range(rounds):
                mark = len(self.records)
                active, leading = self.walk(sub, active, leading)
            if low > rounds:
                # 次数更多时按最后一遍的增长倍数外推：每多重复一遍，就再多一串同样的片段首尾相接
                log_growth, degree_growth = self.growth(self.records[mark:])
                tail = [unit for unit in self.records[mark:] if unit["links"]]
                if tail and (log_growth or degree_growth):
                    self.add_virtual(log_growth * (low - rounds), degree_growth * (low - rounds), at_start, tail)
            return active, leading
        choices = self.choices.get(id(node), 1)
        if choices > 1 and high != 1:
            if high == sre.MAXREPEAT:
                raise self.Exponential("重复的内容里有多个分支能匹配同样的字符")
            self.add_virtual(math.log(choices) * high, 0, at_start)  # 重复次数有上限：每一遍都多出这些组合
        if high == 1:
            # 可选的“出现 0 或 1 次”本身算 2 种取值；里面的片段和前后的片段连在一起算
            saved = list(active)
            unit = self.add_unit(first, math.log(2), 0, active, leading)
            active, leading = self.walk(sub, active + [unit], leading)
            return self.merge(saved, active), leading  # 它不匹配的时候，前面的片段直接挨着后面
        unbounded = high == sre.MAXREPEAT
        unit = self.add_unit(first, 0.0 if unbounded else math.log(high - low + 1), 1 if unbounded else 0, active, leading)
        if low == 0:
            return active + [unit], leading  # 可以不匹配：前面的片段照样可能和后面的片段争字符
        return [unit], False

    @staticmethod
    def growth(records: list) -> tuple[float, int]:
        """一串片段里进了链条的那些，可选取值数合计。"""
        log_total, degree = 0.0, 0
        for unit in records:
            if unit["links"]:
                log_total += unit["log_k"]
                degree += unit["degree"]
        return log_total, degree

    def sub_walk(self, nodes: Any, leading: bool) -> None:
        """环视、原子组这类“在里面自己回溯、不影响外面”的片段：单独走一遍，回溯量乘到总数上。"""
        outer = self.depth
        self.depth += 1
        mark = len(self.records)
        try:
            self.walk(nodes, [], True)
        finally:
            self.depth = outer
        log_k, degree, _ = self.cost(self.records[mark:], self.depth + 1)
        if log_k or degree:
            # 里面自己也有回溯量，乘到总数上；它在正则开头时同样受起始位置数影响
            self.add_virtual(log_k, degree, leading and self.depth == 0)


@lru_cache(maxsize=1024)
def _backtrack_estimate(pattern: str) -> tuple[float, int, bool] | str | None:
    """``(log K, D, 回溯量里有没有“正则一开头”的那部分)``；指数级或太复杂时返回给用户看的说明；正则写错了返回 None。

    ``D`` 不含起始位置数：``re.search`` 不锚定时每个位置都可能白试一遍，要再加 1；``re.fullmatch`` 只从开头匹配，不用加。
    """
    try:
        log_k, degree, at_start = _RegexBacktrack().estimate(pattern)
        return (log_k, degree, at_start)
    except re.error:
        return None
    except _RegexBacktrack.Exponential as exc:
        return str(exc)
    except (_RegexTooComplex, RecursionError):
        return "写法太复杂，估算不了回溯量"


def _over_budget(log_k: float, degree: int, length: int) -> bool:
    return log_k + degree * math.log(length + 1) > math.log(_REGEX_BACKTRACK_BUDGET)


def _search_degree(estimate: tuple[float, int, bool], full: bool = False) -> int:
    """搜索时的维度：正则不锚定（也没有一开头就匹配成功）时，每个位置都可能白试一遍。"""
    log_k, degree, at_start = estimate
    return degree + (1 if at_start and not full else 0)


def regex_backtracking_risk(pattern: str) -> str:
    r"""正则里有没有回溯量会失控的写法；有则返回一段说明，没有返回空串。

    Python 的 ``re`` 没有超时，匹配期间还占着 GIL：这种正则遇到不匹配的文本会把整个进程卡住——用在扫码接口上
    接口卡死，用在流程的“文本提数”“断言”“设备信号”上会把执行线程或老化通道卡到看门狗出手，所以都在写入前拦下来。
    - 指数级的写法直接拦：嵌套的可变长度重复（``(a+)+$``），以及重复的内容里几个分支能匹配同样的字符（``(?:aa|a.)*``）；
    - 其余的按 :class:`_RegexBacktrack` 估算在 ``REGEX_MAX_TEXT_CHARS`` 个字符的文本上的最坏回溯量，超过
      ``_REGEX_BACKTRACK_BUDGET`` 的拦下：相邻且能匹配同样字符的可变长度片段（``a*a*b``、``.*\d+x``、``a?a?a?…``）。
      锚定的、首字符不重叠的写法（``^\d+\s*\d+$``、``\d+\s+\d+``、``^(\w+)\d+$``）回溯量有限，不拦。
    正则本身写错了也返回空串，交给调用方的编译报错去提示。
    """
    estimate = _backtrack_estimate(pattern)
    if estimate is None:
        return ""
    if isinstance(estimate, str):
        return estimate
    if _over_budget(estimate[0], _search_degree(estimate), REGEX_MAX_TEXT_CHARS):
        return "有相邻的可变长度重复能匹配同样的字符"
    return ""


def regex_safe_length(pattern: str, *, full: bool = False) -> int:
    r"""这个正则直接拿去匹配时，文本多长以内回溯量不会超预算；``full`` 为真按整串匹配（只有一个起始位置）算。

    ``regex_backtracking_risk`` 为空串的正则返回 ``REGEX_MAX_TEXT_CHARS``；回溯量偏大但不是指数级的写法
    （升级前存进流程、没经过那项检查的）返回一个更小的长度，文本再长就不该拿它去匹配；指数级的写法返回 0。
    正则写错了也返回 ``REGEX_MAX_TEXT_CHARS``，让真正的编译报错去提示。
    """
    estimate = _backtrack_estimate(pattern)
    if estimate is None:
        return REGEX_MAX_TEXT_CHARS
    if isinstance(estimate, str):
        return 0
    log_k, degree = estimate[0], _search_degree(estimate, full)
    budget = math.log(_REGEX_BACKTRACK_BUDGET)
    if log_k > budget:
        return 0
    if degree == 0:
        return REGEX_MAX_TEXT_CHARS
    return max(0, min(REGEX_MAX_TEXT_CHARS, int(math.exp((budget - log_k) / degree)) - 1))


def regex_within_limit(pattern: str, text: str, *, full: bool = False) -> re.Match[str] | None:
    r"""保存时检查过的正则实际拿去匹配（``full`` 为真时要求整串匹配）。

    保存时的检查管不到升级前存下来的正则，所以匹配前再看一眼这个正则的安全长度（见 ``regex_safe_length``）：
    指数级的写法不匹配，回溯量偏大的写法只在安全长度以内匹配，超了抛 ``ValueError``（带原因），由调用方转成各自的失败。
    ``regex_backtracking_risk`` 为空串的正则原样匹配，不限制文本长度。
    """
    risk = regex_backtracking_risk(pattern)
    if risk:
        limit = regex_safe_length(pattern, full=full)
        if limit <= 0:
            raise ValueError(f"正则{risk}（例如 (a+)+），匹配期间会让整个服务卡住，请改成更简单的写法")
        if len(text) > limit:
            raise ValueError(
                f"文本有 {len(text)} 个字符，超过这个正则的安全长度 {limit} 个"
                f"（正则{risk}，例如 a*a*b、.*\\d+x，文本一长就会长时间卡住）；请简化正则，或先把文本截短再匹配"
            )
    return re.fullmatch(pattern, text) if full else re.search(pattern, text)
