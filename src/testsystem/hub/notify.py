"""变更通知：主数据有新版本时立刻唤醒正在长轮询的终端。

终端用 ``GET /api/v1/master/changes?since=N&wait=秒`` 等待新变更；服务端每提交一条主数据变更就调
``notify(revision)``，所有等待中的请求被唤醒后各自回库查询、立即返回。等待用 asyncio 的 Future
实现，不占用工作线程；``notify`` 通常在线程池里的同步代码中调用，所以经 ``call_soon_threadsafe``
回到事件循环再唤醒。

通知只在一个进程内有效（Hub 与云端都是单进程运行）。即使通知丢失，长轮询也会在超时后返回，
终端下一轮照常拉到变更——通知只决定“多快”，不决定“是否同步”。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

logger = logging.getLogger("testsystem")


class ChangeNotifier:
    """进程内的变更唤醒器：每个 Hub / 云端应用一个，所有站点共用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 等待者：token → (事件循环, Future)
        self._waiters: dict[int, tuple[Any, Any]] = {}
        self._sequence = 0
        #: 本进程启动以来通知过的最新 revision
        self.revision = 0

    async def wait_change(self, since: int, timeout: float) -> bool:
        """等待 revision 超过 ``since`` 的变更，最多等 ``timeout`` 秒；返回是否被唤醒（False = 超时）。"""
        if timeout <= 0:
            return False
        loop = asyncio.get_running_loop()
        future: Any = loop.create_future()
        with self._lock:
            self._sequence += 1
            token = self._sequence
            self._waiters[token] = (loop, future)
        try:
            # 登记之后再判一次：notify() 可能正好落在“路由查完库”与“这里登记”之间
            if self.revision > since:
                return True
            await asyncio.wait_for(future, timeout)
            return True
        except TimeoutError:
            return False
        finally:
            with self._lock:
                self._waiters.pop(token, None)

    def notify(self, revision: int) -> None:
        """有新的主数据变更（任何线程都可以调）：唤醒全部等待者。"""
        with self._lock:
            self.revision = max(self.revision, int(revision))
            waiters = list(self._waiters.values())
        for loop, future in waiters:

            def resolve(target: Any = future, value: int = revision) -> None:
                if not target.done():
                    target.set_result(value)

            try:
                loop.call_soon_threadsafe(resolve)
            except RuntimeError:
                # 事件循环已关闭（服务正在退出）：等待者会随请求一起结束
                pass

    def waiting(self) -> int:
        """正在等待的请求数（状态页展示用）。"""
        with self._lock:
            return len(self._waiters)
