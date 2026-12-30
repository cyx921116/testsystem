"""老化测试：多个通道并行地循环执行测试流程，每个通道是一个独立的子进程，可以各跑各的流程。

结构：
- ``AgingManager`` 是服务端里的老化管理器：维护老化任务与通道的数据（表结构见 database.SCHEMA），
  为通道拉起/停止子进程，接收子进程报回的结果并统一落库；
- 每个通道一个 ``multiprocessing`` 子进程（``aging_worker.channel_worker_main``），各跑各的：
  某个通道的驱动卡死或进程崩溃，不影响其他通道；子进程不连数据库；
- 看门狗：子进程超过“一轮最长耗时”的倍数没有消息，就结束该进程并把通道标为 ERROR；
- 服务重启后仍在 RUNNING 的通道标为 INTERRUPTED，可重新启动，轮次与失败次数继续累计。

流程取自“流程编排”里保存的流程：v1 步骤流程，或主流程里只有测试节点的 v2 流程。
建任务时固化一份任务级默认流程；每个通道还可以单独另选流程（设置时同样固化快照，
之后改/停用/删除那个流程都不影响已设置的通道），不另选的就跟随任务默认流程。
通道也可以只选自己的物理连接方式（USB 直连 / 串口 COM / IP），共用任务默认流程不变。
"""
from __future__ import annotations

import copy
import csv
import io
import json
import math
import multiprocessing
import re
import sqlite3
import threading
import time
from multiprocessing.connection import wait
from typing import Any

from .aging_worker import MSG_CYCLE, MSG_CYCLE_START, MSG_STEP, STOP_OPERATOR_LABELS, channel_worker_main
from .comm_resources import RESOURCES, resource_key, resource_label
from .database import DEFAULT_SETTINGS, Database
from .protocol_definitions import DEFAULT_PROTOCOL_CONFIGS
from .protocols import protocol_type_info
from .utils import json_dumps, local_time_text, log_exception, new_id, regex_within_limit, utc_now, utc_time_before_days

#: 一个老化任务最多允许的通道数
MAX_CHANNELS = 64
#: 一个任务最多指定的监控变量个数
MAX_METRICS = 32
#: 停止条件最多几条规则（电压、电流、电量…各一条）
MAX_STOP_RULES = 8
#: 停止命令发出后等子进程自行收尾的时间，超过后强制结束进程
STOP_GRACE_S = 10.0
#: 子进程结束后等待其退出的上限
EXIT_GRACE_S = 3.0
#: 看门狗下限：子进程启动（导入模块）也要几秒
WATCHDOG_MIN_S = 60.0
#: 监控变量名：标识符或点路径（如 resp.voltage）
METRIC_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")

#: 老化任务参数默认值（scan_mode：扫码绑定 SN 后才能启动；时长与轮次为 0 表示不限；
#: stop_conditions：监控变量达到阈值就停止，rules 为空 = 不按变量值停止）
DEFAULT_JOB_CONFIG: dict[str, Any] = {
    "scan_mode": True,
    "interval_s": 5,
    "duration_minutes": 0,
    "max_cycles": 0,
    "fail_policy": "stop",
    "fail_limit": 0,
    "metrics": [],
    "stop_conditions": {"mode": "any", "cycles": 1, "rules": []},
}
#: 流程快照里每个测试项保留的字段
STEP_FIELDS = ("id", "name", "protocol", "comm", "timeout_ms", "retries", "on_fail", "actions")
#: 通道级连接方式：USB 直连（WinUSB）、串口（COM）、IP（TCP）；空 = 跟随流程自带/通讯项映射
ENDPOINT_MODES = {"usb", "serial", "tcp"}
#: 非 Carvera 流程里允许按通道切换串口 / IP 的通用通讯协议
GENERIC_ENDPOINT_PROTOCOLS = {"serial", "tcp", "wifi"}
#: 通道端点覆盖在子进程 comm_items 里使用的内部键（同一通道的所有目标引用共用一条连接）
CHANNEL_ENDPOINT_KEY = "__channel_endpoint__"
ENDPOINT_MODE_LABELS = {"usb": "USB 直连", "serial": "串口", "tcp": "IP"}
#: 接口返回的通道字段（数据库列）
CHANNEL_COLUMNS = (
    "channel_no", "sn", "status", "pid", "cycle_count", "pass_count", "fail_count", "first_fail_at",
    "first_fail_cycle", "last_cycle_at", "last_message", "started_at", "finished_at", "elapsed_s",
)
#: 通道状态的中文说明
STATUS_LABELS: dict[str, str] = {
    "IDLE": "未开始", "RUNNING": "运行中", "PASS": "通过", "FAIL": "失败", "STOPPED": "已停止",
    "ERROR": "异常", "INTERRUPTED": "已中断",
}
#: 清零通道统计的 SQL：回到未开始（解绑 SN 由调用方决定；带状态守卫，
#: 校验和写入之间通道被并发启动时清不动，调用方按 rowcount 收 409）
_RESET_SQL = (
    "UPDATE aging_channels SET status = 'IDLE', pid = NULL, cycle_count = 0, pass_count = 0, fail_count = 0, "
    "first_fail_at = NULL, first_fail_cycle = NULL, last_cycle_at = NULL, last_message = '已清空', "
    "last_values_json = '{}', stats_json = '{}', steps_json = '[]', elapsed_s = 0, started_at = NULL, "
    "finished_at = NULL WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'"
)


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


