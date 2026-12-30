"""终端同步：outbox 入队、推送确认、冲突处理、拉取应用与运行包打包。"""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.hubsync import ingest, master, outbox
from testsystem.hubsync import manager as hub_manager
from testsystem.hubsync.client import HubResponseError


@pytest.fixture()
def sync_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "edge.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.aging_manager, "db", database)
    RESOURCES.reset()
    yield database
    RESOURCES.reset()


def login(client: TestClient) -> None:
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200


def script_definition(name: str) -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "product_model": "DEMO",
        "variables": {},
        "steps": [{
            "id": "s1", "name": "示例项", "protocol": "simulator", "timeout_ms": 30000,
            "retries": 0, "on_fail": "stop",
            "actions": [{"type": "set", "variable": "v", "value": "1"}],
        }],
    }


def pending_rows(db: Database) -> list:
    return db.all("SELECT * FROM sync_outbox WHERE acked_at IS NULL ORDER BY id")


def test_script_create_update_delete_enqueues(sync_env):
    database = sync_env
    client = TestClient(app_module.app)
    login(client)
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_edge_sync"}, json={"definition": script_definition("同步流程")})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    row = database.one("SELECT uid, sync_state FROM scripts WHERE id = ?", (script_id,))
    assert row["uid"]
    assert row["sync_state"] == "pending"
    queued = pending_rows(database)
    assert len(queued) == 1 and queued[0]["kind"] == "master.flow"
    assert queued[0]["op"] == "upsert"
    assert json.loads(queued[0]["payload_json"])["uid"] == row["uid"]

    updated = client.put(f"/api/scripts/{script_id}", headers={"X-Change-Note": "Regression: test_edge_sync"}, json={"definition": script_definition("同步流程改")})
    assert updated.status_code == 200, updated.text
    queued = pending_rows(database)
    assert len(queued) == 1, "同一实体未发送前的多次编辑应合并为一行"
    assert queued[0]["edit_seq"] == 2
    assert json.loads(queued[0]["payload_json"])["name"] == "同步流程改"

    deleted = client.delete(f"/api/scripts/{script_id}")
    assert deleted.status_code == 200, deleted.text
    queued = pending_rows(database)
    assert len(queued) == 1
    assert queued[0]["op"] == "delete"


def test_product_station_crud_enqueues(sync_env):
    database = sync_env
    client = TestClient(app_module.app)
    login(client)

    created = client.post("/api/mes/products", json={"code": "P-1", "name": "产品一", "spec": "V1"})
    assert created.status_code == 201, created.text
    queued = pending_rows(database)
    assert len(queued) == 1 and queued[0]["kind"] == "master.product"

    client.put("/api/mes/products/P-1", json={"code": "P-1", "name": "产品一改", "spec": "V2"})
    queued = pending_rows(database)
    assert len(queued) == 1 and queued[0]["edit_seq"] == 2

    response = client.delete("/api/mes/products/P-1")
    assert response.status_code == 200, response.text
    queued = pending_rows(database)
    assert queued[0]["op"] == "delete"
    assert database.one("SELECT 1 FROM mes_products WHERE code = 'P-1'") is None


class FakeClient:
    """最小 Hub 客户端替身：记录调用并按脚本返回。"""

    def __init__(self, push_result=None, push_error=None, changes=None):
        self.push_result = push_result or {"revision": 5}
        self.push_error = push_error
        self.changes = changes or {"changes": [], "next_since": 0}
        self.calls = []

    def push_master(self, body):
        self.calls.append(("push", body))
        if self.push_error is not None:
            raise self.push_error
        return dict(self.push_result)

    def pull_changes(self, since, limit=200, wait=0.0):
        self.calls.append(("pull", since, wait))
        return dict(self.changes)

    def send_batch(self, kind, payload):
        self.calls.append(("batch", kind, payload))
        return {"ok": True}


