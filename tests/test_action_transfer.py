"""测试项动作里的数据转换在执行器里的生效情况：下发格式、响应解析、结构化帧、CAN 每动作 ID。

不填这些设置（或选“沿用通讯配置”）时行为与以前完全一致；填了就以动作里的为准。
TCP 用本地套接字服务端、串口 / CAN 用假模块，不触碰真实硬件。
"""
from __future__ import annotations

import socket
import sys
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import crc16
from testsystem.database import Database
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS

# 方案里的示例帧：帧头 + 命令 uint16（变量）+ 电压 int16 ×10 + 累加和
DEMO_FRAME = {"fields": [
    {"type": "hex", "value": "AA 55"},
    {"type": "uint16", "value": "${cmd}"},
    {"type": "int16", "value": 12.3, "scale": 10},
    {"type": "checksum", "algorithm": "sum8"},
]}
# 设备应答：帧头 + 状态 uint16 + 电压 int16 ×10 + CRC16-Modbus（帧头不参与校验）
PARSE_SPEC = {
    "header": "AA 55",
    "checksum": {"algorithm": "crc16_modbus", "from": 2},
    "fields": [{"name": "status", "type": "uint16"}, {"name": "voltage", "type": "int16", "scale": 0.1}],
}


def device_reply(status: int = 1, voltage: int = 123, header: bytes = bytes.fromhex("AA55")) -> bytes:
    payload = status.to_bytes(2, "big") + voltage.to_bytes(2, "big", signed=True)
    return header + payload + crc16(payload, "modbus").to_bytes(2, "big")


class DeviceServer:
    """本地 TCP 设备模拟：每条连接上逐段读取请求，按 handler 生成应答，并记录收到的全部数据。"""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.received: list[bytes] = []
        self.lock = threading.Lock()
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(4)
        self.socket.settimeout(0.2)
        self.port = self.socket.getsockname()[1]
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while self.running:
            try:
                connection, _ = self.socket.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with connection:
                connection.settimeout(5)
                while self.running:
                    try:
                        data = connection.recv(4096)
                    except OSError:
                        break
                    if not data:
                        break
                    with self.lock:
                        self.received.append(data)
                    for chunk in self.handler(data):
                        connection.sendall(chunk)

    def close(self) -> None:
        self.running = False
        self.socket.close()
        self.thread.join(timeout=3)


class FakeSerial:
    """假串口：写入的数据记下来，并按 respond() 的结果排进读取缓冲。"""

    instances: list[FakeSerial] = []
    respond = staticmethod(lambda data: b"")

    def __init__(self, port, baudrate=115200, bytesize=8, parity="N", stopbits=1.0, timeout=None, write_timeout=None):
        self.port = port
        self.is_open = True
        self.written: list[bytes] = []
        self.pending = b""
        FakeSerial.instances.append(self)

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))
        self.pending += FakeSerial.respond(bytes(data))

    def flush(self) -> None:
        pass

    def read(self, size: int) -> bytes:
        chunk, self.pending = self.pending[:size], self.pending[size:]
        return chunk

    def close(self) -> None:
        self.is_open = False


class FakeCanMessage:
    def __init__(self, arbitration_id=0, is_extended_id=False, is_fd=False, data=b""):
        self.arbitration_id = arbitration_id
        self.is_extended_id = is_extended_id
        self.is_fd = is_fd
        self.data = bytes(data)
        # python-can 把经典帧的数据补齐到 8 字节
        self.data = self.data.ljust(64 if is_fd else 8, b"\x00")


class FakeCanBus:
    """假 CAN 总线：记录发出的帧；reply() 根据发出的帧给出待接收的帧序列。"""

    reply = staticmethod(lambda message: [])

    def __init__(self) -> None:
        self.sent: list[FakeCanMessage] = []
        self.incoming: list[FakeCanMessage] = []

    def send(self, message, timeout=None) -> None:
        self.sent.append(message)
        self.incoming.extend(FakeCanBus.reply(message))

    def recv(self, timeout=None):
        return self.incoming.pop(0) if self.incoming else None

    def shutdown(self) -> None:
        pass


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "action-transfer.db")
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


