"""Hub 集中管控与同业务工站多终端并发集成测试（v0.14 多机架构）。

覆盖：
- 同一工站编号下多台电脑各自独立接入、token 互不挤掉，测试记录/审计/扫码/批次上传 Hub 互不覆盖；
- SN 集中判定：跨终端「已合格禁重、复测次数全局累计、正在其它终端测互斥、SN 型号全局绑定」；
- 开测预占租约（claim/renew/release）与测试记录上传 Hub 后自动释放租约；
- 未接 Hub 时终端策略三种模式（local 本地规则 / allow 断网放行联网补传 / forbid 必须连 Hub）；
- 账号权限、流程脚本、固件仓的双向可改与「最新修改时间为准」自动收敛及 Hub 分发给落后终端。
"""
from __future__ import annotations

import copy
import io
import json
import os
import time
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.hubsync.sn_guard as sn_guard_mod
from hub_console_helpers import login, make_hub
from testsystem import flasher
from testsystem.auth import AuthService
from testsystem.database import Database
from testsystem.hub import enrollment as hub_enrollment
from testsystem.hubsync import hub_settings, ingest, master
from testsystem.hubsync.client import HubClient
from testsystem.hubsync.manager import SyncManager
from testsystem.utils import json_dumps, new_id, utc_now


