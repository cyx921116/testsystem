"""全量业务流程回归：设备信号 / 读取设备信号 / 手动下发指令，贯穿配置 → 编排 → 生产 → 老化 → 权限 → 持久化。

用例编号（TC-xx）与场景：

- TC-01 通讯项信号目录与自定义点表保存（内置 + 自定义）
- TC-02 点表校验（重名 / 内置冲突 / 非法正则 / 路径与正则互斥 / 非法键名）
- TC-03 信号试读（request 正则、request 路径、execute 操作；失败提示）
- TC-04 流程编译（v1 保存；未知信号 / 空选择 / 非法键名被拒绝）
- TC-05 生产测试闭环（PASS、逐项实测值、报告与 CSV、已合格拦截）
- TC-06 v2 条件/循环里的读取动作（嵌套节点执行）
- TC-07 生产失败与复测（FAIL → 修复信号 → 复测 PASS；已合格后拦截）
- TC-08 运行时信号被删除（已保存流程运行期明确失败，服务不受影响）
- TC-09 运行时取值失败（正则不匹配；错误带设备响应预览）
- TC-10 老化流程（监控变量信号、真实通道子进程跑满轮次、值/统计落库）
- TC-11 手动控制下发指令（文本 raw、HEX raw_frame、帧预览、断开后 409）
- TC-12 权限边界（操作工可跑生产、不可改通讯配置/流程；按需分配功能）
- TC-13 数据持久化（重新打开数据库后信号点表与 read_signals 动作仍在）
- TC-14 存量标准流程回归（无信号流程仍按原链路 PASS）

运行：``uv run pytest tests/test_full_business_flow.py -q``
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CMD_STATUS, pack_frame
from testsystem.database import Database
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS

FINISH_TIMEOUT = 15
AGING_TIMEOUT = 90
DEFAULT_SIM = {
    **DEFAULT_PROTOCOL_CONFIGS["simulator"],
    "latency_ms": 1,
    "responses": {
        "AT+V?": "V12.3",
        "AT+JSON?": {"v": 12.3, "i": 1.2},
        "AT+NAME?": "CARVERA",
    },
    "values": {"read_voltage": 5.0},
}


def login(client: TestClient, username: str = "admin", password: str = "admin123") -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    path = tmp_path / "full-business.db"
    database = Database(path)
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client)
    try:
        yield client
    finally:
        # 不留后台资源：老化通道子进程、手动控制连接、暂停中的调试会话
        app_module.aging_manager.shutdown()
        client.post("/api/manual/carvera/disconnect")
        for session in list(app_module.executor.debug_sessions.values()):
            session.command = "stop"
            session.event.set()
        deadline = time.monotonic() + 5
        while app_module.executor.debug_sessions and time.monotonic() < deadline:
            time.sleep(0.05)


# ---------------------------------------------------------------------------
# 测试数据与工具
# ---------------------------------------------------------------------------


def req_signal(
    key: str, label: str, command: str, *, regex: str | None = None, path: str | None = None,
    unit: str = "", value_type: str = "auto", group: str = "自定义",
) -> dict:
    source: dict = {"kind": "request", "command": command, "encoding": "text"}
    if regex is not None:
        source["regex"] = regex
    if path is not None:
        source["path"] = path
    return {
        "key": key, "label": label, "group": group, "unit": unit,
        "type": value_type, "source": source,
    }


def exec_signal(key: str, label: str, operation: str, *, path: str | None = None, value_type: str = "auto") -> dict:
    source: dict = {"kind": "execute", "operation": operation, "params": {}}
    if path is not None:
        source["path"] = path
    return {"key": key, "label": label, "group": "执行操作", "unit": "", "type": value_type, "source": source}


SIGNALS = [
    req_signal("battery", "电池电压", "AT+V?", regex=r"V([\d.]+)", unit="V", value_type="number"),
    req_signal("json_v", "JSON 电压", "AT+JSON?", path="v", unit="V", value_type="number"),
    req_signal("device_name", "设备名", "AT+NAME?", regex=r"(.+)", value_type="text"),
    exec_signal("rail", "5V 电源", "read_voltage", value_type="number"),
]


def make_comm(
    admin: TestClient, label: str = "信号源", *,
    responses: dict | None = None, values: dict | None = None, signals: list[dict] | None = None,
) -> str:
    """新建一个内置仿真器类型的通讯项并保存点表；返回通讯项名字（如 simulator_2）。"""
    created = admin.post("/api/protocols", json={"protocol": "simulator", "label": label})
    assert created.status_code == 201, created.text
    name = created.json()["name"]
    config = {
        **DEFAULT_SIM,
        "responses": {**DEFAULT_SIM["responses"], **(responses or {})},
        "values": {**DEFAULT_SIM["values"], **(values or {})},
    }
    if signals is not None:
        config["signals"] = signals
    saved = admin.put(f"/api/protocols/{name}", json={"config": config})
    assert saved.status_code == 200, saved.text
    return name


def signal_flow(
    comm: str, *, name: str = "设备信号业务流程", keys: list[str] | None = None,
    extra_actions: list[dict] | None = None,
) -> dict:
    if keys is None:
        keys = ["battery", "json_v", "rail", "device_name"]
    actions: list[dict] = [
        {"type": "read_signals", "signals": keys},
        {"type": "assert", "actual": "${signals.battery}", "operator": "between", "expected": [11, 13]},
        {"type": "assert", "actual": "${signals.json_v}", "operator": "between", "expected": [11, 13]},
        {"type": "assert", "actual": "${signals.rail}", "operator": "equals", "expected": 5},
        {"type": "print", "value": "${signals.device_name}", "label": "设备名"},
    ]
    actions.extend(extra_actions or [])
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "SIG-1",
        "variables": {},
        "steps": [{
            "id": "signals", "name": "读取设备信号", "protocol": "simulator", "comm": comm,
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


def make_script(admin: TestClient, definition: dict) -> dict:
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_full_business_flow"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()


def start_run(admin: TestClient, script_id: int, sn: str, *, expect_can_start: bool = True) -> tuple[dict, dict]:
    scanned = admin.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200, scanned.text
    assert bool(scanned.json().get("can_start")) is expect_can_start, scanned.text
    if not expect_can_start:
        return scanned.json(), {}
    started = admin.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    deadline = time.monotonic() + FINISH_TIMEOUT
    run: dict = {}
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return scanned.json(), run
        time.sleep(0.05)
    raise AssertionError(f"运行未在 {FINISH_TIMEOUT} 秒内结束：{json.dumps(run, ensure_ascii=False)[:800]}")


def report_items(report: dict) -> list[dict]:
    return report["items"]


# ---------------------------------------------------------------------------
# TC-01 通讯项信号目录与自定义点表
# ---------------------------------------------------------------------------


def test_tc01_signal_catalog_and_point_table(admin: TestClient) -> None:
    """TC-01：内置信号（Carvera 80 个）与自定义点表都能通过目录接口读到。"""
    comm = make_comm(admin, "信号源-目录", signals=SIGNALS)
    catalog = admin.get(f"/api/comm-items/{comm}/signals")
    assert catalog.status_code == 200, catalog.text
    data = catalog.json()
    assert data["protocol"] == "simulator"
    items = {item["key"]: item for item in data["items"]}
    assert set(items) == {"battery", "json_v", "device_name", "rail"}
    assert items["battery"]["label"] == "电池电压" and items["battery"]["unit"] == "V"
    assert items["battery"]["type"] == "number" and items["battery"]["source"]["regex"] == r"V([\d.]+)"
    assert items["json_v"]["source"]["path"] == "v"
    assert items["rail"]["source"]["kind"] == "execute"
    assert not any(item["builtin"] for item in data["items"])

    carvera = admin.get("/api/comm-items/carvera/signals")
    assert carvera.status_code == 200
    builtins = [item for item in carvera.json()["items"] if item["builtin"]]
    assert len(builtins) >= 80
    assert {"mpos_x", "wpos_a", "spindle_rpm", "probe_voltage", "diag_limit_x_minus"} <= {
        item["key"] for item in builtins
    }


# ---------------------------------------------------------------------------
# TC-02 点表校验
# ---------------------------------------------------------------------------


def test_tc02_signal_point_table_validation(admin: TestClient) -> None:
    """TC-02：重名 / 内置冲突 / 非法正则 / 路径与正则互斥 / 非法键名都在保存时拒绝。"""
    comm = make_comm(admin, "信号源-校验", signals=SIGNALS)

    def save(signals: list[dict]) -> object:
        return admin.put(f"/api/protocols/{comm}", json={"config": {**DEFAULT_SIM, "signals": signals}})

    cases = [
        ([SIGNALS[0], {**SIGNALS[0], "label": "重复"}], "重复"),
        ([{**SIGNALS[0], "key": "bad-key"}], "不合法"),
        ([{**SIGNALS[0], "key": "bad_regex", "source": {
            "kind": "request", "command": "AT+V?", "regex": "(",
        }}], "正则无效"),
        ([{**SIGNALS[0], "key": "both", "source": {
            "kind": "request", "command": "AT+V?", "path": "v", "regex": "V",
        }}], "只能填一个"),
        ([{**SIGNALS[0], "key": "bad_type", "type": "bool"}], "类型"),
        ([{**SIGNALS[0], "key": "no_command", "source": {"kind": "request", "command": ""}}], "请求指令"),
    ]
    for signals, message in cases:
        response = save(signals)
        assert response.status_code == 422, (message, response.text)
        assert message in response.json()["detail"], response.text

    # 内置信号键名不能被自定义点表占用（Carvera 的 mpos_x）
    collision = admin.put("/api/protocols/carvera", json={"config": {
        **DEFAULT_PROTOCOL_CONFIGS["carvera"],
        "signals": [{"key": "mpos_x", "label": "重名", "source": {"kind": "request", "command": "X"}}],
    }})
    assert collision.status_code == 422
    assert "与内置信号重名" in collision.json()["detail"]

    # 被拒绝的保存不能破坏已有点表
    items = {item["key"] for item in admin.get(f"/api/comm-items/{comm}/signals").json()["items"]}
    assert items == {"battery", "json_v", "device_name", "rail"}


# ---------------------------------------------------------------------------
# TC-03 信号试读
# ---------------------------------------------------------------------------


def test_tc03_signal_test_read(admin: TestClient) -> None:
    """TC-03：一次试读覆盖 request 正则 / request 路径 / execute 操作，并给出失败原因。"""
    comm = make_comm(admin, "信号源-试读", signals=SIGNALS)
    response = admin.post(f"/api/protocols/{comm}/signals/test", json={
        "config": {**DEFAULT_SIM, "signals": SIGNALS},
        "keys": ["battery", "json_v", "device_name", "rail"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["values"] == {
        "battery": 12.3, "json_v": 12.3, "device_name": "CARVERA", "rail": 5.0,
    }

    missing = admin.post(f"/api/protocols/{comm}/signals/test", json={"config": {}, "keys": ["nope"]})
    assert missing.status_code == 422 and "不存在" in missing.json()["detail"]

    bad_number = admin.post(f"/api/protocols/{comm}/signals/test", json={
        "config": {
            **DEFAULT_SIM,
            "responses": {"AT+V?": "OK"},
            "signals": [req_signal("battery", "电池电压", "AT+V?", regex=r"(.+)", value_type="number")],
        },
        "keys": ["battery"],
    })
    assert bad_number.status_code == 422 and "不是数值" in bad_number.json()["detail"]


# ---------------------------------------------------------------------------
# TC-04 流程编译
# ---------------------------------------------------------------------------


def test_tc04_flow_compile_and_signal_validation(admin: TestClient) -> None:
    """TC-04：v1 流程保存成功；未知信号 / 空选择 / 非法键名在编译期被拒绝。"""
    comm = make_comm(admin, "信号源-编排", signals=SIGNALS)
    saved = make_script(admin, signal_flow(comm, name="设备信号编排流程"))
    # 列表只发摘要：完整定义按 id 取详情
    definition = admin.get(f"/api/scripts/{saved['id']}").json()["definition"]
    assert definition["steps"][0]["actions"][0] == {
        "type": "read_signals",
        "signals": ["battery", "json_v", "rail", "device_name"],
    }

    unknown = signal_flow(comm, name="未知信号流程", keys=["battery", "nope"])
    result = admin.post("/api/scripts/validate", json={"definition": unknown})
    assert result.status_code == 200 and result.json()["valid"] is False
    assert any("不存在" in error and "nope" in error for error in result.json()["errors"])

    empty = signal_flow(comm, name="空信号流程", keys=[])
    result = admin.post("/api/scripts/validate", json={"definition": empty})
    assert result.json()["valid"] is False
    assert any("至少选择一个" in error for error in result.json()["errors"])

    bad_key = signal_flow(comm, name="非法键名流程", keys=["bad key"])
    result = admin.post("/api/scripts/validate", json={"definition": bad_key})
    assert result.json()["valid"] is False
    assert any("不是合法信号名" in error for error in result.json()["errors"])


# ---------------------------------------------------------------------------
# TC-05 生产测试闭环
# ---------------------------------------------------------------------------


def test_tc05_production_pass_report_and_guard(admin: TestClient) -> None:
    """TC-05：扫码 → 执行 → PASS → 报告/CSV 可追溯；同 SN + 流程已合格被拦截。"""
    comm = make_comm(admin, "信号源-生产", signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号生产流程"))
    scanned, run = start_run(admin, script["id"], "SIG-E2E-0001")
    assert run["status"] == "PASS", run
    item = run["items"][0]
    assert item["status"] == "PASS"
    actuals = [assertion["actual"] for assertion in item["assertions"]]
    assert actuals == [12.3, 12.3, 5.0]
    assert item["prints"][0]["value"] == "CARVERA"
    assert scanned["report"] is None or scanned["report"]["status"] != "PASS"  # 运行前没有合格报告

    report = admin.get(f"/api/reports/{run['report_id']}")
    assert report.status_code == 200, report.text
    report_data = report.json()
    assert report_data["sn"] == "SIG-E2E-0001" and report_data["status"] == "PASS"
    report_item = report_items(report_data)[0]
    # 测试项“实测值”在库里是文本（取最后一个断言的实际值 rail=5）；断言明细是结构化数值
    assert float(report_item["actual"]) == 5.0
    assert [entry["actual"] for entry in report_item["assertions"]] == [12.3, 12.3, 5.0]

    csv = admin.get("/api/reports/export.csv")
    assert csv.status_code == 200 and "SIG-E2E-0001" in csv.text

    again, _ = start_run(admin, script["id"], "SIG-E2E-0001", expect_can_start=False)
    assert "已" in json.dumps(again, ensure_ascii=False) and "合格" in json.dumps(again, ensure_ascii=False)


# ---------------------------------------------------------------------------
# TC-06 v2 条件 / 循环里的读取动作
# ---------------------------------------------------------------------------


def test_tc06_v2_condition_and_loop_with_signals(admin: TestClient) -> None:
    """TC-06：条件节点与循环体里的 read_signals 正常执行，嵌套路径的测试项全部 PASS。"""
    comm = make_comm(admin, "信号源-v2", signals=SIGNALS)
    definition = {
        "schema_version": 2,
        "name": "信号 v2 流程",
        "product_model": "SIG-2",
        "variables": {},
        "subflows": {},
        "steps": [
            {
                "type": "test", "id": "read", "name": "读取电池", "on_fail": "stop",
                "protocol": "simulator", "comm": comm, "timeout_ms": 5000, "retries": 0,
                "actions": [
                    {"type": "read_signals", "signals": ["battery"]},
                    {"type": "assert", "actual": "${signals.battery}", "operator": "between", "expected": [11, 13]},
                ],
            },
            {
                "type": "condition", "id": "judge", "name": "电压是否正常", "on_fail": "stop",
                "condition": {"actual": "${signals.battery}", "operator": "between", "expected": [11, 13]},
                "then": [{
                    "type": "test", "id": "rail", "name": "读取 5V", "on_fail": "stop",
                    "protocol": "simulator", "comm": comm, "timeout_ms": 5000, "retries": 0,
                    "actions": [
                        {"type": "read_signals", "signals": ["rail"]},
                        {"type": "assert", "actual": "${signals.rail}", "operator": "equals", "expected": 5},
                    ],
                }],
                "else": [],
            },
            {
                "type": "loop", "id": "repeat", "name": "重复读取", "on_fail": "stop",
                "mode": "count", "count": 2, "max_iterations": 5, "break_on_fail": True,
                "steps": [{
                    "type": "test", "id": "loop_read", "name": "循环读取电池", "on_fail": "stop",
                    "protocol": "simulator", "comm": comm, "timeout_ms": 5000, "retries": 0,
                    "actions": [
                        {"type": "read_signals", "signals": ["battery"]},
                        {"type": "assert", "actual": "${signals.battery}", "operator": "equals", "expected": 12.3},
                    ],
                }],
            },
        ],
    }
    script = make_script(admin, definition)
    _, run = start_run(admin, script["id"], "SIG-E2E-V2-0001")
    assert run["status"] == "PASS", run
    assert all(item["status"] == "PASS" for item in run["items"])
    assert len(run["items"]) >= 4  # read + rail + 循环两轮


# ---------------------------------------------------------------------------
# TC-07 生产失败与复测
# ---------------------------------------------------------------------------


def test_tc07_failure_then_retest_pass(admin: TestClient) -> None:
    """TC-07：信号值越界 → FAIL 并留下报告；修复信号后复测 PASS；合格后再次扫码被拦。"""
    comm = make_comm(admin, "信号源-复测", responses={"AT+V?": "V9.0"}, signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号复测流程"))
    sn = "SIG-E2E-RETEST-01"
    _, failed = start_run(admin, script["id"], sn)
    assert failed["status"] == "FAIL", failed
    item = failed["items"][0]
    assert item["status"] == "FAIL" and float(item["actual"]) == 9.0
    assert "断言失败" in item["message"]

    # 修复电压信号后复测：同一 SN + 流程第二次执行（默认允许复测）
    fixed_config = {**DEFAULT_SIM, "responses": {**DEFAULT_SIM["responses"], "AT+V?": "V12.3"}, "signals": SIGNALS}
    saved = admin.put(f"/api/protocols/{comm}", json={"config": fixed_config})
    assert saved.status_code == 200, saved.text
    _, passed = start_run(admin, script["id"], sn)
    assert passed["status"] == "PASS", passed

    reports = admin.get(f"/api/reports?sn={sn}").json()
    assert reports["total"] == 2
    statuses = sorted(item["status"] for item in reports["items"])
    assert statuses == ["FAIL", "PASS"]

    blocked, _ = start_run(admin, script["id"], sn, expect_can_start=False)
    assert "合格" in json.dumps(blocked, ensure_ascii=False)


# ---------------------------------------------------------------------------
# TC-08 / TC-09 运行时异常
# ---------------------------------------------------------------------------


def test_tc08_signal_removed_after_save_fails_at_runtime(admin: TestClient) -> None:
    """TC-08：流程保存后从点表删除信号，运行期按“信号不存在”失败，不崩溃、不误判 PASS。"""
    comm = make_comm(admin, "信号源-删除", signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号删除流程"))
    remaining = [signal for signal in SIGNALS if signal["key"] != "battery"]
    saved = admin.put(f"/api/protocols/{comm}", json={"config": {**DEFAULT_SIM, "signals": remaining}})
    assert saved.status_code == 200, saved.text

    _, run = start_run(admin, script["id"], "SIG-E2E-DEL-01")
    assert run["status"] == "FAIL", run
    message = run["items"][0]["message"]
    assert "读取设备信号失败" in message and "battery" in message
    assert admin.get("/api/health").status_code == 200


def test_tc09_signal_regex_mismatch_fails_at_runtime(admin: TestClient) -> None:
    """TC-09：设备应答与信号正则不匹配 → 测试项失败，错误里能看到设备响应原文。"""
    comm = make_comm(admin, "信号源-坏值", responses={"AT+V?": "OK"}, signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号坏值流程"))
    _, run = start_run(admin, script["id"], "SIG-E2E-BAD-01")
    assert run["status"] == "FAIL", run
    message = run["items"][0]["message"]
    assert "读取设备信号失败" in message and "正则没有匹配到内容" in message
    assert "OK" in message


# ---------------------------------------------------------------------------
# TC-10 老化流程
# ---------------------------------------------------------------------------


def test_tc10_aging_channel_runs_signal_flow(admin: TestClient) -> None:
    """TC-10：老化流程可用（含 signals.<key> 监控变量），真实通道跑满两轮并落库。"""
    comm = make_comm(admin, "信号源-老化", signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号老化流程"))
    preview = admin.get(f"/api/aging/flow-preview?script_id={script['id']}")
    assert preview.status_code == 200, preview.text
    preview_data = preview.json()
    assert preview_data["supported"] is True
    assert "signals.battery" in preview_data["variables"]
    assert any(item["name"] == comm for item in preview_data["comms"])

    created = admin.post("/api/aging/jobs", json={
        "name": "信号老化任务", "script_id": script["id"], "channels": 1,
        "config": {
            "scan_mode": False, "interval_s": 1, "max_cycles": 2,
            "metrics": ["signals.battery"],
        },
    })
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    started = admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    assert started.status_code == 200, started.text

    deadline = time.monotonic() + AGING_TIMEOUT
    channel: dict = {}
    while time.monotonic() < deadline:
        job = admin.get(f"/api/aging/jobs/{job_id}").json()
        channel = job["channels"][0]
        if not channel["running"] and not channel["pending"] and channel["status"] != "RUNNING":
            break
        time.sleep(0.2)
    assert channel.get("status") == "PASS", channel
    assert channel["cycle_count"] == 2 and channel["pass_count"] == 2
    assert channel["values"]["signals.battery"] == 12.3
    assert channel["stats"]["signals.battery"]["avg"] == 12.3
    cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()
    assert cycles["total"] == 2


# ---------------------------------------------------------------------------
# TC-11 手动控制下发指令
# ---------------------------------------------------------------------------


def test_tc11_manual_text_and_frame_commands(admin: TestClient) -> None:
    """TC-11：文本指令、HEX 原始帧、帧预览与断开后拒绝都按预期工作。"""
    try:
        connected = admin.post("/api/manual/carvera/connect", json={"transport": "simulator", "timeout_ms": 2000})
        assert connected.status_code == 200, connected.text
        assert connected.json()["connection"]["connected"] is True

        text = admin.post("/api/manual/carvera/execute", json={"operation": "raw", "params": {"command": "?"}})
        assert text.status_code == 200, text.text
        assert text.json()["result"]["state"] == "Idle"

        raw = pack_frame(0xA1, CMD_STATUS.encode(), "xmodem")
        frame = admin.post("/api/manual/carvera/execute", json={
            "operation": "raw_frame", "params": {"frame": raw.hex(" "), "timeout_ms": 600},
        })
        assert frame.status_code == 200, frame.text
        result = frame.json()["result"]
        assert result["sent"]["type"] == 0xA1 and result["sent"]["type_name"] == "单字节指令"
        assert result["received"] and result["received"][0]["type"] == 0x81
        assert result["received"][0]["parsed"]["state"] == "Idle"

        preview_text = admin.post("/api/manual/carvera/frame", json={"mode": "text", "data": "?"})
        assert preview_text.status_code == 200
        assert preview_text.json()["frame_hex"].startswith("86 68")
        preview_hex = admin.post("/api/manual/carvera/frame", json={"mode": "hex", "data": raw.hex(" ")})
        assert preview_hex.status_code == 200 and preview_hex.json()["type"] == 0xA1

        broken = bytearray(raw)
        broken[-3] ^= 0xFF
        invalid = admin.post("/api/manual/carvera/frame", json={"mode": "hex", "data": bytes(broken).hex(" ")})
        assert invalid.status_code == 422 and "CRC16" in invalid.json()["detail"]
    finally:
        admin.post("/api/manual/carvera/disconnect")

    after = admin.post("/api/manual/carvera/execute", json={"operation": "raw", "params": {"command": "?"}})
    assert after.status_code == 409 and "未连接" in after.json()["detail"]


# ---------------------------------------------------------------------------
# TC-12 权限边界
# ---------------------------------------------------------------------------


def test_tc12_operator_can_run_but_cannot_configure(admin: TestClient) -> None:
    """TC-12：只给 production 的操作工能跑信号流程，但读不到/改不了通讯配置与流程。"""
    comm = make_comm(admin, "信号源-权限", signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号权限流程"))

    created = admin.post("/api/auth/users", json={
        "username": "op_signal", "display_name": "产线操作工", "role": "operator", "password": "op123456",
    })
    assert created.status_code == 201, created.text
    assigned = admin.put("/api/auth/users/op_signal/features", json={"features": ["production"]})
    assert assigned.status_code == 200 and assigned.json()["features"] == ["production"]

    operator = TestClient(app_module.app)
    login(operator, "op_signal", "op123456")
    assert operator.get(f"/api/comm-items/{comm}/signals").status_code == 403
    assert operator.put(f"/api/protocols/{comm}", json={"config": {}}).status_code == 403
    assert operator.post("/api/scripts", headers={"X-Change-Note": "Regression: test_full_business_flow"}, json={"definition": signal_flow(comm)}).status_code == 403

    _, run = start_run(operator, script["id"], "SIG-E2E-OP-01")
    assert run["status"] == "PASS", run
    assert run["operator"] == "op_signal"


# ---------------------------------------------------------------------------
# TC-13 数据持久化
# ---------------------------------------------------------------------------


def test_tc13_signals_persist_after_database_reopen(admin: TestClient, tmp_path) -> None:
    """TC-13：重新打开数据库后，通讯项点表与流程里的 read_signals 动作仍在。"""
    comm = make_comm(admin, "信号源-持久化", signals=SIGNALS)
    script = make_script(admin, signal_flow(comm, name="信号持久化流程"))

    reopened = Database(tmp_path / "full-business.db")
    script_row = reopened.one("SELECT definition_json FROM scripts WHERE id = ?", (script["id"],))
    definition = json.loads(script_row["definition_json"])
    assert definition["steps"][0]["actions"][0]["type"] == "read_signals"
    assert definition["steps"][0]["actions"][0]["signals"] == ["battery", "json_v", "rail", "device_name"]

    comm_row = reopened.one("SELECT config_json FROM protocol_configs WHERE name = ?", (comm,))
    config = json.loads(comm_row["config_json"])
    assert {item["key"] for item in config["signals"]} == {"battery", "json_v", "rail", "device_name"}


# ---------------------------------------------------------------------------
# TC-15 Carvera 内置信号 + 自定义信号同流程
# ---------------------------------------------------------------------------


def test_tc15_carvera_builtin_and_custom_signals(admin: TestClient) -> None:
    """TC-15：Carvera 内置信号（坐标/探针）与自定义信号可以在同一个流程里一起读取。

    内置信号走 execute("status")，自定义信号走 request("?")（路径 state），
    验证两类来源分组查询后都能写进 ${signals.*} 并参与断言。
    """
    config = {
        **DEFAULT_PROTOCOL_CONFIGS["carvera"],
        "signals": [{
            "key": "custom_state", "label": "状态（自定义）", "type": "text",
            "source": {"kind": "request", "command": "?", "path": "state"},
        }],
    }
    saved = admin.put("/api/protocols/carvera", json={"config": config})
    assert saved.status_code == 200, saved.text

    catalog = admin.get("/api/comm-items/carvera/signals").json()
    keys = {item["key"] for item in catalog["items"]}
    assert {"mpos_x", "wpos_y", "probe_voltage", "custom_state"} <= keys
    assert next(item for item in catalog["items"] if item["key"] == "custom_state")["builtin"] is False

    definition = {
        "schema_version": 1, "name": "Carvera 信号流程", "product_model": "CVR-1", "variables": {},
        "steps": [{
            "id": "carvera", "name": "Carvera 信号", "protocol": "carvera",
            "timeout_ms": 5000, "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "read_signals", "signals": ["mpos_x", "wpos_y", "probe_voltage", "custom_state"]},
                {"type": "assert", "actual": "${signals.custom_state}", "operator": "equals", "expected": "Idle"},
                {"type": "assert", "actual": "${signals.mpos_x}", "operator": "between", "expected": [-2, 0]},
                {"type": "assert", "actual": "${signals.probe_voltage}", "operator": "between", "expected": [3.5, 4.5]},
            ],
        }],
    }
    script = make_script(admin, definition)
    _, run = start_run(admin, script["id"], "SIG-E2E-CVR-01")
    assert run["status"] == "PASS", run
    item = run["items"][0]
    assert [entry["actual"] for entry in item["assertions"]] == ["Idle", -1, 4.13]


# ---------------------------------------------------------------------------
# TC-14 存量标准流程回归
# ---------------------------------------------------------------------------


def test_tc14_existing_demo_flow_still_passes(admin: TestClient) -> None:
    """TC-14：不带设备信号的存量演示流程仍按原链路通过（改造没有破坏原有业务流程）。"""
    scripts = admin.get("/api/scripts").json()
    demo = next(item for item in scripts if item["name"] == "通用电子产品出厂测试")
    _, run = start_run(admin, demo["id"], "REG-E2E-0001")
    assert run["status"] == "PASS", run
    assert all(item["status"] == "PASS" for item in run["items"])
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["status"] == "PASS" and report["sn"] == "REG-E2E-0001"
