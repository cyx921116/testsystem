from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import testsystem
from testsystem import config as testsystem_config
from testsystem import database as testsystem_database
from testsystem.backup import BackupManager

NETSTAT_SAMPLE = """
活动连接

  协议    本地地址          外部地址        状态           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       5678
  TCP    127.0.0.1:8000         127.0.0.1:51000        TIME_WAIT       0
  TCP    127.0.0.1:8001         0.0.0.0:0              LISTENING       9999
  TCP    [::]:8000              [::]:0                  LISTENING       5678
  UDP    0.0.0.0:500            *:*                                    4321
"""


def fake_server_run(monkeypatch, seen: dict, *, fail: str = "", interrupt: bool = False) -> None:
    """把 ``uvicorn.Server.run`` 换掉，不真起服务。

    main() 现在用 ``uvicorn.Server(config).run()`` 启动（在线更新安装时要拿到 server 句柄做
    优雅停机），以前 mock ``uvicorn.run`` 的写法拦不住它——真实的服务器会在测试里一直跑。
    这里记录 config 里的关键项（等价于以前 ``uvicorn.run`` 收到的 kwargs）与运行中的 PID 文件。
    """

    def run(self, *args, **kwargs):
        if fail:
            pytest.fail(fail)
        if interrupt:
            raise KeyboardInterrupt
        seen["app"] = self.config.app
        seen["config"] = self.config
        seen["pid"] = testsystem._read_pid_file()
        seen["kwargs"] = {
            "host": self.config.host,
            "port": self.config.port,
            "timeout_graceful_shutdown": self.config.timeout_graceful_shutdown,
            "log_config": self.config.log_config,
            "ssl_certfile": getattr(self.config, "ssl_certfile", None),
            "ssl_keyfile": getattr(self.config, "ssl_keyfile", None),
        }

    monkeypatch.setattr("uvicorn.Server.run", run, raising=True)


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
    fake_server_run(monkeypatch, seen)
    testsystem.main()
    assert seen["pid"] == testsystem.os.getpid()
    assert seen["kwargs"]["timeout_graceful_shutdown"] == 3
    assert testsystem._read_pid_file() is None


def test_main_hub_mode_uses_hub_app(tmp_path, monkeypatch):
    """--hub 启动主数据服务端：加载 Hub 应用而不是测试终端，PID 文件同样清理。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    seen: dict = {}
    fake_server_run(monkeypatch, seen)
    testsystem.main(["--hub"])
    assert seen["app"].title == "Pilot 主数据服务端"
    assert testsystem._read_pid_file() is None


def test_main_removes_pid_file_on_keyboard_interrupt(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    fake_server_run(monkeypatch, {}, interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        testsystem.main()
    assert testsystem._read_pid_file() is None


class _FakeServer:
    """带可翻转 started 标记的假 uvicorn.Server：直接驱动 _open_browser_when_ready 的等待循环。"""

    def __init__(self, started: bool = True):
        self.started = started


def _wait_browser(opened: list, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not opened and time.monotonic() < deadline:
        time.sleep(0.05)


def test_open_browser_when_ready_opens_console_url(monkeypatch):
    """服务就绪（server.started=True）后用默认浏览器打开控制台首页；
    监听 0.0.0.0 时本机访问用 127.0.0.1，TLS 时用 https。"""
    import types

    opened: list = []
    monkeypatch.setattr(testsystem.webbrowser, "open", lambda url, new=0: opened.append(url) or True)
    settings = types.SimpleNamespace(host="0.0.0.0", port=8000, tls=False)
    testsystem._open_browser_when_ready(_FakeServer(started=True), settings)
    _wait_browser(opened)
    assert opened == ["http://127.0.0.1:8000/"]

    settings = types.SimpleNamespace(host="192.168.1.10", port=8443, tls=True)
    testsystem._open_browser_when_ready(_FakeServer(started=True), settings)
    _wait_browser(opened)
    assert opened[-1] == "https://192.168.1.10:8443/"


def test_open_browser_when_ready_gives_up_if_server_never_starts(monkeypatch):
    """启动失败（started 一直 False）时不会打开任何页面（守护线程等满 30 秒后自行退出）。"""
    import types

    opened: list = []
    monkeypatch.setattr(testsystem.webbrowser, "open", lambda url, new=0: opened.append(url) or True)
    settings = types.SimpleNamespace(host="127.0.0.1", port=8000, tls=False)
    testsystem._open_browser_when_ready(_FakeServer(started=False), settings)
    assert not opened  # 立即断言：started=False 时不可能触发打开


def test_main_browser_flag_wiring(tmp_path, monkeypatch):
    """终端角色默认挂浏览器线程；--no-browser 或 TESTSYSTEM_NO_BROWSER=1 时不挂；--hub 不挂。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    seen: dict = {}
    fake_server_run(monkeypatch, seen)
    calls: list = []
    monkeypatch.setattr(testsystem, "_open_browser_when_ready", lambda server, settings: calls.append(server))
    monkeypatch.delenv("TESTSYSTEM_NO_BROWSER", raising=False)

    testsystem.main()
    assert len(calls) == 1  # 终端角色默认打开

    testsystem.main(["--no-browser"])
    assert len(calls) == 1  # 参数关闭后不再挂

    monkeypatch.setenv("TESTSYSTEM_NO_BROWSER", "1")
    testsystem.main()
    assert len(calls) == 1  # 环境变量同样关闭

    monkeypatch.delenv("TESTSYSTEM_NO_BROWSER", raising=False)
    testsystem.main(["--hub"])
    assert len(calls) == 1  # hub/cloud 是服务器端服务，不替管理员弹浏览器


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


