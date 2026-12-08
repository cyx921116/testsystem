from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import flashmagic
from testsystem.flashers.flashmagic import FlashMagicFlasher

FM_OK = "IRC watchdog reset\nRESULT: 0 operations OK\nRESULT: File verified"


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "bench_serfix_0x0.hex"
    source.write_bytes(b":10000000104E0020AD080008AD080008AD080008D4\n:00000001FF\n")
    register_firmware(source, version="1.0.0")
    return source


@pytest.fixture()
def fm_exe(tmp_path):
    """造一个假的 fm.exe（只需要文件存在，不会真的执行）。"""
    tool = tmp_path / "tools" / "Flash Magic" / "fm.exe"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"MZ fake")
    return tool


class FakeRun:
    """替身 subprocess.run：记录调用并回放退出码与输出。"""

    def __init__(self, returncode: int = 0, stdout: str = FM_OK):
        self.returncode = returncode
        self.stdout = stdout
        self.calls: list[str] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, command: str, **kwargs: Any):
        self.calls.append(command)
        self.kwargs.append(kwargs)
        return subprocess.CompletedProcess(args=command, returncode=self.returncode,
                                           stdout=self.stdout, stderr="")


def test_command_line_construction(fm_exe):
    """命令行按 Flash Magic CLI 语法拼装：器件/串口/波特率/自动进 ISP/擦除/烧录/校验。"""
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    line = flasher._command_line(r"C:\fw dir\bench.hex")
    assert line.startswith(f'"{fm_exe}"')
    assert '--device "LPC1768"' in line
    assert '--serialport "COM3"' in line
    assert "--baudrate 57600" in line  # LPC1768 实测只有 57600 autobaud 可靠
    assert "--hardwareispentry" in line
    assert "--erasedevice" in line
    assert '--program="C:\\fw dir\\bench.hex"' in line  # 含空格路径整段引号包住
    assert line.index("--erasedevice") < line.index("--program") < line.index("--verify")


def test_custom_device_baudrate_and_extra_args(fm_exe):
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM7",
                                 "device": "LPC1769", "baudrate": 115200,
                                 "extra_args": "--logfile=\"C:\\log.txt\""})
    line = flasher._command_line(r"C:\fw.hex")
    assert '--device "LPC1769"' in line and "--baudrate 115200" in line
    assert line.endswith('--logfile="C:\\log.txt"')


def test_full_flash_flow(firmware_repo, fm_exe, monkeypatch):
    """一条命令完成擦除 → 烧录 → 校验；输出带 RESULT: File verified 才算已校验。"""
    fake = FakeRun()
    monkeypatch.setattr(flashmagic.subprocess, "run", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "SN-FM", "options": {}})

    assert result["ok"] is True
    assert result["details"]["verified"] is True
    assert len(fake.calls) == 1
    assert "--erasedevice" in fake.calls[0] and '--program=' in fake.calls[0]
    # 工作目录设成工具所在目录（fm.exe 从自己的目录加载器件定义）
    assert fake.kwargs[0]["cwd"] == str(fm_exe.parent)
    assert result["details"]["device"] == "LPC1768"
    assert result["details"]["serialport"] == "COM3"


def test_missing_success_token_fails(firmware_repo, fm_exe, monkeypatch):
    """退出码 0 但输出没有 File verified（比如烧了没校验）按失败处理，不静默声称成功。"""
    fake = FakeRun(returncode=0, stdout="RESULT: 2 operations OK")
    monkeypatch.setattr(flashmagic.subprocess, "run", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="返回码 0"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_nonzero_exit_reports_output_tail(firmware_repo, fm_exe, monkeypatch):
    fake = FakeRun(returncode=1, stdout="(E) Error: Unable to autobaud")
    monkeypatch.setattr(flashmagic.subprocess, "run", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="返回码 1.*autobaud"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_timeout(firmware_repo, fm_exe, monkeypatch):
    def hang(command: str, **kwargs: Any):
        raise subprocess.TimeoutExpired(cmd=command, timeout=1)

    monkeypatch.setattr(flashmagic.subprocess, "run", hang)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "timeout_ms": 1000})
    with pytest.raises(FlashError, match="超时.*timeout_ms"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_os_error_wrapped(firmware_repo, fm_exe, monkeypatch):
    def boom(command: str, **kwargs: Any):
        raise OSError("access denied")

    monkeypatch.setattr(flashmagic.subprocess, "run", boom)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="启动失败"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_missing_serialport_rejected(firmware_repo, fm_exe):
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe)})
    with pytest.raises(FlashError, match="serialport"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_probe_and_resource_key(fm_exe):
    assert FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).probe()["ok"] is True
    assert FlashMagicFlasher({"tool_path": str(fm_exe / "missing.exe"),
                              "serialport": "COM3"}).probe()["ok"] is False
    assert FlashMagicFlasher({"serialport": r"\\.\COM10"}).resource_keys() == ["serial:COM10"]


def test_bundled_tool_used_when_tool_path_empty(tmp_path, monkeypatch):
    """tool_path 留空：用程序自带的 vendor/flash_magic/fm.exe（发布包自带）。"""
    bundled_dir = tmp_path / "vendor" / "flash_magic"
    bundled_dir.mkdir(parents=True)
    bundled_exe = bundled_dir / "fm.exe"
    bundled_exe.write_bytes(b"MZ fake")
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: bundled_dir)

    flasher = FlashMagicFlasher({"serialport": "COM3"})
    probe = flasher.probe()
    assert probe["ok"] is True and "自带" in probe["message"]
    tool, source = flasher._resolve_tool()
    assert source == "bundled" and tool == bundled_exe
    assert str(bundled_exe) in flasher._command_line(r"C:\fw.hex")


def test_bundled_tool_missing_reports_hint(tmp_path, monkeypatch):
    """没有自带工具也没有 tool_path：probe/flash 给出可读的处理指引。"""
    empty_vendor = tmp_path / "vendor" / "flash_magic"
    empty_vendor.mkdir(parents=True)
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: empty_vendor)

    probe = FlashMagicFlasher({"serialport": "COM3"}).probe()
    assert probe["ok"] is False and "vendor/flash_magic" in probe["message"]
    with pytest.raises(FlashError, match="vendor/flash_magic"):
        FlashMagicFlasher({"serialport": "COM3"})._command_line(r"C:\fw.hex")


def test_explicit_tool_path_overrides_bundled(fm_exe, tmp_path, monkeypatch):
    """显式 tool_path 优先于自带工具（比如工位装了完整版 Flash Magic）。"""
    bundled_dir = tmp_path / "vendor" / "flash_magic"
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "fm.exe").write_bytes(b"MZ bundled")
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: bundled_dir.parent)

    tool, source = FlashMagicFlasher({"tool_path": str(fm_exe)})._resolve_tool()
    assert source == "configured" and tool == Path(fm_exe)


def test_reset_false_note(firmware_repo, fm_exe, monkeypatch):
    """Flash Magic 烧完芯片自动复位运行：reset=false 无法执行，记录说明。"""
    fake = FakeRun()
    monkeypatch.setattr(flashmagic.subprocess, "run", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {"reset": False}})
    assert "reset_note" in result["details"]
