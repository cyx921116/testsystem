"""在线更新（hub / 云端侧）：上传发布、终端拉取清单与文件、替换与撤销、GitHub 配置与权限边界。

终端侧的「检查 → 下载 → 校验」用假包在 test_updater.py 里已覆盖，这里验证 hub 侧链路：
控制台上传 → update_packages 清单 → 设备接口取清单/下载；以及只有管理员能碰更新接口。
"""
from __future__ import annotations

import io
import zipfile
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, login, make_device, make_hub
import testsystem.config as config
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.updater import platform_tag
from testsystem.version import APP_VERSION

#: 假包用的“比当前版本新”的版本号：这些用例断言的是「有更新可用」，跟随实际版本走，不要硬编码
NEWER = ".".join([*APP_VERSION.split(".")[:-1], str(int(APP_VERSION.split(".")[-1]) + 1)])



@pytest.fixture()
def cloud(tmp_path):
    """一个云端汇总服务：管理员已登录，更新包仓库在临时目录里（站点分库不涉及更新包）。"""
    root = tmp_path / "cloud"
    app = create_app(
        HubDatabase(root / "hub.db"),
        storage=ArtifactStorage(root / "artifacts"),
        role="cloud",
        sites_dir=root / "sites",
        update_root=tmp_path / "updates",
        discovery_port=0,
    )
    with TestClient(app) as client:
        login(client)
        yield client


def cloud_package(version: str = "9.9.9") -> Any:
    """内存里构造一个符合命名规则的假发布包。"""
    root = f"testsystem-{version}-{platform_tag()}"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(f"{root}/testsystem/testsystem.exe", b"fake exe")
    buffer.seek(0)
    return buffer


@pytest.fixture()
def hub(tmp_path):
    """一个厂内 Hub：管理员已登录，一台终端（ST-A）已建号；更新包仓库在临时目录里。"""
    db, app = make_hub(tmp_path, uplink_autostart=False, update_root=tmp_path / "updates")
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A", "A 工站")
        yield {
            "db": db,
            "ctx": app.state.context,
            "client": client,
            "device_headers": device_headers(token),
            "update_root": tmp_path / "updates",
        }


def make_package(directory, version: str = NEWER, platform: str | None = None) -> Any:
    """构造一个符合命名规则的假发布包（目录名与文件名一致），返回文件路径。"""
    platform = platform or platform_tag()
    root = f"testsystem-{version}-{platform}"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(f"{root}/testsystem/testsystem.exe", b"fake exe")
    path = directory / f"{root}.zip"
    path.write_bytes(buffer.getvalue())
    return path


def upload(client: TestClient, archive: Any, notes: str = "") -> Any:
    return client.post("/api/update/upload", params={"name": archive.name, "notes": notes}, content=archive.read_bytes())


def test_upload_publish_and_device_fetch(hub):
    archive = make_package(hub["ctx"].updates.root.parent)
    created = upload(hub["client"], archive, notes="首个在线更新包")
    assert created.status_code == 201, created.text
    entry = created.json()["package"]
    assert entry["version"] == NEWER
    assert entry["platform"] == platform_tag()
    assert entry["notes"] == "首个在线更新包"
    assert entry["published_by"] == "admin"

    # 控制台总览里有这份包，并标记为本机可安装（版本比当前服务端版本新）
    overview = hub["client"].get("/api/update")
    assert overview.status_code == 200
    payload = overview.json()
    assert payload["version"] == APP_VERSION
    assert [p["version"] for p in payload["packages"]] == [NEWER]
    assert payload["installable"]["version"] == NEWER

    # 终端：拉清单 → 下载 → 内容与登记一致
    latest = hub["client"].get("/api/v1/update/latest", headers=hub["device_headers"], params={"platform": platform_tag()})
    assert latest.status_code == 200
    package = latest.json()["package"]
    assert package["version"] == NEWER and package["sha256"] == entry["sha256"]
    download = hub["client"].get(f"/api/v1/update/download/{entry['id']}", headers=hub["device_headers"])
    assert download.status_code == 200
    assert download.headers["X-Update-Sha256"] == entry["sha256"]
    assert hub["ctx"].updates.verify_file(entry["sha256"], entry["size"])

    # 没发布过的平台：package 为 null（终端当作已是最新）。挑一个不是当前平台的标签——
    # 这个用例在 Windows 和 Ubuntu 的 CI 上都会跑，当前平台是什么取决于跑在哪儿
    other_platform = "linux-x64" if platform_tag() != "linux-x64" else "windows-x64"
    empty = hub["client"].get(
        "/api/v1/update/latest", headers=hub["device_headers"], params={"platform": other_platform}
    )
    assert empty.status_code == 200 and empty.json()["package"] is None


