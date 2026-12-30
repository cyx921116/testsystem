from __future__ import annotations

import time
from pathlib import Path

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
            {"name": "主板", "backend": "forge_writer", "config": {"chip_index": 7}},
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


def test_flash_bench_state_persists_selected_stations_and_saved_params(bench_env):
    """烧录台工作台状态（已选工位 + 每行已保存参数 + 工位绑定任务 ID）落库，程序重启后仍能还原。"""
    client = TestClient(app_module.app)
    login(client)
    initial = client.get("/api/flash-bench")
    assert initial.status_code == 200
    assert initial.json()["rows"] == [] and initial.json()["row_job_ids"] == []

    state = {
        "rows": [
            {
                "backend": "esptool",
                "param": "COM5",
                "product": "MAKERA_A1S",
                "firmware": "fw_mainboard_001",
                "sn": "SN-SAVED-1",
                "target": "1",
                "config": {"baudrate": 921600, "verify": True, "chip": "esp32"},
                # 任务级烧录选项随行保存：关校验提速 + 显式超时
                "options": {"erase": True, "verify": False, "reset": True, "timeout_ms": 900000},
            },
            {
                "backend": "flashmagic",
                "param": "COM3",
                "product": "MAKERA_A1S",
                "firmware": "fw_boot_001",
                "sn": "",
                "target": "",
                "config": {"timeout_s": 600},
                "options": {},
            },
        ],
        # 工位 1 绑着进行中的任务 #17，工位 2 空闲：切页返回后进度仍回到原工位卡片
        "row_job_ids": [17, None],
    }
    saved = client.put("/api/flash-bench", json=state)
    assert saved.status_code == 200, saved.text
    assert saved.json()["rows"] == state["rows"]
    assert saved.json()["row_job_ids"] == [17, None]
    assert saved.json().get("updated_at")

    # 模拟程序重启：重新打开同一个数据库文件，保存的状态仍在；接口也原样返回
    restarted_db = Database(bench_env.path)
    stored = restarted_db.setting("flash_bench_state")
    assert stored["rows"] == state["rows"] and stored["row_job_ids"] == [17, None]
    again = client.get("/api/flash-bench")
    assert again.status_code == 200
    assert again.json()["rows"] == state["rows"] and again.json()["row_job_ids"] == [17, None]

    # 老版本保存的状态没有 row_job_ids：接口按空列表返回，不报错
    bench_env.save_setting("flash_bench_state", {"rows": state["rows"]})
    legacy = client.get("/api/flash-bench")
    assert legacy.status_code == 200 and legacy.json()["row_job_ids"] == []
    assert legacy.json()["rows"] == state["rows"]

    # 也允许保存空工位列表（不传 row_job_ids 时默认为空）
    cleared = client.put("/api/flash-bench", json={"rows": []})
    assert cleared.status_code == 200
    assert client.get("/api/flash-bench").json()["rows"] == []
    assert client.get("/api/flash-bench").json()["row_job_ids"] == []


def test_flash_bench_state_requires_flash_feature(bench_env):
    """烧录台状态与烧录任务一样归 flash 功能：没有该功能的账号不能读写。"""
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "operator", "password": "operator123"})
    assert response.status_code == 200, response.text
    assert client.get("/api/flash-bench").status_code == 403
    assert client.put("/api/flash-bench", json={"rows": []}).status_code == 403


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
        "profiles": [{"name": "default", "backend": "flashmagic", "config": {"serialport": "COM77"}}],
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
    saved = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flash_bench_api"}, json={"definition": definition})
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


