"""老化通道子进程：服务端为每个老化通道拉起一个独立进程，各自循环执行同一份测试流程。

子进程不连数据库：
- 测试流程步骤、通讯项配置、通道的通讯项映射、老化参数由服务端在启动时快照成一份 spec 传进来；
- 每轮结果（状态、各测试项结果、监控变量的数值与统计）通过管道报给服务端，由服务端落库；
- 服务端发 ``{"cmd": "stop"}`` 停止；管道断开（服务端退出）时子进程自行结束，不留孤儿进程。

动作执行复用 ``TestExecutor._execute_actions``，所以超时、重试、断言、变量、打印变量这些
语义与生产测试完全一致；这里只负责“一轮一轮地跑”和通道级的统计。
"""
from __future__ import annotations

import copy
import math
import time
import traceback
from collections.abc import Callable
from typing import Any

from .executor import RunCancelled, StepFailure, TestExecutor, _text
from .protocols import BaseProtocol, ProtocolError, create_protocol
from .utils import resolve_path, utc_now

#: 自动挑监控变量时最多记录的数值变量个数（防止把整段报文里的字段都记下来）
AUTO_METRIC_LIMIT = 32
#: 流程内置的上下文变量（sn、station 等），不作为监控变量
BUILTIN_VARIABLES = {
    "sn", "station", "operator", "run_id", "product_model", "job_id", "channel", "cycle", "last_response",
}
#: 报回服务端的单条异常堆栈长度上限
TRACEBACK_MAX_CHARS = 4000

#: 发给服务端的消息：开始一轮
MSG_CYCLE_START = "cycle_start"
#: 发给服务端的消息：开始执行某个测试项（同时充当心跳）
MSG_STEP = "step"
#: 发给服务端的消息：一轮结束
MSG_CYCLE = "cycle"

#: 停止条件的比较方向：内部记号 → 展示用的数学符号（aging.py 校验配置时也用这份表）
STOP_OPERATOR_LABELS = {"gte": "≥", "lte": "≤"}


class _Stopped(Exception):
    """通道收到停止命令：本轮按“已停止”收尾，不计入通过/失败。"""


class _ParentGone(OSError):
    """管道已断开（服务端退出）：子进程直接结束，不必再报结果。"""


