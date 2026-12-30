"""老化测试：多个通道并行循环执行流程，每个通道一个独立子进程，可以各跑各的流程。

覆盖：流程能否用于老化的判定、任务/通道的建立与参数校验、每个通道单独另选流程（快照、校验、
通讯项映射随流程切换）、按变量值停止（规则评估、任一/全部、连续轮数、参数校验、真实通道触发）、
扫码/不扫码两种上通道方式、
真实子进程跑仿真器通讯项（跑满轮次、失败即停、中途停止后继续老化）、通道之间互不影响、
子进程循环的单元测试（时长/轮次/失败策略/统计）、服务重启后的恢复、记录导出与功能权限。
"""
from __future__ import annotations

import json
import multiprocessing
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem import _pid_alive
from testsystem.aging import AgingError, AgingManager, extract_steps
from testsystem.aging_worker import (
    _ParentGone,
    channel_worker_main,
    collect_metrics,
    run_channel,
    stop_conditions_met,
    stop_rule_met,
    stop_trigger_text,
)
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.protocol_definitions import DEFAULT_PROTOCOL_CONFIGS

#: 等子进程把流程跑完的余量：Windows 上 spawn 一个 Python 子进程要 1~3 秒
FINISH_TIMEOUT = 90


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    database = Database(tmp_path / "aging-test.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    client = TestClient(app_module.app)
    login(client, "admin", "admin123")
    yield client
    # 不留子进程：停掉还在跑的通道，等它们退出
    app_module.aging_manager.shutdown()


# ---------- 流程与工具 ----------


def step(step_id: str, name: str, actions: list[dict], *, timeout_ms: int = 3000) -> dict:
    return {
        "id": step_id, "name": name, "protocol": "simulator", "timeout_ms": timeout_ms, "retries": 0,
        "on_fail": "stop", "actions": actions,
    }


def aging_definition(*, name: str = "老化循环流程") -> dict:
    """两个测试项的 v1 流程：读电压并存一个数值变量、跑自检。"""
    return {
        "schema_version": 1, "name": name, "product_model": "AGING-1", "variables": {"limit": 10, "vendor": "ACME"},
        "steps": [
            step("volt", "电压检查", [
                {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
                {"type": "set", "variable": "temp", "value": 41.5},
                {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.0, 12.5]},
            ]),
            step("selftest", "自检", [
                {"type": "request", "data": "AT+SELFTEST?", "save_as": "selftest"},
                {"type": "assert", "actual": "${selftest}", "operator": "equals", "expected": "PASS"},
            ]),
        ],
    }


def slow_definition() -> dict:
    """带长延时的流程：用来测中途停止（停止不必等 sleep 睡完）。"""
    return {
        "schema_version": 1, "name": "带延时的老化流程", "product_model": "AGING-1", "variables": {},
        "steps": [
            step("wait", "长延时", [
                {"type": "request", "data": "AT+SELFTEST?", "save_as": "selftest"},
                {"type": "sleep", "duration_ms": 1500},
                {"type": "set", "variable": "reached", "value": 1},
            ], timeout_ms=8000),
            step("after", "延时后的检查", [{"type": "set", "variable": "done", "value": 1}]),
        ],
    }


def control_definition() -> dict:
    """带条件节点的 v2 流程：没法按“一轮一轮”执行，不能用于老化。"""
    check = step("volt", "电压检查", [{"type": "assert", "actual": 1, "operator": "equals", "expected": 1}])
    return {
        "schema_version": 2, "name": "带条件的流程", "product_model": "AGING-1", "variables": {}, "subflows": {},
        "steps": [
            {"type": "test", **check},
            {
                "type": "condition", "id": "c1", "name": "判断", "on_fail": "stop",
                "condition": {"actual": 1, "operator": "equals", "expected": 1},
                "then": [{"type": "test", **{**check, "id": "after", "name": "后续检查"}}], "else": [],
            },
        ],
    }


def single_definition(comm: str | None = None) -> dict:
    """只有一个测试项的流程：给“通道另选流程”用，跑出来的轮次内容与任务默认流程不一样。

    comm 传通讯项名字时测试项用它（用自定义项的话，这个流程的通讯项引用就与默认流程不同名）。
    """
    one = step("short", "快速检查", [
        {"type": "request", "data": "AT+SELFTEST?", "save_as": "selftest"},
        {"type": "assert", "actual": "${selftest}", "operator": "equals", "expected": "PASS"},
    ])
    if comm:
        one["comm"] = comm
    return {
        "schema_version": 1, "name": "单步老化流程", "product_model": "AGING-1", "variables": {},
        "steps": [one],
    }


def create_simulator(admin: TestClient, label: str, voltage: object) -> str:
    """新建仿真器类型的通讯项，电压询问固定回答 voltage；返回通讯项名字。"""
    created = admin.post("/api/protocols", json={"protocol": "simulator", "label": label})
    assert created.status_code == 201, created.text
    name = created.json()["name"]
    config = {**DEFAULT_PROTOCOL_CONFIGS["simulator"], "latency_ms": 10, "responses": {"AT+VOLTAGE?": voltage}}
    assert admin.put(f"/api/protocols/{name}", json={"config": config}).status_code == 200
    return name


def make_script(admin: TestClient, definition: dict) -> int:
    created = admin.post("/api/scripts", headers={"X-Change-Note": "Regression: test_aging"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def create_job(admin: TestClient, script_id: int, **config) -> dict:
    """新建不扫码、循环间隔 1 秒、跑 3 轮的单通道任务；config 覆盖老化参数，channels 指定通道数。"""
    payload = {
        "name": "老化任务", "script_id": script_id, "channels": config.pop("channels", 1),
        "config": {"scan_mode": False, "interval_s": 1, "max_cycles": 3, **config},
    }
    created = admin.post("/api/aging/jobs", json=payload)
    assert created.status_code == 201, created.text
    return created.json()


def channel(admin: TestClient, job_id: str, number: int = 1) -> dict:
    job = admin.get(f"/api/aging/jobs/{job_id}")
    assert job.status_code == 200, job.text
    return next(item for item in job.json()["channels"] if item["channel_no"] == number)


def wait_channel(admin: TestClient, job_id: str, predicate, number: int = 1, timeout: float = FINISH_TIMEOUT) -> dict:
    """轮询到通道满足条件为止；超时给出通道的最后状态便于定位。"""
    deadline = time.monotonic() + timeout
    item = channel(admin, job_id, number)
    while time.monotonic() < deadline:
        if predicate(item):
            return item
        time.sleep(0.1)
        item = channel(admin, job_id, number)
    raise AssertionError(f"通道未在 {timeout} 秒内满足条件：{json.dumps(item, ensure_ascii=False)}")


def finished(item: dict) -> bool:
    return not item["running"] and not item["pending"] and item["status"] != "RUNNING"


@pytest.mark.parametrize("stop", ["channels/1/stop", "stop-all"])
def test_cancel_during_spawn_only_shows_stopped_when_rescan_is_possible(admin, monkeypatch, stop):
    """把启动卡在进程创建之前，确认 STOPPED 是能立刻重新扫码的承诺。"""
    job = create_job(admin, make_script(admin, aging_definition()), scan_mode=True, max_cycles=1)
    url = f"/api/aging/jobs/{job['id']}"
    sn = {"sn": "AGE-RESUME-SPAWN"}
    manager = app_module.aging_manager
    entered, release = threading.Event(), threading.Event()
    real_process = manager._ctx.Process

    def delayed_process(**kwargs):
        entered.set()
        assert release.wait(10)
        return real_process(**kwargs)

    monkeypatch.setattr(manager._ctx, "Process", delayed_process)
    try:
        assert admin.post(f"{url}/scan", json=sn).status_code == 200
        assert entered.wait(5)
        stopped = admin.post(f"{url}/{stop}")
        assert stopped.status_code == 200
        item = stopped.json()["channels"][0]
        assert item["status"] == "STOPPED" and finished(item), item
        resumed = admin.post(f"{url}/scan", json=sn)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["channels"][0]["pending"]
        assert admin.post(f"{url}/scan", json=sn).status_code == 409
    finally:
        release.set()
    assert wait_channel(admin, job["id"], finished)["status"] == "PASS"


def in_process_spec(
    definition: dict, *, settings: dict[str, object] | None = None, metrics: list[str] | None = None,
    voltage: object = 12.3, stop_conditions: dict | None = None,
) -> dict:
    """不经接口，直接给子进程主循环准备一份 spec（单元测试用）。"""
    spec = {
        "job_id": "aging_unit", "channel_no": 7, "sn": "SN-UNIT-0001", "product_model": "AGING-1",
        "steps": extract_steps(compile_script(definition)),
        "variables": {"limit": 10},
        "comm_items": {
            "simulator": {
                "protocol": "simulator",
                "config": {**DEFAULT_PROTOCOL_CONFIGS["simulator"], "latency_ms": 0, "responses": {"AT+VOLTAGE?": voltage}},
            }
        },
        "settings": {"interval_s": 0, "duration_s": 0, "max_cycles": 2, "fail_policy": "stop", "fail_limit": 0, **(settings or {})},
        "metrics": metrics or [],
        "start_cycle": 1, "pass_count": 0, "fail_count": 0, "elapsed_s": 0, "stats": {},
    }
    if stop_conditions is not None:
        spec["stop_conditions"] = stop_conditions
    return spec


# ---------- 子进程循环（不起进程，直接跑主循环） ----------


def test_run_channel_reports_each_cycle_and_accumulates_stats() -> None:
    messages: list[dict] = []
    result = run_channel(messages.append, lambda: False, in_process_spec(aging_definition(), metrics=["voltage", "temp", "missing"]))
    assert result["status"] == "PASS" and "2 轮全部通过" in result["message"]
    assert result["cycle_count"] == result["pass_count"] == 2 and result["fail_count"] == 0
    # 指定了监控变量：只记这几个，取不到数值的（不存在的变量）跳过
    assert result["values"] == {"voltage": 12.3, "temp": 41.5}
    assert result["stats"]["voltage"] == {"min": 12.3, "max": 12.3, "sum": 24.6, "count": 2}
    kinds = [message["t"] for message in messages]
    assert kinds.count("cycle_start") == kinds.count("cycle") == 2 and kinds.count("step") == 4
    first = next(message for message in messages if message["t"] == "cycle")
    assert first["status"] == "PASS" and first["cycle"] == 1 and first["duration_ms"] >= 0
    assert [item["status"] for item in first["steps"]] == ["PASS", "PASS"]
    assert first["pass_count"] == 1 and first["elapsed_s"] >= 0
    # 每个测试项开始前都报一条进度消息（同时是心跳），带轮次与测试项名
    progress = next(message for message in messages if message["t"] == "step")
    assert progress == {"t": "step", "cycle": 1, "step": "volt", "name": "电压检查"}
    # 不指定监控变量：自动收集数值变量（流程变量、set 的变量；sn 等内置变量不算）
    messages = []
    result = run_channel(messages.append, lambda: False, in_process_spec(aging_definition()))
    assert result["values"] == {"limit": 10, "voltage": 12.3, "temp": 41.5}


def test_run_channel_stops_between_cycles_and_midway() -> None:
    # 启动前就要求停止：一轮都不跑
    result = run_channel(lambda _m: None, lambda: True, in_process_spec(aging_definition()))
    assert result["status"] == "STOPPED" and result["cycle_count"] == 0
    # 在长延时中途停止：被打断的测试项记下来，本轮不计入通过/失败，也不会开始下一轮
    messages: list[dict] = []
    state = {"stop": False}

    def send(message: dict) -> None:
        messages.append(message)
        if message["t"] == "step" and message["step"] == "wait":
            time.sleep(0.3)
            state["stop"] = True

    result = run_channel(send, lambda: state["stop"], in_process_spec(slow_definition()))
    assert result["status"] == "STOPPED" and result["cycle_count"] == result["pass_count"] == 0
    cycles = [message for message in messages if message["t"] == "cycle"]
    assert len(cycles) == 1 and cycles[0]["status"] == "STOPPED"
    assert [(item["id"], item["message"]) for item in cycles[0]["steps"]] == [("wait", "手动停止，本项未完成")]
    assert [message["t"] for message in messages].count("step") == 1
    assert messages[-1]["cycle_count"] == 0


def test_run_channel_duration_limit_and_fail_policies() -> None:
    # 运行时长到了就不再开始新的一轮：0.5 秒后停下（不设轮次上限，否则会一直跑）
    spec = in_process_spec(
        aging_definition(),
        settings={"duration_s": 0.5, "max_cycles": 0, "interval_s": 0.05},
    )
    spec["comm_items"]["simulator"]["config"]["latency_ms"] = 120
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["status"] == "PASS" and 1 <= result["pass_count"] <= 4 and result["elapsed_s"] >= 0.5
    # 遇失败即停
    result = run_channel(lambda _m: None, lambda: False, in_process_spec(aging_definition(), settings={"fail_policy": "stop"}, voltage=9.9))
    assert result["status"] == "FAIL" and "第 1 轮失败" in result["message"] and "电压检查" in result["message"]
    assert result["fail_count"] == 1
    # 继续运行：失败次数达到上限才停
    result = run_channel(
        lambda _m: None, lambda: False,
        in_process_spec(aging_definition(), settings={"fail_policy": "continue", "fail_limit": 3, "max_cycles": 0}, voltage=9.9),
    )
    assert result["status"] == "FAIL" and result["fail_count"] == 3 and "失败次数达到上限 3 次" in result["message"]
    # 继续运行且不设上限：跑满轮次后，只要出现过失败轮次通道结果就是 FAIL
    result = run_channel(
        lambda _m: None, lambda: False,
        in_process_spec(aging_definition(), settings={"fail_policy": "continue", "max_cycles": 4}, voltage=9.9),
    )
    assert result["status"] == "FAIL" and result["fail_count"] == 4 and "共 4 轮，其中失败 4 轮" in result["message"]


def test_run_channel_ends_when_server_disappears() -> None:
    def send(message: dict) -> None:
        raise _ParentGone("管道已关闭")

    with pytest.raises(_ParentGone):
        run_channel(send, lambda: False, in_process_spec(aging_definition()))


# ---------- 按变量值停止（条件评估 + 主循环集成） ----------


def test_stop_condition_helpers() -> None:
    """规则评估：边界值算满足；没记到数值（缺失/字符串）不算；任一/全部；触发文案带实测与连续轮数。"""
    lte = {"variable": "voltage", "operator": "lte", "value": 3.0}
    gte = {"variable": "current", "operator": "gte", "value": 0.5}
    assert stop_rule_met(lte, {"voltage": 3.0}) is True  # 等于阈值即“达到”
    assert stop_rule_met(gte, {"current": 3.0}) is True
    assert stop_rule_met(lte, {"voltage": 3.1}) is False
    assert stop_rule_met(lte, {}) is False  # 本轮没采集到
    assert stop_rule_met(lte, {"voltage": "2.9"}) is False  # 字符串数值不参与比较
    assert stop_conditions_met(None, {"voltage": 1}) is None  # 没配规则 = 不启用
    assert stop_conditions_met({"mode": "any", "rules": [lte, gte]}, {"voltage": 2.9}) is True
    assert stop_conditions_met({"mode": "all", "rules": [lte, gte]}, {"voltage": 2.9}) is False
    assert stop_conditions_met({"mode": "all", "rules": [lte, gte]}, {"voltage": 2.9, "current": 0.6}) is True
    assert stop_trigger_text({"mode": "any", "rules": [lte]}, {"voltage": 2.98}, 1) == "停止条件满足：voltage ≤ 3（实测 2.98）"
    text = stop_trigger_text({"mode": "all", "rules": [lte, gte]}, {"voltage": 2.98, "current": 0.6}, 3)
    assert text == "停止条件满足：voltage ≤ 3（实测 2.98）、current ≥ 0.5（实测 0.6），连续 3 轮"


def test_run_channel_stops_when_condition_met() -> None:
    # 用宽断言的监控流程（1~100 都通过），让停止条件而不是断言决定通道何时结束
    # 电压降到阈值以下：一轮后正常结束（通过），消息写明触发条件与实测值
    spec = in_process_spec(
        monitor_definition(), settings={"max_cycles": 0},
        stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "voltage", "operator": "lte", "value": 10.5}]},
        voltage=9.9,
    )
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["status"] == "PASS" and result["cycle_count"] == 1
    assert "停止条件满足" in result["message"] and "voltage ≤ 10.5" in result["message"] and "实测 9.9" in result["message"]
    # 方向相反（升到 10.5 以上，实测 9.9）永不满足 → 跑满轮次上限，普通完成消息
    spec = in_process_spec(
        monitor_definition(), settings={"max_cycles": 2},
        stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "voltage", "operator": "gte", "value": 10.5}]},
        voltage=9.9,
    )
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["status"] == "PASS" and result["cycle_count"] == 2 and "老化完成" in result["message"]
    # 全部满足才停：电压到了但温度没到（监控流程不产 temp）→ 不停，跑满轮次
    spec = in_process_spec(
        monitor_definition(), settings={"max_cycles": 2},
        stop_conditions={"mode": "all", "cycles": 1, "rules": [
            {"variable": "voltage", "operator": "lte", "value": 10.5}, {"variable": "temp", "operator": "gte", "value": 100},
        ]},
        voltage=9.9,
    )
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["cycle_count"] == 2 and "停止条件" not in result["message"]
    # 连续 3 轮都满足才停：条件每轮都满足 → 恰好第 3 轮结束，消息带连续轮数
    spec = in_process_spec(
        monitor_definition(), settings={"max_cycles": 0},
        stop_conditions={"mode": "any", "cycles": 3, "rules": [{"variable": "voltage", "operator": "lte", "value": 10.5}]},
        voltage=9.9,
    )
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["cycle_count"] == 3 and "连续 3 轮" in result["message"]
    # 失败策略优先：电压≥9 的条件与断言失败同轮发生 → 仍按“遇失败即停”收失败，不让条件把失败洗白
    spec = in_process_spec(
        aging_definition(),
        stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "voltage", "operator": "gte", "value": 9.0}]},
        voltage=9.9,
    )
    result = run_channel(lambda _m: None, lambda: False, spec)
    assert result["status"] == "FAIL" and "停止条件" not in result["message"]


