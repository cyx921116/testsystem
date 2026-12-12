"""终端自动发现主服务端：服务端在 UDP 上应答探测，终端在局域网里找。

收发都走真实的 UDP 套接字，但只在回环地址上（127.0.0.1 + 临时端口），不往局域网发广播；
终端什么时候去找、找到之后怎么处理，用按脚本给结果的替身单独验证。
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.config as config
from hub_console_helpers import login, make_hub
from test_edge_enroll import route_to
from test_edge_hub_link import HubTransport
from testsystem.database import Database
from testsystem.hub import config as hub_config
from testsystem.hub import discovery as server_discovery
from testsystem.hub.devices import instance_id
from testsystem.hubsync import discovery, hub_settings, master
from testsystem.hubsync import manager as manager_module
from testsystem.hubsync.manager import DISCOVERY_AFTER_S, DISCOVERY_INTERVAL_S, SyncManager
from testsystem.version import APP_VERSION

SETTINGS = "/api/hub/enrollment"


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture()
def loopback_only(monkeypatch):
    """查找只走回环地址：不枚举本机网卡，也就不往局域网发广播。"""
    monkeypatch.setattr(discovery, "local_addresses", lambda: ["127.0.0.1"])
    config.reset_active_settings()
    yield
    config.reset_active_settings()


def hub_answer(url: str, hub_id: str = "hub_a", **extra: Any) -> dict[str, Any]:
    return {
        "url": url, "hub_id": hub_id, "address": "127.0.0.1", "site_code": "default",
        "hub_version": APP_VERSION, "enrollment": "off", **extra,
    }


# ---------- 服务端：应答探测 ----------


def test_the_server_answers_probes_only_while_the_switch_is_on(tmp_path, loopback_only):
    """「允许终端自动发现」关着时不应答；打开后应答自己的网址、标识、接入方式；关掉又不答了。"""
    port = free_udp_port()
    db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        state = client.get(SETTINGS).json()
        assert state["discovery"] is False and state["discovery_listening"] is False and state["discovery_port"] == port
        assert discovery.find([port], timeout=0.3).candidates == []

        state = client.put(SETTINGS, json={"discovery": True}).json()
        assert state["discovery"] is True and state["discovery_listening"] is True and state["discovery_error"] == ""
        found = discovery.find([port], timeout=0.5)
        assert found.hub == {
            "url": "http://127.0.0.1:8100", "hub_id": db.setting("hub_instance_id"), "address": "127.0.0.1",
            "site_code": "default", "hub_version": APP_VERSION, "enrollment": "off",
        }, "网址是发探测的那台终端能访问到的本机地址 + 网页端口"
        assert found.hub["hub_id"] == instance_id(db) and not found.ambiguous

        client.put(SETTINGS, json={"mode": "open"})
        assert discovery.find([port], timeout=0.5).hub["enrollment"] == "open", "应答里带接入方式"
        client.put(SETTINGS, json={"discovery": False})
        assert client.get(SETTINGS).json()["discovery_listening"] is False
        assert discovery.find([port], timeout=0.3).candidates == []
        # 开着自动发现重启：启动时就开始应答
        client.put(SETTINGS, json={"discovery": True})
    with TestClient(app):
        assert discovery.find([port], timeout=0.5).hub is not None


def test_the_answer_carries_the_port_and_scheme_the_server_is_served_with(tmp_path, loopback_only):
    """服务端不是跑在默认端口上（或配了 HTTPS）时，应答里的网址跟着启动配置走。"""
    port = free_udp_port()
    # 配了证书就是 HTTPS 部署（会话 Cookie 的 Secure 标记和这里的 TestClient 无关，关掉才能登录）
    config.set_active_settings(config.Settings(
        host="0.0.0.0", port=9443, data_dir=tmp_path, secure_cookie=False, login_hints=True, log_level="info",
        config_path=None, ssl_certfile=tmp_path / "cert.pem", ssl_keyfile=tmp_path / "key.pem",
    ))
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        client.put(SETTINGS, json={"discovery": True})
        assert discovery.find([port], timeout=0.5).hub["url"] == "https://127.0.0.1:9443"


def test_only_well_formed_probes_are_answered(tmp_path, loopback_only):
    """不是本系统的探测、超长的包都不应答；而且丢了这些包之后线程还活着，后面的探测照样应答。"""
    port = free_udp_port()
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        client.put(SETTINGS, json={"discovery": True})
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.8)
            for junk in (b"junk", b"PILOT-HUB-DISCOVERYX", b"\xff\xfe\x00", server_discovery.PROBE.encode() + b"x" * 300,
                         server_discovery.PROBE.encode() + b"x" * 5000):
                sock.sendto(junk, ("127.0.0.1", port))
            with pytest.raises(socket.timeout):
                sock.recvfrom(4096)
            sock.sendto(server_discovery.PROBE.encode() + b"\r\n", ("127.0.0.1", port))
            data, sender = sock.recvfrom(4096)
        assert sender == ("127.0.0.1", port)
        body = json.loads(data)
        assert body["service"] == server_discovery.SERVICE and body["protocol"] == server_discovery.PROTOCOL
        assert body["hub_version"] == APP_VERSION and "token" not in body and "code" not in body


def test_a_vanished_terminal_does_not_stop_the_answers(tmp_path, loopback_only):
    """终端发了探测就关掉套接字（应答没人收）：服务端不因此停止应答别的终端。"""
    port = free_udp_port()
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        client.put(SETTINGS, json={"discovery": True})
        for _ in range(3):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as gone:
                gone.sendto(server_discovery.PROBE.encode(), ("127.0.0.1", port))  # 发完就关
            time.sleep(0.15)
        assert discovery.find([port], timeout=1.5).hub is not None


@pytest.mark.skipif(sys.platform != "win32", reason="用的是 Windows 独占绑定（SO_EXCLUSIVEADDRUSE）的语义")
def test_a_port_that_cannot_be_bound_is_reported_instead_of_breaking_the_server(tmp_path, loopback_only):
    """UDP 端口被别的程序独占：自动发现起不来，但要在页面上看得出原因，服务端的其它功能照常。"""
    port = free_udp_port()
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    holder.bind(("", port))
    try:
        _db, app = make_hub(tmp_path, discovery_port=port)
        with TestClient(app) as client:
            login(client)
            state = client.put(SETTINGS, json={"discovery": True, "mode": "open"}).json()
            assert state["discovery"] is True and state["mode"] == "open"
            assert state["discovery_listening"] is False
            assert "UDP" in state["discovery_error"] and str(port) in state["discovery_error"]
            assert client.get("/api/hub/devices").status_code == 200
            assert client.put(SETTINGS, json={"discovery": False}).json()["discovery_error"] == ""
    finally:
        holder.close()


def test_discovery_port_comes_from_the_hub_config_file(tmp_path):
    """``[hub] discovery_port``：缺省与网页端口同号（终端默认就探测这个端口）；可以改；写 0 表示本部署不提供自动发现，
    写错了按缺省算。"""
    assert hub_config.discovery_port(None) == config.HUB_DEFAULT_PORT, "没登记启动配置时按默认端口"

    def settings(path: Any = None) -> config.Settings:
        return config.Settings(
            host="0.0.0.0", port=8123, data_dir=tmp_path, secure_cookie=False, login_hints=True, log_level="info",
            config_path=path,
        )

    assert hub_config.discovery_port(settings()) == 8123
    path = tmp_path / "testsystem-hub.conf"
    for text, expected in (
        ("[hub]\nsite_code = \"shanghai\"\n", 8123),
        ("[hub]\ndiscovery_port = 8300\n", 8300),
        ("[hub]\ndiscovery_port = 0\n", 0),
        ('[hub]\ndiscovery_port = "abc"\n', 8123),
        ("[hub]\ndiscovery_port = 70000\n", 8123),
        ("[hub]\ndiscovery_port = true\n", 8123),
    ):
        path.write_text(text, encoding="utf-8")
        assert hub_config.discovery_port(settings(path)) == expected, text


def test_the_advertised_address_follows_the_web_server_binding():
    """应答里的网址必须是网页服务真的在监听的地址：监听全部网卡时按来源选本机地址，只监听某个地址时就写那个地址。"""
    for wildcard in ("", "*", "0.0.0.0", "::"):
        assert server_discovery.answer_address("127.0.0.1", web_host=wildcard) == "127.0.0.1", repr(wildcard)
    assert server_discovery.answer_address("192.168.1.20", web_host="192.168.1.10") == "192.168.1.10"
    assert server_discovery.answer_address("192.168.1.20", web_host="localhost") == "127.0.0.1"
    assert server_discovery.is_loopback("127.0.0.1") and server_discovery.is_loopback("localhost")
    assert not server_discovery.is_loopback("192.168.1.10") and not server_discovery.is_loopback("0.0.0.0")


def probe(port: int, payload: bytes = server_discovery.PROBE.encode(), timeout: float = 1.0) -> dict[str, Any] | None:
    """向本机的 UDP 端口发一个探测，返回应答（JSON）；没有应答返回 None。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(payload, ("127.0.0.1", port))
        try:
            data, _sender = sock.recvfrom(4096)
        except OSError:
            return None
    return json.loads(data)


