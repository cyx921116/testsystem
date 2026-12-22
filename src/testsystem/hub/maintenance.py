"""主数据服务端（Hub）的后台维护：清理超期的老化通过轮次明细与控制台操作日志，按需自动备份。

与终端（``src/testsystem/maintenance.py``）同一套节奏：服务启动先跑一轮，之后每 6 小时一轮，
系统页「立即清理」按钮走同一个 ``run_once``；备份用同一个 ``BackupManager``（在线备份接口，
服务运行中也能备），自动备份的开关与保留份数沿用终端的同名设置键（``auto_backup`` /
``backup_interval_hours`` / ``backup_keep``，Hub 数据目录下的 settings 表，默认值与终端一致）。

与终端的差异（有意为之，别"对齐"回去）：

- **不清扫码记录**：终端只留最近 90 天是因为服务端永久保留、终端留够断网补传的量就行；
  Hub 自己就是那台"永久保留"的服务器，这里删了上层（云端）就没有兜底了；
- 运行 / 报告 / 烧录记录是看板与追溯的原始数据，不按天清理（报告有回收站，删除走页面）；
- 老化通过轮次的保留天数用**看板设置**里的 ``aging_pass_keep_days``（0 = 永久保留；
  台档案 aging_segments 与失败轮次不受影响，良率统计不丢）——终端用的是自己的 ``aging_keep_days``。
"""
from __future__ import annotations

import threading
from typing import Any

from ..database import DEFAULT_SETTINGS
from ..utils import log_exception, utc_time_before_days
from . import audit
from . import dashboard as dashboard_settings

#: 两次维护之间的间隔（秒），与终端一致
INTERVAL_S = 6 * 3600


class Maintenance:
    """后台维护线程（Hub 版）。"""

    def __init__(self, source: Any, backups: Any):
        # 数据库对象的提供者（HubDatabase 或返回它的函数），与终端 Maintenance / BackupManager 同样的做法
        self._source = source
        self.backups = backups
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def db(self) -> Any:
        return self._source() if callable(self._source) else self._source

    def run_once(self) -> dict[str, Any]:
        """跑一轮维护：清超期老化通过轮次、清超期操作日志、按需自动备份。返回各项的结果。"""
        result: dict[str, Any] = {"cycles": 0, "logs": 0, "backup": None, "errors": []}
        with self._lock:  # 后台线程与「立即清理」按钮可能同时触发，排队执行
            try:
                keep_days = dashboard_settings.aging_keep_days(self.db)
                if keep_days > 0:
                    result["cycles"] = self.db.execute(
                        "DELETE FROM aging_cycles WHERE status = 'PASS' AND started_at < ?",
                        (utc_time_before_days(keep_days),),
                    )
            except Exception:  # noqa: BLE001 - 维护失败不能影响服务
                log_exception()
                result["errors"].append("老化轮次记录清理失败")
            try:
                result["logs"] = audit.prune(self.db)
            except Exception:  # noqa: BLE001
                log_exception()
                result["errors"].append("操作日志清理失败")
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
        self._thread = threading.Thread(target=self._loop, name="hub-maintenance", daemon=True)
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
