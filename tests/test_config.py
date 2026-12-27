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
    """源码运行默认 <工作目录>/data；打包版默认程序目录**上一级**的 data/（与程序目录并列：在线更新换掉
    程序目录时数据原地不动），不随启动时的工作目录变。"""
    assert same(config.data_dir(), clean / "data")
    freeze(monkeypatch, clean / "kit" / "testsystem" / "testsystem.exe")
    assert same(config.data_dir(), clean / "kit" / "data")
    assert same(config.data_dir_for("hub-data"), clean / "kit" / "hub-data")
    assert same(config.data_dir_for("cloud-data"), clean / "kit" / "cloud-data")
    # freeze() 把解包目录设成程序目录本身，所以静态目录在 <程序目录>/testsystem/static
    assert config.static_dir() == clean / "kit" / "testsystem" / "testsystem" / "static"


def test_data_dir_env_beats_file_beats_default(clean, monkeypatch):
    config_file = write_config(clean, 'paths.data_dir = "store"\n')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(config_file))
    assert same(config.data_dir(), clean / "store")  # 相对路径按配置文件所在目录算
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(clean / "from-env"))
    assert same(config.data_dir(), clean / "from-env")


def test_config_file_is_discovered_next_to_program(clean, monkeypatch):
    """没有 TESTSYSTEM_CONFIG 时：源码运行找当前工作目录的 testsystem.conf；打包版先找程序目录**上一级**的
    （新布局，与启动脚本同级），没有再找程序目录里的（0.15.1 及更早的老布局）；两处都有时外面那份优先。"""
    assert config.config_file_path() is None and config.load_settings().port == 8000
    write_config(clean, "[server]\nport = 9001\n")
    assert config.config_file_path() == clean / "testsystem.conf" and config.load_settings().port == 9001
    (clean / "testsystem.conf").unlink()

    kit = clean / "kit"
    program = kit / "testsystem"
    program.mkdir(parents=True)
    freeze(monkeypatch, program / "testsystem.exe")
    assert config.config_file_path() is None
    # 老布局：配置文件在程序目录里面
    write_config(program, "[server]\nport = 9002\n")
    assert same(config.config_file_path(), program / "testsystem.conf") and config.load_settings().port == 9002
    # 新布局：程序目录上一级的那份优先
    write_config(kit, "[server]\nport = 9003\n")
    assert same(config.config_file_path(), kit / "testsystem.conf") and config.load_settings().port == 9003


def legacy_kit(clean: Path, monkeypatch, *, conf: str = "") -> tuple[Path, Path, Path]:
    """搭一个 0.15.1 及更早的老布局：程序目录 kit/testsystem/ 里有 testsystem.conf 与带库的 data/。"""
    kit = clean / "kit"
    program = kit / "testsystem"
    program.mkdir(parents=True)
    freeze(monkeypatch, program / "testsystem.exe")
    if conf:
        write_config(program, conf)
    legacy_data = program / "data"
    legacy_data.mkdir()
    (legacy_data / "testsystem.db").write_bytes(b"SQLite format 3\x00 old data")
    (legacy_data / "testsystem.pid").write_text("4242", encoding="utf-8")
    return kit, program, legacy_data


def test_legacy_layout_is_migrated_out_of_program_dir(clean, monkeypatch):
    """老布局第一次启动：程序目录里的配置文件与数据目录挪到程序目录外面（配置里相对的 data 跟着配置文件走）。"""
    kit, program, legacy_data = legacy_kit(clean, monkeypatch, conf='[paths]\ndata_dir = "data"\n[server]\nport = 8005\n')
    notes, fallback = config.migrate_legacy_layout("data", "testsystem.conf", "testsystem.db")
    assert fallback is None
    assert same(config.config_file_path(), kit / "testsystem.conf") and not (program / "testsystem.conf").exists()
    assert not legacy_data.exists()
    assert (kit / "data" / "testsystem.db").is_file() and (kit / "data" / "testsystem.pid").is_file()
    settings = config.load_settings()
    assert same(settings.data_dir, kit / "data") and settings.port == 8005
    assert any("配置文件已迁到程序目录外面" in note for note in notes)
    assert any("数据目录已迁到程序目录外面" in note for note in notes)


