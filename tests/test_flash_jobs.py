from __future__ import annotations

import time

import pytest

from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.flasher import FlashError, register_firmware
from testsystem.flash_jobs import FlashJobManager


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立数据目录与库：固件仓、烧录通道、任务管理器各一套。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    database = Database(tmp_path / "jobs.db")
    database.initialize()
    firmware = tmp_path / "app_v9.9.9.bin"
    firmware.write_bytes(b"\x5A" * 512)
    register_firmware(firmware, version="9.9.9")
    RESOURCES.reset()
    manager = FlashJobManager(database, occupied_resources=lambda: {})
    manager.recover()
    yield manager
    manager.shutdown()
    RESOURCES.reset()


def wait_finished(manager: FlashJobManager, job_id: int, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        assert job is not None
        if job["status"] not in {"QUEUED", "RUNNING"}:
            return job
        time.sleep(0.05)
    raise AssertionError("任务没有在时限内结束")


def test_submit_runs_and_records(env):
    jobs = env.submit([{"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-A", "target": ""}], "STATION-1", "op1")
    assert len(jobs) == 1
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "OK"
    assert job["progress"] == 100
    assert "app_v9.9.9.bin" in job["message"]
    # 完成的任务同步写了一条 flash_records（run_id 为 NULL：手动烧录不关联测试运行）
    record = env._db.one("SELECT * FROM flash_records WHERE sn = 'SN-A'")
    assert record is not None
    assert record["ok"] == 1
    assert record["run_id"] is None
    assert record["item_path"] == f"flash-job:{jobs[0]['id']}"
    # 提交即钉住固件版本 ID：排队/执行期间登记新版本不偷换这一单要烧的内容
    job_row = env._db.one("SELECT * FROM flash_jobs WHERE sn = 'SN-A'")
    assert job_row["firmware_id"]
    assert job_row["firmware_sha256"] == record["firmware_sha256"]


def test_job_options_flow_through_submit_and_records(env):
    """行级烧录选项（擦除/校验/复位/超时）随任务落库，查询与失败留痕都用同一份。"""
    import json as _json

    jobs = env.submit([{
        "backend": "simulator", "config": {"step_delay_ms": 0},
        "firmware": "app_v9.9.9.bin", "sn": "SN-OPT", "target": "",
        # 只关校验 + 显式超时：erase/reset 没传，提交时补成默认 True
        "options": {"verify": False, "timeout_ms": 123456},
    }], "STATION-1", "op")
    job_row = env._db.one("SELECT * FROM flash_jobs WHERE sn = 'SN-OPT'")
    options = _json.loads(job_row["options_json"])
    assert options["verify"] is False
    assert options["erase"] is True and options["reset"] is True
    assert options["timeout_ms"] == 123456

    finished = wait_finished(env, jobs[0]["id"])
    assert finished["status"] == "OK", finished["message"]
    assert finished["options"]["verify"] is False and finished["options"]["timeout_ms"] == 123456

    # 失败留痕（无工具输出的资源冲突失败也走 request 构造）：这里直接验证查询口带出选项即可
    env._record_failure(env.get(jobs[0]["id"]), jobs[0]["id"], "串口被占用", 0)
    assert finished["options"] == env.get(jobs[0]["id"])["options"]


def test_job_without_options_defaults_to_empty(env):
    """没传 options 的任务：落库为默认选项（全 True、无显式超时），执行行为与旧行为一致。"""
    env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0}, "firmware": "app_v9.9.9.bin", "sn": "SN-NOPT", "target": ""}], "STATION-1", "op")
    import json as _json

    job_row = env._db.one("SELECT * FROM flash_jobs WHERE sn = 'SN-NOPT'")
    options = _json.loads(job_row["options_json"])
    assert options == {"erase": True, "verify": True, "reset": True}


