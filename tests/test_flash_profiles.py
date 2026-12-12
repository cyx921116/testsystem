from __future__ import annotations

import pytest

from testsystem.comm_resources import RESOURCES
from testsystem.database import Database
from testsystem.executor import TestExecutor
from testsystem.flasher import (
    FlashError,
    create_flasher,
    normalize_flasher_profiles,
    register_firmware,
    resolve_flasher_profile,
    serial_port_key,
    with_serial_port,
)


PROFILES = {
    "default": "工位2",
    "profiles": [
        {"name": "工位2", "backend": "simulator", "config": {"step_delay_ms": 5}},
        {"name": "主板串口", "backend": "flashmagic", "config": {"serialport": "COM7"}},
    ],
}


def test_normalize_accepts_valid():
    normalized = normalize_flasher_profiles(PROFILES)
    assert normalized["default"] == "工位2"
    assert [entry["name"] for entry in normalized["profiles"]] == ["工位2", "主板串口"]


@pytest.mark.parametrize("broken,match", [
    ({"default": "x", "profiles": []}, "至少要有一条通道"),
    ({"default": "不存在的", "profiles": PROFILES["profiles"]}, "不在通道列表里"),
    ({}, "至少要有一条通道"),
    ({"default": "工位2", "profiles": [
        {"name": "工位2", "backend": "simulator", "config": {}},
        {"name": "工位2", "backend": "jlink", "config": {}},
    ]}, "重复"),
    ({"default": "工位2", "profiles": [
        {"name": "", "backend": "simulator", "config": {}},
    ]}, "缺少名字"),
    ({"default": "工位2", "profiles": [
        {"name": "工位2", "backend": "no_such_backend", "config": {}},
    ]}, "不支持"),
    ({"default": "工位2", "profiles": [
        {"name": "工位2", "backend": "simulator", "config": "not-a-dict"},
    ]}, "必须是对象"),
])
def test_normalize_rejects_broken(broken, match):
    with pytest.raises(FlashError, match=match):
        normalize_flasher_profiles(broken)


def test_resolve_default_and_named():
    backend, config, name = resolve_flasher_profile(PROFILES, "")
    assert (backend, config, name) == ("simulator", {"step_delay_ms": 5}, "工位2")
    backend, config, name = resolve_flasher_profile(PROFILES, "主板串口")
    assert backend == "flashmagic" and config == {"serialport": "COM7"} and name == "主板串口"


def test_resolve_unknown_lists_available():
    with pytest.raises(FlashError, match="工位2、主板串口"):
        resolve_flasher_profile(PROFILES, "工位3")


def test_legacy_flasher_key_fallback(tmp_path):
    """没有 flasher_profiles 键的旧库：executor 回退旧 flasher 键，行为不变。"""
    database = Database(tmp_path / "legacy.db")
    database.initialize()
    # 模拟升级前：只有旧键
    import json

    with database.transaction() as connection:
        connection.execute("DELETE FROM settings WHERE key = 'flasher_profiles'")
        connection.execute(
            "UPDATE settings SET value_json = ? WHERE key = 'flasher'",
            (json.dumps({"backend": "simulator", "config": {"step_delay_ms": 1}}),),
        )
    executor = TestExecutor(database)
    cache: dict = {}
    flasher = executor._flasher(cache, "")
    assert flasher.name == "simulator"
    assert flasher.config.get("step_delay_ms") == 1


def test_profile_channel_selection(tmp_path):
    """同名通道各自创建实例；未知通道报可读错误。"""
    database = Database(tmp_path / "channels.db")
    database.initialize()
    database.save_setting("flasher_profiles", PROFILES)
    executor = TestExecutor(database)
    cache: dict = {}
    first = executor._flasher(cache, "工位2")
    second = executor._flasher(cache, "工位2")
    assert first is second
    board = executor._flasher(cache, "主板串口")
    assert board.name == "flashmagic"
    assert board.resource_keys() == ["serial:COM7"]
    with pytest.raises(FlashError, match="烧录通道 工位3 不存在"):
        executor._flasher(cache, "工位3")


def test_serial_resource_key_normalization():
    assert create_flasher("flashmagic", {"serialport": r"\\.\COM10"}).resource_keys() == ["serial:COM10"]
    assert create_flasher("esptool", {"port": "/dev/ttyUSB0"}).resource_keys() == ["serial:TTYUSB0"]
    assert create_flasher("pyocd", {"probe_serial": "s3-probe"}).resource_keys() == ["pyocd:s3-probe"]
    assert create_flasher("jlink", {}).resource_keys() == ["jlink:local"]
    assert create_flasher("simulator", {}).resource_keys() == []
    assert create_flasher("external_tool", {}).resource_keys() == []


def test_channel_config_does_not_need_serial_port():
    """通道配置本身不绑定串口；串口是运行时绑定（烧录台行/流程动作）的覆盖项。"""
    assert serial_port_key("flashmagic") == "serialport"
    assert serial_port_key("esptool") == "port"
    assert serial_port_key("pyocd") is None
    merged = with_serial_port("flashmagic", {"device": "LPC1768"}, "COM9")
    assert merged == {"device": "LPC1768", "serialport": "COM9"}
    assert with_serial_port("esptool", {}, "COM3") == {"port": "COM3"}
    # 非串口后端不受影响；不传串口时保留通道里的旧值（兼容老配置）
    assert with_serial_port("pyocd", {"target": "stm32f103rc"}, "COM3") == {"target": "stm32f103rc"}
    assert with_serial_port("flashmagic", {"serialport": "COM1"}, "") == {"serialport": "COM1"}


def test_flash_action_serial_port_overrides_channel(tmp_path):
    """流程烧录动作指定串口：同一通道不同串口各自建实例，资源键按实际串口算。"""
    database = Database(tmp_path / "port.db")
    database.initialize()
    database.save_setting("flasher_profiles", {
        "default": "lpc",
        "profiles": [{"name": "lpc", "backend": "flashmagic", "config": {"device": "LPC1768"}}],
    })
    executor = TestExecutor(database)
    cache: dict = {}
    first = executor._flasher(cache, "lpc", "COM9")
    assert first.config["serialport"] == "COM9"
    assert first.resource_keys() == ["serial:COM9"]
    second = executor._flasher(cache, "lpc", "COM10")
    assert second is not first
    assert second.config["serialport"] == "COM10"
    assert second.resource_keys() == ["serial:COM10"]


def test_resource_conflict_between_jobs(tmp_path, monkeypatch):
    """同一串口：第一个任务占住后，提交第二个直接被拦。"""
    from testsystem.flash_jobs import FlashJobManager

    # 登记固件会写固件仓清单：数据目录不指到临时目录的话，写进的是仓库自己的 data/
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    database = Database(tmp_path / "conflict.db")
    database.initialize()
    profiles = {
        "default": "isp",
        "profiles": [{"name": "isp", "backend": "flashmagic", "config": {"serialport": "COM7"}}],
    }
    database.save_setting("flasher_profiles", profiles)
    RESOURCES.reset()
    manager = FlashJobManager(database)
    try:
        holder = RESOURCES.bind("someone-else", "别的占用者", ["serial:COM7"])
        assert holder is None
        firmware = tmp_path / "fw.bin"
        firmware.write_bytes(b"\x01\x02")
        register_firmware(firmware, version="1.0")
        with pytest.raises(FlashError, match="串口 COM7 正被"):
            manager.submit([{"profile": "isp", "firmware": "fw.bin"}], "STATION-1", "op")
    finally:
        RESOURCES.reset()
