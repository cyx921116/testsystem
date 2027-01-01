"""蓝牙配网（BluFi，规约第 4 章）：协议层 + 假设备端到端 + 流程动作接入。

覆盖：
- 帧层：CRC16（与 pyBluFi/固件同算法的基准向量）、编解码回环、校验拦截、分片规则；
- 安全协商：共享密钥 → 盐值异或 → MD5 派生 AES-128 密钥（规约 4.3.1 固定盐值）；
- WiFi 列表解析与扫描过滤（规约 4.4.2：MK_/MAKERA_Z1_ 前缀、UUID、MAC/RSSI 条件）；
- 端到端：FakeBlufiDevice 完整模拟 ESP32 配网端（DH 密钥交换、AES 加解密、连接状态机），
  ``provision_wifi`` 成功 / 设备报错（如未找到 AP）/ 协商超时 / NO_IP 中间态；
- 流程接入：ble_provision 动作的编译校验与执行器分发（结果落变量、失败转 StepFailure）。

真机蓝牙交互不在单测范围（CI 无适配器）：bleak 链路单独真机联调，这里用假链路注入。
"""
from __future__ import annotations

import asyncio
import hashlib
import struct
import time

import pytest

from testsystem import executor as executor_module
from testsystem.blufi import (
    CONNECT_UNREACHABLE_RETRIES,
    CTRL_CONNECT_WIFI,
    CTRL_GET_WIFI_LIST,
    CTRL_GET_WIFI_STATUS,
    CTRL_SET_OP_MODE,
    CTRL_SET_SEC_MODE,
    DATA_NEG,
    DATA_STA_WIFI_PASSWORD,
    DATA_STA_WIFI_SSID,
    DATA_WIFI_CONNECTION_STATE,
    DATA_WIFI_LIST,
    DEVICE_NAME_PREFIXES,
    OP_MODE_STA,
    PKG_CTRL,
    PKG_DATA,
    SECURITY_SALT,
    STA_CONN_CONNECTING,
    STA_CONN_NO_IP,
    STA_CONN_SUCCESS,
    BluFiError,
    BleakGattLink,
    blufi_crc16,
    derive_aes_key,
    describe_ble_error,
    encode_frame,
    encode_fragments,
    error_text,
    filter_scan_results,
    parse_frame,
    parse_wifi_list,
    provision_wifi,
    split_fragments,
)
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.utils import json_dumps, new_id, utc_now

# ---------------------------------------------------------------------------
# 帧层：CRC16 / 编解码 / 分片
# ---------------------------------------------------------------------------


def test_blufi_crc16_matches_reference() -> None:
    """CRC16 基准向量：与 pyBluFi（BlufiCRC.calcCRC(0, data)，即固件用的算法）逐位一致。"""
    assert blufi_crc16(b"123456789") == 0xD64E
    assert blufi_crc16(b"") == 0x0000
    # 校验范围 = [Seq, DataLen] + 明文数据：seq=7、len=13、数据 "MAKERA_Z1"
    assert blufi_crc16(bytes([7, 13]) + b"MAKERA_Z1") == 0x792D


def test_frame_roundtrip_plain_and_secured() -> None:
    """组帧→解析回环：明文帧与「加密+校验」帧都还原出原数据；Type 打包 = (子类型<<2)|包类型。"""
    key = derive_aes_key(b"\xA5" * 32)
    plain = encode_frame(PKG_DATA, DATA_STA_WIFI_SSID, 1, "HotSpot-5G".encode())
    parsed = parse_frame(plain)
    assert parsed["pkg_type"] == PKG_DATA and parsed["subtype"] == DATA_STA_WIFI_SSID
    assert parsed["payload"] == b"HotSpot-5G" and not parsed["frag"]

    secured = encode_frame(PKG_DATA, DATA_STA_WIFI_PASSWORD, 2, b"p@ss w0rd", encrypted=True, checksum=True, aes_key=key)
    assert parse_frame(secured, key)["payload"] == b"p@ss w0rd"
    assert parse_frame(secured, key)["seq"] == 2
    # 没有协商密钥时解不出明文，校验必然失败：不允许把密文当明文悄悄放行
    with pytest.raises(BluFiError):
        parse_frame(secured)


def test_frame_checksum_corruption_detected() -> None:
    """校验位被破坏必须报错，且报错信息带两侧 CRC 值。"""
    key = derive_aes_key(b"\x01" * 32)
    frame = bytearray(encode_frame(PKG_CTRL, CTRL_SET_SEC_MODE, 3, b"\x03", checksum=True))
    frame[-1] ^= 0xFF
    with pytest.raises(BluFiError) as exc:
        parse_frame(bytes(frame), key)
    assert "CRC16 校验失败" in str(exc.value)


def test_split_fragments_rules() -> None:
    """分片规则（esp-idf 原版语义）：单帧装得下就整包单帧；分片帧数据区留 2 字节前缀。"""
    # 空负载与短负载：单帧
    assert split_fragments(b"", mtu=23, checksum=True) == [b""]
    assert len(split_fragments(b"abc", mtu=23, checksum=True)) == 1
    # MTU 23、带校验：整帧 ≤ MTU-3=20 → 分片帧数据区 = 2(前缀)+片，片上限 = 23-9-2 = 12
    chunks = split_fragments(bytes(range(31)), mtu=23, checksum=True)
    assert [len(chunk) for chunk in chunks] == [12, 12, 7]
    chunks = split_fragments(bytes(range(30)), mtu=23, checksum=True)
    assert [len(chunk) for chunk in chunks] == [12, 12, 6]
    # MTU 23 不带校验：片上限 = 23-9 = 14
    chunks = split_fragments(bytes(range(31)), mtu=23, checksum=False)
    assert [len(chunk) for chunk in chunks] == [14, 14, 3]
    # MTU 517（真机协商的大 MTU）：片上限钳到 253（帧数据区 2+253=255 ≤ 1 字节上限）
    chunks = split_fragments(bytes(i & 0xFF for i in range(600)), mtu=517, checksum=False)
    assert [len(chunk) for chunk in chunks] == [253, 253, 94]


def test_split_fragments_clamped_to_blufi_datalen_on_large_mtu() -> None:
    """大 MTU（真机可协商到 517）时每帧数据区仍要钳在 BluFi 1 字节 Data Length 上限内。

    真机踩过的坑：DH 密钥包约 519 字节，MTU 517 时按 MTU 算出每片 511，
    首片加 2 字节总长前缀 = 513 > 255，encode_frame 拒发（「帧数据长度 513」弹窗）。
    """
    payload = bytes(range(256)) * 2 + bytes(range(7))  # 519 字节（2048 位 DH 密钥包实际大小量级）
    for mtu, checksum in ((517, False), (517, True), (260, False)):
        chunks = split_fragments(payload, mtu=mtu, checksum=checksum)
        assert sum(len(chunk) for chunk in chunks) == len(payload)
        assert len(chunks) > 1
        assert all(len(chunk) <= 253 for chunk in chunks)
        # 编帧后 Data Length 也不能超 255（复现路径：encode_frame 的 1 字节上限校验）
        seqs = iter(range(1000))
        frames = encode_fragments(PKG_DATA, DATA_NEG, payload, seq=lambda: next(seqs), mtu=mtu, checksum=checksum)
        for frame in frames:
            assert frame[3] <= 255, frame[3]


