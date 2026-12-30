"""SAD350 光栅尺通讯（封装在 Modbus 协议类型下，预置通讯项“光栅尺通讯”）。

覆盖：
- 文档帧格式与 CRC16-Modbus（0x41 大端 / 0x43 小端 / 0x45 多轴 / 0x42 清零）；
- 全部中文操作名与中文键十进制解析；
- 残帧/噪声重同步、CRC 错重试、连续一致稳定读取、清零回读校验；
- ModbusProtocol 的 sad350 模式路由与测试连接；
- 预置通讯项入库、流程编译与整场运行（含 ${结果.中文键} 断言）；
- 前端操作下拉表与后端中文操作名一一对应。
"""
from __future__ import annotations

import importlib.machinery
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.comm_resources import resource_key
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.protocol_definitions import PRESET_COMM_ITEMS, describe_comm_config
from testsystem.protocols import ModbusProtocol, ProtocolError, create_protocol
from testsystem.sad350 import (
    CLEAR,
    INDEX_MAIN,
    READ_BIG,
    READ_LITTLE,
    READ_MULTI,
    SAD350_OPERATIONS,
    Sad350Error,
    Sad350Link,
    build_request,
    parse_response,
    split_frame,
)

ROOT = Path(__file__).resolve().parents[1]
CONSTANTS_TS = ROOT / "src" / "testsystem" / "frontend" / "src" / "lib" / "constants.ts"
ACTION_FIELDS_VUE = ROOT / "src" / "testsystem" / "frontend" / "src" / "flow" / "ActionFields.vue"


def document_crc(data: bytes) -> int:
    """文档给出的 __CRC_RTU 参考实现（独立于业务代码，用来核对请求/应答帧的 CRC 字节序）。"""
    crc = 0xFFFF
    for char in data:
        crc ^= char
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame(device_id: int, command: int, payload: bytes = b"", index: int = INDEX_MAIN) -> bytes:
    body = bytes((device_id, command, index, len(payload))) + payload
    return body + document_crc(body).to_bytes(2, "little")


def coord_payload(status: int, x: int, y: int, z: int, *, little: bool = False) -> bytes:
    import struct

    order = "<" if little else ">"
    return struct.pack(order + "Iiii", status, x, y, z)


def multi_payload(status: int, *values: int) -> bytes:
    import struct

    return struct.pack(">I", status) + struct.pack(f">{len(values)}i", *values)


class _FakeSerial:
    """可编排应答的假串口：write 时调用 responder(请求帧) 生成应答，read 按 chunk_size 分片吐出。"""

    instances: list["_FakeSerial"] = []
    responder: Any = None
    chunk_size: int = 0
    raise_on_write = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.is_open = True
        self.written: list[bytes] = []
        self._rx = bytearray()
        type(self).instances.append(self)

    def write(self, data: bytes) -> int:
        if type(self).raise_on_write:
            raise OSError("write failed")
        self.written.append(bytes(data))
        reply = type(self).responder(bytes(data)) if type(self).responder else b""
        if reply:
            self._rx.extend(reply)
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, size: int) -> bytes:
        if not self._rx:
            return b""
        count = min(size, len(self._rx))
        if type(self).chunk_size:
            count = min(count, type(self).chunk_size)
        chunk = bytes(self._rx[:count])
        del self._rx[:count]
        return chunk

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        self.is_open = False


@pytest.fixture()
def fake_serial(monkeypatch: pytest.MonkeyPatch):
    _FakeSerial.instances = []
    _FakeSerial.responder = None
    _FakeSerial.chunk_size = 0
    _FakeSerial.raise_on_write = False
    module = types.ModuleType("serial")
    module.__spec__ = importlib.machinery.ModuleSpec("serial", loader=None)
    module.Serial = _FakeSerial
    monkeypatch.setitem(sys.modules, "serial", module)
    return _FakeSerial


def make_link(responder: Any, **overrides: Any) -> Sad350Link:
    _FakeSerial.responder = responder
    config = {
        "mode": "sad350",
        "serial_port": "COM9",
        "baudrate": 9600,
        "unit_id": 1,
        "timeout_ms": 120,
        "retries": 1,
        "stable_reads": 1,
        "clear_readback": True,
        "frame_gap_ms": 0,
        **overrides,
    }
    return Sad350Link(config)


# ---------- 组帧/解析 ----------


