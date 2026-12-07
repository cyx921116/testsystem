"""全芯片端到端验证：每颗芯片的烧录后端带着「虚拟芯片应答器」走完整系统栈。

与单元测试（只核协议字节）不同，这里验证的是：通道配置解析 → FlashJobManager
提交/并行/进度/留痕 → flash_records（SN 可追溯）→ 生产测试流程的 flash 动作按
通道执行。每颗芯片的"硬件"用各自层级的替身：
- STM32 / LPC：脚本化假串口（逐字节按协议应答）；
- ESP32 / SWD：注入假 esptool / pyocd 模块树；
- 峰岹：假 subprocess（按官方返回值表回退出码）；
- CC2530（external_tool 配方）：真子进程跑一个 stub 脚本，验证 ${firmware} 替换与成功判定。

实机联调清单见 docs/FIRMWARE_FLASH.md 第 9 节——替身验证的是系统栈，不是芯片。
"""
from __future__ import annotations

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

# 各测试模块里的虚拟芯片应答器（pytest 把 tests 目录放进 sys.path，直接导入复用）
from test_flasher_esp import FakeEsp, install_fake_esptool
from test_flasher_forge_writer import FakeRun as ForgeFakeRun
from test_flasher_lpc_isp import ScriptedISP, script_full_flow
from test_flasher_pyocd import FakeSession, install_fake_pyocd
from test_flasher_stm32_isp import ScriptedLink
from test_flasher_stm32_isp import build_script as build_stm_script

from testsystem.flashers import lpc_isp, stm32_isp

FW_NAME = "chip_v1.0.0.bin"
FW_DATA = bytes(range(256)) + b"\xAB\xCD\xEF"  # 259 字节：STM32 两块、LPC 一个 4KB 块


