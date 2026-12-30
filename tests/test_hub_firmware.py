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


def test_firmware_version_cannot_be_reused_for_different_content(tmp_path):
    """版本号唯一：同名同版本号已被另一份内容占用时拒绝（409），事务回滚不留变更日志。"""
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    sha1, size1 = ctx.firmware.save_stream(io.BytesIO(FIRMWARE_BYTES))
    sha2, size2 = ctx.firmware.save_stream(io.BytesIO(FIRMWARE_BYTES + b"\x00"))
    first = ctx.apply(db, "firmware", "a.hex", payload={"version": "1.0", "size": size1, "sha256": sha1})
    changes_before = db.one("SELECT COUNT(*) AS n FROM changes")["n"]

    with pytest.raises(HTTPException) as clash:
        ctx.apply(
            db, "firmware", "a.hex",
            payload={"version": "1.0", "size": size2, "sha256": sha2},
            base_revision=int(first["revision"]),
        )
    assert clash.value.status_code == 409 and "版本号已存在" in str(clash.value.detail)
    assert db.one("SELECT COUNT(*) AS n FROM changes")["n"] == changes_before
    assert db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = 'a.hex' AND deleted_at IS NULL")["n"] == 1

    # 同内容改版本号不能撞上已占用的版本；换新版本号正常新增
    second = ctx.apply(
        db, "firmware", "a.hex",
        payload={"version": "1.1", "size": size2, "sha256": sha2},
        base_revision=int(first["revision"]),
    )
    with pytest.raises(HTTPException) as relabel:
        ctx.apply(
            db, "firmware", "a.hex",
            payload={"version": "1.1", "size": size1, "sha256": sha1},
            base_revision=int(second["revision"]),
        )
    assert relabel.value.status_code == 409
    assert db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = 'a.hex' AND deleted_at IS NULL")["n"] == 2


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

    # 状态接口的「最新版本」与游标同口径（只数会上报的实体）：固件排在变更日志末尾时，
    # 追平后页面不该仍显示游标落后
    hub_db.save_setting("uplink_state", {**(hub_db.setting("uplink_state") or {}), "master_cursor": cursor})
    with TestClient(hub_app) as client:
        login(client)
        status = client.get("/api/hub/uplink").json()
    assert status["master_cursor"] == status["master_latest"] == 2, status

    result = ctx.apply(hub_db, "repair", "", payload={"sn": "SN-1", "result": "SCRAP"})
    items, cursor, latest = pending_relay(hub_db, cursor)
    assert [item["entity"] for item in items] == ["repair"]
    assert cursor == latest == result["revision"]


# ---------- 版本管理 ----------


def test_firmware_version_history_and_rollback_on_hub(tmp_path):
    """同名固件重新发布 = 新增版本行并设为当前：旧版本行与文件保留，变更流载荷指向当前版本；
    控制台把历史版本设回当前（回滚）后，变更日志更新、终端下载的内容跟着切回去。"""
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        old = release_firmware(app, db, "app_v1.hex", content=b"OLD-CONTENT", version="1.0.0")
        new = release_firmware(app, db, "app_v1.hex", content=b"NEW-CONTENT", version="2.0.0")

        rows = {row["version"]: int(row["active"]) for row in db.all("SELECT * FROM firmware WHERE name = 'app_v1.hex'")}
        assert rows == {"1.0.0": 0, "2.0.0": 1}
        assert ctx.firmware.has(old["sha256"]), "旧版本的文件保留（版本历史随时可回滚）"

        # 变更流的固件载荷 = 当前版本：终端重新下载的是新版
        firmware_payload = next(
            item for item in load_changes(db, old["revision"], 10)["changes"] if item["entity"] == "firmware"
        )["payload"]
        assert firmware_payload["sha256"] == new["sha256"] and firmware_payload["active"] is True
        assert client.get("/api/v1/firmware/app_v1.hex/download", headers=headers).content == b"NEW-CONTENT"

        # 回滚：把 1.0.0 设回当前版本 → 新变更日志 + 下载内容切回旧版
        old_id = db.one("SELECT id FROM firmware WHERE name = 'app_v1.hex' AND version = '1.0.0'")["id"]
        activated = client.post(f"/api/firmware/{old_id}/activate", headers={"X-Change-Note": "Regression: test_hub_firmware"})
        assert activated.status_code == 200, activated.text
        rows = {row["version"]: int(row["active"]) for row in db.all("SELECT * FROM firmware WHERE name = 'app_v1.hex'")}
        assert rows == {"1.0.0": 1, "2.0.0": 0}
        rollback = load_changes(db, new["revision"], 10)["changes"][-1]
        assert (rollback["entity"], rollback["key"], rollback["op"]) == ("firmware", "app_v1.hex", "upsert")
        assert rollback["payload"]["sha256"] == old["sha256"]
        assert client.get("/api/v1/firmware/app_v1.hex/download", headers=headers).content == b"OLD-CONTENT"

        # 重复激活已是当前版本的行：幂等，不产生新变更
        revision_before = db.one("SELECT COALESCE(MAX(revision), 0) AS r FROM changes")["r"]
        assert client.post(f"/api/firmware/{old_id}/activate", headers={"X-Change-Note": "Regression: test_hub_firmware"}).status_code == 200
        assert db.one("SELECT COALESCE(MAX(revision), 0) AS r FROM changes")["r"] == revision_before