def test_build_request_matches_document_crc_and_layout() -> None:
    read = build_request(1, READ_BIG, INDEX_MAIN)
    assert read == bytes((1, 0x41, 0x64, 0x00)) + document_crc(bytes((1, 0x41, 0x64, 0x00))).to_bytes(2, "little")
    assert read.hex(" ").upper() == "01 41 64 00 7B 0C"

    clear_x = build_request(1, CLEAR, ord("X"))
    assert clear_x == bytes((1, 0x42, 0x58, 0x00)) + document_crc(bytes((1, 0x42, 0x58, 0x00))).to_bytes(2, "little")
    with pytest.raises(Sad350Error, match="0~252"):
        build_request(253, READ_BIG, INDEX_MAIN)


def test_parse_0x41_big_endian_decodes_decimal_numbers_with_chinese_keys() -> None:
    status = 0x1 | (0x1 << 1) | (2 << 8) | (3 << 12) | (4 << 16) | (5 << 20) | (6 << 24)
    result = parse_response(frame(1, READ_BIG, coord_payload(status, 1234, -567, 890)), 1, READ_BIG)
    assert result == {
        "状态字": status,
        "单位": 1,
        "直径": 1,
        "X轴小数位": 2,
        "Y轴小数位": 3,
        "Z轴小数位": 4,
        "U轴小数位": 5,
        "W轴小数位": 6,
        "轴数": 3,
        "X轴坐标": 12.34,
        "X轴原始值": 1234,
        "X轴显示值": 12.34,
        "Y轴坐标": -0.567,
        "Y轴原始值": -567,
        "Y轴显示值": -0.567,
        "Z轴坐标": 0.089,
        "Z轴原始值": 890,
        "Z轴显示值": 0.089,
    }
    assert all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in result.values())


def test_parse_0x43_little_endian_matches_big_endian_values() -> None:
    status = 0x1 | (2 << 8) | (3 << 12)
    result = parse_response(frame(1, READ_LITTLE, coord_payload(status, 1234, -567, 890, little=True)), 1, READ_LITTLE)
    assert (result["X轴坐标"], result["Y轴坐标"], result["Z轴坐标"]) == (12.34, -0.567, 890)
    assert (result["X轴原始值"], result["Y轴原始值"], result["Z轴原始值"]) == (1234, -567, 890)
    assert (result["X轴小数位"], result["Y轴小数位"], result["Z轴小数位"]) == (2, 3, 0)


def test_parse_0x45_multi_axis_uses_length_to_determine_axes() -> None:
    status = (2 << 8) | (3 << 12) | (4 << 16) | (5 << 20) | (6 << 24)
    five = parse_response(frame(1, READ_MULTI, multi_payload(status, 1, 2, 3, 4, 5)), 1, READ_MULTI)
    assert five["轴数"] == 5
    assert [five[f"{axis}轴原始值"] for axis in "XYZUW"] == [1, 2, 3, 4, 5]
    assert [five[f"{axis}轴坐标"] for axis in "XYZUW"] == [0.01, 0.002, 0.0003, 0.00004, 0.000005]
    assert five["U轴显示值"] == 0.00004
    assert five["W轴显示值"] == 0.000005

    three = parse_response(frame(1, READ_MULTI, multi_payload(status, 10, 20, 30)), 1, READ_MULTI)
    assert three["轴数"] == 3 and three["Z轴原始值"] == 30 and three["Z轴坐标"] == 0.003
    assert "U轴坐标" not in three and "W轴坐标" not in three


def test_parse_rejects_bad_crc_header_and_length() -> None:
    good = frame(1, READ_BIG, coord_payload(0, 1, 2, 3))
    bad_crc = good[:-1] + bytes((good[-1] ^ 0xFF,))
    with pytest.raises(Sad350Error, match="CRC"):
        parse_response(bad_crc, 1, READ_BIG)
    with pytest.raises(Sad350Error, match="设备 ID"):
        parse_response(good, 2, READ_BIG)
    with pytest.raises(Sad350Error, match="功能码"):
        parse_response(good, 1, READ_LITTLE)
    wrong_index = bytes((1, READ_BIG, 0x65, 16)) + coord_payload(0, 1, 2, 3)
    with pytest.raises(Sad350Error, match="索引地址"):
        split_frame(wrong_index + document_crc(wrong_index).to_bytes(2, "little"), device_id=1, command=READ_BIG)
    short_payload = bytes((1, READ_BIG, INDEX_MAIN, 4)) + bytes(4)
    with pytest.raises(Sad350Error, match="数据长度"):
        split_frame(short_payload + document_crc(short_payload).to_bytes(2, "little"), device_id=1, command=READ_BIG)


