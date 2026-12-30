from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import forge_writer
from testsystem.flashers.forge_writer import ForgeWriterFlasher


@pytest.fixture(autouse=True)
def fake_adapter(monkeypatch):
    """单测不依赖真机适配器：默认视作 USB Debug Adapter 在位。"""
    monkeypatch.setattr(
        forge_writer, "_present_fortior_devices",
        lambda vid: {"USB\\VID_1B3F&PID_8000\\fake"},
    )


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "fu6861_v1.0.0.bin"
    source.write_bytes(b"\x00" * (16 * 1024))  # FU68xx 是 16KB 整片镜像
    register_firmware(source, version="1.0.0")
    return source.read_bytes()


@pytest.fixture()
def tool_exe(tmp_path):
    """造一个假的工具 exe（只需要文件存在，不会真的执行）。"""
    tool = tmp_path / "tools" / "FTMcuForgeWriter.exe"
    tool.parent.mkdir(exist_ok=True)
    tool.write_bytes(b"MZ fake")
    return tool


class FakeRun:
    """替身 subprocess.run：记录调用并按脚本回放退出码与输出。"""

    def __init__(self, results: list[int]):
        self.results = list(results)
        self.calls: list[str] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, command: str, **kwargs: Any):
        self.calls.append(command)
        self.kwargs.append(kwargs)
        code = self.results.pop(0) if self.results else 0xFF0000
        return subprocess.CompletedProcess(args=command, returncode=code, stdout="", stderr="")


def test_command_line_construction(firmware_repo, tool_exe):
    """命令行按文档语法拼装：-F 索引、-open 内嵌引号、-act、-q -auto -exit。"""
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe), "chip_index": 7})
    line = flasher._command_line(1, r"C:\fw bin\app.bin")
    assert line.startswith(f'"{tool_exe}"')
    assert "-F7" in line
    assert '-open"C:\\fw bin\\app.bin"' in line
    assert "-act1" in line
    assert "-q" in line and "-auto" in line and "-exit" in line


def test_full_flash_flow(firmware_repo, tool_exe, monkeypatch):
    """默认选项 = 擦除 + 烧录 + 校验三次调用，全部 0xFF0000 才算成功。"""
    fake = FakeRun([0xFF0000, 0xFF0000, 0xFF0000])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe), "chip_index": 7})
    result = flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "SN-FU", "options": {}})

    assert result["ok"] is True
    assert result["details"]["verified"] is True
    assert len(fake.calls) == 3
    assert "-act0" in fake.calls[0] and "-open" not in fake.calls[0]  # 擦除不需要文件
    assert "-act1" in fake.calls[1] and "-open" in fake.calls[1]
    assert "-act2" in fake.calls[2] and "-open" in fake.calls[2]
    # 工作目录设成工具所在目录（找 DLL、写 Result.log）
    assert all(kwargs["cwd"] == str(tool_exe.parent) for kwargs in fake.kwargs)
    assert result["details"]["chip_index"] == 7


def test_program_only(firmware_repo, tool_exe, monkeypatch):
    fake = FakeRun([0xFF0000])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe)})
    result = flasher.flash({
        "firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {"erase": False, "verify": False, "reset": False},
    })
    assert result["ok"] is True
    assert len(fake.calls) == 1
    assert result["message"].endswith("（未校验）")
    assert "reset_note" in result["details"]  # 工具不支持不复位：记录说明


@pytest.mark.parametrize("code,expect", [
    (0xFF0005, "检测不到烧录器"),
    (0xFF0003, "大小与芯片类型不匹配"),
    (0xFF0002, "烧录文件不存在"),
    (0xFF000A, "第五步失败"),
])
def test_known_exit_codes_fail(firmware_repo, tool_exe, monkeypatch, code, expect):
    fake = FakeRun([code])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe)})
    with pytest.raises(FlashError, match=expect):
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {}})


def test_unknown_exit_code_shows_hex(firmware_repo, tool_exe, monkeypatch):
    fake = FakeRun([0xDEAD])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe)})
    with pytest.raises(FlashError, match="0x0000DEAD"):
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {"erase": False, "verify": False}})


