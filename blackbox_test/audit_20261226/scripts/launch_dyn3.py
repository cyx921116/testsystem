"""起一组隔离实例（拷贝黑盒环境库，富数据），供响应抓取与页面巡检使用。

- 数据目录拷到 audit_20261226/dyn/<白名单 name>/，不改动 envs 下的原件；
- 终端一律 TESTSYSTEM_HUB_ENABLED=false + TESTSYSTEM_HUB_DISCOVERY=false（启动时覆盖库内同步配置），
  Hub/云端关自动发现，保证不会与本机 8100 上的真实 Hub 发生任何往来；
- 进程独立会话启动，本脚本退出后继续运行（各自的应用日志在数据目录 logs/ 下）；
  PID 写到 out/dyn_pids.json，用 stop_instances.py 结束。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request

AUDIT = pathlib.Path(__file__).resolve().parent.parent
REPO = AUDIT.parents[1]
PY = REPO / ".venv" / "Scripts" / "python.exe"
ENVS = (AUDIT / "envs").resolve()
DYN = (AUDIT / "dyn").resolve()
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")

# (name, port, role, source env dir) —— 白名单
PLAN = [
    ("d_terminal_deep", 8871, "terminal", "terminal_deep"),
    ("d_runs_reports", 8872, "terminal", "runs_reports"),
    ("d_flows_comm", 8873, "terminal", "flows_comm"),
    ("d_aging", 8874, "terminal", "aging"),
    ("d_flash_fw", 8875, "terminal", "flash_fw"),
    ("d_auth_sys", 8876, "terminal", "auth_sys"),
    ("d_hub_console", 8877, "hub", "hub_console_hub"),
    ("d_hub_agg", 8878, "hub", "ha_hub"),
    ("d_hub_master", 8879, "hub", "sm_hub"),
    ("d_cloud", 8880, "cloud", "ha_cloud"),
]


def safe_dir(root: pathlib.Path, name: str) -> pathlib.Path:
    """只接受白名单风格的目录名，并断言解析后的路径仍在 root 之下。"""
    if not NAME_RE.match(name) or name in (".", ".."):
        raise ValueError(f"非法目录名: {name!r}")
    candidate = (root / name).resolve()
    if candidate.parent != root:
        raise ValueError(f"目录越界: {candidate}")
    return candidate


def start(name: str, port: int, role: str, source: str) -> dict:
    src = safe_dir(ENVS, source)
    target = safe_dir(DYN, name)
    if not src.exists():
        return {"name": name, "port": port, "role": role, "skipped": f"源环境不存在: {src}"}
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(src, target, ignore=shutil.ignore_patterns("logs", "*.pid", "sync-outbox"))
    env = dict(os.environ)
    env["TESTSYSTEM_DATA_DIR"] = str(target)
    env["TESTSYSTEM_PORT"] = str(port)
    env["TESTSYSTEM_HOST"] = "127.0.0.1"
    env["TESTSYSTEM_NO_BROWSER"] = "1"
    env["TESTSYSTEM_HUB_ENABLED"] = "false"
    env["TESTSYSTEM_HUB_DISCOVERY"] = "false"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env.pop("TESTSYSTEM_CONFIG", None)
    role_flag = {"hub": "--hub", "cloud": "--cloud"}.get(role)
    args = [str(PY), "src/main.py", "--host", "127.0.0.1", "--port", str(port), "--no-browser"]
    if role_flag:
        args.append(role_flag)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(args, cwd=str(REPO), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 60
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{base}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except OSError:
            time.sleep(0.3)
    return {"name": name, "port": port, "role": role, "base": base, "pid": proc.pid, "ready": ready, "data_dir": str(target)}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    DYN.mkdir(parents=True, exist_ok=True)
    pids_path = AUDIT / "out" / "dyn_pids.json"
    existing = json.loads(pids_path.read_text(encoding="utf-8")) if pids_path.exists() else []
    results = list(existing)
    for name, port, role, source in PLAN:
        info = start(name, port, role, source)
        results = [item for item in results if item.get("name") != name] + [info]
        print(json.dumps(info, ensure_ascii=False))
    pids_path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
