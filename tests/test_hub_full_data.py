"""Hub 全量数据上行：老化任务/通道状态、烧录台任务、MES 上传结果、调试运行、扫码与工站活动时长。

这些数据以前只有一部分上得来（老化只有逐轮记录、通道结束状态不传；MES 结果、烧录台排队任务、
调试运行、扫码完全不上传），看板统计不到。这里逐类验证：入队形状 → 服务器入库 → 幂等 →
旧快照晚到被丢弃 → 厂内 Hub 记入上报日志（转发云端）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, handshake, login, make_device, make_hub
from testsystem.hub.live import accumulate_activity
from testsystem.hub.uplink import UPLINK_KINDS
from testsystem.hubsync import ingest as edge_ingest
from testsystem.hubsync import outbox
from testsystem.utils import _utc_text, utc_now

JOB = {"id": "aging_job_1", "name": "A1S 老化", "product_model": "A1S", "script_name": "老化流程",
       "script_version": 3, "operator": "admin", "config": {"max_cycles": 10}, "created_at": "2026-12-12T00:00:00Z"}


@pytest.fixture()
def hub(tmp_path):
    """一个厂内 Hub + 一台已握手的终端（ST-A）。不启动上报线程：转发由测试手动驱动。"""
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A", "A 工站")
        handshake(client, token, "ST-A", "dev_a_0000001")
        yield db, app, client, device_headers(token)


def aging_state(seq: int, channels: list[dict], *, job: dict | None = None, **flags: object) -> dict:
    """一份老化任务完整快照：任务 + 全部通道（状态变化时发的那一种）。"""
    return {"station": "ST-A", "batch_id": "aging-state-x", "seq": seq, "job": dict(job or JOB),
            "channels": channels, "complete": True, **flags}


def channel(number: int, sn: str | None, status: str, **extra: object) -> dict:
    """通道的完整快照。"""
    return {"job_id": "aging_job_1", "channel_no": number, "sn": sn, "status": status, "cycle_count": 0,
            "pass_count": 0, "fail_count": 0, "first_fail_at": None, "first_fail_cycle": None,
            "last_cycle_at": None, "last_message": "", "elapsed_s": 0.0, "script_name": None,
            "script_version": None, "started_at": None, "finished_at": None, "stats": {}, "values": {}, **extra}


def cycle_batch(cycle_id: int, seq: int, number: int = 1, sn: str = "SN-A1", status: str = "PASS",
                passes: int = 0, fails: int = 0) -> dict:
    """终端每一轮结束时发的那种批次：任务 + 通道轻量快照（不带起止时间 / 统计 / 数值）+ 这一轮。"""
    light = channel(number, sn, "RUNNING", cycle_count=cycle_id, pass_count=passes, fail_count=fails)
    for key in ("started_at", "finished_at", "stats", "values"):
        light.pop(key)
    return {"station": "ST-A", "batch_id": f"aging-{cycle_id}", "seq": seq, "job": dict(JOB), "channels": [light],
            "cycles": [{"id": cycle_id, "job_id": "aging_job_1", "channel_no": number, "cycle_no": cycle_id,
                        "sn": sn, "status": status, "started_at": utc_now(), "duration_ms": 1200, "message": "",
                        "values": {"voltage": 48.1}, "steps": None, "script_name": None, "script_version": None}]}


def row(db, sql: str, params: tuple = ()) -> dict:
    return dict(db.one(sql, params))


def flash_job(seq: int, status: str, job_id: int = 7, sn: str = "SN-F7", **extra: object) -> dict:
    return {"station": "ST-A", "batch_id": f"flash-job-{job_id}", "seq": seq,
            "job": {"id": job_id, "profile": "烧录台-simulator-COM7", "backend": "simulator", "manual": True,
                    "firmware_name": "main.bin", "firmware_version": "1.0.0", "firmware_sha256": "a" * 64,
                    "sn": sn, "target": "", "product_model": "A1S", "operator": "admin", "status": status,
                    "progress": 0, "message": "", "duration_ms": 0, "started_at": None, "finished_at": None,
                    "created_at": "2026-12-12T01:00:00Z", **extra}}


def run_bundle(report_no: str = "RPT-MES-1", sn: str = "SN-MES") -> dict:
    now = utc_now()
    return {
        "run": {"id": f"run_{report_no}", "station": "ST-A", "sn": sn, "product_model": "PROD-1", "flow_uid": "flow_1",
                "flow_version": 1, "status": "PASS", "operator": "tester", "started_at": now, "finished_at": now,
                "duration_ms": 1000,
                "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": "PROD-1", "steps": []}},
        "items": [], "controls": [], "flash_records": [],
        "report": {"report_no": report_no, "status": "PASS", "summary": {"passed": 1, "failed": 0},
                   "report_json": {"report_no": report_no, "sn": sn, "status": "PASS"}, "started_at": now,
                   "finished_at": now, "duration_ms": 1000, "mes_status": "PENDING"},
    }


def mes_event(seq: int, report_no: str, status: str, attempts: int, logs: list[dict]) -> dict:
    return {"report_no": report_no, "action": "mes", "at": utc_now(), "seq": seq,
            "mes": {"status": status, "attempts": attempts,
                    "uploaded_at": utc_now() if status == "SUCCESS" else None,
                    "response": "ok" if status == "SUCCESS" else "HTTP 500"},
            "logs": logs}


def scan_event(local_id: int, sn: str, reason: str, product: str = "PROD-1") -> dict:
    return {"id": local_id, "sn": sn, "product_model": product, "flow_uid": "flow_1", "script_name": "整机测试",
            "username": "operator1", "can_start": reason == "ok", "reason": reason, "created_at": utc_now()}


# ---------- 老化 ----------


def test_aging_state_lifecycle_reaches_the_server(hub):
    """新建 → 启动 → 跑了几轮 → 结束：服务器上的通道状态、起止时间与任务结束时间都跟着变。"""
    db, _app, client, headers = hub
    started, finished = "2026-12-12T01:00:00Z", "2026-12-12T03:00:00Z"
    steps = [
        aging_state(10, [channel(1, None, "IDLE"), channel(2, None, "IDLE")]),
        aging_state(11, [channel(1, "SN-A1", "RUNNING", started_at=started), channel(2, None, "IDLE")]),
        cycle_batch(1, 12, passes=1), cycle_batch(2, 13, passes=2), cycle_batch(3, 14, status="FAIL", passes=2, fails=1),
    ]
    for payload in steps:
        response = client.post("/api/v1/ingest/aging", headers=headers, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["dropped"] == 0
    current = row(db, "SELECT * FROM aging_channels WHERE channel_no = 1")
    assert (current["status"], current["sn"], current["started_at"]) == ("RUNNING", "SN-A1", started)
    assert (current["cycle_count"], current["pass_count"], current["fail_count"]) == (3, 2, 1)
    # 轻量快照（每一轮）不带起止时间 / 统计 / 数值：保留之前完整快照写入的值，不会被清空
    assert current["finished_at"] is None and current["values_json"] == "{}" and current["seq"] == 14
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 3
    assert row(db, "SELECT ended_at, seq FROM aging_jobs") == {"ended_at": None, "seq": 14}

    response = client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        15,
        [channel(1, "SN-A1", "FAIL", cycle_count=3, pass_count=2, fail_count=1, started_at=started,
                 finished_at=finished, first_fail_cycle=3, last_message="第 3 轮失败",
                 stats={"voltage": {"min": 47.9, "count": 3}}, values={"voltage": 47.9}),
         channel(2, None, "IDLE")],
    ))
    assert response.status_code == 200
    current = row(db, "SELECT * FROM aging_channels WHERE channel_no = 1")
    assert (current["status"], current["finished_at"], current["first_fail_cycle"]) == ("FAIL", finished, 3)
    assert json.loads(current["stats_json"]) == {"voltage": {"min": 47.9, "count": 3}}
    assert json.loads(current["values_json"]) == {"voltage": 47.9} and current["seq"] == 15
    # 还有通道没开始：任务不算结束
    assert row(db, "SELECT ended_at FROM aging_jobs")["ended_at"] is None

    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        16, [channel(1, "SN-A1", "FAIL", finished_at=finished), channel(2, None, "PASS", finished_at=finished)]
    ))
    # 全部通道都不再运行、也没有未开始的：任务结束时间取最晚的通道结束时间
    assert row(db, "SELECT ended_at FROM aging_jobs")["ended_at"] == finished


def test_aging_rebind_archives_the_previous_unit(hub):
    """同一个通道换了一台产品：上一台的最终结果归档进 aging_segments（老化良率按“台”统计靠它）。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        20, [channel(1, "SN-A1", "PASS", cycle_count=10, pass_count=10, started_at="2026-12-11T01:00:00Z",
                     finished_at="2026-12-11T02:00:00Z", elapsed_s=3600.0, stats={"voltage": {"max": 48.2}})]
    ))
    assert db.one("SELECT COUNT(*) AS n FROM aging_segments")["n"] == 0, "还是同一台：不归档"
    # 清空通道（SN 置空、统计归零）：上一台在这里归档
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(21, [channel(1, None, "IDLE")]))
    archived = row(db, "SELECT * FROM aging_segments")
    assert (archived["sn"], archived["status"], archived["cycle_count"], archived["pass_count"]) == ("SN-A1", "PASS", 10, 10)
    assert archived["elapsed_s"] == 3600.0 and archived["started_at"] == "2026-12-11T01:00:00Z"
    assert json.loads(archived["stats_json"]) == {"voltage": {"max": 48.2}}
    assert row(db, "SELECT sn, status, cycle_count FROM aging_channels") == {"sn": None, "status": "IDLE", "cycle_count": 0}

    # 不经过“置空”直接换绑另一台：同样归档
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        22, [channel(1, "SN-B2", "RUNNING", started_at=utc_now())]
    ))
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        23, [channel(1, "SN-C3", "RUNNING", started_at=utc_now())]
    ))
    segments = db.all("SELECT sn, status FROM aging_segments ORDER BY sn")
    assert [(item["sn"], item["status"]) for item in segments] == [("SN-A1", "PASS"), ("SN-B2", "RUNNING")]
    assert row(db, "SELECT sn FROM aging_channels")["sn"] == "SN-C3"


