"""测试项屏蔽（disabled）：流程里临时跳过某一项测试，不影响判定、不占用硬件。

覆盖：
- 编译器只接受布尔值，false 会被规范化掉（v1 / v2 一致）；
- v1 / v2 执行时屏蔽项不跑动作、报告里记为 SKIP，整体结果与后续步骤不受影响；
- 前序失败、循环、并行、调试 only/from、全部屏蔽、老化流程等边界；
- 屏蔽项不占用通讯/烧录资源，引用的通讯项被删/硬件忙也不该拦住整次运行。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.aging import AgingError, extract_steps
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "disabled-item-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    app_module.executor.debug_history.clear()
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    # 收尾：中止遗留的调试会话（执行线程在暂停中等待，不释放会卡死后续测试与进程退出）
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.debug_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    app_module.executor.debug_history.clear()


def step(step_id: str, *, disabled: bool | None = None, on_fail: str = "stop", actions: list[dict] | None = None) -> dict:
    """构造一个 v1 测试项；actions 缺省为必然失败的断言（用来证明它真的没执行）。"""
    node = {
        "id": step_id,
        "name": f"测试项 {step_id}",
        "protocol": "simulator",
        "timeout_ms": 5000,
        "retries": 0,
        "on_fail": on_fail,
        "actions": actions if actions is not None else [
            {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "FAIL"},
        ],
    }
    if disabled is not None:
        node["disabled"] = disabled
    return node


def v1_script(steps: list[dict]) -> dict:
    return {
        "schema_version": 1,
        "name": "屏蔽测试项流程",
        "product_model": "DISABLED-ITEM",
        "variables": {},
        "steps": steps,
    }


def v2_test(node_id: str, *, disabled: bool | None = None, actions: list[dict] | None = None) -> dict:
    node = {
        "type": "test",
        "id": node_id,
        "name": f"节点 {node_id}",
        "protocol": "simulator",
        "on_fail": "stop",
        "actions": actions if actions is not None else [
            {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "FAIL"},
        ],
    }
    if disabled is not None:
        node["disabled"] = disabled
    return node


def v2_definition(steps: list[dict]) -> dict:
    return {
        "schema_version": 2,
        "name": "屏蔽测试项控制流",
        "product_model": "DISABLED-ITEM",
        "variables": {},
        "subflows": {},
        "steps": steps,
    }


def start_run(admin: TestClient, definition: dict, sn: str, debug: dict | None = None) -> str:
    """保存流程并启动运行，返回运行 ID；正式运行先扫码绑定 SN（调试运行不需要）。"""
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_disabled_item"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    payload: dict = {"sn": sn, "script_id": script_id}
    if debug is not None:
        payload["debug"] = debug
    else:
        scanned = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
        assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = admin.post("/api/test-runs", json=payload)
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(admin: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


def statuses_by_node(run: dict) -> dict[str, dict]:
    return {item["node_id"]: item for item in run["items"]}


# ---------- 编译器 ----------


def test_compiler_normalizes_disabled_flag() -> None:
    """true 保留、false 去掉；不是布尔值直接报错（v1 / v2 同一规则）。"""
    compiled = compile_script(v1_script([step("s1", disabled=True), step("s2", disabled=False)]))
    assert compiled["steps"][0]["disabled"] is True
    assert "disabled" not in compiled["steps"][1]

    with pytest.raises(ScriptValidationError, match=r"steps\[0\].disabled 必须是布尔值"):
        compile_script(v1_script([step("s1", disabled="yes")]))  # type: ignore[arg-type]

    control = compile_script(v2_definition([
        v2_test("n1", disabled=True),
        {"type": "loop", "id": "loop1", "name": "循环", "on_fail": "stop", "mode": "count", "count": 2,
         "steps": [v2_test("n2", disabled=True)]},
    ]))
    assert control["steps"][0]["disabled"] is True
    assert control["steps"][1]["steps"][0]["disabled"] is True

    with pytest.raises(ScriptValidationError, match=r"steps\[0\].disabled 必须是布尔值"):
        compile_script(v2_definition([v2_test("n1", disabled=1)]))  # type: ignore[arg-type]


# ---------- v1 执行 ----------


def test_v1_disabled_item_is_skipped_and_reported_as_skip(admin: TestClient) -> None:
    """屏蔽项的动作一个都不跑（内含必失败断言），整体 PASS，报告里单独记 SKIP。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        step("pass_1", actions=[
            {"type": "set", "variable": "state", "value": "ok"},
            {"type": "assert", "actual": "${state}", "operator": "equals", "expected": "ok"},
        ]),
        step("masked", disabled=True),
        step("pass_2", actions=[
            {"type": "assert", "actual": "${state}", "operator": "equals", "expected": "ok"},
        ]),
    ]), "DIS-1"))

    assert run["status"] == "PASS"
    items = statuses_by_node(run)
    assert items["masked"]["status"] == "SKIP"
    assert items["masked"]["skipped"] is True
    assert "已屏蔽" in items["masked"]["message"]
    assert items["masked"]["duration_ms"] == 0 and items["masked"]["attempts"] == 0
    assert items["pass_1"]["status"] == "PASS" and items["pass_2"]["status"] == "PASS"

    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["status"] == "PASS"
    assert report["summary"] == {"total": 2, "passed": 2, "failed": 0, "skipped": 1}
    assert next(item for item in report["items"] if item["node_id"] == "masked")["status"] == "SKIP"


