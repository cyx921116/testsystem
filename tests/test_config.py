"""运行配置与启动器：testsystem.conf（TOML）、环境变量、命令行参数的优先级；数据目录的统一解析；
日志文件；``--check`` 自检；Linux 分支的端口占用解析（在 Windows 上用假的 lsof 输出测）。"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import testsystem
from testsystem import config
from testsystem.database import Database
from testsystem.flasher import firmware_dir
from testsystem.utils import log_exception


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def same(left: Path, right: Path) -> bool:
    """两个路径指向同一位置（Windows 上临时目录可能有短文件名、大小写差异，解析后再比）。"""
    return left.resolve() == right.resolve()


@pytest.fixture()
def clean(tmp_path, monkeypatch):
    """每条测试从“默认值”出发：清掉 TESTSYSTEM_* 环境变量和登记的启动配置，工作目录切到临时目录。"""
    for name in list(os.environ):
        if name.startswith("TESTSYSTEM_"):
            monkeypatch.delenv(name)
    config.reset_active_settings()
    config._FILE_CACHE.clear()  # type: ignore[attr-defined]
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def freeze(monkeypatch, program: Path) -> None:
    """把当前进程伪装成打包版：sys.frozen = True，可执行文件在 program，解包目录是 program 的上级。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program))
    monkeypatch.setattr(sys, "_MEIPASS", str(program.parent), raising=False)


def write_config(directory: Path, text: str) -> Path:
    path = directory / "testsystem.conf"
    path.write_text(text, encoding="utf-8")
    return path


FULL_CONFIG = """
[server]
host = "0.0.0.0"
port = 9000

[paths]
data_dir = "store"

[security]
secure_cookie = true

[log]
level = "debug"
"""


# ---------- 数据目录与配置文件的位置 ----------


def test_data_dir_defaults_for_source_and_frozen(clean, monkeypatch):
    """源码运行默认 <工作目录>/data；打包版默认程序所在目录的 data/，不随启动时的工作目录变。"""
    assert same(config.data_dir(), clean / "data")
    freeze(monkeypatch, clean / "package" / "testsystem.exe")
    assert same(config.data_dir(), clean / "package" / "data")
    assert config.static_dir() == clean / "package" / "testsystem" / "static"


def test_data_dir_env_beats_file_beats_default(clean, monkeypatch):
    config_file = write_config(clean, 'paths.data_dir = "store"\n')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(config_file))
    assert same(config.data_dir(), clean / "store")  # 相对路径按配置文件所在目录算
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(clean / "from-env"))
    assert same(config.data_dir(), clean / "from-env")


def test_config_file_is_discovered_next_to_program(clean, monkeypatch):
    """没有 TESTSYSTEM_CONFIG 时：打包版找可执行文件所在目录的 testsystem.conf，源码运行找当前工作目录的。"""
    assert config.config_file_path() is None and config.load_settings().port == 8000
    write_config(clean, "[server]\nport = 9001\n")
    assert config.config_file_path() == clean / "testsystem.conf" and config.load_settings().port == 9001

    package = clean / "package"
    package.mkdir()
    freeze(monkeypatch, package / "testsystem.exe")
    assert config.config_file_path() is None
    write_config(package, "[server]\nport = 9002\n")
    assert config.load_settings().port == 9002


def test_missing_config_named_by_env_is_an_error(clean, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(clean / "nope.conf"))
    with pytest.raises(config.ConfigError, match="不存在"):
        config.load_settings()


# ---------- 配置文件内容 ----------


def test_file_settings_read_every_key(clean, monkeypatch):
    path = write_config(clean, FULL_CONFIG)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    settings = config.load_settings()
    assert (settings.host, settings.port, settings.secure_cookie, settings.log_level) == ("0.0.0.0", 9000, True, "debug")
    assert same(settings.data_dir, clean / "store") and same(settings.log_dir, clean / "store" / "logs")
    assert settings.config_path == path


