"""通讯硬化与 A1S 固件对齐回归测试（纯仿真/假串口，无硬件依赖）。"""
from __future__ import annotations

import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import testsystem.protocols as pm
from testsystem.carvera import (
    CMD_ESTOP,
    COMM_LOG,
    PTYPE_CTRL_MULTI,
    PTYPE_FILE_MD5,
    PTYPE_NORMAL_INFO,
    CarveraDeviceSim,
    FrameParser,
    escape_arg,
    pack_frame,
    parse_frame,
    redact_command,
    redact_params,
    shift_param,
    unescape_arg,
)
from testsystem.manual_session import ManualCarveraSession
from testsystem.protocols import CarveraProtocol, ProtocolError


class _ReactiveIO:
    """收到 write 后由回调生成上行原始字节，模拟一问一答链路（不会干扰发送前滞留帧清理）。"""

    def __init__(self, on_write):
        self.on_write = on_write
        self.written: list[bytes] = []
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self.reconnect_count = 0

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))
        chunks = self.on_write(bytes(data)) or []
        with self._lock:
            self._chunks.extend(chunks)

    def read(self, timeout_s: float) -> bytes:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            with self._lock:
                if self._chunks:
                    return self._chunks.pop(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b""
            time.sleep(min(0.005, remaining))

    def close(self) -> None:
        return None


def _make_reactive_protocol(on_write, **config) -> CarveraProtocol:
    proto = CarveraProtocol({"transport": "tcp", "host": "127.0.0.1", "tcp_port": 2222, "timeout_ms": 400, **config})
    proto.connect = lambda: None  # type: ignore[method-assign]
    proto.connected = True
    proto._io = _ReactiveIO(on_write)
    proto._variant = "xmodem"
    proto._parser = FrameParser("xmodem")
    proto._pending = []
    proto._dropped_seen = 0
    return proto


# ---------- 1. 参数转义与还原 ----------


def test_escape_and_shift_param_roundtrip() -> None:
    raw_path = r"my dir\job v2?a*!~.nc".replace("\\", "/")
    esc = escape_arg(raw_path, path=True)
    assert " " not in esc and "?" not in esc
    assert unescape_arg(esc) == raw_path
    assert escape_arg(r"a b\c?", path=False) == "a\x01b\\c\x02"  # WiFi 密码里的反斜杠不改写

    token, rest = shift_param("from\x01name.nc to\x01name.nc -e")
    assert token == "from name.nc"
    assert rest == "to\x01name.nc -e"
    dst, tail = shift_param(rest)
    assert dst == "to name.nc" and tail.strip() == "-e"

    assert redact_command("wlan My\x01AP  secret123 -e") == r"wlan My\x01AP *** -e"
    assert redact_command("wlan -d disconnect -e") == "wlan -d disconnect -e"
    assert redact_params({"ssid": "A", "password": "pw", "nested": {"token": "t", "x": 1}}) == {
        "ssid": "A", "password": "***", "nested": {"token": "***", "x": 1},
    }


def test_remote_paths_with_spaces_and_special_chars_roundtrip(tmp_path: Path) -> None:
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000})
    proto.connect()
    sim = proto._io.device
    sim.files["/sd/gcodes/my job (1).nc"] = b"G21\nG1 X5\n"
    sim.files["/sd/gcodes/job?mark.nc"] = b"G21\nG1 X6\n"

    names = {item["name"] for item in proto.execute("list_files", {"path": "/sd/gcodes"})}
    assert "my job (1).nc" in names and "job?mark.nc" in names

    out = proto.execute("download_file", {
        "path": "/sd/gcodes/my job (1).nc",
        "local_path": str(tmp_path / "dl.nc"),
        "timeout_ms": 3000,
    })
    assert Path(out["local_path"]).read_bytes() == b"G21\nG1 X5\n" and out["md5_ok"] is True

    # 上传本地带空格目标路径 → play 该路径（A1S play 静默走状态确认）→ 改名 → 删除
    local = tmp_path / "local.nc"
    local.write_bytes(b"G1 X2\n")
    up = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/up job.nc", "timeout_ms": 3000})
    assert up["size"] == 6 and sim.files["/sd/gcodes/up job.nc"] == b"G1 X2\n"

    proto.execute("play", {"path": "/sd/gcodes/up job.nc", "timeout_ms": 2000})
    proto.execute("abort", {"timeout_ms": 2000})

    proto.execute("rename", {"src": "/sd/gcodes/my job (1).nc", "dst": "/sd/gcodes/new job!.nc", "timeout_ms": 2000})
    assert "/sd/gcodes/new job!.nc" in sim.files and "/sd/gcodes/my job (1).nc" not in sim.files
    proto.execute("remove", {"path": "/sd/gcodes/new job!.nc", "timeout_ms": 2000})
    assert "/sd/gcodes/new job!.nc" not in sim.files

    # 断言真实下行帧负载里路径空格已编码成 0x01（而非裸空格切词）
    sim.files["/sd/gcodes/my dir/a.nc"] = b"G0\n"
    recorded: list[bytes] = []
    orig_write = proto._io.write

    def spy_write(data: bytes) -> None:
        recorded.append(bytes(data))
        orig_write(data)

    proto._io.write = spy_write  # type: ignore[method-assign]
    proto.execute("list_files", {"path": "/sd/gcodes/my dir", "timeout_ms": 2000})
    payloads = [parse_frame(b, "xmodem").payload.decode("utf-8") for b in recorded]
    assert "ls -s /sd/gcodes/my\x01dir" in payloads


