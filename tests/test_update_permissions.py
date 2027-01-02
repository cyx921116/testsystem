"""P4 自助更新权限回归：update 功能键的目录/角色默认/存量迁移/接口粒度。

- 目录与角色默认：FEATURES 含 update；operator/engineer 角色默认都有 update；
- 存量迁移：显式功能列表缺 update 的操作员/工程师账号，initialize 时补上；
- 接口粒度：status/check/install 对 update 持有者开放，upload/leftovers 仍仅管理员。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


@pytest.fixture()
def terminal(tmp_path, monkeypatch):
    database = Database(tmp_path / "update-perm.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client, database


def _login(client: TestClient, username: str, password: str) -> None:
    assert client.post("/api/auth/login", json={"username": username, "password": password}).status_code == 200


def test_feature_catalog_includes_update(terminal) -> None:
    client, database = terminal
    features = client.get("/api/auth/features").json()
    assert any(item["key"] == "update" for item in features["features"])
    # 角色默认：登录默认 operator 账号能拿到 update（features 为 NULL 走角色默认），即默认生效
    _login(client, "operator", "operator123")
    me = client.get("/api/auth/me").json()["user"]
    assert "update" in (me.get("features") or [])
    assert database is not None


def test_operator_self_update_status_allowed_upload_forbidden(terminal) -> None:
    client, _database = terminal
    _login(client, "operator", "operator123")
    status = client.get("/api/update/status")
    assert status.status_code == 200, status.text
    check = client.post("/api/update/check")
    assert check.status_code in (200, 409, 502), check.text  # 无 Hub 时允许业务失败，但不是 403
    upload = client.post(
        "/api/update/upload",
        files={"file": ("pkg.zip", b"x", "application/zip")},
        data={"version": "9.9.9", "platform": "windows-x64"},
    )
    assert upload.status_code == 403
    leftovers = client.delete("/api/update/leftovers")
    assert leftovers.status_code == 403


def test_stored_features_without_update_are_migrated(terminal) -> None:
    client, database = terminal
    # 建一个带显式功能列表（缺 update）的操作员账号
    created = client.post(
        "/api/auth/users",
        json={"username": "op2", "password": "op212345", "display_name": "操作工2", "role": "operator",
              "features": ["production", "reports", "aging"]},
    )
    assert created.status_code in (200, 201), created.text
    _login(client, "op2", "op212345")
    assert client.get("/api/update/status").status_code == 403

    # 再跑一次初始化迁移：存量显式列表补 update
    database.initialize()

    _login(client, "op2", "op212345")
    assert client.get("/api/update/status").status_code == 200
    stored = json.loads(database.one("SELECT features FROM users WHERE username = 'op2'")["features"])
    assert "update" in stored
