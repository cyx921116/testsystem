"""脚本 23 自动判刀三路分支 + 彩色高亮 JSON 与前端分支预览过滤的端到端验证。"""
from __future__ import annotations

import json
import subprocess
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


def _d() -> dict:
    return json.loads(OUT_JSON.read_text(encoding="utf-8"))


def test_structure_compile_and_highlight_rules() -> None:
    d = _d()
    compile_script(d)
    assert "刚才" not in json.dumps(d, ensure_ascii=False)
    ids = [s.get("id") for s in d["steps"]]
    assert "mk1_signal_cover" not in ids and "mk2_tool_clamp" not in ids

    top_flat_prompts = []
    def walk(nodes):
        for n in nodes or []:
            if n.get("type", "test") == "test":
                for a in n.get("actions") or []:
                    if a.get("type") in ("confirm", "input") and not n.get("disabled"):
                        top_flat_prompts.append((n["id"], a))
            elif n.get("type") == "condition":
                walk(n.get("then"))
                walk(n.get("else"))
    walk(d["steps"])
    for sid, a in top_flat_prompts:
        msg = str(a.get("message") or "")
        assert 0 < len(msg) <= 65, (sid, msg, len(msg))
        assert msg.count("**") % 2 == 0, (sid, msg)
        if a.get("input_mode") == "yes_no":
            plain = msg.replace("**", "")
            assert plain.endswith(("？", "?")), (sid, msg)

    # 探针地址无人工输入，SD 文件核对为包内 machine_files/A1SATC 全部 64 项（01.02 起 Tests_A1SA 含 TANZHEN.nc 与 led-fatigue-test-a1s.nc）
    assert not any(
        a.get("type") == "input" and a.get("variable") == "wp_code"
        for s in d["steps"] for a in s.get("actions") or []
    )
    uploads = [
        a["params"] for s in d["steps"] if str(s.get("id", "")).startswith("mk1_sd_sync_")
        for a in s.get("actions") or [] if a.get("operation") == "upload_file"
    ]
    assert len(uploads) == 64
    assert all(p["local_path"] == f"machine_files/A1SATC/{p['path'][4:]}" for p in uploads)


@pytest.fixture()
def auto_tool_sim(tmp_path, monkeypatch):
    database = Database(tmp_path / "tool-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")

    state: dict = {"tool_number": 1, "devices": []}

    def apply_cfg(sim_sn: str = "A1SA012601R0100017") -> None:
        database.execute(
            "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
            (json.dumps({
                "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC",
                "sn": sim_sn, "version": "0.0.14.0.0.10",
                "latency_ms": 0, "atc_script_delay_s": 0.01,
            }),),
        )

    state["apply_cfg"] = apply_cfg
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.005)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s), 0.0), 0.01)))

    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        self.tool_number = state["tool_number"]
        state["devices"].append(self)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield client, state

    executor = app_module.executor
    for interaction in list(executor.interactions.values()):
        with executor._interaction_lock:
            if interaction.command is None:
                interaction.command = ("abort", None)
            interaction.event.set()
    deadline = time.monotonic() + 5
    while executor.interactions and time.monotonic() < deadline:
        orig_sleep(0.05)


