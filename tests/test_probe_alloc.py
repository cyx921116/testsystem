"""「探针地址分配」（probe_alloc）动作：R 后 7 位批次非零位+序列去一零推导候选，台账防重复、不共用。

规则（2026-12-23 确认）：SN 如 A1SA012601R0100017，R 后 7 位 `0100017` = 批次号 `01` + 产品序列号
`00017`；从批次取非零数字（01/10 都取 1），5 位序列号去掉一个 0 得 4 位（00017 → 0017），按顺序拼接
成 5 位地址 `10017`（批次 10 同理：1000017 → 10017）。同一 SN 复用其已登记且未被他占的安全地址；
不同 SN 撞号时从其它候选/补充组合/哈希/全段空闲地址里另选，绝不与其它 SN 共用地址。

覆盖：候选推导（去零、拼接、排除 0/0xFFFF 与 0x0A/0x0D/0x23 字节）、台账分配（复用/撞号避让不共用/
旧不安全或旧规则地址换新）、并发唯一、编译校验、正式运行写台账与变量、兜底免弹窗。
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
    """用户例子：0100017 批次 01 取 1 + 序列 00017 去一零 0017 → 10017；批次 10 的 1000017 也得 10017。"""
    assert _derive_probe_addr_candidates("A1SA012601R0100017") == [10017]
    assert _derive_probe_addr_candidates("A1SA012601R1000017") == [10017]
    assert _derive_probe_addr_candidates("A1SA012601R0100011") == [10011]


def test_candidates_multiple_zeros():
    """序列号不同位置去零得到不同候选时按去零位置去重排列；批次优先去掉其中的 0。"""
    assert _derive_probe_addr_candidates("A1SA012601R0101020") == [11020, 10120, 10102]
    assert _derive_probe_addr_candidates("A1SA012601R0102560") == [12560, 10256]


def test_candidates_filtered():
    """序列无 0、批次取位后超 65534、字节含 0x0A/0x0D/0x23、广播 65535 等被过滤。"""
    assert _derive_probe_addr_candidates("A1SA012601R0112345") == []        # 序列 12345 无 0 可去
    assert _derive_probe_addr_candidates("A1SA012601R0700017") == []        # 7 + 0017 = 70017 > 65534
    assert _derive_probe_addr_candidates("A1SA012601R0165535") == []        # 序列 65535 无 0 可去
    # 10019 = 0x2723，低字节 0x23('#') 会让接收端 S 帧提前截断，严格候选必须排除
    assert 10019 not in _derive_probe_addr_candidates("A1SA012601R0100019")
    assert _derive_probe_addr_candidates("A1SA012601R0100019") == []
    # 旧 mode 名兼容（内部统一按新规则）
    assert _derive_probe_addr_candidates("A1SA012601R0100017", "last6_drop_zero") == [10017]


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
    """不同 SN 主规则候选不重叠时各拿各的主候选地址。"""
    executor = TestExecutor(db)
    first = _alloc(executor, "A1SA012601R0100017")   # 主候选 [10017]
    assert first["value"] == "10017" and first["shared_with"] is None
    second = _alloc(executor, "A1SA012601R0100011")
    assert second["value"] == "10011" and second["shared_with"] is None


def test_alloc_never_shares_when_primary_taken(db):
    """主规则候选只有 10011 且已被另一 SN 占用：新 SN 另选空闲安全地址，绝不共用。"""
    executor = TestExecutor(db)
    with db.session() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO probe_addresses"
            " (sn, address, sn_tail, candidates_json, shared_with, station, run_id, updated_at)"
            " VALUES ('SN-A', 10011, '', '[]', NULL, '', '', '2026-12-21T00:00:00Z')"
        )
    result = _alloc(executor, "A1SA012601R0100011")
    assert result["value"] != "10011"
    assert result["shared_with"] is None
    assert 10000 <= int(result["value"]) <= 65534
    with db.session() as conn:
        addrs = [row[0] for row in conn.execute("SELECT address FROM probe_addresses").fetchall()]
    assert len(addrs) == len(set(addrs))


def test_alloc_never_duplicates_across_many_same_rule_sns(db):
    """20 台不同 SN 恰好推出同一主候选 10017：最终台账 20 个地址两两不同，同 SN 复测仍复用。"""
    executor = TestExecutor(db)
    sns = [f"LOT{i:03d}R0100017" for i in range(20)]
    values = [_alloc(executor, sn)["value"] for sn in sns]
    assert len(set(values)) == 20 and "10017" in values
    assert all(10000 <= int(v) <= 65534 for v in values)
    for sn, v in zip(sns, values):
        again = _alloc(executor, sn)
        assert again["value"] == v and again["reused"] is True


def test_alloc_empty_sn_falls_back(db):
    """SN 为空存空串不写台账；非空 SN 无去零候选时按哈希自动派生安全地址（无需人工输入）。"""
    executor = TestExecutor(db)
    empty = _alloc(executor, "")
    assert empty["value"] == "" and "SN 为空" in empty["summary"]
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM probe_addresses").fetchone()[0] == 0

    no_zero = _alloc(executor, "A1S-NO-R-DIGITS")
    assert 1 <= int(no_zero["value"]) <= 65534 and "哈希" in no_zero["summary"]
    again = _alloc(executor, "A1S-NO-R-DIGITS")
    assert again["value"] == no_zero["value"] and again["reused"] is True

    # 台账里旧的不安全地址（如含 0x23 的 10019）不应被复用，自动换新安全地址
    with db.session() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO probe_addresses "
            "(sn, address, sn_tail, candidates_json, shared_with, station, run_id, updated_at)"
            " VALUES ('A1SA0100019', 10019, '010019', '[]', NULL, '', '', '2026-12-23T00:00:00Z')"
        )
    healed = _alloc(executor, "A1SA0100019")
    assert int(healed["value"]) != 10019 and 1 <= int(healed["value"]) <= 65534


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
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_probe_alloc"}, json={"definition": definition})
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
    assert prints and "0100011" in prints[0]["value"] and "10011" in prints[0]["value"], prints
    # 台账落库：SN 的地址与变量一致
    with db.session() as conn:
        row = conn.execute("SELECT address FROM probe_addresses WHERE sn = ?",
                           ("A1SA012601R0100011",)).fetchone()
    assert row is not None and row["address"] == 10011


def test_full_run_no_zero_sn_auto_allocates_without_input(db, monkeypatch):
    """SN 无 R 后 7 位去零候选时由哈希兜底自动分配地址，optional_if_set 输入不弹窗。"""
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
    assert not answered, "非空 SN 已由哈希兜底自动分配地址，不应弹人工输入弹窗"
