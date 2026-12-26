"""对三角色的全部 GET 接口逐个调用，抓取真实响应（路径参数自动代入各隔离实例里的真实数据）。

输出 out/captures.json：{role: {"GET /api/x/{id}": [{instance, url, status, body|error, sample}]}}。
只发 GET（只读），不改动数据。
"""
from __future__ import annotations

import http.cookiejar
import json
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

AUDIT = pathlib.Path(__file__).resolve().parent.parent
OUT = AUDIT / "out"
PIDS = json.loads((OUT / "dyn_pids.json").read_text(encoding="utf-8"))
SPECS = {role: json.loads((OUT / f"openapi_{role}.json").read_text(encoding="utf-8")) for role in ("terminal", "hub", "cloud")}
METHODS = ("get", "post", "put", "patch", "delete")
TEXT_OK = re.compile(r"\.(csv|json)$")


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, path: str):
        req = urllib.request.Request(self.base + path, method="GET")
        try:
            with self.opener.open(req, timeout=30) as resp:
                status, raw, ctype = resp.status, resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            status, raw, ctype = exc.code, exc.read(), exc.headers.get("Content-Type", "")
        except (urllib.error.URLError, OSError) as exc:
            return 0, {"error": f"{type(exc).__name__}: {exc}"}, ""
        text = raw.decode("utf-8", errors="replace")
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = {"_text": text[:300]}
        return status, body, ctype

    def login(self, username="admin", password="admin123"):
        req = urllib.request.Request(self.base + "/api/auth/login", data=json.dumps({"username": username, "password": password}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code


def dig(obj, path: str):
    """按 'items[*].id' 这样的路径取全部匹配值。"""
    if obj is None:
        return []
    cur = [obj]
    for part in path.split("."):
        nxt = []
        for item in cur:
            m = re.fullmatch(r"(\w+)\[\*\]", part)
            if m:
                seq = item.get(m.group(1)) if isinstance(item, dict) else None
                if isinstance(seq, list):
                    nxt.extend(seq)
            elif isinstance(item, dict):
                v = item.get(part)
                if isinstance(v, list):
                    nxt.extend(v)
                else:
                    nxt.append(v)
            elif isinstance(item, list):
                nxt.extend(x.get(part) if isinstance(x, dict) else None for x in item)
        cur = nxt
    return [v for v in cur if isinstance(v, (str, int)) and not isinstance(v, bool) and v != ""]


# 取样规则：(参数名, 路径正则或 None) -> [(列表接口, 取值路径, 取第几个的筛选键值可选)]
RULES = [
    ("script_id", r"/api/scripts", [("/api/scripts?include=definition", "items[*].id"), ("/api/scripts", "items[*].id")]),
    ("report_id", r"/api/reports", [("/api/reports?deleted=true&limit=5", "items[*].id"), ("/api/reports?limit=5", "items[*].id")]),
    ("report_no", r"/api/reports", [("/api/reports?limit=5", "items[*].report_no"), ("/api/reports?deleted=true&limit=5", "items[*].report_no")]),
    ("run_id", r"/api/test-runs", [("/api/test-runs?limit=5", "items[*].id"), ("/api/test-runs/active", "$[*].id")]),
    ("job_id", r"/api/aging", [("/api/aging/jobs", "items[*].id")]),
    ("job_id", r"/api/flash-jobs", [("/api/flash-jobs?limit=5", "items[*].id")]),
    ("channel_no", r"/api/aging", [("/api/aging/jobs", "items[*].channels[*].channel_no")]),
    ("cycle_id", r"/api/aging", [("/api/aging/jobs", "items[*].id@@cycles")]),
    ("record_id", r"/api/flash-records", [("/api/flash-records?limit=5", "items[*].id")]),
    ("entry_id", r"/api/firmware", [("/api/firmware", "items[*].id")]),
    ("name", r"/api/firmware", [("/api/firmware", "items[*].name")]),
    ("name", r"/api/comm-items", [("/api/comm-items", "items[*].name")]),
    ("name", r"/api/protocols", [("/api/protocols", "items[*].name")]),
    ("username", r"/api/auth", [("/api/auth/users", "items[*].username")]),
    ("id", r"/api/hub/conflicts", [("/api/hub/conflicts", "items[*].id")]),
    ("id", r"/api/hub/errors", [("/api/hub/errors", "items[*].id")]),
    ("error_id", None, [("/api/hub/errors", "items[*].id"), ("/api/hub/uplink/errors", "items[*].id")]),
    ("item_id", None, [("/api/hub/uplink/errors", "items[*].id")]),
    ("station_code", None, [("/api/hub/devices", "items[*].station_code"), ("/api/mes/stations", "items[*].code")]),
    ("device_id", None, [("/api/hub/devices", "items[*].device_id")]),
    ("code", r"/api/mes|/api/hub/sites", [("/api/mes/products", "items[*].code"), ("/api/hub/sites", "items[*].code")]),
    ("site_code", None, [("/api/hub/sites", "items[*].code")]),
    ("sn", r"/api/hub/sn|/api/hub/sn-guard|/api/v1/sn", [("/api/reports?limit=3", "items[*].sn"), ("/api/hub/dashboard", "stations[*].sn")]),
    ("repair_id", None, [("/api/repairs?limit=5", "items[*].id")]),
    ("package_id", None, [("/api/update/packages", "items[*].id"), ("/api/update", "packages[*].id")]),
    ("filename", None, [("/api/reports?limit=3", "items[*].images[*].filename")]),
    ("key", None, []),
    ("version", None, []),
]


def resolve(rule_param, path_re, clients):
    for list_path, dig_path in rule_param:
        suffix = None
        if "@@" in dig_path:
            dig_path, suffix = dig_path.split("@@")
        for role, client in clients:
            status, body, _ = client.call(list_path)
            if status != 200:
                continue
            for value in dig(body, dig_path)[:3]:
                if suffix == "cycles":
                    s2, b2, _ = client.call(f"/api/aging/jobs/{value}/cycles?limit=3")
                    ids = dig(b2, "items[*].id") or dig(b2, "cycles[*].id")
                    if ids:
                        return str(ids[0]), role
                    continue
                return urllib.parse.quote(str(value), safe=""), role
    return None, None


def flatten(obj, prefix="", depth=0, out=None, max_depth=5):
    """把响应摊平成路径集合：数组透明（a[].b → a.b）。"""
    if out is None:
        out = set()
    if depth > max_depth:
        return out
    if isinstance(obj, dict):
        if not obj:
            out.add(prefix or "{}")
        for k, v in obj.items():
            flatten(v, f"{prefix}.{k}" if prefix else k, depth + 1, out, max_depth)
    elif isinstance(obj, list):
        if not obj:
            out.add(prefix or "[]")
        for v in obj[:50]:
            flatten(v, prefix, depth + 1, out, max_depth)
    else:
        out.add(prefix)
    return out


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    clients = {}
    for item in PIDS:
        if not item.get("ready"):
            continue
        c = Client(item["base"])
        code = c.login()
        print(f"[login] {item['name']} {item['role']} -> {code}")
        clients.setdefault(item["role"], []).append((item["name"], c))
    captures = {}
    for role, spec in SPECS.items():
        captures[role] = {}
        ops = sorted((m.upper(), p, op) for p, item in spec["paths"].items() for m, op in item.items() if m == "get")
        for method, path, op in ops:
            if path == "/api/health":
                continue
            samples = {}
            for param in op.get("parameters", []):
                if param.get("in") != "path":
                    continue
                pname = param["name"][1:-1] if param["name"].startswith("{") else param["name"]
                for rule_param, path_re, sources in RULES:
                    if rule_param == pname and (path_re is None or re.search(path_re, path)):
                        value, _ = resolve(sources, path_re, clients.get(role, []))
                        if value:
                            samples[pname] = value
                        break
                pname in samples or samples.setdefault(pname, "0")
            concrete = re.sub(r"\{[^}]+\}", lambda m: samples[m.group(0)[1:-1]], path)
            rows = []
            for iname, client in clients.get(role, []):
                query = {}
                for param in op.get("parameters", []):
                    if param.get("in") == "query" and param.get("required"):
                        query[param["name"]] = samples.get(param["name"], "1") if param["name"] in samples else "1"
                    if param.get("in") == "query" and param["name"] == "site" and "site" in samples:
                        query["site"] = samples["site"]
                url = concrete + ("?" + urllib.parse.urlencode(query) if query else "")
                status, body, ctype = client.call(url)
                row = {"instance": iname, "url": url, "status": status, "ctype": ctype.split(";")[0]}
                if isinstance(body, (dict, list)):
                    text = json.dumps(body, ensure_ascii=False)
                    row["body"] = body if len(text) <= 20000 else {"_truncated": True, "_head": text[:20000], "_len": len(text)}
                    row["paths"] = sorted(flatten(body))
                    row["size"] = len(text)
                else:
                    row["body"] = body
                rows.append(row)
            captures[role][f"{method} {path}"] = rows
            best = max((r["status"] for r in rows), default=0)
            sizes = [r.get("size", 0) for r in rows]
            print(f"[{role}] {method} {path}  samples={samples}  best={best} sizes={sizes}")
    (OUT / "captures.json").write_text(json.dumps(captures, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