def test_push_success_and_conflict(sync_env):
    database = sync_env
    database.execute(
        "INSERT INTO mes_products(code, name, spec, description, source, enabled, created_at, updated_at) "
        "VALUES ('P-1', '本地版', '', '', 'local', 1, '', '')"
    )
    with database.transaction() as connection:
        master.enqueue_product(connection, "P-1")
    row = outbox.claim_next(database, master.MASTER_KINDS)
    assert row is not None
    assert master.push_outbox_row(database, FakeClient(), row) == "ok"
    local = database.one("SELECT hub_revision, sync_state FROM mes_products WHERE code = 'P-1'")
    assert local["hub_revision"] == 5 and local["sync_state"] == "synced"

    # 冲突：服务端版本为准，本地载荷进 sync_conflicts
    database.execute("UPDATE mes_products SET name = '本地二版', sync_state = 'pending' WHERE code = 'P-1'")
    with database.transaction() as connection:
        master.enqueue_product(connection, "P-1")
    row = outbox.claim_next(database, master.MASTER_KINDS)
    remote = {
        "message": "主数据版本冲突",
        "remote": {
            "revision": 9,
            "payload": {"code": "P-1", "name": "服务端版", "spec": "", "description": "", "enabled": True},
        },
    }
    outcome = master.push_outbox_row(database, FakeClient(push_error=HubResponseError(409, "冲突", remote)), row)
    assert outcome == "conflict"
    local = database.one("SELECT name, hub_revision, sync_state FROM mes_products WHERE code = 'P-1'")
    assert local["name"] == "服务端版"
    assert local["hub_revision"] == 9 and local["sync_state"] == "synced"
    assert database.one("SELECT COUNT(*) AS n FROM sync_conflicts WHERE resolved_at IS NULL")["n"] == 1


def test_pull_applies_master_changes(sync_env):
    database = sync_env
    fake = FakeClient(
        changes={
            "changes": [
                {
                    "revision": 11,
                    "entity": "product",
                    "key": "P-9",
                    "op": "upsert",
                    "payload": {"code": "P-9", "name": "远端产品", "spec": "V9", "description": "", "enabled": True},
                },
                {
                    "revision": 12,
                    "entity": "station",
                    "key": "ST-9",
                    "op": "upsert",
                    "payload": {
                        "code": "ST-9", "name": "远端工站", "line": "L9", "station_type": "FCT",
                        "product_model": "P-9", "enabled": True,
                    },
                },
            ],
            "next_since": 12,
        }
    )
    applied = master.pull_and_apply(database, fake)
    assert applied == 2
    product = database.one("SELECT name, sync_mode FROM mes_products WHERE code = 'P-9'")
    assert product["name"] == "远端产品" and product["sync_mode"] == "hub"
    station = database.one("SELECT name, product_model FROM mes_stations WHERE code = 'ST-9'")
    assert station["name"] == "远端工站" and station["product_model"] == "P-9"
    assert master.get_state(database, "master_cursor", 0) == 12


def test_pull_passes_wait_and_remembers_latest_revision(sync_env):
    """长轮询：wait 原样传给客户端；服务端当前版本记在 latest_revision，状态页据此显示“本机 x / 服务端 y”。"""
    fake = FakeClient(changes={"changes": [], "next_since": 3, "latest": 7})
    assert master.pull_and_apply(sync_env, fake, wait=25) == 0
    assert fake.calls == [("pull", 0, 25)]
    assert master.get_state(sync_env, "master_cursor", 0) == 3
    assert master.get_state(sync_env, "latest_revision", 0) == 7


