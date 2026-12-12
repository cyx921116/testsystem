"""运行中的 uvicorn server 句柄：在线更新安装时请求优雅停机用。

``main()`` 启动 uvicorn 后把 server 实例登记到这里；更新安装端点先把响应发回去，
再由一个延迟任务调 ``request_shutdown()`` 让 uvicorn 走优雅停机（老化、同步等后台
线程在 lifespan 收尾里逐个停止），进程退出后由外部更新脚本接管换目录与重启。
"""
from __future__ import annotations

import threading
from typing import Any

_lock = threading.Lock()
_server: Any = None


def set_server(server: Any) -> None:
    """登记当前 uvicorn server（``main()`` 启动时调用）。"""
    global _server
    with _lock:
        _server = server


def request_shutdown() -> bool:
    """请求优雅停机；登记过 server 返回 True，否则 False（比如测试环境没起服务）。"""
    with _lock:
        server = _server
    if server is None:
        return False
    server.should_exit = True
    return True