def test_collect_metrics_and_extract_steps() -> None:
    context = {"sn": "SN-1", "temp": 41.5, "ok": True, "name": "x", "resp": {"status": 1, "voltage": 12.3, "raw_hex": "AA"}}
    assert collect_metrics(context, []) == {"temp": 41.5, "resp.status": 1, "resp.voltage": 12.3}
    assert collect_metrics(context, ["resp.voltage", "temp", "missing", "name"]) == {"resp.voltage": 12.3, "temp": 41.5}
    # v2 流程只有测试节点也能用于老化；带控制节点、烧录动作或没有测试项的不行
    definition = compile_script(aging_definition())
    assert [item["id"] for item in extract_steps(definition)] == ["volt", "selftest"]
    linear = control_definition()
    linear["steps"] = linear["steps"][:1] + linear["steps"][1]["then"]
    assert [item["id"] for item in extract_steps(linear)] == ["volt", "after"]
    with pytest.raises(AgingError, match="只支持按顺序执行的流程.*判断"):
        extract_steps(control_definition())
    flash = aging_definition()
    flash["steps"][0]["actions"].append({"type": "flash", "firmware": "fw.zip"})
    with pytest.raises(AgingError, match="固件烧录"):
        extract_steps(flash)
    with pytest.raises(AgingError, match="没有测试项"):
        extract_steps({"schema_version": 1, "name": "空", "product_model": "X", "variables": {}, "steps": []})


