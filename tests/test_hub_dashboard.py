"""Hub 看板：指标口径（良率 / 一次通过率 / 产出 / 返修 / 维修 / 各数据类概况）、跨站点合并、缓存与设置权限。

数据直接写进站点库（上传链路另有测试），核对的是算法：一次测试 = 一份正式报告、首测 / 复测怎么分、
比率由合并后的计数重算、没有数据时比率是空而不是 0%。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import login, make_hub
from hub_stats_helpers import (
    add_site,
    ago,
    ago_in_day,
    item,
    make_cloud,
    measure,
    seed_activity,
    seed_aging,
    seed_flash,
    seed_flash_job,
    seed_flow,
    seed_master,
    seed_repair,
    seed_report,
    seed_scan,
)
from testsystem.hub import dashboard as dashboard_module
from testsystem.hub.dashboard_parts import ABORTED_ERROR
from testsystem.hub.stats_common import note_data_changed


@pytest.fixture()
def hub(tmp_path):
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        yield db, client


def get(client: TestClient, **params: str) -> dict:
    response = client.get("/api/hub/dashboard", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def seed_line(db, *, station: str = "ST-A", product: str = "PROD-1", suffix: str = "") -> None:
    """一条产线一个班次的数据：合格、复测合格、复测仍不合格、别的产品 / 流程、人为终止、执行异常。

    时间顺序（分钟前）：50 首测不合格 → 45 复测合格 … 20 最后一台。
    """
    seed_report(db, f"RPT{suffix}-01", f"SN{suffix}-001", "PASS", operator="alice", finished_at=ago(minutes=55),
                station=station, product=product, mes_status="SUCCESS", mes_attempts=1)
    seed_report(db, f"RPT{suffix}-02", f"SN{suffix}-002", "FAIL", operator="alice", finished_at=ago(minutes=50),
                station=station, product=product,
                items=[item("电压检测", "FAIL", message="电压偏低：实测 4.2 V")])
    seed_report(db, f"RPT{suffix}-03", f"SN{suffix}-002", "PASS", operator="alice", finished_at=ago(minutes=45),
                station=station, product=product, mes_status="FAILED", mes_attempts=2, items=[measure("电压检测", 5.0)])
    seed_report(db, f"RPT{suffix}-04", f"SN{suffix}-003", "FAIL", operator="bob", finished_at=ago(minutes=40),
                station=station, product=product, items=[item("按键检测", "FAIL", message="按键无响应")])
    seed_report(db, f"RPT{suffix}-05", f"SN{suffix}-003", "FAIL", operator="bob", finished_at=ago(minutes=35),
                station=station, product=product, items=[
                    item("按键检测", "FAIL", message="按键无响应"),
                    item("功能检测", "FAIL", sequence=2, skipped=True, message="未执行（前序失败）"),
                ])
    seed_report(db, f"RPT{suffix}-07", f"SN{suffix}-005", "FAIL", operator="bob", finished_at=ago(minutes=25),
                station=station, product=product, error=ABORTED_ERROR,
                items=[item("电压检测", "FAIL", skipped=True, message="未执行")])
    seed_report(db, f"RPT{suffix}-08", f"SN{suffix}-006", "FAIL", operator="bob", finished_at=ago(minutes=20),
                station=station, product=product, error="串口打开失败",
                items=[item("电流检测", "FAIL", message="通讯超时")])


def seed_extras(db) -> None:
    """各数据类各来一点：主数据、另一个工站 / 产品 / 流程、扫码、烧录、老化、维修、调试、回收站、上一周期。"""
    seed_master(db)
    db.execute(
        "INSERT OR REPLACE INTO stations(code, name, line, station_type, enabled, revision, updated_at) "
        "VALUES ('ST-Z', 'Z 工站', '二线', '', 1, 1, ?)",
        (ago_in_day(minutes=0),),
    )
    db.execute(
        "INSERT OR REPLACE INTO products(code, name, spec, description, enabled, revision, updated_at) "
        "VALUES ('PROD-2', '产品二', '', '', 1, 1, ?)",
        (ago_in_day(minutes=0),),
    )
    seed_flow(db, "flow_1", "整机测试")
    seed_flow(db, "flow_2", "老化后测试")
    for code, name in (("E01", "按键不良"), ("E02", "主板不良")):
        db.execute("INSERT OR REPLACE INTO repair_codes(code, name, category, sort, updated_at) VALUES (?, ?, '', 1, ?)",
                   (code, name, ago_in_day(minutes=0)))
    seed_line(db)
    # RPT-06 参与 latest 按时间新旧排序断言（range=24h），与 seed_line 一致用 ago，避免日切时 ago_in_day 前移打乱次序
    seed_report(db, "RPT-06", "SN-004", "PASS", operator="bob", finished_at=ago(minutes=30), station="ST-B",
                product="PROD-2", flow="flow_2", items=[measure("电压检测", 5.05)])
    for number in range(2):
        seed_report(db, f"RPT-P{number}", f"SN-P{number}", "PASS", finished_at=ago_in_day(hours=30))
    seed_report(db, "RPT-DBG", "SN-DBG", "PASS", operator="bob", debug=True, finished_at=ago_in_day(minutes=10), duration_ms=5000)
    seed_report(db, "RPT-DEL", "SN-DEL", "FAIL", finished_at=ago_in_day(minutes=8), deleted=True)
    for number in range(3):
        seed_scan(db, f"SN-S{number}", created_at=ago_in_day(minutes=60 - number))
    seed_scan(db, "SN-001", allowed=False, reason="passed", created_at=ago_in_day(minutes=1))
    for number in range(2):
        seed_flash(db, f"SN-F{number}", duration_ms=1000)
    seed_flash(db, "SN-F9", ok=False, duration_ms=2000, message="校验失败", firmware="boot.bin", version="2.0.0")
    seed_flash_job(db, "SN-J1", "OK", created_at=ago_in_day(minutes=40), started_at=ago_in_day(minutes=39), finished_at=ago_in_day(minutes=38),
                   duration_ms=60000)
    seed_flash_job(db, "SN-J2", "FAIL", created_at=ago_in_day(minutes=37), started_at=ago_in_day(minutes=36), finished_at=ago_in_day(minutes=35),
                   duration_ms=30000)
    seed_flash_job(db, "SN-J3", "RUNNING", created_at=ago_in_day(minutes=2))
    seed_aging(db, "SN-A1", "PASS", started_at=ago_in_day(minutes=60), finished_at=ago_in_day(minutes=20), passes=3, channel_no=1)
    seed_aging(db, "SN-A2", "FAIL", started_at=ago_in_day(minutes=60), finished_at=ago_in_day(minutes=20), passes=1, fails=1, channel_no=2)
    seed_aging(db, "SN-A3", "RUNNING", started_at=ago_in_day(minutes=30), passes=2, channel_no=3)
    seed_repair(db, "SN-003", created_at=ago_in_day(minutes=33), defect_code="E01", result="FIXED", minutes=30, report_no="RPT-04")
    seed_repair(db, "SN-006", created_at=ago_in_day(minutes=18), defect_code="E02", result="SCRAP", minutes=45, report_no="RPT-08")
    seed_repair(db, "SN-005", created_at=ago_in_day(minutes=24), defect_code="E01", result="", minutes=10, report_no="RPT-07")


def test_dashboard_kpis_follow_the_definitions(hub):
    """良率 = 通过 / 总次数；一次通过率 = 首测即合格的台数 / 已测台数；产出 = 首测台数；上一周期单独算。"""
    db, client = hub
    seed_extras(db)
    data = get(client, range="24h")
    assert (data["range"], data["product"], data["station"], data["site"]) == ("24h", "", "", "")
    assert data["period"]["since"] < data["period"]["until"] and data["offset_minutes"] == 480
    assert data["kpis"] == {
        "tests": 8, "passed": 3, "failed": 5, "retests": 2, "units": 6, "yield": 37.5, "fpy": 33.3,
        "avg_duration_ms": 1000, "uph": 6, "daily_target": None, "achievement": None, "aborted": 1, "abnormal": 1,
    }
    assert data["previous"] == {"tests": 2, "yield": 100.0, "fpy": 100.0, "units": 2}
    assert len(data["trend"]["points"]) == 24 and data["trend"]["granularity"] == "hour"
    assert sum(point["tests"] for point in data["trend"]["points"]) == 8
    assert sum(point["units"] for point in data["trend"]["points"]) == 6


def test_dashboard_breakdowns_by_station_product_operator_flow(hub):
    """按工站 / 产品 / 操作员 / 流程的明细；主数据里有、区间内没产出的工站也列出来（显示 0）。"""
    db, client = hub
    seed_extras(db)
    seed_activity(db, "ST-A", online_s=3600, busy_s=1800, testing_s=1200)
    data = get(client, range="24h")
    stations = {row["station_code"]: row for row in data["by_station"]}
    assert [row["station_code"] for row in data["by_station"]] == ["ST-A", "ST-B", "ST-Z"]
    first = stations["ST-A"]
    assert (first["name"], first["line"], first["tests"], first["passed"], first["failed"], first["retests"]) == (
        "A 工站", "一线", 7, 2, 5, 2)
    assert (first["units"], first["yield"], first["fpy"], first["avg_duration_ms"], first["run_time_s"]) == (
        5, 28.6, 20.0, 1000, 7)
    # 工站活动时长（心跳累计）：只有 ST-A 有数据，其余是空而不是 0
    assert (first["online_s"], first["busy_s"], first["utilization"], first["testing_s"], first["online_hours"]) == (
        3600, 1800, 50.0, 1200, 1.0)
    assert (stations["ST-B"]["name"], stations["ST-B"]["units"], stations["ST-B"]["yield"]) == ("ST-B", 1, 100.0)
    assert (stations["ST-B"]["online_s"], stations["ST-B"]["utilization"]) == (None, None)
    idle = stations["ST-Z"]
    assert (idle["name"], idle["tests"], idle["units"], idle["yield"], idle["fpy"], idle["run_time_s"]) == (
        "Z 工站", 0, 0, None, None, 0)
    assert [(row["product_model"], row["name"], row["units"], row["tests"]) for row in data["by_product"]] == [
        ("PROD-1", "产品一", 5, 7), ("PROD-2", "产品二", 1, 1)]
    assert [(row["operator"], row["tests"], row["passed"], row["units"], row["debug_runs"]) for row in data["by_operator"]] == [
        ("bob", 5, 1, 4, 1), ("alice", 3, 2, 2, 0)]
    # 流程行同时有稳定的 uid 与名称：流程改名后各行仍然是不同的流程
    assert [(row["flow_uid"], row["name"], row["tests"], row["units"]) for row in data["by_flow"]] == [
        ("flow_1", "整机测试", 7, 5), ("flow_2", "老化后测试", 1, 1)]
    # 实时结果不受统计区间限制：最近的一份在前
    assert [row["report_no"] for row in data["latest"]] == [
        "RPT-08", "RPT-07", "RPT-06", "RPT-05", "RPT-04", "RPT-03", "RPT-02", "RPT-01", "RPT-P1", "RPT-P0"]
    assert all(row["site"] == "" for row in data["latest"])


def test_dashboard_fail_ranking_repairs_and_other_data(hub):
    """失效项排行（只数自己失败的项）、返修（自动）与维修（登记）、MES / 扫码 / 调试 / 烧录 / 老化 / 按小时。"""
    db, client = hub
    seed_extras(db)
    data = get(client, range="24h")
    assert data["fail_ranking"] == [
        {"name": "按键检测", "count": 2, "products": ["PROD-1"]},
        {"name": "电压检测", "count": 1, "products": ["PROD-1"]},
        {"name": "电流检测", "count": 1, "products": ["PROD-1"]},
    ]
    assert data["repairs"] == {
        "auto": {"rework": 4, "fixed": 1, "unfixed": 3, "fix_rate": 25.0},
        "manual": {
            "total": 3, "fixed": 1, "scrap": 1, "pending": 1, "fix_rate": 33.3, "avg_minutes": 28,
            "defects": [{"code": "E01", "name": "按键不良", "count": 2}, {"code": "E02", "name": "主板不良", "count": 1}],
        },
    }
    assert (data["aborted"], data["abnormal"]) == (1, 1)
    assert data["mes"] == {
        "reports": 8, "success": 1, "failed": 1, "pending": 6, "rate": 50.0, "used": True, "retries": 1, "attempts": 3,
        # 合格了却还没传成功：RPT-03（上传失败）与 RPT-06（还没传）
        "pass_not_uploaded": 2,
        "by_station": [{"station_code": "ST-A", "reports": 7, "success": 1, "failed": 1, "retries": 1,
                        "pass_not_uploaded": 1, "rate": 50.0},
                       {"station_code": "ST-B", "reports": 1, "success": 0, "failed": 0, "retries": 0,
                        "pass_not_uploaded": 1, "rate": None}],
    }
    assert data["scans"]["total"] == 4 and data["scans"]["allowed"] == 3 and data["scans"]["blocked"] == 1
    assert data["scans"]["block_rate"] == 25.0
    assert data["scans"]["reasons"] == [
        {"reason": "ok", "label": "放行", "count": 3}, {"reason": "passed", "label": "本流程已测试合格", "count": 1}]
    assert (data["debug"]["runs"], data["debug"]["total_ms"], data["debug"]["avg_duration_ms"]) == (1, 5000, 5000)
    assert (data["debug"]["by_operator"][0]["key"], data["debug"]["by_flow"][0]["key"]) == ("bob", "flow_1")
    assert (data["debug"]["by_flow"][0]["name"], data["debug"]["by_flow"][0]["avg_duration_ms"]) == ("整机测试", 5000)
    assert data["flash"] == {
        "total": 3, "ok": 2, "fail": 1, "rate": 66.7, "avg_duration_ms": 1333,
        "jobs": 2, "jobs_ok": 1, "jobs_fail": 1, "jobs_cancelled": 0, "jobs_active": 1, "avg_job_duration_ms": 45000,
    }
    assert data["aging"] == {
        "cycles": 7, "cycles_pass": 6, "cycles_fail": 1, "cycle_rate": 85.7,
        "units": 2, "units_pass": 1, "units_fail": 1, "units_stopped": 0, "pass_rate": 50.0, "hours": 0,
        "running_jobs": 1, "running_channels": 1, "running_units": 1,
    }
    assert len(data["hourly"]) == 24 and data["hourly"][0]["hour"] == 0
    assert sum(row["tests"] for row in data["hourly"]) == 8 and sum(row["units"] for row in data["hourly"]) == 6


def test_dashboard_is_empty_not_zero_on_a_fresh_server(hub):
    """新服务器上什么都没有：计数是 0，比率是空（“还没有数据”不等于“全部不合格”）。"""
    _db, client = hub
    data = get(client)
    assert (data["range"], data["kpis"]["tests"], data["kpis"]["yield"], data["kpis"]["fpy"]) == ("today", 0, None, None)
    assert (data["kpis"]["units"], data["kpis"]["uph"], data["previous"]["yield"]) == (0, 0, None)
    assert data["by_station"] == data["by_product"] == data["by_operator"] == data["by_flow"] == []
    assert data["repairs"]["auto"]["fix_rate"] is None and data["repairs"]["manual"]["defects"] == []
    assert (data["mes"]["used"], data["scans"]["block_rate"], data["flash"]["rate"], data["aging"]["pass_rate"]) == (
        False, None, None, None)
    assert len(data["trend"]["points"]) == 24 and len(data["trend"]["labels"][0]) == 5 and data["latest"] == []


def test_dashboard_filters_ranges_and_cache(hub):
    """产品 / 工站筛选、区间切换；同样的条件第二次请求走缓存，改了设置后缓存作废。"""
    db, client = hub
    seed_extras(db)
    assert get(client, range="24h", product="PROD-2")["kpis"]["tests"] == 1
    assert get(client, range="24h", station="ST-B")["kpis"]["tests"] == 1
    nothing = get(client, range="24h", product="NOPE")
    assert (nothing["kpis"]["tests"], nothing["kpis"]["yield"], nothing["by_station"][0]["tests"]) == (0, None, 0)
    assert len(get(client, range="7d")["trend"]["points"]) == 7
    assert len(get(client, range="30d")["trend"]["points"]) == 30
    assert len(get(client, range="today")["trend"]["points"]) == 24
    assert get(client, range="7d")["previous"]["tests"] == 0

    first = client.get("/api/hub/dashboard", params={"range": "7d", "product": "PROD-1"})
    assert first.status_code == 200 and first.json()["cache_age_s"] == 0
    again = client.get("/api/hub/dashboard", params={"range": "7d", "product": "PROD-1"}).json()
    assert 0 <= again["cache_age_s"] <= 8 and again["kpis"] == first.json()["kpis"]
    saved = client.put("/api/hub/dashboard/settings", json={"daily_target": 500})
    assert saved.status_code == 200 and saved.json() == {"daily_target": 500, "aging_pass_keep_days": 0}
    assert client.get("/api/hub/dashboard/settings").json() == {"daily_target": 500, "aging_pass_keep_days": 0}
    # 改了设置后缓存作废：产能目标立刻反映到看板上
    fresh = client.get("/api/hub/dashboard", params={"range": "today", "product": "PROD-1"}).json()
    assert fresh["kpis"]["daily_target"] == 500 and fresh["cache_age_s"] == 0
    assert client.get("/api/hub/dashboard", params={"range": "week"}).status_code == 422
    assert client.put("/api/hub/dashboard/settings", json={"daily_target": -1}).status_code == 422
    assert client.put("/api/hub/dashboard/settings", json={"aging_pass_keep_days": 99999}).status_code == 422


def test_dashboard_daily_target_only_applies_to_today(hub):
    """日产能目标只对“今日”生效：达成率 = 今日产出 / 目标；其它区间不显示目标。"""
    db, client = hub
    seed_extras(db)
    client.put("/api/hub/dashboard/settings", json={"daily_target": 4})
    today = get(client, range="today")
    assert today["kpis"]["daily_target"] == 4
    # 今天 0 点之前测的那些不一定算在今日：达成率只跟本次响应里的产出一致
    assert today["kpis"]["achievement"] == (round(today["kpis"]["units"] / 4 * 100, 1) if today["kpis"]["units"] else None)
    assert len(today["trend"]["points"]) == 24 and today["trend"]["granularity"] == "hour"
    assert get(client, range="24h")["kpis"]["daily_target"] is None
    assert get(client, range="24h")["kpis"]["achievement"] is None


def test_dashboard_requires_login_and_settings_are_admin_only(tmp_path):
    """看板所有登录用户可查；改设置只有管理员可以。"""
    _db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/hub/dashboard").status_code == 401
        login(anonymous, "operator", "operator123")
        assert anonymous.get("/api/hub/dashboard").status_code == 200
        assert anonymous.get("/api/hub/stats/aging").status_code == 200
        denied = anonymous.put("/api/hub/dashboard/settings", json={"daily_target": 10})
        assert denied.status_code == 403


def test_cloud_dashboard_merges_sites_and_recomputes_rates(tmp_path):
    """云端角色：各站点分别计算后相加，比率由合计重算（不是各站点百分比的平均）；``site`` 可以只看一个站点。"""
    with make_cloud(tmp_path) as (client, ctx):
        # 还没有站点：全 0、不报错（用 7d，和后面的 24h 错开结果缓存）
        empty = client.get("/api/hub/dashboard", params={"range": "7d"})
        assert empty.status_code == 200, empty.text
        assert empty.json()["kpis"] == {
            "tests": 0, "passed": 0, "failed": 0, "retests": 0, "units": 0, "yield": None, "fpy": None,
            "avg_duration_ms": 0, "uph": 0, "daily_target": None, "achievement": None, "aborted": 0, "abnormal": 0,
        }
        assert empty.json()["hourly"][23] == {"hour": 23, "tests": 0, "passed": 0, "units": 0}
        add_site(client, "huaibei", "淮北工厂")
        add_site(client, "shenzhen", "深圳工厂")
        # 淮北：8 过 2 败（良率 80%）；深圳：1 过 3 败（良率 25%）
        for index in range(10):
            passed = index < 8
            seed_report(ctx.data_for("huaibei"), f"RPT-H{index}", f"SN-H{index}", "PASS" if passed else "FAIL",
                        finished_at=ago_in_day(minutes=30 - index),
                        items=[item("按键检测", "PASS" if passed else "FAIL", message="" if passed else "按键无响应")])
        for index in range(4):
            passed = index < 1
            seed_report(ctx.data_for("shenzhen"), f"RPT-S{index}", f"SN-S{index}", "PASS" if passed else "FAIL",
                        finished_at=ago_in_day(minutes=20 - index), items=[item("按键检测", "PASS" if passed else "FAIL",
                                                                         message="" if passed else "按键无响应")])
        seed_repair(ctx.data_for("shenzhen"), "SN-S1", created_at=ago_in_day(minutes=5), result="")

        data = client.get("/api/hub/dashboard", params={"range": "24h"})
        assert data.status_code == 200, data.text
        data = data.json()
        assert (data["site"], data["kpis"]["tests"], data["kpis"]["passed"], data["kpis"]["yield"]) == ("", 14, 9, 64.3)
        assert (data["kpis"]["units"], data["kpis"]["fpy"], data["kpis"]["uph"]) == (14, 64.3, 14)
        assert data["kpis"]["daily_target"] is None, "产能目标是厂内 Hub 自己的设置，云端不合并"
        assert {(row["station_code"], row["site"], row["tests"], row["yield"]) for row in data["by_station"]} == {
            ("ST-A", "huaibei", 10, 80.0), ("ST-A", "shenzhen", 4, 25.0)}, "各站点的同名工站不并成一条"
        assert all(row["online_s"] is None for row in data["by_station"]), "云端没有心跳数据"
        assert data["fail_ranking"][0]["name"] == "按键检测" and data["fail_ranking"][0]["count"] == 5
        assert (data["repairs"]["manual"]["total"], data["repairs"]["manual"]["pending"]) == (1, 1)

        only = client.get("/api/hub/dashboard", params={"site": "shenzhen"}).json()
        assert (only["site"], only["kpis"]["tests"], only["kpis"]["yield"], len(only["by_station"])) == ("shenzhen", 4, 25.0, 1)
        assert client.get("/api/hub/dashboard", params={"site": "nope"}).status_code == 404


def test_recycle_bin_and_repairs_refresh_cached_dashboard(hub):
    """报告进回收站 / 恢复、登记维修之后，看板缓存立即作废：不用等它按秒过期。"""
    db, client = hub
    seed_master(db)
    seed_flow(db, "flow_1", "整机测试")
    seed_report(db, "RPT-01", "SN-001", "PASS", finished_at=ago(minutes=5))

    cached = get(client, range="24h")
    assert cached["kpis"]["tests"] == 1 and cached["repairs"]["manual"]["total"] == 0
    assert get(client, range="24h")["cache_age_s"] is not None, "同样条件的第二次请求走缓存"

    assert client.delete("/api/reports/RPT-01").status_code == 200
    trashed = get(client, range="24h")
    assert trashed["kpis"]["tests"] == 0 and trashed["cache_age_s"] == 0, "移入回收站后看板立即少一份"

    assert client.post("/api/reports/RPT-01/restore").status_code == 200
    assert get(client, range="24h")["kpis"]["tests"] == 1

    # 不良代码要先在字典里（登记接口按字典校验）
    db.execute(
        "INSERT OR REPLACE INTO repair_codes(code, name, category, sort, updated_at) VALUES ('E01', '按键不良', '', 1, ?)",
        (ago(minutes=0),),
    )
    repair = client.post("/api/repairs", json={"sn": "SN-001", "report_no": "RPT-01", "defect_code": "E01",
                                                "result": "FIXED", "minutes": 20})
    assert repair.status_code == 201, repair.text
    assert get(client, range="24h")["repairs"]["manual"]["total"] == 1, "登记维修后看板的维修统计立即更新"

    assert client.delete(f"/api/repairs/{repair.json()['id']}").status_code == 200
    assert get(client, range="24h")["repairs"]["manual"]["total"] == 0


def test_dashboard_tells_which_data_revision_it_was_computed_at(hub):
    """看板带着算它时的统计数据代数：控制台拿它和实时状态里的代数比，不一致说明有新数据刚到，立刻再拉一次。"""
    db, client = hub
    seed_master(db)
    seed_flow(db, "flow_1", "整机测试")
    seed_report(db, "RPT-01", "SN-001", "PASS", finished_at=ago(minutes=5))

    cached = get(client, range="24h")
    assert get(client, range="24h")["data_revision"] == cached["data_revision"], "命中缓存的是同一份，代数不变"
    assert client.delete("/api/reports/RPT-01").status_code == 200
    trashed = get(client, range="24h")
    assert trashed["data_revision"] > cached["data_revision"], "有数据变化后重新算的那份带新的代数"
    assert trashed["kpis"]["tests"] == 0


def test_dashboard_computed_while_data_lands_is_not_cached_as_latest(hub, monkeypatch):
    """算看板的过程中（约 0.1 秒）有新数据落库：这一份没算进新数据，不能按新代数缓存。

    否则它会被当作最新再缓存 8 秒——终端一测完就上传时正好撞得上，看板表现为一次测试结束后数字晚几秒才跳。
    """
    db, client = hub
    seed_master(db)
    seed_flow(db, "flow_1", "整机测试")
    real_compute = dashboard_module.compute
    landed = False

    def compute_then_land(*args, **kwargs):
        nonlocal landed
        part = real_compute(*args, **kwargs)
        if not landed:
            # 算完之后、结果登记进缓存之前，一份报告到了（只发生这一次）
            seed_report(db, "RPT-LATE", "SN-LATE", "PASS", finished_at=ago(minutes=1))
            note_data_changed()
            landed = True
        return part

    monkeypatch.setattr(dashboard_module, "compute", compute_then_land)
    stale = get(client, range="24h")
    assert stale["kpis"]["tests"] == 0, "算的时候那份报告还没到"
    fresh = get(client, range="24h")
    assert fresh["kpis"]["tests"] == 1 and fresh["cache_age_s"] == 0, "算的过程中到达的数据不能被旧结果盖住"
    assert fresh["data_revision"] > stale["data_revision"]
