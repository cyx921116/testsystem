"""v2 控制流运行时：按节点类型执行条件/循环/并行/子流程，并记录执行轨迹。

执行模型：
- 变量上下文（context）贯穿整个运行，包含流程变量、SN/工站/操作员等内置变量，
  以及 branches（并行分支结果）、subflows（子流程结果）两个聚合入口；
- test 节点复用 v1 执行器的动作执行与断言逻辑（TestExecutor._execute_actions）；
- 控制节点的每次执行写入 control_events（路径唯一，重试覆盖），供报告回放；
- 并行分支使用独立线程池与独立的协议/烧录连接（串口等硬件句柄不能跨线程共享），
  分支上下文深拷贝隔离，结果按分支 ID 回写主上下文；
- 失败策略 on_fail=stop 时中断当前序列，continue 时继续下一节点。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from typing import Any, TYPE_CHECKING

from .executor import (
    DebugAborted,
    OperatorRetry,
    RunAborted,
    StepFailure,
    _assert,
    _record_debug_state,
    _text,
)
from .partial_retest import (
    context_snapshot,
    inject_inherited_context,
    scope_filter_for_run,
    scope_from_run,
)
from .protocols import BaseProtocol, ProtocolError
from .utils import json_dumps, log_exception, render_template, resolve_value, utc_now

if TYPE_CHECKING:
    from .executor import TestExecutor


class ControlFlowRunner:
    """一次运行的控制流执行器：持有运行记录、协议连接池和节点序号发生器。"""

    def __init__(
        self,
        service: TestExecutor,
        run: Any,
        script: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any] | None = None,
    ):
        """绑定执行器与运行记录，保存脚本、协议/烧录连接池并初始化执行状态。"""
        self.service = service
        self.db = service.db
        self.run = run
        self.script = script
        self.protocols = protocols
        self.flashers = flashers if flashers is not None else {}
        self.sequence = 0
        # 并行分支会并发写测试项，序号发生器需要加锁保证唯一
        self.sequence_lock = threading.Lock()
        # 操作员在失败弹窗选了「继续后续测试」的测试项路径：对应节点及外层控制节点失败时
        # 不再按 on_fail=stop 中断（并行分支并发读写，用锁保护）
        self.continue_overrides: set[str] = set()
        self._override_lock = threading.Lock()
        self.partial_scope_filter = scope_filter_for_run(run)
        run_kind = run["run_kind"] if "run_kind" in run.keys() else "FULL"
        self.partial_scope = scope_from_run(run) if run_kind == "PARTIAL" else {}

    def execute(self) -> None:
        """执行入口：构造初始上下文（流程变量 + 内置变量），从主流程根节点开始。

        单步调试的 only/from 执行范围在这里分流：only 直接定位目标测试项执行，
        from 先按流程顺序算出目标之前的测试项并跳过，再从目标开始正常执行。
        """
        context: dict[str, Any] = {
            **self.script.get("variables", {}),
            "sn": self.run["sn"],
            "station": self.run["station"],
            "operator": self.run["operator"],
            "run_id": self.run["id"],
            "product_model": self.run["product_model"],
            "branches": {},
            "subflows": {},
        }
        if self.partial_scope_filter is not None:
            inject_inherited_context(context, self.partial_scope)
        session = self.service.debug_sessions.get(self.run["id"])
        if session is not None and session.start_mode == "only":
            self._execute_only_target(session, context)
            return
        if session is not None and session.start_mode == "from":
            session.skip_ids, found = self._test_ids_before(session.target or "")
            if not found:
                raise RuntimeError(f"调试目标测试项 {session.target} 不在流程的执行路径里")
        self._sequence(self.script["steps"], context, self.protocols, self.flashers, "root", 0)

    def _execute_only_target(self, session: Any, context: dict[str, Any]) -> None:
        """只执行选中的测试项：直接定位节点执行，不跑外层条件/循环/并行节点。

        外层控制节点不执行意味着循环次数等变量不会注入；需要前置变量的测试项会失败，
        这正是单步调试要暴露的信息。目标在子流程里时按调用节点注入 inputs。
        """
        found = self._find_test(self.script.get("steps", []), session.target or "", context, "root", set(), 0)
        if found is None:
            raise RuntimeError(f"调试目标测试项 {session.target} 不在流程的执行路径里（可能位于未被调用的子流程）")
        node, path, node_context = found
        self._execute_test(node, path, node_context, self.protocols, self.flashers)
        session.target_done = True

    def _find_test(
        self,
        steps: list[dict[str, Any]],
        target: str,
        context: dict[str, Any],
        path: str,
        visiting: set[str],
        depth: int,
    ) -> tuple[dict[str, Any], str, dict[str, Any]] | None:
        """按执行顺序定位目标测试节点，返回（节点, 路径, 上下文）。

        条件两个分支都找（调试是显式选择，不按条件真假过滤），循环按第一次迭代的变量给出，
        并行分支各自用深拷贝上下文，子流程按调用节点的 inputs 注入实参。
        """
        for node in steps or []:
            node_path = f"{path}/{node.get('id', '?')}"
            node_type = node.get("type", "test")
            if node_type == "test":
                if node.get("id") == target:
                    return node, node_path, context
            elif node_type == "condition":
                found = self._find_test(node.get("then") or [], target, context, f"{node_path}.then", visiting, depth)
                if found is not None:
                    return found
                found = self._find_test(node.get("else") or [], target, context, f"{node_path}.else", visiting, depth)
                if found is not None:
                    return found
            elif node_type == "parallel":
                for branch in node.get("branches") or []:
                    branch_context = deepcopy(context)
                    found = self._find_test(
                        branch.get("steps") or [], target, branch_context,
                        f"{node_path}.{branch.get('id', '?')}", visiting, depth,
                    )
                    if found is not None:
                        return found
            elif node_type == "loop":
                loop_context = {**context, "iteration": 1, "iteration0": 0}
                found = self._find_test(node.get("steps") or [], target, loop_context, f"{node_path}[1]", visiting, depth)
                if found is not None:
                    return found
            elif node_type == "subflow" and depth < 6:
                name = node.get("subflow")
                definition = (self.script.get("subflows") or {}).get(name)
                if definition is not None and name not in visiting:
                    child_context = deepcopy(context)
                    child_context.update(render_template(node.get("inputs", {}), context))
                    found = self._find_test(
                        definition.get("steps") or [], target, child_context,
                        f"{node_path}<{name}>", visiting | {name}, depth + 1,
                    )
                    if found is not None:
                        return found
        return None

    def _test_ids_before(self, target: str) -> tuple[set[str], bool]:
        """按流程执行顺序收集目标之前的测试节点 ID（用于 from 模式跳过）。

        并行按分支顺序、循环只展开一次、子流程按调用位置展开（同一子流程只进一次防环）；
        返回值第二项表示目标是否真的在可执行路径上。
        """
        skipped: set[str] = set()
        found = False

        def walk(steps: list[dict[str, Any]] | None, visiting: set[str], depth: int) -> None:
            nonlocal found
            for node in steps or []:
                if found:
                    return
                node_type = node.get("type", "test")
                if node_type == "test":
                    if node.get("id") == target:
                        found = True
                        return
                    if node.get("id"):
                        skipped.add(str(node["id"]))
                elif node_type == "condition":
                    walk(node.get("then"), visiting, depth)
                    if not found:
                        walk(node.get("else"), visiting, depth)
                elif node_type == "parallel":
                    for branch in node.get("branches") or []:
                        walk(branch.get("steps"), visiting, depth)
                        if found:
                            return
                elif node_type == "loop":
                    walk(node.get("steps"), visiting, depth)
                elif node_type == "subflow" and depth < 6:
                    name = node.get("subflow")
                    definition = (self.script.get("subflows") or {}).get(name)
                    if definition is not None and name not in visiting:
                        walk(definition.get("steps"), visiting | {name}, depth + 1)

        walk(self.script.get("steps"), set(), 0)
        return skipped, found

    def _next_sequence(self) -> int:
        """线程安全的测试项序号（报告中的执行顺序）。"""
        with self.sequence_lock:
            self.sequence += 1
            return self.sequence

    def _mark_continue(self, path: str) -> None:
        """记录操作员在失败弹窗选择了「继续后续测试」的测试项路径。"""
        with self._override_lock:
            self.continue_overrides.add(path)

    def _continue_after_failure(self, node_path: str) -> bool:
        """该节点失败是否被操作员的「继续后续测试」覆盖（含其内部测试项/子节点被覆盖）。

        失败弹窗挂在某个测试项上，但外层还有条件/循环/并行/子流程节点；路径前缀规则与
        各类节点拼路径的格式对应（分支 ``.then``、并行 ``.分支``、循环 ``[n]``、子流程 ``<名称>``）。
        """
        with self._override_lock:
            forced = list(self.continue_overrides)
        for path in forced:
            if path == node_path:
                return True
            if path.startswith(node_path) and len(path) > len(node_path) and path[len(node_path)] in "/.[<":
                return True
        return False

    def _sequence(
        self,
        steps: list[dict[str, Any]],
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        path: str,
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """顺序执行一段节点序列；任一节点失败且其策略为 stop 时中断，返回整体成败。

        more_after 表示本序列之后（外层）还有节点：失败弹窗据此判断是否值得询问「继续后续测试」。
        """
        success = True
        for index, node in enumerate(steps):
            node_path = f"{path}/{node['id']}"
            node_more = more_after or index < len(steps) - 1
            node_success = self._execute_node(
                node, node_path, context, protocols, flashers, call_depth, node_more,
            )
            if not node_success:
                success = False
                if node["on_fail"] == "stop" and not self._continue_after_failure(node_path):
                    break
        return success

    def _execute_node(
        self,
        node: dict[str, Any],
        path: str,
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """按节点类型分派执行；未知类型属于编译漏网，直接抛错让运行失败。"""
        node_type = node["type"]
        if node_type == "test":
            return self._execute_test(node, path, context, protocols, flashers, more_after)
        if node_type == "condition":
            return self._execute_condition(node, path, context, protocols, flashers, call_depth, more_after)
        if node_type == "parallel":
            return self._execute_parallel(node, path, context, call_depth, more_after)
        if node_type == "loop":
            return self._execute_loop(node, path, context, protocols, flashers, call_depth, more_after)
        if node_type == "subflow":
            return self._execute_subflow(node, path, context, protocols, flashers, call_depth, more_after)
        raise RuntimeError(f"未知控制流节点：{node_type}")

    def _execute_test(
        self,
        step: dict[str, Any],
        path: str,
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        more_after: bool = False,
    ) -> bool:
        """执行测试项：登记 RUNNING 项 → 按重试次数执行动作序列 → 落库最终结果。

        路径（path）作为 item_id 保证循环/子流程中同一节点每次出现都有独立记录；
        循环内的迭代次数会拼进显示名（“第 N 次”）。
        """
        # 单步调试：有暂停点的调试（断点模式，或按动作粒度启动的直接执行模式）在测试项真正开始前暂停
        # （断点按节点 ID 匹配，循环/子流程里同一个节点每次执行都会命中）；only/from 直接按执行范围
        # 跳过目标之前、或目标以外的测试项。按动作粒度时每个动作执行前还会在 _execute_actions 里暂停。
        # 测试项在执行时才登记，所以起步即暂停时运行详情里还没有这一项，
        # 调试弹窗用 paused_at 反查流程定义显示下一步。
        session = self.service.debug_sessions.get(self.run["id"])
        # 操作员终止（弹窗）与调试中止：动作边界、sleep 分段、测试项边界都立即生效
        abort_guard = self.service._run_abort_guard(self.run["id"], session)
        abort_guard()
        if session is not None:
            if session.start_mode == "from" and session.should_skip(step["id"]):
                return True
        if self.partial_scope_filter is not None and not self.partial_scope_filter.should_run(step["id"], path):
            return True
        if step.get("disabled"):
            # 流程里屏蔽的测试项：不执行动作、不暂停，也不参与成败判定；
            # 仍然登记一行（skipped=1）让报告能看出“这一项被屏蔽了”。
            iteration = context.get("iteration")
            item_name = step["name"] if iteration is None else f"{step['name']}（第 {iteration} 次）"
            self.service._register_skipped(
                self.run["id"], path, step["id"], path, item_name, self._next_sequence(), iteration,
            )
            if session is not None and step["id"] == session.target:
                session.target_done = True
                if session.start_mode == "only":
                    self.db.execute(
                        "UPDATE test_runs SET error = ? WHERE id = ?",
                        ("调试目标测试项已屏蔽，未执行（在流程编排里取消屏蔽后再调试）", self.run["id"]),
                    )
            return True
        entered = False
        if session is not None and session.pausable:
            entered, _ = self.service._debug_checkpoint(session, self.run["id"], step, context)
        sequence = self._next_sequence()
        iteration = context.get("iteration")
        item_name = step["name"] if iteration is None else f"{step['name']}（第 {iteration} 次）"
        started_at = utc_now()
        monotonic_start = time.monotonic()
        self.db.execute(
            "UPDATE test_runs SET current_item = ? WHERE id = ?",
            (path, self.run["id"]),
        )
        self.db.execute(
            "INSERT INTO test_items(run_id, item_id, item_name, sequence, status, expected, actual, message, "
            "attempts, details_json, started_at, node_id, path, iteration) "
            "VALUES (?, ?, ?, ?, 'RUNNING', NULL, NULL, ?, 0, '[]', ?, ?, ?, ?) "
            "ON CONFLICT(run_id, item_id) DO UPDATE SET status = 'RUNNING', started_at = excluded.started_at, "
            "message = excluded.message, carried_forward = 0",
            (
                self.run["id"],
                path,
                item_name,
                sequence,
                "正在测试",
                started_at,
                step["id"],
                path,
                iteration,
            ),
        )
        final_status = "FAIL"
        final_message = "测试失败"
        actual: Any = None
        expected: Any = None
        assertions: list[dict[str, Any]] = []
        # 本测试项全部尝试的“打印变量”输出（与 v1 执行器一致，重试时逐次累计）
        item_prints: list[dict[str, Any]] = []
        # 人工交互（confirm/input）等待耗时：动作执行累计，落库耗时里扣除
        timing = {"paused_ms": 0}
        max_attempts = int(step["retries"]) + 1
        attempts = 0
        attempt = 0
        while True:
            attempt += 1
            attempts = attempt
            # 每次尝试重新开始记录结果：上一次尝试的实测值/断言明细不能残留到本次失败里
            actual, expected, assertions = None, None, []
            # 本次尝试的动作是否全部执行完（通过）：没通过时收尾清理前要先过收尾屏障
            attempt_ok = False
            try:
                try:
                    actual, expected, assertions = self.service._execute_actions(
                        step, context, protocols, flashers,
                        self.service._flash_progress(self.run["id"], path), path,
                        prints=item_prints, attempt=attempt, timing=timing,
                        abort=abort_guard,
                        # 测试项边界刚暂停过：那次暂停就是第 1 个动作之前，首次尝试不再重复停
                        debug_skip_first=entered and attempt == 1,
                    )
                    attempt_ok = True
                    final_status = "PASS"
                    final_message = "测试通过"
                    break
                finally:
                    # 收尾清理（cleanup_actions）：通过/失败/重测/终止/调试中止都先执行再进 except 或跳出循环，
                    # 保证失败询问/重测弹窗弹出前关灯与停补发已经完成；
                    # 没通过的尝试先等设备把在执行的指令做完（操作员终止时等不到可升级急停）再清理
                    self.service._run_cleanup_actions(
                        step, context, protocols, flashers, path, item_prints, attempt,
                        settle=not attempt_ok, run_id=self.run["id"],
                    )
            except OperatorRetry:
                # 操作员在弹窗点了「重新测试此测试项」：当前尝试按失败收场，整项从头重跑。
                # 不占自动重试预算（由人判断何时成功），重测次数随 attempts 落库可追溯
                final_message = f"第 {attempt} 次人工确认失败，重新测试"
                self.db.execute(
                    "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                    (final_message, self.run["id"], path),
                )
            except (StepFailure, ProtocolError, OSError, ValueError) as exc:
                if isinstance(exc, StepFailure):
                    actual = exc.actual
                    expected = exc.expected
                    assertions = exc.assertions
                final_message = str(exc)
                if step.get("retry_ask"):
                    # 失败后询问操作员是否重测：与 v1 执行器同语义——重测=整项从头重跑（次数不限），
                    # 继续后续测试=本项记失败、后续照测；不重测=按失败收场走 on_fail；勾选后自动重试不再生效
                    choice = self.service._ask_retry(
                        self.run["id"], step, final_message, abort_guard, None,
                        self.service._diagnostics_reader(step, protocols, context),
                        item_path=path,
                    )
                    if choice == "retry":
                        continue
                    if choice == "continue":
                        self._mark_continue(path)
                    break
                if attempt < max_attempts:
                    self.db.execute(
                        "UPDATE test_items SET message = ? WHERE run_id = ? AND item_id = ?",
                        (f"第 {attempt} 次失败，正在重试", self.run["id"], path),
                    )
                    continue
                # 自动重试预算用完仍失败：生产执行台发起且本项 on_fail=stop 时，弹窗问是否继续后续测试
                if bool(self.run["ask_on_fail"]) and step.get("on_fail", "stop") == "stop" and more_after:
                    if self.service._ask_continue(
                        self.run["id"], step, final_message, abort_guard, None,
                        self.service._diagnostics_reader(step, protocols, context),
                        item_path=path,
                    ):
                        self._mark_continue(path)
                break
        self.service._emit_item_charts(step, context, item_prints, attempt)
        duration = max(0, round((time.monotonic() - monotonic_start) * 1000 - timing["paused_ms"]))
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
                duration,
                json_dumps(item_prints),
                json_dumps(context_snapshot(context)),
                self.run["id"],
                path,
            ),
        )
        # 调试：测试项执行后刷新变量快照并累计打印输出，和 v1 执行器同一套展示语义（线程安全）
        _record_debug_state(session, context, step["name"], item_prints)
        return final_status == "PASS"

    def _evaluate(
        self,
        condition: dict[str, Any],
        context: dict[str, Any],
    ) -> tuple[bool, Any, Any]:
        """求值条件断言：解析实际值/期望值后按操作符判定，返回（结果, 实际值, 期望值）。"""
        actual = resolve_value(condition.get("actual"), context)
        expected = resolve_value(condition.get("expected"), context)
        return _assert(actual, condition["operator"], expected), actual, expected

    def _start_control(self, node: dict[str, Any], path: str) -> str:
        """登记控制节点开始执行（同一路径重试时覆盖为最新一次）。"""
        started_at = utc_now()
        self.db.execute(
            "INSERT INTO control_events(run_id, node_id, node_name, node_type, path, status, details_json, started_at) "
            "VALUES (?, ?, ?, ?, ?, 'RUNNING', '{}', ?) "
            "ON CONFLICT(run_id, path) DO UPDATE SET status = 'RUNNING', started_at = excluded.started_at",
            (self.run["id"], node["id"], node["name"], node["type"], path, started_at),
        )
        return started_at

    def _finish_control(self, path: str, status: str, details: Any, started_at: str) -> None:
        """写入控制节点最终结果与明细（分支走向、迭代记录、输入参数等）。"""
        self.db.execute(
            "UPDATE control_events SET status = ?, details_json = ?, finished_at = ? WHERE run_id = ? AND path = ?",
            (status, json_dumps(details), utc_now(), self.run["id"], path),
        )

    def _execute_condition(
        self,
        node: dict[str, Any],
        path: str,
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """条件节点：求值后执行 then/else 分支，控制事件记录走向与判定值。"""
        started_at = self._start_control(node, path)
        try:
            matched, actual, expected = self._evaluate(node["condition"], context)
        except (TypeError, ValueError, IndexError) as exc:
            self._finish_control(path, "FAIL", {"error": str(exc)}, started_at)
            return False
        branch_name = "then" if matched else "else"
        branch_success = self._sequence(
            node[branch_name], context, protocols, flashers, f"{path}.{branch_name}", call_depth,
            more_after=more_after,
        )
        self._finish_control(
            path,
            "TRUE" if matched else "FALSE",
            {
                "actual": actual,
                "expected": expected,
                "operator": node["condition"]["operator"],
                "branch": branch_name,
                "branch_success": branch_success,
            },
            started_at,
        )
        return branch_success

    def _execute_parallel(
        self,
        node: dict[str, Any],
        path: str,
        context: dict[str, Any],
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """并行节点：每个分支在独立线程中执行，使用独立的协议/烧录连接。

        分支上下文深拷贝隔离，结束后按分支 ID 回写主上下文的 branches 供后续断言；
        任一分支失败则整体失败。分支结束时关闭各自打开的硬件连接。
        """
        started_at = self._start_control(node, path)

        def branch_run(branch: dict[str, Any]) -> dict[str, Any]:
            """在独立连接与隔离上下文中执行一个并行分支，返回成功标记与结果。"""
            branch_context = deepcopy(context)
            branch_protocols: dict[str, BaseProtocol] = {}
            branch_flashers: dict[str, Any] = {}
            try:
                success = self._sequence(
                    branch["steps"],
                    branch_context,
                    branch_protocols,
                    branch_flashers,
                    f"{path}.{branch['id']}",
                    call_depth,
                    more_after=more_after,
                )
                return {"id": branch["id"], "success": success, "context": branch_context}
            finally:
                for protocol in branch_protocols.values():
                    try:
                        protocol.close()
                    except Exception:
                        pass
                for flasher in branch_flashers.values():
                    try:
                        flasher.close()
                    except Exception:
                        pass

        results: list[dict[str, Any]] = []
        workers = min(int(node["max_workers"]), len(node["branches"]))
        interrupted: BaseException | None = None
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"parallel-{node['id']}") as pool:
            futures = {pool.submit(branch_run, branch): branch for branch in node["branches"]}
            for future in as_completed(futures):
                branch = futures[future]
                try:
                    results.append(future.result())
                except (RunAborted, DebugAborted) as exc:
                    # 操作员终止/调试中止：不折算成单个分支的失败；取消没开始的分支，
                    # 正在跑的分支靠共享终止标记在动作边界/sleep 分段里立即退出
                    interrupted = exc
                    for pending in futures:
                        pending.cancel()
                    break
                except Exception as exc:
                    log_exception()
                    results.append({"id": branch["id"], "success": False, "error": str(exc), "context": {}})
        if interrupted is not None:
            raise interrupted
        results.sort(key=lambda item: item["id"])
        context.setdefault("branches", {})
        for result in results:
            context["branches"][result["id"]] = result.pop("context", {})
        success = all(result["success"] for result in results)
        self._finish_control(
            path,
            "PASS" if success else "FAIL",
            {
                "max_workers": workers,
                "branches": [
                    {key: value for key, value in result.items() if key != "context"}
                    for result in results
                ],
            },
            started_at,
        )
        return success

    def _execute_loop(
        self,
        node: dict[str, Any],
        path: str,
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """循环节点：count 固定次数或 while 条件循环（max_iterations 兜底防死循环）。

        迭代序号写入上下文（iteration 从 1 起、iteration0 从 0 起）供动作模板使用，
        循环结束后恢复外层迭代变量，避免嵌套循环互相污染。
        """
        started_at = self._start_control(node, path)
        success = True
        iterations: list[dict[str, Any]] = []
        previous_iteration = context.get("iteration")
        previous_iteration0 = context.get("iteration0")
        limit = int(node["count"]) if node["mode"] == "count" else int(node["max_iterations"])
        for iteration in range(1, limit + 1):
            context["iteration"] = iteration
            context["iteration0"] = iteration - 1
            if node["mode"] == "while":
                try:
                    matched, actual, expected = self._evaluate(node["condition"], context)
                except (TypeError, ValueError, IndexError) as exc:
                    iterations.append({"iteration": iteration, "error": str(exc)})
                    success = False
                    break
                if not matched:
                    iterations.append({"iteration": iteration, "condition": False, "actual": actual, "expected": expected})
                    break
            # while 循环可能还有下一轮；计数循环看是否还有剩余迭代：失败询问「继续后续测试」用
            iteration_success = self._sequence(
                node["steps"], context, protocols, flashers, f"{path}[{iteration}]", call_depth,
                more_after=more_after or node["mode"] == "while" or iteration < limit,
            )
            iterations.append({"iteration": iteration, "success": iteration_success})
            if not iteration_success:
                success = False
                if node["break_on_fail"]:
                    break
        # 恢复外层迭代变量（嵌套循环场景）
        if previous_iteration is None:
            context.pop("iteration", None)
        else:
            context["iteration"] = previous_iteration
        if previous_iteration0 is None:
            context.pop("iteration0", None)
        else:
            context["iteration0"] = previous_iteration0
        self._finish_control(
            path,
            "PASS" if success else "FAIL",
            {"mode": node["mode"], "iterations": iterations},
            started_at,
        )
        return success

    def _execute_subflow(
        self,
        node: dict[str, Any],
        path: str,
        context: dict[str, Any],
        protocols: dict[str, BaseProtocol],
        flashers: dict[str, Any],
        call_depth: int,
        more_after: bool = False,
    ) -> bool:
        """子流程节点：深拷贝上下文并注入 inputs 实参后执行子流程体。

        运行期再做一次调用层级保护（编译期已限制 ≤6 层）；
        子流程的最终上下文按节点 ID 回写主上下文的 subflows 供后续断言引用。
        """
        started_at = self._start_control(node, path)
        if call_depth >= 6:
            self._finish_control(path, "FAIL", {"error": "子流程调用层级超过 6 层"}, started_at)
            return False
        definition = self.script.get("subflows", {}).get(node["subflow"])
        if definition is None:
            self._finish_control(path, "FAIL", {"error": f"子流程 {node['subflow']} 不存在"}, started_at)
            return False
        child_context = deepcopy(context)
        inputs = render_template(node.get("inputs", {}), context)
        child_context.update(inputs)
        success = self._sequence(
            definition["steps"], child_context, protocols, flashers, f"{path}<{node['subflow']}>", call_depth + 1,
            more_after=more_after,
        )
        context.setdefault("subflows", {})[node["id"]] = child_context
        self._finish_control(
            path,
            "PASS" if success else "FAIL",
            {"subflow": node["subflow"], "inputs": inputs},
            started_at,
        )
        return success
