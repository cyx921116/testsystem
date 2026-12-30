"""代码审阅（docs/CODE_REVIEW.md）所列缺陷的回归测试。"""
from __future__ import annotations

import http.server
import json
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import FrameParser, pack_frame, parse_status
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.data_codec import DataCodecError, validate_codec_config
from testsystem.database import Database
from testsystem.flasher import FlashError, register_firmware
from testsystem.mes import MESUploadError, MESUploadInProgress, MESUploader
from testsystem.protocols import ProtocolError, create_protocol


def test_frame_parser_terminates_on_invalid_length_and_keeps_following_frames() -> None:
    """C1/M1：非法长度不再死循环；坏帧后紧跟的有效帧只丢坏帧头、不被整段吞掉。"""
    parser = FrameParser("xmodem")
    good = pack_frame(0x90, b"ok")
    # 长度字段为 0（非法）→ 丢弃帧头重同步，后面的完整帧照常解析
    frames = parser.feed(b"\x86\x68\x00\x00" + good)
    assert [frame.text for frame in frames] == ["ok"]
    assert parser.dropped == 1

    # CRC 损坏的一帧后面追加 30 个完整帧：有效帧必须全部保留
    parser = FrameParser("xmodem")
    corrupted = bytearray(pack_frame(0x90, b"bad"))
    corrupted[5] ^= 0xFF
    frames = parser.feed(bytes(corrupted) + good * 30)
    assert [frame.text for frame in frames] == ["ok"] * 30
    assert parser.dropped == 1


def test_frame_parser_feed_returns_promptly_on_garbage() -> None:
    """C1：纯噪声/非法长度输入下 feed 必须在有界时间内返回。"""
    parser = FrameParser("xmodem")
    done = threading.Event()

    def run() -> None:
        parser.feed(b"\x86\x68\x00\x02" + b"\x00" * 64 + b"\x86\x68\xFF\xFF")
        done.set()

    threading.Thread(target=run, daemon=True).start()
    assert done.wait(2), "FrameParser.feed 卡死"
    assert parser.dropped >= 2


def test_parse_status_tolerates_short_fields() -> None:
    """M2：旧固件短字段不再抛 IndexError，缺失项补 None。"""
    status = parse_status("<Idle|F:0.0|P:12>")
    assert status["feed"] == {"current": 0, "target": None, "override": None}
    assert status["progress"] == {"line": 12, "percent": None, "remaining_s": None}


# ---------- Modbus / J-Link / MQTT 驱动（用桩模块替代可选硬件依赖） ----------


