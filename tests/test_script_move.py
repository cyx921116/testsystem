"""测试流程移动到其他产品 / 工站：终端本地接口与主服务端控制台接口（含下发到终端）。"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from hub_console_helpers import device_headers, handshake, login, make_device, make_hub
from testsystem.compiler import DEFAULT_SCRIPT
from testsystem.database import Database


def _definition(name: str, product: str, station: str) -> dict:
    doc = copy.deepcopy(DEFAULT_SCRIPT)
    doc["name"] = name
    doc["product_model"] = product
    doc["station_code"] = station
    return doc


@pytest.fixture()
def terminal(tmp_path, monkeypatch):
    database = Database(tmp_path / "terminal-move.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    login_response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login_response.status_code == 200, login_response.text
    return client


def test_terminal_move_preserves_enabled_and_validates_binding(terminal: TestClient) -> None:
    client = terminal
    assert client.post("/api/mes/products", json={"code": "PM-A", "name": "产品A"}).status_code == 201
    assert client.post("/api/mes/products", json={"code": "PM-B", "name": "产品B"}).status_code == 201
    assert client.post("/api/mes/stations", json={"code": "ST-A1", "name": "A1", "product_model": "PM-A"}).status_code == 201
    assert client.post("/api/mes/stations", json={"code": "ST-B1", "name": "B1", "product_model": "PM-B"}).status_code == 201
    assert client.post("/api/mes/stations", json={"code": "ST-B2", "name": "B2", "enabled": True}).status_code == 201
    # 停用一个工站，移动过去应被拒绝
    assert client.post("/api/mes/stations", json={"code": "ST-OFF", "name": "停用站"}).status_code == 201
    assert client.put("/api/mes/stations/ST-OFF", json={"enabled": False}).status_code == 200

    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_script_move"}, json={"definition": _definition("移动测试", "PM-A", "ST-A1")})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post(f"/api/scripts/{script_id}/disable").status_code == 200
    version_before = client.get(f"/api/scripts/{script_id}").json()["version"]

    # 工站属于别的产品：拒绝
    bad = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-A", "station_code": "ST-B1"})
    assert bad.status_code == 422
    # 目标产品不在主数据：拒绝
    unknown = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "NOPE", "station_code": ""})
    assert unknown.status_code == 422
    # 目标工站已停用：拒绝
    disabled_station = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B", "station_code": "ST-OFF"})
    assert disabled_station.status_code == 422

    moved = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B", "station_code": "ST-B1"})
    assert moved.status_code == 200, moved.text
    body = moved.json()
    flow = body["flow"]
    assert body["changed"] is True
    assert (flow["product_model"], flow["station_code"], flow["enabled"], flow["version"]) == (
        "PM-B", "ST-B1", False, version_before + 1,
    )
    assert flow["definition"]["product_model"] == "PM-B"
    assert flow["definition"]["station_code"] == "ST-B1"

    summary = next(item for item in client.get("/api/scripts").json() if item["id"] == script_id)
    assert (summary["product_model"], summary["station_code"], summary["enabled"]) == ("PM-B", "ST-B1", False)

    # 通用工站与不限工站都可绑定
    generic = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B", "station_code": "ST-B2"})
    assert generic.status_code == 200, generic.text
    none_station = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B", "station_code": ""})
    assert none_station.status_code == 200 and none_station.json()["flow"]["station_code"] == ""

    same = client.post(f"/api/scripts/{script_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B", "station_code": ""})
    assert same.status_code == 200 and same.json()["changed"] is False
    assert client.post("/api/scripts/999999/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PM-B"}).status_code == 404


@pytest.fixture()
def hub(tmp_path):
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A", "A 工站")
        handshake(client, token, "ST-A", "dev_a_0000001")
        assert client.post("/api/mes/products", json={"code": "PROD-1", "name": "产品一"}).status_code == 201
        assert client.post("/api/mes/stations", json={"code": "ST-A", "name": "A 工站"}).status_code == 201
        assert client.post("/api/mes/products", json={"code": "PROD-2", "name": "产品二"}).status_code == 201
        assert client.post(
            "/api/mes/stations", json={"code": "ST-B", "name": "B 工站", "product_model": "PROD-2"}
        ).status_code == 201
        yield SimpleNamespace(db=db, app=app, client=client, headers=device_headers(token))


@pytest.mark.parametrize("operation", ["publish", "move"])
def test_hub_concurrent_save_during_validation_rolls_back_release(hub, monkeypatch, operation):
    """模拟另一位工程师在校验结束与获取写锁之间提交，版本、同步日志都不能前进。"""
    client, db = hub.client, hub.db
    client.headers["X-Change-Note"] = "Test concurrent change"
    doc = _definition("版本竞争", "PROD-1", "ST-A")
    created = client.post("/api/scripts", json={"definition": doc})
    assert created.status_code == 201
    path = f"/api/scripts/{created.json()['id']}"
    assert client.post(path + "/publish").status_code == 200
    doc["steps"][0]["name"] = "复核中的修改"
    saved = client.put(path, json={"definition": doc}).json()
    stamp = saved["draft"]["saved_at"]
    before = db.one("SELECT COUNT(*) AS n FROM changes")["n"]
    cls = type(hub.app.state.context)
    original = cls.apply

    def before_commit(self, *args, **kwargs):
        db.execute("UPDATE flow_drafts SET saved_by = 'peer', saved_at = ? WHERE uid = ?",
                   ("2031-01-01T00:00:00.001Z", saved["uid"]))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cls, "apply", before_commit)
    if operation == "publish":
        result = client.post(path + "/publish", params={"expected_draft_at": stamp})
    else:
        result = client.post(path + "/move", json={"product_model": "PROD-2", "station_code": "ST-B",
                                                    "expected_draft_at": stamp})
    assert result.status_code == 409, result.text
    current = client.get(path).json()
    assert current["draft"]["saved_by"] == "peer"
    assert (current["product_model"], current["version"], current["revision"]) == ("PROD-1", 1, saved["revision"])
    assert db.one("SELECT COUNT(*) AS n FROM changes")["n"] == before


def test_hub_move_published_flow_pushes_and_keeps_draft_and_enabled(hub) -> None:
    client, db = hub.client, hub.db
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_script_move"}, json={"definition": _definition("待移动流程", "PROD-1", "ST-A")})
    assert created.status_code == 201, created.text
    flow_id = created.json()["id"]
    published = client.post(f"/api/scripts/{flow_id}/publish", headers={"X-Change-Note": "Regression: test_script_move"})
    assert published.status_code == 200, published.text
    assert client.post(f"/api/scripts/{flow_id}/disable").status_code == 200

    # 先保存一份草稿（改了测试项名称），移动后草稿内容仍在、归属跟着变、且不误判过期
    draft_doc = _definition("待移动流程", "PROD-1", "ST-A")
    draft_doc["steps"][0]["name"] = "草稿改过的测试项"
    saved = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_script_move"}, json={"definition": draft_doc})
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_draft"] is True

    # 移动时正式版与草稿必须同时成功；旧页面以为没有草稿，不得改动任何归属。
    stale = client.post(f"/api/scripts/{flow_id}/move", headers={"X-Change-Note": "Regression: stale move"},
                        json={"product_model": "PROD-2", "station_code": "ST-B", "expected_draft_at": ""})
    assert stale.status_code == 409
    current = client.get(f"/api/scripts/{flow_id}").json()
    assert current["version"] == 1 and current["draft"] == saved.json()["draft"]

    since = client.get("/api/v1/master/changes", headers=hub.headers, params={"since": 0}).json()["next_since"]
    moved = client.post(f"/api/scripts/{flow_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PROD-2", "station_code": "ST-B"})
    assert moved.status_code == 200, moved.text
    body = moved.json()
    flow = body["flow"]
    assert (flow["product_model"], flow["station_code"], flow["enabled"]) == ("PROD-2", "ST-B", False)
    assert flow["version"] == 2
    assert flow["has_draft"] is True and flow["draft_outdated"] is False
    assert flow["draft"]["base_revision"] == flow["revision"]
    assert flow["definition"]["product_model"] == "PROD-2"
    assert flow["definition"]["station_code"] == "ST-B"
    assert flow["definition"]["steps"][0]["name"] == "草稿改过的测试项", "移动不能丢草稿里的其他修改"
    summary = next(item for item in client.get("/api/scripts").json() if item["id"] == flow_id)
    assert (summary["product_model"], summary["station_code"]) == ("PROD-2", "ST-B")

    # 已发布移动进变更日志，终端能拉到新产品与工站归属（即使流程处于停用状态也会同步行数据）
    changes = client.get("/api/v1/master/changes", headers=hub.headers, params={"since": since}).json()["changes"]
    flow_changes = [item for item in changes if item["entity"] == "flow"]
    assert flow_changes and flow_changes[-1]["payload"]["product_model"] == "PROD-2"
    assert flow_changes[-1]["payload"]["station_code"] == "ST-B"

    # 工站与产品不一致时拒绝
    bad = client.post(f"/api/scripts/{flow_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PROD-1", "station_code": "ST-B"})
    assert bad.status_code == 422


def test_hub_move_unpublished_flow_updates_draft_listing(hub) -> None:
    client, db = hub.client, hub.db
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_script_move"}, json={"definition": _definition("未发布流程", "PROD-1", "ST-A")})
    assert created.status_code == 201
    flow_id = created.json()["id"]

    moved = client.post(f"/api/scripts/{flow_id}/move", headers={"X-Change-Note": "Regression: test_script_move"}, json={"product_model": "PROD-2", "station_code": "ST-B"})
    assert moved.status_code == 200, moved.text
    flow = moved.json()["flow"]
    assert (flow["version"], flow["published"], flow["product_model"], flow["station_code"]) == (
        0, False, "PROD-2", "ST-B",
    )
    assert flow["definition"]["product_model"] == "PROD-2"
    assert flow["definition"]["station_code"] == "ST-B"
    summary = next(item for item in client.get("/api/scripts").json() if item["id"] == flow_id)
    assert (summary["product_model"], summary["station_code"]) == ("PROD-2", "ST-B")
    assert db.one("SELECT COUNT(*) AS count FROM changes WHERE entity = 'flow'")["count"] == 0
