"""固件部件名单的增删改管理与登记校验。

名单存 settings（固件管理页「部件管理」维护）：被固件引用的部件不能删，改名时固件仓里的
引用条目一并更新；Hub 下发的固件按本机名单过滤，未知部件照旧降级为通用。
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from testsystem.database import Database
from testsystem.flasher import DEFAULT_FIRMWARE_COMPONENTS, find_firmware, load_firmware_index
from testsystem.hubsync import firmware as firmware_sync


@pytest.fixture()
def components_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "components.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    source = tmp_path / "fw.bin"
    source.write_bytes(b"\x11\x22\x33\x44" * 32)
    return database, source


def login(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text


def test_components_seed_and_crud(components_env):
    """老库补种默认名单；增删改走通，重复名与「通用」保留字被拒。"""
    database, _ = components_env
    client = TestClient(app_module.app)
    login(client)

    got = client.get("/api/firmware/components")
    assert got.status_code == 200
    assert got.json()["components"] == list(DEFAULT_FIRMWARE_COMPONENTS)
    assert all(count == 0 for count in got.json()["usage"].values())

    added = client.post("/api/firmware/components", json={"name": " 视觉模块 "})
    assert added.status_code == 201, added.text
    # 名字按 trim 后入名单（与登记口径一致）
    assert added.json()["components"] == [*list(DEFAULT_FIRMWARE_COMPONENTS), "视觉模块"]

    dup = client.post("/api/firmware/components", json={"name": "视觉模块"})
    assert dup.status_code == 409
    reserved = client.post("/api/firmware/components", json={"name": "通用"})
    assert reserved.status_code == 422 and "展示口径" in reserved.json()["detail"]
    empty = client.post("/api/firmware/components", json={"name": "   "})
    assert empty.status_code == 422

    removed = client.delete("/api/firmware/components/视觉模块")
    assert removed.status_code == 200
    assert "视觉模块" not in client.get("/api/firmware/components").json()["components"]

    assert client.delete("/api/firmware/components/不存在的部件").status_code == 404


def test_register_validates_against_configured_list(components_env):
    """登记固件的部件必须在本机名单里：加进名单前拒绝（422），加进去后放行。"""
    database, source = components_env
    client = TestClient(app_module.app)
    login(client)
    source = str(source)

    rejected = client.post("/api/firmware", headers={"X-Change-Note": "Regression: test_firmware_components"}, json={
        "source": source, "version": "1.0.0", "component": "视觉模块",
    })
    assert rejected.status_code == 422 and "视觉模块" in rejected.json()["detail"]

    assert client.post("/api/firmware/components", json={"name": "视觉模块"}).status_code == 201
    ok = client.post("/api/firmware", headers={"X-Change-Note": "Regression: test_firmware_components"}, json={
        "source": source, "version": "1.0.0", "component": "视觉模块",
    })
    assert ok.status_code == 201, ok.text
    assert find_firmware("fw.bin")["component"] == "视觉模块"
    # 名单部件的引用数已统计
    usage = client.get("/api/firmware/components").json()["usage"]
    assert usage["视觉模块"] == 1


def test_rename_updates_firmware_entries(components_env):
    """部件改名：名单与固件仓里引用该部件的版本条目一并更新，改名撞已有部件被拒。"""
    database, source = components_env
    client = TestClient(app_module.app)
    login(client)
    client.post("/api/firmware", headers={"X-Change-Note": "Regression: test_firmware_components"}, json={"source": str(source), "version": "1.0.0", "component": "运控"})

    renamed = client.put("/api/firmware/components/运控", json={"name": "运动控制"})
    assert renamed.status_code == 200, renamed.text
    assert "1 个固件版本已同步更新" in renamed.json()["message"]
    assert "运动控制" in client.get("/api/firmware/components").json()["components"]
    entries = load_firmware_index()
    assert [item["component"] for item in entries] == ["运动控制"]

    dup = client.put("/api/firmware/components/运动控制", json={"name": "主控"})
    assert dup.status_code == 409
    unknown = client.put("/api/firmware/components/不存在的部件", json={"name": "随便"})
    assert unknown.status_code == 404


def test_delete_blocked_while_referenced(components_env):
    """被固件引用的部件删除被拒（409），引用清零后才能删。"""
    database, source = components_env
    client = TestClient(app_module.app)
    login(client)
    client.post("/api/firmware", headers={"X-Change-Note": "Regression: test_firmware_components"}, json={"source": str(source), "version": "1.0.0", "component": "主控"})

    blocked = client.delete("/api/firmware/components/主控")
    assert blocked.status_code == 409
    assert "1 个固件版本" in blocked.json()["detail"]

    # 删掉固件后引用清零，部件可删
    client.delete("/api/firmware/fw.bin")
    removed = client.delete("/api/firmware/components/主控")
    assert removed.status_code == 200, removed.text
    assert "主控" not in client.get("/api/firmware/components").json()["components"]


class FakeHubClient:
    """hubsync._install 需要的最小 HubClient 替身：download_firmware 吐临时文件。"""

    def __init__(self, payload: bytes):
        self._payload = payload

    @contextmanager
    def download_firmware(self, name: str, sha256: str, size: int):
        import tempfile

        with tempfile.TemporaryDirectory() as staging:
            path = Path(staging) / name
            path.write_bytes(self._payload)
            yield path


def test_hub_sync_filters_against_configured_list(tmp_path, monkeypatch):
    """Hub 下发的固件按本机名单过滤：名单里有的部件保留，没有的照旧降级为通用。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "sync.db")
    database.initialize()
    payload = b"\xaa\xbb\xcc\xdd" * 16
    client = FakeHubClient(payload)
    digest = hashlib.sha256(payload).hexdigest()

    # 名单加了自定义部件：下发该部件原样保留
    database.save_setting("firmware_components", [*list(DEFAULT_FIRMWARE_COMPONENTS), "视觉模块"])
    firmware_sync._install(database, client, "vision.bin", {
        "version": "1.0.0", "component": "视觉模块", "sha256": digest, "size": len(payload),
    })
    assert find_firmware("vision.bin")["component"] == "视觉模块"

    # 名单外的部件照旧按通用处理
    firmware_sync._install(database, client, "boot.bin", {
        "version": "1.0.0", "component": "bootloader", "sha256": digest, "size": len(payload),
    })
    assert find_firmware("boot.bin")["component"] == ""
