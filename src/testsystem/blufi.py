"""蓝牙配网（BluFi）客户端 —— 按《Carvera-Controller 通讯规约设计》第 4 章实现。

Makera Z1 通过蓝牙配网：ESP32 端基于 ESP-IDF BLUFI 协议（定制版，固定盐值异或 + MD5
派生 AES 密钥），上位机侧本模块按规约自行实现协议栈（帧编解码、CRC16 校验、
AES-128-CFB 加密、DH 安全协商、分片重组），传输层用仓库已有的 bleak（hardware 依赖组）。

对外三类可直接调用的接口（流程里的 ble_provision 动作底层就是 provision_wifi）：
- ``scan_devices()``：BLE 扫描并按规约 4.4 过滤 Makera 配网设备（前缀 MK_/MAKERA_Z1_/Makera*）
- ``provision_wifi()``：一步完成配网（扫描→连接→安全协商→下发 SSID/密码→触发连接→轮询状态）
- ``BluFiSession``：分步接口，供需要中间检查的调用方逐段执行
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import struct
import sys
import threading
import time
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 规约常量（4.1 / 4.2.3）
# ---------------------------------------------------------------------------

# 4.1 蓝牙 GATT 服务定义
BLUFI_SERVICE_UUID = "0000ffff-0000-1000-8000-00805f9b34fb"
BLUFI_WRITE_CHAR_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"  # 写特征值：上位机 → ESP32
BLUFI_NOTIFY_CHAR_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"  # 通知特征值：ESP32 → 上位机

# 4.4.2 蓝牙设备过滤：
# - Z1/A1S v0.0.13 固件广播名 = "MK_" + 名称（blob 扫串 + 真机 Windows 蓝牙列表核实）：
#   名称优先取 config wifi.machine_name（产线写成 Makera_A1SATC_xxxxxx 这类机器名，
#   即 Windows 列表里的 MK_Makera_A1SATC_xxxxxx），未配置时回退默认名 Makera_XX_XXXX；
# - 旧固件直接广播 MAKERA_Z1_ 前缀名。前缀匹配统一不区分大小写。
DEVICE_NAME_PREFIXES = ("MAKERA_Z1_", "MK_", "Makera")

PKG_CTRL = 0x00  # Type 低两位 00：控制包
PKG_DATA = 0x01  # Type 低两位 01：数据包

# CTRL 包子类型
CTRL_ACK = 0x00
CTRL_SET_SEC_MODE = 0x01
CTRL_SET_OP_MODE = 0x02
CTRL_CONNECT_WIFI = 0x03
CTRL_DISCONNECT_WIFI = 0x04
CTRL_GET_WIFI_STATUS = 0x05
CTRL_GET_VERSION = 0x07
CTRL_CLOSE_CONNECTION = 0x08
CTRL_GET_WIFI_LIST = 0x09

# DATA 包子类型
DATA_NEG = 0x00
DATA_STA_WIFI_BSSID = 0x01
DATA_STA_WIFI_SSID = 0x02
DATA_STA_WIFI_PASSWORD = 0x03
DATA_WIFI_CONNECTION_STATE = 0x0F
DATA_VERSION = 0x10
DATA_WIFI_LIST = 0x11
DATA_ERROR = 0x12

# 安全协商 NEG 数据里的两个阶段标记（4.3.2）
NEG_SECURITY_SET_TOTAL_LENGTH = 0x00
NEG_SECURITY_SET_ALL_DATA = 0x01

# WiFi 工作模式（OP_MODE）
OP_MODE_NULL = 0x00
OP_MODE_STA = 0x01
OP_MODE_SOFTAP = 0x02
OP_MODE_STASOFTAP = 0x03

# STA 连接状态（STA_CONN）
STA_CONN_TEXTS = {
    0x00: ("SUCCESS", "连接成功并获取 IP"),
    0x01: ("FAIL", "连接失败"),
    0x02: ("CONNECTING", "正在连接中"),
    0x03: ("NO_IP", "已连接但未获取 IP"),
}
STA_CONN_SUCCESS = 0x00
STA_CONN_FAIL = 0x01
STA_CONN_CONNECTING = 0x02
STA_CONN_NO_IP = 0x03

# 4.2.3（6）错误码 →（英文名，中文说明）；WiFi_REASON_* 表示连接失败的具体原因
ERROR_TEXTS = {
    0: ("ESP_BLUFI_SEQUENCE_ERROR", "序列号错误"),
    1: ("ESP_BLUFI_CHECKSUM_ERROR", "校验和错误"),
    2: ("ESP_BLUFI_DECRYPT_ERROR", "解密失败"),
    3: ("ESP_BLUFI_ENCRYPT_ERROR", "加密失败"),
    4: ("ESP_BLUFI_INIT_SECURITY_ERROR", "安全模块未初始化（安全未协商就尝试连 AP/收发 SSID/密码）"),
    5: ("ESP_BLUFI_DH_MALLOC_ERROR", "DH 参数内存分配失败"),
    6: ("ESP_BLUFI_DH_PARAM_ERROR", "DH 参数错误（格式/解析/长度错误）"),
    7: ("ESP_BLUFI_READ_PARAM_ERROR", "读取 DH 参数失败"),
    8: ("ESP_BLUFI_MAKE_PUBLIC_ERROR", "生成 DH 公钥失败"),
    9: ("ESP_BLUFI_DATA_FORMAT_ERROR", "数据格式错误（SSID/密码超长等）"),
    10: ("ESP_BLUFI_CALC_MD5_ERROR", "MD5 计算失败"),
    11: ("WIFI_SCAN_FAIL", "WiFi 扫描失败"),
    12: ("ESP_BLUFI_MSG_STATE_ERROR", "协议状态机错误"),
    15: ("WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT", "四次握手超时（密码错误等）"),
    201: ("WIFI_REASON_NO_AP_FOUND", "未找到 AP（SSID 错误/信号弱/AP 关闭等）"),
    204: ("WIFI_REASON_HANDSHAKE_TIMEOUT", "握手超时（密码错误或认证异常）"),
    205: ("WIFI_REASON_CONNECTION_FAIL", "连接失败"),
}

# 4.3.1 固定盐值（32 字节，hex）：ASCII "Z1_BLUFI_SALT_2025" + 14 字节固定值。
# 客户端固定盐值必须与设备端一致，共享密钥异或盐值后做 MD5 才能得到相同的 AES 密钥。
SECURITY_SALT = bytes(
    [
        0x5A, 0x31, 0x5F, 0x42, 0x4C, 0x55, 0x46, 0x49,
        0x5F, 0x53, 0x41, 0x4C, 0x54, 0x5F, 0x32, 0x30,
        0x32, 0x35, 0xAA, 0xB1, 0xA3, 0x06, 0x88, 0x45,
        0x36, 0x67, 0x90, 0x87, 0x21, 0x70, 0x11, 0x82,
    ]
)

# 帧头固定 4 字节：Type + FrameCtrl + Sequence + DataLength（规约 4.2）
FRAME_HEADER_LENGTH = 4
# GATT 单帧数据上限：bleak 未上报 MTU 时按最小 ATT_MTU（23）-3 取 20
DEFAULT_MTU = 23
# bleak 连接报「设备不可达」（广播扫得到、但建链或 GATT 服务发现失败）时的自动重试：这类失败多为瞬时
# （上一条连接刚断、设备正被别的中心设备连着、信号临界），隔几秒再连往往就成功。
CONNECT_UNREACHABLE_RETRIES = 2
CONNECT_UNREACHABLE_RETRY_DELAY_S = 2.0
# 单次 GATT 写 / 订阅通知的兜底超时：没有上限时一次 WinRT 写入卡死会拖住整个配网线程
BLE_WRITE_TIMEOUT_S = 8.0
BLE_NOTIFY_TIMEOUT_S = 12.0
# 完整会话（连接→协商→下发）在链路波动（连上后断链、协商超时、Unreachable 耗尽）时的自动重连次数上限
PROVISION_MAX_ATTEMPTS = 3
SESSION_RETRY_DELAY_S = 3.0
# 前一次扫描刚结束时蓝牙射频可能还没完全退出扫描态，稍作停顿再建链
PRE_CONNECT_SETTLE_S = 0.5

logger = logging.getLogger(__name__)
# 同一台电脑同一时刻只允许一路蓝牙配网占用适配器：避免前一路超时未退净时，后一路重测又去抢链路
_PROVISION_LOCK = threading.Lock()


class BluFiError(Exception):
    """蓝牙配网失败（中文 message；code 为设备错误码/原因码，可能为 None）。"""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def error_text(code: int) -> str:
    """设备错误码 → 中文说明（规约 4.2.3 错误码表）。"""
    name, text = ERROR_TEXTS.get(code, (f"0x{code:02X}", "未知错误码"))
    return f"{text}（{name}，错误码 {code}）"


# ---------------------------------------------------------------------------
# 帧层：CRC16 / AES-128-CFB / 编解码 / 分片（规约 4.2）
# ---------------------------------------------------------------------------


def _build_crc_table() -> list[int]:
    """查表法 CRC16 表（多项式 0x1021，MSB 先行；规约要求查表法减小单片机开销）。"""
    table = []
    for byte in range(256):
        value = byte << 8
        for _ in range(8):
            value = ((value << 1) ^ 0x1021) & 0xFFFF if value & 0x8000 else (value << 1) & 0xFFFF
        table.append(value)
    return table


_CRC_TABLE = _build_crc_table()


def blufi_crc16(data: bytes) -> int:
    """BluFi 帧校验值：与 ESP BLUFi/pyBluFi 完全一致（CCITT 查表，输出取反）。

    校验范围 = [Sequence, DataLength] 两字节 + 明文数据内容；线上低字节在前。
    """
    crc = 0xFFFF
    for byte in data:
        crc = _CRC_TABLE[(crc >> 8) ^ byte] ^ ((crc << 8) & 0xFFFF)
    return crc ^ 0xFFFF


_CFB_MODE: Any | None = None


def _get_cfb_mode() -> Any:
    """取 CFB 模式类：cryptography 48 起移入 decrepit（固件就是 CFB，必须沿用），旧版在 primitives。"""
    global _CFB_MODE
    if _CFB_MODE is None:
        try:
            from cryptography.hazmat.decrepit.ciphers import modes
        except ImportError:
            from cryptography.hazmat.primitives.ciphers import modes
        _CFB_MODE = modes.CFB
    return _CFB_MODE


def _cipher(key: bytes, iv: bytes) -> Any:
    """AES-128-CFB（8 位分段）加解密器；IV 首字节为帧序号，其余为 0。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
    except ImportError as exc:  # pragma: no cover - 硬件依赖组自带
        raise BluFiError("缺少 cryptography 库，请执行 uv sync --extra hardware") from exc
    return Cipher(algorithms.AES128(key), _get_cfb_mode()(iv))