def test_a_server_bound_to_one_address_advertises_that_address(tmp_path, loopback_only):
    """网页服务用 --host 192.168.1.10 启动：不管探测从哪来，应答里都是这个地址（终端拿到别的地址也连不上）。"""
    port = free_udp_port()
    config.set_active_settings(config.Settings(
        host="192.168.1.10", port=8100, data_dir=tmp_path, secure_cookie=False, login_hints=True, log_level="info", config_path=None,
    ))
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        state = client.put(SETTINGS, json={"discovery": True}).json()
        assert state["discovery_listening"] is True and state["discovery_local_only"] is False
        assert probe(port)["url"] == "http://192.168.1.10:8100"
        assert app.state.context.discovery.answers("192.168.1.20")


def test_a_server_that_only_serves_localhost_is_not_advertised_to_other_computers(tmp_path, loopback_only):
    """网页服务只监听 127.0.0.1（不带配置文件启动时的缺省）：只答复本机的探测，不告诉别的电脑——它们拿到了也连不上。
    控制台上看得出“只有本机的终端连得上”。"""
    port = free_udp_port()
    config.set_active_settings(config.Settings(
        host="127.0.0.1", port=8100, data_dir=tmp_path, secure_cookie=False, login_hints=True, log_level="info", config_path=None,
    ))
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        state = client.put(SETTINGS, json={"discovery": True}).json()
        assert state["discovery_listening"] is True and state["discovery_local_only"] is True
        service = app.state.context.discovery
        assert service.answers("127.0.0.1") and not service.answers("192.168.1.20")
        assert service.status() == {"listening": True, "port": port, "error": "", "local_only": True, "advertise_url": ""}
        assert probe(port)["url"] == "http://127.0.0.1:8100"


