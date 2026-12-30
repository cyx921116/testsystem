"""流程编译提醒（lint_script / 校验接口 warnings）：动作类指令后紧跟读状态、中间没有等待动作的位置提醒。

提醒不阻断保存；文案以节点路径开头（与校验错误同一套写法），前端据此在流程图里定位到测试项。
"""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.compiler import lint_script
from testsystem.database import Database


def device_op(operation: str, **params: Any) -> dict[str, Any]:
    return {"type": "execute", "operation": operation, "params": params}


def raw_command(command: str) -> dict[str, Any]:
    return device_op("raw", command=command)


def delay(duration_ms: int) -> dict[str, Any]:
    return {"type": "sleep", "duration_ms": duration_ms}


def v1(actions: list[dict[str, Any]], protocol: str = "carvera") -> dict[str, Any]:
    return {"schema_version": 1, "name": "lint", "product_model": "MAKERA_A1S", "steps": [
        {"type": "test", "id": "s1", "name": "s1", "protocol": protocol, "actions": actions},
    ]}


WARN_SWITCH = "真机回读滞后约 0.1~0.5 秒，容易读到旧值；建议先用 wait_for 轮询目标状态（或延时 ≥ 0.5 秒）再读"
WARN_MOTION = "固件先回 ok、动作可能还在执行，容易读到旧值；建议在两者之间加 wait_for / wait_motion（或 move 等自带等待的操作）"


@pytest.mark.parametrize(
    ("actions", "read_index", "fragment", "tail"),
    [
        ([device_op("light_on"), device_op("diagnose")], 1, "开关量指令（light_on）后立刻读取设备状态", WARN_SWITCH),
        ([device_op("beep_on"), device_op("status")], 1, "开关量指令（beep_on）", WARN_SWITCH),
        ([raw_command("M821"), device_op("diagnose")], 1, "开关量指令（M821）", WARN_SWITCH),
        ([raw_command("M494.0"), device_op("diagnose")], 1, "开关量指令（M494.0）", WARN_SWITCH),
        ([raw_command("M322"), device_op("status")], 1, "开关量指令（M322）", WARN_SWITCH),
        ([device_op("beep_on"), delay(200), device_op("diagnose")], 2, "开关量指令（beep_on）", WARN_SWITCH),  # 0.2 秒不够
        ([raw_command("G0X10"), device_op("status")], 1, "动作类指令（G0X10）之后读取设备状态", WARN_MOTION),
        ([raw_command("G28"), device_op("diagnose")], 1, "动作类指令（G28）", WARN_MOTION),
        ([device_op("goto", position=2), device_op("status")], 1, "动作类指令（goto）", WARN_MOTION),
        ([raw_command("G91G0X1"), delay(800), device_op("status")], 2, "动作类指令（G91G0X1）", WARN_MOTION),  # 运动类不认短延时
        ([raw_command("?"), raw_command("M822"), raw_command("diagnose")], 2, "开关量指令（M822）", WARN_SWITCH),
    ],
)
def test_lint_flags_reads_right_after_delayed_actions(
    actions: list[dict[str, Any]], read_index: int, fragment: str, tail: str,
) -> None:
    warnings = lint_script(v1(actions))
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(f"steps[0].actions[{read_index}]：")  # 落在「读状态」的那个动作上
    assert fragment in warnings[0] and warnings[0].endswith(tail)


@pytest.mark.parametrize(
    "actions",
    [
        [device_op("light_on"), device_op("wait_for", source="diagnose", path="misc.light", operator="equals", expected=1, timeout_ms=2000), device_op("diagnose")],
        [device_op("light_on"), delay(600), device_op("diagnose")],
        [device_op("light_on"), {"type": "confirm", "message": "看灯亮了吗"}, device_op("diagnose")],
        [raw_command("G0X10"), device_op("wait_motion", timeout_ms=5000), device_op("status")],
        [raw_command("G0X10"), device_op("move", axis="X", distance=1), device_op("status")],
        [raw_command("G0X10"), delay(2500), device_op("status")],
        # 换刀 / 对刀 / 设刀号 / 进激光模式由驱动等到 Done ATC 或回读稳定才返回
        [device_op("calibrate_tool"), device_op("status")],
        [device_op("change_tool", tool=5), device_op("status")],
        [device_op("set_tool_number", tool=5), device_op("status")],
        [raw_command("M6T5"), raw_command("M491"), device_op("status")],
        [device_op("laser_enter"), device_op("diagnose")],
        # play 自带状态轮询确认开工，紧跟着读状态就是为了拿到 Run 快照
        [device_op("play", path="/sd/gcodes/a.nc"), device_op("status")],
        # 版本 / SN / 列目录这类查询不受动作影响
        [device_op("light_on"), device_op("version")],
        [device_op("light_on"), device_op("list_files")],
    ],
)
def test_lint_stays_quiet_when_the_author_waited_or_it_does_not_apply(actions: list[dict[str, Any]]) -> None:
    assert lint_script(v1(actions)) == []


def test_lint_warns_once_per_pending_action() -> None:
    """同一个未等完的动作只提醒一次：读过一次状态后就不再带下去。"""
    warnings = lint_script(v1([device_op("light_on"), device_op("diagnose"), device_op("diagnose")]))
    assert len(warnings) == 1 and warnings[0].startswith("steps[0].actions[1]：")


def test_lint_ignores_other_protocols_and_disabled_steps() -> None:
    assert lint_script(v1([device_op("light_on"), device_op("diagnose")], protocol="simulator")) == []
    assert lint_script(v1([{"type": "execute", "operation": "light_on", "disabled": True}, device_op("diagnose")])) == []
    definition = v1([device_op("light_on"), device_op("diagnose")])
    definition["steps"][0]["disabled"] = True
    assert lint_script(definition) == []


