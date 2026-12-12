"""终端自动查找主服务端：在局域网里广播一个 UDP 探测，等主服务端应答它的地址。

什么时候找由 ``manager.SyncManager`` 决定（没有地址，或填的地址连续 5 分钟连不上）；这里只管“怎么找”：

- 每块网卡一个套接字，绑在那块网卡的地址上发广播（绑了地址，广播才会从这块网卡发出去）；另发一份到本机回环，
  服务端和终端在同一台电脑上时也找得到；收应答时所有套接字一起等；
- 广播不跨路由，所以只在同一个网段里有效；
- 只认应答的来源地址和应答里网址的主机一致、协议版本一致的应答；
- 记住了服务端标识（``hub_id``）时只认那一台；没记住而局域网里有多台主服务端应答时不替用户挑（``ambiguous``），
  由页面提示手动填地址。

查找不做认证：第一次接入前，终端没法确认应答的是不是自己人的服务端。所以主服务端的「允许终端自动发现」默认关闭，
只在可信的厂内网络里打开。
"""
from __future__ import annotations

import ipaddress
import json
import selectors
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

#: 协议版本、探测与应答里的 service 字段：与主服务端 hub/discovery.py 一致
PROTOCOL = 1
PROBE = b"PILOT-HUB-DISCOVERY"
SERVICE = "testsystem-hub"
#: 发完探测后等应答多久（局域网里正常几十毫秒内就有）
FIND_TIMEOUT_S = 1.5
MAX_REPLY_BYTES = 4096
#: 找到主服务端后，确认它的网址连得通最多等多久
REACH_TIMEOUT_S = 1.5
#: 本机网卡地址的缓存时间：解析主机名在 DNS 不通时可能很慢，不能每 30 秒找一次就解析一次
_ADDRESSES_TTL_S = 300.0
_address_cache: tuple[float, list[str]] = (0.0, [])


@dataclass
class Found:
    """一次查找的结果。"""

    #: 选中的主服务端（找不到、或多台拿不准时是 None）
    hub: dict[str, Any] | None = None
    #: 应答的全部主服务端（按标识去重）
    candidates: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ambiguous(self) -> bool:
        """局域网里有多台主服务端应答，又不知道该连哪一台。"""
        return self.hub is None and len(self.candidates) > 1


def local_addresses() -> list[str]:
    """本机各网卡的 IPv4 地址（不含回环）；取不到时返回空列表，这时广播从默认路由的网卡发出去。"""
    global _address_cache
    cached_at, cached = _address_cache
    if cached and time.monotonic() - cached_at < _ADDRESSES_TTL_S:
        return list(cached)
    addresses: list[str] = []
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    if hostname:
        try:
            found = [str(info[4][0]) for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET, type=socket.SOCK_DGRAM)]
        except OSError:
            found = []
        try:
            found += [str(address) for address in socket.gethostbyname_ex(hostname)[2]]
        except OSError:
            pass
        for address in found:
            if _usable(address) and address not in addresses:
                addresses.append(address)
    if addresses:
        _address_cache = (time.monotonic(), list(addresses))
    return addresses


def _usable(address: str) -> bool:
    """是不是能拿来绑定、发广播的地址：IPv4、不是回环、不是未指定地址。"""
    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not parsed.is_loopback and not parsed.is_unspecified


def _parse(data: bytes, sender: str) -> dict[str, Any] | None:
    """一份数据包 → 主服务端信息；不是本系统的应答、或应答里的地址不是发应答的那台，就不认。"""
    if not data or len(data) > MAX_REPLY_BYTES:
        return None
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("service") != SERVICE or body.get("protocol") != PROTOCOL:
        return None
    url = str(body.get("url") or "")
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.hostname != sender:
        return None
    hub_id = str(body.get("hub_id") or "")
    if not hub_id:
        return None
    return {
        "url": url,
        "hub_id": hub_id,
        "address": sender,
        "site_code": str(body.get("site_code") or ""),
        "hub_version": str(body.get("hub_version") or ""),
        "enrollment": str(body.get("enrollment") or ""),
    }


def select(candidates: list[dict[str, Any]], *, hub_id: str = "") -> Found:
    """从应答里选出要连的那一台：记住了标识就只认它；没记住时只有恰好一台才用它，多台拿不准就都不选。"""
    found = Found(candidates=list(candidates))
    if hub_id:
        found.hub = next((hub for hub in candidates if hub["hub_id"] == hub_id), None)
    elif len(candidates) == 1:
        found.hub = candidates[0]
    return found


def _collect(sockets: list[socket.socket], seen: dict[str, dict[str, Any]], *, deadline: float) -> None:
    """在截止时间前把各个套接字上到的应答都收下来，按标识去重记进 ``seen``。

    所有套接字一起等。挨个读的话，第一块网卡上没有（可用的）应答时它会一直等到截止，别的网卡上早就到了的应答
    反而没人读——装了虚拟网卡（Hyper-V、WSL）的电脑上，排在前面的常常就是那种网卡。
    """
    with selectors.DefaultSelector() as selector:
        for sock in sockets:
            selector.register(sock, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            for key, _event in selector.select(remaining):
                try:
                    data, sender = key.fileobj.recvfrom(MAX_REPLY_BYTES + 1)
                except OSError:
                    continue
                hub = _parse(data, sender[0])
                if hub is not None and hub["hub_id"] not in seen:
                    seen[hub["hub_id"]] = hub


def unreachable_reason(url: str, timeout: float = REACH_TIMEOUT_S) -> str:
    """这个网址现在连不连得上：连得上返回空串，连不上返回原因。只做一次 TCP 连接，不发请求。

    找到的主服务地址连不上（服务端只监听了别的地址、防火墙拦了…）时不能把它存下来当主服务端地址：
    那样终端会抱着一个连不上的地址等 5 分钟才再找，页面上也看不出为什么。
    """
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((parsed.hostname or "", port), timeout=timeout):
            return ""
    except OSError as exc:
        return str(exc) or exc.__class__.__name__


def find(ports: Any, *, hub_id: str = "", timeout: float = FIND_TIMEOUT_S) -> Found:
    """在局域网里找主服务端（阻塞到多 ``timeout`` 秒）。

    ``ports`` 是要探测的 UDP 端口（主服务端的网页端口同号）；``hub_id`` 是记住的服务端标识，给了就只认它。
    """
    wanted = sorted({int(port) for port in ports if 1 <= int(port) <= 65535})
    if not wanted:
        return Found()
    sockets: list[socket.socket] = []
    # 一块网卡都没取到时用不绑地址的套接字：广播从默认路由的网卡发出去
    origins = local_addresses() or [""]
    try:
        for address in (*origins, "127.0.0.1"):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((address, 0))
            except OSError:
                sock.close()  # 这块网卡刚好下线了之类：跳过
                continue
            sockets.append(sock)
            targets = ("127.0.0.1",) if address == "127.0.0.1" else ("255.255.255.255",)
            for port in wanted:
                for target in targets:
                    try:
                        sock.sendto(PROBE, (target, port))
                    except OSError:
                        pass
        seen: dict[str, dict[str, Any]] = {}
        _collect(sockets, seen, deadline=time.monotonic() + max(0.1, float(timeout)))
    finally:
        for sock in sockets:
            sock.close()
    return select(list(seen.values()), hub_id=hub_id)
