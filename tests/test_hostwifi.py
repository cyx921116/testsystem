"""电脑侧 WiFi 扫描与连热点（hostwifi）：BSS 列表解析、热点查找、profile 生成与连接等待。

解析用手工拼的 WLAN_BSS_LIST 字节块覆盖两种系统布局（Win11 紧凑记录 / 旧系统内联变长记录），
不依赖真实无线网卡；真实扫描只在 Windows 且有网卡时跑一次。连热点（connect_hotspot）用假的
WlanApi / netsh / ipconfig 替身验证状态机，不切本机网络。
"""
from __future__ import annotations

import struct
import sys
import types

import pytest

import testsystem.hostwifi as hostwifi
from testsystem.hostwifi import (
    HostAp,
    HostWifiError,
    _auth_from_ie,
    _channel_from_ie,
    _decode_console,
    _frequency_to_channel,
    _parse_connection_attributes,
    build_profile_xml,
    connect_hotspot,
    find_network,
    local_ipv4_addresses,
    parse_bss_list,
    strongest,
)

_IE_RSN = bytes([48, 4]) + b"\x00\x0f\xac\x04"
_IE_WPA = bytes([221, 6]) + b"\x00\x50\xf2\x01\x01\x01"


def _ssid_ie(ssid: bytes) -> bytes:
    return bytes([0, len(ssid)]) + ssid


def _rows() -> list[dict]:
    return [
        {"ssid": b"MakerA_Test", "rssi": -36, "quality": 95, "freq": 2462000, "cap": 0x0011, "phy": 10,
         "bssid": "b0:df:c1:20:b0:01", "ie": _ssid_ie(b"MakerA_Test") + _IE_RSN},
        {"ssid": "Makera_A1SATC_0100017".encode(), "rssi": -41, "quality": 93, "freq": 2462000, "cap": 0x0001,
         "phy": 7, "bssid": "38:44:be:c1:a4:21", "ie": _ssid_ie(b"Makera_A1SATC_0100017")},
        {"ssid": "测试3".encode(), "rssi": -49, "quality": 88, "freq": 5180000, "cap": 0x0011, "phy": 10,
         "bssid": "32:f5:27:1a:69:8a", "ie": _ssid_ie("测试3".encode()) + _IE_WPA},
        # 隐藏 SSID + 网卡没给 RSSI（0）：按信号百分比折算
        {"ssid": b"", "rssi": 0, "quality": 66, "freq": 5955000, "cap": 0x0000, "phy": 13,
         "bssid": "aa:bb:cc:dd:ee:ff", "ie": bytes([0, 0])},
    ]


def _fill_head(buf: bytearray, rec: int, row: dict, *, rssi_at: int, quality_at: int, cap_at: int, freq_at: int,
               rate_len_at: int) -> None:
    ssid = row["ssid"]
    struct.pack_into("<I", buf, rec + 0, len(ssid))
    buf[rec + 4:rec + 4 + len(ssid)] = ssid
    buf[rec + 40:rec + 46] = bytes.fromhex(row["bssid"].replace(":", ""))
    struct.pack_into("<i", buf, rec + 48, 1)
    struct.pack_into("<I", buf, rec + 52, row["phy"])
    struct.pack_into("<h", buf, rec + rate_len_at, 4)
    struct.pack_into("<i", buf, rec + rssi_at, row["rssi"])
    struct.pack_into("<I", buf, rec + quality_at, row["quality"])
    struct.pack_into("<H", buf, rec + cap_at, row["cap"])
    struct.pack_into("<I", buf, rec + freq_at, row["freq"])


