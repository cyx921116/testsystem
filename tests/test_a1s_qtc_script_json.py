"""QTC 整机功能初测 JSON（build_a1s_qtc_script_json.py）规则与仿真端到端测试。"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.carvera import CarveraDeviceSim
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.protocols import CarveraProtocol

ROOT = Path(__file__).resolve().parents[1]
OUT_JSON = ROOT / "data" / "Makera A1S QTC机型整机功能初测.json"
TF_A1S_ZIP = ROOT / "src" / "data" / "tfcard" / "A1S-TFcard-v0.0.14.0.0.10.zip"


def _d() -> dict:
    return json.loads(OUT_JSON.read_text(encoding="utf-8"))


def _all_test_steps(nodes: list[dict]) -> list[dict]:
    out = []
    for n in nodes or []:
        if n.get("type", "test") == "test":
            out.append(n)
        elif n.get("type") == "condition":
            out += _all_test_steps(n.get("then"))
            out += _all_test_steps(n.get("else"))
    return out


def test_qtc_structure_and_server_validate() -> None:
    d = _d()
    assert d["name"] == "Makera A1S QTC机型整机功能初测"
    assert d["product_model"] == "05-MA_A1S"
    compile_script(d)

    all_steps = _all_test_steps(d["steps"])
    enabled_steps = [s for s in all_steps if not s.get("disabled")]
    ids = [s["id"] for s in all_steps]
    assert "mk2_wp_charge" not in ids and "mk2_wp_voltage" not in ids
    assert "wp_sn" not in json.dumps(d, ensure_ascii=False)

    # 自动松/拉刀、自动换刀、充电测试在启用项中全部不存在
    for s in enabled_steps:
        blob = json.dumps(s, ensure_ascii=False)
        assert "M490" not in blob, (s["id"], "M490")
        assert "M841" not in blob and "M842" not in blob, s["id"]
        for a in s.get("actions") or []:
            assert a.get("operation") not in ("change_tool", "drop_tool", "probe_charge_test"), (s["id"], a)
            assert "probe_voltage" not in json.dumps(a.get("params") or {}, ensure_ascii=False) or a.get("operation") == "diagnose", s["id"]

    # 机器名前缀 QTC
    jstr = json.dumps(d, ensure_ascii=False)
    assert "Makera_A1SQTC_" in jstr
    assert "Makera_A1SATC_${machine_code6}" not in jstr

    # LED 疲劳红灯保持到判定后再关规则保留
    led = next(s for s in all_steps if s["id"] == "mk2_led_fatigue")
    mon = next(a for a in led["actions"] if a.get("operation") == "monitor_motion")
    assert mon["params"]["stop_at_end"] is False and mon["params"]["exit_check_led"] is False

    # 探针配对后不再有充电/电压/编号输入
    wp_steps = [s["id"] for s in d["steps"] if s.get("type") == "test"]
    i_pair = wp_steps.index("mk2_wp_pair")
    assert "mk2_wp_charge" not in wp_steps[i_pair + 1:i_pair + 4]
    pair_step = next(s for s in all_steps if s["id"] == "mk2_wp_pair")
    assert not any(a.get("type") == "input" and a.get("input_mode") == "text" for a in pair_step["actions"])

    # SD 同步源为包内 machine_files/A1S（01.02 版 61 个文件：去掉 2 个 ATC 专用非 md5 文件，新增 Tests_A1SQ 9 个，含 TANZHEN 与 LED 疲劳 NC）
    sd_sync_steps = [s for s in d["steps"] if str(s.get("id", "")).startswith("mk1_sd_sync_")]
    sd_uploads = [a["params"] for s in sd_sync_steps for a in s["actions"] if a.get("operation") == "upload_file"]
    import zipfile
    with zipfile.ZipFile(TF_A1S_ZIP) as zf:
        zip_rels = {i.filename for i in zf.infolist() if not i.is_dir()}
    removed = {"gcodes/Examples/Tests/atc-fatigue-test.nc", "gcodes/Examples/Tests/atc-test.nc"}
    added = {
        "gcodes/Examples/Tests_A1SQ/4th-test-A1S.nc",
        "gcodes/Examples/Tests_A1SQ/LED_TEST_A1S.nc",
        "gcodes/Examples/Tests_A1SQ/alu-test-A1S.NC",
        "gcodes/Examples/Tests_A1SQ/fatigue-test-A1SQ.nc",
        "gcodes/Examples/Tests_A1SQ/huandao_1time_A1SA.nc",
        "gcodes/Examples/Tests_A1SQ/laser-test-A1S.nc",
        "gcodes/Examples/Tests_A1SQ/pcb-test-A1S.nc",
        "gcodes/Examples/Tests_A1SQ/TANZHEN.nc",
        "gcodes/Examples/Tests_A1SQ/led-fatigue-test-a1s.nc",
    }
    rels = sorted((zip_rels - removed) | added)
    assert len(sd_uploads) == len(rels) == 61
    assert {p["path"] for p in sd_uploads} == {"/sd/" + r for r in rels}
    assert not any("kongpao-a1satc.nc" in p["path"] for p in sd_uploads)
    assert all(p["local_path"] == f"machine_files/A1S/{p['path'][4:]}" for p in sd_uploads)
    prep = next(s for s in d["steps"] if s.get("id") == "mk1_sd_prepare")
    assert any(a.get("data") == "mkdir /sd/gcodes/Examples/Tests_A1SQ" for a in prep["actions"])

    assert "刚才" not in jstr
    for s in enabled_steps:
        for a in s.get("actions") or []:
            if a.get("type") in ("confirm", "input"):
                msg = str(a.get("message") or "")
                assert 0 < len(msg) <= 65, (s["id"], msg, len(msg))
                assert msg.count("**") % 2 == 0, (s["id"], msg)
                if a.get("input_mode") == "yes_no":
                    assert msg.replace("**", "").endswith(("？", "?")), (s["id"], msg)


@pytest.fixture()
def qtc_sim(tmp_path, monkeypatch):
    database = Database(tmp_path / "qtc-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")

    state: dict = {"tool_number": 1, "devices": [], "commands": [], "seed_files": None}

    def apply_cfg() -> None:
        database.execute(
            "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
            (json.dumps({
                "transport": "simulator", "timeout_ms": 8000, "model": "A1S",
                "sn": "A1SA012601R0100017", "version": "0.0.14.0.0.10",
                "latency_ms": 0, "atc_script_delay_s": 0.01, "probe_pair_delay_s": 0.05,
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
        if state.get("seed_files") is not None:
            self.files = dict(state["seed_files"])
            self.md5_store.clear()
        state["devices"].append(self)

    monkeypatch.setattr(CarveraDeviceSim, "__init__", wrapped_init)

    orig_req = CarveraProtocol._request

    def wrapped_req(self, data, *args, **kwargs):
        state["commands"].append(str(data))
        return orig_req(self, data, *args, **kwargs)

    monkeypatch.setattr(CarveraProtocol, "_request", wrapped_req)

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    # 服务端导入校验接口验证可导入性
    vr = client.post("/api/scripts/validate", json={"definition": _d()})
    assert vr.status_code == 200 and vr.json().get("valid") is True, vr.text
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


def _run_steps(client: TestClient, steps: list[dict]) -> tuple[dict, dict, list[str], list[tuple[str, str]]]:
    flow = {"schema_version": 2, "name": "QTC局部仿真", "product_model": "05-MA_A1S", "station_code": "", "variables": {}, "steps": steps}
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_qtc_script_json"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    sn = "A1SA012601R0100017"
    assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": sid}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    popups: list[tuple[str, str]] = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            popups.append((popup.get("kind"), str(popup.get("message") or "")))
            kind = popup["kind"]
            if kind == "confirm":
                action, value = "confirm", None
            elif kind == "retry_ask":
                action, value = "skip", None
            elif kind == "continue_ask":
                action, value = "continue", None
            elif popup.get("input_mode") == "yes_no":
                action, value = "input", 1
            elif popup.get("input_mode") == "text":
                action, value = "input", "WP123456"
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
    return final, full_def, [], popups


def _check_no_pending_rows(flow_def: dict, run: dict) -> None:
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
process.stdout.write(JSON.stringify([...rows, ...remaining].map(r => r.status)));
"""
    env = dict(os.environ, PAYLOAD=json.dumps({"flow": flow_def, "run": run}, ensure_ascii=False))
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    statuses = json.loads(proc.stdout)
    assert "PENDING" not in statuses and "RUNNING" not in statuses, statuses