def test_the_advertised_url_can_be_pinned_for_docker(tmp_path, loopback_only):
    """``[hub] advertise_url``：Docker 桥接网络里的服务端，容器里看到的是 172.17.x.x，终端访问不到——
    配置里写死对外公布的网址（宿主机的局域网地址），应答里就报它；写错了按没写处理。"""
    port = free_udp_port()
    path = tmp_path / "testsystem-hub.conf"

    def settings() -> config.Settings:
        return config.Settings(
            host="0.0.0.0", port=8100, data_dir=tmp_path, secure_cookie=False, login_hints=True, log_level="info", config_path=path,
        )

    path.write_text('[hub]\nadvertise_url = "http://192.168.1.10:8100"\n', encoding="utf-8")
    config.set_active_settings(settings())
    assert hub_config.advertise_url() == "http://192.168.1.10:8100"
    _db, app = make_hub(tmp_path, discovery_port=port)
    with TestClient(app) as client:
        login(client)
        state = client.put(SETTINGS, json={"discovery": True}).json()
        assert state["discovery_listening"] is True and state["discovery_url"] == "http://192.168.1.10:8100"
        assert probe(port)["url"] == "http://192.168.1.10:8100", "应答里报的是配置的网址，不是容器里看到的地址"
        # 终端只认“网址的主机就是发应答的那台”：真实部署里这个应答经宿主机转发、来源正是 192.168.1.10；
        # 这里是回环上发出来的，不会被错认成那一台
        assert discovery.find([port], timeout=0.3).candidates == []

    for text in ("[hub]\n", '[hub]\nadvertise_url = "192.168.1.10:8100"\n', "[hub]\nadvertise_url = 42\n",
                 '[hub]\nadvertise_url = "ftp://192.168.1.10"\n'):
        path.write_text(text, encoding="utf-8")
        assert hub_config.advertise_url() == "", text
    path.write_text('[hub]\nadvertise_url = "https://hub.example.com/"\n', encoding="utf-8")
    assert hub_config.advertise_url() == "https://hub.example.com", "收尾的斜杠去掉"