def test_firmware_version_history_api(bench_env):
    """同名固件改版重传 = 版本历史新增一条（active 跟着新版走）：
    裸名校验当前版本、名称@版本 校验钉住的旧版、激活路由回滚、删当前版本自动移指针。"""
    from testsystem.config import data_dir

    client = TestClient(app_module.app)
    login(client)
    old = client.get("/api/firmware").json()[0]
    assert old["active"] is True

    source = data_dir().parent / "bench_v1.0.0.bin"
    source.write_bytes(b"\x55\x66\x77\x88" * 32)
    newer = client.post("/api/firmware", headers={"X-Change-Note": "Regression: test_flash_bench_api"}, json={"source": str(source), "version": "2.0.0", "set_active": True})
    assert newer.status_code == 201, newer.text
    listing = client.get("/api/firmware").json()
    assert len(listing) == 2
    assert {item["version"]: item["active"] for item in listing} == {"1.0.0": False, "2.0.0": True}

    # 裸名称 = 当前版本（2.0.0）；名称@版本 钉住旧版校验
    assert client.post("/api/firmware/bench_v1.0.0.bin/verify").json()["firmware"]["id"] == newer.json()["id"]
    pinned = client.post("/api/firmware/bench_v1.0.0.bin@1.0.0/verify")
    assert pinned.status_code == 200 and pinned.json()["firmware"]["id"] == old["id"]

    # 激活路由回滚到旧版：裸名称解析跟着切回去
    activated = client.post(f"/api/firmware/{old['id']}/activate", headers={"X-Change-Note": "Regression: test_flash_bench_api"})
    assert activated.status_code == 200, activated.text
    assert client.post("/api/firmware/bench_v1.0.0.bin/verify").json()["firmware"]["id"] == old["id"]

    # 当前版本已是 1.0.0（上一步回滚过）：按 ID 删掉历史版本 2.0.0，当前版本不受影响
    removed = client.delete(f"/api/firmware/{newer.json()['id']}")
    assert removed.status_code == 200, removed.text
    assert {item["version"] for item in client.get("/api/firmware").json()} == {"1.0.0"}
    assert client.post("/api/firmware/bench_v1.0.0.bin/verify").json()["firmware"]["id"] == old["id"]


def test_delete_firmware_guard_pinned_and_busy(bench_env):
    """流程用 名称@版本 钉住的版本删不得（单删与删整名都拦）；排队/执行中任务占用的版本也删不得。"""
    client = TestClient(app_module.app)
    login(client)
    entry = client.get("/api/firmware").json()[0]
    definition = {
        "schema_version": 1,
        "name": "钉版本的流程",
        "product_model": "DEMO",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "烧录", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "flash", "firmware": "bench_v1.0.0.bin@1.0.0", "options": {}}],
        }],
    }
    saved = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flash_bench_api"}, json={"definition": definition})
    assert saved.status_code == 201, saved.text

    blocked = client.delete(f"/api/firmware/{entry['id']}")
    assert blocked.status_code == 409
    assert "钉版本的流程" in blocked.json()["detail"]
    blocked_whole = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert blocked_whole.status_code == 409
    assert client.delete(f"/api/scripts/{saved.json()['id']}").status_code == 200

    # 排队任务占用（钉住这个版本的 ID）：单删与删整名都拦
    bench_env.execute(
        "INSERT INTO flash_jobs(profile, backend, manual, config_json, firmware_name, firmware_id, sn, status, "
        "progress, message, details_json, created_at, updated_at) "
        "VALUES ('p', 'simulator', 1, '{}', ?, ?, 'SN-Q', 'QUEUED', 0, '', '{}', "
        "'2026-12-13T00:00:00+00:00', '2026-12-13T00:00:00+00:00')",
        (entry["name"], entry["id"]),
    )
    busy = client.delete(f"/api/firmware/{entry['id']}")
    assert busy.status_code == 409 and "排队/执行中" in busy.json()["detail"]
    busy_whole = client.delete("/api/firmware/bench_v1.0.0.bin")
    assert busy_whole.status_code == 409 and "排队/执行中" in busy_whole.json()["detail"]