def test_wifi_password_spaces_and_redaction(caplog) -> None:
    COMM_LOG.clear()
    caplog.set_level("DEBUG", logger="testsystem.hardware")
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000})
    proto.connect()
    sim = proto._io.device
    sim.wifi_list = "My Wifi AP,1,-40,0"
    tx_frames: list[bytes] = []
    orig_tx = proto._tx

    def spy_tx(frame: bytes, note: str) -> None:
        tx_frames.append(frame)
        orig_tx(frame, note)

    proto._tx = spy_tx  # type: ignore[method-assign]
    password = " secret pass "
    result = proto.execute("wifi_connect", {"ssid": "My Wifi AP", "password": password, "timeout_ms": 2000})
    assert result["ip"] == "192.168.4.100"

    payloads = [parse_frame(b, "xmodem").payload.decode("utf-8") for b in tx_frames if len(b) > 6 and b[4] == PTYPE_CTRL_MULTI]
    assert "wlan My\x01Wifi\x01AP \x01secret\x01pass\x01 -e" in payloads

    for entry in COMM_LOG:
        joined = f"{entry['summary']} | {entry['detail']}"
        assert "secret" not in joined
        assert "73 65 63 72 65 74" not in joined.lower()
    assert "***" in "\n".join(e["summary"] for e in COMM_LOG)
    assert "secret" not in caplog.text


# ---------- 2. 0x71 / ALARM: 帧路由与实时急停 ----------


def test_firm_ver_push_never_returned_as_command_reply() -> None:
    sim = CarveraDeviceSim()
    pushed_once = False

    def on_write(raw: bytes) -> list[bytes]:
        nonlocal pushed_once
        frames = sim.handle(parse_frame(raw, "xmodem"))
        out = [pack_frame(f.type, f.payload) for f in frames]
        if not pushed_once:
            pushed_once = True
            out.insert(0, pack_frame(pm.PTYPE_FIRM_VER, b"1.1.4"))
        return out

    proto = _make_reactive_protocol(on_write)
    reply = proto.request("version", timeout_ms=800)
    assert reply == f"version = {sim.version}"
    assert proto._pushed_version == "1.1.4"

    proto2 = _make_reactive_protocol(on_write)
    text = proto2.request("config-set sd spindle.default_rpm 12000", timeout_ms=800)
    assert "has been set to 12000" in text


def test_alarm_prefix_text_raises_except_estop_ack() -> None:
    reply_bytes = pack_frame(PTYPE_NORMAL_INFO, b"ALARM: Ctrlboard did not receive a status response from the Mainboard (RX error)\r\n")

    def on_write(_raw: bytes) -> list[bytes]:
        return [reply_bytes]

    proto = _make_reactive_protocol(on_write)
    with pytest.raises(ProtocolError, match="ALARM: Ctrlboard did not receive"):
        proto.request("version", timeout_ms=300)

    proto_grbl = _make_reactive_protocol(
        lambda _raw: [pack_frame(PTYPE_NORMAL_INFO, b"ALARM: Abort during cycle\r\n")]
    )
    assert "Abort during cycle" in proto_grbl.execute("estop", {"timeout_ms": 500})


def test_execute_estop_returns_halt_and_sim_matches() -> None:
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 1000})
    assert proto.execute("estop", {}) == "HALTED, M999 or $X to exit HALT state"
    assert proto._io.device.state == "Alarm"
    assert proto._unacked_command == ""


