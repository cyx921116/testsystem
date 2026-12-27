"""upload_file 上传握手回归：固件 stream->reset() 清掉首份 MD5 后回 0xB1 重索要时主机必须重发；
超时错误必须带当前阶段与设备 0x90 原文（docs/PROJECT_GUIDE.md 承诺的诊断口径）。

上传收尾：固件 upload_success 是先回 0xB4、再 fclose 落盘、最后才打印 Info: upload success（Player.cpp），
0xB4 时 ls 目录里还没有这个文件——主机必须等到那一行再返回（手动页文件管理上传后校验曾因此误报
「目录里未找到该文件」）。"""
from __future__ import annotations

import time
from collections import deque

import pytest

from testsystem.carvera import (
    PTYPE_CTRL_MULTI,
    PTYPE_FILE_CAN,
    PTYPE_FILE_DATA,
    PTYPE_FILE_END,
    PTYPE_FILE_MD5,
    PTYPE_FILE_START,
    PTYPE_FILE_VIEW,
    PTYPE_NORMAL_INFO,
    CarveraFrame,
    pack_frame,
    parse_frame,
)
from testsystem.protocols import ProtocolError, create_protocol


class _FakeUploadIO:
    """模拟 LPC Player.cpp upload_command：stream->reset() 丢弃首份早到 MD5，再回 0xB1 索要。

    after_end：设备在 0xB4 之后还会推的帧（正常是 Info: upload success；解压失败是 0xB5 取消帧）。
    """

    def __init__(self, drop_first_md5: bool = True, reply_text_on_upload: str | None = None,
                 after_end: list[CarveraFrame] | None = None, cancel_on_upload: str | None = None):
        self.inbound: deque[CarveraFrame] = deque()
        self.drop_first_md5 = drop_first_md5
        self.reply_text_on_upload = reply_text_on_upload
        self.after_end = list(after_end or [])
        self.cancel_on_upload = cancel_on_upload
        self.silent = False
        self.md5_writes = 0
        self.chunks: dict[int, bytes] = {}
        self.total_frames = 0
        self.cancel_sent = False

    def write(self, raw: bytes) -> None:
        frame = parse_frame(raw, "xmodem")
        if frame.type == PTYPE_FILE_CAN:
            self.cancel_sent = True
            return
        if self.silent:
            return
        if frame.type in (PTYPE_FILE_START, PTYPE_CTRL_MULTI) and frame.text.startswith("upload "):
            if self.cancel_on_upload is not None:
                # 真机 0.0.14：打开文件失败直接在 0xB5 取消帧负载里带错误文本，随后不再应答
                self.inbound.append(CarveraFrame(PTYPE_FILE_CAN, self.cancel_on_upload.encode()))
                self.silent = True
            elif self.reply_text_on_upload is not None:
                # ESP32 打开文件失败/参数非法：只推一条 0x90 说明文本，不回 0xB2，随后不再应答
                self.inbound.append(CarveraFrame(0x90, self.reply_text_on_upload.encode()))
                self.silent = True
            return
        if frame.type == PTYPE_FILE_MD5:
            self.md5_writes += 1
            if self.drop_first_md5 and self.md5_writes == 1:
                self.inbound.append(CarveraFrame(PTYPE_FILE_MD5, b"ok"))
            else:
                self.inbound.append(CarveraFrame(PTYPE_FILE_VIEW, b"ok"))
            return
        if frame.type == PTYPE_FILE_VIEW:
            self.total_frames = int.from_bytes(frame.payload[:4], "big")
            self.inbound.append(CarveraFrame(PTYPE_FILE_DATA, (1).to_bytes(4, "big")))
            return
        if frame.type == PTYPE_FILE_DATA:
            seq = int.from_bytes(frame.payload[:4], "big")
            self.chunks[seq] = frame.payload[4:]
            if seq < self.total_frames:
                self.inbound.append(CarveraFrame(PTYPE_FILE_DATA, (seq + 1).to_bytes(4, "big")))
            else:
                self.inbound.append(CarveraFrame(PTYPE_FILE_END, b"ok"))
                self.inbound.extend(self.after_end)

    def read(self, timeout_s: float) -> bytes:
        """真实 _wait_frame 走的读接口：把排队中的应答帧按线格式吐出。"""
        data = b"".join(pack_frame(frame.type, frame.payload, "xmodem") for frame in self.inbound)
        self.inbound.clear()
        return data


