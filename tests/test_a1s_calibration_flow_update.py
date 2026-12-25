"""「Makera A1S 校准标定」流程优化（data/update_a1s_calibration_flow.py）与协议配套测试。"""
from __future__ import annotations

import copy
import importlib.util
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.protocols import CarveraProtocol, ProtocolError
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "data" / "update_a1s_calibration_flow.py"
REAL_DB = ROOT / "src" / "data" / "testsystem.db"


def _load_updater():
    spec = importlib.util.spec_from_file_location("update_a1s_calibration_flow", UPDATER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = _load_updater()


def _base_flow_fixture() -> dict:
    fixture = json.loads((ROOT / "tests" / "fixtures" / "a1s_calibration_script15.json").read_text(encoding="utf-8"))
    return fixture["definition"]


def _step(flow: dict, sid: str) -> dict:
    return next(s for s in flow["steps"] if s["id"] == sid)


def _ops(step: dict) -> list[str]:
    return [a["operation"] for a in step["actions"] if a.get("type") == "execute"]


def _raw_cmds(step: dict) -> list[str]:
    return [
        a["params"]["command"] for a in step["actions"]
        if a.get("type") == "execute" and a.get("operation") == "raw"
    ]


def _moves(step: dict) -> list[dict]:
    return [
        a["params"] for a in step["actions"]
        if a.get("type") == "execute" and a.get("operation") == "move"
    ]


def _asserts(step: dict) -> list[dict]:
    return [a for a in step["actions"] if a.get("type") == "assert"]


def test_transform_idempotent_structure_and_compile():
    base = _base_flow_fixture()
    snapshot = copy.deepcopy(base)
    once = updater.transform_flow(base)
    twice = updater.transform_flow(once)
    assert base == snapshot
    assert once == twice

    ids = [s["id"] for s in once["steps"]]
    assert len(ids) == 41 and len(set(ids)) == 41
    assert "mk2_led_tool" not in ids
    assert ids.index("mk4_usb_charge") == ids.index("mk4_manual_calib") - 1
    assert once["name"] == "Makera A1S 校准标定"
    compiled = compile_script(once)
    assert len(compiled["steps"]) == 41


def test_excel_precision_and_calibration_criteria_exact():
    flow = updater.transform_flow(_base_flow_fixture())

    # R11：主轴 200 转跳动 ≤0.02，先停主轴再判跳动；Z 降 40 / 升 40
    runout = _step(flow, "mk2_spindle_runout")
    sp_actions = [a for a in runout["actions"] if a.get("operation") == "spindle_speed"]
    assert sp_actions[0]["params"]["rpm"] == 200
    assert [(m["axis"], m["distance"]) for m in _moves(runout)] == [("Z", -40), ("Z", 40)]
    out_of_range_idx = next(i for i, a in enumerate(runout["actions"])
                            if a.get("actual") == "meas_runout" and a.get("expected") == [0, 0.02])
    off_idx = _ops(runout).index("spindle_off")
    assert off_idx < out_of_range_idx

    # R11 垂直度：G91G1Z-50F200 等效 move -50 F200，50mm 判 ≤0.2，固定块不拆
    for sid in ("mk2_squareness_x", "mk2_squareness_y"):
        st = _step(flow, sid)
        mv = [(m["axis"], m["distance"], m["feed"]) for m in _moves(st)]
        assert ("Z", -50, 200) in mv and ("Z", 50, 200) in mv
        assert any(a.get("operator") == "between" and a.get("expected") == [0, 0.2] for a in _asserts(st))

    # R12：三轴归零重复 0.015、自动对刀器 2 次 0.015、6 向移动回差 0.015
    for sid in ("mk3_home_repeat_x", "mk3_home_repeat_y", "mk3_home_repeat_z"):
        st = _step(flow, sid)
        assert _ops(st).count("home") >= 2
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))
    cal2 = _step(flow, "mk3_calib_repeat")
    assert _ops(cal2).count("calibrate_tool") == 2
    assert any(a.get("expected") == [0, 0.015] for a in _asserts(cal2))
    for sid in ("mk3_backlash_xn", "mk3_backlash_xp", "mk3_backlash_yn", "mk3_backlash_yp",
                "mk3_backlash_zn", "mk3_backlash_zp"):
        st = _step(flow, sid)
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))

    # R13/R14 平行度：250 / 180 行程 F1000，判 ≤0.2
    xpar, ypar = _step(flow, "mk3_x_parallel"), _step(flow, "mk3_y_parallel")
    assert any(m["axis"] == "X" and m["distance"] == -250 and m["feed"] == 1000 for m in _moves(xpar))
    assert any(m["axis"] == "Y" and m["distance"] == -180 and m["feed"] == 1000 for m in _moves(ypar))
    for st in (xpar, ypar):
        assert any(a.get("expected") == [0, 0.2] for a in _asserts(st))

    # R17-4 探针 5 次精度：HOME→Calibrate→Z=0→5×Calibrate，TLO 极差 ≤0.02
    pr = _step(flow, "mk4_probe_repeat")
    cal_indices = [i for i, op in enumerate(_ops(pr)) if op == "calibrate_tool"]
    assert len(cal_indices) == 6
    ops_seq = _ops(pr)
    assert ops_seq.index("home") < cal_indices[0] < ops_seq.index("set_work_position") < cal_indices[1]
    assert any(a.get("expected") == [0, 0.02] for a in _asserts(pr))

    # R18：裸 M376（Excel 原命令）、succeed、Max deviation ≤0.2、Total Points 写 x_calidata.txt、复检 ≤0.03
    m376 = _step(flow, "mk4_x_straightness")
    assert _raw_cmds(m376) == ["M376"]
    assert any(a.get("operator") == "contains" and a.get("expected") == "succeed" for a in _asserts(m376))
    assert any(a.get("expected") == [0, 0.2] for a in _asserts(m376))
    writes = [a for a in m376["actions"] if a.get("operation") == "write_local_file"]
    assert len(writes) == 2 and all(w["params"]["path"].endswith("x_calidata.txt") for w in writes)
    recheck = _step(flow, "mk4_x_recheck")
    assert any(a.get("expected") == [0, 0.03] for a in _asserts(recheck))

    # R19：原点设在 Anchor1（非机械 0,0），5×5 判 ≤0.5，探测前后到间隙位抬 Z
    flat = _step(flow, "mk4_flatness")
    swo = [a for a in flat["actions"] if a.get("operation") == "set_work_origin"][0]
    assert swo["params"] == {"x": "${flat_anc_x}", "y": "${flat_anc_y}"}
    m495_cmd = _raw_cmds(flat)[0]
    assert "I5J5" in m495_cmd and "A250B125" in m495_cmd and "A380B280" not in m495_cmd
    assert any(a.get("expected") == [0, 0.5] for a in _asserts(flat))
    gotos = [a for a in flat["actions"] if a.get("operation") == "goto"]
    assert [g["params"]["target"] for g in gotos] == ["clearance", "clearance"]

    # R27 按 Excel 保存当前为 DEFAULT（config_default），不 config_restore 冲掉 Anchor1
    all_ops = [op for s in flow["steps"] for op in _ops(s)]
    assert "config_default" in all_ops and "config_restore" not in all_ops

    # 全部人工输入显式指定 number 或 yes_no；yes_no 均为 0~1 且断言 1，无手输 1/0 判定框
    inputs = [a for s in flow["steps"] for a in s["actions"] if a.get("type") == "input"]
    assert inputs and all(a.get("input_mode") in {"number", "yes_no"} for a in inputs)
    for a in inputs:
        if a["input_mode"] == "yes_no":
            assert a["min"] == 0 and a["max"] == 1 and "？" in a["message"]


