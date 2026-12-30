"""正式黑盒测试报告（BB-TEST-20261212-01，blackbox_test/黑盒测试报告.md）缺陷的回归测试。

每条用例对着报告里的复现步骤写，在没有修复的代码上会失败（500 / 错误状态码 / 落库成功）。
注意与 tests/test_bug_report_2026_12_12.py 是两份不同的报告：那份的 BUG-01~07 是
token 越权 / 路径穿越 / 正则回溯，这份的 BUG-01~07 是 Hub 数据接收接口的载荷类型校验。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.flasher as flasher
import testsystem.flow_table as flow_table
from hub_console_helpers import device_headers, login, make_device, make_hub
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.utils import utc_now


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


def run_payload(report_no: str, *, station: str = "ST-A", sn: str = "SN-1", run_id: str = "") -> dict[str, Any]:
    """一台终端上传的运行包（一次通过的正式测试，结构与终端发件箱一致）。"""
    now = utc_now()
    return {
        "run": {
            "id": run_id or f"run_{report_no}", "station": station, "sn": sn, "product_model": "PROD-1",
            "flow_uid": "flow_test_1", "flow_version": 1, "status": "PASS", "operator": "tester",
            "started_at": now, "finished_at": now, "duration_ms": 1000,
        },
        "items": [{"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": "PASS", "duration_ms": 100}],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no, "status": "PASS", "summary": {"passed": 1, "failed": 0},
            "report_json": {"report_no": report_no, "sn": sn, "product_model": "PROD-1", "status": "PASS"},
            "started_at": now, "finished_at": now, "duration_ms": 1000,
        },
    }


def device(client: TestClient, station: str = "ST-A") -> dict[str, str]:
    """一台只登记了 token 的终端（数据接收用不到握手）。"""
    return device_headers(make_device(client, station))


# ---------- BUG-01~07：载荷类型不对必须 422（带字段名），不能 500 ----------


def test_bug01_ingest_run_rejects_non_integer_fields(hub):
    """报告 BUG-01：run.flow_version="abc" 原来直接 500。"""
    client = hub.client
    headers = device(client)
    payload = run_payload("RPT-B01")
    payload["run"]["flow_version"] = "abc"
    response = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert response.status_code == 422 and "run.flow_version" in response.json()["detail"]
    # 拒收发生在落任何文件之前：报告制品目录保持为空
    assert not (hub.storage.root / "reports").exists()
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports WHERE report_no = 'RPT-B01'")["n"] == 0
    # 同一条路上的其他整数字段（报告没写全，但根因相同）
    for field in ("duration_ms", "clock_skew_ms"):
        payload = run_payload(f"RPT-B01-{field}")
        payload["run"][field] = "abc"
        assert client.post("/api/v1/ingest/run", headers=headers, json=payload).status_code == 422, field
    # run / report 必须是对象；批量数组必须是对象数组
    assert client.post("/api/v1/ingest/run", headers=headers, json={"run": 5}).status_code == 422
    payload = run_payload("RPT-B01-items")
    payload["items"] = 5
    assert client.post("/api/v1/ingest/run", headers=headers, json=payload).status_code == 422
    # 合法载荷照常入库
    assert client.post("/api/v1/ingest/run", headers=headers, json=run_payload("RPT-B01-OK")).status_code == 200


def test_bug02_scan_events_must_be_an_object_array(hub):
    """报告 BUG-02：events=5 对整数做列表推导原来直接 500。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/scan", headers=headers,
        json={"station": "ST-A", "batch_id": "scan-b02", "events": 5},
    )
    assert response.status_code == 422 and "events" in response.json()["detail"]


