"""长操作进度上报：SD 卡文件上传按帧、TF 卡整包按字节、机器固件升级分段；执行器与手动会话把进度转交给页面。

进度是给页面画进度条用的（生产页写进测试项 message，手动页走会话快照），所以断言的是：
百分比从 0 单调走到 100、阶段说明可读、回调出错不影响设备操作、没挂回调时一切照旧。
"""
from __future__ import annotations

import zipfile
from collections import deque
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from testsystem.carvera import (
    CMD_STATUS,
    PTYPE_CTRL_MULTI,
    PTYPE_FILE_DATA,
    PTYPE_FILE_END,
    PTYPE_FILE_MD5,
    PTYPE_FILE_START,
    PTYPE_FILE_VIEW,
    CarveraFrame,
    parse_frame,
)
from testsystem import executor as executor_module
from testsystem.manual_session import ManualCarveraSession
from testsystem.protocols import ProtocolError, create_protocol


class _UploadIO:
    """按固件 Player.cpp 的 upload 流程应答的假设备：逐帧索取，收齐回 0xB4。"""

    def __init__(self) -> None:
        self.inbound: deque[CarveraFrame] = deque()
        self.total_frames = 0

    def write(self, raw: bytes) -> None:
        frame = parse_frame(raw, "xmodem")
        if frame.type in (PTYPE_FILE_START, PTYPE_CTRL_MULTI) and frame.text.startswith("upload "):
            return
        if frame.type == PTYPE_FILE_MD5:
            self.inbound.append(CarveraFrame(PTYPE_FILE_VIEW, b"ok"))
            return
        if frame.type == PTYPE_FILE_VIEW:
            self.total_frames = int.from_bytes(frame.payload[:4], "big")
            self.inbound.append(CarveraFrame(PTYPE_FILE_DATA, (1).to_bytes(4, "big")))
            return
        if frame.type == PTYPE_FILE_DATA:
            seq = int.from_bytes(frame.payload[:4], "big")
            if seq < self.total_frames:
                self.inbound.append(CarveraFrame(PTYPE_FILE_DATA, (seq + 1).to_bytes(4, "big")))
            else:
                self.inbound.append(CarveraFrame(PTYPE_FILE_END, b"ok"))


def _make_protocol(fake_io: _UploadIO | None = None, transport: str = "simulator") -> Any:
    proto = create_protocol("carvera", {"transport": transport, "timeout_ms": 3000, "file_frame_size": 64})
    proto._variant = "xmodem"
    # 进度限频关掉：每一次百分比变化都要报到，断言才看得到中间值
    proto.PROGRESS_MIN_INTERVAL_S = 0.0
    if fake_io is not None:
        proto.connect = lambda: None  # type: ignore[method-assign]
        proto._io = fake_io
        proto._drain_stale_frames = lambda: None
        proto._require_not_halted = lambda *args, **kwargs: None
        proto.TRANSFER_START_DELAY_S = 0.0
        proto._settle_after_abort = lambda: None

        def fake_wait_frame(deadline, quiet=False):
            if fake_io.inbound:
                return fake_io.inbound.popleft()
            raise ProtocolError(proto.TIMEOUT_MESSAGE)

        proto._wait_frame = fake_wait_frame  # type: ignore[method-assign]
    return proto


class _Recorder:
    """收下进度回调的（百分比, 说明）序列。"""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def __call__(self, percent: int, message: str) -> None:
        self.calls.append((percent, message))

    @property
    def percents(self) -> list[int]:
        return [percent for percent, _ in self.calls]


def _assert_walks_to_100(percent_list: list[int]) -> None:
    assert percent_list[0] == 0, percent_list
    assert percent_list[-1] == 100, percent_list
    assert percent_list == sorted(percent_list), percent_list
    assert any(0 < value < 100 for value in percent_list), percent_list


def _write_upload_source(folder: Path) -> Path:
    local = folder / "led.nc"
    local.write_bytes(b"G21\nG90\n" + (b"G1 X120 Y80 F2000\n" * 40))
    return local


# ---------- 单文件上传：按帧 ----------


def test_upload_file_reports_frame_progress(tmp_path: Path) -> None:
    local = _write_upload_source(tmp_path)
    proto = _make_protocol(_UploadIO())
    recorder = _Recorder()
    proto.set_progress_reporter(recorder)

    proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/led.nc", "timeout_ms": 2000})

    _assert_walks_to_100(recorder.percents)
    assert recorder.calls[0][1] == "上传 /sd/gcodes/led.nc：0/12 帧"  # 725 字节 ÷ 64 字节一帧 = 12 帧
    assert "设备已确认收齐" in recorder.calls[-1][1]