def test_encode_fragments_stock_semantics() -> None:
    """esp-idf 原版分片语义：分片帧数据区 = [剩余长度 LE 2B] + 负载片（接收端跳过前 2 字节），
    尾帧不带分片位、数据区 = 负载尾片原样；单帧装得下时整包单帧、不带前缀。"""
    key = derive_aes_key(b"\x02" * 32)
    # 单片（加密+校验）：没有前缀，末帧无 frag
    frames = encode_fragments(PKG_DATA, DATA_STA_WIFI_SSID, b"ssid", seq=iter([1]).__next__, checksum=True, aes_key=key)
    assert len(frames) == 1
    parsed = parse_frame(frames[0], key)
    assert parsed["payload"] == b"ssid" and not parsed["frag"]

    # 分片：首帧以总长（小端 2 字节）开头且带 frag 标志；尾帧不带标志、数据 = 尾片原样
    payload = bytes(range(40))
    seqs = iter(range(10))
    frames = encode_fragments(PKG_DATA, DATA_NEG, payload, seq=lambda: next(seqs), checksum=True)
    assert len(frames) > 1
    first = parse_frame(frames[0])
    assert first["frag"] is True
    assert first["payload"][:2] == struct.pack("<H", len(payload))
    assert first["payload"][2:] == payload[: len(first["payload"]) - 2]
    last = parse_frame(frames[-1])
    assert last["frag"] is False and last["payload"] == payload[-len(last["payload"]):]

    # 逐帧重组成完整负载（模拟设备端重组）：每片跳 2 字节 + 尾帧原样
    reassembled = bytearray()
    for index, frame in enumerate(frames):
        parsed = parse_frame(frame)
        if parsed["frag"]:
            reassembled.extend(parsed["payload"][2:])
        else:
            reassembled.extend(parsed["payload"])
    assert bytes(reassembled) == payload

    # 空负载：单帧无数据无前缀（GET_WIFI_STATUS 这类无数据指令）
    frames = encode_fragments(PKG_CTRL, CTRL_GET_WIFI_STATUS, b"", seq=lambda: 5, encrypted=True, checksum=True, aes_key=key)
    assert len(frames) == 1 and parse_frame(frames[0], key)["payload"] == b""


def test_session_seq_starts_at_zero_and_increments_per_frame() -> None:
    """规约 4.5 示例：总长度帧 Seq=0x00、密钥数据帧 0x01/0x02/…——首帧必须 0x00。

    真机踩过：先自增再用让首帧 Seq=0x01，设备直接回 ESP_BLUFI_SEQUENCE_ERROR(0)。
    """
    import asyncio

    from testsystem.blufi import BluFiSession

    class NullLink:
        async def connect(self, address, timeout_s=10.0):
            return {"address": address, "mtu": 23}

        async def start_notify(self, callback):
            self.callback = callback

        async def write(self, data):
            self.written.append(bytes(data))

        async def close(self):
            pass

    async def collect():
        link = NullLink()
        link.written = []
        session = BluFiSession(link)
        await session.open("AA:BB:CC:DD:EE:FF")
        # 发一个 40 字节负载（MTU 23 下分 3 片）：逐帧 seq 应为 0,1,2
        await session._send(PKG_DATA, DATA_NEG, bytes(range(40)))
        seqs = [frame[2] for frame in link.written]
        return seqs

    seqs = asyncio.run(collect())
    assert seqs == [0, 1, 2]
    # 下一帧接着递增（同一会话内连续计数）
    session2 = BluFiSession.__new__(BluFiSession)
    session2._tx_seq = 0
    assert session2._next_seq() == 0
    assert session2._next_seq() == 1
    assert session2._next_seq() == 2


def test_derive_aes_key_uses_salt_xor_md5() -> None:
    """密钥派生：共享密钥逐字节异或固定盐值（模 32 循环）后 MD5（规约 4.3.1）。"""
    assert len(SECURITY_SALT) == 32 and SECURITY_SALT[:18] == b"Z1_BLUFI_SALT_2025"
    shared = bytes(range(64))  # 64 字节 > 盐值 32：验证模 32 循环
    expected = hashlib.md5(bytes(b ^ SECURITY_SALT[i % 32] for i, b in enumerate(shared))).digest()
    assert derive_aes_key(shared) == expected
    assert len(derive_aes_key(b"\x00")) == 16  # 输出固定 16 字节（AES-128）


def test_error_text_translations() -> None:
    """错误码中文翻译（规约 4.2.3 错误码表）：常见原因码都在表里。"""
    assert "未找到 AP" in error_text(201)
    assert "四次握手超时" in error_text(15)
    assert "安全模块未初始化" in error_text(4)
    assert "未知错误码" in error_text(99)


# ---------------------------------------------------------------------------
# 扫描过滤与 WiFi 列表解析
# ---------------------------------------------------------------------------


def test_filter_scan_results() -> None:
    """规约 4.4.2 过滤：新前缀 MK_、旧前缀 MAKERA_Z1_、A1S 的 Makera* 名、UUID、RSSI/MAC/精确名条件。"""
    results = [
        {"name": "MK_A1S01", "address": "AA:BB:CC:DD:EE:01", "rssi": -40, "service_uuids": []},
        {"name": "MAKERA_Z1_OLD", "address": "AA:BB:CC:DD:EE:02", "rssi": -60, "service_uuids": []},
        {"name": "JBL_CLIP5", "address": "AA:BB:CC:DD:EE:03", "rssi": -30, "service_uuids": []},
        {"name": None, "address": "AA:BB:CC:DD:EE:04", "rssi": -50,
         "service_uuids": ["0000ffff-0000-1000-8000-00805f9b34fb"]},
        {"name": "MK_FAR", "address": "AA:BB:CC:DD:EE:05", "rssi": -95, "service_uuids": []},
    ]
    matched = filter_scan_results(results)
    addresses = [item["address"] for item in matched]
    assert "AA:BB:CC:DD:EE:01" in addresses and "AA:BB:CC:DD:EE:02" in addresses
    assert "AA:BB:CC:DD:EE:04" in addresses  # 只广播 UUID 没有名字的也命中
    assert "AA:BB:CC:DD:EE:03" not in addresses  # 普通蓝牙音箱不命中
    assert "AA:BB:CC:DD:EE:05" in addresses  # -95 高于默认下限 -100，命中

    # 显式收紧 RSSI：-50（含）以上留下（EE:01 -40、EE:04 -50）
    assert [item["address"] for item in filter_scan_results(results, min_rssi=-50)] == ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:04"]
    by_mac = filter_scan_results(results, mac="aa:bb:cc:dd:ee:02")
    assert [item["address"] for item in by_mac] == ["AA:BB:CC:DD:EE:02"]
    by_name = filter_scan_results(results, name_exact="MK_A1S01")
    assert [item["address"] for item in by_name] == ["AA:BB:CC:DD:EE:01"]
    assert all(item["matched_by"] == "name_prefix" for item in matched if item["name"])
    assert DEVICE_NAME_PREFIXES == ("MAKERA_Z1_", "MK_", "Makera")


def test_filter_scan_results_a1s_names() -> None:
    """A1S v0.0.13.0.0.9 广播名：固件在配置机器名前拼 MK_ 前缀（真机 Windows 列表核实）。

    机器名 Makera_A1SATC_*、默认名 Makera_XX_* 都按前缀命中；精确名匹配要求
    广播名等于目标名或以目标名结尾（剥掉固件拼的 MK_ 前缀后相等），大小写不敏感。
    """
    results = [
        # 产线机器名经固件广播后的形态：MK_ + wifi.machine_name
        {"name": "MK_Makera_A1SATC_0100017", "address": "AA:BB:CC:DD:EE:10", "rssi": -40, "service_uuids": []},
        # 固件默认名（wifi.machine_name 未配置时）同样带 MK_ 前缀
        {"name": "MK_Makera_XX_30AB", "address": "AA:BB:CC:DD:EE:11", "rssi": -55, "service_uuids": []},
        # 不带前缀的裸机器名（部分系统回缓存名）也要命中
        {"name": "Makera_A1SATC_0100018", "address": "AA:BB:CC:DD:EE:12", "rssi": -60, "service_uuids": []},
        {"name": "makera-unknown-gadget", "address": "AA:BB:CC:DD:EE:13", "rssi": -45, "service_uuids": []},
        {"name": "Makera-blufi", "address": "AA:BB:CC:DD:EE:14", "rssi": -70, "service_uuids": []},
    ]
    matched = filter_scan_results(results)
    addresses = {item["address"] for item in matched}
    # Makera 前缀（大小写不敏感）全部命中
    assert {"AA:BB:CC:DD:EE:10", "AA:BB:CC:DD:EE:11", "AA:BB:CC:DD:EE:12", "AA:BB:CC:DD:EE:13", "AA:BB:CC:DD:EE:14"} <= addresses
    # 精确名：目标填配置机器名（不含 MK_），广播名带 MK_ 前缀照样命中
    by_name = filter_scan_results(results, name_exact="Makera_A1SATC_0100017")
    assert [item["address"] for item in by_name] == ["AA:BB:CC:DD:EE:10"]
    # 大小写不敏感；目标名带 MK_ 前缀也能匹配（老草稿里直接填广播名的写法）
    assert [item["address"] for item in filter_scan_results(results, name_exact="mk_makera_a1satc_0100017")] == ["AA:BB:CC:DD:EE:10"]
    # 相邻 SN 的机器不能被误配（尾号不同的完整名不做后缀包含）
    assert filter_scan_results(results, name_exact="Makera_A1SATC_010001") == []
    assert [item["address"] for item in filter_scan_results(results, name_exact="MK_Makera_XX_30AB")] == ["AA:BB:CC:DD:EE:11"]


