"""统计相关测试的公共工具：往站点库里直接种报告 / 运行 / 测试项 / 工站活动时长。

比逐个上传运行包快得多，适合造几百条样本来验证 SPC 与口径；上传链路本身由 test_hub_ingest_api、
test_hub_full_data 覆盖。不是测试模块（文件名不以 test_ 开头），由 test_hub_stats / test_hub_dashboard 导入。
"""
from __future__ import annotations

import itertools
import json
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from hub_console_helpers import login as hub_login
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.utils import _utc_text


def _day_start_utc(now: datetime) -> datetime:
    """统计口径（东八区）当日 0 点对应的 UTC 时刻。"""
    return (now + timedelta(hours=8)).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)


def ago(**delta: float) -> str:
    """距现在若干时间之前的 UTC 时刻文本（ago(minutes=5)）。"""
    return _utc_text(datetime.now(UTC) - timedelta(**delta))


def ago_in_day(**delta: float) -> str:
    """ago() 的「必须落在统计口径今天」版本：给断言 ``range=today`` 的用例用。

    看板的日切固定东八区（utc_offset_minutes 默认 480），与跑测试的机器时区无关；CI 跑在
    UTC，UTC 的 15:00~16:00 是北京日切前后——「几分钟前」的种子会落进口径上的昨天，
    today 断言全空（2026-12-22 00:0x 北京时间的 CI 就这样红过一轮）。分钟级种子（≤2 小时）
    越过日切时前移到日切之后：成对种子会因此并拢，只给按条数 / 占比断言的用例用，别用在
    靠时间差推时长的成对时间戳上（那些断言的是 24h / 7d 区间，不受日切影响，继续用 ago）；
    小时 / 天级种子（造昨天、更早的数据）原样透传。
    """
    span = timedelta(**delta)
    if span > timedelta(minutes=120):
        return ago(**delta)
    now = datetime.now(UTC)
    value = now - span
    floor = _day_start_utc(now) + timedelta(seconds=30)
    if value < floor:
        value = min(now, floor)
    return _utc_text(value)


def moment(text: str) -> datetime:
    """UTC 时刻文本 → datetime。"""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def assertion(actual: Any, operator: str, expected: Any, passed: bool = True) -> dict[str, Any]:
    """一条断言明细（与终端 executor 写进 details_json 的形状一致）。"""
    return {"actual": actual, "operator": operator, "expected": expected, "passed": passed}


def item(
    name: str, status: str = "PASS", *, sequence: int = 1, duration_ms: int = 100, attempts: int = 1,
    skipped: bool = False, message: str = "", details: list[dict[str, Any]] | None = None,
    expected: Any = None, actual: Any = None,
) -> dict[str, Any]:
    """一条测试项记录。"""
    return {
        "name": name, "status": status, "sequence": sequence, "duration_ms": duration_ms, "attempts": attempts,
        "skipped": skipped, "message": message, "details": details or [], "expected": expected, "actual": actual,
    }


def measure(
    name: str, value: float, operator: str = "between", expected: Any = (4.9, 5.1), **kwargs: Any
) -> dict[str, Any]:
    """一条通过的数值型断言（SPC 的样本）：实际值、操作符、规格。"""
    spec = list(expected) if isinstance(expected, tuple) else expected
    return item(name, details=[assertion(value, operator, spec)], actual=value, expected=spec, **kwargs)


def seed_report(
    db: Any, report_no: str, sn: str, status: str = "PASS", *, finished_at: str | None = None,
    started_at: str | None = None, station: str = "ST-A", product: str = "PROD-1", flow: str = "flow_1",
    operator: str = "tester", duration_ms: int = 1000, error: str = "", debug: bool = False, deleted: bool = False,
    mes_status: str = "", mes_attempts: int = 0, items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """直接写一条运行（正式运行带一份报告；``debug`` 只写运行）与它的测试项。"""
    finished_at = finished_at or ago(minutes=5)
    started_at = started_at or finished_at
    run_id = f"run_{report_no}"
    received = ago(minutes=0)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO test_runs(id, station_code, device_id, sn, product_model, flow_uid, flow_version, flow_hash, "
            "flow_snapshot_hash, operator, status, error, debug, started_at, finished_at, duration_ms, clock_skew_ms, "
            "received_at) VALUES (?, ?, NULL, ?, ?, ?, 1, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (run_id, station, sn, product, flow, operator, status, error, 1 if debug else 0, started_at, finished_at,
             duration_ms, received),
        )
        if not debug:
            connection.execute(
                "INSERT INTO reports(report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, status, "
                "summary_json, artifact_path, artifact_sha256, artifact_bytes, started_at, finished_at, duration_ms, "
                "mes_status, mes_attempts, deleted_at, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, '{}', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
                (report_no, run_id, station, sn, product, flow, status, f"artifacts/{report_no}.json",
                 "0" * 64, started_at, finished_at, duration_ms, mes_status, mes_attempts,
                 ago(minutes=1) if deleted else None, received),
            )
        for entry in items or []:
            connection.execute(
                "INSERT INTO test_items(run_id, item_id, node_id, path, iteration, item_name, sequence, status, expected, "
                "actual, message, attempts, details_json, prints_json, started_at, finished_at, duration_ms, skipped) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)",
                (run_id, f"{run_id}_i{entry['sequence']}", f"n{entry['sequence']}", f"/{entry['sequence']}", entry["name"],
                 entry["sequence"], entry["status"], _json(entry["expected"]), _json(entry["actual"]), entry["message"],
                 entry["attempts"], json.dumps(entry["details"]), started_at, finished_at, entry["duration_ms"],
                 1 if entry["skipped"] else 0),
            )
    return {"report_no": report_no, "run_id": run_id}


