"""Hub 同步协议与实时状态：长轮询、终端心跳、在测产品、维修记录实体、旧库迁移、统计时区。"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, flow_payload, handshake, login, make_device, make_hub, product_payload
from testsystem.hub.app import create_app
from testsystem.hub.config import utc_offset_minutes
from testsystem.hub.dashboard import range_bounds
from testsystem.hub.database import DEFAULT_REPAIR_CODES, HubDatabase
from testsystem.hub.live import OFFLINE_AFTER_S, build_live
from testsystem.hub.master import ENTITY_ORDER, apply_relayed_changes, load_changes
from testsystem.hub.notify import ChangeNotifier
from testsystem.hub.storage import ArtifactStorage
from testsystem.utils import utc_now


def push_product(client: TestClient, headers: dict[str, str], code: str = "PROD-1") -> int:
    """以终端身份推一个产品，返回它的 revision。"""
    response = client.post(
        "/api/v1/master/push",
        headers=headers,
        json={"entity": "product", "key": code, "payload": product_payload(code)},
    )
    assert response.status_code == 200, response.text
    return response.json()["revision"]


# ---------- 长轮询 ----------


def test_pull_waits_for_new_master_data_and_returns_at_once(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))

        # 没有新变更：等满 wait 才返回空列表，游标不动
        started = time.monotonic()
        idle = client.get("/api/v1/master/changes?since=0&wait=1", headers=headers)
        assert time.monotonic() - started >= 0.9
        assert idle.json() == {"changes": [], "next_since": 0, "latest": 0, "has_more": False}

        # 挂起期间有人发布主数据：不用等超时，立刻带着新变更返回
        def publish() -> None:
            time.sleep(0.4)
            push_product(client, headers)

        publisher = threading.Thread(target=publish, daemon=True)
        publisher.start()
        started = time.monotonic()
        woken = client.get("/api/v1/master/changes?since=0&wait=10", headers=headers)
        elapsed = time.monotonic() - started
        publisher.join(10)
        assert [item["entity"] for item in woken.json()["changes"]] == ["product"]
        assert elapsed < 5, f"有变更时应当被立刻唤醒，而不是等满 10 秒（实际 {elapsed:.1f} 秒）"
        assert woken.json()["next_since"] == woken.json()["latest"] == 1

        # 终端拿到的游标被记下来（“已下发到几台”按它算）；已经追平的终端再拉不会把游标改小
        cursor = "SELECT master_cursor FROM device_status WHERE station_code = 'ST-A'"
        assert db.one(cursor)["master_cursor"] == 1
        client.get("/api/v1/master/changes?since=0", headers=headers)
        assert db.one(cursor)["master_cursor"] == 1
        assert db.one("SELECT master_cursor FROM device_status WHERE station_code = 'ST-B'") is None


def test_pull_is_paged_and_tells_when_more_is_waiting(tmp_path):
    _db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        for code in ("PROD-1", "PROD-2", "PROD-3"):
            push_product(client, headers, code)

        page = client.get("/api/v1/master/changes?since=0&limit=2", headers=headers).json()
        assert [item["key"] for item in page["changes"]] == ["PROD-1", "PROD-2"]
        assert (page["next_since"], page["latest"], page["has_more"]) == (2, 3, True)

        started = time.monotonic()
        rest = client.get("/api/v1/master/changes?since=2&limit=2&wait=5", headers=headers).json()
        assert time.monotonic() - started < 4, "有变更可返回时不该挂起等待"
        assert [item["key"] for item in rest["changes"]] == ["PROD-3"]
        assert (rest["next_since"], rest["has_more"]) == (3, False)

        assert client.get("/api/v1/master/changes?since=3&wait=-1", headers=headers).status_code == 422
        assert client.get("/api/v1/master/changes?since=3", headers={}).status_code == 401


def test_notifier_wakes_waiters_across_threads():
    """notify() 在工作线程里被调用，等待者在事件循环线程上：要能跨线程唤醒，超时返回 False。"""
    notifier = ChangeNotifier()
    outcome: dict[str, bool] = {}

    async def scenario() -> None:
        waiter = asyncio.ensure_future(notifier.wait_change(5, 5.0))
        await asyncio.sleep(0.05)
        assert notifier.waiting() == 1
        threading.Thread(target=lambda: notifier.notify(6)).start()  # 工作线程里提交变更
        outcome["woken"] = await waiter
        # 已经通知过的版本比 since 新：通知错过了也直接返回，不用再等
        assert await notifier.wait_change(5, 5.0) is True
        outcome["timeout"] = await notifier.wait_change(6, 0.05)
        assert await notifier.wait_change(6, 0) is False, "wait=0 不等待"

    asyncio.run(scenario())
    assert outcome == {"woken": True, "timeout": False}
    assert notifier.waiting() == 0


# ---------- 心跳与实时状态 ----------


def test_heartbeat_feeds_the_live_view(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token_a, token_b = make_device(client, "ST-A", "一号台"), make_device(client, "ST-B")
        headers_a, headers_b = device_headers(token_a), device_headers(token_b)
        handshake(client, token_a, "ST-A", "dev_aaaaaaaaa")
        handshake(client, token_b, "ST-B", "dev_bbbbbbbbb")
        revision = push_product(client, headers_a)

        beat = client.post(
            "/api/v1/status",
            headers=headers_a,
            json={
                "device_id": "dev_aaaaaaaaa",
                "app_version": "9.9.9",
                "master_cursor": revision,
                "queue": 2,
                "sent_at": utc_now(),
                "run": {
                    "run_id": "run_1",
                    "sn": "SN-001",
                    "product_model": "PROD-1",
                    "flow_uid": "flow_test_1",
                    "flow_name": "整机测试",
                    "started_at": utc_now(),
                    "elapsed_ms": 12000,
                    "total": 39,
                    "done": 10,
                    "passed": 9,
                    "failed": 1,
                    "current_item": "主轴运转检测",
                },
            },
        )
        assert beat.status_code == 200, beat.text
        assert beat.json()["ok"] is True and beat.json()["latest_revision"] == revision

        # 另一台空闲、还没拉到最新主数据
        idle = client.post("/api/v1/status", headers=headers_b, json={"device_id": "dev_bbbbbbbbb", "master_cursor": 0})
        assert idle.status_code == 200, idle.text

        live = client.get("/api/hub/live")
        assert live.status_code == 200, live.text
        view = live.json()
        assert view["supported"] is True and view["latest_revision"] == revision
        terminal_a = next(item for item in view["terminals"] if item["station_code"] == "ST-A")
        assert terminal_a["name"] == "一号台" and terminal_a["app_version"] == "9.9.9"
        assert terminal_a["online"] and terminal_a["state"] == "testing" and terminal_a["synced"]
        assert terminal_a["queue"] == 2 and terminal_a["last_seen_s"] is not None
        assert terminal_a["run"]["sn"] == "SN-001" and terminal_a["run"]["progress"] == 26
        terminal_b = next(item for item in view["terminals"] if item["station_code"] == "ST-B")
        assert terminal_b["online"] and terminal_b["state"] == "idle" and not terminal_b["synced"]
        assert terminal_b["run"] is None and terminal_b["queue"] == 0
        assert view["summary"] == {
            "total": 2, "enabled": 2, "online": 2, "offline": 0, "testing": 1, "aging": 0, "debug": 0, "flash": 0,
            "idle": 1, "synced": 1,
        }
        # 在测产品表：带工站
        assert [(item["sn"], item["station_code"], item["station_name"]) for item in view["testing"]] == [
            ("SN-001", "ST-A", "一号台")
        ]
        assert view["aging"] == []

        # 实时页要登录才能看
        assert TestClient(app).get("/api/hub/live").status_code == 401


def test_terminal_goes_offline_without_heartbeat_and_hides_stale_run(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")
        handshake(client, token, "ST-A", "dev_aaaaaaaaa")
        heartbeat = {
            "device_id": "dev_aaaaaaaaa",
            "run": {"run_id": "run_1", "sn": "SN-001", "total": 10, "done": 3},
            "aging": {
                "job_id": "job_1",
                "name": "整机老化",
                "channels": [
                    {"channel_no": 1, "sn": "SN-001", "status": "RUNNING", "cycle": 12, "cycles": 100},
                    {"channel_no": 2, "sn": "SN-002", "status": "FAIL", "cycle": 7, "cycles": 100},
                ],
            },
        }
        assert client.post("/api/v1/status", headers=device_headers(token), json=heartbeat).status_code == 200

        # 同一台终端既报了在测又报了老化：状态按“在测”展示，老化概况照常带着
        fresh = build_live(db, db)
        assert fresh["terminals"][0]["state"] == "testing"
        assert fresh["summary"]["aging"] == 0 and len(fresh["aging"]) == 1
        assert (fresh["aging"][0]["running"], fresh["aging"][0]["failed"]) == (1, 1)

        later = build_live(db, db, now=datetime.now(UTC) + timedelta(seconds=OFFLINE_AFTER_S + 1))
        terminal = later["terminals"][0]
        assert terminal["online"] is False and terminal["state"] == "offline"
        assert terminal["run"] is None and terminal["aging"] is None, "离线终端不能还显示成在测"
        assert terminal["last_seen_s"] >= OFFLINE_AFTER_S
        assert later["summary"]["offline"] == 1 and later["testing"] == [] and later["aging"] == []

        # 只报老化（没有在测）的终端是“老化”状态
        aging_only = {**heartbeat, "run": None}
        client.post("/api/v1/status", headers=device_headers(token), json=aging_only)
        aged = build_live(db, db)
        assert aged["terminals"][0]["state"] == "aging" and aged["summary"]["aging"] == 1
        assert aged["testing"] == [] and aged["aging"][0]["name"] == "整机老化"

        # 停用的终端即使刚刚还有心跳也算离线；重新启用后恢复
        assert client.put("/api/hub/devices/ST-A/enabled", json={"enabled": False}).status_code == 200
        disabled = build_live(db, db)["terminals"][0]
        assert disabled["enabled"] is False and disabled["online"] is False
        assert client.put("/api/hub/devices/ST-A/enabled", json={"enabled": True}).status_code == 200
        assert build_live(db, db)["terminals"][0]["online"] is True


def test_heartbeat_checks_token_and_device_binding(tmp_path):
    _db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")
        handshake(client, token, "ST-A", "dev_aaaaaaaaa")
        headers = device_headers(token)
        assert client.post("/api/v1/status", json={"run": {"sn": "SN-1"}}).status_code == 401

        # 另一台终端拿同一个 token 报状态：与握手一样拒绝（token 已经绑定到第一台）
        assert client.post("/api/v1/status", headers=headers, json={"device_id": "dev_other_9999"}).status_code == 409
        # 不带 device_id 的心跳是允许的（token 本身已经证明身份）
        assert client.post("/api/v1/status", headers=headers, json={}).status_code == 200

        # 停用后 token 立即失效
        client.put("/api/hub/devices/ST-A/enabled", json={"enabled": False})
        assert client.post("/api/v1/status", headers=headers, json={}).status_code == 401


def test_cloud_role_has_no_terminal_heartbeat(tmp_path):
    """实时状态只在厂内 Hub 上有：云端没有终端直连，站点接入账号报状态直接拒绝。"""
    _db, app = make_hub(tmp_path, role="cloud", sites_dir=tmp_path / "sites")
    with TestClient(app) as client:
        login(client)
        token = client.post("/api/hub/sites", json={"code": "huaibei"}).json()["token"]
        rejected = client.post("/api/v1/status", headers=device_headers(token), json={"run": {"sn": "SN-1"}})
        assert rejected.status_code == 403
        view = client.get("/api/hub/live").json()
        assert view["supported"] is False and view["terminals"] == [] and view["testing"] == []
        assert isinstance(view["data_revision"], int), "云端也带数据代数，返回的形状与厂内一致"


# ---------- 维修记录 ----------


def repair_payload(sn: str, **changes) -> dict:
    return {
        "sn": sn,
        "product_model": "PROD-1",
        "station_code": "ST-A",
        "flow_uid": "flow_test_1",
        "report_no": "RPT-1",
        "defect_code": "SPINDLE",
        "phenomenon": "主轴异响",
        "cause": "轴承磨损",
        "action": "更换主轴轴承",
        "parts": "轴承 6902ZZ",
        "operator": "张工",
        "result": "FIXED",
        "minutes": 30,
        **changes,
    }


def test_repair_records_are_master_data(tmp_path):
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    assert [row["code"] for row in db.all("SELECT code FROM repair_codes ORDER BY sort")] == [
        code for code, _name, _category, _sort in DEFAULT_REPAIR_CODES
    ], "首次建库时预置不良代码"

    first = ctx.apply(db, "repair", "", payload=repair_payload("SN-001"), actor="engineer")
    second = ctx.apply(db, "repair", "", payload=repair_payload("SN-002", result="SCRAP"))
    third = ctx.apply(db, "repair", "", payload=repair_payload("SN-003", result=""))
    assert (first["key"], second["key"], third["key"]) == ("1", "2", "3")
    row = db.one("SELECT * FROM repairs WHERE id = 1")
    assert (row["result"], row["minutes"], row["created_by"], row["defect_code"]) == ("FIXED", 30, "engineer", "SPINDLE")
    assert db.one("SELECT result FROM repairs WHERE id = 3")["result"] == "PENDING", "没填结果 = 处理中"

    # 并发基线：不带（或带旧的）revision 修改一条已有记录会被拒，响应里带远端内容
    with pytest.raises(HTTPException) as conflict:
        ctx.apply(db, "repair", "1", payload=repair_payload("SN-001", minutes=45))
    assert conflict.value.status_code == 409 and conflict.value.detail["remote"]["payload"]["minutes"] == 30

    updated = ctx.apply(db, "repair", "1", payload=repair_payload("SN-001", minutes=45), base_revision=first["revision"])
    assert updated["revision"] > first["revision"] and updated["key"] == "1"
    assert db.one("SELECT minutes FROM repairs WHERE id = 1")["minutes"] == 45

    # 字段校验：没有 SN、结果不在枚举里、工时不是数字、编号不是数字
    for key, payload in (
        ("", {"sn": "   "}),
        ("", {"sn": "SN-1", "result": "WHATEVER"}),
        ("", {"sn": "SN-1", "minutes": "半天"}),
        ("abc", repair_payload("SN-1")),
    ):
        with pytest.raises(HTTPException) as rejected:
            ctx.apply(db, "repair", key, payload=payload)
        assert rejected.value.status_code == 422
    assert db.one("SELECT COUNT(*) AS n FROM repairs")["n"] == 3

    # 变更日志：新建、新建、新建、修改；维修排在流程之后应用
    changes = load_changes(db, 0, 50)["changes"]
    assert [(item["entity"], item["key"]) for item in changes] == [("repair", "1"), ("repair", "2"), ("repair", "3"), ("repair", "1")]
    payload = changes[-1]["payload"]
    assert (payload["id"], payload["minutes"], payload["result"], payload["deleted"]) == (1, 45, "FIXED", False)
    assert ENTITY_ORDER == ("firmware", "product", "station", "flow", "user", "repair")

    # 删除是软删除（看板统计随即不再计入），同样要带并发基线
    with pytest.raises(HTTPException):
        ctx.apply(db, "repair", "2", "delete", base_revision=0)
    tombstone = ctx.apply(db, "repair", "2", "delete", base_revision=second["revision"])
    assert db.one("SELECT deleted_at FROM repairs WHERE id = 2")["deleted_at"]
    last = load_changes(db, 0, 50)["changes"][-1]
    assert (last["entity"], last["key"], last["op"], last["revision"]) == ("repair", "2", "delete", tombstone["revision"])


def test_repairs_reach_the_cloud_and_apply_idempotently(tmp_path):
    hub_db, hub_app = make_hub(tmp_path / "factory")
    cloud_db = HubDatabase(tmp_path / "cloud" / "sites" / "factory" / "hub.db")
    cloud_db.initialize(accounts=())
    ctx = hub_app.state.context
    created = ctx.apply(hub_db, "repair", "", payload=repair_payload("SN-001", result="SCRAP"), actor="quality")
    batch = load_changes(hub_db, 0, 50)["changes"]

    result = apply_relayed_changes(cloud_db, batch)
    assert result == {"applied": 1, "skipped": 0, "failed": [], "latest": created["revision"]}
    row = cloud_db.one("SELECT * FROM repairs WHERE id = 1")
    assert (row["sn"], row["result"], row["created_by"]) == ("SN-001", "SCRAP", "quality")
    assert row["created_at"] == hub_db.one("SELECT created_at FROM repairs WHERE id = 1")["created_at"], "登记时间原样带走"

    # 同一批再报一次：已经应用过，跳过且不重复
    assert apply_relayed_changes(cloud_db, batch)["skipped"] == 1
    assert cloud_db.one("SELECT COUNT(*) AS n FROM repairs")["n"] == 1

    # 改了之后再报：云端跟着更新
    updated = ctx.apply(hub_db, "repair", "1", payload=repair_payload("SN-001", result="FIXED"), base_revision=created["revision"])
    assert apply_relayed_changes(cloud_db, load_changes(hub_db, created["revision"], 50)["changes"])["applied"] == 1
    assert cloud_db.one("SELECT result FROM repairs WHERE id = 1")["result"] == "FIXED"

    # 删掉之后再报：云端落墓碑（看板统计不再计入）
    final = ctx.apply(hub_db, "repair", "1", "delete", base_revision=updated["revision"])
    relayed = apply_relayed_changes(cloud_db, load_changes(hub_db, updated["revision"], 50)["changes"])
    assert relayed["applied"] == 1 and relayed["latest"] == final["revision"]
    assert cloud_db.one("SELECT deleted_at FROM repairs WHERE id = 1")["deleted_at"]


# ---------- 旧库升级 ----------


def test_old_flows_table_gets_numeric_ids(tmp_path):
    path = tmp_path / "hub.db"
    HubDatabase(path).initialize()
    with HubDatabase(path).session() as connection:
        connection.executescript(
            # 退回升级前的形状（没有 id 列，uid 是主键），并放进两条旧流程
            "CREATE TABLE flows_v1 (uid TEXT PRIMARY KEY, name TEXT NOT NULL, product_model TEXT NOT NULL, "
            "station_code TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, "
            "definition_json TEXT NOT NULL, content_hash TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL, deleted_at TEXT);"
            "DROP TABLE flows; ALTER TABLE flows_v1 RENAME TO flows;"
            "INSERT INTO flows(uid, name, product_model, station_code, version, enabled, definition_json, content_hash, "
            "revision, updated_at) VALUES ('flow_old_b', '乙', 'P', '', 1, 1, '{}', 'b', 2, '2026-01-01T00:00:00.000Z'), "
            "('flow_old_a', '甲', 'P', '', 1, 1, '{}', 'a', 1, '2026-01-01T00:00:00.000Z');"
        )
    upgraded = HubDatabase(path)
    upgraded.initialize()
    # 旧行按 rowid 回填出唯一的数字 id，索引建好；重复启动是空操作
    assert [(row["uid"], row["id"]) for row in upgraded.all("SELECT uid, id FROM flows ORDER BY id")] == [
        ("flow_old_b", 1), ("flow_old_a", 2)
    ]
    assert upgraded.one("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_hub_flows_id'") is not None
    upgraded.initialize()
    assert upgraded.one("SELECT COUNT(*) AS n FROM flows")["n"] == 2

    # 新发布的流程从现有最大号往后分配，不与旧流程撞号
    app = create_app(upgraded, storage=ArtifactStorage(tmp_path / "artifacts"), firmware_root=tmp_path / "fw")
    flow = flow_payload()
    app.state.context.apply(upgraded, "flow", flow["uid"], payload=flow)
    assert upgraded.one("SELECT id FROM flows WHERE uid = 'flow_test_1'")["id"] == 3


# ---------- 时区与统计口径 ----------


def test_dashboard_day_follows_configured_offset_not_server_timezone(tmp_path):
    assert utc_offset_minutes() == 480, "没有配置文件时按东八区"
    conf = tmp_path / "testsystem-hub.conf"
    conf.write_text("[hub]\nsite_code = 'huaibei'\nutc_offset_minutes = 0\n", encoding="utf-8")
    assert utc_offset_minutes(SimpleNamespace(config_path=conf)) == 0
    conf.write_text("[hub]\nutc_offset_minutes = 'abc'\n", encoding="utf-8")
    assert utc_offset_minutes(SimpleNamespace(config_path=conf)) == 480, "配错了回退到东八区"
    conf.write_text("[hub]\nutc_offset_minutes = 9999\n", encoding="utf-8")
    assert utc_offset_minutes(SimpleNamespace(config_path=conf)) == 14 * 60, "限制在 UTC-12 ~ UTC+14"

    now = datetime(2026, 12, 12, 16, 30, tzinfo=UTC)  # 北京时间 12 月 13 日 00:30
    today = range_bounds("today", now, offset_minutes=480)
    assert (today["since"], today["until"], today["count"]) == (
        datetime(2026, 12, 12, 16, 0, tzinfo=UTC), datetime(2026, 12, 13, 16, 0, tzinfo=UTC), 24
    )
    utc_day = range_bounds("today", now, offset_minutes=0)
    assert (utc_day["since"], utc_day["until"]) == (
        datetime(2026, 12, 12, 0, 0, tzinfo=UTC), datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    )
    with pytest.raises(HTTPException):
        range_bounds("yesterday")


# ---------- 看板即时刷新用的数据代数 ----------


def test_live_tells_when_new_test_data_has_arrived(tmp_path):
    """实时状态带统计数据代数：心跳不算新数据（代数不变），运行包到达才变；看板带着自己算时的代数。

    控制台每 4 秒读一次实时状态，代数比手里那份看板的新就立刻重新拉看板，测试一结束指标就更新。
    """
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        from test_hub_ingest_api import run_payload

        login(client)
        token = make_device(client, "ST-A")
        headers = device_headers(token)
        handshake(client, token, "ST-A", "dev_aaaaaaaaa")
        station = client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "station", "key": "ST-A", "payload": {"code": "ST-A", "name": "A 工站", "enabled": True}},
        )
        assert station.status_code == 200, station.text

        before = client.get("/api/hub/live").json()["data_revision"]
        beat = client.post("/api/v1/status", headers=headers, json={"device_id": "dev_aaaaaaaaa", "master_cursor": 0})
        assert beat.status_code == 200, beat.text
        assert client.get("/api/hub/live").json()["data_revision"] == before, "心跳不产生统计数据"

        ingested = client.post("/api/v1/ingest/run", headers=headers, json=run_payload())
        assert ingested.status_code == 200, ingested.text
        after = client.get("/api/hub/live").json()["data_revision"]
        assert after > before

        dashboard = client.get("/api/hub/dashboard").json()
        assert dashboard["data_revision"] == after and dashboard["kpis"]["tests"] == 1