def wait_job(client: TestClient, job_id: int, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        active = [x for x in client.get("/api/flash-jobs/active").json() if x["id"] == job_id]
        if not active:
            return next(x for x in client.get("/api/flash-jobs").json() if x["id"] == job_id)
        time.sleep(0.05)
    raise AssertionError("任务超时未结束")


def test_flash_job_history_cleanup(bench_env):
    """历史清除：全部清除与单条删除都只动任务行，flash_records 追溯保留；进行中拒绝删。"""
    client = TestClient(app_module.app)
    login(client)
    bench_env.save_setting("flasher_profiles", {
        "default": "default",
        "profiles": [{"name": "default", "backend": "simulator", "config": {"step_delay_ms": 10}}],
    })
    first = client.post("/api/flash-jobs", json={"items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": "SN-CL1"}]})
    second = client.post("/api/flash-jobs", json={"items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": "SN-CL2"}]})
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    ids = [first.json()[0]["id"], second.json()[0]["id"]]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and client.get("/api/flash-jobs/active").json():
        time.sleep(0.05)

    # 单条删除：任务行没了，flash_records 保留
    one = client.delete(f"/api/flash-jobs/{ids[0]}")
    assert one.status_code == 200, (one.status_code, one.text)
    assert one.json()["ok"] is True
    assert all(job["id"] != ids[0] for job in client.get("/api/flash-jobs").json())
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records WHERE sn = 'SN-CL1'")["c"] == 1

    # 排队中的任务不能直接删（先取消或等结束）
    client.put("/api/flasher/profiles", json={"default": "default", "profiles": [
        {"name": "default", "backend": "simulator", "config": {"step_delay_ms": 300}},
    ]})
    client.delete("/api/flash-jobs")  # 先清掉前面的历史
    slow = client.post("/api/flash-jobs", json={"items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": "SN-CL3"}]})
    rid = slow.json()[0]["id"]
    time.sleep(0.05)  # 任务已出队进入执行
    refused = client.delete(f"/api/flash-jobs/{rid}")
    assert refused.status_code == 409, refused.text
    wait_ok = wait_job(client, rid)
    assert wait_ok["status"] == "OK"
    removed = client.delete(f"/api/flash-jobs/{rid}")
    assert removed.status_code == 200 and removed.json()["ok"] is True
    assert all(job["id"] != rid for job in client.get("/api/flash-jobs").json())
    # 追溯都在（删除任务行不影响 flash_records）
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records WHERE sn = 'SN-CL3'")["c"] == 1


def _wait_no_active(client: TestClient, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not client.get("/api/flash-jobs/active").json():
            return
        time.sleep(0.05)
    raise AssertionError("烧录任务没有在时限内结束")


def test_auto_sn_and_flash_records_api(bench_env, tmp_path):
    """没填 SN：按实际顺序生成 AUTO-000001/000002；记录可按 SN 查、导出 CSV、下载日志。"""
    import os

    bench_env.save_setting("flasher_profiles", {
        "default": "default",
        "profiles": [{"name": "default", "backend": "simulator", "config": {"step_delay_ms": 5}}],
    })
    client = TestClient(app_module.app)
    login(client)

    first = client.post("/api/flash-jobs", json={
        "items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": ""}],
    })
    assert first.status_code == 201, first.text
    assert first.json()[0]["sn"] == "AUTO-000001"
    _wait_no_active(client)
    second = client.post("/api/flash-jobs", json={
        "items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": ""}],
    })
    assert second.json()[0]["sn"] == "AUTO-000002"
    _wait_no_active(client)

    listed = client.get("/api/flash-records?sn=AUTO-00000")
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["total"] == 2
    assert [item["sn"] for item in payload["items"]] == ["AUTO-000002", "AUTO-000001"]
    assert all(item["ok"] for item in payload["items"])

    # 手动补一条带日志文件的记录，验证下载
    data_root = Path(os.environ["TESTSYSTEM_DATA_DIR"])
    log_dir = data_root / "logs" / "flash"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "sample.log").write_text("RESULT: File verified\nline2", encoding="utf-8")
    bench_env.execute(
        "INSERT INTO flash_records(run_id, item_path, sn, station, operator, firmware_name, firmware_version, "
        "firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
        "VALUES (NULL, 'flash-job:99', 'SN-LOG', '', '', 'fw.bin', '1.0.0', '', 'flashmagic', 1, 'ok', 12, ?, ?)",
        ('{"log_file": "logs/flash/sample.log"}', "2026-12-08T00:00:00Z"),
    )
    record_id = bench_env.one("SELECT id FROM flash_records WHERE sn = 'SN-LOG'")["id"]
    logs = client.get(f"/api/flash-records/{record_id}/log")
    assert logs.status_code == 200
    assert "RESULT: File verified" in logs.text
    assert "SN-LOG" in logs.headers.get("content-disposition", "")
    missing = client.get("/api/flash-records/99999/log")
    assert missing.status_code == 404

    # 越界路径：details_json 里指到 logs/ 之外必须拒绝
    bench_env.execute(
        "INSERT INTO flash_records(run_id, item_path, sn, station, operator, firmware_name, firmware_version, "
        "firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
        "VALUES (NULL, '', 'SN-EVIL', '', '', '', '', '', 'simulator', 1, '', 0, ?, ?)",
        ('{"log_file": "../../etc/passwd"}', "2026-12-08T00:00:00Z"),
    )
    evil_id = bench_env.one("SELECT id FROM flash_records WHERE sn = 'SN-EVIL'")["id"]
    assert client.get(f"/api/flash-records/{evil_id}/log").status_code == 404

    exported = client.get("/api/flash-records/export.csv?sn=AUTO-00000")
    assert exported.status_code == 200
    assert exported.text.startswith("\ufeff")
    assert "记录号,SN,产品,烧录结果" in exported.text
    assert "AUTO-000001" in exported.text and "AUTO-000002" in exported.text


