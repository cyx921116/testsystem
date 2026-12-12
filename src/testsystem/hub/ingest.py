"""Hub 数据上行接口：运行包、报告状态、烧录、老化、扫码与审计。

- 运行包以 (station_code, run_id) 幂等；报告号已存在且内容哈希不同则拒绝（报告不可改）；
  单步调试的运行包不带报告（``run.debug`` 为真），只落运行、测试项与控制事件；
- 报告 JSON 存 artifacts/，数据库只存索引、摘要与校验值；
- 所有批量接口按自然键 upsert，重复上传不会产生重复行；
- 设备 token 认证终端实例；数据里的工站按主数据校验（一台服务器可服务多个工位）。

状态类数据（老化任务 / 通道快照、烧录台任务、MES 上传结果）在顶层带一个递增的 ``seq``（终端发件箱行号）：
终端某次发送失败后重试时，旧快照可能晚于新快照到达，这里按 seq 丢弃比已存的旧的快照，
通道状态不会从“已结束”倒退回“运行中”。

同一套路由用在两处：厂内 Hub 接收终端数据；云端汇总服务接收 Hub 转发的数据。
厂内 Hub 在落库的同一个事务里把原始载荷记进上行日志（``ctx.journal``），供上报线程转发给云端；
云端没有上行日志（``ctx.journal`` 为 None）。
"""
from __future__ import annotations

import functools
import json
import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException

from ..hubsync import ingest as edge_ingest
from ..utils import json_dumps, sha256_json, utc_now
from .context import HubContext
from .devices import SITE_WIDE, device_dependency
from .stats_common import note_data_changed

logger = logging.getLogger("testsystem")


def _fresh_statistics(handler):
    """收到一批测试数据后让看板与各统计页的缓存立即失效（不必等它们按秒过期才看到新报告）。

    重复上传、被忽略的批次没有改动任何数据，不作废缓存。
    """
    @functools.wraps(handler)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = handler(*args, **kwargs)
        if isinstance(result, dict) and result.get("ok") and not result.get("duplicate") and not result.get("ignored"):
            note_data_changed()
        return result

    return wrapper


def _check_station(db: Any, station: str, device: Any) -> None:
    """校验上传数据的工站：设备自己的工站直接放行；其他工站必须已存在于 Hub 主数据。

    一台服务器可以服务多个工位（各浏览器选不同工站），所以不强制工站必须等于设备 token 的工站；
    但主数据里没有的工站会被拒绝，避免把数据记到不存在的工站上。Hub 还没有工站主数据时放行，
    便于首次启用时先把数据带上来。

    云端的站点接入账号（工站编号为 ``*``）收到的数据是厂内 Hub 转发的，工站在厂内已经按
    厂内主数据校验过，这里不再校验——否则工站后来被删除时，补传的历史运行会在云端永远被拒。
    """
    if not station:
        raise HTTPException(422, "缺少工站编号")
    if device["station_code"] == SITE_WIDE:
        return
    if station == device["station_code"]:
        return
    if db.one("SELECT 1 FROM stations LIMIT 1") is None:
        return
    if db.one("SELECT 1 FROM stations WHERE code = ? AND deleted_at IS NULL", (station,)) is None:
        raise HTTPException(409, detail={"message": f"工站 {station} 不在主数据中，请先同步工站", "code": "station_missing"})


def _batch_key(station: str, payload: dict[str, Any], kind: str) -> str:
    """批量数据在发件箱里的实体键。

    要带工站前缀：批次号是各终端本地的自增号（``flash-1`` 在两台终端上都会出现），
    只用批次号的话发件箱会把不同工站的批次合并成一条，丢掉先到的那一批。
    """
    batch_id = str(payload.get("batch_id") or "").strip()
    return f"{station}:{batch_id}" if batch_id else f"{station}:{kind}:{uuid4().hex}"


