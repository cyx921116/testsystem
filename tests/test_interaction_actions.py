"""“人工确认” / “人工输入数值”动作：流程跑到这里暂停，等员工在弹窗上操作。

对应的使用场景：
- 打开红灯 / 蜂鸣器后，要人看到或听到才继续下一项（confirm：弹窗只等确认）；
- 校准时把外部仪表读到的数填进去，下发给下位机（input：存变量，可选直接下发，可选范围校验）。
"""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import executor as executor_module
from testsystem.aging import AgingError, extract_steps
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.executor import StepFailure
from testsystem.protocols import ProtocolError, SimulatorProtocol


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "interaction-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    # 收尾：没处理完的交互按终止唤醒（执行线程在等待里，不唤醒会卡死后续测试与进程退出）
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        time.sleep(0.05)


def step(step_id: str, name: str, actions: list[dict], timeout_ms: int = 5000, retries: int = 0) -> dict:
    return {
        "id": step_id,
        "name": name,
        "protocol": "simulator",
        "timeout_ms": timeout_ms,
        "retries": retries,
        "on_fail": "stop",
        "actions": actions,
    }


def v1_script(steps: list[dict], name: str = "人工交互演示流程") -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "INTERACT-100",
        "variables": {},
        "steps": steps,
    }


def create_script(client: TestClient, definition: dict) -> int:
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_interaction_actions"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def start_run(client: TestClient, script_id: int, sn: str, ask_on_fail: bool = False) -> dict:
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200 and scan.json()["can_start"] is True, scan.text
    payload: dict = {"sn": sn, "script_id": script_id}
    if ask_on_fail:
        payload["ask_on_fail"] = True
    started = client.post("/api/test-runs", json=payload)
    assert started.status_code == 201, started.text
    return started.json()


def get_run(client: TestClient, run_id: str) -> dict:
    response = client.get(f"/api/test-runs/{run_id}")
    assert response.status_code == 200, response.text
    return response.json()


def wait_for_interaction(client: TestClient, run_id: str) -> dict:
    """轮询到运行登记了待处理的弹窗为止（超时 5 秒）；运行先结束则直接失败。"""
    deadline = time.monotonic() + 5
    run = get_run(client, run_id)
    while time.monotonic() < deadline:
        if run["interactions"]:
            return run
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
        run = get_run(client, run_id)
    raise AssertionError(f"运行未登记人工交互弹窗：{run}")


def wait_for_next_interaction(client: TestClient, run_id: str, previous_id: str) -> dict:
    """轮询到运行登记了一个新的弹窗（与上一个 id 不同）为止；运行先结束则直接失败。"""
    deadline = time.monotonic() + 5
    run = get_run(client, run_id)
    while time.monotonic() < deadline:
        fresh = [item for item in run["interactions"] if item["id"] != previous_id]
        if fresh:
            return run
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
        run = get_run(client, run_id)
    raise AssertionError(f"运行未登记新的人工交互弹窗：{run}")


def next_popup(client: TestClient, run_id: str, previous_id: str) -> dict:
    """等下一个弹窗并返回它。按交互 ID 区分：上一次刚受理的那一条在收尾前可能还列在运行详情里，
    慢机器上不能靠“列表非空”判断新一轮弹窗已经出来（否则会把旧弹窗再提交一次，吃到 409）。"""
    return next(
        item for item in wait_for_next_interaction(client, run_id, previous_id)["interactions"]
        if item["id"] != previous_id
    )


def wait_run_finished(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 10
    run = get_run(client, run_id)
    while time.monotonic() < deadline and run["status"] == "RUNNING":
        time.sleep(0.05)
        run = get_run(client, run_id)
    assert run["status"] != "RUNNING", f"运行未在预期时间内结束：{run}"
    return run


def respond(client: TestClient, run_id: str, interaction: dict, action: str, value=None):
    return client.post(
        f"/api/test-runs/{run_id}/interaction",
        json={"interaction_id": interaction["id"], "action": action, "value": value},
    )


# ---------- 重新测试此测试项 ----------


def test_retry_action_reruns_item_from_start(admin: TestClient) -> None:
    """弹窗点「重新测试此测试项」：当前尝试按失败收场，整项从第一个动作重跑
    （动作重发、弹窗重新弹出），重测不受自动重试预算限制，次数进 attempts 可追溯。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯与蜂鸣器", [
            {"type": "send", "data": "AT+LED=RED,BUZZ=ON"},
            {"type": "confirm", "message": "红灯已亮、蜂鸣器已响，请确认后继续"},
        ]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-RETRY")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["item_path"] == "light"
    # 第一次：操作员判定失败，点「重新测试此测试项」
    retried = respond(admin, run["id"], popup, "retry")
    assert retried.status_code == 200, retried.text
    # 整项从头重跑：send 重发后 confirm 重新弹窗（新交互 id，同一测试项，仍在 RUNNING）
    rerun = wait_for_interaction(admin, run["id"])
    assert len(rerun["interactions"]) == 1
    new_popup = rerun["interactions"][0]
    assert new_popup["id"] != popup["id"] and new_popup["kind"] == "confirm"
    assert new_popup["item_path"] == "light"
    light_running = next(item for item in rerun["items"] if item["item_id"] == "light")
    assert light_running["status"] == "RUNNING"
    # 第二次确认通过：重测成功整项 PASS，尝试次数与重测留痕可追溯
    confirmed = respond(admin, run["id"], rerun["interactions"][0], "confirm")
    assert confirmed.status_code == 200, confirmed.text
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert run["items"][1]["status"] == "PASS"
    light = run["items"][0]
    assert light["status"] == "PASS" and light["attempts"] == 2
    labels = [entry["label"] for entry in light["prints"]]
    assert labels == ["人工确认·重测", "人工确认"]


def test_retry_then_timeout_fails_item(admin: TestClient) -> None:
    """重测后的弹窗超时仍按失败落库：重测不改变超时与判定语义。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认", "timeout_ms": 300}]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-RETRY-2")
    run = wait_for_interaction(admin, run["id"])
    assert respond(admin, run["id"], run["interactions"][0], "retry").status_code == 200
    # 重测后的弹窗无人操作：超时判失败（retries=0，一次失败即落库）
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    light = run["items"][0]
    assert light["status"] == "FAIL"
    assert light["attempts"] == 2 and "超时" in (light["message"] or "")


# ---------- 编译校验 ----------


def test_compile_rejects_invalid_interaction_actions() -> None:
    """缺提示文字、变量名不合法、范围写反、超时越界、字段类型不对：逐项报出字段路径。"""
    bad_cases = [
        ([{"type": "confirm"}], "actions[0].message 不能为空"),
        ([{"type": "confirm", "message": "   "}], "actions[0].message 不能为空"),
        ([{"type": "confirm", "message": "看灯", "timeout_ms": 0}], "actions[0].timeout_ms 必须是 1~3600000"),
        ([{"type": "confirm", "message": "看灯", "timeout_ms": 3600001}], "actions[0].timeout_ms 必须是 1~3600000"),
        ([{"type": "confirm", "message": "看灯", "timeout_ms": "soon"}], "actions[0].timeout_ms 必须是 1~3600000"),
        ([{"type": "input", "message": "填数"}], "actions[0].variable 必须填写合法变量名"),
        ([{"type": "input", "message": "填数", "variable": "1bad"}], "actions[0].variable 必须填写合法变量名"),
        ([{"type": "input", "message": "填数", "variable": "v", "min": 10, "max": 5}], "actions[0].min 不能大于 max"),
        ([{"type": "input", "message": "填数", "variable": "v", "min": "abc"}], "actions[0].min 必须是十进制数值"),
        ([{"type": "input", "message": "填数", "variable": "v", "max": True}], "actions[0].max 必须是十进制数值"),
        ([{"type": "input", "message": "填数", "variable": "v", "unit": 3}], "actions[0].unit 必须是文本"),
        ([{"type": "input", "message": "填数", "variable": "v", "send_data": 5}], "actions[0].send_data 必须是下发命令文本"),
        ([{"type": "input", "message": "可见？", "variable": "v", "input_mode": "boolean"}], "actions[0].input_mode 只能是"),
        ([{"type": "input", "message": "可见？", "variable": "v", "input_mode": True}], "actions[0].input_mode 只能是"),
        # 是 / 否 按钮只会提交 0 和 1：范围把其中一个挡在外面时点了就被拒，保存时直接报错
        ([{"type": "input", "message": "可见？", "variable": "v", "input_mode": "yes_no", "min": 1, "max": 65535}], "actions[0].min / max 需包含 0 和 1"),
        ([{"type": "input", "message": "可见？", "variable": "v", "input_mode": "yes_no", "max": 0.5}], "actions[0].min / max 需包含 0 和 1"),
    ]
    for actions, fragment in bad_cases:
        with pytest.raises(ScriptValidationError) as excinfo:
            compile_script(v1_script([step("s1", "测试项", actions)]))
        assert fragment in str(excinfo.value), f"{actions} 应报「{fragment}」，实际：{excinfo.value.errors}"


