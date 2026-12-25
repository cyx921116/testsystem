"""测试项收尾清理（cleanup_actions）与立即中止在途设备通讯的执行器/协议测试。"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.executor as executor_module
import testsystem.protocols as protocols_module
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.protocols import CommandInterrupted, create_protocol


def _cleanup_carvera_ops(wired: bool = True, wp: bool = True) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    if wired:
        ops.append({"type": "execute", "operation": "tool_sensor_power_off", "params": {"timeout_ms": 5000}})
    if wp:
        ops.append({"type": "execute", "operation": "raw", "params": {"command": "M494.2", "timeout_ms": 5000}})
    return ops


def _blocking_laser_step(step_id: str = "laser_block", timeout_ms: int = 60000) -> dict[str, Any]:
    return {
        "type": "test", "id": step_id, "name": "激光后长阻塞项", "protocol": "carvera",
        "timeout_ms": 120000, "retries": 0, "on_fail": "stop",
        "actions": [
            {"type": "execute", "operation": "tool_sensor_power_on", "params": {}},
            {"type": "execute", "operation": "raw", "params": {"command": "M494.0", "timeout_ms": 5000}},
            {
                "type": "execute", "operation": "wait_for",
                "params": {
                    "source": "status", "path": "state", "operator": "equals",
                    "expected": "Run", "timeout_ms": timeout_ms, "poll_ms": 50,
                },
            },
        ],
        "cleanup_actions": _cleanup_carvera_ops(),
    }


@pytest.fixture()
def sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "cleanup-abort.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 5000, "model": "A1SATC", "sn": "A1SA012601R0100999",
            "version": "0.0.13.0.0.9", "atc_script_delay_s": 0.02,
        }),),
    )
    database.save_setting("report_save_dir", "")

    created: list[Any] = []
    off_calls: list[str] = []
    orig_create = executor_module.create_protocol
    orig_execute = protocols_module.CarveraProtocol.execute

    def tracked_create(kind, config):
        proto = orig_create(kind, config)
        created.append(proto)
        return proto

    def tracked_execute(self, operation, params):
        if operation == "tool_sensor_power_off":
            off_calls.append(operation)
        return orig_execute(self, operation, params)

    monkeypatch.setattr(executor_module, "create_protocol", tracked_create)
    monkeypatch.setattr(protocols_module.CarveraProtocol, "execute", tracked_execute)

    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200
    yield client, database, created, off_calls

    for interaction in list(app_module.executor.interactions.values()):
        with app_module.executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while app_module.executor.interactions and time.monotonic() < deadline:
        time.sleep(0.05)


def _create_script(client: TestClient, steps: list[dict[str, Any]], name: str = "清理与中止测试") -> int:
    created = client.post("/api/scripts", json={"definition": {
        "schema_version": 2, "name": name, "product_model": "MAKERA_A1S", "steps": steps,
    }})
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


def _start_production(client: TestClient, script_id: int, sn: str) -> str:
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scan.status_code == 200 and scan.json()["can_start"], scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return str(started.json()["id"])


def _wait_until(fn, timeout_s: float = 5.0, interval: float = 0.02) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"等待超时（{timeout_s}s）")


def _get_run(client: TestClient, run_id: str) -> dict[str, Any]:
    resp = client.get(f"/api/test-runs/{run_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _wait_finished(client: TestClient, run_id: str, timeout_s: float = 5.0) -> dict[str, Any]:
    return _wait_until(
        lambda: (lambda r: r if r["status"] != "RUNNING" else None)(_get_run(client, run_id)),
        timeout_s=timeout_s,
    )


def test_cleanup_actions_compiler_rules_v1_and_v2() -> None:
    v1 = compile_script({
        "schema_version": 1, "name": "v1", "product_model": "MAKERA_A1S",
        "steps": [{
            "type": "test", "id": "s1", "name": "s1", "protocol": "carvera", "timeout_ms": 5000,
            "actions": [{"type": "sleep", "duration_ms": 10}],
            "cleanup_actions": _cleanup_carvera_ops(),
        }],
    })
    assert v1["steps"][0]["cleanup_actions"] == _cleanup_carvera_ops()

    v2 = compile_script({
        "schema_version": 2, "name": "v2", "product_model": "MAKERA_A1S",
        "steps": [_blocking_laser_step("s2")],
    })
    assert v2["steps"][0]["cleanup_actions"] == _cleanup_carvera_ops()

    for bad_action, msg in [
        ({"type": "confirm", "message": "清理弹窗"}, "交互弹窗"),
        ({"type": "input", "variable": "x", "message": "填数"}, "交互弹窗"),
    ]:
        with pytest.raises(ScriptValidationError, match=msg):
            compile_script({
                "schema_version": 2, "name": "bad", "product_model": "MAKERA_A1S",
                "steps": [{
                    "type": "test", "id": "s", "name": "s", "protocol": "carvera",
                    "actions": [{"type": "sleep", "duration_ms": 10}],
                    "cleanup_actions": [bad_action],
                }],
            })

    popped = compile_script({
        "schema_version": 1, "name": "empty", "product_model": "MAKERA_A1S",
        "steps": [{
            "type": "test", "id": "s", "name": "s", "protocol": "carvera",
            "actions": [{"type": "sleep", "duration_ms": 10}], "cleanup_actions": [],
        }],
    })
    assert "cleanup_actions" not in popped["steps"][0]


def test_protocol_interrupt_breaks_blocking_wait_and_cleanup_protection() -> None:
    protocol = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    protocol.connect()
    sim = protocol._io.device
    sim.tool_sensor_pwr = 1

    raised: list[BaseException] = []

    def worker() -> None:
        try:
            protocol.execute("wait_for", {
                "source": "status", "path": "state", "operator": "equals",
                "expected": "Run", "timeout_ms": 30000, "poll_ms": 50,
            })
        except BaseException as exc:  # noqa: BLE001 - 测试捕获并断言异常类型
            raised.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    time.sleep(0.3)
    assert thread.is_alive()
    assert protocol._io_holders > 0

    realtime_sent: list[str] = []
    orig_rt = protocol.send_realtime

    def record_rt(data: str) -> None:
        realtime_sent.append(data)
        orig_rt(data)

    protocol.send_realtime = record_rt  # type: ignore[method-assign]
    started = time.monotonic()
    protocol.interrupt(send_abort=True)
    thread.join(timeout=3.0)
    elapsed = time.monotonic() - started
    assert not thread.is_alive(), f"在途 wait_for 未被立即打断，已耗时 {elapsed:.2f}s"
    assert elapsed < 3.0
    assert len(raised) == 1 and isinstance(raised[0], CommandInterrupted), raised
    assert protocol._io_holders == 0
    assert "abort" in realtime_sent  # 设备正忙时实时下发了 abort 停机

    # 收尾保护期间即使再次收到 interrupt()，清理指令也照常执行且不被取消事件打断
    protocol.begin_cleanup()
    protocol.interrupt(send_abort=True)
    try:
        protocol.execute("tool_sensor_power_off", {"timeout_ms": 5000})
        protocol.request("M494.2", timeout_ms=5000)
        assert sim.tool_sensor_pwr == 0
        assert sim.wp_laser_keepalive is False
    finally:
        protocol.end_cleanup()
    protocol.close()


def test_production_stop_button_interrupts_inflight_and_runs_cleanup(sim_client) -> None:
    client, database, created, _ = sim_client
    sid = _create_script(client, [_blocking_laser_step("lp_stop")])
    run_id = _start_production(client, sid, "CLEAN-STOP-001")

    sim = _wait_until(lambda: next((p._io.device for p in created if getattr(p, "_io", None) and p._io.device.tool_sensor_pwr == 1), None))
    _wait_until(lambda: any(p._io.device.tool_sensor_pwr == 1 for p in created))
    time.sleep(0.25)  # 确保已经进入 60s 的 wait_for 阻塞

    t0 = time.monotonic()
    stopped = client.post(f"/api/test-runs/{run_id}/stop")
    assert stopped.status_code == 200, stopped.text
    run = _wait_finished(client, run_id, timeout_s=5.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 4.0, f"停止按钮未立即终止在途指令：耗时 {elapsed:.2f}s"
    assert run["status"] == "FAIL" and "终止" in str(run.get("error") or ""), run.get("error")
    assert sim.tool_sensor_pwr == 0 and sim.wp_laser_keepalive is False


def test_debug_stop_interrupts_inflight_and_runs_cleanup(sim_client) -> None:
    client, database, created, _ = sim_client
    sid = _create_script(client, [_blocking_laser_step("lp_dbg_stop")])
    created_run = client.post("/api/test-runs", json={
        "sn": "DBG-CLEAN-STOP", "script_id": sid, "debug": {"breakpoints": []},
    })
    assert created_run.status_code == 201, created_run.text
    run_id = str(created_run.json()["id"])
    _wait_until(lambda: _get_run(client, run_id).get("debug", {}).get("paused"))
    cont = client.post(f"/api/test-runs/{run_id}/debug", json={"command": "continue"})
    assert cont.status_code == 200, cont.text

    sim = _wait_until(lambda: next((p._io.device for p in created if p._io.device.tool_sensor_pwr == 1), None))
    time.sleep(0.25)  # 进入阻塞等待

    t0 = time.monotonic()
    resp = client.post(f"/api/test-runs/{run_id}/debug", json={"command": "stop"})
    assert resp.status_code == 200, resp.text
    run = _wait_finished(client, run_id, timeout_s=5.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 4.0, f"调试中止未立即打断在途指令：耗时 {elapsed:.2f}s"
    assert run["status"] == "FAIL" and "调试" in str(run.get("error") or ""), run.get("error")
    assert sim.tool_sensor_pwr == 0 and sim.wp_laser_keepalive is False


def _modal_laser_step() -> dict[str, Any]:
    return {
        "type": "test", "id": "lp_modal", "name": "探针激光弹窗判定", "protocol": "carvera",
        "timeout_ms": 120000, "retries": 0, "on_fail": "continue",
        "actions": [
            {"type": "execute", "operation": "tool_sensor_power_on", "params": {}},
            {"type": "execute", "operation": "raw", "params": {"command": "M494.0", "timeout_ms": 5000}},
            {"type": "confirm", "message": "观察探针激光后点继续"},
            {"type": "execute", "operation": "tool_sensor_power_off", "params": {}},
            {
                "type": "input", "variable": "judge_lp", "input_mode": "yes_no",
                "message": "刚才激光是否正常点亮？",
            },
            {"type": "assert", "actual": "judge_lp", "operator": "equals", "expected": 1,
             "message": "探针激光目视不合格（人工选择否）"},
        ],
        "cleanup_actions": _cleanup_carvera_ops(),
    }


def _wait_popup(client: TestClient, run_id: str, kind: str) -> dict[str, Any]:
    def find():
        run = _get_run(client, run_id)
        for popup in run.get("interactions") or []:
            if popup["kind"] == kind:
                return popup
        return None
    return _wait_until(find, timeout_s=5.0)


def _answer(client: TestClient, run_id: str, popup: dict[str, Any], action: str, value: Any = None):
    return client.post(f"/api/test-runs/{run_id}/interaction", json={
        "interaction_id": popup["id"], "action": action, "value": value,
    })


def test_modal_abort_runs_cleanup_immediately(sim_client) -> None:
    client, database, created, off_calls = sim_client
    sid = _create_script(client, [_modal_laser_step()])
    run_id = _start_production(client, sid, "MODAL-ABORT-1")
    popup = _wait_popup(client, run_id, "confirm")
    sim = _wait_until(lambda: next((p._io.device for p in created if p._io.device.tool_sensor_pwr == 1), None))
    off_before = len(off_calls)

    t0 = time.monotonic()
    resp = _answer(client, run_id, popup, "abort")
    assert resp.status_code == 200, resp.text
    run = _wait_finished(client, run_id, timeout_s=5.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert run["status"] == "FAIL"
    assert sim.tool_sensor_pwr == 0 and sim.wp_laser_keepalive is False
    assert len(off_calls) > off_before  # 关激光由 cleanup_actions 执行（主流程里的 M832 尚未走到）


def test_modal_retry_runs_cleanup_between_attempts(sim_client) -> None:
    client, database, created, off_calls = sim_client
    sid = _create_script(client, [_modal_laser_step()])
    run_id = _start_production(client, sid, "MODAL-RETRY-1")

    popup1 = _wait_popup(client, run_id, "confirm")
    _wait_until(lambda: any(p._io.device.tool_sensor_pwr == 1 for p in created))
    assert _answer(client, run_id, popup1, "retry").status_code == 200

    # 第一次尝试被 OperatorRetry 打断后，收尾清理已把供电关回 0，随后第二次尝试重新开灯弹窗
    _wait_until(lambda: len(off_calls) >= 1, timeout_s=3.0)
    popup2 = _wait_until(
        lambda: next(
            (p for p in (_get_run(client, run_id).get("interactions") or [])
             if p["kind"] == "confirm" and p["id"] != popup1["id"]),
            None,
        ),
        timeout_s=5.0,
    )
    assert _answer(client, run_id, popup2, "confirm").status_code == 200
    inp = _wait_popup(client, run_id, "input")
    assert inp.get("input_mode") == "yes_no"
    assert _answer(client, run_id, inp, "input", 1).status_code == 200
    run = _wait_finished(client, run_id, timeout_s=5.0)

    assert run["status"] == "PASS", run.get("error")
    assert len(off_calls) >= 2  # 第一次尝试收尾清理 + 第二次尝试主流程关灯
    assert run["items"][0]["attempts"] == 2


def test_modal_judge_no_fails_after_cleanup_state_off(sim_client) -> None:
    client, database, created, _ = sim_client
    sid = _create_script(client, [_modal_laser_step()])
    run_id = _start_production(client, sid, "MODAL-NO-1")

    popup = _wait_popup(client, run_id, "confirm")
    assert _answer(client, run_id, popup, "confirm").status_code == 200
    inp = _wait_popup(client, run_id, "input")
    assert _answer(client, run_id, inp, "input", 0).status_code == 200
    run = _wait_finished(client, run_id, timeout_s=5.0)

    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["status"] == "FAIL" and "否" in str(item.get("message") or "")
    assert created and all(p._io.device.tool_sensor_pwr == 0 and not p._io.device.wp_laser_keepalive for p in created)


def test_cleanup_action_failure_does_not_skip_later_cleanup(sim_client) -> None:
    client, database, created, _ = sim_client
    step = {
        "type": "test", "id": "cleanup_isolate", "name": "清理异常隔离", "protocol": "carvera",
        "timeout_ms": 60000, "retries": 0, "on_fail": "stop",
        "actions": [
            {"type": "execute", "operation": "tool_sensor_power_on", "params": {}},
            {"type": "execute", "operation": "raw", "params": {"command": "M494.0", "timeout_ms": 5000}},
            {"type": "assert", "actual": 1, "operator": "equals", "expected": 2, "message": "故意失败"},
        ],
        "cleanup_actions": [
            {"type": "execute", "operation": "not_exist_cleanup_op_xyz", "params": {}},
            *_cleanup_carvera_ops(),
        ],
    }
    sid = _create_script(client, [step])
    run_id = _start_production(client, sid, "CLEAN-ISO-1")
    _wait_until(lambda: any(p._io.device.tool_sensor_pwr == 1 for p in created))
    run = _wait_finished(client, run_id, timeout_s=5.0)

    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["status"] == "FAIL"
    assert any("收尾清理第 1 个动作未成功" in str(p.get("label")) for p in item.get("prints") or []), item.get("prints")
    assert created and all(p._io.device.tool_sensor_pwr == 0 and not p._io.device.wp_laser_keepalive for p in created)


def test_v1_script_cleanup_runs_on_failure(sim_client) -> None:
    client, database, created, _ = sim_client
    v1_step = {
        "type": "test", "id": "v1_lp", "name": "v1激光清理", "protocol": "carvera",
        "timeout_ms": 30000, "retries": 0, "on_fail": "stop",
        "actions": [
            {"type": "execute", "operation": "tool_sensor_power_on", "params": {}},
            {"type": "execute", "operation": "raw", "params": {"command": "M494.0", "timeout_ms": 5000}},
            {"type": "assert", "actual": 1, "operator": "equals", "expected": 2},
        ],
        "cleanup_actions": _cleanup_carvera_ops(),
    }
    created_resp = client.post("/api/scripts", json={"definition": {
        "schema_version": 1, "name": "v1清理测试", "product_model": "MAKERA_A1S", "steps": [v1_step],
    }})
    assert created_resp.status_code == 201, created_resp.text
    sid = int(created_resp.json()["id"])
    run_id = _start_production(client, sid, "V1-CLEAN-1")
    run = _wait_finished(client, run_id, timeout_s=5.0)
    assert run["status"] == "FAIL"
    assert created and all(p._io.device.tool_sensor_pwr == 0 and not p._io.device.wp_laser_keepalive for p in created)


def test_command_interrupted_outside_action_io_still_finalizes_run(sim_client, monkeypatch) -> None:
    """在 _execute_actions 之外的非 _io_call 路径抛出 CommandInterrupted 时，仍走标准中止落库与收尾清理。"""
    client, database, created, _ = sim_client

    def raise_interrupted(*args, **kwargs):
        raise CommandInterrupted("模拟弹窗诊断刷新触发通讯中断")

    monkeypatch.setattr(executor_module.TestExecutor, "_wait_interaction", raise_interrupted)
    step = {
        "type": "test", "id": "outside_io", "name": "弹窗外层中断", "protocol": "carvera",
        "timeout_ms": 30000, "retries": 0, "on_fail": "stop",
        "actions": [
            {"type": "execute", "operation": "tool_sensor_power_on", "params": {}},
            {"type": "confirm", "message": "不会真正弹出的确认"},
        ],
        "cleanup_actions": _cleanup_carvera_ops(wired=True, wp=False),
    }
    sid = _create_script(client, [step])
    run_id = _start_production(client, sid, "OUTSIDE-IO-1")
    run = _wait_finished(client, run_id, timeout_s=5.0)

    assert run["status"] == "FAIL"
    assert run.get("error") == "操作员终止了测试", run.get("error")
    assert created and all(p._io.device.tool_sensor_pwr == 0 for p in created)


def test_parallel_branch_cleanup_never_touches_sibling_protocols(monkeypatch) -> None:
    """分支 A 收尾清理只保护本分支协议缓存；兄弟分支协议不被 begin_cleanup，停止/打断仍即时生效。"""
    from testsystem.executor import TestExecutor

    executor = TestExecutor.__new__(TestExecutor)
    executor._run_protocols_lock = threading.Lock()
    executor._run_protocols = {}
    pa = create_protocol("carvera", {"transport": "simulator"})
    pb = create_protocol("carvera", {"transport": "simulator"})
    executor._run_protocols["run-x"] = {pa, pb}

    entered = threading.Event()
    release = threading.Event()

    def fake_exec(step, *args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return None, None, []

    monkeypatch.setattr(executor, "_execute_actions", fake_exec)
    errors: list[BaseException] = []

    def run_cleanup() -> None:
        try:
            executor._run_cleanup_actions(
                {"id": "a_item", "actions": [], "cleanup_actions": [{"type": "execute", "operation": "light_off", "params": {}}]},
                {"run_id": "run-x"}, {"carvera": pa}, {}, "a_item", [], 1,
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=run_cleanup)
    thread.start()
    assert entered.wait(timeout=3)
    try:
        assert pa._in_cleanup.is_set() is True
        assert pb._in_cleanup.is_set() is False
        pb.interrupt(send_abort=True)
        assert pb._cancel_event.is_set() is True
    finally:
        release.set()
        thread.join(timeout=3)
    assert not thread.is_alive() and not errors
    assert pa._in_cleanup.is_set() is False


def test_cleanup_protection_reentrant_depth() -> None:
    """begin/end_cleanup 按深度计数：重叠清理全部结束前保护不解除。"""
    proto = create_protocol("carvera", {"transport": "simulator"})
    proto.begin_cleanup()
    proto.begin_cleanup()
    proto.end_cleanup()
    assert proto._in_cleanup.is_set() is True
    proto.interrupt(send_abort=True)
    assert proto._cancel_event.is_set() is False
    proto.end_cleanup()
    assert proto._in_cleanup.is_set() is False
