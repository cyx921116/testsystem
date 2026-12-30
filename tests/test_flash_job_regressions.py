from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

import testsystem.flash_jobs as flash_jobs_module
from testsystem.comm_resources import RESOURCES, ResourceRegistry
from testsystem.config import data_dir
from testsystem.database import Database
from testsystem.flasher import (
    ExternalToolFlasher,
    FlashError,
    _record_log_paths,
    register_firmware,
)
from testsystem.flash_jobs import FlashJobManager
from testsystem.utils import utc_now


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    database = Database(tmp_path / "regressions.db")
    database.initialize()
    firmware = tmp_path / "reg_fw.bin"
    firmware.write_bytes(b"\x5A" * 512)
    register_firmware(firmware, version="1.0.0")
    RESOURCES.reset()
    manager = FlashJobManager(database, occupied_resources=lambda: {})
    manager.recover()
    yield manager
    manager.shutdown()
    RESOURCES.reset()


def wait_finished(manager: FlashJobManager, job_id: int, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        assert job is not None
        if job["status"] not in {"QUEUED", "RUNNING"}:
            return job
        time.sleep(0.03)
    raise AssertionError(f"任务 #{job_id} 未在时限内结束：{manager.get(job_id)}")


def wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("等待条件超时")


def insert_job(database: Database, sn: str, status: str = "QUEUED", **extra) -> int:
    now = utc_now()
    fields = {
        "profile": "测试",
        "backend": "simulator",
        "manual": 0,
        "config_json": "{}",
        "options_json": "{}",
        "firmware_name": "reg_fw.bin",
        "sn": sn,
        "status": status,
        "progress": 0,
        "message": "",
        "details_json": "{}",
        "created_at": now,
        "updated_at": now,
        **extra,
    }
    columns = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    with database.transaction() as connection:
        return int(connection.execute(
            f"INSERT INTO flash_jobs({columns}) VALUES ({marks})",
            tuple(fields.values()),
        ).lastrowid)


def test_history_orders_by_finished_time_then_id(env):
    insert_job(env._db, "H1", "FAIL", finished_at="2026-12-30T10:03:00+00:00", updated_at="2026-12-30T10:00:01+00:00")
    insert_job(env._db, "H2", "FAIL", finished_at="2026-12-30T10:01:00+00:00", updated_at="2026-12-30T10:00:03+00:00")
    insert_job(env._db, "H3", "FAIL", finished_at="2026-12-30T10:02:00+00:00", updated_at="2026-12-30T10:00:02+00:00")
    insert_job(env._db, "H4", "FAIL", finished_at="2026-12-30T10:03:00+00:00", updated_at="2026-12-30T10:03:00+00:00")
    assert [job["sn"] for job in env.history()] == ["H4", "H1", "H3", "H2"]
    assert [job["sn"] for job in env.history(limit=2)] == ["H4", "H1"]


def test_resource_registry_owner_id_and_try_bind():
    registry = ResourceRegistry()
    assert registry.bind("flashjob:1", "烧录任务1", ["serial:COM5", "jlink:local"]) is None
    assert registry.owner_id("serial:COM5") == "flashjob:1"
    assert registry.holder("serial:COM5") == "烧录任务1"
    assert registry.try_bind("flashjob:2", "烧录任务2", ["serial:COM6", "serial:COM5"]) is False
    assert registry.owner_id("serial:COM6") is None
    assert registry.try_bind("flashjob:2", "烧录任务2", ["serial:COM6"], extra_check=lambda: False) is False
    assert registry.owner_id("serial:COM6") is None
    assert registry.try_bind("flashjob:2", "烧录任务2", ["serial:COM6"]) is True
    registry.release("flashjob:1")
    assert registry.owner_id("serial:COM5") is None


class PortBlockingFlasher:
    def __init__(self, port: str, calls: list[str], releases: dict[str, threading.Event], sn_to_gate: dict[str, str]):
        self._key = f"serial:{port.upper()}"
        self._calls = calls
        self._releases = releases
        self._sn_to_gate = sn_to_gate

    def resource_keys(self) -> list[str]:
        return [self._key]

    def flash(self, request, on_progress=None):
        sn = request["sn"]
        self._calls.append(f"{sn}:start")
        if on_progress:
            on_progress(30, f"烧录 {sn}")
        gate = self._sn_to_gate.get(sn, sn)
        self._releases[gate].wait(timeout=15)
        self._calls.append(f"{sn}:end")
        return {
            "ok": True, "backend": "fake_serial", "firmware": {}, "message": f"{sn} 完成",
            "details": {}, "duration_ms": 10, "finished_at": utc_now(),
        }

    def close(self):
        pass


def test_same_serial_across_submits_queues_without_holding_parallel_slot(env, monkeypatch):
    calls: list[str] = []
    releases = {"SN-1": threading.Event(), "SN-2": threading.Event(), "SN-3": threading.Event()}

    def factory(backend, config):
        return PortBlockingFlasher(str(config.get("serialport") or "COM9"), calls, releases, {})

    monkeypatch.setattr(flash_jobs_module, "create_flasher", factory)
    env._db.save_setting("flash_job_parallel", 2)

    first = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "COM5"},
        "firmware": "reg_fw.bin", "sn": "SN-1",
    }], "ST", "op")[0]
    wait_until(lambda: env.get(first["id"])["status"] == "RUNNING")

    second = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "com5"},
        "firmware": "reg_fw.bin", "sn": "SN-2",
    }], "ST", "op")[0]
    wait_until(lambda: "排队等待" in (env.get(second["id"]) or {}).get("message", ""))
    second_job = env.get(second["id"])
    assert second_job["status"] == "QUEUED"
    assert "串口 COM5" in second_job["message"]
    assert env._active == 1

    other_port = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "COM6"},
        "firmware": "reg_fw.bin", "sn": "SN-3",
    }], "ST", "op")[0]
    releases["SN-3"].set()
    assert wait_finished(env, other_port["id"])["status"] == "OK"
    assert env.get(second["id"])["status"] == "QUEUED"

    releases["SN-1"].set()
    assert wait_finished(env, first["id"])["status"] == "OK"
    wait_until(lambda: env.get(second["id"])["status"] == "RUNNING")
    releases["SN-2"].set()
    assert wait_finished(env, second["id"])["status"] == "OK"
    same_port_calls = [entry for entry in calls if not entry.startswith("SN-3:")]
    assert same_port_calls == ["SN-1:start", "SN-1:end", "SN-2:start", "SN-2:end"]
    assert RESOURCES.owner_id("serial:COM5") is None
    assert env._active == 0