# ---------- 终端：认不认一份应答 ----------


def test_only_answers_from_the_server_itself_are_accepted():
    """应答里的网址必须是发应答的那一台的地址，协议版本要一致：别的程序冒充、发错地址的都不认。"""
    good = {"service": "testsystem-hub", "protocol": 1, "url": "http://192.168.1.20:8100", "hub_id": "hub_a",
            "site_code": "sh", "hub_version": "1.0.0", "enrollment": "code"}
    accepted = discovery._parse(json.dumps(good).encode(), "192.168.1.20")
    assert accepted == {
        "url": "http://192.168.1.20:8100", "hub_id": "hub_a", "address": "192.168.1.20", "site_code": "sh",
        "hub_version": "1.0.0", "enrollment": "code",
    }
    assert discovery._parse(json.dumps(good).encode(), "192.168.1.21") is None, "应答里的网址不是发应答的那台"
    for broken in (
        {**good, "service": "something-else"}, {**good, "protocol": 2}, {**good, "hub_id": ""},
        {**good, "url": "ftp://192.168.1.20:8100"}, {**good, "url": ""}, {**good, "url": "http://[::1]:8100"},
        {"service": "testsystem-hub", "protocol": 1}, [],
    ):
        assert discovery._parse(json.dumps(broken).encode(), "192.168.1.20") is None, broken
    assert discovery._parse(b"not json", "192.168.1.20") is None
    assert discovery._parse(b"\xff\xfe", "192.168.1.20") is None
    assert discovery._parse(b"", "192.168.1.20") is None
    assert discovery._parse(b"x" * 5000, "192.168.1.20") is None


def test_selection_prefers_the_remembered_server_and_never_guesses():
    """记住过服务端就只认它；没记住时恰好一台才连，多台拿不准就不替用户挑。"""
    first, second = hub_answer("http://192.168.1.20:8100", "hub_a"), hub_answer("http://192.168.1.21:8100", "hub_b")
    assert discovery.select([]) == discovery.Found(None, [])
    assert discovery.select([first]).hub is first and not discovery.select([first]).ambiguous
    both = discovery.select([first, second])
    assert both.hub is None and both.ambiguous and both.candidates == [first, second]
    assert discovery.select([first, second], hub_id="hub_b").hub is second
    assert discovery.select([second, first], hub_id="hub_a").hub is first
    gone = discovery.select([second], hub_id="hub_a")
    assert gone.hub is None and not gone.ambiguous, "记住的那台不在应答里：宁可连不上，也不换一台"


