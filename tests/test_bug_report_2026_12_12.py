"""正式测试报告（2026-12-12）确认缺陷的回归测试：BUG-01 / 02 / 04 / 05 / 06 / 07。

每条用例都对着报告里的复现步骤写，在没有修复的代码上会失败。烧录任务取消竞态（BUG-03）的用例在
test_flash_jobs.py，回溯检查本身的用例在 test_extract_action.py。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import testsystem.app as app_module
from hub_console_helpers import device_headers, handshake, login, make_device, make_hub
from hub_stats_helpers import seed_report
from testsystem.aging import AgingError
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.executor import REGEX_ASSERT_MAX_CHARS, _assert
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.hubsync import ingest
from testsystem.utils import regex_safe_length, utc_now

DENIED_DEVICE_ACTION = "终端越权上报（已拒绝）"


# ---------- 公共工具 ----------


@pytest.fixture()
def hub(tmp_path):
    """厂内 Hub：数据库、报告制品、固件仓库都在临时目录；client 已用 admin 登录。"""
    db, app = make_hub(tmp_path / "hub", uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        yield SimpleNamespace(client=client, db=db, app=app, storage=app.state.context.storage_for(""))


@pytest.fixture()
def terminal(tmp_path, monkeypatch):
    """一台测试终端：真实的网页接口 + 临时库与临时数据目录（内置仿真协议，不触碰硬件）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "terminal.db")
    database.initialize()
    for owner, name in (
        (app_module, "database"),
        (app_module.executor, "db"),
        (app_module.auth_service, "db"),
        (app_module.aging_manager, "db"),
        (app_module.flash_jobs, "_db"),
    ):
        monkeypatch.setattr(owner, name, database)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return SimpleNamespace(client=client, db=database)


def run_payload(report_no: str, *, station: str = "ST-A", sn: str = "SN-1", model: str = "PROD-1", run_id: str = "") -> dict:
    """一台终端上传的运行包（一次通过的正式测试）。"""
    now = utc_now()
    return {
        "run": {
            "id": run_id or f"run_{report_no}", "station": station, "sn": sn, "product_model": model,
            "flow_uid": "flow_test_1", "flow_version": 1, "status": "PASS", "operator": "tester",
            "started_at": now, "finished_at": now, "duration_ms": 1000,
            "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": model, "steps": []},
        },
        "items": [{"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": "PASS", "duration_ms": 100}],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no, "status": "PASS", "summary": {"passed": 1, "failed": 0},
            "report_json": {"report_no": report_no, "sn": sn, "product_model": model, "status": "PASS"},
            "started_at": now, "finished_at": now, "duration_ms": 1000,
        },
    }


def push_station(client: TestClient, headers: dict[str, str], code: str) -> None:
    """把一个工站建进 Hub 主数据（主数据不为空时，别的工站的数据必须先有工站才收）。"""
    response = client.post(
        "/api/v1/master/push", headers=headers,
        json={"entity": "station", "key": code, "base_revision": 0, "payload": {"code": code, "name": f"{code} 工站", "enabled": True}},
    )
    assert response.status_code == 200, response.text


