"""终端侧上传事件 → 主服务端入库的端到端契约：老化状态、烧录台任务、MES 结果、调试运行、扫码。

终端这边走真实的业务代码（老化管理器、烧录台任务、MES 上传、扫码预检、调试运行）把数据排进发件箱，
再把发件箱整个发给一个真实的 Hub 应用，断言 Hub 库里的结果——载荷形状和服务器入库必须对得上
（排序号写在哪里、字段叫什么，两边任何一边改了这里都会红）。
"""
from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from hub_console_helpers import device_headers, login, make_device, make_hub
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.flash_jobs import FlashJobManager
from testsystem.flasher import register_firmware
from testsystem.hubsync import ingest, master, outbox
from testsystem.hubsync.client import HubResponseError
from testsystem.mes import MESUploadError, MESUploader


class RelayClient:
    """把终端的发件箱直接发给内存里的 Hub 应用（不走网络）。"""

    def __init__(self, client: TestClient, headers: dict[str, str]):
        self._client = client
        self._headers = headers
        self.calls: list[tuple[str, Any]] = []

    def _post(self, path: str, payload: Any) -> Any:
        response = self._client.post(path, headers=self._headers, json=payload)
        if response.status_code >= 300:
            raise HubResponseError(response.status_code, response.text, None)
        return response.json()

    def send_run(self, bundle):
        self.calls.append(("run", bundle["run"]["id"]))
        return self._post("/api/v1/ingest/run", bundle)

    def send_batch(self, kind, payload):
        self.calls.append((kind, payload.get("batch_id")))
        return self._post(f"/api/v1/ingest/{kind}", payload)


def simulator_script(name: str, product: str = "UPL-1", steps: int = 2) -> dict:
    def step(step_id: str, label: str) -> dict:
        return {
            "id": step_id, "name": label, "protocol": "simulator", "timeout_ms": 5000, "retries": 0,
            "on_fail": "stop",
            "actions": [
                {"type": "set", "variable": f"var_{step_id}", "value": "1"},
                {"type": "assert", "actual": f"${{var_{step_id}}}", "operator": "equals", "expected": "1"},
            ],
        }

    return {
        "schema_version": 1, "name": name, "product_model": product, "variables": {},
        "steps": [step(f"s{index}", f"第 {index} 步") for index in range(1, steps + 1)],
    }


class Env:
    """一台终端（真实业务代码 + 临时库）和一个真实的 Hub 应用。"""

    db: Database
    hub_db: Any
    client: TestClient
    relay: RelayClient

    @classmethod
    def drain(cls) -> list[tuple[str, Any]]:
        """把终端发件箱里的东西全部发到 Hub（含审计与扫码的游标补传），返回发了什么。"""
        while True:
            claimed = outbox.claim_next(cls.db, ingest.INGEST_KINDS)
            if claimed is None:
                break
            outcome = ingest.push_outbox_row(cls.db, cls.relay, claimed, cls.db.path.parent)
            errors = cls.db.all("SELECT entity, entity_key, message FROM sync_errors WHERE resolved_at IS NULL")
            assert outcome == "ok", (claimed["kind"], claimed["entity_key"], outcome, [dict(item) for item in errors])
        ingest.flush_scan(cls.db, cls.relay, "ST-A")
        ingest.flush_audit(cls.db, cls.relay, "ST-A")
        return cls.relay.calls


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "edge"))
    database = Database(tmp_path / "edge" / "edge.db")
    database.initialize()
    database.save_setting("station_id", "ST-A")
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    monkeypatch.setattr(app_module.flash_jobs, "_db", database)
    RESOURCES.reset()

    _hub_db, hub_app = make_hub(tmp_path / "hub", uplink_autostart=False)
    hub = TestClient(hub_app)
    login(hub)
    Env.db = database
    Env.hub_db = _hub_db
    Env.client = TestClient(app_module.app)
    Env.relay = RelayClient(hub, device_headers(make_device(hub, "ST-A", "A 工站")))
    assert Env.client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    yield Env
    app_module.aging_manager.shutdown()
    app_module.flash_jobs.shutdown()
    RESOURCES.reset()


