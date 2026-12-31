"""Carvera/Makera 通讯规约（V0.16）测试：帧编解码、CRC16、报文解析与端到端收发。

端到端用两条通路验证同一套协议逻辑：
- 内置仿真传输（transport=simulator），无需任何硬件与依赖；
- 本机 TCP 假设备（线程内 socket 服务 + CarveraDeviceSim），验证真实字节流收发。
"""
from __future__ import annotations

import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.protocols as protocol_module
from testsystem.carvera import (
    PTYPE_CTRL_MULTI,
    PTYPE_NORMAL_INFO,
    PTYPE_STATUS_RES,
    CarveraDeviceSim,
    CarveraFrame,
    FrameParser,
    crc16,
    pack_frame,
    parse_diag,
    parse_list_entry,
    parse_model,
    parse_status,
    parse_sys_time,
    parse_udp_broadcast,
    parse_wifi_entry,
)
from testsystem.protocols import CarveraProtocol, CommandInterrupted, ProtocolError, create_protocol, protocol_catalog
from testsystem.database import Database
from testsystem.hostwifi import HostWifiError

STATUS_EXAMPLE = (
    "<Idle|MPos:-1.0000,-1.0000,-1.0000,0.0000,0.0000"
    "|WPos:144.4120,158.7000,77.9550,8.0010,0.0000"
    "|F:0.0,3000.0,100.0|S:0.0,10000.0,100.0,0,27.0,25.0,0,0,0,0"
    "|T:1,-15.180|W:4.13|L:0, 0, 0, 0.0,100.0|P:1234,50,1200"
    "|A:1|O:-1.351|H:1|C:1,5,0,1|E:0,1,1,1234,5678>\n"
)
DIAG_EXAMPLE = "{S:0,10000|L:0,0|V:0,0|F:0,0|G:1|T:0|R:0|C:0|E:0,0,0,0,0,1,1,0|P:0,0|A:0,0|I:0|RSSI:-37}\n"


# ---------- 帧编解码与 CRC16 ----------


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("modbus", 0x4B37),
        ("ccitt-false", 0x29B1),
        ("xmodem", 0x31C3),
        ("arc", 0xBB3D),
    ],
)
def test_crc16_variants_match_reference_vectors(variant: str, expected: int) -> None:
    assert crc16(b"123456789", variant) == expected


def test_crc16_rejects_unknown_variant() -> None:
    with pytest.raises(ValueError, match="CRC16"):
        crc16(b"data", "unknown")


def test_pack_frame_layout_and_roundtrip() -> None:
    frame = pack_frame(0xA2, "version".encode())
    assert frame.startswith(b"\x86\x68") and frame.endswith(b"\x55\xAA")
    # 数据长度 = 报文类型 + 数据内容 + CRC16 = 1 + 7 + 2
    assert int.from_bytes(frame[2:4], "big") == 10
    parsed = FrameParser().feed(frame)
    assert len(parsed) == 1
    assert parsed[0].type == 0xA2 and parsed[0].text == "version"


def test_frame_parser_resyncs_after_garbage_and_bad_crc() -> None:
    good = pack_frame(0x90, b"ok")
    bad = bytearray(good)
    bad[5] ^= 0xFF  # 破坏 CRC
    parser = FrameParser()
    frames = parser.feed(b"\x00\xff" + bytes(bad) + good)
    assert [(f.type, f.text) for f in frames] == [(0x90, "ok")]


def test_frame_parser_handles_split_frames() -> None:
    parser = FrameParser()
    frame = pack_frame(0x81, STATUS_EXAMPLE.encode())
    assert parser.feed(frame[:7]) == []
    parsed = parser.feed(frame[7:])
    assert len(parsed) == 1 and parsed[0].type == 0x81


# ---------- 上行报文解析 ----------


def test_parse_status_uses_documented_fields() -> None:
    status = parse_status(STATUS_EXAMPLE)
    assert status["state"] == "Idle"
    assert status["mpos"] == [-1.0, -1.0, -1.0, 0.0, 0.0]
    assert status["feed"] == {"current": 0.0, "target": 3000.0, "override": 100.0}
    assert status["spindle"]["target"] == 10000.0
    assert status["spindle"]["cabinet_temp"] == 25.0
    assert status["tool"] == {"number": 1, "tlo": -15.18}
    assert status["probe_voltage"] == 4.13
    assert status["progress"] == {"line": 1234, "percent": 50, "remaining_s": 1200}
    assert status["config"] == {"machine_code": 1, "factory_code": 5, "inch": 0, "absolute": 1}
    assert status["ext"] == {
        "file_transfer": 0, "timelapse_auto": 1, "timelapse_recording": 1,
        "tf_used_mb": 1234, "tf_total_mb": 5678,
    }


def test_parse_diag_uses_documented_fields() -> None:
    diag = parse_diag(DIAG_EXAMPLE)
    assert diag["spindle"] == {"on": 0, "rpm": 10000}
    assert diag["limits"]["cover"] == 1
    assert diag["estop"] == 0
    assert diag["rssi"] == -37


def test_parse_diag_accepts_a1s_v0013_extra_fields() -> None:
    """A1S v0.0.13 诊断新增 M（机舱风扇）、D、MQL 字段；旧格式没有这些字段也不报错。"""
    diag = parse_diag("{S:0,10000|G:1,0,0,0,0|M:1,70|D:0|MQL:1|I:0}")
    assert diag["machinefan"] == {"on": 1, "power": 70}
    assert diag["diag_d"] == 0
    assert diag["mql"] == 1
    assert parse_diag(DIAG_EXAMPLE).get("machinefan") is None


def test_parse_status_accepts_tool_t3_and_t4_fields() -> None:
    """状态 T 字段：A1S 手动换刀为 3 段（含下一把刀号）；A1ATSC 待确认时 4 段（含动作码）。"""
    t3 = parse_status("<Idle|T:1,-15.180,2>")["tool"]
    assert t3 == {"number": 1, "tlo": -15.18, "next_number": 2}
    t4 = parse_status("<Idle|T:1,-15.180,8888,2>")["tool"]
    assert t4 == {"number": 1, "tlo": -15.18, "next_number": 8888, "next_action": 2}


def test_parse_query_responses() -> None:
    model = parse_model("model = C1, 1, 4, 1085,Idle")
    assert model == {"raw": "model = C1, 1, 4, 1085,Idle", "model": "C1", "type_code": 1,
                     "config_code": 4, "probe_address": 1085, "state": "Idle"}
    sys_time = parse_sys_time("sys-time-data = 2026/04/09 16:20,61737,881")
    assert sys_time["first_power_on"] == "2026/04/09 16:20"
    assert sys_time["total_power_on"] == 61737
    assert sys_time["total_running"] == 881


def test_parse_list_wifi_and_broadcast_entries() -> None:
    assert parse_list_entry("test/ 0") == {"name": "test/", "raw": "test/ 0", "directory": True, "size": 0, "date": ""}
    entry = parse_list_entry("gcode.nc 10240 2026-04-01 13:57")
    assert entry["size"] == 10240 and entry["directory"] is False
    wifi = parse_wifi_entry("MakeraOffice_2L,1,-38,1")
    assert wifi == {"ssid": "MakeraOffice_2L", "raw": "MakeraOffice_2L,1,-38,1",
                    "auth": True, "rssi": -38, "connected": True}
    broadcast = parse_udp_broadcast("MakeraZ1_01001,192.168.4.1,2222,0,Idle")
    assert broadcast == {"name": "MakeraZ1_01001", "ip": "192.168.4.1", "port": 2222, "busy": False, "state": "Idle"}
    assert parse_udp_broadcast("bad,payload") is None


def test_parse_list_entry_keeps_names_with_spaces() -> None:
    """收集层把名称里的 0x01 还原成空格后才解析：名称按行尾的「大小 日期」切，带空格的名字不截断。"""
    entry = parse_list_entry("Y-0-280 (Min-210) - 副本.NC 283 20261223141020")
    assert (entry["name"], entry["size"], entry["date"], entry["directory"]) == (
        "Y-0-280 (Min-210) - 副本.NC", 283, "20261223141020", False,
    )
    folder = parse_list_entry("my jobs/ 0 20260101120000")
    assert folder["name"] == "my jobs/" and folder["directory"] is True and folder["size"] == 0
    # 名称本身以数字结尾不会被当成大小；带分隔符的日期照旧
    assert parse_list_entry("X-0-280 12 20260101120000")["name"] == "X-0-280"
    dashed = parse_list_entry("my job.nc 10240 2026-04-01 13:57")
    assert (dashed["name"], dashed["size"], dashed["date"]) == ("my job.nc", 10240, "2026-04-01 13:57")
    # 不带 -s 的目录项只有名称（名称里的空格不是分隔符）
    assert parse_list_entry("my jobs/") == {"name": "my jobs/", "raw": "my jobs/", "directory": True, "size": 0, "date": ""}


# ---------- 协议驱动（内置仿真传输） ----------


@pytest.fixture()
def device() -> CarveraProtocol:
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500})
    yield protocol
    protocol.close()


def test_request_status_and_diagnose_return_dicts(device: CarveraProtocol) -> None:
    status = device.request("?", timeout_ms=500)
    assert status["state"] == "Idle"
    assert status["spindle"]["target"] == 10000.0
    diag = device.request("diagnose", timeout_ms=500)
    assert diag["rssi"] == -37


def test_request_collect_mode_aggregates_load_frames(device: CarveraProtocol) -> None:
    # 固件把目录项以 \r\n 结尾攒进同一个 0x83 帧，日期为 YYYYMMDDhhmmss
    lines = device.request("ls -s /sd/gcodes", timeout_ms=500)
    assert lines == ["demo.nc 17 20260601120000"]
    with pytest.raises(ProtocolError, match="Could not open directory"):
        device.request("ls -s /sd/nowhere", timeout_ms=500)


def test_execute_query_operations(device: CarveraProtocol) -> None:
    assert device.execute("version", {}) == "0.0.13.0.0.9"  # A1S 新一代固件版本
    assert device.execute("sn", {}) == "A1SSIM0001"
    model = device.execute("model_info", {})
    assert model["model"] == "A1S" and model["probe_address"] == 1085
    sys_time = device.execute("sys_time_info", {})
    assert set(sys_time) >= {"first_power_on", "total_power_on", "total_running"}
    with pytest.raises(ProtocolError, match="不支持的 Carvera 操作"):
        device.execute("nonsense", {})


class _ScriptedIO:
    """按脚本应答的桩传输层：write 后吐出预置上行帧，可预置发送前已在缓冲区的滞留帧。"""

    def __init__(self, pending: bytes = b"", replies: list[bytes] | None = None):
        self._outbox = pending
        self._replies = list(replies or [])

    def write(self, data: bytes) -> None:
        if self._replies:
            self._outbox += self._replies.pop(0)

    def read(self, timeout_s: float) -> bytes:
        data, self._outbox = self._outbox, b""
        return data

    def close(self) -> None:
        pass


def test_request_skips_unrelated_status_frame(device: CarveraProtocol) -> None:
    """等待查询响应时收到状态帧（并发轮询滞留/设备主动上送）：跳过而非张冠李戴。"""
    device.connect()
    stale = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.encode(), device._variant)
    reply = pack_frame(PTYPE_NORMAL_INFO, b"version = 9.9.9", device._variant)
    device._io = _ScriptedIO(replies=[stale + reply])
    assert device.request("version", timeout_ms=500) == "version = 9.9.9"


def test_request_drains_stale_frames_before_send(device: CarveraProtocol) -> None:
    """发送前缓冲区里的迟到响应（如上一条流式指令的 ok）直接丢弃，不作为本指令响应。"""
    device.connect()
    stale = pack_frame(PTYPE_NORMAL_INFO, b"ok", device._variant)
    reply = pack_frame(PTYPE_NORMAL_INFO, b"version = 9.9.9", device._variant)
    device._io = _ScriptedIO(pending=stale, replies=[reply])
    assert device.request("version", timeout_ms=500) == "version = 9.9.9"


def test_io_lock_serializes_concurrent_access(device: CarveraProtocol) -> None:
    """设备互斥锁：其他线程持有锁时 execute 按“设备正忙”快速失败，而非并发收发。"""
    device.IO_LOCK_TIMEOUT_S = 0.05
    outcome: list[str] = []

    def contender() -> None:
        try:
            device.execute("status", {})
            outcome.append("acquired")
        except ProtocolError as exc:
            outcome.append(str(exc))

    device._io_lock.acquire()
    try:
        worker = threading.Thread(target=contender)
        worker.start()
        worker.join()
    finally:
        device._io_lock.release()
    assert outcome == ["设备正忙：上一条指令尚未执行完，请稍后重试"]


def test_execute_play_and_playing_file(device: CarveraProtocol) -> None:
    # 新一代固件 play 成功时不应答：驱动靠状态轮询确认加工已开始；abort 仍回固件原文
    assert device.execute("play", {"path": "/sd/gcodes/demo.nc"}) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    playing = device.execute("playing_file", {})
    assert playing["path"] == "/sd/gcodes/demo.nc"
    assert len(playing["md5"]) == 32
    status = device.execute("status", {})
    assert status["state"] == "Run"
    # 线上原文行尾带一个空格（固件原样）；帧 text API 去首尾空白，断言按 API 语义
    assert device.execute("abort", {}) == "Aborted playing or paused file."


def test_execute_override_range_check(device: CarveraProtocol) -> None:
    assert device.execute("set_feed_override", {"percent": 150}) == "ok"
    with pytest.raises(ProtocolError, match="50~200"):
        device.execute("set_spindle_override", {"percent": 300})


def test_file_download_upload_roundtrip(device: CarveraProtocol, tmp_path) -> None:
    local = tmp_path / "demo.nc"
    result = device.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(local)})
    assert result["size"] == 17 and local.read_bytes() == b"G21\nG1 X10 F3000\n"
    payload = b"G21\n" + b"G0 X5 Y5\n" * 3000  # 超过单帧长度，验证多帧传输
    local.write_bytes(payload)
    uploaded = device.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/up.nc"})
    assert uploaded["size"] == len(payload)
    back = tmp_path / "back.nc"
    device.execute("download_file", {"path": "/sd/gcodes/up.nc", "local_path": str(back)})
    assert back.read_bytes() == payload


