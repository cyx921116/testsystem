"""云端汇总服务与厂内 Hub 上报：站点接入、主数据/测试数据转发、补传历史报告、权限与登录限流。

链路是 终端 → 厂内 Hub → 云端。前半段用 TestClient 直接调 Hub 接口；后半段把 Hub 出站请求
（``HubClient._send``）直接送进云端的 TestClient，不依赖网络——另有一条测试起真实的 uvicorn
服务端，验证 urllib 这条真实 HTTP 路径。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import pytest
import uvicorn
from fastapi.testclient import TestClient

from testsystem.compiler import DEFAULT_SCRIPT, compile_script
from testsystem.database import Database
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.master import apply_relayed_changes
from testsystem.hub.schema import SCHEMA_VERSION
from testsystem.hub.storage import ArtifactStorage
from testsystem.hub.uplink import UplinkManager, pending_relay
from testsystem.hubsync.client import HubClient, HubResponseError, HubUnreachable
from testsystem.utils import sha256_json, utc_now


class World:
    """一台厂内 Hub + 一个云端汇总服务，各自独立的数据库与数据目录。"""

    def __init__(self, tmp_path):
        hub_dir = tmp_path / "hub"
        cloud_dir = tmp_path / "cloud"
        self.hub_db = HubDatabase(hub_dir / "hub.db")
        self.hub_app = create_app(
            self.hub_db, storage=ArtifactStorage(hub_dir / "artifacts"), uplink_autostart=False
        )
        self.cloud_db = HubDatabase(cloud_dir / "hub.db")
        self.cloud_app = create_app(
            self.cloud_db,
            storage=ArtifactStorage(cloud_dir / "artifacts"),
            role="cloud",
            sites_dir=cloud_dir / "sites",
        )
        self.hub = TestClient(self.hub_app)
        self.cloud = TestClient(self.cloud_app)
        self.hub.__enter__()
        self.cloud.__enter__()
        login(self.hub)
        login(self.cloud)
        #: 云端各站点的数据库（按需取）
        self.sites_dir = cloud_dir / "sites"

    def close(self) -> None:
        self.cloud.__exit__(None, None, None)
        self.hub.__exit__(None, None, None)

    @property
    def uplink(self) -> UplinkManager:
        return self.hub_app.state.uplink

    def site_db(self, code: str) -> HubDatabase:
        return HubDatabase(self.sites_dir / code / "hub.db")

    def add_site(self, code: str, name: str = "") -> str:
        response = self.cloud.post("/api/hub/sites", json={"code": code, "name": name or code})
        assert response.status_code == 201, response.text
        return response.json()["token"]

    def connect(self, code: str = "huaibei") -> str:
        """云端登记站点，并把 token 填到 Hub 的「云端上报」配置里（启用）。"""
        token = self.add_site(code)
        saved = self.hub.put(
            "/api/hub/uplink/config",
            json={"enabled": True, "url": "https://cloud.example.com", "token": token},
        )
        assert saved.status_code == 200, saved.text
        return token

    def add_terminal(self, station: str, device_id: str = "") -> dict[str, str]:
        """在 Hub 上登记一台终端，返回它的 Bearer 请求头。

        给了 ``device_id`` 就先握手：正式的终端上传数据前一定握过手，设备 ID 绑在 token 上——
        服务器靠它认“这份报告是不是这台终端自己传的”。
        """
        response = self.hub.post("/api/hub/devices", json={"station_code": station})
        assert response.status_code == 201, response.text
        headers = {"Authorization": f"Bearer {response.json()['token']}"}
        if device_id:
            handshake = self.hub.post("/api/v1/handshake", headers=headers, json={"device_id": device_id})
            assert handshake.status_code == 200, handshake.text
        return headers

    def flush(self, limit: int = 200) -> None:
        """手动驱动上报线程的循环体，直到队列清空。"""
        for _ in range(limit):
            if self.uplink.run_once() in {"idle", "disabled"}:
                return
        raise AssertionError("上报队列在限定轮数内没有清空")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    instance = World(tmp_path)
    # 假网络：Hub 的出站请求不走出进程，直接转给云端的 TestClient
    monkeypatch.setattr(HubClient, "_send", lambda client, method, path, payload=None: _relay(instance, client, method, path, payload))
    yield instance
    instance.close()


def _relay(instance: World, client: HubClient, method: str, path: str, payload) -> tuple[int, object]:
    """和真实的 HubClient._send 行为一致：2xx 返回响应体，非 2xx 抛 HubResponseError 并取出 detail。"""
    headers = {"Authorization": f"Bearer {client.token}"} if client.token else {}
    response = instance.cloud.request(method, path, json=payload, headers=headers)
    text = response.text
    data = json.loads(text) if text else None
    if 200 <= response.status_code < 300:
        return response.status_code, data
    detail = data.get("detail") if isinstance(data, dict) and "detail" in data else data
    message = (detail.get("message") or json.dumps(detail, ensure_ascii=False)) if isinstance(detail, dict) else str(detail or response.reason_phrase)
    raise HubResponseError(response.status_code, message, detail)


def login(client: TestClient, username: str = "admin", password: str = "admin123") -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def push_master(client: TestClient, headers: dict[str, str], entity: str, key: str, payload: dict, **extra) -> dict:
    body = {"entity": entity, "key": key, "base_revision": 0, "payload": payload, **extra}
    response = client.post("/api/v1/master/push", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def flow_payload(name: str = "测试流程", version: int = 1) -> dict:
    definition = json.loads(json.dumps(DEFAULT_SCRIPT))
    definition["name"] = name
    definition["product_model"] = "PROD-1"
    definition["station_code"] = "ST-A"
    return {
        "uid": "flow_test_1",
        "name": name,
        "product_model": "PROD-1",
        "station_code": "ST-A",
        "version": version,
        "enabled": True,
        "definition": compile_script(definition),
    }


def seed_master(client: TestClient, headers: dict[str, str], station: str = "ST-A") -> None:
    """模拟一台终端把产品、工站、流程推到 Hub。"""
    push_master(client, headers, "product", "PROD-1", {"code": "PROD-1", "name": "产品一", "enabled": True})
    push_master(client, headers, "station", station, {"code": station, "name": "A 工站", "enabled": True})
    push_master(client, headers, "flow", "flow_test_1", flow_payload())


def run_payload(report_no: str, station: str = "ST-A", sn: str = "SN-1", status: str = "PASS") -> dict:
    now = utc_now()
    return {
        "batch_id": f"run-{report_no}",
        "device": {},
        "run": {
            "id": f"run_{report_no}",
            "station": station,
            "sn": sn,
            "product_model": "PROD-1",
            "flow_uid": "flow_test_1",
            "flow_version": 1,
            "status": status,
            "operator": "tester",
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
            "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": "PROD-1", "steps": []},
        },
        "items": [{"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": "PASS", "duration_ms": 100}],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no,
            "status": status,
            "summary": {"passed": 1, "failed": 0},
            "report_json": {"report_no": report_no, "sn": sn, "status": status, "items": ["电压", "电流"]},
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1000,
        },
    }


def ingest_run(client: TestClient, headers: dict[str, str], report_no: str, **kwargs) -> None:
    """模拟一台终端向 Hub 上传一次运行的完整运行包。"""
    response = client.post("/api/v1/ingest/run", headers=headers, json=run_payload(report_no, **kwargs))
    assert response.status_code == 200, response.text


# ---------- 云端：站点与接入账号 ----------


def test_cloud_health_reports_role_and_creates_only_admin(world):
    health = world.cloud.get("/api/health").json()
    assert (health["service"], health["role"], health["status"]) == ("hub", "cloud", "ok")
    users = [row["username"] for row in world.cloud_db.all("SELECT username FROM users")]
    assert users == ["admin"], "公网服务不该留带公开初始密码的 operator 账号"
    assert world.hub_db.one("SELECT COUNT(*) AS n FROM users")["n"] == 2, "厂内 Hub 的默认账号不变"


def test_admin_page_assets_are_always_revalidated(world):
    """管理页的脚本/样式要带 no-cache：否则浏览器按启发式规则缓存，升级后旧脚本连新接口容易出错。

    轻量管理页保留在 /legacy（资源在 /legacy-static）；控制台产物（/static）与它同一套缓存规则。
    """
    for client in (world.hub, world.cloud):
        script = client.get("/legacy-static/app.js")
        assert script.status_code == 200, script.text[:200]
        assert script.headers["cache-control"] == "no-cache"
        assert client.get("/").headers["cache-control"] == "no-cache"
        legacy = client.get("/legacy")
        assert legacy.status_code == 200 and legacy.headers["cache-control"] == "no-cache"
        assert "/legacy-static/app.js" in legacy.text
        again = client.get("/legacy-static/app.js", headers={"If-None-Match": script.headers["etag"]})
        assert again.status_code == 304, "内容没变时重新确认应该是 304，不重复下载"


def test_console_page_replaces_legacy_index_when_built(tmp_path, monkeypatch):
    """有控制台构建产物（hub.html）时首页返回控制台；没有产物时回退到轻量管理页。

    产物目录由 TESTSYSTEM_CONSOLE_DIR 指定，在启动时确定。
    """
    build = tmp_path / "console"
    (build / "assets").mkdir(parents=True)
    (build / "hub.html").write_text("<!doctype html><title>console</title>", encoding="utf-8")
    (build / "assets" / "hub-abc.js").write_text("console.log(1)", encoding="utf-8")

    def app_for(name: str, role: str):
        directory = tmp_path / name
        return create_app(
            HubDatabase(directory / "hub.db"), storage=ArtifactStorage(directory / "artifacts"),
            role=role, sites_dir=directory / "sites", uplink_autostart=False,
        )

    for role in ("hub", "cloud"):
        monkeypatch.setenv("TESTSYSTEM_CONSOLE_DIR", str(build))
        with TestClient(app_for(f"{role}-built", role)) as client:
            page = client.get("/")
            assert page.status_code == 200 and "console" in page.text, page.text[:200]
            assert page.headers["cache-control"] == "no-cache"
            asset = client.get("/static/assets/hub-abc.js")
            assert asset.status_code == 200 and asset.headers["cache-control"] == "no-cache"
            assert "/legacy-static/app.js" in client.get("/legacy").text, "轻量管理页仍保留在 /legacy"
        monkeypatch.setenv("TESTSYSTEM_CONSOLE_DIR", str(tmp_path / "missing"))
        with TestClient(app_for(f"{role}-bare", role)) as client:
            page = client.get("/")
            assert page.status_code == 200 and "/legacy-static/app.js" in page.text, "没有控制台产物时回退到轻量管理页"
    monkeypatch.delenv("TESTSYSTEM_CONSOLE_DIR")


def test_hub_role_stays_single_site_even_with_sites_dir(tmp_path):
    """厂内 Hub 即使传了 sites_dir 也还是单站：按站点取库的接口不能被带到云端分支上去
    （以前会 404“站点编号不合法：''”），更不会在 sites/ 下建出站点目录。"""
    app = create_app(
        HubDatabase(tmp_path / "hub.db"), storage=ArtifactStorage(tmp_path / "artifacts"),
        role="hub", sites_dir=tmp_path / "sites", uplink_autostart=False,
    )
    with TestClient(app) as client:
        login(client)
        response = client.get("/api/firmware")
        assert response.status_code == 200, response.text
        assert client.get("/api/hub/dashboard").status_code == 200
    assert not (tmp_path / "sites").exists()


def test_site_token_scope_and_station_isolation(world):
    huaibei = world.add_site("huaibei", "淮北工厂")
    shenzhen = world.add_site("shenzhen", "深圳工厂")

    # 站点接入账号握手：工站编号是“整个站点”，请求里带什么工站都不算冲突
    handshake = world.cloud.post(
        "/api/v1/handshake", headers={"Authorization": f"Bearer {huaibei}"}, json={"device_id": "hub_huaibei_01"}
    )
    assert handshake.status_code == 200, handshake.text
    assert handshake.json()["site_code"] == "huaibei"
    assert handshake.json()["station_code"] == "*"

    # 两个站点可以有同名工站、同一份主数据，互不干扰
    for token, site, station_name in ((huaibei, "huaibei", "淮北的 ST-A"), (shenzhen, "shenzhen", "深圳的 ST-A")):
        headers = {"Authorization": f"Bearer {token}"}
        assert world.cloud.post(
            "/api/v1/ingest/flash",
            headers=headers,
            json={"station": "ST-A", "batch_id": "flash-1", "records": [{"local_id": 1, "sn": "SN-1", "ok": True}]},
        ).status_code == 200
    hub_row = world.site_db("huaibei").one("SELECT sn FROM flash_records WHERE station_code = 'ST-A'")
    assert hub_row["sn"] == "SN-1"
    assert world.site_db("shenzhen").one("SELECT COUNT(*) AS n FROM flash_records")["n"] == 1

    sites = world.cloud.get("/api/hub/sites").json()
    assert [item["code"] for item in sites] == ["huaibei", "shenzhen"]
    assert sites[0]["online"] is True and "token" not in json.dumps(sites)

    # 站点编号会当目录名用：路径穿越、非法字符一律拒绝；重复站点 409
    for bad in ("../evil", "a/b", "", ".hidden"):
        assert world.cloud.post("/api/hub/sites", json={"code": bad}).status_code == 422, bad
    assert world.cloud.post("/api/hub/sites", json={"code": "huaibei"}).status_code == 409
    assert not (world.sites_dir / "..").joinpath("evil").exists()

    # 未知站点的查询是 404，而不是悄悄落到别的站点
    assert world.cloud.get("/api/hub/reports?site=nope").status_code == 404

    # 停用站点接入后 token 立即失效；重置 token 后旧 token 失效
    assert world.cloud.put("/api/hub/sites/shenzhen/enabled", json={"enabled": False}).status_code == 200
    assert world.cloud.post(
        "/api/v1/handshake", headers={"Authorization": f"Bearer {shenzhen}"}, json={"device_id": "hub_sz_000001"}
    ).status_code == 401
    rotated = world.cloud.post("/api/hub/sites/huaibei/token").json()["token"]
    assert rotated != huaibei
    assert world.cloud.post(
        "/api/v1/handshake", headers={"Authorization": f"Bearer {huaibei}"}, json={"device_id": "hub_huaibei_01"}
    ).status_code == 401

    # token 绑定唯一一台 Hub：复制到另一台机器会被拒
    world.cloud.post("/api/v1/handshake", headers={"Authorization": f"Bearer {rotated}"}, json={"device_id": "hub_huaibei_01"})
    assert world.cloud.post(
        "/api/v1/handshake", headers={"Authorization": f"Bearer {rotated}"}, json={"device_id": "hub_other_9999"}
    ).status_code == 409


def test_account_kinds_cannot_cross_use_master_apis(world):
    site_token = world.add_site("huaibei")
    # 站点接入账号不能走终端的“并发基线”推送
    response = world.cloud.post(
        "/api/v1/master/push",
        headers={"Authorization": f"Bearer {site_token}"},
        json={"entity": "product", "key": "P", "payload": {"name": "P"}},
    )
    assert response.status_code == 403
    # 云端没有设备管理，也没有“云端上报”配置（它就是云端）
    assert world.cloud.get("/api/hub/devices").status_code == 404
    assert world.cloud.get("/api/hub/uplink").status_code == 404
    # 厂内 Hub 没有站点管理；普通终端 token 不能用变更日志上报接口
    assert world.hub.get("/api/hub/sites").status_code == 404
    terminal = world.add_terminal("ST-A")
    assert world.hub.post(
        "/api/v1/uplink/master", headers=terminal, json={"changes": []}
    ).status_code == 403


# ---------- 厂内 Hub → 云端：主数据与测试数据 ----------


def test_hub_relays_master_and_test_data_to_cloud(world):
    world.connect()
    # 这台终端登记在 ST-A，同时也给 ST-B 工位传数据（一台终端可以服务多个工位）
    terminal = world.add_terminal("ST-A", device_id="dev_terminal_a_01")
    seed_master(world.hub, terminal)
    push_master(world.hub, terminal, "station", "ST-B", {"code": "ST-B", "name": "B 工站", "enabled": True})
    ingest_run(world.hub, terminal, "RPT-0001")
    ingest_run(world.hub, terminal, "RPT-0002", station="ST-B", sn="SN-2", status="FAIL")
    world.hub.post(
        "/api/v1/ingest/report-state", headers=terminal, json={"report_no": "RPT-0002", "action": "delete"}
    )
    world.hub.post(
        "/api/v1/ingest/flash",
        headers=terminal,
        json={"station": "ST-A", "batch_id": "flash-7", "records": [{"local_id": 7, "sn": "SN-1", "ok": True}]},
    )
    world.hub.post(
        "/api/v1/ingest/aging",
        headers=terminal,
        json={
            "station": "ST-B",
            "batch_id": "aging-3",
            "job": {"id": "job-1", "name": "老化", "created_at": utc_now()},
            "channels": [{"job_id": "job-1", "channel_no": 1, "status": "RUNNING", "cycle_count": 1}],
            "cycles": [{"id": 3, "job_id": "job-1", "channel_no": 1, "cycle_no": 1, "status": "PASS", "started_at": utc_now()}],
        },
    )
    world.hub.post(
        "/api/v1/ingest/audit",
        headers=terminal,
        json={"station": "ST-A", "batch_id": "audit-9", "records": [{"local_id": 9, "action": "登录", "created_at": utc_now()}]},
    )

    # 终端数据到 Hub 的同时已经排进上报队列
    pending = world.hub_db.all("SELECT kind FROM sync_outbox WHERE acked_at IS NULL ORDER BY id")
    assert [row["kind"] for row in pending] == ["run", "run", "report.state", "flash.batch", "aging.batch", "audit.batch"]
    status = world.hub.get("/api/hub/uplink").json()
    assert status["config"] == {
        "enabled": True,
        "url": "https://cloud.example.com",
        "interval_seconds": 15,
        "timeout_seconds": 60,
        "verify_tls": True,
        "has_token": True,
    }
    assert status["pending_total"] == 6 and status["master_latest"] == 4

    world.flush()

    site = world.site_db("huaibei")
    # 主数据：内容与版本号都和厂内 Hub 一致
    assert site.one("SELECT name FROM products WHERE code = 'PROD-1'")["name"] == "产品一"
    assert site.one("SELECT revision FROM flows WHERE uid = 'flow_test_1'")["revision"] == 3
    assert site.one("SELECT MAX(revision) AS r FROM changes")["r"] == 4
    # 测试数据：原样转发，一份不少
    assert site.one("SELECT COUNT(*) AS n FROM test_runs")["n"] == 2
    assert site.one("SELECT COUNT(*) AS n FROM test_items")["n"] == 2
    assert site.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-0002'")["deleted_at"]
    assert site.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-0001'")["deleted_at"] is None
    assert site.one("SELECT sn FROM flash_records WHERE station_code = 'ST-A' AND local_id = 7")["sn"] == "SN-1"
    assert site.one("SELECT status FROM aging_cycles WHERE station_code = 'ST-B' AND local_id = 3")["status"] == "PASS"
    assert site.one("SELECT action FROM audit_logs WHERE local_id = 9")["action"] == "登录"
    # 云端报告与终端上传的逐字节一致，可以直接下载
    downloaded = world.cloud.get("/api/hub/reports/RPT-0001/download?site=huaibei")
    assert downloaded.status_code == 200
    assert downloaded.json() == run_payload("RPT-0001")["report"]["report_json"]

    # Hub 侧：队列清空、运行包文件删除、报告打上“已在云端”标记
    assert world.hub_db.one("SELECT COUNT(*) AS n FROM sync_outbox WHERE acked_at IS NULL")["n"] == 0
    assert not list((world.hub_db.path.parent / "sync-outbox").glob("*.json.gz"))
    assert world.hub_db.one("SELECT COUNT(*) AS n FROM reports WHERE cloud_synced_at IS NULL")["n"] == 0
    status = world.hub.get("/api/hub/uplink").json()
    assert status["master_cursor"] == 4 and status["site_code"] == "huaibei" and status["last_error"] == ""
    assert status["pending_total"] == 0 and status["cloud_version"]


def test_cloud_overview_and_cross_site_queries(world):
    world.connect("huaibei")
    terminal = world.add_terminal("ST-A")
    seed_master(world.hub, terminal)
    ingest_run(world.hub, terminal, "RPT-0001")
    world.flush()
    # 第二个站点直接往云端写（模拟另一个厂的 Hub），故意用相同的工站名与报告号
    shenzhen = world.add_site("shenzhen", "深圳工厂")
    headers = {"Authorization": f"Bearer {shenzhen}"}
    assert world.cloud.post("/api/v1/ingest/run", headers=headers, json=run_payload("RPT-0001")).status_code == 200
    assert world.cloud.post("/api/v1/ingest/run", headers=headers, json=run_payload("RPT-0002")).status_code == 200
    assert world.cloud.post(
        "/api/v1/uplink/master",
        headers=headers,
        json={"changes": [{"revision": 1, "entity": "product", "key": "P-SZ", "op": "upsert",
                          "payload": {"code": "P-SZ", "name": "深圳产品"}}]},
    ).status_code == 200

    overview = world.cloud.get("/api/hub/overview").json()
    assert overview["role"] == "cloud"
    assert overview["totals"]["sites"] == 2 and overview["totals"]["reports"] == 3
    assert overview["by_site"]["huaibei"]["reports"]["count"] == 1
    assert [item["code"] for item in overview["sites"]] == ["huaibei", "shenzhen"]
    assert world.cloud.get("/api/hub/overview?site=shenzhen").json()["by_site"]["shenzhen"]["reports"]["count"] == 2

    everything = world.cloud.get("/api/hub/reports").json()
    assert everything["total"] == 3
    assert sorted(item["site"] for item in everything["items"]) == ["huaibei", "shenzhen", "shenzhen"]
    finished = [item["finished_at"] for item in everything["items"]]
    assert finished == sorted(finished, reverse=True), "跨站点合并后仍按结束时间倒序"
    only = world.cloud.get("/api/hub/reports?site=shenzhen").json()
    assert only["total"] == 2 and {item["site"] for item in only["items"]} == {"shenzhen"}
    # 第二页（跨站点分页）
    page = world.cloud.get("/api/hub/reports?limit=2&offset=2").json()
    assert page["total"] == 3 and [item["report_no"] for item in page["items"]] == [
        item["report_no"] for item in everything["items"][2:]
    ]

    # 同一个报告号两个站点都有：不带站点就拒绝下载，带了就取对
    assert world.cloud.get("/api/hub/reports/RPT-0001/download").status_code == 409
    assert world.cloud.get("/api/hub/reports/RPT-0002/download").status_code == 200
    assert world.cloud.get("/api/hub/reports/RPT-0002/download?site=huaibei").status_code == 404

    master = world.cloud.get("/api/hub/master").json()
    assert {row["site"] for row in master["products"]} == {"huaibei", "shenzhen"}
    batches = world.cloud.get("/api/hub/batches").json()
    assert {row["site"] for row in batches} == {"huaibei", "shenzhen"}


def test_master_relay_is_incremental_and_idempotent(world):
    world.connect()
    terminal = world.add_terminal("ST-A")
    seed_master(world.hub, terminal)
    world.flush()
    site = world.site_db("huaibei")

    # 只推游标之后的变更：改流程名（版本 2）、删一个没被引用的产品
    push_master(world.hub, terminal, "product", "PROD-2", {"code": "PROD-2", "name": "产品二", "enabled": True})
    push_master(world.hub, terminal, "flow", "flow_test_1", flow_payload("改名后的流程", version=2), base_revision=3)
    push_master(world.hub, terminal, "product", "PROD-2", {}, op="delete", base_revision=4)
    assert world.uplink.status()["master_cursor"] == 3, "上报线程还没跑，游标不动"
    world.flush()
    assert site.one("SELECT name FROM flows WHERE uid = 'flow_test_1'")["name"] == "改名后的流程"
    assert site.one("SELECT version FROM flows WHERE uid = 'flow_test_1'")["version"] == 2
    assert site.one("SELECT deleted_at FROM products WHERE code = 'PROD-2'")["deleted_at"]
    assert site.one("SELECT MAX(revision) AS r FROM changes")["r"] == 6
    assert world.uplink.status()["master_cursor"] == 6

    # 模拟 Hub 从备份恢复（游标退回）：重发已应用过的变更，云端不多不少
    changes_before = site.one("SELECT COUNT(*) AS n FROM changes")["n"]
    world.hub_db.save_setting("uplink_state", {**world.hub_db.setting("uplink_state"), "master_cursor": 0})
    world.flush()
    assert site.one("SELECT COUNT(*) AS n FROM changes")["n"] == changes_before
    assert site.one("SELECT name FROM flows WHERE uid = 'flow_test_1'")["name"] == "改名后的流程"


def test_pending_relay_compacts_edits_and_splits_by_bytes(world):
    terminal = world.add_terminal("ST-A")
    for index in range(5):
        push_master(world.hub, terminal, "product", f"P-{index}", {"code": f"P-{index}", "name": f"产品{index}"})
    # 同一个产品再改 7 次：每次都要带上一次返回的并发基线
    base = 1
    for index in range(5, 12):
        base = push_master(
            world.hub, terminal, "product", "P-0", {"code": "P-0", "name": f"产品零改{index}"}, base_revision=base
        )["revision"]
    assert base == 12

    # 12 条变更日志只报 5 个实体（P-0 只报最新的一条），游标直接追到最新版本
    items, cursor, latest = pending_relay(world.hub_db, 0)
    assert len(items) == 5 and cursor == latest == 12
    assert next(item for item in items if item["key"] == "P-0")["payload"]["name"] == "产品零改11"

    # 字节上限很小：分多次报完，每次的游标只推进到已报出的实体，不丢也不重复
    seen: list[str] = []
    cursor = 0
    for _ in range(20):
        items, cursor, latest = pending_relay(world.hub_db, cursor, max_bytes=260)
        if not items:
            break
        seen.extend(f"{item['key']}@{item['revision']}" for item in items)
    assert cursor == 12 and len(seen) == 5 and len(set(seen)) == 5


def test_relay_skips_one_bad_change_and_applies_the_rest(world):
    db = world.site_db("huaibei")
    world.add_site("huaibei")
    result = apply_relayed_changes(
        db,
        [
            {"revision": 1, "entity": "product", "key": "P-1", "op": "upsert", "payload": {"code": "P-1", "name": "一"}},
            {"revision": 2, "entity": "flow", "key": "flow_x", "op": "upsert", "payload": {"name": "缺定义"}},
            {"revision": 3, "entity": "station", "key": "ST-1", "op": "upsert", "payload": {"code": "ST-1", "name": "工站"}},
        ],
    )
    assert (result["applied"], result["skipped"]) == (2, 0)
    assert [item["key"] for item in result["failed"]] == ["flow_x"]
    assert db.one("SELECT name FROM products WHERE code = 'P-1'")["name"] == "一"
    assert db.one("SELECT name FROM stations WHERE code = 'ST-1'")["name"] == "工站"
    assert [row["revision"] for row in db.all("SELECT revision FROM changes ORDER BY revision")] == [1, 3]


# ---------- 断网、凭据失效与补传 ----------


def test_connection_works_before_uplink_is_enabled(world):
    """「测试连接」只看地址和 token：填好就能先验证，不用先打开「启用」。"""
    assert world.hub.post("/api/hub/uplink/test").status_code == 422  # 什么都没填
    token = world.add_site("huaibei")
    saved = world.hub.put("/api/hub/uplink/config", json={"url": "https://cloud.example.com", "token": token})
    assert saved.status_code == 200 and saved.json()["enabled"] is False
    response = world.hub.post("/api/hub/uplink/test")
    assert response.status_code == 200, response.text
    assert response.json()["site_code"] == "huaibei"
    assert world.uplink.status()["config"]["enabled"] is False, "测试连接不应该顺手把上报打开"


def test_unreachable_cloud_keeps_queue_and_token_reset_does_not_drop_data(world, monkeypatch):
    world.connect()
    terminal = world.add_terminal("ST-A")
    world.flush()  # 先成功握手一次（之后 60 秒内复用），下面模拟的是“握手之后才断网”
    ingest_run(world.hub, terminal, "RPT-0001")

    def unreachable(client, method, path, payload=None):
        raise HubUnreachable("连接云端失败：模拟断网")

    monkeypatch.setattr(HubClient, "_send", unreachable)
    assert world.uplink.run_once() == "retry"
    row = world.hub_db.one("SELECT attempts, acked_at, next_attempt_at FROM sync_outbox")
    assert row["acked_at"] is None and row["attempts"] >= 1 and row["next_attempt_at"], "断网时数据必须留在队列里"
    assert (world.hub_db.path.parent / "sync-outbox" / "run_RPT-0001.json.gz").is_file()
    assert world.uplink.status()["last_error"] == "连接云端失败：模拟断网"
    assert world.uplink.run_once() == "idle", "退避期内不重复领取同一条"

    # 恢复网络，但 token 在云端被重置了：401 不能把数据当坏数据丢掉，要留着等 token 修好
    monkeypatch.setattr(
        HubClient, "_send", lambda *args, **kwargs: (_ for _ in ()).throw(HubResponseError(401, "设备 token 无效或设备已停用", "设备 token 无效或设备已停用"))
    )
    world.hub_db.execute("UPDATE sync_outbox SET next_attempt_at = NULL")
    assert world.uplink.run_once() == "retry"
    row = world.hub_db.one("SELECT acked_at, last_error FROM sync_outbox")
    assert row["acked_at"] is None and row["last_error"] == "设备 token 无效或设备已停用"
    assert world.uplink.status()["last_error"] == "设备 token 无效或设备已停用"
    assert world.hub_db.one("SELECT COUNT(*) AS n FROM sync_errors")["n"] == 0, "凭据问题不该记成坏数据"


def test_backfill_reports_that_predate_uplink(world):
    # 云端上报还没启用：Hub 照常收数据，但不记上报日志
    terminal = world.add_terminal("ST-A")
    ingest_run(world.hub, terminal, "RPT-0001")
    ingest_run(world.hub, terminal, "RPT-0002", sn="SN-2", status="FAIL")
    world.hub.post("/api/v1/ingest/report-state", headers=terminal, json={"report_no": "RPT-0002", "action": "delete"})
    assert world.hub_db.one("SELECT COUNT(*) AS n FROM sync_outbox")["n"] == 0
    assert world.uplink.status()["config"]["enabled"] is False

    world.connect()
    result = world.hub.post("/api/hub/uplink/backfill", json={}).json()
    assert (result["queued"], result["failed"]) == (2, 0)
    # 回收站里的报告先发运行包、再发“移入回收站”
    kinds = [row["kind"] for row in world.hub_db.all("SELECT kind FROM sync_outbox WHERE acked_at IS NULL ORDER BY id")]
    assert kinds == ["run", "run", "report.state"]
    again = world.hub.post("/api/hub/uplink/backfill", json={}).json()
    assert (again["queued"], again["skipped"]) == (0, 2), "已经在队列里的不重复排"

    world.flush()
    site = world.site_db("huaibei")
    assert site.one("SELECT COUNT(*) AS n FROM reports")["n"] == 2
    assert site.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-0002'")["deleted_at"]
    # 重新拼出来的运行包与原始终端上传的一致：报告哈希相同
    assert site.one("SELECT artifact_sha256 FROM reports WHERE report_no = 'RPT-0001'")["artifact_sha256"] == sha256_json(
        run_payload("RPT-0001")["report"]["report_json"]
    )
    assert world.uplink.status()["reports_unsynced"] == 0
    # 已经补过的不再排队；按天数筛选只影响范围
    assert world.hub.post("/api/hub/uplink/backfill", json={"days": 7}).json()["queued"] == 0


def test_disabling_uplink_stops_journaling_but_keeps_queued_data(world):
    world.connect()
    terminal = world.add_terminal("ST-A")
    ingest_run(world.hub, terminal, "RPT-0001")
    saved = world.hub.put("/api/hub/uplink/config", json={"enabled": False}).json()
    assert saved["enabled"] is False and saved["has_token"] is True
    ingest_run(world.hub, terminal, "RPT-0002")
    kinds = [row["entity_key"] for row in world.hub_db.all("SELECT entity_key FROM sync_outbox WHERE acked_at IS NULL")]
    assert kinds == ["run_RPT-0001"], "停用后新收的数据不记上报日志，已排队的保留"
    assert world.uplink.run_once() == "disabled"

    # 启用时地址和 token 必须齐全；token 只写不读
    world.hub.put("/api/hub/uplink/config", json={"token": ""})
    assert world.hub.put("/api/hub/uplink/config", json={"enabled": True}).status_code == 422
    assert "站点 token" in world.hub.put("/api/hub/uplink/config", json={"enabled": True}).json()["detail"]
    assert world.hub.put("/api/hub/uplink/config", json={"enabled": True, "url": "ftp://x"}).status_code == 422


# ---------- 权限与登录限流 ----------


def test_engineer_permissions_assigned_by_admin_on_hub_and_cloud(world):
    for client, label in ((world.hub, "hub"), (world.cloud, "cloud")):
        created = client.post(
            "/api/auth/users",
            json={"username": "viewer", "display_name": "查看者", "role": "engineer", "password": "viewer123"},
        )
        assert created.status_code == 201, label
        viewer = TestClient(client.app)
        login(viewer, "viewer", "viewer123")
        # 默认工程师：有数据与报告/主数据读取权限；系统概览与上报未分配，默认拒绝
        assert viewer.get("/api/hub/overview").status_code == 403
        assert viewer.get("/api/hub/reports").status_code == 200
        assert viewer.get("/api/hub/master").status_code == 200
        assert viewer.post("/api/hub/devices", json={"station_code": "X"}).status_code == 403
        assert viewer.post("/api/hub/sites", json={"code": "x"}).status_code == 403
        assert viewer.put("/api/hub/uplink/config", json={"enabled": False}).status_code == 403
        assert viewer.post("/api/auth/users", json={"username": "z", "display_name": "z", "role": "engineer", "password": "zzz12345"}).status_code == 403

        # 管理员分配 system、uplink、terminals 后立即可读；写权限同样按分配生效
        current = viewer.get("/api/auth/me").json()["user"]["features"]
        assert client.put("/api/auth/users/viewer/features", json={"features": current + ["system", "uplink", "terminals"]}).status_code == 200
        assert viewer.get("/api/hub/overview").status_code == 200
        uplink = viewer.get("/api/hub/uplink")
        assert uplink.status_code == (200 if label == "hub" else 404)
        if label == "hub":
            assert set(uplink.json()["config"]) == {"enabled", "url", "interval_seconds", "timeout_seconds", "verify_tls", "has_token"}
            # 未分配 sites 写权限时仍不能增站点；写权限同样按功能严格裁决
            assert viewer.post("/api/hub/sites", json={"code": "x"}).status_code == 403
        viewer.close()


def test_cloud_login_is_throttled_after_repeated_failures(world):
    body = {"username": "admin", "password": "wrong-password"}
    statuses = [world.cloud.post("/api/auth/login", json=body).status_code for _ in range(8)]
    assert statuses == [401] * 8
    blocked = world.cloud.post("/api/auth/login", json=body)
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    # 锁定期间即使密码对了也进不来（不再替攻击者计算口令哈希）
    correct = world.cloud.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert correct.status_code == 429


# ---------- 结构一致性、旧库升级、真实 HTTP ----------


def test_hub_outbox_tables_match_terminal_schema(tmp_path):
    """Hub 复用终端的发件箱实现，两张表的结构必须与终端库完全一致。"""
    terminal = Database(tmp_path / "edge.db")
    terminal.initialize()
    hub = HubDatabase(tmp_path / "hub.db")
    hub.initialize()
    for table in ("sync_outbox", "sync_errors"):
        columns = lambda db: [(row["name"], row["type"], row["notnull"], row["dflt_value"]) for row in db.all(f"PRAGMA table_info({table})")]
        assert columns(hub) == columns(terminal), table


def test_old_hub_database_is_migrated(tmp_path):
    """第一版 Hub 库（没有站点表/发件箱、reports 没有云端标记）启动时自动升级，已有设备保留。"""
    db = HubDatabase(tmp_path / "hub.db")
    db.initialize()
    db.execute(
        "INSERT INTO devices(station_code, site_code, name, token_hash, device_id, created_at) "
        "VALUES ('ST-OLD', 'default', '旧设备', 'hash', 'dev_old_0000001', ?)",
        (utc_now(),),
    )
    # 退回第一版的形状
    with db.session() as connection:
        connection.executescript(
            "DROP TABLE sync_outbox; DROP TABLE sync_errors; DROP TABLE sites; DROP INDEX idx_hub_devices_site;"
            "CREATE TABLE devices_v1 (id INTEGER PRIMARY KEY AUTOINCREMENT, station_code TEXT NOT NULL UNIQUE,"
            " site_code TEXT NOT NULL DEFAULT 'default', name TEXT NOT NULL DEFAULT '', device_id TEXT,"
            " token_hash TEXT NOT NULL UNIQUE, app_version TEXT NOT NULL DEFAULT '', last_seen_at TEXT,"
            " enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);"
            # 显式列出 v1 的 10 列（devices 表后来加了 flow_scope，SELECT * 会列数不匹配）
            "INSERT INTO devices_v1 (id, station_code, site_code, name, device_id, token_hash, app_version, "
            "last_seen_at, enabled, created_at) SELECT id, station_code, site_code, name, device_id, token_hash, "
            "app_version, last_seen_at, enabled, created_at FROM devices; "
            "DROP TABLE devices; ALTER TABLE devices_v1 RENAME TO devices;"
            "UPDATE schema_meta SET value = '1' WHERE key = 'schema_version';"
        )
        connection.execute("ALTER TABLE reports DROP COLUMN cloud_synced_at")

    upgraded = HubDatabase(tmp_path / "hub.db")
    upgraded.initialize()
    assert upgraded.one("SELECT value FROM schema_meta WHERE key = 'schema_version'")["value"] == str(SCHEMA_VERSION)
    assert upgraded.one("SELECT name FROM devices WHERE station_code = 'ST-OLD'")["name"] == "旧设备"
    assert "cloud_synced_at" in {row["name"] for row in upgraded.all("PRAGMA table_info(reports)")}
    assert upgraded.one("SELECT COUNT(*) AS n FROM sync_outbox")["n"] == 0
    assert upgraded.setting("uplink", None) is None


def test_uplink_over_real_http_server(tmp_path):
    """起真实的 uvicorn 云端服务端，让 Hub 的 urllib 客户端走一遍真实 HTTP。"""
    cloud_dir = tmp_path / "cloud"
    cloud_app = create_app(
        HubDatabase(cloud_dir / "hub.db"),
        storage=ArtifactStorage(cloud_dir / "artifacts"),
        role="cloud",
        sites_dir=cloud_dir / "sites",
    )
    # log_config=None 与启动器一致：不让 uvicorn 用它自带的配置改写本进程的日志
    # （默认配置会把 uvicorn.access 设成不向上传递，后面别的测试就收不到这条日志了）
    config = uvicorn.Config(cloud_app, host="127.0.0.1", port=0, log_config=None, lifespan="on")
    server = uvicorn.Server(config)
    uvicorn_loggers = [logging.getLogger(name) for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")]
    saved_levels = [logger.level for logger in uvicorn_loggers]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline, "云端服务端没能启动"
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        probe = TestClient(cloud_app)
        login(probe)
        token = probe.post("/api/hub/sites", json={"code": "huaibei"}).json()["token"]
        probe.close()

        hub_dir = tmp_path / "hub"
        hub_db = HubDatabase(hub_dir / "hub.db")
        hub_app = create_app(hub_db, storage=ArtifactStorage(hub_dir / "artifacts"), uplink_autostart=False)
        with TestClient(hub_app) as hub:
            login(hub)
            saved = hub.put(
                "/api/hub/uplink/config",
                json={"enabled": True, "url": f"http://127.0.0.1:{port}", "token": token, "interval_seconds": 5},
            )
            assert saved.status_code == 200, saved.text
            terminal_headers = {"Authorization": f"Bearer {hub.post('/api/hub/devices', json={'station_code': 'ST-A'}).json()['token']}"}
            seed_master(hub, terminal_headers)
            ingest_run(hub, terminal_headers, "RPT-LIVE")
            for _ in range(50):
                if hub_app.state.uplink.run_once() == "idle":
                    break
            status = hub.get("/api/hub/uplink").json()
        assert status["last_error"] == "" and status["pending_total"] == 0, status
        assert status["master_cursor"] == 3 and status["site_code"] == "huaibei"
        site = HubDatabase(cloud_dir / "sites" / "huaibei" / "hub.db")
        assert site.one("SELECT report_no FROM reports")["report_no"] == "RPT-LIVE"
        assert site.one("SELECT name FROM flows WHERE uid = 'flow_test_1'")["name"] == "测试流程"
    finally:
        server.should_exit = True
        thread.join(10)
        for logger, level in zip(uvicorn_loggers, saved_levels):
            logger.setLevel(level)

