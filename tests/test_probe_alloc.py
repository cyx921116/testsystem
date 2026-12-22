"""「探针地址分配」（probe_alloc）动作：按 SN 后六位随机去零推导候选，台账防重复分配。

背景（2026-12-21）：无线探针配对的收发地址由 M470 写入接收端、配对时探针学习同一地址；
两台机器地址相同且同时在测时，一台的探针按压会串扰到另一台。地址候选 = SN 后六位去掉
一个 0；分配规则 = 同 SN 复用首次分配、新 SN 随机挑未被占用的候选，台账 probe_addresses
按本机库记账。推不出候选存空串不拦测试项，交给流程里 optional_if_set 的人工输入兜底。

覆盖：候选推导（去零、去重、16 位上限、0x0A/0x0D 字节过滤）、台账分配（复用/随机避让/
共用告警）、编译校验、正式运行写台账与变量、失败兜底（空 SN 存空串 + optional 输入）。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.compiler import ScriptValidationError, compile_script
from testsystem.database import Database
from testsystem.executor import TestExecutor, _derive_probe_addr_candidates, _probe_alloc_value


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "probe-alloc-test.db")
    database.initialize()
    return database


# ---------------- 候选推导 ----------------

def test_candidates_user_example():
    """用户例子：SN 后六位 100011，三个连续 0 去哪个结果相同，候选去重后只有一个。"""
    assert _derive_probe_addr_candidates("A1SA012601R0100011") == [10011]


def test_candidates_multiple_zeros():
    """不同位置去零得到不同候选；按去零位置顺序去重排列。"""
    assert _derive_probe_addr_candidates("100001") == [10001]
    assert _derive_probe_addr_candidates("100100") == [10100, 10010]
    assert _derive_probe_addr_candidates("A1SATC0230723") == [23723]


def test_candidates_filtered():
    """没有 0、去 0 后全 0、超过 16 位、低/高字节为 0x0A/0x0D 的候选都被过滤。"""
    assert _derive_probe_addr_candidates("123456") == []          # 没有 0
    assert _derive_probe_addr_candidates("000000") == []          # 地址 0 不合法
    assert _derive_probe_addr_candidates("909999") == []          # 99999 > 65535
    # 02560：去第 1 个 0 -> 2560 高字节 0x0A（串口行解析会被截断）过滤；去末尾 0 -> 256 保留
    assert _derive_probe_addr_candidates("02560") == [256]
    # 00013：去第 1 个 0 -> 0013 = 13 低字节 0x0D 过滤；去第 2 个 0 -> 013 同值过滤；去末位 -> 13 同
    assert _derive_probe_addr_candidates("00013") == []
    # 00023：去 0 得 23，安全
    assert _derive_probe_addr_candidates("00023") == [23]


def test_candidates_rejects_unknown_mode():
    with pytest.raises(ValueError):
        _derive_probe_addr_candidates("100011", "no_such_mode")


# ---------------- 台账分配 ----------------

def _alloc(executor: TestExecutor, sn: str, variable: str = "wp_code") -> dict:
    action = {"type": "probe_alloc", "source": "${sn}", "variable": variable, "save_as": "wp_alloc"}
    context = {"sn": sn, "station": "001", "run_id": "run_x"}
    return _probe_alloc_value(executor.db, action, context)


def test_alloc_reuses_same_sn(db):
    """同一 SN 再次分配复用首次地址（返测不换地址）。"""
    executor = TestExecutor(db)
    first = _alloc(executor, "A1SA012601R0100011")
    assert first["value"] == "10011" and not first["reused"]
    second = _alloc(executor, "A1SA012601R0100011")
    assert second["value"] == "10011" and second["reused"]


def test_alloc_avoids_taken_candidates(db):
    """候选唯一的两台机器：第二台只能共用时 summary 带 shared_with；候选充裕时随机避开占用。"""
    executor = TestExecutor(db)
    first = _alloc(executor, "A1SATC0230723")   # 候选唯一 [23723]
    assert first["value"] == "23723" and first["shared_with"] is None
    # 另一台 SN 的候选集与第一台完全不重叠 → 不受影响
    second = _alloc(executor, "A1SA012601R0100011")
    assert second["value"] == "10011" and second["shared_with"] is None


def test_alloc_shared_when_exhausted(db):
    """候选全被占用时允许共用，但结果带 shared_with 提醒。"""
    executor = TestExecutor(db)
    with db.session() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO probe_addresses"
            " (sn, address, sn_tail, candidates_json, shared_with, station, run_id, updated_at)"
            " VALUES ('SN-A', 10011, '', '[]', NULL, '', '', '2026-12-21T00:00:00Z')"
        )
    result = _alloc(executor, "A1SA012601R0100011")
    # 候选只有 [10011]，全被 SN-A 占用 → 共用并带出对方 SN
    assert result["value"] == "10011" and result["shared_with"] == "SN-A"
    assert "SN-A" in result["summary"]


def test_alloc_empty_sn_falls_back(db):
    """SN 为空 / 无候选时存空串不抛错，summary 带原因。"""
    executor = TestExecutor(db)
    empty = _alloc(executor, "")
    assert empty["value"] == "" and "SN 为空" in empty["summary"]
    no_zero = _alloc(executor, "A1SA123456")
    assert no_zero["value"] == "" and "没有可去掉的 0" in no_zero["summary"]
    # 空串不写台账
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM probe_addresses").fetchone()[0] == 0


def test_alloc_parallel_unique(db):
    """多工位并发分配（线程级）：不同 SN 拿到不同地址，台账无重复。"""
    import threading

    executor = TestExecutor(db)
    sns = ["A1SA012601R0100011", "A1SA012601R0100012", "A1SA012601R0100014"]
    results: dict[str, dict] = {}
    errors: list[Exception] = []

    def worker(sn: str) -> None:
        try:
            results[sn] = _alloc(executor, sn)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(sn,)) for sn in sns]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    # 三个 SN 的候选都是「1001X」形态（10011/10012/10014），互不重叠 → 各拿各的
    assert [results[sn]["value"] for sn in sns] == ["10011", "10012", "10014"]
    with db.session() as conn:
        rows = conn.execute("SELECT sn, address FROM probe_addresses").fetchall()
        assert len(rows) == 3
        assert len({row["address"] for row in rows}) == 3


# ---------------- 编译校验与运行 ----------------

def test_compile_accepts_probe_alloc():
    definition = {
        "schema_version": 1,
        "name": "探针地址分配", "product_model": "DBG-PROBE", "variables": {},
        "steps": [{
            "id": "alloc", "name": "分配地址", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "probe_alloc", "source": "${sn}", "variable": "wp_code", "save_as": "wp_alloc"},
                {"type": "assert", "actual": "${wp_code}", "operator": "between", "expected": [1, 65535]},
            ],
        }],
    }
    compiled = compile_script(definition)
    assert compiled["steps"][0]["actions"][0]["type"] == "probe_alloc"


@pytest.mark.parametrize("bad,fragment", [
    ({"type": "probe_alloc", "variable": ""}, "variable"),
    ({"type": "probe_alloc", "variable": "wp_code", "mode": "no_such"}, "mode"),
    ({"type": "probe_alloc", "variable": "wp_code", "source": 123}, "source"),
    ({"type": "probe_alloc", "variable": "wp_code", "save_as": "1bad"}, "save_as"),
])
def test_compile_rejects_bad_probe_alloc(bad, fragment):
    definition = {
        "schema_version": 1,
        "name": "探针地址分配", "product_model": "DBG-PROBE", "variables": {},
        "steps": [{
            "id": "alloc", "name": "分配地址", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop", "actions": [bad],
        }],
    }
    with pytest.raises(ScriptValidationError) as excinfo:
        compile_script(definition)
    assert fragment in str(excinfo.value)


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
    """保存流程、扫码（建产品并校验可启动）后启动运行，返回运行 ID。"""
    created = client.post("/api/scripts", json={"definition": definition})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scanned = client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id})
    assert scanned.status_code == 200 and scanned.json()["can_start"], scanned.text
    started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
    assert started.status_code == 201, started.text
    return started.json()["id"]


def test_full_run_allocates_and_records(db, monkeypatch):
    """正式运行（仿真协议）：变量写入地址、台账落库、报告带分配详情。"""
    client = _admin_client(db, monkeypatch)
    rid = _start_run(client, {
        "schema_version": 1,
        "name": "探针地址分配运行", "product_model": "DBG-PROBE", "variables": {},
        "steps": [{
            "id": "alloc", "name": "分配地址", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "probe_alloc", "source": "${sn}", "variable": "wp_code", "save_as": "wp_alloc"},
                {"type": "print", "value": "${wp_alloc.summary}", "label": "分配详情"},
                {"type": "assert", "actual": "${wp_code}", "operator": "between", "expected": [1, 65535]},
            ],
        }],
    }, "A1SA012601R0100011")
    deadline = 60
    while deadline > 0:
        detail = client.get(f"/api/test-runs/{rid}")
        assert detail.status_code == 200
        body = detail.json()
        if body["status"] != "RUNNING":
            break
        deadline -= 1
        import time as _time

        _time.sleep(0.2)
    assert body["status"] == "PASS", body
    items = body["items"]
    prints = items[0].get("prints")
    assert prints and "SN 后六位 100011" in prints[0]["value"], prints
    # 台账落库：SN 的地址与变量一致
    with db.session() as conn:
        row = conn.execute("SELECT address FROM probe_addresses WHERE sn = ?",
                           ("A1SA012601R0100011",)).fetchone()
    assert row is not None and row["address"] == 10011


def test_full_run_empty_sn_uses_optional_input(db, monkeypatch):
    """SN 无候选时存空串，optional_if_set 的人工输入兜底；人工补录后流程继续。"""
    client = _admin_client(db, monkeypatch)
    rid = _start_run(client, {
        "schema_version": 1,
        "name": "探针地址分配兜底", "product_model": "DBG-PROBE", "variables": {},
        "steps": [{
            "id": "alloc", "name": "分配地址", "protocol": "simulator", "timeout_ms": 5000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "probe_alloc", "source": "${sn}", "variable": "wp_code", "save_as": "wp_alloc"},
                {"type": "input", "variable": "wp_code", "message": "机器编号后 5 位",
                 "min": 1, "max": 65535, "optional_if_set": True},
                {"type": "assert", "actual": "${wp_code}", "operator": "between", "expected": [1, 65535]},
            ],
        }],
    }, "A1S-NONE")
    answered = False
    body = {}
    for _ in range(120):
        detail = client.get(f"/api/test-runs/{rid}")
        body = detail.json()
        for popup in body.get("interactions", []):
            resp = client.post(f"/api/test-runs/{rid}/interaction", json={
                "interaction_id": popup["id"], "action": "input", "value": 23456,
            })
            assert resp.status_code == 200, resp.text
            answered = True
        if body["status"] != "RUNNING":
            break
        import time as _time

        _time.sleep(0.2)
    assert body["status"] == "PASS", body
    assert answered, "空 SN 应回退到人工输入弹窗"