def test_cancel_while_waiting_for_same_serial_never_flashes(env, monkeypatch):
    calls: list[str] = []
    releases = {"SN-A": threading.Event()}

    def factory(backend, config):
        return PortBlockingFlasher("COM5", calls, releases, {})

    monkeypatch.setattr(flash_jobs_module, "create_flasher", factory)
    env._db.save_setting("flash_job_parallel", 4)
    first = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "COM5"},
        "firmware": "reg_fw.bin", "sn": "SN-A",
    }], "ST", "op")[0]
    wait_until(lambda: env.get(first["id"])["status"] == "RUNNING")
    second = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "COM5"},
        "firmware": "reg_fw.bin", "sn": "SN-B",
    }], "ST", "op")[0]
    wait_until(lambda: "排队等待" in (env.get(second["id"]) or {}).get("message", ""))
    assert env.cancel(second["id"])["status"] == "CANCELLED"
    releases["SN-A"].set()
    assert wait_finished(env, first["id"])["status"] == "OK"
    wait_until(lambda: second["id"] not in env._threads)
    assert calls == ["SN-A:start", "SN-A:end"]
    assert env.get(second["id"])["status"] == "CANCELLED"
    assert env._db.one("SELECT id FROM flash_records WHERE sn = 'SN-B'") is None
    assert RESOURCES.owner_id("serial:COM5") is None
    assert env._active == 0