@pytest.mark.parametrize("storage_error", [False, True])
def test_run_bundle_enqueued_and_audit_flush(sync_env, monkeypatch, storage_error):
    if storage_error:
        def fail_write(*args):
            raise OSError("temporary spool error")

        monkeypatch.setattr(ingest, "write_bundle", fail_write)
    database = sync_env
    now = "2026-12-11T00:00:00.000Z"
    finished = "2026-12-11T00:01:00.000Z"
    script = database.one("SELECT * FROM scripts LIMIT 1")
    database.execute(
        "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
        ("SN-1", script["product_model"], now),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
            "operator, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("run_1", "SN-1", script["product_model"], script["id"], script["version"], script["definition_json"],
             "ST-A", "tester", "PASS", now, finished),
        )
        connection.execute(
            "INSERT INTO test_items(run_id, item_id, item_name, sequence, status) VALUES (?, ?, ?, ?, ?)",
            ("run_1", "i1", "测试项", 1, "PASS"),
        )
        connection.execute(
            "INSERT INTO reports(id, report_no, sn, run_id, product_model, station, operator, script_name, "
            "script_version, script_id, status, summary_json, report_json, started_at, finished_at, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("rep_1", "RPT-TEST-1", "SN-1", "run_1", script["product_model"], "ST-A", "tester",
             script["name"], script["version"], script["id"], "PASS", '{"passed":1}',
             '{"report_no":"RPT-TEST-1"}', now, finished, 60000),
        )
        assert ingest.enqueue_run(
            connection, database.path.parent, "run_1",
            report_no="RPT-TEST-1", report_status="PASS", summary={"passed": 1},
            report_json={"report_no": "RPT-TEST-1"},
        )
    queued = pending_rows(database)
    run_row = next(row for row in queued if row["kind"] == "run")
    if storage_error:
        # 重新打开数据库，确认无需进程内状态即可恢复发送。
        from types import SimpleNamespace
        reopened = Database(database.path)
        captured = []
        claimed = outbox.claim_next(reopened, ("run",))
        assert ingest.push_outbox_row(reopened, SimpleNamespace(send_run=captured.append), claimed, database.path.parent) == "ok"
        assert not pending_rows(reopened)
        bundle, = captured
    else:
        bundle = ingest.read_bundle(database.path.parent, run_row["payload_path"])
    assert bundle["run"]["id"] == "run_1"
    assert bundle["items"][0]["item_id"] == "i1"
    assert bundle["report"]["report_no"] == "RPT-TEST-1"

    # 审计日志按游标批量上行
    database.execute(
        "INSERT INTO audit_logs(created_at, username, role, action, target, detail_json, ip, status_code, success) "
        "VALUES (?, ?, '', ?, '', '{}', '', 200, 1)",
        (now, "admin", "登录"),
    )
    fake = FakeClient()
    assert ingest.flush_audit(database, fake, "ST-A") == 1
    assert fake.calls[-1][0] == "batch" and fake.calls[-1][1] == "audit"
    assert master.get_state(database, "audit_cursor", 0) >= 1


def test_report_state_waits_for_run_bundle(sync_env):
    """报告状态必须等对应的运行包送达：运行包还在队列里时状态事件不能被领取。"""
    database = sync_env
    with database.transaction() as connection:
        outbox.enqueue_bundle(connection, "run", "run_1", "sync-outbox/run_1.json.gz")
        ingest.enqueue_report_state(connection, "RPT-1", "delete", "run_1")

    run_row = outbox.claim_next(database, ("run",))
    assert run_row is not None and run_row["kind"] == "run"
    assert outbox.claim_next(database, ("report.state",)) is None

    outbox.ack(database, int(run_row["id"]))
    state_row = outbox.claim_next(database, ("report.state",))
    assert state_row is not None and state_row["kind"] == "report.state"


