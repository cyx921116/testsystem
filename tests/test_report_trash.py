"""报告回收站、复测次数口径、看板统计与操作日志（第二轮独立审阅后的修复与补充功能）。

覆盖：管理员删除/恢复/彻底删除报告及其对复测规则、看板、MES 的影响；被打断的运行不再扣复测次数；
看板“今日”按本地日历日算并带失败项排行；操作日志记录写请求、登录与越权访问且不含密码；
单步调试控制需要流程编排功能；SN 正则的灾难性回溯护栏；通讯项密码打码；报告筛选与 CSV 导出。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.utils import (
    local_date_bounds_utc,
    local_day_bounds_utc,
    utc_now,
    utc_time_before_days,
)

FAIL = [{"type": "assert", "actual": "1", "operator": "equals", "expected": "2", "message": "故意失败"}]
PASS = [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}]


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def api(tmp_path, monkeypatch):
    database = Database(tmp_path / "trash-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    RESOURCES.reset()
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    yield admin
    RESOURCES.reset()


def operator_client() -> TestClient:
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    return client


def create_script(client: TestClient, steps: list[tuple[str, list[dict]]], name: str = "回收站流程") -> int:
    """建一个 v1 流程：每个测试项遇失败继续执行下一项（失败项排行需要多个会失败的测试项）。"""
    definition = {
        "schema_version": 1, "name": name, "product_model": "TRASH-100", "variables": {},
        "steps": [
            {
                "id": f"step{index}", "name": title, "protocol": "simulator", "timeout_ms": 10000, "retries": 0,
                "on_fail": "continue", "actions": actions,
            }
            for index, (title, actions) in enumerate(steps, 1)
        ],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_report_trash"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def run_to_completion(client: TestClient, script_id: int, sn: str) -> dict:
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200, scan.text
    assert scan.json()["can_start"] is True, scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    run = started.json()
    for _ in range(400):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError("测试运行没有结束")


def wait_finished(client: TestClient, run_id: str) -> dict:
    for _ in range(400):
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError("测试运行没有结束")


def reports_of(client: TestClient, sn: str) -> list[dict]:
    response = client.get(f"/api/reports?sn={sn}")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def start_debug_paused(client: TestClient, script_id: int, sn: str, breakpoint: str) -> str:
    """起一个单步调试运行，等到它停在断点上，返回 run_id。"""
    client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id, "debug": {"breakpoints": [breakpoint]}})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    for _ in range(400):
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["debug"] and run["debug"]["paused"]:
            return run_id
        time.sleep(0.05)
    raise AssertionError("调试运行没有停在断点上")


# ---------- 回收站 ----------


def test_delete_during_mes_upload_keeps_report_and_attempt_log(api, monkeypatch):
    """MES 尚未应答时不允许将报告移入回收站，避免彻底删除后响应无法入账。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()

    def slow_send(self, payload, report, config):
        entered.set()
        assert release.wait(10)
        return "ok"

    monkeypatch.setattr(app_module.MESUploader, "_send", slow_send)
    flow = create_script(api, [("判定", PASS)])
    run = run_to_completion(api, flow, "SN-MES-DELETING")
    url = f"/api/reports/{run['report_id']}"
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(api.post, url + "/upload")
        try:
            assert entered.wait(5)
            assert api.delete(url).status_code == 409
        finally:
            release.set()
        assert response.result().status_code == 200
    assert api.get(url).json()["mes_status"] == "SUCCESS"
    assert len(api.get(url + "/upload-logs").json()) == 1
    assert api.delete(url).status_code == 200


