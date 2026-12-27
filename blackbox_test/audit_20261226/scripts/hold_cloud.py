"""起一个隔离云端实例（8896）供 BUG-24/25 修复验收，期间用浏览器巡检 /system 与 /users。

进程保持 240 秒后自动结束；数据目录全新、自动发现关闭，不与本机真实实例往来。
"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, r"D:\PythonPro\PythonPro-test\blackbox_test\audit_20261226")
import bb_common  # noqa: E402

from bb_common import Env  # noqa: E402


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    env = Env("fix_cloud", 8896, 8996, 8997, role="cloud")
    env.start()
    print("READY", env.base_url, flush=True)
    time.sleep(240)
    env.stop()
    print("STOPPED", flush=True)


if __name__ == "__main__":
    main()
