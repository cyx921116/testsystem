from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.mes_master as mes_master
from testsystem.database import Database


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "master-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def admin_client() -> TestClient:
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    return client


def operator_client() -> TestClient:
    client = TestClient(app_module.app)
    login(client, "operator", "operator123")
    return client


def sync(client: TestClient, target: str = "both") -> dict:
    response = client.post("/api/mes/sync", json={"target": target})
    assert response.status_code == 200, response.text
    return response.json()


def script_definition(product_model: str, station_code: str = "") -> dict:
    return {
        "schema_version": 1,
        "name": f"{product_model} 测试流程",
        "product_model": product_model,
        "station_code": station_code,
        "variables": {},
        "steps": [
            {
                "id": "self_check",
                "name": "产品功能自检",
                "protocol": "simulator",
                "timeout_ms": 5000,
                "retries": 0,
                "on_fail": "stop",
                "actions": [
                    {"type": "request", "data": "AT+SELFTEST?", "save_as": "result"},
                    {"type": "assert", "actual": "${result}", "operator": "equals", "expected": "PASS"},
                ],
            }
        ],
    }


def test_simulator_sync_populates_master_data(isolated_api: Database) -> None:
    client = admin_client()
    result = sync(client)
    assert result["products"]["added"] == len(mes_master.SIMULATOR_PRODUCTS)
    assert result["stations"]["added"] == len(mes_master.SIMULATOR_STATIONS)

    products = client.get("/api/mes/products").json()
    stations = client.get("/api/mes/stations").json()
    assert products["mode"] == "simulator"
    assert products["last_sync"] and stations["last_sync"]
    product_codes = {item["code"]: item for item in products["items"]}
    assert product_codes["DEMO-100"]["source"] == "mes"
    assert product_codes["DEMO-100"]["enabled"] is True
    station_codes = {item["code"] for item in stations["items"]}
    assert {"STATION-01", "STATION-02", "ICT-01"} <= station_codes

    # 二次同步变为更新，不产生新增
    again = sync(client, "products")["products"]
    assert again["added"] == 0 and again["updated"] == len(mes_master.SIMULATOR_PRODUCTS)


def test_local_crud_and_sync_isolation(isolated_api: Database) -> None:
    client = admin_client()
    created = client.post("/api/mes/products", json={"code": "LOC-1", "name": "本地产品", "spec": "L1"})
    assert created.status_code == 201, created.text
    assert created.json()["item"]["source"] == "local"
    assert client.post("/api/mes/products", json={"code": "LOC-1", "name": "重复"}).status_code == 409

    station = client.post("/api/mes/stations", json={"code": "LOC-ST", "name": "本地工站", "line": "L9"})
    assert station.status_code == 201, station.text

    # 同步不影响本地数据；同编号时以 MES 数据覆盖
    sync(client)
    products = {item["code"]: item for item in client.get("/api/mes/products").json()["items"]}
    assert products["LOC-1"]["source"] == "local" and products["LOC-1"]["enabled"] is True
    assert products["DEMO-100"]["source"] == "mes"

    # MES 同步的数据只能启停，不能改名称或删除
    rejected = client.put("/api/mes/products/DEMO-100", json={"name": "改名"})
    assert rejected.status_code == 422
    assert client.delete("/api/mes/products/DEMO-100").status_code == 409
    toggled = client.put("/api/mes/products/DEMO-100", json={"enabled": False})
    assert toggled.status_code == 200
    assert toggled.json()["item"]["enabled"] is False

    # 本地数据可编辑、可删除
    updated = client.put("/api/mes/products/LOC-1", json={"name": "改名后", "spec": "L2"})
    assert updated.status_code == 200
    assert updated.json()["item"]["name"] == "改名后"
    assert client.delete("/api/mes/products/LOC-1").status_code == 200
    assert client.delete("/api/mes/stations/LOC-ST").status_code == 200
    assert client.put("/api/mes/products/LOC-1", json={"enabled": True}).status_code == 404


