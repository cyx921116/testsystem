"""Hub 统计接口：老化、烧录、测试项与 SPC、工站效率、操作日志、SN 追溯，以及云端角色下的按站点合并。

数据一半走真实的上行接口（老化 / 烧录 / 扫码 / 操作日志批次），一半直接写库（成百条测量值样本）。
验证的是口径与合并：台 / 轮次怎么数、比率由合并后的计数重算而不是对各站点的百分比取平均、
没有数据时是“空”而不是 0%。
"""
from __future__ import annotations

import statistics
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, handshake, login, make_device, make_hub
from hub_stats_helpers import (
    add_site,
    ago,
    ago_in_day,
    assertion,
    item,
    make_cloud,
    measure,
    seed_activity,
    seed_master,
    seed_flow,
    seed_repair,
    seed_report,
)
from testsystem.hub.audit import record
from testsystem.hub.stats_items import POINT_LIMIT, _series_view

JOB = {"id": "aging_job_1", "name": "A1S 老化", "product_model": "A1S", "script_name": "老化流程", "script_version": 3,
       "operator": "admin", "config": {"max_cycles": 10, "stop_conditions": {"rules": [{"variable": "voltage", "operator": "lt", "value": 46}]}},
       "created_at": "2026-12-12T00:00:00Z"}

VOLTAGE = [5.0, 5.02, 4.98, 5.05, 4.95, 5.0, 5.01, 4.99, 5.03, 4.97, 5.0, 5.0]


@pytest.fixture()
def hub(tmp_path):
    """一个厂内 Hub + 一台已握手的终端（ST-A，名称“A 工站”）。不启动上报线程。"""
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A", "A 工站")
        handshake(client, token, "ST-A", "dev_a_0000001")
        headers = device_headers(token)
        # 工站主数据：统计结果里带出工站名称
        pushed = client.post("/api/v1/master/push", headers=headers, json={
            "entity": "station", "key": "ST-A", "base_revision": 0, "payload": {"code": "ST-A", "name": "A 工站", "enabled": True},
        })
        assert pushed.status_code == 200, pushed.text
        yield db, app, client, headers


def channel(number: int, sn: str | None, status: str, **extra: Any) -> dict:
    """通道的完整快照。"""
    return {"job_id": "aging_job_1", "channel_no": number, "sn": sn, "status": status, "cycle_count": 0,
            "pass_count": 0, "fail_count": 0, "first_fail_at": None, "first_fail_cycle": None, "last_cycle_at": None,
            "last_message": "", "elapsed_s": 0.0, "script_name": None, "script_version": None, "started_at": None,
            "finished_at": None, "stats": {}, "values": {}, **extra}


def aging_state(client: TestClient, headers: dict, seq: int, channels: list[dict], **flags: Any) -> None:
    """发一份任务完整快照，并断言服务器全部收下。"""
    response = client.post("/api/v1/ingest/aging", headers=headers, json={
        "station": "ST-A", "batch_id": f"aging-state-{seq}", "seq": seq, "job": dict(JOB), "channels": channels,
        "complete": True, **flags,
    })
    assert response.status_code == 200, response.text
    assert response.json()["dropped"] == 0, response.text


def cycle(client: TestClient, headers: dict, cycle_id: int, seq: int, *, number: int = 1, sn: str = "SN-A1",
          status: str = "PASS", passes: int = 0, fails: int = 0, message: str = "", voltage: float = 48.0) -> None:
    """发一轮老化记录（终端每轮结束时发的那种批次：通道轻量快照 + 这一轮）。"""
    light = channel(number, sn, "RUNNING", cycle_count=cycle_id, pass_count=passes, fail_count=fails)
    for key in ("started_at", "finished_at", "stats", "values"):
        light.pop(key)
    response = client.post("/api/v1/ingest/aging", headers=headers, json={
        "station": "ST-A", "batch_id": f"aging-{cycle_id}", "seq": seq, "job": dict(JOB), "channels": [light],
        "cycles": [{"id": cycle_id, "job_id": "aging_job_1", "channel_no": number, "cycle_no": cycle_id, "sn": sn,
                    "status": status, "started_at": ago(minutes=45 - cycle_id), "duration_ms": 1200, "message": message,
                    "values": {"voltage": voltage}, "steps": None, "script_name": None, "script_version": None}],
    })
    assert response.status_code == 200, response.text


def flash_job(job_id: int, status: str, **extra: Any) -> dict:
    """一个烧录台任务的快照批次。"""
    return {"station": "ST-A", "batch_id": f"flash-job-{job_id}", "seq": job_id, "job": {
        "id": job_id, "profile": "烧录台-simulator-COM7", "backend": "simulator", "manual": True,
        "firmware_name": "main.bin", "firmware_version": "1.0.0", "firmware_sha256": "a" * 64, "sn": f"SN-F{job_id}",
        "target": "STM32F103", "product_model": "A1S", "operator": "admin", "status": status, "progress": 0,
        "message": "", "duration_ms": 0, "started_at": None, "finished_at": None,
        "created_at": ago(minutes=60 - job_id), **extra}}


def flash_record(local_id: int, sn: str, *, ok: bool = True, firmware: str = "main.bin", version: str = "1.0.0",
                 backend: str = "simulator", duration_ms: int = 1000, message: str = "", finished_at: str | None = None) -> dict:
    return {"id": local_id, "sn": sn, "operator": "admin", "product_model": "A1S", "firmware_name": firmware,
            "firmware_version": version, "firmware_sha256": "a" * 64, "backend": backend, "ok": ok,
            "message": message, "duration_ms": duration_ms, "finished_at": finished_at or ago(minutes=20)}


def get(client: TestClient, path: str, **params: Any) -> dict:
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# ---------- 老化 ----------


