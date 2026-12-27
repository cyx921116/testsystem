"""数据备份的内容与恢复（格式 2）：数据目录下的现网数据全部进备份、三种备份类型与各自的轮换、
安装更新前的快照跳过大目录、磁盘空间保护、恢复时按清单逐个替换目录，以及旧格式（格式 1）照样能恢复。"""
from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from testsystem import backup, config
from testsystem.backup import BackupError, BackupManager, restore_backup
from testsystem.database import Database
from testsystem.version import APP_VERSION


@pytest.fixture()
def site(tmp_path):
    """一个带满现网数据的数据目录：固件仓、运行包、TF 卡、NC、图片、同步外发箱、报告，外加不该进备份的日志 / 更新缓存。"""
    data_dir = tmp_path / "data"
    database = Database(data_dir / "testsystem.db")
    database.initialize()
    database.save_setting("station_id", "STATION-A")
    for name, files in {
        "firmware": {"v1/app.bin": b"\x01\x02", "v2/app.bin.gz": b"\x1f\x8b"},
        "artifacts": {"run-1.zip": b"PK-run", "2026/report.json": b"{}"},
        "tfcard": {"bundle.zip": b"PK-bundle"},
        "nc": {"part.nc": b"G1 X0"},
        "camera_images": {"shot.jpg": b"\xff\xd8\xff"},
        "reports": {"r1.html": b"<html>"},
        "sync-outbox": {"0001.json": b"{}"},
        "logs": {"testsystem.log": "old log"},
        "updates": {"testsystem-9.0.0-windows-x64.zip": b"PK-update"},
        "restore-previous": {"20260101-000000/testsystem.db": b"SQLite format 3\x00old"},
    }.items():
        for relative, content in files.items():
            path = data_dir / name / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)
    (data_dir / "station-identity.json").write_text('{"station": "A"}', encoding="utf-8")
    (data_dir / "testsystem.pid").write_text("4242", encoding="utf-8")
    conf = tmp_path / "testsystem.conf"
    conf.write_text("[server]\nport = 8000\n", encoding="utf-8")
    config.set_active_settings(config.Settings(
        host="127.0.0.1", port=8000, data_dir=data_dir, secure_cookie=False, login_hints=False,
        log_level="info", config_path=conf,
    ))
    try:
        yield SimpleNamespace(tmp_path=tmp_path, data_dir=data_dir, database=database, conf=conf,
                              manager=BackupManager(database))
    finally:
        config.reset_active_settings()


