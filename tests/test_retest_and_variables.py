from __future__ import annotations

import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "retest-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def simple_script(name: str, actions: list[dict]) -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "RETEST-100",
        "variables": {},
        "steps": [
            {
                "id": "step1",
                "name": "判定步骤",
                "protocol": "simulator",
                "timeout_ms": 10000,
                "retries": 0,
                "on_fail": "stop",
                "actions": actions,
            }
        ],
    }


def run_to_completion(client: TestClient, script_id: int, sn: str) -> dict:
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200, scan.text
    assert scan.json()["can_start"] is True
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    run = started.json()
    for _ in range(200):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    return run


def test_failed_sn_can_retest_within_limit(isolated_api: Database) -> None:
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    settings = admin.get("/api/settings").json()
    assert settings["max_retests"] == 3
    saved = admin.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001",
        "sn_pattern": settings["sn_pattern"], "auto_upload": False, "max_retests": 1,
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["max_retests"] == 1

    failing = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": simple_script("必失败流程", [
        {"type": "assert", "actual": "1", "operator": "equals", "expected": "2", "message": "故意失败"},
    ])})
    assert failing.status_code == 201, failing.text
    failing_id = failing.json()["id"]
    passing = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": simple_script("必通过流程", [
        {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
    ])})
    assert passing.status_code == 201, passing.text
    passing_id = passing.json()["id"]

    sn = "SN-RETEST-0001"
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing_id}).json()
    assert scan["can_start"] is True
    assert scan["attempt"] == 1
    assert scan["max_attempts"] == 2

    first = run_to_completion(admin, failing_id, sn)
    assert first["status"] == "FAIL"
    first_report_id = admin.get(f"/api/reports?sn={sn}").json()["items"][0]["id"]

    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing_id}).json()
    assert scan["can_start"] is True
    assert "复测" in scan["message"]
    assert scan["attempt"] == 2

    second = run_to_completion(admin, failing_id, sn)
    assert second["status"] == "FAIL"
    # 失败数据不可清除：两次失败的报告都必须保留在本地，且各自独立
    reports = admin.get(f"/api/reports?sn={sn}").json()["items"]
    assert len(reports) == 2
    assert {item["id"] for item in reports} >= {first_report_id}
    assert first_report_id in {item["id"] for item in reports}
    assert all(item["status"] == "FAIL" for item in reports)

    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing_id}).json()
    assert scan["can_start"] is False
    assert "复测次数已用完" in scan["message"]
    blocked = admin.post("/api/test-runs", json={"sn": sn, "script_id": failing_id})
    assert blocked.status_code == 409
    assert "复测次数已用完" in blocked.text

    sn_pass = "SN-RETEST-0002"
    assert run_to_completion(admin, passing_id, sn_pass)["status"] == "PASS"
    scan = admin.post("/api/test-runs/scan", json={"sn": sn_pass, "script_id": passing_id}).json()
    assert scan["can_start"] is False
    assert "已测试合格" in scan["message"]
    assert admin.post("/api/test-runs", json={"sn": sn_pass, "script_id": passing_id}).status_code == 409


def test_assert_accepts_bare_variable_names(isolated_api: Database) -> None:
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    definition = simple_script("裸变量断言", [
        {"type": "set", "variable": "voltage", "value": "12.5"},
        {"type": "set", "variable": "result", "value": "PASS"},
        {"type": "assert", "actual": "voltage", "operator": "equals", "expected": "12.5"},
        {"type": "assert", "actual": "result", "operator": "equals", "expected": "PASS"},
        {"type": "assert", "actual": "sn", "operator": "exists"},
        {"type": "assert", "actual": "不存在的变量", "operator": "equals", "expected": "不存在的变量"},
    ])
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": definition})
    assert created.status_code == 201, created.text

    run = run_to_completion(admin, created.json()["id"], "SN-BARE-0001")
    assert run["status"] == "PASS", run
    assertions = run["items"][0]["assertions"]
    assert assertions[0]["actual"] == "12.5"
    assert assertions[2]["actual"] == "SN-BARE-0001"

    nested = simple_script("裸路径嵌套断言", [
        {"type": "request", "data": "AT+VER?", "save_as": "response"},
        {"type": "assert", "actual": "response", "operator": "exists"},
    ])
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": nested})
    assert created.status_code == 201, created.text
    run = run_to_completion(admin, created.json()["id"], "SN-BARE-0002")
    assert run["status"] == "PASS", run


