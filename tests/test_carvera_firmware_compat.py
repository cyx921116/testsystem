"""Carvera 上位机与固件 1.0.9 的兼容性回归测试。

每条用例都对应一次源码对照或联机实测（2026-12-04，v1.0.9-serfix，USB 串口 COM5）发现的差异：
G/M 代码等终帧 ok、error/ALARM 应答报错、目录项合帧与 0x01、无应答指令（!、~、time <ts>、$X）、
文件传输的 0xB1/0xB2 握手与 1 起始序号、TCP 空闲断开重连等。
"""
from __future__ import annotations

import hashlib
import logging
import socket
import threading
import time
from pathlib import Path

import pytest

from testsystem.carvera import (
    PTYPE_CTRL_MULTI,
    PTYPE_CTRL_SINGLE,
    PTYPE_DIAG_RES,
    PTYPE_FILE_DATA,
    PTYPE_FILE_END,
    PTYPE_FILE_MD5,
    PTYPE_FILE_START,
    PTYPE_FILE_VIEW,
    PTYPE_LOAD_ERROR,
    PTYPE_LOAD_FINISH,
    PTYPE_LOAD_INFO,
    PTYPE_NORMAL_INFO,
    PTYPE_STATUS_RES,
    CarveraDeviceSim,
    CarveraFrame,
    FrameParser,
    pack_frame,
    parse_config_get,
    parse_list_entry,
    parse_udp_broadcast,
    parse_wifi_entry,
)
from testsystem.protocols import CarveraProtocol, ProtocolError, create_protocol

SIM_VERSION = "0.0.13.0.0.9"  # 内置仿真器默认上报的固件版本号（A1S 新一代）


def test_log_comm_writes_standard_logging(caplog) -> None:
    """硬件交互日志走标准 logging（testsystem.hardware）：configure_logging 装的
    控制台 + 轮转文件处理器各输出一份。级别分档：EVT=INFO、ERR=WARNING（默认 log.level=info
    就能看见），TX/RX=DEBUG（状态轮询每 2 秒一问一答，帧级收发只在 debug 级别显示）。"""
    from testsystem.carvera import log_comm

    with caplog.at_level(logging.DEBUG, logger="testsystem.hardware"):
        log_comm("EVT", "连接建立：串口 COM5@115200")
        log_comm("ERR", "丢帧 ×2：CRC/帧尾校验失败")
        log_comm("TX", "指令 play /sd/gcodes/demo.nc", "86 68 00 15")
        log_comm("RX", "0x81 状态")
    hardware = [record for record in caplog.records if record.name == "testsystem.hardware"]
    info = [record for record in hardware if record.levelno == logging.INFO]
    warning = [record for record in hardware if record.levelno == logging.WARNING]
    debug = [record for record in hardware if record.levelno == logging.DEBUG]
    assert any("连接建立：串口 COM5@115200" in record.getMessage() for record in info)
    assert any("丢帧 ×2：CRC/帧尾校验失败" in record.getMessage() for record in warning)
    play_tx = [record for record in debug if "play /sd/gcodes/demo.nc" in record.getMessage()]
    assert play_tx and "86 68 00 15" in play_tx[0].getMessage()  # detail 与 summary 拼在一起
    assert any("0x81 状态" in record.getMessage() for record in debug)


@pytest.fixture()
def device() -> CarveraProtocol:
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500})
    yield protocol
    protocol.close()


class _ScriptedIO:
    """按脚本应答的桩传输层：每次 write 后吐出一段预置上行数据，并记录全部下行帧。"""

    def __init__(self, replies: list[bytes], repeat_last: bool = False) -> None:
        self._replies = list(replies)
        self._repeat_last = repeat_last
        self._outbox = b""
        self.sent: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        if not self._replies:
            return
        if self._repeat_last and len(self._replies) == 1:
            self._outbox += self._replies[0]
            return
        self._outbox += self._replies.pop(0)

    def read(self, timeout_s: float) -> bytes:
        data, self._outbox = self._outbox, b""
        return data

    def close(self) -> None:
        pass


def _scripted(replies: list[bytes], repeat_last: bool = False) -> tuple[CarveraProtocol, _ScriptedIO]:
    """创建走桩传输的协议实例（超时 300ms）。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    io = _ScriptedIO(replies, repeat_last)
    protocol._io = io
    return protocol, io


def _frame(kind: int, payload: bytes = b"") -> bytes:
    return pack_frame(kind, payload)


def _decode(sent: list[bytes]) -> list[tuple[int, bytes]]:
    """把记录下来的下行字节流解析成 (类型, 负载) 列表。"""
    parser = FrameParser()
    return [(frame.type, frame.payload) for frame in parser.feed(b"".join(sent))]


def _record_writes(protocol: CarveraProtocol) -> list[bytes]:
    """把协议实例当前传输层的 write 包一层，记录所有下行帧。"""
    protocol.connect()
    io = protocol._io
    sent: list[bytes] = []
    original = io.write

    def write(data: bytes) -> None:
        sent.append(data)
        original(data)

    io.write = write
    return sent


# ---------- G/M 代码：等终帧 ok，error/ALARM 报错 ----------


def test_gcode_waits_for_terminal_ok_after_info_frames() -> None:
    """模块先打印信息帧、分发器再补 ok（联机实测 M220：Speed factor … + ok）：应返回 ok。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"Speed factor at 100.00 %\n")
                             + _frame(PTYPE_NORMAL_INFO, b"ok\r\n")])
    assert protocol.request("M220", timeout_ms=300) == "ok"
    protocol.close()


