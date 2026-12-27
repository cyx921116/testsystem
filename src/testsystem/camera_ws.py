"""通过设备摄像头 WebSocket（ws://host:82/ws_video）抓取一帧完整 JPEG。

设备内置 Web UI 与前端 CameraLiveView 共用同一通道：握手后发文本 start_stream，
设备持续推二进制帧（每帧一张完整 JPEG）。同一时刻设备只服务一个观众，抓完即关闭连接。
仅用标准库实现 RFC 6455 客户端握手与分帧，不引入第三方依赖。
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct
import time

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME_BYTES = 32 * 1024 * 1024
_MAX_HEADER_BYTES = 16 * 1024


class CameraWsError(RuntimeError):
    """摄像头 WebSocket 连接、握手或取帧失败；stage 区分 connect（TCP 未连上）与 stream（握手/取流阶段）。"""

    def __init__(self, message: str, *, stage: str = "stream") -> None:
        super().__init__(message)
        self.stage = stage


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise CameraWsError("等待摄像头画面超时：未收到完整的 JPEG 图像帧")
    return left


def _recv_exact(sock: socket.socket, size: int, deadline: float, buf: bytearray) -> bytes:
    while len(buf) < size:
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(min(65536, size - len(buf)))
        if not chunk:
            raise CameraWsError("摄像头 WebSocket 连接在取帧过程中被设备关闭")
        buf.extend(chunk)
    out = bytes(buf[:size])
    del buf[:size]
    return out


def _send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", n))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _read_frame(sock: socket.socket, deadline: float, buf: bytearray) -> tuple[bool, int, bytes]:
    b0, b1 = _recv_exact(sock, 2, deadline, buf)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", _recv_exact(sock, 2, deadline, buf))
    elif length == 127:
        (length,) = struct.unpack(">Q", _recv_exact(sock, 8, deadline, buf))
    if length > _MAX_FRAME_BYTES:
        raise CameraWsError(f"摄像头帧长度异常（{length} 字节，超出上限 {_MAX_FRAME_BYTES}）")
    mask = _recv_exact(sock, 4, deadline, buf) if masked else b""
    payload = _recv_exact(sock, length, deadline, buf) if length else b""
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def _handshake(sock: socket.socket, host: str, port: int, path: str, deadline: float, buf: bytearray) -> None:
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii")
    sock.sendall(request)
    resp = bytearray(buf)
    buf.clear()
    while b"\r\n\r\n" not in resp:
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(4096)
        if not chunk:
            raise CameraWsError("摄像头 WebSocket 握手被设备提前断开")
        resp.extend(chunk)
        if len(resp) > _MAX_HEADER_BYTES:
            raise CameraWsError("摄像头 WebSocket 握手响应头异常过大")
    head_bytes, rest = bytes(resp).split(b"\r\n\r\n", 1)
    buf.extend(rest)
    head = head_bytes.decode("latin-1")
    lines = head.split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or parts[1] != "101":
        raise CameraWsError(f"摄像头 WebSocket 握手未返回 101（设备回：{lines[0]}）")
    expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
    accept = ""
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "sec-websocket-accept":
            accept = value.strip()
            break
    if accept != expected:
        raise CameraWsError("摄像头 WebSocket 握手校验失败（Sec-WebSocket-Accept 不匹配）")


def extract_jpeg(data: bytes, min_bytes: int = 512) -> bytes | None:
    """从二进制消息中提取完整 JPEG（允许前后带少量封装字节），不完整或过小返回 None。"""
    start = data.find(b"\xff\xd8")
    end = data.rfind(b"\xff\xd9")
    if start < 0 or end < start + 2:
        return None
    jpg = data[start:end + 2]
    if len(jpg) < min_bytes:
        return None
    return jpg


def jpeg_size(jpg: bytes) -> tuple[int, int]:
    """读取 JPEG SOF 段的宽高（读不到返回 (0, 0)）。"""
    i = 2
    n = len(jpg)
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while i + 4 <= n:
        if jpg[i] != 0xFF:
            i += 1
            continue
        while i < n and jpg[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = jpg[i]
        i += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", jpg[i:i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in sof_markers and seg_len >= 7:
            h, w = struct.unpack(">HH", jpg[i + 3:i + 7])
            return w, h
        if marker == 0xDA:
            break
        i += seg_len
    return 0, 0


def fetch_camera_jpeg(
    host: str,
    port: int = 82,
    *,
    path: str = "/ws_video",
    timeout_ms: int = 15000,
    skip_frames: int = 1,
    min_bytes: int = 512,
    start_cmd: str = "start_stream",
) -> tuple[bytes, int]:
    """连摄像头 WebSocket 抓一帧新 JPEG，返回 (jpeg_bytes, 已收二进制帧数)；抓完立即关闭连接。

    skip_frames：先丢弃的最开始几帧有效 JPEG（避开建流初始缓冲旧帧，默认丢 1 帧取第 2 帧）。
    """
    host = str(host or "").strip()
    if not host:
        raise CameraWsError("缺少设备摄像头 IP（host）")
    port = int(port or 82)
    if not 1 <= port <= 65535:
        raise CameraWsError(f"摄像头端口不合法：{port}")
    path = str(path or "/ws_video")
    if not path.startswith("/"):
        raise CameraWsError(f"WebSocket 路径必须以 / 开头：{path}")
    skip = max(0, int(skip_frames or 0))
    min_len = max(64, int(min_bytes or 512))
    deadline = time.monotonic() + max(1000, int(timeout_ms or 15000)) / 1000.0

    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((host, port), timeout=min(3.0, _remaining(deadline)))
    except socket.timeout as exc:
        raise CameraWsError(
            f"连接或读取摄像头 WebSocket 超时（{host}:{port}）：请确认已连接机器 WiFi 热点且摄像头未被其它页面占用",
            stage="connect",
        ) from exc
    except OSError as exc:
        raise CameraWsError(f"无法连接摄像头 WebSocket（{host}:{port}）：{exc}", stage="connect") from exc
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf: bytearray = bytearray()
        _handshake(sock, host, port, path, deadline, buf)
        _send_frame(sock, 0x1, start_cmd.encode("utf-8"))

        fragments: list[bytes] = []
        frag_opcode = 0
        binary_seen = 0
        jpeg_seen = 0
        while True:
            fin, opcode, payload = _read_frame(sock, deadline, buf)
            if opcode == 0x8:
                raise CameraWsError("摄像头 WebSocket 被设备主动关闭（可能有其它窗口正在观看画面）")
            if opcode == 0x9:
                _send_frame(sock, 0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                if fin:
                    msg_opcode, data = opcode, payload
                else:
                    fragments, frag_opcode = [payload], opcode
                    continue
            elif opcode == 0x0 and frag_opcode:
                fragments.append(payload)
                if not fin:
                    continue
                msg_opcode, data = frag_opcode, b"".join(fragments)
                fragments, frag_opcode = [], 0
            else:
                continue
            if msg_opcode != 0x2:
                continue
            binary_seen += 1
            jpg = extract_jpeg(data, min_len)
            if jpg is None:
                continue
            jpeg_seen += 1
            if jpeg_seen <= skip:
                continue
            return jpg, binary_seen
    except CameraWsError:
        raise
    except socket.timeout as exc:
        raise CameraWsError(
            f"连接或读取摄像头 WebSocket 超时（{host}:{port}）：请确认已连接机器 WiFi 热点且摄像头未被其它页面占用",
            stage="stream",
        ) from exc
    except OSError as exc:
        raise CameraWsError(f"摄像头 WebSocket 通讯中断（{host}:{port}）：{exc}", stage="stream") from exc
    finally:
        if sock is not None:
            try:
                sock.settimeout(0.3)
                _send_frame(sock, 0x8, struct.pack(">H", 1000))
            except OSError:
                pass
            sock.close()