def test_upload_rejects_bad_name_and_bad_content(hub, tmp_path):
    wrong_name = tmp_path / "not-a-package.zip"
    wrong_name.write_bytes(b"whatever")
    assert upload(hub["client"], wrong_name).status_code == 422

    # 目录名与文件名不一致：像发布包但内容对不上，拒绝
    root = f"testsystem-0.9.2-{platform_tag()}"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(f"别的程序/{root}/testsystem/testsystem.exe", b"x")
    mismatched = tmp_path / f"{root}.zip"
    mismatched.write_bytes(buffer.getvalue())
    response = upload(hub["client"], mismatched)
    assert response.status_code == 422 and "不像本项目的发布包" in response.json()["detail"]


def test_reupload_replaces_and_discards_old_file(hub, tmp_path):
    old = make_package(tmp_path, version="0.9.1")
    new = make_package(tmp_path, version="0.9.2")
    first = upload(hub["client"], old).json()["package"]
    second = upload(hub["client"], new).json()["package"]
    assert first["sha256"] != second["sha256"]
    # 同一平台只留一份清单；旧文件没人引用了就清掉
    packages = hub["client"].get("/api/update").json()["packages"]
    assert [p["version"] for p in packages] == ["0.9.2"]
    assert not hub["ctx"].updates.has(first["sha256"])
    assert hub["ctx"].updates.has(second["sha256"])


def test_delete_revokes_package(hub, tmp_path):
    archive = make_package(tmp_path)
    entry = upload(hub["client"], archive).json()["package"]
    deleted = hub["client"].delete(f"/api/update/{entry['platform']}")
    assert deleted.status_code == 200
    assert hub["client"].get("/api/update").json()["packages"] == []
    assert not hub["ctx"].updates.has(entry["sha256"])
    assert hub["client"].delete(f"/api/update/{entry['platform']}").status_code == 404


def test_github_config_token_not_echoed(hub):
    saved = hub["client"].put(
        "/api/update/github/config", json={"repo": "cyx921116/PythonPro-test", "token": "ghp_secret", "proxy": "http://127.0.0.1:7897"}
    )
    assert saved.status_code == 200
    assert saved.json()["has_token"] is True and "ghp_secret" not in saved.text
    got = hub["client"].get("/api/update/github/config")
    assert got.json() == {
        "repo": "cyx921116/PythonPro-test",
        "proxy": "http://127.0.0.1:7897",
        "has_token": True,
    }
    # repo 形式不对、代理协议不对都会被拦
    assert hub["client"].put("/api/update/github/config", json={"repo": "只是个名字"}).status_code == 422
    assert hub["client"].put("/api/update/github/config", json={"proxy": "127.0.0.1:7897"}).status_code == 422


def test_github_pull_without_config(hub):
    response = hub["client"].post("/api/update/github/pull", json={})
    assert response.status_code == 409
    assert "token" in response.json()["detail"]


def test_install_self_flow(hub, tmp_path, monkeypatch):
    """自安装：没包 404；版本不新 409；源码运行（测试环境）也是 409 并说明原因。"""
    client = hub["client"]
    assert client.post("/api/update/install-self").status_code == 404

    old = make_package(tmp_path, version="0.0.1")
    upload(client, old)
    response = client.post("/api/update/install-self")
    assert response.status_code == 409 and "不比当前版本" in response.json()["detail"]

    # 撤掉旧包，发一个真正更新的版本：安装走到「源码运行不支持」的统一拦截
    client.delete(f"/api/update/{platform_tag()}")
    newer = make_package(tmp_path, version="9.9.9")
    upload(client, newer)
    monkeypatch.setattr(config, "program_dir", lambda: tmp_path / "pilot" / "testsystem")
    response = client.post("/api/update/install-self")
    assert response.status_code == 409
    assert "源码运行" in response.json()["detail"]
    assert not (tmp_path / "pilot" / ".update").exists()