def test_submit_rejects_manual_and_aging_occupied_resources(env):
    RESOURCES.bind("manual-1", "手动控制串口", ["serial:COM5"])
    with pytest.raises(FlashError, match="串口 COM5"):
        env.submit([{
            "backend": "flashmagic", "config": {"serialport": "COM5"}, "firmware": "reg_fw.bin",
        }], "ST", "op")
    RESOURCES.release("manual-1")

    env._occupied_resources = lambda: {"serial:COM5": "老化通道 1"}
    with pytest.raises(FlashError, match="老化通道"):
        env.submit([{
            "backend": "flashmagic", "config": {"serialport": "COM5"}, "firmware": "reg_fw.bin",
        }], "ST", "op")


def test_submit_releases_stale_owner_of_terminal_flash_job(env, monkeypatch):
    finished = insert_job(env._db, "OLD-DONE", "OK", finished_at=utc_now())
    RESOURCES.bind(f"flashjob:{finished}", "旧任务残留", ["serial:COM5"])
    assert RESOURCES.owner_id("serial:COM5") == f"flashjob:{finished}"

    class NullFlasher:
        def resource_keys(self):
            return ["serial:COM5"]

        def flash(self, request, on_progress=None):
            return {"ok": True, "backend": "flashmagic", "message": "ok", "details": {}}

        def close(self):
            pass

    orig = flash_jobs_module.create_flasher
    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: (
        NullFlasher() if backend == "flashmagic" else orig(backend, config)
    ))
    job = env.submit([{
        "backend": "flashmagic", "config": {"serialport": "COM5"}, "firmware": "reg_fw.bin",
    }], "ST", "op")[0]
    assert wait_finished(env, job["id"])["status"] == "OK"


def test_closing_worker_and_deferred_owner_are_not_force_released(env):
    job_id = insert_job(env._db, "CLOSING", "OK", finished_at=utc_now())
    owner = f"flashjob:{job_id}"
    RESOURCES.bind(owner, "收尾中的任务", ["serial:COM5"])
    env._threads[job_id] = threading.Thread(target=lambda: None)
    try:
        assert env._is_live_flash_owner(owner) is True
        assert env._release_stale_flash_owner("serial:COM5") is False
        assert RESOURCES.owner_id("serial:COM5") == owner
    finally:
        env._threads.pop(job_id, None)

    # 卡死后仍在后台运行的烧录子线程由 deferred owner 保护，不能按“数据库已终态”提前放锁
    env._deferred_owners.add(owner)
    try:
        assert env._release_stale_flash_owner("serial:COM5") is False
        assert RESOURCES.owner_id("serial:COM5") == owner
    finally:
        env._deferred_owners.discard(owner)
    assert env._release_stale_flash_owner("serial:COM5") is True
    assert RESOURCES.owner_id("serial:COM5") is None


@pytest.mark.parametrize("bad_timeout", ["abc", 0, -100, True])
def test_submit_rejects_non_positive_or_bad_config_timeout(env, bad_timeout):
    with pytest.raises(FlashError, match="timeout_ms"):
        env.submit([{
            "backend": "simulator",
            "config": {"step_delay_ms": 0, "timeout_ms": bad_timeout},
            "firmware": "reg_fw.bin",
        }], "ST", "op")


def test_options_timeout_extends_stall_watchdog(env, monkeypatch):
    class SlowSilentFlasher:
        def flash(self, request, on_progress=None):
            time.sleep(1.4)
            return {"ok": True, "backend": "simulator", "message": "慢但没卡死", "details": {}}

        def close(self):
            pass

        def resource_keys(self):
            return []

    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: SlowSilentFlasher())
    monkeypatch.setattr(flash_jobs_module, "_MIN_STALL_SECONDS", 0.5)
    env._db.save_setting("flash_stall_timeout_s", 0.5)
    job = env.submit([{
        "backend": "simulator", "config": {}, "firmware": "reg_fw.bin",
        "options": {"timeout_ms": 60000},
    }], "ST", "op")[0]
    assert wait_finished(env, job["id"], timeout=6)["status"] == "OK"


class ReturningFalseFlasher:
    def __init__(self, result):
        self._result = result

    def resource_keys(self):
        return []

    def flash(self, request, on_progress=None):
        if on_progress:
            on_progress(40, "写入中")
        return self._result

    def close(self):
        pass


