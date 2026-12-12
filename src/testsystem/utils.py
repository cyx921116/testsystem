"""通用工具函数：时间戳、ID 生成、JSON 序列化，以及流程变量模板解析。

模板语法约定（测试流程的动作参数、MES 报文映射等大量使用）：
- ``${变量}`` / ``${a.b.0}``：从上下文按点路径取值，路径段支持字典键和列表下标；
- 整个字符串恰好是一个占位符时保留原始类型（数字/布尔/对象），否则替换为字符串拼接；
- 裸路径（不含 ${} 的 ``flash_result.ok`` 形式）仅在断言取值时启用，见 ``resolve_value``。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote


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


def regex_backtracking_risk(pattern: str) -> str:
    """正则里有没有“长度可变的片段再被重复”的写法（如 ``(a+)+$``）；有则返回一段说明，没有返回空串。

    这种正则遇到不匹配的长串会指数级回溯，而 Python 的 ``re`` 没有超时：用在扫码接口上会把接口卡死，
    用在流程的“文本提数”动作上会把执行线程或老化通道卡到看门狗出手，所以都在写入前拦下来。
    判断办法：解析正则树，任何一个“次数可变”的重复（“出现 0 或 1 次”除外——它至多让搜索量翻倍），
    它重复的内容长度必须固定（``^(SN-)+\\d+$`` 安全：重复的是固定的三个字符；``^(\\w+)\\d+$`` 也安全：
    重复没有嵌套；``(-?\\d+(?:\\.\\d+)?)`` 同样安全：可选的那一组外面没有再套重复）。
    正则本身写错了也返回空串，交给调用方的编译报错去提示。
    """
    try:
        import re._parser as sre_parse  # noqa: SLF001 - 标准库没有公开接口，3.11+ 都在
    except ImportError:  # pragma: no cover
        import sre_parse  # type: ignore[no-redef]

    def fixed_length(nodes: Any) -> int | None:
        """一段正则树固定匹配几个字符；长度可变返回 None。"""
        total = 0
        for opcode, args in nodes:
            if opcode in {sre_parse.LITERAL, sre_parse.NOT_LITERAL, sre_parse.IN, sre_parse.ANY, sre_parse.ANY_ALL}:
                total += 1
            elif opcode == sre_parse.SUBPATTERN:
                length = fixed_length(args[3])
                if length is None:
                    return None
                total += length
            elif opcode == sre_parse.BRANCH:
                lengths = {fixed_length(branch) for branch in args[1]}
                if len(lengths) != 1 or None in lengths:
                    return None
                total += lengths.pop()
            elif opcode in {sre_parse.ATOMIC_GROUP, sre_parse.POSSESSIVE_REPEAT}:
                return None  # 保守处理：少见写法，一律按可变看待
            elif opcode in {sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT}:
                low, high, sub = args
                length = fixed_length(sub)
                if low != high or length is None:
                    return None
                total += low * length
            elif opcode in {sre_parse.AT, sre_parse.ASSERT, sre_parse.ASSERT_NOT}:
                continue  # 零宽断言不占字符
            else:
                return None  # 反向引用、条件等：拿不准就按可变看待
        return total

    def risky(nodes: Any) -> bool:
        for opcode, args in nodes:
            if opcode in {sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT}:
                low, high, sub = args
                # 可选的“出现 0 或 1 次”（如 (?:\.\d+)?）至多让搜索量翻倍，不会组合爆炸；其余次数可变的重复才要查
                if low != high and high != 1 and fixed_length(sub) is None:
                    return True
                if risky(sub):
                    return True
            elif opcode == sre_parse.SUBPATTERN and risky(args[3]):
                return True
            elif opcode == sre_parse.BRANCH and any(risky(branch) for branch in args[1]):
                return True
        return False

    try:
        tree = sre_parse.parse(pattern)
    except re.error:
        return ""
    return "有嵌套的可变长度重复" if risky(tree) else ""