def test_aging_stale_snapshot_arriving_late_is_dropped(hub):
    """某次发送失败后重试：旧的“运行中”快照晚于新的“已结束”快照到达，不能把通道写回运行中。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        30, [channel(1, "SN-A1", "PASS", cycle_count=10, pass_count=10, finished_at=utc_now())]
    ))
    late = client.post("/api/v1/ingest/aging", headers=headers, json=cycle_batch(7, 29))
    assert late.status_code == 200 and late.json()["dropped"] == 2, "任务和通道两份旧快照都丢弃"
    assert row(db, "SELECT status, cycle_count FROM aging_channels") == {"status": "PASS", "cycle_count": 10}
    # 旧批次里的轮次记录照样入库（轮次是按 id 幂等的明细，不存在新旧覆盖的问题）
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 1

    # 任务的旧快照（改名之前拍的）同样丢弃
    renamed = aging_state(31, [channel(1, "SN-A1", "PASS", cycle_count=10, pass_count=10)])
    renamed["job"]["name"] = "新名字"
    client.post("/api/v1/ingest/aging", headers=headers, json=renamed)
    old_job = cycle_batch(8, 28)
    old_job["job"]["name"] = "A1S 老化"
    response = client.post("/api/v1/ingest/aging", headers=headers, json=old_job)
    assert response.json()["dropped"] == 2 and response.json()["cycles"] == 1
    assert row(db, "SELECT name FROM aging_jobs")["name"] == "新名字"
    assert row(db, "SELECT name FROM aging_jobs")["name"] == "新名字"


def test_aging_delete_leaves_a_tombstone_and_rejects_late_data(hub):
    """终端删除任务：服务器删掉任务并留墓碑；断网期间积压的轮次包晚到时被拒收，不会把任务又写回来。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(40, [channel(1, "SN-A1", "RUNNING")]))
    client.post("/api/v1/ingest/aging", headers=headers, json=cycle_batch(1, 41))
    response = client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        42, [channel(1, "SN-A1", "RUNNING")], deleted=True
    ))
    assert response.status_code == 200
    assert row(db, "SELECT deleted_at FROM aging_jobs")["deleted_at"]
    for table in ("aging_channels", "aging_cycles", "aging_segments"):
        assert db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 0, table

    late = client.post("/api/v1/ingest/aging", headers=headers, json=cycle_batch(2, 39))
    assert late.status_code == 200 and late.json()["dropped"] == 3 and late.json()["cycles"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM aging_channels")["n"] == 0
    # 重复的删除事件幂等
    again = client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        42, [channel(1, "SN-A1", "RUNNING")], deleted=True
    ))
    assert again.status_code == 200

    # 从没见过就删了（任务建好没多久就删）：补一行任务再打墓碑
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(
        50, [], job={**JOB, "id": "aging_job_2"}, deleted=True
    ))
    assert db.one("SELECT deleted_at FROM aging_jobs WHERE job_id = 'aging_job_2'")["deleted_at"]

    # 墓碑过了保留期才物理删除
    db.execute("UPDATE aging_jobs SET deleted_at = ? WHERE job_id = 'aging_job_2'",
               (_utc_text(datetime.now(UTC) - timedelta(days=40)),))
    assert db.prune_tombstones() == 1
    assert db.one("SELECT COUNT(*) AS n FROM aging_jobs WHERE job_id = 'aging_job_2'")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM aging_jobs WHERE job_id = 'aging_job_1'")["n"] == 1


