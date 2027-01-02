from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "auth-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.auth_service._login_hints = None  # 登录页提示的缓存不跨测试
    return database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def test_authentication_and_role_permissions(isolated_api: Database) -> None:
    anonymous = TestClient(app_module.app)
    assert anonymous.get("/api/scripts").status_code == 401
    anonymous.cookies.set("pilot_session", "malformed.token")
    assert anonymous.get("/api/scripts").status_code == 401

    operator = TestClient(app_module.app)
    assert operator.post("/api/auth/login", json={"username": "operator", "password": "wrong"}).status_code == 401
    login(operator, "operator", "operator123")
    assert operator.get("/api/auth/me").json()["user"]["role"] == "operator"
    assert operator.get("/api/scripts").status_code == 200
    assert operator.get("/api/protocols").status_code == 403
    assert operator.get("/api/auth/users").status_code == 403
    assert operator.post("/api/scripts/validate", json={"definition": {}}).status_code == 403
    assert operator.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "other", "sn_pattern": ".*", "auto_upload": False,
    }).status_code == 403

    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    assert admin.get("/api/protocols").status_code == 200
    assert admin.get("/api/auth/users").status_code == 200
    created = admin.post("/api/auth/users", json={
        "username": "line_operator",
        "display_name": "产线操作员",
        "role": "operator",
        "password": "linepass123",
    })
    assert created.status_code == 201, created.text
    assert created.json()["role"] == "operator"
    assert admin.post("/api/auth/users", json={
        "username": "line_operator",
        "display_name": "重复用户",
        "role": "operator",
        "password": "linepass123",
    }).status_code == 409
    assert admin.put("/api/auth/users/line_operator/enabled", json={"enabled": False}).status_code == 200
    disabled = TestClient(app_module.app)
    login_response = disabled.post("/api/auth/login", json={"username": "line_operator", "password": "linepass123"})
    assert login_response.status_code == 401


def test_api_docs_require_login(isolated_api: Database) -> None:
    """交互式接口文档和 OpenAPI 清单不在 /api 下，但会公开全部接口结构：未登录 401，登录后可看。"""
    anonymous = TestClient(app_module.app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = anonymous.get(path)
        assert response.status_code == 401, path
        assert response.json()["detail"] == "登录后才能查看接口文档"
    # 页面本身和健康检查不受影响
    assert anonymous.get("/").status_code == 200
    assert anonymous.get("/api/health").status_code == 200
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/api/scripts" in schema["paths"]


def test_operator_can_complete_test_but_cannot_upload(isolated_api: Database) -> None:
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    scripts = client.get("/api/scripts").json()
    script_id = scripts[0]["id"]
    sn = "SN-AUTH-0001"
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200, scan.text
    assert scan.json()["can_start"] is True

    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id, "operator": "spoofed"})
    assert started.status_code == 201, started.text
    run = started.json()
    assert run["operator"] == "operator"
    for _ in range(100):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "PASS", run
    assert all(item["status"] == "PASS" for item in run["items"])

    report = client.get(f"/api/reports/{run['report_id']}")
    assert report.status_code == 200
    assert report.json()["sn"] == sn
    assert client.post(f"/api/reports/{run['report_id']}/upload").status_code == 403


