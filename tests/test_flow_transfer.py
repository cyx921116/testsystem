"""流程的 Excel 表格导入：表格 → v1 流程定义、模板生成与导入接口。

表格格式见 src/testsystem/flow_table.py 的模块说明（模板的「说明」工作表写的是同一套约定）。
覆盖：表头识别与容错、动作推断与后续动作顺序、期望值类型、协议/通讯项继承、行错误与编译错误的行号映射、
上限与坏文件，以及模板下载 / 表格导入接口（权限、422、通讯项显示名、导入后新建流程并用仿真器跑通）。
"""
from __future__ import annotations

import io
import time
from typing import Any
from urllib.parse import quote

import openpyxl
import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.compiler import compile_script
from testsystem.flow_table import (
    COLUMNS,
    DETAIL_COLUMNS,
    FlowTableError,
    build_definition,
    export_workbook,
    import_table,
    read_workbook,
    template_workbook,
)
from testsystem.utils import attachment_headers

INDEX = {column.key: position for position, column in enumerate(COLUMNS)}
COMM_ITEMS = {"simulator": "simulator", "serial": "serial", "serial_2": "serial", "modbus": "modbus"}
OPERATOR_HINT = "可填：等于、不等于、包含、不包含、正则匹配、大于、大于等于、小于、小于等于、数值区间、为真、存在且非空"


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "flow-table-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    app_module.aging_manager.shutdown()


# ---------- 造表格 ----------


def row(**cells: Any) -> list[Any]:
    """按列名填一行（模板的列顺序），没填的列留空。"""
    values: list[Any] = [""] * len(COLUMNS)
    for key, value in cells.items():
        values[INDEX[key]] = value
    return values


def workbook_bytes(
    main_rows: list[list[Any]], *, before: list[tuple[str, list[list[Any]]]] = (),
    info: list[tuple[str, Any]] | None = None, title: str = "我的流程",
) -> bytes:
    """用 openpyxl 拼一个工作簿：前面可放别的工作表，末尾可附「流程信息」工作表。"""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in before:
        extra = workbook.create_sheet(name)
        for item in rows:
            extra.append(item)
    main = workbook.create_sheet(title)
    for item in main_rows:
        main.append(item)
    if info is not None:
        info_sheet = workbook.create_sheet("流程信息")
        for item in info:
            info_sheet.append(list(item))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def sheet(*rows: list[Any]) -> bytes:
    """模板表头 + 数据行的单表工作簿。"""
    return workbook_bytes([[column.title for column in COLUMNS], *rows])


def build(
    data: bytes, *, comm_items: dict[str, str] = COMM_ITEMS, comm_labels: dict[str, str] | None = None, sheet_name: str | None = None,
):
    return build_definition(read_workbook(data, sheet_name), comm_items, comm_labels)


def check_row(name: str, **cells: Any) -> list[Any]:
    """一行最普通的“发送并判定等于 1”的测试项；cells 里的列覆盖默认值。"""
    defaults: dict[str, Any] = dict(protocol="simulator", data=f"AT+{name}?", save_as="r", operator="等于", expected="1")
    return row(name=name, **{**defaults, **cells})


def start_run(client: TestClient, definition: dict, sn: str) -> str:
    """保存流程、扫码并启动运行，返回运行 ID。"""
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flow_transfer"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


# ---------- 模板 ----------


