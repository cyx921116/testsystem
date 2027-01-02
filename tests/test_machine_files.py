"""P8 Hub 机器文件库回归：控制台上传/清单/删除 + 设备侧清单与下载 + 终端 apply_snapshot 差异拉取。

- 控制台：多文件上传带相对路径、zip 解包、单文件删除、整库删除、机型名校验 422；
- 设备侧：无 token 401、带 token 拉清单、按清单路径下载（sha 头与内容一致）、库外路径 404；
- 终端：首拉全量、revision 未变跳过、变更只下载差异、点开头文件名（.md5）也拉。
"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, login, make_device, make_hub
from testsystem.hubsync import machine_files as machine_files_sync


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def hub(tmp_path):
    db, app = make_hub(tmp_path)
    client = TestClient(app)
    login(client)
    return client, db, app


# ---------- 控制台 ----------


def test_upload_files_and_manifest(hub) -> None:
    client, _db, _app = hub
    created = client.put(
        "/api/hub/machine-files/A1SATC/file",
        params={"path": "config.txt"},
        content=b"machine_name=CELL-01\n",
    )
    assert created.status_code in (200, 201), created.text
    assert created.json()["revision"] == 1
    second = client.put(
        "/api/hub/machine-files/A1SATC/file",
        params={"path": "gcode/demo.nc"},
        content=b"G21 G90",
    )
    assert second.status_code in (200, 201)
    manifest = client.get("/api/hub/machine-files/A1SATC").json()
    assert [entry["path"] for entry in manifest["files"]] == ["config.txt", "gcode/demo.nc"]
    by_path = {entry["path"]: entry for entry in manifest["files"]}
    assert by_path["config.txt"]["sha256"] == _sha(b"machine_name=CELL-01\n")

    listed = client.get("/api/hub/machine-files").json()
    assert [item["model"] for item in listed] == ["A1SATC"]

    # 再传一个同名文件 = 覆盖更新，revision 递增（前面上传过两个文件，这是第三次写入）
    updated = client.put(
        "/api/hub/machine-files/A1SATC/file",
        params={"path": "config.txt"},
        content=b"machine_name=CELL-02\n",
    )
    assert updated.json()["revision"] == 3


def test_upload_zip_extracts_members(hub) -> None:
    client, _db, _app = hub
    buffer_io = __import__("io").BytesIO()
    with zipfile.ZipFile(buffer_io, "w") as archive:
        archive.writestr("docs/readme.txt", "hello")
        archive.writestr(".hidden.md5", "abc123")
    created = client.post("/api/hub/machine-files/A1S/zip", content=buffer_io.getvalue())
    assert created.status_code in (200, 201), created.text
    paths = [entry["path"] for entry in created.json()["files"]]
    assert sorted(paths) == [".hidden.md5", "docs/readme.txt"]


def test_delete_file_and_model(hub) -> None:
    client, _db, _app = hub
    client.put("/api/hub/machine-files/A1S/file", params={"path": "a.txt"}, content=b"aaa")
    client.put("/api/hub/machine-files/A1S/file", params={"path": "b.txt"}, content=b"bbb")
    removed = client.delete("/api/hub/machine-files/A1S/file", params={"path": "a.txt"})
    assert removed.status_code == 200
    assert [entry["path"] for entry in removed.json()["files"]] == ["b.txt"]
    missing = client.delete("/api/hub/machine-files/A1S/file", params={"path": "nope.txt"})
    assert missing.status_code == 404

    nuke = client.delete("/api/hub/machine-files/A1S")
    assert nuke.status_code == 200
    assert client.get("/api/hub/machine-files/A1S").status_code == 404

    from testsystem.hub.machine_files import valid_model_name

    assert not valid_model_name("a/b")
    assert not valid_model_name("a\\b")
    assert not valid_model_name("")
    assert valid_model_name("A1SATC")
    assert valid_model_name("Makera Z1")

    traversal = client.put(
        "/api/hub/machine-files/A1S/file",
        params={"path": "../escape.txt"},
        content=b"x",
    )
    assert traversal.status_code in (404, 422)
    assert not (_app.state.context.machine_files.root.parent / "escape.txt").exists()


# ---------- 设备侧 ----------


def test_master_manifest_and_download(hub) -> None:
    client, _db, _app = hub
    payload = b"machine_name=CELL-01\n"
    client.put(
        "/api/hub/machine-files/A1SATC/file",
        params={"path": "config.txt"},
        content=payload,
    )

    anonymous = client.get("/api/v1/machine-files/manifest")
    assert anonymous.status_code == 401

    token = make_device(client, "001", "产线A")
    headers = device_headers(token)
    manifest = client.get("/api/v1/machine-files/manifest", headers=headers)
    assert manifest.status_code == 200, manifest.text
    collections = manifest.json()["collections"]
    assert [item["model"] for item in collections] == ["A1SATC"]
    entry = collections[0]["files"][0]
    assert entry["sha256"] == _sha(payload)

    download = client.get(
        "/api/v1/machine-files/file",
        params={"model": "A1SATC", "path": "config.txt"},
        headers=headers,
    )
    assert download.status_code == 200
    assert download.content == payload
    assert download.headers["X-Machine-File-Sha256"] == _sha(payload)

    escape = client.get(
        "/api/v1/machine-files/file",
        params={"model": "A1SATC", "path": "unknown.txt"},
        headers=headers,
    )
    assert escape.status_code == 404


# ---------- 终端差异拉取 ----------


class _FakeClient:
    """apply_snapshot 的 HubClient 替身：内存清单 + 内存文件体。"""

    def __init__(self, collections: list[dict], blobs: dict[tuple[str, str], bytes]) -> None:
        self.collections = collections
        self.blobs = blobs
        self.downloads: list[tuple[str, str]] = []

    def get_machine_files_manifest(self) -> dict:
        return {"collections": self.collections}

    def download_machine_file(self, model: str, path: str, sha256: str, size: int):
        outer = self

        class _Stream:
            def __enter__(self_inner):
                outer.downloads.append((model, path))
                import tempfile

                folder = Path(tempfile.mkdtemp(prefix="mf-test-"))
                target = folder / "blob.bin"
                target.write_bytes(outer.blobs[(model, path)])
                inner = self_inner
                inner._temp = folder
                inner._file = target
                return target

            def __exit__(self_inner, *args):
                import shutil

                shutil.rmtree(self_inner._temp, ignore_errors=True)

        return _Stream()


def test_apply_snapshot_full_then_diff(tmp_path) -> None:
    from testsystem.database import Database

    db = Database(tmp_path / "terminal.db")
    db.initialize()
    machine_root = tmp_path / "machine_files"

    blob_a = b"machine_name=CELL-01\n"
    blob_b = b"G21 G90"
    blob_hidden = b"abc123"
    collections = [
        {
            "model": "A1SATC",
            "revision": 1,
            "files": [
                {"path": "config.txt", "sha256": _sha(blob_a), "bytes": len(blob_a)},
                {"path": "gcode/demo.nc", "sha256": _sha(blob_b), "bytes": len(blob_b)},
                {"path": ".hidden.md5", "sha256": _sha(blob_hidden), "bytes": len(blob_hidden)},
            ],
        }
    ]
    blobs = {
        ("A1SATC", "config.txt"): blob_a,
        ("A1SATC", "gcode/demo.nc"): blob_b,
        ("A1SATC", ".hidden.md5"): blob_hidden,
    }
    client = _FakeClient(collections, blobs)
    downloaded = machine_files_sync.apply_snapshot(db, client, machine_root)
    assert downloaded == 3
    assert sorted(client.downloads) == [
        ("A1SATC", ".hidden.md5"),
        ("A1SATC", "config.txt"),
        ("A1SATC", "gcode/demo.nc"),
    ]
    assert (machine_root / "A1SATC" / "config.txt").read_bytes() == blob_a
    assert (machine_root / "A1SATC" / "gcode" / "demo.nc").read_bytes() == blob_b
    assert (machine_root / "A1SATC" / ".hidden.md5").read_bytes() == blob_hidden

    # revision 未变：不下载（跳过文件哈希与网络）
    client.downloads.clear()
    assert machine_files_sync.apply_snapshot(db, client, machine_root) == 0
    assert client.downloads == []

    # 变更一个文件（revision 2）：只下载差异，其它不动
    blob_a2 = b"machine_name=CELL-02\n"
    collections[0]["revision"] = 2
    collections[0]["files"][0] = {"path": "config.txt", "sha256": _sha(blob_a2), "bytes": len(blob_a2)}
    blobs[("A1SATC", "config.txt")] = blob_a2
    client.downloads.clear()
    downloaded = machine_files_sync.apply_snapshot(db, client, machine_root)
    assert downloaded == 1
    assert client.downloads == [("A1SATC", "config.txt")]
    assert (machine_root / "A1SATC" / "config.txt").read_bytes() == blob_a2
    assert (machine_root / "A1SATC" / ".hidden.md5").read_bytes() == blob_hidden

    # 清单去掉一个文件（Hub 删除）：本机副本保留（只增改不删）
    collections[0]["revision"] = 3
    collections[0]["files"] = [entry for entry in collections[0]["files"] if entry["path"] != "gcode/demo.nc"]
    client.downloads.clear()
    assert machine_files_sync.apply_snapshot(db, client, machine_root) == 0
    assert (machine_root / "A1SATC" / "gcode" / "demo.nc").exists()


def test_apply_snapshot_rejects_bad_model(tmp_path) -> None:
    from testsystem.database import Database

    db = Database(tmp_path / "terminal.db")
    db.initialize()
    client = _FakeClient(
        [{"model": "../escape", "revision": 1, "files": []}],
        {},
    )
    assert machine_files_sync.apply_snapshot(db, client, tmp_path / "machine_files") == 0
    assert not (tmp_path / "escape").exists()
