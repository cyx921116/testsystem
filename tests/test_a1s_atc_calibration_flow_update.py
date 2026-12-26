"""「Makera A1S 校准标定（副本）」（id=22）按流程卡拆分完善的专项测试。"""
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
from testsystem.protocols import CarveraProtocol
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "data" / "update_a1s_atc_calibration_flow.py"
REAL_DB = ROOT / "src" / "data" / "testsystem.db"


def _load_updater():
    spec = importlib.util.spec_from_file_location("update_a1s_atc_calibration_flow", UPDATER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


updater = _load_updater()


def _atc_fixture() -> dict:
    return json.loads(
        (ROOT / "tests" / "fixtures" / "a1s_atc_script23_shared.json").read_text(encoding="utf-8")
    )["definition"]


def _base_flow() -> dict:
    return {
        "schema_version": 2,
        "name": "Makera A1S 校准标定（副本）",
        "product_model": "01-CAR",
        "station_code": "",
        "variables": {"machine_code6": "", "wp_code": ""},
        "steps": [],
        "max_retests": 10,
    }


def _transformed() -> dict:
    return updater.transform_flow(_base_flow(), _atc_fixture())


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
    return [a["params"] for a in step["actions"] if a.get("type") == "execute" and a.get("operation") == "move"]


def _asserts(step: dict) -> list[dict]:
    return [a for a in step["actions"] if a.get("type") == "assert"]


def test_transform_idempotent_structure_and_atc_binding():
    base = _base_flow()
    snapshot = copy.deepcopy(base)
    atc_base = _atc_fixture()
    atc_snapshot = copy.deepcopy(atc_base)
    once = updater.transform_flow(base, atc_base)
    twice = updater.transform_flow(once, atc_base)
    assert base == snapshot and atc_base == atc_snapshot
    assert once == twice

    ids = [s["id"] for s in once["steps"]]
    assert len(ids) == 45 and len(set(ids)) == 45
    assert once["name"] == "Makera A1S 校准标定（副本）"
    assert once["product_model"] == "05-MA_A1S"
    assert once["station_code"] == "001"
    assert once["variables"] == {}
    compiled = compile_script(once)
    assert len(compiled["steps"]) == 45


def test_split_from_script23_reused_and_tf_overwrite_removed():
    flow = _transformed()
    precheck = _step(flow, "mk1_precheck")
    assert len([a for a in precheck["actions"] if a["type"] == "confirm"]) == 1
    assert any(a.get("actual") == "dg_boot.estop" for a in _asserts(precheck))

    fw = _step(flow, "mk1_fw_upgrade")
    fw_ops = _ops(fw)
    assert "firmware_upgrade" in fw_ops
    assert "upload_tfcard_bundle" not in fw_ops
    up = next(a for a in fw["actions"] if a.get("operation") == "firmware_upgrade")
    assert up["params"]["firmware"].startswith("firmware-v")
    assert "package_path" not in up["params"]
    assert not any(a["type"] == "confirm" for a in fw["actions"])
    assert any(a.get("actual") == "fw_up.ok" and a.get("operator") == "truthy" for a in _asserts(fw))

    cam = _step(flow, "mk4_camera_calib")
    assert "VCalStart" in _raw_cmds(cam)
    assert "vcal_wait" in _ops(cam)
    assert any(a.get("actual") == "${vcal_result.state}" and a.get("expected") == "succeeded" for a in _asserts(cam))
    assert "mk4_camera" not in [s["id"] for s in flow["steps"]]
    assert any(a.get("operation") == "status" for a in _step(flow, "mk4_usb_charge")["actions"])


def test_excel_precision_and_calibration_criteria():
    flow = _transformed()

    tool_t1 = _step(flow, "mk2_runout_tool")
    set_tools = [a["params"]["tool"] for a in tool_t1["actions"] if a.get("operation") == "set_tool_number"]
    assert set_tools == [-1, 1]
    runout = _step(flow, "mk2_spindle_runout")
    sp_actions = [a for a in runout["actions"] if a.get("operation") == "spindle_speed"]
    assert sp_actions[0]["params"]["rpm"] == 200
    assert [(m["axis"], m["distance"]) for m in _moves(runout)] == [("Z", -40), ("Z", 40)]
    off_idx = _ops(runout).index("spindle_off")
    out_idx = next(i for i, a in enumerate(runout["actions"]) if a.get("actual") == "meas_runout")
    assert off_idx < out_idx
    assert next(a for a in _asserts(runout) if a["actual"] == "meas_runout")["expected"] == [0, 0.02]

    sq_tool = _step(flow, "mk2_square_tool")
    assert [a["params"]["tool"] for a in sq_tool["actions"] if a.get("operation") == "set_tool_number"] == [-1, 3]
    for sid in ("mk2_squareness_x", "mk2_squareness_y"):
        st = _step(flow, sid)
        mv = [(m["axis"], m["distance"], m["feed"]) for m in _moves(st)]
        assert ("Z", -50, 200) in mv and ("Z", 50, 200) in mv
        assert any(a.get("operator") == "between" and a.get("expected") == [0, 0.2] for a in _asserts(st))
        zup_idx = next(i for i, a in enumerate(st["actions"]) if a.get("save_as") == f"{sid}_zup")
        assert_idx = next(i for i, a in enumerate(st["actions"]) if a.get("expected") == [0, 0.2])
        assert zup_idx < assert_idx

    for sid in ("mk3_home_repeat_x", "mk3_home_repeat_y", "mk3_home_repeat_z"):
        st = _step(flow, sid)
        assert _ops(st).count("home") == 2
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))
    cal2 = _step(flow, "mk3_calib_repeat")
    assert _ops(cal2).count("calibrate_tool") == 2
    assert any(a.get("expected") == [0, 0.015] for a in _asserts(cal2))

    # 长棒在回差/平行度/摄像头标定前已松刀取下，主轴为空刀
    ids = [s["id"] for s in flow["steps"]]
    assert ids.index("mk3_calib_repeat") < ids.index("mk3_bar_unload") < ids.index("mk3_backlash_xn")
    assert ids.index("mk3_bar_unload") < ids.index("mk4_camera_calib") < ids.index("mk4_probe_tool")
    assert _step(flow, "mk3_bar_unload")["id"] and "M490.2" in _raw_cmds(_step(flow, "mk3_bar_unload"))

    for sid in ("mk3_backlash_xn", "mk3_backlash_xp", "mk3_backlash_yn", "mk3_backlash_yp",
                "mk3_backlash_zn", "mk3_backlash_zp"):
        st = _step(flow, sid)
        assert any(a.get("expected") == [0, 0.015] for a in _asserts(st))

    xpar, ypar = _step(flow, "mk3_x_parallel"), _step(flow, "mk3_y_parallel")
    assert any(m["axis"] == "X" and m["distance"] == -250 and m["feed"] == 1000 for m in _moves(xpar))
    assert any(m["axis"] == "Y" and m["distance"] == -180 and m["feed"] == 1000 for m in _moves(ypar))
    for st in (xpar, ypar):
        assert any(a.get("expected") == [0, 0.2] for a in _asserts(st))

    # 手动对刀器：signal_check 一次窗口自动判，不插中途按压/松开确认
    mc = _step(flow, "mk4_manual_calib")
    sc = next(a for a in mc["actions"] if a.get("operation") == "signal_check")
    assert sc["params"]["path"] == "probe.calib"
    assert len([a for a in mc["actions"] if a["type"] == "confirm"]) == 1
    assert not any(a["type"] == "input" for a in mc["actions"])
    assert mc["diagnostic_params"] == ["monitor:calib"]

    # ATC 刀架偏移纯自动回读
    tr = _step(flow, "mk4_atc_toolrack")
    cfg_keys = [a["params"]["key"] for a in tr["actions"] if a.get("operation") == "config_get"]
    assert cfg_keys == [
        "coordinate.toolrack_offset_x", "coordinate.toolrack_offset_y", "coordinate.toolrack_z",
    ]
    assert not any(a["type"] in ("confirm", "input") for a in tr["actions"])

    # 探针 5 次极差与 M376 归档命名
    pr = _step(flow, "mk4_probe_repeat")
    assert _ops(pr).count("calibrate_tool") == 6
    assert any(a.get("expected") == [0, 0.02] for a in _asserts(pr))
    m376 = _step(flow, "mk4_x_straightness")
    assert _raw_cmds(m376) == ["M376"]
    assert [a["params"]["tool"] for a in m376["actions"] if a.get("operation") == "set_tool_number"] == [0]
    writes = [a for a in m376["actions"] if a.get("operation") == "write_local_file"]
    assert len(writes) == 2 and all("直线度补偿.txt" in w["params"]["path"] for w in writes)
    assert all("${m376_sn7}" in w["params"]["path"] for w in writes)
    assert any(a.get("expected") == [0, 0.2] for a in _asserts(m376))
    assert any(a.get("expected") == [0, 0.03] for a in _asserts(_step(flow, "mk4_x_recheck")))

    # 台面平整度：Anchor1 相对 (-8,-8)，5×5，判 ≤0.2mm
    flat = _step(flow, "mk4_flatness")
    assert "≤0.2mm" in flat["name"] and "0.5" not in flat["name"]
    swo = next(a for a in flat["actions"] if a.get("operation") == "set_work_origin")
    assert swo["params"] == {"x": "${flat_ox}", "y": "${flat_oy}"}
    calcs = {a["variable"]: a["expression"] for a in flat["actions"] if a["type"] == "calc"}
    assert calcs["flat_ox"].endswith("- 8") and calcs["flat_oy"].endswith("- 8")
    assert "I5J5" in _raw_cmds(flat)[0] and "A250B125" in _raw_cmds(flat)[0]
    assert any(a.get("actual") == "meas_flat_dev" and a.get("expected") == [0, 0.2] for a in _asserts(flat))

    # 三轴丝杆精度补偿：人工录 3 个补偿后误差，自动判 ≤0.02，判前提示拆工装
    lead = _step(flow, "mk4_leadscrew_comp")
    lead_in = [a["variable"] for a in lead["actions"] if a.get("type") == "input"]
    assert lead_in == ["meas_lead_x", "meas_lead_y", "meas_lead_z"]
    lead_asserts = [a for a in lead["actions"] if a.get("type") == "assert" and a.get("expected") == [0, 0.02]]
    assert len(lead_asserts) == 3
    last_confirm_i = max(i for i, a in enumerate(lead["actions"]) if a["type"] == "confirm")
    assert last_confirm_i < next(i for i, a in enumerate(lead["actions"]) if a.get("expected") == [0, 0.02])

    # 保存 DEFAULT 而非恢复默认，无 TF 包覆盖 config
    all_ops = [op for s in flow["steps"] for op in _ops(s)]
    assert "config_default" in all_ops and "config_restore" not in all_ops
    assert "upload_tfcard_bundle" not in all_ops


