from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.flasher import register_firmware


@pytest.fixture()
def bench_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "bench.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.flash_jobs, "_db", database)
    monkeypatch.setattr(app_module.flash_jobs, "_occupied_resources", lambda: {})
    app_module.flash_jobs._stopping = False  # 上个用例的 shutdown 会置位，复位后本用例的任务才能跑
    source = tmp_path / "bench_v1.0.0.bin"
    source.write_bytes(b"\x11\x22\x33\x44" * 32)
    register_firmware(source, version="1.0.0")
    RESOURCES_RESET = True
    from testsystem.comm_resources import RESOURCES

    RESOURCES.reset()
    yield database
    app_module.flash_jobs.shutdown()
    RESOURCES.reset()


def login(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text


def test_profiles_roundtrip(bench_env):
    client = TestClient(app_module.app)
    login(client)
    got = client.get("/api/flasher/profiles")
    assert got.status_code == 200
    assert got.json()["default"] == "default"
    assert got.json()["profiles"][0]["backend"] == "simulator"

    saved = client.put("/api/flasher/profiles", json={
        "default": "工位1",
        "profiles": [
            {"name": "工位1", "backend": "simulator", "config": {"step_delay_ms": 10}},
            {"name": "主板", "backend": "stm32_isp", "config": {"port": "COM7", "enter_mode": "dtr_rts"}},
        ],
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["default"] == "工位1"
    # 旧 flasher 键同步成默认通道
    legacy = bench_env.setting("flasher")
    assert legacy == {"backend": "simulator", "config": {"step_delay_ms": 10}}

    dup = client.put("/api/flasher/profiles", json={
        "default": "工位1",
        "profiles": [
            {"name": "工位1", "backend": "simulator", "config": {}},
            {"name": "工位1", "backend": "jlink", "config": {}},
        ],
    })
    assert dup.status_code == 422
    assert "重复" in dup.json()["detail"]


def test_flash_job_submit_and_poll(bench_env):
    # 前面的用例可能改过通道配置：先恢复成默认的 simulator 通道
    bench_env.save_setting("flasher_profiles", {
        "default": "default",
        "profiles": [{"name": "default", "backend": "simulator", "config": {"step_delay_ms": 10}}],
    })
    client = TestClient(app_module.app)
    login(client)
    created = client.post("/api/flash-jobs", json={
        "items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": "SN-BENCH", "target": "A1"}],
    })
    assert created.status_code == 201, created.text
    job = created.json()[0]
    assert job["status"] in {"QUEUED", "RUNNING", "OK"}

    deadline = time.monotonic() + 15
    status = None
    while time.monotonic() < deadline:
        active = client.get("/api/flash-jobs/active").json()
        if not active:
            break
        time.sleep(0.05)
    history = client.get("/api/flash-jobs").json()
    assert history and history[0]["status"] == "OK"
    assert history[0]["details"].get("duration_ms", 0) >= 0
    # flash_records 同步留痕，SN 可追溯
    records = client.get("/api/test-runs/none")  # 404 无碍
    row = bench_env.one("SELECT ok, sn FROM flash_records WHERE sn = 'SN-BENCH'")
    assert row is not None and row["ok"] == 1


def test_flash_job_validation_errors(bench_env):
    client = TestClient(app_module.app)
    login(client)
    missing = client.post("/api/flash-jobs", json={"items": [{"profile": "default", "firmware": "nope.bin"}]})
    assert missing.status_code == 409
    assert "未登记" in missing.json()["detail"]
    empty = client.post("/api/flash-jobs", json={"items": []})
    assert empty.status_code == 422  # pydantic min_length


def test_serial_ports_endpoint(bench_env):
    client = TestClient(app_module.app)
    login(client)
    ports = client.get("/api/serial-ports")
    assert ports.status_code == 200
    assert isinstance(ports.json(), list)


def test_compile_flash_action_with_channel(bench_env):
    """flash 动作的 flasher 字段：合法通道名随动作一起编译固化。"""
    definition = {
        "schema_version": 1,
        "name": "通道烧录",
        "product_model": "BENCH",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "烧录", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "flash", "firmware": "bench_v1.0.0.bin", "flasher": "default", "options": {}}],
        }],
    }
    compiled = compile_script(definition)
    assert compiled["steps"][0]["actions"][0]["flasher"] == "default"


def test_compile_flash_action_blank_channel_rejected(bench_env):
    definition = {
        "schema_version": 1,
        "name": "通道烧录",
        "product_model": "BENCH",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "烧录", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "flash", "firmware": "bench_v1.0.0.bin", "flasher": "  ", "options": {}}],
        }],
    }
    from testsystem.compiler import ScriptValidationError

    with pytest.raises(ScriptValidationError, match="flasher"):
        compile_script(definition)


def test_flow_resource_conflict_covers_flasher_channel(bench_env):
    """流程 flash 动作指定的通道占的串口被别人占用：开始测试被 409 拦下。"""
    from testsystem.comm_resources import RESOURCES

    database = bench_env
    database.save_setting("flasher_profiles", {
        "default": "default",
        "profiles": [{"name": "default", "backend": "stm32_isp", "config": {"port": "COM77"}}],
    })
    definition = {
        "schema_version": 1,
        "name": "通道烧录",
        "product_model": "BENCH",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "烧录", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "flash", "firmware": "bench_v1.0.0.bin", "options": {}}],
        }],
    }
    row = database.one("SELECT id FROM scripts LIMIT 1")
    import json

    database.execute(
        "UPDATE scripts SET definition_json = ?, product_model = 'BENCH' WHERE id = ?",
        (json.dumps(definition), row["id"]),
    )
    RESOURCES.bind("占用者", "手动控制测试", ["serial:COM77"])
    try:
        client = TestClient(app_module.app)
        login(client)
        # 先绑定 SN（products 表）
        database.execute(
            "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES ('SN-CH', 'BENCH', '2026-12-08')"
        )
        response = client.post("/api/test-runs", json={"sn": "SN-CH", "script_id": row["id"]})
        assert response.status_code == 409
        assert "串口 COM77" in response.json()["detail"]
    finally:
        RESOURCES.release("占用者")


def test_delete_firmware_api(bench_env):
    """删除固件：清单与文件一并移除；被启用中的流程引用时 409 拒绝；未登记 404。"""
    client = TestClient(app_module.app)
    login(client)
    assert client.get("/api/firmware").json()[0]["name"] == "bench_v1.0.0.bin"

    deleted = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["ok"] is True
    assert client.get("/api/firmware").json() == []
    missing = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert missing.status_code == 404
    assert "未登记" in missing.json()["detail"]


def test_delete_firmware_blocked_when_referenced(bench_env):
    """启用中的流程 flash 动作按名引用固件：删除返回 409 并列出流程名；停用后可删。"""
    client = TestClient(app_module.app)
    login(client)
    definition = {
        "schema_version": 1,
        "name": "引用固件的流程",
        "product_model": "DEMO",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "烧录", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "flash", "firmware": "bench_v1.0.0.bin", "options": {}}],
        }],
    }
    saved = client.post("/api/scripts", json={"definition": definition})
    assert saved.status_code == 201, saved.text
    script_id = saved.json()["id"]

    blocked = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert blocked.status_code == 409
    assert "引用固件的流程" in blocked.json()["detail"]
    assert client.get("/api/firmware").json()[0]["name"] == "bench_v1.0.0.bin"

    disabled = client.delete(f"/api/scripts/{script_id}")
    assert disabled.status_code == 200, disabled.text
    ok = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert ok.status_code == 200 and ok.json()["ok"] is True
