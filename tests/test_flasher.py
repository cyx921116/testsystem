from __future__ import annotations

import sys

import pytest

from testsystem.flasher import (
    FlashError,
    activate_firmware,
    delete_firmware,
    find_firmware,
    firmware_blob_dir,
    firmware_dir,
    firmware_storage_path,
    flasher_catalog,
    load_firmware_index,
    register_firmware,
    resolve_flash_timeout_ms,
    sha256_file,
    summarize_tool_error,
    SimulatorFlasher,
    create_flasher,
    validate_flash_request,
)


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "app.bin"
    source.write_bytes(b"\x01\x02\x03\x04" * 64)
    return source


def _second_build(tmp_path):
    """同名字不同内容的固件文件（模拟改版重传）。"""
    source = tmp_path / "app.bin"
    source.write_bytes(b"\x05\x06\x07\x08" * 64)
    return source


def test_register_and_find_firmware(firmware_repo):
    entry = register_firmware(firmware_repo, version="1.2.0", product_model="DEMO-100")
    assert entry["name"] == "app.bin"
    assert entry["version"] == "1.2.0"
    assert entry["size"] == 256
    assert entry["sha256"] == sha256_file(firmware_repo)
    assert entry["active"] is True
    assert len(load_firmware_index()) == 1

    by_name = find_firmware("app.bin")
    by_id = find_firmware(entry["id"])
    assert by_name["id"] == by_id["id"] == entry["id"]
    assert by_name["path"]


def test_register_same_name_new_content_adds_version(firmware_repo, tmp_path):
    """同名固件改版重传 = 新增版本条目：旧版本条目与文件原样保留，新版本成为当前版本。"""
    old = register_firmware(firmware_repo, version="1.0.0")
    new = register_firmware(_second_build(tmp_path), version="1.1.0")
    index = load_firmware_index()
    assert len(index) == 2
    assert old["id"] != new["id"]
    assert {item["id"] for item in index} == {old["id"], new["id"]}
    # 当前版本指针切到新版本，旧版本原样保留（active=False，内容不变）
    old_after = next(item for item in index if item["id"] == old["id"])
    new_after = next(item for item in index if item["id"] == new["id"])
    assert old_after["active"] is False and old_after["sha256"] == old["sha256"]
    assert new_after["active"] is True
    # 裸名称解析到当前版本，旧文件还在仓里（内容寻址 blob 保留原扩展名）
    assert find_firmware("app.bin")["id"] == new["id"]
    assert firmware_blob_dir().joinpath(f"{old['sha256']}.bin").is_file()
    assert find_firmware("app.bin@1.0.0")["id"] == old["id"]
    assert find_firmware(old["id"])["id"] == old["id"]


def test_register_same_name_same_content_relables(firmware_repo):
    """同名同内容重复登记：只改那条登记的版本/描述，不另增历史条目。"""
    first = register_firmware(firmware_repo, version="1.0.0", description="")
    again = register_firmware(firmware_repo, version="1.0.1", description="补登记")
    index = load_firmware_index()
    assert len(index) == 1
    assert index[0]["id"] == first["id"]
    assert index[0]["version"] == "1.0.1"
    assert index[0]["description"] == "补登记"
    assert again["id"] == first["id"]


def test_register_rejects_reused_version_with_different_content(firmware_repo, tmp_path):
    """版本号唯一：同名同版本号已被另一份内容占用时拒绝登记，且不留下孤儿 blob。"""
    first = register_firmware(firmware_repo, version="1.0.0")
    with pytest.raises(FlashError, match="版本号已存在"):
        register_firmware(_second_build(tmp_path), version="1.0.0")
    index = load_firmware_index()
    assert len(index) == 1 and index[0]["id"] == first["id"]
    assert [path.name for path in firmware_blob_dir().iterdir()] == [first["stored_name"]]
    # 换新版本号正常登记；同名同内容重复登记（不改版本号）仍然幂等
    register_firmware(_second_build(tmp_path), version="1.0.1")
    assert len(load_firmware_index()) == 2
    firmware_repo.write_bytes(b"\x01\x02\x03\x04" * 64)
    register_firmware(firmware_repo, version="1.0.0", description="补说明")
    assert len(load_firmware_index()) == 2


