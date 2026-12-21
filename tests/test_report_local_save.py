"""测试报告本地归档（report_save_dir）：正式测试结束自动把报告存成本地 HTML 文件。

覆盖：报告 JSON → 自包含 HTML（判定、汇总、明细、断言、打印输出、烧录记录、HTML 转义）、
PASS / FAIL 子目录、按「完成时间_产品型号_SN」命名（非法字符清洗、同秒重名追加序号）、
相对路径按数据目录解析、设置留空关闭，以及仿真协议全链路运行（PASS 与 FAIL 各归档一份，
文件出现在对应子目录）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.report_export import render_report_html, save_report_local


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "report-archive-test.db")
    database.initialize()
    return database


def _report(**overrides) -> dict:
    """一份与 executor._finalize_report 输出同构的报告（最小可用）。"""
    report = {
        "schema_version": "1.0",
        "id": "report-1",
        "report_no": "RPT-20261221-ABCDEF12",
        "sn": "MKS0042",
        "run_id": "run-1",
        "product_model": "MAKERA_A1S",
        "station": "001",
        "operator": "op",
        "script": {"id": 1, "name": "功能测试", "version": 24},
        "status": "PASS",
        "started_at": "2026-12-21T15:30:00.000Z",
        "finished_at": "2026-12-21T15:30:45.123Z",
        "duration_ms": 45123,
        "summary": {"total": 2, "passed": 2, "failed": 0, "skipped": 0},
        "items": [
            {
                "item_id": "s1", "node_id": "s1", "path": "s1", "iteration": 1,
                "name": "电压检测", "sequence": 1, "status": "PASS", "skipped": False,
                "expected": "3.0~4.2", "actual": "3.85", "message": "", "attempts": 1,
                "assertions": [{"label": "电压", "ok": True}],
                "prints": [{"label": "电压值", "value": "3.85", "attempt": 1}],
                "started_at": "2026-12-21T15:30:01.000Z",
                "finished_at": "2026-12-21T15:30:02.000Z", "duration_ms": 1000,
            },
        ],
        "controls": [],
        "flash_records": [],
    }
    report.update(overrides)
    if report["id"] != "report-1" and "report_no" not in overrides:
        # report_no 全库唯一：多份报告共用 fixture 时按 id 派生
        report["report_no"] = f"RPT-20261221-{report['id'].split('-')[-1].upper().zfill(8)}"
    return report


def _insert_report(database: Database, report: dict) -> str:
    """按外键链 products ← test_runs ← reports 落一份最小报告（save_report_local 只读 report_json）。"""
    database.execute(
        "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
        (report["sn"], report["product_model"], report["started_at"]),
    )
    database.execute(
        "INSERT INTO scripts(name, product_model, definition_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (report["script"]["name"], report["product_model"], "{}", report["started_at"], report["started_at"]),
    )
    database.execute(
        "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
        "station, operator, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            report["run_id"], report["sn"], report["product_model"], report["script"]["id"],
            report["script"]["version"], "{}", report["station"], report["operator"],
            report["status"], report["started_at"], report["finished_at"],
        ),
    )
    report_id = report["id"]
    database.execute(
        "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
        "script_version, script_id, status, summary_json, fail_names_json, report_json, started_at, finished_at, duration_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            report_id, report["report_no"], report["sn"], report["run_id"], report["product_model"],
            report["station"], report["operator"], report["script"]["name"], report["script"]["version"],
            report["script"]["id"], report["status"], json.dumps(report["summary"]), "[]",
            json.dumps(report, ensure_ascii=False), report["started_at"], report["finished_at"],
            report["duration_ms"],
        ),
    )
    return report_id


def _stamp(iso: str) -> str:
    """与实现相同的本地时间戳换算（文件名前缀），断言不依赖测试机的时区设置。"""
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%Y%m%d_%H%M%S")


# ---------------- HTML 渲染 ----------------

def test_render_html_contains_report_fields():
    """渲染结果带判定、汇总、明细、断言、打印输出与烧录记录，可直接离线打开。"""
    report = _report(
        items=[*_report()["items"], {
            "item_id": "s2", "node_id": "s2", "path": "s2", "iteration": 1,
            "name": "WiFi 扫描", "sequence": 2, "status": "SKIP", "skipped": True,
            "expected": "", "actual": "", "message": "已屏蔽", "attempts": 0,
            "assertions": [], "prints": [], "started_at": None,
            "finished_at": None, "duration_ms": 0,
        }],
        flash_records=[{
            "item_path": "s0/flash", "sn": "MKS0042",
            "firmware": {"name": "a1s.bin", "version": "0.0.13", "sha256": "ab" * 32},
            "backend": "esptool", "ok": True, "message": "", "duration_ms": 12000,
            "details": {}, "finished_at": "2026-12-21T15:30:10.000Z",
        }],
    )
    html = render_report_html(report)
    assert "<!DOCTYPE html>" in html and 'lang="zh-CN"' in html
    assert "RPT-20261221-ABCDEF12" in html and "MKS0042" in html and "MAKERA_A1S" in html
    assert "合格" in html and "badge pass" in html
    assert "电压检测" in html and "3.85" in html and "3.0~4.2" in html
    assert "电压值 = 3.85" in html                       # 打印输出一行一条
    assert "WiFi 扫描" in html and "badge skip" in html  # 屏蔽项也列出
    assert "a1s.bin" in html and "esptool" in html       # 烧录记录


def test_render_html_escapes_hostile_text():
    """测试项名称 / 信息里的 HTML 特殊字符必须转义，不能把报告文件变成注入页。"""
    report = _report(items=[{**_report()["items"][0], "name": "<b>粗体&项</b>", "message": "<script>alert(1)</script>"}])
    html = render_report_html(report)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;b&gt;粗体&amp;项&lt;/b&gt;" in html


def test_render_fail_report():
    """FAIL 报告显示不合格与红色判定。"""
    html = render_report_html(_report(status="FAIL", summary={"total": 1, "passed": 0, "failed": 1, "skipped": 0}))
    assert "不合格" in html and "badge fail" in html


# ---------------- 落盘规则 ----------------

def test_save_disabled_when_setting_empty(db):
    """report_save_dir 留空 = 关闭：不写任何文件、不建目录。"""
    db.save_setting("report_save_dir", "")
    report_id = _insert_report(db, _report())
    assert save_report_local(db, report_id) is None
    assert not (Path(db.path).parent / "reports").exists()


def test_save_pass_and_fail_to_subdirs(db):
    """合格进 PASS、不合格进 FAIL 子目录，文件名 = 完成时间_产品型号_SN。"""
    stamp = _stamp("2026-12-21T15:30:45.123Z")
    pass_id = _insert_report(db, _report())
    fail_id = _insert_report(db, _report(id="report-2", run_id="run-2", report_no="RPT-20261221-00000002", status="FAIL"))
    pass_path = save_report_local(db, pass_id)
    fail_path = save_report_local(db, fail_id)
    data_dir = Path(db.path).parent
    assert pass_path == data_dir / "reports" / "PASS" / f"{stamp}_MAKERA_A1S_MKS0042.html"
    assert fail_path == data_dir / "reports" / "FAIL" / f"{stamp}_MAKERA_A1S_MKS0042.html"
    assert pass_path.exists() and fail_path.exists()
    assert "RPT-20261221-ABCDEF12" in pass_path.read_text(encoding="utf-8")
    assert "不合格" in fail_path.read_text(encoding="utf-8")


def test_save_absolute_dir(db, tmp_path):
    """绝对路径原样使用（如 D:\\Reports 或网络盘）。"""
    db.save_setting("report_save_dir", str(tmp_path / "archive"))
    report_id = _insert_report(db, _report())
    path = save_report_local(db, report_id)
    assert path == tmp_path / "archive" / "PASS" / f"{_stamp('2026-12-21T15:30:45.123Z')}_MAKERA_A1S_MKS0042.html"
    assert path.exists()


def test_filename_sanitizes_unsafe_chars(db):
    """产品型号 / SN 里的 Windows 非法字符替换成下划线；空型号不产生多余下划线。"""
    db.save_setting("report_save_dir", "reports")
    bad_id = _insert_report(db, _report(id="report-3", run_id="run-3", product_model="A/B:C"))
    path = save_report_local(db, bad_id)
    assert path is not None
    assert path.name == f"{_stamp('2026-12-21T15:30:45.123Z')}_A_B_C_MKS0042.html"
    empty_id = _insert_report(db, _report(id="report-4", run_id="run-4", product_model=""))
    path = save_report_local(db, empty_id)
    assert path is not None
    assert "__" not in path.name
    assert path.name.endswith("_MKS0042.html")


def test_filename_collision_appends_suffix(db):
    """同一秒重测（或手工重跑归档）文件重名：追加 -2，两份都保留。"""
    db.save_setting("report_save_dir", "reports")
    first = _insert_report(db, _report())
    second = _insert_report(db, _report(id="report-5", run_id="run-5", report_no="RPT-20261221-00000005"))
    path1 = save_report_local(db, first)
    path2 = save_report_local(db, second)
    stamp = _stamp("2026-12-21T15:30:45.123Z")
    assert path1.name == f"{stamp}_MAKERA_A1S_MKS0042.html"
    assert path2.name == f"{stamp}_MAKERA_A1S_MKS0042-2.html"
    assert path1.exists() and path2.exists()


def test_missing_report_returns_none(db):
    """报告 ID 不存在（库里已被清）时静默跳过。"""
    db.save_setting("report_save_dir", "reports")
    assert save_report_local(db, "report-none") is None


# ---------------- 全链路（仿真协议正式运行） ----------------

def _admin_client(db: Database, monkeypatch) -> TestClient:
    monkeypatch.setattr(app_module, "database", db)
    monkeypatch.setattr(app_module.executor, "db", db)
    monkeypatch.setattr(app_module.auth_service, "db", db)
    monkeypatch.setattr(app_module.aging_manager, "db", db)
    client = TestClient(app_module.app)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    return client


def _start_run(client: TestClient, definition: dict, sn: str) -> str:
    created = client.post("/api/scripts", json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def _await_run(client: TestClient, run_id: str) -> dict:
    import time as _time

    body = {}
    for _ in range(120):
        body = client.get(f"/api/test-runs/{run_id}").json()
        if body["status"] != "RUNNING":
            break
        _time.sleep(0.2)
    return body


def _await_file(folder: Path, pattern: str) -> Path:
    """归档在独立线程里进行：轮询等文件出现（超时 10 秒）。"""
    import time as _time

    for _ in range(100):
        files = sorted(folder.glob(pattern))
        if files:
            return files[0]
        _time.sleep(0.1)
    raise AssertionError(f"归档文件没有出现：{folder}/{pattern}（现有 {list(folder.rglob('*.html'))}）")


def test_full_run_archives_pass_and_fail(db, monkeypatch):
    """正式运行结束自动归档：PASS 进 PASS 子目录、FAIL 进 FAIL 子目录，HTML 内容完整。"""
    client = _admin_client(db, monkeypatch)
    pass_def = {
        "schema_version": 1,
        "name": "归档通过流程", "product_model": "MAKERA_A1S", "variables": {},
        "steps": [{
            "id": "s1", "name": "恒真判定", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "assert", "actual": "ok", "operator": "equals", "expected": "ok"}],
        }],
    }
    fail_def = {
        "schema_version": 1,
        "name": "归档失败流程", "product_model": "MAKERA_A1S", "variables": {},
        "steps": [{
            "id": "s1", "name": "恒失败判定", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "assert", "actual": "${sn}", "operator": "equals", "expected": "__never_match__"}],
        }],
    }
    pass_run = _start_run(client, pass_def, "MKS-PASS-001")
    fail_run = _start_run(client, fail_def, "MKS-FAIL-001")
    assert _await_run(client, pass_run)["status"] == "PASS"
    assert _await_run(client, fail_run)["status"] == "FAIL"
    data_dir = Path(db.path).parent
    pass_file = _await_file(data_dir / "reports" / "PASS", "*_MAKERA_A1S_MKS-PASS-001.html")
    fail_file = _await_file(data_dir / "reports" / "FAIL", "*_MAKERA_A1S_MKS-FAIL-001.html")
    pass_html = pass_file.read_text(encoding="utf-8")
    fail_html = fail_file.read_text(encoding="utf-8")
    assert "恒真判定" in pass_html and "合格" in pass_html
    assert "恒失败判定" in fail_html and "不合格" in fail_html
    # 调试运行没有正式报告：这里只跑了正式运行，两份归档之外不应有别的文件
    assert len(list((data_dir / "reports").rglob("*.html"))) == 2


def test_full_run_no_archive_when_disabled(db, monkeypatch):
    """report_save_dir 置空后运行正常完成，但不产生任何归档文件。"""
    db.save_setting("report_save_dir", "")
    client = _admin_client(db, monkeypatch)
    run_id = _start_run(client, {
        "schema_version": 1,
        "name": "关闭归档流程", "product_model": "MAKERA_A1S", "variables": {},
        "steps": [{
            "id": "s1", "name": "恒真判定", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "assert", "actual": "ok", "operator": "equals", "expected": "ok"}],
        }],
    }, "MKS-OFF-001")
    assert _await_run(client, run_id)["status"] == "PASS"
    import time as _time

    _time.sleep(1.0)  # 归档线程若误启用，这里给它时间犯错
    assert not (Path(db.path).parent / "reports").exists()