def test_aging_complete_snapshot_removes_deleted_channels(hub):
    """终端删掉了一个从未启动的通道：完整快照里没有它，服务器跟着删。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(60, [channel(1, None, "IDLE"), channel(2, None, "IDLE")]))
    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(61, [channel(1, None, "IDLE")]))
    assert [item["channel_no"] for item in db.all("SELECT channel_no FROM aging_channels")] == [1]
    # 逐轮批次不是完整快照（只有一个通道的轻量快照），不能据此删别的通道
    client.post("/api/v1/ingest/aging", headers=headers, json=cycle_batch(1, 62))
    assert [item["channel_no"] for item in db.all("SELECT channel_no FROM aging_channels")] == [1]


def test_aging_batch_without_seq_still_works(hub):
    """不带 seq 的批次（没有状态快照可比新旧）照常入库；连任务 id 都没有的才拒绝。"""
    db, _app, client, headers = hub
    payload = cycle_batch(1, 0)
    payload["channels"][0].pop("script_name")
    payload["channels"][0].pop("script_version")
    response = client.post("/api/v1/ingest/aging", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert row(db, "SELECT status, seq FROM aging_channels") == {"status": "RUNNING", "seq": 0}
    missing = client.post("/api/v1/ingest/aging", headers=headers, json={"station": "ST-A"})
    assert missing.status_code == 422


# ---------- 烧录台任务 ----------


def test_flash_job_lifecycle_and_stale_drop(hub):
    """排队 → 执行（带开始时间）→ 成功；排队取消的任务也看得到；旧快照晚到被丢弃。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(70, "QUEUED"))
    client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(
        71, "RUNNING", started_at="2026-12-12T01:02:00Z", progress=40, message="擦除中"
    ))
    response = client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(
        72, "OK", started_at="2026-12-12T01:02:00Z", finished_at="2026-12-12T01:03:00Z", progress=100,
        duration_ms=60000, message="烧录完成"
    ))
    assert response.status_code == 200
    job = row(db, "SELECT * FROM flash_jobs WHERE local_id = 7")
    assert (job["status"], job["progress"], job["duration_ms"]) == ("OK", 100, 60000)
    assert job["started_at"] == "2026-12-12T01:02:00Z" and job["finished_at"] == "2026-12-12T01:03:00Z"
    assert (job["product_model"], job["manual"], job["seq"]) == ("A1S", 1, 72)

    late = client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(69, "CANCELLED", finished_at=utc_now()))
    assert late.status_code == 200
    assert row(db, "SELECT status FROM flash_jobs WHERE local_id = 7")["status"] == "OK"

    # 同一批里既有任务快照又有烧录记录：两条都入库
    cancelled = flash_job(73, "CANCELLED", job_id=8, sn="SN-F8", finished_at=utc_now(), message="排队中被取消")
    cancelled["records"] = [{
        "local_id": 5, "run_id": None, "item_path": "flash-job:8", "sn": "SN-F8", "operator": "admin",
        "product_model": "A1S", "firmware_name": "main.bin", "firmware_version": "1.0.0",
        "firmware_sha256": "a" * 64, "backend": "simulator", "ok": False, "message": "排队中被取消",
        "duration_ms": 0, "details_json": "{}", "finished_at": utc_now(),
    }]
    client.post("/api/v1/ingest/flash", headers=headers, json=cancelled)
    assert row(db, "SELECT status, sn FROM flash_jobs WHERE local_id = 8") == {"status": "CANCELLED", "sn": "SN-F8"}
    assert db.one("SELECT COUNT(*) AS n FROM flash_records WHERE local_id = 5")["n"] == 1


