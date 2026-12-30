"""全量测试的公共兜底。

执行器（app.executor）为每次运行起独立线程：某个测试提交的运行如果在线程结束前就退出
（没等到 PASS/FAIL 就断言结束），残留线程会在下一个测试里继续写库——要么写进已被 tmp_path
清理掉的库（触发 "no such table" 告警），要么写进下一个测试换上的库（污染数据）。
这里在每个测试结束后把还活着的运行线程等完，给所有测试模块统一兜底。

终端默认会“自动查找主服务端”：测试里每起一个终端应用就向局域网发一轮 UDP 广播，万一局域网里真有一台开着
自动发现的服务端，测试终端还会去连它。所以全量测试默认关掉自动查找（走的是正式的配置入口 TESTSYSTEM_HUB_DISCOVERY），
自动查找自己的测试单独打开。
"""
from __future__ import annotations

import time

import pytest

import testsystem.app as app_module


@pytest.fixture(scope="session", autouse=True)
def _no_lan_discovery():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("TESTSYSTEM_HUB_DISCOVERY", "false")
    yield
    monkeypatch.undo()


@pytest.fixture(autouse=True)
def _wait_executor_threads_settle(monkeypatch):
    # 显式依赖 monkeypatch，让这里先收尾，再由 pytest 恢复 executor.db 等单例。
    # 否则刚出报告的线程还在读归档设置，数据库已被换回未初始化的默认库。
    yield
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and app_module.executor._run_threads:
        time.sleep(0.05)
    for thread in list(app_module.executor._run_threads.values()):
        thread.join(timeout=5)