def test_all_prompts_concise_and_inputs_operator_friendly():
    flow = _transformed()
    inputs = []
    for st in flow["steps"]:
        for a in st["actions"]:
            if a.get("type") not in ("confirm", "input", "camera_view"):
                continue
            msg = str(a.get("message") or "")
            assert 0 < len(msg) <= 65, (st["id"], msg)
            assert "**" not in msg and "Excel R" not in msg, (st["id"], msg)
            if a.get("type") == "input":
                inputs.append(a)
                assert a.get("input_mode") in {"number", "yes_no"}
                if a["input_mode"] == "yes_no":
                    assert a["min"] == 0 and a["max"] == 1 and msg.endswith("？"), (st["id"], msg)
                    assert any(x.get("type") == "assert" and x.get("actual") == a["variable"] and x.get("expected") == 1
                               for x in st["actions"])
                else:
                    assert a.get("unit") == "mm" and "mm" in msg, (st["id"], msg)
    assert len([a for a in inputs if a["input_mode"] == "number"]) == 25
    assert len([a for a in inputs if a["input_mode"] == "yes_no"]) == 5


def test_move_machine_soft_limits_and_m490_idle():
    flow = _transformed()
    for st in flow["steps"]:
        for a in st["actions"]:
            if a.get("operation") == "move_machine":
                ax, pos = a["params"]["axis"], a["params"]["position"]
                if ax in CarveraProtocol.MACHINE_SOFT_LIMITS:
                    lo, hi = CarveraProtocol.MACHINE_SOFT_LIMITS[ax]
                    assert lo <= pos <= hi, (st["id"], ax, pos)
            if a.get("operation") == "raw" and str(a.get("params", {}).get("command", "")).startswith("M490."):
                i = st["actions"].index(a)
                following = st["actions"][i + 1:i + 6]
                assert any(x.get("operation") == "wait_for" and x["params"].get("path") == "state"
                           and x["params"].get("expected") == "Idle" for x in following), st["id"]