def _frame_iv(seq: int) -> bytes:
    """帧加密 IV：16 字节，首字节 = Sequence（与 pyBluFi generateAESIV 一致）。"""
    return bytes([seq & 0xFF]) + b"\x00" * 15


def build_frame_ctrl(
    *, encrypted: bool = False, checksum: bool = False, direction: int = 0, require_ack: bool = False, frag: bool = False
) -> int:
    """组 Frame Control 字节：Bit0 加密 / Bit1 校验 / Bit2 方向 / Bit3 要 ACK / Bit4 分片。"""
    value = 0
    if encrypted:
        value |= 1 << 0
    if checksum:
        value |= 1 << 1
    if direction:
        value |= 1 << 2
    if require_ack:
        value |= 1 << 3
    if frag:
        value |= 1 << 4
    return value


def encode_frame(
    pkg_type: int,
    subtype: int,
    seq: int,
    payload: bytes = b"",
    *,
    encrypted: bool = False,
    checksum: bool = False,
    require_ack: bool = False,
    frag: bool = False,
    aes_key: bytes | None = None,
) -> bytes:
    """按规约 4.2 组一帧完整报文：[Type][FrameCtrl][Seq][DataLen][数据][校验 2B]。

    Type = (子类型 << 2) | 包类型；校验覆盖 Seq+DataLen+明文数据，低字节在前；
    加密在组校验之后（校验永远算明文），AES-128-CFB、IV 首字节为帧序号。
    """
    if len(payload) > 255:
        raise BluFiError(f"帧数据长度 {len(payload)} 超过 1 字节上限（应先分片）")
    type_value = ((subtype & 0x3F) << 2) | (pkg_type & 0x03)
    frame_ctrl = build_frame_ctrl(
        encrypted=encrypted, checksum=checksum, require_ack=require_ack, frag=frag
    )
    data_length = len(payload)
    header = bytes([type_value, frame_ctrl, seq & 0xFF, data_length])
    data = payload
    if encrypted and data_length:
        if not aes_key:
            raise BluFiError("帧需要加密但还没有 AES 密钥（先完成安全协商）")
        encryptor = _cipher(aes_key, _frame_iv(seq)).encryptor()
        data = encryptor.update(payload) + encryptor.finalize()
    checksum_bytes = b""
    if checksum:
        crc = blufi_crc16(bytes([seq & 0xFF, data_length]) + payload)
        checksum_bytes = struct.pack("<H", crc)
    return header + data + checksum_bytes


def parse_frame(raw: bytes | bytearray, aes_key: bytes | None = None) -> dict[str, Any]:
    """解析一帧设备应答并校验/解密；返回 pkg_type/subtype/seq/payload/frag。

    与 pyBluFi 解析顺序一致：先解密（AES-CFB，IV 首字节为序号）再校验明文 CRC；
    校验不通过抛 BluFiError（不吞错，调用方决定重试或失败）。
    """
    raw = bytes(raw)
    if len(raw) < FRAME_HEADER_LENGTH:
        raise BluFiError(f"应答帧长度不足（{len(raw)} 字节，帧头就要 4 字节）")
    type_value, frame_ctrl, seq, data_length = raw[0], raw[1], raw[2], raw[3]
    payload = raw[FRAME_HEADER_LENGTH : FRAME_HEADER_LENGTH + data_length]
    encrypted = bool(frame_ctrl & (1 << 0))
    checksum = bool(frame_ctrl & (1 << 1))
    frag = bool(frame_ctrl & (1 << 4))
    if encrypted and payload and aes_key:
        decryptor = _cipher(aes_key, _frame_iv(seq)).decryptor()
        payload = decryptor.update(payload) + decryptor.finalize()
    if checksum:
        if len(raw) < FRAME_HEADER_LENGTH + data_length + 2:
            raise BluFiError("应答帧声明了校验但校验字节缺失")
        wire_crc = struct.unpack("<H", raw[FRAME_HEADER_LENGTH + data_length : FRAME_HEADER_LENGTH + data_length + 2])[0]
        calc_crc = blufi_crc16(bytes([seq, data_length]) + payload)
        if wire_crc != calc_crc:
            raise BluFiError(
                f"应答帧 CRC16 校验失败（帧里 {wire_crc:#06x}，计算 {calc_crc:#06x}）"
            )
    return {
        "pkg_type": type_value & 0x03,
        "subtype": (type_value >> 2) & 0x3F,
        "seq": seq,
        "payload": payload,
        "frag": frag,
    }


def split_fragments(payload: bytes, *, mtu: int, checksum: bool) -> list[bytes]:
    """把超长负载切成若干分片数据（对齐 esp-idf 原版 blufi_prf.c 的分片语义）。

    原版设备端对**每个**分片帧都跳过数据区前 2 字节（首帧 = 总长 LE，中间帧 = 剩余
    长度占位），尾帧不带分片位、原样拼接，完成条件 = 累计 + 尾帧长 == 总长——
    《通讯规约》4.2.2 写的"中间分片仅含数据内容"与原版实现不符，真机按原版语义校验
    （规约示例的 DH 密钥包 ≈513B 也写明"需要分片"）。

    分片帧数据区 = 2 字节前缀 + 负载片，帧数据长 ≤255 且整帧 ≤MTU；单帧装得下就
    整包单帧发送（不带前缀，与原版一致）。
    """
    checksum_len = 2 if checksum else 0
    # BLE 写入一次最多 MTU-3 字节：整帧 = 4(帧头)+数据长+校验 ≤ MTU-3
    single_limit = min(255, max(20, mtu) - 7 - checksum_len)
    if len(payload) <= single_limit:
        return [payload] if payload else [b""]
    # 分片帧数据区还要多留 2 字节前缀（数据长 = 2+片）
    limit = min(253, max(20, mtu) - 9 - checksum_len)
    chunks: list[bytes] = []
    data = payload
    while data:
        take = min(limit, len(data))
        chunks.append(data[:take])
        data = data[take:]
    return chunks