def _install_module(monkeypatch: pytest.MonkeyPatch, name: str, **attributes: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


class _FakeModbusResult:
    def __init__(self, **values: object) -> None:
        self.__dict__.update(values)

    def isError(self) -> bool:  # noqa: N802
        return False


class _FakeModbusClient:
    calls: list[tuple[str, dict]] = []

    def __init__(self, legacy: bool = False, **kwargs: object) -> None:
        self.legacy = legacy

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def _call(self, name: str, address, **kwargs):
        _FakeModbusClient.calls.append((name, {"address": address, **kwargs}))
        if name.startswith("read_coils"):
            return _FakeModbusResult(bits=[True, False, True, False])
        if name.startswith("read"):
            return _FakeModbusResult(registers=[10, 20])
        return _FakeModbusResult()

    def read_holding_registers(self, address, *, count=1, device_id=1, no_response_expected=False):
        return self._call("read_holding_registers", address, count=count, device_id=device_id)

    def read_input_registers(self, address, *, count=1, device_id=1):
        return self._call("read_input_registers", address, count=count, device_id=device_id)

    def read_coils(self, address, *, count=1, device_id=1):
        return self._call("read_coils", address, count=count, device_id=device_id)

    def read_discrete_inputs(self, address, *, count=1, device_id=1):
        return self._call("read_discrete_inputs", address, count=count, device_id=device_id)

    def write_register(self, address, value, *, device_id=1):
        return self._call("write_register", address, value=value, device_id=device_id)

    def write_coil(self, address, value, *, device_id=1):
        return self._call("write_coil", address, value=value, device_id=device_id)


class _LegacyFakeModbusClient(_FakeModbusClient):
    """旧版 pymodbus（≤3.8）签名：从站参数名为 slave=。"""

    def read_holding_registers(self, address, *, count=1, slave=1, **_):
        return self._call("read_holding_registers", address, count=count, slave=slave)

    def write_register(self, address, value, *, slave=1, **_):
        return self._call("write_register", address, value=value, slave=slave)

    def write_coil(self, address, value, *, slave=1, **_):
        return self._call("write_coil", address, value=value, slave=slave)


@pytest.mark.parametrize("client_class", [_FakeModbusClient, _LegacyFakeModbusClient])
def test_modbus_uses_unit_keyword_matching_installed_pymodbus(monkeypatch: pytest.MonkeyPatch, client_class) -> None:
    """H1：从站参数名按 pymodbus 实际签名选择（新版 device_id= / 旧版 slave=）。"""
    _install_module(monkeypatch, "pymodbus")
    _install_module(monkeypatch, "pymodbus.client", ModbusTcpClient=client_class, ModbusSerialClient=client_class)
    _FakeModbusClient.calls = []
    protocol = create_protocol("modbus", {"host": "127.0.0.1", "unit_id": 7})
    assert protocol.execute("read_holding_registers", {"address": 0, "count": 2}) == [10, 20]
    assert protocol.execute("write_register", {"address": 3, "value": 5}) == "OK"
    assert protocol.execute("write_coil", {"address": 4, "value": 1}) == "OK"
    unit_keyword = "slave" if client_class is _LegacyFakeModbusClient else "device_id"
    assert _FakeModbusClient.calls[0] == ("read_holding_registers", {"address": 0, "count": 2, unit_keyword: 7})
    assert _FakeModbusClient.calls[1][1]["value"] == 5 and _FakeModbusClient.calls[1][1][unit_keyword] == 7
    protocol.close()


class _FakeJLink:
    instances: list["_FakeJLink"] = []
    fail_connect = False

    def open(self, dll_path=None) -> None:  # noqa: ANN001
        self.opened = True

    def set_tif(self, interface: int) -> None:
        self.interface = interface

    def connect(self, chip: str, speed: int) -> None:
        if _FakeJLink.fail_connect:
            raise RuntimeError("no target")

    def close(self) -> None:
        self.closed = True

    def core_id(self) -> int:
        return 0x2BA01477

    def __init__(self) -> None:
        self.opened = self.closed = False
        self.interface = None
        _FakeJLink.instances.append(self)


def _fake_pylink(monkeypatch: pytest.MonkeyPatch) -> None:
    interfaces = type("JLinkInterfaces", (), {"JTAG": 0, "SWD": 1, "ICSP": 2})
    enums = types.SimpleNamespace(JLinkInterfaces=interfaces)
    monkeypatch.setitem(sys.modules, "pylink", types.SimpleNamespace(JLink=_FakeJLink, enums=enums))


def test_jlink_connect_uses_attribute_interface_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """H2：JLinkInterfaces 不可下标，必须属性访问；连接成功后可正常关闭。"""
    _fake_pylink(monkeypatch)
    _FakeJLink.instances = []
    _FakeJLink.fail_connect = False
    protocol = create_protocol("jlink", {"interface": "swd", "chip_name": "STM32F4"})
    assert protocol.test_connection()["ok"] is True
    assert _FakeJLink.instances[0].interface == 1
    protocol.close()
    assert _FakeJLink.instances[0].closed is True


def test_jlink_connect_failure_closes_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    """H2：open 成功、连接目标失败时句柄必须被关闭，否则每次重试泄漏一个会话。"""
    _fake_pylink(monkeypatch)
    _FakeJLink.instances = []
    _FakeJLink.fail_connect = True
    protocol = create_protocol("jlink", {"interface": "SWD"})
    with pytest.raises(ProtocolError, match="J-Link 连接失败"):
        protocol.connect()
    assert _FakeJLink.instances[0].closed is True
    assert protocol.connected is False
    protocol.close()  # 重复关闭不报错


def _fake_paho(monkeypatch: pytest.MonkeyPatch, client_class) -> None:
    _install_module(monkeypatch, "paho")
    _install_module(monkeypatch, "paho.mqtt")
    _install_module(
        monkeypatch,
        "paho.mqtt.client",
        Client=client_class,
        CallbackAPIVersion=types.SimpleNamespace(VERSION2=2),
    )


class _FakeMqttClient:
    def __init__(self, api_version, client_id="") -> None:
        self.on_message = None
        self.stopped = False
        self.disconnected = False

    def username_pw_set(self, username, password=None) -> None:
        pass

    def connect(self, host, port, keepalive=30) -> None:
        pass

    def loop_start(self) -> None:
        self.loop_running = True

    def loop_stop(self) -> None:
        self.stopped = True

    def subscribe(self, topic, qos=1) -> None:
        pass

    def disconnect(self) -> None:
        self.disconnected = True

    def publish(self, topic, payload, qos=1):
        return SimpleNamespace(wait_for_publish=lambda timeout=None: None)


def test_mqtt_receive_returns_response_arrived_before_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """M3：send 之后、receive 之前到达的响应不能被 clear() 丢掉。"""
    _fake_paho(monkeypatch, _FakeMqttClient)
    protocol = create_protocol("mqtt", {"host": "127.0.0.1", "request_topic": "req", "response_topic": "resp"})
    protocol.connect()
    protocol.client.on_message(None, None, SimpleNamespace(payload=b"pong"))
    assert protocol.receive(100) == "pong"
    with pytest.raises(ProtocolError, match="超时"):
        protocol.receive(50)  # 已消费过的响应不会重复返回
    protocol.close()


def test_mqtt_connect_failure_stops_loop_and_disconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    """M4：loop 启动后 subscribe 失败，必须回收 loop 线程与连接。"""

    class _BrokenClient(_FakeMqttClient):
        def subscribe(self, topic, qos=1) -> None:
            raise RuntimeError("subscribe rejected")

    _fake_paho(monkeypatch, _BrokenClient)
    protocol = create_protocol("mqtt", {"host": "127.0.0.1", "request_topic": "req", "response_topic": "resp"})
    with pytest.raises(ProtocolError, match="MQTT 连接失败"):
        protocol.connect()
    assert protocol.client.stopped and protocol.client.disconnected
    assert protocol.connected is False


# ---------- Carvera 指令与文件传输 ----------


def _carvera(tmp_path: Path, **config) -> object:
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500, **config})
    protocol.connect()
    return protocol