def _assert_no_drawbar_commands(state: dict) -> None:
    bad = [c for c in state["commands"] if "M490" in c or "M841" in c or "M842" in c]
    assert not bad, f"QTC 不应下发自动松/拉刀或探针充电指令，实际下发：{bad}"


def test_qtc_manual_tool_chain_sim(qtc_sim) -> None:
    client, state = qtc_sim
    state["tool_number"] = 1
    state["apply_cfg"]()
    d = _d()
    by = {s["id"]: s for s in _all_test_steps(d["steps"])}
    chain = [by["mk2_tool_loose"], by["mk1_probe_install"], by["mk4_laser_tool"], by["mk2_led_tool"], by["mk4_finish_install"]]
    run, flow_def, _, popups = _run_steps(client, chain)
    assert run["status"] == "PASS", [(i["name"], i.get("message")) for i in run["items"]]
    _assert_no_drawbar_commands(state)
    # 手动弹窗提示员工操作（存在手动松/夹刀 confirm 弹窗）
    assert any(kind == "confirm" and ("手动松刀" in m or "手动装入" in m) for kind, m in popups), popups
    assert any(dev.tool_number == -1 for dev in state["devices"])
    _check_no_pending_rows(flow_def, run)


@pytest.mark.parametrize(
    "tool_no,branch_item,expect_pops",
    [
        # expect_pops 含附带的主轴 5000 转项红色高速旋转警示 confirm（+1）
        (1, "T1 已在主轴：免松刀免夹刀核验", 1),
        (-1, "空刀手动装 T1（提示后员工夹紧）", 3),
        (0, "非 T1 手动换刀（手动松旧刀装 T1）", 4),
    ],
)
def test_qtc_spindle_auto_branch_manual_clamp_sim(qtc_sim, tool_no, branch_item, expect_pops) -> None:
    client, state = qtc_sim
    state["tool_number"] = tool_no
    state["commands"].clear()
    state["apply_cfg"]()
    d = _d()
    steps = d["steps"]
    i = next(i for i, s in enumerate(steps) if s.get("id") == "sp_tool_auto_detect")
    sp5k = next(s for s in steps if s.get("id") == "mk2_spindle_5k")
    run, flow_def, _, popups = _run_steps(client, [steps[i], steps[i + 1], sp5k])
    assert run["status"] == "PASS", [(x["name"], x.get("message")) for x in run["items"]]
    assert branch_item in [x["name"] for x in run["items"]]
    assert len(popups) == expect_pops, (popups, expect_pops)
    _assert_no_drawbar_commands(state)
    assert any(dev.tool_number == 1 for dev in state["devices"])
    _check_no_pending_rows(flow_def, run)


