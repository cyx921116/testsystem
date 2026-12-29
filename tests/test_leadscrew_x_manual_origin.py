"""X 轴丝杆补偿「操作员起点版（补偿前后双员工手动调试）」JSON 与 manual_jog 光栅清零按钮专项测试。"""
from __future__ import annotations

import importlib.util
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
import testsystem.executor as executor_module
from testsystem.item_charts import ITEM_CHART_PRINT_LABEL
from testsystem.protocols import CarveraProtocol, ProtocolError
from testsystem.utils import calc_expression_error, json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_mod("x_manual_origin_builder", ROOT / "data" / "build_a1s_x_leadscrew_manual_origin_flow.py")
base_builder = builder.base
POSITIONS = list(base_builder.AXIS_TABLE["X"]["positions"])


def _walk(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk(a.get("actions") or [])


def test_x_manual_origin_json_structure_and_compiler(tmp_path: Path) -> None:
    db_path = tmp_path / "t.db"
    Database(db_path).initialize()
    flow = builder.build_flow("05-MA_A1S")
    compiled = builder.compile_for_db(db_path, flow)
    assert [s["id"] for s in compiled["steps"]] == ["lead_comp_x_pre", "lead_comp_x_after"]
    pre, after = compiled["steps"]
    assert len(pre["actions"]) == 48 and len(after["actions"]) == 39
    assert pre["on_fail"] == "stop" and pre.get("charts", []) == []
    assert len(after["charts"]) == 4 and after["charts"][0]["auto_open"] is True

    for st in compiled["steps"]:
        for a in _walk(st["actions"]):
            if a["type"] == "calc":
                assert len(a["expression"]) <= 500
                assert calc_expression_error(a["expression"]) is None, a["expression"]
            if a["type"] == "assert":
                assert "${" not in str(a.get("message") or ""), a["message"]
        loops = [a for a in st["actions"] if a["type"] == "foreach"][:2]
        assert len(loops) == 2
        for lp in loops:
            assert lp["index_var"] == "p_idx"
            ops = [a.get("operation") for a in lp["actions"] if a["type"] == "execute"]
            assert "move_machine" in ops and "wait_motion" in ops
            assert ops.index("wait_motion") > ops.index("move_machine")
            sleeps = [a for a in lp["actions"] if a["type"] == "sleep"]
            assert len(sleeps) == 4 and sleeps[0]["duration_ms"] == 2000  # 2s 到位静置 + 3 次 60ms 采样间隔
            assert all(s["duration_ms"] == 60 for s in sleeps[1:])
            assert len(sleeps) == 4 and len([a for a in lp["actions"] if a.get("operation") == "读取X轴坐标"]) == 4
            wm = next(a for a in lp["actions"] if a.get("operation") == "wait_motion")
            assert wm["params"]["settle_ms"] == 500
            spans = [a for a in lp["actions"] if a["type"] == "assert" and a["expected"] == [0, 0.05]]
            assert len(spans) == 1  # 4 次采样极差防噪声污染断言

    # 补偿前与补偿后的前 28 个员工调试动作：类型与设备操作顺序完全一致（含 4 次去极值基准采样）
    setup_b = pre["actions"][2:30]
    setup_a = after["actions"][:28]
    sig_b = [(a["type"], a.get("operation")) for a in setup_b]
    sig_a = [(a["type"], a.get("operation")) for a in setup_a]
    assert sig_b == sig_a and len(setup_b) == 28
    for s_setup in (setup_b, setup_a):
        ops = [a.get("operation") for a in s_setup if a["type"] == "execute"]
        assert "config_get" not in ops and "raw" in ops
    for s_setup in (setup_b, setup_a):
        mjs = [a for a in s_setup if a["type"] == "manual_jog"]
        assert len(mjs) == 1 and mjs[0]["grating_comm"] == "sad350"
        assert mjs[0]["axes"] == ["X", "Y", "Z"]
        asserts = [a for a in s_setup if a["type"] == "assert"]
        assert len(asserts) == 8  # 调试前 3 项 + 关窗后 3 项状态字校验 + 2 项软限位

    # 光栅协议限制：脚本从不自动清零光栅；补偿前 home 只在写参 reset 之后；补偿后不再 home/config_set
    for st in compiled["steps"]:
        ops_sad = [a["operation"] for a in _walk(st["actions"]) if a["type"] == "execute" and a.get("comm") == "sad350"]
        assert "清零X轴" not in ops_sad
    pre_ops = [a.get("operation") for a in pre["actions"] if a["type"] == "execute"]
    assert pre_ops.index("config_set") < pre_ops.index("reset") < pre_ops.index("home")
    # 拆工装确认框必须严格卡在 config_set 写参之后、reset 重启 MCU 之前
    idx_set = next(i for i, a in enumerate(pre["actions"]) if a.get("operation") == "config_set")
    idx_reset = next(i for i, a in enumerate(pre["actions"]) if a.get("operation") == "reset")
    idx_home = next(i for i, a in enumerate(pre["actions"]) if a.get("operation") == "home")
    detach_confirms = [
        i for i in range(idx_set + 1, idx_reset)
        if pre["actions"][i]["type"] == "confirm" and "拆下" in pre["actions"][i]["message"]
    ]
    assert len(detach_confirms) == 1
    assert idx_set < detach_confirms[0] < idx_reset < idx_home
    assert "重新安装" in after["actions"][0]["message"]
    after_ops = [a.get("operation") for a in after["actions"] if a["type"] == "execute"]
    assert "home" not in after_ops and "reset" not in after_ops and "config_set" not in after_ops

    # 补偿后循环引用补偿后自己的起点与 g0，而不是补偿前变量
    after_loop1 = next(a for a in after["actions"] if a["type"] == "foreach")
    assert after_loop1["actions"][0]["expression"] == "${a_start_pos} + ${x_direction} * ${pos}"
    gm_calc = next(a for a in after_loop1["actions"] if a.get("variable") == "ax_gm1")
    gp_calc = next(a for a in after_loop1["actions"] if a.get("variable") == "ax_gp1")
    assert "max(" in gm_calc["expression"] and "min(" in gm_calc["expression"]
    assert "${a_g0}" in gp_calc["expression"] and "${ax_gm1}" in gp_calc["expression"]

    out_path = ROOT / "data" / f"{builder.SCRIPT_NAME}.json"
    assert out_path.exists()
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert isinstance(saved.get("steps"), list) and len(saved["steps"]) == 2

    bad = json.loads(json.dumps(flow))
    bad["steps"][1]["actions"][7]["grating_comm"] = "不存在的通讯项"
    with pytest.raises(ScriptValidationError):
        builder.compile_for_db(db_path, bad)


def test_origin_lsq_and_trimmed_mean_formulas_on_real_data() -> None:
    """把 DEBUG-MY8H84H9 的真实补偿前数据代入 JSON 内 calc 公式：必须算出过原点 s0=0.99989372、脉冲 639.909。"""
    from testsystem.utils import evaluate_calc, render_template

    b1 = [0, 49.977, 30, 49.977, 99.963, 149.96, 199.98, 249.979, 279.989, 279.989, 249.996, 199.996, 149.978, 99.979, 49.996, 0.001]
    b2 = [0.001, 49.979, 30.005, 49.979, 99.967, 149.96, 199.98, 249.98, 279.988, 279.988, 249.997, 199.999, 149.978, 99.98, 49.997, 0.003]
    pre = builder.build_pre_step()
    wanted = {"x_yf", "x_sxx", "x_sxy0", "x_sl", "x_mean_off", "x_ppm_new", "x_pred_max"}
    ctx: dict[str, Any] = {"pos_list_x": POSITIONS, "bx_data1": b1, "bx_data2": b2, "b_ppm": 639.841}
    for a in pre["actions"]:
        if a["type"] == "calc" and a["variable"] in wanted:
            ctx[a["variable"]] = evaluate_calc(render_template(a["expression"], ctx))
    assert ctx["x_sl"] == pytest.approx(0.99989372, abs=1e-8)
    assert ctx["x_ppm_new"] == 639.909
    assert ctx["x_pred_max"] == pytest.approx(0.0244, abs=1e-4)
    assert ctx["x_mean_off"] == pytest.approx(-0.0249, abs=1e-4)

    # 4 次采样去极值均值：混入一个 +5mm 尖刺时，均值不被尖刺拉偏（极差防呆会同时超 0.05mm 拦截）
    loop1 = next(a for a in pre["actions"] if a["type"] == "foreach")["actions"]
    spike_ctx: dict[str, Any] = {"gx1": 10.001, "gx2": 10.002, "gx3": 10.0015, "gx4": 15.0, "b_g0": 0.0}
    for a in loop1:
        if a["type"] == "calc" and a["variable"] in ("bx_gm1", "bx_sp1", "bx_gp1"):
            spike_ctx[a["variable"]] = evaluate_calc(render_template(a["expression"], spike_ctx))
    assert spike_ctx["bx_gp1"] == pytest.approx(10.00175, abs=1e-4)
    assert spike_ctx["bx_sp1"] == pytest.approx(4.999, abs=1e-4)


def test_manual_jog_grating_clear_command_and_guards() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Machine:
        def __init__(self):
            self.state = "Idle"
            self.mpos = [-20.0, -10.0, -5.0, 0.0]

        def execute(self, op: str, params: dict[str, Any]):
            assert op == "status"
            return {"state": self.state, "mpos": list(self.mpos)}

    class Grating:
        val = 12.345

        def execute(self, op: str, params: dict[str, Any]):
            calls.append((op, dict(params)))
            if op == "清零X轴":
                assert params["回读校验"] is True
                Grating.val = 0.0
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            assert op == "读取X轴坐标"
            return Grating.val

    ex = ExecutorClass.__new__(ExecutorClass)
    m = Machine()
    g = Grating()
    with pytest.raises(ProtocolError, match="未配置光栅尺"):
        ex._run_manual_jog_command(m, "grating_clear", {}, ["X"], grating_protocol=None)

    st = ex._run_manual_jog_command(m, "status", {}, ["X"], grating_protocol=g)
    assert st["grating_x"] == pytest.approx(12.345) and st["grating_error"] == ""

    m.state = "Hold"
    with pytest.raises(ProtocolError, match="非 Idle"):
        ex._run_manual_jog_command(m, "grating_clear", {}, ["X"], grating_protocol=g)
    assert Grating.val == 12.345

    m.state = "Idle"
    st2 = ex._run_manual_jog_command(m, "grating_clear", {}, ["X"], grating_protocol=g)
    assert st2["grating_cleared"] is True and st2["grating_x"] == 0.0
    assert any(op == "清零X轴" for op, _ in calls)

    from pydantic import ValidationError
    from testsystem.app import JogCommandPayload

    assert JogCommandPayload(interaction_id="i1", command="grating_clear").command == "grating_clear"
    with pytest.raises(ValidationError):
        JogCommandPayload(interaction_id="i1", command="bad_cmd")


def test_manual_jog_grating_clear_through_open_interaction(tmp_path: Path, monkeypatch) -> None:
    """走执行器 open manual_jog 交互的 jog_handler 闭包：grating_comm 指向的通讯项收到清零并回读 0。"""
    db_path = tmp_path / "jog.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    flow = {
        "schema_version": 2, "name": "光栅清零按钮闭环", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "j1", "name": "手动调试", "protocol": "carvera", "timeout_ms": 120000, "retries": 0,
            "actions": [{"type": "manual_jog", "message": "调起点", "axes": ["X"], "step": 1, "feed": 600,
                         "grating_comm": "sad350"}],
        }],
    }
    compiled = compile_script(
        flow,
        comm_items={"carvera": "carvera", "sad350": "modbus"},
        comm_configs={"carvera": {}, "sad350": {"mode": "sad350"}},
    )
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, 'P', '', ?, 1, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), now, now),
        )
        script_id = int(cur.lastrowid)
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SNGRJOG', 'P', ?)", (now,))
        run_id = new_id("run")
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, 'SNGRJOG', 'P', ?, 1, ?, 'ST', 'op', 'RUNNING', 1, 0, ?)",
            (run_id, script_id, json_dumps(compiled), now),
        )

    state = {"cleared": False, "params": None}

    class FakeGrating:
        connected = True

        def execute(self, op, params):
            if op == "清零X轴":
                state["cleared"] = True
                state["params"] = dict(params)
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            return 0.0 if state["cleared"] else 5.678

        def close(self): pass
        def begin_cleanup(self): pass
        def end_cleanup(self): pass
        def set_context(self, ctx): pass

    fg = FakeGrating()
    orig_get = ExecutorClass._protocol
    def fake_get(self, name, cache, context):
        if name == "sad350":
            return fg
        return orig_get(self, name, cache, context)

    monkeypatch.setattr(ExecutorClass, "_protocol", fake_get)
    executor = ExecutorClass(db)
    worker = threading.Thread(target=lambda: executor._run_safely(run_id), daemon=True)
    worker.start()
    try:
        iid = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            jogs = [s for s in executor.interaction_states(run_id) if s["kind"] == "manual_jog"]
            if jogs:
                iid = jogs[0]["id"]
                assert jogs[0]["grating_comm"] == "sad350"
                break
            time.sleep(0.05)
        assert iid is not None
        st_before = executor.manual_jog(run_id, iid, "status", {})
        assert st_before["grating_x"] == pytest.approx(5.678)
        st_after = executor.manual_jog(run_id, iid, "grating_clear", {})
        assert state["cleared"] is True and state["params"]["回读校验"] is True
        assert st_after["grating_cleared"] is True and st_after["grating_x"] == 0.0
        assert executor.interaction_response(run_id, iid, "manual_jog", None)[0] == "ok"
        worker.join(timeout=20)
        assert not worker.is_alive()
        assert db.one("SELECT status FROM test_items WHERE run_id = ?", (run_id,))["status"] == "PASS"
    finally:
        if worker.is_alive():
            executor.terminate_run(run_id)
            worker.join(timeout=5)