def test_process_role_recognizes_role_from_command_line(monkeypatch):
    """三种角色共用同一个 exe：按命令行里的 --hub / --cloud 区分为不同角色。"""
    cases = {
        r'"D:\dist\testsystem\testsystem.exe"': "terminal",
        r'"D:\dist\testsystem\testsystem.exe" --hub': "hub",
        r'"D:\dist\testsystem\testsystem.exe" --cloud --port 8200': "cloud",
        r'"C:\Python\python.exe" "D:\work\src\main.py" --hub': "hub",
        r'"C:\Python\python.exe" -m uvicorn testsystem.app:app --port 8000': "terminal",
        r'"D:\work\.venv\Scripts\testsystem-hub.exe" --port 8100': "hub",
        r'"D:\work\.venv\Scripts\testsystem-cloud.exe"': "cloud",
    }
    for command, expected in cases.items():
        monkeypatch.setattr(testsystem, "_process_command_line", lambda pid, command=command: command)
        assert testsystem._process_role(4242) == expected, command


def test_process_role_falls_back_to_image_name(monkeypatch):
    """命令行取不到时看镜像名能不能分出 hub / cloud；普通 testsystem.exe 分不出角色返回 None。"""
    monkeypatch.setattr(testsystem, "_process_command_line", lambda pid: "")
    for image, expected in {
        "testsystem-hub.exe": "hub",
        "testsystem-cloud.exe": "cloud",
        "testsystem.exe": None,
    }.items():
        monkeypatch.setattr(testsystem, "_process_image", lambda pid, image=image: image)
        assert testsystem._process_role(4242) == expected


