"""终端「调试模式」与同步默认值（docs/DEV_DEBUG.md 的方案 B 与默认关同步）。

调试模式（系统设置 debug_mode，仅管理员可切）：
- 同步后台线程与自动查找一律视为停用（manager 的 _prepare / _discovery_active / test_connection）；
- 运行收尾不进同步发件箱——切回正式模式也不会把调试期间攒的数据补传上去；
- 页面顶部横幅与数据同步页提示读 /api/health 与 /api/hub/status 里的 debug_mode 字段。

0.16.0 起新终端同步默认关闭（DEFAULT_HUB_CONFIG 的 enabled/discovery = False）：调试/待装机终端
落在产线局域网里时不会自己连上生产 Hub；要接主服务端的终端由管理员显式开启。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.hubsync import hub_settings
from testsystem.hubsync.manager import HubError, SyncManager


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def api(tmp_path, monkeypatch):
    database = Database(tmp_path / "debug-mode.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield database, client


def make_engineer(client: TestClient) -> TestClient:
    """建一个工程师账号并登录：默认功能含 sync（同步状态只读），没有系统设置权限。"""
    created = client.post("/api/auth/users", json={
        "username": "eng1", "display_name": "测试工程师", "role": "engineer", "password": "engineer123",
    })
    assert created.status_code == 201, created.text
    engineer = TestClient(app_module.app)
    login(engineer, "eng1", "engineer123")
    return engineer


def one_step_script() -> dict:
    """一个纯 set/assert 测试项的 v1 流程：不触碰硬件，正式与调试运行都能跑。"""
    return {
        "schema_version": 1,
        "name": "调试模式演示流程",
        "product_model": "DBG-300",
        "variables": {},
        "steps": [{
            "id": "step1", "name": "第一步", "protocol": "simulator",
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "set", "variable": "var_step1", "value": "1"},
                {"type": "assert", "actual": "${var_step1}", "operator": "equals", "expected": "1"},
            ],
        }],
    }


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


def run_outbox_count(database: Database) -> int:
    """发件箱里运行包（kind='run'）的数量；流程等主数据包不算。"""
    return database.one("SELECT COUNT(*) AS n FROM sync_outbox WHERE kind = 'run'")["n"]


# ---------- 新终端的同步默认值 ----------


def test_fresh_terminal_sync_off_by_default(tmp_path) -> None:
    """新装的终端（没保存过配置）：同步与自动查找默认关闭，处于“未启用”而不是“正在查找”。"""
    edge = Database(tmp_path / "fresh.db")
    edge.initialize()
    manager = SyncManager(edge)
    fresh = hub_settings.load_config(edge)
    assert fresh["enabled"] is False and fresh["discovery"] is False
    assert fresh["url"] == "" and fresh["token"] == "" and fresh["discovery_port"] == 8100
    assert manager.status()["discovering"] is False and manager._prepare() is None
    # 要接主服务端的终端：页面上显式开启后恢复原行为（没有地址且开着查找 = 正在查找）
    hub_settings.save_config(edge, {"enabled": True, "discovery": True})
    fresh = hub_settings.load_config(edge)
    assert fresh["enabled"] is True and manager.status()["discovering"] is True


# ---------- 调试模式：设置项与权限 ----------


def test_debug_mode_roundtrip_and_permissions(api) -> None:
    """调试模式仅管理员可切；切完 /api/settings 与 /api/health 都能看到。"""
    database, admin = api
    engineer = make_engineer(admin)
    assert engineer.put("/api/settings", json={"debug_mode": True}).status_code == 403
    assert database.setting("debug_mode", False) is False, "被拒的设置不能落库"

    saved = admin.put("/api/settings", json={"debug_mode": True})
    assert saved.status_code == 200, saved.text
    assert saved.json()["debug_mode"] is True
    assert database.setting("debug_mode") is True
    health = admin.get("/api/health").json()
    assert health["debug_mode"] is True

    saved = admin.put("/api/settings", json={"debug_mode": False})
    assert saved.json()["debug_mode"] is False
    assert admin.get("/api/health").json()["debug_mode"] is False


# ---------- 调试模式：同步与自动查找停用 ----------


def test_debug_mode_blocks_sync_manager(api) -> None:
    """调试模式开着时：推拉/握手全部空转、测试连接给出明确提示、自动查找不再进行。"""
    database, _admin = api
    manager = SyncManager(database)
    database.save_setting("debug_mode", True)
    hub_settings.save_config(database, {"enabled": True, "url": "http://127.0.0.1:9", "station_code": "ST-A"})

    assert manager._prepare() is None, "调试模式下不该发起任何握手"
    status = manager.status()
    assert status["debug_mode"] is True and status["discovering"] is False
    with pytest.raises(HubError, match="调试模式"):
        manager.test_connection()

    # 开着自动查找但没有地址：正常情况下是“正在查找”，调试模式下强制不找
    hub_settings.save_config(database, {"url": "", "discovery": True})
    assert manager._discovery_active(hub_settings.load_config(database)) is False

    # 切回正式模式：状态恢复，配置齐全时不再被调试模式拦（这里是缺地址的配置错误）
    database.save_setting("debug_mode", False)
    assert manager.status()["debug_mode"] is False
    with pytest.raises(ValueError, match="主服务端地址"):
        manager.test_connection()


# ---------- 调试模式：运行不进发件箱 ----------


def test_debug_mode_skips_run_outbox(api) -> None:
    """调试模式开着时运行（含单步调试）不打包进发件箱；关掉后恢复入队——对照用例证明是开关在起作用。"""
    database, admin = api
    script = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_debug_mode"}, json={"definition": one_step_script()})
    assert script.status_code == 201, script.text
    script_id = script.json()["id"]

    # 调试模式 + 单步调试运行：调试数据不出本机
    database.save_setting("debug_mode", True)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-MODE-1", "script_id": script_id, "debug": {"mode": "only", "target": "step1"},
    })
    assert run.status_code == 201, run.text
    finished = wait_run_finished(admin, run.json()["id"])
    assert finished["status"] == "PASS" and finished["report_id"] is None
    assert run_outbox_count(database) == 0

    # 调试模式关闭 + 单步调试运行：恢复原有行为（运行包照常入队，供 Hub 统计调试次数）
    database.save_setting("debug_mode", False)
    run = admin.post("/api/test-runs", json={
        "sn": "DBG-MODE-2", "script_id": script_id, "debug": {"mode": "only", "target": "step1"},
    })
    assert run.status_code == 201, run.text
    wait_run_finished(admin, run.json()["id"])
    assert run_outbox_count(database) == 1

    # 正式运行同样受开关控制：关闭时入队，打开时不入队
    scanned = admin.post("/api/test-runs/scan", json={"sn": "DBG-FORMAL-1", "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"] is True, scanned.text
    run = admin.post("/api/test-runs", json={"sn": "DBG-FORMAL-1", "script_id": script_id})
    assert run.status_code == 201, run.text
    finished = wait_run_finished(admin, run.json()["id"])
    assert finished["status"] == "PASS" and finished["report_id"]
    assert run_outbox_count(database) == 2

    database.save_setting("debug_mode", True)
    scanned = admin.post("/api/test-runs/scan", json={"sn": "DBG-FORMAL-2", "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"] is True, scanned.text
    run = admin.post("/api/test-runs", json={"sn": "DBG-FORMAL-2", "script_id": script_id})
    assert run.status_code == 201, run.text
    wait_run_finished(admin, run.json()["id"])
    assert run_outbox_count(database) == 2, "调试模式开着时正式运行也不入队"