def test_relabel_cannot_take_occupied_version(firmware_repo, tmp_path):
    """同名同内容改登记信息时，版本号也不能撞上另一份内容已占用的版本。"""
    register_firmware(firmware_repo, version="1.0.0")
    register_firmware(_second_build(tmp_path), version="1.1.0")
    with pytest.raises(FlashError, match="版本号已存在"):
        register_firmware(_second_build(tmp_path), version="1.0.0")
    index = load_firmware_index()
    assert len(index) == 2
    assert next(item for item in index if item["version"] == "1.1.0")["sha256"] != \
        next(item for item in index if item["version"] == "1.0.0")["sha256"]


def test_register_set_active_false_keeps_current(firmware_repo, tmp_path):
    """set_active=False 只入库不动当前指针；设为当前版本的仍是旧版。"""
    old = register_firmware(firmware_repo, version="1.0.0")
    newer = register_firmware(_second_build(tmp_path), version="2.0.0", set_active=False)
    assert find_firmware("app.bin")["id"] == old["id"]
    assert next(item for item in load_firmware_index() if item["id"] == newer["id"])["active"] is False
    # 手动激活切到新版，再切回旧版（回滚）
    assert activate_firmware(newer["id"])["id"] == newer["id"]
    assert find_firmware("app.bin")["id"] == newer["id"]
    assert activate_firmware(old["id"])["id"] == old["id"]
    assert find_firmware("app.bin")["id"] == old["id"]


def test_register_different_name_same_content_shares_blob(firmware_repo, tmp_path):
    """不同名字的同内容固件共享同一份 blob；按名字删除只删自己的条目，blob 留给另一个名字。"""
    other = tmp_path / "other.bin"
    other.write_bytes(firmware_repo.read_bytes())
    first = register_firmware(firmware_repo, version="1.0.0")
    second = register_firmware(other, version="1.0.0")
    assert first["sha256"] == second["sha256"]
    assert first["stored_name"] == second["stored_name"], "同内容同扩展名共享一份 blob"
    assert firmware_blob_dir().joinpath(first["stored_name"]).is_file()
    delete_firmware("other.bin")
    assert firmware_blob_dir().joinpath(first["stored_name"]).is_file()
    assert find_firmware("app.bin")["id"] == first["id"]


def test_delete_firmware_removes_entry_and_file(firmware_repo):
    entry = register_firmware(firmware_repo, version="1.0.0")
    deleted = delete_firmware("app.bin")
    assert [item["id"] for item in deleted] == [entry["id"]]
    assert load_firmware_index() == []
    assert not firmware_storage_path(entry).exists()
    with pytest.raises(FlashError, match="固件未登记"):
        find_firmware("app.bin")
    # 同名固件可以重新登记（拿到新条目）
    again = register_firmware(firmware_repo, version="1.1.0")
    assert again["name"] == "app.bin" and again["id"] != entry["id"]


def test_delete_firmware_by_id_and_missing(firmware_repo):
    entry = register_firmware(firmware_repo, version="1.0.0")
    deleted = delete_firmware(entry["id"])
    assert deleted[0]["name"] == "app.bin"
    with pytest.raises(FlashError, match="固件未登记"):
        delete_firmware("app.bin")


def test_delete_single_version_promotes_newest_remaining(firmware_repo, tmp_path):
    """按 ID 删当前版本时自动把当前指针移到剩余最新的一版；按裸名称删 = 全部版本。"""
    old = register_firmware(firmware_repo, version="1.0.0")
    newer = register_firmware(_second_build(tmp_path), version="1.1.0")
    removed = delete_firmware(newer["id"])
    assert [item["id"] for item in removed] == [newer["id"]]
    index = load_firmware_index()
    assert [item["id"] for item in index] == [old["id"]]
    assert index[0]["active"] is True
    assert find_firmware("app.bin")["id"] == old["id"]
    # 裸名称删除一次带走所有版本
    register_firmware(_second_build(tmp_path), version="1.2.0")
    removed_all = delete_firmware("app.bin")
    assert len(removed_all) == 2
    assert load_firmware_index() == []