def test_template_imports_cleanly() -> None:
    """模板自己能被同一套代码解析：示例行全部有效，三种工作表齐全。"""
    result = import_table(template_workbook())
    assert result["valid"] and result["errors"] == [] and result["warnings"] == []
    assert result["sheets"] == ["测试流程"] and result["sheet"] == "测试流程"  # 「流程信息」「说明」不在可切换列表里
    assert result["meta"] == {"name": "示例流程（导入后可以修改）"}
    steps = result["definition"]["steps"]
    assert [step["name"] for step in steps] == [item["name"] for item in result["rows"]]
    assert len(steps) == 8 and [item["row"] for item in result["rows"]] == list(range(2, 10))
    assert steps[0]["actions"] == [
        {"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "device_sn"},
        {"type": "assert", "actual": "${device_sn}", "operator": "equals", "expected": "${sn}"},
    ]
    assert steps[1]["retries"] == 1 and steps[2]["on_fail"] == "continue"
    assert [action["type"] for action in steps[3]["actions"]] == ["request", "extract", "assert"]
    assert steps[3]["actions"][2]["actual"] == "${voltage_num}"
    assert steps[6]["actions"] == [{"type": "sleep", "duration_ms": 500}]
    assert result["definition"] == dict(result["definition"], schema_version=1, variables={})


# ---------- 读表：表头、工作表、容错 ----------


def test_headers_are_matched_by_name_in_any_order() -> None:
    """表头按名字识别：顺序不同、用别名、夹着自定义列、上面有标题行都能读；数字单元格转文本；空行跳过。"""
    result = build(workbook_bytes([
        ["产线测试规范"],
        ["备注", "期望", "命令", "步骤名称", "比较符", "延时", "动作类型", "通讯协议"],
        ["自己写的", 12, "AT+V?", "读电压", "等于", None, None, "内置仿真器"],
        [None] * 8,
        ["", 3.5, "AT+X", "读电压2", "大于", None, None, None],
        ["", None, None, "等待", None, 500, "延时等待", None],
    ]))
    assert result.errors == [] and result.warnings == ["「备注」列不是模板里的列，已忽略"]
    assert [item["row"] for item in result.rows] == [3, 5, 6]  # Excel 行号；第 4 行全空被跳过
    first, second, third = result.definition["steps"]
    assert first["actions"][1] == {"type": "assert", "actual": "last_response", "operator": "equals", "expected": "12"}  # 表里没有「保存为」列
    assert second["actions"][1]["expected"] == 3.5
    assert third["actions"] == [{"type": "sleep", "duration_ms": 500}]


def test_info_sheet_and_sheet_selection() -> None:
    """「流程信息」工作表给出默认值；不指定工作表时取第一张非辅助工作表，指定时按名字取。"""
    header = [column.title for column in COLUMNS]
    data = workbook_bytes(
        [header, check_row("新表")],
        before=[("旧表", [header, check_row("旧表行")])],
        info=[("流程名称", "表格里的流程"), ("产品型号", "TBL-1"), ("工站代码", "ST-01"), ("失败复测次数", 2), ("不认识的项", "x")],
    )
    tables = read_workbook(data)
    assert tables.sheets == ["旧表", "我的流程", "流程信息"] and tables.table.name == "旧表"
    assert tables.meta == {"name": "表格里的流程", "product_model": "TBL-1", "station_code": "ST-01", "max_retests": 2}

    picked = import_table(data, sheet="我的流程", comm_items=COMM_ITEMS)
    assert picked["sheet"] == "我的流程" and picked["rows"][0]["name"] == "新表"
    assert picked["definition"] == dict(picked["definition"], name="表格里的流程", product_model="TBL-1",
                                        station_code="ST-01", max_retests=2)
    with pytest.raises(FlowTableError, match="没有名为"):
        import_table(data, sheet="不存在")


def test_bad_info_values_are_reported_as_generic_errors() -> None:
    """「流程信息」里复测次数不是数字：编译报错，没有对应的表格行。"""
    result = build(workbook_bytes([[column.title for column in COLUMNS], check_row("a")], info=[("失败复测次数", "abc")]))
    assert result.definition is None
    assert len(result.errors) == 1 and result.errors[0]["row"] is None and "max_retests" in result.errors[0]["message"]


def test_merged_cells_read_as_inherited_values() -> None:
    """合并单元格只有左上角有值：下面几行的协议读成空，按“沿用上一行”处理。"""
    workbook = openpyxl.Workbook()
    main = workbook.active
    main.append([column.title for column in COLUMNS])
    main.append(row(name="a", protocol="串口", data="A", save_as="r", operator="等于", expected="1"))
    main.append(row(name="b", data="B", save_as="r", operator="等于", expected="1"))
    column = INDEX["protocol"] + 1
    main.merge_cells(start_row=2, start_column=column, end_row=3, end_column=column)
    buffer = io.BytesIO()
    workbook.save(buffer)
    result = build(buffer.getvalue())
    assert result.errors == [] and [step["protocol"] for step in result.definition["steps"]] == ["serial", "serial"]


def test_unusable_files_raise_table_errors() -> None:
    """不是 xlsx、文件损坏、找不到表头、只有辅助工作表：都是 FlowTableError（接口转成 422）。"""
    with pytest.raises(FlowTableError, match="xlsx"):
        read_workbook(b"not a spreadsheet")
    with pytest.raises(FlowTableError, match="损坏"):
        read_workbook(b"PK\x03\x04" + b"\x00" * 64)
    with pytest.raises(FlowTableError, match="没找到表头"):
        read_workbook(workbook_bytes([["只有一列"]]))
    only_info = openpyxl.Workbook()
    only_info.active.title = "流程信息"
    only_info.active.append(["流程名称", "x"])
    buffer = io.BytesIO()
    only_info.save(buffer)
    with pytest.raises(FlowTableError, match="没有流程表格"):
        read_workbook(buffer.getvalue())


def test_attachment_headers_encode_non_ascii_names() -> None:
    """下载文件名含中文时给 filename*，同时留一个纯 ASCII 的 filename 兜底。"""
    headers = attachment_headers("测试流程导入模板.xlsx", "flow-table-template.xlsx")
    assert headers["Content-Disposition"] == f"attachment; filename=\"flow-table-template.xlsx\"; filename*=UTF-8''{quote('测试流程导入模板.xlsx')}"
    assert attachment_headers("a.txt", "中文 名")["Content-Disposition"].startswith("attachment; filename=\"download\";")


# ---------- 表格 → 定义：动作 ----------


def test_main_action_inference() -> None:
    """「动作」留空时按填了的列推断：发送数据不带后续列是仅发送，带了保存为/判定/提取就是发送并等待响应。"""
    result = build(sheet(
        row(name="只发不等", protocol="simulator", data="AT+START"),
        row(name="等应答", data="AT+V?", save_as="v"),
        row(name="带判定", data="AT+V?", operator="数值区间", expected="11~13"),
        row(name="带提取", data="AT+V?", pattern=r"([\d.]+)", extract_as="n"),
        row(name="设备操作", operation="status", save_as="st"),
        row(name="纯判定", operator="equals", actual="${st}", expected="OK"),
        row(name="打印", print_value="x"),
        row(name="等待接收", action="等待接收", save_as="rx"),
    ))
    assert result.errors == []
    kinds = [[action["type"] for action in step["actions"]] for step in result.definition["steps"]]
    assert kinds == [["send"], ["request"], ["request", "assert"], ["request", "extract"], ["execute"], ["assert"], ["print"], ["receive"]]
    assert result.definition["steps"][5]["actions"] == [{"type": "assert", "actual": "${st}", "operator": "equals", "expected": "OK"}]
    assert result.definition["steps"][7]["actions"] == [{"type": "receive", "save_as": "rx"}]


def test_followups_run_in_fixed_order_and_default_to_latest_variable() -> None:
    """行内顺序固定：主动作 → 文本提数 → 结果断言 → 打印；判定对象留空取本行刚产出的变量（提取存为优先于保存为）。"""
    result = build(sheet(row(
        name="电量", protocol="串口", comm="串口-主板", data="Q", save_as="reply",
        pattern=r"V([\d.]+)", extract_as="voltage", operator="between", expected="3.6~4.2",
        print_value="电压=${voltage}", message="电量异常",
    )), comm_labels={"串口-主板": "serial_2"})
    actions = result.definition["steps"][0]["actions"]
    assert result.errors == []
    assert [action["type"] for action in actions] == ["request", "extract", "assert", "print"]
    assert actions[1] == {"type": "extract", "source": "${reply}", "pattern": r"V([\d.]+)", "variable": "voltage"}
    assert actions[2] == {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [3.6, 4.2], "message": "电量异常"}
    assert actions[3] == {"type": "print", "value": "电压=${voltage}"}


def test_assert_defaults_for_set_extract_and_explicit_actual() -> None:
    """设置变量行判定刚设置的变量；单独提数行判定提取结果；填了判定对象就用填的。"""
    result = build(sheet(
        row(name="设置", protocol="simulator", action="设置变量", variable="count", value="3", operator="大于", expected="2"),
        row(name="提数", action="文本提数", variable="reply", pattern=r"V([\d.]+)", extract_as="voltage", operator="gte", expected="3.6"),
        row(name="指定对象", action="结果断言", actual="${voltage}", operator="为真"),
    ))
    assert result.errors == []
    actions = [step["actions"] for step in result.definition["steps"]]
    assert actions[0] == [{"type": "set", "variable": "count", "value": 3}, {"type": "assert", "actual": "${count}", "operator": "gt", "expected": 2}]
    assert actions[1][0] == {"type": "extract", "source": "${reply}", "pattern": r"V([\d.]+)", "variable": "voltage"}
    assert actions[1][1] == {"type": "assert", "actual": "${voltage}", "operator": "gte", "expected": 3.6}
    assert actions[2] == [{"type": "assert", "actual": "${voltage}", "operator": "truthy"}]


def test_sleep_rows_widen_the_default_timeout() -> None:
    """延时不能超过测试项时限：没填超时按“延时 + 1 秒”放宽（至少 5 秒）；填了就用填的。"""
    result = build(sheet(
        row(name="短", protocol="simulator", action="延时等待", delay="500"),
        row(name="长", action="延时等待", delay="8000"),
        row(name="指定", action="延时等待", delay="8000", timeout_ms="8500"),
    ))
    assert result.errors == [] and [step["timeout_ms"] for step in result.definition["steps"]] == [5000, 9000, 8500]


def test_params_accept_key_value_or_json() -> None:
    """操作参数两种写法；写不对时错误指到「操作参数」列。"""
    result = build(sheet(
        row(name="kv", protocol="modbus", action="设备操作", operation="read_holding_registers", params="address=0，count=2"),
        row(name="json", action="设备操作", operation="x", params='{"address": 5, "note": "A"}'),
    ))
    assert result.errors == []
    assert [step["actions"][0]["params"] for step in result.definition["steps"]] == [{"address": 0, "count": 2}, {"address": 5, "note": "A"}]
    bad = build(sheet(
        row(name="kv", protocol="modbus", action="设备操作", operation="x", params="address 0"),
        row(name="json", action="设备操作", operation="x", params="[1]"),
    ))
    assert [(error["row"], error["column"]) for error in bad.errors] == [(2, "操作参数"), (3, "操作参数")]


# ---------- 表格 → 定义：类型与协议 ----------


def test_expected_value_types() -> None:
    """通讯应答的期望值按文本；设备操作/设置变量行的值按内容解析；json: 前缀强制解析；数值比较转成数值。"""
    result = build(sheet(
        row(name="应答按文本", protocol="simulator", data="A", save_as="a", operator="等于", expected=12),
        row(name="操作按内容", action="设备操作", operation="x", operator="等于", expected="12"),
        row(name="布尔", action="设备操作", operation="x", operator="等于", expected="true"),
        row(name="数组", action="设备操作", operation="x", operator="等于", expected="[1, 2]"),
        row(name="还是文本", action="设备操作", operation="x", operator="equals", expected="OK"),
        row(name="强制文本", action="设备操作", operation="x", operator="等于", expected='"007"'),
        row(name="强制数值", data="B", save_as="b", operator="等于", expected="json:1.5"),
        row(name="数值比较", data="C", save_as="c", operator="大于等于", expected="5"),
        row(name="模板留到运行时", data="D", save_as="d", operator="小于", expected="${limit}"),
    ))
    assert result.errors == []
    expected = [step["actions"][-1]["expected"] for step in result.definition["steps"]]
    assert expected == ["12", 12, True, [1, 2], "OK", "007", 1.5, 5, "${limit}"]

    broken = build(sheet(check_row("坏json", expected="json:{oops")))
    assert broken.definition is None
    assert [(error["row"], error["column"]) for error in broken.errors] == [(2, "期望值")]


def test_between_accepts_common_separators() -> None:
    """区间支持 ~、～、中文逗号和 [下限, 上限]；写不对时错误指到那一行的「期望值」。"""
    texts = ["3.6~4.2", "3.6～4.2", "3.6，4.2", "[3.6, 4.2]", "abc", "1~2~3"]
    result = build(sheet(*[check_row(f"r{index}", operator="数值区间", expected=text) for index, text in enumerate(texts)]))
    assert result.definition is None
    assert [(error["row"], error["column"]) for error in result.errors] == [(6, "期望值"), (7, "期望值")]
    good = build(sheet(*[check_row(f"r{index}", operator="数值区间", expected=text) for index, text in enumerate(texts[:4])]))
    assert [step["actions"][1]["expected"] for step in good.definition["steps"]] == [[3.6, 4.2]] * 4


def test_protocol_and_comm_inherit_from_previous_row() -> None:
    """协议/通讯项留空沿用上一行；通讯项可填显示名并反推协议；协议变了就不再沿用上一行的通讯项。"""
    result = build(sheet(
        row(name="a", protocol="串口", comm="串口-主板", data="A", save_as="r", operator="等于", expected="1"),
        row(name="b", data="B", save_as="r", operator="等于", expected="1"),
        row(name="c", protocol="modbus", data="C", save_as="r", operator="等于", expected="1"),
        row(name="d", comm="serial", data="D", save_as="r", operator="等于", expected="1"),
    ), comm_labels={"串口-主板": "serial_2"})
    assert result.errors == []
    assert [(step["protocol"], step.get("comm")) for step in result.definition["steps"]] == [
        ("serial", "serial_2"), ("serial", "serial_2"), ("modbus", None), ("serial", "serial"),
    ]
    assert result.comm_refs == [{"name": "serial_2", "protocol": "serial", "exists": True}, {"name": "serial", "protocol": "serial", "exists": True}]


def test_first_row_needs_protocol_or_comm() -> None:
    """第一行没有协议也没有通讯项：报错指到「协议」；通讯项在系统里不存在：编译错误换算回这一行的「通讯项」。"""
    first = build(sheet(row(name="a", data="A", save_as="r", operator="等于", expected="1")))
    assert first.errors == [{"row": 2, "column": "协议", "message": "「协议」留空时沿用上一行；这是第一行，请填写协议或通讯项"}]
    unknown = build(sheet(row(name="a", protocol="串口", comm="串口-主板", data="A", save_as="r", operator="等于", expected="1")))
    assert [(error["row"], error["column"]) for error in unknown.errors] == [(2, "通讯项")]
    assert "「串口-主板」不存在" in unknown.errors[0]["message"]


# ---------- 错误收集 ----------


def test_row_errors_carry_sheet_row_and_column() -> None:
    """每行的错误一次性列全，带 Excel 行号和列名；有错误的行不进定义。"""
    result = build(sheet(
        row(name="缺发送数据", protocol="simulator", action="发送并等待响应"),
        row(name="动作不认识", action="飞起来"),
        row(name="判定不认识", data="A", save_as="r", operator="约等于", expected="1"),
        row(name="放不到一起", action="设置变量", variable="v", data="X"),
        row(name="有期望没判定", data="A", save_as="r", expected="1"),
        row(name="", data="A", save_as="r", operator="等于", expected="1"),
        row(name="变量名不合法", data="A", save_as="1bad", operator="等于", expected="1"),
        row(name="超时不是整数", data="A", save_as="r", operator="等于", expected="1", timeout_ms="abc"),
        row(name="协议不认识", protocol="蓝牙5", data="A", save_as="r", operator="等于", expected="1"),
        row(name="失败后不认识", protocol="simulator", data="A", save_as="r", operator="等于", expected="1", on_fail="忽略吧"),
        row(name="只有名字"),
    ))
    assert result.definition is None
    assert [(error["row"], error["column"]) for error in result.errors] == [
        (2, "发送数据"), (3, "动作"), (4, "判定方式"), (5, "发送数据"), (6, "判定方式"), (7, "测试项名称"),
        (8, "保存为"), (9, "超时(ms)"), (10, "协议"), (11, "失败后"), (12, "测试项名称"),
    ]
    assert result.errors[2]["message"] == f"不认识的判定方式「约等于」，{OPERATOR_HINT}"
    assert result.errors[5]["message"] == "这一行填了动作或判定内容，但没有测试项名称"
    assert result.errors[10]["message"] == "这一行没有可识别的内容：请填写发送数据、设备操作、判定方式等至少一列"


def test_compile_errors_are_mapped_back_to_rows() -> None:
    """表格行本身能读、但内容过不了编译（通讯项不存在、正则写错、数值越界、固件不存在）：错误换算回行号和列名。"""
    result = build(sheet(
        row(name="通讯项不存在", protocol="serial", comm="serial_9", data="A", save_as="r", operator="等于", expected="1"),
        row(name="正则写错", data="B", save_as="r", pattern="V([0-9", extract_as="v", operator="等于", expected="1"),
        row(name="超时越界", data="C", save_as="r", operator="等于", expected="1", timeout_ms="3600001"),
        row(name="延时越界", action="延时等待", delay="70000"),
        row(name="固件不存在", action="固件烧录", firmware="no-such-firmware"),
    ))
    assert result.definition is None
    assert [(error["row"], error["column"]) for error in result.errors] == [
        (2, "通讯项"), (3, "提取正则"), (4, "超时(ms)"), (5, "延时(ms)"), (6, "固件"),
    ]
    assert "「serial_9」不存在" in result.errors[0]["message"]  # 后面几行沿用它，但只报这一次
    assert result.errors[1]["message"].startswith("正则无效")
    assert "no-such-firmware" in result.errors[4]["message"]


def test_duplicate_step_ids_are_reported_on_the_second_row() -> None:
    """步骤ID 自定义且重复：编译报“重复”，错误落在后出现的那一行。"""
    result = build(sheet(check_row("a", id="same"), check_row("b", id="same")))
    assert result.definition is None
    assert result.errors == [{"row": 3, "column": "步骤ID", "message": "重复：same"}]


def test_step_limit() -> None:
    """最多 100 行测试项：第 101 行触发整体错误，不返回定义。"""
    rows = [check_row(f"s{index}") for index in range(100)]
    assert len(build(sheet(*rows)).definition["steps"]) == 100
    overflow = build(sheet(*rows, check_row("多出来")))
    assert overflow.definition is None
    assert len(overflow.errors) == 1 and overflow.errors[0]["row"] is None and "101 行" in overflow.errors[0]["message"]


def test_empty_table_is_an_error() -> None:
    """只有表头没有数据行：报“没有测试项”。"""
    result = build(sheet())
    assert result.definition is None and result.errors[0]["message"] == "表格里没有测试项：表头下面要有数据行"


# ---------- 接口 ----------


def test_template_download(admin: TestClient) -> None:
    """模板接口返回 xlsx 附件，内容与列定义一致。"""
    response = admin.get("/api/scripts/import-table/template")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    workbook = openpyxl.load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames == ["测试流程", "流程信息", "说明"]
    assert [cell.value for cell in workbook["测试流程"][1]] == [column.title for column in COLUMNS]


def test_import_table_requires_scripts_feature(admin: TestClient) -> None:
    """操作工没有“流程编排”功能：导入表格是 403；空白模板不含任何数据，登录即可下载。"""
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.post("/api/scripts/import-table", content=template_workbook()).status_code == 403
    assert operator.get("/api/scripts/import-table/template").status_code == 200


def test_import_table_rejects_unusable_uploads(admin: TestClient) -> None:
    """空文件、非 xlsx、指定的工作表不存在：422，提示说明原因。"""
    assert admin.post("/api/scripts/import-table").status_code == 422
    response = admin.post("/api/scripts/import-table", content=b"hello")
    assert response.status_code == 422 and ".xlsx" in response.json()["detail"]
    response = admin.post("/api/scripts/import-table", content=template_workbook(), params={"sheet": "不存在"})
    assert response.status_code == 422 and "不存在" in response.json()["detail"]


def test_import_table_lists_row_errors(admin: TestClient) -> None:
    """能读但有行错误：返回 200、valid=false，errors 带行号列名，不返回定义。"""
    response = admin.post("/api/scripts/import-table", content=sheet(check_row("好的"), check_row("坏的", operator="约等于")))
    assert response.status_code == 200
    payload = response.json()
    assert payload["valid"] is False and payload["definition"] is None
    assert payload["errors"] == [{"row": 3, "column": "判定方式", "message": f"不认识的判定方式「约等于」，{OPERATOR_HINT}"}]
    assert [item["name"] for item in payload["rows"]] == ["好的"]
    assert payload["sheet"] == "我的流程" and payload["sheets"] == ["我的流程"] and payload["meta"] == {}


def test_import_table_resolves_comm_labels_from_config(admin: TestClient) -> None:
    """「通讯项」填通讯配置里的显示名：换成名字，并把引用情况带给前端预览。"""
    created = admin.post("/api/protocols", json={"protocol": "serial", "label": "串口-主板"})
    assert created.status_code == 201, created.text
    comm_name = created.json()["name"]
    data = sheet(row(name="a", comm="串口-主板", data="A", save_as="r", operator="等于", expected="1"))
    payload = admin.post("/api/scripts/import-table", content=data).json()
    assert payload["valid"] is True, payload["errors"]
    assert payload["definition"]["steps"][0]["comm"] == comm_name
    assert payload["comm_items"] == [{"name": comm_name, "protocol": "serial", "exists": True}]


def test_imported_table_runs_on_the_simulator(admin: TestClient) -> None:
    """模板导入 → 新建流程 → 跑一遍：8 个测试项全部通过，打印变量进了报告。"""
    payload = admin.post("/api/scripts/import-table", content=template_workbook()).json()
    assert payload["valid"] is True, payload["errors"]
    run = wait_run_finished(admin, start_run(admin, dict(payload["definition"], name="表格导入流程", product_model="TBL-1"), "TBL-1"))
    assert run["status"] == "PASS"
    assert [item["name"] for item in run["items"]] == [item["name"] for item in payload["rows"]]
    printed = [entry for item in run["items"] for entry in item["prints"]]
    assert printed == [{"label": "电压=${voltage}", "value": "电压=12.0", "attempt": 1}]


def test_disabled_action_is_skipped(admin: TestClient) -> None:
    """屏蔽的动作：不执行（会挂的断言被跳过）、留“已屏蔽”痕迹，其余动作判定不受影响。"""
    definition = {"name": "屏蔽动作流程", "product_model": "MASK-M1", "steps": [{
        "id": "mask_two", "name": "两项", "protocol": "simulator", "timeout_ms": 5000, "on_fail": "stop",
        "actions": [
            {"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "device_sn"},
            {"type": "assert", "actual": "${device_sn}", "operator": "equals", "expected": "MASK-1"},
            # 若这个断言被执行必挂（SN 不是这个值）：它被跳过 → 整项 PASS，即屏蔽生效的直接证据
            {"type": "assert", "actual": "${device_sn}", "operator": "equals", "expected": "不会是它", "disabled": True},
        ],
    }]}
    run = wait_run_finished(admin, start_run(admin, definition, "MASK-1"))
    assert run["status"] == "PASS"
    printed = [entry for item in run["items"] for entry in item["prints"]]
    assert any("已屏蔽" in entry["label"] for entry in printed)


# ---------- Excel 导出（详细格式）：导出 → 再导入 ----------

DETAIL_INDEX = {column.key: position for position, column in enumerate(DETAIL_COLUMNS)}


def detail_flow() -> dict:
    """覆盖 v1 全部动作类型和扩展字段的流程定义（经编译规范化）。"""
    raw = {
        "schema_version": 1, "name": "导出完整流程", "product_model": "PM-1", "station_code": "ST-1",
        "max_retests": 2, "variables": {"limit": 10, "flag": True},
        "steps": [
            {
                "id": "all_actions", "name": "全部动作", "protocol": "simulator", "timeout_ms": 20000,
                "retries": 2, "on_fail": "continue", "retry_ask": True,
                "diagnostic_params": ["monitor:estop", "info:rssi"],
                "actions": [
                    {
                        "type": "request", "data": "AT+V?\r\n", "encoding": "hex", "save_as": "resp",
                        "send_mode": "decimal", "codec": {"send_type": "uint16"},
                        "receive_mode": "fields", "parse": {"header": "AA55", "fields": [{"name": "v", "type": "uint8"}]},
                        "can_id": "0x123",
                    },
                    {"type": "send", "data": {"a": 1}, "encoding": "json", "send_mode": "json"},
                    {"type": "receive", "save_as": "rx", "timeout_ms": 2000, "size": 128},
                    {"type": "execute", "operation": "status", "params": {"a": 1, "b": "x"}, "save_as": "st"},
                    {"type": "read_signals", "signals": ["x_minus", "y_plus"]},
                    {"type": "set", "variable": "count", "value": 3},
                    {"type": "set", "variable": "label", "value": "true"},
                    {"type": "set", "variable": "obj", "value": {"k": [1, True, None]}},
                    {"type": "calc", "variable": "diff", "expression": "abs(${a} - ${b})"},
                    {
                        "type": "extract", "source": "${resp} raw", "pattern": r"V([\d.]+)",
                        "variable": "volt", "group": 1, "value_type": "number",
                    },
                    {"type": "assert", "actual": "${volt}", "operator": "between", "expected": [3.6, 4.2], "message": "电压异常"},
                    {"type": "assert", "actual": "${label}", "operator": "equals", "expected": "true"},
                    {"type": "assert", "actual": "${count}", "operator": "gt", "expected": 2},
                    {"type": "assert", "actual": "last_response", "operator": "truthy"},
                    {"type": "sleep", "duration_ms": 250},
                    {
                        "type": "flash", "firmware": "${fw}", "save_as": "firmware_result", "flasher": "ch1",
                        "serialport": "COM5", "target": "app",
                        "options": {"erase": False, "verify": True, "reset": False, "timeout_ms": 120000},
                        "variables": {"x": 1},
                    },
                    {"type": "print", "value": "${volt}", "label": "电压"},
                    {"type": "confirm", "message": "请确认", "timeout_ms": 30000},
                    {
                        "type": "input", "message": "输入读数", "variable": "manual", "min": 0, "max": 100,
                        "unit": "V", "send_data": "SET ${manual}", "optional_if_set": True, "timeout_ms": 60000,
                    },
                    {"type": "camera_view", "message": "看画面", "host": "192.168.1.5", "timeout_ms": 5000},
                    {
                        "type": "ble_provision", "ssid": "MyWiFi", "password": "secret",
                        "device_name": "MK_1", "device_address": "AA:BB:CC:DD:EE:FF", "save_as": "ble",
                        "options": {"scan_timeout_ms": 5000, "wifi_list": True},
                    },
                    {"type": "assert", "actual": "${resp}", "operator": "equals", "expected": "12", "disabled": True},
                ],
            },
            {
                "id": "typed_values", "name": "类型断言", "protocol": "simulator", "timeout_ms": 5000,
                "retries": 0, "on_fail": "stop",
                "actions": [
                    {"type": "set", "variable": "s", "value": "007"},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": "007"},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": "OK"},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": 12},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": "json:raw"},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": [1, "a"]},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": True},
                    {"type": "assert", "actual": "${s}", "operator": "equals", "expected": "${limit}"},
                ],
            },
            {
                "id": "disabled_step", "name": "屏蔽步骤", "protocol": "simulator", "timeout_ms": 5000,
                "retries": 0, "on_fail": "stop", "disabled": True,
                "actions": [{"type": "sleep", "duration_ms": 1}],
            },
        ],
    }
    return compile_script(raw, comm_items=None, firmware_resolver=lambda name: None)


