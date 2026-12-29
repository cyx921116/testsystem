"""manual_jog 弹窗对齐 manual_session 机制、SAD350 断联修复与曲线 PNG 入本地报告/上传 Hub 专项测试。"""
from __future__ import annotations

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import re
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.hub.app import create_app as create_hub_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.hubsync.ingest import collect_run_images
from testsystem.item_charts import ITEM_CHART_PRINT_LABEL
from testsystem.protocols import ProtocolError
from testsystem.report_export import render_report_pdf
from testsystem.sad350 import CLEAR, READ_BIG, Sad350Link
from testsystem.utils import json_dumps, new_id, utc_now

ROOT = Path(__file__).resolve().parent.parent


def _load_test_module(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sad_test = _load_test_module("sad350_test_helpers", "tests/test_sad350_grating.py")


@pytest.fixture()
def fake_serial(monkeypatch: pytest.MonkeyPatch):
    sad_test._FakeSerial.instances = []
    sad_test._FakeSerial.responder = None
    sad_test._FakeSerial.chunk_size = 0
    sad_test._FakeSerial.raise_on_write = False
    module = types.ModuleType("serial")
    module.__spec__ = importlib.machinery.ModuleSpec("serial", loader=None)
    module.Serial = sad_test._FakeSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    return sad_test._FakeSerial


def _make_link(responder, **overrides):
    return sad_test.make_link(responder, **overrides)


def test_sad350_single_axis_stability_ignores_floating_yz_channels(fake_serial) -> None:
    seq = {"n": 0}
    status = 3 << 8  # X 小数位 3 → 1.234mm

    def responder(_req: bytes) -> bytes:
        seq["n"] += 1
        # X 完全不动，但悬空 Y/Z 每次都在变：修复前 _stable_reading 比较 (x,y,z) 永远不稳定而报错
        return sad_test.frame(1, READ_BIG, sad_test.coord_payload(status, 1234, 900 + seq["n"], -500 - seq["n"]))

    link = _make_link(responder, stable_reads=3, retries=1, timeout_ms=100)
    assert link.run("读取X轴坐标") == pytest.approx(1.234)
    assert seq["n"] == 3  # 恰好 3 次目标轴稳定即返回，不被 Y/Z 拖重试
    link.close()


def test_sad350_clear_readback_ignores_floating_yz_and_timeout_keeps_port_open(fake_serial) -> None:
    seq = {"read_n": 0}
    status = 3 << 8

    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            return b""  # 0x42 无应答
        seq["read_n"] += 1
        return sad_test.frame(1, READ_BIG, sad_test.coord_payload(status, 0, 300 + seq["read_n"], 700 - seq["read_n"]))

    link = _make_link(responder, stable_reads=3, retries=2, timeout_ms=100)
    res = link.run("清零X轴")
    assert res["清零成功"] == 1 and res["回读坐标"] == 0
    assert link.is_open() is True
    assert len(fake_serial.instances) == 1  # 未发生关闭重开
    link.close()

    # 纯超时也不关串口重开（避免 DTR 抖动断联）
    timeouts = {"n": 0}

    def flaky(_req: bytes) -> bytes:
        timeouts["n"] += 1
        if timeouts["n"] == 1:
            return b""  # 第一次无应答触发超时
        return sad_test.frame(1, READ_BIG, sad_test.coord_payload(status, 2345, 0, 0))

    link2 = _make_link(flaky, stable_reads=1, retries=1, timeout_ms=30)
    assert link2.run("读取X轴坐标") == pytest.approx(2.345)
    assert timeouts["n"] == 2
    assert link2.is_open() is True
    assert link2.serial is fake_serial.instances[-1]
    link2.close()


def test_sad350_link_serializes_concurrent_run_calls(fake_serial) -> None:
    responder = lambda _req: sad_test.frame(1, READ_BIG, sad_test.coord_payload(3 << 8, 1234, 0, 0))
    link = _make_link(responder, stable_reads=1, retries=0, timeout_ms=100)
    orig_request = link._request
    state = {"active": 0, "max_active": 0}
    slock = threading.Lock()

    def slow_request(*args, **kwargs):
        with slock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.004)
        try:
            return orig_request(*args, **kwargs)
        finally:
            with slock:
                state["active"] -= 1

    link._request = slow_request  # type: ignore[method-assign]
    threads = [threading.Thread(target=lambda: [link.run("读取X轴坐标") for _ in range(8)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert state["max_active"] == 1  # 任意时刻只有 1 个线程在读写光栅串口
    link.close()


# ---------- manual_jog 弹窗：单锁、忙时缓存快照、轻量预览与去重轮询 ----------


def _setup_sim_run(tmp_path: Path, flow: dict[str, Any], comm_items: dict[str, str], comm_configs: dict[str, Any]):
    db_path = tmp_path / "run.db"
    db = Database(db_path)
    db.initialize()
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    with db.transaction() as conn:
        conn.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),))
    compiled = compile_script(flow, comm_items=comm_items, comm_configs=comm_configs)
    now = utc_now()
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO scripts(uid, name, product_model, station_code, definition_json, step_count, created_at, updated_at) "
            "VALUES (?, ?, 'P', '', ?, 1, ?, ?)",
            (new_id("flow"), compiled["name"], json_dumps(compiled), now, now),
        )
        sid = int(cur.lastrowid)
        conn.execute("INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SNMJS', 'P', ?)", (now,))
        run_id = new_id("run")
        conn.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, 'SNMJS', 'P', ?, 1, ?, 'ST', 'op', 'RUNNING', 1, 0, ?)",
            (run_id, sid, json_dumps(compiled), now),
        )
    return db, run_id