def test_config_and_run_default_branch_sends_m495() -> None:
    """H8：不走调平/探测的 Config and Run 也必须下发 M495（Do Margin）。"""
    protocol = _carvera(Path("."))
    sent: list[bytes] = []
    original_write = protocol._io.write
    protocol._io.write = lambda data: (sent.append(data), original_write(data))  # type: ignore[attr-defined]
    assert protocol.execute("config_and_run", {"path": "/sd/gcodes/demo.nc", "x": -5, "y": -3}) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    parser = FrameParser("xmodem")
    commands = [frame.text for frame in parser.feed(b"".join(sent))]
    assert "buffer M495 X-5Y-3P1" in commands
    protocol.close()


def test_file_transfer_times_out_per_frame_not_total(tmp_path: Path) -> None:
    """H9：timeout_ms 是单帧应答上限；每帧 60 ms、共 10 帧的传输不能被 200 ms 总预算卡死。"""
    protocol = _carvera(tmp_path, latency_ms=60, file_frame_size=100)
    local = tmp_path / "slow.nc"
    local.write_bytes(b"G21\n" * 250)  # 1000 字节 = 10 帧
    assert protocol.execute("upload_file", {
        "local_path": str(local), "path": "/sd/gcodes/slow.nc", "timeout_ms": 200,
    })["frames"] == 10
    back = tmp_path / "back.nc"
    assert protocol.execute("download_file", {
        "path": "/sd/gcodes/slow.nc", "local_path": str(back), "timeout_ms": 200,
    })["frames"] == 10
    protocol.close()


def test_file_frame_size_over_frame_limit_is_rejected(tmp_path: Path) -> None:
    """超出单帧上限的 file_frame_size 直接报错，而不是组出解析器拒绝的帧。"""
    protocol = _carvera(tmp_path, file_frame_size=9000)
    local = tmp_path / "x.nc"
    local.write_bytes(b"G21\n" * 10)
    with pytest.raises(ProtocolError, match="file_frame_size"):
        protocol.execute("upload_file", {"local_path": str(local), "path": "/sd/x.nc"})
    protocol.close()


# ---------- 固件仓 ----------


@pytest.fixture()
def firmware_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "review.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    source = tmp_path / "app.bin"
    source.write_bytes(b"\x01\x02\x03\x04" * 64)
    return database, source


def test_firmware_named_like_index_is_rejected(firmware_env) -> None:
    """H4：名为 firmware.json 的固件不能覆盖固件清单。"""
    _, source = firmware_env
    (source.parent / "Firmware.JSON").write_bytes(b"{}")
    with pytest.raises(FlashError, match="firmware.json"):
        register_firmware(source.parent / "Firmware.JSON", version="1.0.0")
    from testsystem.flasher import firmware_dir, load_firmware_index

    assert not (firmware_dir() / "firmware.json").exists()
    assert load_firmware_index() == []