# ---------- 串口链路：重试/稳定/清零回读 ----------


def test_link_resyncs_garbage_prefix_and_fragmented_response(fake_serial) -> None:
    response = frame(1, READ_BIG, coord_payload(0, 0x11223344, -2, 3))
    _FakeSerial.chunk_size = 3
    link = make_link(lambda _req: b"\xAA\xBB\xCC\x01\x02" + response)
    assert link.run("读取X轴坐标") == 0x11223344
    assert link.run("读取全部坐标（0x41 大端）")["Y轴显示值"] == -2
    link.close()


def test_link_retries_after_bad_crc_then_succeeds(fake_serial) -> None:
    state = {"count": 0}

    def responder(_req: bytes) -> bytes:
        state["count"] += 1
        good = frame(1, READ_BIG, coord_payload(0, 1234, 0, 0))
        if state["count"] == 1:
            return good[:-1] + bytes((good[-1] ^ 0xFF,))
        return good

    link = make_link(responder, retries=1)
    assert link.run("读取X轴坐标") == 1234
    assert state["count"] == 2
    # CRC 错/超时不关闭重开 USB-RS485（避免重开 DTR 抖动断联），清缓冲原串口重试即可
    assert len(_FakeSerial.instances) == 1
    assert link.is_open() is True
    link.close()


def test_stable_read_requires_consecutive_identical_values(fake_serial) -> None:
    values = [100, 100, 200, 200, 200]
    index = {"i": 0}

    def responder(_req: bytes) -> bytes:
        value = values[min(index["i"], len(values) - 1)]
        index["i"] += 1
        return frame(1, READ_BIG, coord_payload(0, value, -value, 0))

    link = make_link(responder, stable_reads=3)
    assert link.run("读取全部坐标（0x41 大端）")["X轴坐标"] == 200
    assert index["i"] == 5
    link.close()


def test_stable_read_fails_when_values_keep_changing(fake_serial) -> None:
    state = {"count": 0}

    def responder(_req: bytes) -> bytes:
        state["count"] += 1
        return frame(1, READ_BIG, coord_payload(0, state["count"], 0, 0))

    link = make_link(responder, stable_reads=3, retries=0)
    with pytest.raises(Sad350Error, match="数据不稳定"):
        link.run("读取X轴坐标")
    link.close()


def test_stable_read_action_override_can_disable_sampling(fake_serial) -> None:
    state = {"count": 0}

    def responder(_req: bytes) -> bytes:
        state["count"] += 1
        return frame(1, READ_BIG, coord_payload(0, state["count"], 0, 0))

    link = make_link(responder, stable_reads=3)
    assert link.run("读取X轴坐标", {"稳定次数": 1}) == 1
    assert state["count"] == 1
    link.close()


def test_clear_axis_writes_0x42_and_reads_back_zero(fake_serial) -> None:
    state = {"x": 1234}

    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            assert req == build_request(1, CLEAR, ord("X"))
            state["x"] = 0
            return b""
        return frame(1, READ_BIG, coord_payload(0, state["x"], 9, 10))

    link = make_link(responder)
    result = link.run("清零X轴")
    assert result == {"清零成功": 1, "回读校验": 1, "回读坐标": 0, "尝试次数": 1}
    first = _FakeSerial.instances[0]
    assert first.written[0] == build_request(1, CLEAR, ord("X"))
    assert first.written[1] == build_request(1, READ_BIG, INDEX_MAIN)
    link.close()


def test_clear_axis_retries_until_readback_is_zero(fake_serial) -> None:
    state = {"x": 1234, "clears": 0}

    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            state["clears"] += 1
            if state["clears"] >= 2:
                state["x"] = 0
            return b""
        return frame(1, READ_BIG, coord_payload(0, state["x"], 0, 0))

    link = make_link(responder, retries=1)
    result = link.run("清零X轴")
    assert result["尝试次数"] == 2 and result["回读坐标"] == 0
    link.close()


def test_clear_axis_fails_when_readback_remains_nonzero(fake_serial) -> None:
    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            return b""
        return frame(1, READ_BIG, coord_payload(0, 55, 0, 0))

    link = make_link(responder, retries=1)
    with pytest.raises(Sad350Error, match="清零X轴失败.*回读X轴坐标=55"):
        link.run("清零X轴")
    link.close()