def test_job_execution_resolves_pinned_version(env):
    """执行按提交时钉住的固件 ID 解析：当前版本已切到新版，跑的还是提交时那版。"""
    from pathlib import Path as _Path

    from testsystem.config import data_dir
    from testsystem.flasher import load_firmware_index, register_firmware

    # 同名固件登记新版本并成为当前版本
    source = _Path(data_dir()) / "app_v9.9.9.bin"
    source.write_bytes(b"\x99" * 256)
    register_firmware(source, version="10.0.0")
    index = {item["version"]: item for item in load_firmware_index()}
    old = index["9.9.9"]
    assert index["10.0.0"]["active"] is True

    # 手工造一条排队任务：钉住 9.9.9 的 ID（等于“提交发生在切版本之前”的快照）
    env._db.execute(
        "INSERT INTO flash_jobs(profile, backend, manual, config_json, firmware_name, firmware_id, "
        "firmware_version, firmware_sha256, sn, status, progress, message, details_json, created_at, updated_at) "
        "VALUES ('烧录台-simulator', 'simulator', 1, '{\"step_delay_ms\": 0}', 'app_v9.9.9.bin', ?, '9.9.9', ?, "
        "'SN-PIN', 'QUEUED', 0, '', '{}', '2026-12-13T00:00:00+00:00', '2026-12-13T00:00:00+00:00')",
        (old["id"], old["sha256"]),
    )
    job_row = env._db.one("SELECT * FROM flash_jobs WHERE sn = 'SN-PIN'")
    env._worker(int(job_row["id"]))

    finished = env.get(int(job_row["id"]))
    assert finished["status"] == "OK", finished["message"]
    record = env._db.one("SELECT * FROM flash_records WHERE sn = 'SN-PIN'")
    assert record["firmware_version"] == "9.9.9"
    assert record["firmware_sha256"] == old["sha256"]


def test_stage_log_saved_for_success_and_failure(env):
    """每次烧录落一份阶段时间线日志（文件名带烧录方式）：成败都存，含校验结论/失败原因。"""
    import json as _json
    import os

    from testsystem.config import data_dir

    # 成功：details.log_file 指向运行日志，内容含阶段时间线与校验结论
    jobs = env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0}, "firmware": "app_v9.9.9.bin", "sn": "SN-LOG1", "target": ""}], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "OK"
    log_file = (job["details"] or {}).get("log_file")
    assert log_file and "simulator" in log_file
    text = (data_dir() / log_file).read_text(encoding="utf-8")
    assert "烧录方式 simulator" in text
    assert "[OK ]" in text
    assert "[?? ] 该烧录方式未上报回读校验结论" in text
    # 追溯记录里同样带日志路径（报告中心可下载）
    record = env._db.one("SELECT * FROM flash_records WHERE sn = 'SN-LOG1'")
    assert _json.loads(record["details_json"]).get("log_file") == log_file

    # 失败：日志含 [FAIL] 与失败原因，记录同样带日志路径
    jobs2 = env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0, "fail_at_stage": "校验"},
                        "firmware": "app_v9.9.9.bin", "sn": "SN-LOG2", "target": ""}], "STATION-1", "op")
    job2 = wait_finished(env, jobs2[0]["id"])
    assert job2["status"] == "FAIL"
    log2 = job2["details"]["log_file"]
    text2 = (data_dir() / log2).read_text(encoding="utf-8")
    assert "[FAIL]" in text2 and "校验" in text2
    record2 = env._db.one("SELECT * FROM flash_records WHERE sn = 'SN-LOG2'")
    assert _json.loads(record2["details_json"]).get("log_file") == log2
    assert os.path.exists(data_dir() / log2)