def test_gcode_returns_terminal_line_with_attached_text() -> None:
    """M114 的终帧是 “ok C: X:… Y:… Z:…”（联机实测）：返回整行终帧。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"ok C: X:5.0000 Y:65.0000 Z:3.0000")])
    assert protocol.request("M114", timeout_ms=300) == "ok C: X:5.0000 Y:65.0000 Z:3.0000"
    protocol.close()


def test_gcode_skips_stale_status_and_diag_frames() -> None:
    protocol, _ = _scripted([_frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>")
                             + _frame(PTYPE_DIAG_RES, b"{,0,0,0,0|I:0}")
                             + _frame(PTYPE_NORMAL_INFO, b"ok\r\n")])
    assert protocol.request("M370", timeout_ms=300) == "ok"
    protocol.close()


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (b"error:Alarm lock\n", "设备返回错误：error:Alarm lock"),
        (b"error:Undefined feed rate\nEntering Alarm/Halt state\n", "设备返回错误：error:Undefined feed rate"),
        (b"ALARM: Invalid tool: T7\r\n", "设备返回错误：ALARM: Invalid tool: T7"),
        (b"Error: can not do ATC while spindle is running.\n", "设备返回错误：Error: can not do ATC"),
        (b"ERROR: No tool or probe tool!\n", "设备返回错误：ERROR: No tool or probe tool"),
    ],
)
def test_gcode_failure_frames_raise_even_when_ok_follows(reply: bytes, expected: str) -> None:
    """HALT 状态下的 error:Alarm lock、模块打印的 ALARM/ERROR/Error（多数随后进入 HALT）不能当成成功。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, reply) + _frame(PTYPE_NORMAL_INFO, b"ok\r\n")])
    with pytest.raises(ProtocolError, match=expected):
        protocol.request("M6T7", timeout_ms=300)
    protocol.close()


def test_gcode_timeout_reports_device_output() -> None:
    """只等到信息帧没等到 ok：超时信息里带上设备已输出的内容，便于定位。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"Start atc, old tool: T3, new tool: T5\r\n")])
    with pytest.raises(ProtocolError, match="超时（设备已输出：Start atc, old tool"):
        protocol.request("M6T5", timeout_ms=200)
    protocol.close()


def test_shell_error_response_raises_instead_of_returning_text() -> None:
    """sn-get / sys-time 在固件 1.0.9 上回 error:Unsupported command（联机实测）：不能当成查询结果。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"error:Unsupported command - sn-get\n")])
    with pytest.raises(ProtocolError, match="Unsupported command - sn-get"):
        protocol.execute("sn", {})
    protocol.close()


def test_silent_command_timeout_carries_hint() -> None:
    """play / config-get sd 等在特定状态下固件不应答：超时信息要说明原因，而不是只说通讯超时。

    play 先做 HALT 预检（状态查询）；连状态查询都无人应答（空脚本）时，
    超时错误同样要带上 play 的静默场景提示。
    """
    protocol, _ = _scripted([])
    with pytest.raises(ProtocolError, match="状态查询未应答；play 仅在已回零"):
        protocol.execute("play", {"path": "/sd/gcodes/x.nc", "timeout_ms": 200})
    with pytest.raises(ProtocolError, match="超时（设备没有 SD 卡"):
        protocol.execute("config_get", {"key": "uart.baud_rate", "timeout_ms": 200})
    protocol.close()


def test_play_preflight_rejects_halted_device() -> None:
    """HALT（Alarm）状态下固件静默丢弃 play（Player::on_console_line_received 的 is_halted 短路）：
    预检直接报 Alarm 与停机原因，不再下发 play、也不再让用户等出莫名其妙的超时。"""
    protocol, io = _scripted([_frame(PTYPE_STATUS_RES, b"<Alarm|MPos:0,0,0|WPos:0,0,0|H:15>")])
    with pytest.raises(ProtocolError, match="Alarm 状态（未回零，代码 15）.*忽略加工"):
        protocol.execute("play", {"path": "/sd/gcodes/demo.nc", "timeout_ms": 300})
    # 只发了状态查询：play 指令根本不该下发
    assert [kind for kind, _ in _decode(io.sent)] == [PTYPE_CTRL_SINGLE]
    protocol.close()


def test_download_file_preflight_rejects_halted_device() -> None:
    """HALT 状态下 download 同样被固件静默丢弃（不会回 0xB1/0xB5）：预检直接报出原因。"""
    protocol, io = _scripted([_frame(PTYPE_STATUS_RES, b"<Alarm|MPos:0,0,0|H:13>")])
    with pytest.raises(ProtocolError, match="Alarm 状态（急停触发，代码 13）.*忽略文件下载"):
        protocol.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": "out/x.nc", "timeout_ms": 300})
    assert [kind for kind, _ in _decode(io.sent)] == [PTYPE_CTRL_SINGLE]
    protocol.close()


def test_play_proceeds_after_preflight_when_device_idle() -> None:
    """非 Alarm 状态：预查一次状态后照常下发 play（预检只多一次约 20ms 的状态查询）。"""
    protocol, io = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0|WPos:0,0,0>"),
        _frame(PTYPE_NORMAL_INFO, b"Playing /sd/gcodes/demo.nc\r\n"),
    ])
    assert protocol.execute("play", {"path": "/sd/gcodes/demo.nc", "timeout_ms": 300}) == "Playing /sd/gcodes/demo.nc"
    assert [kind for kind, _ in _decode(io.sent)] == [PTYPE_CTRL_SINGLE, PTYPE_CTRL_MULTI]
    protocol.close()


def test_play_silent_success_confirmed_by_status_poll() -> None:
    """新一代固件（A1S v0.0.13/Z1 1.1.4）play 成功时不应答：静默后轮询状态，
    状态进入 Run 即视为加工已开始，而不是报超时（反推自固件包，2026-12-14）。"""
    protocol, io = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),   # HALT 预检
        b"",                                              # play：静默
        _frame(PTYPE_STATUS_RES, b"<Run|MPos:0,0,0>"),    # 状态轮询：已开始加工
    ])
    result = protocol.execute("play", {"path": "/sd/gcodes/demo.nc", "timeout_ms": 300})
    assert "加工已开始" in str(result) and "Run" in str(result)
    kinds = [kind for kind, _ in _decode(io.sent)]
    assert kinds[0] == PTYPE_CTRL_SINGLE and kinds[1] == PTYPE_CTRL_MULTI  # 预检 + play
    protocol.close()