# ---------- MES 上传结果 ----------


def test_mes_upload_results_update_the_report(hub):
    """运行包落库时 MES 还没上传；之后每次上传的结果由 mes 事件补上，留痕按尝试次数幂等。"""
    db, _app, client, headers = hub
    client.post("/api/v1/ingest/run", headers=headers, json=run_bundle())
    assert row(db, "SELECT mes_status, mes_attempts FROM reports") == {"mes_status": "PENDING", "mes_attempts": 0}

    failed_log = {"attempt": 1, "success": False, "response": "HTTP 500", "created_at": utc_now()}
    first = mes_event(80, "RPT-MES-1", "FAILED", 1, [failed_log])
    assert client.post("/api/v1/ingest/report-state", headers=headers, json=first).status_code == 200
    assert row(db, "SELECT mes_status, mes_attempts, uploaded_at FROM reports") == {
        "mes_status": "FAILED", "mes_attempts": 1, "uploaded_at": None
    }
    assert row(db, "SELECT attempt, success, response FROM mes_upload_logs") == {
        "attempt": 1, "success": 0, "response": "HTTP 500"
    }

    second = mes_event(81, "RPT-MES-1", "SUCCESS", 2, [
        failed_log, {"attempt": 2, "success": True, "response": "ok", "created_at": utc_now()}
    ])
    client.post("/api/v1/ingest/report-state", headers=headers, json=second)
    report = row(db, "SELECT mes_status, mes_attempts, uploaded_at, mes_response FROM reports")
    assert report["mes_status"] == "SUCCESS" and report["mes_attempts"] == 2 and report["uploaded_at"]
    assert report["mes_response"] == "ok"
    assert [(item["attempt"], item["success"]) for item in db.all("SELECT * FROM mes_upload_logs ORDER BY attempt")] == [(1, 0), (2, 1)]

    # 第一次失败的那个事件重试晚到：不能把“已成功”改回“失败”
    client.post("/api/v1/ingest/report-state", headers=headers, json=first)
    assert row(db, "SELECT mes_status, mes_attempts FROM reports") == {"mes_status": "SUCCESS", "mes_attempts": 2}

    # 服务器上还没有这份报告（运行包没到）：忽略，不算错误
    unknown = client.post("/api/v1/ingest/report-state", headers=headers,
                          json=mes_event(82, "RPT-NOPE", "FAILED", 1, []))
    assert unknown.status_code == 200 and unknown.json()["ignored"] is True
    bad = client.post("/api/v1/ingest/report-state", headers=headers, json={"report_no": "RPT-MES-1", "action": "upload"})
    assert bad.status_code == 422


