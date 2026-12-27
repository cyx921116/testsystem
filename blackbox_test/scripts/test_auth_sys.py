"""黑盒测试驱动：认证 / 账号权限 / 系统设置 / 操作日志 / 备份 / 维护 / 看板（重点边界值）。

纯 Python 直接运行（禁止 pytest）：
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_auth_sys.py

只通过 HTTP 接口 + 模拟数据驱动被测系统；不修改任何项目源码。
结果写入 blackbox_test/results/cases_auth_sys.jsonl（重跑前自动清理旧结果，同一 id 只保留最后一次）。
"""
from __future__ import annotations

import io
import json
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))

from bb_common import Client, Env, Recorder, record_crash, unique_sn  # noqa: E402

MODULE = "auth_sys"

# 本模块接口范围（对照 routes_main.json，全部必须至少命中一次）
SCOPE = {
    "POST /api/auth/login", "POST /api/auth/logout", "GET /api/auth/login-hints", "GET /api/auth/me",
    "POST /api/auth/password", "GET /api/auth/users", "POST /api/auth/users",
    "PUT /api/auth/users/{username}/features", "PUT /api/auth/users/{username}/enabled",
    "PUT /api/auth/users/{username}/password", "DELETE /api/auth/users/{username}",
    "GET /api/auth/features", "GET /api/settings", "PUT /api/settings", "GET /api/audit-logs",
    "GET /api/backup", "POST /api/backup", "DELETE /api/backup/{name}", "GET /api/backup/{name}/download",
    "POST /api/maintenance/purge", "GET /api/health", "GET /api/dashboard",
}

DEFAULT_SETTINGS = {
    "station_id": "STATION-01", "operator": "OP-001",
    "sn_pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$",
    "auto_upload": False, "max_retests": 3, "max_parallel_tests": 8, "auto_start": False,
    "flash_job_parallel": 4, "flash_stall_timeout_s": 180, "aging_keep_days": 30,
    "auto_backup": True, "backup_interval_hours": 24, "backup_keep": 7, "audit_keep_days": 365,
}

ALL_FEATURES = ["production", "scripts", "protocols", "manual", "firmware", "flash", "mes", "reports", "aging", "sync"]

BUG_SETTINGS_WHITESPACE = {
    "summary": "PUT /api/settings 纯空白字符串（如 station_id=\"   \"）绕过非空校验，strip 后以空串落库，"
               "导致终端工位/默认操作员被清空、SN 正则被清空后所有扫码预检 422（生产阻断）",
    "root_cause": "SettingsPayload 的 min_length=1 校验发生在 strip 之前；save_settings 落库时对字符串做 "
                  "value.strip() 却没有像 create_user 校验 display_name 那样在 strip 后复查非空，"
                  "纯空白输入通过 Pydantic 校验后被存成空字符串",
    "location": "src/testsystem/app.py:2302-2303（save_settings 落库循环）；src/testsystem/app.py:354-356（SettingsPayload）",
    "reproduce": "admin 登录后 PUT /api/settings {\"station_id\": \"   \"} → 200；GET /api/settings 的 station_id 为 \"\"。"
                 "同理 sn_pattern=\"  \" 落库为 \"\"，随后 POST /api/test-runs/scan 任意合法 SN 均 422「SN 格式不符合规则」",
    "severity": "一般",
    "suggestion": "save_settings 在 strip 后对 station_id/operator/sn_pattern 复查非空（空则抛 422），"
                  "或在 SettingsPayload 用带 strip 的校验器（如 AfterValidator + min_length）统一拦截纯空白输入",
}


def detail_text(body) -> str:
    """把响应体里的错误信息提取成可读文本（兼容 detail 为字符串 / Pydantic 数组）。"""
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list):
            return "; ".join(str(item.get("msg", item)) for item in detail if isinstance(item, dict)) or json.dumps(detail, ensure_ascii=False)
        if detail is not None:
            return json.dumps(detail, ensure_ascii=False)
        return json.dumps(body, ensure_ascii=False)
    return str(body)


def new_client(env: Env) -> Client:
    return Client(env.base_url, MODULE)


def login(env: Env, username: str, password: str) -> Client:
    client = new_client(env)
    status, body = client.login(username, password)
    if status != 200:
        raise RuntimeError(f"登录失败 {username}: {status} {detail_text(body)}")
    return client


def session_token(client: Client) -> str:
    for handler in client._opener.handlers:
        jar = getattr(handler, "cookiejar", None)
        if jar is not None:
            for cookie in jar:
                if cookie.name == "pilot_session":
                    return cookie.value
    return ""


def header_value(headers: dict, name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def err_case(rec: Recorder, cid: str, title: str, resp, code: int, substr: str | None = None,
             boundary: bool = False, bug: dict | None = None, severity: str = "") -> bool:
    status, body, _ = resp
    msg = detail_text(body)
    ok = status == code and (substr is None or substr in msg)
    return rec.check(cid, title, ok,
                     f"HTTP {code}" + (f"，错误信息含「{substr}」" if substr else ""),
                     f"HTTP {status}，body={msg[:160]}", boundary=boundary, bug=bug, severity=severity)


def ok_case(rec: Recorder, cid: str, title: str, resp, code: int = 200, boundary: bool = False) -> tuple:
    status, body, headers = resp
    rec.check(cid, title, status == code, f"HTTP {code}", f"HTTP {status}，body={detail_text(body)[:160]}",
              boundary=boundary)
    return body


def run_test(admin: Client, script_id: int, sn: str) -> dict:
    """扫码预检 + 开始测试 + 轮询到结束（模拟数据，内置仿真器协议，无需硬件）。"""
    status, body, _ = admin.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id})
    if status != 200:
        raise RuntimeError(f"扫码预检失败: {status} {detail_text(body)}")
    status, run, _ = admin.post("/api/test-runs", {"sn": sn, "script_id": script_id})
    if status != 201:
        raise RuntimeError(f"开始测试失败: {status} {detail_text(run)}")
    return admin.wait_run(run["id"], timeout=60)


FAILING_FLOW = {
    "schema_version": 1, "name": "黑盒-必失败流程", "product_model": "DEMO-100", "variables": {},
    "steps": [{
        "id": "identity", "name": "身份核对", "protocol": "simulator", "timeout_ms": 3000, "retries": 0,
        "on_fail": "stop",
        "actions": [
            {"type": "request", "data": "WHO", "save_as": "who"},
            {"type": "assert", "actual": "${who}", "operator": "equals", "expected": "B"},
        ],
    }],
}


def main() -> int:
    # 重跑前清理旧结果：同一 id 只保留最后一次
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        path = BB_DIR / "results" / name
        if path.exists():
            path.unlink()

    rec = Recorder(MODULE)
    env = Env(MODULE, 8821, 8731, 8741)
    # 隔离环境数据目录清空，保证每次运行都是全新空库（目录在本模块 blackbox_test/envs 下）
    if env.data_dir.exists():
        shutil.rmtree(env.data_dir, ignore_errors=True)
    try:
        env.start()
        run_cases(rec, env)
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash(MODULE, exc)
    finally:
        env.stop()
    summarize(rec)
    return 0


