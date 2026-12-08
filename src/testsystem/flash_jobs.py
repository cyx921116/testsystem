"""烧录台任务管理：多工位并行手动烧录。

与生产测试里的 flash 动作不同，烧录台是"摆好板子就点烧录"的批量手动流程：一次
提交多行（烧录通道 + 固件 + 可选 SN），每行一个任务、独立线程执行，并行上限由
系统设置 ``flash_job_parallel`` 控制（默认 4）。任务留痕两处：``flash_jobs`` 表
保存任务本身（进度、状态、消息），完成后同步写一条 ``flash_records``（run_id 为
空），与流程烧录共用同一份 SN 追溯。

串口互斥：每个任务启动时按通道的资源标识（``serial:COM7`` 等）在
comm_resources.RESOURCES 登记，与生产测试、手动控制、老化通道互相让路；
同时段同通道只跑一个任务。

取消语义：只取消还在排队（QUEUED）的任务——串口烧录写到一半被打断会把芯片刷成
半砖，RUNNING 的任务不支持中断，等它自己跑完（成功或失败）。
"""
from __future__ import annotations

import contextlib
import json
import threading
import time
from typing import Any, Callable

from .comm_resources import RESOURCES, resource_label
from .flasher import (
    FlashError,
    build_flash_record,
    create_flasher,
    find_firmware,
    insert_flash_record,
    next_auto_sn,
    resolve_flasher_profile,
    summarize_tool_error,
    validate_flash_request,
)
from .utils import json_dumps, utc_now

#: 进度落库的节流间隔（秒）：串口 ISP 逐块上报很密，全落库会把 SQLite 写爆
_PROGRESS_MIN_INTERVAL = 0.3
#: 卡死判定的最小秒数（配置 flash_stall_timeout_s 不能低于它，测试里可 monkeypatch）
_MIN_STALL_SECONDS = 30.0


