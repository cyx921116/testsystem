from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import cc2530 as cc2530_module
from testsystem.flashers.cc2530 import CC2530Flasher

#: 最小 Intel HEX：4 字节数据 @0，登记时按地址范围解析
HEX_DATA = b":020000040000FA\n:0400000001020304F2\n:00000001FF\n"


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    """独立数据目录：登记一个 CC2530 HEX 和一个 BIN（BIN 用于验证拒绝）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    hex_file = tmp_path / "cc2530_v1.0.0.hex"
    hex_file.write_bytes(HEX_DATA)
    register_firmware(hex_file, version="1.0.0")
    bin_file = tmp_path / "cc2530_v1.0.0.bin"
    bin_file.write_bytes(b"\x00" * 64)
    register_firmware(bin_file, version="1.0.0")
    return tmp_path


@pytest.fixture()
def tool_dir(tmp_path):
    """假的 SmartRF 安装目录（bin/SmartRFProgConsole.exe 只要存在，不会真的执行）。"""
    tool = tmp_path / "SmartRF Tools" / "Flash Programmer" / "bin" / "SmartRFProgConsole.exe"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"MZ fake")
    return tool.parent


class FakeRun:
    """替身 subprocess.run：按脚本回放 (退出码, 输出)。"""

    def __init__(self, results: list[tuple[int, str]]):
        self.results = list(results)
        self.calls: list[str] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, command: Any, **kwargs: Any):
        text = command if isinstance(command, str) else " ".join(command)
        self.calls.append(text)
        self.kwargs.append(kwargs)
        code, output = self.results.pop(0) if self.results else (0, "")
        return subprocess.CompletedProcess(args=text, returncode=code, stdout=output, stderr="")


def test_bundled_tool_is_in_vendor():
    """tool_path 留空时解析到项目自带的 SmartRF 工具（发行包由构建脚本整目录带上）。"""
    tool, source = CC2530Flasher({})._resolve_tool()
    assert source == "bundled"
    assert tool is not None
    assert tool.name == "SmartRFProgConsole.exe"
    assert tool.parent.name == "bin"
    assert tool.is_file()


def test_command_line_uses_directory_or_exe(tool_dir, tmp_path):
    firmware = tmp_path / "fw dir" / "app.hex"
    flasher = CC2530Flasher({"tool_path": str(tool_dir)})  # 填安装目录也认
    line = flasher._command_line(firmware, "EPV")
    assert line.startswith(f'"{tool_dir / "SmartRFProgConsole.exe"}"')
    assert " S EPV " in line
    assert f'F="{firmware}"' in line

    flasher = CC2530Flasher({"tool_path": str(tool_dir / "SmartRFProgConsole.exe"), "board_id": "2"})
    line = flasher._command_line(firmware, "P")
    assert " S(2) P " in line


def test_action_follows_flash_options():
    flasher = CC2530Flasher({})
    assert flasher._action({"erase": True, "verify": True}) == "EPV"
    assert flasher._action({"erase": True, "verify": False}) == "EP"
    assert flasher._action({"erase": False, "verify": True}) == "PV"
    assert flasher._action({"erase": False, "verify": False}) == "P"
    # 显式配置优先于请求选项
    assert CC2530Flasher({"action": "CE"})._action({"erase": True}) == "CE"
    with pytest.raises(FlashError, match="不支持的 SmartRF 烧录动作"):
        CC2530Flasher({"action": "XX"})._action({})


def test_flash_success(firmware_repo, tool_dir, monkeypatch):
    fake = FakeRun([(0, "Erase, program and verify OK\n")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    flasher = CC2530Flasher({"tool_path": str(tool_dir)})
    result = flasher.flash({"firmware": "cc2530_v1.0.0.hex", "sn": "SN-CC", "options": {}})
    assert result["ok"] is True
    assert result["backend"] == "cc2530"
    assert "EPV" in result["message"]
    assert len(fake.calls) == 1
    assert fake.kwargs[0]["cwd"] == str(tool_dir)


def test_flash_rejects_zero_exit_with_error_output(firmware_repo, tool_dir, monkeypatch):
    """TI 没公开返回码表：返回 0 但输出有 ERROR 也必须判失败。"""
    fake = FakeRun([(0, "ERROR: Verify failed at 0x0000")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    with pytest.raises(FlashError, match="Verify failed"):
        CC2530Flasher({"tool_path": str(tool_dir)}).flash(
            {"firmware": "cc2530_v1.0.0.hex", "options": {}})


def test_flash_requires_ok_marker(firmware_repo, tool_dir, monkeypatch):
    """有输出但没有 OK：视为失败，避免把“看起来跑完了”误判为成功。"""
    fake = FakeRun([(0, "Programming flash...\n")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    with pytest.raises(FlashError, match="没有返回成功标识"):
        CC2530Flasher({"tool_path": str(tool_dir)}).flash(
            {"firmware": "cc2530_v1.0.0.hex", "options": {}})


def test_flash_no_debugger_failure(firmware_repo, tool_dir, monkeypatch):
    fake = FakeRun([(3, "Could not locate any EBs")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    flasher = CC2530Flasher({"tool_path": str(tool_dir)})
    with pytest.raises(FlashError, match="CC Debugger"):
        flasher.flash({"firmware": "cc2530_v1.0.0.hex", "options": {}})


def test_flash_reports_tool_output(firmware_repo, tool_dir, monkeypatch):
    fake = FakeRun([(1, "ERROR: Verify failed at 0x0000")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    flasher = CC2530Flasher({"tool_path": str(tool_dir)})
    with pytest.raises(FlashError, match="Verify failed"):
        flasher.flash({"firmware": "cc2530_v1.0.0.hex", "options": {}})


def test_bin_firmware_rejected(firmware_repo, tool_dir):
    flasher = CC2530Flasher({"tool_path": str(tool_dir)})
    with pytest.raises(FlashError, match="只支持 Intel HEX"):
        flasher.flash({"firmware": "cc2530_v1.0.0.bin", "options": {}})


def test_probe_reports_ready(tool_dir, monkeypatch):
    fake = FakeRun([(2, "Texas Instruments SmartRF Flash Programmer v1.13.10\n")])
    monkeypatch.setattr(cc2530_module.subprocess, "run", fake)
    result = CC2530Flasher({"tool_path": str(tool_dir)}).probe()
    assert result["ok"] is True
    assert "SmartRF" in result["message"]