def test_delete_firmware_by_name_and_version_pin(firmware_repo, tmp_path):
    """名称@版本 钉住删除单个版本；同名同版本号多份内容时取登记最新的一份。"""
    old = register_firmware(firmware_repo, version="1.0.0")
    newer = register_firmware(_second_build(tmp_path), version="1.1.0")
    removed = delete_firmware("app.bin@1.1.0")
    assert [item["id"] for item in removed] == [newer["id"]]
    assert find_firmware("app.bin")["id"] == old["id"]


def test_find_firmware_rejects_tampered_file(firmware_repo):
    entry = register_firmware(firmware_repo, version="1.0.0")
    tampered = firmware_storage_path(entry)
    tampered.write_bytes(b"broken")
    with pytest.raises(FlashError, match="校验和不匹配"):
        find_firmware("app.bin")


def test_find_firmware_unknown_name(firmware_repo):
    with pytest.raises(FlashError, match="固件未登记"):
        find_firmware("missing.bin")


def test_register_rejects_missing_file_and_blank_version(firmware_repo):
    with pytest.raises(FlashError, match="固件文件不存在"):
        register_firmware(firmware_repo.with_name("none.bin"), version="1.0.0")
    with pytest.raises(FlashError, match="固件版本不能为空"):
        register_firmware(firmware_repo, version=" ")


