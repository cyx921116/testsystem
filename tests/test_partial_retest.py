from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    database = Database(tmp_path / "partial-retest.db")
    database.initialize()
    database.save_setting("report_save_dir", "")
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.auth_service.create_user(
        "scripts_only", "仅编排", "engineer", "engineer123", ["scripts"],
    )
    clients = [TestClient(app_module.app) for _ in range(3)]
    login(clients[0], "admin", "admin123")
    login(clients[1], "operator", "operator123")
    login(clients[2], "scripts_only", "engineer123")
    yield database, clients
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while (executor.interactions or executor._run_threads) and time.monotonic() < deadline:
        time.sleep(0.05)


def v1_step(step_id: str, name: str, actions: list[dict[str, Any]], on_fail: str = "stop") -> dict[str, Any]:
    return {
        "id": step_id,
        "name": name,
        "protocol": "simulator",
        "timeout_ms": 10000,
        "retries": 0,
        "on_fail": on_fail,
        "actions": actions,
    }


def pass_step(step_id: str, name: str | None = None) -> dict[str, Any]:
    return v1_step(step_id, name or step_id, [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}])


def cmd_step(step_id: str, command: str, expected: str = "PASS") -> dict[str, Any]:
    return v1_step(step_id, f"指令 {step_id}", [
        {"type": "request", "data": command, "encoding": "text", "save_as": f"resp_{step_id}"},
        {"type": "assert", "actual": f"${{resp_{step_id}}}", "operator": "equals", "expected": expected},
    ])


