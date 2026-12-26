"""从各隔离实例数据目录里的 testsystem.pid 重建 out/dyn_pids.json（登记文件被误删后的恢复用）。

端口与实例名的对应关系与 launch_dyn3.py 一致；只处理 8871~8880 这一段审计专用端口。
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
NAMES = [
    ("d_terminal_deep", 8871), ("d_runs_reports", 8872), ("d_flows_comm", 8873), ("d_aging", 8874), ("d_flash_fw", 8875),
    ("d_auth_sys", 8876), ("d_hub_console", 8877), ("d_hub_agg", 8878), ("d_hub_master", 8879), ("d_cloud", 8880),
]
sys.stdout.reconfigure(encoding="utf-8")


def owner_of(port: int) -> int | None:
    done = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True)
    for line in (done.stdout or b"").decode("ascii", errors="ignore").splitlines():
        parts = line.split()
        if len(parts) >= 5 and line.upper().rstrip().endswith("LISTENING") and parts[1].rsplit(":", 1)[-1] == str(port):
            return int(parts[-1])
    return None


def main() -> None:
    items = []
    for name, port in NAMES:
        pid_file = AUDIT / "dyn" / name / "testsystem.pid"
        pid = int(re.sub(r"\D", "", pid_file.read_text(encoding="utf-8") or "0") or 0) if pid_file.exists() else 0
        owner = owner_of(port)
        print(name, port, "pid文件", pid, "端口监听者", owner)
        if pid and owner == pid:
            items.append({"name": name, "port": port, "pid": pid, "role": "hub" if name.startswith("d_hub") or name == "d_cloud" else "terminal",
                          "base": f"http://127.0.0.1:{port}", "data_dir": str(AUDIT / "dyn" / name)})
    (AUDIT / "out" / "dyn_pids.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    print("重建登记", len(items), "条")


if __name__ == "__main__":
    main()