def test_compile_normalizes_optional_fields() -> None:
    """可选字段留空即去掉：执行端只认“键存在”，空串混进去会被当成真的限制。"""
    compiled = compile_script(v1_script([step("s1", "测试项", [
        {"type": "confirm", "message": "  看红灯  ", "timeout_ms": ""},
        {"type": "input", "message": "填数", "variable": "v", "min": "", "max": None, "send_data": "   ", "input_mode": "auto"},
        {"type": "input", "message": "填数", "variable": "v", "min": 0, "max": 100, "unit": "V", "send_data": "AT+CAL=${v}", "timeout_ms": 30000},
        {"type": "input", "message": "可见？", "variable": "j", "min": 0, "max": 1, "input_mode": "yes_no"},
    ])]))
    first, second, third, fourth = compiled["steps"][0]["actions"]
    assert first == {"type": "confirm", "message": "看红灯"}
    assert second == {"type": "input", "message": "填数", "variable": "v"}  # input_mode=auto 等于没写
    assert third == {
        "type": "input", "message": "填数", "variable": "v", "min": 0, "max": 100,
        "unit": "V", "send_data": "AT+CAL=${v}", "timeout_ms": 30000,
    }
    assert fourth == {"type": "input", "message": "可见？", "variable": "j", "min": 0, "max": 1, "input_mode": "yes_no"}


# ---------- 人工确认 ----------


def test_confirm_pauses_run_until_operator_confirms(admin: TestClient) -> None:
    """人工确认：运行停在弹窗上不往下走，员工点了确认才继续，确认记录留在测试项的打印输出里。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯与蜂鸣器", [
            {"type": "send", "data": "AT+LED=RED,BUZZ=ON"},
            {"type": "confirm", "message": "红灯已亮、蜂鸣器已响，请确认后继续"},
        ]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0001")
    run = wait_for_interaction(admin, run["id"])
    assert run["status"] == "RUNNING"
    popup = run["interactions"][0]
    assert popup["kind"] == "confirm"
    assert popup["message"] == "红灯已亮、蜂鸣器已响，请确认后继续"
    assert popup["item_path"] == "light"
    assert popup["timeout_ms"] is None  # 没配超时：一直等
    time.sleep(1.0)  # 员工迟迟不点：运行一直停在这一项
    waiting = get_run(admin, run["id"])
    assert waiting["status"] == "RUNNING"
    assert [item["id"] for item in waiting["interactions"]] == [popup["id"]]
    assert waiting["items"][0]["status"] == "RUNNING"
    assert waiting["items"][1]["status"] == "PENDING"

    confirmed = respond(admin, run["id"], popup, "confirm")
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["interactions"] == []
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    light = run["items"][0]
    assert light["status"] == "PASS"
    assert light["prints"] == [{"label": "人工确认", "value": "红灯已亮、蜂鸣器已响，请确认后继续", "attempt": 1}]
    assert run["items"][1]["status"] == "PASS"
    # 确认之后再点一次：交互已处理，409
    assert respond(admin, run["id"], popup, "confirm").status_code == 409


def test_confirm_timeout_fails_item_and_retries_reprompt(admin: TestClient) -> None:
    """配了超时：员工没点就按超时判失败；有重试次数时每次重试重新弹一次窗。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认", "timeout_ms": 300}], retries=1),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0002")
    run = wait_for_interaction(admin, run["id"])
    first_popup = run["interactions"][0]
    assert first_popup["timeout_ms"] == 300
    # 两次尝试（首次 + 1 次重试）各弹一次窗，超时之后旧弹窗不再受理
    deadline = time.monotonic() + 5
    second_popup = None
    while time.monotonic() < deadline:
        current = get_run(admin, run["id"])
        if current["status"] != "RUNNING":
            break
        if current["interactions"] and current["interactions"][0]["id"] != first_popup["id"]:
            second_popup = current["interactions"][0]
            break
        time.sleep(0.05)
    assert second_popup is not None, "重试时应重新登记一次弹窗"
    assert respond(admin, run["id"], first_popup, "confirm").status_code == 409
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    light = run["items"][0]
    assert light["status"] == "FAIL"
    assert light["attempts"] == 2
    assert "人工确认超时" in light["message"] and "300 ms" in light["message"]
    assert run["items"][1]["status"] == "FAIL"
    assert run["items"][1]["message"] == "前序测试失败，本项未执行"


