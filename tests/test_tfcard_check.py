"""TF 卡快速检测（tfcard_check）与 TF 卡整包上传前置卡检测的回归测试。

背景：A1S 固件对未格式化卡不自动挂载（format_if_mount_failed=0，见
docs/A1S_TFCARD_UPGRADE.md §5），空卡场景要求「固件升级 → 卡检测 → TF 整包上传」；
检测项把「卡没挂上」与「上传/升级失败」区分开，失败不抛异常、由流程断言 ok。
"""
from __future__ import annotations

import zipfile

import pytest

import testsystem.protocols as protocols_module
from testsystem.protocols import create_protocol


def _make_bundle(tmp_path) -> None:
    tfcard_dir = tmp_path / "tfcard"
    tfcard_dir.mkdir()
    with zipfile.ZipFile(tfcard_dir / "A1SATC-TFcard-test.zip", "w") as zf:
        zf.writestr("config.txt", b"x")


def test_tfcard_check_ok_on_mounted_card() -> None:
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        res = p.execute("tfcard_check", {})
        assert res["ok"] is True and res["mounted"] is True and res["path"] == "/sd"
        assert res["entries"] >= 1 and "卡已挂载" in res["reason"]
    finally:
        p.close()


def test_tfcard_check_ok_on_empty_formatted_card() -> None:
    """已格式化但没文件的卡（固件 ls 空目录回结束帧）必须判通过——这是空卡场景的主路径。"""
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        sim = p._io.device
        sim.files.clear()
        sim.dirs.add("/sd")
        res = p.execute("tfcard_check", {})
        assert res["ok"] is True and res["mounted"] is True and res["entries"] == 0
    finally:
        p.close()


def test_tfcard_check_reports_unmounted_without_raising(monkeypatch) -> None:
    """未插卡/未格式化时设备报错或不应答：归一成 ok=False + 原因，不抛异常。"""
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        def timeout_reply(data, *args, **kwargs):
            raise protocols_module.ProtocolError(protocols_module.CarveraProtocol.TIMEOUT_MESSAGE)

        monkeypatch.setattr(p, "request", timeout_reply)
        res = p.execute("tfcard_check", {})
        assert res["ok"] is False and res["mounted"] is False
        assert "未应答" in res["reason"] and "FAT32" in res["reason"]

        def denied(data, *args, **kwargs):
            raise protocols_module.ProtocolError("设备返回错误：Could not open directory!")

        monkeypatch.setattr(p, "request", denied)
        res = p.execute("tfcard_check", {"path": "/sd", "label": "升级前检测"})
        assert res["ok"] is False and "升级前检测" in res["reason"]
    finally:
        p.close()


def test_tfcard_check_rejects_bad_path() -> None:
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        with pytest.raises(protocols_module.ProtocolError, match="非法"):
            p.execute("tfcard_check", {"path": "/sd/../etc"})
    finally:
        p.close()


def test_upload_tfcard_bundle_aborts_when_card_missing(monkeypatch, tmp_path) -> None:
    """整包上传在 mkdir 前先做卡检测：卡没挂上直接中止并给出明确原因。"""
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path)
    _make_bundle(tmp_path)
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        monkeypatch.setattr(p, "_tfcard_check", lambda params: {"ok": False, "reason": "卡没挂上"})
        with pytest.raises(protocols_module.ProtocolError, match="卡没挂上"):
            p.execute("upload_tfcard_bundle", {})
        # 包没有上传：仿真器预置的 config.txt 没有被包内容覆盖
        assert p._io.device.files["/sd/config.txt"] != b"x"
    finally:
        p.close()
