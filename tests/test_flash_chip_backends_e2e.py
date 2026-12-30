"""全芯片端到端验证：每颗芯片的烧录后端带着"虚拟芯片"走完整系统栈。

与单元测试不同，这里验证的是：通道配置解析 → FlashJobManager 提交/并行/进度/留痕
→ flash_records（SN 可追溯）→ 生产测试流程的 flash 动作按通道执行。每颗芯片的
"硬件"用各自层级的替身：
- ESP32：注入假 esptool 模块树（官方工具库的调用序列）；
- SWD：注入假 pyocd 模块树；
- 峰岹 ForgeWriter：假 subprocess（按官方返回值表回退出码）；
- CC2530：`cc2530` 后端假 SmartRFProgConsole 进程；`external_tool` 配方真子进程跑 stub 脚本。

实机联调清单见 docs/FIRMWARE_FLASH.md——替身验证的是系统栈，不是芯片本身。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.flasher import register_firmware
from testsystem.flash_jobs import FlashJobManager

from test_flasher_esp import FakeEsp, install_fake_esptool
from test_flasher_forge_writer import FakeRun as ForgeFakeRun
from test_flasher_pyocd import FakeSession, install_fake_pyocd

FW_NAME = "chip_v1.0.0.bin"
FW_DATA = bytes(range(256)) + b"\xAB\xCD\xEF"  # 259 字节


@pytest.fixture()
def chip_env(tmp_path, monkeypatch):
    """独立数据目录 + 四条芯片通道 + 烧录台管理器（服务启动恢复跑一遍）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    database = Database(tmp_path / "chips.db")
    database.initialize()
    firmware = tmp_path / FW_NAME
    firmware.write_bytes(FW_DATA)
    register_firmware(firmware, version="1.0.0")
    # CC2530 专用后端只吃 Intel HEX
    cc_firmware = tmp_path / "cc2530_v1.0.0.hex"
    cc_firmware.write_bytes(b":020000040000FA\n:0400000001020304F2\n:00000001FF\n")
    register_firmware(cc_firmware, version="1.0.0")
    profiles = {
        "default": "工位-esp",
        "profiles": [
            {"name": "工位-esp", "backend": "esptool", "config": {"port": "COM_ESP", "base_address": "0x0"}},
            {"name": "工位-swd", "backend": "pyocd", "config": {"target": "stm32f103rc", "base_address": "0x08000000"}},
            {"name": "工位-峰岹", "backend": "forge_writer", "config": {"chip_index": 7}},
            {"name": "工位-lpc", "backend": "flashmagic", "config": {"serialport": "COM_LPC"}},
            {"name": "工位-cc2530", "backend": "external_tool", "config": {}},  # 命令模板在用例里填
            {"name": "工位-cc2530-srf", "backend": "cc2530", "config": {}},
        ],
    }
    database.save_setting("flasher_profiles", profiles)
    RESOURCES.reset()
    manager = FlashJobManager(database, occupied_resources=lambda: {})
    manager.recover()
    yield database, manager
    manager.shutdown()
    RESOURCES.reset()


def wait_finished(manager: FlashJobManager, job_id: int, timeout: float = 20.0) -> tuple[dict, int]:
    deadline = time.monotonic() + timeout
    best_progress = 0
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        assert job is not None
        best_progress = max(best_progress, int(job["progress"]))
        if job["status"] not in {"QUEUED", "RUNNING"}:
            return job, best_progress
        time.sleep(0.03)
    raise AssertionError("任务没有在时限内结束")


def record_of(database: Database, sn: str) -> Any:
    row = database.one("SELECT * FROM flash_records WHERE sn = ?", (sn,))
    assert row is not None, f"{sn} 没有烧录留痕"
    return row


def esp_image() -> bytes:
    """烧录侧会把固件补齐到 4 字节对齐：假芯片的 MD5 也要按补齐后的镜像算。"""
    return FW_DATA + b"\xFF" * (-len(FW_DATA) % 4)