def test_admin_can_delete_restore_and_purge_reports(api: TestClient) -> None:
    failing = create_script(api, [("判定步骤", FAIL)])
    passing = create_script(api, [("判定步骤", PASS)])
    sn = "SN-TRASH-0001"
    assert run_to_completion(api, failing, sn)["status"] == "FAIL"
    failed_report = reports_of(api, sn)[0]
    sn_ok = "SN-TRASH-0002"
    assert run_to_completion(api, passing, sn_ok)["status"] == "PASS"
    passed_report = reports_of(api, sn_ok)[0]

    # 删除：移入回收站
    deleted = api.delete(f"/api/reports/{failed_report['id']}")
    assert deleted.status_code == 200, deleted.text
    assert "回收站" in deleted.json()["message"]
    assert deleted.json()["mes_uploaded"] is False
    # 列表里看不到了，回收站里看得到（带删除人和时间）
    assert reports_of(api, sn) == []
    trashed = api.get("/api/reports?deleted=true&include_revision=true").json()
    assert [item["id"] for item in trashed["items"]] == [failed_report["id"]]
    assert trashed["items"][0]["deleted_by"] == "admin" and trashed["items"][0]["deleted_at"]
    # 管理员仍可打开回收站里的报告核对；重复删除 409；回收站里的报告不能再上传 MES
    assert api.get(f"/api/reports/{failed_report['id']}").status_code == 200
    assert api.get(f"/api/reports/{failed_report['id']}/download").status_code == 200
    assert api.delete(f"/api/reports/{failed_report['id']}").status_code == 409
    assert api.post(f"/api/reports/{failed_report['id']}/upload").status_code == 409
    # 运行详情不再带出已删除的报告
    assert api.get(f"/api/test-runs/{failed_report['run_id']}").json()["report_id"] is None

    # 恢复
    restored = api.post(f"/api/reports/{failed_report['id']}/restore")
    assert restored.status_code == 200 and "已恢复" in restored.json()["message"]
    assert [item["id"] for item in reports_of(api, sn)] == [failed_report["id"]]
    assert reports_of(api, sn)[0]["deleted_at"] is None
    assert api.get(f"/api/test-runs/{failed_report['run_id']}").json()["report_id"] == failed_report["id"]
    assert api.post(f"/api/reports/{failed_report['id']}/restore").status_code == 409  # 不在回收站

    # 彻底删除只能对回收站里的报告做；彻底删除后运行记录一起清掉
    assert api.delete(f"/api/reports/{passed_report['id']}/purge").status_code == 409
    assert api.delete(f"/api/reports/{passed_report['id']}").status_code == 200
    # 第一份已恢复，另一份进了回收站。总数仍为一，但旧确认不能删除新成员。
    assert api.post("/api/reports/empty-trash", params={
        "expected_count": 1, "expected_revision": trashed["trash_revision"],
    }).status_code == 409
    purged = api.delete(f"/api/reports/{passed_report['id']}/purge")
    assert purged.status_code == 200 and "彻底删除" in purged.json()["message"]
    assert api.get(f"/api/reports/{passed_report['id']}").status_code == 404
    assert api.get("/api/reports?deleted=true").json()["total"] == 0
    assert app_module.database.one("SELECT 1 FROM reports WHERE id = ?", (passed_report["id"],)) is None
    assert app_module.database.one("SELECT 1 FROM test_runs WHERE id = ?", (passed_report["run_id"],)) is None
    assert app_module.database.one("SELECT 1 FROM test_items WHERE run_id = ?", (passed_report["run_id"],)) is None
    assert app_module.database.one("SELECT 1 FROM products WHERE sn = ?", (sn_ok,)) is None  # 没别的引用了，一并删除

    # 清空回收站
    assert api.delete(f"/api/reports/{failed_report['id']}").status_code == 200
    assert api.post("/api/reports/empty-trash?expected_count=2").status_code == 409
    assert api.get("/api/reports?deleted=true").json()["total"] == 1
    revision = api.get("/api/reports?deleted=true&include_revision=true").json()["trash_revision"]
    emptied = api.post("/api/reports/empty-trash", params={"expected_count": 1, "expected_revision": revision})
    assert emptied.status_code == 200 and emptied.json()["count"] == 1
    assert api.get("/api/reports?deleted=true").json()["total"] == 0
    assert app_module.database.one("SELECT COUNT(*) AS count FROM reports")["count"] == 0


def test_trash_is_admin_only(api: TestClient) -> None:
    failing = create_script(api, [("判定步骤", FAIL)])
    sn = "SN-TRASH-0003"
    run_to_completion(api, failing, sn)
    report_id = reports_of(api, sn)[0]["id"]
    operator = operator_client()
    assert operator.delete(f"/api/reports/{report_id}").status_code == 403
    assert operator.get("/api/reports?deleted=true").status_code == 403
    assert operator.post("/api/reports/empty-trash").status_code == 403
    assert api.delete(f"/api/reports/{report_id}").status_code == 200
    # 非管理员：已删除的报告按不存在处理
    assert operator.get(f"/api/reports/{report_id}").status_code == 404
    assert reports_of(operator, sn) == []
    assert operator.post(f"/api/reports/{report_id}/restore").status_code == 403