def test_wifi_and_directory_operations(device: CarveraProtocol) -> None:
    ssids = device.execute("wifi_scan", {})
    # 固件在列表最前面先回一行扫描状态（按 SSID 长度截断成残缺 UTF-8），后面才是热点行；
    # 设备扫不到自己的热点（ESP32 的 STA 收不到自己 SoftAP 的 beacon，A1S v0.0.13 真机实测，仿真器同此语义）
    assert [item["ssid"] for item in ssids] == ["正在扫描WiFi网\ufffd", "MakeraOffice_2L", "OUCK", "MakerA_Test"]
    connected = device.execute("wifi_connect", {"ssid": "OUCK", "password": "88888888"})
    assert connected["ip"] == "192.168.4.100"
    # 连接失败：原因在 0x83 信息行里，0x85 只表示失败
    with pytest.raises(ProtocolError, match="No wifi ssid found"):
        device.execute("wifi_connect", {"ssid": "ghost", "password": "x"})
    # 断开 WiFi：带 -e 固件才回结束帧（不带 -e 时固件 1.0.9 没有结束帧，会一直等到超时）
    assert device.execute("wifi_disconnect", {}) == "Wifi Disconnected!"
    assert device.execute("rename", {"src": "/sd/gcodes/demo.nc", "dst": "/sd/gcodes/d2.nc"}) == "OK"
    assert device.execute("remove", {"path": "/sd/gcodes/d2.nc"}) == "OK"


def test_wifi_ap_info_cannot_see_own_ap(device: CarveraProtocol) -> None:
    """wifi_ap_info：设备自己的 wlan -e 扫不到自己的热点（与真机一致）；别的热点按名称找得到。"""
    own = device.execute("wifi_ap_info", {"ssid": "Makera_A1S_01001"})
    assert own["found"] is False and own["scan_count"] == 3
    other = device.execute("wifi_ap_info", {"ssid": "OUCK"})
    assert other["found"] is True and other["rssi"] == -70 and other["auth"] is True
    # 找不到：不抛错，found=False 且 message 带扫到的热点名
    missing = device.execute("wifi_ap_info", {"ssid": "NoSuchAp"})
    assert missing["found"] is False and "MakeraOffice_2L" in missing["message"]


def test_host_wifi_ap_info_simulated(device: CarveraProtocol) -> None:
    """host_wifi_ap_info（仿真）：电脑侧扫描能看到机器自己的热点，改名后跟着新名字；找不到不抛错。"""
    info = device.execute("host_wifi_ap_info", {"ssid": "Makera_A1S_01001"})
    assert info["found"] is True and info["rssi"] == -42 and info["rssi_estimated"] is False
    assert info["signal_pct"] == 100 and info["band"] == "2.4G" and info["auth"] == "OPEN"
    assert info["bssid"] and "电脑扫描找到热点" in info["message"] and "Makera_A1S_01001" in info["message"]
    # 设备 wifi_list 里的别的热点也看得到
    other = device.execute("host_wifi_ap_info", {"ssid": "OUCK"})
    assert other["found"] is True and other["rssi"] == -70 and other["auth"] == "RSN"
    missing = device.execute("host_wifi_ap_info", {"ssid": "NoSuchAp"})
    assert missing["found"] is False and missing["rssi"] is None and "MakeraOffice_2L" in missing["message"]
    # 固件实测：config-set 只改配置不改当前 SoftAP SSID；ap disable/enable（或重启）后才按新机器名出现
    device.execute("config_set", {"key": "wifi.machine_name", "value": "Makera_A1SATC_123456"})
    before_refresh = device.execute("host_wifi_ap_info", {"ssid": "Makera_A1SATC_123456"})
    assert before_refresh["found"] is False
    assert device.execute("host_wifi_ap_info", {"ssid": "Makera_A1S_01001"})["found"] is True

    refreshed = device.execute("softap_refresh", {"timeout_ms": 5000, "settle_ms": 0})
    assert refreshed["ok"] is True and refreshed["ssid"] == "Makera_A1SATC_123456"
    assert "AP disabled" in refreshed["disable_reply"] and "AP enabled" in refreshed["enable_reply"]
    renamed = device.execute("host_wifi_ap_info", {"ssid": "Makera_A1SATC_123456"})
    assert renamed["found"] is True and renamed["rssi"] == -42
    assert device.execute("host_wifi_ap_info", {"ssid": "Makera_A1S_01001"})["found"] is False


def test_ap_get_returns_firmware_reply_format(device: CarveraProtocol) -> None:
    """ap get 仿真应答对齐固件原文 sub_4201a3c8：AP enable=%d ssid=%s password=%s channel=%u。"""
    line = device.execute("raw", {"command": "ap get"})
    assert line == "AP enable=1 ssid=Makera_A1S_01001 password=NULL channel=1"
    sim = device._io.device
    sim.ap_password = "12345678"
    sim.ap_channel = 9
    assert device.execute("raw", {"command": "ap get"}) == (
        "AP enable=1 ssid=Makera_A1S_01001 password=12345678 channel=9"
    )
    # config-set 只改配置不改当前生效热点名；softap_refresh 之后才跟着新名字
    device.execute("config_set", {"key": "wifi.machine_name", "value": "Makera_A1SATC_123456"})
    assert "ssid=Makera_A1S_01001" in device.execute("raw", {"command": "ap get"})
    device.execute("softap_refresh", {"timeout_ms": 5000, "settle_ms": 0})
    assert "ssid=Makera_A1SATC_123456" in device.execute("raw", {"command": "ap get"})
    device.execute("raw", {"command": "ap disable"})
    assert device.execute("raw", {"command": "ap get"}).startswith("AP enable=0 ")


def test_host_wifi_connect_simulated(device: CarveraProtocol) -> None:
    """host_wifi_connect（仿真）：当前热点名匹配才成功；名称不符或 AP 关闭报错。"""
    ok = device.execute("host_wifi_connect", {"ssid": "Makera_A1S_01001"})
    assert ok["connected"] is True and ok["already"] is False and ok["ip"] == "192.168.4.2"
    assert ok["simulated"] is True and "仿真" in ok["message"]
    with pytest.raises(ProtocolError, match="不一致"):
        device.execute("host_wifi_connect", {"ssid": "Makera_A1SATC_9999999"})
    device.execute("config_set", {"key": "wifi.machine_name", "value": "Makera_A1SATC_123456"})
    # 改名后热点名还没刷新（未 softap_refresh）：仍按旧名匹配
    with pytest.raises(ProtocolError, match="不一致"):
        device.execute("host_wifi_connect", {"ssid": "Makera_A1SATC_123456"})
    device.execute("softap_refresh", {"timeout_ms": 5000, "settle_ms": 0})
    assert device.execute("host_wifi_connect", {"ssid": "Makera_A1SATC_123456"})["connected"] is True
    device.execute("raw", {"command": "ap disable"})
    with pytest.raises(ProtocolError, match="热点未开启"):
        device.execute("host_wifi_connect", {"ssid": "Makera_A1SATC_123456"})


def test_host_wifi_connect_real_transport(device: CarveraProtocol, monkeypatch) -> None:
    """真机链路 host_wifi_connect 走 connect_hotspot：参数透传、HostWifiError 变 ProtocolError。"""
    monkeypatch.setitem(device.config, "transport", "serial")
    seen: dict = {}

    def fake_connect(ssid, password, *, timeout_ms, interface, ip_prefix):
        seen.update(ssid=ssid, password=password, timeout_ms=timeout_ms, interface=interface, ip_prefix=ip_prefix)
        return {"connected": True, "ssid": ssid, "ip": "192.168.4.2", "message": "ok"}

    monkeypatch.setattr(protocol_module, "connect_hotspot", fake_connect)
    result = device._host_wifi_connect({"ssid": "Makera_A1SATC_0100017", "password": "12345678", "timeout_ms": 5000})
    assert result["connected"] is True
    assert seen == {
        "ssid": "Makera_A1SATC_0100017", "password": "12345678", "timeout_ms": 5000,
        "interface": None, "ip_prefix": "192.168.4.",
    }

    def timeout_connect(ssid, password, *, timeout_ms, interface, ip_prefix):
        raise HostWifiError(f"{timeout_ms} ms 内未连上热点「{ssid}」并拿到 192.168.4. 网段地址")

    monkeypatch.setattr(protocol_module, "connect_hotspot", timeout_connect)
    with pytest.raises(ProtocolError, match="电脑连接 WiFi 热点失败.*未连上热点"):
        device._host_wifi_connect({"ssid": "Makera_A1SATC_0100017"})
    with pytest.raises(ProtocolError, match="ip_prefix"):
        device._host_wifi_connect({"ssid": "Makera_A1SATC_0100017", "ip_prefix": "192.168.4"})


def test_softap_refresh_rejects_tcp_link(device: CarveraProtocol) -> None:
    """softap_refresh 在 TCP 链路上直接拒绝（避免关开热点自断当前通讯）。"""
    device.config["transport"] = "tcp"
    with pytest.raises(ProtocolError, match="TCP"):
        device._softap_refresh({"timeout_ms": 2000}, 2000)


def test_ble_scan_sim_and_stale_ble_name(device: CarveraProtocol) -> None:
    """ble_scan 仿真：默认能找到当前 MK_ 名；预置旧广播名（模拟未断电重启）时按新名找不到并列出附近旧名。"""
    found = device.execute("ble_scan", {"device_name": "Makera_A1S_01001", "timeout_ms": 1000})
    assert found["found"] is True and found["device_name"] == "MK_Makera_A1S_01001" and found["address"]

    sim = device._io.device
    sim.ble_fixed_name = "MK_Makera_A1S_01001"
    device.execute("config_set", {"key": "wifi.machine_name", "value": "Makera_A1SATC_9999999"})
    stale = device.execute("ble_scan", {"device_name": "Makera_A1SATC_9999999", "timeout_ms": 1000})
    assert stale["found"] is False and stale["address"] == ""
    assert "MK_Makera_A1S_01001" in stale["nearby_names"] and "断电" in stale["message"]


def test_ble_scan_real_transport_uses_pc_radio(device: CarveraProtocol, monkeypatch) -> None:
    """真机链路 ble_scan 不依赖串口连接：轮询扫到目标即返回，扫不到返回 found=False 与附近蓝牙名。"""
    from testsystem import blufi as blufi_module

    monkeypatch.setitem(device.config, "transport", "serial")
    monkeypatch.setattr(device, "connect", lambda: (_ for _ in ()).throw(AssertionError("不应连接串口")))
    calls: list[dict] = []

    def fake_scan(**kwargs):
        calls.append(kwargs)
        return [
            {"name": "MK_Makera_A1SATC_0100010", "address": "AA:BB:CC:DD:EE:10", "rssi": -61},
            {"name": "MK_Makera_A1SATC_0100017", "address": "AA:BB:CC:DD:EE:17", "rssi": -48},
        ] if len(calls) >= 2 else [{"name": "MK_Makera_A1SATC_0100010", "address": "AA:BB:CC:DD:EE:10", "rssi": -61}]

    monkeypatch.setattr(blufi_module, "scan_devices", fake_scan)
    hit = device.execute("ble_scan", {"device_name": "Makera_A1SATC_0100017", "timeout_ms": 5000, "scan_window_ms": 1000, "poll_ms": 0})
    assert hit["found"] is True and hit["address"] == "AA:BB:CC:DD:EE:17" and len(calls) == 2

    monkeypatch.setattr(blufi_module, "scan_devices", lambda **kw: [
        {"name": "MK_Makera_A1SATC_0100010", "address": "AA:BB:CC:DD:EE:10", "rssi": -61},
    ])
    miss = device.execute("ble_scan", {"device_name": "Makera_A1SATC_9999999", "timeout_ms": 1200, "scan_window_ms": 1000, "poll_ms": 0})
    assert miss["found"] is False and "MK_Makera_A1SATC_0100010" in miss["nearby_names"]


def test_host_wifi_ap_info_real_transport(device: CarveraProtocol, monkeypatch) -> None:
    """真机传输下 host_wifi_ap_info 走真实电脑侧扫描：找不到返回 found=False；扫描做不了报成 ProtocolError。

    直接调 _host_wifi_ap_info：execute 会按改过的 transport 重连 TCP，这里只测电脑侧扫描这条分支。
    """
    monkeypatch.setitem(device.config, "transport", "tcp")
    monkeypatch.setattr(protocol_module, "find_network", lambda ssid, timeout_ms: (None, []))
    missing = device._host_wifi_ap_info({"ssid": "Makera_A1SATC_0100017"}, 15000)
    assert missing["found"] is False and missing["rssi"] is None and "没有热点" in missing["message"]

    def no_adapter(ssid: str, timeout_ms: int) -> None:
        raise HostWifiError("没有可用的无线网卡接口")

    monkeypatch.setattr(protocol_module, "find_network", no_adapter)
    with pytest.raises(ProtocolError, match="电脑侧 WiFi 扫描失败.*无线网卡"):
        device._host_wifi_ap_info({"ssid": "Makera_A1SATC_0100017"}, 15000)
    # ssid 引用的变量未定义（null）：按缺失报错，不拿 "None" 去扫
    with pytest.raises(ProtocolError, match="ssid.*null"):
        device._host_wifi_ap_info({"ssid": None}, 15000)


def test_wifi_ap_info_null_param_is_not_literal_none(device: CarveraProtocol) -> None:
    """ssid 取到 null（${变量} 未定义，如单步调试只跑本项）按缺失报错：不能拿着热点名 "None" 去找。"""
    with pytest.raises(ProtocolError, match="ssid.*null"):
        device.execute("wifi_ap_info", {"ssid": None})


def test_wifi_ap_info_skips_firmware_status_line(device: CarveraProtocol, monkeypatch) -> None:
    """固件在列表最前面先回一行扫描状态（真机「正在扫描WiFi网…」）：不算热点、不进 message。"""
    monkeypatch.setattr(
        device, "request",
        lambda *args, **kwargs: [
            "正在扫描WiFi网\x8d", "MakerA_Test,1,-40,1", "CARVERA_WIFI_015702,0,-59,0",
        ],
    )
    missing = device.execute("wifi_ap_info", {"ssid": "Makera_A1SATC_0100017"})
    assert missing["found"] is False and missing["scan_count"] == 2
    assert "正在扫描" not in missing["message"] and "MakerA_Test" in missing["message"]
    # 没装 WiFi 模块的板子只回一行文字：一个热点行都没有时把固件原话带出来
    monkeypatch.setattr(device, "request", lambda *args, **kwargs: ["No wlan detected"])
    empty = device.execute("wifi_ap_info", {"ssid": "Makera_A1SATC_0100017"})
    assert empty["scan_count"] == 0 and "No wlan detected" in empty["message"]


