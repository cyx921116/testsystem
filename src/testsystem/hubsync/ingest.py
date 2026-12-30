"""测试数据上行（终端侧）：把一次运行打包成 bundle，入 outbox 后由后台线程发送。

bundle 以“一次运行”为原子单元：运行、测试项、控制事件、烧录记录、报告与脚本快照一次带齐。
大载荷写 ``data/sync-outbox/<run_id>.json.gz``，outbox 只存相对路径；确认后删除文件。

除运行包之外的测试数据也都从这里上行，与业务写入放在同一个事务里入队（断网不丢）：

- 老化：每一轮一个批次（任务 + 通道 + 这一轮）；任务 / 通道的状态变化（新建、启动、结束、停止、
  清空、换绑 SN、删除任务…）另有完整快照；
- 烧录：烧录台手动任务的烧录记录，以及任务本身（排队 / 执行 / 成功 / 失败 / 取消）；
- MES：每次上传的结果（成功 / 失败、尝试次数、每次留痕）；
- 扫码预检：放行 / 拦截结果，按 id 游标批量补传。

状态类的快照带 ``seq``（发件箱行号，单调递增）：某次发送失败后重试时旧快照可能晚于新快照到达，
服务器按 seq 丢弃比已存的旧的快照。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from ..utils import json_dumps, new_id, sha256_json, utc_now
from . import outbox
from .client import HubClient, HubResponseError, HubUnreachable

logger = logging.getLogger("testsystem")

OUTBOX_DIR = "sync-outbox"
#: 能直接当文件名用的运行包 id：字母、数字、下划线、连字符，最长 100（终端生成的 ``run_<uuid>``、
#: 历史数据里的 ``run_xxx`` 都在范围内）。运行包按 ``<run_id>.json.gz`` 落到 sync-outbox/ 下，
#: 所以不能含点、斜杠、冒号这类会改变路径的字符
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
#: Windows 的保留设备名：拿它当文件名时数据进了设备、或者直接报错，文件根本建不出来
_RESERVED_FILE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{digit}" for digit in range(1, 10)), *(f"LPT{digit}" for digit in range(1, 10))}
)
INGEST_KINDS = ("run", "report.state", "flash.batch", "aging.batch", "scan.batch")
#: 工站不在主数据（station_missing）的自动重试上限：不补建工站它永远推不上去，
#: 超过次数后转「同步失败」让人工处理（补建工站后点重试，或放弃），不再无限刷 last_error
STATION_MISSING_MAX_TRIES = 10
#: 摄像头抓图随运行包上行：单张 / 总量 / 每份报告张数上限（base64 进 JSON，需控制发件箱与请求体体积）
CAMERA_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
MAX_RUN_IMAGES = 24
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES_TOTAL_BYTES = 32 * 1024 * 1024
#: 随运行包上行的报表附件（Excel 补偿数据表等）：按 SN 在 Hub 端下载追溯
ATTACHMENT_EXTENSIONS = frozenset({".xlsx"})
MAX_RUN_ATTACHMENTS = 8
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL_BYTES = 32 * 1024 * 1024
#: 批次 kind → 服务器 /api/v1/ingest/ 下的路径（终端 → Hub 与 厂内 Hub → 云端 共用这一段发送代码）
BATCH_PATHS = {
    "report.state": "report-state",
    "flash.batch": "flash",
    "aging.batch": "aging",
    "scan.batch": "scan",
    "audit.batch": "audit",
}


def _effective_station_conn(connection: sqlite3.Connection) -> str:
    """事务内读取同步使用的工站：hub 配置里的 station_code 优先，其次系统设置的 station_id。"""
    hub_row = connection.execute("SELECT value_json FROM settings WHERE key = 'hub'").fetchone()
    if hub_row is not None:
        try:
            hub = json.loads(hub_row["value_json"] or "{}")
        except json.JSONDecodeError:
            hub = {}
        code = str((hub or {}).get("station_code") or "").strip()
        if code:
            return code
    station_row = connection.execute("SELECT value_json FROM settings WHERE key = 'station_id'").fetchone()
    if station_row is not None:
        try:
            return str(json.loads(station_row["value_json"]) or "STATION-01")
        except json.JSONDecodeError:
            return "STATION-01"
    return "STATION-01"


def _enqueue_stamped(
    connection: sqlite3.Connection,
    kind: str,
    entity_key: str,
    payload: dict[str, Any],
    *,
    depends_on: str | None = None,
) -> None:
    """入队一个状态快照，并把发件箱行号写进载荷的 ``seq``。

    行号单调递增、发件箱又按行号顺序发送，所以 seq 就是“这份快照的新旧”：服务器收到 seq 比库里
    已存的小的快照（某次发送失败后重试，旧快照晚于新快照到达）直接丢弃。
    """
    outbox_id = outbox.enqueue_master(connection, kind, entity_key, payload, depends_on=depends_on)
    payload["seq"] = outbox_id
    connection.execute("UPDATE sync_outbox SET payload_json = ? WHERE id = ?", (json_dumps(payload), outbox_id))


def _loads(text: Any) -> dict[str, Any]:
    """JSON 文本 → 字典；存坏了当空处理，不让一条坏数据卡住上传。"""
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def enqueue_flash(connection: sqlite3.Connection, record: dict[str, Any], local_id: int) -> None:
    """烧录台手动任务（不关联测试运行）的烧录记录入队；运行内的记录随运行包上行。"""
    if record.get("run_id"):
        return
    payload = {
        "station": _effective_station_conn(connection),
        "batch_id": f"flash-{local_id}",
        "records": [
            {
                "local_id": local_id,
                "run_id": None,
                "item_path": record.get("item", ""),
                "sn": record.get("sn", ""),
                "operator": record.get("operator", ""),
                "product_model": record.get("product_model", ""),
                "firmware_name": (record.get("firmware") or {}).get("name", ""),
                "firmware_version": (record.get("firmware") or {}).get("version", ""),
                "firmware_sha256": (record.get("firmware") or {}).get("sha256", ""),
                "backend": record.get("backend", ""),
                "ok": bool(record.get("ok", False)),
                "message": record.get("message", ""),
                "duration_ms": int(record.get("duration_ms", 0)),
                "details_json": json_dumps(record.get("details") or {}),
                "finished_at": record.get("finished_at") or utc_now(),
            }
        ],
    }
    outbox.enqueue_master(connection, "flash.batch", f"flash:{local_id}", payload)


def enqueue_flash_job(connection: sqlite3.Connection, job_id: int) -> None:
    """烧录台任务本身入队：任务行当前的完整状态（提交 / 开始 / 结束 / 取消都调一次）。

    同一个任务还没发出去的快照会合并成最新的一份。排队等了多久 = 开始时间 − 提交时间，
    开始时间记在任务行开始执行时写下的 details.started_at 里。
    """
    row = connection.execute("SELECT * FROM flash_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return
    try:
        details = json.loads(row["details_json"] or "{}")
    except json.JSONDecodeError:
        details = {}
    details = details if isinstance(details, dict) else {}
    payload = {
        "station": _effective_station_conn(connection),
        "batch_id": f"flash-job-{job_id}",
        "job": {
            "id": int(row["id"]),
            "profile": row["profile"],
            "backend": row["backend"],
            "manual": bool(row["manual"]),
            "firmware_name": row["firmware_name"],
            "firmware_version": row["firmware_version"],
            "firmware_sha256": row["firmware_sha256"],
            "sn": row["sn"],
            "target": row["target"],
            "product_model": row["product_model"],
            "operator": row["operator"],
            "status": row["status"],
            "progress": int(row["progress"] or 0),
            "message": row["message"],
            "duration_ms": int(details.get("duration_ms") or 0),
            "started_at": details.get("started_at"),
            "finished_at": row["finished_at"],
            "created_at": row["created_at"],
        },
    }
    _enqueue_stamped(connection, "flash.batch", f"flash-job:{job_id}", payload)


def _aging_job_payload(job: Any) -> dict[str, Any]:
    """老化任务行 → 上行载荷里的任务快照。"""
    return {
        "id": job["id"],
        "name": job["name"],
        "product_model": job["product_model"],
        "script_name": job["script_name"],
        "script_version": job["script_version"],
        "operator": job["operator"],
        "config": _loads(job["config_json"]),
        "created_at": job["created_at"],
    }


def _aging_channel_payload(channel: Any, *, full: bool = False) -> dict[str, Any]:
    """老化通道行 → 上行载荷里的通道快照。

    ``full`` 为真是完整快照（任务 / 通道状态变化时）：带起止时间、监控变量统计与最近数值；
    为假是轻量快照（每一轮结束时）：只带轮次统计——这些每轮都在变，而统计 / 数值体积大，
    由完整快照和归档行负责即可。
    """
    payload = {
        "job_id": channel["job_id"],
        "channel_no": channel["channel_no"],
        "sn": channel["sn"],
        "status": channel["status"],
        "cycle_count": channel["cycle_count"],
        "pass_count": channel["pass_count"],
        "fail_count": channel["fail_count"],
        "first_fail_at": channel["first_fail_at"],
        "first_fail_cycle": channel["first_fail_cycle"],
        "last_cycle_at": channel["last_cycle_at"],
        "last_message": channel["last_message"],
        "elapsed_s": channel["elapsed_s"],
        "script_name": channel["script_name"],
        "script_version": channel["script_version"],
    }
    if full:
        payload.update(
            started_at=channel["started_at"],
            finished_at=channel["finished_at"],
            stats=_loads(channel["stats_json"]),
            values=_loads(channel["last_values_json"]),
        )
    return payload


def enqueue_aging(connection: sqlite3.Connection, job_id: str, channel_no: int, cycle_id: int) -> None:
    """老化一轮结束时把“任务 + 当前通道（轻量快照）+ 这一轮”入队；Hub 按 (工站, local_id) 幂等 upsert。"""
    job = connection.execute("SELECT * FROM aging_jobs WHERE id = ?", (job_id,)).fetchone()
    channel = connection.execute(
        "SELECT * FROM aging_channels WHERE job_id = ? AND channel_no = ?", (job_id, channel_no)
    ).fetchone()
    cycle = connection.execute("SELECT * FROM aging_cycles WHERE id = ?", (cycle_id,)).fetchone()
    if job is None or channel is None or cycle is None:
        return
    payload = {
        "station": _effective_station_conn(connection),
        "batch_id": f"aging-{cycle_id}",
        "job": _aging_job_payload(job),
        "channels": [_aging_channel_payload(channel)],
        "cycles": [
            {
                "id": cycle["id"],
                "job_id": cycle["job_id"],
                "channel_no": cycle["channel_no"],
                "cycle_no": cycle["cycle_no"],
                "sn": cycle["sn"],
                "status": cycle["status"],
                "started_at": cycle["started_at"],
                "duration_ms": cycle["duration_ms"],
                "message": cycle["message"],
                "values": _loads(cycle["values_json"]),
                "steps": json.loads(cycle["steps_json"]) if cycle["steps_json"] else None,
                # 这一轮实际跑的流程：通道另选了流程时与任务流程不同
                "script_name": channel["script_name"],
                "script_version": channel["script_version"],
            }
        ],
    }
    _enqueue_stamped(connection, "aging.batch", f"aging:{cycle_id}", payload)


def enqueue_aging_state(connection: sqlite3.Connection, job_id: str, *, deleted: bool = False) -> None:
    """老化任务的状态变了：把任务 + 全部通道的完整快照入队（没有轮次）。

    调用时机：新建 / 改名改参数 / 加减通道 / 通道另选流程 / 绑定 SN / 清空 / 启动 / 结束 / 停止 /
    服务重启后的中断，以及删除任务（``deleted``，在删数据之前调用）。每次状态变化各排一行、
    不合并：发件箱按行号顺序发送，快照的 seq 取的就是行号——合并的话“这一轮的轻量快照”
    会排在“后来的状态”之后到达，把新的通道状态盖回旧的。
    """
    job = connection.execute("SELECT * FROM aging_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return
    channels = connection.execute(
        "SELECT * FROM aging_channels WHERE job_id = ? ORDER BY channel_no", (job_id,)
    ).fetchall()
    payload = {
        "station": _effective_station_conn(connection),
        "batch_id": f"aging-state-{job_id}",
        "job": _aging_job_payload(job),
        "channels": [_aging_channel_payload(channel, full=True) for channel in channels],
        # 完整快照：服务器据此删掉终端已经删掉的通道
        "complete": not deleted,
        "deleted": deleted,
    }
    _enqueue_stamped(connection, "aging.batch", f"aging-state:{job_id}:{new_id('st')}", payload)


def enqueue_mes_state(connection: sqlite3.Connection, report_id: str) -> None:
    """一次 MES 上传有了结果：最新状态、尝试次数和每次上传的留痕入队（与结果落库同事务）。

    作为报告状态事件（``action=mes``）上行，并且依赖对应的运行包：一定排在报告之后到达。
    """
    row = connection.execute("SELECT report_no, run_id, mes_status, mes_attempts, uploaded_at, mes_response FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        return
    logs = [
        {
            "attempt": int(log["attempt"]),
            "success": bool(log["success"]),
            "response": (log["response"] or "")[:2000],
            "created_at": log["created_at"],
        }
        for log in connection.execute(
            "SELECT attempt, success, response, created_at FROM mes_upload_logs WHERE report_id = ? ORDER BY id",
            (report_id,),
        ).fetchall()
    ]
    enqueue_report_state(
        connection,
        row["report_no"],
        "mes",
        row["run_id"] or "",
        extra={
            "mes": {
                "status": row["mes_status"],
                "attempts": int(row["mes_attempts"] or 0),
                "uploaded_at": row["uploaded_at"],
                "response": (row["mes_response"] or "")[:2000],
            },
            "logs": logs,
        },
    )


def flush_audit(db: Any, client: HubClient, station: str, limit: int = 500) -> int:
    """审计日志按 id 游标批量补传（只增数据，不需要事务性 outbox）；返回本次发送条数。"""
    from . import master as master_state

    cursor = int(master_state.get_state(db, "audit_cursor", 0))
    rows = db.all(
        "SELECT * FROM audit_logs WHERE id > ? ORDER BY id LIMIT ?", (cursor, max(1, min(2000, limit)))
    )
    if not rows:
        return 0
    payload = {
        "station": station,
        "batch_id": f"audit-{rows[0]['id']}-{rows[-1]['id']}",
        "records": [
            {
                "local_id": row["id"],
                "created_at": row["created_at"],
                "username": row["username"],
                "role": row["role"],
                "action": row["action"],
                "target": row["target"],
                "detail": json.loads(row["detail_json"] or "{}"),
                "ip": row["ip"],
                "status_code": row["status_code"],
                "success": bool(row["success"]),
            }
            for row in rows
        ],
    }
    client.send_batch("audit", payload)
    master_state.set_state(db, "audit_cursor", int(rows[-1]["id"]))
    return len(rows)


def flush_scan(db: Any, client: HubClient, station: str, limit: int = 500) -> int:
    """扫码预检记录按 id 游标批量补传（只增数据，与审计日志一样不走事务性 outbox）；返回本次发送条数。"""
    from . import master as master_state

    cursor = int(master_state.get_state(db, "scan_cursor", 0))
    rows = db.all(
        "SELECT * FROM scan_events WHERE id > ? ORDER BY id LIMIT ?", (cursor, max(1, min(2000, limit)))
    )
    if not rows:
        return 0
    payload = {
        "station": station,
        "batch_id": f"scan-{rows[0]['id']}-{rows[-1]['id']}",
        "events": [
            {key: row[key] for key in (
                "id", "sn", "product_model", "flow_uid", "script_name", "username", "can_start", "reason", "created_at",
            )}
            for row in rows
        ],
    }
    client.send_batch("scan", payload)
    master_state.set_state(db, "scan_cursor", int(rows[-1]["id"]))
    return len(rows)


def wake_sync() -> None:
    """有新数据排进了发件箱（且事务已提交）：叫醒上传线程立刻发送，实时看板不用等它下一轮巡检。

    没有在跑的同步线程（未启用同步、测试里）时什么也不做，数据照常留到下一轮发送。
    """
    from . import manager as hub_manager  # 局部导入：manager 模块导入着本模块

    hub_manager.wake_ingest_active()


def enqueue_run(
    connection: sqlite3.Connection,
    data_dir: str | Path,
    run_id: str,
    *,
    report_no: str = "",
    report_status: str = "",
    summary: dict[str, Any] | None = None,
    report_json: dict[str, Any] | None = None,
    mes_status: str = "",
    mes_attempts: int = 0,
    uploaded_at: str | None = None,
) -> bool:
    """把一次运行打包入队（调用方在运行收尾的同一事务里调用）。

    ``report_no`` 为空表示单步调试：不产生报告，只上传运行、测试项与控制事件（供统计调试次数与耗时）。

    独立文件写入失败时，仍在本次事务中记录重建任务。发送线程直接读取已提交的运行和报告，
    后续 MES 或删除状态仍须等运行送达。
    """
    bundle = build_run_bundle(
        connection,
        run_id,
        report_no=report_no,
        report_status=report_status,
        summary=summary,
        report_json=report_json,
        mes_status=mes_status,
        mes_attempts=mes_attempts,
        uploaded_at=uploaded_at,
    )
    try:
        relative = write_bundle(data_dir, run_id, bundle)
    except OSError:
        outbox.enqueue_bundle(connection, "run", run_id, "", op="rebuild")
        return True
    outbox.enqueue_bundle(connection, "run", run_id, relative)
    return True


def _camera_image_path(value: Any) -> Path | None:
    """从动作返回值（字典或 JSON）以及流程已有的抓图保存提示文本里认出 camera_snapshot 的路径。"""
    candidate = value
    if isinstance(candidate, str):
        text = candidate.strip()
        prefix = "摄像头图像已自动保存："
        if text.startswith(prefix):
            raw_file = text[len(prefix):].split("（", 1)[0].strip()
            path = Path(raw_file)
            return path if path.suffix.lower() in CAMERA_IMAGE_EXTENSIONS else None
        if not text.startswith("{") or '"path"' not in text:
            return None
        try:
            candidate = json.loads(text)
        except ValueError:
            return None
    if not isinstance(candidate, dict) or not candidate.get("filename"):
        return None
    raw_path = candidate.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path.strip())
    return path if path.suffix.lower() in CAMERA_IMAGE_EXTENSIONS else None


def collect_run_images(
    report_json: dict[str, Any] | None,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """收集本次运行测试项产出（actual 或打印变量）里的摄像头图片，读成 base64 附进运行包。

    文件在收尾打包时读一次写进发件箱 bundle：断网排队期间即使本机图片被清理，重发也不再依赖原路径。
    缺文件、读失败或超出数量/体积上限时跳过该张并记日志，不影响报告正文上传。
    """
    sources: list[tuple[str, Any]] = []
    report_items = report_json.get("items") if isinstance(report_json, dict) else None
    if isinstance(report_items, list):
        for entry in report_items:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("item_id") or "")
            sources.append((item_id, entry.get("actual")))
            prints = entry.get("prints")
            if isinstance(prints, list):
                for printed in prints:
                    if isinstance(printed, dict):
                        sources.append((item_id, printed.get("snapshot")))
                        sources.append((item_id, printed.get("value")))
    for row in items:
        item_id = str(row.get("item_id") or "")
        sources.append((item_id, row.get("actual")))
        raw_prints = row.get("prints_json")
        if isinstance(raw_prints, str) and raw_prints:
            try:
                parsed_prints = json.loads(raw_prints)
            except ValueError:
                parsed_prints = []
            if isinstance(parsed_prints, list):
                for printed in parsed_prints:
                    if isinstance(printed, dict):
                        sources.append((item_id, printed.get("snapshot")))

    images: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    total_bytes = 0
    for item_id, value in sources:
        path = _camera_image_path(value)
        if path is None:
            continue
        try:
            resolved = path.resolve()
            key = (item_id[:128], os.path.normcase(str(resolved)))
            if key in seen:
                continue
            seen.add(key)
            if len(images) >= MAX_RUN_IMAGES:
                logger.warning("运行抓图超过 %d 张，其余不再随包上传", MAX_RUN_IMAGES)
                return images
            size = resolved.stat().st_size
            if size <= 0 or size > MAX_IMAGE_BYTES:
                logger.warning("跳过过大或空抓图（%s，%d 字节）", resolved, size)
                continue
            if total_bytes + size > MAX_IMAGES_TOTAL_BYTES:
                logger.warning("运行抓图总量超过 %d 字节，其余不再随包上传", MAX_IMAGES_TOTAL_BYTES)
                return images
            raw = resolved.read_bytes()
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                continue
            total_bytes += len(raw)
            images.append({
                "item_id": item_id[:128],
                "name": resolved.name[:120],
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "data": base64.b64encode(raw).decode("ascii"),
            })
        except OSError as exc:
            logger.warning("读取抓图失败，未随运行包上传（%s）：%s", path, exc)
    return images


#: Unix 路径分支要求 `/` 后紧跟非空白字符，避免把正文里的 `0.0133 / 0.0131` 比值斜杠当成路径起点，
#: 否则会把斜杠到 .xlsx 之间的中文说明整段吞进“路径”里，真正的盘符路径反而匹配不出来
_ATTACH_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|(?<![\w.])/(?!\s))[^\r\n\"'，；<>【】\[\]]+?\.xlsx",
    re.IGNORECASE,
)
_WIN_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _attachment_paths_from_value(value: Any) -> list[Path]:
    candidates: list[str] = []
    if isinstance(value, dict):
        raw = value.get("path")
        if isinstance(raw, str) and raw.lower().strip().endswith(".xlsx"):
            candidates.append(raw.strip())
    elif isinstance(value, str):
        text = value.strip()
        if (
            text.lower().endswith(".xlsx")
            and len(text) < 260
            and "\n" not in text
            and (_WIN_ABS_PATH_RE.match(text) or text.startswith("/"))
        ):
            candidates.append(text)
        candidates.extend(m.group(0) for m in _ATTACH_PATH_RE.finditer(text))
    paths: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        cleaned = raw.strip().strip("\"'")
        p = Path(cleaned)
        if p.suffix.lower() in ATTACHMENT_EXTENSIONS and len(str(p)) < 260 and cleaned not in seen:
            seen.add(cleaned)
            paths.append(p)
    return paths


def collect_run_attachments(
    report_json: dict[str, Any] | None,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """收集测试项打印/实测里引用的 Excel 附件（如 write_excel 生成的 xlsx），读成 base64 附进运行包。

    同一份多轴共用的 Excel 按绝对路径去重只上传一份；断网重发直接读 bundle，不依赖原路径仍存在。
    """
    raw_values: list[tuple[str, Any]] = []
    report_items = report_json.get("items") if isinstance(report_json, dict) else None
    if isinstance(report_items, list):
        for entry in report_items:
            if not isinstance(entry, dict):
                continue
            iid = str(entry.get("item_id") or "")
            raw_values.append((iid, entry.get("actual")))
            for pr in entry.get("prints") or []:
                if isinstance(pr, dict):
                    raw_values.append((iid, pr.get("value")))
    for row in items:
        iid = str(row.get("item_id") or "")
        raw_values.append((iid, row.get("actual")))
        try:
            parsed = json.loads(row.get("prints_json") or "[]")
        except (TypeError, ValueError):
            parsed = []
        for pr in parsed if isinstance(parsed, list) else []:
            if isinstance(pr, dict):
                raw_values.append((iid, pr.get("value")))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    total_bytes = 0
    for iid, value in raw_values:
        for path in _attachment_paths_from_value(value):
            try:
                resolved = path.resolve()
                key = os.path.normcase(str(resolved))
                if key in seen:
                    continue
                seen.add(key)
                if len(out) >= MAX_RUN_ATTACHMENTS:
                    return out
                size = resolved.stat().st_size
                if size <= 0 or size > MAX_ATTACHMENT_BYTES or total_bytes + size > MAX_ATTACHMENTS_TOTAL_BYTES:
                    continue
                raw = resolved.read_bytes()
                if not raw or len(raw) > MAX_ATTACHMENT_BYTES:
                    continue
                total_bytes += len(raw)
                out.append({
                    "item_id": iid[:128],
                    "name": resolved.name[:120],
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "data": base64.b64encode(raw).decode("ascii"),
                })
            except OSError:
                continue
    return out


def build_run_bundle(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    report_no: str = "",
    report_status: str = "",
    summary: dict[str, Any] | None = None,
    report_json: dict[str, Any] | None = None,
    mes_status: str = "",
    mes_attempts: int = 0,
    uploaded_at: str | None = None,
) -> dict[str, Any]:
    """从本地库组装运行包：运行、测试项、控制事件、烧录记录、报告、脚本快照。

    单步调试没有报告（``report_no`` 为空）：``report`` 为 None，服务器按 ``run.debug`` 放行。
    """
    run = connection.execute("SELECT * FROM test_runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise ValueError(f"运行不存在：{run_id}")
    items = connection.execute(
        "SELECT item_id, node_id, path, iteration, item_name, sequence, status, expected, actual, message, "
        "attempts, details_json, prints_json, started_at, finished_at, duration_ms, skipped "
        "FROM test_items WHERE run_id = ? ORDER BY sequence, id",
        (run_id,),
    ).fetchall()
    controls = connection.execute(
        "SELECT node_id, node_name, node_type, path, status, details_json, started_at, finished_at "
        "FROM control_events WHERE run_id = ? ORDER BY id",
        (run_id,),
    ).fetchall()
    flashes = connection.execute(
        "SELECT id, run_id, item_path, sn, station, operator, product_model, firmware_name, firmware_version, "
        "firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at "
        "FROM flash_records WHERE run_id = ? ORDER BY id",
        (run_id,),
    ).fetchall()
    script = connection.execute("SELECT uid FROM scripts WHERE id = ?", (run["script_id"],)).fetchone()
    snapshot = json.loads(run["script_snapshot_json"] or "{}")
    snapshot_hash = sha256_json(snapshot)
    item_dicts = [dict(row) for row in items]
    return {
        "device": {},
        "run": {
            "id": run["id"],
            "station": run["station"],
            "sn": run["sn"],
            "product_model": run["product_model"],
            "script_id": run["script_id"],
            "script_name": snapshot.get("name") or "",
            "script_version": int(run["script_version"] or 0),
            "flow_uid": script["uid"] if script is not None else "",
            "flow_version": int(run["script_version"] or 0),
            "flow_hash": snapshot_hash,
            "flow_snapshot_hash": snapshot_hash,
            "script_snapshot": snapshot,
            "operator": run["operator"],
            "status": run["status"],
            "error": run["error"],
            "debug": int(run["debug"] or 0),
            "started_at": run["started_at"],
            "finished_at": run["finished_at"],
            "duration_ms": _duration_ms(run["started_at"], run["finished_at"]),
            "clock_skew_ms": 0,
        },
        "items": item_dicts,
        "images": collect_run_images(report_json, item_dicts) if report_no else [],
        "attachments": collect_run_attachments(report_json, item_dicts) if report_no else [],
        "controls": [dict(row) for row in controls],
        "flash_records": [dict(row) for row in flashes],
        "report": {
            "report_no": report_no,
            "status": report_status,
            "summary": summary or {},
            "report_json": report_json,
            "started_at": run["started_at"],
            "finished_at": run["finished_at"] or utc_now(),
            "duration_ms": _duration_ms(run["started_at"], run["finished_at"]),
            "mes_status": mes_status,
            # 补传历史时带上已有的 MES 结果，服务器不用再等 MES 事件
            "mes_attempts": int(mes_attempts or 0),
            "uploaded_at": uploaded_at,
        } if report_no else None,
    }


def valid_run_id(run_id: Any) -> bool:
    """运行包 id 能不能安全地用作发件箱里的文件名（见 ``RUN_ID_PATTERN``）。

    Hub 上 ``run.id`` 来自设备提交的数据，会原样拼成 ``sync-outbox/<run_id>.json.gz``：带 ``..`` 或分隔符的话，
    一次上行就能覆盖、删除数据目录里的别的文件（报告制品等）。
    """
    text = str(run_id or "")
    return RUN_ID_PATTERN.fullmatch(text) is not None and text.upper() not in _RESERVED_FILE_NAMES


def _bundle_file(data_dir: str | Path, relative: str) -> Path:
    """发件箱里的 bundle 文件：相对路径必须正好落在 ``sync-outbox/`` 这一层，不能借 ``..`` 指到别处。"""
    base = Path(data_dir).resolve()
    path = (base / relative).resolve()
    if path.parent != (base / OUTBOX_DIR).resolve():
        raise ValueError("bundle 路径越界")
    return path


def write_bundle(data_dir: str | Path, run_id: str, bundle: dict[str, Any]) -> str:
    """把 bundle 写成 gzip 文件，返回相对数据目录的路径（outbox.payload_path）。

    ``run_id`` 不能当文件名用时抛 ValueError、什么都不写：目标文件和临时文件都是按它拼出来的。
    """
    if not valid_run_id(run_id):
        raise ValueError(f"运行包 id 不能用作文件名：{run_id!r}")
    root = Path(data_dir) / OUTBOX_DIR
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{run_id}.json.gz"
    temporary = root / f".{run_id}.tmp"
    temporary.write_bytes(gzip.compress(json_dumps(bundle).encode("utf-8"), mtime=0))
    os.replace(temporary, target)
    return f"{OUTBOX_DIR}/{run_id}.json.gz"


def read_bundle(data_dir: str | Path, relative: str) -> dict[str, Any]:
    """读取并解压 outbox 里的 bundle。"""
    return json.loads(gzip.decompress(_bundle_file(data_dir, relative).read_bytes()).decode("utf-8"))


def drop_bundle(data_dir: str | Path, relative: str) -> None:
    """确认/丢弃后删除 bundle 文件（不存在不报错；不在 sync-outbox/ 里的路径一律不删）。"""
    try:
        _bundle_file(data_dir, relative).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def enqueue_report_state(
    connection: sqlite3.Connection,
    report_no: str,
    action: str,
    run_id: str = "",
    *,
    extra: dict[str, Any] | None = None,
    username: str = "",
) -> None:
    """报告状态事件（回收站/恢复/彻底删除/MES 上传结果 ``mes``），与报告行更新同事务。

    带 run_id 时依赖对应的运行包：运行包还没送达前，状态事件不会先发出去，
    避免“报告还没上传就被删除/恢复”导致 Hub 状态不一致。``extra`` 是事件附带的字段
    （MES 状态与上传留痕）：带 extra 的事件按 ``seq`` 排序，服务器据此丢弃晚到的旧状态。
    ``username`` 是做这个操作的人：随事件报给服务器，服务器把它记在报告的 ``deleted_by`` 上。
    """
    payload = {"report_no": report_no, "action": action, "at": utc_now()}
    if username:
        payload["username"] = str(username)[:64]
    payload.update(extra or {})
    if extra is not None:
        _enqueue_stamped(
            connection, "report.state", f"{report_no}:{action}", payload, depends_on=run_id or None
        )
        return
    outbox.enqueue_master(connection, "report.state", f"{report_no}:{action}", payload, depends_on=run_id or None)


def cancel_run(connection: sqlite3.Connection, data_dir: str | Path, run_id: str) -> None:
    """彻底删除报告时取消还没发出的运行包，避免 Hub 上“删了又出现”。"""
    relative = None
    row = connection.execute(
        "SELECT payload_path FROM sync_outbox WHERE kind = 'run' AND entity_key = ? AND acked_at IS NULL",
        (run_id,),
    ).fetchone()
    if row is not None:
        relative = row["payload_path"]
    connection.execute(
        "DELETE FROM sync_outbox WHERE kind = 'run' AND entity_key = ? AND acked_at IS NULL", (run_id,)
    )
    if relative:
        drop_bundle(data_dir, str(relative))


def _rebuild_terminal_run(db: Any, run_id: str) -> dict[str, Any]:
    """仅终端发件箱的 rebuild 行使用此路径。云端转发使用自己的制品存储。"""
    with db.session() as connection:
        connection.execute("BEGIN")
        row = connection.execute("SELECT * FROM reports WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            if not connection.execute("SELECT 1 FROM test_runs WHERE id = ? AND debug = 1", (run_id,)).fetchone():
                raise ValueError(f"找不到运行 {run_id} 的报告")
            return build_run_bundle(connection, run_id)
        return build_run_bundle(
            connection, run_id, report_no=row["report_no"], report_status=row["status"],
            summary=json.loads(row["summary_json"]), report_json=json.loads(row["report_json"]),
            mes_status=row["mes_status"], mes_attempts=int(row["mes_attempts"]), uploaded_at=row["uploaded_at"],
        )


def push_outbox_row(db: Any, client: HubClient, row: Any, data_dir: str | Path) -> str:
    """发送一条测试数据 outbox；返回 ok/error/retry。

    终端 → Hub 与 厂内 Hub → 云端 共用这一段：kind 相同（``audit.batch`` / ``scan.batch`` 只有 Hub 转发时走发件箱）。
    """
    kind = str(row["kind"])
    try:
        if kind == "run":
            relative = str(row["payload_path"] or "")
            if not relative and row["op"] == "rebuild":
                bundle = _rebuild_terminal_run(db, str(row["entity_key"]))
            else:
                bundle = read_bundle(data_dir, relative)
            client.send_run(bundle)
        elif kind in BATCH_PATHS:
            payload = json.loads(row["payload_json"] or "{}")
            client.send_batch(BATCH_PATHS[kind], payload)
        else:
            return "error"
    except HubResponseError as exc:
        # Hub 还没有这个工站的主数据：属于暂时性依赖，先退避重试而不是把数据丢掉；
        # 但工站不补建就永远不会成功，超过上限后转「同步失败」让人工处理
        if exc.status == 409 and isinstance(exc.payload, dict) and exc.payload.get("code") == "station_missing":
            tries = int(row["attempts"] or 0) + 1
            if tries >= STATION_MISSING_MAX_TRIES:
                message = f"{exc}；自动重试 {tries} 次未成功，已停止。在主服务端补建该工站后可点重试，或放弃这条数据"
                _finish_error(db, row, message, payload_json=_stopped_payload(row, kind))
                return "error"
            _retry_later(db, row, str(exc), kind="rejected")
            return "retry"
        if exc.status in (401, 403):
            # 凭据问题（token 被重置、设备被停用）：改好配置就能恢复，数据必须留在队列里等，
            # 不能当成“坏数据”丢掉——否则重置一次 token 就会把断网期间攒下的报告全部清空
            _retry_later(db, row, str(exc), kind="rejected")
            return "retry"
        if exc.status in (400, 409, 422):
            _finish_error(db, row, str(exc))
            if kind == "run" and row["payload_path"]:
                drop_bundle(data_dir, str(row["payload_path"]))
            return "error"
        _retry_later(db, row, str(exc), kind="rejected")
        return "retry"
    except HubUnreachable as exc:
        _retry_later(db, row, str(exc), kind="unreachable")
        return "retry"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _finish_error(db, row, f"运行包读取失败：{exc}")
        return "error"
    outbox.ack(db, int(row["id"]))
    if kind == "run" and relative:
        # 确认落库后才能清理运行包。若提交中断，保留文件供下次幂等补传。
        drop_bundle(data_dir, relative)
    return "ok"


def _finish_error(db: Any, row: Any, message: str, *, payload_json: str = "{}") -> None:
    """永久失败的登记与原队列确认要么一起提交，要么保留原任务。"""
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO sync_errors(entity, entity_key, revision, message, payload_json, created_at) "
            "VALUES (?, ?, 0, ?, ?, ?)",
            (row["kind"], row["entity_key"], str(message)[:1000], payload_json, utc_now()),
        )
        outbox.ack(connection, int(row["id"]))


def _stopped_payload(row: Any, kind: str) -> str:
    """停止重试时留给「同步失败」的载荷：运行包记文件路径（文件保留，重试还要用），批次记原载荷。"""
    if kind == "run":
        relative = str(row["payload_path"] or "")
        if not relative and row["op"] == "rebuild":
            return json_dumps({"op": "rebuild"})
        return json_dumps({"payload_path": relative}) if relative else "{}"
    return str(row["payload_json"] or "{}")


def reenqueue(connection: sqlite3.Connection, entity: str, key: str, payload: dict[str, Any]) -> bool:
    """把「同步失败」里的一条测试数据重新排回 outbox（人工点重试，同事务调用）。没有可重发内容的返回 False。"""
    if entity == "run":
        relative = str(payload.get("payload_path") or "")
        if not relative and payload.get("op") == "rebuild":
            outbox.enqueue_bundle(connection, "run", key, "", op="rebuild")
            return True
        if not relative:
            return False
        outbox.enqueue_bundle(connection, "run", key, relative)
        return True
    if entity in BATCH_PATHS and payload:
        outbox.enqueue_master(connection, entity, key, payload)
        return True
    return False


def _retry_later(db: Any, row: Any, error: str, *, kind: str = "error") -> None:
    """指数退避，最长 5 分钟；同时把原因写到同步状态，页面上能直接看到为什么在等。"""
    from datetime import UTC, datetime, timedelta

    from . import master as master_state

    attempts = int(row["attempts"] or 0) + 1
    delay = min(300, 5 * (2 ** min(attempts, 6)))
    next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    outbox.release_with_error(db, int(row["id"]), error, next_at)
    try:
        master_state.set_state(db, "last_error", str(error)[:500])
        master_state.set_state(db, "last_error_kind", kind)
        master_state.set_state(db, "last_error_at", utc_now())
    except Exception:  # noqa: BLE001 - 记录状态失败不影响退避本身
        pass


def _duration_ms(started_at: str | None, finished_at: str | None) -> int:
    """两个 UTC ISO 时间之间的毫秒差；解析失败返回 0。"""
    if not started_at or not finished_at:
        return 0
    try:
        from datetime import datetime

        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        return max(0, int((end - start).total_seconds() * 1000))
    except ValueError:
        return 0