def test_backend_result_ok_false_marks_fail_and_writes_failed_trace(env, monkeypatch):
    fake = ReturningFalseFlasher({
        "ok": False, "backend": "external_tool", "message": "烧录校验未通过",
        "details": {"returncode": 9, "verified": False, "extra": "ctx"}, "duration_ms": 20,
    })
    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: fake)
    job = env.submit([{
        "backend": "simulator", "config": {}, "firmware": "reg_fw.bin", "sn": "RET-FAIL",
    }], "ST", "op")[0]
    finished = wait_finished(env, job["id"])
    assert finished["status"] == "FAIL"
    assert finished["progress"] != 100
    assert "烧录校验未通过" in finished["message"]
    assert finished["details"]["returncode"] == 9
    assert finished["details"]["log_file"]
    records = env._db.all("SELECT * FROM flash_records WHERE sn = 'RET-FAIL'")
    assert len(records) == 1 and records[0]["ok"] == 0
    assert json.loads(records[0]["details_json"])["extra"] == "ctx"


def test_worker_early_config_exception_writes_failure_trace_once(env, monkeypatch):
    job_id = insert_job(env._db, "EARLY-ERR")

    def bad_config(job):
        raise FlashError("配置解析异常：bad json")

    monkeypatch.setattr(env, "_job_backend_config", bad_config)
    env._worker(job_id)
    job = env.get(job_id)
    assert job["status"] == "FAIL" and "配置解析异常" in job["message"]
    env._worker(job_id)
    rows = env._db.all("SELECT * FROM flash_records WHERE item_path = ?", (f"flash-job:{job_id}",))
    assert len(rows) == 1 and rows[0]["ok"] == 0


def test_success_trace_db_failure_keeps_ok_status(env, monkeypatch):
    fake = ReturningFalseFlasher({"ok": True, "backend": "simulator", "message": "硬件烧好了", "details": {"verified": True}})
    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: fake)

    def broken_insert(connection, record, sn=None):
        raise RuntimeError("模拟磁盘满无法写 flash_records")

    monkeypatch.setattr(flash_jobs_module, "_insert_flash_record_on_connection", broken_insert)
    job = env.submit([{
        "backend": "simulator", "config": {}, "firmware": "reg_fw.bin", "sn": "TRACE-ERR-OK",
    }], "ST", "op")[0]
    finished = wait_finished(env, job["id"])
    assert finished["status"] == "OK"
    assert finished["progress"] == 100
    assert finished["message"] == "硬件烧好了"
    assert "trace_error" in finished["details"]
    assert env._db.all("SELECT * FROM flash_records WHERE sn = 'TRACE-ERR-OK'") == []
    assert env._active == 0 and RESOURCES.holder("jlink:local") is None


def test_terminal_finalize_is_idempotent_for_flash_records(env):
    job_id = insert_job(env._db, "IDEM-1", "RUNNING", details_json=json.dumps({"started_at": utc_now()}))
    job = env.get(job_id)
    record = env._trace_record(job, True, "完成", 5, {"verified": True})
    assert env._finish(job_id, "OK", "完成", {"verified": True}, 5, record=record) is True
    assert env._finish(job_id, "OK", "完成", {"verified": True}, 5, record=record) is False
    env._fail(job_id, job, "迟到的失败", time.monotonic())
    rows = env._db.all("SELECT * FROM flash_records WHERE item_path = ?", (f"flash-job:{job_id}",))
    assert len(rows) == 1 and rows[0]["ok"] == 1
    assert env.get(job_id)["status"] == "OK"


def test_recover_resets_stopping_writes_only_running_trace_and_is_idempotent(env):
    running_id = insert_job(env._db, "REC-RUN", "RUNNING")
    queued_id = insert_job(env._db, "REC-QUE", "QUEUED")
    env.shutdown(wait=False)
    assert env._stopping is True
    env.recover()
    assert env._stopping is False
    assert env.get(running_id)["status"] == "FAIL"
    assert env.get(queued_id)["status"] == "FAIL"
    rec_rows = env._db.all("SELECT * FROM flash_records WHERE item_path = ?", (f"flash-job:{running_id}",))
    assert len(rec_rows) == 1 and rec_rows[0]["ok"] == 0
    assert env._db.all("SELECT * FROM flash_records WHERE item_path = ?", (f"flash-job:{queued_id}",)) == []
    env.recover()
    assert env._db.one("SELECT COUNT(*) AS n FROM flash_records WHERE item_path = ?", (f"flash-job:{running_id}",))["n"] == 1

    job = env.submit([{
        "backend": "simulator", "config": {"step_delay_ms": 0}, "firmware": "reg_fw.bin", "sn": "AFTER-REC",
    }], "ST", "op")[0]
    assert wait_finished(env, job["id"])["status"] == "OK"


