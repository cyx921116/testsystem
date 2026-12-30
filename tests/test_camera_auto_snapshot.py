"""camera_view 自动抓帧的会话交接与重试：瞬时取流失败重抓不丢图，连不上 IP 不空耗重试。"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.executor as executor_module
import testsystem.protocols as protocols_module
from testsystem.camera_ws import CameraWsError
from testsystem.database import Database
from testsystem.executor import RunCancelled, TestExecutor as ExecutorClass
from testsystem.hubsync import ingest as edge_ingest
from testsystem.protocols import ProtocolError, _SIM_CAMERA_JPEG_B64

SIM_JPEG = base64.b64decode(_SIM_CAMERA_JPEG_B64)


def _wrapped_failure(stage: str = "stream") -> ProtocolError:
    cause = CameraWsError("模拟取流失败", stage=stage)
    err = ProtocolError(f"摄像头图像自动抓取失败：{cause}")
    err.stage = stage  # type: ignore[attr-defined]
    err.__cause__ = cause
    return err


def _fake_capture(root: Path):
    calls: list[dict] = []

    def fake(params: dict, *, is_simulator: bool | None = None) -> dict:
        calls.append(dict(params))
        target = Path(params.get("save_dir") or root) / f"{params['filename']}.jpg"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SIM_JPEG)
        return {
            "path": str(target), "filename": target.name, "bytes": len(SIM_JPEG),
            "width": 64, "height": 48, "message": "ok",
        }

    return calls, fake


def _run_camera_actions(tmp_path, monkeypatch, action: dict, action_count: int = 1):
    database = Database(tmp_path / "unit.db")
    database.initialize()
    ex = ExecutorClass(database)
    monkeypatch.setattr(ex, "_wait_interaction", lambda *a, **k: (None, 0))
    monkeypatch.setattr(ex, "_camera_target", lambda *a, **k: {"host": "192.168.4.1", "port": 82, "mode": "device"})
    actions = [{**action, "type": "camera_view", "message": "看图"} for _ in range(action_count)]
    step = {"id": "cam1", "name": "摄像头", "protocol": "simulator", "timeout_ms": 60000, "actions": actions}
    prints: list[dict] = []
    timing = {"paused_ms": 0}
    ex._execute_actions(step, {"run_id": "r1", "sn": "SN123456789"}, {}, prints=prints, item_path="cam1", timing=timing)
    return prints, timing


def test_transient_stream_failure_retries_and_saves(tmp_path, monkeypatch) -> None:
    calls, fake = _fake_capture(tmp_path)
    attempts = {"n": 0}

    def flaky(params: dict, *, is_simulator: bool | None = None) -> dict:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _wrapped_failure("stream")
        return fake(params, is_simulator=is_simulator)

    monkeypatch.setattr(protocols_module, "capture_camera_snapshot", flaky)

    prints, timing = _run_camera_actions(tmp_path, monkeypatch, {"snapshot_settle_ms": 400})

    assert attempts["n"] == 2
    auto = [p for p in prints if p["label"] == "自动抓图"]
    assert len(auto) == 1 and Path(auto[0]["snapshot"]["path"]).is_file()
    assert timing["paused_ms"] >= 1100  # 释放等待 400ms + 退避 800ms 都计入暂停，不算测试项超时


def test_connect_failure_is_not_retried(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        protocols_module, "capture_camera_snapshot",
        lambda *a, **k: (_ for _ in ()).throw(_wrapped_failure("connect")),
    )
    monkeypatch.setattr(executor_module, "_sleep", lambda *a, **k: None)

    prints, _ = _run_camera_actions(tmp_path, monkeypatch, {"snapshot_settle_ms": 0})

    auto = [p for p in prints if p["label"] == "自动抓图"]
    assert len(auto) == 1 and "自动抓帧未保存（不影响人工判定）" in auto[0]["value"]
    assert "snapshot" not in auto[0]


def test_persistent_stream_failure_exhausts_default_retries(tmp_path, monkeypatch) -> None:
    calls: list[int] = []

    def always_fail(params: dict, *, is_simulator: bool | None = None) -> dict:
        calls.append(1)
        raise _wrapped_failure("stream")

    monkeypatch.setattr(protocols_module, "capture_camera_snapshot", always_fail)
    monkeypatch.setattr(executor_module, "_sleep", lambda *a, **k: None)

    prints, _ = _run_camera_actions(tmp_path, monkeypatch, {"snapshot_settle_ms": 0})

    assert len(calls) == 3  # 首次 + 默认 2 次重试
    auto = [p for p in prints if p["label"] == "自动抓图"]
    assert len(auto) == 1 and "snapshot" not in auto[0]


def test_cancel_during_retry_backoff_is_not_swallowed(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        protocols_module, "capture_camera_snapshot",
        lambda *a, **k: (_ for _ in ()).throw(_wrapped_failure("stream")),
    )
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: (_ for _ in ()).throw(RunCancelled("已取消")))

    database = Database(tmp_path / "cancel.db")
    database.initialize()
    ex = ExecutorClass(database)
    monkeypatch.setattr(ex, "_wait_interaction", lambda *a, **k: (None, 0))
    monkeypatch.setattr(ex, "_camera_target", lambda *a, **k: {"host": "192.168.4.1", "port": 82, "mode": "device"})
    step = {
        "id": "cam1", "name": "摄像头", "protocol": "simulator", "timeout_ms": 60000,
        "actions": [{"type": "camera_view", "message": "看图", "snapshot_settle_ms": 0}],
    }
    with pytest.raises(RunCancelled):
        ex._execute_actions(step, {"run_id": "r1", "sn": "SN1"}, {}, prints=[], timing={"paused_ms": 0})


def test_multiple_camera_views_in_one_item_get_distinct_files(tmp_path, monkeypatch) -> None:
    _, fake = _fake_capture(tmp_path)
    monkeypatch.setattr(protocols_module, "capture_camera_snapshot", fake)

    prints, _ = _run_camera_actions(tmp_path, monkeypatch, {"snapshot_settle_ms": 0}, action_count=3)

    names = [p["snapshot"]["filename"] for p in prints if p["label"] == "自动抓图" and "snapshot" in p]
    assert len(names) == 3 and len(set(names)) == 3
    item_id = "cam1"
    report_json = {"items": [{"item_id": item_id, "prints": prints}]}
    images = edge_ingest.collect_run_images(report_json, [])
    assert len(images) == 3 and all(i["item_id"] == item_id for i in images)


def test_six_camera_views_keep_2nd_and_3rd_even_when_first_attempt_fails(tmp_path, monkeypatch) -> None:
    """还原现场：6 个看图项中第 2、3 项首次抓帧因会话抢占失败，重试后 6 张图全部随报告组包上传。"""
    database = Database(tmp_path / "terminal.db")
    database.initialize()
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "env-data"))
    cam_root = tmp_path / "cam-data"
    monkeypatch.setattr(protocols_module, "data_dir", lambda: cam_root)
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)

    real_paths: dict[str, str] = {}
    snap_attempts: dict[str, int] = {}

    stem_ids = ["mk4_camera_stripe", "mk4_camera_table_rack", "mk4_camera_scale", "mk4_camera_rack_angle", "mk4_camera", "mk4_camera_extra"]

    def fake_capture(params: dict, *, is_simulator: bool | None = None) -> dict:
        filename = str(params["filename"])
        key = next((s for s in stem_ids if s in filename), filename)
        snap_attempts[key] = snap_attempts.get(key, 0) + 1
        # 第 2、3 次看图首次抓帧模拟与弹窗拉流抢占失败（设备侧 stage=stream）
        if key in {"mk4_camera_stripe", "mk4_camera_table_rack"} and snap_attempts[key] == 1:
            raise _wrapped_failure("stream")
        target = cam_root / "camera_images" / f"{filename}.jpg"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SIM_JPEG)
        real_paths[filename] = str(target)
        return {
            "path": str(target), "filename": target.name, "bytes": len(SIM_JPEG),
            "width": 64, "height": 48, "message": "ok",
        }

    monkeypatch.setattr(protocols_module, "capture_camera_snapshot", fake_capture)

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    step_ids = ["mk4_camera", "mk4_camera_stripe", "mk4_camera_table_rack", "mk4_camera_rack_angle", "mk4_camera_scale", "mk4_camera_extra"]
    script_def = {
        "schema_version": 1, "name": "六次看图抓图", "product_model": "CAM-6", "variables": {},
        "steps": [
            {
                "id": sid, "name": f"摄像头测试（{i}/6）", "protocol": "simulator", "timeout_ms": 30000,
                "retries": 0, "on_fail": "stop",
                "actions": [{"type": "camera_view", "message": "看画面", "snapshot_settle_ms": 0}],
            }
            for i, sid in enumerate(step_ids, start=1)
        ],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_camera_auto_snapshot"}, json={"definition": script_def})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN-CAM-0001", "script_id": script_id}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": "SN-CAM-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    answered: set[str] = set()
    deadline = time.monotonic() + 30
    run = client.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] not in answered:
                r = client.post(
                    f"/api/test-runs/{run_id}/interaction",
                    json={"interaction_id": popup["id"], "action": "camera_view", "value": None},
                )
                if r.status_code in (200, 409):
                    answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)

    assert run["status"] == "PASS", run
    assert len(answered) == 6
    auto = [p for item in run["items"] for p in item["prints"] if p.get("label") == "自动抓图"]
    assert len(auto) == 6 and all(p.get("snapshot") for p in auto)

    report_row = database.one("SELECT report_no, report_json FROM reports WHERE run_id = ?", (run_id,))
    report_json = json.loads(report_row["report_json"])
    conn = database.connect()
    try:
        bundle = edge_ingest.build_run_bundle(
            conn, run_id, report_no=report_row["report_no"], report_status="PASS",
            summary={"passed": 6, "failed": 0}, report_json=report_json,
        )
    finally:
        conn.close()
    images = bundle["images"]
    assert len(images) == 6
    assert {img["item_id"] for img in images} == {item["item_id"] for item in run["items"]}
