"""Hub 数据上行：运行包/报告、幂等与不可变校验，以及烧录/老化/审计批量接口。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from testsystem.hub import dashboard as dashboard_module
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.utils import utc_now


def make_hub(tmp_path):
    db = HubDatabase(tmp_path / "hub.db")
    app = create_app(db, storage=ArtifactStorage(tmp_path / "artifacts"))
    return db, app


def run_payload(report_no: str = "RPT-20261211-TEST0001", report_sn: str = "SN-1") -> dict:
    now = utc_now()
    return {
        "run": {
            "id": "run_test_1",
            "station": "ST-A",
            "sn": "SN-1",
            "product_model": "PROD-1",
            "flow_uid": "flow_test_1",
            "flow_version": 1,
            "status": "PASS",
            "operator": "tester",
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
            "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": "PROD-1", "steps": []},
        },
        "items": [
            {"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": "PASS", "duration_ms": 100}
        ],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no,
            "status": "PASS",
            "summary": {"passed": 1, "failed": 0},
            "report_json": {"report_no": report_no, "sn": report_sn, "status": "PASS"},
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
        },
    }


def test_run_ingest_idempotent_and_report_download(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert login.status_code == 200
        token = client.post("/api/hub/devices", json={"station_code": "ST-A"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        # 有一台服务器服务多工位的情况：工站数据按主数据校验，先把 ST-A 建进主数据
        client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "station", "key": "ST-A", "base_revision": 0,
                  "payload": {"code": "ST-A", "name": "A 工站", "enabled": True}},
        )

        response = client.post("/api/v1/ingest/run", headers=headers, json=run_payload())
        assert response.status_code == 200, response.text
        assert db.one("SELECT COUNT(*) AS n FROM test_runs")["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM test_items")["n"] == 1
        report = db.one("SELECT * FROM reports WHERE report_no = 'RPT-20261211-TEST0001'")
        assert report["artifact_sha256"]
        assert db.one("SELECT COUNT(*) AS n FROM sn_registry")["n"] == 1

        # 重复上传：幂等，不新增行
        duplicate = client.post("/api/v1/ingest/run", headers=headers, json=run_payload())
        assert duplicate.status_code == 200
        assert duplicate.json().get("duplicate") is True
        assert db.one("SELECT COUNT(*) AS n FROM test_runs")["n"] == 1

        # 同一报告号不同内容：拒绝（报告不可修改）
        changed = run_payload(report_sn="SN-2")
        conflict = client.post("/api/v1/ingest/run", headers=headers, json=changed)
        assert conflict.status_code == 409

        download = client.get("/api/hub/reports/RPT-20261211-TEST0001/download")
        assert download.status_code == 200
        assert download.json()["sn"] == "SN-1"

        # 回收站状态同步
        state = client.post(
            "/api/v1/ingest/report-state",
            headers=headers,
            json={"report_no": "RPT-20261211-TEST0001", "action": "delete"},
        )
        assert state.status_code == 200
        assert db.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-20261211-TEST0001'")["deleted_at"]

        # 设备只能写自己工站的数据
        other = run_payload()
        other["run"]["station"] = "ST-B"
        other["report"]["report_no"] = "RPT-OTHER"
        assert client.post("/api/v1/ingest/run", headers=headers, json=other).status_code == 409


def test_flash_aging_audit_batches(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        token = client.post("/api/hub/devices", json={"station_code": "ST-A"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        flash = client.post(
            "/api/v1/ingest/flash",
            headers=headers,
            json={
                "station": "ST-A",
                "batch_id": "flash-1",
                "records": [
                    {"local_id": 1, "sn": "SN-1", "ok": True, "firmware_name": "fw", "finished_at": utc_now()}
                ],
            },
        )
        assert flash.status_code == 200, flash.text

        aging = client.post(
            "/api/v1/ingest/aging",
            headers=headers,
            json={
                "station": "ST-A",
                "batch_id": "aging-1",
                "job": {"id": "job-1", "name": "老化", "product_model": "PROD-1", "created_at": utc_now()},
                "channels": [{"job_id": "job-1", "channel_no": 1, "status": "RUNNING", "cycle_count": 1}],
                "cycles": [
                    {"id": 1, "job_id": "job-1", "channel_no": 1, "cycle_no": 1, "status": "PASS", "started_at": utc_now()}
                ],
            },
        )
        assert aging.status_code == 200, aging.text
        assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 1

        audit = client.post(
            "/api/v1/ingest/audit",
            headers=headers,
            json={
                "station": "ST-A",
                "batch_id": "audit-1",
                "records": [{"local_id": 1, "action": "登录", "username": "admin", "created_at": utc_now()}],
            },
        )
        assert audit.status_code == 200, audit.text
        assert db.one("SELECT COUNT(*) AS n FROM audit_logs")["n"] == 1


def test_new_data_invalidates_cached_dashboard_and_stats(tmp_path, monkeypatch):
    """看板与统计页的结果会缓存几秒；新数据到达后缓存立即作废，不用等它按秒过期。
    重复上传没有改动任何数据，不作废缓存。"""
    computed: list[int] = []
    original = dashboard_module.compute

    def counting(*args, **kwargs):
        computed.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(dashboard_module, "compute", counting)
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        token = client.post("/api/hub/devices", json={"station_code": "ST-A"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "station", "key": "ST-A", "base_revision": 0,
                  "payload": {"code": "ST-A", "name": "A 工站", "enabled": True}},
        )

        def dashboard() -> dict:
            response = client.get("/api/hub/dashboard", params={"range": "24h"})
            assert response.status_code == 200, response.text
            return response.json()

        def flash_stats() -> dict:
            response = client.get("/api/hub/stats/flash", params={"range": "24h"})
            assert response.status_code == 200, response.text
            return response.json()

        assert dashboard()["kpis"]["tests"] == 0
        assert dashboard()["kpis"]["tests"] == 0 and len(computed) == 1, "同样条件的第二次请求走缓存"
        assert flash_stats()["summary"]["records"] == 0

        assert client.post("/api/v1/ingest/run", headers=headers, json=run_payload()).status_code == 200
        fresh = dashboard()
        assert fresh["kpis"]["tests"] == 1 and len(computed) == 2, "新报告到达后看板缓存立即作废"

        # 重复上传是幂等的：没有改动数据，结果仍是缓存的那一份
        duplicate = client.post("/api/v1/ingest/run", headers=headers, json=run_payload())
        assert duplicate.status_code == 200 and duplicate.json().get("duplicate") is True
        assert len(computed) == 2 and dashboard()["kpis"]["tests"] == 1

        flash = client.post(
            "/api/v1/ingest/flash",
            headers=headers,
            json={"batch_id": "flash-cache-1", "station": "ST-A", "records": [
                {"local_id": 1, "sn": "SN-1", "product_model": "PROD-1", "firmware_name": "main.bin",
                 "firmware_version": "1.0.0", "backend": "esptool", "ok": True, "message": "ok", "duration_ms": 100},
            ]},
        )
        assert flash.status_code == 200, flash.text
        assert flash_stats()["summary"]["records"] == 1, "烧录统计的缓存同样随新数据作废"