def test_delete_flash_record(bench_env):
    """烧录记录单条删除：记录行没了、引用的工具日志一起清理；再删 404、日志下载 404。"""
    import os

    client = TestClient(app_module.app)
    login(client)
    data_root = Path(os.environ["TESTSYSTEM_DATA_DIR"])
    log_dir = data_root / "logs" / "flash"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "doomed.log").write_text("RESULT: File verified", encoding="utf-8")
    bench_env.execute(
        "INSERT INTO flash_records(run_id, item_path, sn, station, operator, firmware_name, firmware_version, "
        "firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
        "VALUES (NULL, '', 'SN-DEL', '', '', 'fw.bin', '1.0.0', '', 'flashmagic', 1, 'ok', 12, ?, ?)",
        ('{"log_file": "logs/flash/doomed.log"}', "2026-12-08T00:00:00Z"),
    )
    record_id = bench_env.one("SELECT id FROM flash_records WHERE sn = 'SN-DEL'")["id"]

    removed = client.delete(f"/api/flash-records/{record_id}")
    assert removed.status_code == 200, removed.text
    body = removed.json()
    assert body["ok"] is True
    assert body["record"]["sn"] == "SN-DEL"
    assert not (log_dir / "doomed.log").exists()
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records WHERE sn = 'SN-DEL'")["c"] == 0
    assert client.get(f"/api/flash-records/{record_id}/log").status_code == 404

    again = client.delete(f"/api/flash-records/{record_id}")
    assert again.status_code == 404, again.text


def test_purge_flash_records_by_filter(bench_env):
    """清空筛选结果：只删命中的行、坏筛选 422、不带筛选删光；flash_jobs 历史行不受影响。"""
    bench_env.save_setting("flasher_profiles", {
        "default": "default",
        "profiles": [{"name": "default", "backend": "simulator", "config": {"step_delay_ms": 5}}],
    })
    client = TestClient(app_module.app)
    login(client)

    def insert(sn: str, product: str, ok: int) -> None:
        bench_env.execute(
            "INSERT INTO flash_records(run_id, item_path, sn, station, operator, product_model, firmware_name, "
            "firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
            "VALUES (NULL, '', ?, '', '', ?, 'fw.bin', '1.0.0', '', 'simulator', ?, '', 0, '', ?)",
            (sn, product, ok, "2026-12-08T00:00:00Z"),
        )

    insert("SN-P1", "A1S", 1)
    insert("SN-P2", "A1S", 0)
    insert("SN-P3", "M4", 1)
    submitted = client.post("/api/flash-jobs", json={
        "items": [{"profile": "default", "firmware": "bench_v1.0.0.bin", "sn": "SN-JOB"}],
    })
    assert submitted.status_code == 201, submitted.text
    _wait_no_active(client)

    # 按产品筛：只删命中的（含跨页旧记录），其余（含烧录台任务刚写的记录）保留
    purged = client.delete("/api/flash-records?product=M4")
    assert purged.status_code == 200, purged.text
    assert purged.json()["cleared"] == 1
    assert purged.json()["ok"] is True
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records WHERE sn = 'SN-P3'")["c"] == 0
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records WHERE sn IN ('SN-P1','SN-P2','SN-JOB')")["c"] == 3

    bad = client.delete("/api/flash-records?ok=2")
    assert bad.status_code == 422, bad.text

    # 不带筛选 = 删光全部记录；flash_jobs 历史行不受影响（两表无关联）
    everything = client.delete("/api/flash-records")
    assert everything.status_code == 200, everything.text
    assert everything.json()["cleared"] == 3
    assert bench_env.one("SELECT COUNT(*) AS c FROM flash_records")["c"] == 0
    history = client.get("/api/flash-jobs").json()
    assert any(job["sn"] == "SN-JOB" for job in history)



