"""测试执行器：在后台线程中运行测试流程，落库逐项结果并生成唯一报告。

结构：
- ``TestExecutor`` 为每次运行起独立工作线程（不同工位的运行并行执行，
  同一工位的串行与硬件互斥由数据库唯一索引、app 层复检和通讯资源登记保证；
  运行内部的并行需求由控制流 parallel 节点解决）；
- v1 步骤式流程由 ``_execute_run`` 顺序执行，v2 控制流流程转交 ControlFlowRunner；
- 动作执行（``_execute_actions``）与断言（``_assert``）为两种流程共用；
- 运行结束统一走 ``_finalize``：汇总测试项/控制流/烧录记录生成唯一正式报告，
  并按工位策略决定是否自动上传 MES。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import secrets
import threading
from pathlib import Path
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from .blufi import (
    CONNECT_UNREACHABLE_RETRIES,
    CONNECT_UNREACHABLE_RETRY_DELAY_S,
    PROVISION_MAX_ATTEMPTS,
    SESSION_RETRY_DELAY_S,
    STA_CONN_SUCCESS,
    STA_CONN_TEXTS,
    BluFiError,
    provision_wifi,
)
from .carvera import CMD_HOLD
from .compiler import resolve_finish_actions
from .data_codec import CODEC_OVERRIDE_KEYS, DataCodecError, build_frame, parse_frame
from .database import DEFAULT_FLASHER_CONFIG, Database
from .item_charts import ITEM_CHART_PRINT_LABEL, resolve_item_charts
from .partial_retest import (
    build_chain_info,
    context_snapshot,
    inject_inherited_context,
    merge_chain_into_run_items,
    scope_filter_for_run,
    scope_from_run,
)
from .flasher import (
    FlashError,
    build_flash_record,
    create_flasher,
    insert_flash_record,
    resolve_flasher_profile,
    with_serial_port,
)
from .protocols import BaseProtocol, CarveraProtocol, CommandInterrupted, ProtocolError, create_protocol, discover_carvera_devices
from .report_export import save_report_local
from .signals import SignalError, read_signals
from .utils import (
    REGEX_MAX_TEXT_CHARS,
    CalcError,
    evaluate_calc,
    json_dumps,
    log_exception,
    new_id,
    regex_within_limit,
    render_template,
    resolve_path,
    resolve_value,
    utc_now,
)


class StepFailure(RuntimeError):
    """测试项失败：携带实际值/期望值/断言明细，供报告展示失败原因。"""

    def __init__(
        self,
        message: str,
        *,
        actual: Any = None,
        expected: Any = None,
        assertions: list[dict[str, Any]] | None = None,
    ):
        """记录失败消息及实际值/期望值/断言明细。"""
        super().__init__(message)
        self.actual = actual
        self.expected = expected
        self.assertions = assertions or []


class DebugAborted(RuntimeError):
    """单步调试中被手动中止：按执行异常收尾（调试运行不生成报告）。"""


class RunCancelled(RuntimeError):
    """执行被外部取消（老化通道收到停止命令）：不算测试失败，由调用方收尾。"""


class RunAborted(RuntimeError):
    """操作员在人工确认/输入弹窗点了“终止测试”：整个运行按失败收尾。

    failure_message / item_id 仅在失败询问弹窗（retry_ask / continue_ask）点终止时携带，
    供运行收尾保留该测试项原本的失败原因，不被通用“操作员终止测试”覆盖。
    """

    def __init__(self, message: str = "操作员终止了测试", *, failure_message: str = "", item_id: str = "") -> None:
        super().__init__(message)
        self.failure_message = failure_message
        self.item_id = item_id


class OperatorRetry(RuntimeError):
    """操作员在人工确认/输入弹窗点了“重新测试此测试项”：当前尝试按失败收场，
    测试项从第一个动作重新执行（不受自动重试次数预算限制，由人判断何时成功）。"""


class _Interaction:
    """一次人工交互（人工确认/人工输入）的待处理状态。

    request 为给前端弹窗展示的完整描述（含提示文字、单位、范围、超时）；
    命令由 API 线程写入后 event 唤醒执行线程，交接与 debug_command 同一套规则：
    受理与取命令共用同一把锁，命令没被取走前不接受下一条；
    closed 表示执行线程已取走命令（或已超时/取消退出），此后到达的响应一律按“已处理”拒绝。
    """

    def __init__(self, request: dict[str, Any]):
        """保存弹窗描述；命令待 API 线程受理后写入。"""
        self.request = request
        self.event = threading.Event()
        self.command: tuple[str, Any] | None = None
        self.closed = False


class _DebugSession:
    """一次调试运行的执行范围与暂停状态。

    执行范围 start_mode：
    - breakpoint（默认）：从流程开头执行，命中断点/起步暂停，由“单步 / 继续”控制；
    - only：只执行 target 这一个测试项，前后测试项都跳过；
    - from：跳过 target 之前的测试项，从 target 开始往后正常执行。

    mode 为断点模式的动态状态（初始 step 起步即暂停，命令可切到 continue）；
    step_unit 是「单步」的粒度：item 按测试项（执行完整个测试项才停，默认）、action 按动作
    （每个动作执行前都停）——「单步（动作）」命令切到 action，「单步」切回 item；
    pausable 表示这次调试有没有暂停点：断点模式恒有；only/from 直接执行模式默认没有
    （执行完自动结束），以按动作粒度启动时才有（逐动作暂停）。
    暂停时保存变量快照供前端展示，命令由 API 线程写入后 event 唤醒执行线程。
    变量快照在每个测试项执行后也会刷新（断言失败时才能看到执行后的值）；
    prints 累计“打印变量”动作的输出，随调试状态返回给弹窗。

    v2 控制流的并行分支会在线程里各自走到检查点：pause_gate 串行化暂停，
    同一时刻只让一个测试项停在暂停点上（否则多条分支同时等待同一个命令事件会互相卡死）。
    only/from 默认不暂停，但并行分支仍可能并发查 skip_ids，所以 skip 判定要加锁。
    """

    def __init__(
        self,
        breakpoints: list[str],
        start_mode: str = "breakpoint",
        target: str | None = None,
        step_unit: str = "item",
        action_breakpoints: list[str] | None = None,
    ):
        """保存断点集合、执行范围与单步粒度；断点模式下初始为单步（起步即暂停）。"""
        self.breakpoints = set(breakpoints)
        self.start_mode = start_mode
        self.target = target
        self.mode = "step"
        self.step_unit = step_unit
        # 动作断点（“节点ID#动作序号”，序号从 0 起）：「继续」运行到这些动作前暂停
        self.action_breakpoints = set(action_breakpoints or [])
        self.pausable = start_mode == "breakpoint" or step_unit == "action"
        self.event = threading.Event()
        self.command: str | None = None
        self.paused_at: str | None = None
        # 暂停在测试项的哪个动作前：None 表示停在测试项边界（也就是第 1 个动作之前）
        self.paused_action: int | None = None
        # 最近进入的测试项及其动作列表（取自运行用的脚本快照）：调试面板按它列出动作、标出光标
        self.actions_at: str | None = None
        self.actions: list[dict[str, Any]] = []
        # 暂停所在的那次尝试里，已执行动作的结果摘要（动作序号 → 文本）
        self.action_results: dict[str, str] = {}
        self.variables: dict[str, Any] = {}
        self.prints: list[dict[str, Any]] = []
        # 并行分支会同时更新变量快照/打印输出，接口线程也在读：这些字段用独立锁保护
        self.state_lock = threading.Lock()
        # 目标测试项是否已经执行到：only 记录目标已执行，from 用来判断目标是否真的走到
        self.target_done = False
        # from 模式要跳过的测试节点 ID（目标之前的节点，按流程执行顺序静态算出）
        self.skip_ids: set[str] = set()
        self.target_lock = threading.Lock()
        # 调试被中止后置位：排在 pause_gate 后面的分支检查点看到它就直接退出，不再停住等命令
        self.aborted = False
        self.pause_gate = threading.Lock()

    def should_skip(self, node_id: str) -> bool:
        """from 模式下该测试节点是否在目标之前（跳过）；到达目标时清空跳过集合。

        并行分支可能同时调用（子流程被多个分支调用时同一节点会重复执行），用 target_lock 串行化：
        目标第一次执行后，后续重复执行（循环下一轮 / 子流程再次调用）不再跳过它前面的节点。
        """
        if self.start_mode != "from":
            return False
        with self.target_lock:
            if node_id == self.target:
                self.target_done = True
                self.skip_ids = set()
                return False
            return node_id in self.skip_ids

    def enter_item(self, step_id: str, actions: list[dict[str, Any]]) -> None:
        """记录执行线程刚进入的测试项动作列表；暂停中不改（面板显示的必须是停着的那一项）。"""
        with self.state_lock:
            if self.paused_at is None:
                self.actions_at = step_id
                self.actions = list(actions)

    def pause(
        self,
        step: dict[str, Any],
        action_index: int | None,
        snapshot: dict[str, Any],
        results: dict[str, str] | None,
    ) -> None:
        """标记暂停位置：测试项边界（action_index 为 None）或某个动作之前，并保存变量快照。"""
        with self.state_lock:
            self.paused_at = step["id"]
            self.paused_action = action_index
            self.actions_at = step["id"]
            self.actions = list(step["actions"])
            self.variables = snapshot
            # 已执行动作的结果只属于当前这次尝试：停在动作前带上本次尝试的，停在测试项边界则清空
            self.action_results = dict(results) if action_index is not None and results is not None else {}


def _action_key(step_id: str, index: int) -> str:
    """动作断点的键：测试节点 ID + 动作序号（与前端断点列表、开始调试接口同一写法）。"""
    return f"{step_id}#{index}"


#: 调试面板里单个动作结果摘要的长度上限：够看出设备回了什么，又不把整段应答塞进轮询载荷
DEBUG_RESULT_MAX_CHARS = 160


def _action_result(action: dict[str, Any], context: dict[str, Any]) -> str:
    """调试面板用：一个刚执行完的动作的结果摘要（文本）。

    有产出变量的动作（结果保存为 / 设置 / 计算 / 提数 / 人工输入）取变量的值；设备收发与操作
    取最近一次设备结果 last_response（烧录 / 蓝牙配网取结果里给人看的说明）；
    没有数据的动作（下发 / 等待 / 断言 / 人工确认）说明做了什么。走到这里说明动作没有抛错。
    """
    kind = action.get("type")
    if kind == "sleep":
        return f"已等待 {action.get('duration_ms', action.get('ms', 0))} ms"
    if kind == "send":
        return "已下发"
    if kind == "assert":
        return "通过"
    if kind in ("confirm", "camera_view"):
        return "已确认"
    if kind == "print":
        return _resolve_print(action, context)
    name = str(action.get("save_as") or action.get("variable") or "")
    value = context.get(name) if name else None
    if value is None:
        value = context.get("last_response")
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        value = value["message"]
    text = _text(value)
    if len(text) > DEBUG_RESULT_MAX_CHARS:
        text = f"{text[:DEBUG_RESULT_MAX_CHARS]}…"
    return text or "完成"


def _safe_snapshot(context: dict[str, Any]) -> dict[str, Any]:
    """变量快照：逐项转 JSON 安全值（不可序列化的转字符串），供调试面板展示。"""
    snapshot: dict[str, Any] = {}
    for key, value in context.items():
        try:
            snapshot[key] = json.loads(json.dumps(value, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            snapshot[key] = str(value)
    return snapshot


def _record_debug_state(
    session: _DebugSession | None,
    context: dict[str, Any],
    step_name: str,
    item_prints: list[dict[str, Any]],
) -> None:
    """测试项执行后刷新调试会话的变量快照与打印输出（并行分支线程安全）。

    快照在锁外生成；写回与接口线程读取共用 session.state_lock，避免并行分支互相覆盖
    或读到正在扩容的 prints 列表。
    """
    if session is None:
        return
    snapshot = _safe_snapshot(context)
    entries = [{**entry, "step": step_name} for entry in item_prints]
    with session.state_lock:
        session.variables = snapshot
        session.prints.extend(entries)


def _text(value: Any) -> str:
    """把任意值转为可入库的展示文本（对象转 JSON，None 转空串）。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _append_inspection_print(output: list[dict[str, Any]], result: dict[str, Any], attempt: int) -> None:
    insp = result.get("inspection")
    if not isinstance(insp, dict) or not insp.get("summary"):
        return
    entry: dict[str, Any] = {
        "label": "算法判定依据",
        "value": f"{insp['summary']}（仅供参考）",
        "attempt": attempt,
    }
    if result.get("path") and result.get("filename"):
        entry["snapshot"] = {
            "path": result["path"], "filename": result["filename"], "bytes": result.get("bytes", 0),
        }
    output.append(entry)


def _sleep(
    seconds: float,
    cancel: Callable[[], bool] | None = None,
    abort: Callable[[], None] | None = None,
) -> None:
    """可中断的延时：分段睡，每段之间检查取消（老化通道停止时不必等 sleep 睡完）。

    abort（可选）为调试中止检查：命中时自己抛 DebugAborted（单步调试「中止」
    要立即打断长 sleep，而不是等睡完到测试项边界才停）。
    """
    deadline = time.monotonic() + seconds
    while True:
        if abort is not None:
            abort()
        if cancel is not None and cancel():
            raise RunCancelled("执行已被停止")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


def _debug_abort_guard(session: _DebugSession) -> Callable[[], None]:
    """调试中止检查回调：命中 session.aborted 就抛 DebugAborted。

    传给 _execute_actions / _sleep，让「中止」在动作边界与 sleep 分段之间生效，
    而不是非要等当前测试项整个跑完（2 分钟的观测项里点中止要立刻停）。
    """

    def check() -> None:
        if session.aborted:
            raise DebugAborted("调试已手动中止")

    return check


#: 单条打印文本的保存上限：超长响应只保留开头，避免整段数据写进数据库和调试面板
PRINT_MAX_CHARS = 4000
#: 调试结束后仍保留最终调试状态（变量快照、打印输出）的运行个数，超出淘汰最早的
DEBUG_HISTORY_LIMIT = 32
# 人工交互超时文案的动词：按动作类型给“人工确认/人工输入/人工画面查看超时”
_KIND_VERBS = {"confirm": "确认", "input": "输入", "camera_view": "画面查看", "manual_jog": "手动点动"}
# 设备摄像头实时流的固定端口与 WebSocket 路径：A1S 主板（ESP32 模块）固件写死的常量
CAMERA_PORT = 82
# ${...} 占位符：与 utils.render_template 的模板语法一致
_PLACEHOLDER = re.compile(r"\$\{([^{}]+)\}")


def _display(value: Any) -> str:
    """打印值的展示文本：对象/数组转 JSON，布尔与空值按 JSON 写法（true/false/null），其余按文本。"""
    if value is None or isinstance(value, (dict, list, bool)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _resolve_print(action: dict[str, Any], context: dict[str, Any]) -> str:
    """打印动作的取值文本。

    与断言取值同一套规则：${变量} / 裸变量路径按变量取值（对象整体打印为 JSON），混排文本逐个替换。
    ${} 里写了不存在的变量时明确标注“未定义的变量”——打印的目的就是确认变量到底有没有值，
    留白或原样显示占位符都会让人误以为变量存在。
    """
    value = action.get("value")
    missing: list[str] = []
    if isinstance(value, str):
        if "${" in value:
            for match in _PLACEHOLDER.finditer(value):
                try:
                    resolve_path(context, match.group(1).strip())
                except KeyError:
                    missing.append(match.group(1).strip())
            value = render_template(value, context)
        else:
            # 裸变量路径（如 last_response.state）能取到就按变量取值，否则按普通文本打印
            value = resolve_value(value, context)
    text = _display(value)
    if missing:
        text = f"{text}（未定义的变量：{'、'.join(dict.fromkeys(missing))}）"
    if len(text) > PRINT_MAX_CHARS:
        text = f"{text[:PRINT_MAX_CHARS]}…（共 {len(text)} 字符，已截断）"
    return text


#: “文本提数”失败时随失败信息带回的原文上限：够看出设备回了什么，又不把整段应答写进数据库
EXTRACT_TEXT_MAX_CHARS = 200
#: 看起来是整数的文本（``"12"``、``"-3"``）
_INTEGER_TEXT = re.compile(r"^[+-]?\d+$")
#: 看起来是小数的文本（``"3.85"``、``".5"``、``"4."``、``"1e-3"``）；不认 nan / inf
_FLOAT_TEXT = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _has_path(context: dict[str, Any], path: str) -> bool:
    """变量路径能否取到值。"""
    try:
        resolve_path(context, path)
    except KeyError:
        return False
    return True


def _text_number(text: str) -> int | float | None:
    """像数字的文本转成 int / float（``"3.85"`` → 3.85，``"12"`` → 12），其余返回 None。"""
    if _INTEGER_TEXT.fullmatch(text):
        return int(text)
    if _FLOAT_TEXT.fullmatch(text):
        return float(text)
    return None


def _extract_value(action: dict[str, Any], context: dict[str, Any], assertions: list[dict[str, Any]]) -> Any:
    """“文本提数”动作：在 source 文本里按正则取一个捕获组，转成数值或文本后返回（由调用方存进变量）。

    典型用法：设备回的是 ``V3.85`` 这样的带前缀文本，数值断言比较不了，先在这里取出 3.85 再断言、画曲线。
    - source 的取值规则与“打印变量”相同（${} 模板 / 裸变量路径 / 混排文本），对象整体转成 JSON 文本再查找；
      但 ${} 里出现不存在的变量直接判失败——拿一段“未定义”的占位文本去匹配，结果没有意义；
    - 没填 group：正则里有捕获组就取第 1 个，没有就取整个匹配；
    - value_type：auto（缺省）能转成数字的存数值、其余保持文本；number 必须是数值；text 一律保持文本；
    - 没匹配到：填了 default 就存 default，否则按测试项失败处理（设备应答里找不到要的数值）。
    """
    def fail(message: str, text: str, expected: Any = None) -> StepFailure:
        shown = text if len(text) <= EXTRACT_TEXT_MAX_CHARS else f"{text[:EXTRACT_TEXT_MAX_CHARS]}…（共 {len(text)} 字符）"
        return StepFailure(f"文本提数失败：{message}", actual=shown, expected=expected, assertions=assertions)

    source = action.get("source")
    if isinstance(source, str) and "${" in source:
        missing = list(dict.fromkeys(
            name.strip() for name in _PLACEHOLDER.findall(source) if not _has_path(context, name.strip())
        ))
        if missing:
            raise fail(f"未定义的变量：{'、'.join(missing)}", source)
        text = _display(render_template(source, context))
    else:
        text = _display(resolve_value(source, context))

    pattern = str(action["pattern"])
    try:
        match = regex_within_limit(pattern, text)
    except re.error as exc:  # 正则在保存流程时校验过；走到这里说明流程数据被绕过校验改过
        raise fail(f"正则无效：{exc}", text, pattern) from exc
    except ValueError as exc:  # 升级前存下的正则回溯量会失控：不去匹配，当场失败
        raise fail(str(exc), text, pattern) from exc
    if match is None:
        if "default" in action:
            return render_template(action["default"], context)
        raise fail("文本里没有与正则匹配的内容", text, pattern)

    group: int | str = 1 if match.re.groups else 0
    requested = action.get("group")
    if requested not in (None, ""):
        name = str(requested).strip()
        group = int(name) if name.isdigit() else name
    try:
        picked = match.group(group)
    except (IndexError, re.error) as exc:
        raise fail(f"正则里没有捕获组 {group!r}", text, pattern) from exc
    if picked is None:
        raise fail(f"捕获组 {group!r} 没有参与匹配（命中的分支里没有这一组）", text, pattern)

    value_type = str(action.get("value_type") or "auto")
    number = _text_number(picked.strip())
    if value_type == "number" and number is None:
        raise fail(f"提取到的 {picked!r} 不是数值", text, pattern)
    if value_type == "text" or number is None:
        return picked
    return number


#: calc 表达式里变量值的合法数字文本（允许正负号、小数与科学计数法，不允许嵌入运算符）
_CALC_NUMBER_TEXT = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _calc_value(action: dict[str, Any], context: dict[str, Any], assertions: list[dict[str, Any]]) -> Any:
    """“计算表达式”动作：渲染 ${变量} 占位符后安全求值，返回数值结果（由调用方存进变量）。

    变量值必须是数值（或纯数字文本）：字符串里的 "9**9**9"、"(1)-1" 之类若原样拼进算式会被当成
    运算符执行，这里先逐项校验数值再渲染，既给出明确报错也堵住表达式注入。
    """
    expression = action.get("expression")
    if not isinstance(expression, str) or not expression.strip():
        raise StepFailure("计算表达式失败：表达式不能为空", assertions=assertions)
    text = expression
    if "${" in expression:
        names = list(dict.fromkeys(name.strip() for name in _PLACEHOLDER.findall(expression)))
        missing = [name for name in names if not _has_path(context, name)]
        if missing:
            raise StepFailure(f"计算表达式失败：未定义的变量 {'、'.join(missing)}", assertions=assertions)
        replacements: dict[str, str] = {}
        for name in names:
            try:
                value = resolve_path(context, name)
            except KeyError:
                raise StepFailure(f"计算表达式失败：未定义的变量 {name}", assertions=assertions) from None
            if isinstance(value, list):
                if len(value) > 2000 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in value):
                    raise StepFailure(f"计算表达式失败：变量 {name} 的数组元素必须全部为有限数值", assertions=assertions)
                replacements[name] = "[" + ", ".join(repr(float(v)) for v in value) + "]"
                continue
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                if not isinstance(value, str) or not _CALC_NUMBER_TEXT.fullmatch(value.strip()):
                    raise StepFailure(
                        f"计算表达式失败：变量 {name} 的值不是数值（{value!r}）", assertions=assertions,
                    )
                number_text = value.strip()
                try:
                    number: int | float = (
                        float(number_text) if any(ch in number_text for ch in ".eE") else int(number_text)
                    )
                except (ValueError, OverflowError):
                    raise StepFailure(
                        f"计算表达式失败：变量 {name} 的值不是数值（{value!r}）", assertions=assertions,
                    ) from None
                if isinstance(number, float) and not math.isfinite(number):
                    raise StepFailure(
                        f"计算表达式失败：变量 {name} 的值不是有限数值（{value!r}）", assertions=assertions,
                    )
            else:
                number = value
                if isinstance(number, float) and not math.isfinite(number):
                    raise StepFailure(
                        f"计算表达式失败：变量 {name} 的值不是有限数值（{value!r}）", assertions=assertions,
                    )
            # 用解析后的规范数字文本替换占位符：避免 "007" 这种前导零文本直接进算式
            # （Python 会把前导零数字字面量当语法错误），也彻底杜绝把运算符混进表达式。
            replacements[name] = repr(number) if isinstance(number, float) else str(number)
        text = _PLACEHOLDER.sub(lambda match: replacements[match.group(1).strip()], expression)
    try:
        return evaluate_calc(text)
    except CalcError as exc:
        raise StepFailure(f"计算表达式失败：{exc}", assertions=assertions) from None