def test_leftover_dirs_listed_and_discarded(hub, tmp_path, monkeypatch):
    """总览列出本机更新留下的目录；删除只认列出来的、不带数据的那两类（含数据的旧目录 409），
    不在清单上的路径 409；这条路由不会被当成「平台名」去撤销更新包。"""
    client = hub["client"]
    monkeypatch.setattr(config, "program_dir", lambda: tmp_path / "pilot" / "testsystem")
    failed = tmp_path / "pilot" / "testsystem.failed-20260101-000000"
    failed.mkdir(parents=True)
    kept = tmp_path / "pilot" / "testsystem.old-kept-20260101-000000"
    (kept / "data").mkdir(parents=True)
    payload = client.get("/api/update").json()
    assert payload["data_dir"] and payload["last_install"] is None
    assert [item["kind"] for item in payload["leftovers"]] == ["kept", "failed"]
    refused = client.delete("/api/update/leftovers", params={"path": str(kept)})
    assert refused.status_code == 409 and "可能还有数据或配置" in refused.json()["detail"]
    assert (kept / "data").is_dir()
    assert client.delete("/api/update/leftovers", params={"path": str(tmp_path)}).status_code == 409
    done = client.delete("/api/update/leftovers", params={"path": str(failed)})
    assert done.status_code == 200 and done.json()["name"] == failed.name
    assert not failed.exists()
    assert [item["kind"] for item in client.get("/api/update").json()["leftovers"]] == ["kept"]


def test_cloud_console_update_works(cloud):
    """云端汇总服务：更新包存中心库（不按站点分库），控制台接口不需要 ?site=；上传只给自己装。"""
    overview = cloud.get("/api/update")
    assert overview.status_code == 200, overview.text
    assert overview.json()["packages"] == []
    archive = cloud_package()
    created = cloud.post(
        "/api/update/upload", params={"name": f"testsystem-9.9.9-{platform_tag()}.zip", "notes": "云端自更新包"},
        content=archive.getvalue(),
    )
    assert created.status_code == 201, created.text
    entry = created.json()["package"]
    assert entry["version"] == "9.9.9"
    assert cloud.get("/api/update").json()["installable"]["version"] == "9.9.9"
    # 云端没有设备侧分发路由（那是厂内 Hub 的事）
    assert cloud.get("/api/v1/update/latest", params={"platform": entry["platform"]}).status_code == 404


def test_update_endpoints_assignable_by_admin(hub):
    """更新接口默认仅管理员（含查询）；管理员分配 update 功能后工程师可查可传，收回后恢复拒绝；越权留在日志里。"""
    admin_client = hub["client"]
    assert admin_client.post(
        "/api/auth/users",
        json={"username": "eng1", "display_name": "工程师", "role": "engineer", "password": "Passw0rd!x"},
    ).status_code == 201
    client = TestClient(admin_client.app)
    assert client.post("/api/auth/login", json={"username": "eng1", "password": "Passw0rd!x"}).status_code == 200
    assert client.get("/api/update").status_code == 403  # 默认未分配 update
    fake = io.BytesIO()
    with zipfile.ZipFile(fake, "w") as bundle:
        bundle.writestr(f"testsystem-9.9.9-{platform_tag()}/testsystem/x", b"x")
    archive = hub["ctx"].updates.root.parent / "eng.zip"
    archive.write_bytes(fake.getvalue())
    denied = client.post("/api/update/upload", params={"name": archive.name}, content=archive.read_bytes())
    assert denied.status_code == 403
    assert client.post("/api/update/github/pull", json={}).status_code == 403
    assert client.put("/api/update/github/config", json={"repo": "a/b"}).status_code == 403
    assert client.delete("/api/update/leftovers", params={"path": "x"}).status_code == 403

    assert admin_client.put("/api/auth/users/eng1/features", json={"features": ["update"]}).status_code == 200
    assert client.get("/api/update").status_code == 200
    assert client.post("/api/update/github/pull", json={}).status_code != 403
    assert admin_client.put("/api/auth/users/eng1/features", json={"features": []}).status_code == 200
    assert client.get("/api/update").status_code == 403

    # 越权尝试留在操作日志里（动作记为「越权访问（已拒绝）」、对象是请求路径）
    logs = admin_client.get("/api/hub/audit")
    denied_rows = [row for row in logs.json()["items"] if row["action"] == "越权访问（已拒绝）"]
    assert any("POST /api/update/upload" in str(row["target"]) for row in denied_rows)