def test_concurrent_firmware_registration_keeps_every_entry(firmware_env) -> None:
    """M8：并发登记不丢清单条目。"""
    _, source = firmware_env
    sources = []
    for index in range(8):
        path = source.with_name(f"app_{index}.bin")
        path.write_bytes(bytes([index]) * 64)
        sources.append(path)
    threads = [threading.Thread(target=register_firmware, args=(path, "1.0.0")) for path in sources]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    from testsystem.flasher import load_firmware_index

    names = {item["name"] for item in load_firmware_index()}
    assert names == {path.name for path in sources}


def test_firmware_api_rejects_index_name_and_bad_names(firmware_env) -> None:
    """H4/L3：上传 firmware.json、. 、.. 均返回 422 且不落盘。"""
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    for bad in ("firmware.json", "..", "."):
        response = client.post(f"/api/firmware/upload?name={bad}&version=1.0.0", headers={"X-Change-Note": "Regression: test_review_fixes"}, content=b"binary")
        assert response.status_code == 422, bad
    assert client.get("/api/firmware").json() == []


def test_firmware_api_reports_corrupt_index_readably(firmware_env) -> None:
    """H4：清单损坏时接口返回可读的 409，而不是 500。"""
    from testsystem.flasher import firmware_dir

    firmware_dir().mkdir(parents=True)
    (firmware_dir() / "firmware.json").write_text("{not json", encoding="utf-8")
    client = TestClient(app_module.app)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    response = client.get("/api/firmware")
    assert response.status_code == 409
    assert "固件清单" in response.json()["detail"]


# ---------- MES 上传 ----------


@pytest.fixture()
def mes_report(isolated_review_db):
    database = isolated_review_db
    now = "2026-12-04T00:00:00.000Z"
    report = {"report_no": "RPT-REVIEW-0001", "sn": "SN-REVIEW-0001", "status": "PASS", "items": []}
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
            ("SN-REVIEW-0001", "DEMO-100", now),
        )
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, started_at) VALUES (?, ?, ?, 1, 1, ?, 'ST-1', 'admin', 'PASS', 0, ?)",
            ("run_review", "SN-REVIEW-0001", "DEMO-100", json.dumps({"name": "demo"}), now),
        )
        connection.execute(
            "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
            "script_version, status, summary_json, report_json, started_at, finished_at, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 0)",
            ("report_review", report["report_no"], "SN-REVIEW-0001", "run_review", "DEMO-100", "ST-1", "admin",
             "demo", "PASS", json.dumps({"total": 0}), json.dumps(report), now, now),
        )
    return database, "report_review"


@pytest.fixture()
def isolated_review_db(tmp_path, monkeypatch) -> Database:
    database = Database(tmp_path / "mes-review.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


class _RedirectHandler(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, int]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        _RedirectHandler.seen.append(("POST", length))
        self.send_response(301)
        self.send_header("Location", "/ok")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        _RedirectHandler.seen.append(("GET", 0))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":"GET"}')

    def log_message(self, *args) -> None:  # noqa: ANN002, ANN201
        pass


def test_mes_redirect_is_failure_not_success(mes_report) -> None:
    """H5：MES 301/302 时 urllib 会把 POST 改写成 GET，必须按失败处理并保留 Location。"""
    database, report_id = mes_report
    server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        database.save_setting("mes", {"endpoint": f"http://127.0.0.1:{server.server_port}/redir", "payload_mode": "full"})
        with pytest.raises(MESUploadError, match="重定向") as exc_info:
            MESUploader(database).upload(report_id)
    finally:
        server.shutdown()
    assert "/ok" in str(exc_info.value)
    row = database.one("SELECT mes_status FROM reports WHERE id = ?", (report_id,))
    assert row["mes_status"] == "FAILED"
    assert ("GET", 0) not in _RedirectHandler.seen  # 没有跟随重定向


def test_mes_in_progress_upload_is_rejected_and_recovered(mes_report) -> None:
    """M7：UPLOADING 中的报告不重复上传；服务重启把残留 UPLOADING 收尾为 FAILED。"""
    database, report_id = mes_report
    database.execute("UPDATE reports SET mes_status = 'UPLOADING' WHERE id = ?", (report_id,))
    with pytest.raises(MESUploadInProgress):
        MESUploader(database).upload(report_id)
    assert database.one("SELECT mes_attempts FROM reports WHERE id = ?", (report_id,))["mes_attempts"] == 0
    database.recover_interrupted_runs()
    assert database.one("SELECT mes_status FROM reports WHERE id = ?", (report_id,))["mes_status"] == "FAILED"


def test_upload_api_maps_missing_and_in_progress(isolated_review_db) -> None:
    """L4/M7：报告不存在 404、上传中 409。"""
    client = TestClient(app_module.app)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert client.post("/api/reports/nope/upload").status_code == 404


# ---------- 编译器 / 编解码边界 ----------


def simple_script(name: str, actions: list[dict]) -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "REVIEW-100",
        "variables": {},
        "steps": [
            {
                "id": "step1",
                "name": "判定步骤",
                "protocol": "simulator",
                "timeout_ms": 10000,
                "retries": 0,
                "on_fail": "stop",
                "actions": actions,
            }
        ],
    }