def test_aging_stats_count_units_cycles_and_failures(hub):
    """老化统计：台按“结束时间”数、轮次按“开始时间”数；换绑后上一台归档进来；比率由这些数重算。"""
    db, _app, client, headers = hub
    started, finished = ago(minutes=50), ago(minutes=20)
    aging_state(client, headers, 10, [channel(1, None, "IDLE"), channel(2, None, "IDLE")])
    aging_state(client, headers, 11, [channel(1, "SN-A1", "RUNNING", started_at=started), channel(2, None, "IDLE")])
    for number in range(1, 5):
        cycle(client, headers, number, 20 + number, passes=number, voltage=48 - number * 0.4)
    cycle(client, headers, 5, 25, status="FAIL", passes=4, fails=1, message="电压过低：实际 45.2 V", voltage=45.2)
    aging_state(client, headers, 30, [channel(
        1, "SN-A1", "FAIL", cycle_count=5, pass_count=4, fail_count=1, started_at=started, finished_at=finished,
        first_fail_cycle=5, last_message="第 5 轮失败", elapsed_s=2400,
    ), channel(2, None, "IDLE")])
    # 换了一台继续跑：上一台（SN-A1）归档，这一台还没结束、不计入区间内的台数
    aging_state(client, headers, 31, [channel(1, "SN-A2", "RUNNING", started_at=ago(minutes=10)), channel(2, None, "IDLE")])

    data = get(client, "/api/hub/stats/aging", range="24h")
    assert data["summary"] == {
        "jobs": 1, "running_jobs": 1, "channels": 2, "running_channels": 1,
        "units": 1, "units_pass": 0, "units_fail": 1, "units_stopped": 0, "pass_rate": 0.0,
        "cycles": 5, "cycles_pass": 4, "cycles_fail": 1, "cycle_pass_rate": 80.0,
        "elapsed_hours": 0.67, "avg_cycles": 5.0, "avg_first_fail_cycle": 5.0,
    }
    assert len(data["trend"]["points"]) == 24 and sum(point["cycles"] for point in data["trend"]["points"]) == 5
    assert data["trend"]["labels"][23].endswith(":00")
    [job] = data["by_job"]
    assert (job["job_id"], job["name"], job["product_model"], job["units"], job["fail"], job["pass_rate"]) == (
        "aging_job_1", "A1S 老化", "A1S", 1, 1, 0.0)
    assert (job["station_code"], job["station_name"], job["channels"], job["running"], job["site"]) == (
        "ST-A", "A 工站", 2, 1, "")
    [product] = data["by_product"]
    assert (product["product_model"], product["units"], product["fail"]) == ("A1S", 1, 1)
    [station] = data["by_station"]
    assert (station["station_code"], station["station_name"], station["units"]) == ("ST-A", "A 工站", 1)
    # 失败原因：轮次上的具体数值留作示例，计数按归一化后的消息（数字换成 #）
    reasons = {row["message"]: row for row in data["fail_reasons"]}
    assert reasons["电压过低：实际 # V"] == {"message": "电压过低：实际 # V", "count": 1, "example": "电压过低：实际 45.2 V"}
    assert reasons["第 # 轮失败"]["count"] == 1
    assert [(row["bucket"], row["count"]) for row in data["first_fail"]] == [
        ("1~10 轮", 1), ("11~50 轮", 0), ("51~100 轮", 0), ("100 轮以上", 0)]
    assert (data["range"], data["product"], data["station"], data["period"]["since"] < data["period"]["until"]) == (
        "24h", "", "", True)

    # 筛选：产品型号经由任务表、工站；没有数据时比率是空而不是 0%
    assert get(client, "/api/hub/stats/aging", range="24h", product="A1S")["summary"]["units"] == 1
    assert get(client, "/api/hub/stats/aging", range="24h", station="ST-A")["summary"]["units"] == 1
    empty = get(client, "/api/hub/stats/aging", range="24h", product="NOPE")["summary"]
    assert (empty["jobs"], empty["units"], empty["pass_rate"], empty["avg_cycles"]) == (0, 0, None, None)
    assert get(client, "/api/hub/stats/aging", range="24h", station="ST-Z")["summary"]["units"] == 0
    assert client.get("/api/hub/stats/aging", params={"range": "week"}).status_code == 422
    # 同样的条件第二次请求走缓存
    again = client.get("/api/hub/stats/aging", params={"range": "24h"})
    assert again.json()["summary"]["units"] == 1 and again.json()["cache_age_s"] >= 0


def test_aging_units_without_a_result_are_not_counted(hub):
    """还在运行 / 未开始的通道不计入台数，更不会被当成“通过”。"""
    db, _app, client, headers = hub
    aging_state(client, headers, 10, [channel(1, "SN-R1", "RUNNING", started_at=ago(minutes=60)), channel(2, None, "IDLE")])
    # 数据异常：运行中的通道却带着结束时间（服务重启时的残留之类）
    db.execute("UPDATE aging_channels SET finished_at = ? WHERE channel_no = 1", (ago(minutes=30),))
    summary = get(client, "/api/hub/stats/aging", range="24h")["summary"]
    assert (summary["units"], summary["units_pass"], summary["units_fail"], summary["pass_rate"]) == (0, 0, 0, None)
    assert (summary["channels"], summary["running_channels"], summary["running_jobs"]) == (2, 1, 1)


def test_aging_metrics_series_keeps_failed_cycles_and_limits(hub):
    """监控变量趋势：每个变量的统计值与抽稀后的序列（失败的轮次一定保留），停机条件的限值一并带出。"""
    _db, _app, client, headers = hub
    aging_state(client, headers, 10, [channel(1, "SN-A1", "RUNNING"), channel(2, "SN-A2", "RUNNING")])
    for number in range(1, 6):
        cycle(client, headers, number, 20 + number, number=1, passes=number if number < 5 else 4,
              fails=0 if number < 5 else 1, status="PASS" if number < 5 else "FAIL",
              message="" if number < 5 else "电压过低", voltage=48 - number * 0.5)
        cycle(client, headers, 100 + number, 40 + number, number=2, sn="SN-A2", passes=number, voltage=48.5)

    data = client.get("/api/hub/stats/aging/metrics", params={"station": "ST-A", "job": "aging_job_1", "channel": 1})
    assert data.status_code == 200, data.text
    data = data.json()
    assert (data["site"], data["channel_no"], data["cycles"], data["job"]["name"]) == ("", 1, 5, "A1S 老化")
    [metric] = data["metrics"]
    assert metric["name"] == "voltage" and metric["n"] == 5
    assert (metric["min"], metric["max"], metric["last"]) == (45.5, 47.5, 45.5)
    assert metric["limits"] == [{"operator": "lt", "value": 46}]
    assert [point["status"] for point in metric["points"]] == ["PASS", "PASS", "PASS", "PASS", "FAIL"]
    assert [point["cycle"] for point in metric["points"]] == [1, 2, 3, 4, 5]
    assert data["channel"]["sn"] == "SN-A1" and data["channel"]["status"] == "RUNNING"

    # 整个任务：两个通道的轮次合在一起；抽稀时失败的轮次不会被抽掉
    data = client.get("/api/hub/stats/aging/metrics", params={"station": "ST-A", "job": "aging_job_1", "points": 10}).json()
    assert data["cycles"] == 10 and data["channel"] is None
    assert [point["status"] for point in data["metrics"][0]["points"]].count("FAIL") == 1

    assert client.get("/api/hub/stats/aging/metrics", params={"station": "ST-A", "job": "nope"}).status_code == 404
    empty = client.get("/api/hub/stats/aging/metrics", params={"station": "ST-A", "job": "aging_job_1", "channel": 9}).json()
    assert empty["metrics"] == [] and empty["cycles"] == 0 and empty["channel"] is None
    assert client.get("/api/hub/stats/aging/metrics", params={"job": "aging_job_1"}).status_code == 422
    assert client.get("/api/hub/stats/aging/metrics", params={"station": "ST-A", "job": "aging_job_1", "channel": 0}).status_code == 422