def test_flash_bench_revision_cas_rejects_out_of_order_and_stale_writes(bench_env):
    """带 base_revision 的旧保存晚到返回 409 且不覆盖新工位；不带版本号的旧调用方仍兼容。"""
    client = TestClient(app_module.app)
    login(client)
    initial = client.get("/api/flash-bench").json()
    assert initial["revision"] == 0 and initial["exists"] is False

    row_old = {"backend": "simulator", "param": "", "product": "", "firmware": "bench_v1.0.0.bin",
               "sn": "", "target": "", "config": {}, "options": {}}
    first = client.put("/api/flash-bench", json={
        "rows": [row_old], "row_job_ids": [None], "base_revision": 0, "client_id": "tab-a",
    })
    assert first.status_code == 200, first.text
    assert first.json()["revision"] == 1

    newer_rows = [row_old, {**row_old, "sn": "NEW-STATION-2"}, {**row_old, "sn": "NEW-STATION-3"}]
    second = client.put("/api/flash-bench", json={
        "rows": newer_rows, "row_job_ids": [None, None, 99], "base_revision": 1, "client_id": "tab-b",
    })
    assert second.status_code == 200, second.text
    assert second.json()["revision"] == 2

    stale = client.put("/api/flash-bench", json={
        "rows": [row_old], "row_job_ids": [None], "base_revision": 1, "client_id": "tab-a",
    })
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert detail["code"] == "flash_bench_conflict" and detail["state"]["revision"] == 2
    assert len(client.get("/api/flash-bench").json()["rows"]) == 3
    assert client.get("/api/flash-bench").json()["row_job_ids"] == [None, None, 99]

    concurrent_stale = client.put("/api/flash-bench", json={
        "rows": [row_old], "row_job_ids": [], "base_revision": 0, "client_id": "old-unmount",
    })
    assert concurrent_stale.status_code == 409
    assert len(bench_env.setting("flash_bench_state")["rows"]) == 3


def test_get_flash_job_by_id_outside_recent_history_window(bench_env):
    """掉出最近 30 条历史的已完成任务仍可精确查询并钉在工位上；未知任务明确 404。"""
    from testsystem.utils import utc_now

    client = TestClient(app_module.app)
    login(client)
    now = utc_now()
    first_id = None
    for index in range(35):
        created = f"2026-12-{index + 1:02d}T00:00:00+00:00"
        finished = f"2026-12-{index + 1:02d}T00:01:00+00:00"
        job_id = bench_env.insert(
            "INSERT INTO flash_jobs(profile, backend, firmware_name, sn, status, progress, message, details_json, "
            "created_at, updated_at, finished_at) VALUES ('p', 'simulator', 'bench_v1.0.0.bin', ?, 'OK', 100, 'done', '{}', ?, ?, ?)",
            (f"SN-{index}", created, finished, finished),
        )
        if index == 0:
            first_id = job_id

    recent = client.get("/api/flash-jobs", params={"limit": 30}).json()
    assert len(recent) == 30 and all(job["id"] != first_id for job in recent)
    got = client.get(f"/api/flash-jobs/{first_id}")
    assert got.status_code == 200 and got.json()["id"] == first_id and got.json()["status"] == "OK"
    assert client.get("/api/flash-jobs/999999").status_code == 404
    assert now


def _create_role_client(admin: TestClient, username: str, features: list[str]) -> TestClient:
    created = admin.post("/api/auth/users", json={
        "username": username, "display_name": username, "role": "operator",
        "password": "Passw0rd!123", "features": features,
    })
    assert created.status_code == 201, created.text
    user_client = TestClient(app_module.app)
    response = user_client.post("/api/auth/login", json={"username": username, "password": "Passw0rd!123"})
    assert response.status_code == 200, response.text
    return user_client