def test_provision_wifi_named_device_not_found(monkeypatch) -> None:
    """指定机器名扫描不到：失败消息带上目标名（而不是泛泛的“未发现 Makera 设备”）。"""
    from testsystem import blufi as blufi_module

    device = FakeBlufiDevice()

    async def fake_scan(**kwargs):
        assert kwargs.get("name_exact") == "Makera_A1SATC_01001"
        return []

    monkeypatch.setattr(blufi_module, "scan_devices_async", fake_scan)
    result = provision_wifi(
        "测试一下", "12345678", device_name="Makera_A1SATC_01001", key_size=512,
        link_factory=lambda: FakeGattLink(device), scan_timeout_s=0.5,
    )
    assert result["ok"] is False
    assert "Makera_A1SATC_01001" in result["message"] and "未发现名为" in result["message"]
    assert device.closed is False


def test_parse_wifi_list() -> None:
    """WiFi 列表格式（规约 4.5 步骤 3）：[SSID长度(含RSSI字节), RSSI(有符号), SSID数据, …]。"""
    data = bytes([len("Office") + 1, 0xC4]) + b"Office"  # RSSI -60
    workshop = "生产车间-5G".encode()
    data += bytes([len(workshop) + 1, 0x50]) + workshop  # 长度字节按 UTF-8 字节数 + 1
    data += bytes([0])  # 长度 0 的脏尾（解析应停住不崩）
    entries = parse_wifi_list(data)
    assert [{"ssid": e["ssid"], "rssi": e["rssi"]} for e in entries] == [
        {"ssid": "Office", "rssi": -60},
        {"ssid": "生产车间-5G", "rssi": 0x50},
    ]


# ---------------------------------------------------------------------------
# 假设备端到端：FakeBlufiDevice + FakeGattLink（模拟 ESP32 配网端）
# ---------------------------------------------------------------------------