def test_release_stale_server_refuses_to_kill_other_role_process(monkeypatch, capsys):
    """Hub 误配到终端端口时，不能因为打包版同名 exe 就把正在跑的终端当残留进程结束掉。"""
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_probe_running_service", lambda *args, **kwargs: False)
    monkeypatch.setattr(testsystem, "_read_pid_file", lambda: None)
    monkeypatch.setattr(testsystem, "_listening_pids", lambda port: [4242])
    monkeypatch.setattr(testsystem, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(testsystem, "_is_our_process", lambda pid: True)
    monkeypatch.setattr(testsystem, "_process_role", lambda pid: "terminal")
    terminated: list[int] = []
    monkeypatch.setattr(testsystem, "_terminate", lambda pid: terminated.append(pid) or True)
    with pytest.raises(SystemExit) as excinfo:
        testsystem._release_stale_server("127.0.0.1", 8000, services=("hub",), role="hub")
    assert excinfo.value.code == 1
    assert terminated == []
    output = capsys.readouterr().out
    assert "测试终端" in output and "不会结束" in output


def test_release_stale_server_kills_same_role_leftover(monkeypatch):
    """同一角色的残留进程仍然照常清理（角色保护不能把正常的残留清理挡住）。"""
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_probe_running_service", lambda *args, **kwargs: False)
    monkeypatch.setattr(testsystem, "_read_pid_file", lambda: None)
    monkeypatch.setattr(testsystem, "_listening_pids", lambda port: [4242])
    monkeypatch.setattr(testsystem, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(testsystem, "_is_our_process", lambda pid: True)
    monkeypatch.setattr(testsystem, "_process_role", lambda pid: "hub")
    terminated: list[int] = []
    monkeypatch.setattr(testsystem, "_terminate", lambda pid: terminated.append(pid) or True)
    monkeypatch.setattr(testsystem, "_wait_port_free", lambda host, port: True)
    testsystem._release_stale_server("127.0.0.1", 8100, services=("hub",), role="hub")
    assert terminated == [4242]


def test_release_stale_server_does_not_guess_frozen_other_role(monkeypatch, capsys):
    """打包版同名进程确认不了角色、又不是当前 PID 文件记录的那个：宁可提示也不结束。"""
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_probe_running_service", lambda *args, **kwargs: False)
    monkeypatch.setattr(testsystem, "_read_pid_file", lambda: None)
    monkeypatch.setattr(testsystem, "_listening_pids", lambda port: [4242])
    monkeypatch.setattr(testsystem, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(testsystem, "_is_our_process", lambda pid: True)
    monkeypatch.setattr(testsystem, "_process_role", lambda pid: None)
    monkeypatch.setattr(testsystem.sys, "frozen", True, raising=False)
    monkeypatch.setattr(testsystem.sys, "executable", r"D:\dist\testsystem\testsystem.exe")
    terminated: list[int] = []
    monkeypatch.setattr(testsystem, "_terminate", lambda pid: terminated.append(pid) or True)
    with pytest.raises(SystemExit):
        testsystem._release_stale_server("127.0.0.1", 8100, services=("hub",), role="hub")
    assert terminated == []
    assert "无法确认它属于哪个角色" in capsys.readouterr().out


def test_release_stale_server_leaves_healthy_running_instance_alone(monkeypatch, capsys):
    """上一次启动的服务还活着（能应答健康检查）：不重复启动，更不能把它结束掉。"""
    monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
    monkeypatch.setattr(testsystem, "_probe_running_service", lambda *args, **kwargs: True)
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
    fake_server_run(monkeypatch, {}, fail="--restore 时不应启动服务")
    monkeypatch.setattr(testsystem.sys, "argv", ["testsystem", "--restore", str(archive), "--data-dir", str(data_dir)])

    testsystem.main()

    restored = testsystem_database.Database(data_dir / "testsystem.db")
    assert restored.setting("station_id") == "STATION-01"
    assert list((data_dir / "restore-previous").glob("*/testsystem.db")), "恢复前的数据应挪到 restore-previous/"
    assert "已从" in capsys.readouterr().out


def test_hub_check_uses_given_data_dir(tmp_path, capsys):
    """--hub --check 自检要按命令行数据目录定位 hub.db（而不是默认 data/）。"""
    from testsystem.hub import check_main

    settings = testsystem_config.load_settings(
        {"data_dir": str(tmp_path), "port": str(free_port())},
        config_name=testsystem_config.HUB_CONFIG_FILE_NAME,
        default_port=testsystem_config.HUB_DEFAULT_PORT,
        default_data_dir_value=tmp_path / "hub-data",
    )
    assert check_main(settings) == 0
    output = capsys.readouterr().out
    assert str(tmp_path / "hub.db") in output


def test_main_cloud_mode_uses_cloud_app(tmp_path, monkeypatch):
    """--cloud 启动云端汇总服务：加载云端应用（不是终端、也不是厂内 Hub），PID 文件同样清理。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    seen: dict = {}
    fake_server_run(monkeypatch, seen)
    testsystem.main(["--cloud"])
    assert seen["app"].title == "Pilot 云端汇总服务"
    assert seen["kwargs"]["ssl_certfile"] is None, "没配证书就是纯 HTTP"
    assert testsystem._read_pid_file() is None


def test_main_rejects_hub_and_cloud_together(tmp_path, monkeypatch):
    """一个进程只能是一种角色。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    fake_server_run(monkeypatch, {}, fail="不应启动服务")
    with pytest.raises(SystemExit, match="不能同时使用"):
        testsystem.main(["--hub", "--cloud"])


def test_main_passes_tls_files_to_uvicorn(tmp_path, monkeypatch):
    """配置了证书与私钥：以 HTTPS 监听（uvicorn 直接加载证书），健康检查也改走 HTTPS。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESTSYSTEM_PORT", str(free_port()))
    conf = tmp_path / "testsystem.conf"
    conf.write_text('[server]\nssl_certfile = "certs/fullchain.pem"\nssl_keyfile = "certs/privkey.pem"', encoding="utf-8")
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(conf))
    seen: dict = {}
    fake_server_run(monkeypatch, seen)
    monkeypatch.setattr(testsystem, "_release_stale_server", lambda *args, **kwargs: seen.update(release_args=args, release_kwargs=kwargs))
    testsystem.main()
    assert seen["kwargs"]["ssl_certfile"] == str(tmp_path / "certs" / "fullchain.pem")
    assert seen["kwargs"]["ssl_keyfile"] == str(tmp_path / "certs" / "privkey.pem")
    assert seen["release_kwargs"]["tls"] is True


def _serve_health(port: int, service: str) -> ThreadingHTTPServer:
    """起一个只会应答 /api/health 的本地 HTTP 服务（模拟正在运行的 Hub）。"""
    body = json.dumps({"status": "ok", "service": service, "role": "hub"}).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_release_stale_server_leaves_running_hub_alone(monkeypatch, capsys):
    """已在正常运行的 Hub 再启动一次：必须识别成“服务已在运行”并退出，绝不能当成残留进程结束掉。

    以前健康检查只认终端的 service=testsystem，而 Hub 报的是 hub——第二次启动会把正在跑的 Hub
    当成“上次异常退出的进程”结束掉，正在进行的同步随之中断。
    """
    server = _serve_health(free_port(), "hub")
    port = server.server_address[1]
    try:
        monkeypatch.setattr(testsystem, "_port_available", lambda host, port: False)
        terminated: list[int] = []
        monkeypatch.setattr(testsystem, "_terminate", lambda pid: terminated.append(pid) or True)
        with pytest.raises(SystemExit) as excinfo:
            testsystem._release_stale_server("127.0.0.1", port, services=("hub",))
        assert excinfo.value.code == 0
        assert terminated == []
        assert "已经在运行" in capsys.readouterr().out
        # 终端自己的端口探测不认 Hub：终端端口上应答的是 Hub，对终端来说就是别的程序占着
        assert not testsystem._probe_running_service("127.0.0.1", port)
    finally:
        server.shutdown()
        server.server_close()


def test_cloud_check_reports_plain_http_as_a_hint(tmp_path, capsys):
    """--cloud --check：按角色打印站点目录；没配 HTTPS 只提示（能启动），不算失败。"""
    from testsystem.hub import check_main

    settings = testsystem_config.load_settings(
        {"data_dir": str(tmp_path), "port": str(free_port())},
        config_name=testsystem_config.CLOUD_CONFIG_FILE_NAME,
        default_port=testsystem_config.CLOUD_DEFAULT_PORT,
        default_data_dir_value=tmp_path / "cloud-data",
        default_login_hints=False,
    )
    assert check_main(settings, "cloud") == 0
    output = capsys.readouterr().out
    assert "云端汇总服务" in output and str(tmp_path / "sites") in output
    assert "[提示] 没有配置 HTTPS" in output


def test_data_dir_write_error_creates_and_probes_directory(tmp_path):
    """探针函数：能写时顺带把目录建出来并返回 None（探针文件写完即删）；建不了目录就返回那个 OSError。"""
    fresh = tmp_path / "nested" / "data"
    assert testsystem._data_dir_write_error(fresh) is None
    assert fresh.is_dir() and list(fresh.iterdir()) == []

    blocked = tmp_path / "not-a-directory"  # 用一个文件当数据目录：建不了目录也写不进去
    blocked.write_text("x", encoding="utf-8")
    assert isinstance(testsystem._data_dir_write_error(blocked), OSError)


def test_main_refuses_unwritable_data_dir_before_starting_server(tmp_path, monkeypatch):
    """数据目录不可写（典型：发布包放进 C:\\Program Files，又没用管理员身份运行）：三种角色都在启动前
    拦下、说清处理办法后退出。以前要等到 lifespan 里建表失败才退出，控制台上是一百多行调用栈，
    真正的原因在最后一行，默认窗口高度下看不到。"""
    blocked = tmp_path / "not-a-directory"  # 用一个文件当数据目录：建不了目录也写不进去
    blocked.write_text("x", encoding="utf-8")
    fake_server_run(monkeypatch, {}, fail="数据目录不可写时不应启动服务")
    port = str(free_port())
    # Hub / 云端已迁到 NAS 容器部署，发布包不再附带其启动脚本：没有随包脚本的角色（launcher=None）提示改成命令行方式
    roles = ((["--hub"], "主数据服务端（Hub）", None), ([], "测试终端", "启动.bat"), (["--cloud"], "云端汇总服务（Cloud）", None))
    for arguments, label, launcher in roles:
        with pytest.raises(SystemExit) as excinfo:
            testsystem.main([*arguments, "--data-dir", str(blocked), "--port", port])
        message = str(excinfo.value)
        assert message.splitlines()[0] == f"数据目录不可写，{label}无法启动：{blocked}"
        assert "数据库、固件仓和日志都放在数据目录里" in message and "处理办法" in message
        assert "--data-dir" in message and "新目录是空库" in message
        if os.name == "nt":
            assert "C:\\Program Files" in message and "C:\\Pilot\\" in message  # 只有 C 盘的电脑也照着做得到
            if launcher:
                assert f"右键「{launcher}」选「以管理员身份运行」" in message
            else:
                assert "以管理员身份打开命令提示符" in message
                assert "启动主服务端.bat" not in message and "启动云端服务.bat" not in message
        assert testsystem_config._ACTIVE is None  # type: ignore[attr-defined]  # 提前退出也要撤掉登记的配置


def test_server_uses_selector_event_loop_on_windows_only(tmp_path, monkeypatch):
    """Windows 上服务用 Selector 事件循环，其他平台不动 uvicorn 的默认。

    Windows 默认的 Proactor 循环在 0.0.0.0 上监听时挂着一个 AcceptEx，网卡地址一变（DHCP 换址、Wi-Fi
    重连）就以 WinError 64「指定的网络名不再可用」失败，asyncio 随即关掉监听套接字且不再重开：进程
    还在，但再也接不了新连接（CPython gh-93821，3.14.11 起才修）。
    """
    import asyncio

    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    seen: dict = {}
    fake_server_run(monkeypatch, seen)

    monkeypatch.setattr(testsystem.sys, "platform", "win32")
    testsystem.main(["--hub", "--port", str(free_port())])
    assert seen["config"].loop == "testsystem:selector_loop"
    loop = seen["config"].get_loop_factory()()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()

    monkeypatch.setattr(testsystem.sys, "platform", "linux")
    testsystem.main(["--hub", "--port", str(free_port())])
    assert seen["config"].loop == "auto"
