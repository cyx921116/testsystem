"""主数据服务端的数据备份与维护（对齐终端的同款能力）。

覆盖：备份的建 / 列 / 下 / 删与权限（默认仅管理员，分配 ``system`` 后开放）、维护清理真正消费看板设置的
``aging_pass_keep_days``（此前只有设置没有清理逻辑）、自动备份的 24 小时节奏、
云端角色没有这组接口、恢复的按角色校验（终端备份与 hub 备份互不通用）。
"""
from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from testsystem.backup import BackupError, BackupManager, restore_backup
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage

from hub_console_helpers import FIRMWARE_BYTES, login, make_hub


def _client(tmp_path: Path) -> TestClient:
    db, app = make_hub(tmp_path)
    db.save_setting("dashboard", {"aging_pass_keep_days": 30})
    return TestClient(app)


def test_backup_create_list_download_delete(tmp_path) -> None:
    """手动备份：建出来带库名 hub.db，列表可见、可下载、可删除。"""
    db, app = make_hub(tmp_path)
    login(client := TestClient(app))
    # 固件仓放一个文件，备份里应该带着它
    (tmp_path / "firmware").mkdir(exist_ok=True)
    (tmp_path / "firmware" / "app.hex").write_bytes(FIRMWARE_BYTES)

    created = client.post("/api/hub/backup")
    assert created.status_code == 201, created.text
    assert created.json()["firmware_files"] == 1

    listed = client.get("/api/hub/backup")
    assert listed.status_code == 200 and [item["name"] for item in listed.json()] == [created.json()["name"]]
    assert listed.json()[0]["auto"] is False

    downloaded = client.get(f"/api/hub/backup/{created.json()['name']}/download")
    assert downloaded.status_code == 200 and downloaded.headers["content-type"].startswith("application/zip")
    with zipfile.ZipFile(__import__("io").BytesIO(downloaded.content)) as archive:
        assert archive.read("hub.db")
        assert archive.namelist().count("firmware/app.hex") == 1
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["db"]["name"] == "hub.db"

    assert client.delete(f"/api/hub/backup/{created.json()['name']}").status_code == 200
    assert client.get("/api/hub/backup").json() == []
    # 不存在的与名字不合法的
    assert client.delete("/api/hub/backup/testsystem-20990101-000000.zip").status_code == 404
    assert client.get("/api/hub/backup/../secret/download").status_code == 404


def test_backup_permissions_by_system_feature(tmp_path) -> None:
    """备份与维护归 system 功能：默认仅管理员；管理员分配给工程师后可查、建、删，收回后恢复拒绝。"""
    db, app = make_hub(tmp_path)
    login(admin := TestClient(app))
    assert admin.post("/api/auth/users", json={
        "username": "eng1", "display_name": "工程师", "role": "engineer", "password": "engineer123",
    }).status_code == 201
    engineer = TestClient(app)
    login(engineer, "eng1", "engineer123")

    assert engineer.get("/api/hub/backup").status_code == 403
    assert engineer.post("/api/hub/backup").status_code == 403
    assert engineer.post("/api/hub/maintenance/purge").status_code == 403

    current = engineer.get("/api/auth/me").json()["user"]["features"]
    assert admin.put("/api/auth/users/eng1/features", json={"features": current + ["system"]}).status_code == 200
    assert engineer.get("/api/hub/backup").status_code == 200
    assert engineer.post("/api/hub/backup").status_code == 201
    assert admin.post("/api/hub/backup").status_code == 201
    name = admin.get("/api/hub/backup").json()[0]["name"]
    assert engineer.delete(f"/api/hub/backup/{name}").status_code == 200

    assert admin.put("/api/auth/users/eng1/features", json={"features": current}).status_code == 200
    assert engineer.get("/api/hub/backup").status_code == 403
    assert name not in [item["name"] for item in admin.get("/api/hub/backup").json()]
    assert admin.post("/api/hub/backup").status_code == 201


