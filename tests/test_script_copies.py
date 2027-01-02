"""调试副本回归：终端上每流程一份的编辑副本（单步调试跑副本），提交为 Hub 草稿、撤回。

覆盖三段链路：
- 终端接口：创建（每流程一份 409）/ 保存（不影响生产脚本）/ 列表；
- 提交链路：submit 经 HubClient.push_flow_draft 写 Hub 草稿（monkeypatch 桩验证调用与本地状态），
  未连接 Hub 时明确拒绝（副本内容留在本机）；
- Hub 接口：POST /api/v1/flows/{uid}/draft（设备鉴权、outdated 口径）与撤回。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from hub_console_helpers import device_headers, login, make_device, make_hub
from testsystem.compiler import DEFAULT_SCRIPT
from testsystem.database import Database
from testsystem.hub.database import HubDatabase


@pytest.fixture()
def terminal(tmp_path, monkeypatch):
    database = Database(tmp_path / "terminal-copies.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client, database


def _create_flow(client: TestClient, name: str = "调试副本流程") -> dict:
    response = client.post(
        "/api/scripts",
        headers={"X-Change-Note": "test: create flow for copies"},
        json={"definition": {**DEFAULT_SCRIPT, "name": name}},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_copy_create_save_list_and_unique(terminal) -> None:
    client, _database = terminal
    flow = _create_flow(client)
    created = client.post("/api/script-copies", json={"script_id": flow["id"]})
    assert created.status_code == 201, created.text
    copy = created.json()
    assert copy["flow_uid"] == flow["uid"]
    assert copy["base_version"] == flow["version"]
    assert copy["state"] == "editing"
    assert copy["definition"]["name"] == flow["name"]

    # 每流程同时只保留一份副本
    again = client.post("/api/script-copies", json={"script_id": flow["id"]})
    assert again.status_code == 409

    # 保存副本：内容进副本行，生产脚本不动
    definition = copy["definition"]
    definition["name"] = "副本改名不影响生产"
    saved = client.put(f"/api/script-copies/{copy['id']}", json={"definition": definition})
    assert saved.status_code == 200, saved.text
    assert saved.json()["state"] == "editing"

    production = client.get(f"/api/scripts/{flow['id']}").json()
    assert production["definition"]["name"] == flow["name"]

    listing = client.get("/api/script-copies", params={"flow_uid": flow["uid"]}).json()
    assert len(listing) == 1 and listing[0]["state"] == "editing"


def test_debug_run_with_copy_snapshots_copy_definition(terminal, monkeypatch) -> None:
    """单步调试带 copy_id：运行快照换成副本内容（执行器从快照取定义），生产脚本不动。"""
    client, database = terminal
    flow = _create_flow(client)
    copy = client.post("/api/script-copies", json={"script_id": flow["id"]}).json()
    definition = copy["definition"]
    definition["name"] = "副本专属快照"
    saved = client.put(f"/api/script-copies/{copy['id']}", json={"definition": definition})
    assert saved.status_code == 200

    # 不真正起执行器线程：这一例只校验 start_test 落库的快照与 debug 标记
    monkeypatch.setattr(app_module.executor, "submit", lambda run_id: None)
    node_id = definition["steps"][0]["id"]
    response = client.post(
        "/api/test-runs",
        json={
            "sn": "DEBUG-COPY1",
            "script_id": flow["id"],
            "copy_id": copy["id"],
            "debug": {"mode": "only", "target": node_id, "step_unit": "item"},
        },
    )
    assert response.status_code in (200, 201), response.text
    row = database.one("SELECT script_snapshot_json, debug, script_version FROM test_runs WHERE debug = 1")
    assert "副本专属快照" in row["script_snapshot_json"]
    assert row["debug"] == 1
    assert row["script_version"] == flow["version"]


def test_copy_submit_requires_hub_and_records_state(terminal, monkeypatch) -> None:
    client, _database = terminal
    flow = _create_flow(client)
    copy = client.post("/api/script-copies", json={"script_id": flow["id"]}).json()

    # 未连接 Hub：明确拒绝，副本留在本机
    monkeypatch.setattr(app_module, "_hub_client_for_sync", lambda: None)
    offline = client.post(f"/api/script-copies/{copy['id']}/submit")
    assert offline.status_code == 409

    calls: list[tuple[str, dict]] = []

    class StubClient:
        def push_flow_draft(self, flow_uid: str, definition: dict, base_revision: int, saved_by: str) -> dict:
            calls.append((flow_uid, {"definition": definition, "base_revision": base_revision, "saved_by": saved_by}))
            return {"ok": True, "revision": 41, "outdated": base_revision != 41}

        def discard_flow_draft(self, flow_uid: str) -> dict:
            calls.append((flow_uid, {"op": "discard"}))
            return {"ok": True}

    monkeypatch.setattr(app_module, "_hub_client_for_sync", lambda: StubClient())
    submitted = client.post(f"/api/script-copies/{copy['id']}/submit")
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["ok"] is True

    listing = client.get("/api/script-copies").json()
    assert listing[0]["state"] == "submitted" and listing[0]["submitted_at"]
    assert calls and calls[0][0] == flow["uid"]
    assert calls[0][1]["base_revision"] >= 0

    # 放弃已提交副本 = 撤回 Hub 草稿 + 删除本地
    removed = client.delete(f"/api/script-copies/{copy['id']}")
    assert removed.status_code == 200
    assert client.get("/api/script-copies").json() == []
    assert any(isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], dict) and item[1].get("op") == "discard" for item in calls)


def test_hub_flow_draft_push_and_discard(tmp_path: Path) -> None:
    """Hub 侧：设备鉴权的草稿提交/撤回；outdated 按副本所基于的 revision 判定。

    用真实设备 token 走完整链路（make_device 建接入账号 → device_headers 鉴权）。
    """
    db, app = make_hub(tmp_path)
    client = TestClient(app)
    login(client)

    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
            "content_hash, revision, updated_at) "
            "VALUES ('flow_copy_target', 1, '副本目标流程', 'PROD-1', 'ST-1', 3, 1, ?, ?, 7, ?)",
            (
                '{"schema_version": 1, "steps": []}',
                hashlib.sha256(b"base").hexdigest(),
                "2027-01-02T00:00:00Z",
            ),
        )

    headers = device_headers(make_device(client, "001", "产线A·校准1号"))
    definition = {"schema_version": 1, "name": "来自终端的副本", "steps": []}

    pushed = client.post(
        "/api/v1/flows/flow_copy_target/draft",
        headers=headers,
        json={"definition": definition, "base_revision": 7, "saved_by": "产线A·校准1号"},
    )
    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["outdated"] is False

    row = db.one("SELECT saved_by, base_revision FROM flow_drafts WHERE uid = 'flow_copy_target'")
    assert row["saved_by"] == "产线A·校准1号" and row["base_revision"] == 7

    stale = client.post(
        "/api/v1/flows/flow_copy_target/draft",
        headers=headers,
        json={"definition": definition, "base_revision": 5, "saved_by": ""},
    )
    assert stale.status_code == 200 and stale.json()["outdated"] is True
    # saved_by 缺省回退链：终端名 → 工站编号（make_device 建的这台带名字）
    assert db.one("SELECT saved_by FROM flow_drafts WHERE uid = 'flow_copy_target'")["saved_by"] == "产线A·校准1号"

    missing_flow = client.post(
        "/api/v1/flows/flow_missing/draft", headers=headers, json={"definition": definition, "base_revision": 0}
    )
    assert missing_flow.status_code == 404

    discarded = client.delete("/api/v1/flows/flow_copy_target/draft", headers=headers)
    assert discarded.status_code == 200
    assert db.one("SELECT uid FROM flow_drafts WHERE uid = 'flow_copy_target'") is None
    again = client.delete("/api/v1/flows/flow_copy_target/draft", headers=headers)
    assert again.status_code == 404
