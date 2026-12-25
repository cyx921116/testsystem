"""发布包跨机器部署时的本地文件路径回退解析测试（开发机绝对路径 → 运行数据目录）。"""
from __future__ import annotations

from pathlib import Path

import pytest

import testsystem.protocols as protocols_module
from testsystem.protocols import create_protocol


def _missing_drive_letter() -> str:
    for ch in "ZYXWVUTSRQPONMLK":
        if not Path(f"{ch}:/").exists():
            return ch
    pytest.skip("本机所有盘符都已占用")


def test_resolve_local_existing_file_prefers_original_then_data_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    (tmp_path / "nc").mkdir()
    (tmp_path / "firmware" / "packages").mkdir(parents=True)
    nc_file = tmp_path / "nc" / "led-fatigue-test-a1s.nc"
    nc_file.write_text("G21\n", encoding="utf-8")
    pkg_file = tmp_path / "firmware" / "packages" / "firmware-v0.0.13.0.0.9.bin"
    pkg_file.write_bytes(b"PK")

    orig = tmp_path / "elsewhere.nc"
    orig.write_text("G0\n", encoding="utf-8")
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(str(orig), "nc") == orig

    drive = _missing_drive_letter()
    dev_nc = f"{drive}:\\PythonPro\\PythonPro-test\\data\\nc\\led-fatigue-test-a1s.nc"
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(dev_nc, "nc") == nc_file

    dev_pkg = f"{drive}:/PythonPro/PythonPro-test/src/data/firmware/packages/firmware-v0.0.13.0.0.9.bin"
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(
        dev_pkg, Path("firmware") / "packages",
    ) == pkg_file

    ghost = f"{drive}:\\PythonPro\\data\\nc\\ghost.nc"
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(ghost, "nc") == Path(ghost)


def test_play_local_path_falls_back_to_data_nc_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    (tmp_path / "nc").mkdir()
    target = tmp_path / "nc" / "sample.nc"
    target.write_bytes(b"G21\n")
    drive = _missing_drive_letter()

    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 1000})
    captured: list[dict] = []
    monkeypatch.setattr(p, "_upload_file", lambda params, t: captured.append(params) or {"ok": True})
    p._upload_local_if_given({"local_path": f"{drive}:/dev/data/nc/sample.nc"}, "/sd/gcodes/sample.nc", 1000)
    assert captured and Path(captured[0]["local_path"]) == target


def test_firmware_package_path_falls_back_to_data_firmware_packages(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    pkg_dir = tmp_path / "firmware" / "packages"
    pkg_dir.mkdir(parents=True)
    pkg = pkg_dir / "firmware-v0.0.13.0.0.9.bin"
    pkg.write_bytes(b"\xee\x73\x51\x4d" + b"\x00" * 64)
    drive = _missing_drive_letter()
    resolved = protocols_module.CarveraProtocol._resolve_local_existing_file(
        f"{drive}:/PythonPro/src/data/firmware/packages/firmware-v0.0.13.0.0.9.bin",
        Path("firmware") / "packages",
    )
    assert resolved == pkg


def test_download_local_path_falls_back_when_drive_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    drive = _missing_drive_letter()
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    try:
        out = p.execute("download_file", {
            "path": "/sd/config.txt", "local_path": f"{drive}:/PythonPro/data/download/config.txt", "timeout_ms": 2000,
        })
        saved = tmp_path / "download" / "config.txt"
        assert saved.is_file() and saved.stat().st_size > 0
        assert Path(out["local_path"]) == saved
    finally:
        p.close()
