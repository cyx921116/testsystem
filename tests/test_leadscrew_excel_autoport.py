"""丝杆补偿失败兜底写 Excel、Excel 清区覆盖与 SAD350 光栅串口自动识别测试。"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from testsystem.carvera import CarveraDeviceSim
from testsystem.comm_resources import resource_key
from testsystem.database import Database
from testsystem.excel_table import write_excel_file
from testsystem.executor import TestExecutor as ExecutorClass
import testsystem.executor as executor_module
from testsystem.hubsync.ingest import _attachment_paths_from_value
from testsystem.protocols import CarveraProtocol, ProtocolError
from testsystem.sad350 import OP_READ_X, READ_BIG, Sad350Link
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parents[1]


def _load_builder():
    path = ROOT / "data" / "build_a1s_xyz_leadscrew_v2_flows.py"
    spec = importlib.util.spec_from_file_location("v2_builder_autoport_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_builder()


def _sad350_reply(req: bytes) -> bytes:
    if len(req) < 6 or req[1] != READ_BIG:
        return b""
    body = bytes((req[0], READ_BIG, 0x64, 16)) + (0).to_bytes(4, "big") + (1000).to_bytes(4, "big", signed=True) + (0).to_bytes(4, "big", signed=True) + (0).to_bytes(4, "big", signed=True)
    from testsystem.carvera import crc16

    return body + crc16(body, "modbus").to_bytes(2, "little")


class _AutoFakeSerial:
    open_ports: set[str] = set()
    good_ports: set[str] = set()
    instances: list["_AutoFakeSerial"] = []

    def __init__(self, port: str = "", **kwargs: Any) -> None:
        self.port = port
        self.kwargs = kwargs
        if port not in type(self).open_ports:
            raise FileNotFoundError(f"could not open port '{port}'")
        self.is_open = True
        self._rx = bytearray()
        type(self).instances.append(self)

    def write(self, data: bytes) -> int:
        if self.port in type(self).good_ports:
            self._rx.extend(_sad350_reply(bytes(data)))
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, size: int) -> bytes:
        out = bytes(self._rx[:size])
        del self._rx[:size]
        return out

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        self.is_open = False


@pytest.fixture()
def fake_auto_serial(monkeypatch):
    _AutoFakeSerial.instances = []
    _AutoFakeSerial.open_ports = set()
    _AutoFakeSerial.good_ports = set()
    module = types.ModuleType("serial")
    module.Serial = _AutoFakeSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    monkeypatch.setattr("testsystem.sad350._DETECTED_PORT_CACHE", {})
    return _AutoFakeSerial


def _patch_ports(monkeypatch, devices: list[str]) -> None:
    monkeypatch.setattr(
        "testsystem.sad350.list_serial_ports",
        lambda: [{"device": d, "description": "USB-SERIAL CH340", "hwid": "USB VID:PID=1A86:7523"} for d in devices],
    )


def test_sad350_auto_port_probes_and_locks_actual_com(fake_auto_serial, monkeypatch) -> None:
    fake_auto_serial.open_ports = {"COM5", "COM20", "COM47"}
    fake_auto_serial.good_ports = {"COM47"}
    _patch_ports(monkeypatch, ["COM20", "COM5", "COM47"])

    link = Sad350Link({"mode": "sad350", "serial_port": "auto", "baudrate": 57600, "unit_id": 1, "timeout_ms": 200, "retries": 0, "stable_reads": 1, "frame_gap_ms": 1})
    val = link.run(OP_READ_X, {"稳定次数": 1, "重试次数": 0})
    assert val == 1000
    assert link.port == "COM47"
    assert resource_key("modbus", {"mode": "sad350", "serial_port": "auto"}) == "serial:sad350-auto"
    assert resource_key("modbus", {"mode": "sad350", "serial_port": "auto"}) != resource_key("modbus", {"mode": "sad350", "serial_port": "COM5"})


def test_sad350_stale_explicit_com35_falls_back_to_real_port_and_reprobes(fake_auto_serial, monkeypatch) -> None:
    fake_auto_serial.open_ports = {"COM20", "COM47"}
    fake_auto_serial.good_ports = {"COM47"}
    _patch_ports(monkeypatch, ["COM20", "COM47"])

    link = Sad350Link({"mode": "sad350", "serial_port": "COM35", "baudrate": 57600, "unit_id": 1, "timeout_ms": 120, "retries": 1, "stable_reads": 1, "frame_gap_ms": 1})
    link.run(OP_READ_X, {"稳定次数": 1, "重试次数": 0})
    assert link.port == "COM47"

    fake_auto_serial.open_ports = {"COM20", "COM51"}
    fake_auto_serial.good_ports = {"COM51"}
    _patch_ports(monkeypatch, ["COM20", "COM51"])
    link.close()

    link2 = Sad350Link({"mode": "sad350", "serial_port": "auto", "baudrate": 57600, "unit_id": 1, "timeout_ms": 120, "retries": 1, "stable_reads": 1, "frame_gap_ms": 1})
    link2.port = "COM47"
    link2._detected_port = "COM47"
    fake_auto_serial.open_ports.add("COM47")
    fake_auto_serial.good_ports.discard("COM47")
    val = link2.run(OP_READ_X, {"稳定次数": 1, "重试次数": 1})
    assert val is not None and link2.port == "COM51"


def test_sad350_no_device_gives_clear_error(fake_auto_serial, monkeypatch) -> None:
    fake_auto_serial.open_ports = {"COM20"}
    fake_auto_serial.good_ports = set()
    _patch_ports(monkeypatch, ["COM20"])
    link = Sad350Link({"serial_port": "auto", "baudrate": 57600, "timeout_ms": 60, "retries": 0, "frame_gap_ms": 1})
    with pytest.raises(Exception, match="自动识别光栅尺串口失败"):
        link.open()


def test_write_excel_clear_range_removes_stale_cells_and_keeps_one_chart(tmp_path: Path) -> None:
    params = {
        "path": "光栅尺数据/T1.xlsx", "sheet": "X校准前第1轮", "start_row": 1, "start_col": 1,
        "rows": [["目标", 20, 40, 60, 80], ["误差", 0.01, 0.02, 0.03, 0.04]],
        "line_charts": [{"title": "T", "categories": "B1:E1", "series": [{"title": "e", "range": "B2:E2"}]}],
    }
    write_excel_file(params, tmp_path)
    partial = {**params, "clear_range": "A1:E20", "rows": [["目标", 20, 40, 60, 80], ["误差", 0.01]]}
    write_excel_file(partial, tmp_path)
    wb = openpyxl.load_workbook(tmp_path / "光栅尺数据" / "T1.xlsx")
    ws = wb["X校准前第1轮"]
    assert ws["B2"].value == 0.01 and ws["C2"].value is None and ws["E2"].value is None
    assert len(ws._charts) == 1


def _run_v2_fail_sim(tmp_path: Path, monkeypatch, fault: str) -> dict[str, Any]:
    axis = "X"
    db = Database(tmp_path / "t.db")
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    export_root = tmp_path / "exports"
    cfg["local_export_root"] = str(export_root)
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))

    compiled = builder.compile_for_db(tmp_path / "t.db", builder.build_flow(axis, alarm_guard=False))
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, '05-MA_A1S', '', ?, ?, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), len(compiled["steps"]), now, now),
        )
        script_id = int(cur.lastrowid)

    state = {"reads": 0}
    holder: dict[str, Any] = {}
    pre_positions = builder.pre_measured_positions("X")

    class SimGrating:
        def execute(self, operation: str, params: dict[str, Any]):
            if fault == "prep_fail" and operation == "读取全部坐标（0x41 大端）":
                raise ProtocolError("模拟光栅读数器未连接")
            if operation.startswith("清零"):
                return {"清零成功": 1, "回读校验": 1, "回读坐标": 0}
            if operation in ("读取状态解码", "读取全部坐标（0x41 大端）"):
                return {"状态字": 0, "单位": 0, "直径": 0, "X轴小数位": 3, "Y轴小数位": 3, "Z轴小数位": 3, "X轴坐标": 0.0}
            if operation == "读取X轴坐标":
                if int(params.get("重试次数", 0)) != 3:
                    return 0.0
                state["reads"] += 1
                r = state["reads"]
                if r <= 4:
                    return 0.0
                pt, sub = divmod(r - 5, 4)
                val = float(pre_positions[pt]) if pt < len(pre_positions) else 0.0
                if fault == "noise" and pt == 3 and sub == 0:
                    val += 0.2
                return round(val, 4)
            raise AssertionError(operation)

        def close(self):
            pass
        def begin_cleanup(self):
            pass
        def end_cleanup(self):
            pass
        def set_context(self, ctx):
            pass

    orig_get = ExecutorClass._protocol

    def fake_get(self, name, cache, context):
        if name == "sad350":
            cache[name] = SimGrating()
            return cache[name]
        proto = orig_get(self, name, cache, context)
        if isinstance(proto, CarveraProtocol):
            holder["carvera"] = proto
        return proto

    monkeypatch.setattr(ExecutorClass, "_protocol", fake_get)
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: time.sleep(0.001))
    monkeypatch.setattr(CarveraProtocol, "_sleep", lambda self, s: time.sleep(0.001))

    run_id = new_id("run")
    sn = f"FAIL{fault.upper()}"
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
    stop_ev = threading.Event()

    def answer_loop():
        handled: set[str] = set()
        while not stop_ev.is_set():
            for item in executor.interaction_states(run_id):
                if item["id"] in handled:
                    continue
                handled.add(item["id"])
                if item["kind"] == "confirm":
                    executor.interaction_response(run_id, item["id"], "confirm", None)
                elif item["kind"] == "manual_jog":
                    executor.manual_jog(run_id, item["id"], "move", {"axis": "X", "distance": -18.0, "feed": 600})
                    executor.interaction_response(run_id, item["id"], "manual_jog", None)

    responder = threading.Thread(target=answer_loop, daemon=True)
    responder.start()
    try:
        worker.join(timeout=60)
        assert not worker.is_alive()
    finally:
        stop_ev.set()
        responder.join(timeout=2)
    items = [dict(r) for r in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY rowid", (run_id,))]
    return {"sn": sn, "items": items, "export_root": export_root, "run_status": db.one("SELECT status FROM test_runs WHERE id=?", (run_id,))["status"]}


@pytest.mark.parametrize("fault,expected_points", [("noise", 4), ("prep_fail", 0)])
def test_v2_failure_still_generates_excel_with_all_measured_points(tmp_path: Path, monkeypatch, fault: str, expected_points: int) -> None:
    res = _run_v2_fail_sim(tmp_path, monkeypatch, fault)
    assert res["run_status"] == "FAIL"
    assert res["items"][0]["status"] == "FAIL"
    assert not any(i["status"] == "PASS" for i in res["items"][1:])

    xlsx = res["export_root"] / "excel_tables" / "光栅尺数据" / f"{res['sn']}.xlsx"
    assert xlsx.exists(), f"{fault} 时未生成 Excel"
    wb = openpyxl.load_workbook(xlsx)
    ws = wb["X校准前第1轮"]
    assert ws["A2"].value == "目标行程(mm)"
    gp_row = [ws.cell(row=3, column=c).value for c in range(2, 2 + 29)]
    err_row = [ws.cell(row=4, column=c).value for c in range(2, 2 + 29)]
    mpos_row = [ws.cell(row=5, column=c).value for c in range(2, 2 + 29)]
    if expected_points:
        assert all(isinstance(v, (int, float)) for v in gp_row[:expected_points])
        assert all(isinstance(v, (int, float)) for v in err_row[:expected_points])
        assert all(isinstance(v, (int, float)) for v in mpos_row[:expected_points])
        assert gp_row[expected_points] is None and err_row[expected_points] is None
        assert abs(gp_row[3] - (20 * 4)) < 0.3
    else:
        assert all(v is None for v in gp_row)
    assert len(ws._charts) == 1

    prints = json.loads(res["items"][0]["prints_json"])
    paths = [p for pr in prints for p in _attachment_paths_from_value(pr.get("value"))]
    assert any(p.resolve() == xlsx.resolve() for p in paths), "收尾 Excel 路径未写入测试项打印（Hub 将无法附报告）"
