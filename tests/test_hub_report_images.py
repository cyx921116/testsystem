"""摄像头抓图随运行包上传 Hub：打包收集、落盘、报告图片接口、权限、幂等与清理。"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from testsystem.database import Database
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.hub.uplink import rebuild_run_bundle
from testsystem.hubsync import ingest as edge_ingest
from testsystem.utils import utc_now

JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00test-camera-frame\xff\xd9"
REPORT_NO = "RPT-20261226-IMG0001"


def _image_entry(name: str = "1234567.jpg", raw: bytes = JPEG_BYTES, item_id: str = "i_snap") -> dict:
    return {
        "item_id": item_id,
        "name": name,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data": base64.b64encode(raw).decode("ascii"),
    }


def _run_payload(report_no: str = REPORT_NO, images: list | None = None) -> dict:
    now = utc_now()
    return {
        "run": {
            "id": f"run_{report_no}",
            "station": "ST-A",
            "sn": "SN-IMG-1234567",
            "product_model": "PROD-1",
            "flow_uid": "flow_img",
            "flow_version": 1,
            "status": "PASS",
            "operator": "tester",
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
            "script_snapshot": {"schema_version": 1, "name": "抓图流程", "product_model": "PROD-1", "steps": []},
        },
        "items": [{"item_id": "i_snap", "item_name": "摄像头抓图", "sequence": 1, "status": "PASS", "duration_ms": 100}],
        "images": images if images is not None else [_image_entry()],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no,
            "status": "PASS",
            "summary": {"passed": 1, "failed": 0},
            "report_json": {
                "report_no": report_no,
                "sn": "SN-IMG-1234567",
                "status": "PASS",
                "items": [{"item_id": "i_snap", "name": "摄像头抓图", "status": "PASS", "actual": "{\"path\":\"x\"}"}],
            },
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
        },
    }


@pytest.fixture()
def hub(tmp_path):
    db = HubDatabase(tmp_path / "hub.db")
    storage = ArtifactStorage(tmp_path / "artifacts")
    app = create_app(db, storage=storage)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
        token = client.post("/api/hub/devices", json={"station_code": "ST-A"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        pushed = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "station", "key": "ST-A", "base_revision": 0,
                  "payload": {"code": "ST-A", "name": "A 工站", "enabled": True}},
        )
        assert pushed.status_code == 200, pushed.text
        yield client, db, storage, headers, tmp_path / "artifacts"


def test_collect_run_images_from_report_items(tmp_path):
    img1 = tmp_path / "1234567.jpg"
    img1.write_bytes(JPEG_BYTES)
    img2 = tmp_path / "sub.jpg"
    img2.write_bytes(b"second-image")
    missing = tmp_path / "gone.jpg"

    actual = json.dumps({"ok": True, "path": str(img1), "filename": img1.name}, ensure_ascii=False)
    report_json = {
        "items": [
            {"item_id": "i1", "actual": actual, "prints": [{"label": "p", "value": str(img2)}]},
            {"item_id": "i1_dup", "actual": actual},
            {"item_id": "i2", "actual": json.dumps({"path": str(missing), "filename": missing.name})},
            {"item_id": "i3", "actual": "普通文本实测值"},
            {"item_id": "i4", "actual": json.dumps({"path": str(tmp_path / "note.txt"), "filename": "note.txt"})},
        ],
    }
    # 非图片扩展名 / 非抓图结构不收；img2 走 dict 形式再补一条覆盖 prints 内嵌 dict
    report_json["items"][0]["prints"] = [
        {"label": "图2", "value": {"path": str(img2), "filename": "sub.jpg"}},
        {"label": "同一张重复打印", "value": actual},
    ]
    images = edge_ingest.collect_run_images(report_json, [])
    assert [(i["item_id"], i["name"]) for i in images] == [
        ("i1", "1234567.jpg"), ("i1", "sub.jpg"), ("i1_dup", "1234567.jpg"),
    ]
    assert base64.b64decode(images[0]["data"]) == JPEG_BYTES
    assert images[0]["sha256"] == hashlib.sha256(JPEG_BYTES).hexdigest()


def test_build_run_bundle_carries_images_into_outbox(tmp_path):
    image_path = tmp_path / "camera_images" / "7654321.jpg"
    image_path.parent.mkdir()
    image_path.write_bytes(JPEG_BYTES)

    database = Database(tmp_path / "edge.db")
    database.initialize()
    now = utc_now()
    script = database.one("SELECT * FROM scripts LIMIT 1")
    snapshot = {"name": "流程", "steps": []}
    actual = json.dumps({"ok": True, "path": str(image_path), "filename": image_path.name})
    report_json = {"report_no": "RPT-B-1", "sn": "SN-1", "items": [{"item_id": "i1", "actual": actual}]}
    database.execute(
        "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
        ("SN-1", script["product_model"], now),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
            "operator, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("run_img_1", "SN-1", script["product_model"], script["id"], script["version"], json.dumps(snapshot),
             "ST-A", "tester", "PASS", now, now),
        )
        connection.execute(
            "INSERT INTO test_items(run_id, item_id, item_name, sequence, status, actual, details_json, prints_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("run_img_1", "i1", "抓图", 1, "PASS", actual, "[]", "[]"),
        )
        assert edge_ingest.enqueue_run(
            connection, database.path.parent, "run_img_1",
            report_no="RPT-B-1", report_status="PASS", summary={"passed": 1}, report_json=report_json,
        )
    row = database.one("SELECT payload_path FROM sync_outbox WHERE kind = 'run'")
    bundle = edge_ingest.read_bundle(database.path.parent, row["payload_path"])
    assert len(bundle["images"]) == 1
    assert base64.b64decode(bundle["images"][0]["data"]) == JPEG_BYTES
    # 打包后删掉本机原图，bundle 里仍带着完整图片可重发
    image_path.unlink()
    resent = edge_ingest.read_bundle(database.path.parent, row["payload_path"])
    assert base64.b64decode(resent["images"][0]["data"]) == JPEG_BYTES


def test_hub_ingest_serves_images_and_cleans_up(hub):
    client, db, _storage, headers, artifacts_root = hub
    payload = _run_payload()
    sent = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert sent.status_code == 200, sent.text

    detail = client.get(f"/api/reports/{REPORT_NO}")
    assert detail.status_code == 200, detail.text
    images = detail.json()["images"]
    assert len(images) == 1
    assert images[0]["item_id"] == "i_snap" and images[0]["name"] == "1234567.jpg"
    filename = images[0]["filename"]

    fetched = client.get(f"/api/reports/{REPORT_NO}/images/{filename}")
    assert fetched.status_code == 200
    assert fetched.headers["content-type"] == "image/jpeg"
    assert fetched.content == JPEG_BYTES

    # 索引外的文件（index.json 本身）与路径穿越一律 404
    assert client.get(f"/api/reports/{REPORT_NO}/images/index.json").status_code == 404
    assert client.get(f"/api/reports/{REPORT_NO}/images/..%2Findex.json").status_code == 404

    # 未登录不能拉图片
    anon = TestClient(client.app)
    assert anon.get(f"/api/reports/{REPORT_NO}/images/{filename}").status_code == 401

    # 幂等重发：不改报告哈希、不破坏已存图片
    dup = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert dup.status_code == 200 and dup.json()["duplicate"] is True
    assert client.get(f"/api/reports/{REPORT_NO}/images/{filename}").content == JPEG_BYTES

    # Hub 补传历史报告到云端时重建的 bundle 也带图片
    rebuilt = rebuild_run_bundle(db, _storage, payload["run"]["id"])
    assert len(rebuilt["images"]) == 1
    assert base64.b64decode(rebuilt["images"][0]["data"]) == JPEG_BYTES

    # 回收站里非管理员看不到图片；彻底删除后图片目录一并清理
    image_dir = next(artifacts_root.rglob("*_images"))
    assert image_dir.is_dir()
    resp = client.delete(f"/api/reports/{REPORT_NO}")
    assert resp.status_code == 200, resp.text
    client.post("/api/auth/users", json={"username": "op1", "password": "op12345678", "role": "operator", "display_name": "op"})
    assert client.post("/api/auth/login", json={"username": "op1", "password": "op12345678"}).status_code == 200
    assert client.get(f"/api/reports/{REPORT_NO}/images/{filename}").status_code == 404
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    purged = client.request("DELETE", f"/api/reports/{REPORT_NO}/purge")
    assert purged.status_code == 200, purged.text
    assert not image_dir.exists()


@pytest.mark.parametrize("mutation", ["bad_b64", "bad_ext", "bad_sha", "too_many", "too_big"])
def test_invalid_images_rejected_without_partial_files(hub, monkeypatch, mutation):
    client, db, _storage, headers, artifacts_root = hub
    payload = _run_payload()
    if mutation == "bad_b64":
        payload["images"][0]["data"] = "not@@base64"
    elif mutation == "bad_ext":
        payload["images"][0]["name"] = "evil.exe"
    elif mutation == "bad_sha":
        payload["images"][0]["sha256"] = "0" * 64
    elif mutation == "too_many":
        monkeypatch.setattr(edge_ingest, "MAX_RUN_IMAGES", 1)
        payload["images"].append(_image_entry(name="other.jpg", item_id="i2"))
    elif mutation == "too_big":
        monkeypatch.setattr(edge_ingest, "MAX_IMAGE_BYTES", 8)

    resp = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert resp.status_code == 422, resp.text
    assert db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 0
    assert not list(artifacts_root.rglob("*_images"))