def _run_x_sim(
    tmp_path: Path,
    monkeypatch,
    *,
    before_start: tuple[float, float, float] = (-20.0, -30.0, -15.0),
    after_start: tuple[float, float, float] = (-15.0, -28.0, -18.0),
    bad_unit: int = 0,
    has_alpha_cfg: bool = False,
) -> dict[str, Any]:
    db_path = tmp_path / "sim.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    cfg["local_export_root"] = str(tmp_path / "exports")
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    flow = builder.build_flow("05-MA_A1S")
    compiled = builder.compile_for_db(db_path, flow)
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    k_mech_x = 640.0 * 280.0 / 280.065
    boot_ppm = {"X": 640.0}
    config_set_calls: list[dict[str, Any]] = []
    config_get_calls: list[dict[str, Any]] = []
    clear_calls: list[dict[str, Any]] = []
    timeline: list[str] = []
    flow_x_targets: list[float] = []
    in_jog = {"on": False}
    holder: dict[str, Any] = {}
    grating_state = {"offset": 73.25}

    orig_dev_init = CarveraDeviceSim.__init__
    def dev_init(self, config):
        orig_dev_init(self, config)
        if has_alpha_cfg:
            self.config_store.setdefault("alpha_steps_per_mm", "640")

    orig_exec = CarveraProtocol.execute
    def tracked_exec(self, operation, params):
        if operation == "config_get":
            config_get_calls.append(dict(params))
        if operation == "move_machine" and str(params.get("axis", "")).upper() == "X" and not in_jog["on"]:
            flow_x_targets.append(float(params.get("position")))
        if operation in ("config_set", "reset", "home"):
            timeline.append(operation)
        if operation == "config_set":
            config_set_calls.append(dict(params))
        res = orig_exec(self, operation, params)
        if operation == "reset":
            boot_ppm["X"] = float(self._io.device.config_store.get("alpha_steps_per_mm", 640))
        return res

    class SimGrating:
        connected = True

        def execute(self, operation: str, params: dict[str, Any]):
            dev = holder["carvera"]._io.device if "carvera" in holder else None
            mpos = float(dev.mpos["X"]) if dev is not None else -1.0
            if operation == "清零X轴":
                clear_calls.append(dict(params))
                grating_state["offset"] = -mpos * (boot_ppm["X"] / k_mech_x)
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation == "读取状态解码":
                return {"状态字": 0, "单位": bad_unit, "直径": 0, "X轴小数位": 3}
            if operation in ("读取X轴坐标", "读取全部坐标（0x41 大端）"):
                phys = mpos * (boot_ppm["X"] / k_mech_x)
                ripple = 0.003 * math.sin((mpos + 20.0) * 0.05)
                hyst = 0.002 if abs(mpos) % 1 > 0.5 else -0.002
                val = round(phys + ripple + hyst + grating_state["offset"], 5)
                if operation == "读取全部坐标（0x41 大端）":
                    return {"状态字": 0, "单位": bad_unit, "直径": 0, "X轴小数位": 3, "X轴坐标": val}
                return val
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

    run_id = new_id("run")
    sn = "SIMXORIGIN"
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
    seen = {"confirm": 0, "manual_jog": 0}
    stop_ev = threading.Event()

    def answer_loop():
        handled: set[str] = set()
        while not stop_ev.is_set():
            for item in executor.interaction_states(run_id):
                if item["id"] in handled:
                    continue
                handled.add(item["id"])
                if item["kind"] == "confirm":
                    seen["confirm"] += 1
                    if "拆下" in str(item.get("message", "")):
                        timeline.append("detach_confirm")
                    executor.interaction_response(run_id, item["id"], "confirm", None)
                elif item["kind"] == "manual_jog":
                    seen["manual_jog"] += 1
                    stage_target = before_start if seen["manual_jog"] == 1 else after_start
                    assert item.get("grating_comm") == "sad350"
                    in_jog["on"] = True
                    st_now = executor.manual_jog(run_id, item["id"], "status", {})
                    for ax, target in zip("XYZ", stage_target):
                        cur = float(st_now["mpos"]["XYZ".index(ax)])
                        if abs(target - cur) > 1e-6:
                            st_now = executor.manual_jog(run_id, item["id"], "move", {
                                "axis": ax, "distance": round(target - cur, 4), "feed": 600,
                            })
                    in_jog["on"] = False
                    executor.interaction_response(run_id, item["id"], "manual_jog", None)
            time.sleep(0.03)

    responder = threading.Thread(target=answer_loop, daemon=True)
    responder.start()
    try:
        worker.join(timeout=150)
        assert not worker.is_alive(), "X 双阶段全流程仿真超时未完成"
    finally:
        stop_ev.set()
        responder.join(timeout=3)

    items = [dict(r) for r in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY rowid", (run_id,))]
    run_status = db.one("SELECT status FROM test_runs WHERE id = ?", (run_id,))["status"]
    return {
        "run_status": run_status, "items": items, "seen": seen,
        "config_set_calls": config_set_calls, "config_get_calls": config_get_calls, "clear_calls": clear_calls,
        "flow_x_targets": flow_x_targets, "boot_ppm": boot_ppm,
        "dev": holder["carvera"]._io.device, "sn": sn, "tmp_path": tmp_path, "timeline": timeline,
    }


def k_mech_expected() -> float:
    return 640.0 * 280.0 / 280.065


def test_x_two_stage_full_sim_operator_readjusts_after_start(tmp_path: Path, monkeypatch) -> None:
    """补偿前起点 -20/-30/-15；写参重启后员工重新手动调到另一组起点 -15/-28/-18 且两次都不点清零：
    补偿前按 -20 起点测，补偿后按新的 -15 起点与新 g0 测，两阶段共享 context 完整出表出图。"""
    res = _run_x_sim(tmp_path, monkeypatch)
    assert res["seen"] == {"confirm": 5, "manual_jog": 2}, res["seen"]
    # 运行事件时间线严格验证：写参 → 拆工装确认 → 重启MCU → 回零
    t_line = res["timeline"]
    assert t_line.index("config_set") < t_line.index("detach_confirm") < t_line.index("reset") < t_line.index("home"), t_line
    assert res["run_status"] == "PASS", [(i["item_name"], i["status"], i["message"]) for i in res["items"]]
    assert len(res["items"]) == 2 and all(i["status"] == "PASS" for i in res["items"])
    assert len(res["config_set_calls"]) == 1
    assert res["boot_ppm"]["X"] != 640.0 and abs(res["boot_ppm"]["X"] - k_mech_expected()) < 0.3
    assert res["clear_calls"] == []  # 两次清零都由员工决定，本例员工没点清零按钮

    # 精确顺序验证：前 32 次流程 X 目标 = 补偿前起点 -20 - pos（两轮）；后 32 次 = 新起点 -25 - pos（两轮）
    assert len(res["flow_x_targets"]) == 64, len(res["flow_x_targets"])
    exp_b = [round(-20.0 - p, 3) for p in POSITIONS] * 2
    exp_a = [round(-15.0 - p, 3) for p in POSITIONS] * 2
    got = [round(t, 3) for t in res["flow_x_targets"]]
    assert got[:32] == exp_b, (got[:32], exp_b)
    assert got[32:] == exp_a, (got[32:], exp_a)

    # 最终停在补偿后最后一轮（pos=0）的新起点 -15，Y/Z 保持员工补偿后调整的位置
    mpos = res["dev"].mpos
    assert float(mpos["X"]) == pytest.approx(-15.0, abs=0.06)
    assert float(mpos["Y"]) == pytest.approx(-28.0, abs=0.06)
    assert float(mpos["Z"]) == pytest.approx(-18.0, abs=0.06)

    p0 = json.loads(res["items"][0]["prints_json"])
    t0 = [p["value"] for p in p0 if isinstance(p.get("value"), str)]
    assert any(p["label"] == "补偿前起点记录" and "X=-20.0 mm" in p["value"] for p in p0)
    assert any(p["label"] == "补偿前完成与脉冲写入" for p in p0)
    assert not any(p["label"] == ITEM_CHART_PRINT_LABEL for p in p0)  # 中途不弹半成品曲线

    p1 = json.loads(res["items"][1]["prints_json"])
    t1 = [p["value"] for p in p1 if isinstance(p.get("value"), str)]
    assert any(p["label"] == "补偿后复检起点记录" and "X=-15.0 mm" in p["value"] for p in p1)
    point_entries = [p["value"] for p in p1 if p.get("label") == "X逐点走位记录"]
    a1_logs = [t for t in point_entries if t.startswith("补偿后")]
    b1_logs = [t for t in point_entries if t.startswith("补偿前")]
    assert len(a1_logs) == 32  # 补偿后两轮×16 点逐点记录都在补偿后测试项里
    assert "起点MPos=-15.0 mm" in a1_logs[0], a1_logs[0]
    assert not b1_logs

    charts = [json.loads(p["value"]) for p in p1 if p["label"] == ITEM_CHART_PRINT_LABEL]
    assert len(charts) == 4
    main_c = next(c for c in charts if c["auto_open"])
    assert all(len(s["points"]) == len(POSITIONS) for s in main_c["series"])
    after_max = max(abs(v) for s in main_c["series"][2:] for v in s["points"])
    assert after_max <= 0.02, after_max


def test_x_pre_failure_stops_before_after_manual_jog(tmp_path: Path, monkeypatch) -> None:
    """补偿前起点离负软限位不足 280：补偿前测试项拦截后 on_fail=stop，补偿后测试项和它的手动调试窗都不启动。"""
    res = _run_x_sim(tmp_path, monkeypatch, before_start=(-50.0, -10.0, -5.0))
    assert res["items"][0]["status"] == "FAIL"
    assert "软限位下限" in str(res["items"][0]["message"])
    assert res["seen"]["manual_jog"] == 1  # 只开过补偿前的手动窗，补偿后手动窗未弹出
    assert res["config_set_calls"] == []
    assert res["flow_x_targets"] == []  # 连补偿前测量都没开始就走软限位拦截
    assert len(res["items"]) == 1  # 补偿后测试项未执行


def test_x_first_boot_without_alpha_cfg_reads_default_640(tmp_path: Path, monkeypatch) -> None:
    """首次上电 SD 配置里无 alpha_steps_per_mm（config_get 会报错）：raw+extract 回退 640，补偿正常写入且复检通过。"""
    res = _run_x_sim(tmp_path, monkeypatch, has_alpha_cfg=False)
    assert res["run_status"] == "PASS", [(i["item_name"], i["status"], i["message"]) for i in res["items"]]
    assert res["config_get_calls"] == []
    assert len(res["config_set_calls"]) == 1
    assert res["config_set_calls"][0]["key"] == "alpha_steps_per_mm"
    assert res["config_set_calls"][0]["value"] == pytest.approx(640.0 / (640.0 * 280.0 / 280.065), abs=0.05)


def test_x_existing_alpha_cfg_is_read_by_raw(tmp_path: Path, monkeypatch) -> None:
    """已补偿过的机器 SD 里已有 alpha_steps_per_mm：raw 能读到值并按比例换算，全程不用 config_get。"""
    res = _run_x_sim(tmp_path, monkeypatch, has_alpha_cfg=True)
    assert res["run_status"] == "PASS", [(i["item_name"], i["status"], i["message"]) for i in res["items"]]
    assert res["config_get_calls"] == []
    assert res["config_set_calls"][0]["value"] == pytest.approx(640.0 / (640.0 * 280.0 / 280.065), abs=0.05)


def test_x_bad_unit_blocks_at_start_of_pre(tmp_path: Path, monkeypatch) -> None:
    res = _run_x_sim(tmp_path, monkeypatch, bad_unit=1)
    assert res["items"][0]["status"] == "FAIL"
    assert "单位 bit0 != 0" in str(res["items"][0]["message"])
    assert res["seen"] == {"confirm": 1, "manual_jog": 0}
    assert res["config_set_calls"] == []