def test_engineer_role_and_feature_assignment(isolated_api: Database) -> None:
    """工程师角色：默认功能生效；管理员分配/收回功能立即生效，无需重新登录。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")

    catalog = admin.get("/api/auth/features").json()
    assert {item["key"] for item in catalog["features"]} >= {"production", "scripts", "mes", "reports", "aging"}
    # 操作工与工程师的默认功能都含老化测试（产线执行类功能）与自助软件更新（生产空闲时可自更）
    assert catalog["role_defaults"]["operator"] == ["production", "reports", "aging", "update"]

    created = admin.post("/api/auth/users", json={
        "username": "eng1",
        "display_name": "工艺工程师",
        "role": "engineer",
        "password": "engineer123",
    })
    assert created.status_code == 201, created.text
    assert set(created.json()["features"]) == {
        "production", "reports", "aging", "scripts", "protocols", "manual", "firmware", "flash", "sync", "update",
    }

    engineer = TestClient(app_module.app)
    login(engineer, "eng1", "engineer123")
    assert engineer.get("/api/auth/me").json()["user"]["role"] == "engineer"
    # 默认功能内：流程编排可用；默认功能外：MES 集成、账号管理不可用
    assert engineer.post("/api/scripts/validate", json={"definition": {}}).status_code != 403
    assert engineer.get("/api/mes/config").status_code == 403
    assert engineer.get("/api/auth/users").status_code == 403
    assert engineer.put("/api/auth/users/operator/features", json={"features": []}).status_code == 403

    # 管理员收回 scripts、授予 mes：同一会话立即生效
    updated = admin.put("/api/auth/users/eng1/features", json={"features": ["production", "mes"]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["features"] == ["production", "mes"]
    assert engineer.post("/api/scripts/validate", json={"definition": {}}).status_code == 403
    assert engineer.get("/api/mes/config").status_code == 200
    assert engineer.post("/api/test-runs/scan", json={"sn": "SN-ENG-1", "script_id": 1}).status_code != 403

    # 非法分配：未知功能键 422；管理员无需分配 422
    assert admin.put("/api/auth/users/eng1/features", json={"features": ["nonsense"]}).status_code == 422
    assert admin.put("/api/auth/users/admin/features", json={"features": ["production"]}).status_code == 422


def test_concurrent_disable_cannot_remove_last_admin(isolated_api: Database) -> None:
    """两个管理员并发互停：检查与更新在同一写事务里复核，最后一个管理员不会被停掉（审阅 B3）。

    以前检查（读到 count=2）与更新不在同一事务：并发提交的两个请求都通过检查，
    实测可用管理员归零——无人可登录，只能改库或恢复备份。
    """
    import threading

    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    created = admin.post("/api/auth/users", json={
        "username": "admin_b", "display_name": "二号管理员", "role": "admin", "password": "admin-b-12345",
    })
    assert created.status_code == 201, created.text
    # 现在只有两个可用管理员：admin 与 admin_b，并发互停
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def disable(target: str, operator: str) -> None:
        barrier.wait()
        try:
            app_module.auth_service.set_enabled(target, False, operator)
            results[target] = "已停用"
        except Exception as exc:
            results[target] = str(getattr(exc, "detail", None) or exc)

    threads = [
        threading.Thread(target=disable, args=("admin", "admin_b")),
        threading.Thread(target=disable, args=("admin_b", "admin")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results.values()) == ["已停用", "至少需要保留一个可用的管理员账号"], results
    enabled = isolated_api.one("SELECT COUNT(*) AS count FROM users WHERE role = 'admin' AND enabled = 1")["count"]
    assert enabled >= 1, "可用管理员不能归零"


def test_create_user_with_custom_features(isolated_api: Database) -> None:
    """创建账号时显式指定功能（含空列表）按分配值生效，而非角色默认。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    created = admin.post("/api/auth/users", json={
        "username": "op_reports",
        "display_name": "报告专员",
        "role": "operator",
        "password": "operator123",
        "features": ["reports"],
    })
    assert created.status_code == 201, created.text
    assert created.json()["features"] == ["reports"]

    client = TestClient(app_module.app)
    login(client, "op_reports", "operator123")
    assert client.get("/api/reports").status_code == 200
    assert client.post("/api/test-runs/scan", json={"sn": "SN-CUSTOM-1", "script_id": 1}).status_code == 403


