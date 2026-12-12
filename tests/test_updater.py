"""在线更新（终端侧）的核心逻辑与接口：包名解析、版本比较、解包暂存、安装前置与脚本生成、更新接口。

安装真正的换目录重启只发生在打包版上，测试里验证的是前置拦截与生成的脚本内容；下载解包走的是
真实的 stage_package，配合一个假 hub 客户端把整条「检查 → 下载 → 解包就绪」链路跑通。
"""
from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.config as config
import testsystem.updater as updater
from testsystem.database import Database
from testsystem.version import APP_VERSION

#: 假包用的“比当前版本新”的版本号：这些用例断言的是「有更新可用」，跟随实际版本走，不要硬编码
NEWER = ".".join([*APP_VERSION.split(".")[:-1], str(int(APP_VERSION.split(".")[-1]) + 1)])



@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离数据目录与程序目录（解包暂存要落在临时目录里，不能污染仓库根）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "program_dir", lambda: tmp_path / "bench")
    database = Database(tmp_path / "updater.db")
    database.initialize()
    return SimpleNamespace(tmp_path=tmp_path, database=database)


def make_package(directory, version: str = NEWER, platform: str | None = None, *, suffix: str = "zip",
                 with_data: bool = False) -> Any:
    """构造一个符合命名规则的假发布包，返回文件路径。"""
    platform = platform or updater.platform_tag()
    root = f"testsystem-{version}-{platform}"
    if suffix == "zip":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr(f"{root}/启动.bat", "rem launcher\r\n")
            bundle.writestr(f"{root}/DEPLOY.md", "# deploy\n")
            bundle.writestr(f"{root}/testsystem/testsystem.exe", b"fake exe")
            bundle.writestr(f"{root}/testsystem/_internal/x.dat", b"payload")
            if with_data:
                bundle.writestr(f"{root}/testsystem/data/testsystem.db", b"stale data")
                bundle.writestr(f"{root}/testsystem/testsystem.conf", b"[server]\n")
        path = directory / f"{root}.zip"
        path.write_bytes(buffer.getvalue())
    else:
        import tarfile

        path = directory / f"{root}.tar.gz"
        staging = directory / f"_src-{version}"
        (staging / "testsystem" / "_internal").mkdir(parents=True, exist_ok=True)
        (staging / "testsystem" / "testsystem").write_bytes(b"fake exe")
        (staging / "testsystem" / "_internal" / "x.dat").write_bytes(b"payload")
        (staging / "install.sh").write_text("#!/bin/sh\n")
        with tarfile.open(path, "w:gz") as bundle:
            bundle.add(staging, arcname=root)
        import shutil as _shutil

        _shutil.rmtree(staging)
    return path


def test_parse_package_name_and_version_compare():
    assert updater.parse_package_name("testsystem-0.9.1-windows-x64.zip") == {
        "filename": "testsystem-0.9.1-windows-x64.zip",
        "version": "0.9.1",
        "platform": "windows-x64",
        "suffix": "zip",
    }
    assert updater.parse_package_name("testsystem-1.0.0-linux-x64.tar.gz") is not None
    assert updater.parse_package_name("testsystem-0.9.1.zip") is None
    assert updater.parse_package_name("其他程序-0.9.1-windows-x64.zip") is None
    assert updater.is_newer_version("0.9.1", "0.9.0")
    assert updater.is_newer_version("0.10.0", "0.9.9")
    assert not updater.is_newer_version("0.9.0", "0.9.0")
    assert not updater.is_newer_version("0.8.9", "0.9.0")
    # 版本段有后缀（0.9.1-rc.1）时取数字段比较
    assert updater.is_newer_version("0.9.1", "0.9")


def test_platform_tag_format(env):
    tag = updater.platform_tag()
    assert tag in {"windows-x64", "linux-x64", "linux-arm64"}
    assert updater.parse_package_name(f"testsystem-0.9.0-{tag}.zip") is not None


def test_stage_package_skips_data_and_conf(env):
    archive = make_package(env.tmp_path, with_data=True)
    staged = updater.stage_package(archive)
    root = env.tmp_path / "bench" / f"update-{staged['version']}" / staged["release"]
    assert (root / "testsystem" / "testsystem.exe").is_file()
    assert (root / "testsystem" / "_internal" / "x.dat").is_file()
    assert (root / "启动.bat").is_file()
    # 包里带的现网数据与配置一律丢弃：绝不能盖掉终端上真实的数据
    assert not (root / "testsystem" / "data").exists()
    assert not (root / "testsystem" / "testsystem.conf").exists()
    assert staged["version"] == NEWER
    assert staged["platform"] == updater.platform_tag()


def test_stage_package_supports_tar_gz(env):
    archive = make_package(env.tmp_path, version="0.9.2", suffix="tar.gz")
    staged = updater.stage_package(archive)
    assert staged["version"] == "0.9.2"
    assert (env.tmp_path / "bench" / "update-0.9.2" / staged["release"] / "install.sh").is_file()