def create_script(client: TestClient, definition: dict[str, Any]) -> int:
    response = client.post(
        "/api/scripts", headers={"X-Change-Note": "Regression: test_partial_retest"}, json={"definition": definition},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def start_full(client: TestClient, script_id: int, sn: str) -> dict[str, Any]:
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200 and scan.json()["can_start"] is True, scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return wait_finished(client, started.json()["id"])


def wait_finished(client: TestClient, run_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    run = client.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline and run["status"] == "RUNNING":
        time.sleep(0.05)
        run = client.get(f"/api/test-runs/{run_id}").json()
    assert run["status"] != "RUNNING", f"运行未结束：{run}"
    return run


def set_simulator_responses(database: Database, responses: dict[str, str]) -> None:
    row = database.one("SELECT config_json FROM protocol_configs WHERE name = 'simulator'")
    config = json.loads(row["config_json"])
    config["latency_ms"] = 0
    config.setdefault("responses", {}).update(responses)
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'simulator'", (json.dumps(config),),
    )


def partial_start(
    client: TestClient, run_id: str, payload: dict[str, Any], expected_status: int = 201,
) -> dict[str, Any]:
    body = {"confirm_hardware": True, "reason": "回归补测", **payload}
    response = client.post(f"/api/test-runs/{run_id}/partial", json=body)
    assert response.status_code == expected_status, response.text
    return response.json()


def test_from_closes_chain_preserves_root_and_stats(isolated) -> None:
    database, (admin, operator, _) = isolated
    steps = [
        v1_step("s1", "首项", [{"type": "set", "variable": "first_v", "value": 11}]),
        cmd_step("s2", "CMD2"),
        pass_step("s3", "第三项"),
        pass_step("s4", "第四项"),
    ]
    set_simulator_responses(database, {"CMD2": "FAIL"})
    script_id = create_script(admin, {
        "schema_version": 1, "name": "from 补测流程", "product_model": "PARTIAL-100", "variables": {}, "steps": steps,
    })
    sn = "SN-PARTIAL-FROM01"
    root_run = start_full(operator, script_id, sn)
    assert root_run["status"] == "FAIL" and root_run["run_kind"] == "FULL"
    assert root_run["chain_root_run_id"] == root_run["id"]
    root_report_before = admin.get(f"/api/reports/{root_run['report_id']}").json()

    scan = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    assert scan["passed"] == 1 and scan["failed"] == 1 and scan["untested"] == 2
    assert scan["untested"] == sum(
        1 for item in scan["items"] if item["untested"] and item["item_id"] != "s2"
    )
    plan_resp = operator.post(f"/api/test-runs/{root_run['id']}/partial-plan", json={
        "mode": "from", "target_item_id": "s2",
    })
    assert plan_resp.status_code == 200, plan_resp.text
    plan = plan_resp.json()
    assert plan["chain_root_run_id"] == root_run["id"]
    assert plan["resolved_item_ids"] == ["s2", "s3", "s4"]
    assert plan["items"][0]["origin"] == "target"
    assert plan["items"][1]["origin"] == "range"
    assert plan["closing_item_missing"] is False and plan["can_start"] is True
    assert any(c["code"] == "SIMULATOR" and c["ok"] for c in plan["hardware_checks"])

    set_simulator_responses(database, {"CMD2": "PASS"})
    started = partial_start(operator, root_run["id"], {"mode": "from", "target_item_id": "s2"})
    assert started["run_kind"] == "PARTIAL" and started["debug_run"] is False
    assert started["operator"] == "operator"
    assert started["chain_root_run_id"] == root_run["id"] and started["chain_seq"] == 2
    assert started["scope"]["resolved_item_ids"] == ["s2", "s3", "s4"]
    assert "inherited_context" not in started["scope"]
    assert isinstance(started["chain"], dict) and started["chain"]["effective_status"] == "RUNNING"
    assert [item["item_id"] for item in started["items"]] == ["s2", "s3", "s4"]

    finished = wait_finished(operator, started["id"])
    assert finished["status"] == "PASS"
    chain = operator.get(f"/api/test-runs/{started['id']}/chain").json()
    assert chain["effective_status"] == "PASS" and chain["closed_at"]
    assert chain["passed"] == 4 and chain["untested"] == 0 and chain["partial_count"] == 1
    assert len(chain["items"]) == 4
    assert all(item["status"] == "PASS" and not item["untested"] for item in chain["items"])
    assert chain["runs"][0]["report_no"] == root_run["report_no"]

    root_report_after = admin.get(f"/api/reports/{root_run['report_id']}").json()
    assert root_report_after["status"] == "FAIL"
    assert root_report_after["summary"] == root_report_before["summary"]
    assert root_report_after["items"] == root_report_before["items"]
    reports = admin.get(f"/api/reports?sn={sn}").json()
    assert reports["total"] == 2
    assert {item["report_kind"] for item in reports["items"]} == {"FULL", "CHAIN"}
    all_reports = admin.get(f"/api/reports?sn={sn}&include_partial=true").json()
    assert all_reports["total"] == 2
    csv_text = admin.get(f"/api/reports/export.csv?sn={sn}").text
    assert root_run["report_no"] in csv_text and chain["runs"][-1]["report_no"] in csv_text
    scan_after_close = operator.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id}).json()
    assert scan_after_close["can_start"] is False and scan_after_close["report"]["status"] == "PASS"
    assert operator.get(f"/api/reports/{chain['runs'][-1]['report_id']}/upload").status_code == 405
    attempts = database.one(app_module._ATTEMPTS_SQL, (sn, script_id))["count"]
    assert attempts == 1
    # 已闭环后再补测：409
    partial_start(operator, root_run["id"], {"mode": "from", "target_item_id": "s2"}, expected_status=409)


