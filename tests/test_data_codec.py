from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from testsystem.data_codec import DataCodecError, decode_payload, encode_payload, validate_codec_config
from testsystem.database import Database
from testsystem.protocols import BaseProtocol, ProtocolError, TcpProtocol


@pytest.mark.parametrize(
    ("value_type", "byte_order", "expected"),
    [
        ("uint16", "big", b"\x12\x34"),
        ("uint16", "little", b"\x34\x12"),
        ("int16", "big", b"\x12\x34"),
        ("uint32", "big", b"\x00\x00\x12\x34"),
    ],
)
def test_decimal_encoding_uses_configured_type_and_byte_order(
    value_type: str, byte_order: str, expected: bytes
) -> None:
    config = {"send_format": "decimal", "send_type": value_type, "send_byte_order": byte_order}
    assert encode_payload("4660", config) == expected


def test_decimal_encoding_supports_lists_and_scaling() -> None:
    config = {
        "send_format": "decimal",
        "send_type": "uint16",
        "send_byte_order": "big",
        "send_scale": 0.01,
    }
    assert encode_payload("1200, 2500", config) == b"\x00\x0c\x00\x19"


def test_decimal_decoding_supports_offset_length_and_scaling() -> None:
    config = {
        "receive_format": "decimal",
        "receive_type": "uint16",
        "receive_byte_order": "big",
        "receive_offset": 1,
        "receive_length": 4,
        "receive_scale": 0.01,
    }
    assert decode_payload(b"\xff\x04\xb0\x09\xc4\x00", config) == [12.0, 25.0]


def test_decimal_decoding_returns_scalar_for_single_value() -> None:
    config = {"receive_format": "decimal", "receive_type": "int16", "receive_byte_order": "big"}
    assert decode_payload(b"\xff\x9c", config) == -100


def test_non_decimal_input_is_rejected() -> None:
    config = {"send_format": "decimal", "send_type": "uint16", "send_byte_order": "big"}
    with pytest.raises(DataCodecError, match="仅支持十进制数值"):
        encode_payload("0x701", config)


def test_protocol_request_uses_shared_codec() -> None:
    class LoopbackProtocol(BaseProtocol):
        def __init__(self, config: dict):
            super().__init__(config)
            self.written = b""

        def send(self, data, encoding=None) -> None:
            self.written = self.encode_data(data, encoding)

        def receive(self, timeout_ms: int = 1000, size: int = 4096):
            return self.decode_data(self.written)

    protocol = LoopbackProtocol({
        "send_format": "decimal",
        "send_type": "uint16",
        "send_byte_order": "little",
        "receive_format": "decimal",
        "receive_type": "uint16",
        "receive_byte_order": "little",
    })
    assert protocol.request(1200) == 1200
    assert protocol.written == b"\xb0\x04"


def test_legacy_hex_action_remains_compatible() -> None:
    assert encode_payload("01 03 00 00", {}, "hex") == b"\x01\x03\x00\x00"


def test_invalid_codec_configuration_is_rejected() -> None:
    with pytest.raises(DataCodecError, match="响应偏移"):
        validate_codec_config({
            "receive_format": "decimal",
            "receive_type": "uint16",
            "receive_byte_order": "big",
            "receive_offset": -1,
        })


def test_legacy_protocol_config_is_preserved_and_extended(tmp_path) -> None:
    database = Database(tmp_path / "migration.db")
    database.initialize()
    legacy = {"arbitration_id": "0x701", "response_format": "hex", "timeout_ms": 2500}
    database.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'can'", (json.dumps(legacy),))

    database.initialize()
    migrated = json.loads(database.one("SELECT config_json FROM protocol_configs WHERE name = 'can'")["config_json"])
    assert migrated["arbitration_id"] == "0x701"
    assert migrated["timeout_ms"] == 2500
    assert migrated["send_format"] == "decimal"
    assert migrated["receive_format"] == "hex"


