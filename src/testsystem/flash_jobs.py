"""烧录台任务管理：多工位并行手动烧录。

与生产测试里的 flash 动作不同，烧录台是"摆好板子就点烧录"的批量手动流程：一次
提交多行（烧录通道 + 固件 + 可选 SN），每行一个任务、独立线程执行，并行上限由
系统设置 ``flash_job_parallel`` 控制（默认 4）。任务留痕两处：``flash_jobs`` 表
保存任务本身（进度、状态、消息），完成后同步写一条 ``flash_records``（run_id 为
空），与流程烧录共用同一份 SN 追溯。

串口互斥：每个任务启动时按通道的资源标识（``serial:COM7`` 等）在
comm_resources.RESOURCES 登记，与生产测试、手动控制、老化通道互相让路；
同一串口被其他烧录台任务占用时排队等待，同时段同通道只跑一个任务。

取消语义：只取消还在排队（QUEUED）的任务——串口烧录写到一半被打断会把芯片刷成
半砖，RUNNING 的任务不支持中断，等它自己跑完（成功或失败）。
"""
from __future__ import annotations

import contextlib
import json
import threading
import time
import traceback
from typing import Any, Callable

from .comm_resources import RESOURCES, resource_label
from .flasher import (
    FlashError,
    _insert_flash_record_on_connection,
    build_flash_record,
    create_flasher,
    find_firmware,
    has_flasher,
    insert_flash_record,
    next_auto_sn,
    resolve_flasher_profile,
    save_flash_log,
    serial_port_key,
    summarize_tool_error,
    validate_flash_request,
)
from .utils import json_dumps, log_exception, utc_now

#: 进度落库的节流间隔（秒）：串口 ISP 逐块上报很密，全落库会把 SQLite 写爆
_PROGRESS_MIN_INTERVAL = 0.3
#: 卡死判定的最小秒数（配置 flash_stall_timeout_s 不能低于它，测试里可 monkeypatch）
_MIN_STALL_SECONDS = 30.0

__all__ = ["FlashJobManager", "insert_flash_record"]


def _manual_profile_label(backend: str, config: dict[str, Any]) -> str:
    """烧录台手动任务的展示名（只用于历史和追溯，不会写进烧录通道配置）。

    命名沿用 ``烧录台-<后端>-<串口/主参数>``，让人一眼看出是哪一行烧的；串口本身
    随任务存 ``config_json``，通道配置里不再需要串口。
    """
    port_key = serial_port_key(backend)
    param = str(config.get(port_key) or "").strip() if port_key else ""
    if not param:
        param = str(
            config.get("target") or config.get("chip_name") or config.get("chip_index") or ""
        ).strip()
    safe = param.replace("\\", "-").replace("/", "-").replace(" ", "-") or "默认"
    return f"烧录台-{backend}-{safe}"[:40]


def _job_firmware_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    """任务行里钉住的固件身份快照（提交时写入）：失败收尾回填进 flash_records，
    失败记录同样可按固件/版本分组追溯（BUG-22：空身份会让失败率被低估、定位不到批次）。"""
    return {
        "name": str(job.get("firmware_name") or ""),
        "version": str(job.get("firmware_version") or ""),
        "sha256": str(job.get("firmware_sha256") or ""),
    }


