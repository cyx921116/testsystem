"""容器健康检查（Dockerfile 的 HEALTHCHECK 调用）：请求本机的 /api/health，通了退出 0，否则退出 1。

端口先看环境变量 TESTSYSTEM_PORT（和程序自己用的是同一个），没有就按启动参数认角色：
带 --cloud 的是云端汇总服务（8200），否则是主数据服务端（8100）。
程序自带 HTTPS（配置文件 [server] ssl_certfile）时同一个端口说的是 TLS：按 HTTP 连不上就再按 HTTPS 试一次。
"""
from __future__ import annotations

import os
import ssl
import sys
import urllib.error
import urllib.request

from testsystem import config

_TIMEOUT_SECONDS = 2
_PATH = "/api/health"


#: 程序的三个启动入口（统一入口 testsystem，以及各自独立的 testsystem-hub / testsystem-cloud）
_ENTRY_NAMES = frozenset({"testsystem", "testsystem-hub", "testsystem-cloud"})


def _cloud_role() -> bool:
    """主程序是不是以云端角色启动的：翻一遍各进程的启动参数（它可能是 1 号进程，也可能在 init 进程下面）。"""
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/cmdline", "rb") as handle:
                arguments = handle.read().decode("utf-8", "replace").split("\0")
        except OSError:
            # 进程刚好退出了，或者没权限读
            continue
        name = os.path.basename(arguments[1]) if len(arguments) > 1 else ""
        if name in _ENTRY_NAMES:
            return name == "testsystem-cloud" or "--cloud" in arguments
    return False


def _port() -> int:
    raw = (os.environ.get(config.ENV_PORT) or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return config.CLOUD_DEFAULT_PORT if _cloud_role() else config.HUB_DEFAULT_PORT


def _probe(scheme: str, port: int) -> None:
    """请求一次健康检查；服务没应答、连不上、返回错误状态都抛异常。"""
    handlers: list[urllib.request.BaseHandler] = []
    if scheme == "https":
        # 自签证书也算健康：这里只确认服务在应答
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=context))
    # 不走 HTTP 代理：容器里如果配了代理环境变量，访问本机也不该绕出去
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)
    with opener.open(f"{scheme}://127.0.0.1:{port}{_PATH}", timeout=_TIMEOUT_SECONDS) as response:
        response.read()


def main() -> int:
    port = _port()
    for scheme in ("http", "https"):
        try:
            _probe(scheme, port)
        except urllib.error.HTTPError as exc:
            print(f"健康检查返回 HTTP {exc.code}（端口 {port}）", file=sys.stderr)
            return 1
        except (urllib.error.URLError, OSError):
            # 这个协议连不上（另一个角色占着端口，或者端口上说的是 TLS）
            continue
        return 0
    print(f"端口 {port} 上的服务没有应答健康检查", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