def edit_exported(data: bytes, edits: dict[tuple[str, int], Any]) -> bytes:
    """把导出工作簿「测试流程」表的 (列 key, 行号) 改成新值，再保存成字节。"""
    workbook = openpyxl.load_workbook(io.BytesIO(data))
    sheet = workbook["测试流程"]
    for (key, row), value in edits.items():
        sheet.cell(row=row, column=DETAIL_INDEX[key] + 1, value=value)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_export_workbook_roundtrip_template_and_layout() -> None:
    """模板导入出的 v1 流程导出成详细表格：三张表齐全、表头与列定义一致，再导入得到同一份定义。"""
    payload = import_table(template_workbook())
    definition = payload["definition"]
    data = export_workbook(definition)
    workbook = openpyxl.load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == ["测试流程", "流程信息", "说明"]
    assert [cell.value for cell in workbook["测试流程"][1]] == [column.title for column in DETAIL_COLUMNS]
    assert workbook["流程信息"]["A1"].value == "流程名称"
    back = import_table(data)
    assert back["valid"] is True and back["errors"] == [] and back["warnings"] == []
    assert back["definition"] == definition


def test_export_workbook_roundtrip_all_actions_and_fields() -> None:
    """全部动作类型、高级字段、屏蔽/询问重测/诊断参数/流程变量导出再导入都不丢。"""
    definition = detail_flow()
    data = export_workbook(definition)
    back = import_table(data, comm_items=None)
    assert back["valid"] is True, back["errors"]
    assert back["definition"] == definition
    assert [row["name"] for row in back["rows"]] == ["全部动作", "类型断言", "屏蔽步骤"]
    assert len(back["rows"]) == 3  # 预览仍按测试项一行一个