def create_script(client: TestClient, definition: dict) -> int:
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_edge_upload_events"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def wait_run(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.05)
    raise AssertionError(f"运行未在预期时间内结束：{run}")


def queued(db: Database, kind: str) -> list[dict]:
    """某类未确认的发件箱载荷（按入队顺序）。"""
    return [
        json.loads(row["payload_json"])
        for row in db.all("SELECT payload_json FROM sync_outbox WHERE kind = ? AND acked_at IS NULL ORDER BY id", (kind,))
    ]


# ---------- 老化 ----------


def test_aging_operations_reach_the_hub_in_order(env):
    """建任务 / 改名 / 加减通道 / 另选流程 / 绑定 / 结束 / 换绑 / 清空 / 删除：Hub 上的任务与通道跟着变。"""
    client = env.client
    script_id = create_script(client, simulator_script("老化流程"))
    other_id = create_script(client, simulator_script("另一个流程"))
    job = client.post("/api/aging/jobs", json={
        "name": "老化任务", "script_id": script_id, "channels": 2, "config": {"scan_mode": True, "max_cycles": 5},
    })
    assert job.status_code == 201, job.text
    job_id = job.json()["id"]
    assert client.patch(f"/api/aging/jobs/{job_id}", json={"name": "周末老化"}).status_code == 200
    assert client.post(f"/api/aging/jobs/{job_id}/channels", json={"count": 2}).status_code == 200
    assert client.delete(f"/api/aging/jobs/{job_id}/channels/4").status_code == 200
    assert client.put(f"/api/aging/jobs/{job_id}/channels/2/script", json={"script_id": other_id}).status_code == 200
    assert client.post(f"/api/aging/jobs/{job_id}/channels/1/sn", json={"sn": "SN-AGE-0001"}).status_code == 200

    # 通道 1 启动 → 跑了一轮失败 → 结束：不起子进程，把“运行中”的中间状态写进库，再走真实的入队与收尾代码
    started = "2026-12-12T01:00:00Z"
    stats = {"voltage": {"min": 47.8, "max": 48.3, "count": 3}}
    env.db.execute(
        "UPDATE aging_channels SET status = 'RUNNING', started_at = ?, elapsed_s = 12.5, cycle_count = 3, pass_count = 2, "
        "fail_count = 1, stats_json = ?, first_fail_cycle = 3 WHERE job_id = ? AND channel_no = 1",
        (started, json.dumps(stats), job_id),
    )
    with env.db.transaction() as connection:
        connection.execute(
            "INSERT INTO aging_cycles(job_id, channel_no, cycle_no, sn, status, started_at, duration_ms, values_json) "
            "VALUES (?, 1, 3, 'SN-AGE-0001', 'FAIL', ?, 1000, ?)",
            (job_id, started, json.dumps({"voltage": 47.8})),
        )
        ingest.enqueue_aging(connection, job_id, 1, 1)
    app_module.aging_manager._finish_row(job_id, 1, "FAIL", "失败即停")
    # 同一个通道换一台产品：上一台的最终结果在服务器上归档
    assert client.post(f"/api/aging/jobs/{job_id}/channels/1/sn", json={"sn": "SN-AGE-0002"}).status_code == 200
    assert client.post(f"/api/aging/jobs/{job_id}/channels/3/reset").status_code == 200

    payloads = queued(env.db, "aging.batch")
    states = [item for item in payloads if "complete" in item]
    assert len(states) == 9 and len(payloads) == 10, "每次状态变化各排一行、不合并；逐轮批次另有 1 行"
    assert all(item["station"] == "ST-A" and item["job"]["id"] == job_id for item in payloads)
    ids = [row["id"] for row in env.db.all("SELECT id FROM sync_outbox WHERE kind = 'aging.batch' ORDER BY id")]
    assert [item["seq"] for item in payloads] == ids, "seq 就是发件箱行号：按行号顺序发送 = 按新旧顺序到达"
    assert all("started_at" in item and "stats" in item for state in states for item in state["channels"]), "完整快照"
    cycle = next(item for item in payloads if item.get("cycles"))
    assert "started_at" not in cycle["channels"][0] and cycle["cycles"][0]["status"] == "FAIL", "逐轮只带轻量快照"
    assert cycle["cycles"][0]["script_name"] is None, "通道跟随任务流程时这一轮不带流程名（服务器按任务的算）"

    env.drain()
    hub_job = dict(env.hub_db.one("SELECT * FROM aging_jobs"))
    assert (hub_job["name"], hub_job["product_model"], hub_job["script_name"]) == ("周末老化", "UPL-1", "老化流程")
    config = json.loads(hub_job["config_json"])
    assert config["scan_mode"] is True and config["max_cycles"] == 5
    channels = {item["channel_no"]: dict(item) for item in env.hub_db.all("SELECT * FROM aging_channels")}
    assert sorted(channels) == [1, 2, 3], "加的通道 3 在、删掉的通道 4 不在"
    assert (channels[2]["script_name"], channels[2]["sn"]) == ("另一个流程", None)
    # 通道 1 现在绑着第二台（已清空回到未开始）；第一台的最终结果在归档里
    assert (channels[1]["sn"], channels[1]["status"], channels[1]["cycle_count"]) == ("SN-AGE-0002", "IDLE", 0)
    segments = env.hub_db.all(
        "SELECT sn, status, cycle_count, pass_count, fail_count, first_fail_cycle, elapsed_s, started_at, stats_json "
        "FROM aging_segments"
    )
    assert len(segments) == 1
    segment = dict(segments[0])
    assert (segment["sn"], segment["status"], segment["cycle_count"], segment["pass_count"], segment["fail_count"]) == (
        "SN-AGE-0001", "FAIL", 3, 2, 1
    )
    assert (segment["first_fail_cycle"], segment["elapsed_s"], segment["started_at"]) == (3, 12.5, started)
    assert json.loads(segment["stats_json"]) == stats
    stored_cycles = env.hub_db.all("SELECT status, sn, script_name, values_json FROM aging_cycles")
    assert [(item["status"], item["sn"], item["script_name"]) for item in stored_cycles] == [("FAIL", "SN-AGE-0001", None)]
    assert json.loads(stored_cycles[0]["values_json"]) == {"voltage": 47.8}

    # 删除任务：Hub 打墓碑并清掉数据
    assert client.delete(f"/api/aging/jobs/{job_id}").status_code == 200
    assert queued(env.db, "aging.batch")[-1]["deleted"] is True
    env.drain()
    assert env.hub_db.one("SELECT deleted_at FROM aging_jobs")["deleted_at"]
    for table in ("aging_channels", "aging_cycles", "aging_segments"):
        assert env.hub_db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 0, table