def test_local_addresses_are_ipv4_and_cached(monkeypatch):
    """本机网卡地址只取能拿来发广播的 IPv4（不含回环），并缓存一会儿：解析主机名在 DNS 不通时可能很慢。"""
    monkeypatch.setattr(socket, "gethostname", lambda: "factory-pc")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (None, None, None, "", ("192.168.1.20", 0)), (None, None, None, "", ("127.0.0.1", 0)),
        (None, None, None, "", ("192.168.1.20", 0)), (None, None, None, "", ("0.0.0.0", 0)),
        (None, None, None, "", ("fe80::1", 0, 0, 0)),
    ])
    monkeypatch.setattr(socket, "gethostbyname_ex", lambda *args, **kwargs: ("factory-pc", [], ["10.0.0.5"]))
    monkeypatch.setattr(discovery, "_address_cache", (0.0, []))
    calls = []

    def counting(*args: Any, **kwargs: Any):
        calls.append(1)
        raise OSError("第二次解析失败也没关系：用的是缓存")

    assert discovery.local_addresses() == ["192.168.1.20", "10.0.0.5"]
    monkeypatch.setattr(socket, "getaddrinfo", counting)
    monkeypatch.setattr(socket, "gethostbyname_ex", counting)
    assert discovery.local_addresses() == ["192.168.1.20", "10.0.0.5"] and calls == []
    monkeypatch.setattr(discovery, "_address_cache", (time.monotonic() - discovery._ADDRESSES_TTL_S - 1, ["192.168.1.20"]))
    assert discovery.local_addresses() == [], "缓存过期后重新解析；取不到就返回空列表"


def test_find_without_ports_or_answers_returns_nothing(loopback_only):
    assert discovery.find([]) == discovery.Found(None, [])
    assert discovery.find([0, 70000], timeout=0.2) == discovery.Found(None, [])
    assert discovery.find([free_udp_port()], timeout=0.3) == discovery.Found(None, [])


def test_an_answer_on_a_later_socket_is_not_starved_by_a_silent_one():
    """多块网卡：第一块上一直没有应答时，不能把等待窗口耗完，让别的网卡上到了的应答没人读。

    装了虚拟网卡（Hyper-V、WSL）的电脑上，排在前面的常常就是那块到不了主服务端的网卡。
    """
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(3)]
    responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for sock in (*sockets, responder):
            sock.bind(("127.0.0.1", 0))
        # 第一块网卡一直没人应答，第二块 0.2 秒后收到应答，第三块始终没人应答；窗口 1.5 秒
        answered = sockets[1]
        reply = json.dumps({
            "service": discovery.SERVICE, "protocol": 1, "url": "http://127.0.0.1:8100", "hub_id": "hub_a",
        }).encode("utf-8")
        seen: dict[str, dict[str, Any]] = {}
        threading.Timer(0.2, responder.sendto, args=(reply, answered.getsockname())).start()
        worker = threading.Thread(target=discovery._collect, args=(sockets, seen), kwargs={"deadline": time.monotonic() + 1.5})
        worker.start()
        time.sleep(0.7)
        # 窗口还剩一大半：应答到了就该已经在手里了（挨个读的话，这时还卡在第一块没应答的网卡上）
        assert [hub["url"] for hub in dict(seen).values()] == ["http://127.0.0.1:8100"], "排在没应答的网卡后面的应答也收到了"
        worker.join(5)
        assert not worker.is_alive(), "窗口过了就收工"
    finally:
        for sock in (*sockets, responder):
            sock.close()


def test_unreachable_reason_says_why():
    """网址连得上返回空串，连不上返回原因（给状态页看）。"""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    spare = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        spare.bind(("127.0.0.1", 0))
        closed_port = spare.getsockname()[1]
    finally:
        spare.close()
    try:
        assert discovery.unreachable_reason(f"http://127.0.0.1:{server.getsockname()[1]}") == ""
        reason = discovery.unreachable_reason(f"http://127.0.0.1:{closed_port}", timeout=3.0)
        assert reason, "没人监听的端口：要有原因"
    finally:
        server.close()