def test_only_partial_incomplete_no_mes_then_chain_close(isolated, monkeypatch) -> None:
    database, (admin, operator, _) = isolated
    uploads: list[str] = []
    monkeypatch.setattr(app_module.executor, "_upload_report", lambda report_id: uploads.append(report_id))
    steps = [pass_step("s1"), cmd_step("s2", "ONLY2"), pass_step("s3"), pass_step("s4")]
    set_simulator_responses(database, {"ONLY2": "FAIL"})
    script_id = create_script(admin, {
        "schema_version": 1, "name": "only 补测流程", "product_model": "PARTIAL-100", "variables": {}, "steps": steps,
    })
    sn = "SN-PARTIAL-ONLY01"
    root_run = start_full(operator, script_id, sn)
    database.save_setting("auto_upload", True)
    set_simulator_responses(database, {"ONLY2": "PASS"})

    only_run = partial_start(operator, root_run["id"], {"mode": "only", "target_item_id": "s2"})
    finished = wait_finished(operator, only_run["id"])
    time.sleep(0.2)
    assert uploads == [], [(rid, database.one("SELECT report_kind FROM reports WHERE id = ?", (rid,))) for rid in uploads]
    assert finished["status"] == "PASS"
    assert finished["chain"]["effective_status"] == "INCOMPLETE"
    assert finished["chain"]["untested"] == 2
    assert finished["chain"]["passed"] == 2
    partial_report_id = finished["report_id"]
    partial_report = operator.get(f"/api/reports/{partial_report_id}").json()
    assert partial_report["report_kind"] == "PARTIAL" and partial_report["status"] == "PASS"
    default_list = operator.get(f"/api/reports?sn={sn}").json()
    assert partial_report_id not in {item["id"] for item in default_list["items"]}
    assert root_run["report_id"] in {item["id"] for item in default_list["items"]}
    assert partial_report_id in {
        item["id"] for item in operator.get(f"/api/reports?sn={sn}&report_kind=PARTIAL").json()["items"]
    }
    assert operator.post(f"/api/reports/{partial_report_id}/upload").status_code == 403
    assert admin.post(f"/api/reports/{partial_report_id}/upload").status_code == 422
    chain_runs = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()["runs"]
    assert len(chain_runs) == 2
    assert not any(r["report_kind"] == "CHAIN" for r in chain_runs)

    chain_after_only = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    first_untested = next(
        item["item_id"] for item in chain_after_only["items"] if item["untested"] and item["status"] == "PENDING"
    )
    assert first_untested == "s3"
    closing = partial_start(operator, only_run["id"], {"mode": "from", "target_item_id": first_untested})
    closed_run = wait_finished(operator, closing["id"])
    assert closed_run["status"] == "PASS"
    assert closed_run["chain"]["effective_status"] == "PASS"
    assert closed_run["chain"]["passed"] == 4 and closed_run["chain"]["untested"] == 0
    chain_report = operator.get(f"/api/reports/{closed_run['report_id']}").json()
    assert chain_report["report_kind"] == "CHAIN" and len(chain_report["items"]) == 4
    assert chain_report["partial_scope_items"]
    assert database.one("SELECT report_kind FROM reports WHERE id = ?", (closed_run["report_id"],))["report_kind"] == "CHAIN"


def test_failed_only_partial_keeps_old_pass_and_ignores_placeholders(isolated) -> None:
    database, (admin, operator, _) = isolated
    steps = [pass_step("s1"), cmd_step("s2", "CMD_S2"), cmd_step("s3", "CMD_S3"), cmd_step("s4", "CMD_S4")]
    set_simulator_responses(database, {"CMD_S2": "PASS", "CMD_S3": "PASS", "CMD_S4": "FAIL"})
    script_id = create_script(admin, {
        "schema_version": 1, "name": "占位不覆盖旧PASS", "product_model": "PARTIAL-100", "variables": {}, "steps": steps,
    })
    root_run = start_full(operator, script_id, "SN-PARTIAL-KEEP01")
    assert root_run["status"] == "FAIL"

    set_simulator_responses(database, {"CMD_S2": "FAIL"})
    failed_partial = partial_start(operator, root_run["id"], {"mode": "from", "target_item_id": "s2"})
    finished = wait_finished(operator, failed_partial["id"])
    assert finished["status"] == "FAIL"
    chain = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    assert chain["effective_status"] == "FAIL" and chain["closed_at"] is None
    by_id = {item["item_id"]: item for item in chain["items"]}
    assert by_id["s1"]["status"] == "PASS"
    assert by_id["s2"]["status"] == "FAIL"
    assert by_id["s3"]["status"] == "PASS" and by_id["s3"]["source_run_id"] == root_run["id"]
    assert by_id["s4"]["status"] == "FAIL"
    assert finished["chain"]["passed"] == 2 and finished["chain"]["failed"] == 2

    set_simulator_responses(database, {"CMD_S3": "FAIL"})
    only_failed = partial_start(operator, root_run["id"], {"mode": "only", "target_item_id": "s3"})
    only_done = wait_finished(operator, only_failed["id"])
    assert only_done["status"] == "FAIL"
    only_chain = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    only_map = {item["item_id"]: item for item in only_chain["items"]}
    assert only_chain["effective_status"] == "FAIL"
    assert only_map["s1"]["status"] == "PASS" and only_map["s2"]["status"] == "FAIL"
    assert only_map["s3"]["status"] == "FAIL"

    database.save_setting("partial_retest_limit", 2)
    partial_start(operator, root_run["id"], {"mode": "only", "target_item_id": "s2"}, expected_status=409)