def test_play_silent_success_does_not_wait_full_timeout() -> None:
    """通讯项 timeout_ms 很长时，play 静默成功也只能等短窗口就轮询状态，不能卡到整个超时（实测 800s）。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 60000})
    try:
        protocol.connect()
        started = time.monotonic()
        result = protocol.execute("play", {"path": "/sd/gcodes/demo.nc"})
        elapsed = time.monotonic() - started
        assert "加工已开始" in str(result)
        assert elapsed < 5, f"play 静默成功等待了 {elapsed:.1f}s，应只等 PLAY_REPLY_WINDOW_S=1s"
    finally:
        protocol.close()


def test_play_silent_then_alarm_reports_halt_reason() -> None:
    """play 静默后状态轮询发现 Alarm：按停机原因报错（未回零等），而不是超时。"""
    protocol, _ = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),
        b"",
        _frame(PTYPE_STATUS_RES, b"<Alarm|MPos:0,0,0|H:15>"),
    ], repeat_last=True)
    with pytest.raises(ProtocolError, match="play 后设备进入 Alarm 状态（未回零，代码 15）"):
        protocol.execute("play", {"path": "/sd/gcodes/demo.nc", "timeout_ms": 300})
    protocol.close()


def test_play_silent_never_starts_reports_file_or_home_hint() -> None:
    """play 静默且状态一直保持 Idle：报「未开始加工」并提示核对文件路径与回零。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    protocol._io = _ScriptedIO([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),
        b"",
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),
    ], repeat_last=True)
    protocol.PLAY_VERIFY_WINDOW_S = 0.4  # 缩短轮询窗口，测试不必等 6 秒
    with pytest.raises(ProtocolError, match="设备未开始加工.*核对路径.*回零"):
        protocol.execute("play", {"path": "/sd/gcodes/ghost.nc", "timeout_ms": 300})
    protocol.close()


# ---------- 目录列表与目录管理（收集模式） ----------


def test_collect_mode_splits_multi_entry_frame_and_restores_spaces() -> None:
    """固件把多条目录项（\\r\\n 结尾）攒进同一个 0x83 帧，名称里的空格换成 0x01（源码 ls_command）。"""
    listing = "a.nc 10 20260101120000\r\nmy\x01file.nc 2048 20260102030405\r\nsub/ 0 20260101120000\r\n"
    protocol, _ = _scripted([_frame(PTYPE_LOAD_INFO, listing.encode())
                             + _frame(PTYPE_LOAD_FINISH, b"Load directory finished.\r\n")])
    assert protocol.request("ls -s /sd/gcodes", timeout_ms=300) == [
        "a.nc 10 20260101120000",
        "my file.nc 2048 20260102030405",
        "sub/ 0 20260101120000",
    ]
    protocol.close()


def test_list_files_parses_every_entry_of_packed_frame() -> None:
    protocol, _ = _scripted([_frame(PTYPE_LOAD_INFO, b"one.nc 1 20260101120000\r\ntwo.nc 2 20260101120000\r\n")
                             + _frame(PTYPE_LOAD_FINISH, b"ok\r\n")])
    entries = protocol.execute("list_files", {"path": "/sd/gcodes"})
    assert [(entry["name"], entry["size"], entry["date"]) for entry in entries] == [
        ("one.nc", 1, "20260101120000"), ("two.nc", 2, "20260101120000"),
    ]
    protocol.close()


def test_list_files_returns_empty_list_for_empty_directory() -> None:
    """空目录固件只回结束帧：不能把占位的 OK 当成一个文件。"""
    protocol, _ = _scripted([_frame(PTYPE_LOAD_FINISH, b"ok\r\n")])
    assert protocol.execute("list_files", {"path": "/sd/gcodes"}) == []
    protocol.close()


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        # rm：原因在 0x85 之前打印
        (_frame(PTYPE_NORMAL_INFO, b"Could not delete /sd/x.nc \r\n") + _frame(PTYPE_LOAD_ERROR, b"ok\r\n"), "Could not delete"),
        # mv / mkdir：原因在 0x85 之后才打印
        (_frame(PTYPE_LOAD_ERROR, b"ok\r\n") + _frame(PTYPE_NORMAL_INFO, b"Could not rename /sd/a.nc to /sd/b.nc\r\n"), "Could not rename"),
        # 列目录失败：0x85 自带原因（联机实测）
        (_frame(PTYPE_LOAD_ERROR, b"Could not open directory!\r\n"), "Could not open directory"),
    ],
)
def test_collect_mode_reports_real_reason_not_literal_ok(reply: bytes, expected: str) -> None:
    """rm/mv/mkdir 失败时 0x85 的负载只是 ok：真正的原因在相邻的 0x90 里。"""
    protocol, _ = _scripted([reply])
    with pytest.raises(ProtocolError, match=expected):
        protocol.request("rm /sd/x.nc", timeout_ms=300)
    protocol.close()


def test_simulator_reports_remove_and_rename_failures(device: CarveraProtocol) -> None:
    with pytest.raises(ProtocolError, match="Could not delete"):
        device.execute("remove", {"path": "/sd/gcodes/ghost.nc"})
    with pytest.raises(ProtocolError, match="Could not rename"):
        device.execute("rename", {"src": "/sd/gcodes/ghost.nc", "dst": "/sd/gcodes/x.nc"})


def test_simulator_packs_directory_entries_like_firmware(device: CarveraProtocol) -> None:
    entries = device.execute("list_files", {"path": "/sd/gcodes"})
    assert [entry["name"] for entry in entries] == ["demo.nc"]
    assert device.request("ls -s /sd/gcodes", timeout_ms=500) == ["demo.nc 17 20260601120000"]


