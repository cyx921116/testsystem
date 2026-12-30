"""Carvera 手动会话管理器：按 Makera Studio（MachineController / MotionController / CommandDispatcher）的交互模型组织。

与 Makera Studio 对齐的点：
- 连接初始化：先发一次初始 ``?``（5s 窗口）确认状态，再下载解析 ``/sd/config.txt`` 拿软限位/间隙位/默认转速，
  随后按短超时依次拉取 ``time``、``model``、``version``、``sys-time``、``ftype``、``sn-get`` 并做 ``time <ts>`` 时间同步。
- 后台单 I/O 轮询：每 500ms 一次 ``?``（0xA1）、每 700ms 一次 ``diagnose``（0xA2，可开关）。
  轮询带 ``canPoll`` 门禁（未连接/释放、文件传输中、有指令持有设备锁时跳过本轮），且轮询帧静默（不刷通讯日志）。
- 指令串行队列与忙门禁：同时只执行一条结构化指令；``jog`` 这类高频指令在上一条未完成时直接提示设备忙、不排队堆积；
  只读查询（``READ_OPS``：状态、Config 读取、版本等）例外——等占用设备的指令收尾后再读（最多 30 秒）。
- SafetyManager 预检：``jog`` 在下发前做软限位与 Alarm 状态检查（真机软限位超限会直接 HALT，原因码 10），预检拦截不发给机器。
- 实时控制字符直通：``0x18`` 急停不持 ``_io_lock`` 立即写入（固件 SerialConsole 在接收层直接置 halt_flag），长指令执行中也能立即急停。
- 被动心跳：监测「距最后一帧上行数据的时长」（固件通信链路活性），30s 无数据且过了 30s 初始宽限期判连接失活。
"""
from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .carvera import CMD_ESTOP, CMD_HOLD, CMD_RESUME_HOLD, CMD_STATUS, log_comm
from .protocols import ProtocolError, find_busy_broadcast


def default_machine_config() -> dict[str, Any]:
    return {
        "soft_endstop": {
            "enabled": True,
            "min": {"X": -302.0, "Y": -212.0, "Z": -121.0},
            "max": {"X": 0.0, "Y": 0.0, "Z": 0.0},
        },
        "clearance": {"x": -5.0, "y": -65.0, "z": -3.0},
        "spindle_default_rpm": 10000.0,
        "default_seek_rate": 3000.0,
        "default_feed_rate": 1000.0,
        "worksize": {"x": 300.0, "y": 140.0},
        "source": "default",
        "loaded_keys": 0,
    }


def parse_machine_config(text: str) -> dict[str, Any]:
    """解析 ``/sd/config.txt``（``key value  # 注释`` 行格式），提取软限位与常用运动默认值。"""
    kv: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            kv[parts[0]] = parts[1].strip()

    def _num(key: str, fallback: float) -> float:
        try:
            return float(kv[key])
        except (KeyError, ValueError, TypeError):
            return fallback

    cfg = default_machine_config()
    cfg["soft_endstop"]["enabled"] = str(kv.get("soft_endstop.enable", "true")).strip().lower() in {"true", "1", "yes"}
    for axis, suffix in (("X", "x_min"), ("Y", "y_min"), ("Z", "z_min")):
        cfg["soft_endstop"]["min"][axis] = _num(f"soft_endstop.{suffix}", cfg["soft_endstop"]["min"][axis])
    cfg["clearance"] = {
        "x": _num("coordinate.clearance_x", cfg["clearance"]["x"]),
        "y": _num("coordinate.clearance_y", cfg["clearance"]["y"]),
        "z": _num("coordinate.clearance_z", cfg["clearance"]["z"]),
    }
    cfg["spindle_default_rpm"] = _num("spindle.default_rpm", cfg["spindle_default_rpm"])
    cfg["default_seek_rate"] = _num("default_seek_rate", cfg["default_seek_rate"])
    cfg["default_feed_rate"] = _num("default_feed_rate", cfg["default_feed_rate"])
    cfg["worksize"] = {
        "x": _num("coordinate.worksize_x", cfg["worksize"]["x"]),
        "y": _num("coordinate.worksize_y", cfg["worksize"]["y"]),
    }
    cfg["source"] = "sd_config" if kv else "default"
    cfg["loaded_keys"] = len(kv)
    return cfg