# ---------- 接口：任务、通道与参数校验 ----------


def test_job_lifecycle_and_validation(admin: TestClient) -> None:
    script_id = make_script(admin, aging_definition())
    preview = admin.get("/api/aging/flow-preview", params={"script_id": script_id}).json()
    assert preview["supported"] is True and preview["message"] == ""
    assert [item["id"] for item in preview["steps"]] == ["volt", "selftest"]
    # 监控变量候选：数值型的流程变量在前，然后是动作里保存/设置的变量
    assert preview["variables"] == ["limit", "voltage", "temp", "selftest"]
    assert [item["name"] for item in preview["comms"]] == ["simulator"]

    job = create_job(admin, script_id, scan_mode=True, channels=2, metrics=["voltage", "temp"])
    assert job["status"] == "IDLE" and job["summary"] == {"total": 2, "running": 0, "idle": 2, "pass": 0, "fail": 0, "stopped": 0}
    assert job["config"]["metrics"] == ["voltage", "temp"] and job["config"]["fail_policy"] == "stop"
    assert job["script"] == {"id": script_id, "name": "老化循环流程", "version": 1}
    assert job["product_model"] == "AGING-1" and job["operator"] == "admin"
    assert [item["channel_no"] for item in job["channels"]] == [1, 2]
    assert all(item["status"] == "IDLE" and item["sn"] is None and item["cycle_count"] == 0 for item in job["channels"])
    # 流程用到的通讯项及可替换项
    comm = job["flow_comms"][0]
    assert comm["name"] == comm["protocol"] == "simulator" and comm["label"] == "内置仿真器"
    assert {"name": "simulator", "label": "内置仿真器"} in comm["options"]

    listing = admin.get("/api/aging/jobs").json()
    assert len(listing) == 1 and listing[0]["id"] == job["id"]
    assert listing[0]["summary"]["total"] == 2 and listing[0]["status"] == "IDLE"
    assert listing[0]["config"]["scan_mode"] is True and "steps_json" not in listing[0]

    # 改名称与参数
    patched = admin.patch(f"/api/aging/jobs/{job['id']}", json={"name": "周末老化", "config": {"interval_s": 30, "scan_mode": True}})
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "周末老化" and patched.json()["config"]["interval_s"] == 30
    assert admin.patch(f"/api/aging/jobs/{job['id']}", json={"name": "   "}).status_code == 422

    # 追加通道 / 删除从未启动的通道
    job = admin.post(f"/api/aging/jobs/{job['id']}/channels", json={"count": 2}).json()
    assert [item["channel_no"] for item in job["channels"]] == [1, 2, 3, 4]
    job = admin.delete(f"/api/aging/jobs/{job['id']}/channels/4").json()
    assert [item["channel_no"] for item in job["channels"]] == [1, 2, 3]
    assert admin.post(f"/api/aging/jobs/{job['id']}/channels", json={"count": 0}).status_code == 422

    # 参数校验：监控变量名、通道数、不存在的流程、停用的流程
    bad = admin.post("/api/aging/jobs", json={"name": "x", "script_id": script_id, "config": {"metrics": ["not a name"]}})
    assert bad.status_code == 422 and "监控变量" in bad.json()["detail"]
    assert admin.post("/api/aging/jobs", json={"name": "x", "script_id": script_id, "channels": 0}).status_code == 422
    assert admin.post("/api/aging/jobs", json={"name": "  ", "script_id": script_id}).status_code == 422
    assert admin.post("/api/aging/jobs", json={"name": "x", "script_id": 999999}).status_code == 404
    assert admin.get("/api/aging/jobs/nope").status_code == 404
    assert admin.get("/api/aging/flow-preview", params={"script_id": 999999}).status_code == 404
    assert admin.delete("/api/aging/jobs/nope").status_code == 404

    control_id = make_script(admin, control_definition())
    preview = admin.get("/api/aging/flow-preview", params={"script_id": control_id}).json()
    assert preview["supported"] is False and "只支持按顺序执行的流程" in preview["message"]
    created = admin.post("/api/aging/jobs", json={"name": "x", "script_id": control_id})
    assert created.status_code == 422 and "只支持按顺序执行的流程" in created.json()["detail"]
    admin.delete(f"/api/scripts/{control_id}")
    assert admin.post("/api/aging/jobs", json={"name": "x", "script_id": control_id}).status_code == 404

    assert admin.delete(f"/api/aging/jobs/{job['id']}").status_code == 200
    assert admin.get("/api/aging/jobs").json() == []