# ---------- 无应答指令：! / ~ / time <ts> / $X ----------


def test_hold_and_resume_use_status_when_device_is_silent(device: CarveraProtocol) -> None:
    """! / ~ 固件不应答（联机实测）：hold 后状态为 Hold，resume_hold 后恢复。"""
    sent = _record_writes(device)
    assert device.execute("hold", {}) == "ok"
    assert device.execute("status", {})["state"] == "Hold"
    assert device.execute("resume_hold", {}) == "ok"
    assert device.execute("status", {})["state"] == "Idle"
    # ! / ~ 用 0xA1 单字节帧发出，且没有等应答：! → ?，~ → ?
    assert [payload for kind, payload in _decode(sent) if kind == PTYPE_CTRL_SINGLE] == [b"!", b"?", b"?", b"~", b"?", b"?"]


def test_hold_raises_when_state_does_not_change() -> None:
    """固件未启用进给保持时 ! 被忽略：按“未进入 Hold”报错，而不是误报成功。"""
    protocol, _ = _scripted([_frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>")], repeat_last=True)
    with pytest.raises(ProtocolError, match="未进入 Hold"):
        protocol.execute("hold", {"timeout_ms": 250})
    protocol.close()


def test_sync_time_sets_clock_and_verifies_by_readback(device: CarveraProtocol) -> None:
    """time <ts> 固件不应答（联机实测）：发完用 time 回读校验。"""
    assert device.execute("sync_time", {"timestamp": 1796387329}) == {
        "timestamp": 1796387329, "device_time": 1796387329,
    }
    assert device.execute("query_time", {}) == "1796387329"


def test_sync_time_raises_when_readback_disagrees() -> None:
    protocol, _ = _scripted([b"", _frame(PTYPE_NORMAL_INFO, b"time = 1336\n")])  # time <ts> 不应答
    with pytest.raises(ProtocolError, match="时间同步校验失败"):
        protocol.execute("sync_time", {"timestamp": 1796387329, "timeout_ms": 300})
    protocol.close()


def test_unlock_is_silent_when_not_halted(device: CarveraProtocol) -> None:
    """未锁定时固件对 $X 静默（联机实测）：不能等应答，否则每次 unlock 都超时。"""
    sent = _record_writes(device)
    assert device.execute("unlock", {"timeout_ms": 150}) == "ok"
    kinds = _decode(sent)
    # 先查状态（0xA1 ?），再只发不等 $X
    assert [(kind, payload) for kind, payload in kinds][:2] == [(PTYPE_CTRL_SINGLE, b"?"), (PTYPE_CTRL_MULTI, b"$X")]


def test_unlock_while_halted_waits_for_caution_reply() -> None:
    protocol, _ = _scripted([_frame(PTYPE_STATUS_RES, b"<Alarm|MPos:0,0,0>"),
                             _frame(PTYPE_NORMAL_INFO, b"[Caution: Unlocked]\nok\n")])
    assert protocol.execute("unlock", {"timeout_ms": 300}) == "ok"
    protocol.close()


# ---------- WiFi 与配置 ----------


def test_wifi_disconnect_sends_eof_flag(device: CarveraProtocol) -> None:
    """不带 -e 时固件不回结束帧（源码 wlan_command）：断开指令必须带 -e 才收得到 0x84。"""
    sent = _record_writes(device)
    assert device.execute("wifi_disconnect", {}) == "Wifi Disconnected!"
    assert _decode(sent)[0][1] == b"wlan -d disconnect -e"


def test_config_get_parses_firmware_sentence() -> None:
    """联机实测 config-get 应答：firm: uart.baud_rate is set to 115200 / sd: k is not in config。"""
    assert parse_config_get("firm: uart.baud_rate is set to 115200") == "115200"
    assert parse_config_get("sd: stop_on_cover_open is set to false") == "false"
    assert parse_config_get("sd: no_such_key is not in config") is None
    assert parse_config_get("stop_on_cover_open = true") == "true"
    with pytest.raises(ValueError, match="source does not exist"):
        parse_config_get("sd source does not exist")


def test_config_operations_report_device_failures() -> None:
    """config-set 失败时回说明文字、config-restore 找不到文件：都要按设备错误抛出。"""
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"sd: k has been set to v\r\n")])
    assert protocol.execute("config_set", {"key": "k", "value": "v"}) == "ok"
    protocol.close()
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"sd: k not enough space to overwrite existing key/value\r\n")])
    with pytest.raises(ProtocolError, match="not enough space"):
        protocol.execute("config_set", {"key": "k", "value": "v"})
    protocol.close()
    protocol, _ = _scripted([_frame(PTYPE_NORMAL_INFO, b"Default file not found: /sd/config.default\r\n")])
    with pytest.raises(ProtocolError, match="Default file not found"):
        protocol.execute("config_restore", {})
    protocol.close()


def test_aux_mode_extout_uses_plain_m331_on_a1s(device: CarveraProtocol) -> None:
    """A1S v0.0.13：M331/M332 无子码 = 集尘/外部输出自动模式（Kernel 唯一 vacuum_mode 标志，
    旧固件 .3 已取消；S: 第 9 段真机写死 0，auto_ext_out 恒为 0）。"""
    sent = _record_writes(device)
    device.execute("set_aux_mode", {"feature": "extout", "enabled": True})
    device.execute("set_aux_mode", {"feature": "extout", "enabled": False})
    assert [payload for _, payload in _decode(sent)][:2] == [b"M331", b"M332"]
    spindle = device.execute("status", {})["spindle"]
    assert spindle["auto_ext_out"] == 0 and spindle["dust_on"] == 0


