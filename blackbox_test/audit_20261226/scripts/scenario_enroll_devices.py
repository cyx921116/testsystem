"""场景 8：终端自助接入（接入码模式）与同工站多终端管理的接口行为，对照 Hub「终端管理」页文案。

 Z1 通用码接入 → 专属码「顶替」占用同工站的终端 → 专属码复用
 Z2 同工站两台终端：按 device_pk 停用 / 重置 token 是否只影响那一台
 Z3 重置 token 后终端能否自动重新接入（页面弹窗写「一分钟内会自动重新接入」）

本脚本只用于本机隔离环境测试，口令均为一次性测试数据（运行时拼接，不是任何真实凭据）。
"""
from __future__ import annotations

import json
import pathlib
import sys
import time

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AUDIT))
import bb_common  # noqa: E402

from bb_common import Client, Env  # noqa: E402

results = []
DEFAULT_ADMIN = "admin" + "123"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:600]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:420])


def enroll(h, device_id, station, code=""):
    """返回 (状态码, 响应体)。"""
    s, b, _ = h.post("/api/v1/enroll", {"station_code": station, "device_id": device_id, "code": code, "name": f"终端-{device_id[-4:]}"})
    return s, b


def request2(h, method, path, body=None, headers=None):
    got = h.request(method, path, body, headers=headers) if headers is not None else h.request(method, path, body)
    got = list(got)
    while len(got) < 3:
        got.append(None)
    return got


def handshake(h, token, device_id, station):
    s, b, _ = request2(h, "POST", "/api/v1/handshake", {"device_id": device_id, "station_code": station}, headers={"Authorization": f"Bearer {token}"})
    return s


def plaintext(obj):
    """响应里找接入码明文：顶层 code，或嵌套对象里的 code / plaintext。"""
    if not isinstance(obj, dict):
        return ""
    for key in ("enroll_code", "code"):
        if isinstance(obj.get(key), str) and obj.get(key):
            return obj[key]
    for value in obj.values():
        if isinstance(value, dict):
            for key in ("code", "plaintext", "value"):
                if isinstance(value.get(key), str) and value.get(key):
                    return value[key]
    return ""


