from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import pytest

import testsystem
from testsystem import database as testsystem_database
from testsystem.backup import BackupManager

NETSTAT_SAMPLE = """
活动连接

  协议    本地地址          外部地址        状态           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       5678
  TCP    127.0.0.1:8000         127.0.0.1:51000        TIME_WAIT       0
  TCP    127.0.0.1:8001         0.0.0.0:0              LISTENING       9999
  TCP    [::]:8000              [::]:0                 LISTENING       5678
  UDP    0.0.0.0:500            *:*                                    4321
"""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_port_available_reflects_bound_socket():
    port = free_port()
    assert testsystem._port_available("127.0.0.1", port)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        assert not testsystem._port_available("127.0.0.1", port)
    assert testsystem._port_available("127.0.0.1", port)


def test_pid_file_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    assert testsystem._read_pid_file() is None
    testsystem._write_pid_file()
    assert testsystem._read_pid_file() == testsystem.os.getpid()
    testsystem._remove_pid_file()
    assert testsystem._read_pid_file() is None


def test_read_pid_file_ignores_garbage(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    (tmp_path / "testsystem.pid").write_text("not-a-pid", encoding="utf-8")
    assert testsystem._read_pid_file() is None


def test_parse_netstat_pids_matches_only_listeners_on_port():
    assert testsystem._parse_netstat_pids(NETSTAT_SAMPLE, 8000) == [5678]
    assert testsystem._parse_netstat_pids(NETSTAT_SAMPLE, 8001) == [9999]
    assert testsystem._parse_netstat_pids(NETSTAT_SAMPLE, 9999) == []


def test_release_stale_server_noop_when_port_free():
    testsystem._release_stale_server("127.0.0.1", free_port())


def test_main_writes_then_removes_pid_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen["pid"] = testsystem._read_pid_file()
        seen["kwargs"] = kwargs

    monkeypatch.setattr("uvicorn.run", fake_run)
    testsystem.main()
    assert seen["pid"] == testsystem.os.getpid()
    assert seen["kwargs"]["timeout_graceful_shutdown"] == 3
    assert testsystem._read_pid_file() is None


def test_main_removes_pid_file_on_keyboard_interrupt(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))

    def fake_run(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("uvicorn.run", fake_run)
    with pytest.raises(KeyboardInterrupt):
        testsystem.main()
    assert testsystem._read_pid_file() is None


def _spawn_listener(port: int, *markers: str) -> subprocess.Popen:
    """起一个只占着端口不应答的子进程；markers 会出现在它的命令行里（模拟服务进程的启动参数）。"""
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(); time.sleep(60)" % port,
            *markers,
        ]
    )


def _wait_until_listening(port: int) -> None:
    deadline = time.monotonic() + 10
    while testsystem._port_available("127.0.0.1", port):
        assert time.monotonic() < deadline, "子进程未能及时占用端口"
        time.sleep(0.05)


def test_release_stale_server_raises_for_unknown_owner(monkeypatch):
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_read_pid_file", lambda: None)
    monkeypatch.setattr(testsystem, "_listening_pids", lambda port: [])
    with pytest.raises(SystemExit):
        testsystem._release_stale_server("127.0.0.1", 8000)


def test_is_our_process_matches_project_markers(monkeypatch):
    """源码运行时：只凭“是 python”不算，命令行里要带本项目的入口。"""
    monkeypatch.setattr(testsystem, "_process_image", lambda pid: r"C:\Python\python.exe")
    cases = {
        r"C:\Python\python.exe D:\work\src\main.py": True,
        r"C:\Python\python.exe D:\work\.venv\Scripts\testsystem.exe": True,
        r"C:\venv\Scripts\python.exe -m uvicorn testsystem.app:app --reload": True,
        r"C:\Python\python.exe D:\work\other\main.py": False,
        r"C:\Python\python.exe -m http.server 8000": False,
        "": False,
    }
    for command, expected in cases.items():
        monkeypatch.setattr(testsystem, "_process_command_line", lambda pid, command=command: command)
        assert testsystem._is_our_process(4242) is expected, command


@pytest.mark.skipif(os.name != "nt", reason="用 Windows 风格路径样例测打包进程识别；POSIX 上反斜杠不是路径分隔符，Path.name 解不出文件名")
def test_is_our_process_frozen_uses_executable_name(monkeypatch):
    """打包成 exe 后：按文件名认（解包运行的子进程与本程序同名），不是 python 也要认。"""
    monkeypatch.setattr(testsystem.sys, "frozen", True, raising=False)
    monkeypatch.setattr(testsystem.sys, "executable", r"D:\dist\testsystem.exe")
    monkeypatch.setattr(testsystem, "_process_command_line", lambda pid: "")
    monkeypatch.setattr(testsystem, "_process_image", lambda pid: r"C:\Temp\_MEI123\testsystem.exe")
    assert testsystem._is_our_process(4242) is True
    monkeypatch.setattr(testsystem, "_process_image", lambda pid: r"C:\Temp\_MEI123\other.exe")
    assert testsystem._is_our_process(4242) is False