def _seed_sim_protocol(db: Database, export_root: Path) -> None:
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg.update({
        "transport": "simulator",
        "version": "0.0.14.0.0.10",
        "model": "A1SATC",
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
        for a in st.get("actions", []):
            if a.get("operation") == "signal_check":
                a["params"]["poll_ms"] = 20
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
    "meas_lead_x": 0.012, "meas_lead_y": 0.015, "meas_lead_z": 0.011,
}


def test_full_compiled_flow_simulation_end_to_end(tmp_path, monkeypatch):
    db_path = tmp_path / "testsystem.db"
    export_root = tmp_path / "exports"
    db = Database(db_path)
    db.initialize()
    _seed_sim_protocol(db, export_root)

    transformed = _transformed()
    compiled = updater.compile_for_db(str(db_path), transformed)
    for st in compiled["steps"]:
        if "reset" in [a.get("operation") for a in st["actions"]]:
            assert all(a["duration_ms"] >= 4000 for a in st["actions"]
                       if a.get("type") == "sleep" and a["duration_ms"] >= 1000), st["id"]

    now = utc_now()
    with db.transaction() as connection:
        cur = connection.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, '001', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], compiled["product_model"],
             json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    stats: dict = {}
    _install_sim_patches(monkeypatch, stats)

    snapshot = _scaled_flow(compiled)
    run_id = new_id("run")
    sn = "A1SATC0100017"
    with db.transaction() as connection:
        connection.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
                           (sn, compiled["product_model"], now))
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, ?, ?, ?, '001', 'tester', 'RUNNING', 1, 0, ?)",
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
    answered = {"count": 0, "numeric": 0}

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
                if mode != "yes_no" and item.get("input_mode") != "yes_no":
                    answered["numeric"] += 1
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
    assert stats.get("blocks") == 3
    assert answered["count"] == 30 and answered["numeric"] == 25

    sn7 = "0100017"
    archived = export_root / "x_calidata" / sn7 / f"{sn7}直线度补偿.txt"
    latest = export_root / "x_calidata" / f"{sn7}直线度补偿.txt"
    assert archived.exists() and latest.exists()
    assert "M376 Total Points:" in archived.read_text(encoding="utf-8")