def test_aging_restart_recovery_is_uploaded(env):
    """服务重启把运行中的通道标为中断：这个状态也要传上去，否则 Hub 上一直显示运行中。"""
    script_id = create_script(env.client, simulator_script("老化流程"))
    job = env.client.post("/api/aging/jobs", json={"name": "重启前", "script_id": script_id}).json()
    env.db.execute(
        "UPDATE aging_channels SET status = 'RUNNING', sn = 'SN-R1', started_at = ? WHERE job_id = ?",
        ("2026-12-12T01:00:00Z", job["id"]),
    )
    app_module.aging_manager.recover()
    env.drain()
    current = dict(env.hub_db.one("SELECT status, sn, finished_at FROM aging_channels"))
    assert current["status"] == "INTERRUPTED" and current["sn"] == "SN-R1" and current["finished_at"]
    assert env.hub_db.one("SELECT ended_at FROM aging_jobs")["ended_at"] == current["finished_at"]


# ---------- 烧录台任务 ----------


def test_flash_desk_jobs_reach_the_hub(env):
    firmware = env.db.path.parent / "fw" / "main_v1.bin"
    firmware.parent.mkdir(parents=True, exist_ok=True)
    firmware.write_bytes(b"\x5A" * 512)
    register_firmware(firmware, version="1.0.0")
    env.db.save_setting("flash_job_parallel", 1)
    manager = FlashJobManager(env.db, occupied_resources=lambda: {})
    slow = {"backend": "simulator", "config": {"step_delay_ms": 400}, "firmware": "main_v1.bin", "target": ""}

    first = manager.submit([{**slow, "sn": "SN-FLSH-0001", "product_model": "UPL-1"}], "ST-A", "admin")[0]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and manager.get(first["id"])["status"] == "QUEUED":
        time.sleep(0.02)
    assert manager.get(first["id"])["status"] == "RUNNING"
    # 并行上限是 1：第二个任务排队等槽位，这时取消
    second = manager.submit([{**slow, "config": {"step_delay_ms": 0}, "sn": "SN-FLSH-0002"}], "ST-A", "admin")[0]
    cancelled = manager.cancel(second["id"])
    assert cancelled["status"] == "CANCELLED"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and manager.get(first["id"])["status"] == "RUNNING":
        time.sleep(0.05)
    finished = manager.get(first["id"])
    assert finished["status"] == "OK", finished
    assert finished["details"]["started_at"] and finished["details"]["duration_ms"] > 0
    manager.shutdown()

    snapshots = [item["job"] for item in queued(env.db, "flash.batch") if item.get("job")]
    assert [(item["id"], item["status"]) for item in snapshots] == [(first["id"], "OK"), (second["id"], "CANCELLED")]
    # 同一个任务还没发出去的几次快照合并成最新的一份：提交 / 开始两行并进了“成功”这一行
    assert snapshots[0]["started_at"] == finished["details"]["started_at"]
    assert snapshots[0]["duration_ms"] == finished["details"]["duration_ms"]
    assert "config_json" not in snapshots[0] and "config" not in snapshots[0], "串口等连接参数不上传"

    env.drain()
    rows = {item["local_id"]: dict(item) for item in env.hub_db.all("SELECT * FROM flash_jobs")}
    assert (rows[first["id"]]["status"], rows[first["id"]]["product_model"]) == ("OK", "UPL-1")
    assert rows[first["id"]]["started_at"] == snapshots[0]["started_at"] and rows[first["id"]]["finished_at"]
    assert rows[first["id"]]["duration_ms"] == snapshots[0]["duration_ms"]
    assert rows[second["id"]]["status"] == "CANCELLED"
    # 真正烧过的那一条另有烧录记录
    assert [dict(item) for item in env.hub_db.all("SELECT sn, ok, firmware_name, firmware_version FROM flash_records")] == [
        {"sn": "SN-FLSH-0001", "ok": 1, "firmware_name": "main_v1.bin", "firmware_version": "1.0.0"}
    ]