def test_release_stale_server_leaves_healthy_running_instance_alone(monkeypatch, capsys):
    """上一次启动的服务还活着（能应答健康检查）：不重复启动，更不能把它结束掉。"""
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_probe_running_service", lambda host, port: True)
    terminated: list[int] = []
    monkeypatch.setattr(testsystem, "_terminate", lambda pid: terminated.append(pid) or True)
    with pytest.raises(SystemExit) as excinfo:
        testsystem._release_stale_server("127.0.0.1", 8000)
    assert excinfo.value.code == 0
    assert terminated == []
    assert "已经在运行" in capsys.readouterr().out


def test_release_stale_server_refuses_foreign_python_listener(monkeypatch):
    """占端口的是别的 Python 程序（命令行里没有本项目入口）：不结束，提示手动处理。"""
    # 源码标记集合里有一个裸 "testsystem"：CI 的检出路径自带这个词（…/work/testsystem/testsystem/.venv/...），
    # 任何 python 子进程的命令行都会被误判成“自己人”。这里把标记钉成必不匹配的值，确定性验证“外来→拒绝”。
    monkeypatch.setattr(testsystem, "_SOURCE_MARKERS", ("/no-such-project-marker",))
    port = free_port()
    child = _spawn_listener(port, "-m", "http.server", str(port))
    try:
        _wait_until_listening(port)
        with pytest.raises(SystemExit) as excinfo:
            testsystem._release_stale_server("127.0.0.1", port)
        # 提示里带平台对应的手动释放命令（Windows 用 taskkill，POSIX 用 kill）
        assert ("taskkill" if os.name == "nt" else "kill") in str(excinfo.value)
        assert child.poll() is None, "不是本系统的进程不能被结束"
    finally:
        child.kill()
        child.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="依赖 Windows 进程镜像校验")
def test_release_stale_server_kills_leftover_python(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    port = free_port()
    # 命令行带上本项目的入口（src/main.py），看起来就是上次异常退出的本系统服务进程
    child = _spawn_listener(port, "src/main.py")
    try:
        _wait_until_listening(port)

        testsystem._release_stale_server("127.0.0.1", port)

        assert testsystem._port_available("127.0.0.1", port)
        assert child.poll() is not None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="依赖 Windows 进程镜像校验")
def test_release_stale_server_kills_pid_recorded_in_pid_file(tmp_path, monkeypatch):
    """命令行取不到时，PID 文件记录的、且确实占着端口的进程也认（两个独立线索对得上）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    port = free_port()
    child = _spawn_listener(port, "-m", "http.server", str(port))
    try:
        _wait_until_listening(port)
        # PID 文件记的是真正在跑服务的进程（uv 的 venv 里 python.exe 是个启动器，监听的是它拉起的解释器）
        (tmp_path / "testsystem.pid").write_text(str(testsystem._listening_pids(port)[0]), encoding="utf-8")
        monkeypatch.setattr(testsystem, "_process_command_line", lambda pid: "")

        testsystem._release_stale_server("127.0.0.1", port)

        assert testsystem._port_available("127.0.0.1", port)
        assert child.poll() is not None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def test_main_restore_runs_restore_instead_of_server(tmp_path, monkeypatch, capsys):
    """带 --restore 时不启动服务，按备份恢复数据目录。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = testsystem_database.Database(data_dir / "testsystem.db")
    database.initialize()
    backup = BackupManager(database).create(auto=True)
    # 恢复前改一下库里的工位号，恢复后应该回到备份时的值
    database.save_setting("station_id", "STATION-CHANGED")
    archive = data_dir / "backups" / backup["name"]
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("--restore 时不应启动服务"))
    monkeypatch.setattr(testsystem.sys, "argv", ["testsystem", "--restore", str(archive), "--data-dir", str(data_dir)])

    testsystem.main()

    restored = testsystem_database.Database(data_dir / "testsystem.db")
    assert restored.setting("station_id") == "STATION-01"
    assert list((data_dir / "restore-previous").glob("*/testsystem.db")), "恢复前的数据应挪到 restore-previous/"
    assert "已从" in capsys.readouterr().out