def test_aux_mode_vacuum_sets_kernel_vacuum_mode_flag(device: CarveraProtocol) -> None:
    sent = _record_writes(device)
    device.execute("set_aux_mode", {"feature": "vacuum", "enabled": True})
    assert _decode(sent)[0][1] == b"M331"
    # Z1 1.1.4 Kernel::get_query_string：|S:rpm,target,override,vacuum_mode——标志在 S: 第 4 段
    #（解析名 dust_on）；第 9 段真机写死 0，auto_ext_out 恒为 0
    spindle = device.execute("status", {})["spindle"]
    assert spindle["dust_on"] == 1 and spindle["auto_ext_out"] == 0


def test_spindle_links_ext_out_only_in_auto_mode(device: CarveraProtocol) -> None:
    """固件 SpindleControl：集尘/外部输出自动模式（M331.0）下开主轴联动外部输出
    （A1S 走 extendout，档位取 switch.vacuum.default_on_value=80），M5 关断；
    M332 退出自动模式后主轴不再联动。"""
    device.execute("status", {})  # 初始化仿真传输
    device.execute("set_aux_mode", {"feature": "extout", "enabled": True})
    device.execute("spindle_on", {"rpm": 5000})
    diag = device.execute("diagnose", {})["misc"]
    assert diag["ext_out"] == 1 and diag["ext_out_level"] == 80
    device.execute("spindle_off", {})
    assert device.execute("diagnose", {})["misc"]["ext_out"] == 0
    # 退出自动模式（M332）后再开主轴：外部输出保持关
    device.execute("set_aux_mode", {"feature": "extout", "enabled": False})
    device.execute("spindle_on", {"rpm": 5000})
    assert device.execute("diagnose", {})["misc"]["ext_out"] == 0
    spindle = device.execute("status", {})["spindle"]
    assert spindle["dust_on"] == 0 and spindle["current"] == 5000.0


# ---------- 解析函数 ----------


def test_parsers_accept_firmware_quirks() -> None:
    assert parse_list_entry("my\x01file.nc 2048 20260102030405")["name"] == "my file.nc"
    assert parse_wifi_entry("My\x01WiFi,1,-60,0")["ssid"] == "My WiFi"
    # Carvera 固件 1.0.9 的 UDP 广播只有 4 个字段（WifiProvider.cpp），规约 V0.16 多一个运行状态
    assert parse_udp_broadcast("CARVERA_01001,192.168.4.1,2222,0") == {
        "name": "CARVERA_01001", "ip": "192.168.4.1", "port": 2222, "busy": False, "state": "",
    }
    assert parse_udp_broadcast("bad,payload") is None


# ---------- 文件传输（固件 Player.cpp 握手） ----------


def test_download_handshake_sequence_numbers_start_at_one(device: CarveraProtocol, tmp_path: Path) -> None:
    """download 后设备先发 0xB1(MD5)，帧长由设备决定，数据帧序号从 1 开始。"""
    sent = _record_writes(device)
    result = device.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(tmp_path / "d.nc")})
    frames = _decode(sent)
    # HALT 预检（?）→ download 指令 → 0xB2 索取摘要 → 0xB3(序号 1) → 0xB4
    assert [kind for kind, _ in frames] == [
        PTYPE_CTRL_SINGLE, PTYPE_CTRL_MULTI, PTYPE_FILE_VIEW, PTYPE_FILE_DATA, PTYPE_FILE_END,
    ]
    assert frames[3][1] == (1).to_bytes(4, "big")
    assert result["frame_size"] == 8192 and result["frames"] == 1 and result["md5_ok"] is True
    assert (tmp_path / "d.nc").read_bytes() == b"G21\nG1 X10 F3000\n"


def test_upload_sends_md5_before_view_and_answers_one_based_requests(device: CarveraProtocol, tmp_path: Path) -> None:
    """upload 后设备不应答；上位机先发 0xB1(MD5)，收到设备的 0xB2 后再发摘要，数据帧序号从 1 开始。"""
    local = tmp_path / "u.nc"
    payload = b"G21\n" * 100  # 400 字节，单帧
    local.write_bytes(payload)
    device.TRANSFER_START_DELAY_S = 0.0
    sent = _record_writes(device)
    uploaded = device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/u.nc"})
    frames = _decode(sent)
    # HALT 预检（?）→ 0xB0 upload 启动帧 → 0xB1(MD5) → 0xB2(摘要) → 0xB3(序号 1 + 数据)
    assert [kind for kind, _ in frames] == [
        PTYPE_CTRL_SINGLE, PTYPE_FILE_START, PTYPE_FILE_MD5, PTYPE_FILE_VIEW, PTYPE_FILE_DATA,
    ]
    assert frames[1][1] == b"upload /sd/gcodes/u.nc"
    assert frames[2][1] == uploaded["md5"].encode()
    assert frames[3][1] == (1).to_bytes(4, "big") + (8192).to_bytes(2, "big")
    assert frames[4][1] == (1).to_bytes(4, "big") + payload
    assert uploaded["frames"] == 1 and uploaded["frame_size"] == 8192


def test_upload_of_empty_file_sends_empty_first_frame(device: CarveraProtocol, tmp_path: Path) -> None:
    """空文件时设备仍会请求第 1 帧：回一个只有序号的空数据帧。"""
    local = tmp_path / "empty.nc"
    local.write_bytes(b"")
    device.TRANSFER_START_DELAY_S = 0.0
    sent = _record_writes(device)
    result = device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/empty.nc"})
    assert result["size"] == 0 and result["frames"] == 0
    data_frames = [payload for kind, payload in _decode(sent) if kind == PTYPE_FILE_DATA]
    assert data_frames == [(1).to_bytes(4, "big")]
    entries = {entry["name"]: entry for entry in device.execute("list_files", {"path": "/sd/gcodes"})}
    assert entries["empty.nc"]["size"] == 0