def test_update_database_in_place_preserves_identity_and_other_flows(tmp_path):
    dst = tmp_path / "testsystem.db"
    Database(dst).initialize()
    dst_conn = sqlite3.connect(dst)
    dst_conn.row_factory = sqlite3.Row
    template = dict(dst_conn.execute("SELECT * FROM scripts LIMIT 1").fetchone())
    dst_conn.execute("DELETE FROM scripts")
    cols = list(template.keys())

    base_def = _base_flow()
    atc_def = _atc_fixture()
    rows = []
    for sid, name, definition in (
        (22, base_def["name"], base_def),
        (23, atc_def["name"], atc_def),
        (24, "其他流程 24", {"name": "其他流程 24", "product_model": "01-CAR", "steps": []}),
    ):
        row = dict(template)
        row.update({
            "id": sid,
            "uid": f"flow_fixture_{sid}",
            "name": name,
            "product_model": definition.get("product_model", "05-MA_A1S"),
            "station_code": definition.get("station_code", ""),
            "version": 3 if sid == 22 else 1,
            "enabled": 1,
            "deleted_at": None,
            "definition_json": json.dumps(definition, ensure_ascii=False),
            "step_count": len(definition.get("steps", [])),
        })
        rows.append(tuple(row[c] for c in cols))
    dst_conn.executemany(f"INSERT INTO scripts ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", rows)
    dst_conn.commit()

    other_before = [tuple(r) for r in dst_conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (23, 24)").fetchall()]
    uid_before = dst_conn.execute("SELECT uid FROM scripts WHERE id = 22").fetchone()[0]
    dst_conn.close()

    dry = updater.update_database(str(dst), 22, dry_run=True)
    assert dry["dry_run"] is True and dry["new_step_count"] == 45 and dry["input_popup_count"] == 30

    info = updater.update_database(str(dst), 22)
    assert info["new_version"] == dry["old_version"] + 1
    assert Path(info["backup"]).exists()

    conn = sqlite3.connect(dst)
    row = conn.execute("SELECT version, step_count, definition_json, uid, product_model, station_code FROM scripts WHERE id = 22").fetchone()
    other_after = conn.execute("SELECT id, version, definition_json FROM scripts WHERE id IN (23, 24)").fetchall()
    conn.close()
    assert row[0] == info["new_version"] and row[1] == 45 and row[3] == uid_before
    assert row[4] == "05-MA_A1S" and row[5] == "001"
    assert other_after == other_before

    second = updater.update_database(str(dst), 22)
    assert second["new_step_count"] == 45