def test_lint_carries_pending_action_to_next_sibling_only() -> None:
    """上一个测试项结尾的开关量没等回读，下一个测试项开头就读状态：同样提醒，并指出是上一步的哪条指令；
    中间隔了条件 / 并行节点后不知道实际走了哪一支，不再带过去。"""
    first = {"type": "test", "id": "a", "name": "a", "protocol": "carvera", "actions": [raw_command("M871 S0")]}
    second = {"type": "test", "id": "b", "name": "b", "protocol": "carvera", "actions": [device_op("diagnose")]}
    blocked = {"type": "test", "id": "c", "name": "c", "protocol": "carvera", "actions": [
        device_op("unlock"),
        device_op("wait_for", source="status", path="state", operator="equals", expected="Idle", timeout_ms=3000),
        device_op("diagnose"),
    ]}
    base = {"schema_version": 2, "name": "lint", "product_model": "MAKERA_A1S"}
    carried = (
        "：开关量指令（上一步 steps[0].actions[0] 的 M871 S0）后立刻读取设备状态——"
        f"{WARN_SWITCH}"
    )

    assert lint_script({**base, "steps": [first, second]}) == [f"steps[1].actions[0]{carried}"]
    assert lint_script({**base, "steps": [first, blocked]}) == []  # 开头的 unlock → wait_for 把前面的动作等完了
    condition = {"type": "condition", "id": "cond", "name": "cond", "condition": {"actual": 1, "operator": "equals", "expected": 1}, "then": [], "else": []}
    assert lint_script({**base, "steps": [first, condition, second]}) == []
    parallel = {"type": "parallel", "id": "par", "name": "par", "branches": [{"id": "br", "name": "br", "steps": [second]}]}
    assert lint_script({**base, "steps": [first, parallel]}) == []  # 并行分支不带上一项的动作
    loop = {"type": "loop", "id": "loop", "name": "loop", "steps": [second]}
    assert lint_script({**base, "steps": [first, loop]}) == [f"steps[1].steps[0].actions[0]{carried}"]


def test_lint_walks_nested_nodes_and_subflows() -> None:
    """v2 嵌套结构与子流程都检查，路径写法与校验错误一致（前端 locateError 能解析）。"""
    definition = {
        "schema_version": 2, "name": "lint", "product_model": "MAKERA_A1S",
        "steps": [
            {"type": "test", "id": "ok", "name": "ok", "protocol": "carvera", "actions": [device_op("status")]},
            {"type": "condition", "id": "cond", "name": "cond", "condition": {"actual": 1, "operator": "equals", "expected": 1},
             "then": [], "else": [{"type": "test", "id": "e", "name": "e", "protocol": "carvera", "actions": [
                 device_op("light_on"), {"type": "assert", "actual": 1, "operator": "equals", "expected": 1}, device_op("diagnose"),
             ]}]},
            {"type": "parallel", "id": "par", "name": "par", "branches": [
                {"id": "b1", "name": "b1", "steps": [{"type": "test", "id": "p", "name": "p", "protocol": "carvera", "actions": [raw_command("G28"), device_op("status")]}]},
            ]},
        ],
        "subflows": {"prep": {"name": "prep", "steps": [
            {"type": "test", "id": "sub", "name": "sub", "protocol": "carvera", "actions": [device_op("vacuum_on"), device_op("diagnose")]},
        ]}},
    }
    warnings = lint_script(definition)
    assert [warning.split("：", 1)[0] for warning in warnings] == [
        "steps[1].else[0].actions[2]", "steps[2].branches[0].steps[0].actions[1]", "subflows.prep.steps[0].actions[1]",
    ]
    assert "动作类指令（G28）" in warnings[1] and "开关量指令（vacuum_on）" in warnings[2]


def test_lint_caps_output_and_tolerates_malformed_definitions() -> None:
    many = v1([])
    many["steps"][0]["actions"] = [item for _ in range(60) for item in (device_op("light_on"), device_op("diagnose"))]
    assert len(lint_script(many)) == 50
    assert lint_script(None) == []
    assert lint_script({"schema_version": 2, "steps": "not a list", "subflows": {"x": None}}) == []
    junk = v1([])
    junk["steps"] = [None, {"type": "test", "protocol": "carvera", "actions": [None, "junk", {"type": "sleep", "duration_ms": "x"}, device_op("light_on"), device_op("status")]}]
    assert len(lint_script(junk)) == 1


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "lint-warnings.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield client


def test_validate_endpoint_returns_warnings_without_blocking(admin: TestClient) -> None:
    """校验接口在通过与不通过时都带 warnings；提醒不改变 valid 的结论，也不阻断保存。"""
    clean = admin.post("/api/scripts/validate", json={"definition": v1([device_op("status")])}).json()
    assert clean["valid"] is True and clean["warnings"] == []

    risky = v1([device_op("light_on"), device_op("diagnose")])
    checked = admin.post("/api/scripts/validate", json={"definition": risky}).json()
    assert checked["valid"] is True and checked["compiled"]["steps"][0]["actions"] == risky["steps"][0]["actions"]
    assert len(checked["warnings"]) == 1 and checked["warnings"][0].startswith("steps[0].actions[1]：开关量指令（light_on）")

    broken = admin.post("/api/scripts/validate", json={"definition": {**risky, "product_model": ""}}).json()
    assert broken["valid"] is False and "产品型号不能为空" in broken["errors"]
    assert len(broken["warnings"]) == 1  # 编译没过也照常给提醒，改流程时一并看

    saved = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_lint_warnings"}, json={"definition": risky})
    assert saved.status_code == 201, saved.text