def test_finished_run_wakes_the_upload_thread_after_commit(sync_env):
    """测试收尾：报告事务提交后叫醒上传线程，实时看板不用等它下一轮巡检（最长 10 秒）。

    叫醒一定发生在提交之后——上传线程用另一个连接去领运行包，提交前叫醒会扑空。
    """
    database = sync_env
    queued_when_woken: list[int] = []

    def wake_ingest() -> None:
        queued_when_woken.append(len(pending_rows(database)))

    manager = hub_manager.SyncManager(lambda: database)
    manager.wake_ingest = wake_ingest  # type: ignore[method-assign]
    manager.start()
    try:
        now = "2026-12-11T00:00:00.000Z"
        script = database.one("SELECT * FROM scripts LIMIT 1")
        database.execute(
            "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
            ("SN-WAKE", script["product_model"], now),
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
                "operator, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("run_wake", "SN-WAKE", script["product_model"], script["id"], script["version"], script["definition_json"],
                 "ST-A", "tester", "PASS", now, now),
            )
            connection.execute(
                "INSERT INTO test_items(run_id, item_id, item_name, sequence, status) VALUES (?, ?, ?, ?, ?)",
                ("run_wake", "i1", "测试项", 1, "PASS"),
            )
        assert pending_rows(database) == []
        assert app_module.executor._finalize("run_wake")
        report = json.loads(database.one("SELECT report_json FROM reports WHERE run_id='run_wake'")[0])
        assert report["device_id"] == database.one("SELECT device_id FROM device_profile")[0]
        assert report["flow_uid"] == script["uid"]
        assert queued_when_woken == [1], "收尾后叫醒了一次，而且叫醒时运行包已经能被另一个连接看到"
        assert [row["kind"] for row in pending_rows(database)] == ["run"]
    finally:
        manager.stop()
    assert manager not in hub_manager._active, "停掉后不再被叫醒"


def test_upload_thread_wake_cannot_be_taken_by_another_sync_thread():
    """四个线程共用一个唤醒事件时，“有新数据”可能被正巧在睡的别的线程消耗掉；上传线程等在自己的事件上。"""
    manager = hub_manager.SyncManager(lambda: None)
    released = {"other": threading.Event(), "ingest": threading.Event()}

    def sleeper(name: str, event: threading.Event | None = None) -> None:
        manager._sleep(30, event)
        released[name].set()

    # 一个代表空闲的主数据 / 心跳线程，一个是上传线程
    threading.Thread(target=sleeper, args=("other",), daemon=True).start()
    threading.Thread(target=sleeper, args=("ingest", manager._wake_ingest), daemon=True).start()
    time.sleep(0.2)

    manager.wake_ingest()
    assert released["ingest"].wait(5), "上传线程立刻醒"
    assert not released["other"].wait(1), "别的线程不受影响，仍在睡"

    manager.wake()
    assert released["other"].wait(5), "页面点“立即同步”仍然叫醒所有线程"
    manager.stop()


class StationMissingClient:
    """send_run 一律被拒：工站还不在主数据里。"""

    def send_run(self, bundle):
        raise HubResponseError(409, "工站 STATION-01 不在主数据中，请先同步工站", {"code": "station_missing"})


def enqueue_cap_run(database, data_dir, run_id: str) -> str:
    with database.transaction() as connection:
        relative = ingest.write_bundle(data_dir, run_id, {"run": {"id": run_id, "station": "STATION-01"}})
        outbox.enqueue_bundle(connection, "run", run_id, relative)
    return relative


@pytest.mark.parametrize("rejected", [False, True])
def test_outbox_keeps_bundle_and_rolls_back_error_when_ack_fails(sync_env, monkeypatch, rejected):
    database = sync_env
    data_dir = database.path.parent
    relative = enqueue_cap_run(database, data_dir, "run_ack")
    row = outbox.claim_next(database, ingest.INGEST_KINDS)

    class Receiver:
        def send_run(self, bundle):
            if rejected:
                raise HubResponseError(409, "报告冲突", {"code": "run_station_conflict"})

    def interrupt_ack(*args):
        raise RuntimeError("确认失败")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "ack", interrupt_ack)
        with pytest.raises(RuntimeError, match="确认失败"):
            ingest.push_outbox_row(database, Receiver(), row, data_dir)
    assert (data_dir / relative).exists()
    assert not database.one("SELECT 1 FROM sync_errors")
    assert outbox.pending_counts(database)["run"] == 1
    assert ingest.push_outbox_row(database, Receiver(), row, data_dir) == ("error" if rejected else "ok")
    assert not (data_dir / relative).exists()
    assert database.one("SELECT COUNT(*) AS n FROM sync_errors")["n"] == int(rejected)
    assert "run" not in outbox.pending_counts(database)


