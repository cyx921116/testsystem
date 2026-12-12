"""Hub 固件仓库与分发：文件按内容哈希存放、流程校验查 Hub 的固件仓库、终端下载、删除保护。"""
from __future__ import annotations

import hashlib
import io

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hub_console_helpers import (
    FIRMWARE_BYTES,
    control_flow_payload,
    device_headers,
    flow_payload,
    handshake,
    login,
    make_device,
    make_hub,
    release_firmware,
)
from testsystem.hub.database import HubDatabase
from testsystem.hub.firmware import FirmwareStore, valid_firmware_name
from testsystem.hub.master import load_changes
from testsystem.hub.uplink import pending_relay


# ---------- 仓库 ----------


def test_store_keeps_one_file_per_content_and_never_leaves_half_files(tmp_path):
    store = FirmwareStore(tmp_path / "fw")
    assert not store.has("0" * 64)
    sha256, size = store.save_stream(io.BytesIO(FIRMWARE_BYTES))
    assert size == len(FIRMWARE_BYTES) and sha256 == hashlib.sha256(FIRMWARE_BYTES).hexdigest()
    assert store.open_path(sha256).read_bytes() == FIRMWARE_BYTES

    # 同样内容再存一次：还是那一个文件，不多出副本
    assert store.save_stream(io.BytesIO(FIRMWARE_BYTES)) == (sha256, size)
    assert [path.name for path in (tmp_path / "fw").iterdir()] == [sha256]

    # 空文件、超过上限：报错，并且不留临时文件
    with pytest.raises(ValueError, match="空的"):
        store.save_stream(io.BytesIO(b""))
    with pytest.raises(ValueError, match="上限"):
        store.save_stream(io.BytesIO(b"x" * 32), max_bytes=16)
    assert [path.name for path in (tmp_path / "fw").iterdir()] == [sha256]

    assert store.discard(sha256) is True
    assert not store.has(sha256) and store.discard(sha256) is False
    with pytest.raises(FileNotFoundError):
        store.open_path(sha256)


@pytest.mark.parametrize(
    "name",
    ["firmware.json", "FIRMWARE.JSON", ".hidden", "a/b", "a\\b", "a:b", "a*b", "a?b", 'a"b', "a<b", "a>b", "a|b", "末尾.", " 前导", "尾 ", "", "a\nb", "a" * 121],
)
def test_names_that_cannot_be_used_as_file_names(name):
    """固件名会被终端原样当文件名保存：路径分隔符、Windows 非法字符、清单文件名都要挡住。"""
    assert not valid_firmware_name(name)


@pytest.mark.parametrize("name", ["app_v1.2.hex", "主控 V2.bin", "fw (1).hex", "a" * 120, "bootloader_v3.elf"])
def test_ordinary_file_names_are_accepted(name):
    assert valid_firmware_name(name)


def test_firmware_registration_requires_file_and_complete_metadata(tmp_path):
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    sha256, size = ctx.firmware.save_stream(io.BytesIO(FIRMWARE_BYTES))
    good = {"version": "1.0", "size": size, "sha256": sha256}

    # 文件还没进仓库 / 哈希格式不对 / 没有版本 / 名字不能当文件名
    with pytest.raises(HTTPException) as missing:
        ctx.apply(db, "firmware", "a.hex", payload={**good, "sha256": "f" * 64})
    assert missing.value.status_code == 422 and "还没有上传" in missing.value.detail
    with pytest.raises(HTTPException) as digest:
        ctx.apply(db, "firmware", "a.hex", payload={**good, "sha256": "abc"})
    assert digest.value.status_code == 422
    with pytest.raises(HTTPException) as version:
        ctx.apply(db, "firmware", "a.hex", payload={**good, "version": " "})
    assert version.value.status_code == 422
    with pytest.raises(HTTPException) as name:
        ctx.apply(db, "firmware", "firmware.json", payload=good)
    assert name.value.status_code == 422
    assert db.one("SELECT COUNT(*) AS n FROM changes")["n"] == 0, "校验不过不能留下变更日志"

    saved = ctx.apply(db, "firmware", "a.hex", payload={**good, "product_model": "PROD-1"}, actor="engineer")
    row = db.one("SELECT * FROM firmware WHERE name = 'a.hex'")
    assert row["released_by"] == "engineer" and row["product_model"] == "PROD-1" and row["revision"] == saved["revision"]
    # 同内容同基线再登记一次：幂等，不产生新版本
    assert ctx.apply(db, "firmware", "a.hex", payload={**good, "product_model": "PROD-1"})["revision"] == saved["revision"]
    assert db.one("SELECT COUNT(*) AS n FROM changes")["n"] == 1


# ---------- 流程校验与分发 ----------