def test_interrupt_during_transfer_sends_no_text_abort(monkeypatch) -> None:
    proto = CarveraProtocol({"transport": "simulator"})
    proto._transfer_in_progress = True
    proto._io_holders = 1
    sent: list[str] = []
    monkeypatch.setattr(proto, "send_realtime", lambda cmd: sent.append(cmd))
    proto.interrupt(send_abort=True)
    assert sent == [] and proto._cancel_event.is_set()
    proto.begin_cleanup()
    proto.interrupt(send_abort=True)
    assert proto._cancel_event.is_set() is False  # 收尾保护清掉了取消标记
    proto.end_cleanup()


def test_grbl_style_estop_and_config_interrupt_estop(monkeypatch) -> None:
    proto = CarveraProtocol({"transport": "simulator", "interrupt_estop": True})
    proto._io_holders = 1
    sent: list[str] = []
    monkeypatch.setattr(proto, "send_realtime", lambda cmd: sent.append(cmd))
    proto.interrupt(send_abort=True)
    assert sent == [CMD_ESTOP]


# ---------- 3. UDP 发现去重与 busy 广播识别 ----------


class _FakeUDPSocket:
    def __init__(self, packets: list[tuple[bytes, tuple[str, int]]]):
        self._packets = list(packets)
        self.timeout = 0.0

    def setsockopt(self, *_args) -> None:
        pass

    def bind(self, _addr) -> None:
        pass

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def recvfrom(self, _n: int):
        if not self._packets:
            raise socket.timeout("no more")
        return self._packets.pop(0)

    def close(self) -> None:
        pass


def test_udp_discovery_dedup_by_ip_port_and_busy(monkeypatch) -> None:
    packets = [
        (b"DefaultName,10.0.0.11,2222,0,Idle", ("10.0.0.11", 3333)),
        (b"DefaultName,10.0.0.12,2222,0,Idle", ("10.0.0.12", 3333)),
        (b"WrongReportedIP,10.99.99.99,2223,1,Run", ("10.0.0.13", 3333)),
        (b"DefaultName,10.0.0.11,2222,0,Idle", ("10.0.0.11", 3333)),  # 同一台重复广播应去重
    ]
    monkeypatch.setattr(pm.socket, "socket", lambda *_a, **_k: _FakeUDPSocket(packets))

    found = pm.discover_carvera_devices(timeout_ms=100)
    assert len(found) == 3
    by_ip = {d["ip"]: d for d in found}
    assert "10.0.0.11" in by_ip and "10.0.0.12" in by_ip  # 同名不同 IP 都保留
    mismatch = by_ip["10.0.0.13"]
    assert mismatch["reported_ip"] == "10.99.99.99" and mismatch["ip_mismatch"] is True and mismatch["port"] == 2223

    monkeypatch.setattr(pm.socket, "socket", lambda *_a, **_k: _FakeUDPSocket(list(packets)))
    busy = pm.find_busy_broadcast("10.0.0.13", timeout_s=0.2)
    assert busy is not None and busy["busy"] is True


# ---------- 4. 重连幂等、代际重置与超时预算 ----------


def test_serial_midwrite_failure_does_not_duplicate(monkeypatch) -> None:
    instances = []

    class FlakySerial:
        def __init__(self, **_kwargs):
            self.is_open = True
            self.written: list[bytes] = []
            instances.append(self)

        def write(self, data: bytes):
            if len(instances) == 1:
                self.written.append(data[:4])  # 模拟只写出去半帧
                raise OSError("write failed mid-way")
            self.written.append(bytes(data))
            return len(data)

        def flush(self):
            pass

        def reset_input_buffer(self):
            pass

        def close(self):
            self.is_open = False

    fake_serial = types.ModuleType("serial")
    fake_serial.Serial = FlakySerial
    monkeypatch.setitem(sys.modules, "serial", fake_serial)
    monkeypatch.setattr(pm, "resolve_carvera_port", lambda _p: ("COM5", "test"))
    monkeypatch.setattr(pm._CarveraSerialIO, "RECONNECT_DELAYS", (0.001,))

    io = pm._CarveraSerialIO({"transport": "serial", "port": "COM5", "timeout_ms": 200})
    with pytest.raises(ProtocolError, match="未自动重发"):
        io.write(b"\x86\x68hello")
    assert len(instances) == 2 and instances[1].written == []  # 新连接上没有盲目重发
    assert io.reconnect_count == 1

    # 重连代际变化后协议层清掉旧解析器半帧与待消费队列
    proto = CarveraProtocol({"transport": "simulator"})
    proto.connect()
    proto._parser._buffer.extend(b"\x86\x68\x00")
    proto._pending.append(pm.CarveraFrame(0x90, b"stale"))
    proto._io = io
    proto._io_reconnect_seen = 0
    proto._sync_io_generation()
    assert proto._parser._buffer == bytearray() and proto._pending == []

    # 显式开启 resend_after_reconnect 可恢复旧行为
    io2 = pm._CarveraSerialIO({"transport": "serial", "port": "COM5", "resend_after_reconnect": True})
    instances[-1].is_open = False
    io2.write(b"abc")
    assert instances[-1].written == [b"abc"]