def encode_fragments(
    pkg_type: int,
    subtype: int,
    payload: bytes,
    *,
    seq: Callable[[], int],
    encrypted: bool = False,
    checksum: bool = False,
    require_ack: bool = False,
    mtu: int = DEFAULT_MTU,
    aes_key: bytes | None = None,
) -> list[bytes]:
    """把一整包负载按 esp-idf 原版分片机制编成若干 BLE 帧；seq() 逐帧取序号。

    对齐原版 btc_blufi_send_encap：分片帧数据区 = [剩余长度 LE 2B] + 负载片
    （接收端跳过前 2 字节；首片的剩余长度就是整包总长），尾帧不带分片位、
    数据区 = 负载尾片原样；单帧装得下时整包单帧发送、不带前缀。
    """
    chunks = split_fragments(payload, mtu=mtu, checksum=checksum)
    multi = len(chunks) > 1
    total_length = len(payload)
    frames: list[bytes] = []
    sent = 0
    for index, chunk in enumerate(chunks):
        is_last = index == len(chunks) - 1
        data = chunk
        frag = False
        if multi and not is_last:
            # 分片帧：数据区前 2 字节 = 剩余长度（含本帧负载，LE），接收端跳过
            remaining = total_length - sent
            data = struct.pack("<H", remaining) + chunk
            frag = True
        frames.append(
            encode_frame(
                pkg_type,
                subtype,
                seq(),
                data,
                encrypted=encrypted,
                checksum=checksum,
                require_ack=require_ack,
                frag=frag,
                aes_key=aes_key,
            )
        )
        sent += len(chunk)
    return frames


# ---------------------------------------------------------------------------
# 安全协商：DH 密钥交换 + 盐值异或 + MD5 → AES-128 密钥（规约 4.3）
# ---------------------------------------------------------------------------

_DH_LOCK = threading.Lock()
_DH_PARAMS: dict[int, Any] = {}


def _dh_parameters(key_size: int) -> Any:
    """按密钥位宽生成（并按进程缓存）DH 参数：P 为 key_size 位素数，G=2（规约 4.3.2）。

    2048 位素数生成需要数秒，缓存在进程里，之后每次配网直接复用。
    """
    with _DH_LOCK:
        if key_size not in _DH_PARAMS:
            try:
                from cryptography.hazmat.primitives.asymmetric import dh
            except ImportError as exc:  # pragma: no cover - 硬件依赖组自带
                raise BluFiError("缺少 cryptography 库，请执行 uv sync --extra hardware") from exc
            _DH_PARAMS[key_size] = dh.generate_parameters(generator=2, key_size=key_size)
        return _DH_PARAMS[key_size]


def _int_to_bytes(value: int) -> bytes:
    """大整数 → 大端字节串（至少 1 字节）。"""
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


def derive_aes_key(shared_key: bytes) -> bytes:
    """共享密钥 → AES-128 密钥：逐字节异或固定盐值（模 32 循环）后做 MD5（规约 4.3.1）。"""
    salt = SECURITY_SALT
    xored = bytes(byte ^ salt[index % len(salt)] for index, byte in enumerate(shared_key))
    return hashlib.md5(xored).digest()


class DhKeyPair:
    """本端 DH 密钥对（规约 4.3.2 步骤 (1)：上位机生成 P/G/Y）。"""

    def __init__(self, key_size: int = 2048):
        try:
            from cryptography.hazmat.primitives.asymmetric import dh
        except ImportError as exc:  # pragma: no cover - 硬件依赖组自带
            raise BluFiError("缺少 cryptography 库，请执行 uv sync --extra hardware") from exc
        parameters = _dh_parameters(key_size)
        self._parameters = parameters
        self._private_key = parameters.generate_private_key()
        self.p = self._private_key.parameters().parameter_numbers().p
        self.g = self._private_key.parameters().parameter_numbers().g
        self.y = self._private_key.public_key().public_numbers().y

    @property
    def p_bytes(self) -> bytes:
        """DH 参数 P（大端）。"""
        return _int_to_bytes(self.p)

    @property
    def g_bytes(self) -> bytes:
        """DH 生成元 G（大端，通常 1 字节）。"""
        return _int_to_bytes(self.g)

    @property
    def y_bytes(self) -> bytes:
        """本端公钥 Y（大端）。"""
        return _int_to_bytes(self.y)

    def exchange(self, peer_y_bytes: bytes) -> bytes:
        """用设备公钥 Y 计算共享密钥（big-endian 整数）。"""
        from cryptography.hazmat.primitives.asymmetric import dh

        peer_numbers = dh.DHPublicNumbers(int.from_bytes(peer_y_bytes, "big"), self._private_key.parameters().parameter_numbers())
        peer_key = peer_numbers.public_key()
        return self._private_key.exchange(peer_key)


# ---------------------------------------------------------------------------
# 传输层：bleak 真实链路 + 可注入接口（测试用假链路替换）
# ---------------------------------------------------------------------------


def _import_bleak() -> Any:
    try:
        import bleak
    except ImportError as exc:  # pragma: no cover - 无硬件环境
        raise BluFiError("缺少 bleak，请执行 uv sync --extra hardware") from exc
    return bleak


def is_ble_not_found(exc: BaseException) -> bool:
    """bleak 是否报了「没扫到设备广播」（BleakDeviceNotFoundError；按报文识别，不依赖 bleak 版本）。"""
    text = str(exc).lower()
    return "device with address" in text and "was not found" in text


def is_ble_unreachable(exc: BaseException) -> bool:
    """bleak 是否报了「设备不可达」（Could not get GATT services: Unreachable）。"""
    return "unreachable" in str(exc).lower()


_BLE_LINK_DROP_MARKERS = (
    "not connected",
    "unreachable",
    "-2147023673",
    "操作已被用户取消",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "session closed",
)


def is_ble_link_dropped(exc: BaseException) -> bool:
    """是否为 BLE 链路已断开类错误（含 WinRT 断链时取消未完成写入的 WinError -2147023673）。"""
    if isinstance(exc, ConnectionError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _BLE_LINK_DROP_MARKERS)


def is_transient_session_error(exc: BaseException) -> bool:
    """判断配网失败是否属于「换一条新蓝牙会话重试有价值」的瞬态链路故障。

    沿 __cause__/__context__ 链找原始错误：带设备错误码（WiFi 密码错、未找到 AP、DH 参数错误等）
    的 BluFiError 属于确定性业务/协议结果，不重试；超时、链路断开、Unreachable、写帧断链等重试。
    """
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen and len(chain) < 10:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__

    for item in chain:
        code = getattr(item, "code", None)
        if isinstance(item, BluFiError) and code is not None:
            return False
    for item in chain:
        if isinstance(item, (asyncio.TimeoutError, TimeoutError)) or is_ble_link_dropped(item):
            return True
        text = str(item)
        if any(k in text for k in ("安全协商超时", "订阅蓝牙通知超时", "蓝牙写入超时", "连接已断开", "已取消或超时")):
            return True
    return False


