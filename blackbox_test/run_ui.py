"""用临时库和随机回环端口跑 Chrome 交互回归。先 npm run build，再用项目 Python 运行本文件。"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn

HERE = Path(__file__).resolve().parent


@contextmanager
def server(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        instance = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=instance.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 30
            while not instance.started:
                if not worker.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("测试服务启动失败")
                time.sleep(0.05)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            instance.should_exit = True
            worker.join(15)


def seed(base, role):
    with httpx.Client(base_url=base, trust_env=False, headers={"X-Change-Note": "Prepare UI regression"}) as client:
        def post(path, **body):
            return client.post("/api/" + path, json=body).raise_for_status().json()

        post("auth/login", username="admin", password="admin123")
        for user in ("operator", "engineer"):
            post("auth/users", username="qa" + user, display_name=user, role=user, password="Test-ui-123")
        if role == "terminal":
            post("scripts", definition={
                "schema_version": 1, "product_model": "UISTOP", "name": "停止回归", "variables": {},
                "steps": [{"id": "s1", "name": "模拟等待", "protocol": "simulator", "timeout_ms": 30000,
                           "retries": 0, "on_fail": "stop", "actions": [
                               {"type": "sleep", "duration_ms": 20000},
                           ]}],
            })
            post("scripts", definition={
                "schema_version": 1, "product_model": "UITEST", "name": "浏览器回归", "variables": {},
                "steps": [{"id": "s1", "name": "模拟检查", "protocol": "simulator", "timeout_ms": 3000,
                           "retries": 0, "on_fail": "stop", "actions": [
                               {"type": "assert", "actual": "1", "operator": "equals", "expected": "1"},
                           ]}],
            })
        if role == "hub":
            post("mes/products", code="UITEST", name="测试产品")
            post("mes/stations", code="UI01", name="测试工位", product_model="UITEST")
            code = post("hub/enrollment/codes", station_code="UI01", days=1)["enroll_code"]
            token = post("v1/enroll", code=code, station_code="UI01", device_id="browser-01")["token"]
            code = post("hub/enrollment/codes", station_code="UI01", days=1)["enroll_code"]
            other = post("v1/enroll", code=code, station_code="UI01", device_id="browser-02")["token"]

            def guard(owner, op, **body):
                return client.post(f"/api/v1/sn-guard/{op}", headers={"Authorization": f"Bearer {owner}"},
                                   json=body).raise_for_status().json()

            request = {"sn": "UI-LEASE-001", "run_id": "ui_lease", "flow_uid": "ui_flow"}
            assert guard(token, "claim", **request)["allowed"]
            assert not guard(other, "check", **request)["allowed"]
            assert not guard(other, "claim", **request)["allowed"]
            assert guard(other, "release", **request)["released"] == 0
            assert guard(token, "renew", run_ids=["ui_lease"])["renewed"] == 1
            assert guard(token, "release", **request)["released"] == 1
            print("PASS hub 同工站两台终端预占、重试、续租与释放", flush=True)
        elif role == "cloud":
            token = post("hub/sites", code="ui-site", name="仿真工厂")["token"]
            client.post("/api/v1/handshake", headers={"Authorization": f"Bearer {token}"},
                        json={"device_id": "hub_ui_001"}).raise_for_status()
        if role in ("terminal", "hub"):
            post("scripts", definition={
                "schema_version": 1, "product_model": "UITEST" if role == "hub" else "UILONG",
                "name": "长流程编辑回归", "variables": {},
                "steps": [{"id": f"long{i}", "name": f"深度校验{i}", "protocol": "simulator",
                           "timeout_ms": 3100, "retries": 0, "on_fail": "stop",
                           "actions": [{"type": "assert", "actual": "1", "operator": "equals", "expected": "1"}]}
                          for i in range(1, 36)],
            })
        if role in ("hub", "cloud"):
            now = datetime.now(timezone.utc).isoformat()
            for i in range(3):
                no, sn = f"REPORT-{i}", f"UI-SAMPLE-{i}"
                run = dict(id=f"run-ui-{i}", sn=sn, station="UI01", product_model="UITEST",
                           status="PASS", started_at=now, finished_at=now, duration_ms=1)
                report = dict(report_no=no, status="PASS", summary={"result": "PASS"},
                              report_json={"report_no": no, "sn": sn, "items": []},
                              started_at=now, finished_at=now, duration_ms=1)
                client.post("/api/v1/ingest/run", headers={"Authorization": f"Bearer {token}"},
                            json={"run": run, "report": report, "items": []}).raise_for_status()
                if role == "hub" and i < 2:
                    client.delete(f"/api/reports/{no}").raise_for_status()


def verify_saved(base, role):
    """重新登录读回，避免页面更新成功但实际未提交。"""
    with httpx.Client(base_url=base, trust_env=False) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).raise_for_status()
        scripts = client.get("/api/scripts?include=definition").raise_for_status().json()
        imported = [item for item in scripts if item["name"].startswith("批量导入验证")]
        assert len(imported) == 2 and all(item["definition"]["steps"][0]["timeout_ms"] == 2300 for item in imported)
        assert all(item["version"] == (0 if role == "hub" else 2) for item in imported)
        script, = [item for item in scripts if item["name"] == "长流程编辑回归"]
        steps = script["definition"]["steps"]
        assert len(steps) == 35 and all(s["timeout_ms"] == 4100 for s in steps)
        assert steps[32]["name"] == "工装复核33" and steps[32]["id"] == "long33"
        assert script["version"] == (1 if role == "hub" else 2) and not script.get("draft")
        entries = client.get("/api/firmware").raise_for_status().json()
        entry, = [item for item in entries if item["name"] == "note-ui.bin"]
        assert entry["version"] == "3.0.1"
        print(f"PASS {role} 独立会话回读流程版本、35 步参数和固件版本", flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="pilot-ui-") as tmp:
        root = Path(tmp)
        (root / "testsystem.conf").touch()
        for key in list(os.environ):
            if key.startswith("TESTSYSTEM_"):
                del os.environ[key]
        os.environ.update(TESTSYSTEM_HUB_DISCOVERY="false", TESTSYSTEM_DATA_DIR=str(root / "terminal"),
                          TESTSYSTEM_CONFIG=str(root / "testsystem.conf"))
        sys.path.insert(0, str(HERE.parent / "src"))
        from testsystem.app import app
        from testsystem.hub.app import create_app
        from testsystem.hub.database import HubDatabase
        from testsystem.hub.storage import ArtifactStorage

        failures = []
        for role in ("terminal", "hub", "cloud"):
            if sys.argv[1:] and role not in sys.argv[1:]:
                continue
            directory = root / role
            directory.mkdir(exist_ok=True)
            service = app if role == "terminal" else create_app(
                HubDatabase(directory / "hub.db"), storage=ArtifactStorage(directory / "artifacts"),
                role=role, sites_dir=directory / "sites", firmware_root=directory / "firmware",
                uplink_autostart=False, discovery_port=0,
            )
            with server(service) as base:
                seed(base, role)
                result = subprocess.run(["node", str(HERE / "ui_regression.mjs"), role, base], timeout=240)
                if result.returncode:
                    failures.append(role)
                elif role in ("terminal", "hub"):
                    verify_saved(base, role)
        if failures:
            raise SystemExit(f"浏览器回归失败 {failures}")


if __name__ == "__main__":
    main()