def test_failed_records_keep_firmware_identity(env):
    """BUG-22：失败烧录记录同样带固件身份（任务行快照回填）——否则失败记录无法按固件
    分组追溯，Hub 的 by_firmware 统计少计失败、失败率被低估。"""
    jobs = env.submit([{
        "backend": "simulator", "config": {"step_delay_ms": 0, "fail_at_stage": "写入固件"},
        "firmware": "app_v9.9.9.bin", "sn": "SN-BUG22", "target": "",
    }], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "FAIL"
    record = env._db.one("SELECT * FROM flash_records WHERE sn = 'SN-BUG22'")
    assert record is not None and record["ok"] == 0
    assert record["firmware_name"] == "app_v9.9.9.bin"
    assert record["firmware_version"] == "9.9.9"
    assert record["firmware_sha256"]


def test_manual_backend_config_does_not_touch_channels(env):
    """烧录台行内直接选“烧录方式 + 参数”：任务自带 config，不新增/改写命名通道。"""
    before = env._db.setting("flasher_profiles")
    jobs = env.submit([{
        "backend": "simulator",
        "config": {"step_delay_ms": 0},
        "firmware": "app_v9.9.9.bin",
        "sn": "SN-MANUAL",
    }], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "OK"
    assert job["backend"] == "simulator"
    assert job["profile"].startswith("烧录台-simulator")
    assert env._db.setting("flasher_profiles") == before


def test_manual_job_requires_serial_port(env):
    """串口只在提交时选：手动任务的后端是串口类却没带串口，提交直接拒绝。"""
    with pytest.raises(FlashError, match="未选择串口"):
        env.submit([{
            "backend": "flashmagic",
            "config": {"device": "LPC1768"},
            "firmware": "app_v9.9.9.bin",
        }], "STATION-1", "op")


def test_product_model_flows_through_jobs_and_records(env):
    """产品主索引：提交带 product_model → 任务与追溯记录都带；固件产品不一致 422 拒绝；通用固件放行。"""
    import json as _json
    from pathlib import Path as _Path

    from testsystem.config import data_dir
    from testsystem.flasher import register_firmware as _register

    # 登记一个绑定产品的固件（A1S）和一个通用固件
    a1s = env._db and (_Path(data_dir()) / "fw_a1s.bin")
    a1s.write_bytes(b"" * 64)
    _register(a1s, version="2.0", product_model="A1S")
    generic = _Path(data_dir()) / "fw_generic.bin"
    generic.write_bytes(b"" * 64)
    _register(generic, version="2.0")

    # 1) 提交选了产品 + 产品固件：任务与记录都带 product_model
    jobs = env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0},
                        "firmware": "fw_a1s.bin", "sn": "PROD-A", "product_model": "A1S"}], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "OK"
    assert job["product_model"] == "A1S"
    record = env._db.one("SELECT * FROM flash_records WHERE sn = 'PROD-A'")
    assert _json.loads(record["details_json"]) is not None
    assert record["product_model"] == "A1S"

    # 2) 通用固件 + 选了产品：放行，产品随任务记录
    jobs2 = env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0},
                         "firmware": "fw_generic.bin", "sn": "PROD-B", "product_model": "A1S"}], "STATION-1", "op")
    job2 = wait_finished(env, jobs2[0]["id"])
    assert job2["status"] == "OK" and job2["product_model"] == "A1S"

    # 3) 固件登记了别的产品、提交选了不一致的产品：拒绝
    with pytest.raises(FlashError, match="不一致"):
        env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0},
                     "firmware": "fw_a1s.bin", "sn": "PROD-C", "product_model": "DEMO-100"}], "STATION-1", "op")

    # 4) 没选产品、固件有产品：按固件的产品落库
    jobs4 = env.submit([{"backend": "simulator", "config": {"step_delay_ms": 0},
                         "firmware": "fw_a1s.bin", "sn": "PROD-D"}], "STATION-1", "op")
    job4 = wait_finished(env, jobs4[0]["id"])
    assert job4["product_model"] == "A1S"
    record4 = env._db.one("SELECT * FROM flash_records WHERE sn = 'PROD-D'")
    assert record4["product_model"] == "A1S"