def test_deleting_report_frees_retest_attempt(api: TestClient) -> None:
    """删掉一份报告 = 那次测试不算数：复测次数跟着回来；恢复后又算回去。"""
    settings = api.get("/api/settings").json()
    saved = api.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001", "sn_pattern": settings["sn_pattern"],
        "auto_upload": False, "max_retests": 1,
    })
    assert saved.status_code == 200
    failing = create_script(api, [("判定步骤", FAIL)])
    sn = "SN-TRASH-0004"
    run_to_completion(api, failing, sn)
    run_to_completion(api, failing, sn)
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is False and "复测次数已用完" in scan["message"]
    assert api.post("/api/test-runs", json={"sn": sn, "script_id": failing}).status_code == 409

    older = sorted(reports_of(api, sn), key=lambda item: item["finished_at"])[0]
    assert api.delete(f"/api/reports/{older['id']}").status_code == 200
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is True and scan["attempt"] == 2

    assert api.post(f"/api/reports/{older['id']}/restore").status_code == 200
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is False and scan["attempt"] == 3


def test_deleting_pass_report_allows_retest(api: TestClient) -> None:
    passing = create_script(api, [("判定步骤", PASS)])
    sn = "SN-TRASH-0005"
    run_to_completion(api, passing, sn)
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": passing}).json()
    assert scan["can_start"] is False and "已测试合格" in scan["message"]
    assert api.delete(f"/api/reports/{reports_of(api, sn)[0]['id']}").status_code == 200
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": passing}).json()
    assert scan["can_start"] is True
    assert run_to_completion(api, passing, sn)["status"] == "PASS"


# ---------- 复测次数口径 ----------


def test_interrupted_run_does_not_consume_retest_attempt(api: TestClient) -> None:
    """服务重启把跑了一半的测试标成 FAIL：这一台并没有测完，不该少一次复测机会。"""
    failing = create_script(api, [("判定步骤", FAIL)])
    sn = "SN-TRASH-0006"
    now = utc_now()
    # 直接造一条“被打断”的运行：状态 FAIL、没有报告（等价于服务重启时的收尾结果）
    with app_module.database.transaction() as connection:
        connection.execute(
            "INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)", (sn, "TRASH-100", now)
        )
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
            "operator, status, debug, started_at, finished_at, error) VALUES (?, ?, ?, ?, 1, ?, 'STATION-01', 'admin', "
            "'FAIL', 0, ?, ?, '服务重启导致测试中断')",
            ("run_interrupted", sn, "TRASH-100", failing, json.dumps({"name": "x"}), now, now),
        )
    scan = api.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is True and scan["attempt"] == 1
    assert "允许复测" not in scan["message"]


def test_report_number_uses_local_date(api: TestClient) -> None:
    passing = create_script(api, [("判定步骤", PASS)])
    run_to_completion(api, passing, "SN-TRASH-0007")
    assert reports_of(api, "SN-TRASH-0007")[0]["report_no"].startswith(f"RPT-{datetime.now():%Y%m%d}-")


# ---------- 看板 ----------


def _shift(utc_text: str, *, minutes: int) -> str:
    value = datetime.fromisoformat(utc_text.replace("Z", "+00:00")) + timedelta(minutes=minutes)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def test_dashboard_counts_today_by_local_calendar_day(api: TestClient) -> None:
    passing = create_script(api, [("判定步骤", PASS)])
    failing = create_script(api, [("电压检查", FAIL), ("自检", PASS)])
    run_to_completion(api, passing, "SN-TRASH-0008")
    run_to_completion(api, failing, "SN-TRASH-0009")

    # 把两份报告的完成时间改写成本地“今天 00:10”和本地“昨天 23:50”：
    # 在 UTC+8 下这两个时刻的 UTC 日期都是“昨天”，按 UTC 截日期会把它们算到同一天
    today_start, _ = local_day_bounds_utc()
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday_start, _ = local_date_bounds_utc(yesterday)
    passed_row = reports_of(api, "SN-TRASH-0008")[0]
    failed_row = reports_of(api, "SN-TRASH-0009")[0]
    app_module.database.execute("UPDATE reports SET finished_at = ? WHERE id = ?", (_shift(today_start, minutes=10), passed_row["id"]))
    app_module.database.execute("UPDATE reports SET finished_at = ? WHERE id = ?", (_shift(yesterday_start, minutes=23 * 60 + 50), failed_row["id"]))

    board = api.get("/api/dashboard").json()
    assert board["total"] == 2 and board["passed"] == 1 and board["failed"] == 1
    assert board["today"] == 1 and board["today_passed"] == 1 and board["today_failed"] == 0
    assert board["today_yield"] == 100.0
    # 失败项排行：只有自己失败的那一项（“自检”是通过的），带上涉及的型号
    assert board["fail_ranking"] == [{"name": "电压检查", "count": 1, "products": ["TRASH-100"]}]
    assert board["fail_ranking_days"] == 7

    # 回收站里的报告不计入任何统计
    assert api.delete(f"/api/reports/{failed_row['id']}").status_code == 200
    board = api.get("/api/dashboard").json()
    assert board["total"] == 1 and board["failed"] == 0 and board["fail_ranking"] == []


