"""终端 ↔ 主服务端链路：长轮询拉取、固件下载校验与等它的流程、维修登记下发、心跳、健康检查里的主数据版本。

终端这边用的是真实的 ``HubClient``，只是把它的网络出口接到 Hub 的 TestClient 上（不出网络），
所以请求格式、错误分类、长轮询、流式下载走的都是线上那一套代码。
固件下载失败后的退避、烧录任务占着固件时的等待，用按脚本失败的替身单独验证。
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
from hub_console_helpers import FIRMWARE_BYTES, device_headers, login, make_device, make_hub
from testsystem import flasher
from testsystem.compiler import DEFAULT_SCRIPT
from testsystem.database import Database
from testsystem.hubsync import firmware as firmware_sync
from testsystem.hubsync import hub_settings, master, status
from testsystem.hubsync.client import FirmwareChecksumError, HubResponseError, HubUnreachable
from testsystem.hubsync.manager import SyncManager
from testsystem.utils import utc_now
from testsystem.version import APP_VERSION

SHA256 = hashlib.sha256(FIRMWARE_BYTES).hexdigest()
#: “一直下载失败”的意思：给一个用不完的失败次数
FOREVER = 10**6


class Reply:
    """把 TestClient 的响应包装成 urllib 风格（status / read(n) / 上下文管理）。"""

    def __init__(self, response: Any):
        self.response = response
        self.status = response.status_code
        self.headers = response.headers
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        content = self.response.content
        chunk = content if size is None or size < 0 else content[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def __enter__(self) -> Reply:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


class HubTransport:
    """HubClient 的网络出口：把请求转给 Hub 的 TestClient，非 2xx 抛 HTTPError（与 urllib 一致）。"""

    def __init__(self, client: TestClient):
        self.client = client
        self.requests: list[tuple[str, str]] = []

    def open(self, request: Any, timeout: float | None = None) -> Reply:
        method, url = request.get_method(), request.full_url
        self.requests.append((method, url))
        response = self.client.request(
            method, url, content=request.data, headers={name: value for name, value in request.header_items()}
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                url, response.status_code, response.reason_phrase, Message(), io.BytesIO(response.content)
            )
        return Reply(response)


class FlakyClient:
    """真实客户端包一层：固件下载按脚本失败（模拟终端这边断网），其余请求照常走真实客户端。"""

    def __init__(self, client: Any, failures: int = FOREVER):
        self._client = client
        self.failures = failures

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def download_firmware(self, name: str, sha256: str, size: int):
        if self.failures > 0:
            self.failures -= 1
            raise HubUnreachable("连接 Hub 失败：模拟断网")
        return self._client.download_firmware(name, sha256, size)


class FakeHub:
    """固件处理用的 Hub 替身：按脚本给出指定内容的文件，或直接失败。"""

    def __init__(self, content: bytes = FIRMWARE_BYTES, error: Exception | None = None):
        self.content = content
        self.error = error
        self.downloads: list[str] = []

    @contextmanager
    def download_firmware(self, name: str, sha256: str, size: int):
        self.downloads.append(name)
        if self.error is not None:
            raise self.error
        folder = Path(tempfile.mkdtemp(prefix="edge-fake-hub-"))
        try:
            path = folder / name
            path.write_bytes(self.content)
            yield path
        finally:
            shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture()
def link(tmp_path, monkeypatch):
    """一台厂内 Hub（管理员已登录、有产品 PROD-1 和工站 ST-A）+ 一个连着它的终端库。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "edge-data"))
    hub_db, hub_app = make_hub(tmp_path / "hub", uplink_autostart=False)
    hub = TestClient(hub_app)
    login(hub)
    assert hub.post("/api/mes/products", json={"code": "PROD-1", "name": "产品一"}).status_code == 201
    assert hub.post("/api/mes/stations", json={"code": "ST-A", "name": "A 工站"}).status_code == 201
    token = make_device(hub, "ST-A", "A 工站")
    edge = Database(tmp_path / "edge.db")
    edge.initialize()
    hub_settings.save_config(
        edge, {"enabled": True, "url": "http://127.0.0.1:8100", "token": token, "station_code": "ST-A"}
    )
    manager = SyncManager(edge)
    client = manager._client(hub_settings.load_config(edge))
    transport = HubTransport(hub)
    client._opener = transport
    client.handshake(hub_settings.device_id(edge), "ST-A")
    return SimpleNamespace(
        hub=hub, hub_db=hub_db, hub_app=hub_app, edge=edge, manager=manager, client=client,
        transport=transport, headers=device_headers(token),
    )