def _config_timeout_seconds(config: dict[str, Any], label: str) -> float:
    raw = config.get("timeout_ms")
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, bool):
        raise FlashError(f"{label} 的 timeout_ms 必须是正数（毫秒）")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise FlashError(f"{label} 的 timeout_ms 必须是正数（毫秒）：{raw}") from exc
    if value <= 0:
        raise FlashError(f"{label} 的 timeout_ms 必须大于 0：{raw}")
    return value / 1000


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
        self._tracked_jobs: set[int] = set()
        self._waiting_keys: dict[int, tuple[str, ...]] = {}
        self._deferred_owners: set[str] = set()

    # ---------- 上传（主数据服务端）----------

    @staticmethod
    def _sync(connection: Any, job_id: int) -> None:
        """把任务行当前的完整状态排进上传队列；入队失败不影响任务本身。"""
        from .hubsync import ingest as hub_ingest

        try:
            hub_ingest.enqueue_flash_job(connection, job_id)
        except Exception:  # noqa: BLE001 - 同步失败不能回滚任务状态
            log_exception()

    # ---------- 查询 ----------

    def _row_to_job(self, row: Any) -> dict[str, Any]:
        job = dict(row)
        try:
            job["details"] = json.loads(job.pop("details_json", "{}") or "{}")
        except json.JSONDecodeError:
            job["details"] = {}
        try:
            options = json.loads(job.pop("options_json", "{}") or "{}")
        except json.JSONDecodeError:
            options = {}
        job["options"] = options if isinstance(options, dict) else {}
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
            "SELECT * FROM flash_jobs WHERE status NOT IN ('QUEUED', 'RUNNING') "
            "ORDER BY COALESCE(finished_at, updated_at) DESC, id DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )
        return [self._row_to_job(row) for row in rows]

    # ---------- 生命周期 ----------

    def recover(self) -> None:
        """服务启动时收尾上次中断的任务：排队/执行中都标记失败（进程没了，串口状态未知）。"""
        self._stopping = False
        now = utc_now()
        rows = self._db.all(
            "SELECT * FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING')"
        )
        running_records: dict[int, dict[str, Any]] = {}
        for row in rows:
            if row["status"] != "RUNNING":
                continue
            job = self._row_to_job(row)
            record = self._trace_record(
                job, False, "服务重启，任务中断", 0,
                {"interrupted": True},
            )
            record["sn"] = str(record.get("sn") or "").strip() or next_auto_sn(self._db)
            running_records[int(row["id"])] = record
        with self._db.transaction() as connection:
            active_rows = connection.execute(
                "SELECT id FROM flash_jobs WHERE status IN ('QUEUED', 'RUNNING')"
            ).fetchall()
            active_ids = {int(row["id"]) for row in active_rows}
            for job_id, record in running_records.items():
                if job_id in active_ids and not self._record_exists(connection, job_id):
                    _insert_flash_record_on_connection(connection, record, sn=record["sn"])
            connection.execute(
                "UPDATE flash_jobs SET status = 'FAIL', message = '服务重启，任务中断', "
                "finished_at = ?, updated_at = ? WHERE status IN ('QUEUED', 'RUNNING')",
                (now, now),
            )
            for job_id in active_ids:
                self._sync(connection, job_id)

    def shutdown(self, wait: bool = True) -> None:
        """停止服务：不再从队列取新任务，等正在执行的任务跑完（串口不能说断就断）。"""
        self._stopping = True
        if not wait:
            return
        with self._lock:
            threads = list(self._threads.values())
        deadline = time.monotonic() + 15.0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    # ---------- 提交与取消 ----------

    def submit(self, items: list[dict[str, Any]], station: str, operator: str) -> list[dict[str, Any]]:
        """批量提交烧录任务，返回创建的任务列表。

        提交前校验：通道存在、固件已登记（顺带取版本与 SHA-256）、目标资源没被
        生产测试/手动控制/老化通道占用、同一批次里没有两个任务挤同一通道。
        其他烧录任务正在使用的资源允许入队，按任务先后排队执行。
        """
        if not items:
            raise FlashError("至少提交一条烧录任务")
        seen_profiles: set[str] = set()
        seen_keys: set[str] = set()
        prepared: list[dict[str, Any]] = []
        occupied = self._occupied_resources()
        profiles = self._db.setting("flasher_profiles", None)
        for position, raw in enumerate(items, start=1):
            profile = str(raw.get("profile") or "").strip()
            backend = str(raw.get("backend") or "").strip()
            firmware_name = str(raw.get("firmware") or "").strip()
            if not firmware_name:
                raise FlashError(f"第 {position} 条任务未选择固件")
            manual_config: dict[str, Any] = {}
            if backend:
                # 烧录台手动任务：后端 + 本行参数（串口在这里随任务下发，不写进通道配置）
                if not has_flasher(backend):
                    raise FlashError(f"第 {position} 条任务的烧录方式不支持：{backend or '（空）'}")
                raw_config = raw.get("config")
                if raw_config is not None and not isinstance(raw_config, dict):
                    raise FlashError(f"第 {position} 条任务的烧录参数必须是对象")
                manual_config = dict(raw_config or {})
                port_key = serial_port_key(backend)
                if port_key and not str(manual_config.get(port_key) or "").strip():
                    raise FlashError(f"第 {position} 条任务未选择串口：请在烧录台这一行选择串口")
                display_name = _manual_profile_label(backend, manual_config)
                backend_name = backend
                channel_config = manual_config
                _config_timeout_seconds(channel_config, f"第 {position} 条任务")
            else:
                # 命名通道（测试流程复用）：通道本身不绑定串口，执行时按通道配置处理
                if not profile:
                    raise FlashError(f"第 {position} 条任务未选择烧录通道或烧录方式")
                if profiles is None:
                    raise FlashError("烧录通道未配置，请先在固件烧录页添加通道")
                backend_name, channel_config, display_name = resolve_flasher_profile(profiles, profile)
                _config_timeout_seconds(channel_config, f"通道 {display_name}")
                if display_name in seen_profiles:
                    raise FlashError(
                        f"烧录通道 {display_name} 在这一批里被选了两次：同一个通道一次只能烧一台，"
                        "请拆成两批或改用不同通道"
                    )
                seen_profiles.add(display_name)
            firmware = find_firmware(firmware_name)
            # 产品主索引：行选的产品随任务留痕；固件登记了产品且与所选不一致时拒绝（通用固件放行）
            product_model = str(raw.get("product_model") or "").strip()
            firmware_product = str(firmware.get("product_model") or "").strip()
            if product_model and firmware_product and product_model != firmware_product:
                raise FlashError(
                    f"固件 {firmware['name']} 登记的产品是 {firmware_product}，与所选产品 {product_model} 不一致："
                    "请到固件烧录页确认固件登记的产品型号，或选择对应产品的固件"
                )
            request = validate_flash_request({
                "firmware": str(firmware.get("id") or firmware["name"]),
                "sn": str(raw.get("sn") or "").strip(),
                "target": str(raw.get("target") or "").strip(),
                "options": raw.get("options"),
            })
            keys = create_flasher(backend_name, channel_config).resource_keys()
            for key in keys:
                if not key:
                    continue
                if key in seen_keys:
                    raise FlashError(
                        f"{resource_label(key)} 在这一批里被选了两次：同一个串口/探针一次只能烧一台，"
                        "请拆成两批或改用不同通道"
                    )
                if key in occupied:
                    raise FlashError(
                        f"{resource_label(key)} 正被 {occupied[key]} 占用，请先停止后再提交"
                    )
                self._release_stale_flash_owner(key)
                owner = RESOURCES.owner_id(key)
                if owner is not None:
                    if owner.startswith("flashjob:") and self._is_live_flash_owner(owner):
                        seen_keys.add(key)
                        continue
                    holder_label = RESOURCES.holder(key) or owner
                    raise FlashError(
                        f"{resource_label(key)} 正被 {holder_label} 占用，请先停止后再提交"
                    )
                seen_keys.add(key)
            prepared.append({
                "profile": display_name,
                "backend": backend_name,
                "manual": bool(backend),
                "config": manual_config,
                "firmware": firmware,
                "request": request,
                "sn": request["sn"],
                "target": request["target"],
                "product_model": product_model or firmware_product,
            })
        now = utc_now()
        jobs: list[dict[str, Any]] = []
        for item in prepared:
            firmware = item["firmware"]
            if not item["sn"]:
                item["sn"] = next_auto_sn(self._db)
                item["request"]["sn"] = item["sn"]
            with self._db.transaction() as connection:
                job_id = int(connection.execute(
                    "INSERT INTO flash_jobs(profile, backend, manual, config_json, options_json, firmware_name, "
                    "firmware_id, firmware_version, firmware_sha256, sn, target, product_model, station, operator, "
                    "status, progress, message, details_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', 0, '', '{}', ?, ?)",
                    (
                        item["profile"],
                        item["backend"],
                        1 if item["manual"] else 0,
                        json_dumps(item["config"]) if item["manual"] else "{}",
                        json_dumps(item["request"]["options"]),
                        firmware["name"],
                        firmware.get("id", ""),
                        firmware.get("version", ""),
                        firmware.get("sha256", ""),
                        item["sn"],
                        item["target"],
                        item["product_model"],
                        station,
                        operator,
                        now,
                        now,
                    ),
                ).lastrowid)
                self._sync(connection, job_id)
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
        with self._db.transaction() as connection:
            changed = connection.execute(
                "UPDATE flash_jobs SET status = 'CANCELLED', message = '排队中被取消', finished_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'QUEUED'",
                (now, now, job_id),
            ).rowcount
            if changed:
                self._sync(connection, job_id)
        updated = self.get(job_id)
        assert updated is not None
        if not changed:
            raise FlashError(
                f"任务 #{job_id} 已在执行（{updated['status']}），不支持中途取消——串口烧录中断会把芯片刷成半砖"
            )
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

    def _job_backend_config(self, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """任务实际使用的后端与参数：手动任务读 config_json，命名通道任务按名字解析。"""
        if job.get("manual"):
            try:
                stored = json.loads(job.get("config_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                stored = {}
            backend = str(job.get("backend") or "")
            if not has_flasher(backend):
                raise FlashError(f"任务 #{job['id']} 的烧录方式不存在：{backend or '（空）'}")
            return backend, stored if isinstance(stored, dict) else {}
        profiles = self._db.setting("flasher_profiles", None)
        if profiles is None:
            raise FlashError("烧录通道未配置")
        backend, config, _ = resolve_flasher_profile(profiles, job["profile"])
        return backend, config

    def _is_live_flash_owner(self, owner: str) -> bool:
        try:
            job_id = int(owner.split(":", 1)[1])
        except (IndexError, ValueError):
            return False
        with self._lock:
            if job_id in self._threads:
                return True
        row = self._db.one("SELECT status FROM flash_jobs WHERE id = ?", (job_id,))
        return row is not None and row["status"] in ("QUEUED", "RUNNING")

    def _release_stale_flash_owner(self, key: str) -> bool:
        owner = RESOURCES.owner_id(key)
        if not owner or not owner.startswith("flashjob:"):
            return False
        try:
            job_id = int(owner.split(":", 1)[1])
        except (IndexError, ValueError):
            return False
        with self._lock:
            if job_id in self._threads or owner in self._deferred_owners:
                return False
        if self._is_live_flash_owner(owner):
            return False
        RESOURCES.release(owner)
        return True

    def _update_queue_message(self, job_id: int, message: str) -> None:
        now = utc_now()
        with self._db.transaction() as connection:
            changed = connection.execute(
                "UPDATE flash_jobs SET message = ?, updated_at = ? "
                "WHERE id = ? AND status = 'QUEUED' AND message != ?",
                (message, now, job_id, message),
            ).rowcount
            if changed:
                self._sync(connection, job_id)

    def _acquire_slot_and_resources(
        self,
        job_id: int,
        job: dict[str, Any],
        owner: str,
        label: str,
        keys: list[str],
    ) -> bool:
        """并行槽位与目标资源同时原子到手才返回 True；等同串口期间不占槽位。"""
        last_wait_message = ""
        while True:
            if self._stopping:
                self._finish(job_id, "CANCELLED", "服务正在停止，任务不再执行", {})
                return False
            current = self.get(job_id)
            if current is None or current["status"] != "QUEUED":
                return False
            limit = max(1, int(self._db.setting("flash_job_parallel", 4)))
            occupied_now = self._occupied_resources()
            bound = False
            with self._lock:
                self._waiting_keys[job_id] = tuple(keys)
                older_waiting = any(
                    other_id < job_id and set(other_keys) & set(keys)
                    for other_id, other_keys in self._waiting_keys.items()
                    if other_id != job_id
                )
                if (
                    not self._stopping
                    and not older_waiting
                    and self._active < limit
                    and not (set(keys) & occupied_now.keys())
                ):
                    if RESOURCES.try_bind(owner, label, keys):
                        self._active += 1
                        self._waiting_keys.pop(job_id, None)
                        bound = True
            if bound:
                return True

            cleaned_stale = False
            for key in keys:
                if self._release_stale_flash_owner(key):
                    cleaned_stale = True
            if cleaned_stale:
                continue

            for key in keys:
                key_owner = RESOURCES.owner_id(key)
                if key in occupied_now or (
                    key_owner is not None
                    and not key_owner.startswith("flashjob:")
                ):
                    holder_label = occupied_now.get(key) or RESOURCES.holder(key) or key_owner
                    self._fail(
                        job_id, job,
                        f"{resource_label(key)} 正被 {holder_label} 占用",
                        time.monotonic(), {},
                    )
                    return False

            waiting_keys = [
                key for key in keys
                if (key_owner := RESOURCES.owner_id(key)) is not None and key_owner != owner
            ]
            if waiting_keys:
                labels = "、".join(resource_label(key) for key in waiting_keys)
                message = f"排队等待 {labels} 空闲…"
                if message != last_wait_message:
                    self._update_queue_message(job_id, message)
                    last_wait_message = message
            time.sleep(0.15)

    def _release_slot(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)

    def _progress_saver(self, job_id: int) -> Callable[[int, str], None]:
        last = {"percent": -1, "at": 0.0}

        def save(percent: int, message: str) -> None:
            now = time.monotonic()
            with self._lock:
                if job_id not in self._tracked_jobs:
                    return
                self._last_progress[job_id] = now
            if percent == last["percent"] and now - last["at"] < 2.0:
                return
            if now - last["at"] < _PROGRESS_MIN_INTERVAL and percent not in (0, 100):
                return
            last.update(percent=percent, at=now)
            self._db.execute(
                "UPDATE flash_jobs SET progress = MAX(progress, ?), message = ?, updated_at = ? "
                "WHERE id = ? AND status = 'RUNNING'",
                (max(0, min(int(percent), 100)), str(message)[:200], utc_now(), job_id),
            )

        return save

    def _worker(self, job_id: int) -> None:
        """单个烧录任务：原子等槽位和资源 → 烧录 → 同事务留痕收尾 → 释放。"""
        started = time.monotonic()
        try:
            job = self.get(job_id)
            if job is None or job["status"] == "CANCELLED":
                return
            self._run_job(job_id, job)
        except Exception as exc:  # noqa: BLE001 - worker 的一切异常都要收尾并尽量留痕
            log_exception()
            try:
                current = self.get(job_id)
                if current is not None and current["status"] in ("QUEUED", "RUNNING"):
                    self._fail(job_id, current, f"任务异常：{exc}", started, {})
            except Exception:
                log_exception()
        finally:
            with self._lock:
                self._tracked_jobs.discard(job_id)
                self._last_progress.pop(job_id, None)
                self._waiting_keys.pop(job_id, None)
                self._threads.pop(job_id, None)

    def _run_job(self, job_id: int, job: dict[str, Any]) -> None:
        current = self.get(job_id)
        if current is None or current["status"] != "QUEUED":
            return
        if self._stopping:
            self._finish(job_id, "CANCELLED", "服务正在停止，任务不再执行", {})
            return
        flasher = None
        bound = False
        slot_held = False
        stuck = False
        started = time.monotonic()
        owner = f"flashjob:{job_id}"
        stage_lines: list[str] = [
            f"# 任务 #{job_id} · 固件 {job['firmware_name']} v{job['firmware_version'] or '?'}",
            f"# SN {job['sn'] or '(自动编号)'} · 槽位 {job['target'] or '-'} · 工位 {job['station']} · 操作 {job['operator']}",
            f"# 通道 {job['profile']} · 提交 {job['created_at']}",
        ]
        try:
            try:
                backend, config = self._job_backend_config(job)
                channel_timeout_s = _config_timeout_seconds(config, f"任务 #{job_id}")
                flasher = create_flasher(backend, config)
                keys = flasher.resource_keys()
            except Exception as exc:  # noqa: BLE001 - 资源/配置准备失败也写失败追溯
                log_exception()
                self._fail(job_id, job, str(exc), started, {})
                return

            stage_lines[0] = f"# 任务 #{job_id} · 烧录方式 {backend} · 固件 {job['firmware_name']} v{job['firmware_version'] or '?'}"
            label = f"烧录台任务 #{job_id}（{job['sn'] or job['firmware_name']}）"
            if not self._acquire_slot_and_resources(job_id, job, owner, label, keys):
                return
            bound = True
            slot_held = True

            try:
                started_at = utc_now()
                with self._db.transaction() as connection:
                    claimed = connection.execute(
                        "UPDATE flash_jobs SET status = 'RUNNING', progress = 0, message = '开始烧录', backend = ?, "
                        "details_json = ?, updated_at = ? WHERE id = ? AND status = 'QUEUED'",
                        (backend, json_dumps({"started_at": started_at}), started_at, job_id),
                    ).rowcount
                    if claimed:
                        self._sync(connection, job_id)
                if not claimed:
                    return
                with self._lock:
                    self._tracked_jobs.add(job_id)
                    self._last_progress[job_id] = time.monotonic()
                started = time.monotonic()
                request = {
                    "firmware": str(job.get("firmware_id") or job["firmware_name"]),
                    "sn": job["sn"],
                    "target": job["target"],
                    "options": dict(job.get("options") or {}),
                    "variables": {},
                }
                saver = self._progress_saver(job_id)

                def record_progress(percent: int, message: str) -> None:
                    stage_lines.append(f"{utc_now()} [{int(percent):3d}%] {message}")
                    saver(percent, message)

                result_box: dict[str, Any] = {}
                error_box: dict[str, BaseException] = {}
                done = threading.Event()

                def run_flash() -> None:
                    try:
                        result_box["result"] = flasher.flash(request, on_progress=record_progress)
                    except BaseException as exc:  # noqa: BLE001 - 带回主线程统一处理
                        error_box["error"] = exc
                    finally:
                        done.set()

                run_thread = threading.Thread(target=run_flash, name=f"flash-run-{job_id}", daemon=True)
                run_thread.start()
                try:
                    configured_stall = float(self._db.setting("flash_stall_timeout_s", 180) or 180)
                except (TypeError, ValueError):
                    configured_stall = 180.0
                try:
                    option_timeout_s = _config_timeout_seconds(
                        {"timeout_ms": (job.get("options") or {}).get("timeout_ms")}, "任务选项"
                    )
                except FlashError:
                    option_timeout_s = 0.0
                timeout_s = max(option_timeout_s, channel_timeout_s)
                stall_seconds = max(
                    _MIN_STALL_SECONDS, configured_stall,
                    timeout_s + 30 if timeout_s else 0.0,
                )
                while not done.wait(timeout=1.0):
                    last_at = self._last_progress.get(job_id, started)
                    if time.monotonic() - last_at <= stall_seconds:
                        continue
                    stuck = True
                    stage_lines.append(f"{utc_now()} [!! ] 烧录卡死：超过 {int(stall_seconds)} 秒没有进度更新，断开烧录器")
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
                    return
                result = result_box.get("result") or {}
                if not isinstance(result, dict):
                    result = {"ok": False, "message": f"烧录返回格式异常：{type(result).__name__}"}
                details = dict(result.get("details") or {})
                result["product_model"] = job.get("product_model", "")
                ok = bool(result.get("ok"))
                result_message = str(result.get("message") or ("烧录完成" if ok else "烧录失败"))
                tag = "OK " if ok else "FAIL"
                stage_lines.append(f"{utc_now()} [{tag}] {result_message}")
                stage_lines.append(f"{utc_now()} [-- ] 产品 {job.get('product_model') or '通用（未指定）'} · SN {job.get('sn')}")
                verified = details.get("verified")
                if verified is True:
                    stage_lines.append(f"{utc_now()} [OK ] 回读校验：通过（Flash 内容与固件一致）")
                elif verified is False:
                    stage_lines.append(f"{utc_now()} [!! ] 回读校验：未执行/未开启（verify 选项关闭或该固件类型不支持回读）")
                else:
                    stage_lines.append(f"{utc_now()} [?? ] 该烧录方式未上报回读校验结论（以工具返回码/成功标识判定）")
                tool_log = details.get("log_file")
                log_text = "\n".join(stage_lines)
                if details.get("log_tail"):
                    log_text += f"\n\n# —— 工具输出尾部 ——\n{details['log_tail']}"
                stage_log = self._save_stage_log(log_text, job, backend)
                if stage_log:
                    details["log_file"] = stage_log
                    if tool_log and tool_log != stage_log:
                        details["tool_log_file"] = tool_log
                result["details"] = details
                duration_ms = int((time.monotonic() - started) * 1000)
                if not ok:
                    self._fail(job_id, job, result_message, started, details, result=result)
                    return
            except FlashError as exc:
                fail_details = dict(getattr(exc, "details", None) or {})
                stage_lines.append(f"{utc_now()} [FAIL] 烧录失败：{exc}")
                log_text = "\n".join(stage_lines)
                if fail_details.get("log_tail"):
                    log_text += f"\n\n# —— 工具输出尾部 ——\n{fail_details['log_tail']}"
                stage_log = self._save_stage_log(log_text, job, backend)
                if stage_log:
                    tool_log = fail_details.get("log_file")
                    fail_details["log_file"] = stage_log
                    if tool_log and tool_log != stage_log:
                        fail_details["tool_log_file"] = tool_log
                self._fail(job_id, job, str(exc), started, fail_details)
                return
            except Exception as exc:  # noqa: BLE001 - 烧录异常统一走失败收尾
                stage_lines.append(f"{utc_now()} [FAIL] 烧录异常：{exc}")
                stage_log = self._save_stage_log("\n".join(stage_lines), job, backend)
                self._fail(job_id, job, f"烧录异常：{exc}", started, {"log_file": stage_log} if stage_log else None)
                return

            context = {
                "run_id": "",
                "item": f"flash-job:{job_id}",
                "station": job["station"],
                "operator": job["operator"],
            }
            if not result.get("firmware"):
                result["firmware"] = _job_firmware_snapshot(job)
            record = build_flash_record(request, result, context)
            trace_error = ""
            try:
                finished = self._finish(
                    job_id, "OK", result_message, details, duration_ms, record=record,
                )
            except Exception as exc:  # noqa: BLE001 - 硬件已成功，追溯写失败不能改判烧录失败
                log_exception()
                trace_error = f"烧录成功但追溯记录写入失败：{exc}"[:500]
                finished = False
            latest = self.get(job_id)
            if not finished and latest is not None and latest["status"] in ("QUEUED", "RUNNING"):
                fallback_details = {
                    **details,
                    "trace_error": trace_error or "烧录成功但追溯记录写入失败",
                }
                try:
                    self._finish(
                        job_id, "OK", result_message, fallback_details, duration_ms, record=None,
                    )
                except Exception:
                    log_exception()
        finally:
            if flasher is not None:
                try:
                    flasher.close()
                except Exception:
                    pass
            deferred = stuck and bound and "run_thread" in locals() and run_thread.is_alive()
            if deferred:
                with self._lock:
                    self._deferred_owners.add(owner)

                def release_after_run_thread() -> None:
                    try:
                        run_thread.join()
                    finally:
                        RESOURCES.release(owner)
                        with self._lock:
                            self._deferred_owners.discard(owner)

                threading.Thread(
                    target=release_after_run_thread,
                    name=f"flash-release-{job_id}",
                    daemon=True,
                ).start()
            elif bound:
                RESOURCES.release(owner)
            if slot_held:
                self._release_slot()

    def _save_stage_log(self, text: str, job: dict[str, Any], backend: str) -> str:
        """落盘本次烧录的阶段时间线日志；磁盘写失败不遮蔽任务本身的结果。"""
        try:
            return save_flash_log(text, job["firmware_name"], backend)
        except Exception:
            traceback.print_exc()
            return ""

    def _trace_record(
        self,
        job: dict[str, Any],
        ok: bool,
        message: str,
        duration_ms: int,
        details: dict[str, Any],
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = {
            "firmware": str(job.get("firmware_id") or job.get("firmware_name") or ""),
            "sn": job.get("sn", ""),
            "target": job.get("target", ""),
            "options": dict(job.get("options") or {}),
            "variables": {},
        }
        payload = dict(result or {})
        payload.update({
            "ok": ok,
            "backend": payload.get("backend") or job.get("backend", ""),
            "firmware": payload.get("firmware") or _job_firmware_snapshot(job),
            "product_model": job.get("product_model", ""),
            "message": message,
            "duration_ms": duration_ms,
            "details": details,
            "finished_at": utc_now(),
        })
        context = {
            "run_id": "",
            "item": f"flash-job:{job['id']}",
            "station": job["station"],
            "operator": job["operator"],
        }
        return build_flash_record(request, payload, context)

    def _record_exists(self, connection: Any, job_id: int) -> bool:
        row = connection.execute(
            "SELECT 1 FROM flash_records WHERE item_path = ? LIMIT 1",
            (f"flash-job:{job_id}",),
        ).fetchone()
        return row is not None

    def _record_failure(self, job: dict[str, Any], job_id: int, message: str, duration_ms: int) -> None:
        """兼容旧调用：补一条尚不存在的追溯记录，不重复插、不改任务状态。"""
        try:
            record = self._trace_record(job, False, message, duration_ms, {})
            record["sn"] = str(record.get("sn") or "").strip() or next_auto_sn(self._db)
            with self._db.transaction() as connection:
                if not self._record_exists(connection, job_id):
                    _insert_flash_record_on_connection(connection, record, sn=record["sn"])
        except Exception:
            log_exception()

    def _fail(
        self,
        job_id: int,
        job: dict[str, Any],
        message: str,
        started: float,
        details: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        """失败收尾：flash_records 与 flash_jobs 终态在同一事务写入，幂等。"""
        current = self.get(job_id)
        if current is None or current["status"] not in ("QUEUED", "RUNNING"):
            return
        fail_details = dict(details or {})
        if "\n" in message or "\r" in message:
            raw = message
            summary = summarize_tool_error(raw)
            if summary:
                message = summary
            fail_details = {"log_tail": raw[-2000:], **fail_details}
        duration_ms = int((time.monotonic() - started) * 1000)
        try:
            record = self._trace_record(current, False, message, duration_ms, fail_details, result=result)
            record["sn"] = str(record.get("sn") or "").strip() or next_auto_sn(self._db)
            self._finish(job_id, "FAIL", message, fail_details, duration_ms, record=record)
        except Exception as exc:  # noqa: BLE001 - 追溯异常也不能把任务留 RUNNING
            log_exception()
            fallback_details = {**fail_details, "trace_error": str(exc)[:500]}
            try:
                self._finish(job_id, "FAIL", message, fallback_details, duration_ms, record=None)
            except Exception:
                log_exception()

    def _finish(
        self,
        job_id: int,
        status: str,
        message: str,
        details: dict[str, Any],
        duration_ms: int | None = None,
        record: dict[str, Any] | None = None,
    ) -> bool:
        """同事务写追溯记录（按 item_path 幂等）和任务终态（仅 QUEUED/RUNNING 可改）。"""
        now = utc_now()
        record_sn = ""
        if record is not None:
            record_sn = str(record.get("sn") or "").strip()
            if not record_sn:
                record_sn = next_auto_sn(self._db)
        with self._db.transaction() as connection:
            current = connection.execute(
                "SELECT status, progress, details_json FROM flash_jobs WHERE id = ?", (job_id,),
            ).fetchone()
            if current is None or current["status"] not in ("QUEUED", "RUNNING"):
                return False
            try:
                current_details = json.loads(current["details_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                current_details = {}
            started_at = current_details.get("started_at") if isinstance(current_details, dict) else None
            payload = {**({"started_at": started_at} if started_at else {}), **details}
            if duration_ms is not None:
                payload["duration_ms"] = duration_ms
            if record is not None and not self._record_exists(connection, job_id):
                _insert_flash_record_on_connection(connection, record, sn=record_sn)
            progress = 100 if status == "OK" else int(current["progress"] or 0)
            changed = connection.execute(
                "UPDATE flash_jobs SET status = ?, progress = ?, message = ?, details_json = ?, finished_at = ?, "
                "updated_at = ? WHERE id = ? AND status IN ('QUEUED', 'RUNNING')",
                (status, progress, message[:500], json_dumps(payload), now, now, job_id),
            ).rowcount
            if changed:
                self._sync(connection, job_id)
            return bool(changed)

    def _progress_of(self, job_id: int) -> int:
        row = self._db.one("SELECT progress FROM flash_jobs WHERE id = ?", (job_id,))
        return int(row["progress"]) if row is not None else 0
