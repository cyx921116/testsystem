"""全量测试的公共兜底。

执行器（app.executor）为每次运行起独立线程：某个测试提交的运行如果在线程结束前就退出
（没等到 PASS/FAIL 就断言结束），残留线程会在下一个测试里继续写库——要么写进已被 tmp_path
清理掉的库（触发 "no such table" 告警），要么写进下一个测试换上的库（污染数据）。
这里在每个测试结束后把还活着的运行线程等完，给所有测试模块统一兜底。
"""
from __future__ import annotations

import time

import pytest

import testsystem.app as app_module


@pytest.fixture(autouse=True)
def _wait_executor_threads_settle():
    yield
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and app_module.executor._run_threads:
        time.sleep(0.05)
    for thread in list(app_module.executor._run_threads.values()):
        thread.join(timeout=5)