def test_progress_reporter_errors_do_not_break_upload(tmp_path: Path) -> None:
    """回调只是给人看的：页面那边出了错，设备操作照常做完。"""
    local = _write_upload_source(tmp_path)
    proto = _make_protocol(_UploadIO())

    def boom(percent: int, message: str) -> None:
        raise RuntimeError("页面挂了")

    proto.set_progress_reporter(boom)
    result = proto.execute("upload_file", {"local_path": str(local), "path": "/sd/gcodes/led.nc", "timeout_ms": 2000})
    assert result["size"] == local.stat().st_size
    assert result["frames"] == 12


def test_upload_without_reporter_reports_nothing(tmp_path: Path) -> None:
    proto = _make_protocol(_UploadIO())
    proto.report_progress(50, "没人听")
    result = proto.execute("upload_file", {"local_path": str(_write_upload_source(tmp_path)), "path": "/sd/led.nc", "timeout_ms": 2000})
    assert result["size"] > 0


# ---------- TF 卡整包：按字节算整体百分比 ----------


def test_tfcard_bundle_reports_overall_byte_progress(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "A1SATC-TFcard-test.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("config.txt", b"a" * 100)
        archive.writestr("x.nc", b"b" * 300)
    proto = _make_protocol()
    recorder = _Recorder()
    proto.set_progress_reporter(recorder)

    def fake_upload(params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        for percent in (0, 50, 100):
            proto.report_progress(percent, f"上传 {params['path']}：{percent}%")
        return {"size": Path(str(params["local_path"])).stat().st_size}

    monkeypatch.setattr(proto, "_upload_file", fake_upload)
    result = proto._upload_tfcard_bundle({"bundle": str(bundle), "timeout_ms": 60000}, 60000)

    assert result["files"] == 2
    # 两个文件 100 / 300 字节：第一个文件走到一半是 12%、传完 25%；第二个文件从 25% 起步
    # （每个文件开传都报一次，页面能换上新的文件名）、一半 62%；最后一个文件核对了字节数之前
    # 最多报到 99，核对完才报 100
    assert recorder.percents == [0, 0, 12, 25, 25, 62, 99, 100]
    assert "共 2 个文件、400 字节" in recorder.calls[0][1]
    assert any("（2/2）x.nc" in message for _, message in recorder.calls)
    assert recorder.calls[-1][1] == "已上传 2/2 个文件（400 字节）"
    # 整包传完，内层的换算回调要摘干净，之后的操作直接报给外层
    assert proto._progress_reporter is recorder


# ---------- 机器固件升级：传包 → 刷 ESP32 → 刷 LPC → 重启复核 ----------


def _upgrade_package(folder: Path) -> Path:
    package = folder / "firmware.bin"
    package.write_bytes(b"\xee\x73\x51\x4d" + b"\x00" * 60)
    return package


def test_firmware_upgrade_reports_phase_progress(tmp_path: Path, monkeypatch) -> None:
    proto = _make_protocol(transport="serial")
    recorder = _Recorder()
    proto.set_progress_reporter(recorder)
    versions = iter(["0.0.12.0.0.8", "0.0.13.0.0.9", "0.0.13.0.0.9"])
    monkeypatch.setattr(proto, "_execute", lambda operation, options: next(versions))
    status_frames = iter([
        {"ota": {"state": 0, "progress": 0}},  # 升级前：空闲
        {"ota": {"state": 1, "progress": 40}},  # 机器在刷 ESP32
        {"ota": {"state": 2, "progress": 60}},  # 机器在刷 LPC
        {"ota": {"state": 4, "progress": 100}},  # 机器报告成功，随后自动重启
        {}, {},  # 复核版本时的两次状态查询
    ])

    def fake_request(command: str, **_options: Any) -> Any:
        return next(status_frames) if command == CMD_STATUS else "ok"

    def fake_upload(params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        proto.report_progress(50, "上传 /sd/firmware.bin：400/800 帧")
        return {"ok": True}

    monkeypatch.setattr(proto, "_request", fake_request)
    monkeypatch.setattr(proto, "_upload_file", fake_upload)
    monkeypatch.setattr(proto, "_sleep", lambda seconds: None)

    result = proto._firmware_upgrade(
        {"package_path": str(_upgrade_package(tmp_path)), "target_version": "0.0.13.0.0.9", "timeout_ms": 600000}
    )

    assert result["ok"] is True
    # 传包占 0~70（传了一半 = 35），刷 ESP32 40% → 76，刷 LPC 60% → 93，重启复核 97 → 98 → 100
    assert recorder.percents == [0, 35, 70, 76, 93, 97, 98, 100]
    assert recorder.calls[1][1] == "上传固件包 50%（上传 /sd/firmware.bin：400/800 帧）"
    assert recorder.calls[3][1] == "机器正在写入主控（ESP32）40%"
    assert recorder.calls[4][1] == "机器正在写入运动控制板（LPC）60%"
    assert "0.0.12.0.0.8 → 0.0.13.0.0.9" in recorder.calls[-1][1]


def test_firmware_upgrade_failure_keeps_last_phase_progress(tmp_path: Path, monkeypatch) -> None:
    """机器报升级失败：结果仍是失败，进度停在出事的那一段，不会假装走到 100。"""
    proto = _make_protocol(transport="serial")
    recorder = _Recorder()
    proto.set_progress_reporter(recorder)
    monkeypatch.setattr(proto, "_execute", lambda operation, options: "0.0.12.0.0.8")
    # 升级前空闲 → 刷 ESP32 → 之后一直是状态 3（失败）
    statuses = [{"ota": {"state": 0, "progress": 0}}, {"ota": {"state": 1, "progress": 55}}]

    def fake_request(command: str, **_options: Any) -> Any:
        if command != CMD_STATUS:
            return "ok"
        return statuses.pop(0) if statuses else {"ota": {"state": 3, "progress": 55}}

    clock = iter(range(0, 100000, 5))
    monkeypatch.setattr(proto, "_request", fake_request)
    monkeypatch.setattr(proto, "_upload_file", lambda params, timeout_ms: {"ok": True})
    monkeypatch.setattr(proto, "_sleep", lambda seconds: None)
    monkeypatch.setattr("testsystem.protocols.time.monotonic", lambda: next(clock) / 10)

    result = proto._firmware_upgrade(
        {"package_path": str(_upgrade_package(tmp_path)), "target_version": "0.0.13.0.0.9", "timeout_ms": 600000}
    )

    assert result["ok"] is False
    assert "OTA 状态 3" in result["reason"]
    # 传包 0 → 70，刷 ESP32 55% → 79；之后机器报失败，进度就停在这里
    assert recorder.percents == [0, 70, 79]


# ---------- 执行器：进度写进测试项 message；手动会话：进度进快照 ----------


def test_executor_writes_device_progress_into_item_message() -> None:
    database = Mock()
    executor = executor_module.TestExecutor(database)
    protocol = _make_protocol(_UploadIO())
    make_reporter = executor._device_progress_reporter
    try:
        assert make_reporter(protocol, "version", "run-1", "step-9") is None
        assert protocol._progress_reporter is None  # 不报进度的操作不挂回调

        reporter = make_reporter(protocol, "firmware_upgrade", "run-1", "step-9")
        assert protocol._progress_reporter is reporter
        reporter(35, "上传固件包 35%")
        reporter(93, "机器正在写入运动控制板（LPC）60%")
        statement, values = database.execute.call_args.args
        assert values == ("机器升级 93%：机器正在写入运动控制板（LPC）60%", "run-1", "step-9")
        assert "test_items" in statement and "message" in statement

        protocol.set_progress_reporter(None)  # 调用方在操作结束时摘回调
        assert protocol._progress_reporter is None

        # 不在整场运行里（单步调试没有运行号）：没有测试项可写，不挂回调
        assert make_reporter(protocol, "upload_tfcard_bundle", "", "step-9") is None

        class _Bare:
            """没有进度通道的协议替身：只有普通的指令入口。"""

            def run(self, operation: str, options: dict) -> str:
                return "ok"

        assert make_reporter(_Bare(), "firmware_upgrade", "run-1", "step-9") is None
    finally:
        executor.upload_pool.shutdown(wait=False)
        executor.archive_pool.shutdown(wait=False)


def test_executor_progress_labels_match_page_format() -> None:
    labels = executor_module.TestExecutor.PROGRESS_OPERATION_LABELS
    for operation, label in labels.items():
        assert " " not in label and "%" not in label and "：" not in label, operation
    assert set(labels) == {"firmware_upgrade", "upload_tfcard_bundle", "upload_file"}


def test_manual_session_exposes_running_progress() -> None:
    seen: list[Any] = []

    class _Protocol:
        RELEASED_MESSAGE = "连接已释放"
        _released = False
        connected = True
        config: dict = {"timeout_ms": 2000}
        _last_status = None
        _last_status_ts = 0.0
        _last_diag = None
        _last_diag_ts = 0.0

        def __init__(self) -> None:
            self.reporter = None

        def set_progress_reporter(self, reporter: Any) -> None:
            self.reporter = reporter

        def run(self, operation: str, options: dict) -> dict:
            self.reporter(30, "上传 /sd/a.nc：3/10 帧")
            seen.append(session.snapshot()["current_op_progress"])
            self.reporter(100, "上传 /sd/a.nc：10/10 帧")
            return {"ok": True}

        execute = run

    protocol = _Protocol()
    session = ManualCarveraSession(protocol, {})
    try:
        assert session.snapshot()["current_op_progress"] is None
        run_operation = session.execute
        assert run_operation("upload_file", {"local_path": "x", "path": "/sd/a.nc"}) == {"ok": True}
        # 操作进行中：快照里能读到协议层最近报的进度
        assert seen == [{"percent": 30, "message": "上传 /sd/a.nc：3/10 帧"}]
        # 操作结束（成败都算）：进度清掉、回调摘掉
        assert session.snapshot()["current_op_progress"] is None
        assert protocol.reporter is None
    finally:
        session.close()


# ---------- 新一代（v2）流程整场运行：进度要落到库里真实存在的测试项上 ----------


def test_v2_run_writes_progress_onto_path_identified_item(tmp_path, monkeypatch) -> None:
    """v2 流程的测试项按节点路径（root/xxx）落库，进度写库必须用同一个标识。

    回归：进度回调曾拿步骤 id 去写，v2 下一行都匹配不上，机器升级 / 传卡整段时间生产页只有「正在测试」。
    这里记下运行期间对测试项 message 的全部写入（不依赖时序），再与库里真实的测试项标识核对。
    """
    import json
    import re
    import time as time_module

    from fastapi.testclient import TestClient

    import testsystem.app as app_module
    from testsystem.database import Database

    database = Database(tmp_path / "v2-progress.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    database.save_setting("report_save_dir", "")
    database.execute(
        "UPDATE protocol_configs SET config_json = ? WHERE name = 'carvera'",
        (json.dumps({"transport": "simulator", "timeout_ms": 4000}),),
    )
    written: list[tuple[Any, ...]] = []
    run_sql = database.execute

    def recording_run(sql: str, values: tuple[Any, ...] = ()) -> int:
        if "UPDATE test_items SET message" in sql:
            written.append(tuple(values))
        return run_sql(sql, values)

    monkeypatch.setattr(database, "execute", recording_run)
    local = tmp_path / "demo.nc"
    local.write_bytes(b"G21\nG90\n" + (b"G1 X120 Y80 F2000\n" * 1200))  # 约 21 KB：默认 8 KB 一帧，共 3 帧

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    flow = {
        "schema_version": 2, "name": "v2 上传进度", "product_model": "DEMO-100", "variables": {},
        "steps": [{
            "type": "test", "id": "up", "name": "上传文件", "protocol": "carvera",
            "timeout_ms": 30000, "retries": 0, "on_fail": "stop",
            "actions": [{
                "type": "execute", "operation": "upload_file",
                "params": {"local_path": str(local), "path": "/sd/demo.nc", "timeout_ms": 20000},
            }],
        }],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_transfer_progress"}, json={"definition": flow})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    scan = client.post("/api/test-runs/scan", json={"sn": "V2PROG0001", "script_id": script_id})
    assert scan.status_code == 200 and scan.json().get("can_start", True), scan.text
    started = client.post("/api/test-runs", json={"sn": "V2PROG0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    deadline = time_module.monotonic() + 30
    while time_module.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        if run["status"] != "RUNNING":
            break
        time_module.sleep(0.05)
    assert run["status"] == "PASS", run

    item_ids = {row["item_id"] for row in database.all("SELECT item_id FROM test_items WHERE run_id = ?", (run_id,))}
    assert item_ids == {"root/up"}, item_ids
    progress = [values for values in written if re.match(r"SD卡文件上传 \d+%：", str(values[0]))]
    assert progress, written
    # 每一条进度都写在真实存在的测试项上：运行号对、测试项标识是库里的节点路径
    assert all(values[1] == run_id and values[2] in item_ids for values in progress), progress