def compact_buffer(rows: list[dict], *, stride: int = 360) -> bytes:
    """Win11 紧凑布局：等长记录数组 + 之后的 IE 数据块（352/356 处是相对本记录起点的偏移与长度）。

    IE 数据块按记录倒序摆放：证明解析不依赖数据块顺序。
    """
    buf = bytearray(8 + len(rows) * stride)
    for index in reversed(range(len(rows))):
        rec = 8 + index * stride
        _fill_head(buf, rec, rows[index], rssi_at=56, quality_at=60, cap_at=64, freq_at=92, rate_len_at=96)
        struct.pack_into("<I", buf, rec + 352, len(buf) - rec)
        struct.pack_into("<I", buf, rec + 356, len(rows[index]["ie"]))
        buf += rows[index]["ie"]
        buf += b"\x00" * (-len(buf) % 4)
    struct.pack_into("<II", buf, 0, len(buf), len(rows))
    return bytes(buf)


def inline_buffer(rows: list[dict]) -> bytes:
    """旧系统内联布局：记录头 0x168 字节（速率集在 lRssi 之前）+ 紧跟的 IE 数据，补齐到 4 字节。"""
    buf = bytearray(8)
    for row in rows:
        rec = len(buf)
        head = bytearray(0x168)
        buf += head
        _fill_head(buf, rec, row, rssi_at=0xB8, quality_at=0xBC, cap_at=0xD8, freq_at=0xDC, rate_len_at=56)
        struct.pack_into("<I", buf, rec + 0x164, len(row["ie"]))
        buf += row["ie"]
        buf += b"\x00" * (-len(buf) % 4)
    struct.pack_into("<II", buf, 0, len(buf), len(rows))
    return bytes(buf)


def test_parse_compact_layout_matches_real_win11_records() -> None:
    aps = parse_bss_list(compact_buffer(_rows()))
    assert [(ap.ssid, ap.rssi, ap.signal_pct, ap.channel, ap.band, ap.auth) for ap in aps] == [
        ("MakerA_Test", -36, 95, 11, "2.4G", "RSN"),
        ("Makera_A1SATC_0100017", -41, 93, 11, "2.4G", "OPEN"),
        ("测试3", -49, 88, 36, "5G", "WPA"),
        ("", -67, 66, 1, "6G", "OPEN"),
    ]
    assert aps[1].bssid == "38:44:be:c1:a4:21" and aps[1].rssi_estimated is False
    assert aps[1].phy_type == 7
    # 隐藏 SSID 且网卡没给 RSSI：按信号百分比折算并标注
    assert aps[3].rssi_estimated is True
    assert aps[1].to_dict()["ssid"] == "Makera_A1SATC_0100017"


def test_parse_inline_layout_matches_legacy_records() -> None:
    aps = parse_bss_list(inline_buffer(_rows()))
    assert [(ap.ssid, ap.rssi, ap.signal_pct, ap.channel, ap.band, ap.auth) for ap in aps] == [
        ("MakerA_Test", -36, 95, 11, "2.4G", "RSN"),
        ("Makera_A1SATC_0100017", -41, 93, 11, "2.4G", "OPEN"),
        ("测试3", -49, 88, 36, "5G", "WPA"),
        ("", -67, 66, 1, "6G", "OPEN"),
    ]


def test_parse_compact_layout_stride_is_discovered_not_hardcoded() -> None:
    """记录头长度不是 360（系统改了）也认得出：步长从数据自检出来。"""
    aps = parse_bss_list(compact_buffer(_rows()[:3], stride=368))
    assert [ap.ssid for ap in aps] == ["MakerA_Test", "Makera_A1SATC_0100017", "测试3"]


def test_parse_empty_and_truncated_lists() -> None:
    assert parse_bss_list(struct.pack("<II", 8, 0)) == []
    with pytest.raises(HostWifiError, match="不完整"):
        parse_bss_list(b"\x10\x00")
    with pytest.raises(HostWifiError, match="不完整"):
        parse_bss_list(compact_buffer(_rows())[:-16])


def test_parse_unknown_layout_raises_instead_of_guessing() -> None:
    junk = struct.pack("<II", 400, 2) + bytes(392)
    with pytest.raises(HostWifiError, match="认不出"):
        parse_bss_list(junk)


