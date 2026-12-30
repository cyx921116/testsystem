"""操作台写入必须先记录人工说明。测试客户端在本文件不携带默认变更说明。"""
import json
from contextlib import nullcontext
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from hub_console_helpers import login, make_hub


@pytest.fixture(params=["terminal", "hub"])
def station(request, tmp_path, monkeypatch):
    if request.param == "hub":
        db, app = make_hub(tmp_path, uplink_autostart=False)
        table = "console_audit"
    else:
        monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
        app = app_module.app
        db = Database(tmp_path / "terminal.db")
        db.initialize()
        for obj, key in [(app_module, "database"), (app_module.auth_service, "db"), (app_module.executor, "db")]:
            monkeypatch.setattr(obj, key, db)
        table = "audit_logs"
    instance = TestClient(app)
    with (instance if request.param == "hub" else nullcontext(instance)) as client:
        login(client)
        client.headers.pop("X-Change-Note", None)
        yield db, table, client


def test_note_required_before_each_write(station):
    db, table, c = station
    paths = [("POST", "/api/scripts"), ("PUT", "/api/scripts/1"), ("POST", "/api/scripts/1/move"),
             ("POST", "/api/firmware/upload"), ("POST", "/api/firmware/foo/activate")]
    paths.append(("POST", "/api/scripts/1/publish" if table == "console_audit" else "/api/firmware"))
    for method, url in paths:
        for note in [None, "%20%09", "a" * 501, "%FF", "%ZZ", "!!!", "test%00"]:
            res = c.request(method, url, headers={} if note is None else {"X-Change-Note": note}, json={})
            assert res.status_code == 422 and "变更说明" in res.text, (url, res.text)
    assert "变更说明" not in c.post("/api/scripts/validate", json={}).text


def test_note_is_durable_and_audit_failure_blocks_write(station):
    db, table, c = station
    note = "工单 513，更新工站初检固件"
    headers = {"X-Change-Note": quote(note)}
    args = {"params": {"name": "release.bin", "version": "1", "component": "主控", "product_model": "DEMO-100"},
            "content": b"pilot-version", "headers": headers}
    db.execute(f"CREATE TRIGGER fail_note BEFORE INSERT ON {table} WHEN NEW.action='登记变更说明' "
               "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END")
    assert c.post("/api/firmware/upload", **args).status_code == 503
    db.execute("DROP TRIGGER fail_note")
    assert not any(r["name"] == "release.bin" for r in c.get("/api/firmware").json())
    res = c.post("/api/firmware/upload", **args)
    assert res.status_code == 201, res.text
    rows = db.all(f"SELECT * FROM {table} WHERE detail_json LIKE ?", (f"%{note}%",))
    assert len(rows) == 2
    assert all(r["username"] == "admin" and r["success"] for r in rows)
    assert any("release.bin" in r["target"] for r in rows)
    registration, outcome = sorted(rows, key=lambda row: row["id"])
    assert registration["action"] == "登记变更说明"
    assert json.loads(outcome["detail_json"])["change_id"] == registration["id"]


def test_stale_flow_edit_and_publish_are_rejected(station):
    db, table, c = station
    c.headers["X-Change-Note"] = "Test version race"
    definition = {"schema_version": 1, "name": "Control", "product_model": "DEMO-100", "steps": [
        {"id": "s1", "name": "Self test", "protocol": "simulator", "timeout_ms": 5000,
         "actions": [{"type": "assert", "actual": "1", "operator": "equals", "expected": "1"}]}
    ]}
    result = c.post("/api/scripts", json={"definition": definition})
    assert result.status_code == 201, result.text
    first = result.json()
    path = "/api/scripts/" + str(first["id"])
    body = {"definition": {**definition, "name": "New"}, "expected_version": first["version"]}
    if table == "console_audit":
        body["expected_draft_at"] = first["draft"]["saved_at"]
    result = c.put(path, json=body)
    assert result.status_code == 200, result.text
    assert c.put(path, json={**body, "definition": definition}).status_code == 409
    assert c.post(path + "/move", json={"product_model": "DEMO-100", "expected_version": 99}).status_code == 409
    if table == "console_audit":
        stale = {"expected_draft_at": body["expected_draft_at"]}
        assert c.post(path + "/draft/discard", params=stale).status_code == 409
        assert c.post(path + "/move", json={**stale, "product_model": "DEMO-100"}).status_code == 409
        assert c.post(path + "/publish", params={"expected_draft_at": body["expected_draft_at"]}).status_code == 409
        assert c.put(path, json={**body, "expected_draft_at": ""}).status_code == 409
    assert c.get(path).json()["definition"]["name"] == "New"
