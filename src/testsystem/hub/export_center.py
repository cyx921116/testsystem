# -*- coding: utf-8 -*-
"""数据导出中心（P6，主服务端）：报告包 / 报告 PDF / 测试项明细 / 校准数据表 / 图像 / 烧录老化汇总。

- 任务模型：POST 建任务（queued）→ 后台单线程顺序执行（running → done/failed），文件落在
  ``<数据目录>/exports/<task_id>/``，任务清单存 ``tasks.json``；文件保留 EXPORT_RETENTION_DAYS 天，
  启动与每次建任务时顺手清理过期目录。
- 报告内容来自 artifacts（报告 JSON gz + ``_images/`` + ``_attachments/``，与 ingest 写入侧同一布局）；
  测试项明细 / 校准表从 test_items（expected/actual/判定/耗时）重建；PDF 用终端同款渲染器
  ``report_export.render_report_pdf``（reportlab + 中文字体，随包分发）。
- 同步判定：debug 运行默认排除（test_runs.debug=1），PARTIAL 报告本就不上行。
"""
from __future__ import annotations

import csv
import json
import shutil
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..utils import _utc_text, utc_now

#: 导出文件保留天数（拍板：7 天自动清理）
EXPORT_RETENTION_DAYS = 7
#: 测试项明细单次导出行数上限（防止把整库一次性拉爆；需要更多请分时间段多次导出）
EXPORT_ITEM_ROW_LIMIT = 200_000

EXPORT_TYPES: dict[str, str] = {
    "report-zip": "测试报告包（zip：报告 JSON + 图像 + 附件）",
    "report-pdf": "正式报告 PDF（逐份打包 zip）",
    "items": "测试项明细表",
    "calibration": "校准数据表（校准/丝杆/标定类流程的测量值）",
    "images": "图像资料（zip，按日期/工站归档）",
    "flash": "烧录记录汇总表",
    "aging": "老化记录汇总表",
}

CALIBRATION_FLOW_MARKERS = ("校准", "丝杆", "标定")


class ExportTaskPayload(BaseModel):
    """创建导出任务：类型 + 筛选条件（时间区间/SN/产品/工站/判定/含调试/格式）。"""

    type: str = Field(min_length=1, max_length=32)
    filters: dict[str, Any] = Field(default_factory=dict)


def _clean_filters(filters: dict[str, Any] | None) -> dict[str, Any]:
    allowed = {"date_from", "date_to", "sn", "product_model", "station_code", "status", "include_debug", "format", "limit"}
    clean = {key: filters[key] for key in allowed if key in (filters or {})}
    return clean


def _now() -> datetime:
    return datetime.now(UTC)


def _local_day_bounds(date_from: str, date_to: str) -> tuple[str, str]:
    """本地日 → UTC 文本区间（与 console.report_filters 同一口径：按本地日切）。"""
    start = f"{date_from}T00:00:00" if date_from else ""
    end = f"{date_to}T23:59:59.999999" if date_to else ""
    return start, end