def test_switch_transport_sim_is_noop(device: CarveraProtocol) -> None:
    """仿真传输没有真实链路可切：switch_transport 记录参数并放行，流程后续项能继续跑。"""
    result = device.execute("switch_transport", {"transport": "tcp"})
    assert result["transport"] == "tcp" and "仿真" in result["message"]


def test_switch_transport_match_name_and_fallback(monkeypatch) -> None:
    """switch_transport 按机器名精确匹配广播设备：匹配不到退回配置地址，绝不连到别的机器。"""
    from types import SimpleNamespace

    from testsystem import protocols as protocols_module

    def make_device() -> CarveraProtocol:
        device = CarveraProtocol({"transport": "tcp", "host": "10.9.9.9", "tcp_port": 2222, "timeout_ms": 2000})
        monkeypatch.setattr(device, "connect", lambda: None)
        monkeypatch.setattr(device, "request", lambda *args, **kwargs: {"state": "Idle"})
        monkeypatch.setattr(device, "_io", SimpleNamespace(close=lambda: None), raising=False)
        device.connected = True
        return device

    others = [{"name": "Makera_A1SATC_111111", "ip": "10.0.0.8", "port": 2222, "busy": False}]
    ours = {"name": "Makera_A1SATC_123456", "ip": "192.168.4.1", "port": 2222, "busy": False}
    with_name = lambda *args, **kwargs: others + [ours]  # noqa: E731
    without_ours = lambda *args, **kwargs: others  # noqa: E731

    # 广播里有同名的本机 → 用广播地址（即使配置里是别的地址）
    monkeypatch.setattr(protocols_module, "discover_carvera_devices", with_name)
    result = make_device().execute("switch_transport", {"match_name": "Makera_A1SATC_123456"})
    assert result["host"] == "192.168.4.1"

    # 广播里没有本机（比如电脑没连机器热点、只听到工厂网其它机器）→ 退回配置地址，不连别家
    monkeypatch.setattr(protocols_module, "discover_carvera_devices", without_ours)
    result = make_device().execute("switch_transport", {"match_name": "Makera_A1SATC_123456"})
    assert result["host"] == "10.9.9.9"

    # 不给 match_name 且发现多台 → 报错要求明确 host（不猜）
    monkeypatch.setattr(protocols_module, "discover_carvera_devices", with_name)
    with pytest.raises(ProtocolError, match="多台设备"):
        make_device().execute("switch_transport", {})


def test_test_connection_reports_machine_state(device: CarveraProtocol) -> None:
    result = device.test_connection()
    assert result["ok"] is True and "Idle" in result["message"]


def test_protocol_catalog_includes_carvera() -> None:
    entry = next(item for item in protocol_catalog() if item["name"] == "carvera")
    assert entry["driver_available"] is True
    keys = {field["key"] for field in entry["fields"]}
    assert {"transport", "crc16_variant", "timeout_ms"} <= keys


# ---------- 忙态识别：上一条未回 ok 时的下发拦截与超时分级 ----------


class _RecordingIO(_ScriptedIO):
    """记录写入帧的桩传输层：验证“忙时拦截”确实没有把新指令发到线上。"""

    def __init__(self, pending: bytes = b"", replies: list[bytes] | None = None):
        super().__init__(pending=pending, replies=replies)
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        super().write(data)


def _status_frame(protocol: CarveraProtocol, state: str) -> bytes:
    return pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("<Idle|", f"<{state}|").encode(), protocol._variant)


def test_timeout_when_device_busy_reports_busy(device: CarveraProtocol) -> None:
    """M490.1 这类动作指令超时但设备仍在执行（状态 Run）：报“设备忙”而不是裸超时。

    固件串行处理指令、执行完才回 ok（M490.1 夹刀要等运动队列排空再走行程），
    超时多数是“还在执行”而非通讯故障；状态帧由固件轮询应答，忙时仍能回答。
    """
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._io = _ScriptedIO(replies=[b"", _status_frame(device, "Run")])
    with pytest.raises(ProtocolError, match="设备忙.*状态 Run"):
        device.request("M490.1", timeout_ms=150)
    assert device._unacked_command == "M490.1"


def test_timeout_when_idle_reports_unanswered(device: CarveraProtocol) -> None:
    """超时且设备空闲：指令多半被静默丢弃或不受支持，如实说，别让用户等。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._io = _ScriptedIO(replies=[b"", _status_frame(device, "Idle")])
    with pytest.raises(ProtocolError, match="空闲.*未应答"):
        device.request("M9999", timeout_ms=150)


def test_timeout_when_alarm_reports_halt(device: CarveraProtocol) -> None:
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._io = _ScriptedIO(replies=[b"", _status_frame(device, "Alarm")])
    with pytest.raises(ProtocolError, match="Alarm/HALT.*解锁"):
        device.request("M490.1", timeout_ms=150)


def test_timeout_with_dead_status_keeps_plain_message(device: CarveraProtocol) -> None:
    """状态也问不动：真无响应，维持“设备响应超时”，不编造忙闲结论。"""
    device.BUSY_PROBE_TIMEOUT_MS = 150
    device.connect()
    device._io = _ScriptedIO(replies=[b"", b""])
    with pytest.raises(ProtocolError, match="设备响应超时") as raised:
        device.request("M490.1", timeout_ms=150)
    assert "设备忙" not in str(raised.value)


def test_unacked_command_blocks_next_send_while_busy(device: CarveraProtocol) -> None:
    """上一条未回 ok 且设备仍忙：新指令一个字节都不下发（发也得不到应答），明确报“设备忙”。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._unacked_command, device._unacked_since = "M490.1", time.monotonic() - 7
    io = _RecordingIO(replies=[_status_frame(device, "Run")])
    device._io = io
    with pytest.raises(ProtocolError, match="设备忙.*M490.1.*未下发"):
        device.request("G0X1", timeout_ms=150)
    assert all(b"G0X1" not in frame for frame in io.writes)


def test_unacked_home_in_home_state_explains_homing_in_progress(device: CarveraProtocol) -> None:
    """归零进行中再次点归零：提示“正在归零，无需重复操作”，不再显示“设备忙/归零失败”。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._unacked_command, device._unacked_since = "$H", time.monotonic() - 9
    io = _RecordingIO(replies=[_status_frame(device, "Home")])
    device._io = io
    with pytest.raises(ProtocolError, match="正在归零.*HOME.*\\$H.*无需重复操作"):
        device.request("$H", timeout_ms=150)
    assert all(b"$H" not in frame for frame in io.writes)


def test_home_timeout_classified_as_homing_in_progress(device: CarveraProtocol) -> None:
    """$H 超时后状态为 HOME：说明正在归零，而不是泛泛的设备忙。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._io = _ScriptedIO(replies=[b"", _status_frame(device, "Home")])
    with pytest.raises(ProtocolError, match="正在归零.*HOME"):
        device.request("$H", timeout_ms=150)


def test_home_operation_uses_dedicated_long_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """设备操控页点归零不传 timeout：$H 必须用专门的长时间超时，不能被通讯项默认 2s 判超时。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    protocol.connect()
    captured: dict[str, object] = {}

    def fake_request(data, encoding=None, timeout_ms=1000, options=None):
        captured["command"] = data
        captured["timeout_ms"] = timeout_ms
        return "ok"

    monkeypatch.setattr(protocol, "request", fake_request)
    assert protocol.execute("home", {}) == "ok"
    assert captured["command"] == "$H"
    assert captured["timeout_ms"] == protocol.HOME_TIMEOUT_MS
    assert protocol.execute("home", {"timeout_ms": 5000}) == "ok"
    assert captured["timeout_ms"] == 5000
    protocol.close()


def test_spindle_on_uses_spinup_timeout_unless_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """M3 等主轴升速才回 ok（实测 10k 约 2.5s）：手动默认 15s 预算，不能被普通 2s 超时误判未应答。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    protocol.connect()
    captured: dict[str, object] = {}

    def fake_request(data, encoding=None, timeout_ms=1000, options=None):
        captured["command"] = data
        captured["timeout_ms"] = timeout_ms
        return "ok"

    monkeypatch.setattr(protocol, "request", fake_request)
    assert protocol.execute("spindle_on", {"rpm": 10000}) == "ok"
    assert captured == {"command": "M3 S10000", "timeout_ms": protocol.SPINDLE_ON_TIMEOUT_MS}
    assert protocol.execute("spindle_on", {"rpm": 8000, "timeout_ms": 6000}) == "ok"
    assert captured == {"command": "M3 S8000", "timeout_ms": 6000}
    protocol.close()


def test_spindle_off_uses_settle_timeout_unless_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """M5 物理停主轴快但 ok 迟到（实测约 3s）：默认 10s 等住 ok，不被 2s 默认超时误报失败。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    protocol.connect()
    captured: dict[str, object] = {}

    def fake_request(data, encoding=None, timeout_ms=1000, options=None):
        captured["command"] = data
        captured["timeout_ms"] = timeout_ms
        return "ok"

    monkeypatch.setattr(protocol, "request", fake_request)
    assert protocol.execute("spindle_off", {}) == "ok"
    assert captured == {"command": "M5", "timeout_ms": protocol.SPINDLE_OFF_TIMEOUT_MS}
    assert protocol.execute("spindle_off", {"timeout_ms": 5000}) == "ok"
    assert captured == {"command": "M5", "timeout_ms": 5000}
    protocol.close()


def test_spindle_off_not_blocked_by_unacked_run_state(device: CarveraProtocol) -> None:
    """主轴旋转时固件 ? 上报 RUN：M5 是停主轴逃生指令，必须在状态探测之前就直达设备。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._unacked_command, device._unacked_since = "M3 S10000", time.monotonic() - 10
    ok_frame = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", device._variant)
    io = _RecordingIO(replies=[ok_frame])
    device._io = io
    assert device.execute("spindle_off", {"timeout_ms": 300}) == "ok"
    assert len(io.writes) == 1
    frame = protocol_module.parse_frame(io.writes[0], device._variant)
    assert frame.payload.decode("utf-8") == "M5"


def test_late_ok_during_drain_clears_unacked_marker(device: CarveraProtocol) -> None:
    """超时才回、随后被清缓冲吸收的迟到 ok：说明上一条已执行完，不能继续记未应答。"""
    device.connect()
    device._unacked_command = "M3 S10000"
    late_ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", device._variant)
    device._io = _ScriptedIO(pending=late_ok)
    device._drain_stale_frames()
    assert device._unacked_command == ""


def test_late_ok_absorbed_by_status_poll_clears_unacked_marker(device: CarveraProtocol) -> None:
    """迟到 ok 在后台 ? 轮询读帧阶段到达：跳过它并清未应答标记，同时正常读到本次状态。"""
    device.connect()
    device._unacked_command = "M3 S10000"
    late_ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", device._variant)
    device._io = _ScriptedIO(replies=[late_ok + _status_frame(device, "Run")])
    status = device.request("?", timeout_ms=300)
    assert status["state"] == "Run"
    assert device._unacked_command == ""


def test_manual_session_spindle_off_waits_for_short_lock() -> None:
    from testsystem.manual_session import ManualCarveraSession

    assert "spindle_off" in ManualCarveraSession.CONTROL_OPS


def test_unacked_command_cleared_when_alarm_then_asks_unlock(device: CarveraProtocol) -> None:
    """设备 Alarm 说明上一条已被固件忽略：清掉标记并提示先解锁。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._unacked_command, device._unacked_since = "M490.1", time.monotonic() - 30
    device._io = _ScriptedIO(replies=[_status_frame(device, "Alarm")])
    with pytest.raises(ProtocolError, match="解锁"):
        device.request("G0X1", timeout_ms=150)
    assert device._unacked_command == ""


def test_unacked_command_proceeds_when_idle(device: CarveraProtocol) -> None:
    """空闲说明上一条已了结（ok 被滞留帧清理或本就无应答）：清标记，新指令照常下发。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    device._unacked_command, device._unacked_since = "M490.1", time.monotonic() - 30
    ok_reply = pack_frame(PTYPE_NORMAL_INFO, b"ok", device._variant)
    device._io = _ScriptedIO(replies=[_status_frame(device, "Idle"), ok_reply])
    assert device.request("M490.1", timeout_ms=300) == "ok"
    assert device._unacked_command == ""


def test_probe_commands_never_mark_unacked(device: CarveraProtocol) -> None:
    """? / diagnose 是探测手段本身：超时不进“未应答”标记，也不做忙闲分类。"""
    device.connect()
    device._io = _ScriptedIO(replies=[b""])
    with pytest.raises(ProtocolError, match="设备响应超时"):
        device.request("?", timeout_ms=150)
    assert device._unacked_command == ""


# ---------- 收尾屏障：收尾动作之前先等设备把在执行的指令做完（或停下） ----------


class _StateIO(_RecordingIO):
    """状态可控的桩传输层：? 回当前状态帧，abort 回固件原文（ok + Aborted…），其余指令回 ok；收到实时急停 0x18 后转 Alarm。"""

    def __init__(self, protocol: CarveraProtocol, state: str = "Run") -> None:
        super().__init__()
        self._protocol = protocol
        self.state = state
        self.probes = 0

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        payload = protocol_module.parse_frame(data, self._protocol._variant).payload
        if payload == b"?":
            self.probes += 1
            self._outbox += _status_frame(self._protocol, self.state)
        elif payload == b"\x18":
            self.state = "Alarm"
        elif payload == b"abort":
            self._outbox += pack_frame(PTYPE_NORMAL_INFO, b"ok\r\nAborted playing or paused file.\r\n", self._protocol._variant)
        else:
            self._outbox += pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", self._protocol._variant)