def test_aging_prune_removes_old_pass_cycles_but_keeps_units(hub):
    """“通过”轮次明细按保留天数清理（默认永久保留）；台的结果在档案里，清理后良率统计不变。"""
    db, _app, client, headers = hub
    aging_state(client, headers, 10, [channel(1, "SN-A1", "RUNNING", started_at=ago(minutes=60))])
    for number in range(1, 6):
        cycle(client, headers, number, 20 + number, passes=min(number, 4), fails=number - min(number, 4),
              status="PASS" if number < 5 else "FAIL")
    aging_state(client, headers, 30, [channel(
        1, "SN-A1", "FAIL", cycle_count=5, pass_count=4, fail_count=1, started_at=ago(minutes=60),
        finished_at=ago(minutes=10), first_fail_cycle=5, elapsed_s=3000,
    )])
    # 通道换了下一台：这一台（SN-A1）的结果归档进台档案
    aging_state(client, headers, 31, [channel(1, "SN-A2", "RUNNING", started_at=ago(minutes=9))])
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 5
    get(client, "/api/hub/stats/aging", range="24h")
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 5, "保留天数是 0（永久）时不清理"
    db.execute("UPDATE aging_cycles SET started_at = ? WHERE status = 'PASS'", (ago(days=40),))

    saved = client.put("/api/hub/dashboard/settings", json={"aging_pass_keep_days": 30})
    assert saved.status_code == 200 and saved.json()["aging_pass_keep_days"] == 30
    # 换一组筛选条件，绕开结果缓存
    summary = get(client, "/api/hub/stats/aging", range="24h", product="A1S")["summary"]
    assert db.one("SELECT COUNT(*) AS n FROM aging_cycles")["n"] == 1, "过期的通过轮次被清掉，失败的留着"
    assert db.one("SELECT COUNT(*) AS n FROM aging_segments")["n"] == 1, "台的档案不受影响"
    assert (summary["units"], summary["units_fail"], summary["cycles"], summary["cycles_fail"]) == (1, 1, 1, 1)
    assert (summary["pass_rate"], summary["avg_cycles"]) == (0.0, 5.0)


# ---------- 烧录 ----------


def test_flash_stats_records_jobs_queue_and_active(hub):
    """烧录统计：烧录记录与烧录台任务各算各的；排队 / 执行时长从时间戳算；没开始就结束的不计入平均执行时长。"""
    _db, _app, client, headers = hub
    response = client.post("/api/v1/ingest/flash", headers=headers, json={"station": "ST-A", "records": [
        flash_record(1, "SN-F1"), flash_record(2, "SN-F2", duration_ms=250),
        flash_record(3, "SN-F3", ok=False, firmware="boot.bin", version="2.0.0", backend="jlink",
                     duration_ms=1000, message="连接目标失败 0x01"),
        # 区间外的（25 小时前）
        flash_record(4, "SN-F4", finished_at=ago(hours=25)),
    ]})
    assert response.status_code == 200, response.text
    jobs = [
        flash_job(1, "OK", duration_ms=120000, started_at=ago(minutes=58), finished_at=ago(minutes=55)),
        flash_job(2, "FAIL", backend="jlink", duration_ms=60000, message="校验失败：读到 0x1F",
                  started_at=ago(minutes=49), finished_at=ago(minutes=48)),
        flash_job(3, "CANCELLED", message="操作员取消", finished_at=ago(minutes=39)),
        flash_job(4, "RUNNING", progress=40, message="擦除中"),
    ]
    for payload in jobs:
        response = client.post("/api/v1/ingest/flash", headers=headers, json=payload)
        assert response.status_code == 200, response.text

    data = get(client, "/api/hub/stats/flash", range="24h")
    assert data["summary"] == {
        "records": 3, "ok": 2, "fail": 1, "rate": 66.7, "avg_duration_ms": 750,
        "jobs": 3, "jobs_ok": 1, "jobs_fail": 1, "jobs_cancelled": 1, "job_rate": 50.0,
        # 排队：1 分钟 + 9 分钟 + 18 分钟（没开始就结束的，从提交排队到结束）；执行：只有开始过的两个任务
        "avg_queue_ms": 560000, "avg_run_ms": 90000, "active": 1, "manual_jobs": 3, "auto_jobs": 0,
    }
    [active] = data["active_jobs"]
    assert (active["status"], active["progress"], active["message"], active["sn"], active["site"]) == (
        "RUNNING", 40, "擦除中", "SN-F4", "")
    firmware = {row["firmware_name"]: row for row in data["by_firmware"]}
    assert (firmware["main.bin"]["records"], firmware["main.bin"]["ok"], firmware["main.bin"]["jobs_ok"]) == (2, 2, 1)
    assert (firmware["boot.bin"]["fail"], firmware["boot.bin"]["rate"]) == (1, 0.0)
    backend = {row["backend"]: row for row in data["by_backend"]}
    assert (backend["simulator"]["records"], backend["simulator"]["jobs"]) == (2, 2)
    assert (backend["jlink"]["fail"], backend["jlink"]["jobs_fail"]) == (1, 1)
    assert data["by_target"][0]["target"] == "STM32F103" and data["by_target"][0]["jobs"] == 3
    assert data["by_product"][0]["product_model"] == "A1S" and data["by_station"][0]["station_name"] == "A 工站"
    assert data["reasons"] == [{"message": "连接目标失败 #x#", "count": 1, "example": "连接目标失败 0x01"}]
    assert {(row["status"], row["example"]) for row in data["job_reasons"]} == {
        ("FAIL", "校验失败：读到 0x1F"), ("CANCELLED", "操作员取消")}
    assert {row["status"] for row in data["by_status"]} == {"OK", "FAIL", "CANCELLED"}
    assert sum(point["records"] for point in data["trend"]["points"]) == 3
    assert sum(point["jobs_ok"] for point in data["trend"]["points"]) == 1
    empty = get(client, "/api/hub/stats/flash", range="24h", product="NOPE")["summary"]
    assert (empty["records"], empty["rate"], empty["avg_queue_ms"], empty["active"]) == (0, None, 0.0, 0)
    assert client.get("/api/hub/stats/flash", params={"range": "week"}).status_code == 422


# ---------- 测试项与 SPC ----------


def _seed_measurements(db: Any) -> None:
    """12 台合格品（电压 / 电流 / 外观三项）+ 3 台不合格（按键检测失败，后面的项没执行）。"""
    for index, value in enumerate(VOLTAGE):
        seed_report(db, f"RPT-P{index}", f"SN-{index:03d}", finished_at=ago(minutes=40 - index), items=[
            measure("电压检测", value, duration_ms=120),
            measure("电流检测", 0.5 + index * 0.01, "gte", 0.2, sequence=2, attempts=2 if index == 0 else 1),
            item("外观检查", sequence=3, details=[assertion("OK", "equals", "OK")]),
        ])
    for index in range(3):
        seed_report(db, f"RPT-F{index}", f"SN-1{index:03d}", "FAIL", finished_at=ago(minutes=12 - index), items=[
            measure("电压检测", 5.0, duration_ms=120),
            item("按键检测", "FAIL", sequence=2, message=f"按键无响应：键 {3 if index < 2 else 7}",
                 details=[assertion(0, "equals", 1, passed=False)]),
            item("功能检测", "FAIL", sequence=3, skipped=True, message="前序失败，未执行"),
        ])
    # 单步调试与回收站里的报告不计入
    seed_report(db, "RPT-DBG", "SN-DBG", "PASS", debug=True, items=[measure("电压检测", 9.9)])
    seed_report(db, "RPT-DEL", "SN-DEL", "FAIL", deleted=True, items=[item("按键检测", "FAIL")])


