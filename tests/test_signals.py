"""设备信号目录：内置 Carvera 信号、自定义点表校验、运行期读取、流程动作与接口。

覆盖：
- Carvera 内置信号目录（状态/坐标/主轴/探针/诊断/限位）；
- 自定义点表的校验与规范化（request / execute、路径 / 正则、类型转换）；
- read_signals 按来源分组只查询一次、取不到值时的中文错误；
- 编译器 v1/v2 对 read_signals 的校验（含通讯项信号存在性）；
- API：信号目录、保存点表、试读、端到端跑一条读取信号的流程；
- 手动页“下发指令”的帧解析与 raw_frame 原样下发。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CMD_STATUS, crc16, pack_frame, parse_frame
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.protocols import create_protocol
from testsystem.signals import (
    SignalDef,
    SignalError,
    extract_signal,
    normalize_signals,
    read_signals,
    signal_catalog,
)
from testsystem.utils import regex_safe_length


# ---------------------------------------------------------------------------
# 内置目录与点表校验
# ---------------------------------------------------------------------------


def test_carvera_builtin_catalog_covers_status_and_diagnose() -> None:
    items = signal_catalog("carvera", {})
    keys = [item["key"] for item in items]
    assert len(items) >= 70
    assert len(keys) == len(set(keys))
    assert all(item["builtin"] is True for item in items)
    for key in (
        "state", "mpos_x", "mpos_b", "wpos_a", "spindle_rpm", "spindle_temp",
        "probe_voltage", "progress_percent", "diag_estop", "diag_limit_x_minus",
        "diag_misc_light", "diag_atc_limit", "diag_rssi", "diag_misc_ext_in",
    ):
        assert key in keys, key
    # 集尘器扩展输入：diagnose 的 G 段第 3 位；名字要带「扩展输入 / 集尘器」，否则在信号选择器里搜不到
    ext_in = next(item for item in items if item["key"] == "diag_misc_ext_in")
    assert "扩展输入" in ext_in["label"] and "集尘器" in ext_in["label"]
    assert ext_in["source"] == {"kind": "execute", "operation": "diagnose", "path": "misc.ext_in"}
    # 其它协议没有内置目录，靠自定义点表
    assert signal_catalog("simulator", {}) == []


def test_normalize_signals_request_and_execute() -> None:
    normalized = normalize_signals("simulator", [
        {
            "key": "battery",
            "label": "电池电压",
            "group": "电源",
            "unit": "V",
            "type": "number",
            "source": {"kind": "request", "command": "AT+V?", "regex": r"V([\d.]+)"},
        },
        {
            "key": "reg0",
            "label": "寄存器 0",
            "source": {
                "kind": "execute",
                "operation": "read_holding_registers",
                "params": {"address": 0, "count": 1},
                "path": "0",
            },
        },
    ])
    assert normalized[0]["source"] == {
        "kind": "request", "command": "AT+V?", "encoding": "text", "regex": r"V([\d.]+)", "group": 1,
    }
    assert normalized[1]["key"] == "reg0"
    assert normalized[1]["group"] == "自定义"
    assert normalized[1]["source"]["operation"] == "read_holding_registers"
    assert normalized[1]["source"]["path"] == "0"
    assert normalize_signals("simulator", None) == []


@pytest.mark.parametrize(
    ("signals", "message"),
    [
        ([{"key": "state", "label": "重名", "source": {"kind": "request", "command": "X"}}], "与内置信号重名"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "X"}},
          {"key": "a", "label": "A2", "source": {"kind": "request", "command": "X"}}], "重复"),
        ([{"key": "bad-key", "label": "A", "source": {"kind": "request", "command": "X"}}], "不合法"),
        ([{"key": "a", "label": "", "source": {"kind": "request", "command": "X"}}], "显示名"),
        ([{"key": "a", "label": "A", "source": {"kind": "request"}}], "请求指令"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "X", "regex": "("}}], "正则无效"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "X", "path": "x", "regex": "x"}}], "只能填一个"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "X", "regex": "(a)" , "group": 3}}], "超出范围"),
        ([{"key": "a", "label": "A", "type": "bool", "source": {"kind": "request", "command": "X"}}], "类型"),
        ([{"key": "a", "label": "A", "source": {"kind": "execute"}}], "设备操作名"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "${x}"}}], "不支持"),
        ([{"key": "a", "label": "A", "source": {"kind": "request", "command": "X" * 201}}], "不能超过"),
    ],
)
def test_normalize_signals_rejects_bad_definitions(signals: list[dict], message: str) -> None:
    with pytest.raises(SignalError) as info:
        normalize_signals("carvera", signals)
    assert message in str(info.value)


# ---------------------------------------------------------------------------
# 运行期读取：按来源分组、提取、类型转换与错误
# ---------------------------------------------------------------------------


class FakeProtocol:
    """记录调用次数的假协议：status/diagnose 返回固定字典，request 按指令返回文本。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def execute(self, operation: str, params: dict) -> dict:
        self.calls.append(("execute", operation, params))
        if operation == "status":
            return {
                "state": "Idle",
                "mpos": [1.5, 2.5, 3.5, 0.0, 0.0],
                "spindle": {"current": 1200.5},
                "probe_voltage": "3.9",
            }
        if operation == "diagnose":
            return {"estop": 0, "limits": {"x_minus": 1}}
        if operation == "read_holding_registers":
            return [42]
        return {}

    def request(self, command: str, encoding: str | None = None, timeout_ms: int = 1000) -> str:
        self.calls.append(("request", command, encoding))
        return {"AT+V?": "V12.3", "AT+NAME?": "CARVERA"}.get(command, "OK")