def test_sync_disables_mes_rows_missing_from_response(isolated_api: Database, monkeypatch) -> None:
    client = admin_client()
    sync(client)
    original_total = len(mes_master.SIMULATOR_PRODUCTS)
    reduced = [mes_master.SIMULATOR_PRODUCTS[0]]
    monkeypatch.setattr(mes_master, "SIMULATOR_PRODUCTS", reduced)
    result = sync(client, "products")["products"]
    assert result["disabled"] == original_total - len(reduced)
    products = {item["code"]: item for item in client.get("/api/mes/products").json()["items"]}
    assert products["DEMO-100"]["enabled"] is True
    assert products["SIM-200"]["enabled"] is False
    # 本地行不受同步影响
    client.post("/api/mes/products", json={"code": "LOC-9", "name": "本地"})
    sync(client, "products")
    products = {item["code"]: item for item in client.get("/api/mes/products").json()["items"]}
    assert products["LOC-9"]["enabled"] is True


def test_script_binding_validation(isolated_api: Database) -> None:
    client = admin_client()
    # 主数据为空时保持自由文本（向后兼容）
    free = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("WHATEVER-1")})
    assert free.status_code == 201, free.text

    sync(client)
    unknown = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("NOT-IN-MES")})
    assert unknown.status_code == 422
    client.put("/api/mes/products/SIM-300", json={"enabled": False})
    rejected = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-300")})
    assert rejected.status_code == 422
    client.put("/api/mes/products/SIM-300", json={"enabled": True})

    unknown_station = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200", "NO-SUCH")})
    assert unknown_station.status_code == 422

    first = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200", "ICT-01")})
    assert first.status_code == 201, first.text
    assert first.json()["station_code"] == "ICT-01"
    # 同产品同工站可以绑定多个启用流程：执行台按「产品 + 工站」列出全部候选，由操作员选用哪个
    second = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={
        "definition": dict(script_definition("SIM-200", "ICT-01"), name="ICT-01 第二流程"),
    })
    assert second.status_code == 201, second.text
    assert second.json()["station_code"] == "ICT-01"
    bound = client.get("/api/scripts").json()
    assert {item["name"] for item in bound if item["station_code"] == "ICT-01"} == {"SIM-200 测试流程", "ICT-01 第二流程"}
    # 同产品不同工站可以各建流程
    other_station = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200", "STATION-01")})
    assert other_station.status_code == 201
    # 未绑定工站的流程保持原有自由模式，允许同产品多个启用流程
    unbound = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200")})
    assert unbound.status_code == 201
    duplicate_unbound = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200")})
    assert duplicate_unbound.status_code == 201
    default_like = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("DEMO-100")})
    assert default_like.status_code == 201

    # 更新流程：改名没有唯一性冲突；停用后重新启用（走保存通道）也不会被同工站的其他启用流程拦下
    script_id = first.json()["id"]
    renamed = dict(script_definition("SIM-200", "ICT-01"), name="ICT 流程 v2")
    updated = client.put(f"/api/scripts/{script_id}", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": renamed})
    assert updated.status_code == 200
    assert client.post(f"/api/scripts/{script_id}/disable").status_code == 200
    reenabled = client.put(f"/api/scripts/{script_id}", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": renamed})
    assert reenabled.status_code == 200 and reenabled.json()["enabled"] is True

    # 工站归属了产品时只能绑该产品的流程；通用工站（所属产品为空）不限
    owned = client.post("/api/mes/stations", json={"code": "A-ONLY", "name": "A 专用站", "product_model": "SIM-200"})
    assert owned.status_code == 201, owned.text
    mismatch = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-300", "A-ONLY")})
    assert mismatch.status_code == 422 and "不一致" in mismatch.json()["detail"]
    matched = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-200", "A-ONLY")})
    assert matched.status_code == 201, matched.text
    generic = client.post("/api/mes/stations", json={"code": "ANY-ST", "name": "通用站"})
    assert generic.status_code == 201
    assert client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("SIM-300", "ANY-ST")}).status_code == 201


