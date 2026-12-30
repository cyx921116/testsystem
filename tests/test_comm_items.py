"""通讯项：通讯配置页可建多个（同一协议类型的多份配置，如两个串口），测试项按名字选用。

对应的使用场景：一个流程里既要跟主板串口通讯，又要跟屏幕串口通讯——以前每种协议只有一份配置，
现在可以新建“串口-主板”“串口-屏幕”两个通讯项，在流程里各自选用。
"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS, PROTOCOL_DEFINITIONS


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "comm-items-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.debug_sessions and time.monotonic() < deadline:
        time.sleep(0.05)


def script_with_comm(comm: str | None, *, protocol: str = "simulator", name: str = "双通讯项流程") -> dict:
    """单个测试项的 v1 流程：向仿真器发 WHO，断言应答等于 B。"""
    step = {
        "id": "who", "name": "询问身份", "protocol": protocol, "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
        "actions": [
            {"type": "request", "data": "WHO", "encoding": "text", "save_as": "who"},
            {"type": "assert", "actual": "${who}", "operator": "equals", "expected": "B"},
        ],
    }
    if comm is not None:
        step["comm"] = comm
    return {"schema_version": 1, "name": name, "product_model": "CI-1", "variables": {}, "steps": [step]}


def start_run(admin: TestClient, definition: dict, sn: str) -> str:
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_comm_items"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = admin.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(admin: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


def create_simulator(admin: TestClient, label: str, answer: str) -> str:
    """新建一个仿真器类型的通讯项，并把它的 WHO 应答设为 answer；返回通讯项名字。"""
    created = admin.post("/api/protocols", json={"protocol": "simulator", "label": label})
    assert created.status_code == 201, created.text
    name = created.json()["name"]
    saved = admin.put(f"/api/protocols/{name}", json={"config": {**DEFAULT_PROTOCOL_CONFIGS["simulator"], "responses": {"WHO": answer}}})
    assert saved.status_code == 200, saved.text
    return name


# ---------- 接口：新建 / 列出 / 改名 / 删除 ----------


def test_create_list_rename_and_delete_custom_comm_items(admin: TestClient) -> None:
    created = admin.post("/api/protocols", json={"protocol": "serial", "label": "串口-主板"})
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["name"] == "serial_2"
    assert item["protocol"] == "serial" and item["protocol_label"] == "串口 Serial"
    assert item["label"] == "串口-主板" and item["builtin"] is False
    assert item["config"] == DEFAULT_PROTOCOL_CONFIGS["serial"]  # 从该类型的默认配置开始
    assert item["fields"] == PROTOCOL_DEFINITIONS["serial"]["fields"]

    assert admin.post("/api/protocols", json={"protocol": "serial", "label": "串口-屏幕"}).json()["name"] == "serial_3"
    assert admin.post("/api/protocols", json={"protocol": "serial", "label": "  "}).status_code == 422
    assert admin.post("/api/protocols", json={"protocol": "nope", "label": "x"}).status_code == 422
    # 同一类型下显示名不能重复；不同类型可以同名
    assert admin.post("/api/protocols", json={"protocol": "serial", "label": "串口-主板"}).status_code == 409
    assert admin.post("/api/protocols", json={"protocol": "can", "label": "串口-主板"}).status_code == 201

    listed = admin.get("/api/protocols").json()
    by_name = {entry["name"]: entry for entry in listed}
    assert [entry["name"] for entry in listed][:10] == list(DEFAULT_PROTOCOL_CONFIGS)  # 内置项在前
    assert by_name["serial"]["builtin"] is True and by_name["serial"]["label"] == "串口 Serial"
    assert by_name["serial_2"]["label"] == "串口-主板"
    assert by_name["can_2"]["protocol_label"] == "CAN 总线"

    summaries = admin.get("/api/comm-items").json()
    assert [entry["name"] for entry in summaries] == [entry["name"] for entry in listed]
    summary = next(entry for entry in summaries if entry["name"] == "serial_2")
    assert summary == {
        "name": "serial_2", "label": "串口-主板", "protocol": "serial", "protocol_label": "串口 Serial",
        "builtin": False, "driver_available": by_name["serial_2"]["driver_available"],
        "summary": {"connection": "COM3 @ 115200", "send": "文本", "receive": "文本"},
    }
    # 摘要不含原始配置（避免带出 MQTT 密码之类）
    mqtt = next(entry for entry in summaries if entry["name"] == "mqtt")
    assert mqtt["summary"]["receive"] == "文本"
    assert "password" not in json.dumps(summaries, ensure_ascii=False)

    renamed = admin.patch("/api/protocols/serial_2", json={"label": "主板串口"})
    assert renamed.status_code == 200 and renamed.json()["label"] == "主板串口"
    assert admin.patch("/api/protocols/serial", json={"label": "x"}).status_code == 409  # 内置项不能改名
    assert admin.patch("/api/protocols/serial_2", json={"label": "串口-屏幕"}).status_code == 409
    assert admin.patch("/api/protocols/serial_2", json={"label": " "}).status_code == 422
    assert admin.patch("/api/protocols/nope", json={"label": "x"}).status_code == 404

    assert admin.delete("/api/protocols/serial").status_code == 409  # 内置项不能删除
    assert admin.delete("/api/protocols/nope").status_code == 404
    assert admin.delete("/api/protocols/serial_3").json() == {"message": "通讯项已删除", "name": "serial_3"}
    assert "serial_3" not in {entry["name"] for entry in admin.get("/api/comm-items").json()}


def test_comm_item_limit_is_enforced(admin: TestClient, monkeypatch) -> None:
    existing = len(admin.get("/api/protocols").json())
    monkeypatch.setattr(app_module, "MAX_COMM_ITEMS", existing + 2)
    assert admin.post("/api/protocols", json={"protocol": "serial", "label": "A"}).status_code == 201
    assert admin.post("/api/protocols", json={"protocol": "serial", "label": "B"}).status_code == 201
    third = admin.post("/api/protocols", json={"protocol": "serial", "label": "C"})
    assert third.status_code == 422 and f"最多 {existing + 2} 个" in third.json()["detail"]


def test_delete_is_refused_while_an_enabled_script_uses_the_item(admin: TestClient) -> None:
    name = create_simulator(admin, "仿真 B", "B")
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_comm_items"}, json={"definition": script_with_comm(name)})
    assert created.status_code == 201, created.text
    refused = admin.delete(f"/api/protocols/{name}")
    assert refused.status_code == 409
    assert refused.json()["detail"]["scripts"] == ["双通讯项流程"]
    assert "仿真 B" in refused.json()["detail"]["message"]
    assert admin.delete(f"/api/scripts/{created.json()['id']}").status_code == 200  # 停用后不再算引用
    assert admin.delete(f"/api/protocols/{name}").status_code == 200


def test_comm_items_require_their_feature(tmp_path, monkeypatch) -> None:
    """通讯项摘要：有流程编排或通讯配置功能即可读；两者都没有则拒绝。"""
    database = Database(tmp_path / "comm-permission.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    for username, features in (("flow_editor", ["scripts"]), ("readonly", ["reports"])):
        response = admin.post("/api/auth/users", json={
            "username": username, "display_name": username, "role": "operator", "password": "operator123", "features": features,
        })
        assert response.status_code == 201, response.text
    editor = TestClient(app_module.app)
    login(editor, "flow_editor", "operator123")
    assert editor.get("/api/comm-items").status_code == 200
    assert editor.get("/api/protocols").status_code == 403  # 原始配置仍需通讯配置功能
    readonly = TestClient(app_module.app)
    login(readonly, "readonly", "operator123")
    assert readonly.get("/api/comm-items").status_code == 403


# ---------- 保存流程：校验测试项引用的通讯项 ----------


def test_saving_a_script_checks_comm_references(admin: TestClient) -> None:
    name = create_simulator(admin, "仿真 B", "B")
    # 不填 comm：用内置项，等同原来的行为
    assert admin.post("/api/scripts/validate", json={"definition": script_with_comm(None)}).json()["valid"] is True
    assert admin.post("/api/scripts/validate", json={"definition": script_with_comm("")}).json()["valid"] is True
    assert admin.post("/api/scripts/validate", json={"definition": script_with_comm(name)}).json()["valid"] is True

    missing = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_comm_items"}, json={"definition": script_with_comm("simulator_9")})
    assert missing.status_code == 422
    assert missing.json()["detail"]["errors"] == ["steps[0].comm 不存在：simulator_9（请先在通讯配置页新建该通讯项）"]

    can_name = admin.post("/api/protocols", json={"protocol": "can", "label": "CAN 2"}).json()["name"]
    mismatch = admin.post("/api/scripts/validate", json={"definition": script_with_comm(can_name)})
    assert mismatch.json() == {"valid": False, "errors": [f"steps[0].comm 与通讯协议不一致：{can_name} 是 can 类型的通讯项"], "warnings": []}

    bad_name = admin.post("/api/scripts/validate", json={"definition": script_with_comm("my item!")})
    assert bad_name.json()["errors"] == ["steps[0].comm 需以字母开头，仅含字母、数字、下划线或连字符"]


# ---------- 运行：各测试项用各自选的通讯项 ----------


def test_each_step_uses_its_own_comm_item(admin: TestClient) -> None:
    """同一协议类型的两个通讯项配置不同应答，流程里各用各的；不填 comm 的测试项仍用内置项。"""
    second = create_simulator(admin, "仿真 B", "B")
    third = create_simulator(admin, "仿真 C", "C")

    def step(step_id: str, comm: str | None, expected: str) -> dict:
        actions = script_with_comm(comm)["steps"][0]["actions"]
        actions[1]["expected"] = expected
        return {
            "id": step_id, "name": f"询问身份-{expected}", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions, **({"comm": comm} if comm else {}),
        }

    definition = {
        "schema_version": 1, "name": "三个通讯项", "product_model": "CI-1", "variables": {},
        "steps": [step("from_b", second, "B"), step("from_c", third, "C"), step("builtin", None, "OK")],
    }
    run = wait_run_finished(admin, start_run(admin, definition, "CI-RUN-1"))
    assert run["status"] == "PASS", run
    assert [item["status"] for item in run["items"]] == ["PASS", "PASS", "PASS"]


def test_missing_comm_item_fails_the_step_with_a_clear_message(admin: TestClient) -> None:
    """通讯项在流程保存后被删掉：运行时该测试项失败并提示重新选择，而不是整个运行崩溃。"""
    name = create_simulator(admin, "仿真 B", "B")
    script_id = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_comm_items"}, json={"definition": script_with_comm(name)}).json()["id"]
    scanned = admin.post("/api/test-runs/scan", json={"sn": "CI-RUN-2", "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    # 绕过接口的引用检查直接删库里的行（模拟先停用流程、删除、再启用的情况）
    app_module.database.execute("DELETE FROM protocol_configs WHERE name = ?", (name,))
    run_id = admin.post("/api/test-runs", json={"sn": "CI-RUN-2", "script_id": script_id}).json()["id"]
    run = wait_run_finished(admin, run_id)
    assert run["status"] == "FAIL"
    assert f"通讯项 {name} 不存在" in run["items"][0]["message"]
    assert "重新选择通讯项" in run["items"][0]["message"]


def test_custom_comm_item_uses_its_protocol_driver(admin: TestClient) -> None:
    """自定义项的“测试连接”按它所属的协议类型创建驱动（这里用仿真器，不触碰硬件）。"""
    created = admin.post("/api/protocols", json={"protocol": "simulator", "label": "仿真 B"})
    name = created.json()["name"]
    tested = admin.post(f"/api/protocols/{name}/test", json={"config": created.json()["config"]})
    assert tested.status_code == 200 and tested.json()["ok"] is True
    assert admin.post("/api/protocols/nope/test", json={"config": {}}).status_code == 404


def test_control_flow_nodes_can_reference_comm_items(admin: TestClient) -> None:
    name = create_simulator(admin, "仿真 B", "B")
    definition = {
        "schema_version": 2, "name": "控制流通讯项", "product_model": "CI-V2", "variables": {}, "subflows": {},
        "steps": [{
            "type": "test", "id": "node_who", "name": "询问身份", "protocol": "simulator", "comm": name, "on_fail": "stop",
            "actions": [
                {"type": "request", "data": "WHO", "encoding": "text", "save_as": "who"},
                {"type": "assert", "actual": "${who}", "operator": "equals", "expected": "B"},
            ],
        }],
    }
    run = wait_run_finished(admin, start_run(admin, definition, "CI-V2-1"))
    assert run["status"] == "PASS", run


# ---------- 老库升级 ----------


def test_legacy_database_gets_label_and_protocol_columns(tmp_path) -> None:
    """旧版本的库只有 name/config_json/updated_at 三列：启动时补列，并把内置项的协议类型填成名字。"""
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE protocol_configs (name TEXT PRIMARY KEY, config_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
    connection.execute(
        "INSERT INTO protocol_configs VALUES ('serial', ?, '2026-01-01T00:00:00Z')",
        (json.dumps({"port": "COM9", "baudrate": 9600}),),
    )
    connection.commit()
    connection.close()

    database = Database(path)
    database.initialize()
    row = database.one("SELECT * FROM protocol_configs WHERE name = 'serial'")
    assert row["protocol"] == "serial" and row["label"] == ""
    config = json.loads(row["config_json"])
    assert config["port"] == "COM9" and config["baudrate"] == 9600  # 用户改过的值保留
    assert config["send_format"] == "text"  # 新增字段按默认值补齐
    assert database.one("SELECT protocol FROM protocol_configs WHERE name = 'can'")["protocol"] == "can"


def test_custom_item_config_is_merged_with_defaults_on_startup(tmp_path) -> None:
    """自定义通讯项保存后，启动时同样与所属类型的默认值合并（协议新增字段自动补齐）。"""
    path = tmp_path / "custom.db"
    database = Database(path)
    database.initialize()
    database.execute(
        "INSERT INTO protocol_configs(name, config_json, updated_at, label, protocol) VALUES (?, ?, ?, ?, ?)",
        ("serial_2", json.dumps({"port": "COM7", "baudrate": 9600}), "2026-01-01T00:00:00Z", "屏幕", "serial"),
    )
    database.execute(
        "INSERT INTO protocol_configs(name, config_json, updated_at, label, protocol) VALUES (?, ?, ?, ?, ?)",
        ("ghost_1", json.dumps({"port": "COM1"}), "2026-01-01T00:00:00Z", "已移除的类型", "removed_type"),
    )
    database.initialize()
    merged = json.loads(database.one("SELECT config_json FROM protocol_configs WHERE name = 'serial_2'")["config_json"])
    assert merged["port"] == "COM7" and merged["baudrate"] == 9600
    assert merged["send_format"] == "text" and merged["receive_format"] == "text"
    # 类型已不受支持的自定义项：原样保留，不报错
    ghost = json.loads(database.one("SELECT config_json FROM protocol_configs WHERE name = 'ghost_1'")["config_json"])
    assert ghost == {"port": "COM1"}
