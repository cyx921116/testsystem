"""Hub 主数据接口：设备鉴权、推送/拉取、并发冲突与引用校验。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from testsystem.compiler import DEFAULT_SCRIPT, compile_script
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage


def make_hub(tmp_path):
    db = HubDatabase(tmp_path / "hub.db")
    app = create_app(db, storage=ArtifactStorage(tmp_path / "artifacts"))
    return db, app


def login(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text


def make_device(client: TestClient, station: str) -> str:
    response = client.post("/api/hub/devices", json={"station_code": station})
    assert response.status_code == 201, response.text
    return response.json()["token"]


def device_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def flow_payload(name: str = "测试流程", version: int = 1) -> dict:
    definition = json.loads(json.dumps(DEFAULT_SCRIPT))
    definition["name"] = name
    definition["product_model"] = "PROD-1"
    definition["station_code"] = "ST-A"
    compiled = compile_script(definition)
    return {
        "uid": "flow_test_1",
        "name": name,
        "product_model": "PROD-1",
        "station_code": "ST-A",
        "version": version,
        "enabled": True,
        "definition": compiled,
    }


def test_device_handshake_and_auth(tmp_path):
    _db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")

        assert client.post("/api/v1/handshake", json={"device_id": "dev_12345678"}).status_code == 401
        response = client.post(
            "/api/v1/handshake",
            headers=device_headers(token),
            json={"device_id": "dev_12345678", "station_code": "ST-A"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["station_code"] == "ST-A"

        # 同一个 token 不能绑定到另一台终端
        response = client.post(
            "/api/v1/handshake",
            headers=device_headers(token),
            json={"device_id": "dev_other_999"},
        )
        assert response.status_code == 409


def test_master_push_pull_and_conflict(tmp_path):
    _db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")
        headers = device_headers(token)

        product = {"code": "PROD-1", "name": "产品一", "spec": "V1", "enabled": True}
        pushed = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "product", "key": "PROD-1", "base_revision": 0, "payload": product},
        )
        assert pushed.status_code == 200, pushed.text
        product_revision = pushed.json()["revision"]

        station = {"code": "ST-A", "name": "A 工站", "line": "L1", "product_model": "PROD-1", "enabled": True}
        pushed = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "station", "key": "ST-A", "base_revision": 0, "payload": station},
        )
        assert pushed.status_code == 200, pushed.text

        flow = flow_payload()
        pushed = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "flow", "key": flow["uid"], "base_revision": 0, "payload": flow},
        )
        assert pushed.status_code == 200, pushed.text
        flow_revision = pushed.json()["revision"]

        changes = client.get("/api/v1/master/changes?since=0", headers=headers).json()["changes"]
        assert {item["entity"] for item in changes} == {"product", "station", "flow"}
        assert client.get("/api/v1/master/changes?since=0").status_code == 401

        # 幂等：同内容同基线再推一次，不产生新版本
        pushed = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={
                "entity": "flow",
                "key": flow["uid"],
                "base_revision": flow_revision,
                "payload": flow,
            },
        )
        assert pushed.status_code == 200
        assert pushed.json()["revision"] == flow_revision

        # 另一个终端基于旧基线改同一流程：409，响应里带服务端版本
        changed = flow_payload(name="另一个版本", version=2)
        conflict = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={
                "entity": "flow",
                "key": flow["uid"],
                "base_revision": product_revision,
                "payload": changed,
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["remote"]["payload"]["name"] == "测试流程"

        # 被流程引用的产品不能删
        blocked = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "product", "key": "PROD-1", "op": "delete", "base_revision": product_revision},
        )
        assert blocked.status_code == 409


def test_flow_validation_rejects_unknown_product(tmp_path):
    _db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")
        # 先让 Hub 有产品主数据：主数据为空时允许先建流程（与终端行为一致），
        # 一旦有产品，流程绑定的产品必须存在
        client.post(
            "/api/v1/master/push",
            headers=device_headers(token),
            json={"entity": "product", "key": "PROD-1", "base_revision": 0,
                  "payload": {"code": "PROD-1", "name": "产品一", "enabled": True}},
        )
        flow = flow_payload()
        flow["product_model"] = "NOPE"
        response = client.post(
            "/api/v1/master/push",
            headers=device_headers(token),
            json={"entity": "flow", "key": flow["uid"], "base_revision": 0, "payload": flow},
        )
        assert response.status_code == 422