@pytest.fixture()
def serial_module(monkeypatch):
    """注入假 serial 模块，并把串口接收的轮询间隔压到毫秒级保持测试快速。"""
    import testsystem.protocols as protocols_module

    module = types.ModuleType("serial")
    module.Serial = FakeSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    monkeypatch.setattr(protocols_module, "SERIAL_POLL_INTERVAL_S", 0.005)
    FakeSerial.instances = []
    FakeSerial.respond = staticmethod(lambda data: b"")
    return module


@pytest.fixture()
def can_module(monkeypatch):
    bus = FakeCanBus()
    module = types.ModuleType("can")
    module.Bus = lambda **kwargs: bus
    module.Message = FakeCanMessage
    monkeypatch.setitem(sys.modules, "can", module)
    FakeCanBus.reply = staticmethod(lambda message: [])
    return bus


def script(actions: list[dict], protocol: str = "tcp", timeout_ms: int = 3000) -> dict:
    return {
        "schema_version": 1, "name": "动作级数据转换", "product_model": "XFER-1", "variables": {},
        "steps": [{
            "id": "step", "name": "通讯测试项", "protocol": protocol, "timeout_ms": timeout_ms,
            "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


def start_run(admin: TestClient, definition: dict, sn: str) -> str:
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_action_transfer"}, json={"definition": definition})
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


def run_item(admin: TestClient, definition: dict, sn: str) -> dict:
    run = wait_run_finished(admin, start_run(admin, definition, sn))
    assert len(run["items"]) == 1
    return run["items"][0]


def point_tcp_item_at(admin: TestClient, port: int) -> None:
    """把内置 TCP 通讯项指向本地模拟设备（下发/响应仍是默认的文本格式）。"""
    config = {**DEFAULT_PROTOCOL_CONFIGS["tcp"], "host": "127.0.0.1", "port": port, "timeout_ms": 1000}
    saved = admin.put("/api/protocols/tcp", json={"config": config})
    assert saved.status_code == 200, saved.text


# ---------- 十进制：动作里设置的类型 / 字节序 / 缩放覆盖通讯配置 ----------


def test_decimal_action_settings_override_text_comm_item(admin: TestClient) -> None:
    """通讯项是文本格式；动作里选十进制后，收发都按动作里设置的类型 / 字节序 / 缩放进行。"""
    server = DeviceServer(lambda data: [data])  # 原样回显
    point_tcp_item_at(admin, server.port)
    try:
        item = run_item(admin, script([
            {"type": "set", "variable": "value", "value": 120},
            {
                "type": "request", "data": "${value}", "save_as": "result",
                "send_mode": "decimal", "receive_mode": "decimal",
                "codec": {"send_type": "uint16", "send_byte_order": "little", "send_scale": 10,
                          "receive_type": "uint16", "receive_byte_order": "little", "receive_offset": 0,
                          "receive_length": 0, "receive_scale": 0.01},
            },
            {"type": "print", "value": "${result}", "label": "解析结果"},
            {"type": "assert", "actual": "${result}", "operator": "equals", "expected": 12},
        ]), "XFER-DEC-1")
        assert item["status"] == "PASS", item
        assert server.received == [bytes.fromhex("B004")]  # 120 × 10 = 1200，小端 uint16
        assert item["prints"] == [{"label": "解析结果", "value": "12.0", "attempt": 1}]
    finally:
        server.close()


def test_without_action_settings_the_comm_item_config_is_used(admin: TestClient) -> None:
    """老流程（没有 send_mode / receive_mode）：按通讯项配置收发，行为与以前一致。"""
    server = DeviceServer(lambda data: [b"WORLD" if data == b"HELLO" else b"?"])
    point_tcp_item_at(admin, server.port)
    try:
        item = run_item(admin, script([
            {"type": "request", "data": "HELLO", "encoding": "text", "save_as": "reply"},
            {"type": "assert", "actual": "${reply}", "operator": "equals", "expected": "WORLD"},
        ]), "XFER-OLD-1")
        assert item["status"] == "PASS", item
        assert server.received == [b"HELLO"]
        # 显式选“沿用通讯配置”与不填等价
        item = run_item(admin, script([{
            "type": "request", "data": "HELLO", "encoding": "text", "send_mode": "config", "receive_mode": "config",
            "save_as": "reply",
        }, {"type": "assert", "actual": "${reply}", "operator": "equals", "expected": "WORLD"}]), "XFER-OLD-2")
        assert item["status"] == "PASS", item
    finally:
        server.close()


def test_text_json_and_hex_modes(admin: TestClient) -> None:
    server = DeviceServer(lambda data: [b'{"state":"Idle"}' if data.startswith(b'{"cmd"') else data])
    point_tcp_item_at(admin, server.port)
    try:
        # JSON 下发、HEX 响应（诊断用）：十六进制文本可直接断言
        item = run_item(admin, script([{
            "type": "request", "data": {"cmd": 1}, "send_mode": "json", "receive_mode": "hex", "save_as": "raw",
        }, {"type": "assert", "actual": "${raw}", "operator": "contains", "expected": "7B 22 73"}]), "XFER-JSON-1")
        assert item["status"] == "PASS", item
        assert item["actual"] == '{"state":"Idle"}'.encode().hex(" ").upper()
        # 旧版 encoding 字段在十进制模式下不再抢优先级
        item = run_item(admin, script([{
            "type": "request", "data": "513", "encoding": "text", "send_mode": "decimal",
            "codec": {"send_type": "uint16", "send_byte_order": "little"}, "receive_mode": "hex", "save_as": "raw",
        }, {"type": "assert", "actual": "${raw}", "operator": "equals", "expected": "01 02"}], protocol="tcp"), "XFER-JSON-2")
        assert item["status"] == "PASS", item
        assert server.received[-1] == bytes.fromhex("0102")
    finally:
        server.close()


def test_send_and_receive_actions_use_their_own_settings(admin: TestClient) -> None:
    """“仅发送”只带下发设置，“等待接收”只带响应设置；两者分开填写。"""
    server = DeviceServer(lambda data: [b"\x00\x2A" if data == bytes.fromhex("0102") else b"?"])
    point_tcp_item_at(admin, server.port)
    try:
        item = run_item(admin, script([
            {"type": "send", "data": "1,2", "send_mode": "decimal", "codec": {"send_type": "uint8"}},
            {"type": "receive", "save_as": "answer", "receive_mode": "decimal",
             "codec": {"receive_type": "uint16", "receive_byte_order": "big"}},
            {"type": "assert", "actual": "${answer}", "operator": "equals", "expected": 42},
        ]), "XFER-SR-1")
        assert item["status"] == "PASS", item
        assert server.received == [bytes.fromhex("0102")]
    finally:
        server.close()


# ---------- 结构化帧：按字段表组帧下发，响应按字段拆分 ----------


def test_frame_send_and_field_parse_over_tcp(admin: TestClient) -> None:
    server = DeviceServer(lambda data: [device_reply() if data.startswith(bytes.fromhex("AA55")) else b"?"])
    point_tcp_item_at(admin, server.port)
    try:
        item = run_item(admin, script([
            {"type": "set", "variable": "cmd", "value": 1},
            {"type": "request", "send_mode": "frame", "frame": DEMO_FRAME,
             "receive_mode": "fields", "parse": PARSE_SPEC, "save_as": "resp"},
            {"type": "print", "value": "${resp}", "label": "拆分结果"},
            {"type": "assert", "actual": "${resp.status}", "operator": "equals", "expected": 1},
            {"type": "assert", "actual": "${resp.voltage}", "operator": "between", "expected": [12.2, 12.4]},
            {"type": "assert", "actual": "${resp.raw_hex}", "operator": "contains", "expected": "AA 55 00 01"},
        ]), "XFER-FRAME-1")
        assert item["status"] == "PASS", item
        assert server.received == [bytes.fromhex("AA550001007B7B")]
        printed = item["prints"][0]
        assert printed["label"] == "拆分结果" and '"status": 1' in printed["value"] and '"voltage": 12.3' in printed["value"]
        assert [entry["passed"] for entry in item["assertions"]] == [True, True, True]
    finally:
        server.close()


def test_field_parse_failure_reports_the_raw_response(admin: TestClient) -> None:
    """帧头不符 / 校验不符：测试项失败，消息说明原因，实际值为收到的原始数据（HEX）。"""
    wrong_header = DeviceServer(lambda data: [device_reply(header=bytes.fromhex("55AA"))])
    point_tcp_item_at(admin, wrong_header.port)
    try:
        item = run_item(admin, script([
            {"type": "set", "variable": "cmd", "value": 1},
            {"type": "request", "send_mode": "frame", "frame": DEMO_FRAME, "receive_mode": "fields",
             "parse": PARSE_SPEC, "save_as": "resp"},
        ]), "XFER-FRAME-2")
        assert item["status"] == "FAIL", item
        assert "响应拆分失败：响应帧头不符：期望 AA 55，实际 55 AA" in item["message"]
        assert item["actual"] == device_reply(header=bytes.fromhex("55AA")).hex(" ").upper()
    finally:
        wrong_header.close()

    bad_checksum = DeviceServer(lambda data: [device_reply()[:-2] + b"\x00\x00"])
    point_tcp_item_at(admin, bad_checksum.port)
    try:
        item = run_item(admin, script([
            {"type": "set", "variable": "cmd", "value": 1},
            {"type": "request", "send_mode": "frame", "frame": DEMO_FRAME, "receive_mode": "fields",
             "parse": PARSE_SPEC, "save_as": "resp"},
        ]), "XFER-FRAME-3")
        assert item["status"] == "FAIL", item
        computed = crc16(bytes.fromhex("0001007B"), "modbus").to_bytes(2, "big").hex(" ").upper()
        assert f"响应拆分失败：响应校验不符：按 crc16_modbus 计算得 {computed}，帧内为 00 00" in item["message"]
        assert item["actual"] == "AA 55 00 01 00 7B 00 00"
    finally:
        bad_checksum.close()


def test_frame_build_failure_fails_the_step(admin: TestClient) -> None:
    """组帧出错（变量未定义 / 数值超范围）：测试项失败并说明是哪个字段，不发出任何数据。"""
    server = DeviceServer(lambda data: [b"?"])
    point_tcp_item_at(admin, server.port)
    try:
        item = run_item(admin, script([
            {"type": "request", "send_mode": "frame", "receive_mode": "fields", "parse": PARSE_SPEC, "save_as": "resp",
             "frame": {"fields": DEMO_FRAME["fields"][:2]}},
        ]), "XFER-FRAME-4")
        assert item["status"] == "FAIL", item
        assert item["message"] == "组帧失败：第 2 个字段引用的变量 cmd 未定义"
        assert server.received == []
    finally:
        server.close()


def test_frame_over_serial_returns_as_soon_as_the_reply_is_complete(admin: TestClient, serial_module) -> None:
    """串口：收到应答、线上安静一小段时间后就返回，不再等满超时——后面的断言才不会撞上测试项超时。"""
    FakeSerial.respond = staticmethod(lambda data: device_reply() if data.startswith(bytes.fromhex("AA55")) else b"")
    item = run_item(admin, script([
        {"type": "set", "variable": "cmd", "value": 2},
        {"type": "request", "send_mode": "frame", "frame": DEMO_FRAME, "receive_mode": "fields",
         "parse": PARSE_SPEC, "save_as": "resp"},
        {"type": "assert", "actual": "${resp.voltage}", "operator": "equals", "expected": 12.3},
    ], protocol="serial", timeout_ms=2000), "XFER-SERIAL-1")
    assert item["status"] == "PASS", item
    assert item["duration_ms"] < 1000, item  # 以前会读满 2000 ms 再以“超过超时限制”失败
    assert FakeSerial.instances[0].written == [bytes.fromhex("AA550002007B7C")]


def test_can_actions_use_their_own_ids(admin: TestClient, can_module) -> None:
    """CAN：动作里填了发送 / 响应 ID 就用它，没填的动作用通讯配置里的（0x701 → 应答 ID 0x709）。"""

    def reply(message: FakeCanMessage) -> list[FakeCanMessage]:
        # 先来一帧无关 ID 的报文（应被过滤），再用“请求 ID + 8”应答：0x002A = 42
        return [
            FakeCanMessage(arbitration_id=0x7B1, data=b"\xff"),
            FakeCanMessage(arbitration_id=message.arbitration_id + 8, data=b"\x00\x2A"),
        ]

    FakeCanBus.reply = staticmethod(reply)
    decimal = {"send_type": "uint8", "receive_type": "uint16", "receive_byte_order": "big", "receive_length": 2}
    item = run_item(admin, script([
        {"type": "request", "data": "7", "can_id": "0x702", "response_id": "0x70A", "save_as": "a",
         "send_mode": "decimal", "receive_mode": "decimal", "codec": decimal},
        {"type": "request", "data": "8", "save_as": "b",
         "send_mode": "decimal", "receive_mode": "decimal", "codec": decimal},
        {"type": "assert", "actual": "${a}", "operator": "equals", "expected": 42},
        {"type": "assert", "actual": "${b}", "operator": "equals", "expected": 42},
    ], protocol="can"), "XFER-CAN-1")
    assert item["status"] == "PASS", item
    assert [hex(message.arbitration_id) for message in can_module.sent] == ["0x702", "0x701"]
    assert [message.data[:1] for message in can_module.sent] == [b"\x07", b"\x08"]


def test_simulator_ignores_binary_settings(admin: TestClient) -> None:
    """内置仿真器只按文本应答：选了十进制 / 文本模式也不报错，应答仍是文本。"""
    item = run_item(admin, script([
        {"type": "request", "data": "AT+VERSION?", "send_mode": "text", "receive_mode": "text", "save_as": "version"},
        {"type": "assert", "actual": "${version}", "operator": "equals", "expected": "1.0.0"},
    ], protocol="simulator"), "XFER-SIM-1")
    assert item["status"] == "PASS", item


def test_transfer_settings_work_in_control_flow_scripts(admin: TestClient) -> None:
    """v2 控制流的测试节点（含循环体内）同样支持动作级数据转换。"""
    server = DeviceServer(lambda data: [device_reply()])
    point_tcp_item_at(admin, server.port)
    try:
        definition = {
            "schema_version": 2, "name": "控制流数据转换", "product_model": "XFER-2", "variables": {"cmd": 1}, "subflows": {},
            "steps": [{
                "type": "loop", "id": "loop", "name": "循环读取", "count": 2,
                "steps": [{
                    "type": "test", "id": "node_frame", "name": "读取状态", "protocol": "tcp", "on_fail": "stop",
                    "actions": [
                        {"type": "request", "send_mode": "frame", "frame": DEMO_FRAME,
                         "receive_mode": "fields", "parse": PARSE_SPEC, "save_as": "resp"},
                        {"type": "assert", "actual": "${resp.voltage}", "operator": "equals", "expected": 12.3},
                    ],
                }],
            }],
        }
        run = wait_run_finished(admin, start_run(admin, definition, "XFER-V2-1"))
        assert run["status"] == "PASS", run
        assert [item["status"] for item in run["items"]] == ["PASS", "PASS"]
        assert server.received == [bytes.fromhex("AA550001007B7B")] * 2
    finally:
        server.close()
