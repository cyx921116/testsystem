"""对三角色的全部 GET 接口逐个调用，抓取真实响应（路径参数按实例各自代入真实数据）。

输出 out/captures.json：{role: {"GET /api/x/{id}": [{instance, url, status, size, body, paths}]}}。
只发 GET（只读，外加登录 POST），不改动数据。
"""
from __future__ import annotations

import http.cookiejar
import json
import pathlib
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request

AUDIT = pathlib.Path(__file__).resolve().parent.parent
OUT = AUDIT / "out"
PIDS = json.loads((OUT / "dyn_pids.json").read_text(encoding="utf-8"))
SPECS = {role: json.loads((OUT / f"openapi_{role}.json").read_text(encoding="utf-8")) for role in ("terminal", "hub", "cloud")}


class Client:
    def __init__(self, base: str, data_dir: pathlib.Path, role: str):
        self.base = base
        self.data_dir = data_dir
        self.role = role
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self._cache: dict[str, object] = {}

    def _request(self, path: str, method: str = "GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "")
        except (urllib.error.URLError, OSError) as exc:
            return 0, f"{type(exc).__name__}: {exc}".encode(), ""

    def login(self):
        return self._request("/api/auth/login", "POST", {"username": "admin", "password": "admin123"})[0]

    def get_json(self, path: str):
        if path in self._cache:
            return self._cache[path]
        status, raw, _ = self._request(path)
        text = raw.decode("utf-8", errors="replace")
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = None
        self._cache[path] = (status, body)
        return status, body

    def db_last_run_id(self):
        """API 给不出运行样例时，只读查本实例数据目录里的库。"""
        path = self.data_dir / "testsystem.db"
        if not path.exists():
            return None
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT id FROM test_runs ORDER BY rowid DESC LIMIT 1").fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()


def dig(obj, path: str):
    """按 'items[*].id' / '$[*].code' / 'a.b' 取全部匹配值；数组自动展开。"""
    cur = [obj]
    for part in path.split("."):
        if part == "$[*]":
            cur = [x for item in cur if isinstance(item, list) for x in item]
            continue
        m = re.fullmatch(r"(\w+)\[\*\]", part)
        key = m.group(1) if m else part
        nxt = []
        for item in cur:
            if isinstance(item, list):
                nxt.extend(x.get(key) if isinstance(x, dict) else None for x in item)
            elif isinstance(item, dict):
                nxt.append(item.get(key))
        cur = nxt
    return [v for v in cur if isinstance(v, (str, int)) and not isinstance(v, bool) and v != ""]


def pick(client: Client, sources):
    """sources: [(列表接口, 取值路径, 过滤字段, 过滤值)]。按顺序在本实例上取样。"""
    for list_path, dig_path, filter_path, filter_value in sources:
        status, body = client.get_json(list_path)
        if status != 200:
            continue
        if filter_path:
            items = body.get("items") if isinstance(body, dict) else body
            if not isinstance(items, list):
                continue
            for row in items:
                if isinstance(row, dict) and row.get(filter_path) == filter_value:
                    value = dig(row, dig_path.split("[*].")[-1])
                    if value:
                        return str(value[0])
            continue
        values = dig(body, dig_path)
        if values:
            return str(values[0])
    return None


def R(p, d, f=None, v=None):
    return (p, d, f, v)


# (参数名, 路径正则或 None, 取样来源)
RULES = [
    ("script_id", r"^/api/scripts", [R("/api/scripts", "$[*].id")]),
    ("report_id", r"^/api/reports", [R("/api/reports?deleted=true&limit=5", "items[*].id"), R("/api/reports?limit=5", "items[*].id")]),
    ("report_no", r"^/api/reports|^/api/hub/reports", [R("/api/reports?limit=5", "items[*].report_no"), R("/api/reports?deleted=true&limit=5", "items[*].report_no")]),
    ("run_id", r"^/api/test-runs", [R("/api/test-runs/active", "$[*].id"), R("/api/test-runs/debug-active", "$[*].id")]),
    ("job_id", r"^/api/aging", [R("/api/aging/jobs", "$[*].id")]),
    ("channel_no", r"^/api/aging", [R("/api/aging/jobs", "$[*].channels[*].channel_no")]),
    ("cycle_id", r"^/api/aging", [R("/api/aging/jobs", "$[*].id")]),
    ("job_id", r"^/api/flash-jobs", [R("/api/flash-jobs?limit=5", "$[*].id")]),
    ("record_id", r"^/api/flash-records/\{record_id\}/log", [R("/api/flash-records?limit=50", "items[*].id", "has_log", True)]),
    ("record_id", r"^/api/flash-records", [R("/api/flash-records?limit=5", "items[*].id")]),
    ("entry_id", r"^/api/firmware", [R("/api/firmware", "$[*].id")]),
    ("name", r"^/api/firmware|^/api/hub/backup|^/api/backup", [R("/api/firmware", "$[*].name"), R("/api/hub/backup", "$[*].name"), R("/api/backup", "$[*].name")]),
    ("name", r"^/api/comm-items", [R("/api/comm-items", "$[*].name")]),
    ("name", r"^/api/protocols", [R("/api/protocols", "$[*].name")]),
    ("username", r"^/api/auth", [R("/api/auth/users", "$[*].username")]),
    ("id", r"^/api/hub/conflicts", [R("/api/hub/conflicts", "$[*].id")]),
    ("id", r"^/api/hub/errors|^/api/hub/uplink/errors", [R("/api/hub/errors", "$[*].id"), R("/api/hub/uplink/errors", "$[*].id")]),
    ("error_id", None, [R("/api/hub/errors", "$[*].id"), R("/api/hub/uplink/errors", "$[*].id")]),
    ("item_id", None, [R("/api/hub/uplink/errors", "$[*].id")]),
    ("station_code", None, [R("/api/hub/devices", "$[*].station_code"), R("/api/mes/stations", "items[*].code")]),
    ("device_id", None, [R("/api/hub/devices", "$[*].device_id")]),
    ("code", r"^/api/mes|^/api/hub/sites", [R("/api/mes/products", "items[*].code"), R("/api/hub/sites", "$[*].code")]),
    ("site_code", None, [R("/api/hub/sites", "$[*].code")]),
    ("sn", None, [R("/api/reports?limit=3", "items[*].sn")]),
    ("repair_id", None, [R("/api/repairs?limit=5", "items[*].id")]),
    ("package_id", None, [R("/api/update/status", "packages[*].id"), R("/api/update", "packages[*].id")]),
    ("filename", None, [R("/api/reports?limit=20", "items[*].images[*].filename")]),
]


def resolve(client: Client, pname: str, path: str):
    for rule_param, path_re, sources in RULES:
        if rule_param == pname and (path_re is None or re.search(path_re, path)):
            value = pick(client, sources)
            if value:
                if pname == "cycle_id":
                    status, body = client.get_json(f"/api/aging/jobs/{value}/cycles?limit=3")
                    ids = dig(body, "items[*].id") or dig(body, "cycles[*].id") or dig(body, "$[*].id")
                    return urllib.parse.quote(str(ids[0]), safe="") if ids else None
                return urllib.parse.quote(value, safe="")
    if pname == "run_id" and client.role == "terminal":
        value = client.db_last_run_id()
        if value:
            return urllib.parse.quote(str(value), safe="")
    return None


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
        for v in obj[:100]:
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
        c = Client(item["base"], pathlib.Path(item["data_dir"]), item["role"])
        code = c.login()
        print(f"[login] {item['name']} {item['role']} -> {code}")
        if code == 200:
            clients.setdefault(item["role"], []).append((item["name"], c))
    captures = {}
    for role, spec in SPECS.items():
        captures[role] = {}
        ops = sorted((p, op) for p, item in spec["paths"].items() for m, op in item.items() if m == "get")
        for path, op in ops:
            if path == "/api/health":
                continue
            rows = []
            for iname, client in clients.get(role, []):
                samples = {}
                for param in op.get("parameters", []):
                    if param.get("in") == "path":
                        samples[param["name"]] = resolve(client, param["name"].strip("{}"), path)
                query = {}
                for param in op.get("parameters", []):
                    if param.get("in") == "query" and param.get("required") and param["name"] not in samples:
                        query[param["name"]] = "1"
                concrete = re.sub(r"\{[^}]+\}", lambda m: samples.get(m.group(0).strip("{}")) or "0", path)
                url = concrete + ("?" + urllib.parse.urlencode(query) if query else "")
                status, raw, ctype = client._request(url)
                text = raw.decode("utf-8", errors="replace")
                row = {"instance": iname, "url": url, "status": status, "ctype": ctype.split(";")[0], "samples": {k: v for k, v in samples.items() if v}}
                try:
                    body = json.loads(text) if text else None
                except ValueError:
                    body = None
                if body is not None:
                    dumped = json.dumps(body, ensure_ascii=False)
                    row["size"] = len(dumped)
                    row["body"] = body if len(dumped) <= 30000 else {"_truncated": True, "_head": dumped[:30000]}
                    row["paths"] = sorted(flatten(body))
                else:
                    row["size"] = len(text)
                    row["text"] = text[:200]
                rows.append(row)
            captures[role][f"GET {path}"] = rows
            codes = [r["status"] for r in rows]
            sizes = [r.get("size", 0) for r in rows]
            print(f"[{role}] GET {path}  status={codes} sizes={sizes}")
    (OUT / "captures.json").write_text(json.dumps(captures, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