def test_channel_setup_comm_mapping_and_reset(admin: TestClient) -> None:
    good = create_simulator(admin, "仿真-好", 12.3)
    other = admin.post("/api/protocols", json={"protocol": "tcp", "label": "TCP 设备"}).json()["name"]
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id, scan_mode=True, channels=2)
    job_id = job["id"]

    # 通讯项映射：类型必须一致；留空表示用流程自己的通讯项
    wrong = admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": other}})
    assert wrong.status_code == 422 and "不是内置仿真器类型" in wrong.json()["detail"]
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": "nope"}}).status_code == 422
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"serial": good}}).status_code == 422
    mapped = admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": good}})
    assert mapped.status_code == 200, mapped.text
    assert channel(admin, job_id, 1)["comm"] == {"simulator": good} and channel(admin, job_id, 2)["comm"] == {}
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": ""}}).status_code == 200
    assert channel(admin, job_id, 1)["comm"] == {}

    # 绑定 SN：格式校验、同一任务内不能重复；不扫码模式不需要 SN
    assert admin.post(f"/api/aging/jobs/{job_id}/channels/1/sn", json={"sn": "!!"}).status_code == 422
    assert admin.post(f"/api/aging/jobs/{job_id}/channels/1/sn", json={"sn": "SN-AGING-0001"}).status_code == 200
    duplicate = admin.post(f"/api/aging/jobs/{job_id}/channels/2/sn", json={"sn": "SN-AGING-0001"})
    assert duplicate.status_code == 409 and "通道 1" in duplicate.json()["detail"]
    assert channel(admin, job_id, 1)["sn"] == "SN-AGING-0001"
    no_scan = create_job(admin, script_id, scan_mode=False)
    refused = admin.post(f"/api/aging/jobs/{no_scan['id']}/channels/1/sn", json={"sn": "SN-AGING-0002"})
    assert refused.status_code == 409

    # 扫码模式没绑 SN 不能启动；全部启动时跳过并说明原因
    started = admin.post(f"/api/aging/jobs/{job_id}/channels/2/start")
    assert started.status_code == 409 and "没有绑定 SN" in started.json()["detail"]
    result = admin.post(f"/api/aging/jobs/{job_id}/start-all").json()
    assert result["started"] == [1] and result["skipped"] == [{"channel_no": 2, "message": "扫码模式：通道 2 还没有绑定 SN，请先扫码"}]
    wait_channel(admin, job_id, finished, 1)
    assert channel(admin, job_id, 1)["status"] == "PASS"

    # 清空通道：解绑 SN、统计清零、回到未开始；有记录的通道不能删除
    assert admin.delete(f"/api/aging/jobs/{job_id}/channels/1").status_code == 409
    cleared = admin.post(f"/api/aging/jobs/{job_id}/channels/1/reset")
    assert cleared.status_code == 200, cleared.text
    item = channel(admin, job_id, 1)
    assert item["status"] == "IDLE" and item["sn"] is None and item["cycle_count"] == 0 and item["stats"] == {}
    assert admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()["total"] == 3