def ingest_run(client: TestClient, headers: dict[str, str], payload: dict) -> dict:
    response = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def report_state(client: TestClient, headers: dict[str, str], report_no: str, action: str, **extra: Any) -> dict:
    response = client.post("/api/v1/ingest/report-state", headers=headers, json={"report_no": report_no, "action": action, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def v1_script(actions: list[dict]) -> dict:
    """单个测试项的 v1 步骤式流程（内置仿真协议）。"""
    return {
        "schema_version": 1, "name": "断言正则测试流程", "product_model": "BUG-1205", "variables": {},
        "steps": [{
            "id": "check", "name": "检查应答", "protocol": "simulator", "timeout_ms": 5000, "retries": 0,
            "on_fail": "stop", "actions": actions,
        }],
    }


def assert_action(**overrides: Any) -> dict:
    """一条正则断言：实际值是变量 v，按需覆盖期望的正则。"""
    return {"type": "assert", "actual": "${v}", "operator": "regex", "expected": r"^V\d+(\.\d+)?$", **overrides}


# ---------- BUG-01：设备 token 能改别的终端的报告 ----------


def test_bug01_terminal_token_cannot_touch_another_terminals_reports(hub):
    """A 工站终端的 token 对 B 工站终端传的报告：移入回收站 / 恢复 / 彻底删除 / 改 MES 结果一律不生效。"""
    client = hub.client
    token_a, token_b = make_device(client, "ST-A", "A 工站"), make_device(client, "ST-B", "B 工站")
    a, b = device_headers(token_a), device_headers(token_b)
    handshake(client, token_a, "ST-A", "dev_a_00000001")
    handshake(client, token_b, "ST-B", "dev_b_00000002")
    for code in ("ST-A", "ST-B"):
        push_station(client, a, code)
    ingest_run(client, b, run_payload("RPT-B1", station="ST-B", sn="SN-B1"))
    artifact = hub.db.one("SELECT artifact_path FROM reports WHERE report_no = 'RPT-B1'")["artifact_path"]

    attempts = (("delete", {}), ("restore", {}), ("purge", {}), ("mes", {"mes": {"status": "SUCCESS", "attempts": 1}}))
    for action, extra in attempts:
        assert report_state(client, a, "RPT-B1", action, **extra) == {"ok": True, "ignored": True}, action
        row = hub.db.one("SELECT deleted_at, mes_status FROM reports WHERE report_no = 'RPT-B1'")
        assert (row["deleted_at"], row["mes_status"]) == (None, ""), action
    assert hub.storage.exists(artifact), "报告文件不能被别人的 token 删掉"

    # 越权尝试记进操作日志：哪台终端、想改哪份报告、想做什么
    entries = client.get("/api/hub/audit", params={"action": DENIED_DEVICE_ACTION}).json()
    assert entries["total"] == len(attempts)
    assert {(item["username"], item["target"]) for item in entries["items"]} == {("终端 A 工站", "RPT-B1")}
    assert {item["detail"]["event"] for item in entries["items"]} == {action for action, _extra in attempts}

    # 报告自己的终端照常能删；事件里带的操作人记在报告上，回收站里看得到是谁删的
    assert report_state(client, b, "RPT-B1", "delete", username="op_li") == {"ok": True}
    assert hub.db.one("SELECT deleted_by FROM reports WHERE report_no = 'RPT-B1'")["deleted_by"] == "op_li"


def test_bug01_reproduction_from_the_report_unbound_tokens(hub):
    """报告里的复现步骤：两台设备只建了 token、没握手；A 的 token 对 B 传的报告连做 删除 → 恢复 → 删除 → 彻底删除。"""
    client = hub.client
    a, b = device_headers(make_device(client, "EXP-ST-A")), device_headers(make_device(client, "EXP-ST-B"))
    push_station(client, b, "EXP-ST-B")
    ingest_run(client, b, run_payload("RPT-EXP-H03", station="EXP-ST-B", sn="HUB-SN-H03"))
    for action in ("delete", "restore", "delete", "purge"):
        assert report_state(client, a, "RPT-EXP-H03", action) == {"ok": True, "ignored": True}, action
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports WHERE report_no = 'RPT-EXP-H03'")["n"] == 1
    assert client.get("/api/hub/reports/RPT-EXP-H03/download").status_code == 200


def test_report_state_own_station_purge_needs_trash_and_deleted_by(hub):
    """本工站的报告归本工站的 token 管（没握手也行）；彻底删除只能对回收站里的报告做。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    push_station(client, a, "ST-A")
    ingest_run(client, a, run_payload("RPT-OWN"))
    artifact = hub.db.one("SELECT artifact_path FROM reports WHERE report_no = 'RPT-OWN'")["artifact_path"]

    assert report_state(client, a, "RPT-OWN", "delete") == {"ok": True}
    # 老版本终端的事件不带操作人：记上报的是哪台终端
    assert hub.db.one("SELECT deleted_by FROM reports WHERE report_no = 'RPT-OWN'")["deleted_by"] == "终端 A 工站"
    assert report_state(client, a, "RPT-OWN", "restore") == {"ok": True}
    assert hub.db.one("SELECT deleted_at, deleted_by FROM reports WHERE report_no = 'RPT-OWN'")["deleted_by"] is None

    # 一条事件不能直接销毁一份还在用的报告：不在回收站里就忽略
    assert report_state(client, a, "RPT-OWN", "purge") == {"ok": True, "ignored": True}
    assert hub.db.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-OWN'")["deleted_at"] is None
    assert hub.storage.exists(artifact)

    assert report_state(client, a, "RPT-OWN", "delete") == {"ok": True}
    assert report_state(client, a, "RPT-OWN", "purge") == {"ok": True}
    assert hub.db.one("SELECT report_no FROM reports WHERE report_no = 'RPT-OWN'") is None
    assert not hub.storage.exists(artifact)


def test_report_state_multi_station_terminal_and_station_owner(hub):
    """归属规则不误伤正常用法：一台终端服务多个工位时，它替别的工站传的报告归它管；
    一个工站自己登记的终端能管这个工站的全部报告；和这份报告毫不相干的第三方 token 管不了。"""
    client = hub.client
    token_a = make_device(client, "ST-A", "A 工站")
    a = device_headers(token_a)
    handshake(client, token_a, "ST-A", "dev_a_00000001")
    for code in ("ST-A", "ST-B", "ST-C"):
        push_station(client, a, code)
    ingest_run(client, a, run_payload("RPT-MS", station="ST-B", sn="SN-MS"))
    assert report_state(client, a, "RPT-MS", "delete") == {"ok": True}, "自己传的报告（工站是 ST-B）能删"

    b = device_headers(make_device(client, "ST-B", "B 工站"))
    assert report_state(client, b, "RPT-MS", "restore") == {"ok": True}, "ST-B 工站自己的终端能恢复本工站的报告"

    c = device_headers(make_device(client, "ST-C", "C 工站"))
    assert report_state(client, c, "RPT-MS", "purge") == {"ok": True, "ignored": True}
    assert hub.db.one("SELECT deleted_at FROM reports WHERE report_no = 'RPT-MS'")["deleted_at"] is None


def test_report_state_site_account_relays_any_station(tmp_path):
    """云端收到的是厂内 Hub 转发的数据（站点接入账号，工站编号 ``*``）：工站在厂内已经校验过，不再按工站拦。"""
    root = tmp_path / "cloud"
    cloud_app = create_app(
        HubDatabase(root / "hub.db"), storage=ArtifactStorage(root / "artifacts"),
        role="cloud", sites_dir=root / "sites", firmware_root=root / "firmware", uplink_autostart=False,
    )
    with TestClient(cloud_app) as cloud:
        login(cloud)
        headers = device_headers(cloud.post("/api/hub/sites", json={"code": "huaibei", "name": "淮北工厂"}).json()["token"])
        ingest_run(cloud, headers, run_payload("RPT-C1", station="ST-B", sn="SN-C1"))
        assert report_state(cloud, headers, "RPT-C1", "delete", username="admin") == {"ok": True}
        site = HubDatabase(root / "sites" / "huaibei" / "hub.db")
        assert site.one("SELECT deleted_by FROM reports WHERE report_no = 'RPT-C1'")["deleted_by"] == "admin"
        assert report_state(cloud, headers, "RPT-C1", "purge") == {"ok": True}
        assert site.one("SELECT report_no FROM reports WHERE report_no = 'RPT-C1'") is None


def test_report_state_events_carry_the_operator(terminal):
    """终端上谁把报告移入回收站，这个人的用户名随事件上报（服务器记在报告的 deleted_by 上）。"""
    client, database = terminal.client, terminal.db
    definition = v1_script([{"type": "set", "variable": "v", "value": "1"}, {"type": "assert", "actual": "${v}", "operator": "equals", "expected": "1"}])
    script_id = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_2026_12_12"}, json={"definition": definition}).json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN-OP", "script_id": script_id}).json()["can_start"]
    run = client.post("/api/test-runs", json={"sn": "SN-OP", "script_id": script_id}).json()
    for _ in range(400):
        if client.get(f"/api/test-runs/{run['id']}").json()["status"] != "RUNNING":
            break
        time.sleep(0.05)
    report = database.one("SELECT id, report_no FROM reports WHERE run_id = ?", (run["id"],))
    assert report is not None and client.delete(f"/api/reports/{report['id']}").status_code == 200

    payload = json.loads(database.one("SELECT payload_json FROM sync_outbox WHERE kind = 'report.state'")["payload_json"])
    assert (payload["report_no"], payload["action"], payload["username"]) == (report["report_no"], "delete", "admin")
    # 补传历史时带的操作人是当初删它的那位（本地记录里有）；没有记录才不带
    with database.transaction() as connection:
        ingest.enqueue_report_state(connection, "RPT-OLD", "delete", "run_old", username="op_zhang")
        ingest.enqueue_report_state(connection, "RPT-NONE", "delete", "run_none")
    events = {
        json.loads(row["payload_json"])["report_no"]: json.loads(row["payload_json"])
        for row in database.all(
            "SELECT payload_json FROM sync_outbox WHERE kind = 'report.state' AND entity_key IN ('RPT-OLD:delete', 'RPT-NONE:delete')"
        )
    }
    assert {name: event.get("username") for name, event in events.items()} == {"RPT-OLD": "op_zhang", "RPT-NONE": None}


# ---------- BUG-02：run.id 路径穿越 ----------


def test_bug02_run_id_cannot_escape_the_outbox(tmp_path):
    """报告里的辅助函数级实测：带 ``..`` 的运行包 id 能覆盖报告制品、把发件箱外的文件删掉、在数据目录外写文件。"""
    data_dir = tmp_path / "hub-data"
    (data_dir / "artifacts" / "reports").mkdir(parents=True)
    victim = data_dir / "artifacts" / "reports" / "RPT-VICTIM.json.gz"
    victim.write_bytes(b"victim")

    for bad in ("x/../../artifacts/reports/RPT-VICTIM", "x/../../../escaped", "..\\escaped", "a/b", ".hidden", "CON", "r" * 101, "run.1"):
        with pytest.raises(ValueError):
            ingest.write_bundle(data_dir, bad, {"run": {"id": bad}})
    assert victim.read_bytes() == b"victim"
    assert not list(tmp_path.rglob("escaped.json.gz")), "不能在数据目录外写出文件"
    assert not list(tmp_path.rglob("*.tmp")), "被拒绝的运行包不留临时文件"

    # 确认 / 丢弃 / 读取只认 sync-outbox/ 这一层里的文件
    for relative in (
        "artifacts/reports/RPT-VICTIM.json.gz",
        "sync-outbox/../artifacts/reports/RPT-VICTIM.json.gz",
        "sync-outbox/../../escaped.json.gz",
    ):
        ingest.drop_bundle(data_dir, relative)
        with pytest.raises(ValueError):
            ingest.read_bundle(data_dir, relative)
    assert victim.read_bytes() == b"victim"

    # 合法的运行包照常：写入、读回、确认后删除
    relative = ingest.write_bundle(data_dir, "run_9f3c01_A", {"run": {"id": "run_9f3c01_A"}})
    assert relative == "sync-outbox/run_9f3c01_A.json.gz"
    assert ingest.read_bundle(data_dir, relative) == {"run": {"id": "run_9f3c01_A"}}
    ingest.drop_bundle(data_dir, relative)
    assert not (data_dir / relative).exists()
    assert ingest.valid_run_id("run_" + "a" * 32) and not ingest.valid_run_id("") and not ingest.valid_run_id(None)


def test_bug02_hub_rejects_run_ids_that_are_not_file_names(hub):
    """接口级：开了云端上报的 Hub 上，设备提交带 ``..`` 的 run.id 会被拼成上报文件名——必须在落任何文件之前拒掉。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    saved = client.put("/api/hub/uplink/config", json={"enabled": True, "url": "http://127.0.0.1:9/cloud", "token": "tok"})
    assert saved.status_code == 200, saved.text
    ingest_run(client, a, run_payload("RPT-VICTIM", sn="SN-V"))
    before = client.get("/api/hub/reports/RPT-VICTIM/download").content

    payload = run_payload("RPT-EVIL", sn="SN-E")
    payload["run"]["id"] = "x/../../artifacts/reports/RPT-VICTIM"
    response = client.post("/api/v1/ingest/run", headers=a, json=payload)
    assert response.status_code == 422 and "run.id" in response.json()["detail"]
    # 单步调试的运行包不需要报告，是同一条路上最省事的入口
    debug = {"run": {"id": "x/../../../escaped", "station": "ST-A", "debug": True, "status": "PASS"}, "items": [], "controls": []}
    assert client.post("/api/v1/ingest/run", headers=a, json=debug).status_code == 422

    assert client.get("/api/hub/reports/RPT-VICTIM/download").content == before, "已有报告的文件不能被覆盖"
    assert not list(hub.db.path.parent.parent.rglob("escaped.json.gz"))
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports WHERE report_no = 'RPT-EVIL'")["n"] == 0
    # 上报队列里只有 RPT-VICTIM 自己那个正常的运行包
    assert sorted(path.name for path in (hub.db.path.parent / "sync-outbox").iterdir()) == ["run_RPT-VICTIM.json.gz"]


# ---------- BUG-04：SN 的型号绑定被后到数据覆盖 ----------


def test_bug04_sn_model_binding_is_not_overwritten_by_later_data(hub):
    """同一个 SN 先后报了两个型号：保留先绑定的；扫码放行事件带别的型号、后到的报告，都不改写已有绑定。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    push_station(client, a, "ST-A")
    ingest_run(client, a, run_payload("RPT-1", sn="SN-M03B", model="MODEL-C1", run_id="run_1"))
    ingest_run(client, a, run_payload("RPT-2", sn="SN-M03B", model="MODEL-D2", run_id="run_2"))
    assert hub.db.one("SELECT product_model FROM sn_registry WHERE sn = 'SN-M03B'")["product_model"] == "MODEL-C1"
    assert client.get("/api/hub/sn/SN-M03B").json()["sites"][0]["product_model"] == "MODEL-C1", "追溯页按第一次的绑定显示"

    scanned = client.post("/api/v1/ingest/scan", headers=a, json={"station": "ST-A", "batch_id": "scan-1", "events": [
        {"id": 1, "sn": "SN-M03B", "product_model": "MODEL-Z9", "can_start": True, "created_at": utc_now()},
        {"id": 2, "sn": "SN-NEW", "product_model": "MODEL-Z9", "can_start": True, "created_at": utc_now()},
    ]})
    assert scanned.status_code == 200, scanned.text

    def binding(sn: str) -> str:
        return hub.db.one("SELECT product_model FROM sn_registry WHERE sn = ?", (sn,))["product_model"]

    assert binding("SN-M03B") == "MODEL-C1", "扫码事件不改写已有的绑定"
    assert binding("SN-NEW") == "MODEL-Z9", "没绑定过的 SN 照常建立绑定"
    # 反过来：扫码先绑定，后到的报告带别的型号，同样不改
    ingest_run(client, a, run_payload("RPT-3", sn="SN-NEW", model="MODEL-OTHER", run_id="run_3"))
    assert binding("SN-NEW") == "MODEL-Z9"
    # 还没绑定型号的条目遇到带型号的数据时补上
    hub.db.execute(
        "INSERT INTO sn_registry(sn, product_model, first_seen_at, last_seen_at, last_station_code) VALUES ('SN-EMPTY', '', ?, ?, 'ST-A')",
        (utc_now(), utc_now()),
    )
    ingest_run(client, a, run_payload("RPT-4", sn="SN-EMPTY", model="MODEL-FILL", run_id="run_4"))
    assert binding("SN-EMPTY") == "MODEL-FILL"


# ---------- BUG-05：断言正则灾难性回溯 ----------

NESTED = "有嵌套的可变长度重复"
ADJACENT = "有相邻的可变长度重复能匹配同样的字符"
AMBIGUOUS_BRANCH = "重复的内容里有多个分支能匹配同样的字符"

# 会把终端卡死的几类写法，以及各自最坏的输入（都实测卡死过）；顺序即下面参数化用例的顺序
FREEZING_PATTERNS = [
    ("(a+)+$", "a" * 60 + "-", NESTED),  # 报告里的复现输入：嵌套的可变长度重复
    (r".*\d+x", "1" * 5000, ADJACENT),  # 并列的可变长度重复：超过 25 秒
    (r"(?:aa|a.)*b", "a" * 200, AMBIGUOUS_BRANCH),  # 重复的内容里几个分支能匹配同样的字符：50 个 a 就要 4 秒
    (r"(?:a|){20}b", "a" * 5000, ADJACENT),  # 固定次数的重复里带空分支
]
FREEZING_IDS = ["嵌套重复", "并列重复", "重复里的多选一", "固定次数里的空分支"]


def assert_errors(action: dict) -> list[str]:
    with pytest.raises(ScriptValidationError) as info:
        compile_script(v1_script([action]))
    return info.value.errors


def test_bug05_risky_assert_regex_is_rejected_when_saving():
    """保存流程时拦下回溯量会失控的断言正则（与“文本提数”同一道检查）；正常写法照常通过。"""
    for pattern, _text, reason in FREEZING_PATTERNS:
        assert any(f"actions[0].expected {reason}" in text for text in assert_errors(assert_action(expected=pattern))), pattern
    assert any("actions[0].expected 正则无效" in text for text in assert_errors(assert_action(expected="[")))
    for pattern in (r"^V?\d+(\.\d+)?$", "ERROR|FAULT", r"^(SN-)+\d+$", "^OK$", r"^\d+\s*\d+$"):
        assert compile_script(v1_script([assert_action(expected=pattern)]))["steps"][0]["actions"] == [assert_action(expected=pattern)]


def test_bug05_runtime_guard_rejects_exponential_regex():
    """升级前存下来、没经过保存时检查的流程：指数级的写法执行到这种断言当场失败，根本不去匹配（空文本也一样）。"""
    for pattern, reason in (("(a+)+$", NESTED), (r"(?:aa|a.)*b", AMBIGUOUS_BRANCH)):
        with pytest.raises(ValueError, match=reason):
            _assert("aaaa-", "regex", pattern)
        with pytest.raises(ValueError, match=reason):
            _assert("", "regex", pattern)


def test_bug05_runtime_guard_gives_each_regex_its_own_safe_length():
    """回溯量偏大但不是指数级的写法（升级前的流程里可能有）：短文本上照常匹配，文本超过这个正则的安全长度才拒绝。"""
    limit = regex_safe_length(r".*\d+x")
    assert 0 < limit < REGEX_ASSERT_MAX_CHARS
    assert _assert("V1.2", "regex", r".*\d+") is True
    assert _assert("a" * limit, "regex", r".*\d+x") is False
    with pytest.raises(ValueError, match=f"安全长度 {limit} "):
        _assert("a" * (limit + 1), "regex", r".*\d+x")
    # 没有回溯风险的写法用的是统一的上限
    with pytest.raises(ValueError, match=f"上限 {REGEX_ASSERT_MAX_CHARS} "):
        _assert("a" * (REGEX_ASSERT_MAX_CHARS + 1), "regex", r"^a+$")
    assert _assert("a" * REGEX_ASSERT_MAX_CHARS, "regex", r"^a+$") is True
    assert _assert("V3.85", "regex", r"^V?\d+(\.\d+)?$") is True
    assert _assert("V3.85", "regex", "^X") is False
    assert _assert(None, "regex", "x") is False


@pytest.mark.parametrize("pattern, text, reason", FREEZING_PATTERNS, ids=FREEZING_IDS)
def test_bug05_risky_regex_cannot_freeze_the_process(pattern, text, reason):
    """会卡死的写法连同最坏的输入放到子进程里限时跑：真卡住时这里是一个干净的超时失败，而不是整个测试进程被拖死。"""
    code = "import sys; from testsystem.executor import _assert; _assert(sys.argv[1], 'regex', sys.argv[2])"
    result = subprocess.run(
        [sys.executable, "-c", code, text, pattern], capture_output=True, text=True, encoding="utf-8", timeout=30,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode != 0 and reason in result.stderr, result.stderr[-400:]


@pytest.mark.parametrize("pattern, reason", [(pattern, reason) for pattern, _text, reason in FREEZING_PATTERNS], ids=FREEZING_IDS)
def test_bug05_risky_assert_regex_cannot_be_saved(terminal, pattern, reason):
    """报告里的复现步骤：带这种断言的流程，校验与新建都要被拒。"""
    client = terminal.client
    definition = v1_script([
        {"type": "set", "variable": "v", "value": "a" * 60 + "-"},
        {"type": "assert", "actual": "${v}", "operator": "regex", "expected": pattern},
    ])
    # 校验接口把错误放在响应体里返回（valid=false），新建接口直接 422
    validated = client.post("/api/scripts/validate", json={"definition": definition})
    assert validated.status_code == 200 and validated.json()["valid"] is False
    assert reason in validated.text
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_bug_report_2026_12_12"}, json={"definition": definition})
    assert created.status_code == 422 and reason in created.text
    assert terminal.db.one("SELECT COUNT(*) AS n FROM scripts WHERE name = ?", (definition["name"],))["n"] == 0


def test_bug05_regexes_saved_before_the_check_cannot_stall_sn_validation(terminal):
    """同一个入口别处也有：升级前存下的 SN 规则绕过了保存时的检查，扫码与老化校验时也不去匹配，明确报错让人去改规则。

    输入取得很短（旧代码上一瞬间就跑完、报的是“格式不符合规则”），这样这条用例在旧代码上是干脆的失败而不是把测试进程拖死。
    """
    terminal.db.save_setting("sn_pattern", r"(?:aa|a.)*b")
    with pytest.raises(HTTPException) as scanned:
        app_module._validate_sn("a" * 12)
    assert scanned.value.status_code == 500 and "SN 校验规则有回溯风险" in scanned.value.detail
    with pytest.raises(AgingError, match="SN 校验规则有回溯风险"):
        app_module.aging_manager._validate_sn("a" * 12)
    # 正常的 SN 规则照常校验
    terminal.db.save_setting("sn_pattern", r"^[A-Z]{2}-\d{4,10}$")
    assert app_module._validate_sn("SN-0001") == "SN-0001"
    assert app_module.aging_manager._validate_sn("SN-0001") == "SN-0001"


# ---------- BUG-06：报告制品文件名碰撞 ----------


def test_bug06_report_files_never_collide(tmp_path):
    """报告里的实测：``RPT 1`` 与 ``RPT_1`` 清洗后是同一个文件名，互相覆盖、删一个带走另一个。"""
    storage = ArtifactStorage(tmp_path / "artifacts")

    def save(report_no: str, sn: str) -> str:
        return storage.save_report(report_no, {"report_no": report_no, "sn": sn})[0]

    def sn_of(relative: str) -> str:
        return storage.load_json(storage.read_report(relative))["sn"]

    spaced, underscored = save("RPT 1", "A"), save("RPT_1", "B")
    assert spaced != underscored
    assert (sn_of(spaced), sn_of(underscored)) == ("A", "B")
    storage.discard_report(spaced)
    assert sn_of(underscored) == "B"
    # Windows 的文件名不区分大小写：只差大小写的报告号也不能落到同一个文件
    assert save("rpt-9", "L") != save("RPT-9", "U")
    # 超长报告号只有结尾不同：截断后靠哈希区分
    assert save("RPT-" + "x" * 200 + "-A", "LA") != save("RPT-" + "x" * 200 + "-B", "LB")
    # Windows 保留设备名（CON、NUL…）不能当文件名：要照常落得下盘
    reserved = save("CON", "C")
    assert (tmp_path / "artifacts" / reserved).is_file() and sn_of(reserved) == "C"
    # 库里存出来的路径才算数：带 ``..`` 的相对路径一律不认
    with pytest.raises(ValueError):
        storage.read_report("reports/../../secret.json.gz")
    assert not storage.exists("reports/../../secret.json.gz")
    outside = tmp_path / "outside.json.gz"
    outside.write_bytes(b"keep")
    storage.discard_report("reports/../outside.json.gz")
    assert outside.read_bytes() == b"keep", "带 .. 的路径删不到制品目录外的文件"


def test_bug06_colliding_report_numbers_keep_their_own_reports(hub):
    """接口级：两份报告号清洗后同名的报告，各自下载到各自的内容；彻底删除一份，另一份不受影响。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    for index, report_no in enumerate(("RPT 1", "RPT_1"), start=1):
        ingest_run(client, a, run_payload(report_no, sn=f"SN-{index}", run_id=f"run_collision_{index}"))
    assert client.get("/api/hub/reports/RPT 1/download").json()["sn"] == "SN-1"
    assert client.get("/api/hub/reports/RPT_1/download").json()["sn"] == "SN-2"

    assert client.delete("/api/reports/RPT 1").status_code == 200
    assert client.delete("/api/reports/RPT 1/purge").status_code == 200
    assert client.get("/api/hub/reports/RPT_1/download").json()["sn"] == "SN-2"
    assert client.get("/api/reports/RPT_1").json()["sn"] == "SN-2"


def test_bug06_legacy_reports_sharing_one_file_are_not_deleted_together(hub):
    """升级前存的报告是按报告号清洗文件名的，两份报告共用一个文件的情况已经可能存在：
    彻底删除其中一份，文件要留给另一份；最后一份引用它的报告也删掉后才删文件。"""
    client = hub.client
    shared, _sha, _size = hub.storage.save_report("RPT_1", {"report_no": "RPT_1", "sn": "shared"})
    for report_no in ("RPT 1", "RPT_1"):
        seed_report(hub.db, report_no, f"SN-{report_no}")
        hub.db.execute("UPDATE reports SET artifact_path = ? WHERE report_no = ?", (shared, report_no))
    assert client.get("/api/reports/RPT 1/download").json()["sn"] == "shared"

    assert client.delete("/api/reports/RPT 1").status_code == 200
    assert client.delete("/api/reports/RPT 1/purge").status_code == 200
    assert hub.storage.exists(shared)
    assert client.get("/api/reports/RPT_1/download").json()["sn"] == "shared"

    assert client.delete("/api/reports/RPT_1").status_code == 200
    assert client.delete("/api/reports/RPT_1/purge").status_code == 200
    assert not hub.storage.exists(shared)


# ---------- BUG-07：回收站里的报告仍可被任意登录用户下载 ----------


def test_bug07_trashed_report_is_downloadable_by_admin_only(hub):
    """报告里的复现步骤：报告进回收站后，operator 还能从 /api/hub/reports/…/download 下载。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    ingest_run(client, a, run_payload("RPT-EXP-L03", sn="HUB-SN-L03"))
    assert client.delete("/api/reports/RPT-EXP-L03").status_code == 200
    assert client.get("/api/hub/reports", params={"sn": "HUB-SN-L03"}).json()["total"] == 0

    # 与控制台一致：管理员还能下载（恢复前先留证据），其他登录用户当它不存在
    assert client.get("/api/hub/reports/RPT-EXP-L03/download").status_code == 200
    operator = TestClient(hub.app)
    login(operator, "operator", "operator123")
    try:
        assert operator.get("/api/hub/reports/RPT-EXP-L03/download").status_code == 404
        assert operator.get("/api/hub/reports/RPT-EXP-L03").status_code == 404
    finally:
        operator.close()
    assert client.post("/api/reports/RPT-EXP-L03/restore").status_code == 200
    assert client.get("/api/hub/reports/RPT-EXP-L03/download").status_code == 200


def test_download_reports_a_missing_report_file_as_gone(hub):
    """库里有记录、文件已经不在了：下载返回 410（接口文档写的也是 410），不是 500。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    ingest_run(client, a, run_payload("RPT-GONE"))
    artifact = hub.db.one("SELECT artifact_path FROM reports WHERE report_no = 'RPT-GONE'")["artifact_path"]
    hub.storage.discard_report(artifact)
    response = client.get("/api/hub/reports/RPT-GONE/download")
    assert response.status_code == 410 and "RPT-GONE" in response.json()["detail"]
