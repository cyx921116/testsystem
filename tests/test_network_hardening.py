"""联网部署加固：登录页初始账号提示可配置关闭、服务器目录浏览仅管理员。

对应场景：服务部署到跨网段/非可信网络（配合 HTTPS 远程访问）时——
- ``/api/auth/login-hints`` 是免登录接口，缺省返回空列表（不回初始密码明文）；只有显式
  ``security.login_hints = true`` 或 ``TESTSYSTEM_LOGIN_HINTS=true`` 才返回仍在用初始密码的账号提示；
- ``/api/local-files`` 能枚举服务器任意目录的文件名和大小，收紧为仅管理员（与端点注释一致）。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def api(tmp_path, monkeypatch):
    database = Database(tmp_path / "network-hardening-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.auth_service._login_hints = None  # 清提示缓存，防跨测试污染
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    app_module.auth_service._login_hints = None


def test_login_hints_env_switch(api: TestClient, monkeypatch) -> None:
    """默认关（未登录浏览器拿不到初始密码明文）；TESTSYSTEM_LOGIN_HINTS=true 开启，false 再关。"""
    import testsystem.config as cfg_module

    monkeypatch.setattr(cfg_module, "_ACTIVE", None)
    monkeypatch.delenv("TESTSYSTEM_LOGIN_HINTS", raising=False)
    app_module.auth_service._login_hints = None
    stranger = TestClient(app_module.app)
    assert stranger.get("/api/auth/login-hints").json() == {"quick_fill": False, "accounts": []}

    monkeypatch.setenv("TESTSYSTEM_LOGIN_HINTS", "true")
    app_module.auth_service._login_hints = None
    hints = stranger.get("/api/auth/login-hints")
    assert hints.status_code == 200
    assert hints.json()["quick_fill"] is True
    assert {item["username"] for item in hints.json()["accounts"]} == {"admin", "operator"}

    monkeypatch.setenv("TESTSYSTEM_LOGIN_HINTS", "false")
    app_module.auth_service._login_hints = None  # 配置变了，缓存要作废
    stranger = TestClient(app_module.app)  # 未登录的浏览器也能调这个免登录接口
    assert stranger.get("/api/auth/login-hints").json() == {"quick_fill": False, "accounts": []}

    monkeypatch.setenv("TESTSYSTEM_LOGIN_HINTS", "true")
    app_module.auth_service._login_hints = None
    assert stranger.get("/api/auth/login-hints").json()["quick_fill"] is True


def test_local_files_admin_only(api: TestClient) -> None:
    """目录浏览端点仅管理员：默认 engineer 角色四个功能都有，被拒只能是管理员限定本身。"""
    created = api.post("/api/auth/users", json={
        "username": "eng1", "display_name": "工艺工程师", "role": "engineer", "password": "engineer123",
    })
    assert created.status_code == 201, created.text

    engineer = TestClient(app_module.app)
    login(engineer, "eng1", "engineer123")
    assert engineer.get("/api/local-files").status_code == 403
    assert engineer.get("/api/local-files", params={"path": "D:/"}).status_code == 403

    assert api.get("/api/local-files").status_code == 200