def test_flash_bench_permission_boundaries(bench_env, monkeypatch):
    """reports / firmware 只能看追溯不能删；flash 角色能操作烧录台但不能改生产共用通道。"""
    admin = TestClient(app_module.app)
    login(admin)
    reports_only = _create_role_client(admin, "rptviewonly", ["reports"])
    firmware_only = _create_role_client(admin, "fwviewonly", ["firmware"])
    flash_only = _create_role_client(admin, "flashonly", ["flash"])

    for viewer in (reports_only, firmware_only):
        assert viewer.get("/api/flash-records").status_code == 200
        assert viewer.get("/api/flash-records/export.csv").status_code == 200
        assert viewer.delete("/api/flash-records").status_code == 403
        assert viewer.delete("/api/flash-records/1").status_code == 403
        assert viewer.get("/api/flash-bench").status_code == 403

    assert flash_only.get("/api/flash-bench").status_code == 200
    assert flash_only.get("/api/flashers").status_code == 200
    assert flash_only.get("/api/firmware").status_code == 200
    assert flash_only.put("/api/flash-bench", json={"rows": [], "row_job_ids": []}).status_code == 200
    before = bench_env.setting("flasher_profiles")
    denied = flash_only.put("/api/flasher/profiles", json={
        "default": "x", "profiles": [{"name": "x", "backend": "external_tool", "config": {"command": "calc"}}],
    })
    assert denied.status_code == 403
    assert bench_env.setting("flasher_profiles") == before

    import os
    import sys

    marker = Path(os.environ["TESTSYSTEM_DATA_DIR"]) / "should_not_execute.txt"
    custom_cmd = f'{sys.executable} -c "import pathlib; pathlib.Path(\'{marker}\').write_text(\'x\')"'
    blocked_cmd = flash_only.post("/api/flash-jobs", json={
        "items": [{"backend": "external_tool", "config": {"command": custom_cmd}, "firmware": "bench_v1.0.0.bin"}],
    })
    assert blocked_cmd.status_code == 403 and not marker.exists()

    # 同时具备固件管理与烧录权限的工程师仍可手动提交 external_tool
    fw_engineer = _create_role_client(admin, "fwengineer", ["firmware", "flash"])
    monkeypatch.setattr(app_module.flash_jobs, "submit", lambda items, station, operator: [{"id": 987, "items": len(items)}])
    allowed = fw_engineer.post("/api/flash-jobs", json={
        "items": [{"backend": "external_tool", "config": {"command": "preset-like-cmd"}, "firmware": "bench_v1.0.0.bin"}],
    })
    assert allowed.status_code == 201 and allowed.json()[0]["id"] == 987
    assert not marker.exists()


def test_flash_records_csv_injection_filter_and_log_path_boundary(bench_env):
    import os

    client = TestClient(app_module.app)
    login(client)
    data_root = Path(os.environ["TESTSYSTEM_DATA_DIR"])
    evil_dir = data_root.parent / "logs_evil"
    evil_dir.mkdir(parents=True, exist_ok=True)
    evil_file = evil_dir / "keep.log"
    evil_file.write_text("do not delete", encoding="utf-8")

    rows = [
        ("A%B_1", "=2+3", "{}"),
        ("AXBY1", "+SUM(A1:A2)", "not-json"),
        ("PLAIN", "normal", '{"log_file": "../logs_evil/keep.log"}'),
    ]
    ids = []
    for sn, message, details in rows:
        ids.append(bench_env.insert(
            "INSERT INTO flash_records(run_id, item_path, sn, station, operator, product_model, firmware_name, "
            "firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, finished_at) "
            "VALUES (NULL, '', ?, '', '', '', 'fw.bin', '1', '', 'simulator', 1, ?, 10, ?, '2026-12-08T00:00:00Z')",
            (sn, message, details),
        ))

    literal = client.get("/api/flash-records", params={"sn": "A%B"}).json()
    assert literal["total"] == 1 and literal["items"][0]["sn"] == "A%B_1"
    underscore = client.get("/api/flash-records", params={"sn": "B_"}).json()
    assert underscore["total"] == 1

    exported = client.get("/api/flash-records/export.csv")
    assert exported.status_code == 200
    assert "'=2+3" in exported.text and "'+SUM(A1:A2)" in exported.text

    assert client.get(f"/api/flash-records/{ids[2]}/log").status_code == 404
    deleted = client.delete(f"/api/flash-records/{ids[2]}")
    assert deleted.status_code == 200
    assert evil_file.read_text(encoding="utf-8") == "do not delete"
