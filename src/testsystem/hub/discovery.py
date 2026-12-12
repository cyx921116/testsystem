"""终端自动发现服务端：在局域网里应答终端的 UDP 探测，告诉它自己的地址。

管理员在「终端管理」里打开「允许终端自动发现本服务端」后，服务端在 UDP 端口上监听（端口与网页端口同号，默认 8100）；
终端没有地址、或填的地址连不上时，在局域网里广播一个探测，服务端应答自己的网址、站点、接入方式和一个固定标识
（``hub_id``）。终端记住这个标识，以后只认这一台——服务端换了 IP 也能自己找回去，不会悄悄连到局域网里的另一台。

不做任何认证，也不加密：谁都能探测到这台服务端的地址和接入方式（接入码本身不会出现在应答里）。所以开关默认关闭，
只在可信的厂内网络里打开；广播不跨路由，换网段的终端请直接在「数据同步」页填地址，或写进配置文件。

应答里的网址必须是网页服务真的在监听的地址：网页服务监听全部网卡时按探测的来源选本机地址；只监听某个地址
（``--host 192.168.1.10``、``127.0.0.1``）时就写那个地址，别的电脑连不上的话干脆不应答——终端拿到连不上的地址
会把它当成主服务端地址存下来，卡上好几分钟。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import threading
import time
from typing import Any

from ..utils import json_dumps
from ..version import APP_VERSION
from . import enrollment
from .config import site_code
from .devices import instance_id

logger = logging.getLogger("testsystem")

#: 协议版本：探测与应答的格式改了就加一，旧终端收不到自己认得的应答就不会去连
PROTOCOL = 1
#: 终端发来的探测（UTF-8 文本，收尾的空白可有可无）
PROBE = "PILOT-HUB-DISCOVERY"
#: 应答里的 service 字段：终端只认它
SERVICE = "testsystem-hub"
#: 探测本身只有二十来个字节，超过这个长度的不是探测
MAX_PROBE_BYTES = 256
#: 一次最多读多少字节。比 MAX_PROBE_BYTES 留得多，是为了把超长的包整个读出来再丢掉：缓冲区比对方发的包短的话，
#: Windows 上 recvfrom 直接报错（WSAEMSGSIZE）而不是截断
MAX_DATAGRAM_BYTES = 4096
#: 网页服务“监听全部网卡”的几种写法
WILDCARD_HOSTS = ("", "*", "0.0.0.0", "::")


def local_address_for(peer: str) -> str:
    """从本机哪个地址能到 ``peer``：应答里写的网址要用它，终端拿到的才是同一网段里能访问到的地址。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((peer, 9))  # UDP 的 connect 不发包，只让系统选路
            return str(probe.getsockname()[0])
        except OSError:
            return socket.gethostbyname(socket.gethostname())


def is_loopback(address: str) -> bool:
    """这个地址（或主机名）是不是“只有本机”：回环地址，或 localhost。"""
    text = str(address or "").strip()
    if text.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def answer_address(peer: str, *, web_host: str = "") -> str:
    """应答里的网址写哪个地址。

    网页服务监听全部网卡（``0.0.0.0``）时按来源选本机地址：终端拿到的就是同一网段里能访问到的那个；
    只监听某个地址（``--host 192.168.1.10`` 或 ``127.0.0.1``）时就写那个地址。
    """
    host = str(web_host or "").strip()
    if host in WILDCARD_HOSTS:
        return local_address_for(peer)
    return "127.0.0.1" if host.lower() == "localhost" else host


def answer_for(
    db: Any, peer: str, *, web_port: int, tls: bool = False, web_host: str = "", advertise_url: str = ""
) -> dict[str, Any]:
    """给来源地址 ``peer`` 的终端的应答内容。``advertise_url`` 给了（配置里的 ``[hub] advertise_url``）就原样用它当网址。"""
    if advertise_url:
        address = ""
    else:
        address = answer_address(peer, web_host=web_host)
        if ":" in address:
            address = f"[{address}]"  # IPv6 字面量在网址里要加方括号
    return {
        "service": SERVICE,
        "protocol": PROTOCOL,
        "url": advertise_url or f"{'https' if tls else 'http'}://{address}:{web_port}",
        "hub_id": instance_id(db),
        "site_code": site_code(),
        "hub_version": APP_VERSION,
        "enrollment": enrollment.load_settings(db)["mode"],
    }