def test_all_m490_tool_changes_wait_idle_and_mark_tool():
    flow = updater.transform_flow(_base_flow_fixture())
    for st in flow["steps"]:
        cmds = _raw_cmds(st)
        if "M490.2" not in cmds and "M490.1" not in cmds:
            continue
        ops = _ops(st)
        actions = st["actions"]
        for i, a in enumerate(actions):
            if a.get("operation") == "raw" and a["params"].get("command", "").startswith("M490."):
                # 松/夹刀 raw 后紧跟 print/assert 和等 Idle 的 wait_for
                following = actions[i + 1:i + 6]
                assert any(x.get("operation") == "wait_for" and x["params"].get("path") == "state"
                           and x["params"].get("expected") == "Idle" for x in following), st["id"]


def test_move_machine_zero_delta_and_soft_limit_guard():
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000})
    st1 = proto.execute("move_machine", {"axis": "X", "position": -50, "feed": 300, "tolerance": 0.05})
    assert st1["mpos"][0] == pytest.approx(-50.0)
    # 已在目标位置再次定位到 -50：不发零位移指令也不报错
    st2 = proto.execute("move_machine", {"axis": "X", "position": -50, "feed": 300, "tolerance": 0.05})
    assert st2["mpos"][0] == pytest.approx(-50.0)
    for bad_axis, bad_pos in (("X", 1), ("X", -305), ("Y", -215), ("Z", -125), ("Z", 1)):
        with pytest.raises(ProtocolError, match="软限位"):
            proto.execute("move_machine", {"axis": bad_axis, "position": bad_pos})

    flow = updater.transform_flow(_base_flow_fixture())
    for st in flow["steps"]:
        for a in st["actions"]:
            if a.get("operation") == "move_machine":
                ax, pos = a["params"]["axis"], a["params"]["position"]
                if ax in CarveraProtocol.MACHINE_SOFT_LIMITS:
                    lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS[ax]
                    assert lo <= pos <= hi, (st["id"], ax, pos)