def test_run_bundle_carries_mes_result_for_backfill(hub):
    """补传历史时运行包里直接带上已有的 MES 结果，服务器不用再等 mes 事件。"""
    db, _app, client, headers = hub
    payload = run_bundle("RPT-MES-2", "SN-MES-2")
    payload["report"].update(mes_status="FAILED", mes_attempts=3, uploaded_at=None)
    client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert row(db, "SELECT mes_status, mes_attempts FROM reports") == {"mes_status": "FAILED", "mes_attempts": 3}


# ---------- 调试运行 ----------


def test_debug_run_without_report_is_stored(hub):
    """单步调试不产生报告：运行、测试项、控制事件照样入库（统计调试次数与耗时），但不进 SN 谱系。"""
    db, app, client, headers = hub
    now = utc_now()
    payload = {
        "run": {"id": "run_debug_1", "station": "ST-A", "sn": "SN-DBG", "product_model": "PROD-1", "flow_uid": "flow_1",
                "flow_version": 1, "status": "PASS", "operator": "engineer", "debug": 1, "started_at": now,
                "finished_at": now, "duration_ms": 800,
                "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": "PROD-1", "steps": []}},
        "items": [
            {"item_id": "i1", "item_name": "电压", "sequence": 1, "status": "PASS", "duration_ms": 400},
            {"item_id": "i2", "item_name": "电流", "sequence": 2, "status": "PENDING", "duration_ms": 0, "skipped": 1},
        ],
        "controls": [], "flash_records": [], "report": None,
    }
    response = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["report_no"] == ""
    run = row(db, "SELECT * FROM test_runs")
    assert run["debug"] == 1 and run["operator"] == "engineer" and run["duration_ms"] == 800
    assert db.one("SELECT COUNT(*) AS n FROM test_items")["n"] == 2
    assert db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM sn_registry")["n"] == 0
    artifacts = app.state.context.store.single_storage.root
    assert not artifacts.exists() or not any(artifacts.iterdir()), "调试运行没有报告，不写制品"

    again = client.post("/api/v1/ingest/run", headers=headers, json=payload)
    assert again.json()["duplicate"] is True
    assert db.one("SELECT COUNT(*) AS n FROM test_runs")["n"] == 1

    # 正式运行不带报告仍然拒绝；缺 run.id 也拒绝
    formal = run_bundle("RPT-X", "SN-X")
    formal["report"] = None
    assert client.post("/api/v1/ingest/run", headers=headers, json=formal).status_code == 422
    assert client.post("/api/v1/ingest/run", headers=headers, json={"run": {}}).status_code == 422