def test_upload_answers_device_re_requests(tmp_path: Path) -> None:
    """设备没收到时重发 0xB1/0xB2/同一序号的 0xB3 请求：上位机照发即可（固件 upload_command 的重发逻辑）。"""
    local = tmp_path / "u.nc"
    local.write_bytes(b"G21\n")
    protocol, io = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),          # HALT 预检：设备空闲
        b"",                                                    # upload 指令：设备不应答
        _frame(PTYPE_FILE_VIEW, b"ok\r\n"),                      # 收到 0xB1 后：request File view
        _frame(PTYPE_FILE_MD5, b"ok\r\n"),                       # 设备没收到 MD5：重新索要
        _frame(PTYPE_FILE_VIEW, b"ok\r\n"),                      # 再 request File view
        _frame(PTYPE_FILE_DATA, (1).to_bytes(4, "big")),         # 设备请求第 1 帧
        _frame(PTYPE_FILE_DATA, (1).to_bytes(4, "big")),         # 没收到，再要一次第 1 帧
        # 0xB4 之后紧跟异步的 upload success 行（fclose 落盘后才打印）
        _frame(PTYPE_FILE_END, b"ok\r\n") + _frame(PTYPE_NORMAL_INFO, b"Info: upload success: /sd/gcodes/u.nc.\r\n"),
    ])
    protocol.TRANSFER_START_DELAY_S = 0.0
    uploaded = protocol.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/u.nc", "timeout_ms": 300})
    assert uploaded["frames"] == 1
    assert uploaded["finalized"] is True
    frames = _decode(io.sent)
    assert [kind for kind, _ in frames] == [
        PTYPE_CTRL_SINGLE, PTYPE_FILE_START, PTYPE_FILE_MD5, PTYPE_FILE_VIEW,
        PTYPE_FILE_MD5, PTYPE_FILE_VIEW, PTYPE_FILE_DATA, PTYPE_FILE_DATA,
    ]
    assert [payload for kind, payload in frames if kind == PTYPE_FILE_DATA] == [(1).to_bytes(4, "big") + b"G21\n"] * 2
    protocol.close()


def _sim_ls_names(sim: CarveraDeviceSim, path: str = "/sd/gcodes") -> list[str]:
    """直接驱动仿真器列目录，返回名称列表。"""
    frames = sim.handle(CarveraFrame(PTYPE_CTRL_MULTI, f"ls -s {path}".encode()))
    lines = [line for frame in frames if frame.type == PTYPE_LOAD_INFO
             for line in frame.text.splitlines() if line.strip()]
    return [str(parse_list_entry(line)["name"]) for line in lines]


def test_simulator_upload_finalizes_after_end_like_firmware() -> None:
    """仿真上传收尾与固件 upload_success 同序（Player.cpp）：先回 0xB4 → fclose 落盘要 upload_finalize_delay_s 秒，
    这段窗口里 ls 看不到新文件 → 落盘后才推 Info: upload success。"""
    sim = CarveraDeviceSim({"upload_finalize_delay_s": 0.08})
    payload = b"G21\n"
    assert sim.handle(CarveraFrame(PTYPE_FILE_START, b"upload /sd/gcodes/slow.nc")) == []
    md5 = hashlib.md5(payload).hexdigest().encode()  # noqa: S324 - 协议约定就是 MD5，不是加密用途
    assert [frame.type for frame in sim.handle(CarveraFrame(PTYPE_FILE_MD5, md5))] == [PTYPE_FILE_VIEW]
    view = (1).to_bytes(4, "big") + (8192).to_bytes(2, "big")
    assert [frame.type for frame in sim.handle(CarveraFrame(PTYPE_FILE_VIEW, view))] == [PTYPE_FILE_DATA]
    # 最后一帧：只回 0xB4，没有成功行
    assert [frame.type for frame in sim.handle(CarveraFrame(PTYPE_FILE_DATA, (1).to_bytes(4, "big") + payload))] == [PTYPE_FILE_END]
    assert "slow.nc" not in _sim_ls_names(sim)  # 0xB4 已回，文件还没落盘
    assert sim.take_due_frames() == []
    time.sleep(0.1)
    due = sim.take_due_frames()
    assert [frame.type for frame in due] == [PTYPE_NORMAL_INFO] and "upload success" in due[0].text
    assert "slow.nc" in _sim_ls_names(sim)


def test_upload_waits_for_device_finalize_before_listing(device: CarveraProtocol, tmp_path: Path) -> None:
    """设备落盘慢（大文件刷 FAT/目录项要几百毫秒）：upload_file 要等到设备的 upload success 再返回，
    紧接着 list_files 就能看到文件——手动页上传后校验曾把这种慢落盘误报成「目录里未找到该文件」；
    同名覆盖同理，返回时目录里已是新内容的大小。"""
    device.connect()
    sim: CarveraDeviceSim = device._io.device
    sim.upload_finalize_delay_s = 0.6
    local = tmp_path / "big.nc"
    local.write_bytes(b"G21\n" * 6000)
    device.TRANSFER_START_DELAY_S = 0.0
    started = time.monotonic()
    uploaded = device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/big.nc", "timeout_ms": 2000})
    assert uploaded["finalized"] is True
    assert time.monotonic() - started >= 0.6
    sizes = {entry["name"]: entry["size"] for entry in device.execute("list_files", {"path": "/sd/gcodes", "detailed": True})}
    assert sizes.get("big.nc") == 24000
    local.write_bytes(b"G90\n" * 10)
    again = device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/big.nc", "timeout_ms": 2000})
    assert again["finalized"] is True
    sizes = {entry["name"]: entry["size"] for entry in device.execute("list_files", {"path": "/sd/gcodes", "detailed": True})}
    assert sizes.get("big.nc") == 40