def _custom_config() -> dict:
    return {
        "signals": [
            {
                "key": "battery",
                "label": "电池电压",
                "type": "number",
                "source": {"kind": "request", "command": "AT+V?", "regex": r"V([\d.]+)"},
            },
            {
                "key": "device_name",
                "label": "设备名",
                "type": "text",
                "source": {"kind": "request", "command": "AT+NAME?", "regex": r"(.+)"},
            },
            {
                "key": "register0",
                "label": "寄存器 0",
                "type": "auto",
                "source": {"kind": "execute", "operation": "read_holding_registers", "path": "0"},
            },
        ]
    }


def test_read_signals_groups_same_source_and_converts_values() -> None:
    protocol = FakeProtocol()
    config = {
        "signals": _custom_config()["signals"] + [
            {"key": "reg", "label": "寄存器", "source": {"kind": "execute", "operation": "read_holding_registers", "path": "0"}},
        ]
    }
    values = read_signals(
        protocol, "carvera", config,
        ["mpos_x", "mpos_y", "spindle_rpm", "diag_estop", "battery", "device_name", "reg"],
        800,
    )
    assert values["mpos_x"] == 1.5 and values["mpos_y"] == 2.5
    assert values["spindle_rpm"] == 1200.5
    assert values["diag_estop"] == 0
    assert values["battery"] == 12.3  # 文本 "12.3" 按 number 转数值
    assert values["device_name"] == "CARVERA"
    assert values["reg"] == 42
    # 同一来源只查一次：status / diagnose 各一次、两条自定义指令各一次
    operations = [call[1] for call in protocol.calls if call[0] == "execute"]
    commands = [call[1] for call in protocol.calls if call[0] == "request"]
    assert operations.count("status") == 1
    assert commands.count("AT+V?") == 1
    # 未知信号（register0 在另一份配置里）不会发出多余查询
    assert "register0" not in values


def test_read_signals_errors_are_explicit() -> None:
    protocol = FakeProtocol()
    with pytest.raises(SignalError, match="不存在"):
        read_signals(protocol, "carvera", {}, ["nope"], 500)

    config = {
        "signals": [
            {"key": "missing_path", "label": "缺失路径", "source": {"kind": "execute", "operation": "status", "path": "not_there"}},
            {"key": "no_match", "label": "匹配不到", "source": {"kind": "request", "command": "AT+V?", "regex": r"NOPE(\d+)"}},
            {"key": "not_number", "label": "非数值", "type": "number", "source": {"kind": "request", "command": "AT+NAME?", "regex": r"(.+)"}},
        ]
    }
    with pytest.raises(SignalError, match="取值路径"):
        read_signals(protocol, "carvera", config, ["missing_path"], 500)
    with pytest.raises(SignalError, match="正则没有匹配"):
        read_signals(protocol, "carvera", config, ["no_match"], 500)
    with pytest.raises(SignalError, match="不是数值"):
        read_signals(protocol, "carvera", config, ["not_number"], 500)


def test_signal_regex_saved_before_the_backtracking_check_cannot_stall() -> None:
    """升级前存下的点表正则回溯量会失控（保存时的检查以前看不出这类写法）：不去匹配，按信号读取失败处理。

    输入取得很短（旧代码上一瞬间就跑完、报的是“没有匹配”），这样这条用例在旧代码上是干脆的失败而不是把测试进程拖死。
    """

    def legacy(pattern: str) -> SignalDef:
        return SignalDef("legacy", "遗留信号", "自定义", {"kind": "request", "command": "AT+V?", "regex": pattern})

    with pytest.raises(SignalError, match="重复的内容里有多个分支能匹配同样的字符"):
        extract_signal(legacy(r"(?:aa|a.)*b"), "a" * 12)
    # 回溯量偏大但不是指数级的：安全长度以内照常取值，超了才拒绝
    limit = regex_safe_length(r".*?(\d+)")
    assert extract_signal(legacy(r".*?(\d+)"), "a" * (limit - 4) + "1234") == 1234
    with pytest.raises(SignalError, match=f"安全长度 {limit} "):
        extract_signal(legacy(r".*?(\d+)"), "a" * limit + "1234")


