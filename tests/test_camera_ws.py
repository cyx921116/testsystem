"""camera_ws 标准库 WebSocket 抓帧与 camera_snapshot 自动保存测试（本地模拟 RFC 6455 服务端）。"""
from __future__ import annotations

import base64
import hashlib
import socket
import struct
import threading
from pathlib import Path

import pytest

from testsystem.camera_ws import CameraWsError, extract_jpeg, fetch_camera_jpeg, jpeg_size
from testsystem.protocols import ProtocolError, _SIM_CAMERA_JPEG_B64, create_protocol

JPEG_FRAME = base64.b64decode(_SIM_CAMERA_JPEG_B64)
JPEG_ALT = JPEG_FRAME[:40] + b"ALT" + JPEG_FRAME[40:]


def _server_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0) | opcode
    n = len(payload)
    if n < 126:
        head = bytes([b0, n])
    elif n <= 0xFFFF:
        head = bytes([b0, 126]) + struct.pack(">H", n)
    else:
        head = bytes([b0, 127]) + struct.pack(">Q", n)
    return head + payload


def _read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    def exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("client closed")
            buf.extend(chunk)
        return bytes(buf)

    b0, b1 = exact(2)
    n = b1 & 0x7F
    if n == 126:
        (n,) = struct.unpack(">H", exact(2))
    elif n == 127:
        (n,) = struct.unpack(">Q", exact(8))
    mask = exact(4) if b1 & 0x80 else b""
    data = exact(n) if n else b""
    if mask:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return b0 & 0x0F, data


class _FakeCamServer:
    def __init__(self) -> None:
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = int(self.srv.getsockname()[1])
        self.start_cmd = b""
        self.opcodes: list[int] = []
        self.error: Exception | None = None
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        try:
            self.srv.settimeout(8)
            conn, _ = self.srv.accept()
            conn.settimeout(5)
            with conn:
                req = bytearray()
                while b"\r\n\r\n" not in req:
                    req.extend(conn.recv(1024))
                key = ""
                for line in bytes(req).decode("latin-1").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
                )
                op, payload = _read_client_frame(conn)
                self.opcodes.append(op)
                self.start_cmd = payload

                conn.sendall(_server_frame(0x1, b"status-text"))
                conn.sendall(_server_frame(0x9, b"ping-data"))
                tiny = b"\xff\xd8" + b"x" * 100 + b"\xff\xd9"
                conn.sendall(_server_frame(0x2, tiny))
                wrapped = b"HDR" + JPEG_ALT + b"TAIL"
                mid = len(wrapped) // 2
                conn.sendall(_server_frame(0x2, wrapped[:mid], fin=False))
                conn.sendall(_server_frame(0x0, wrapped[mid:], fin=True))
                for offset in range(0, len(JPEG_FRAME), 3000):
                    conn.sendall(_server_frame(0x2, JPEG_FRAME[offset:offset + 3000]))

                while True:
                    try:
                        op, _ = _read_client_frame(conn)
                    except (ConnectionError, socket.timeout, OSError):
                        break
                    self.opcodes.append(op)
                    if op == 0x8:
                        break
        except Exception as exc:
            self.error = exc
        finally:
            self.srv.close()

    def close(self) -> None:
        self._t.join(timeout=5)


def test_fetch_camera_jpeg_handles_text_ping_fragments_and_skip() -> None:
    server = _FakeCamServer()
    try:
        jpg, binary_seen = fetch_camera_jpeg("127.0.0.1", server.port, skip_frames=1, min_bytes=512, timeout_ms=5000)
        assert jpg == JPEG_FRAME
        assert binary_seen == 3
        assert jpeg_size(jpg) == (64, 48)
    finally:
        server.close()
    assert server.error is None, server.error
    assert server.start_cmd == b"start_stream"
    assert 0xA in server.opcodes, f"客户端应回复 pong：{server.opcodes}"
    assert 0x8 in server.opcodes, f"抓完应发送 close 帧释放摄像头观众：{server.opcodes}"


def test_fetch_camera_jpeg_connect_failure_raises_clear_error() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free_port = int(s.getsockname()[1])
    s.close()
    with pytest.raises(CameraWsError, match="无法连接摄像头|连接或读取摄像头 WebSocket 超时"):
        fetch_camera_jpeg("127.0.0.1", free_port, timeout_ms=1000)


def test_extract_jpeg_requires_complete_and_min_size() -> None:
    assert extract_jpeg(b"\xff\xd8incomplete", 10) is None
    assert extract_jpeg(JPEG_FRAME, len(JPEG_FRAME) + 1) is None
    assert extract_jpeg(b"xx" + JPEG_FRAME + b"yy", 512) == JPEG_FRAME


def test_camera_snapshot_real_mode_saves_sn_tail_without_transport_connect(tmp_path, monkeypatch) -> None:
    server = _FakeCamServer()
    p = create_protocol("carvera", {"transport": "tcp", "timeout_ms": 1000})

    def forbidden_connect() -> None:
        raise AssertionError("camera_snapshot 不应连接串口/TCP 指令通道")

    monkeypatch.setattr(p, "connect", forbidden_connect)
    try:
        res = p.execute("camera_snapshot", {
            "host": "127.0.0.1", "port": server.port, "sn": "A1SA012601R0100017",
            "save_dir": str(tmp_path), "skip_frames": 1, "open_file": False, "timeout_ms": 5000,
        })
    finally:
        server.close()
    assert res["ok"] is True and res["filename"] == "0100017.jpg" and res["opened"] is False
    saved = Path(res["path"])
    assert saved == tmp_path / "0100017.jpg" and saved.read_bytes() == JPEG_FRAME
    assert res["width"] == 64 and res["height"] == 48
    assert server.error is None, server.error


def test_camera_snapshot_error_guards(tmp_path) -> None:
    sim = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 1000})
    with pytest.raises(ProtocolError, match="缺少 sn"):
        sim.execute("camera_snapshot", {"sn": "", "save_dir": str(tmp_path)})
    with pytest.raises(ProtocolError, match="SN 无效"):
        sim.execute("camera_snapshot", {"sn": "null", "save_dir": str(tmp_path)})
    with pytest.raises(ProtocolError, match="模拟失败"):
        sim.execute("camera_snapshot", {"sn": "A1SA0001", "save_dir": str(tmp_path), "simulate_fail": True})

    real = create_protocol("carvera", {"transport": "tcp", "timeout_ms": 1000})
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free_port = int(s.getsockname()[1])
    s.close()
    with pytest.raises(ProtocolError, match="自动抓取失败"):
        real.execute("camera_snapshot", {
            "host": "127.0.0.1", "port": free_port, "sn": "A1SA012601R0100017",
            "save_dir": str(tmp_path), "open_file": False, "timeout_ms": 800,
        })