def test_deadline_starts_after_write_returns() -> None:
    proto = _make_reactive_protocol(lambda _raw: [])

    def write_then_later(data: bytes) -> None:
        time.sleep(0.2)
        proto._io.written.append(bytes(data))
        def push_later() -> None:
            time.sleep(0.1)
            proto._io._chunks.append(pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n"))
        threading.Thread(target=push_later, daemon=True).start()

    proto._io.write = write_then_later  # type: ignore[method-assign]
    # 总耗时约 0.3s；预算 0.25s 从 write 返回后起算应成功（若从写前起算会在响应到达前超时）
    assert proto.request("M5", timeout_ms=250) == "ok"


def test_tcp_nodelay_and_keepalive_set_on_socket(monkeypatch) -> None:
    calls: list[tuple[int, int, int]] = []

    class OptSocket:
        closed = False

        def setsockopt(self, level, optname, val):
            calls.append((level, optname, val))

        def close(self):
            self.closed = True

    monkeypatch.setattr(pm.socket, "create_connection", lambda *_a, **_k: OptSocket())
    io = pm._CarveraTcpIO({"host": "10.0.0.5", "tcp_port": 2222, "timeout_ms": 300})
    assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in calls
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in calls
    io.close()


# ---------- 5. 文件传输边界、MD5 复核与跳过重复上传 ----------


def test_download_short_chunk_retries_and_strict_md5(tmp_path: Path) -> None:
    content = bytes(range(256)) + b"x" * 100
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000, "file_frame_size": 128})
    proto.connect()
    sim = proto._io.device
    sim.files["/sd/gcodes/blob.nc"] = content
    sim.download_frame_size = 128

    orig_step = sim._download_step
    injected = {"done": False}

    def flaky_step(frame):
        if frame.type == pm.PTYPE_FILE_DATA and not injected["done"]:
            injected["done"] = True
            # 非末帧故意少给字节（短帧）——协议层必须重发请求而不能错位拼接
            seq = int.from_bytes(frame.payload[:4], "big")
            state = sim._download
            assert state is not None
            state["last"] = pm.CarveraFrame(pm.PTYPE_FILE_DATA, seq.to_bytes(4, "big") + b"abc")
            return [state["last"]]
        return orig_step(frame)

    sim._download_step = flaky_step  # type: ignore[method-assign]
    result = proto.execute("download_file", {"path": "/sd/gcodes/blob.nc", "local_path": str(tmp_path / "blob.nc"), "timeout_ms": 2000})
    assert Path(result["local_path"]).read_bytes() == content

    # 旁路 MD5 过期导致与内容不符：默认宽容记录 md5_ok=False，strict_md5=True 直接失败且不落坏文件
    sim.md5_store["/sd/gcodes/blob.nc"] = "0" * 32
    loose = proto.execute("download_file", {"path": "/sd/gcodes/blob.nc", "local_path": str(tmp_path / "loose.nc")})
    assert loose["md5_ok"] is False
    strict_target = tmp_path / "strict.nc"
    with pytest.raises(ProtocolError, match="strict_md5"):
        proto.execute("download_file", {
            "path": "/sd/gcodes/blob.nc", "local_path": str(strict_target), "strict_md5": True,
        })
    assert not strict_target.exists()

    with pytest.raises(ProtocolError, match="最大允许传输字节数"):
        proto.execute("download_file", {
            "path": "/sd/gcodes/blob.nc", "local_path": str(tmp_path / "limit.nc"), "max_file_bytes": 10,
        })
    with pytest.raises(ProtocolError, match="越出允许的根目录"):
        proto.execute("download_file", {
            "path": "/sd/gcodes/blob.nc", "local_path": str(tmp_path / "outside.nc"), "local_root": str(tmp_path / "jail"),
        })