def test_dashboard_ignores_paused_debug_session(api: TestClient) -> None:
    """单步调试暂停中的运行不算“工位正在测试”。"""
    script_id = create_script(api, [("第一项", PASS), ("第二项", PASS)])
    run_id = start_debug_paused(api, script_id, "SN-TRASH-0010", "step2")
    try:
        assert api.get("/api/dashboard").json()["active_run_id"] is None
        assert api.get("/api/test-runs/active").json() == []
    finally:
        api.post(f"/api/test-runs/{run_id}/debug", json={"command": "stop"})
        wait_finished(api, run_id)


# ---------- 操作日志 ----------


def test_audit_log_records_writes_logins_and_denials(api: TestClient) -> None:
    # 登录成功与失败都留痕（不带密码）
    stranger = TestClient(app_module.app)
    assert stranger.post("/api/auth/login", json={"username": "nobody", "password": "wrong-pass-1"}).status_code == 401
    # 写请求：新建流程 → 带流程名
    script_id = create_script(api, [("判定步骤", PASS)], name="日志流程")
    api.put(f"/api/scripts/{script_id}", headers={"X-Change-Note": "Regression: test_report_trash"}, json={"definition": {
        "schema_version": 1, "name": "日志流程", "product_model": "TRASH-100", "variables": {},
        "steps": [{"id": "step1", "name": "判定步骤", "protocol": "simulator", "timeout_ms": 10000, "retries": 0,
                   "on_fail": "stop", "actions": PASS}],
    }})
    operator = operator_client()
    assert operator.put("/api/settings", json={
        "station_id": "X", "operator": "OP", "sn_pattern": "x", "auto_upload": False, "max_retests": 3,
    }).status_code == 403
    run_to_completion(api, script_id, "SN-TRASH-0011")
    report = reports_of(api, "SN-TRASH-0011")[0]
    api.delete(f"/api/reports/{report['id']}")

    logs = api.get("/api/audit-logs?limit=200").json()
    items = logs["items"]
    actions = [item["action"] for item in items]
    assert actions.count("登录") >= 2  # admin + operator
    failure = next(item for item in items if item["action"] == "登录失败")
    assert failure["username"] == "nobody" and failure["success"] is False and failure["status_code"] == 401
    created = next(item for item in items if item["action"] == "新建流程")
    assert created["username"] == "admin" and created["role"] == "admin" and created["target"] == "日志流程"
    assert created["success"] is True and created["ip"]
    assert "definition" not in json.dumps(created["detail"], ensure_ascii=False)
    saved = next(item for item in items if item["action"] == "保存流程")
    assert saved["detail"]["params"] == {"script_id": str(script_id)}
    denied = next(item for item in items if item["action"] == "越权访问（已拒绝）")
    assert denied["username"] == "operator" and denied["target"] == "PUT /api/settings"
    assert denied["success"] is False and denied["status_code"] == 403
    started = next(item for item in items if item["action"] == "开始测试")
    # 响应里的运行记录是从库里读的：仿真流程跑得快，偶尔在读取前就已经结束，那时会连带报告编号
    assert "SN-TRASH-0011" in started["target"]
    deleted = next(item for item in items if item["action"] == "删除报告")
    assert deleted["target"] == f"{report['report_no']}，{report['sn']}"
    # 只读请求不记录；每台产品一次的扫码预检也不记（报告里已有记录）；整份日志里不出现密码
    assert not any(action.startswith("GET ") for action in actions)
    assert not any("test-runs/scan" in action for action in actions)
    dumped = json.dumps(logs, ensure_ascii=False)
    assert "wrong-pass-1" not in dumped and "admin123" not in dumped and "operator123" not in dumped
    # 按账号与操作名筛选；新的在前
    assert {item["action"] for item in api.get("/api/audit-logs?action=登录").json()["items"]} <= {"登录", "登录失败"}
    assert all(item["username"] == "operator" for item in api.get("/api/audit-logs?username=oper").json()["items"])
    assert [item["id"] for item in items] == sorted((item["id"] for item in items), reverse=True)
    # 操作工看不了操作日志（未命中规则 = 仅管理员）
    assert operator.get("/api/audit-logs").status_code == 403