def test_write_local_file_sandbox(tmp_path):
    proto = CarveraProtocol({"transport": "simulator", "local_export_root": str(tmp_path)})
    result = proto.execute("write_local_file", {
        "path": "SN001/x_calidata.txt", "content": "M376 Total Points: 0,1",
    })
    target = Path(result["path"])
    assert target == (tmp_path / "x_calidata" / "SN001" / "x_calidata.txt").resolve()
    assert target.read_text(encoding="utf-8") == "M376 Total Points: 0,1\n"
    assert result["bytes"] > 0

    for bad in ("../escape.txt", "../../escape.txt", "/abs.txt", "C:/win.txt", "SN/note.csv", "..\\bad.txt"):
        with pytest.raises(ProtocolError):
            proto.execute("write_local_file", {"path": bad, "content": "x"})


def test_atc_done_tail_error_is_not_left_in_buffer(monkeypatch):
    proto = CarveraProtocol({"transport": "simulator"})
    monkeypatch.setattr(proto, "_settle_atc_readback", lambda: None)
    monkeypatch.setattr(proto, "_wait_async_line", lambda *a, **k: "Done ATC")

    monkeypatch.setattr(proto, "_read_tail", lambda notes, s: notes.append("Aborted by halt\nERROR: No tool or probe tool!"))
    with pytest.raises(ProtocolError, match="Aborted by halt|No tool"):
        proto._wait_atc_done([])

    monkeypatch.setattr(proto, "_read_tail", lambda notes, s: None)
    info: list[str] = []
    assert proto._wait_atc_done(info) == "Done ATC"


def _seed_sim_protocol(db: Database, export_root: Path) -> None:
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    assert row is not None
    cfg = json.loads(row["config_json"])
    cfg.update({
        "transport": "simulator",
        "version": updater.FW_TARGET_VERSION,
        "local_export_root": str(export_root),
    })
    with db.transaction() as connection:
        connection.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))


