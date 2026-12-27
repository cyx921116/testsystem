"""手动控制会话交互测试：对齐 Makera Studio 的初始化、轮询、软限位预检、忙门禁、急停直通与心跳监测。"""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.manual_session import ManualCarveraSession, default_machine_config, parse_machine_config


def _close_manual_session() -> None:
    with app_module._manual_lock:
        session = app_module._manual_session.get("session")
        protocol = app_module._manual_session.get("protocol")
        app_module._manual_session.update(protocol=None, session=None, config=None, connected_at=None)
    if session is not None:
        session.close()
    elif protocol is not None:
        app_module._release_protocol(protocol)
    app_module.RESOURCES.release(app_module.MANUAL_OWNER)


@pytest.fixture()
def admin(tmp_path, monkeypatch) -> TestClient:
    database = Database(tmp_path / "manual-interaction.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    _close_manual_session()
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    yield client
    _close_manual_session()


def _connect_sim(client: TestClient) -> dict:
    resp = client.post("/api/manual/carvera/connect", json={"transport": "simulator"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _wait_for(cond, timeout_s: float = 3.0, interval_s: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval_s)
    return bool(cond())


def test_parse_machine_config_reads_soft_endstops_and_defaults() -> None:
    text = (
        "# 注释行\nsoft_endstop.enable true\nsoft_endstop.x_min -300.5 # 行尾注释\n"
        "soft_endstop.y_min -210\nsoft_endstop.z_min -120\nspindle.default_rpm 12000\n"
        "coordinate.clearance_x -8\ncoordinate.clearance_y -60\ncoordinate.clearance_z -4\n"
    )
    cfg = parse_machine_config(text)
    assert cfg["source"] == "sd_config" and cfg["loaded_keys"] == 8
    assert cfg["soft_endstop"]["enabled"] is True
    assert cfg["soft_endstop"]["min"] == {"X": -300.5, "Y": -210.0, "Z": -120.0}
    assert cfg["soft_endstop"]["max"]["X"] == 0.0
    assert cfg["spindle_default_rpm"] == 12000.0 and cfg["clearance"]["x"] == -8.0

    off = parse_machine_config("soft_endstop.enable false\nsoft_endstop.x_min -50\n")
    assert off["soft_endstop"]["enabled"] is False and off["soft_endstop"]["min"]["X"] == -50.0
    fallback = parse_machine_config("")
    assert fallback["source"] == "default" and fallback["soft_endstop"]["min"] == default_machine_config()["soft_endstop"]["min"]


def test_session_init_loads_config_info_and_background_polls(admin: TestClient) -> None:
    data = _connect_sim(admin)
    assert data["status"]["state"] == "Idle"

    snap = admin.get("/api/manual/carvera/state").json()
    assert snap["connected"] is True
    # /sd/config.txt 已由会话下载并解析（不是页面硬编码）
    assert snap["machine_config"]["source"] == "sd_config"
    assert snap["machine_config"]["soft_endstop"]["min"] == {"X": -302.0, "Y": -212.0, "Z": -121.0}
    assert snap["device_info"]["sn"] == "A1SSIM0001"
    assert snap["device_info"]["version"]
    assert snap["device_info"]["model"]
    assert snap["heartbeat"]["timeout_ms"] == 30000 and snap["heartbeat"]["ok"] is True

    # 后台线程按 500ms ? / 700ms diagnose 自动轮询（前端只读 /state 内存快照、不发设备查询）
    assert _wait_for(
        lambda: (
            (s := admin.get("/api/manual/carvera/state").json())["stats"]["status_polls"] >= 2
            and s["diag"] is not None
            and s["stats"]["diag_polls"] >= 1
        ),
        timeout_s=3.5,
    ), "后台状态/诊断轮询没有运行"
    s = admin.get("/api/manual/carvera/state").json()
    assert s["status_age_ms"] < 2000 and s["diag_age_ms"] < 2000

    session = app_module._manual_session["session"]
    assert session is not None
    admin.post("/api/manual/carvera/disconnect")
    assert admin.get("/api/manual/carvera/state").json() == {"connected": False}
    assert _wait_for(lambda: session._thread is None or not session._thread.is_alive(), timeout_s=2.0), "断开后后台轮询线程未退出"


def test_jog_soft_limit_and_alarm_precheck_block_machine_commands(admin: TestClient) -> None:
    _connect_sim(admin)

    def jog(axis: str, distance: float):
        return admin.post("/api/manual/carvera/execute", json={"operation": "jog", "params": {"axis": axis, "distance": distance}})

    def status() -> dict:
        return admin.post("/api/manual/carvera/execute", json={"operation": "status", "params": {}}).json()["result"]

    # 初始 X=-1.0：正向 +10 会超出机床坐标上限 0 → 预检拦截、不下发
    rejected = jog("X", 10)
    assert rejected.status_code == 422 and "软限位" in rejected.json()["detail"]
    assert status()["mpos"][0] == -1.0

    # 负向正常移动可执行
    assert jog("X", -10).status_code == 200
    assert status()["mpos"][0] == -11.0

    # 逼近 -302 下限后再往外走 → 预检拦截；反向往行程内走则放行
    assert jog("X", -280).status_code == 200
    assert status()["mpos"][0] == -291.0
    blocked_low = jog("X", -20)
    assert blocked_low.status_code == 422 and "软限位" in blocked_low.json()["detail"]
    assert status()["mpos"][0] == -291.0
    assert jog("X", 5).status_code == 200 and status()["mpos"][0] == -286.0

    # 急停后进入 Alarm：后台轮询自动把 Alarm 刷进缓存；Alarm 下点动被预检拦截并提示解锁
    t0 = time.monotonic()
    estop = admin.post("/api/manual/carvera/execute", json={"operation": "estop", "params": {}})
    assert estop.status_code == 200 and time.monotonic() - t0 < 1.0
    assert _wait_for(lambda: (admin.get("/api/manual/carvera/state").json()["status"] or {}).get("state") == "Alarm", timeout_s=2.5)
    in_alarm = jog("X", -1)
    assert in_alarm.status_code == 422 and "Alarm" in in_alarm.json()["detail"]
    assert admin.post("/api/manual/carvera/execute", json={"operation": "unlock", "params": {}}).status_code == 200


def test_busy_guard_snapshot_and_diagnose_polling_switch(admin: TestClient, monkeypatch) -> None:
    _connect_sim(admin)
    session: ManualCarveraSession = app_module._manual_session["session"]
    original_execute = session.protocol.execute
    release_home = threading.Event()
    started_home = threading.Event()

    def slow_home(operation: str, params: dict):
        if operation == "home":
            started_home.set()
            release_home.wait(timeout=5.0)
        return original_execute(operation, params)

    monkeypatch.setattr(session.protocol, "execute", slow_home)

    errors: list[Exception] = []

    def run_home() -> None:
        try:
            session.execute("home", {})
        except Exception as exc:  # pragma: no cover - 线程异常汇总到主线程断言
            errors.append(exc)

    t = threading.Thread(target=run_home)
    t.start()
    try:
        assert started_home.wait(timeout=2.0)
        assert _wait_for(lambda: admin.get("/api/manual/carvera/state").json()["current_op"] == "home")
        snap = admin.get("/api/manual/carvera/state").json()
        assert snap["busy"] is True and snap["current_op"] == "home" and snap["status"] is not None

        t0 = time.monotonic()
        jog = admin.post("/api/manual/carvera/execute", json={"operation": "jog", "params": {"axis": "X", "distance": -1}})
        assert jog.status_code == 422 and "设备忙" in jog.json()["detail"]
        assert time.monotonic() - t0 < 0.5  # 忙门禁立即拒绝，不排队等待
    finally:
        release_home.set()
        t.join(timeout=5.0)
    assert not errors and admin.get("/api/manual/carvera/state").json()["busy"] is False

    # 关闭 diagnose 轮询后只跑 ? 状态轮询；重新打开后恢复
    admin.post("/api/manual/carvera/polling", json={"diagnose": False})

    def diag_polls() -> int:
        return admin.get("/api/manual/carvera/state").json()["stats"]["diag_polls"]

    # 关开关的那一刻可能有一轮 diagnose 轮询已经在路上（它出发时开关还开着，返回后才计数）：
    # 机器忙时这一轮会晚落地，先等计数稳定再取基线，别把这一轮算成「关了还在轮询」
    def diag_settled() -> bool:
        before = diag_polls()
        time.sleep(1.1)
        return diag_polls() == before

    assert _wait_for(diag_settled, timeout_s=6.0), "关闭 diagnose 轮询后计数仍在增长"
    s0 = admin.get("/api/manual/carvera/state").json()
    assert s0["diagnose_polling"] is False
    time.sleep(1.1)
    s1 = admin.get("/api/manual/carvera/state").json()
    assert s1["stats"]["diag_polls"] == s0["stats"]["diag_polls"]
    assert s1["stats"]["status_polls"] > s0["stats"]["status_polls"]

    admin.post("/api/manual/carvera/polling", json={"diagnose": True})
    assert _wait_for(
        lambda: admin.get("/api/manual/carvera/state").json()["stats"]["diag_polls"] > s1["stats"]["diag_polls"],
        timeout_s=2.0,
    )


def test_estop_realtime_write_does_not_wait_for_io_lock(admin: TestClient, monkeypatch) -> None:
    _connect_sim(admin)
    session: ManualCarveraSession = app_module._manual_session["session"]
    protocol = session.protocol
    original_execute = protocol.execute
    io_lock_held = threading.Event()
    release_command = threading.Event()

    def blocking_home(operation: str, params: dict):
        if operation == "home":
            with protocol._io_lock:
                io_lock_held.set()
                release_command.wait(timeout=3.0)
            return "ok"
        return original_execute(operation, params)

    monkeypatch.setattr(protocol, "execute", blocking_home)
    t = threading.Thread(target=lambda: session.execute("home", {}))
    t.start()
    try:
        assert io_lock_held.wait(timeout=2.0)
        assert _wait_for(lambda: session.snapshot()["busy"], timeout_s=1.0)
        t0 = time.monotonic()
        resp = admin.post("/api/manual/carvera/execute", json={"operation": "estop", "params": {}})
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200, resp.text
        assert elapsed < 0.8, f"急停被长指令阻塞了 {elapsed:.2f}s"
    finally:
        release_command.set()
        t.join(timeout=5.0)

    # 急停 0x18 已送达设备：机器进入 Alarm，后台轮询随后把状态同步到缓存
    assert protocol._io.device.state == "Alarm"
    assert _wait_for(lambda: (admin.get("/api/manual/carvera/state").json()["status"] or {}).get("state") == "Alarm", timeout_s=2.5)