class DiscoveryService:
    """UDP 应答线程。按「终端自助接入」设置里的自动发现开关决定监听还是关闭，开关一改就重新来。"""

    def __init__(self, ctx: Any, *, port: int, web_port: int, tls: bool = False, web_host: str = "", advertise_url: str = ""):
        self._ctx = ctx
        # 端口为 0 表示本部署不提供自动发现（测试和特殊部署用）
        self._port = max(0, min(65535, int(port)))
        self._web_port = int(web_port)
        self._tls = bool(tls)
        self._web_host = str(web_host or "").strip()
        # 配置里写死了对外公布的网址（Docker 桥接网络里的服务端）：应答里不再按来源选地址
        self._advertise = str(advertise_url or "").strip()
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.error = ""

    @property
    def port(self) -> int:
        return self._port

    @property
    def listening(self) -> bool:
        """UDP 口是否真的在监听。"""
        return self._socket is not None

    @property
    def local_only(self) -> bool:
        """网页服务只监听本机地址：只有同一台电脑上的终端连得上，别的电脑发现了也没用。"""
        return bool(self._web_host) and is_loopback(self._web_host)

    def answers(self, peer: str) -> bool:
        """要不要答复这个来源。网页服务只监听本机时，不答复别的电脑：它们拿到地址也连不上。"""
        return not self.local_only or is_loopback(peer)

    def start(self) -> None:
        """应用启动时调用：开关开着就开始监听。"""
        self.reload()

    def stop(self) -> None:
        with self._lock:
            self._close()

    def reload(self) -> None:
        """按当前设置（重新）决定监听还是关闭；设置里的开关一改就调用。"""
        wanted = self._port > 0 and enrollment.load_settings(self._ctx.identity)["discovery"]
        with self._lock:
            if wanted and self._socket is None:
                self._open()
            elif not wanted:
                self._close()
                self.error = ""  # 开关关着的时候不提上一次没绑上的事

    def _open(self) -> None:
        """绑定 UDP 端口并起应答线程；绑不上（端口被占、系统不让）只记下原因，不影响服务端其它功能。"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(1.0)
            sock.bind(("", self._port))
            if hasattr(socket, "SIO_UDP_CONNRESET"):  # 仅 Windows：应答没送到时，别在下一次接收上报“连接被重置”
                try:
                    sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                except OSError:
                    pass
        except OSError as exc:
            sock.close()
            self.error = f"UDP {self._port} 端口监听失败（被占用，或被系统 / 杀毒软件拦了）：{exc}"
            logger.warning("终端自动发现没有启动：%s", self.error)
            return
        self.error = ""
        self._stop.clear()
        self._socket = sock
        self._thread = threading.Thread(target=self._serve, args=(sock,), name="hub-discovery", daemon=True)
        self._thread.start()
        logger.info("终端自动发现：在 UDP %s 端口应答探测（服务端地址按来源自动选择）", self._port)

    def _close(self) -> None:
        sock, self._socket, self._thread = self._socket, None, None
        self._stop.set()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _serve(self, sock: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                data, address = sock.recvfrom(MAX_DATAGRAM_BYTES)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break  # 套接字被关了（开关关掉或服务退出）
                # 单个包读不出来不算什么：对方发的包太大、上一条应答没送到（Windows 上会记到下一次接收上）。
                # 应答线程不能因此退出，否则之后谁也发现不了这台服务端
                time.sleep(0.05)
                continue
            if len(data) > MAX_PROBE_BYTES or data.decode("utf-8", errors="replace").strip() != PROBE:
                continue  # 只应答认识的探测，不对随便的包回话
            if not self.answers(address[0]):
                continue  # 网页服务只监听本机：这台电脑拿到了地址也连不上，不应答
            try:
                reply = json_dumps(
                    answer_for(
                        self._ctx.identity, address[0], web_port=self._web_port, tls=self._tls, web_host=self._web_host,
                        advertise_url=self._advertise,
                    )
                ).encode("utf-8")
                sock.sendto(reply, address)
            except OSError:
                continue  # 这一个终端没答上不影响别的
            except Exception:  # noqa: BLE001 - 应答线程不能因单次异常退出
                logger.exception("终端自动发现：组织应答失败")

    def status(self) -> dict[str, Any]:
        """给控制台看的状态：是否在监听、哪个端口、没监听上的原因、是不是只有本机终端连得上、对外公布的网址。"""
        return {
            "listening": self.listening, "port": self._port, "error": self.error if not self.listening else "",
            "local_only": self.local_only, "advertise_url": self._advertise,
        }