def test_hub_firmware_single_version_delete_and_guards(tmp_path):
    """按 ID 删单个历史版本：只删这一版、文件无引用才回收、不下发变更；当前版本不能单独删；
    被流程用 名称@版本 钉住的版本删不得，删整个固件名时钉住的引用同样拦截。"""
    db, app = make_hub(tmp_path)
    ctx = app.state.context
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        old = release_firmware(app, db, "app_v1.hex", content=b"OLD", version="1.0.0")
        new = release_firmware(app, db, "app_v1.hex", content=b"NEW", version="2.0.0")
        old_id = db.one("SELECT id FROM firmware WHERE name = 'app_v1.hex' AND version = '1.0.0'")["id"]
        current_id = db.one("SELECT id FROM firmware WHERE name = 'app_v1.hex' AND version = '2.0.0'")["id"]

        # 当前版本不能单独删：先激活其他版本，或按固件名删整个固件
        blocked_current = client.delete(f"/api/firmware/{current_id}")
        assert blocked_current.status_code == 409 and "当前版本" in blocked_current.json()["detail"]

        # 流程钉住 1.0.0：单删旧版被拦；删整个固件名也被拦（钉住的引用会一起被带走）
        flow = flow_payload(firmware="app_v1.hex@1.0.0")
        pushed = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert pushed.status_code == 200, pushed.text
        blocked_pin = client.delete(f"/api/firmware/{old_id}")
        assert blocked_pin.status_code == 409 and "钉住" in blocked_pin.json()["detail"]
        blocked_whole = client.delete("/api/firmware/app_v1.hex")
        assert blocked_whole.status_code == 409

        # 流程删掉后旧版可以单删：行没了、旧文件回收、当前版本不受影响、变更流不动（不下发终端）
        client.post(
            "/api/v1/master/push",
            headers=headers,
            json={"entity": "flow", "key": flow["uid"], "op": "delete", "base_revision": pushed.json()["revision"]},
        )
        revision_before = db.one("SELECT COALESCE(MAX(revision), 0) AS r FROM changes")["r"]
        removed = client.delete(f"/api/firmware/{old_id}")
        assert removed.status_code == 200, removed.text
        assert db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = 'app_v1.hex'")["n"] == 1
        assert not ctx.firmware.has(old["sha256"]), "旧版文件没有别的引用了，回收"
        assert ctx.firmware.has(new["sha256"])
        assert db.one("SELECT COALESCE(MAX(revision), 0) AS r FROM changes")["r"] == revision_before

        # 按固件名删 = 整个固件名的全部版本一起删（下发墓碑，终端同步移除）
        assert client.delete("/api/firmware/app_v1.hex").status_code == 200
        assert db.one("SELECT COUNT(*) AS n FROM firmware WHERE name = 'app_v1.hex' AND deleted_at IS NULL")["n"] == 0
        assert not ctx.firmware.has(new["sha256"])
        assert client.get("/api/v1/firmware/app_v1.hex/download", headers=headers).status_code == 404