def definition(name: str, firmware: str = "", step_name: str = "") -> dict[str, Any]:
    """一份可发布的流程（基于演示流程）；``firmware`` 给了就在第一个测试项末尾加一个烧录动作。"""
    document = copy.deepcopy(DEFAULT_SCRIPT)
    document["name"], document["product_model"], document["station_code"] = name, "PROD-1", "ST-A"
    if step_name:
        document["steps"][0]["name"] = step_name
    if firmware:
        document["steps"][0]["actions"].append({"type": "flash", "firmware": firmware})
    return document


def release(hub: TestClient, name: str = "main.bin", content: bytes = FIRMWARE_BYTES, version: str = "2.0.0"):
    response = hub.post("/api/firmware/upload", headers={"X-Change-Note": "Regression: test_edge_hub_link"}, params={"name": name, "version": version}, content=content)
    assert response.status_code == 201, response.text


def publish_flow(hub: TestClient, document: dict[str, Any]) -> dict[str, Any]:
    """在控制台上建一个流程并发布，返回流程详情。"""
    created = hub.post("/api/scripts", headers={"X-Change-Note": "Regression: test_edge_hub_link"}, json={"definition": document})
    assert created.status_code == 201, created.text
    published = hub.post(f"/api/scripts/{created.json()['id']}/publish", headers={"X-Change-Note": "Regression: test_edge_hub_link"})
    assert published.status_code == 200, published.text
    return published.json()["flow"]


def republish(hub: TestClient, flow: dict[str, Any], document: dict[str, Any]) -> None:
    """改一个已发布的流程（存草稿、发布）。"""
    saved = hub.put(f"/api/scripts/{flow['id']}", headers={"X-Change-Note": "Regression: test_edge_hub_link"}, json={"definition": document})
    assert saved.status_code == 200, saved.text
    published = hub.post(f"/api/scripts/{flow['id']}/publish", headers={"X-Change-Note": "Regression: test_edge_hub_link"})
    assert published.status_code == 200, published.text


def flow_row(edge: Database, uid: str):
    return edge.one("SELECT version, enabled, sync_state, hub_revision FROM scripts WHERE uid = ?", (uid,))