def _settle_setup(device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch, state: str = "Run") -> _StateIO:
    """收尾屏障走快速轮询，并换上状态可控的桩传输层。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    monkeypatch.setattr(device, "SETTLE_POLL_S", 0.01)
    monkeypatch.setattr(device, "SETTLE_ABORT_GRACE_S", 0.06)
    monkeypatch.setattr(device, "SETTLE_ESTOP_WAIT_S", 0.3)
    device.connect()
    io = _StateIO(device, state)
    device._io = io
    return io


def _sent_payloads(device: CarveraProtocol, io: _RecordingIO) -> list[bytes]:
    return [protocol_module.parse_frame(frame, device._variant).payload for frame in io.writes]


@pytest.mark.parametrize(("state", "pending"), [("Idle", ""), ("Idle", "M490.1"), ("Run", ""), ("Alarm", "")])
def test_settle_device_returns_at_once_when_device_accepts_commands(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch, state: str, pending: str,
) -> None:
    """设备空闲、已 Alarm，或只是主轴旋转 / 规划器排空（Run 但没有未应答指令）：控制台空闲、指令照常受理，不等也不发任何东西。"""
    io = _settle_setup(device, monkeypatch, state)
    device._unacked_command, device._unacked_since = pending, time.monotonic() - 5
    started = time.monotonic()
    outcome = device.settle_device(5000, hard=True)
    assert time.monotonic() - started < 0.5
    assert outcome["settled"] is True and outcome["escalated"] == ""
    assert outcome["state"] == state and outcome["pending"] == pending
    assert io.probes == 1 and _sent_payloads(device, io) == [b"?"]


def test_settle_device_waits_for_unacked_command_to_finish(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上一条指令没回 ok 且设备仍忙：等到它做完（状态回 Idle）才返回，期间的收尾指令才发得出去。"""
    io = _settle_setup(device, monkeypatch, "Run")
    device._unacked_command, device._unacked_since = "M490.1", time.monotonic() - 5
    timer = threading.Timer(0.15, lambda: setattr(io, "state", "Idle"))
    timer.daemon = True
    timer.start()
    try:
        outcome = device.settle_device(5000)
    finally:
        timer.cancel()
    assert outcome["settled"] is True and outcome["escalated"] == ""
    assert outcome["state"] == "Idle" and outcome["pending"] == "M490.1"
    assert 100 <= outcome["waited_ms"] < 2000 and io.probes >= 3
    assert set(_sent_payloads(device, io)) == {b"?"}


@pytest.mark.parametrize("state", ["Tool", "Home"])
def test_settle_device_waits_for_tool_script_and_homing(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """归零 / 换刀脚本进行中固件不受理新指令（与有没有未应答的指令无关）：等到结束再收尾。"""
    io = _settle_setup(device, monkeypatch, state)
    timer = threading.Timer(0.15, lambda: setattr(io, "state", "Idle"))
    timer.daemon = True
    timer.start()
    try:
        outcome = device.settle_device(5000)
    finally:
        timer.cancel()
    assert outcome["settled"] is True and outcome["escalated"] == ""
    assert outcome["state"] == "Idle" and outcome["waited_ms"] >= 100 and io.probes >= 3


def test_settle_device_aborts_then_gives_up_when_not_operator_stop(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等满仍忙：发 abort 再留一小会儿；不是操作员终止就不升级急停，如实报告设备没停下。"""
    io = _settle_setup(device, monkeypatch, "Run")
    device._unacked_command, device._unacked_since = "M6", time.monotonic() - 5
    started = time.monotonic()
    outcome = device.settle_device(120)
    elapsed = time.monotonic() - started
    sent = _sent_payloads(device, io)
    assert outcome["escalated"] == "abort" and outcome["settled"] is False
    assert outcome["state"] == "Run" and outcome["pending"] == "M6"
    assert sent.count(b"abort") == 1 and b"\x18" not in sent
    assert 0.1 <= elapsed < 2.0


def test_settle_device_estops_after_abort_on_operator_stop(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """操作员终止后设备仍不停（abort 管不住的换刀脚本等）：升级实时急停 0x18，设备进 Alarm 才算停下。"""
    io = _settle_setup(device, monkeypatch, "Tool")
    outcome = device.settle_device(120, hard=True)
    sent = _sent_payloads(device, io)
    assert outcome["escalated"] == "estop" and outcome["settled"] is True and outcome["state"] == "Alarm"
    assert sent.index(b"abort") < sent.index(b"\x18") and sent.count(b"\x18") == 1
    assert io.state == "Alarm"


def test_settle_device_reports_unsettled_when_status_probe_fails(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态都问不动（断线）：按未落定返回，不发 abort / 急停，也不抛错。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    io = _RecordingIO()
    device._io = io
    outcome = device.settle_device(1000, hard=True)
    assert outcome["settled"] is False and outcome["escalated"] == ""
    assert _sent_payloads(device, io) == [b"?"]


def test_settle_device_never_raises_when_wait_is_interrupted(
    device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待期间被外部打断（CommandInterrupted 继承 BaseException）：按未落定返回，不把异常带进收尾。"""
    io = _settle_setup(device, monkeypatch, "Run")
    device._unacked_command, device._unacked_since = "M6", time.monotonic() - 5

    def broken_sleep(seconds: float) -> None:
        raise CommandInterrupted("模拟等待被打断")

    monkeypatch.setattr(device, "_sleep", broken_sleep)
    outcome = device.settle_device(1000, hard=True)
    assert outcome["settled"] is False and outcome["escalated"] == "" and outcome["pending"] == "M6"
    assert set(_sent_payloads(device, io)) == {b"?"}


def test_raw_frame_empty_reply_appends_busy_note(device: CarveraProtocol) -> None:
    """HEX 帧没有收到任何应答且设备忙：结果附状态判定，前端不再只显示“没有收到应答”。"""
    device.BUSY_PROBE_TIMEOUT_MS = 200
    device.connect()
    frame = pack_frame(0xA2, b"M490.1", device._variant)
    device._io = _ScriptedIO(replies=[b"", _status_frame(device, "Run")])
    result = device.execute("raw_frame", {"frame": frame.hex(" ").upper(), "timeout_ms": 150})
    assert result["received"] == []
    assert "设备忙" in result["note"] and "Run" in result["note"]


def test_escape_commands_pass_busy_guard_while_playing(device: CarveraProtocol) -> None:
    """加工中 abort/estop/play 不被忙态拦截：固件内联应答它们，恰恰是最需要的中止手段。"""
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})  # A1S 静默成功，状态转 Run
    assert device.execute("status", {})["state"] == "Run"
    assert device.execute("abort", {}) == "Aborted playing or paused file."
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    device.execute("estop", {})
    assert device.execute("status", {})["state"] == "Alarm"


# ---------- 仿真器 A1S 新一代固件语义（真实应答协议） ----------


def test_sim_play_silence_and_homing_gate(device: CarveraProtocol) -> None:
    """A1S 真实语义：未回零 play 被拒并置 HALT（文案与停机原因同固件）；$X 解锁恢复。"""
    device.connect()
    sim = device._io.device
    sim.homed = False
    with pytest.raises(ProtocolError, match="Machine has not been homed"):
        device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    status = device.execute("status", {})
    assert status["state"] == "Alarm" and status["halt_reason"] == 15  # 15 = 未回零
    assert device.execute("unlock", {}) == "ok"
    assert device.execute("status", {})["state"] == "Idle"
    # 恢复回零标记后 play 走静默成功路径（回 “加工已开始…” 的状态轮询结论）
    sim.homed = True
    assert "加工已开始" in device.execute("play", {"path": "/sd/gcodes/demo.nc"})


def test_sim_halt_blocks_gcode_with_bang_bang(device: CarveraProtocol) -> None:
    """HALT 下 G 代码只回 !!、没有 ok 终帧：驱动超时并被分类为 Alarm 提示；M999 清 HALT。"""
    device.execute("estop", {})
    device.BUSY_PROBE_TIMEOUT_MS = 200
    with pytest.raises(ProtocolError, match="!!"):
        device.request("G91G0X10", timeout_ms=250)
    assert device.request("M999", timeout_ms=300) == "ok"  # WARNING 行在前，ok 终帧归一返回
    status = device.execute("status", {})
    assert status["state"] == "Idle" and status["halt_reason"] == 0
    assert device._io.device.homed is False  # HALT 后位置未知，固件要求重新回零
    device.execute("home", {})
    assert device._io.device.homed is True


def test_sim_atc_clamp_state_machine(device: CarveraProtocol) -> None:
    """M490.x 夹爪三态应答与固件原文一致（A1S ATCHandler）。"""
    device.connect()
    sim = device._io.device

    def send(command: str) -> list[str]:
        return [frame.text for frame in sim.handle(CarveraFrame(PTYPE_CTRL_MULTI, command.encode()))]

    assert send("M490.1") == ["ATC clamped!", "ok"]
    assert send("M490.1") == ["Already clamped!", "ok"]
    assert send("M490.2") == ["ATC loosed!", "ok"]
    assert send("M490.2") == ["Already loosed!", "ok"]
    sim.clamp_status = "UNHOMED"
    assert send("M490.1") == ["check ATC motor beginning......", "check ATC motor.", "ATC clamped!", "ok"]
    assert send("M490.0") == ["check ATC motor beginning......", "check ATC motor.", "ATC clamped!", "ok"]


def test_sim_transfer_slot_busy_text(device: CarveraProtocol) -> None:
    """传输槽独占：传输进行中再来 download 回新代固件的占用文案（不再静默）。"""
    device.connect()
    sim = device._io.device
    sim._upload = {"path": "/sd/gcodes/x.nc", "stage": "md5", "total": 0, "seq": 1, "data": bytearray()}
    try:
        text = device.request("download /sd/gcodes/demo.nc", timeout_ms=300)
        assert "Other client is currently uploading/downloading files" in text
    finally:
        sim._upload = None


def test_sim_estop_reports_halt_reason(device: CarveraProtocol) -> None:
    """急停回新一代固件原文并置 HALT 原因 13（急停触发），状态帧 H: 字段带出。"""
    assert device.execute("estop", {}) == "HALTED, M999 or $X to exit HALT state"
    status = device.execute("status", {})
    assert status["state"] == "Alarm" and status["halt_reason"] == 13


# ---------- 协议驱动（TCP 假设备，验证真实字节流） ----------


class _FakeTcpDevice:
    """线程内 TCP 假设备：按规约帧格式收发，业务应答交给 CarveraDeviceSim。"""

    def __init__(self) -> None:
        self.sim = CarveraDeviceSim()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        conn, _ = self.listener.accept()
        parser = FrameParser()
        with conn:
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                for frame in parser.feed(data):
                    for response in self.sim.handle(frame):
                        conn.sendall(pack_frame(response.type, response.payload))

    def close(self) -> None:
        self.listener.close()


def test_tcp_transport_end_to_end(tmp_path) -> None:
    server = _FakeTcpDevice()
    protocol = create_protocol(
        "carvera", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": server.port, "timeout_ms": 1000}
    )
    try:
        status = protocol.execute("status", {})
        assert status["state"] == "Idle"
        assert protocol.execute("version", {}) == "0.0.13.0.0.9"
        local = tmp_path / "demo.nc"
        result = protocol.execute("download_file", {"path": "/sd/gcodes/demo.nc", "local_path": str(local)})
        assert result["size"] == 17
        assert protocol.request("ls -s /sd/gcodes", timeout_ms=1000) == ["demo.nc 17 20260601120000"]
    finally:
        protocol.close()
        server.close()


# ---------- 规约 2.3/2.4/2.7 全指令的 execute 封装（内置仿真传输） ----------


def test_execute_unlock_and_reset(device: CarveraProtocol) -> None:
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    device.execute("estop", {})
    assert device.execute("status", {})["state"] == "Alarm"
    # HALT 状态下 $X 应答 “[Caution: Unlocked]\nok”，归一为 ok
    assert device.execute("unlock", {}) == "ok"
    assert device.execute("status", {})["state"] == "Idle"
    # 未锁定时固件对 $X 静默：不能等应答，直接视为成功
    assert device.execute("unlock", {}) == "ok"
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    assert device.execute("reset", {}) == "Rebooting machine in 3 seconds..."  # 重启 MCU
    assert device.execute("status", {})["state"] == "Idle"


def test_execute_motion_and_origin_operations(device: CarveraProtocol) -> None:
    assert device.execute("set_work_position", {"axis": "X", "value": 0}) == "ok"  # G10L20P0X0.0
    assert device.execute("status", {})["wpos"][0] == 0.0
    # 点动受软限位约束：归零位在行程上限（机床坐标为负），从 -1.0 再向 +X 越界会被夹紧回 0
    assert device.execute("jog", {"axis": "X", "distance": 5.5}) == "ok"  # G91G0X5.5
    status = device.execute("status", {})
    assert status["mpos"][0] == 0.0  # 初始 -1.0 + 5.5 = 4.5，超出行程上限夹紧到 0
    assert device.execute("jog", {"axis": "X", "distance": -20}) == "ok"  # 行程域内自由移动
    assert device.execute("status", {})["mpos"][0] == -20.0
    assert device.execute("jog", {"axis": "X", "distance": -500}) == "ok"  # 超出 -302 下限夹紧
    assert device.execute("status", {})["mpos"][0] == -302.0
    assert device.execute("jog", {"axis": "X", "distance": 5.5}) == "ok"
    status = device.execute("status", {})
    assert status["mpos"][0] == -296.5
    assert status["wpos"][0] == -509.0  # 工作坐标随原始增量偏移（0+5.5-20-500+5.5，不另设限）
    assert device.execute("set_work_origin", {"x": 10, "y": 20}) == "ok"  # G10L2P0X10Y20
    status = device.execute("status", {})
    assert status["wpos"][0] == 10 and status["wpos"][1] == 20
    assert device.execute("probe_work_origin", {"probe_height": 15, "tool_diameter": 3.175}) == "Done ATC"  # M495.3
    assert device.execute("home", {}) == "ok"  # $H 归零
    assert device.execute("status", {})["mpos"][:4] == [0.0, 0.0, 0.0, 0.0]
    with pytest.raises(ProtocolError, match="axis"):
        device.execute("jog", {"axis": "B", "distance": 1})
    with pytest.raises(ProtocolError, match="不能为 0"):
        device.execute("jog", {"axis": "X", "distance": 0})
    with pytest.raises(ProtocolError, match="必须是数字"):
        device.execute("set_work_origin", {"x": "abc", "y": 0})


def test_parse_diag_normalizes_light_state_and_pwm_value() -> None:
    """diagnose G 首字段：1.0.9/Z1 回开关状态 1/0，A1S 1.0.7 回照明 PWM 亮度 100/0；统一归一成 1/0。"""
    new_fw = parse_diag("{S:0,10000|L:0,0|V:0,0|F:0,0|G:1,0,0,0,0|P:0,0|A:0,1|I:0}")
    assert new_fw["misc"]["light"] == 1 and "light_level" not in new_fw["misc"]
    old_fw = parse_diag("{S:0,10000|L:0,0|V:0,0|F:0,0|G:100,0,0,0,0|P:0,0|A:1,0|I:0}")
    assert old_fw["misc"]["light"] == 1
    assert old_fw["misc"]["light_level"] == 100
    off = parse_diag("{S:0,10000|G:0,0,0,0,0}")
    assert off["misc"]["light"] == 0
    assert off["misc"].get("light_level") is None