def test_manual_jobs_same_serial_port_rejected(env):
    """同一批里两行选了同一个串口：同串口一次只能烧一台。"""
    with pytest.raises(FlashError, match="两次"):
        env.submit([
            {"backend": "flashmagic", "config": {"serialport": "COM9"}, "firmware": "app_v9.9.9.bin"},
            {"backend": "flashmagic", "config": {"serialport": "COM9"}, "firmware": "app_v9.9.9.bin"},
        ], "STATION-1", "op")


def test_batch_parallel_two_simulator_channels(env):
    database = env._db
    database.save_setting("flasher_profiles", {
        "default": "工位1",
        "profiles": [
            {"name": "工位1", "backend": "simulator", "config": {"step_delay_ms": 100}},
            {"name": "工位2", "backend": "simulator", "config": {"step_delay_ms": 100}},
        ],
    })
    jobs = env.submit([
        {"profile": "工位1", "firmware": "app_v9.9.9.bin", "sn": "SN-1", "target": ""},
        {"profile": "工位2", "firmware": "app_v9.9.9.bin", "sn": "SN-2", "target": ""},
    ], "STATION-1", "op")
    results = [wait_finished(env, job["id"]) for job in jobs]
    assert all(job["status"] == "OK" for job in results)
    assert all(job["details"]["duration_ms"] >= 0 for job in results)


def test_duplicate_channel_in_batch_rejected(env):
    with pytest.raises(FlashError, match="两次"):
        env.submit([
            {"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-1", "target": ""},
            {"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-2", "target": ""},
        ], "STATION-1", "op")


def test_missing_firmware_rejected(env):
    with pytest.raises(FlashError, match="未登记"):
        env.submit([{"profile": "default", "firmware": "no_such.bin"}], "STATION-1", "op")


def test_unknown_profile_rejected(env):
    with pytest.raises(FlashError, match="烧录通道"):
        env.submit([{"profile": "不存在", "firmware": "app_v9.9.9.bin"}], "STATION-1", "op")


def test_cancel_queued_only(env, monkeypatch):
    """并行上限 1：第一个在跑不能取消，第二个还在排队可以取消。

    用可控的“阻塞式烧录器”代替慢速仿真：第一个任务一直 RUNNING 直到测试放行，
    第二个稳定 QUEUED——不再依赖机器快慢，CI 上不会因为第一个提前跑完而偶发失败。
    """
    import threading

    import testsystem.flash_jobs as flash_jobs_module

    release = threading.Event()

    class BlockingFlasher:
        def flash(self, request, on_progress=None):
            if on_progress:
                on_progress(20, "等待测试放行")
            release.wait(timeout=20)
            return {"ok": True, "backend": "simulator", "firmware": {}, "message": "烧录完成",
                    "details": {}, "duration_ms": 100, "finished_at": "2026-12-08T00:00:00Z"}

        def close(self):
            pass

        def resource_keys(self):
            return []

    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: BlockingFlasher())
    env._db.save_setting("flasher_profiles", {
        "default": "阻塞",
        "profiles": [{"name": "阻塞", "backend": "simulator", "config": {}}],
    })
    env._db.save_setting("flash_job_parallel", 1)

    running = env.submit([{"profile": "阻塞", "firmware": "app_v9.9.9.bin", "sn": "SN-1", "target": ""}], "STATION-1", "op")[0]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and env.get(running["id"])["status"] == "QUEUED":
        time.sleep(0.02)
    assert env.get(running["id"])["status"] == "RUNNING"

    queued = env.submit([{"profile": "阻塞", "firmware": "app_v9.9.9.bin", "sn": "SN-2", "target": ""}], "STATION-1", "op")[0]
    assert env.get(queued["id"])["status"] == "QUEUED"

    cancelled = env.cancel(queued["id"])
    assert cancelled["status"] == "CANCELLED"
    with pytest.raises(FlashError, match="不支持中途取消"):
        env.cancel(running["id"])

    release.set()
    assert wait_finished(env, running["id"])["status"] == "OK"


