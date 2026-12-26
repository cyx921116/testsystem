"""结束隔离审计实例：按审计专用端口 8871~8880 找监听进程，核对命令行含 main.py 后才结束。

为什么按端口而不是按登记的 PID：启动用的是 venv 的 python.exe 垫片，登记的是垫片 PID，
真正监听端口的是它的子进程；端口又是这批实例唯一可靠的标识（真实实例在 8000/8100，不在范围内）。
"""
from __future__ import annotations

import subprocess
import sys

AUDIT_PORTS = [
    ("d_terminal_deep", 8871), ("d_runs_reports", 8872), ("d_flows_comm", 8873), ("d_aging", 8874), ("d_flash_fw", 8875),
    ("d_auth_sys", 8876), ("d_hub_console", 8877), ("d_hub_agg", 8878), ("d_hub_master", 8879), ("d_cloud", 8880),
]
sys.stdout.reconfigure(encoding="utf-8")


def port_owners() -> dict[int, int]:
    """{端口: 监听进程 PID}；netstat 输出是系统代码页，按字节读只取 ASCII。"""
    done = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True)
    owners: dict[int, int] = {}
    for line in (done.stdout or b"").decode("ascii", errors="ignore").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[-2].upper() == "LISTENING":
            try:
                owners[int(parts[1].rsplit(":", 1)[-1])] = int(parts[-1])
            except ValueError:
                continue
    return owners


def command_line(pid: int) -> str:
    query = f"Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' | Select-Object -ExpandProperty CommandLine"
    done = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True)
    return (done.stdout or b"").decode("utf-8", errors="ignore").strip()


def main() -> None:
    owners = port_owners()
    for name, port in AUDIT_PORTS:
        pid = owners.get(port)
        if pid is None:
            print("未在监听", name, port)
            continue
        if "main.py" not in command_line(pid):
            print("跳过（监听进程不是 main.py）", name, port, pid)
            continue
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        print("已结束", name, "端口", port, "PID", pid)


if __name__ == "__main__":
    main()