def test_bug03_scan_event_ids_must_be_integers(hub):
    """报告 BUG-03：events[0].id="abc" 的 int() 强转原来直接 500；合法事件照常入库。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/scan", headers=headers,
        json={"station": "ST-A", "batch_id": "scan-b03", "events": [
            {"id": "abc", "sn": "SN-B3", "can_start": True, "created_at": utc_now()},
        ]},
    )
    assert response.status_code == 422 and "events[].id" in response.json()["detail"]
    assert hub.db.one("SELECT COUNT(*) AS n FROM scan_events WHERE station_code = 'ST-A'")["n"] == 0
    ok = client.post(
        "/api/v1/ingest/scan", headers=headers,
        json={"station": "ST-A", "batch_id": "scan-b03-ok", "events": [
            {"id": 1, "sn": "SN-B3", "can_start": False, "created_at": utc_now()},
        ]},
    )
    assert ok.status_code == 200 and ok.json()["count"] == 1


def test_bug04_audit_records_must_be_an_object_array(hub):
    """报告 BUG-04：records=5 对整数迭代原来直接 500；记录里的整数字段同样校验。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/audit", headers=headers,
        json={"station": "ST-A", "batch_id": "audit-b04", "records": 5},
    )
    assert response.status_code == 422 and "records" in response.json()["detail"]
    response = client.post(
        "/api/v1/ingest/audit", headers=headers,
        json={"station": "ST-A", "batch_id": "audit-b04b", "records": [
            {"id": "abc", "username": "op", "action": "登录", "created_at": utc_now()},
        ]},
    )
    assert response.status_code == 422 and "records[].id" in response.json()["detail"]


def test_bug05_flash_records_must_be_an_object_array(hub):
    """报告 BUG-05：records=5 对整数迭代原来直接 500；记录字段类型不对同样 422。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b05", "records": 5},
    )
    assert response.status_code == 422 and "records" in response.json()["detail"]
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b05b", "records": [{"local_id": 1, "duration_ms": "abc"}]},
    )
    assert response.status_code == 422 and "records[].duration_ms" in response.json()["detail"]


def test_bug06_flash_job_id_must_be_an_integer(hub):
    """报告 BUG-06：job.id="abc" 的 int() 强转原来直接 500；合法任务照常入库。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b06", "records": [], "job": {"id": "abc", "status": "RUNNING"}},
    )
    assert response.status_code == 422 and "job.id" in response.json()["detail"]
    assert hub.db.one("SELECT COUNT(*) AS n FROM flash_jobs WHERE station_code = 'ST-A'")["n"] == 0
    ok = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b06-ok", "records": [], "job": {"id": 3, "status": "RUNNING"}},
    )
    assert ok.status_code == 200
    assert hub.db.one("SELECT status FROM flash_jobs WHERE station_code = 'ST-A' AND local_id = 3")["status"] == "RUNNING"


def test_bug23_ingest_flash_accepts_jobs_array(hub):
    """报告 BUG-23：按文档发 jobs 数组原来被静默丢弃（200 count=0）；现在逐个处理，
    非法元素（非对象 / job.id 非法）422 带字段名，不再无声丢数据。"""
    client = hub.client
    headers = device(client)
    # 非法元素：job.id 非法 → 422 带字段名（不再 200 count=0 静默丢弃）
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b23", "jobs": [{"id": "abc", "status": "DONE"}]},
    )
    assert response.status_code == 422 and "job.id" in response.json()["detail"]
    assert hub.db.one("SELECT COUNT(*) AS n FROM flash_jobs WHERE station_code = 'ST-A'")["n"] == 0
    # 结构不对：jobs 非数组 / 元素非对象 → 422
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b23b", "jobs": 5},
    )
    assert response.status_code == 422 and "jobs" in response.json()["detail"]
    response = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b23c", "jobs": ["abc"]},
    )
    assert response.status_code == 422 and "jobs" in response.json()["detail"]
    # 合法数组：逐个入库，count = records + jobs 处理条数
    ok = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b23-ok", "records": [], "jobs": [
            {"id": 7, "status": "OK"}, {"id": 8, "status": "FAIL"},
        ]},
    )
    assert ok.status_code == 200 and ok.json()["count"] == 2
    statuses = {row["local_id"]: row["status"] for row in hub.db.all(
        "SELECT local_id, status FROM flash_jobs WHERE station_code = 'ST-A' AND local_id IN (7, 8)"
    )}
    assert statuses == {7: "OK", 8: "FAIL"}
    # 终端现行口径（job 单对象）不受影响
    single = client.post(
        "/api/v1/ingest/flash", headers=headers,
        json={"station": "ST-A", "batch_id": "flash-b23-single", "job": {"id": 9, "status": "RUNNING"}},
    )
    assert single.status_code == 200 and single.json()["count"] == 0
    assert hub.db.one("SELECT status FROM flash_jobs WHERE station_code = 'ST-A' AND local_id = 9")["status"] == "RUNNING"


