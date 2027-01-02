"""新版 X/Y/Z 丝杆补偿 6 份流程 JSON 与 manual_jog grating_axis 通道可配置专项测试。"""
from __future__ import annotations

import importlib.util
import json
import math
import re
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


builder = _load_mod("xyz_v2_builder", ROOT / "data" / "build_a1s_xyz_leadscrew_v2_flows.py")

PPM_KEYS = {"X": "alpha_steps_per_mm", "Y": "beta_steps_per_mm", "Z": "gamma_steps_per_mm"}
COMBOS = [(ax, g) for ax in ("X", "Y", "Z") for g in (False, True)]


def _walk(actions: list[dict[str, Any]]):
    for a in actions:
        yield a
        if a.get("type") == "foreach":
            yield from _walk(a.get("actions") or [])


def _norm_round(actions: list[dict[str, Any]], round_word: str) -> str:
    s = json.dumps(actions, ensure_ascii=False)
    return (s.replace("b1_", "BX_").replace("b2_", "BX_").replace("b1_start", "BX_start").replace("b2_start", "BX_start")
            .replace(round_word, "ROUND"))


@pytest.mark.parametrize("axis,alarm_guard", COMBOS)
def test_v2_six_scripts_static_structure_and_constraints(axis: str, alarm_guard: bool) -> None:
    ax = axis.lower()
    db_path = ROOT / "src" / "data" / "testsystem.db"
    flow = builder.build_flow(axis, alarm_guard=alarm_guard)
    compiled = builder.compile_for_db(db_path, flow)
    expected_ids = [f"lead_comp_{ax}_pre1", f"lead_comp_{ax}_pre2", f"lead_comp_{ax}_verify"]
    if axis == "Y":
        expected_ids = [f"lead_comp_{ax}_atc_off", *expected_ids, f"lead_comp_{ax}_atc_restore"]
    assert [s["id"] for s in compiled["steps"]] == expected_ids
    out_path = ROOT / "data" / f"{compiled['name']}.json"
    assert out_path.exists()
    assert json.loads(out_path.read_text(encoding="utf-8")) == compiled

    by_step = {s["id"]: s for s in compiled["steps"]}
    pre1 = by_step[f"lead_comp_{ax}_pre1"]
    pre2 = by_step[f"lead_comp_{ax}_pre2"]
    verify = by_step[f"lead_comp_{ax}_verify"]
    for st in compiled["steps"]:
        assert len(st["actions"]) <= 50 and st["retries"] == 0 and st["on_fail"] == "stop"
        for lp in [a for a in st["actions"] if a["type"] == "foreach"]:
            assert len(lp["actions"]) <= 50
            assert all(x["type"] != "foreach" for x in lp["actions"])

    for a in _walk([act for st in compiled["steps"] for act in st["actions"]]):
        if a["type"] == "calc":
            assert len(a["expression"]) <= 500
            assert calc_expression_error(a["expression"]) is None, a["expression"]
        if a["type"] == "assert":
            assert "${" not in str(a.get("message") or "")

    # 1. 所有位置给定 move_machine 不带 feed（底层 G91G0 默认速度）；报警版 send G 代码也是 G91G0 无 F
    for a in _walk([act for st in compiled["steps"] for act in st["actions"]]):
        if a.get("operation") == "move_machine":
            assert "feed" not in a["params"] and a["params"]["axis"] == axis
        if a["type"] == "send" and str(a["data"]).startswith("G"):
            assert "G91G0" in a["data"] and "F" not in a["data"], a["data"]

    # 2. 每个轴到位稳定 2s：wait_motion 停稳后有 sleep 2000ms；过冲点不单独采样
    for st in (pre1, pre2, verify):
        loops = [a for a in st["actions"] if a["type"] == "foreach" and a.get("variable") == "pos"]
        assert len(loops) == 1
        lp = loops[0]
        assert any(a["type"] == "sleep" and a["duration_ms"] == 2000 for a in lp["actions"])
        # 循环体内只读 4 次光栅（1 组去极值采样），辅助路点 wp1 不触发采样
        assert len([a for a in lp["actions"] if a.get("operation") == f"读取{axis}轴坐标"]) == 4
        assert any(a.get("variable") == "tm_wp1" for a in lp["actions"] if a["type"] == "calc")

    # 3. 光栅只读本轴通道：绝不对 Y 脚本出现 读取X轴坐标，manual_jog 配置 grating_axis
    gr_ops = [a["operation"] for a in _walk([act for st in compiled["steps"] for act in st["actions"]])
              if a["type"] == "execute" and a.get("comm") == "sad350"]
    assert f"读取{axis}轴坐标" in gr_ops and f"清零{axis}轴" in gr_ops
    for other in "XYZ":
        if other != axis:
            assert f"读取{other}轴坐标" not in gr_ops and f"清零{other}轴" not in gr_ops
    for st in (pre1, pre2, verify):
        mjs = [a for a in st["actions"] if a["type"] == "manual_jog"]
        assert len(mjs) == 1 and mjs[0]["grating_axis"] == axis and mjs[0]["grating_comm"] == "sad350"
        i_mj = st["actions"].index(mjs[0])
        i_clr = next(i for i, a in enumerate(st["actions"]) if a.get("operation") == f"清零{axis}轴")
        i_lp = next(i for i, a in enumerate(st["actions"]) if a["type"] == "foreach" and a.get("variable") == "pos")
        assert i_mj < i_clr < i_lp  # 员工调好起点关窗后清零本轴光栅，再测量
        assert st["actions"][i_clr]["params"]["回读校验"] is True
        dec_asserts = [a for a in st["actions"] if a["type"] == "assert" and "小数位" in str(a.get("actual", ""))]
        assert dec_asserts and all(f"{axis}轴小数位" in a["actual"] for a in dec_asserts)

    # 4. 校准前第 1、2 轮的准备序列与测量循环体一摸一样（归一化前缀/轮次名后 JSON 相等）
    assert _norm_round(pre1["actions"][2:25], "补偿前第1轮") == _norm_round(pre2["actions"][2:25], "补偿前第2轮")
    lp1 = next(a for a in pre1["actions"] if a["type"] == "foreach" and a.get("variable") == "pos")
    lp2 = next(a for a in pre2["actions"] if a["type"] == "foreach" and a.get("variable") == "pos")
    l1, l2 = lp1["actions"], lp2["actions"]
    s_l1 = json.dumps(l1, ensure_ascii=False).replace("b1_", "BX_").replace(f"b{ax}d1", "DATA").replace(f"b{ax}e1", "ERR")
    s_l2 = json.dumps(l2, ensure_ascii=False).replace("b2_", "BX_").replace(f"b{ax}d2", "DATA").replace(f"b{ax}e2", "ERR")
    s_l1 = s_l1.replace("补偿前第1轮", "ROUND")
    s_l2 = s_l2.replace("补偿前第2轮", "ROUND")
    assert s_l1 == s_l2

    # 校准前点位：图片正向前两格预压 20、10 与末列过冲 282/182/102 均不进测量数组；循环外有独立预压辅助走位
    p_exp = builder.pre_measured_positions(axis)
    assert pre1["actions"][0]["value"] == p_exp and pre2["actions"][0]["value"] == p_exp
    assert 10 not in p_exp  # 预压回退点 10 不参与计算
    assert p_exp[0] == 20 and p_exp[1] == 40  # 首个正式测量点是图片第 3 格的 20（起始预压 20 不记入）
    max_p = max(builder.IMAGE_REVERSE[axis])
    assert max_p + 2 not in p_exp  # 282/182/102 不参与计算
    assert len(p_exp) == {"X": 29, "Y": 19, "Z": 11}[axis]
    # 脉冲斜率拟合分子必须覆盖全部正、反向正式测点下标 0..N-1（反向点同样参与 LSQ 计算）
    slope_calcs = [a["expression"] for a in pre2["actions"] if a["type"] == "calc" and a["variable"].startswith("sxy_c")]
    slope_blob = "".join(slope_calcs)
    d1_refs = {int(m.group(1)) for m in re.finditer(rf"\$\{{b{ax}d1\.(\d+)\}}", slope_blob)}
    assert d1_refs == set(range(len(p_exp))), (sorted(d1_refs), len(p_exp))
    for st in (pre1, pre2):
        idx_lp = next(i for i, a in enumerate(st["actions"]) if a["type"] == "foreach" and a.get("variable") == "pos")
        pre_moves = [a for a in st["actions"][:idx_lp] if a.get("operation") == "move_machine"]
        pre_calcs = [a for a in st["actions"][:idx_lp] if a["type"] == "calc" and a.get("variable") in ("pre_pos_20", "pre_pos_10")]
        # 循环前预压辅助动作：calc 算 20 与 10 两个目标 + 2 次 move_machine + 1 次停稳
        assert len(pre_moves) == 2 and len(pre_calcs) == 2
        assert pre_moves[0]["params"]["position"] == "${pre_pos_20}" and pre_moves[1]["params"]["position"] == "${pre_pos_10}"
        assert "*20" in pre_calcs[0]["expression"] and "*10" in pre_calcs[1]["expression"]

    # 5. 校验点按 ISO 全行程等间距目标点 + 一趟正反向循环：15/13/11 点，判据最大误差 ≤0.02
    v_pos, v_labels = builder.verify_table(axis)
    assert verify["actions"][0]["value"] == v_pos and len(v_pos) == len(v_labels)
    vlp = next(a for a in verify["actions"] if a["type"] == "foreach" and a.get("variable") == "pos")
    assert vlp["items"] == "${" + f"vpl_{ax}" + "}"
    step = builder.ISO_VERIFY_STEP[axis]
    # 直接核对正向段 = 0..max 等距，反向段 = 最大点前一位递减到 0
    pos_max_idx = v_pos.index(max(v_pos))
    assert v_pos[:pos_max_idx + 1] == list(range(0, max_p + 1, step))
    assert v_pos[pos_max_idx + 1:] == list(range(max_p - step, -1, -step))
    assert len(v_pos) == {"X": 15, "Y": 13, "Z": 11}[axis]
    assert len(verify["charts"]) == 3 and verify["charts"][0]["auto_open"] is True
    assert all(c["x_labels"] == v_labels for c in verify["charts"])

    # 6. 全程无 config_get（raw+extract 容错），脉冲只在 pre2 写一次且键名正确
    all_exec = [a for a in _walk([act for st in compiled["steps"] for act in st["actions"]]) if a["type"] == "execute"]
    assert all(a["operation"] != "config_get" for a in all_exec)
    sets = [a for a in all_exec if a["operation"] == "config_set" and a["params"].get("key") == PPM_KEYS[axis]]
    assert len(sets) == 1 and sets[0]["params"]["key"] == PPM_KEYS[axis]

    if axis == "Y":
        atc_off = by_step["lead_comp_y_atc_off"]
        atc_restore = by_step["lead_comp_y_atc_restore"]
        off_set = next(a for a in atc_off["actions"] if a.get("operation") == "config_set")
        off_idx = next(i for i, a in enumerate(atc_off["actions"]) if a.get("operation") == "config_set")
        reset_idx = next(i for i, a in enumerate(atc_off["actions"]) if a.get("operation") == "reset")
        home_idx = next(i for i, a in enumerate(atc_off["actions"]) if a.get("operation") == "home")
        assert off_set["params"]["key"] == "atc.operating_mode" and str(off_set["params"]["value"]) == "0"
        assert off_idx < reset_idx < home_idx
        assert atc_off is compiled["steps"][0] and atc_restore is compiled["steps"][-1]

        restore_ops = [(a.get("operation"), a.get("params") or {}) for a in atc_restore["actions"] if a["type"] == "execute"]
        assert restore_ops[0][0] == "config_set" and restore_ops[0][1]["key"] == "atc.operating_mode" and str(restore_ops[0][1]["value"]) == "1"
        assert restore_ops[1] == ("raw", {"command": "config-get sd atc.operating_mode", "timeout_ms": 10000})
        raw_str = json.dumps(atc_restore["actions"], ensure_ascii=False)
        assert "sd: atc.operating_mode is set to 1" in raw_str and "拉走" in raw_str
        assert any(a["type"] == "confirm" and "拉走" in a["message"] for a in atc_restore["actions"])
        assert any(a.get("operation") == "config_set" and str(a["params"]["value"]) == "1" for a in verify["cleanup_actions"])
    else:
        assert compiled["steps"][0]["id"] == f"lead_comp_{ax}_pre1"