def test_items_ranking_pass_rate_retry_and_spc(hub):
    """测试项排行：按失败数倒序；通过率 / 重试率 / 平均耗时；带规格限的数值断言给出 Cp / Cpk。"""
    db, _app, client, _headers = hub
    _seed_measurements(db)

    data = get(client, "/api/hub/stats/items", range="24h")
    rows = {row["item"]: row for row in data["items"]}
    assert [row["item"] for row in data["items"][:2]] == ["按键检测", "电压检测"], "失败多的排前面，其次按执行次数"
    key = rows["按键检测"]
    assert (key["tests"], key["pass"], key["fail"], key["pass_rate"], key["measure"], key["cp"]) == (3, 0, 3, 0.0, "", None)
    assert key["messages"] == [{"message": "按键无响应：键 #", "count": 3, "example": "按键无响应：键 3"}]
    voltage = rows["电压检测"]
    # 样本是所有通过了的电压检测：12 台合格品 + 3 台在别的项上不合格的产品（测量值本身有效）
    sigma = statistics.stdev(VOLTAGE + [5.0] * 3)
    assert (voltage["tests"], voltage["pass_rate"], voltage["measure"], voltage["mean"]) == (15, 100.0, "4.9 ~ 5.1", 5.0)
    assert (voltage["avg_duration_ms"], voltage["total_ms"]) == (120, 1800)
    assert (voltage["cp"], voltage["cpk"]) == (round(0.2 / (6 * sigma), 2), round(0.1 / (3 * sigma), 2))
    current = rows["电流检测"]
    assert (current["retries"], current["retry_rate"], current["measure"]) == (1, 8.3, "≥ 0.2")
    currents = [0.5 + index * 0.01 for index in range(12)]
    # 单边规格没有 Cp，但能算 Cpk
    assert (current["cp"], current["cpk"]) == (
        None, round((statistics.mean(currents) - 0.2) / (3 * statistics.stdev(currents)), 2))
    assert (rows["外观检查"]["measure"], rows["外观检查"]["mean"], rows["外观检查"]["cp"]) == ("", None, None)
    skipped = rows["功能检测"]
    assert (skipped["tests"], skipped["skipped"], skipped["pass_rate"], skipped["fail"]) == (0, 3, None, 0)
    assert "调试" not in rows and len(data["items"]) == 5
    assert (data["summary"]["tests"], data["summary"]["pass"], data["summary"]["fail"], data["summary"]["skipped"]) == (
        42, 39, 3, 3)
    assert (data["summary"]["items"], data["summary"]["spc_items"]) == (5, 2)
    assert len(data["trend"]["points"]) == 24 and data["trend"]["granularity"] == "hour"

    filtered = get(client, "/api/hub/stats/items", range="24h", station="ST-Z")
    assert filtered["items"] == [] and filtered["summary"]["items"] == 0


def test_item_detail_series_trend_and_failures(hub):
    """单个测试项的明细：每条数值断言一个序列（带规格限与样本点）、按桶的均值趋势与 ±3σ 带、失败分布。"""
    db, _app, client, _headers = hub
    _seed_measurements(db)
    # 流程后来把规格收紧了：同一测试项下规格不同的断言是两条序列
    for index in range(4):
        seed_report(db, f"RPT-T{index}", f"SN-2{index:03d}", "PASS", finished_at=ago(minutes=3),
                    items=[measure("电压检测", 5.0, "between", (4.95, 5.05), duration_ms=120)])

    data = get(client, "/api/hub/stats/items", range="24h", item="电压检测")
    detail = data["item"]
    assert (detail["item"], detail["tests"], detail["fail"], detail["pass_rate"]) == ("电压检测", 19, 0, 100.0)
    series = {row["label"]: row for row in detail["series"]}
    loose, tight = series["4.9 ~ 5.1"], series["4.95 ~ 5.05"]
    # 宽规格的样本：12 台合格品 + 3 台在按键检测上不合格的产品（电压这一项是通过的，测量值照样有效）
    wide = VOLTAGE + [5.0] * 3
    assert (loose["lsl"], loose["usl"], loose["n"], loose["mean"]) == (4.9, 5.1, 15, 5.0)
    assert (loose["cp"], loose["cpk"], loose["min"], loose["max"]) == (
        round(0.2 / (6 * statistics.stdev(wide)), 2), round(0.1 / (3 * statistics.stdev(wide)), 2), 4.95, 5.05)
    assert len(loose["samples"]) == 15 and loose["samples"][0]["value"] == VOLTAGE[0], "样本按时间正序"
    assert (tight["n"], tight["sigma"], tight["cp"], tight["cpk"]) == (4, 0.0, None, None), "测量值完全一样时不算能力指数"
    assert len(detail["points"]) == 24
    # 最近 4 条用的是收紧后的规格：规格线按最新的画；样本落在哪个桶取决于当前时刻，这里只核对合计、取值范围与带宽
    assert all((point["lsl"], point["usl"]) == (4.95, 5.05) for point in detail["points"])
    loaded = [point for point in detail["points"] if point["n"]]
    assert sum(point["n"] for point in loaded) == 19
    assert sum(point["n"] * point["mean"] for point in loaded) == pytest.approx(sum(wide) + 20, abs=0.1)
    # 一个桶里可能只有一个测量值：均值一定落在实测最小 / 最大值之间，且夹在上下控制线之间
    assert all(4.95 <= point["mean"] <= 5.05 for point in loaded)
    assert all(point["lower"] <= point["mean"] <= point["upper"] for point in loaded)
    assert detail["fail_products"] == [] and detail["fail_stations"] == []

    failed = get(client, "/api/hub/stats/items", range="24h", item="按键检测")["item"]
    assert failed["series"] == [] and failed["cp"] is None
    assert failed["fail_products"] == [{"product_model": "PROD-1", "count": 3}]
    assert failed["fail_stations"] == [{"station_code": "ST-A", "count": 3}]
    assert failed["messages"][0]["count"] == 3

    assert client.get("/api/hub/stats/items", params={"item": "不存在的测试项"}).status_code == 404


def test_item_samples_are_thinned_to_the_point_limit():
    """样本点很多时等距抽稀到上限以内（首尾都留着）；样本少时一个不丢。"""
    samples = [{"at": f"2026-12-12T{index // 3600:02d}:{index // 60 % 60:02d}:{index % 60:02d}Z", "value": 5.0}
               for index in range(5000)]
    series = {"label": "4.9 ~ 5.1", "lsl": 4.9, "usl": 5.1, "nominal": None, "n": 5000, "sum": 25000.0,
              "sumsq": 125000.0, "min": 5.0, "max": 5.0, "samples": samples}
    thinned = _series_view(series, with_samples=True)["samples"]
    assert len(thinned) <= POINT_LIMIT and thinned[0] is samples[0] and thinned[-1] is samples[-1]
    assert "samples" not in _series_view(series, with_samples=False)
    assert len(_series_view({**series, "samples": samples[:30]}, with_samples=True)["samples"]) == 30


# ---------- 工站效率 ----------


