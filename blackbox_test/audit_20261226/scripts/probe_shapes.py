"""打印各实例上列表类接口的返回形状（顶层键 + 首个元素键），用来校准取样规则。"""
from __future__ import annotations

import http.cookiejar
import json
import pathlib
import sys
import urllib.error
import urllib.request

AUDIT = pathlib.Path(__file__).resolve().parent.parent
PIDS = json.loads((AUDIT / "out" / "dyn_pids.json").read_text(encoding="utf-8"))


class Client:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def login(self):
        req = urllib.request.Request(self.base + "/api/auth/login", data=json.dumps({"username": "admin", "password": "admin123"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def get(self, path):
        try:
            with self.opener.open(self.base + path, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8") or "null")
            except ValueError:
                return exc.code, None


TERMINAL = ["/api/scripts", "/api/reports?limit=3", "/api/test-runs?limit=3", "/api/aging/jobs", "/api/flash-jobs?limit=3", "/api/flash-records?limit=3",
            "/api/firmware", "/api/auth/users", "/api/protocols", "/api/comm-items", "/api/backup", "/api/hub/conflicts", "/api/hub/errors",
            "/api/serial-ports", "/api/mes/products", "/api/mes/stations", "/api/test-runs/active"]
HUB = ["/api/hub/devices", "/api/reports?limit=3", "/api/repairs?limit=3", "/api/hub/uplink/errors", "/api/hub/sites", "/api/update/status", "/api/scripts",
       "/api/firmware", "/api/hub/backup", "/api/mes/products", "/api/mes/stations", "/api/comm-items", "/api/repair-codes", "/api/hub/master",
       "/api/hub/batches?limit=3", "/api/auth/users", "/api/hub/terminal-users"]


def shape(obj, depth=0):
    if isinstance(obj, dict):
        if depth >= 2:
            return "{…}"
        return {k: shape(v, depth + 1) for k, v in list(obj.items())[:25]}
    if isinstance(obj, list):
        return [shape(obj[0], depth + 1), f"...x{len(obj)}"] if obj else []
    return type(obj).__name__


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    for item in PIDS:
        if not item.get("ready"):
            continue
        c = Client(item["base"])
        code = c.login()
        paths = TERMINAL if item["role"] == "terminal" else HUB
        print(f"\n######## {item['name']} ({item['role']}) login={code}")
        for p in paths:
            status, body = c.get(p)
            text = json.dumps(shape(body), ensure_ascii=False)
            print(f"  {status} {p}: {text[:330]}")


if __name__ == "__main__":
    main()
