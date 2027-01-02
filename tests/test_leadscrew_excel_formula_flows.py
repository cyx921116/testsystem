"""丝杆补偿原表公式版（含 X/Y 免写阈值 condition 分支）专项测试。"""
from __future__ import annotations

import importlib.util
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import lint_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
import testsystem.executor as executor_module
from testsystem.protocols import CarveraProtocol
from testsystem.utils import calc_expression_error, evaluate_calc, json_dumps, new_id, render_template, utc_now

ROOT = Path(__file__).resolve().parent.parent


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_mod("excel_formula_builder", ROOT / "data" / "build_a1s_leadscrew_excel_formula_flows.py")
PPM_KEYS = {"X": "alpha_steps_per_mm", "Y": "beta_steps_per_mm", "Z": "gamma_steps_per_mm"}
THEORY_T = {"X": 280.0, "Y": 180.0, "Z": 100.0}
THRESHOLD = {"X": 0.03, "Y": 0.02}
COMBOS = [(ax, g) for ax in ("X", "Y", "Z") for g in (False, True)]


def _walk(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk(a.get("actions") or [])


def _all_nodes(steps: list[dict[str, Any]]):
    for node in steps:
        yield node
        if node.get("type") == "condition":
            yield from _all_nodes(node.get("then") or [])
            yield from _all_nodes(node.get("else") or [])


def _test_nodes(steps: list[dict[str, Any]]):
    return [n for n in _all_nodes(steps) if n.get("type") == "test"]


def _excel_writes(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [a["params"] for a in (node.get("cleanup_actions") or []) if a.get("operation") == "write_excel"]


def _ppm_value_expr(ax: str) -> str:
    return "${" + f"{ax}_ppm_new" + "}"


@pytest.mark.parametrize("axis,alarm_guard", COMBOS)
def test_excel_formula_static_structure_and_exported_json(axis: str, alarm_guard: bool) -> None:
    ax = axis.lower()
    flow = builder.build_flow(axis, alarm_guard=alarm_guard)
    db_path = ROOT / "src" / "data" / "testsystem.db"
    compiled = builder.compile_for_db(db_path, flow)
    assert compiled["product_model"] == "05-MA_A1S"
    assert lint_script(compiled) == []

    # dist/ 不入库：本机有导出目录时才核对「导出的 JSON == 当场编译结果」；CI 的干净 checkout 没有 dist/，只跑结构校验
    out_path = builder.DEFAULT_OUT_DIR / f"{compiled['name']}.json"
    assert compiled["name"] == out_path.stem
    if builder.DEFAULT_OUT_DIR.is_dir():
        assert out_path.exists()
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        assert saved == compiled and saved["name"] == out_path.stem

    by_step = {s["id"]: s for s in compiled["steps"] if s.get("type") == "test"}
    pre1 = by_step[f"lead_comp_{ax}_pre1"]
    pre2 = by_step[f"lead_comp_{ax}_pre2"]
    verify = by_step[f"lead_comp_{ax}_verify"]
    nodes = list(_all_nodes(compiled["steps"]))
    tnodes = _test_nodes(compiled["steps"])
    ids = [n["id"] for n in nodes]
    assert len(ids) == len(set(ids))
    for st in tnodes:
        assert st["retries"] == 0 and st["on_fail"] == "stop"
        assert len(st["actions"]) <= 50
        for lp in [a for a in st["actions"] if a["type"] == "foreach"]:
            assert len(lp["actions"]) <= 50

    all_actions = list(_walk([a for st in tnodes for a in (st.get("actions") or []) + (st.get("cleanup_actions") or [])]))
    for a in all_actions:
        if a["type"] == "calc":
            assert len(a["expression"]) <= 500 and calc_expression_error(a["expression"]) is None
        if a["type"] == "assert":
            assert "${" not in str(a.get("message") or "")

    ppm_sets = [a for a in all_actions if a.get("operation") == "config_set" and a["params"].get("key") == PPM_KEYS[axis]]
    assert len(ppm_sets) == 1 and ppm_sets[0]["params"]["value"] == _ppm_value_expr(ax)
    assert not any(str(a.get("variable", "")).startswith("sxy_c") or a.get("variable") == f"{ax}_sl" for a in all_actions)

    pre2_ops = [a.get("operation") for a in _walk(pre2["actions"])]
    assert "config_set" not in pre2_ops and "reset" not in pre2_ops
    assert not any(a.get("operation") == "config_set" for a in pre2.get("cleanup_actions", []))
    ppm_calc = next(a for a in pre2["actions"] if a["type"] == "calc" and a["variable"] == f"{ax}_ppm_new")
    assert ppm_calc["expression"].endswith(", 1)") and "round(" in ppm_calc["expression"]
    for var_name in (f"{ax}_me1", f"{ax}_me2", f"{ax}_me_max"):
        assert any(a["type"] == "calc" and a["variable"] == var_name for a in pre2["actions"])

    if axis in THRESHOLD:
        conds = [s for s in compiled["steps"] if s.get("type") == "condition"]
        assert len(conds) == 1
        cond = conds[0]
        assert "type" not in cond["condition"]
        assert cond["condition"] == {"actual": "${" + f"{ax}_me_max" + "}", "operator": "gte", "expected": THRESHOLD[axis]}
        assert cond["on_fail"] == "stop"
        assert len(cond["then"]) == 1 and len(cond["else"]) == 1
        w_node, s_node = cond["then"][0], cond["else"][0]
        for bn in (w_node, s_node):
            assert bn["type"] == "test" and bn["protocol"] == "carvera"
            assert bn["retries"] == 0 and bn["on_fail"] == "stop" and bn.get("charts", []) == []
        raw_flow_cond = next(s for s in flow["steps"] if s.get("type") == "condition")
        for bn in (raw_flow_cond["then"][0], raw_flow_cond["else"][0]):
            assert bn["retry_ask"] is False and bn["retries"] == 0 and bn["on_fail"] == "stop" and bn["charts"] == []

        w_acts = w_node["actions"]
        w_ppm_sets = [a for a in w_acts if a.get("operation") == "config_set"]
        assert len(w_ppm_sets) == 1 and w_ppm_sets[0]["params"]["key"] == PPM_KEYS[axis]
        assert len([a for a in w_acts if a.get("operation") == "reset"]) == 1
        asserts_w = [a for a in w_acts if a["type"] == "assert"]
        assert len(asserts_w) == 1 and asserts_w[0]["operator"] == "between" and asserts_w[0]["expected"] == [600, 680]

        s_acts = s_node["actions"]
        assert not any(a.get("operation") in ("config_set", "reset") for a in s_acts)
        assert not any(a["type"] == "assert" for a in s_acts)

        w_we = _excel_writes(w_node)[0]
        s_we = _excel_writes(s_node)[0]
        assert w_we["start_row"] == 17 and s_we["start_row"] == 17
        assert w_we["clear_range"] == "A17:F20" and s_we["clear_range"] == "A17:F20"
        assert w_we["title_row"] == 0 and w_we["bold_rows"] == [] and w_we["merges"] == []
        assert "已写入新脉冲并重启回零" in json.dumps(w_we["rows"], ensure_ascii=False)
        assert "误差小于阈值，已跳过写参与重启" in json.dumps(s_we["rows"], ensure_ascii=False)
    else:
        assert not [s for s in nodes if s.get("type") == "condition"]
        w_steps = [s for s in compiled["steps"] if s["id"] == f"lead_comp_{ax}_ppm_write"]
        assert len(w_steps) == 1 and w_steps[0]["type"] == "test"
        assert len([a for a in w_steps[0]["actions"] if a.get("operation") == "config_set"]) == 1
        assert len([a for a in w_steps[0]["actions"] if a.get("operation") == "reset"]) == 1

    if axis == "Y":
        assert [s["id"] for s in compiled["steps"]] == [
            "lead_comp_y_atc_off", "lead_comp_y_pre1", "lead_comp_y_pre2", "lead_comp_y_ppm_condition",
            "lead_comp_y_verify", "lead_comp_y_atc_restore",
        ]
        atc_sets = [a for a in all_actions if a.get("operation") == "config_set" and a["params"].get("key") == "atc.operating_mode"]
        assert len(atc_sets) == 3
        assert verify["cleanup_actions"][-1]["operation"] == "config_set"
        assert verify["cleanup_actions"][-1]["params"]["key"] == "atc.operating_mode"
        assert verify["cleanup_actions"][-1]["params"]["value"] == 1
    else:
        assert "operating_mode" not in json.dumps(compiled, ensure_ascii=False)

    verify_lp_idx = next(i for i, a in enumerate(verify["actions"]) if a["type"] == "foreach")
    assert not [a for a in verify["actions"][verify_lp_idx:] if a["type"] == "assert"]
    assert all("ref_lines" not in ch for st in tnodes for ch in (st.get("charts") or []))

    pre2_we = _excel_writes(pre2)[0]
    ver_we = _excel_writes(verify)[0]
    all_rows = [r for p in (pre2_we, ver_we) for r in p["rows"]]
    assert "公差(mm)" not in json.dumps(all_rows, ensure_ascii=False)
    assert _ppm_value_expr(ax) in json.dumps(pre2_we["rows"], ensure_ascii=False)
    for token in ("b_ppm", "me1", "me2", "me_max"):
        assert token in json.dumps(pre2_we["rows"], ensure_ascii=False)
    assert "${a_ppm}" in json.dumps(ver_we["rows"], ensure_ascii=False)
    if axis in THRESHOLD:
        assert any(THRESHOLD[axis] in row for row in pre2_we["rows"])

    norm = lambda acts: (
        json.dumps(acts, ensure_ascii=False)
        .replace("b1_", "BX_").replace("b2_", "BX_")
        .replace("第1轮", "R").replace("第2轮", "R")
    )
    assert norm(pre1["actions"][:25]) == norm(pre2["actions"][:25])


@pytest.mark.parametrize("axis,l_mean,t_theory,expected", [
    ("X", 280.065, 280.0, 639.9),
    ("Y", 179.042, 180.0, 643.4),
    ("Z", 99.048, 100.0, 646.1),
])
def test_original_excel_formula_reference_values(axis: str, l_mean: float, t_theory: float, expected: float) -> None:
    expr = builder._ppm_formula_expr(axis)
    ax = axis.lower()
    ctx = {"b_ppm": 640.0, f"{ax}_l_mean": l_mean, f"{ax}_t_theory": t_theory}
    got = evaluate_calc(render_template(expr, ctx))
    assert got == expected and round(got, 1) == got and len(f"{got:.1f}".split(".")[1]) == 1

    ctx2 = {"b_ppm": 639.5, f"{ax}_l_mean": t_theory * 0.998, f"{ax}_t_theory": t_theory}
    py_expect = round(639.5 - ((ctx2[f"{ax}_l_mean"] / t_theory) - 1) / (1 / 639.5), 1)
    got2 = evaluate_calc(render_template(expr, ctx2))
    assert got2 == pytest.approx(py_expect, abs=1e-9) and got2 == round(got2, 1)


def _select_max_err_point(axis: str, d1: list[float], e1: list[float], d2: list[float], e2: list[float]) -> tuple[float, float, float]:
    ax = axis.lower()
    ctx: dict[str, Any] = {
        "b_ppm": 640.0, f"b{ax}d1": d1, f"b{ax}e1": e1, f"b{ax}d2": d2, f"b{ax}e2": e2,
        f"{ax}_me1": round(max(abs(v) for v in e1), 4), f"{ax}_me2": round(max(abs(v) for v in e2), 4),
        f"{ax}_me_max": max(round(max(abs(v) for v in e1), 4), round(max(abs(v) for v in e2), 4)),
    }
    for a in builder._max_err_point_actions(axis):
        if a["type"] == "set":
            ctx[a["variable"]] = a["value"]
        elif a["type"] == "foreach":
            for item in render_template(a["items"], ctx):
                ctx[a["variable"]] = item
                for sub in a["actions"]:
                    ctx[sub["variable"]] = evaluate_calc(render_template(sub["expression"], ctx))
        elif a["type"] == "calc":
            ctx[a["variable"]] = evaluate_calc(render_template(a["expression"], ctx))
    l_sel, t_sel = ctx[f"{ax}_l_mean"], ctx[f"{ax}_t_theory"]
    ppm_expr = builder._ppm_formula_expr(axis)
    ppm = evaluate_calc(render_template(ppm_expr, {**ctx, f"{ax}_l_mean": l_sel, f"{ax}_t_theory": t_sel}))
    return l_sel, t_sel, ppm


def test_max_err_point_travel_selection_cases() -> None:
    # 现场 Y 数据：第 1 轮满行程点 gp=179.929、err=+0.071 为两轮最大误差，L 取该点 179.929 而非两轮均值
    pos_y = builder.v2.pre_measured_positions("Y")
    d1 = [float(p) for p in pos_y]
    d2 = [float(p) for p in pos_y]
    e1 = [0.01] * len(pos_y)
    e2 = [0.01] * len(pos_y)
    d1[8], e1[8] = 179.929, 0.071
    d2[8], e2[8] = 179.932, 0.068
    l_sel, t_sel, ppm = _select_max_err_point("Y", d1, e1, d2, e2)
    assert (l_sel, t_sel, ppm) == (179.929, 180.0, 640.3)

    # 非满行程点（pos=60）误差更大时，L 与 T 同时取该点的 gp 与 pos；pos=0 即使 |err| 更大也排除
    e1 = [0.0] * len(pos_y)
    d1 = [float(p) for p in pos_y]
    d2 = [float(p) for p in pos_y]
    e2 = [0.0] * len(pos_y)
    e1[2] = -0.05
    d1[2] = 60.05
    d1[-1], e1[-1] = 0.09, -0.09
    l_sel, t_sel, ppm = _select_max_err_point("Y", d1, e1, d2, e2)
    assert (l_sel, t_sel) == (60.05, 60.0)
    assert ppm == round(640.0 - ((60.05 / 60.0) - 1) / (1 / 640.0), 1)

    # 并列最大 |err| 时取先出现者（第 1 轮优先于第 2 轮，同轮按下标升序）
    d1 = [float(p) for p in pos_y]
    e1 = [0.0] * len(pos_y)
    d2 = [float(p) for p in pos_y]
    e2 = [0.0] * len(pos_y)
    e1[4], d1[4] = 0.05, 100.05
    e2[1], d2[1] = -0.05, 40.05
    l_sel, t_sel, _ = _select_max_err_point("Y", d1, e1, d2, e2)
    assert (l_sel, t_sel) == (100.05, 100.0)


JOG_TARGETS = [
    (-18.0, -25.0, -12.0),
    (-19.0, -24.0, -13.0),
    (-16.0, -23.0, -11.0),
]


def _run_sim(
    tmp_path: Path, monkeypatch, *, axis: str, scale: float, backlash_mm: float, alarm_guard: bool = False,
    flow_builder: Any = None, sn_tag: str = "",
) -> dict[str, Any]:
    fb = flow_builder or builder
    ax = axis.lower()
    ppm_key = PPM_KEYS[axis]
    mi = {"X": 0, "Y": 1, "Z": 2}[axis]

    db_path = tmp_path / "sim.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    cfg["local_export_root"] = str(tmp_path / "exports")
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    flow = fb.build_flow(axis, alarm_guard=alarm_guard)
    compiled = fb.compile_for_db(db_path, flow)
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    boot_ppm = {"ppm": 640.0}
    counters = {"reset": 0}
    config_set_cmds: list[str] = []
    holder: dict[str, Any] = {}

    orig_dev_init = CarveraDeviceSim.__init__

    def dev_init(self, config):
        orig_dev_init(self, config)
        self.config_store.pop(ppm_key, None)

    orig_exec = CarveraProtocol.execute

    def tracked_exec(self, operation, params):
        if operation == "config_set":
            config_set_cmds.append(f"config-set sd {params['key']} {params['value']}")
        if operation == "reset":
            counters["reset"] += 1
        res = orig_exec(self, operation, params)
        if operation == "reset":
            boot_ppm["ppm"] = float(self._io.device.config_store.get(ppm_key, 640))
        return res

    class SimGrating:
        connected = True

        def __init__(self):
            self.ch: dict[str, dict[str, Any]] = {}

        def _st(self, ch: str) -> dict[str, Any]:
            dev = holder["carvera"]._io.device if "carvera" in holder else None
            m0 = float(dev.mpos[ch]) if dev is not None else 0.0
            if ch not in self.ch:
                self.ch[ch] = {"gpos": 0.0, "prev_mpos": m0, "dir": 0, "bl": 0.0}
            return self.ch[ch]

        def _channel_val(self, ch: str) -> float:
            if ch != axis:
                return 888.888
            dev = holder["carvera"]._io.device if "carvera" in holder else None
            st = self._st(ch)
            m = float(dev.mpos[ch]) if dev is not None else st["prev_mpos"]
            dm = m - st["prev_mpos"]
            if abs(dm) > 1e-7:
                sgn = 1 if dm < 0 else -1
                if st["dir"] != 0 and sgn != st["dir"]:
                    st["bl"] = backlash_mm if sgn == -1 else 0.0
                st["gpos"] += (-dm) * scale
                st["dir"] = sgn
                st["prev_mpos"] = m
            return round(st["gpos"] + st["bl"], 5)

        def _status_dict(self) -> dict[str, Any]:
            d: dict[str, Any] = {"状态字": 0, "单位": 0, "直径": 0, "轴数": 3}
            for c in "XYZ":
                d[f"{c}轴小数位"] = 3
                d[f"{c}轴坐标"] = self._channel_val(c)
            return d

        def execute(self, operation: str, params: dict[str, Any]):
            m_clr = re.fullmatch(r"清零([XYZ])轴", operation)
            if m_clr:
                ch = m_clr.group(1)
                dev = holder["carvera"]._io.device
                if ch == axis:
                    self.ch[ch] = {"gpos": 0.0, "prev_mpos": float(dev.mpos[ch]), "dir": 0, "bl": 0.0}
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation in ("读取状态解码", "读取全部坐标（0x41 大端）"):
                return self._status_dict()
            m_rd = re.fullmatch(r"读取([XYZ])轴坐标", operation)
            if m_rd:
                return self._channel_val(m_rd.group(1))
            raise AssertionError(f"unexpected grating op {operation}")

        def close(self): self.connected = False
        def begin_cleanup(self): pass
        def end_cleanup(self): pass
        def set_context(self, ctx): pass

    gr = SimGrating()
    orig_get_protocol = ExecutorClass._protocol

    def fake_protocol_get(self, name, cache, context):
        if name == "sad350":
            cache[name] = gr
            return gr
        proto = orig_get_protocol(self, name, cache, context)
        if isinstance(proto, CarveraProtocol):
            holder["carvera"] = proto
        return proto

    monkeypatch.setattr(CarveraDeviceSim, "__init__", dev_init)
    monkeypatch.setattr(CarveraProtocol, "execute", tracked_exec)
    monkeypatch.setattr(ExecutorClass, "_protocol", fake_protocol_get)
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: time.sleep(min(0.002, s)))
    monkeypatch.setattr(CarveraProtocol, "_sleep", lambda self, s: time.sleep(min(0.002, max(0.0, s))))

    run_id = new_id("run")
    sn = f"EF{sn_tag}{axis}{int(alarm_guard)}"
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, '05-MA_A1S', ?)", (sn, now))
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, '05-MA_A1S', ?, 1, ?, 'ST', 'tester', 'RUNNING', 0, 0, ?)",
            (run_id, sn, script_id, json_dumps(compiled), now),
        )

    executor = ExecutorClass(db)
    runner = threading.Thread(target=lambda: executor._run_safely(run_id), daemon=True)
    runner.start()
    seen = {"confirm": 0, "manual_jog": 0}
    stop_ev = threading.Event()

    def answer_loop():
        handled: set[str] = set()
        while not stop_ev.is_set():
            for item in executor.interaction_states(run_id):
                if item["id"] in handled:
                    continue
                handled.add(item["id"])
                kind = item["kind"]
                if kind == "confirm":
                    seen["confirm"] += 1
                    executor.interaction_response(run_id, item["id"], "confirm", None)
                elif kind == "manual_jog":
                    seen["manual_jog"] += 1
                    stage_target = JOG_TARGETS[min(seen["manual_jog"] - 1, 2)]
                    st_now = executor.manual_jog(run_id, item["id"], "status", {})
                    for ax_name, target in zip("XYZ", stage_target):
                        cur = float(st_now["mpos"]["XYZ".index(ax_name)])
                        if abs(target - cur) > 1e-6:
                            st_now = executor.manual_jog(run_id, item["id"], "move", {
                                "axis": ax_name, "distance": round(target - cur, 4), "feed": 600,
                            })
                    executor.manual_jog(run_id, item["id"], "status", {})
                    executor.interaction_response(run_id, item["id"], "manual_jog", None)
            time.sleep(0.02)

    responder = threading.Thread(target=answer_loop, daemon=True)
    responder.start()
    try:
        runner.join(timeout=180)
        assert not runner.is_alive(), f"{axis}({alarm_guard}) 仿真超时未完成"
    finally:
        stop_ev.set()
        responder.join(timeout=3)

    items = [dict(r) for r in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY rowid", (run_id,))]
    control_rows = [
        {**dict(r), "details": json.loads(r["details_json"])}
        for r in db.all("SELECT node_id, status, details_json FROM control_events WHERE run_id = ? ORDER BY rowid", (run_id,))
    ]
    run_status = db.one("SELECT status FROM test_runs WHERE id = ?", (run_id,))["status"]
    xlsx_path = tmp_path / "exports" / "excel_tables" / "光栅尺数据" / f"{sn}.xlsx"
    return {
        "run_status": run_status, "items": items, "sn": sn, "xlsx": xlsx_path,
        "config_set_cmds": config_set_cmds, "reset_count": counters["reset"],
        "boot_ppm": boot_ppm, "config_store": dict(holder["carvera"]._io.device.config_store),
        "seen": seen, "control_events": control_rows,
    }


def _assert_sim_results(res: dict[str, Any], axis: str, *, written: bool, expected_resets: int | None = None) -> None:
    ppm_key = PPM_KEYS[axis]
    assert res["run_status"] == "PASS", [(i["item_name"], i["status"], i["message"]) for i in res["items"]]
    assert res["items"] and all(i["status"] == "PASS" for i in res["items"])
    if expected_resets is not None:
        assert res["reset_count"] == expected_resets, (res["reset_count"], res["config_set_cmds"])

    ppm_cmds = [c for c in res["config_set_cmds"] if c.startswith(f"config-set sd {ppm_key} ")]
    assert len(ppm_cmds) == (1 if written else 0), ppm_cmds

    wb = openpyxl.load_workbook(res["xlsx"], data_only=True)
    ws1 = wb[f"{axis}校准前第1轮"]
    ws2 = wb[f"{axis}校准前第2轮"]
    wsv = wb[f"{axis}校准后ISO校验"]
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            assert "公差(mm)" not in row

    pos_row = [ws1.cell(2, c).value for c in range(2, ws1.max_column + 1) if ws1.cell(2, c).value is not None]
    gp_rows = {1: [ws1.cell(3, 2 + i).value for i in range(len(pos_row))],
               2: [ws2.cell(3, 2 + i).value for i in range(len(pos_row))]}
    err_rows = {1: [ws1.cell(4, 2 + i).value for i in range(len(pos_row))],
                2: [ws2.cell(4, 2 + i).value for i in range(len(pos_row))]}
    cands = [(abs(float(err_rows[r][i])), float(pos_row[i]), float(gp_rows[r][i]))
             for r in (1, 2) for i in range(len(pos_row)) if float(pos_row[i]) > 0]
    best = max(cands, key=lambda c: c[0])
    l_sel, t_theory = round(best[2], 4), best[1]
    expected_ppm = round(640.0 - ((l_sel / t_theory) - 1) / (1 / 640.0), 1)
    assert round(float(expected_ppm), 1) == expected_ppm

    assert ws2.cell(10, 2).value == 640.0
    assert ws2.cell(12, 2).value == pytest.approx(l_sel, abs=1e-6)
    assert ws2.cell(12, 4).value == pytest.approx(t_theory, abs=1e-6)
    assert ws2.cell(14, 2).value == pytest.approx(expected_ppm, abs=1e-6)
    me_max_cell = ws2.cell(16, 2).value
    assert isinstance(me_max_cell, (int, float))
    if axis in THRESHOLD:
        assert ws2.cell(16, 4).value == THRESHOLD[axis]
        assert (me_max_cell >= THRESHOLD[axis]) == written, (me_max_cell, THRESHOLD[axis], written)

    v_me, v_mb = wsv.cell(8, 2).value, wsv.cell(8, 4).value
    assert isinstance(v_me, (int, float)) and isinstance(v_mb, (int, float))
    assert wsv.cell(10, 2).value == 640.0 and wsv.cell(10, 3).value == pytest.approx(expected_ppm, abs=1e-6)

    if written:
        val_str = ppm_cmds[0].rsplit(" ", 1)[-1]
        assert re.fullmatch(r"\d+\.\d", val_str), f"写入参数未严格保留 1 位小数：{val_str}"
        written_ppm = float(val_str)
        assert written_ppm == expected_ppm
        assert res["config_store"][ppm_key] == val_str
        assert ws2.cell(17, 2).value == "已写入新脉冲并重启回零"
        assert ws2.cell(18, 2).value == pytest.approx(written_ppm, abs=1e-6)
        assert wsv.cell(11, 2).value == pytest.approx(written_ppm, abs=1e-6)
    else:
        assert ppm_key not in res["config_store"]
        assert ws2.cell(17, 2).value == "误差小于阈值，已跳过写参与重启"
        assert ws2.cell(18, 2).value == 640.0
        assert wsv.cell(11, 2).value == 640.0

    cond_events = [e for e in res["control_events"] if e["node_id"].endswith("_ppm_condition")]
    if axis in THRESHOLD:
        assert len(cond_events) == 1
        expected_branch = "then" if written else "else"
        assert cond_events[0]["details"]["branch"] == expected_branch
        assert cond_events[0]["details"]["branch_success"] is True
    else:
        assert cond_events == []


def test_x_sim_write_one_decimal_and_no_final_judgement(tmp_path: Path, monkeypatch) -> None:
    res = _run_sim(tmp_path, monkeypatch, axis="X", scale=1.000232142857, backlash_mm=0.05)
    _assert_sim_results(res, "X", written=True, expected_resets=1)
    assert res["config_store"]["alpha_steps_per_mm"] == "639.7"
    wsv = openpyxl.load_workbook(res["xlsx"], data_only=True)["X校准后ISO校验"]
    assert wsv.cell(8, 2).value > 0.02


def test_x_alarm_guard_sim_writes_and_records(tmp_path: Path, monkeypatch) -> None:
    res = _run_sim(tmp_path / "xa", monkeypatch, axis="X", scale=1.0005, backlash_mm=0.05, alarm_guard=True)
    _assert_sim_results(res, "X", written=True, expected_resets=1)


def test_y_sim_atc_flow_write_and_restore(tmp_path: Path, monkeypatch) -> None:
    res = _run_sim(tmp_path / "y", monkeypatch, axis="Y", scale=0.9946777778, backlash_mm=0.03)
    _assert_sim_results(res, "Y", written=True, expected_resets=2)
    atc_cmds = [c for c in res["config_set_cmds"] if c.startswith("config-set sd atc.operating_mode ")]
    assert len(atc_cmds) == 3 and atc_cmds[0].endswith(" 0") and atc_cmds[-1].endswith(" 1")