def test_absolute_data_dir_and_unknown_keys(clean, monkeypatch):
    path = write_config(clean, f'[paths]\ndata_dir = "{(clean / "abs").as_posix()}"\nfuture_option = 1\n[server]\nextra = "x"\n')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    settings = config.load_settings()
    assert same(settings.data_dir, clean / "abs") and settings.port == 8000


@pytest.mark.parametrize(("text", "fragment"), [
    ("[server\n", "不是合法的 TOML"),
    ("server = 1\n", "应该是一个段"),
    ('[server]\nport = "abc"\n', "server.port 必须是 1~65535 的整数"),
    ("[server]\nport = 70000\n", "1~65535"),
    ('[server]\nhost = ""\n', "server.host"),
    ('[security]\nsecure_cookie = "yes"\n', "true 或 false"),
    ('[log]\nlevel = "loud"\n', "log.level"),
    ('[paths]\ndata_dir = ""\n', "paths.data_dir"),
])
def test_bad_config_values_name_the_file_and_key(clean, monkeypatch, text, fragment):
    path = write_config(clean, text)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    with pytest.raises(config.ConfigError) as info:
        config.load_settings()
    assert fragment in str(info.value) and str(path) in str(info.value)


def test_config_file_changes_are_picked_up(clean, monkeypatch):
    """改了配置文件就按新内容算（解析结果按修改时间和大小缓存）。"""
    path = write_config(clean, "[server]\nport = 9001\n")
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    assert config.load_settings().port == 9001
    path.write_text("[server]\nport = 9002\n", encoding="utf-8")
    future = time.time() + 5
    os.utime(path, (future, future))
    assert config.load_settings().port == 9002


# ---------- 优先级 ----------


def test_precedence_command_line_then_env_then_file(clean, monkeypatch):
    path = write_config(clean, FULL_CONFIG)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    monkeypatch.setenv("TESTSYSTEM_PORT", "9100")
    settings = config.load_settings({"port": "9200", "host": "127.0.0.1"})
    assert (settings.host, settings.port) == ("127.0.0.1", 9200)
    assert settings.log_level == "debug" and settings.secure_cookie is True  # 没被覆盖的仍来自配置文件
    monkeypatch.delenv("TESTSYSTEM_PORT")
    assert config.load_settings().port == 9000
    monkeypatch.delenv("TESTSYSTEM_CONFIG")
    assert config.load_settings().port == 9000  # 没有环境变量时，当前目录下的 testsystem.conf 仍会被发现
    path.unlink()
    defaults = config.load_settings()
    assert (defaults.port, defaults.host, defaults.log_level, defaults.secure_cookie) == (8000, "127.0.0.1", "info", False)


def test_data_dir_precedence_and_active_settings(clean, monkeypatch):
    path = write_config(clean, FULL_CONFIG)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    assert same(config.data_dir(), clean / "store")
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(clean / "env"))
    assert same(config.data_dir(), clean / "env")
    # 启动器登记配置后，所有模块拿到同一份数据目录：数据库、固件仓都跟着命令行的覆盖走
    settings = config.load_settings({"data_dir": str(clean / "cli")})
    config.set_active_settings(settings)
    assert same(config.data_dir(), clean / "cli") and same(firmware_dir(), clean / "cli" / "firmware")
    assert same(Database().path, clean / "cli" / "testsystem.db")
    config.reset_active_settings()
    assert same(config.data_dir(), clean / "env")


def test_secure_cookie_precedence(clean, monkeypatch):
    assert config.secure_cookie() is False
    path = write_config(clean, FULL_CONFIG)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    assert config.secure_cookie() is True
    monkeypatch.setenv("TESTSYSTEM_SECURE_COOKIE", "false")
    assert config.secure_cookie() is False
    monkeypatch.setenv("TESTSYSTEM_SECURE_COOKIE", "TRUE")
    assert config.secure_cookie() is True