def test_parse_undecodable_records_raise() -> None:
    """记录步长对得上但信号/速率字段全是垃圾：说明记录头布局没见过，明确报错。"""
    rows = _rows()[:3]
    for row in rows:
        row.update(rssi=5000, quality=987654, cap=0)
    with pytest.raises(HostWifiError, match="只有"):
        parse_bss_list(compact_buffer(rows))


@pytest.mark.parametrize(
    ("freq_khz", "expected"),
    [
        (2412000, (1, "2.4G")), (2462000, (11, "2.4G")), (2484000, (14, "2.4G")),
        (5180000, (36, "5G")), (5745000, (149, "5G")),
        (5955000, (1, "6G")), (3100000, (None, "")), (0, (None, "")),
    ],
)
def test_frequency_to_channel(freq_khz: int, expected: tuple) -> None:
    assert _frequency_to_channel(freq_khz) == expected


def test_channel_comes_from_beacon_not_from_frequency_rounding() -> None:
    """网卡报的中心频率有偏差（真机实测 5177.44 MHz = 信道 36）：按频率折算会差一格，信标里的主信道才是准的。"""
    ht_operation = bytes([61, 22]) + bytes([36]) + bytes(21)
    assert _frequency_to_channel(5177440) == (35, "5G")
    assert _channel_from_ie(_ssid_ie(b"x") + ht_operation, 5177440) == (36, "5G")
    ds_param = bytes([3, 1, 9])
    assert _channel_from_ie(_ssid_ie(b"x") + ds_param, 2452000) == (9, "2.4G")
    # 没有信道字段 / 字段坏了：退回按频率折算
    assert _channel_from_ie(_ssid_ie(b"x"), 5180000) == (36, "5G")
    assert _channel_from_ie(None, 2462000) == (11, "2.4G")
    assert _channel_from_ie(bytes([61, 22]) + bytes([0]) + bytes(21), 5180000) == (36, "5G")


def test_auth_from_information_elements() -> None:
    assert _auth_from_ie(_ssid_ie(b"x") + _IE_RSN) == "RSN"
    assert _auth_from_ie(_ssid_ie(b"x") + _IE_WPA) == "WPA"
    assert _auth_from_ie(_ssid_ie(b"x") + bytes([1, 2, 0x82, 0x84])) == "OPEN"
    assert _auth_from_ie(b"") == "OPEN"
    assert _auth_from_ie(None) is None
    # 厂商私有 IE 但不是微软 WPA OUI：不算加密
    assert _auth_from_ie(bytes([221, 6]) + b"\x00\x50\xf2\x02\x02\x02") == "OPEN"


def _ap(ssid: str, rssi: int, pct: int = 90) -> HostAp:
    return HostAp(ssid=ssid, bssid="02:00:00:00:00:01", rssi=rssi, rssi_estimated=False, signal_pct=pct,
                  channel=6, band="2.4G", auth="OPEN", phy_type=7)


def test_strongest_picks_highest_rssi_among_same_ssid() -> None:
    aps = [_ap("Makera_A1SATC_0100017", -60), _ap("MakerA_Test", -36), _ap("Makera_A1SATC_0100017", -41)]
    assert strongest(aps, "Makera_A1SATC_0100017").rssi == -41
    assert strongest(aps, "NoSuchAp") is None
    # 名称精确匹配：前缀/后缀相近的热点不能顶替（产线里全是同前缀的机器热点）
    assert strongest(aps, "Makera_A1SATC_010001") is None


def test_find_network_scans_with_target_and_returns_all(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_scan(timeout_ms: int, target=None, **kwargs):
        seen.update(timeout_ms=timeout_ms, target=target)
        return [_ap("Makera_A1SATC_0100017", -41), _ap("MakerA_Test", -36)]

    monkeypatch.setattr(hostwifi, "scan_networks", fake_scan)
    best, aps = find_network("Makera_A1SATC_0100017", timeout_ms=12345)
    assert seen == {"timeout_ms": 12345, "target": "Makera_A1SATC_0100017"}
    assert best.ssid == "Makera_A1SATC_0100017" and best.rssi == -41 and len(aps) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="电脑侧 WiFi 扫描只支持 Windows")