def test_a_found_address_that_cannot_be_reached_is_not_kept(seeker, monkeypatch):
    """找到了主服务端却连不上（服务端只监听了别的地址、防火墙拦了…）：不把这个地址存下来——不然要抱着它等 5 分钟才再找；
    页面上说明原因，照常每 30 秒再找一次。"""
    monkeypatch.setattr(discovery, "unreachable_reason", lambda url: "由于目标计算机积极拒绝，无法连接。")
    seeker.script.result = discovery.Found(hub_answer("http://192.168.1.20:8100"))
    assert seeker.manager.discover_once(now=1000.0) is None
    assert hub_settings.load_config(seeker.edge)["url"] == "", "连不上的地址不能存下来"
    assert not master.get_state(seeker.edge, "discovered_at") and not seeker.manager._wake.is_set()
    error = seeker.manager.status()["last_error"]
    assert "找到了主服务端（http://192.168.1.20:8100）" in error and "积极拒绝" in error and "防火墙" in error
    assert seeker.manager.status()["discovering"] is True
    assert seeker.manager.discover_once(now=1000.0 + DISCOVERY_INTERVAL_S) is None and len(seeker.calls) == 2, "照常再找"


# ---------- 终端：什么时候去找、找到之后 ----------


@pytest.fixture()
def seeker(tmp_path, monkeypatch):
    """一个启用了自动查找的终端；“在局域网里找”换成按脚本给结果的替身，记下每次调用的参数。"""
    edge = Database(tmp_path / "edge.db")
    edge.initialize()
    hub_settings.save_config(edge, {"enabled": True, "url": "", "token": "", "station_code": "ST-A", "discovery": True})
    calls: list[tuple[tuple[int, ...], str]] = []
    script: SimpleNamespace = SimpleNamespace(result=discovery.Found())

    def fake_find(ports: Any, *, hub_id: str = "") -> discovery.Found:
        calls.append((tuple(ports), hub_id))
        return script.result

    monkeypatch.setattr(manager_module.discovery, "find", fake_find)
    # 找到的地址按“连得上”算（这些地址是编的，真去连只会超时）；连不上的情况单独测
    monkeypatch.setattr(discovery, "unreachable_reason", lambda url: "")
    return SimpleNamespace(edge=edge, manager=SyncManager(edge), calls=calls, script=script)


def test_a_terminal_without_an_address_searches_and_fills_it_in(seeker):
    """没有地址：启动后就开始找；找到后把地址填进配置、唤醒同步线程，然后就不再找了。"""
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    assert manager.status()["discovering"] is True
    seeker.script.result = discovery.Found(hub_answer("http://192.168.1.20:8100"))
    assert manager.discover_once(now=1000.0) == hub_answer("http://192.168.1.20:8100")
    assert calls == [((8100,), "")], "探测配置里的查找端口；还没记住服务端"
    current = hub_settings.load_config(edge)
    assert current["url"] == "http://192.168.1.20:8100" and current["token"] == "" and current["enabled"] is True
    assert master.get_state(edge, "discovered_at") and manager._wake.is_set(), "叫醒同步线程，马上用新地址去连"
    assert manager.status()["discovering"] is False, "地址有了：要等它连不上 5 分钟才会再找"
    manager._wake.clear()
    assert manager.discover_once(now=1000.0 + DISCOVERY_INTERVAL_S) is None and not manager._wake.is_set()
    assert len(calls) == 1