def describe_ble_error(address: str, exc: BaseException, *, timeout_s: float | None = None, retries: int = 0) -> str:
    """把 bleak（Windows 蓝牙栈）连接阶段的原生英文异常翻成带排查方向的中文说明。

    bleak 的 connect 分两步：先扫广播，没扫到报 ``Device with address … was not found``（地址填错 /
    设备没在广播）；扫到了才建链并读 GATT 服务，这一步失败 Windows 回 ``Unreachable``——所以
    Unreachable 的含义是「地址对、设备在广播，但电脑此刻连不上它」，不是配置错。
    ``retries`` 为已经自动重试的次数；蓝牙配网与通讯项「蓝牙 BLE」共用这里的说法。
    """
    text = str(exc).strip() or type(exc).__name__
    wait = f"{timeout_s:.0f} 秒" if timeout_s else "限定时间"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return (
            f"蓝牙连接超时：{wait}内没有完成与设备 {address} 的连接（信号弱或设备无响应；"
            "把设备移近终端后重试，或调大超时时间）"
        )
    if is_ble_not_found(exc):
        return (
            f"蓝牙没有扫到设备 {address} 的广播（{wait}内）。确认机器已上电且在广播、地址填的是这台机器的"
            f"蓝牙 MAC、电脑蓝牙适配器已开启且在接收范围内"
        )
    if is_ble_unreachable(exc):
        retried = f"（已自动重试 {retries} 次）" if retries else ""
        return (
            f"蓝牙已扫到设备 {address} 的广播，但连接不上{retried}。常见原因：信号太弱（收得到广播、"
            "建不了链——把设备移近、别隔着金属罩）、设备正被手机 App 或另一台终端连着、设备刚重启或"
            "上一条连接刚断开、电脑蓝牙适配器异常；确认后等几秒重试，或把电脑蓝牙关开一次"
            f"（原始报错：{text}）"
        )
    if is_ble_link_dropped(exc):
        return (
            f"蓝牙连接设备 {address} 时连接被中断（{text}）——设备蓝牙可能刚断开上一条连接或被占用，"
            "稍后重新连接通常可恢复"
        )
    return f"蓝牙设备 {address} 连接/通讯失败：{text}。确认电脑蓝牙适配器正常、设备在接收范围内后重试"