def test_bug07_aging_channel_numbers_must_be_integers(hub):
    """报告 BUG-07：channels[0].channel_no="abc" 的 int() 强转原来直接 500；事务要整体回滚。"""
    client = hub.client
    headers = device(client)
    response = client.post(
        "/api/v1/ingest/aging", headers=headers,
        json={"station": "ST-A", "batch_id": "aging-b07", "job": {"id": "job-b07"}, "channels": [
            {"channel_no": "abc"},
        ]},
    )
    assert response.status_code == 422 and "channels[].channel_no" in response.json()["detail"]
    assert hub.db.one("SELECT COUNT(*) AS n FROM aging_jobs WHERE station_code = 'ST-A'")["n"] == 0
    ok = client.post(
        "/api/v1/ingest/aging", headers=headers,
        json={"station": "ST-A", "batch_id": "aging-b07-ok", "job": {"id": "job-b07"}, "channels": [
            {"channel_no": 1, "status": "RUNNING"},
        ]},
    )
    assert ok.status_code == 200 and ok.json()["channels"] == 1


# ---------- BUG-08：老化导出对不存在的任务要 404（响应头发出之前校验） ----------


def test_bug08_export_missing_job_returns_404(terminal):
    """报告 AGE-139：原来流式生成器里的校验来不及改状态码，客户端拿到 200 加空内容。"""
    response = terminal.client.get("/api/aging/jobs/aging-nope/export")
    assert response.status_code == 404 and "老化任务不存在" in response.json()["detail"]


# ---------- BUG-09：系统设置不接受纯空白 ----------


def test_bug09_settings_reject_whitespace_only_required_fields(terminal):
    """报告 AUTH-098/099：纯空白 strip 后落成空串，SN 规则一空所有扫码预检都被拦。"""
    client = terminal.client
    before = client.get("/api/settings").json()
    for key, label in (("station_id", "终端工位"), ("operator", "默认操作员"), ("sn_pattern", "SN 校验规则")):
        response = client.put("/api/settings", json={key: "   "})
        assert response.status_code == 422 and label in response.json()["detail"], key
    assert client.get("/api/settings").json() == before, "被拒的设置不能改动任何值"
    # 正常值照常保存，首尾空白会被清掉
    assert client.put("/api/settings", json={"station_id": "  ST-9  "}).status_code == 200
    assert client.get("/api/settings").json()["station_id"] == "ST-9"


# ---------- BUG-10/11：固件上传的文件名边界 ----------


def test_bug10_upload_firmware_with_max_length_name_is_rejected_readably(terminal):
    """报告 FLS-013：255 字符文件名加上暂存目录超过 Windows 路径上限，原来写盘时 500。"""
    client = terminal.client
    response = client.post(
        "/api/firmware/upload", headers={"X-Change-Note": "Regression: test_blackbox_report_fixes"}, params={"name": "f" * 251 + ".bin", "version": "1.0.0"}, content=b"binary"
    )
    assert response.status_code == 422 and "文件名过长" in response.json()["detail"]
    assert client.get("/api/firmware").json() == []


def test_bug11_upload_firmware_rejects_windows_illegal_names_without_leaving_garbage(terminal):
    """报告 FLS-016：冒号是 NTFS 交换数据流，原来 500 还在固件仓留下 0 字节宿主文件。"""
    client = terminal.client
    for bad in ("bb:bad.bin", "a<b.bin", "fw|g.bin", "fw?.bin", "fw\"g.bin", "fw.bin.", "CON.bin"):
        response = client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_blackbox_report_fixes"}, params={"name": bad, "version": "1.0.0"}, content=b"d")
        assert response.status_code == 422, bad
    assert not list(flasher.firmware_dir().glob("bb*")), "固件仓不能留下垃圾文件"
    assert client.get("/api/firmware").json() == []
    # 正常上传照常登记
    ok = client.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_blackbox_report_fixes"}, params={"name": "main.bin", "version": "1.0.0"}, content=b"\x00bin")
    assert ok.status_code == 201 and flasher.find_firmware("main.bin")["name"] == "main.bin"


# ---------- BUG-12：between 断言的上下限顺序在保存时就拦下 ----------


def between_script(expected: list[float]) -> dict[str, Any]:
    """单个 between 断言的 v1 流程。"""
    return {
        "schema_version": 1, "name": "区间断言", "product_model": "BB-1206", "variables": {},
        "steps": [{
            "id": "check", "name": "检查", "protocol": "simulator", "timeout_ms": 5000, "retries": 0,
            "on_fail": "stop",
            "actions": [{"type": "assert", "actual": "${v}", "operator": "between", "expected": expected}],
        }],
    }