def test_hub_firmware_name_at_version_reference_compiles(tmp_path):
    """流程烧录步骤的 名称@版本 引用：钉住的版本已发布时编译通过，没发布时按名字部分报未登记。"""
    db, app = make_hub(tmp_path)
    with TestClient(app) as client:
        login(client)
        headers = device_headers(make_device(client, "ST-A"))
        flow = flow_payload(firmware="app_v1.hex@2.0.0")
        rejected = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert rejected.status_code == 422, rejected.text
        assert any("固件未登记：app_v1.hex@2.0.0" in error for error in rejected.json()["detail"]["errors"])

        release_firmware(app, db, "app_v1.hex", content=b"ONE", version="1.0.0")
        still = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert still.status_code == 422, "钉住的 2.0.0 还没发布"
        release_firmware(app, db, "app_v1.hex", content=b"TWO", version="2.0.0")
        accepted = client.post(
            "/api/v1/master/push", headers=headers, json={"entity": "flow", "key": flow["uid"], "payload": flow}
        )
        assert accepted.status_code == 200, accepted.text


# ---------- 固件部件（与终端的部件管理同形） ----------


def test_firmware_components_crud_with_usage_and_rename_cascade(tmp_path):
    """部件名单的增删改：改名引用跟随、被引用删不掉、保留字与重复名拦截（对齐终端接口语义）。"""
    db, app = make_hub(tmp_path)
    release_firmware(app, db, "app.bin", component="主控")
    release_firmware(app, db, "boot.hex", version="1.0.0", component="运控")

    with TestClient(app) as client:
        login(client)

        # 名单缺省 = 种子默认；usage 统计仓里的引用
        listed = client.get("/api/firmware/components")
        assert listed.status_code == 200
        payload = listed.json()
        assert "主控" in payload["components"] and "运控" in payload["components"]
        assert payload["usage"]["主控"] == 1 and payload["usage"]["运控"] == 1

        # 新增：重复名 / 「通用」保留字 / 空名都被拦
        added = client.post("/api/firmware/components", json={"name": "视觉模块"})
        assert added.status_code == 201 and "视觉模块" in added.json()["components"]
        assert client.post("/api/firmware/components", json={"name": "视觉模块"}).status_code == 409
        assert client.post("/api/firmware/components", json={"name": "通用"}).status_code == 422
        assert client.post("/api/firmware/components", json={"name": "  "}).status_code == 422

        # 改名：名单更新，引用该部件的固件版本一并跟随
        renamed = client.put("/api/firmware/components/%E8%BF%90%E6%8E%A7", json={"name": "运动控制"})
        assert renamed.status_code == 200, renamed.text
        assert "运动控制" in renamed.json()["components"] and "运控" not in renamed.json()["components"]
        assert db.one("SELECT component FROM firmware WHERE name = 'boot.hex'")["component"] == "运动控制"
        # 改成已存在的名字被拒
        assert client.put(
            "/api/firmware/components/%E8%BF%90%E5%8A%A8%E6%8E%A7%E5%88%B6", json={"name": "主控"}
        ).status_code == 409

        # 删除：被引用的拒绝（提示里带引用数），无引用的可以删
        busy = client.delete("/api/firmware/components/%E4%B8%BB%E6%8E%A7")
        assert busy.status_code == 409 and "1 个固件版本" in busy.json()["detail"]
        free = client.delete("/api/firmware/components/%E8%A7%86%E8%A7%89%E6%A8%A1%E5%9D%97")
        assert free.status_code == 200
        assert "视觉模块" not in client.get("/api/firmware/components").json()["components"]

        # 不存在的部件 404；「通用」不能作为部件名参与改名
        assert client.delete("/api/firmware/components/%E4%B8%8D%E5%AD%98%E5%9C%A8").status_code == 404
        assert client.put("/api/firmware/components/%E4%B8%BB%E6%8E%A7", json={"name": "通用"}).status_code == 422