def latest_revision(hub_db) -> int:
    return int(hub_db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")["revision"])


def open_errors(edge: Database) -> int:
    return int(edge.one("SELECT COUNT(*) AS n FROM sync_errors WHERE resolved_at IS NULL")["n"])


def firmware_change(name: str = "main.bin", revision: int = 5, op: str = "upsert", **extra: Any) -> dict[str, Any]:
    return {
        "entity": "firmware", "key": name, "op": op, "revision": revision,
        "payload": {"name": name, "version": "2.0.0", "size": len(FIRMWARE_BYTES), "sha256": SHA256, **extra},
    }


def waiting(edge: Database) -> list[dict[str, Any]]:
    """等待表里等固件的变更（按 revision 升序）。"""
    return [
        {"key": row["entity_key"], "revision": int(row["revision"]), "needs": json.loads(row["needs_json"])}
        for row in edge.all("SELECT entity_key, revision, needs_json FROM sync_waiting ORDER BY revision")
    ]


def wait_until(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def heartbeat_seen(hub_db) -> bool:
    row = hub_db.one("SELECT status_json FROM device_status WHERE station_code = 'ST-A'")
    return row is not None and bool(row["status_json"])


# ---------- 长轮询 ----------


def test_long_poll_returns_as_soon_as_the_hub_changes(link):
    """没有变更时长轮询在服务端挂着；别的线程一在 Hub 上发布，请求立刻带着变更返回，不用等到超时。"""
    since = latest_revision(link.hub_db)

    def publish_later() -> None:
        time.sleep(0.5)
        publish_flow(link.hub, definition("长轮询流程"))

    worker = threading.Thread(target=publish_later)
    worker.start()
    started = time.monotonic()
    data = link.client.pull_changes(since, limit=200, wait=15)
    elapsed = time.monotonic() - started
    worker.join(5)
    assert [row["entity"] for row in data["changes"]] == ["flow"]
    assert elapsed < 10, f"应在发布后立即返回（等了 {elapsed:.1f} 秒），而不是等满 15 秒"

    # 没有新变更时等满 wait 才返回空列表
    started = time.monotonic()
    assert link.client.pull_changes(data["next_since"], limit=200, wait=1)["changes"] == []
    assert time.monotonic() - started >= 0.9


def test_pull_request_carries_wait_and_a_longer_socket_timeout(link):
    """长轮询请求带 wait 参数（最长 60 秒）；换超时的是副本，原客户端不变。"""
    data = link.client.pull_changes(0, wait=500)
    method, url = link.transport.requests[-1]
    assert method == "GET" and "wait=60" in url
    assert [row["entity"] for row in data["changes"]] == ["product", "station"], "普通请求照常返回"
    assert link.client.timeout == 15 and link.client.with_timeout(70).timeout == 70


# ---------- 固件 ----------


def test_firmware_reaches_the_terminal_and_releases_the_flow_waiting_for_it(link):
    """Hub 释放固件并发布引用它的流程：终端这边下载失败时流程先挂着（不停用、不拿旧固件跑），
    重试成功后固件落到本机固件仓、流程随即生效；Hub 上删除固件，本机固件仓跟着删。"""
    release(link.hub)
    flow = publish_flow(link.hub, definition("烧录流程", "main.bin"))

    # 终端第一次下载时断网
    assert link.manager.pull_once(FlakyClient(link.client, failures=1)) >= 2
    staged = firmware_sync.pending(link.edge)
    assert [item["name"] for item in staged] == ["main.bin"]
    assert "模拟断网" in staged[0]["last_error"] and staged[0]["attempts"] == 1
    assert link.edge.one("SELECT 1 AS hit FROM scripts WHERE uid = ?", (flow["uid"],)) is None, "流程先挂着"
    assert open_errors(link.edge) == 0, "偶发失败不马上报错"
    assert [item["key"] for item in waiting(link.edge)] == [flow["uid"]]

    # Hub 上的文件丢了：服务端回 410，同样留在队列里重试，不影响别的数据
    store = link.hub_app.state.context.firmware
    store.path_for(SHA256).unlink()
    firmware_sync.retry_now(link.edge, "main.bin")
    assert link.manager.sync_firmware(link.client) == 0
    assert "固件文件丢失" in firmware_sync.pending(link.edge)[0]["last_error"]

    # 文件恢复 → 重试成功：固件登记进本机固件仓，内容与 Hub 上的一致，流程随即生效
    store.save_stream(io.BytesIO(FIRMWARE_BYTES))
    firmware_sync.retry_now(link.edge, "main.bin")
    assert link.manager.sync_firmware(link.client) == 1
    entry = flasher.find_firmware("main.bin")
    assert entry["version"] == "2.0.0" and entry["sha256"] == SHA256 and entry["size"] == len(FIRMWARE_BYTES)
    row = flow_row(link.edge, flow["uid"])
    assert (row["version"], row["enabled"], row["sync_state"]) == (1, 1, "synced")
    assert waiting(link.edge) == [] and firmware_sync.pending(link.edge) == []
    assert master.get_state(link.edge, "master_cursor") == latest_revision(link.hub_db)

    # Hub 上删掉流程和固件 → 本机固件仓里也没有了
    assert link.hub.delete(f"/api/scripts/{flow['id']}").status_code == 200
    assert link.hub.delete("/api/firmware/main.bin").status_code == 200
    link.manager.pull_once(link.client)
    assert not any(item["name"] == "main.bin" for item in flasher.load_firmware_index())


def test_waiting_flow_keeps_only_the_latest_version(link):
    """流程挂着期间又被改了：只应用最新的那一版；新版本不再引用这份固件时直接生效，旧版本作废。"""
    release(link.hub)
    flow = publish_flow(link.hub, definition("烧录流程", "main.bin"))
    link.manager.pull_once(FlakyClient(link.client))
    first_revision = waiting(link.edge)[0]["revision"]
    assert waiting(link.edge)[0]["needs"] == ["main.bin"]

    # v2：仍然引用 main.bin，替换掉挂着的 v1
    republish(link.hub, flow, definition("烧录流程", "main.bin", step_name="示例项 v2"))
    link.manager.pull_once(FlakyClient(link.client))
    entries = waiting(link.edge)
    assert [item["key"] for item in entries] == [flow["uid"]] and entries[0]["revision"] > first_revision

    # v3：不再烧录，直接生效；v2 的等待条目随之作废
    republish(link.hub, flow, definition("烧录流程"))
    link.manager.pull_once(FlakyClient(link.client))
    assert flow_row(link.edge, flow["uid"])["version"] == 3
    assert waiting(link.edge) == [] and open_errors(link.edge) == 0

    # 固件后来到位：本机固件仓里有了它，v3 不受影响
    firmware_sync.retry_now(link.edge, "main.bin")
    assert link.manager.sync_firmware(link.client) == 0
    assert flasher.find_firmware("main.bin")["sha256"] == SHA256
    assert flow_row(link.edge, flow["uid"])["version"] == 3


def test_stale_waiting_entry_is_not_applied_after_a_newer_version(link):
    """挂起期间本机已经有了更新的版本：旧的那条放行时不再应用，不会把流程退回旧版。"""
    release(link.hub)
    flow = publish_flow(link.hub, definition("烧录流程", "main.bin"))
    link.manager.pull_once(FlakyClient(link.client))
    old = waiting(link.edge)[0]
    # 本机已经有了更新的版本（例如这台终端自己改过流程并推送成功）
    link.edge.execute(
        "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, step_count, "
        "created_at, updated_at, hub_revision, sync_state) VALUES (?, '烧录流程', 'PROD-1', 'ST-A', 9, 1, '{}', 0, "
        "'', '', ?, 'synced')",
        (flow["uid"], old["revision"] + 5),
    )
    link.edge.execute("DELETE FROM sync_firmware")  # 固件已到位
    assert master.release_waiting(link.edge) == 0
    row = flow_row(link.edge, flow["uid"])
    assert (row["version"], row["hub_revision"]) == (9, old["revision"] + 5) and waiting(link.edge) == []


def test_download_verifies_checksum_and_size(link):
    """下载到的固件必须与清单逐字节一致：哈希或大小对不上都不交出来；服务端没有的固件按 404 报。"""
    release(link.hub, "主控 V2.bin")
    for sha256, size, message in (
        ("0" * 64, len(FIRMWARE_BYTES), "校验不一致"),
        (SHA256, len(FIRMWARE_BYTES) + 1, "校验不一致"),
        (SHA256, len(FIRMWARE_BYTES) - 1, "比清单登记的大"),
    ):
        with pytest.raises(FirmwareChecksumError, match=message):
            with link.client.download_firmware("主控 V2.bin", sha256, size):
                pass
    with pytest.raises(HubResponseError) as missing:
        with link.client.download_firmware("nope.bin", SHA256, len(FIRMWARE_BYTES)):
            pass
    assert missing.value.status == 404 and "没有发布" in str(missing.value)

    with link.client.download_firmware("主控 V2.bin", SHA256, len(FIRMWARE_BYTES)) as path:
        assert path.name == "主控 V2.bin" and path.read_bytes() == FIRMWARE_BYTES
        folder = path.parent
    assert not folder.exists(), "用完清理临时目录"
    assert any("%20V2.bin" in url for _method, url in link.transport.requests), "中文固件名要转义后再放进地址"


def test_firmware_failures_back_off_and_are_reported(link):
    """下载失败不阻塞别的主数据：固件留在队列里按 5 秒、10 秒… 退避重试，连续三次失败才记一条同步失败，
    成功后自动关掉；重启之后队列还在，等着它的流程在固件到位后生效。"""
    release(link.hub)
    flow = publish_flow(link.hub, definition("烧录流程", "main.bin"))
    publish_flow(link.hub, definition("普通流程"))
    link.manager.pull_once(link.client)
    # 新版本固件 + 仍然引用它的流程 v2：这次终端一直下载失败
    release(link.hub, version="2.1.0")
    republish(link.hub, flow, definition("烧录流程", "main.bin", step_name="示例项 v2"))
    link.manager.pull_once(FlakyClient(link.client))
    assert flow_row(link.edge, flow["uid"])["version"] == 1, "v2 挂着，本机仍是能跑的 v1"
    assert flow_row(link.edge, flow["uid"])["enabled"] == 1
    assert [item["key"] for item in waiting(link.edge)] == [flow["uid"]]

    fake = FakeHub(error=HubUnreachable("连接 Hub 失败：超时"))
    failed_before = link.edge.one("SELECT attempts FROM sync_firmware WHERE name = 'main.bin'")["attempts"]
    for attempt in range(1, 5):
        firmware_sync.retry_now(link.edge, "main.bin")
        assert firmware_sync.run_due(link.edge, fake) == []
        row = link.edge.one("SELECT attempts, next_attempt_at, last_error FROM sync_firmware WHERE name = 'main.bin'")
        assert row["attempts"] == failed_before + attempt and "超时" in row["last_error"]
    assert open_errors(link.edge) == 1, "连续失败只留一条未解决的记录，重试时更新内容"
    # 没到下一次重试时间：不重复下载
    assert firmware_sync.run_due(link.edge, fake) == [] and len(fake.downloads) == 4

    # 重启之后队列还在，新的同步管理器接着处理；成功后 v2 生效
    firmware_sync.retry_now(link.edge, "main.bin")
    assert SyncManager(link.edge).sync_firmware(FakeHub()) == 1
    assert firmware_sync.pending(link.edge) == [] and open_errors(link.edge) == 0
    assert flow_row(link.edge, flow["uid"])["version"] == 2
    assert flasher.find_firmware("main.bin")["version"] == "2.1.0"


def test_firmware_waits_while_a_flash_job_is_using_it(link):
    """烧录台有任务正用着这份固件时不中途换文件：留在队列里等任务结束，任务结束后自动更新。"""
    master._apply_changes(link.edge, [firmware_change(component="主控")])
    now = utc_now()
    with link.edge.transaction() as connection:
        connection.execute(
            "INSERT INTO flash_jobs(profile, backend, manual, config_json, firmware_name, status, created_at, "
            "updated_at) "
            "VALUES ('default', '', 0, '{}', 'main.bin', 'RUNNING', ?, ?)",
            (now, now),
        )
    fake = FakeHub()
    assert firmware_sync.run_due(link.edge, fake) == [] and fake.downloads == []
    row = link.edge.one("SELECT attempts, last_error FROM sync_firmware WHERE name = 'main.bin'")
    assert row["attempts"] == 1 and "烧录任务" in row["last_error"]

    link.edge.execute("UPDATE flash_jobs SET status = 'OK'")
    firmware_sync.retry_now(link.edge, "main.bin")
    assert firmware_sync.run_due(link.edge, fake) == ["main.bin"]
    entry = flasher.find_firmware("main.bin")
    assert entry["component"] == "主控" and entry["sha256"] == SHA256

    # 主服务端上的部件是自由填写的，本机不认识的按“通用”处理，不能因此登记失败
    master._apply_changes(link.edge, [firmware_change(name="boot.hex", revision=6, component="bootloader")])
    assert firmware_sync.run_due(link.edge, fake) == ["boot.hex"]
    assert flasher.find_firmware("boot.hex")["component"] == ""


# ---------- 维修登记 ----------


def test_repairs_registered_on_the_hub_reach_the_terminal(link):
    """维修登记是主数据：Hub 上登记、修改、删除，终端拉取后本机库跟着变。"""
    created = link.hub.post(
        "/api/repairs", json={"sn": "SN-R1", "defect_code": "COMM", "result": "FIXED", "minutes": 20}
    )
    assert created.status_code == 201, created.text
    repair_id = created.json()["id"]
    link.manager.pull_once(link.client)
    row = link.edge.one("SELECT * FROM repair_records WHERE id = ?", (repair_id,))
    assert (row["sn"], row["defect_code"], row["result"], row["minutes"]) == ("SN-R1", "COMM", "FIXED", 20)
    assert row["created_at"] == created.json()["created_at"] and row["revision"] == created.json()["revision"]

    updated = link.hub.put(f"/api/repairs/{repair_id}", json={"result": "SCRAP", "note": "主板损坏"})
    assert updated.status_code == 200, updated.text
    link.manager.pull_once(link.client)
    row = link.edge.one("SELECT result, note, revision FROM repair_records WHERE id = ?", (repair_id,))
    assert (row["result"], row["note"], row["revision"]) == ("SCRAP", "主板损坏", updated.json()["revision"])

    assert link.hub.delete(f"/api/repairs/{repair_id}").status_code == 200
    link.manager.pull_once(link.client)
    assert link.edge.one("SELECT 1 AS hit FROM repair_records WHERE id = ?", (repair_id,)) is None


# ---------- 心跳 ----------


def seed_run(edge: Database, *, run_id: str = "run-1", sn: str = "SN-1", debug: int = 0) -> str:
    """在终端库里放一次 RUNNING 的运行和它的测试项（1 通过、1 失败、1 屏蔽、1 待执行），返回开始时刻。"""
    script = edge.one("SELECT * FROM scripts LIMIT 1")
    now = utc_now()
    edge.execute(
        "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
        (sn, script["product_model"], now),
    )
    with edge.transaction() as connection:
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, station, "
            "operator, status, debug, current_item, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'ST-A', 'tester', 'RUNNING', ?, "
            "'电流测试', ?)",
            (run_id, sn, script["product_model"], script["id"], script["version"], script["definition_json"],
             debug, now),
        )
        for index, (state, skipped) in enumerate((("PASS", 0), ("FAIL", 0), ("PASS", 1), ("PENDING", 0)), 1):
            connection.execute(
                "INSERT INTO test_items(run_id, item_id, item_name, sequence, status, skipped) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, f"i{index}", f"测试项 {index}", index, state, skipped),
            )
    return now


def add_flash_job(edge: Database, status: str) -> None:
    now = utc_now()
    with edge.transaction() as connection:
        connection.execute(
            "INSERT INTO flash_jobs(profile, backend, manual, config_json, firmware_name, status, created_at, "
            "updated_at) "
            "VALUES ('', '', 0, '{}', 'main.bin', ?, ?, ?)",
            (status, now, now),
        )


def live_state(hub: TestClient) -> str:
    live = hub.get("/api/hub/live").json()
    return next(item["state"] for item in live["terminals"] if item["station_code"] == "ST-A")


def test_heartbeat_reports_running_work_to_the_hub(link):
    """心跳带上在测的运行与进度、老化任务、烧录台任务数和主数据版本；Hub 的实时状态里能看到这台终端在测什么。"""
    run_started = seed_run(link.edge)
    link.manager.pull_once(link.client)
    now = utc_now()
    script = link.edge.one("SELECT * FROM scripts LIMIT 1")
    with link.edge.transaction() as connection:
        connection.execute(
            "INSERT INTO aging_jobs(id, name, product_model, script_id, script_version, script_name, steps_json, "
            "config_json, operator, created_at) VALUES ('job-1', '整机老化', ?, ?, 1, '老化流程', '[]', ?, 'tester', ?)",
            (script["product_model"], script["id"], '{"max_cycles": 50}', now),
        )
        connection.execute(
            "INSERT INTO aging_channels(job_id, channel_no, sn, status, cycle_count, started_at) "
            "VALUES ('job-1', 1, 'SN-A1', 'RUNNING', 7, ?)",
            (now,),
        )
        connection.execute("INSERT INTO aging_channels(job_id, channel_no, status) VALUES ('job-1', 2, 'IDLE')")
    add_flash_job(link.edge, "QUEUED")

    payload = status.build_status(link.edge)
    assert payload["device_id"] == hub_settings.device_id(link.edge) and payload["master_cursor"] == 2
    run = payload["run"]
    assert {key: run[key] for key in (
        "run_id", "sn", "product_model", "flow_name", "started_at", "total", "done", "passed", "failed", "skipped",
        "current_item",
    )} == {
        "run_id": "run-1", "sn": "SN-1", "product_model": script["product_model"], "flow_name": script["name"],
        "started_at": run_started, "total": 4, "done": 3, "passed": 1, "failed": 1, "skipped": 1,
        "current_item": "电流测试",
    }
    assert run["flow_uid"] == (script["uid"] or "") and run["elapsed_ms"] >= 0
    assert payload["aging"] == {
        "job_id": "job-1", "name": "整机老化", "started_at": now,
        "channels": [{"channel_no": 1, "sn": "SN-A1", "status": "RUNNING", "cycle": 7, "cycles": 50}],
    }
    assert (payload["flash"], payload["queue"], payload["debug"], payload["app_version"]) == (1, 0, False, APP_VERSION)
    assert status.is_busy(payload)

    reply = link.client.send_status(payload)
    assert reply["ok"] and reply["latest_revision"] == latest_revision(link.hub_db)
    live = link.hub.get("/api/hub/live").json()
    terminal = next(item for item in live["terminals"] if item["station_code"] == "ST-A")
    assert terminal["online"] and terminal["state"] == "testing" and terminal["flash"] == 1 and terminal["synced"]
    testing = live["testing"][0]
    assert (testing["sn"], testing["done"], testing["total"], testing["progress"]) == ("SN-1", 3, 4, 75)
    assert live["aging"][0]["running"] == 1 and live["summary"]["testing"] == 1

    # 只有单步调试在跑：不报 run，但报 debug；老化任务还在，Hub 上显示在老化
    link.edge.execute("UPDATE test_runs SET status = 'PASS' WHERE id = 'run-1'")
    seed_run(link.edge, run_id="run-dbg", debug=1)
    payload = status.build_status(link.edge)
    assert payload["run"] is None and payload["debug"] is True and payload["aging"] is not None
    link.client.send_status(payload)
    assert live_state(link.hub) == "aging"

    # 全部结束：空闲
    link.edge.execute("UPDATE test_runs SET status = 'PASS' WHERE id = 'run-dbg'")
    link.edge.execute("UPDATE aging_channels SET status = 'PASS', finished_at = ? WHERE job_id = 'job-1'", (now,))
    link.edge.execute("UPDATE flash_jobs SET status = 'OK'")
    idle = status.build_status(link.edge)
    assert (idle["run"], idle["debug"], idle["aging"], idle["flash"], idle["queue"]) == (None, False, None, 0, 0)
    assert not status.is_busy(idle)
    link.client.send_status(idle)
    assert live_state(link.hub) == "idle"


# ---------- 健康检查与后台线程 ----------


def test_health_carries_the_master_data_revision(link, monkeypatch):
    """``/api/health`` 带本机主数据版本：应用了下发的变更、固件到位并放行流程后各 +1，页面据此刷新列表。"""
    monkeypatch.setattr(app_module, "database", link.edge)
    terminal = TestClient(app_module.app)

    def revision() -> int:
        response = terminal.get("/api/health")
        assert response.status_code == 200
        return response.json()["master_revision"]

    before = revision()
    publish_flow(link.hub, definition("版本流程"))
    link.manager.pull_once(link.client)
    after_pull = revision()
    assert after_pull == before + 1

    # 固件晚一步才到位：应用变更时 +1，固件到位、流程放行时再 +1
    release(link.hub)
    publish_flow(link.hub, definition("烧录流程", "main.bin"))
    link.manager.pull_once(FlakyClient(link.client))
    assert revision() == after_pull + 1
    firmware_sync.retry_now(link.edge, "main.bin")
    assert link.manager.sync_firmware(link.client) == 1
    assert revision() == after_pull + 2

    report = link.manager.status()
    assert report["master_cursor"] == latest_revision(link.hub_db) == report["latest_revision"]
    assert report["firmware_pending"] == []


def test_sync_threads_deliver_published_data_within_seconds(link, monkeypatch):
    """后台线程整体跑起来：控制台上发布流程 / 释放固件 / 登记维修，终端几秒内自动到位，不用人点同步。"""
    hub_settings.save_config(link.edge, {"interval_seconds": 5})
    # 后台线程自己建的客户端（握手、自助接入时另建的）也都走通到这台 Hub 的出口，不出网络
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers, **kwargs: link.transport)
    link.manager.start()
    threads = list(link.manager._threads)
    assert [thread.name for thread in threads] == [
        "hub-sync-master", "hub-sync-pull", "hub-sync-ingest", "hub-sync-status", "hub-sync-discovery",
    ]
    try:
        release(link.hub)
        flow = publish_flow(link.hub, definition("烧录流程", "main.bin"))
        repair = link.hub.post("/api/repairs", json={"sn": "SN-R9", "result": "PENDING"}).json()

        def delivered() -> bool:
            return (
                link.edge.one("SELECT 1 AS hit FROM repair_records WHERE id = ?", (repair["id"],)) is not None
                and link.edge.one("SELECT 1 AS hit FROM scripts WHERE uid = ?", (flow["uid"],)) is not None
            )

        assert wait_until(delivered), "发布后 10 秒内流程、固件、维修登记应自动同步到终端"
        assert flasher.find_firmware("main.bin")["sha256"] == SHA256
        assert wait_until(lambda: link.manager.status()["master_cursor"] == latest_revision(link.hub_db))
        # 心跳线程把本机状态报了上来（握手和拉取只会建出没有状态内容的那一行，心跳才写 status_json）
        assert wait_until(lambda: heartbeat_seen(link.hub_db))
    finally:
        link.manager.stop()
    # 卡在长轮询里的线程等这次请求返回（最长 5 秒）后退出
    assert wait_until(lambda: all(not thread.is_alive() for thread in threads), timeout=15)