def test_exit_failure_reports_log(firmware_repo, tool_exe, monkeypatch):
    """工具执行失败时，Result.log 尾部要进错误信息便于定位。"""
    (tool_exe.parent / "Result.log").write_text("Failed-> 7844. Target CRC: 7844.", encoding="utf-8")
    fake = FakeRun([0xFF0000, 0xFF0009])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    # Result.log 的 mtime 要是"新的"（_log_tail 只取 30 秒内写过的）
    (tool_exe.parent / "Result.log").touch()
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe)})
    with pytest.raises(FlashError, match="第四步失败") as excinfo:
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {}})
    # 工具日志尾部只进 details（一行消息不塞多行日志），页面「详情」可展开
    assert "7844" in excinfo.value.details["log_tail"]
    assert "\n" not in str(excinfo.value)


def test_timeout(firmware_repo, tool_exe, monkeypatch):
    def hang(command: str, **kwargs: Any):
        raise subprocess.TimeoutExpired(cmd=command, timeout=1)

    monkeypatch.setattr(forge_writer.subprocess, "run", hang)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe), "timeout_ms": 1000})
    with pytest.raises(FlashError, match="超时"):
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {"erase": False, "verify": False}})


def test_probe_and_resource_key(tool_exe):
    assert ForgeWriterFlasher({"tool_path": str(tool_exe / "missing.exe")}).probe()["ok"] is False
    assert ForgeWriterFlasher({"tool_path": str(tool_exe)}).probe()["ok"] is True
    assert ForgeWriterFlasher({"tool_path": str(tool_exe)}).resource_keys() == ["forge_writer:local"]


def test_missing_tool_rejected(firmware_repo):
    flasher = ForgeWriterFlasher({"tool_path": r"C:\no\such\FTMcuForgeWriter.exe"})
    with pytest.raises(FlashError, match="烧录工具不存在"):
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {"erase": False, "verify": False}})


def test_bundled_tool_used_when_tool_path_empty(tmp_path, monkeypatch):
    """tool_path 留空：用程序自带的 vendor/forge_writer/FTMcuForgeWriter.exe（发布包自带）。"""
    bundled_dir = tmp_path / "vendor" / "forge_writer"
    bundled_dir.mkdir(parents=True)
    bundled_exe = bundled_dir / "FTMcuForgeWriter.exe"
    bundled_exe.write_bytes(b"MZ fake")
    monkeypatch.setattr(forge_writer, "vendor_dir", lambda name: bundled_dir)

    flasher = ForgeWriterFlasher({"chip_index": 7})
    probe = flasher.probe()
    assert probe["ok"] is True and "自带" in probe["message"]
    tool, source = flasher._resolve_tool()
    assert source == "bundled" and tool == bundled_exe
    line = flasher._command_line(1, r"C:\fw.bin")
    assert str(bundled_exe) in line


def test_bundled_tool_missing_reports_hint(firmware_repo, tmp_path, monkeypatch):
    """没有自带工具也没有 tool_path：probe/flash 给出可读的处理指引。"""
    empty_vendor = tmp_path / "vendor" / "forge_writer"
    empty_vendor.mkdir(parents=True)
    monkeypatch.setattr(forge_writer, "vendor_dir", lambda name: empty_vendor)

    probe = ForgeWriterFlasher({}).probe()
    assert probe["ok"] is False and "vendor/forge_writer" in probe["message"]
    with pytest.raises(FlashError, match="vendor/forge_writer"):
        ForgeWriterFlasher({}).flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {"erase": False, "verify": False}})


def test_explicit_tool_path_overrides_bundled(tool_exe, tmp_path, monkeypatch):
    """显式 tool_path 优先于自带工具。"""
    bundled_dir = tmp_path / "vendor" / "forge_writer"
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "FTMcuForgeWriter.exe").write_bytes(b"MZ bundled")
    monkeypatch.setattr(forge_writer, "vendor_dir", lambda name: bundled_dir.parent)

    tool, source = ForgeWriterFlasher({"tool_path": str(tool_exe)})._resolve_tool()
    assert source == "configured" and tool == Path(tool_exe)