def test_station_efficiency_combines_activity_with_output(hub):
    """工站效率：心跳累计的在线 / 有活时长 + 正式报告的测试量；利用率与节拍由这两者相除。"""
    db, _app, client, _headers = hub
    seed_activity(db, "ST-A", online_s=3600, busy_s=1800, testing_s=900, aging_s=600)
    seed_activity(db, "ST-B", online_s=600)
    seed_report(db, "RPT-S1", "SN-S1", "PASS", finished_at=ago(minutes=10), duration_ms=20000)
    seed_report(db, "RPT-S2", "SN-S1", "PASS", finished_at=ago(minutes=5), duration_ms=20000)
    seed_report(db, "RPT-S3", "SN-S2", "FAIL", finished_at=ago(minutes=4), duration_ms=20000)
    seed_report(db, "RPT-S4", "SN-S3", "PASS", station="ST-C", finished_at=ago(minutes=3), duration_ms=20000)

    data = get(client, "/api/hub/stats/stations", range="24h")
    assert data["activity_supported"] is True
    assert data["summary"] == {
        "stations": 3, "with_activity": True, "online_hours": 1.17, "busy_hours": 0.5, "utilization": 42.9,
        "testing_hours": 0.25, "debug_hours": 0.0, "aging_hours": 0.17, "flash_hours": 0.0, "idle_hours": 0.67,
        "tests": 4, "units": 3, "yield": 75.0, "fpy": 66.7, "avg_cycle_s": 600,
    }
    rows = {row["station_code"]: row for row in data["stations"]}
    first = rows["ST-A"]
    assert (first["name"], first["station_code"], first["site"]) == ("A 工站", "ST-A", "")
    assert (first["online_s"], first["busy_s"], first["utilization"], first["idle_s"]) == (3600, 1800, 50.0, 1800)
    assert (first["testing_s"], first["debug_s"], first["aging_s"], first["flash_s"]) == (900, 0, 600, 0)
    assert (first["tests"], first["passed"], first["failed"], first["units"], first["yield"], first["fpy"]) == (
        3, 2, 1, 2, 66.7, 50.0)
    assert (first["run_time_s"], first["avg_duration_ms"], first["cycle_s"]) == (60, 20000, 900)
    assert (rows["ST-B"]["tests"], rows["ST-B"]["utilization"], rows["ST-B"]["cycle_s"]) == (0, 0.0, None)
    # 有测试记录但从没收到心跳的工站：活动时长是空（没有数据），不是 0
    assert (rows["ST-C"]["online_s"], rows["ST-C"]["utilization"], rows["ST-C"]["tests"], rows["ST-C"]["name"]) == (
        None, None, 1, "ST-C")
    assert data["distribution"]["granularity"] == "hour" and len(data["distribution"]["points"]) == 24
    loaded = [point for point in data["distribution"]["points"] if point["online_s"]]
    assert len(loaded) == 1 and (loaded[0]["online_s"], loaded[0]["busy_s"], loaded[0]["utilization"]) == (4200, 1800, 42.9)

    only = get(client, "/api/hub/stats/stations", range="24h", station="ST-C")
    assert [row["station_code"] for row in only["stations"]] == ["ST-C"] and only["summary"]["utilization"] is None
    assert get(client, "/api/hub/stats/stations", range="24h", product="NOPE")["summary"]["tests"] == 0
    week = get(client, "/api/hub/stats/stations", range="7d")
    assert week["distribution"]["granularity"] == "day" and len(week["distribution"]["points"]) == 7


def test_station_efficiency_without_heartbeats_is_empty_not_zero(hub):
    """终端还没升级到会发心跳：活动时长各项为空，页面据此显示“暂无活动数据”而不是“利用率 0%”。"""
    db, _app, client, _headers = hub
    seed_report(db, "RPT-N1", "SN-N1")
    data = get(client, "/api/hub/stats/stations", range="24h")
    assert data["summary"]["with_activity"] is False and data["summary"]["utilization"] is None
    [row] = data["stations"]
    assert (row["station_code"], row["tests"], row["online_s"], row["busy_s"], row["cycle_s"]) == ("ST-A", 1, None, None, None)
    assert data["distribution"]["points"][0]["online_s"] == 0


# ---------- 操作日志 ----------


def test_audit_stats_merge_terminal_and_console_logs(hub):
    """操作日志：终端上报的与控制台上的合在一起统计；失败（被拒绝 / 没成功）的单独排行；关键字按字面匹配。"""
    db, _app, client, headers = hub

    def log(local_id: int, created_at: str, action: str, *, username: str = "operator1", target: str = "",
            success: bool = True, status_code: int = 200) -> dict:
        return {"id": local_id, "created_at": created_at, "username": username, "role": "operator", "action": action,
                "target": target, "success": success, "status_code": status_code, "ip": "127.0.0.1"}

    response = client.post("/api/v1/ingest/audit", headers=headers, json={"station": "ST-A", "records": [
        log(1, ago(minutes=30), "开始测试", target="SN-001", status_code=201),
        log(2, ago(minutes=20), "保存流程", target="整机测试", success=False, status_code=403),
        log(3, ago(minutes=15), "开始测试", username="engineer", target="SN-002", status_code=201),
        log(4, ago(minutes=10), "删除报告", target="RPT_50%"),
        # 区间外的
        log(5, ago(hours=30), "开始测试", target="SN-OLD", status_code=201),
    ]})
    assert response.status_code == 200, response.text
    record(db, None, "发布流程", "整机测试", detail={"version": 2, "by": "admin"})

    # 控制台这边有两条：夹具里建终端时中间件记的“创建终端”（admin），和上面种的“发布流程”（system）。
    # 登录成功的记录默认不计
    data = get(client, "/api/hub/stats/audit", range="24h")
    assert data["summary"] == {"events": 6, "failed": 1, "users": 4, "actions": 5, "stations": 1}
    assert [(row["action"], row["count"], row["failed"]) for row in data["by_action"]] == [
        ("开始测试", 2, 0), ("保存流程", 1, 1), ("创建终端", 1, 0), ("删除报告", 1, 0), ("发布流程", 1, 0)]
    assert [(row["username"], row["count"], row["failed"]) for row in data["by_user"]] == [
        ("operator1", 3, 1), ("admin", 1, 0), ("engineer", 1, 0), ("system", 1, 0)]
    assert data["by_station"] == [{"station_code": "ST-A", "count": 4, "failed": 1}]
    assert data["failures"] == [{"action": "保存流程", "username": "operator1", "count": 1, "example": "整机测试"}]
    assert [event["action"] for event in data["events"]] == [
        "发布流程", "创建终端", "删除报告", "开始测试", "保存流程", "开始测试"]
    console, created, terminal = data["events"][0], data["events"][1], data["events"][2]
    assert (console["source"], console["site"], console["station_code"], console["detail"]) == (
        "console", "", "", {"version": "2", "by": "admin"})
    # 中间件记的日志带操作对象（终端编号）与操作人，不带请求体
    assert (created["source"], created["username"], created["target"], created["detail"]["station_code"]) == (
        "console", "admin", "A 工站，ST-A", "ST-A")
    assert (terminal["source"], terminal["station_code"], terminal["target"], terminal["ip"]) == (
        "terminal", "ST-A", "RPT_50%", "127.0.0.1")
    assert data["events"][4]["success"] is False and data["events"][4]["status_code"] == 403
    assert sum(point["total"] for point in data["trend"]["points"]) == 6
    assert (data["users"], data["actions"]) == (
        ["admin", "engineer", "operator1", "system"], ["保存流程", "创建终端", "删除报告", "发布流程", "开始测试"])

    assert [event["action"] for event in get(client, "/api/hub/stats/audit", range="24h", username="engineer")["events"]] == ["开始测试"]
    only_console = get(client, "/api/hub/stats/audit", range="24h", source="console")
    assert only_console["summary"] == {"events": 2, "failed": 0, "users": 2, "actions": 2, "stations": 0}
    assert only_console["by_station"] == [] and only_console["source"] == "console"
    # 登录成功默认不计入；勾选“包含登录”或按操作名筛选时才出现
    with_logins = get(client, "/api/hub/stats/audit", range="24h", source="console", logins=True)
    assert [(event["action"], event["username"]) for event in with_logins["events"]] == [
        ("发布流程", "system"), ("创建终端", "admin"), ("登录", "admin")]
    assert [event["action"] for event in get(client, "/api/hub/stats/audit", range="24h", action="登录")["events"]] == ["登录"]
    assert get(client, "/api/hub/stats/audit", range="24h", source="terminal")["summary"]["events"] == 4
    # 关键字里的 % 和 _ 是字面字符，不是通配符
    assert [event["target"] for event in get(client, "/api/hub/stats/audit", range="24h", q="%")["events"]] == ["RPT_50%"]
    assert get(client, "/api/hub/stats/audit", range="24h", q="SN-00")["summary"]["events"] == 2
    assert get(client, "/api/hub/stats/audit", range="24h", action="保存流程")["summary"]["failed"] == 1
    assert client.get("/api/hub/stats/audit", params={"source": "other"}).status_code == 422
    assert len(get(client, "/api/hub/stats/audit", range="24h", limit=2)["events"]) == 2