def test_station_missing_retries_then_moves_to_errors(sync_env):
    """工站缺失：先退避重试，超过上限转「同步失败」让人工处理，不再无限刷 last_error。"""
    database = sync_env
    data_dir = database.path.parent
    relative = enqueue_cap_run(database, data_dir, "run_cap1")
    client = StationMissingClient()

    for _ in range(ingest.STATION_MISSING_MAX_TRIES - 1):
        row = outbox.claim_next(database, ingest.INGEST_KINDS)
        assert row is not None
        assert ingest.push_outbox_row(database, client, row, data_dir) == "retry"
        # 跳过退避等待：把下次重试时间拨回现在
        database.execute("UPDATE sync_outbox SET next_attempt_at = NULL WHERE acked_at IS NULL")
    assert master.get_state(database, "last_error_kind", "") == "rejected"

    row = outbox.claim_next(database, ingest.INGEST_KINDS)
    assert row is not None
    assert ingest.push_outbox_row(database, client, row, data_dir) == "error"
    # 队列清了、错误进「同步失败」、bundle 留着供重试
    assert "run" not in outbox.pending_counts(database)
    error = database.one("SELECT * FROM sync_errors WHERE resolved_at IS NULL")
    assert error["entity"] == "run" and "STATION-01" in error["message"]
    assert json.loads(error["payload_json"])["payload_path"] == relative
    assert (data_dir / relative).exists()

    manager = hub_manager.SyncManager(database)
    # 放弃：bundle 一并清掉
    manager.discard_error(int(error["id"]))
    assert database.one("SELECT 1 FROM sync_errors WHERE resolved_at IS NULL") is None
    assert not (data_dir / relative).exists()

    # 重试：按原路径重新排回 outbox（再走一遍到上限，确认重试链路完整）
    relative2 = enqueue_cap_run(database, data_dir, "run_cap2")
    for _ in range(ingest.STATION_MISSING_MAX_TRIES):
        row = outbox.claim_next(database, ingest.INGEST_KINDS)
        assert row is not None
        ingest.push_outbox_row(database, client, row, data_dir)
        database.execute("UPDATE sync_outbox SET next_attempt_at = NULL WHERE acked_at IS NULL")
    error2 = database.one("SELECT * FROM sync_errors WHERE resolved_at IS NULL")
    assert error2 is not None and json.loads(error2["payload_json"])["payload_path"] == relative2
    manager.retry_error(int(error2["id"]))
    queued = pending_rows(database)
    assert len(queued) == 1 and queued[0]["kind"] == "run" and queued[0]["payload_path"] == relative2


def test_last_error_kind_separates_unreachable_from_rejected(sync_env):
    """连接不上=「连接异常」；被主服务端拒绝=「同步被拒」；恢复沟通后提示清掉。"""
    database = sync_env
    manager = hub_manager.SyncManager(database)
    manager._mark_error("网络超时", "unreachable")
    assert manager.status()["last_error_kind"] == "unreachable"
    manager._rejected(HubResponseError(409, "工站 STATION-01 不在主数据中", {"code": "station_missing"}))
    status = manager.status()
    assert status["last_error_kind"] == "rejected" and "STATION-01" in status["last_error"]
    # 拉取成功说明连接是通的：错误提示不再成立
    manager.pull_once(FakeClient())
    assert manager.status()["last_error"] == ""


def test_line_concurrent_first_boot_has_one_identity(sync_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from testsystem.hubsync import hub_settings

    sync_env.execute("DELETE FROM device_profile")
    original = sync_env.one
    barrier = threading.Barrier(5)

    def read_once(sql, *args):
        row = original(sql, *args)
        if "FROM device_profile" in sql:
            barrier.wait(timeout=10)
        return row

    with monkeypatch.context() as patch:
        patch.setattr(sync_env, "one", read_once)
        with ThreadPoolExecutor(5) as pool:
            values = list(pool.map(lambda _: hub_settings.device_id(sync_env), range(5)))
    assert set(values) == {hub_settings.device_id(sync_env)}