def test_bug12_between_bounds_must_be_ordered():
    """报告 ASRT-011：[10, 1] 原来保存成功，执行期恒判失败。"""
    with pytest.raises(ScriptValidationError) as info:
        compile_script(between_script([10, 1]))
    assert any("下限不能大于上限" in text for text in info.value.errors)
    assert compile_script(between_script([10, 20]))["steps"][0]["actions"][0]["expected"] == [10, 20]


def test_bug12_excel_range_import_rejects_reversed_bounds():
    """报告 XLS-017：Excel 导入的 13~11 也要报错；正常区间照常解析。"""
    errors: list[str] = []
    assert flow_table._range("13~11", lambda field, message: errors.append(message)) is None
    assert errors and "下限不能大于上限" in errors[0]
    assert flow_table._range("3.6~4.2", lambda field, message: errors.append(message)) == [3.6, 4.2]


# ---------- BUG-13：老化载荷的整数字段拒绝布尔 ----------


def test_bug13_aging_payload_rejects_boolean_integers(terminal):
    """报告 AGE-007：channels=true 原来被 lax 强转成 1 放行，业务守卫成死代码。"""
    client = terminal.client
    response = client.post("/api/aging/jobs", json={"name": "老化", "script_id": 1, "channels": True})
    assert response.status_code == 422 and "channels" in str(response.json()["detail"])
    response = client.post(
        "/api/aging/jobs",
        json={"name": "老化", "script_id": 1, "config": {"duration_minutes": True}},
    )
    assert response.status_code == 422 and "duration_minutes" in str(response.json()["detail"])
    assert client.post(
        "/api/aging/jobs", json={"name": "老化", "script_id": True}
    ).status_code == 422, "script_id 同样不能是布尔"


# ---------- BUG-14：对不存在的 run 提交人工交互返回 404 ----------


def test_bug14_interaction_on_missing_run_returns_404(terminal):
    """报告 RUN-039：API.md 约定运行不存在是 404，原来一律 409。"""
    response = terminal.client.post(
        "/api/test-runs/run_does_not_exist/interaction",
        json={"interaction_id": "ix-1", "action": "confirm"},
    )
    assert response.status_code == 404 and "运行" in response.json()["detail"]


# ---------- BUG-17：维修登记的不良代码必须在字典里 ----------


def test_bug17_repair_defect_code_must_be_in_dictionary(hub):
    """报告 HCS-059：任意字符串原来都能登记，维修统计按故障码聚合会出脏数据（COMM/OTHER 在预置字典里）。"""
    client = hub.client
    assert client.post("/api/repairs", json={"sn": "SN-B17", "defect_code": "不存在的故障码!!"}).status_code == 422
    assert client.post("/api/repairs", json={"sn": "SN-B17", "defect_code": "NOT_IN_DICT"}).status_code == 422
    assert client.post("/api/repairs", json={"sn": "SN-B17-1", "defect_code": "COMM"}).status_code == 201
    assert client.post("/api/repairs", json={"sn": "SN-B17-2"}).status_code == 201, "不选不良代码照常登记"
    repair_id = client.get("/api/repairs").json()["items"][0]["id"]
    assert client.put(f"/api/repairs/{repair_id}", json={"defect_code": "BOGUS"}).status_code == 422
    assert client.put(f"/api/repairs/{repair_id}", json={"defect_code": "OTHER"}).status_code == 200


# ---------- BUG-18：忽略不存在的上报失败记录返回 404 ----------


def test_bug18_dismiss_missing_uplink_error_returns_404(hub):
    """报告 HCS-101：原来 UPDATE 影响 0 行也回「已忽略」。"""
    client = hub.client
    assert client.delete("/api/hub/uplink/errors/999999").status_code == 404
    hub.db.execute(
        "INSERT INTO sync_errors(entity, entity_key, message, created_at) VALUES ('report', 'RPT-B18', '网络超时', ?)",
        (utc_now(),),
    )
    error_id = hub.db.one("SELECT id FROM sync_errors WHERE entity_key = 'RPT-B18'")["id"]
    assert client.delete(f"/api/hub/uplink/errors/{error_id}").status_code == 200
    # 重复忽略是幂等的（还是 200）；再删不存在的仍然 404
    assert client.delete(f"/api/hub/uplink/errors/{error_id}").status_code == 200
    assert client.delete("/api/hub/uplink/errors/999999").status_code == 404