def test_clear_without_readback_only_sends_clear(fake_serial) -> None:
    writes: list[bytes] = []

    def responder(req: bytes) -> bytes:
        writes.append(bytes(req))
        return b""

    link = make_link(responder, clear_readback=False)
    result = link.run("清零Y轴")
    assert result == {"清零成功": 1, "回读校验": 0, "尝试次数": 1}
    assert writes == [build_request(1, CLEAR, ord("Y"))]
    link.close()


def test_clear_u_axis_uses_0x45_readback_and_requires_axis(fake_serial) -> None:
    state = {"u": 9, "cleared": False}

    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            assert req == build_request(1, CLEAR, ord("U"))
            state["u"] = 0
            state["cleared"] = True
            return b""
        # 5 轴：X=1、Y=2、Z=3、U=当前值、W=5
        return frame(1, READ_MULTI, multi_payload(0, 1, 2, 3, state["u"], 5))

    link = make_link(responder)
    result = link.run("清零U轴")
    assert result["回读坐标"] == 0
    assert link.run("读取U轴坐标") == 0
    link.close()


def test_clear_u_axis_reports_when_readback_has_no_u_axis(fake_serial) -> None:
    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            return b""
        return frame(1, READ_MULTI, multi_payload(0, 1, 2, 3))

    link = make_link(responder, retries=0)
    with pytest.raises(Sad350Error, match="无法校验U轴"):
        link.run("清零U轴")
    with pytest.raises(Sad350Error, match="不包含W轴"):
        link.run("读取W轴坐标")
    link.close()


def test_single_axis_read_returns_decimal_float_using_status_decimal_places(fake_serial) -> None:
    status = (2 << 8) | (2 << 12) | (2 << 16)
    responder = lambda _req: frame(1, READ_BIG, coord_payload(status, 1234, -567, 890))
    link = make_link(responder, stable_reads=1)
    # 单值读取默认按状态字小数位换算：1234 / 10^2 = 12.34
    assert link.run("读取X轴坐标") == 12.34
    assert link.run("读取Y轴坐标") == -5.67
    assert link.run("读取Z轴坐标") == 8.9
    # 动作参数可临时返回原始整数
    assert link.run("读取X轴坐标", {"数值格式": "raw"}) == 1234
    fields = link.run("读取全部坐标（0x41 大端）")
    assert fields["X轴坐标"] == 12.34 and fields["X轴原始值"] == 1234 and fields["X轴显示值"] == 12.34
    assert fields["Y轴坐标"] == -5.67 and fields["Y轴原始值"] == -567 and fields["Y轴显示值"] == -5.67
    link.close()


def test_read_value_mode_config_raw_and_action_override_decimal(fake_serial) -> None:
    status = (3 << 8) | (3 << 12) | (3 << 16)
    responder = lambda _req: frame(1, READ_BIG, coord_payload(status, 12345, 0, -1))
    link = make_link(responder, stable_reads=1, read_value_mode="raw")
    assert link.run("读取X轴坐标") == 12345
    assert link.run("读取X轴坐标", {"数值格式": "decimal"}) == 12.345
    assert link.run("读取Y轴坐标", {"数值格式": "decimal"}) == 0.0
    assert link.run("读取Z轴坐标", {"数值格式": "decimal"}) == -0.001
    link.close()
    with pytest.raises(Sad350Error, match="read_value_mode"):
        Sad350Link({"mode": "sad350", "read_value_mode": "float"})


def test_read_decimal_zero_places_stays_integer(fake_serial) -> None:
    responder = lambda _req: frame(1, READ_BIG, coord_payload(0, 1234, -5, 0))
    link = make_link(responder, stable_reads=1)
    assert link.run("读取X轴坐标") == 1234
    assert isinstance(link.run("读取X轴坐标"), int)
    link.close()


def test_status_and_unit_operations_return_decimal_ints(fake_serial) -> None:
    status = 0x1 | 2 << 8 | 3 << 12 | 4 << 16 | 5 << 20 | 6 << 24

    def responder(_req: bytes) -> bytes:
        return frame(1, READ_BIG, coord_payload(status, 1, 2, 3))

    link = make_link(responder)
    assert link.run("读取状态字") == status
    assert link.run("读取单位") == 1
    assert link.run("读取直径标志") == 0
    decoded = link.run("读取状态解码")
    assert decoded["X轴小数位"] == 2 and decoded["状态字"] == status
    assert link.run("读取各轴小数位") == {
        "X轴小数位": 2, "Y轴小数位": 3, "Z轴小数位": 4, "U轴小数位": 5, "W轴小数位": 6,
    }
    link.close()