# ---------- 扫码预检 ----------


def test_scan_events_are_stored_and_merge_into_sn_registry(hub):
    db, _app, client, headers = hub
    events = [
        scan_event(1, "SN-1", "ok"),
        scan_event(2, "SN-2", "passed"),
        scan_event(3, "SN-3", "busy"),
        # 型号不符被拦：报的是流程的产品，不是 SN 实际的型号，不能并进 SN 谱系
        scan_event(4, "SN-4", "binding", product="PROD-2"),
    ]
    response = client.post("/api/v1/ingest/scan", headers=headers, json={"station": "ST-A", "batch_id": "scan-1-4", "events": events})
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 4
    stored = db.all("SELECT * FROM scan_events ORDER BY local_id")
    assert [(item["sn"], item["can_start"], item["reason"], item["username"]) for item in stored] == [
        ("SN-1", 1, "ok", "operator1"), ("SN-2", 0, "passed", "operator1"),
        ("SN-3", 0, "busy", "operator1"), ("SN-4", 0, "binding", "operator1"),
    ]
    assert stored[0]["flow_uid"] == "flow_1" and stored[0]["script_name"] == "整机测试"
    assert [item["sn"] for item in db.all("SELECT sn FROM sn_registry")] == ["SN-1"], "只有放行的扫码并入 SN 谱系"
    assert row(db, "SELECT product_model FROM sn_registry WHERE sn = 'SN-1'")["product_model"] == "PROD-1"
    # 重发同一批：幂等
    client.post("/api/v1/ingest/scan", headers=headers, json={"station": "ST-A", "batch_id": "scan-1-4", "events": events})
    assert db.one("SELECT COUNT(*) AS n FROM scan_events")["n"] == 4


