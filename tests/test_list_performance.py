"""列表性能修复的行为守护：流程列表摘要化、失败项排行的小字段、看板覆盖索引。

对应这轮容量评估发现并修复的瓶颈：
- `/api/scripts` 一次返回全部流程的完整定义（几百个流程就是几十 MB），改为默认摘要 + 按 id 取详情；
- 看板失败项排行逐份解析十几 KB 的 report_json，改为读落库时写好的 fail_names_json（老报告按需回填）；
- reports(deleted_at, finished_at, status) 覆盖索引让看板累计/今日统计与报告计数不再全表扫描。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.utils import utc_time_before_days


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "perf-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.auth_service._login_hints = None
    return database


def login(client: TestClient, username: str = "admin", password: str = "admin123") -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def make_flow(client: TestClient, name: str) -> dict:
    """建一个 3 项的演示流程，返回保存响应。"""
    definition = {
        "schema_version": 1,
        "name": name,
        "product_model": "DEMO-100",
        "variables": {},
        "steps": [
            {
                "id": f"s{index}", "name": f"示例项 {index}", "protocol": "simulator", "timeout_ms": 30000,
                "retries": 0, "on_fail": "stop", "actions": [{"type": "set", "variable": "v", "value": str(index)}],
            }
            for index in range(1, 4)
        ],
    }
    saved = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_list_performance"}, json={"definition": definition})
    assert saved.status_code == 201, saved.text
    return saved.json()


def test_script_list_returns_summary_with_step_count(isolated_api: Database) -> None:
    """列表默认只发摘要（不带 definition，带 step_count）；详情和 include=definition 才有完整定义。"""
    client = TestClient(app_module.app)
    login(client)
    saved = make_flow(client, "摘要流程")
    assert saved["definition"]["steps"]  # 新建/更新响应带完整定义

    summary = next(item for item in client.get("/api/scripts").json() if item["id"] == saved["id"])
    assert "definition" not in summary
    assert summary["step_count"] == 3
    assert summary["name"] == "摘要流程" and summary["enabled"] is True

    detail = client.get(f"/api/scripts/{saved['id']}").json()
    assert len(detail["definition"]["steps"]) == 3
    assert detail["step_count"] == 3

    with_definition = next(
        item for item in client.get("/api/scripts?include=definition").json() if item["id"] == saved["id"]
    )
    assert len(with_definition["definition"]["steps"]) == 3
    assert client.get("/api/scripts?include=nonsense").status_code == 422

    # 保存新版本后 step_count 跟着更新（3 项 → 2 项）
    updated = dict(detail["definition"], steps=detail["definition"]["steps"][:2])
    assert client.put(f"/api/scripts/{saved['id']}", headers={"X-Change-Note": "Regression: test_list_performance"}, json={"definition": updated}).json()["step_count"] == 2


def test_step_count_backfilled_for_legacy_rows(isolated_api: Database) -> None:
    """老库/直接写库的流程（step_count = 0）在启动迁移时回填。"""
    now = "2026-12-12T00:00:00.000Z"
    isolated_api.execute(
        "INSERT INTO scripts(uid, name, product_model, definition_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            "flow_legacy1", "直插流程", "DEMO-100",
            json.dumps({"schema_version": 1, "name": "直插流程", "product_model": "DEMO-100", "steps": [
                {"id": "a", "name": "甲", "protocol": "simulator", "actions": [{"type": "set", "variable": "v", "value": "1"}]},
                {"id": "b", "name": "乙", "protocol": "simulator", "actions": [{"type": "set", "variable": "v", "value": "2"}]},
            ]}),
            now, now,
        ),
    )
    assert isolated_api.one("SELECT step_count FROM scripts WHERE uid = 'flow_legacy1'")["step_count"] == 0
    isolated_api.initialize()  # 再跑一次启动迁移
    assert isolated_api.one("SELECT step_count FROM scripts WHERE uid = 'flow_legacy1'")["step_count"] == 2


def _insert_legacy_report(database: Database, *, report_id: str, run_id: str, sn: str, finished_at: str) -> None:
    """直接插一条老格式的失败报告（fail_names_json 为空、report_json 里带失败项）。"""
    database.execute("INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, 'DEMO-100', ?)", (sn, finished_at))
    database.execute(
        "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
        "operator, status, started_at, finished_at) VALUES (?, ?, 'DEMO-100', 1, 1, '{}', 'STATION-01', 'bench', 'FAIL', ?, ?)",
        (run_id, sn, finished_at, finished_at),
    )
    database.execute(
        "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, script_version, "
        "script_id, status, summary_json, report_json, started_at, finished_at, duration_ms) "
        "VALUES (?, ?, ?, ?, 'DEMO-100', 'STATION-01', 'bench', '老流程', 1, 1, 'FAIL', '{}', ?, ?, ?, 1000)",
        (
            report_id, f"RPT-{report_id}", sn, run_id,
            json.dumps({"items": [
                {"name": "电压检查", "status": "FAIL", "message": "实测 9.9V"},
                {"name": "前序项", "status": "FAIL", "message": "前序测试失败，本项未执行"},
                {"name": "电压检查", "status": "PASS", "message": ""},
            ]}),
            finished_at, finished_at,
        ),
    )


def test_fail_ranking_reads_small_field_and_backfills_legacy(isolated_api: Database) -> None:
    """失败项排行读 fail_names_json；老报告没有该字段时按 report_json 回填，同名/未执行过滤与旧逻辑一致。"""
    client = TestClient(app_module.app)
    login(client)
    # 看板只统计最近 FAIL_RANKING_DAYS（7）天的报告：时间戳要跟着当前日期走，写死日期过了窗口排行就是空的
    finished_at = utc_time_before_days(1)
    _insert_legacy_report(
        isolated_api, report_id="rpt_legacy_a", run_id="run_legacy_a", sn="SN-RANK-1",
        finished_at=finished_at,
    )
    # 新格式：fail_names_json 已写好，report_json 是空对象——排行若去解析它就拿不到名字
    isolated_api.execute(
        "INSERT INTO products(sn, product_model, first_seen_at) VALUES ('SN-RANK-2', 'DEMO-100', ?)",
        (finished_at,),
    )
    isolated_api.execute(
        "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
        "operator, status, started_at, finished_at) VALUES ('run_legacy_b', 'SN-RANK-2', 'DEMO-100', 1, 1, '{}', "
        "'STATION-01', 'bench', 'FAIL', ?, ?)",
        (finished_at, finished_at),
    )
    isolated_api.execute(
        "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, script_version, "
        "script_id, status, summary_json, fail_names_json, report_json, started_at, finished_at, duration_ms) "
        "VALUES ('rpt_legacy_b', 'RPT-b', 'SN-RANK-2', 'run_legacy_b', 'DEMO-100', 'STATION-01', 'bench', '新流程', 1, 1, "
        "'FAIL', '{}', '[\"电压检查\", \"电压检查\"]', '{}', ?, ?, 1000)",
        (finished_at, finished_at),
    )

    ranking = client.get("/api/dashboard").json()["fail_ranking"]
    assert ranking, "失败项排行不应为空"
    top = ranking[0]
    assert top["name"] == "电压检查"
    assert top["count"] == 3  # 老报告 1 次（“未执行”的与 PASS 的不算）+ 新报告 2 次
    assert set(top["products"]) == {"DEMO-100"}
    # 老报告看完板后已回填小字段，report_json 不再被解析
    assert isolated_api.one("SELECT fail_names_json FROM reports WHERE id = 'rpt_legacy_a'")["fail_names_json"] != ""


def test_new_report_writes_fail_names(isolated_api: Database) -> None:
    """正式运行落库时 fail_names_json 与 report_json 的失败项一致（失败为空数组、失败带名字）。"""
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    scripts = client.get("/api/scripts").json()
    script_id = scripts[0]["id"]
    sn = "SN-FAILNAMES-1"
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200, scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id, "operator": "operator"})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    for _ in range(200):
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
    assert run["status"] == "PASS"
    row = isolated_api.one("SELECT fail_names_json, status FROM reports WHERE run_id = ?", (run_id,))
    assert row["status"] == "PASS"
    assert json.loads(row["fail_names_json"]) == []
    # 运行详情不含脚本快照（轮询接口不拖大字段）
    assert "script_snapshot" not in run