def test_missing_serial_port_or_invalid_params_raise_chinese_errors(fake_serial) -> None:
    link = make_link(lambda _req: frame(1, READ_BIG, coord_payload(0, 1, 2, 3)))
    with pytest.raises(Sad350Error, match="稳定次数.*不能小于 1"):
        link.run("读取X轴坐标", {"稳定次数": 0})
    with pytest.raises(Sad350Error, match="只能是是/否"):
        link.run("清零X轴", {"回读校验": "随便"})
    link.close()


# ---------- ModbusProtocol 接入 ----------


def test_modbus_protocol_sad350_mode_routes_and_test_connection(fake_serial) -> None:
    _FakeSerial.responder = lambda _req: frame(1, READ_BIG, coord_payload(0, 123, 456, 789))
    protocol = create_protocol("modbus", {
        "mode": "sad350", "serial_port": "COM9", "baudrate": 9600, "unit_id": 1,
        "timeout_ms": 120, "retries": 0, "stable_reads": 1, "frame_gap_ms": 0,
    })
    assert isinstance(protocol, ModbusProtocol)
    tested = protocol.test_connection()
    assert tested["ok"] is True and "X轴=123" in tested["message"]
    assert protocol.execute("读取X轴坐标", {}) == 123
    with pytest.raises(ProtocolError, match="光栅尺模式"):
        protocol.execute("read_holding_registers", {"address": 0, "count": 1})
    protocol.close()


def test_modbus_protocol_standard_mode_still_works_without_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        registers = [7]

        def isError(self) -> bool:
            return False

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def connect(self) -> bool:
            return True

        def close(self) -> None:
            pass

        def read_holding_registers(self, address: int, count: int, device_id: int) -> Result:
            return Result()

    pkg = types.ModuleType("pymodbus")
    pkg.__path__ = []
    sub = types.ModuleType("pymodbus.client")
    sub.ModbusSerialClient = Client
    sub.ModbusTcpClient = Client
    pkg.client = sub
    monkeypatch.setitem(sys.modules, "pymodbus", pkg)
    monkeypatch.setitem(sys.modules, "pymodbus.client", sub)
    protocol = ModbusProtocol({"mode": "tcp", "host": "127.0.0.1", "port": 502, "unit_id": 1})
    assert protocol.execute("read_holding_registers", {"address": 0, "count": 1}) == [7]
    protocol.close()


def test_resource_key_and_summary_for_sad350() -> None:
    config = {**PRESET_COMM_ITEMS["sad350"]["config"], "serial_port": "COM9"}
    assert resource_key("modbus", config) == "serial:COM9"
    summary = describe_comm_config("modbus", config)
    assert "光栅尺 SAD350 COM9 @ 9600" in summary["connection"]
    assert summary["send"] == "" and summary["receive"] == ""


# ---------- 预置通讯项 / 流程编译 / 整场运行 ----------


def test_preset_comm_item_is_seeded_and_user_config_preserved(tmp_path: Path) -> None:
    db = Database(tmp_path / "sad350.db")
    db.initialize()
    row = db.one("SELECT * FROM protocol_configs WHERE name = 'sad350'")
    assert row is not None
    assert row["protocol"] == "modbus" and row["label"] == "光栅尺通讯"
    seeded = __import__("json").loads(row["config_json"])
    assert seeded["mode"] == "sad350" and seeded["read_value_mode"] == "decimal"

    db.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'sad350'",
        ('{"mode":"sad350","serial_port":"COM7","stable_reads":5}',),
    )
    db.initialize()
    stored = __import__("json").loads(db.one("SELECT config_json FROM protocol_configs WHERE name = 'sad350'")["config_json"])
    assert stored["serial_port"] == "COM7" and stored["stable_reads"] == 5
    assert stored["retries"] == 2 and stored["read_value_mode"] == "decimal"  # 新增字段按默认值补齐


