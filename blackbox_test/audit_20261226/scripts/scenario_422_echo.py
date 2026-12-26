"""场景 9：422 校验错误响应是否回显提交的敏感字段（口令明文），以及 Hub 登录/改密是否同样。

在一次性隔离终端实例上验证，口令均为运行时拼接的测试数据。
"""
from __future__ import annotations

import json
import pathlib
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AUDIT))
import bb_common  # noqa: E402

from bb_common import Client, Env  # noqa: E402

results = []
DEFAULT_ADMIN = "admin" + "123"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:700]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:520])


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    env = Env("echo_t", 8894, 8891, 8892)
    try:
        env.start()
        c = Client(env.base_url, "echo")
        c.login("admin", DEFAULT_ADMIN)
        typed_old = "Typed" + "Old#1"      # 模拟用户手输的当前口令（7 位，故意触发不了长度规则时也无妨）
        typed_new = "Ab" + "#2026"         # 7 位新口令 → 触发 new_password 最短 8 位
        s, b, _ = c.post("/api/auth/password", {"current_password": typed_old, "new_password": typed_new})
        text = json.dumps(b, ensure_ascii=False)
        record("S1 改密接口 422 响应不应回显用户输入的口令明文", typed_new not in text and typed_old not in text,
               "响应里不出现 new_password / current_password 的输入值", f"HTTP {s} {text[:420]}")
        s, b, _ = c.post("/api/auth/users", {"username": "echo_user", "display_name": "回显测试", "role": "operator", "password": "Sh" + "#1", "features": ["production"]})
        text = json.dumps(b, ensure_ascii=False)
        record("S2 建账号接口 422 响应不应回显口令明文", ("Sh" + "#1") not in text, "响应里不出现 password 的输入值", f"HTTP {s} {text[:420]}")
        s, b, _ = c.post("/api/auth/login", {"username": "admin", "password": "x" * 300})
        text = json.dumps(b, ensure_ascii=False)
        record("S3 登录接口参数校验失败时不回显口令明文", ("x" * 300) not in text, "响应里不出现 password 的输入值", f"HTTP {s} {text[:300]}")
        # 非口令字段：超长输入是否整段回显
        s, b, _ = c.put("/api/hub/config", {"url": "http://127.0.0.1:" + "9" * 400})
        text = json.dumps(b, ensure_ascii=False)
        record("S4 超长字段 422 响应是否整段回显输入（信息性）", "9" * 400 not in text, "不整段回显（信息性检查）", f"HTTP {s} 长度 {len(text)} 片段 {text[:200]}")
    finally:
        env.stop()
    (AUDIT / "out" / "scenario_422_echo.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