def failing_definition(name: str, max_retests: int | None = None) -> dict:
    """构造一个必然失败的流程定义，可选携带流程级复测次数上限。"""
    definition = simple_script(name, [
        {"type": "assert", "actual": "1", "operator": "equals", "expected": "2", "message": "故意失败"},
    ])
    if max_retests is not None:
        definition["max_retests"] = max_retests
    return definition


def _station_settings(client: TestClient, max_retests: int) -> None:
    settings = client.get("/api/settings").json()
    saved = client.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001",
        "sn_pattern": settings["sn_pattern"], "auto_upload": False, "max_retests": max_retests,
    })
    assert saved.status_code == 200, saved.text


def passing_definition(name: str) -> dict:
    """必然通过的流程定义（与 failing_definition 同一个产品型号）。"""
    return simple_script(name, [{"type": "assert", "actual": "1", "operator": "equals", "expected": "1"}])


def test_retest_limit_is_per_script(isolated_api: Database) -> None:
    """复测次数按「SN + 流程」累计：一个工站可以绑定多个流程，各流程的复测次数各算各的。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    _station_settings(admin, 1)
    script_a = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("流程A")}).json()["id"]
    script_b = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("流程B")}).json()["id"]

    sn = "SN-CROSS-0001"
    assert run_to_completion(admin, script_a, sn)["status"] == "FAIL"

    # 换另一个流程扫码：次数从第 1 次重新算，不继承流程 A 的失败次数（上限 = 1 次初测 + 1 次复测）
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_b}).json()
    assert scan["can_start"] is True
    assert (scan["attempt"], scan["max_attempts"]) == (1, 2)
    assert run_to_completion(admin, script_b, sn)["status"] == "FAIL"

    # 流程 A 只算自己的一次失败：还有一次复测机会，流程 B 的次数不计进来
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_a}).json()
    assert scan["can_start"] is True and scan["attempt"] == 2
    assert run_to_completion(admin, script_a, sn)["status"] == "FAIL"

    # 流程 A 的次数用完：A 不能再测，B 仍有自己的复测机会
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_a}).json()
    assert scan["can_start"] is False
    assert "复测次数已用完" in scan["message"]
    assert admin.post("/api/test-runs", json={"sn": sn, "script_id": script_a}).status_code == 409
    assert admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_b}).json()["can_start"] is True
    # 三份失败报告全部保留
    assert len(admin.get(f"/api/reports?sn={sn}").json()["items"]) == 3


def test_pass_is_judged_per_script(isolated_api: Database) -> None:
    """合格按「SN + 流程」判定：一个流程合格后同一台产品仍可以接着测别的流程，同一个流程不能重复测。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    functional = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": passing_definition("功能测试")}).json()["id"]
    fatigue = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("疲劳测试")}).json()["id"]

    sn = "SN-FLOW-0001"
    functional_report_id = run_to_completion(admin, functional, sn)["report_id"]
    assert admin.get(f"/api/reports/{functional_report_id}").json()["status"] == "PASS"

    # 同一个流程：已合格，禁止重复测试；“查看已有报告”指向本流程这份合格报告
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": functional}).json()
    assert scan["can_start"] is False and "已测试合格" in scan["message"]
    assert (scan["report"]["id"], scan["report"]["status"]) == (functional_report_id, "PASS")
    assert admin.post("/api/test-runs", json={"sn": sn, "script_id": functional}).status_code == 409

    # 另一个流程：不受功能测试合格的影响，扫码与开始测试都放行，次数也是从第 1 次算；
    # “查看已有报告”同样只看本流程：功能测试的报告不会挂到疲劳测试的扫码结果上
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": fatigue}).json()
    assert scan["can_start"] is True and scan["attempt"] == 1 and scan["report"] is None
    fatigue_run = run_to_completion(admin, fatigue, sn)
    assert fatigue_run["status"] == "FAIL"
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": fatigue}).json()
    assert scan["can_start"] is True and scan["report"]["id"] == fatigue_run["report_id"]
    # 报告按流程 ID 归属：合格 / 复测判定靠它区分“同一台产品的不同流程”
    rows = isolated_api.all("SELECT script_id, status FROM reports WHERE sn = ? ORDER BY finished_at", (sn,))
    assert [(row["script_id"], row["status"]) for row in rows] == [(functional, "PASS"), (fatigue, "FAIL")]