def test_legacy_layout_migration_only_when_unambiguous(clean, monkeypatch):
    """外面已经有数据目录时里面的原样留着（只提示）；配置把数据目录明确指到程序目录里时不动；
    用 TESTSYSTEM_CONFIG 显式指定配置文件时不挪它；源码运行不迁移。"""
    kit, program, legacy_data = legacy_kit(clean, monkeypatch, conf="[server]\nport = 8001\n")
    (kit / "data").mkdir()
    (kit / "data" / "testsystem.db").write_bytes(b"SQLite format 3\x00 newer data")
    notes, fallback = config.migrate_legacy_layout("data", "testsystem.conf", "testsystem.db")
    assert fallback is None
    assert legacy_data.is_dir() and (legacy_data / "testsystem.db").is_file()
    assert (kit / "data" / "testsystem.db").read_bytes().endswith(b"newer data")
    assert any("旧的数据目录" in note for note in notes)

    # 配置把数据目录指到程序目录里面（绝对路径）：不改配置、不挪数据，留给在线更新脚本在换目录时挪
    kit2, program2, legacy_data2 = legacy_kit(
        clean / "second", monkeypatch,
        conf=f'[paths]\ndata_dir = "{(clean / "second" / "kit" / "testsystem" / "data").as_posix()}"\n',
    )
    notes, fallback = config.migrate_legacy_layout("data", "testsystem.conf", "testsystem.db")
    assert fallback is None and legacy_data2.is_dir()
    assert any("指到了程序目录里面" in note for note in notes)
    assert same(config.load_settings().data_dir, legacy_data2)

    # 显式指定配置文件：不挪它（数据目录仍然按它算出来的位置迁出去）
    kit3, program3, legacy_data3 = legacy_kit(clean / "third", monkeypatch, conf="[server]\nport = 8003\n")
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(program3 / "testsystem.conf"))
    notes, fallback = config.migrate_legacy_layout("data", "testsystem.conf", "testsystem.db")
    assert fallback is None
    assert (program3 / "testsystem.conf").is_file() and not (kit3 / "testsystem.conf").exists()
    assert not legacy_data3.exists() and (kit3 / "data" / "testsystem.db").is_file()
    assert not any("配置文件" in note for note in notes)
    monkeypatch.delenv("TESTSYSTEM_CONFIG")

    # 源码运行：什么都不做（legacy_kit 会重新冻结，所以建完目录再解冻）
    kit4, program4, legacy_data4 = legacy_kit(clean / "fourth", monkeypatch, conf="[server]\nport = 8004\n")
    monkeypatch.delattr(sys, "frozen", raising=False)
    notes, fallback = config.migrate_legacy_layout("data", "testsystem.conf", "testsystem.db")
    assert fallback is None and notes == []
    assert (program4 / "testsystem.conf").is_file() and legacy_data4.is_dir() and not (kit4 / "data").exists()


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


def test_hub_section_provisions_sync_settings(clean, monkeypatch):
    """[hub] 段预置“数据同步”的几项：只带写了的项，其余是 None（仍由页面管理）；清单里不打印接入码。"""
    path = write_config(clean, '[hub]\nurl = "http://192.168.1.10:8100"\nenroll_code = "7KPT-9XRD-2MWF-QHBN"\n')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    settings = config.load_settings()
    assert settings.hub.items() == {"url": "http://192.168.1.10:8100", "enroll_code": "7KPT-9XRD-2MWF-QHBN"}
    assert settings.hub.enabled is None and settings.hub.discovery is None and settings.hub.discovery_port is None
    hub_line = next(line for line in config.describe(settings) if line.startswith("数据同步预置"))
    assert "主服务端地址 http://192.168.1.10:8100" in hub_line and "接入码已预置" in hub_line
    assert "7KPT" not in "\n".join(config.describe(settings)), "接入码是凭据，不打印"

    # 没写 [hub] 段（或一项都没写）：不预置任何项，清单里也没有这一行
    assert config.HubProvision().items() == {}
    path.write_text("[server]\nport = 9001\n", encoding="utf-8")
    future = time.time() + 5
    os.utime(path, (future, future))
    plain = config.load_settings()
    assert plain.hub.items() == {} and plain.port == 9001
    assert not any(line.startswith("数据同步预置") for line in config.describe(plain))