@pytest.fixture()
def chip_env(tmp_path, monkeypatch):
    """独立数据目录 + 六条芯片通道 + 烧录台管理器（服务启动恢复跑一遍）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    database = Database(tmp_path / "chips.db")
    database.initialize()
    source = tmp_path / FW_NAME
    source.write_bytes(FW_DATA)
    register_firmware(source, version="1.0.0")
    # 峰岹通道指向的假工具 exe：只需要存在（调用被假 subprocess 替身拦截，不会真执行）
    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    (tool_dir / "FTMcuForgeWriter.exe").write_bytes(b"MZ fake")
    profiles = {
        "default": "工位-stm32",
        "profiles": [
            {"name": "工位-stm32", "backend": "stm32_isp", "config": {"port": "COM_STM", "enter_mode": "manual"}},
            {"name": "工位-lpc", "backend": "lpc_isp", "config": {"port": "COM_LPC", "enter_mode": "manual"}},
            {"name": "工位-esp", "backend": "esptool", "config": {"port": "COM_ESP", "base_address": "0x0"}},
            {"name": "工位-swd", "backend": "pyocd", "config": {"target": "stm32f103rc", "base_address": "0x08000000"}},
            {"name": "工位-峰岹", "backend": "forge_writer", "config": {"tool_path": str(tmp_path / "tools" / "FTMcuForgeWriter.exe"), "chip_index": 7}},
            {"name": "工位-cc2530", "backend": "external_tool", "config": {}},  # 命令模板在用例里填（要引用 stub 路径）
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
    """等任务结束，返回（任务, 轮询期间看到的最大进度）。"""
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


# ---------- 各芯片：烧录台全栈 ----------

def test_stm32_isp_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    link = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: link)
    build_stm_script(link, 0x08000000, FW_DATA)  # 同步/GetID/扩展擦除/写/回读/Go 全程应答

    jobs = manager.submit([{"profile": "工位-stm32", "firmware": FW_NAME, "sn": "SN-STM32", "target": ""}], "STATION-1", "op")
    job, progress = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["chip_id"] == "0x0414"
    assert job["details"]["verified"] is True
    assert progress >= 40  # 逐块进度真的写进了任务行
    record = record_of(database, "SN-STM32")
    assert record["ok"] == 1 and record["backend"] == "stm32_isp"
    assert record["firmware_name"] == FW_NAME and record["firmware_version"] == "1.0.0"


def test_lpc_isp_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: link)
    script_full_flow(link, FW_DATA)

    jobs = manager.submit([{"profile": "工位-lpc", "firmware": FW_NAME, "sn": "SN-LPC", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["part_id"] == 637615927  # LPC1768
    assert job["details"]["sectors"] == [0, 0]
    assert job["details"]["verified"] is True
    record = record_of(database, "SN-LPC")
    assert record["ok"] == 1 and record["backend"] == "lpc_isp"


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
    assert job["details"]["verified"] is True  # pyOCD 不自带校验，后端自己回读比对
    assert session.target.reset_called is True
    record = record_of(database, "SN-SWD")
    assert record["ok"] == 1 and record["backend"] == "pyocd"


def test_forge_writer_through_flash_bench(chip_env, monkeypatch):
    database, manager = chip_env
    import testsystem.flashers.forge_writer as forge_writer_module

    fake = ForgeFakeRun([0xFF0000, 0xFF0000, 0xFF0000])
    monkeypatch.setattr(forge_writer_module.subprocess, "run", fake)

    jobs = manager.submit([{"profile": "工位-峰岹", "firmware": FW_NAME, "sn": "SN-FU", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert job["details"]["chip_index"] == 7
    assert job["details"]["verified"] is True
    assert len(fake.calls) == 3 and "-act0" in fake.calls[0] and "-act1" in fake.calls[1] and "-act2" in fake.calls[2]
    record = record_of(database, "SN-FU")
    assert record["ok"] == 1 and record["backend"] == "forge_writer"


def test_cc2530_external_tool_through_flash_bench(chip_env, tmp_path, monkeypatch):
    """CC2530 配方（external_tool）：真子进程 + ${firmware} 替换 + 成功判定。"""
    database, manager = chip_env
    stub = tmp_path / "stub_ccflash.py"
    marker = tmp_path / "cc2530_flashed.txt"
    stub.write_text(
        "import sys\n"
        "open(sys.argv[1], 'w', encoding='utf-8').write(sys.argv[2])\n"  # 参数1=marker，参数2=固件路径
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    tool_exe = tmp_path / "tools" / "FTMcuForgeWriter.exe"
    tool_exe.parent.mkdir(exist_ok=True)
    tool_exe.write_bytes(b"MZ")
    command = f'"{sys.executable}" "{stub}" "{marker}" ${{firmware}}'
    profiles = database.setting("flasher_profiles")
    profiles["profiles"] = [
        entry if entry["name"] != "工位-cc2530" else {"name": "工位-cc2530", "backend": "external_tool", "config": {"command": command, "timeout_ms": 30000}}
        for entry in profiles["profiles"]
    ]
    database.save_setting("flasher_profiles", profiles)

    jobs = manager.submit([{"profile": "工位-cc2530", "firmware": FW_NAME, "sn": "SN-CC", "target": ""}], "STATION-1", "op")
    job, _ = wait_finished(manager, jobs[0]["id"])
    assert job["status"] == "OK", job["message"]
    assert marker.read_text(encoding="utf-8").endswith(FW_NAME)  # ${firmware} 替换成了固件仓里的真实路径
    record = record_of(database, "SN-CC")
    assert record["ok"] == 1 and record["backend"] == "external_tool"


def test_chips_run_in_parallel_across_channels(chip_env, monkeypatch):
    """四条芯片通道各提交一台：真正并行（互不占通道），全部成功。"""
    database, manager = chip_env
    stm_link = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: stm_link)
    build_stm_script(stm_link, 0x08000000, FW_DATA)
    lpc_link = ScriptedISP()
    monkeypatch.setattr(lpc_isp, "_open_link", lambda config: lpc_link)
    script_full_flow(lpc_link, FW_DATA)
    install_fake_esptool(monkeypatch, FakeEsp(esp_image()))
    install_fake_pyocd(monkeypatch, FakeSession(FW_DATA), [])

    jobs = manager.submit([
        {"profile": "工位-stm32", "firmware": FW_NAME, "sn": "SN-P1", "target": ""},
        {"profile": "工位-lpc", "firmware": FW_NAME, "sn": "SN-P2", "target": ""},
        {"profile": "工位-esp", "firmware": FW_NAME, "sn": "SN-P3", "target": ""},
        {"profile": "工位-swd", "firmware": FW_NAME, "sn": "SN-P4", "target": ""},
    ], "STATION-1", "op")
    results = [wait_finished(manager, job["id"]) for job in jobs]
    assert all(job["status"] == "OK" for job, _ in results), [job["message"] for job, _ in results if job["status"] != "OK"]
    rows = database.all("SELECT sn, backend FROM flash_records WHERE sn LIKE 'SN-P%' ORDER BY sn")
    assert {row["sn"]: row["backend"] for row in rows} == {
        "SN-P1": "stm32_isp", "SN-P2": "lpc_isp", "SN-P3": "esptool", "SN-P4": "pyocd",
    }


# ---------- 生产测试流程：flash 动作按通道执行（STM32 全链路） ----------

def test_stm32_channel_through_production_run(tmp_path, monkeypatch):
    """扫码 → 建运行 → 执行器按通道烧录（虚拟芯片应答）→ 报告留痕。"""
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
    source = tmp_path / FW_NAME
    source.write_bytes(FW_DATA)
    register_firmware(source, version="1.0.0")
    database.save_setting("flasher_profiles", {
        "default": "工位-stm32",
        "profiles": [{"name": "工位-stm32", "backend": "stm32_isp", "config": {"port": "COM_STM", "enter_mode": "manual"}}],
    })
    link = ScriptedLink()
    monkeypatch.setattr(stm32_isp, "_open_link", lambda config: link)
    build_stm_script(link, 0x08000000, FW_DATA)

    definition = {
        "schema_version": 1,
        "name": "芯片烧录产测",
        "product_model": "CHIP-DEMO",
        "variables": {},
        "steps": [{
            "id": "burn", "name": "烧录", "protocol": "simulator", "timeout_ms": 60000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "flash", "firmware": FW_NAME, "flasher": "工位-stm32", "save_as": "flash_result",
                 "options": {"timeout_ms": 30000}},
                {"type": "assert", "actual": "${flash_result.ok}", "operator": "equals", "expected": True},
                {"type": "assert", "actual": "${flash_result.details.chip_id}", "operator": "equals", "expected": "0x0414"},
            ],
        }],
    }
    client = TestClient(app_module.app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200
    script = client.post("/api/scripts", json={"definition": definition}).json()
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
    assert run["items"][0]["status"] == "PASS"
    record = database.one("SELECT * FROM flash_records WHERE sn = 'SN-RUN-1'")
    assert record is not None and record["ok"] == 1 and record["backend"] == "stm32_isp"
    assert record["item_path"] == "burn"
    RESOURCES.reset()
