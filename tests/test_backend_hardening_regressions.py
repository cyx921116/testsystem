"""后端加固缺陷回归测试（隔离临时库，不触碰本机运行中的服务）。"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import testsystem.app as app_module
from testsystem.carvera import CMD_HOLD, CMD_RESUME_HOLD
from testsystem.comm_resources import RESOURCES, resource_key
from testsystem.database import Database
from testsystem.executor import TestExecutor as ExecutorClass
from testsystem.executor import _Interaction
from testsystem.hub.audit import record as hub_audit_record
from testsystem.manual_session import ManualCarveraSession
from testsystem.protocols import CommandInterrupted, ProtocolError
from testsystem.utils import json_dumps

from hub_console_helpers import login as hub_login
from hub_console_helpers import make_hub
from hub_stats_helpers import add_site, make_cloud, seed_repair


def _reset_manual_global() -> None:
    with app_module._manual_lock:
        session = app_module._manual_session.get("session")
        protocol = app_module._manual_session.get("protocol")
        owner = app_module._manual_session.get("resource_owner") or app_module.MANUAL_OWNER
        app_module._manual_session.update(
            protocol=None, session=None, config=None, connected_at=None,
            resource_owner=None, connect_attempt=None,
        )
    try:
        if session is not None:
            session.close()
        elif protocol is not None:
            app_module._release_protocol(protocol)
    except Exception:
        pass
    RESOURCES.release(owner)
    RESOURCES.release(app_module.MANUAL_OWNER)


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "terminal-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    _reset_manual_global()
    RESOURCES.reset()
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    yield SimpleNamespace(client=client, db=database, monkeypatch=monkeypatch)
    _reset_manual_global()
    RESOURCES.reset()


class _FakeManualProtocol:
    RELEASED_MESSAGE = "设备连接已释放"

    def __init__(self, config: dict[str, Any]):
        self.config = dict(config)
        self.connected = True
        self._released = False
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def execute(self, operation: str, params: dict[str, Any]):
        self.executed.append((operation, dict(params or {})))
        if operation == "list_files":
            return [{"name": "job.nc", "directory": False, "size": 12}]
        return {"state": "Idle"}

    def release(self) -> None:
        self._released = True
        self.connected = False

    def close(self) -> None:
        self.release()


def _patch_manual_session(monkeypatch, *, init_entered=None, init_release=None, init_error=None):
    sessions: list[Any] = []
    protocols: list[_FakeManualProtocol] = []

    class FakeSession:
        def __init__(self, protocol, config):
            self.protocol = protocol
            self.config = dict(config)
            self._closed = False
            self._cmd_lock = threading.Lock()
            self._transferring = False
            self._current_op = None
            self.started = False
            self.executed: list[tuple[str, dict[str, Any]]] = []
            sessions.append(self)

        def initialize(self):
            if init_entered is not None:
                init_entered.set()
            if init_release is not None:
                init_release.wait(timeout=5.0)
            if init_error is not None:
                raise init_error
            return {"state": "Idle"}

        def start(self):
            self.started = True

        def close(self):
            self._closed = True
            self.protocol.release()

        def execute(self, operation, params):
            self.executed.append((operation, dict(params or {})))
            return self.protocol.execute(operation, params)

    def fake_create(ptype: str, config: dict[str, Any]):
        proto = _FakeManualProtocol(config)
        protocols.append(proto)
        return proto

    monkeypatch.setattr(app_module, "ManualCarveraSession", FakeSession)
    monkeypatch.setattr(app_module, "create_protocol", fake_create)
    return sessions, protocols


# ---------------------------------------------------------------------------
# 1. 手动连接资源 TOCTOU + 原子预留
# ---------------------------------------------------------------------------


def test_manual_connect_atomic_reservation_blocks_production_and_second_manual(app_client, monkeypatch):
    init_entered = threading.Event()
    init_release = threading.Event()
    sessions, _protocols = _patch_manual_session(
        monkeypatch, init_entered=init_entered, init_release=init_release,
    )
    key = "serial:COM77"
    payload = app_module.ManualConnectPayload(transport="serial", port="COM77")

    outcome: dict[str, Any] = {}

    def run_first_connect() -> None:
        try:
            outcome["result"] = app_module.manual_carvera_connect(payload)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    first = threading.Thread(target=run_first_connect)
    first.start()
    try:
        assert init_entered.wait(timeout=2.0), "第一次手动连接未进入慢初始化"
        attempt_owner = RESOURCES.owner_id(key)
        assert attempt_owner and attempt_owner.startswith("manual:") and attempt_owner != app_module.MANUAL_OWNER
        assert RESOURCES.holder(key) == "手动控制"
        assert app_module._manual_session["protocol"] is None, "初始化未完成时不应发布会话"

        # 慢初始化窗口内：生产测试/烧录的 RESOURCES.bind 与 try_bind 都必须拿不到同一资源
        prod_conflict = RESOURCES.bind("run:prod-toctou", "生产测试（SN P1）", [key])
        assert prod_conflict is not None and "手动控制" in prod_conflict
        assert not RESOURCES.try_bind("run:prod-toctou-2", "生产测试", [key])
        assert RESOURCES.owner_id(key) == attempt_owner

        # 第二个手动连接同一串口：立即 409（不能卡在 _manual_lock 等第一次初始化结束），且不抢占预留
        t0 = time.monotonic()
        second = app_client.client.post(
            "/api/manual/carvera/connect", json={"transport": "serial", "port": "COM77"},
        )
        assert time.monotonic() - t0 < 2.0
        assert second.status_code == 409, second.text
        assert "占用" in second.json()["detail"]
        assert RESOURCES.owner_id(key) == attempt_owner
        assert app_module._manual_session["protocol"] is None
    finally:
        init_release.set()
        first.join(timeout=5.0)

    assert not first.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["result"]["ok"] is True
    published_session = app_module._manual_session["session"]
    assert published_session is sessions[0] and published_session.started
    assert RESOURCES.owner_id(key) == attempt_owner, "已发布会话的预留 owner_id 必须保持一致"

    # 换连到另一串口：旧会话平滑替换、旧预留释放、新预留归属新会话
    other = app_client.client.post(
        "/api/manual/carvera/connect", json={"transport": "serial", "port": "COM78"},
    )
    assert other.status_code == 200, other.text
    assert sessions[0]._closed, "替换后旧会话应被关闭"
    assert RESOURCES.owner_id(key) is None
    owner2 = RESOURCES.owner_id("serial:COM78")
    assert owner2 and owner2 != attempt_owner and RESOURCES.holder("serial:COM78") == "手动控制"

    disconnected = app_client.client.post("/api/manual/carvera/disconnect")
    assert disconnected.status_code == 200
    assert RESOURCES.owner_id("serial:COM78") is None
    assert app_client.client.get("/api/manual/carvera/connection").json() == {"connected": False}


def test_manual_connect_init_failure_and_disconnect_rollback_reservation(app_client, monkeypatch):
    # 初始化抛错：422、预留回滚、会话不发布
    _patch_manual_session(monkeypatch, init_error=ProtocolError("初始状态查询超时"))
    failed = app_client.client.post(
        "/api/manual/carvera/connect", json={"transport": "serial", "port": "COM81"},
    )
    assert failed.status_code == 422 and "连接失败" in failed.json()["detail"]
    assert RESOURCES.owner_id("serial:COM81") is None
    assert RESOURCES.holder("serial:COM81") is None
    assert app_client.client.get("/api/manual/carvera/connection").json() == {"connected": False}

    # 慢初始化期间点击断开：断开立即成功，后续初始化完成也不能发布会话或遗留占用
    _patch_manual_session(monkeypatch)
    init_entered = threading.Event()
    init_release = threading.Event()
    sessions, _ = _patch_manual_session(monkeypatch, init_entered=init_entered, init_release=init_release)

    outcome: dict[str, Any] = {}

    def run_connect() -> None:
        try:
            outcome["result"] = app_module.manual_carvera_connect(
                app_module.ManualConnectPayload(transport="serial", port="COM82"),
            )
        except HTTPException as exc:
            outcome["http_status"] = exc.status_code

    worker = threading.Thread(target=run_connect)
    worker.start()
    try:
        assert init_entered.wait(timeout=2.0)
        t0 = time.monotonic()
        disc = app_client.client.post("/api/manual/carvera/disconnect")
        assert disc.status_code == 200 and time.monotonic() - t0 < 1.0
    finally:
        init_release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert outcome.get("http_status") == 409 and "result" not in outcome
    assert sessions and sessions[-1]._closed and sessions[-1].protocol._released
    assert app_module._manual_session["protocol"] is None
    assert RESOURCES.owner_id("serial:COM82") is None


# ---------------------------------------------------------------------------
# 2. manual_jog 运动中 hold / status / 终止测试 并发
# ---------------------------------------------------------------------------


class _BlockingMoveProtocol:
    def __init__(self):
        self.state = "Idle"
        self.mpos = [0.0, 0.0, 0.0, 0.0]
        self.realtime: list[str] = []
        self.interrupted = 0
        self.move_started = threading.Event()
        self.release_move = threading.Event()
        self._cancel_event = threading.Event()

    def execute(self, operation: str, params: dict[str, Any] | None = None):
        if operation == "status":
            return {"state": self.state, "mpos": list(self.mpos)}
        if operation == "move_machine":
            self.move_started.set()
            while not self.release_move.wait(0.02):
                if self._cancel_event.is_set():
                    raise CommandInterrupted("aborted")
            if self._cancel_event.is_set():
                raise CommandInterrupted("aborted")
            return True
        if operation == "hold":
            time.sleep(2.0)  # 若 hold 误走 execute("hold") 会耗时，直接被 <0.5s 断言抓到
            self.state = "Hold"
            return "hold"
        return True

    def send_realtime(self, command: str) -> None:
        self.realtime.append(command)
        if command == CMD_HOLD:
            self.state = "Hold"

    def interrupt(self, send_abort: bool = True) -> None:
        self.interrupted += 1
        self._cancel_event.set()
        self.release_move.set()


def test_manual_jog_hold_status_and_abort_while_move_holds_jlock(app_client):
    executor = ExecutorClass(app_client.db)
    run_id, iid = "run-jog-concurrency", "iid-jog-concurrency"
    with executor._interaction_lock:
        executor.interactions[iid] = _Interaction({"id": iid, "run_id": run_id, "kind": "manual_jog"})
        protocol = _BlockingMoveProtocol()

        def handler(command: str, params: dict[str, Any]):
            return executor._run_manual_jog_command(protocol, command, params, ["X", "Y", "Z"])

        handler.protocol = protocol  # type: ignore[attr-defined]
        executor._jog_handlers[iid] = handler
    with executor._run_protocols_lock:
        executor._run_protocols.setdefault(run_id, set()).add(protocol)

    # 先取一次状态写入缓存
    initial = executor.manual_jog(run_id, iid, "status", {})
    assert initial["state"] == "Idle"

    move_errors: list[Exception] = []

    def run_move() -> None:
        try:
            executor.manual_jog(run_id, iid, "move", {"axis": "X", "distance": -1.0, "feed": 600})
        except Exception as exc:  # noqa: BLE001
            move_errors.append(exc)

    mover = threading.Thread(target=run_move)
    mover.start()
    try:
        assert protocol.move_started.wait(timeout=2.0)
        jlock = executor._jog_states[iid]["lock"]
        assert jlock.locked(), "move 应正持有 jlock"

        t0 = time.monotonic()
        st_busy = executor.manual_jog(run_id, iid, "status", {})
        assert time.monotonic() - t0 < 0.5 and st_busy.get("busy_cached") is True

        t0 = time.monotonic()
        held = executor.manual_jog(run_id, iid, "hold", {})
        assert time.monotonic() - t0 < 0.5
        assert str(held["state"]).upper() == "HOLD"
        assert CMD_HOLD in protocol.realtime and protocol.state == "Hold"

        # /interaction action=abort：move 持 jlock 时也能跨线程打断协议并快速返回
        t0 = time.monotonic()
        code, detail = executor.interaction_response(run_id, iid, "abort", None)
        assert time.monotonic() - t0 < 0.5, detail
        assert code == "ok" and protocol.interrupted >= 1
    finally:
        protocol.release_move.set()
        mover.join(timeout=2.0)

    assert not mover.is_alive(), "终止后 move 线程仍残留"
    assert move_errors and isinstance(move_errors[0], ProtocolError)


# ---------------------------------------------------------------------------
# 3. 手动页顶部 hold / resume_hold 实时直通（不抢 _cmd_lock）
# ---------------------------------------------------------------------------


def test_manual_session_hold_resume_hold_realtime_bypass_cmd_lock():
    class RealtimeProto:
        RELEASED_MESSAGE = "已释放"
        connected = True
        _released = False

        def __init__(self):
            self.config = {"timeout_ms": 200}
            self.realtime: list[str] = []

        def send_realtime(self, command: str) -> None:
            self.realtime.append(command)

        def release(self) -> None:
            self._released = True
            self.connected = False

    proto = RealtimeProto()
    session = ManualCarveraSession(proto, {"transport": "serial"})
    session._cmd_lock.acquire()
    session._current_op = "move_machine"
    try:
        t0 = time.monotonic()
        hold_res = session.execute("hold", {})
        t_hold = time.monotonic() - t0
        t0 = time.monotonic()
        resume_res = session.execute("resume_hold", {})
        t_resume = time.monotonic() - t0
        assert t_hold < 0.5 and t_resume < 0.5
        assert proto.realtime == [CMD_HOLD, CMD_RESUME_HOLD]
        assert hold_res["command"] == CMD_HOLD and resume_res["command"] == CMD_RESUME_HOLD
    finally:
        session._current_op = None
        session._cmd_lock.release()
        session.close()

    # 不支持 send_realtime 的协议保持原逻辑（走 _cmd_lock 与 protocol.execute）
    class LegacyProto:
        RELEASED_MESSAGE = "已释放"
        connected = True
        _released = False

        def __init__(self):
            self.config = {"timeout_ms": 200}
            self.calls: list[str] = []
            self._last_status = None
            self._last_diag = None

        def execute(self, operation: str, params: dict[str, Any]):
            self.calls.append(operation)
            return "legacy-ok"

        def release(self) -> None:
            self._released = True

    legacy = LegacyProto()
    legacy_session = ManualCarveraSession(legacy, {"transport": "serial"})
    try:
        assert legacy_session.execute("hold", {}) == "legacy-ok"
        assert legacy.calls == ["hold"]
    finally:
        legacy_session.close()


# ---------------------------------------------------------------------------
# 4. /api/protocols/carvera/files 资源互斥与会话串行路径
# ---------------------------------------------------------------------------


def test_carvera_device_files_temp_connect_respects_resource_mutex(app_client, monkeypatch):
    cfg = {
        "transport": "serial", "port": "COM91", "baudrate": 115200, "timeout_ms": 2000,
        "crc16_variant": "xmodem",
    }
    app_client.db.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json_dumps(cfg),),
    )
    key = resource_key("carvera", cfg)
    assert key == "serial:COM91"

    assert RESOURCES.bind("run:occupy-91", "生产测试", [key]) is None
    calls: list[Any] = []
    monkeypatch.setattr(
        app_module, "create_protocol",
        lambda ptype, c: calls.append((ptype, c)) or _FakeManualProtocol(c),
    )
    t0 = time.monotonic()
    busy = app_client.client.get("/api/protocols/carvera/files", params={"path": "/sd"})
    assert time.monotonic() - t0 < 1.0
    assert busy.status_code == 409 and "占用" in busy.json()["detail"]
    assert calls == [], "资源冲突时绝不能调用 create_protocol 另开连接"
    assert RESOURCES.owner_id(key) == "run:occupy-91"

    # 无冲突：临时建连使用短超时，结束后资源表无残留临时 owner、协议已释放
    RESOURCES.release("run:occupy-91")
    ok = app_client.client.get("/api/protocols/carvera/files", params={"path": "/sd"})
    assert ok.status_code == 200, ok.text
    assert len(calls) == 1 and calls[0][1]["timeout_ms"] <= 5000
    assert RESOURCES.owner_id(key) is None and RESOURCES.holder(key) is None

    # 临时连接列目录抛错：finally 同样释放预留
    class BrokenProto(_FakeManualProtocol):
        def execute(self, operation: str, params: dict[str, Any]):
            raise ProtocolError("设备无 SD 卡")

    broken_list: list[BrokenProto] = []
    monkeypatch.setattr(
        app_module, "create_protocol",
        lambda ptype, c: broken_list.append(BrokenProto(c)) or broken_list[-1],
    )
    failed = app_client.client.get("/api/protocols/carvera/files", params={"path": "/sd"})
    assert failed.status_code == 422
    assert broken_list and broken_list[0]._released
    assert RESOURCES.owner_id(key) is None


def test_carvera_device_files_uses_manual_session_runner_not_bare_protocol(app_client):
    connect = app_client.client.post("/api/manual/carvera/connect", json={"transport": "simulator"})
    assert connect.status_code == 200, connect.text
    with app_module._manual_lock:
        session = app_module._manual_session_obj()
    assert session is not None

    # 会话传输占住 _cmd_lock 时：接口经 session.execute 立即报设备传输忙，而不是绕过 _cmd_lock 裸调 protocol.execute
    session._cmd_lock.acquire()
    session._current_op = "upload_file"
    session._transferring = True
    try:
        busy = app_client.client.get("/api/protocols/carvera/files", params={"path": "/sd"})
        assert busy.status_code == 422 and "设备正在传输文件" in busy.json()["detail"]
    finally:
        session._transferring = False
        session._current_op = None
        session._cmd_lock.release()

    listed = app_client.client.get("/api/protocols/carvera/files", params={"path": "/sd"})
    assert listed.status_code == 200 and isinstance(listed.json()["entries"], list)


# ---------------------------------------------------------------------------
# 5 / 6 / 7. CSV 公式注入、restore 纵深防御、流式上传限长
# ---------------------------------------------------------------------------


def _insert_terminal_report(
    db: Database, report_id: str, report_no: str, *, sn: str = "SN-BASE-1", product_model: str = "产品A",
    station: str = "ST-01", operator: str = "张三", script_name: str = "标定流程", duration_ms: int = 1000,
) -> None:
    now = utc_now_str()
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
            (sn, product_model, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) VALUES (?, ?, ?, 1, 1, '{}', ?, ?, 'PASS', 0, 0, ?)",
            (f"run_{report_id}", sn, product_model, station, operator, now),
        )
        conn.execute(
            "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, script_version, "
            "status, summary_json, fail_names_json, report_json, started_at, finished_at, duration_ms, mes_status, mes_attempts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'PASS', '{\"passed\":1,\"total\":1}', '', '{}', ?, ?, ?, 'PENDING', 0)",
            (report_id, report_no, sn, f"run_{report_id}", product_model, station, operator, script_name, now, now, duration_ms),
        )


def utc_now_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_export_reports_csv_formula_injection_sanitized(app_client):
    _insert_terminal_report(
        app_client.db, "rpt-csv-bad", "=HYPERLINK(\"http://evil\")",
        sn="+CMD|' /C calc", product_model="-2+3", station="@SUM(A1)", operator="\t=cmd", script_name="\r=evil",
    )
    _insert_terminal_report(
        app_client.db, "rpt-csv-ok", "RPT-NORMAL-2", sn="SN-正常-02", product_model="正常型号",
        station="工站一", operator="李四", script_name="普通流程", duration_ms=-50,
    )
    response = app_client.client.get("/api/reports/export.csv")
    assert response.status_code == 200, response.text
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert len(rows) == 3
    by_id = {row[0].lstrip("'"): row for row in rows[1:]}
    bad = by_id["=HYPERLINK(\"http://evil\")"]
    # 列序：报告编号, SN, 产品型号, 工站, 操作员, 测试流程, 流程版本, 结果, 通过/总数, 开始时间, 完成时间, 耗时(ms), MES 状态, MES 上传次数
    assert bad[0].startswith("'=")
    assert bad[1].startswith("'+")
    assert bad[2].startswith("'-")
    assert bad[3].startswith("'@")
    assert bad[4].startswith("'\t")
    assert bad[5].startswith("'\r")

    ok_row = by_id["RPT-NORMAL-2"]
    assert ok_row[1] == "SN-正常-02" and ok_row[2] == "正常型号" and ok_row[3] == "工站一"
    assert ok_row[4] == "李四" and ok_row[5] == "普通流程" and ok_row[11] == "-50"


def test_restore_report_requires_admin_even_with_mes_feature(app_client, monkeypatch):
    _insert_terminal_report(app_client.db, "rpt-restore-1", "RPT-RESTORE-1")
    app_client.db.execute(
        "UPDATE reports SET deleted_at = ? WHERE id = ?", (utc_now_str(), "rpt-restore-1"),
    )
    created = app_client.client.post("/api/auth/users", json={
        "username": "mes_only_user", "display_name": "仅MES权限", "role": "operator", "password": "mespass12345",
    })
    assert created.status_code == 201, created.text
    updated = app_client.client.put("/api/auth/users/mes_only_user/features", json={"features": ["mes"]})
    assert updated.status_code == 200, updated.text

    mes_client = TestClient(app_module.app)
    login = mes_client.post("/api/auth/login", json={"username": "mes_only_user", "password": "mespass12345"})
    assert login.status_code == 200
    forbidden = mes_client.post("/api/reports/rpt-restore-1/restore")
    assert forbidden.status_code == 403, forbidden.text
    assert app_client.db.one("SELECT deleted_at FROM reports WHERE id = ?", ("rpt-restore-1",))["deleted_at"]

    # 纵深防御：即便 _report_row 后续被改动而放行已删行，函数内部角色校验仍然拦截非管理员
    original_report_row = app_module._report_row
    monkeypatch.setattr(app_module, "_report_row", lambda report_id, request: {"id": report_id, "deleted_at": "x"})
    fake_request = SimpleNamespace(state=SimpleNamespace(user={"role": "operator", "username": "mes_only_user"}))
    with pytest.raises(HTTPException) as exc_info:
        app_module.restore_report("rpt-restore-1", fake_request)
    assert exc_info.value.status_code == 403
    monkeypatch.setattr(app_module, "_report_row", original_report_row)

    admin_ok = app_client.client.post("/api/reports/rpt-restore-1/restore")
    assert admin_ok.status_code == 200, admin_ok.text
    assert app_client.db.one("SELECT deleted_at FROM reports WHERE id = ?", ("rpt-restore-1",))["deleted_at"] is None


def test_manual_upload_streaming_limit_stops_reading_without_content_length(app_client, monkeypatch):
    connect = app_client.client.post("/api/manual/carvera/connect", json={"transport": "simulator"})
    assert connect.status_code == 200, connect.text
    monkeypatch.setattr(app_module, "MAX_MANUAL_UPLOAD_BYTES", 10)

    empty = app_client.client.post("/api/manual/carvera/files/upload", params={"name": "empty.nc"}, content=b"")
    assert empty.status_code == 422, empty.text

    declared_big = app_client.client.post(
        "/api/manual/carvera/files/upload", params={"name": "big.nc"}, content=b"x" * 64,
    )
    assert declared_big.status_code == 413, declared_big.text

    # httpx TestClient 会预缓冲同步生成器；用真实 ASGI Request(receive) 精确验证服务端 stream() 拉取次数
    parts = [b"aaaa", b"bbbb", b"cccc", b"dddd"]
    pulls = 0

    async def receive() -> dict[str, Any]:
        nonlocal pulls
        idx = pulls
        pulls += 1
        return {
            "type": "http.request",
            "body": parts[idx] if idx < len(parts) else b"",
            "more_body": idx < len(parts) - 1,
        }

    scope = {"type": "http", "method": "POST", "path": "/api/manual/carvera/files/upload", "headers": []}
    stream_request = Request(scope, receive)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(app_module.manual_carvera_upload(
            stream_request, path="/sd/gcodes", name="chunked.bin", timeout_ms=30000,
        ))
    assert exc_info.value.status_code == 413
    assert pulls == 3 < len(parts), f"服务端超限后应停止读取后续分块，实际 receive 拉取 {pulls} 次"

    # HTTP 层无 Content-Length 的分块请求同样返回 413（原状态码不变）
    chunked = app_client.client.post(
        "/api/manual/carvera/files/upload", params={"name": "chunked.bin"},
        content=iter([b"abcd", b"efghij", b"klmnopqrstuv"]),
    )
    assert "content-length" not in chunked.request.headers
    assert chunked.status_code == 413, chunked.text

    monkeypatch.setattr(app_module, "MAX_MANUAL_UPLOAD_BYTES", 1024)
    normal = app_client.client.post(
        "/api/manual/carvera/files/upload", params={"path": "/sd/gcodes", "name": "small.nc"}, content=b"G21\n",
    )
    assert normal.status_code == 200 and normal.json()["size"] == 4


# ---------------------------------------------------------------------------
# Hub 批量造数辅助
# ---------------------------------------------------------------------------

_HUB_RUN_COLS = (
    "id, station_code, device_id, sn, product_model, flow_uid, flow_version, flow_hash, flow_snapshot_hash, "
    "operator, status, error, debug, started_at, finished_at, duration_ms, clock_skew_ms, received_at"
)
_HUB_REPORT_COLS = (
    "report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, status, summary_json, "
    "artifact_path, artifact_sha256, artifact_bytes, started_at, finished_at, duration_ms, mes_status, "
    "mes_attempts, deleted_at, received_at"
)


def _bulk_hub_reports(db: Any, rows: list[dict[str, Any]]) -> None:
    run_sql = f"INSERT INTO test_runs({_HUB_RUN_COLS}) VALUES ({','.join(['?'] * 18)})"
    report_sql = f"INSERT INTO reports({_HUB_REPORT_COLS}) VALUES ({','.join(['?'] * 19)})"
    item_sql = (
        "INSERT INTO test_items(run_id, item_id, node_id, path, iteration, item_name, sequence, status, expected, actual, "
        "message, attempts, details_json, prints_json, started_at, finished_at, duration_ms, skipped) "
        f"VALUES ({','.join(['?'] * 18)})"
    )
    with db.transaction() as conn:
        for row in rows:
            rid, sn, status, ts = row["run_id"], row["sn"], row["status"], row["started_at"]
            conn.execute(run_sql, (
                rid, row.get("station", "ST-A"), None, sn, "PROD-1", "", 1, None, None, "op", status, "", 0,
                ts, ts, 1000, 0, ts,
            ))
            conn.execute(report_sql, (
                row["report_no"], rid, row.get("station", "ST-A"), sn, "PROD-1", "", 1, status, "{}",
                f"artifacts/{row['report_no']}.json", "0" * 64, 0, ts, ts, 1000, "PENDING", 0,
                row.get("deleted_at"), ts,
            ))
            for item in row.get("items", []):
                conn.execute(item_sql, (
                    rid, f"{rid}_i{item['sequence']}", f"n{item['sequence']}", f"/{item['sequence']}", 0,
                    item["item_name"], item["sequence"], item["status"], item.get("expected", ""),
                    item.get("actual", ""), item.get("message", ""), 1, "[]", "[]", ts, ts, 100, 0,
                ))


def _ts(offset_seconds: float) -> str:
    base = datetime(2026, 12, 1, tzinfo=UTC)
    return (base + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 8. Hub SN 追溯：全量 summary + 最新 200 条明细
# ---------------------------------------------------------------------------


def test_sn_trace_summary_uses_all_undeleted_reports_and_recent_details(tmp_path):
    db, hub_app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(hub_app) as client:
        hub_login(client)
        sn = "SN-TRACE-DEEP"
        rows = []
        for i in range(1, 206):
            status = "FAIL" if i in {1, 50, 203, 204} else "PASS"
            items = []
            if i == 203:
                items = [{
                    "item_name": "第203次绝缘耐压", "status": "FAIL", "sequence": 1,
                    "expected": "100", "actual": "42", "message": "耐压不足-203",
                }]
            rows.append({
                "report_no": f"RPT-T-{i:04d}", "run_id": f"run_trace_{i:04d}", "sn": sn,
                "status": status, "started_at": _ts(i * 60), "deleted_at": _ts(99999) if i == 204 else None,
                "items": items,
            })
        _bulk_hub_reports(db, rows)
        seed_repair(db, sn, created_at=_ts(12000), deleted=False)
        seed_repair(db, sn, created_at=_ts(12100), deleted=True)

        resp = client.get(f"/api/hub/sn/{sn}")
        assert resp.status_code == 200, resp.text
        site = resp.json()["sites"][0]
        summary = site["summary"]
        assert (summary["tests"], summary["passed"], summary["failed"]) == (204, 201, 3)
        assert (summary["first_status"], summary["last_status"]) == ("FAIL", "PASS")
        assert summary["first_pass"] is False and summary["rework"] is True and summary["fixed"] is True
        assert site["tests_total"] == 204
        assert summary["repairs"] == 1 and len(site["repairs"]) == 1 and site["repairs"][0]["deleted"] is False

        assert site["latest_fail"] and site["latest_fail"]["report_no"] == "RPT-T-0203"
        assert site["failed_items"], "最新失败报告的失败项不应因超过 200 条而丢失"
        assert all(item["report_no"] == "RPT-T-0203" for item in site["failed_items"])
        assert site["failed_items"][0]["item_name"] == "第203次绝缘耐压"

        assert len(site["tests"]) == 200
        report_nos = {row["report_no"] for row in site["tests"]}
        assert "RPT-T-0205" in report_nos and site["tests"][0]["report_no"] == "RPT-T-0205"
        assert "RPT-T-0204" not in report_nos, "回收站报告不应混入 tests 明细"
        assert all(row["deleted"] is False for row in site["tests"])


# ---------------------------------------------------------------------------
# 9. Hub 报告深分页超过 2000 不空页、不漏不重
# ---------------------------------------------------------------------------


def test_hub_reports_pagination_beyond_2000_single_and_multi_site(tmp_path):
    # 单库分支（厂内 Hub）
    db, hub_app = make_hub(tmp_path / "single", uplink_autostart=False)
    with TestClient(hub_app) as client:
        hub_login(client)
        total_single = 2050
        _bulk_hub_reports(db, [
            {
                "report_no": f"RPT-S-{i:05d}", "run_id": f"run_s_{i:05d}", "sn": f"SN-S-{i:05d}",
                "status": "PASS", "started_at": _ts(i),
            }
            for i in range(total_single)
        ])
        expected_desc = [f"RPT-S-{i:05d}" for i in reversed(range(total_single))]
        for offset in (1950, 2000):
            resp = client.get("/api/reports", params={"limit": 50, "offset": offset})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["total"] == total_single
            assert [item["report_no"] for item in body["items"]] == expected_desc[offset : offset + 50]
        p1 = client.get("/api/reports", params={"limit": 50, "offset": 1950}).json()["items"]
        p2 = client.get("/api/reports", params={"limit": 50, "offset": 2000}).json()["items"]
        combined_ids = [item["report_no"] for item in p1 + p2]
        assert len(combined_ids) == len(set(combined_ids)) == 100

    # 多站点合并分支（云端不指定 site，跨两站归并）
    with make_cloud(tmp_path / "multi") as (client, ctx):
        add_site(client, "s1", "站点一")
        add_site(client, "s2", "站点二")
        per_site = 1100
        for code in ("s1", "s2"):
            site_db = ctx.data_for(code)
            # s1 用偶数秒、s2 用奇数秒错开时间戳，跨站全局 DESC 顺序严格交错可预测
            offset_s = 0 if code == "s1" else 1
            _bulk_hub_reports(site_db, [
                {
                    "report_no": f"RPT-{code.upper()}-{i:05d}", "run_id": f"run_{code}_{i:05d}",
                    "sn": f"SN-{code}-{i}", "status": "PASS", "started_at": _ts(2 * i + offset_s),
                }
                for i in range(per_site)
            ])
        expected_desc: list[str] = []
        for i in reversed(range(per_site)):
            expected_desc.append(f"RPT-S2-{i:05d}")
            expected_desc.append(f"RPT-S1-{i:05d}")
        for offset in (1950, 2000, 2100):
            body = client.get("/api/reports", params={"limit": 50, "offset": offset}).json()
            assert body["total"] == 2200
            assert [item["report_no"] for item in body["items"]] == expected_desc[offset : offset + 50]


# ---------------------------------------------------------------------------
# 10. Hub 云端审计统计支持 site 参数并隔离缓存
# ---------------------------------------------------------------------------


def _insert_site_audit(db: Any, local_id: int, action: str) -> None:
    created = utc_now_str()
    db.execute(
        "INSERT INTO audit_logs(station_code, device_key, local_id, created_at, username, role, action, target, "
        "detail_json, ip, status_code, success, received_at) "
        "VALUES ('ST-A', 'dev_x', ?, ?, 'alice', 'operator', ?, 'target', '{}', '', 200, 1, ?)",
        (local_id, created, action, created),
    )


def test_hub_audit_site_filter_404_and_cache_isolation(tmp_path):
    with make_cloud(tmp_path) as (client, ctx):
        add_site(client, "site_a", "A 站")
        add_site(client, "site_b", "B 站")
        _insert_site_audit(ctx.data_for("site_a"), 1, "A站保存参数")
        _insert_site_audit(ctx.data_for("site_b"), 1, "B站保存参数")
        hub_audit_record(ctx.identity, None, "控制台全局操作", "全局对象")

        both = client.get("/api/hub/stats/audit", params={"range": "24h", "source": "terminal"})
        assert both.status_code == 200, both.text
        both_data = both.json()
        assert both_data["summary"]["events"] == 2
        assert {event["site"] for event in both_data["events"]} == {"site_a", "site_b"}

        only_a = client.get(
            "/api/hub/stats/audit", params={"range": "24h", "site": "site_a", "source": "terminal"},
        ).json()
        assert only_a["site"] == "site_a" and only_a["summary"]["events"] == 1
        assert [event["action"] for event in only_a["events"]] == ["A站保存参数"]

        # 紧接着查 B（验证缓存 key 含 site，不会误命中刚才 A 的缓存）
        only_b = client.get("/api/hub/stats/audit", params={"range": "24h", "site": "site_b"}).json()
        assert only_b["site"] == "site_b" and only_b["summary"]["events"] == 1
        assert [event["action"] for event in only_b["events"]] == ["B站保存参数"]
        assert all(event["site"] == "site_b" for event in only_b["events"])

        assert client.get("/api/hub/stats/audit", params={"site": "nope"}).status_code == 404
        assert client.get(
            "/api/hub/stats/audit", params={"site": "nope", "source": "terminal"},
        ).status_code == 404

        spec = client.get("/openapi.json")
        assert spec.status_code == 200
        params = spec.json()["paths"]["/api/hub/stats/audit"]["get"]["parameters"]
        site_params = [p for p in params if p["name"] == "site" and p["in"] == "query"]
        assert len(site_params) == 1


def test_pdf_assertion_summary_handles_mixed_values_and_nonfinite_numbers():
    from testsystem.report_item_format import summarize_assertions

    assertions = [
        {"actual": "超时无数据", "operator": "gte", "expected": 10, "passed": False, "label": "电压"},
        {"actual": "12.5", "operator": "gte", "expected": 10, "passed": True, "label": "电压"},
        {"actual": "18", "operator": "gte", "expected": 10, "passed": True, "label": "电压"},
    ]
    lines = summarize_assertions(assertions)
    assert len(lines) == 1
    assert "12.5 ~ 18（另含非数值：超时无数据）" in lines[0]
    assert "通过 2/3" in lines[0]

    overflow = summarize_assertions([
        {"actual": "1e999", "operator": "gte", "expected": 10, "passed": True, "label": "溢出"},
    ])
    assert "Infinity" not in overflow[0] and "1e999" in overflow[0]