def seed_activity(
    db: Any, station: str, *, minutes_ago: float = 30, online_s: float = 60.0, busy_s: float = 0.0,
    testing_s: float = 0.0, debug_s: float = 0.0, aging_s: float = 0.0, flash_s: float = 0.0, heartbeats: int = 2,
) -> str:
    """往账号库的工站活动表里写一个小时桶（桶 = 那个时刻所在的小时）。"""
    bucket = _utc_text((datetime.now(UTC) - timedelta(minutes=minutes_ago)).replace(minute=0, second=0, microsecond=0))
    dev_pk = zlib.crc32(str(station).encode("utf-8")) or 1
    db.execute(
        "INSERT INTO device_activity(site_code, device_pk, station_code, bucket, online_s, busy_s, testing_s, debug_s, aging_s, "
        "flash_s, heartbeats) VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(site_code, device_pk, bucket) DO UPDATE SET online_s = online_s + excluded.online_s, "
        "busy_s = busy_s + excluded.busy_s, testing_s = testing_s + excluded.testing_s, "
        "debug_s = debug_s + excluded.debug_s, aging_s = aging_s + excluded.aging_s, "
        "flash_s = flash_s + excluded.flash_s, heartbeats = heartbeats + excluded.heartbeats",
        (dev_pk, station, bucket, online_s, busy_s, testing_s, debug_s, aging_s, flash_s, heartbeats),
    )
    return bucket


def seed_repair(db: Any, sn: str, *, created_at: str | None = None, defect_code: str = "E01", result: str = "FIXED",
                minutes: int = 30, station: str = "ST-A", product: str = "PROD-1", report_no: str = "",
                phenomenon: str = "不开机", deleted: bool = False) -> int:
    """一条维修登记（主服务端上登记的，直接写站点库）。"""
    created_at = created_at or ago(minutes=3)
    return db.insert(
        "INSERT INTO repairs(sn, product_model, station_code, flow_uid, report_no, defect_code, phenomenon, cause, action, "
        "parts, operator, result, minutes, note, created_by, created_at, updated_at, deleted_at) "
        "VALUES (?, ?, ?, 'flow_1', ?, ?, ?, '', '', '', '维修员', ?, ?, '', 'admin', ?, ?, ?)",
        (sn, product, station, report_no, defect_code, phenomenon, result, minutes, created_at, created_at,
         ago(minutes=1) if deleted else None),
    )


def seed_flow(db: Any, uid: str = "flow_1", name: str = "整机测试") -> None:
    """主数据里的一条流程（统计里只用到 uid → 名称）。"""
    now = ago(minutes=0)
    db.execute(
        "INSERT OR REPLACE INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
        "content_hash, revision, updated_at) VALUES (?, ?, ?, 'PROD-1', 'ST-A', 1, 1, '{}', ?, 1, ?)",
        (uid, next(_ids), name, "0" * 64, now),
    )


_ids = itertools.count(1)


def seed_scan(db: Any, sn: str, *, allowed: bool = True, reason: str = "", created_at: str | None = None,
              station: str = "ST-A", product: str = "PROD-1", username: str = "operator1") -> None:
    """一条扫码预检记录（放行 / 拦截）。"""
    db.execute(
        "INSERT INTO scan_events(station_code, local_id, sn, product_model, flow_uid, script_name, username, can_start, "
        "reason, created_at, received_at) VALUES (?, ?, ?, ?, 'flow_1', '整机测试', ?, ?, ?, ?, ?)",
        (station, next(_ids), sn, product, username, 1 if allowed else 0, reason or ("ok" if allowed else "other"),
         created_at or ago(minutes=6), ago(minutes=0)),
    )


