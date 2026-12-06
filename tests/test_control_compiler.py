from __future__ import annotations

import pytest

from testsystem.compiler import ScriptValidationError, compile_script


def base_test_node(node_id: str) -> dict:
    return {
        "type": "test",
        "id": node_id,
        "name": "基础测试",
        "protocol": "simulator",
        "on_fail": "stop",
        "actions": [{"type": "sleep", "duration_ms": 0}],
    }


def definition(steps: list[dict], subflows: dict | None = None) -> dict:
    return {
        "schema_version": 2,
        "name": "引用校验",
        "product_model": "TEST-MODEL",
        "variables": {},
        "steps": steps,
        "subflows": subflows or {},
    }


def test_main_flow_rejects_missing_subflow() -> None:
    source = definition([
        {
            "type": "subflow",
            "id": "call_missing",
            "name": "调用缺失子流程",
            "subflow": "missing",
            "inputs": {},
            "on_fail": "stop",
        },
        base_test_node("fallback_test"),
    ])

    with pytest.raises(ScriptValidationError, match="主流程引用了不存在的 missing"):
        compile_script(source)


def test_main_flow_accepts_existing_subflow() -> None:
    source = definition(
        [
            {
                "type": "subflow",
                "id": "call_main",
                "name": "调用现有子流程",
                "subflow": "main",
                "inputs": {},
                "on_fail": "stop",
            }
        ],
        {"main": {"name": "现有子流程", "steps": [base_test_node("child_test")]}},
    )

    compiled = compile_script(source)

    assert compiled["schema_version"] == 2
    assert compiled["steps"][0]["subflow"] == "main"


# ---------- 子流程调用层级（审阅 B2：深度检查不能依赖定义顺序） ----------


def _chain_definitions(total: int) -> tuple[list[dict], dict[str, dict]]:
    """构造 total 层的子流程调用链：主流程调 s1，s1 调 s2……每个子流程体里带一个测试项。"""
    def call(name: str, target: str) -> dict:
        return {"type": "subflow", "id": name, "name": name, "subflow": target, "inputs": {}, "on_fail": "stop"}

    subflows = {}
    for index in range(1, total + 1):
        body = [] if index == total else [call(f"s{index}", f"s{index + 1}")]
        subflows[f"s{index}"] = {"name": f"子流程 {index}", "steps": [*body, base_test_node(f"test_s{index}")]}
    steps = [call("entry", "s1"), base_test_node("tail_test")]
    return steps, subflows


def test_subflow_depth_checked_regardless_of_definition_order() -> None:
    """12 层子流程链必须在保存时就报错。

    以前深度检查靠“首次访问”短路：子流程按浅的在前排列时，深链的层级检查全被
    visited 挡住——保存成功、运行到第 7 层才失败并生成 FAIL 报告，白耗一次复测。
    """
    steps, subflows = _chain_definitions(12)
    with pytest.raises(ScriptValidationError, match="子流程调用层级超过 6 层：s1 -> s2"):
        compile_script(definition(steps, subflows))
    # 同一条链换个排列顺序（深的在前）也要报同样的错
    ordered = {name: subflows[name] for name in [f"s{i}" for i in range(12, 0, -1)]}
    with pytest.raises(ScriptValidationError, match="子流程调用层级超过 6 层：s1 -> s2"):
        compile_script(definition(steps, ordered))


def test_subflow_six_levels_ok() -> None:
    """6 层以内的调用链合法（与运行期的兜底限制一致）。"""
    steps, subflows = _chain_definitions(6)
    compiled = compile_script(definition(steps, subflows))
    assert compiled["subflows"]["s6"]


def test_subflow_cycle_still_rejected() -> None:
    """循环调用的检测保持不变。"""
    def call(name: str, target: str) -> dict:
        return {"type": "subflow", "id": name, "name": name, "subflow": target, "inputs": {}, "on_fail": "stop"}

    subflows = {
        "a": {"name": "A", "steps": [call("a", "b"), base_test_node("test_a")]},
        "b": {"name": "B", "steps": [call("b", "a"), base_test_node("test_b")]},
    }
    with pytest.raises(ScriptValidationError, match="子流程存在循环调用"):
        compile_script(definition([call("entry", "a"), base_test_node("tail_test")], subflows))


# ---------- loop 缺省 mode 与 condition 的 type 覆盖（审阅 M6/L8） ----------


def test_loop_without_mode_defaults_to_count() -> None:
    source = definition([
        {
            "type": "loop",
            "id": "loop1",
            "name": "计数循环",
            "count": 2,
            "steps": [base_test_node("looped_test")],
        },
    ])
    compiled = compile_script(source)
    assert compiled["steps"][0]["mode"] == "count"


def test_loop_rejects_unknown_mode() -> None:
    source = definition([
        {
            "type": "loop",
            "id": "loop1",
            "name": "未知循环",
            "mode": "forever",
            "count": 2,
            "steps": [base_test_node("looped_test")],
        },
    ])
    with pytest.raises(ScriptValidationError, match="mode"):
        compile_script(source)


def test_condition_type_key_cannot_override_assert() -> None:
    """L8：condition 里写 "type": "sleep" 不能绕过断言校验（运行期会在 operator 上 KeyError）。"""
    source = definition([
        {
            "type": "condition",
            "id": "cond",
            "name": "条件",
            "condition": {"type": "sleep", "duration_ms": 10},
            "then": [base_test_node("then_test")],
            "else": [],
        },
    ])
    with pytest.raises(ScriptValidationError) as exc_info:
        compile_script(source)
    assert "actual" in str(exc_info.value.errors)