def test_upload_skip_same_and_verify_md5(tmp_path: Path) -> None:
    local = tmp_path / "job.nc"
    local.write_bytes(b"G21\nG1 X10 F300\n")
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000})

    # 第一次上传带 verify_md5：真实 md5sum 复核通过
    first = proto.execute("upload_file", {
        "local_path": str(local), "path": "/sd/gcodes/job.nc", "skip_same": True, "verify_md5": True,
    })
    assert first["skipped"] is False and first["md5_ok"] is True

    # 相同内容第二次传：md5sum 与本地一致，直接跳过
    second = proto.execute("upload_file", {
        "local_path": str(local), "path": "/sd/gcodes/job.nc", "skip_same": True, "verify_md5": True,
    })
    assert second["skipped"] is True and second["frames"] == 0

    # 本地内容变更后不再跳过
    local.write_bytes(b"G21\nG1 X11 F300\n")
    third = proto.execute("upload_file", {
        "local_path": str(local), "path": "/sd/gcodes/job.nc", "skip_same": True, "verify_md5": True,
    })
    assert third["skipped"] is False and third["md5_ok"] is True

    # 模拟设备写入坏块：旁路 MD5 正确但内容坏了，verify_md5 的真实 md5sum 能抓出来
    proto.connect()
    sim = proto._io.device
    orig_finish = sim._finish_upload

    def bad_finish(data: bytes):
        # 文件默认在收尾延时后才落盘：这里让它立刻落盘，下面的坏块覆盖才不会被延时落盘冲掉
        sim.upload_finalize_delay_s = 0.0
        frames = orig_finish(data)
        sim.files["/sd/gcodes/bad.nc"] = b"corrupted!" + data[1:]
        return frames

    sim._finish_upload = bad_finish  # type: ignore[method-assign]
    with pytest.raises(ProtocolError, match="MD5 复核不一致"):
        proto.execute("upload_file", {
            "local_path": str(local), "path": "/sd/gcodes/bad.nc", "verify_md5": True,
        })

    # md5sum 查询文件不存在时走普通文本错误抛出
    with pytest.raises(ProtocolError, match="Error: file not found"):
        proto._remote_md5_hex("/sd/gcodes/missing.nc", 1000)


def test_max_upload_bytes_guard(tmp_path: Path) -> None:
    local = tmp_path / "big.nc"
    local.write_bytes(b"x" * 5000)
    proto = CarveraProtocol({"transport": "simulator"})
    with pytest.raises(ProtocolError, match="最大允许上传字节数"):
        proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/big.nc", "max_file_bytes": 100})


def test_sim_ftype_default_matches_a1s_image() -> None:
    proto = CarveraProtocol({"transport": "simulator"})
    assert proto.execute("ftype", {}) == "nc"


# ---------- 6. SN 核身与老固件识别 ----------


def test_expected_sn_checked_on_connect() -> None:
    ok = CarveraProtocol({"transport": "simulator", "expected_sn": "A1SSIM0001"})
    ok.connect()
    assert ok._sn_verified is True
    assert ok.execute("sn", {}) == "A1SSIM0001"

    bad = CarveraProtocol({"transport": "simulator", "expected_sn": "OTHER-SN"})
    with pytest.raises(ProtocolError, match="SN 核对不一致"):
        bad.connect()
    assert bad.connected is False


def test_legacy_text_firmware_probe_hint() -> None:
    def on_write(raw: bytes) -> list[bytes]:
        if raw == b"version\n":
            return [b"version = 0.9.1\r\nok\r\n"]
        return []  # 0x8668 帧一律不应答

    proto = _make_reactive_protocol(on_write)
    with pytest.raises(ProtocolError, match="老式纯文本固件"):
        proto.test_connection()


# ---------- 7. 手动会话后端非 jog 危险动作预检 ----------


