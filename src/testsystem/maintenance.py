"""定期维护：清理过期的老化轮次记录、操作日志与扫码记录，按设置自动备份数据库。

服务启动后在后台线程里先跑一次，之后每 6 小时跑一次；每一项互相独立，一项出错不影响其余，
也不会影响服务本身（异常打到控制台）。系统设置页的“立即清理”按钮走的是同一个 ``run_once``。
"""
from __future__ import annotations

import threading
from typing import Any

from .database import DEFAULT_SETTINGS
from .utils import log_exception, utc_time_before_days

#: 两次维护之间的间隔（秒）
INTERVAL_S = 6 * 3600

#: 扫码预检记录在终端的保留天数：服务器上永久保留，终端只要留够断网期间补传的量
SCAN_KEEP_DAYS = 90


class Maintenance:
    """后台维护线程。"""

    def __init__(self, source: Any, aging_manager: Any, audit_log: Any, backups: Any):
        # 数据库对象的提供者（Database 或返回它的函数），与 AuditLog / BackupManager 同样的做法
        self._source = source
        self.aging_manager = aging_manager
        self.audit_log = audit_log
        self.backups = backups
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def db(self) -> Any:
        return self._source() if callable(self._source) else self._source

    def run_once(self) -> dict[str, Any]:
        """跑一轮维护：清理过期的老化轮次记录、操作日志与扫码记录，按需自动备份。返回各项的结果。"""
        result: dict[str, Any] = {"cycles": 0, "logs": 0, "scans": 0, "backup": None, "errors": []}
        with self._lock:  # 后台线程与“立即清理”按钮可能同时触发，排队执行
            try:
                result["cycles"] = self.aging_manager.purge_cycles()
            except Exception:  # noqa: BLE001 - 维护失败不能影响服务
                log_exception()
                result["errors"].append("老化轮次记录清理失败")
            try:
                result["logs"] = self.audit_log.purge()
            except Exception:  # noqa: BLE001
                log_exception()
                result["errors"].append("操作日志清理失败")
            # 扫码预检记录：服务器上永久保留，终端只留最近 SCAN_KEEP_DAYS 天（够断网期间补传就行）
            try:
                result["scans"] = self.db.execute(
                    "DELETE FROM scan_events WHERE created_at < ?", (utc_time_before_days(SCAN_KEEP_DAYS),)
                )
            except Exception:  # noqa: BLE001
                log_exception()
                result["errors"].append("扫码记录清理失败")
            try:
                if self.db.setting("auto_backup", DEFAULT_SETTINGS["auto_backup"]):
                    result["backup"] = self.backups.auto_backup_if_due(
                        self.db.setting("backup_interval_hours", DEFAULT_SETTINGS["backup_interval_hours"]),
                        self.db.setting("backup_keep", DEFAULT_SETTINGS["backup_keep"]),
                    )
            except Exception:  # noqa: BLE001 - 磁盘满、目录无权限等：留到下一轮再试
                log_exception()
                result["errors"].append("自动备份失败")
        return result

    def start(self) -> None:
        """启动后台维护线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="maintenance", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        self.run_once()
        while not self._stop.wait(INTERVAL_S):
            self.run_once()

    def stop(self) -> None:
        """停止后台维护线程。"""
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(2)