def test_flow_with_flash_step_needs_firmware_released_first(tmp_path):
    """带烧录步骤的流程：固件没发布时 Hub 校验不过；发布后终端拉到的顺序是固件在前、流程在后。"""
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        token = make_device(client, "ST-A")
        headers = device_headers(token)
        flow = flow_payload(firmware="app_v1.hex")
        pushed = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert pushed.status_code == 422, pushed.text
        assert any("固件未登记：app_v1.hex" in error for error in pushed.json()["detail"]["errors"])

        released = release_firmware(app, db, "app_v1.hex", product_model="PROD-1", component="主控")
        pushed = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert pushed.status_code == 200, pushed.text

        changes = client.get("/api/v1/master/changes?since=0", headers=headers).json()
        assert [(item["entity"], item["key"]) for item in changes["changes"]] == [("firmware", "app_v1.hex"), ("flow", flow["uid"])]
        firmware_change = changes["changes"][0]
        assert firmware_change["payload"]["sha256"] == released["sha256"]
        assert firmware_change["payload"]["size"] == len(FIRMWARE_BYTES)
        assert firmware_change["payload"]["component"] == "主控" and firmware_change["payload"]["deleted"] is False
        assert "content" not in firmware_change["payload"], "变更日志里只有清单，文件走下载接口"

        downloaded = client.get("/api/v1/firmware/app_v1.hex/download", headers=headers)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == FIRMWARE_BYTES
        assert downloaded.headers["x-firmware-sha256"] == released["sha256"]
        assert downloaded.headers["x-firmware-size"] == str(len(FIRMWARE_BYTES))
        assert "attachment" in downloaded.headers["content-disposition"]


def test_firmware_check_reaches_actions_nested_in_control_flow(tmp_path):
    """v2 控制流流程里藏在分支中的烧录动作也要查 Hub 的固件仓库。"""
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        flow = control_flow_payload("nested.bin")
        rejected = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert rejected.status_code == 422, rejected.text
        assert any("固件未登记：nested.bin" in error for error in rejected.json()["detail"]["errors"])

        release_firmware(app, db, "nested.bin")
        accepted = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert accepted.status_code == 200, accepted.text


def test_download_errors_are_explicit(tmp_path):
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        assert client.get("/api/v1/firmware/app.bin/download").status_code == 401, "没有设备 token"

        missing = client.get("/api/v1/firmware/app.bin/download", headers=headers)
        assert missing.status_code == 404 and "没有发布" in missing.json()["detail"]

        released = release_firmware(app, db, "app.bin")
        app.state.context.firmware.discard(released["sha256"])
        lost = client.get("/api/v1/firmware/app.bin/download", headers=headers)
        assert lost.status_code == 410 and "丢失" in lost.json()["detail"]


def test_firmware_in_use_cannot_be_deleted_and_file_goes_last(tmp_path):
    """被流程引用的固件不能删；两个名字指向同一份文件时，最后一个名字删掉后文件才真删。"""
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        first = release_firmware(app, db, "app_a.bin")
        alias = release_firmware(app, db, "app_a (副本).bin")
        assert alias["sha256"] == first["sha256"]

        flow = flow_payload(firmware="app_a.bin")
        pushed = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert pushed.status_code == 200, pushed.text

        with pytest.raises(HTTPException) as blocked:
            ctx.apply(db, "firmware", "app_a.bin", "delete", base_revision=first["revision"])
        assert blocked.value.status_code == 409 and "仍被流程引用" in blocked.value.detail
        assert ctx.firmware.has(first["sha256"])

        # 删除也要带并发基线：基于旧版本删会被拒
        with pytest.raises(HTTPException) as stale:
            ctx.apply(db, "firmware", "app_a (副本).bin", "delete", base_revision=0)
        assert stale.value.status_code == 409

        ctx.apply(db, "firmware", "app_a (副本).bin", "delete", base_revision=alias["revision"])
        assert ctx.firmware.has(first["sha256"]), "还有一个名字指着这份文件"

        tombstone = load_changes(db, 0, 50)["changes"][-1]
        assert (tombstone["entity"], tombstone["key"], tombstone["op"]) == ("firmware", "app_a (副本).bin", "delete")

        revision = pushed.json()["revision"]
        assert client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "flow", "key": flow["uid"], "op": "delete", "base_revision": revision},
        ).status_code == 200
        ctx.apply(db, "firmware", "app_a.bin", "delete", base_revision=first["revision"])
        assert not ctx.firmware.has(first["sha256"])
        assert db.one("SELECT deleted_at FROM firmware WHERE name = 'app_a.bin'")["deleted_at"], "登记留墓碑，终端能收到删除"


def test_firmware_is_never_relayed_to_cloud(tmp_path):
    """上报云端只带产品 / 工站 / 流程 / 维修：固件清单不转发，也不占上报条数、不卡游标。"""
    hub_db, hub_app = make_hub(tmp_path / "factory")
    cloud_db = HubDatabase(tmp_path / "cloud" / "hub.db")
    cloud_db.initialize(accounts=())
    ctx = hub_app.state.context
    release_firmware(hub_app, hub_db, "app.bin")
    ctx.apply(hub_db, "product", "PROD-1", payload={"code": "PROD-1", "name": "产品一"})
    release_firmware(hub_app, hub_db, "boot.bin")

    items, cursor, latest = pending_relay(hub_db, 0)
    assert [item["entity"] for item in items] == ["product"]
    assert (cursor, latest) == (2, 3), "游标越过固件变更推进到最后一条已报出的记录"
    assert pending_relay(hub_db, cursor) == ([], 2, 3)

    result = ctx.apply(hub_db, "repair", "", payload={"sn": "SN-1", "result": "SCRAP"})
    items, cursor, latest = pending_relay(hub_db, cursor)
    assert [item["entity"] for item in items] == ["repair"]
    assert cursor == latest == result["revision"]
