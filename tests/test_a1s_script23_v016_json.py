"""v0.16 脚本 23 优化 JSON（build_a1s_script23_v016_json.py）规则与仿真验证。"""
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

OUT_JSON = Path(r"D:\烧录器\Makera A1S ATC机型整机功能初测_v016自动优化版.json")
import os

TF_SOURCE_ROOT = Path(os.environ.get("A1SATC_TF_SOURCE_ROOT", str(Path(__file__).resolve().parents[1] / "machine_files" / "A1SATC")))

if not OUT_JSON.is_file() or not TF_SOURCE_ROOT.is_dir():
    pytest.skip(
        "本机没有 D:\\烧录器 下生成的 v016 流程 JSON / 固件 TFcard 源目录，跳过（本机生成后再跑）",
        allow_module_level=True,
    )


def _load_d() -> dict:
    return json.loads(OUT_JSON.read_text(encoding="utf-8"))


def test_structure_rules_and_prompts() -> None:
    d = _load_d()
    compile_script(d)
    ids = [s["id"] for s in d["steps"]]
    assert len(ids) == len(set(ids))
    assert "mk1_signal_cover" not in ids and "刚才" not in json.dumps(d, ensure_ascii=False)

    by = {s["id"]: s for s in d["steps"]}
    pre_ops = [a for a in by["mk1_precheck"]["actions"]]
    assert not any(a["type"] == "confirm" for a in pre_ops)
    assert any(a.get("actual") == "dg_boot.limits.cover" for a in pre_ops if a["type"] == "assert")

    fw_actions = by["mk1_fw_upgrade"]["actions"]
    exec_ops = [a.get("operation") for a in fw_actions if a["type"] == "execute"]
    assert exec_ops.index("version") < exec_ops.index("firmware_upgrade")
    assert exec_ops.index("version") != exec_ops.index("firmware_upgrade")
    assert exec_ops.count("version") >= 2

    # SD 覆盖全部源文件（01.02 版 machine_files/A1SATC 为 64 个）且全部 skip_same + verify_md5
    sync_steps = [s for s in d["steps"] if s["id"].startswith("mk1_sd_sync_")]
    upload_params = [
        a["params"] for s in sync_steps for a in s["actions"]
        if a.get("operation") == "upload_file"
    ]
    root = TF_SOURCE_ROOT
    expected_paths = {"/sd/" + p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert len(expected_paths) == 64
    assert len(upload_params) == len(expected_paths)
    assert len({p["path"] for p in upload_params}) == len(expected_paths)
    assert all(p["skip_same"] is True and p["verify_md5"] is True for p in upload_params)
    assert {p["path"] for p in upload_params} == expected_paths
    assert all(p["local_path"] == f"machine_files/A1SATC/{p['path'][4:]}" for p in upload_params)

    # 主轴转速项都有带刀预检
    for s in d["steps"]:
        for i, a in enumerate(s.get("actions") or []):
            if a.get("operation") in ("spindle_speed", "spindle_on"):
                before = s["actions"][:i]
                assert any(
                    x.get("type") == "assert" and ".tool.number" in str(x.get("actual")) and x.get("operator") == "between"
                    for x in before
                ), s["id"]

    # 探针地址无人工输入
    assert not any(a.get("variable") == "wp_code" and a["type"] == "input" for s in d["steps"] for a in s["actions"])

    # 所有启用弹窗规范
    for s in d["steps"]:
        if s.get("disabled"):
            continue
        for a in s.get("actions") or []:
            if a.get("type") in ("confirm", "input"):
                msg = str(a.get("message") or "")
                assert 0 < len(msg) <= 65 and "**" not in msg, (s["id"], msg)
                if a.get("input_mode") == "yes_no":
                    assert msg.endswith(("？", "?")), (s["id"], msg)

    # v016 的对比基线是 f0186a1 的线性脚本 23（启用项有 59 个 confirm/input）。
    # 现用脚本包含条件分支，无法拿它的顶层步骤数量比较历史优化效果。
    base_pops = 59
    new_pops = sum(1 for s in d["steps"] if not s.get("disabled") for a in s["actions"] if a["type"] in ("confirm", "input"))
    assert new_pops < base_pops, (base_pops, new_pops)


@pytest.fixture()
def v016_sim_client(tmp_path, monkeypatch):
    database = Database(tmp_path / "v016-sim.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")

    state: dict = {"seed_files": None, "version": "0.0.14.0.0.10", "devices": []}

    def apply_cfg(sim_sn: str = "A1SA012601R0100017") -> None:
        database.execute(
            "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
            (json.dumps({
                "transport": "simulator", "timeout_ms": 8000, "model": "A1SATC",
                "sn": sim_sn, "version": state["version"],
                "latency_ms": 0, "atc_script_delay_s": 0.01,
            }),),
        )

    state["apply_cfg"] = apply_cfg
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(max(float(s), 0.0), 0.005)))
    import testsystem.executor as executor_module
    monkeypatch.setattr(executor_module, "_sleep", lambda s, cancel=None, abort=None: orig_sleep(min(max(float(s), 0.0), 0.015)))

    orig_init = CarveraDeviceSim.__init__

    def wrapped_init(self, config):
        orig_init(self, config)
        if state["seed_files"] is not None:
            self.files = dict(state["seed_files"])
            self.md5_store.clear()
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