def test_validate_flash_request_merges_defaults(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    request = validate_flash_request({"firmware": "app.bin", "sn": "SN-1"})
    assert request["firmware"] == "app.bin"
    # 超时不在请求默认值里：未填写时由烧录后端配置决定
    assert request["options"] == {"erase": True, "verify": True, "reset": True}
    assert request["variables"] == {}
    explicit = validate_flash_request({"firmware": "app.bin", "options": {"timeout_ms": 1500}})
    assert explicit["options"]["timeout_ms"] == 1500


def test_build_flash_record_fills_firmware_identity_on_failure(firmware_repo):
    """BUG-22 同类：失败收尾没带固件身份时，按请求里的固件引用补齐（executor 失败路径走这里）；
    引用解析不出（固件被删/文件丢失）至少把引用本身记下来，失败记录不丢身份。"""
    from testsystem.flasher import build_flash_record

    register_firmware(firmware_repo, version="1.0.0")
    failed = build_flash_record({"firmware": "app.bin", "sn": "SN-1"}, {"ok": False, "firmware": {}}, {})
    assert failed["firmware"]["name"] == "app.bin"
    assert failed["firmware"]["version"] == "1.0.0"
    assert failed["firmware"]["sha256"] == sha256_file(firmware_repo)
    # 固件已不在仓里：引用本身落进记录，不再留空
    missing = build_flash_record({"firmware": "gone.bin", "sn": "SN-2"}, {"ok": False, "firmware": {}}, {})
    assert missing["firmware"]["name"] == "gone.bin"
    # 成功路径后端已回填身份时不重复解析、不覆盖
    filled = build_flash_record(
        {"firmware": "app.bin"},
        {"ok": True, "firmware": {"name": "app.bin", "version": "9.9.9", "sha256": "a" * 64}},
        {},
    )
    assert filled["firmware"] == {"name": "app.bin", "version": "9.9.9", "sha256": "a" * 64}


def test_validate_flash_request_rejects_bad_input(firmware_repo):
    with pytest.raises(FlashError, match="缺少固件"):
        validate_flash_request({"sn": "SN-1"})
    with pytest.raises(FlashError, match="烧录超时必须是数字"):
        validate_flash_request({"firmware": "app.bin", "options": {"timeout_ms": "abc"}})
    with pytest.raises(FlashError, match="烧录超时必须大于 0"):
        validate_flash_request({"firmware": "app.bin", "options": {"timeout_ms": 0}})


def test_resolve_flash_timeout_prefers_explicit_saved_value():
    """超时解析：请求级 > 配置（保存值）> 默认；显式保存的值原样生效，不被钳制或改写。"""
    assert resolve_flash_timeout_ms({}, {}, 300_000) == (300_000, "auto")
    assert resolve_flash_timeout_ms({"timeout_ms": 80_000_000}, {}, 300_000) == (80_000_000, "config")
    assert resolve_flash_timeout_ms({"timeout_ms": 0}, {}, 180_000) == (180_000, "auto")
    assert resolve_flash_timeout_ms({"timeout_ms": 500_000}, {"timeout_ms": 1_234_000}, 300_000) == (1_234_000, "request")
    assert resolve_flash_timeout_ms({"timeout_ms": 500_000}, {"timeout_ms": ""}, 300_000) == (500_000, "config")


def test_simulator_flasher_success_with_progress(firmware_repo):
    register_firmware(firmware_repo, version="2.0.0")
    events: list[tuple[int, str]] = []
    flasher = SimulatorFlasher({"step_delay_ms": 0})
    result = flasher.flash(
        {"firmware": "app.bin", "sn": "SN-9"},
        on_progress=lambda percent, message: events.append((percent, message)),
    )
    assert result["ok"] is True
    assert result["backend"] == "simulator"
    assert result["firmware"]["version"] == "2.0.0"
    assert result["duration_ms"] >= 0
    assert [stage for _, stage in events] == ["连接烧录器", "擦除 Flash", "写入固件", "校验", "复位运行"]
    assert events[-1][0] == 100
    assert events == sorted(events, key=lambda item: item[0])


def test_simulator_flasher_respects_disabled_options(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    events: list[str] = []
    flasher = SimulatorFlasher({"step_delay_ms": 0})
    flasher.flash(
        {"firmware": "app.bin", "options": {"erase": False, "verify": False, "reset": False}},
        on_progress=lambda percent, message: events.append(message),
    )
    assert events == ["连接烧录器", "写入固件"]


def test_simulator_flasher_injected_failure(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    flasher = SimulatorFlasher({"step_delay_ms": 0, "fail_at_stage": "校验"})
    with pytest.raises(FlashError, match="仿真烧录在阶段“校验”失败"):
        flasher.flash({"firmware": "app.bin"})


def test_external_tool_flasher_success(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    flasher = create_flasher("external_tool", {
        "command": f'"{sys.executable}" -c "print(\'FLASH_DONE\')"',
        "success_text": "FLASH_DONE",
    })
    result = flasher.flash({"firmware": "app.bin", "sn": "SN-2"})
    assert result["ok"] is True
    assert result["details"]["returncode"] == 0
    assert "FLASH_DONE" in result["details"]["output_tail"]


def test_external_tool_flasher_failure(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    flasher = create_flasher("external_tool", {
        "command": f'"{sys.executable}" -c "import sys; sys.exit(3)"',
    })
    with pytest.raises(FlashError, match="返回码 3"):
        flasher.flash({"firmware": "app.bin"})


def test_external_tool_flasher_timeout(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    flasher = create_flasher("external_tool", {
        "command": f'"{sys.executable}" -c "import time; time.sleep(10)"',
        "timeout_ms": 300,
    })
    with pytest.raises(FlashError, match="超时"):
        flasher.flash({"firmware": "app.bin"})


def test_external_tool_requires_command(firmware_repo):
    register_firmware(firmware_repo, version="1.0.0")
    flasher = create_flasher("external_tool", {})
    assert flasher.probe()["ok"] is False
    with pytest.raises(FlashError, match="未配置烧录命令模板"):
        flasher.flash({"firmware": "app.bin"})


def test_create_flasher_unknown_backend():
    with pytest.raises(FlashError, match="不支持的烧录后端"):
        create_flasher("stlink")


def test_flasher_catalog_lists_backends():
    catalog = flasher_catalog()
    names = {item["name"] for item in catalog}
    assert names == {"simulator", "jlink", "external_tool", "esptool", "pyocd", "forge_writer", "flashmagic", "cc2530"}
    simulator = next(item for item in catalog if item["name"] == "simulator")
    assert simulator["driver_available"] is True
    assert simulator["description"]
    # esptool 依赖随 hardware extra 安装，目录里应标记为可用
    assert next(item for item in catalog if item["name"] == "esptool")["driver_available"] is True


def test_corrupted_index_entries_raise_readable_errors(firmware_repo):
    """L7：清单被改坏（元素不是对象、缺名字）时给出可读错误，而不是 AttributeError 变成 500。"""
    from testsystem.flasher import firmware_dir

    index_path = firmware_dir() / "firmware.json"
    register_firmware(firmware_repo, version="1.0.0")
    index_path.write_text("[1]", encoding="utf-8")
    with pytest.raises(FlashError, match="不是对象"):
        load_firmware_index()
    index_path.write_text('[{"version": "1.0.0"}]', encoding="utf-8")
    with pytest.raises(FlashError, match="缺少固件名称"):
        load_firmware_index()


def test_summarize_tool_error_skips_noise_and_picks_error_line():
    """厂商工具的多行输出压成一行：跳过横幅/驱动清单/traceback/URL，优先取错误行。"""
    output = (
        "FlashMagic\n13.65 build 6730\n(c) Embedded Systems Academy\n"
        "ARM7 UART Driver 5.06.6367\nCortex UART Driver 8.80.6730\nUSB Driver 3.02\n\n"
        "Use -h to get some help\n\n"
        "Traceback (most recent call last):\n"
        '  File "tool.py", line 10, in <module>\n'
        "RuntimeError: No ACK received from target. See https://example.com/help\n"
    )
    summary = summarize_tool_error(output)
    assert summary == "RuntimeError: No ACK received from target."
    assert "\n" not in summary


def test_summarize_tool_error_fallback_and_truncation():
    """没有错误关键词时取最后一条有内容的行；超长截断加省略号；全噪声返回空串。"""
    assert summarize_tool_error("第一步完成\n最后一行内容") == "最后一行内容"
    long_line = "x" * 500
    summary = summarize_tool_error(long_line, max_length=80)
    assert len(summary) == 80 and summary.endswith("…")
    assert summarize_tool_error("FlashMagic\nUSB Driver 3.02\n\n") == ""
    assert summarize_tool_error("") == ""


def test_summarize_tool_error_keeps_chinese_error_line():
    summary = summarize_tool_error("提示：开始\n烧录失败：芯片无应答\n完成")
    assert summary == "烧录失败：芯片无应答"


def test_summarize_tool_error_keeps_serial_link_failure():
    """esptool 的断链消息不含 error/failed，不能被最后的进度行盖掉。"""
    raw = "Connecting...\nStub running...\nCompressed 16777216 bytes to 3513031..."
    assert summarize_tool_error(f"Serial data stream stopped: Possible serial noise or corruption.\n{raw}") == (
        "Serial data stream stopped: Possible serial noise or corruption."
    )
    assert summarize_tool_error(f"No serial data received.\n{raw}") == "No serial data received."
    assert summarize_tool_error(f"Packet content transfer stopped (received 12 bytes)\n{raw}") == (
        "Packet content transfer stopped (received 12 bytes)"
    )



def test_summarize_tool_error_keeps_missing_stub_message():
    """打包版漏了 esptool stub JSON 时，报错不能被最后一行 Detecting chip type 盖掉。"""
    error = (
        "Flasher stub data is missing for ESP32-S3. \n"
        "This means the esptool installation is incomplete or broken - stub JSON files were removed"
    )
    raw = "Connecting...\nDetecting chip type... ESP32-S3"
    assert summarize_tool_error(f"{error}\n{raw}") == "Flasher stub data is missing for ESP32-S3."


def test_register_firmware_records_hex_address_range(tmp_path, monkeypatch):
    """Intel HEX 登记时记录地址范围（LPC：引导程序 0x0 起、应用 0x4000 起），前端据此区分。"""
    from testsystem.flasher import firmware_address_range

    # 登记固件会写固件仓清单：数据目录不指到临时目录的话，写进的是仓库自己的 data/
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    app = tmp_path / "lpc1768_app.hex"
    app.write_text(":10400000104E0020AD080008AD080008AD08000800\n:00000001FF\n", encoding="ascii")
    entry = register_firmware(app, version="1.0.0")
    assert entry["start_address"] == 0x4000
    assert entry["end_address"] == 0x4010
    assert firmware_address_range(app) == (0x4000, 0x4010)

    binary = tmp_path / "app.bin"
    binary.write_bytes(b"\x00" * 32)
    entry = register_firmware(binary, version="1.0.0")
    assert "start_address" not in entry  # .bin 没有地址信息


def test_load_firmware_index_backfills_address_range(tmp_path, monkeypatch, firmware_repo):
    """升级前登记的老条目没有地址范围：列表时按仓里的文件补算，不改坏清单。"""
    from testsystem.flasher import firmware_dir, load_firmware_index, save_firmware_index

    register_firmware(firmware_repo, version="1.0.0")
    index = load_firmware_index()
    stripped = [{key: value for key, value in item.items()
                 if key not in ("start_address", "end_address")} for item in index]
    save_firmware_index(stripped)
    reloaded = load_firmware_index()
    assert reloaded[0]["name"] == "app.bin"
    assert "start_address" not in reloaded[0]  # .bin 仍没有地址信息

    hex_file = firmware_dir() / "fw.hex"
    hex_file.write_text(":10400000104E0020AD080008AD080008AD08000800\n:00000001FF\n", encoding="ascii")
    stripped.append({"id": "fw_old", "name": "fw.hex", "version": "0.1", "size": hex_file.stat().st_size,
                     "sha256": "0" * 64, "registered_at": "2026-01-01T00:00:00+00:00"})
    save_firmware_index(stripped)
    reloaded = load_firmware_index()
    old = next(item for item in reloaded if item["name"] == "fw.hex")
    assert (old["start_address"], old["end_address"]) == (0x4000, 0x4010)


def test_load_firmware_index_backfills_version_fields(tmp_path, monkeypatch):
    """版本化之前的老固件仓（文件按原文件名放在固件仓根目录，清单条目没有 stored_name / active）：
    读取时补齐内存视图——stored_name 沿用原文件名，恰有一条当前版本；老位置文件能通过校验。"""
    import json as _json

    from testsystem.flasher import save_firmware_index, sha256_file

    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    firmware_dir().mkdir(parents=True, exist_ok=True)
    legacy_file = firmware_dir() / "app.bin"
    legacy_file.write_bytes(b"\x01\x02\x03\x04" * 64)
    legacy_entry = {
        "id": "fw_old",
        "name": "app.bin",
        "version": "1.0.0",
        "size": legacy_file.stat().st_size,
        "sha256": sha256_file(legacy_file),
        "registered_at": "2026-01-01T00:00:00+00:00",
    }
    save_firmware_index([legacy_entry])
    reloaded = load_firmware_index()
    assert reloaded[0]["stored_name"] == "app.bin"
    assert reloaded[0]["active"] is True
    # 老条目文件在固件仓根目录，按名字能找到并校验通过
    found = find_firmware("app.bin")
    assert found["id"] == "fw_old"
    # 清单文件本身没有被读取过程改写（下次登记/删除才落盘）
    on_disk = _json.loads((firmware_dir() / "firmware.json").read_text(encoding="utf-8"))
    assert "stored_name" not in on_disk[0]