def test_users_table_migration_from_legacy_schema(tmp_path) -> None:
    """老库（角色 CHECK 仅 admin/operator、无 features 列）启动时自动重建升级。"""
    import sqlite3

    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE users (
            username TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'operator')),
            password_salt TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            session_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO users VALUES ('admin', '管理员', 'admin', 'aa', 'bb', 1, 1, '2026-01-01', '2026-01-01');
        """
    )
    connection.close()

    database = Database(path)
    database.initialize()
    row = database.one("SELECT role, features FROM users WHERE username = 'admin'")
    assert row["role"] == "admin" and row["features"] is None
    # 新 CHECK 约束允许 engineer 角色写入
    database.execute(
        "INSERT INTO users(username, display_name, role, password_salt, password_hash, enabled, "
        "session_version, created_at, updated_at) VALUES ('eng', '工程师', 'engineer', 'aa', 'bb', 1, 1, '2026-01-01', '2026-01-01')"
    )
    assert database.one("SELECT role FROM users WHERE username = 'eng'")["role"] == "engineer"


def test_password_change_reissues_valid_session(isolated_api: Database) -> None:
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    old_cookie = client.cookies.get("pilot_session")
    changed = client.post("/api/auth/password", json={"current_password": "operator123", "new_password": "newpass123"})
    assert changed.status_code == 200, changed.text
    assert client.get("/api/auth/me").status_code == 200

    old_session = TestClient(app_module.app)
    old_session.cookies.set("pilot_session", old_cookie)
    assert old_session.get("/api/auth/me").status_code == 401


def test_service_restart_invalidates_all_sessions(isolated_api: Database) -> None:
    """服务重启（重新执行初始化）会轮换会话签名密钥，此前签发的登录 Cookie 全部失效。"""
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    assert client.get("/api/auth/me").status_code == 200

    # 模拟服务重启：启动流程会重新执行 AuthService.initialize()
    app_module.auth_service.initialize()

    # 旧 Cookie 签名与新密钥不匹配，必须重新登录
    assert client.get("/api/auth/me").status_code == 401
    # 重新登录后签发的新 Cookie 正常工作
    login(client, "admin", "admin123")
    assert client.get("/api/auth/me").status_code == 200


def test_delete_account_rules_and_audit(isolated_api: Database) -> None:
    """删除账号：只能删已停用的，内置默认账号只能停用，仅管理员可删；操作日志记“删除账号”。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    for username, role in (("leaver", "engineer"), ("spare_admin", "admin")):
        created = admin.post("/api/auth/users", json={
            "username": username, "display_name": username, "role": role, "password": "account-pw-123",
        })
        assert created.status_code == 201, created.text
        assert created.json()["deletable"] is False

    # 启用中的账号不能删（包括自己），不存在的 404
    assert admin.delete("/api/auth/users/leaver").json()["detail"] == "启用中的账号不能删除，请先停用"
    assert admin.delete("/api/auth/users/admin").status_code == 422
    assert admin.delete("/api/auth/users/nobody").status_code == 404

    assert admin.put("/api/auth/users/leaver/enabled", json={"enabled": False}).json()["deletable"] is True
    # 非管理员不能删
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.delete("/api/auth/users/leaver").status_code == 403

    deleted = admin.delete("/api/auth/users/leaver")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"message": "账号已删除", "username": "leaver"}
    assert [user["username"] for user in admin.get("/api/auth/users").json() if user["username"] == "leaver"] == []
    assert isolated_api.one("SELECT COUNT(*) AS count FROM users WHERE username = 'leaver'")["count"] == 0
    # 删除后登不上，重复删除 404
    assert TestClient(app_module.app).post(
        "/api/auth/login", json={"username": "leaver", "password": "account-pw-123"},
    ).status_code == 401
    assert admin.delete("/api/auth/users/leaver").status_code == 404

    # 删掉一个已停用的管理员不影响“至少保留一个可用管理员”
    assert admin.put("/api/auth/users/spare_admin/enabled", json={"enabled": False}).status_code == 200
    assert admin.delete("/api/auth/users/spare_admin").status_code == 200
    assert admin.get("/api/auth/me").status_code == 200
    enabled_admins = isolated_api.one("SELECT COUNT(*) AS count FROM users WHERE role = 'admin' AND enabled = 1")["count"]
    assert enabled_admins == 1

    # 内置默认账号即使停用也不能删：缺失时下次启动会按初始密码重建
    disabled_default = admin.put("/api/auth/users/operator/enabled", json={"enabled": False})
    assert disabled_default.status_code == 200
    assert disabled_default.json()["deletable"] is False
    refused = admin.delete("/api/auth/users/operator")
    assert refused.status_code == 422
    assert refused.json()["detail"] == "内置默认账号不能删除，只能停用"

    logs = admin.get("/api/audit-logs?limit=200").json()["items"]
    assert [item["target"] for item in logs if item["action"] == "删除账号" and item["success"]] == ["spare_admin", "leaver"]
    # 认证路由是 include_router 挂进来的：操作名要按路由模板解析，不能落成原始路径
    assert {item["action"] for item in logs if item["target"] == "leaver"} >= {"创建账号", "启用/停用账号", "删除账号"}