def test_export_workbook_roundtrip_finish_actions() -> None:
    """运行收尾动作（finish_actions）随「流程信息」工作表往返：自定义列表与空数组（= 运行结束不执行）都不丢。"""
    definition = detail_flow()
    for value in ([{"type": "execute", "operation": "spindle_off"}, {"type": "execute", "operation": "raw", "params": {"command": "M852"}}], []):
        custom = {**definition, "finish_actions": value}
        back = import_table(export_workbook(custom), comm_items=None)
        assert back["valid"] is True, back["errors"]
        assert back["definition"] == custom
    info_rows = {row[0].value: row[1].value for row in openpyxl.load_workbook(
        io.BytesIO(export_workbook({**definition, "finish_actions": []})),
    )["流程信息"].iter_rows(min_row=2)}
    assert info_rows["运行收尾动作"] == "[]"  # 空数组必须原样导出，不能和「没写」混同


def test_bad_finish_actions_reported_as_generic_error() -> None:
    """「流程信息」里运行收尾动作不是合法 JSON 数组：编译报错，没有对应的表格行。"""
    result = build(workbook_bytes([[column.title for column in COLUMNS], check_row("a")], info=[("运行收尾动作", "[{")]))
    assert result.definition is None
    assert len(result.errors) == 1 and result.errors[0]["row"] is None and "finish_actions" in result.errors[0]["message"]