class ExportManager:
    """后台导出任务管理器：单线程顺序执行，任务清单持久化在导出目录里。"""

    def __init__(self, db: Any, storage: Any, exports_dir: Path):
        self.db = db
        self.storage = storage
        self.exports_dir = Path(exports_dir)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._load_tasks()
        self._cleanup_expired()
        self._thread = threading.Thread(target=self._loop, name="hub-export", daemon=True)
        self._wake = threading.Event()
        self._thread.start()

    # ---------- 任务清单持久化 ----------

    @property
    def _tasks_path(self) -> Path:
        return self.exports_dir / "tasks.json"

    def _load_tasks(self) -> None:
        path = self._tasks_path
        if not path.is_file():
            return
        try:
            for task in json.loads(path.read_text(encoding="utf-8")):
                self._tasks[task["id"]] = task
        except (ValueError, OSError):
            return

    def _save_tasks(self) -> None:
        try:
            ordered = sorted(self._tasks.values(), key=lambda item: item["created_at"], reverse=True)[:200]
            self._tasks_path.write_text(json.dumps(ordered, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _cleanup_expired(self) -> None:
        cutoff = _now() - timedelta(days=EXPORT_RETENTION_DAYS)
        for task in list(self._tasks.values()):
            if task.get("status") != "done":
                continue
            finished = task.get("finished_at")
            if finished and _parse_utc(finished) < cutoff:
                shutil.rmtree(self.exports_dir / task["id"], ignore_errors=True)
                task["status"] = "expired"
                task["result"] = f"导出文件已过保留期（{EXPORT_RETENTION_DAYS} 天），自动清理"
        self._tasks = {key: value for key, value in self._tasks.items() if value.get("status") != "expired"}
        self._save_tasks()

    # ---------- 对外接口 ----------

    def create_task(self, export_type: str, filters: dict[str, Any], requested_by: str = "") -> dict[str, Any]:
        if export_type not in EXPORT_TYPES:
            raise ValueError(f"不支持的导出类型：{export_type}")
        task_id = uuid.uuid4().hex[:12]
        task = {
            "id": task_id,
            "type": export_type,
            "type_label": EXPORT_TYPES[export_type],
            "filters": filters,
            "format": str(filters.get("format") or ("zip" if export_type in ("report-zip", "images", "report-pdf") else "xlsx")),
            "requested_by": requested_by,
            "created_at": _utc_text(_now()),
            "started_at": "",
            "finished_at": "",
            "status": "queued",
            "progress": 0,
            "result": "",
            "filename": "",
            "bytes": 0,
        }
        with self._lock:
            self._tasks[task_id] = task
            self._save_tasks()
        self._cleanup_expired()
        self._wake.set()
        return dict(task)

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            tasks = [dict(item) for item in self._tasks.values()]
        return sorted(tasks, key=lambda item: item["created_at"], reverse=True)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return dict(task) if task else None

    def task_file(self, task_id: str) -> Path | None:
        task = self.get_task(task_id)
        if not task or task.get("status") != "done":
            return None
        path = self.exports_dir / task_id / task.get("filename") if task.get("filename") else None
        if path and Path(path).is_file():
            return Path(path)
        return None

    # ---------- 后台执行 ----------

    def _loop(self) -> None:
        while True:
            self._wake.wait(timeout=3600)
            self._wake.clear()
            pending = [task for task in self._tasks.values() if task.get("status") == "queued"]
            pending.sort(key=lambda item: item["created_at"])
            for task in pending:
                self._run_task(task)

    def _run_task(self, task: dict[str, Any]) -> None:
        with self._lock:
            task["status"] = "running"
            task["started_at"] = _utc_text(_now())
            self._save_tasks()
        out_dir = self.exports_dir / task["id"]
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            filename = self._build(task, out_dir)
            with self._lock:
                task["status"] = "done"
                task["progress"] = 100
                task["filename"] = filename
                task["bytes"] = (out_dir / filename).stat().st_size if filename else 0
                task["finished_at"] = _utc_text(_now())
                task["result"] = "导出完成，可下载"
                self._save_tasks()
        except Exception as error:  # noqa: BLE001 - 任务失败要落到清单上，不能拖垮后台线程
            with self._lock:
                task["status"] = "failed"
                task["result"] = f"导出失败：{error}"
                task["finished_at"] = _utc_text(_now())
                self._save_tasks()

    def _progress(self, task: dict[str, Any], percent: int, message: str = "") -> None:
        with self._lock:
            task["progress"] = max(0, min(99, int(percent)))
            if message:
                task["result"] = message
            self._save_tasks()

    # ---------- 各类型构建 ----------

    def _selected_reports(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        clauses = ["deleted_at IS NULL"]
        params: list[Any] = []
        date_from = str(filters.get("date_from") or "")
        date_to = str(filters.get("date_to") or "")
        if date_from:
            clauses.append("finished_at >= ?")
            params.append(f"{date_from}T00:00:00")
        if date_to:
            clauses.append("finished_at <= ?")
            params.append(f"{date_to}T23:59:59")
        if filters.get("sn"):
            clauses.append("sn LIKE ?")
            params.append(f"{filters['sn']}%")
        if filters.get("product_model"):
            clauses.append("product_model = ?")
            params.append(filters["product_model"])
        if filters.get("station_code"):
            clauses.append("station_code = ?")
            params.append(filters["station_code"])
        if filters.get("status") in ("PASS", "FAIL"):
            clauses.append("status = ?")
            params.append(filters["status"])
        order = "ORDER BY finished_at DESC"
        limit = int(filters.get("limit") or 5000)
        sql = f"SELECT * FROM reports WHERE {' AND '.join(clauses)} {order} LIMIT {max(1, min(limit, 20000))}"
        return [dict(row) for row in self.db.all(sql, params)]

    def _build(self, task: dict[str, Any], out_dir: Path) -> str:
        export_type = task["type"]
        filters = task.get("filters") or {}
        fmt = task.get("format") or "xlsx"
        if export_type == "report-zip":
            return self._build_report_zip(task, filters, out_dir)
        if export_type == "report-pdf":
            return self._build_report_pdfs(task, filters, out_dir)
        if export_type == "images":
            return self._build_images_zip(task, filters, out_dir)
        rows = self._selected_reports(filters)
        include_debug = bool(filters.get("include_debug"))
        if export_type == "items":
            return self._build_items_table(task, filters, rows, include_debug, out_dir, fmt)
        if export_type == "calibration":
            return self._build_calibration(task, filters, rows, include_debug, out_dir)
        if export_type == "flash":
            return self._build_flash(task, filters, out_dir, fmt)
        if export_type == "aging":
            return self._build_aging(task, filters, out_dir, fmt)
        raise ValueError(f"不支持的导出类型：{export_type}")

    # -- 报告包 / 图像 / PDF：共同前Step = 选报告 + 打开制品 --

    def _report_payloads(self, task: dict[str, Any], filters: dict[str, Any]) -> Iterator[tuple[dict[str, Any], dict[str, Any], str]]:
        rows = self._selected_reports(filters)
        total = max(1, len(rows))
        for index, row in enumerate(rows):
            self._progress(task, int(index * 90 / total), f"读取报告 {row['report_no']}（{index + 1}/{total}）")
            relative = str(row["artifact_path"] or "")
            if not relative:
                continue
            try:
                report = json.loads(self.storage.read_report(relative).decode("utf-8"))
            except (OSError, ValueError):
                continue
            yield row, report, relative

    def _build_report_zip(self, task: dict[str, Any], filters: dict[str, Any], out_dir: Path) -> str:
        import zipfile

        filename = "reports-package.zip"
        count = 0
        with zipfile.ZipFile(out_dir / filename, "w", zipfile.ZIP_DEFLATED) as zf:
            for row, report, relative in self._report_payloads(task, filters):
                base = relative.removesuffix(".json.gz")
                zf.writestr(f"{base}/report.json", json.dumps(report, ensure_ascii=False, indent=1))
                for entry in self.storage.list_report_images(relative):
                    try:
                        image_file = self.storage.report_image_file(relative, entry["filename"])
                        zf.writestr(f"{base}/images/{entry['filename']}", image_file.read_bytes())
                    except (OSError, KeyError, ValueError):
                        continue
                for entry in self.storage.list_report_attachments(relative):
                    try:
                        attachment_file = self.storage.report_attachment_file(relative, entry["filename"])
                        zf.writestr(f"{base}/attachments/{entry['filename']}", attachment_file.read_bytes())
                    except (OSError, KeyError, ValueError):
                        continue
                count += 1
        if not count:
            raise ValueError("筛选条件下没有可导出的报告")
        return filename

    def _build_report_pdfs(self, task: dict[str, Any], filters: dict[str, Any], out_dir: Path) -> str:
        import zipfile

        from ..report_export import render_report_pdf

        filename = "reports-pdf.zip"
        count = 0
        with zipfile.ZipFile(out_dir / filename, "w", zipfile.ZIP_DEFLATED) as zf:
            for row, report, _relative in self._report_payloads(task, filters):
                try:
                    pdf = render_report_pdf(report)
                except Exception:  # noqa: BLE001 - 单份渲染失败不拖垮整包
                    continue
                stamp = str(report.get("finished_at") or row.get("finished_at") or "")[:10].replace("-", "")
                zf.writestr(f"{row['sn'] or 'SN'}_{stamp}_{row['report_no']}.pdf", pdf)
                count += 1
        if not count:
            raise ValueError("筛选条件下没有可导出的报告")
        return filename

    def _build_images_zip(self, task: dict[str, Any], filters: dict[str, Any], out_dir: Path) -> str:
        import zipfile

        filename = "report-images.zip"
        count = 0
        with zipfile.ZipFile(out_dir / filename, "w", zipfile.ZIP_STORED) as zf:
            for row, _report, relative in self._report_payloads(task, filters):
                day = str(row.get("finished_at") or "")[:10]
                for entry in self.storage.list_report_images(relative):
                    try:
                        data = self.storage.report_image_file(relative, entry["filename"]).read_bytes()
                    except (OSError, KeyError, ValueError):
                        continue
                    zf.writestr(f"{day}/{row['station_code']}/{row['sn']}/{entry['filename']}", data)
                    count += 1
        if not count:
            raise ValueError("筛选条件下没有可导出的图像")
        return filename

    # -- 表格类 --

    def _build_items_table(self, task: dict[str, Any], filters: dict[str, Any], rows: list[dict[str, Any]], include_debug: bool, out_dir: Path, fmt: str) -> str:
        headers = ["报告号", "SN", "产品", "工站", "流程", "测试项", "标准", "实测", "判定", "尝试次数", "耗时 ms", "完成时间"]
        debug_clause = "" if include_debug else " AND r.debug = 0"
        sql = (
            "SELECT i.item_name, i.expected, i.actual, i.status, i.attempts, i.duration_ms, i.finished_at, "
            "rp.report_no, r.sn, r.product_model, r.station_code, f.name AS flow_name "
            "FROM test_items i JOIN test_runs r ON r.id = i.run_id LEFT JOIN flows f ON f.uid = r.flow_uid "
            "LEFT JOIN reports rp ON rp.run_id = r.id "
            f"WHERE i.status != 'PENDING'{debug_clause} ORDER BY r.received_at DESC, i.sequence LIMIT {EXPORT_ITEM_ROW_LIMIT}"
        )
        records = [dict(row) for row in self.db.all(sql)]
        data = [
            [
                record.get("report_no"), record.get("sn"), record.get("product_model"), record.get("station_code"),
                record.get("flow_name"), record.get("item_name"), record.get("expected"), record.get("actual"),
                record.get("status"), record.get("attempts"), record.get("duration_ms"), record.get("finished_at"),
            ]
            for record in records
        ]
        if fmt == "csv":
            filename = "test-items.csv"
            self._write_csv(out_dir / filename, headers, data)
        else:
            filename = "test-items.xlsx"
            self._write_xlsx(out_dir / filename, "测试项明细", headers, data)
        self._progress(task, 99, f"共 {len(data)} 行")
        return filename

    def _build_calibration(self, task: dict[str, Any], filters: dict[str, Any], rows: list[dict[str, Any]], include_debug: bool, out_dir: Path) -> str:
        from openpyxl import Workbook

        debug_clause = "" if include_debug else " AND r.debug = 0"
        sql = (
            "SELECT i.item_name, i.expected, i.actual, i.status, i.finished_at, "
            "rp.report_no, r.sn, r.station_code, f.name AS flow_name, f.uid AS flow_uid "
            "FROM test_items i JOIN test_runs r ON r.id = i.run_id LEFT JOIN flows f ON f.uid = r.flow_uid "
            "LEFT JOIN reports rp ON rp.run_id = r.id "
            f"WHERE i.status != 'PENDING'{debug_clause} AND ("
            + " OR ".join("f.name LIKE ?" for _ in CALIBRATION_FLOW_MARKERS)
            + ") ORDER BY f.name, r.finished_at DESC LIMIT "
            + str(EXPORT_ITEM_ROW_LIMIT)
        )
        params: list[Any] = []
        for marker in CALIBRATION_FLOW_MARKERS:
            params.append(f"%{marker}%")
        records = [dict(row) for row in self.db.all(sql, params)]
        headers = ["流程", "报告号", "SN", "工站", "测试项", "标准", "实测", "判定", "完成时间"]
        data = [
            [
                record.get("flow_name"), record.get("report_no"), record.get("sn"), record.get("station_code"),
                record.get("item_name"), record.get("expected"), record.get("actual"), record.get("status"),
                record.get("finished_at"),
            ]
            for record in records
        ]
        filename = "calibration-data.xlsx"
        workbook = Workbook()
        first = True
        by_flow: dict[str, list[list[Any]]] = {}
        for record, row_values in zip(records, data):
            by_flow.setdefault(str(record.get("flow_name") or "未命名流程"), []).append(row_values)
        for flow_name, flow_rows in by_flow.items():
            sheet = workbook.active if first else workbook.create_sheet()
            sheet.title = flow_name[:28] or "校准数据"
            sheet.append(headers)
            for row_values in flow_rows:
                sheet.append(row_values)
            first = False
        if first:
            workbook.active.append(headers)
        workbook.save(out_dir / filename)
        self._progress(task, 99, f"共 {len(data)} 个测量点")
        return filename

    def _build_flash(self, task: dict[str, Any], filters: dict[str, Any], out_dir: Path, fmt: str) -> str:
        headers = ["SN", "工站", "产品", "固件", "固件版本", "烧录方式", "结果", "耗时 ms", "信息", "完成时间"]
        sql = (
            "SELECT sn, station_code, product_model, firmware_name, firmware_version, backend, ok, "
            "duration_ms, message, finished_at FROM flash_records ORDER BY finished_at DESC LIMIT 50000"
        )
        records = [dict(row) for row in self.db.all(sql)]
        data = [
            [
                item["sn"], item["station_code"], item["product_model"], item["firmware_name"],
                item["firmware_version"], item["backend"], "成功" if item["ok"] else "失败",
                item["duration_ms"], item["message"], item["finished_at"],
            ]
            for item in records
        ]
        filename = f"flash-records.{fmt if fmt in ('xlsx', 'csv') else 'xlsx'}"
        if filename.endswith(".csv"):
            self._write_csv(out_dir / filename, headers, data)
        else:
            self._write_xlsx(out_dir / filename, "烧录记录", headers, data)
        self._progress(task, 99, f"共 {len(data)} 条烧录记录")
        return filename

    def _build_aging(self, task: dict[str, Any], filters: dict[str, Any], out_dir: Path, fmt: str) -> str:
        headers = ["任务", "工站", "SN", "通道", "通道状态", "循环", "通过", "失败", "耗时 s", "最近消息", "任务状态", "任务结束"]
        sql = (
            "SELECT j.name, j.station_code, j.status AS job_status, j.ended_at, "
            "c.channel_no, c.sn, c.status AS channel_status, c.cycle_count, c.pass_count, c.fail_count, "
            "c.elapsed_s, c.last_message FROM aging_channels c JOIN aging_jobs j "
            "ON j.station_code = c.station_code AND j.job_id = c.job_id "
            "ORDER BY j.created_at DESC, c.channel_no LIMIT 50000"
        )
        records = [dict(row) for row in self.db.all(sql)]
        data = [
            [
                item["name"], item["station_code"], item["sn"], item["channel_no"], item["channel_status"],
                item["cycle_count"], item["pass_count"], item["fail_count"], item["elapsed_s"],
                item["last_message"], item["job_status"], item["ended_at"],
            ]
            for item in records
        ]
        filename = f"aging-records.{fmt if fmt in ('xlsx', 'csv') else 'xlsx'}"
        if filename.endswith(".csv"):
            self._write_csv(out_dir / filename, headers, data)
        else:
            self._write_xlsx(out_dir / filename, "老化记录", headers, data)
        self._progress(task, 99, f"共 {len(data)} 条通道记录")
        return filename

    # -- 表格写手 --

    @staticmethod
    def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(rows)

    @staticmethod
    def _write_xlsx(path: Path, title: str, headers: list[str], rows: list[list[Any]]) -> None:
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = title[:28]
        sheet.append(headers)
        for row_values in rows:
            sheet.append(row_values)
        workbook.save(path)


def _parse_utc(value: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _now()


def create_export_router(ctx: Any) -> APIRouter:
    """数据导出中心路由（/api/exports）：任务创建/清单/详情/下载/删除（reports 功能）。"""
    router = APIRouter(prefix="/api", tags=["Hub 数据导出"])

    @router.get("/exports/types")
    def export_types() -> dict[str, str]:
        """支持的导出类型（键 → 展示文案）。"""
        return dict(EXPORT_TYPES)

    @router.get("/exports")
    def list_export_tasks() -> list[dict[str, Any]]:
        """导出任务清单（新→旧，含进行中的进度）。"""
        if ctx.cloud:
            raise HTTPException(403, "云端汇总不提供数据导出：请到各厂主服务端导出")
        return ctx.exports.list_tasks()

    @router.post("/exports")
    def create_export_task(request: Request, payload: ExportTaskPayload) -> dict[str, Any]:
        """创建导出任务：后台生成，任务列表里轮询进度，完成后下载。"""
        if ctx.cloud:
            raise HTTPException(403, "云端汇总不提供数据导出：请到各厂主服务端导出")
        try:
            return ctx.exports.create_task(payload.type, _clean_filters(payload.filters), requested_by="")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/exports/{task_id}")
    def export_task_detail(task_id: str) -> dict[str, Any]:
        task = ctx.exports.get_task(task_id)
        if task is None:
            raise HTTPException(404, "导出任务不存在")
        return task

    @router.get("/exports/{task_id}/download")
    def download_export(task_id: str) -> FileResponse:
        """下载导出产物（仅 done 状态有文件）。"""
        path = ctx.exports.task_file(task_id)
        if path is None:
            task = ctx.exports.get_task(task_id)
            raise HTTPException(404, task.get("result", "导出文件不存在") if task else "导出任务不存在")
        return FileResponse(path, filename=path.name, media_type="application/octet-stream")

    @router.delete("/exports/{task_id}")
    def delete_export_task(task_id: str) -> dict[str, Any]:
        """删除导出任务与其产物目录（不用等 7 天保留期）。"""
        task = ctx.exports.get_task(task_id)
        if task is None:
            raise HTTPException(404, "导出任务不存在")
        shutil.rmtree(ctx.exports.exports_dir / task_id, ignore_errors=True)
        ctx.exports.delete_task(task_id)
        return {"ok": True, "message": "导出任务已删除"}

    return router