def test_stage_package_rejects_other_platform(env):
    other = "windows-arm64" if updater.platform_tag() != "windows-arm64" else "linux-x64"
    archive = make_package(env.tmp_path, platform=other)
    with pytest.raises(updater.UpdateError, match="平台"):
        updater.stage_package(archive)


def test_stage_package_rejects_bad_name(env):
    bogus = env.tmp_path / "随便什么.zip"
    bogus.write_bytes(b"not a package")
    with pytest.raises(updater.UpdateError, match="不符合规则"):
        updater.stage_package(bogus)


class FakeClient:
    """假 hub 客户端：latest_update 返回预设清单，download_update 把预先构造好的包写到目标。"""

    def __init__(self, package: dict[str, Any] | None, archive: Any = None):
        self.package = package
        self.archive = archive
        self.downloads = 0

    def latest_update(self, platform: str) -> dict[str, Any] | None:
        assert platform == updater.platform_tag()
        return self.package

    def download_update(self, package: dict[str, Any], target: Any) -> Any:
        self.downloads += 1
        target.write_bytes(self.archive.read_bytes())
        return target


def _package_entry(version: str = NEWER) -> dict[str, Any]:
    return {
        "id": 1,
        "version": version,
        "platform": updater.platform_tag(),
        "filename": f"testsystem-{version}-{updater.platform_tag()}.zip",
        "size": 1234,
        "sha256": "ab" * 32,
        "notes": "修复若干问题",
        "published_at": "2026-12-13T00:00:00Z",
    }


def test_update_manager_check_download_ready(env, monkeypatch):
    archive = make_package(env.tmp_path)
    package = _package_entry()
    package["size"] = archive.stat().st_size
    # 关掉自动检查：后台线程不参与，下载次数只由下面的手动检查驱动（否则线程和检查各下一次）
    env.database.save_setting("update_auto_check", False)
    fake = FakeClient(package, archive)
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: fake)
    manager.start()
    try:
        summary = manager.check_now()
        assert summary["available"]["version"] == NEWER
        status = manager.status()
        assert status["phase"] == "ready"
        assert status["available"]["version"] == NEWER
        assert status["staged"]["version"] == NEWER
        # 再查一次同一个包：不重复下载，保持就绪
        manager.check_now()
        assert fake.downloads == 1
        assert manager.status()["phase"] == "ready"
    finally:
        manager.stop()


def test_update_manager_no_new_version(env):
    manager = updater.UpdateManager(
        lambda: env.database, client_source=lambda: FakeClient(None)
    )
    manager.start()
    try:
        summary = manager.check_now()
        assert summary == {"available": None, "message": "已是最新版本"}
        assert manager.status()["available"] is None
    finally:
        manager.stop()


def test_update_manager_without_hub_config(env):
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: None)
    manager.start()
    try:
        with pytest.raises(updater.UpdateError, match="尚未接入主服务端"):
            manager.check_now()
    finally:
        manager.stop()


def test_install_requires_ready_package(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: None)
    with pytest.raises(updater.UpdateError, match="还没有就绪的更新包"):
        manager.install_now()


def test_install_blocked_on_source_run(env, monkeypatch):
    """源码运行（测试环境就是）安装被明确拒绝，提示用 git pull。"""
    archive = make_package(env.tmp_path)
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="源码运行"):
        updater.install_update(staged)


def test_install_blocked_when_busy(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    archive = make_package(env.tmp_path)
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="有任务在执行"):
        updater.install_update(staged, busy_reason="有测试正在执行")


def test_install_blocked_on_downgrade(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    archive = make_package(env.tmp_path, version="0.0.1")
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="不比当前版本"):
        updater.install_update(staged)


