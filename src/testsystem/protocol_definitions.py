"""协议目录：每种通讯协议的页面表单字段定义与默认配置。

通讯配置页按这里的 fields 渲染表单（分组：connection 连接参数 / downlink 下发编码 /
uplink 响应解析），``depends_on`` 实现字段联动（如选择“十进制”格式才显示数值类型）。
文件末尾把编解码字段统一追加到各协议，并汇总出 ``DEFAULT_PROTOCOL_CONFIGS``
供数据库初始化时写入 protocol_configs 表。
"""
from __future__ import annotations

from typing import Any


def field(
    key: str,
    label: str,
    kind: str = "text",
    default: Any = None,
    *,
    required: bool = False,
    options: list[dict[str, Any]] | None = None,
    placeholder: str = "",
    group: str = "connection",
    help: str = "",
    depends_on: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一个表单字段描述：kind 支持 text/number/select/checkbox/password/json。"""
    return {
        "key": key,
        "label": label,
        "type": kind,
        "default": default,
        "required": required,
        "options": options or [],
        "placeholder": placeholder,
        "group": group,
        "help": help,
        "depends_on": depends_on or {},
    }


# 各协议的连接参数字段定义（编解码字段由 codec_fields 统一追加）
PROTOCOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "simulator": {
        "label": "内置仿真器",
        "description": "无需硬件即可验证扫码、测试、报告和 MES 全流程。",
        "fields": [
            field("default_response", "默认响应", default="OK"),
            field("loopback", "未匹配时回显发送内容", "checkbox", False),
            field("latency_ms", "仿真延迟（毫秒）", "number", 30),
            field("responses", "请求响应映射", "json", {}),
            field("values", "execute 操作响应映射", "json", {}),
        ],
    },
    "serial": {
        "label": "串口 Serial",
        "description": "通过 pyserial 连接 RS-232、USB 转串口等设备。",
        "fields": [
            field("port", "串口号", default="COM3", required=True, placeholder="COM3 或 /dev/ttyUSB0"),
            field("baudrate", "波特率", "number", 115200, required=True),
            field("bytesize", "数据位", "number", 8),
            field("parity", "校验位", "select", "N", options=[{"value": "N", "label": "无"}, {"value": "E", "label": "偶校验"}, {"value": "O", "label": "奇校验"}]),
            field("stopbits", "停止位", "number", 1),
            field("timeout_ms", "读取超时（毫秒）", "number", 1500),
            field(
                "idle_gap_ms", "帧间隔（毫秒）", "number", 30,
                help="收到数据后连续这么多久没有新字节，即认为一条应答结束；设备应答分几次到达时适当调大。",
            ),
            field("encoding", "字符编码", default="utf-8"),
        ],
    },
    "can": {
        "label": "CAN 总线",
        "description": "支持 python-can 已适配的 PCAN、SocketCAN、Kvaser 等接口；ID 和数据均按十进制编辑。",
        "fields": [
            field("interface", "驱动接口", default="pcan", required=True, placeholder="pcan / socketcan / kvaser"),
            field("channel", "通道", default="PCAN_USBBUS1", required=True),
            field("bitrate", "波特率", "number", 500000),
            field("arbitration_id", "发送仲裁 ID（十进制）", "number", 1793),
            field("response_id", "响应仲裁 ID（十进制，0 不过滤）", "number", 1801),
            field("extended_id", "扩展帧", "checkbox", False),
            field("can_fd", "CAN FD", "checkbox", False),
            field("timeout_ms", "读取超时（毫秒）", "number", 1500),
        ],
    },
    "tcp": {
        "label": "TCP",
        "description": "标准 TCP Client，支持文本指令和可配置的十进制二进制数据。",
        "fields": [
            field("host", "服务器地址", default="192.168.1.100", required=True),
            field("port", "端口", "number", 5025, required=True),
            field("timeout_ms", "通讯超时（毫秒）", "number", 1500),
            field("read_size", "接收字节数", "number", 4096),
            field("encoding", "字符编码", default="utf-8"),
            field(
                "allow_shared", "允许多个连接共用", "checkbox", False,
                help="模拟器、Modbus 网关这类支持多个客户端的服务端才勾选。真实设备一般只接受一个连接："
                     "不勾选时，生产测试、老化通道、手动控制会互相检查，谁先连上谁用，后来的会被告知是谁占着",
            ),
        ],
    },
    "wifi": {
        "label": "WiFi（TCP）",
        "description": "通过已建立的 WiFi 网络使用 TCP 通讯；网络名称用于工位追溯。",
        "fields": [
            field("network_name", "网络名称（SSID）", default="PRODUCTION-NET"),
            field("host", "设备地址", default="192.168.1.100", required=True),
            field("port", "端口", "number", 8080, required=True),
            field("timeout_ms", "通讯超时（毫秒）", "number", 2000),
            field("read_size", "接收字节数", "number", 4096),
            field("encoding", "字符编码", default="utf-8"),
            field(
                "allow_shared", "允许多个连接共用", "checkbox", False,
                help="模拟器、Modbus 网关这类支持多个客户端的服务端才勾选。真实设备一般只接受一个连接："
                     "不勾选时，生产测试、老化通道、手动控制会互相检查，谁先连上谁用，后来的会被告知是谁占着",
            ),
        ],
    },
    "carvera": {
        "label": "Carvera/Makera 设备",
        "description": "Carvera/Makera Z1 雕刻机通讯规约（0x8668 帧），支持内置仿真、串口（USB 串口 / COM 口）、USB 直连（MakeraZ1 WinUSB）与 WiFi TCP；设备地址与端口可从 UDP 3333 广播发现。",
        "fields": [
            field("transport", "连接方式", "select", "simulator", options=[
                {"value": "simulator", "label": "内置仿真（无硬件演示）"},
                {"value": "serial", "label": "串口（USB 串口 / COM 口）"},
                {"value": "usb", "label": "USB 直连（MakeraZ1，无需 COM 口）"},
                {"value": "tcp", "label": "WiFi TCP"},
            ], help="串口、USB、WiFi 三种连接方式的参数各自保留，来回切换不用重填。"
                     "整机（MakeraZ1 (USB)）用「USB 直连」：设备在 WinUSB 上跑同样的 0x8668 帧，不需要 COM 口；"
                     "裸主板经 FTDI/CH340 转接的用「串口」。"),
            field("usb_vid", "USB VID（可选）", default="", placeholder="303A",
                  help="留空 = MakeraZ1 默认 VID 303A（十进制也可）。",
                  depends_on={"key": "transport", "value": "usb"}),
            field("usb_pid", "USB PID（可选）", default="", placeholder="4002",
                  help="留空 = MakeraZ1 默认 PID 4002。",
                  depends_on={"key": "transport", "value": "usb"}),
            field("usb_serial", "USB 序列号（可选）", default="", placeholder="多台同型号 USB 直连时填写",
                  help="留空 = 取第一台匹配的 USB 设备（多台同时插时必须填写序列号区分，否则按同一资源互斥）。",
                  depends_on={"key": "transport", "value": "usb"}),
            field("port", "串口号", default="", placeholder="填 COM5，或留空自动识别 MakeraZ1",
                  help="填了 COM 号就固定使用这个串口（多台同时接入时不会串到别的机器）；"
                       "留空或填 auto 才自动识别 MakeraZ1。",
                  depends_on={"key": "transport", "value": "serial"}),
            field("baudrate", "波特率", "number", 115200,
                  depends_on={"key": "transport", "value": "serial"}),
            field("host", "设备地址", default="192.168.4.1",
                  depends_on={"key": "transport", "value": "tcp"}),
            field("tcp_port", "TCP 端口", "number", 2222,
                  depends_on={"key": "transport", "value": "tcp"}),
            field("timeout_ms", "通讯超时（毫秒）", "number", 2000),
            field("crc16_variant", "CRC16 变体", "select", "xmodem", options=[
                {"value": "xmodem", "label": "XMODEM（0x1021 / 初值 0，固件 1.0.9 已核对）"},
                {"value": "modbus", "label": "Modbus（0xA001 / 初值 0xFFFF）"},
                {"value": "ccitt-false", "label": "CCITT-FALSE（0x1021 / 初值 0xFFFF）"},
                {"value": "arc", "label": "ARC（0xA001 / 初值 0）"},
            ], help="规约附录（CRC16 计算方法）未随文档提供，联机时按固件实际算法选择。"),
            field("file_frame_size", "文件传输帧长（0 自动）", "number", 0,
                  help="0 为自动：WiFi 通道 8192、USB 串口通道 128（规约 2.2 节注 1）。"),
            field("latency_ms", "仿真延迟（毫秒）", "number", 0,
                  depends_on={"key": "transport", "value": "simulator"}),
            field("sn", "仿真设备 SN", default="Z1SIM0001",
                  depends_on={"key": "transport", "value": "simulator"}),
            field("version", "仿真固件版本", default="1.0.7.0.1.4",
                  depends_on={"key": "transport", "value": "simulator"}),
            field("model", "仿真机器类型", default="Z1",
                  depends_on={"key": "transport", "value": "simulator"}),
        ],
    },
    "modbus": {
        "label": "Modbus",
        "description": "支持 Modbus TCP/RTU 读写线圈、离散量和寄存器；工作模式选“光栅尺 SAD350”时按光栅尺规约（8N1、CRC16-Modbus）读写坐标与清零。",
        "fields": [
            field("mode", "工作模式", "select", "tcp", options=[
                {"value": "tcp", "label": "Modbus TCP"},
                {"value": "rtu", "label": "Modbus RTU"},
                {"value": "sad350", "label": "光栅尺 SAD350（8N1，CRC16-Modbus）"},
            ]),
            field("host", "TCP 地址", default="192.168.1.100", depends_on={"key": "mode", "values": ["tcp"]}),
            field("port", "TCP 端口", "number", 502, depends_on={"key": "mode", "values": ["tcp"]}),
            field(
                "serial_port", "RTU / 光栅尺串口", default="COM3",
                depends_on={"key": "mode", "values": ["rtu", "sad350"]},
                help="光栅尺 SAD350 可填 auto（或留空）自动扫描串口握手识别；填具体 COM 口打不开时也会自动扫本机其它串口找设备。",
            ),
            field(
                "baudrate", "RTU / 光栅尺波特率", "number", 9600,
                depends_on={"key": "mode", "values": ["rtu", "sad350"]},
            ),
            field("unit_id", "从站地址 / 光栅尺设备 ID（0~252）", "number", 1),
            field("timeout_ms", "通讯超时（毫秒）", "number", 1500),
            field(
                "retries", "失败重试次数（光栅尺）", "number", 2,
                depends_on={"key": "mode", "value": "sad350"},
                help="读/清零命令超时、CRC 错或写串口失败时重发的次数。",
            ),
            field(
                "stable_reads", "稳定读取次数（光栅尺）", "number", 3,
                depends_on={"key": "mode", "value": "sad350"},
                help="连续读到 N 次完全相同的结果才返回，避免半帧/干扰造成跳变；1 表示不校验稳定。",
            ),
            field(
                "read_value_mode", "单值读取格式（光栅尺）", "select", "decimal",
                depends_on={"key": "mode", "value": "sad350"},
                options=[
                    {"value": "decimal", "label": "按状态字小数位显示（float，如 12.34）"},
                    {"value": "raw", "label": "原始整数（如 1234）"},
                ],
                help="坐标原始值是 32 位整数，状态字里给出各轴小数位（0~7）：选“按状态字小数位显示”时，"
                     "单值读取直接返回按原始值小数位换算后的小数（float），不用另配 float32/缩放系数；"
                     "全量读取结果里同时有“X轴坐标”（原始整数）和“X轴显示值”（换算后小数）。",
            ),
            field(
                "clear_readback", "清零后回读校验（光栅尺）", "checkbox", True,
                depends_on={"key": "mode", "value": "sad350"},
                help="发送清零命令后回读该轴坐标，确认为 0 才算成功；不为 0 会重试并报错。",
            ),
            field(
                "frame_gap_ms", "帧间隔（毫秒，光栅尺）", "number", 10,
                depends_on={"key": "mode", "value": "sad350"},
                help="RS485 收发改向后的总线空闲等待时间。",
            ),
            field(
                "allow_shared", "允许多个连接共用", "checkbox", False,
                help="模拟器、Modbus 网关这类支持多个客户端的服务端才勾选。真实设备一般只接受一个连接："
                     "不勾选时，生产测试、老化通道、手动控制会互相检查，谁先连上谁用，后来的会被告知是谁占着",
            ),
        ],
    },
    "bluetooth": {
        "label": "蓝牙 BLE",
        "description": "通过 BLE GATT 特征值读写数据；经典蓝牙 SPP 请配置为系统虚拟串口。",
        "fields": [
            field("address", "设备 MAC / 标识", default="AA:BB:CC:DD:EE:FF", required=True),
            field("write_characteristic", "写入特征 UUID", default="0000ffe1-0000-1000-8000-00805f9b34fb", required=True),
            field("read_characteristic", "读取特征 UUID", default="0000ffe1-0000-1000-8000-00805f9b34fb", required=True),
            field("write_with_response", "写入后等待应答", "checkbox", True),
            field("timeout_ms", "通讯超时（毫秒）", "number", 5000),
            field("encoding", "字符编码", default="utf-8"),
        ],
    },
    "mqtt": {
        "label": "MQTT",
        "description": "向请求主题发布指令，并从响应主题等待产品应答。",
        "fields": [
            field("host", "Broker 地址", default="127.0.0.1", required=True),
            field("port", "端口", "number", 1883),
            field("client_id", "客户端 ID", default="testsystem-station-01"),
            field("username", "用户名", default=""),
            field("password", "密码", "password", ""),
            field("request_topic", "请求主题", default="factory/device/request", required=True),
            field("response_topic", "响应主题", default="factory/device/response", required=True),
            field("qos", "QoS", "number", 1),
            field("use_tls", "启用 TLS", "checkbox", False),
            field("timeout_ms", "响应超时（毫秒）", "number", 3000),
        ],
    },
    "jlink": {
        "label": "SEGGER J-Link",
        "description": "通过 J-Link 读写芯片内存和寄存器，需安装 J-Link Software。",
        "fields": [
            field("dll_path", "JLinkARM.dll 路径（可选）", default=""),
            field("chip_name", "芯片型号", default="Cortex-M4", required=True),
            field("speed_khz", "SWD/JTAG 速率（kHz）", "number", 4000),
            field("interface", "调试接口", "select", "SWD", options=[{"value": "SWD", "label": "SWD"}, {"value": "JTAG", "label": "JTAG"}]),
            field("timeout_ms", "操作超时（毫秒）", "number", 5000),
        ],
    },
}


# 十进制编解码共用的下拉选项
VALUE_TYPE_OPTIONS = [
    {"value": value, "label": label}
    for value, label in [
        ("uint8", "无符号 8 位整数"),
        ("int8", "有符号 8 位整数"),
        ("uint16", "无符号 16 位整数"),
        ("int16", "有符号 16 位整数"),
        ("uint32", "无符号 32 位整数"),
        ("int32", "有符号 32 位整数"),
        ("float32", "32 位浮点数"),
        ("float64", "64 位浮点数"),
    ]
]
BYTE_ORDER_OPTIONS = [
    {"value": "big", "label": "大端（高字节在前）"},
    {"value": "little", "label": "小端（低字节在前）"},
]


def codec_fields(send_format: str, receive_format: str) -> list[dict[str, Any]]:
    """生成下发编码（downlink）与响应解析（uplink）两组通用字段。

    send_format/receive_format 为该协议的默认格式；数值类型、字节序、缩放、偏移等
    字段通过 depends_on 挂在 decimal 选项上，仅当用户选择“十进制”时才显示。
    """
    decimal_send = {"key": "send_format", "value": "decimal"}
    decimal_receive = {"key": "receive_format", "value": "decimal"}
    return [
        field(
            "send_format", "下发数据格式", "select", send_format,
            options=[
                {"value": "text", "label": "文本指令"},
                {"value": "decimal", "label": "十进制数值 → 二进制"},
                {"value": "json", "label": "JSON 文本"},
            ],
            group="downlink",
        ),
        field("send_type", "数值类型", "select", "uint16", options=VALUE_TYPE_OPTIONS, group="downlink", depends_on=decimal_send),
        field("send_byte_order", "字节序", "select", "big", options=BYTE_ORDER_OPTIONS, group="downlink", depends_on=decimal_send),
        field(
            "send_scale", "下发缩放系数", "number", 1, group="downlink", depends_on=decimal_send,
            help="实际写入值 = 页面十进制输入 × 此系数；多个数值可用逗号分隔。",
        ),
        field(
            "receive_format", "响应解析格式", "select", receive_format,
            options=[
                {"value": "text", "label": "文本"},
                {"value": "decimal", "label": "二进制 → 十进制数值"},
                {"value": "json", "label": "JSON"},
                {"value": "hex", "label": "原始 HEX（诊断）"},
            ],
            group="uplink",
        ),
        field("receive_type", "数值类型", "select", "uint16", options=VALUE_TYPE_OPTIONS, group="uplink", depends_on=decimal_receive),
        field("receive_byte_order", "字节序", "select", "big", options=BYTE_ORDER_OPTIONS, group="uplink", depends_on=decimal_receive),
        field("receive_offset", "起始字节偏移", "number", 0, group="uplink", depends_on=decimal_receive),
        field("receive_length", "解析字节数（0 为全部）", "number", 0, group="uplink", depends_on=decimal_receive),
        field(
            "receive_scale", "响应缩放系数", "number", 1, group="uplink", depends_on=decimal_receive,
            help="页面和断言使用的数值 = 解析值 × 此系数，例如原始值 1200 可缩放为 12.0。",
        ),
    ]


# 给需要编解码的协议统一追加通用字段（CAN 默认十进制二进制帧，其余默认文本）；
# modbus/jlink 走 execute 操作语义，不经过通用编解码，故不追加
for protocol_name, send_default, receive_default in [
    ("serial", "text", "text"),
    ("can", "decimal", "decimal"),
    ("tcp", "text", "text"),
    ("wifi", "text", "text"),
    ("bluetooth", "text", "text"),
    ("mqtt", "text", "text"),
]:
    PROTOCOL_DEFINITIONS[protocol_name]["fields"].extend(codec_fields(send_default, receive_default))


# 各协议的默认连接配置（字段默认值汇总），数据库初始化时写入 protocol_configs 表
DEFAULT_PROTOCOL_CONFIGS = {
    name: {item["key"]: item["default"] for item in definition["fields"]}
    for name, definition in PROTOCOL_DEFINITIONS.items()
}

# 预置通讯项：挂在已有协议类型下、开箱即用（数据库初始化时按名字补建，已有配置不覆盖）。
# 光栅尺 SAD350 按需求封装在 Modbus 协议下，新建一个名为“光栅尺通讯”的通讯项。
PRESET_COMM_ITEMS: dict[str, dict[str, Any]] = {
    "sad350": {
        "label": "光栅尺通讯",
        "protocol": "modbus",
        "config": {**DEFAULT_PROTOCOL_CONFIGS["modbus"], "mode": "sad350", "serial_port": "auto"},
    },
}


# ---------- 通讯项摘要（流程编辑器展示用，不含密码等敏感值） ----------


def _order_text(byte_order: Any) -> str:
    return "小端" if str(byte_order) == "little" else "大端"


def _scale_text(scale: Any) -> str:
    try:
        return "不缩放" if float(scale) == 1 else f"×{scale}"
    except (TypeError, ValueError):
        return f"×{scale}"


def describe_send_codec(config: dict[str, Any]) -> str:
    """下发转换的一句话描述（如“十进制 → uint16 · 大端 · ×10”）。"""
    send_format = str(config.get("send_format", "text"))
    if send_format == "text":
        return "文本"
    if send_format == "json":
        return "JSON"
    if send_format == "decimal":
        return (
            f"十进制 → {config.get('send_type', 'uint16')} · {_order_text(config.get('send_byte_order', 'big'))}"
            f" · {_scale_text(config.get('send_scale', 1))}"
        )
    return send_format


def describe_receive_codec(config: dict[str, Any]) -> str:
    """响应解析的一句话描述（如“二进制 → uint16 · 大端 · 偏移 0 · 全部字节 · 不缩放”）。"""
    receive_format = str(config.get("receive_format") or config.get("response_format", "text"))
    if receive_format == "text":
        return "文本"
    if receive_format == "json":
        return "JSON"
    if receive_format == "hex":
        return "原始 HEX"
    if receive_format == "decimal":
        length = config.get("receive_length", 0)
        return (
            f"二进制 → {config.get('receive_type', 'uint16')} · {_order_text(config.get('receive_byte_order', 'big'))}"
            f" · 偏移 {config.get('receive_offset', 0)} · {length if length else '全部字节'}"
            f" · {_scale_text(config.get('receive_scale', 1))}"
        )
    return receive_format


def _id_text(value: Any) -> str:
    """CAN 仲裁 ID：配置按十进制编辑（兼容旧的 0x 前缀写法），摘要同时给出十六进制。"""
    text = str(value)
    try:
        number = int(text, 16) if text.lower().startswith("0x") else int(text)
    except ValueError:
        return text
    return f"0x{number:X}（{number}）"


def _describe_connection(protocol: str, config: dict[str, Any]) -> str:
    """连接参数的一句话描述，按协议类型挑最关键的几项。"""
    if protocol == "simulator":
        return "内置仿真（无需硬件）"
    if protocol == "serial":
        return f"{config.get('port', '')} @ {config.get('baudrate', 115200)}"
    if protocol == "can":
        parts = [str(config.get("interface", "pcan")), str(config.get("channel", ""))]
        if config.get("bitrate"):
            parts.append(f"{config.get('bitrate')} bit/s")
        parts.append(f"发 ID {_id_text(config.get('arbitration_id', 0))}")
        parts.append(f"收 ID {_id_text(config.get('response_id'))}" if config.get("response_id") else "收 ID 不限")
        return " · ".join(parts)
    if protocol in {"tcp", "wifi"}:
        address = f"{config.get('host', '')}:{config.get('port', '')}"
        if protocol == "wifi" and config.get("network_name"):
            return f"{config.get('network_name')} · {address}"
        return address
    if protocol == "modbus":
        unit = f"从站 {config.get('unit_id', 1)}"
        mode = str(config.get("mode", "tcp"))
        if mode == "rtu":
            return f"Modbus RTU {config.get('serial_port', '')} @ {config.get('baudrate', 9600)} · {unit}"
        if mode == "sad350":
            return (
                f"光栅尺 SAD350 {config.get('serial_port', '')} @ {config.get('baudrate', 9600)}"
                f" · 设备 ID {config.get('unit_id', 1)}"
            )
        return f"Modbus TCP {config.get('host', '')}:{config.get('port', 502)} · {unit}"
    if protocol == "bluetooth":
        return f"BLE {config.get('address', '')}"
    if protocol == "mqtt":
        return (
            f"{config.get('host', '')}:{config.get('port', 1883)}"
            f" · 请求 {config.get('request_topic', '')} · 响应 {config.get('response_topic', '')}"
        )
    if protocol == "jlink":
        return f"J-Link {config.get('interface', 'SWD')} · {config.get('chip_name', '')} · {config.get('speed_khz', 4000)} kHz"
    if protocol == "carvera":
        transport = str(config.get("transport", "simulator"))
        if transport == "serial":
            return f"USB 串口 {config.get('port', '')} @ {config.get('baudrate', 115200)}"
        if transport == "usb":
            serial_no = str(config.get("usb_serial") or "").strip()
            suffix = f"（序列号 {serial_no}）" if serial_no else ""
            return f"USB 直连 {config.get('usb_vid') or '303A'}:{config.get('usb_pid') or '4002'}{suffix}"
        if transport == "tcp":
            return f"WiFi TCP {config.get('host', '')}:{config.get('tcp_port', 2222)}"
        return "内置仿真（无需硬件）"
    # 其他类型：列出连接参数组里非空的普通字段（跳过密码和 JSON 字段）
    items = []
    for item in PROTOCOL_DEFINITIONS.get(protocol, {}).get("fields", []):
        if (
            item["group"] != "connection" or item["type"] in {"password", "json"}
            or item["key"] == "allow_shared" or not config.get(item["key"])
        ):
            continue  # 密码不显示；是否允许多连接共用不算连接参数
        items.append(f"{item['label']} {config[item['key']]}")
    return " · ".join(items)


def describe_comm_config(protocol: str, config: dict[str, Any]) -> dict[str, str]:
    """通讯项摘要：连接参数、下发转换、响应解析各一句话。

    供流程编辑器显示所选通讯项；不使用通用编解码的协议（Modbus、J-Link、Carvera）后两项为空串。
    """
    has_codec = any(item["group"] == "downlink" for item in PROTOCOL_DEFINITIONS.get(protocol, {}).get("fields", []))
    return {
        "connection": _describe_connection(protocol, config),
        "send": describe_send_codec(config) if has_codec else "",
        "receive": describe_receive_codec(config) if has_codec else "",
    }
