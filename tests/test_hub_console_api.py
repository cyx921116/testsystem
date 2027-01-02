"""Hub 控制台可写接口：流程草稿与发布、产品 / 工站、通讯项、固件、维修登记、报告回收站、授权与操作日志。

验证的是“控制台上改了 → 进变更日志 → 终端拉得到”这条链路和权限边界：
- 草稿不进变更日志，发布才进；版本号只在内容变化时递增；起草期间正式版本被别人改过时发布被拒；
- 产品 / 工站 / 固件 / 维修保存即下发，被引用时不能删；
- 查询对所有登录用户开放，改数据按功能授权，越权尝试留在操作日志里；
- 云端汇总服务只读。
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import (
    FIRMWARE_BYTES,
    device_headers,
    handshake,
    login,
    make_device,
    make_hub,
)
from hub_stats_helpers import add_site, ago, make_cloud, seed_flow, seed_report
from testsystem.compiler import DEFAULT_SCRIPT
from testsystem.hub.audit import prune as prune_audit
from testsystem.hub.database import HubDatabase
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS

PASSWORD = "Passw0rd!x"


@pytest.fixture()
def hub(tmp_path):
    """一个厂内 Hub：管理员已登录，一台终端（ST-A）已握手，主数据里有产品 PROD-1 与工站 ST-A。不启动上报线程。"""
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A", "A 工站")
        handshake(client, token, "ST-A", "dev_a_0000001")
        assert client.post("/api/mes/products", json={"code": "PROD-1", "name": "产品一"}).status_code == 201
        assert client.post("/api/mes/stations", json={"code": "ST-A", "name": "A 工站"}).status_code == 201
        yield SimpleNamespace(db=db, app=app, ctx=app.state.context, client=client, headers=device_headers(token))


def definition(name: str = "整机测试", product: str = "PROD-1", station: str = "ST-A", *, firmware: str = "") -> dict:
    """一份可发布的流程（基于演示流程）；``firmware`` 给了就在第一个测试项末尾加一个烧录动作。"""
    document = copy.deepcopy(DEFAULT_SCRIPT)
    document["name"], document["product_model"], document["station_code"] = name, product, station
    if firmware:
        document["steps"][0]["actions"].append({"type": "flash", "firmware": firmware})
    return document


def create_flow(client: TestClient, document: dict) -> dict:
    response = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": document})
    assert response.status_code == 201, response.text
    return response.json()


def publish(client: TestClient, flow_id: int):
    return client.post(f"/api/scripts/{flow_id}/publish", headers={"X-Change-Note": "Regression: test_hub_console_api"})


def feed(client: TestClient, headers: dict, since: int = 0) -> dict:
    """终端拉一次主数据变更（同时记下它的游标）。"""
    response = client.get("/api/v1/master/changes", headers=headers, params={"since": since})
    assert response.status_code == 200, response.text
    return response.json()


def upload_firmware(client: TestClient, name: str = "main.bin", version: str = "1.0.0", content: bytes = FIRMWARE_BYTES):
    return client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_hub_console_api"}, params={"name": name, "version": version}, content=content)


def login_as(app: Any, username: str, password: str) -> TestClient:
    """同一个应用上的另一个浏览器（独立的登录态）。库已经初始化过，不重复走启动流程。"""
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": username, "password": password}).status_code == 200
    return client


# ---------- 产品 / 工站 ----------


def test_master_data_saves_distribute_and_guard_references(hub):
    """产品 / 工站：保存即下发（每条改动都是一条变更），只更新带上的字段，被流程引用时不能删。"""
    client, db = hub.client, hub.db

    created = client.post("/api/mes/products", json={"code": "P-1", "name": "产品一", "spec": "v2"})
    assert created.status_code == 201, created.text
    item = created.json()["item"]
    assert (item["code"], item["name"], item["spec"], item["enabled"], item["source"], item["site"]) == (
        "P-1", "产品一", "v2", True, "hub", "")
    assert item["revision"] == created.json()["revision"] > 0
    assert client.post("/api/mes/products", json={"code": "P-1", "name": "重复"}).status_code == 409

    # 只更新带上的字段：停用不能把名称冲成空串
    updated = client.put("/api/mes/products/P-1", json={"enabled": False})
    assert updated.status_code == 200, updated.text
    assert updated.json()["item"]["name"] == "产品一" and updated.json()["item"]["enabled"] is False
    assert updated.json()["item"]["revision"] > item["revision"]
    renamed = client.put("/api/mes/products/P-1", json={"name": "产品一（改）"})
    assert renamed.json()["item"]["enabled"] is False and renamed.json()["item"]["name"] == "产品一（改）"

    assert client.put("/api/mes/products/P-1", json={"name": "  "}).status_code == 422
    assert client.put("/api/mes/products/NOPE", json={"name": "x"}).status_code == 404
    assert client.post("/api/mes/products", json={"code": "", "name": "x"}).status_code == 422
    assert client.post("/api/mes/products", json={"code": "has space", "name": "x"}).status_code == 422
    # 工站编号要能被流程绑定：只能用字母、数字、点、下划线、连字符
    assert client.post("/api/mes/stations", json={"code": "ST 2", "name": "x"}).status_code == 422
    station = client.post("/api/mes/stations", json={"code": "ST-2", "name": "B 工站", "line": "二线", "product_model": "P-1"})
    assert station.status_code == 201 and station.json()["item"]["product_model"] == "P-1"

    listing = client.get("/api/mes/products").json()
    assert listing["mode"] == "hub" and [row["code"] for row in listing["items"]] == ["P-1", "PROD-1"]
    assert [row["code"] for row in client.get("/api/mes/products", params={"include_disabled": "false"}).json()["items"]] == [
        "PROD-1"]
    assert [row["code"] for row in client.get("/api/mes/stations", params={"include_disabled": "false"}).json()["items"]] == [
        "ST-2", "ST-A"]

    # 终端拉到的：产品两次改动（内容取当前状态）+ 工站，按 固件 → 产品 → 工站 的顺序
    changes = feed(client, hub.headers)["changes"]
    assert [(row["entity"], row["key"], row["op"]) for row in changes] == [
        ("product", "PROD-1", "upsert"), ("station", "ST-A", "upsert"),
        ("product", "P-1", "upsert"), ("product", "P-1", "upsert"), ("product", "P-1", "upsert"),
        ("station", "ST-2", "upsert"),
    ]
    assert changes[2]["payload"]["enabled"] is False and changes[2]["payload"]["name"] == "产品一（改）"

    # 被流程引用的产品 / 工站不能删
    flow = create_flow(client, definition())
    assert publish(client, flow["id"]).status_code == 200
    assert client.delete("/api/mes/products/PROD-1").status_code == 409
    assert client.delete("/api/mes/stations/ST-A").status_code == 409
    assert client.delete("/api/mes/products/NOPE").status_code == 404

    assert client.delete(f"/api/scripts/{flow['id']}").status_code == 200
    assert client.delete("/api/mes/products/P-1").status_code == 409, "仍被工站 ST-2 绑定着"
    assert client.delete("/api/mes/stations/ST-2").status_code == 200
    gone = client.delete("/api/mes/products/P-1")
    assert gone.status_code == 200 and gone.json()["name"] == "产品一（改）"
    deleted = [row["key"] for row in feed(client, hub.headers)["changes"] if row["op"] == "delete"]
    # 终端拉到的每一行都带实体的当前状态：P-1 之前的三次改动（建、停用、改名）、ST-2 的建行、流程的发布行，
    # 现在读出来也都是“已删除”
    assert deleted == ["P-1", "P-1", "P-1", "ST-2", flow["uid"], flow["uid"], "ST-2", "P-1"]
    # 删掉后列表里没有了（行还在，只是打了删除标记）；终端拉到的是删除
    assert [row["code"] for row in client.get("/api/mes/products").json()["items"]] == ["PROD-1"]
    assert db.one("SELECT deleted_at FROM products WHERE code = 'P-1'")["deleted_at"] is not None
    # 再建同一个编号：恢复而不是 409
    assert client.post("/api/mes/products", json={"code": "P-1", "name": "重新启用"}).status_code == 201
    assert [(row["code"], row["name"]) for row in client.get("/api/mes/products").json()["items"]] == [
        ("P-1", "重新启用"), ("PROD-1", "产品一")]


# ---------- 流程：草稿 → 发布 → 下发 ----------


def test_flow_draft_publish_and_distribution(hub):
    """新建只是草稿（终端看不到）；发布才进变更日志；下发进度按终端拉到的主数据版本算。"""
    client, db = hub.client, hub.db

    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition()})
    assert created.status_code == 201, created.text
    flow = created.json()
    assert (flow["published"], flow["version"], flow["enabled"], flow["sync_state"], flow["has_draft"]) == (
        False, 0, False, "draft", True)
    assert flow["draft"]["saved_by"] == "admin" and flow["draft"]["base_revision"] == 0
    assert flow["definition"]["name"] == "整机测试" and flow["step_count"] == flow["draft"]["step_count"] > 0
    assert flow["distribution"] == {"published": False, "total": 0, "synced": 0, "devices": []}
    assert db.one("SELECT COUNT(*) AS count FROM changes WHERE entity = 'flow'")["count"] == 0
    since = feed(client, hub.headers)["next_since"]
    assert feed(client, hub.headers, since)["changes"] == [], "没发布的流程不下发"

    # 保存草稿：改名。还没发布过，所以列表里显示的就是草稿的名称
    saved = client.put(f"/api/scripts/{flow['id']}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition("整机测试 V2")})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["name"], saved.json()["draft"]["saved_by"], saved.json()["published"]) == ("整机测试 V2", "admin", False)
    listing = client.get("/api/scripts").json()
    assert len(listing) == 1 and "definition" not in listing[0] and listing[0]["has_draft"] is True
    assert listing[0]["distribution"] == {"total": 0, "synced": 0}, "还没发布，谈不上下发"
    assert client.get("/api/scripts", params={"include": "definition"}).json()[0]["definition"]["name"] == "整机测试 V2"

    published = publish(client, flow["id"])
    assert published.status_code == 200, published.text
    body = published.json()
    assert (body["flow"]["version"], body["flow"]["published"], body["flow"]["has_draft"], body["flow"]["enabled"]) == (
        1, True, False, True)
    assert body["flow"]["sync_state"] == "synced" and body["changed"] is True and "v1" in body["message"]
    row = db.one("SELECT * FROM flows WHERE uid = ?", (flow["uid"],))
    assert (row["version"], row["enabled"], row["step_count"], row["name"]) == (1, 1, flow["step_count"], "整机测试 V2")
    assert db.one("SELECT created_by FROM flow_versions WHERE uid = ? AND version = 1", (flow["uid"],))["created_by"] == "admin"
    assert db.one("SELECT COUNT(*) AS count FROM changes WHERE entity = 'flow'")["count"] == 1
    assert body["revision"] == row["revision"]

    # 下发进度：终端还没拉 → 0/1；拉过之后 → 1/1
    detail = client.get(f"/api/scripts/{flow['id']}").json()
    assert (detail["distribution"]["total"], detail["distribution"]["synced"]) == (1, 0)
    assert detail["distribution"]["devices"][0]["station_code"] == "ST-A"
    assert detail["draft"] is None and detail["definition"]["name"] == "整机测试 V2"
    client.get("/api/scripts", params={"include": "definition"})
    assert client.get("/api/scripts").json()[0]["distribution"] == {"total": 1, "synced": 0}
    feed(client, hub.headers, since)
    progress = client.get(f"/api/scripts/{flow['id']}/distribution").json()
    assert (progress["published"], progress["total"], progress["synced"]) == (True, 1, 1)
    assert progress["devices"][0]["online"] is True and progress["devices"][0]["synced"] is True
    assert client.get("/api/scripts").json()[0]["distribution"] == {"total": 1, "synced": 1}

    # 没有草稿时没有可发布的；放弃草稿后同理
    assert publish(client, flow["id"]).status_code == 409
    client.put(f"/api/scripts/{flow['id']}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition("又一版")})
    assert client.get(f"/api/scripts/{flow['id']}").json()["has_draft"] is True
    discarded = client.post(f"/api/scripts/{flow['id']}/draft/discard")
    assert discarded.status_code == 200 and discarded.json()["flow"]["has_draft"] is False
    assert discarded.json()["flow"]["name"] == "整机测试 V2" and publish(client, flow["id"]).status_code == 409


def test_publish_validates_and_reports_errors(hub):
    """草稿允许不完整；发布前完整校验：产品 / 工站要在主数据里，烧录步骤引用的固件要先释放。"""
    client = hub.client

    assert client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": {"steps": []}}).status_code == 422
    assert client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition(station="bad station")}).status_code == 422
    unknown = create_flow(client, definition(product="NOPE"))
    refused = publish(client, unknown["id"])
    assert refused.status_code == 422
    assert refused.json()["detail"]["message"].startswith("产品 NOPE 不在主数据中")
    assert refused.json()["detail"]["errors"] == ["产品 NOPE 不在主数据中，请先同步产品"]
    assert client.get(f"/api/scripts/{unknown['id']}").json()["has_draft"] is True, "发布失败草稿还在"

    # 工站属于另一个产品时不能绑定
    client.post("/api/mes/products", json={"code": "PROD-2", "name": "产品二"})
    client.post("/api/mes/stations", json={"code": "ST-X", "name": "X 工站", "product_model": "PROD-2"})
    wrong_station = create_flow(client, definition(station="ST-X"))
    assert publish(client, wrong_station["id"]).status_code == 422
    assert client.post("/api/scripts/validate", json={"definition": definition(station="ST-X")}).json()["errors"] == [
        "工站 ST-X 属于产品 PROD-2，与流程产品不一致"]

    check = client.post("/api/scripts/validate", json={"definition": definition(product="NOPE")}).json()
    assert (check["valid"], check["errors"]) == (False, ["产品 NOPE 不在主数据中，请先同步产品"])
    assert client.post("/api/scripts/validate", json={"definition": definition()}).json()["valid"] is True
    flash = create_flow(client, definition(firmware="main.bin"))
    missing = publish(client, flash["id"])
    assert missing.status_code == 422 and "main.bin" in missing.json()["detail"]["errors"][0]
    assert upload_firmware(client).status_code == 201
    assert publish(client, flash["id"]).status_code == 200


def test_publish_bumps_version_and_refuses_stale_draft(hub):
    """内容变了版本才递增；起草期间正式版本被别人（终端）改过，发布被拒，确认后以最新版本为基线再发布。"""
    client, db = hub.client, hub.db
    flow_id = create_flow(client, definition())["id"]
    assert publish(client, flow_id).json()["flow"]["version"] == 1
    since = feed(client, hub.headers)["next_since"]

    # 改一处内容再发布 → v2
    edited = definition("整机测试")
    edited["steps"][0]["name"] += "（改）"
    client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": edited})
    second = publish(client, flow_id).json()
    assert (second["flow"]["version"], second["changed"], second["flow"]["draft_outdated"]) == (2, True, False)
    assert client.get(f"/api/scripts/{flow_id}/distribution").json()["synced"] == 0, "新版本终端还没拉"

    # 控制台上接着改（草稿基于 v2）；这期间终端上有人改了并推送了 v3
    row = db.one("SELECT * FROM flows WHERE id = ?", (flow_id,))
    draft_base = row["revision"]
    further = definition("整机测试")
    further["steps"][0]["name"] += "（改）（再改）"
    saved = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": further}).json()
    assert saved["draft"]["base_revision"] == draft_base and saved["draft_outdated"] is False
    pushed = client.post("/api/v1/master/push", headers=hub.headers, json={
        "entity": "flow", "key": row["uid"], "base_revision": row["revision"],
        "payload": {"name": "整机测试", "product_model": "PROD-1", "station_code": "ST-A", "version": 3, "enabled": True,
                    "definition": definition()},
    })
    assert pushed.status_code == 200, pushed.text
    listed = client.get("/api/scripts").json()[0]
    assert (listed["version"], listed["has_draft"], listed["draft_outdated"]) == (3, True, True)

    # 发布被拒，并带上正式版本现在的信息；被拒不改变正式版本，草稿也还在
    refused = publish(client, flow_id)
    assert refused.status_code == 409
    assert (refused.json()["detail"]["remote"]["version"], refused.json()["detail"]["remote"]["name"]) == (3, "整机测试")
    assert refused.json()["detail"]["draft_base_revision"] == draft_base
    after = client.get(f"/api/scripts/{flow_id}").json()
    assert (after["version"], after["has_draft"], after["definition"]["name"]) == (3, True, "整机测试")
    assert after["definition"]["steps"][0]["name"].endswith("（改）（再改）"), "打开时编辑的还是草稿"
    published_now = client.get(f"/api/scripts/{flow_id}", params={"view": "published"}).json()["definition"]
    assert (published_now["name"], published_now["steps"][0]["name"]) == ("整机测试", definition()["steps"][0]["name"])

    # 确认要覆盖：带 rebase 重新保存，再发布 → v4
    rebased = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": further, "rebase": True}).json()
    assert rebased["draft"]["base_revision"] == db.one("SELECT revision FROM flows WHERE id = ?", (flow_id,))["revision"]
    assert rebased["draft_outdated"] is False
    final = publish(client, flow_id).json()
    assert (final["flow"]["version"], final["changed"]) == (4, True)

    # 多人同时改一份草稿：拿着旧的保存时间来保存的被拒
    first = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition("同事甲的改动")}).json()["draft"]
    late = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={
        "definition": definition("同事乙的改动"), "expected_draft_at": "2000-01-01T00:00:00.000Z"})
    assert late.status_code == 409 and late.json()["detail"]["draft"]["definition"]["name"] == "同事甲的改动"
    fresh = client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={
        "definition": definition("同事乙的改动"), "expected_draft_at": first["saved_at"]})
    assert fresh.status_code == 200

    # 草稿与正式版本逐字相同：发布不产生新版本，只清掉草稿
    current = client.get(f"/api/scripts/{flow_id}", params={"view": "published"}).json()["definition"]
    client.put(f"/api/scripts/{flow_id}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": current})
    same = publish(client, flow_id).json()
    assert (same["changed"], same["flow"]["version"], same["flow"]["has_draft"]) == (False, 4, False)
    assert db.one("SELECT COUNT(*) AS count FROM flow_versions WHERE uid = ?", (row["uid"],))["count"] == 4
    # 终端拉到的每一条都带这个流程的当前内容（v4）：v2、终端的 v3、v4 各一条，“内容相同”的那次没有
    pulled = [item for item in feed(client, hub.headers, since)["changes"] if item["entity"] == "flow"]
    assert [item["payload"]["version"] for item in pulled] == [4, 4, 4]


def test_flow_enable_disable_and_delete(hub):
    """停用 / 启用不升版本但下发；删除进变更日志并清掉草稿；没发布过的流程直接删。"""
    client, db = hub.client, hub.db
    flow_id = create_flow(client, definition())["id"]
    assert client.post(f"/api/scripts/{flow_id}/disable").status_code == 409, "没发布过的流程谈不上停用"
    publish(client, flow_id)
    since = feed(client, hub.headers)["next_since"]

    disabled = client.post(f"/api/scripts/{flow_id}/disable").json()
    assert (disabled["flow"]["enabled"], disabled["flow"]["version"], disabled["message"]) == (
        False, 1, "流程「整机测试」已停用，正在下发到各终端")
    enabled = client.post(f"/api/scripts/{flow_id}/enable").json()
    assert (enabled["flow"]["enabled"], enabled["flow"]["version"]) == (True, 1)
    changes = feed(client, hub.headers, since)["changes"]
    assert [(row["entity"], row["op"]) for row in changes] == [("flow", "upsert"), ("flow", "upsert")]
    assert all(row["payload"]["enabled"] is True and row["payload"]["version"] == 1 for row in changes)

    gone = client.delete(f"/api/scripts/{flow_id}")
    assert gone.status_code == 200 and gone.json()["name"] == "整机测试"
    assert client.get(f"/api/scripts/{flow_id}").status_code == 404
    assert client.get("/api/scripts").json() == []
    assert publish(client, flow_id).status_code == 404
    latest = feed(client, hub.headers)["next_since"]
    deleted = feed(client, hub.headers, latest - 1)["changes"]
    assert [(row["entity"], row["op"]) for row in deleted] == [("flow", "delete")]
    # 删掉的流程号不复用：新建的流程拿到新的数字 id
    fresh = create_flow(client, definition("新流程"))
    assert fresh["id"] != flow_id

    # 没发布过的流程：直接删掉，不进变更日志
    before = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")["revision"]
    draft = create_flow(client, definition("草稿"))
    removed = client.delete(f"/api/scripts/{draft['id']}")
    assert removed.status_code == 200 and "还没有发布过" in removed.json()["message"]
    assert db.one("SELECT COUNT(*) AS count FROM flows WHERE uid = ?", (draft["uid"],))["count"] == 0
    assert db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")["revision"] == before

    # 终端推送的删除同样把控制台上的草稿带走，不留孤儿草稿
    other = create_flow(client, definition())
    publish(client, other["id"])
    client.put(f"/api/scripts/{other['id']}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition("改了一半")})
    row = db.one("SELECT * FROM flows WHERE id = ?", (other["id"],))
    pushed = client.post("/api/v1/master/push", headers=hub.headers, json={
        "entity": "flow", "key": row["uid"], "op": "delete", "base_revision": row["revision"], "payload": {},
    })
    assert pushed.status_code == 200, pushed.text
    assert [row["uid"] for row in db.all("SELECT uid FROM flow_drafts")] == [fresh["uid"]], "只剩刚才那条没发布流程的草稿"


# ---------- 权限与操作日志 ----------


def test_write_permissions_by_feature_and_audit_trail(hub):
    """按功能目录授权：未分配的管理权限默认拒绝、可由管理员分配；越权尝试和每次写操作都进操作日志。"""
    from testsystem.hub.features import ROLE_DEFAULTS

    admin, app, db = hub.client, hub.app, hub.db
    for payload in (
        {"username": "eng1", "display_name": "工程师", "role": "engineer", "password": PASSWORD},
        {"username": "op1", "display_name": "操作工", "role": "operator", "password": PASSWORD},
    ):
        assert admin.post("/api/auth/users", json=payload).status_code == 201
    engineer = login_as(app, "eng1", PASSWORD)
    operator = login_as(app, "op1", PASSWORD)
    assert set(engineer.get("/api/auth/me").json()["user"]["features"]) == set(ROLE_DEFAULTS["engineer"])
    assert operator.get("/api/auth/me").json()["user"]["features"] == ROLE_DEFAULTS["operator"]

    # 工程师：能编排流程、释放固件、登记维修
    assert engineer.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition()}).status_code == 201
    assert upload_firmware(engineer).status_code == 201
    assert engineer.post("/api/repairs", json={"sn": "SN-1"}).status_code == 201
    # 但终端、账号、上报配置、回收站这些未分配权限不行（管理员可另行分配）
    assert engineer.post("/api/hub/devices", json={"station_code": "ST-9"}).status_code == 403
    assert engineer.get("/api/auth/users").status_code == 403
    assert engineer.post("/api/auth/users", json={"username": "x1", "display_name": "x", "role": "operator",
                                                  "password": PASSWORD}).status_code == 403
    assert engineer.put("/api/hub/uplink/config", json={"enabled": False}).status_code == 403
    assert engineer.post("/api/reports/RPT-X/restore").status_code == 403
    assert engineer.post("/api/hub/uplink/sync").status_code == 403

    # 管理员把「终端管理」分配给工程师后立即生效，收回后又立即失效
    granted = set(ROLE_DEFAULTS["engineer"]) | {"terminals"}
    assert admin.put("/api/auth/users/eng1/features", json={"features": sorted(granted)}).status_code == 200
    assert engineer.post("/api/hub/devices", json={"station_code": "ST-9"}).status_code == 201
    assert admin.put("/api/auth/users/eng1/features", json={"features": list(ROLE_DEFAULTS["engineer"])}).status_code == 200
    assert engineer.post("/api/hub/devices", json={"station_code": "ST-8"}).status_code == 403

    # 操作工：默认只能查看数据与报告；改自己的密码可以
    assert operator.get("/api/hub/dashboard").status_code == 200 and operator.get("/api/reports").status_code == 200
    assert operator.get("/api/scripts").status_code == 403 and operator.get("/api/repairs").status_code == 403
    assert operator.get("/api/hub/live").status_code == 200 and operator.get("/api/hub/audit").status_code == 200
    assert operator.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": definition()}).status_code == 403
    assert upload_firmware(operator).status_code == 403
    assert operator.post("/api/repairs", json={"sn": "SN-2"}).status_code == 403
    assert operator.put("/api/mes/products/PROD-1", json={"enabled": False}).status_code == 403
    assert operator.delete("/api/scripts/1").status_code == 403
    assert operator.delete("/api/reports/RPT-X").status_code == 403
    assert operator.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": PASSWORD + "y"}
                         ).status_code == 200
    assert TestClient(app).get("/api/scripts").status_code == 401, "没登录"

    audit = admin.get("/api/hub/audit", params={"limit": 200}).json()
    rows = audit["items"]
    assert audit["total"] == len(rows) > 10
    events = [(row["action"], row["username"], row["success"]) for row in rows]
    assert ("添加产品主数据", "admin", True) in events and ("创建终端", "admin", True) in events
    assert ("新建流程", "eng1", True) in events and ("上传并释放固件", "eng1", True) in events
    assert ("登记维修", "eng1", True) in events and ("登录", "eng1", True) in events and ("修改密码", "op1", True) in events
    denied = [row for row in rows if row["action"] == "越权访问（已拒绝）"]
    assert {row["username"] for row in denied} == {"eng1", "op1"} and all(row["success"] is False for row in denied)
    assert {row["target"] for row in denied if row["username"] == "op1"} >= {"DELETE /api/scripts/{script_id}",
                                                                            "POST /api/firmware/upload"}
    # 没成功的写操作也记，且标成失败
    failed = engineer.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": {"steps": []}})
    assert failed.status_code == 422
    entry = admin.get("/api/hub/audit", params={"username": "eng1", "action": "新建流程"}).json()["items"][0]
    assert entry["success"] is False and entry["ip"], "记录里带来源地址"
    # 操作对象：从响应里摘的名称与编号，不带请求体
    published = next(row for row in rows if row["action"] == "登记维修")
    assert published["target"] == "SN-1" and published["detail"]["params"] == {}
    # 日志按操作名筛选；超期的会被清掉
    assert admin.get("/api/hub/audit", params={"action": "越权访问（已拒绝）"}).json()["total"] == len(denied)
    db.execute(
        "INSERT INTO console_audit(created_at, username, action, target, success) VALUES ('2020-01-01T00:00:00.000Z', "
        "'old', '发布流程', 'x', 1)"
    )
    assert prune_audit(db, days=365) == 1
    assert all(row["username"] != "old" for row in admin.get("/api/hub/audit").json()["items"])


def test_login_failures_are_throttled_and_logged(tmp_path):
    """登录失败限流默认开启：同一来源同一账号连续输错后暂时拒绝（429），不连累别的账号；登录成功 / 失败都进操作日志。"""
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        for _ in range(8):
            assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"}).status_code == 401
        blocked = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
        assert client.post("/api/auth/login", json={"username": "operator", "password": "wrong-password"}).status_code == 401
        rows = db.all("SELECT username, action, success, ip FROM console_audit ORDER BY id")
        assert [(row["username"], row["action"], row["success"]) for row in rows] == (
            [("admin", "登录失败", 0)] * 8 + [("operator", "登录失败", 0)]), "被限流挡下的那次没有再记"
        assert rows[0]["ip"], "登录失败记下来源地址"


# ---------- 固件 ----------


def test_firmware_upload_verify_and_delete(hub):
    """上传即释放：文件按内容进仓库、清单进变更日志；被流程引用时不能删；同名换内容就是新版本。"""
    client, ctx, db = hub.client, hub.ctx, hub.db
    sha = hashlib.sha256(FIRMWARE_BYTES).hexdigest()

    meta = {"product_model": "PROD-1", "component": "主控"}
    uploaded = client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_hub_console_api"}, params={
        "name": "C:\\firmware\\main.bin", "version": "1.0.0", **meta,
    }, content=FIRMWARE_BYTES)
    assert uploaded.status_code == 201, uploaded.text
    entry = uploaded.json()["firmware"]
    assert (entry["name"], entry["version"], entry["sha256"], entry["size"], entry["component"], entry["released_by"]) == (
        "main.bin", "1.0.0", sha, len(FIRMWARE_BYTES), "主控", "admin")
    assert ctx.firmware.has(sha) and uploaded.json()["revision"] > 0
    listing = client.get("/api/firmware").json()
    assert [(row["name"], row["file_ok"], row["used_by"]) for row in listing] == [("main.bin", True, [])]

    # 同样的内容与元信息再传一次：幂等，不产生新版本
    repeated = client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_hub_console_api"}, params={"name": "main.bin", "version": "1.0.0", **meta},
                           content=FIRMWARE_BYTES).json()
    assert repeated["revision"] == uploaded.json()["revision"]

    flow_id = create_flow(client, definition(firmware="main.bin"))["id"]
    assert publish(client, flow_id).status_code == 200
    assert client.get("/api/firmware").json()[0]["used_by"] == ["整机测试"]
    assert client.post("/api/firmware/main.bin/verify").json()["ok"] is True
    assert client.delete("/api/firmware/main.bin").status_code == 409

    # 同名换内容：终端拿到新的 sha256
    new_bytes = FIRMWARE_BYTES + b":00000001FF\n"
    new_sha = hashlib.sha256(new_bytes).hexdigest()
    replaced = upload_firmware(client, version="1.1.0", content=new_bytes).json()
    assert replaced["firmware"]["sha256"] == new_sha and replaced["revision"] > repeated["revision"]
    changes = [row for row in feed(client, hub.headers)["changes"] if row["entity"] == "firmware"]
    assert [row["revision"] for row in changes] == [uploaded.json()["revision"], replaced["revision"]]
    assert [row["payload"]["sha256"] for row in changes] == [new_sha] * 2, "载荷取当前内容"

    # 文件被改动 / 丢失时校验能查出来
    path = ctx.firmware.path_for(new_sha)
    original = path.read_bytes()
    path.write_bytes(b"tampered")
    assert client.post("/api/firmware/main.bin/verify").status_code == 409
    path.write_bytes(original)
    ctx.firmware.discard(new_sha)
    lost = client.post("/api/firmware/main.bin/verify")
    assert lost.status_code == 409 and "固件文件丢失" in lost.json()["detail"]
    assert client.get("/api/firmware").json()[0]["file_ok"] is False
    assert upload_firmware(client, version="1.1.0", content=new_bytes).status_code == 201, "重新上传即可恢复"

    # 同一份内容用两个名字发布只存一个文件；删掉其中一个名字文件还在
    boot_bytes = b"bootloader-image"
    boot_a = upload_firmware(client, "boot_a.bin", "2.0", boot_bytes).json()["firmware"]["sha256"]
    assert upload_firmware(client, "boot_b.bin", "2.0", boot_bytes).json()["firmware"]["sha256"] == boot_a
    assert client.delete("/api/firmware/boot_a.bin").status_code == 200
    # main.bin 是同名两个版本（版本历史）：按去重后的固件名比对
    assert ctx.firmware.has(boot_a) and {row["name"] for row in client.get("/api/firmware").json()} == {
        "boot_b.bin", "main.bin"}
    # main.bin 换版本后，旧文件已经没有名字引用了：由清理任务删除（默认只清一个小时以前的）
    assert ctx.firmware.has(sha) and ctx.firmware.sweep_orphans(db.all) == 0
    assert ctx.firmware.sweep({new_sha, boot_a}, min_age_s=0) == 1 and not ctx.firmware.has(sha)
    assert ctx.firmware.has(new_sha) and ctx.firmware.has(boot_a)

    # 没人引用了才能删；删后清单与文件都没了，终端拉到删除
    since = feed(client, hub.headers)["next_since"]
    assert client.delete(f"/api/scripts/{flow_id}").status_code == 200
    gone = client.delete("/api/firmware/main.bin")
    assert gone.status_code == 200 and gone.json()["firmware"]["version"] == "1.1.0"
    assert not ctx.firmware.has(new_sha) and client.delete("/api/firmware/main.bin").status_code == 404
    pulled = feed(client, hub.headers, since)["changes"]
    assert [(row["entity"], row["key"], row["op"]) for row in pulled][-2:] == [
        ("flow", db.one("SELECT uid FROM flows WHERE id = ?", (flow_id,))["uid"], "delete"),
        ("firmware", "main.bin", "delete")]

    # 输入校验：名字要能当文件名、内容不能为空、版本必填
    assert upload_firmware(client, ".hidden", content=b"x").status_code == 422
    assert upload_firmware(client, "x.bin", content=b"").status_code == 422
    assert upload_firmware(client, "x.bin", version="").status_code == 422
    assert [(row["name"], row["version"], row["sha256"], row["used_by"], row["file_ok"])
            for row in client.get("/api/firmware").json()] == [("boot_b.bin", "2.0", boot_a, [], True)]

# ---------- 维修登记 ----------


def test_repairs_sync_and_codes(hub):
    """维修登记是主数据：保存即下发到终端并进变更日志（排在产品 / 工站 / 流程之后）；不良代码字典可改，用着的不能删。"""
    client, db = hub.client, hub.db
    seed_report(db, "RPT-R1", "SN-R1", "FAIL")

    created = client.post("/api/repairs", json={
        "sn": "SN-R1", "report_no": "RPT-R1", "defect_code": "COMM", "phenomenon": "不上电", "result": "FIXED",
        "minutes": 30, "operator": "王工",
    })
    assert created.status_code == 201, created.text
    repair = created.json()
    # 带上报告号：产品 / 工站 / 流程按报告自动填
    assert (repair["id"], repair["product_model"], repair["station_code"], repair["flow_uid"], repair["report_no"]) == (
        1, "PROD-1", "ST-A", "flow_1", "RPT-R1")
    assert (repair["created_by"], repair["defect_name"], repair["product_name"], repair["station_name"]) == (
        "admin", "通讯异常", "产品一", "A 工站")
    assert (repair["result"], repair["minutes"], repair["operator"]) == ("FIXED", 30, "王工")
    second = client.post("/api/repairs", json={"sn": "SN-R2", "defect_code": "SPINDLE"}).json()
    assert (second["result"], second["product_model"], second["defect_name"]) == ("PENDING", "", "主轴异常")
    assert client.post("/api/repairs", json={"sn": "SN-R3", "result": "BOGUS"}).status_code == 422
    assert client.post("/api/repairs", json={"sn": "SN-X", "report_no": "NOPE"}).status_code == 404

    listing = client.get("/api/repairs").json()
    assert listing["total"] == 2 and [row["sn"] for row in listing["items"]] == ["SN-R2", "SN-R1"]
    assert client.get("/api/repairs", params={"result": "FIXED"}).json()["total"] == 1
    assert client.get("/api/repairs", params={"sn": "R2"}).json()["total"] == 1
    assert client.get("/api/repairs", params={"defect_code": "SPINDLE", "product_model": "", "station": ""}).json()[
        "total"] == 1
    assert client.get("/api/repairs", params={"station": "ST-A"}).json()["total"] == 1
    assert client.get("/api/repairs", params={"date_from": "bad"}).status_code == 422
    today = (datetime.now(UTC) + timedelta(hours=8)).strftime("%Y-%m-%d")
    assert client.get("/api/repairs", params={"date_from": today}).json()["total"] == 2
    assert client.get("/api/repairs", params={"date_to": "2000-01-01"}).json()["total"] == 0

    # 只更新带上的字段；登记人与登记时间不变
    updated = client.put(f"/api/repairs/{second['id']}", json={"result": "SCRAP", "minutes": 15})
    assert (updated.json()["result"], updated.json()["minutes"], updated.json()["created_by"], updated.json()["defect_code"]
            ) == ("SCRAP", 15, "admin", "SPINDLE")
    assert updated.json()["created_at"] == second["created_at"]
    assert client.put("/api/repairs/999", json={"result": "SCRAP"}).status_code == 404
    assert client.delete(f"/api/repairs/{second['id']}").status_code == 200
    assert client.get("/api/repairs").json()["total"] == 1 and client.get(f"/api/repairs/{second['id']}").status_code == 404

    changes = feed(client, hub.headers)["changes"]
    # 每行带实体的当前状态：2 号改过又删了，它的三行读出来都是“已删除”
    assert [(row["key"], row["op"]) for row in changes if row["entity"] == "repair"] == [
        ("1", "upsert"), ("2", "delete"), ("2", "delete"), ("2", "delete")]
    order = list(dict.fromkeys(row["entity"] for row in changes))
    assert order == ["product", "station", "repair"], "维修排在产品 / 工站 / 流程之后，终端按这个顺序应用"

    codes = client.get("/api/repair-codes").json()
    assert [row["code"] for row in codes][:3] == ["APPEARANCE", "ELECTRICAL", "MOTION"]
    assert next(row for row in codes if row["code"] == "COMM")["in_use"] == 1
    # 全量保存：没出现在列表里的编码删除；仍被维修记录用到的保留并提示
    saved = client.put("/api/repair-codes", json={"items": [{"code": "NEW_ONE", "name": "新类型", "sort": 1}]})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert (body["kept_in_use"], body["removed"]) == (
        ["COMM"], sorted(row["code"] for row in codes if row["code"] != "COMM"))
    assert [row["code"] for row in body["items"]] == ["NEW_ONE", "COMM"]
    assert body["items"][1]["in_use"] == 1 and body["message"].endswith("没有删除")
    # 编码不分大小写：按小写提交也是更新原编码（名称变了，历史记录按编码仍然对得上）
    renamed = client.put("/api/repair-codes", json={"items": [
        {"code": "new_one", "name": "新类型", "sort": 1},
        {"code": "comm", "name": "通讯不良", "category": "电气", "sort": 5},
    ]}).json()
    assert [(row["code"], row["name"], row["sort"]) for row in renamed["items"]] == [
        ("NEW_ONE", "新类型", 1), ("COMM", "通讯不良", 5)]
    assert renamed["removed"] == [] and renamed["kept_in_use"] == []
    assert client.get("/api/repairs").json()["items"][0]["defect_name"] == "通讯不良"
    assert client.put("/api/repair-codes", json={"items": [{"code": "bad code", "name": "x"}]}).status_code == 422
    assert client.put("/api/repair-codes", json={"items": [{"code": "A", "name": "x"}, {"code": "A", "name": "y"}]}
                      ).status_code == 409
    assert client.put("/api/repair-codes", json={"items": [{"code": "B", "name": ""}]}).status_code == 422
    # 看板的维修统计里不良代码排行用字典里的名称
    manual = client.get("/api/hub/dashboard", params={"range": "24h"}).json()["repairs"]["manual"]
    assert (manual["total"], manual["defects"]) == (1, [{"code": "COMM", "name": "通讯不良", "count": 1}])


# ---------- 报告与回收站 ----------


def report_world(hub, count: int = 3) -> Any:
    """种几份报告并落报告文件。"""
    storage = hub.ctx.storage_for("")
    seed_flow(hub.db, "flow_1", "整机测试")
    numbers = []
    for index in range(count):
        report_no, sn = f"RPT-{chr(ord('A') + index)}", f"SN-{chr(ord('A') + index)}"
        seed_report(hub.db, report_no, sn, finished_at=ago(minutes=10 - index))
        relative, _sha, _size = storage.save_report(report_no, {"report_no": report_no, "sn": sn, "operator": "tester", "items": []})
        # 读报告文件按库里存的 artifact_path 走：种数据时把真实路径写回报告行
        hub.db.execute("UPDATE reports SET artifact_path = ? WHERE report_no = ?", (relative, report_no))
        numbers.append(report_no)
    return storage, numbers


def test_reports_trash_and_cloud_forwarding(hub):
    """报告查询对所有登录用户开放；移入回收站 / 恢复 / 彻底删除 / 清空仅管理员，状态变化随上行日志同步到云端。"""
    client, db = hub.client, hub.db
    storage, numbers = report_world(hub)

    listing = client.get("/api/reports").json()
    assert listing["total"] == 3
    first = listing["items"][0]
    assert (first["report_no"], first["id"], first["station"], first["script_name"], first["script_version"], first["site"]) == (
        "RPT-C", "RPT-C", "ST-A", "整机测试", 1, "")
    assert client.get("/api/reports", params={"sn": "SN-A"}).json()["total"] == 1
    assert client.get("/api/reports", params={"status": "FAIL"}).json()["total"] == 0
    assert client.get("/api/reports", params={"status": "X"}).status_code == 422
    assert client.get("/api/reports", params={"station": "ST-A", "limit": 2, "offset": 1}).json()["items"][0][
        "report_no"] == "RPT-B"
    # 日期筛选按统计口径的时区（东八区）；种子是 10~8 分钟前，北京日切 00:00~00:10 内可能跨到昨天，
    # 这里按种子的真实东八区日期算期望值，不在日切窗口内硬断言全部落在“今天”
    rows = db.all("SELECT finished_at FROM reports")
    newest_day = max((datetime.fromisoformat(r["finished_at"]) + timedelta(hours=8)).strftime("%Y-%m-%d") for r in rows)
    expected_on_day = sum(
        1 for r in rows if (datetime.fromisoformat(r["finished_at"]) + timedelta(hours=8)).strftime("%Y-%m-%d") == newest_day
    )
    assert expected_on_day >= 1
    assert client.get("/api/reports", params={"date_from": newest_day}).json()["total"] == expected_on_day
    assert client.get("/api/reports", params={"date_to": "2000-01-01"}).json()["total"] == 0

    detail = client.get("/api/reports/RPT-A").json()
    assert (detail["sn"], detail["operator"], detail["station"], detail["report_no"]) == ("SN-A", "tester", "ST-A", "RPT-A")
    download = client.get("/api/reports/RPT-A/download")
    assert download.status_code == 200 and download.headers["content-type"].startswith("application/json")
    assert client.get("/api/reports/NOPE").status_code == 404

    assert client.get("/api/reports", params={"deleted": "true"}).json()["total"] == 0
    trashed = client.delete("/api/reports/RPT-A")
    assert trashed.status_code == 200 and trashed.json()["report"]["deleted_by"] == "admin"
    assert client.delete("/api/reports/RPT-A").status_code == 409
    revision = client.get("/api/reports?deleted=true&include_revision=true").json()["trash_revision"]
    assert client.get("/api/reports").json()["total"] == 2
    assert [row["report_no"] for row in client.get("/api/reports", params={"deleted": "true"}).json()["items"]] == ["RPT-A"]
    # 回收站里的报告工程师看不到
    client.post("/api/auth/users", json={"username": "eng1", "display_name": "工程师", "role": "engineer",
                                         "password": PASSWORD})
    engineer = login_as(hub.app, "eng1", PASSWORD)
    assert engineer.get("/api/reports").status_code == 200
    assert engineer.get("/api/reports/RPT-A").status_code == 404
    assert engineer.get("/api/reports", params={"deleted": "true"}).status_code == 403

    # 回收站里的报告不计入看板
    dashboard = client.get("/api/hub/dashboard", params={"range": "24h"}).json()
    assert dashboard["kpis"]["tests"] == 2

    restored = client.post("/api/reports/RPT-A/restore")
    assert restored.status_code == 200 and client.get("/api/reports").json()["total"] == 3
    assert client.post("/api/reports/RPT-A/restore").status_code == 409
    assert client.delete("/api/reports/RPT-A/purge").status_code == 409, "只能彻底删除回收站里的"

    # 启用云端上报后，回收站的变化记进上行日志（云端跟着变），并且等对应的运行包先送达
    enabled = client.put("/api/hub/uplink/config", json={"enabled": True, "url": "http://127.0.0.1:9/cloud", "token": "tok"})
    assert enabled.status_code == 200, enabled.text
    client.delete("/api/reports/RPT-C")
    assert client.post("/api/reports/empty-trash", params={
        "expected_count": 1, "expected_revision": revision,
    }).status_code == 409
    queued = db.all("SELECT kind, entity_key, payload_json, depends_on FROM sync_outbox WHERE kind = 'report.state' "
                    "ORDER BY id")
    assert [(row["entity_key"], row["depends_on"]) for row in queued] == [("RPT-C:delete", "run_RPT-C")]
    assert json.loads(queued[0]["payload_json"])["action"] == "delete"
    client.post("/api/reports/RPT-C/restore")
    client.delete("/api/reports/RPT-A")
    purged = client.delete("/api/reports/RPT-A/purge")
    assert purged.status_code == 200
    assert db.one("SELECT report_no FROM reports WHERE report_no = 'RPT-A'", ()) is None
    assert not storage.exists(storage.relative_path("RPT-A"))
    client.delete("/api/reports/RPT-B")
    assert client.post("/api/reports/empty-trash?expected_count=2").status_code == 409
    assert storage.exists(storage.relative_path("RPT-B"))
    emptied = client.post("/api/reports/empty-trash")
    assert emptied.json()["count"] == 1
    # 剩下的是恢复回来的 RPT-C
    assert [row["report_no"] for row in client.get("/api/reports").json()["items"]] == ["RPT-C"]
    assert not storage.exists(storage.relative_path("RPT-B"))
    keys = [row["entity_key"] for row in db.all("SELECT entity_key FROM sync_outbox WHERE kind = 'report.state' ORDER BY id")]
    assert keys == ["RPT-C:delete", "RPT-C:restore", "RPT-A:delete", "RPT-A:purge", "RPT-B:delete", "RPT-B:purge"]
    # 启用之前的那次移入回收站没有记（那时还没开上报）；上面 RPT-A 的 delete 是启用之后的那次
    assert keys.count("RPT-A:delete") == 1


def test_report_file_missing_is_gone_not_server_error(hub):
    """数据库里还有记录、报告文件已经不在服务器上了（清理磁盘、迁移时丢了文件）：
    详情与下载返回 410 并说明原因，不是 500；报告列表里仍能看到这份记录。"""
    client = hub.client
    storage, _numbers = report_world(hub, count=2)
    storage.discard_report(storage.relative_path("RPT-A"))

    detail = client.get("/api/reports/RPT-A")
    assert detail.status_code == 410 and "RPT-A" in detail.json()["detail"]
    download = client.get("/api/reports/RPT-A/download")
    assert download.status_code == 410
    # 文件还在的另一份不受影响；列表按数据库记录列出，两份都在
    assert client.get("/api/reports/RPT-B").status_code == 200
    assert client.get("/api/reports/RPT-B/download").status_code == 200
    assert client.get("/api/reports").json()["total"] == 2
    # 文件丢了不影响删除（进回收站只改数据库记录）
    assert client.delete("/api/reports/RPT-A").status_code == 200


def test_comm_items_catalog(hub):
    """通讯项目录：内置协议项 + 登记的自定义项 + 流程里引用过的；不进变更日志；被流程引用的自定义项不能删。"""
    client, db = hub.client, hub.db
    items = client.get("/api/comm-items").json()
    assert [row["name"] for row in items if row["builtin"]] == list(DEFAULT_PROTOCOL_CONFIGS)
    assert all(row["label"] for row in items)

    created = client.post("/api/comm-items", json={"protocol": "serial", "label": "串口-主板"})
    assert created.status_code == 201 and created.json()["item"] == {
        "name": "serial_2", "protocol": "serial", "label": "串口-主板"}
    assert client.post("/api/comm-items", json={"protocol": "serial", "label": "重复用名"}).json()["item"]["name"] == "serial_3"
    assert client.post("/api/comm-items", json={"name": "serial", "protocol": "serial", "label": "x"}).status_code == 409
    assert client.post("/api/comm-items", json={"name": "my_item", "protocol": "nope", "label": "x"}).status_code == 422
    assert client.post("/api/comm-items", json={"name": "1bad", "protocol": "serial", "label": "x"}).status_code == 422
    assert client.put("/api/comm-items/serial_2", json={"label": "主板串口"}).json()["label"] == "主板串口"
    assert client.put("/api/comm-items/nope", json={"label": "x"}).status_code == 404
    entry = next(row for row in client.get("/api/comm-items").json() if row["name"] == "serial_2")
    assert (entry["label"], entry["managed"], entry["protocol"], entry["used_by"]) == ("主板串口", True, "serial", 0)

    # 流程引用了目录外的通讯项：列出来并标上被几个流程用到；引用了目录里的就不能删
    document = definition()
    document["steps"][0]["comm"] = "uart_board"
    assert publish(client, create_flow(client, document)["id"]).status_code == 200
    bound = definition()
    bound["steps"][0]["comm"] = "serial_2"
    assert publish(client, create_flow(client, bound)["id"]).status_code == 200
    items = {row["name"]: row for row in client.get("/api/comm-items").json()}
    protocol = document["steps"][0]["protocol"]
    assert (items["uart_board"]["protocol"], items["uart_board"]["used_by"], items["uart_board"]["managed"]) == (
        protocol, 1, False)
    assert items["serial_2"]["used_by"] == 1
    assert client.delete("/api/comm-items/serial_2").status_code == 409
    # 通讯项目录不进变更日志（终端应用流程时自行补建）
    assert db.one("SELECT COUNT(*) AS count FROM changes WHERE key IN ('serial_2', 'serial_3')")["count"] == 0
    assert client.delete("/api/comm-items/serial_3").status_code == 200
    assert client.delete("/api/comm-items/serial_3").status_code == 404
    assert "serial_3" not in {row["name"] for row in client.get("/api/comm-items").json()}


def test_import_table_template_and_parse(hub):
    """导入模板能下载；上传的表格被解析成流程定义（不保存）；不是表格的文件 422。"""
    client = hub.client
    template = client.get("/api/scripts/import-table/template")
    assert template.status_code == 200
    assert template.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "filename*=UTF-8''" in template.headers["content-disposition"]
    parsed = client.post("/api/scripts/import-table", content=template.content)
    assert parsed.status_code == 200, parsed.text
    assert {"sheet", "sheets", "definition", "errors"} <= set(parsed.json())
    assert isinstance(parsed.json()["definition"].get("steps"), list) and parsed.json()["definition"]["steps"]
    assert client.post("/api/scripts/import-table", content=b"").status_code == 422
    assert client.post("/api/scripts/import-table", content=b"not a spreadsheet").status_code == 422


def test_export_table_on_hub(hub):
    """Hub 控制台也能导出 v1 流程 Excel：按已保存流程（有草稿导出草稿）与按编辑器草稿 POST，均可再导入。"""
    from testsystem.flow_table import import_table

    client = hub.client
    document = definition()
    flow = create_flow(client, document)
    exported = client.get(f"/api/scripts/{flow['id']}/export-table")
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "filename*=UTF-8''" in exported.headers["content-disposition"]
    back = import_table(exported.content)
    assert back["valid"] is True, back["errors"]
    assert back["definition"]["name"] == document["name"]
    assert len(back["definition"]["steps"]) == len(document["steps"])

    # 编辑器草稿（含未保存修改）直接导出，不落库
    draft = copy.deepcopy(document)
    draft["steps"][0]["name"] = "改过的名字"
    response = client.post("/api/scripts/export-table", json={"definition": draft})
    assert response.status_code == 200, response.text
    assert import_table(response.content)["definition"]["steps"][0]["name"] == "改过的名字"

    v2 = {"schema_version": 2, "name": "控制流", "product_model": "PROD-1", "variables": {}, "subflows": {},
          "steps": [{"id": "t1", "name": "测试项", "type": "test", "on_fail": "stop", "protocol": "simulator",
                     "timeout_ms": 5000, "retries": 0, "actions": [{"type": "sleep", "duration_ms": 1}]}]}
    assert client.post("/api/scripts/export-table", json={"definition": v2}).status_code == 422
    assert client.get("/api/scripts/999999/export-table").status_code == 404


# ---------- 云端：只读 ----------


def test_cloud_role_is_read_only(tmp_path):
    """云端汇总服务：查询按站点可用（合并时带站点编号），写接口一律 403；没有固件接口。"""
    with make_cloud(tmp_path) as (client, ctx):
        tokens = {"huaibei": add_site(client, "huaibei", "淮北工厂"), "shenzhen": add_site(client, "shenzhen", "深圳工厂")}
        for code, token in tokens.items():
            handshake(client, token, "*", f"hub_{code}_000001")
        seed_flow(ctx.data_for("huaibei"), "flow_hb", "淮北流程")
        # 深圳站点库里编号相同的另一条流程（数字 id 是各站点库自己分配的，跨站点不保证唯一）
        shared_id = ctx.data_for("huaibei").one("SELECT id FROM flows WHERE uid = 'flow_hb'")["id"]
        ctx.data_for("shenzhen").execute(
            "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
            "content_hash, revision, updated_at) VALUES ('flow_sz', ?, '深圳流程', 'PROD-1', '', 1, 1, '{}', 'x', 1, "
            "'2026-12-12T00:00:00.000Z')",
            (shared_id,),
        )
        listing = client.get("/api/scripts").json()
        assert [(row["name"], row["site"], row["published"]) for row in listing] == [
            ("淮北流程", "huaibei", True), ("深圳流程", "shenzhen", True)]
        assert client.get("/api/scripts", params={"site": "shenzhen"}).json()[0]["name"] == "深圳流程"
        flow_id = listing[0]["id"]
        assert client.get(f"/api/scripts/{flow_id}").status_code == 409, "两个站点都有这个编号：要指定站点"
        assert client.get(f"/api/scripts/{flow_id}", params={"site": "huaibei"}).json()["name"] == "淮北流程"
        assert client.get("/api/repairs").json()["total"] == 0
        assert client.get("/api/repair-codes").json()[0]["code"] == "APPEARANCE"
        assert client.get("/api/reports").json()["total"] == 0
        assert "simulator" in {row["name"] for row in client.get("/api/comm-items").json()}

        attempts = [
            ("post", "/api/scripts", {"json": {"definition": definition()}}),
            ("post", "/api/scripts/export-table", {"json": {"definition": definition()}}),
            ("post", "/api/mes/products", {"json": {"code": "X-1", "name": "x"}}),
            ("put", "/api/mes/stations/ST-A", {"json": {"enabled": False}}),
            ("delete", "/api/mes/stations/ST-A", {}),
            ("post", "/api/repairs", {"json": {"sn": "SN-1"}}),
            ("put", "/api/repair-codes", {"json": {"items": []}}),
            ("delete", "/api/repairs/1", {}),
            ("delete", "/api/reports/RPT-1", {}),
            ("post", "/api/reports/RPT-1/restore", {}),
            ("post", "/api/reports/empty-trash", {}),
            ("post", "/api/comm-items", {"json": {"protocol": "serial", "label": "x"}}),
        ]
        for method, path, kwargs in attempts:
            response = getattr(client, method)(path, **kwargs)
            assert response.status_code == 403, (method, path, response.text)
            assert "只读" in response.json()["detail"]
        assert upload_firmware(client).status_code == 404
        assert client.get("/api/firmware").status_code == 404
        assert ctx.data_for("huaibei").one("SELECT COUNT(*) AS count FROM flows")["count"] == 1


# ---------- 旧库升级 ----------


def test_old_hub_database_gets_flow_step_count(tmp_path):
    """旧库的流程表没有 step_count 列：启动时补列，并按已有的流程定义回填一次；之后不再改写。"""
    path = tmp_path / "old-hub.db"
    database = HubDatabase(path)
    database.initialize()
    with database.session() as connection:
        connection.execute("ALTER TABLE flows DROP COLUMN step_count")
    database.execute(
        "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
        "content_hash, revision, updated_at) VALUES ('flow_old', 1, '旧流程', 'P-1', '', 1, 1, ?, 'x', 1, "
        "'2026-01-01T00:00:00.000Z')",
        (json.dumps(definition()),),
    )
    database.initialize()
    assert database.one("SELECT step_count FROM flows WHERE uid = 'flow_old'")["step_count"] == len(DEFAULT_SCRIPT["steps"])
    database.execute("UPDATE flows SET step_count = 7 WHERE uid = 'flow_old'")
    database.initialize()
    assert database.one("SELECT step_count FROM flows WHERE uid = 'flow_old'")["step_count"] == 7


def test_unpublished_flow_numeric_id_never_reused(hub):
    """未发布流程硬删后，数字 id 不复用给后来的流程；发布分配新号也不复用。"""
    client = hub.client
    first = create_flow(client, definition(name="临时未发布A"))
    first_id = first["id"]
    assert client.delete(f"/api/scripts/{first_id}").status_code == 200

    second = create_flow(client, definition(name="新建B"))
    assert second["id"] > first_id
    assert client.get(f"/api/scripts/{first_id}").status_code == 404

    # 触发 _upsert_flow 新行分配（终端推送 / 新 uid 落库）
    from testsystem.hub.master import next_flow_numeric_id
    with hub.db.transaction() as connection:
        allocated = next_flow_numeric_id(connection)
    assert allocated > second["id"]


def test_comm_items_response_matches_terminal_shape_and_frame_preview_auth(hub) -> None:
    from testsystem.hub.features import allowed

    items = hub.client.get("/api/comm-items").json()
    assert items and all(
        "summary" in item and "connection" in item["summary"]
        and item["protocol_label"] and "driver_available" in item
        and "managed" in item and "used_by" in item
        for item in items
    )
    demo_frame = {
        "fields": [
            {"type": "hex", "value": "AA 55"},
            {"type": "uint16", "value": "${cmd}"},
            {"type": "checksum", "algorithm": "sum8"},
        ]
    }
    preview = hub.client.post("/api/comm/frame-preview", json={"frame": demo_frame, "variables": {"cmd": 1}})
    assert preview.status_code == 200 and preview.json()["error"] == "" and preview.json()["length"] == 5
    missing = hub.client.post("/api/comm/frame-preview", json={"frame": demo_frame, "variables": {}})
    assert missing.status_code == 200 and missing.json()["error"]

    engineer = {"role": "engineer", "features": ["scripts"]}
    assert allowed(engineer, "POST", "/api/comm/frame-preview") is True
    assert not allowed({"role": "operator", "features": []}, "POST", "/api/comm/frame-preview")


def test_discard_unpublished_draft_removes_shell_and_published_keeps_version(hub) -> None:
    client = hub.client
    draft_flow = create_flow(client, definition(name="未发布草稿"))
    assert draft_flow["version"] == 0
    discarded = client.post(f"/api/scripts/{draft_flow['id']}/draft/discard")
    assert discarded.status_code == 200 and discarded.json().get("deleted") is True
    assert client.get(f"/api/scripts/{draft_flow['id']}").status_code == 404
    assert all(item["id"] != draft_flow["id"] for item in client.get("/api/scripts").json())

    pub = create_flow(client, definition(name="已发布流程"))
    assert publish(client, pub["id"]).status_code == 200
    current_version = client.get(f"/api/scripts/{pub['id']}").json()["version"]
    modified = definition(name="已发布流程-草稿改动")
    assert client.put(f"/api/scripts/{pub['id']}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": modified}).status_code == 200
    resp = client.post(f"/api/scripts/{pub['id']}/draft/discard")
    assert resp.status_code == 200 and resp.json()["flow"]["version"] == current_version
    assert client.get(f"/api/scripts/{pub['id']}").status_code == 200
    summary = next(item for item in client.get("/api/scripts").json() if item["id"] == pub["id"])
    assert summary["version"] == current_version and summary["has_draft"] is False


def test_hub_draft_save_allows_incomplete_but_publish_validates(hub) -> None:
    flow = create_flow(hub.client, definition(name="草稿先存"))
    bad = definition(name="草稿先存-半成品")
    bad["steps"][0]["actions"].append({"type": "not_a_real_action"})
    saved = hub.client.put(f"/api/scripts/{flow['id']}", headers={"X-Change-Note": "Regression: test_hub_console_api"}, json={"definition": bad})
    assert saved.status_code == 200, saved.text
    assert hub.client.get(f"/api/scripts/{flow['id']}").json()["has_draft"] is True
    rejected = publish(hub.client, flow["id"])
    assert rejected.status_code == 422


def test_firmware_in_use_cleanup_is_deferred_after_delete(hub, monkeypatch):
    from pathlib import Path

    upload = hub.client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_hub_console_api"}, params={
        "name": "busy.bin", "version": "1", "product_model": "PROD-1", "component": "controller",
    }, content=FIRMWARE_BYTES)
    assert upload.status_code == 201
    store = hub.ctx.firmware
    sha = upload.json()["firmware"]["sha256"]
    path = store.path_for(sha)
    original = Path.unlink

    def in_use(self, *args, **kwargs):
        if self == path:
            raise PermissionError("download in progress")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", in_use)
        response = hub.client.delete("/api/firmware/busy.bin")
        assert response.status_code == 200
        assert response.json()["revision"] > upload.json()["revision"]
        assert path.exists()
        assert hub.client.get("/api/firmware").json() == []
    assert store.sweep(set(), min_age_s=0) == 1
    assert not path.exists()