# ---------- 工站活动时长 ----------


def test_activity_accumulates_between_heartbeats(tmp_path):
    """两次心跳之间的时长按这次心跳报的状态记进小时桶；跨整点分开记；超过离线阈值不记。"""
    db, _app = make_hub(tmp_path)
    start = datetime(2026, 12, 12, 1, 30, 0, tzinfo=UTC)
    text = _utc_text
    with db.transaction() as connection:
        assert accumulate_activity(connection, "default", "ST-A", text(start), start + timedelta(seconds=30), testing=True) == 30.0
        # 第一次心跳（没有上一次的时间）不记
        assert accumulate_activity(connection, "default", "ST-B", None, start) == 0.0
        # 空闲 30 秒，烧录台有任务
        accumulate_activity(connection, "default", "ST-A", text(start + timedelta(seconds=30)),
                            start + timedelta(seconds=60), flash=True)
        # 跨整点：01:59:50 → 02:00:10，两个桶各 10 秒
        accumulate_activity(connection, "default", "ST-A", text(start.replace(minute=59, second=50)),
                            start.replace(hour=2, minute=0) + timedelta(seconds=10), aging=True)
        # 断网 10 分钟后回来：超过离线阈值，只记阈值这么长
        assert accumulate_activity(connection, "default", "ST-A", text(start.replace(hour=2, minute=0)),
                                   start.replace(hour=2, minute=10), debug=True) == 90.0
        # 时钟倒退 / 没有间隔：不记
        assert accumulate_activity(connection, "default", "ST-A", text(start.replace(hour=3)), start) == 0.0
        assert accumulate_activity(connection, "default", "ST-A", "存坏了的时间", start) == 0.0
    buckets = {item["bucket"]: item for item in db.all("SELECT * FROM device_activity")}
    first, second = text(datetime(2026, 12, 12, 1, tzinfo=UTC)), text(datetime(2026, 12, 12, 2, tzinfo=UTC))
    assert set(buckets) == {first, second}
    assert (buckets[first]["online_s"], buckets[first]["testing_s"]) == (70.0, 30.0), "30 + 30 + 跨整点落在 01 点桶的 10 秒"
    assert buckets[first]["flash_s"] == 30.0
    assert buckets[second]["online_s"] == pytest.approx(100.0)
    assert buckets[second]["aging_s"] == pytest.approx(10.0)
    assert buckets[second]["debug_s"] == 90.0
    assert buckets[second]["testing_s"] == 0.0
    # 01 点桶里记了 4 次心跳（含时钟倒退那次：不记时长，只记次数），02 点桶 2 次
    assert (buckets[first]["heartbeats"], buckets[second]["heartbeats"]) == (4, 2)


def test_heartbeat_endpoint_records_activity(hub):
    db, _app, client, headers = hub
    assert client.post("/api/v1/status", headers=headers, json={"device_id": "dev_a_0000001"}).status_code == 200
    db.execute("UPDATE device_status SET reported_at = ? WHERE station_code = 'ST-A'",
               (_utc_text(datetime.now(UTC) - timedelta(seconds=20)),))
    second = client.post("/api/v1/status", headers=headers, json={
        "device_id": "dev_a_0000001", "flash": 2,
        "run": {"run_id": "run_1", "sn": "SN-LIVE", "total": 10, "done": 4},
    })
    assert second.status_code == 200
    activity = db.one("SELECT * FROM device_activity WHERE station_code = 'ST-A'")
    assert 15 <= activity["online_s"] <= 25 and activity["testing_s"] == activity["flash_s"] == activity["online_s"]
    assert activity["heartbeats"] == 1, "第一次心跳没有上一次的时间，只记次数不记时长"
    live = client.get("/api/hub/live").json()
    assert live["terminals"][0]["state"] == "testing" and live["terminals"][0]["flash"] == 2
    # 调试 / 烧录台占着工位时实时状态不再是“空闲”
    client.post("/api/v1/status", headers=headers, json={"device_id": "dev_a_0000001", "flash": 2})
    assert client.get("/api/hub/live").json()["terminals"][0]["state"] == "flash"
    client.post("/api/v1/status", headers=headers, json={"device_id": "dev_a_0000001", "debug": True})
    assert client.get("/api/hub/live").json()["terminals"][0]["state"] == "debug"