def test_audit_log_purge_respects_retention(api: TestClient) -> None:
    create_script(api, [("判定步骤", PASS)], name="保留期流程")
    app_module.database.execute(
        "UPDATE audit_logs SET created_at = ? WHERE action = '新建流程'", (utc_time_before_days(400),)
    )
    assert app_module.audit_log.purge(365) == 1
    assert all(item["action"] != "新建流程" for item in api.get("/api/audit-logs").json()["items"])
    assert app_module.audit_log.purge(0) == 0  # 0 = 不清理


# ---------- 权限 / 输入校验 ----------


def test_operator_cannot_control_debug_session(api: TestClient) -> None:
    script_id = create_script(api, [("第一项", PASS), ("第二项", PASS)])
    run_id = start_debug_paused(api, script_id, "SN-TRASH-0012", "step2")
    try:
        operator = operator_client()
        assert operator.post(f"/api/test-runs/{run_id}/debug", json={"command": "continue"}).status_code == 403
        assert api.get(f"/api/test-runs/{run_id}").json()["debug"]["paused"] is True  # 没被放行
    finally:
        api.post(f"/api/test-runs/{run_id}/debug", json={"command": "stop"})
        wait_finished(api, run_id)


def test_sn_pattern_with_nested_variable_repeat_is_rejected(api: TestClient) -> None:
    def save(pattern: str):
        return api.put("/api/settings", json={
            "station_id": "STATION-01", "operator": "OP-001", "sn_pattern": pattern, "auto_upload": False,
            "max_retests": 3,
        })

    for pattern in (r"^(a+)+$", r"^([A-Za-z0-9]+)*$", r"^(SN-\d+)+$", r"^(ab*)+C$"):
        assert save(pattern).status_code == 422, pattern
        assert "嵌套" in save(pattern).json()["detail"]
    for pattern in (
        r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$", r"^(SN-)+\d+$", r"^(AB|CD)+$", r"^\w+$", r"^[A-Z]{2}-\d{4,10}$",
    ):
        assert save(pattern).status_code == 200, (pattern, save(pattern).text)


def test_settings_keep_unsent_keys_and_defaults(api: TestClient) -> None:
    settings = api.get("/api/settings").json()
    assert settings["auto_start"] is False
    assert settings["aging_keep_days"] == 30 and settings["auto_backup"] is True
    assert settings["backup_interval_hours"] == 24 and settings["backup_keep"] == 7
    assert settings["audit_keep_days"] == 365
    assert api.put("/api/settings", json={
        "station_id": "STATION-09", "operator": "OP-001", "sn_pattern": settings["sn_pattern"],
        "auto_upload": False, "max_retests": 2, "auto_start": True, "aging_keep_days": 7,
    }).status_code == 200
    saved = api.get("/api/settings").json()
    assert saved["station_id"] == "STATION-09" and saved["max_retests"] == 2
    assert saved["auto_start"] is True and saved["aging_keep_days"] == 7
    assert saved["backup_keep"] == 7 and saved["auto_backup"] is True and saved["backup_interval_hours"] == 24
    # 老版本前端只提交前五项：其余保持不变
    assert api.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001", "sn_pattern": settings["sn_pattern"],
        "auto_upload": False, "max_retests": 3,
    }).status_code == 200
    assert api.get("/api/settings").json()["auto_start"] is True