def test_variable_dependencies_prerequisites_and_server_side_inherit(isolated) -> None:
    database, (admin, operator, _) = isolated
    s1 = v1_step("producer", "生产变量", [{"type": "set", "variable": "base_x", "value": 7}])
    s2 = v1_step("consumer", "消费变量", [
        {"type": "calc", "variable": "doubled", "expression": "${base_x} * 2"},
        {"type": "assert", "actual": "${doubled}", "operator": "equals", "expected": 14},
    ])
    steps = [s1, s2, cmd_step("tail_cmd", "TAIL_VAR")]
    set_simulator_responses(database, {"TAIL_VAR": "FAIL"})
    script_id = create_script(admin, {
        "schema_version": 1, "name": "变量依赖流程", "product_model": "PARTIAL-100", "variables": {}, "steps": steps,
    })

    root1 = start_full(operator, script_id, "SN-PARTIAL-VAR0001")
    assert root1["status"] == "FAIL"
    plan_resp = operator.post(f"/api/test-runs/{root1['id']}/partial-plan", json={
        "mode": "only", "target_item_id": "consumer",
    })
    assert plan_resp.status_code == 200
    plan = plan_resp.json()
    assert [m["variable"] for m in plan["missing_variables"]] == ["base_x"]
    assert plan["missing_variables"][0]["producer_item_id"] == "producer"
    partial_start(operator, root1["id"], {"mode": "only", "target_item_id": "consumer"}, expected_status=422)

    pre_plan = operator.post(f"/api/test-runs/{root1['id']}/partial-plan", json={
        "mode": "only", "target_item_id": "consumer", "include_prerequisites": True,
    }).json()
    assert pre_plan["missing_variables"] == []
    assert pre_plan["prerequisite_item_ids"] == ["producer"]
    assert pre_plan["resolved_item_ids"] == ["producer", "consumer"]
    pre_run = partial_start(operator, root1["id"], {
        "mode": "only", "target_item_id": "consumer", "include_prerequisites": True,
    })
    assert wait_finished(operator, pre_run["id"])["status"] == "PASS"

    # 未闭环，可再用历史 context_json 中的 base_x 继承；客户端伪造的 inherited_context 被忽略
    forged = partial_start(operator, root1["id"], {
        "mode": "only", "target_item_id": "consumer",
        "inherit_variables": ["base_x", "not_a_context_var"],
        "inherited_context": {"base_x": 999},
    })
    forged_done = wait_finished(operator, forged["id"])
    assert forged_done["status"] == "PASS"
    assert forged_done["scope"]["inherited_variables"] == ["base_x"]
    assert "not_a_context_var" not in forged_done["scope"].get("inherit_sources", {})
    row = database.one("SELECT context_json FROM test_items WHERE run_id = ? AND item_id = 'consumer'", (forged["id"],))
    assert json.loads(row["context_json"])["doubled"] == 14

    # 无历史值但客户端传 inherit_variables 仍不能消除 missing_variables
    plan_missing = operator.post(f"/api/test-runs/{root1['id']}/partial-plan", json={
        "mode": "only", "target_item_id": "consumer", "inherit_variables": ["nonexistent_var"],
    }).json()
    assert [m["variable"] for m in plan_missing["missing_variables"]] == ["base_x"]

    # 生产者在根运行里根本没跑到（无 context_json 值）：只传 inherit_variables 仍不能解决缺失变量
    steps_unrun = [cmd_step("first_fail", "FIRST_FAIL2"), s1, s2]
    set_simulator_responses(database, {"FIRST_FAIL2": "FAIL"})
    script_unrun = create_script(admin, {
        "schema_version": 1, "name": "生产者未执行流程", "product_model": "PARTIAL-100", "variables": {}, "steps": steps_unrun,
    })
    root_no_history = start_full(operator, script_unrun, "SN-PARTIAL-VAR0002")
    root_unrun = root_no_history
    assert root_unrun["status"] == "FAIL"
    plan_unrun = operator.post(f"/api/test-runs/{root_unrun['id']}/partial-plan", json={
        "mode": "only", "target_item_id": "consumer", "inherit_variables": ["base_x"],
    }).json()
    assert [m["variable"] for m in plan_unrun["missing_variables"]] == ["base_x"]
    partial_start(operator, root_unrun["id"], {
        "mode": "only", "target_item_id": "consumer", "inherit_variables": ["base_x"],
    }, expected_status=422)
    assert root_no_history["status"] == "FAIL"