def test_real_scan_on_this_pc() -> None:
    """本机真实扫描（没有无线网卡的机器/CI 跳过）：触发扫描后能拿到热点，字段范围合理。"""
    try:
        aps = hostwifi.scan_networks(10000)
    except HostWifiError as exc:
        pytest.skip(f"本机做不了电脑侧 WiFi 扫描：{exc}")
    assert aps, "触发扫描 10 秒后一个热点都没扫到"
    for ap in aps:
        assert -100 <= ap.rssi <= 0 and 0 <= ap.signal_pct <= 100
        assert len(ap.bssid) == 17


# ---------- 电脑连接热点（host_wifi_connect 的底层实现） ----------


def _connection_blob(
    state: int = 1, mode: int = 0, profile: str = "MakerA_Test_5G", ssid: str = "MakerA_Test_5G",
    bssid: bytes = b"\xb0\xdf\xc1\x20\xb0\x11", quality: int = 93,
) -> bytes:
    blob = bytearray(604)
    struct.pack_into("<II", blob, 0, state, mode)
    name = profile.encode("utf-16-le")
    blob[8:8 + len(name)] = name
    raw_ssid = ssid.encode("utf-8")
    struct.pack_into("<I", blob, 520, len(raw_ssid))
    blob[524:524 + len(raw_ssid)] = raw_ssid
    blob[560:566] = bssid
    struct.pack_into("<I", blob, 576, quality)
    return bytes(blob)


def test_parse_connection_attributes_matches_win11_layout() -> None:
    """WLAN_CONNECTION_ATTRIBUTES（Win11 实测 604 字节）字段偏移：当前连接状态/配置名/SSID。"""
    blob = _connection_blob()
    assert _parse_connection_attributes(blob) == {
        "connected": True, "state": 1, "mode": 0, "profile": "MakerA_Test_5G",
        "ssid": "MakerA_Test_5G", "bssid": "b0:df:c1:20:b0:11", "signal_quality": 93,
    }
    disconnected = _parse_connection_attributes(_connection_blob(state=4, ssid="", quality=0))
    assert disconnected["connected"] is False and disconnected["state"] == 4
    assert _parse_connection_attributes(b"\x00" * 100) is None


def test_build_profile_xml_open_and_wpa2() -> None:
    xml = build_profile_xml("Makera_A1SATC_01001")
    assert "<authentication>open</authentication>" in xml and "<encryption>none</encryption>" in xml
    assert "<hex>4D616B6572615F4131534154435F3031303031</hex>" in xml
    assert xml.count("<name>Makera_A1SATC_01001</name>") == 2
    assert "sharedKey" not in xml

    psk = build_profile_xml("Test & AP", "secret123", profile_name="TS & Profile")
    assert "<authentication>WPA2PSK</authentication>" in psk and "<encryption>AES</encryption>" in psk
    assert "<keyContent>secret123</keyContent>" in psk
    assert "<name>TS &amp; Profile</name>" in psk and "<name>Test &amp; AP</name>" in psk
    assert "<hex>546573742026204150</hex>" in psk
    # 中文 SSID 按 UTF-8 字节写 hex
    assert "<hex>E6B58BE8AF95</hex>" in build_profile_xml("测试")


def test_build_profile_xml_validates_inputs() -> None:
    with pytest.raises(HostWifiError, match="不能为空"):
        build_profile_xml("")
    with pytest.raises(HostWifiError, match="过长"):
        build_profile_xml("x" * 33)
    with pytest.raises(HostWifiError, match="8~63"):
        build_profile_xml("ap", "short")
    with pytest.raises(HostWifiError, match="控制字符"):
        build_profile_xml("ap\n", "")
    with pytest.raises(HostWifiError, match="控制字符"):
        build_profile_xml("ap", "12345678\n")


