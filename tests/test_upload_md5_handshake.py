"""upload_file 上传握手回归：固件 stream->reset() 清掉首份 MD5 后回 0xB1 重索要时主机必须重发；
超时错误必须带当前阶段与设备 0x90 原文（docs/PROJECT_GUIDE.md 承诺的诊断口径）。"""
from __future__ import annotations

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
    CarveraFrame,
    parse_frame,
)
from testsystem.protocols import ProtocolError, create_protocol


class _FakeUploadIO:
    """模拟 LPC Player.cpp upload_command：stream->reset() 丢弃首份早到 MD5，再回 0xB1 索要。"""

    def __init__(self, drop_first_md5: bool = True, reply_text_on_upload: str | None = None):
        self.inbound: deque[CarveraFrame] = deque()
        self.drop_first_md5 = drop_first_md5
        self.reply_text_on_upload = reply_text_on_upload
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
            if self.reply_text_on_upload is not None:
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