# ---------- SN 追溯 ----------


def test_sn_trace_timeline_and_details(hub):
    """SN 追溯：扫码、测试、烧录、老化、维修排成一条时间线；最想看的（最近一次失败的测试项）放在前面。"""
    db, _app, client, headers = hub
    seed_master(db)
    seed_flow(db)
    db.execute("INSERT OR REPLACE INTO repair_codes(code, name, category, sort, updated_at) VALUES ('E01', '按键不良', '结构', 1, ?)",
               (ago(minutes=0),))
    response = client.post("/api/v1/ingest/scan", headers=headers, json={"station": "ST-A", "batch_id": "scan-t", "events": [
        {"id": 1, "sn": "SN-T1", "product_model": "PROD-1", "flow_uid": "flow_1", "script_name": "整机测试",
         "username": "operator1", "can_start": 1, "reason": "ok", "created_at": ago(minutes=60)},
        {"id": 2, "sn": "SN-T1", "product_model": "PROD-1", "flow_uid": "flow_1", "script_name": "整机测试",
         "username": "operator1", "can_start": 0, "reason": "passed", "created_at": ago(minutes=5)},
    ]})
    assert response.status_code == 200, response.text
    at = ago(minutes=50)
    response = client.post("/api/v1/ingest/run", headers=headers, json={
        "run": {"id": "run_RPT-T1", "station": "ST-A", "sn": "SN-T1", "product_model": "PROD-1", "flow_uid": "flow_1",
                "flow_version": 1, "status": "FAIL", "operator": "tester", "started_at": at, "finished_at": at,
                "duration_ms": 1000, "script_snapshot": {"schema_version": 1, "name": "流程", "product_model": "PROD-1", "steps": []}},
        "items": [{"item_id": "i1", "item_name": "电压检测", "sequence": 1, "status": "PASS", "duration_ms": 100},
                  {"item_id": "i2", "item_name": "按键检测", "sequence": 2, "status": "FAIL", "duration_ms": 100,
                   "message": "按键无响应：键 3", "expected": "1", "actual": "0", "attempts": 1}],
        "controls": [], "flash_records": [],
        "report": {"report_no": "RPT-T1", "status": "FAIL", "summary": {"passed": 1, "failed": 1},
                   "report_json": {"report_no": "RPT-T1", "sn": "SN-T1", "status": "FAIL"}, "started_at": at,
                   "finished_at": at, "duration_ms": 1000, "mes_status": "PENDING"},
    })
    assert response.status_code == 200, response.text
    seed_report(db, "RPT-T2", "SN-T1", "PASS", finished_at=ago(minutes=8))
    response = client.post("/api/v1/ingest/flash", headers=headers, json={"station": "ST-A", "records": [
        flash_record(10, "SN-T1", finished_at=ago(minutes=55)),
    ]})
    assert response.status_code == 200, response.text
    response = client.post("/api/v1/ingest/flash", headers=headers, json=flash_job(
        3, "OK", sn="SN-T1", duration_ms=1000, started_at=ago(minutes=57), finished_at=ago(minutes=56)))
    assert response.status_code == 200, response.text
    aging_state(client, headers, 10, [channel(1, "SN-T1", "RUNNING", started_at=ago(minutes=45))])
    for number in range(1, 4):
        cycle(client, headers, number, 20 + number, sn="SN-T1", passes=number)
    aging_state(client, headers, 30, [channel(
        1, "SN-T1", "PASS", cycle_count=3, pass_count=3, started_at=ago(minutes=45), finished_at=ago(minutes=30), elapsed_s=900)])
    seed_repair(db, "SN-T1", created_at=ago(minutes=25), report_no="RPT-T1")

    data = client.get("/api/hub/sn/SN-T1")
    assert data.status_code == 200, data.text
    [site] = data.json()["sites"]
    assert (site["site"], site["product_model"], site["product_name"]) == ("", "PROD-1", "产品一")
    assert site["summary"] == {
        "tests": 2, "passed": 1, "failed": 1, "first_status": "FAIL", "last_status": "PASS", "first_pass": False,
        "rework": True, "fixed": True, "scans": 2, "scans_blocked": 1, "flash": 1, "flash_failed": 0,
        "aging_units": 1, "aging_failed": 0, "aging_cycles": 3, "repairs": 1, "repair_result": "FIXED", "debug_runs": 0,
    }
    assert [(row["report_no"], row["status"], row["flow_name"], row["station_name"]) for row in site["tests"]] == [
        ("RPT-T2", "PASS", "整机测试", "A 工站"), ("RPT-T1", "FAIL", "整机测试", "A 工站")]
    assert [(row["item_name"], row["message"]) for row in site["failed_items"]] == [("按键检测", "按键无响应：键 3")]
    assert (site["repairs"][0]["defect_name"], site["repairs"][0]["result"], site["repairs"][0]["station_name"]) == (
        "按键不良", "FIXED", "A 工站")
    assert (site["aging"]["units"][0]["status"], site["aging"]["units"][0]["job_name"], len(site["aging"]["recent"])) == (
        "PASS", "A1S 老化", 3)
    assert (site["aging"]["cycles"][0]["cycles"], site["flash"]["records"][0]["firmware_name"]) == (3, "main.bin")
    assert site["flash"]["jobs"][0]["status"] == "OK"
    times = [event["at"] for event in site["timeline"]]
    assert times == sorted(times, reverse=True)
    kinds = {(event["type"], event["status"], event["title"]) for event in site["timeline"]}
    assert {("scan", "FAIL", "扫码拦截"), ("scan", "PASS", "扫码放行"), ("test", "FAIL", "整机测试 v1"),
            ("test", "PASS", "整机测试 v1"), ("aging", "PASS", "老化 A1S 老化 3 轮"),
            ("repair", "FIXED", "维修登记 E01 按键不良")} <= kinds
    blocked = next(event for event in site["timeline"] if event["title"] == "扫码拦截")
    assert blocked["detail"] == "本流程已测试合格"
    assert {event["type"] for event in site["timeline"]} == {"scan", "test", "flash", "aging", "repair"}

    assert client.get("/api/hub/sn/SN-NOTHING").status_code == 404
    assert client.get("/api/hub/sn/%20%20").status_code == 422, "SN 只有空格等于没给"
    assert client.get("/api/hub/sn/" + "x" * 129).status_code == 422