def test_permissions_confirmation_running_mutex_and_closed_limit(isolated) -> None:
    database, (admin, operator, scripts_only) = isolated
    script_id = create_script(admin, {
        "schema_version": 1, "name": "权限互斥流程", "product_model": "PARTIAL-100", "variables": {},
        "steps": [
            v1_step("slow_fail", "慢速失败项", [
                {"type": "sleep", "duration_ms": 600},
                {"type": "request", "data": "SLOW_CMD", "encoding": "text", "save_as": "slow_resp"},
                {"type": "assert", "actual": "${slow_resp}", "operator": "equals", "expected": "PASS"},
            ]),
        ],
    })
    set_simulator_responses(database, {"SLOW_CMD": "FAIL"})
    root_run = start_full(operator, script_id, "SN-PARTIAL-PERM0001")
    url = f"/api/test-runs/{root_run['id']}/partial"
    assert scripts_only.post(url, json={"mode": "only", "target_item_id": "slow_fail", "confirm_hardware": True}).status_code == 403
    assert scripts_only.post(f"/api/test-runs/{root_run['id']}/partial-plan", json={"mode": "only"}).status_code == 403
    assert operator.post(url, json={"mode": "only", "target_item_id": "slow_fail", "confirm_hardware": False}).status_code == 422
    assert operator.post(url, json={"mode": "bad", "confirm_hardware": True}).status_code == 422
    assert operator.post(url, json={"mode": "only", "target_item_id": "missing", "confirm_hardware": True}).status_code == 422

    set_simulator_responses(database, {"SLOW_CMD": "PASS"})
    first = partial_start(operator, root_run["id"], {"mode": "only", "target_item_id": "slow_fail"})
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        current = operator.get(f"/api/test-runs/{first['id']}").json()
        if current["status"] == "RUNNING":
            break
        time.sleep(0.03)
    partial_start(operator, root_run["id"], {"mode": "only", "target_item_id": "slow_fail"}, expected_status=409)
    finished = wait_finished(operator, first["id"])
    assert finished["status"] == "PASS" and finished["chain"]["closed_at"]

    passed_script = create_script(admin, {
        "schema_version": 1, "name": "已合格流程", "product_model": "PARTIAL-100", "variables": {}, "steps": [pass_step("p1")],
    })
    passed_root = start_full(operator, passed_script, "SN-PARTIAL-PASS0001")
    assert passed_root["status"] == "PASS"
    partial_start(operator, passed_root["id"], {"mode": "only", "target_item_id": "p1"}, expected_status=422)