def test_bad_runtime_values_are_reported(clean, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_PORT", "abc")
    with pytest.raises(config.ConfigError, match="TESTSYSTEM_PORT"):
        config.load_settings()
    monkeypatch.delenv("TESTSYSTEM_PORT")
    with pytest.raises(config.ConfigError, match="日志级别"):
        config.load_settings({"log_level": "loud"})
    with pytest.raises(config.ConfigError, match="配置文件不存在"):
        config.load_settings({"config": str(clean / "missing.conf")})


def test_parse_overrides():
    overrides, remaining = testsystem._parse_overrides(
        ["--port", "9000", "--host=0.0.0.0", "--check", "--log-level", "debug", "other"])
    assert overrides == {"port": "9000", "host": "0.0.0.0", "log_level": "debug"}
    assert remaining == ["--check", "other"]
    with pytest.raises(config.ConfigError, match="--port 后面"):
        testsystem._parse_overrides(["--port"])


# ---------- 日志 ----------


def owned_handlers() -> list[logging.Handler]:
    return [handler for handler in logging.getLogger().handlers if getattr(handler, "_testsystem", False)]


def test_configure_logging_writes_to_console_and_file(clean):
    previous_level = logging.getLogger().level
    settings = config.load_settings({"data_dir": str(clean / "here"), "log_level": "warning"})
    log_file = config.configure_logging(settings)
    try:
        assert log_file == clean / "here" / "logs" / "testsystem.log" and log_file.is_file()
        assert len(owned_handlers()) == 2
        config.configure_logging(settings)  # 重复调用不会越装越多
        assert len(owned_handlers()) == 2
        logging.getLogger("uvicorn.access").warning("端口探测 %s", 8000)  # uvicorn 的日志也进同一个文件
        logging.getLogger("testsystem").info("级别不够，不应出现")
        for handler in owned_handlers():
            handler.flush()
        text = log_file.read_text(encoding="utf-8")
        assert "端口探测 8000" in text and "uvicorn.access" in text and "不应出现" not in text
    finally:
        config.reset_logging()
    assert owned_handlers() == [] and logging.getLogger().level == previous_level


def test_log_exception_uses_logging_or_falls_back_to_stderr(clean, capsys, monkeypatch):
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    collector = Collect()
    try:
        try:
            raise ValueError("后台炸了")
        except ValueError:
            with pytest.MonkeyPatch.context() as patch:  # 没有任何日志处理器：退回写标准错误
                patch.setattr(logging.getLogger(), "handlers", [])
                log_exception()
            assert "ValueError: 后台炸了" in capsys.readouterr().err
            logging.getLogger().addHandler(collector)
            log_exception()  # 有日志处理器：走 logging，带堆栈
    finally:
        logging.getLogger().removeHandler(collector)
    assert len(records) == 1 and records[0].getMessage() == "后台任务出错"
    assert records[0].exc_info and records[0].exc_info[0] is ValueError


# ---------- 自检与启动 ----------


def test_check_passes_on_a_fresh_install(clean, capsys):
    data_dir = clean / "data"
    with pytest.raises(SystemExit) as info:
        testsystem.main(["--check", "--data-dir", str(data_dir), "--port", str(free_port())])
    assert info.value.code == 0
    out = capsys.readouterr().out
    assert "自检通过" in out and f"数据目录：{data_dir}" in out and "配置文件：未使用" in out
    assert "[通过] 前端页面文件" in out and "[通过] 数据目录可读写" in out and "[通过] Excel 表格导入" in out
    assert "[提示] 数据库尚未创建" in out
    assert data_dir.is_dir() and not (data_dir / "testsystem.db").exists()  # 自检只建目录，不建库


def test_check_reports_problems(clean, capsys, monkeypatch):
    """前端文件缺失、数据目录不可写、端口被别的程序占着：逐项报问题，退出码 1。"""
    port = free_port()
    child = subprocess.Popen([
        sys.executable, "-c",
        f"import socket, time; s = socket.socket(); s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(60)",
    ])
    monkeypatch.setattr(config, "static_dir", lambda: clean / "no-static")
    blocked = clean / "not-a-directory"  # 用一个文件当数据目录：建不了目录也写不进去
    blocked.write_text("x", encoding="utf-8")
    try:
        deadline = time.monotonic() + 10
        while testsystem._port_available("127.0.0.1", port):
            assert time.monotonic() < deadline, "子进程未能及时占用端口"
            time.sleep(0.05)
        with pytest.raises(SystemExit) as info:
            testsystem.main(["--check", "--data-dir", str(blocked), "--port", str(port)])
        assert info.value.code == 1
        out = capsys.readouterr().out
        assert "[问题] 找不到前端页面文件" in out and "[问题] 数据目录不可读写" in out
        assert f"[问题] 端口 {port} 已被其他程序占用" in out and "自检发现 3 项问题" in out
    finally:
        child.kill()
        child.wait(timeout=10)


def test_main_uses_config_and_passes_it_to_uvicorn(clean, monkeypatch):
    file_port, cli_port = free_port(), free_port()
    path = write_config(
        clean,
        f'[server]\nhost = "0.0.0.0"\nport = {file_port}\n[log]\nlevel = "debug"\n[paths]\ndata_dir = "srv"\n',
    )
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        seen["pid_file"] = testsystem._read_pid_file()
        logging.getLogger("testsystem").info("启动测试日志行")

    monkeypatch.setattr("uvicorn.run", fake_run)
    testsystem.main(["--port", str(cli_port)])
    assert seen["host"] == "0.0.0.0" and seen["port"] == cli_port and seen["log_config"] is None
    assert seen["timeout_graceful_shutdown"] == 3 and seen["pid_file"] == os.getpid()
    log_text = (clean / "srv" / "logs" / "testsystem.log").read_text(encoding="utf-8")
    assert "启动测试日志行" in log_text and f"监听地址：http://0.0.0.0:{cli_port}" in log_text
    assert testsystem._read_pid_file() is None  # 服务退出后 PID 文件清掉
    assert config._ACTIVE is None and owned_handlers() == []  # type: ignore[attr-defined]  # 登记的配置和日志处理器也撤掉


def test_main_reports_config_errors(clean, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_PORT", "abc")
    with pytest.raises(SystemExit) as info:
        testsystem.main([])
    assert "配置错误" in str(info.value) and "TESTSYSTEM_PORT" in str(info.value)
    monkeypatch.delenv("TESTSYSTEM_PORT")
    with pytest.raises(SystemExit, match="--port 后面"):
        testsystem.main(["--port"])
    assert not (clean / "data").exists()  # 配置有问题时不建任何东西


# ---------- Linux 分支 ----------


def test_parse_lsof_pids():
    assert testsystem._parse_lsof_pids("1234\n5678\n\nabc\n1234\n") == [1234, 5678]


def test_listening_pids_uses_lsof_on_posix(monkeypatch):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "4242\n", "")

    monkeypatch.setattr(testsystem.os, "name", "posix")
    monkeypatch.setattr(testsystem.subprocess, "run", fake_run)
    assert testsystem._listening_pids(8000) == [4242]
    assert commands == [["lsof", "-nP", "-tiTCP:8000", "-sTCP:LISTEN"]]


def test_listening_pids_survives_missing_lsof(monkeypatch):
    """精简的 Linux / 容器里可能没装 lsof：当作查不到，不报错。"""
    def missing(command, **kwargs):
        raise FileNotFoundError("lsof")

    monkeypatch.setattr(testsystem.os, "name", "posix")
    monkeypatch.setattr(testsystem.subprocess, "run", missing)
    assert testsystem._listening_pids(8000) == []
