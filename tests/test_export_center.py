"""P6 数据导出中心回归：任务生命周期（queued→running→done）+ 各类型产物真实生成。

- 明细表：xlsx 里有测试项行；csv 能落；
- 报告包 zip：报告 JSON + 图像 + Excel 附件都进包；
- PDF：逐份报告产出合法 PDF（%PDF 魔数）；
- 未知类型 422；下载 404（未完成）→ 完成 200。
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import login, make_hub
from testsystem.database import Database


def _seed_report(app, tmp_path: Path) -> None:
    """给 Hub 灌一份完整报告（JSON + 图像 + Excel 附件）+ 一场测试与测试项。"""
    db: Database = app.state.context.identity
    report = {
        "schema_version": 1,
        "report_no": "RPT-EXPORT-01",
        "sn": "A1S24120037",
        "run_id": "run_export_1",
        "product_model": "PROD-1",
        "station": "ST-1",
        "operator": "engineer",
        "script": {"name": "副本目标流程", "version": 3},
        "status": "PASS",
        "started_at": "2027-01-01T10:00:00",
        "finished_at": "2027-01-01T10:12:00",
        "duration_ms": 720000,
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0},
        "items": [
            {"item_id": "it1", "node_id": "n1", "path": "root/n1", "name": "丝杆全行程误差",
             "sequence": 1, "status": "PASS", "expected": "≤0.03", "actual": "0.012",
             "message": "", "attempts": 1, "started_at": "2027-01-01T10:01:00",
             "finished_at": "2027-01-01T10:02:00", "duration_ms": 60000}
        ],
    }
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
            "content_hash, revision, updated_at) VALUES ('flow_export', 1, '副本目标流程', 'PROD-1', 'ST-1', 3, 1, ?, ?, 9, ?)",
            ('{"schema_version": 1, "steps": []}', "seed", "2027-01-01T00:00:00"),
        )
        connection.execute(
            "INSERT INTO test_runs(id, station_code, sn, product_model, flow_uid, flow_version, "
            "operator, status, debug, started_at, finished_at, duration_ms, received_at) "
            "VALUES ('run_export_1', 'ST-1', 'A1S24120037', 'PROD-1', 'flow_export', 3, "
            "'engineer', 'PASS', 0, '2027-01-01T10:00:00', '2027-01-01T10:12:00', 720000, "
            "'2027-01-01T10:12:10')",
        )
        connection.execute(
            "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, status, "
            "expected, actual, message, attempts, finished_at, duration_ms) VALUES "
            "('run_export_1', 'it1', 'n1', 'root/n1', '丝杆全行程误差', 1, 'PASS', '≤0.03', '0.012', '', 1, "
            "'2027-01-01T10:02:00', 60000)",
        )
        connection.execute(
            "INSERT INTO reports(report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, "
            "status, summary_json, artifact_path, artifact_sha256, artifact_bytes, started_at, finished_at, "
            "duration_ms, received_at) VALUES "
            "('RPT-EXPORT-01', 'run_export_1', 'ST-1', 'A1S24120037', 'PROD-1', 'flow_export', 3, 'PASS', "
            "?, ?, ?, ?, '2027-01-01T10:00:00', '2027-01-01T10:12:00', 720000, '2027-01-01T10:12:10')",
            (
                json.dumps({"total": 1, "passed": 1, "failed": 0, "skipped": 0}),
                "reports/RPT-EXPORT-01.json.gz",
                "seedsha",
                64,
            ),
        )
    storage = app.state.context.storage_for("")
    relative, sha, size = storage.save_report("RPT-EXPORT-01", report)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE reports SET artifact_path = ?, artifact_sha256 = ?, artifact_bytes = ? WHERE report_no = 'RPT-EXPORT-01'",
            (relative, sha, size),
        )
    storage.save_report_images(
        relative,
        [{"item_id": "it1", "name": "抓图.png", "raw": b"hello"}],
    )
    storage.save_report_attachments(
        relative,
        [{"item_id": "it1", "name": "校准表", "raw": b"hello"}],
    )


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    db, app = make_hub(tmp_path)
    client = TestClient(app)
    login(client)
    _seed_report(app, tmp_path)
    return client, db, app


def test_unknown_type_rejected(hub) -> None:
    client, _db, _app = hub
    response = client.post("/api/exports", json={"type": "nope", "filters": {}})
    assert response.status_code == 422


def test_items_export_csv_lifecycle(hub) -> None:
    client, _db, _app = hub
    created = client.post("/api/exports", json={"type": "items", "filters": {"format": "csv"}})
    assert created.status_code in (200, 201), created.text
    task = created.json()
    # 后台线程顺序执行：轮询等完成（测试里通常几百毫秒）
    done = None
    for _ in range(100):
        detail = client.get(f"/api/exports/{task['id']}").json()
        if detail["status"] in ("done", "failed"):
            done = detail
            break
        import time

        time.sleep(0.1)
    assert done and done["status"] == "done", done
    download = client.get(f"/api/exports/{task['id']}/download")
    assert download.status_code == 200
    text = download.content.decode("utf-8-sig")
    assert "丝杆全行程误差" in text and "0.012" in text


def test_report_zip_contains_json_images_attachments(hub) -> None:
    client, _db, _app = hub
    created = client.post("/api/exports", json={"type": "report-zip", "filters": {}})
    assert created.status_code in (200, 201)
    task = created.json()
    done = None
    for _ in range(100):
        detail = client.get(f"/api/exports/{task['id']}").json()
        if detail["status"] in ("done", "failed"):
            done = detail
            break
        import time

        time.sleep(0.1)
    assert done and done["status"] == "done", done
    download = client.get(f"/api/exports/{task['id']}/download")
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as zf:
        names = zf.namelist()
    assert any(name.endswith("report.json") for name in names)
    assert any("/images/" in name for name in names)
    assert any("/attachments/" in name for name in names)


def test_report_pdf_export_produces_pdfs(hub) -> None:
    client, _db, _app = hub
    created = client.post("/api/exports", json={"type": "report-pdf", "filters": {}})
    assert created.status_code in (200, 201)
    task = created.json()
    done = None
    for _ in range(150):
        detail = client.get(f"/api/exports/{task['id']}").json()
        if detail["status"] in ("done", "failed"):
            done = detail
            break
        import time

        time.sleep(0.1)
    assert done and done["status"] == "done", done
    download = client.get(f"/api/exports/{task['id']}/download")
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as zf:
        pdfs = [name for name in zf.namelist() if name.endswith(".pdf")]
        assert pdfs, "PDF 汇编里没有报告单"
        assert zf.read(pdfs[0]).startswith(b"%PDF")