def test_flow_with_chinese_sad350_operation_compiles() -> None:
    definition = {
        "schema_version": 1,
        "name": "光栅尺流程",
        "product_model": "CI-1",
        "variables": {},
        "steps": [{
            "id": "grating",
            "name": "读取光栅尺",
            "protocol": "modbus",
            "comm": "sad350",
            "timeout_ms": 5000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "execute", "operation": "读取全部坐标（0x41 大端）", "params": {}, "save_as": "坐标"},
                {"type": "assert", "actual": "${坐标.X轴坐标}", "operator": "equals", "expected": 123},
                {"type": "execute", "operation": "清零X轴", "params": {"回读校验": True}, "save_as": "清零结果"},
                {"type": "assert", "actual": "${清零结果.清零成功}", "operator": "equals", "expected": 1},
            ],
        }],
    }
    compiled = compile_script(definition, comm_items={"sad350": "modbus"})
    assert compiled["steps"][0]["protocol"] == "modbus" and compiled["steps"][0]["comm"] == "sad350"
    assert compiled["steps"][0]["actions"][0]["operation"] == "读取全部坐标（0x41 大端）"


def test_frontend_sad350_operation_keys_match_backend() -> None:
    text = CONSTANTS_TS.read_text(encoding="utf-8")
    start = text.index("export const sad350Operations")
    body = text[text.index("{", start) + 1:text.index("};", start)]
    frontend_keys = set(re.findall(r'^\s{2}"([^"]+)":', body, flags=re.M))
    assert frontend_keys == set(SAD350_OPERATIONS)
    action_fields = ACTION_FIELDS_VUE.read_text(encoding="utf-8")
    assert "sad350Operations" in action_fields
    assert "sad350Operation" in action_fields
    assert "setSad350Param" in action_fields
    for key in ("稳定次数", "超时毫秒", "重试次数", "回读校验", "数值格式"):
        assert key in action_fields


@pytest.fixture()
def admin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_serial):
    database = Database(tmp_path / "sad350-api.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    yield client
    for session in list(app_module.executor.debug_sessions.values()):
        session.command = "stop"
        session.event.set()


def test_end_to_end_flow_run_reads_and_clears_with_chinese_keys(admin: TestClient, fake_serial) -> None:
    listed = admin.get("/api/protocols").json()
    item = next(entry for entry in listed if entry["name"] == "sad350")
    assert item["label"] == "光栅尺通讯" and item["protocol"] == "modbus" and item["builtin"] is True
    assert "光栅尺 SAD350" in item["summary"]["connection"]
    assert admin.delete("/api/protocols/sad350").status_code == 409
    assert admin.patch("/api/protocols/sad350", json={"label": "x"}).status_code == 409

    saved = admin.put("/api/protocols/sad350", json={"config": {
        **item["config"], "serial_port": "COM9", "timeout_ms": 200, "retries": 1,
        "stable_reads": 2, "frame_gap_ms": 0,
    }})
    assert saved.status_code == 200, saved.text

    state = {"x": 123, "clears": 0}

    def responder(req: bytes) -> bytes:
        if req[1] == CLEAR:
            state["clears"] += 1
            state["x"] = 0
            return b""
        return frame(1, READ_BIG, coord_payload(0, state["x"], 456, 789))

    _FakeSerial.responder = responder
    definition = {
        "schema_version": 1,
        "name": "光栅尺端到端",
        "product_model": "CI-1",
        "variables": {},
        "steps": [{
            "id": "grating",
            "name": "光栅尺坐标与清零",
            "protocol": "modbus",
            "comm": "sad350",
            "timeout_ms": 3000,
            "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "execute", "operation": "读取全部坐标（0x41 大端）", "save_as": "坐标"},
                {"type": "assert", "actual": "${坐标.X轴坐标}", "operator": "equals", "expected": 123},
                {"type": "assert", "actual": "${坐标.Y轴坐标}", "operator": "equals", "expected": 456},
                {"type": "execute", "operation": "清零X轴", "params": {"回读校验": True}, "save_as": "清零结果"},
                {"type": "assert", "actual": "${清零结果.清零成功}", "operator": "equals", "expected": 1},
                {"type": "assert", "actual": "${清零结果.回读坐标}", "operator": "equals", "expected": 0},
                {"type": "execute", "operation": "读取X轴坐标", "save_as": "清零后X"},
                {"type": "assert", "actual": "${清零后X}", "operator": "equals", "expected": 0},
            ],
        }],
    }
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_sad350_grating"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = admin.post("/api/test-runs/scan", json={"sn": "SAD350-SN-1", "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = admin.post("/api/test-runs", json={"sn": "SAD350-SN-1", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    run = None
    import time

    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        run = admin.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run is not None and run["status"] == "PASS", run
    assert state["clears"] == 1