def _scaled_flow(compiled: dict) -> dict:
    flow = copy.deepcopy(compiled)
    for st in flow["steps"]:
        for a in st.get("actions", []):
            if a.get("type") == "sleep":
                a["duration_ms"] = max(5, int(a["duration_ms"]) // 200)
    return flow


def _install_sim_patches(monkeypatch, stats: dict) -> None:
    orig_send = CarveraProtocol.send
    orig_exec = CarveraProtocol.execute
    blocks = {
        "G91G1X30F300": ("X", 8.0, 22),
        "G91G1Y30F300": ("Y", 8.0, 23),
        "G91G1Z-20F200": ("Z", -8.0, 24),
    }

    def sim_send(self, data, encoding=None, options=None):
        res = orig_send(self, data, encoding, options)
        cmd = str(data).strip()
        if cmd in blocks:
            axis, delta, code = blocks[cmd]
            dev = self._io.device
            dev.mpos[axis] += delta
            dev.state = "Alarm"
            dev.halt_reason = code
            dev.block_test_alarm = True
            stats["blocks"] = stats.get("blocks", 0) + 1
        return res

    def sim_exec(self, operation, params):
        if operation == "diagnose":
            res = orig_exec(self, operation, params)
            if getattr(self._io, "device", None) is not None and getattr(self._io.device, "block_test_alarm", False):
                res = {**res, "estop": 0}
            return res
        if operation == "reset" and getattr(self._io, "device", None) is not None:
            self._io.device.block_test_alarm = False
        if (
            operation == "wait_for" and params.get("source") == "diagnose"
            and params.get("path") == "probe.calib"
        ):
            base = orig_exec(self, "diagnose", {})
            if params.get("operator") == "not_equals":
                base_val = float(params["expected"])
                level = 1 if base_val == 0 else 0
                stats["press_checks"] = stats.get("press_checks", 0) + 1
            else:
                level = params["expected"]
                stats["release_checks"] = stats.get("release_checks", 0) + 1
            base["probe"] = {**base.get("probe", {}), "calib": level}
            return base
        return orig_exec(self, operation, params)

    monkeypatch.setattr(CarveraProtocol, "send", sim_send)
    monkeypatch.setattr(CarveraProtocol, "execute", sim_exec)


NUMERIC_INPUTS = {
    "meas_runout": 0.01,
    "meas_sq_x_top": 0.10, "meas_sq_x_bot": 0.14,
    "meas_sq_y_top": -0.20, "meas_sq_y_bot": -0.14,
    "meas_hx1": 0.0, "meas_hx2": 0.005,
    "meas_hy1": 0.0, "meas_hy2": 0.006,
    "meas_hz1": 0.0, "meas_hz2": 0.004,
    "meas_mv_xn": -0.004, "meas_mv_xp": 0.005,
    "meas_mv_yn": -0.003, "meas_mv_yp": 0.006,
    "meas_mv_zn": -0.005, "meas_mv_zp": 0.004,
    "meas_par_x_a": 0.20, "meas_par_x_b": 0.28,
    "meas_par_y_a": -0.10, "meas_par_y_b": -0.03,
    "meas_x_recheck": 0.02,
}


def test_full_compiled_flow_simulation_end_to_end(tmp_path, monkeypatch):
    db_path = tmp_path / "testsystem.db"
    export_root = tmp_path / "exports"
    db = Database(db_path)
    db.initialize()
    _seed_sim_protocol(db, export_root)

    raw_flow = _base_flow_fixture()
    transformed = updater.transform_flow(raw_flow)
    conn = sqlite3.connect(db_path)
    comm_types = {r[0]: r[1] or r[0] for r in conn.execute("SELECT name, protocol FROM protocol_configs")}
    comm_configs = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT name, config_json FROM protocol_configs")}
    conn.close()
    compiled = compile_script(transformed, comm_types, comm_configs)

    now = utc_now()
    with db.transaction() as connection:
        cur = connection.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], compiled["product_model"],
             json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    stats: dict = {}
    _install_sim_patches(monkeypatch, stats)

    # 静态真 sleep（reset 后 4.5s 避过固件 3s 延迟重启）先在原流程核验，再在仿真副本里加速
    resets = [st for st in transformed["steps"] if "reset" in _ops(st)]
    for st in resets:
        ops = _ops(st)
        sleeps = [a["duration_ms"] for a in st["actions"] if a.get("type") == "sleep"]
        assert all(d >= 4000 for d in sleeps if d >= 1000), st["id"]

    snapshot = _scaled_flow(compiled)
    run_id = new_id("run")
    sn = "A1SCALTEST001"
    with db.transaction() as connection:
        connection.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
                           (sn, compiled["product_model"], now))
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, ?, ?, ?, 'ST-CAL', 'tester', 'RUNNING', 1, 0, ?)",
            (run_id, sn, compiled["product_model"], script_id, 1, json_dumps(snapshot), now),
        )

    step_inputs: dict[str, list[tuple[str, str, str | None]]] = {}
    for st in snapshot["steps"]:
        entries = [
            (str(a["message"]).split("${")[0], str(a["variable"]), a.get("input_mode"))
            for a in st.get("actions", []) if a.get("type") == "input"
        ]
        step_inputs[st["id"]] = sorted(entries, key=lambda x: -len(x[0]))

    executor = ExecutorClass(db)
    stop = threading.Event()
    answered = {"count": 0}

    def answer_loop():
        seen = set()
        while not stop.is_set():
            try:
                pending = executor.interaction_states(run_id)
            except Exception:
                pending = []
            for item in pending:
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                kind = item["kind"]
                if kind in {"confirm", "camera_view"}:
                    executor.interaction_response(run_id, item["id"], kind, None)
                    continue
                if kind == "retry_ask":
                    executor.interaction_response(run_id, item["id"], "skip", None)
                    continue
                if kind == "continue_ask":
                    executor.interaction_response(run_id, item["id"], "continue", None)
                    continue
                msg = str(item.get("message", ""))
                step_id = str(item.get("item_path", "")).split("/")[-1]
                candidates = step_inputs.get(step_id, [])
                var = next((v for p, v, _ in candidates if msg.startswith(p)), "")
                mode = next((m for p, v, m in candidates if v == var and msg.startswith(p)), None)
                val = 1 if mode == "yes_no" or item.get("input_mode") == "yes_no" else NUMERIC_INPUTS[var]
                executor.interaction_response(run_id, item["id"], "input", val)
                answered["count"] += 1
            time.sleep(0.05)

    worker = threading.Thread(target=answer_loop, daemon=True)
    worker.start()
    try:
        executor._run_safely(run_id)
    finally:
        stop.set()
        worker.join(timeout=3)

    run = db.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    failed = [tuple(r) for r in db.all(
        "SELECT item_id, item_name, status, message FROM test_items WHERE run_id = ? AND status != 'PASS'", (run_id,),
    )]
    assert not failed, f"失败项：{failed}; run error={run['error']}"
    assert run["status"] == "PASS", f"run status={run} error={run['error']}"
    assert stats.get("blocks") == 3 and stats.get("press_checks") == 1 and stats.get("release_checks") == 1
    assert answered["count"] == 27

    archived = export_root / "x_calidata" / sn / "x_calidata.txt"
    latest = export_root / "x_calidata" / "x_calidata.txt"
    assert archived.exists() and latest.exists()
    assert "M376 Total Points:" in archived.read_text(encoding="utf-8")