# ---------------- 无线探针地址分配（probe_alloc 动作） ----------------

#: 探针地址是 16 位（A1S 固件 M470 按 uxth 截断）；65535(0xFFFF) 是接收端配对广播短地址，不作普通探针地址
_PROBE_ADDR_MAX = 65534
#: 低/高字节禁含：0x0A/0x0D 会截断主板对 A 行的按行解析；0x23('#') 是接收端 S 地址帧结束符，
#: 地址字节为 0x23 会让接收端提前收尾并丢弃整条改址命令（见 docs/PROBE_CC2530_PROTOCOL.md §5.1 ISR 0x0946）
_PROBE_ADDR_UNSAFE_BYTES = {0x0A, 0x0D, 0x23}
#: 地址派生模式：取 SN 中 R 后 7 位（前 2 位批次号 + 后 5 位产品序列号）：
#: 批次取非零数字（01/10 均取 1），序列号去掉一个 0 得 4 位，按顺序拼成 5 位地址（如 0100017 → 10017）
_PROBE_ALLOC_MODE = "batch_serial_drop_zero"
#: 兼容旧流程显式写的 mode 值：运行时统一按新规则执行
_PROBE_ALLOC_COMPAT_MODES = {_PROBE_ALLOC_MODE, "last6_drop_zero"}

#: 分配台账写锁：多工位并行时排队进库，配合事务里的 BEGIN IMMEDIATE 保证「读占用 → 选地址 → 写台账」原子
_probe_alloc_lock = threading.Lock()


def _addr_bytes_safe(value: int) -> bool:
    return 1 <= value <= _PROBE_ADDR_MAX and (
        (value & 0xFF) not in _PROBE_ADDR_UNSAFE_BYTES and ((value >> 8) & 0xFF) not in _PROBE_ADDR_UNSAFE_BYTES
    )


def _probe_seven_digits(sn: str) -> str:
    """提取 SN 中 R 后的 7 位数字（批次 2 位 + 序列 5 位）；无 R 标记时退回 SN 末尾 7 位纯数字。"""
    text = str(sn or "").strip().upper()
    matches = re.findall(r"R(\d{7})(?!\d)", text)
    if matches:
        return matches[-1]
    tail = text[-7:]
    return tail if len(tail) == 7 and tail.isdigit() else ""


def _dedup_ordered(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _batch_nonzero_parts(batch: str) -> list[str]:
    """批次 2 位取 1 位非零数字：有 0 则去掉 0（01/10 → 1）；无 0 时按原顺序给两个非零位。"""
    if "0" in batch:
        parts = [batch[:i] + batch[i + 1:] for i, ch in enumerate(batch) if ch == "0"]
    else:
        parts = [batch[0], batch[1]] if len(batch) == 2 else []
    return _dedup_ordered([p for p in parts if len(p) == 1 and p.isdigit() and p != "0"])


def _fallback_probe_addr_candidates(sn: str) -> list[int]:
    """主规则与 7 位补充候选均不可用时，按 SN 哈希确定性生成一批安全候选兜底。"""
    candidates: list[int] = []
    seen: set[int] = set()
    for i in range(128):
        digest = hashlib.sha256(f"{sn.strip()}#{i}".encode("utf-8")).digest()
        value = 10000 + int.from_bytes(digest[:2], "big") % 54000
        if _addr_bytes_safe(value) and value not in seen:
            seen.add(value)
            candidates.append(value)
    return candidates


def _derive_probe_addr_candidates(sn: str, mode: str = _PROBE_ALLOC_MODE) -> list[int]:
    """按「R 后 7 位：批次非零位 + 序列号去一个 0」推导严格 5 位候选地址（安全字节过滤、去重）。

    例：SN=A1SA012601R0100017 → 7 位 0100017（批次 01、序列 00017）→ 批次取 1 + 序列去一个 0 得 0017
    → 拼接 10017；批次为 10 时同样取其中的 1。结果过滤 0x0A/0x0D/0x23 字节与 0/0xFFFF。
    """
    if mode not in _PROBE_ALLOC_COMPAT_MODES:
        raise ValueError(f"不支持的探针地址派生模式：{mode}")
    seven = _probe_seven_digits(sn)
    if not seven:
        return []
    batch, serial = seven[:2], seven[2:]
    batch_parts = _batch_nonzero_parts(batch)
    serial_parts = _dedup_ordered([serial[:i] + serial[i + 1:] for i, ch in enumerate(serial) if ch == "0"])
    candidates: list[int] = []
    seen: set[int] = set()
    for b_part in batch_parts:
        for s_part in serial_parts:
            merged = b_part + s_part
            if len(merged) != 5 or not merged.isdigit():
                continue
            value = int(merged)
            if value >= 10000 and _addr_bytes_safe(value) and value not in seen:
                seen.add(value)
                candidates.append(value)
    return candidates


def _supplementary_probe_addr_candidates(sn: str, exclude: set[int]) -> list[int]:
    """同一串 7 位数字里按原顺序另取其它 5 位组合（首选拼接被占用或含禁用字节时补充，仍须 5 位安全地址）。"""
    seven = _probe_seven_digits(sn)
    if not seven:
        return []
    batch_parts = _batch_nonzero_parts(seven[:2])
    from itertools import combinations

    ranked: list[tuple[bool, tuple[int, ...], int]] = []
    seen: set[int] = set(exclude)
    for idxs in combinations(range(7), 5):
        text = "".join(seven[i] for i in idxs)
        if text[0] == "0":
            continue
        value = int(text)
        if value in seen or not _addr_bytes_safe(value):
            continue
        seen.add(value)
        ranked.append((text[0] not in batch_parts, idxs, value))
    ranked.sort()
    return [value for _, _, value in ranked]


def _probe_alloc_value(database: Database, action: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """「探针地址分配」动作：从 SN 的 R 后 7 位推导 5 位地址，台账内绝不与其它 SN 重复。

    优先在同 SN 已登记且仍符合候选池、未被其它 SN 占用的地址上复用；新 SN 先从未占用的主规则候选里挑，
    主规则候选全被占（或含 0x23 等禁用字节）才依次用 7 位取 5 位的补充组合、SN 哈希候选与 10000~65534 全段
    空闲扫描兜底——任何情况下都不把已分配给其它 SN 的地址再分出去（不共用）。SN 为空返回空串由流程提示。
    """
    sn = str(render_template(action.get("source", "${sn}"), context) or "").strip()
    mode = str(action.get("mode") or _PROBE_ALLOC_MODE)
    primary = _derive_probe_addr_candidates(sn, mode) if sn else []
    supplementary = _supplementary_probe_addr_candidates(sn, set(primary)) if sn else []
    hash_fallback = [v for v in (_fallback_probe_addr_candidates(sn) if sn else []) if v not in set(primary) and v not in set(supplementary)]
    candidates: list[int] = []
    for group in (primary, supplementary, hash_fallback):
        for value in group:
            if value not in candidates:
                candidates.append(value)
    seven = _probe_seven_digits(sn)
    sn_tail = seven or (sn[-7:] if sn else "")
    chosen: int | None = None
    reused = False
    pool_kind = ""
    if candidates:
        with _probe_alloc_lock, database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = [
                (str(row["sn"]), int(row["address"]))
                for row in connection.execute("SELECT sn, address FROM probe_addresses").fetchall()
            ]
            own = next((address for other_sn, address in rows if other_sn == sn), None)
            taken = {address for other_sn, address in rows if other_sn != sn}
            if own is not None and own in candidates and own not in taken and _addr_bytes_safe(own):
                chosen, reused = own, True
            else:
                for kind, group in (("primary", primary), ("supplementary", supplementary), ("hash", hash_fallback)):
                    free = [value for value in group if value not in taken]
                    if free:
                        chosen = secrets.choice(free)
                        pool_kind = kind
                        break
                if chosen is None:
                    # 极端兜底：全 10000~65534 段扫描任何尚未被其它 SN 占用的安全地址，绝不共用
                    for value in range(10000, _PROBE_ADDR_MAX + 1):
                        if _addr_bytes_safe(value) and value not in taken:
                            chosen = value
                            pool_kind = "range_scan"
                            break
            if chosen is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO probe_addresses "
                    "(sn, address, sn_tail, candidates_json, shared_with, station, run_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sn, chosen, sn_tail, json.dumps(candidates), None,
                     str(context.get("station", "")), str(context.get("run_id", "")), utc_now()),
                )
    if chosen is None:
        reason = "SN 为空（请先扫码 SN 再启动测试）" if not sn else "可用安全地址已全部占用（未分配重复地址，请清理台账后重试）"
        return {
            "value": "", "sn_tail": sn_tail, "candidates": candidates, "chosen": None,
            "reused": False, "shared_with": None,
            "summary": f"探针地址未自动分配：{reason}",
        }
    if reused:
        detail = f"复用该 SN 已登记的未占用地址 {chosen}"
        source_label = "复用台账地址"
    elif pool_kind == "primary":
        detail = f"从主规则未占用候选中选中地址 {chosen}（不重复）"
        source_label = "批次非零位+序列去零候选"
    elif pool_kind == "supplementary":
        detail = f"主规则候选被占用或含禁用字节，改从同 7 位其它 5 位组合中选未占用地址 {chosen}"
        source_label = "7 位按序取 5 位补充候选"
    else:
        detail = f"规则候选均不可用/已占用，改用兜底未占用安全地址 {chosen}"
        source_label = "哈希/全段兜底安全候选"
    tail_desc = f"R 后 7 位 {sn_tail}（批次 {sn_tail[:2]} + 序列 {sn_tail[2:]}）" if seven else f"SN 末 7 位 {sn_tail or '空'}"
    return {
        "value": str(chosen), "sn_tail": sn_tail, "sn_7digits": seven, "candidates": candidates,
        "chosen": chosen, "reused": reused, "shared_with": None,
        "summary": f"{source_label}（{tail_desc}）→ {detail}；主规则候选 {primary or '无'}",
    }


def _codec_overrides(action: dict[str, Any], direction: str, **leading: Any) -> dict[str, Any]:
    """收集动作 codec 里属于某个方向（send_ / receive_）的覆盖项，并在最前面放上固定键（如下发格式）。

    codec 用的是和通讯配置页相同的键名，所以直接并入协议层 options 就能覆盖通讯项里的配置。
    """
    options: dict[str, Any] = dict(leading)
    codec = action.get("codec")
    if isinstance(codec, dict):
        options.update(
            {key: value for key, value in codec.items() if key in CODEC_OVERRIDE_KEYS and key.startswith(f"{direction}_")}
        )
    return options


def _can_ids(action: dict[str, Any]) -> dict[str, str]:
    """动作里单独填写的 CAN ID（仅 CAN 通讯项使用）；留空则不带，协议层回退到通讯配置。"""
    return {
        key: str(action[key]).strip()
        for key in ("can_id", "response_id")
        if str(action.get(key) or "").strip()
    }