def test_pinned_firmware_versions_sync_on_demand_without_flipping_current(link):
    """流程钉住 名称@历史版本 / 未发布入库版本 时：终端按需下载该版本（set_active=False 不动当前版本指针），
    下载完再放行流程编译；本机当前版本仍是 Hub 发布的 active 版本，流程不会被停用。"""
    content_v1 = b"FIRMWARE-CONTENT-V1"
    content_v15 = b"FIRMWARE-CONTENT-1.5"
    release(link.hub, "pin.bin", content_v1, version="1.0.0")
    release(link.hub, "pin.bin", b"FIRMWARE-CONTENT-V2", version="2.0.0")
    staged_only = link.hub.post(
        "/api/firmware/upload", headers={"X-Change-Note": "Regression: test_edge_hub_link"},
        params={"name": "pin.bin", "version": "1.5.0", "set_active": "false"},
        content=content_v15,
    )
    assert staged_only.status_code == 201, staged_only.text

    pinned_old = publish_flow(link.hub, definition("钉旧版流程", "pin.bin@1.0.0"))
    pinned_unreleased = publish_flow(link.hub, definition("钉入库版流程", "pin.bin@1.5.0"))

    # 单独按版本下载：拿到指定版本的字节，版本不存在返回 404
    with link.client.download_firmware_version("pin.bin", "1.0.0") as path:
        assert path.read_bytes() == content_v1
    with pytest.raises(HubResponseError) as missing:
        with link.client.download_firmware_version("pin.bin", "9.9.9"):
            pass
    assert missing.value.status == 404

    # 全新终端首次拉取：两个流程都不因缺钉住的版本而停用，当前版本保持 2.0.0
    link.manager.pull_once(link.client)
    assert flow_row(link.edge, pinned_old["uid"])["enabled"] == 1
    assert flow_row(link.edge, pinned_unreleased["uid"])["enabled"] == 1
    assert flasher.find_firmware("pin.bin@1.0.0")["sha256"] == hashlib.sha256(content_v1).hexdigest()
    assert flasher.find_firmware("pin.bin@1.5.0")["sha256"] == hashlib.sha256(content_v15).hexdigest()
    assert flasher.find_firmware("pin.bin")["version"] == "2.0.0", "钉住旧版本入库不能抢占本机当前版本指针"
    assert firmware_sync.pending(link.edge) == [] and waiting(link.edge) == [] and open_errors(link.edge) == 0


def test_flow_with_missing_local_bare_firmware_is_staged_and_released(link):
    """流程引用本机完全没有、且本轮没有固件变更队列项的裸固件名时：先补拉当前发布版再应用流程，不先停用。"""
    release(link.hub, "bare.bin", b"BARE-V1", version="1.0.0")
    flow = publish_flow(link.hub, definition("裸固件流程", "bare.bin"))
    master._apply_changes(link.edge, [{
        "entity": "flow", "key": flow["uid"], "op": "upsert", "revision": 10,
        "payload": {
            "uid": flow["uid"], "name": flow["name"], "product_model": flow["product_model"],
            "station_code": flow["station_code"], "version": flow["version"], "enabled": True,
            "definition": flow["definition"],
        },
    }])
    assert waiting(link.edge) and link.edge.one("SELECT name FROM scripts WHERE uid = ?", (flow["uid"],)) is None
    assert firmware_sync.run_due(link.edge, link.client) == ["bare.bin"]
    assert master.release_waiting(link.edge) == 1
    row = flow_row(link.edge, flow["uid"])
    assert row["enabled"] == 1 and flasher.find_firmware("bare.bin")["version"] == "1.0.0"