def test_update_database_in_place_preserves_identity_and_other_flows(tmp_path):
    from testsystem.database import Database

    dst = tmp_path / "testsystem.db"
    Database(dst).initialize()
    dst_conn = sqlite3.connect(dst)
    dst_conn.row_factory = sqlite3.Row
    template = dict(dst_conn.execute("SELECT * FROM scripts LIMIT 1").fetchone())
    dst_conn.execute("DELETE FROM scripts")
    cols = list(template.keys())
    base_def = _base_flow_fixture()
    rows = []
    for sid in (13, 14, 15, 16):
        row = dict(template)
        row.update({
            "id": sid,
            "uid": f"flow_fixture_{sid}",
            "name": base_def["name"] if sid == 15 else f"其他流程 {sid}",
            "product_model": base_def.get("product_model", "MAKERA_A1S"),
            "station_code": base_def.get("station_code", ""),
            "version": 1,
            "enabled": 1,
            "deleted_at": None,
            "definition_json": json.dumps(base_def if sid == 15 else {"name": f"其他流程 {sid}"}, ensure_ascii=False),
            "step_count": len(base_def.get("steps", [])) if sid == 15 else 0,
        })
        rows.append(tuple(row[c] for c in cols))
    dst_conn.executemany(f"INSERT INTO scripts ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", rows)
    dst_conn.commit()

    other_before = [tuple(r) for r in dst_conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (13, 14, 16)").fetchall()]
    uid_before = dst_conn.execute("SELECT uid FROM scripts WHERE id = 15").fetchone()[0]
    dst_conn.close()

    dry = updater.update_database(str(dst), 15, dry_run=True)
    assert dry["dry_run"] is True and dry["new_step_count"] == 41

    info = updater.update_database(str(dst), 15)
    assert info["new_version"] == dry["old_version"] + 1
    assert Path(info["backup"]).exists()

    conn = sqlite3.connect(dst)
    row = conn.execute("SELECT version, step_count, definition_json, uid FROM scripts WHERE id = 15").fetchone()
    other_after = conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (13, 14, 16)").fetchall()
    conn.close()
    assert row[0] == info["new_version"] and row[1] == 41 and row[3] == uid_before
    assert other_after == other_before