def test_upload_falls_back_to_a2_text_when_b0_start_times_out(tmp_path: Path) -> None:
    """0xB0 启动帧 + 0xB1 MD5 超时未获 0xB2 应答时，自动回退发 0xA2 文本 upload 走旧固件通道。"""
    local = tmp_path / "u.nc"
    local.write_bytes(b"G21\n")
    protocol, io = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),          # HALT 预检
        b"", b"",                                               # 0xB0 启动帧后首份 MD5 与设备索要均无 0xB2（脚本按写弹出，超时后剩余脚本留给 0xA2 阶段）
        _frame(PTYPE_FILE_VIEW, b"ok\r\n"),                     # 0xA2 upload 后（经一次 write 弹出）收到设备 0xB2
        _frame(PTYPE_FILE_DATA, (1).to_bytes(4, "big")),
        _frame(PTYPE_FILE_END, b"ok\r\n") + _frame(PTYPE_NORMAL_INFO, b"Info: upload success: /sd/gcodes/u.nc.\r\n"),
    ])
    protocol.TRANSFER_START_DELAY_S = 0.0
    protocol.TRANSFER_ABORT_SETTLE_S = 0.0
    uploaded = protocol.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/u.nc", "timeout_ms": 60})
    assert uploaded["frames"] == 1
    kinds = [kind for kind, _ in _decode(io.sent)]
    assert kinds[:2] == [PTYPE_CTRL_SINGLE, PTYPE_FILE_START]
    assert PTYPE_CTRL_MULTI in kinds  # 回退发了 0xA2 upload
    idx_a2 = kinds.index(PTYPE_CTRL_MULTI)
    assert _decode(io.sent)[idx_a2][1] == b"upload /sd/gcodes/u.nc"
    protocol.close()


def test_upload_cancel_sent_when_device_stops_answering(device: CarveraProtocol, tmp_path: Path) -> None:
    """传输中途设备不应答：上位机超时后必须发 0xB5，让设备退出传输态。"""
    device.connect()
    sim: CarveraDeviceSim = device._io.device
    local = tmp_path / "big.nc"
    local.write_bytes(b"G21\n" * 6000)  # 24000 字节 = 3 帧（帧长 8192）
    original_handle = sim._handle_transfer

    def stall_after_data(frame):
        if frame.type == PTYPE_FILE_DATA and len(frame.payload) > 4:
            return []  # 设备收到第 1 帧数据后“卡住”，不再发任何帧
        return original_handle(frame)

    sim._handle_transfer = stall_after_data
    device.TRANSFER_ABORT_SETTLE_S = 0.0
    device.TRANSFER_START_DELAY_S = 0.0
    sent = _record_writes(device)
    with pytest.raises(ProtocolError, match="超时"):
        device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/big.nc", "timeout_ms": 200})
    assert any(kind == 0xB5 for kind, _ in _decode(sent))  # 取消帧
    # 设备已退出传输态：之后普通指令能正常应答
    assert sim._upload is None
    assert device.execute("version", {}) == SIM_VERSION


def test_download_cancel_sent_when_device_stops_answering(device: CarveraProtocol, tmp_path: Path) -> None:
    device.connect()
    sim: CarveraDeviceSim = device._io.device
    original_handle = sim._handle_transfer

    def stall(frame):
        return [] if frame.type == PTYPE_FILE_DATA else original_handle(frame)

    sim._handle_transfer = stall
    device.TRANSFER_ABORT_SETTLE_S = 0.0
    sent = _record_writes(device)
    with pytest.raises(ProtocolError, match="超时"):
        device.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(tmp_path / "x.nc"), "timeout_ms": 100})
    assert any(kind == 0xB5 for kind, _ in _decode(sent))
    assert sim._download is None
    assert device.execute("version", {}) == SIM_VERSION


def test_device_cancel_reports_reason(device: CarveraProtocol, tmp_path: Path) -> None:
    """设备回 0xB5 取消帧时原因在随后的 0x90 里（文件不存在 / 机器 busy）。"""
    device.TRANSFER_ABORT_SETTLE_S = 0.0
    with pytest.raises(ProtocolError, match="设备取消了文件传输：Error: failed to open file"):
        device.execute("download_file", {"path": "/sd/gcodes/ghost.nc", "local_path": str(tmp_path / "g.nc")})
    # 设备已自行结束传输：出错收尾时不再发取消帧
    assert device._io.device._download is None


def test_download_and_play_reject_directory_path(device: CarveraProtocol, tmp_path: Path) -> None:
    """以 / 结尾的目录路径不能当文件下载或加工。"""
    with pytest.raises(ProtocolError, match="目录"):
        device.execute("download_file", {"path": "/sd/gcodes/Examples/", "local_path": str(tmp_path / "x.nc")})
    assert not (tmp_path / "x.nc").exists()
    with pytest.raises(ProtocolError, match="目录"):
        device.execute("play", {"path": "/sd/gcodes/Examples/"})


def test_download_timeout_includes_stage_and_device_notes(tmp_path: Path) -> None:
    """下载握手超时不能只报通用超时：要带出当前阶段、远端路径与期间收到的说明/非预期帧文本。"""
    protocol, io = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),              # HALT 预检
        _frame(PTYPE_NORMAL_INFO, b"Opening SD file ...\r\n")        # download 指令后只有文本/列表帧，没有 0xB1
        + _frame(PTYPE_LOAD_INFO, b"Examples/ is a directory\r\n"),
        b"",                                                         # 出错收尾的 0xB5 取消帧不再应答
    ])
    protocol.TRANSFER_ABORT_SETTLE_S = 0.0
    try:
        with pytest.raises(ProtocolError) as excinfo:
            protocol.execute("download_file", {
                "path": "/sd/gcodes/Examples", "local_path": str(tmp_path / "x.nc"), "timeout_ms": 120,
            })
        text = str(excinfo.value)
        assert "Carvera 设备响应超时" in text and "文件 MD5" in text
        assert "/sd/gcodes/Examples" in text and "120 ms" in text
        assert "Opening SD file" in text and "Examples/ is a directory" in text
        assert not (tmp_path / "x.nc").exists()
        assert 0xB5 in [kind for kind, _ in _decode(io.sent)]  # 仍发了取消帧退出设备传输态
    finally:
        protocol.close()