def test_v2_loop_condition_iteration_context_and_untriggered_target(isolated) -> None:
    database, (admin, operator, _) = isolated
    loop_branch_node = {
        "type": "test", "id": "branch_target", "name": "循环分支目标", "protocol": "simulator",
        "retries": 0, "on_fail": "stop", "timeout_ms": 10000,
        "actions": [{"type": "assert", "actual": "${iteration}", "operator": "between", "expected": [1, 2]}],
    }
    v2_script = {
        "schema_version": 2,
        "name": "v2 局部补测控制流",
        "product_model": "PARTIAL-V2",
        "variables": {"loop_flag": 0},
        "steps": [
            v1_step("before_v2", "循环前项", [{"type": "set", "variable": "before_ran", "value": True}]),
            {
                "type": "loop", "id": "loop1", "name": "两轮循环", "on_fail": "stop", "mode": "count",
                "count": 2, "max_iterations": 5, "break_on_fail": True,
                "steps": [{
                    "type": "condition", "id": "cond_iter", "name": "按轮次分支", "on_fail": "stop",
                    "condition": {"actual": "BRANCH", "operator": "equals", "expected": "BRANCH"},
                    "then": [loop_branch_node],
                    "else": [v1_step("else_item", "第一轮分支", [{"type": "set", "variable": "else_ran", "value": True}])],
                }],
            },
            {
                "type": "loop", "id": "while_loop", "name": "不触发的循环", "on_fail": "stop", "mode": "while",
                "count": 1, "max_iterations": 3, "break_on_fail": True,
                "condition": {"actual": "${loop_flag}", "operator": "equals", "expected": 1},
                "steps": [pass_step("never_item", "循环未触发项")],
            },
            v1_step("tail_v2", "根失败项", [{"type": "assert", "actual": "1", "operator": "equals", "expected": "2"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, v2_script)
    root_run = start_full(operator, script_id, "SN-PARTIAL-V20001")
    assert root_run["status"] == "FAIL"

    plan = operator.post(f"/api/test-runs/{root_run['id']}/partial-plan", json={
        "mode": "only", "target_item_id": "root/loop1[1]/cond_iter.then/branch_target",
    }).json()
    assert plan.get("can_start") is True, plan
    assert plan["resolved_item_ids"] == ["root/loop1[1]/cond_iter.then/branch_target"]
    assert all(item["item_id"] != "before_v2" for item in plan["items"])

    partial = partial_start(operator, root_run["id"], {
        "mode": "only", "target_item_id": "root/loop1[1]/cond_iter.then/branch_target",
    })
    done = wait_finished(operator, partial["id"])
    assert done["status"] == "PASS", done
    executed_ids = [item["item_id"] for item in done["items"]]
    assert executed_ids == [
        "root/loop1[1]/cond_iter.then/branch_target",
        "root/loop1[2]/cond_iter.then/branch_target",
    ]
    assert "第 1 次" in done["items"][0]["name"] and "第 2 次" in done["items"][1]["name"]
    assert all(item["status"] == "PASS" for item in done["items"])
    assert database.one(
        "SELECT COUNT(*) AS count FROM test_items WHERE run_id = ? AND item_id = 'before_v2'", (partial["id"],),
    )["count"] == 0

    # 目标在预览中（循环首迭代），但外层 while 条件不触发：本次 PARTIAL 判 FAIL，不把目标写成 PASS
    untriggered = partial_start(operator, root_run["id"], {
        "mode": "only", "target_item_id": "root/while_loop[1]/never_item",
    })
    untriggered_done = wait_finished(operator, untriggered["id"])
    assert untriggered_done["status"] == "FAIL"
    assert "本次补测目标未执行" in (untriggered_done["error"] or "")
    assert untriggered_done["run_kind"] == "PARTIAL"
    report = operator.get(f"/api/reports/{untriggered_done['report_id']}").json()
    assert report["report_kind"] == "PARTIAL" and report["status"] == "FAIL"
    chain = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    never = next(item for item in chain["items"] if item["item_id"] == "root/while_loop[1]/never_item")
    assert never["untested"] is True and never["status"] == "PENDING"


def test_context_snapshot_size_filter_and_chain_item_shape(isolated) -> None:
    database, (admin, operator, _) = isolated
    steps = [
        v1_step("snap1", "快照项", [
            {"type": "set", "variable": "small_obj", "value": {"a": [1, 2, 3]}},
            {"type": "set", "variable": "too_big", "value": "x" * 20000},
            {"type": "assert", "actual": "1", "operator": "equals", "expected": "2"},
        ]),
        pass_step("snap2"),
    ]
    script_id = create_script(admin, {
        "schema_version": 1, "name": "快照过滤流程", "product_model": "PARTIAL-100", "variables": {}, "steps": steps,
    })
    root_run = start_full(operator, script_id, "SN-PARTIAL-SNAP0001")
    row = database.one("SELECT context_json FROM test_items WHERE run_id = ? AND item_id = 'snap1'", (root_run["id"],))
    context = json.loads(row["context_json"])
    assert context["small_obj"] == {"a": [1, 2, 3]} and "too_big" not in context
    assert "_internal" not in context
    chain = operator.get(f"/api/test-runs/{root_run['id']}/chain").json()
    required_fields = {
        "item_id", "node_id", "path", "iteration", "name", "sequence", "status", "untested",
        "in_scope_current", "actual", "expected", "message", "duration_ms", "assertions", "prints",
        "source_run_id", "source_run_kind", "source_chain_seq", "source_report_id", "execution_count", "attempts",
    }
    assert required_fields.issubset(chain["items"][0].keys())


def test_legacy_database_without_chain_columns_upgrades_cleanly(tmp_path) -> None:
    import sqlite3
    from testsystem import database as database_module

    new_columns = {
        "run_kind", "chain_root_run_id", "chain_seq", "scope_json", "chain_closed_at",
        "context_json", "carried_forward", "report_kind",
    }
    ddl_blocks = []
    for statement in database_module.SCHEMA.split(";"):
        stripped = statement.strip()
        if stripped.startswith(("CREATE TABLE IF NOT EXISTS test_runs ", "CREATE TABLE IF NOT EXISTS test_items ", "CREATE TABLE IF NOT EXISTS reports ")):
            kept_lines = [
                line for line in statement.splitlines()
                if line.strip().split(" ", 1)[0] not in new_columns
            ]
            ddl_blocks.append("\n".join(kept_lines))

    path = tmp_path / "legacy-upgrade.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(";\n".join(ddl_blocks))
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, started_at) VALUES ('run-legacy', 'SN-LEGACY-1', 'P1', 1, 1, '{}', 'ST-1', 'op', 'FAIL', '2026-12-31T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO test_items(run_id, item_id, item_name, sequence, status) VALUES ('run-legacy', 's1', '旧测试项', 0, 'PASS')"
        )
        connection.execute(
            "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
            "script_version, status, summary_json, report_json, started_at, finished_at, duration_ms) VALUES "
            "('rep-legacy', 'RPT-LEGACY-1', 'SN-LEGACY-1', 'run-legacy', 'P1', 'ST-1', 'op', '旧流程', 1, 'FAIL', '{}', '{}', '2026-12-31T00:00:00Z', '2026-12-31T00:01:00Z', 60000)"
        )
        connection.commit()

    migrated = Database(path)
    migrated.initialize()
    migrated.initialize()

    run_row = migrated.one("SELECT run_kind, chain_root_run_id, chain_seq FROM test_runs WHERE id = 'run-legacy'")
    report_row = migrated.one("SELECT report_kind, chain_root_run_id FROM reports WHERE id = 'rep-legacy'")
    item_row = migrated.one("SELECT context_json, carried_forward FROM test_items WHERE run_id = 'run-legacy'")
    assert run_row["run_kind"] == "FULL" and run_row["chain_root_run_id"] == "run-legacy" and run_row["chain_seq"] == 1
    assert report_row["report_kind"] == "FULL" and report_row["chain_root_run_id"] == "run-legacy"
    assert json.loads(item_row["context_json"]) == {} and item_row["carried_forward"] == 0
