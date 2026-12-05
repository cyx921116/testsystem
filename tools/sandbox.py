"""演练环境（虚拟环境）：不接真实设备、不碰产线数据，也能把整套业务流程跑起来。

三个子命令：

    device  只起“虚拟设备”和“虚拟 MES”。虚拟设备是一个本地 TCP 服务，按 AA 55 帧协议应答，
            电压 / 温度随时间缓慢漂移（老化曲线有起伏），可按周期注入一次坏数据（演示失败报警）；
            虚拟 MES 接收报告上传并返回 201。
    seed    给一个已经在跑的隔离实例灌演示数据：通讯项、流程、账号、几份 PASS/FAIL 报告、
            两个老化任务（一个跑 TCP 虚拟设备，一个用内置仿真器并带一个必失败通道）。
    serve   一条命令起完整环境：虚拟设备 + 独立端口 / 独立数据目录的服务 + 演示数据，Ctrl+C 结束。

隔离实例的启动方式（端口和数据目录都不要用产线在用的那个）：

    TESTSYSTEM_DATA_DIR=<临时目录> TESTSYSTEM_PORT=8800 .venv/Scripts/python.exe src/main.py
    .venv/Scripts/python.exe tools/sandbox.py seed --base-url http://127.0.0.1:8800

演示账号：admin / admin123（管理员）、engineer1 / engineer123（工程师）、op1 / op123456（操作工）。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import http.server
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEVICE_PORT = 8790
DEFAULT_MES_PORT = 8791
#: 产线实例的端口：演练环境一律不用它
FORBIDDEN_PORT = 8000

HEADER = b"\xaa\x55"
CMD_VOLTAGE, CMD_SELFTEST, CMD_TEMPERATURE = 1, 2, 3


def _sum8(data: bytes) -> int:
    return sum(data) & 0xFF


def _frame(cmd: int, payload: bytes = b"") -> bytes:
    body = HEADER + struct.pack(">H", cmd) + payload
    return body + bytes([_sum8(body)])


class VirtualDevice:
    """本地 TCP 设备模拟。

    请求：``AA 55 | 命令 u16 大端 | 累加和``；应答：``AA 55 | 命令回显 u16 | 数据 | 累加和``（累加和覆盖它之前的全部字节）。
    命令 1 读电压（int16，×10）、2 自检（u16 状态，1 = 通过）、3 读温度（int16，×10）。
    """

    def __init__(self, port: int = DEFAULT_DEVICE_PORT, fault_every: int = 0):
        self.port = port
        #: 每隔多少次“读电压”注入一次坏值（0 = 不注入）
        self.fault_every = fault_every
        self.started_at = time.monotonic()
        self.requests = 0
        self._voltage_reads = 0
        self._lock = threading.Lock()
        self._server: socket.socket | None = None

    def voltage(self) -> float:
        elapsed = time.monotonic() - self.started_at
        return 12.3 + 0.25 * math.sin(elapsed / 37) + 0.05 * math.sin(elapsed / 7)

    def temperature(self) -> float:
        return 41.0 + 3.0 * math.sin((time.monotonic() - self.started_at) / 91)

    def reply(self, request: bytes) -> bytes:
        """根据一条完整请求生成应答帧。"""
        cmd = struct.unpack(">H", request[2:4])[0]
        if cmd == CMD_VOLTAGE:
            with self._lock:
                self._voltage_reads += 1
                injected = bool(self.fault_every) and self._voltage_reads % self.fault_every == 0
            value = 9.9 if injected else self.voltage()
            return _frame(cmd, struct.pack(">h", round(value * 10)))
        if cmd == CMD_SELFTEST:
            return _frame(cmd, struct.pack(">H", 1))
        if cmd == CMD_TEMPERATURE:
            return _frame(cmd, struct.pack(">h", round(self.temperature() * 10)))
        return _frame(cmd, b"\xff\xff")

    def start(self) -> "VirtualDevice":
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", self.port))
        self._server.listen(16)
        threading.Thread(target=self._accept_loop, name="sandbox-device", daemon=True).start()
        return self

    def _accept_loop(self) -> None:
        assert self._server is not None
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_client, args=(connection,), daemon=True).start()

    def _serve_client(self, connection: socket.socket) -> None:
        buffer = b""
        with connection:
            while True:
                try:
                    chunk = connection.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while len(buffer) >= 5:
                    if buffer[:2] != HEADER:
                        buffer = buffer[1:]
                        continue
                    if _sum8(buffer[:4]) != buffer[4]:
                        buffer = buffer[2:]
                        continue
                    with self._lock:
                        self.requests += 1
                    try:
                        connection.sendall(self.reply(buffer[:5]))
                    except OSError:
                        return
                    buffer = buffer[5:]

    def stop(self) -> None:
        if self._server is not None:
            self._server.close()


class VirtualMes:
    """本地 MES 接收端：任何 POST/PUT/PATCH 都收下并返回 201，记录收到的报文数。"""

    def __init__(self, port: int = DEFAULT_MES_PORT):
        self.port = port
        self.received: list[dict[str, Any]] = []
        self._httpd: http.server.ThreadingHTTPServer | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server 的方法名固定
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8")) if body else None
                except ValueError:
                    payload = body.decode("utf-8", errors="replace")
                outer.received.append({"path": self.path, "idempotency_key": self.headers.get("Idempotency-Key"), "payload": payload})
                data = json.dumps({"ok": True, "received": len(outer.received)}).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_PUT = do_POST
            do_PATCH = do_POST

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 父类签名固定
                return

        self._handler = Handler

    def start(self) -> "VirtualMes":
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), self._handler)
        threading.Thread(target=self._httpd.serve_forever, name="sandbox-mes", daemon=True).start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


class Client:
    """灌数据用的最小 HTTP 客户端：带 Cookie 会话，非 2xx 直接抛错。"""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=30) as response:
                body = response.read().decode("utf-8")
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{method} {path} → HTTP {exc.code}：{exc.read().decode('utf-8', errors='replace')[:300]}") from exc

    def get(self, path: str) -> Any:
        return self.call("GET", path)

    def post(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return self.call("POST", path, payload)

    def put(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return self.call("PUT", path, payload)


def _step(step_id: str, name: str, protocol: str, actions: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "id": step_id, "name": name, "protocol": protocol, "timeout_ms": 3000, "retries": 0, "on_fail": "stop",
        "actions": actions, **extra,
    }


def tcp_flow(comm: str) -> dict[str, Any]:
    """走 TCP 虚拟设备的流程；comm 是“TCP 设备”通讯项的名字（由系统生成，建好后才知道）。"""
    return {
    "schema_version": 1, "name": "整机老化检查（TCP 设备）", "product_model": "DEMO-100",
    "variables": {"cmd_volt": 1, "cmd_self": 2, "cmd_temp": 3},
    "steps": [
        _step("volt", "电压检查", "tcp", [
            {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp",
             "frame": {"fields": [
                 {"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_volt}"}, {"type": "checksum", "algorithm": "sum8"},
             ]},
             "parse": {"header": "AA 55", "fields": [{"name": "status", "type": "uint16"}, {"name": "voltage", "type": "int16", "scale": 0.1}]}},
            {"type": "assert", "actual": "${resp.voltage}", "operator": "between", "expected": [11.0, 12.8]},
        ], comm=comm),
        _step("temp", "温度检查", "tcp", [
            {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp_temp",
             "frame": {"fields": [
                 {"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_temp}"}, {"type": "checksum", "algorithm": "sum8"},
             ]},
             "parse": {"header": "AA 55", "fields": [{"name": "status", "type": "uint16"}, {"name": "temp", "type": "int16", "scale": 0.1}]}},
            {"type": "assert", "actual": "${resp_temp.temp}", "operator": "between", "expected": [0, 60]},
        ], comm=comm),
        _step("selftest", "自检", "tcp", [
            {"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp_self",
             "frame": {"fields": [
                 {"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd_self}"}, {"type": "checksum", "algorithm": "sum8"},
             ]},
             "parse": {"header": "AA 55", "fields": [{"name": "cmd", "type": "uint16"}, {"name": "status", "type": "uint16"}]}},
            {"type": "assert", "actual": "${resp_self.status}", "operator": "equals", "expected": 1},
        ], comm=comm),
    ],
    }

SIMULATOR_FLOW: dict[str, Any] = {
    "schema_version": 1, "name": "老化循环检查", "product_model": "DEMO-100", "variables": {"limit": 10},
    "steps": [
        _step("volt", "电源电压检查", "simulator", [
            {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
            {"type": "set", "variable": "temp", "value": 41.5},
            {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.0, 12.5]},
            {"type": "print", "label": "电压", "value": "${voltage}"},
        ]),
        _step("selftest", "自检", "simulator", [
            {"type": "request", "data": "AT+SELFTEST?", "save_as": "selftest"},
            {"type": "assert", "actual": "${selftest}", "operator": "equals", "expected": "PASS"},
        ]),
    ],
}

FAILING_FLOW: dict[str, Any] = {
    "schema_version": 1, "name": "演示-必失败", "product_model": "DEMO-100", "variables": {},
    "steps": [
        _step("identity", "身份核对", "simulator", [
            {"type": "request", "data": "WHO", "save_as": "who"},
            {"type": "assert", "actual": "${who}", "operator": "equals", "expected": "B"},
        ]),
    ],
}


def seed(base_url: str, password: str = "admin123", *, device_port: int = DEFAULT_DEVICE_PORT, mes_port: int = DEFAULT_MES_PORT,
         start_aging: bool = True) -> dict[str, Any]:
    """给隔离实例灌演示数据；返回各个对象的 ID，便于后续脚本接着用。"""
    client = Client(base_url)
    client.post("/api/auth/login", {"username": "admin", "password": password})
    created: dict[str, Any] = {}

    # 通讯项：按显示名复用，重复执行 seed 不会越建越多
    items = client.get("/api/protocols")
    defaults = {item["name"]: item["config"] for item in items if item["builtin"]}
    by_label = {item["label"]: item for item in items}

    def comm_item(protocol: str, label: str, config: dict[str, Any]) -> str:
        item = by_label.get(label)
        if item is None:
            item = client.post("/api/protocols", {"protocol": protocol, "label": label})
            by_label[label] = item
        client.put(f"/api/protocols/{item['name']}", {"config": {**defaults[protocol], **config}})
        return item["name"]

    sim = defaults["simulator"]
    comm_item("simulator", "仿真-好", {**sim, "latency_ms": 10, "responses": {"AT+VOLTAGE?": 12.3}})
    comm_item("simulator", "仿真-坏", {**sim, "latency_ms": 10, "responses": {"AT+VOLTAGE?": 9.9}})
    # 虚拟设备支持多个连接同时使用：勾上“允许多个连接共用”，几个老化通道才能共用它
    tcp_comm = comm_item(
        "tcp", "TCP 设备", {"host": "127.0.0.1", "port": device_port, "timeout_ms": 1500, "allow_shared": True}
    )

    scripts = client.get("/api/scripts")
    by_name = {script["name"]: script for script in scripts}

    def flow(definition: dict[str, Any]) -> int:
        existing = by_name.get(definition["name"])
        if existing is None:
            return client.post("/api/scripts", {"definition": definition})["id"]
        return existing["id"]

    created["demo_script"] = next(script["id"] for script in scripts if script["name"] == "通用电子产品出厂测试")
    created["sim_script"] = flow(SIMULATOR_FLOW)
    created["tcp_script"] = flow(tcp_flow(tcp_comm))
    created["fail_script"] = flow(FAILING_FLOW)

    users = {user["username"] for user in client.get("/api/auth/users")}
    for username, display_name, role, user_password in (
        ("engineer1", "工艺工程师", "engineer", "engineer123"),
        ("op1", "产线操作员", "operator", "op123456"),
    ):
        if username not in users:
            client.post("/api/auth/users", {"username": username, "display_name": display_name, "role": role, "password": user_password})

    # 报告：空库时跑几台（多数通过、两台失败），报告中心和看板才有东西看
    reports = client.get("/api/reports?limit=1")
    if not reports.get("total"):
        sn = 0
        for script_id, count in ((created["demo_script"], 5), (created["fail_script"], 2)):
            for _ in range(count):
                sn += 1
                serial = f"DEMO-20261205-{sn:04d}"
                client.post("/api/test-runs/scan", {"sn": serial, "script_id": script_id})
                run = client.post("/api/test-runs", {"sn": serial, "script_id": script_id})
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    state = client.get(f"/api/test-runs/{run['id']}")
                    if state["status"] != "RUNNING":
                        break
                    time.sleep(0.05)

    # MES 指向虚拟接收端，并上传第一份报告（其余保持待上传，便于演示重传）
    mes = client.get("/api/mes/config")
    client.put("/api/mes/config", {"config": {**mes, "endpoint": f"http://127.0.0.1:{mes_port}/api/mes/test-reports"}})
    listing = client.get("/api/reports?limit=20")
    pending = next((item for item in listing["items"] if item["status"] == "PASS" and item.get("mes_status") != "SUCCESS"), None)
    if pending is not None:
        try:
            client.post(f"/api/reports/{pending['id']}/upload")
        except RuntimeError as exc:
            print(f"提示：演示用的 MES 上传没有成功（{exc}）")

    if start_aging:
        aging_config = {"scan_mode": False, "interval_s": 3, "duration_minutes": 0, "max_cycles": 0, "fail_policy": "stop", "fail_limit": 0}
        jobs = {job["name"]: job for job in client.get("/api/aging/jobs")}
        if "整机老化-演示（TCP 设备）" not in jobs:
            job = client.post("/api/aging/jobs", {
                "name": "整机老化-演示（TCP 设备）", "script_id": created["tcp_script"], "channels": 4,
                "config": {**aging_config, "metrics": ["resp.voltage", "resp_temp.temp"]},
            })
            for number in (1, 2, 3):
                client.post(f"/api/aging/jobs/{job['id']}/channels/{number}/start")
            created["aging_tcp"] = job["id"]
        if "老化循环检查-演示（仿真器）" not in jobs:
            job = client.post("/api/aging/jobs", {
                "name": "老化循环检查-演示（仿真器）", "script_id": created["sim_script"], "channels": 2,
                "config": {**aging_config, "metrics": ["voltage", "temp"]},
            })
            client.put(f"/api/aging/jobs/{job['id']}/channels/1/comm", {"mapping": {"simulator": by_label["仿真-坏"]["name"]}})
            client.put(f"/api/aging/jobs/{job['id']}/channels/2/comm", {"mapping": {"simulator": by_label["仿真-好"]["name"]}})
            for number in (1, 2):
                client.post(f"/api/aging/jobs/{job['id']}/channels/{number}/start")
            created["aging_sim"] = job["id"]
    return created


def _wait_health(base_url: str, timeout: float = 40) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.5)
    raise RuntimeError(f"服务在 {timeout:g} 秒内没有就绪：{base_url}")


def serve(args: argparse.Namespace) -> int:
    if args.port == FORBIDDEN_PORT:
        print(f"{FORBIDDEN_PORT} 是产线实例的端口，演练环境请换一个端口（默认 8800）。")
        return 2
    data_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="testsystem-sandbox-"))
    device = VirtualDevice(args.device_port, args.fault_every).start()
    mes = VirtualMes(args.mes_port).start()
    base_url = f"http://127.0.0.1:{args.port}"
    print(f"虚拟设备：127.0.0.1:{args.device_port}（每 {args.fault_every or '不'} 次读电压注入一次坏值）；虚拟 MES：127.0.0.1:{args.mes_port}")
    print(f"数据目录：{data_dir}")
    environment = {**os.environ, "TESTSYSTEM_DATA_DIR": str(data_dir), "TESTSYSTEM_PORT": str(args.port), "TESTSYSTEM_HOST": "127.0.0.1"}
    process = subprocess.Popen([sys.executable, "src/main.py"], cwd=REPO_ROOT, env=environment)
    try:
        _wait_health(base_url)
        seed(base_url, device_port=args.device_port, mes_port=args.mes_port, start_aging=not args.no_start)
        print(f"\n演练环境已就绪：{base_url}\n  管理员 admin / admin123　工程师 engineer1 / engineer123　操作工 op1 / op123456\n按 Ctrl+C 结束。")
        while process.poll() is None:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
        device.stop()
        mes.stop()
        if not args.data_dir and not args.keep:
            shutil.rmtree(data_dir, ignore_errors=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="演练环境：虚拟设备 + 隔离服务 + 演示数据")
    commands = parser.add_subparsers(dest="command", required=True)
    device = commands.add_parser("device", help="只起虚拟设备和虚拟 MES")
    device.add_argument("--port", type=int, default=DEFAULT_DEVICE_PORT)
    device.add_argument("--mes-port", type=int, default=DEFAULT_MES_PORT)
    device.add_argument("--fault-every", type=int, default=0, help="每隔多少次读电压注入一次坏值（0 = 不注入）")
    seeder = commands.add_parser("seed", help="给已经跑起来的隔离实例灌演示数据")
    seeder.add_argument("--base-url", required=True)
    seeder.add_argument("--password", default="admin123")
    seeder.add_argument("--device-port", type=int, default=DEFAULT_DEVICE_PORT)
    seeder.add_argument("--mes-port", type=int, default=DEFAULT_MES_PORT)
    seeder.add_argument("--no-start", action="store_true", help="只建老化任务，不启动通道")
    server = commands.add_parser("serve", help="一条命令起完整演练环境")
    server.add_argument("--port", type=int, default=8800)
    server.add_argument("--data-dir", default="")
    server.add_argument("--keep", action="store_true", help="结束时保留临时数据目录")
    server.add_argument("--device-port", type=int, default=DEFAULT_DEVICE_PORT)
    server.add_argument("--mes-port", type=int, default=DEFAULT_MES_PORT)
    server.add_argument("--fault-every", type=int, default=0)
    server.add_argument("--no-start", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "seed":
        created = seed(args.base_url, args.password, device_port=args.device_port, mes_port=args.mes_port, start_aging=not args.no_start)
        print(json.dumps(created, ensure_ascii=False))
        return 0
    if args.command == "serve":
        return serve(args)
    VirtualDevice(args.port, args.fault_every).start()
    VirtualMes(args.mes_port).start()
    print(f"虚拟设备 127.0.0.1:{args.port}、虚拟 MES 127.0.0.1:{args.mes_port} 已就绪，按 Ctrl+C 结束。")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