# ---------- MES 上传结果 ----------


def test_mes_upload_results_reach_the_hub(env, monkeypatch):
    script_id = create_script(env.client, simulator_script("整机测试"))
    # 正式测试要先扫码绑定 SN
    assert env.client.post("/api/test-runs/scan", json={"sn": "SN-MES-0001", "script_id": script_id}).status_code == 200
    started = env.client.post("/api/test-runs", json={"sn": "SN-MES-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run = wait_run(env.client, started.json()["id"])
    assert run["status"] == "PASS" and run["report_id"]
    env.drain()
    assert dict(env.hub_db.one("SELECT mes_status, mes_attempts FROM reports")) == {"mes_status": "PENDING", "mes_attempts": 0}

    def unreachable(self, payload, report, config):
        raise MESUploadError("MES 网络连接失败")

    monkeypatch.setattr(MESUploader, "_send", unreachable)
    with pytest.raises(MESUploadError):
        MESUploader(env.db).upload(run["report_id"])
    failed_events = queued(env.db, "report.state")
    assert [item["mes"]["status"] for item in failed_events] == ["FAILED"]
    env.drain()
    assert dict(env.hub_db.one("SELECT mes_status, mes_attempts FROM reports")) == {"mes_status": "FAILED", "mes_attempts": 1}

    monkeypatch.setattr(MESUploader, "_send", lambda self, payload, report, config: "received")
    assert MESUploader(env.db).upload(run["report_id"])["attempt"] == 2
    events = queued(env.db, "report.state")
    assert [item["action"] for item in events] == ["mes"] and events[0]["mes"]["status"] == "SUCCESS"
    assert events[0]["mes"]["attempts"] == 2 and [log["success"] for log in events[0]["logs"]] == [False, True]
    assert "request_json" not in json.dumps(events[0]), "发给 MES 的报文不上传"
    env.drain()
    report = dict(env.hub_db.one("SELECT mes_status, mes_attempts, mes_response, uploaded_at FROM reports"))
    assert report["mes_status"] == "SUCCESS" and report["mes_attempts"] == 2 and report["uploaded_at"]
    assert [item["success"] for item in env.hub_db.all("SELECT success FROM mes_upload_logs ORDER BY attempt")] == [0, 1]


# ---------- 调试运行 ----------


def test_debug_run_is_uploaded_without_a_report(env):
    script_id = create_script(env.client, simulator_script("调试流程"))
    started = env.client.post("/api/test-runs", json={
        "sn": "SN-DBG-0001", "script_id": script_id, "debug": {"mode": "from", "target": "s2"},
    })
    assert started.status_code == 201, started.text
    run = wait_run(env.client, started.json()["id"])
    assert run["status"] == "PASS" and run["report_id"] is None

    row = env.db.one("SELECT * FROM sync_outbox WHERE kind = 'run' AND acked_at IS NULL")
    assert row is not None and row["payload_path"]
    bundle = ingest.read_bundle(env.db.path.parent, row["payload_path"])
    assert bundle["report"] is None and bundle["run"]["debug"] == 1
    assert [item["status"] for item in bundle["items"]] == ["PENDING", "PASS"]
    env.drain()
    stored = dict(env.hub_db.one("SELECT * FROM test_runs"))
    assert stored["debug"] == 1 and stored["status"] == "PASS" and stored["operator"] == "admin"
    assert env.hub_db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 0
    assert env.hub_db.one("SELECT COUNT(*) AS n FROM test_items WHERE status = 'PASS'")["n"] == 1
    assert env.hub_db.one("SELECT COUNT(*) AS n FROM sn_registry")["n"] == 0, "调试不进 SN 谱系"
    assert not (env.db.path.parent / "sync-outbox" / f"{run['id']}.json.gz").exists(), "确认后删除运行包文件"


# ---------- 扫码预检 ----------


def test_scan_results_are_recorded_and_flushed(env):
    client = env.client
    script_id = create_script(client, simulator_script("整机测试"))
    allowed = client.post("/api/test-runs/scan", json={"sn": "SN-SCAN-0001", "script_id": script_id})
    assert allowed.status_code == 200 and allowed.json()["can_start"] is True
    # 测合格后再扫一次：被拦截（已合格禁止重复测试）
    started = client.post("/api/test-runs", json={"sn": "SN-SCAN-0001", "script_id": script_id})
    assert wait_run(client, started.json()["id"])["status"] == "PASS"
    blocked = client.post("/api/test-runs/scan", json={"sn": "SN-SCAN-0001", "script_id": script_id})
    assert blocked.json()["can_start"] is False and "已测试合格" in blocked.json()["message"]
    # 同一个 SN 扫别的产品的流程：型号不符被拦
    other = create_script(client, simulator_script("别的产品流程", product="UPL-2"))
    mismatch = client.post("/api/test-runs/scan", json={"sn": "SN-SCAN-0001", "script_id": other})
    assert mismatch.json()["can_start"] is False

    rows = env.db.all("SELECT * FROM scan_events ORDER BY id")
    assert [(item["sn"], item["can_start"], item["reason"], item["username"], item["station"]) for item in rows] == [
        ("SN-SCAN-0001", 1, "ok", "admin", "ST-A"),
        ("SN-SCAN-0001", 0, "passed", "admin", "ST-A"),
        ("SN-SCAN-0001", 0, "binding", "admin", "ST-A"),
    ]
    assert rows[0]["flow_uid"] and rows[0]["script_name"] == "整机测试" and rows[0]["product_model"] == "UPL-1"

    calls = env.drain()
    assert [item[0] for item in calls if item[0] == "scan"] == ["scan"]
    stored = env.hub_db.all("SELECT * FROM scan_events ORDER BY local_id")
    assert [(item["sn"], item["reason"], item["flow_uid"]) for item in stored] == [
        ("SN-SCAN-0001", "ok", rows[0]["flow_uid"]), ("SN-SCAN-0001", "passed", rows[0]["flow_uid"]),
        ("SN-SCAN-0001", "binding", rows[2]["flow_uid"]),
    ]
    assert master.get_state(env.db, "scan_cursor", 0) == rows[-1]["id"]
    # 游标推进后再补传不会重发
    assert ingest.flush_scan(env.db, env.relay, "ST-A") == 0
    # 型号不符那次扫码报的是流程的产品，不改动 SN 谱系里实际的型号
    assert env.hub_db.one("SELECT product_model FROM sn_registry WHERE sn = 'SN-SCAN-0001'")["product_model"] == "UPL-1"


def test_scan_recording_failure_does_not_break_precheck(env, monkeypatch):
    def broken(sql, params=()):
        raise RuntimeError("disk full")

    monkeypatch.setattr(env.db, "execute", broken)
    script_id = create_script(env.client, simulator_script("整机测试"))
    response = env.client.post("/api/test-runs/scan", json={"sn": "SN-SCAN-0009", "script_id": script_id})
    assert response.status_code == 200 and response.json()["can_start"] is True


def test_backfill_queues_everything(env, monkeypatch):
    """“补传历史”：调试运行、MES 结果、烧录台任务、老化任务状态都补进队列，扫码与审计游标归零。"""
    script_id = create_script(env.client, simulator_script("整机测试"))
    debug = env.client.post("/api/test-runs", json={
        "sn": "SN-BF-0001", "script_id": script_id, "debug": {"mode": "only", "target": "s1"},
    })
    wait_run(env.client, debug.json()["id"])
    job = env.client.post("/api/aging/jobs", json={"name": "历史任务", "script_id": script_id}).json()
    env.db.execute("DELETE FROM sync_outbox")
    master.set_state(env.db, "scan_cursor", 999)
    master.set_state(env.db, "audit_cursor", 999)

    woke = []
    monkeypatch.setattr(app_module.sync_manager, "wake", lambda: woke.append(True))
    response = env.client.post("/api/hub/backfill-data", json={})
    assert response.status_code == 200, response.text
    assert response.json()["debug_runs"] == 1 and response.json()["truncated"] is False
    rows = env.db.all("SELECT kind, payload_json FROM sync_outbox ORDER BY id")
    assert [row["kind"] for row in rows] == ["aging.batch", "run"]
    aging = json.loads(rows[0]["payload_json"])
    assert aging["job"]["id"] == job["id"] and aging["complete"] is True
    assert master.get_state(env.db, "scan_cursor", 0) == 0 and master.get_state(env.db, "audit_cursor", 0) == 0
    assert woke == [True]