def test_shutdown_uses_single_shared_join_deadline(env, monkeypatch):
    fake_now = [100.0]
    timeouts: list[float] = []

    class HangingThread:
        def join(self, timeout=None):
            timeouts.append(timeout)
            fake_now[0] += float(timeout or 0)

    monkeypatch.setattr(flash_jobs_module.time, "monotonic", lambda: fake_now[0])
    env._threads = {index: HangingThread() for index in range(32)}
    env.shutdown(wait=True)
    env._threads = {}
    assert timeouts
    assert all(0 <= timeout <= 15.0 for timeout in timeouts)
    assert sum(timeouts) <= 15.0 + 1e-6


def test_progress_never_regresses_and_late_callback_does_not_rebuild_state(env):
    job_id = insert_job(env._db, "PROG-1", "RUNNING", progress=0)
    env._tracked_jobs.add(job_id)
    env._last_progress[job_id] = time.monotonic()
    saver = env._progress_saver(job_id)
    saver(50, "到一半")
    saver(0, "回到零")
    assert env.get(job_id)["progress"] == 50

    env._db.execute("UPDATE flash_jobs SET status = 'FAIL' WHERE id = ?", (job_id,))
    with env._lock:
        env._tracked_jobs.discard(job_id)
        env._last_progress.pop(job_id, None)
    saver(80, "迟到进度")
    assert job_id not in env._last_progress
    assert env.get(job_id)["progress"] == 50


def test_stopping_cancels_queued_job_before_flash(env, monkeypatch):
    calls: list[str] = []

    class SpyFlasher:
        def resource_keys(self):
            return []

        def flash(self, request, on_progress=None):
            calls.append(request["sn"])
            return {"ok": True, "message": "ok"}

        def close(self):
            pass

    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: SpyFlasher())
    job_id = insert_job(env._db, "STOP-Q", "QUEUED")
    env._stopping = True
    env._worker(job_id)
    assert env.get(job_id)["status"] == "CANCELLED"
    assert calls == []
    assert env._active == 0


def test_record_log_paths_rejects_prefix_sibling_and_root_itself(env):
    root = Path(data_dir())
    (root / "logs").mkdir(exist_ok=True)
    evil_dir = root / "logs_evil"
    evil_dir.mkdir(exist_ok=True)
    evil_file = evil_dir / "a.log"
    evil_file.write_text("evil", encoding="utf-8")
    (root / "logs" / "ok.log").write_text("ok", encoding="utf-8")

    assert _record_log_paths(json.dumps({"log_file": "logs_evil/a.log"})) == []
    assert _record_log_paths(json.dumps({"log_file": "logs"})) == []
    assert _record_log_paths(json.dumps({"log_file": "logs/ok.log"})) == [(root / "logs" / "ok.log").resolve()]


def test_external_tool_close_terminates_running_child_process(env):
    flasher = ExternalToolFlasher({
        "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
        "serialport": "COM5",
    })
    assert flasher.resource_keys() == ["serial:COM5"]
    outcome: list[str] = []

    def run_flash():
        try:
            flasher.flash({"firmware": "reg_fw.bin"})
            outcome.append("unexpected-ok")
        except FlashError as exc:
            outcome.append(str(exc))

    thread = threading.Thread(target=run_flash, daemon=True)
    thread.start()
    wait_until(lambda: flasher._process is not None and flasher._process.poll() is None)
    process = flasher._process
    flasher.close()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert process is not None and process.poll() is not None
    assert outcome and outcome[0] != "unexpected-ok"