def test_log_tail_reads_gbk(tmp_path):
    """Result.log 是 ANSI/GBK 写的：中文不变成问号（errors=replace 的兜底换 GBK 再读）。"""
    tool = tmp_path / "FTMcuForgeWriter.exe"
    tool.write_bytes(b"MZ")
    log = tmp_path / "Result.log"
    log.write_bytes("烧录成功. Read:9009.".encode("gbk"))
    flasher = ForgeWriterFlasher({"tool_path": str(tool)})
    tail = flasher._log_tail(tool)
    assert "烧录成功" in tail

def test_error_dialog_text_reported(firmware_repo, tool_exe, monkeypatch):
    """工具弹错误框（如 Read Chip ID Error）被自动点掉后，弹窗文字要进失败消息。"""
    import threading

    fake = FakeRun([0xFF0005])
    monkeypatch.setattr(forge_writer.subprocess, "run", fake)
    monkeypatch.setattr(
        forge_writer, "_start_dialog_watcher",
        lambda tool: (threading.Event(), ["Identify Chip | Read Chip ID Error! | 确定"]),
    )
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe)})
    with pytest.raises(FlashError, match="Read Chip ID Error"):
        flasher.flash({"firmware": "fu6861_v1.0.0.bin", "sn": "", "options": {}})

def test_log_watcher_catches_communication_error(tmp_path):
    """工具写 Result.log 报通讯错误：监看线程要立刻抓到（真实运行时随后 taskkill 工具）。"""
    import os
    import time

    if os.name != "nt":
        pytest.skip("峰岹工具只在 Windows 上运行")
    tool = tmp_path / "FTMcuForgeWriter.exe"
    tool.write_bytes(b"MZ fake")
    log = tmp_path / "Result.log"
    log.write_text("", encoding="utf-8")
    stop, captured = forge_writer._start_log_watcher(tool)
    try:
        log.write_text("Failed: USB communication lost\n", encoding="utf-8")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not captured:
            time.sleep(0.1)
    finally:
        stop.set()
    assert captured and "USB communication lost" in captured[0]


def test_usb_precheck_failure_leaves_no_heartbeat_thread(firmware_repo, tool_exe, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(forge_writer, "_present_fortior_devices", lambda vid: set())
    real_thread = threading.Thread
    created_names: list[str] = []

    def capture_thread(*args, **kwargs):
        created_names.append(str(kwargs.get("name") or ""))
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(forge_writer.threading, "Thread", capture_thread)
    progress_calls: list[int] = []
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe), "chip_index": 7})
    with pytest.raises(FlashError, match="未检测到峰岹烧录器"):
        flasher._run_tool(1, None, 5000,
                          lambda percent, message: progress_calls.append(percent), "烧录")
    time.sleep(0.05)
    assert not [name for name in created_names if name.startswith("forge-") and name.endswith("-beat")]
    assert not [t for t in threading.enumerate() if t.name.startswith("forge-") and t.name.endswith("-beat")]
    time.sleep(2.1)
    assert len(progress_calls) == 1


def test_watcher_start_failure_stops_started_watchers_without_heartbeat(firmware_repo, tool_exe, monkeypatch):
    import threading

    dialog_stop = threading.Event()
    monkeypatch.setattr(forge_writer, "_start_dialog_watcher", lambda tool: (dialog_stop, []))

    def fail_log_watcher(tool, stall_seconds=60.0):
        raise RuntimeError("watcher start failed")

    monkeypatch.setattr(forge_writer, "_start_log_watcher", fail_log_watcher)
    real_thread = threading.Thread
    beat_names: list[str] = []

    def capture_thread(*args, **kwargs):
        name = str(kwargs.get("name") or "")
        if name.endswith("-beat"):
            beat_names.append(name)
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(forge_writer.threading, "Thread", capture_thread)
    flasher = ForgeWriterFlasher({"tool_path": str(tool_exe), "chip_index": 7})
    with pytest.raises(RuntimeError, match="watcher start failed"):
        flasher._run_tool(1, None, 5000, None, "烧录")
    assert dialog_stop.is_set()
    assert beat_names == []
