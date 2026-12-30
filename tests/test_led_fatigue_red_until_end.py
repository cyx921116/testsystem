"""LED 灯条疲劳红灯保持到最后判定结束（纯流程修正，不改 NC）测试。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import compile_script
from testsystem.database import Database

ROOT = Path(__file__).resolve().parents[1]
OUT_JSON = ROOT / "data" / "Makera A1S ATC机型整机功能初测_自动装刀高亮版.json"


def test_led_fatigue_flow_order() -> None:
    d = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    compile_script(d)
    step = next(s for s in d["steps"] if s["id"] == "mk2_led_fatigue")
    actions = step["actions"]
    mon_i = next(i for i, a in enumerate(actions) if a.get("operation") == "monitor_motion")
    assert actions[mon_i]["params"]["stop_at_end"] is False
    assert actions[mon_i]["params"]["exit_check_led"] is False

    input_i = next(i for i, a in enumerate(actions) if a["type"] == "input" and a.get("variable") == "judge_led_fatigue")
    assert mon_i < input_i
    pre_check_led = [
        i for i, a in enumerate(actions[:input_i])
        if a["type"] == "send" and str(a.get("data", "")).strip() == "check_led"
    ]
    assert pre_check_led and pre_check_led[-1] > mon_i

    post = actions[input_i + 1:]
    types_data = [(a["type"], a.get("data") or a.get("actual") or a.get("operation")) for a in post]
    assert ("send", "abort") in types_data and ("send", "check_led off") in types_data
    abort_i = next(i for i, t in enumerate(types_data) if t == ("send", "abort"))
    off_i = next(i for i, t in enumerate(types_data) if t == ("send", "check_led off"))
    assert_t_i = next(i for i, t in enumerate(types_data) if t == ("assert", "judge_led_fatigue"))
    assert abort_i < off_i < assert_t_i


@pytest.fixture()
def led_sim(tmp_path, monkeypatch):
    database = Database(tmp_path / "led-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({
            "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC",
            "sn": "A1SA012601R0100017", "version": "0.0.14.0.0.10", "latency_ms": 0,
        }),),
    )
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.005)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s), 0.0), 0.01)))

    devices = []
    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        devices.append(self)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield client, devices
    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def _run_fatigue(client: TestClient, devices: list, step: dict, judge_value: int) -> dict:
    flow = {"schema_version": 2, "name": "LED疲劳红灯测试", "product_model": "05-MA_A1S", "variables": {}, "steps": [step]}
    sid = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_led_fatigue_red_until_end"}, json={"definition": flow}).json()["id"]
    sn = "A1SA012601R0100017"
    client.post("/api/test-runs/scan", json={"sn": sn, "script_id": sid})
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered = False
    state_at_prompt = None
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            is_judge = popup.get("kind") == "input" and "灯条老化" in str(popup.get("message") or "")
            if is_judge and not answered:
                state_at_prompt = (bool(devices[0].checkled), str(devices[0].state))
            if popup["id"] and (not is_judge or not answered):
                if popup["kind"] == "confirm":
                    action, value = "confirm", None
                elif popup["kind"] in ("retry_ask", "continue_ask"):
                    action, value = "skip", None
                elif popup["kind"] in ("input", "yes_no") or "input" == popup["kind"]:
                    action, value = "input", judge_value if is_judge else 1
                elif popup["kind"] == "continue_ask":
                    action, value = "continue", None
                else:
                    action, value = "confirm", None
                resp = client.post(
                    f"/api/test-runs/{run_id}/interaction",
                    json={"interaction_id": popup["id"], "action": action, "value": value},
                )
                if resp.status_code in (200, 409) and is_judge:
                    answered = True
        if run["status"] != "RUNNING":
            break
        time.sleep(0.02)
    run = client.get(f"/api/test-runs/{run_id}").json()
    assert state_at_prompt is not None, f"未等到判定弹窗，run={run}"
    assert state_at_prompt[0] is True, f"判定弹窗出现时 checkled 标志已熄灭：{state_at_prompt}"
    assert state_at_prompt[1] == "Run", f"判定弹窗出现时机器应仍在运行（未被提前停机）：{state_at_prompt}"
    return run


def test_led_red_on_during_judgement_and_off_after_yes(led_sim) -> None:
    client, devices = led_sim
    d = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    step = next(s for s in d["steps"] if s["id"] == "mk2_led_fatigue")
    run = _run_fatigue(client, devices, step, 1)
    assert run["status"] == "PASS", [(i["name"], i.get("message")) for i in run["items"]]
    assert devices and all(not dev.checkled for dev in devices), "判定完成后红灯自检应已关闭"
    assert all(dev.state == "Idle" for dev in devices), [dev.state for dev in devices]


def test_led_red_off_after_no_even_when_judge_fails(led_sim) -> None:
    client, devices = led_sim
    d = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    step = next(s for s in d["steps"] if s["id"] == "mk2_led_fatigue")
    run = _run_fatigue(client, devices, step, 0)
    assert run["status"] == "FAIL"
    assert "不合格" in str(run["items"][0].get("message"))
    assert devices and all(not dev.checkled for dev in devices), "判否失败后红灯也必须已关闭"
    assert all(dev.state == "Idle" for dev in devices)