def _manifest(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        return json.loads(archive.read(backup.MANIFEST_NAME))


def _names(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return sorted(archive.namelist())


def test_backup_covers_whole_data_dir_and_config(site):
    created = site.manager.create()
    archive = Path(created["path"])
    assert archive == site.manager.directory / created["name"]
    assert created["kind"] == "manual" and created["auto"] is False and created["path"] == str(archive)
    assert created["dirs"] == ["artifacts", "camera_images", "firmware", "nc", "reports", "sync-outbox", "tfcard"]
    manifest = _manifest(archive)
    assert manifest["format"] == backup.MANIFEST_FORMAT and manifest["kind"] == "manual"
    assert manifest["app_version"] == APP_VERSION and manifest["db"]["name"] == "testsystem.db"
    assert manifest["files"] == ["station-identity.json"] and manifest["conf"] == ["testsystem.conf"]
    assert manifest["skipped"] == [] and manifest["firmware_files"] == 2
    assert {entry["name"]: entry["files"] for entry in manifest["dirs"]} == {
        "artifacts": 2, "camera_images": 1, "firmware": 2, "nc": 1, "reports": 1, "sync-outbox": 1, "tfcard": 1,
    }
    names = _names(archive)
    # 数据目录下的现网数据全在；日志、更新包缓存、恢复留档、备份自己、PID 文件不进备份
    assert {"artifacts/run-1.zip", "artifacts/2026/report.json", "tfcard/bundle.zip", "nc/part.nc", "camera_images/shot.jpg",
            "sync-outbox/0001.json", "reports/r1.html", "station-identity.json", "conf/testsystem.conf",
            "firmware/v1/app.bin", "testsystem.db", backup.MANIFEST_NAME} <= set(names)
    assert not any(name.startswith(("logs/", "updates/", "restore-previous/", "backups/")) for name in names)
    assert "testsystem.pid" not in names
    # 压缩包里的固件仓文件内容原样
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read("tfcard/bundle.zip") == b"PK-bundle"
        assert bundle.read("firmware/v2/app.bin.gz") == b"\x1f\x8b"
    # 列表里能看到类型与带了哪些目录
    listed = site.manager.list()
    assert [item["name"] for item in listed] == [created["name"]]
    assert listed[0]["kind"] == "manual" and listed[0]["dirs"] == created["dirs"] and listed[0]["auto"] is False


def test_backup_kinds_and_rotation(site):
    manual = site.manager.create()
    auto = site.manager.create(auto=True)
    snapshot = site.manager.create(kind="pre-update")
    assert manual["name"].startswith("testsystem-20") and "auto-" not in manual["name"]
    assert auto["name"].startswith("testsystem-auto-") and auto["auto"] is True and auto["kind"] == "auto"
    assert snapshot["name"].startswith("testsystem-pre-update-")
    assert snapshot["auto"] is False and snapshot["kind"] == "pre-update"
    assert _manifest(Path(snapshot["path"]))["kind"] == "pre-update"
    assert sorted(item["kind"] for item in site.manager.list()) == ["auto", "manual", "pre-update"]
    assert site.manager.create()["kind"] == "manual"
    with pytest.raises(BackupError, match="未知的备份类型"):
        site.manager.create(kind="weekly")
    # 自动备份的轮换只动自动备份；安装前快照单独轮换；手动备份永远不动
    assert site.manager.prune(0) == 1
    assert sorted(item["kind"] for item in site.manager.list()) == ["manual", "manual", "pre-update"]
    more = [site.manager.create(kind="pre-update")["name"] for _ in range(3)]
    assert site.manager.prune_pre_update(2) == 2
    assert sorted(item["name"] for item in site.manager.list() if item["kind"] == "pre-update") == sorted(more[-2:])
    # 最近一份自动备份的时间只看自动备份（安装前快照再新也不算）
    assert site.manager.latest_auto_time() is None
    site.manager.create(auto=True)
    assert site.manager.latest_auto_time() is not None


def test_pre_update_snapshot_skips_huge_dirs(site, monkeypatch):
    """安装更新前的快照对超过上限的目录跳过并记在清单里；手动 / 自动备份照常带上。"""
    monkeypatch.setattr(backup, "SNAPSHOT_DIR_LIMIT", 300)
    (site.data_dir / "artifacts" / "big.bin").write_bytes(b"x" * 400)
    snapshot = site.manager.create(kind="pre-update")
    manifest = _manifest(Path(snapshot["path"]))
    assert [entry["name"] for entry in manifest["skipped"]] == ["artifacts"] and "300" not in manifest["skipped"][0]["reason"]
    assert "artifacts" not in snapshot["dirs"] and snapshot["skipped"] == 1
    full = site.manager.create()
    assert "artifacts" in full["dirs"] and full["skipped"] == 0
    assert site.manager.create(auto=True)["dirs"] == full["dirs"]


def test_backup_aborts_when_disk_almost_full(site, monkeypatch):
    free = SimpleNamespace(total=500 * 1024 * 1024, used=400 * 1024 * 1024, free=100 * 1024 * 1024)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: free)
    with pytest.raises(BackupError, match="磁盘剩余空间不够"):
        site.manager.create()
    assert list(site.manager.directory.iterdir()) == []  # 半截文件也不留
    monkeypatch.setattr(backup, "FREE_SPACE_MARGIN", 0)
    monkeypatch.setattr(backup, "SNAPSHOT_DIR_LIMIT", 0)
    assert site.manager.create()["path"]


def test_restore_replaces_every_listed_dir(site):
    (site.data_dir / "testsystem.pid").unlink()
    archive = site.manager.path(site.manager.create()["name"])
    # 备份之后现场继续变化：目录里加文件、改文件、删掉一个目录、多出一个备份里没有的目录
    (site.data_dir / "artifacts" / "run-2.zip").write_bytes(b"PK-new")
    (site.data_dir / "nc" / "part.nc").write_bytes(b"G1 X99")
    import shutil

    shutil.rmtree(site.data_dir / "tfcard")
    (site.data_dir / "camera_images").mkdir(exist_ok=True)
    (site.data_dir / "x_calidata").mkdir()
    (site.data_dir / "x_calidata" / "cal.json").write_text("{}", encoding="utf-8")
    (site.data_dir / "station-identity.json").write_text('{"station": "B"}', encoding="utf-8")
    site.database.save_setting("station_id", "STATION-B")
    result = restore_backup(archive, site.data_dir)
    assert result["format"] == backup.MANIFEST_FORMAT
    assert result["dirs"] == ["artifacts", "camera_images", "firmware", "nc", "reports", "sync-outbox", "tfcard"]
    assert result["files"] == ["station-identity.json"]
    # 清单里的每个目录都回到了备份时的样子（多出来的文件没了、删掉的目录回来了），库也是
    assert sorted(path.name for path in (site.data_dir / "artifacts").iterdir()) == ["2026", "run-1.zip"]
    assert (site.data_dir / "nc" / "part.nc").read_bytes() == b"G1 X0"
    assert (site.data_dir / "tfcard" / "bundle.zip").read_bytes() == b"PK-bundle"
    assert (site.data_dir / "station-identity.json").read_text(encoding="utf-8") == '{"station": "A"}'
    assert Database(site.data_dir / "testsystem.db").setting("station_id") == "STATION-A"
    # 备份里没有的目录（比如安装前快照跳过的大目录）恢复时不动；日志、恢复留档也都还在
    assert (site.data_dir / "x_calidata" / "cal.json").is_file()
    assert (site.data_dir / "logs" / "testsystem.log").is_file() and (site.data_dir / "updates").is_dir()
    # 被换下来的东西都在 restore-previous 里，没有直接丢；备份里没有的目录不会被挪走
    moved = {path.name for path in Path(result["previous_data"]).iterdir()}
    assert {"artifacts", "nc", "station-identity.json", "testsystem.db"} <= moved
    assert not {"tfcard", "x_calidata", "logs"} & moved
    assert (Path(result["previous_data"]) / "artifacts" / "run-2.zip").is_file()
    # 配置文件只随备份留存，恢复不碰现网配置
    assert site.conf.read_text(encoding="utf-8") == "[server]\nport = 8000\n"
    assert not (site.data_dir / "conf").exists()


def _legacy_archive(path: Path, database: Database) -> Path:
    """手工造一个格式 1 的老备份：只有数据库、固件仓和清单。"""
    import tempfile

    with tempfile.TemporaryDirectory() as staging:
        staged_db = Path(staging) / "testsystem.db"
        database.backup_to(staged_db)
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.write(staged_db, "testsystem.db")
            bundle.writestr("firmware/v9/old.bin", b"\x09")
            bundle.writestr(backup.MANIFEST_NAME, json.dumps({
                "format": 1, "created_at": "2026-01-01T00:00:00Z",
                "db": {"name": "testsystem.db", "bytes": staged_db.stat().st_size}, "firmware_files": 1,
            }))
    return path


def test_restore_accepts_format_1_archives(site, tmp_path):
    (site.data_dir / "testsystem.pid").unlink()
    archive = _legacy_archive(tmp_path / "testsystem-20260101-000000.zip", site.database)
    (site.data_dir / "artifacts" / "run-9.zip").write_bytes(b"PK-keep")
    (site.data_dir / "firmware" / "v3").mkdir()
    result = restore_backup(archive, site.data_dir)
    assert result["format"] == 1 and result["dirs"] == ["firmware"] and result["files"] == []
    # 老格式只恢复数据库与固件仓：固件仓换成备份里的那一份，别的目录原样不动
    assert sorted(path.name for path in (site.data_dir / "firmware").iterdir()) == ["v9"]
    assert (site.data_dir / "artifacts" / "run-9.zip").is_file()
    assert (Path(result["previous_data"]) / "firmware" / "v1" / "app.bin").is_file()


def test_restore_rejects_unsafe_or_foreign_archives(site, tmp_path):
    (site.data_dir / "testsystem.pid").unlink()
    archive = site.manager.path(site.manager.create()["name"])
    # 终端的备份不能恢复成 Hub 的库
    with pytest.raises(BackupError, match="角色不同"):
        restore_backup(archive, site.data_dir, db_file_name="hub.db")
    # 压缩包里夹带越界条目：整份拒绝，越界的文件不会被写出来
    evil = tmp_path / "testsystem-20260101-000001.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(evil, "w") as target:
        for info in source.infolist():
            target.writestr(info, source.read(info.filename))
        target.writestr("firmware/../../evil.txt", "pwned")
    with pytest.raises(BackupError, match="内容不合法"):
        restore_backup(evil, site.data_dir)
    assert not (tmp_path / "evil.txt").exists() and not (site.data_dir.parent / "evil.txt").exists()
    # 服务在运行时拒绝恢复
    (site.data_dir / "testsystem.pid").write_text(str(os.getpid()), encoding="utf-8")
    with pytest.raises(BackupError, match="正在运行"):
        restore_backup(archive, site.data_dir)