def test_hub_provision_switches_and_env_beats_file(clean, monkeypatch):
    """[hub] 段的开关类项只认 true / false；TESTSYSTEM_HUB_* 环境变量优先于配置文件，没覆盖的仍取配置文件。"""
    path = write_config(
        clean, '[hub]\nurl = "http://192.168.1.10:8100"\nenabled = false\ndiscovery = true\ndiscovery_port = 8200\n'
    )
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    assert config.load_settings().hub.items() == {
        "url": "http://192.168.1.10:8100", "enabled": False, "discovery": True, "discovery_port": 8200,
    }
    for name, value in (
        ("TESTSYSTEM_HUB_URL", "https://hub.example.com"),
        ("TESTSYSTEM_HUB_ENABLED", "1"),
        ("TESTSYSTEM_HUB_DISCOVERY", "off"),
        ("TESTSYSTEM_HUB_ENROLL_CODE", "  AAAA-BBBB-CCCC-DDDD "),
        ("TESTSYSTEM_HUB_DISCOVERY_PORT", "8300"),
    ):
        monkeypatch.setenv(name, value)
    assert config.load_settings().hub.items() == {
        "url": "https://hub.example.com", "enabled": True, "discovery": False, "discovery_port": 8300,
        "enroll_code": "AAAA-BBBB-CCCC-DDDD",
    }
    monkeypatch.delenv("TESTSYSTEM_HUB_URL")
    assert config.load_settings().hub.url == "http://192.168.1.10:8100", "去掉环境变量就回到配置文件"


def test_hub_discovery_port_accepts_zero(clean, monkeypatch):
    """Hub 写 discovery_port = 0 表示本部署不提供自动发现（配置样例里就这么写）：配置文件与环境变量都认。"""
    path = write_config(clean, "[hub]\ndiscovery_port = 0\n")
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    assert config.load_settings().hub.discovery_port == 0
    monkeypatch.setenv("TESTSYSTEM_HUB_DISCOVERY_PORT", "0")
    assert config.load_settings().hub.discovery_port == 0


@pytest.mark.parametrize(("text", "env", "fragment"), [
    ('[hub]\nurl = ""\n', {}, "hub.url 应该是主服务端的地址"),
    ("[hub]\nurl = 12\n", {}, "hub.url 应该是主服务端的地址"),
    ('[hub]\nenroll_code = ""\n', {}, "hub.enroll_code 应该是接入码"),
    ('[hub]\nenabled = "yes"\n', {}, "hub.enabled 只能是 true 或 false"),
    ("[hub]\ndiscovery = 1\n", {}, "hub.discovery 只能是 true 或 false"),
    ("[hub]\ndiscovery_port = 70000\n", {}, "hub.discovery_port 必须在 0~65535 之间"),
    ("[hub]\ndiscovery_port = -1\n", {}, "hub.discovery_port 必须在 0~65535 之间"),
    ("", {"TESTSYSTEM_HUB_URL": "192.168.1.10:8100"}, "主服务端地址必须以 http:// 或 https:// 开头"),
    ("", {"TESTSYSTEM_HUB_ENABLED": "maybe"}, "TESTSYSTEM_HUB_ENABLED 只能是 true 或 false"),
    ("", {"TESTSYSTEM_HUB_DISCOVERY": "maybe"}, "TESTSYSTEM_HUB_DISCOVERY 只能是 true 或 false"),
    ("", {"TESTSYSTEM_HUB_DISCOVERY_PORT": "abc"}, "TESTSYSTEM_HUB_DISCOVERY_PORT 必须是 0~65535 的整数"),
    ('[hub]\nstation_code = ""\n', {}, "hub.station_code 应该是工站编号"),
    ('[hub]\nstation_code = "*"\n', {}, "hub.station_code 应该是工站编号"),
])
def test_bad_hub_provision_values_name_the_key(clean, monkeypatch, text, env, fragment):
    path = write_config(clean, text)
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(config.ConfigError) as info:
        config.load_settings()
    assert fragment in str(info.value), str(info.value)
    if text:
        assert str(path) in str(info.value)


def test_station_code_provision_and_apply(clean, monkeypatch):
    """[hub] station_code 支持文件/环境变量预置；apply_provisioning 同步锁定 station_id 与同步工站编号。"""
    from testsystem.hubsync import hub_settings

    path = write_config(clean, '[hub]\nurl = "http://192.168.0.164:8100"\nenabled = true\nstation_code = "002"\n')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    s = config.load_settings()
    assert s.hub.items()["station_code"] == "002"
    monkeypatch.setenv("TESTSYSTEM_HUB_STATION_CODE", " 003 ")
    s = config.load_settings()
    assert s.hub.items()["station_code"] == "003"

    db = Database(clean / "term.db")
    db.initialize()
    hub_settings.apply_provisioning(db, s.hub.items())
    assert db.setting("station_id") == "003"
    hc = hub_settings.load_config(db)
    assert hc["station_code"] == "003" and hc["url"] == "http://192.168.0.164:8100"
    assert hub_settings.effective_station(db, hc) == "003"
    assert "station_code" in hub_settings.managed_keys(db)