def test_sim_a1s_v0013_machinefan_mql_and_laser_tool_rules(device: CarveraProtocol) -> None:
    """A1S v0.0.13：M871/M872 机舱风扇回读、M331.5 MQL、M321 自动切 T8888 且激光模式禁止改刀。"""
    device.connect()
    diag = device.execute("diagnose", {})
    assert diag["machinefan"] == {"on": 0, "power": 0}
    assert diag["mql"] == 0
    assert device.execute("machine_fan_on", {"percent": 70}) == "ok"
    assert device.execute("diagnose", {})["machinefan"] == {"on": 1, "power": 70}
    assert device.execute("machine_fan_off", {}) == "ok"
    assert device.execute("diagnose", {})["machinefan"] == {"on": 0, "power": 0}
    assert device.execute("set_aux_mode", {"feature": "mql", "enabled": True}) == "ok"
    assert device.execute("diagnose", {})["mql"] == 1
    assert device.execute("set_aux_mode", {"feature": "mql", "enabled": False}) == "ok"
    assert device.execute("diagnose", {})["mql"] == 0

    # M321.2（laser_enter）进激光模式不换刀不改刀号；已在激光模式时禁止改到非 T8888 刀号
    assert device.execute("laser_enter", {}) == "ok"
    assert device.execute("status", {})["tool"]["number"] == 1
    assert device.execute("status", {})["laser"]["mode"] == 1
    with pytest.raises(ProtocolError, match="T8888"):
        device.execute("raw", {"command": "M493.2T2", "timeout_ms": 500})
    assert device.execute("laser_exit", {}) == "ok"
    assert device.execute("raw", {"command": "M493.2T-1", "timeout_ms": 500}) == "ok"
    assert device.execute("status", {})["tool"]["number"] == -1


def test_sim_a1s_v0013_m376_format_and_validation(device: CarveraProtocol) -> None:
    """A1S v0.0.13 M376：只接受 I 5~31，成功行 succeed 后为中文逗号 + Max deviation。"""
    result = device.execute("raw", {"command": "M376 I11", "timeout_ms": 500, "include_info": True})
    assert "M376 succeed，Max deviation between highest and lowest:" in result
    with pytest.raises(ProtocolError, match="M376 accepts only I"):
        device.execute("raw", {"command": "M376 X5", "timeout_ms": 500})
    device.connect()
    device._io.device.homed = False
    with pytest.raises(ProtocolError, match="homing|homed"):
        device.execute("raw", {"command": "M376", "timeout_ms": 500})


def test_execute_wait_for_polls_until_condition_and_times_out(device: CarveraProtocol) -> None:
    """wait_for 轮询 status/diagnose 直到条件满足；期望值支持文本里的数字/区间；超时带最后值。"""
    status = device.execute(
        "wait_for",
        {"source": "status", "path": "state", "operator": "equals", "expected": "Idle", "timeout_ms": 500, "poll_ms": 20},
    )
    assert status["state"] == "Idle"
    diag = device.execute(
        "wait_for",
        {"source": "diagnose", "path": "misc.light", "operator": "equals", "expected": "1", "timeout_ms": 500, "poll_ms": 20},
    )
    assert diag["misc"]["light"] == 1
    device.execute("spindle_on", {"rpm": 5000})
    status = device.execute(
        "wait_for",
        {
            "source": "status", "path": "spindle.current", "operator": "between",
            "expected": "[4400, 6800]", "timeout_ms": 500, "poll_ms": 20,
        },
    )
    assert status["spindle"]["current"] == 5000.0
    with pytest.raises(ProtocolError, match="等待设备条件超时"):
        device.execute(
            "wait_for",
            {"path": "state", "operator": "equals", "expected": "Run", "timeout_ms": 120, "poll_ms": 20},
        )
    with pytest.raises(ProtocolError, match="source"):
        device.execute("wait_for", {"source": "bogus", "path": "state", "expected": "Idle"})
    with pytest.raises(ProtocolError, match="path"):
        device.execute("wait_for", {"source": "status", "expected": "Idle"})


def test_wait_for_text_contains_keeps_numeric_expected_text(device: CarveraProtocol) -> None:
    """文本字段的 contains 期望值 "1" 不能被强转成数字 1：`1 in "<Idle|...>"` 会 TypeError 误判超时。"""
    from testsystem.protocols import _wait_match

    assert _wait_match("<Idle|MPos:-1.0,2.0>", "contains", "1") is True
    assert _wait_match("<Idle|MPos:-1.0,2.0>", "contains", "Idle") is True
    assert _wait_match("1", "equals", "1") is True
    assert _wait_match(1, "equals", "1") is True
    assert _wait_match("1", "not_equals", "1") is False
    assert _wait_match([1, 2], "contains", "1") is True
    assert _wait_match([1, 2], "contains", "3") is False
    status = device.execute(
        "wait_for",
        {"source": "status", "path": "raw", "operator": "contains", "expected": "1", "timeout_ms": 500, "poll_ms": 20},
    )
    assert "1" in status["raw"]


def test_execute_action_timeout_capped_by_item_budget(tmp_path) -> None:
    """流程 execute 动作的设备超时不能超过测试项剩余时限（通讯项默认 800s 会把 1.5s 的项拖穿）。"""
    from testsystem.executor import TestExecutor

    class FakeProtocol:
        def __init__(self) -> None:
            self.params: list[dict] = []

        def execute(self, operation: str, params: dict) -> str:
            self.params.append(params)
            return "ok"

    database = Database(tmp_path / "exec-budget.db")
    database.initialize()
    executor = TestExecutor(database)
    try:
        fake = FakeProtocol()
        step = {
            "id": "s", "name": "s", "protocol": "simulator", "timeout_ms": 1500,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "execute", "operation": "status", "params": {}},
                {"type": "execute", "operation": "raw", "params": {"timeout_ms": 60000}},
            ],
        }
        executor._execute_actions(step, {}, {"simulator": fake})
        assert 0 < fake.params[0]["timeout_ms"] <= 1500
        assert 0 < fake.params[1]["timeout_ms"] <= 1500
        # 动作自己配了更短的超时就保留更短的值，不要被时限放大
        fake.params.clear()
        step["actions"] = [{"type": "execute", "operation": "status", "params": {"timeout_ms": 200}}]
        executor._execute_actions(step, {}, {"simulator": fake})
        assert fake.params[0]["timeout_ms"] == 200
    finally:
        executor.upload_pool.shutdown(wait=False)


def test_execute_move_waits_for_relative_position(device: CarveraProtocol) -> None:
    """move 先读初始机械坐标再发相对移动，等到状态 Idle 且坐标到达目标才返回。"""
    status = device.execute(
        "move",
        {"axis": "X", "distance": -10, "feed": 300, "timeout_ms": 1000, "poll_ms": 20, "tolerance": 0.2},
    )
    assert status["mpos"][0] == pytest.approx(-11.0)  # 初始 -1.0 - 10（行程域内自由移动）
    status = device.execute("move", {"axis": "Z", "distance": -5, "timeout_ms": 1000, "poll_ms": 20})
    assert status["mpos"][2] == pytest.approx(-6.0)  # G0（无进给）
    with pytest.raises(ProtocolError, match="不能为 0"):
        device.execute("move", {"axis": "X", "distance": 0})
    with pytest.raises(ProtocolError, match="axis"):
        device.execute("move", {"axis": "B", "distance": 1})
    with pytest.raises(ProtocolError, match="feed"):
        device.execute("move", {"axis": "X", "distance": 1, "feed": 0})


def test_execute_wait_motion_returns_when_idle_and_stable(device: CarveraProtocol) -> None:
    """wait_motion 等运动停止：先等 settle_ms 再要求相邻两次状态查询位置一致。"""
    status = device.execute("wait_motion", {"timeout_ms": 500, "settle_ms": 10, "poll_ms": 20})
    assert status["state"] == "Idle"
    with pytest.raises(ProtocolError, match="timeout_ms"):
        device.execute("wait_motion", {"timeout_ms": 0})


def test_execute_tool_operations(device: CarveraProtocol) -> None:
    # M6T/M491 入队 ATC 脚本后立即回 ok，完成信号是异步推送的 Done ATC（驱动等到它再返回）
    assert device.execute("change_tool", {"tool": 3}) == "Done ATC"  # M6T3
    assert device.execute("status", {})["tool"]["number"] == 3
    assert device.execute("set_tool_number", {"tool": 5}) == "ok"  # M493.2T5（同步生效）
    assert device.execute("status", {})["tool"]["number"] == 5
    assert device.execute("calibrate_tool", {}) == "Done ATC"  # M491
    assert device.execute("drop_tool", {}) == "Done ATC"  # M6T-1
    assert device.execute("status", {})["tool"]["number"] == -1
    with pytest.raises(ProtocolError, match="tool"):
        device.execute("change_tool", {"tool": 1001})


def test_set_tool_number_accepts_special_tools(device: CarveraProtocol) -> None:
    """指定当前刀具号（M493.2）与换刀的刀号口径相同：8888 激光、9999 探针模式、-1 空刀都能指定，
    普通刀号仍限 0~1000；没填或不是整数按越界报错（不抛裸异常）。"""
    for tool in (8888, 9999, 0, -1):
        assert device.execute("set_tool_number", {"tool": tool}) == "ok"  # M493.2T<n>
        assert device.execute("status", {})["tool"]["number"] == tool
    for bad in (1001, 7777, -2, "", None, "abc"):
        with pytest.raises(ProtocolError, match="tool 取值范围"):
            device.execute("set_tool_number", {"tool": bad})


def test_execute_laser_operations(device: CarveraProtocol) -> None:
    assert device.execute("set_tool_number", {"tool": 8888}) == "ok"  # 装好激光模块先标记 T8888
    assert device.execute("laser_enter", {}) == "ok"  # M321：刀号已是 T8888，固件不再排换刀脚本
    assert device.execute("set_laser_power", {"percent": 60}) == "ok"  # M325 S60
    status = device.execute("status", {})
    assert status["laser"]["mode"] == 1
    assert status["laser"]["override"] == 60.0
    # 激光模式下 M3 控制激光输出（规约 2.4-34）
    assert device.execute("spindle_on", {"rpm": 50}) == "ok"
    status = device.execute("status", {})
    assert status["laser"]["on"] == 1 and status["laser"]["power"] == 50.0
    assert device.execute("laser_test_enter", {}) == "ok"  # M323
    assert device.execute("status", {})["laser"]["test"] == 1
    assert device.execute("laser_test_exit", {}) == "ok"  # M324
    assert device.execute("laser_exit", {}) == "ok"  # M322
    status = device.execute("status", {})
    assert status["laser"]["mode"] == 0 and status["laser"]["on"] == 0
    with pytest.raises(ProtocolError, match="10~100"):
        device.execute("set_laser_power", {"percent": 5})


def test_execute_spindle_and_aux_switch_operations(device: CarveraProtocol) -> None:
    assert device.execute("spindle_on", {"rpm": 12000}) == "ok"  # M3 S12000
    assert device.execute("status", {})["spindle"]["current"] == 12000.0
    assert device.execute("diagnose", {})["spindle"] == {"on": 1, "rpm": 12000}
    assert device.execute("spindle_off", {}) == "ok"  # M5
    assert device.execute("status", {})["spindle"]["current"] == 0.0
    with pytest.raises(ProtocolError, match="0~15000"):
        device.execute("spindle_on", {"rpm": 20000})
    # 诊断页辅助开关：风扇/集尘/照明/吹气/外部输出/蜂鸣器/探针供电（规约 2.4-34）
    device.execute("spindle_fan_on", {"percent": 80})
    device.execute("vacuum_on", {"percent": 60})
    device.execute("light_off", {})
    device.execute("air_blow_on", {})
    device.execute("ext_out_on", {"percent": 70})
    device.execute("beep_on", {})
    device.execute("tool_sensor_power_on", {})
    device.execute("wp_change_power_on", {})
    diag = device.execute("diagnose", {})
    assert diag["fan"] == {"on": 1, "power": 80}
    assert diag["vacuum"] == {"on": 1, "power": 60}
    assert diag["misc"]["light"] == 0 and diag["misc"]["beep"] == 1
    assert diag["misc"]["ext_out"] == 1 and diag["misc"]["ext_out_level"] == 70
    assert diag["air"] == 1 and diag["tool_sensor_pwr"] == 1
    for operation in ["spindle_fan_off", "vacuum_off", "air_blow_off", "ext_out_off", "beep_off", "tool_sensor_power_off"]:
        device.execute(operation, {})
    diag = device.execute("diagnose", {})
    assert diag["fan"]["on"] == 0 and diag["vacuum"]["on"] == 0
    assert diag["misc"]["beep"] == 0 and diag["air"] == 0
    with pytest.raises(ProtocolError, match="20~100"):
        device.execute("spindle_fan_on", {"percent": 10})