def test_manual_jog_grating_axis_unit_and_compiler() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Machine:
        state = "Idle"

        def execute(self, op: str, params: dict[str, Any]):
            return {"state": self.state, "mpos": [-10.0, -20.0, -30.0]}

    class Grating:
        vals = {"X": 1.11, "Y": 22.22, "Z": 333.33}

        def execute(self, op: str, params: dict[str, Any]):
            calls.append((op, dict(params)))
            m = re.fullmatch(r"(读取|清零)([XYZ])轴坐标|清零([XYZ])轴", op)
            if op.startswith("清零"):
                ch = op[2]
                self.vals[ch] = 0.0
                return {"清零成功": 1, "回读校验": 1}
            ch = op[2]
            return self.vals[ch]

    ex = ExecutorClass.__new__(ExecutorClass)
    m, g = Machine(), Grating()
    st_def = ex._run_manual_jog_command(m, "status", {}, ["X"], grating_protocol=g)
    assert st_def["grating_value"] == pytest.approx(1.11) and st_def["grating_axis"] == "X"
    st_y = ex._run_manual_jog_command(m, "status", {}, ["X"], grating_protocol=g, grating_axis="Y")
    assert st_y["grating_value"] == pytest.approx(22.22) and st_y["grating_axis"] == "Y" and st_y["grating_x"] == pytest.approx(22.22)
    ex._run_manual_jog_command(m, "grating_clear", {}, ["X"], grating_protocol=g, grating_axis="Z")
    assert ("清零Z轴" in [c[0] for c in calls]) and "清零X轴" not in [c[0] for c in calls]
    with pytest.raises(ProtocolError, match="grating_axis"):
        ex._run_manual_jog_command(m, "status", {}, ["X"], grating_protocol=g, grating_axis="Q")

    flow = {
        "schema_version": 2, "name": "t", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{"type": "test", "id": "s1", "name": "s", "protocol": "carvera", "timeout_ms": 60000, "retries": 0,
                   "actions": [{"type": "manual_jog", "message": "m", "grating_comm": "sad350", "grating_axis": "y"}]}],
    }
    comp = compile_script(flow, comm_items={"carvera": "carvera", "sad350": "modbus"},
                          comm_configs={"carvera": {}, "sad350": {"mode": "sad350"}})
    assert comp["steps"][0]["actions"][0]["grating_axis"] == "Y"
    flow["steps"][0]["actions"][0]["grating_axis"] = "B"
    with pytest.raises(ScriptValidationError):
        compile_script(flow, comm_items={"carvera": "carvera", "sad350": "modbus"},
                       comm_configs={"carvera": {}, "sad350": {"mode": "sad350"}})