def test_parse_overrides():
    overrides, remaining = testsystem._parse_overrides(
        ["--port", "9000", "--host=0.0.0.0", "--check", "--log-level", "debug", "other"])
    assert overrides == {"port": "9000", "host": "0.0.0.0", "log_level": "debug"}
    assert remaining == ["--check", "other"]
    with pytest.raises(config.ConfigError, match="--port 后面"):
        testsystem._parse_overrides(["--port"])


# ---------- HTTPS 与各角色默认值 ----------


def test_tls_files_are_resolved_and_turn_on_secure_cookie(clean, monkeypatch):
    """[server] ssl_certfile / ssl_keyfile：相对路径按配置文件所在目录算；配了证书就是 HTTPS 部署，
    会话 Cookie 默认带 Secure 标记（显式写 false 才不带）。"""
    (clean / "certs").mkdir()
    path = write_config(clean, '[server]\nssl_certfile = "certs/fullchain.pem"\nssl_keyfile = "certs/privkey.pem"')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    settings = config.load_settings()
    assert settings.tls
    assert same(settings.ssl_certfile, clean / "certs" / "fullchain.pem")
    assert same(settings.ssl_keyfile, clean / "certs" / "privkey.pem")
    assert settings.secure_cookie is True
    assert "监听地址：https://127.0.0.1:8000（仅本机可访问）" in config.describe(settings)

    path.write_text(
        '[server]\nssl_certfile = "certs/fullchain.pem"\nssl_keyfile = "certs/privkey.pem"\n[security]\nsecure_cookie = false',
        encoding="utf-8",
    )
    future = time.time() + 5
    os.utime(path, (future, future))
    assert config.load_settings().secure_cookie is False


def test_tls_files_must_come_as_a_pair(clean, monkeypatch):
    path = write_config(clean, '[server]\nssl_certfile = "certs/fullchain.pem"')
    monkeypatch.setenv("TESTSYSTEM_CONFIG", str(path))
    with pytest.raises(config.ConfigError, match="必须同时填写"):
        config.load_settings()
    monkeypatch.delenv("TESTSYSTEM_CONFIG")
    path.write_text("[server]\nport = 9001\n", encoding="utf-8")
    future = time.time() + 5
    os.utime(path, (future, future))
    assert config.load_settings().tls is False, "不配证书的部署行为不变"


def test_role_specific_defaults_for_login_hints_and_port(clean):
    """默认端口按角色区分；登录页初始账号明文提示各角色缺省全部关闭，显式 login_hints=true 才开。"""
    cloud = config.load_settings(
        config_name=config.CLOUD_CONFIG_FILE_NAME,
        default_port=config.CLOUD_DEFAULT_PORT,
        default_data_dir_value=clean / "cloud-data",
        default_login_hints=False,
    )
    assert (cloud.port, cloud.login_hints, cloud.secure_cookie) == (8200, False, False)
    assert config.load_settings().login_hints is False
    assert config.login_hints_enabled() is False
    write_config(clean, "[security]\nlogin_hints = true\n")
    assert config.load_settings().login_hints is True
    assert (config.HUB_DEFAULT_PORT, config.HUB_CONFIG_FILE_NAME) == (8100, "testsystem-hub.conf")
    assert (config.CLOUD_DEFAULT_PORT, config.CLOUD_CONFIG_FILE_NAME, config.CLOUD_DATA_DIR_NAME) == (
        8200, "testsystem-cloud.conf", "cloud-data")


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


def test_check_stdout_cp1252_console_does_not_crash_on_chinese(clean, monkeypatch) -> None:
    """PyInstaller 冻结包在 cp1252 区域设置机器上 stdout 默认 cp1252：自检打印中文不能 UnicodeEncodeError。"""
    import io

    buf = io.BytesIO()
    cp1252_stdout = io.TextIOWrapper(buf, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", cp1252_stdout)
    with pytest.raises(SystemExit) as info:
        testsystem.main(["--check", "--data-dir", str(clean / "data"), "--port", str(free_port())])
    cp1252_stdout.flush()
    assert info.value.code == 0
    text = buf.getvalue().decode("utf-8")
    assert "自检通过" in text and "OpenCV" in text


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

    def fake_run(self, *args, **kwargs):
        # main() 用 uvicorn.Server(config).run() 启动（在线更新要拿 server 句柄优雅停机），
        # 记录 config 上的等价项；不真起服务
        seen.update(
            host=self.config.host,
            port=self.config.port,
            log_config=self.config.log_config,
            timeout_graceful_shutdown=self.config.timeout_graceful_shutdown,
            pid_file=testsystem._read_pid_file(),
        )
        logging.getLogger("testsystem").info("启动测试日志行")

    monkeypatch.setattr("uvicorn.Server.run", fake_run, raising=True)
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