def test_decode_console_and_local_ipv4_parse(monkeypatch) -> None:
    assert _decode_console("测试适配器".encode("utf-8")) == "测试适配器"
    # 中文 Windows 上 netsh/ipconfig 输出走 ANSI 代码页 GBK；英文 Windows CI 的首选编码是 cp1252，
    # 它会把 GBK 字节原样解成乱码又不报错——这里模拟中文 Windows 的代码页，别依赖跑测试的机器语言
    monkeypatch.setattr(hostwifi.locale, "getpreferredencoding", lambda *args, **kwargs: "gbk")
    assert _decode_console("测试适配器".encode("gbk")) == "测试适配器"
    assert _decode_console(b"IPv4 Address . . . : 192.168.4.2") == "IPv4 Address . . . : 192.168.4.2"
    sample = (
        "Windows IP 配置\n\n无线局域网适配器 WLAN:\n\n"
        "   IPv4 地址 . . . . . . . . . . . . : 192.168.4.2\n"
        "   子网掩码  . . . . . . . . . . . . : 255.255.255.0\n"
        "以太网适配器 以太网:\n"
        "   IPv4 地址 . . . . . . . . . . . . : 10.0.0.5\n"
        "   IPv4 Address. . . . . . . . . . . : 192.168.4.2\n"
    )

    def fake_run(argv, *, cwd=None, timeout_s=30.0):
        assert argv == ["ipconfig"]
        return 0, sample

    monkeypatch.setattr(hostwifi, "_run_console_command", fake_run)
    assert local_ipv4_addresses() == ["192.168.4.2", "10.0.0.5"]


def test_add_wlan_profile_writes_xml_and_checks_netsh(monkeypatch) -> None:
    captured: dict = {}

    def fake_run(argv, *, cwd=None, timeout_s=30.0):
        captured["argv"] = argv
        names = list(hostwifi.os.listdir(cwd))
        captured["files"] = names
        with open(hostwifi.os.path.join(cwd, names[0]), encoding="utf-8") as handle:
            captured["xml"] = handle.read()
        return 0, "已将配置文件 Makera_A1SATC_01001 添加到接口 WLAN。"

    monkeypatch.setattr(hostwifi, "_run_console_command", fake_run)
    assert hostwifi.add_wlan_profile("Makera_A1SATC_01001") == "Makera_A1SATC_01001"
    argv = captured["argv"]
    assert argv[:4] == ["netsh", "wlan", "add", "profile"]
    assert argv[4].startswith("filename=profile_") and argv[4].endswith(".xml")
    assert argv[5] == "user=current"
    assert "<name>Makera_A1SATC_01001</name>" in captured["xml"]
    assert captured["files"] == [argv[4].removeprefix("filename=")]

    def failing_run(argv, *, cwd=None, timeout_s=30.0):
        return 1, "配置文件无效"

    monkeypatch.setattr(hostwifi, "_run_console_command", failing_run)
    with pytest.raises(HostWifiError, match="退出码 1.*配置文件无效"):
        hostwifi.add_wlan_profile("Makera_A1SATC_01001")


class _FakeWlanApi:
    """假的 _WlanApi：连接快照按顺序返回（最后一个保持），记录 close。"""

    def __init__(self, connections=None, bss: bytes = b""):
        self.interface = "Fake Wi-Fi"
        self._connections = list(connections or [])
        self._bss = bss
        self.closed = False

    def current_connection(self):
        if not self._connections:
            return None
        if len(self._connections) > 1:
            return self._connections.pop(0)
        return self._connections[0]

    def bss_list_bytes(self) -> bytes:
        return self._bss

    def close(self) -> None:
        self.closed = True


_TARGET = "Makera_A1SATC_01001"


def _conn(ssid: str, connected: bool = True) -> dict:
    return {
        "connected": connected, "state": 1 if connected else 4, "mode": 0, "profile": ssid,
        "ssid": ssid if connected else "", "bssid": "38:44:be:c1:a6:4c" if connected else "",
        "signal_quality": 80 if connected else None,
    }


