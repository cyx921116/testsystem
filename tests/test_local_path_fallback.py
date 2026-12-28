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


def test_bundled_nc_dir_fallback_for_relative_and_dev_paths(tmp_path, monkeypatch) -> None:
    bundled = tmp_path / "bundled_nc"
    bundled.mkdir()
    payload = b"G21\nG53 G0 X-55 Y-125\n" * 20
    nc_file = bundled / "led-fatigue-test-a1s.nc"
    nc_file.write_bytes(payload)
    data_root = tmp_path / "fresh_data"  # 全新产线电脑：数据目录下还没有 nc/
    monkeypatch.setattr(protocols_module, "data_dir", lambda: data_root)
    monkeypatch.setattr(protocols_module, "_bundled_nc_dir", lambda: bundled)
    drive = _missing_drive_letter()

    # 相对路径和旧开发机绝对路径都能回退到发布包内置 NC
    assert protocols_module.CarveraProtocol._resolve_local_existing_file("nc/led-fatigue-test-a1s.nc", "nc") == nc_file
    dev_path = f"{drive}:/PythonPro/PythonPro-test/data/nc/led-fatigue-test-a1s.nc"
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(dev_path, "nc") == nc_file

    # 数据目录放了同名文件时现场覆盖优先于内置
    (data_root / "nc").mkdir(parents=True)
    override = data_root / "nc" / "led-fatigue-test-a1s.nc"
    override.write_bytes(b"G21\n; local override\n")
    assert protocols_module.CarveraProtocol._resolve_local_existing_file("nc/led-fatigue-test-a1s.nc", "nc") == override

    # 内置 NC 作为数据源走通真实模拟 upload_file（不连真机）
    override.unlink()
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        res = p.execute("upload_file", {"path": "/sd/gcodes/led-fatigue-test-a1s.nc", "local_path": "nc/led-fatigue-test-a1s.nc", "timeout_ms": 3000})
        assert isinstance(res, dict)
        assert p._io.device.files["/sd/gcodes/led-fatigue-test-a1s.nc"] == payload
    finally:
        p.close()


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


def test_upload_tfcard_bundle_overwrites_and_keeps_unrelated_files(tmp_path, monkeypatch) -> None:
    import zipfile

    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    tfcard_dir = tmp_path / "tfcard"
    tfcard_dir.mkdir()
    entries = {
        "config.txt": b"new-config-123",
        "config.default": b"default-cfg",
        "factory.ini": b"Machine_Model=5\nAtc_enable=1\n",
        ".VCal/VCalInput.json": b'{"threshold": 1}',
        "gcodes/Examples/Tests/kongpao-a1satc.nc": b"G21\n" * 100,
        "gcodes/a.md5": b"0123456789abcdef",
    }
    bundle = tfcard_dir / "A1SATC-TFcard-v0.0.14.0.0.10.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in entries.items():
            zf.writestr(rel, content)
    with zipfile.ZipFile(tfcard_dir / "A1S-TFcard-v0.0.14.0.0.10.zip", "w") as zf:
        zf.writestr("factory.ini", b"Machine_Model=6\nAtc_enable=0\n")

    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        sim = p._io.device
        sim.files["/sd/config.txt"] = b"OLD"
        sim.files["/sd/keep-me.nc"] = b"KEEP"
        res = p.execute("upload_tfcard_bundle", {"variant": "A1SATC"})
        assert res["ok"] is True and res["files"] == len(entries)
        assert res["bytes"] == sum(len(v) for v in entries.values())
        for rel, content in entries.items():
            assert sim.files[f"/sd/{rel}"] == content
        assert sim.files["/sd/keep-me.nc"] == b"KEEP"

        res_a1s = p.execute("upload_tfcard_bundle", {"bundle": "A1S-TFcard-v0.0.14.0.0.10.zip", "variant": "A1S"})
        assert res_a1s["files"] == 1
        assert sim.files["/sd/factory.ini"] == b"Machine_Model=6\nAtc_enable=0\n"
        assert sim.files["/sd/config.txt"] == b"new-config-123"
    finally:
        p.close()


def test_upload_tfcard_bundle_rejects_zip_slip_and_missing(tmp_path, monkeypatch) -> None:
    import zipfile

    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    tfcard_dir = tmp_path / "tfcard"
    tfcard_dir.mkdir()
    bad = tfcard_dir / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("../evil.txt", b"bad")
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        with pytest.raises(protocols_module.ProtocolError, match="非法路径条目"):
            p.execute("upload_tfcard_bundle", {"bundle": str(bad)})
        assert "/evil.txt" not in p._io.device.files
        with pytest.raises(protocols_module.ProtocolError, match="找不到 TF 卡文件包"):
            p.execute("upload_tfcard_bundle", {"bundle": "ghost.zip"})
    finally:
        p.close()