def _make_protocol(fake_io: _FakeUploadIO):
    proto = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 3000, "file_frame_size": 128})
    proto.connect = lambda: None  # type: ignore[method-assign]  固定使用下面的假 _io，不被 connect 替换
    proto._variant = "xmodem"
    proto._io = fake_io
    proto._drain_stale_frames = lambda: None
    proto._require_not_halted = lambda *args, **kwargs: None
    proto.TRANSFER_START_DELAY_S = 0.0
    proto._settle_after_abort = lambda: None

    def fake_wait_frame(deadline, quiet=False):
        if fake_io.inbound:
            return fake_io.inbound.popleft()
        raise ProtocolError(proto.TIMEOUT_MESSAGE)

    proto._wait_frame = fake_wait_frame  # type: ignore[method-assign]
    return proto


def test_upload_resends_md5_when_firmware_requests_it(tmp_path):
    local = tmp_path / "led.nc"
    payload = b"G21\nG90\n" + (b"G1 X120 Y80 F2000\n" * 30)
    local.write_bytes(payload)
    fake_io = _FakeUploadIO(drop_first_md5=True)
    proto = _make_protocol(fake_io)

    result = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/led.nc", "timeout_ms": 2000})
    assert result["size"] == len(payload)
    assert result["frame_size"] == 128  # 显式配置 file_frame_size 时优先用配置
    assert fake_io.md5_writes == 2  # 首份被清 + 应答设备 0xB1 索要重发一次
    joined = b"".join(fake_io.chunks[i] for i in sorted(fake_io.chunks))
    assert joined == payload


def test_upload_timeout_includes_stage_and_device_notes(tmp_path):
    local = tmp_path / "led.nc"
    local.write_bytes(b"G21\n")
    fake_io = _FakeUploadIO(reply_text_on_upload="upload: open /sd/gcodes/no_dir/led.nc failed: errno=2")
    proto = _make_protocol(fake_io)

    with pytest.raises(ProtocolError) as err:
        proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/no_dir/led.nc", "timeout_ms": 500})
    msg = str(err.value)
    assert "上传 /sd/gcodes/no_dir/led.nc" in msg
    assert "upload: open /sd/gcodes/no_dir/led.nc failed" in msg
    assert fake_io.cancel_sent  # 超时后仍按约定向设备发 0xB5 取消残留传输


def test_upload_default_frame_size_is_8192_and_uses_0xb0_start(tmp_path):
    local = tmp_path / "big.nc"
    local.write_bytes(b"G1 X1\n" * 3000)  # >8192 字节，跨多帧
    fake_io = _FakeUploadIO(drop_first_md5=False)
    proto = _make_protocol(fake_io)
    proto.config["file_frame_size"] = 0

    start_types = []
    orig_write = fake_io.write

    def spy_write(raw: bytes) -> None:
        start_types.append(parse_frame(raw, "xmodem").type)
        orig_write(raw)

    fake_io.write = spy_write  # type: ignore[method-assign]
    result = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/big.nc", "timeout_ms": 3000})
    assert PTYPE_FILE_START in start_types  # 先发 0xB0 启动帧
    assert result["frame_size"] == 8192  # 未配置时默认 8192（与官方 Studio USBMode 实测一致）
    joined = b"".join(fake_io.chunks[i] for i in sorted(fake_io.chunks))
    assert joined == local.read_bytes()


