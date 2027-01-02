"""Hub 端账号权限分配：所有非账号管理权限都由管理员分配，覆盖接口裁决与前后端契约。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.features import FEATURES, ROLE_DEFAULTS, allowed
from testsystem.hub.storage import ArtifactStorage
from hub_console_helpers import login, make_hub
from hub_stats_helpers import seed_flow, seed_report

PASSWORD = "Passw0rd!x"

#: 每个可分配功能对应的接口探针：(方法, 路径, 请求体, 授权后期望状态码；None 表示只要不是 403 即可)
FEATURE_PROBES: dict[str, list[tuple[str, str, dict | None, int | None]]] = {
    "dashboard": [
        ("GET", "/api/hub/dashboard", None, 200),
        ("GET", "/api/hub/dashboard/settings", None, 200),
    ],
    "aging": [("GET", "/api/hub/stats/aging", None, 200)],
    "flash": [("GET", "/api/hub/stats/flash", None, 200)],
    "items": [("GET", "/api/hub/stats/items", None, 200), ("GET", "/api/hub/stats/sn-duration", None, 200)],
    "camera": [("GET", "/api/hub/stats/camera", None, 200)],
    "stations": [("GET", "/api/hub/stats/stations", None, 200)],
    "audit": [("GET", "/api/hub/stats/audit", None, 200), ("GET", "/api/hub/audit", None, 200)],
    "trace": [("GET", "/api/hub/sn/SN-NO-SUCH", None, None)],
    "reports": [("GET", "/api/reports", None, 200), ("GET", "/api/hub/reports", None, 200)],
    "scripts": [
        ("GET", "/api/scripts", None, 200),
        ("POST", "/api/scripts/validate", {"definition": {}}, None),
    ],
    "firmware": [("GET", "/api/firmware", None, 200), ("POST", "/api/firmware/upload", {}, None)],
    "repairs": [("GET", "/api/repairs", None, 200), ("POST", "/api/repairs", {"sn": "SN-P"}, 201)],
    "reports_trash": [
        ("GET", "/api/reports?deleted=true", None, 200),
        ("POST", "/api/reports/RPT-NOPE/restore", {}, 404),
    ],
    "terminals": [
        ("GET", "/api/hub/devices", None, 200),
        ("POST", "/api/hub/devices", {}, 422),
        ("GET", "/api/hub/enrollment", None, 200),
    ],
    "sites": [("POST", "/api/hub/sites", {"code": "SITE-P"}, None)],
    "uplink": [("GET", "/api/hub/uplink", None, 200), ("PUT", "/api/hub/uplink/config", {}, None)],
    "update": [("GET", "/api/update", None, 200), ("POST", "/api/update/github/pull", {}, None)],
    "system": [
        ("GET", "/api/hub/overview", None, 200),
        ("GET", "/api/hub/batches", None, 200),
        ("GET", "/api/hub/backup", None, 200),
        ("POST", "/api/hub/maintenance/purge", {}, 200),
        ("PUT", "/api/hub/dashboard/settings", {"daily_target": 100}, None),
    ],
}


def _request(client: TestClient, method: str, path: str, body: dict | None):
    headers = {"X-Change-Note": "Regression: test_hub_permission_assignment"} if method != "GET" else {}
    return client.request(method, path, json=body, headers=headers)


@pytest.fixture()
def hub_env(tmp_path):
    db, app = make_hub(tmp_path, uplink_autostart=False)
    admin = TestClient(app)
    login(admin)
    return db, app, admin


def test_feature_probes_cover_entire_catalog() -> None:
    """功能目录里每一个键都有探针，不允许加了权限键却漏测接口。"""
    assert set(FEATURE_PROBES) == set(FEATURES)
    assert ROLE_DEFAULTS["engineer"] and set(ROLE_DEFAULTS["engineer"]) < set(FEATURES)
    assert ROLE_DEFAULTS["operator"] and set(ROLE_DEFAULTS["operator"]) < set(ROLE_DEFAULTS["engineer"])
    assert "reports_trash" not in ROLE_DEFAULTS["engineer"]
    assert "terminals" not in ROLE_DEFAULTS["engineer"]


def test_admin_assigns_and_revokes_every_permission_immediately(hub_env) -> None:
    """工程师与操作工：清空分配后所有探针都 403；逐项单独分配后仅对应探针放行，收回立即失效。"""
    _db, app, admin = hub_env
    for username, role in (("eng_perm", "engineer"), ("op_perm", "operator")):
        assert admin.post("/api/auth/users", json={
            "username": username, "display_name": username, "role": role, "password": PASSWORD,
            "features": [],
        }).status_code == 201
        client = TestClient(app)
        login(client, username, PASSWORD)
        assert client.get("/api/auth/me").json()["user"]["features"] == []

        # 空分配：所有功能探针一律 403；登录态、改自己密码、共用下拉仍可用
        for feature, probes in FEATURE_PROBES.items():
            for method, path, body, _expected in probes:
                response = _request(client, method, path, body)
                assert response.status_code == 403, (username, feature, method, path, response.status_code)
        assert client.get("/api/auth/me").status_code == 200
        assert client.get("/api/mes/products").status_code == 200
        assert client.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": PASSWORD + "1"}).status_code == 200

        # 逐项单独分配：该功能的探针全部通过鉴权（非 403 且符合预期码）
        for feature, probes in FEATURE_PROBES.items():
            updated = admin.put(f"/api/auth/users/{username}/features", json={"features": [feature]})
            assert updated.status_code == 200 and updated.json()["features"] == [feature]
            assert client.get("/api/auth/me").json()["user"]["features"] == [feature]
            for method, path, body, expected in probes:
                response = _request(client, method, path, body)
                if expected is not None:
                    assert response.status_code == expected, (feature, method, path, response.status_code, response.text)
                else:
                    assert response.status_code != 403, (feature, method, path, response.text)

        # 全部分配给该账号后仍不能碰账号管理（即使所有功能键全给）
        all_features = list(FEATURES)
        assert admin.put(f"/api/auth/users/{username}/features", json={"features": all_features}).status_code == 200
        assert client.put(f"/api/auth/users/{username}/features", json={"features": []}).status_code == 403
        assert client.get("/api/auth/users").status_code == 403
        assert client.get("/api/hub/terminal-users").status_code == 403

        # 收回全部功能后重新全部拒绝
        assert admin.put(f"/api/auth/users/{username}/features", json={"features": []}).status_code == 200
        for feature, probes in FEATURE_PROBES.items():
            for method, path, body, _expected in probes:
                assert _request(client, method, path, body).status_code == 403


def test_cross_feature_boundaries(hub_env) -> None:
    """功能之间不能互相串权：给 A 功能不能顺手做 B 功能的事。"""
    _db, _app, admin = hub_env
    admin.post("/api/auth/users", json={
        "username": "op_cross", "display_name": "操作工", "role": "operator", "password": PASSWORD, "features": [],
    })
    client = TestClient(admin.app)
    login(client, "op_cross", PASSWORD)

    def set_features(keys: list[str]) -> None:
        assert admin.put("/api/auth/users/op_cross/features", json={"features": keys}).status_code == 200

    set_features(["reports"])
    assert client.get("/api/reports").status_code == 200
    assert client.get("/api/reports", params={"deleted": "true"}).status_code == 403
    assert client.delete("/api/reports/RPT-X").status_code == 403

    set_features(["update"])
    assert client.get("/api/update").status_code == 200
    assert client.get("/api/hub/devices").status_code == 200  # 更新页要看终端版本列表
    assert client.post("/api/hub/devices", json={"station_code": "ST-X"}).status_code == 403

    set_features(["scripts"])
    assert client.get("/api/firmware").status_code == 200  # 流程编辑器固件下拉
    assert client.post("/api/scripts/validate", json={"definition": {}}).status_code != 403
    assert client.post("/api/firmware/activate-sha", json={}).status_code == 403
    assert client.put("/api/hub/dashboard/settings", json={"daily_target": 50}).status_code == 403

    set_features(["dashboard"])
    assert client.get("/api/hub/dashboard").status_code == 200
    assert client.put("/api/hub/dashboard/settings", json={"daily_target": 50}).status_code == 403
    assert client.get("/api/hub/stats/aging").status_code == 403


def test_account_management_strictly_admin_only_and_admin_full(hub_env) -> None:
    _db, app, admin = hub_env
    admin.post("/api/auth/users", json={
        "username": "eng_all", "display_name": "全权工程师", "role": "engineer", "password": PASSWORD,
        "features": list(FEATURES),
    })
    eng = TestClient(app)
    login(eng, "eng_all", PASSWORD)

    admin_only_calls = [
        ("GET", "/api/auth/users", None),
        ("POST", "/api/auth/users", {"username": "hack", "display_name": "hack", "role": "admin", "password": PASSWORD}),
        ("PUT", "/api/auth/users/operator/features", {"features": list(FEATURES)}),
        ("PUT", "/api/auth/users/operator/enabled", {"enabled": False}),
        ("PUT", "/api/auth/users/operator/password", {"password": "newpass123"}),
        ("DELETE", "/api/auth/users/operator", None),
        ("GET", "/api/hub/terminal-users", None),
        ("POST", "/api/hub/terminal-users", {"username": "t1", "display_name": "t1", "role": "operator", "password": PASSWORD}),
        ("GET", "/api/hub/terminal-user-features", None),
    ]
    for method, path, body in admin_only_calls:
        assert _request(eng, method, path, body).status_code == 403, (method, path)
        assert _request(admin, method, path, body).status_code != 403, (method, path)

    # 管理员恒有全部功能；不能裁剪管理员功能
    me = admin.get("/api/auth/me").json()["user"]
    assert me["role"] == "admin" and set(me["features"]) == set(FEATURES)
    assert admin.put("/api/auth/users/admin/features", json={"features": ["dashboard"]}).status_code == 422


def _seed_report(db, app) -> None:
    storage = app.state.context.storage_for("")
    seed_flow(db, "flow_1", "整机测试")
    seed_report(db, "RPT-P1", "SN-P1", finished_at="2026-12-01T08:00:00.000Z")
    relative, _sha, _size = storage.save_report("RPT-P1", {"report_no": "RPT-P1", "sn": "SN-P1", "items": []})
    db.execute("UPDATE reports SET artifact_path = ? WHERE report_no = ?", (relative, "RPT-P1"))


def test_report_trash_lifecycle_assigned_by_admin(hub_env) -> None:
    db, app, admin = hub_env
    _seed_report(db, app)
    admin.post("/api/auth/users", json={
        "username": "op_trash", "display_name": "回收站专员", "role": "operator", "password": PASSWORD,
        "features": ["reports"],
    })
    op = TestClient(app)
    login(op, "op_trash", PASSWORD)

    assert op.get("/api/reports").json()["total"] == 1
    assert op.get("/api/reports", params={"deleted": "true"}).status_code == 403
    assert op.delete("/api/reports/RPT-P1").status_code == 403

    # 分配 reports_trash 后可完整走 移入回收站 → 查看/下载 → 恢复 → 再删 → 彻底删除
    admin.put("/api/auth/users/op_trash/features", json={"features": ["reports", "reports_trash"]})
    assert op.delete("/api/reports/RPT-P1").status_code == 200
    assert op.get("/api/reports").json()["total"] == 0
    assert op.get("/api/reports", params={"deleted": "true"}).json()["total"] == 1
    assert op.get("/api/reports/RPT-P1").status_code == 200
    assert op.get("/api/reports/RPT-P1/download").status_code == 200
    assert op.get("/api/hub/reports/RPT-P1/download").status_code == 200
    assert op.post("/api/reports/RPT-P1/restore").status_code == 200
    assert op.get("/api/reports").json()["total"] == 1
    assert op.delete("/api/reports/RPT-P1").status_code == 200
    assert op.delete("/api/reports/RPT-P1/purge").status_code == 200

    # 收回权限后立即回到拒绝状态
    admin.put("/api/auth/users/op_trash/features", json={"features": ["reports"]})
    assert op.get("/api/reports", params={"deleted": "true"}).status_code == 403
    assert op.delete("/api/reports/RPT-P1").status_code == 403


def test_unassigned_write_endpoints_fail_closed_and_allowed_helper() -> None:
    user = {"role": "operator", "features": ["reports"]}
    assert allowed(user, "GET", "/api/reports")
    assert not allowed(user, "DELETE", "/api/reports/RPT-1")
    assert allowed({"role": "operator", "features": []}, "GET", "/api/mes/products")
    # 未列入规则的新写接口默认仅管理员，新增接口忘了加规则也不会暴露
    assert not allowed(user, "POST", "/api/brand-new-admin-endpoint")
    assert not allowed(user, "PUT", "/api/brand-new-admin-endpoint/1")
    assert allowed({"role": "admin", "features": []}, "POST", "/api/brand-new-admin-endpoint")


def test_cloud_sites_assignment_and_readonly_preserved(tmp_path) -> None:
    db = HubDatabase(tmp_path / "cloud.db")
    app = create_app(
        db,
        storage=ArtifactStorage(tmp_path / "art"),
        role="cloud",
        sites_dir=tmp_path / "sites",
        discovery_port=0,
        uplink_autostart=False,
    )
    admin = TestClient(app)
    with admin:
        login(admin)
        admin.post("/api/auth/users", json={
            "username": "cloud_eng", "display_name": "云端工程师", "role": "engineer", "password": PASSWORD,
        })
        eng = TestClient(app)
        login(eng, "cloud_eng", PASSWORD)
        assert eng.post("/api/hub/sites", json={"code": "SH", "name": "上海"}).status_code == 403
        current = eng.get("/api/auth/me").json()["user"]["features"]
        assert admin.put("/api/auth/users/cloud_eng/features", json={"features": current + ["sites", "scripts"]}).status_code == 200
        created = eng.post("/api/hub/sites", json={"code": "SH", "name": "上海"})
        assert created.status_code == 201, created.text
        # 云端主数据只读约束仍然优先：即使分配了 scripts，也不能在云端写流程
        assert eng.post("/api/scripts", headers={"X-Change-Note": "Regression"}, json={"definition": {}}).status_code == 403
        assert eng.get("/api/auth/users").status_code == 403


def test_frontend_hub_routes_and_feature_catalog_stay_in_sync() -> None:
    """前端 hub/router.ts 的每个导航项都必须绑定 FEATURES 里的功能键（或明确的 adminOnly）。"""
    root = Path(__file__).resolve().parents[1]
    text = (root / "src" / "testsystem" / "frontend" / "src" / "hub" / "router.ts").read_text(encoding="utf-8")
    block = text.split("export const navItems")[1].split("\n];")[0]
    entries = re.findall(r'\{ path: "[^"]+".*?\}', block)
    # 24 项：脚本库/工站部署/机器文件库并入后新增 deploy、exports、machine-files 三个导航
    assert len(entries) == 24
    names = []
    for entry in entries:
        name = re.search(r'name: "([^"]+)"', entry).group(1)
        feature = re.search(r'feature: "([^"]*)"', entry).group(1)
        admin_only = "adminOnly: true" in entry
        names.append(name)
        if admin_only:
            assert name == "users" and feature == "", f"{name} 不应设为仅管理员：只有账号权限固定仅管理员"
        else:
            assert feature in FEATURES, f"{name} 绑定的功能键 {feature!r} 不在 Hub FEATURES 目录里"
    assert "users" in names