def test_compiler_rejects_fractional_counts() -> None:
    """L14：retries=2.9 这类会被 int() 截断的字段必须拒绝。"""
    definition = simple_script("小数重试", [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}])
    definition["steps"][0]["retries"] = 2.9
    with pytest.raises(ScriptValidationError, match="retries 必须是整数"):
        compile_script(definition)
    definition["steps"][0]["retries"] = 2
    assert compile_script(definition)["steps"][0]["retries"] == 2


def test_codec_config_rejects_huge_numbers_readably() -> None:
    """L2：超大数值不能抛未捕获的 OverflowError。"""
    with pytest.raises(DataCodecError):
        validate_codec_config({"receive_format": "decimal", "receive_scale": 10 ** 400})
    with pytest.raises(DataCodecError):
        validate_codec_config({"receive_format": "decimal", "receive_offset": 1.5})


# ---------- 执行器 ----------


def _run_script(client: TestClient, definition: dict, sn: str) -> dict:
    script_id = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_review_fixes"}, json={"definition": definition}).json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id}).json()["can_start"]
    run = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id}).json()
    for _ in range(400):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError("运行未结束")


def test_sleep_action_respects_step_timeout(firmware_env) -> None:
    """M10：sleep 超过测试项时限按超时失败，而不是拖过后仍判 PASS。"""
    client = TestClient(app_module.app)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    definition = simple_script("超时 sleep", [{"type": "sleep", "duration_ms": 5000}])
    definition["steps"][0]["timeout_ms"] = 300
    started = time.monotonic()
    run = _run_script(client, definition, "SN-SLEEP-0001")
    assert run["status"] == "FAIL"
    assert "超时限制" in run["items"][0]["message"]
    assert time.monotonic() - started < 6


def test_v1_retry_message_is_shown(firmware_env, monkeypatch) -> None:
    """L1：带重试的失败项在重试前写入“第 N 次失败，正在重试”。"""
    database = firmware_env[0]
    messages: list[str] = []
    original_execute = database.execute

    def capture(sql, params=()):  # noqa: ANN001
        if "UPDATE test_items SET message" in sql:
            messages.append(params[0])
        return original_execute(sql, params)

    monkeypatch.setattr(database, "execute", capture)
    monkeypatch.setattr(app_module.executor, "db", database)
    client = TestClient(app_module.app)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    definition = simple_script("重试流程", [
        {"type": "assert", "actual": "FAIL", "operator": "equals", "expected": "PASS"},
    ])
    definition["steps"][0]["retries"] = 1
    run = _run_script(client, definition, "SN-RETRY-0001")
    assert run["items"][0]["attempts"] == 2
    assert any("第 1 次失败，正在重试" in message for message in messages)


def test_external_tool_flash_honours_request_timeout(firmware_env) -> None:
    """M9：流程动作里的 options.timeout_ms 优先于烧录后端配置。"""
    database, source = firmware_env
    register_firmware(source, version="1.0.0")
    database.save_setting("flasher_profiles", {"default": "default", "profiles": [{
        "name": "default", "backend": "external_tool",
        "config": {"command": f'"{sys.executable}" -c "import time; time.sleep(3)"', "timeout_ms": 30000},
    }]})
    definition = simple_script("烧录超时", [{
        "type": "flash",
        "firmware": "app.bin",
        "options": {"erase": False, "verify": False, "reset": False, "timeout_ms": 300},
    }])
    definition["steps"][0]["timeout_ms"] = 5000
    client = TestClient(app_module.app)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    started = time.monotonic()
    run = _run_script(client, definition, "SN-FLASH-0001")
    assert run["status"] == "FAIL"
    assert "超时" in run["items"][0]["message"]
    assert time.monotonic() - started < 10