class AgingError(Exception):
    """老化业务错误：status_code 为应返回的 HTTP 状态码（422 参数不合法 / 404 不存在 / 409 状态冲突）。"""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _bounded(value: Any, label: str, low: float, high: float, *, integer: bool = False) -> Any:
    """数值参数的范围校验；布尔值、非数字、越界都报 422。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AgingError(f"{label}必须是数字")
    if not low <= value <= high:
        raise AgingError(f"{label}须在 {low:g}~{high:g} 之间")
    return int(value) if integer else float(value)


def _clean_stop_conditions(config: Any) -> dict[str, Any]:
    """校验并规范化“按变量值停止”：匹配方式（任一/全部）、连续轮数、规则列表（变量 + 方向 + 阈值）。

    阈值拒绝 NaN / 无穷 / 布尔值——NaN 与两头比较都是 False 的规则永远不会触发，还容易顺着
    接口存进库里，必须在保存时拦下。
    """
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise AgingError("停止条件格式不正确")
    mode = config.get("mode") or "any"
    if mode not in {"any", "all"}:
        raise AgingError("停止条件的匹配方式只能是“任一满足”或“全部满足”")
    cycles = _bounded(config.get("cycles", 1), "停止条件的连续轮数", 1, 10000, integer=True)
    rules = config.get("rules")
    if not isinstance(rules, list) or len(rules) > MAX_STOP_RULES:
        raise AgingError(f"停止条件最多 {MAX_STOP_RULES} 条规则")
    cleaned: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise AgingError("停止条件的每条规则须是对象：变量、方向、阈值")
        variable = rule.get("variable")
        if not isinstance(variable, str) or not METRIC_NAME.match(variable):
            raise AgingError("停止条件的变量名须是变量名（如 voltage、resp.voltage）")
        operator = rule.get("operator")
        if operator not in STOP_OPERATOR_LABELS:
            raise AgingError("停止条件的方向只能是“升到及以上（gte）”或“降到及以下（lte）”")
        value = rule.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise AgingError(f"停止条件「{variable}」的阈值必须是有效数字")
        cleaned.append({"variable": variable, "operator": operator, "value": float(value)})
    return {"mode": mode, "cycles": cycles, "rules": cleaned}


def extract_steps(definition: dict[str, Any]) -> list[dict[str, Any]]:
    """从流程定义里取出老化要循环执行的测试项（深拷贝的快照）。

    v1 步骤流程直接取 steps；v2 控制流只接受主流程里全是测试节点的顺序流程——
    含条件/循环/并行/子任务的流程没法按“一轮一轮”执行，提示另存一个只含测试项的流程。
    """
    steps = definition.get("steps")
    if not isinstance(steps, list) or not steps:
        raise AgingError("流程里没有测试项，不能用于老化")
    control_flow = int(definition.get("schema_version") or 1) >= 2
    collected: list[dict[str, Any]] = []
    for node in steps:
        if not isinstance(node, dict):
            raise AgingError("流程定义损坏：测试项不是对象")
        title = node.get("name") or node.get("id") or "未命名节点"
        if control_flow and node.get("type") != "test":
            raise AgingError(
                f"老化只支持按顺序执行的流程：「{title}」是控制节点（条件/循环/并行/子任务），"
                "请在流程编排里另存一个只含测试项的流程"
            )
        if node.get("disabled"):
            # 流程里屏蔽的测试项不执行：老化也不校验它的动作类型、不占用通讯资源
            continue
        actions = [action for action in node.get("actions") or [] if isinstance(action, dict)]
        if any(action.get("type") == "flash" for action in actions):
            raise AgingError(f"老化流程不支持固件烧录动作：「{title}」")
        if any(action.get("type") in {"confirm", "input", "camera_view"} for action in actions):
            # 老化通道是无人值守循环跑的：人工确认/输入/摄像头画面弹窗没有人点，通道会一直卡在等待里
            raise AgingError(f"老化流程不支持人工确认/人工输入/摄像头画面动作：「{title}」")
        if node.get("retry_ask"):
            # 失败后弹窗询问是否重测同样需要人点：无人值守的老化流程直接拒绝
            raise AgingError(f"老化流程不支持「失败后询问是否重测」：「{title}」")
        step = {key: copy.deepcopy(node.get(key)) for key in STEP_FIELDS}
        step["timeout_ms"] = int(step["timeout_ms"] or 5000)
        step["retries"] = int(step["retries"] or 0)
        step["on_fail"] = step["on_fail"] or "stop"
        collected.append(step)
    if not collected:
        raise AgingError("流程里的测试项都已屏蔽，没有可执行的老化测试项")
    return collected


def referenced_comms(steps: list[dict[str, Any]]) -> dict[str, str]:
    """流程里用到的通讯项：通讯项名字 → 协议类型（测试项没指定 comm 时就是该协议的内置项）。"""
    result: dict[str, str] = {}
    for step in steps:
        result.setdefault(str(step.get("comm") or step["protocol"]), str(step["protocol"]))
    return result


def watchdog_seconds(steps: list[dict[str, Any]], interval_s: float) -> float:
    """子进程多久没有消息算失联：按“一轮最坏耗时（每项超时 × 尝试次数 + 循环间隔）”的两倍估。"""
    worst = sum(int(step["timeout_ms"]) * (int(step["retries"]) + 1) for step in steps) / 1000 + interval_s
    return max(WATCHDOG_MIN_S, 2 * worst + 30)


def _variables_of(definition: dict[str, Any]) -> dict[str, Any]:
    variables = definition.get("variables")
    return copy.deepcopy(variables) if isinstance(variables, dict) else {}


class _Running:
    """一个运行中的通道子进程（服务端内存状态，不落库）。"""

    __slots__ = (
        "job_id", "channel_no", "sn", "process", "conn", "current_step", "current_step_name", "cycle",
        "last_beat", "watchdog_s", "stop_at", "resources",
    )

    def __init__(
        self, job_id: str, channel_no: int, sn: str, process: Any, conn: Any, watchdog_s: float,
        resources: dict[str, str] | None = None,
    ):
        self.job_id = job_id
        self.channel_no = channel_no
        self.sn = sn
        self.process = process
        self.conn = conn
        self.current_step: str | None = None
        self.current_step_name: str | None = None
        self.cycle = 0
        self.last_beat = time.monotonic()
        self.watchdog_s = watchdog_s
        self.stop_at: float | None = None
        # 本通道独占的通讯资源：资源标识 → 通讯项显示名（用于告诉别人“谁占着这个串口”）
        self.resources = resources or {}


def _spec_resources(spec: dict[str, Any]) -> dict[str, str]:
    """通道 spec 里实际用到的通讯资源：资源标识 → 通讯项显示名（内置仿真器之类不独占的不列）。"""
    resources: dict[str, str] = {}
    for name, item in (spec.get("comm_items") or {}).items():
        key = resource_key(item["protocol"], item["config"])
        if key:
            resources[key] = str(item.get("label") or name)
    return resources


class AgingManager:
    """老化管理器：任务/通道的数据维护，以及通道子进程的拉起、监视与结果落库。"""

    def __init__(self, database: Database):
        self.db = database
        # spawn：子进程重新解释器启动，不继承服务端的线程和连接状态
        self._ctx = multiprocessing.get_context("spawn")
        self._lock = threading.RLock()
        # 运行中的通道：(job_id, channel_no) → 子进程信息
        self._active: dict[tuple[str, int], _Running] = {}
        # 已校验、等待监视线程拉起进程的通道：(job_id, channel_no, spec)
        self._pending: list[tuple[str, int, dict[str, Any]]] = []
        # 监视线程正在拉起进程的通道（spawn 要一两秒，期间同样算“运行中”）
        self._spawning: dict[tuple[str, int], dict[str, Any]] = {}
        # 拉起过程中被要求停止的通道：进程一起来就让它退出，不进入运行表
        self._cancelled: set[tuple[str, int]] = set()
        # 已发停止命令、等待退出的“启动即取消”进程
        self._discarding: list[_Running] = []
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._stopped = threading.Event()

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        """服务启动：把上次异常退出时仍在运行的通道标为中断，并启动监视线程。"""
        self.recover()
        self.ensure_started()

    def recover(self) -> None:
        """服务重启把残留的 RUNNING 通道标为 INTERRUPTED（子进程在管道断开后会自行退出）。"""
        with self.db.transaction() as connection:
            jobs = [
                row["job_id"]
                for row in connection.execute("SELECT DISTINCT job_id FROM aging_channels WHERE status = 'RUNNING'")
            ]
            connection.execute(
                "UPDATE aging_channels SET status = 'INTERRUPTED', pid = NULL, finished_at = ?, last_message = ? "
                "WHERE status = 'RUNNING'",
                (utc_now(), "服务重启导致通道中断，可重新启动继续老化"),
            )
            self._sync_state(connection, jobs)

    @staticmethod
    def _sync_state(connection: sqlite3.Connection, job_ids: Any, *, deleted: bool = False) -> None:
        """把任务与通道的最新状态排进上传队列（主数据服务端）；入队失败不影响老化记录本身。"""
        from .hubsync import ingest as hub_ingest

        try:
            for job_id in dict.fromkeys(job_ids):
                hub_ingest.enqueue_aging_state(connection, job_id, deleted=deleted)
        except Exception:  # noqa: BLE001 - 同步失败不能回滚老化记录
            log_exception()

    def ensure_started(self) -> None:
        """启动监视线程（幂等）。服务启动时调用；没走 lifespan 的场合（如测试）首次启动通道时也会调用。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._stopped.clear()
            self._thread = threading.Thread(target=self._supervise, name="aging-supervisor", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        """服务停止：请所有通道停止并等一小会儿；仍不结束的进程强制结束。"""
        with self._lock:
            entries = list(self._active.values())
            for job_id, channel_no, _spec in self._pending:
                self._finish_row(job_id, channel_no, "STOPPED", "服务停止，通道未启动")
            self._pending.clear()
            for (job_id, channel_no), _spec in self._spawning.items():
                self._cancelled.add((job_id, channel_no))
                self._finish_row(job_id, channel_no, "STOPPED", "服务停止，通道未启动")
        for entry in entries:
            self._request_stop(entry)
        deadline = time.monotonic() + STOP_GRACE_S
        while time.monotonic() < deadline:
            with self._lock:
                if not self._active and not self._spawning:
                    break
            time.sleep(0.1)
        with self._lock:
            self._stopping = True
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(2)
        with self._lock:
            self._cancelled.clear()
            leftovers = list(self._active.values())
            discarded = list(self._discarding)
            self._discarding.clear()
        for entry in discarded:
            self._kill(entry)
            entry.conn.close()
            self._finish_cancelled(entry)
        for entry in leftovers:
            self._kill(entry)
            self._finish(entry, "STOPPED", "服务停止")

    def is_running(self, job_id: str, channel_no: int) -> bool:
        """通道是否正在运行（含排队等待与正在拉起进程）。"""
        key = (job_id, channel_no)
        with self._lock:
            return key in self._active or self._is_pending(job_id, channel_no)

    def _is_pending(self, job_id: str, channel_no: int) -> bool:
        key = (job_id, channel_no)
        # 被取消的旧进程只保留设备占用，不阻止同一通道重新排队（扫码和按钮一致）。
        return any((item[0], item[1]) == key for item in self._pending) or (
            key in self._spawning and key not in self._cancelled
        )

    # ---------------------------------------------------------------- 监视线程

    def _supervise(self) -> None:
        while True:
            with self._lock:
                if self._stopping:
                    break
            try:
                self._poll_once()
            except Exception:  # noqa: BLE001 - 监视线程不能退出：任何异常都记下来继续
                log_exception()
                time.sleep(0.2)
        self._stopped.set()

    def _poll_once(self) -> None:
        with self._lock:
            # 同一通道的重启可以立刻受理，但要等旧子进程回收完才能实际拉起。
            pending = [item for item in self._pending if item[:2] not in self._spawning]
            self._pending = [item for item in self._pending if item[:2] in self._spawning]
            # 取走的条目转到 _spawning：拉起进程期间对外的状态仍是“运行中”，停止请求能找到它
            for job_id, channel_no, spec in pending:
                self._spawning[(job_id, channel_no)] = spec
        for item in pending:
            self._spawn(item)
        self._reap_discarded()
        with self._lock:
            entries = list(self._active.values())
        if entries:
            by_conn = {id(entry.conn): entry for entry in entries}
            for ready in wait([entry.conn for entry in entries], timeout=0.5):
                self._drain(by_conn[id(ready)])
        else:
            time.sleep(0.2)
        now = time.monotonic()
        with self._lock:
            entries = list(self._active.values())
        for entry in entries:
            self._check(entry, now)

    def _spawn(self, item: tuple[str, int, dict[str, Any]]) -> None:
        """为通道拉起子进程（监视线程里执行，拉起较慢也不挡接口）。

        拉起期间如果收到过停止（通道在取消集合里），进程一起来就发停止命令并转入待回收列表，
        不进入运行表——否则会出现“界面显示已停止、设备还在跑”。
        """
        job_id, channel_no, spec = item
        key = (job_id, channel_no)
        parent_conn = child_conn = process = None
        try:
            parent_conn, child_conn = self._ctx.Pipe(duplex=True)
            process = self._ctx.Process(
                target=channel_worker_main, args=(child_conn, spec),
                name=f"aging-{channel_no}", daemon=True,
            )
            process.start()
            # 父进程必须关掉自己手里的子端：子进程退出后，父进程才能读到管道关闭
            child_conn.close()
        except Exception as exc:  # noqa: BLE001 - 拉起失败（依赖缺失、系统资源不足等）记到通道上
            for handle in (child_conn, parent_conn):
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
            log_exception()
            with self._lock:
                self._spawning.pop(key, None)
                cancelled = key in self._cancelled
                self._cancelled.discard(key)
            if not cancelled:
                self._finish_row(job_id, channel_no, "ERROR", f"通道进程启动失败：{exc}")
            return
        entry = _Running(
            job_id, channel_no, str(spec.get("sn") or ""), process, parent_conn,
            watchdog_seconds(spec["steps"], float(spec["settings"]["interval_s"])), _spec_resources(spec),
        )
        with self._lock:
            cancelled = key in self._cancelled
            if cancelled:
                # 保留资源占用直到旧进程退出，下一轮监督循环才会拉起同通道的新任务。
                self._discarding.append(entry)
            else:
                self._spawning.pop(key, None)
                self._active[key] = entry
        if cancelled:
            # 进程刚起来：直接发停止命令（它在第一轮开始前会先看停止标志），之后由 _reap_discarded 回收
            self._request_stop(entry)
            return
        self.db.execute(
            "UPDATE aging_channels SET pid = ?, last_message = ? WHERE job_id = ? AND channel_no = ? AND status = 'RUNNING'",
            (process.pid, "通道运行中", job_id, channel_no),
        )

    def _finish_cancelled(self, entry: _Running) -> None:
        key = (entry.job_id, entry.channel_no)
        with self._lock:
            # 停止请求已写 STOPPED，不能覆盖随后已重新入队的 RUNNING。
            self._spawning.pop(key, None)
            self._cancelled.discard(key)

    def _reap_discarded(self) -> None:
        """回收“启动即取消”的子进程：自行退出的关管道；超过宽限期仍不退的强制结束。"""
        now = time.monotonic()
        with self._lock:
            remaining: list[_Running] = []
            for entry in self._discarding:
                if entry.process is not None and entry.process.is_alive():
                    if now - (entry.stop_at or now) >= STOP_GRACE_S:
                        self._kill(entry)
                    remaining.append(entry)
                    continue  # 等实际退出后再允许重新占用设备
                try:
                    entry.conn.close()
                except OSError:
                    pass
                self._finish_cancelled(entry)
            self._discarding = remaining

    def _drain(self, entry: _Running) -> None:
        """读空子进程发来的消息；读到管道关闭说明子进程已退出。"""
        key = (entry.job_id, entry.channel_no)
        while self._active.get(key) is entry:
            try:
                if not entry.conn.poll(0):
                    return
                message = entry.conn.recv()
            except (EOFError, OSError):
                self._finish(entry, "ERROR", self._crash_message(entry))
                return
            self._handle(entry, message)

    def _handle(self, entry: _Running, message: Any) -> None:
        if not isinstance(message, dict):
            return
        entry.last_beat = time.monotonic()
        kind = message.get("t")
        if kind == MSG_STEP:
            entry.current_step = message.get("step")
            entry.current_step_name = message.get("name")
        elif kind == MSG_CYCLE_START:
            entry.cycle = int(message.get("cycle") or 0)
            entry.current_step = entry.current_step_name = None
        elif kind == MSG_CYCLE:
            self._record_cycle(entry, message)
        elif kind == "done":
            status = message.get("status")
            if status not in {"PASS", "FAIL", "STOPPED"}:
                status = "ERROR"
            detail = str(message.get("traceback") or "").strip().splitlines()
            text = str(message.get("message") or "")
            self._finish(entry, status, f"{text}（{detail[-1]}）" if detail else text[:500], message)

    @staticmethod
    def _crash_message(entry: _Running) -> str:
        code = entry.process.exitcode if entry.process is not None else "未知"
        return f"通道进程异常退出（退出码 {code}），请查看服务端控制台的输出"

    def _record_cycle(self, entry: _Running, message: dict[str, Any]) -> None:
        """一轮结束：写轮次记录并更新通道累计（同一事务）。失败/停止的轮次保存测试项明细，通过的只存数值。"""
        status = str(message.get("status") or "FAIL")
        now = utc_now()
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO aging_cycles(job_id, channel_no, cycle_no, sn, status, started_at, duration_ms, message, "
                "values_json, steps_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.job_id, entry.channel_no, int(message.get("cycle") or 0), entry.sn, status,
                    message.get("started_at") or now, int(message.get("duration_ms") or 0),
                    str(message.get("message") or "")[:500], json_dumps(message.get("values") or {}),
                    json_dumps(message.get("steps") or []) if status != "PASS" else None,
                ),
            )
            self._apply_summary(connection, entry, message, status)
            connection.execute(
                "UPDATE aging_channels SET last_cycle_at = ?, steps_json = ?, elapsed_s = ? "
                "WHERE job_id = ? AND channel_no = ?",
                (now, json_dumps(message.get("steps") or []), message.get("elapsed_s") or 0, entry.job_id, entry.channel_no),
            )
            # 主数据服务端：这一轮连同任务/通道快照入队；入队失败不影响老化记录本身
            try:
                from .hubsync import ingest as hub_ingest

                hub_ingest.enqueue_aging(connection, entry.job_id, entry.channel_no, int(cursor.lastrowid))
            except Exception:  # noqa: BLE001
                pass

    def _apply_summary(self, connection: sqlite3.Connection, entry: _Running, message: dict[str, Any], status: str) -> None:
        """把子进程报回的累计（轮次、失败、首个失败时间、监控变量统计）写到通道行。"""
        now = utc_now()
        connection.execute(
            "UPDATE aging_channels SET cycle_count = ?, pass_count = ?, fail_count = ?, "
            "first_fail_at = CASE WHEN ? = 'FAIL' THEN COALESCE(first_fail_at, ?) ELSE first_fail_at END, "
            "first_fail_cycle = CASE WHEN ? = 'FAIL' THEN COALESCE(first_fail_cycle, ?) ELSE first_fail_cycle END, "
            "last_message = ?, last_values_json = ?, stats_json = ? WHERE job_id = ? AND channel_no = ?",
            (
                int(message.get("cycle_count") or 0), int(message.get("pass_count") or 0),
                int(message.get("fail_count") or 0), status, now, status, int(message.get("cycle") or 0),
                str(message.get("message") or "")[:500], json_dumps(message.get("values") or {}),
                json_dumps(message.get("stats") or {}), entry.job_id, entry.channel_no,
            ),
        )

    def _finish(self, entry: _Running, status: str, message: str, summary: dict[str, Any] | None = None) -> None:
        """通道结束：写最终状态，回收进程与管道。"""
        key = (entry.job_id, entry.channel_no)
        with self._lock:
            if self._active.get(key) is not entry:
                return
            del self._active[key]
        try:
            with self.db.transaction() as connection:
                if summary:
                    self._apply_summary(connection, entry, summary, status)
                connection.execute(
                    "UPDATE aging_channels SET status = ?, last_message = ?, finished_at = ?, pid = NULL "
                    "WHERE job_id = ? AND channel_no = ?",
                    (status, message[:500], utc_now(), entry.job_id, entry.channel_no),
                )
                self._sync_state(connection, [entry.job_id])
        except Exception:  # noqa: BLE001 - 落库失败也要回收进程；原因打到控制台
            log_exception()
        try:
            entry.conn.close()
        except OSError:
            pass
        process = entry.process
        if process is not None:
            process.join(EXIT_GRACE_S)
            if process.is_alive():
                self._kill(entry)

    def _finish_row(self, job_id: str, channel_no: int, status: str, message: str) -> None:
        with self.db.transaction() as connection:
            changed = connection.execute(
                "UPDATE aging_channels SET status = ?, last_message = ?, finished_at = ?, pid = NULL "
                "WHERE job_id = ? AND channel_no = ? AND status = 'RUNNING'",
                (status, message, utc_now(), job_id, channel_no),
            ).rowcount
            if changed:
                self._sync_state(connection, [job_id])

    def _check(self, entry: _Running, now: float) -> None:
        """看门狗：进程没了 → 读完剩余消息后按异常退出；停止超时 → 强制结束；长时间无消息 → 判失联。"""
        process = entry.process
        if process is not None and not process.is_alive():
            self._drain(entry)
            if self._active.get((entry.job_id, entry.channel_no)) is entry:
                self._finish(entry, "ERROR", self._crash_message(entry))
            return
        if entry.stop_at is not None:
            if now - entry.stop_at > STOP_GRACE_S:
                self._kill(entry)
                self._finish(entry, "STOPPED", "通道进程未响应停止命令，已强制结束")
        elif now - entry.last_beat > entry.watchdog_s:
            self._kill(entry)
            self._finish(
                entry, "ERROR", f"通道进程超过 {int(entry.watchdog_s)} 秒没有响应，已强制结束（可能是驱动卡死）",
            )

    @staticmethod
    def _kill(entry: _Running) -> None:
        if entry.process is not None:
            try:
                entry.process.kill()
            except Exception:  # noqa: BLE001 - 进程可能刚好自己退出
                pass

    def _request_stop(self, entry: _Running) -> None:
        if entry.stop_at is not None:
            return
        entry.stop_at = time.monotonic()
        try:
            entry.conn.send({"cmd": "stop"})
        except (OSError, EOFError):
            pass

    # ---------------------------------------------------------------- 任务与通道数据

    def _job_row(self, job_id: str) -> sqlite3.Row:
        row = self.db.one("SELECT * FROM aging_jobs WHERE id = ?", (job_id,))
        if row is None:
            raise AgingError("老化任务不存在", 404)
        return row

    def _channel_row(self, job_id: str, channel_no: int) -> sqlite3.Row:
        row = self.db.one("SELECT * FROM aging_channels WHERE job_id = ? AND channel_no = ?", (job_id, channel_no))
        if row is None:
            raise AgingError("通道不存在", 404)
        return row

    def _ensure_idle(self, job_id: str, channel_no: int) -> sqlite3.Row:
        """取通道行并确认没在运行（接口线程调用，启动前的复检在事务里再做一次）。"""
        row = self._channel_row(job_id, channel_no)
        if row["status"] == "RUNNING" or self.is_running(job_id, channel_no):
            raise AgingError("通道正在运行，请先停止", 409)
        return row

    def _validate_sn(self, sn: str) -> str:
        """按工位策略的 SN 正则做完整匹配校验。"""
        sn = str(sn or "").strip()
        if not sn:
            raise AgingError("SN 不能为空")
        pattern = self.db.setting("sn_pattern", DEFAULT_SETTINGS["sn_pattern"])
        try:
            matched = regex_within_limit(pattern, sn, full=True) is not None
        except re.error as exc:
            raise AgingError("SN 校验规则配置无效", 500) from exc
        except ValueError as exc:  # 升级前存下的 SN 规则回溯量会失控：不去匹配
            raise AgingError(f"SN 校验规则有回溯风险，请在系统设置里简化：{exc}", 500) from exc
        if not matched:
            raise AgingError(f"SN 格式不符合规则：{pattern}")
        return sn

    @staticmethod
    def _clean_config(config: dict[str, Any] | None) -> dict[str, Any]:
        """校验并规范化老化参数（缺省项取默认值）。"""
        merged = {**DEFAULT_JOB_CONFIG, **(config or {})}
        merged["scan_mode"] = bool(merged["scan_mode"])
        merged["interval_s"] = _bounded(merged["interval_s"], "循环间隔", 1, 3600)
        merged["duration_minutes"] = _bounded(merged["duration_minutes"], "运行时长", 0, 525600, integer=True)
        merged["max_cycles"] = _bounded(merged["max_cycles"], "循环次数", 0, 100_000_000, integer=True)
        if merged["fail_policy"] not in {"stop", "continue"}:
            raise AgingError("失败处理只能是“遇失败即停”或“继续运行”")
        merged["fail_limit"] = _bounded(merged["fail_limit"], "失败次数上限", 0, 1_000_000, integer=True)
        metrics = merged["metrics"]
        if (
            not isinstance(metrics, list) or len(metrics) > MAX_METRICS
            or not all(isinstance(name, str) and METRIC_NAME.match(name) for name in metrics)
        ):
            raise AgingError(f"监控变量须是最多 {MAX_METRICS} 个变量名（如 voltage、resp.voltage）")
        merged["metrics"] = list(dict.fromkeys(metrics))
        merged["stop_conditions"] = _clean_stop_conditions(merged["stop_conditions"])
        return merged

    def _protocol_label(self, protocol_type: str) -> str:
        info = protocol_type_info(protocol_type)
        return info["label"] if info else protocol_type

    def _comm_catalog(self) -> dict[str, dict[str, str]]:
        """全部通讯项：名字 → {protocol, label}。"""
        catalog: dict[str, dict[str, str]] = {}
        for row in self.db.all("SELECT name, label, protocol FROM protocol_configs"):
            protocol_type = row["protocol"] or row["name"]
            catalog[row["name"]] = {
                "protocol": protocol_type,
                "label": row["label"] or self._protocol_label(protocol_type),
            }
        return catalog

    def flow_preview(self, script_id: int) -> dict[str, Any]:
        """流程能否用于老化：取测试项、用到的通讯项、可作为监控变量的变量名。"""
        row = self.db.one("SELECT * FROM scripts WHERE id = ?", (script_id,))
        if row is None:
            raise AgingError("测试流程不存在", 404)
        definition = json.loads(row["definition_json"])
        preview: dict[str, Any] = {
            "script_id": row["id"], "name": row["name"], "version": row["version"], "enabled": bool(row["enabled"]),
            "supported": True, "message": "",
        }
        try:
            steps = extract_steps(definition)
        except AgingError as exc:
            return {**preview, "supported": False, "message": str(exc)}
        # 监控变量候选：数值型的流程变量，以及动作里保存的变量（request/receive/execute 的 save_as、
        # set 与 extract（文本提数）的 variable——文本提数存的一般正是要盯的那个数）
        candidates: list[str] = []
        for name, value in _variables_of(definition).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                candidates.append(name)
        for step in steps:
            for action in step["actions"]:
                if action.get("type") == "read_signals":
                    # 设备信号存在运行上下文的 signals 字典里，监控变量用点路径引用
                    for key in action.get("signals") or []:
                        name = f"signals.{key}"
                        if isinstance(key, str) and name not in candidates:
                            candidates.append(name)
                    continue
                stores_variable = action.get("type") in {"set", "extract"}
                name = action.get("variable") if stores_variable else action.get("save_as")
                if isinstance(name, str) and name and name not in candidates:
                    candidates.append(name)
        catalog = self._comm_catalog()
        return {
            **preview,
            "steps": [{key: step.get(key) for key in ("id", "name", "protocol", "comm")} for step in steps],
            "comms": [
                {"name": name, "protocol": protocol, "label": catalog.get(name, {}).get("label", name)}
                for name, protocol in referenced_comms(steps).items()
            ],
            "variables": candidates,
        }

    def _channel_flow(self, job: sqlite3.Row, channel: sqlite3.Row) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """通道生效的流程：通道自己选了流程就用设置时固化的快照，否则用任务的流程快照。返回 (steps, variables)。"""
        if channel["flow_json"]:
            flow = json.loads(channel["flow_json"])
            return flow["steps"], flow.get("variables") or {}
        return json.loads(job["steps_json"]), json.loads(job["variables_json"] or "{}")

    @staticmethod
    def _endpoint_target_refs(steps: list[dict[str, Any]], mode: str) -> list[str]:
        """通道连接方式作用到流程里的哪些通讯引用：优先 Carvera 通讯项，否则通用串口/TCP 通讯项。"""
        refs = referenced_comms(steps)
        carvera_refs = [name for name, protocol in refs.items() if protocol == "carvera"]
        if carvera_refs:
            return carvera_refs
        if mode == "usb":
            raise AgingError("USB 直连（WinUSB）仅支持 Carvera/Makera 协议流程；当前流程请选择串口或 IP")
        generic_refs = [name for name, protocol in refs.items() if protocol in GENERIC_ENDPOINT_PROTOCOLS]
        if not generic_refs:
            raise AgingError("当前流程没有可切换连接方式的通讯项（支持 Carvera 设备、串口或 TCP 流程）")
        return generic_refs

    def _base_comm_config(self, reference: str) -> dict[str, Any]:
        row = self.db.one("SELECT config_json FROM protocol_configs WHERE name = ?", (reference,))
        return json.loads(row["config_json"]) if row else {}

    def _endpoint_item(
        self, endpoint: dict[str, Any], reference: str, ref_protocol: str, sn: str,
    ) -> tuple[str, dict[str, Any], str]:
        """把通道端点配置转成 (实际协议类型, 通讯配置, 显示名)，保留流程通讯项的非连接参数与编解码设置。"""
        mode = endpoint["mode"]
        base = {**DEFAULT_PROTOCOL_CONFIGS.get(ref_protocol, {}), **self._base_comm_config(reference)}
        if ref_protocol == "carvera":
            config = dict(base)
            config["transport"] = mode
            if mode == "serial":
                config["port"] = endpoint["port"]
                if endpoint.get("baudrate") is not None:
                    config["baudrate"] = endpoint["baudrate"]
                address = f"{config['port']} @ {config.get('baudrate', 115200)}"
            elif mode == "tcp":
                config["host"] = endpoint["host"]
                config["tcp_port"] = endpoint["tcp_port"]
                address = f"{config['host']}:{config['tcp_port']}"
            else:
                if endpoint.get("usb_serial"):
                    config["usb_serial"] = endpoint["usb_serial"]
                else:
                    config.pop("usb_serial", None)
                address = f"序列号 {config['usb_serial']}" if config.get("usb_serial") else "默认第一台（多台同型号需填序列号）"
            if sn:
                # 复用驱动已有的 expected_sn 开机核验，防止 COM/IP 换绑后把 A 机结果记到 B 机名下
                config["expected_sn"] = sn
            return "carvera", config, f"{ENDPOINT_MODE_LABELS[mode]} {address}"

        target_protocol = "serial" if mode == "serial" else "tcp"
        defaults = DEFAULT_PROTOCOL_CONFIGS[target_protocol]
        config = {key: copy.deepcopy(value) for key, value in base.items() if key in defaults}
        config = {**defaults, **config}
        if mode == "serial":
            config["port"] = endpoint["port"]
            if endpoint.get("baudrate") is not None:
                config["baudrate"] = endpoint["baudrate"]
            address = f"{config['port']} @ {config.get('baudrate', 115200)}"
        else:
            config["host"] = endpoint["host"]
            config["port"] = endpoint["tcp_port"]
            address = f"{config['host']}:{config['port']}"
        return target_protocol, config, f"{ENDPOINT_MODE_LABELS[mode]} {address}"

    def _channel_steps(self, job: sqlite3.Row, channel: sqlite3.Row) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """按通道连接方式 / 通讯项映射替换测试项通讯项，并快照实际通讯配置（给子进程）。

        通道选了连接方式（USB/串口/IP）时，它优先于通讯项映射作用到目标通讯引用上；
        流程里其余通讯引用（如额外的串口仪表）仍按原通讯项映射处理。通道默认流程本身不变。
        """
        mapping = json.loads(channel["comm_json"] or "{}")
        endpoint = self._row_endpoint(channel)
        steps, _variables = self._channel_flow(job, channel)
        endpoint_mode = str(endpoint.get("mode") or "")
        target_refs = set(self._endpoint_target_refs(steps, endpoint_mode)) if endpoint_mode else set()
        refs = referenced_comms(steps)
        endpoint_item: tuple[str, dict[str, Any], str] | None = None
        if target_refs:
            first_ref = next(ref for ref in refs if ref in target_refs)
            endpoint_item = self._endpoint_item(endpoint, first_ref, refs[first_ref], str(channel["sn"] or ""))

        comm_items: dict[str, dict[str, Any]] = {}
        resolved: list[dict[str, Any]] = []
        for step in steps:
            reference = str(step.get("comm") or step["protocol"])
            if reference in target_refs and endpoint_item is not None:
                target_protocol, target_config, target_label = endpoint_item
                comm_items[CHANNEL_ENDPOINT_KEY] = {
                    "protocol": target_protocol, "config": copy.deepcopy(target_config), "label": target_label,
                }
                resolved.append({**step, "comm": CHANNEL_ENDPOINT_KEY, "protocol": target_protocol})
                continue
            actual = mapping.get(reference, reference)
            row = self.db.one("SELECT label, protocol, config_json FROM protocol_configs WHERE name = ?", (actual,))
            if row is None:
                raise AgingError(f"通道 {channel['channel_no']} 要用的通讯项「{actual}」不存在，请重新选择", 409)
            if actual not in comm_items:
                protocol_type = row["protocol"] or actual
                # 带上显示名：提示“谁占着串口”时用显示名，比 serial_2 这种内部名好认
                comm_items[actual] = {
                    "protocol": protocol_type, "config": json.loads(row["config_json"]),
                    "label": row["label"] or self._protocol_label(protocol_type),
                }
            resolved.append({**step, "comm": actual})
        return resolved, comm_items

    @staticmethod
    def _row_endpoint(channel: sqlite3.Row) -> dict[str, Any]:
        keys = channel.keys()
        return json.loads(channel["endpoint_json"] or "{}") if "endpoint_json" in keys else {}

    def _flow_comms(self, catalog: dict[str, dict[str, str]], steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """一份流程用到的通讯项，以及同类型下可替换成的通讯项（流程卡片上的通讯项下拉数据）。"""
        return [
            {
                "name": name, "protocol": protocol, "label": catalog.get(name, {}).get("label", name),
                "options": [
                    {"name": item_name, "label": meta["label"]}
                    for item_name, meta in catalog.items() if meta["protocol"] == protocol
                ],
            }
            for name, protocol in referenced_comms(steps).items()
        ]

    def _channel_dict(self, row: sqlite3.Row, job: sqlite3.Row, catalog: dict[str, dict[str, str]]) -> dict[str, Any]:
        """通道行 → 接口返回：解析 JSON 列、补上监控变量平均值，叠加运行中进程的实时状态。"""
        data = {key: row[key] for key in CHANNEL_COLUMNS}
        data["comm"] = json.loads(row["comm_json"] or "{}")
        data["endpoint"] = self._row_endpoint(row)
        data["values"] = json.loads(row["last_values_json"] or "{}")
        data["stats"] = {
            name: {
                "min": entry.get("min"), "max": entry.get("max"), "count": entry.get("count", 0),
                "avg": round(entry["sum"] / entry["count"], 9) if entry.get("count") else None,
            }
            for name, entry in json.loads(row["stats_json"] or "{}").items()
        }
        data["steps"] = json.loads(row["steps_json"] or "[]")
        # 通道的流程：跟随任务（custom=False，flow_comms 用任务级的，不重复下发）或自己另选的快照
        custom = bool(row["flow_json"])
        data["flow"] = {
            "script_id": row["script_id"], "script_name": row["script_name"],
            "script_version": row["script_version"], "custom": custom,
        }
        data["flow_comms"] = self._flow_comms(catalog, self._channel_flow(job, row)[0]) if custom else None
        key = (row["job_id"], row["channel_no"])
        with self._lock:
            entry = self._active.get(key)
            pending = self._is_pending(*key)
        data["running"] = entry is not None
        data["pending"] = pending
        data["current_step"] = entry.current_step if entry else None
        data["current_step_name"] = entry.current_step_name if entry else None
        data["stopping"] = bool(entry and entry.stop_at is not None)
        return data

    def _job_dict(self, row: sqlite3.Row, channels: list[sqlite3.Row] | None = None) -> dict[str, Any]:
        """任务行 → 接口返回（含通道列表、汇总计数、流程用到的通讯项及可替换项）。"""
        job = dict(row)
        steps = json.loads(job.pop("steps_json"))
        job.pop("variables_json")
        config = json.loads(job.pop("config_json"))
        if channels is None:
            channels = self.db.all("SELECT * FROM aging_channels WHERE job_id = ? ORDER BY channel_no", (job["id"],))
        counts = {"running": 0, "idle": 0, "pass": 0, "fail": 0, "stopped": 0}
        for channel in channels:
            if channel["status"] == "RUNNING":
                counts["running"] += 1
            elif channel["status"] == "IDLE":
                counts["idle"] += 1
            elif channel["status"] == "PASS":
                counts["pass"] += 1
            elif channel["status"] in {"FAIL", "ERROR"}:
                counts["fail"] += 1
            else:
                counts["stopped"] += 1
        catalog = self._comm_catalog()
        return {
            **job,
            "script": {"id": row["script_id"], "name": row["script_name"], "version": row["script_version"]},
            "config": config,
            "steps": [{key: step.get(key) for key in ("id", "name", "protocol", "comm")} for step in steps],
            "flow_comms": self._flow_comms(catalog, steps),
            "channels": [self._channel_dict(channel, row, catalog) for channel in channels],
            "summary": {"total": len(channels), **counts},
            "status": "RUNNING" if counts["running"] else ("IDLE" if counts["idle"] == len(channels) else "FINISHED"),
        }

    # ---------------------------------------------------------------- 任务维护（接口调用）

    def list_jobs(self) -> list[dict[str, Any]]:
        """任务列表：每条带通道汇总计数；内存里运行中的通道也计入。

        不取 steps_json / variables_json（单份可达几十 KB，以前是拖出来再扔掉）：
        列表页只显示任务与通道汇总，流程快照走单个任务的详情接口。老化页每 8 秒拉一次全量。
        """
        rows = self.db.all(
            "SELECT j.id, j.name, j.product_model, j.script_id, j.script_version, j.script_name, j.config_json, "
            "j.operator, j.created_at, COUNT(c.channel_no) AS total, "
            "COALESCE(SUM(c.status = 'RUNNING'), 0) AS running, COALESCE(SUM(c.status = 'IDLE'), 0) AS idle, "
            "COALESCE(SUM(c.status = 'PASS'), 0) AS pass, COALESCE(SUM(c.status IN ('FAIL', 'ERROR')), 0) AS fail, "
            "COALESCE(SUM(c.status IN ('STOPPED', 'INTERRUPTED')), 0) AS stopped, "
            "COALESCE(SUM(c.cycle_count), 0) AS cycle_total, COALESCE(SUM(c.fail_count), 0) AS fail_total "
            "FROM aging_jobs j LEFT JOIN aging_channels c ON c.job_id = j.id "
            "GROUP BY j.id ORDER BY j.created_at DESC, j.rowid DESC"
        )
        jobs = []
        for row in rows:
            job = dict(row)
            job["config"] = json.loads(job.pop("config_json"))
            job["script"] = {"id": row["script_id"], "name": row["script_name"], "version": row["script_version"]}
            job["summary"] = {
                key: row[key] for key in ("total", "running", "idle", "pass", "fail", "stopped")
            }
            job["cycles"] = row["cycle_total"]
            job["fails"] = row["fail_total"]
            job["status"] = (
                "RUNNING" if row["running"] else ("IDLE" if row["idle"] == row["total"] else "FINISHED")
            )
            jobs.append(job)
        return jobs

    def create_job(self, *, name: str, script_id: int, channels: int, config: dict[str, Any] | None, operator: str) -> dict[str, Any]:
        """新建老化任务：校验流程能否用于老化，固化流程快照，按通道数建通道。"""
        name = str(name or "").strip()
        if not name or len(name) > 64:
            raise AgingError("任务名称不能为空，且不超过 64 个字符")
        if isinstance(channels, bool) or not isinstance(channels, int) or not 1 <= channels <= MAX_CHANNELS:
            raise AgingError(f"通道数须为 1~{MAX_CHANNELS} 的整数")
        config = self._clean_config(config)
        script = self.db.one("SELECT * FROM scripts WHERE id = ?", (script_id,))
        if script is None or not script["enabled"]:
            raise AgingError("测试流程不存在或已停用", 404)
        definition = json.loads(script["definition_json"])
        steps = extract_steps(definition)
        job_id = new_id("aging")
        now = utc_now()
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO aging_jobs(id, name, product_model, script_id, script_version, script_name, steps_json, "
                "variables_json, config_json, operator, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id, name, script["product_model"], script["id"], script["version"], script["name"],
                    json_dumps(steps), json_dumps(_variables_of(definition)), json_dumps(config), operator, now,
                ),
            )
            connection.executemany(
                "INSERT INTO aging_channels(job_id, channel_no) VALUES (?, ?)",
                [(job_id, number) for number in range(1, channels + 1)],
            )
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._job_dict(self._job_row(job_id))

    def update_job(self, job_id: str, *, name: str | None, config: dict[str, Any] | None) -> dict[str, Any]:
        """改任务名称/老化参数：运行中的通道按启动时的参数跑完，新参数对之后启动的通道生效。"""
        self._job_row(job_id)
        changes: list[str] = []
        params: list[Any] = []
        if name is not None:
            name = name.strip()
            if not name or len(name) > 64:
                raise AgingError("任务名称不能为空，且不超过 64 个字符")
            changes.append("name = ?")
            params.append(name)
        if config is not None:
            changes.append("config_json = ?")
            params.append(json_dumps(self._clean_config(config)))
        if changes:
            params.append(job_id)
            with self.db.transaction() as connection:
                connection.execute(f"UPDATE aging_jobs SET {', '.join(changes)} WHERE id = ?", tuple(params))
                self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> None:
        """删除任务及其通道与轮次记录；还有通道在运行时拒绝。"""
        self._job_row(job_id)
        with self._lock:
            busy = any(key[0] == job_id for key in (*self._active, *self._spawning)) or any(
                item[0] == job_id for item in self._pending
            )
        if busy or self.db.one("SELECT 1 FROM aging_channels WHERE job_id = ? AND status = 'RUNNING' LIMIT 1", (job_id,)):
            raise AgingError("请先停止该任务的全部通道再删除", 409)
        with self.db.transaction() as connection:
            # 先把“任务已删除”排进上传队列（要在删数据之前取快照），服务器跟着删并留墓碑
            self._sync_state(connection, [job_id], deleted=True)
            connection.execute("DELETE FROM aging_cycles WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM aging_jobs WHERE id = ?", (job_id,))

    def add_channels(self, job_id: str, count: int) -> dict[str, Any]:
        """给任务追加通道（编号接着现有最大号往后排）。"""
        self._job_row(job_id)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_CHANNELS:
            raise AgingError(f"每次添加的通道数须为 1~{MAX_CHANNELS} 的整数")
        row = self.db.one("SELECT COUNT(*) AS total, COALESCE(MAX(channel_no), 0) AS top FROM aging_channels WHERE job_id = ?", (job_id,))
        if row["total"] + count > MAX_CHANNELS:
            raise AgingError(f"一个任务最多 {MAX_CHANNELS} 个通道，当前已有 {row['total']} 个")
        with self.db.transaction() as connection:
            connection.executemany(
                "INSERT INTO aging_channels(job_id, channel_no) VALUES (?, ?)",
                [(job_id, number) for number in range(row["top"] + 1, row["top"] + count + 1)],
            )
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def remove_channel(self, job_id: str, channel_no: int) -> dict[str, Any]:
        """删除从未启动过的通道（保持其余通道编号不变）。"""
        row = self._channel_row(job_id, channel_no)
        if row["status"] != "IDLE" or row["cycle_count"] or self.is_running(job_id, channel_no):
            raise AgingError("只能删除从未启动过的通道；已有记录的通道请用“清空”", 409)
        # 校验和删除之间通道可能被并发启动（扫码上通道抢了这个通道）：状态守卫兜底，删不动收 409
        with self.db.transaction() as connection:
            removed = connection.execute(
                "DELETE FROM aging_channels WHERE job_id = ? AND channel_no = ? AND status = 'IDLE' AND cycle_count = 0",
                (job_id, channel_no),
            ).rowcount
            if not removed:
                raise AgingError("通道状态已变化（可能刚被扫码上通道），请刷新后重试", 409)
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def set_comm(self, job_id: str, channel_no: int, mapping: dict[str, Any]) -> dict[str, Any]:
        """设置通道的通讯项映射：流程里的某个通讯项在本通道用哪个同类型的通讯项代替；留空表示不替换。"""
        job = self._job_row(job_id)
        channel = self._ensure_idle(job_id, channel_no)
        # 通道自己选了流程的话，映射的“流程里的通讯项”按它自己的快照校验
        refs = referenced_comms(self._channel_flow(job, channel)[0])
        cleaned: dict[str, str] = {}
        for ref, target in (mapping or {}).items():
            if ref not in refs:
                raise AgingError(f"流程里没有用到通讯项「{ref}」")
            target = str(target or "").strip()
            if not target:
                continue
            row = self.db.one("SELECT protocol FROM protocol_configs WHERE name = ?", (target,))
            if row is None:
                raise AgingError(f"通讯项「{target}」不存在")
            if (row["protocol"] or target) != refs[ref]:
                raise AgingError(f"通讯项「{target}」不是{self._protocol_label(refs[ref])}类型，不能用于本流程")
            cleaned[ref] = target
        # 校验和写入之间通道可能被并发启动：状态守卫 + rowcount 兜底 409，不给运行中的通道换映射
        if not self.db.execute(
            "UPDATE aging_channels SET comm_json = ? WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'",
            (json_dumps(cleaned), job_id, channel["channel_no"]),
        ):
            raise AgingError("通道正在运行，请先停止", 409)
        return self.get_job(job_id)

    def _clean_endpoint(
        self, job: sqlite3.Row, channel: sqlite3.Row, endpoint: dict[str, Any],
    ) -> dict[str, Any]:
        """校验并规范化通道连接方式：mode 为空表示清除，回到流程自带 / 通讯项映射。"""
        if not isinstance(endpoint, dict):
            raise AgingError("连接方式参数格式不正确")
        mode = str(endpoint.get("mode") or "").strip()
        if not mode:
            return {}
        if mode not in ENDPOINT_MODES:
            raise AgingError("连接方式只能是 USB 直连（usb）、串口（serial）或 IP（tcp）")
        steps, _variables = self._channel_flow(job, channel)
        target_refs = self._endpoint_target_refs(steps, mode)
        base = self._base_comm_config(target_refs[0])
        if mode == "serial":
            port = str(endpoint.get("port") or "").strip()
            if not port:
                raise AgingError("选择串口时必须填写或选择串口号（如 COM5）")
            cleaned: dict[str, Any] = {"mode": mode, "port": port}
            baudrate = endpoint.get("baudrate")
            if baudrate is not None and baudrate != "":
                if isinstance(baudrate, bool) or not isinstance(baudrate, int) or not 1200 <= baudrate <= 4000000:
                    raise AgingError("波特率须为 1200~4000000 的整数")
                cleaned["baudrate"] = baudrate
            return cleaned
        if mode == "tcp":
            host = str(endpoint.get("host") or "").strip()
            if not host or any(char.isspace() for char in host):
                raise AgingError("选择 IP 时必须填写设备 IP 地址或主机名（不能包含空格）")
            candidate_port = base.get("tcp_port", base.get("port"))
            default_port = candidate_port if isinstance(candidate_port, int) and not isinstance(candidate_port, bool) else 2222
            tcp_port = endpoint.get("tcp_port")
            if tcp_port is None or tcp_port == "":
                tcp_port = default_port
            if isinstance(tcp_port, bool) or not isinstance(tcp_port, int) or not 1 <= tcp_port <= 65535:
                raise AgingError("TCP 端口须为 1~65535 的整数")
            return {"mode": mode, "host": host, "tcp_port": tcp_port}
        usb_serial = str(endpoint.get("usb_serial") or "").strip()
        cleaned = {"mode": mode}
        if usb_serial:
            cleaned["usb_serial"] = usb_serial
        return cleaned

    def set_endpoint(self, job_id: str, channel_no: int, endpoint: dict[str, Any]) -> dict[str, Any]:
        """设置通道连接方式（USB 直连 / 串口 / IP）；所有通道仍可共用任务的默认流程快照。"""
        job = self._job_row(job_id)
        channel = self._ensure_idle(job_id, channel_no)
        cleaned = self._clean_endpoint(job, channel, endpoint)
        with self.db.transaction() as connection:
            changed = connection.execute(
                "UPDATE aging_channels SET endpoint_json = ? WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'",
                (json_dumps(cleaned), job_id, channel_no),
            ).rowcount
            if not changed:
                raise AgingError("通道正在运行，请先停止", 409)
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def set_script(self, job_id: str, channel_no: int, script_id: int | None) -> dict[str, Any]:
        """给通道单独选流程（script_id 为 None 表示清除，回到跟随任务流程）：设置时固化流程快照。

        换了流程，之前按旧流程设置的通讯项映射就对不上了，一并清空（通讯项在界面上重新选“流程自带”或另选）。
        """
        self._job_row(job_id)
        channel = self._ensure_idle(job_id, channel_no)
        if script_id is None or script_id == 0:
            # 校验和写入之间通道可能被并发启动：状态守卫 + rowcount 兜底 409
            with self.db.transaction() as connection:
                if not connection.execute(
                    "UPDATE aging_channels SET script_id = NULL, script_name = NULL, script_version = NULL, "
                    "flow_json = '', comm_json = '{}' WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'",
                    (job_id, channel["channel_no"]),
                ).rowcount:
                    raise AgingError("通道正在运行，请先停止", 409)
                self._sync_state(connection, [job_id])
            return self.get_job(job_id)
        script = self.db.one("SELECT * FROM scripts WHERE id = ?", (script_id,))
        if script is None or not script["enabled"]:
            raise AgingError("测试流程不存在或已停用", 404)
        definition = json.loads(script["definition_json"])
        # 设置时就校验并固化快照：之后这个流程被改/停用/删除都不影响已设置的通道，启动时也不再依赖它
        steps = extract_steps(definition)
        flow = {"steps": steps, "variables": _variables_of(definition)}
        with self.db.transaction() as connection:
            if not connection.execute(
                "UPDATE aging_channels SET script_id = ?, script_name = ?, script_version = ?, flow_json = ?, "
                "comm_json = '{}' WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'",
                (script["id"], script["name"], script["version"], json_dumps(flow), job_id, channel["channel_no"]),
            ).rowcount:
                raise AgingError("通道正在运行，请先停止", 409)
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def bind_sn(self, job_id: str, channel_no: int, sn: str) -> dict[str, Any]:
        """给通道绑定 SN（手工输入代替扫码）：换了 SN 就清掉上一台的统计，轮次记录仍按 SN 留档。"""
        job = self._job_row(job_id)
        channel = self._channel_row(job_id, channel_no)
        if not json.loads(job["config_json"]).get("scan_mode"):
            raise AgingError("该任务是不扫码模式，不需要绑定 SN", 409)
        sn = self._validate_sn(sn)
        # 查重、通道状态复核与写入放在同一把锁、同一个写事务里：两个人同时把同一个 SN 绑到两个通道时，后到的会被拒绝
        with self._lock, self.db.transaction() as connection:
            current = connection.execute(
                "SELECT status, sn FROM aging_channels WHERE job_id = ? AND channel_no = ?", (job_id, channel["channel_no"])
            ).fetchone()
            if current is None:
                raise AgingError("通道不存在", 404)
            if current["status"] == "RUNNING" or self._is_pending(job_id, channel_no):
                raise AgingError("通道正在运行，请先停止", 409)
            if sn == (current["sn"] or ""):
                return self.get_job(job_id)
            duplicate = connection.execute(
                "SELECT channel_no FROM aging_channels WHERE job_id = ? AND sn = ? AND channel_no != ?",
                (job_id, sn, channel["channel_no"]),
            ).fetchone()
            if duplicate is not None:
                raise AgingError(f"该 SN 已绑定在通道 {duplicate['channel_no']}", 409)
            # 同一个通道换了一台产品：统计从零开始，回到未开始
            connection.execute(_RESET_SQL, (job_id, channel["channel_no"]))
            connection.execute(
                "UPDATE aging_channels SET sn = ? WHERE job_id = ? AND channel_no = ?",
                (sn, job_id, channel["channel_no"]),
            )
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    def reset_channel(self, job_id: str, channel_no: int) -> dict[str, Any]:
        """清空通道：解绑 SN、统计清零、回到未开始（已记录的轮次不删）。"""
        channel = self._ensure_idle(job_id, channel_no)
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE aging_channels SET sn = NULL WHERE job_id = ? AND channel_no = ? AND status != 'RUNNING'",
                (job_id, channel["channel_no"]),
            )
            # 校验和写入之间通道可能被并发启动（扫码上通道等）：守卫让写入清不动，按 rowcount 补 409
            if not connection.execute(_RESET_SQL, (job_id, channel["channel_no"])).rowcount:
                raise AgingError("通道正在运行，请先停止", 409)
            self._sync_state(connection, [job_id])
        return self.get_job(job_id)

    # ---------------------------------------------------------------- 启动 / 停止

    def _launch(self, job: sqlite3.Row, channel: sqlite3.Row, *, sn: str | None, reset: bool, operator: str) -> None:
        """启动一个通道：校验 → 固化子进程 spec → 锁内做资源检查、事务内复检并标 RUNNING、登记 → 交给监视线程拉起进程。"""
        number = channel["channel_no"]
        config = json.loads(job["config_json"])
        sn = sn if sn is not None else (channel["sn"] or "")
        if config.get("scan_mode") and not sn:
            raise AgingError(f"扫码模式：通道 {number} 还没有绑定 SN，请先扫码", 409)
        steps, comm_items = self._channel_steps(job, channel)
        variables = self._channel_flow(job, channel)[1]
        # 停止条件的变量自动并入监控变量：条件要能算就得每轮取到值，取到的值也顺手进了趋势曲线，
        # 之后回看“为什么停了”有据可查
        metrics = list(config.get("metrics") or [])
        for rule in (config.get("stop_conditions") or {}).get("rules") or []:
            if rule["variable"] not in metrics:
                metrics.append(rule["variable"])
        spec = {
            "job_id": job["id"], "channel_no": number, "sn": sn, "product_model": job["product_model"],
            "station": str(self.db.setting("station_id", DEFAULT_SETTINGS["station_id"])),
            "operator": operator,
            "steps": steps, "variables": variables, "comm_items": comm_items,
            "settings": {
                "interval_s": config["interval_s"], "duration_s": config["duration_minutes"] * 60,
                "max_cycles": config["max_cycles"], "fail_policy": config["fail_policy"],
                "fail_limit": config["fail_limit"],
            },
            "stop_conditions": config.get("stop_conditions") or {"mode": "any", "cycles": 1, "rules": []},
            "metrics": metrics,
            "start_cycle": 0 if reset else int(channel["cycle_count"]) + 1,
            "pass_count": 0 if reset else int(channel["pass_count"]),
            "fail_count": 0 if reset else int(channel["fail_count"]),
            "elapsed_s": 0.0 if reset else float(channel["elapsed_s"] or 0),
            "stats": {} if reset else json.loads(channel["stats_json"] or "{}"),
        }
        self.ensure_started()
        # 资源检查、状态复核与登记放进同一把锁：两个通道映射到同一独占串口时并发启动，
        # 检查与登记之间没有缝——后到的在检查里看到先到的占用，按 409 拒绝，
        # 不再双双通过检查、各自拉起子进程去抢同一个串口。
        # （_aging_holder 自己也要拿这把锁，RLock 可重入，没有死锁问题）
        with self._lock:
            self._check_resources((job["id"], number), _spec_resources({"comm_items": comm_items}), number)
            with self.db.transaction() as connection:
                current = connection.execute(
                    "SELECT status FROM aging_channels WHERE job_id = ? AND channel_no = ?", (job["id"], number)
                ).fetchone()
                if current is None:
                    raise AgingError("通道不存在", 404)
                if current["status"] == "RUNNING":
                    raise AgingError(f"通道 {number} 正在运行", 409)
                if reset:
                    # 换了一台产品：先清零上一台的统计，再标 RUNNING
                    connection.execute(_RESET_SQL, (job["id"], number))
                connection.execute(
                    "UPDATE aging_channels SET status = 'RUNNING', sn = ?, pid = NULL, started_at = ?, finished_at = NULL, "
                    "last_message = '正在启动通道进程…' WHERE job_id = ? AND channel_no = ?",
                    (sn, utc_now(), job["id"], number),
                )
                self._sync_state(connection, [job["id"]])
            # 登记放在事务提交之后、仍在锁内：事务回滚时不会留下幽灵登记，并发的检查又能看到它
            self._pending.append((job["id"], number, spec))

    def start_channel(self, job_id: str, channel_no: int, operator: str = "") -> dict[str, Any]:
        """启动单个通道；再次启动已结束的通道是“继续老化”（轮次与失败次数接着累计）。"""
        job = self._job_row(job_id)
        channel = self._channel_row(job_id, channel_no)
        self._launch(job, channel, sn=None, reset=False, operator=operator)
        return self.get_job(job_id)

    def start_all(self, job_id: str, operator: str = "") -> dict[str, Any]:
        """全部启动：启动所有没在运行的通道；扫码模式下没绑定 SN 的通道跳过。"""
        job = self._job_row(job_id)
        started: list[int] = []
        skipped: list[dict[str, Any]] = []
        for channel in self.db.all("SELECT * FROM aging_channels WHERE job_id = ? ORDER BY channel_no", (job_id,)):
            if channel["status"] == "RUNNING" or self.is_running(job_id, channel["channel_no"]):
                continue
            try:
                self._launch(job, channel, sn=None, reset=False, operator=operator)
            except AgingError as exc:
                skipped.append({"channel_no": channel["channel_no"], "message": str(exc)})
            else:
                started.append(channel["channel_no"])
        return {"started": started, "skipped": skipped}

    def scan_start(self, job_id: str, sn: str, operator: str = "") -> dict[str, Any]:
        """扫码上通道：SN 绑定到第一个空闲通道并启动；扫到正在老化的 SN、已完成的老化 SN 时拒绝。

        扫到中断/停止/出错通道上的同一个 SN 视为“继续老化”，在原通道接着跑。
        """
        job = self._job_row(job_id)
        config = json.loads(job["config_json"])
        if not config.get("scan_mode"):
            raise AgingError("该任务是不扫码模式，请用“全部启动”或通道上的启动按钮", 409)
        sn = self._validate_sn(sn)
        with self._lock:
            # 两把扫码枪同时扫：串行选通道，避免两个 SN 抢到同一个通道
            channels = self.db.all("SELECT * FROM aging_channels WHERE job_id = ? ORDER BY channel_no", (job_id,))
            existing = next((item for item in channels if item["sn"] == sn), None)
            if existing is not None:
                number = existing["channel_no"]
                if existing["status"] == "RUNNING" or self.is_running(job_id, number):
                    raise AgingError(f"该 SN 正在通道 {number} 老化", 409)
                if existing["status"] in {"PASS", "FAIL"}:
                    raise AgingError(f"该 SN 已在通道 {number} 完成老化（{_status_label(existing['status'])}）", 409)
                target, reset = existing, False
            else:
                free = [
                    item for item in channels
                    if item["status"] != "RUNNING" and not self.is_running(job_id, item["channel_no"])
                ]
                fresh = [item for item in free if not item["sn"] and not item["cycle_count"]]
                if not free:
                    raise AgingError("没有空闲通道，请先停止或添加通道", 409)
                target, reset = (fresh or free)[0], True
            self._launch(job, target, sn=sn, reset=reset, operator=operator)
        return self.get_job(job_id)

    # ---------------------------------------------------------------- 通讯资源

    def _aging_holder(self, exclude: tuple[str, int], resource: str) -> str | None:
        """别的老化通道是否占着这个资源；占着时返回“老化任务「X」通道 N”（调用方需持锁或自行加锁）。"""
        with self._lock:
            for key, entry in self._active.items():
                if key != exclude and resource in entry.resources:
                    return self._channel_owner(key)
            for key, spec in self._spawning.items():
                if key != exclude and resource in _spec_resources(spec):
                    return self._channel_owner(key)
            for job_id, channel_no, spec in self._pending:
                if (job_id, channel_no) != exclude and resource in _spec_resources(spec):
                    return self._channel_owner((job_id, channel_no))
        return None

    def _channel_owner(self, key: tuple[str, int]) -> str:
        row = self.db.one("SELECT name FROM aging_jobs WHERE id = ?", (key[0],))
        return f"老化任务「{row['name'] if row else key[0]}」通道 {key[1]}"

    def _check_resources(self, key: tuple[str, int], resources: dict[str, str], number: int) -> None:
        """通道要独占的串口/设备不能被别的连接占着：生产测试、单步调试、手动控制，或其他老化通道。"""
        for resource, name in resources.items():
            holder = RESOURCES.holder(resource)
            if holder:
                raise AgingError(
                    f"{resource_label(resource)}（通讯项「{name}」）正被 {holder} 使用，请等它结束再启动通道 {number}", 409
                )
            other = self._aging_holder(key, resource)
            if other:
                raise AgingError(
                    f"{resource_label(resource)}（通讯项「{name}」）正被 {other} 使用：每个通道要用自己的串口/设备，"
                    f"请在通道 {number} 的通讯项里另选", 409
                )

    def occupied_resources(self) -> dict[str, str]:
        """所有运行中的老化通道占着的通讯资源：资源标识 → “老化任务「X」通道 N”。

        给生产测试、单步调试和手动控制在建连前检查用——它们和老化通道抢同一个串口时，
        与其等系统报“拒绝访问”，不如直接说清楚是谁占着。
        """
        holders: dict[str, str] = {}
        with self._lock:
            for key, entry in self._active.items():
                for resource in entry.resources:
                    holders.setdefault(resource, self._channel_owner(key))
            for key, spec in self._spawning.items():
                for resource in _spec_resources(spec):
                    holders.setdefault(resource, self._channel_owner(key))
            for job_id, channel_no, spec in self._pending:
                for resource in _spec_resources(spec):
                    holders.setdefault(resource, self._channel_owner((job_id, channel_no)))
        return holders

    def stop_channel(self, job_id: str, channel_no: int) -> dict[str, Any]:
        """停止单个通道：发停止命令，子进程收尾后报回结果；排队或正在拉起进程的通道直接取消。"""
        self._channel_row(job_id, channel_no)
        key = (job_id, channel_no)
        with self._lock:
            entry = self._active.get(key)
            before = len(self._pending)
            self._pending = [item for item in self._pending if (item[0], item[1]) != key]
            cancelled = len(self._pending) != before
            if key in self._spawning:
                # 进程正在拉起：记下取消，进程一起来监视线程就让它退出（不会进入运行表）
                self._cancelled.add(key)
                cancelled = True
            if cancelled:
                self._finish_row(job_id, channel_no, "STOPPED", "启动已取消")
        if not cancelled and entry is not None:
            self._request_stop(entry)
        elif not cancelled:
            # 不在运行表里但库里是 RUNNING：残留状态，直接收尾
            self._finish_row(job_id, channel_no, "STOPPED", "通道未在运行，已停止")
        return self.get_job(job_id)

    def stop_all(self, job_id: str) -> dict[str, Any]:
        """停止任务的全部通道（运行中的发停止命令；排队/拉起中的取消启动）。"""
        self._job_row(job_id)
        with self._lock:
            keys = {key for key in self._active if key[0] == job_id} | {key for key in self._spawning if key[0] == job_id}
            entries = [self._active[key] for key in keys & set(self._active)]
            pending = [item for item in self._pending if item[0] == job_id]
            self._pending = [item for item in self._pending if item[0] != job_id]
            cancelled = {item[1] for item in pending}
            for key in keys & set(self._spawning):
                self._cancelled.add(key)
                cancelled.add(key[1])
            for number in cancelled:
                self._finish_row(job_id, number, "STOPPED", "启动已取消")
            # 库里是 RUNNING、但既没在运行也没在启动的通道：残留状态，直接收尾
            stale = self.db.all(
                "SELECT channel_no FROM aging_channels WHERE job_id = ? AND status = 'RUNNING'", (job_id,)
            )
        for entry in entries:
            self._request_stop(entry)
        live = {key[1] for key in keys} | {item[1] for item in pending}
        for row in stale:
            if row["channel_no"] not in live:
                self._finish_row(job_id, row["channel_no"], "STOPPED", "通道未在运行，已停止")
        return self.get_job(job_id)

    # ---------------------------------------------------------------- 记录清理

    def purge_cycles(self, keep_days: int | None = None) -> int:
        """清理过了保留期的“通过”轮次记录，返回删掉的行数。

        每个通道每轮都会写一行，16 个通道、5 秒一轮一天就是 27 万行；通过的轮次只有监控数值，
        留最近 keep_days 天足够回看趋势。失败/停止的轮次带着测试项明细，是追溯依据，一直保留到删除任务。
        keep_days 为 0 表示不清理。
        """
        days = int(self.db.setting("aging_keep_days", DEFAULT_SETTINGS["aging_keep_days"]) if keep_days is None else keep_days)
        if days <= 0:
            return 0
        cutoff = utc_time_before_days(days)
        return self.db.execute(
            "DELETE FROM aging_cycles WHERE status = 'PASS' AND started_at < ?", (cutoff,)
        )

    # ---------------------------------------------------------------- 记录查询与导出

    @staticmethod
    def _cycle_filters(job_id: str, channel_no: int | None, sn: str | None, status: str | None) -> tuple[str, list[Any]]:
        where = "job_id = ?"
        params: list[Any] = [job_id]
        if channel_no is not None:
            where += " AND channel_no = ?"
            params.append(channel_no)
        if sn:
            where += " AND sn = ?"
            params.append(sn)
        if status in {"PASS", "FAIL", "STOPPED"}:
            where += " AND status = ?"
            params.append(status)
        return where, params

    def cycles(self, job_id: str, channel_no: int, *, status: str | None = None, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        """某通道的轮次记录（新的在前）：通过/失败的轮次都带监控变量数值，测试项明细另取。"""
        self._channel_row(job_id, channel_no)
        limit = max(1, min(int(limit), 5000))
        offset = max(0, int(offset))
        where, params = self._cycle_filters(job_id, channel_no, None, status)
        counts = self.db.one(
            f"SELECT COUNT(*) AS count, COALESCE(SUM(status = 'FAIL'), 0) AS failed FROM aging_cycles WHERE {where}",
            tuple(params),
        )
        rows = self.db.all(
            "SELECT id, cycle_no, sn, status, started_at, duration_ms, message, values_json "
            f"FROM aging_cycles WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return {
            "total": counts["count"], "failed": counts["failed"],
            "items": [
                {
                    "id": row["id"], "cycle_no": row["cycle_no"], "sn": row["sn"], "status": row["status"],
                    "started_at": row["started_at"], "duration_ms": row["duration_ms"], "message": row["message"],
                    "values": json.loads(row["values_json"] or "{}"),
                }
                for row in rows
            ],
        }

    def cycle_detail(self, job_id: str, cycle_id: int) -> dict[str, Any]:
        """某一轮的测试项明细（失败/停止的轮次才保存了明细）。"""
        row = self.db.one("SELECT * FROM aging_cycles WHERE job_id = ? AND id = ?", (job_id, cycle_id))
        if row is None:
            raise AgingError("轮次记录不存在", 404)
        return {
            "id": row["id"], "channel_no": row["channel_no"], "cycle_no": row["cycle_no"], "sn": row["sn"],
            "status": row["status"], "started_at": row["started_at"], "duration_ms": row["duration_ms"],
            "message": row["message"], "values": json.loads(row["values_json"] or "{}"),
            "steps": json.loads(row["steps_json"] or "null"),
        }

    def _metric_columns(self, where: str, params: list[Any], job: sqlite3.Row) -> list[str]:
        """CSV 的监控变量列：任务指定的排前面，运行中实际出现过的按出现顺序排在后面。"""
        metrics = list(json.loads(job["config_json"]).get("metrics") or [])
        with self.db.session() as connection:
            rows = connection.execute(f"SELECT values_json FROM aging_cycles WHERE {where} ORDER BY channel_no, id", tuple(params))
            for row in rows:
                for name in json.loads(row["values_json"] or "{}"):
                    if name not in metrics:
                        metrics.append(name)
        return metrics

    def iter_csv(
        self, job_id: str, *, channel_no: int | None = None, sn: str | None = None, status: str | None = None,
    ) -> Any:
        """逐段产出轮次记录 CSV（带 BOM，Excel 可直接打开）：每轮一行，监控变量各占一列。

        记录可能有几十万行，所以不一次性读进内存：先扫一遍数值列确定表头，再按游标逐行写、逐段让出。
        """
        job = self._job_row(job_id)
        where, params = self._cycle_filters(job_id, channel_no, sn, status)
        metrics = self._metric_columns(where, params, job)
        yield "\ufeff"  # BOM 先单独让出，响应头与首段能立即发出
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["通道", "SN", "轮次", "状态", "开始时间", "耗时(ms)", "消息", *metrics])
        with self.db.session() as connection:
            rows = connection.execute(
                "SELECT channel_no, cycle_no, sn, status, started_at, duration_ms, message, values_json "
                f"FROM aging_cycles WHERE {where} ORDER BY channel_no, id",
                tuple(params),
            )
            for index, row in enumerate(rows, 1):
                values = json.loads(row["values_json"] or "{}")
                writer.writerow([
                    row["channel_no"], row["sn"] or "", row["cycle_no"], STATUS_LABELS.get(row["status"], row["status"]),
                    local_time_text(row["started_at"]), row["duration_ms"], row["message"] or "",
                    *[values.get(name, "") for name in metrics],
                ])
                if index % 2000 == 0:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate(0)
        yield buffer.getvalue()

    def export_csv(self, job_id: str, *, channel_no: int | None = None, sn: str | None = None, status: str | None = None) -> str:
        """导出轮次记录 CSV 的完整文本（接口上用 iter_csv 分段输出）。"""
        return "".join(self.iter_csv(job_id, channel_no=channel_no, sn=sn, status=status))