def test_manual_backend_guards_non_jog_ops_and_estop_bypass() -> None:
    proto = CarveraProtocol({"transport": "simulator", "timeout_ms": 2000})
    session = ManualCarveraSession(proto, {"transport": "simulator", "timeout_ms": 2000})
    try:
        session.initialize()
        session.execute("play", {"path": "/sd/gcodes/demo.nc"})
        assert proto._last_status is not None or session.snapshot()["status"] is not None
        session._status_cache = proto.execute("status", {})
        session._status_ts = time.monotonic()

        for op, params in [
            ("change_tool", {"tool": 2}),
            ("spindle_on", {"rpm": 4000}),
            ("goto", {"target": "anchor1"}),
        ]:
            with pytest.raises(ProtocolError, match="正在运行"):
                session.execute(op, params)

        # 急停在任何时候都直通
        session.execute("estop", {})
        assert proto._io.device.state == "Alarm"
        session._status_cache = proto.execute("status", {})
        session._status_ts = time.monotonic()
        with pytest.raises(ProtocolError, match="Alarm"):
            session.execute("change_tool", {"tool": 3})
    finally:
        session.close()


# ---------- 8. FrameParser 健壮性与 Hub 自定义 CA ----------


def test_frame_parser_boundary_and_resync() -> None:
    parser = FrameParser("xmodem")
    assert parser.feed(b"\x86") == []
    frame_bytes = pack_frame(0xA2, b"G1 X1")
    assert parser.feed(b"\x68" + b"\x86\x68\xff\xff") == []  # 非法长度帧头丢弃，残余字节继续扫
    out = parser.feed(frame_bytes)
    out2 = parser.feed(pack_frame(0x90, b"hello"))
    assert any(f.payload == b"G1 X1" for f in out)
    assert any(f.text == "hello" for f in out2)

    big_payload = b"A" * 8192
    big_frame = pack_frame(0x83, big_payload)
    assert parser.feed(big_frame[:100]) == []
    frames = parser.feed(big_frame[100:])
    assert len(frames) == 1 and frames[0].payload == big_payload


def test_hub_client_custom_ca_loading(tmp_path: Path) -> None:
    from testsystem.hubsync.client import HubClient

    certifi = pytest.importorskip("certifi")
    client = HubClient("https://hub.local", "tok", ca_cert=certifi.where())
    assert client.ca_cert == certifi.where()
    with pytest.raises(OSError):
        HubClient("https://hub.local", "tok", ca_cert=str(tmp_path / "missing-ca.pem"))
    # verify_tls=False 明确关闭校验时不强行走 ca_cert
    insecure = HubClient("https://hub.local", "tok", verify_tls=False, ca_cert=str(tmp_path / "missing.pem"))
    assert insecure.verify_tls is False


def test_interrupt_and_realtime_tx_not_blocked_by_reconnect_tx_lock() -> None:
    """底层 _tx 持锁做慢重连时，interrupt() 与 send_realtime 最多等 0.8s 而不是无限阻塞调用方。"""
    proto = CarveraProtocol({"transport": "simulator"})
    proto.connect()
    proto._io_holders = 1
    proto._tx_lock.acquire()
    try:
        started = time.monotonic()
        proto.interrupt(send_abort=True)
        elapsed_interrupt = time.monotonic() - started
        assert proto._cancel_event.is_set() is True
        assert elapsed_interrupt < 1.2, f"interrupt 被 _tx_lock 卡住 {elapsed_interrupt:.2f}s"

        started = time.monotonic()
        with pytest.raises(ProtocolError, match="实时指令通道忙"):
            proto.send_realtime("abort")
        elapsed_rt = time.monotonic() - started
        assert elapsed_rt < 1.2, f"send_realtime 被 _tx_lock 卡住 {elapsed_rt:.2f}s"
    finally:
        proto._tx_lock.release()


def test_wait_frame_resets_parser_buffer_on_read_reconnect() -> None:
    """读过程中底层自动重连后立刻重置帧解析器，旧连接半帧字节不拼进新帧造成 CRC 误报。"""
    proto = CarveraProtocol({"transport": "simulator"})
    proto.connect()
    good = pack_frame(PTYPE_NORMAL_INFO, b"ok-after-reconnect", proto._variant)

    class _ReconnectingIO:
        reconnect_count = 0

        def __init__(self) -> None:
            self.calls = 0

        def read(self, timeout_s: float) -> bytes:
            self.calls += 1
            if self.calls == 1:
                return good[:5]  # 旧连接只到了 5 字节头留在解析器里
            self.reconnect_count += 1  # 第二次读内部发生自动重连
            return good

        def close(self) -> None:
            pass

    proto._io = _ReconnectingIO()
    frame = proto._wait_frame(time.monotonic() + 2.0)
    assert frame.text == "ok-after-reconnect"
    assert proto._parser.dropped == 0