class FlashJobManager:
    """烧录台任务：批量提交、并行执行、进度落库、排队取消、启动恢复。"""

    def __init__(
        self,
        db: Any,
        occupied_resources: Callable[[], dict[str, str]] | None = None,
    ):
        """db 为 Database 实例；occupied_resources 返回老化通道占用的资源表（子进程
        里的老化不在 RESOURCES 登记，提交前要另行检查）。"""
        self._db = db
        self._occupied_resources = occupied_resources or (lambda: {})
        self._lock = threading.Lock()
        self._threads: dict[int, threading.Thread] = {}
        self._active = 0
        self._stopping = False
        #: 每个任务最近一次进度回调的时间（monotonic）：卡死看门狗据此判定
        self._last_progress: dict[int, float] = {}

    # ---------- 查询 ----------

    def _row_to_job(self, row: Any) -> dict[str, Any]:
        job = dict(row)
        try:
            job["details"] = json.loads(job.pop("details_json", "{}") or "{}")
        except json.JSONDecodeError:
            job["details"] = {}
        return job

    def get(self, job_id: int) -> dict[str, Any] | None:
        row = self._db.one("SELECT * FROM flash_jobs WHERE id = ?", (job_id,))
        return self._row_to_job(row) if row is not None else None

    def active(self) -> list[dict[str, Any]]:
        """还在排队或执行中的任务（烧录台轮询展示进度）。"""
        rows = self._db.all(
            "SELECT * FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING') ORDER BY id"
        )
        return [self._row_to_job(row) for row in rows]

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        """最近结束的任务（含失败与取消）。"""
        rows = self._db.all(
            "SELECT * FROM flash_jobs WHERE status NOT IN ('QUEUED', 'RUNNING') ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )
        return [self._row_to_job(row) for row in rows]

    # ---------- 生命周期 ----------

    def recover(self) -> None:
        """服务启动时收尾上次中断的任务：排队/执行中都标记失败（进程没了，串口状态未知）。"""
        now = utc_now()
        self._db.execute(
            "UPDATE flash_jobs SET status = 'FAIL', message = '服务重启，任务中断', "
            "finished_at = ?, updated_at = ? WHERE status IN ('QUEUED', 'RUNNING')",
            (now, now),
        )

    def shutdown(self, wait: bool = True) -> None:
        """停止服务：不再从队列取新任务，等正在执行的任务跑完（串口不能说断就断）。"""
        self._stopping = True
        if not wait:
            return
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            thread.join(timeout=15)

    # ---------- 提交与取消 ----------

    def submit(self, items: list[dict[str, Any]], station: str, operator: str) -> list[dict[str, Any]]:
        """批量提交烧录任务，返回创建的任务列表。

        提交前校验：通道存在、固件已登记（顺带取版本与 SHA-256）、目标资源没被
        生产测试/手动控制/老化通道占用、同一批次里没有两个任务挤同一通道。
        """
        if not items:
            raise FlashError("至少提交一条烧录任务")
        seen_profiles: set[str] = set()
        seen_keys: set[str] = set()
        prepared: list[dict[str, Any]] = []
        occupied = self._occupied_resources()
        profiles = self._db.setting("flasher_profiles", None)
        if profiles is None:
            raise FlashError("烧录通道未配置，请先在固件烧录页添加通道")
        for position, raw in enumerate(items, start=1):
            profile = str(raw.get("profile") or "").strip()
            firmware_name = str(raw.get("firmware") or "").strip()
            if not profile:
                raise FlashError(f"第 {position} 条任务未选择烧录通道")
            if not firmware_name:
                raise FlashError(f"第 {position} 条任务未选择固件")
            _, _, resolved_name = resolve_flasher_profile(profiles, profile)
            if resolved_name in seen_profiles:
                raise FlashError(
                    f"烧录通道 {resolved_name} 在这一批里被选了两次：同一个通道一次只能烧一台，"
                    "请拆成两批或改用不同通道"
                )
            seen_profiles.add(resolved_name)
            firmware = find_firmware(firmware_name)
            request = validate_flash_request({
                "firmware": firmware["name"],
                "sn": str(raw.get("sn") or "").strip(),
                "target": str(raw.get("target") or "").strip(),
            })
            keys = self._profile_resource_keys(profiles, profile)
            for key in keys:
                if key in seen_keys:
                    raise FlashError(
                        f"{resource_label(key)} 在这一批里被选了两次：同一个串口/探针一次只能烧一台，"
                        "请拆成两批或改用不同通道"
                    )
                holder = RESOURCES.holder(key) or occupied.get(key)
                if holder:
                    raise FlashError(f"{resource_label(key)} 正被 {holder} 占用，请先停止后再提交")
                seen_keys.add(key)
            prepared.append({
                "profile": resolved_name,
                "firmware": firmware,
                "request": request,
                "sn": request["sn"],
                "target": request["target"],
            })
        now = utc_now()
        jobs: list[dict[str, Any]] = []
        for item in prepared:
            firmware = item["firmware"]
            if not item["sn"]:
                # 没填 SN：按实际提交顺序自动编号，任务与烧录记录用同一个编号
                item["sn"] = next_auto_sn(self._db)
                item["request"]["sn"] = item["sn"]
            job_id = self._db.insert(
                "INSERT INTO flash_jobs(profile, backend, firmware_name, firmware_version, firmware_sha256, "
                "sn, target, station, operator, status, progress, message, details_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', 0, '', '{}', ?, ?)",
                (
                    item["profile"],
                    self._backend_of(profiles, item["profile"]),
                    firmware["name"],
                    firmware.get("version", ""),
                    firmware.get("sha256", ""),
                    item["sn"],
                    item["target"],
                    station,
                    operator,
                    now,
                    now,
                ),
            )
            job = self.get(job_id)
            if job is None:  # pragma: no cover - 刚插入就查不到只有库损坏才会发生
                raise FlashError(f"任务 #{job_id} 写入后查询失败")
            jobs.append(job)
            thread = threading.Thread(target=self._worker, args=(job_id,), name=f"flash-job-{job_id}", daemon=True)
            with self._lock:
                self._threads[job_id] = thread
            thread.start()
        return jobs

    def cancel(self, job_id: int) -> dict[str, Any]:
        """取消还在排队的任务；正在执行的不支持中断（半砖风险），等它自己结束。"""
        job = self.get(job_id)
        if job is None:
            raise FlashError(f"烧录任务 #{job_id} 不存在")
        if job["status"] != "QUEUED":
            raise FlashError(
                f"任务 #{job_id} 已在执行（{job['status']}），不支持中途取消——串口烧录中断会把芯片刷成半砖"
            )
        now = utc_now()
        self._db.execute(
            "UPDATE flash_jobs SET status = 'CANCELLED', message = '排队中被取消', finished_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'QUEUED'",
            (now, now, job_id),
        )
        updated = self.get(job_id)
        assert updated is not None
        return updated

    def delete_finished(self, job_id: int) -> dict[str, Any]:
        """从烧录台历史里删除一条已结束的任务（仅任务行；flash_records 的 SN 追溯保留）。"""
        job = self.get(job_id)
        if job is None:
            raise FlashError(f"烧录任务 #{job_id} 不存在")
        if job["status"] in {"QUEUED", "RUNNING"}:
            raise FlashError(
                f"任务 #{job_id} 还在排队/执行中，先取消或等它结束后再删除"
            )
        self._db.execute("DELETE FROM flash_jobs WHERE id = ?", (job_id,))
        return job

    def clear_history(self) -> int:
        """清空烧录台历史（删除全部已结束的任务行）；flash_records 追溯保留。"""
        count = self._db.execute("DELETE FROM flash_jobs WHERE status NOT IN ('QUEUED', 'RUNNING')")
        return int(count)

    # ---------- 执行 ----------

    def _backend_of(self, profiles: Any, profile: str) -> str:
        try:
            backend, _, _ = resolve_flasher_profile(profiles, profile)
        except FlashError:
            return ""
        return backend

    def _profile_resource_keys(self, profiles: Any, profile: str) -> list[str]:
        backend, config, _ = resolve_flasher_profile(profiles, profile)
        return create_flasher(backend, config).resource_keys()

    def _wait_slot(self) -> None:
        """排队等并行槽位：按设置 ``flash_job_parallel`` 轮询（0.3s 一查，改配置即时生效）。"""
        while not self._stopping:
            limit = max(1, int(self._db.setting("flash_job_parallel", 4)))
            with self._lock:
                if self._active < limit:
                    self._active += 1
                    return
            time.sleep(0.3)
        raise FlashError("服务正在停止，任务不再执行")

    def _release_slot(self) -> None:
        with self._lock:
            self._active -= 1

    def _progress_saver(self, job_id: int) -> Callable[[int, str], None]:
        last = {"percent": -1, "at": 0.0}

        def save(percent: int, message: str) -> None:
            now = time.monotonic()
            self._last_progress[job_id] = now
            if percent == last["percent"] and now - last["at"] < 2.0:
                return
            if now - last["at"] < _PROGRESS_MIN_INTERVAL and percent not in (0, 100):
                return
            last.update(percent=percent, at=now)
            # 只更新还在执行的任务：卡死被判失败后，卡住的子线程可能又吐进度，不能把 FAIL 改成别的
            self._db.execute(
                "UPDATE flash_jobs SET progress = ?, message = ?, updated_at = ? "
                "WHERE id = ? AND status = 'RUNNING'",
                (max(0, min(int(percent), 100)), str(message)[:200], utc_now(), job_id),
            )

        return save

    def _worker(self, job_id: int) -> None:
        """单个烧录任务：等槽位 → 占资源 → 烧录 → 留痕 → 释放；无论结果都更新状态。"""
        try:
            job = self.get(job_id)
            if job is None or job["status"] == "CANCELLED":
                return
            try:
                self._wait_slot()
            except FlashError as exc:
                self._finish(job_id, "CANCELLED", str(exc), {})
                return
            try:
                self._run_job(job_id, job)
            finally:
                self._release_slot()
        except Exception as exc:  # 兜底：worker 里的一切异常都要把任务收尾，不能留 RUNNING
            try:
                self._finish(job_id, "FAIL", f"任务异常：{exc}", {})
            except Exception:
                pass
        finally:
            self._last_progress.pop(job_id, None)
            with self._lock:
                self._threads.pop(job_id, None)

    def _run_job(self, job_id: int, job: dict[str, Any]) -> None:
        profiles = self._db.setting("flasher_profiles", None)
        if profiles is None:
            self._finish(job_id, "FAIL", "烧录通道未配置", {})
            return
        owner = f"flashjob:{job_id}"
        keys = self._profile_resource_keys(profiles, job["profile"])
        occupied = self._occupied_resources()
        for key in keys:
            holder = RESOURCES.holder(key) or occupied.get(key)
            if holder:
                self._finish(job_id, "FAIL", f"{resource_label(key)} 正被 {holder} 占用", {})
                self._record_failure(job, job_id, f"{resource_label(key)} 正被 {holder} 占用", 0)
                return
        conflict = RESOURCES.bind(owner, f"烧录台任务 #{job_id}（{job['sn'] or job['firmware_name']}）", keys)
        if conflict:
            message = f"{resource_label(keys[0]) if keys else '资源'} 正被 {conflict} 占用"
            self._finish(job_id, "FAIL", message, {})
            self._record_failure(job, job_id, message, 0)
            return
        flasher = None
        stuck = False
        started = time.monotonic()
        try:
            backend, config, _ = resolve_flasher_profile(profiles, job["profile"])
            flasher = create_flasher(backend, config)
            self._db.execute(
                "UPDATE flash_jobs SET status = 'RUNNING', progress = 0, message = '开始烧录', backend = ?, updated_at = ? "
                "WHERE id = ? AND status = 'QUEUED'",
                (backend, utc_now(), job_id),
            )
            request = {
                "firmware": job["firmware_name"],
                "sn": job["sn"],
                "target": job["target"],
                "options": {},
                "variables": {},
            }
            # flash 放到子线程里跑：主线程每秒检查一次进度有没有更新。厂商库/工具卡死时
            # 既不能一直占着工位，也不能让任务永远 RUNNING——超过 stall 秒没进度就断开。
            result_box: dict[str, Any] = {}
            error_box: dict[str, BaseException] = {}
            done = threading.Event()

            def run_flash() -> None:
                try:
                    result_box["result"] = flasher.flash(
                        request, on_progress=self._progress_saver(job_id)
                    )
                except BaseException as exc:  # noqa: BLE001 - 带回主线程统一处理
                    error_box["error"] = exc
                finally:
                    done.set()

            self._last_progress[job_id] = time.monotonic()
            run_thread = threading.Thread(target=run_flash, name=f"flash-run-{job_id}", daemon=True)
            run_thread.start()
            configured_stall = float(self._db.setting("flash_stall_timeout_s", 180) or 180)
            # 通道自己配了更长的单步超时（如整片擦除 300s）：卡死阈值至少给它留出余量，
            # 不能把“正在跑但工具不报进度”的正常操作误杀
            channel_timeout_s = float(config.get("timeout_ms") or 0) / 1000
            stall_seconds = max(_MIN_STALL_SECONDS, configured_stall,
                                channel_timeout_s + 30 if channel_timeout_s else 0)
            stuck = False
            while not done.wait(timeout=1.0):
                last_at = self._last_progress.get(job_id, started)
                if time.monotonic() - last_at <= stall_seconds:
                    continue
                # 卡死：先尝试关掉串口/调试会话把子线程逼醒，再判失败
                stuck = True
                with contextlib.suppress(Exception):
                    flasher.close()
                done.wait(timeout=5.0)
                raise FlashError(
                    f"烧录卡死：{int(stall_seconds)} 秒没有进度更新，已断开烧录器并终止任务"
                    "——检查设备是否掉线/厂商工具是否弹窗卡住，确认后重新提交"
                )
            if "error" in error_box:
                raise error_box["error"]
            current = self.get(job_id)
            if current is None or current["status"] != "RUNNING":
                # 卡死检测已把任务判失败（或任务被别处收尾）：迟到的成功结果不再写留痕
                return
            result = result_box["result"]
            context = {
                "run_id": "",
                "item": f"flash-job:{job_id}",
                "station": job["station"],
                "operator": job["operator"],
            }
            insert_flash_record(self._db, build_flash_record(request, result, context))
            self._finish(
                job_id, "OK", result.get("message", "烧录完成"), result.get("details") or {},
                int((time.monotonic() - started) * 1000),
            )
        except FlashError as exc:
            self._fail(job_id, job, str(exc), started, getattr(exc, "details", None))
        except Exception as exc:
            self._fail(job_id, job, f"烧录异常：{exc}", started)
        finally:
            if flasher is not None:
                try:
                    flasher.close()
                except Exception:
                    pass
            if stuck and "run_thread" in locals() and run_thread.is_alive():
                # 子线程还卡着：先不释放资源，等它退出后再释放，避免同一串口被下一个任务抢去
                threading.Thread(
                    target=lambda: (run_thread.join(), RESOURCES.release(owner)),
                    name=f"flash-release-{job_id}",
                    daemon=True,
                ).start()
            else:
                RESOURCES.release(owner)

    def _fail(self, job_id: int, job: dict[str, Any], message: str, started: float,
              details: dict[str, Any] | None = None) -> None:
        """失败收尾：更新任务状态 + 写一条失败的 flash_records（成败都要可追溯）。

        details 带后端给的排错信息（工具输出尾部、返回码），页面「详情」可展开。
        兜底：任何后端漏了摘要、消息里带多行的，这里压成一行并保留原始尾部——
        烧录台历史的结果列不能被厂商工具的整段输出撑爆。
        已经在别的路径收尾（例如卡死检测）的任务不重复写失败记录。"""
        current = self.get(job_id)
        if current is None or current["status"] not in ("QUEUED", "RUNNING"):
            return
        if "\n" in message or "\r" in message:
            raw = message
            summary = summarize_tool_error(raw)
            if summary:
                message = summary
            details = {"log_tail": raw[-2000:], **(details or {})}
        duration_ms = int((time.monotonic() - started) * 1000)
        self._finish(job_id, "FAIL", message, details or {}, duration_ms)
        request = {"firmware": job["firmware_name"], "sn": job["sn"], "target": job["target"], "options": {}, "variables": {}}
        result = {
            "ok": False,
            "backend": job.get("backend", ""),
            "firmware": {},
            "message": message,
            "duration_ms": duration_ms,
            "details": {},
            "finished_at": utc_now(),
        }
        context = {"run_id": "", "item": f"flash-job:{job_id}", "station": job["station"], "operator": job["operator"]}
        try:
            insert_flash_record(self._db, build_flash_record(request, result, context))
        except Exception:
            pass  # 留痕失败不遮蔽任务本身的失败原因

    def _finish(
        self,
        job_id: int,
        status: str,
        message: str,
        details: dict[str, Any],
        duration_ms: int | None = None,
    ) -> None:
        """收尾一个任务：更新状态与消息；details 与耗时存档（页面与追溯可见）。"""
        now = utc_now()
        payload = dict(details)
        if duration_ms is not None:
            payload["duration_ms"] = duration_ms
        progress = 100 if status == "OK" else self._progress_of(job_id)
        self._db.execute(
            "UPDATE flash_jobs SET status = ?, progress = ?, message = ?, details_json = ?, finished_at = ?, updated_at = ? "
            "WHERE id = ? AND status IN ('QUEUED', 'RUNNING')",
            (status, progress, message[:500], json_dumps(payload), now, now, job_id),
        )

    def _progress_of(self, job_id: int) -> int:
        row = self._db.one("SELECT progress FROM flash_jobs WHERE id = ?", (job_id,))
        return int(row["progress"]) if row is not None else 0
