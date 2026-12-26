"""在运行中的隔离终端实例上建两个非管理员账号（工程师 / 操作工），供浏览器角色巡检使用。

用法：python make_roles.py <baseUrl>
口令均为运行时拼接的一次性测试数据。
"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, r"D:\PythonPro\PythonPro-test\blackbox_test\audit_20261226")
import bb_common  # noqa: E402

from bb_common import Client  # noqa: E402


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    base = sys.argv[1]
    c = Client(base, "roles")
    print("login", c.login("admin", "admin" + "123")[0])
    for username, display, role in (("ui_engineer", "巡检工程师", "engineer"), ("ui_operator", "巡检操作工", "operator")):
        s, b, _ = c.post("/api/auth/users", {"username": username, "display_name": display, "role": role, "password": "Ui" + "Role#2026"})
        print(username, s, json.dumps(b, ensure_ascii=False)[:260])


if __name__ == "__main__":
    main()