def seed_flash(db: Any, sn: str, *, ok: bool = True, firmware: str = "main.bin", version: str = "1.0.0",
               backend: str = "simulator", duration_ms: int = 1000, message: str = "", finished_at: str | None = None,
               station: str = "ST-A", product: str = "PROD-1", operator: str = "tester") -> None:
    """一条烧录记录（真正烧过的一次）。"""
    db.execute(
        "INSERT INTO flash_records(station_code, local_id, run_id, item_path, sn, operator, product_model, firmware_name, "
        "firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at, received_at) "
        "VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)",
        (station, next(_ids), sn, operator, product, firmware, version, "0" * 64, backend, 1 if ok else 0, message,
         duration_ms, finished_at or ago(minutes=7), ago(minutes=0)),
    )


def seed_flash_job(db: Any, sn: str, status: str, *, created_at: str, started_at: str | None = None,
                   finished_at: str | None = None, duration_ms: int = 0, message: str = "", station: str = "ST-A",
                   product: str = "PROD-1") -> None:
    """一个烧录台任务。"""
    db.execute(
        "INSERT INTO flash_jobs(station_code, local_id, profile, backend, manual, firmware_name, firmware_version, "
        "firmware_sha256, sn, target, product_model, operator, status, progress, message, duration_ms, details_json, "
        "created_at, started_at, finished_at, seq, received_at) "
        "VALUES (?, ?, '', 'simulator', 1, 'main.bin', '1.0.0', ?, ?, '', ?, 'tester', ?, 0, ?, ?, '{}', ?, ?, ?, 1, ?)",
        (station, next(_ids), "0" * 64, sn, product, status, message, duration_ms, created_at, started_at, finished_at,
         ago(minutes=0)),
    )


def seed_aging(
    db: Any, sn: str, status: str, *, started_at: str, finished_at: str | None = None, passes: int = 0, fails: int = 0,
    station: str = "ST-A", product: str = "A1S", job_id: str = "aging_job_1", name: str = "A1S 老化", channel_no: int = 1,
) -> None:
    """一个老化任务（一个通道、当前这一台）与它的轮次：``passes`` 轮通过 + ``fails`` 轮失败。"""
    created = ago(minutes=0)
    counts = {"cycle_count": passes + fails, "pass_count": passes, "fail_count": fails}
    with db.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO aging_jobs(station_code, job_id, name, product_model, script_name, script_version, "
            "operator, config_json, created_at, ended_at, seq, received_at) VALUES (?, ?, ?, ?, '老化流程', 1, 'admin', '{}', ?, ?, 1, ?)",
            (station, job_id, name, product, started_at, finished_at, created),
        )
        connection.execute(
            "INSERT OR REPLACE INTO aging_channels(station_code, job_id, channel_no, sn, status, cycle_count, pass_count, "
            "fail_count, first_fail_cycle, last_message, elapsed_s, started_at, finished_at, seq, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?)",
            (station, job_id, channel_no, sn, status, counts["cycle_count"], counts["pass_count"], counts["fail_count"],
             1 if fails else None, "", started_at, finished_at, created),
        )
        for number in range(1, passes + fails + 1):
            passed = number <= passes
            connection.execute(
                "INSERT OR REPLACE INTO aging_cycles(station_code, local_id, job_id, channel_no, cycle_no, sn, status, "
                "started_at, duration_ms, message, values_json, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1000, ?, '{}', ?)",
                (station, next(_ids), job_id, channel_no, number, sn, "PASS" if passed else "FAIL", started_at,
                 "" if passed else "电压过低", created),
            )


def seed_master(db: Any, *, product: str = "PROD-1", product_name: str = "产品一", station: str = "ST-A",
                station_name: str = "A 工站") -> None:
    """主数据里的一个产品与一个工站（统计结果里带出它们的名称）。"""
    now = ago(minutes=0)
    db.execute(
        "INSERT OR REPLACE INTO products(code, name, spec, description, enabled, revision, updated_at) "
        "VALUES (?, ?, '', '', 1, 1, ?)",
        (product, product_name, now),
    )
    db.execute(
        "INSERT OR REPLACE INTO stations(code, name, line, station_type, enabled, revision, updated_at) "
        "VALUES (?, ?, '一线', '', 1, 1, ?)",
        (station, station_name, now),
    )


@contextmanager
def make_cloud(tmp_path: Any) -> Iterator[tuple[TestClient, Any]]:
    """一个云端汇总服务（独立的数据目录）：产出 (已登录的客户端, 上下文)。站点用 add_site 加。"""
    root = tmp_path / "cloud"
    app = create_app(
        HubDatabase(root / "hub.db"), storage=ArtifactStorage(root / "artifacts"), role="cloud", sites_dir=root / "sites"
    )
    with TestClient(app) as client:
        hub_login(client)
        yield client, app.state.context


def add_site(client: TestClient, code: str, name: str = "") -> str:
    """云端登记一个站点，返回它的接入 token。"""
    response = client.post("/api/hub/sites", json={"code": code, "name": name or code})
    assert response.status_code == 201, response.text
    return response.json()["token"]


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value)