def test_spindle_speed_waits_for_stable_feedback_and_reports_time() -> None:
    """spindle_speed 不取升速途中首次入区：要连续 samples 次在范围内且极差 ≤ tolerance，并返回耗时。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500})
    protocol.connect()
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)

    def status_with_rpm(rpm: int) -> bytes:
        text = STATUS_EXAMPLE.replace("|S:0.0,10000.0", f"|S:{rpm}.0,10000.0")
        return pack_frame(PTYPE_STATUS_RES, text.encode(), protocol._variant)

    try:
        readings = [0, 12000, 22800, 23950, 24020, 24050, 23980]
        replies = [status_with_rpm(0), ok] + [status_with_rpm(v) for v in readings[1:]]
        protocol._io = _ScriptedIO(replies=replies)
        result = protocol.execute(
            "spindle_speed",
            {"rpm": 24000, "expected": [22800, 26200], "tolerance": 150,
             "samples": 3, "poll_ms": 20, "timeout_ms": 1000},
        )
        assert result["rpm"] == 24050.0
        assert result["start_rpm"] == 0.0
        assert result["values"] == [23950.0, 24020.0, 24050.0]
        assert result["jitter"] == 100.0
        assert result["first_ms"] is not None and result["stable_ms"] >= result["first_ms"]
        assert result["stable_s"] == pytest.approx(result["stable_ms"] / 1000, abs=0.01)

        # 转速在范围内持续抖动（极差超过 tolerance）不能算稳定，超时报最后读数与范围
        flapping = [23000, 24000, 23000, 24000, 23000, 24000, 23000, 24000] * 6
        replies = [status_with_rpm(0), ok] + [status_with_rpm(v) for v in flapping]
        protocol._io = _ScriptedIO(replies=replies)
        with pytest.raises(ProtocolError, match="等待主轴转速稳定超时"):
            protocol.execute(
                "spindle_speed",
                {"rpm": 24000, "expected": [22800, 26200], "tolerance": 100,
                 "samples": 3, "poll_ms": 20, "timeout_ms": 180},
            )
        with pytest.raises(ProtocolError, match="expected"):
            protocol.execute("spindle_speed", {"rpm": 5000, "expected": "5000"})
        with pytest.raises(ProtocolError, match="rpm"):
            protocol.execute("spindle_speed", {"rpm": 40000})
    finally:
        protocol.close()


def test_raw_include_info_returns_firmware_info_lines(device: CarveraProtocol) -> None:
    """raw 的 include_info 选项把 G/M 代码终帧前的固件信息行一并返回（弹窗展示固件原文用）。"""
    assert device.execute("raw", {"command": "M490.1", "timeout_ms": 500}) == "ok"
    detailed = device.execute("raw", {"command": "M490.1", "timeout_ms": 500, "include_info": True})
    assert detailed.splitlines()[0] in {"ATC clamped!", "Already clamped!"}
    assert detailed.splitlines()[-1] == "ok"


def test_raw_include_info_collects_atc_script_output(device: CarveraProtocol) -> None:
    """ATC 脚本的异步输出（如 AutoLevel 的 Max deviation 行）也要进 include_info，流程可自动提取判定。"""
    detailed = device.execute("raw", {
        "command": "M495 X10Y10O0F0A380B280I5J5H5", "timeout_ms": 500, "include_info": True,
    })
    assert "Max deviation between highest and lowest:" in detailed
    assert detailed.splitlines()[-1] == "Done ATC"
    # M376 的 succeed/Max deviation 同样随 raw include_info 返回
    m376 = device.execute("raw", {"command": "M376", "timeout_ms": 500, "include_info": True})
    assert "M376 succeed" in m376 and "Max deviation between highest and lowest:" in m376


def test_execute_aux_mode_and_timelapse_operations(device: CarveraProtocol) -> None:
    # M331/M332 系列自动功能开关（规约 2.4-18）与状态 S 字段一一对应
    assert device.execute("set_aux_mode", {"feature": "blow", "enabled": True}) == "ok"  # M331.1
    assert device.execute("set_aux_mode", {"feature": "esd", "enabled": True}) == "ok"  # M331.4
    assert device.execute("set_aux_mode", {"feature": "extout", "enabled": True}) == "ok"  # M331
    status = device.execute("status", {})
    assert status["spindle"]["auto_blow"] == 1
    assert status["spindle"]["static_remove"] == 1
    # M331 无子码置的是 Kernel 唯一 vacuum_mode 标志（S: 第 4 段，解析名 dust_on）；
    # 第 9 段真机写死 0，auto_ext_out 恒为 0
    assert status["spindle"]["dust_on"] == 1
    assert status["spindle"]["auto_ext_out"] == 0
    assert device.execute("set_aux_mode", {"feature": "blow", "enabled": False}) == "ok"  # M332.1
    assert device.execute("status", {})["spindle"]["auto_blow"] == 0
    with pytest.raises(ProtocolError, match="feature"):
        device.execute("set_aux_mode", {"feature": "unknown"})
    # 加工自动延时录像（M951/M952）
    assert device.execute("status", {})["ext"]["timelapse_auto"] == 1
    assert device.execute("timelapse_off", {}) == "ok"
    assert device.execute("status", {})["ext"]["timelapse_auto"] == 0
    assert device.execute("timelapse_on", {}) == "ok"
    assert device.execute("status", {})["ext"]["timelapse_auto"] == 1


def test_execute_probe_margin_leveling_and_goto_operations(device: CarveraProtocol) -> None:
    assert device.execute("clear_leveling", {}) == "ok"  # M370
    assert device.execute("probe_pair", {}) == "WP PAIR SUCCESS!"  # M471：等 ok 后收延时的配对结果行
    assert device.execute("probe_laser_on", {}) == "ok"  # M472
    assert device.execute("do_margin", {"x": -5, "y": -3}) == "Done ATC"  # M495 X-5Y-3P1（ATC 脚本异步）
    assert device.execute("do_margin", {"x": -5, "y": -3, "scan_margin": True, "xmax": 50, "ymax": 30}) == "Done ATC"
    assert device.execute("do_zprobe", {"x": -5, "y": -3, "probe_x": 1.5, "probe_y": 2.5}) == "Done ATC"
    leveling = {"x": -5, "y": -3, "width": 55, "height": 33, "x_points": 5, "y_points": 5, "clearance": 2}
    assert device.execute("do_leveling", leveling) == "Done ATC"  # M495 …O0F0AaBbIiJjHh
    for target in ["clearance", "work_origin", "anchor1", "anchor2"]:
        assert device.execute("goto", {"target": target}) == "ok"  # M496.1~.4
    assert device.execute("goto", {"target": "path_origin", "x": -5, "y": -3}) == "ok"  # M496.5
    with pytest.raises(ProtocolError, match="target"):
        device.execute("goto", {"target": "moon"})


def test_probe_pair_waits_for_async_result_line() -> None:
    """M471 的结果行是 ok 之后主板主动推的异步行：直发只等到 ok，probe_pair 要跨 ok 等到它。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500})
    try:
        # 直发 M471 只等到终端 ok 就返回（提示行 + ok），结果行还在路上
        assert protocol.request("M471", timeout_ms=500) == "ok"
        # 结果行晚到（仿真 2s 后推）：对下一次直发是滞留帧，被丢弃而不是被当成应答
        time.sleep(2.2)
        assert protocol.request("?", timeout_ms=500)["state"] == "Idle"
        # probe_pair 等 ok 后继续收帧，直到延时的结果行到达再返回
        assert protocol.execute("probe_pair", {}) == "WP PAIR SUCCESS!"
    finally:
        protocol.close()


def test_probe_pair_times_out_when_result_line_never_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    """配对窗口内（约 30s）没等到结果行：超时抛错并说明原因。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500, "probe_pair_delay_s": 10.0})
    monkeypatch.setattr(CarveraProtocol, "PAIR_RESULT_WAIT_S", 0.5)
    try:
        with pytest.raises(ProtocolError, match="配对结果行"):
            protocol.execute("probe_pair", {})
    finally:
        protocol.close()


def test_atc_commands_wait_for_done_atc_line(device: CarveraProtocol) -> None:
    """M6T/M491/M495 的 ok 只是脚本入队确认，完成信号是 ok 之后异步推送的 Done ATC。

    换刀/校准/探测调平返回终行 Done ATC；目标刀号就是当前刀号时固件不排脚本、不回 Done ATC，
    不能干等（直接返回 ok）。
    """
    assert device.execute("change_tool", {"tool": 2}) == "Done ATC"
    assert device.execute("status", {})["tool"]["number"] == 2
    assert device.execute("calibrate_tool", {}) == "Done ATC"
    assert device.execute("do_leveling", {
        "x": -5, "y": -3, "width": 55, "height": 33, "x_points": 5, "y_points": 5, "clearance": 2,
    }) == "Done ATC"
    assert device.execute("change_tool", {"tool": 2}) == "ok"  # 目标刀号 == 当前刀号：无脚本、无 Done ATC


def test_atc_done_line_arriving_late_does_not_pollute_next_request() -> None:
    """Done ATC 在 ok 之后才到（仿真延时）：协议等到它才返回，下一发 status 之前不会残留。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500, "atc_script_delay_s": 0.2})
    try:
        assert protocol.execute("change_tool", {"tool": 4}) == "Done ATC"
        assert protocol.execute("status", {})["tool"]["number"] == 4
    finally:
        protocol.close()


def test_atc_result_timeout_and_interrupt_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """ATC 脚本迟迟不回 Done ATC 或中途被停机中断：都要明确报错。"""
    monkeypatch.setattr(CarveraProtocol, "ATC_RESULT_WAIT_S", 0.3)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    info = pack_frame(PTYPE_NORMAL_INFO, b"Start atc, old tool: T1, new tool: T2\r\n", protocol._variant)
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    halted = pack_frame(PTYPE_NORMAL_INFO, b"Kernel is halted!....\r\n", protocol._variant)
    try:
        protocol._io = _ScriptedIO(replies=[info + ok])  # ok 之后没有 Done ATC
        with pytest.raises(ProtocolError, match="未收到 Done ATC 完成行"):
            protocol.execute("change_tool", {"tool": 2})
        protocol._io = _ScriptedIO(replies=[info + ok + halted])  # 脚本中途进 HALT
        with pytest.raises(ProtocolError, match="Kernel is halted"):
            protocol.execute("change_tool", {"tool": 2})
    finally:
        protocol.close()


def test_raw_m321_waits_for_triggered_tool_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """raw M321 在刀号不是 8888 时附带 M6T8888：固件排换刀脚本后回 ok，脚本结束才推 Done ATC。

    驱动等到 Done ATC 才返回（否则后续指令全打在换刀过程里，真机上机器自己松刀等主按钮）。换刀脚本
    头几步可能好几秒不出文本（真机实测 1~3s），所以安静时还要看状态：离开 Idle（Tool/Run）同样算
    换刀已开始。刀号已是 8888 时 M6T 是空操作：既没有脚本行、状态也一直 Idle，观察窗口结束就返回。
    """
    monkeypatch.setattr(CarveraProtocol, "LASER_ATC_WATCH_S", 0.5)
    monkeypatch.setattr(CarveraProtocol, "ATC_RESULT_WAIT_S", 0.3)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    info = pack_frame(PTYPE_NORMAL_INFO, b"turning laser mode on and change offset\r\n", protocol._variant)
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    prompt = pack_frame(
        PTYPE_NORMAL_INFO,
        b"INFO: Please install manual tool T8888, then short-press main button to continue\r\n",
        protocol._variant,
    )
    done = pack_frame(PTYPE_NORMAL_INFO, b"Done ATC\r\n", protocol._variant)
    alarm = pack_frame(PTYPE_NORMAL_INFO, b"ALARM: Can not do ATC in laser mode!\r\n", protocol._variant)
    idle = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.encode(), protocol._variant)
    # 真机卡在等主按钮时的状态（A1SATC v0.0.13.0.0.10 实测）：Tool + 目标刀 8888
    waiting = pack_frame(
        PTYPE_STATUS_RES,
        b"<Tool|MPos:-31.7300,-5.9550,-3.0000,0.0000,0.0000|WPos:268.2700,204.0450,31.1141,-40.0000,0.0000"
        b"|F:0.0,3000.0,100.0|S:0.0,24000.0,100.0,1,18.1,19.8,1,1,0,1,15.5,0,0|T:-1,15.886,8888,1|W:3.81"
        b"|L:1, 0, 0, 0.0,100.0|A:2|C:5,5,0,1|E:0,0,0,24,7613|OTA:0,0>\r\n",
        protocol._variant,
    )
    halted = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("<Idle|", "<Alarm|").encode(), protocol._variant)
    try:
        protocol._io = _ScriptedIO(replies=[info + ok + prompt + done])  # 排了换刀脚本，脚本行立刻跟出来
        assert protocol.request("M321", timeout_ms=300) == "Done ATC"
        protocol._io = _ScriptedIO(replies=[info + ok, idle, idle, idle, idle])  # 刀号已是 8888：安静且一直 Idle
        assert protocol.request("M321", timeout_ms=300) == "ok"
        protocol._io = _ScriptedIO(replies=[info + ok, waiting + prompt + done])  # 头几步不出文本，但状态已是 Tool
        assert protocol.request("M321", timeout_ms=300) == "Done ATC"
        protocol._io = _ScriptedIO(replies=[info + ok + prompt])  # 换刀脚本迟迟不结束（没人按主按钮）
        with pytest.raises(ProtocolError, match="未收到 Done ATC 完成行"):
            protocol.request("M321", timeout_ms=300)
        protocol._io = _ScriptedIO(replies=[info + ok + alarm])  # ATC 机型：激光模式禁止换刀
        with pytest.raises(ProtocolError, match="Can not do ATC in laser mode"):
            protocol.request("M321", timeout_ms=300)
        protocol._io = _ScriptedIO(replies=[info + ok, halted])  # ok 后停机（如刀库机型刀号非法直接 HALT）
        with pytest.raises(ProtocolError, match="进入 Alarm 状态"):
            protocol.request("M321", timeout_ms=300)
    finally:
        protocol.close()


def test_sim_laser_enter_uses_m321_sub2_without_tool_change(device: CarveraProtocol, monkeypatch: pytest.MonkeyPatch) -> None:
    """laser_enter 发 M321.2：不改刀号、不排换刀；裸 M321 仍是固件换刀原行为，M494.0/.2 管无线探针激光补发。"""
    monkeypatch.setattr(CarveraProtocol, "LASER_ATC_WATCH_S", 0.5)
    device.connect()
    sim = device._io.device
    assert device.execute("set_tool_number", {"tool": 1}) == "ok"
    assert device.execute("laser_enter", {}) == "ok"
    status = device.execute("status", {})
    assert status["laser"]["mode"] == 1
    assert status["tool"]["number"] == 1
    assert device.execute("laser_enter", {}) == "ok"  # 已在激光模式：不重复下发
    assert device.execute("laser_exit", {}) == "ok"

    assert device.execute("raw", {"command": "M494.0", "timeout_ms": 1000}) == "ok"
    assert sim.wp_laser_keepalive is True
    assert device.execute("raw", {"command": "M494.2", "timeout_ms": 1000}) == "ok"
    assert sim.wp_laser_keepalive is False

    # raw 裸 M321（刀号非 8888）：附带换刀（异步 Done ATC，刀号变 T8888）
    device.execute("set_tool_number", {"tool": -1})
    text = device.execute("raw", {"command": "M321", "timeout_ms": 2000, "include_info": True})
    assert "Please install manual tool T8888" in text
    assert text.splitlines()[-1] == "Done ATC"