def test_manual_jog_session_lock_cache_and_light_preview(tmp_path: Path, monkeypatch) -> None:
    flow = {
        "schema_version": 2, "name": "点动会话测试", "product_model": "P", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "j1", "name": "手动点动", "protocol": "carvera", "timeout_ms": 120000, "retries": 0,
            "actions": [{"type": "manual_jog", "message": "调工装", "axes": ["X"], "step": 1, "feed": 600,
                         "grating_comm": "sad350"}],
        }],
    }
    db, run_id = _setup_sim_run(
        tmp_path, flow,
        comm_items={"carvera": "carvera", "sad350": "modbus"},
        comm_configs={"carvera": {}, "sad350": {"mode": "sad350"}},
    )

    grating_state = {"val": 1.234, "fail": False, "preview_stable": []}

    class FakeGrating:
        connected = True

        def execute(self, op, params):
            if op == "读取X轴坐标":
                grating_state["preview_stable"].append(params["稳定次数"])
                if grating_state["fail"]:
                    raise RuntimeError("模拟偶发超时")
                return grating_state["val"]
            if op == "清零X轴":
                grating_state["val"] = 0.0
                return {"清零成功": 1, "回读校验": 1}
            return grating_state["val"]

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

    diag_calls = {"manual": 0, "other": 0}
    orig_diag = ExecutorClass._diagnostics_reader
    def tracking_diag(self, step, protocols, context):
        def wrapped():
            diag_calls["manual"] += 1
            return {"updated_at": utc_now()}
        # 记录调用发生时的 action_type：通过 closure 外部计数不够精确，直接在 _diagnostics_reader 处计数被调用次数
        return orig_diag(self, step, protocols, context)
    diag_factory_calls: list[str] = []
    def counting_diag_factory(self, step, protocols, context):
        diag_factory_calls.append(str(step.get("id") or ""))
        return orig_diag(self, step, protocols, context)
    monkeypatch.setattr(ExecutorClass, "_diagnostics_reader", counting_diag_factory)

    executor = ExecutorClass(db)
    orig_run_cmd = executor._run_manual_jog_command
    move_started = threading.Event()
    release_move = threading.Event()
    slow_flag = {"slow": False}

    def controlled_cmd(protocol, command, params, allowed_axes, grating_protocol=None):
        if command == "move" and slow_flag["slow"]:
            move_started.set()
            release_move.wait(timeout=10)
        return orig_run_cmd(protocol, command, params, allowed_axes, grating_protocol=grating_protocol)

    monkeypatch.setattr(executor, "_run_manual_jog_command", controlled_cmd)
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
            time.sleep(0.05)
        assert iid is not None
        time.sleep(1.3)  # 给弹窗留足时间；后台 ?+diagnose 诊断轮询在 manual_jog 下应完全不启动
        assert diag_factory_calls == [], diag_factory_calls

        st1 = executor.manual_jog(run_id, iid, "status", {})
        assert st1["grating_x"] == pytest.approx(1.234)
        assert set(grating_state["preview_stable"]) == {1}  # 弹窗实时预览只用单帧（1 次稳定）轻量读取

        # 慢速点动进行中发起状态轮询：不并发打硬件，秒回缓存快照
        slow_flag["slow"] = True
        mres: dict[str, Any] = {}
        t_move = threading.Thread(
            target=lambda: mres.update(r=executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": -1.0, "feed": 600})),
            daemon=True,
        )
        t_move.start()
        assert move_started.wait(timeout=5)
        t0 = time.monotonic()
        st_cached = executor.manual_jog(run_id, iid, "status", {})
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5 and st_cached.get("busy_cached") is True
        assert st_cached["grating_x"] == pytest.approx(1.234)
        release_move.set()
        t_move.join(timeout=10)
        slow_flag["slow"] = False

        # 偶发光栅预览超时：返回上次有效光栅值且带 grating_error 说明，不显示为空白断联
        grating_state["fail"] = True
        st_err = executor.manual_jog(run_id, iid, "status", {})
        assert st_err["grating_error"] and st_err["grating_x"] == pytest.approx(1.234)

        assert executor.interaction_response(run_id, iid, "manual_jog", None)[0] == "ok"
        worker.join(timeout=20)
        assert not worker.is_alive()
        assert iid not in executor._jog_states and iid not in executor._jog_handlers
        assert db.one("SELECT status FROM test_items WHERE run_id = ?", (run_id,))["status"] == "PASS"
    finally:
        release_move.set()
        if worker.is_alive():
            executor.terminate_run(run_id)
            worker.join(timeout=5)


# ---------- 曲线 PNG：按 SN 命名、本地 PDF 嵌图、Hub 报告 images 上传与下载 ----------


def _sample_raw_charts() -> list[dict[str, Any]]:
    return [
        {
            "title": "${sn} · X补偿前后误差对比", "y_unit": "mm", "auto_open": True,
            "x_labels": [0, 50, 30, 50, 100, 150],
            "ref_lines": [{"value": 0.02, "label": "+0.02", "color": "#eab308"}],
            "series": [
                {"name": "补偿前", "values": "${b_err}", "color": "#ef4444"},
                {"name": "补偿后", "values": "${a_err}", "color": "#22c55e"},
            ],
        },
        {
            "title": "${sn} · X局部鼓包残差", "y_unit": "mm", "auto_open": False,
            "x_labels": [0, 50, 100, 150],
            "series": [{"name": "残差1", "values": "${b_loc}", "color": "#3b82f6"}],
        },
    ]


def test_chart_png_named_by_sn_local_pdf_and_hub_upload(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    db = Database(data_root / "testsystem.db")
    db.initialize()
    executor = ExecutorClass(db)

    sn = "A1S2026SN888"
    ctx = {
        "sn": sn,
        "b_err": [0.0, 0.012, 0.005, 0.011, 0.02, 0.015],
        "a_err": [0.0, 0.004, -0.002, 0.003, 0.006, 0.002],
        "b_loc": [0.0, 0.003, -0.002, 0.001],
    }
    prints: list[dict[str, Any]] = []
    executor._emit_item_charts({"charts": _sample_raw_charts()}, ctx, prints, 1)

    chart_prints = [p for p in prints if p["label"] == ITEM_CHART_PRINT_LABEL]
    img_prints = [p for p in prints if p["label"] == "误差曲线图"]
    assert len(chart_prints) == 2 and len(img_prints) == 2  # 网页曲线 JSON 与 PNG 图片并存

    expected_names = [f"{sn}_01.png", f"{sn}_02.png"]
    for idx, p in enumerate(img_prints):
        snap = p["snapshot"]
        assert snap["kind"] == "chart" and snap["filename"] == expected_names[idx]
        fpath = Path(snap["path"])
        assert fpath.is_file()
        assert fpath.parent == data_root / "chart_images" / sn  # 按 SN 建目录保存在本地
        from PIL import Image

        with Image.open(fpath) as im:
            assert im.format == "PNG" and im.size == (1500, 860)

    # 1) 现有 collect_run_images 通道能原样收进 Hub 上行包
    item_row = {"item_id": "it-chart-x", "prints_json": json.dumps(prints, ensure_ascii=False)}
    collected = collect_run_images(None, [item_row])
    assert sorted(i["name"] for i in collected) == sorted(expected_names)
    assert len(collected) == 2

    # 2) 本地保存的 PDF 报告直接嵌入曲线 PNG（不再只是文本）
    report_no = "RPT-CHARTPNG-0001"
    now = utc_now()
    report_json = {
        "schema_version": "1.0", "id": "rep-chart-1", "report_no": report_no, "sn": sn, "status": "PASS",
        "product_model": "05-MA_A1S", "station": "ST", "operator": "tester",
        "script": {"name": "X补偿", "version": 1}, "started_at": now, "finished_at": now, "duration_ms": 5000,
        "summary": {"total": 1, "passed": 1, "failed": 0},
        "items": [{
            "item_id": "it-chart-x", "name": "X 轴补偿", "status": "PASS", "actual": 0.006, "expected": 0.02,
            "message": "测试通过", "attempts": 1, "duration_ms": 4000, "prints": prints, "assertions": [],
        }],
        "controls": [], "flash_records": [],
    }
    pdf = render_report_pdf(report_json)
    assert pdf.startswith(b"%PDF")
    image_xobjects = len(re.findall(rb"/Subtype\s*/Image", pdf))
    assert image_xobjects >= 2, f"PDF 内嵌图片对象不足：{image_xobjects}"

    # 3) 真实 Hub /api/v1/ingest/run 入库后：报告详情 images 含 SN 命名曲线图，下载字节一致
    bundle = {
        "device": {},
        "run": {
            "id": "run_chartpng_0001", "station": "ST-HUB", "sn": sn, "product_model": "05-MA_A1S",
            "script_id": "flow-1", "script_name": "X补偿", "script_version": 1, "flow_version": 1,
            "operator": "tester", "status": "PASS", "debug": 0,
            "started_at": now, "finished_at": now, "duration_ms": 5000, "clock_skew_ms": 0,
        },
        "items": [{
            "item_id": "it-chart-x", "node_id": "it-chart-x", "path": "root/it-chart-x", "iteration": None,
            "item_name": "X 轴补偿", "sequence": 1, "status": "PASS", "expected": "0.02", "actual": "0.006",
            "message": "测试通过", "attempts": 1, "details_json": "[]", "prints_json": json.dumps(prints, ensure_ascii=False),
            "started_at": now, "finished_at": now, "duration_ms": 4000, "skipped": 0,
        }],
        "images": collected,
        "attachments": [],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no, "status": "PASS", "summary": report_json["summary"], "report_json": report_json,
            "started_at": now, "finished_at": now, "duration_ms": 5000,
            "mes_status": "PENDING", "mes_attempts": 0, "uploaded_at": None,
        },
    }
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
        resp = client.post("/api/v1/ingest/run", headers=headers, json=bundle)
        assert resp.status_code == 200, resp.text

        detail = client.get(f"/api/reports/{report_no}")
        assert detail.status_code == 200, detail.text
        data = detail.json()
        assert len(data["images"]) == 2
        names = sorted(img["name"] for img in data["images"])
        assert names == sorted(expected_names)
        item_imgs = [img for img in data["images"] if img.get("item_id") == "it-chart-x"]
        assert len(item_imgs) == 2  # 归属到具体测试项，Hub 报告弹窗对应项下可见

        by_name = {img["name"]: img["filename"] for img in data["images"]}
        for orig_name in expected_names:
            r = client.get(f"/api/reports/{report_no}/images/{by_name[orig_name]}")
            assert r.status_code == 200
            assert r.content == (data_root / "chart_images" / sn / orig_name).read_bytes()