# ---------- 云端：按站点合并 ----------


def test_cloud_stats_merge_sites_and_filter_by_site(tmp_path):
    """云端角色：各站点分别计算后合并，比率由合计重算；同名产品 / 工站 / 任务不跨站点并成一条；``site`` 可以只看一个站点。"""
    with make_cloud(tmp_path) as (client, ctx):
        # 还没有登记任何站点：各统计接口返回全 0，不报错（用 7d / 30d，和后面的 24h 错开结果缓存）
        for path in ("aging", "flash", "items", "stations", "audit"):
            body = client.get(f"/api/hub/stats/{path}", params={"range": "7d"})
            assert body.status_code == 200, (path, body.text)
        empty = client.get("/api/hub/stats/aging", params={"range": "30d"}).json()
        assert empty["summary"]["units"] == 0 and empty["by_job"] == [] and empty["trend"]["points"][0]["cycles"] == 0
        assert client.get("/api/hub/stats/items", params={"range": "30d"}).json()["items"] == []
        terminal_only = get(client, "/api/hub/stats/audit", range="today", source="terminal")
        assert terminal_only["summary"]["events"] == 0 and terminal_only["events"] == []
        assert terminal_only["trend"]["points"] and all(p["total"] == 0 for p in terminal_only["trend"]["points"])
        assert client.get("/api/hub/stats/stations", params={"range": "30d"}).json()["activity_supported"] is False
        assert client.get("/api/hub/sn/SN-1").status_code == 404

        tokens = {"huaibei": add_site(client, "huaibei", "淮北工厂"), "shenzhen": add_site(client, "shenzhen", "深圳工厂")}
        site_headers = {}
        for code, token in tokens.items():
            site_headers[code] = {"Authorization": f"Bearer {token}"}
            shaken = client.post("/api/v1/handshake", headers=site_headers[code], json={"device_id": f"hub_{code}_000001"})
            assert shaken.status_code == 200, shaken.text

        # 淮北：8 过 2 败；深圳：1 过 3 败。两边的良率是 80% 和 25%
        for index in range(8):
            seed_report(ctx.data_for("huaibei"), f"RPT-H{index}", f"SN-H{index}", finished_at=ago_in_day(minutes=30 - index),
                        items=[measure("电压检测", 5.0)])
        for index in range(2):
            seed_report(ctx.data_for("huaibei"), f"RPT-HF{index}", f"SN-HF{index}", "FAIL", finished_at=ago_in_day(minutes=5),
                        items=[measure("电压检测", 5.0), item("按键检测", "FAIL", sequence=2, message="按键无响应")])
        seed_report(ctx.data_for("shenzhen"), "RPT-S0", "SN-S0", finished_at=ago_in_day(minutes=20), items=[measure("电压检测", 5.05)])
        for index in range(3):
            seed_report(ctx.data_for("shenzhen"), f"RPT-SF{index}", f"SN-SF{index}", "FAIL", finished_at=ago_in_day(minutes=4),
                        items=[item("按键检测", "FAIL", message="按键无响应")])
        # 老化数据走真实的上行接口（站点接入账号）
        for code, sn, status in (("huaibei", "SN-HA", "PASS"), ("shenzhen", "SN-SA", "FAIL")):
            headers = site_headers[code]
            job = {**JOB, "id": f"aging_job_{code}", "name": f"{code} 老化"}
            # 与终端真实发送的顺序一致：启动（完整快照）→ 每轮（轻量快照）→ 结束（完整快照）
            batches = [
                {"station": "ST-A", "batch_id": f"{code}-1", "seq": 1, "job": job, "channels": [
                    channel(1, sn, "RUNNING", job_id=job["id"], started_at=ago_in_day(minutes=40))], "complete": True},
            ]
            for number in (1, 2):
                light = channel(1, sn, "RUNNING", job_id=job["id"], cycle_count=number)
                for key in ("started_at", "finished_at", "stats", "values"):
                    light.pop(key)
                batches.append({"station": "ST-A", "batch_id": f"{code}-c{number}", "seq": 10 + number, "job": job,
                                "channels": [light],
                                "cycles": [{"id": number, "job_id": job["id"], "channel_no": 1, "cycle_no": number, "sn": sn,
                                            "status": "PASS" if status == "PASS" or number == 1 else "FAIL",
                                            "started_at": ago_in_day(minutes=35 - number), "duration_ms": 1000,
                                            "message": "", "values": {}, "steps": None, "script_name": None,
                                            "script_version": None}]})
            batches.append({"station": "ST-A", "batch_id": f"{code}-2", "seq": 30, "job": job, "channels": [
                channel(1, sn, status, job_id=job["id"], cycle_count=2, pass_count=2 if status == "PASS" else 1,
                        fail_count=0 if status == "PASS" else 1, started_at=ago_in_day(minutes=40), finished_at=ago_in_day(minutes=20))],
                "complete": True})
            for payload in batches:
                response = client.post("/api/v1/ingest/aging", headers=headers, json=payload)
                assert response.status_code == 200, response.text
        record(ctx.identity, None, "发布流程", "整机测试")

        aging = client.get("/api/hub/stats/aging", params={"range": "24h"})
        assert aging.status_code == 200, aging.text
        aging = aging.json()
        assert (aging["summary"]["jobs"], aging["summary"]["units"], aging["summary"]["pass_rate"]) == (2, 2, 50.0)
        assert {(row["product_model"], row["site"]) for row in aging["by_product"]} == {("A1S", "huaibei"), ("A1S", "shenzhen")}
        assert {(row["job_id"], row["site"]) for row in aging["by_job"]} == {
            ("aging_job_huaibei", "huaibei"), ("aging_job_shenzhen", "shenzhen")}
        only = client.get("/api/hub/stats/aging", params={"site": "shenzhen"}).json()
        assert (only["site"], only["summary"]["jobs"], only["summary"]["units_fail"], only["by_product"][0]["site"]) == (
            "shenzhen", 1, 1, "shenzhen")
        assert client.get("/api/hub/stats/aging", params={"site": "nope"}).status_code == 404

        items = client.get("/api/hub/stats/items", params={"range": "24h"}).json()
        rows = {row["item"]: row for row in items["items"]}
        assert (rows["电压检测"]["tests"], rows["电压检测"]["pass_rate"]) == (11, 100.0)
        # 样本数是两个站点相加，规格限还是原来的那一个（不是 4.9 + 4.9）
        assert (rows["电压检测"]["measure"], rows["电压检测"]["mean"]) == ("4.9 ~ 5.1", round((10 * 5.0 + 5.05) / 11, 4))
        assert rows["按键检测"]["tests"] == 5 and rows["按键检测"]["fail"] == 5
        detail = client.get("/api/hub/stats/items", params={"item": "电压检测"}).json()["item"]
        assert (detail["series"][0]["lsl"], detail["series"][0]["usl"], detail["series"][0]["n"]) == (4.9, 5.1, 11)

        stations = client.get("/api/hub/stats/stations", params={"range": "24h"}).json()
        assert stations["activity_supported"] is False and stations["summary"]["utilization"] is None
        assert {(row["station_code"], row["site"], row["tests"]) for row in stations["stations"]} == {
            ("ST-A", "huaibei", 10), ("ST-A", "shenzhen", 4)}
        assert stations["summary"]["yield"] == 64.3, "9 过 5 败：由合计重算，不是 (80% + 25%) / 2 = 52.5"

        # 控制台操作日志：测试里种的一条，加上刚才在控制台上新增的两个站点（登录成功的记录默认不计）
        audit = client.get("/api/hub/stats/audit", params={"range": "24h"}).json()
        assert audit["summary"]["events"] == 3 and audit["events"][0]["source"] == "console"
        assert [event["action"] for event in audit["events"]] == ["发布流程", "新增站点", "新增站点"]

        trace = client.get("/api/hub/sn/SN-HA").json()
        assert [site["site"] for site in trace["sites"]] == ["huaibei"]
        assert trace["sites"][0]["summary"]["aging_cycles"] == 2

        metrics = client.get("/api/hub/stats/aging/metrics", params={"site": "shenzhen", "station": "ST-A", "job": "aging_job_shenzhen"})
        assert metrics.status_code == 200 and metrics.json()["site"] == "shenzhen"
        assert client.get("/api/hub/stats/aging/metrics", params={"site": "nope", "station": "ST-A", "job": "x"}).status_code == 404