def _send_plan(action: dict[str, Any], context: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
    """按动作的“下发格式”算出要发的数据、编码参数和协议层覆盖项，返回 (data, encoding, options)。

    - config（默认，老流程没有该字段时等同此项）：数据原样，encoding 取动作的 encoding，编解码沿用通讯项配置；
    - decimal：数据原样，按十进制格式 + 动作里设置的数值类型 / 字节序 / 缩放编码；
    - frame：数据换成按字段表拼好的字节（协议层遇到 bytes 原样发出）；
    - text / json：按该格式编码。
    """
    mode = str(action.get("send_mode") or "config")
    data = render_template(action.get("data"), context)
    if mode == "decimal":
        # encoding 置空：旧版 encoding 字段优先级高于配置，带着它会盖掉这里的十进制设置
        return data, None, _codec_overrides(action, "send", send_format="decimal")
    if mode == "frame":
        try:
            data = build_frame(action.get("frame") or {}, context)
        except DataCodecError as exc:
            raise StepFailure(f"组帧失败：{exc}") from exc
        return data, None, {}
    if mode in {"text", "json"}:
        return data, mode, {}
    return data, action.get("encoding"), {}


def _receive_options(action: dict[str, Any]) -> dict[str, Any]:
    """按动作的“响应解析”生成协议层覆盖项；config（默认）返回空，沿用通讯项配置。"""
    mode = str(action.get("receive_mode") or "config")
    if mode == "decimal":
        return _codec_overrides(action, "receive", receive_format="decimal")
    if mode in {"text", "json", "hex"}:
        return {"receive_format": mode}
    if mode == "fields":
        # 先取原始字节，收到后再按字段表拆分（见 _finish_receive）
        return {"receive_format": "raw"}
    return {}


def _finish_receive(action: dict[str, Any], value: Any) -> Any:
    """响应后处理：“按字段拆分”把原始字节解成 {字段名: 数值, …, raw_hex}，其余格式原样返回。

    拆分失败（帧头 / 校验不符、字段越界）抛 StepFailure，并把收到的原始数据（HEX）作为实际值
    带进报告，便于对照是哪一字节不对。
    """
    if str(action.get("receive_mode") or "config") != "fields":
        return value
    raw_hex = ""
    try:
        if not isinstance(value, (bytes, bytearray)):
            raise DataCodecError("通讯项没有返回原始字节，无法按字段拆分")
        raw_hex = bytes(value).hex(" ").upper()
        return parse_frame(bytes(value), action.get("parse") or {})
    except DataCodecError as exc:
        raise StepFailure(f"响应拆分失败：{exc}", actual=raw_hex or None) from exc


def _elapsed_ms(started_at: str) -> int:
    """从 ISO 时间戳到当前的毫秒数（报告总耗时）。"""
    started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    return max(0, round((datetime.now(UTC) - started).total_seconds() * 1000))


#: 数值相等判定的容差：设备应答与文本提数转出来的浮点数带二进制尾数误差
#: （0.1 + 0.2 ≠ 0.3、文本 "12.300000001"），严格 == 会把正常读数误判成不等
_FLOAT_EQUALITY_RTOL = 1e-9
_FLOAT_EQUALITY_ATOL = 1e-12

#: 正则断言最多检查多少个字符（就是回溯检查假定的文本长度）：回溯量按最坏情况估算过的写法，在这个长度内
#: 最坏也只卡不到 1 秒；再长就不比，按断言失败处理。回溯量偏大的写法另有更小的安全长度，见 ``regex_safe_length``
REGEX_ASSERT_MAX_CHARS = REGEX_MAX_TEXT_CHARS


def _regex_search(pattern: str, text: str) -> re.Match[str] | None:
    """断言用的正则搜索：实际值太长的不比；其余的按这个正则自己的安全长度匹配（见 ``regex_within_limit``）。

    保存流程时已经拦过一次（``compiler``）；匹配前再看一眼，是为了升级前存下来、没经过那项检查的流程——
    ``(a+)+$`` 这种写法一执行起来，匹配期间 GIL 被占着，连健康检查都不响应，只能强杀进程。
    指数级的写法一律不匹配；回溯量偏大但不是指数级的（``.*\\d+x`` 这类）在它的安全长度以内照常匹配，
    升级前的流程在短文本上不受影响。
    """
    if len(text) > REGEX_ASSERT_MAX_CHARS:
        raise ValueError(
            f"实际值有 {len(text)} 个字符，超过正则断言的上限 {REGEX_ASSERT_MAX_CHARS} 个；"
            "请先用「文本提数」取出要检查的片段再断言"
        )
    return regex_within_limit(pattern, text)


def _numbers_equal(left: Any, right: Any) -> bool:
    """两个数值按近似相等比较（相对 + 绝对容差）；任一侧不是数值时按原样比较。"""
    if (
        isinstance(left, (int, float)) and not isinstance(left, bool)
        and isinstance(right, (int, float)) and not isinstance(right, bool)
    ):
        return math.isclose(left, right, rel_tol=_FLOAT_EQUALITY_RTOL, abs_tol=_FLOAT_EQUALITY_ATOL)
    return left == right


def _assert(actual: Any, operator: str, expected: Any) -> bool:
    """断言判定：相等/包含/正则/数值比较/区间/为真/非空。

    equals / not_equals 在**两侧都是数值**时按近似相等（带容差）比较——文本提数、设备应答
    转出来的浮点数带尾数误差，严格 == 会把 0.1+0.2 与 0.3 判成不等；文本与数值仍然严格区分
    （设备回文本数值要先做“文本提数”，或改用数值比较操作符）。数值类比较会把两侧转为 float，
    转换失败抛 ValueError，由调用方包装为“断言数据无法比较”的测试项失败。
    """
    if operator in {"equals", "not_equals"}:
        equal = _numbers_equal(actual, expected)
        return equal if operator == "equals" else not equal
    if operator == "contains":
        return actual is not None and expected in actual
    if operator == "not_contains":
        return actual is None or expected not in actual
    if operator == "regex":
        if actual is None:
            return False
        return _regex_search(str(expected), str(actual)) is not None
    if operator in {"gt", "gte", "lt", "lte", "between"}:
        number = float(actual)
        if operator == "between":
            return float(expected[0]) <= number <= float(expected[1])
        target = float(expected)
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
    raise ValueError(f"未知断言操作符：{operator}")


class TestExecutor:
    """后台执行器：接收运行 ID，为每次运行起独立线程并负责收尾（报告 + 自动上传）。

    不同工位的运行并行执行；同一工位同时只有一条 RUNNING（数据库唯一索引 + app 层复检），
    串口等硬件互斥由通讯资源登记（comm_resources）保证。
    """

    #: 人工弹窗期间设备诊断状态（status + diagnose）的刷新间隔与单次查询超时
    DIAG_POLL_INTERVAL_S = 1.0
    DIAG_POLL_TIMEOUT_MS = 600

    def __init__(self, database: Database):
        """绑定数据库，初始化调试会话表与运行线程登记表。"""
        self.db = database
        # 每次运行一个独立线程：不同工位的运行并行执行；同一工位同时只能有一条 RUNNING
        # （数据库唯一索引 + app 层事务内复检保证），串口等硬件互斥由通讯资源登记保证，
        # 所以线程数天然有界（≤ 工位数 × 1），不需要线程池排队
        self._run_threads: dict[str, threading.Thread] = {}
        self._threads_lock = threading.Lock()
        self._shutting_down = False
        # MES 自动上传用独立线程池：上传慢（超时最长 120 秒）时不能占住执行线程，
        # 否则下一台产品已创建运行却一直 PENDING，产线节拍被 MES 网络质量拖慢
        self.upload_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mes-upload")
        # 本地报告归档也用独立线程池：保存目录在网络盘上时写盘可能慢，同样不能占住执行线程；
        # 单 worker 串行写，避免两台机器同秒测完抢同一个文件名
        self.archive_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="report-archive")
        # 进行中的调试会话（run_id → 会话）；v1 步骤式与 v2 控制流都支持
        self.debug_sessions: dict[str, _DebugSession] = {}
        # 已结束的调试运行的最终状态（run_id → 状态字典），调试结束后弹窗仍可查看变量与打印输出
        self.debug_history: dict[str, dict[str, Any]] = {}
        # 待处理的人工交互（interaction_id → 会话）：confirm/input 动作运行到这里时登记，
        # 员工在页面上确认/输入后由 API 线程受理唤醒
        self.interactions: dict[str, _Interaction] = {}
        self._jog_handlers: dict[str, Callable[[str, dict[str, Any]], Any]] = {}
        # 手动点动会话运行态（interaction_id → {lock, last}）：对齐 manual_session 的指令互斥与缓存快照轮询
        self._jog_states: dict[str, dict[str, Any]] = {}
        # 已被操作员终止的运行（run_id 集合）：终止后这次运行里新登记的弹窗直接按终止退出，运行收尾时清除
        self.aborted_runs: set[str] = set()
        # 每次运行创建过的协议连接（含并行分支连接）：点停止/中止/弹窗终止时跨线程立即打断在途通讯
        self._run_protocols: dict[str, set[BaseProtocol]] = {}
        self._run_protocols_lock = threading.Lock()
        self._interaction_lock = threading.Lock()
        # 一次运行彻底结束时调用（app.py 用它释放本次运行占用的串口/设备）
        self.on_finished: Callable[[str], None] | None = None
        self._debug_lock = threading.Lock()

    def submit(self, run_id: str) -> None:
        """把运行提交到独立后台线程（立即返回，前端轮询运行状态）。

        服务 shutdown 中不再受理新运行（与原线程池 shutdown 的语义一致）。
        """
        with self._threads_lock:
            if self._shutting_down:
                raise RuntimeError("服务正在停止，不再受理新的测试运行")
            thread = threading.Thread(
                target=self._run_with_cleanup, args=(run_id,), name=f"production-test-{run_id}", daemon=False
            )
            self._run_threads[run_id] = thread
            # shutdown 不能 join 尚未启动的线程。创建失败也不能留下一个永远不会清理的登记。
            try:
                thread.start()
            except Exception:
                self._run_threads.pop(run_id, None)
                raise

    def discard_unstarted(self, run_id: str) -> None:
        """执行线程未能启动，没有 worker 的 finally 可做收尾。"""
        with self._debug_lock:
            self.debug_sessions.pop(run_id, None)
        with self._interaction_lock:
            self.aborted_runs.discard(run_id)

    def _run_with_cleanup(self, run_id: str) -> None:
        """线程入口：执行完（无论成败）把自己从登记表摘除。"""
        try:
            self._run_safely(run_id)
        finally:
            with self._threads_lock:
                self._run_threads.pop(run_id, None)
            # 兜底清掉终止标记：停止请求可能恰好落在收尾清标记之后、线程退出之前，
            # 留在集合里对已结束的运行没有任何意义（运行 ID 不复用，但也别让它常驻）
            with self._interaction_lock:
                self.aborted_runs.discard(run_id)

    def start_debug(
        self,
        run_id: str,
        breakpoints: list[str],
        start_mode: str = "breakpoint",
        target: str | None = None,
        step_unit: str = "item",
        action_breakpoints: list[str] | None = None,
    ) -> None:
        """为运行注册调试会话（须在 submit 前调用，保证执行线程起步即见会话）。

        start_mode/target 指定直接执行范围：only 只执行 target，from 从 target 往后执行；
        默认 breakpoint 保持原有的断点单步行为。
        step_unit 指定「单步」的初始粒度（item 按测试项 / action 按动作）；
        action_breakpoints 为动作断点（“节点ID#动作序号”）。
        """
        with self._debug_lock:
            self.debug_sessions[run_id] = _DebugSession(
                breakpoints, start_mode, target, step_unit, action_breakpoints,
            )

    def debug_command(self, run_id: str, command: str) -> bool:
        """下发调试命令（continue/step/stop）；仅在暂停中或直接执行模式的中止请求受理。

        受理与执行线程取命令共用 _debug_lock：交接进行中（执行线程已经醒来、还没解除暂停）不受理，
        这时受理的命令会被随后的清事件弄丢。上一条命令还没被执行线程取走时同样不受理：
        会话里只放得下一条命令，这时受理等于让后到的把先到的覆盖掉，接口说“已受理”的那条不会被执行。

        运行中（不在暂停点）的 stop 随时受理：直接置 aborted，并立即打断本次运行占用的协议在途通讯、
        实时下发设备 abort 停机，执行线程收到后立即抛 DebugAborted，先跑收尾清理动作再退出。
        已在停止中（用户反复点中止）时幂等受理返回 True；前端据此显示“正在停止并收尾”。
        暂停中的 stop 走检查点路径（上面 paused 分支），同样会中止。
        """
        direct_stop = False
        with self._debug_lock:
            session = self.debug_sessions.get(run_id)
            if session is None:
                return False
            if session.paused_at is not None:
                if session.command is not None:
                    return False
                session.command = command
                session.event.set()
                return True
            if command == "stop":
                if session.aborted:
                    return True  # 已在停止中：幂等受理
                session.aborted = True
                direct_stop = True
        if direct_stop:
            self._abort_interactions(run_id)
            self._interrupt_run_protocols(run_id, send_abort=True)
            return True
        return False

    def debug_state(self, run_id: str, include_actions: bool = False) -> dict[str, Any] | None:
        """调试状态（暂停位置/模式/断点/最近一次变量快照/打印输出）；非调试运行返回 None。

        运行进行中取活动会话；运行结束后取保留的最终状态（finished=True），
        所以断言失败导致调试结束时，弹窗里仍能看到最后一个测试项执行后的变量。
        include_actions 时带上最近进入的测试项的动作列表（流程定义内容，只给有流程编排权限的
        调用方看）与已执行动作的结果摘要，调试面板据此逐动作显示。
        """
        with self._debug_lock:
            session = self.debug_sessions.get(run_id)
            if session is None:
                return self.debug_history.get(run_id)
            with session.state_lock:
                variables = dict(session.variables)
                prints = [dict(entry) for entry in session.prints]
                actions = [dict(action) for action in session.actions] if include_actions else []
                action_results = dict(session.action_results)
                actions_at, paused_action = session.actions_at, session.paused_action
            return {
                "paused": session.paused_at is not None,
                "paused_at": session.paused_at,
                "paused_action": paused_action,
                "mode": session.mode,
                "step_unit": session.step_unit,
                "start_mode": session.start_mode,
                "target": session.target,
                "target_done": session.target_done,
                "pausable": session.pausable,
                "breakpoints": sorted(session.breakpoints),
                "action_breakpoints": sorted(session.action_breakpoints),
                # 暂停时为该测试项执行前的变量；测试项执行后立即刷新为执行后的值
                "variables": variables,
                "prints": prints,
                # 最近进入的测试项及其动作列表（include_actions 为假时 actions 为空）
                "actions_at": actions_at,
                "actions": actions,
                # 暂停所在尝试里已执行动作的结果摘要（动作序号 → 文本）
                "action_results": action_results,
                # 已受理中止但执行线程还在打断设备通讯/执行收尾清理：前端据此显示“正在打断并收尾”
                "aborting": session.aborted,
                "finished": False,
            }

    def _remember_debug(self, run_id: str, session: _DebugSession) -> None:
        """缓存已结束的调试会话最终状态（最多 DEBUG_HISTORY_LIMIT 个运行，超出淘汰最早的）。"""
        with session.state_lock:
            variables = dict(session.variables)
            prints = [dict(entry) for entry in session.prints]
        state = {
            "paused": False,
            "paused_at": None,
            "paused_action": None,
            "mode": session.mode,
            "step_unit": session.step_unit,
            "start_mode": session.start_mode,
            "target": session.target,
            "target_done": session.target_done,
            "pausable": session.pausable,
            "breakpoints": sorted(session.breakpoints),
            "action_breakpoints": sorted(session.action_breakpoints),
            "variables": variables,
            "prints": prints,
            "actions_at": None,
            "actions": [],
            "action_results": {},
            "finished": True,
        }
        with self._debug_lock:
            self.debug_history[run_id] = state
            while len(self.debug_history) > DEBUG_HISTORY_LIMIT:
                del self.debug_history[next(iter(self.debug_history))]

    def _debug_checkpoint(
        self,
        session: _DebugSession,
        run_id: str,
        step: dict[str, Any],
        context: dict[str, Any],
        action_index: int | None = None,
        results: dict[str, str] | None = None,
    ) -> tuple[bool, int]:
        """调试检查点：测试项边界或某个动作执行前，命中断点或单步模式时暂停，等待调试命令。

        action_index 为 None 是测试项边界（整个测试项开始前，断点按测试节点 ID 命中，单步模式恒停）；
        为动作序号是该动作开始前（只由 _execute_actions 调用：单步粒度为「动作」时每个动作都停，
        否则只在命中动作断点时停）。results 为这次尝试里已执行动作的结果摘要，随暂停带给面板。
        返回（是否真的暂停过, 暂停等待的毫秒数）——等待时间由调用方从测试项超时预算里扣除。

        v1 在主线程顺序执行；v2 的并行分支会在各自线程里调用这里，所以暂停阶段用
        session.pause_gate 串行化：同一时刻只有一个测试项等在暂停点上。后来的分支在门内
        重新判断模式/断点——上一条命令是“继续”时直接放行，不会被已经过去的暂停点二次卡住。
        """
        action_key = "" if action_index is None else _action_key(step["id"], action_index)

        def should_pause() -> bool:
            if action_index is None:
                return session.mode == "step" or step["id"] in session.breakpoints
            if action_key in session.action_breakpoints:
                return True
            return session.mode == "step" and session.step_unit == "action"

        if not should_pause():
            return False, 0
        with session.pause_gate:
            # 等门期间上一条命令可能已经把模式切到继续、或断点已不再命中：重新判断
            if not should_pause():
                return False, 0
            if action_index is None:
                self.db.execute("UPDATE test_runs SET current_item = ? WHERE id = ?", (step["id"], run_id))
            snapshot = _safe_snapshot(context)
            # 中止检查与“标记暂停”必须在同一把锁里（与 debug_command 共用）：运行中点「中止」走的是
            # 直接置 aborted 的路径，不置唤醒事件。要是在检查完 aborted 之后、标记暂停之前到达，
            # 这里睡了过去、那边却以为还没暂停——运行就停在暂停点上再也等不到命令，工位一直被占着。
            with self._debug_lock:
                if session.aborted:
                    raise DebugAborted("调试已手动中止")
                session.pause(step, action_index, snapshot, results)
            pause_started = time.monotonic()
            session.event.wait()
            waited_ms = int((time.monotonic() - pause_started) * 1000)
            # 取命令、清事件、解除暂停三步在锁内一次做完（与 debug_command 同一把锁）。
            # 接口线程是看到“暂停中”才受理命令并置起事件的：这三步要是不加锁，一条命令可能在执行线程
            # 读完旧命令之后、清事件之前被受理，它置起的事件随即被清掉——接口返回“已受理”，命令却永远不被执行，
            # 运行就停在下一个测试项再也不动。暂停位置两个字段一并清（同时持有状态锁，与 debug_state
            # 读时的加锁顺序一致），轮询不会读到“已不暂停、却还停在某个动作前”的半截状态。
            with self._debug_lock, session.state_lock:
                session.paused_at = None
                session.paused_action = None
                command, session.command = session.command, None
                session.event.clear()
            if command == "stop":
                session.aborted = True
                # v2 并行分支可能正停在人工确认/输入弹窗上：调试中止时一并终止，
                # 否则执行线程收尾要等它，运行会一直挂到交互超时。
                self._abort_interactions(run_id)
                raise DebugAborted("调试已手动中止")
            session.mode = "step" if command in ("step", "step_action") else "continue"
            if command in ("step", "step_action"):
                # 「单步」按测试项停、「单步（动作）」按动作停：后点的那个决定接下来的粒度
                session.step_unit = "action" if command == "step_action" else "item"
            return True, waited_ms

    def _run_abort_guard(self, run_id: str, session: _DebugSession | None = None) -> Callable[[], None]:
        """组合中止检查：调试中止抛 DebugAborted，操作员终止（弹窗）抛 RunAborted。

        传给 _execute_actions / _sleep / _ask_retry：单步调试「中止」与弹窗「终止测试」
        都在动作边界和 sleep 分段之间立即生效；并行分支里一处终止/中止也会立刻打断
        兄弟分支，不必等它们走到下一个弹窗或测试项边界。
        """
        def check() -> None:
            if session is not None and session.aborted:
                raise DebugAborted("调试已手动中止")
            with self._interaction_lock:
                aborted = run_id in self.aborted_runs
            if aborted:
                raise RunAborted("操作员终止了测试")

        return check

    # ---- 人工交互（confirm/input 动作）：运行暂停，等员工在页面上确认或输入 ----

    def interaction_states(self, run_id: str) -> list[dict[str, Any]]:
        """某次运行当前待处理的人工交互列表（进运行详情载荷，前端轮询后弹窗）。

        已被执行线程取走命令的（员工刚点了确认 / 输入）不再列出：摘除登记与取命令之间
        只差几条指令，但轮询恰好落在这条缝里的话，刚处理过的弹窗会在下一帧里再闪一次。
        """
        with self._interaction_lock:
            return [
                dict(interaction.request)
                for interaction in self.interactions.values()
                if not interaction.closed and interaction.request["run_id"] == run_id
            ]

    def manual_jog(self, run_id: str, interaction_id: str, command: str, params: dict[str, Any]) -> Any:
        """通用手动点动弹窗（manual_jog 交互）期间的指令下发：走本次运行已建立的连接。

        只允许当前处于打开状态的 manual_jog 弹窗调用；执行与关闭统一校验交互状态，弹窗关闭后句柄注销不可再用。
        """
        with self._interaction_lock:
            interaction = self.interactions.get(interaction_id)
            if (
                interaction is None or interaction.closed or interaction.command is not None
                or interaction.request.get("run_id") != run_id
                or interaction.request.get("kind") != "manual_jog"
            ):
                raise ProtocolError("手动点动弹窗不存在或已关闭")
            handler = self._jog_handlers.get(interaction_id)
            if run_id in self.aborted_runs:
                raise ProtocolError("本次测试正在终止，禁止继续手动点动")
            jstate = self._jog_states.setdefault(interaction_id, {"lock": threading.Lock(), "last": None})
            jstate.setdefault("cache_lock", threading.Lock())
        if handler is None:
            raise ProtocolError("手动点动通道未就绪")
        jlock: threading.Lock = jstate["lock"]
        cache_lock: threading.Lock = jstate["cache_lock"]
        try:
            if command == "status":
                # 对齐 manual_session 的 canPoll：指令执行中状态轮询不并发下发到硬件，直接秒回最近缓存快照（不排队等 jlock）
                if not jlock.acquire(blocking=False):
                    with cache_lock:
                        cached = dict(jstate["last"]) if isinstance(jstate.get("last"), dict) else None
                    return {**cached, "busy_cached": True} if cached is not None else {"state": "", "busy_cached": True}
                try:
                    result = handler(command, params)
                finally:
                    jlock.release()
            elif command == "hold":
                # hold 不排 jlock（move_machine 最长持锁 60s、home 120s）：优先经 send_realtime 直发实时 !（不抢 _io_lock），
                # 无 send_realtime 时也不持 jlock 调 handler 的 hold 分支，确保运动中暂停立即下发。
                getter = getattr(handler, "_jog_protocol_getter", None)
                protocol = getter() if callable(getter) else getattr(handler, "protocol", None)
                send_realtime = getattr(protocol, "send_realtime", None) if protocol is not None else None
                if callable(send_realtime):
                    send_realtime(CMD_HOLD)
                    with cache_lock:
                        prev = dict(jstate["last"]) if isinstance(jstate.get("last"), dict) else {}
                    result = {**prev, "state": "Hold"}
                elif jlock.acquire(blocking=False):
                    try:
                        result = handler(command, params)
                    finally:
                        jlock.release()
                else:
                    result = handler(command, params)
            else:
                # 控制指令（点动/回零/清零等）串行排队执行，同一弹窗绝不重叠下发
                with jlock:
                    result = handler(command, params)
            if isinstance(result, dict):
                merged = dict(result)
                with cache_lock:
                    prev = dict(jstate["last"]) if isinstance(jstate.get("last"), dict) else None
                if merged.get("grating_x") is None and prev is not None and prev.get("grating_x") is not None:
                    # 本次光栅预览读数偶发失败时保留上一次有效读数显示，避免界面跳成空白误判断联
                    merged["grating_x"] = prev["grating_x"]
                with cache_lock:
                    jstate["last"] = dict(merged)
                return merged
            return result
        except ProtocolError:
            raise
        except CommandInterrupted as exc:
            raise ProtocolError(f"手动点动已被打断：{exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 设备错误文案透传给弹窗操作员
            raise ProtocolError(f"手动点动执行失败：{exc}") from exc

    def _run_manual_jog_command(
        self,
        protocol: BaseProtocol,
        command: str,
        params: dict[str, Any],
        allowed_axes: list[str],
        grating_protocol: BaseProtocol | None = None,
        grating_axis: str = "X",
    ) -> dict[str, Any]:
        gax = str(grating_axis or "X").strip().upper() or "X"
        if gax not in ("X", "Y", "Z", "U", "W"):
            raise ProtocolError(f"光栅通道 grating_axis 必须是 X/Y/Z/U/W 之一，当前为 {grating_axis!r}")

        def read_grating() -> float:
            # 弹窗实时预览只要 CRC 校验通过的一帧（不重复 3 次串口稳定采样），避免每次轮询占光栅串口几百毫秒
            value = grating_protocol.execute(f"读取{gax}轴坐标", {
                "数值格式": "decimal", "稳定次数": 1, "超时毫秒": 800, "重试次数": 0,
            })
            return float(value)

        def status(*, include_grating: bool = True, machine_timeout_ms: int = 3000) -> dict[str, Any]:
            result = protocol.execute("status", {"timeout_ms": machine_timeout_ms})
            snap: dict[str, Any] = dict(result) if isinstance(result, dict) else {"state": str(result)}
            if include_grating and grating_protocol is not None:
                try:
                    val = read_grating()
                    # grating_x 保留为兼容旧前端键，值即当前配置通道读数；新前端读 grating_value
                    snap["grating_x"] = val
                    snap["grating_value"] = val
                    snap["grating_axis"] = gax
                    snap["grating_error"] = ""
                except Exception as exc:  # noqa: BLE001 - 光栅偶发失败只记提示，外层保留上次有效读数显示
                    snap["grating_error"] = str(exc)
            return snap

        if command == "status":
            return status()
        if command == "grating_clear":
            if grating_protocol is None:
                raise ProtocolError("本手动点动窗口未配置光栅尺通讯项（grating_comm），不能执行光栅清零")
            before = status(include_grating=False)
            if str(before.get("state", "")).strip().upper() != "IDLE":
                raise ProtocolError(f"设备当前状态为 {before.get('state')}，非 Idle：运动中禁止清零光栅尺")
            try:
                grating_protocol.execute(f"清零{gax}轴", {
                    "回读校验": True, "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3,
                })
            except Exception as exc:  # noqa: BLE001 - 清零回读失败原因透传给操作员
                raise ProtocolError(f"光栅 {gax} 通道清零或回读校验失败：{exc}") from exc
            snap = status()
            snap["grating_cleared"] = True
            return snap
        if command == "unlock":
            protocol.execute("unlock", {"timeout_ms": 10000})
            return status()
        if command == "home":
            protocol.execute("home", {"timeout_ms": 120000})
            protocol.execute("wait_motion", {"timeout_ms": 120000, "settle_ms": 400, "poll_ms": 100})
            return status()
        if command == "reset_mcu":
            # 重启 MCU：reset 返回固件回执后等待约 4.5s 完成重启，再轮询到 Idle 后回最新状态（重启后未回零由员工决定是否点【回零】）
            protocol.execute("reset", {"timeout_ms": 15000})
            _sleep(4.5)
            protocol.execute("wait_for", {
                "source": "status", "path": "state", "operator": "equals", "expected": "Idle",
                "timeout_ms": 30000, "poll_ms": 200,
            })
            snap = status()
            snap["mcu_reset"] = True
            return snap
        if command == "resume":
            protocol.execute("resume_hold", {"timeout_ms": 10000})
            return status()
        if command == "hold":
            protocol.execute("hold", {"timeout_ms": 10000})
            return status()
        if command == "move":
            axis = str(params.get("axis") or "").strip().upper()
            if axis not in allowed_axes or axis not in ("X", "Y", "Z", "A"):
                raise ProtocolError(f"轴 {axis!r} 不在本弹窗允许点动的轴范围 {allowed_axes} 内")
            try:
                distance = float(params.get("distance"))
                feed = float(params.get("feed") or 600)
            except (TypeError, ValueError):
                raise ProtocolError("点动距离与进给必须是数值") from None
            if not math.isfinite(distance) or distance == 0 or abs(distance) > 50:
                raise ProtocolError("单次点动距离绝对值必须在 (0, 50] mm 之间")
            if not math.isfinite(feed) or feed <= 0 or feed > 6000:
                raise ProtocolError("点动进给必须在 1~6000 mm/min 之间")
            before = status(include_grating=False)
            if str(before.get("state", "")).strip().upper() != "IDLE":
                raise ProtocolError(f"设备当前状态为 {before.get('state')}，非 Idle：请先点【解锁】或【恢复】，或先【暂停】处理")
            mpos = before.get("mpos")
            index = {"X": 0, "Y": 1, "Z": 2, "A": 3}[axis]
            if not isinstance(mpos, list) or len(mpos) <= index:
                raise ProtocolError("机器状态缺少机械坐标 MPos，无法点动")
            target = round(float(mpos[index]) + distance, 4)
            if axis in CarveraProtocol.MACHINE_SOFT_LIMITS:
                lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS[axis]
                if not lo <= target <= hi:
                    raise ProtocolError(f"目标机械坐标 {axis}={target:g} mm 超出软限位 [{lo:g}, {hi:g}]，已拒绝点动")
            protocol.execute("move_machine", {
                "axis": axis, "position": target, "feed": feed, "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
            })
            return status()
        raise ProtocolError(f"不支持的手动点动命令：{command!r}")

    def interaction_response(self, run_id: str, interaction_id: str, action: str, value: Any) -> tuple[str, str]:
        """受理员工在弹窗上的操作（confirm/input/abort），返回（结果码, 错误说明）。

        ok 表示已受理；gone/busy 对应 409（交互不存在/已处理/命令还没被取走）；
        invalid 对应 422（操作类型与弹窗不符、输入值不是数字或超出配置范围）。
        受理与执行线程取命令共用 _interaction_lock（与 debug_command 同一套防丢规则）：
        上一条命令还没被取走时不受理下一条，避免“接口说已受理、命令却被覆盖丢失”。
        """
        with self._interaction_lock:
            interaction = self.interactions.get(interaction_id)
            if interaction is None or interaction.closed or interaction.request["run_id"] != run_id:
                return "gone", "该交互不存在或已被处理"
            if interaction.command is not None:
                return "busy", "该交互已受理，请等待执行"
            if action == "abort":
                interaction.command = ("abort", None)
            elif action == "retry":
                # 重新测试此测试项：当前尝试按失败收场，执行线程在动作边界抛 OperatorRetry 重跑整项
                interaction.command = ("retry", None)
            elif action == "skip":
                # 失败询问弹窗的「不重测 / 停止后续」：失败按原样收场，走测试项配置的 on_fail
                interaction.command = ("skip", None)
            elif action == "continue":
                # 失败询问弹窗的「继续后续测试」：本项记失败，后续测试项照常执行（覆盖 on_fail=stop）
                if interaction.request["kind"] not in {"retry_ask", "continue_ask"}:
                    return "invalid", "操作类型与弹窗不符"
                interaction.command = ("continue", None)
            elif action == interaction.request["kind"]:
                if action == "input":
                    if interaction.request.get("input_mode") == "text":
                        if not isinstance(value, str):
                            return "invalid", "请输入文本内容"
                        value = value.strip()
                        if not value:
                            return "invalid", "请输入内容（不能为空或全是空白）"
                        if len(value) > 128:
                            return "invalid", "输入内容过长（最多 128 个字符）"
                    else:
                        # bool 是 int 的子类要显式排除；NaN 与两头范围比较都是 False，会绕过 min/max，必须显式拒绝
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                            return "invalid", "请输入有效数字"
                        low, high = interaction.request.get("min"), interaction.request.get("max")
                        if low is not None and value < low:
                            return "invalid", f"输入值不能小于 {low}"
                        if high is not None and value > high:
                            return "invalid", f"输入值不能大于 {high}"
                interaction.command = ("ok", value)
            else:
                return "invalid", "操作类型与弹窗不符"
            interaction.event.set()
        if action == "abort":
            # 弹窗终止立即生效：先置粘性终止标记并唤醒其它弹窗，再打断在途设备通讯，不等工作线程轮询
            self._abort_interactions(run_id)
            self._interrupt_run_protocols(run_id, send_abort=True)
        return "ok", ""

    def _abort_interactions(self, run_id: str, except_id: str | None = None) -> None:
        """把某次运行标记为已终止，并唤醒其余待处理的交互（一处点了终止，并行分支里的其他弹窗不必再等）。

        标记是粘性的、直到运行收尾才清：并行分支里还没走到自己弹窗的那一支，之后登记弹窗时
        看到标记直接按终止退出——否则主线程正卡在等各分支结束，它登记的弹窗永远没有人来点。
        """
        with self._interaction_lock:
            self.aborted_runs.add(run_id)
            for key, interaction in self.interactions.items():
                if (
                    key != except_id and not interaction.closed
                    and interaction.request["run_id"] == run_id and interaction.command is None
                ):
                    interaction.command = ("abort", None)
                    interaction.event.set()

    def terminate_run(self, run_id: str) -> bool:
        """操作员请求终止一次执行中的运行（生产执行台「停止测试」按钮）：随时受理。

        与弹窗「终止测试」同一套终止机制：置粘性终止标记并唤醒待处理弹窗，同时立即打断本次运行的
        在途设备通讯并实时下发设备 abort 停机；执行线程退出前会在收尾保护下执行测试项 cleanup_actions。
        已在停止中幂等受理；运行线程已结束返回 False（这单已收尾）。
        """
        with self._threads_lock:
            thread = self._run_threads.get(run_id)
            if thread is None or not thread.is_alive():
                return False
        self._abort_interactions(run_id)
        self._interrupt_run_protocols(run_id, send_abort=True)
        return True

    def is_aborting(self, run_id: str) -> bool:
        """终止已受理、运行还没落库收尾（运行详情带 aborting，前端据此显示“正在停止”）。"""
        with self._interaction_lock:
            return run_id in self.aborted_runs

    def _clear_interactions(self, run_id: str) -> None:
        """运行收尾：清掉该运行的交互登记与终止标记（正常路径 worker 自己会清，这里兜底防幽灵弹窗）。"""
        with self._interaction_lock:
            for key in [key for key, interaction in self.interactions.items() if interaction.request["run_id"] == run_id]:
                interaction = self.interactions.pop(key)
                interaction.closed = True
                if interaction.command is None:
                    interaction.command = ("abort", None)
                    interaction.event.set()
            self.aborted_runs.discard(run_id)

    def _diagnostics_reader(
        self,
        step: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        context: dict[str, Any],
    ) -> Callable[[], dict[str, Any] | None] | None:
        """人工弹窗期间读取设备诊断状态的回调（Carvera 的 status + diagnose 快照）。

        仅当测试项勾选了 `diagnostic_params` 且通讯项是 Carvera 时启用；没勾选则返回 None
        （弹窗不显示设备诊断区，也不查询设备）。读取失败只记进快照的 error，不影响弹窗与
        测试流程。刷新由执行线程在等员工的空档里做，走的是本次运行缓存的协议连接（与流程
        动作同一连接），不额外占用设备。
        """
        if not self._diagnostic_param_keys(step):
            return None
        comm_name = str(step.get("comm") or step.get("protocol") or "")
        if not comm_name:
            return None
        protocol_type, _ = self._comm_config(comm_name)
        if protocol_type != "carvera":
            return None

        #: 诊断读取连续失败后的退避：设备没连上时不让每次刷新都卡在连接超时上，也免得弹窗确认键等太久
        backoff_s = 5.0
        state: dict[str, Any] = {"snapshot": None, "retry_at": 0.0}

        def read() -> dict[str, Any]:
            now = time.monotonic()
            if state["snapshot"] is not None and now < state["retry_at"]:
                return state["snapshot"]
            snapshot: dict[str, Any] = {"updated_at": utc_now()}
            try:
                protocol = self._protocol(comm_name, protocols, context)
                if hasattr(protocol, "connected") and not protocol.connected:
                    protocol.connect()  # 连接失败只试一次，不让 status/diagnose 各等一轮连接超时
            except Exception as exc:  # noqa: BLE001 - 诊断只是提示信息，任何失败都不能拦住弹窗
                snapshot["error"] = f"设备诊断连接失败：{exc}"
                state.update(snapshot=snapshot, retry_at=now + backoff_s)
                return snapshot
            errors: list[str] = []
            for key, command in (("status", "?"), ("diag", "diagnose")):
                try:
                    snapshot[key] = protocol.request(command, timeout_ms=self.DIAG_POLL_TIMEOUT_MS)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{command}：{exc}")
            if errors:
                snapshot["error"] = "；".join(errors)
            state["snapshot"] = snapshot
            state["retry_at"] = now + backoff_s if errors and set(snapshot) == {"updated_at", "error"} else 0.0
            return snapshot

        return read

    def _emit_item_charts(
        self, step: dict[str, Any], context: dict[str, Any], item_prints: list[dict[str, Any]], attempt: int
    ) -> None:
        """按测试项通用 charts 配置解析变量曲线，写进打印输出供前端图标/弹窗展示；解析异常不影响判定落库。"""
        if not step.get("charts"):
            return
        try:
            charts = resolve_item_charts(step.get("charts"), context)
        except Exception as exc:  # noqa: BLE001 - 图表只是展示，绝不影响测试结果保存
            log_exception()
            item_prints.append({"label": "曲线配置解析失败", "value": str(exc)[:200], "attempt": attempt})
            return
        for chart in charts:
            item_prints.append({
                "label": ITEM_CHART_PRINT_LABEL,
                "value": json.dumps(chart, ensure_ascii=False, separators=(",", ":")),
                "attempt": attempt,
            })
        # 同步把曲线渲染为按 SN 命名的 PNG 图片（<data_dir>/chart_images/<SN>/<SN>_01.png ...）：
        # 通过打印条目的 snapshot 复用现有图片通道（images 上行 Hub + 本地 PDF 报告嵌图），失败不影响测试判定
        if charts:
            try:
                from .chart_image import save_item_charts_png

                base_dir = Path(self.db.path).resolve().parent
                snapshots = save_item_charts_png(charts, context.get("sn"), base_dir)
                for snap in snapshots:
                    item_prints.append({
                        "label": "误差曲线图",
                        "value": f"{snap['title']}（{snap['filename']}）",
                        "attempt": attempt,
                        "snapshot": snap,
                    })
            except Exception:  # noqa: BLE001 - 图片渲染失败只记日志，曲线 JSON 与测试判定照常保存
                log_exception()

    @staticmethod
    def _diagnostic_param_keys(step: dict[str, Any]) -> list[str]:
        """测试项里勾选的人工弹窗诊断参数（空列表 = 弹窗不显示设备诊断、不查询设备）。"""
        value = step.get("diagnostic_params")
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, str) and item]

    def _apply_diagnostics(
        self,
        interaction: "_Interaction",
        reader: Callable[[], dict[str, Any] | None] | None,
    ) -> None:
        """把最新一份设备诊断快照写进交互描述（前端轮询运行详情时顺带刷新弹窗里的状态）。"""
        if reader is None:
            return
        snapshot = reader()
        if snapshot is None:
            return
        with self._interaction_lock:
            interaction.request["diagnostics"] = snapshot

    def _wait_interaction(
        self,
        action: dict[str, Any],
        context: dict[str, Any],
        item_path: str,
        prints: list[dict[str, Any]] | None,
        attempt: int,
        cancel: Callable[[], bool] | None,
        timing: dict[str, int] | None,
        extra: dict[str, Any] | None = None,
        diagnostics: Callable[[], dict[str, Any] | None] | None = None,
        diagnostic_params: list[str] | None = None,
        jog_handler: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> tuple[Any, int]:
        """执行 confirm/input/camera_view 动作：登记交互 → 阻塞等员工操作 → 超时/终止/成功三分支。

        返回（动作产出, 等待毫秒数）：等待时间由调用方从测试项 timeout_ms 预算里扣除，
        并累加进 timing["paused_ms"]（重试也累计，落库耗时里扣除）——否则员工多等几分钟，
        就把配置了几秒时限的测试项判超时了。动作产出：input 为员工输入的数值（显示在测试项
        “实际值”里）；confirm/camera_view 只是暂停，没有产出（None）。
        extra（可选）并入交互描述带给前端（camera_view 的 host/port/mode 等）。
        diagnostics（可选）在弹窗等待期间定时读取设备诊断状态快照、更新到交互描述的
        `diagnostics` 字段，供弹窗实时显示（人类判断状态用）。
        """
        run_id = str(context.get("run_id", ""))
        kind = action["type"]
        interaction_id = f"{run_id}-{uuid.uuid4().hex[:8]}"
        timeout_ms = action.get("timeout_ms")
        has_timeout = timeout_ms not in (None, "")
        # 提示文字支持 ${变量}：弹窗里能直接显示此刻测到的值（如“电压 ${voltage} V，请对照仪表确认”）
        rendered = render_template(str(action.get("message", "")), context)
        message = str(action.get("message", "")) if rendered is None else str(rendered)
        request = {
            "id": interaction_id,
            "run_id": run_id,
            "kind": kind,
            "message": message,
            "item_path": item_path,
            "unit": str(action.get("unit") or ""),
            "min": action.get("min"),
            "max": action.get("max"),
            "timeout_ms": int(timeout_ms) if has_timeout else None,
            "created_at": utc_now(),
        }
        detail_raw = str(action.get("detail") or "").strip()
        if detail_raw:
            rendered_detail = render_template(detail_raw, context)
            request["detail"] = detail_raw if rendered_detail is None else str(rendered_detail)
        if kind == "input":
            # 弹窗形式原样带给前端（yes_no=是/否按钮、number=数值输入框）；没配置为 None，由前端按范围 / 单位 / 提示文字自动判断
            request["input_mode"] = action.get("input_mode")
        if extra:
            request.update(extra)
        selected_params = [item for item in (diagnostic_params or []) if isinstance(item, str) and item]
        if selected_params:
            request["diagnostics_params"] = selected_params
        # 登记前先取一份初始诊断快照：弹窗第一次出现在前端就带着设备状态，不闪空白也不跳宽度
        initial_diagnostics = diagnostics() if diagnostics is not None else None
        if initial_diagnostics is not None:
            request["diagnostics"] = initial_diagnostics
        interaction = _Interaction(request)
        with self._interaction_lock:
            if run_id in self.aborted_runs:
                # 这次运行已被操作员终止（并行分支里别的弹窗点了终止）：不再登记等待，直接按终止退出
                raise RunAborted("操作员终止了测试")
            self.interactions[interaction_id] = interaction
            if jog_handler is not None:
                self._jog_handlers[interaction_id] = jog_handler
        wait_started = time.monotonic()
        deadline = wait_started + int(timeout_ms) / 1000 if has_timeout else None
        outcome: Any = None
        waited_ms = 0
        try:
            next_diagnostics_at = wait_started + self.DIAG_POLL_INTERVAL_S
            while not interaction.event.wait(0.5):
                # 分段等：老化通道停止时不必干等员工操作（生产运行不传 cancel，不会触发）
                if cancel is not None and cancel():
                    raise RunCancelled("执行已被停止")
                if deadline is not None and time.monotonic() >= deadline:
                    raise StepFailure(
                        f"人工{_KIND_VERBS.get(kind, kind)}超时（{int(timeout_ms)} ms 内无操作）"
                    )
                # 弹窗开着时定时刷新设备诊断状态：操作员一边看状态一边判断，值跟着设备变
                if diagnostics is not None and time.monotonic() >= next_diagnostics_at:
                    self._apply_diagnostics(interaction, diagnostics)
                    next_diagnostics_at = time.monotonic() + self.DIAG_POLL_INTERVAL_S
            with self._interaction_lock:
                command, interaction.command = interaction.command, None
                # 标记已收口：执行线程取走命令之后才到的响应一律按“已处理”拒绝
                interaction.closed = True
            verb, payload = command if command is not None else ("abort", None)
            if verb == "abort":
                # 一处终止全部终止：并行分支里的其他弹窗也被唤醒，运行不再卡在等待上
                self._abort_interactions(run_id, except_id=interaction_id)
                raise RunAborted("操作员终止了测试")
            if verb == "retry":
                # 重新测试此测试项：当前尝试按失败收场（打印留痕），整项从第一个动作重跑
                if prints is not None:
                    label = "人工确认" if kind == "confirm" else ("摄像头画面" if kind == "camera_view" else "人工输入")
                    prints.append({"label": f"{label}·重测", "value": request["message"][:64], "attempt": attempt})
                raise OperatorRetry("操作员要求重新测试此测试项")
            if kind in {"confirm", "camera_view", "manual_jog"}:
                if prints is not None:
                    label = "人工确认" if kind == "confirm" else ("摄像头画面" if kind == "camera_view" else "手动点动调节")
                    prints.append({"label": label, "value": request["message"][:64], "attempt": attempt})
            else:
                # input：数值已由 interaction_response 按配置范围校验过，这里直接写入上下文
                context[action["variable"]] = payload
                if prints is not None:
                    label = str(action.get("label") or action["variable"])[:64]
                    prints.append({"label": label, "value": payload, "attempt": attempt})
                outcome = payload
        finally:
            # 登记、摘除、计时三件事成功失败都要做：超时/终止/重试失败之后测试项的耗时同样要扣掉等待
            with self._interaction_lock:
                interaction.closed = True
                self.interactions.pop(interaction_id, None)
                self._jog_handlers.pop(interaction_id, None)
                self._jog_states.pop(interaction_id, None)
            waited_ms = round((time.monotonic() - wait_started) * 1000)
            if timing is not None:
                timing["paused_ms"] += waited_ms
        return outcome, waited_ms

    def _ask_failure_choice(
        self,
        run_id: str,
        step: dict[str, Any],
        kind: str,
        failure_message: str,
        abort: Callable[[], None] | None,
        cancel: Callable[[], bool] | None,
        diagnostics: Callable[[], dict[str, Any] | None] | None = None,
        item_path: str | None = None,
    ) -> str:
        """测试项失败后弹窗询问操作员（kind=retry_ask 是否重测 / kind=continue_ask 是否继续后续测试）。

        返回 "retry"（仅 retry_ask：整项从第一个动作重跑）/ "continue"（本项记失败，后续测试项照常
        执行，覆盖 on_fail=stop）/ "skip"（按失败收场走 on_fail）。
        弹窗不设超时：操作员刚看完失败就在现场，何时决定由人掌握；「终止测试」随时可退出。
        diagnostics（可选）同 _wait_interaction：弹窗期间定时刷新设备诊断状态快照。
        """
        interaction_id = f"{run_id}-{uuid.uuid4().hex[:8]}"
        request = {
            "id": interaction_id,
            "run_id": run_id,
            "kind": kind,
            "message": failure_message,
            "item_path": str(item_path or step.get("id", "")),
            "on_fail": str(step.get("on_fail") or "stop"),
            "timeout_ms": None,
            "created_at": utc_now(),
        }
        selected_params = self._diagnostic_param_keys(step)
        if selected_params:
            request["diagnostics_params"] = selected_params
        initial_diagnostics = diagnostics() if diagnostics is not None else None
        if initial_diagnostics is not None:
            request["diagnostics"] = initial_diagnostics
        interaction = _Interaction(request)
        with self._interaction_lock:
            if run_id in self.aborted_runs:
                raise RunAborted("操作员终止了测试")
            self.interactions[interaction_id] = interaction
        try:
            next_diagnostics_at = time.monotonic() + self.DIAG_POLL_INTERVAL_S
            while not interaction.event.wait(0.5):
                # 分段等：与人工确认同一套中止/取消检查（调试中止、老化停止都能打断询问弹窗）
                if abort is not None:
                    abort()
                if cancel is not None and cancel():
                    raise RunCancelled("执行已被停止")
                if diagnostics is not None and time.monotonic() >= next_diagnostics_at:
                    self._apply_diagnostics(interaction, diagnostics)
                    next_diagnostics_at = time.monotonic() + self.DIAG_POLL_INTERVAL_S
            with self._interaction_lock:
                command, interaction.command = interaction.command, None
                interaction.closed = True
            verb, _ = command if command is not None else ("abort", None)
            if verb == "abort":
                self._abort_interactions(run_id, except_id=interaction_id)
                raise RunAborted(
                    "操作员终止了测试",
                    failure_message=failure_message,
                    item_id=str(item_path or step.get("id", "")),
                )
            if verb == "continue":
                return "continue"
            if verb == "ok":
                return "retry"
            return "skip"
        finally:
            with self._interaction_lock:
                interaction.closed = True
                self.interactions.pop(interaction_id, None)

    def _ask_retry(
        self,
        run_id: str,
        step: dict[str, Any],
        failure_message: str,
        abort: Callable[[], None] | None,
        cancel: Callable[[], bool] | None,
        diagnostics: Callable[[], dict[str, Any] | None] | None = None,
        item_path: str | None = None,
    ) -> str:
        """失败后询问是否重测（测试项勾了 retry_ask 时）：返回 retry / continue / skip。"""
        return self._ask_failure_choice(
            run_id, step, "retry_ask", failure_message, abort, cancel, diagnostics, item_path,
        )

    def _ask_continue(
        self,
        run_id: str,
        step: dict[str, Any],
        failure_message: str,
        abort: Callable[[], None] | None,
        cancel: Callable[[], bool] | None,
        diagnostics: Callable[[], dict[str, Any] | None] | None = None,
        item_path: str | None = None,
    ) -> bool:
        """失败后询问是否继续后续测试（未勾 retry_ask、on_fail=stop 且生产台开启 ask_on_fail 时）。

        返回 True = 继续后续测试（覆盖 on_fail=stop）；False = 按失败收场（停止后续）。
        """
        return self._ask_failure_choice(
            run_id, step, "continue_ask", failure_message, abort, cancel, diagnostics, item_path,
        ) == "continue"

    def shutdown(self) -> None:
        """服务停止时等待所有运行线程结束；暂停中的调试会话与等待中的人工交互按终止唤醒。"""
        with self._threads_lock:
            self._shutting_down = True
            threads = list(self._run_threads.values())
        with self._debug_lock:
            sessions = list(self.debug_sessions.values())
        for session in sessions:
            session.command = "stop"
            session.event.set()
        # 等员工确认/输入的运行无法等到人：按终止处理（标记 + 唤醒），让线程能退出来
        with self._interaction_lock:
            pending_runs = {interaction.request["run_id"] for interaction in self.interactions.values()}
        for pending_run_id in pending_runs:
            self._abort_interactions(pending_run_id)
        for thread in threads:
            thread.join()
        self.upload_pool.shutdown(wait=True)
        self.archive_pool.shutdown(wait=True)

    def _protocol(self, name: str, cache: dict[str, BaseProtocol], context: dict[str, Any]) -> BaseProtocol:
        """按通讯项名字取本次运行的协议连接（懒创建并缓存），并向仿真器注入运行上下文。

        通讯项是通讯配置页里的某一项（内置项名字即协议类型，如 serial；自定义项如 serial_2），
        连接参数取它的配置，驱动按它所属的协议类型创建。创建的连接按 run_id 登记，供中止立即打断。
        """
        if name not in cache:
            row = self.db.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
            if row is None:
                raise ProtocolError(f"通讯项 {name} 不存在（可能已被删除），请在流程编排里重新选择通讯项")
            cache[name] = create_protocol(row["protocol"] or name, json.loads(row["config_json"]))
        protocol = cache[name]
        run_id = str(context.get("run_id") or "")
        if run_id:
            with self._run_protocols_lock:
                self._run_protocols.setdefault(run_id, set()).add(protocol)
        if hasattr(protocol, "set_context"):
            protocol.set_context(context)
        return protocol

    def _interrupt_run_protocols(self, run_id: str, *, send_abort: bool = True) -> None:
        """跨线程打断某次运行全部协议连接的在途等待（含并行分支独立连接）；单连接异常不影响其它连接。"""
        with self._run_protocols_lock:
            items = list(self._run_protocols.get(run_id, ()))
        for protocol in items:
            try:
                protocol.interrupt(send_abort=send_abort)
            except Exception:
                log_exception()

    #: 运行收尾（finish_actions）每条动作的时限，与测试项收尾清理一致
    FINISH_ACTION_TIMEOUT_MS = 10000
    #: 默认收尾动作在报告打印里的中文名（操作名 → 说明）
    FINISH_ACTION_LABELS = {"spindle_off": "关主轴 M5", "laser_exit": "退出激光模式 M322", "ext_out_off": "关外部输出 M852"}

    def _run_finish_actions(self, run_id: str, protocols: dict[str, BaseProtocol], *, hard: bool = False) -> None:
        """流程级运行收尾：整场运行结束（通过 / 失败 / 终止 / 异常）后、关闭连接之前执行 finish_actions。

        测试项自己的 cleanup_actions 漏写、被设备忙拦住或没生效时，这里再把该关的输出关掉——
        流程没写 finish_actions 时，对含 Carvera 测试项的流程默认关主轴 / 退出激光模式 / 关外部输出
        （``finish_actions: []`` 表示运行结束什么都不做）。动作按通讯项归到本次运行的连接上逐条执行：
        每条单独限时、单独 try/except，执行前先过收尾屏障（操作员终止 / 调试中止时可升级急停），
        异常绝不外抛。结果追加到最后一个执行过的测试项的打印里（报告可见）；没有测试项时只记日志。
        只用本次运行已经建立的连接（见下）：没连上设备的通讯项不临时建连，对应动作记「未下发」。
        """
        notes: list[dict[str, Any]] = []
        try:
            run = self.db.one(
                "SELECT sn, station, operator, product_model, script_snapshot_json FROM test_runs WHERE id = ?", (run_id,),
            )
            if run is None:
                return
            script = json.loads(run["script_snapshot_json"])
            actions, default_comm = resolve_finish_actions(script)
            actions = [action for action in actions if isinstance(action, dict) and action.get("disabled") is not True]
            if not actions:
                return
            context: dict[str, Any] = {
                **(script.get("variables") or {}),
                "sn": run["sn"], "station": run["station"], "operator": run["operator"],
                "run_id": run_id, "product_model": run["product_model"],
            }
            flashers: dict[str, Any] = {}
            # （序号, 动作, 通讯项）：动作自带的 comm 优先，否则用流程里第一个 Carvera 测试项的通讯项
            plan = [
                (index, action, str(action.get("comm") or default_comm or "carvera"))
                for index, action in enumerate(actions)
            ]
            managed: list[BaseProtocol] = []
            unavailable: dict[str, str] = {}
            for comm in dict.fromkeys(item[2] for item in plan):
                # 只用本次运行已经建立的连接：运行里没用到这个通讯项（Carvera 测试项都被屏蔽 / 没轮到就终止）
                # 或设备压根没连上时，没有东西需要收尾，不为收尾动作临时建连（设备不可达时白白等连接超时）
                protocol = protocols.get(comm)
                if protocol is None:
                    unavailable[comm] = "本次运行没有用到该通讯项，未建立连接"
                elif not getattr(protocol, "connected", True):
                    unavailable[comm] = "设备未连接"
                elif all(protocol is not item for item in managed):
                    managed.append(protocol)
            for protocol in managed:
                try:
                    protocol.begin_cleanup()
                except Exception:
                    log_exception()
            try:
                self._settle_devices(managed, notes, 1, hard=hard)
                done: list[str] = []
                for index, action, comm in plan:
                    label = f"运行收尾第 {index + 1} 个动作未成功"
                    if comm in unavailable:
                        notes.append({"label": label, "value": f"未下发：{unavailable[comm]}", "attempt": 1})
                        continue
                    sub_step = {
                        "id": f"finish_{index}", "name": "运行收尾", "protocol": "carvera", "comm": comm,
                        "actions": [action], "timeout_ms": self.FINISH_ACTION_TIMEOUT_MS,
                    }
                    try:
                        self._execute_actions(
                            sub_step, context, protocols, flashers, None, "finish",
                            prints=notes, attempt=1, timing={"paused_ms": 0},
                            abort=None, cancel=None, debug_skip_first=True, ignore_controls=True,
                        )
                        done.append(self._finish_action_label(action))
                    except BaseException as exc:  # noqa: BLE001 - 一条收尾动作失败不阻断其余收尾
                        log_exception()
                        notes.append({"label": label, "value": str(exc)[:160] or type(exc).__name__, "attempt": 1})
                if done:
                    notes.insert(0, {"label": "运行收尾", "value": "已执行：" + " / ".join(done), "attempt": 1})
            finally:
                for protocol in managed:
                    try:
                        protocol.end_cleanup()
                    except Exception:
                        log_exception()
        except Exception:
            log_exception()
            return
        if not notes:
            return
        try:
            last = self.db.one(
                "SELECT item_id, prints_json FROM test_items WHERE run_id = ? AND skipped = 0 AND status IN ('PASS', 'FAIL') "
                "ORDER BY sequence DESC, id DESC LIMIT 1",
                (run_id,),
            )
            if last is None:
                return
            try:
                prints = json.loads(last["prints_json"] or "[]")
            except (TypeError, ValueError):
                prints = []
            if not isinstance(prints, list):
                prints = []
            prints.extend(notes)
            self.db.execute(
                "UPDATE test_items SET prints_json = ? WHERE run_id = ? AND item_id = ?",
                (json_dumps(prints), run_id, last["item_id"]),
            )
        except Exception:
            log_exception()

    @classmethod
    def _finish_action_label(cls, action: dict[str, Any]) -> str:
        """收尾动作在报告打印里的说明：默认三个操作有中文名，其余显示操作名 / 动作类型。"""
        if action.get("type") == "execute":
            operation = str(action.get("operation") or "")
            return cls.FINISH_ACTION_LABELS.get(operation) or operation
        return str(action.get("type") or "动作")

    #: 收尾屏障（设备落定）等待上限：测试项失败/终止后、收尾清理之前，等设备把在执行的指令做完的时间；
    #: 等满后发 abort，操作员终止时再升级急停（见 CarveraProtocol.settle_device）
    SETTLE_TIMEOUT_MS = 30000

    def _run_cleanup_actions(
        self,
        step: dict[str, Any],
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        item_path: str,
        item_prints: list[dict[str, Any]],
        attempt: int,
        *,
        settle: bool = False,
        run_id: str | None = None,
    ) -> None:
        """测试项收尾清理：每次尝试结束（通过/失败/重测/终止/调试中止/超时）都在 finally 里调用。

        - settle=True（本次尝试没通过）时先过收尾屏障：超时放弃等待 ≠ 设备执行完了，上一条指令
          可能还在设备上跑，这时收尾动作会被拦住不发或得不到应答——先等它做完（或停下）再清理；
          本次运行是操作员终止/调试中止时（run_id）屏障可以升级到急停；
        - 清理期间包 begin_cleanup/end_cleanup：忽略中止标记，即使中止中或连续点停止也照常下发关灯/停补发；
          只保护本分支协议缓存（protocols）里的连接，绝不碰并行兄弟分支的连接（否则兄弟分支的中止/取消会被吞掉）；
        - 每条动作单独限时（≤10s）并单独 try/except，前一条失败不连坐跳过后续清理动作，异常绝不外抛。
        """
        cleanup = [a for a in (step.get("cleanup_actions") or []) if isinstance(a, dict)]
        if not cleanup and not settle:
            return
        managed: list[BaseProtocol] = []
        seen_ids: set[int] = set()
        for proto in protocols.values():
            if id(proto) not in seen_ids:
                seen_ids.add(id(proto))
                managed.append(proto)
        for proto in managed:
            try:
                proto.begin_cleanup()
            except Exception:
                log_exception()
        try:
            if settle:
                self._settle_devices(managed, item_prints, attempt, hard=bool(run_id) and self._run_aborting(str(run_id)))
            if not cleanup:
                return
            for index, action in enumerate(cleanup):
                if action.get("disabled") is True:
                    continue
                sub_step = {**step, "id": f"{step.get('id', 'item')}_cleanup_{index}", "actions": [action], "timeout_ms": 10000}
                try:
                    self._execute_actions(
                        sub_step, context, protocols, flashers, None, item_path,
                        prints=item_prints, attempt=attempt, timing={"paused_ms": 0},
                        abort=None, cancel=None, debug_skip_first=True, ignore_controls=True,
                    )
                except BaseException as exc:  # noqa: BLE001 - 收尾动作失败不能阻断剩余收尾或盖过原始异常
                    log_exception()
                    item_prints.append({
                        "label": f"收尾清理第 {index + 1} 个动作未成功",
                        "value": str(exc)[:160] or type(exc).__name__,
                        "attempt": attempt,
                    })
        finally:
            for proto in managed:
                try:
                    proto.end_cleanup()
                except Exception:
                    log_exception()

    def _run_aborting(self, run_id: str) -> bool:
        """本次运行是否已被操作员终止 / 调试中止（粘性标记）：收尾屏障据此决定能否升级到急停。"""
        session = self.debug_sessions.get(run_id)
        return run_id in self.aborted_runs or (session is not None and bool(session.aborted))

    def _settle_devices(
        self,
        managed: list[BaseProtocol],
        item_prints: list[dict[str, Any]],
        attempt: int,
        *,
        hard: bool = False,
    ) -> None:
        """收尾屏障：让本次收尾要用的设备连接先把在执行的指令做完（或在终止时停下），再把情况记进打印。

        只有 Carvera 这类“固件串行处理指令”的协议有 settle_device；其它协议跳过。单条连接
        出错只记日志，绝不阻断收尾。设备本来就空闲时只有一次状态探测、不留打印。
        """
        for proto in managed:
            settle = getattr(proto, "settle_device", None)
            if settle is None:
                continue
            try:
                outcome = settle(self.SETTLE_TIMEOUT_MS, hard=hard)
            except (CommandInterrupted, Exception):  # noqa: BLE001 - 屏障绝不阻断收尾
                log_exception()
                continue
            note = self._settle_note(outcome if isinstance(outcome, dict) else {})
            if note:
                item_prints.append({"label": "设备落定", "value": note, "attempt": attempt})

    @staticmethod
    def _settle_note(outcome: dict[str, Any]) -> str:
        """把收尾屏障的结果写成一句给报告看的话；设备本来空闲（没等、没升级）时返回空串不留痕。"""
        waited_s = max(0, int(outcome.get("waited_ms") or 0)) / 1000
        escalated = str(outcome.get("escalated") or "")
        state = str(outcome.get("state") or "未知")
        pending = str(outcome.get("pending") or "")
        what = f"{pending}（状态 {state}）" if pending else f"指令（状态 {state}）"
        if escalated == "estop":
            return f"等待 {waited_s:.1f} 秒设备仍未停下（{what}），已下发急停：设备进入 Alarm，下次测试前先解锁、回零"
        if escalated == "abort":
            return f"等待 {waited_s:.1f} 秒设备仍在执行 {what}，已发 abort 未停下；本次收尾动作可能被设备忽略"
        if not outcome.get("settled"):
            return ""
        if waited_s < 0.4:
            return ""
        return f"设备仍在执行 {what}，等待 {waited_s:.1f} 秒后已停下，再执行收尾"

    def _comm_config(self, name: str) -> tuple[str, dict[str, Any]]:
        """读通讯项的协议类型与配置字典（不创建连接）：摄像头画面据此判断是不是仿真、取已填的设备 IP。"""
        row = self.db.one("SELECT protocol, config_json FROM protocol_configs WHERE name = ?", (name,))
        try:
            config = json.loads(row["config_json"]) if row is not None else {}
        except (TypeError, ValueError):
            config = {}
        protocol_type = str(row["protocol"]) if row is not None else ""
        return protocol_type, config

    #: 通讯项配置里带设备地址的协议类型（摄像头走设备 WiFi 上的 ws_video）
    _CAMERA_NETWORK_PROTOCOLS = frozenset({"tcp", "wifi", "modbus", "mqtt"})

    def _camera_target(self, action: dict[str, Any], comm_name: str, context: dict[str, Any]) -> dict[str, Any]:
        """解析摄像头画面弹窗要连的设备地址，返回 {host, port, mode} 随交互描述带给前端。

        顺序：动作 host（支持 ${变量}）→ 通讯项配置里已填的 host（网络类协议 / tcp 传输）→ UDP 广播发现
        （只有恰好一台设备时才自动采用——同网段多台时替操作员挑一台，可能让人看着别的机器确认）。
        mode：device=前端直连设备 ws_video 拉流；simulator=仿真传输（无真实摄像头，前端显示
        占位画面）；unavailable=取不到 IP（设备没联网 WiFi 或多台设备无法判定）。解析不到不报错——
        摄像头只是辅助判定，取不到 IP 也要弹窗让人工目视，不能拦住整个测试项。
        """
        protocol_type, config = self._comm_config(comm_name)
        transport = str(config.get("transport") or "")
        host = ""
        raw_host = action.get("host")
        if isinstance(raw_host, str) and raw_host.strip():
            rendered = render_template(raw_host, context)
            # 模板变量缺失时 render_template 返回 None/空：不能把字符串 "None" 当主机名
            if isinstance(rendered, (str, int, float)) and not isinstance(rendered, bool):
                candidate = str(rendered).strip()
                if candidate and candidate.lower() not in {"none", "null", "undefined"}:
                    host = candidate
        if not host and (transport == "simulator" or protocol_type == "simulator"):
            return {"host": "", "port": 0, "mode": "simulator"}
        if not host and (transport == "tcp" or protocol_type in self._CAMERA_NETWORK_PROTOCOLS):
            # 网络类通讯项的配置里 host 就是设备地址；串口/CAN 的配置不读，避免残留的默认网关被当成设备
            host = str(config.get("host") or "").strip()
        if not host:
            try:
                devices = discover_carvera_devices(3000)
            except Exception:
                devices = []
            hosts = [str(item.get("ip") or "").strip() for item in devices]
            hosts = [value for value in hosts if value]
            if len(hosts) == 1:
                host = hosts[0]
        if not host:
            return {"host": "", "port": 0, "mode": "unavailable"}
        return {"host": host, "port": CAMERA_PORT, "mode": "device"}

    def _flasher(self, cache: dict[str, Any], profile: str = "", serial_port: str = "") -> Any:
        """取本次运行的烧录器：按 flash 动作指定的烧录通道名懒创建并缓存。

        通道配置存 settings 表 ``flasher_profiles`` 键（固件烧录页维护：名字 + 后端 +
        器件参数），找不到通道名字会给出可读错误；没有该键的旧库回退到旧的全局
        ``flasher`` 键。通道本身不绑定串口：flash 动作可在 ``serialport`` 里指定
        本机串口（支持 ${变量}），运行到这里时合并进配置。同一通道 + 同一串口在
        本次运行只创建一次，并行分支各自持有独立缓存（互不共用串口句柄）。
        """
        port = str(serial_port or "").strip()
        key = f"{profile or 'default'}|{port}"
        if key not in cache:
            profiles = self.db.setting("flasher_profiles", None)
            if profiles is None:
                legacy = self.db.setting("flasher", DEFAULT_FLASHER_CONFIG)
                backend = str(legacy.get("backend") or "simulator")
                config = dict(legacy.get("config") or {})
            else:
                backend, config, _ = resolve_flasher_profile(profiles, profile)
            cache[key] = create_flasher(backend, with_serial_port(backend, config, port))
        return cache[key]

    def _record_flash(self, request: dict[str, Any], result: dict[str, Any], context: dict[str, Any]) -> None:
        """烧录留痕：无论成败都写入 flash_records（固件、校验和、结果），供报告追溯。"""
        insert_flash_record(self.db, build_flash_record(request, result, context))

    def _execute_flash(
        self,
        action: dict[str, Any],
        step: dict[str, Any],
        context: dict[str, Any],
        flashers: dict[str, Any],
        on_progress: Any,
        item_path: str,
        budget_ms: int,
    ) -> dict[str, Any]:
        """执行固件烧录动作：渲染模板参数 → 调烧录后端 → 留痕；失败转为 StepFailure。

        budget_ms 为测试项剩余时限：烧录超时取“动作超时与剩余时限”的较小者，
        避免 sleep/flash 这类阻塞动作把测试项拖过 timeout_ms 仍判 PASS。
        """
        raw_profile = action.get("flasher")
        profile = str(render_template(raw_profile, context)).strip() if isinstance(raw_profile, str) else ""
        raw_port = action.get("serialport")
        serial_port = str(render_template(raw_port, context)).strip() if isinstance(raw_port, str) else ""
        flasher = self._flasher(flashers, profile, serial_port)
        options = render_template(action.get("options", {}), context)
        wait_ms = int(budget_ms)
        if isinstance(options, dict):
            options = dict(options)
            raw_timeout = options.get("timeout_ms")
            requested = 0
            if raw_timeout not in (None, ""):
                try:
                    requested = int(raw_timeout)
                except (TypeError, ValueError):
                    requested = 0
            if requested > 0:
                # 动作显式超时是上限：不超过测试项剩余时限
                options["timeout_ms"] = max(1, min(requested, int(budget_ms)))
                wait_ms = options["timeout_ms"]
            else:
                # 动作没填超时：由烧录后端按通道配置/固件大小自动估算；测试项剩余时限仍是最外层硬上限
                options.pop("timeout_ms", None)
                wait_ms = int(budget_ms)
        request = {
            "firmware": render_template(action["firmware"], context),
            "sn": str(context.get("sn", "")),
            "target": render_template(action.get("target", ""), context),
            "options": options,
            "variables": render_template(action.get("variables", {}), context),
        }
        record_context = {
            "run_id": str(context.get("run_id", "")),
            "item": item_path or str(step.get("id", "")),
            "station": str(context.get("station", "")),
            "operator": str(context.get("operator", "")),
        }
        try:
            result = self._run_flash_with_timeout(flasher, request, on_progress, wait_ms)
        except FlashError as exc:
            self._record_flash(request, {
                "ok": False,
                "backend": flasher.name,
                "firmware": {},
                "message": str(exc),
                "duration_ms": 0,
                "details": {},
                "finished_at": utc_now(),
            }, record_context)
            raise StepFailure(f"固件烧录失败：{exc}") from exc
        self._record_flash(request, result, record_context)
        return result

    def _run_flash_with_timeout(
        self, flasher: Any, request: dict[str, Any], on_progress: Any, timeout_ms: int
    ) -> dict[str, Any]:
        """在子线程里跑烧录并强制超时：esptool / pyOCD 这类库调用卡住时，测试流程不会永远挂着。

        超时后尝试关掉烧录器（串口/调试会话）并把测试项判失败；卡住的线程只能等它自己退出，
        它占着的串口由 comm_resources 继续持有，避免同一串口被下一个动作抢去。
        """
        result_box: dict[str, Any] = {}
        error_box: dict[str, BaseException] = {}
        done = threading.Event()

        def run() -> None:
            try:
                result_box["result"] = flasher.flash(request, on_progress=on_progress)
            except BaseException as exc:  # noqa: BLE001 - 带回主线程统一处理
                error_box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=run, name=f"flow-flash-{getattr(flasher, 'name', 'flasher')}", daemon=True).start()
        if not done.wait(timeout=max(1, int(timeout_ms)) / 1000):
            with contextlib.suppress(Exception):
                flasher.close()
            raise FlashError(
                f"烧录超时（卡死）：{int(timeout_ms)} ms 内没有完成（设备/探针可能掉线或厂商工具卡住）"
                "——已尝试断开烧录器，确认设备后重试"
            )
        if "error" in error_box:
            raise error_box["error"]
        return result_box["result"]

    def _provision_progress(self, run_id: str, item_id: str) -> Any:
        """生成蓝牙配网进度回调：把阶段消息写到测试项 message，前端轮询可见。"""
        def report(message: str) -> None:
            """把配网阶段消息写入测试项 message 字段，前端轮询可见。"""
            self.db.execute(
                "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                (f"蓝牙配网：{message}", run_id, item_id),
            )

        return report

    def _execute_ble_provision(
        self,
        action: dict[str, Any],
        step: dict[str, Any],
        context: dict[str, Any],
        budget_ms: int,
    ) -> dict[str, Any]:
        """执行蓝牙配网动作：渲染模板参数 → 调 blufi.provision_wifi；失败转为 StepFailure。

        budget_ms 为测试项剩余时限：各阶段超时上限与总超时都不越过它，
        避免 BLE 卡住时测试项拖过 timeout_ms 仍判 PASS。
        """
        options = render_template(action.get("options", {}), context)
        if not isinstance(options, dict):
            options = {}
        stages: dict[str, int] = {}
        total = 0
        for key, default in (
            ("scan_timeout_ms", 10000),
            ("connect_timeout_ms", 10000),
            ("negotiate_timeout_ms", 10000),
            ("status_timeout_ms", 45000),
        ):
            try:
                value = int(options.get(key, default))
            except (TypeError, ValueError):
                value = int(default)
            stages[key] = value
            total += value
        try:
            max_attempts = int(options.get("max_attempts", PROVISION_MAX_ATTEMPTS))
        except (TypeError, ValueError):
            max_attempts = PROVISION_MAX_ATTEMPTS
        max_attempts = max(1, min(5, max_attempts))
        # 单次完整会话连接阶段预算：包含链路层 Unreachable 自动重试（CONNECT_UNREACHABLE_RETRIES 次，每次重新计时）
        session_connect_ms = (
            stages["connect_timeout_ms"] * (1 + CONNECT_UNREACHABLE_RETRIES)
            + CONNECT_UNREACHABLE_RETRIES * int(CONNECT_UNREACHABLE_RETRY_DELAY_S * 1000)
        )
        # 整会话在瞬态断链/协商超时后会断开重连，最多 max_attempts 次；扫描只在未给 MAC 时做一次
        total = (
            stages["scan_timeout_ms"]
            + max_attempts * (session_connect_ms + stages["negotiate_timeout_ms"] + stages["status_timeout_ms"])
            + (max_attempts - 1) * int(SESSION_RETRY_DELAY_S * 1000)
        )
        total_ms = min(total, budget_ms)

        def template(field: str) -> str:
            """渲染动作里的文本字段（缺失按空串）。"""
            raw = action.get(field)
            return str(render_template(raw, context)).strip() if isinstance(raw, str) else ""

        def render_text(field: str) -> str:
            """渲染可选文本字段：非字符串（如 JSON null）按空串处理；不 strip，密码/SSID 可能含空格。"""
            raw = action.get(field)
            return str(render_template(raw, context)) if isinstance(raw, str) else ""

        request = {
            "ssid": render_text("ssid"),
            "password": render_text("password"),
            "device_name": template("device_name"),
            "device_address": template("device_address"),
            "scan_timeout_s": stages["scan_timeout_ms"] / 1000,
            "connect_timeout_s": stages["connect_timeout_ms"] / 1000,
            "negotiate_timeout_s": stages["negotiate_timeout_ms"] / 1000,
            "status_timeout_s": max(1.0, min(stages["status_timeout_ms"], total_ms) / 1000),
            "wifi_list": bool(options.get("wifi_list", False)),
            "max_attempts": max_attempts,
        }
        # 内置仿真通讯下没有真实蓝牙外设：若仍去扫电脑周围真蓝牙，改名写在仿真机内存里，真机广播名对不上必超时失败。
        # 仿真通讯直接模拟配网成功返回，使流程在纯仿真联调与真机联调中都能闭环。
        comm_name = str(step.get("comm") or step.get("protocol") or "")
        try:
            protocol_type, comm_config = self._comm_config(comm_name)
        except Exception:
            protocol_type, comm_config = "", {}
        if protocol_type == "carvera" and str(comm_config.get("transport", "")).strip().lower() == "simulator":
            raw_bt_name = str(request.get("device_name") or "").strip()
            sim_bt_name = raw_bt_name if raw_bt_name.upper().startswith("MK_") else (f"MK_{raw_bt_name}" if raw_bt_name else "MK_SIM_A1S")
            return {
                "ok": True,
                "message": f"仿真环境：已模拟蓝牙配网成功（SSID {request['ssid']}，未扫描真实蓝牙）",
                "device": {"name": sim_bt_name, "address": "SIM-BLE"},
                "negotiated": True,
                "sta_conn": STA_CONN_SUCCESS,
                "sta_conn_text": STA_CONN_TEXTS[STA_CONN_SUCCESS][1],
                "op_mode": 1,
                "error_code": 0,
                "simulated": True,
            }

        progress = self._provision_progress(str(context.get("run_id", "")), str(step.get("id", "")))
        try:
            return self._run_provision_with_timeout(request, progress, total_ms)
        except BluFiError as exc:
            raise StepFailure(f"蓝牙配网失败：{exc}", actual={"ssid": request["ssid"]}) from exc
        except TimeoutError as exc:
            raise StepFailure(
                f"蓝牙配网失败：{total_ms} ms 内没有完成（蓝牙适配器/设备可能无响应；已通知后台断开残留蓝牙连接），确认后重试",
                actual={"ssid": request["ssid"]},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 蓝牙链路的任何异常都只判本项失败，不让整场运行以「测试执行异常」收场
            raise StepFailure(f"蓝牙配网失败：{exc}", actual={"ssid": request["ssid"]}) from exc

    def _run_provision_with_timeout(
        self, request: dict[str, Any], on_progress: Any, timeout_ms: int
    ) -> dict[str, Any]:
        """在子线程里跑配网并强制超时：BLE 链路卡住时测试流程不会永远挂着。

        内部软预算（提前一点时间留给收尾）+ cancel_event 让后台线程在超时前主动断开 GATT；
        万一仍拖到外层硬超时，置位 cancel_event 并留短暂宽限让它释放蓝牙连接，避免僵尸线程占着设备。
        """
        result_box: dict[str, Any] = {}
        error_box: dict[str, BaseException] = {}
        done = threading.Event()
        cancel_event = threading.Event()
        timeout_ms_int = max(1, int(timeout_ms))
        margin_ms = min(2000, max(150, int(timeout_ms_int * 0.15)))

        def run() -> None:
            try:
                result_box["result"] = provision_wifi(
                    request["ssid"],
                    request["password"],
                    device_name=request["device_name"],
                    device_address=request["device_address"],
                    scan_timeout_s=request["scan_timeout_s"],
                    connect_timeout_s=request["connect_timeout_s"],
                    negotiate_timeout_s=request["negotiate_timeout_s"],
                    status_timeout_s=request["status_timeout_s"],
                    wifi_list=request["wifi_list"],
                    on_progress=on_progress,
                    max_attempts=int(request.get("max_attempts", PROVISION_MAX_ATTEMPTS)),
                    budget_s=max(0.2, (timeout_ms_int - margin_ms) / 1000.0),
                    cancel_event=cancel_event,
                )
            except BaseException as exc:  # noqa: BLE001 - 带回主线程统一处理
                error_box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=run, name="flow-ble-provision", daemon=True).start()
        if not done.wait(timeout=timeout_ms_int / 1000):
            cancel_event.set()
            done.wait(timeout=0.5)
            raise TimeoutError(
                f"蓝牙配网超时（卡死）：{timeout_ms_int} ms 内没有完成，已通知后台断开蓝牙连接"
            )
        if "error" in error_box:
            raise error_box["error"]
        result = result_box["result"]
        if not result.get("ok"):
            raise BluFiError(str(result.get("message") or "配网失败"), result.get("error_code"))
        return result

    def _execute_actions(
        self,
        step: dict[str, Any],
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any] | None = None,
        on_progress: Any = None,
        item_path: str = "",
        prints: list[dict[str, Any]] | None = None,
        attempt: int = 1,
        cancel: Callable[[], bool] | None = None,
        timing: dict[str, int] | None = None,
        abort: Callable[[], None] | None = None,
        debug_skip_first: bool = False,
        ignore_controls: bool = False,
    ) -> tuple[Any, Any, list[dict[str, Any]]]:
        """执行测试项动作并兜底转换 CommandInterrupted（含弹窗诊断刷新等非 _io_call 路径），保证进入标准中止收尾。"""
        try:
            return self._execute_actions_inner(
                step, context, protocols, flashers, on_progress, item_path, prints, attempt,
                cancel=cancel, timing=timing, abort=abort, debug_skip_first=debug_skip_first,
                ignore_controls=ignore_controls,
            )
        except CommandInterrupted:
            if not ignore_controls and abort is not None:
                abort()
            raise RunAborted("执行已被中止") from None

    def _execute_actions_inner(
        self,
        step: dict[str, Any],
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any] | None = None,
        on_progress: Any = None,
        item_path: str = "",
        prints: list[dict[str, Any]] | None = None,
        attempt: int = 1,
        cancel: Callable[[], bool] | None = None,
        timing: dict[str, int] | None = None,
        abort: Callable[[], None] | None = None,
        debug_skip_first: bool = False,
        ignore_controls: bool = False,
        loop_depth: int = 0,
    ) -> tuple[Any, Any, list[dict[str, Any]]]:
        """顺序执行一个测试项的全部动作，返回（最后值, 期望值, 断言明细）。

        每个动作前检查测试项级超时；通讯响应存入 last_response 与 save_as 变量
        供后续动作/断言用 ${} 引用；断言失败立即抛 StepFailure 中断本测试项。
        prints 由调用方传入，收集“打印变量”动作的输出（带第几次尝试）：动作一执行
        就写入列表，所以后面的断言失败时，之前打印的内容仍然保留。
        cancel（可选）返回 True 时在每个动作前和 sleep 的分段之间抛 RunCancelled：
        老化通道靠它及时响应停止命令；生产测试不传，行为不变。
        abort（可选）为调试中止检查（自己抛 DebugAborted），检查点与 cancel 相同：
        单步调试「中止」靠它立即打断长 sleep/多动作测试项，不用等测试项跑完。
        timing（可选）为调用方提供的计时字典：confirm/input 动作等员工操作的耗时
        累计进 timing["paused_ms"]，不计入测试项 timeout_ms 预算（员工操作不该判设备超时）。
        单步调试按动作粒度时每个动作执行前在调试检查点暂停（暂停等待同样不计入时限与耗时）；
        debug_skip_first 表示测试项边界刚暂停过——那次暂停就是“第 1 个动作之前”，不再重复停一次。
        """
        started = time.monotonic()
        last_value: Any = None
        last_expected: Any = None
        assertions: list[dict[str, Any]] = []
        # 本次尝试里人工交互的等待累计：从测试项超时预算里扣除（员工操作不该判设备超时）
        paused_ms = 0
        output = prints if prints is not None else []
        # 调试会话：进入的测试项动作列表记到会话里（面板据此列出动作）；单步粒度为「动作」或带动作断点时，
        # 每个动作执行前经过调试检查点
        run_id = str(context.get("run_id", ""))
        session = self.debug_sessions.get(run_id)
        step_debug = session is not None and not ignore_controls and (
            session.step_unit == "action" or bool(session.action_breakpoints)
        )

        def _io_call(fn: Callable[[], Any]) -> Any:
            try:
                return fn()
            except CommandInterrupted:
                if not ignore_controls and abort is not None:
                    abort()  # 按运行/调试各自语义抛 RunAborted 或 DebugAborted
                raise RunCancelled("执行已被停止")
        if session is not None and not ignore_controls and loop_depth == 0:
            session.enter_item(step["id"], step["actions"])
        # 本次尝试里已执行动作的结果摘要（动作序号 → 文本），暂停时随调试状态带给面板
        action_results: dict[str, str] = {}
        skip_first = debug_skip_first
        for index, action in enumerate(step["actions"]):
            if not ignore_controls:
                if abort is not None:
                    abort()
                if cancel is not None and cancel():
                    raise RunCancelled("执行已被停止")
            if action.get("disabled") is True:
                # 屏蔽的动作：不执行、不占通讯与超时预算；留一行输出让运行/调试面板看得到它被跳过。
                # 中止/取消检查在上面先行——即使后面的动作全是屏蔽的，中止照样立即生效
                output.append({
                    "label": f"{action.get('type', '?')} 动作已屏蔽",
                    "value": "跳过（流程编辑里屏蔽了这个动作）",
                    "attempt": attempt,
                })
                continue
            if step_debug:
                if skip_first:
                    skip_first = False
                else:
                    # 暂停前先把上一个动作的结果记下来：面板上每个已执行动作旁边能看到它产出/收到了什么
                    previous = next(
                        (done for done in range(index - 1, -1, -1) if step["actions"][done].get("disabled") is not True),
                        None,
                    )
                    if previous is not None and str(previous) not in action_results:
                        action_results[str(previous)] = _action_result(step["actions"][previous], context)
                    paused_here, waited_ms = self._debug_checkpoint(
                        session, run_id, step, context, action_index=index, results=action_results,
                    )
                    if paused_here:
                        # 调试暂停等多久都不占测试项时限，也不算进落库的耗时
                        paused_ms += waited_ms
                        if timing is not None:
                            timing["paused_ms"] += waited_ms
            elapsed_ms = (time.monotonic() - started) * 1000 - paused_ms
            remaining_ms = int(step["timeout_ms"]) - elapsed_ms
            if remaining_ms <= 0:
                raise StepFailure(
                    f"测试项超过 {step['timeout_ms']} ms 超时限制",
                    actual=last_value,
                    expected=last_expected,
                    assertions=assertions,
                )
            action_type = action["type"]
            if action_type == "sleep":
                duration_ms = int(action["duration_ms"])
                if duration_ms > remaining_ms:
                    # sleep 不得超出测试项时限：睡到时限即按超时失败
                    _sleep(remaining_ms / 1000, cancel, abort)
                    raise StepFailure(
                        f"测试项超过 {step['timeout_ms']} ms 超时限制（sleep {duration_ms} ms）",
                        actual=last_value,
                        expected=last_expected,
                        assertions=assertions,
                    )
                _sleep(duration_ms / 1000, cancel, abort)
                continue
            if action_type in {"confirm", "input", "camera_view", "manual_jog"}:
                if action_type == "input" and action.get("optional_if_set") is True:
                    # 可选人工输入：前序动作已经算出/读到变量值时直接用，不再弹窗（如 SN 自动提取失败才人工补录）
                    variable = str(action.get("variable", ""))
                    existing = context.get(variable)
                    if existing is not None and existing != "":
                        last_value = existing
                        last_expected = None
                        context["last_response"] = existing
                        output.append({
                            "label": f"{variable}（已有值，跳过弹窗）"[:64],
                            "value": existing,
                            "attempt": attempt,
                        })
                        continue
                # 人工交互：登记弹窗 → 阻塞等员工确认/输入/看画面确认。等待时长不占测试项时限（从预算里扣除），
                # 同时经 timing 累计给调用方，从落库的测试项耗时里扣除
                extra: dict[str, Any] | None = None
                if action_type == "camera_view":
                    # 摄像头实时画面：解析设备地址随交互描述带给前端弹窗（失败不拦截测试项，前端提示人工目视）。
                    # 串口传输时可能要 UDP 发现最多 3 秒，这段等待不计入测试项超时预算
                    camera_started = time.monotonic()
                    extra = self._camera_target(action, str(step.get("comm") or step["protocol"]), context)
                    if action.get("inspect"):
                        # 实时画面弹窗用当前已拉取的帧调终端本地分析接口算算法建议，不额外连摄像头抢占拉流
                        rendered_inspect = render_template(action["inspect"], context)
                        if rendered_inspect:
                            extra["inspect"] = rendered_inspect
                    paused_ms += int((time.monotonic() - camera_started) * 1000)
                jog_handler: Callable[[str, dict[str, Any]], Any] | None = None
                if action_type == "manual_jog":
                    axes_cfg = list(action.get("axes") or ["X", "Y", "Z"])
                    grating_comm = str(action.get("grating_comm") or "").strip()
                    grating_axis = str(action.get("grating_axis") or "X").strip().upper() or "X"
                    extra = {
                        "axes": axes_cfg,
                        "step": float(action.get("step") or 1),
                        "feed": float(action.get("feed") or 600),
                        "grating_axis": grating_axis,
                    }
                    if grating_comm:
                        extra["grating_comm"] = grating_comm
                    jog_comm = str(action.get("comm") or step.get("comm") or "carvera")

                    def jog_handler(
                        command: str, jparams: dict[str, Any],
                        _cn: str = jog_comm, _ax: list[str] = axes_cfg, _gc: str = grating_comm,
                        _gax: str = grating_axis,
                    ) -> Any:
                        proto = self._protocol(_cn, protocols, context)
                        gproto = self._protocol(_gc, protocols, context) if _gc else None
                        if _gax == "X":
                            return self._run_manual_jog_command(proto, command, jparams or {}, _ax, grating_protocol=gproto)
                        return self._run_manual_jog_command(
                            proto, command, jparams or {}, _ax, grating_protocol=gproto, grating_axis=_gax,
                        )

                    jog_handler._jog_protocol_getter = (  # type: ignore[attr-defined]
                        lambda _cn=jog_comm: self._protocol(_cn, protocols, context)
                    )

                # manual_jog 面板自身经 /jog 轮询机器状态（且忙时读缓存快照），不再并发跑后台 ? + diagnose 诊断轮询，
                # 与设备控制 manual_session 的单轮询所有者原则一致，避免多路轮询争抢设备串口/USB 通道
                diag_reader = (
                    self._diagnostics_reader(step, protocols, context)
                    if action_type not in ("camera_view", "manual_jog") else None
                )
                value, waited_ms = self._wait_interaction(
                    action, context, item_path, output, attempt, cancel, timing, extra,
                    diag_reader,
                    diagnostic_params=self._diagnostic_param_keys(step),
                    jog_handler=jog_handler,
                )
                paused_ms += waited_ms
                if action_type == "input":
                    # 输入的数值就是这一项的“实测值”（报告里能对照仪表读数）；
                    # confirm/camera_view 只是暂停，不改变任何变量与最后值
                    last_value = value
                    last_expected = None
                    context["last_response"] = value
                if action_type == "camera_view" and action.get("save_snapshot", True):
                    # 员工点确认后顺手抓一帧留存（不改变 camera_view 的人工判定语义、不改 last_value）。
                    # 用模块级抓图函数而非 self._protocol(...)，避免为抓图额外建立/占用串口连接。
                    from .protocols import capture_camera_snapshot

                    snap_started = time.monotonic()
                    try:
                        sn_tail = re.sub(r"[^0-9A-Za-z]", "", str(context.get("sn") or ""))[-7:] or "nosn"
                        item_stem = re.sub(
                            r'[<>:"/\\|?*\x00-\x1f]', "_", str(item_path or step.get("id") or "camera")
                        ).strip(". ")[-40:] or "camera"
                        raw_filename = action.get("filename")
                        if isinstance(raw_filename, str) and raw_filename.strip():
                            filename = str(render_template(raw_filename, context) or "").strip()
                        else:
                            same_item_cams = sum(
                                1 for item in (step.get("actions") or [])
                                if isinstance(item, dict) and item.get("type") == "camera_view"
                                and item.get("save_snapshot", True) and item.get("disabled") is not True
                            )
                            suffix = f"_v{index + 1}" if same_item_cams > 1 else ""
                            filename = f"{sn_tail}_{item_stem}{suffix}"
                        snap_params: dict[str, Any] = {
                            "filename": filename,
                            "open_file": False,
                            "timeout_ms": min(8000, max(500, int(action.get("snapshot_timeout_ms") or 8000))),
                        }
                        if extra and extra.get("host"):
                            snap_params["host"] = extra["host"]
                        if extra and extra.get("port"):
                            snap_params["port"] = extra["port"]
                        if action.get("save_dir"):
                            snap_params["save_dir"] = str(action["save_dir"])
                        if action.get("inspect"):
                            snap_params["inspect"] = render_template(action["inspect"], context)
                            snap_params["inspect_annotate"] = bool(action.get("inspect_annotate", True))
                        if isinstance(action.get("overrides"), dict):
                            snap_params["inspect_overrides"] = render_template(action["overrides"], context)
                        is_sim_snap = (extra or {}).get("mode") == "simulator"
                        try:
                            max_retries = max(0, min(5, int(action.get("snapshot_retries", 2))))
                        except (TypeError, ValueError):
                            max_retries = 2
                        try:
                            settle_ms = max(0, min(3000, int(action.get("snapshot_settle_ms", 400))))
                        except (TypeError, ValueError):
                            settle_ms = 400
                        if not is_sim_snap and settle_ms:
                            # 前端确认前已关闭弹窗实时流，再等一小段让设备摄像头服务端释放上一个观众会话
                            _sleep(settle_ms / 1000, cancel, abort)
                        for snap_try in range(max_retries + 1):
                            try:
                                snap = capture_camera_snapshot(snap_params, is_simulator=is_sim_snap)
                            except (RunAborted, RunCancelled, DebugAborted):
                                raise
                            except Exception as exc:  # noqa: BLE001 - 抓图只作留档上传，失败不影响测试项判定
                                log_exception()
                                # TCP 还没连上多是电脑不在摄像头热点/网络不通，重试无意义；已连上后的握手/取流失败
                                # 多是弹窗会话切换抢占，关闭本次连接后短退避重抓通常即可恢复。
                                cause = getattr(exc, "__cause__", None)
                                stage = getattr(exc, "stage", None) or getattr(cause, "stage", None)
                                connect_failed = stage == "connect"
                                if snap_try >= max_retries or connect_failed:
                                    output.append({
                                        "label": "自动抓图",
                                        "value": f"自动抓帧未保存（不影响人工判定）：{exc}"[:200],
                                        "attempt": attempt,
                                    })
                                    break
                                _sleep(0.8, cancel, abort)
                                continue
                            output.append({
                                "label": "自动抓图",
                                "value": f"{snap['filename']}（{snap['width']}x{snap['height']}，{snap['bytes']} 字节）",
                                "attempt": attempt,
                                "snapshot": {
                                    "path": snap["path"], "filename": snap["filename"], "bytes": snap["bytes"],
                                },
                            })
                            _append_inspection_print(output, snap, attempt)
                            break
                    except (RunAborted, RunCancelled, DebugAborted):
                        raise
                    except Exception as exc:  # noqa: BLE001 - 参数解析等意外失败也不改变人工判定
                        log_exception()
                        output.append({
                            "label": "自动抓图", "value": f"自动抓帧未保存（不影响人工判定）：{exc}"[:200],
                            "attempt": attempt,
                        })
                    finally:
                        snap_ms = round((time.monotonic() - snap_started) * 1000)
                        paused_ms += snap_ms
                        if timing is not None:
                            timing["paused_ms"] = timing.get("paused_ms", 0) + snap_ms
                if action.get("send_data"):
                    # 配了下发命令：把员工输入（${变量}）填进模板，经本测试项的通讯项下发。
                    # 下发格式/编码规则与「仅发送」动作一致（_send_plan 读 data 字段，这里把 send_data 映射过去）
                    protocol = self._protocol(str(action.get("comm") or step.get("comm") or step["protocol"]), protocols, context)
                    data, encoding, options = _send_plan({**action, "data": action["send_data"]}, context)
                    _io_call(lambda: protocol.send(data, encoding, {**options, **_can_ids(action)}))
                continue
            if action_type == "foreach":
                if loop_depth >= 2:
                    raise StepFailure("foreach 嵌套层数超过上限（最多 1 层嵌套）", assertions=assertions)
                raw_items = render_template(action.get("items"), context)
                if isinstance(raw_items, str):
                    parts = [p.strip() for p in raw_items.replace("，", ",").split(",") if p.strip()]
                    items_list: list[Any] = []
                    for part in parts:
                        if _FLOAT_TEXT.fullmatch(part):
                            items_list.append(float(part) if any(c in part for c in ".eE") else int(part))
                        else:
                            items_list.append(part)
                elif isinstance(raw_items, (list, tuple)):
                    items_list = list(raw_items)
                else:
                    raise StepFailure(
                        f"foreach 的 items 必须是数组或逗号分隔列表，当前为 {type(raw_items).__name__}",
                        assertions=assertions,
                    )
                if not items_list or len(items_list) > 500:
                    raise StepFailure(f"foreach 单次循环元素数必须在 1~500 之间（当前 {len(items_list)}）", assertions=assertions)
                var_name = str(action.get("variable") or "item")
                index_var = str(action.get("index_var") or "").strip()
                sub_step = {
                    **step,
                    "actions": list(action.get("actions") or []),
                    "timeout_ms": max(1, int(remaining_ms)),
                    "retries": 0,
                }
                for item_idx, item_val in enumerate(items_list):
                    if not ignore_controls:
                        if abort is not None:
                            abort()
                        if cancel is not None and cancel():
                            raise RunCancelled("执行已被停止")
                    context[var_name] = item_val
                    if index_var:
                        context[index_var] = item_idx
                    try:
                        sub_actual, sub_expected, sub_assertions = self._execute_actions_inner(
                            sub_step, context, protocols, flashers, on_progress, item_path, output,
                            attempt, cancel=cancel, timing=timing, abort=abort,
                            debug_skip_first=True, ignore_controls=ignore_controls,
                            loop_depth=loop_depth + 1,
                        )
                    except StepFailure as exc:
                        raise StepFailure(
                            f"循环第 {item_idx + 1}/{len(items_list)} 项（{var_name}={item_val}）失败：{exc}",
                            actual=exc.actual, expected=exc.expected, assertions=exc.assertions or assertions,
                        ) from exc
                    last_value, last_expected = sub_actual, sub_expected
                    if sub_actual is not None:
                        context["last_response"] = sub_actual
                    if len(sub_assertions) <= 64 and len(assertions) < 512:
                        assertions.extend(sub_assertions)
                continue
            if action_type == "set":
                value = render_template(action.get("value"), context)
                if action.get("append") is True:
                    var_name = str(action["variable"])
                    existing = context.get(var_name)
                    if existing is None:
                        context[var_name] = [value]
                    elif isinstance(existing, list):
                        existing.append(value)
                    else:
                        raise StepFailure(f"set 追加失败：变量 {var_name} 已有值但不是数组", assertions=assertions)
                else:
                    context[action["variable"]] = value
                continue
            if action_type == "calc":
                # 计算表达式：把 ${变量} 渲染成数值后按白名单算式求值，结果写进变量供断言/后续动作使用
                context[action["variable"]] = _calc_value(action, context, assertions)
                continue
            if action_type == "print":
                # 打印变量：不改变任何判定，只把变量当前的值记到测试项和调试面板
                output.append({
                    "label": str(action.get("label") or action.get("value") or "")[:64],
                    "value": _resolve_print(action, context),
                    "attempt": attempt,
                })
                continue
            if action_type == "extract":
                # 文本提数：从应答文本里按正则取出数值（或文本）存进变量；取不到按测试项失败处理（或存 default）
                context[action["variable"]] = _extract_value(action, context, assertions)
                continue
            if action_type == "probe_alloc":
                # 探针地址分配：按 SN 的 R 后 7 位（批次非零位 + 序列去一零）推导 5 位候选，台账防撞号不共用。
                # 只有 SN 为空才存空串不拦测试项，由流程断言提示先扫 SN
                result = _probe_alloc_value(self.db, action, context)
                context[action["variable"]] = result["value"]
                last_value = result["value"]
                last_expected = None
                context["last_response"] = result
                if action.get("save_as"):
                    context[action["save_as"]] = result
                continue
            if action_type == "read_signals":
                # 读取设备信号：按来源分组查询一次（status/diagnose/自定义指令），结果并入 signals 命名空间
                comm_name = str(action.get("comm") or step.get("comm") or step["protocol"])
                protocol = self._protocol(comm_name, protocols, context)
                protocol_type, comm_config = self._comm_config(comm_name)
                try:
                    values = _io_call(lambda: read_signals(
                        protocol, protocol_type, comm_config, action["signals"],
                        max(1, int(remaining_ms)),
                    ))
                except SignalError as exc:
                    raise StepFailure(
                        f"读取设备信号失败：{exc}",
                        actual=last_value,
                        expected=last_expected,
                        assertions=assertions,
                    ) from exc
                signals = context.get("signals")
                if not isinstance(signals, dict):
                    signals = {}
                    context["signals"] = signals
                signals.update(values)
                last_value = dict(values)
                last_expected = None
                context["last_response"] = last_value
                continue
            if action_type == "flash":
                result = self._execute_flash(
                    action, step, context, flashers if flashers is not None else {}, on_progress, item_path,
                    max(1, int(remaining_ms)),
                )
                last_value = result["message"]
                last_expected = None
                context["last_response"] = result
                if action.get("save_as"):
                    context[action["save_as"]] = result
                continue
            if action_type == "ble_provision":
                # 蓝牙配网：与烧录同类（自带链路的设备侧动作），不占用本测试项的通讯项
                result = self._execute_ble_provision(
                    action, step, context, max(1, int(remaining_ms)),
                )
                last_value = result["message"]
                last_expected = None
                context["last_response"] = result
                if action.get("save_as"):
                    context[action["save_as"]] = result
                continue

            # 通讯项：动作自带 comm 优先，其次测试项 comm，最后用该协议的内置项
            protocol = self._protocol(str(action.get("comm") or step.get("comm") or step["protocol"]), protocols, context)
            if action_type == "request":
                data, encoding, options = _send_plan(action, context)
                # 请求超时取“测试项剩余预算”，避免单动作耗尽整个测试项时限
                try:
                    last_value = _finish_receive(
                        action,
                        _io_call(lambda: protocol.request(
                            data, encoding, max(1, int(remaining_ms)),
                            {**options, **_receive_options(action), **_can_ids(action)},
                        )),
                    )
                except StepFailure as exc:
                    if exc.actual is not None:
                        last_value = exc.actual
                    raise
                last_expected = None
                context["last_response"] = last_value
                if action.get("save_as"):
                    context[action["save_as"]] = last_value
            elif action_type == "send":
                data, encoding, options = _send_plan(action, context)
                _io_call(lambda: protocol.send(data, encoding, {**options, **_can_ids(action)}))
            elif action_type == "receive":
                try:
                    # 接收超时不得超出测试项剩余预算：慢动作作为最后一步时没有下一次检查，
                    # 必须在这里收口（动作自身配了更短的超时就用更短的）
                    last_value = _finish_receive(
                        action,
                        _io_call(lambda: protocol.receive(
                            min(int(action.get("timeout_ms", 1000)), max(1, int(remaining_ms))),
                            int(action.get("size", 4096)),
                            {**_receive_options(action), **_can_ids(action)},
                        )),
                    )
                except StepFailure as exc:
                    if exc.actual is not None:
                        last_value = exc.actual
                    raise
                last_expected = None
                context["last_response"] = last_value
                context[action["save_as"]] = last_value
            elif action_type == "execute":
                params = render_template(action.get("params", {}), context)
                if isinstance(params, dict):
                    # 测试项剩余时限也是设备操作的上限：Carvera 操作没配 timeout_ms 时会用通讯项
                    # 配置超时（现场可长达 13 分钟，如 M490/M495 等长动作），设备掉线/无响应时
                    # 会把一个 15 秒的测试项拖穿；显式配了更短的超时则保留更短的。
                    requested = params.get("timeout_ms")
                    if requested in (None, ""):
                        params = {**params, "timeout_ms": max(1, int(remaining_ms))}
                    else:
                        try:
                            requested_ms = int(float(requested))
                        except (TypeError, ValueError):
                            requested_ms = None
                        if requested_ms is not None and requested_ms > remaining_ms:
                            params = {**params, "timeout_ms": max(1, int(remaining_ms))}
                operation = str(action["operation"])
                # 测试项的库内标识要用 item_path：新一代（v2）流程的测试项按节点路径（root/xxx）落库，
                # v1 才是步骤 id——拿步骤 id 去写，v2 下一行都匹配不上，进度落不到正在执行的测试项上
                reporter = self._device_progress_reporter(protocol, operation, run_id, item_path or step.get("id"))
                try:
                    last_value = _io_call(lambda: protocol.execute(operation, params))
                finally:
                    if reporter is not None:
                        protocol.set_progress_reporter(None)
                last_expected = None
                context["last_response"] = last_value
                if action.get("save_as"):
                    context[action["save_as"]] = last_value
                if isinstance(last_value, dict):
                    _append_inspection_print(output, last_value, attempt)
            elif action_type == "assert":
                actual = resolve_value(action["actual"], context)
                expected = resolve_value(action.get("expected"), context)
                last_value = actual
                last_expected = expected
                try:
                    passed = _assert(actual, action["operator"], expected)
                except (TypeError, ValueError, IndexError, OverflowError) as exc:
                    raise StepFailure(
                        f"断言数据无法比较：{exc}",
                        actual=actual,
                        expected=expected,
                        assertions=assertions,
                    ) from exc
                detail = {
                    "actual": actual,
                    "operator": action["operator"],
                    "expected": expected,
                    "passed": passed,
                }
                if action.get("label"):
                    detail["label"] = str(action["label"])[:120]
                if action.get("message"):
                    detail["message"] = str(action["message"])[:300]
                if isinstance(action.get("actual"), str):
                    detail["expr"] = str(action["actual"])[:80]
                assertions.append(detail)
                if not passed:
                    message = action.get("message") or f"断言失败：实际 {_text(actual)!r}，期望 {action['operator']} {_text(expected)!r}"
                    raise StepFailure(message, actual=actual, expected=expected, assertions=assertions)
        # 收尾前再核对一次预算：慢动作（receive/execute 等受驱动自身超时约束的）作为最后一步时，
        # 循环顶部的检查轮不到它，超时必须在这里判出来，否则测试项会以 PASS 超出配置时限
        # （人工交互的等待不计入，见循环里的 paused_ms）
        if not ignore_controls and (time.monotonic() - started) * 1000 - paused_ms > int(step["timeout_ms"]):
            raise StepFailure(
                f"测试项超过 {step['timeout_ms']} ms 超时限制",
                actual=last_value,
                expected=last_expected,
                assertions=assertions,
            )
        return last_value, last_expected, assertions

    def _flash_progress(self, run_id: str, item_id: str) -> Any:
        """生成烧录进度回调：把百分比与阶段消息写到测试项 message，前端轮询可见。"""
        def report(percent: int, message: str) -> None:
            """把烧录进度写入测试项 message 字段，前端轮询可见。"""
            self.db.execute(
                "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                (f"烧录 {percent}%：{message}", run_id, item_id),
            )

        return report

    #: 会主动上报进度的设备操作 → 测试项 message 的前缀（标签里不能有空格，前端按「<标签> <百分比>%：」切分）。
    #: 与烧录的「烧录 45%：…」同形，生产页按这个格式给正在执行的测试项画进度条
    PROGRESS_OPERATION_LABELS = {
        "firmware_upgrade": "机器升级",
        "upload_tfcard_bundle": "TF卡整包上传",
        "upload_file": "SD卡文件上传",
    }

    def _device_progress_reporter(self, protocol: Any, operation: str, run_id: str, item_id: Any) -> Any:
        """给会报进度的设备操作（机器固件升级、SD 卡文件上传）生成进度回调：写进测试项 message。

        与烧录回调同一个通道（前端轮询测试项 message）。操作不上报进度、协议没有进度通道、
        或不在整场运行里（没有 run_id）时返回 None，调用方就不必摘回调。
        """
        label = self.PROGRESS_OPERATION_LABELS.get(operation)
        set_reporter = getattr(protocol, "set_progress_reporter", None)
        if not label or set_reporter is None or not run_id:
            return None

        def report(percent: int, message: str) -> None:
            self.db.execute(
                "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                (f"{label} {percent}%：{message}", run_id, item_id),
            )

        set_reporter(report)
        return report

    def _run_safely(self, run_id: str) -> None:
        """运行外壳：兜底捕获一切异常（运行标记失败），最后统一生成报告并按需上传 MES。"""
        protocols: dict[str, BaseProtocol] = {}
        flashers: dict[str, Any] = {}
        try:
            self._execute_run(run_id, protocols, flashers)
        except RunAborted as exc:
            # 操作员终止了测试（人工弹窗上的「终止测试」或生产执行台「停止测试」按钮）：不是程序
            # 异常，按“人为终止”落库——正在执行的测试项记终止，后面没轮到的项注明未执行；运行带 error，整体判 FAIL。
            # 若终止发生在失败询问弹窗上，该项保留触发弹窗的原始失败原因并注明操作员终止。
            now = utc_now()
            failure_item_id = str(getattr(exc, "item_id", "") or "")
            failure_message = str(getattr(exc, "failure_message", "") or "")
            preserved = bool(failure_item_id and failure_message)
            sql = (
                "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                "WHERE run_id = ? AND status = 'RUNNING' AND skipped = 0"
            )
            if preserved:
                self.db.execute(sql + " AND item_id != ?", ("操作员终止测试", now, run_id, failure_item_id))
                self.db.execute(
                    "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                    "WHERE run_id = ? AND item_id = ? AND status = 'RUNNING' AND skipped = 0",
                    (f"{failure_message}（操作员终止测试）", now, run_id, failure_item_id),
                )
            else:
                self.db.execute(sql, ("操作员终止测试", now, run_id))
            self.db.execute(
                "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                "WHERE run_id = ? AND status = 'PENDING' AND skipped = 0",
                ("操作员终止测试，本项未执行", now, run_id),
            )
            # v2 控制流：终止时还开着的控制节点（并行/循环/子任务）记为中断
            self.db.execute(
                "UPDATE control_events SET status = 'INTERRUPTED', finished_at = ? WHERE run_id = ? AND status = 'RUNNING'",
                (now, run_id),
            )
            self.db.execute(
                "UPDATE test_runs SET error = ? WHERE id = ?",
                ("操作员终止了测试", run_id),
            )
        except DebugAborted:
            # 单步调试被手动中止（测试项边界或动作中途）：正在执行的项按中止落库，
            # 后面没轮到的项注明未执行；调试运行不生成报告、不计复测，整体不用报告状态
            now = utc_now()
            self.db.execute(
                "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                "WHERE run_id = ? AND status = 'RUNNING' AND skipped = 0",
                ("调试已手动中止（当前测试项被立即停止）", now, run_id),
            )
            self.db.execute(
                "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                "WHERE run_id = ? AND status = 'PENDING' AND skipped = 0",
                ("调试中止，本项未执行", now, run_id),
            )
            self.db.execute(
                "UPDATE control_events SET status = 'INTERRUPTED', finished_at = ? WHERE run_id = ? AND status = 'RUNNING'",
                (now, run_id),
            )
            self.db.execute(
                "UPDATE test_runs SET error = ? WHERE id = ?",
                ("调试已手动中止", run_id),
            )
        except Exception as exc:
            now = utc_now()
            self.db.execute(
                "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                "WHERE run_id = ? AND status IN ('PENDING', 'RUNNING') AND skipped = 0",
                (f"测试执行异常：{exc}", now, run_id),
            )
            self.db.execute(
                "UPDATE test_runs SET error = ? WHERE id = ?",
                (str(exc), run_id),
            )
        finally:
            session = self.debug_sessions.pop(run_id, None)
            # 本次运行是否被操作员终止 / 调试中止：要在清终止标记之前取（收尾屏障据此决定能否升级急停）
            operator_stopped = run_id in self.aborted_runs or (session is not None and bool(session.aborted))
            if session is not None:
                # 调试结束：保留最终的变量快照与打印输出，弹窗在运行结束后仍可查看
                self._remember_debug(run_id, session)
            # 兜底清掉该运行的人工交互登记（正常路径 worker 的 finally 已清，防异常退出留幽灵弹窗）
            self._clear_interactions(run_id)
            # 关闭本次运行打开的所有硬件连接（正常/异常路径都要释放），并摘除协议登记
            with self._run_protocols_lock:
                self._run_protocols.pop(run_id, None)
            # 流程级运行收尾（finish_actions）：关连接之前把该关的输出关掉；操作员终止 / 调试中止时收尾屏障可升级急停
            self._run_finish_actions(run_id, protocols, hard=operator_stopped)
            for protocol in protocols.values():
                try:
                    protocol.close()
                except Exception:
                    pass
            for flasher in flashers.values():
                try:
                    flasher.close()
                except Exception:
                    pass
        try:
            report_id = self._finalize(run_id)
        except Exception:
            log_exception()
            self.db.execute(
                "UPDATE test_runs SET status = 'FAIL', error = ?, finished_at = ? WHERE id = ?",
                ("报告生成失败，请联系管理员", utc_now(), run_id),
            )
        else:
            report_row = (
                self.db.one("SELECT report_kind FROM reports WHERE id = ?", (report_id,))
                if report_id else None
            )
            report_kind = (report_row["report_kind"] if report_row else "") or "FULL"
            if report_kind not in {"FULL", "CHAIN"}:
                return
            if report_id and self.db.setting("auto_upload", False):
                # 上传投递给独立线程：执行器立刻空出来跑下一台，MES 慢/超时不阻塞产线
                self._submit_background(self.upload_pool, self._upload_report, report_id)
            if report_id and self.db.setting("report_save_dir", ""):
                # 本地报告归档（合格与不合格都保存）同样投递给独立线程：目录在网络盘上也不能拖住下一台
                self._submit_background(self.archive_pool, self._save_report_local, report_id)
        finally:
            # 运行彻底结束（报告与 MES 上传都处理完）：通知外部释放本次运行占用的串口/设备
            if self.on_finished is not None:
                try:
                    self.on_finished(run_id)
                except Exception:
                    log_exception()

    def _submit_background(self, pool: Any, func: Any, *args: Any) -> None:
        """往收尾用的后台线程池投递任务；执行器/服务已关闭时投递会 RuntimeError——
        此时报告已落库，放弃这份后台工作（MES 上传 / 本地归档）不影响运行结果。"""
        try:
            pool.submit(func, *args)
        except Exception:
            log_exception()

    def _upload_report(self, report_id: str) -> None:
        """后台自动上传一份报告到 MES：失败只保留 FAILED 状态，可在报告中心重试。"""
        from .mes import MESUploader

        try:
            MESUploader(self.db).upload(report_id)
        except Exception:
            # 自动上传失败不阻塞测试流程：报告已保留 FAILED 状态，可在报告中心重试
            log_exception()

    def _save_report_local(self, report_id: str) -> None:
        """测试结束自动把报告存成本地 PDF 文件（report_save_dir 设置的目录）：失败只记日志。"""
        try:
            save_report_local(self.db, report_id)
        except Exception:
            # 归档失败不影响测试与报告：目录不可写（网络盘掉线等）时下一台继续尝试
            log_exception()

    def _execute_run(self, run_id: str, protocols: dict[str, BaseProtocol], flashers: dict[str, Any]) -> None:
        """执行入口包装：任何未在动作内消化的在途中断（如失败询问/询问继续弹窗里的诊断刷新）都转为标准中止异常。"""
        try:
            self._execute_run_inner(run_id, protocols, flashers)
        except CommandInterrupted:
            session = self.debug_sessions.get(run_id)
            try:
                self._run_abort_guard(run_id, session)()  # 按已置标志抛 DebugAborted 或 RunAborted
            except (DebugAborted, RunAborted):
                raise
            raise DebugAborted("调试已手动中止") if session is not None else RunAborted("操作员终止了测试")

    def _execute_run_inner(self, run_id: str, protocols: dict[str, BaseProtocol], flashers: dict[str, Any]) -> None:
        """执行一次运行：v2 控制流交 ControlFlowRunner；v1 逐步骤执行并处理重试/失败策略。"""
        run = self.db.one("SELECT * FROM test_runs WHERE id = ?", (run_id,))
        if run is None or run["status"] != "RUNNING":
            return
        script = json.loads(run["script_snapshot_json"])
        partial_filter = scope_filter_for_run(run)
        if script.get("schema_version") == 2:
            from .control_flow import ControlFlowRunner

            ControlFlowRunner(self, run, script, protocols, flashers).execute()
            session = self.debug_sessions.get(run_id)
            if partial_filter is not None:
                executed_count = self.db.one(
                    "SELECT COUNT(*) AS count FROM test_items "
                    "WHERE run_id = ? AND skipped = 0 AND status IN ('PASS', 'FAIL')",
                    (run_id,),
                )["count"]
                if int(executed_count or 0) == 0:
                    self.db.execute(
                        "UPDATE test_runs SET error = ? WHERE id = ?",
                        ("本次补测目标未执行（可能位于未走到的条件分支或循环未触发）", run_id),
                    )
            if session is not None and session.start_mode in {"only", "from"} and not session.target_done:
                # 目标藏在未走到的条件分支/未被调用的子流程里：让人知道这次什么都没测
                self.db.execute(
                    "UPDATE test_runs SET error = ? WHERE id = ?",
                    ("调试目标测试项没有执行（前置条件未满足或目标位于未走到的分支）", run_id),
                )
            return
        context: dict[str, Any] = {
            **script.get("variables", {}),
            "sn": run["sn"],
            "station": run["station"],
            "operator": run["operator"],
            "run_id": run_id,
            "product_model": run["product_model"],
        }
        if partial_filter is not None:
            inject_inherited_context(context, scope_from_run(run))
        ask_on_fail = bool(run["ask_on_fail"])
        session = self.debug_sessions.get(run_id)
        debug_mode = session.start_mode if session is not None else None
        target_index: int | None = None
        if session is not None and debug_mode in {"only", "from"}:
            target_index = next(
                (index for index, step in enumerate(script["steps"]) if step["id"] == session.target), None
            )
            if target_index is None:
                raise RuntimeError(f"调试目标测试项 {session.target} 不在流程里")
        only_done = False
        stop_remaining = False
        # 中止检查：操作员终止（弹窗点终止）与调试中止，在动作边界、sleep 分段和测试项边界立即生效
        abort_guard = self._run_abort_guard(run_id, session)
        for index, step in enumerate(script["steps"]):
            abort_guard()
            if partial_filter is not None and not partial_filter.should_run(step["id"], step["id"]):
                continue
            if session is not None and debug_mode == "only" and (only_done or step["id"] != session.target):
                self._mark_debug_skipped(run_id, step, "未执行（调试：只执行选中的测试项）")
                continue
            if session is not None and debug_mode == "from" and target_index is not None and index < target_index:
                self._mark_debug_skipped(run_id, step, "未执行（调试：从选中的步骤开始执行）")
                continue
            if step.get("disabled"):
                # 流程里屏蔽的测试项：不执行任何动作，也不因前序失败被标成失败，报告里显示 SKIP；
                # 调试的 only/from 选中了它时明确告诉人“这一项被屏蔽了”（与 v2 控制流同样的判定顺序）
                self._register_skipped(
                    run_id, step["id"], step["id"], step["id"], step["name"], index,
                )
                if session is not None and step["id"] == session.target:
                    session.target_done = True
                    if debug_mode == "only":
                        only_done = True
                        self.db.execute(
                            "UPDATE test_runs SET error = ? WHERE id = ?",
                            ("调试目标测试项已屏蔽，未执行（在流程编排里取消屏蔽后再调试）", run_id),
                        )
                continue
            if stop_remaining:
                # on_fail=stop 的失败项之后的所有步骤标记为未执行
                self.db.execute(
                    "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? WHERE run_id = ? AND item_id = ?",
                    ("前序测试失败，本项未执行", utc_now(), run_id, step["id"]),
                )
                continue

            self.db.execute(
                "UPDATE test_runs SET current_item = ? WHERE id = ?",
                (step["id"], run_id),
            )
            if session is not None and session.pausable:
                # 调试检查点：命中断点或单步模式时在此暂停，等待继续/单步/中止命令
                entered, _ = self._debug_checkpoint(session, run_id, step, context)
            else:
                entered = False
            # 计时从调试暂停结束、测试项真正开始执行算起：暂停等待的时间不计入耗时
            item_started = utc_now()
            monotonic_start = time.monotonic()
            self.db.execute(
                "UPDATE test_items SET status = 'RUNNING', started_at = ?, message = ? WHERE run_id = ? AND item_id = ?",
                (item_started, "正在测试", run_id, step["id"]),
            )
            final_status = "FAIL"
            final_message = "测试失败"
            actual: Any = None
            expected: Any = None
            assertions: list[dict[str, Any]] = []
            # 本测试项全部尝试的打印输出（重试时逐次累计，带第几次尝试）
            item_prints: list[dict[str, Any]] = []
            # 人工交互（confirm/input）等待耗时：动作执行累计，落库耗时里扣除
            timing = {"paused_ms": 0}
            max_attempts = int(step["retries"]) + 1
            attempts = 0
            attempt = 0
            # 操作员在失败弹窗选了「继续后续测试」：覆盖本项的 on_fail=stop
            force_continue = False
            # 后面还有没屏蔽的测试项时才值得询问是否继续
            has_remaining = any(not later.get("disabled") for later in script["steps"][index + 1:])
            while True:
                attempt += 1
                attempts = attempt
                # 每次尝试重新开始记录结果：上一次尝试的实测值/断言明细不能残留到本次失败里
                actual, expected, assertions = None, None, []
                # 本次尝试的动作是否全部执行完（通过）：没通过时收尾清理前要先过收尾屏障
                attempt_ok = False
                try:
                    try:
                        actual, expected, assertions = self._execute_actions(
                            step, context, protocols, flashers, self._flash_progress(run_id, step["id"]), step["id"],
                            prints=item_prints, attempt=attempt, timing=timing, abort=abort_guard,
                            debug_skip_first=entered and attempt == 1,
                        )
                        attempt_ok = True
                        final_status = "PASS"
                        final_message = "测试通过"
                        break
                    finally:
                        # 收尾清理在每次尝试的 finally 里执行：通过/失败/重测/终止/超时都会先清理再离开或进入 except；
                        # 没通过的尝试先等设备把在执行的指令做完（操作员终止时等不到可升级急停）再清理
                        self._run_cleanup_actions(
                            step, context, protocols, flashers, step["id"], item_prints, attempt,
                            settle=not attempt_ok, run_id=run_id,
                        )
                except OperatorRetry:
                    # 操作员在弹窗点了「重新测试此测试项」：当前尝试按失败收场，整项从头重跑。
                    # 不占自动重试预算（由人判断何时成功），重测次数随 attempts 落库可追溯
                    final_message = f"第 {attempt} 次人工确认失败，重新测试"
                    self.db.execute(
                        "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                        (final_message, run_id, step["id"]),
                    )
                except (StepFailure, ProtocolError, OSError, ValueError) as exc:
                    if isinstance(exc, StepFailure):
                        actual = exc.actual
                        expected = exc.expected
                        assertions = exc.assertions
                    final_message = str(exc)
                    if step.get("retry_ask"):
                        # 失败后询问操作员是否重测（弹窗）：重测=整项从头重跑（次数不限，操作员
                        # 就是重试控制器）；继续后续测试=本项记失败、后续照测；不重测=按失败收场
                        # 走 on_fail。此模式不再自动重试——每次失败都问人，retries 预算不参与判定
                        choice = self._ask_retry(
                            run_id, step, final_message, abort_guard, None,
                            self._diagnostics_reader(step, protocols, context),
                        )
                        if choice == "retry":
                            continue  # 操作员选重测：attempt+1 整项重跑，次数进 attempts 落库
                        if choice == "continue":
                            force_continue = True  # 操作员选继续后续测试：覆盖 on_fail=stop
                        break  # 操作员选不重测/继续：按失败落库
                    if attempt < max_attempts:
                        self.db.execute(
                            "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                            (f"第 {attempt} 次失败，正在重试", run_id, step["id"]),
                        )
                    else:
                        # 自动重试预算用完仍失败：生产执行台发起且本项 on_fail=stop 时，弹窗问是否继续后续测试
                        if ask_on_fail and step.get("on_fail", "stop") == "stop" and has_remaining:
                            if self._ask_continue(
                                run_id, step, final_message, abort_guard, None,
                                self._diagnostics_reader(step, protocols, context),
                            ):
                                force_continue = True
                        break  # 自动重试预算用完：按最后一次失败落库
            self._emit_item_charts(step, context, item_prints, attempt)
            duration = round((time.monotonic() - monotonic_start) * 1000 - timing["paused_ms"])
            self.db.execute(
                "UPDATE test_items SET status = ?, expected = ?, actual = ?, message = ?, attempts = ?, "
                "details_json = ?, finished_at = ?, duration_ms = ?, prints_json = ?, context_json = ? "
                "WHERE run_id = ? AND item_id = ?",
                (
                    final_status,
                    _text(expected),
                    _text(actual),
                    final_message,
                    attempts,
                    json_dumps(assertions),
                    utc_now(),
                    max(0, duration),
                    json_dumps(item_prints),
                    json_dumps(context_snapshot(context)),
                    run_id,
                    step["id"],
                ),
            )
            if session is not None:
                # 调试：测试项执行后刷新变量快照并累计打印输出——断言失败、运行就此结束时
                # 弹窗里看到的是执行后的变量，而不是执行前的旧快照或空对象
                _record_debug_state(session, context, step["name"], item_prints)
            if session is not None and debug_mode == "only":
                # 只执行选中这一项：目标跑完（无论成败）就不再执行后面的步骤
                session.target_done = True
                only_done = True
            elif session is not None and debug_mode == "from" and step["id"] == session.target:
                session.target_done = True
            if final_status == "FAIL" and step["on_fail"] == "stop" and not force_continue:
                stop_remaining = True

    def _register_skipped(
        self,
        run_id: str,
        item_id: str,
        node_id: str,
        path: str,
        name: str,
        sequence: int,
        iteration: Any = None,
    ) -> None:
        """登记流程里屏蔽（disabled）的测试项：状态保持 PENDING、skipped=1，报告里映射为 SKIP。

        v1 的运行在开始时就预建了 PENDING 行，这里用 UPSERT 覆盖；v2 的测试项执行时才登记，
        屏蔽项也在这里补一行，报告里才能看到“这一项被屏蔽了”而不是凭空消失。
        """
        self.db.execute(
            "INSERT INTO test_items(run_id, item_id, node_id, path, iteration, item_name, sequence, "
            "status, message, skipped, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, 1, ?) "
            "ON CONFLICT(run_id, item_id) DO UPDATE SET node_id = excluded.node_id, path = excluded.path, "
            "iteration = excluded.iteration, item_name = excluded.item_name, sequence = excluded.sequence, "
            "status = 'PENDING', message = excluded.message, skipped = 1, finished_at = excluded.finished_at",
            (run_id, item_id, node_id, path, iteration, name, sequence, "已屏蔽（流程设置）", utc_now()),
        )

    def _mark_debug_skipped(self, run_id: str, step: dict[str, Any], message: str) -> None:
        """调试 only/from 模式标记不执行的测试项：保留 PENDING（库里只允许这几种状态），用 message 说明原因。"""
        self.db.execute(
            "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
            (message, run_id, step["id"]),
        )

    def _finalize(self, run_id: str) -> str:
        """收尾：汇总测试项/控制流/烧录记录生成唯一正式报告，返回报告 ID。

        整体结果判定：全部测试项通过且无执行错误、无失败/中断的控制节点才是 PASS；
        每次运行（含复测）各生成一份报告永久留档，失败报告不再删除。
        """
        report_id = self._finalize_report(run_id)
        # 事务提交之后再叫醒上传线程（提交前叫醒会扑空）：测试一结束运行包就发出去，主服务端的
        # 看板随即统计到，不用等上传线程下一轮巡检（最长 10 秒）。没启用同步时这一步什么也不做。
        try:
            from .hubsync.ingest import wake_sync

            wake_sync()
        except Exception:  # noqa: BLE001 - 同步失败不能影响报告
            log_exception()
        return report_id

    def _finalize_report(self, run_id: str) -> str:
        with self.db.transaction() as connection:
            existing = connection.execute("SELECT id FROM reports WHERE run_id = ?", (run_id,)).fetchone()
            if existing:
                return existing["id"]
            run = connection.execute("SELECT * FROM test_runs WHERE id = ?", (run_id,)).fetchone()
            rows = connection.execute(
                "SELECT * FROM test_items WHERE run_id = ? ORDER BY sequence", (run_id,)
            ).fetchall()
            finished_at = utc_now()
            items = []
            for row in rows:
                skipped = bool(row["skipped"])
                items.append({
                    "item_id": row["item_id"],
                    "node_id": row["node_id"] or row["item_id"],
                    "path": row["path"] or row["item_id"],
                    "iteration": row["iteration"],
                    "name": row["item_name"],
                    "sequence": row["sequence"],
                    # 流程里屏蔽的项统一显示 SKIP；收尾时仍处于 PENDING/RUNNING 的项按失败计入（异常中断场景）
                    "status": "SKIP" if skipped else (
                        "FAIL" if row["status"] in {"PENDING", "RUNNING"} else row["status"]
                    ),
                    "skipped": skipped,
                    "expected": row["expected"],
                    "actual": row["actual"],
                    "message": row["message"],
                    "attempts": row["attempts"],
                    "assertions": json.loads(row["details_json"]),
                    # “打印变量”动作的输出：报告里保留测试时各变量的实际取值，便于追溯
                    "prints": json.loads(row["prints_json"]),
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "duration_ms": row["duration_ms"],
                })
            passed = sum(item["status"] == "PASS" for item in items)
            failed = sum(item["status"] == "FAIL" for item in items)
            skipped_count = sum(item["status"] == "SKIP" for item in items)
            # 屏蔽项不参与判定：至少执行过一个测试项、且执行过的全部通过，整体才算 PASS
            status = "PASS" if failed == 0 and passed + failed > 0 and not run["error"] else "FAIL"
            if run["debug"]:
                # 调试 only/from 模式下被跳过的项保持 PENDING（库里只有 PENDING/RUNNING/PASS/FAIL 四种状态），
                # 不能算失败：整体状态只看真正执行过的项。调试中止/异常带 error 时仍判 FAIL（与原有行为一致）。
                executed = [
                    row["status"] for row in rows
                    if not row["skipped"] and row["status"] in {"PASS", "FAIL"}
                ]
                status = (
                    "PASS"
                    if executed and all(item == "PASS" for item in executed) and not run["error"]
                    else "FAIL"
                )
            if passed + failed == 0 and not run["error"] and not run["debug"]:
                # 合法的“按条件全部跳过”路径也判 FAIL：但要让人看得出“什么都没执行”，
                # 而不是对着一列空明细和一份失败报告猜原因。
                # 全部测试项都被屏蔽是另一种情况，提示要人回流程编排里处理。
                # 调试运行除外：v2 的测试项在执行时才登记，起步即暂停就中止时本来就没有测试项，
                # 这不是流程配置问题，不该盖一条误导性的错误信息。
                message = (
                    "没有执行任何测试项（全部测试项都已屏蔽），请检查流程配置"
                    if skipped_count
                    else "没有执行任何测试项（流程条件未满足或流程为空），请检查流程配置"
                )
                connection.execute(
                    "UPDATE test_runs SET error = ? WHERE id = ?", (message, run_id)
                )
            duration_ms = _elapsed_ms(run["started_at"])
            report_id = new_id("report")
            # 报告编号里的日期用本地日期：凌晨测试的报告编号不该是前一天
            report_no = f"RPT-{datetime.now().astimezone():%Y%m%d}-{uuid.uuid4().hex.upper()}"
            # total 只统计真正参与判定的项（passed + failed），屏蔽项单独计数：
            # 老页面/统计里的“通过 x/y”含义不变，报告页再补充显示“屏蔽 N 项”
            summary = {
                "total": passed + failed,
                "passed": passed,
                "failed": failed,
                "skipped": skipped_count,
            }
            # 失败测试项的名字（与 report_json 里的条目一一对应）：看板的失败项排行只读这个
            # 小字段，不用每次进生产页都把整份十几 KB 的报告 JSON 拖出来逐份解析
            fail_names = [
                item["name"]
                for item in items
                if item["status"] == "FAIL" and "未执行" not in str(item.get("message") or "")
            ]
            controls = connection.execute(
                "SELECT * FROM control_events WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
            flash_records = connection.execute(
                "SELECT * FROM flash_records WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
            if any(control["status"] in {"FAIL", "RUNNING", "INTERRUPTED"} for control in controls):
                status = "FAIL"
            if run["debug"]:
                # 调试运行：只更新运行状态，不生成正式报告（不进入 MES 上传与复测统计），
                # 也不更新产品的最近测试时间——调试不是正式测试，不该污染生产追溯字段
                connection.execute(
                    "UPDATE test_runs SET status = ?, current_item = NULL, finished_at = ? WHERE id = ?",
                    (status, finished_at, run_id),
                )
                # 主数据服务端：调试运行不带报告，但运行、测试项与控制事件照样上传（统计调试次数与耗时）；
                # 同样不写 SN 谱系，和这里“不更新产品最近测试时间”是同一条规矩。
                # 终端「调试模式」开着时不入队：调试数据不出本机，切回正式模式也不会补传
                if not bool(self.db.setting("debug_mode", False)):
                    try:
                        from .hubsync import ingest as hub_ingest

                        hub_ingest.enqueue_run(connection, self.db.path.parent, run_id)
                    except Exception:  # noqa: BLE001 - 同步失败不能回滚运行
                        log_exception()
                return ""
            connection.execute(
                "UPDATE test_runs SET status = ?, current_item = NULL, finished_at = ? WHERE id = ?",
                (status, finished_at, run_id),
            )
            run_kind = run["run_kind"] or "FULL"
            report_kind = "FULL" if run_kind == "FULL" else "PARTIAL"
            chain_root_id = run["chain_root_run_id"] or run_id
            partial_scope_items: list[dict[str, Any]] = []
            supersedes_report_nos: list[str] = []
            chain_summary: dict[str, Any] | None = None
            if run_kind == "PARTIAL":
                chain = build_chain_info(connection, run_id)
                root_row = connection.execute(
                    "SELECT id, chain_closed_at, script_snapshot_json FROM test_runs WHERE id = ?",
                    (chain_root_id,),
                ).fetchone()
                if chain is not None and root_row is not None:
                    chain_root_id = root_row["id"]
                    if chain["effective_status"] == "PASS" and not root_row["chain_closed_at"]:
                        items, partial_scope_items = merge_chain_into_run_items(
                            connection,
                            run_id,
                            chain,
                            json.loads(root_row["script_snapshot_json"]),
                        )
                        report_kind = "CHAIN"
                        status = "PASS"
                        summary = {
                            "total": chain["total_required"],
                            "passed": chain["passed"],
                            "failed": chain["failed"],
                            "skipped": chain["skipped"],
                            "untested": chain["untested"],
                        }
                        chain["closed_at"] = finished_at
                        chain_summary = {
                            "effective_status": "PASS",
                            "total_required": chain["total_required"],
                            "passed": chain["passed"],
                            "failed": chain["failed"],
                            "untested": chain["untested"],
                            "skipped": chain["skipped"],
                            "closed_at": finished_at,
                        }
                        supersedes_report_nos = [
                            row["report_no"]
                            for row in connection.execute(
                                "SELECT report_no FROM reports WHERE chain_root_run_id = ? AND run_id != ? "
                                "ORDER BY finished_at, rowid",
                                (chain_root_id, run_id),
                            ).fetchall()
                        ]
                        fail_names = []
                        connection.execute(
                            "UPDATE test_runs SET chain_closed_at = ? WHERE id = ? AND "
                            "(chain_closed_at IS NULL OR chain_closed_at = '')",
                            (finished_at, chain_root_id),
                        )
                        connection.execute(
                            "UPDATE test_runs SET status = 'PASS', error = NULL WHERE id = ?",
                            (run_id,),
                        )
            fail_names = fail_names if report_kind == "CHAIN" else [
                item["name"]
                for item in items
                if item["status"] == "FAIL" and "未执行" not in str(item.get("message") or "")
            ]
            from .hubsync.hub_settings import ensure_device_id

            script = connection.execute("SELECT uid FROM scripts WHERE id = ?", (run["script_id"],)).fetchone()
            report = {
                "schema_version": "1.0",
                "device_id": ensure_device_id(connection),
                "flow_uid": script["uid"] if script is not None else "",
                "id": report_id,
                "report_no": report_no,
                "sn": run["sn"],
                "run_id": run_id,
                "product_model": run["product_model"],
                "station": run["station"],
                "operator": run["operator"],
                "script": {
                    "id": run["script_id"],
                    "name": json.loads(run["script_snapshot_json"])["name"],
                    "version": run["script_version"],
                },
                "status": status,
                "report_kind": report_kind,
                "chain_root_run_id": chain_root_id,
                "scope_json": run["scope_json"] if report_kind != "FULL" else None,
                "scope": json.loads(run["scope_json"]) if run["scope_json"] else None,
                "started_at": run["started_at"],
                "finished_at": finished_at,
                "duration_ms": duration_ms,
                "summary": summary,
                "items": items,
                "controls": [
                    {
                        "node_id": control["node_id"],
                        "name": control["node_name"],
                        "type": control["node_type"],
                        "path": control["path"],
                        "status": control["status"],
                        "details": json.loads(control["details_json"]),
                        "started_at": control["started_at"],
                        "finished_at": control["finished_at"],
                    }
                    for control in controls
                ],
                **({
                    "partial_scope_items": partial_scope_items,
                    "supersedes_report_nos": supersedes_report_nos,
                    "chain_summary": chain_summary,
                } if report_kind == "CHAIN" else {}),
                "flash_records": [
                    {
                        "item_path": record["item_path"],
                        "sn": record["sn"],
                        "firmware": {
                            "name": record["firmware_name"],
                            "version": record["firmware_version"],
                            "sha256": record["firmware_sha256"],
                        },
                        "backend": record["backend"],
                        "ok": bool(record["ok"]),
                        "message": record["message"],
                        "duration_ms": record["duration_ms"],
                        "details": json.loads(record["details_json"]),
                        "finished_at": record["finished_at"],
                    }
                    for record in flash_records
                ],
            }
            connection.execute(
                "UPDATE test_runs SET status = ?, current_item = NULL, finished_at = ? WHERE id = ?",
                (status, finished_at, run_id),
            )
            connection.execute(
                "UPDATE products SET last_tested_at = ? WHERE sn = ?",
                (finished_at, run["sn"]),
            )
            # 失败报告不再删除：每次测试（含每次复测）都会生成一份独立报告永久留档，
            # 并各自等待上传 MES，保证失败追溯数据完整。script_id 让合格 / 复测能按「SN + 流程」判定。
            connection.execute(
                "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
                "script_version, script_id, status, summary_json, fail_names_json, report_json, started_at, finished_at, "
                "duration_ms, report_kind, chain_root_run_id, scope_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    report_id,
                    report_no,
                    run["sn"],
                    run_id,
                    run["product_model"],
                    run["station"],
                    run["operator"],
                    report["script"]["name"],
                    run["script_version"],
                    run["script_id"],
                    status,
                    json_dumps(summary),
                    json_dumps(fail_names),
                    json_dumps(report),
                    run["started_at"],
                    finished_at,
                    duration_ms,
                    report_kind,
                    chain_root_id,
                    run["scope_json"] if report_kind != "FULL" else None,
                ),
            )
            # 主数据服务端：报告落库的同一事务里把运行包排进 outbox。
            # 打包/磁盘异常不能影响报告本身，因此单独兜底；未入队的运行可以用“补传历史”补上。
            # 终端「调试模式」开着时不入队：这台终端上的调试数据不出本机，切回正式模式也不会补传
            if not bool(self.db.setting("debug_mode", False)) and report_kind != "PARTIAL":
                try:
                    from .hubsync import ingest as hub_ingest

                    hub_ingest.enqueue_run(
                        connection,
                        self.db.path.parent,
                        run_id,
                        report_no=report_no,
                        report_status=status,
                        summary=summary,
                        report_json=report,
                        mes_status="PENDING",
                    )
                except Exception:  # noqa: BLE001 - 同步失败不能回滚报告
                    log_exception()
            return report_id