# ---------- 厂内 Hub → 云端 ----------


def test_new_data_is_journaled_for_cloud_relay(hub):
    """厂内 Hub 收到这些数据后记进上报日志（云端启用后才记），转发时各走对应的 ingest 路径。"""
    db, app, client, headers = hub
    assert {"scan.batch", "aging.batch", "flash.batch", "report.state"} <= set(UPLINK_KINDS)
    ctx = app.state.context
    ctx.uplink.update_config({"enabled": True, "url": "http://127.0.0.1:9", "token": "site-token"})

    client.post("/api/v1/ingest/aging", headers=headers, json=aging_state(90, [channel(1, "SN-A1", "RUNNING")]))
    client.post("/api/v1/ingest/aging", headers=headers, json=cycle_batch(1, 91))
    client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(92, "OK"))
    client.post("/api/v1/ingest/scan", headers=headers,
                json={"station": "ST-A", "batch_id": "scan-1-1", "events": [scan_event(1, "SN-1", "ok")]})
    client.post("/api/v1/ingest/run", headers=headers, json=run_bundle("RPT-RELAY", "SN-RELAY"))
    client.post("/api/v1/ingest/report-state", headers=headers, json=mes_event(
        93, "RPT-RELAY", "FAILED", 1, [{"attempt": 1, "success": False, "response": "x", "created_at": utc_now()}]
    ))
    pending = db.all("SELECT kind, entity_key, depends_on FROM sync_outbox WHERE acked_at IS NULL ORDER BY id")
    assert [item["kind"] for item in pending] == ["aging.batch", "aging.batch", "flash.batch", "scan.batch", "run", "report.state"]
    mes_row = next(item for item in pending if item["kind"] == "report.state")
    assert mes_row["depends_on"] == "run_RPT-RELAY", "MES 结果要排在运行包之后"

    sent: list[tuple[str, object]] = []

    class FakeCloud:
        def send_run(self, bundle):
            sent.append(("run", bundle))

        def send_batch(self, kind, payload):
            sent.append((kind, payload))

    while True:
        claimed = outbox.claim_next(db, tuple(UPLINK_KINDS))
        if claimed is None:
            break
        assert edge_ingest.push_outbox_row(db, FakeCloud(), claimed, db.path.parent) == "ok"
    assert [item[0] for item in sent] == ["aging", "aging", "flash", "scan", "run", "report-state"]
    assert sent[3][1]["events"][0]["reason"] == "ok"
    assert sent[5][1]["mes"]["status"] == "FAILED"
    assert db.one("SELECT COUNT(*) AS n FROM reports WHERE cloud_synced_at IS NOT NULL")["n"] == 0, "云端确认标记由上报线程写"


def test_line_late_complete_snapshot_preserves_new_channels_and_removals(hub):
    db, _app, client, headers = hub

    def send(body):
        result = client.post("/api/v1/ingest/aging", headers=headers, json=body)
        assert result.status_code == 200, result.text
        return sorted(r["channel_no"] for r in db.all("SELECT channel_no FROM aging_channels"))

    first = aging_state(10, [channel(1, None, "IDLE")])
    second = aging_state(11, [channel(1, None, "IDLE"), channel(2, None, "IDLE")])
    assert send(second) == [1, 2]
    assert send(first) == [1, 2]
    assert send(aging_state(12, [channel(1, None, "IDLE")])) == [1]
    assert send(cycle_batch(1, 13)) == [1]
    assert send(second) == [1]
    assert send(aging_state(14, [])) == []