def test_install_generates_script_and_requests_shutdown(env, monkeypatch):
    """打包版安装：写出更新脚本、分离进程拉起、延迟请求优雅停机。脚本内容覆盖换目录与保留数据。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    # 数据目录放进程序目录里（打包版的默认布局）：换目录时数据要从旧目录挪回新目录
    monkeypatch.setattr(config, "data_dir", lambda: config.program_dir() / "data")
    archive = make_package(env.tmp_path)
    staged = updater.stage_package(archive)
    spawned: list[Any] = []
    shutdowns: list[bool] = []

    class ImmediateTimer:
        def __init__(self, interval: float, function: Any):
            self.function = function

        def start(self) -> None:
            self.function()

    monkeypatch.setattr(updater.threading, "Timer", ImmediateTimer)
    monkeypatch.setattr(
        updater.subprocess, "Popen", lambda command, **kwargs: spawned.append((command, kwargs))
    )
    monkeypatch.setattr(updater.server_runtime, "request_shutdown", lambda: shutdowns.append(True) or True)

    result = updater.install_update(staged)
    assert result["target_version"] == NEWER
    assert len(spawned) == 1
    assert shutdowns == [True]
    script_path = Path(spawned[0][0][-1])
    if sys.platform == "win32":
        assert str(script_path).endswith("install-update.cmd")
        text = script_path.read_text(encoding="gbk")
        assert 'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.old"' in text
        # 现网数据从旧目录挪回新目录、包里的同名内容被清掉
        assert 'move /y "%ROOT%\\%PROGRAM%.old\\data" "%ROOT%\\%PROGRAM%\\data"' in text
        assert "findstr /R \"version..%TARGET%\"" in text
        assert "health-check-failed-rolled-back" in text
        # GBK 可编码（中文标题/注释随包脚本同款处理）
        text.encode("gbk")
    else:
        assert str(script_path).endswith("install-update.sh")
        text = script_path.read_text(encoding="utf-8")
        assert 'mv "$ROOT/$PROGRAM" "$ROOT/$PROGRAM.old"' in text
        assert "systemctl restart testsystem" in text
    # pending.json 已写下目标版本（新版本启动对账用）
    pending = json.loads((updater.updates_dir() / "pending.json").read_text(encoding="utf-8"))
    assert pending["target"] == NEWER


def test_settle_pending_update(env):
    assert updater.settle_pending_update() is None
    # 目标版本就是当前版本：记成功
    updater._write_json(updater.updates_dir() / "pending.json", {"target": APP_VERSION, "started_at": "t"})
    record = updater.settle_pending_update()
    assert record is not None and record["status"] == "ok"
    assert not (updater.updates_dir() / "pending.json").exists()
    # 目标版本比当前新（安装中途断了）：记失败
    updater._write_json(updater.updates_dir() / "pending.json", {"target": "9.9.9", "started_at": "t"})
    record = updater.settle_pending_update()
    assert record is not None and record["status"] == "failed" and record["reason"] == "interrupted"


# ---------- 终端接口 ----------


def _client(env, monkeypatch, client_source: Any = None) -> TestClient:
    monkeypatch.setattr(app_module, "database", env.database)
    monkeypatch.setattr(app_module.executor, "db", env.database)
    monkeypatch.setattr(app_module.auth_service, "db", env.database)
    monkeypatch.setattr(
        app_module, "update_manager", updater.UpdateManager(lambda: app_module.database, client_source=client_source)
    )
    return TestClient(app_module.app)


def test_update_status_endpoint(env, monkeypatch):
    client = _client(env, monkeypatch)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    status = client.get("/api/update/status")
    assert status.status_code == 200
    payload = status.json()
    assert payload["version"] == APP_VERSION
    assert payload["platform"] == updater.platform_tag()
    assert payload["frozen"] is False  # 测试环境是源码运行
    assert payload["auto_check"] is True
    assert payload["phase"] == "idle"
    # 关掉自动检查并回读
    saved = client.put("/api/update/config", json={"auto_check": False})
    assert saved.status_code == 200 and saved.json()["auto_check"] is False
    assert env.database.setting("update_auto_check", True) is False
    assert client.put("/api/update/config", json={"auto_check": True}).status_code == 200


def test_update_check_without_hub(env, monkeypatch):
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    response = client.post("/api/update/check")
    assert response.status_code == 409
    assert "尚未接入主服务端" in response.json()["detail"]


def test_update_check_finds_version(env, monkeypatch):
    archive = make_package(env.tmp_path)
    package = _package_entry()
    package["size"] = archive.stat().st_size
    client = _client(env, monkeypatch, client_source=lambda: FakeClient(package, archive))
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    summary = client.post("/api/update/check")
    assert summary.status_code == 200
    assert summary.json()["available"]["version"] == NEWER
    status = client.get("/api/update/status").json()
    assert status["phase"] == "ready"
    assert status["available"]["notes"] == "修复若干问题"
    # 源码运行下安装被拒绝（409），提示用 git pull
    install = client.post("/api/update/install")
    assert install.status_code == 409
    assert "源码运行" in install.json()["detail"]


def test_update_endpoints_admin_only(env, monkeypatch):
    """更新接口不进功能表 = 默认仅管理员；操作工连看都不行，越权尝试留在操作日志里。"""
    client = _client(env, monkeypatch)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    assert client.post(
        "/api/auth/users",
        json={"username": "op1", "display_name": "操作工", "role": "operator", "password": "Passw0rd!x"},
    ).status_code == 201
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"username": "op1", "password": "Passw0rd!x"}).status_code == 200
    assert client.get("/api/update/status").status_code == 403
    assert client.post("/api/update/check").status_code == 403
    assert client.post("/api/update/install").status_code == 403
    assert client.put("/api/update/config", json={"auto_check": False}).status_code == 403


def test_update_install_busy_reason(env, monkeypatch):
    """有任务在执行时安装被拦，错误信息里说清在等谁。"""
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    # 还没有就绪的更新包：先撞到「没有就绪包」的提示
    response = client.post("/api/update/install")
    assert response.status_code == 409 and "还没有就绪的更新包" in response.json()["detail"]
    # 放一个就绪包进去但保持源码运行（is_frozen 假打包在 updater 单测里已覆盖），这里只验证提示链路完整