class Reply:
    def __init__(self, response: Any):
        self.response = response
        self.status = response.status_code
        self.headers = response.headers
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        content = self.response.content
        chunk = content if size is None or size < 0 else content[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


class HubTransport:
    """把 HubClient 的 urllib 出口接到内存里的 Hub TestClient（不出真实网卡，也不走系统代理）。"""

    def __init__(self, client: TestClient):
        self.client = client

    def open(self, request: Any, timeout: float | None = None) -> Reply:
        method, url = request.get_method(), request.full_url
        response = self.client.request(
            method, url, content=request.data, headers=dict(request.header_items())
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                url, response.status_code, response.reason_phrase, Message(), io.BytesIO(response.content)
            )
        return Reply(response)


def wire_client(token: str, hub_http: TestClient, timeout: float = 10.0) -> HubClient:
    client = HubClient("http://hub.internal:8100", token, timeout=timeout)
    client._opener = HubTransport(hub_http)
    return client


def enroll_pc(hub_http: TestClient, station: str, device_id: str, name: str) -> dict[str, Any]:
    resp = hub_http.post("/api/v1/enroll", json={
        "station_code": station, "device_id": device_id, "name": name, "app_version": "0.14.0",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture()
def hub_env(tmp_path):
    hub_db, hub_app = make_hub(tmp_path / "hub", uplink_autostart=False)
    hub_enrollment.save_settings(hub_db, mode="open", discovery=True)
    with TestClient(hub_app) as http:
        login(http)
        assert http.post("/api/mes/products", json={"code": "05-MA_A1S", "name": "MAKERA_A1S"}).status_code == 201
        assert http.post("/api/mes/stations", json={"code": "001", "name": "MAKERA_A1S 整机功能初测工站"}).status_code == 201
        yield SimpleNamespace(db=hub_db, app=hub_app, http=http)


def run_bundle(report_no: str, *, station: str, sn: str, run_id: str, flow_uid: str, operator: str, status: str = "PASS") -> dict[str, Any]:
    now = utc_now()
    return {
        "run": {
            "id": run_id, "station": station, "sn": sn, "product_model": "05-MA_A1S",
            "flow_uid": flow_uid, "flow_version": 1, "status": status, "operator": operator,
            "started_at": now, "finished_at": now, "duration_ms": 1200,
        },
        "items": [{"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": status, "duration_ms": 100}],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no, "status": status, "summary": {"passed": 1 if status == "PASS" else 0},
            "report_json": {"report_no": report_no, "sn": sn, "product_model": "05-MA_A1S", "status": status, "operator": operator},
            "started_at": now, "finished_at": now, "duration_ms": 1200,
        },
    }


def test_same_station_many_pcs_ingest_audit_scan_and_cursor_isolation(hub_env):
    http = hub_env.http
    pcs = [enroll_pc(http, "001", f"dev_station1_pc_{i:03d}", f"测试电脑{i}") for i in range(1, 4)]
    for i, p in enumerate(pcs, start=1):
        hs = http.post(
            "/api/v1/handshake",
            headers={"Authorization": f"Bearer {p['token']}"},
            json={"device_id": p["device"]["device_id"], "station_code": "001"},
        )
        assert hs.status_code == 200, hs.text

    # 三台同站电脑各自上报重叠 local_id 的审计与扫码，以及各自业务工站都是 '001' 的报告
    for i, p in enumerate(pcs, start=1):
        headers = {"Authorization": f"Bearer {p['token']}"}
        audit_records = [
            {"id": j, "created_at": utc_now(), "username": f"op_{i}", "role": "operator",
             "action": "开始测试", "target": f"SN-{i}", "detail": {}, "ip": f"10.0.0.{i}", "status_code": 201, "success": True}
            for j in (1, 2, 3)
        ]
        r_audit = http.post("/api/v1/ingest/audit", headers=headers,
                            json={"station": "001", "batch_id": "audit-1-3", "records": audit_records})
        assert r_audit.status_code == 200, r_audit.text
        scan_events = [
            {"id": j, "sn": f"SN-{i}", "product_model": "05-MA_A1S", "flow_uid": "flow_atc_common",
             "script_name": "ATC初测", "username": f"op_{i}", "can_start": True, "reason": "ok", "created_at": utc_now()}
            for j in (1, 2)
        ]
        r_scan = http.post("/api/v1/ingest/scan", headers=headers,
                           json={"station": "001", "batch_id": "scan-1-2", "events": scan_events})
        assert r_scan.status_code == 200, r_scan.text
        r_run = http.post("/api/v1/ingest/run", headers=headers, json=run_bundle(
            f"RPT-SAME-{i}", station="001", sn=f"SN-SAME-{i}", run_id=f"run_same_pc{i}",
            flow_uid="flow_atc_common", operator=f"op_{i}",
        ))
        assert r_run.status_code == 200 and r_run.json().get("ok"), r_run.text

        # 各拉各的主数据游标
        r_ch = http.get("/api/v1/master/changes?since=0&limit=50", headers=headers)
        assert r_ch.status_code == 200

    runs = hub_env.db.all("SELECT * FROM test_runs WHERE sn LIKE 'SN-SAME-%'")
    reports = hub_env.db.all("SELECT * FROM reports WHERE report_no LIKE 'RPT-SAME-%'")
    assert len(runs) == 3 and len({r["device_id"] for r in runs}) == 3
    assert len(reports) == 3 and all(r["station_code"] == "001" for r in reports)
    audits = hub_env.db.all("SELECT * FROM audit_logs WHERE station_code = '001' AND action = '开始测试'")
    assert len(audits) == 9, f"同工站三台机的审计不应互相覆盖，实际 {len(audits)} 条"
    scans = hub_env.db.all("SELECT * FROM scan_events WHERE station_code = '001' AND flow_uid = 'flow_atc_common'")
    assert len(scans) == 6
    batches = hub_env.db.all("SELECT * FROM ingest_batches WHERE kind IN ('audit', 'scan')")
    assert len(batches) == 6, f"同工站三机同名批次号不应合并，实际 {len(batches)}"

    ds_rows = hub_env.db.all("SELECT * FROM device_status WHERE station_code = '001'")
    assert len(ds_rows) == 3 and len({r["device_pk"] for r in ds_rows}) == 3

    # 心跳各自更新自己的状态：实时页看到 3 台终端同时在线
    for i, p in enumerate(pcs, start=1):
        r_hb = http.post("/api/v1/status", headers={"Authorization": f"Bearer {p['token']}"}, json={
            "device_id": p["device"]["device_id"], "app_version": "0.14.0", "master_cursor": i, "queue": i,
        })
        assert r_hb.status_code == 200, r_hb.text
    live = http.get("/api/hub/live").json()
    my_terms = [t for t in live.get("terminals", []) if t.get("station_code") == "001"]
    if not my_terms and "items" in live:
        my_terms = [t for t in live["items"] if t.get("station_code") == "001"]
    if not my_terms and isinstance(live, dict):
        # 兼容按分组返回的结构
        for value in live.values():
            if isinstance(value, list):
                my_terms.extend(x for x in value if isinstance(x, dict) and x.get("station_code") == "001" and "state" in x)
    online_states = {(t.get("device_id"), t.get("queue")) for t in my_terms}
    assert len({x[0] for x in online_states if x[0]}) >= 3 or len(my_terms) >= 3


@pytest.fixture()
def term_http(tmp_path, monkeypatch):
    """一台真实终端 HTTP 服务（内存临时库 + carvera 仿真），设备账号已接入 Hub。"""
    fw_dir = tmp_path / "fw-store"
    fw_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flasher, "config_data_dir", lambda: fw_dir)

    database = Database(tmp_path / "term" / "testsystem.db")
    database.initialize()
    AuthService(database).initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "simulator", "timeout_ms": 8000, "model": "A1SATC", "sn": "A1SA012601R0100017", "version": "0.0.14.0.0.10"}),),
    )
    database.save_setting("report_save_dir", "")

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield client, database, tmp_path

    executor = app_module.executor
    for row in database.all("SELECT id FROM test_runs WHERE status = 'RUNNING'"):
        try:
            executor.terminate_run(row["id"])
        except Exception:
            pass
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if not database.all("SELECT id FROM test_runs WHERE status = 'RUNNING'"):
            break
        time.sleep(0.05)
    client.close()