# ---------------------------------------------------------------------------
# 编译器：v1 / v2 都接受 read_signals，并校验信号存在性
# ---------------------------------------------------------------------------


def _v1_script(actions: list[dict], protocol: str = "simulator") -> dict:
    return {
        "schema_version": 1,
        "name": "信号流程",
        "product_model": "CI-1",
        "variables": {},
        "steps": [{
            "id": "read", "name": "读信号", "protocol": protocol, "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


def _v2_script(actions: list[dict], protocol: str = "simulator") -> dict:
    return {
        "schema_version": 2,
        "name": "信号流程",
        "product_model": "CI-1",
        "variables": {},
        "steps": [{
            "id": "read", "name": "读信号", "type": "test", "on_fail": "stop",
            "protocol": protocol, "timeout_ms": 5000, "retries": 0, "actions": actions,
        }],
        "subflows": {},
    }


def test_compile_read_signals_accepts_and_dedupes() -> None:
    action = {"type": "read_signals", "signals": ["mpos_x", "mpos_x", "spindle_rpm"]}
    compiled = compile_script(_v1_script([action], "carvera"), {"carvera": "carvera"}, {"carvera": {}})
    assert compiled["steps"][0]["actions"][0]["signals"] == ["mpos_x", "spindle_rpm"]
    compiled_v2 = compile_script(_v2_script([action], "carvera"), {"carvera": "carvera"}, {"carvera": {}})
    assert compiled_v2["steps"][0]["actions"][0]["signals"] == ["mpos_x", "spindle_rpm"]


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ({"type": "read_signals"}, "至少选择一个"),
        ({"type": "read_signals", "signals": []}, "至少选择一个"),
        ({"type": "read_signals", "signals": ["bad key"]}, "不是合法信号名"),
        ({"type": "read_signals", "signals": [1]}, "不是合法信号名"),
    ],
)
def test_compile_read_signals_rejects_bad_shape(action: dict, message: str) -> None:
    with pytest.raises(ScriptValidationError) as info:
        compile_script(_v1_script([action]))
    assert any(message in error for error in info.value.errors)


def test_compile_read_signals_checks_catalog_when_configs_given() -> None:
    action = {"type": "read_signals", "signals": ["battery"]}
    comm_items = {"simulator": "simulator"}
    good_config = {"simulator": {"signals": [
        {"key": "battery", "label": "电池", "source": {"kind": "request", "command": "AT+V?", "regex": r"([\d.]+)"}},
    ]}}
    compile_script(_v1_script([action]), comm_items, good_config)
    with pytest.raises(ScriptValidationError) as info:
        compile_script(_v1_script([action]), comm_items, {"simulator": {}})
    assert any("信号不存在" in error for error in info.value.errors)


# ---------------------------------------------------------------------------
# API：信号目录、保存点表、试读、端到端运行
# ---------------------------------------------------------------------------


def login(client: TestClient, username: str = "admin", password: str = "admin123") -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "signals-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client)
    yield client
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.debug_sessions and time.monotonic() < deadline:
        time.sleep(0.05)


def _save_simulator_signals(admin: TestClient) -> None:
    config = {
        "default_response": "OK", "loopback": False, "latency_ms": 1,
        "responses": {"AT+V?": "V12.3"}, "values": {},
        "signals": [{
            "key": "battery", "label": "电池电压", "group": "电源", "unit": "V", "type": "number",
            "source": {"kind": "request", "command": "AT+V?", "regex": r"V([\d.]+)"},
        }],
    }
    saved = admin.put("/api/protocols/simulator", json={"config": config})
    assert saved.status_code == 200, saved.text


def test_signals_catalog_and_save_validation(admin: TestClient) -> None:
    catalog = admin.get("/api/comm-items/carvera/signals")
    assert catalog.status_code == 200, catalog.text
    data = catalog.json()
    assert data["protocol"] == "carvera"
    assert any(item["key"] == "mpos_x" and item["builtin"] for item in data["items"])

    _save_simulator_signals(admin)
    items = admin.get("/api/comm-items/simulator/signals").json()["items"]
    custom = [item for item in items if not item["builtin"]]
    assert [(item["key"], item["label"], item["unit"]) for item in custom] == [("battery", "电池电压", "V")]

    bad = admin.put("/api/protocols/carvera", json={"config": {
        "signals": [{"key": "mpos_x", "label": "重名", "source": {"kind": "request", "command": "X"}}],
    }})
    assert bad.status_code == 422
    assert "与内置信号重名" in bad.json()["detail"]


def test_signals_test_read_api(admin: TestClient) -> None:
    _save_simulator_signals(admin)
    response = admin.post("/api/protocols/simulator/signals/test", json={
        "config": {
            "default_response": "OK", "latency_ms": 1, "responses": {"AT+V?": "V12.3"},
            "signals": [{
                "key": "battery", "label": "电池电压", "type": "number",
                "source": {"kind": "request", "command": "AT+V?", "regex": r"V([\d.]+)"},
            }],
        },
        "keys": ["battery"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["values"] == {"battery": 12.3}

    missing = admin.post("/api/protocols/simulator/signals/test", json={"config": {}, "keys": ["nope"]})
    assert missing.status_code == 422
    assert "不存在" in missing.json()["detail"]


def test_read_signals_end_to_end_run(admin: TestClient) -> None:
    _save_simulator_signals(admin)
    definition = _v1_script([
        {"type": "read_signals", "signals": ["battery"]},
        {"type": "assert", "actual": "${signals.battery}", "operator": "between", "expected": [11, 13]},
    ])
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_signals"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = admin.post("/api/test-runs/scan", json={"sn": "SIG-0001", "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = admin.post("/api/test-runs", json={"sn": "SIG-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    deadline = time.monotonic() + 5
    run = None
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run is not None and run["status"] == "PASS", run
    item = run["items"][0]
    assert item["status"] == "PASS"
    assert item["assertions"][0]["actual"] == 12.3


def test_aging_flow_preview_lists_signal_candidates(admin: TestClient) -> None:
    _save_simulator_signals(admin)
    definition = _v1_script([{"type": "read_signals", "signals": ["battery"]}])
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_signals"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    preview = admin.get(f"/api/aging/flow-preview?script_id={created.json()['id']}")
    assert preview.status_code == 200, preview.text
    assert "signals.battery" in preview.json()["variables"]


# ---------------------------------------------------------------------------
# 手动页“下发指令”：帧解析 + raw_frame 原样下发
# ---------------------------------------------------------------------------


def test_manual_frame_preview(admin: TestClient) -> None:
    response = admin.post("/api/manual/carvera/frame", json={"mode": "text", "data": "?"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["type"] == 0xA1 and data["type_name"] == "单字节指令"
    assert data["frame_hex"].startswith("86 68") and data["frame_hex"].endswith("55 AA")

    raw = pack_frame(0xA2, b"M3 S1000")
    parsed = admin.post("/api/manual/carvera/frame", json={"mode": "hex", "data": raw.hex(" ")})
    assert parsed.status_code == 200, parsed.text
    assert parsed.json()["type"] == 0xA2 and parsed.json()["payload_text"] == "M3 S1000"

    broken = bytearray(raw)
    broken[-3] ^= 0xFF
    invalid = admin.post("/api/manual/carvera/frame", json={"mode": "hex", "data": bytes(broken).hex(" ")})
    assert invalid.status_code == 422
    assert "CRC16" in invalid.json()["detail"]
    assert admin.post("/api/manual/carvera/frame", json={"mode": "hex", "data": "86 6"}).status_code == 422


def test_raw_frame_execute_with_simulator() -> None:
    protocol = create_protocol("carvera", {"transport": "simulator", "crc16_variant": "xmodem", "timeout_ms": 500})
    try:
        raw = pack_frame(0xA1, CMD_STATUS.encode(), "xmodem")
        result = protocol.execute("raw_frame", {"frame": raw.hex(" "), "timeout_ms": 600})
    finally:
        protocol.close()
    assert result["sent"]["type"] == 0xA1 and result["sent"]["type_name"] == "单字节指令"
    assert result["received"], result
    first = result["received"][0]
    assert first["type"] == 0x81 and first["type_name"] == "状态响应"
    assert first["parsed"]["state"] == "Idle"


def test_parse_frame_rejects_bad_crc() -> None:
    raw = bytearray(pack_frame(0xA2, b"OK"))
    raw[-3] ^= 0xFF
    with pytest.raises(ValueError, match="CRC16"):
        parse_frame(bytes(raw))
    # 正确帧的 CRC 与独立计算一致
    good = pack_frame(0xA2, b"OK")
    assert crc16(good[2:-4]) == int.from_bytes(good[-4:-2], "big")