def test_qtc_wp_pair_no_sn_input_no_charge_voltage(qtc_sim) -> None:
    client, state = qtc_sim
    state["tool_number"] = 0
    state["apply_cfg"]()
    d = _d()
    pair = next(s for s in d["steps"] if s.get("id") == "mk2_wp_pair")
    run, flow_def, _, popups = _run_steps(client, [pair])
    assert run["status"] == "PASS", [(x["name"], x.get("message")) for x in run["items"]]
    assert not any("刻字" in m or "编号" in m and kind == "input" for kind, m in popups), popups
    prints_labels = [str(p.get("label")) for i in run["items"] for p in (i.get("prints") or [])]
    assert "无线探针编号" not in prints_labels, prints_labels



def test_qtc_sd_sync_uses_a1s_template(qtc_sim) -> None:
    import copy
    client, state = qtc_sim
    a1s_root = Path(os.environ.get("A1S_QTC_TF_SOURCE_ROOT", str(ROOT / "machine_files" / "A1S")))
    if not a1s_root.is_dir():
        pytest.skip(f"本机没有 QTC TFcard 源目录：{a1s_root}")
    official = {"/sd/" + p.relative_to(a1s_root).as_posix(): p.read_bytes() for p in a1s_root.rglob("*") if p.is_file()}
    assert len(official) == 61

    d = _d()
    raw_steps = [next(s for s in d["steps"] if s.get("id") == "mk1_sd_prepare")] + [
        s for s in d["steps"] if str(s.get("id", "")).startswith("mk1_sd_sync_")
    ]
    sd_steps = copy.deepcopy(raw_steps)
    for st in sd_steps:
        for a in st.get("actions") or []:
            if a.get("operation") == "upload_file":
                rel = a["params"]["path"][len("/sd/"):]
                a["params"]["local_path"] = str(a1s_root / rel)

    # 1. 全部一致 -> 0 上传
    state["seed_files"] = dict(official)
    state["apply_cfg"]()
    run1, _, _, _ = _run_steps(client, sd_steps)
    assert run1["status"] == "PASS", [(i["name"], i.get("message")) for i in run1["items"]]
    details1 = [str(p["value"]) for i in run1["items"] for p in (i.get("prints") or []) if p.get("label") == "文件核对与同步明细"]
    trues = sum(v.count(":True") for v in details1)
    falses = sum(v.count(":False") for v in details1)
    assert trues == len(official) == 61 and falses == 0, (trues, falses)

    # 2. 缺 2 + 坏 1 -> 只补 3 个，最终全部与 A1S 源目录逐字节一致
    seed = dict(official)
    keys = sorted(official)
    for k in keys[:2]:
        del seed[k]
    seed[keys[20]] = b"wrong-content"
    state["devices"].clear()
    state["seed_files"] = seed
    state["apply_cfg"]()
    run2, _, _, _ = _run_steps(client, sd_steps)
    assert run2["status"] == "PASS", [(i["name"], i.get("message")) for i in run2["items"]]
    details2 = [str(p["value"]) for i in run2["items"] for p in (i.get("prints") or []) if p.get("label") == "文件核对与同步明细"]
    falses2 = sum(v.count(":False") for v in details2)
    assert falses2 == 3, falses2
    dev_files = state["devices"][0].files
    for k, content in official.items():
        assert dev_files.get(k) == content, k