def _make_script(client: TestClient, name: str, actions: list[dict[str, Any]], station_code: str = "") -> tuple[int, str]:
    definition = {
        "schema_version": 1,
        "name": name,
        "product_model": "05-MA_A1S",
        "station_code": station_code,
        "steps": [{"type": "test", "id": "s1", "name": "步骤1", "protocol": "carvera", "on_fail": "stop", "actions": actions}],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_hub_multi_terminal_central"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    sid = int(created.json()["id"])
    uid_row = app_module.database.one("SELECT uid FROM scripts WHERE id = ?", (sid,))
    return sid, str(uid_row["uid"])


def test_central_sn_guard_end_to_end_with_real_terminal(term_http, hub_env, monkeypatch):
    client, database, tmp_path = term_http
    hub_http = hub_env.http

    # 本机作为 001 工站的一台终端接入 Hub（启用同步 + SN 集中守卫）
    pc1 = enroll_pc(hub_http, "001", "dev_term_sn_pc1_001", "初测电脑1")
    hub_settings.save_config(
        database,
        {"enabled": True, "url": "http://hub.internal:8100", "token": pc1["token"], "station_code": "001", "discovery": False},
        respect_managed=False,
    )
    database.save_setting("sn_hub_guard", True)
    database.save_setting("sn_offline_policy", "local")

    # 测试期间所有守卫请求通过内存传输层打真实 Hub 接口
    orig_hub_client = sn_guard_mod.HubClient

    def _wrapped_client(url, token, timeout=3.0, verify_tls=True, ca_cert=None):
        c = orig_hub_client(url, token, timeout=timeout, verify_tls=verify_tls, ca_cert=ca_cert)
        c._opener = HubTransport(hub_http)
        return c

    monkeypatch.setattr(sn_guard_mod, "HubClient", _wrapped_client)

    # PC2 是另一台电脑（直接通过客户端函数与 Hub 交互，模拟另一台机器）
    pc2 = enroll_pc(hub_http, "001", "dev_term_sn_pc2_002", "初测电脑2")
    db2 = Database(tmp_path / "pc2.db")
    db2.initialize()
    hub_settings.save_config(
        db2,
        {"enabled": True, "url": "http://hub.internal:8100", "token": pc2["token"], "station_code": "001"},
        respect_managed=False,
    )

    script_id, flow_uid = _make_script(client, "SN集中判定确认流程", [{"type": "confirm", "message": "确认后继续"}])

    # 1) PC1 扫码放行 -> 开测原子预占租约 -> PC2 扫码与直接开测都被 Hub 拦截（同 SN 跨机在测互斥）
    scan1 = client.post("/api/test-runs/scan", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert scan1.status_code == 200 and scan1.json()["can_start"], scan1.text
    started = client.post("/api/test-runs", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    lease = hub_env.db.one("SELECT * FROM sn_test_leases WHERE sn = ?", ("SN-CENTRAL-100",))
    assert lease is not None and lease["run_id"] == run_id

    state2, chk2 = sn_guard_mod.remote_check(
        db2, sn="SN-CENTRAL-100", flow_uid=flow_uid, product_model="05-MA_A1S", repeat_guard=True, max_attempts=4,
    )
    assert state2 == "hub" and chk2["allowed"] is False and chk2["reason"] == "sn_busy", chk2

    state2c, claim2 = sn_guard_mod.remote_claim(
        db2, sn="SN-CENTRAL-100", flow_uid=flow_uid, product_model="05-MA_A1S", run_id="run_other_pc_x",
        operator="op_other", station_code="001", repeat_guard=True, max_attempts=4,
    )
    assert state2c == "hub" and claim2["allowed"] is False and claim2["reason"] == "sn_busy"

    # 2) PC1 完成测试（应答弹窗 PASS）-> 上传运行包到 Hub -> 租约自动释放 + Hub 有 PASS 报告
    run_detail = client.get(f"/api/test-runs/{run_id}").json()
    popups = run_detail.get("interactions") or []
    assert popups, f"expected pending confirm popup: {run_detail.get('status')}"
    resp = client.post(
        f"/api/test-runs/{run_id}/interaction",
        json={"interaction_id": popups[0]["id"], "action": "confirm"},
    )
    assert resp.status_code in (200, 409), resp.text

    deadline = time.monotonic() + 15
    run_final = None
    while time.monotonic() < deadline:
        run_final = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run_final.get("interactions") or []:
            client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popup["id"], "action": "confirm" if popup.get("kind") in ("confirm", None) else "input", "value": 1},
            )
        if run_final["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run_final is not None and run_final["status"] == "PASS", f"run status {run_final and run_final.get('status')}"

    # 用真实发件箱把 PC1 的运行包与报告推到 Hub
    sync_client = wire_client(pc1["token"], hub_http)
    import testsystem.hubsync.ingest as hubsync_ingest
    orig_push = hubsync_ingest.push_outbox_row

    for _ in range(20):
        row = database.one(
            "SELECT * FROM sync_outbox WHERE kind = 'run' AND entity_key = ? AND acked_at IS NULL ORDER BY id LIMIT 1",
            (run_id,),
        )
        if row is None:
            break
        outcome = orig_push(database, sync_client, row, database.path.parent)
        assert outcome == "sent" or outcome in ("ok", "duplicate"), outcome

    hub_pass = hub_env.db.one(
        "SELECT status, station_code FROM reports WHERE sn = ? AND flow_uid = ? AND deleted_at IS NULL",
        ("SN-CENTRAL-100", flow_uid),
    )
    assert hub_pass is not None and hub_pass["status"] == "PASS" and hub_pass["station_code"] == "001", hub_pass
    assert hub_env.db.one("SELECT 1 FROM sn_test_leases WHERE run_id = ?", (run_id,)) is None, "上传报告后预占租约应自动释放"

    # 3) PC1 和 PC2 再扫同一个已合格 SN：两台本机外 PC2 从未测过，但 Hub 已测记录统一拦截
    s_pc1_again = client.post("/api/test-runs/scan", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert s_pc1_again.status_code == 200 and not s_pc1_again.json()["can_start"], s_pc1_again.text
    assert "已测试合格" in s_pc1_again.json()["message"] and "Hub" in s_pc1_again.json()["message"]
    start_blocked = client.post("/api/test-runs", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert start_blocked.status_code == 409 and "已测试合格" in str(start_blocked.json()["detail"])

    st_pc2, chk_pc2 = sn_guard_mod.remote_check(
        db2, sn="SN-CENTRAL-100", flow_uid=flow_uid, product_model="05-MA_A1S", repeat_guard=True, max_attempts=4,
    )
    assert st_pc2 == "hub" and chk_pc2["allowed"] is False and chk_pc2["reason"] == "passed"

    # 4) 断网三种策略由终端决定（模拟 Hub 不可达）
    monkeypatch.setattr(sn_guard_mod, "_guard_client", lambda db, timeout_s: None)

    # 4a. forbid：未接 Hub 禁止开测
    database.save_setting("sn_offline_policy", "forbid")
    s_forbid = client.post("/api/test-runs/scan", json={"sn": "SN-OFFLINE-1", "script_id": script_id, "station": "001"})
    assert s_forbid.status_code == 200 and not s_forbid.json()["can_start"]
    st_forbid = client.post("/api/test-runs", json={"sn": "SN-OFFLINE-1", "script_id": script_id, "station": "001"})
    assert st_forbid.status_code == 409 and "未连接" in str(st_forbid.json()["detail"])

    # 4b. local：本机未测过的 SN 照常放行
    database.save_setting("sn_offline_policy", "local")
    s_local = client.post("/api/test-runs/scan", json={"sn": "SN-OFFLINE-2", "script_id": script_id, "station": "001"})
    assert s_local.status_code == 200 and s_local.json()["can_start"], s_local.text

    # 4c. allow：本机已 PASS 的 SN（本地有报告）断网策略放行也能再开测
    database.save_setting("sn_offline_policy", "allow")
    local_pass = database.one("SELECT report_no FROM reports WHERE sn = ? AND status = 'PASS'", ("SN-CENTRAL-100",))
    assert local_pass is not None
    s_allow = client.post("/api/test-runs/scan", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert s_allow.status_code == 200 and s_allow.json()["can_start"], s_allow.text
    st_allow = client.post("/api/test-runs", json={"sn": "SN-CENTRAL-100", "script_id": script_id, "station": "001"})
    assert st_allow.status_code == 201, st_allow.text


def test_sn_lease_retry_and_finish_are_scoped_to_owner(hub_env):
    http = hub_env.http
    first = wire_client(enroll_pc(http, "001", "dev_retry_0001", "一号机")["token"], http)
    second = wire_client(enroll_pc(http, "001", "dev_retry_0002", "二号机")["token"], http)
    claim = {"sn": "SN-LEASE-ONLY", "run_id": "run_retry", "flow_uid": "flow_shared"}
    assert first.sn_guard_claim(claim)["allowed"]
    assert first.sn_guard_claim(claim)["idempotent"]
    assert not second.sn_guard_check(claim)["allowed"]
    assert not second.sn_guard_claim(claim)["allowed"]
    assert not first.sn_guard_claim({**claim, "sn": "SN-OTHER"})["allowed"]
    assert second.sn_guard_renew({"run_ids": ["run_retry"]})["renewed"] == 0
    assert second.sn_guard_release(claim)["released"] == 0
    assert first.sn_guard_renew({"run_ids": ["run_retry"]})["renewed"] == 1
    stale = run_bundle("RPT-OTHER", station="001", sn="SN-OTHER", run_id="run_retry",
                       flow_uid="flow_shared", operator="op2")
    res = http.post("/api/v1/ingest/run", json=stale,
                    headers={"Authorization": f"Bearer {second.token}"})
    assert res.status_code == 409
    assert first.sn_guard_release(claim)["released"] == 1
    assert first.sn_guard_release(claim)["released"] == 0


@pytest.mark.parametrize(("operation", "field"), [
    ("check", "max_attempts"), ("claim", "lease_ttl_s"), ("renew", "lease_ttl_s"),
])
def test_sn_lease_invalid_limits_do_not_create_leases(hub_env, operation, field):
    token = enroll_pc(hub_env.http, "001", "dev_limits_0001", "一号机")["token"]
    result = hub_env.http.post(f"/api/v1/sn-guard/{operation}",
        json={"sn": "SN-LIMITS", "run_id": "run_limits", "run_ids": ["run_limits"], field: "invalid"},
        headers={"Authorization": f"Bearer {token}"})
    assert result.status_code == 422 and field in result.text
    assert hub_env.db.one("SELECT 1 FROM sn_test_leases") is None


def test_sn_guard_retest_count_lease_renew_and_ttl_expiry(hub_env):
    http = hub_env.http
    p1 = enroll_pc(http, "001", "dev_lease_pc_00001", "一号机")
    p2 = enroll_pc(http, "001", "dev_lease_pc_00002", "二号机")
    c1 = wire_client(p1["token"], http)
    c2 = wire_client(p2["token"], http)

    base = {
        "flow_uid": "flow_retest_shared", "product_model": "05-MA_A1S", "repeat_guard": True, "max_attempts": 2,
    }
    # 初始无人测过：允许
    assert c2.sn_guard_check({**base, "sn": "SN-LEASE-T"})["allowed"] is True

    # PC1 预占 300 秒租约；PC2 不能抢；PC1 续约延长有效期
    claim1 = c1.sn_guard_claim({
        **base, "sn": "SN-LEASE-T", "run_id": "run_lease_1", "operator": "op1", "station_code": "001", "lease_ttl_s": 300,
    })
    assert claim1["allowed"] is True
    first_exp = claim1["expires_at"]
    assert c2.sn_guard_claim({**base, "sn": "SN-LEASE-T", "run_id": "run_lease_2", "operator": "op2"})["allowed"] is False
    time.sleep(0.02)
    renewed = c1.sn_guard_renew({"run_ids": ["run_lease_1"], "lease_ttl_s": 900})
    assert renewed["renewed"] == 1
    row_l = hub_env.db.one("SELECT expires_at FROM sn_test_leases WHERE sn = 'SN-LEASE-T'")
    assert row_l["expires_at"] > first_exp

    # 模拟 PC1 崩溃：把租约改到过去过期时间，TTL 到期自动解锁，PC2 可以抢
    hub_env.db.execute("UPDATE sn_test_leases SET expires_at = '2020-01-01T00:00:00.000Z' WHERE sn = 'SN-LEASE-T'")
    claim_after_exp = c2.sn_guard_claim({
        **base, "sn": "SN-LEASE-T", "run_id": "run_lease_2", "operator": "op2", "lease_ttl_s": 300,
    })
    assert claim_after_exp["allowed"] is True, claim_after_exp

    # 失败报告上传后：租约自动释放，但全局复测次数累计 1 次；第二次失败后再来已达 max_attempts=2 上限
    r1 = c2.send_run(run_bundle("RPT-LEASE-F1", station="001", sn="SN-LEASE-T", run_id="run_lease_2",
                                flow_uid="flow_retest_shared", operator="op2", status="FAIL"))
    assert r1["ok"]
    assert hub_env.db.one("SELECT 1 FROM sn_test_leases WHERE sn = 'SN-LEASE-T'") is None

    chk_after_f1 = c1.sn_guard_check({**base, "sn": "SN-LEASE-T"})
    assert chk_after_f1["allowed"] is True and chk_after_f1["attempts"] == 1 and chk_after_f1["passed"] is False, chk_after_f1

    r2 = c1.send_run(run_bundle("RPT-LEASE-F2", station="001", sn="SN-LEASE-T", run_id="run_lease_3",
                                flow_uid="flow_retest_shared", operator="op1", status="FAIL"))
    assert r2["ok"]
    chk_after_f2 = c2.sn_guard_check({**base, "sn": "SN-LEASE-T"})
    assert chk_after_f2["allowed"] is False and chk_after_f2["reason"] == "max_attempts" and chk_after_f2["attempts"] == 2

    # 回收站里的报告不计入复测次数：把其中一份标 deleted_at，判定恢复放行
    hub_env.db.execute("UPDATE reports SET deleted_at = ? WHERE report_no = 'RPT-LEASE-F2'", (utc_now(),))
    chk_after_del = c2.sn_guard_check({**base, "sn": "SN-LEASE-T"})
    assert chk_after_del["allowed"] is True and chk_after_del["attempts"] == 1


def test_bidirectional_user_flow_firmware_latest_wins(tmp_path, monkeypatch):
    """两台同工站终端 + 一个真实 Hub：账号/流程/固件双向改、最新修改时间收敛、Hub 分发给落后终端。"""
    import testsystem.hubsync.manager as mgr_mod

    hub_db, app = make_hub(tmp_path / "hub_bidir", uplink_autostart=False)
    hub_enrollment.save_settings(hub_db, mode="open", discovery=True)
    current_http = None

    orig_client_cls = HubClient

    def patched_client(base_url, token="", timeout=15, verify_tls=True, ca_cert=None):
        c = orig_client_cls(str(base_url), str(token or ""), timeout=timeout, verify_tls=verify_tls, ca_cert=ca_cert)
        c._opener = HubTransport(current_http)
        return c

    monkeypatch.setattr(mgr_mod, "HubClient", patched_client)

    fw_state = {"dir": tmp_path / "pc1"}
    monkeypatch.setattr(flasher, "config_data_dir", lambda: fw_state["dir"])

    def make_pc(name: str):
        pc_dir = tmp_path / name
        pc_dir.mkdir(parents=True, exist_ok=True)
        db = Database(pc_dir / "testsystem.db")
        db.initialize()
        AuthService(db).initialize()
        hub_settings.save_config(
            db,
            {"enabled": True, "url": "http://hub.internal:8100", "station_code": "001", "token": "", "discovery": False},
            respect_managed=False,
        )
        return db, SyncManager(db), pc_dir

    def push_all(mgr: SyncManager, fw_dir: Path) -> None:
        fw_state["dir"] = fw_dir
        for _ in range(30):
            out = mgr.run_master_once()
            if out in ("idle", "disabled", "retry"):
                assert out != "retry", f"push retry: {mgr._last_error()}"
                return
        raise AssertionError("push_all did not drain")

    def pull_all(mgr: SyncManager, fw_dir: Path) -> None:
        fw_state["dir"] = fw_dir
        client = mgr._prepare()
        assert client is not None
        mgr.pull_once(client, wait=0.0)

    with TestClient(app) as http:
        current_http = http
        login(http)
        assert http.post("/api/mes/products", json={"code": "05-MA_A1S", "name": "MAKERA_A1S"}).status_code == 201
        assert http.post("/api/mes/stations", json={"code": "001", "name": "MAKERA_A1S 整机功能初测工站"}).status_code == 201

        db1, mgr1, dir1 = make_pc("pc1")
        db2, mgr2, dir2 = make_pc("pc2")
        fw_state["dir"] = dir1
        assert mgr1._prepare() is not None
        fw_state["dir"] = dir2
        assert mgr2._prepare() is not None

        # --- 账号：Hub 建号下发两台；PC1 建号推 Hub 再下发 PC2；密码改后旧会话失效 ---
        cr = http.post("/api/hub/terminal-users", json={
            "username": "op_shared", "display_name": "共享操作工", "role": "operator", "password": "hubpass888",
        })
        assert cr.status_code == 201, cr.text
        pull_all(mgr1, dir1)
        pull_all(mgr2, dir2)
        assert AuthService(db1).authenticate("op_shared", "hubpass888")
        assert AuthService(db2).authenticate("op_shared", "hubpass888")

        auth1 = AuthService(db1)
        auth1.user_changed = lambda op, u: master.enqueue_user_change(db1, u, op=op)
        auth1.create_user("op_from_pc1", "终端建的号", "operator", "pc1pass888", ["production"])
        push_all(mgr1, dir1)
        pull_all(mgr2, dir2)
        u2 = AuthService(db2).authenticate("op_from_pc1", "pc1pass888")
        assert u2 is not None and u2["features"] == ["production"]

        # --- 流程：PC2 本地基于落后基线但在更晚时间修改 -> Hub 接受并分发回 PC1 ---
        from testsystem.compiler import compile_script
        uid = new_id("flow")
        base_def = {
            "schema_version": 1, "name": "初始流程", "product_model": "05-MA_A1S", "station_code": "001",
            "steps": [{"type": "test", "id": "s1", "name": "步骤1", "protocol": "carvera", "actions": [{"type": "confirm", "message": "确认"}]}],
        }
        compiled = compile_script(base_def, {}, None)
        with db1.transaction() as c:
            cur = c.execute(
                "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, "
                "step_count, created_at, updated_at, hub_revision, sync_state) "
                "VALUES (?, '初始流程', '05-MA_A1S', '001', 1, 1, ?, 1, ?, ?, 0, 'local')",
                (uid, json_dumps(compiled), "2026-12-26T10:00:00.000Z", "2026-12-26T10:00:00.000Z"),
            )
            master.enqueue_flow(c, int(cur.lastrowid))
        push_all(mgr1, dir1)
        pull_all(mgr2, dir2)

        # 先在 Hub 上写入一个中间版本并指定修改时间 T2=10:00:02
        ctx = app.state.context
        frow = hub_db.one("SELECT * FROM flows WHERE uid = ?", (uid,))
        mid_def = copy.deepcopy(json.loads(frow["definition_json"]))
        mid_def["name"] = "中间版本T2"
        ctx.apply(hub_db, "flow", uid, "upsert", {
            "name": "中间版本T2", "product_model": "05-MA_A1S", "station_code": "001",
            "version": 2, "enabled": True, "definition": mid_def,
        }, base_revision=int(frow["revision"]), actor="hub_test")
        hub_db.execute("UPDATE flows SET client_updated_at = '2026-12-26T10:00:02.000Z' WHERE uid = ?", (uid,))

        # PC2 本地编辑时间 T3=10:00:03 更晚（基于旧 base_revision、version 仍写 2）-> 应直接胜出并自动升版本
        s2 = db2.one("SELECT * FROM scripts WHERE uid = ?", (uid,))
        s2_def = json.loads(s2["definition_json"])
        s2_def["name"] = "PC2最终版T3"
        with db2.transaction() as c:
            c.execute(
                "UPDATE scripts SET name = 'PC2最终版T3', version = 2, definition_json = ?, "
                "updated_at = '2026-12-26T10:00:03.000Z', sync_state = 'pending' WHERE uid = ?",
                (json_dumps(s2_def), uid),
            )
            master.enqueue_flow(c, int(s2["id"]))
        push_all(mgr2, dir2)
        hf = hub_db.one("SELECT name, version FROM flows WHERE uid = ?", (uid,))
        assert hf["name"] == "PC2最终版T3" and int(hf["version"]) == 3, dict(hf)
        pull_all(mgr1, dir1)  # PC1 落后 -> 从 Hub 拉到最新最终版
        s1_after = db1.one("SELECT name, version FROM scripts WHERE uid = ?", (uid,))
        assert s1_after["name"] == "PC2最终版T3" and int(s1_after["version"]) == 3

        # --- 固件：PC1 登记新固件 -> 推上 Hub -> PC2 下载进固件仓，归属整机/05-MA_A1S，无回环 ---
        fw_state["dir"] = dir1
        local_bin = dir1 / "fw-bidir-1.2.3.bin"
        local_bin.write_bytes(b"FW-BIDIR-CONTENT-" + b"\x07" * 1024)
        flasher.register_firmware(local_bin, "1.2.3", "05-MA_A1S", "双向固件", "整机", set_active=True)
        push_all(mgr1, dir1)
        assert any(x["name"] == "fw-bidir-1.2.3.bin" for x in http.get("/api/firmware").json())

        pull_all(mgr2, dir2)
        fw_state["dir"] = dir2
        got2 = flasher.find_firmware("fw-bidir-1.2.3.bin@1.2.3")
        assert got2["product_model"] == "05-MA_A1S" and got2["component"] == "整机"
        assert Path(got2["path"]).read_bytes() == local_bin.read_bytes()

        rev_before = int(hub_db.one("SELECT COALESCE(MAX(revision),0) AS r FROM firmware")["r"])
        push_all(mgr2, dir2)
        rev_after = int(hub_db.one("SELECT COALESCE(MAX(revision),0) AS r FROM firmware")["r"])
        assert rev_before == rev_after, "Hub 下发的固件不应被终端回推形成循环"


def test_line_five_devices_reuse_local_ids(hub_env, tmp_path):
    from testsystem.hub.database import HubDatabase

    http = hub_env.http
    hub_env.app.state.context.uplink.update_config(
        {"enabled": True, "url": "http://127.0.0.1:9", "token": "test-site"}
    )
    expected = {f"line_pc_{i:05}": f"LSN{i}" for i in range(5)}
    for i, (key, sn) in enumerate(expected.items()):
        token = enroll_pc(http, "001", key, key)["token"]
        headers = {"Authorization": f"Bearer {token}"}
        for seq in (10 - i, 10 - i, 1):
            for kind, body in [
                ("flash", {"records": [{"id": 1, "sn": sn, "ok": True}],
                           "job": {"id": 1, "status": "PASS" if seq > 1 else "OLD"}}),
                ("aging", {"job": {"id": f"job{i}", "name": "load"},
                           "cycles": [{"id": 1, "cycle_no": 1, "channel_no": 1, "sn": sn}]}),
            ]:
                res = http.post(f"/api/v1/ingest/{kind}", headers=headers, json={
                    "station": "001", "device_key": "untrusted", "batch_id": f"{kind}-1",
                    "seq": seq, **body})
                assert res.status_code == 200, res.text
    # 将真实发件箱载荷投递给云端站点账号。厂内同号批次不可在发件箱合并，也不可在云端互相覆盖。
    sites = tmp_path / "sites"
    _, app = make_hub(tmp_path / "cloud", role="cloud", sites_dir=sites, uplink_autostart=False)
    with TestClient(app) as cloud:
        login(cloud)
        token = cloud.post("/api/hub/sites", json={"code": "line", "name": "line"}).json()["token"]
        rows = hub_env.db.all("SELECT * FROM sync_outbox WHERE kind IN ('flash.batch','aging.batch')")
        assert len(rows) == 20  # 5 台 × 2 类 × 2 个不同序号，同序号重试合并
        for row in rows:
            result = cloud.post("/api/v1/ingest/" + ingest.BATCH_PATHS[row["kind"]],
                                headers={"Authorization": f"Bearer {token}"}, json=json.loads(row["payload_json"]))
            assert result.status_code == 200, result.text
    for db in (hub_env.db, HubDatabase(sites / "line" / "hub.db")):
        _assert_line_data(db, expected)


def _assert_line_data(db, expected):
    for table in ("flash_records", "flash_jobs", "aging_cycles"):
        rows = db.all(f"SELECT * FROM {table} WHERE local_id=1")
        assert len(rows) == 5, table
        assert {row["device_key"] for row in rows} == set(expected)
        for row in rows:
            if table == "flash_jobs":
                assert row["status"] == "PASS"
            else:
                assert row["sn"] == expected[row["device_key"]]


def test_line_forbid_unconfigured_and_disabled():
    db = SimpleNamespace(setting=lambda k, default: {"sn_offline_policy": "forbid", "sn_hub_guard": False}.get(k, default))
    assert sn_guard_mod.hub_guard_active(db)


def test_line_report_collision_and_ownership(hub_env):
    http = hub_env.http
    a, b = [{"Authorization": "Bearer " + enroll_pc(http, "001", key, key)["token"]}
            for key in ("line_user_0001", "line_user_0002")]
    body = run_bundle("RPT-LINE", station="001", sn="sn1", run_id="run1", flow_uid="same", operator="op")
    assert http.post("/api/v1/ingest/run", headers=a, json=body).status_code == 200
    body["run"]["id"] = "run2"
    assert http.post("/api/v1/ingest/run", headers=b, json=body).status_code == 409
    event = {"report_no": "RPT-LINE", "action": "delete", "station": "001"}
    assert http.post("/api/v1/ingest/report-state", headers=b, json=event).json()["ignored"] is True
    assert hub_env.db.one("SELECT deleted_at FROM reports WHERE report_no='RPT-LINE'")[0] is None


def test_line_migrate_v7_twice(tmp_path):
    from testsystem.hub.database import HubDatabase, _pk_columns, _table_create_sql

    db = HubDatabase(tmp_path / "hub.db")
    fields = {
        "flash_records": "sn, ok, finished_at",
        "flash_jobs": "sn, seq, created_at",
        "aging_cycles": "job_id, channel_no, cycle_no, status, started_at",
    }
    with db.session() as cn:
        for table, cols in fields.items():
            sql = _table_create_sql(table).replace("device_key TEXT NOT NULL DEFAULT '',", "").replace("device_key, ", "")
            cn.execute(sql)
            values = ("old", 1, 1, "PASS", "then") if table == "aging_cycles" else ("old", 1, "then")
            cn.execute(f"INSERT INTO {table}(station_code, local_id, received_at, {cols}) "
                       f"VALUES ('001',1,'then',{','.join('?' for _ in values)})", values)
    for _ in range(2):
        db.initialize(accounts=())
        with db.session() as cn:
            for table in fields:
                assert _pk_columns(cn, table) == ["station_code", "device_key", "local_id"]
                assert [tuple(r) for r in cn.execute(f"SELECT device_key, local_id FROM {table}")] == [("", 1)]
            assert cn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