def test_connect_hotspot_returns_immediately_when_already_connected(monkeypatch) -> None:
    calls: list[str] = []
    api = _FakeWlanApi([_conn(_TARGET)])
    monkeypatch.setattr(hostwifi, "_WlanApi", lambda: api)
    monkeypatch.setattr(hostwifi, "local_ipv4_addresses", lambda: ["192.168.0.165", "192.168.4.7"])
    monkeypatch.setattr(hostwifi, "add_wlan_profile", lambda *a, **k: calls.append("add"))
    monkeypatch.setattr(hostwifi, "connect_wlan", lambda *a, **k: calls.append("connect"))
    result = connect_hotspot(_TARGET)
    assert result["connected"] is True and result["already"] is True and result["ip"] == "192.168.4.7"
    assert calls == [] and api.closed is True


def test_connect_hotspot_switches_network_and_waits_for_dhcp(monkeypatch) -> None:
    calls: list[str] = []
    api = _FakeWlanApi([_conn("MakerA_Test_5G"), _conn("MakerA_Test_5G"), _conn(_TARGET), _conn(_TARGET)])
    ips = iter([["192.168.0.165"], ["192.168.0.165", "192.168.4.9"]])

    def fake_add(ssid, password="", **kwargs):
        calls.append(f"add:{ssid}:{password}:{kwargs.get('profile_name')}")
        return ssid

    def fake_connect(profile, ssid, interface=None):
        calls.append(f"connect:{profile}:{ssid}")
        return 0, "ok"

    monkeypatch.setattr(hostwifi, "_WlanApi", lambda: api)
    monkeypatch.setattr(hostwifi.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(hostwifi, "local_ipv4_addresses", lambda: next(ips))
    monkeypatch.setattr(hostwifi, "add_wlan_profile", fake_add)
    monkeypatch.setattr(hostwifi, "connect_wlan", fake_connect)
    result = connect_hotspot(_TARGET, poll_ms=50)
    assert result["connected"] is True and result["already"] is False and result["ip"] == "192.168.4.9"
    assert result["profile"] == _TARGET and result["bssid"] == "38:44:be:c1:a6:4c"
    assert calls == [f"add:{_TARGET}::{_TARGET}", f"connect:{_TARGET}:{_TARGET}"]
    assert api.closed is True


def test_connect_hotspot_timeout_reports_state_and_visible_aps(monkeypatch) -> None:
    api = _FakeWlanApi([_conn("MakerA_Test_5G")], bss=compact_buffer([_rows()[0]]))
    clock = [0.0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += max(float(seconds), 0.05)

    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=fake_sleep)
    connect_calls: list[str] = []

    def fake_connect(profile, ssid, interface=None):
        connect_calls.append(ssid)
        return 0, "ok"

    monkeypatch.setattr(hostwifi, "_WlanApi", lambda: api)
    monkeypatch.setattr(hostwifi, "time", fake_time)
    monkeypatch.setattr(hostwifi, "local_ipv4_addresses", lambda: ["192.168.0.165"])
    monkeypatch.setattr(hostwifi, "add_wlan_profile", lambda ssid, password="", **kwargs: ssid)
    monkeypatch.setattr(hostwifi, "connect_wlan", fake_connect)
    with pytest.raises(HostWifiError) as excinfo:
        connect_hotspot(_TARGET, timeout_ms=1000, poll_ms=200)
    message = str(excinfo.value)
    assert f"1000 ms 内未连上热点「{_TARGET}」并拿到 192.168.4. 网段地址" in message
    assert "最后状态 已连接「MakerA_Test_5G」" in message
    assert "本机 IPv4：192.168.0.165" in message
    assert "当前可见热点：MakerA_Test" in message and "列表里没有目标热点" in message
    assert api.closed is True and connect_calls


def test_connect_hotspot_validates_before_touching_system(monkeypatch) -> None:
    def fail_api():
        raise AssertionError("非法参数不应打开 WlanApi")

    monkeypatch.setattr(hostwifi, "_WlanApi", fail_api)
    with pytest.raises(HostWifiError, match="8~63"):
        connect_hotspot(_TARGET, "short")
