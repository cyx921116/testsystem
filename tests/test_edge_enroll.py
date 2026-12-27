"""终端自助接入：终端不用人填 token，自己向主服务端登记换回 token；配置文件可以预置同步配置。

终端这边用的是真实的 ``HubClient`` 和 ``SyncManager``，只是把网络出口接到 Hub 的 TestClient 上（不出网络），
所以登记请求的格式、被拒时的错误分类、退避都是线上那一套代码。服务端那一侧的规则见 test_hub_enrollment.py。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.error import URLError
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.config as config
from hub_console_helpers import login, make_hub
from test_edge_hub_link import HubTransport
from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.hubsync import client as client_module
from testsystem.hubsync import discovery, hub_settings, master
from testsystem.hubsync import manager as manager_module
from testsystem.hubsync.client import HubError, HubResponseError, HubUnreachable
from testsystem.hubsync.manager import DISCOVERY_AFTER_S, ENROLL_RETRY_S, SyncManager
from testsystem.version import APP_VERSION

HUB_URL = "http://127.0.0.1:8100"
#: 一个没人监听的本机端口：配置里填它，后台线程立刻被拒，不会真的往外发请求
UNREACHABLE = "http://127.0.0.1:9"


def enroll_requests(link: SimpleNamespace) -> int:
    return sum(1 for _method, url in link.transport.requests if url.endswith("/api/v1/enroll"))


def route_to(monkeypatch: pytest.MonkeyPatch, opener: Any) -> None:
    """让所有 HubClient 的网络出口走 ``opener``（``.open(request, timeout)``），不出网络。

    换的是 urllib 的 OpenerDirector 工厂而不是 ``HubClient._open``：非 2xx → HubResponseError 的翻译在 ``_open`` 里，
    要让线上一整套都跑到。
    """
    monkeypatch.setattr(client_module.urllib.request, "build_opener", lambda *handlers, **kwargs: opener)


@pytest.fixture()
def link(tmp_path, monkeypatch):
    """一台开放接入的厂内 Hub + 一个启用同步、填了地址但没有 token 的终端。终端的请求都转给这台 Hub。"""
    _hub_db, hub_app = make_hub(tmp_path / "hub", uplink_autostart=False)
    hub = TestClient(hub_app)
    login(hub)
    hub.put("/api/hub/enrollment", json={"mode": "open"})
    edge = Database(tmp_path / "edge.db")
    edge.initialize()
    hub_settings.save_config(
        edge, {"enabled": True, "url": HUB_URL, "token": "", "station_code": "ST-A", "discovery": False}
    )
    transport = HubTransport(hub)
    route_to(monkeypatch, transport)
    monkeypatch.setattr(manager_module, "computer_name", lambda: "A 工位电脑")
    return SimpleNamespace(hub=hub, edge=edge, manager=SyncManager(edge), transport=transport, monkeypatch=monkeypatch)


def hub_devices(hub: TestClient) -> dict[str, dict[str, Any]]:
    response = hub.get("/api/hub/devices")
    assert response.status_code == 200, response.text
    return {row["station_code"]: row for row in response.json()}


def issue_code(hub: TestClient, station: str = "ST-A") -> str:
    response = hub.post("/api/hub/enrollment/codes", json={"station_code": station})
    assert response.status_code == 201, response.text
    return response.json()["enroll_code"]


# ---------- 自动登记 ----------


def test_a_terminal_without_a_token_enrolls_itself(link):
    """手里没有 token：先凭自己的工站编号登记，拿到的 token 记进配置；之后 60 秒内直接复用，不再登记。"""
    manager, edge = link.manager, link.edge
    status = manager.status()
    assert status["config"]["has_token"] is False and status["discovering"] is False and status["hub_id"] == ""

    client = manager._prepare()
    assert client is not None and client.token
    stored = hub_settings.load_config(edge)
    assert stored["token"] == client.token, "拿到的 token 记进了配置，重启后还在"
    assert stored["enabled"] is True and stored["url"] == HUB_URL
    device = hub_devices(link.hub)["ST-A"]
    assert device["device_id"] == hub_settings.device_id(edge)
    assert device["name"] == "A 工位电脑" and device["app_version"] == APP_VERSION, "服务端上显示的是电脑名"
    status = manager.status()
    assert status["hub_id"].startswith("hub_") and status["hub_version"] == APP_VERSION and status["enrolled_at"]
    assert [urlparse(url).path for _method, url in link.transport.requests] == [
        "/api/v1/enroll", "/api/v1/handshake",
    ], "登记之后紧接着握一次手"

    # 握手还在有效期里：直接复用，一个请求都不发
    again = manager._prepare()
    assert again is not None and again.token == client.token
    assert len(link.transport.requests) == 2
    assert manager.pull_once(client, wait=0) == 0, "拿到的 token 直接能用"


def test_concurrent_threads_enroll_only_once(link, monkeypatch):
    """四个线程同时发现没有 token：只登记一次。各自去登记的话会互相把对方刚拿到的 token 作废。"""
    manager = link.manager
    release = threading.Event()
    forward = link.transport.open

    class SlowTransport:
        """登记请求压一会儿再转出去，好让四个线程都挤到一起。"""

        def open(self, request: Any, timeout: float | None = None) -> Any:
            if request.full_url.endswith("/api/v1/enroll"):
                release.wait(5)
            return forward(request, timeout)

    route_to(monkeypatch, SlowTransport())
    results: list[Any] = []
    threads = [threading.Thread(target=lambda: results.append(manager._prepare())) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)  # 让它们都卡在登记 / 等锁上
    release.set()
    for thread in threads:
        thread.join(10)
    assert len(results) == 4 and all(client is not None for client in results)
    assert len({client.token for client in results}) == 1
    assert enroll_requests(link) == 1
    assert all(hub_settings.load_config(link.edge)["token"] == client.token for client in results)


def test_enrollment_sends_the_station_code_and_the_code_from_the_config(link):
    """接入码方式：终端带着配置里的接入码去登记；工站编号用「数据同步」页填的那个。"""
    code = issue_code(link.hub, "ST-9")
    hub_settings.save_config(link.edge, {"station_code": "ST-9", "enroll_code": code})
    assert link.manager._prepare() is not None
    assert set(hub_devices(link.hub)) == {"ST-9"}
    status = link.manager.status()
    assert status["config"]["has_enroll_code"] is True and status["station_code"] == "ST-9"


def test_a_reset_token_is_recovered_without_anyone_touching_the_terminal(link):
    """管理员在服务端上重置 token：终端的下一次请求被拒（401），作废握手缓存后下一轮自己重新接入。"""
    manager = link.manager
    client = manager._prepare()
    assert client is not None
    old_token = client.token
    device_id = hub_settings.device_id(link.edge)
    assert link.hub.post("/api/hub/devices/ST-A/token").status_code == 200

    with pytest.raises(HubResponseError) as refused:
        client.pull_changes(0)
    assert refused.value.status == 401
    manager._rejected(refused.value)  # 后台线程统一走这里
    assert "token 无效" in master.get_state(link.edge, "last_error")
    assert enroll_requests(link) == 1, "被拒的那一刻不去登记"

    fresh = manager._prepare()
    assert fresh is not None and fresh.token not in {"", old_token}
    assert enroll_requests(link) == 2
    assert fresh.pull_changes(0)["latest"] >= 0, "新 token 直接能用"
    assert hub_devices(link.hub)["ST-A"]["device_id"] == device_id
    assert master.get_state(link.edge, "last_error") == "", "自己接回来之后，那条 401 的提示不再挂着"


def test_a_stale_error_disappears_once_the_terminal_is_back_online(link):
    """终端恢复之后，页面上旧的失败提示要消失——哪怕一直没有数据可拉。

    以前只有真的拉到 / 发出数据时才清：主服务端重启、或者重置 token 之后，终端明明已经连回来了，
    「数据同步」页还一直挂着“连不上 / 401”，看着像没恢复。
    """
    manager = link.manager
    client = manager._prepare()
    assert client is not None

    manager._mark_error("连接 Hub 失败： timed out")
    assert manager.status()["last_error"] == "连接 Hub 失败： timed out"
    assert manager.pull_once(client, wait=0) == 0
    assert manager.status()["last_error"] == "", "长轮询正常返回（没有变更）也说明连接是通的"

    assert link.hub.post("/api/hub/devices/ST-A/token").status_code == 200
    manager._mark_error("HTTP 401：设备 token 无效")
    _client, info, enrolled = manager._connect(force_handshake=True)
    assert enrolled is True and info["station_code"] == "ST-A"
    assert manager.status()["last_error"] == "", "重新接入并握手成功后，旧的失败提示不再挂着"
    manager._mark_error("固件校验和不一致")
    assert manager.status()["last_error"] == "固件校验和不一致", "之后新出的错误照常显示"


def handshake_requests(link: SimpleNamespace) -> int:
    return sum(1 for _method, url in link.transport.requests if url.endswith("/api/v1/handshake"))


def test_a_token_typed_in_by_hand_shakes_again_before_pushing(link):
    """管理员在服务端重置 token、再把新 token 手工填回终端：上一轮握手还没过期，也要先重新握手再推数据。

    不重新握手的话，服务端那边设备还是「已解绑」，推上去的数据只能按设备行号（row-N）记；
    等重新握手绑定 device_id 后再补传同一条，就成了另一条（审计重复计数）。
    """
    manager, edge = link.manager, link.edge
    client = manager._prepare()
    assert client is not None
    device_id = hub_settings.device_id(edge)
    reset = link.hub.post("/api/hub/devices/ST-A/token")
    assert reset.status_code == 200 and reset.json()["device"]["device_id"] == "", "重置后设备解绑"
    shaken = handshake_requests(link)

    # 「数据同步」页只改了 token（保存走的就是这条路径），握手缓存还在有效期内
    hub_settings.save_config(edge, {"token": reset.json()["token"]})
    manager.config_changed()
    fresh = manager._prepare()
    assert fresh is not None and fresh.token == reset.json()["token"]
    assert handshake_requests(link) == shaken + 1, "换了 token 先重新握手，再拿它去推数据"
    assert hub_devices(link.hub)["ST-A"]["device_id"] == device_id, "推数据之前设备已重新绑定"
    assert enroll_requests(link) == 1, "手工填回的新 token 有效，不必再自助登记"

    # 这组地址 + token 握过手了：之后照常复用，改同步间隔这类无关配置也不作废
    hub_settings.save_config(edge, {"interval_seconds": 45})
    manager.config_changed()
    assert manager._prepare() is not None and handshake_requests(link) == shaken + 1


# ---------- 被拒之后 ----------


def test_a_refused_enrollment_is_reported_and_not_retried_for_a_minute(link):
    """服务端要接入码而终端没有：报出服务端给的原因；一分钟内反复重试不再发请求；填上接入码后立刻接上。"""
    manager, edge = link.manager, link.edge
    link.hub.put("/api/hub/enrollment", json={"mode": "code"})
    with pytest.raises(HubResponseError) as refused:
        manager._prepare()
    assert refused.value.status == 403 and "要求接入码" in str(refused.value)

    for _ in range(5):
        with pytest.raises(HubError) as again:
            manager._prepare()
        assert not isinstance(again.value, HubResponseError), "一分钟内直接沿用上次的原因，不再去问服务端"
        assert "要求接入码" in str(again.value) and "被拒" in str(again.value)
    assert enroll_requests(link) == 1
    assert manager._auth_retry_after - time.monotonic() > ENROLL_RETRY_S - 5

    # 页面上填了接入码并保存：管理器忘掉被拒的事，这一轮就去登记
    hub_settings.save_config(edge, {"enroll_code": issue_code(link.hub)})
    manager.config_changed()
    assert manager._prepare() is not None and enroll_requests(link) == 2
    assert manager._auth_error == "" and manager._auth_retry_after == 0.0, "接上之后闸门清掉"


def test_retry_resumes_when_the_minute_is_over(link):
    """过了一分钟：不用任何人干预，自己再去问一次。"""
    manager = link.manager
    link.hub.put("/api/hub/enrollment", json={"mode": "off"})
    with pytest.raises(HubResponseError):
        manager._prepare()
    manager._auth_retry_after = time.monotonic() - 1
    with pytest.raises(HubResponseError):
        manager._prepare()
    assert enroll_requests(link) == 2


def test_same_station_second_terminal_enrolls_and_both_stay_connected(link):
    """同一工站编号下第二台电脑接入不再报 station_taken：两台各自持有独立 token，同时可握手与拉数据。"""
    manager = link.manager
    other = link.hub.post("/api/v1/enroll", json={"station_code": "ST-A", "device_id": "dev_other_00001"})
    assert other.status_code == 200, other.text
    client = manager._prepare()
    assert client is not None and client.pull_changes(0)["latest"] >= 0
    other_token = other.json()["token"]
    assert link.hub.post("/api/v1/handshake", headers={"Authorization": f"Bearer {other_token}"},
                         json={"device_id": "dev_other_00001", "station_code": "ST-A"}).status_code == 200
    device_ids = {row["device_id"] for row in link.hub.get("/api/hub/devices").json() if row["station_code"] == "ST-A"}
    assert device_ids == {"dev_other_00001", hub_settings.device_id(link.edge)}


def test_disabled_terminal_is_told_why(link):
    """终端被停用：提示是被管理员停用，而不是 token 不对；重新启用后原来的 token 又能用了。"""
    manager = link.manager
    assert manager._prepare() is not None
    link.hub.put("/api/hub/devices/ST-A/enabled", json={"enabled": False})
    with pytest.raises(HubResponseError) as refused:
        manager.test_connection()
    assert refused.value.status == 403 and "已被管理员停用" in str(refused.value)

    link.hub.put("/api/hub/devices/ST-A/enabled", json={"enabled": True})
    info = manager.test_connection()
    assert info["enrolled"] is False and info["hub_version"] == APP_VERSION


# ---------- 测试连接 ----------


def test_test_connection_reports_whether_it_enrolled(link):
    """页面「测试连接」走同一条路：第一次顺带完成登记，以后只是握手。"""
    manager = link.manager
    first = manager.test_connection()
    assert first["enrolled"] is True and first["hub_version"] == APP_VERSION and first["hub_id"].startswith("hub_")
    assert master.get_state(link.edge, "last_success_at") and master.get_state(link.edge, "last_error") == ""
    again = manager.test_connection()
    assert again["enrolled"] is False and again["hub_id"] == first["hub_id"]
    assert enroll_requests(link) == 1


def test_test_connection_needs_an_address(link):
    manager, edge = link.manager, link.edge
    hub_settings.save_config(edge, {"url": ""})
    with pytest.raises(ValueError, match="主服务端地址"):
        manager.test_connection()
    assert manager._prepare() is None and manager.run_master_once() == "disabled"
    hub_settings.save_config(edge, {"url": HUB_URL, "enabled": False})
    with pytest.raises(ValueError):
        manager.test_connection()
    assert link.transport.requests == []


def test_network_failures_are_not_mistaken_for_a_refusal(link, monkeypatch):
    """连不上服务端（断网）不算被拒：照常退避重试，不进那一分钟的闸；同时开始计“连不上多久了”。"""
    manager = link.manager
    assert manager._prepare() is not None

    class Offline:
        def open(self, request: Any, timeout: float | None = None) -> Any:
            raise URLError("模拟断网")

    route_to(monkeypatch, Offline())
    manager._last_handshake = 0.0
    for _ in range(3):
        with pytest.raises(HubUnreachable):
            manager._prepare()
    assert manager._auth_retry_after == 0.0 and manager._auth_error == ""
    assert manager._unreachable_since > 0
    current = hub_settings.load_config(link.edge)
    assert manager._discovery_active(current) is False, "还没满 5 分钟"
    hub_settings.save_config(link.edge, {"discovery": True})
    current = hub_settings.load_config(link.edge)
    assert manager._discovery_active(current) is False, "还没满 5 分钟"
    assert manager._discovery_active(current, now=time.monotonic() + DISCOVERY_AFTER_S) is True
    # 地址是配置文件里写死的：管理员指定了连哪一台，连不上也不替他找别的
    link.edge.save_setting(hub_settings.MANAGED_KEY, ["discovery", "url"])
    assert manager._discovery_active(current, now=time.monotonic() + DISCOVERY_AFTER_S) is False
    link.edge.save_setting(hub_settings.MANAGED_KEY, [])
    # 网络回来后握手成功：计时清零
    route_to(monkeypatch, link.transport)
    assert manager._prepare() is not None and manager._unreachable_since == 0.0
    assert manager._discovery_active(current, now=time.monotonic() + DISCOVERY_AFTER_S) is False


def test_a_fresh_terminal_has_sync_off_by_default(tmp_path):
    """新装的终端（没保存过配置）：同步与自动查找默认关闭（0.16.0 起）——调试/待装机终端落在产线
    局域网里不会自己连上生产 Hub；要接主服务端的终端由管理员在「数据同步」页显式开启。"""
    edge = Database(tmp_path / "fresh.db")
    edge.initialize()
    manager = SyncManager(edge)
    fresh = hub_settings.load_config(edge)
    assert fresh["enabled"] is False and fresh["discovery"] is False
    assert fresh["url"] == "" and fresh["token"] == "" and fresh["discovery_port"] == 8100
    assert manager.status()["discovering"] is False and manager._prepare() is None
    # 要接主服务端的终端：页面上显式开启（保存后一直以页面为准），没有地址且开着查找 = 正在查找
    hub_settings.save_config(edge, {"enabled": True, "discovery": True})
    fresh = hub_settings.load_config(edge)
    assert fresh["enabled"] is True and manager.status()["discovering"] is True


# ---------- 配置文件预置 ----------


@pytest.fixture()
def terminal(tmp_path, monkeypatch):
    """一个终端应用（临时数据库）。

    启动流程里和同步无关的后台任务（老化、维护、烧录台收尾）换成空操作；自动查找的探测换成记录器，
    不往局域网发广播。
    """
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    database = Database(tmp_path / "edge.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    for owner, names in (
        (app_module.aging_manager, ("start", "shutdown")),
        (app_module.maintenance, ("start", "stop")),
        (app_module.flash_jobs, ("recover", "shutdown")),
        (app_module.executor, ("shutdown",)),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, lambda *args, **kwargs: None)
    finds: list[list[int]] = []

    def record(ports: Any, *, hub_id: str = "") -> discovery.Found:
        finds.append(list(ports))
        return discovery.Found()

    monkeypatch.setattr(manager_module.discovery, "find", record)
    config.reset_active_settings()
    yield SimpleNamespace(db=database, settings=None, finds=finds)
    config.reset_active_settings()
    RESOURCES.reset()


def provision(terminal: SimpleNamespace, **items: Any) -> None:
    """登记启动配置（相当于 testsystem.conf 的 [hub] 段写了这几项），并按应用的启动流程应用一次。"""
    terminal.settings = config.Settings(
        host="127.0.0.1", port=8000, data_dir=terminal.db.path.parent / "data", secure_cookie=False, login_hints=True,
        log_level="info", config_path=None, hub=config.HubProvision(**items),
    )
    config.set_active_settings(terminal.settings)
    app_module.apply_hub_provisioning()


def admin_client() -> TestClient:
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client


def sync_config(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/hub/status")
    assert response.status_code == 200, response.text
    return response.json()["config"]


def test_config_file_items_win_at_startup_and_are_locked_on_the_page(terminal):
    """配置文件写了地址和接入码：启动就写进同步配置并启用；这几项页面上锁定，其余的仍由页面管理。"""
    provision(terminal, url=UNREACHABLE, enroll_code="7KPT-9XRD-2MWF-QHBN", discovery=False)
    client = admin_client()
    shown = sync_config(client)
    assert shown["url"] == UNREACHABLE and shown["enabled"] is True, "写了地址就等于启用"
    assert shown["has_enroll_code"] is True and shown["discovery"] is False
    assert shown["managed"] == ["discovery", "enabled", "enroll_code", "url"]
    assert "7KPT" not in client.get("/api/hub/status").text, "接入码不回显"
    assert terminal.finds == [], "自动查找被配置文件关掉了"

    locked = client.put("/api/hub/config", json={"url": "http://10.0.0.9:8100"})
    assert locked.status_code == 409 and "主服务端地址" in locked.json()["detail"]
    assert "testsystem.conf" in locked.json()["detail"]
    assert client.put("/api/hub/config", json={"enroll_code": ""}).status_code == 409
    assert client.put("/api/hub/config", json={"discovery": True}).status_code == 409
    assert client.put("/api/hub/config", json={"enabled": False}).status_code == 409
    assert sync_config(client)["enabled"] is True, "被拒的保存没有改动任何一项"
    # 原样再提交一次不算改；没被配置文件管理的项照常能改
    assert client.put("/api/hub/config", json={"url": UNREACHABLE + "/"}).status_code == 200
    assert client.put("/api/hub/config", json={"interval_seconds": 15, "station_code": "ST-7"}).status_code == 200
    shown = sync_config(client)
    assert shown["url"] == UNREACHABLE and shown["interval_seconds"] == 15 and shown["station_code"] == "ST-7"

    # 就算有人绕过页面改了库：下次启动配置文件里的值照样生效
    terminal.db.save_setting("hub", {**hub_settings.load_config(terminal.db), "url": "http://10.0.0.9:8100"})
    app_module.apply_hub_provisioning()
    assert hub_settings.load_config(terminal.db)["url"] == UNREACHABLE


def test_explicit_off_in_the_config_file_stays_off(terminal):
    """配置文件写了地址又写了 enabled = false：以配置为准，不启用。"""
    provision(terminal, url=UNREACHABLE, enabled=False)
    shown = sync_config(admin_client())
    assert shown["enabled"] is False and shown["url"] == UNREACHABLE and shown["managed"] == ["enabled", "url"]


def test_without_a_config_file_the_page_manages_everything(terminal):
    """配置文件里没写 [hub] 段：所有项都由页面管理（默认不同步、不自动查找），页面上填的接入码、开关都能保存。"""
    provision(terminal)
    client = admin_client()
    shown = sync_config(client)
    assert shown["managed"] == [] and shown["enabled"] is False and shown["discovery"] is False
    saved = client.put(
        "/api/hub/config", json={"enabled": True, "url": UNREACHABLE, "enroll_code": "7KPT-9XRD-2MWF-QHBN"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["config"]["has_enroll_code"] is True and "7KPT" not in saved.text
    assert client.put("/api/hub/config", json={"enroll_code": None}).status_code == 200, "没传就是不动"
    assert sync_config(client)["has_enroll_code"] is True
    assert client.put("/api/hub/config", json={"enroll_code": ""}).status_code == 200, "传空字符串是清除"
    assert sync_config(client)["has_enroll_code"] is False
    assert client.put("/api/hub/config", json={"discovery_port": 0}).status_code == 422
    assert client.put("/api/hub/config", json={"enroll_code": "x" * 201}).status_code == 422


def test_startup_applies_the_config_file_before_the_sync_threads_start(terminal, monkeypatch):
    """应用的启动流程：先应用配置文件的预置，再起同步线程（线程第一次读到的就是配置文件里的值）。"""
    seen: list[dict[str, Any]] = []
    threads: list[threading.Thread] = []
    real_start = app_module.sync_manager.start

    def spying_start() -> None:
        seen.append(hub_settings.load_config(app_module.database))
        real_start()
        threads.extend(app_module.sync_manager._threads)

    monkeypatch.setattr(app_module.sync_manager, "start", spying_start)
    # 五个线程起来后只等停止信号，不去连那个连不上的地址：否则它们排队等连接锁，应用停止时等不及，漏到后面的测试里
    def idle(*_args: Any) -> None:
        app_module.sync_manager._stop.wait(10)

    for name in ("_master_loop", "_pull_loop", "_ingest_loop", "_status_loop", "_discovery_loop"):
        monkeypatch.setattr(app_module.sync_manager, name, idle)
    provision(terminal, url=UNREACHABLE, enroll_code="7KPT-9XRD-2MWF-QHBN", discovery=False)
    with TestClient(app_module.app):
        assert len(seen) == 1, "同步线程只启动了一次"
        assert seen[0]["url"] == UNREACHABLE and seen[0]["enroll_code"] == "7KPT-9XRD-2MWF-QHBN"
        assert app_module.sync_manager.status()["config"]["managed"] == ["discovery", "enabled", "enroll_code", "url"]
    assert len(threads) == 5 and not any(thread.is_alive() for thread in threads), "应用停止时五个同步线程都退出了"