def test_tcp_protocol_applies_decimal_codec_to_real_socket() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(3)
    port = server.getsockname()[1]
    received: list[bytes] = []

    def respond() -> None:
        connection, _ = server.accept()
        with connection:
            received.append(connection.recv(2))
            connection.sendall(b"\x04\xb0")
        server.close()

    thread = threading.Thread(target=respond)
    thread.start()
    protocol = TcpProtocol({
        "host": "127.0.0.1",
        "port": port,
        "timeout_ms": 1000,
        "read_size": 2,
        "send_format": "decimal",
        "send_type": "uint16",
        "send_byte_order": "big",
        "receive_format": "decimal",
        "receive_type": "uint16",
        "receive_byte_order": "big",
        "receive_scale": 0.01,
    })
    try:
        result = protocol.request(1200, timeout_ms=1000)
    finally:
        protocol.close()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert received == [b"\x04\xb0"]
    assert result == 12.0


# ---------- 短包与字符编码：配置了期望就必须兑现（审阅 M5/M10/R1） ----------


def test_decode_payload_requires_configured_length() -> None:
    """M5：配置了 receive_length 就必须收满，半包不再静默按短数据解析。"""
    config = {"receive_format": "decimal", "receive_type": "uint16", "receive_byte_order": "big"}
    assert decode_payload(b"\x12\x34\xab\xcd", {**config, "receive_length": 4}) == [4660, 43981]
    with pytest.raises(DataCodecError, match="数据不足"):
        decode_payload(b"\x12\x34", {**config, "receive_length": 4})
    # 没配长度保持原行为：整包按类型解包
    assert decode_payload(b"\x12\x34", config) == 4660


def test_invalid_charset_is_a_configuration_error() -> None:
    """M10：无效字符编码保存时被拦下，运行期也包装成可读的配置错误而不是 LookupError。"""
    with pytest.raises(DataCodecError, match="字符编码不支持"):
        encode_payload("OK", {"encoding": "not-a-real-codec", "send_format": "text"})
    with pytest.raises(DataCodecError, match="字符编码不支持"):
        decode_payload(b"OK", {"encoding": "not-a-real-codec", "receive_format": "text"})
    with pytest.raises(DataCodecError, match="字符编码不支持"):
        validate_codec_config({"encoding": "not-a-real-codec"})


def _tcp_device(action: object) -> tuple[socket.socket, int, threading.Thread]:
    """起一个一次性的本机 TCP 假设备：action(connection) 决定怎么应答。"""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(3)
    port = server.getsockname()[1]

    def run() -> None:
        try:
            connection, _ = server.accept()
            with connection:
                action(connection)
        except OSError:
            pass
        finally:
            server.close()

    thread = threading.Thread(target=run)
    thread.start()
    return server, port, thread


def test_tcp_receive_loops_until_expected_size() -> None:
    """R1：配置了期望字节数的 receive 循环读满——TCP 一次 recv 可能只是半包。"""

    def respond(connection: socket.socket) -> None:
        connection.sendall(b"\x04\xb0")
        time.sleep(0.15)
        connection.sendall(b"\x07\xd0")
        time.sleep(0.3)

    _, port, thread = _tcp_device(respond)
    protocol = TcpProtocol({
        "host": "127.0.0.1", "port": port, "timeout_ms": 2000, "read_size": 2,
        "receive_format": "decimal", "receive_type": "uint16", "receive_byte_order": "big", "receive_scale": 0.01,
    })
    try:
        assert protocol.receive(timeout_ms=2000, size=4) == [12.0, 20.0]
    finally:
        protocol.close()
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_tcp_receive_timeout_with_partial_data_reports_received_bytes() -> None:
    """R1：期望字节数没收满就超时时，报清“期望多少、实收多少”，而不是静默返回半包。"""

    def respond(connection: socket.socket) -> None:
        connection.sendall(b"\x04\xb0")
        time.sleep(1.0)

    _, port, thread = _tcp_device(respond)
    protocol = TcpProtocol({
        "host": "127.0.0.1", "port": port, "timeout_ms": 400, "read_size": 2,
        "receive_format": "decimal", "receive_type": "uint16", "receive_byte_order": "big",
    })
    try:
        # receive 一连接，假设备立即发 2 字节；期望 4 字节读不满，300ms 后按超时报告实收数量
        with pytest.raises(ProtocolError, match="期望 4 字节，实际收到 2 字节"):
            protocol.receive(timeout_ms=300, size=4)
    finally:
        protocol.close()
        thread.join(timeout=3)
    assert not thread.is_alive()