def test_channel_picks_its_own_flow(admin: TestClient) -> None:
    """每个通道可以单独另选流程：设置时固化快照，启动时各跑各的；换流程会清空通讯项映射。"""
    default_id = make_script(admin, aging_definition())
    other_id = make_script(admin, single_definition())
    control_id = make_script(admin, control_definition())
    job = create_job(admin, default_id, channels=2)
    job_id = job["id"]

    # 默认：通道都跟随任务流程（custom=False，通讯项列表用任务级的，不重复下发）
    assert channel(admin, job_id, 1)["flow"] == {"script_id": None, "script_name": None, "script_version": None, "custom": False}
    assert channel(admin, job_id, 1)["flow_comms"] is None

    # 通道 2 另选流程：固化快照（流程名与版本一起存下），通道 1 不受影响
    picked = admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": other_id})
    assert picked.status_code == 200, picked.text
    flow = channel(admin, job_id, 2)["flow"]
    assert flow["custom"] is True and flow["script_id"] == other_id
    assert flow["script_name"] == "单步老化流程" and flow["script_version"] == 1
    assert [item["name"] for item in channel(admin, job_id, 2)["flow_comms"]] == ["simulator"]
    # 通道 1 仍跟随任务：flow_comms 保持 null（通讯项列表用任务级的）
    assert channel(admin, job_id, 1)["flow"]["custom"] is False and channel(admin, job_id, 1)["flow_comms"] is None

    # 校验：不存在的流程 404、含控制节点的流程 422、运行中的通道 409
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": 999999}).status_code == 404
    refused = admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": control_id})
    assert refused.status_code == 422 and "只支持按顺序执行的流程" in refused.json()["detail"]
    admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    wait_channel(admin, job_id, lambda item: item["running"] or item["pending"], 1)
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/1/script", json={"script_id": other_id}).status_code == 409
    wait_channel(admin, job_id, finished, 1)

    # 换了流程，按旧流程设置的通讯项映射就清空（映射的 key 属于旧流程，留着对不上）
    good = create_simulator(admin, "仿真-好", 12.3)
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/2/comm", json={"mapping": {"simulator": good}}).status_code == 200
    assert channel(admin, job_id, 2)["comm"] == {"simulator": good}
    admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": other_id})
    assert channel(admin, job_id, 2)["comm"] == {}

    # 通讯项映射按通道自己的流程校验：另选的流程用「仿真-好」时，“流程里的通讯项”就不再是 simulator
    custom_id = make_script(admin, single_definition(good))
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": custom_id}).status_code == 200
    wrong_ref = admin.put(f"/api/aging/jobs/{job_id}/channels/2/comm", json={"mapping": {"simulator": good}})
    assert wrong_ref.status_code == 422 and "流程里没有用到通讯项「simulator」" in wrong_ref.json()["detail"]
    ok_ref = admin.put(f"/api/aging/jobs/{job_id}/channels/2/comm", json={"mapping": {good: "simulator"}})
    assert ok_ref.status_code == 200, ok_ref.text

    # 清除另选流程：回到跟随任务，快照与通讯项列表一并还原
    cleared = admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": None})
    assert cleared.status_code == 200, cleared.text
    assert channel(admin, job_id, 2)["flow"]["custom"] is False and channel(admin, job_id, 2)["flow_comms"] is None
    assert channel(admin, job_id, 2)["comm"] == {}
    admin.delete(f"/api/scripts/{control_id}")


def test_stop_conditions_config_validation(admin: TestClient) -> None:
    """按变量值停止的配置校验：合法配置存得下，模式/方向/变量名/阈值/条数/连续轮数不合法都 422（NaN 也拦下）。"""
    script_id = make_script(admin, aging_definition())
    base = {"name": "停止条件任务", "script_id": script_id}
    rules = [
        {"variable": "voltage", "operator": "lte", "value": 3.0},
        {"variable": "resp.current", "operator": "gte", "value": 0.5},
    ]
    ok = admin.post("/api/aging/jobs", json={**base, "config": {"stop_conditions": {"mode": "all", "cycles": 2, "rules": rules}}})
    assert ok.status_code == 201, ok.text
    job = ok.json()
    assert job["config"]["stop_conditions"] == {"mode": "all", "cycles": 2, "rules": rules}
    job_id = job["id"]

    bad_configs = [
        {"stop_conditions": {"mode": "weird", "rules": []}},
        {"stop_conditions": {"mode": "any", "cycles": 0, "rules": []}},
        {"stop_conditions": {"mode": "any", "cycles": 10001, "rules": []}},
        {"stop_conditions": {"mode": "any", "rules": [{"variable": "voltage", "operator": "between", "value": 3}]}},
        {"stop_conditions": {"mode": "any", "rules": [{"variable": "not a name", "operator": "lte", "value": 3}]}},
        {"stop_conditions": {"mode": "any", "rules": [{"variable": "voltage", "operator": "lte", "value": 3}, {"variable": "voltage"}]}},
        {"stop_conditions": {"mode": "any", "rules": [{"variable": f"v{i}", "operator": "lte", "value": 1} for i in range(9)]}},
        {"stop_conditions": "电压低于 3 就停"},
    ]
    for config in bad_configs:
        refused = admin.post("/api/aging/jobs", json={**base, "config": config})
        assert refused.status_code == 422, refused.text

    # NaN 阈值顺着 JSON 原文溜进来（python json 允许 NaN 字面量）：保存时必须拦下，不能存进库里永不触发
    nan_body = json.dumps({**base, "config": {"stop_conditions": {"mode": "any", "rules": [
        {"variable": "voltage", "operator": "lte", "value": float("nan")},
    ]}}}).encode()
    nan_response = admin.post("/api/aging/jobs", content=nan_body, headers={"Content-Type": "application/json"})
    assert nan_response.status_code == 422 and "有效数字" in nan_response.json()["detail"]

    # 不传 stop_conditions（老客户端）：默认不启用；修改参数整体替换生效
    legacy = admin.post("/api/aging/jobs", json={"name": "老客户端", "script_id": script_id})
    assert legacy.status_code == 201 and legacy.json()["config"]["stop_conditions"]["rules"] == []
    patched = admin.patch(f"/api/aging/jobs/{job_id}", json={"config": {"stop_conditions": {"mode": "any", "cycles": 4, "rules": [rules[0]]}}})
    assert patched.status_code == 200, patched.text
    assert patched.json()["config"]["stop_conditions"] == {"mode": "any", "cycles": 4, "rules": [rules[0]]}
    admin.delete(f"/api/aging/jobs/{job_id}")
    admin.delete(f"/api/aging/jobs/{legacy.json()['id']}")


