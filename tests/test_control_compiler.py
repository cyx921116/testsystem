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
