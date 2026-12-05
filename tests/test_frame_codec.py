"""结构化帧的组帧 / 拆帧，以及测试项动作里的数据转换设置（下发格式 / 响应解析 / CAN ID）。

对应的使用场景：设备通讯是二进制帧（帧头 + 几个不同类型的字段 + 校验），
测试项里直接按字段填十进制数，由系统转成字节；响应按字段拆成命名数值供断言使用。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import crc16
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.data_codec import (
    CRC16_ALGORITHMS,
    DataCodecError,
    build_frame,
    decode_payload,
    encode_payload,
    parse_frame,
    validate_frame_spec,
    validate_parse_spec,
)
from testsystem.database import Database

# 方案里的示例：帧头 AA 55 + 命令 uint16（变量）+ 电压 int16 ×10 + 累加和校验
DEMO_FRAME = {
    "fields": [
        {"type": "hex", "value": "AA 55"},
        {"type": "uint16", "value": "${cmd}"},
        {"type": "int16", "value": 12.3, "scale": 10},
        {"type": "checksum", "algorithm": "sum8"},
    ]
}


def v1_script(actions: list[dict], protocol: str = "serial") -> dict:
    """单个测试项的 v1 步骤式流程。"""
    return {
        "schema_version": 1,
        "name": "结构化帧测试流程",
        "product_model": "FRAME-1",
        "variables": {},
        "steps": [{
            "id": "frame", "name": "读取状态", "protocol": protocol, "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": actions,
        }],
    }


# ---------- 组帧 ----------


def test_build_frame_packs_fields_and_appends_checksum() -> None:
    """字段按顺序打包，变量按上下文解析，校验字段根据前面的字节自动计算。"""
    assert build_frame(DEMO_FRAME, {"cmd": 1}) == bytes.fromhex("AA550001007B7B")
    assert build_frame(DEMO_FRAME, {"cmd": 2}).hex(" ").upper() == "AA 55 00 02 00 7B 7C"


@pytest.mark.parametrize(
    ("kind", "byte_order", "value", "scale", "expected"),
    [
        ("uint8", "big", 200, 1, "C8"),
        ("int8", "big", -56, 1, "C8"),
        ("uint16", "little", 4660, 1, "34 12"),
        ("uint16", "big", 4660, 1, "12 34"),
        ("int16", "big", -100, 1, "FF 9C"),
        ("uint32", "big", 4660, 1, "00 00 12 34"),
        ("int32", "little", -2, 1, "FE FF FF FF"),
        ("float32", "big", 1.5, 1, "3F C0 00 00"),
        ("float64", "big", 1.5, 1, "3F F8 00 00 00 00 00 00"),
        ("int16", "big", 12.3, 10, "00 7B"),  # 缩放后必须是整数
    ],
)
def test_build_frame_supports_each_numeric_type(kind: str, byte_order: str, value, scale, expected: str) -> None:
    frame = {"fields": [{"type": kind, "value": value, "byte_order": byte_order, "scale": scale}]}
    assert build_frame(frame, {}).hex(" ").upper() == expected


def test_checksum_algorithms_match_known_vectors() -> None:
    """CRC16 各变体与标准校验值一致（"123456789"），并与 Carvera 驱动共用的 crc16 结果相同。"""
    data = b"123456789"
    expected = {"crc16_modbus": "4B 37", "crc16_xmodem": "31 C3", "crc16_ccitt_false": "29 B1", "crc16_arc": "BB 3D"}
    for algorithm, checksum in expected.items():
        frame = {"fields": [{"type": "hex", "value": data.hex()}, {"type": "checksum", "algorithm": algorithm}]}
        built = build_frame(frame, {})
        assert built.hex(" ").upper() == f"{data.hex(' ').upper()} {checksum}", algorithm
        assert built[-2:] == crc16(data, CRC16_ALGORITHMS[algorithm]).to_bytes(2, "big")
    little = {"fields": [
        {"type": "hex", "value": data.hex()}, {"type": "checksum", "algorithm": "crc16_modbus", "byte_order": "little"},
    ]}
    assert build_frame(little, {})[-2:].hex(" ").upper() == "37 4B"


def test_sum8_xor8_and_length_fields() -> None:
    frame = {"fields": [
        {"type": "hex", "value": "31 32 33 34 35 36 37 38 39"},
        {"type": "checksum", "algorithm": "sum8"},
    ]}
    assert build_frame(frame, {})[-1:] == b"\xDD"  # 49+50+…+57 = 477 → 0xDD
    frame["fields"][1] = {"type": "checksum", "algorithm": "xor8"}
    assert build_frame(frame, {})[-1:] == b"\x31"
    # 长度字段：从 from（这里是帧头之后）到当前为止的字节数
    length_frame = {"fields": [
        {"type": "hex", "value": "AA 55"},
        {"type": "uint8", "value": 1},
        {"type": "uint16", "value": 513},
        {"type": "length", "from": 2},
    ]}
    assert build_frame(length_frame, {}).hex(" ").upper() == "AA 55 01 02 01 03"


def test_checksum_can_skip_header_bytes() -> None:
    """校验从 from 指定的字节开始算（常见协议：帧头不参与校验）。"""
    frame = {"fields": [
        {"type": "hex", "value": "AA 55"},
        {"type": "uint16", "value": 1},
        {"type": "checksum", "algorithm": "crc16_modbus", "from": 2},
    ]}
    built = build_frame(frame, {})
    assert built[:4] == bytes.fromhex("AA550001")
    assert built[4:] == crc16(bytes.fromhex("0001"), "modbus").to_bytes(2, "big")


def test_build_frame_resolves_variables_and_reports_undefined() -> None:
    frame = {"fields": [{"type": "uint16", "value": "${cmd}"}, {"type": "uint16", "value": "${a.b}"}]}
    assert build_frame(frame, {"cmd": 7, "a": {"b": 9}}) == bytes.fromhex("00070009")
    # 变量未定义：明确报错，而不是留空拼出一个错的帧
    with pytest.raises(DataCodecError, match="引用的变量 cmd 未定义"):
        build_frame(frame, {})
    with pytest.raises(DataCodecError, match="引用的变量 a.b 未定义"):
        build_frame(frame, {"cmd": 1})


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ([], "至少需要一个字段"),
        ([{"type": "uint8", "value": 300}], "超出 uint8 可表示范围"),
        ([{"type": "uint8", "value": 1.5}], "不能保存非整数"),
        ([{"type": "uint8", "value": "abc"}], "仅支持十进制数值"),
        ([{"type": "uint8"}], "的值不能为空"),
        ([{"type": "uint24", "value": 1}], "字段类型不支持"),
        ([{"type": "hex", "value": "ABC"}], "不是合法的 HEX"),
        ([{"type": "hex", "value": "GG"}], "不是合法的 HEX"),
        ([{"type": "uint8", "value": 1, "scale": "x"}], "数值缩放系数无效"),
        ([{"type": "uint8", "value": 1, "byte_order": "middle"}], "字节序仅支持"),
        ([{"type": "checksum", "algorithm": "sum8"}], "超出它前面可用的 0 个字节"),
        ([{"type": "hex", "value": "AA"}, {"type": "checksum", "algorithm": "md5"}], "不支持的校验算法"),
        ([{"type": "hex", "value": "AA"}, {"type": "length", "from": 5}], "起始字节 5 超出"),
        ([{"type": "uint16", "value": "1,2"}], "只能填一个数值"),
        ("not-a-list", "至少需要一个字段"),
    ],
)
def test_build_frame_rejects_invalid_input(fields, message: str) -> None:
    with pytest.raises(DataCodecError, match=message):
        build_frame({"fields": fields}, {})


# ---------- 拆帧 ----------


def parse_spec(**overrides) -> dict:
    spec = {
        "header": "AA 55",
        "checksum": {"algorithm": "crc16_modbus", "from": 2},
        "fields": [
            {"name": "cmd", "type": "uint16"},
            {"name": "voltage", "type": "int16", "scale": 0.1},
        ],
    }
    spec.update(overrides)
    return spec


def test_parse_frame_checks_header_and_checksum_then_extracts_fields() -> None:
    """拆帧结果：各字段按名字取值（位置默认紧接上一个字段），另带原始 HEX。"""
    request = build_frame(DEMO_FRAME, {"cmd": 1})
    result = parse_frame(request, {"header": "AA 55", "fields": [
        {"name": "cmd", "type": "uint16"},
        {"name": "voltage", "type": "int16", "scale": 0.1},
        {"name": "checksum", "type": "uint8"},
    ]})
    assert result == {
        "cmd": 1,
        "voltage": pytest.approx(12.3),  # 123 × 0.1 按十进制相乘，不产生 12.300000000000001
        "checksum": 123,
        "raw_hex": "AA 55 00 01 00 7B 7B",
    }
    assert result["voltage"] == 12.3

    payload = bytes.fromhex("00020014")  # 命令 2，电压原始值 20
    response = bytes.fromhex("AA55") + payload + crc16(payload, "modbus").to_bytes(2, "big")
    parsed = parse_frame(response, parse_spec())
    assert parsed == {"cmd": 2, "voltage": 2.0, "raw_hex": response.hex(" ").upper()}


def test_parse_frame_supports_absolute_offsets_byte_orders_and_floats() -> None:
    data = bytes.fromhex("FFFF" "0200" "3FC00000" "FE FF FF FF" "3412")
    spec = {"fields": [
        {"name": "count", "type": "uint16", "offset": 2, "byte_order": "little"},
        {"name": "ratio", "type": "float32"},  # 未填位置：紧接上一个字段
        {"name": "delta", "type": "int32", "byte_order": "little"},
        {"name": "tail", "type": "uint16", "offset": 0},  # 绝对位置，可以回头取帧头里的值
        {"name": "value", "type": "uint16", "offset": 12, "byte_order": "little"},
    ]}
    assert parse_frame(data, spec) == {"count": 2, "ratio": 1.5, "delta": -2, "tail": 65535, "value": 4660, "raw_hex": data.hex(" ").upper()}


def test_parse_frame_rejects_wrong_header_checksum_and_overrun() -> None:
    good = build_frame({"fields": [
        {"type": "hex", "value": "AA 55"}, {"type": "uint8", "value": 9}, {"type": "checksum", "algorithm": "xor8", "from": 2},
    ]}, {})
    spec = {"header": "AA 55", "checksum": {"algorithm": "xor8", "from": 2}, "fields": [{"name": "code", "type": "uint8"}]}
    assert parse_frame(good, spec) == {"code": 9, "raw_hex": good.hex(" ").upper()}

    with pytest.raises(DataCodecError, match=r"响应帧头不符：期望 AA 55，实际 55 AA"):
        parse_frame(bytes.fromhex("55AA0955"), spec)
    # 校验不符：给出计算值与帧内值
    with pytest.raises(DataCodecError, match=r"响应校验不符：按 xor8 计算得 09，帧内为 55"):
        parse_frame(bytes.fromhex("AA550955"), spec)
    # 校验位置为帧尾（offset = -1 默认）
    with pytest.raises(DataCodecError, match="响应校验不符"):
        parse_frame(bytes.fromhex("AA550955"), {"checksum": {"algorithm": "sum8"}, "fields": [{"name": "a", "type": "uint8", "offset": 2}]})
    # 字段超出响应长度
    with pytest.raises(DataCodecError, match=r"字段 code 超出响应长度：位置 2 需要 2 字节，实际共 3 字节"):
        parse_frame(bytes.fromhex("AA5509"), {"header": "AA 55", "fields": [{"name": "code", "type": "uint16"}]})
    with pytest.raises(DataCodecError, match="没有收到数据"):
        parse_frame(b"", {"fields": [{"name": "a", "type": "uint8"}]})
    with pytest.raises(DataCodecError, match="至少需要一个字段"):
        parse_frame(b"\x01", {"fields": []})
    with pytest.raises(DataCodecError, match="校验字节的位置 5 超出响应长度 2"):
        parse_frame(b"\x01\x02", {"checksum": {"algorithm": "crc16_modbus", "offset": 5}, "fields": [{"name": "a", "type": "uint8"}]})


def test_parse_frame_validates_its_spec() -> None:
    with pytest.raises(DataCodecError, match=r"steps\[0\].actions\[0\].parse\.fields\[0\]\.name 需以字母"):
        validate_parse_spec({"fields": [{"name": "1a", "type": "uint8"}]}, "steps[0].actions[0].parse")
    with pytest.raises(DataCodecError, match="不能用 raw_hex"):
        validate_parse_spec({"fields": [{"name": "raw_hex", "type": "uint8"}]}, "p")
    with pytest.raises(DataCodecError, match=r"p\.checksum\.algorithm 不支持"):
        validate_parse_spec({"checksum": {"algorithm": "md5"}, "fields": [{"name": "a", "type": "uint8"}]}, "p")
    with pytest.raises(DataCodecError, match=r"p\.header（帧头）不是合法的 HEX"):
        validate_parse_spec({"header": "XYZ", "fields": [{"name": "a", "type": "uint8"}]}, "p")
    with pytest.raises(DataCodecError, match=r"p\.fields\[0\]\.type 不支持"):
        validate_parse_spec({"fields": [{"name": "a", "type": "hex"}]}, "p")
    with pytest.raises(DataCodecError, match=r"p\.fields\[0\]\.scale 无效"):
        validate_parse_spec({"fields": [{"name": "a", "type": "uint8", "scale": "abc"}]}, "p")
    with pytest.raises(DataCodecError, match=r"p\.fields\[0\]\.offset（字节位置）必须是非负整数"):
        validate_parse_spec({"fields": [{"name": "a", "type": "uint8", "offset": -1}]}, "p")
    validate_parse_spec(parse_spec(), "p")  # 合法规则不报错


def test_validate_frame_spec_tries_fixed_values_but_skips_templates() -> None:
    """固定值保存时就试算，提前暴露超范围；${变量} 留到运行时。"""
    validate_frame_spec(DEMO_FRAME, "f")
    validate_frame_spec({"fields": [{"type": "uint8", "value": "${any}"}, {"type": "uint8", "value": 300, "scale": 0}]}, "f")
    with pytest.raises(DataCodecError, match=r"f\.fields\[1\]（第 2 个字段）：uint8 不能保存非整数：1\.5"):
        validate_frame_spec({"fields": [{"type": "hex", "value": "AA"}, {"type": "uint8", "value": 1.5}]}, "f")
    with pytest.raises(DataCodecError, match=r"f\.fields\[0\]\.algorithm 不支持"):
        validate_frame_spec({"fields": [{"type": "checksum", "algorithm": "md5"}]}, "f")
    with pytest.raises(DataCodecError, match=r"f\.fields\[0\]\.value 不能为空"):
        validate_frame_spec({"fields": [{"type": "uint8", "value": " "}]}, "f")
    with pytest.raises(DataCodecError, match="f 至少需要一个字段"):
        validate_frame_spec({"fields": []}, "f")
    with pytest.raises(DataCodecError, match="f 最多 64 个字段"):
        validate_frame_spec({"fields": [{"type": "uint8", "value": 1}] * 65}, "f")


# ---------- 编解码入口的 bytes 直通与内部 raw 格式 ----------


def test_bytes_pass_through_encoder_and_raw_decoder() -> None:
    frame = bytes.fromhex("AA550001007B7B")
    # 已拼好的帧原样发出，不再按文本编码
    assert encode_payload(frame, {"send_format": "text"}, "text") == frame
    assert encode_payload(bytearray(frame), {"send_format": "decimal"}) == frame
    assert decode_payload(frame, {"receive_format": "raw"}) == frame


# ---------- 编译器：动作里的数据转换设置 ----------


def test_compiler_accepts_transfer_settings_and_rejects_bad_ones() -> None:
    action = {
        "type": "request", "data": "1,2", "send_mode": "decimal", "receive_mode": "decimal", "save_as": "value",
        "codec": {
            "send_type": "uint8", "send_byte_order": "little", "send_scale": 1,
            "receive_type": "int16", "receive_byte_order": "big", "receive_offset": 1, "receive_length": 2, "receive_scale": 0.1,
        },
    }
    compiled = compile_script(v1_script([action]))
    assert compiled["steps"][0]["actions"] == [action]

    frame_action = {
        "type": "request", "send_mode": "frame", "frame": DEMO_FRAME, "receive_mode": "fields",
        "parse": parse_spec(), "save_as": "resp",
    }
    assert compile_script(v1_script([frame_action]))["steps"][0]["actions"] == [frame_action]

    errors = [
        ({"type": "request", "data": 1, "send_mode": "bits"}, r"send_mode 不支持：'bits'"),
        ({"type": "request", "data": 1, "receive_mode": "raw"}, r"receive_mode 不支持：'raw'"),
        ({"type": "send", "data": 1, "receive_mode": "hex"}, "receive_mode 无效：仅发送动作没有响应"),
        ({"type": "receive", "save_as": "x", "send_mode": "decimal"}, "send_mode 无效：等待接收动作不发送数据"),
        ({"type": "request", "data": 1, "codec": "uint8"}, "codec 必须是 JSON 对象"),
        ({"type": "request", "data": 1, "codec": {"send_type": "uint8", "colour": "red"}}, "codec 含不支持的设置项：colour"),
        ({"type": "request", "data": 1, "send_mode": "decimal", "codec": {"send_type": "uint24"}}, r"codec 不支持的数据类型：uint24"),
        ({"type": "request", "data": 1, "receive_mode": "decimal", "codec": {"receive_offset": -1}}, "codec 响应偏移必须是非负整数"),
        ({"type": "request", "send_mode": "frame", "frame": {"fields": []}}, r"frame 至少需要一个字段"),
        ({"type": "request", "send_mode": "frame", "frame": {"fields": [{"type": "uint8", "value": 300}]}}, r"frame\.fields\[0\]"),
        ({"type": "request", "data": 1, "receive_mode": "fields", "parse": {"fields": [{"name": "1", "type": "uint8"}]}}, r"parse\.fields\[0\]\.name"),
    ]
    for bad, message in errors:
        with pytest.raises(ScriptValidationError, match=message):
            compile_script(v1_script([bad]))
    # 结构化帧不填 data 也能保存（发送内容由字段表生成）
    with pytest.raises(ScriptValidationError, match="data 不能为空"):
        compile_script(v1_script([{"type": "request"}]))


def test_compiler_validates_can_ids_per_action() -> None:
    ok = {"type": "request", "data": "1", "can_id": "0x702", "response_id": "1801", "save_as": "x"}
    assert compile_script(v1_script([ok], protocol="can"))["steps"][0]["actions"] == [ok]
    for key, message in (("can_id", "can_id（发送 ID）"), ("response_id", "response_id（响应 ID）")):
        with pytest.raises(ScriptValidationError, match=f"{message} 必须是十进制整数"):
            compile_script(v1_script([{"type": "request", "data": 1, key: "abc", "save_as": "x"}], protocol="can"))
        with pytest.raises(ScriptValidationError, match=f"{message} 超出 CAN 仲裁 ID 范围"):
            compile_script(v1_script([{"type": "request", "data": 1, key: "0x20000000", "save_as": "x"}], protocol="can"))
    # CAN ID 只在 CAN 协议下校验
    compile_script(v1_script([{"type": "request", "data": 1, "can_id": "abc", "save_as": "x"}], protocol="serial"))


def test_control_flow_nodes_get_the_same_transfer_validation() -> None:
    """v2 控制流的测试节点同样校验（含嵌套在循环里的节点）。"""
    node = {
        "type": "test", "id": "n1", "name": "节点", "protocol": "can", "on_fail": "stop",
        "actions": [{"type": "request", "data": "1", "can_id": "0x1FFFFFFF", "save_as": "x"}],
    }
    definition = {"schema_version": 2, "name": "控制流", "product_model": "CF", "variables": {}, "subflows": {}, "steps": [node]}
    assert compile_script(definition)["steps"][0]["actions"][0]["can_id"] == "0x1FFFFFFF"
    definition["steps"] = [{"type": "loop", "id": "loop", "name": "循环", "count": 2, "steps": [{**node, "actions": [{**node["actions"][0], "can_id": "-1"}]}]}]
    with pytest.raises(ScriptValidationError, match="can_id（发送 ID） 超出 CAN 仲裁 ID 范围"):
        compile_script(definition)


# ---------- 预览接口 ----------


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "frame-preview.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    return client


def test_frame_preview_returns_hex_or_reason(admin: TestClient) -> None:
    preview = admin.post("/api/comm/frame-preview", json={"frame": DEMO_FRAME, "variables": {"cmd": 1}})
    assert preview.status_code == 200, preview.text
    assert preview.json() == {"hex": "AA 55 00 01 00 7B 7B", "length": 7, "error": ""}

    missing = admin.post("/api/comm/frame-preview", json={"frame": DEMO_FRAME, "variables": {}})
    assert missing.status_code == 200
    # 变量没给示例值：返回原因（字段未命名时按序号称呼），而不是报错
    assert missing.json() == {"hex": "", "length": 0, "error": "第 2 个字段引用的变量 cmd 未定义"}

    broken = admin.post("/api/comm/frame-preview", json={"frame": {"fields": [{"type": "uint8", "value": 300}]}})
    assert broken.json()["hex"] == ""
    assert "超出 uint8 可表示范围" in broken.json()["error"]

    unauthenticated = TestClient(app_module.app)
    assert unauthenticated.post("/api/comm/frame-preview", json={"frame": DEMO_FRAME}).status_code == 401