def test_channels_run_different_flows_independently(admin: TestClient) -> None:
    """通道 1 跑任务默认流程、通道 2 跑自己另选的流程：两个子进程各跑各的，互不影响。"""
    default_id = make_script(admin, aging_definition())
    other_id = make_script(admin, single_definition())
    job = create_job(admin, default_id, channels=2)
    job_id = job["id"]
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": other_id}).status_code == 200

    started = admin.post(f"/api/aging/jobs/{job_id}/start-all").json()
    assert started == {"started": [1, 2], "skipped": []}
    wait_channel(admin, job_id, finished, 1)
    wait_channel(admin, job_id, finished, 2)
    one, two = channel(admin, job_id, 1), channel(admin, job_id, 2)
    assert one["status"] == two["status"] == "PASS"
    # 通道 1 跑默认流程的两个测试项、记到流程变量 limit 与温度（内置仿真器的电压是字符串，不计数值）；
    # 通道 2 跑自己另选的单步流程，只有自检，一个数值变量都没有
    assert [item["id"] for item in one["steps"]] == ["volt", "selftest"]
    assert one["values"] == {"limit": 10, "temp": 41.5}
    assert [item["id"] for item in two["steps"]] == ["short"]
    assert two["values"] == {}
    one_cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()
    two_cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/2/cycles").json()
    assert one_cycles["total"] == two_cycles["total"] == 3


# ---------- 真实子进程 ----------


def test_channel_runs_in_its_own_process_and_records_cycles(admin: TestClient) -> None:
    good = create_simulator(admin, "仿真-好", 12.3)
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id, metrics=["voltage", "temp"], duration_minutes=0)
    job_id = job["id"]
    admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": good}})

    started = admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    assert started.status_code == 200, started.text
    running = wait_channel(admin, job_id, lambda item: item["pid"] is not None and not item["pending"])
    assert running["running"] is True and running["pid"] != os.getpid()
    assert running["status"] == "RUNNING" and running["started_at"]
    done = wait_channel(admin, job_id, finished)
    assert done["status"] == "PASS" and "3 轮全部通过" in done["last_message"]
    assert done["cycle_count"] == done["pass_count"] == 3 and done["fail_count"] == 0
    assert done["first_fail_at"] is None and done["pid"] is None and done["finished_at"]
    assert 0 < done["elapsed_s"] < 60 and done["values"] == {"voltage": 12.3, "temp": 41.5}
    assert done["stats"]["voltage"] == {"min": 12.3, "max": 12.3, "avg": 12.3, "count": 3}
    assert [item["status"] for item in done["steps"]] == ["PASS", "PASS"]
    # 子进程确实退出了，没有残留（通道状态先翻转，OS 进程退出有个小滞后窗口）
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _pid_alive(running["pid"]):
        time.sleep(0.05)
    assert not _pid_alive(running["pid"])

    cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()
    assert cycles["total"] == 3 and cycles["failed"] == 0
    assert [item["cycle_no"] for item in cycles["items"]] == [3, 2, 1]
    assert all(item["status"] == "PASS" and item["values"] == {"voltage": 12.3, "temp": 41.5} for item in cycles["items"])
    detail = admin.get(f"/api/aging/jobs/{job_id}/cycles/{cycles['items'][0]['id']}").json()
    assert detail["cycle_no"] == 3 and detail["steps"] is None
    assert admin.get(f"/api/aging/jobs/{job_id}/cycles/999999").status_code == 404
    assert admin.get(f"/api/aging/jobs/{job_id}/channels/9/cycles").status_code == 404

    listing = admin.get("/api/aging/jobs").json()
    assert listing[0]["status"] == "FINISHED" and listing[0]["cycles"] == 3 and listing[0]["fails"] == 0
    text = admin.get(f"/api/aging/jobs/{job_id}/export").text
    assert text.startswith("\ufeff通道,SN,轮次,状态,开始时间,耗时(ms),消息,voltage,temp\r\n")
    assert text.count("\r\n") == 4 and ",未开始," not in text and ",通过," in text