def blocking_flasher(calls: list[str], release):
    """占着不放、直到测试放行的烧录器：把烧过的 SN 记进 calls。"""
    import threading

    class BlockingFlasher:
        def flash(self, request, on_progress=None):
            calls.append(request["sn"])
            if on_progress:
                on_progress(20, "等待测试放行")
            release.wait(timeout=20)
            return {"ok": True, "backend": "simulator", "firmware": {}, "message": "烧录完成",
                    "details": {}, "duration_ms": 100, "finished_at": "2026-12-08T00:00:00Z"}

        def close(self):
            pass

        def resource_keys(self):
            return []

    return lambda backend, config: BlockingFlasher()


def wait_worker_exit(manager: FlashJobManager, job_id: int, timeout: float = 5.0) -> None:
    """等某个任务的执行线程退出（线程退出时会把自己从登记表里摘掉）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and job_id in manager._threads:
        time.sleep(0.02)
    assert job_id not in manager._threads, "任务的执行线程没有退出"


def queued_behind_a_running_job(env, monkeypatch, calls: list[str], release) -> tuple[dict, dict]:
    """并行上限 1：第一个任务占着唯一的槽位不放，第二个稳定在排队。返回（运行中的任务，排队中的任务）。"""
    import testsystem.flash_jobs as flash_jobs_module

    monkeypatch.setattr(flash_jobs_module, "create_flasher", blocking_flasher(calls, release))
    env._db.save_setting("flasher_profiles", {
        "default": "阻塞",
        "profiles": [{"name": "阻塞", "backend": "simulator", "config": {}}],
    })
    env._db.save_setting("flash_job_parallel", 1)
    item = {"profile": "阻塞", "firmware": "app_v9.9.9.bin", "target": ""}
    running = env.submit([{**item, "sn": "SN-A"}], "STATION-1", "op")[0]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and env.get(running["id"])["status"] == "QUEUED":
        time.sleep(0.02)
    assert env.get(running["id"])["status"] == "RUNNING"
    queued = env.submit([{**item, "sn": "SN-B"}], "STATION-1", "op")[0]
    assert env.get(queued["id"])["status"] == "QUEUED"
    return running, queued


def test_cancelled_queued_job_is_never_flashed(env, monkeypatch):
    """排队中被取消的任务不能被执行：以前只在开跑前看一眼状态，等到槽位后不管三七二十一就烧了——
    操作员以为取消了，板子其实被烧了，还不留烧录记录。"""
    import threading

    calls: list[str] = []
    release = threading.Event()
    running, queued = queued_behind_a_running_job(env, monkeypatch, calls, release)
    assert env.cancel(queued["id"])["status"] == "CANCELLED"

    release.set()
    assert wait_finished(env, running["id"])["status"] == "OK"
    wait_worker_exit(env, queued["id"])
    assert calls == ["SN-A"], "取消了的任务不能再烧"
    assert env.get(queued["id"])["status"] == "CANCELLED"
    assert env._db.one("SELECT id FROM flash_records WHERE sn = 'SN-B'") is None


def test_cancelled_job_stops_waiting_for_a_slot(env, monkeypatch):
    """排队中被取消的任务不再占着线程等槽位：前面的任务还在跑，它的执行线程就该退出。"""
    import threading

    calls: list[str] = []
    release = threading.Event()
    running, queued = queued_behind_a_running_job(env, monkeypatch, calls, release)
    assert env.cancel(queued["id"])["status"] == "CANCELLED"

    wait_worker_exit(env, queued["id"])  # SN-A 还占着唯一的槽位
    assert env.get(running["id"])["status"] == "RUNNING"
    release.set()
    assert wait_finished(env, running["id"])["status"] == "OK"
    assert calls == ["SN-A"]


def test_cancel_landing_just_before_the_flash_is_honoured(env, monkeypatch):
    """取消落在“拿到槽位、查过状态”之后、“改成执行中”之前：开烧前的那次原子抢占会落空，不能烧。"""
    import threading

    import testsystem.flash_jobs as flash_jobs_module

    calls: list[str] = []
    release = threading.Event()
    release.set()
    monkeypatch.setattr(flash_jobs_module, "create_flasher", blocking_flasher(calls, release))
    resolve_config = env._job_backend_config

    def cancel_right_after_the_status_check(job):
        backend, config = resolve_config(job)
        env.cancel(job["id"])  # 操作员恰好在这一刻点了取消
        return backend, config

    monkeypatch.setattr(env, "_job_backend_config", cancel_right_after_the_status_check)
    job = env.submit([{"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-RACE", "target": ""}], "STATION-1", "op")[0]
    assert wait_finished(env, job["id"])["status"] == "CANCELLED"
    assert calls == [], "抢占落空的任务不能烧"
    assert env._db.one("SELECT id FROM flash_records WHERE sn = 'SN-RACE'") is None


def test_cancel_reports_failure_when_the_job_has_just_started(env, monkeypatch):
    """读出来还在排队、改状态那一刻任务已经开跑：取消要如实报“已在执行”，不能报成取消成功。"""
    from testsystem.utils import utc_now

    now = utc_now()
    with env._db.transaction() as connection:
        job_id = int(connection.execute(
            "INSERT INTO flash_jobs(profile, backend, firmware_name, sn, status, progress, message, details_json, "
            "created_at, updated_at) VALUES ('default', 'simulator', 'app_v9.9.9.bin', 'SN-START', 'QUEUED', 0, '', '{}', ?, ?)",
            (now, now),
        ).lastrowid)
    real_get = env.get

    def get_then_start(target: int):
        row = real_get(target)
        env._db.execute("UPDATE flash_jobs SET status = 'RUNNING' WHERE id = ?", (target,))  # worker 恰好在此时开烧
        return row

    monkeypatch.setattr(env, "get", get_then_start)
    with pytest.raises(FlashError, match="已在执行"):
        env.cancel(job_id)
    assert real_get(job_id)["status"] == "RUNNING"


def test_recover_marks_interrupted(env):
    now = "2026-12-08T00:00:00+00:00"
    env._db.execute(
        "INSERT INTO flash_jobs(profile, backend, firmware_name, sn, status, progress, message, details_json, "
        "created_at, updated_at) VALUES ('default', 'simulator', 'app_v9.9.9.bin', '', 'RUNNING', 40, '', '{}', ?, ?)",
        (now, now),
    )
    env.recover()
    row = env._db.one("SELECT status, message FROM flash_jobs")
    assert row["status"] == "FAIL"
    assert "中断" in row["message"]


def test_history_and_active_split(env):
    jobs = env.submit([{"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-H", "target": ""}], "STATION-1", "op")
    wait_finished(env, jobs[0]["id"])
    assert env.active() == []
    history = env.history()
    assert [job["id"] for job in history] == [jobs[0]["id"]]
    assert history[0]["details"]["duration_ms"] >= 0


def test_failed_job_keeps_tool_output_details(env, tmp_path):
    """厂商工具失败：任务消息只留一行摘要，完整输出进 details（页面「详情」展开）。"""
    import sys

    stub = tmp_path / "fail_tool.py"
    stub.write_text(
        "import sys\nprint('line one')\nprint('boom in tool')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    env._db.save_setting("flasher_profiles", {
        "default": "外部",
        "profiles": [{"name": "外部", "backend": "external_tool",
                      "config": {"command": f'"{sys.executable}" "{stub}"', "timeout_ms": 30000}}],
    })
    jobs = env.submit([{"profile": "外部", "firmware": "app_v9.9.9.bin", "sn": "SN-X", "target": ""}], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"])
    assert job["status"] == "FAIL"
    assert "\n" not in job["message"]  # 一行摘要，历史表格不会被撑爆
    assert "boom in tool" in job["message"]
    assert "boom in tool" in job["details"]["output_tail"]
    assert job["details"]["returncode"] == 3


def test_fail_summarizes_multiline_message(env):
    """兜底：后端漏了摘要、消息带多行时，_fail 压成一行并把原始尾部存进 details。"""
    now = "2026-12-08T00:00:00+00:00"
    env._db.execute(
        "INSERT INTO flash_jobs(profile, backend, firmware_name, sn, status, progress, message, details_json, "
        "created_at, updated_at) VALUES ('default', 'simulator', 'app_v9.9.9.bin', '', 'RUNNING', 40, '', '{}', ?, ?)",
        (now, now),
    )
    row = dict(env._db.one("SELECT * FROM flash_jobs"))
    env._fail(row["id"], row, "开始烧录\nERROR: boom happened\n后续输出", time.monotonic())
    job = env.get(row["id"])
    assert job["status"] == "FAIL"
    assert "\n" not in job["message"]
    assert "boom happened" in job["message"]
    assert "boom happened" in job["details"]["log_tail"]


def test_stalled_backend_is_failed_by_watchdog(env, monkeypatch):
    """厂商库/工具卡死（长时间没有进度回调）：看门狗断开烧录器并把任务判失败，不留 RUNNING。"""
    import testsystem.flash_jobs as flash_jobs_module

    class HangingFlasher:
        def __init__(self) -> None:
            self.closed = False

        def flash(self, request, on_progress=None):
            if on_progress:
                on_progress(10, "开始烧录")  # 只有最开始一次进度，之后卡住
            time.sleep(5)
            return {}

        def close(self) -> None:
            self.closed = True

        def resource_keys(self) -> list[str]:
            return []

    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: HangingFlasher())
    monkeypatch.setattr(flash_jobs_module, "_MIN_STALL_SECONDS", 0.3)
    env._db.save_setting("flash_stall_timeout_s", 0.3)

    started = time.monotonic()
    jobs = env.submit([{"profile": "default", "firmware": "app_v9.9.9.bin", "sn": "SN-HANG", "target": ""}],
                      "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"], timeout=12)
    assert job["status"] == "FAIL"
    assert "卡死" in job["message"]
    assert time.monotonic() - started < 8


def test_stuck_flash_fails_and_late_progress_cannot_overwrite(env, monkeypatch):
    """工具卡死：卡死检测判 FAIL + 留一条失败记录；之后迟到的进度不能把状态/消息改回去。"""
    import testsystem.flash_jobs as flash_jobs_module

    class HangingFlasher:
        def flash(self, request, on_progress=None):
            time.sleep(5)
            if on_progress:
                on_progress(90, "迟到的进度")  # 卡死判定后子线程苏醒：不能覆盖 FAIL
            return {"ok": True, "backend": "simulator", "firmware": {}, "message": "迟到的成功",
                    "details": {}, "duration_ms": 5000, "finished_at": "2026-12-08T00:00:00Z"}

        def close(self):
            pass

        def resource_keys(self):
            return []

    env._db.save_setting("flasher_profiles", {
        "default": "卡死",
        "profiles": [{"name": "卡死", "backend": "simulator", "config": {}}],
    })
    env._db.save_setting("flash_stall_timeout_s", 1)
    monkeypatch.setattr(flash_jobs_module, "_MIN_STALL_SECONDS", 1.0)
    monkeypatch.setattr(flash_jobs_module, "create_flasher", lambda backend, config: HangingFlasher())

    jobs = env.submit([{"profile": "卡死", "firmware": "app_v9.9.9.bin", "sn": "SN-STUCK", "target": ""}], "STATION-1", "op")
    job = wait_finished(env, jobs[0]["id"], timeout=20)
    assert job["status"] == "FAIL"
    assert "卡死" in job["message"]

    time.sleep(6)  # 等卡住的子线程苏醒并尝试写进度/成功结果
    after = env.get(jobs[0]["id"])
    assert after["status"] == "FAIL"
    assert "卡死" in after["message"]  # 迟到进度没有覆盖收尾消息
    record = env._db.one("SELECT ok FROM flash_records WHERE sn = 'SN-STUCK'")
    assert record is not None and record["ok"] == 0
