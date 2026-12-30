"""光栅/丝杆校准报告格式修复：实测压缩、打印分组、断言聚合、PDF 归档与执行器记录字段。"""
from __future__ import annotations

import io
import json
import time

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.report_export import render_report_pdf
from testsystem.report_item_format import (
    format_item_expected,
    format_report_actual,
    format_report_expected,
    item_print_sections,
    summarize_assertions,
)


def _status_dict() -> dict:
    return {
        "state": "Idle",
        "raw": "<Idle|MPos:-5.0000,-65.0000,-3.0000,0.0000,0.0000|F:0.0>",
        "mpos": [-5.0, -65.0, -3.0, 0.0, 0.0],
    }


def test_format_report_actual_compacts_status_json_and_keeps_scalars():
    as_text = json.dumps(_status_dict(), ensure_ascii=False)
    compact = format_report_actual(as_text)
    assert compact == "状态 Idle · MPos X=-5, Y=-65, Z=-3"
    assert "<Idle|" not in compact and "mpos" not in compact
    assert format_report_actual(_status_dict()) == compact
    assert format_report_actual("0.031") == "0.031"
    assert format_report_actual("") == "—"
    assert format_report_expected("") == ""
    assert format_report_expected("[0.95, 1.05]") == "[0.95, 1.05]"
    # 实测是状态快照时，不再把历史残留的旧区间显示成它的期望值
    assert format_item_expected({"actual": as_text, "expected": "[0.95, 1.05]"}) == ""
    assert format_item_expected({"actual": "0.031", "expected": "0.02"}) == "0.02"


def test_item_print_sections_and_assertions_are_grouped_cleanly():
    prints = [
        {"label": "人工确认", "value": "请安装工装", "attempt": 1},
        {"label": "起点记录", "value": "起点 MPos=-3.6 mm；基准 g0=0 mm。", "attempt": 1},
        *[
            {"label": "X逐点走位记录", "value": f"第1轮 序号={i}：误差=0.001 mm", "attempt": 1}
            for i in range(32)
        ],
        {"label": "导程最小二乘拟合与脉冲", "value": "斜率 s0=0.9998；脉冲 640→640.1。残差预估 0.01 mm。", "attempt": 1},
        {"label": "误差曲线图", "value": "不应出现在打印文字里", "attempt": 1},
    ]
    sections = item_print_sections({"prints": prints, "attempts": 1})
    by_kind = {}
    for kind, title, lines in sections:
        by_kind.setdefault(kind, []).append((title, lines))

    summaries = by_kind["summary"]
    assert any(t == "导程最小二乘拟合与脉冲" and len(ls) == 3 for t, ls in summaries)
    points = by_kind["points"]
    assert len(points[0][1]) == 32
    assert points[0][0] == "X逐点走位记录（共 32 条）"
    assert by_kind["prompt"][0][1] == ["人工确认 = 请安装工装"]
    assert all("误差曲线图" not in line for _, _, ls in sections for line in ls)

    legacy_assertions = (
        [{"actual": 0, "operator": "equals", "expected": 0, "passed": True}] * 4
        + [{"actual": v, "operator": "between", "expected": [0, 0.05], "passed": True} for v in (0, 0.001, 0)]
    )
    lines = summarize_assertions(legacy_assertions)
    assert len(lines) == 2
    assert "相等判定" in lines[0] and "4/4" in lines[0]
    assert "区间判定" in lines[1] and "0 ~ 0.001" in lines[1]

    named = [{"actual": 0.031, "operator": "lte", "expected": 0.02, "passed": False, "label": "最大误差", "expr": "${x_fmax}", "message": "超限"}]
    named_lines = summarize_assertions(named)
    assert len(named_lines) == 1 and "最大误差" in named_lines[0] and "未通过" in named_lines[0]


def test_pdf_render_with_leadscrew_heavy_item_has_no_raw_status_or_json_assertions():
    base_prints = [
        {"label": "导程最小二乘拟合与脉冲", "value": "斜率 s0=0.99984185；脉冲 639.798→639.9。", "attempt": 1},
        *[{"label": "X逐点走位记录", "value": f"序号={i} 误差=0.001 mm", "attempt": 1} for i in range(32)],
    ]
    report = {
        "schema_version": "1.0",
        "id": "report-ps1",
        "report_no": "RPT-20261230-ABCDEF12",
        "sn": "A1STEST01",
        "run_id": "run-ps1",
        "product_model": "05-MA_A1S",
        "station": "001",
        "operator": "op",
        "script": {"id": 1, "name": "光栅丝杆校准", "version": 3},
        "status": "PASS",
        "started_at": "2026-12-30T09:00:00Z",
        "finished_at": "2026-12-30T09:10:00Z",
        "duration_ms": 600000,
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0},
        "items": [{
            "item_id": "i1", "node_id": "i1", "path": "i1", "iteration": 1,
            "name": "X 轴丝杆补偿-补偿前测量与脉冲写入", "sequence": 1, "status": "PASS", "skipped": False,
            "actual": json.dumps(_status_dict(), ensure_ascii=False), "expected": "[0.95, 1.05]",
            "message": "测试通过", "attempts": 1,
            "assertions": [{"actual": 0, "operator": "equals", "expected": 0, "passed": True}] * 20,
            "prints": base_prints,
            "started_at": "2026-12-30T09:00:01Z", "finished_at": "2026-12-30T09:05:00Z", "duration_ms": 1000,
        }],
        "controls": [],
        "flash_records": [],
    }
    pdf = render_report_pdf(report)
    assert pdf[:5] == b"%PDF-"
    reader = PdfReader(io.BytesIO(pdf))
    text = "".join((p.extract_text() or "") for p in reader.pages)
    assert "<Idle|" not in text and '"operator"' not in text
    assert "状态 Idle" in text and "斜率 s0=0.99984185" in text
    for i in range(32):
        assert text.count(f"序号={i} 误差=0.001") == 1


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    database = Database(tmp_path / "report-format-exec.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    return database


def test_executor_records_assert_label_and_clears_stale_expected(isolated_api):
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    definition = {
        "schema_version": 1,
        "name": "报告断言标签测试",
        "product_model": "GRATING-1",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "斜率与收尾", "protocol": "simulator", "timeout_ms": 10000, "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "assert", "actual": "${x_sl}", "label": "导程斜率", "operator": "between", "expected": [0.95, 1.05], "message": "斜率超差"},
                {"type": "execute", "operation": "noop_read", "params": {}},
            ],
        }],
        "variables": {"x_sl": 0.9998},
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_report_item_format"}, json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN-GR-01", "script_id": script_id}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": "SN-GR-01", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    run = started.json()
    for _ in range(200):
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "PASS", run
    item = run["items"][0]
    # 末尾 execute 返回 "OK" 覆盖实测值后，不应再残留前一条断言的 [0.95, 1.05] 期望值
    assert item["actual"] == "OK" and item["expected"] in ("", None)
    assert item["assertions"][0]["label"] == "导程斜率"
    assert item["assertions"][0]["message"] == "斜率超差"
    assert item["assertions"][0]["expr"] == "${x_sl}"