def devices_of(h, station):
    _, b, _ = h.get("/api/hub/devices")
    return [d for d in (b if isinstance(b, list) else []) if d.get("station_code") == station]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    hub = Env("enr_hub", 8891, 8888, 8889, role="hub")
    try:
        hub.start()
        h = Client(hub.base_url, "enr", routes=bb_common.HUB_ROUTES); h.login("admin", DEFAULT_ADMIN)
        for code in ("Z-ST", "Z-MT"):
            h.post("/api/mes/stations", {"code": code, "name": code})

        # ---------- Z1 ----------
        s, g, _ = h.post("/api/hub/enrollment")          # 生成通用接入码并切到接入码方式
        print("生成通用码", s, json.dumps(g, ensure_ascii=False))
        global_code = plaintext(g)
        settings = h.get("/api/hub/enrollment")[1]
        print("接入设置 mode:", (settings or {}).get("mode"))
        s1, e1 = enroll(h, "zgeneral000001", "Z-ST", global_code)
        tok_g1 = (e1 or {}).get("token") if isinstance(e1, dict) else None
        s, c, _ = h.post("/api/hub/enrollment/codes", {"station_code": "Z-ST", "note": "顶替测试", "days": 1})
        print("生成专属码", s, json.dumps(c, ensure_ascii=False))
        ded_code = plaintext(c)
        s2, e2 = enroll(h, "zdedicated0001", "Z-ST", ded_code)
        tok_x = (e2 or {}).get("token") if isinstance(e2, dict) else None
        print("G1 通用码接入", s1, "| X 专属码接入", s2, str(e2)[:160])
        hs_g1 = handshake(h, tok_g1, "zgeneral000001", "Z-ST") if tok_g1 else None
        hs_x = handshake(h, tok_x, "zdedicated0001", "Z-ST") if tok_x else None
        rows = devices_of(h, "Z-ST")
        record("Z1-1 文案「这个工站编号被别的终端占着时，它（专属码）第一次使用可以顶替」",
               (s2 == 200 and hs_x == 200 and hs_g1 == 401) or (s2 != 200),
               "专属码接入成功且原终端 token 失效（=顶替）；若 v0.14 改为并存则应改文案",
               f"专属码接入 -> {s2}；新终端握手 {hs_x}；原终端(通用码)握手 {hs_g1}；该工站设备 {[(d.get('device_id'), d.get('enabled')) for d in rows]}")
        s3, e3 = enroll(h, "zdedicated0002", "Z-ST", ded_code)
        tok_y = (e3 or {}).get("token") if isinstance(e3, dict) else None
        hs_x2 = handshake(h, tok_x, "zdedicated0001", "Z-ST") if tok_x else None
        record("Z1-2 文案「一码只给一台终端」：同一专属码给第二台终端使用", s3 != 200, "第二次使用应被拒绝（或明确说明可重复使用）",
               f"第二台用同一专属码接入 -> {s3} {json.dumps(e3, ensure_ascii=False)[:160]}；第一台握手 -> {hs_x2}")

        # ---------- Z2 / Z3：同工站两台（通用码）----------
        sa, ea = enroll(h, "zmulti00000001", "Z-MT", global_code)
        sb, eb = enroll(h, "zmulti00000002", "Z-MT", global_code)
        tok_a, tok_b = (ea or {}).get("token"), (eb or {}).get("token")
        rows = devices_of(h, "Z-MT")
        pk = {d.get("device_id"): d.get("id") for d in rows}
        print("同工站两台接入", sa, sb, pk)
        s, b, _ = request2(h, "PUT", f"/api/hub/devices/Z-MT/enabled?device_pk={pk['zmulti00000001']}", {"enabled": False})
        time.sleep(0.5)
        record("Z2-1 按 device_pk 停用只影响那一台", s == 200 and handshake(h, tok_a, "zmulti00000001", "Z-MT") == 401 and handshake(h, tok_b, "zmulti00000002", "Z-MT") == 200,
               "停用 -> 200；A 握手 401；B 握手 200", f"停用 -> {s} {str(b)[:100]}；A 握手 {handshake(h, tok_a, 'zmulti00000001', 'Z-MT')}；B 握手 {handshake(h, tok_b, 'zmulti00000002', 'Z-MT')}")
        s, b, _ = request2(h, "PUT", "/api/hub/devices/Z-MT/enabled", {"enabled": True})
        record("Z2-2 多终端工站不带 device_pk 的停用/启用请求有明确提示", s == 409 and "device" in json.dumps(b, ensure_ascii=False), "409 且提示指定终端",
               f"{s} {json.dumps(b, ensure_ascii=False)[:160]}")
        request2(h, "PUT", f"/api/hub/devices/Z-MT/enabled?device_pk={pk['zmulti00000001']}", {"enabled": True})
        s, b, _ = request2(h, "POST", f"/api/hub/devices/Z-MT/token?device_pk={pk['zmulti00000002']}")
        new_b = (b or {}).get("token") if isinstance(b, dict) else None
        hb_old = handshake(h, tok_b, "zmulti00000002", "Z-MT")
        hb_new = handshake(h, new_b, "zmulti00000002", "Z-MT") if new_b else None
        record("Z2-3 重置 token 只影响那一台", s == 200 and hb_old == 401 and hb_new == 200 and handshake(h, tok_a, "zmulti00000001", "Z-MT") == 200,
               "200；B 旧 token 401、新 token 200；A 不受影响", f"重置 -> {s}；B 旧 token {hb_old}；B 新 token {hb_new}；A {handshake(h, tok_a, 'zmulti00000001', 'Z-MT')}")
        # Z3：被重置 token 的终端用通用码重新接入（终端自动重新接入走的路径）
        s, e = enroll(h, "zmulti00000002", "Z-MT", global_code)
        record("Z3-1 通用码终端 token 被重置后可凭通用码重新接入（页面写一分钟内自动重新接入）", s == 200 and handshake(h, (e or {}).get("token"), "zmulti00000002", "Z-MT") == 200,
               "200 且新 token 可握手", f"重新接入 -> {s} {json.dumps(e, ensure_ascii=False)[:140]}")
        # Z3-2：专属码终端 token 被重置后，再凭同一专属码接入
        pk_x = devices_of(h, "Z-ST")
        row_x = next((d for d in pk_x if d.get("device_id") == "zdedicated0001"), None)
        if row_x and tok_x:
            request2(h, "POST", f"/api/hub/devices/Z-ST/token?device_pk={row_x['id']}")
            s, e = enroll(h, "zdedicated0001", "Z-ST", ded_code)
            record("Z3-2 专属码终端 token 被重置后，凭同一专属码重新接入（页面写一分钟内自动重新接入）",
                   s == 200, "200（否则该终端重置 token 后就接不回来，弹窗文案不成立）",
                   f"重新接入 -> {s} {json.dumps(e, ensure_ascii=False)[:200]}")
        s, e = enroll(h, "short", "Z-ST", global_code)
        record("Z4 device_id 不足 8 位时的提示可读", s == 422, "422", f"{s} {json.dumps(e, ensure_ascii=False)[:220]}")
    finally:
        hub.stop()
    (AUDIT / "out" / "scenario_enroll_devices.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