def _run_steps(client: TestClient, steps: list[dict], sn: str = "A1SA012601R0100017") -> dict:
    flow = {"schema_version": 2, "name": "v016局部仿真", "product_model": "05-MA_A1S", "variables": {}, "steps": steps}
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_a1s_script23_v016_json"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": sid})
    assert scan.status_code == 200, scan.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": sid})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    answered: set[str] = set()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            kind = popup["kind"]
            if kind == "retry_ask":
                action, value = "skip", None
            elif kind == "confirm" or kind == "camera_view":
                action, value = ("camera_view" if kind == "camera_view" else "confirm"), None
            elif popup.get("input_mode") == "yes_no":
                action, value = "input", 1
            elif popup.get("input_mode") == "text":
                action, value = "input", "WP10112601P03157"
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
    return client.get(f"/api/test-runs/{run_id}").json()


def test_sim_fw_sd_and_probe_auto(v016_sim_client) -> None:
    client, state = v016_sim_client
    d = _load_d()
    by = {s["id"]: s for s in d["steps"]}
    sd_steps = [by["mk1_sd_prepare"]] + [s for s in d["steps"] if s["id"].startswith("mk1_sd_sync_")]

    # 1. SD 全一致时 0 上传全跳过
    state["apply_cfg"]()
    official = {}
    root = TF_SOURCE_ROOT
    for p in root.rglob("*"):
        if p.is_file():
            official["/sd/" + p.relative_to(root).as_posix()] = p.read_bytes()
    state["seed_files"] = dict(official)
    run = _run_steps(client, sd_steps)
    fails = [(i["name"], i.get("message"), i.get("prints")) for i in run["items"] if i["status"] != "PASS"]
    assert run["status"] == "PASS" and not fails, fails
    details = [p["value"] for i in run["items"] for p in (i.get("prints") or []) if p.get("label") == "文件核对与同步明细"]
    import re
    trues = sum(len(re.findall(r":True\b", str(v))) for v in details)
    falses = sum(len(re.findall(r":False\b", str(v))) for v in details)
    assert trues == len(official) == 64 and falses == 0, (trues, falses, details[0][:120])

    # 2. 缺 3 + 坏 2 -> 只补 5 个，卡上其余最终与源文件逐字节一致
    state["devices"].clear()
    seed = dict(official)
    keys = sorted(official)
    for k in keys[0:3]:
        del seed[k]
    for k in keys[10:12]:
        seed[k] = b"corrupted-content"
    state["seed_files"] = seed
    run2 = _run_steps(client, sd_steps)
    fails2 = [(i["name"], i.get("message")) for i in run2["items"] if i["status"] != "PASS"]
    assert run2["status"] == "PASS" and not fails2, fails2
    details2 = [str(p["value"]) for i in run2["items"] for p in (i.get("prints") or []) if p.get("label") == "文件核对与同步明细"]
    falses2 = sum(len(re.findall(r":False\b", v)) for v in details2)
    assert falses2 == 5, (falses2, details2[:2])
    dev_files = state["devices"][0].files
    for k, content in official.items():
        assert dev_files.get(k) == content, k

    # 3. 探针地址自动派生（SN ...0100017 -> 窗口 10001，无人工输入弹窗）
    state["devices"].clear()
    state["seed_files"] = None
    state["apply_cfg"]()
    run3 = _run_steps(client, [by["mk2_wp_address"]])
    fails3 = [(i["name"], i.get("message")) for i in run3["items"] if i["status"] != "PASS"]
    assert run3["status"] == "PASS" and not fails3, fails3
    assert not run3.get("interactions"), "探针地址不应再弹人工输入"
    assert any(10000 <= int(dev.probe_address) <= 65535 for dev in state["devices"] if dev.probe_address)
    wp_print = "\n".join(str(p.get("value")) for i in run3["items"] for p in (i.get("prints") or []))
    assert "10001" in wp_print, wp_print

    # 4. 固件版本不对时自动升级并复核；已一致时跳过
    state["version"] = "0.0.13.0.0.9"
    state["apply_cfg"]()
    run4 = _run_steps(client, [by["mk1_fw_upgrade"]])
    assert run4["status"] == "PASS", run4["items"]
    state["version"] = "0.0.14.0.0.10"
    state["apply_cfg"]()
    run5 = _run_steps(client, [by["mk1_fw_upgrade"]])
    assert run5["status"] == "PASS", run5["items"]




def test_sim_precheck_spindle_guard_and_wifi(v016_sim_client, monkeypatch) -> None:
    client, state = v016_sim_client
    d = _load_d()
    by = {s["id"]: s for s in d["steps"]}

    state["apply_cfg"]()
    run_pre = _run_steps(client, [by["mk1_precheck"]])
    assert run_pre["status"] == "PASS", run_pre["items"]
    assert not run_pre.get("interactions")

    wc = dict(by["mk4_wifi_connect"])
    acts = []
    for a in wc["actions"]:
        if a.get("operation") == "switch_transport":
            break
        acts.append(a)
    wc["actions"] = acts
    state["apply_cfg"]()
    run_w = _run_steps(client, [wc])
    assert run_w["status"] == "PASS", [(i["name"], i.get("message")) for i in run_w["items"]]
    assert any(a.get("operation") == "host_wifi_connect" for a in wc["actions"])

    # 空刀 -1 拦截 vs 带刀 T1 放行（mk2_spindle_5k）
    state["tool_number"] = -1
    orig_init2 = CarveraDeviceSim.__init__

    def init_with_tool(self, cfg):
        orig_init2(self, cfg)
        if state.get("tool_number") is not None:
            self.tool_number = state["tool_number"]

    monkeypatch.setattr(CarveraDeviceSim, "__init__", init_with_tool)
    state["apply_cfg"]()
    run_empty = _run_steps(client, [by["mk2_spindle_5k"]])
    assert run_empty["status"] == "FAIL"
    assert "未带有效刀具" in str(run_empty["items"][0].get("message"))

    state["tool_number"] = 1
    run_with_tool = _run_steps(client, [by["mk2_spindle_5k"]])
    assert run_with_tool["status"] == "PASS", run_with_tool["items"]