def test_start_test_rejects_station_mismatch(isolated_api: Database) -> None:
    admin = admin_client()
    sync(admin)
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("DEMO-100", "ICT-01")})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    operator = operator_client()
    scan = operator.post("/api/test-runs/scan", json={"sn": "SN-ICT-0001", "script_id": script_id})
    assert scan.status_code == 200, scan.text
    started = operator.post("/api/test-runs", json={"sn": "SN-ICT-0001", "script_id": script_id})
    assert started.status_code == 409
    assert "ICT-01" in started.text

    # 当前工站切换到 ICT-01 后允许执行，且未绑定工站的旧流程不受影响
    settings = admin.get("/api/settings").json()
    settings["station_id"] = "ICT-01"
    saved = admin.put("/api/settings", json=settings)
    assert saved.status_code == 200, saved.text
    scan = operator.post("/api/test-runs/scan", json={"sn": "SN-ICT-0001", "script_id": script_id})
    assert scan.json()["can_start"] is True
    started = operator.post("/api/test-runs", json={"sn": "SN-ICT-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    assert wait_run_finished(operator, started.json()["id"])["status"] == "PASS"


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    run = client.get(f"/api/test-runs/{run_id}").json()
    for _ in range(200):
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
        run = client.get(f"/api/test-runs/{run_id}").json()
    return run


def test_start_test_with_selected_station(isolated_api: Database) -> None:
    """执行台选中的测试工站即执行工站：随扫码/开始传入，与流程绑定工站一致即可执行。"""
    admin = admin_client()
    sync(admin)
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": script_definition("DEMO-100", "ICT-01")})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    operator = operator_client()
    # 所选工站与流程绑定工站不一致时拒绝执行（防止绕过前端直接构造请求）
    scan = operator.post("/api/test-runs/scan", json={"sn": "SN-ICT-1001", "script_id": script_id, "station": "STATION-01"})
    assert scan.status_code == 200, scan.text
    assert scan.json()["can_start"] is False and "ICT-01" in scan.json()["message"]
    assert isolated_api.one("SELECT sn FROM products WHERE sn = 'SN-ICT-1001'") is None
    mismatched = operator.post("/api/test-runs", json={"sn": "SN-ICT-1001", "script_id": script_id, "station": "STATION-01"})
    assert mismatched.status_code == 409
    assert "ICT-01" in mismatched.text and "STATION-01" in mismatched.text

    # 选中流程绑定的工站即可执行，运行与报告记录所选工站，无需修改终端工位配置
    scan = operator.post("/api/test-runs/scan", json={"sn": "SN-ICT-1001", "script_id": script_id, "station": "ICT-01"})
    assert scan.json()["can_start"] is True
    started = operator.post("/api/test-runs", json={"sn": "SN-ICT-1001", "script_id": script_id, "station": "ICT-01"})
    assert started.status_code == 201, started.text
    assert started.json()["station"] == "ICT-01"
    run = wait_run_finished(operator, started.json()["id"])
    assert run["status"] == "PASS"
    assert run["station"] == "ICT-01"


def test_scan_active_run_is_scoped_to_selected_station(isolated_api: Database) -> None:
    admin = admin_client()
    sync(admin)
    slow = script_definition("DEMO-100")
    slow["steps"][0]["actions"] = [{"type": "sleep", "duration_ms": 3000}]
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_mes_master_data"}, json={"definition": slow})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    operator = operator_client()
    operator.post("/api/test-runs/scan", json={"sn": "SN-BUSY-01", "script_id": script_id, "station": "ICT-01"})
    started = operator.post("/api/test-runs", json={"sn": "SN-BUSY-01", "script_id": script_id, "station": "ICT-01"})
    assert started.status_code == 201, started.text

    # 同工站扫码提示等待；其他工站不受该活动运行影响（执行器单工位串行执行，跨工站运行自动排队）
    same = operator.post("/api/test-runs/scan", json={"sn": "SN-BUSY-02", "script_id": script_id, "station": "ICT-01"})
    assert same.json()["can_start"] is False
    assert same.json()["active_run_id"] == started.json()["id"]
    other = operator.post("/api/test-runs/scan", json={"sn": "SN-BUSY-02", "script_id": script_id, "station": "STATION-01"})
    assert other.json()["can_start"] is True
    assert other.json()["active_run_id"] is None

    run = wait_run_finished(operator, started.json()["id"])
    assert run["status"] == "PASS"


def test_operator_master_data_permissions(isolated_api: Database) -> None:
    operator = operator_client()
    assert operator.get("/api/mes/products").status_code == 200
    assert operator.get("/api/mes/stations").status_code == 200
    assert operator.post("/api/mes/sync", json={"target": "both"}).status_code == 403
    assert operator.post("/api/mes/products", json={"code": "X", "name": "X"}).status_code == 403
    assert operator.put("/api/mes/products/DEMO-100", json={"enabled": False}).status_code == 403
    assert operator.delete("/api/mes/products/DEMO-100").status_code == 403


def test_mes_config_merge_adds_master_data_defaults(isolated_api: Database) -> None:
    old_config = {
        "endpoint": "http://127.0.0.1:9000/api/mes/test-reports",
        "method": "POST",
        "timeout_seconds": 10,
        "headers": {},
        "idempotency_header": "Idempotency-Key",
        "payload_mode": "mapped",
        "payload_mapping": {"event": "production_test.completed"},
    }
    isolated_api.save_setting("mes", old_config)
    isolated_api.initialize()
    merged = isolated_api.setting("mes")
    assert merged["endpoint"] == old_config["endpoint"]
    assert merged["master_data"]["mode"] == "simulator"
    assert merged["master_data"]["products"]["field_map"]["code"] == "itemCode"
    assert merged["master_data"]["stations"]["field_map"]["station_type"] == "stationType"

    # 保存 master_data 后再次初始化不覆盖用户配置
    merged["master_data"]["mode"] = "http"
    merged["master_data"]["products"]["url"] = "http://mes.example.com/api/products"
    isolated_api.save_setting("mes", merged)
    isolated_api.initialize()
    assert isolated_api.setting("mes")["master_data"]["mode"] == "http"
    assert isolated_api.setting("mes")["master_data"]["products"]["url"] == "http://mes.example.com/api/products"


def test_save_mes_config_validates_master_data(isolated_api: Database) -> None:
    client = admin_client()
    config = client.get("/api/mes/config").json()
    config["master_data"]["mode"] = "http"
    config["master_data"]["products"]["url"] = "not-a-url"
    assert client.put("/api/mes/config", json={"config": config}).status_code == 422
    config["master_data"]["products"]["url"] = "http://mes.example.com/api/products"
    config["master_data"]["stations"]["url"] = "http://mes.example.com/api/stations"
    assert client.put("/api/mes/config", json={"config": config}).status_code == 200


# ---------- 本地行只发 enabled 的启停也要能用（审阅 M3） ----------


def test_local_master_toggle_with_enabled_only(isolated_api) -> None:
    client = admin_client()
    assert client.post("/api/mes/products", json={"code": "LOCAL-P", "name": "本地产品"}).status_code == 201
    assert client.post("/api/mes/stations", json={"code": "LOCAL-S", "name": "本地工站"}).status_code == 201

    response = client.put("/api/mes/products/LOCAL-P", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert response.json()["item"]["enabled"] is False
    response = client.put("/api/mes/products/LOCAL-P", json={"enabled": True})
    assert response.status_code == 200 and response.json()["item"]["enabled"] is True

    response = client.put("/api/mes/stations/LOCAL-S", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert response.json()["item"]["enabled"] is False
    assert response.json()["item"]["name"] == "本地工站"


# ---------- 模拟数据开关（master_data.simulator_enabled） ----------


def test_simulator_toggle_purges_synced_rows_and_blocks_sync(isolated_api: Database) -> None:
    """关闭模拟数据：模拟器同步的行清掉、本地行与 HTTP 行保留；同步被拒绝；重新打开可灌回。"""
    client = admin_client()
    sync(client)  # 模拟器灌入演示数据，每行记录 sync_mode='simulator'
    assert client.post("/api/mes/products", json={"code": "LOCAL-1", "name": "本地产品"}).status_code == 201
    with isolated_api.transaction() as connection:
        connection.execute(
            "INSERT INTO mes_products(code, name, source, enabled, raw_json, sync_mode, created_at, updated_at) "
            "VALUES ('MES-REAL-1', '真实产品', 'mes', 1, '{}', 'http', '2026-01-01', '2026-01-01')"
        )

    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = False
    saved = client.put("/api/mes/config", json={"config": config})
    assert saved.status_code == 200, saved.text
    expected = len(mes_master.SIMULATOR_PRODUCTS) + len(mes_master.SIMULATOR_STATIONS)
    assert saved.json()["purged_simulator"] == expected
    codes = [row["code"] for row in isolated_api.all("SELECT code FROM mes_products ORDER BY code")]
    assert codes == ["LOCAL-1", "MES-REAL-1"]
    assert isolated_api.one("SELECT COUNT(*) AS n FROM mes_stations")["n"] == 0

    # 关闭后模拟器同步被拒绝；列表接口带开关状态
    refused = client.post("/api/mes/sync", json={"target": "products"})
    assert refused.status_code == 422 and "模拟数据已关闭" in refused.json()["detail"]
    assert client.get("/api/mes/products").json()["simulator_enabled"] is False

    # 重新打开：同步恢复，数据灌回并记录来源模式
    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = True
    assert client.put("/api/mes/config", json={"config": config}).status_code == 200
    result = sync(client, "products")
    assert result["products"]["added"] == len(mes_master.SIMULATOR_PRODUCTS)
    assert isolated_api.one("SELECT sync_mode FROM mes_products WHERE code = 'DEMO-100'")["sync_mode"] == "simulator"


def test_simulator_toggle_cleans_legacy_rows_by_current_mode(isolated_api: Database) -> None:
    """升级前的老数据没有 sync_mode：模拟器模式下关闭时一并清掉；HTTP 模式下的老行不动。"""
    client = admin_client()
    with isolated_api.transaction() as connection:
        connection.execute(
            "INSERT INTO mes_products(code, name, source, enabled, raw_json, created_at, updated_at) "
            "VALUES ('LEGACY-1', '升级前同步', 'mes', 1, '{}', '2026-01-01', '2026-01-01')"
        )
    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = False
    assert client.put("/api/mes/config", json={"config": config}).json()["purged_simulator"] == 1

    # HTTP 模式下 sync_mode 为空的老行不算模拟数据：切到 http 再关闭，什么都不清
    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = True
    assert client.put("/api/mes/config", json={"config": config}).status_code == 200
    with isolated_api.transaction() as connection:
        connection.execute(
            "INSERT INTO mes_products(code, name, source, enabled, raw_json, created_at, updated_at) "
            "VALUES ('LEGACY-2', 'HTTP 模式的老行', 'mes', 1, '{}', '2026-01-01', '2026-01-01')"
        )
        connection.execute(
            "UPDATE settings SET value_json = json_set(value_json, '$.master_data.mode', 'http') WHERE key = 'mes'"
        )
    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = False
    # http 模式保存要带合法的查询地址（校验规则），但不会真的去请求
    config["master_data"]["products"]["url"] = "http://mes.example.com/api/products"
    config["master_data"]["stations"]["url"] = "http://mes.example.com/api/stations"
    assert client.put("/api/mes/config", json={"config": config}).json()["purged_simulator"] == 0
    assert isolated_api.one("SELECT COUNT(*) AS n FROM mes_products WHERE code = 'LEGACY-2'")["n"] == 1


def test_simulator_toggle_defaults_on_and_validates_type(isolated_api: Database) -> None:
    """老配置启动迁移时按默认值补 simulator_enabled=true；非布尔值保存 422。"""
    client = admin_client()
    assert client.get("/api/mes/config").json()["master_data"]["simulator_enabled"] is True
    config = client.get("/api/mes/config").json()
    config["master_data"]["simulator_enabled"] = "off"
    refused = client.put("/api/mes/config", json={"config": config})
    assert refused.status_code == 422 and "布尔值" in refused.json()["detail"]