def test_export_workbook_rejects_v2_and_empty() -> None:
    """控制流 v2 和不含测试项的定义不能导出 Excel。"""
    with pytest.raises(FlowTableError, match="控制流"):
        export_workbook({"schema_version": 2, "name": "x", "product_model": "p", "steps": []})
    with pytest.raises(FlowTableError, match="没有测试项"):
        export_workbook({"schema_version": 1, "name": "x", "product_model": "p", "steps": []})


def test_detail_export_import_reports_row_and_column_errors() -> None:
    """详细表格里改坏一行：错误带 Excel 行号与列名；编译错误也映射回对应行和列。"""
    definition = detail_flow()
    data = export_workbook(definition)
    bad_action = edit_exported(data, {("action", 2): "飞起来"})
    result = import_table(bad_action, comm_items=None)
    assert result["valid"] is False and result["definition"] is None
    assert result["errors"][0]["row"] == 2 and result["errors"][0]["column"] == "动作"
    bad_timeout = edit_exported(data, {("timeout_ms", 2): 3600001})
    result = import_table(bad_timeout, comm_items=None)
    assert result["valid"] is False
    assert any(error["row"] == 2 and error["column"] == "超时(ms)" for error in result["errors"])
    bad_first = edit_exported(data, {("protocol", 2): "不存在的协议"})
    result = import_table(bad_first, comm_items=None)
    assert result["errors"][0]["row"] == 2 and result["errors"][0]["column"] == "协议"


