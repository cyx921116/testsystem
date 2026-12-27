# -*- coding: utf-8 -*-
"""hub_edge 黑盒测试：Hub 主数据服务端核心 + 终端侧 hub 同步（边界值重点）。

环境：Hub(8826/8736/8746, role=hub) + 终端(8827/8737/8747)，admin/admin123。
只用 HTTP 模拟数据驱动；不修改项目源码；结果写 results/cases_hub_edge.jsonl、hits_hub_edge.jsonl。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_hub_edge.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))
from bb_common import (  # noqa: E402
    ENVS_DIR, HUB_ROUTES, RESULTS_DIR, Client, Env, Recorder, unique_sn,
)

MODULE = "hub_edge"
rec = Recorder(MODULE)
_seq = 0


def cid() -> str:
    global _seq
    _seq += 1
    return f"HUB-{_seq:03d}"


_grp = None


def grp(title: str) -> None:
    """开始一个分组用例：后续断言合并记录为一条用例（约 80~110 条的设计粒度）。"""
    global _grp
    flush_grp()
    _grp = {"title": title, "ok": True, "n": 0, "boundary": False, "fails": [], "bug": None, "severity": ""}


def flush_grp() -> None:
    global _grp
    g, _grp = _grp, None
    if not g:
        return
    actual = f"{g['n']} 项断言全部通过" if g["ok"] else "；".join(g["fails"])[:400]
    rec.check(cid(), g["title"], g["ok"], f"组内 {g['n']} 项断言全部通过", actual,
              boundary=g["boundary"], bug=g["bug"], severity=g["severity"])


def chk(title: str, cond: bool, expected: str, actual: str, **kw) -> bool:
    if _grp is not None:
        g = _grp
        g["n"] += 1
        g["boundary"] = g["boundary"] or bool(kw.get("boundary"))
        if not cond:
            g["ok"] = False
            g["fails"].append(f"{title}（期望 {expected}，实际 {actual}）")
            if kw.get("bug") and not g["bug"]:
                g["bug"] = kw["bug"]
            if kw.get("severity") and not g["severity"]:
                g["severity"] = kw["severity"]
        return bool(cond)
    return rec.check(cid(), title, cond, expected, actual, **kw)


def st(title: str, resp, want: int, *, boundary: bool = False, cond=None, desc: str = "") -> bool:
    """断言 HTTP 状态码（可附加 body 条件）；兼容 login 返回的二元组。"""
    if len(resp) == 2:
        status, body = resp
    else:
        status, body, _ = resp
    ok = status == want and (cond is None or bool(cond(body)))
    actual = f"HTTP {status}" + (f" | {desc}" if desc else "") + ("" if ok else f" | body={json.dumps(body, ensure_ascii=False)[:220]}")
    return chk(title, ok, f"HTTP {want}" + (f" 且 {desc}" if desc else ""), actual, boundary=boundary)


def bug500(title: str, resp, location: str, root_cause: str, reproduce: str, boundary: bool = True) -> bool:
    """非法载荷应回 4xx；回 5xx 记 FAIL 并附 bug 字典。"""
    status, body, _ = resp
    ok = 400 <= status < 500
    bug = None
    if not ok:
        bug = {
            "summary": title,
            "root_cause": root_cause,
            "location": location,
            "reproduce": reproduce,
            "severity": "中" if status >= 500 else "低",
            "suggestion": "对上行载荷字段做类型校验（pydantic 模型或 isinstance/int 安全转换），非法类型返回 422 而不是抛未处理异常。",
        }
    flush_grp()  # bug 用例独立记录，便于逐条输出 bug 字典
    return rec.check(cid(), title, ok, "4xx（非法载荷被拒绝）", f"HTTP {status} body={json.dumps(body, ensure_ascii=False)[:160]}",
                     boundary=boundary, bug=bug, severity="中" if not ok else "")


def poll(fn, timeout: float = 30.0, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


def now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------- 环境
for name in ("hub_edge_hub", "hub_edge_edge"):
    d = ENVS_DIR / name
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
for f in (RESULTS_DIR / f"cases_{MODULE}.jsonl", RESULTS_DIR / f"hits_{MODULE}.jsonl"):
    if f.exists():
        f.unlink()

hub = Env("hub_edge_hub", 8826, 8736, 8746, role="hub")
edge = Env("hub_edge_edge", 8827, 8737, 8747)
HUB_URL = "http://127.0.0.1:8826"

hub_admin = edge_admin = hub_op = edge_op = anon = None
man_token = ""          # BB-MAN-01 第一台设备的 token（重置后更新）
man_pk = None           # BB-MAN-01 第一台设备的 device_pk（同工站多台时按它指定操作对象）
MAN_DEV = "bbman001"    # BB-MAN-01 第一台绑定的 device_id
man2_token = ""         # BB-MAN-01 第二台设备的 token（验证「按台操作互不影响」）
MAN2_DEV = "bbman009"


def v1(method: str, path: str, token: str | None = None, payload=None, **kw):
    headers = dict(kw.pop("headers", {}) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return hub_admin.request(method, path, payload, headers=headers, **kw)


def run_bundle(run_id: str, sn: str, report_no: str, station: str = "BB-MAN-01", **over):
    t = now_iso()
    run = {"id": run_id, "station": station, "sn": sn, "product_model": "BB-PROD-1",
           "flow_uid": "flow-bb-1", "flow_version": 1, "status": "PASS", "debug": False,
           "started_at": t, "finished_at": t, "duration_ms": 1200, "operator": "bb"}
    run.update(over.pop("run", {}))
    report = {"report_no": report_no, "status": "PASS", "summary": {"total": 1, "passed": 1, "failed": 0},
              "report_json": {"sn": sn, "product_model": "BB-PROD-1", "status": "PASS",
                              "items": [{"item_id": "i1", "status": "PASS"}]}}
    report.update(over.pop("report", {}))
    payload = {"device": {"device_id": MAN_DEV, "station": station}, "run": run,
               "items": [{"item_id": "i1", "item_name": "电压", "sequence": 1, "status": "PASS", "duration_ms": 10}],
               "controls": [{"node_id": "n1", "node_name": "开始", "node_type": "start", "status": "OK", "started_at": t}],
               "flash_records": [], "report": report, "batch_id": f"bb-batch-{run_id}"}
    payload.update(over)
    return payload


def edge_products() -> list:
    _, body, _ = edge_admin.get("/api/mes/products")
    return body.get("items", []) if isinstance(body, dict) else []


def edge_has_product(code: str) -> bool:
    return any(item.get("code") == code for item in edge_products())


def hub_master() -> dict:
    _, body, _ = hub_admin.get("/api/hub/master")
    return body if isinstance(body, dict) else {}


def hub_has(entity: str, key: str, field: str = "code") -> bool:
    items = hub_master().get(entity, [])
    return any(str(item.get(field)) == key for item in items)


def edge_status() -> dict:
    _, body, _ = edge_admin.get("/api/hub/status")
    return body if isinstance(body, dict) else {}


def sync_now():
    edge_admin.post("/api/hub/sync-now")


# ================================================================ 测试分组
def phase0_setup():
    global hub_admin, edge_admin, hub_op, edge_op, anon
    hub.start()
    edge.start()
    hub_admin = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    edge_admin = Client(edge.base_url, MODULE)
    hub_op = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    edge_op = Client(edge.base_url, MODULE)
    anon = Client(hub.base_url, MODULE, routes=HUB_ROUTES)

    grp("环境健康检查与管理员登录、静默终端同步")
    s, b, _ = hub_admin.get("/api/health")
    st("Hub /api/health 返回 role=hub", (s, b, _), 200, cond=lambda x: x.get("role") == "hub" and x.get("status") == "ok", desc="role=hub,status=ok")
    s, b, _ = edge_admin.get("/api/health")
    st("终端 /api/health 正常", (s, b, _), 200, cond=lambda x: x.get("status") == "ok")
    st("Hub admin/admin123 登录", hub_admin.login("admin", "admin123"), 200)
    st("终端 admin/admin123 登录", edge_admin.login("admin", "admin123"), 200)
    # 先关掉终端后台同步与自动发现，避免干扰接入码节流预算
    st("终端初始关闭同步/发现", edge_admin.put("/api/hub/config", {"enabled": False, "discovery": False}), 200)

    grp("空库看板结构：overview/live/batches")
    s, b, _ = hub_admin.get("/api/hub/overview")
    st("空库 overview 结构完整且计数为 0", (s, b, _), 200,
       cond=lambda x: x.get("role") == "hub" and x.get("devices", {}).get("total") == 0
       and x.get("reports", {}).get("count") == 0 and x.get("runs") == 0
       and x.get("master", {}).get("products") == 0 and x.get("master", {}).get("latest_revision") == 0,
       desc="devices/reports/runs/master 均为 0")
    s, b, _ = hub_admin.get("/api/hub/live")
    st("空库 live 结构完整", (s, b, _), 200,
       cond=lambda x: x.get("supported") is True and x.get("terminals") == [] and x.get("summary", {}).get("total") == 0)
    st("空库 batches 为空列表", hub_admin.get("/api/hub/batches"), 200, cond=lambda x: x == [])
    grp("未登录/无 token 访问拒绝")
    st("未登录访问 /api/hub/devices → 401", anon.get("/api/hub/devices"), 401)
    st("无 token 握手 /api/v1/handshake → 401", v1("POST", "/api/v1/handshake", None, {"device_id": "bbanon01"}), 401)


def phase_accounts():
    grp("登录错误与会话恢复、login-hints 公开")
    st("admin 错误密码登录 → 401", hub_admin.login("admin", "wrong-pass"), 401)
    st("不存在的用户登录 → 401", hub_admin.login("no-such-user", "whatever1"), 401)
    st("admin 正确登录恢复会话（重置节流）", hub_admin.login("admin", "admin123"), 200)
    st("login-hints 公开可访问", anon.get("/api/auth/login-hints"), 200, cond=lambda x: "quick_fill" in x)

    grp("建用户密码长度边界 7/8/128/129")
    st("建用户密码 7 位 → 422", hub_admin.post("/api/auth/users", {"username": "bbpw7", "display_name": "七位密码", "password": "a" * 7, "role": "engineer"}), 422, boundary=True)
    st("建用户密码 8 位（下界）→ 201", hub_admin.post("/api/auth/users", {"username": "bbuser8", "display_name": "八位密码", "password": "a" * 8, "role": "engineer"}), 201, boundary=True)
    st("建用户密码 128 位（上界）→ 201", hub_admin.post("/api/auth/users", {"username": "bbuser128", "display_name": "百二八", "password": "b" * 128, "role": "operator"}), 201, boundary=True)
    st("建用户密码 129 位 → 422", hub_admin.post("/api/auth/users", {"username": "bbpw129", "display_name": "超长密码", "password": "c" * 129, "role": "engineer"}), 422, boundary=True)
    grp("建用户重复名/非法角色/用户名长度 1/33")
    st("重复用户名 → 409", hub_admin.post("/api/auth/users", {"username": "bbuser8", "display_name": "重复", "password": "d" * 8, "role": "engineer"}), 409)
    st("非法角色 → 422", hub_admin.post("/api/auth/users", {"username": "bbrole", "display_name": "非法角色", "password": "d" * 8, "role": "superman"}), 422)
    st("用户名 1 字符 → 422", hub_admin.post("/api/auth/users", {"username": "b", "display_name": "短名", "password": "d" * 8, "role": "engineer"}), 422, boundary=True)
    st("用户名 33 字符 → 422", hub_admin.post("/api/auth/users", {"username": "u" * 33, "display_name": "长名", "password": "d" * 8, "role": "engineer"}), 422, boundary=True)

    grp("operator 权限：账号/管理写 403、读开放")
    st("operator/operator123 登录", hub_op.login("operator", "operator123"), 200)
    st("operator 读账号列表 → 403", hub_op.get("/api/auth/users"), 403)
    st("operator 建设备 → 403（仅管理员）", hub_op.post("/api/hub/devices", {"station_code": "BB-OP-01"}), 403)
    # Hub 读接口对所有登录用户开放（hub/features.py allowed：GET 放行），写才是管理员
    st("operator 读接入设置 → 200（读开放）", hub_op.get("/api/hub/enrollment"), 200, cond=lambda x: "mode" in x)
    st("operator 改接入设置 → 403（写仅管理员）", hub_op.put("/api/hub/enrollment", {"mode": "off"}), 403)
    st("operator 写产品 → 403（无功能权限）", hub_op.post("/api/mes/products", {"code": "BB-OP-P", "name": "x"}), 403)

    grp("engineer 权限：管理路径 403、scripts 功能放行")
    u8 = Client(hub.base_url, MODULE, routes=HUB_ROUTES)
    st("engineer bbuser8 登录", u8.login("bbuser8", "a" * 8), 200)
    st("engineer 建设备 → 403（仅管理员路径）", u8.post("/api/hub/devices", {"station_code": "BB-ENG-01"}), 403)
    st("engineer 写产品 → 201（有 scripts 功能）", u8.post("/api/mes/products", {"code": "BB-ENG-P", "name": "工程师产品"}), 201)

    grp("停用/启用账号与登录联动")
    st("停用 bbuser8", hub_admin.put("/api/auth/users/bbuser8/enabled", {"enabled": False}), 200)
    st("停用后登录 → 401", u8.login("bbuser8", "a" * 8), 401)
    st("重新启用 bbuser8", hub_admin.put("/api/auth/users/bbuser8/enabled", {"enabled": True}), 200)
    st("启用后登录恢复", u8.login("bbuser8", "a" * 8), 200)

    grp("重置密码边界 7/8 与自助改密校验")
    st("管理员重置密码 7 位 → 422", hub_admin.put("/api/auth/users/bbuser8/password", {"password": "e" * 7}), 422, boundary=True)
    st("管理员重置密码 8 位 → 200", hub_admin.put("/api/auth/users/bbuser8/password", {"password": "e" * 8}), 200, boundary=True)
    st("新密码可登录", u8.login("bbuser8", "e" * 8), 200)
    st("改自己密码当前密码错 → 422", u8.post("/api/auth/password", {"current_password": "badbadbad", "new_password": "f" * 8}), 422)

    grp("删除用户规则：须停用、404、不可停用自己")
    st("删除未停用用户 → 422", hub_admin.delete("/api/auth/users/bbuser128"), 422)
    hub_admin.put("/api/auth/users/bbuser128/enabled", {"enabled": False})
    st("停用后删除 → 200", hub_admin.delete("/api/auth/users/bbuser128"), 200)
    st("删除不存在的用户 → 404", hub_admin.delete("/api/auth/users/bb-nobody"), 404)
    st("停用自己（当前登录管理员）→ 422", hub_admin.put("/api/auth/users/admin/enabled", {"enabled": False}), 422)

    grp("功能配置校验与退出登录")
    st("读功能列表", hub_admin.get("/api/auth/features"), 200, cond=lambda x: isinstance(x, (list, dict)))
    st("给内置 admin 配功能 → 422", hub_admin.put("/api/auth/users/admin/features", {"features": ["reports"]}), 422)
    st("配置未知功能 → 422", hub_admin.put("/api/auth/users/bbuser8/features", {"features": ["no-such-feature"]}), 422)
    st("bbuser8 退出登录", u8.post("/api/auth/logout"), 200)
    st("退出后 /api/auth/me → 401", u8.get("/api/auth/me"), 401)


def phase_enrollment() -> str:
    """返回最新通用接入码（供终端配置用）。"""
    grp("接入方式设置与开放接入发 token")
    st("读接入设置：初始关闭", hub_admin.get("/api/hub/enrollment"), 200, cond=lambda x: x.get("mode") == "off")
    st("非法接入方式 → 422", hub_admin.put("/api/hub/enrollment", {"mode": "whatever"}), 422)
    st("切换开放接入", hub_admin.put("/api/hub/enrollment", {"mode": "open"}), 200, cond=lambda x: x.get("mode") == "open")

    s, b, _ = hub_admin.post("/api/v1/enroll", {"station_code": "BB-OPEN-01", "device_id": "bbopen01"})
    st("开放模式无码接入 → 200 发 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("created") is True)
    open_token = b.get("token", "") if isinstance(b, dict) else ""
    open_pk = (b.get("device") or {}).get("id") if isinstance(b, dict) else None

    grp("enroll 字段边界：device_id 7/65、station 65/*")
    st("接入 device_id 7 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "BB-X-01", "device_id": "a" * 7}), 422, boundary=True)
    st("接入 device_id 65 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "BB-X-01", "device_id": "a" * 65}), 422, boundary=True)
    st("接入 station_code 65 位 → 422", hub_admin.post("/api/v1/enroll", {"station_code": "s" * 65, "device_id": "bbdev001"}), 422, boundary=True)
    st("接入 station_code=* → 422", hub_admin.post("/api/v1/enroll", {"station_code": "*", "device_id": "bbdev001"}), 422)

    grp("通用码生成、错误码 403、同工站多台终端并存（不顶替）")
    s, b, _ = hub_admin.post("/api/hub/enrollment")
    st("生成通用接入码（切到 code 模式）", (s, b, _), 200, cond=lambda x: x.get("mode") == "code" and bool(x.get("enroll_code")))
    g1 = b.get("enroll_code", "") if isinstance(b, dict) else ""

    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": g1, "station_code": "BB-CODE-01", "device_id": "bbcod001"})
    st("通用码接入新工站 → 200", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
    st("错误接入码 → 403", hub_admin.post("/api/v1/enroll", {"code": "WRONG-CODE", "station_code": "BB-CODE-02", "device_id": "bbcod002"}), 403)
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": g1, "station_code": "BB-OPEN-01", "device_id": "bbtaken1"})
    st("通用码接入已有终端的工站（另一台）→ 200 新建设备行", (s, b, _), 200,
       cond=lambda x: bool(x.get("token")) and x.get("created") is True and (x.get("device") or {}).get("id") not in (None, open_pk))
    st("原终端 token 不受影响（握手仍 200）", v1("POST", "/api/v1/handshake", open_token, {"device_id": "bbopen01"}), 200)

    grp("专属码有效期边界 0/1/365/366 与工站 *")
    st("专属码 days=0 → 422", hub_admin.post("/api/hub/enrollment/codes", {"station_code": "BB-ST-A", "days": 0}), 422, boundary=True)
    st("专属码 days=366 → 422", hub_admin.post("/api/hub/enrollment/codes", {"station_code": "BB-ST-A", "days": 366}), 422, boundary=True)
    s, b, _ = hub_admin.post("/api/hub/enrollment/codes", {"station_code": "BB-ST-A", "days": 1})
    st("专属码 days=1（下界）→ 201", (s, b, _), 201, cond=lambda x: bool(x.get("enroll_code")))
    code_a = b.get("enroll_code", "") if isinstance(b, dict) else ""
    code_a_id = (b.get("item") or {}).get("id") if isinstance(b, dict) else None
    s, b, _ = hub_admin.post("/api/hub/enrollment/codes", {"station_code": "BB-ST-B", "days": 365})
    st("专属码 days=365（上界）→ 201", (s, b, _), 201, cond=lambda x: bool(x.get("enroll_code")))
    st("专属码工站编号 * → 422", hub_admin.post("/api/hub/enrollment/codes", {"station_code": "*"}), 422)

    grp("专属码绑定、错工站/换设备拒绝、同设备换发")
    st("专属码配错工站 → 403", hub_admin.post("/api/v1/enroll", {"code": code_a, "station_code": "BB-ST-B", "device_id": "bbsta001"}), 403)
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": code_a, "station_code": "BB-ST-A", "device_id": "bbsta001"})
    st("专属码正确工站首次接入 → 200 绑定", (s, b, _), 200, cond=lambda x: bool(x.get("token")))
    sta_token1 = b.get("token", "") if isinstance(b, dict) else ""
    st("已用专属码换设备再接 → 403", hub_admin.post("/api/v1/enroll", {"code": code_a, "station_code": "BB-ST-A", "device_id": "bbsta999"}), 403)
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": code_a, "station_code": "BB-ST-A", "device_id": "bbsta001"})
    st("同设备重接 → 200 换发 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("token") != sta_token1)
    st("换发后旧 token 握手 → 401", v1("POST", "/api/v1/handshake", sta_token1, {"device_id": "bbsta001"}), 401)

    grp("专属码接入同工站的另一台电脑：并存、不顶替，原设备 token 仍有效")
    s, b, _ = hub_admin.post("/api/hub/enrollment/codes", {"station_code": "BB-OPEN-01", "days": 30})
    takeover_code = b.get("enroll_code", "") if isinstance(b, dict) else ""
    s, b, _ = hub_admin.post("/api/v1/enroll", {"code": takeover_code, "station_code": "BB-OPEN-01", "device_id": "bbnewpc1"})
    st("专属码接入同工站新电脑 → 200（自己的 token）", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("token") != open_token)
    st("原设备 token 握手仍 200（没被踢下线）", v1("POST", "/api/v1/handshake", open_token, {"device_id": "bbopen01"}), 200)
    st("原设备 token 上行仍 200", v1("POST", "/api/v1/ingest/scan", open_token, {"station": "BB-OPEN-01", "events": []}), 200)
    s, b, _ = hub_admin.get("/api/hub/devices")
    st("设备列表里 BB-OPEN-01 下共 3 台（各自独立设备行）", (s, b, _), 200,
       cond=lambda x: len([d for d in x if d.get("station_code") == "BB-OPEN-01"]) == 3, desc="3 台")

    grp("作废专属码：拒绝接入、幂等、404")
    st("作废专属码", hub_admin.delete(f"/api/hub/enrollment/codes/{code_a_id}"), 200, cond=lambda x: x.get("enabled") is False)
    st("已作废专属码接入 → 403", hub_admin.post("/api/v1/enroll", {"code": code_a, "station_code": "BB-ST-A", "device_id": "bbsta001"}), 403)
    st("重复作废同一码 → 200 幂等", hub_admin.delete(f"/api/hub/enrollment/codes/{code_a_id}"), 200)
    st("作废不存在的码 → 404", hub_admin.delete("/api/hub/enrollment/codes/999999"), 404)

    grp("关闭接入、通用码重生成旧码立即作废")
    st("关闭自助接入", hub_admin.delete("/api/hub/enrollment"), 200, cond=lambda x: x.get("mode") == "off")
    st("关闭后接入 → 403", hub_admin.post("/api/v1/enroll", {"code": g1, "station_code": "BB-CODE-03", "device_id": "bbcod003"}), 403)
    s, b, _ = hub_admin.post("/api/hub/enrollment")
    g2 = b.get("enroll_code", "") if isinstance(b, dict) else ""
    st("重新生成通用码", (s, b, _), 200, cond=lambda x: bool(x.get("enroll_code")) and x.get("enroll_code") != g1)
    st("旧通用码立即作废 → 403", hub_admin.post("/api/v1/enroll", {"code": g1, "station_code": "BB-CODE-04", "device_id": "bbcod004"}), 403)
    st("新通用码接入成功（并重置节流）", hub_admin.post("/api/v1/enroll", {"code": g2, "station_code": "BB-CODE-05", "device_id": "bbcod005"}), 200)
    return g2


def phase_terminal_chain(enroll_code: str):
    grp("终端保存同步配置（接入码）")
    cfg = {"enabled": True, "url": HUB_URL, "enroll_code": enroll_code, "station_code": "BB-EDGE-01",
           "discovery": False, "interval_seconds": 5, "timeout_seconds": 10}
    st("终端保存同步配置", edge_admin.put("/api/hub/config", cfg), 200,
       cond=lambda x: x.get("config", {}).get("url") == HUB_URL and x.get("config", {}).get("has_enroll_code") is True)
    grp("同步配置越界拒绝：interval 4/601、timeout 2/121、url 501")
    st("interval=4 → 422", edge_admin.put("/api/hub/config", {"interval_seconds": 4}), 422, boundary=True)
    st("interval=601 → 422", edge_admin.put("/api/hub/config", {"interval_seconds": 601}), 422, boundary=True)
    st("timeout=2 → 422", edge_admin.put("/api/hub/config", {"timeout_seconds": 2}), 422, boundary=True)
    st("timeout=121 → 422", edge_admin.put("/api/hub/config", {"timeout_seconds": 121}), 422, boundary=True)
    st("url 501 字符 → 422", edge_admin.put("/api/hub/config", {"url": "http://" + "a" * 494}), 422, boundary=True)
    grp("同步配置上下界放行：interval 5/600、timeout 3/120")
    st("interval=5（下界）→ 200", edge_admin.put("/api/hub/config", {"interval_seconds": 5}), 200, boundary=True)
    st("interval=600（上界）→ 200", edge_admin.put("/api/hub/config", {"interval_seconds": 600}), 200, boundary=True)
    st("timeout=3（下界）→ 200", edge_admin.put("/api/hub/config", {"timeout_seconds": 3}), 200, boundary=True)
    st("timeout=120（上界）→ 200", edge_admin.put("/api/hub/config", {"timeout_seconds": 120}), 200, boundary=True)
    edge_admin.put("/api/hub/config", {"interval_seconds": 5, "timeout_seconds": 10})

    grp("测试连接自动接入与同步状态")
    s, b, _ = edge_admin.post("/api/hub/test")
    # 后台同步线程可能已抢先完成接入（enrolled 语义=本次调用是否新接入），只校验接入结果与布尔字段
    st("测试连接：接入成功返回 Hub 信息", (s, b, _), 200,
       cond=lambda x: x.get("station_code") == "BB-EDGE-01" and bool(x.get("hub_id")) and isinstance(x.get("enrolled"), bool))
    s, b, _ = edge_admin.get("/api/hub/status")
    st("同步状态：有 token/设备号/hub_id", (s, b, _), 200,
       cond=lambda x: x.get("config", {}).get("has_token") is True and bool(x.get("device_id")) and bool(x.get("hub_id")))
    grp("Hub 设备列表出现终端、再次测试 enrolled=false")
    s, b, _ = hub_admin.get("/api/hub/devices")
    st("Hub 设备列表出现 BB-EDGE-01", (s, b, _), 200, cond=lambda x: any(d.get("station_code") == "BB-EDGE-01" for d in x))
    st("再次测试连接 enrolled=false", edge_admin.post("/api/hub/test"), 200, cond=lambda x: x.get("enrolled") is False)

    grp("错误地址/未启用同步测试连接 502 与恢复")
    edge_admin.put("/api/hub/config", {"url": "http://127.0.0.1:8899"})
    st("错误地址测试连接 → 502", edge_admin.post("/api/hub/test"), 502)
    edge_admin.put("/api/hub/config", {"url": HUB_URL})
    st("恢复地址后测试连接 → 200", edge_admin.post("/api/hub/test"), 200)
    edge_admin.put("/api/hub/config", {"enabled": False})
    st("未启用同步时测试连接 → 502", edge_admin.post("/api/hub/test"), 502)
    edge_admin.put("/api/hub/config", {"enabled": True})

    grp("终端 operator 同步权限 403")
    st("终端 operator 登录", edge_op.login("operator", "operator123"), 200)
    st("终端 operator 读同步状态 → 403", edge_op.get("/api/hub/status"), 403)
    st("终端 operator 改同步配置 → 403", edge_op.put("/api/hub/config", {"interval_seconds": 30}), 403)

    grp("conflicts/errors 分页边界与不存在 id 404")
    st("conflicts limit=0 → 422", edge_admin.get("/api/hub/conflicts?limit=0"), 422, boundary=True)
    st("conflicts limit=501 → 422", edge_admin.get("/api/hub/conflicts?limit=501"), 422, boundary=True)
    st("errors limit=0 → 422", edge_admin.get("/api/hub/errors?limit=0"), 422, boundary=True)
    st("处理不存在的冲突 → 404", edge_admin.post("/api/hub/conflicts/999999/resolve", {"action": "discard"}), 404)
    st("重试不存在的失败 → 404", edge_admin.post("/api/hub/errors/999999/retry"), 404)


def phase_v1():
    global man_token, MAN_DEV, man_pk, man2_token, MAN2_DEV
    grp("手动创建设备：同工站可多台（各自独立 token）、非法工站拒绝")
    s, b, _ = hub_admin.post("/api/hub/devices", {"station_code": "BB-MAN-01", "name": "手工测试台"})
    st("手动创建设备 → 201 返回 token", (s, b, _), 201, cond=lambda x: bool(x.get("token")))
    man_token = b.get("token", "") if isinstance(b, dict) else ""
    man_pk = (b.get("device") or {}).get("id") if isinstance(b, dict) else None
    s, b, _ = hub_admin.post("/api/hub/devices", {"station_code": "BB-MAN-01", "name": "同工站第二台"})
    st("同工站再建一台 → 201（token 各自独立）", (s, b, _), 201,
       cond=lambda x: bool(x.get("token")) and x.get("token") != man_token and (x.get("device") or {}).get("id") != man_pk)
    man2_token = b.get("token", "") if isinstance(b, dict) else ""
    st("第二台握手绑定自己的 device_id", v1("POST", "/api/v1/handshake", man2_token, {"device_id": MAN2_DEV, "station_code": "BB-MAN-01"}), 200)
    st("创建设备 station=* → 422", hub_admin.post("/api/hub/devices", {"station_code": "*"}), 422)
    st("创建设备 station 65 位 → 422", hub_admin.post("/api/hub/devices", {"station_code": "s" * 65}), 422, boundary=True)
    _, b, _ = hub_admin.get("/api/hub/devices")
    chk("设备列表里 BB-MAN-01 下共 2 台", len([d for d in b if d.get("station_code") == "BB-MAN-01"]) == 2, "2 台",
        f"{len([d for d in b if d.get('station_code') == 'BB-MAN-01'])} 台")

    grp("握手鉴权、device_id 边界与绑定冲突")
    st("错误 token 握手 → 401", v1("POST", "/api/v1/handshake", "bad-token", {"device_id": MAN_DEV}), 401)
    st("握手 device_id 7 位 → 422", v1("POST", "/api/v1/handshake", man_token, {"device_id": "a" * 7}), 422, boundary=True)
    st("合法握手绑定设备", v1("POST", "/api/v1/handshake", man_token, {"device_id": MAN_DEV, "station_code": "BB-MAN-01"}), 200,
       cond=lambda x: x.get("station_code") == "BB-MAN-01" and "latest_revision" in x and bool(x.get("hub_id")))
    st("握手换 device_id → 409", v1("POST", "/api/v1/handshake", man_token, {"device_id": "bbother1"}), 409)
    st("手工站不一致 → 409", v1("POST", "/api/v1/handshake", man_token, {"device_id": MAN_DEV, "station_code": "BB-OTHER"}), 409)

    grp("运行包鉴权与 run.id 边界（路径/保留名/101/100）")
    sn1 = unique_sn()
    rn1 = f"bb-rn-{int(time.time())}-1"
    no1 = f"BB-RPT-{int(time.time())}-1"
    st("无 token 上行运行包 → 401", v1("POST", "/api/v1/ingest/run", None, run_bundle(rn1, sn1, no1)), 401)
    st("运行包缺 run.id → 422", v1("POST", "/api/v1/ingest/run", man_token, {"run": {}}), 422)
    st("run.id 含路径 ../evil → 422", v1("POST", "/api/v1/ingest/run", man_token, run_bundle("../evil", sn1, no1)), 422, boundary=True)
    st("run.id 为 Windows 保留名 CON → 422", v1("POST", "/api/v1/ingest/run", man_token, run_bundle("CON", sn1, no1)), 422, boundary=True)
    st("run.id 101 字符 → 422", v1("POST", "/api/v1/ingest/run", man_token, run_bundle("r" * 101, sn1, no1)), 422, boundary=True)
    st("run.id 100 字符（上界）→ 200", v1("POST", "/api/v1/ingest/run", man_token, run_bundle("r" * 100, unique_sn(), f"{no1}-L")), 200, boundary=True)
    st("正式运行缺报告 → 422", v1("POST", "/api/v1/ingest/run", man_token, {"run": {"id": "bb-noreport", "station": "BB-MAN-01"}}), 422)

    grp("完整运行包上行、报告可见、幂等与同报告号冲突")
    s, b, _ = v1("POST", "/api/v1/ingest/run", man_token, run_bundle(rn1, sn1, no1))
    st("完整运行包上行 → 200", (s, b, _), 200, cond=lambda x: x.get("ok") is True and x.get("report_no") == no1)
    s, b, _ = hub_admin.get(f"/api/hub/reports?sn={sn1}")
    st("Hub 报告查询可见该 SN", (s, b, _), 200, cond=lambda x: x.get("total") == 1 and x["items"][0]["report_no"] == no1)
    s, b, _ = v1("POST", "/api/v1/ingest/run", man_token, run_bundle(rn1, sn1, no1))
    st("重复运行包幂等 duplicate=true", (s, b, _), 200, cond=lambda x: x.get("duplicate") is True)
    s, b, _ = hub_admin.get(f"/api/hub/reports?sn={sn1}")
    st("幂等后报告数不增", (s, b, _), 200, cond=lambda x: x.get("total") == 1)
    st("同报告号不同内容 → 409", v1("POST", "/api/v1/ingest/run", man_token,
       run_bundle(f"{rn1}-x", sn1, no1, report={"report_json": {"sn": sn1, "status": "FAIL", "changed": True}})), 409)
    grp("调试运行无报告放行")
    st("调试运行无报告 → 200", v1("POST", "/api/v1/ingest/run", man_token,
       {"run": {"id": "bb-debug-1", "station": "BB-MAN-01", "sn": sn1, "debug": True, "status": "PASS"}}), 200)
    bug500("运行包 flow_version 非数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/run", man_token, run_bundle("bb-badfv", sn1, f"{no1}-FV", run={"flow_version": "abc"})),
           "src/testsystem/hub/ingest.py:222",
           "int(run.get('flow_version') or 0) 对非数字字符串抛 ValueError，未捕获 → 500",
           "POST /api/v1/ingest/run，run.flow_version='abc'（其余字段合法）")

    grp("scan 合法事件批上行")
    t = now_iso()
    st("scan 合法事件批 → 200", v1("POST", "/api/v1/ingest/scan", man_token,
       {"station": "BB-MAN-01", "batch_id": "bb-scan-1", "events": [{"id": 1, "sn": sn1, "product_model": "BB-PROD-1", "can_start": True, "created_at": t}]}),
       200, cond=lambda x: x.get("count") == 1)
    bug500("scan events 为数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/scan", man_token, {"station": "BB-MAN-01", "events": 5}),
           "src/testsystem/hub/ingest.py:451",
           "events=5 时列表推导对 int 迭代抛 TypeError，未捕获 → 500",
           "POST /api/v1/ingest/scan，events=5")
    bug500("scan 事件 id 非数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/scan", man_token, {"station": "BB-MAN-01", "events": [{"id": "abc", "sn": sn1}]}),
           "src/testsystem/hub/ingest.py:455",
           "int(event.get('id') ...) 对 'abc' 抛 ValueError，未捕获 → 500",
           "POST /api/v1/ingest/scan，events[0].id='abc'")

    grp("audit 合法记录批上行")
    st("audit 合法记录批 → 200", v1("POST", "/api/v1/ingest/audit", man_token,
       {"station": "BB-MAN-01", "batch_id": "bb-audit-1", "records": [{"id": 1, "username": "admin", "role": "admin", "action": "login", "success": True, "created_at": t}]}),
       200, cond=lambda x: x.get("count") == 1)
    bug500("audit records 为数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/audit", man_token, {"station": "BB-MAN-01", "records": 5}),
           "src/testsystem/hub/ingest.py:503",
           "records=5 时 for record in records 对 int 迭代抛 TypeError → 500",
           "POST /api/v1/ingest/audit，records=5")

    grp("flash 合法记录+任务上行")
    st("flash 合法记录+任务 → 200", v1("POST", "/api/v1/ingest/flash", man_token,
       {"station": "BB-MAN-01", "batch_id": "bb-flash-1", "seq": 2,
        "records": [{"local_id": 1, "sn": sn1, "firmware_name": "bb-fw.bin", "ok": True, "duration_ms": 100, "finished_at": t}],
        "job": {"id": 1, "status": "DONE", "progress": 100, "sn": sn1}}),
       200, cond=lambda x: x.get("count") == 1)
    bug500("flash records 为数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/flash", man_token, {"station": "BB-MAN-01", "records": 5}),
           "src/testsystem/hub/ingest.py:361",
           "records=5 时 for record in records 对 int 迭代抛 TypeError → 500",
           "POST /api/v1/ingest/flash，records=5")
    bug500("flash job.id 非数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/flash", man_token, {"station": "BB-MAN-01", "job": {"id": "abc", "status": "DONE"}}),
           "src/testsystem/hub/ingest.py:652",
           "_upsert_flash_job 中 int(job.get('id') or 0) 对 'abc' 抛 ValueError → 500",
           "POST /api/v1/ingest/flash，job.id='abc'")

    grp("aging 合法快照与缺任务 id 拒绝")
    aging = {"station": "BB-MAN-01", "batch_id": "bb-aging-1", "seq": 5,
             "job": {"id": "bb-job-1", "name": "老化任务", "status": "RUNNING"},
             "channels": [{"channel_no": 1, "sn": sn1, "status": "RUNNING", "cycle_count": 1}],
             "cycles": [{"id": 1, "channel_no": 1, "cycle_no": 1, "sn": sn1, "status": "PASS", "duration_ms": 100}]}
    st("aging 合法任务/通道/轮次 → 200", v1("POST", "/api/v1/ingest/aging", man_token, aging), 200,
       cond=lambda x: x.get("channels") == 1 and x.get("cycles") == 1 and x.get("dropped") == 0)
    st("aging 缺任务 id → 422", v1("POST", "/api/v1/ingest/aging", man_token, {"station": "BB-MAN-01", "channels": [{"channel_no": 1}]}), 422)
    bug500("aging channel_no 非数字 → 应 4xx",
           v1("POST", "/api/v1/ingest/aging", man_token,
              {"station": "BB-MAN-01", "job": {"id": "bb-job-2"}, "channels": [{"channel_no": "abc", "sn": sn1}]}),
           "src/testsystem/hub/ingest.py:733",
           "_upsert_aging_channel 中 int(channel.get('channel_no') or 0) 对 'abc' 抛 ValueError → 500",
           "POST /api/v1/ingest/aging，channels[0].channel_no='abc'")
    grp("aging 旧 seq 快照被丢弃")
    stale = json.loads(json.dumps(aging))
    stale["seq"] = 3
    stale["channels"][0]["status"] = "IDLE"
    st("aging 旧 seq 快照被丢弃", v1("POST", "/api/v1/ingest/aging", man_token, stale), 200, cond=lambda x: x.get("dropped", 0) >= 1)

    grp("report-state 删除/恢复/purge 全链与非法请求")
    st("report-state 非法 action → 422", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": no1, "action": "hack"}), 422)
    st("report-state 缺 report_no → 422", v1("POST", "/api/v1/ingest/report-state", man_token, {"action": "delete"}), 422)
    st("report-state 未知报告 → ignored", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": "BB-NO-SUCH", "action": "delete"}), 200,
       cond=lambda x: x.get("ignored") is True)
    st("report-state 删除报告", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": no1, "action": "delete"}), 200, cond=lambda x: x.get("ok") is True)
    s, b, _ = hub_admin.get(f"/api/hub/reports?sn={sn1}")
    st("删除后报告列表不含该报告", (s, b, _), 200, cond=lambda x: x.get("total") == 0)
    st("未删除直接 purge → ignored", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": f"{no1}-L", "action": "purge"}), 200,
       cond=lambda x: x.get("ignored") is True)
    st("report-state 恢复报告", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": no1, "action": "restore"}), 200)
    s, b, _ = hub_admin.get(f"/api/hub/reports?sn={sn1}")
    st("恢复后报告重新可见", (s, b, _), 200, cond=lambda x: x.get("total") == 1)
    v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": no1, "action": "delete"})
    st("回收站内 purge 彻底删除", v1("POST", "/api/v1/ingest/report-state", man_token, {"report_no": no1, "action": "purge"}), 200,
       cond=lambda x: x.get("ok") is True and not x.get("ignored"))

    grp("心跳合法与 device_id/queue/cursor/total 边界")
    hb = {"device_id": MAN_DEV, "app_version": "0.9.0", "master_cursor": 0, "queue": 0,
          "run": {"run_id": "bb-live-run", "sn": sn1, "product_model": "BB-PROD-1", "total": 4, "done": 1, "passed": 1, "failed": 0, "elapsed_ms": 1000}}
    st("合法心跳 → 200 带 latest_revision", v1("POST", "/api/v1/status", man_token, hb), 200, cond=lambda x: "latest_revision" in x)
    st("心跳 device_id 不一致 → 409", v1("POST", "/api/v1/status", man_token, {**hb, "device_id": "bbother9"}), 409)
    st("心跳 queue=-1 → 422", v1("POST", "/api/v1/status", man_token, {**hb, "queue": -1}), 422, boundary=True)
    st("心跳 master_cursor=-1 → 422", v1("POST", "/api/v1/status", man_token, {**hb, "master_cursor": -1}), 422, boundary=True)
    st("心跳 run.total=100001 → 422", v1("POST", "/api/v1/status", man_token, {**hb, "run": {**hb["run"], "total": 100001}}), 422, boundary=True)

    grp("设备停用拒上行、启用恢复（同工站多台时按 device_pk 指定，互不影响）")
    st("多台工站不指定设备停用 → 409", hub_admin.put("/api/hub/devices/BB-MAN-01/enabled", {"enabled": False}), 409)
    st("按 device_pk 停用第一台", hub_admin.put(f"/api/hub/devices/BB-MAN-01/enabled?device_pk={man_pk}", {"enabled": False}), 200,
       cond=lambda x: x.get("id") == man_pk and x.get("enabled") is False)
    st("停用后该设备 token 上行 → 401", v1("POST", "/api/v1/ingest/scan", man_token, {"station": "BB-MAN-01", "events": []}), 401)
    st("同工站另一台不受影响（上行仍 200）", v1("POST", "/api/v1/ingest/scan", man2_token, {"station": "BB-MAN-01", "events": []}), 200)
    st("重新启用第一台", hub_admin.put(f"/api/hub/devices/BB-MAN-01/enabled?device_pk={man_pk}", {"enabled": True}), 200)
    st("启用后握手恢复", v1("POST", "/api/v1/handshake", man_token, {"device_id": MAN_DEV}), 200)

    grp("token 重置：旧 token 失效、新 token 重新绑定（按 device_pk，不影响同工站其它终端）")
    st("多台工站不指定设备重置 → 409", hub_admin.post("/api/hub/devices/BB-MAN-01/token"), 409)
    s, b, _ = hub_admin.post(f"/api/hub/devices/BB-MAN-01/token?device_pk={man_pk}")
    st("重置 token → 200 新 token", (s, b, _), 200, cond=lambda x: bool(x.get("token")) and x.get("token") != man_token)
    old_token = man_token
    man_token = b.get("token", "") if isinstance(b, dict) else ""
    st("重置后旧 token → 401", v1("POST", "/api/v1/handshake", old_token, {"device_id": MAN_DEV}), 401)
    st("同工站另一台 token 不受影响", v1("POST", "/api/v1/handshake", man2_token, {"device_id": MAN2_DEV}), 200)
    MAN_DEV = "bbman002"
    st("新 token 可重新绑定新设备", v1("POST", "/api/v1/handshake", man_token, {"device_id": MAN_DEV}), 200)

    grp("uplink/master 设备 token 403、无 token 401")
    st("uplink/master 普通设备 token → 403", v1("POST", "/api/v1/uplink/master", man_token,
       {"since": 0, "latest": 0, "changes": []}), 403)
    st("uplink/master 无 token → 401", v1("POST", "/api/v1/uplink/master", None, {"since": 0, "latest": 0, "changes": []}), 401)


def phase_master():
    grp("Hub 产品 CRUD 边界（编号空/65/空白/64、重复、改名、404）")
    st("Hub 建产品 BB-PROD-1 → 201", hub_admin.post("/api/mes/products", {"code": "BB-PROD-1", "name": "黑盒产品一号"}), 201)
    st("重复建产品 → 409", hub_admin.post("/api/mes/products", {"code": "BB-PROD-1", "name": "x"}), 409)
    st("产品编号空 → 422", hub_admin.post("/api/mes/products", {"code": "", "name": "x"}), 422)
    st("产品编号 65 位 → 422", hub_admin.post("/api/mes/products", {"code": "P" * 65, "name": "x"}), 422, boundary=True)
    st("产品编号含空白 → 422", hub_admin.post("/api/mes/products", {"code": "BB BAD", "name": "x"}), 422)
    st("产品编号 64 位（上界）→ 201", hub_admin.post("/api/mes/products", {"code": "P" * 64, "name": "长编号产品"}), 201, boundary=True)
    st("改产品名称 → 200", hub_admin.put("/api/mes/products/BB-PROD-1", {"name": "黑盒产品一号改"}), 200)
    st("改不存在的产品 → 404", hub_admin.put("/api/mes/products/BB-NOPE", {"name": "x"}), 404)

    grp("Hub 工站创建与非法编号/重复拒绝")
    st("Hub 建工站 BB-MAN-01 → 201", hub_admin.post("/api/mes/stations", {"code": "BB-MAN-01", "name": "手工台", "product_model": "BB-PROD-1"}), 201)
    st("工站编号非法开头 _bad → 422", hub_admin.post("/api/mes/stations", {"code": "_bad", "name": "x"}), 422)
    st("重复工站 → 409", hub_admin.post("/api/mes/stations", {"code": "BB-MAN-01", "name": "x"}), 409)
    st("Hub 建工站 BB-EDGE-01 → 201", hub_admin.post("/api/mes/stations", {"code": "BB-EDGE-01", "name": "终端台"}), 201)
    grp("上行工站校验：未知 409 station_missing、空白 422")
    st("上行工站不在主数据 → 409 station_missing", v1("POST", "/api/v1/ingest/run", man_token,
       run_bundle("bb-stmiss", unique_sn(), f"BB-STMISS-{int(time.time())}", station="BB-NOPE")), 409,
       cond=lambda x: (x.get("detail") or x).get("code") == "station_missing")
    st("上行工站为空白 → 422", v1("POST", "/api/v1/ingest/run", man_token,
       run_bundle("bb-stempty", unique_sn(), f"BB-STEMPTY-{int(time.time())}", station=" ")), 422)

    grp("产品删除：引用保护 409、幂等、404")
    st("删除被工站引用的产品 → 409", hub_admin.delete("/api/mes/products/BB-PROD-1"), 409)
    st("删除无引用产品 → 200", hub_admin.delete(f"/api/mes/products/{'P' * 64}"), 200)
    st("重复删除同一产品 → 200 幂等", hub_admin.delete(f"/api/mes/products/{'P' * 64}"), 200)
    st("删除不存在的产品 → 404", hub_admin.delete("/api/mes/products/BB-NOPE"), 404)

    grp("通讯项 CRUD：内置目录、自动命名、非法名/占用/重复、404")
    s, b, _ = hub_admin.get("/api/comm-items")
    st("通讯项目录含内置 serial", (s, b, _), 200, cond=lambda x: any(i.get("name") == "serial" and i.get("builtin") for i in x))
    s, b, _ = hub_admin.post("/api/comm-items", {"protocol": "serial", "label": "BB串口"})
    st("新建自定义通讯项（自动命名 serial_2）", (s, b, _), 201, cond=lambda x: x.get("name") == "serial_2")
    st("不支持的协议 → 422", hub_admin.post("/api/comm-items", {"protocol": "no-such", "label": "x"}), 422)
    st("通讯项名字非法 1bad → 422", hub_admin.post("/api/comm-items", {"protocol": "serial", "label": "x", "name": "1bad"}), 422)
    st("占用内置名 serial → 409", hub_admin.post("/api/comm-items", {"protocol": "serial", "label": "x", "name": "serial"}), 409)
    st("重复自定义名 → 409", hub_admin.post("/api/comm-items", {"protocol": "serial", "label": "x", "name": "serial_2"}), 409)
    st("改通讯项显示名 → 200", hub_admin.put("/api/comm-items/serial_2", {"label": "BB串口改"}), 200)
    st("改未登记的通讯项 → 404", hub_admin.put("/api/comm-items/serial_9", {"label": "x"}), 404)
    st("删除通讯项 → 200", hub_admin.delete("/api/comm-items/serial_2"), 200)
    st("删除不存在的通讯项 → 404", hub_admin.delete("/api/comm-items/serial_2"), 404)
    grp("Hub 主数据列表 mode=hub")
    st("Hub 主数据列表 mode=hub", hub_admin.get("/api/mes/products"), 200,
       cond=lambda x: x.get("mode") == "hub" and any(i.get("code") == "BB-PROD-1" for i in x.get("items", [])))

    # ---- v1 master push / changes（用 BB-MAN-01 的新 token）----
    grp("v1 push：新产品、同内容幂等、版本过期 409 带 remote")
    s, b, _ = v1("POST", "/api/v1/master/push", man_token,
                 {"entity": "product", "key": "BB-PUSH-1", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品"}})
    st("终端推送新产品 → 200 带 revision", (s, b, _), 200, cond=lambda x: int(x.get("revision", 0)) > 0)
    push_rev = b.get("revision", 0) if isinstance(b, dict) else 0
    s, b, _ = v1("POST", "/api/v1/master/push", man_token,
                 {"entity": "product", "key": "BB-PUSH-1", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品"}})
    st("同内容重复推送幂等（revision 不变）", (s, b, _), 200, cond=lambda x: x.get("revision") == push_rev)
    s, b, _ = v1("POST", "/api/v1/master/push", man_token,
                 {"entity": "product", "key": "BB-PUSH-1", "op": "upsert", "base_revision": 0, "payload": {"name": "推送产品改"}})
    st("base_revision 过期且内容不同 → 409 带 remote", (s, b, _), 409, cond=lambda x: "remote" in (x.get("detail") or x))
    grp("v1 push 边界：entity=firmware、key 空/121")
    st("push entity=firmware → 422（协议仅 product/station/flow）", v1("POST", "/api/v1/master/push", man_token,
       {"entity": "firmware", "key": "x", "payload": {}}), 422, boundary=True)
    st("push key 空 → 422", v1("POST", "/api/v1/master/push", man_token, {"entity": "product", "key": "", "payload": {}}), 422)
    st("push key 121 字符 → 422", v1("POST", "/api/v1/master/push", man_token,
       {"entity": "product", "key": "k" * 121, "payload": {}}), 422, boundary=True)
    grp("v1 push 按正确 base_revision 删除")
    st("按正确 base_revision 删除 → 200", v1("POST", "/api/v1/master/push", man_token,
       {"entity": "product", "key": "BB-PUSH-1", "op": "delete", "base_revision": push_rev}), 200,
       cond=lambda x: x.get("deleted") is True or x.get("revision"))

    grp("changes 全量/增量与 since/limit/wait 边界")
    s, b, _ = v1("GET", "/api/v1/master/changes?since=0&limit=500", man_token)
    st("changes since=0 全量拉取", (s, b, _), 200,
       cond=lambda x: len(x.get("changes", [])) > 0 and x.get("next_since") == x.get("latest") and x.get("has_more") is False)
    latest = b.get("latest", 0) if isinstance(b, dict) else 0
    st("changes since=latest → 空", v1("GET", f"/api/v1/master/changes?since={latest}", man_token), 200,
       cond=lambda x: x.get("changes") == [])
    st("changes since=-1 → 422", v1("GET", "/api/v1/master/changes?since=-1", man_token), 422, boundary=True)
    st("changes limit=0 → 422", v1("GET", "/api/v1/master/changes?limit=0", man_token), 422, boundary=True)
    st("changes limit=501 → 422", v1("GET", "/api/v1/master/changes?limit=501", man_token), 422, boundary=True)
    st("changes wait=-1 → 422", v1("GET", "/api/v1/master/changes?wait=-1", man_token), 422, boundary=True)
    t0 = time.monotonic()
    s, b, _ = v1("GET", f"/api/v1/master/changes?since={latest}&wait=0", man_token)
    st("changes wait=0 立即返回", (s, b, _), 200, cond=lambda x: x.get("changes") == [] and time.monotonic() - t0 < 5)
    st("changes 超大 wait=1000 有变更时立即返回", v1("GET", "/api/v1/master/changes?since=0&wait=1000", man_token), 200,
       cond=lambda x: len(x.get("changes", [])) > 0, boundary=True)

    # 长轮询唤醒：挂起 wait=8，期间推送一条变更应立即返回
    grp("长轮询 wait 期间新变更立即唤醒")
    holder = {}

    def long_poll():
        t = time.monotonic()
        s2, b2, _ = v1("GET", f"/api/v1/master/changes?since={latest}&wait=8", man_token)
        holder["elapsed"] = time.monotonic() - t
        holder["body"] = b2
        holder["status"] = s2

    th = threading.Thread(target=long_poll, daemon=True)
    th.start()
    time.sleep(0.8)
    hub_admin.post("/api/mes/products", {"code": "BB-WAKE", "name": "唤醒产品"})
    th.join(15)
    ok = (holder.get("status") == 200 and holder.get("elapsed", 99) < 6
          and any(c.get("key") == "BB-WAKE" for c in (holder.get("body") or {}).get("changes", [])))
    chk("长轮询 wait 期间有新变更立即唤醒", ok, "200 且 <6s 返回含 BB-WAKE 的变更",
        f"status={holder.get('status')} elapsed={holder.get('elapsed', -1):.2f}s", boundary=True)

    # ---- 终端下行同步 ----
    grp("终端 sync-now 下行：游标追上、产品/工站一致")
    sync_now()
    got = poll(lambda: edge_status().get("master_cursor", 0) >= latest and edge_has_product("BB-PROD-1"), 30)
    chk("终端 sync-now 后主数据游标追上 Hub", bool(got), f"master_cursor>={latest} 且本地有 BB-PROD-1",
        f"cursor={edge_status().get('master_cursor')} has={edge_has_product('BB-PROD-1')}")
    items = {i["code"]: i for i in edge_products()}
    chk("终端产品与 Hub 一致（名称）", items.get("BB-PROD-1", {}).get("name") == "黑盒产品一号改",
        "name=黑盒产品一号改", f"name={items.get('BB-PROD-1', {}).get('name')}")
    _, sb, _ = edge_admin.get("/api/mes/stations")
    chk("终端工站同步到位", any(i.get("code") == "BB-MAN-01" for i in sb.get("items", [])),
        "含 BB-MAN-01", f"items={[i.get('code') for i in sb.get('items', [])][:10]}")

    grp("终端本地产品自动推送到 Hub")
    st("终端建本地产品 → 201", edge_admin.post("/api/mes/products", {"code": "BB-LOCAL-1", "name": "终端本地产品"}), 201)
    got = poll(lambda: hub_has("products", "BB-LOCAL-1"), 30)
    chk("终端本地产品自动推送到 Hub", bool(got), "Hub 主数据含 BB-LOCAL-1", f"hub products={[p.get('code') for p in hub_master().get('products', [])][:12]}")

    # ---- 冲突：停同步→本地改→Hub 改→恢复同步→409→冲突列表 ----
    def remote_name(entry):
        remote = entry.get("remote") or {}
        return remote.get("name") or (remote.get("payload") or {}).get("name")

    def discard_all_conflicts():
        for _ in range(6):
            _, lst, _ = edge_admin.get("/api/hub/conflicts")
            if not isinstance(lst, list) or not lst:
                return
            for c in lst:
                edge_admin.post(f"/api/hub/conflicts/{c['id']}/resolve", {"action": "discard"})

    grp("版本冲突进入列表、远端覆盖本地")
    edge_admin.put("/api/hub/config", {"enabled": False})
    edge_admin.put("/api/mes/products/BB-PROD-1", {"name": "终端改名"})
    hub_admin.put("/api/mes/products/BB-PROD-1", {"name": "Hub改名"})
    edge_admin.put("/api/hub/config", {"enabled": True})
    sync_now()
    got = poll(lambda: edge_status().get("conflicts", 0) >= 1 and edge_status().get("pending_total", 1) == 0, 30)
    chk("版本冲突进入终端冲突列表", bool(got), "conflicts>=1 且推送队列已处理", f"conflicts={edge_status().get('conflicts')} pending={edge_status().get('pending_total')}")
    s, b, _ = edge_admin.get("/api/hub/conflicts")
    entry = next((c for c in b if c.get("key") == "BB-PROD-1"), None) if isinstance(b, list) else None
    st("冲突列表含本地/远端载荷", (s, b, _), 200,
       cond=lambda x: entry is not None and entry["local"].get("name") == "终端改名" and remote_name(entry) == "Hub改名")
    items = {i["code"]: i for i in edge_products()}
    chk("冲突后服务端内容覆盖本地", items.get("BB-PROD-1", {}).get("name") == "Hub改名",
        "name=Hub改名", f"name={items.get('BB-PROD-1', {}).get('name')}")
    grp("fork 处理冲突生成 FORK2 副本")
    if entry:
        st("fork 处理冲突 → 200", edge_admin.post(f"/api/hub/conflicts/{entry['id']}/resolve", {"action": "fork"}), 200)
        chk("fork 生成副本 BB-PROD-1-FORK2", edge_has_product("BB-PROD-1-FORK2"), "本地存在 BB-PROD-1-FORK2",
            f"codes={[i.get('code') for i in edge_products()][:15]}")
    else:
        chk("出现 BB-PROD-1 冲突条目", False, "冲突列表含 BB-PROD-1", "未找到冲突条目")
    discard_all_conflicts()
    # 第二个冲突 → discard
    grp("discard 处理冲突并清零")
    edge_admin.put("/api/hub/config", {"enabled": False})
    edge_admin.put("/api/mes/products/BB-LOCAL-1", {"name": "终端改LOCAL"})
    hub_admin.put("/api/mes/products/BB-LOCAL-1", {"name": "Hub改LOCAL"})
    edge_admin.put("/api/hub/config", {"enabled": True})
    sync_now()
    got = poll(lambda: edge_status().get("conflicts", 0) >= 1 and edge_status().get("pending_total", 1) == 0, 30)
    s, b, _ = edge_admin.get("/api/hub/conflicts")
    entry2 = next((c for c in b if c.get("key") == "BB-LOCAL-1"), None) if isinstance(b, list) else None
    if entry2:
        st("discard 处理冲突 → 200", edge_admin.post(f"/api/hub/conflicts/{entry2['id']}/resolve", {"action": "discard"}), 200)
        discard_all_conflicts()
        chk("discard 后冲突清零", edge_status().get("conflicts", 0) == 0, "conflicts=0", f"conflicts={edge_status().get('conflicts')}")
    else:
        chk("discard 处理冲突 → 200", False, "出现 BB-LOCAL-1 冲突", f"conflicts body={json.dumps(b, ensure_ascii=False)[:200]}")

    # ---- 删除下行 ----
    grp("Hub 新增/删除产品下行到终端")
    hub_admin.post("/api/mes/products", {"code": "BB-DEL-1", "name": "待删产品"})
    got = poll(lambda: edge_has_product("BB-DEL-1"), 30)
    chk("新产品下行到终端", bool(got), "终端含 BB-DEL-1", "超时未同步")
    hub_admin.delete("/api/mes/products/BB-DEL-1")
    got = poll(lambda: not edge_has_product("BB-DEL-1"), 30)
    chk("Hub 删除产品下行到终端", bool(got), "终端不再含 BB-DEL-1", "仍存在")


def phase_errors_backfill():
    grp("模拟器主数据同步（products+stations）")
    st("终端同步模拟器主数据（products+stations）", edge_admin.post("/api/mes/sync", {"target": "both"}), 200)
    chk("模拟器产品 DEMO-100 进入本地", edge_has_product("DEMO-100"), "本地含 DEMO-100", "未找到")
    grp("绑定 MES 产品的流程推送被拒、记入错误列表")
    definition = {
        "schema_version": 1, "name": "BB错误流程", "product_model": "DEMO-100", "station_code": "",
        "steps": [{"id": "s1", "name": "自检", "protocol": "simulator", "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
                   "actions": [{"type": "request", "data": "AT+SELFTEST?", "encoding": "text", "save_as": "r"},
                               {"type": "assert", "actual": "${r}", "operator": "equals", "expected": "PASS"}]}],
    }
    s, b, _ = edge_admin.post("/api/scripts", {"definition": definition})
    st("终端建绑定 MES 产品的流程 → 201", (s, b, _), 201)
    got = poll(lambda: edge_status().get("errors", 0) >= 1, 30)
    chk("推送被 Hub 拒绝记入错误列表", bool(got), "errors>=1（Hub 无 DEMO-100 产品）", f"errors={edge_status().get('errors')}")
    s, b, _ = edge_admin.get("/api/hub/errors")
    err = b[0] if isinstance(b, list) and b else None
    st("错误列表含产品缺失原因", (s, b, _), 200, cond=lambda x: err is not None and "DEMO-100" in str(err.get("message", "")))
    grp("Hub 补建产品后重试错误解决、流程到达 Hub")
    st("Hub 补建 DEMO-100 产品", hub_admin.post("/api/mes/products", {"code": "DEMO-100", "name": "仿真演示产品"}), 201)
    if err:
        st("重试该错误 → 200", edge_admin.post(f"/api/hub/errors/{err['id']}/retry"), 200)
        got = poll(lambda: edge_status().get("errors", 0) == 0, 30)
        chk("重试后错误解决", bool(got), "errors=0", f"errors={edge_status().get('errors')}")
        got = poll(lambda: any(f.get("name") == "BB错误流程" for f in hub_master().get("flows", [])), 30)
        chk("重试后流程到达 Hub", bool(got), "Hub flows 含 BB错误流程", "未找到")

    grp("backfill 全量上传（含 MES 来源产品/工站）")
    s, b, _ = edge_admin.post("/api/hub/backfill")
    st("backfill 首次全量上传排队", (s, b, _), 200,
       cond=lambda x: x.get("products", 0) >= 25 and x.get("stations", 0) >= 20 and x.get("flows", 0) >= 1)
    got = poll(lambda: hub_has("products", "SIM-200"), 60)
    chk("backfill 把 MES 来源产品也推上 Hub", bool(got), "Hub 含 SIM-200", "未找到")

    # ---- 真实仿真测试跑两条，验证自动上行 ----
    grp("终端建运行产品与仿真流程")
    st("终端建运行用产品 BB-RUN-P", edge_admin.post("/api/mes/products", {"code": "BB-RUN-P", "name": "运行产品"}), 201)
    run_def = {
        "schema_version": 1, "name": "BB整机测试", "product_model": "BB-RUN-P", "station_code": "",
        "steps": [
            {"id": "sn", "name": "SN绑定", "protocol": "simulator", "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+SN?", "encoding": "text", "save_as": "dsn"},
                         {"type": "assert", "actual": "${dsn}", "operator": "equals", "expected": "${sn}"}]},
            {"id": "volt", "name": "电压", "protocol": "simulator", "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
             "actions": [{"type": "request", "data": "AT+VOLTAGE?", "encoding": "text", "save_as": "v"},
                         {"type": "assert", "actual": "${v}", "operator": "between", "expected": [11.5, 12.5]}]},
        ],
    }
    s, b, _ = edge_admin.post("/api/scripts", {"definition": run_def})
    st("终端建运行流程 → 201", (s, b, _), 201)
    script_id = b.get("id") if isinstance(b, dict) else None
    sns = []
    for i in range(2):
        grp(f"仿真测试 #{i + 1}：扫码预检/启动/完成 PASS")
        sn = unique_sn()
        sns.append(sn)
        s, b, _ = edge_admin.post("/api/test-runs/scan", {"sn": sn, "script_id": script_id, "station": "BB-EDGE-01"})
        st(f"扫码预检放行 #{i + 1}", (s, b, _), 200, cond=lambda x: x.get("can_start") is True)
        s, b, _ = edge_admin.post("/api/test-runs", {"sn": sn, "script_id": script_id, "station": "BB-EDGE-01"})
        ok = s == 201 and isinstance(b, dict) and b.get("id")
        chk(f"开始测试 #{i + 1} → 201", ok, "201 且返回运行 id", f"HTTP {s} body={json.dumps(b, ensure_ascii=False)[:150]}")
        if ok:
            state = edge_admin.wait_run(b["id"], timeout=60)
            chk(f"仿真测试 #{i + 1} 完成且 PASS", state.get("status") == "PASS", "status=PASS", f"status={state.get('status')}")
    grp("两条运行报告自动上行到 Hub")
    got = poll(lambda: (hub_admin.get("/api/hub/reports?station=BB-EDGE-01")[1] or {}).get("total", 0) >= 2, 40)
    chk("两条运行报告自动上行到 Hub", bool(got), "Hub reports(station=BB-EDGE-01).total>=2",
        f"total={(hub_admin.get('/api/hub/reports?station=BB-EDGE-01')[1] or {}).get('total')}")

    grp("backfill-data 全量补传与幂等")
    before = (hub_admin.get("/api/hub/reports?station=BB-EDGE-01")[1] or {}).get("total", 0)
    s, b, _ = edge_admin.post("/api/hub/backfill-data", {})
    st("backfill-data 全量补传排队 >=2", (s, b, _), 200, cond=lambda x: x.get("reports", 0) >= 2)
    poll(lambda: edge_status().get("pending_total", 1) == 0, 40)
    after = (hub_admin.get("/api/hub/reports?station=BB-EDGE-01")[1] or {}).get("total", 0)
    chk("补传幂等：Hub 报告数不增", after == before, f"total={before}", f"total={after}")
    grp("backfill-data 日期边界：非法格式 422、until<since 排队 0")
    st("backfill-data since 非法格式 → 422", edge_admin.post("/api/hub/backfill-data", {"since": "2026/12/12"}), 422, boundary=True)
    st("backfill-data until 非法日期 → 422", edge_admin.post("/api/hub/backfill-data", {"until": "2026-13-99"}), 422, boundary=True)
    today = datetime.now().strftime("%Y-%m-%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    st("backfill-data until<since → reports=0", edge_admin.post("/api/hub/backfill-data", {"since": today, "until": yesterday}), 200,
       cond=lambda x: x.get("reports", -1) == 0, boundary=True)

    # ---- Hub 停机 → 错误记录 → 恢复 → 重试成功 ----
    grp("Hub 停机：错误记录、数据积压、连接 502")
    st("停机前终端建本地产品 BB-OFFLINE-1", edge_admin.post("/api/mes/products", {"code": "BB-OFFLINE-1", "name": "断网产品"}), 201)
    hub.terminate()
    sync_now()
    got = poll(lambda: edge_status().get("last_error") and edge_status().get("pending_total", 0) >= 1, 30)
    chk("Hub 停机：sync-now 记录错误且数据积压", bool(got), "last_error 非空且 pending>=1",
        f"last_error={edge_status().get('last_error')!r} pending={edge_status().get('pending_total')}")
    st("Hub 停机时测试连接 → 502", edge_admin.post("/api/hub/test"), 502)
    grp("Hub 恢复：重启、积压清空、补推、错误清除")
    chk("Hub 重启成功", hub.restart(), "health 200", "重启失败")
    hub_admin.login("admin", "admin123")
    sync_now()
    got = poll(lambda: edge_status().get("pending_total", 1) == 0, 90, 1.0)
    chk("Hub 恢复后积压自动重试清空", bool(got), "pending_total=0", f"pending={edge_status().get('pending_total')} last_error={edge_status().get('last_error')!r}")
    got = poll(lambda: hub_has("products", "BB-OFFLINE-1"), 30)
    chk("断网期间产品补推到 Hub", bool(got), "Hub 含 BB-OFFLINE-1", "未找到")
    chk("恢复后 last_error 清空", edge_status().get("last_error", "x") == "", "last_error=''", f"last_error={edge_status().get('last_error')!r}")


def phase_live_overview():
    grp("有数据后 overview 计数正确")
    s, b, _ = hub_admin.get("/api/hub/overview")
    st("有数据后 overview 计数正确", (s, b, _), 200,
       cond=lambda x: x.get("devices", {}).get("total", 0) >= 3 and x.get("reports", {}).get("count", 0) >= 2
       and x.get("runs", 0) >= 3 and x.get("master", {}).get("products", 0) > 0 and x.get("master", {}).get("latest_revision", 0) > 0,
       desc="devices>=3,reports>=2,runs>=3,master>0")
    # 给 BB-MAN-01 第一台发一个在测心跳，验证实时看板（同工站第二台没在测，按 device_id 认行）
    grp("live 实时状态与汇总一致")
    v1("POST", "/api/v1/status", man_token,
       {"device_id": MAN_DEV, "master_cursor": 0,
        "run": {"run_id": "bb-live-2", "sn": "BB-LIVE-SN", "product_model": "BB-PROD-1", "total": 4, "done": 2, "passed": 2, "failed": 0, "elapsed_ms": 2000}})
    s, b, _ = hub_admin.get("/api/hub/live")
    man = next((t for t in b.get("terminals", []) if t.get("device_id") == MAN_DEV), {}) if isinstance(b, dict) else {}
    edge_t = next((t for t in b.get("terminals", []) if t.get("station_code") == "BB-EDGE-01"), {}) if isinstance(b, dict) else {}
    st("live：BB-MAN-01 在测且汇总一致", (s, b, _), 200,
       cond=lambda x: man.get("state") == "testing" and x.get("summary", {}).get("total") == len(x.get("terminals", []))
       and x.get("summary", {}).get("testing", 0) >= 1)
    chk("live：终端 BB-EDGE-01 在线", edge_t.get("online") is True, "online=true", f"online={edge_t.get('online')} state={edge_t.get('state')}")
    grp("batches 多类批次与 limit 边界")
    s, b, _ = hub_admin.get("/api/hub/batches")
    kinds = {row.get("kind") for row in b} if isinstance(b, list) else set()
    st("batches 含多类上行批次", (s, b, _), 200, cond=lambda x: isinstance(x, list) and len(x) > 0 and "run" in kinds and len(kinds) >= 3,
       desc=f"kinds={sorted(kinds)}")
    st("batches limit=0 → 422", hub_admin.get("/api/hub/batches?limit=0"), 422, boundary=True)
    st("batches limit=201 → 422", hub_admin.get("/api/hub/batches?limit=201"), 422, boundary=True)
    grp("报告过滤与 limit 边界、未登录 401")
    st("报告按 PASS 过滤", hub_admin.get("/api/hub/reports?status=PASS"), 200, cond=lambda x: x.get("total", 0) >= 2)
    st("报告 limit=0 → 422", hub_admin.get("/api/hub/reports?limit=0"), 422, boundary=True)
    st("overview 未登录 → 401", anon.get("/api/hub/overview"), 401)


def phase_firmware():
    grp("固件上传与名称/空文件边界")
    content = (b"BB-FIRMWARE-CONTENT-0123456789-ABCDEF\n" * 64)
    sha = hashlib.sha256(content).hexdigest()
    s, b, _ = hub_admin.post("/api/firmware/upload?name=bb-fw.bin&version=1.0.0", raw_body=content, content_type="application/octet-stream")
    st("上传固件（原始字节+查询参数）→ 201", (s, b, _), 201, cond=lambda x: x.get("firmware", {}).get("sha256") == sha and x.get("size") == len(content))
    st("上传空固件 → 422", hub_admin.post("/api/firmware/upload?name=bb-empty.bin&version=1.0.0", raw_body=b"", content_type="application/octet-stream"), 422, boundary=True)
    st("固件名以点开头 → 422", hub_admin.post("/api/firmware/upload?name=.bad&version=1.0.0", raw_body=b"x", content_type="application/octet-stream"), 422, boundary=True)
    st("固件名 121 字符 → 422", hub_admin.post(f"/api/firmware/upload?name={'f' * 121}.bin&version=1.0.0", raw_body=b"x", content_type="application/octet-stream"), 422, boundary=True)

    grp("v1 下载固件内容哈希一致与 401/404")
    s, b, h = v1("GET", "/api/v1/firmware/bb-fw.bin/download", man_token)
    h = {k.lower(): v for k, v in (h or {}).items()}  # uvicorn 响应头为小写
    ok = s == 200 and b == content.decode() and h.get("x-firmware-sha256") == sha and str(h.get("x-firmware-size")) == str(len(content))
    chk("设备下载固件内容与哈希一致", ok, "200 且内容/sha256/size 一致", f"HTTP {s} len={len(b) if isinstance(b, str) else '?'} sha={h.get('x-firmware-sha256')}")
    st("无 token 下载固件 → 401", v1("GET", "/api/v1/firmware/bb-fw.bin/download", None), 401)
    st("下载不存在的固件 → 404", v1("GET", "/api/v1/firmware/no-such.bin/download", man_token), 404)
    grp("固件 verify 与终端自动同步下载")
    st("固件校验 verify → 200", hub_admin.post("/api/firmware/bb-fw.bin/verify"), 200, cond=lambda x: x.get("ok") is True)

    got = poll(lambda: "bb-fw.bin" in json.dumps(edge_admin.get("/api/firmware")[1] or {}, ensure_ascii=False), 40)
    chk("终端自动同步下载固件", bool(got), "终端固件列表含 bb-fw.bin", "未同步到")
    grp("固件删除下行到终端")
    st("Hub 删除固件 → 200", hub_admin.delete("/api/firmware/bb-fw.bin"), 200)
    got = poll(lambda: "bb-fw.bin" not in json.dumps(edge_admin.get("/api/firmware")[1] or {}, ensure_ascii=False), 40)
    chk("固件删除下行到终端", bool(got), "终端固件列表不再含 bb-fw.bin", "仍存在")


def phase_uplink():
    grp("未配置云端 uplink：状态可读、测试/启用 422 不崩溃")
    st("未配置云端时读 uplink 状态", hub_admin.get("/api/hub/uplink"), 200, cond=lambda x: x.get("config", {}).get("enabled") is False)
    st("未配置云端时测试连接 → 422（不崩溃）", hub_admin.post("/api/hub/uplink/test"), 422)
    st("启用 uplink 但缺地址/token → 422", hub_admin.put("/api/hub/uplink/config", {"enabled": True}), 422)
    st("uplink 状态仍正常可读", hub_admin.get("/api/hub/uplink"), 200)


def phase_throttle(enroll_code: str):
    grp("接入码节流：成功重置后 8 次失败封锁 429")
    # 先用一次成功接入清掉本 IP 之前的计失败次数（窗口 600s 内累计已达 5 次）
    st("节流测试前成功接入重置计数", hub_admin.post("/api/v1/enroll",
       {"code": enroll_code, "station_code": "BB-THR-OK", "device_id": "bbthro01"}), 200)
    # 接入节流：同一 IP 连续 8 次计失败后封锁（放在所有接入相关测试之后）
    codes = [hub_admin.post("/api/v1/enroll", {"code": "BAD-CODE-X", "station_code": f"BB-THR-{i}", "device_id": f"bbthr00{i}"})[0] for i in range(8)]
    chk("错误接入码 8 次均 403（未提前封锁）", all(c == 403 for c in codes), "8x403", f"codes={codes}", boundary=True)
    s, b, h = hub_admin.post("/api/v1/enroll", {"code": "BAD-CODE-X", "station_code": "BB-THR-9", "device_id": "bbthr009"})
    st("第 9 次错误接入码 → 429 节流", (s, b, h), 429, boundary=True)
    # 登录节流：独立用户名，避免影响其他账号
    grp("登录节流：8 次失败后 429")
    codes = [hub_admin.login("bb-lock-user", "wrongpass1")[0] for _ in range(8)]
    chk("不存在用户错密码 8 次均 401", all(c == 401 for c in codes), "8x401", f"codes={codes}", boundary=True)
    st("第 9 次登录 → 429 节流", hub_admin.login("bb-lock-user", "wrongpass1"), 429, boundary=True)


def main():
    t0 = time.monotonic()
    try:
        phase0_setup()
        phase_accounts()
        code = phase_enrollment()
        phase_terminal_chain(code)
        phase_v1()
        phase_master()
        phase_errors_backfill()
        phase_live_overview()
        phase_firmware()
        phase_uplink()
        phase_throttle(code)
        flush_grp()
    except Exception as exc:  # noqa: BLE001 - 驱动异常也要记录
        import traceback
        traceback.print_exc()
        flush_grp()
        chk("驱动脚本异常中断", False, "全部用例执行完成", f"{type(exc).__name__}: {exc}")
    finally:
        try:
            edge.stop()
        finally:
            hub.stop()
    # ---- 汇总 ----
    cases = [json.loads(line) for line in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    failed = sum(1 for c in cases if c["status"] == "FAIL")
    boundary = sum(1 for c in cases if c.get("boundary"))
    hits = [json.loads(line) for line in (RESULTS_DIR / f"hits_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    hub_hits = {h["hit"] for h in hits if h.get("table") == "hub" and h.get("hit")}
    main_hits = {h["hit"] for h in hits if h.get("table") == "main" and h.get("hit")}
    print("\n========== 汇总 ==========")
    print(f"用例 {len(cases)} | PASS {passed} | FAIL {failed} | 边界 {boundary} | 耗时 {time.monotonic() - t0:.0f}s")
    print(f"命中接口：Hub {len(hub_hits)} 个，终端 {len(main_hits)} 个")
    for c in cases:
        if c["status"] == "FAIL":
            print(f"FAIL {c['id']} {c['title']} | 期望 {c['expected']} | 实际 {c['actual']}")
            if c.get("bug"):
                print(f"  BUG {c['bug']['summary']} | {c['bug']['root_cause']} | {c['bug']['location']} | 严重度 {c['bug']['severity']}")


if __name__ == "__main__":
    main()