def test_stop_is_prompt_and_channel_resumes_where_it_stopped(admin: TestClient) -> None:
    script_id = make_script(admin, slow_definition())
    job = create_job(admin, script_id, max_cycles=0, interval_s=5)
    job_id = job["id"]
    admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    running = wait_channel(admin, job_id, lambda item: item["current_step"] == "wait" and item["pid"] is not None)
    pid = running["pid"]
    time.sleep(0.4)  # 进到 sleep 动作里再停：停止不必等 sleep 睡完
    stop_at = time.monotonic()
    stopped = admin.post(f"/api/aging/jobs/{job_id}/channels/1/stop")
    assert stopped.status_code == 200
    # stopping 是瞬态标志：子进程确认快时下一次查询已经是 STOPPED，两种状态都算“停止已受理”。
    # 慢 runner 上这个标志第一次查询可能还没可见（管理线程还没把停止请求落到通道上）：
    # 给一个短暂的就绪窗口——停止是否真的及时生效，由下面的 <4s 完成断言和轮次记录把关
    deadline = time.monotonic() + 2.5
    after_stop = channel(admin, job_id, 1)
    while time.monotonic() < deadline and not (after_stop["stopping"] is True or after_stop["status"] == "STOPPED"):
        time.sleep(0.05)
        after_stop = channel(admin, job_id, 1)
    assert after_stop["stopping"] is True or after_stop["status"] == "STOPPED", after_stop
    done = wait_channel(admin, job_id, finished, timeout=20)
    assert time.monotonic() - stop_at < 4, "停止应在 sleep 中途生效，而不是等测试项超时"
    assert done["status"] == "STOPPED" and done["last_message"] == "手动停止"
    # 通道状态先于 OS 进程退出：进程真正消失要等收尾，慢机上有一个小窗口
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    assert done["cycle_count"] == 0 and not _pid_alive(pid)
    cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()
    assert cycles["total"] == 1 and cycles["items"][0]["status"] == "STOPPED"
    detail = admin.get(f"/api/aging/jobs/{job_id}/cycles/{cycles['items'][0]['id']}").json()
    assert detail["steps"][0]["id"] == "wait" and detail["steps"][0]["message"] == "手动停止，本项未完成"
    # 运行中：不能删任务、不能重复启动、不能清空、不能改通讯项
    admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    wait_channel(admin, job_id, lambda item: item["pid"] is not None and not item["pending"])
    assert admin.delete(f"/api/aging/jobs/{job_id}").status_code == 409
    assert admin.post(f"/api/aging/jobs/{job_id}/channels/1/start").status_code == 409
    assert admin.post(f"/api/aging/jobs/{job_id}/channels/1/reset").status_code == 409
    assert admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {}}).status_code == 409
    admin.post(f"/api/aging/jobs/{job_id}/stop-all")
    assert wait_channel(admin, job_id, finished, timeout=20)["status"] == "STOPPED"
    # 继续老化：轮次编号接着累计（被打断的那轮不算）
    admin.post(f"/api/aging/jobs/{job_id}/channels/1/start")
    resumed = wait_channel(admin, job_id, lambda item: item["cycle_count"] >= 2)
    assert resumed["running"] and resumed["cycle_count"] == 2
    admin.post(f"/api/aging/jobs/{job_id}/channels/1/stop")
    final = wait_channel(admin, job_id, finished, timeout=20)
    assert final["status"] == "STOPPED" and final["cycle_count"] >= 2
    numbers = [item["cycle_no"] for item in admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles", params={"status": "PASS"}).json()["items"]]
    assert numbers == [2, 1]
    assert admin.delete(f"/api/aging/jobs/{job_id}").status_code == 200
    assert admin.get("/api/aging/jobs").json() == []


def test_scan_mode_puts_each_sn_on_a_free_channel(admin: TestClient) -> None:
    good = create_simulator(admin, "仿真-好", 12.3)
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id, scan_mode=True, channels=2, metrics=["voltage", "temp"])
    job_id = job["id"]
    admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": good}})

    first = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0001"})
    assert first.status_code == 200, first.text
    assert channel(admin, job_id, 1)["sn"] == "SN-AGING-0001" and channel(admin, job_id, 2)["sn"] is None
    second = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0002"})
    assert second.status_code == 200 and channel(admin, job_id, 2)["sn"] == "SN-AGING-0002"
    # 正在老化的 SN 不能再上通道；没有空闲通道时提示
    busy = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0001"})
    assert busy.status_code == 409 and "正在通道 1 老化" in busy.json()["detail"]
    full = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0003"})
    assert full.status_code == 409 and "没有空闲通道" in full.json()["detail"]
    assert admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "bad sn"}).status_code == 422
    wait_channel(admin, job_id, finished, 1)
    wait_channel(admin, job_id, finished, 2)
    one, two = channel(admin, job_id, 1), channel(admin, job_id, 2)
    assert one["status"] == two["status"] == "PASS"
    # 通道 1 换用了“仿真-好”（数值电压），通道 2 用内置仿真器（电压是字符串，不记录）
    assert one["values"] == {"voltage": 12.3, "temp": 41.5} and two["values"] == {"temp": 41.5}
    # 已完成的 SN 再扫：拒绝；不扫码的任务不能用扫码上通道
    done = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0001"})
    assert done.status_code == 409 and done.json()["detail"] == "该 SN 已在通道 1 完成老化（通过）"
    # 新 SN 上到通道 1：上一台的统计清零，轮次记录仍按各自的 SN 留档
    third = admin.post(f"/api/aging/jobs/{job_id}/scan", json={"sn": "SN-AGING-0003"})
    assert third.status_code == 200, third.text
    fresh = channel(admin, job_id, 1)
    # 上一台跑了 3 轮，清零后新 SN 从 0 开始；worker 启动很快，读到这里时可能已经跑完第 1 轮
    #（Windows CI 上调度更慢、更容易读到 1），所以按 ≤1 断言——关键是绝不继承上一台的 3 轮。
    assert fresh["sn"] == "SN-AGING-0003" and fresh["cycle_count"] <= 1 and fresh["pass_count"] <= 1
    admin.post(f"/api/aging/jobs/{job_id}/stop-all")
    wait_channel(admin, job_id, finished, 1)
    rows = admin.get(f"/api/aging/jobs/{job_id}/export", params={"channel_no": 1}).text
    # 通道 1 上第一台的 3 轮都按原 SN 留档；第二台刚上通道就停了，最多只有一轮“已停止”的记录
    assert rows.count("SN-AGING-0001") == 3 and rows.count("SN-AGING-0003") <= 1
    by_sn = admin.get(f"/api/aging/jobs/{job_id}/export", params={"sn": "SN-AGING-0001"}).text
    assert by_sn.count("\r\n") == 4
    no_scan = create_job(admin, script_id, scan_mode=False)
    refused = admin.post(f"/api/aging/jobs/{no_scan['id']}/scan", json={"sn": "SN-AGING-0004"})
    assert refused.status_code == 409


def test_one_failing_channel_does_not_affect_the_others(admin: TestClient) -> None:
    bad = create_simulator(admin, "仿真-坏", 9.9)
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id, channels=2, max_cycles=4, fail_policy="stop")
    job_id = job["id"]
    admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": bad}})
    started = admin.post(f"/api/aging/jobs/{job_id}/start-all").json()
    assert started == {"started": [1, 2], "skipped": []}
    failed = wait_channel(admin, job_id, finished, 1)
    assert failed["status"] == "FAIL" and "第 1 轮失败" in failed["last_message"] and "电压检查" in failed["last_message"]
    assert failed["cycle_count"] == 1 and failed["fail_count"] == 1 and failed["first_fail_cycle"] == 1
    # 通道 1 已经失败停下时，通道 2 还在跑，并且最终跑满
    assert channel(admin, job_id, 2)["status"] == "RUNNING"
    passed = wait_channel(admin, job_id, finished, 2)
    assert passed["status"] == "PASS" and passed["cycle_count"] == 4
    listing = admin.get("/api/aging/jobs").json()[0]
    assert listing["summary"] == {"total": 2, "running": 0, "idle": 0, "pass": 1, "fail": 1, "stopped": 0}
    assert listing["status"] == "FINISHED" and listing["fails"] == 1
    cycles = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()
    assert cycles["total"] == 1 and cycles["failed"] == 1
    detail = admin.get(f"/api/aging/jobs/{job_id}/cycles/{cycles['items'][0]['id']}").json()
    assert detail["status"] == "FAIL"
    assert [item["status"] for item in detail["steps"]] == ["FAIL", "FAIL"]
    assert detail["steps"][0]["message"] and detail["steps"][0]["actual"] == "9.9"
    assert detail["steps"][1]["message"] == "前序测试失败，本项未执行"
    only_failed = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles", params={"status": "FAIL", "limit": 1}).json()
    assert len(only_failed["items"]) == 1
    assert admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles", params={"status": "WEIRD"}).status_code == 422


def test_fail_limit_with_continue_policy(admin: TestClient) -> None:
    bad = create_simulator(admin, "仿真-坏", 9.9)
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id, max_cycles=0, fail_policy="continue", fail_limit=3)
    admin.put(f"/api/aging/jobs/{job['id']}/channels/1/comm", json={"mapping": {"simulator": bad}})
    admin.post(f"/api/aging/jobs/{job['id']}/channels/1/start")
    done = wait_channel(admin, job["id"], finished)
    assert done["status"] == "FAIL" and "失败次数达到上限 3 次" in done["last_message"]
    assert done["cycle_count"] == done["fail_count"] == 3