def _is_number(value: Any) -> bool:
    """监控变量只记有限数值：布尔值、字符串、NaN/无穷都不记。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def collect_metrics(context: dict[str, Any], names: list[str]) -> dict[str, float]:
    """取本轮要记录的监控变量：指定了变量名就按名字取（支持点路径），否则自动收集数值变量。

    自动收集时对象变量（如“按字段拆分”的结果）展开一层，记为 ``变量.字段``。
    """
    values: dict[str, float] = {}
    if names:
        for name in names:
            try:
                value = resolve_path(context, name)
            except KeyError:
                continue
            if _is_number(value):
                values[name] = value
        return values
    for key, value in context.items():
        if key in BUILTIN_VARIABLES:
            continue
        if _is_number(value):
            values[key] = value
        elif isinstance(value, dict):
            for field, item in value.items():
                if _is_number(item):
                    values[f"{key}.{field}"] = item
        if len(values) >= AUTO_METRIC_LIMIT:
            break
    return values


def accumulate_stats(stats: dict[str, dict[str, Any]], values: dict[str, float]) -> None:
    """把本轮的监控变量并入通道累计统计（最小值 / 最大值 / 累加和 / 次数，平均值由界面算）。"""
    for name, value in values.items():
        entry = stats.get(name)
        if entry is None:
            entry = stats[name] = {"min": value, "max": value, "sum": 0.0, "count": 0}
        entry["min"] = min(entry["min"], value)
        entry["max"] = max(entry["max"], value)
        entry["sum"] += value
        entry["count"] += 1


def _num_text(value: Any) -> str:
    """数值的紧凑显示（阈值与实测值共用）：3.0 → "3"，2.98 → "2.98"。"""
    return f"{value:g}" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)


def _rule_text(rule: dict[str, Any]) -> str:
    """一条规则的展示文本：voltage ≤ 3。"""
    symbol = STOP_OPERATOR_LABELS.get(rule.get("operator"), "≥")
    return f"{rule.get('variable')} {symbol} {_num_text(rule.get('value'))}"


def stop_rule_met(rule: dict[str, Any], values: dict[str, float]) -> bool:
    """一条停止规则在本轮是否满足：变量没记到数值（没采集到、采到的是字符串）就不算满足。"""
    value = values.get(str(rule.get("variable") or ""))
    threshold = rule.get("value")
    if not _is_number(value) or not _is_number(threshold):
        return False
    return value <= threshold if rule.get("operator") == "lte" else value >= threshold


def stop_conditions_met(conditions: dict[str, Any] | None, values: dict[str, float]) -> bool | None:
    """本轮停止条件是否满足；没配规则返回 None（这个通道不按变量值停止）。多条规则按“任一/全部”。"""
    rules = [rule for rule in (conditions or {}).get("rules") or [] if isinstance(rule, dict)]
    if not rules:
        return None
    checks = (stop_rule_met(rule, values) for rule in rules)
    if (conditions or {}).get("mode", "any") == "all":
        return all(checks)
    return any(checks)


def stop_trigger_text(conditions: dict[str, Any] | None, values: dict[str, float], streak_needed: int) -> str:
    """触发时的说明：哪些规则满足了、实测多少、连续了几轮（大于 1 才提）。"""
    rules = [rule for rule in (conditions or {}).get("rules") or [] if isinstance(rule, dict)]
    satisfied = [rule for rule in rules if stop_rule_met(rule, values)]
    detail = "、".join(f"{_rule_text(rule)}（实测 {_num_text(values.get(str(rule.get('variable') or '')))}）" for rule in satisfied)
    streak_note = f"，连续 {streak_needed} 轮" if streak_needed > 1 else ""
    return f"停止条件满足：{detail}{streak_note}"


def build_context(spec: dict[str, Any], cycle: int) -> dict[str, Any]:
    """每一轮的变量上下文：流程变量深拷贝 + 通道信息。不扫码模式下 sn 为空串。"""
    channel = int(spec.get("channel_no") or 0)
    return {
        **copy.deepcopy(spec.get("variables") or {}),
        "sn": spec.get("sn") or "",
        "station": spec.get("station") or "",
        "operator": spec.get("operator") or "",
        "product_model": spec.get("product_model") or "",
        "job_id": spec.get("job_id") or "",
        "channel": channel,
        "cycle": cycle,
        "run_id": f"{spec.get('job_id', '')}-{channel}-{cycle}",
    }


class ChannelRunner(TestExecutor):
    """子进程里的执行器：不连数据库，通讯项配置用服务端传进来的快照（按通讯项名字索引）。"""

    def __init__(self, comm_items: dict[str, dict[str, Any]]):
        super().__init__(None)  # type: ignore[arg-type]  老化通道不落库，不需要 Database
        self.comm_items = comm_items

    def _protocol(self, name: str, cache: dict[str, BaseProtocol], context: dict[str, Any]) -> BaseProtocol:
        if name not in cache:
            item = self.comm_items.get(name)
            if item is None:
                raise ProtocolError(f"通讯项 {name} 不存在，请在老化通道里重新选择")
            cache[name] = create_protocol(item["protocol"], item["config"])
        protocol = cache[name]
        if hasattr(protocol, "set_context"):
            protocol.set_context(context)
        return protocol

    def _comm_config(self, name: str) -> tuple[str, dict[str, Any]]:
        """通讯项配置也从快照取：老化通道不连数据库，读取设备信号要用到这里。

        与 _protocol() 同源，保证通道里执行的通讯项配置与服务端启动时固化的一致。
        """
        item = self.comm_items.get(name)
        if item is None:
            raise ProtocolError(f"通讯项 {name} 不存在，请在老化通道里重新选择")
        return str(item.get("protocol") or ""), dict(item.get("config") or {})

    def _flasher(self, cache: dict[str, Any]) -> Any:
        raise ProtocolError("老化通道不支持固件烧录动作")


def _run_step(
    runner: ChannelRunner,
    step: dict[str, Any],
    context: dict[str, Any],
    protocols: dict[str, BaseProtocol],
    stop_requested: Callable[[], bool],
) -> dict[str, Any]:
    """执行一个测试项（含失败重试），语义与生产测试的 v1 执行一致；停止命令抛 _Stopped。"""
    started = time.monotonic()
    status, message = "FAIL", "测试失败"
    actual: Any = None
    expected: Any = None
    assertions: list[dict[str, Any]] = []
    prints: list[dict[str, Any]] = []
    max_attempts = int(step["retries"]) + 1
    attempt = 0
    for attempt in range(1, max_attempts + 1):
        try:
            actual, expected, assertions = runner._execute_actions(
                step, context, protocols, item_path=step["id"], prints=prints, attempt=attempt, cancel=stop_requested,
            )
            status, message = "PASS", "测试通过"
            break
        except RunCancelled:
            raise _Stopped() from None
        except (StepFailure, ProtocolError, OSError, ValueError) as exc:
            if isinstance(exc, StepFailure):
                actual, expected, assertions = exc.actual, exc.expected, exc.assertions
            message = str(exc)
    return {
        "id": step["id"],
        "name": step["name"],
        "status": status,
        "actual": _text(actual),
        "expected": _text(expected),
        "message": message,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "attempts": attempt,
        "assertions": assertions,
        "prints": prints,
    }


def _unexecuted(step: dict[str, Any], message: str) -> dict[str, Any]:
    """没执行完的测试项记录：前序失败未执行，或被停止打断。"""
    return {
        "id": step["id"], "name": step["name"], "status": "FAIL", "actual": "", "expected": "", "message": message,
        "duration_ms": 0, "attempts": 0, "assertions": [], "prints": [],
    }


def close_protocols(protocols: dict[str, BaseProtocol]) -> None:
    """关闭一组硬件连接；单个驱动关闭失败不影响其余的。"""
    for protocol in protocols.values():
        try:
            protocol.close()
        except Exception:
            pass


def run_cycle(
    runner: ChannelRunner,
    steps: list[dict[str, Any]],
    context: dict[str, Any],
    send: Callable[[dict[str, Any]], None],
    stop_requested: Callable[[], bool],
    metrics: list[str],
    protocols: dict[str, BaseProtocol],
) -> dict[str, Any]:
    """执行一轮：顺序执行全部测试项，处理各项的重试与 on_fail，返回本轮结果（不发送消息）。

    本轮状态：PASS 全部通过；FAIL 有测试项失败（或执行异常）；STOPPED 中途被停止。
    ``protocols`` 是通道级的连接缓存，由调用方创建和关闭：通过的轮次之后连接保持打开
    （带自动复位电路的板子重开串口会被复位，BLE/CAN/J-Link 重连也费时间），通道结束时统一释放。
    """
    results: list[dict[str, Any]] = []
    status, message = "PASS", "本轮通过"
    started_at = utc_now()
    started = time.monotonic()
    current: dict[str, Any] | None = None
    try:
        skip_rest = False
        for step in steps:
            if skip_rest:
                results.append(_unexecuted(step, "前序测试失败，本项未执行"))
                continue
            if stop_requested():
                raise _Stopped
            send({"t": MSG_STEP, "cycle": context["cycle"], "step": step["id"], "name": step["name"]})
            current = step
            results.append(_run_step(runner, step, context, protocols, stop_requested))
            current = None
            if results[-1]["status"] == "FAIL" and step["on_fail"] == "stop":
                skip_rest = True
        failed = [item for item in results if item["status"] == "FAIL"]
        if failed:
            status, message = "FAIL", f"{failed[0]['name']}：{failed[0]['message']}"
    except _Stopped:
        status, message = "STOPPED", "手动停止"
        if current is not None:
            # 记下被打断的那一项（没记结果就停了），界面上能看到停在哪
            results.append(_unexecuted(current, "手动停止，本项未完成"))
    except _ParentGone:
        raise
    except Exception as exc:  # noqa: BLE001 - 流程/驱动里的意外异常按失败轮次记录，不让通道进程直接退出
        status = "FAIL"
        message = f"执行异常：{exc}"
        results.append({
            "id": "", "name": "通道进程", "status": "FAIL", "actual": "", "expected": "", "message": message,
            "duration_ms": 0, "attempts": 1, "assertions": [], "prints": [], "traceback": traceback.format_exc(),
        })
    return {
        "cycle": context["cycle"],
        "status": status,
        "started_at": started_at,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "message": message,
        "steps": results,
        "values": collect_metrics(context, metrics),
    }


def _wait_interval(seconds: float, stop_requested: Callable[[], bool]) -> bool:
    """循环间隔：分段等待，期间收到停止返回 False。"""
    deadline = time.monotonic() + seconds
    while True:
        if stop_requested():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(0.2, remaining))


def run_channel(
    send: Callable[[dict[str, Any]], None],
    stop_requested: Callable[[], bool],
    spec: dict[str, Any],
) -> dict[str, Any]:
    """通道主循环：一轮一轮执行流程，直到达到时长/轮次、变量值满足停止条件、失败策略触发或被停止。

    send 把消息报给服务端（管道断开时抛 OSError/EOFError，循环立即结束）；stop_requested
    在测试项之间和 sleep 的分段之间被轮询。返回最终结果（status / message / 累计统计）。

    连接按通道复用：通过的轮次之间不关连接；失败的轮次之后关掉全部连接，下一轮重新建连
    （掉线、死机的设备靠重连恢复，而不是带着坏连接一直失败）；通道结束时统一释放。
    """
    steps = spec["steps"]
    settings = spec["settings"]
    metrics = list(spec.get("metrics") or [])
    runner = ChannelRunner(spec["comm_items"])
    protocols: dict[str, BaseProtocol] = {}
    cycle = int(spec.get("start_cycle") or 1)
    pass_count = int(spec.get("pass_count") or 0)
    fail_count = int(spec.get("fail_count") or 0)
    stats: dict[str, dict[str, Any]] = copy.deepcopy(spec.get("stats") or {})
    values: dict[str, float] = {}
    started = time.monotonic()
    base_elapsed = float(spec.get("elapsed_s") or 0.0)
    # 按变量值停止：每轮结束后用本轮采集的监控变量评估；连续满足 cycles 轮才停（防瞬时毛刺）。
    # 失败策略优先：失败的通道按失败处理收尾，不让停止条件把失败结果“洗白”成正常结束
    conditions = spec.get("stop_conditions") or {}
    streak_needed = max(1, int(conditions.get("cycles") or 1))
    streak = 0

    def summary() -> dict[str, Any]:
        return {
            "cycle_count": pass_count + fail_count,
            "pass_count": pass_count,
            "fail_count": fail_count,
            "elapsed_s": round(base_elapsed + time.monotonic() - started, 1),
            "values": values,
            "stats": stats,
        }

    def final(status: str, message: str) -> dict[str, Any]:
        return {"status": status, "message": message, **summary()}

    # 完成后的通道结果：老化期间只要出现过失败轮次就是 FAIL（即使失败处理设为“继续运行”）
    def completed() -> dict[str, Any]:
        if fail_count:
            return final("FAIL", f"老化完成，共 {pass_count + fail_count} 轮，其中失败 {fail_count} 轮")
        return final("PASS", f"老化完成，共 {pass_count} 轮全部通过")

    try:
        while True:
            if stop_requested():
                return final("STOPPED", "手动停止")
            max_cycles = int(settings.get("max_cycles") or 0)
            duration_s = float(settings.get("duration_s") or 0)
            if max_cycles and cycle > max_cycles:
                return completed()
            if duration_s and base_elapsed + time.monotonic() - started >= duration_s:
                return completed()
            send({"t": MSG_CYCLE_START, "cycle": cycle})
            outcome = run_cycle(runner, steps, build_context(spec, cycle), send, stop_requested, metrics, protocols)
            if outcome["status"] == "PASS":
                pass_count += 1
            else:
                if outcome["status"] == "FAIL":
                    fail_count += 1
                # 失败（或停止）之后丢掉全部连接：掉线、死机的设备下一轮重新建连，而不是带着坏连接一直失败
                close_protocols(protocols)
                protocols.clear()
            values = outcome["values"]
            accumulate_stats(stats, values)
            send({
                "t": MSG_CYCLE,
                "cycle": outcome["cycle"],
                "status": outcome["status"],
                "started_at": outcome["started_at"],
                "duration_ms": outcome["duration_ms"],
                "message": outcome["message"],
                "steps": outcome["steps"],
                **summary(),
            })
            if outcome["status"] == "STOPPED":
                return final("STOPPED", "手动停止")
            if outcome["status"] == "FAIL":
                limit = int(settings.get("fail_limit") or 0)
                if settings.get("fail_policy", "stop") == "stop":
                    return final("FAIL", f"第 {cycle} 轮失败：{outcome['message']}")
                if limit and fail_count >= limit:
                    return final("FAIL", f"失败次数达到上限 {limit} 次：{outcome['message']}")
            met = stop_conditions_met(conditions, values)
            streak = streak + 1 if met else 0
            if met and streak >= streak_needed:
                head = stop_trigger_text(conditions, values, streak_needed)
                if fail_count:
                    return final("FAIL", f"{head}，提前结束老化：共 {pass_count + fail_count} 轮，其中失败 {fail_count} 轮")
                return final("PASS", f"{head}，提前结束老化：共 {pass_count} 轮全部通过")
            cycle += 1
            if not _wait_interval(float(settings.get("interval_s") or 0), stop_requested):
                return final("STOPPED", "手动停止")
    finally:
        # 通道结束（完成 / 失败 / 停止 / 服务端断开 / 异常）：释放占用的串口与设备连接
        close_protocols(protocols)


class _Link:
    """子进程一端的管道：发送消息、读取服务端命令。

    两个标志分开记：``stop_command`` 是收到了服务端的停止命令（本轮收尾后把结果报回去）；
    ``parent_gone`` 是管道已断开（服务端退出，不必再报，直接结束）。
    """

    def __init__(self, conn: Any):
        self.conn = conn
        self.stop_command = False
        self.parent_gone = False

    def send(self, message: dict[str, Any]) -> None:
        if self.parent_gone:
            raise _ParentGone("服务端已断开")
        try:
            self.conn.send(message)
        except (EOFError, OSError) as exc:
            self.parent_gone = True
            raise _ParentGone(str(exc)) from exc

    def stop_requested(self) -> bool:
        """非阻塞读取服务端命令（目前只有 stop）；读到 EOF / 管道错误说明服务端已退出。"""
        if self.parent_gone or self.stop_command:
            return True
        try:
            while self.conn.poll(0):
                message = self.conn.recv()
                if isinstance(message, dict) and message.get("cmd") == "stop":
                    self.stop_command = True
        except (EOFError, OSError):
            self.parent_gone = True
        return self.parent_gone or self.stop_command

    def finish(self, result: dict[str, Any]) -> None:
        """把最终结果报给服务端后关闭管道；服务端已退出时静默结束。"""
        try:
            self.conn.send({"t": "done", **result})
        except (EOFError, OSError):
            pass
        try:
            self.conn.close()
        except OSError:
            pass


def channel_worker_main(conn: Any, spec: dict[str, Any]) -> None:
    """子进程入口（multiprocessing spawn 的目标函数）：循环执行流程，直到结束、被停止或服务端退出。

    任何异常都兜底成最终结果报回服务端（ERROR），避免通道只能等看门狗；Ctrl+C 同时发给
    服务端和所有通道进程，这里按“服务停止”收尾。
    """
    link = _Link(conn)
    try:
        result = run_channel(link.send, link.stop_requested, spec)
    except _ParentGone:
        return
    except KeyboardInterrupt:
        result = {"status": "STOPPED", "message": "服务停止"}
    except BaseException:  # noqa: BLE001 - 子进程兜底：把异常报回服务端，由服务端把通道标为 ERROR
        result = {
            "status": "ERROR",
            "message": "通道进程执行异常",
            "traceback": traceback.format_exc()[-TRACEBACK_MAX_CHARS:],
        }
    link.finish(result)