def test_wait_time_not_counted_in_item_timeout(admin: TestClient) -> None:
    """等员工的时间不算设备耗时：测试项时限 1.5 秒，员工 2 秒后才确认，照样通过且耗时很短。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}], timeout_ms=1500),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0003")
    run = wait_for_interaction(admin, run["id"])
    time.sleep(2.0)
    assert get_run(admin, run["id"])["status"] == "RUNNING"  # 没有人工交互超时配置：等再久也不判超时
    assert respond(admin, run["id"], run["interactions"][0], "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]
    assert run["items"][0]["duration_ms"] < 1000


# ---------- 人工输入数值 ----------


def test_input_validates_range_stores_variable_and_sends_data(admin: TestClient, monkeypatch) -> None:
    """人工输入：范围外的值不许提交（弹窗继续等），范围内的存进变量并按命令模板下发。"""
    sent: list = []
    monkeypatch.setattr(SimulatorProtocol, "send", lambda self, data, encoding=None, options=None: sent.append(data))
    database = app_module.database
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'simulator'",
        (json.dumps({"responses": {"AT+VERIFY=12.5": "CAL:12.5"}}),),
    )
    script_id = create_script(admin, v1_script([
        step("cal", "校准电压", [
            {"type": "input", "message": "请输入外部仪表读到的电压", "variable": "cal_voltage", "unit": "V",
             "min": 0, "max": 100, "send_data": "AT+CAL=${cal_voltage}"},
            # 后续动作引用员工输入的值：也可以不配 send_data，改用后面的「发送并等待响应」下发
            {"type": "request", "data": "AT+VERIFY=${cal_voltage}", "save_as": "reply"},
            {"type": "assert", "actual": "${reply}", "operator": "equals", "expected": "CAL:12.5"},
        ]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0004")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "input"
    assert (popup["unit"], popup["min"], popup["max"]) == ("V", 0, 100)
    assert sent == []  # 员工提交之前什么都不下发

    below = respond(admin, run["id"], popup, "input", -1)
    assert below.status_code == 422 and "不能小于 0" in below.json()["detail"]
    above = respond(admin, run["id"], popup, "input", 100.5)
    assert above.status_code == 422 and "不能大于 100" in above.json()["detail"]
    assert respond(admin, run["id"], popup, "input", None).status_code == 422  # 没填数
    assert respond(admin, run["id"], popup, "input", "12.5").status_code == 422  # 文本不是数字
    assert sent == []
    # 被拒绝的提交不影响弹窗：它还在等
    assert [item["id"] for item in get_run(admin, run["id"])["interactions"]] == [popup["id"]]

    accepted = respond(admin, run["id"], popup, "input", 12.5)
    assert accepted.status_code == 200, accepted.text
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]
    assert sent == ["AT+CAL=12.5"]  # ${cal_voltage} 替换成员工输入的数值下发
    cal = run["items"][0]
    assert cal["actual"] == "CAL:12.5"
    assert cal["prints"] == [{"label": "cal_voltage", "value": 12.5, "attempt": 1}]


def test_input_integer_is_sent_as_integer(admin: TestClient, monkeypatch) -> None:
    """员工填 5 就下发 5：不能因为接口按小数解析变成 5.0。"""
    sent: list = []
    monkeypatch.setattr(SimulatorProtocol, "send", lambda self, data, encoding=None, options=None: sent.append(data))
    script_id = create_script(admin, v1_script([
        step("cal", "校准", [
            {"type": "input", "message": "请输入校准值", "variable": "offset", "send_data": "AT+OFFSET=${offset}\r\n"},
            {"type": "assert", "actual": "${offset}", "operator": "equals", "expected": 5},
        ]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0005")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["min"] is None and popup["max"] is None and popup["unit"] == ""
    assert respond(admin, run["id"], popup, "input", 5).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]
    assert sent == ["AT+OFFSET=5\r\n"]
    assert run["items"][0]["prints"][0]["value"] == 5


def test_input_yes_no_buttons_submit_zero_or_one(admin: TestClient) -> None:
    """是 / 否 按钮：弹窗描述带 input_mode=yes_no（前端据此显示两个按钮）；点「是」提交 1、点「否」提交 0，
    与员工手输 1 / 0 完全等价——后面的断言照常判断，是=通过、否=失败。"""
    script_id = create_script(admin, v1_script([
        step("laser", "探针激光目视", [
            {"type": "input", "message": "探针前端激光点可见？", "variable": "judge_laser", "min": 0, "max": 1,
             "input_mode": "yes_no"},
            {"type": "assert", "actual": "${judge_laser}", "operator": "equals", "expected": 1},
        ]),
    ]))
    yes = start_run(admin, script_id, "SN-INTER-YES1")
    popup = wait_for_interaction(admin, yes["id"])["interactions"][0]
    assert popup["kind"] == "input" and popup["input_mode"] == "yes_no"
    assert respond(admin, yes["id"], popup, "input", 1).status_code == 200
    run = wait_run_finished(admin, yes["id"])
    assert run["status"] == "PASS", run["items"][0]
    assert run["items"][0]["prints"] == [{"label": "judge_laser", "value": 1, "attempt": 1}]

    no = start_run(admin, script_id, "SN-INTER-NO1")
    popup = wait_for_interaction(admin, no["id"])["interactions"][0]
    assert respond(admin, no["id"], popup, "input", 0).status_code == 200
    run = wait_run_finished(admin, no["id"])
    assert run["status"] == "FAIL"
    assert run["items"][0]["status"] == "FAIL" and run["items"][0]["prints"][0]["value"] == 0


def test_input_popup_passes_input_mode_through(admin: TestClient) -> None:
    """弹窗形式原样透传：显式 number 强制输入框；没配置时为 null（前端按范围 / 单位 / 提示文字自动判断）；
    确认弹窗不带这个字段。"""
    script_id = create_script(admin, v1_script([
        step("forced", "强制数值输入", [
            {"type": "input", "message": "读数是 0.37 吗？", "variable": "meas", "min": 0, "max": 1, "input_mode": "number"},
            {"type": "set", "variable": "done", "value": 1},
        ]),
        step("auto", "自动判断", [
            {"type": "input", "message": "探针前端激光点可见？", "variable": "judge", "min": 0, "max": 1},
            {"type": "set", "variable": "done", "value": 1},
        ]),
        step("confirm_step", "人工确认", [
            {"type": "confirm", "message": "请确认"},
            {"type": "set", "variable": "done", "value": 1},
        ]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-MODE")
    forced = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert forced["input_mode"] == "number"
    assert respond(admin, run["id"], forced, "input", 0.37).status_code == 200
    auto = next_popup(admin, run["id"], forced["id"])
    assert auto["input_mode"] is None
    assert respond(admin, run["id"], auto, "input", 1).status_code == 200
    confirm = next_popup(admin, run["id"], auto["id"])
    assert confirm["kind"] == "confirm" and "input_mode" not in confirm
    assert respond(admin, run["id"], confirm, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"]


# ---------- 终止、误操作与服务停止 ----------


# ---------- 失败后询问是否重测（测试项勾选 retry_ask） ----------


def test_retry_ask_prompts_operator_after_failure(admin: TestClient) -> None:
    """勾「失败后询问是否重测」：断言失败弹 retry_ask——重测=整项重跑（attempts 累计、
    再次失败再次询问），不重测=按失败收场走失败策略；勾选后自动重试预算不再生效。"""
    definition = v1_script([
        {**step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
        ], retries=3), "on_fail": "continue", "retry_ask": True},
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-RETRY-ASK")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "retry_ask" and popup["item_path"] == "check"
    assert "一定会挂" in popup["message"]  # 弹窗带失败原因
    # 第一次：操作员选重测 → 整项重跑 → 再次失败 → 再次询问（重测痕迹在打印输出与收尾 attempts 里）
    assert respond(admin, run["id"], popup, "retry_ask").status_code == 200
    run = wait_for_interaction(admin, run["id"])
    assert run["interactions"][0]["kind"] == "retry_ask"
    assert "一定会挂" in run["interactions"][0]["message"]
    # 第二次：不重测 → 按失败收场，on_fail=continue 后项照常执行
    assert respond(admin, run["id"], run["interactions"][0], "skip").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["item_id"] == "check")
    assert check["status"] == "FAIL" and check["attempts"] == 2 and "一定会挂" in (check["message"] or "")
    assert run["items"][1]["status"] == "PASS"


def test_retry_ask_abort_preserves_original_failure_message(admin: TestClient) -> None:
    """retry_ask 弹窗点「终止测试」：运行仍按人为终止收尾，但该项保留触发弹窗的原始失败原因。"""
    definition = v1_script([
        {**step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂", "message": "原始失败原因XYZ"},
        ]), "on_fail": "stop", "retry_ask": True},
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-RETRY-ABORT")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask"
    assert respond(admin, run["id"], popup, "abort").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL" and run["error"] == "操作员终止了测试"
    check = next(item for item in run["items"] if item["item_id"] == "check")
    after = next(item for item in run["items"] if item["item_id"] == "after")
    assert check["status"] == "FAIL"
    assert "原始失败原因XYZ" in (check["message"] or "") and "操作员终止测试" in check["message"]
    assert after["message"] == "操作员终止测试，本项未执行"


def test_retry_ask_not_allowed_in_aging(admin: TestClient) -> None:
    """老化流程勾 retry_ask：无人值守没人点询问弹窗，校验直接拒绝。"""
    definition = v1_script([
        step("check", "结果断言", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    definition["steps"][0]["retry_ask"] = True
    with pytest.raises(AgingError, match="失败后询问是否重测"):
        extract_steps(definition)


def test_retry_ask_continue_after_failure_runs_remaining_items(admin: TestClient) -> None:
    """retry_ask 弹窗点「继续后续测试」：本项记 FAIL，但覆盖 on_fail=stop，后续测试项照常执行。"""
    definition = v1_script([
        {**step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
        ]), "on_fail": "stop", "retry_ask": True},
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-RETRY-CONT")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask" and popup["on_fail"] == "stop"
    assert respond(admin, run["id"], popup, "continue").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["item_id"] == "check")
    after = next(item for item in run["items"] if item["item_id"] == "after")
    assert check["status"] == "FAIL" and "一定会挂" in (check["message"] or "")
    assert after["status"] == "PASS"


def test_continue_ask_prompts_on_stop_fail_when_run_asks_on_fail(admin: TestClient) -> None:
    """生产执行台开启 ask_on_fail：未勾 retry_ask 的 on_fail=stop 测试项失败也弹窗问是否继续后续测试。"""
    definition = v1_script([
        step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
        ]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-CONT-ASK", ask_on_fail=True)
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "continue_ask" and popup["item_path"] == "check"
    assert popup["on_fail"] == "stop" and "一定会挂" in popup["message"]
    assert respond(admin, run["id"], popup, "continue").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["item_id"] == "check")
    after = next(item for item in run["items"] if item["item_id"] == "after")
    assert check["status"] == "FAIL"
    assert after["status"] == "PASS"


def test_continue_ask_stop_keeps_remaining_unexecuted(admin: TestClient) -> None:
    """continue_ask 弹窗点「停止后续测试」：后续测试项按原 on_fail=stop 记未执行。"""
    definition = v1_script([
        step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
        ]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-CONT-STOP", ask_on_fail=True)
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "continue_ask"
    assert respond(admin, run["id"], popup, "skip").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    after = next(item for item in run["items"] if item["item_id"] == "after")
    assert after["status"] == "FAIL" and "前序测试失败" in (after["message"] or "")


def test_stop_fail_does_not_prompt_without_ask_on_fail(admin: TestClient) -> None:
    """接口直接发起（未开 ask_on_fail）保持原行为：on_fail=stop 失败直接停后续，不弹窗。"""
    definition = v1_script([
        step("check", "结果断言", [
            {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
        ]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ])
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-CONT-OFF")
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL" and run["interactions"] == []
    after = next(item for item in run["items"] if item["item_id"] == "after")
    assert after["status"] == "FAIL" and "前序测试失败" in (after["message"] or "")


def test_abort_marks_run_failed(admin: TestClient) -> None:
    """弹窗上点“终止测试”：当前测试项记终止，后面的项注明未执行，整个运行判失败。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
        step("second", "第二项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        step("third", "第三项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0006")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    aborted = respond(admin, run["id"], popup, "abort")
    assert aborted.status_code == 200, aborted.text
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["error"] == "操作员终止了测试"
    assert [item["status"] for item in run["items"]] == ["FAIL", "FAIL", "FAIL"]
    assert run["items"][0]["message"] == "操作员终止测试"
    assert run["items"][1]["message"] == "操作员终止测试，本项未执行"
    assert run["items"][2]["message"] == "操作员终止测试，本项未执行"
    assert run["interactions"] == []
    report = admin.get(f"/api/reports/{run['report_id']}").json()
    assert report["status"] == "FAIL"


# ---------- 手动停止（生产执行台「停止测试」按钮） ----------


def test_stop_endpoint_stops_run_waiting_at_popup(admin: TestClient) -> None:
    """「停止测试」在弹窗等着时受理：唤醒弹窗按终止退出，运行按人为终止落库判 FAIL，收尾后标记清掉。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
        step("third", "第三项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0011")
    wait_for_interaction(admin, run["id"])
    stopped = admin.post(f"/api/test-runs/{run['id']}/stop")
    assert stopped.status_code == 200, stopped.text
    finished = wait_run_finished(admin, run["id"])
    assert finished["status"] == "FAIL"
    assert finished["error"] == "操作员终止了测试"
    assert [item["status"] for item in finished["items"]] == ["FAIL", "FAIL"]
    assert finished["items"][0]["message"] == "操作员终止测试"
    assert finished["items"][1]["message"] == "操作员终止测试，本项未执行"
    assert finished["interactions"] == []
    assert finished["aborting"] is False
    assert app_module.executor.aborted_runs == set()  # 收尾后终止标记清掉，不影响下一次运行


def test_stop_endpoint_stops_run_without_popup(admin: TestClient) -> None:
    """「停止测试」在弹窗没开着时（设备动作执行中）也能停：sleep 分段检查点立即退出，正在执行的项记终止。"""
    script_id = create_script(admin, v1_script([
        step("first", "先过一项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        step("slow", "长等待", [{"type": "sleep", "duration_ms": 15000}], timeout_ms=30000),
        step("third", "第三项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0012")
    # 等执行线程进入长等待项再停：否则 stop 落在第一项上，落库的“正在执行项”是哪一项随机器快慢漂
    deadline = time.monotonic() + 5
    detail = get_run(admin, run["id"])
    while time.monotonic() < deadline and detail["current_item"] != "slow":
        assert detail["status"] == "RUNNING", detail
        time.sleep(0.02)
        detail = get_run(admin, run["id"])
    assert detail["current_item"] == "slow", detail
    stopped = admin.post(f"/api/test-runs/{run['id']}/stop")
    assert stopped.status_code == 200, stopped.text
    finished = wait_run_finished(admin, run["id"])
    assert finished["status"] == "FAIL"
    assert finished["error"] == "操作员终止了测试"
    assert [item["status"] for item in finished["items"]] == ["PASS", "FAIL", "FAIL"]
    assert finished["items"][1]["message"] == "操作员终止测试"
    assert finished["items"][2]["message"] == "操作员终止测试，本项未执行"


def test_stop_endpoint_rejects_finished_or_missing_run(admin: TestClient) -> None:
    """运行不存在 404；已结束的运行再点停止 409；调试运行提示去流程编排页中止。"""
    missing = admin.post("/api/test-runs/run-no-such/stop")
    assert missing.status_code == 404
    script_id = create_script(admin, v1_script([
        step("only", "唯一一项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0013")
    finished = wait_run_finished(admin, run["id"])
    assert finished["status"] == "PASS"
    stopped = admin.post(f"/api/test-runs/{run['id']}/stop")
    assert stopped.status_code == 409 and "已结束" in stopped.json()["detail"]
    # 调试运行（暂停中）不由这个端点停：直接置终止标记不会生效（等的是命令事件）
    debug_run = admin.post("/api/test-runs", json={
        "sn": "SN-INTER-0014", "script_id": script_id, "debug": {"mode": "breakpoint", "breakpoints": ["only"]},
    })
    assert debug_run.status_code == 201, debug_run.text
    debug_id = debug_run.json()["id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and get_run(admin, debug_id)["debug"]["paused"] is not True:
        time.sleep(0.02)
    assert get_run(admin, debug_id)["debug"]["paused"] is True
    rejected = admin.post(f"/api/test-runs/{debug_id}/stop")
    assert rejected.status_code == 409 and "流程编排" in rejected.json()["detail"]
    assert admin.post(f"/api/test-runs/{debug_id}/debug", json={"command": "stop"}).status_code == 200
    wait_run_finished(admin, debug_id)


def test_stop_endpoint_idempotent_and_released(admin: TestClient) -> None:
    """终止已受理、执行线程还在收尾时再点幂等受理；线程退出后不再受理。独立执行器 + 假线程免时序竞态。"""
    database = app_module.database
    standalone = executor_module.TestExecutor(database)
    blocker = threading.Event()
    thread = threading.Thread(target=blocker.wait, args=(2,), daemon=True)
    thread.start()
    with standalone._threads_lock:
        standalone._run_threads["run-fake"] = thread
    assert standalone.terminate_run("run-fake") is True
    assert standalone.terminate_run("run-fake") is True  # 已在停止中：幂等受理
    blocker.set()
    thread.join(timeout=2)
    assert standalone.terminate_run("run-fake") is False


def test_response_must_match_popup_and_run(admin: TestClient) -> None:
    """操作类型与弹窗不符 422；运行不存在 404；交互不存在 409；被拒的响应不影响弹窗继续等。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0007")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    mismatch = respond(admin, run["id"], popup, "input", 3)
    assert mismatch.status_code == 422 and "不符" in mismatch.json()["detail"]
    # 运行不存在按 404（与 API.md 一致）；运行在、交互不属于它 / 不存在才是 409
    assert respond(admin, "SN-OTHER-RUN", popup, "confirm").status_code == 404
    assert respond(admin, run["id"], {"id": "no-such-interaction"}, "confirm").status_code == 409
    assert [item["id"] for item in get_run(admin, run["id"])["interactions"]] == [popup["id"]]
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    assert wait_run_finished(admin, run["id"])["status"] == "PASS"


def test_operator_with_production_feature_can_respond(admin: TestClient) -> None:
    """弹窗是给产线操作工看的：只有生产测试权限的账号也能确认（不需要流程编排权限）。"""
    created = admin.post("/api/auth/users", json={
        "username": "op9", "display_name": "操作工", "role": "operator", "password": "operator123",
        "features": ["production"],
    })
    assert created.status_code == 201, created.text
    operator = TestClient(app_module.app)
    login(operator, "op9", "operator123")
    script_id = create_script(admin, v1_script([
        step("cal", "校准", [{"type": "input", "message": "请输入校准值", "variable": "offset", "min": 1, "max": 9}]),
    ]))
    run = start_run(operator, script_id, "SN-INTER-0008")
    popup = wait_for_interaction(operator, run["id"])["interactions"][0]
    assert respond(operator, run["id"], popup, "input", 4).status_code == 200
    assert wait_run_finished(operator, run["id"])["status"] == "PASS"


def test_service_shutdown_wakes_run_waiting_for_operator(admin: TestClient, monkeypatch) -> None:
    """服务停止时等不到人：等待中的交互按终止唤醒，运行线程能收尾退出，不会卡住服务关闭。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    # 只建运行记录、不让全局执行器起线程：这次运行交给下面的独立执行器跑
    monkeypatch.setattr(app_module.executor, "submit", lambda run_id: None)
    run = start_run(admin, script_id, "SN-INTER-0009")
    # 另起一个独立执行器：shutdown 会关掉它的上传线程池，不能动全局那个
    standalone = executor_module.TestExecutor(app_module.database)
    standalone.on_finished = app_module.executor.on_finished
    thread = threading.Thread(target=standalone._run_safely, args=(run["id"],), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not standalone.interaction_states(run["id"]):
        time.sleep(0.05)
    assert standalone.interaction_states(run["id"]), "独立执行器应登记弹窗后停在等待里"
    standalone.shutdown()
    thread.join(timeout=5)
    assert not thread.is_alive(), "shutdown 之后运行线程应能退出"
    assert standalone.interaction_states(run["id"]) == []
    finished = get_run(admin, run["id"])
    assert finished["status"] == "FAIL"
    assert finished["error"] == "操作员终止了测试"
    assert finished["interactions"] == []


def test_aging_rejects_interaction_actions() -> None:
    """老化通道无人值守：含人工确认/输入/摄像头画面的流程不能用于老化，否则通道会一直卡在等待里。"""
    assert extract_steps(v1_script([step("s1", "普通测试", [{"type": "sleep", "duration_ms": 0}])]))
    with pytest.raises(AgingError, match="人工确认/人工输入/摄像头画面动作：「指示灯确认」"):
        extract_steps(v1_script([step("s1", "指示灯确认", [{"type": "confirm", "message": "请确认"}])]))
    with pytest.raises(AgingError, match="人工确认/人工输入/摄像头画面动作：「校准」"):
        extract_steps(v1_script([step("s1", "校准", [{"type": "input", "message": "填数", "variable": "v"}])]))
    with pytest.raises(AgingError, match="人工确认/人工输入/摄像头画面动作：「摄像头成像」"):
        extract_steps(v1_script([step("s1", "摄像头成像", [{"type": "camera_view", "message": "看画面"}])]))


def test_input_rejects_non_finite_numbers(admin: TestClient) -> None:
    """NaN 不是有限数：它与 min/max 的两头比较都是 False，会绕过范围校验，必须显式拒绝。

    浏览器的数字输入框输不出 NaN，但接口是开放的（脚本 / MES 对接可能提交）；
    被污染的变量会让后面的数值断言恒假——测试项假 FAIL、白耗一次复测，还会经 send_data 发给下位机。
    """
    script_id = create_script(admin, v1_script([
        step("cal", "校准", [{"type": "input", "message": "请输入校准值", "variable": "v", "min": 0, "max": 100}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0011")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    # NaN / Infinity 以原始请求体发（TestClient 的 json= 参数默认拒绝非有限数；脚本对接是直接发的字面量）
    def respond_raw(literal: str):
        body = f'{{"interaction_id": "{popup["id"]}", "action": "input", "value": {literal}}}'.encode("utf-8")
        return admin.post(
            f"/api/test-runs/{run['id']}/interaction",
            content=body,
            headers={"Content-Type": "application/json"},
        )

    nan = respond_raw("NaN")
    assert nan.status_code == 422 and "有效数字" in nan.json()["detail"]
    infinity = respond_raw("Infinity")
    assert infinity.status_code == 422 and "有效数字" in infinity.json()["detail"]
    # 被拒绝的提交不影响弹窗：它还在等，之后正常输入仍然受理
    assert [item["id"] for item in get_run(admin, run["id"])["interactions"]] == [popup["id"]]
    assert respond(admin, run["id"], popup, "input", 12.5).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS" and run["items"][0]["actual"] == "12.5"


# ---------- 弹窗提示文字 ----------


def test_popup_message_renders_variables(admin: TestClient) -> None:
    """弹窗提示文字支持 ${变量}：能直接显示此刻测到的值；变量不存在时保留原文，不报错。"""
    script_id = create_script(admin, v1_script([
        step("triple", "连续弹窗", [
            {"type": "set", "variable": "voltage", "value": 12.3},
            {"type": "confirm", "message": "电压 ${voltage} V，请对照仪表确认；产品 ${sn}"},
            {"type": "input", "message": "请输入校准值（参考 ${missing_var}）", "variable": "cal"},
            {"type": "confirm", "message": "校准值 ${cal} 已写入，请确认"},
        ]),
        step("only_confirm", "只确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0010")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["message"] == "电压 12.3 V，请对照仪表确认；产品 SN-INTER-0010"
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    popup = next_popup(admin, run["id"], popup["id"])
    assert popup["kind"] == "input"
    assert popup["message"] == "请输入校准值（参考 ${missing_var}）"
    assert respond(admin, run["id"], popup, "input", 5).status_code == 200
    popup = next_popup(admin, run["id"], popup["id"])
    assert popup["kind"] == "confirm"
    assert popup["message"] == "校准值 5 已写入，请确认"  # 整数输入替换后还是 5，不是 5.0
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    popup = next_popup(admin, run["id"], popup["id"])
    assert popup["item_path"] == "only_confirm"
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    # 打印输出里留着每次确认的文字与输入的数值
    assert [entry["value"] for entry in run["items"][0]["prints"]] == [
        "电压 12.3 V，请对照仪表确认；产品 SN-INTER-0010", 5, "校准值 5 已写入，请确认",
    ]
    assert run["items"][0]["actual"] == "5"  # 实测值来自输入动作（确认动作本身不产生实测值）
    assert run["items"][1]["actual"] in ("", None)  # 只有确认动作的测试项没有实测值
    assert run["items"][1]["prints"] == [{"label": "人工确认", "value": "请确认", "attempt": 1}]


# ---------- 与单步调试的衔接 ----------


def start_debug_run(client: TestClient, script_id: int, sn: str) -> dict:
    """发起一次调试运行并等它起步即停的第一个测试项前（单步模式）。"""
    run = client.post("/api/test-runs", json={
        "sn": sn, "script_id": script_id, "debug": {"breakpoints": []},
    }).json()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not get_run(client, run["id"])["debug"]["paused"]:
        time.sleep(0.05)
    return get_run(client, run["id"])


def test_debug_run_pauses_on_interaction_and_can_confirm(admin: TestClient) -> None:
    """调试运行里的人工确认：弹窗照常登记（不算断点暂停），确认后流程继续，调试运行照旧不出报告。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    run = start_debug_run(admin, script_id, "DBG-INTER-1")
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_for_interaction(admin, run["id"])
    assert run["debug"]["paused"] is False  # 停在弹窗上，而不是断点上
    assert respond(admin, run["id"], run["interactions"][0], "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS"
    assert run["report_id"] is None
    assert run["debug"]["finished"] is True
    assert run["debug"]["prints"] == [{**run["items"][0]["prints"][0], "step": "指示灯确认"}]


def test_debug_stop_aborts_run_waiting_in_interaction_popup(admin: TestClient) -> None:
    """调试运行停在人工确认弹窗里（不在断点上）：关闭调试窗口时下发的 stop 也要能中止它，不能占着工位。"""
    script_id = create_script(admin, v1_script([
        step("light", "指示灯确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    run = start_debug_run(admin, script_id, "DBG-INTER-2")
    assert admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "continue"}).status_code == 200
    run = wait_for_interaction(admin, run["id"])
    assert run["debug"]["paused"] is False
    stopped = admin.post(f"/api/test-runs/{run['id']}/debug", json={"command": "stop"})
    assert stopped.status_code == 200, stopped.text
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["error"] == "操作员终止了测试"
    assert run["report_id"] is None  # 调试运行照旧不生成报告
    assert app_module.executor.debug_sessions == {}


# ---------- v2 控制流 ----------


def v2_test(node_id: str, name: str, actions: list[dict]) -> dict:
    return {"type": "test", "id": node_id, "name": name, "protocol": "simulator", "on_fail": "stop", "actions": actions}


def test_v2_control_flow_pauses_on_interaction_in_loop(admin: TestClient) -> None:
    """v2 控制流：循环体里的人工输入每次迭代各弹一次窗，输入值存进变量供后续断言。"""
    definition = {
        "schema_version": 2,
        "name": "控制流人工输入",
        "product_model": "INTERACT-200",
        "variables": {},
        "steps": [
            {
                "type": "loop", "id": "cal_loop", "name": "两点校准", "mode": "count", "count": 2,
                "max_iterations": 5, "break_on_fail": True, "on_fail": "stop",
                "steps": [v2_test("cal", "校准点", [
                    {"type": "input", "message": "请输入本校准点的读数", "variable": "reading", "min": 0},
                    {"type": "assert", "actual": "${reading}", "operator": "gte", "expected": 0},
                ])],
            },
            v2_test("done", "收尾检查", [{"type": "assert", "actual": "${reading}", "operator": "equals", "expected": 2.5}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-0100")
    seen_ids: list[str] = []
    previous_id = ""
    for value in (1.0, 2.5):
        popup = next_popup(admin, run["id"], previous_id)
        previous_id = popup["id"]
        seen_ids.append(popup["id"])
        assert popup["kind"] == "input" and popup["item_path"].endswith("/cal")
        assert respond(admin, run["id"], popup, "input", value).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]
    assert len(set(seen_ids)) == 2  # 每次迭代是新的一次弹窗
    cal_items = [item for item in run["items"] if item["node_id"] == "cal"]
    assert [item["name"] for item in cal_items] == ["校准点（第 1 次）", "校准点（第 2 次）"]
    assert [item["prints"][0]["value"] for item in cal_items] == [1.0, 2.5]


def test_parallel_abort_stops_sibling_branches(admin: TestClient) -> None:
    """并行分支里一处点了终止：已经弹出的兄弟弹窗被唤醒，还没走到弹窗的那一支也不会再卡住等待。"""
    definition = {
        "schema_version": 2,
        "name": "并行人工输入",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [{
            "type": "parallel", "id": "par", "name": "并行确认", "max_workers": 2, "on_fail": "stop",
            "branches": [
                {"id": "branch_fast", "name": "快分支", "steps": [v2_test("quick", "快分支确认", [
                    {"type": "confirm", "message": "请确认 A"},
                ])]},
                # 慢分支先做别的动作，等它走到弹窗时这次运行已经被终止：直接按终止退出，不再等人
                {"id": "branch_slow", "name": "慢分支", "steps": [v2_test("slow", "慢分支确认", [
                    {"type": "sleep", "duration_ms": 1500},
                    {"type": "confirm", "message": "请确认 B"},
                ])]},
            ],
        }],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-0101")
    run = wait_for_interaction(admin, run["id"])
    popup = next(item for item in run["interactions"] if item["item_path"].endswith("/quick"))
    assert respond(admin, run["id"], popup, "abort").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["error"] == "操作员终止了测试"
    assert run["interactions"] == []
    by_name = {item["name"]: item for item in run["items"]}
    # 两个测试项终止时都已开始执行（慢分支正卡在 sleep 里）：都记“终止”，而不是“未执行”
    assert by_name["快分支确认"]["message"] == "操作员终止测试"
    assert by_name["慢分支确认"]["status"] == "FAIL"
    assert by_name["慢分支确认"]["message"] == "操作员终止测试"
    assert app_module.executor.aborted_runs == set()  # 运行收尾后终止标记清掉，不影响同一执行器的下一次运行


def test_parallel_branches_each_get_their_own_popup(admin: TestClient) -> None:
    """并行分支各弹各的窗：两个弹窗同时在等，分别输入后两条分支都通过，变量回到各自的分支结果里。"""
    definition = {
        "schema_version": 2,
        "name": "并行人工输入",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [{
            "type": "parallel", "id": "par", "name": "并行输入", "max_workers": 2, "on_fail": "stop",
            "branches": [
                {"id": "branch_a", "name": "分支 A", "steps": [v2_test("input_a", "输入 A", [
                    {"type": "input", "message": "请输入 A", "variable": "value"},
                ])]},
                {"id": "branch_b", "name": "分支 B", "steps": [v2_test("input_b", "输入 B", [
                    {"type": "input", "message": "请输入 B", "variable": "value"},
                ])]},
            ],
        }, v2_test("check", "核对分支结果", [
            {"type": "assert", "actual": "${branches.branch_a.value}", "operator": "equals", "expected": 11},
            {"type": "assert", "actual": "${branches.branch_b.value}", "operator": "equals", "expected": 22},
        ])],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-0102")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(get_run(admin, run["id"])["interactions"]) < 2:
        time.sleep(0.05)
    popups = {item["item_path"].rsplit("/", 1)[-1]: item for item in get_run(admin, run["id"])["interactions"]}
    assert set(popups) == {"input_a", "input_b"}
    assert respond(admin, run["id"], popups["input_a"], "input", 11).status_code == 200
    assert respond(admin, run["id"], popups["input_b"], "input", 22).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]


def test_retry_attempt_does_not_leak_previous_failure_values(admin: TestClient, monkeypatch) -> None:
    """自动重试：第一次断言失败的 actual/expected/assertions 不能残留到第二次协议失败的记录里。"""
    definition = v1_script([
        step("flaky", "重试项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}], retries=1),
    ])
    script_id = create_script(admin, definition)
    calls = {"n": 0}

    def fake_execute_actions(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise StepFailure(
                "第一次断言失败", actual="A", expected="B",
                assertions=[{"actual": "A", "operator": "equals", "expected": "B", "passed": False}],
            )
        raise ProtocolError("第二次通讯失败")

    monkeypatch.setattr(app_module.executor, "_execute_actions", fake_execute_actions)
    run = start_run(admin, script_id, "SN-INTER-STALE-1")
    run = wait_run_finished(admin, run["id"])
    item = run["items"][0]
    assert run["status"] == "FAIL" and item["attempts"] == 2
    assert item["actual"] == "" and item["expected"] == "" and item["assertions"] == []
    assert "第二次通讯失败" in item["message"]


def test_v2_retry_attempt_does_not_leak_previous_failure_values(admin: TestClient, monkeypatch) -> None:
    definition = {
        "schema_version": 2,
        "name": "控制流重试失败详情",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [{**v2_test("flaky", "重试项", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]), "retries": 1}],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    calls = {"n": 0}

    def fake_execute_actions(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise StepFailure(
                "第一次断言失败", actual="A", expected="B",
                assertions=[{"actual": "A", "operator": "equals", "expected": "B", "passed": False}],
            )
        raise ProtocolError("第二次通讯失败")

    monkeypatch.setattr(app_module.executor, "_execute_actions", fake_execute_actions)
    run = start_run(admin, script_id, "SN-INTER-STALE-2")
    run = wait_run_finished(admin, run["id"])
    item = run["items"][0]
    assert run["status"] == "FAIL" and item["attempts"] == 2
    assert item["actual"] == "" and item["expected"] == "" and item["assertions"] == []
    assert "第二次通讯失败" in item["message"]


def test_v2_retry_ask_abort_preserves_original_failure_message(admin: TestClient) -> None:
    """v2 控制流 retry_ask 弹窗终止：按 item_id 路径只保留触发项的原始失败原因，不误伤其他 RUNNING 项语义。"""
    definition = {
        "schema_version": 2,
        "name": "控制流失败询问终止",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            {
                **v2_test("check", "结果断言", [
                    {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂", "message": "V2原始原因ABC"},
                ]),
                "on_fail": "stop",
                "retry_ask": True,
            },
            v2_test("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-V2-RETRY-ABORT")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask"
    assert respond(admin, run["id"], popup, "abort").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL" and run["error"] == "操作员终止了测试"
    check = next(item for item in run["items"] if item["node_id"] == "check")
    assert check["status"] == "FAIL"
    assert "V2原始原因ABC" in (check["message"] or "") and "操作员终止测试" in check["message"]
    # v2 未轮到的节点不预建 item 行（或保持非 PASS），确认后续项没有继续执行通过
    assert all(item["node_id"] != "after" or item["status"] != "PASS" for item in run["items"])


def test_v2_retry_ask_prompts_operator_after_failure(admin: TestClient) -> None:
    """v2 控制流测试项同样支持「失败后询问是否重测」：重测不限次数、不重测走失败策略。"""
    definition = {
        "schema_version": 2,
        "name": "控制流失败重测",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            {
                **v2_test("check", "结果断言", [
                    {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
                ]),
                "on_fail": "continue",
                "retry_ask": True,
                "retries": 3,
            },
            v2_test("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-V2-RA")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "retry_ask" and popup["item_path"].endswith("check")
    assert "一定会挂" in popup["message"]
    # 第一次：重测 → 再次失败 → 再次询问
    assert respond(admin, run["id"], popup, "retry_ask").status_code == 200
    run = wait_for_next_interaction(admin, run["id"], popup["id"])
    second = next(item for item in run["interactions"] if item["id"] != popup["id"])
    assert second["kind"] == "retry_ask"
    # 第二次：不重测 → 按失败收场，on_fail=continue 后续项照常执行
    assert respond(admin, run["id"], second, "skip").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["node_id"] == "check")
    assert check["status"] == "FAIL" and check["attempts"] == 2 and "一定会挂" in (check["message"] or "")
    after = next(item for item in run["items"] if item["node_id"] == "after")
    assert after["status"] == "PASS"


def test_v2_retry_ask_continue_after_failure_runs_remaining_items(admin: TestClient) -> None:
    """v2 retry_ask 弹窗点「继续后续测试」：本项 FAIL，覆盖 on_fail=stop 继续后续节点。"""
    definition = {
        "schema_version": 2,
        "name": "控制流失败继续",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            {
                **v2_test("check", "结果断言", [
                    {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
                ]),
                "on_fail": "stop",
                "retry_ask": True,
            },
            v2_test("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-V2-CONT")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask" and popup["on_fail"] == "stop"
    assert respond(admin, run["id"], popup, "continue").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["node_id"] == "check")
    after = next(item for item in run["items"] if item["node_id"] == "after")
    assert check["status"] == "FAIL" and after["status"] == "PASS"


def test_v2_continue_ask_prompts_on_stop_fail_when_run_asks_on_fail(admin: TestClient) -> None:
    """v2 生产执行台开启 ask_on_fail：on_fail=stop 的普通失败弹 continue_ask，选继续后后续照测。"""
    definition = {
        "schema_version": 2,
        "name": "控制流失败继续询问",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            v2_test("check", "结果断言", [
                {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
            ]),
            v2_test("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-V2-CA", ask_on_fail=True)
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "continue_ask" and popup["item_path"].endswith("check")
    assert respond(admin, run["id"], popup, "continue").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    check = next(item for item in run["items"] if item["node_id"] == "check")
    after = next(item for item in run["items"] if item["node_id"] == "after")
    assert check["status"] == "FAIL" and after["status"] == "PASS"


def test_v2_continue_through_condition_keeps_sequence_after_condition(admin: TestClient) -> None:
    """v2 嵌套在条件分支里的失败选「继续后续测试」：覆盖外层条件节点的 on_fail=stop，后面的节点照常执行。"""
    definition = {
        "schema_version": 2,
        "name": "控制流条件内失败继续",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            {
                "type": "condition", "id": "cond", "name": "条件", "on_fail": "stop",
                "condition": {"actual": "OK", "operator": "equals", "expected": "OK"},
                "then": [{
                    **v2_test("check", "分支内断言", [
                        {"type": "assert", "actual": "OK", "operator": "equals", "expected": "一定会挂"},
                    ]),
                    "on_fail": "stop",
                    "retry_ask": True,
                }],
                "else": [],
            },
            v2_test("after", "条件之后", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-V2-NEST")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask" and popup["item_path"].endswith("/check")
    assert respond(admin, run["id"], popup, "continue").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    after = next(item for item in run["items"] if item["node_id"] == "after")
    assert after["status"] == "PASS"


def test_v2_operator_retry_reruns_item_from_start(admin: TestClient) -> None:
    """v2 控制流里弹窗点「重新测试此测试项」：整项从头重跑并保留重测痕迹（此前会异常终止运行）。"""
    definition = {
        "schema_version": 2,
        "name": "控制流人工重测",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [
            v2_test("light", "指示灯与蜂鸣器", [
                {"type": "send", "data": "AT+LED=RED,BUZZ=ON"},
                {"type": "confirm", "message": "红灯已亮、蜂鸣器已响，请确认后继续"},
            ]),
            v2_test("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
        ],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-V2-RT")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["item_path"].endswith("/light")
    assert respond(admin, run["id"], popup, "retry").status_code == 200
    run = wait_for_next_interaction(admin, run["id"], popup["id"])
    new_popup = next(item for item in run["interactions"] if item["id"] != popup["id"])
    assert new_popup["kind"] == "confirm" and new_popup["item_path"].endswith("/light")
    assert respond(admin, run["id"], new_popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]
    light = next(item for item in run["items"] if item["node_id"] == "light")
    assert light["attempts"] == 2
    assert [entry["label"] for entry in light["prints"]] == ["人工确认·重测", "人工确认"]
    assert next(item for item in run["items"] if item["node_id"] == "after")["status"] == "PASS"


def test_parallel_abort_interrupts_sibling_long_sleep(admin: TestClient) -> None:
    """并行分支一处终止：兄弟分支的长 sleep 不必睡完，在分段边界立即退出。"""
    definition = {
        "schema_version": 2,
        "name": "并行终止打断兄弟分支",
        "product_model": "INTERACT-300",
        "variables": {},
        "steps": [{
            "type": "parallel", "id": "par", "name": "并行确认", "max_workers": 2, "on_fail": "stop",
            "branches": [
                {"id": "branch_fast", "name": "快分支", "steps": [v2_test("quick", "快分支确认", [
                    {"type": "confirm", "message": "请确认 A"},
                ])]},
                {"id": "branch_sleep", "name": "长等待分支", "steps": [v2_test("slow", "长等待测试", [
                    {"type": "sleep", "duration_ms": 30000},
                    {"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"},
                ])]},
            ],
        }],
        "subflows": {},
    }
    script_id = create_script(admin, definition)
    run = start_run(admin, script_id, "SN-INTER-0103")
    run = wait_for_interaction(admin, run["id"])
    popup = next(item for item in run["interactions"] if item["item_path"].endswith("/quick"))
    started = time.monotonic()
    assert respond(admin, run["id"], popup, "abort").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert time.monotonic() - started < 5, "兄弟分支没有及时退出"
    assert run["status"] == "FAIL" and run["error"] == "操作员终止了测试"
    slow = next(item for item in run["items"] if item["node_id"] == "slow")
    assert slow["status"] == "FAIL" and slow["message"] == "操作员终止测试"


# ---------- 摄像头实时画面 ----------


def test_compile_validates_camera_view_actions() -> None:
    """camera_view：提示文字必填；host 须为 IP/主机名（${} 模板放行到运行时解析）；留空 host 规范化去掉。"""
    bad_cases = [
        ([{"type": "camera_view"}], "actions[0].message 不能为空"),
        ([{"type": "camera_view", "message": "看画面", "host": "bad host!"}], "actions[0].host 不是合法的 IP 或主机名"),
        ([{"type": "camera_view", "message": "看画面", "host": 3}], "actions[0].host 必须是文本"),
        ([{"type": "camera_view", "message": "看画面", "timeout_ms": 3600001}], "actions[0].timeout_ms 必须是 1~3600000"),
    ]
    for actions, fragment in bad_cases:
        with pytest.raises(ScriptValidationError) as excinfo:
            compile_script(v1_script([step("s1", "测试项", actions)]))
        assert fragment in str(excinfo.value), f"{actions} 应报「{fragment}」，实际：{excinfo.value.errors}"
    compiled = compile_script(v1_script([step("s1", "摄像头成像", [
        {"type": "camera_view", "message": "  看画面  ", "host": "  ", "timeout_ms": ""},
        {"type": "camera_view", "message": "看画面", "host": "${device_ip}", "timeout_ms": 120000},
    ])]))
    first, second = compiled["steps"][0]["actions"]
    assert first == {"type": "camera_view", "message": "看画面"}
    assert second == {"type": "camera_view", "message": "看画面", "host": "${device_ip}", "timeout_ms": 120000}


def test_camera_view_pauses_run_until_operator_confirms(admin: TestClient) -> None:
    """摄像头画面：运行停在弹窗上，仿真通讯项给出 mode=simulator；确认后继续，下一项的输入弹窗照常。"""
    script_id = create_script(admin, v1_script([
        step("cam", "摄像头成像", [
            {"type": "camera_view", "message": "请观察摄像头实时画面：四角无虚焦、无污点"},
            {"type": "input", "message": "画面是否合格", "variable": "judge_camera", "min": 0, "max": 1},
        ]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0012")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "camera_view"
    assert popup["mode"] == "simulator"  # 仿真通讯项没有真实摄像头
    assert popup["message"] == "请观察摄像头实时画面：四角无虚焦、无污点"
    assert respond(admin, run["id"], popup, "camera_view").status_code == 200
    popup = next_popup(admin, run["id"], popup["id"])
    assert popup["kind"] == "input"
    assert respond(admin, run["id"], popup, "input", 1).status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]
    assert run["items"][0]["prints"][0] == {"label": "摄像头画面", "value": "请观察摄像头实时画面：四角无虚焦、无污点", "attempt": 1}
    # 确认之后再点一次：交互已处理，409
    assert respond(admin, run["id"], popup, "camera_view").status_code in {409, 422}


def test_camera_view_timeout_fails_item(admin: TestClient) -> None:
    """配了超时：员工没点确认，按“人工画面查看超时”判失败（弹窗自动消失）。"""
    script_id = create_script(admin, v1_script([
        step("cam", "摄像头成像", [{"type": "camera_view", "message": "请观察画面", "timeout_ms": 300}]),
        step("after", "后续测试", [{"type": "assert", "actual": "OK", "operator": "equals", "expected": "OK"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0013")
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"
    assert run["items"][0]["status"] == "FAIL"
    assert "人工画面查看超时" in run["items"][0]["message"] and "300 ms" in run["items"][0]["message"]
    assert run["items"][1]["message"] == "前序测试失败，本项未执行"


def test_camera_target_resolution(tmp_path, monkeypatch) -> None:
    """设备地址解析：仿真→simulator；动作 host / tcp 配置 / UDP 发现依次兜底；解析不到 unavailable。"""
    database = Database(tmp_path / "camera-target.db")
    database.initialize()
    ex = executor_module.TestExecutor(database)
    action = {"type": "camera_view", "message": "看画面"}
    # 内置 simulator 通讯项与 carvera 默认（transport=simulator）都没有真实摄像头
    assert ex._camera_target(action, "simulator", {}) == {"host": "", "port": 0, "mode": "simulator"}
    assert ex._camera_target(action, "carvera", {}) == {"host": "", "port": 0, "mode": "simulator"}

    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "tcp", "host": "192.168.1.30"}),),
    )
    # tcp 通讯项的 host 兜底；动作里显式填的优先；${变量} 按运行变量渲染
    assert ex._camera_target(action, "carvera", {}) == {"host": "192.168.1.30", "port": 82, "mode": "device"}
    assert ex._camera_target({**action, "host": "10.1.2.3"}, "carvera", {})["host"] == "10.1.2.3"
    assert ex._camera_target({**action, "host": "${device_ip}"}, "carvera", {"device_ip": "10.9.8.7"})["host"] == "10.9.8.7"

    # 串口传输：配置里合并进来的默认 host（192.168.4.1）不能当真，走 UDP 发现兜底
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "serial", "port": "COM5", "host": "192.168.4.1"}),),
    )
    found = [{"name": "A1S-0001", "ip": "10.0.0.9", "port": 2222, "busy": False, "state": "Idle"}]
    monkeypatch.setattr(executor_module, "discover_carvera_devices", lambda timeout_ms=3000: found)
    assert ex._camera_target(action, "carvera", {}) == {"host": "10.0.0.9", "port": 82, "mode": "device"}
    monkeypatch.setattr(executor_module, "discover_carvera_devices", lambda timeout_ms=3000: [])
    assert ex._camera_target(action, "carvera", {}) == {"host": "", "port": 0, "mode": "unavailable"}
    def _boom(timeout_ms: int = 3000):
        raise RuntimeError("udp unavailable")
    monkeypatch.setattr(executor_module, "discover_carvera_devices", _boom)
    assert ex._camera_target(action, "carvera", {}) == {"host": "", "port": 0, "mode": "unavailable"}


def test_camera_view_popup_carries_device_target(admin: TestClient) -> None:
    """真实设备（carvera tcp 通讯项）上跑 camera_view：弹窗带上 host/port/mode，前端据此直连设备拉流。"""
    app_module.database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "tcp", "host": "192.168.1.30"}),),
    )
    carvera_step = {
        **step("cam", "摄像头成像", [{"type": "camera_view", "message": "请观察画面", "save_snapshot": False}]),
        "protocol": "carvera",
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0014")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "camera_view"
    assert popup["mode"] == "device"
    assert popup["host"] == "192.168.1.30" and popup["port"] == 82
    assert respond(admin, run["id"], popup, "camera_view").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


# ---------- 人工弹窗里的设备诊断状态 ----------


def test_confirm_popup_carries_live_carvera_diagnostics(admin: TestClient) -> None:
    """Carvera 通讯项勾选了诊断参数时，人工弹窗带着设备诊断快照，等待期间持续刷新。"""
    carvera_step = {
        **step("check", "设备状态确认", [{"type": "confirm", "message": "请对照设备诊断状态确认后继续"}]),
        "protocol": "carvera",
        "diagnostic_params": ["monitor:estop", "info:rssi"],
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0015")
    run = wait_for_interaction(admin, run["id"])
    popup = run["interactions"][0]
    assert popup["kind"] == "confirm"
    assert popup["diagnostics_params"] == ["monitor:estop", "info:rssi"]
    snapshot = popup["diagnostics"]
    assert snapshot["status"]["state"] == "Idle"
    assert snapshot["status"]["mpos"]
    assert snapshot["diag"]["limits"]["cover"] == 1
    assert snapshot["diag"]["rssi"] == -37
    assert not snapshot.get("error")
    assert snapshot["updated_at"]
    # 弹窗不操作时执行线程每秒刷新一次快照（前端轮询运行详情即可看到最新状态）
    first_updated = snapshot["updated_at"]
    deadline = time.monotonic() + 4
    refreshed = None
    while time.monotonic() < deadline:
        candidate = get_run(admin, run["id"])["interactions"][0].get("diagnostics")
        if candidate and candidate.get("updated_at") != first_updated:
            refreshed = candidate
            break
        time.sleep(0.1)
    assert refreshed is not None, "等待弹窗期间设备诊断快照应定时刷新"
    assert refreshed["status"]["state"] == "Idle"
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


def test_carvera_popup_without_diagnostic_params_has_no_diagnostics(admin: TestClient) -> None:
    """Carvera 测试项没勾选诊断参数时，人工弹窗不显示设备诊断区（也不查询设备诊断）。"""
    carvera_step = {
        **step("check", "未勾选诊断参数的确认", [{"type": "confirm", "message": "请确认"}]),
        "protocol": "carvera",
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0015B")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "confirm"
    assert "diagnostics" not in popup
    assert "diagnostics_params" not in popup
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


def test_non_carvera_popup_has_no_diagnostics(admin: TestClient) -> None:
    """非 Carvera 通讯项（内置仿真器）的人工弹窗不带设备诊断区。"""
    script_id = create_script(admin, v1_script([
        step("check", "普通确认", [{"type": "confirm", "message": "请确认"}]),
    ]))
    run = start_run(admin, script_id, "SN-INTER-0016")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert "diagnostics" not in popup
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


def test_confirm_popup_survives_diagnostics_read_failure(admin: TestClient, monkeypatch) -> None:
    """设备诊断读取失败只写进快照的 error，不拦住弹窗、也不影响确认后继续测试。"""
    from testsystem.protocols import CarveraProtocol, ProtocolError

    def boom(self, *args, **kwargs):
        raise ProtocolError("设备无响应")

    monkeypatch.setattr(CarveraProtocol, "request", boom)
    carvera_step = {
        **step("check", "设备状态确认", [{"type": "confirm", "message": "请确认"}]),
        "protocol": "carvera",
        "diagnostic_params": ["monitor:estop"],
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0017")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    snapshot = popup["diagnostics"]
    assert "设备无响应" in snapshot["error"]
    assert "status" not in snapshot and "diag" not in snapshot
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


def test_retry_ask_popup_carries_carvera_diagnostics(admin: TestClient) -> None:
    """失败后「是否重测」弹窗同样带设备诊断快照与测试项选的诊断参数。"""
    carvera_step = {
        **step("check", "失败重测试确认", [
            {"type": "assert", "actual": "A", "operator": "equals", "expected": "B"},
        ]),
        "protocol": "carvera",
        "retry_ask": True,
        "diagnostic_params": ["monitor:estop"],
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0018")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "retry_ask"
    assert popup["diagnostics_params"] == ["monitor:estop"]
    snapshot = popup["diagnostics"]
    assert snapshot["status"]["state"] == "Idle"
    assert snapshot["diag"]["estop"] == 0
    assert respond(admin, run["id"], popup, "skip").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "FAIL"


def test_confirm_popup_carries_selected_diagnostic_params(admin: TestClient) -> None:
    """测试项编辑时选的 diagnostic_params 随交互下发，前端据此只显示/高亮选中的诊断参数。"""
    carvera_step = {
        **step("check", "按选中的诊断参数确认", [{"type": "confirm", "message": "请对照设备状态确认"}]),
        "protocol": "carvera",
        "diagnostic_params": ["monitor:estop", "info:rssi"],
    }
    script_id = create_script(admin, v1_script([carvera_step]))
    run = start_run(admin, script_id, "SN-INTER-0019")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "confirm"
    assert popup["diagnostics_params"] == ["monitor:estop", "info:rssi"]
    # 快照仍下发完整 status/diag，前端按选中的 key 过滤显示
    assert popup["diagnostics"]["diag"]["estop"] == 0
    assert popup["diagnostics"]["diag"]["rssi"] == -37
    assert respond(admin, run["id"], popup, "confirm").status_code == 200
    run = wait_run_finished(admin, run["id"])
    assert run["status"] == "PASS", run["items"][0]["message"]


def test_diagnostic_params_validation_and_dedupe(admin: TestClient) -> None:
    """diagnostic_params 只接受 分组:key 形式；重复项去重；v1/v2 都校验。"""
    def definition(params):
        return v1_script([{
            **step("check", "诊断参数校验", [{"type": "confirm", "message": "请确认"}]),
            "protocol": "carvera",
            "diagnostic_params": params,
        }])

    for bad in ("monitor:estop", ["estop"], ["monitor:estop", "bad key"], ["monitor:estop", 1]):
        response = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_interaction_actions"}, json={"definition": definition(bad)})
        assert response.status_code == 422, (bad, response.text)
        assert "diagnostic_params" in response.text

    compiled = compile_script(definition(["monitor:estop", "info:rssi", "monitor:estop"]))
    assert compiled["steps"][0]["diagnostic_params"] == ["monitor:estop", "info:rssi"]
    # 空列表等价于不配置：编译时去掉该键（弹窗不显示设备诊断）
    empty = compile_script(definition([]))
    assert "diagnostic_params" not in empty["steps"][0]

    v2 = {
        "schema_version": 2,
        "name": "控制流诊断参数",
        "product_model": "INTERACT-100",
        "variables": {},
        "steps": [{
            "id": "check", "name": "控制流确认", "type": "test", "on_fail": "stop",
            "protocol": "carvera", "timeout_ms": 5000, "retries": 0,
            "diagnostic_params": ["monitor:estop"],
            "actions": [{"type": "confirm", "message": "请确认"}],
        }],
    }
    compiled_v2 = compile_script(v2)
    assert compiled_v2["steps"][0]["diagnostic_params"] == ["monitor:estop"]
    with pytest.raises(ScriptValidationError) as excinfo:
        compile_script({**v2, "steps": [{**v2["steps"][0], "diagnostic_params": ["nope"]}]})
    assert "diagnostic_params" in str(excinfo.value)


# ---------- 文本输入（input_mode=text）记录字母数字编号 ----------


def test_text_input_records_alphanumeric_code_to_report(admin: TestClient) -> None:
    from testsystem import report_export

    bad = v1_script([
        step("s_bad", "错误文本范围", [
            {"type": "input", "variable": "wp_sn", "input_mode": "text", "min": 1, "max": 10, "message": "编号"},
        ]),
    ])
    with pytest.raises(ScriptValidationError):
        compile_script(bad)

    script_id = create_script(admin, v1_script([
        step("s_pair", "无线探针配对与编号记录", [
            {"type": "input", "variable": "wp_sn", "input_mode": "text", "label": "无线探针编号",
             "message": "请输入探针底部激光刻字编号"},
        ]),
    ], name="文本探针编号记录"))
    run = start_run(admin, script_id, "SN-TEXT-INPUT-1")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    assert popup["kind"] == "input" and popup["input_mode"] == "text"

    # 空白、非字符串在 text 模式都被后端 422 拒绝且弹窗仍在
    assert respond(admin, run["id"], popup, "input", "   ").status_code == 422
    assert respond(admin, run["id"], popup, "input", 12345).status_code == 422
    ok = respond(admin, run["id"], popup, "input", "  WP10112601P03157  ")
    assert ok.status_code == 200, ok.text

    finished = wait_run_finished(admin, run["id"])
    assert finished["status"] == "PASS", finished
    item = finished["items"][0]
    assert item["actual"] == "WP10112601P03157"
    assert {"label": "无线探针编号", "value": "WP10112601P03157", "attempt": 1} in item["prints"]
    assert "无线探针编号 = WP10112601P03157" in report_export._print_lines(item)


def test_numeric_input_still_rejects_string_payload(admin: TestClient) -> None:
    script_id = create_script(admin, v1_script([
        step("s_num", "数值输入", [
            {"type": "input", "variable": "v", "input_mode": "number", "min": 0, "max": 10, "message": "填数字"},
        ]),
    ], name="数值输入拒绝文本"))
    run = start_run(admin, script_id, "SN-NUM-INPUT-1")
    popup = wait_for_interaction(admin, run["id"])["interactions"][0]
    # 即使字符串看着像数字，数值弹窗也不偷偷转换
    assert respond(admin, run["id"], popup, "input", "5").status_code == 422
    assert respond(admin, run["id"], popup, "input", 5).status_code == 200
    finished = wait_run_finished(admin, run["id"])
    assert finished["status"] == "PASS"