def monitor_definition() -> dict:
    """只采电压不严判的流程：断言区间放宽到 1~100，好坏电压都通过，给“按变量值停止”的集成测试用。"""
    return {
        "schema_version": 1, "name": "电压监控流程", "product_model": "AGING-1", "variables": {},
        "steps": [step("volt", "电压采集", [
            {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
            {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [1.0, 100.0]},
        ])],
    }


def test_stop_condition_ends_one_channel_while_another_keeps_running(admin: TestClient) -> None:
    """真实子进程：同一任务两个通道接不同电压的设备，电压降到阈值的通道提前结束，另一个跑满轮次。

    任务只勾了 temp 一个监控变量——停止条件的 voltage 变量靠“自动并入监控变量”才每轮有值，
    通道 1 能在第 1 轮后停住本身就证明了这个合并生效。
    """
    good = create_simulator(admin, "仿真-好", 12.3)
    bad = create_simulator(admin, "仿真-坏", 9.9)
    script_id = make_script(admin, monitor_definition())
    job = create_job(
        admin, script_id, channels=2, metrics=["temp"],
        stop_conditions={"mode": "any", "cycles": 1, "rules": [{"variable": "voltage", "operator": "lte", "value": 10.5}]},
    )
    job_id = job["id"]
    admin.put(f"/api/aging/jobs/{job_id}/channels/1/comm", json={"mapping": {"simulator": bad}})
    admin.put(f"/api/aging/jobs/{job_id}/channels/2/comm", json={"mapping": {"simulator": good}})
    started = admin.post(f"/api/aging/jobs/{job_id}/start-all").json()
    assert started == {"started": [1, 2], "skipped": []}

    stopped = wait_channel(admin, job_id, finished, 1)
    assert stopped["status"] == "PASS" and stopped["cycle_count"] == 1
    assert "停止条件满足" in stopped["last_message"] and "voltage ≤ 10.5" in stopped["last_message"] and "实测 9.9" in stopped["last_message"]
    passed = wait_channel(admin, job_id, finished, 2)
    assert passed["status"] == "PASS" and passed["cycle_count"] == 3 and "停止条件" not in passed["last_message"]
    assert stopped["values"] == {"voltage": 9.9} and passed["values"] == {"voltage": 12.3}
    rows = admin.get(f"/api/aging/jobs/{job_id}/channels/1/cycles").json()["items"]
    assert rows[0]["values"] == {"voltage": 9.9}


# ---------- 恢复、孤儿进程保护、权限 ----------


def test_server_restart_marks_running_channels_interrupted(admin: TestClient) -> None:
    script_id = make_script(admin, aging_definition())
    job = create_job(admin, script_id)
    app_module.database.execute(
        "UPDATE aging_channels SET status = 'RUNNING', pid = 4242, last_message = '通道运行中' WHERE job_id = ? AND channel_no = 1",
        (job["id"],),
    )
    app_module.aging_manager.recover()
    item = channel(admin, job["id"], 1)
    assert item["status"] == "INTERRUPTED" and item["pid"] is None and "服务重启" in item["last_message"]
    assert app_module.aging_manager.is_running(job["id"], 1) is False
    # 中断的通道可以直接重新启动（不需要扫码）
    assert admin.post(f"/api/aging/jobs/{job['id']}/channels/1/start").status_code == 200
    assert wait_channel(admin, job["id"], finished)["status"] == "PASS"


def test_worker_exits_when_server_pipe_closes_and_on_stop_command() -> None:
    """服务端异常退出（管道关闭）时子进程必须自行结束，不留孤儿进程；正常停止走 stop 命令。"""
    context = multiprocessing.get_context("spawn")
    spec = in_process_spec(slow_definition(), settings={"max_cycles": 0, "interval_s": 30})
    parent, child = context.Pipe(duplex=True)
    process = context.Process(target=channel_worker_main, args=(child, spec), daemon=True)
    process.start()
    child.close()
    assert parent.poll(30), "子进程应报出开始消息"
    parent.close()  # 模拟服务端消失
    process.join(20)
    assert not process.is_alive(), "管道关闭后子进程仍在运行"

    parent, child = context.Pipe(duplex=True)
    process = context.Process(target=channel_worker_main, args=(child, spec), daemon=True)
    process.start()
    child.close()
    assert parent.poll(30)
    parent.send({"cmd": "stop"})
    messages = []
    while True:
        try:
            messages.append(parent.recv())
        except EOFError:
            break
    process.join(20)
    assert messages[-1]["t"] == "done" and messages[-1]["status"] == "STOPPED"


def test_aging_feature_gate(admin: TestClient) -> None:
    """没有“老化测试”功能的账号进不了老化接口；操作工默认功能含老化测试。"""
    created = admin.post("/api/auth/users", json={
        "username": "no_aging", "display_name": "无老化权限", "role": "operator", "password": "operator123",
        "features": ["reports"],
    })
    assert created.status_code == 201, created.text
    denied = TestClient(app_module.app)
    login(denied, "no_aging", "operator123")
    assert denied.get("/api/aging/jobs").status_code == 403
    assert denied.post("/api/aging/jobs", json={"name": "x", "script_id": 1}).status_code == 403
    operator = TestClient(app_module.app)
    login(operator, "operator", "operator123")
    assert operator.get("/api/aging/jobs").status_code == 200
    anonymous = TestClient(app_module.app)
    assert anonymous.get("/api/aging/jobs").status_code == 401


def test_manager_reports_spawn_failure_on_the_channel(tmp_path, monkeypatch) -> None:
    """子进程拉不起来（系统资源不足等）：通道标为 ERROR 并说明原因，而不是一直显示运行中。"""
    database = Database(tmp_path / "aging-spawn.db")
    database.initialize()
    manager = AgingManager(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aging_jobs(id, name, product_model, script_id, script_version, script_name, steps_json, "
            "variables_json, config_json, operator, created_at) VALUES ('aging_x', 't', 'P', 1, 1, 's', '[]', '{}', ?, 'op', '2026-01-01T00:00:00.000Z')",
            (json.dumps({"scan_mode": False, "interval_s": 1, "duration_minutes": 0, "max_cycles": 0, "fail_policy": "stop", "fail_limit": 0, "metrics": []}),),
        )
        connection.execute("INSERT INTO aging_channels(job_id, channel_no, status) VALUES ('aging_x', 1, 'RUNNING')")
    def broken_process(**_kwargs):
        raise OSError("资源不足")

    monkeypatch.setattr(manager._ctx, "Process", broken_process)
    manager._spawn(("aging_x", 1, {"steps": [], "settings": {"interval_s": 1}, "sn": ""}))
    row = database.one("SELECT status, last_message, pid FROM aging_channels WHERE job_id = 'aging_x'")
    assert row["status"] == "ERROR" and "通道进程启动失败" in row["last_message"] and row["pid"] is None
    assert manager.is_running("aging_x", 1) is False