def test_repeat_test_guard_can_be_disabled(isolated_api: Database) -> None:
    """MES 配置里的合格 / 复测限制开关关闭后：任何 SN 都可以用任意流程反复测试，不管之前 PASS 还是 FAIL。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    _station_settings(admin, 0)
    passing = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": passing_definition("通过的流程")}).json()["id"]
    failing = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("失败的流程")}).json()["id"]

    sn = "SN-GUARD-0001"
    assert run_to_completion(admin, failing, sn)["status"] == "FAIL"
    # 开关缺省开启：工位策略 max_retests = 0，失败一次即用完
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is False and "复测次数已用完" in scan["message"]

    config = admin.get("/api/mes/config").json()
    assert config.get("repeat_test_guard", {}).get("enabled", True) is True
    config["repeat_test_guard"] = {"enabled": False}
    assert admin.put("/api/mes/config", json={"config": config}).status_code == 200

    # 关闭后：失败过也能再测；上限不再生效（max_attempts = 0，执行台不显示“第 x/y 次”）
    scan = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": failing}).json()
    assert scan["can_start"] is True and scan["max_attempts"] == 0 and scan["attempt"] == 2
    assert run_to_completion(admin, failing, sn)["status"] == "FAIL"
    # 合格过也能再测
    passed_sn = "SN-GUARD-0002"
    assert run_to_completion(admin, passing, passed_sn)["status"] == "PASS"
    scan = admin.post("/api/test-runs/scan", json={"sn": passed_sn, "script_id": passing}).json()
    assert scan["can_start"] is True and "限制已关闭" in scan["message"]
    assert run_to_completion(admin, passing, passed_sn)["status"] == "PASS"

    # 重新打开：规则立即恢复，此前的合格 / 失败报告照常计入
    config["repeat_test_guard"] = {"enabled": True}
    assert admin.put("/api/mes/config", json={"config": config}).status_code == 200
    scan = admin.post("/api/test-runs/scan", json={"sn": passed_sn, "script_id": passing}).json()
    assert scan["can_start"] is False and "已测试合格" in scan["message"]
    assert admin.post("/api/test-runs", json={"sn": sn, "script_id": failing}).status_code == 409

    # 开关格式校验：enabled 必须是布尔值
    config["repeat_test_guard"] = {"enabled": "yes"}
    assert admin.put("/api/mes/config", json={"config": config}).status_code == 422


def test_script_level_max_retests_overrides_station_setting(isolated_api: Database) -> None:
    """流程定义的 max_retests 优先于工位策略；未配置时跟随工位策略。"""
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    settings = admin.get("/api/settings").json()
    admin.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001",
        "sn_pattern": settings["sn_pattern"], "auto_upload": False, "max_retests": 3,
    })
    strict_id = admin.post(
        "/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("禁止复测流程", max_retests=0)}
    ).json()["id"]
    follow_id = admin.post(
        "/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("跟随工位流程")}
    ).json()["id"]

    # 流程级 max_retests=0：失败一次即禁止复测（即使工位策略允许 3 次）
    sn_strict = "SN-STRICT-0001"
    scan = admin.post("/api/test-runs/scan", json={"sn": sn_strict, "script_id": strict_id}).json()
    assert scan["max_attempts"] == 1
    assert run_to_completion(admin, strict_id, sn_strict)["status"] == "FAIL"
    scan = admin.post("/api/test-runs/scan", json={"sn": sn_strict, "script_id": strict_id}).json()
    assert scan["can_start"] is False
    assert "复测次数已用完" in scan["message"]
    assert admin.post("/api/test-runs", json={"sn": sn_strict, "script_id": strict_id}).status_code == 409

    # 未配置 max_retests 的流程：跟随工位策略 1 + 3
    scan = admin.post("/api/test-runs/scan", json={"sn": "SN-FOLLOW-0001", "script_id": follow_id}).json()
    assert scan["max_attempts"] == 4

    # 非法 max_retests 在编译校验阶段被拒绝
    bad = failing_definition("非法复测次数", max_retests=99)
    assert admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": bad}).status_code == 422


def test_failure_reports_kept_and_uploaded_to_mes(isolated_api: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """开启自动上传后：失败报告与通过报告都先保存本地，再各自上传 MES，失败数据不清除。"""
    from testsystem.mes import MESUploader

    sent: list[dict] = []

    def fake_send(self, payload, report, config):  # noqa: ANN001, ANN202
        sent.append({"report_no": report["report_no"], "status": report["status"]})
        return "OK"

    monkeypatch.setattr(MESUploader, "_send", fake_send)

    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    settings = admin.get("/api/settings").json()
    admin.put("/api/settings", json={
        "station_id": "STATION-01", "operator": "OP-001",
        "sn_pattern": settings["sn_pattern"], "auto_upload": True, "max_retests": 3,
    })
    failing_id = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": failing_definition("失败流程")}).json()["id"]
    passing = simple_script("通过流程", [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}])
    passing_id = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_retest_and_variables"}, json={"definition": passing}).json()["id"]

    sn = "SN-KEEP-0001"
    assert run_to_completion(admin, failing_id, sn)["status"] == "FAIL"
    assert run_to_completion(admin, passing_id, sn)["status"] == "PASS"

    # 失败报告在复测通过后仍保留：共 2 份（1 FAIL + 1 PASS），且都已自动上传 MES；
    # 自动上传在运行收尾后异步执行，轮询等待两份报告均上传完成再断言
    deadline = time.monotonic() + 5
    reports = []
    while time.monotonic() < deadline:
        reports = admin.get(f"/api/reports?sn={sn}").json()["items"]
        if len(reports) == 2 and all(item["mes_status"] == "SUCCESS" for item in reports):
            break
        time.sleep(0.05)
    assert len(reports) == 2
    by_status = {item["status"]: item for item in reports}
    assert set(by_status) == {"FAIL", "PASS"}
    assert all(item["mes_status"] == "SUCCESS" for item in reports)
    assert {entry["status"] for entry in sent} == {"FAIL", "PASS"}
    # 上传日志也随报告留档
    logs = admin.get(f"/api/reports/{by_status['FAIL']['id']}/upload-logs").json()
    assert len(logs) == 1 and logs[0]["success"] is True


def test_reports_table_migration_keeps_history(tmp_path) -> None:
    """旧库（reports.sn 带 UNIQUE）升级后：唯一约束移除、历史报告与上传日志完整保留。"""
    db_path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(db_path)
    legacy.executescript(
        """
        CREATE TABLE reports (
            id TEXT PRIMARY KEY,
            report_no TEXT NOT NULL UNIQUE,
            sn TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL UNIQUE,
            product_model TEXT NOT NULL,
            station TEXT NOT NULL,
            operator TEXT NOT NULL,
            script_name TEXT NOT NULL,
            script_version INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('PASS', 'FAIL')),
            summary_json TEXT NOT NULL,
            report_json TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            duration_ms INTEGER NOT NULL,
            mes_status TEXT NOT NULL DEFAULT 'PENDING' CHECK(mes_status IN ('PENDING', 'UPLOADING', 'SUCCESS', 'FAILED')),
            mes_attempts INTEGER NOT NULL DEFAULT 0,
            mes_response TEXT,
            uploaded_at TEXT
        );
        CREATE TABLE mes_upload_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            request_json TEXT NOT NULL,
            success INTEGER NOT NULL,
            response TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(report_id) REFERENCES reports(id) ON DELETE CASCADE
        );
        INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name,
                            script_version, status, summary_json, report_json, started_at, finished_at, duration_ms)
        VALUES ('report_old', 'RPT-OLD-1', 'SN-OLD-1', 'run_old', 'M-1', 'STATION-01', 'op', '旧流程',
                1, 'FAIL', '{}', '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 60000);
        INSERT INTO mes_upload_logs(report_id, attempt, request_json, success, response, created_at)
        VALUES ('report_old', 1, '{}', 1, 'OK', '2026-01-01T00:02:00Z');
        """
    )
    legacy.commit()
    legacy.close()

    database = Database(db_path)
    database.initialize()

    # 历史失败报告与上传日志在迁移后完好保留
    assert database.one("SELECT status FROM reports WHERE id = 'report_old'")["status"] == "FAIL"
    assert database.one("SELECT COUNT(*) AS c FROM mes_upload_logs")["c"] == 1
    # 同一 SN 现在允许保存多份报告（先补齐外键引用的产品与新运行记录）
    database.execute(
        "INSERT INTO products(sn, product_model, first_seen_at) VALUES ('SN-OLD-1', 'M-1', '2026-01-02T00:00:00Z')"
    )
    database.execute(
        "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
        "station, operator, status, started_at, finished_at) VALUES "
        "('run_new', 'SN-OLD-1', 'M-1', 1, 2, '{}', 'STATION-01', 'op', 'PASS', "
        "'2026-01-02T00:00:00Z', '2026-01-02T00:01:00Z')"
    )
    database.execute(
        "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
        "script_version, status, summary_json, report_json, started_at, finished_at, duration_ms) "
        "VALUES ('report_new', 'RPT-NEW-1', 'SN-OLD-1', 'run_new', 'M-1', 'STATION-01', 'op', '新流程', "
        "2, 'PASS', '{}', '{}', '2026-01-02T00:00:00Z', '2026-01-02T00:01:00Z', 60000)"
    )
    assert database.one("SELECT COUNT(*) AS c FROM reports WHERE sn = 'SN-OLD-1'")["c"] == 2


def test_reports_script_id_backfilled_for_old_database(tmp_path) -> None:
    """老库的 reports 没有 script_id 列：启动时补列，并从 test_runs.script_id 回填。

    合格 / 复测按「SN + 流程」判定靠这一列区分同一台产品的不同流程；
    运行记录上有流程 ID 时一定回填（不依赖报告快照里有没有 script.id），两者都没有才留空。
    """
    database = Database(tmp_path / "old-script-id.db")
    database.initialize()
    with database.session() as connection:
        connection.execute("DROP INDEX idx_reports_sn_script")
        connection.execute("ALTER TABLE reports DROP COLUMN script_id")
        legacy_script_id = connection.execute(
            "INSERT INTO scripts(name, product_model, station_code, definition_json, created_at, updated_at) "
            "VALUES ('旧流程', 'M-1', '', '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        ).lastrowid
        connection.execute(
            "INSERT INTO products(sn, product_model, first_seen_at) VALUES ('SN-OLD-FLOW', 'M-1', '2026-01-01T00:00:00Z')"
        )
        for suffix, snapshot in (
            ("with", {"script": {"id": legacy_script_id, "name": "旧流程", "version": 3}}),
            ("without", {"script": {"name": "没有流程 ID 的快照"}}),
        ):
            connection.execute(
                "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
                "station, operator, status, started_at, finished_at) VALUES "
                f"('run_old_{suffix}', 'SN-OLD-FLOW', 'M-1', {legacy_script_id}, 3, '{{}}', 'STATION-01', 'op', 'PASS', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z')"
            )
            connection.execute(
                "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
                "script_version, status, summary_json, report_json, started_at, finished_at, duration_ms) "
                f"VALUES ('report_{suffix}', 'RPT-OLD-{suffix}', 'SN-OLD-FLOW', 'run_old_{suffix}', 'M-1', "
                f"'STATION-01', 'op', '旧流程', 3, 'PASS', '{{}}', ?, '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:01:00Z', 60000)",
                (json.dumps(snapshot),),
            )
    assert "script_id" not in {
        row["name"] for row in database.all("PRAGMA table_info(reports)")
    }

    database.initialize()

    columns = {row["name"] for row in database.all("PRAGMA table_info(reports)")}
    assert "script_id" in columns
    assert database.one("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_reports_sn_script'")
    rows = {row["id"]: row["script_id"] for row in database.all("SELECT id, script_id FROM reports")}
    # 两份报告所属的运行都记着流程 ID：即使快照里没有 script.id 也能从运行回填
    assert rows == {"report_with": legacy_script_id, "report_without": legacy_script_id}
    # 再跑一次 initialize：已经回填的不动、不报错（幂等）
    database.initialize()
    assert database.one("SELECT script_id FROM reports WHERE id = 'report_without'")["script_id"] == legacy_script_id