def test_laser_enter_sends_m321_sub2_and_settles_mode_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    """laser_enter 预查状态后直接发 M321.2 并等 mode=1 回读；不预发 M493.2T8888、不进 raw M321 观察窗。"""
    monkeypatch.setattr(CarveraProtocol, "LASER_ATC_WATCH_S", 5.0)
    monkeypatch.setattr(CarveraProtocol, "LASER_PRECHECK_TIMEOUT_MS", 150)
    monkeypatch.setattr(CarveraProtocol, "READBACK_SETTLE_MS", 200)
    monkeypatch.setattr(CarveraProtocol, "READBACK_PROBE_MS", 60)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()

    class _RecordingIO(_ScriptedIO):
        def __init__(self, replies: list[bytes]):
            super().__init__(replies=replies)
            self.written: list[bytes] = []

        def write(self, data: bytes) -> None:
            self.written.append(data)
            super().write(data)

    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    info2 = pack_frame(PTYPE_NORMAL_INFO, b"turning laser mode on\r\n", protocol._variant)
    idle_tool1 = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.encode(), protocol._variant)
    laser_on = pack_frame(
        PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("|L:0, 0, 0", "|L:1, 0, 0").encode(), protocol._variant,
    )
    try:
        io = _RecordingIO([idle_tool1, info2 + ok, laser_on])
        protocol._io = io
        assert protocol.execute("laser_enter", {}) == "ok"
        blob = b"|".join(io.written)
        assert b"M321.2" in blob and b"M493.2" not in blob

        io = _RecordingIO([laser_on])
        protocol._io = io
        assert protocol.execute("laser_enter", {}) == "ok"
        assert b"M321" not in b"|".join(io.written)

        io = _RecordingIO([idle_tool1, info2 + ok, idle_tool1])
        protocol._io = io
        with pytest.raises(ProtocolError, match="laser_enter：固件已应答"):
            protocol.execute("laser_enter", {})

        # 预查状态超时：仍直发 M321.2（不触发裸 M321 换刀观察窗），随后读 mode=1 成功
        io = _RecordingIO([b"", info2 + ok, laser_on])
        protocol._io = io
        assert protocol.execute("laser_enter", {}) == "ok"
        assert b"M321.2" in b"|".join(io.written)
    finally:
        protocol.close()


def test_raw_set_tool_number_waits_for_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    """raw M493.2T-1 应答 ok 后等 ? 刀号回读变成 -1 再返回（真机回读滞后 20~140ms，偶发更长）：
    流程里紧跟的「读状态 + 断言刀号」才读得到新值；迟迟不刷新则明确报错。"""
    monkeypatch.setattr(CarveraProtocol, "READBACK_SETTLE_MS", 400)
    monkeypatch.setattr(CarveraProtocol, "READBACK_PROBE_MS", 100)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    tool_8888 = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("|T:1,-15.180", "|T:8888,0.000").encode(), protocol._variant)
    tool_empty = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("|T:1,-15.180", "|T:-1,15.886").encode(), protocol._variant)
    try:
        protocol._io = _ScriptedIO(replies=[ok, tool_8888, tool_8888, tool_empty])  # 前两次回读还是旧值
        assert protocol.request("M493.2T-1", timeout_ms=300) == "ok"
        protocol._io = _ScriptedIO(replies=[ok, tool_8888, tool_8888])  # 一直不刷新
        with pytest.raises(ProtocolError, match="M493.2T-1：固件已应答"):
            protocol.request("M493.2T-1", timeout_ms=300)
    finally:
        protocol.close()


def test_unlock_tolerates_status_readback_lag(monkeypatch: pytest.MonkeyPatch) -> None:
    """解锁后真机的 ? 回读还会报一小会儿 Alarm：这时再解锁，$X 不会有应答（固件只在 HALT 时应答）。

    等一小会儿没等到就再读状态——已经不是 Alarm 就当解锁成功，别干等到通讯超时；
    确实还锁着才把超时报出来。
    """
    monkeypatch.setattr(CarveraProtocol, "UNLOCK_REPLY_WAIT_MS", 200)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    alarm = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("<Idle|", "<Alarm|").encode(), protocol._variant)
    idle = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.encode(), protocol._variant)
    unlocked = pack_frame(PTYPE_NORMAL_INFO, b"[Caution: Unlocked]\nok\r\n", protocol._variant)
    try:
        protocol._io = _ScriptedIO(replies=[alarm, unlocked])
        assert protocol.execute("unlock", {}) == "ok"
        protocol._io = _ScriptedIO(replies=[alarm, idle, idle])  # $X 没应答，再看状态已是 Idle
        assert protocol.execute("unlock", {}) == "ok"
        protocol._io = _ScriptedIO(replies=[alarm, alarm])  # $X 没应答，状态仍是 Alarm：真没解开
        with pytest.raises(ProtocolError, match="响应超时"):
            protocol.execute("unlock", {})
    finally:
        protocol.close()


def test_atc_done_waits_for_stable_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Done ATC 之后等 ? 回读稳定再返回：换刀脚本末尾的 M493.2 在真机上 ok 之后几十毫秒才反映到刀号 / TLO
    （A1SATC 实测 20~111ms），紧跟的「读刀号 / 两次 TLO 求差」会读到换刀前的旧值。

    隔一小会儿读两次一致才算稳定；状态读不到就放过，不让换刀指令本身报错。
    """
    monkeypatch.setattr(CarveraProtocol, "ATC_READBACK_GAP_S", 0.01)
    monkeypatch.setattr(CarveraProtocol, "ATC_READBACK_PROBE_MS", 100)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    protocol.config["transport"] = "usb"  # 只有真机链路等回读：仿真器状态即时生效，直接放过
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    done = pack_frame(PTYPE_NORMAL_INFO, b"Done ATC\r\n", protocol._variant)
    stale = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("|T:1,-15.180", "|T:2,-12.500").encode(), protocol._variant)
    fresh = pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.replace("|T:1,-15.180", "|T:2,-13.250").encode(), protocol._variant)
    try:
        # ok 与异步推来的 Done ATC 一起到；第一次读到换刀前的 TLO，之后才是新值：要读到两次一致才放行
        protocol._io = _ScriptedIO(replies=[ok + done, stale, fresh, fresh, fresh])
        assert protocol.execute("calibrate_tool", {}) == "Done ATC"
        assert protocol.execute("status", {})["tool"]["tlo"] == -13.25
        # 状态读不到：照常返回
        protocol._io = _ScriptedIO(replies=[ok + done])
        assert protocol.execute("calibrate_tool", {}) == "Done ATC"
        protocol._io = _ScriptedIO(replies=[fresh])
        assert protocol.execute("status", {})["tool"]["number"] == 2
    finally:
        protocol.close()


def test_home_waits_for_g28_tail_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """$H 回 ok 后固件异步补一行 G28 间隙位提示：等它并消费掉，不留给下一次请求。

    该行没来（如 grbl 模式 $H 发 G28.2 不触发）时放过、不判失败。
    """
    monkeypatch.setattr(CarveraProtocol, "HOME_G28_WAIT_S", 0.3)
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 300})
    protocol.connect()
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", protocol._variant)
    g28 = pack_frame(PTYPE_NORMAL_INFO, b"G28 means goto clearance position on CARVERA\r\n", protocol._variant)
    try:
        protocol._io = _ScriptedIO(replies=[ok + g28])
        assert protocol.request("$H", timeout_ms=300) == "ok"  # 尾行已被消费
        protocol._io = _ScriptedIO(replies=[ok])  # 没有尾行：超时放过
        assert protocol.request("$H", timeout_ms=300) == "ok"
    finally:
        protocol.close()


def test_suspend_resume_abort_wait_for_terminal_line(device: CarveraProtocol) -> None:
    """abort/suspend/resume 是多帧应答：协议等到终行返回（跳过中途进度行与 abort 内部 M5 的 ok）。"""
    device.execute("play", {"path": "/sd/gcodes/demo.nc"})
    assert device.execute("suspend", {}) == "Suspended, resume to continue playing"
    assert device.execute("resume", {}) == "Playing file resumed"
    assert device.execute("abort", {}) == "Aborted playing or paused file."
    # 未在加工：拒绝行原样作为结果（execute 操作由 _checked_request 按设备拒绝抛错）
    assert device.request("abort") == "Not currently playing"
    with pytest.raises(ProtocolError, match="设备拒绝执行：Not currently playing"):
        device.execute("abort", {})


def test_async_push_lines_are_skipped_when_waiting_for_text_reply(device: CarveraProtocol) -> None:
    """固件主动推送的 WP 电压/地址、Done ATC 等 0x90 行不是当前指令的应答：等待文本回复时跳过。"""
    device.connect()
    frames = (
        pack_frame(PTYPE_NORMAL_INFO, b"WP voltage: [3.60V], start charging\r\n", device._variant)
        + pack_frame(PTYPE_NORMAL_INFO, b"WP power: [4.10v], addr: [1085]\r\n", device._variant)
        + pack_frame(PTYPE_NORMAL_INFO, b"Done ATC\r\n", device._variant)
        + pack_frame(PTYPE_NORMAL_INFO, b"version = 9.9.9", device._variant)
    )
    device._io = _ScriptedIO(replies=[frames])
    assert device.request("version", timeout_ms=500) == "version = 9.9.9"


def test_status_query_skips_text_frames_until_status_frame(device: CarveraProtocol) -> None:
    """? 由 0x81 状态帧应答：之前的 0x90 文本帧（异步推送/别的指令残留）跳过，继续等状态帧。"""
    device.connect()
    frames = (
        pack_frame(PTYPE_NORMAL_INFO, b"G28 means goto clearance position on CARVERA\r\n", device._variant)
        + pack_frame(PTYPE_STATUS_RES, STATUS_EXAMPLE.encode(), device._variant)
    )
    device._io = _ScriptedIO(replies=[frames])
    assert device.request("?", timeout_ms=500)["state"] == "Idle"


def test_get_wp_accepts_wp_power_reply_from_old_firmware(device: CarveraProtocol) -> None:
    """旧固件 get wp 靠 Q 查询、应答是异步的 WP power 行：get wp 自己不能把这行当推送跳过。"""
    device.connect()
    reply = pack_frame(PTYPE_NORMAL_INFO, b"WP power: [4.05v], addr: [1085]\r\n", device._variant)
    device._io = _ScriptedIO(replies=[reply])
    assert device.request("get wp", timeout_ms=500) == "WP power: [4.05v], addr: [1085]"


def test_get_wp_skips_ok_and_waits_for_address_line(device: CarveraProtocol) -> None:
    """get wp 先收到 ok/无关行时不能把 ok 当回读结果：继续等到 Probe Addr:[%u] 应答行。"""
    device.connect()
    ok = pack_frame(PTYPE_NORMAL_INFO, b"ok\r\n", device._variant)
    addr = pack_frame(PTYPE_NORMAL_INFO, b"Probe Addr:[12353]\r\n", device._variant)
    device._io = _ScriptedIO(replies=[ok + addr])
    assert device.request("get wp", timeout_ms=500) == "Probe Addr:[12353]"


def test_execute_probe_address_roundtrip_and_16bit_wrap() -> None:
    """probe_address：M470 写入 + get wp 回读校验；A1S 固件按 16 位保存，>65535 取低 16 位并提示。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500, "probe_signal_cycle_s": 0})
    try:
        normal = protocol.execute("probe_address", {"address": 22334, "timeout_ms": 500})
        assert normal["requested"] == 22334 and normal["effective"] == 22334
        assert normal["address"] == 22334 and normal["wrapped"] is False
        wrapped = protocol.execute("probe_address", {"address": 77889, "timeout_ms": 500})
        assert wrapped["requested"] == 77889 and wrapped["effective"] == 12353
        assert wrapped["address"] == 12353 and wrapped["wrapped"] is True
        assert "12353" in wrapped["summary"] and "Probe Addr:[12353]" in wrapped["response"]
        read_only = protocol.execute("probe_address", {"timeout_ms": 500})
        assert read_only["requested"] is None and read_only["address"] == 12353
        assert protocol.execute("raw", {"command": "get wp", "timeout_ms": 500}) == "Probe Addr:[12353]"
        with pytest.raises(ProtocolError, match="整数"):
            protocol.execute("probe_address", {"address": "abc"})
        with pytest.raises(ProtocolError, match="timeout_ms"):
            protocol.execute("probe_address", {"timeout_ms": 0})
    finally:
        protocol.close()