class _SlowFinalizeIO(_FakeUploadIO):
    """固件 upload_success 的真实顺序：先回 0xB4，fclose 落盘（刷 FAT/目录项）要 finalize_s 秒，
    落盘后才推一行 Info: upload success（0x90）。"""

    def __init__(self, finalize_s: float, remote_path: str):
        super().__init__(drop_first_md5=False)
        self.finalize_s = finalize_s
        self.success_line = f"Info: upload success: {remote_path}.\r\n".encode()
        self.success_sent = 0
        self._success_at = 0.0

    def write(self, raw: bytes) -> None:
        super().write(raw)
        if self.inbound and self.inbound[-1].type == PTYPE_FILE_END:
            self._success_at = time.monotonic() + self.finalize_s

    def read(self, timeout_s: float) -> bytes:
        data = super().read(timeout_s)
        if data:
            return data
        if self._success_at and time.monotonic() >= self._success_at:
            self._success_at = 0.0
            self.success_sent += 1
            return pack_frame(PTYPE_NORMAL_INFO, self.success_line, "xmodem")
        time.sleep(min(0.01, max(0.0, timeout_s)))
        return b""


def _make_protocol_with_real_wait(fake_io):
    """与 _make_protocol 相同，但保留真实的 _wait_frame（走 fake_io.read），用来验证收尾真的在等。
    先走一次 connect() 建好帧解析缓冲与待处理队列，再把传输层换成假设备。"""
    proto = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 3000, "file_frame_size": 128})
    proto.connect()
    proto._variant = "xmodem"
    proto._io = fake_io
    proto._drain_stale_frames = lambda: None
    proto._require_not_halted = lambda *args, **kwargs: None
    proto.TRANSFER_START_DELAY_S = 0.0
    proto._settle_after_abort = lambda: None
    return proto


def test_upload_waits_for_upload_success_line(tmp_path):
    """0xB4 时文件还没落盘：upload_file 要等设备的 Info: upload success 再返回（finalized=True），
    紧接着的 ls / play 才看得到文件——手动页上传后校验不再误报「目录里未找到该文件」。"""
    local = tmp_path / "led.nc"
    local.write_bytes(b"G21\n")
    fake_io = _SlowFinalizeIO(finalize_s=0.3, remote_path="/sd/gcodes/led.nc")
    proto = _make_protocol_with_real_wait(fake_io)
    started = time.monotonic()
    result = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/led.nc", "timeout_ms": 2000})
    assert result["finalized"] is True
    assert time.monotonic() - started >= 0.3
    assert fake_io.success_sent == 1  # 成功行已被收尾等走，不会留给下一条指令当应答


def test_upload_without_success_line_still_succeeds(tmp_path):
    """个别固件不回 upload success：预算用完按 0xB4 收齐处理，finalized=False，不判失败。"""
    local = tmp_path / "led.nc"
    local.write_bytes(b"G21\n")
    proto = _make_protocol_with_real_wait(_FakeUploadIO(drop_first_md5=False))
    proto.TRANSFER_FINALIZE_BASE_S = 0.05
    result = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/led.nc", "timeout_ms": 2000})
    assert result["finalized"] is False and result["size"] == len(b"G21\n")


def test_upload_reports_cancel_frame_after_end(tmp_path):
    """0xB4 之后设备仍可能转 upload_error（.lz 解压失败）：随后回 0xB5 的要报失败，不能算上传成功。"""
    local = tmp_path / "job.nc.lz"
    local.write_bytes(b"G21\n")
    fake_io = _FakeUploadIO(drop_first_md5=False, after_end=[CarveraFrame(PTYPE_FILE_CAN, b"")])
    proto = _make_protocol(fake_io)
    with pytest.raises(ProtocolError, match="取消了文件传输"):
        proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/job.nc.lz", "timeout_ms": 2000})


def test_upload_cancel_frame_text_is_included_as_reason(tmp_path):
    """真机 0.0.14：0xB5 取消帧负载自带错误文本（如卡只读 failed to open file），必须并进错误文案。"""
    local = tmp_path / "x.txt"
    local.write_bytes(b"hello")
    fake_io = _FakeUploadIO(
        drop_first_md5=False, cancel_on_upload="Error: failed to open file [/sd/_ts_probe_readme.txt]!\r\n",
    )
    proto = _make_protocol(fake_io)
    with pytest.raises(ProtocolError, match="设备取消了文件传输：Error: failed to open file"):
        proto.execute("upload_file", {"local_path": str(local), "path": "/sd/_ts_probe_readme.txt", "timeout_ms": 2000})
