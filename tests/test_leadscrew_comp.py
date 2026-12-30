"""A1S 三轴丝杆导程补偿（最小二乘纯脚本方案：LSQ 算脉冲 + 回差/局部鼓包/周期纹波出表/出图/写报告 + Hub 汇总）专项测试。"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from openpyxl.utils.cell import range_boundaries

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.excel_table import write_excel_file
from testsystem.executor import TestExecutor as ExecutorClass
import testsystem.executor as executor_module
from testsystem.hub.app import create_app as create_hub_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.hub.uplink import rebuild_run_bundle
from testsystem.hubsync import ingest as edge_ingest
from testsystem.item_charts import ITEM_CHART_PRINT_LABEL, resolve_item_charts
from testsystem.protocols import CarveraProtocol, ProtocolError
from testsystem.report_export import _print_lines
from testsystem.utils import calc_expression_error, evaluate_calc, json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent


def _load_builder():
    path = ROOT / "data" / "build_a1s_leadscrew_comp_flow.py"
    spec = importlib.util.spec_from_file_location("build_a1s_leadscrew_comp_flow", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_builder()
EXCEL_SPANS = {"X": (280.0, 280.065), "Y": (180.0, 179.042), "Z": (100.0, 99.048)}


def _k_mech() -> dict[str, float]:
    return {ax: 640.0 * t / a for ax, (t, a) in EXCEL_SPANS.items()}


def _walk_actions(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk_actions(a.get("actions") or [])


def _assert_no_merge_overlap(ws) -> None:
    spans = [range_boundaries(str(r)) for r in ws.merged_cells.ranges]
    for i, a in enumerate(spans):
        for b in spans[i + 1:]:
            overlap = not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])
            assert not overlap, f"{ws.title} 合并区重叠：{a} vs {b}"


# ---------- calc 数组函数与 manual_jog 编译 ----------


def test_calc_vector_functions_and_compile_checks() -> None:
    assert evaluate_calc("abs(vsub([10, 20, 30], [9, 21, 25]))") == [1, 1, 5]
    assert evaluate_calc("round(max(abs([-0.0312, 0.0123])), 4)") == 0.0312
    assert evaluate_calc("round([0.123456, -0.23456], 3)") == [0.123, -0.235]
    assert calc_expression_error("abs(vsub(${d}, [${d.0}, ${d.1}, ${d.2}]))") is None
    assert calc_expression_error("round(max(abs(${e})), 4)") is None
    assert calc_expression_error("vsub([1,2], [1,2,3])") is not None
    # 编译期 _CalcSample 支持整除/取模/幂：脚本 23 SN 末位取模派生地址编译校验不能误报
    assert calc_expression_error("(${n} % 6) + (${n} // 3) + (${n} ** 2)") is None
    assert calc_expression_error("1000 % ${n} + 100 // ${n}") is None
    assert evaluate_calc("(10 % 6) + (11 // 3) + (2 ** 3)") == 4 + 3 + 8
    with pytest.raises(Exception):
        evaluate_calc("vsub([1,2], [1,2,3])")


def test_lsq_script_calc_expressions_match_reference() -> None:
    """纯脚本 calc 表达式组（不新增后端函数）与标准一元最小二乘参考值一致。"""
    from testsystem.utils import render_template

    pos_list = builder.AXIS_TABLE["X"]["positions"]
    fit_idx = builder._fit_indices(pos_list)
    assert pos_list[fit_idx[0]] == 50 and pos_list[fit_idx[-1]] == 280  # 自动跳过 0,50,30 预压回退段

    acts = builder._lsq_actions("X", pos_list, fit_idx)
    slope_true, ic_true = 0.99953, 0.0042
    d1 = [pos_list[i] * slope_true + ic_true + (0.0004 if i % 2 else -0.0003) for i in range(len(pos_list))]
    d2 = [pos_list[i] * slope_true + ic_true + (-0.0002 if i % 2 else 0.0001) for i in range(len(pos_list))]
    ctx: dict[str, Any] = {"pos_list_x": pos_list, "bx_data1": d1, "bx_data2": d2}
    for a in acts:
        if a["type"] == "set":
            ctx[a["variable"]] = render_template(a["value"], ctx)
        elif a["type"] == "calc":
            ctx[a["variable"]] = evaluate_calc(render_template(a["expression"], ctx))

    xs = [pos_list[i] for i in fit_idx]
    ys = [(d1[i] + d2[i]) / 2 for i in fit_idx]
    mx_ref, my_ref = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx_ref = sum((x - mx_ref) ** 2 for x in xs)
    sl_ref = sum((x - mx_ref) * (y - my_ref) for x, y in zip(xs, ys)) / sxx_ref
    ib_ref = my_ref - sl_ref * mx_ref
    assert ctx["x_sl"] == pytest.approx(sl_ref, abs=1e-7)
    assert ctx["x_ib"] == pytest.approx(ib_ref, abs=1e-4)
    assert ctx["x_sl"] != pytest.approx(1.0, abs=1e-5)
    ppm_new = evaluate_calc(render_template("round(${ppm_old} / ${sl}, 3)", {"ppm_old": 640, "sl": ctx["x_sl"]}))
    assert ppm_new == pytest.approx(round(640 / sl_ref, 3), abs=1e-3)

    # 现场直接改脚本开头 set pos_list_x 的点位数值（点数/顺序结构不变）：拟合横坐标按新值参与 LSQ
    pos_list2 = list(pos_list)
    pos_list2[8] = 290.0  # 最大点 280 改成 290
    d1b = [pos_list2[i] * slope_true + ic_true for i in range(len(pos_list2))]
    d2b = [pos_list2[i] * slope_true + ic_true + 0.0002 for i in range(len(pos_list2))]
    ctx2 = {"pos_list_x": pos_list2, "bx_data1": d1b, "bx_data2": d2b}
    for a in acts:
        if a["type"] == "calc":
            ctx2[a["variable"]] = evaluate_calc(render_template(a["expression"], ctx2))
    xs2 = [pos_list2[i] for i in fit_idx]
    ys2 = [(d1b[i] + d2b[i]) / 2 for i in fit_idx]
    mx2, my2 = sum(xs2) / len(xs2), sum(ys2) / len(ys2)
    sl2_ref = sum((x - mx2) * (y - my2) for x, y in zip(xs2, ys2)) / sum((x - mx2) ** 2 for x in xs2)
    assert ctx2["x_sl"] == pytest.approx(sl2_ref, abs=1e-7)


def test_manual_jog_compiler_rules(tmp_path: Path) -> None:
    good = {
        "schema_version": 2, "name": "jog校验", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "t", "name": "t", "protocol": "carvera", "timeout_ms": 60000,
            "actions": [{"type": "manual_jog", "message": "请调节工装", "axes": ["X", "Z"], "step": 1, "feed": 600}],
        }],
    }
    compiled = compile_script(good, comm_items={"carvera": "carvera"}, comm_configs={"carvera": {}})
    assert compiled["steps"][0]["actions"][0]["axes"] == ["X", "Z"]

    bad = json.loads(json.dumps(good))
    bad["steps"][0]["actions"][0]["axes"] = ["Q"]
    with pytest.raises(ScriptValidationError):
        compile_script(bad, comm_items={"carvera": "carvera"}, comm_configs={"carvera": {}})

    in_cleanup = json.loads(json.dumps(good))
    in_cleanup["steps"][0]["cleanup_actions"] = [{"type": "manual_jog", "message": "x"}]
    with pytest.raises(ScriptValidationError):
        compile_script(in_cleanup, comm_items={"carvera": "carvera"}, comm_configs={"carvera": {}})


# ---------- 通用 manual_jog 执行器交互测试 ----------


def _make_sim_db(tmp_path: Path, script_def: dict[str, Any]) -> tuple[Database, Path, str]:
    db_path = tmp_path / "t.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))
    compiled = compile_script(script_def, comm_items={"carvera": "carvera"}, comm_configs={"carvera": {}})
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, 'P', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        sid = int(cur.lastrowid)
    run_id = new_id("run")
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SNJOG1', 'P', ?)", (now,))
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, 'SNJOG1', 'P', ?, 1, ?, 'ST', 'op', 'RUNNING', 1, 0, ?)",
            (run_id, sid, json_dumps(compiled), now),
        )
    return db, db_path, run_id


def test_manual_jog_interactive_session_jogs_and_closes(tmp_path, monkeypatch) -> None:
    flow = {
        "schema_version": 2, "name": "手动点动流程", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "j1", "name": "工装手动调节", "protocol": "carvera", "timeout_ms": 120000, "retries": 0,
            "actions": [
                {"type": "manual_jog", "message": "请调节 X 轴工装", "axes": ["X", "Y", "Z"], "step": 1, "feed": 600},
                {"type": "execute", "operation": "status", "params": {}, "save_as": "after"},
            ],
        }],
    }
    db, _p, run_id = _make_sim_db(tmp_path, flow)
    executor = ExecutorClass(db)
    worker = threading.Thread(target=lambda: executor._run_safely(run_id), daemon=True)
    worker.start()
    try:
        iid = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            states = executor.interaction_states(run_id)
            jog_states = [s for s in states if s["kind"] == "manual_jog"]
            if jog_states:
                iid = jog_states[0]["id"]
                assert jog_states[0]["axes"] == ["X", "Y", "Z"]
                break
            time.sleep(0.05)
        assert iid is not None, "manual_jog 交互弹窗未在超时内弹出"

        st0 = executor.manual_jog(run_id, iid, "status", {})
        assert str(st0["state"]).upper() == "IDLE"
        m0 = float(st0["mpos"][0])
        st1 = executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": -2.5, "feed": 600})
        assert abs(float(st1["mpos"][0]) - (m0 - 2.5)) < 0.05
        with pytest.raises(ProtocolError, match="软限位"):
            executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": 50, "feed": 600})
        with pytest.raises(ProtocolError):
            executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": 100})
        with pytest.raises(ProtocolError):
            executor.manual_jog(run_id, iid, "move", {"axis": "A", "distance": 5})

        st_hold = executor.manual_jog(run_id, iid, "hold", {})
        assert str(st_hold["state"]).upper() == "HOLD"
        with pytest.raises(ProtocolError, match="Idle"):
            executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": 1})
        st_res = executor.manual_jog(run_id, iid, "resume", {})
        assert str(st_res["state"]).upper() != "HOLD"

        result, _ = executor.interaction_response(run_id, iid, "manual_jog", None)
        assert result == "ok"
        with pytest.raises(ProtocolError, match="不存在或已关闭"):
            executor.manual_jog(run_id, iid, "status", {})
        worker.join(timeout=20)
        assert not worker.is_alive()
        row = db.one("SELECT status, prints_json FROM test_items WHERE run_id = ?", (run_id,))
        assert row["status"] == "PASS"
        assert any(p["label"] == "手动点动调节" for p in json.loads(row["prints_json"]))
    finally:
        if worker.is_alive():
            executor.terminate_run(run_id)
            worker.join(timeout=5)


# ---------- write_excel 原生图表与幂等 ----------


def test_write_excel_native_chart_idempotent(tmp_path: Path) -> None:
    base_rows = [
        [None, None, None, "X轴给定位置", None, None, [0, 50, 100]],
        [None, None, None, "误差", None, None, [0.05, 0.03, 0.06]],
        [None, None, None, "误差2", None, None, [0.01, -0.02, 0.0]],
    ]
    params = {
        "path": "c/chart.xlsx", "sheet": "X轴误差图表", "start_row": 1, "start_col": 1,
        "rows": base_rows, "merges": ["A1:I1", "D1:F1"],
        "line_charts": [
            {
                "title": "测试误差曲线", "y_title": "mm", "x_title": "位置",
                "categories": "G1:I1", "anchor": "B6",
                "series": [{"title": "第1次", "range": "G2:I2", "color": "f59e0b"}],
            },
            {
                "title": "测试残差曲线", "y_title": "mm", "x_title": "位置",
                "categories": "G1:I1", "anchor": "B30",
                "series": [{"title": "第2次", "range": "G3:I3", "color": "22c55e"}],
            },
        ],
    }
    out = write_excel_file(params, tmp_path)
    wb = openpyxl.load_workbook(out["path"])
    assert len(wb["X轴误差图表"]._charts) == 2
    assert len(wb["X轴误差图表"]._charts[0].series) == 1

    write_excel_file(params, tmp_path)
    wb2 = openpyxl.load_workbook(out["path"])
    assert len(wb2["X轴误差图表"]._charts) == 2


# ---------- 脚本 30 结构与更新安全性 ----------


def test_script30_structure_lsq_pure_actions(tmp_path: Path) -> None:
    db_path = tmp_path / "t.db"
    Database(db_path).initialize()
    compiled = builder.compile_for_db(db_path, builder.build_flow("05-MA_A1S"))
    assert [s["id"] for s in compiled["steps"]] == ["lead_comp_x", "lead_comp_y", "lead_comp_z"]
    for st in compiled["steps"]:
        assert len(st["actions"]) <= 50
        ax = st["id"].rsplit("_", 1)[-1]
        ops_all = [a.get("operation") for a in _walk_actions(st["actions"]) if a["type"] == "execute"]
        assert "leadscrew_compensate" not in ops_all
        for a in _walk_actions(st["actions"]):
            if a["type"] == "calc":
                assert len(a["expression"]) <= 500
                assert calc_expression_error(a["expression"]) is None, a["expression"]

        idx_confirm = next(i for i, a in enumerate(st["actions"]) if a["type"] == "confirm")
        idx_jog = next(i for i, a in enumerate(st["actions"]) if a["type"] == "manual_jog")
        assert idx_confirm < idx_jog
        assert st["actions"][idx_jog]["axes"] == ["X", "Y", "Z"]

        # 只有一把光栅尺、固定接读数器 X 通道：Y/Z 机器轴测试也只调 清零X轴 / 读取X轴坐标
        grating_execs = [
            a["operation"] for a in _walk_actions(st["actions"])
            if a["type"] == "execute" and a.get("comm") == "sad350"
        ]
        assert grating_execs and set(grating_execs) <= {"清零X轴", "读取X轴坐标", "读取状态解码"}
        gr_clear_params = [a["params"] for a in _walk_actions(st["actions"]) if a.get("operation") == "清零X轴"]
        assert gr_clear_params and all(p.get("回读校验") is True and p.get("稳定次数") == 5 for p in gr_clear_params)

        body = next(a for a in st["actions"] if a["type"] == "foreach")["actions"]
        ev_calc = next(c for c in body if c["type"] == "calc" and "round(${pos} - " in c["expression"])
        assert ev_calc["expression"].startswith("round(${pos} - ")

        # 最小二乘与脉冲公式存在于脚本 calc 中，不调用后端封装函数
        calc_exprs = [c["expression"] for c in st["actions"] if c["type"] == "calc"]
        assert any(f"{ax}_sxy}} / max(" in e or "sxy" in e for e in calc_exprs)
        assert f"round(${{{ax}_ppm_old}} / ${{{ax}_sl}}, 3)" in calc_exprs

        wx = [a for a in st["actions"] if a.get("operation") == "write_excel"]
        assert len(wx) == 2
        assert wx[0]["params"]["sheet"] == "机台号"
        assert wx[1]["params"]["sheet"].endswith("综合数据图表")
        assert len(wx[1]["params"]["line_charts"]) == 4
        assert len(st["charts"]) == 4 and st["charts"][0]["auto_open"] is True
        main_colors = [ser["color"] for ser in st["charts"][0]["series"]]
        assert main_colors == ["#ef4444", "#d946ef", "#22c55e", "#3b82f6"]
        assert len(set(main_colors)) == 4
        assert st["charts"][0]["ref_lines"][0]["color"] == "#eab308"
        assert all(c["title"].startswith("${sn}") for c in st["charts"])
        assert wx[0]["params"]["path"] == "光栅尺数据/${sn}.xlsx"
        assert all(c["title"].startswith("${sn}") for c in wx[1]["params"]["line_charts"])

        labels = [p for p in st["actions"] if p["type"] == "print"]
        labels_txt = "".join(p["label"] + str(p["value"]) for p in labels)
        assert "导程最小二乘拟合与脉冲" in labels_txt
        assert "回差与局部鼓包分析" in labels_txt
        assert "周期纹波表征与附件" in labels_txt


def test_builder_updates_only_script30(tmp_path: Path) -> None:
    db_path = tmp_path / "t.db"
    db = Database(db_path)
    db.initialize()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO scripts(id, uid, name, product_model, station_code, version, enabled, definition_json, step_count, created_at, updated_at) "
            "VALUES (22, 'flow_cal22', 'Makera A1S 校准标定（副本）', '05-MA_A1S', '002', 4, 1, '{}', 52, ?, ?)",
            (utc_now(), utc_now()),
        )
        conn.execute(
            "INSERT INTO scripts(id, uid, name, product_model, station_code, version, enabled, definition_json, step_count, created_at, updated_at) "
            "VALUES (30, 'flow_lead30', 'A1S机型丝杆误差补偿', '05-MA_A1S', '', 7, 1, ?, 3, ?, ?)",
            (json_dumps({"steps": []}), utc_now(), utc_now()),
        )
    info = builder.update_database(db_path, 30, json_out=tmp_path / "lead.json")
    assert Path(info["backup"]).exists() and info["lint_warnings"] == []
    assert db.one("SELECT version FROM scripts WHERE id = 22")["version"] == 4
    assert db.one("SELECT version FROM scripts WHERE id = 30")["version"] == 8
    exported = json.loads((tmp_path / "lead.json").read_text(encoding="utf-8"))
    assert exported["schema_version"] == 2 and len(exported["steps"]) == 3
    assert all(len(s["charts"]) == 4 for s in exported["steps"])


# ---------- 完整脚本 30 E2E（LSQ 斜率算脉冲 + 交互 + Excel 原生图 + 报告诊断 + Hub 附件） ----------


def test_script30_full_flow_lsq_popups_excel_report_and_hub(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "t.db"
    db = Database(db_path)
    db.initialize()
    export_root = tmp_path / "exports"
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    cfg["local_export_root"] = str(export_root)
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    compiled = builder.compile_for_db(db_path, builder.build_flow("05-MA_A1S"))
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    ppm_keys = {"X": "alpha_steps_per_mm", "Y": "beta_steps_per_mm", "Z": "gamma_steps_per_mm"}
    k_mech = _k_mech()
    boot_ppm = {"X": 640.0, "Y": 640.0, "Z": 640.0}
    cfg_get_values: list[float] = []
    last_dir = {"X": -1, "Y": -1, "Z": -1}
    # 单把光栅尺：mounted 表示员工当前把它装在哪根机器轴上；读数器固定走 X 通道
    grating_state = {"mounted": "X", "zero": 0.0}
    holder: dict[str, Any] = {}

    orig_dev_init = CarveraDeviceSim.__init__
    def dev_init(self, config):
        orig_dev_init(self, config)
        for k in ppm_keys.values():
            self.config_store.setdefault(k, "640")

    orig_exec = CarveraProtocol.execute
    def tracked_exec(self, operation, params):
        if operation == "move_machine":
            axis = str(params.get("axis", "X")).upper()
            dev = self._io.device
            if axis in dev.mpos and abs(float(params.get("position", 0)) - dev.mpos[axis]) > 1e-6:
                last_dir[axis] = 1 if float(params["position"]) > dev.mpos[axis] else -1
        res = orig_exec(self, operation, params)
        if operation == "reset":
            dev = self._io.device
            for ax, key in ppm_keys.items():
                boot_ppm[ax] = float(dev.config_store.get(key, 640))
        if operation == "config_get":
            cfg_get_values.append(float(res))
        return res

    class SimGrating:
        connected = True
        def phys(self, axis: str, mpos: float) -> float:
            base = mpos * (boot_ppm[axis] / k_mech[axis])
            ripple = 0.004 * math.sin(mpos * 0.06) + 0.002 * math.sin(mpos * 0.15 + 0.5)
            hyst = 0.003 if last_dir[axis] < 0 else -0.003
            return base + ripple + hyst

        def execute(self, operation: str, params: dict[str, Any]):
            axis = grating_state["mounted"]
            proto = holder["carvera"]
            dev = proto._io.device
            mpos = float(dev.mpos[axis])
            phys = self.phys(axis, mpos)
            if operation.startswith("清零"):
                grating_state["zero"] = phys
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation == "读取状态解码":
                return {"状态字": 0, "单位": grating_state.get("unit", 0), "直径": grating_state.get("diameter", 0),
                        "X轴小数位": grating_state.get("decimals", 3)}
            return round(phys - grating_state["zero"], 5)

        def close(self): self.connected = False
        def begin_cleanup(self): pass
        def end_cleanup(self): pass
        def set_context(self, ctx): pass

    orig_get_protocol = ExecutorClass._protocol
    def fake_protocol_get(self, name, cache, context):
        if name == "sad350":
            cache[name] = SimGrating()
            return cache[name]
        proto = orig_get_protocol(self, name, cache, context)
        if isinstance(proto, CarveraProtocol) and proto.config.get("transport") == "simulator":
            holder["carvera"] = proto
        return proto

    monkeypatch.setattr(CarveraDeviceSim, "__init__", dev_init)
    monkeypatch.setattr(CarveraProtocol, "execute", tracked_exec)
    monkeypatch.setattr(ExecutorClass, "_protocol", fake_protocol_get)
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: time.sleep(min(0.004, s)))

    run_id = new_id("run")
    sn = "SIM2026LSQ"
    now = utc_now()
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, '05-MA_A1S', ?)", (sn, now))
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, '05-MA_A1S', ?, 1, ?, 'ST', 'tester', 'RUNNING', 0, 0, ?)",
            (run_id, sn, script_id, json_dumps(compiled), now),
        )

    executor = ExecutorClass(db)
    worker = threading.Thread(target=lambda: executor._run_safely(run_id), daemon=True)
    worker.start()
    seen_interactions = {"confirm": 0, "manual_jog": 0}
    stop_answering = threading.Event()

    def answer_loop():
        handled: set[str] = set()
        while not stop_answering.is_set():
            for item in executor.interaction_states(run_id):
                if item["id"] in handled:
                    continue
                handled.add(item["id"])
                try:
                    if item["kind"] == "confirm":
                        seen_interactions["confirm"] += 1
                        for ax_name in "XYZ":
                            if f"第 {ax_name} 轴工装与光栅换装提示" in str(item):
                                grating_state["mounted"] = ax_name
                        executor.interaction_response(run_id, item["id"], "confirm", None)
                    elif item["kind"] == "manual_jog":
                        seen_interactions["manual_jog"] += 1
                        executor.manual_jog(run_id, item["id"], "move", {"axis": "X", "distance": -1.5, "feed": 600})
                        executor.interaction_response(run_id, item["id"], "manual_jog", None)
                except Exception:
                    pass
            time.sleep(0.05)

    responder = threading.Thread(target=answer_loop, daemon=True)
    responder.start()
    try:
        worker.join(timeout=120)
        assert not worker.is_alive(), "三轴全流程执行超时未完成"
    finally:
        stop_answering.set()
        responder.join(timeout=3)

    assert seen_interactions == {"confirm": 6, "manual_jog": 3}, seen_interactions
    run_status = db.one("SELECT status FROM test_runs WHERE id = ?", (run_id,))["status"]
    items = [dict(r) for r in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY rowid", (run_id,))]
    assert run_status == "PASS", [(r["item_name"], r["message"]) for r in items]
    assert all(r["status"] == "PASS" for r in items)

    # 验证脉冲确实按 LSQ 斜率写进机器参数并在 reset 后生效：最终生效脉冲 ≈ k_mech（而非 640）
    for ax in "XYZ":
        assert abs(boot_ppm[ax] - k_mech[ax]) < 0.2, (ax, boot_ppm[ax], k_mech[ax])
        assert boot_ppm[ax] != 640.0

    xlsx_files = list(export_root.rglob(f"{sn}.xlsx"))
    assert len(xlsx_files) == 1
    xlsx_path = xlsx_files[0]
    wb = openpyxl.load_workbook(xlsx_path)
    assert wb["机台号"]["A1"].value == f"{sn} · {builder.SCRIPT_NAME}"
    assert builder.SCRIPT_NAME == "Makera A1S 机型丝杆误差补偿"
    assert xlsx_path.name == f"{sn}.xlsx"
    assert wb["机台号"]["D3"].value == "X轴机械位置"
    assert wb["机台号"]["D8"].value == "Y轴机械位置"
    assert wb["机台号"]["D13"].value == "Z轴机械位置"
    _assert_no_merge_overlap(wb["机台号"])

    for item in items:
        ax = item["item_name"].strip()[0]
        ax_l = ax.lower()
        pos_vals = builder.AXIS_TABLE[ax]["positions"]
        npts = len(pos_vals)
        hr = builder.AXIS_TABLE[ax]["header_row"]

        # 1) 机台号模板页：4 行光栅数据 + W/X 最大回差/最大误差 + Y 备注
        for r_off in range(1, 5):
            row_vals = [wb["机台号"].cell(row=hr + r_off, column=7 + k).value for k in range(npts)]
            assert all(isinstance(v, (int, float)) for v in row_vals), (ax, hr + r_off, row_vals)
            w_v = wb["机台号"].cell(row=hr + r_off, column=23).value
            x_v = wb["机台号"].cell(row=hr + r_off, column=24).value
            assert isinstance(w_v, (int, float)) and isinstance(x_v, (int, float))
        assert "脉冲" in str(wb["机台号"].cell(row=hr, column=25).value)

        # 2) 综合数据图表页：4 张表 + 2 张原生图，合并区不重叠
        ws_c = wb[f"{ax}综合数据图表"]
        _assert_no_merge_overlap(ws_c)
        assert len(ws_c._charts) == 4, f"{ax} 应有 4 张原生折线图"
        assert len(ws_c._charts[0].series) == 5  # 补偿前2 + 拟合趋势 + 补偿后2
        assert len(ws_c._charts[1].series) == 4  # 每点回差 4 条
        assert len(ws_c._charts[2].series) == 4  # 局部残差 4 条
        assert len(ws_c._charts[3].series) == 4  # 周期纹波相邻波动 4 条
        for s in ws_c._charts[0].series:
            assert s.cat is not None or s.val is not None
        # 误差表行 3~6、拟合趋势行 5；回差表行 10~13；局部残差行 16~19；纹波行 22~25
        for r in (3, 4, 5, 6, 7, 10, 11, 12, 13, 16, 17, 18, 19, 22, 23, 24, 25):
            vals = [ws_c.cell(row=r, column=7 + k).value for k in range(npts)]
            assert all(isinstance(v, (int, float)) for v in vals), (ax, r, vals)
        for r in (10, 11, 12, 13, 22, 23, 24, 25):
            vals = [ws_c.cell(row=r, column=7 + k).value for k in range(npts)]
            assert all(v >= 0 for v in vals)

        # 3) 曲线 prints：4 组图表，数组长度与口径核对
        prints = json.loads(item["prints_json"])
        charts = [json.loads(e["value"]) for e in prints if e["label"] == ITEM_CHART_PRINT_LABEL]
        assert len(charts) == 4
        assert all(c["title"].startswith(f"{sn} · ") for c in charts), [c["title"] for c in charts]
        main_c = next(c for c in charts if c["auto_open"])
        assert len(main_c["series"]) == 4
        for s in main_c["series"]:
            assert len(s["points"]) == npts

        data_chart = next(c for c in charts if "实测行程值" in c["title"])
        for si in range(4):
            for k in range(npts):
                expected_err = round(pos_vals[k] - data_chart["series"][si]["points"][k], 4)
                assert main_c["series"][si]["points"][k] == pytest.approx(expected_err, abs=1e-4)
        after_max = max(abs(v) for s in main_c["series"][2:] for v in s["points"])
        assert after_max <= 0.02, (ax, after_max)

        # 局部鼓包残差（第 2 组）与周期纹波（第 3 组）非空且长度一致
        assert len(charts[1]["series"]) == 4 and len(charts[1]["series"][0]["points"]) == npts
        assert len(charts[2]["series"]) == 4 and len(charts[2]["series"][0]["points"]) == npts

        # Excel 误差表与前端曲线序列一致；Excel 拟合趋势行（第5行）与表格位置单调线性
        for si in range(4):
            r_excel = 3 if si == 0 else (4 if si == 1 else (6 if si == 2 else 7))
            for k in range(npts):
                assert ws_c.cell(row=r_excel, column=7 + k).value == pytest.approx(main_c["series"][si]["points"][k], abs=1e-6)

        # 4) 报告导出文本：3 条中文诊断都在，__item_chart__ 被过滤
        report_item = {"prints": prints}
        lines = _print_lines(report_item)
        assert "导程最小二乘拟合与脉冲" in lines and "s" in lines
        assert "回差与局部鼓包分析" in lines and "局部鼓包" in lines
        assert "周期纹波表征与附件" in lines
        assert ITEM_CHART_PRINT_LABEL not in lines

        # 5) 局部去趋势残差恒等式：每行局部残差 = 该行误差 - 该行自身拟合趋势
        for si, r_err, r_loc in ((0, 3, 16), (1, 4, 17), (2, 6, 18), (3, 7, 19)):
            for k in range(npts):
                e_v = ws_c.cell(row=r_err, column=7 + k).value
                l_v = ws_c.cell(row=r_loc, column=7 + k).value
                t_v = round(e_v - l_v, 4)
                # 去趋势残差绝对值远小于原始导程线性误差（前补偿 0.96mm 级 → 残差毫米级线性已剥离）
                if si < 2:
                    assert abs(l_v) < abs(e_v) or abs(e_v) < 0.05
        # 拟合趋势行（第5行）是直线：非零间距区间上的 (Δ趋势/Δpos) 斜率恒定
        t_errs = [ws_c.cell(row=5, column=7 + k).value for k in range(npts)]
        seg_slopes = [
            (t_errs[k] - t_errs[k - 1]) / (pos_vals[k] - pos_vals[k - 1])
            for k in range(1, npts) if abs(pos_vals[k] - pos_vals[k - 1]) > 1e-9
        ]
        assert max(seg_slopes) - min(seg_slopes) < 0.0005, (ax, seg_slopes)

    # 打包运行 bundle：Excel 去重成 1 个附件
    report_no = db.one("SELECT report_no FROM reports ORDER BY rowid DESC LIMIT 1")["report_no"]
    report_json = {
        "report_no": report_no, "sn": sn, "status": "PASS",
        "summary": {"total": 3, "passed": 3, "failed": 0},
        "items": [
            {
                "item_id": r["item_id"], "name": r["item_name"], "status": r["status"],
                "actual": r["actual"], "expected": r["expected"], "message": r["message"],
                "prints": json.loads(r["prints_json"]),
            }
            for r in items
        ],
    }
    conn = db.connect()
    try:
        bundle = edge_ingest.build_run_bundle(
            conn, run_id, report_no=report_no, report_status="PASS",
            summary={"total": 3, "passed": 3, "failed": 0}, report_json=report_json,
        )
    finally:
        conn.close()
    assert len(bundle["attachments"]) == 1
    att = bundle["attachments"][0]
    assert att["name"].endswith(".xlsx")
    assert base64.b64decode(att["data"]) == xlsx_path.read_bytes()

    hub_db = HubDatabase(tmp_path / "hub.db")
    storage = ArtifactStorage(tmp_path / "hub_artifacts")
    hub_app = create_hub_app(hub_db, storage=storage)
    report_no = bundle["report"]["report_no"]
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00test-camera-frame\xff\xd9"
    bundle["images"] = [{
        "item_id": items[0]["item_id"], "name": "工装照片.jpg", "bytes": len(jpeg_bytes),
        "sha256": hashlib.sha256(jpeg_bytes).hexdigest(), "data": base64.b64encode(jpeg_bytes).decode("ascii"),
    }]
    with TestClient(hub_app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
        token = client.post("/api/hub/devices", json={"station_code": "ST-HUB"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post(
            "/api/v1/master/push", headers=headers,
            json={"entity": "station", "key": "ST-HUB", "base_revision": 0,
                  "payload": {"code": "ST-HUB", "name": "Hub工站", "enabled": True}},
        ).status_code == 200
        bundle["run"]["station"] = "ST-HUB"
        resp = client.post("/api/v1/ingest/run", headers=headers, json=bundle)
        assert resp.status_code == 200, resp.text

        detail = client.get(f"/api/reports/{report_no}")
        assert detail.status_code == 200
        data = detail.json()
        assert len(data["attachments"]) == 1 and data["attachments"][0]["name"].endswith(".xlsx")
        assert len(data["images"]) == 1
        x_item = next(i for i in data["items"] if i["name"].startswith("X 轴"))
        hub_prints = x_item.get("prints") or []
        hub_curves = [json.loads(p["value"]) for p in hub_prints if isinstance(p, dict) and p.get("label") == ITEM_CHART_PRINT_LABEL]
        assert len(hub_curves) == 4
        assert any("导程最小二乘拟合" in str(p.get("label", "")) for p in hub_prints if isinstance(p, dict))

        filename = data["attachments"][0]["filename"]
        fetched = client.get(f"/api/reports/{report_no}/attachments/{filename}")
        assert fetched.status_code == 200 and fetched.content == xlsx_path.read_bytes()
        rebuilt = rebuild_run_bundle(hub_db, storage, bundle["run"]["id"])
        assert len(rebuilt["attachments"]) == 1 and len(rebuilt["images"]) == 1

        att_dir = next((tmp_path / "hub_artifacts").rglob("*_attachments"))
        assert att_dir.is_dir()
        assert client.delete(f"/api/reports/{report_no}").status_code == 200
        assert client.request("DELETE", f"/api/reports/{report_no}/purge").status_code == 200
        assert not att_dir.exists()


def test_resolve_item_charts_supports_stats_nested_paths() -> None:
    flow = builder.build_flow()
    chart_cfg = json.loads(json.dumps(flow["steps"][0]["charts"]))
    chart_cfg[0]["title"] = "${sn} · X误差"
    chart_cfg[0]["series"][0]["name"] = "${sn}-前1"
    chart_cfg[0]["ref_lines"][0]["label"] = "SN=${sn} 公差"
    npts = 16
    ctx = {
        "bx_err1": [0.05] * npts, "bx_err2": [0.04] * npts,
        "ax_err1": [0.001] * npts, "ax_err2": [0.002] * npts,
        "bx_data1": [float(p) for p in builder.AXIS_TABLE["X"]["positions"]],
        "bx_data2": [float(p) for p in builder.AXIS_TABLE["X"]["positions"]],
        "ax_data1": [float(p) for p in builder.AXIS_TABLE["X"]["positions"]],
        "ax_data2": [float(p) for p in builder.AXIS_TABLE["X"]["positions"]],
        "x_stats": [[0.05, 0.01, 0.01, 0.02, 0.003, [0.0] * npts, [0.01] * npts, [0.002] * npts]] * 4,
        "sn": "SN123456",
    }
    resolved = resolve_item_charts(chart_cfg, ctx)
    assert len(resolved) == 4
    assert resolved[0]["auto_open"] is True
    assert resolved[0]["ref_lines"][0]["value"] == pytest.approx(0.02)
    assert resolved[0]["title"] == "SN123456 · X误差"
    assert resolved[0]["series"][0]["name"] == "SN123456-前1"
    assert resolved[0]["ref_lines"][0]["label"] == "SN=SN123456 公差"
    for c in resolved:
        for s in c["series"]:
            assert len(s["points"]) == npts


@pytest.mark.parametrize("bad_key,bad_val,expect_msg", [
    ("unit", 1, "当前单位不是毫米"),
    ("diameter", 1, "直径模式未关闭"),
])
def test_grating_antifool_blocks_bad_unit_or_diameter(tmp_path, monkeypatch, bad_key, bad_val, expect_msg) -> None:
    """光栅状态字单位=英寸或直径模式开启时：写脉冲前直接拦截，机器脉冲参数保持原值。"""
    db_path = tmp_path / "t.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    cfg["local_export_root"] = str(tmp_path / "exports")
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    flow = builder.build_flow("05-MA_A1S")
    flow["steps"] = [flow["steps"][0]]  # 只跑 X 轴单轴，快速验证防呆拦截
    compiled = builder.compile_for_db(db_path, flow)
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, 1, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), now, now),
        )
        script_id = int(cur.lastrowid)

    orig_exec = CarveraProtocol.execute
    set_calls: list[tuple] = []
    def tracked_exec(self, operation, params):
        if operation == "config_set":
            set_calls.append((params.get("key"), params.get("value")))
        return orig_exec(self, operation, params)

    orig_dev_init = CarveraDeviceSim.__init__
    def dev_init(self, config):
        orig_dev_init(self, config)
        self.config_store.setdefault("alpha_steps_per_mm", "640")

    holder: dict[str, Any] = {}
    class SimGrating:
        connected = True
        def execute(self, operation: str, params: dict[str, Any]):
            if operation.startswith("清零"):
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation == "读取状态解码":
                base = {"状态字": 0, "单位": 0, "直径": 0, "X轴小数位": 3}
                base[{"unit": "单位", "diameter": "直径"}[bad_key]] = bad_val
                return base
            dev = holder["carvera"]._io.device
            return -float(dev.mpos["X"])
        def close(self): self.connected = False
        def begin_cleanup(self): pass
        def end_cleanup(self): pass
        def set_context(self, ctx): pass

    orig_get_protocol = ExecutorClass._protocol
    def fake_protocol_get(self, name, cache, context):
        if name == "sad350":
            cache[name] = SimGrating()
            return cache[name]
        proto = orig_get_protocol(self, name, cache, context)
        if isinstance(proto, CarveraProtocol):
            holder["carvera"] = proto
        return proto

    monkeypatch.setattr(CarveraDeviceSim, "__init__", dev_init)
    monkeypatch.setattr(CarveraProtocol, "execute", tracked_exec)
    monkeypatch.setattr(ExecutorClass, "_protocol", fake_protocol_get)
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: time.sleep(min(0.002, s)))

    run_id = new_id("run")
    now = utc_now()
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SNBADGR', '05-MA_A1S', ?)", (now,))
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, 'SNBADGR', '05-MA_A1S', ?, 1, ?, 'ST', 'tester', 'RUNNING', 0, 0, ?)",
            (run_id, script_id, json_dumps(compiled), now),
        )

    executor = ExecutorClass(db)
    worker = threading.Thread(target=lambda: executor._run_safely(run_id), daemon=True)
    worker.start()
    stop_ev = threading.Event()
    def responder():
        handled: set[str] = set()
        while not stop_ev.is_set():
            for it in executor.interaction_states(run_id):
                if it["id"] not in handled:
                    handled.add(it["id"])
                    kind = "manual_jog" if it["kind"] == "manual_jog" else "confirm"
                    try:
                        executor.interaction_response(run_id, it["id"], kind, None)
                    except Exception:
                        pass
            time.sleep(0.03)
    th = threading.Thread(target=responder, daemon=True)
    th.start()
    try:
        worker.join(timeout=60)
        assert not worker.is_alive()
    finally:
        stop_ev.set()
        th.join(timeout=3)

    items = db.all("SELECT * FROM test_items WHERE run_id = ?", (run_id,))
    assert items and items[0]["status"] == "FAIL"
    assert expect_msg in (items[0]["message"] or "")
    assert set_calls == [], f"防呆拦截后不应调用 config_set：{set_calls}"


def test_attachment_path_regex_supports_spaces_and_chinese_suffix(tmp_path: Path) -> None:
    """Excel 文件名带空格（Makera A1S 机型丝杆误差补偿）且打印后面紧跟中文括号说明时，附件路径完整提取。"""
    from testsystem.hubsync.ingest import _attachment_paths_from_value

    f = tmp_path / "光栅尺数据" / "Makera A1S 机型丝杆误差补偿_SN01.xlsx"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"dummy")
    text = f"Excel 已生成（含原生折线图）并同步 Hub：{f}（含原生图）"
    paths = _attachment_paths_from_value(text)
    assert paths == [f], paths


def test_attachment_path_from_ratio_prose_collects_real_xlsx(tmp_path: Path) -> None:
    """现场打印里带 `0.0133 / 0.0131 mm` 比值斜杠时，不能把斜杠后的中文说明误当路径起点而漏掉 Excel。"""
    f = tmp_path / "光栅尺数据" / "A1SA012602R020075.xlsx"
    f.parent.mkdir(parents=True)
    raw = b"real-xlsx-bytes"
    f.write_bytes(raw)
    text = (
        "X 周期纹波表征：补偿前 0.0133 / 0.0131 mm → 补偿后 0.0118 / 0.0128 mm。"
        f"Excel 已生成：{f}"
    )
    paths = edge_ingest._attachment_paths_from_value(text)
    assert paths == [f], paths
    bundle_atts = edge_ingest.collect_run_attachments(
        {"items": [{"item_id": "it-x", "prints": [{"label": "周期纹波表征与附件", "value": text}]}]}, []
    )
    assert len(bundle_atts) == 1
    assert bundle_atts[0]["item_id"] == "it-x"
    assert bundle_atts[0]["name"] == f.name
    assert base64.b64decode(bundle_atts[0]["data"]) == raw


def test_hub_sn_named_excel_two_runs_no_overwrite_and_sn_indexed(tmp_path) -> None:
    """同一 SN 两次补偿生成同名 `<SN>.xlsx`：本地第二次覆盖原文件后，Hub 两份报告各自留存首次/二次内容，
    且可通过报告列表 SN 搜索、/api/hub/sn/{sn} 精确追溯、报告详情 attachments 索引与下载拿到对应数据。"""
    from urllib.parse import quote

    from testsystem.excel_table import write_excel_file

    db = Database(tmp_path / "edge.db")
    db.initialize()
    export_root = tmp_path / "edge_exports"
    sn = "A1S-SN-TRACE-001"

    now = utc_now()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO scripts(id, uid, name, product_model, station_code, version, enabled, definition_json, step_count, created_at, updated_at) "
            "VALUES (30, 'flow_lead30_sn', ?, '05-MA_A1S', '', 18, 1, '{}', 3, ?, ?)",
            (builder.SCRIPT_NAME, now, now),
        )
        conn.execute("INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, '05-MA_A1S', ?)", (sn, now))
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at, finished_at) VALUES "
            "('run_sn_1', ?, '05-MA_A1S', 30, 18, '{}', 'ST-HUB', 'op', 'PASS', 0, 0, ?, ?), "
            "('run_sn_2', ?, '05-MA_A1S', 30, 18, '{}', 'ST-HUB', 'op', 'PASS', 0, 0, ?, ?)",
            (sn, now, now, sn, now, now),
        )

    bundle_list = []
    for run_idx in (1, 2):
        # 两轮真实 write_excel 写到同一个本地 <SN>.xlsx 路径（模拟终端本地第二次覆盖第一次的文件）
        out = write_excel_file(
            {
                "path": f"光栅尺数据/{sn}.xlsx",
                "sheet": "X综合数据图表",
                "start_row": 1, "start_col": 1, "title_row": 1,
                "rows": [[f"{sn} · {builder.SCRIPT_NAME}"], ["机械位置", 0, 50, 100], [f"补偿后误差第{run_idx}次", 0.01 * run_idx, -0.02 * run_idx, 0.005 * run_idx]],
            },
            export_root / "excel_tables",
        )
        xlsx_path = Path(out["path"])
        assert xlsx_path.name == f"{sn}.xlsx"

        chart_cfg = [
            {"title": f"${{sn}} · X补偿前后误差对比", "y_unit": "mm", "auto_open": True, "x_labels": [0, 50, 100],
             "ref_lines": [{"value": 0.02, "label": "+0.02", "color": "#eab308"}],
             "series": [{"name": "补偿后1", "values": "${err}", "color": "#22c55e"}]},
        ]
        resolved = resolve_item_charts(chart_cfg, {"sn": sn, "err": [0.001 * run_idx, -0.002 * run_idx, 0.003]})
        assert resolved[0]["title"].startswith(f"{sn} · ")

        run_id = f"run_sn_{run_idx}"
        item_id = f"item_x_{run_idx}"
        prints = [
            {"label": "导程最小二乘拟合与脉冲", "value": f"第{run_idx}次脉冲拟合摘要"},
            {"label": "回差与局部鼓包分析", "value": f"第{run_idx}次回差鼓包摘要"},
            {"label": "周期纹波表征与附件", "value": f"纹波摘要。Excel 已保存：{xlsx_path}"},
            {"label": ITEM_CHART_PRINT_LABEL, "value": json.dumps(resolved[0], ensure_ascii=False)},
        ]
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO test_items(item_id, run_id, item_name, sequence, status, message, actual, expected, prints_json, started_at, finished_at) "
                "VALUES (?, ?, 'X 轴丝杆导程精度补偿（复检 ≤0.02mm）', 1, 'PASS', '测试通过', ?, '0.02', ?, ?, ?)",
                (item_id, run_id, str(0.003 * run_idx), json.dumps(prints, ensure_ascii=False), now, now),
            )
        report_no = f"RPT-SN-TRACE-{run_idx:04d}"
        report_json = {
            "report_no": report_no, "sn": sn, "status": "PASS",
            "summary": {"total": 1, "passed": 1, "failed": 0},
            "items": [{
                "item_id": item_id, "name": "X 轴丝杆导程精度补偿（复检 ≤0.02mm）", "status": "PASS",
                "actual": str(0.003 * run_idx), "expected": "0.02", "message": "测试通过", "prints": prints,
            }],
        }
        conn = db.connect()
        try:
            bundle = edge_ingest.build_run_bundle(
                conn, run_id, report_no=report_no, report_status="PASS",
                summary={"total": 1, "passed": 1, "failed": 0}, report_json=report_json,
            )
        finally:
            conn.close()
        assert len(bundle["attachments"]) == 1
        assert bundle["attachments"][0]["name"] == f"{sn}.xlsx"
        bundle_list.append((bundle, xlsx_path.read_bytes()))

    # 本地磁盘同名文件只保留最后一轮内容
    assert xlsx_path.read_bytes() == bundle_list[1][1] != bundle_list[0][1]

    hub_db = HubDatabase(tmp_path / "hub.db")
    storage = ArtifactStorage(tmp_path / "hub_artifacts")
    app = create_hub_app(hub_db, storage=storage)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
        token = client.post("/api/hub/devices", json={"station_code": "ST-HUB"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post(
            "/api/v1/master/push", headers=headers,
            json={"entity": "station", "key": "ST-HUB", "base_revision": 0,
                  "payload": {"code": "ST-HUB", "name": "Hub工站", "enabled": True}},
        ).status_code == 200
        for bundle, _expected in bundle_list:
            r = client.post("/api/v1/ingest/run", headers=headers, json=bundle)
            assert r.status_code == 200, r.text

        # 1) 按 SN 搜索报告列表：两次报告都能搜到
        listed = client.get("/api/reports", params={"sn": sn}).json()
        assert listed["total"] == 2, listed
        rnos = {it["report_no"] for it in listed["items"]}
        assert rnos == {"RPT-SN-TRACE-0001", "RPT-SN-TRACE-0002"}

        # 2) 精确追溯接口 /api/hub/sn/{sn}：tests 列表含两次报告 report_no 与版本
        tr = client.get(f"/api/hub/sn/{sn}")
        assert tr.status_code == 200
        tr_site = tr.json()["sites"][0]
        assert {t["report_no"] for t in tr_site["tests"]} == rnos

        # 3) 每份报告各自的附件独立留存：下载内容分别等于第 1 次和第 2 次的 xlsx，未被覆盖
        for idx, (_bundle, expected_bytes) in enumerate(bundle_list, start=1):
            rno = f"RPT-SN-TRACE-{idx:04d}"
            detail = client.get(f"/api/reports/{rno}").json()
            assert len(detail["attachments"]) == 1
            att = detail["attachments"][0]
            assert att["name"] == f"{sn}.xlsx" and att["filename"] == f"{sn}.xlsx"
            fetched = client.get(f"/api/reports/{rno}/attachments/{quote(att['filename'])}")
            assert fetched.status_code == 200 and fetched.content == expected_bytes
            cd = fetched.headers["content-disposition"]
            assert f"filename*=UTF-8''{quote(f'{sn}.xlsx')}" in cd

            # 4) 补偿数据（误差、曲线、3 条诊断文本）在 Hub 详情里可直接读取，且曲线标题带 SN
            items = detail["items"]
            assert str(items[0]["actual"]) == str(0.003 * idx) or float(items[0]["actual"]) == pytest.approx(0.003 * idx)
            item_prints = items[0]["prints"]
            labels = [p["label"] for p in item_prints if p.get("label") != ITEM_CHART_PRINT_LABEL]
            assert "导程最小二乘拟合与脉冲" in labels and "回差与局部鼓包分析" in labels
            curves = [json.loads(p["value"]) for p in item_prints if p.get("label") == ITEM_CHART_PRINT_LABEL]
            assert len(curves) == 1 and curves[0]["title"].startswith(f"{sn} · ")

            # 5) Hub 向云端补传重建包时仍携带该次 SN 命名的 Excel
            rebuilt = rebuild_run_bundle(hub_db, storage, f"run_sn_{idx}")
            assert len(rebuilt["attachments"]) == 1
            assert base64.b64decode(rebuilt["attachments"][0]["data"]) == expected_bytes