def test_searching_runs_every_thirty_seconds(seeker):
    """没找到就每 30 秒再找一次，不到点不找。"""
    manager, calls = seeker.manager, seeker.calls
    assert manager.discover_once(now=1000.0) is None and len(calls) == 1
    assert manager.discover_once(now=1000.0 + DISCOVERY_INTERVAL_S - 1) is None and len(calls) == 1
    assert manager.discover_once(now=1000.0 + DISCOVERY_INTERVAL_S) is None and len(calls) == 2
    assert manager.discover_once(now=1000.0 + 2 * DISCOVERY_INTERVAL_S) is None and len(calls) == 3


def test_other_ports_are_probed_too(seeker):
    """配置里的查找端口也用来探测（服务端的网页端口不是默认值时，把查找端口配成一样的）。"""
    hub_settings.save_config(seeker.edge, {"discovery_port": 8200})
    seeker.manager.discover_once(now=1000.0)
    assert seeker.calls == [((8200,), "")]


def test_searching_waits_five_minutes_after_the_address_stops_answering(seeker):
    """填了地址：要连续 5 分钟连不上才开始找；找的时候同时探测默认端口和那个地址的端口。"""
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    now = time.monotonic()
    hub_settings.save_config(edge, {"url": "http://192.168.1.20:8200"})
    assert manager.status()["discovering"] is False
    assert manager.discover_once(now=now) is None and calls == [], "地址能用（或还没发现连不上）：不找"

    manager._unreachable_since = now - DISCOVERY_AFTER_S + 30
    assert manager.status()["discovering"] is False
    assert manager.discover_once(now=now) is None and calls == []
    manager._unreachable_since = now - DISCOVERY_AFTER_S - 1
    assert manager.status()["discovering"] is True
    assert manager.discover_once(now=now) is None, "没找到"
    assert calls == [((8100, 8200), "")], "默认的查找端口 + 现在填的地址的端口"


def test_searching_leaves_an_address_pinned_by_the_config_file_alone(seeker):
    """地址是配置文件里写死的：管理员指定了连哪一台，连不上也不替他改（页面上会看到连不上的原因）。"""
    now = time.monotonic()
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    hub_settings.save_config(edge, {"url": "http://192.168.1.20:8100"}, respect_managed=False)
    edge.save_setting(hub_settings.MANAGED_KEY, ["enabled", "url"])
    manager._unreachable_since = now - DISCOVERY_AFTER_S - 1
    seeker.script.result = discovery.Found(hub_answer("http://192.168.1.99:8100"))
    assert manager.status()["discovering"] is False and manager.discover_once(now=now) is None and calls == []
    assert hub_settings.load_config(edge)["url"] == "http://192.168.1.20:8100"


def test_searching_can_be_switched_off(seeker):
    """没启用同步、或关了「自动查找主服务端」：不找。"""
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    hub_settings.save_config(edge, {"discovery": False})
    assert manager.status()["discovering"] is False and manager.discover_once(now=1000.0) is None
    hub_settings.save_config(edge, {"discovery": True, "enabled": False})
    assert manager.status()["discovering"] is False and manager.discover_once(now=1000.0) is None
    assert calls == []


def test_the_remembered_server_is_the_only_one_accepted(seeker):
    """接入成功后记住了服务端：以后找的时候带着它的标识，只认那一台（服务端换了 IP 也能找回去）。"""
    now = time.monotonic()
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    master.set_state(edge, "hub_id", "hub_a")
    seeker.script.result = discovery.Found(hub_answer("http://192.168.1.30:8100", "hub_a"))
    hub_settings.save_config(edge, {"url": "http://192.168.1.20:8100"})
    manager._unreachable_since = now - DISCOVERY_AFTER_S - 1
    manager._auth_retry_after = time.monotonic() + 50
    found = manager.discover_once(now=now)
    assert found["url"] == "http://192.168.1.30:8100" and calls == [((8100,), "hub_a")]
    current = hub_settings.load_config(edge)
    assert current["url"] == "http://192.168.1.30:8100" and current["token"] == "", "只换地址，别的配置不动"
    assert manager._unreachable_since == 0.0 and manager._auth_retry_after == 0.0 and manager._wake.is_set()


