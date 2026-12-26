"""黑盒测试公共设施：隔离环境启动、HTTP 客户端、接口命中与用例结果记录。

不使用 pytest。所有测试通过 HTTP 接口以模拟数据驱动被测系统（黑盒）。
每个测试模块使用独立端口 + 独立临时数据目录 + 独立虚拟设备/虚拟 MES，互不干扰。
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

REPO = Path(r"D:\PythonPro\PythonPro-test")
PY = str(REPO / ".venv" / "Scripts" / "python.exe")
BB_DIR = Path(r"D:\PythonPro\PythonPro-test\blackbox_test\audit_20261226")
RESULTS_DIR = BB_DIR / "results"
ENVS_DIR = BB_DIR / "envs"
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "src"))

from sandbox import VirtualDevice, VirtualMes  # noqa: E402

_WRITE_LOCK = threading.Lock()


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class RouteTable:
    """把具体请求路径归一化成路由模板，用于统计接口覆盖率。"""

    def __init__(self, routes_file: Path):
        self.templates: list[tuple[re.Pattern[str], str, set[str]]] = []
        for item in json.loads(routes_file.read_text(encoding="utf-8")):
            pattern = re.sub(r"\{[^}]+\}", r"[^/]+", item["path"])
            self.templates.append((re.compile("^" + pattern + "$"), item["path"], set(item["methods"].split(","))))

    def normalize(self, method: str, path: str) -> str | None:
        path = path.split("?")[0]
        for pattern, template, methods in self.templates:
            if method.upper() in methods and pattern.match(path):
                return f"{method.upper()} {template}"
        return None


MAIN_ROUTES = RouteTable(BB_DIR / "routes_main.json")
MAIN_ROUTES.table = "main"
HUB_ROUTES = RouteTable(BB_DIR / "routes_hub.json")
HUB_ROUTES.table = "hub"
CLOUD_ROUTES = RouteTable(BB_DIR / "routes_cloud.json")
CLOUD_ROUTES.table = "cloud"


class Client:
    """带 Cookie 会话的 HTTP 客户端；记录每次请求命中的接口模板。"""

    def __init__(self, base_url: str, module: str, routes: RouteTable = MAIN_ROUTES):
        self.base_url = base_url.rstrip("/")
        self.module = module
        self.routes = routes
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, method: str, path: str, payload: Any = None, *, raw_body: bytes | None = None,
                content_type: str = "application/json", timeout: float = 60, headers: dict[str, str] | None = None):
        """返回 (status, body, headers)；body 尽量解析为 JSON，否则为文本。"""
        data = raw_body if raw_body is not None else (json.dumps(payload).encode() if payload is not None else None)
        req = urllib.request.Request(self.base_url + path, data=data, method=method.upper())
        if data is not None:
            req.add_header("Content-Type", content_type)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status, body, rheaders = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            status, body, rheaders = exc.code, exc.read(), dict(exc.headers or {})
        text = body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text
        hit = self.routes.normalize(method, path)
        _append_jsonl(RESULTS_DIR / f"hits_{self.module}.jsonl",
                      {"method": method.upper(), "path": path.split("?")[0], "hit": hit, "status": status,
                       "table": getattr(self.routes, "table", "main")})
        return status, parsed, rheaders

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, payload=None, **kw):
        return self.request("POST", path, payload, **kw)

    def put(self, path, payload=None, **kw):
        return self.request("PUT", path, payload, **kw)

    def patch(self, path, payload=None, **kw):
        return self.request("PATCH", path, payload, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    def upload(self, path: str, filename: str, content: bytes, field: str = "file",
               extra: dict[str, str] | None = None, content_type: str = "application/octet-stream"):
        boundary = uuid.uuid4().hex
        parts = []
        for key, value in (extra or {}).items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
                     f"Content-Type: {content_type}\r\n\r\n".encode() + content + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return self.request("POST", path, raw_body=b"".join(parts),
                            content_type=f"multipart/form-data; boundary={boundary}")

    def login(self, username: str, password: str):
        status, body, _ = self.post("/api/auth/login", {"username": username, "password": password})
        return status, body

    def wait_run(self, run_id: int | str, timeout: float = 60) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, state, _ = self.get(f"/api/test-runs/{run_id}")
            if isinstance(state, dict) and state.get("status") != "RUNNING":
                return state
            time.sleep(0.05)
        raise TimeoutError(f"run {run_id} 未在 {timeout}s 内结束")


class Env:
    """一套隔离被测环境：虚拟设备 + 虚拟 MES + 独立数据目录的服务进程。"""

    def __init__(self, name: str, port: int, device_port: int, mes_port: int, role: str = "terminal"):
        self.name = name
        self.port = port
        self.role = role
        self.base_url = f"http://127.0.0.1:{port}"
        self.data_dir = ENVS_DIR / name
        self.device = VirtualDevice(device_port)
        self.mes = VirtualMes(mes_port)
        self.process: subprocess.Popen | None = None
        self.log_path = BB_DIR / "results" / f"server_{name}.log"

    def start(self, wait: float = 60) -> "Env":
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.device.start()
        self.mes.start()
        env = {**os.environ, "TESTSYSTEM_DATA_DIR": str(self.data_dir), "TESTSYSTEM_PORT": str(self.port),
               "TESTSYSTEM_HOST": "127.0.0.1", "PYTHONUNBUFFERED": "1"}
        args = [PY, "src/main.py"]
        if self.role == "hub":
            args.append("--hub")
        elif self.role == "cloud":
            args.append("--cloud")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = open(self.log_path, "w", encoding="utf-8")
        self.process = subprocess.Popen(args, cwd=str(REPO), env=env, stdout=self._log_fh, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"{self.name} 服务进程提前退出，日志：{self.log_path}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/health", timeout=2) as resp:
                    if resp.status == 200:
                        return self
            except (OSError, urllib.error.URLError):
                time.sleep(0.3)
        raise RuntimeError(f"{self.name} 服务 {wait}s 内未就绪，日志：{self.log_path}")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.device.stop()
        self.mes.stop()
        if hasattr(self, "_log_fh"):
            self._log_fh.close()


class Recorder:
    """用例结果记录：每个模块一个 JSONL 文件。"""

    def __init__(self, module: str):
        self.module = module
        self.path = RESULTS_DIR / f"cases_{module}.jsonl"
        self.count = 0

    def case(self, case_id: str, title: str, *, expected: str, actual: str, passed: bool,
             boundary: bool = False, steps: str = "", bug: dict[str, Any] | None = None,
             severity: str = "") -> bool:
        self.count += 1
        _append_jsonl(self.path, {
            "id": case_id, "module": self.module, "title": title, "steps": steps,
            "expected": expected, "actual": actual, "status": "PASS" if passed else "FAIL",
            "boundary": boundary, "severity": severity, "bug": bug,
        })
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] {case_id} {title}" + ("" if passed else f" | 期望: {expected} | 实际: {actual}"), flush=True)
        return passed

    def check(self, case_id: str, title: str, condition: bool, expected: str, actual: str, **kw) -> bool:
        return self.case(case_id, title, expected=expected, actual=actual, passed=bool(condition), **kw)


def unique_sn(prefix: str = "BB") -> str:
    return f"{prefix}-{time.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"