def _run_flow(client: TestClient, steps: list[dict]) -> tuple[dict, dict, int, list[str]]:
    flow = {
        "schema_version": 2, "name": "自动判刀仿真", "product_model": "05-MA_A1S",
        "variables": {}, "steps": steps,
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_script23_tool_auto_json"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    sn = "A1SA012601R0100017"
    assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": sid}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    seen_msgs: list[str] = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            seen_msgs.append(str(popup.get("message") or ""))
            kind = popup["kind"]
            if kind == "retry_ask":
                action, value = "skip", None
            elif kind in ("confirm", "camera_view"):
                action, value = "confirm", None
            else:
                action, value = "input", 1
            resp = client.post(
                f"/api/test-runs/{run_id}/interaction",
                json={"interaction_id": popup["id"], "action": action, "value": value},
            )
            if resp.status_code in (200, 409):
                answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    final = client.get(f"/api/test-runs/{run_id}").json()
    full_def = client.get(f"/api/scripts/{sid}").json()["definition"]
    return final, full_def, len(answered), seen_msgs


def _check_table_items_no_pending(d: dict, flow_def: dict, run: dict) -> None:
    """用 Node 直接加载前端 previewRunTestNodes，复算 ProductionPage tableItems 匹配结果。"""
    js = """
import { previewRunTestNodes } from './src/testsystem/frontend/src/flow/preview.ts';
const payload = JSON.parse(process.env.PAYLOAD);
const full = previewRunTestNodes(payload.flow, payload.run.controls);
const remaining = [...payload.run.items];
const rows = full.map(step => {
  const idx = remaining.findIndex(item => item.name === step.name);
  if (idx === -1) return { name: step.name, status: 'PENDING' };
  return remaining.splice(idx, 1)[0];
});
const all = [...rows, ...remaining];
process.stdout.write(JSON.stringify(all.map(r => ({ name: r.name, status: r.status }))));
"""
    import os
    env = dict(os.environ, PAYLOAD=json.dumps({"flow": flow_def, "run": run}, ensure_ascii=False))
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    mapped = json.loads(proc.stdout)
    statuses = [r["status"] for r in mapped]
    assert "PENDING" not in statuses and "RUNNING" not in statuses, (mapped, run.get("controls"))


def _tool_test_steps(d: dict) -> list[dict]:
    steps = d["steps"]
    i = next(i for i, s in enumerate(steps) if s.get("id") == "sp_tool_auto_detect")
    sp5k = next(s for s in steps if s.get("id") == "mk2_spindle_5k")
    return [steps[i], steps[i + 1], sp5k]


@pytest.mark.parametrize(
    "tool_no,expected_item,expect_m4902,min_pops",
    [
        # 弹窗数含安全增强红框警示 confirm：空刀/换刀分支各 +1，且用例附带主轴 5000 转项（高速旋转警示 +1）
        (1, "T1 已在主轴：免打刀免拉刀核验", False, 1),
        (-1, "空刀装 T1：先提示再拉刀夹紧", False, 4),
        (0, "非 T1 已带刀：先松刀再换 T1 拉刀", True, 5),
        (8888, "非 T1 已带刀：先松刀再换 T1 拉刀", True, 5),
    ],
)
def test_spindle_tool_auto_branches_sim(auto_tool_sim, tool_no, expected_item, expect_m4902, min_pops) -> None:
    client, state = auto_tool_sim
    state["tool_number"] = tool_no
    state["apply_cfg"]()
    d = _d()
    run, flow_def, popups_seen, popup_msgs = _run_flow(client, _tool_test_steps(d))
    assert run["status"] == "PASS", [(i["name"], i.get("message")) for i in run["items"]]
    item_names = [i["name"] for i in run["items"]]
    assert expected_item in item_names
    assert item_names[-1] == "主轴转速 5000 转"
    assert len(item_names) == 3, item_names  # 未走分支的其它装刀项不会出现在执行记录里
    assert popups_seen == min_pops, (popups_seen, min_pops, popup_msgs)
    assert all(dev.tool_number == 1 for dev in state["devices"][-2:]) or any(dev.tool_number == 1 for dev in state["devices"])

    target_item = next(i for i in run["items"] if i["name"] == expected_item)
    labels = [str(p.get("label")) for p in (target_item.get("prints") or [])]
    if tool_no == 1:
        assert "M490.1 回显" not in labels and "M490.2 回显" not in labels, labels
    elif tool_no == -1:
        assert "M490.1 回显" in labels and "M490.2 回显" not in labels, labels
        assert any("**请把钨钢棒 T1 插入主轴**" in m for m in popup_msgs), popup_msgs
    else:
        assert "M490.1 回显" in labels and "M490.2 回显" in labels, labels
        assert labels.index("M490.2 回显") < labels.index("M490.1 回显"), labels

    _check_table_items_no_pending(d, flow_def, run)
