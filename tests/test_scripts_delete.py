from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


@pytest.fixture()
def scripts_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "scripts.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    yield database


def login(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text


def make_script(client: TestClient, name: str) -> dict:
    definition = {
        "schema_version": 1,
        "name": name,
        "product_model": "DEMO",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "示例项", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "set", "variable": "v", "value": "1"}],
        }],
    }
    saved = client.post("/api/scripts", json={"definition": definition})
    assert saved.status_code == 201, saved.text
    return saved.json()


def test_delete_script_removes_from_library(scripts_env):
    client = TestClient(app_module.app)
    login(client)
    created = make_script(client, "要删的流程")
    assert any(script["name"] == "要删的流程" for script in client.get("/api/scripts").json())

    deleted = client.delete(f"/api/scripts/{created['id']}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["ok"] is True
    assert all(script["name"] != "要删的流程" for script in client.get("/api/scripts").json())
    # 已删除的流程对更新/停用/再删除都不可见
    assert client.put(f"/api/scripts/{created['id']}", json={"definition": {
        "schema_version": 1, "name": "x", "product_model": "DEMO", "variables": {}, "steps": [],
    }}).status_code == 404
    assert client.post(f"/api/scripts/{created['id']}/disable").status_code == 404
    assert client.delete(f"/api/scripts/{created['id']}").status_code == 404


def test_disable_script_still_listed(scripts_env):
    client = TestClient(app_module.app)
    login(client)
    created = make_script(client, "停用示例")
    disabled = client.post(f"/api/scripts/{created['id']}/disable")
    assert disabled.status_code == 200, disabled.text
    scripts = client.get("/api/scripts").json()
    entry = next(script for script in scripts if script["id"] == created["id"])
    assert entry["enabled"] is False  # 停用的还在库里（可重新启用），只有删除的才消失


def test_delete_script_blocked_by_running_aging(scripts_env):
    """进行中的老化任务引用流程时删除被 409；停止（状态改掉）后可删。"""
    database = scripts_env
    client = TestClient(app_module.app)
    login(client)
    created = make_script(client, "老化占用的流程")
    now = "2026-12-08T00:00:00+00:00"
    database.execute(
        "INSERT INTO aging_jobs(id, name, product_model, script_id, script_version, script_name, steps_json, "
        "variables_json, config_json, operator, created_at) VALUES ('job-1', '老化任务A', 'DEMO', ?, 1, ?, '[]', '{}', '{}', 'op', ?)",
        (created["id"], "老化占用的流程", now),
    )
    database.execute(
        "INSERT INTO aging_channels(job_id, channel_no, sn, comm_json, script_id, script_name, script_version, "
        "flow_json, status, cycle_count, pass_count, fail_count) VALUES ('job-1', 1, '', '{}', ?, ?, 1, '', 'RUNNING', 0, 0, 0)",
        (created["id"], "老化占用的流程"),
    )
    blocked = client.delete(f"/api/scripts/{created['id']}")
    assert blocked.status_code == 409
    assert "老化任务A" in blocked.json()["detail"]

    database.execute("UPDATE aging_channels SET status = 'IDLE' WHERE job_id = 'job-1'")
    ok = client.delete(f"/api/scripts/{created['id']}")
    assert ok.status_code == 200 and ok.json()["ok"] is True


def test_deleted_script_column_migration(tmp_path):
    """旧库（没有 deleted_at 列）初始化后自动补列，删除功能可用。"""
    old = tmp_path / "old.db"
    connection = sqlite3.connect(old)
    connection.execute(
        "CREATE TABLE scripts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, product_model TEXT NOT NULL,"
        " version INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, definition_json TEXT NOT NULL,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO scripts(name, product_model, definition_json, created_at, updated_at) VALUES ('旧流程', 'X', '{}', 't', 't')"
    )
    connection.commit()
    connection.close()

    database = Database(old)
    database.initialize()
    columns = {row["name"] for row in database.all("PRAGMA table_info(scripts)")}
    assert "deleted_at" in columns
    row = database.one("SELECT deleted_at FROM scripts")
    assert row["deleted_at"] is None
