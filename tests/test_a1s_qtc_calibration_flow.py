"""「Makera A1S QTC机型校准标定」JSON 生成与手动换刀逻辑测试；ATC 版改名（id=22）核验。"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import compile_script, lint_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.protocols import CarveraProtocol
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent
SEED_DB = ROOT / "src" / "data" / "testsystem.db"
ATC_JSON = ROOT / "data" / "Makera A1S ATC机型校准标定.json"
QTC_JSON = ROOT / "data" / "Makera A1S QTC机型校准标定.json"

TOKEN_RE = re.compile(r"\[(red|orange|yellow|green|cyan|blue)\]([\s\S]*?)\[\/(?:\1)?\]|\*\*([\s\S]*?)\*\*", re.I)


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_a1s_qtc_calibration_flow", ROOT / "data" / "build_a1s_qtc_calibration_flow.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


builder = _load_builder()


def _iter_tests(nodes: list[dict]):
    for n in nodes:
        if n.get("type") == "test":
            yield n
        elif n.get("type") == "condition":
            yield from _iter_tests(n.get("then") or [])
            yield from _iter_tests(n.get("else") or [])


def _by_id(flow: dict) -> dict[str, dict]:
    return {t["id"]: t for t in _iter_tests(flow["steps"])}


def _cond_by_id(flow: dict, cid: str) -> dict:
    for n in flow["steps"]:
        if n.get("type") == "condition":
            stack = [n]
            while stack:
                cur = stack.pop()
                if cur.get("id") == cid:
                    return cur
                stack.extend(cur.get("then") or [])
                stack.extend(cur.get("else") or [])
    raise KeyError(cid)


def _parse_segments_join(text: str) -> str:
    out: list[str] = []
    last = 0
    for m in TOKEN_RE.finditer(text):
        out.append(text[last:m.start()])
        out.append(m.group(2) if m.group(1) is not None else m.group(3))
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def test_db_qtc_calibration_installed_and_qtc_json_matches_atc_non_tool_parts():
    conn = sqlite3.connect(f"file:{SEED_DB.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        r22 = conn.execute("SELECT name, station_code, definition_json FROM scripts WHERE id = 22").fetchone()
        names = [r[0] for r in conn.execute("SELECT name FROM scripts WHERE deleted_at IS NULL").fetchall()]
    finally:
        conn.close()
    assert r22 is not None and r22[0] == "Makera A1S QTC机型校准标定"
    assert r22[1] == "002" and names.count("Makera A1S QTC机型校准标定") == 1
    assert "Makera A1S ATC机型校准标定" not in names
    assert json.loads(r22[2])["name"] == "Makera A1S QTC机型校准标定"

    assert ATC_JSON.is_file() and QTC_JSON.is_file()
    atc = json.loads(ATC_JSON.read_text(encoding="utf-8"))
    qtc = json.loads(QTC_JSON.read_text(encoding="utf-8"))
    assert json.loads(r22[2]) == qtc
    assert "steps" in qtc and "definition" not in qtc
    assert qtc["name"] == "Makera A1S QTC机型校准标定"
    assert atc["name"] == "Makera A1S ATC机型校准标定"
    assert qtc["product_model"] == atc["product_model"] == "05-MA_A1S"
    assert qtc["station_code"] == atc["station_code"] == "002"

    compile_script(qtc)
    assert lint_script(compile_script(qtc)) == []
    assert [s["id"] for s in qtc["steps"]] == [s["id"] for s in atc["steps"]]
    assert len(qtc["steps"]) == 42

    # 除换刀分支与说明文案外的所有测试节点动作必须与 ATC 版逐字一致（含 manual_jog、红警、精度判限）
    allowed_diff = {
        "t1_start_detect", "mk2_rotary_360",
        "empty_after_t3_do_loose", "empty_after_t3_already_empty",
    }
    tool_leaf_ids = set()
    for tag, tno in (("t1_start", 1), ("t3_mid", 3), ("t0_probe", 0)):
        tool_leaf_ids.update({f"{tag}_empty_clamp_t{tno}", f"{tag}_switch_clamp_t{tno}", f"{tag}_already_t{tno}"})
    allowed_diff |= tool_leaf_ids

    atc_by = _by_id(atc)
    qtc_by = _by_id(qtc)
    assert set(atc_by) == set(qtc_by)
    for sid, atc_t in atc_by.items():
        if sid in allowed_diff:
            continue
        assert qtc_by[sid] == atc_t, f"非换刀测量项被改动：{sid}"

    # 全 QTC 无 M490、无 M6T、无 change_tool/drop_tool，无任何自动换刀指令
    assert "M490" not in json.dumps(qtc, ensure_ascii=False)
    for t in qtc_by.values():
        for a in t["actions"]:
            assert a.get("operation") not in ("change_tool", "drop_tool")
            cmd = str((a.get("params") or {}).get("command", "")).strip().upper()
            assert not cmd.startswith("M6T")

    # 全部交互提示满足与 ATC 校准版相同的高亮/长度规范
    for st in qtc_by.values():
        for a in st["actions"]:
            if a.get("type") not in ("input", "confirm", "manual_jog"):
                continue
            msg = str(a["message"])
            vis = _parse_segments_join(msg)
            assert vis.strip() and len(vis.strip()) <= 60, (st["id"], vis)
            assert "**" not in vis and not re.search(r"\[/?(red|orange|yellow|green|cyan|blue)\]", vis, re.I)
            assert re.search(TOKEN_RE, msg), (st["id"], msg)


def test_qtc_manual_tool_branches_logic():
    atc = json.loads(ATC_JSON.read_text(encoding="utf-8"))
    qtc = json.loads(QTC_JSON.read_text(encoding="utf-8"))
    q_by = _by_id(qtc)

    for tag, target in (("t1_start", 1), ("t3_mid", 3), ("t0_probe", 0)):
        c1 = _cond_by_id(qtc, f"{tag}_cond_is_target")
        c1_atc = _cond_by_id(atc, f"{tag}_cond_is_target")
        assert c1["condition"] == c1_atc["condition"]
        c2 = _cond_by_id(qtc, f"{tag}_cond_is_empty")
        assert c2["condition"] == {"actual": f"{tag}_st.tool.number", "operator": "equals", "expected": -1}

        al = q_by[f"{tag}_already_t{target}"]
        assert not any(a["type"] in ("input", "confirm", "manual_jog") for a in al["actions"])
        assert any(a.get("actual", "").endswith(".tool.number") and a.get("expected") == target
                   for a in al["actions"] if a.get("type") == "assert")

        # 空刀装目标刀：先准备确认再移间隙位；手动装入弹窗在刀号标记前；刀号只标记 target；夹紧 yes_no 有 assert
        ec = q_by[f"{tag}_empty_clamp_t{target}"]["actions"]
        prep_i = next(i for i, a in enumerate(ec) if a.get("variable") == f"{tag}_qtc_prep")
        goto_i = next(i for i, a in enumerate(ec) if a.get("operation") == "goto")
        load_i = next(i for i, a in enumerate(ec) if a.get("type") == "confirm" and "手动装入" in a.get("message", ""))
        st_tools = [a["params"]["tool"] for a in ec if a.get("operation") == "set_tool_number"]
        first_st = next(i for i, a in enumerate(ec) if a.get("operation") == "set_tool_number")
        assert prep_i < goto_i < load_i < first_st
        assert st_tools == [target]
        j_i = next(i for i, a in enumerate(ec) if a.get("variable") == f"{tag}_manual_clamp_ok")
        assert j_i > first_st and ec[j_i]["input_mode"] == "yes_no"
        assert ec[j_i + 1].get("type") == "assert" and ec[j_i + 1].get("actual") == ec[j_i]["variable"] and ec[j_i + 1].get("expected") == 1

        # 带非目标刀：准备确认在 goto 前；退激光在手动松刀与标 -1 前；手动松刀→标 -1→手动装新刀→标 target；夹紧确认在后
        sw = q_by[f"{tag}_switch_clamp_t{target}"]["actions"]
        s_prep_i = next(i for i, a in enumerate(sw) if a.get("variable") == f"{tag}_qsw_prep")
        s_goto_i = next(i for i, a in enumerate(sw) if a.get("operation") == "goto")
        laser_off_i = next(i for i, a in enumerate(sw) if a.get("operation") == "laser_exit")
        loose_i = next(i for i, a in enumerate(sw) if a.get("type") == "confirm" and "手动松刀并取下旧刀" in a.get("message", ""))
        s_stools_idx = [(i, a["params"]["tool"]) for i, a in enumerate(sw) if a.get("operation") == "set_tool_number"]
        s_load_i = next(i for i, a in enumerate(sw) if a.get("type") == "confirm" and "手动装入" in a.get("message", "") and i > loose_i)
        s_j_i = next(i for i, a in enumerate(sw) if a.get("variable") == f"{tag}_manual_clamp_ok")
        assert s_prep_i < s_goto_i < laser_off_i < loose_i
        assert [t for _, t in s_stools_idx] == [-1, target]
        assert loose_i < s_stools_idx[0][0] < s_load_i < s_stools_idx[1][0] < s_j_i
        assert sw[s_j_i + 1].get("expected") == 1

    un = q_by["empty_after_t3_do_loose"]["actions"]
    assert [a["params"]["tool"] for a in un if a.get("operation") == "set_tool_number"] == [-1]
    u_loose = next(i for i, a in enumerate(un) if a.get("type") == "confirm" and "手动松刀" in a.get("message", ""))
    u_st = next(i for i, a in enumerate(un) if a.get("operation") == "set_tool_number")
    assert u_loose < u_st


def test_qtc_rebuild_from_db_matches_exported_json():
    compiled, _ = builder.build_from_database(str(SEED_DB))
    saved = json.loads(QTC_JSON.read_text(encoding="utf-8"))
    assert compiled == saved


def _seed_sim_protocol(db: Database, export_root: Path) -> None:
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg.update({"transport": "simulator", "version": "0.0.14.0.0.10", "model": "A1S", "local_export_root": str(export_root)})
    with db.transaction() as c:
        c.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))


def _scaled_flow(compiled: dict) -> dict:
    flow = copy.deepcopy(compiled)
    for st in _iter_tests(flow["steps"]):
        for a in st["actions"]:
            if a.get("type") == "sleep":
                a["duration_ms"] = max(5, int(a["duration_ms"]) // 200)
            if a.get("operation") == "signal_check":
                a["params"]["poll_ms"] = 20
    return flow


NUMERIC_INPUTS = {
    "meas_runout": 0.01, "meas_chuck_len": 18.6,
    "meas_sq_x_top": 0.10, "meas_sq_x_bot": 0.14, "meas_sq_y_top": -0.20, "meas_sq_y_bot": -0.14,
    "meas_hx1": 0.0, "meas_hx2": 0.005, "meas_hy1": 0.0, "meas_hy2": 0.006, "meas_hz1": 0.0, "meas_hz2": 0.004,
    "meas_mv_xn_b": 0.0, "meas_mv_xn_a": -0.004, "meas_mv_xp_b": 0.01, "meas_mv_xp_a": 0.005,
    "meas_mv_yn_b": -0.01, "meas_mv_yn_a": -0.007, "meas_mv_yp_b": 0.02, "meas_mv_yp_a": 0.006,
    "meas_mv_zn_b": -0.03, "meas_mv_zn_a": -0.035, "meas_mv_zp_b": 0.04, "meas_mv_zp_a": 0.044,
    "meas_par_x_a": 0.20, "meas_par_x_b": 0.28, "meas_par_y_a": -0.10, "meas_par_y_b": -0.03,
    "meas_x_recheck": 0.02,
}


@pytest.mark.parametrize("start_tool", [-1, 1, 2])
def test_qtc_full_flow_sim_never_sends_auto_tool_commands(tmp_path, monkeypatch, start_tool: int):
    db_path = tmp_path / f"qtc-sim-{start_tool}.db"
    export_root = tmp_path / f"qtc-export-{start_tool}"
    db = Database(db_path)
    db.initialize()
    _seed_sim_protocol(db, export_root)

    qtc_flow = json.loads(QTC_JSON.read_text(encoding="utf-8"))
    compiled = builder.atc_cal.compile_for_db(str(db_path), qtc_flow)
    now = utc_now()
    with db.transaction() as c:
        cur = c.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, ?, '002', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], compiled["product_model"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    orig_init = CarveraDeviceSim.__init__
    orig_send = CarveraProtocol.send
    orig_req = CarveraProtocol._request
    orig_exec = CarveraProtocol.execute
    commands: list[str] = []
    exec_ops: list[str] = []
    stats = {"blocks": 0}
    blocks = {"G91G1X30F300": ("X", 8.0, 22), "G91G1Y30F300": ("Y", 8.0, 23), "G91G1Z-20F200": ("Z", -8.0, 24)}

    def wrapped_init(self, config):
        orig_init(self, config)
        self.tool_number = start_tool
        self.clamp_status = "LOOSED" if start_tool == -1 else "CLAMPED"

    def sim_send(self, data, encoding=None, options=None):
        res = orig_send(self, data, encoding, options)
        cmd = str(data).strip()
        commands.append(cmd)
        if cmd in blocks:
            axis, delta, code = blocks[cmd]
            dev = self._io.device
            dev.mpos[axis] += delta
            dev.state = "Alarm"
            dev.halt_reason = code
            dev.block_test_alarm = True
            stats["blocks"] += 1
        return res

    def sim_exec(self, operation, params):
        exec_ops.append(operation)
        if operation == "diagnose":
            res = orig_exec(self, operation, params)
            if getattr(self._io, "device", None) is not None and getattr(self._io.device, "block_test_alarm", False):
                res = {**res, "estop": 0}
            return res
        if operation == "reset" and getattr(self._io, "device", None) is not None:
            self._io.device.block_test_alarm = False
        return orig_exec(self, operation, params)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    def sim_wire_request(self, data, *args, **kwargs):
        commands.append(str(data).strip())
        return orig_req(self, data, *args, **kwargs)

    monkeypatch.setattr(CarveraProtocol, "send", sim_send)
    monkeypatch.setattr(CarveraProtocol, "_request", sim_wire_request)
    monkeypatch.setattr(CarveraProtocol, "execute", sim_exec)

    snapshot = _scaled_flow(compiled)
    run_id = new_id("run")
    sn = "A1SQTC0100018"
    with db.transaction() as c:
        c.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)", (sn, compiled["product_model"], now))
        c.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, ?, 1, ?, '002', 'tester', 'RUNNING', 1, 0, ?)",
            (run_id, sn, compiled["product_model"], script_id, json_dumps(snapshot), now),
        )

    tests_by_id = _by_id(snapshot)
    executor = ExecutorClass(db)
    stop = threading.Event()
    counts = {"numeric": 0, "manual_jog": 0, "manual_tool_prompt": 0}
    failures: list[str] = []
    errors: list[str] = []

    def answer_loop():
        seen = set()
        try:
            while not stop.is_set():
                for item in executor.interaction_states(run_id):
                    if item["id"] in seen:
                        continue
                    seen.add(item["id"])
                    kind = item["kind"]
                    msg = str(item.get("message", ""))
                    if kind == "manual_jog":
                        executor.manual_jog(run_id, item["id"], "status", {})
                        executor.interaction_response(run_id, item["id"], "manual_jog", None)
                        counts["manual_jog"] += 1
                    elif kind in ("confirm", "camera_view"):
                        if "手动装入" in msg or "手动松刀" in msg:
                            counts["manual_tool_prompt"] += 1
                        executor.interaction_response(run_id, item["id"], kind, None)
                    elif kind in ("retry_ask", "continue_ask"):
                        failures.append(msg)
                        executor.interaction_response(run_id, item["id"], "skip" if kind == "retry_ask" else "continue", None)
                    elif kind == "input":
                        step_id = str(item.get("item_path", "")).split("/")[-1]
                        ins = [a for a in tests_by_id.get(step_id, {}).get("actions", []) if a.get("type") == "input"]
                        matched = next((a for a in ins if a["message"] == msg), None) or next(
                            (a for a in ins if msg.startswith(str(a["message"]).split("${")[0])), None
                        )
                        assert matched is not None, (step_id, msg)
                        if item.get("input_mode") == "yes_no" or matched.get("input_mode") == "yes_no":
                            val: object = 1
                        else:
                            val = NUMERIC_INPUTS[matched["variable"]]
                            counts["numeric"] += 1
                        executor.interaction_response(run_id, item["id"], "input", val)
                time.sleep(0.04)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    th = threading.Thread(target=answer_loop, daemon=True)
    th.start()
    try:
        executor._run_safely(run_id)
    finally:
        stop.set()
        th.join(timeout=3)

    run = db.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    rows = db.all("SELECT item_id, status FROM test_items WHERE run_id = ?", (run_id,))
    failed = [tuple(r) for r in rows if r["status"] != "PASS"]
    assert not errors and not failures and not failed and run["status"] == "PASS", (errors, failures, failed, run["error"])

    auto_cmds = [c for c in commands if "M490" in c or c.upper().startswith("M6T")]
    assert not auto_cmds, f"QTC 真机指令流不应出现自动松拉刀/换刀指令：{auto_cmds}"
    assert "change_tool" not in exec_ops and "drop_tool" not in exec_ops
    assert "set_tool_number" in exec_ops
    assert any(c.startswith("M493.2T") for c in commands), "应通过 M493.2 做手动换刀后的刀号标记"
    assert counts["numeric"] == 29 and counts["manual_jog"] == 13 and stats["blocks"] == 3
    assert counts["manual_tool_prompt"] >= 3

    executed = {str(r["item_id"]).split("/")[-1] for r in rows}
    if start_tool == -1:
        assert "t1_start_empty_clamp_t1" in executed
    elif start_tool == 1:
        assert "t1_start_already_t1" in executed
    else:
        assert "t1_start_switch_clamp_t1" in executed
    for bid in ("t3_mid_switch_clamp_t3", "empty_after_t3_do_loose", "t0_probe_empty_clamp_t0", "mk4_flatness"):
        assert bid in executed

    sn7 = "0100018"
    archived = export_root / "x_calidata" / sn7 / f"{sn7}直线度补偿.txt"
    assert archived.is_file() and "M376 Total Points:" in archived.read_text(encoding="utf-8")