def test_esp32_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    esp = FakeEsp(esp_image())
    install_fake_esptool(monkeypatch, esp)

    jobs = manager.submit([{"profile": "工位-esp", "firmware": FW_NAME, "sn": "SN-ESP", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["chip"] == "ESP32-S3"
    assert job["details"]["verified"] is True  # 片上 MD5 校验
    record = record_of(database, "SN-ESP")
    assert record["ok"] == 1 and record["backend"] == "esptool"


def test_swd_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    session = FakeSession(FW_DATA)
    install_fake_pyocd(monkeypatch, session, [])

    jobs = manager.submit([{"profile": "工位-swd", "firmware": FW_NAME, "sn": "SN-SWD", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["verified"] is True  # pyOCD 编程器无校验，后端自行回读比对
    assert session.target.reset_called is True
    record = record_of(database, "SN-SWD")
    assert record["ok"] == 1 and record["backend"] == "pyocd"


def test_forge_writer_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    import testsystem.flashers.forge_writer as forge_writer_module

    fake = ForgeFakeRun([0xFF0000, 0xFF0000, 0xFF0000])
    monkeypatch.setattr(forge_writer_module.subprocess, "run", fake)
    monkeypatch.setattr(forge_writer_module, "_present_fortior_devices",
                        lambda vid: {"USB\\VID_1B3F&PID_8000\\fake"})

    jobs = manager.submit([{"profile": "工位-峰岹", "firmware": FW_NAME, "sn": "SN-FU", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["chip_index"] == 7
    assert job["details"]["verified"] is True
    record = record_of(database, "SN-FU")
    assert record["ok"] == 1 and record["backend"] == "forge_writer"


def test_lpc_flashmagic_through_flash_bench(chip_env, monkeypatch):
    """LPC1768（flashmagic）：假 fm.exe 进程（带 RESULT: File verified 输出）走完整系统栈。"""
    database, manager = chip_env
    import testsystem.flashers.flashmagic as flashmagic_module

    calls: list[str] = []

    #: fm.exe 读回 0x0 向量表的产出（正常向量：SP=0x10008000、复位向量 Thumb）
    VECTOR_HEX = ":08000000008000100120000000\n:00000001FF\n"

    def fake_stream(command, timeout_s, cwd, on_line=None, on_heartbeat=None):
        if "--program=" not in command and "--read=" in command:
            # 单独读回命令（回退路径）
            _, _, raw_path = command.split('--read="', 1)[1].rsplit('"', 1)[0].split(",", 2)
            Path(raw_path).write_text(VECTOR_HEX, encoding="ascii")
            return 0, "RESULT: Read completed", False, 0.05
        calls.append(command)
        if "--read=" in command:  # 主命令内联的读回任务：同一次会话里写出结果文件
            _, _, raw_path = command.split('--read="', 1)[1].rsplit('"', 1)[0].split(",", 2)
            Path(raw_path).write_text(VECTOR_HEX, encoding="ascii")
        if on_line:
            on_line("STATUS: Erasing device...\n")
            on_line("STATUS: Programming 0x00000000...\n")
            on_line("RESULT: File verified\n")
        return 0, "RESULT: File verified", False, 0.1

    monkeypatch.setattr(flashmagic_module, "_run_streaming", fake_stream)
    monkeypatch.setattr(flashmagic_module, "_port_exists", lambda port: True)

    jobs = manager.submit([{"profile": "工位-lpc", "firmware": FW_NAME, "sn": "SN-LPC", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["verified"] is True
    assert job["details"]["serialport"] == "COM_LPC"
    assert len(calls) == 1 and "--hardwareispentry" in calls[0]
    record = record_of(database, "SN-LPC")
    assert record["ok"] == 1 and record["backend"] == "flashmagic"


def test_cc2530_external_tool_through_flash_bench(chip_env, tmp_path):
    """CC2530 配方（external_tool）：真子进程 + ${firmware} 替换 + 成功判定。"""
    database, manager = chip_env
    stub = tmp_path / "stub_ccflash.py"
    marker = tmp_path / "cc2530_flashed.txt"
    stub.write_text(
        "import sys\n"
        "open(sys.argv[1], 'w', encoding='utf-8').write(sys.argv[2])\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{stub}" "{marker}" ${{firmware}}'
    profiles = database.setting("flasher_profiles")
    profiles["profiles"] = [
        entry if entry["name"] != "工位-cc2530"
        else {"name": "工位-cc2530", "backend": "external_tool", "config": {"command": command, "timeout_ms": 30000}}
        for entry in profiles["profiles"]
    ]
    database.save_setting("flasher_profiles", profiles)

    jobs = manager.submit([{"profile": "工位-cc2530", "firmware": FW_NAME, "sn": "SN-CC", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    record = record_of(database, "SN-CC")
    assert record["ok"] == 1 and record["backend"] == "external_tool"
    # ${firmware} 替换成仓里的实际文件（blobs/<sha256>.bin，固件仓版本化后的内容寻址路径）
    assert marker.read_text(encoding="utf-8").endswith(f"{record['firmware_sha256']}.bin")


def test_cc2530_smartrf_through_flash_bench(chip_env, monkeypatch):
    """CC2530 专用后端（cc2530）：假 SmartRFProgConsole 进程走完整系统栈。"""
    database, manager = chip_env
    import testsystem.flashers.cc2530 as cc2530_module

    calls: list[str] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0,
                                           stdout="Erase, program and verify OK\n", stderr="")

    monkeypatch.setattr(cc2530_module.subprocess, "run", fake_run)
    jobs = manager.submit([{
        "profile": "工位-cc2530-srf", "firmware": "cc2530_v1.0.0.hex", "sn": "SN-CC-SRF", "target": "",
    }], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["backend"] == "cc2530"
    assert job["details"]["action"] == "EPV"
    assert len(calls) == 1 and " S EPV " in calls[0]
    record = record_of(database, "SN-CC-SRF")
    assert record["ok"] == 1 and record["backend"] == "cc2530"
    # F= 指向仓里的 .hex 文件（blobs/<sha256>.hex，扩展名保留供 SmartRF 识别格式）
    assert 'F="' in calls[0] and f"{record['firmware_sha256']}.hex" in calls[0]


def test_chips_run_in_parallel_across_channels(chip_env, monkeypatch):
    """四条芯片通道各提交一台：真正并行（互不占通道），全部成功。"""
    database, manager = chip_env
    install_fake_esptool(monkeypatch, FakeEsp(esp_image()))
    install_fake_pyocd(monkeypatch, FakeSession(FW_DATA), [])

    import testsystem.flashers.forge_writer as forge_writer_module

    fake = ForgeFakeRun([0xFF0000, 0xFF0000, 0xFF0000])

    monkeypatch.setattr(forge_writer_module.subprocess, "run", fake)
    monkeypatch.setattr(forge_writer_module, "_present_fortior_devices",
                        lambda vid: {"USB\\VID_1B3F&PID_8000\\fake"})
    import testsystem.flashers.flashmagic as flashmagic_module

    def fake_stream(command, timeout_s, cwd, on_line=None, on_heartbeat=None):
        if "--program=" not in command and "--read=" in command:
            _, _, raw_path = command.split('--read="', 1)[1].rsplit('"', 1)[0].split(",", 2)
            Path(raw_path).write_text(":08000000008000100120000000\n:00000001FF\n", encoding="ascii")
            return 0, "RESULT: Read completed", False, 0.05
        if "--read=" in command:  # 主命令内联的读回任务：同一次会话里写出结果文件
            _, _, raw_path = command.split('--read="', 1)[1].rsplit('"', 1)[0].split(",", 2)
            Path(raw_path).write_text(":08000000008000100120000000\n:00000001FF\n", encoding="ascii")
        if on_line:
            on_line("STATUS: Erasing device...\n")
            on_line("RESULT: File verified\n")
        return 0, "RESULT: File verified", False, 0.1

    monkeypatch.setattr(flashmagic_module, "_run_streaming", fake_stream)
    monkeypatch.setattr(flashmagic_module, "_port_exists", lambda port: True)

    jobs = manager.submit([
        {"profile": "工位-esp", "firmware": FW_NAME, "sn": "SN-P1", "target": ""},
        {"profile": "工位-swd", "firmware": FW_NAME, "sn": "SN-P2", "target": ""},
        {"profile": "工位-峰岹", "firmware": FW_NAME, "sn": "SN-P3", "target": ""},
        {"profile": "工位-lpc", "firmware": FW_NAME, "sn": "SN-P4", "target": ""},
    ], "STATION-1", "op")
    results = [wait_finished(manager, job["id"]) for job in jobs]
    assert all(job["status"] == "OK" for job, _ in results), [job["message"] for job, _ in results if job["status"] != "OK"]
    rows = database.all("SELECT sn, backend FROM flash_records WHERE sn LIKE 'SN-P%' ORDER BY sn")
    assert {row["sn"]: row["backend"] for row in rows} == {
        "SN-P1": "esptool", "SN-P2": "pyocd", "SN-P3": "forge_writer", "SN-P4": "flashmagic",
    }


def test_esp32_channel_through_production_run(tmp_path, monkeypatch):
    """扫码 → 建运行 → 执行器按通道烧录（虚拟芯片）→ flash_records 留痕。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "run.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module.flash_jobs, "_db", database)
    monkeypatch.setattr(app_module.flash_jobs, "_occupied_resources", lambda: {})
    app_module.flash_jobs._stopping = False
    RESOURCES.reset()
    firmware = tmp_path / FW_NAME
    firmware.write_bytes(FW_DATA)
    register_firmware(firmware, version="1.0.0")
    database.save_setting("flasher_profiles", {
        "default": "工位-esp",
        "profiles": [{"name": "工位-esp", "backend": "esptool", "config": {"port": "COM_ESP", "base_address": "0x0"}}],
    })
    install_fake_esptool(monkeypatch, FakeEsp(esp_image()))

    definition = {
        "schema_version": 1,
        "name": "芯片烧录产测",
        "product_model": "CHIP-DEMO",
        "variables": {},
        "steps": [{
            "id": "burn", "name": "烧录", "protocol": "simulator", "timeout_ms": 60000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "flash", "firmware": FW_NAME, "flasher": "工位-esp", "save_as": "flash_result",
                 "options": {"timeout_ms": 30000}},
                {"type": "assert", "actual": "${flash_result.ok}", "operator": "equals", "expected": True},
                {"type": "assert", "actual": "${flash_result.details.chip}", "operator": "equals", "expected": "ESP32-S3"},
            ],
        }],
    }
    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200, login.text
    script = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_flash_chip_backends_e2e"}, json={"definition": definition}).json()
    client.post("/api/test-runs/scan", json={"sn": "SN-RUN-1", "script_id": script["id"]})
    started = client.post("/api/test-runs", json={"sn": "SN-RUN-1", "script_id": script["id"]})
    assert started.status_code == 201, started.text
    run = started.json()
    for _ in range(300):
        run = client.get(f"/api/test-runs/{run['id']}").json()
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert run["status"] == "PASS", [(item["name"], item["message"]) for item in run["items"]]
    record = database.one("SELECT * FROM flash_records WHERE sn = 'SN-RUN-1'")
    assert record is not None and record["ok"] == 1 and record["backend"] == "esptool"
    RESOURCES.reset()