class FakeBlufiDevice:
    """按规约实现一个会话级的 ESP32 配网端：DH 协商、AES 加解密、连接状态机。

    status_sequence 按每次状态轮询弹出（None 表示停在当前值）；connect_error 在
    触发连接时回 ERROR 报文（如 201 未找到 AP）；silent=True 不回任何帧（超时用例）。
    """

    def __init__(
        self,
        *,
        connect_error: int | None = None,
        status_sequence: list[int] | None = None,
        silent: bool = False,
        unplugged: bool = False,
    ) -> None:
        self.ssid: str | None = None
        self.password: str | None = None
        self.op_mode: int | None = None
        self.sta_conn = STA_CONN_CONNECTING
        self.secured = False
        self.connect_error = connect_error
        self.status_sequence = status_sequence or []
        self.silent = silent
        self.unplugged = unplugged
        self.closed = False
        self._associated = False
        self._aes_key: bytes | None = None
        self._rx_buffer = bytearray()
        self._rx_fragmenting = False
        self._rx_total = 0
        self._seq = 0
        self._notify: callable | None = None  # type: ignore[valid-type]

    # --- 传输侧 ---
    def attach(self, notify) -> None:
        """记录通知回调（FakeGattLink 连接时注入）。"""
        self._notify = notify

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFF
        return self._seq

    def _send(self, pkg_type: int, subtype: int, payload: bytes = b"", *, encrypted: bool = False, checksum: bool = False) -> None:
        """像真设备一样把应答拆成 ≤20 字节的 BLE 通知帧逐帧发出。"""
        frames = encode_fragments(
            pkg_type, subtype, payload, seq=self._next_seq,
            encrypted=encrypted, checksum=checksum, mtu=20, aes_key=self._aes_key,
        )
        for frame in frames:
            assert self._notify is not None
            self._notify(frame)

    # --- 协议侧 ---
    def on_write(self, data: bytes) -> None:
        """收到主机一帧：解析（已加密的先解密）、分片重组、按子类型处理。

        重组按 esp-idf 原版设备端语义：每个分片帧数据区前 2 字节跳过，
        尾帧不带分片位、原样拼接，累计 == 总长才派发。
        """
        if self.silent:
            return
        frame = parse_frame(data, self._aes_key)
        payload = bytes(frame["payload"])
        if frame["frag"]:
            if len(payload) < 2:
                return
            if not self._rx_fragmenting:
                self._rx_fragmenting = True
                self._rx_total = int.from_bytes(payload[:2], "little")
                self._rx_buffer = bytearray(payload[2:])
            else:
                self._rx_buffer.extend(payload[2:])
            return
        if self._rx_fragmenting:
            self._rx_buffer.extend(payload)
            if len(self._rx_buffer) != self._rx_total:
                return
            body = bytes(self._rx_buffer)
            self._rx_buffer = bytearray()
            self._rx_fragmenting = False
        else:
            body = payload
        self._dispatch(frame["pkg_type"], frame["subtype"], body)

    def _dispatch(self, pkg_type: int, subtype: int, data: bytes) -> None:
        if pkg_type == PKG_DATA and subtype == DATA_NEG:
            if data and data[0] == 0x00:
                return  # 总长度报文：记录用不到，等密钥数据
            self._handle_dh_key_data(data[1:])
        elif pkg_type == PKG_CTRL and subtype == CTRL_SET_SEC_MODE:
            if data and data[0] & 0x03 == 0x03:  # 数据校验 + 数据加密
                self.secured = True
            self._send(PKG_CTRL, 0x00, bytes([data[0]]))  # ACK
        elif pkg_type == PKG_CTRL and subtype == CTRL_SET_OP_MODE:
            self.op_mode = data[0] if data else None
            self._send(PKG_CTRL, 0x00, bytes([data[0] if data else 0]))
        elif pkg_type == PKG_DATA and subtype == DATA_STA_WIFI_SSID:
            self.ssid = data.decode("utf-8")
        elif pkg_type == PKG_DATA and subtype == DATA_STA_WIFI_PASSWORD:
            self.password = data.decode("utf-8")
        elif pkg_type == PKG_CTRL and subtype == CTRL_CONNECT_WIFI:
            if self.connect_error is not None:
                self.sta_conn = 0x01
                self._send(PKG_DATA, 0x12, bytes([self.connect_error]), encrypted=True, checksum=True)
            else:
                self.sta_conn = STA_CONN_CONNECTING
                self._associated = False  # 首次轮询时"关联完成"变 SUCCESS，模拟真实时序
        elif pkg_type == PKG_CTRL and subtype == CTRL_GET_WIFI_STATUS:
            if self.status_sequence:
                self.sta_conn = self.status_sequence.pop(0)
            elif self.sta_conn == STA_CONN_CONNECTING and not self._associated:
                self.sta_conn = STA_CONN_SUCCESS  # 模拟设备侧关联完成
            self._send(PKG_DATA, DATA_WIFI_CONNECTION_STATE, bytes([self.op_mode or 0, self.sta_conn, 0]), encrypted=True, checksum=True)
        elif pkg_type == PKG_CTRL and subtype == CTRL_GET_WIFI_LIST:
            payload = bytes([len("Office") + 1, 0xC4]) + b"Office"
            self._send(PKG_DATA, DATA_WIFI_LIST, payload, encrypted=True, checksum=True)
        elif pkg_type == PKG_CTRL and subtype == 0x08:  # CLOSE_CONNECTION
            self.closed = True

    def _handle_dh_key_data(self, data: bytes) -> None:
        """解析主机的 [P_len(2B) P | G_len(2B) G | Y_len(2B) Y]，算共享密钥并回设备公钥。"""
        from cryptography.hazmat.primitives.asymmetric import dh

        index = 0
        p_len = int.from_bytes(data[index : index + 2], "big"); index += 2
        p = int.from_bytes(data[index : index + p_len], "big"); index += p_len
        g_len = int.from_bytes(data[index : index + 2], "big"); index += 2
        g = int.from_bytes(data[index : index + g_len], "big"); index += g_len
        y_len = int.from_bytes(data[index : index + 2], "big"); index += 2
        y_host = int.from_bytes(data[index : index + y_len], "big")

        numbers = dh.DHParameterNumbers(p, g)
        parameters = numbers.parameters()
        private_key = parameters.generate_private_key()
        shared = private_key.exchange(dh.DHPublicNumbers(y_host, numbers).public_key())
        self._aes_key = derive_aes_key(shared)
        y_device = private_key.public_key().public_numbers().y
        self._send(PKG_DATA, DATA_NEG, y_device.to_bytes(max(1, (y_device.bit_length() + 7) // 8), "big"))


class FakeGattLink:
    """bleak 链路的替身：connect/start_notify/write/close 同签名，直连假设备。"""

    def __init__(self, device: FakeBlufiDevice) -> None:
        self.device = device
        self.address = ""
        self.mtu = 23
        self._notify = None

    async def connect(self, address: str, timeout_s: float = 10.0) -> dict:
        if self.device.unplugged:
            raise BluFiError(f"BLE 设备 {address} 连接失败")
        self.address = address
        self._notify = self.device._send and (lambda frame: self._on_notify(frame))
        self._notify_raw = None
        return {"address": address, "mtu": self.mtu}

    async def start_notify(self, callback) -> None:
        # 设备的应答经这里推进会话；call_soon 避免在 write 调用栈里同步回调
        loop = asyncio.get_running_loop()
        self._notify_raw = callback
        self.device.attach(lambda frame: loop.call_soon(callback, frame))

    async def write(self, data: bytes) -> None:
        await asyncio.sleep(0)
        self.device.on_write(bytes(data))

    async def close(self) -> None:
        self.address = ""


def run_provision(device: FakeBlufiDevice, **overrides) -> dict:
    """用假链路跑一遍 provision_wifi（512 位 DH 加速测试；设备 MAC 固定跳过扫描）。"""
    defaults = {
        "device_address": "AA:BB:CC:DD:EE:FF",
        "key_size": 512,
        "connect_timeout_s": 5,
        "negotiate_timeout_s": 5,
        "status_timeout_s": 10,
        "pre_connect_settle_s": 0,
    }
    defaults.update(overrides)
    return provision_wifi("TestWiFi-5G", "p@ss1234", link_factory=lambda: FakeGattLink(device), **defaults)


def test_provision_wifi_by_address_keeps_reported_name(monkeypatch) -> None:
    """已知 MAC 直连：不做二次蓝牙扫描，且把传入的已扫得广播名写入 session/result.device.name。"""
    from testsystem import blufi as blufi_module

    async def forbidden_scan(**kwargs):
        raise AssertionError("device_address 直连不应再次扫描蓝牙")

    monkeypatch.setattr(blufi_module, "scan_devices_async", forbidden_scan)
    result = run_provision(FakeBlufiDevice(), device_name="MK_Makera_A1SATC_0100017")
    assert result["ok"] is True
    assert result["device"]["name"] == "MK_Makera_A1SATC_0100017"
    assert result["device"]["address"] == "AA:BB:CC:DD:EE:FF"


def test_provision_wifi_success_end_to_end() -> None:
    """端到端成功：协商→下发（密文到设备）→触发连接→轮询到 SUCCESS；设备侧密钥/数据一致。"""
    device = FakeBlufiDevice()
    result = run_provision(device)
    assert result["ok"] is True, result["message"]
    assert result["negotiated"] is True
    assert result["sta_conn"] == STA_CONN_SUCCESS
    assert "连接成功并获取 IP" in result["message"]
    assert result["device"]["address"] == "AA:BB:CC:DD:EE:FF"
    assert result["elapsed_ms"] >= 0
    # 设备侧收到的就是明文 SSID/密码（会话加密传输，设备用协商密钥解开）
    assert device.ssid == "TestWiFi-5G" and device.password == "p@ss1234"
    assert device.op_mode == OP_MODE_STA and device.secured is True
    assert device.closed is True  # 会话收尾发了 CLOSE_CONNECTION


def test_provision_wifi_no_ap_found() -> None:
    """设备回 ERROR(201)：结果 ok=False，错误码与中文原因透出。"""
    device = FakeBlufiDevice(connect_error=201)
    result = run_provision(device)
    assert result["ok"] is False
    assert result["error_code"] == 201
    assert "未找到 AP" in result["message"]


def test_provision_wifi_negotiate_timeout() -> None:
    """设备装聋（不回任何帧）：协商按 negotiate_timeout 超时失败，消息提示检查配网模式。"""
    device = FakeBlufiDevice(silent=True)
    result = run_provision(device, negotiate_timeout_s=0.5)
    assert result["ok"] is False
    assert "安全协商超时" in result["message"]
    assert result["negotiated"] is False


def test_provision_wifi_intermediate_states_then_success() -> None:
    """中间态轮询：CONNECTING → NO_IP → SUCCESS 依次经过，最终成功。"""
    device = FakeBlufiDevice(status_sequence=[STA_CONN_CONNECTING, STA_CONN_NO_IP, STA_CONN_SUCCESS])
    result = run_provision(device, status_timeout_s=15)
    assert result["ok"] is True
    assert result["sta_conn"] == STA_CONN_SUCCESS
    assert result["op_mode"] == OP_MODE_STA


def test_provision_wifi_with_list_option() -> None:
    """wifi_list=True：结果附带设备扫描到的热点列表（获取失败也不拦配网）。"""
    device = FakeBlufiDevice()
    result = run_provision(device, wifi_list=True)
    assert result["ok"] is True
    assert result["wifi_list"] == [{"ssid": "Office", "rssi": -60}]


def test_provision_wifi_device_unplugged() -> None:
    """连接失败（设备不在）：直接失败并带中文原因。"""
    device = FakeBlufiDevice(unplugged=True)
    result = run_provision(device)
    assert result["ok"] is False
    assert "连接失败" in result["message"]


def test_provision_wifi_rejects_bad_ssid() -> None:
    """SSID 超长（>32 字节）：发送前就被本地校验拦下，不触设备。"""
    device = FakeBlufiDevice()
    result = provision_wifi(
        "S" * 33, "", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
        link_factory=lambda: FakeGattLink(device), negotiate_timeout_s=5, status_timeout_s=5,
    )
    assert result["ok"] is False and "SSID 超长" in result["message"]
    assert device.ssid is None


def test_provision_wifi_auto_scan_picks_strongest(monkeypatch) -> None:
    """未指定设备时自动扫描取信号最强的 Makera 设备（不能在事件循环里再嵌套 asyncio.run）。"""
    from testsystem import blufi as blufi_module

    device = FakeBlufiDevice()

    async def fake_scan(**kwargs):
        return [
            {"name": "MK_WEAK", "address": "AA:BB:CC:DD:EE:0A", "rssi": -80, "matched_by": "name_prefix"},
            {"name": "MK_STRONG", "address": "AA:BB:CC:DD:EE:0B", "rssi": -35, "matched_by": "name_prefix"},
        ]

    monkeypatch.setattr(blufi_module, "scan_devices_async", fake_scan)
    result = provision_wifi(
        "TestWiFi-5G", "p@ss1234", key_size=512,
        link_factory=lambda: FakeGattLink(device),
        negotiate_timeout_s=5, connect_timeout_s=5, status_timeout_s=10,
    )
    assert result["ok"] is True, result["message"]
    # 连的是信号最强的那台，且广播名进了结果
    assert result["device"]["address"] == "AA:BB:CC:DD:EE:0B"
    assert result["device"]["name"] == "MK_STRONG"
    assert result["device"]["rssi"] == -35


def test_provision_wifi_scan_no_device(monkeypatch) -> None:
    """扫描不到 Makera 设备：失败并提示检查配网模式，不建立任何连接。"""
    from testsystem import blufi as blufi_module

    device = FakeBlufiDevice()

    async def fake_scan(**kwargs):
        return []

    monkeypatch.setattr(blufi_module, "scan_devices_async", fake_scan)
    result = provision_wifi(
        "TestWiFi-5G", "", key_size=512,
        link_factory=lambda: FakeGattLink(device),
        scan_timeout_s=0.5,
    )
    assert result["ok"] is False
    assert "未发现 Makera 配网设备" in result["message"]
    assert device.closed is False  # 没连过设备


# ---------------------------------------------------------------------------
# 链路层：bleak 原生异常翻译与「设备不可达」自动重试（CI 没有蓝牙适配器，换成假 bleak）
# ---------------------------------------------------------------------------


class FakeBleakError(Exception):
    """替身：bleak.exc.BleakError（连接与服务发现阶段的错误）。"""


class BleakDeviceNotFoundError(FakeBleakError):
    """替身：bleak.exc.BleakDeviceNotFoundError（广播没扫到；报文也参与识别）。"""


def _install_fake_bleak(monkeypatch, failures: list[BaseException | None]) -> list:
    """给 blufi 换上假的 bleak：BleakClient.connect 依次抛出 failures 里的异常（None = 连上）。

    重试间隔按 0 计；返回每次 connect 传入的超时（即调用记录）。
    """
    from types import SimpleNamespace

    from testsystem import blufi as blufi_module

    calls: list = []

    class FakeClient:
        def __init__(self, address, timeout=10.0):
            self.address = address
            self.timeout = timeout
            self.is_connected = False
            self.mtu_size = 517

        async def connect(self):
            calls.append(self.timeout)
            outcome = failures[min(len(calls), len(failures)) - 1]
            if outcome is not None:
                raise outcome
            self.is_connected = True

    monkeypatch.setattr(blufi_module, "_import_bleak", lambda: SimpleNamespace(BleakClient=FakeClient))
    monkeypatch.setattr(blufi_module, "CONNECT_UNREACHABLE_RETRY_DELAY_S", 0)
    return calls


def test_describe_ble_error_translations() -> None:
    """四类底层报错各有中文说法与排查方向；「扫得到连不上」与「没扫到」明确区分。"""
    address = "38:44:BE:C1:A6:4E"
    unreachable = describe_ble_error(
        address, FakeBleakError("Could not get GATT services: Unreachable"), timeout_s=10, retries=2
    )
    assert "已扫到设备" in unreachable and address in unreachable and "连接不上" in unreachable
    assert "已自动重试 2 次" in unreachable and "Unreachable" in unreachable
    assert "已自动重试" not in describe_ble_error(address, FakeBleakError("x: Unreachable"), timeout_s=10)

    missing = describe_ble_error(
        address, BleakDeviceNotFoundError(f"Device with address {address} was not found."), timeout_s=10
    )
    assert "没有扫到设备" in missing and address in missing and "10 秒内" in missing

    timeout = describe_ble_error(address, asyncio.TimeoutError(), timeout_s=5)
    assert "连接超时" in timeout and "5 秒内" in timeout

    # 其它报错（含连上之后特征值找不到）走通用说法，不会被误判成「设备没扫到」
    for text in ("Device does not support GATT sessions", "Characteristic 0000ff02-x was not found!"):
        generic = describe_ble_error(address, FakeBleakError(text), timeout_s=5)
        assert "连接/通讯失败" in generic and text in generic and "没有扫到" not in generic


def test_gatt_link_retries_unreachable_then_connects(monkeypatch) -> None:
    """广播扫得到但连不上（Unreachable）：自动重试后连上，重试进度经回调报出，最终不报错。"""
    calls = _install_fake_bleak(monkeypatch, [FakeBleakError("Could not get GATT services: Unreachable"), None])
    notes: list[str] = []
    info = asyncio.run(BleakGattLink(on_retry=notes.append).connect("38:44:BE:C1:A6:4E", timeout_s=8))
    assert info == {"address": "38:44:BE:C1:A6:4E", "mtu": 517}
    assert len(calls) == 2 and calls[0] == 8  # 重试沿用同一个客户端与超时
    assert len(notes) == 1 and "自动重试" in notes[0] and "1/2" in notes[0]


def test_gatt_link_unreachable_exhausts_retries(monkeypatch) -> None:
    """一直 Unreachable：重试 CONNECT_UNREACHABLE_RETRIES 次后抛中文 BluFiError（带重试次数与原始报错）。"""
    calls = _install_fake_bleak(monkeypatch, [FakeBleakError("Could not get GATT services: Unreachable")])
    with pytest.raises(BluFiError) as exc:
        asyncio.run(BleakGattLink().connect("38:44:BE:C1:A6:4E", timeout_s=10))
    assert len(calls) == 1 + CONNECT_UNREACHABLE_RETRIES == 3
    message = str(exc.value)
    assert "连接不上" in message and "已自动重试 2 次" in message and "Could not get GATT services" in message


def test_gatt_link_not_found_is_not_retried(monkeypatch) -> None:
    """广播没扫到（地址错 / 设备没在广播）：不重试，直接报「没有扫到设备」。"""
    calls = _install_fake_bleak(
        monkeypatch, [BleakDeviceNotFoundError("Device with address AA:BB:CC:DD:EE:FF was not found.")]
    )
    with pytest.raises(BluFiError) as exc:
        asyncio.run(BleakGattLink().connect("AA:BB:CC:DD:EE:FF", timeout_s=5))
    assert len(calls) == 1
    assert "没有扫到设备 AA:BB:CC:DD:EE:FF" in str(exc.value) and "5 秒内" in str(exc.value)


def test_gatt_link_timeout_becomes_blufi_error(monkeypatch) -> None:
    """bleak 内部超时不再以一句空文案外泄。"""
    _install_fake_bleak(monkeypatch, [asyncio.TimeoutError()])
    with pytest.raises(BluFiError) as exc:
        asyncio.run(BleakGattLink().connect("AA:BB:CC:DD:EE:FF", timeout_s=3))
    assert "连接超时" in str(exc.value) and "3 秒内" in str(exc.value)


def test_provision_wifi_link_native_error_becomes_failure() -> None:
    """连上之后链路抛 bleak 原生异常（中途断链 / 特征值不可用）：只算本次配网失败，不向外抛。"""
    device = FakeBlufiDevice()

    class DroppingLink(FakeGattLink):
        async def write(self, data: bytes) -> None:
            raise FakeBleakError("Characteristic 0000ff01-x was not found!")

    link = DroppingLink(device)
    result = provision_wifi(
        "TestWiFi-5G", "p@ss1234", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
        link_factory=lambda: link, connect_timeout_s=5, negotiate_timeout_s=5, status_timeout_s=5,
    )
    assert result["ok"] is False
    assert "蓝牙链路异常" in result["message"] and "was not found" in result["message"]
    assert link.address == ""  # 失败也会话收尾断链，不给下一次重测留残留连接


# ---------------------------------------------------------------------------
# 流程接入：编译校验 + 执行器分发
# ---------------------------------------------------------------------------


def v1_script(actions: list[dict], *, timeout_ms: int = 30000) -> dict:
    """单个测试项的 v1 流程（ble_provision 不依赖通讯项，协议用内置 simulator 占位）。"""
    return {
        "schema_version": 1,
        "name": "蓝牙配网测试流程",
        "product_model": "DBG-BLUFI",
        "variables": {},
        "steps": [{
            "id": "net", "name": "给设备配网", "protocol": "simulator", "timeout_ms": timeout_ms,
            "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


def provision_action(**overrides) -> dict:
    """一条合法的蓝牙配网动作；覆盖值传 None 表示删除该字段。"""
    action = {
        "type": "ble_provision",
        "ssid": "${wifi_ssid}",
        "password": "${wifi_pwd}",
        "device_name": "",
        "device_address": "",
        "save_as": "ble_result",
        "options": {"wifi_list": False, "status_timeout_ms": 20000},
    }
    for key, value in overrides.items():
        if value is None:
            action.pop(key, None)
        else:
            action[key] = value
    return {key: value for key, value in action.items() if value != "" or key in {"ssid", "device_name", "device_address"}}


def test_compile_ble_provision_action() -> None:
    """合法动作编译通过，字段原样保留。"""
    script = compile_script(v1_script([provision_action()]))
    action = script["steps"][0]["actions"][0]
    assert action["type"] == "ble_provision"
    assert action["ssid"] == "${wifi_ssid}" and action["save_as"] == "ble_result"
    assert action["options"]["status_timeout_ms"] == 20000


@pytest.mark.parametrize(
    "mutate, expect",
    [
        ({"ssid": ""}, "ssid 不能为空"),
        ({"ssid": None}, "ssid 不能为空"),
        ({"ssid": "OK", "save_as": "1bad"}, "save_as 不是合法变量名"),
        ({"ssid": "OK", "device_address": 123}, "device_address 必须是文本"),
        ({"ssid": "OK", "options": []}, "options 必须是 JSON 对象"),
        ({"ssid": "OK", "options": {"wifi_list": "yes"}}, "wifi_list 必须是布尔值"),
        ({"ssid": "OK", "options": {"scan_timeout_ms": 0}}, "scan_timeout_ms"),
    ],
)
def test_compile_ble_provision_rejects_bad_fields(mutate: dict, expect: str) -> None:
    """非法字段给出可定位的中文错误。"""
    with pytest.raises(ScriptValidationError) as exc:
        compile_script(v1_script([provision_action(**mutate)]))
    assert any(expect in error for error in exc.value.errors), exc.value.errors


def test_executor_runs_ble_provision(tmp_path, monkeypatch) -> None:
    """执行器分发：渲染模板 → 调 provision_wifi → 结果进 last_response 与 save_as 变量。"""
    database = Database(tmp_path / "blufi-executor.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)
    seen: dict = {}

    def fake_provision(ssid, password, **kwargs):
        seen.update({"ssid": ssid, "password": password, **kwargs})
        seen["progress_callable"] = kwargs.get("on_progress")
        return {"ok": True, "message": "配网成功", "sta_conn": 0, "sta_conn_text": "连接成功并获取 IP"}

    monkeypatch.setattr(executor_module, "provision_wifi", fake_provision)
    step = {"id": "net", "timeout_ms": 30000, "actions": [provision_action()]}
    context = {"run_id": "r1", "wifi_ssid": "HotSpot-5G", "wifi_pwd": "12345678"}
    last_value, _, _ = ex._execute_actions(step, context, {})
    assert last_value == "配网成功"
    assert context["last_response"]["ok"] is True
    assert context["ble_result"]["sta_conn"] == 0
    # 模板已渲染、分阶段超时按默认值传入、进度回调就位
    assert seen["ssid"] == "HotSpot-5G" and seen["password"] == "12345678"
    assert seen["device_name"] == "" and seen["wifi_list"] is False
    assert seen["scan_timeout_s"] == 10.0 and seen["status_timeout_s"] == 20.0
    assert callable(seen["progress_callable"])


def test_executor_provision_failure_becomes_step_failure(tmp_path, monkeypatch) -> None:
    """配网失败（BluFiError）转 StepFailure，消息带中文原因。"""
    from testsystem.executor import StepFailure

    database = Database(tmp_path / "blufi-executor-fail.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)

    def fake_provision(ssid, password, **kwargs):
        raise BluFiError("配网失败：未找到 AP（WIFI_REASON_NO_AP_FOUND，错误码 201）", 201)

    monkeypatch.setattr(executor_module, "provision_wifi", fake_provision)
    step = {"id": "net", "timeout_ms": 30000, "actions": [provision_action(ssid="Fixed-SSID")]}
    with pytest.raises(StepFailure) as exc:
        ex._execute_actions(step, {"run_id": "r1"}, {})
    assert "蓝牙配网失败" in str(exc.value) and "未找到 AP" in str(exc.value)
    assert exc.value.actual == {"ssid": "Fixed-SSID"}


def test_executor_provision_native_exception_becomes_step_failure(tmp_path, monkeypatch) -> None:
    """蓝牙链路的原生异常（不是 BluFiError）同样只判本项失败，不再落到整场运行的「测试执行异常」。"""
    from testsystem.executor import StepFailure

    database = Database(tmp_path / "blufi-executor-native.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)

    def fake_provision(ssid, password, **kwargs):
        raise RuntimeError("Could not get GATT services: Unreachable")

    monkeypatch.setattr(executor_module, "provision_wifi", fake_provision)
    step = {"id": "net", "timeout_ms": 30000, "actions": [provision_action(ssid="Fixed-SSID")]}
    with pytest.raises(StepFailure) as exc:
        ex._execute_actions(step, {"run_id": "r1"}, {})
    assert "蓝牙配网失败" in str(exc.value) and "Unreachable" in str(exc.value)
    assert exc.value.actual == {"ssid": "Fixed-SSID"}


def test_executor_provision_budget_includes_unreachable_retries(tmp_path, monkeypatch) -> None:
    """总预算 = 单次扫描 + max_attempts ×（含不可达重试的连接预算 + 协商 + 状态）+ 会话间退避，并封顶剩余时限。"""
    from testsystem.blufi import PROVISION_MAX_ATTEMPTS, SESSION_RETRY_DELAY_S

    database = Database(tmp_path / "blufi-executor-budget.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)
    seen: dict = {}

    def capture(request, on_progress, timeout_ms):
        seen["timeout_ms"] = timeout_ms
        return {"ok": True, "message": "配网成功"}

    monkeypatch.setattr(ex, "_run_provision_with_timeout", capture)
    monkeypatch.setattr(executor_module, "SESSION_RETRY_DELAY_S", SESSION_RETRY_DELAY_S)
    single_session_ms = (1000 * (1 + CONNECT_UNREACHABLE_RETRIES)
                         + int(executor_module.CONNECT_UNREACHABLE_RETRY_DELAY_S * 1000) * CONNECT_UNREACHABLE_RETRIES
                         + 10000 + 45000)
    step = {"id": "net", "timeout_ms": 600000, "actions": [provision_action(options={"connect_timeout_ms": 1000})]}
    ex._execute_actions(step, {"run_id": "r1"}, {})
    expected_default = (
        10000
        + PROVISION_MAX_ATTEMPTS * single_session_ms
        + (PROVISION_MAX_ATTEMPTS - 1) * int(SESSION_RETRY_DELAY_S * 1000)
    )
    assert seen["timeout_ms"] == expected_default

    # max_attempts=1 退化为单次完整会话预算（连接 1s×3 次 + 2 次间隔 2s）
    single_step = {"id": "net", "timeout_ms": 600000, "actions": [
        provision_action(options={"connect_timeout_ms": 1000, "max_attempts": 1})
    ]}
    ex._execute_actions(single_step, {"run_id": "r1"}, {})
    assert seen["timeout_ms"] == 10000 + 1000 * 3 + 2 * 2000 + 10000 + 45000
    ex._execute_ble_provision(step["actions"][0], step, {"run_id": "r1"}, budget_ms=50000)
    assert seen["timeout_ms"] == 50000


def test_run_continues_after_ble_link_native_exception(tmp_path, monkeypatch) -> None:
    """整场运行：配网项因蓝牙链路原生异常失败（on_fail=continue）后，后续测试项照常执行，运行不带执行异常。"""
    compiled = compile_script({
        "schema_version": 1,
        "name": "蓝牙链路异常后继续测试",
        "product_model": "DBG-BLUFI",
        "variables": {},
        "steps": [
            {"id": "net", "name": "给设备配网", "protocol": "simulator", "timeout_ms": 30000,
             "retries": 0, "on_fail": "continue", "actions": [provision_action()]},
            {"id": "after", "name": "后续测试项", "protocol": "simulator", "timeout_ms": 30000,
             "retries": 0, "on_fail": "stop",
             "actions": [{"type": "assert", "actual": "PASS", "operator": "equals", "expected": "PASS"}]},
        ],
    })
    database = Database(tmp_path / "blufi-run-continue.db")
    database.initialize()
    run_id, sn = new_id("run"), "BLUFIRUN0001"
    now = utc_now()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO scripts(id, name, product_model, version, enabled, definition_json, step_count, "
            "created_at, updated_at) VALUES (77, ?, ?, 1, 1, ?, 2, ?, ?)",
            (compiled["name"], compiled["product_model"], json_dumps(compiled), now, now),
        )
        connection.execute(
            "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
            (sn, compiled["product_model"], now),
        )
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, ask_on_fail, started_at) "
            "VALUES (?, ?, ?, 77, 1, ?, 'ST-BLE', 'tester', 'RUNNING', 0, 0, ?)",
            (run_id, sn, compiled["product_model"], json_dumps(compiled), now),
        )
        # 与开始测试的接口一致：步骤式流程在创建运行时预建 PENDING 测试项行
        for sequence, step in enumerate(compiled["steps"]):
            connection.execute(
                "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'PENDING')",
                (run_id, step["id"], step["id"], step["id"], step["name"], sequence),
            )

    def fake_provision(ssid, password, **kwargs):
        raise RuntimeError("Could not get GATT services: Unreachable")

    monkeypatch.setattr(executor_module, "provision_wifi", fake_provision)
    executor_module.TestExecutor(database)._run_safely(run_id)

    run = database.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    items = {row["item_id"]: row for row in database.all(
        "SELECT item_id, status, message FROM test_items WHERE run_id = ?", (run_id,))}
    assert items["net"]["status"] == "FAIL"
    assert "蓝牙配网失败" in items["net"]["message"] and "Unreachable" in items["net"]["message"]
    assert items["after"]["status"] == "PASS"  # 后续项照常执行
    assert run["status"] == "FAIL" and not run["error"]  # 本项失败判 FAIL，但不是「测试执行异常」收场


def test_executor_provision_hard_timeout(tmp_path, monkeypatch) -> None:
    """BLE 卡死：总超时（各阶段之和 + 不可达重试余量，封顶测试项剩余时限）到点即判失败，不等卡住的适配器。"""
    import time as time_module

    database = Database(tmp_path / "blufi-executor-hang.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)

    def hanging_provision(ssid, password, **kwargs):
        time_module.sleep(5)
        return {"ok": True, "message": "不该到达"}

    monkeypatch.setattr(executor_module, "provision_wifi", hanging_provision)
    # 重试间隔按 0 计：总预算 = 扫描 0.25 + 连接 0.25×3 + 协商 0.25 + 状态 0.25 = 1.5 秒
    monkeypatch.setattr(executor_module, "CONNECT_UNREACHABLE_RETRY_DELAY_S", 0.0)
    action = provision_action(options={"scan_timeout_ms": 250, "connect_timeout_ms": 250,
                                       "negotiate_timeout_ms": 250, "status_timeout_ms": 250,
                                       "max_attempts": 1})
    step = {"id": "net", "timeout_ms": 60000, "actions": [action]}
    started = time.monotonic()
    with pytest.raises(Exception) as exc:
        ex._execute_ble_provision(action, step, {"run_id": "r1"}, budget_ms=60000)
    assert "蓝牙配网失败" in str(exc.value) and "1500 ms" in str(exc.value)
    elapsed = time.monotonic() - started
    assert 1.5 <= elapsed < 2.5  # 1.5 秒总预算到点即返回，不等 5 秒的假任务跑完


def test_executor_ble_provision_skips_real_radio_on_carvera_simulator(tmp_path, monkeypatch) -> None:
    """carvera 仿真通讯下 ble_provision 直接模拟成功，不调用真实蓝牙扫描/配网函数（真机通讯仍走原路径）。"""
    import json

    database = Database(tmp_path / "blufi-sim-guard.db")
    database.initialize()
    row = database.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    cfg = json.loads(row["config_json"])
    cfg["transport"] = "simulator"
    database.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json.dumps(cfg),))

    def forbidden(*args, **kwargs):
        raise AssertionError("仿真通讯不应调用真实蓝牙配网")

    monkeypatch.setattr(executor_module, "provision_wifi", forbidden)
    ex = executor_module.TestExecutor(database)
    action = {
        "type": "ble_provision", "ssid": "MakerA_Test", "password": "12345678",
        "device_name": "Makera_A1SATC_0100019", "save_as": "bt",
    }
    step = {"id": "mk4_bt_config", "protocol": "carvera", "comm": "carvera", "actions": [action]}
    result = ex._execute_ble_provision(action, step, {"run_id": "r-sim", "device_name": ""}, budget_ms=60000)
    assert result["ok"] is True and result["simulated"] is True
    assert result["sta_conn"] == 0 and result["device"]["name"] == "MK_Makera_A1SATC_0100019"

    # 真机 usb 通讯仍会走原配网函数（由它报错说明确实进入了真实路径）
    cfg["transport"] = "usb"
    database.execute("UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'", (json.dumps(cfg),))
    monkeypatch.setattr(executor_module, "provision_wifi",
                        lambda *a, **kw: {"ok": True, "message": "real-called", "sta_conn": 0, "device": {"name": "X"}})
    real_result = ex._execute_ble_provision(action, step, {"run_id": "r-usb"}, budget_ms=60000)
    assert real_result["message"] == "real-called" and not real_result.get("simulated")


# ---------------------------------------------------------------------------
# 通讯项「蓝牙 BLE」：底层报错中文化（与配网共用同一套说法）
# ---------------------------------------------------------------------------


def test_bluetooth_protocol_errors_are_translated(monkeypatch) -> None:
    """「测试连接」遇到底层报错：给中文排查方向，不再是纯英文的 bleak 原文或空文案。"""
    import sys
    from types import SimpleNamespace

    from testsystem.protocols import BluetoothProtocol, ProtocolError

    outcomes: list[BaseException] = []

    class FakeClient:
        def __init__(self, address, timeout=5.0):
            self.is_connected = False

        async def __aenter__(self):
            if outcomes:
                raise outcomes[0]
            self.is_connected = True
            return self

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setitem(sys.modules, "bleak", SimpleNamespace(BleakClient=FakeClient))
    protocol = BluetoothProtocol({"address": "38:44:BE:C1:A6:4E", "timeout_ms": 5000})

    outcomes[:] = [FakeBleakError("Could not get GATT services: Unreachable")]
    with pytest.raises(ProtocolError) as exc:
        protocol.test_connection()
    assert str(exc.value).startswith("BLE 通讯失败：")
    assert "已扫到设备 38:44:BE:C1:A6:4E" in str(exc.value) and "连接不上" in str(exc.value)

    outcomes[:] = [BleakDeviceNotFoundError("Device with address 38:44:BE:C1:A6:4E was not found.")]
    with pytest.raises(ProtocolError) as exc:
        protocol.test_connection()
    assert "没有扫到设备" in str(exc.value) and "5 秒内" in str(exc.value)

    outcomes[:] = [asyncio.TimeoutError()]
    with pytest.raises(ProtocolError) as exc:
        protocol.receive(timeout_ms=3000)  # 超时文字按这次连接实际用的时限
    assert "连接超时" in str(exc.value) and "3 秒内" in str(exc.value)

    outcomes[:] = []  # 连得上时行为不变
    assert protocol.test_connection() == {"ok": True, "message": "BLE GATT 连接成功"}



# ---------------------------------------------------------------------------
# 加固回归：断链自动整会话重连、半开会话清理、写超时、外部取消与锁释放
# ---------------------------------------------------------------------------


class CountingFakeLink(FakeGattLink):
    def __init__(self, device: FakeBlufiDevice) -> None:
        super().__init__(device)
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        await super().close()


def test_provision_open_notify_failure_closes_link_and_reconnects(monkeypatch) -> None:
    """订阅通知阶段断链（open 未完成）：finally 也必须关掉半开连接，下次重试换全新链路成功。"""
    from testsystem import blufi as blufi_module

    monkeypatch.setattr(blufi_module, "SESSION_RETRY_DELAY_S", 0)
    device = FakeBlufiDevice()
    created: list[CountingFakeLink] = []

    class NotifyFailOnceLink(CountingFakeLink):
        async def start_notify(self, callback) -> None:
            raise FakeBleakError("Could not start notify on 0000ff02: Unreachable")

    def factory() -> CountingFakeLink:
        link = CountingFakeLink(device) if len(created) else NotifyFailOnceLink(device)
        created.append(link)
        return link

    result = provision_wifi(
        "TestWiFi-5G", "p@ss1234", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
        link_factory=factory, connect_timeout_s=2, negotiate_timeout_s=3, status_timeout_s=5,
        max_attempts=2, pre_connect_settle_s=0,
    )
    assert result["ok"] is True and result["attempts"] == 2
    assert len(created) == 2 and created[0].close_calls >= 1 and created[0].address == ""


def test_provision_mid_negotiation_disconnect_auto_reconnects(monkeypatch) -> None:
    """复现现场 WinError -2147023673（断链取消写入）→ 自动断开清理、隔时整会话重连成功。"""
    from testsystem import blufi as blufi_module

    monkeypatch.setattr(blufi_module, "SESSION_RETRY_DELAY_S", 0)
    device = FakeBlufiDevice()
    first_link: list[CountingFakeLink] = []

    class DhDropLink(CountingFakeLink):
        def __init__(self, dev: FakeBlufiDevice) -> None:
            super().__init__(dev)
            self.writes = 0

        async def write(self, data: bytes) -> None:
            self.writes += 1
            if self.writes >= 2:
                raise OSError(-2147023673, "操作已被用户取消。")
            await super().write(data)

    def factory() -> CountingFakeLink:
        if not first_link:
            link: CountingFakeLink = DhDropLink(device)
            first_link.append(link)
            return link
        link = CountingFakeLink(device)
        created.append(link)
        return link

    created: list[CountingFakeLink] = []
    result = provision_wifi(
        "TestWiFi-5G", "p@ss1234", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
        link_factory=factory, connect_timeout_s=2, negotiate_timeout_s=3, status_timeout_s=5,
        max_attempts=3, pre_connect_settle_s=0,
    )
    assert result["ok"] is True and result["attempts"] == 2, result
    assert first_link[0].close_calls >= 1 and first_link[0].address == ""
    assert created[0].close_calls >= 1  # 成功后 close 会话收尾也执行


def test_provision_business_error_code_not_retried(monkeypatch) -> None:
    """设备明确回报业务错误码（如未找到 AP 201）不触发整会话重试，且保留 error_code。"""
    from testsystem import blufi as blufi_module

    monkeypatch.setattr(blufi_module, "SESSION_RETRY_DELAY_S", 0)
    device = FakeBlufiDevice(connect_error=201)
    created: list[CountingFakeLink] = []

    def factory() -> CountingFakeLink:
        link = CountingFakeLink(device)
        created.append(link)
        return link

    result = provision_wifi(
        "TestWiFi-5G", "wrong-password", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
        link_factory=factory, connect_timeout_s=2, negotiate_timeout_s=3, status_timeout_s=1,
        max_attempts=3, pre_connect_settle_s=0,
    )
    assert result["ok"] is False and result["error_code"] == 201
    assert result["attempts"] == 1 and len(created) == 1


def test_provision_blufi_error_written_to_log(caplog, monkeypatch) -> None:
    """BluFiError（含 Unreachable）失败也要写进 testsystem.log，不能只弹窗不留痕。"""
    import logging

    class UnreachableLink(FakeGattLink):
        async def connect(self, address: str, timeout_s: float = 10.0) -> dict:
            raise BluFiError(f"蓝牙已扫到设备 {address} 的广播，但连接不上。原始：Could not get GATT services: Unreachable")

    with caplog.at_level(logging.WARNING, logger="testsystem.blufi"):
        result = provision_wifi(
            "TestWiFi", "pwd", device_address="AA:BB:CC:DD:EE:FF",
            link_factory=lambda: UnreachableLink(FakeBlufiDevice()), max_attempts=1, pre_connect_settle_s=0,
        )
    assert result["ok"] is False
    assert any("蓝牙配网失败" in record.getMessage() and "Unreachable" in record.getMessage() for record in caplog.records)


def test_gatt_link_fresh_client_and_dispose_fallback(monkeypatch) -> None:
    """连接重试不复用脏 client；disconnect 内部异常时兜底关闭底层 WinRT session/requester。"""
    from types import SimpleNamespace
    from testsystem import blufi as blufi_module

    instances: list = []

    class FlakyClient:
        def __init__(self, address, timeout=10.0, **kwargs):
            self.address = address
            self.timeout = timeout
            self.is_connected = False
            self.mtu_size = 23
            self.disconnect_calls = 0
            self.session_closed = False
            self.requester_closed = False
            self._backend = SimpleNamespace(
                _session=SimpleNamespace(close=self._close_session),
                _requester=SimpleNamespace(close=self._close_requester),
            )
            instances.append(self)

        def _close_session(self):
            self.session_closed = True

        def _close_requester(self):
            self.requester_closed = True

        async def connect(self):
            if len(instances) == 1:
                raise FakeBleakError("Could not get GATT services: Unreachable")
            self.is_connected = True

        async def disconnect(self):
            self.disconnect_calls += 1
            if len(instances) == 1 and self.disconnect_calls == 1:
                # 模拟 bleak WinRT 在 connect 半途失败时 assert self.services 触发 AssertionError
                raise AssertionError("no services")

    monkeypatch.setattr(blufi_module, "_import_bleak", lambda: SimpleNamespace(BleakClient=FlakyClient))
    monkeypatch.setattr(blufi_module, "CONNECT_UNREACHABLE_RETRY_DELAY_S", 0)
    info = asyncio.run(BleakGattLink().connect("AA:BB:CC:DD:EE:FF", timeout_s=5))
    assert info["mtu"] == DEFAULT_MTU_TEST
    assert len(instances) == 2 and instances[0] is not instances[1]
    assert instances[0].disconnect_calls >= 1 and instances[0].session_closed and instances[0].requester_closed


DEFAULT_MTU_TEST = 23


def test_gatt_link_write_drop_no_fallback_and_timeout() -> None:
    """断链写入不盲目降级无响应写（不掩盖原始错误）；卡死写入受 write_timeout_s 约束。"""
    import time as time_module

    class WriteClient:
        def __init__(self, mode: str):
            self.mode = mode
            self.is_connected = True
            self.calls: list[bool] = []

        async def write_gatt_char(self, uuid, data, response=True):
            self.calls.append(response)
            if self.mode == "drop":
                raise FakeBleakError("Not connected")
            if self.mode == "hang":
                await asyncio.sleep(60)

    drop_client = WriteClient("drop")
    link = BleakGattLink(write_timeout_s=0.5)
    link._client = drop_client
    with pytest.raises(BluFiError) as exc:
        asyncio.run(link.write(b"\x01\x02"))
    assert len(drop_client.calls) == 1  # 不做第二次无响应写
    assert "Not connected" in str(exc.value) and "连接已断开" in str(exc.value)
    from testsystem.blufi import is_transient_session_error
    assert is_transient_session_error(exc.value) is True

    hang_client = WriteClient("hang")
    link._client = hang_client
    started = time_module.monotonic()
    with pytest.raises(BluFiError) as exc:
        asyncio.run(link.write(b"\x01"))
    assert time_module.monotonic() - started < 2.0 and "写入超时" in str(exc.value)
    assert is_transient_session_error(exc.value) is True


def test_provision_cancel_event_aborts_hung_stage_and_releases_lock(monkeypatch) -> None:
    """外部 cancel_event 置位：正在卡死的阶段立即被取消、连接关闭、进程互斥锁释放可供下一次调用。"""
    import threading
    import time as time_module

    class HungLink(CountingFakeLink):
        async def write(self, data: bytes) -> None:
            await asyncio.sleep(60)

    device = FakeBlufiDevice()
    hung = HungLink(device)
    cancel_event = threading.Event()
    timer = threading.Timer(0.4, cancel_event.set)
    started = time_module.monotonic()
    timer.start()
    try:
        result = provision_wifi(
            "TestWiFi", "pwd", device_address="AA:BB:CC:DD:EE:FF", key_size=512,
            link_factory=lambda: hung, max_attempts=3, budget_s=30, pre_connect_settle_s=0,
            cancel_event=cancel_event, negotiate_timeout_s=20,
        )
    finally:
        timer.cancel()
    elapsed = time_module.monotonic() - started
    assert result["ok"] is False and ("取消" in result["message"] or "超时" in result["message"])
    assert elapsed < 5.0 and hung.close_calls >= 1 and hung.address == ""

    # 互斥锁已释放：紧接着的新一次配网可立即正常执行并成功
    assert run_provision(FakeBlufiDevice())["ok"] is True


def test_executor_hard_timeout_sets_cancel_event(tmp_path, monkeypatch) -> None:
    """执行器外层硬超时到点会置位 cancel_event，让后台配网线程尽快退出并释放蓝牙。"""
    import threading
    import time as time_module

    database = Database(tmp_path / "blufi-executor-cancel.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)
    observed: dict = {"cancelled": False, "budget_s": None}

    def slow_fake(ssid, password, **kwargs):
        ev = kwargs["cancel_event"]
        observed["budget_s"] = kwargs["budget_s"]
        for _ in range(100):
            if ev.is_set():
                observed["cancelled"] = True
                return {"ok": False, "message": "蓝牙配网已取消"}
            time_module.sleep(0.02)
        return {"ok": False, "message": "超时前未收到取消信号"}

    monkeypatch.setattr(executor_module, "provision_wifi", slow_fake)
    request = {
        "ssid": "s", "password": "p", "device_name": "", "device_address": "AA:BB:CC:DD:EE:FF",
        "scan_timeout_s": 1.0, "connect_timeout_s": 1.0, "negotiate_timeout_s": 1.0,
        "status_timeout_s": 1.0, "wifi_list": False, "max_attempts": 3,
    }
    started = time_module.monotonic()
    with pytest.raises(TimeoutError) as exc:
        ex._run_provision_with_timeout(request, None, 600)
    elapsed = time_module.monotonic() - started
    assert "已通知后台断开蓝牙连接" in str(exc.value)
    assert observed["cancelled"] is True and observed["budget_s"] is not None and observed["budget_s"] < 0.6
    assert elapsed < 2.0