def create_ingest_router(ctx: HubContext) -> APIRouter:
    """构建 /api/v1/ingest 路由。"""
    router = APIRouter(prefix="/api/v1/ingest", tags=["Hub 数据上行"])
    require_device = device_dependency(ctx.identity)
    journal = ctx.journal

    @router.post("/run")
    @_fresh_statistics
    def ingest_run(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """接收一个运行包：运行、测试项、控制事件、烧录记录与报告一次落库。

        正式测试（``run.debug`` 为假）必须带报告；单步调试不产生报告，只落运行、测试项与控制事件，
        也不写入 SN 谱系（调试不是正式测试，不该改动产品的追溯信息）。
        """
        db = ctx.data_for(device["site_code"])
        storage = ctx.storage_for(device["site_code"])
        run = payload.get("run") or {}
        report = payload.get("report") or {}
        run_id = str(run.get("id") or "").strip()
        station = str(run.get("station") or device["station_code"]).strip()
        debug = bool(run.get("debug"))
        report_no = str(report.get("report_no") or "").strip()
        report_json = report.get("report_json")
        if not run_id:
            raise HTTPException(422, "运行包缺少 run.id")
        if not debug and (not report_no or not isinstance(report_json, dict)):
            raise HTTPException(422, "运行包缺少 report.report_no / report.report_json")
        _check_station(db, station, device)

        artifact_path = artifact_sha = ""
        artifact_bytes = 0
        if debug:
            if db.one("SELECT 1 FROM test_runs WHERE id = ?", (run_id,)) is not None:
                _touch_batch(db, station, payload, "run", 1)
                return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": ""}
        else:
            artifact_sha = sha256_json(report_json)
            existing = db.one("SELECT report_no, run_id, artifact_sha256 FROM reports WHERE report_no = ?", (report_no,))
            if existing is not None and existing["artifact_sha256"] != artifact_sha:
                raise HTTPException(409, f"报告 {report_no} 已存在且内容不同（报告不可修改）")
            if existing is not None:
                _touch_batch(db, station, payload, "run", 1)
                return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": report_no}
            artifact_path, artifact_sha, artifact_bytes = storage.save_report(report_no, report_json)

        # 上报云端用原样载荷，只补上原始终端的设备 ID（test_runs.device_id 存的也是它）
        origin = payload.get("device") if isinstance(payload.get("device"), dict) else {}
        origin_device = origin.get("device_id") or device["device_id"] or ""
        relayed = {**payload, "device": {**origin, "device_id": origin_device, "station": station}}
        relative: str | None = None
        if journal is not None and journal.active:
            try:
                # 写文件放在事务之外，不占数据库写锁
                relative = journal.prepare_run(run_id, relayed)
            except OSError:
                # 磁盘满等：报告必须照常入库。这份报告没有云端确认标记，之后可以「上传历史报告」补上
                logger.exception("运行包 %s 写上报文件失败，本次不入上报队列", run_id)

        now = utc_now()
        snapshot = run.get("script_snapshot") if isinstance(run.get("script_snapshot"), dict) else {}
        snapshot_hash = str(run.get("flow_snapshot_hash") or (sha256_json(snapshot) if snapshot else ""))
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        try:
            with db.transaction() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO test_runs(id, station_code, device_id, sn, product_model, flow_uid, "
                    "flow_version, flow_hash, flow_snapshot_hash, operator, status, error, debug, started_at, "
                    "finished_at, duration_ms, clock_skew_ms, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        station,
                        origin_device,
                        str(run.get("sn") or ""),
                        str(run.get("product_model") or ""),
                        str(run.get("flow_uid") or ""),
                        int(run.get("flow_version") or 0),
                        str(run.get("flow_hash") or ""),
                        snapshot_hash,
                        str(run.get("operator") or ""),
                        str(run.get("status") or ""),
                        run.get("error"),
                        1 if run.get("debug") else 0,
                        str(run.get("started_at") or now),
                        run.get("finished_at"),
                        int(run.get("duration_ms") or 0),
                        int(run.get("clock_skew_ms") or 0),
                        now,
                    ),
                )
                for item in payload.get("items") or []:
                    _upsert_item(connection, run_id, item)
                for control in payload.get("controls") or []:
                    _upsert_control(connection, run_id, control)
                for record in payload.get("flash_records") or []:
                    _upsert_flash(connection, station, record, now)
                if not debug:
                    connection.execute(
                        "INSERT INTO reports(report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, "
                        "status, summary_json, artifact_path, artifact_sha256, artifact_bytes, started_at, finished_at, "
                        "duration_ms, mes_status, mes_attempts, uploaded_at, received_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            report_no,
                            run_id,
                            station,
                            str(report_json.get("sn") or run.get("sn") or ""),
                            str(report_json.get("product_model") or run.get("product_model") or ""),
                            str(run.get("flow_uid") or ""),
                            int(run.get("flow_version") or 0),
                            str(report.get("status") or run.get("status") or ""),
                            json_dumps(summary),
                            artifact_path,
                            artifact_sha,
                            artifact_bytes,
                            str(report.get("started_at") or run.get("started_at") or now),
                            str(report.get("finished_at") or run.get("finished_at") or now),
                            int(report.get("duration_ms") or run.get("duration_ms") or 0),
                            str(report.get("mes_status") or ""),
                            int(report.get("mes_attempts") or 0),
                            report.get("uploaded_at") or None,
                            now,
                        ),
                    )
                    _upsert_sn(
                        connection,
                        str(report_json.get("sn") or run.get("sn") or ""),
                        str(report_json.get("product_model") or run.get("product_model") or ""),
                        station,
                        str(run.get("started_at") or now),
                        str(run.get("finished_at") or now),
                    )
                if snapshot and snapshot_hash:
                    connection.execute(
                        "INSERT OR IGNORE INTO flow_snapshots(hash, definition_json, created_at) VALUES (?, ?, ?)",
                        (snapshot_hash, json_dumps(snapshot), now),
                    )
                if relative is not None:
                    # 运行包与这份报告在同一个事务里入队：要么都成，要么都不成立
                    journal.record_run(connection, run_id, relative)
                    relative = None
        except BaseException:
            if relative is not None:
                edge_ingest.drop_bundle(journal.data_dir, relative)
            raise
        _touch_batch(db, station, payload, "run", 1)
        return {"ok": True, "run_id": run_id, "report_no": report_no}

    @router.post("/report-state")
    @_fresh_statistics
    def report_state(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """报告状态事件：移入回收站 / 恢复 / 彻底删除，以及 MES 上传结果（``action=mes``）。

        运行包是在报告落库那一刻入队的，那时 MES 还没上传；之后每次上传的结果由 ``mes`` 事件补上
        （最新状态、尝试次数、每次上传的留痕）。事件依赖对应的运行包，一定排在运行包之后到达。
        """
        db = ctx.data_for(device["site_code"])
        storage = ctx.storage_for(device["site_code"])
        report_no = str(payload.get("report_no") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not report_no or action not in {"delete", "restore", "purge", "mes"}:
            raise HTTPException(422, "缺少 report_no 或 action 非法")
        row = db.one("SELECT run_id, station_code FROM reports WHERE report_no = ?", (report_no,))
        if row is None:
            return {"ok": True, "ignored": True}
        run_id = str(row["run_id"] or "")
        event = {"report_no": report_no, "action": action, "at": str(payload.get("at") or utc_now())}
        with db.transaction() as connection:
            if action == "mes":
                _apply_mes_state(connection, row["station_code"], report_no, payload)
                event = {**event, "mes": payload.get("mes"), "logs": payload.get("logs")}
            elif action == "delete":
                connection.execute("UPDATE reports SET deleted_at = ? WHERE report_no = ?", (utc_now(), report_no))
            elif action == "restore":
                connection.execute("UPDATE reports SET deleted_at = NULL WHERE report_no = ?", (report_no,))
            else:
                connection.execute("DELETE FROM reports WHERE report_no = ?", (report_no,))
            if journal is not None and journal.active:
                # 等对应的运行包先送达云端，避免云端出现“报告还没到就被删除/恢复/MES 状态先到”
                journal.record(
                    connection, "report.state", f"{report_no}:{action}", event, depends_on=run_id or None
                )
        if action == "purge":
            storage.discard_report(report_no)
        return {"ok": True}

    @router.post("/flash")
    @_fresh_statistics
    def ingest_flash(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """烧录记录与烧录台任务上行。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device)
        records = payload.get("records") or []
        job = payload.get("job")
        now = utc_now()
        with db.transaction() as connection:
            for record in records:
                _upsert_flash(connection, station, record, now)
            if isinstance(job, dict) and str(job.get("id") or ""):
                _upsert_flash_job(connection, station, job, now, payload.get("seq"))
            if journal is not None and journal.active and (records or job):
                journal.record(connection, "flash.batch", _batch_key(station, payload, "flash"), payload)
        _touch_batch(db, station, payload, "flash", len(records) + (1 if job else 0))
        return {"ok": True, "count": len(records)}

    @router.post("/aging")
    @_fresh_statistics
    def ingest_aging(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """老化任务 / 通道 / 轮次上行。

        - 轮次按 (工站, local_id) 幂等，重复上传不产生重复行；
        - 批次顶层的 ``seq``：任务 / 通道快照比已存的旧（终端重试造成的晚到）就丢弃；通道换绑了 SN 时，
          先把上一台的最终结果归档进 ``aging_segments``；
        - ``deleted`` 为真：终端删除了这个任务——打墓碑并清掉它的通道、台档案与轮次；
          之后再收到这个任务的数据（断网期间积压的轮次包）一律拒收。
        """
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device)
        now = utc_now()
        job = payload.get("job") if isinstance(payload.get("job"), dict) else {}
        channels = [item for item in (payload.get("channels") or []) if isinstance(item, dict)]
        cycles = [item for item in (payload.get("cycles") or []) if isinstance(item, dict)]
        job_id = str(job.get("id") or "")
        if not job_id:
            for item in (*channels, *cycles):
                job_id = str(item.get("job_id") or "")
                if job_id:
                    break
        if not job_id:
            raise HTTPException(422, "缺少老化任务 id")
        # seq 在整份数据的顶层：同一个批次里的任务 / 通道快照是同一时刻拍的，共用一个新旧号
        seq = payload.get("seq")
        dropped = 0
        relay = bool(job or channels or cycles)
        with db.transaction() as connection:
            if payload.get("deleted"):
                for table in ("aging_cycles", "aging_segments", "aging_channels"):
                    connection.execute(f"DELETE FROM {table} WHERE station_code = ? AND job_id = ?", (station, job_id))
                if connection.execute(
                    "SELECT 1 FROM aging_jobs WHERE station_code = ? AND job_id = ?", (station, job_id)
                ).fetchone() is None:
                    # 服务器上还没见过这个任务（任务建好没多久就删了，状态包排在后面）：补一行任务再打墓碑
                    _upsert_aging_job(connection, station, job, now, seq)
                connection.execute(
                    "UPDATE aging_jobs SET deleted_at = COALESCE(deleted_at, ?) WHERE station_code = ? AND job_id = ?",
                    (now, station, job_id),
                )
                dropped, job = len(channels) + len(cycles), None
                channels, cycles = [], []
            elif connection.execute(
                "SELECT 1 FROM aging_jobs WHERE station_code = ? AND job_id = ? AND deleted_at IS NOT NULL",
                (station, job_id),
            ).fetchone() is not None:
                # 已删除任务的晚到数据：拒收，也不再往云端转发（云端同样会拒收）
                dropped, relay = 1 + len(channels) + len(cycles), False
                job, channels, cycles = None, [], []
            if job:
                dropped += _upsert_aging_job(connection, station, job, now, seq)
                for channel in channels:
                    dropped += _upsert_aging_channel(connection, station, job_id, channel, now, seq)
                if payload.get("complete"):
                    # 完整快照：终端删掉的通道（只能删从未启动过的）在这里跟着删
                    numbers = [int(item.get("channel_no") or 0) for item in channels]
                    placeholders = ",".join("?" for _ in numbers) if numbers else "NULL"
                    connection.execute(
                        "DELETE FROM aging_channels WHERE station_code = ? AND job_id = ? "
                        f"AND channel_no NOT IN ({placeholders})",
                        (station, job_id, *numbers),
                    )
            for cycle in cycles:
                _upsert_aging_cycle(connection, station, job_id, cycle, now)
            if job:
                _refresh_aging_job(connection, station, job_id)
            if journal is not None and journal.active and relay:
                journal.record(connection, "aging.batch", _batch_key(station, payload, "aging"), payload)
        _touch_batch(db, station, payload, "aging", len(channels) + len(cycles))
        return {"ok": True, "channels": len(channels), "cycles": len(cycles), "dropped": dropped}

    @router.post("/scan")
    @_fresh_statistics
    def ingest_scan(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """扫码预检结果批量上行：每次扫码的放行 / 拦截结果与原因。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device)
        events = [item for item in (payload.get("events") or []) if isinstance(item, dict)]
        now = utc_now()
        with db.transaction() as connection:
            for event in events:
                local_id = int(event.get("id") or event.get("local_id") or 0)
                if local_id <= 0:
                    continue
                created_at = str(event.get("created_at") or now)
                connection.execute(
                    "INSERT OR REPLACE INTO scan_events(station_code, local_id, sn, product_model, flow_uid, "
                    "script_name, username, can_start, reason, created_at, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        station,
                        local_id,
                        str(event.get("sn") or "")[:120],
                        str(event.get("product_model") or "")[:64],
                        str(event.get("flow_uid") or "")[:120],
                        str(event.get("script_name") or "")[:200],
                        str(event.get("username") or "")[:64],
                        1 if event.get("can_start") else 0,
                        str(event.get("reason") or "")[:32],
                        created_at,
                        now,
                    ),
                )
                if event.get("can_start") and event.get("sn"):
                    # 放行的扫码说明这个 SN 属于当前流程的产品：并入 SN 谱系。被拦截的不并——
                    # “SN 已绑定别的型号”那次扫码报的是流程的产品，不是 SN 实际的型号
                    _upsert_sn(
                        connection,
                        str(event.get("sn") or "")[:120],
                        str(event.get("product_model") or "")[:64],
                        station,
                        created_at,
                        created_at,
                    )
            if journal is not None and journal.active and events:
                journal.record(connection, "scan.batch", _batch_key(station, payload, "scan"), payload)
        _touch_batch(db, station, payload, "scan", len(events))
        return {"ok": True, "count": len(events)}

    @router.post("/audit")
    @_fresh_statistics
    def ingest_audit(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """审计日志批量上行。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device)
        records = payload.get("records") or []
        now = utc_now()
        with db.transaction() as connection:
            for record in records:
                connection.execute(
                    "INSERT OR REPLACE INTO audit_logs(station_code, local_id, created_at, username, role, action, "
                    "target, detail_json, ip, status_code, success, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        station,
                        int(record.get("id") or record.get("local_id") or 0),
                        str(record.get("created_at") or now),
                        str(record.get("username") or ""),
                        str(record.get("role") or ""),
                        str(record.get("action") or ""),
                        str(record.get("target") or ""),
                        json_dumps(record.get("detail") or {}),
                        str(record.get("ip") or ""),
                        int(record.get("status_code") or 0),
                        1 if record.get("success", True) else 0,
                        now,
                    ),
                )
            if journal is not None and journal.active and records:
                journal.record(connection, "audit.batch", _batch_key(station, payload, "audit"), payload)
        _touch_batch(db, station, payload, "audit", len(records))
        return {"ok": True, "count": len(records)}

    return router


def _upsert_item(connection: Any, run_id: str, item: dict[str, Any]) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO test_items(run_id, item_id, node_id, path, iteration, item_name, sequence, status, "
        "expected, actual, message, attempts, details_json, prints_json, started_at, finished_at, duration_ms, skipped) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            str(item.get("item_id") or ""),
            item.get("node_id"),
            item.get("path"),
            item.get("iteration"),
            str(item.get("item_name") or ""),
            int(item.get("sequence") or 0),
            str(item.get("status") or ""),
            item.get("expected"),
            item.get("actual"),
            item.get("message"),
            int(item.get("attempts") or 0),
            _text_json(item.get("details_json"), "[]"),
            _text_json(item.get("prints_json"), "[]"),
            item.get("started_at"),
            item.get("finished_at"),
            int(item.get("duration_ms") or 0),
            1 if item.get("skipped") else 0,
        ),
    )


def _upsert_control(connection: Any, run_id: str, control: dict[str, Any]) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO control_events(run_id, node_id, node_name, node_type, path, status, details_json, "
        "started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            str(control.get("node_id") or ""),
            str(control.get("node_name") or ""),
            str(control.get("node_type") or ""),
            str(control.get("path") or ""),
            str(control.get("status") or ""),
            _text_json(control.get("details_json"), "{}"),
            str(control.get("started_at") or ""),
            control.get("finished_at"),
        ),
    )


def _upsert_flash(connection: Any, station: str, record: dict[str, Any], now: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO flash_records(station_code, local_id, run_id, item_path, sn, operator, product_model, "
        "firmware_name, firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, "
        "finished_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            int(record.get("local_id") or record.get("id") or 0),
            record.get("run_id"),
            record.get("item_path"),
            str(record.get("sn") or ""),
            str(record.get("operator") or ""),
            str(record.get("product_model") or ""),
            str(record.get("firmware_name") or ""),
            str(record.get("firmware_version") or ""),
            str(record.get("firmware_sha256") or ""),
            str(record.get("backend") or ""),
            1 if record.get("ok") else 0,
            str(record.get("message") or ""),
            int(record.get("duration_ms") or 0),
            _text_json(record.get("details_json"), "{}"),
            str(record.get("finished_at") or now),
            now,
        ),
    )


def _is_stale(incoming: Any, stored: Any) -> bool:
    """状态快照比库里已存的旧（终端重试造成的晚到）。不带 seq 的老版本终端发来的数据一律当作不旧。"""
    try:
        new, old = int(incoming or 0), int(stored or 0)
    except (TypeError, ValueError):
        return False
    return new > 0 and new < old


def _apply_mes_state(connection: Any, station: str, report_no: str, payload: dict[str, Any]) -> None:
    """MES 上传结果：更新报告行的最新状态，并把每次上传的留痕补齐（按尝试次数幂等）。"""
    mes = payload.get("mes") if isinstance(payload.get("mes"), dict) else {}
    now = utc_now()
    previous = connection.execute("SELECT mes_seq FROM reports WHERE report_no = ?", (report_no,)).fetchone()
    if previous is not None and _is_stale(payload.get("seq"), previous["mes_seq"]):
        return
    connection.execute(
        "UPDATE reports SET mes_status = ?, mes_attempts = ?, uploaded_at = ?, mes_response = ?, mes_seq = ? "
        "WHERE report_no = ?",
        (
            str(mes.get("status") or "")[:16],
            int(mes.get("attempts") or 0),
            mes.get("uploaded_at") or None,
            str(mes.get("response") or "")[:8000] or None,
            int(payload.get("seq") or 0),
            report_no,
        ),
    )
    for log in payload.get("logs") or []:
        if not isinstance(log, dict) or int(log.get("attempt") or 0) <= 0:
            continue
        connection.execute(
            "INSERT OR REPLACE INTO mes_upload_logs(station_code, report_no, attempt, success, response, "
            "created_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                station,
                report_no,
                int(log.get("attempt")),
                1 if log.get("success") else 0,
                str(log.get("response") or "")[:8000],
                str(log.get("created_at") or now),
                now,
            ),
        )


def _upsert_flash_job(connection: Any, station: str, job: dict[str, Any], now: str, seq: Any = 0) -> None:
    """烧录台任务快照（按终端的任务 id 幂等）；``seq`` 比已存的旧就丢弃。"""
    local_id = int(job.get("id") or 0)
    if local_id <= 0:
        return
    previous = connection.execute(
        "SELECT seq FROM flash_jobs WHERE station_code = ? AND local_id = ?", (station, local_id)
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return
    details = job.get("details") if isinstance(job.get("details"), dict) else {}
    connection.execute(
        "INSERT OR REPLACE INTO flash_jobs(station_code, local_id, profile, backend, manual, firmware_name, "
        "firmware_version, firmware_sha256, sn, target, product_model, operator, status, progress, message, "
        "duration_ms, details_json, created_at, started_at, finished_at, received_at, seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            local_id,
            str(job.get("profile") or "")[:64],
            str(job.get("backend") or "")[:32],
            1 if job.get("manual") else 0,
            str(job.get("firmware_name") or "")[:120],
            str(job.get("firmware_version") or "")[:64],
            str(job.get("firmware_sha256") or ""),
            str(job.get("sn") or "")[:120],
            str(job.get("target") or "")[:64],
            str(job.get("product_model") or "")[:64],
            str(job.get("operator") or "")[:64],
            str(job.get("status") or "")[:16],
            int(job.get("progress") or 0),
            str(job.get("message") or "")[:500],
            int(job.get("duration_ms") or 0),
            json_dumps(details),
            str(job.get("created_at") or now),
            job.get("started_at"),
            job.get("finished_at"),
            now,
            int(seq or 0),
        ),
    )


def _upsert_aging_job(connection: Any, station: str, job: dict[str, Any], now: str, seq: Any = 0) -> int:
    """老化任务快照；返回 1 表示这是晚到的旧快照（``seq`` 比已存的旧）、已丢弃。"""
    job_id = str(job.get("id") or "")
    if not job_id:
        return 0
    previous = connection.execute(
        "SELECT seq FROM aging_jobs WHERE station_code = ? AND job_id = ?", (station, job_id)
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return 1
    connection.execute(
        "INSERT OR REPLACE INTO aging_jobs(station_code, job_id, name, product_model, script_name, "
        "script_version, operator, config_json, created_at, ended_at, received_at, seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            job_id,
            str(job.get("name") or "")[:64],
            str(job.get("product_model") or "")[:64],
            str(job.get("script_name") or "")[:200],
            int(job.get("script_version") or 0),
            str(job.get("operator") or "")[:64],
            json_dumps(job.get("config") or {}),
            str(job.get("created_at") or now),
            None,
            now,
            int(seq or 0),
        ),
    )
    return 0


def _upsert_aging_channel(
    connection: Any, station: str, job_id: str, channel: dict[str, Any], now: str, seq: Any = 0
) -> int:
    """老化通道快照；返回 1 表示这是晚到的旧快照（``seq`` 比已存的旧）、已丢弃。

    通道换绑了 SN（清空后上了新的一台）：上一台的最终结果先归档进 ``aging_segments``，
    老化良率按“台”统计靠的是归档行——通道行只保留当前这一台。
    """
    number = int(channel.get("channel_no") or 0)
    if number <= 0:
        return 0
    owner = str(channel.get("job_id") or job_id)
    previous = connection.execute(
        "SELECT * FROM aging_channels WHERE station_code = ? AND job_id = ? AND channel_no = ?",
        (station, owner, number),
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return 1
    sn = channel.get("sn")
    if previous is not None and previous["sn"] and previous["sn"] != sn:
        connection.execute(
            "INSERT OR REPLACE INTO aging_segments(station_code, job_id, channel_no, sn, status, cycle_count, "
            "pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, last_message, elapsed_s, "
            "script_name, script_version, started_at, finished_at, stats_json, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                *(previous[key] for key in (
                    "station_code", "job_id", "channel_no", "sn", "status", "cycle_count", "pass_count", "fail_count",
                    "first_fail_at", "first_fail_cycle", "last_cycle_at", "last_message", "elapsed_s", "script_name",
                    "script_version", "started_at", "finished_at", "stats_json",
                )),
                now,
            ),
        )
    # 起止时间 / 统计 / 数值只有完整快照才带：轻量快照（每一轮）不带这四个键，保留库里已有的值
    full = [1 if key in channel else 0 for key in ("started_at", "finished_at", "stats", "values")]
    connection.execute(
        "INSERT INTO aging_channels(station_code, job_id, channel_no, sn, status, "
        "cycle_count, pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, "
        "last_message, elapsed_s, script_name, script_version, started_at, finished_at, stats_json, "
        "values_json, received_at, seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(station_code, job_id, channel_no) DO UPDATE SET "
        "sn = excluded.sn, status = excluded.status, cycle_count = excluded.cycle_count, "
        "pass_count = excluded.pass_count, fail_count = excluded.fail_count, "
        "first_fail_at = excluded.first_fail_at, first_fail_cycle = excluded.first_fail_cycle, "
        "last_cycle_at = excluded.last_cycle_at, last_message = excluded.last_message, "
        "elapsed_s = excluded.elapsed_s, script_name = excluded.script_name, "
        "script_version = excluded.script_version, "
        "started_at = CASE WHEN ? THEN excluded.started_at ELSE aging_channels.started_at END, "
        "finished_at = CASE WHEN ? THEN excluded.finished_at ELSE aging_channels.finished_at END, "
        "stats_json = CASE WHEN ? THEN excluded.stats_json ELSE aging_channels.stats_json END, "
        "values_json = CASE WHEN ? THEN excluded.values_json ELSE aging_channels.values_json END, "
        "received_at = excluded.received_at, seq = excluded.seq",
        (
            station,
            owner,
            number,
            sn,
            str(channel.get("status") or "")[:16],
            int(channel.get("cycle_count") or 0),
            int(channel.get("pass_count") or 0),
            int(channel.get("fail_count") or 0),
            channel.get("first_fail_at"),
            channel.get("first_fail_cycle"),
            channel.get("last_cycle_at"),
            channel.get("last_message"),
            float(channel.get("elapsed_s") or 0),
            channel.get("script_name"),
            channel.get("script_version"),
            channel.get("started_at"),
            channel.get("finished_at"),
            json_dumps(channel.get("stats") or {}),
            json_dumps(channel.get("values") or {}),
            now,
            int(seq or 0),
            *full,
        ),
    )
    return 0


def _upsert_aging_cycle(connection: Any, station: str, job_id: str, cycle: dict[str, Any], now: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO aging_cycles(station_code, local_id, job_id, channel_no, cycle_no, sn, "
        "status, started_at, duration_ms, message, values_json, steps_json, script_name, script_version, received_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            int(cycle.get("id") or cycle.get("local_id") or 0),
            str(cycle.get("job_id") or job_id),
            int(cycle.get("channel_no") or 0),
            int(cycle.get("cycle_no") or 0),
            cycle.get("sn"),
            str(cycle.get("status") or "")[:16],
            str(cycle.get("started_at") or now),
            int(cycle.get("duration_ms") or 0),
            cycle.get("message"),
            json_dumps(cycle.get("values") or {}),
            json_dumps(cycle.get("steps") or []) if cycle.get("steps") is not None else None,
            cycle.get("script_name"),
            cycle.get("script_version"),
            now,
        ),
    )


def _refresh_aging_job(connection: Any, station: str, job_id: str) -> None:
    """任务的结束时间：全部通道都不再运行、也没有未开始的通道时，取最晚的通道结束时间。"""
    row = connection.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'RUNNING'), 0) AS running, "
        "COALESCE(SUM(status = 'IDLE'), 0) AS idle, MAX(finished_at) AS ended "
        "FROM aging_channels WHERE station_code = ? AND job_id = ?",
        (station, job_id),
    ).fetchone()
    ended = row["ended"] if row is not None and row["total"] and not row["running"] and not row["idle"] else None
    connection.execute(
        "UPDATE aging_jobs SET ended_at = ? WHERE station_code = ? AND job_id = ?", (ended, station, job_id)
    )


def _upsert_sn(connection: Any, sn: str, product_model: str, station: str, first_seen: str, last_seen: str) -> None:
    if not sn:
        return
    connection.execute(
        "INSERT INTO sn_registry(sn, product_model, first_seen_at, last_seen_at, last_station_code) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(sn) DO UPDATE SET product_model = excluded.product_model, "
        "last_seen_at = MAX(sn_registry.last_seen_at, excluded.last_seen_at), "
        "last_station_code = excluded.last_station_code",
        (sn, product_model, first_seen, last_seen, station),
    )


def _text_json(value: Any, fallback: str) -> str:
    """边缘端传来的 details_json/prints_json 可能已经是字符串，统一存文本。"""
    if value is None:
        return fallback
    if isinstance(value, str):
        return value
    return json_dumps(value)


def _touch_batch(db: Any, station: str, payload: dict[str, Any], kind: str, count: int) -> None:
    """记录上行批次（幂等键：工站 + batch_id），便于排障与对账。

    工站取数据自己的工站而不是 token 的工站：一台服务器可以服务多个工位，Hub 上报云端用的是
    站点接入账号（工站编号为 ``*``）。
    """
    batch_id = str(payload.get("batch_id") or "").strip()
    if not batch_id:
        return
    try:
        db.execute(
            "INSERT OR IGNORE INTO ingest_batches(station_code, batch_id, kind, event_count, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (station, batch_id, kind, count, utc_now()),
        )
    except Exception:  # noqa: BLE001 - 批次记录失败不影响数据落库
        pass