class BleakGattLink:
    """真实 BLE GATT 链路（bleak）：连接、订阅 ff02 通知、写 ff01 特征值。"""

    def __init__(
        self,
        on_retry: Callable[[str], None] | None = None,
        *,
        write_timeout_s: float = BLE_WRITE_TIMEOUT_S,
        notify_timeout_s: float = BLE_NOTIFY_TIMEOUT_S,
    ) -> None:
        self._client: Any = None
        self._closing = False
        self._write_timeout_s = max(1.0, float(write_timeout_s))
        self._notify_timeout_s = max(1.0, float(notify_timeout_s))
        # 连接自动重试时回调一句进度（配网会话把它写进测试项 message，前端轮询可见）
        self._on_retry = on_retry

    def _new_client(self, bleak: Any, address: str, timeout_s: float) -> Any:
        kwargs: dict[str, Any] = {
            "timeout": max(1.0, float(timeout_s)),
            "disconnected_callback": self._handle_disconnected,
        }
        if sys.platform == "win32":
            # 关闭 Windows GATT 服务缓存，避免固件重开蓝牙后沿用旧服务句柄
            kwargs["winrt"] = {"use_cached_services": False}
        try:
            return bleak.BleakClient(address, **kwargs)
        except TypeError:
            return bleak.BleakClient(address, timeout=max(1.0, float(timeout_s)))

    def _handle_disconnected(self, client: Any) -> None:
        if not self._closing:
            logger.warning("蓝牙 GATT 连接意外断开（地址 %s）", getattr(client, "address", ""))

    async def _dispose_client(self, client: Any) -> None:
        """尽力断开并释放 client；bleak WinRT disconnect 内部断言失败时兜底关闭底层会话句柄。"""
        if client is None:
            return
        disconnected = False
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
            disconnected = True
        except Exception:
            disconnected = False
        if not disconnected:
            backend = getattr(client, "_backend", None)
            for attr in ("_session", "_requester"):
                obj = getattr(backend, attr, None) if backend is not None else None
                if obj is not None:
                    with contextlib.suppress(Exception):
                        obj.close()
        self._client = None

    async def connect(self, address: str, timeout_s: float = 10.0) -> dict[str, Any]:
        """建立 GATT 连接，返回设备地址与协商后的 MTU。

        每次重试都新建独立 BleakClient，并在失败/重试前把上一只 client 断干净，避免半开的
        WinRT GATT 会话残留占用设备蓝牙。单只 client 的 connect 额外加 wait_for 硬超时，
        防止 GattSession 建立阶段绕过 bleak 内部超时而卡死。
        """
        bleak = _import_bleak()
        attempts = CONNECT_UNREACHABLE_RETRIES + 1
        connect_cap_s = max(1.0, float(timeout_s)) + 8.0
        for attempt in range(1, attempts + 1):
            self._closing = False
            client = self._new_client(bleak, address, timeout_s)
            try:
                await asyncio.wait_for(client.connect(), timeout=connect_cap_s)
                if not client.is_connected:
                    raise BluFiError(f"蓝牙设备 {address} 连接失败（电脑蓝牙未能与设备建立连接）")
                try:
                    mtu = int(getattr(client, "mtu_size", DEFAULT_MTU) or DEFAULT_MTU)
                except Exception:
                    mtu = DEFAULT_MTU
                if mtu < DEFAULT_MTU or mtu > 517:
                    mtu = DEFAULT_MTU
                self._client = client
                return {
                    "address": str(getattr(client, "address", address)),
                    "mtu": mtu,
                }
            except asyncio.CancelledError:
                await self._dispose_client(client)
                raise
            except Exception as exc:  # noqa: BLE001 - bleak 的原生异常在这里统一翻译
                await self._dispose_client(client)
                if isinstance(exc, BluFiError):
                    raise
                if not is_ble_unreachable(exc) or attempt == attempts:
                    raise BluFiError(
                        describe_ble_error(address, exc, timeout_s=timeout_s, retries=attempt - 1)
                    ) from exc
                if self._on_retry is not None:
                    with contextlib.suppress(Exception):
                        self._on_retry(
                            f"设备广播扫得到但连接不上，{CONNECT_UNREACHABLE_RETRY_DELAY_S:.0f} 秒后自动重试"
                            f"（第 {attempt}/{CONNECT_UNREACHABLE_RETRIES} 次）"
                        )
                await asyncio.sleep(CONNECT_UNREACHABLE_RETRY_DELAY_S)
        raise BluFiError(f"蓝牙设备 {address} 连接失败（电脑蓝牙未能与设备建立连接）")

    async def start_notify(self, callback: Callable[[bytes], None]) -> None:
        """订阅通知特征值（会自动写 0x2902 描述符启用通知），带超时与连接存活核对。"""
        client = self._client
        if client is None:
            raise BluFiError("BLE 尚未连接")
        try:
            await asyncio.wait_for(
                client.start_notify(BLUFI_NOTIFY_CHAR_UUID, lambda _char, data: callback(bytes(data))),
                timeout=self._notify_timeout_s,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise BluFiError(f"订阅蓝牙通知超时（{self._notify_timeout_s:.0f} 秒内未完成）") from exc
        if not getattr(client, "is_connected", True):
            raise BluFiError("订阅蓝牙通知时蓝牙连接已断开（Not connected）")

    async def write(self, data: bytes) -> None:
        """写命令特征值：优先带响应写并加超时；断链/超时直接报错交给上层重连，不盲目降级再写一次。"""
        client = self._client
        if client is None:
            raise BluFiError("BLE 尚未连接（Not connected）")
        try:
            await asyncio.wait_for(
                client.write_gatt_char(BLUFI_WRITE_CHAR_UUID, data, response=True),
                timeout=self._write_timeout_s,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise BluFiError(f"蓝牙写入超时（{self._write_timeout_s:.0f} 秒内未完成）") from exc
        except Exception as exc:  # noqa: BLE001 - 只响应写不被固件支持时才降级无响应写
            if is_ble_link_dropped(exc):
                raise BluFiError(f"蓝牙写入时连接已断开（{exc}）") from exc
            try:
                await asyncio.wait_for(
                    client.write_gatt_char(BLUFI_WRITE_CHAR_UUID, data, response=False),
                    timeout=self._write_timeout_s,
                )
            except Exception:
                raise exc from None

    async def close(self) -> None:
        """断开 GATT 连接（幂等，尽力发完释放）。"""
        client = self._client
        self._client = None
        self._closing = True
        await self._dispose_client(client)


def filter_scan_results(
    results: list[dict[str, Any]],
    *,
    name_exact: str = "",
    mac: str = "",
    min_rssi: int = -100,
    name_prefixes: tuple[str, ...] = DEVICE_NAME_PREFIXES,
) -> list[dict[str, Any]]:
    """按规约 4.4.2 过滤扫描结果：服务 UUID / 设备名前缀（MK_、MAKERA_Z1_、Makera*）→ RSSI/MAC 条件。

    results 每项含 name/address/rssi/service_uuids；返回追加 matched_by（命中方式）的列表。
    设备名前缀与精确名都不区分大小写（不同固件代际广播名大小写不统一）。
    name_exact 按「广播名 = 目标名或目标名后带前缀的形态」匹配：A1S/Z1 v0.0.13 固件
    在配置机器名（wifi.machine_name）前面固定拼 "MK_" 前缀再广播（blob 扫串核实，
    Windows 蓝牙列表见 MK_Makera_A1SATC_0100017），所以广播名以目标名结尾即命中。
    """
    matched: list[dict[str, Any]] = []
    target = name_exact.strip().lower()
    for item in results:
        name = str(item.get("name") or "")
        address = str(item.get("address") or "").upper()
        rssi = item.get("rssi")
        uuids = [str(uuid).lower() for uuid in item.get("service_uuids") or []]
        if target and not (name.lower() == target or name.lower().endswith(target)):
            continue
        if mac and address != mac.upper():
            continue
        if isinstance(rssi, int) and rssi < min_rssi:
            continue
        has_blufi_uuid = any(uuid in (BLUFI_SERVICE_UUID, "0000ffff-0000-1000-8000-00805f9b34fb") or uuid.endswith("ff00-0000-1000-8000-00805f9b34fb") for uuid in uuids)
        by_prefix = any(name.lower().startswith(prefix.lower()) for prefix in name_prefixes)
        if has_blufi_uuid:
            matched.append({**item, "matched_by": "uuid"})
        elif by_prefix:
            matched.append({**item, "matched_by": "name_prefix"})
    return matched


async def scan_devices_async(
    *,
    name_exact: str = "",
    mac: str = "",
    min_rssi: int = -100,
    timeout_s: float = 10.0,
    name_prefixes: tuple[str, ...] = DEVICE_NAME_PREFIXES,
) -> list[dict[str, Any]]:
    """异步扫描并过滤：规约 4.4.1 扫描流程（默认 10 秒，识别 MAKERA_Z1_/MK_ 设备）。"""
    bleak = _import_bleak()
    discovered = await bleak.BleakScanner.discover(timeout=max(1.0, float(timeout_s)), return_adv=True)
    results: list[dict[str, Any]] = []
    for device, adv in discovered.values():
        results.append(
            {
                "name": device.name,
                "address": device.address,
                "rssi": getattr(adv, "rssi", None),
                "service_uuids": list(getattr(adv, "service_uuids", []) or []),
            }
        )
    matched = filter_scan_results(
        results, name_exact=name_exact, mac=mac, min_rssi=min_rssi, name_prefixes=name_prefixes
    )
    matched.sort(key=lambda item: -(item.get("rssi") if isinstance(item.get("rssi"), int) else -999))
    return matched


def scan_devices(
    *,
    name_exact: str = "",
    mac: str = "",
    min_rssi: int = -100,
    timeout_s: float = 10.0,
    name_prefixes: tuple[str, ...] = DEVICE_NAME_PREFIXES,
) -> list[dict[str, Any]]:
    """扫描附近的 Makera 蓝牙配网设备（同步接口）：返回 [{name, address, rssi, matched_by}]。

    按信号强度排序；name_exact/mac 可精确指定目标，min_rssi 默认 -100 不过滤。
    """
    return asyncio.run(
        scan_devices_async(
            name_exact=name_exact, mac=mac, min_rssi=min_rssi, timeout_s=timeout_s, name_prefixes=name_prefixes
        )
    )


# ---------------------------------------------------------------------------
# 配网会话：分步异步实现
# ---------------------------------------------------------------------------


class BluFiSession:
    """一条蓝牙配网会话（异步）：连接后逐段执行安全协商与 WiFi 配置。

    用法（分步接口）::

        session = BluFiSession(BleakGattLink())
        await session.open("AA:BB:CC:DD:EE:FF")
        await session.negotiate_security()
        await session.set_op_mode_sta()
        await session.send_sta_credentials(ssid, password)
        await session.connect_wifi()
        state = await session.wait_wifi_connected()
        await session.close()
    """

    def __init__(
        self,
        link: Any,
        *,
        key_size: int = 2048,
        on_progress: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.link = link
        self.key_size = key_size
        self.on_progress = on_progress
        self._cancel_event = cancel_event
        self.mtu = DEFAULT_MTU
        self.device: dict[str, Any] = {}
        self.device_name = ""
        self.aes_key: bytes | None = None
        self.negotiated = False
        self.last_error: str | None = None
        self.last_error_code: int | None = None
        self.wifi_state: dict[str, int] | None = None
        self.ssid_list: list[dict[str, Any]] = []
        self._tx_seq = 0
        self._rx_buffer = bytearray()
        self._rx_fragmenting = False
        self._rx_total = 0
        self._pubkey_buffer = bytearray()
        self._dh_pair: DhKeyPair | None = None
        self._sec_event = asyncio.Event()
        self._list_event = asyncio.Event()
        self._state_event = asyncio.Event()
        self._error_event = asyncio.Event()

    def _progress(self, message: str) -> None:
        """阶段进度回调（失败不影响配网本身）。"""
        if self.on_progress:
            with contextlib.suppress(Exception):
                self.on_progress(message)

    def _next_seq(self) -> int:
        """发送序号 0x00 起逐帧递增、0xFF 后循环（规约 4.5 示例：总长度帧 Seq=0x00，
        密钥数据帧 0x01/0x02/…；设备按期望序列号校验，首帧必须 0x00——先自增再用
        会让首帧 0x01 直接触发 ESP_BLUFI_SEQUENCE_ERROR，真机踩过）。"""
        seq = self._tx_seq
        self._tx_seq = (self._tx_seq + 1) & 0xFF
        return seq

    async def open(self, address: str, timeout_s: float = 10.0) -> dict[str, Any]:
        """建立 GATT 连接并订阅通知特征值（规约 4.5 步骤 1）。"""
        info = await self.link.connect(address, timeout_s=timeout_s)
        self.device = {"address": info.get("address", address)}
        try:
            mtu = int(info.get("mtu") or DEFAULT_MTU)
        except (TypeError, ValueError):
            mtu = DEFAULT_MTU
        self.mtu = mtu if DEFAULT_MTU <= mtu <= 517 else DEFAULT_MTU
        await self.link.start_notify(self._handle_notify)
        return self.device

    async def _send_frames(self, frames: list[bytes]) -> None:
        """逐帧写入命令特征值（帧间小间隔，给固件留出处理时间）；外部取消时尽快停发。"""
        for frame in frames:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise BluFiError("蓝牙配网已取消或超时")
            await self.link.write(frame)
            await asyncio.sleep(0.05)

    async def _send(
        self,
        pkg_type: int,
        subtype: int,
        payload: bytes = b"",
        *,
        encrypted: bool = False,
        checksum: bool = False,
    ) -> None:
        """组帧发送（超长自动分片）；每帧序号独立递增。"""
        frames = encode_fragments(
            pkg_type,
            subtype,
            payload,
            seq=self._next_seq,
            encrypted=encrypted,
            checksum=checksum,
            mtu=self.mtu,
            aes_key=self.aes_key,
        )
        await self._send_frames(frames)

    def _handle_notify(self, raw: bytes) -> None:
        """通知回调：解析帧 → 分片重组 → 按 (包类型, 子类型) 分发。

        在 bleak 的事件循环里被调用，只做解析与事件置位，不做耗时操作。
        重组按 esp-idf 原版设备发送语义：每个分片帧数据区前 2 字节跳过
        （首帧 = 总长 LE，中间帧 = 剩余长度占位），尾帧不带分片位、原样拼接，
        累计长度 == 总长才派发（esp_blufi/btc_blufi_recv_handler 同规则）。
        """
        try:
            frame = parse_frame(raw, self.aes_key)
        except BluFiError as exc:
            self._progress(f"忽略无法解析的通知帧：{exc}")
            return
        payload = bytes(frame["payload"])
        if frame["frag"]:
            if len(payload) < 2:
                self._progress("分片帧数据不足 2 字节，忽略")
                return
            if not self._rx_fragmenting:
                self._rx_fragmenting = True
                self._rx_total = struct.unpack("<H", payload[:2])[0]
                self._rx_buffer = bytearray(payload[2:])
            else:
                self._rx_buffer.extend(payload[2:])
            return
        data = payload
        if self._rx_fragmenting:
            # 尾帧：原样拼接，累计 == 总长才派发（esp-idf 校验规则）
            self._rx_buffer.extend(data)
            if len(self._rx_buffer) != self._rx_total:
                self._progress(
                    f"分片重组长度不符：累计 {len(self._rx_buffer)}，声明 {self._rx_total}，已丢弃"
                )
                self._rx_fragmenting = False
                self._rx_buffer = bytearray()
                return
            data = bytes(self._rx_buffer)
            self._rx_buffer = bytearray()
            self._rx_fragmenting = False
        self._dispatch(frame["pkg_type"], frame["subtype"], data)

    def _dispatch(self, pkg_type: int, subtype: int, data: bytes) -> None:
        """按包类型与子类型分发已重组的应答数据。"""
        if pkg_type == PKG_CTRL:
            return  # ACK/CLOSE 等控制应答：配网流程不依赖，收到即可
        if subtype == DATA_NEG:
            # 设备返回的 DH 公钥 Y（可能多帧，缓冲后一次派生）
            self._pubkey_buffer.extend(data)
            if self._dh_pair is None:
                return
            try:
                shared = self._dh_pair.exchange(bytes(self._pubkey_buffer))
            except (ValueError, TypeError) as exc:
                # 公钥非法（如超范围）：置错误并放行协商事件，negotiate_security 里统一抛中文错误
                self.last_error = f"设备返回的 DH 公钥无效：{exc}"
                self._sec_event.set()
                return
            self.aes_key = derive_aes_key(shared)
            self._sec_event.set()
        elif subtype == DATA_WIFI_CONNECTION_STATE:
            if len(data) >= 3:
                self.wifi_state = {"op_mode": data[0], "sta_conn": data[1], "softap_conn": data[2]}
                self._state_event.set()
        elif subtype == DATA_WIFI_LIST:
            self.ssid_list = parse_wifi_list(data)
            self._list_event.set()
        elif subtype == DATA_ERROR:
            code = data[0] if data else 0xFF
            self.last_error = error_text(code)
            self.last_error_code = code
            self._error_event.set()

    # 安全协商（规约 4.5 步骤 2 / 4.3.2 协商步骤）
    async def negotiate_security(self, timeout_s: float = 10.0) -> None:
        """DH 安全协商：发总长 → 发密钥数据 → 等设备公钥 → 派生 AES 密钥 → 设安全模式。"""
        self._progress(f"安全协商：生成 DH 密钥对（{self.key_size} 位）…")
        self._dh_pair = DhKeyPair(self.key_size)
        self._pubkey_buffer.clear()
        self._sec_event.clear()
        self.last_error = None
        self.last_error_code = None

        # 步骤 (2)：发送总长度 = P + G + Y 字节数 + 6（三组 2 字节长度头）
        key_data = self._dh_pair.p_bytes + self._dh_pair.g_bytes + self._dh_pair.y_bytes
        total_length = len(key_data) + 6
        await self._send(PKG_DATA, DATA_NEG, bytes([NEG_SECURITY_SET_TOTAL_LENGTH, (total_length >> 8) & 0xFF, total_length & 0xFF]))
        await asyncio.sleep(0.1)
        # 步骤 (3)：发送 [0x01, P_len(2B), P, G_len(2B), G, Y_len(2B), Y]，超长自动分片
        payload = bytearray([NEG_SECURITY_SET_ALL_DATA])
        for part in (self._dh_pair.p_bytes, self._dh_pair.g_bytes, self._dh_pair.y_bytes):
            payload += bytes([(len(part) >> 8) & 0xFF, len(part) & 0xFF]) + part
        await self._send(PKG_DATA, DATA_NEG, bytes(payload))

        try:
            await asyncio.wait_for(self._sec_event.wait(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            if self.last_error:
                raise BluFiError(f"安全协商失败：{self.last_error}", self.last_error_code) from None
            raise BluFiError(f"安全协商超时：{timeout_s:.0f} 秒内未收到设备公钥（确认设备处于配网模式、蓝牙未被占用）") from exc
        if not self.aes_key:
            raise BluFiError(f"安全协商失败：{self.last_error or '设备公钥解析失败'}", self.last_error_code)
        self._progress("安全协商：密钥派生完成，设置安全模式…")
        # 步骤 (6)：设置安全模式 DATA=0x03（Bit0 Data Checksum + Bit1 Data Encrypted）
        await self._send(PKG_CTRL, CTRL_SET_SEC_MODE, bytes([0x03]), checksum=True)
        self.negotiated = True

    async def set_op_mode_sta(self) -> None:
        """设置 WiFi 工作模式为 STA（规约 4.5 步骤 3：CTRL 0x02，数据 [0x01]，校验不加密）。"""
        await self._send(PKG_CTRL, CTRL_SET_OP_MODE, bytes([OP_MODE_STA]), checksum=True)

    async def send_sta_credentials(self, ssid: str, password: str = "") -> None:
        """下发 SSID 与密码（规约 4.5 步骤 3：DATA 0x02/0x03，加密+校验）。"""
        self._check_security_ready()
        if not ssid:
            raise BluFiError("SSID 不能为空")
        if len(ssid.encode("utf-8")) > 32:
            raise BluFiError(f"SSID 超长（{len(ssid.encode('utf-8'))} 字节 > 32）：{ssid!r}")
        if len(password.encode("utf-8")) > 64:
            raise BluFiError(f"WiFi 密码超长（{len(password.encode('utf-8'))} 字节 > 64）")
        self._progress(f"下发 WiFi 信息（SSID={ssid}）…")
        await self._send(PKG_DATA, DATA_STA_WIFI_SSID, ssid.encode("utf-8"), encrypted=True, checksum=True)
        await asyncio.sleep(0.1)
        await self._send(PKG_DATA, DATA_STA_WIFI_PASSWORD, password.encode("utf-8"), encrypted=True, checksum=True)

    async def connect_wifi(self) -> None:
        """触发 WiFi 连接（规约 4.5 步骤 3：CTRL 0x03，不加密不校验）。"""
        await self._send(PKG_CTRL, CTRL_CONNECT_WIFI)

    async def request_wifi_list(self, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        """请求 WiFi 列表（规约 4.5 步骤 3 可选）：解密后 [SSID1长度, RSSI1, SSID1数据, …]。"""
        self._check_security_ready()
        self._list_event.clear()
        await self._send(PKG_CTRL, CTRL_GET_WIFI_LIST, encrypted=True, checksum=True)
        try:
            await asyncio.wait_for(self._list_event.wait(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise BluFiError(f"获取 WiFi 列表超时（{timeout_s:.0f} 秒）") from exc
        return self.ssid_list

    async def get_wifi_status(self) -> dict[str, int]:
        """查询一次 WiFi 连接状态（规约 4.5 步骤 4），返回 {op_mode, sta_conn, softap_conn}。"""
        self._check_security_ready()
        self._state_event.clear()
        await self._send(PKG_CTRL, CTRL_GET_WIFI_STATUS, encrypted=True, checksum=True)
        try:
            await asyncio.wait_for(self._state_event.wait(), timeout=5.0)
        except asyncio.TimeoutError as exc:
            raise BluFiError("查询 WiFi 状态超时（5 秒内未收到状态报告）") from exc
        assert self.wifi_state is not None
        return self.wifi_state

    async def wait_wifi_connected(
        self, timeout_s: float = 45.0, interval_s: float = 1.0
    ) -> dict[str, int]:
        """轮询连接状态直到成功/失败；返回最终状态字典，失败抛 BluFiError（带设备原因码）。

        成功 = STA_CONN_SUCCESS(0x00)；FAIL(0x01) **不立即判死**——A1S v0.0.13 固件
        的 WiFi 事件处理带自动重连（blob：WiFi连接失败（原因%d），1秒后重连），首次
        握手失败后重连会成功，真机实测 BluFi 状态短暂 FAIL 后翻回 SUCCESS；所以 FAIL
        只记录、继续轮询到超时，超时仍未成功才按失败抛出。CONNECTING(0x02)/NO_IP(0x03)
        继续等待。设备主动报 ERROR（如未找到 AP）立即抛出。
        """
        self._check_security_ready()
        deadline = time.monotonic() + timeout_s
        fail_note = ""
        while True:
            try:
                state = await self.get_wifi_status()
            except BluFiError:
                if self.last_error:
                    raise BluFiError(f"配网失败：{self.last_error}", self.last_error_code) from None
                raise
            if self._error_event.is_set() and self.last_error:
                # 连接过程中的失败原因（如 201 未找到 AP）直接翻译抛出；
                # 事件可能在上一轮轮询后的任意时刻置位，必须先检查再清零
                raise BluFiError(f"配网失败：{self.last_error}", self.last_error_code)
            self._error_event.clear()
            code = state.get("sta_conn")
            if code == STA_CONN_SUCCESS:
                return state
            if code == STA_CONN_FAIL:
                fail_note = "设备报告连接失败（STA_CONN_FAIL，固件会自动重连）"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if fail_note:
                    raise BluFiError(
                        f"{fail_note}：{timeout_s:.0f} 秒内多次尝试未成功连上热点，"
                        "请核对热点名称/密码、2.4GHz 频段、WPA2 加密与客户端数限制后重试",
                        self.last_error_code,
                    )
                text = STA_CONN_TEXTS.get(code, (hex(code), "未知状态"))[1] if code is not None else "无状态"
                raise BluFiError(
                    f"配网超时：{timeout_s:.0f} 秒内 WiFi 仍未连接成功（当前状态：{text}）",
                    self.last_error_code,
                )
            self._progress(
                f"等待连接结果 {min(1.0, 1 - remaining / timeout_s) * 100:.0f}%（{STA_CONN_TEXTS.get(code, ('', '未知状态'))[1]}）"
            )
            await asyncio.sleep(min(interval_s, max(0.1, remaining)))

    async def close(self) -> None:
        """关闭会话：已协商时尽力发 CTRL 0x08 关连接报文（限时 2 秒），再断开 BLE（限时 6 秒）。"""
        try:
            if self.negotiated:
                self.negotiated = False
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._send(PKG_CTRL, CTRL_CLOSE_CONNECTION), timeout=2.0)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.link.close(), timeout=6.0)

    def _check_security_ready(self) -> None:
        """未完成安全协商就收发 SSID/密码：设备端会报 ESP_BLUFI_INIT_SECURITY_ERROR（规约错误码 4）。"""
        if not self.negotiated or self.aes_key is None:
            raise BluFiError("安全协商尚未完成（先调用 negotiate_security 再下发 WiFi 信息）")


def parse_wifi_list(data: bytes) -> list[dict[str, Any]]:
    """解析 WiFi 列表（规约 4.5 步骤 3 解密后格式）：[SSID1长度, RSSI1, SSID1数据, …]。

    长度字节含 RSSI（长度-1 = SSID 字节数）；RSSI 为有符号单字节。
    """
    entries: list[dict[str, Any]] = []
    index = 0
    while index < len(data):
        length = data[index]
        index += 1
        if length < 1 or index + length > len(data):
            break
        rssi = struct.unpack("<b", data[index : index + 1])[0]
        ssid_bytes = data[index + 1 : index + length]
        index += length
        try:
            ssid = ssid_bytes.decode("utf-8")
        except UnicodeDecodeError:
            ssid = ssid_bytes.decode("utf-8", errors="replace")
        entries.append({"ssid": ssid, "rssi": rssi})
    return entries


# ---------------------------------------------------------------------------
# 一步到位接口：provision_wifi（流程动作与脚本都调它）
# ---------------------------------------------------------------------------


async def _cancel_watcher(cancel_event: threading.Event) -> None:
    while not cancel_event.is_set():
        await asyncio.sleep(0.05)


async def _run_guarded(coro: Any, *, timeout_s: float | None, cancel_event: threading.Event | None) -> Any:
    """跑一段协程：受阶段超时与外部 cancel_event 双重约束；取消/超时时取消底层任务，让其清理现场。"""
    task = asyncio.create_task(coro)
    stop_task = asyncio.create_task(_cancel_watcher(cancel_event)) if cancel_event is not None else None
    try:
        tasks = {task} | ({stop_task} if stop_task is not None else set())
        done, _pending = await asyncio.wait(tasks, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        if stop_task is not None and stop_task in done:
            raise BluFiError("蓝牙配网已取消")
        raise BluFiError(f"蓝牙配网阶段超时（{timeout_s:.0f} 秒内未完成）") from TimeoutError()
    finally:
        for pending in (task, stop_task):
            if pending is not None and not pending.done():
                pending.cancel()


async def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise BluFiError("蓝牙配网已取消")
        left = deadline - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(0.1, left))


def provision_wifi(
    ssid: str,
    password: str = "",
    *,
    device_name: str = "",
    device_address: str = "",
    scan_timeout_s: float = 10.0,
    connect_timeout_s: float = 10.0,
    negotiate_timeout_s: float = 10.0,
    status_timeout_s: float = 45.0,
    wifi_list: bool = False,
    key_size: int = 1024,
    min_rssi: int = -100,
    link_factory: Callable[[], Any] | None = None,
    on_progress: Callable[[str], None] | None = None,
    max_attempts: int = PROVISION_MAX_ATTEMPTS,
    budget_s: float | None = None,
    cancel_event: threading.Event | None = None,
    pre_connect_settle_s: float = PRE_CONNECT_SETTLE_S,
) -> dict[str, Any]:
    """给 Makera 设备配 WiFi（同步一步到位接口）。

    流程（规约 4.5）：定位设备（MAC 或扫描）→ GATT 连接 + 订阅通知 → DH 安全协商 →
    下发 SSID/密码 → 触发连接 → 轮询状态。
    加固语义：
    - 每次会话独立建链，任何失败/取消都在下一次重连前 close 会话，绝不留半开 GATT 占用设备；
    - 瞬态链路故障（连上后断链、Unreachable、写入/订阅超时、安全协商超时等）自动整会话重连，
      最多 ``max_attempts`` 次；设备明确返回业务错误码（密码错/未找到 AP 等）不重试；
    - ``budget_s`` 为软总预算（内部各阶段留足收尾时间主动退出），``cancel_event`` 置位可立即打断；
    - 进程内互斥：同时只允许一路配网占用蓝牙适配器，后一路会等前一路把连接释放干净再开始。

    key_size 用 1024：A1S v0.0.13.0.0.9 真机 DHM 上限 128 字节（模数），2048 位会被
    设备以 DH_PARAM_ERROR 拒绝（真机实测，规约写的 2048 位与固件不符）。
    """
    started = time.monotonic()
    base_result: dict[str, Any] = {
        "ok": False,
        "message": "",
        "device": None,
        "negotiated": False,
        "wifi_list": None,
        "sta_conn": None,
        "sta_conn_text": None,
        "op_mode": None,
        "error_code": None,
        "attempts": 0,
    }

    async def run() -> dict[str, Any]:
        result = dict(base_result)
        deadline = (started + float(budget_s)) if budget_s is not None else None
        session: BluFiSession | None = None

        def remaining_s(cap_s: float) -> float:
            if deadline is None:
                return max(0.5, float(cap_s))
            left = deadline - time.monotonic()
            if left <= 0.2:
                raise BluFiError("蓝牙配网超出总时间预算")
            return max(0.2, min(float(cap_s), left))

        async def finish(ok: bool, message: str) -> dict[str, Any]:
            result["ok"] = ok
            result["message"] = message
            result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            if session is not None and session.device:
                merged_device = dict(result.get("device") or {})
                merged_device.update(session.device)
                merged_device["name"] = session.device_name or session.device.get("name") or merged_device.get("name")
                result["device"] = merged_device
                result["negotiated"] = session.negotiated
                if session.wifi_state:
                    code = session.wifi_state.get("sta_conn")
                    result["sta_conn"] = code
                    result["sta_conn_text"] = STA_CONN_TEXTS.get(code, (hex(code), "未知状态"))[1]
                    result["op_mode"] = session.wifi_state.get("op_mode")
                if wifi_list and session.ssid_list:
                    result["wifi_list"] = session.ssid_list
            return result

        try:
            address = device_address.strip()
            if address:
                result["device"] = {"name": device_name.strip() or None, "address": address, "rssi": None}
            if not address:
                if device_name.strip():
                    found = await scan_devices_async(name_exact=device_name.strip(), min_rssi=min_rssi, timeout_s=scan_timeout_s)
                else:
                    found = await scan_devices_async(min_rssi=min_rssi, timeout_s=scan_timeout_s)
                if not found:
                    if device_name.strip():
                        msg = (
                            f"蓝牙扫描未发现名为「{device_name.strip()}」的配网设备（扫描 {scan_timeout_s:.0f} 秒；"
                            "固件广播名 = MK_ + wifi.machine_name，确认机器名已写入且蓝牙广播已生效、"
                            "设备通电处于配网模式、蓝牙适配器能收到该设备的广播）"
                        )
                    else:
                        msg = f"蓝牙扫描未发现 Makera 配网设备（前缀 {'/'.join(DEVICE_NAME_PREFIXES)}，确认设备已通电并处于配网模式）"
                    logger.warning("蓝牙配网失败：%s", msg)
                    return await finish(False, msg)
                best = max(found, key=lambda item: item.get("rssi") if isinstance(item.get("rssi"), int) else -999)
                address = str(best["address"])
                result["device"] = {"name": best.get("name"), "address": address, "rssi": best.get("rssi")}

            total_attempts = max(1, int(max_attempts))
            for attempt in range(1, total_attempts + 1):
                if cancel_event is not None and cancel_event.is_set():
                    logger.warning("蓝牙配网已取消（外部停止信号）：设备 %s", result.get("device"))
                    return await finish(False, "蓝牙配网已取消")
                try:
                    remaining_s(2.0)
                except BluFiError:
                    logger.warning("蓝牙配网超出总时间预算（%s 秒）", budget_s)
                    return await finish(False, f"蓝牙配网失败：总时间预算（{budget_s:.0f} 秒）耗尽，已断开蓝牙连接")
                result["attempts"] = attempt
                try:
                    if attempt == 1 and pre_connect_settle_s > 0:
                        await _sleep_cancellable(pre_connect_settle_s, cancel_event)
                    elif attempt > 1:
                        await _sleep_cancellable(SESSION_RETRY_DELAY_S, cancel_event)

                    link = link_factory() if link_factory else BleakGattLink(on_retry=on_progress)
                    session = BluFiSession(link, key_size=key_size, on_progress=on_progress, cancel_event=cancel_event)
                    active_session = session
                    if result["device"]:
                        active_session.device_name = str(result["device"].get("name") or "")

                    async def send_credentials() -> None:
                        await active_session.set_op_mode_sta()
                        await active_session.send_sta_credentials(ssid, password)
                        await active_session.connect_wifi()

                    try:
                        open_cap = remaining_s(
                            connect_timeout_s * (CONNECT_UNREACHABLE_RETRIES + 1)
                            + CONNECT_UNREACHABLE_RETRIES * CONNECT_UNREACHABLE_RETRY_DELAY_S
                            + 20.0
                        )
                        await _run_guarded(active_session.open(address, timeout_s=connect_timeout_s), timeout_s=open_cap, cancel_event=cancel_event)
                        if result["device"]:
                            active_session.device.update({key: value for key, value in result["device"].items() if key != "address"})

                        neg_cap = remaining_s(negotiate_timeout_s + 20.0)
                        await _run_guarded(active_session.negotiate_security(timeout_s=negotiate_timeout_s), timeout_s=neg_cap, cancel_event=cancel_event)
                        if wifi_list:
                            try:
                                result["wifi_list"] = await active_session.request_wifi_list()
                            except BluFiError:
                                pass  # 列表只是附带信息，失败不拦配网
                        await _run_guarded(send_credentials(), timeout_s=remaining_s(negotiate_timeout_s + 10.0), cancel_event=cancel_event)
                        state = await _run_guarded(
                            active_session.wait_wifi_connected(timeout_s=status_timeout_s),
                            timeout_s=remaining_s(status_timeout_s + 5.0),
                            cancel_event=cancel_event,
                        )
                        msg = f"配网成功：{STA_CONN_TEXTS.get(state.get('sta_conn'), ('', '连接成功'))[1]}（{ssid}）"
                        logger.info("蓝牙配网成功（设备 %s，第 %d 次尝试）：%s", result.get("device"), attempt, msg)
                        return await finish(True, msg)
                    finally:
                        await session.close()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 统一在这里决定重连或收尾判失败
                    if cancel_event is not None and cancel_event.is_set():
                        logger.warning("蓝牙配网已取消（外部停止信号，已断开连接）：设备 %s", result.get("device"))
                        return await finish(False, "蓝牙配网已取消")
                    can_retry = (
                        attempt < total_attempts
                        and is_transient_session_error(exc)
                        and (deadline is None or (deadline - time.monotonic()) > SESSION_RETRY_DELAY_S + 3.0)
                    )
                    if can_retry:
                        logger.info(
                            "蓝牙配网第 %d/%d 次尝试遇瞬态链路故障，清理旧连接后 %.0f 秒自动重连：%s",
                            attempt, total_attempts, SESSION_RETRY_DELAY_S, exc,
                        )
                        if on_progress is not None:
                            with contextlib.suppress(Exception):
                                on_progress(f"蓝牙链路波动，{SESSION_RETRY_DELAY_S:.0f} 秒后自动重连（第 {attempt}/{total_attempts} 次）")
                        continue
                    if isinstance(exc, BluFiError):
                        result["error_code"] = exc.code
                        logger.warning("蓝牙配网失败（设备 %s，共尝试 %d 次）：%s", result.get("device"), attempt, exc)
                        return await finish(False, str(exc))
                    logger.exception("蓝牙配网链路异常（设备 %s，第 %d 次尝试）", result.get("device"), attempt)
                    return await finish(False, f"蓝牙链路异常（配网过程中连接中断或特征值不可用）：{exc}")

            return await finish(False, "蓝牙配网失败：多次重连仍未成功，请确认设备后重试")
        except BluFiError as exc:
            result["error_code"] = exc.code
            logger.warning("蓝牙配网失败：%s", exc)
            return await finish(False, str(exc))

    lock_timeout_s = max(5.0, float(connect_timeout_s) + 10.0)
    if budget_s is not None:
        lock_timeout_s = min(lock_timeout_s, max(0.5, float(budget_s)))

    def rejected_result(message: str) -> dict[str, Any]:
        result = dict(base_result)
        result.update({"message": message, "elapsed_ms": int((time.monotonic() - started) * 1000)})
        return result

    if cancel_event is not None and cancel_event.is_set():
        return rejected_result("蓝牙配网已取消")
    if not _PROVISION_LOCK.acquire(timeout=lock_timeout_s):
        logger.warning("蓝牙配网未执行：另一路配网尚未释放蓝牙适配器（等待 %.0f 秒超时）", lock_timeout_s)
        return rejected_result("上一路蓝牙配网尚未释放电脑蓝牙（连接仍在收尾），请几秒后重试")
    try:
        return asyncio.run(run())
    finally:
        _PROVISION_LOCK.release()