# ---------- 整机时长统计 ----------


def test_sn_duration_counts_fully_completed_runs(hub):
    db, _app, client, _headers = hub
    seed_flow(db, "flow_1", "A1S 功能测试")
    seed_flow(db, "flow_2", "丝杆补偿")

    a1 = ago(minutes=40)
    a2 = ago(minutes=30)
    a3 = ago(minutes=20)
    a4 = ago(minutes=10)
    # 4 次有效：SN1 两轮 60s / 90s；SN2 一轮 120s（含失败项但全部项都测了）；SN3 一轮 60s（含被屏蔽项）
    seed_report(db, "RPT-D1", "SN-D1", finished_at=a1, flow="flow_1", duration_ms=60000,
                items=[item("A", duration_ms=20000), item("B", sequence=2, duration_ms=20000)])
    seed_report(db, "RPT-D2", "SN-D1", finished_at=a2, flow="flow_1", duration_ms=90000,
                items=[item("A"), item("B", sequence=2)])
    seed_report(db, "RPT-D3", "SN-D2", "FAIL", finished_at=a3, flow="flow_1", duration_ms=120000,
                items=[item("A"), item("B", "FAIL", sequence=2, message="超差")])
    seed_report(db, "RPT-D4", "SN-D3", finished_at=a4, flow="flow_2", duration_ms=60000,
                items=[item("A"), item("屏蔽项", "PENDING", sequence=2, skipped=True, message="已屏蔽（流程设置）")])

    # 不计入：有未执行项、人为终止（error 非空）、残留 PENDING 项、全部屏蔽、时长为 0、调试运行、回收站报告
    seed_report(db, "RPT-D5", "SN-BAD1", "FAIL", finished_at=a4, duration_ms=30000,
                items=[item("A", "FAIL", message="坏"), item("B", "FAIL", sequence=2, message="前序测试失败，本项未执行")])
    seed_report(db, "RPT-D6", "SN-BAD2", "FAIL", finished_at=a4, duration_ms=30000, error="操作员终止了测试",
                items=[item("A", "FAIL", message="操作员终止测试"), item("B", "FAIL", sequence=2, message="操作员终止测试")])
    seed_report(db, "RPT-D7", "SN-BAD3", "FAIL", finished_at=a4, duration_ms=30000,
                items=[item("A", "FAIL", message="x"), item("B", "PENDING", sequence=2)])
    seed_report(db, "RPT-D8", "SN-BAD4", "FAIL", finished_at=a4, duration_ms=60000,
                items=[item("A", "PENDING", skipped=True), item("B", "PENDING", sequence=2, skipped=True)])
    seed_report(db, "RPT-D9", "SN-BAD5", finished_at=a4, duration_ms=0, items=[item("A")])
    seed_report(db, "RPT-D10", "SN-BAD6", finished_at=a4, debug=True, duration_ms=50000, items=[item("A")])
    seed_report(db, "RPT-D11", "SN-D1", finished_at=a4, deleted=True, duration_ms=999999, items=[item("A")])

    data = get(client, "/api/hub/stats/sn-duration", range="24h")
    s = data["summary"]
    assert (s["runs"], s["sns"], s["flows"], s["pass"], s["pass_rate"]) == (4, 3, 2, 3, 75.0)
    assert (s["avg_ms"], s["min_ms"], s["max_ms"], s["p50_ms"]) == (82500, 60000, 120000, 75000)
    assert s["min_ms"] <= s["p50_ms"] <= s["p90_ms"] <= s["max_ms"]
    assert sum(row["count"] for row in data["histogram"]) == 4

    by_sn = {(row["sn"], row["flow_uid"]): row for row in data["sns"]}
    assert set(by_sn) == {("SN-D1", "flow_1"), ("SN-D2", "flow_1"), ("SN-D3", "flow_2")}
    r1 = by_sn[("SN-D1", "flow_1")]
    assert (r1["runs"], r1["avg_ms"], r1["min_ms"], r1["max_ms"], r1["last_ms"]) == (2, 75000, 60000, 90000, 90000)
    assert r1["last_report_no"] == "RPT-D2" and r1["last_finished_at"] == a2
    assert by_sn[("SN-D2", "flow_1")]["pass_rate"] == 0.0 and by_sn[("SN-D2", "flow_1")]["pass"] == 0
    assert {opt["flow_uid"]: opt["flow_name"] for opt in data["flow_options"]} == {
        "flow_1": "A1S 功能测试", "flow_2": "丝杆补偿",
    }

    only_second = get(client, "/api/hub/stats/sn-duration", range="24h", flow_uid="flow_2")
    assert only_second["summary"]["runs"] == 1 and only_second["summary"]["flows"] == 1
    assert {opt["flow_uid"] for opt in only_second["flow_options"]} == {"flow_1", "flow_2"}

    empty = get(client, "/api/hub/stats/sn-duration", range="24h", product="NOPE")
    assert empty["summary"]["runs"] == 0 and empty["summary"]["avg_ms"] is None
    assert empty["sns"] == [] and empty["histogram"] == []
    assert client.get("/api/hub/stats/sn-duration", params={"range": "week"}).status_code == 422


def test_sn_duration_cloud_merge_by_site(tmp_path):
    with make_cloud(tmp_path) as (client, ctx):
        assert add_site(client, "site_a", "甲厂") and add_site(client, "site_b", "乙厂")
        db_a, db_b = ctx.data_for("site_a"), ctx.data_for("site_b")
        seed_flow(db_a, "flow_1", "功能测试")
        seed_flow(db_b, "flow_1", "功能测试")
        for index in range(2):
            seed_report(db_a, f"RPT-A{index}", f"SN-A{index}", duration_ms=60000, items=[item("A")])
        seed_report(db_b, "RPT-B0", "SN-B0", duration_ms=120000, items=[item("A")])

        body = get(client, "/api/hub/stats/sn-duration", range="24h")
        assert body["summary"]["runs"] == 3 and body["summary"]["avg_ms"] == 80000
        assert body["summary"]["sns"] == 3 and body["summary"]["flows"] == 1
        one_site = get(client, "/api/hub/stats/sn-duration", range="24h", site="site_b")
        assert one_site["summary"]["runs"] == 1 and one_site["summary"]["avg_ms"] == 120000
        assert one_site["site"] == "site_b"