def test_maintenance_purge_consumes_aging_keep_days(tmp_path) -> None:
    """aging_pass_keep_days 有值才清、只清过期的 PASS 轮次；0/未设置 = 永久保留。"""
    db, app = make_hub(tmp_path)
    login(client := TestClient(app))
    for local_id, started in ((1, "2020-01-01T00:00:00Z"), (2, "2099-01-01T00:00:00Z"), (3, "2020-06-01T00:00:00Z")):
        db.execute(
            "INSERT INTO aging_cycles(station_code, local_id, job_id, channel_no, cycle_no, sn, status, started_at, received_at) "
            "VALUES ('ST-1', ?, 'j1', 1, ?, 'SN-1', ?, ?, ?)",
            (local_id, local_id, "FAIL" if local_id == 3 else "PASS", started, started),
        )
    # 未设置保留天数：什么都不清
    result = app.state.maintenance.run_once()
    assert result["cycles"] == 0 and result["errors"] == []
    assert db.one("SELECT COUNT(*) AS c FROM aging_cycles")["c"] == 3

    db.save_setting("dashboard", {"aging_pass_keep_days": 30})
    result = app.state.maintenance.run_once()
    assert result["cycles"] == 1  # 只清 2020 年那条过期的 PASS；FAIL 与未来的 PASS 不动
    remaining = {row["local_id"] for row in db.all("SELECT local_id FROM aging_cycles")}
    assert remaining == {2, 3}


def test_maintenance_auto_backup_interval(tmp_path) -> None:
    """自动备份：首轮建一份（auto=True），24 小时内不再重复建；手动备份不占自动的名额。"""
    _db, app = make_hub(tmp_path)
    first = app.state.maintenance.run_once()
    assert first["backup"] is not None and first["backup"]["auto"]
    assert app.state.maintenance.run_once()["backup"] is None


def test_cloud_has_no_backup_routes(tmp_path) -> None:
    """云端没有备份 / 维护接口（多库目录按站点手工恢复）。"""
    db = HubDatabase(tmp_path / "hub.db")
    db.initialize()
    from testsystem.hub.app import create_app

    app = create_app(role="cloud", database=db, storage=ArtifactStorage(tmp_path / "art"), uplink_autostart=False)
    client = TestClient(app)
    login(client)
    assert client.get("/api/hub/backup").status_code == 404
    assert client.post("/api/hub/maintenance/purge").status_code == 404


def _write_hub_backup(path: Path, db_name: str = "hub.db") -> None:
    staging = path.parent / "staging.db"
    if staging.exists():
        staging.unlink()
    connection = sqlite3.connect(staging)
    try:
        connection.execute("CREATE TABLE t(x)")
        connection.commit()
    finally:
        connection.close()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(staging, db_name)
        archive.writestr("manifest.json", json.dumps({"format": 1, "db": {"name": db_name, "bytes": staging.stat().st_size}}))
    staging.unlink()


def test_restore_is_role_checked(tmp_path) -> None:
    """恢复按角色校验：hub 备份恢复到 hub 数据目录成功；终端备份被拒绝并说明角色不同。"""
    data_dir = tmp_path / "hub-data"
    data_dir.mkdir()
    (data_dir / "hub.db").write_bytes(b"old")
    hub_zip = tmp_path / "hub.zip"
    _write_hub_backup(hub_zip)
    restore_backup(hub_zip, data_dir, db_file_name="hub.db", pid_file_name="testsystem-hub.pid")
    connection = sqlite3.connect(data_dir / "hub.db")
    try:
        assert connection.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
    finally:
        connection.close()
    assert (data_dir / "restore-previous").is_dir()

    terminal_zip = tmp_path / "terminal.zip"
    _write_hub_backup(terminal_zip, db_name="testsystem.db")
    try:
        restore_backup(terminal_zip, data_dir, db_file_name="hub.db", pid_file_name="testsystem-hub.pid")
        raise AssertionError("终端备份不应能恢复到 hub")
    except BackupError as exc:
        assert "角色不同" in str(exc)


def test_backup_manager_zip_entry_matches_db_file_name(tmp_path) -> None:
    """BackupManager 的 zip 条目名跟库文件同名（终端 testsystem.db、Hub hub.db）。"""
    from testsystem.database import Database

    db = Database(tmp_path / "custom.db")
    db.initialize()
    manager = BackupManager(db, db_file_name="custom.db")
    created = manager.create()
    with zipfile.ZipFile(manager.path(created["name"])) as archive:
        assert archive.read("custom.db")
    # 默认名字的库不用传参，条目就是 testsystem.db
    default_db = Database(tmp_path / "testsystem.db")
    default_db.initialize()
    default_manager = BackupManager(default_db)
    created_default = default_manager.create()
    with zipfile.ZipFile(default_manager.path(created_default["name"])) as archive:
        assert "testsystem.db" in archive.namelist()