def run_cases(rec: Recorder, env: Env) -> None:
    # ---------------- 1. 登录 / 基础 ----------------
    status, body, _ = new_client(env).get("/api/health")
    need = {"status", "service", "version", "time", "station", "master_revision"}
    rec.check("AUTH-001", "health 免登录且字段齐全",
              status == 200 and isinstance(body, dict) and need <= set(body) and body.get("status") == "ok"
              and body.get("service") == "testsystem",
              "200，含 status/service/version/time/station/master_revision", f"{status} {body}")

    status, body, _ = new_client(env).get("/api/auth/login-hints")
    accounts = (body or {}).get("accounts") if isinstance(body, dict) else None
    # v0.13.1 起 login_hints 缺省关闭（不再向未登录浏览器下发初始账号明文，见 CHANGELOG）；
    # 开关只在启动配置：TESTSYSTEM_LOGIN_HINTS 环境变量 / 配置文件 [security] login_hints（config.login_hints_enabled），
    # 没有运行时设置接口，所以这里用带 extra 环境变量的重启打开开关（此时还没有任何登录会话，重启不影响别的用例）。
    rec.check("AUTH-002", "login-hints 默认关闭：quick_fill=false、accounts 为空",
              status == 200 and body.get("quick_fill") is False and accounts == [],
              "200，quick_fill=false、accounts=[]（config.login_hints_enabled 缺省 false；CHANGELOG v0.13.1）",
              f"{status} {body}")

    # 带环境变量重启打开开关：数据目录与虚拟设备/MES 不动，DB 与账号保留（Env.restart 自带旧日志改名重试）
    if not env.restart(extra={"TESTSYSTEM_LOGIN_HINTS": "true"}):
        raise RuntimeError("auth_sys 服务重启失败，见 results/server_auth_sys.log / .prev.log")
    status, body, _ = new_client(env).get("/api/auth/login-hints")
    accounts = {item["username"]: item for item in (body or {}).get("accounts", [])} if isinstance(body, dict) else {}
    rec.check("AUTH-002b", "TESTSYSTEM_LOGIN_HINTS=true 重启后提示 admin/operator（仍在用初始密码）",
              status == 200 and body.get("quick_fill") is True
              and set(accounts) == {"admin", "operator"}
              and accounts.get("admin", {}).get("password") == "admin123"
              and accounts.get("operator", {}).get("password") == "operator123",
              "重启后 200，quick_fill=true，accounts 含 admin(admin123)/operator(operator123)", f"{status} {body}")

    anon = new_client(env)
    probes = [anon.get("/api/auth/me"), anon.get("/api/settings"), anon.get("/api/dashboard"),
              anon.get("/api/audit-logs"), anon.get("/api/backup"), anon.post("/api/backup"),
              anon.post("/api/maintenance/purge"), anon.get("/api/auth/users")]
    rec.check("AUTH-003", "未登录访问受保护接口一律 401",
              all(p[0] == 401 for p in probes), "全部 401「登录已失效，请重新登录」",
              f"状态码={[p[0] for p in probes]}")

    admin = new_client(env)
    status, body, headers = admin.post("/api/auth/login", {"username": "admin", "password": "admin123"})
    cookie = header_value(headers, "Set-Cookie")
    user = (body or {}).get("user", {}) if isinstance(body, dict) else {}
    rec.check("AUTH-004", "admin 正确密码登录：200 + Cookie(HttpOnly/Strict) + default_password 提醒",
              status == 200 and user.get("role") == "admin" and user.get("default_password") is True
              and set(user.get("features", [])) == set(ALL_FEATURES)
              and "pilot_session=" in cookie and "HttpOnly" in cookie and "strict" in cookie.lower(),
              "200，role=admin，features=全部，default_password=true，Cookie HttpOnly+SameSite=strict",
              f"{status} user={user} cookie={cookie[:120]}")

    status, body, _ = admin.get("/api/auth/me")
    rec.check("AUTH-005", "me 返回当前登录用户", status == 200 and body.get("user", {}).get("username") == "admin",
              "200，user.username=admin", f"{status} {body}")

    err_case(rec, "AUTH-006", "错误密码登录 401 且提示明确",
             new_client(env).post("/api/auth/login", {"username": "admin", "password": "wrong-pass"}),
             401, "用户名或密码错误")
    err_case(rec, "AUTH-007", "不存在用户登录 401（与密码错误同提示，不泄露账号是否存在）",
             new_client(env).post("/api/auth/login", {"username": "ghost-user", "password": "whatever1"}),
             401, "用户名或密码错误")
    err_case(rec, "AUTH-008", "登录密码 1 位（LoginPayload min_length=1 下边界）→ 认证失败 401",
             new_client(env).post("/api/auth/login", {"username": "admin", "password": "x"}),
             401, "用户名或密码错误", boundary=True)
    err_case(rec, "AUTH-009", "登录密码 128 位（max_length=128 上边界，错误口令）→ 401 而非 422",
             new_client(env).post("/api/auth/login", {"username": "admin", "password": "x" * 128}),
             401, "用户名或密码错误", boundary=True)
    err_case(rec, "AUTH-010", "登录密码 129 位（超上边界）→ 422",
             new_client(env).post("/api/auth/login", {"username": "admin", "password": "x" * 129}),
             422, None, boundary=True)
    err_case(rec, "AUTH-011", "登录密码空串（低于下边界）→ 422",
             new_client(env).post("/api/auth/login", {"username": "admin", "password": ""}),
             422, None, boundary=True)
    err_case(rec, "AUTH-012", "登录用户名空串 → 422",
             new_client(env).post("/api/auth/login", {"username": "", "password": "admin123"}),
             422, None, boundary=True)
    err_case(rec, "AUTH-013", "登录用户名 64 位（max_length=64 上边界，不存在）→ 401 而非 422",
             new_client(env).post("/api/auth/login", {"username": "u" * 64, "password": "admin123"}),
             401, "用户名或密码错误", boundary=True)
    err_case(rec, "AUTH-014", "登录用户名 65 位（超上边界）→ 422",
             new_client(env).post("/api/auth/login", {"username": "u" * 65, "password": "admin123"}),
             422, None, boundary=True)
    status, body, _ = new_client(env).post("/api/auth/login", {"username": "  admin  ", "password": "admin123"})
    rec.check("AUTH-015", "用户名前后空格被 strip 后仍可登录",
              status == 200 and body.get("user", {}).get("username") == "admin",
              "200，username=admin（服务端 strip）", f"{status} {detail_text(body)[:120]}", boundary=True)

    token = session_token(admin)
    bad = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    status, body, _ = new_client(env).get("/api/auth/me", headers={"Cookie": f"pilot_session={bad}"})
    rec.check("AUTH-016", "篡改签名后的 Cookie 访问 me → 401", status == 401, "401", f"{status} {body}")

    op_client = login(env, "operator", "operator123")
    status, body, _ = op_client.post("/api/auth/logout")
    status2, body2, _ = op_client.get("/api/auth/me")
    rec.check("AUTH-017", "登出后会话 Cookie 被清除，me 返回 401",
              status == 200 and status2 == 401 and session_token(op_client) == "",
              "logout 200，随后 me 401，Cookie 已清除", f"logout={status} me={status2}")

    probe = new_client(env)
    codes = [probe.post("/api/auth/login", {"username": "throttle-probe", "password": f"bad{i}"} )[0] for i in range(9)]
    rec.check("AUTH-018", "终端侧未启用登录节流：同一用户名连续 9 次失败仍 401（不出现 429 封禁）",
              all(c == 401 for c in codes),
              "终端 login_guard 未配置（LoginThrottle 仅 Hub/云端启用），9 次均 401",
              f"状态码={codes}", boundary=True)

    operator = login(env, "operator", "operator123")
    status, body, _ = operator.get("/api/auth/me")
    feats = body.get("user", {}).get("features", [])
    rec.check("AUTH-019", "operator 登录：角色与默认功能正确",
              status == 200 and body["user"]["role"] == "operator"
              and set(feats) == {"production", "reports", "aging"},
              "200，role=operator，默认功能 production/reports/aging", f"{status} {body}")

    # ---------------- 2. 看板（空库 → 造数据） ----------------
    status, body, _ = admin.get("/api/dashboard")
    need = {"total", "passed", "failed", "today", "today_passed", "today_failed", "today_yield", "yield",
            "active_run_id", "recent_reports", "fail_ranking", "fail_ranking_days"}
    rec.check("AUTH-020", "空库看板结构正确：全 0、today_yield=null、列表为空",
              status == 200 and need <= set(body) and body["total"] == 0 and body["yield"] == 0
              and body["today_yield"] is None and body["recent_reports"] == [] and body["fail_ranking"] == []
              and body["active_run_id"] is None,
              "200，字段齐全，total=0/yield=0/today_yield=null/recent=[]/fail_ranking=[]", f"{status} {body}")

    scripts = admin.get("/api/scripts")[1]
    demo_id = next(item["id"] for item in scripts if item["name"] == "通用电子产品出厂测试")
    status, fail_script, _ = admin.post("/api/scripts", {"definition": FAILING_FLOW})
    if status != 201:
        raise RuntimeError(f"创建必失败流程失败: {status} {fail_script}")
    for _ in range(2):
        state = run_test(admin, demo_id, unique_sn("BB-PASS"))
        if state.get("status") != "PASS":
            raise RuntimeError(f"演示流程未 PASS: {state.get('status')}")
    state = run_test(admin, fail_script["id"], unique_sn("BB-FAIL"))
    if state.get("status") != "FAIL":
        raise RuntimeError(f"必失败流程未 FAIL: {state.get('status')}")

    status, body, _ = admin.get("/api/dashboard")
    ranking = {item["name"]: item for item in body.get("fail_ranking", [])}
    rec.check("AUTH-021", "有数据看板：2 PASS + 1 FAIL 统计、良率、最近报告与失败排行正确",
              status == 200 and body["total"] == 3 and body["passed"] == 2 and body["failed"] == 1
              and body["today"] == 3 and body["today_yield"] == 66.7 and body["yield"] == 66.67
              and len(body["recent_reports"]) == 3 and ranking.get("身份核对", {}).get("count") == 1,
              "total=3/passed=2/failed=1/today_yield=66.7/yield=66.67/recent=3/失败排行含 身份核对×1",
              f"{status} {json.dumps(body, ensure_ascii=False)[:300]}")

    # ---------------- 3. 权限矩阵（先建账号） ----------------
    status, eng1, _ = admin.post("/api/auth/users", {"username": "eng1", "display_name": "工艺工程师",
                                                     "role": "engineer", "password": "engineer123"})
    rec.check("AUTH-022", "创建 engineer 账号：201，默认功能 9 项（不含 mes）",
              status == 201 and eng1.get("role") == "engineer"
              and set(eng1.get("features", [])) == set(ALL_FEATURES) - {"mes"},
              "201，role=engineer，默认 9 项功能", f"{status} {eng1}")
    status, op2, _ = admin.post("/api/auth/users", {"username": "op2", "display_name": "产线操作工",
                                                    "role": "operator", "password": "op2pass123"})
    rec.check("AUTH-023", "创建 operator 账号：201，默认功能 3 项",
              status == 201 and op2.get("role") == "operator"
              and set(op2.get("features", [])) == {"production", "reports", "aging"},
              "201，role=operator，默认 production/reports/aging", f"{status} {op2}")
    status, admin2, _ = admin.post("/api/auth/users", {"username": "admin2", "display_name": "备用管理员",
                                                       "role": "admin", "password": "admin2pass",
                                                       "features": ["production"]})
    rec.check("AUTH-024", "创建 admin 账号：201，features 恒为全部（忽略传入分配）",
              status == 201 and admin2.get("role") == "admin" and set(admin2.get("features", [])) == set(ALL_FEATURES),
              "201，admin 功能=全部 10 项", f"{status} {admin2}")

    eng1_client = login(env, "eng1", "engineer123")
    op2_client = login(env, "op2", "op2pass123")

    err_case(rec, "AUTH-025", "operator 调 GET /api/auth/users（管理员专属）→ 403",
             op2_client.get("/api/auth/users"), 403, "没有该功能的访问权限")
    err_case(rec, "AUTH-026", "operator 调 POST /api/auth/users → 403",
             op2_client.post("/api/auth/users", {"username": "hack1", "display_name": "x", "role": "admin",
                                                 "password": "hackpass1"}), 403)
    err_case(rec, "AUTH-027", "operator 调 PUT /api/settings → 403",
             op2_client.put("/api/settings", {"station_id": "HACK"}), 403)
    err_case(rec, "AUTH-028", "operator 调 GET /api/audit-logs → 403",
             op2_client.get("/api/audit-logs"), 403)
    probes = [op2_client.get("/api/backup"), op2_client.post("/api/backup"),
              op2_client.delete("/api/backup/testsystem-20260101-000000.zip")]
    rec.check("AUTH-029", "operator 调备份 GET/POST/DELETE → 全部 403",
              all(p[0] == 403 for p in probes), "全部 403", f"状态码={[p[0] for p in probes]}")
    err_case(rec, "AUTH-030", "operator 调 POST /api/maintenance/purge → 403",
             op2_client.post("/api/maintenance/purge"), 403)
    probes = [eng1_client.post("/api/auth/users", {"username": "hack2", "display_name": "x", "role": "operator",
                                                   "password": "hackpass1"}),
              eng1_client.put("/api/auth/users/op2/password", {"password": "hackpass1"}),
              eng1_client.delete("/api/auth/users/op2"),
              eng1_client.get("/api/auth/features"),
              eng1_client.put("/api/auth/users/op2/features", {"features": ALL_FEATURES})]
    rec.check("AUTH-031", "engineer 调账号管理写接口与功能目录 → 全部 403",
              all(p[0] == 403 for p in probes), "全部 403（账号管理仅管理员）", f"状态码={[p[0] for p in probes]}")
    probes = [op2_client.get("/api/settings"), op2_client.get("/api/dashboard"),
              op2_client.get("/api/reports"), op2_client.get("/api/scripts"), op2_client.get("/api/mes/products")]
    rec.check("AUTH-032", "operator 只读接口（settings/dashboard/reports/scripts/主数据）→ 全部 200",
              all(p[0] == 200 for p in probes), "全部 200（登录即可/默认功能覆盖）", f"状态码={[p[0] for p in probes]}")
    probes = [eng1_client.get("/api/scripts"), op2_client.post("/api/scripts", {"definition": FAILING_FLOW})]
    rec.check("AUTH-033", "engineer 读流程 200；operator 无 scripts 功能写流程 403",
              probes[0][0] == 200 and probes[1][0] == 403, "GET 200 / POST 403", f"状态码={[p[0] for p in probes]}")
    status, body, _ = admin.get("/api/audit-logs?action=" + quote("越权"))
    items = body.get("items", []) if isinstance(body, dict) else []
    rec.check("AUTH-034", "越权尝试被记入操作日志（越权访问（已拒绝））",
              status == 200 and len(items) > 0 and all("越权" in item["action"] for item in items)
              and any(item["username"] == "op2" for item in items),
              "200，存在 op2 的越权拒绝记录", f"{status} 共{len(items)}条")

    # ---------------- 4. 账号管理边界 ----------------
    status, body, _ = admin.get("/api/auth/users")
    names = {item["username"] for item in body} if isinstance(body, list) else set()
    sample = next((item for item in body if item["username"] == "admin"), {}) if isinstance(body, list) else {}
    need = {"username", "display_name", "role", "features", "enabled", "deletable", "created_at", "updated_at"}
    rec.check("AUTH-035", "GET users：账号齐全、字段完整、不含口令哈希/盐等敏感字段",
              status == 200 and {"admin", "operator", "eng1", "op2", "admin2"} <= names
              and need <= set(sample) and not ({"password_hash", "password_salt", "session_version"} & set(sample)),
              "200，含全部账号，用户对象字段齐全且无敏感字段", f"{status} names={sorted(names)}")
    status, body, _ = admin.get("/api/auth/features")
    keys = [item["key"] for item in body.get("features", [])] if isinstance(body, dict) else []
    rec.check("AUTH-036", "GET features：功能目录 10 项 + 角色默认功能",
              status == 200 and set(keys) == set(ALL_FEATURES)
              and set(body.get("role_defaults", {}).get("operator", [])) == {"production", "reports", "aging"},
              "200，10 个功能键，operator 默认 3 项", f"{status} keys={keys}")

    err_case(rec, "AUTH-037", "创建重名账号 → 409",
             admin.post("/api/auth/users", {"username": "eng1", "display_name": "重名", "role": "operator",
                                            "password": "duppass1"}), 409, "用户名已存在")
    err_case(rec, "AUTH-038", "用户名 1 字符（低于 2~32 下边界）→ 422",
             admin.post("/api/auth/users", {"username": "a", "display_name": "x", "role": "operator",
                                            "password": "apass123"}), 422, None, boundary=True)
    status, body, _ = admin.post("/api/auth/users", {"username": "ab", "display_name": "两位用户名",
                                                     "role": "operator", "password": "abpass123"})
    rec.check("AUTH-039", "用户名 2 字符（下边界）→ 201", status == 201 and body.get("username") == "ab",
              "201 创建成功", f"{status} {detail_text(body)[:120]}", boundary=True)
    name32 = "u" + "a" * 31
    status, body, _ = admin.post("/api/auth/users", {"username": name32, "display_name": "32位用户名",
                                                     "role": "operator", "password": "u32pass123"})
    rec.check("AUTH-040", "用户名 32 字符（上边界）→ 201", status == 201 and body.get("username") == name32,
              "201 创建成功", f"{status} {detail_text(body)[:120]}", boundary=True)
    err_case(rec, "AUTH-041", "用户名 33 字符（超上边界）→ 422",
             admin.post("/api/auth/users", {"username": "u" * 33, "display_name": "x", "role": "operator",
                                            "password": "u33pass123"}), 422, None, boundary=True)
    err_case(rec, "AUTH-042", "用户名含非法字符（空格/感叹号）→ 422 且提示格式规则",
             admin.post("/api/auth/users", {"username": "bad name!", "display_name": "x", "role": "operator",
                                            "password": "badpass123"}), 422, "用户名需以字母开头")
    err_case(rec, "AUTH-043", "用户名数字开头 → 422",
             admin.post("/api/auth/users", {"username": "1abc", "display_name": "x", "role": "operator",
                                            "password": "abc12345"}), 422, "用户名需以字母开头")
    err_case(rec, "AUTH-044", "用户名空串 → 422",
             admin.post("/api/auth/users", {"username": "", "display_name": "x", "role": "operator",
                                            "password": "abc12345"}), 422, None, boundary=True)
    err_case(rec, "AUTH-045", "创建密码 7 位（低于 8~128 下边界）→ 422",
             admin.post("/api/auth/users", {"username": "pw7user", "display_name": "x", "role": "operator",
                                            "password": "x" * 7}), 422, None, boundary=True)
    status, body, _ = admin.post("/api/auth/users", {"username": "pw8user", "display_name": "8位密码",
                                                     "role": "operator", "password": "x" * 8})
    rec.check("AUTH-046", "创建密码 8 位（下边界）→ 201", status == 201, "201 创建成功",
              f"{status} {detail_text(body)[:120]}", boundary=True)
    status, body, _ = admin.post("/api/auth/users", {"username": "pw128user", "display_name": "128位密码",
                                                     "role": "operator", "password": "x" * 128})
    rec.check("AUTH-047", "创建密码 128 位（上边界）→ 201", status == 201, "201 创建成功",
              f"{status} {detail_text(body)[:120]}", boundary=True)
    err_case(rec, "AUTH-048", "创建密码 129 位（超上边界）→ 422",
             admin.post("/api/auth/users", {"username": "pw129user", "display_name": "x", "role": "operator",
                                            "password": "x" * 129}), 422, None, boundary=True)
    err_case(rec, "AUTH-049", "display_name 空串 → 422",
             admin.post("/api/auth/users", {"username": "dn0user", "display_name": "", "role": "operator",
                                            "password": "dn0pass123"}), 422, None, boundary=True)
    status, body, _ = admin.post("/api/auth/users", {"username": "dn64user", "display_name": "名" * 64,
                                                     "role": "operator", "password": "dn64pass12"})
    rec.check("AUTH-050", "display_name 64 字符（上边界）→ 201", status == 201, "201 创建成功",
              f"{status} {detail_text(body)[:120]}", boundary=True)
    err_case(rec, "AUTH-051", "display_name 65 字符（超上边界）→ 422",
             admin.post("/api/auth/users", {"username": "dn65user", "display_name": "名" * 65, "role": "operator",
                                            "password": "dn65pass12"}), 422, None, boundary=True)
    err_case(rec, "AUTH-052", "display_name 纯空白（strip 后为空）→ 422 且提示明确",
             admin.post("/api/auth/users", {"username": "dnwsuser", "display_name": "   ", "role": "operator",
                                            "password": "dnwspass12"}), 422, "显示名称不能为空", boundary=True)
    err_case(rec, "AUTH-053", "非法角色 → 422",
             admin.post("/api/auth/users", {"username": "roleuser", "display_name": "x", "role": "superuser",
                                            "password": "rolepass12"}), 422, "角色仅支持")

    # features 覆盖
    status, body, _ = admin.put("/api/auth/users/op2/features", {"features": []})
    rec.check("AUTH-054", "features 空列表整体覆盖：生效功能为空（不再回退角色默认）",
              status == 200 and body.get("features") == [], "200，features=[]", f"{status} {body}", boundary=True)
    err_case(rec, "AUTH-055", "空功能 operator 访问 reports 只读接口 → 403（默认功能已被覆盖）",
             op2_client.get("/api/reports"), 403)
    status, body, _ = admin.put("/api/auth/users/op2/features", {"features": list(reversed(ALL_FEATURES))})
    rec.check("AUTH-056", "features 全量 10 项：200 且按目录顺序去重返回",
              status == 200 and body.get("features") == ALL_FEATURES,
              "200，features=目录顺序 10 项", f"{status} {body}")
    status, body, _ = admin.put("/api/auth/users/op2/features", {"features": ["production"] * 32})
    rec.check("AUTH-057", "features 32 项（max_length=32 上边界，重复键）→ 200 去重",
              status == 200 and body.get("features") == ["production"],
              "200，去重后=[production]", f"{status} {body}", boundary=True)
    err_case(rec, "AUTH-058", "features 33 项（超上边界）→ 422",
             admin.put("/api/auth/users/op2/features", {"features": ["production"] * 33}), 422, None, boundary=True)
    err_case(rec, "AUTH-059", "features 非法键 → 422「未知功能」",
             admin.put("/api/auth/users/op2/features", {"features": ["production", "not-exist"]}), 422, "未知功能")
    err_case(rec, "AUTH-060", "给 admin 分配功能 → 422（管理员恒全量）",
             admin.put("/api/auth/users/admin2/features", {"features": ["production"]}), 422, "管理员拥有全部功能")
    err_case(rec, "AUTH-061", "给不存在用户分配功能 → 404",
             admin.put("/api/auth/users/ghost-user/features", {"features": ["production"]}), 404, "用户不存在")
    admin.put("/api/auth/users/op2/features", {"features": ["production", "reports", "aging"]})

    # 启用 / 停用
    status, body, _ = admin.put("/api/auth/users/op2/enabled", {"enabled": False})
    s_me = op2_client.get("/api/auth/me")[0]
    s_login = new_client(env).post("/api/auth/login", {"username": "op2", "password": "op2pass123"})[0]
    rec.check("AUTH-062", "停用 op2：旧会话立即 401，重新登录 401",
              status == 200 and body.get("enabled") is False and s_me == 401 and s_login == 401,
              "200 enabled=false；旧 Cookie me=401；再登录 401", f"PUT={status} me={s_me} login={s_login}")
    status, body, _ = admin.put("/api/auth/users/op2/enabled", {"enabled": True})
    s_login, _ = new_client(env).login("op2", "op2pass123")
    rec.check("AUTH-063", "重新启用 op2 后可正常登录", status == 200 and body.get("enabled") is True and s_login == 200,
              "200 enabled=true；登录 200", f"PUT={status} login={s_login}")
    err_case(rec, "AUTH-064", "停用当前登录账号（admin 停自己）→ 422",
             admin.put("/api/auth/users/admin/enabled", {"enabled": False}), 422, "不能停用当前登录账号")
    # “至少保留一个可用管理员”护栏（auth.py:367-372）防的是并发互停竞态：单会话 API 下
    # 当前登录者必为启用管理员，停用自己先被上一条拦截，故这里验证另一管理员的停用/恢复链路。
    admin2_client = login(env, "admin2", "admin2pass")
    status, body, _ = admin2_client.put("/api/auth/users/admin/enabled", {"enabled": False})
    s_admin = admin.get("/api/auth/me")[0]
    status2, body2, _ = admin2_client.put("/api/auth/users/admin/enabled", {"enabled": True})
    admin = login(env, "admin", "admin123")  # 停用/恢复递增会话版本，admin 需重新登录
    rec.check("AUTH-065", "另一管理员停用 admin：其会话立即 401；恢复后可重新登录（始终保留可用管理员）",
              status == 200 and body.get("enabled") is False and s_admin == 401
              and status2 == 200 and body2.get("enabled") is True,
              "停用 200 + admin 旧会话 401；恢复 200 + 重新登录成功",
              f"停用={status} me={s_admin} 恢复={status2}")
    err_case(rec, "AUTH-066", "启用/停用不存在用户 → 404",
             admin.put("/api/auth/users/ghost-user/enabled", {"enabled": False}), 404, "用户不存在")

    # 重置密码
    status, body, _ = admin.put("/api/auth/users/eng1/password", {"password": "Reset-pass1"})
    s_me = eng1_client.get("/api/auth/me")[0]
    s_new, _ = new_client(env).login("eng1", "Reset-pass1")
    s_old = new_client(env).post("/api/auth/login", {"username": "eng1", "password": "engineer123"})[0]
    rec.check("AUTH-067", "管理员重置 eng1 密码：旧会话立即 401，新密码可登录、旧密码 401",
              status == 200 and s_me == 401 and s_new == 200 and s_old == 401,
              "200；旧 Cookie 401；新密码 200；旧密码 401", f"PUT={status} me={s_me} new={s_new} old={s_old}")
    err_case(rec, "AUTH-068", "重置密码 7 位（下边界外）→ 422",
             admin.put("/api/auth/users/eng1/password", {"password": "x" * 7}), 422, None, boundary=True)
    err_case(rec, "AUTH-069", "重置密码 129 位（上边界外）→ 422",
             admin.put("/api/auth/users/eng1/password", {"password": "x" * 129}), 422, None, boundary=True)
    err_case(rec, "AUTH-070", "重置不存在用户密码 → 404",
             admin.put("/api/auth/users/ghost-user/password", {"password": "ghostpass1"}), 404, "用户不存在")

    # 删除账号
    ab_client = login(env, "ab", "abpass123")
    ab_token = session_token(ab_client)
    err_case(rec, "AUTH-071", "删除启用中的账号 → 422「请先停用」",
             admin.delete("/api/auth/users/ab"), 422, "启用中的账号不能删除")
    admin.put("/api/auth/users/ab/enabled", {"enabled": False})
    status, body, _ = admin.delete("/api/auth/users/ab")
    listed = {item["username"] for item in admin.get("/api/auth/users")[1]}
    rec.check("AUTH-072", "删除已停用的非内置账号 → 200 且列表不再出现",
              status == 200 and "ab" not in listed, "200，ab 从列表消失", f"{status} {body}")
    admin.put("/api/auth/users/operator/enabled", {"enabled": False})
    err_case(rec, "AUTH-073", "删除内置默认账号 operator（已停用）→ 422「只能停用」",
             admin.delete("/api/auth/users/operator"), 422, "内置默认账号不能删除")
    admin.put("/api/auth/users/operator/enabled", {"enabled": True})
    err_case(rec, "AUTH-074", "删除不存在账号 → 404",
             admin.delete("/api/auth/users/ghost-user"), 404, "用户不存在")
    status, body, _ = admin.post("/api/auth/users", {"username": "ab", "display_name": "重建同名账号",
                                                     "role": "operator", "password": "abnewpass1"})
    s_old = new_client(env).get("/api/auth/me", headers={"Cookie": f"pilot_session={ab_token}"})[0]
    rec.check("AUTH-075", "同名账号重建后，被删账号的旧 Cookie 不会复活（会话版本号续增）",
              status == 201 and s_old == 401, "201 重建；旧 Cookie me=401", f"POST={status} me={s_old}")

    # ---------------- 5. 修改自己的密码 ----------------
    eng1_client = login(env, "eng1", "Reset-pass1")
    eng1_other = login(env, "eng1", "Reset-pass1")
    err_case(rec, "AUTH-076", "改密：current_password 错误 → 422「当前密码不正确」",
             eng1_client.post("/api/auth/password", {"current_password": "wrong-now", "new_password": "Newpass123"}),
             422, "当前密码不正确")
    err_case(rec, "AUTH-077", "改密：new_password 7 位（下边界外）→ 422",
             eng1_client.post("/api/auth/password", {"current_password": "Reset-pass1", "new_password": "x" * 7}),
             422, None, boundary=True)
    err_case(rec, "AUTH-078", "改密：new_password 129 位（上边界外）→ 422",
             eng1_client.post("/api/auth/password", {"current_password": "Reset-pass1", "new_password": "x" * 129}),
             422, None, boundary=True)
    err_case(rec, "AUTH-079", "改密：current_password 空串 → 422",
             eng1_client.post("/api/auth/password", {"current_password": "", "new_password": "Newpass123"}),
             422, None, boundary=True)
    status, body, _ = eng1_client.post("/api/auth/password", {"current_password": "Reset-pass1", "new_password": "x" * 8})
    s_me = eng1_client.get("/api/auth/me")[0]
    rec.check("AUTH-080", "改密 new_password 8 位（下边界）成功，当前会话重新签发仍有效",
              status == 200 and s_me == 200, "200 密码已更新；当前会话 me=200", f"POST={status} me={s_me}", boundary=True)
    s_other = eng1_other.get("/api/auth/me")[0]
    rec.check("AUTH-081", "改密后其他会话立即失效（另一客户端旧 Cookie 401）", s_other == 401,
              "其他会话 me=401", f"me={s_other}")
    admin_new_pwd = "Adm1n!" + "x" * 122  # 128 位
    status, body, _ = eng1_client.post("/api/auth/password", {"current_password": "x" * 8, "new_password": "y" * 128})
    s_old = new_client(env).post("/api/auth/login", {"username": "eng1", "password": "x" * 8})[0]
    s_new, _ = new_client(env).login("eng1", "y" * 128)
    rec.check("AUTH-082", "改密 new_password 128 位（上边界）成功；旧密码 401、新密码 200",
              status == 200 and s_old == 401 and s_new == 200,
              "200；旧密码登录 401；新密码登录 200", f"POST={status} old={s_old} new={s_new}", boundary=True)

    admin_other = login(env, "admin", "admin123")
    status, body, _ = admin.post("/api/auth/password", {"current_password": "admin123", "new_password": admin_new_pwd})
    s_me = admin.get("/api/auth/me")[0]
    s_other = admin_other.get("/api/auth/me")[0]
    s_old = new_client(env).post("/api/auth/login", {"username": "admin", "password": "admin123"})[0]
    rec.check("AUTH-083", "admin 改密（128 位）：当前会话仍有效、其他会话失效、旧密码不可登录",
              status == 200 and s_me == 200 and s_other == 401 and s_old == 401,
              "200；当前 me=200；其他会话 401；旧密码 401", f"POST={status} me={s_me} other={s_other} old={s_old}",
              boundary=True)
    status, body, _ = new_client(env).get("/api/auth/login-hints")
    names = {item["username"] for item in body.get("accounts", [])} if isinstance(body, dict) else set()
    # 开关已在 AUTH-002b 通过 TESTSYSTEM_LOGIN_HINTS=true 重启打开；改密作废提示缓存（auth._update_password），
    # admin 改密后不再满足「仍是初始密码」，从提示中消失，operator 未改密仍在。
    rec.check("AUTH-084", "admin 改密后 login-hints 中 admin 消失，operator（未改密）仍在",
              status == 200 and isinstance(body, dict) and body.get("quick_fill") is True
              and "admin" not in names and names == {"operator"},
              "200，quick_fill=true，accounts 只含 operator", f"{status} {body}")

    # ---------------- 6. 系统设置 ----------------
    status, body, _ = admin.get("/api/settings")
    rec.check("AUTH-085", "GET settings 默认值与 DEFAULT_SETTINGS 一致（14 个字段）",
              status == 200 and all(body.get(key) == value for key, value in DEFAULT_SETTINGS.items()),
              "200，14 个字段默认值一致", f"{status} {json.dumps(body, ensure_ascii=False)[:300]}")
    status, body, _ = admin.put("/api/settings", {"station_id": "ST-A1", "auto_start": True, "max_retests": 5})
    got = admin.get("/api/settings")[1]
    rec.check("AUTH-086", "PUT 合法修改（station_id/扫码即测/复测上限）后 GET 一致",
              status == 200 and got.get("station_id") == "ST-A1" and got.get("auto_start") is True
              and got.get("max_retests") == 5,
              "200，GET 与修改值一致", f"PUT={status} GET={ {k: got.get(k) for k in ('station_id', 'auto_start', 'max_retests')} }")

    def range_case(cid, title, field, lo, hi):
        ok_resp = [admin.put("/api/settings", {field: lo}), admin.put("/api/settings", {field: hi})]
        bad_resp = [admin.put("/api/settings", {field: lo - 1}), admin.put("/api/settings", {field: hi + 1})]
        ok = all(r[0] == 200 for r in ok_resp) and all(r[0] == 422 for r in bad_resp)
        rec.check(cid, title, ok, f"{lo}/{hi} → 200；{lo - 1}/{hi + 1} → 422",
                  f"边界内={[r[0] for r in ok_resp]} 边界外={[r[0] for r in bad_resp]}", boundary=True)

    range_case("AUTH-087", "max_retests 边界 0/20 合法，-1/21 拒绝", "max_retests", 0, 20)
    range_case("AUTH-088", "max_parallel_tests 边界 1/32 合法，0/33 拒绝", "max_parallel_tests", 1, 32)
    range_case("AUTH-089", "backup_interval_hours 边界 1/720 合法，0/721 拒绝", "backup_interval_hours", 1, 720)
    range_case("AUTH-090", "backup_keep 边界 1/100 合法，0/101 拒绝", "backup_keep", 1, 100)
    range_case("AUTH-091", "aging_keep_days 边界 0/3650 合法，-1/3651 拒绝", "aging_keep_days", 0, 3650)
    range_case("AUTH-092", "audit_keep_days 边界 0/3650 合法，-1/3651 拒绝", "audit_keep_days", 0, 3650)
    range_case("AUTH-093", "flash_stall_timeout_s 边界 30/3600 合法，29/3601 拒绝", "flash_stall_timeout_s", 30, 3600)
    range_case("AUTH-094", "flash_job_parallel 边界 1/16 合法，0/17 拒绝", "flash_job_parallel", 1, 16)

    err_case(rec, "AUTH-095", "station_id 空串 → 422", admin.put("/api/settings", {"station_id": ""}), 422, None, boundary=True)
    status, body, _ = admin.put("/api/settings", {"station_id": "S" * 64})
    rec.check("AUTH-096", "station_id 64 字符（上边界）→ 200", status == 200 and body.get("station_id") == "S" * 64,
              "200 保存成功", f"{status} {detail_text(body)[:120]}", boundary=True)
    err_case(rec, "AUTH-097", "station_id 65 字符（超上边界）→ 422",
             admin.put("/api/settings", {"station_id": "S" * 65}), 422, None, boundary=True)

    # 纯空白绕过非空校验（预期缺陷探测）
    status, body, _ = admin.put("/api/settings", {"station_id": "   "})
    got = admin.get("/api/settings")[1]
    passed = status == 422 or (status == 200 and got.get("station_id") != "")
    rec.check("AUTH-098", "station_id 纯空白应被拒绝（非空约束不应被 strip 绕过）",
              passed, "422 明确错误（或至少不落库为空串）",
              f"PUT={status}，GET station_id={got.get('station_id')!r}", boundary=True,
              bug=None if passed else BUG_SETTINGS_WHITESPACE, severity="" if passed else "一般")
    admin.put("/api/settings", {"station_id": "STATION-01"})

    status, body, _ = admin.put("/api/settings", {"sn_pattern": "  "})
    got = admin.get("/api/settings")[1]
    impact = ""
    if status == 200 and got.get("sn_pattern") == "":
        s_scan, b_scan, _ = admin.post("/api/test-runs/scan", {"sn": unique_sn("BB-WS"), "script_id": demo_id})
        impact = f"；随后扫码预检 {s_scan}「{detail_text(b_scan)[:60]}」（生产被阻断）"
    passed = status == 422 or (status == 200 and got.get("sn_pattern") != "")
    rec.check("AUTH-099", "sn_pattern 纯空白应被拒绝（清空后所有 SN 都无法通过预检）",
              passed, "422 明确错误（或至少不落库为空串）",
              f"PUT={status}，GET sn_pattern={got.get('sn_pattern')!r}{impact}", boundary=True,
              bug=None if passed else BUG_SETTINGS_WHITESPACE, severity="" if passed else "一般")
    admin.put("/api/settings", {"sn_pattern": DEFAULT_SETTINGS["sn_pattern"]})

    err_case(rec, "AUTH-100", "sn_pattern 非法正则 → 422「SN 正则表达式无效」",
             admin.put("/api/settings", {"sn_pattern": "["}), 422, "SN 正则表达式无效")
    err_case(rec, "AUTH-101", "sn_pattern 灾难性回溯写法 (a+)+$ → 422 风险提示",
             admin.put("/api/settings", {"sn_pattern": "(a+)+$"}), 422, "SN 规则里")
    status, body, _ = admin.put("/api/settings", {"sn_pattern": "^BB-[0-9]{8}-[A-F0-9]{8}$"})
    got = admin.get("/api/settings")[1]
    rec.check("AUTH-102", "sn_pattern 合法修改后 GET 一致",
              status == 200 and got.get("sn_pattern") == "^BB-[0-9]{8}-[A-F0-9]{8}$",
              "200，GET 与修改值一致", f"{status} sn_pattern={got.get('sn_pattern')}")
    admin.put("/api/settings", {"sn_pattern": DEFAULT_SETTINGS["sn_pattern"]})

    probes = [admin.put("/api/settings", {"max_retests": "abc"}),
              admin.put("/api/settings", {"auto_upload": "maybe"}),
              admin.put("/api/settings", {"station_id": 123}),
              admin.put("/api/settings", {"max_retests": 2.5})]
    rec.check("AUTH-103", "错误类型（字符串数字/非布尔/整数工位/浮点上限）→ 全部 422",
              all(p[0] == 422 for p in probes), "全部 422", f"状态码={[p[0] for p in probes]}", boundary=True)
    before = admin.get("/api/settings")[1]
    admin.put("/api/settings", {"operator": "OP-777"})
    after = admin.get("/api/settings")[1]
    diff = {k for k in after if after[k] != before.get(k)}
    rec.check("AUTH-104", "部分更新：只改传了的字段，其余保持原值",
              diff == {"operator"} and after["operator"] == "OP-777",
              "仅 operator 变化", f"变化字段={sorted(diff)}")
    admin.put("/api/settings", {"station_id": "STATION-01", "operator": "OP-001", "auto_start": False,
                                "max_retests": 3, "max_parallel_tests": 8, "flash_job_parallel": 4,
                                "flash_stall_timeout_s": 180})

    # ---------------- 7. 备份 ----------------
    status, body, _ = admin.post("/api/backup")
    manual_name = body.get("name", "") if isinstance(body, dict) else ""
    rec.check("AUTH-105", "POST backup：201，文件名合规、size>0、auto=false、db_bytes>0",
              status == 201 and re.fullmatch(r"testsystem-\d{8}-\d{6}(-\d+)?\.zip", manual_name)
              and body.get("size", 0) > 0 and body.get("auto") is False and body.get("db_bytes", 0) > 0,
              "201，name 合规/size>0/auto=false/db_bytes>0", f"{status} {body}")
    status, body, _ = admin.get("/api/backup")
    names = {item["name"]: item for item in body} if isinstance(body, list) else {}
    rec.check("AUTH-106", "GET backup 列表：手动备份可见，且含启动时的自动备份（auto=true）",
              status == 200 and manual_name in names and any(item.get("auto") for item in names.values()),
              "200，含手动备份与 auto=true 的自动备份", f"{status} names={list(names)}")
    # 下载是二进制 zip：先经 Client 记一次接口命中，再用底层请求取原始字节校验内容
    status, _, _ = admin.request("GET", f"/api/backup/{manual_name}/download")
    req = urllib.request.Request(env.base_url + f"/api/backup/{manual_name}/download",
                                 headers={"Cookie": f"pilot_session={session_token(admin)}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        blob = resp.read()
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            zip_names = archive.namelist()
    except zipfile.BadZipFile:
        zip_names = []
    rec.check("AUTH-107", "下载备份：zip 合法（PK 头），含 testsystem.db 与 manifest.json",
              status == 200 and blob[:2] == b"PK" and "testsystem.db" in zip_names and "manifest.json" in zip_names,
              "200，PK 头，zip 内含数据库与清单", f"{status} 头={blob[:4]!r} 条目={zip_names[:6]}")
    status, body, _ = admin.delete(f"/api/backup/{manual_name}")
    listed = {item["name"] for item in admin.get("/api/backup")[1]}
    rec.check("AUTH-108", "DELETE 备份：200 且列表不再出现",
              status == 200 and manual_name not in listed, "200，列表已移除", f"{status} {body}")
    err_case(rec, "AUTH-109", "删除不存在的备份（名字合规）→ 404",
             admin.delete("/api/backup/testsystem-19990101-000000.zip"), 404, "备份文件不存在")
    # 路径穿越两种形态：正斜杠（%2F 解码后路由层直接 404 拒绝）；反斜杠（%5C 进入处理函数，
    # 由 NAME_PATTERN 校验拒绝）。两者都必须 404，且数据库文件不被删除。
    slash = admin.delete("/api/backup/..%2F..%2Ftestsystem.db")
    backslash = admin.delete("/api/backup/..%5C..%5Ctestsystem.db")
    db_alive = (env.data_dir / "testsystem.db").exists()
    rec.check("AUTH-110", "删除名字路径穿越（../ 与 ..\\）→ 均拒绝 404，数据库文件不受影响",
              slash[0] == 404 and backslash[0] == 404 and "备份文件名不合法" in detail_text(backslash[1]) and db_alive,
              "两种穿越均 404（反斜杠形态提示「备份文件名不合法」），数据库仍在",
              f"../={slash[0]} ..\\={backslash[0]}「{detail_text(backslash[1])[:60]}」db存在={db_alive}", boundary=True)
    err_case(rec, "AUTH-111", "下载不存在的备份 → 404",
             admin.get("/api/backup/testsystem-19990101-000000.zip/download"), 404, "备份文件不存在")
    err_case(rec, "AUTH-112", "下载名字不合规（evil.zip）→ 404",
             admin.get("/api/backup/evil.zip/download"), 404, "备份文件名不合法", boundary=True)
    made = [admin.post("/api/backup")[1].get("name") for _ in range(3)]
    rec.check("AUTH-113", "连续快速创建 3 份备份：文件名唯一（同秒自动加序号）",
              len(set(made)) == 3 and all(re.fullmatch(r"testsystem-\d{8}-\d{6}(-\d+)?\.zip", n or "") for n in made),
              "3 个互不相同的合规文件名", f"names={made}", boundary=True)

    # ---------------- 8. 维护 purge ----------------
    admin.put("/api/settings", {"audit_keep_days": 0, "aging_keep_days": 0, "auto_backup": False})
    status, body, _ = admin.post("/api/maintenance/purge")
    need = {"cycles", "logs", "scans", "backup", "errors"}
    rec.check("AUTH-114", "purge 返回结构齐全且 errors 为空；保留天数=0 时不清理（logs=0/cycles=0）",
              status == 200 and need <= set(body) and body["errors"] == [] and body["logs"] == 0
              and body["cycles"] == 0 and body["backup"] is None,
              "200，{cycles,logs,scans,backup,errors}，0 天=不清理，auto_backup=false 不备份",
              f"{status} {body}", boundary=True)
    # 删掉全部自动备份后开启自动备份：purge 应立即补一份（距上次自动备份已无记录）
    for item in admin.get("/api/backup")[1]:
        if item.get("auto"):
            admin.delete(f"/api/backup/{item['name']}")
    admin.put("/api/settings", {"auto_backup": True, "backup_interval_hours": 1})
    status, body, _ = admin.post("/api/maintenance/purge")
    rec.check("AUTH-115", "auto_backup=true 且无自动备份时 purge 触发自动备份（auto=true）",
              status == 200 and isinstance(body.get("backup"), dict) and body["backup"].get("auto") is True,
              "200，backup 为新建的自动备份对象", f"{status} backup={body.get('backup')}")
    status, body, _ = admin.get("/api/audit-logs?action=" + quote("手动清理过期记录"))
    items = body.get("items", []) if isinstance(body, dict) else []
    rec.check("AUTH-116", "purge 操作被记入审计（手动清理过期记录，username=admin）",
              status == 200 and len(items) >= 2 and all(item["username"] == "admin" and item["success"] for item in items),
              "200，≥2 条 admin 的成功清理记录", f"{status} 共{len(items)}条")
    admin.put("/api/settings", {"audit_keep_days": 365, "aging_keep_days": 30, "backup_interval_hours": 24})

    # ---------------- 9. 操作日志 ----------------
    status, body, _ = admin.get("/api/audit-logs?action=" + quote("登录") + "&limit=500")
    items = body.get("items", []) if isinstance(body, dict) else []
    has_success = any(item["action"] == "登录" and item["success"] for item in items)
    has_fail = any(item["action"] == "登录失败" and not item["success"] and item["status_code"] == 401 for item in items)
    no_pwd = all("password" not in json.dumps(item.get("detail", {})).lower() for item in items)
    rec.check("AUTH-117", "登录成功/失败均有审计记录（含状态码与成功标志，不记密码）",
              status == 200 and has_success and has_fail and no_pwd,
              "200，含 登录(success) 与 登录失败(401)，detail 无密码", f"{status} 共{len(items)}条 success={has_success} fail={has_fail}")
    status, body, _ = admin.get("/api/audit-logs?limit=500")
    actions = {item["action"] for item in body.get("items", [])} if isinstance(body, dict) else set()
    need_actions = {"修改密码", "创建备份", "删除备份", "创建账号", "重置密码", "启用/停用账号", "保存系统设置", "分配功能权限"}
    rec.check("AUTH-118", "改密/备份/账号/设置等操作均有审计记录",
              status == 200 and need_actions <= actions,
              f"200，操作名覆盖 {sorted(need_actions)}", f"{status} 缺失={sorted(need_actions - actions)}")
    status, body, _ = admin.get("/api/audit-logs?username=eng1&limit=500")
    items = body.get("items", []) if isinstance(body, dict) else []
    rec.check("AUTH-119", "按用户筛选：结果全部为 eng1",
              status == 200 and len(items) > 0 and all(item["username"] == "eng1" for item in items),
              "200，items 全为 eng1 且非空", f"{status} 共{len(items)}条")
    status, body, _ = admin.get("/api/audit-logs?action=" + quote("创建账号"))
    items = body.get("items", []) if isinstance(body, dict) else []
    rec.check("AUTH-120", "按操作名筛选：结果全部为 创建账号",
              status == 200 and len(items) > 0 and all(item["action"] == "创建账号" for item in items),
              "200，items 全为 创建账号", f"{status} 共{len(items)}条")
    page1 = admin.get("/api/audit-logs?limit=1&offset=0")[1]
    page2 = admin.get("/api/audit-logs?limit=1&offset=1")[1]
    rec.check("AUTH-121", "分页 limit=1：offset 0/1 返回不同记录，total 一致",
              page1["total"] == page2["total"] and len(page1["items"]) == 1 and len(page2["items"]) == 1
              and page1["items"][0]["id"] != page2["items"][0]["id"],
              "两页各 1 条且 id 不同，total 相同", f"p1={page1['items']} p2={page2['items']} total={page1['total']}")
    probes = [admin.get("/api/audit-logs?limit=0"), admin.get("/api/audit-logs?limit=501"),
              admin.get("/api/audit-logs?limit=500")]
    rec.check("AUTH-122", "limit 边界：0/501 → 422，500 → 200",
              probes[0][0] == 422 and probes[1][0] == 422 and probes[2][0] == 200,
              "422/422/200", f"状态码={[p[0] for p in probes]}", boundary=True)
    probes = [admin.get("/api/audit-logs?offset=-1"), admin.get("/api/audit-logs?offset=1000000000")]
    rec.check("AUTH-123", "offset 边界：-1 → 422；超大 offset → 200 空列表",
              probes[0][0] == 422 and probes[1][0] == 200 and probes[1][1]["items"] == [],
              "422；200 且 items=[]", f"状态码={[p[0] for p in probes]} items={probes[1][1].get('items')}", boundary=True)
    err_case(rec, "AUTH-124", "username 筛选 65 字符（超 max_length=64）→ 422",
             admin.get("/api/audit-logs?username=" + "u" * 65), 422, None, boundary=True)
    status, body, _ = admin.get("/api/audit-logs?limit=500")
    ids = [item["id"] for item in body.get("items", [])] if isinstance(body, dict) else []
    rec.check("AUTH-125", "日志新的在前（id 严格递减）",
              status == 200 and len(ids) > 1 and all(a > b for a, b in zip(ids, ids[1:])),
              "200，id 降序", f"{status} 前5个id={ids[:5]}")

    # ---------------- 10. 收尾：登出 / 范围覆盖 ----------------
    status, body, _ = admin.post("/api/auth/logout")
    s_me = admin.get("/api/auth/me")[0]
    rec.check("AUTH-126", "admin 登出后 Cookie 失效（me 401）",
              status == 200 and s_me == 401, "logout 200；me 401", f"logout={status} me={s_me}")


def summarize(rec: Recorder) -> None:
    cases_path = BB_DIR / "results" / f"cases_{MODULE}.jsonl"
    hits_path = BB_DIR / "results" / f"hits_{MODULE}.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # 同一 id 只保留最后一次
    latest: dict[str, dict] = {}
    for case in cases:
        latest[case["id"]] = case
    passed = sum(1 for c in latest.values() if c["status"] == "PASS")
    failed = [c for c in latest.values() if c["status"] == "FAIL"]
    boundary = sum(1 for c in latest.values() if c.get("boundary"))
    hits = {json.loads(line)["hit"] for line in hits_path.read_text(encoding="utf-8").splitlines() if line.strip()}
    covered = SCOPE & hits
    missing = SCOPE - hits
    print("\n========== 汇总 ==========")
    print(f"用例总数: {len(latest)}  通过: {passed}  失败: {len(failed)}  边界用例: {boundary}")
    print(f"接口命中: {len(covered)}/{len(SCOPE)}" + (f"  未命中: {sorted(missing)}" if missing else "（范围全覆盖）"))
    for case in failed:
        print(f"FAIL {case['id']} {case['title']} | 期望: {case['expected']} | 实际: {case['actual']}")
        if case.get("bug"):
            print(f"  BUG: {case['bug']['summary']} @ {case['bug']['location']}")


if __name__ == "__main__":
    sys.exit(main())