def test_probe_address_rejects_s_frame_break_byte_and_verifies_receiver() -> None:
    """10019=0x2723 低字节是 '#'（0x23），M470 会让接收端丢弃 S 帧：协议层必须拒发并提示原因。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 1000})
    try:
        protocol.connect()
        with pytest.raises(ProtocolError, match="0x23"):
            protocol.execute("probe_address", {"address": 10019, "timeout_ms": 1000})
        for bad in (0, 65535):
            with pytest.raises(ProtocolError, match="广播"):
                protocol.execute("probe_address", {"address": bad, "timeout_ms": 1000})
        ok = protocol.execute("probe_address", {"address": 10011, "timeout_ms": 2000, "verify_receiver": True})
        assert ok["receiver_address"] == 10011 and ok["address"] == 10011
        assert "WP power" in ok["summary"]
        vcal = protocol.execute("vcal_wait", {"timeout_ms": 2000})
        assert vcal["state"] == "succeeded" and "succeeded" in vcal["response"]
    finally:
        protocol.close()


def test_wait_for_fast_poll_skips_repeated_20ms_drain() -> None:
    """连续轮询只在首轮/异常后做完整 20ms 清理，中间轮走毫秒级快清缓冲且条件达成立即返回。"""
    device = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 1000, "probe_signal_cycle_s": 0, "probe_pressed": False,
    })
    try:
        device.connect()
        full_drains = 0
        quick_drains = 0
        orig_full = device._drain_stale_frames

        def count_full():
            nonlocal full_drains
            full_drains += 1
            orig_full()

        def fake_quick():
            nonlocal quick_drains
            quick_drains += 1
            if quick_drains >= 2:
                device._io.device.probe_pressed = True

        device._drain_stale_frames = count_full  # type: ignore[method-assign]
        device._drain_quick = fake_quick  # type: ignore[method-assign]
        result = device.execute("wait_for", {
            "source": "diagnose", "path": "probe.probe", "operator": "equals",
            "expected": 1, "timeout_ms": 3000, "poll_ms": 10,
        })
        assert result["probe"]["probe"] == 1
        assert full_drains == 1 and quick_drains >= 2
    finally:
        device.close()


def test_set_machine_name_atc_qtc_and_preview() -> None:
    """set_machine_name：ATC=Q1 用 Makera_A1SATC + SN 末 7 位；QTC(mode=0) 用 Makera_A1SQTC；write=False 不改配置。"""
    atc = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 1000, "model": "A1SATC",
        "config_store": {"atc.operating_mode": "1", "wifi.machine_name": "Makera_A1SATC_0100017"},
    })
    try:
        atc.connect()
        r = atc.execute("set_machine_name", {"sn": "A1SA012601R0100019", "timeout_ms": 1000})
        assert r["name"] == "Makera_A1SATC_0100019" and r["ble_name"] == "MK_Makera_A1SATC_0100019"
        assert r["code"] == "0100019" and r["previous_name"] == "Makera_A1SATC_0100017"
        assert atc.execute("config_get", {"key": "wifi.machine_name"}) == "Makera_A1SATC_0100019"
    finally:
        atc.close()

    qtc = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 1000, "model": "A1S",
        "config_store": {"atc.operating_mode": "0", "wifi.machine_name": "Makera_A1SQTC_0000001"},
    })
    try:
        qtc.connect()
        prev = qtc.execute("set_machine_name", {"sn": "A1SA012601R0100019", "write": False, "timeout_ms": 1000})
        assert prev["name"] == "Makera_A1SQTC_0100019" and prev["applied"] is False
        assert qtc.execute("config_get", {"key": "wifi.machine_name"}) == "Makera_A1SQTC_0000001"
        with pytest.raises(ProtocolError, match="数字"):
            qtc.execute("set_machine_name", {"sn": "NO-DIGITS", "timeout_ms": 1000})
    finally:
        qtc.close()


def test_set_machine_name_custom_separator_and_prefix() -> None:
    """set_machine_name 通用化：脚本用 separator/prefix 参数即可切换 - 等风格，默认仍是下划线。"""
    p = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 1000, "model": "A1SATC",
        "config_store": {"atc.operating_mode": "1"},
    })
    p.connect()
    try:
        dash = p.execute("set_machine_name", {"sn": "A1SA012601R0100019", "separator": "-", "timeout_ms": 1000})
        assert dash["name"] == "Makera-A1SATC-0100019" and dash["ble_name"] == "MK_Makera-A1SATC-0100019"
        assert p.execute("config_get", {"key": "wifi.machine_name"}) == "Makera-A1SATC-0100019"

        preview = p.execute("set_machine_name", {
            "sn": "A1SA012601R0100019", "separator": "-", "prefix": "Custom", "write": False,
        })
        assert preview["name"] == "Custom-0100019" and preview["applied"] is False

        again_default = p.execute("set_machine_name", {"sn": "A1SA012601R0100019", "write": False})
        assert again_default["name"] == "Makera_A1SATC_0100019"

        with pytest.raises(ProtocolError, match="separator"):
            p.execute("set_machine_name", {"sn": "A1SA012601R0100019", "separator": " ", "write": False})
        with pytest.raises(ProtocolError, match="prefix"):
            p.execute("set_machine_name", {"sn": "A1SA012601R0100019", "prefix": "a b", "write": False})
    finally:
        p.close()


def test_sim_wireless_probe_signal_and_charge_diagnostics() -> None:
    """仿真探针：触发信号（探针位）、充电开关 M841/M842（probe_charge）、状态 W 电压字段。"""
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500, "probe_signal_cycle_s": 0})
    try:
        protocol.connect()
        device = protocol._io.device
        assert protocol.execute("diagnose", {})["probe"]["probe"] == 0
        device.probe_pressed = True
        assert protocol.execute("diagnose", {})["probe"]["probe"] == 1
        device.probe_pressed = False
        assert protocol.execute("diagnose", {})["probe"]["probe"] == 0
        assert protocol.execute("diagnose", {})["probe_charge"] == 0
        protocol.execute("wp_change_power_on", {})
        assert protocol.execute("diagnose", {})["probe_charge"] == 1
        protocol.execute("wp_change_power_off", {})
        assert protocol.execute("diagnose", {})["probe_charge"] == 0
        assert protocol.execute("status", {})["probe_voltage"] == 4.13
        assert protocol.execute("probe_laser_on", {}) == "ok"
    finally:
        protocol.close()


def test_probe_pair_ignores_stale_result_line_from_previous_window() -> None:
    """M471 前缓冲里已躺着上一轮迟到的 TIMEOUT 行：必须丢弃并等本轮 SUCCESS，不能秒回旧结果。"""
    protocol = create_protocol(
        "carvera", {"transport": "simulator", "timeout_ms": 1000, "probe_pair_delay_s": 0.35}
    )
    protocol.connect()
    try:
        stale = pack_frame(PTYPE_NORMAL_INFO, b"WP PAIR TIMEOUT!\r\n", protocol._variant)
        protocol._io._outbox += stale  # 已在串口接收缓冲里的上一轮迟到结果行
        t0 = time.monotonic()
        result = protocol.execute("probe_pair", {})
        elapsed = time.monotonic() - t0
        assert result == "WP PAIR SUCCESS!"
        assert elapsed >= 0.3
    finally:
        protocol.close()


@pytest.mark.parametrize(
    ("voltage", "expect_on_kind"),
    [(3.85, "C=1"), (4.15, "end charging"), (3.40, "C=1")],
)
def test_probe_charge_test_handles_hysteresis_boundaries(voltage: float, expect_on_kind: str) -> None:
    """死区靠 C 回读；满电(≥4.1)靠 end charging 反证开过；低电(≤3.6)靠 start charging 反证关过。"""
    protocol = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 1000, "probe_voltage": voltage,
        "probe_charge_hysteresis": True, "probe_charge_auto_delay_s": 0.0,
    })
    try:
        res = protocol.execute("probe_charge_test", {"timeout_ms": 800, "sample_ms": 80, "attempts": 2})
        assert res["ok"] is True and res["on_verified"] and res["off_verified"]
        assert expect_on_kind in res["on_detail"]
        if voltage <= 3.6:
            assert "start charging" in res["off_detail"]
        assert protocol._io.device.wp_change_pwr == (0 if voltage >= 4.1 else 1)  # 收尾发 M841，满电由固件自动关断
    finally:
        protocol.close()


def test_probe_charge_test_fails_when_switch_stuck(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关卡死不动且电压在死区（无自动滞环救场）时必须判未通过。"""
    protocol = create_protocol("carvera", {
        "transport": "simulator", "timeout_ms": 500, "probe_voltage": 3.85,
        "probe_charge_hysteresis": True,
    })
    protocol.connect()
    sim = protocol._io.device
    orig = sim._run_gcode

    def fake_gcode(head: str, argument: str):
        if head == "M841":
            return "ok"  # 模拟开关卡住：命令回 ok 但状态不变，死区也没有滞环动作
        return orig(head, argument)

    monkeypatch.setattr(sim, "_run_gcode", fake_gcode)
    try:
        res = protocol.execute("probe_charge_test", {"timeout_ms": 500, "sample_ms": 40, "attempts": 2})
        assert res["on_verified"] is False and res["ok"] is False
    finally:
        protocol.close()


def test_execute_config_and_run_starts_play(device: CarveraProtocol) -> None:
    # config_and_run 的返回值就是 play 的应答（固件原文）
    assert device.execute("config_and_run", {"path": "/sd/gcodes/demo.nc", "x": -5, "y": -3}) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    assert device.execute("status", {})["state"] == "Run"
    device.execute("abort", {})
    leveling = {"width": 55, "height": 33, "x_points": 5, "y_points": 5, "clearance": 2}
    assert device.execute("config_and_run", {
        "path": "/sd/gcodes/demo.nc", "x": -5, "y": -3, "leveling": True, **leveling,
    }) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    assert device.execute("status", {})["state"] == "Run"
    device.execute("abort", {})
    with pytest.raises(ProtocolError, match="path"):
        device.execute("config_and_run", {"x": 0, "y": 0})


def test_play_and_config_and_run_with_local_file(device: CarveraProtocol, tmp_path) -> None:
    """play/config_and_run 带 local_path：先把本地文件上传到设备目标路径再执行。"""
    local = tmp_path / "local.nc"
    local.write_bytes(b"G21\nG1 X1 F500\n")
    assert device.execute("play", {"path": "/sd/gcodes/local.nc", "local_path": str(local)}) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    assert device.execute("status", {})["state"] == "Run"
    assert device.execute("playing_file", {})["path"] == "/sd/gcodes/local.nc"
    device.execute("abort", {})
    # 设备端内容与本地文件一致（下载回来校验，设备 MD5 就是上传时告知的 MD5）
    back = tmp_path / "back.nc"
    downloaded = device.execute("download_file", {"path": "/sd/gcodes/local.nc", "local_path": str(back)})
    assert back.read_bytes() == local.read_bytes()
    assert downloaded["md5_ok"] is True
    # config_and_run 同样先传后执行
    local.write_bytes(b"G21\nG0 X0 Y0\n")
    assert device.execute("config_and_run", {"path": "/sd/gcodes/cr.nc", "local_path": str(local), "x": 0, "y": 0}) == "加工已开始（当前状态 Run；新一代固件 play 成功时无应答）"
    assert device.execute("status", {})["state"] == "Run"
    device.execute("abort", {})
    # 本地文件不存在时按上传失败报错，不执行加工
    with pytest.raises(ProtocolError, match="读取失败"):
        device.execute("play", {"path": "/sd/gcodes/none.nc", "local_path": str(tmp_path / "ghost.nc")})
    assert device.execute("status", {})["state"] == "Idle"


def test_execute_config_and_time_operations(device: CarveraProtocol) -> None:
    # 固件 config-get 应答为 “sd: <key> is set to <value>”，不是 key = value
    assert device.execute("config_get", {"key": "stop_on_cover_open"}) == "true"  # config-get sd
    assert device.execute("config_set", {"key": "stop_on_cover_open", "value": "false"}) == "ok"  # config-set sd
    assert device.execute("config_get", {"key": "stop_on_cover_open"}) == "false"
    with pytest.raises(ProtocolError, match="参数不存在"):
        device.execute("config_get", {"key": "no_such_key"})
    assert device.execute("config_restore", {}) == "ok"  # config-restore
    assert device.execute("config_get", {"key": "stop_on_cover_open"}) == "true"
    assert device.execute("config_default", {}) == "ok"  # config-default
    assert int(device.execute("query_time", {})) >= 0  # time（无参查询）
    # time <ts> 固件不应答：同步后用 time 回读校验
    synced = device.execute("sync_time", {"timestamp": 1700000000})
    assert synced == {"timestamp": 1700000000, "device_time": 1700000000}
    assert device.execute("query_time", {}) == "1700000000"
    with pytest.raises(ProtocolError, match="key"):
        device.execute("config_get", {})


# ---------- 流程编排端到端（execute 操作写入脚本经 API 执行） ----------


@pytest.fixture()
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "carvera-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def test_full_run_with_carvera_operations(isolated_api: Database) -> None:
    admin = TestClient(app_module.app)
    login(admin, "admin", "admin123")
    catalog = {item["name"]: item for item in admin.get("/api/protocols").json()}
    assert catalog["carvera"]["driver_available"] is True
    tested = admin.post("/api/protocols/carvera/test", json={"config": {"transport": "simulator"}})
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is True
    script = {
        "schema_version": 1,
        "name": "Carvera 加工前检查流程",
        "product_model": "Z1",
        "variables": {},
        "steps": [
            {
                "id": "prepare",
                "name": "运动与刀具检查",
                "protocol": "carvera",
                "timeout_ms": 10000,
                "retries": 0,
                "on_fail": "stop",
                "actions": [
                    {"type": "execute", "operation": "status", "save_as": "st"},
                    {"type": "assert", "actual": "${st.state}", "operator": "equals", "expected": "Idle"},
                    {"type": "execute", "operation": "set_work_position", "params": {"axis": "X", "value": 0}},
                    {"type": "execute", "operation": "jog", "params": {"axis": "X", "distance": 2.5}},
                    {"type": "execute", "operation": "status", "save_as": "st2"},
                    {"type": "assert", "actual": "${st2.wpos.0}", "operator": "equals", "expected": 2.5},
                    {"type": "execute", "operation": "change_tool", "params": {"tool": 2}},
                    {"type": "execute", "operation": "status", "save_as": "st3"},
                    {"type": "assert", "actual": "${st3.tool.number}", "operator": "equals", "expected": 2},
                ],
            },
            {
                "id": "machining",
                "name": "Config and Run 加工",
                "protocol": "carvera",
                "timeout_ms": 10000,
                "retries": 0,
                "on_fail": "stop",
                "actions": [
                    {"type": "execute", "operation": "config_and_run",
                     "params": {"path": "/sd/gcodes/demo.nc", "x": -5, "y": -3}},
                    {"type": "execute", "operation": "status", "save_as": "run_st"},
                    {"type": "assert", "actual": "${run_st.state}", "operator": "equals", "expected": "Run"},
                    {"type": "execute", "operation": "abort"},
                    {"type": "execute", "operation": "config_get", "params": {"key": "stop_on_cover_open"}, "save_as": "cover"},
                    {"type": "assert", "actual": "${cover}", "operator": "equals", "expected": "true"},
                ],
            },
        ],
    }
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_carvera_protocol"}, json={"definition": script})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scan = admin.post("/api/test-runs/scan", json={"sn": "SN-CARVERA-0001", "script_id": script_id})
    assert scan.status_code == 200, scan.text
    assert scan.json()["can_start"] is True
    started = admin.post("/api/test-runs", json={"sn": "SN-CARVERA-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run = started.json()
    for _ in range(200):
        run = admin.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "PASS", run


def test_frame_parser_counts_dropped_frames() -> None:
    """解析器统计 CRC/帧尾校验失败的丢帧数（联机判断 CRC16 变体是否选对）。"""
    good = pack_frame(0x90, b"ok")
    bad = bytearray(good)
    bad[5] ^= 0xFF  # 破坏数据内容，CRC 校验失败
    parser = FrameParser()
    frames = parser.feed(bytes(bad) + good)
    assert [frame.text for frame in frames] == ["ok"]
    assert parser.dropped == 1


def test_driver_writes_comm_log() -> None:
    """驱动收发自动写通讯调试日志：EVT 连接/操作 + TX/RX 帧（含 hex 明细）。"""
    from testsystem.carvera import COMM_LOG

    COMM_LOG.clear()
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 500})
    try:
        protocol.execute("version", {})
    finally:
        protocol.close()
    entries = list(COMM_LOG)
    directions = [entry["direction"] for entry in entries]
    assert "EVT" in directions and "TX" in directions and "RX" in directions
    tx = next(entry for entry in entries if entry["direction"] == "TX")
    assert tx["detail"].startswith("86 68")
    rx = next(entry for entry in entries if entry["direction"] == "RX")
    assert "0x90" in rx["summary"]
    COMM_LOG.clear()