def test_download_local_directory_and_write_failure(device: CarveraProtocol, tmp_path: Path) -> None:
    """local_path 是目录（已存在或带末尾分隔符）时自动补远端文件名；写盘失败转成明确 ProtocolError。"""
    target_dir = tmp_path / "save_dir"
    target_dir.mkdir()
    result = device.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(target_dir)})
    assert Path(result["local_path"]) == target_dir / "demo.nc"
    assert (target_dir / "demo.nc").read_bytes()

    result2 = device.execute("download_file", {
        "path": "/sd/gcodes/demo.nc", "local_path": str(tmp_path / "new_dir") + "/",
    })
    assert Path(result2["local_path"]) == tmp_path / "new_dir" / "demo.nc"
    assert (tmp_path / "new_dir" / "demo.nc").exists()

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    with pytest.raises(ProtocolError, match="本地保存失败"):
        device.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(blocker / "x.nc")})
    # 传输已正常结束，写盘失败不应影响后续设备通讯
    assert device.execute("version", {}) == SIM_VERSION


def test_download_reports_stale_device_md5_without_failing(tmp_path: Path) -> None:
    """设备的 MD5 来自旁路文件，可能过期：对不上只记录（md5_ok=False），不判失败。"""
    protocol, _ = _scripted([
        _frame(PTYPE_STATUS_RES, b"<Idle|MPos:0,0,0>"),          # HALT 预检：设备空闲
        _frame(PTYPE_FILE_MD5, b"0" * 32),
        _frame(PTYPE_FILE_VIEW, (1).to_bytes(4, "big") + (8192).to_bytes(2, "big")),
        _frame(PTYPE_FILE_DATA, (1).to_bytes(4, "big") + b"G21\n"),
        _frame(PTYPE_FILE_END, b"ok\r\n"),
    ])
    target = tmp_path / "stale.nc"
    result = protocol.execute("download_file", {"path": "/sd/x.nc", "local_path": str(target), "timeout_ms": 300})
    assert target.read_bytes() == b"G21\n"
    assert result["md5_ok"] is False and result["device_md5"] == "0" * 32
    protocol.close()


# ---------- 仿真器对齐固件的其他行为 ----------


def test_simulator_mirrors_firmware_replies(device: CarveraProtocol) -> None:
    # 设备拒绝执行的应答（文件不存在、状态不符）按错误抛出，不再当成功文本回显
    with pytest.raises(ProtocolError, match="open file failed"):
        device.execute("play", {"path": "/sd/gcodes/ghost.nc"})
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    with pytest.raises(ProtocolError, match="Currently printing"):
        device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    assert device.execute("abort", {}) == "Aborted playing or paused file."  # 线上原文行尾带空格，text API 去首尾空白
    with pytest.raises(ProtocolError, match="Not currently playing"):
        device.execute("abort", {})
    # HALT 状态下固件忽略 Player 指令
    device.execute("estop", {})
    with pytest.raises(ProtocolError, match="HALT 状态下固件忽略"):
        device.execute("abort", {"timeout_ms": 200})


# ---------- TCP：设备端 10 秒无通讯自动断开 ----------


class _ReconnectingTcpDevice:
    """可接受多次连接的本机 TCP 假设备（应答交给 CarveraDeviceSim）。"""

    def __init__(self) -> None:
        self.sim = CarveraDeviceSim()
        self.connections = 0
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self._running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while self._running:
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections += 1
            parser = FrameParser()
            with conn:
                while True:
                    try:
                        data = conn.recv(4096)
                    except OSError:
                        break
                    if not data:
                        break
                    for frame in parser.feed(data):
                        for response in self.sim.handle(frame):
                            conn.sendall(pack_frame(response.type, response.payload))

    def close(self) -> None:
        self._running = False
        self.listener.close()
        self.thread.join(timeout=2)


def test_tcp_reconnects_after_idle_timeout() -> None:
    """固件的 TCP 服务器在客户端 10 秒无通讯后断开：空闲后的下一次请求先重建连接。"""
    server = _ReconnectingTcpDevice()
    protocol = create_protocol(
        "carvera", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": server.port, "timeout_ms": 1000},
    )
    try:
        protocol.connect()
        assert protocol.execute("version", {}) == SIM_VERSION
        protocol._io.IDLE_RECONNECT_S = 0.05  # 缩短空闲阈值（固件实际为 10 秒）
        time.sleep(0.1)
        assert protocol.execute("version", {}) == SIM_VERSION
        assert server.connections == 2
    finally:
        protocol.close()
        server.close()


def test_tcp_reconnects_and_resends_after_connection_drop() -> None:
    """发送时连接已被设备断开：重连一次并把同一条指令重发出去。"""
    server = _ReconnectingTcpDevice()
    protocol = create_protocol(
        "carvera", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": server.port, "timeout_ms": 1000},
    )
    try:
        assert protocol.execute("version", {}) == SIM_VERSION
        protocol._io._socket.close()  # 模拟设备端已断开
        assert protocol.execute("model_info", {})["model"] == "A1S"
        assert server.connections == 2
    finally:
        protocol.close()
        server.close()


def test_tcp_read_on_closed_connection_raises_protocol_error() -> None:
    """连接被设备关闭时读取抛 ProtocolError（而不是空转直到超时）。"""
    server = _ReconnectingTcpDevice()
    protocol = create_protocol(
        "carvera", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": server.port, "timeout_ms": 500},
    )
    try:
        protocol.execute("version", {})
        protocol._io._socket.shutdown(socket.SHUT_RDWR)
        with pytest.raises(ProtocolError, match="TCP"):
            protocol._io.read(0.2)
    finally:
        protocol.close()
        server.close()