def test_protocol_password_is_masked_and_kept_when_unchanged(api: TestClient) -> None:
    def mqtt_config() -> dict:
        return {item["name"]: item for item in api.get("/api/protocols").json()}["mqtt"]["config"]

    def stored_password() -> str:
        return json.loads(
            app_module.database.one("SELECT config_json FROM protocol_configs WHERE name = 'mqtt'")["config_json"]
        )["password"]

    saved = api.put("/api/protocols/mqtt", json={"config": {**mqtt_config(), "password": "mqtt-secret-pass"}})
    assert saved.status_code == 200, saved.text
    assert "mqtt-secret-pass" not in saved.text  # 响应里不回显明文
    assert mqtt_config()["password"] == "••••••••"
    assert "mqtt-secret-pass" not in json.dumps(api.get("/api/protocols").text, ensure_ascii=False)
    assert "mqtt-secret-pass" not in api.get("/api/comm-items").text
    # 带着占位符再保存 = 不改密码；真正输入新值才覆盖
    assert api.put("/api/protocols/mqtt", json={"config": {**mqtt_config(), "client_id": "station-2"}}).status_code == 200
    assert stored_password() == "mqtt-secret-pass" and mqtt_config()["client_id"] == "station-2"
    assert api.put("/api/protocols/mqtt", json={"config": {**mqtt_config(), "password": "new-pass-123"}}).status_code == 200
    assert stored_password() == "new-pass-123"
    # 测试连接同样认占位符：换回库里的密码后再去连（这里没有 broker，只验证请求能走到连接这一步）
    tested = api.post("/api/protocols/mqtt/test", json={"config": {**mqtt_config(), "password": "••••••••"}})
    assert tested.status_code in {200, 422, 409}
    assert "new-pass-123" not in tested.text


# ---------- 报告筛选与导出 ----------


def test_report_filters_pagination_and_csv_export(api: TestClient) -> None:
    passing = create_script(api, [("判定步骤", PASS)])
    failing = create_script(api, [("判定步骤", FAIL)])
    for index in range(1, 6):
        run_to_completion(api, passing if index % 2 else failing, f"SN-TRASH-1{index:03d}")
    everything = api.get("/api/reports").json()
    assert everything["total"] == 5
    page = api.get("/api/reports?limit=2&offset=2").json()
    assert page["total"] == 5
    assert [item["sn"] for item in page["items"]] == [item["sn"] for item in everything["items"][2:4]]
    assert api.get("/api/reports?status=FAIL").json()["total"] == 2
    assert api.get("/api/reports?product_model=TRASH-100").json()["total"] == 5
    assert api.get("/api/reports?product_model=OTHER").json()["total"] == 0
    assert api.get("/api/reports?station=STATION-01").json()["total"] == 5
    today = datetime.now().strftime("%Y-%m-%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    assert api.get(f"/api/reports?date_from={today}").json()["total"] == 5
    assert api.get(f"/api/reports?date_to={yesterday}").json()["total"] == 0
    assert api.get("/api/reports?date_from=2026-13-99").status_code == 422

    csv_response = api.get("/api/reports/export.csv?status=FAIL")
    assert csv_response.status_code == 200
    assert csv_response.text.startswith("\ufeff报告编号,SN,产品型号")
    lines = csv_response.text.strip("\ufeff").splitlines()
    assert len(lines) == 3 and all("FAIL" in line for line in lines[1:])
    assert "attachment" in csv_response.headers["content-disposition"]
    # 导出与列表用同一套筛选：通过的报告不在里面
    assert "SN-TRASH-1001" not in csv_response.text


def test_settings_accept_partial_updates(api: TestClient) -> None:
    """系统设置可以只提交一部分：备份策略表单只传备份三项，其余保持原值；传了非法值照样 422。"""
    before = api.get("/api/settings").json()
    saved = api.put("/api/settings", json={"auto_backup": False, "backup_keep": 3})
    assert saved.status_code == 200, saved.text
    after = saved.json()
    assert after["auto_backup"] is False and after["backup_keep"] == 3
    assert {key: after[key] for key in before if key not in ("auto_backup", "backup_keep")} == {
        key: before[key] for key in before if key not in ("auto_backup", "backup_keep")
    }

    assert api.put("/api/settings", json={"max_retests": 0}).json()["max_retests"] == 0
    assert api.put("/api/settings", json={"station_id": ""}).status_code == 422
    assert api.put("/api/settings", json={"sn_pattern": "(a+)+$"}).status_code == 422
    assert api.put("/api/settings", json={"sn_pattern": "("}).status_code == 422
    assert api.get("/api/settings").json()["station_id"] == before["station_id"]