def test_disabled_item_stays_skip_after_previous_failure(admin: TestClient) -> None:
    """前序失败（on_fail=stop）之后的屏蔽项仍是 SKIP，不会被“本项未执行”改成失败。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([
        step("fails"),
        step("masked", disabled=True),
        step("after"),
    ]), "DIS-2"))

    assert run["status"] == "FAIL"
    items = statuses_by_node(run)
    assert items["fails"]["status"] == "FAIL"
    assert items["masked"]["status"] == "SKIP"
    assert items["after"]["status"] == "FAIL"
    assert "前序测试失败" in items["after"]["message"]
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["summary"] == {"total": 2, "passed": 0, "failed": 2, "skipped": 1}


def test_all_disabled_flow_fails_with_clear_error(admin: TestClient) -> None:
    """全部屏蔽等于什么都没测：不能判 PASS，错误信息要说明是屏蔽导致的。"""
    run = wait_run_finished(admin, start_run(admin, v1_script([step("masked", disabled=True)]), "DIS-3"))

    assert run["status"] == "FAIL"
    assert "全部测试项都已屏蔽" in run["error"]
    assert run["items"][0]["status"] == "SKIP"
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["status"] == "FAIL"
    assert report["summary"] == {"total": 0, "passed": 0, "failed": 0, "skipped": 1}
    assert report["items"][0]["status"] == "SKIP"


def test_disabled_item_stays_skip_when_run_crashes(admin: TestClient, monkeypatch) -> None:
    """执行器异常中断时，还没轮到的屏蔽项仍是 SKIP，不会被“执行异常”改成 FAIL。"""
    def boom(*_args, **_kwargs):
        raise RuntimeError("模拟执行器崩溃")

    monkeypatch.setattr(app_module.executor, "_execute_actions", boom)
    run = wait_run_finished(admin, start_run(
        admin, v1_script([step("crashes"), step("masked", disabled=True)]), "DIS-4",
    ))

    assert run["status"] == "FAIL"
    assert "模拟执行器崩溃" in run["error"]
    items = statuses_by_node(run)
    assert items["crashes"]["status"] == "FAIL"
    assert items["masked"]["status"] == "SKIP"
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["summary"] == {"total": 1, "passed": 0, "failed": 1, "skipped": 1}
    assert next(item for item in report["items"] if item["node_id"] == "masked")["status"] == "SKIP"


# ---------- v2 执行 ----------


def test_v2_disabled_items_in_loop_and_parallel(admin: TestClient) -> None:
    """v2 主流程、循环体、并行分支里的屏蔽项都跳过；循环每轮各记一行 SKIP。"""
    definition = v2_definition([
        v2_test("v2_start", actions=[
            {"type": "set", "variable": "state", "value": "ok"},
            {"type": "assert", "actual": "${state}", "operator": "equals", "expected": "ok"},
        ]),
        v2_test("v2_masked", disabled=True),
        {
            "type": "parallel", "id": "par", "name": "并行", "on_fail": "stop", "max_workers": 2,
            "branches": [
                {"id": "branch_a", "name": "A", "steps": [v2_test("par_masked", disabled=True)]},
                {"id": "branch_b", "name": "B", "steps": [v2_test("par_ok", actions=[
                    {"type": "set", "variable": "ok", "value": "yes"},
                    {"type": "assert", "actual": "${ok}", "operator": "equals", "expected": "yes"},
                ])]},
            ],
        },
        {
            "type": "loop", "id": "loop", "name": "循环", "on_fail": "stop", "mode": "count", "count": 2,
            "steps": [
                v2_test("loop_masked", disabled=True),
                v2_test("loop_ok", actions=[
                    {"type": "assert", "actual": "${iteration}", "operator": "gte", "expected": 1},
                ]),
            ],
        },
        v2_test("v2_end", actions=[
            {"type": "assert", "actual": "${state}", "operator": "equals", "expected": "ok"},
        ]),
    ])
    run = wait_run_finished(admin, start_run(admin, definition, "DIS-V2-1"))

    assert run["status"] == "PASS"
    assert run["items"], run
    by_name = {item["name"]: item for item in run["items"]}
    assert by_name["节点 v2_masked"]["status"] == "SKIP"
    assert by_name["节点 par_masked"]["status"] == "SKIP"
    assert by_name["节点 par_ok"]["status"] == "PASS"
    # 循环体里的屏蔽项每轮一条记录（路径含迭代号）
    loop_skips = [item for item in run["items"] if item["node_id"] == "loop_masked"]
    assert len(loop_skips) == 2
    assert all(item["status"] == "SKIP" for item in loop_skips)
    assert {item["iteration"] for item in loop_skips} == {1, 2}
    assert by_name["节点 v2_end"]["status"] == "PASS"

    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["status"] == "PASS"
    # 执行过：v2_start、par_ok、loop_ok ×2、v2_end = 5；屏蔽：主流程 1 + 并行 1 + 循环 2 = 4
    assert report["summary"] == {"total": 5, "passed": 5, "failed": 0, "skipped": 4}


# ---------- 单步调试 ----------


def test_debug_only_disabled_target_reports_clear_error(admin: TestClient) -> None:
    """只执行选中步骤时选中了屏蔽项：不执行、明确报错，不让人以为这次真的测了。"""
    run = wait_run_finished(admin, start_run(
        admin,
        v1_script([step("masked", disabled=True), step("pass")]),
        "DIS-DBG-1",
        debug={"breakpoints": [], "mode": "only", "target": "masked"},
    ))

    assert run["status"] == "FAIL"
    assert "已屏蔽" in run["error"]
    items = statuses_by_node(run)
    assert items["masked"]["status"] == "SKIP"
    assert items["pass"]["status"] == "PENDING"  # only 模式不执行其他项
    assert run["debug"]["target_done"] is True


def test_debug_from_disabled_target_continues_after_it(admin: TestClient) -> None:
    """从屏蔽项开始往后跑：屏蔽项记 SKIP，后面的测试项照常执行。"""
    run = wait_run_finished(admin, start_run(
        admin,
        v1_script([step("masked", disabled=True), step("pass", actions=[
            {"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"},
        ])]),
        "DIS-DBG-2",
        debug={"breakpoints": [], "mode": "from", "target": "masked"},
    ))

    assert run["status"] == "PASS", run
    items = statuses_by_node(run)
    assert items["masked"]["status"] == "SKIP"
    assert items["pass"]["status"] == "PASS"
    assert run["debug"]["target_done"] is True


# ---------- 资源与老化 ----------


def test_disabled_items_do_not_claim_comm_or_flash_resources() -> None:
    """屏蔽项引用的通讯项/烧录通道不参与资源占用检查（硬件忙也能跑其余项）。"""
    definition = v1_script([
        step("enabled"),
        {**step("masked", disabled=True), "protocol": "serial", "comm": "serial_missing",
         "actions": [{"type": "flash", "firmware": "x", "flasher": "masked-channel"}]},
    ])
    assert app_module._flow_comm_names(definition) == ["simulator"]
    assert app_module._flow_flasher_specs(definition) == []


def test_aging_ignores_disabled_steps() -> None:
    """老化只收集未屏蔽的步骤；被屏蔽项里的烧录/人工动作不再拦住老化任务。"""
    definition = v1_script([
        step("enabled"),
        {**step("masked", disabled=True), "actions": [
            {"type": "flash", "firmware": "x"},
            {"type": "confirm", "message": "请确认"},
        ]},
    ])
    steps = extract_steps(definition)
    assert [item["id"] for item in steps] == ["enabled"]

    with pytest.raises(AgingError, match="都已屏蔽"):
        extract_steps(v1_script([step("masked", disabled=True)]))