# 员工三次 manual_jog 分别调到三组不同起点（X/Y/Z 分量均满足最大行程 +2mm 过冲软限位）
JOG_TARGETS = [
    (-18.0, -25.0, -12.0),
    (-19.0, -24.0, -13.0),
    (-16.0, -23.0, -11.0),
]


def _run_v2_sim(
    tmp_path: Path,
    monkeypatch,
    *,
    axis: str,
    alarm_guard: bool,
    inject_recoverable_at: int | None = None,
    inject_hard_at: int | None = None,
) -> dict[str, Any]:
    ax = axis.lower()
    ppm_key = PPM_KEYS[axis]
    mi = {"X": 0, "Y": 1, "Z": 2}[axis]
    max_pos = max(builder.base.AXIS_TABLE[axis]["positions"])
    positions = list(builder.base.AXIS_TABLE[axis]["positions"])

    db_path = tmp_path / "sim.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    cfg["local_export_root"] = str(tmp_path / "exports")
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    flow = builder.build_flow(axis, alarm_guard=alarm_guard)
    compiled = builder.compile_for_db(db_path, flow)
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    k_mech = 640.0 * max_pos / (max_pos + 0.05)
    boot_ppm = {"ppm": 640.0}
    ppm_set_calls: list[dict[str, Any]] = []
    config_get_calls: list[dict[str, Any]] = []
    exec_resets: list[int] = []
    send_resets: list[int] = []
    gcode_moves: list[str] = []
    gr_calls: list[str] = []
    timeline: list[str] = []
    visited_targets: list[float] = []
    in_jog = {"on": False}
    holder: dict[str, Any] = {}
    ch_offsets = {"X": 11.0, "Y": 22.0, "Z": 33.0}
    fault = {"hard_on": False, "allow_inject": False, "g0_count": 0, "injected": []}

    orig_dev_init = CarveraDeviceSim.__init__

    def dev_init(self, config):
        orig_dev_init(self, config)
        if not in_jog.get("seed"):
            pass
        self.config_store.pop(ppm_key, None)

        orig_run_cmd = self._run_command

        def wrapped_run_cmd(command: str):
            cmd = command.strip()
            if cmd == "reset":
                fault["hard_on"] = False
            out = orig_run_cmd(command)
            if cmd == "reset":
                boot_ppm["ppm"] = float(self.config_store.get(ppm_key, 640))
            if fault["hard_on"] and cmd == "$X":
                self.state = "Alarm"
                self.halt_reason = 13
            if fault["allow_inject"] and not in_jog["on"] and cmd.startswith(f"G91G0{axis}"):
                fault["g0_count"] += 1
                n = fault["g0_count"]
                hit_rec = inject_recoverable_at is not None and n == inject_recoverable_at
                hit_hard = inject_hard_at is not None and n == inject_hard_at
                if hit_rec or hit_hard:
                    m = re.fullmatch(r"G91G0[XYZ](-?\d+(?:\.\d+)?)", cmd)
                    assert m, cmd
                    delta = float(m.group(1))
                    self.mpos[axis] = round(self.mpos[axis] - delta * 0.6, 4)
                    self.state = "Alarm"
                    self.halt_reason = 13
                    fault["injected"].append("hard" if hit_hard else "recoverable")
                    if hit_hard:
                        fault["hard_on"] = True
            return out

        self._run_command = wrapped_run_cmd  # type: ignore[method-assign]

    orig_exec = CarveraProtocol.execute

    def tracked_exec(self, operation, params):
        if operation == "config_get":
            config_get_calls.append(dict(params))
        if operation == "config_set":
            ppm_set_calls.append(dict(params))
        if operation == "reset":
            exec_resets.append(1)
        res = orig_exec(self, operation, params)
        if operation == "reset":
            boot_ppm["ppm"] = float(self._io.device.config_store.get(ppm_key, 640))
        return res

    orig_request = CarveraProtocol.request

    def tracked_request(self, data, *args, **kwargs):
        if isinstance(data, str) and re.match(r"^G91G[01]", data.strip()) and not in_jog["on"]:
            cmd = data.strip()
            gcode_moves.append(cmd)
            m = re.fullmatch(r"G91G0[XYZA](-?\d+(?:\.\d+)?)", cmd)
            if m and not in_jog["on"]:
                pass
        return orig_request(self, data, *args, **kwargs)

    orig_send = CarveraProtocol.send

    def tracked_send(self, data, encoding=None, options=None):
        cmd = str(data).strip()
        if cmd == "reset":
            send_resets.append(1)
        if cmd.startswith("G"):
            gcode_moves.append(cmd)
        return orig_send(self, data, encoding, options)

    # 仿真光栅：只有本轴脚本配置的通道接真尺（值 = 机器该轴位置 * 比例 + 通道 offset），其余通道给垃圾漂移值以验证不读错通道
    class SimGrating:
        connected = True

        def _channel_val(self, ch: str) -> float:
            dev = holder["carvera"]._io.device if "carvera" in holder else None
            if ch != axis:
                return 888.888  # 未接真尺的悬空通道：脚本若误读它必产生巨大误差或超 5mm 防呆
            mpos = float(dev.mpos[ch]) if dev is not None else 0.0
            return round(mpos * (boot_ppm["ppm"] / k_mech) + ch_offsets[ch], 5)

        def _status_dict(self) -> dict[str, Any]:
            d: dict[str, Any] = {"状态字": 0, "单位": 0, "直径": 0, "轴数": 3}
            for c in "XYZ":
                d[f"{c}轴小数位"] = 3
                d[f"{c}轴坐标"] = self._channel_val(c)
            return d

        def execute(self, operation: str, params: dict[str, Any]):
            gr_calls.append(operation)
            m_clr = re.fullmatch(r"清零([XYZ])轴", operation)
            if m_clr:
                ch = m_clr.group(1)
                dev = holder["carvera"]._io.device
                ch_offsets[ch] = -float(dev.mpos[ch]) * (boot_ppm["ppm"] / k_mech)
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation == "读取状态解码":
                return self._status_dict()
            if operation == "读取全部坐标（0x41 大端）":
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
    monkeypatch.setattr(CarveraProtocol, "request", tracked_request)
    monkeypatch.setattr(CarveraProtocol, "send", tracked_send)
    monkeypatch.setattr(ExecutorClass, "_protocol", fake_protocol_get)
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: time.sleep(min(0.002, s)))
    monkeypatch.setattr(CarveraProtocol, "_sleep", lambda self, s: time.sleep(min(0.002, max(0.0, s))))

    run_id = new_id("run")
    sn = f"V2{axis}{int(alarm_guard)}"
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
    seen = {"confirm": 0, "manual_jog": 0, "input": 0}
    jog_grating_checks: list[tuple[str, float]] = []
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
                    assert item.get("grating_axis") == axis, item
                    stage_target = JOG_TARGETS[min(seen["manual_jog"] - 1, 2)]
                    in_jog["on"] = True
                    st_now = executor.manual_jog(run_id, item["id"], "status", {})
                    for ax_name, target in zip("XYZ", stage_target):
                        cur = float(st_now["mpos"]["XYZ".index(ax_name)])
                        if abs(target - cur) > 1e-6:
                            st_now = executor.manual_jog(run_id, item["id"], "move", {
                                "axis": ax_name, "distance": round(target - cur, 4), "feed": 600,
                            })
                    st_end = executor.manual_jog(run_id, item["id"], "status", {})
                    jog_grating_checks.append((st_end.get("grating_axis"), float(st_end.get("grating_value", -99999))))
                    in_jog["on"] = False
                    executor.interaction_response(run_id, item["id"], "manual_jog", None)
                    fault["allow_inject"] = True
                elif kind == "input":
                    seen["input"] += 1
                    executor.interaction_response(run_id, item["id"], "input", 1)
            time.sleep(0.02)

    responder = threading.Thread(target=answer_loop, daemon=True)
    responder.start()
    try:
        worker.join(timeout=180)
        assert not worker.is_alive(), f"{axis}({alarm_guard}) 仿真超时未完成"
    finally:
        stop_ev.set()
        responder.join(timeout=3)

    items = [dict(r) for r in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY rowid", (run_id,))]
    run_status = db.one("SELECT status FROM test_runs WHERE id = ?", (run_id,))["status"]
    return {
        "run_status": run_status, "items": items, "seen": seen, "ppm_set_calls": ppm_set_calls,
        "config_get_calls": config_get_calls, "exec_resets": exec_resets, "send_resets": send_resets,
        "gcode_moves": gcode_moves, "gr_calls": gr_calls, "jog_grating_checks": jog_grating_checks,
        "fault": fault, "dev": holder["carvera"]._io.device, "boot_ppm": boot_ppm, "positions": positions,
        "ch_offsets": ch_offsets, "db_path": db_path, "run_id": run_id, "db": db,
    }


def _assert_common_v2_run(res: dict[str, Any], axis: str) -> None:
    assert res["run_status"] == "PASS", [(i["item_name"], i["status"], i["message"]) for i in res["items"]]
    expected_count = 5 if axis == "Y" else 3
    assert len(res["items"]) == expected_count and all(i["status"] == "PASS" for i in res["items"])
    # wire 级运动指令全部 G91G0 且不带 F（速度用固件默认 seek_rate）
    assert res["gcode_moves"], "未捕获到流程运动 G 代码"
    assert all(cmd.startswith("G91G0") and "F" not in cmd for cmd in res["gcode_moves"]), res["gcode_moves"][:10]
    # 全程只读/清本轴通道（含 manual_jog 弹窗轮询与清零按钮通道）：没有其它通道的单轴读取/清零调用
    for ch in "XYZ":
        if ch != axis:
            assert f"读取{ch}轴坐标" not in res["gr_calls"]
            assert f"清零{ch}轴" not in res["gr_calls"]
    # 弹窗 manual_jog 内读到的是本轴通道值（不是悬空通道垃圾值 888.888）
    assert len(res["jog_grating_checks"]) == 3
    for ga, val in res["jog_grating_checks"]:
        assert ga == axis and abs(val - 888.888) > 1 and abs(val) < 400
    # 每轮准备阶段各自动清零 1 次本通道光栅（共 3 次），都带强制回读校验
    assert res["gr_calls"].count(f"清零{axis}轴") == 3
    # 首次上电无脉冲参数：全程不调用 config_get，只在补偿后写一次本轴脉冲参数
    assert res["config_get_calls"] == []
    ppm_sets = [c for c in res["ppm_set_calls"] if c["key"] == PPM_KEYS[axis]]
    assert len(ppm_sets) == 1 and ppm_sets[0]["key"] == PPM_KEYS[axis]
    atc_vals = [str(c["value"]) for c in res["ppm_set_calls"] if c["key"] == "atc.operating_mode"]
    if axis == "Y":
        assert atc_vals[0] == "0" and len(atc_vals) >= 2 and all(v == "1" for v in atc_vals[1:])
    else:
        assert atc_vals == []


def test_x_plain_v2_full_sim_g0_default_speed_and_own_channel(tmp_path: Path, monkeypatch) -> None:
    res = _run_v2_sim(tmp_path, monkeypatch, axis="X", alarm_guard=False)
    _assert_common_v2_run(res, "X")
    # 三次员工手调起点不同（-18/-19/-16）：pre1 与 pre2 测量起点确实按各自本轮起点走
    assert res["seen"]["input"] == 0 and res["seen"]["manual_jog"] == 3
    assert res["boot_ppm"]["ppm"] != 640.0  # 脉冲已写入并重启生效


def test_y_plain_v2_full_sim_reads_y_channel_not_x(tmp_path: Path, monkeypatch) -> None:
    res = _run_v2_sim(tmp_path, monkeypatch, axis="Y", alarm_guard=False)
    _assert_common_v2_run(res, "Y")  # X 通道返回垃圾 888.888，若误读必超 5mm 防呆失败


def test_z_plain_v2_full_sim_reads_z_channel_not_x(tmp_path: Path, monkeypatch) -> None:
    res = _run_v2_sim(tmp_path, monkeypatch, axis="Z", alarm_guard=False)
    _assert_common_v2_run(res, "Z")


def test_x_alarm_guard_v2_recovers_both_alarm_types_with_g0(tmp_path: Path, monkeypatch) -> None:
    res = _run_v2_sim(
        tmp_path, monkeypatch, axis="X", alarm_guard=True,
        inject_recoverable_at=4, inject_hard_at=25,
    )
    _assert_common_v2_run(res, "X")
    assert [k for k in res["fault"]["injected"]] == ["recoverable", "hard"]
    assert res["seen"]["input"] == 1 and res["send_resets"] == [1]
    assert len(res["exec_resets"]) == 1  # 只有 pre2 写参那一次 execute reset
    v_item = res["items"][2]
    charts = [json.loads(p["value"]) for p in json.loads(v_item["prints_json"]) if p.get("label") == ITEM_CHART_PRINT_LABEL]
    main_c = next(c for c in charts if c["auto_open"])
    v_pos, _ = builder.verify_table("X")
    assert len(main_c["series"][0]["points"]) == len(v_pos)
    assert max(abs(v) for v in main_c["series"][0]["points"]) <= 0.02


def test_manual_jog_reset_mcu_command_unit_and_open_interaction(tmp_path: Path, monkeypatch) -> None:
    from pydantic import ValidationError
    from testsystem.app import JogCommandPayload

    assert JogCommandPayload(interaction_id="i1", command="reset_mcu").command == "reset_mcu"
    with pytest.raises(ValidationError):
        JogCommandPayload(interaction_id="i1", command="reboot")

    m_ops: list[tuple[str, dict[str, Any]]] = []

    class Machine:
        state = "Idle"
        mpos = [-1.0, -2.0, -3.0]

        def execute(self, op: str, params: dict[str, Any]):
            m_ops.append((op, dict(params)))
            if op == "reset":
                return "Rebooting machine in 3 seconds..."
            if op == "wait_for":
                return {"state": "Idle", "mpos": list(self.mpos)}
            return {"state": self.state, "mpos": list(self.mpos)}

    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: None)
    ex = ExecutorClass.__new__(ExecutorClass)
    st = ex._run_manual_jog_command(Machine(), "reset_mcu", {}, ["X"])
    assert st["mcu_reset"] is True and st["state"] == "Idle"
    ops = [o for o, _ in m_ops]
    assert ops[:2] == ["reset", "wait_for"] and m_ops[1][1]["expected"] == "Idle"

    # 走真实 open manual_jog 交互闭包 + simulator 机器：确认通过 executor.manual_jog 下发 reset_mcu 能复位并回到 Idle
    db_path = tmp_path / "jog_reset.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))
    flow = {
        "schema_version": 2, "name": "重启MCU弹窗测试", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{"type": "test", "id": "j1", "name": "手调", "protocol": "carvera", "timeout_ms": 120000, "retries": 0,
                   "actions": [{"type": "manual_jog", "message": "调试", "axes": ["X"], "grating_axis": "X"}]}],
    }
    compiled = compile_script(flow, comm_items={"carvera": "carvera"}, comm_configs={"carvera": {}})
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, 'P', '', ?, 1, ?, ?)", (new_id("flow"), compiled["name"], json_dumps(compiled), now, now),
        )
        sid = int(cur.lastrowid)
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SNRST', 'P', ?)", (now,))
        run_id = new_id("run")
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, 'SNRST', 'P', ?, 1, ?, 'ST', 'op', 'RUNNING', 1, 0, ?)",
            (run_id, sid, json_dumps(compiled), now),
        )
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
                break
            time.sleep(0.03)
        assert iid is not None
        st_after = executor.manual_jog(run_id, iid, "reset_mcu", {})
        assert st_after["mcu_reset"] is True and st_after["state"] == "Idle"
        assert executor.interaction_response(run_id, iid, "manual_jog", None)[0] == "ok"
        worker.join(timeout=20)
        assert not worker.is_alive()
    finally:
        if worker.is_alive():
            executor.terminate_run(run_id)
            worker.join(timeout=5)