def test_export_table_endpoints(admin: TestClient) -> None:
    """导出接口：按已保存流程导出，或直接导出编辑器里的草稿；v2 / 校验失败 422；操作工不能 POST。"""
    definition = dict(import_table(template_workbook())["definition"], name="导出接口测试", product_model="PM-1")
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flow_transfer"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    saved = admin.get(f"/api/scripts/{script_id}").json()["definition"]

    response = admin.get(f"/api/scripts/{script_id}/export-table")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    assert import_table(response.content, comm_items=None)["definition"] == saved

    draft = admin.post("/api/scripts/export-table", json={"definition": definition})
    assert draft.status_code == 200
    assert import_table(draft.content, comm_items=None)["definition"] == saved

    v2 = {
        "schema_version": 2, "name": "控制流", "product_model": "PM-1", "variables": {}, "subflows": {},
        "steps": [{"id": "t1", "name": "测试项", "type": "test", "on_fail": "stop", "protocol": "simulator",
                   "timeout_ms": 5000, "retries": 0, "actions": [{"type": "sleep", "duration_ms": 1}]}],
    }
    v2_created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flow_transfer"}, json={"definition": v2})
    assert v2_created.status_code == 201, v2_created.text
    v2_export = admin.get(f"/api/scripts/{v2_created.json()['id']}/export-table")
    assert v2_export.status_code == 422 and "v1" in v2_export.json()["detail"]
    assert admin.post("/api/scripts/export-table", json={"definition": v2}).status_code == 422

    invalid = {"schema_version": 1, "name": "坏流程", "product_model": "PM-1", "steps": [{"id": "s1", "name": "x", "protocol": "simulator", "actions": []}]}
    bad_export = admin.post("/api/scripts/export-table", json={"definition": invalid})
    assert bad_export.status_code == 422 and "errors" in bad_export.json()["detail"]
    assert admin.get("/api/scripts/999999/export-table").status_code == 404

    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.post("/api/scripts/export-table", json={"definition": definition}).status_code == 403