def test_recreated_account_does_not_revive_old_cookie(isolated_api: Database) -> None:
    """停用 → 删除 → 同名重建：停用前签发的旧 Cookie 不能借着新账号重新生效。

    新账号的会话版本号接着被删账号往下数；从 1 重新开始的话，旧 Cookie 里的版本号恰好对得上。
    """
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    created = admin.post("/api/auth/users", json={
        "username": "leaver", "display_name": "离职员工", "role": "engineer", "password": "leaver12345",
    })
    assert created.status_code == 201, created.text

    leaver = TestClient(app_module.app)
    login(leaver, "leaver", "leaver12345")
    stale = TestClient(app_module.app)
    stale.cookies.set("pilot_session", leaver.cookies.get("pilot_session"))
    assert stale.get("/api/auth/me").status_code == 200

    assert admin.put("/api/auth/users/leaver/enabled", json={"enabled": False}).status_code == 200
    assert stale.get("/api/auth/me").status_code == 401
    assert admin.delete("/api/auth/users/leaver").status_code == 200
    rebuilt = admin.post("/api/auth/users", json={
        "username": "leaver", "display_name": "新员工", "role": "operator", "password": "newpass12345",
    })
    assert rebuilt.status_code == 201, rebuilt.text

    assert stale.get("/api/auth/me").status_code == 401
    newcomer = TestClient(app_module.app)
    login(newcomer, "leaver", "newpass12345")
    assert newcomer.get("/api/auth/me").json()["user"]["display_name"] == "新员工"
    # 重建记录用掉即清；新账号的版本号比被删账号用过的大，从没用过的用户名仍从版本 1 开始
    version = isolated_api.one("SELECT session_version FROM users WHERE username = 'leaver'")["session_version"]
    assert version == 3
    assert isolated_api.setting("auth_deleted_sessions") == {}
    other = admin.post("/api/auth/users", json={
        "username": "fresh", "display_name": "新账号", "role": "operator", "password": "freshpass123",
    })
    assert other.status_code == 201, other.text
    assert isolated_api.one("SELECT session_version FROM users WHERE username = 'fresh'")["session_version"] == 1