def test_two_servers_are_not_chosen_arbitrarily(seeker):
    """局域网里有多台主服务端应答、又不知道该连哪台：不替用户挑，在状态页上提示手动填地址。"""
    manager, calls, edge = seeker.manager, seeker.calls, seeker.edge
    seeker.script.result = discovery.Found(None, [hub_answer("http://192.168.1.20:8100", "hub_a"),
                                                  hub_answer("http://192.168.1.21:8100", "hub_b", site_code="shenzhen")])
    assert manager.discover_once(now=1000.0) is None
    error = manager.status()["last_error"]
    assert "找到多台主服务端" in error and "http://192.168.1.20:8100" in error
    assert "http://192.168.1.21:8100" in error and "shenzhen" in error and "自动查找主服务端" in error
    assert hub_settings.load_config(edge)["url"] == "" and not manager._wake.is_set()
    assert calls == [((8100,), "")]


def test_a_zero_config_terminal_finds_and_joins_an_open_server(tmp_path, loopback_only, monkeypatch):
    """什么都不配的终端：服务端开着「开放接入 + 自动发现」，终端找到它、填上地址、自己登记接上。"""
    port = free_udp_port()
    _hub_db, hub_app = make_hub(tmp_path / "hub", discovery_port=port)
    hub = TestClient(hub_app)
    route_to(monkeypatch, HubTransport(hub))
    edge = Database(tmp_path / "edge.db")
    edge.initialize()
    hub_settings.save_config(edge, {"enabled": True, "url": "", "token": "", "station_code": "ST-A", "discovery": True,
                                    "discovery_port": port})
    manager = SyncManager(edge)
    # 测试里没有真的在 8100 上监听的网页服务：找到的地址按“连得上”算
    monkeypatch.setattr(discovery, "unreachable_reason", lambda url: "")
    with TestClient(hub_app):
        login(hub)
        hub.put(SETTINGS, json={"mode": "open", "discovery": True})
        assert manager.status()["discovering"] is True and manager._prepare() is None
        found = manager.discover_once()
        assert found["url"] == "http://127.0.0.1:8100" and found["enrollment"] == "open"
        assert hub_settings.load_config(edge)["url"] == "http://127.0.0.1:8100"
        client = manager._prepare()
        assert client is not None and client.pull_changes(0)["latest"] >= 0, "填上地址后自己登记并接上"
        assert [row["station_code"] for row in hub.get("/api/hub/devices").json()] == ["ST-A"]
        status = manager.status()
        assert status["hub_id"] == found["hub_id"] and status["config"]["has_token"] is True
        assert status["discovering"] is False


def test_a_server_with_enrollment_closed_is_still_found(tmp_path, loopback_only, monkeypatch):
    """服务端关着自助接入：终端照样找得到它（地址填上），但接不进去，页面上看到服务端给的原因。"""
    port = free_udp_port()
    _hub_db, hub_app = make_hub(tmp_path / "hub", discovery_port=port)
    hub = TestClient(hub_app)
    route_to(monkeypatch, HubTransport(hub))
    edge = Database(tmp_path / "edge.db")
    edge.initialize()
    hub_settings.save_config(edge, {"enabled": True, "url": "", "token": "", "station_code": "ST-A", "discovery": True,
                                    "discovery_port": port})
    manager = SyncManager(edge)
    monkeypatch.setattr(discovery, "unreachable_reason", lambda url: "")  # 同上：没有真的网页服务在监听
    with TestClient(hub_app):
        login(hub)
        hub.put(SETTINGS, json={"discovery": True})
        found = manager.discover_once()
        assert found["enrollment"] == "off" and hub_settings.load_config(edge)["url"] == "http://127.0.0.1:8100"
        with pytest.raises(manager_module.HubResponseError) as refused:
            manager._prepare()
        assert refused.value.status == 403 and "没有开放终端自助接入" in str(refused.value)