class ManualCarveraSession:
    """包装一个手动连接专用的 CarveraProtocol，统一管理它的后台轮询与前台指令。"""

    STATUS_POLL_INTERVAL_S = 0.5   # Makera Studio processIOOperations 状态 ? 周期（0.5s）
    DIAG_POLL_INTERVAL_S = 0.7     # Makera Studio diagnose 轮询周期（0.7s）
    LOOP_TICK_S = 0.05
    INITIAL_STATUS_TIMEOUT_MS = 5000
    CONFIG_DOWNLOAD_TIMEOUT_MS = 6000
    INFO_QUERY_TIMEOUT_MS = 800
    HEARTBEAT_TIMEOUT_S = 30.0
    HEARTBEAT_GRACE_S = 30.0

    #: XMODEM 文件传输期间固件不运行普通指令解析（? 也不应答），轮询必须避开
    TRANSFER_OPS = {"download_file", "upload_file"}

    #: 紧急/恢复/关主轴类控制允许等当前短指令收尾后尽快执行（而非直接报忙）
    CONTROL_OPS = {"abort", "suspend", "resume", "hold", "resume_hold", "spindle_off"}
    CONTROL_LOCK_TIMEOUT_S = 3.0

    #: 只读查询（不改变设备状态）：被另一条指令挡住时等它收尾再执行（最多 READ_LOCK_TIMEOUT_S），不直接报「设备忙」拦截。
    #: 机器配置页整页读取、设备信息查询都走这里；点动 / 加工 / 开关量 / 改 Config 这类会改设备的指令照旧不排队。
    #: 状态与诊断页面读的是后台轮询缓存，不经过这里
    READ_OPS = frozenset({
        "status", "diagnose", "version", "model", "model_info", "sn", "sys_time", "sys_time_info", "ftype",
        "query_time", "playing_file", "list_files", "config_get", "wifi_ap_info", "host_wifi_ap_info", "ble_scan",
        "discover", "camera_snapshot", "tfcard_check",
    })
    READ_LOCK_TIMEOUT_S = 30.0

    def __init__(self, protocol: Any, config: dict[str, Any]):
        self.protocol = protocol
        self.config = dict(config)
        self._stop = threading.Event()
        self._closed = False
        self._close_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = tempfile.TemporaryDirectory(prefix="carvera-manual-")

        self._status_cache: dict[str, Any] | None = None
        self._diag_cache: dict[str, Any] | None = None
        self._status_ts = 0.0
        self._diag_ts = 0.0
        self._status_polls = 0
        self._diag_polls = 0
        self._poll_failures = 0
        self._last_poll_error = ""
        self._diagnose_enabled = True
        self._next_status_due = 0.0
        self._next_diag_due = 0.0
        self._status_boost_until = 0.0
        self._transferring = False

        self._current_op: str | None = None
        self._current_op_started = 0.0
        #: 当前长操作（文件上传、固件升级）最近一次上报的进度 ``{"percent", "message"}``；没有可报的就 None
        self._current_op_progress: dict[str, Any] | None = None
        self._busy_warning = ""

        self._machine_config = default_machine_config()
        self._device_info: dict[str, Any] = {}
        now = time.monotonic()
        self._connected_at_monotonic = now
        self._grace_until = now + self.HEARTBEAT_GRACE_S

    # ------------------------------------------------------------------ 初始化与生命周期

    def initialize(self) -> dict[str, Any]:
        """建连握手：初始 ``?``（5s 窗口）→ ``/sd/config.txt`` → 身份/时间信息。初始 ``?`` 失败则抛错。

        握手/初始化阶段的常规收发帧静默（与 Makera Studio 一样只留事件摘要），避免污染用户通讯日志面板。
        """
        self.protocol._poll_quiet = True
        try:
            return self._initialize_inner()
        finally:
            self.protocol._poll_quiet = False

    def _initialize_inner(self) -> dict[str, Any]:
        timeout = int(self.protocol.config.get("timeout_ms", 2000) or 2000)
        status = self.protocol.execute("status", {"timeout_ms": min(max(timeout, 200), self.INITIAL_STATUS_TIMEOUT_MS)})
        now = time.monotonic()
        with self._meta_lock:
            self._status_cache = status
            self._status_ts = now
        self.protocol._last_rx_monotonic = time.monotonic()

        self._load_sd_config(timeout)
        self._load_device_info()
        self._check_busy_on_wifi()

        with self._meta_lock:
            self._next_status_due = time.monotonic() + self.STATUS_POLL_INTERVAL_S
            self._next_diag_due = 0.0  # 后台线程启动后立刻拉一次诊断，让硬件开关马上有回读
        return status

    def _load_sd_config(self, timeout: int) -> None:
        """下载 ``/sd/config.txt`` 到会话临时目录解析；失败时降级默认软限位，不影响连接建立。"""
        assert self._tmp_dir is not None
        local_path = Path(self._tmp_dir.name) / "ControllerConfig.txt"
        try:
            self.protocol.execute("download_file", {
                "path": "/sd/config.txt",
                "local_path": str(local_path),
                "timeout_ms": min(max(timeout, 3000), self.CONFIG_DOWNLOAD_TIMEOUT_MS),
            })
            text = local_path.read_text(encoding="utf-8", errors="replace")
            self._machine_config = parse_machine_config(text)
            log_comm("EVT", f"手动会话已加载 /sd/config.txt（{self._machine_config['loaded_keys']} 项配置，"
                            f"软限位 min={self._machine_config['soft_endstop']['min']}）")
        except Exception as exc:
            self._machine_config = default_machine_config()
            log_comm("EVT", f"手动会话未读取到 /sd/config.txt，使用默认软限位参数（{exc}）")
            # 下载中途失败可能残留取消收尾字节：尽力清一次并确认状态
            self._best_effort_status(1500)
        finally:
            self._grace_until = time.monotonic() + self.HEARTBEAT_GRACE_S

    def _load_device_info(self) -> None:
        """按 Makera Studio 初始化阶段拉身份/时间信息（每条短超时、单项失败不影响其它项与连接）。"""
        queries = [
            ("query_time", "machine_time", None),
            ("model", "model_raw", None),
            ("version", "version", None),
            ("sys_time", "sys_time", None),
            ("ftype", "ftype", None),
            ("sn", "sn", None),
        ]
        for op, key, _ in queries:
            try:
                result = self.protocol.execute(op, {"timeout_ms": self.INFO_QUERY_TIMEOUT_MS})
                self._device_info[key] = result
                if op == "model" and isinstance(result, str):
                    short = result.split(",")[0].strip()
                    if short:
                        self._device_info["model"] = short
            except Exception as exc:
                log_comm("EVT", f"手动会话初始化查询 {op} 未完成（已跳过）：{exc}")
        try:
            self.protocol.execute("sync_time", {"timeout_ms": self.INFO_QUERY_TIMEOUT_MS})
            self._device_info["time_synced"] = True
        except Exception as exc:
            self._device_info["time_synced"] = False
            log_comm("EVT", f"手动会话时间同步未完成（已跳过）：{exc}")
        self._grace_until = time.monotonic() + self.HEARTBEAT_GRACE_S

    def _check_busy_on_wifi(self) -> None:
        """WiFi 手动连接前听一下 UDP 广播：目标机器广播 busy=1 时在日志和快照里给出占用提醒（不硬拦）。"""
        self._busy_warning = ""
        if self.config.get("transport") != "tcp" or not self.config.get("check_busy_on_connect", True):
            return
        try:
            info = find_busy_broadcast(str(self.config.get("host") or ""), timeout_s=1.0)
        except Exception:
            return
        if info:
            self._busy_warning = (
                f"设备 UDP 广播 busy=1（名称 {info.get('name') or '未知'}，运行状态 {info.get('state') or '未知'}）："
                "机器可能正被另一台上位机控制或正在运行，请确认没有误连工位/别的控制器"
            )
            log_comm("ERR", self._busy_warning)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="carvera-manual-io", daemon=True)
        self._thread.start()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            try:
                self.protocol.release()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if self._tmp_dir is not None:
            try:
                self._tmp_dir.cleanup()
            except Exception:
                pass
            self._tmp_dir = None

    # ------------------------------------------------------------------ 后台轮询

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            if getattr(self.protocol, "_released", False) or not self.protocol.connected:
                break
            now = time.monotonic()
            boost = now < self._status_boost_until
            status_interval = 0.1 if boost else self.STATUS_POLL_INTERVAL_S
            if self._can_poll():
                if now >= self._next_status_due:
                    self._poll_once("status")
                    now = time.monotonic()
                    self._next_status_due = now + status_interval
                if self._diagnose_enabled and now >= self._next_diag_due:
                    self._poll_once("diagnose")
                    self._next_diag_due = time.monotonic() + self.DIAG_POLL_INTERVAL_S
            self._stop.wait(self.LOOP_TICK_S)

    def _can_poll(self) -> bool:
        """Makera Studio canPoll：已连接、未释放、非文件传输中、无指令占用设备锁。"""
        if self._stop.is_set() or getattr(self.protocol, "_released", False):
            return False
        if not self.protocol.connected or self._transferring:
            return False
        return True

    def _poll_once(self, kind: str) -> bool:
        """非阻塞获取设备读锁后执行一次 ``?`` 或 ``diagnose``；锁被指令占用时直接跳过本轮。"""
        if not self._can_poll():
            return False
        if not self.protocol._io_lock.acquire(blocking=False):
            return False
        try:
            self.protocol._poll_quiet = True
            timeout_ms = max(500, min(2500, int(self.protocol.config.get("timeout_ms", 2000) or 2000)))
            if kind == "status":
                result = self.protocol.request(CMD_STATUS, timeout_ms=timeout_ms)
            else:
                result = self.protocol.request("diagnose", timeout_ms=timeout_ms)
            now = time.monotonic()
            with self._meta_lock:
                if kind == "status":
                    self._status_cache = result
                    self._status_ts = now
                    self._status_polls += 1
                else:
                    self._diag_cache = result
                    self._diag_ts = now
                    self._diag_polls += 1
                self._poll_failures = 0
                self._last_poll_error = ""
            return True
        except ProtocolError as exc:
            with self._meta_lock:
                if getattr(self.protocol, "_released", False) or not self.protocol.connected:
                    return False
                self._poll_failures += 1
                self._last_poll_error = str(exc)
            return False
        except Exception as exc:
            with self._meta_lock:
                self._poll_failures += 1
                self._last_poll_error = str(exc)
            return False
        finally:
            self.protocol._poll_quiet = False
            self.protocol._io_lock.release()

    def _best_effort_status(self, timeout_ms: int) -> None:
        try:
            status = self.protocol.request(CMD_STATUS, timeout_ms=timeout_ms)
            with self._meta_lock:
                self._status_cache = status
                self._status_ts = time.monotonic()
        except Exception:
            pass

    def _sync_from_protocol_cache(self) -> None:
        """把指令等待期间被动收到的 0x81/0x82 帧缓存并入会话快照（取时间戳更新的一份）。"""
        with self._meta_lock:
            p_status_ts = getattr(self.protocol, "_last_status_ts", 0.0)
            if self.protocol._last_status is not None and p_status_ts > self._status_ts:
                self._status_cache = self.protocol._last_status
                self._status_ts = p_status_ts
            p_diag_ts = getattr(self.protocol, "_last_diag_ts", 0.0)
            if self.protocol._last_diag is not None and p_diag_ts > self._diag_ts:
                self._diag_cache = self.protocol._last_diag
                self._diag_ts = p_diag_ts

    # ------------------------------------------------------------------ 指令下发与预检

    def execute(self, operation: str, params: dict[str, Any]) -> Any:
        if self._closed or getattr(self.protocol, "_released", False):
            raise ProtocolError(self.protocol.RELEASED_MESSAGE)
        params = dict(params or {})

        # 实时急停直通：0x18 由固件串口接收层立即置 halt_flag，不需要等当前指令释放 _io_lock / _cmd_lock
        if operation == "estop":
            self.protocol.send_realtime(CMD_ESTOP)
            self._status_boost_until = time.monotonic() + 2.0
            self._next_status_due = 0.0
            return "急停指令已下发（0x18），设备进入 Alarm 后请先解锁 $X（必要时重新回零 $H）"

        # 进给保持/恢复实时直通：! / ~ 固件接收层即时处理且不应答，不排 _cmd_lock（长 move 持锁数秒时也不报设备忙）
        if operation in {"hold", "resume_hold"} and callable(getattr(self.protocol, "send_realtime", None)):
            command = CMD_HOLD if operation == "hold" else CMD_RESUME_HOLD
            self.protocol.send_realtime(command)
            with self._meta_lock:
                self._status_boost_until = time.monotonic() + 2.0
                self._next_status_due = 0.0
            return {"ok": True, "operation": operation, "command": command}

        if operation in self.READ_OPS and not self._transferring:
            # 只读查询：等占用设备的指令收尾再读（不排队堆积的规则只管会改设备的指令）；
            # 文件传输可能持续几分钟，读了也得不到应答，照旧立即报忙
            lock_timeout = self.READ_LOCK_TIMEOUT_S
        elif operation in self.CONTROL_OPS:
            lock_timeout = self.CONTROL_LOCK_TIMEOUT_S
        else:
            lock_timeout = 0.0
        acquired = self._cmd_lock.acquire(timeout=lock_timeout)
        if not acquired:
            if self._transferring:
                raise ProtocolError(f"设备正在传输文件，暂不受理 {operation}；等传输结束后再试")
            with self._meta_lock:
                running = self._current_op or "上一条指令"
            if operation in self.READ_OPS:
                raise ProtocolError(
                    f"设备忙：指令（{running}）仍在执行中，已等待 {lock_timeout:g} 秒放弃本次 {operation}；"
                    "请等它完成后再读取"
                )
            raise ProtocolError(
                f"设备忙：指令（{running}）仍在执行中，已拦截本次 {operation} 避免排队堆积；"
                "请等待其完成，如需紧急中止请点击「急停」"
            )
        try:
            with self._meta_lock:
                self._current_op = operation
                self._current_op_started = time.monotonic()
            if operation in self.TRANSFER_OPS or (operation == "config_and_run" and params.get("local_path")):
                self._transferring = True
            self._precheck_operation(operation, params)

            result = self._run_with_progress(operation, params)
            now = time.monotonic()
            with self._meta_lock:
                if operation == "status" and isinstance(result, dict):
                    self._status_cache, self._status_ts = result, now
                elif operation == "diagnose" and isinstance(result, dict):
                    self._diag_cache, self._diag_ts = result, now
            self._sync_from_protocol_cache()
            # 指令完成后立刻补一轮状态/诊断，让坐标、开关状态马上跟上（不等下一个 500ms 周期）
            self._next_status_due = 0.0
            if self._diagnose_enabled:
                self._next_diag_due = 0.0
            self._status_boost_until = now + 0.8
            self._grace_until = time.monotonic() + self.HEARTBEAT_GRACE_S
            return result
        finally:
            self._transferring = False
            with self._meta_lock:
                self._current_op = None
                self._current_op_started = 0.0
                self._current_op_progress = None
            self._cmd_lock.release()

    def _run_with_progress(self, operation: str, arguments: dict[str, Any]) -> Any:
        """下发设备操作，期间把协议层上报的长操作进度（SD 卡上传、固件升级）记进会话快照给页面画进度条。

        协议没有进度通道（测试里的替身）时直接下发；操作结束（成败都算）摘掉回调。
        """
        from functools import partial

        dispatch = partial(self.protocol.execute, operation, arguments)
        set_reporter = getattr(self.protocol, "set_progress_reporter", None)
        if set_reporter is None:
            return dispatch()
        set_reporter(self._record_op_progress)
        try:
            return dispatch()
        finally:
            set_reporter(None)

    def _record_op_progress(self, percent: int, message: str) -> None:
        """协议层进度回调：只记最新一条，页面轮询快照时取走。"""
        with self._meta_lock:
            self._current_op_progress = {"percent": int(percent), "message": str(message)}

    #: 手动页非应急动作里的运动/换刀/探测/主轴/激光类危险操作：加工（Run）/归零（Home）/换刀（Tool）或 Alarm 下预检拦截
    SAFETY_GUARD_OPS = frozenset({
        "jog", "move", "move_machine",
        "change_tool", "drop_tool", "calibrate_tool",
        "probe_work_origin", "do_zprobe", "do_leveling", "do_margin", "goto", "config_and_run",
        "spindle_on", "spindle_speed", "laser_enter", "laser_test_enter", "set_laser_power",
    })

    def _fresh_status(self) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._meta_lock:
            status = self._status_cache
            fresh = status is not None and (now - self._status_ts) < 2.0
        if not fresh:
            try:
                timeout_ms = min(1500, max(500, int(self.protocol.config.get("timeout_ms", 2000))))
                status = self.protocol.execute("status", {"timeout_ms": timeout_ms})
                with self._meta_lock:
                    self._status_cache = status
                    self._status_ts = time.monotonic()
            except Exception:
                status = None
        return status if isinstance(status, dict) else None

    def _precheck_operation(self, operation: str, params: dict[str, Any]) -> None:
        """危险手动操作的状态门禁（后端强制，不依赖前端禁用按钮）；急停不走这里（在拿锁前已直通）。"""
        if operation in {"jog", "move"}:
            self._precheck_jog(params)
            return
        if operation not in self.SAFETY_GUARD_OPS or params.get("allow_during_run", False):
            return
        status = self._fresh_status()
        if not status:
            return
        state = str(status.get("state", "")).strip().upper()
        if state == "ALARM":
            raise ProtocolError(
                f"设备处于 Alarm/HALT 状态，已拦截手动 {operation}：请先执行「解锁 $X」（必要时「回零 $H」）后重试"
            )
        if state in {"RUN", "HOME", "TOOL"}:
            raise ProtocolError(
                f"设备正在运行（状态 {state}），已拦截手动 {operation}，避免打断加工或发生干涉；"
                "如需停止请先「中止」或「急停」"
            )

    def _precheck_jog(self, params: dict[str, Any]) -> None:
        """对齐 Makera Studio MotionController + SafetyManager：点动前检查 Alarm/加工状态与 XYZ 软限位。"""
        axis = str(params.get("axis", "")).strip().upper()
        if axis not in {"X", "Y", "Z", "A"}:
            raise ProtocolError("jog 的 axis 仅支持 X / Y / Z / A")
        try:
            distance = float(params.get("distance"))
        except (TypeError, ValueError):
            raise ProtocolError("jog 的 distance 必须是数字") from None
        if distance == 0 or distance != distance:
            raise ProtocolError("jog 的 distance 不能为 0")

        status = self._fresh_status()
        if not status:
            return
        state = str(status.get("state", "")).strip().upper()
        if state == "ALARM" or str(status.get("state", "")).strip() == "Alarm":
            raise ProtocolError(
                "设备处于 Alarm 状态，点动会被固件拒绝：请先执行「解锁 $X」，未回零时再执行「回零 $H」后重试"
            )
        if state in {"RUN", "HOME", "TOOL"} and not params.get("allow_during_run", False):
            raise ProtocolError(f"设备正在运行（状态 {state}），已拦截手动点动；请先停止加工或回零")
        soft = self._machine_config.get("soft_endstop", {})
        mpos = status.get("mpos")
        if not soft.get("enabled", True) or axis not in soft["min"] or not isinstance(mpos, list) or len(mpos) < 4:
            return
        try:
            current = float(mpos["XYZ".index(axis)])
        except (TypeError, ValueError):
            return
        lo = float(soft["min"][axis])
        hi = float(soft["max"].get(axis, 0.0))
        target = current + distance
        eps = 1e-3
        outside_low = target < lo - eps and not (current < lo and target > current)
        outside_high = target > hi + eps and not (current > hi and target < current)
        if outside_low or outside_high:
            raise ProtocolError(
                f"点动超出 {axis} 软限位（{lo:g} ~ {hi:g} mm）：当前 {current:.3f}、步距 {distance:+.4g} → 目标 {target:.3f}。"
                "已在下发前拦截（真机触发软限位会进入 Alarm/HALT），请反向回退或减小步距"
            )

    # ------------------------------------------------------------------ 快照与控制接口

    def set_polling(self, diagnose: bool | None = None) -> dict[str, Any]:
        with self._meta_lock:
            if diagnose is not None:
                self._diagnose_enabled = bool(diagnose)
                if self._diagnose_enabled:
                    self._next_diag_due = 0.0
        return self.snapshot()

    def refresh_now(self) -> dict[str, Any]:
        """手动「刷新」：立即尝试一次状态与诊断轮询（指令占用锁时返回当前最新缓存），并回快照。"""
        self._poll_once("status")
        if self._diagnose_enabled:
            self._poll_once("diagnose")
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        self._sync_from_protocol_cache()
        now = time.monotonic()
        with self._meta_lock:
            status = self._status_cache
            diag = self._diag_cache
            status_ts = self._status_ts
            diag_ts = self._diag_ts
            busy = self._cmd_lock.locked()
            current_op = self._current_op
            current_progress = self._current_op_progress
            elapsed_ms = int((now - self._current_op_started) * 1000) if self._current_op and self._current_op_started else 0
            heartbeat_info = {
                "ok": False,
                "age_ms": 0,
                "timeout_ms": int(self.HEARTBEAT_TIMEOUT_S * 1000),
                "grace_ms": int(self.HEARTBEAT_GRACE_S * 1000),
                "in_grace": now < self._grace_until,
            }
            last_rx = getattr(self.protocol, "_last_rx_monotonic", self._connected_at_monotonic) or self._connected_at_monotonic
            age_ms = max(0, int((now - last_rx) * 1000))
            heartbeat_info["age_ms"] = age_ms
            heartbeat_info["ok"] = age_ms <= heartbeat_info["timeout_ms"] or heartbeat_info["in_grace"]
            return {
                "connected": not self._closed and not getattr(self.protocol, "_released", False),
                "status": status,
                "diag": diag,
                "status_updated_at": (time.time() - (now - status_ts)) if status_ts else None,
                "status_age_ms": max(0, int((now - status_ts) * 1000)) if status_ts else None,
                "diag_updated_at": (time.time() - (now - diag_ts)) if diag_ts else None,
                "diag_age_ms": max(0, int((now - diag_ts) * 1000)) if diag_ts else None,
                "machine_config": self._machine_config,
                "device_info": dict(self._device_info),
                "diagnose_polling": self._diagnose_enabled,
                "busy": busy,
                "current_op": current_op,
                "current_op_elapsed_ms": elapsed_ms,
                "current_op_progress": dict(current_progress) if current_progress else None,
                "comm_error": self._last_poll_error,
                "busy_warning": self._busy_warning,
                "poll_failures": self._poll_failures,
                "heartbeat": heartbeat_info,
                "stats": {
                    "status_polls": self._status_polls,
                    "diag_polls": self._diag_polls,
                    "status_interval_ms": int(self.STATUS_POLL_INTERVAL_S * 1000),
                    "diag_interval_ms": int(self.DIAG_POLL_INTERVAL_S * 1000),
                },
            }