def test_login_hints_only_while_default_password(isolated_api: Database, monkeypatch) -> None:
    """显式开启 login_hints 时，提示只在默认账号还用初始密码时出现；改密后消失。仍用初始密码登录的响应带提醒标记。"""
    monkeypatch.setattr("testsystem.auth.login_hints_enabled", lambda environ=None: True)
    app_module.auth_service._login_hints = None  # 上一个测试可能留有缓存
    anonymous = TestClient(app_module.app)
    hints = anonymous.get("/api/auth/login-hints")
    assert hints.status_code == 200, hints.text
    payload = hints.json()
    assert payload["quick_fill"] is True
    assert [item["username"] for item in payload["accounts"]] == ["admin", "operator"]
    assert payload["accounts"][0] == {
        "username": "admin", "display_name": "系统管理员", "role": "admin", "password": "admin123",
    }

    response = anonymous.post("/api/auth/login", json={"username": "operator", "password": "operator123"})
    assert response.status_code == 200, response.text
    assert response.json()["user"]["default_password"] is True

    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    assert admin.put("/api/auth/users/operator/password", json={"password": "newpass123"}).status_code == 200
    payload = anonymous.get("/api/auth/login-hints").json()
    assert payload["quick_fill"] is True
    assert [item["username"] for item in payload["accounts"]] == ["admin"]

    # 改过密码的账号：登录响应不再带提醒标记
    changed = TestClient(app_module.app)
    response = changed.post("/api/auth/login", json={"username": "operator", "password": "newpass123"})
    assert response.status_code == 200, response.text
    assert "default_password" not in response.json()["user"]

    # 所有默认账号都改过密码：不再提示
    assert admin.put("/api/auth/users/admin/password", json={"password": "admin-new-pass"}).status_code == 200
    assert anonymous.get("/api/auth/login-hints").json() == {"quick_fill": False, "accounts": []}



def test_terminal_and_hub_same_browser_cookies_do_not_kick_each_other(tmp_path, monkeypatch):
    """模拟同一浏览器同时开 127.0.0.1:8000（终端）与 127.0.0.1:8100（Hub）共享 Cookie 罐：登录/登出互不影响。"""
    from testsystem.auth import AuthService
    from testsystem.hub.app import create_app as create_hub_app
    from testsystem.hub.database import HubDatabase
    from testsystem.hub.storage import ArtifactStorage

    term_db = Database(tmp_path / "term.db")
    term_db.initialize()
    monkeypatch.setattr(app_module, "database", term_db)
    monkeypatch.setattr(app_module.auth_service, "db", term_db)
    monkeypatch.setattr(app_module.auth_service, "cookie_name", "pilot_session")
    app_module.auth_service._login_hints = None

    hub_db = HubDatabase(tmp_path / "hub.db")
    hub_db.initialize()
    hub_app = create_hub_app(
        hub_db, storage=ArtifactStorage(tmp_path / "artifacts"), uplink_autostart=False, discovery_port=0,
    )

    t_client = TestClient(app_module.app, base_url="http://127.0.0.1:8000")
    h_client = TestClient(hub_app, base_url="http://127.0.0.1:8100")
    jar: dict[str, str] = {}

    def browser_call(client: TestClient, method: str, url: str, **kw):
        # 浏览器规则：Cookie 按域名匹配、忽略端口——同一个 127.0.0.1 下的两个端口拿到完全相同的 Cookie 集
        client.cookies.clear()
        for k, v in jar.items():
            client.cookies.set(k, v, domain="127.0.0.1", path="/")
        resp = client.request(method, url, **kw)
        jar.clear()
        for k, v in client.cookies.items():
            jar[k] = v
        return resp

    r = browser_call(t_client, "POST", "/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    assert "pilot_session" in jar
    assert browser_call(t_client, "GET", "/api/auth/me").status_code == 200

    r = browser_call(h_client, "POST", "/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    assert "pilot_hub_session" in jar and "pilot_session" in jar

    assert browser_call(h_client, "GET", "/api/auth/me").status_code == 200
    assert browser_call(t_client, "GET", "/api/auth/me").status_code == 200, "Hub 登录后终端会话被顶掉"

    r = browser_call(t_client, "POST", "/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200
    assert browser_call(h_client, "GET", "/api/auth/me").status_code == 200, "终端登录后 Hub 会话被顶掉"

    r = browser_call(h_client, "POST", "/api/auth/logout")
    assert r.status_code == 200
    assert browser_call(h_client, "GET", "/api/auth/me").status_code == 401
    assert browser_call(t_client, "GET", "/api/auth/me").status_code == 200, "Hub 登出把终端也踢下线了"

    assert AuthService(term_db).cookie_name == "pilot_session"
