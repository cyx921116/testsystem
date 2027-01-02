"""QTC X/Y/Z 原表公式版丝杆补偿流程专项测试（三轴均不写刀架屏蔽参数，X/Y 支持免写跳过）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_mod(name: str, path: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


qtc_builder = _load_mod("qtc_excel_builder", ROOT / "data" / "build_a1s_qtc_leadscrew_excel_formula_flows.py")
ef_tests = _load_mod("a1s_ef_tests_for_reuse", ROOT / "tests" / "test_leadscrew_excel_formula_flows.py")

PPM_KEYS = {"X": "alpha_steps_per_mm", "Y": "beta_steps_per_mm", "Z": "gamma_steps_per_mm"}
COMBOS = [(ax, g) for ax in ("X", "Y", "Z") for g in (False, True)]


@pytest.mark.parametrize("axis,alarm_guard", COMBOS)
def test_qtc_static_structure_naming_and_no_toolrack_param(axis: str, alarm_guard: bool) -> None:
    ax = axis.lower()
    flow = qtc_builder.build_flow(axis, alarm_guard=alarm_guard)
    compiled = qtc_builder.compile_for_db(ROOT / "src" / "data" / "testsystem.db", flow)
    assert compiled["product_model"] == "05-MA_A1S"
    assert compiled["name"].startswith(f"Makera A1S QTC机型{axis}轴丝杆误差补偿（")
    assert qtc_builder.DEFAULT_OUT_DIR == ef_tests.builder.DEFAULT_OUT_DIR

    # dist/ 不入库：本机有导出目录时才核对「导出的 JSON == 当场编译结果」；CI 的干净 checkout 没有 dist/，只跑结构校验
    out_path = qtc_builder.DEFAULT_OUT_DIR / f"{compiled['name']}.json"
    assert compiled["name"] == out_path.stem
    if qtc_builder.DEFAULT_OUT_DIR.is_dir():
        assert out_path.exists()
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        assert saved == compiled and saved["name"] == out_path.stem

    from testsystem.compiler import lint_script
    assert lint_script(compiled) == []

    stage_id = f"lead_comp_{ax}_ppm_condition" if axis in ("X", "Y") else f"lead_comp_{ax}_ppm_write"
    assert [s["id"] for s in compiled["steps"]] == [
        f"lead_comp_{ax}_pre1", f"lead_comp_{ax}_pre2", stage_id, f"lead_comp_{ax}_verify",
    ]

    nodes = list(ef_tests._all_nodes(compiled["steps"]))
    tnodes = [n for n in nodes if n.get("type") == "test"]
    ids = [n["id"] for n in nodes]
    assert len(ids) == len(set(ids))
    for st in tnodes:
        assert st["on_fail"] == "stop" and st["retries"] == 0 and len(st["actions"]) <= 50
        for lp in [a for a in st["actions"] if a["type"] == "foreach"]:
            assert len(lp["actions"]) <= 50

    all_steps_acts = [a for st in tnodes for a in (st.get("actions") or []) + (st.get("cleanup_actions") or [])]
    all_actions = list(ef_tests._walk(all_steps_acts))
    config_sets = [a for a in all_actions if a.get("operation") == "config_set"]
    assert [a["params"]["key"] for a in config_sets] == [PPM_KEYS[axis]]
    assert config_sets[0]["params"]["value"] == "${" + f"{ax}_ppm_new" + "}"

    dumped = json.dumps(compiled, ensure_ascii=False)
    assert "atc.operating_mode" not in dumped and "operating_mode" not in dumped
    assert not [n for n in nodes if "atc" in n["id"]]

    pre2 = next(s for s in tnodes if s["id"] == f"lead_comp_{ax}_pre2")
    assert not any(a.get("operation") in ("config_set", "reset") for a in pre2["actions"])

    if axis in ("X", "Y"):
        cond = next(s for s in compiled["steps"] if s.get("type") == "condition")
        assert "type" not in cond["condition"]
        threshold = 0.03 if axis == "X" else 0.02
        assert cond["condition"] == {"actual": "${" + f"{ax}_me_max" + "}", "operator": "gte", "expected": threshold}
        write_node, skip_node = cond["then"][0], cond["else"][0]
        assert write_node["type"] == "test" and skip_node["type"] == "test"
        assert len([a for a in write_node["actions"] if a.get("operation") == "config_set" and a["params"]["key"] == PPM_KEYS[axis]]) == 1
        assert len([a for a in write_node["actions"] if a.get("operation") == "reset"]) == 1
        assert not any(a.get("operation") in ("config_set", "reset") for a in skip_node["actions"])
    else:
        assert not [n for n in nodes if n.get("type") == "condition"]
        w_node = next(s for s in compiled["steps"] if s["id"] == stage_id)
        assert len([a for a in w_node["actions"] if a.get("operation") == "config_set"]) == 1
        assert len([a for a in w_node["actions"] if a.get("operation") == "reset"]) == 1

    verify = next(s for s in compiled["steps"] if s["id"] == f"lead_comp_{ax}_verify")
    verify_lp_idx = next(i for i, a in enumerate(verify["actions"]) if a["type"] == "foreach")
    assert not [a for a in verify["actions"][verify_lp_idx:] if a["type"] == "assert"]
    assert all("ref_lines" not in ch for st in tnodes for ch in (st.get("charts") or []))


def _assert_qtc_no_atc_written(res: dict[str, Any]) -> None:
    assert not [c for c in res["config_set_cmds"] if "atc.operating_mode" in c]


def test_qtc_x_sim_skip_threshold_no_write_no_reset_a_ppm_unchanged(tmp_path: Path, monkeypatch) -> None:
    res = ef_tests._run_sim(tmp_path, monkeypatch, axis="X", scale=1.0, backlash_mm=0.01, flow_builder=qtc_builder, sn_tag="QSKX")
    ef_tests._assert_sim_results(res, "X", written=False, expected_resets=0)
    assert res["boot_ppm"]["ppm"] == 640.0 and res["config_set_cmds"] == []
    _assert_qtc_no_atc_written(res)


def test_qtc_y_sim_skip_threshold_no_write_no_reset(tmp_path: Path, monkeypatch) -> None:
    res = ef_tests._run_sim(tmp_path / "ysk", monkeypatch, axis="Y", scale=1.0, backlash_mm=0.015, flow_builder=qtc_builder, sn_tag="QSKY")
    ef_tests._assert_sim_results(res, "Y", written=False, expected_resets=0)
    assert res["config_set_cmds"] == []
    _assert_qtc_no_atc_written(res)


def test_qtc_x_sim_write_one_decimal_and_no_toolrack_param(tmp_path: Path, monkeypatch) -> None:
    import openpyxl
    res = ef_tests._run_sim(tmp_path / "xw", monkeypatch, axis="X", scale=1.000232142857, backlash_mm=0.05, flow_builder=qtc_builder, sn_tag="QWX")
    ef_tests._assert_sim_results(res, "X", written=True, expected_resets=1)
    assert res["config_store"]["alpha_steps_per_mm"] == "639.7"
    assert res["config_set_cmds"] == ["config-set sd alpha_steps_per_mm 639.7"]
    _assert_qtc_no_atc_written(res)
    wsv = openpyxl.load_workbook(res["xlsx"], data_only=True)["X校准后ISO校验"]
    assert wsv.cell(8, 2).value > 0.02 and wsv.cell(11, 2).value == 639.7


def test_qtc_y_sim_write_one_decimal_and_no_toolrack_param(tmp_path: Path, monkeypatch) -> None:
    res = ef_tests._run_sim(tmp_path / "yw", monkeypatch, axis="Y", scale=0.9946777778, backlash_mm=0.03, flow_builder=qtc_builder, sn_tag="QWY")
    ef_tests._assert_sim_results(res, "Y", written=True, expected_resets=1)
    assert res["config_store"]["beta_steps_per_mm"] == "643.4"
    assert len(res["config_set_cmds"]) == 1
    assert len(res["items"]) == 4 and all(i["status"] == "PASS" for i in res["items"])
    _assert_qtc_no_atc_written(res)


def test_qtc_z_sim_always_writes_expected_formula_value(tmp_path: Path, monkeypatch) -> None:
    res = ef_tests._run_sim(tmp_path / "zw", monkeypatch, axis="Z", scale=0.99048, backlash_mm=0.02, flow_builder=qtc_builder, sn_tag="QWZ")
    ef_tests._assert_sim_results(res, "Z", written=True, expected_resets=1)
    assert res["config_store"]["gamma_steps_per_mm"] == "646.1"
    _assert_qtc_no_atc_written(res)
