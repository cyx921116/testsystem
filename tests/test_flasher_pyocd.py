from __future__ import annotations

import io
import os
import re
import struct
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import pyocd as pyocd_backend
from testsystem.flashers.pyocd import PyOCDFlasher, target_support

FLASH_BASE = 0x08000000


class FakeRegion:
    def __init__(self, start: int, length: int, writable: bool = True):
        self.start = start
        self.end = start + length - 1
        self.is_writable = writable


class FakeMemoryMap:
    """目标存储映射：Flash 区可写，Flash 外的地址查不到区域。"""

    def __init__(self, regions: list[FakeRegion]):
        self.regions = regions

    def get_region_for_address(self, address: int) -> FakeRegion | None:
        return next((region for region in self.regions if region.start <= address <= region.end), None)

    def get_boot_memory(self) -> FakeRegion:
        return self.regions[0]


class FakeTarget:
    """按 (地址, 数据) 段保存镜像的假目标；verify_ok=False 时每次回读都翻第一个字节。"""

    def __init__(self, regions: list[tuple[int, bytes]] | None = None, verify_ok: bool = True,
                 memory_map: FakeMemoryMap | None = None, image: bytes = b"", base: int = FLASH_BASE):
        self.memory: dict[int, int] = {}
        for address, data in (regions or []):
            self.memory.update({address + index: value for index, value in enumerate(data)})
        self.memory.update({base + index: value for index, value in enumerate(image)})
        self.verify_ok = verify_ok
        self.memory_map = memory_map
        self.reset_called = False
        self.read_addresses: list[int] = []

    def reset(self, reset_type: Any = None) -> None:
        self.reset_called = True

    def read_memory_block8(self, address: int, size: int) -> bytes:
        self.read_addresses.append(address)
        data = bytearray(self.memory.get(address + index, 0xFF) for index in range(size))
        if not self.verify_ok and data:
            data[0] ^= 0xFF
        return bytes(data)


class FakeSession:
    """记录 open/close/reset 的假会话（上下文管理器）；open_error 给了就在 open() 时抛。"""

    def __init__(self, image: bytes = b"", verify_ok: bool = True, target: FakeTarget | None = None,
                 open_error: Exception | None = None):
        self.target = target if target is not None else FakeTarget(image=image, verify_ok=verify_ok)
        self.open_error = open_error
        self.opened = 0
        self.closed = 0
        self.kwargs: dict[str, Any] = {}

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *args: Any) -> bool:
        self.closed += 1
        return False

    def open(self) -> None:
        self.opened += 1
        if self.open_error is not None:
            raise self.open_error

    def close(self) -> None:
        self.closed += 1


@pytest.fixture(autouse=True)
def fresh_pack_registry():
    """每个用例都从空的「pack 已注册」缓存开始。"""
    pyocd_backend._PACK_SOURCES.clear()
    yield
    pyocd_backend._PACK_SOURCES.clear()


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "mcu_v1.2.0.bin"
    source.write_bytes(bytes((i * 17) % 256 for i in range(1500)))
    register_firmware(source, version="1.2.0")
    return source.read_bytes()


def install_fake_pyocd(monkeypatch, session: FakeSession | None, program_calls: list[Any],
                       packs: dict[str, list[str]] | None = None, bundled: list[Path] | None = None):
    """注入假 pyocd 模块树：helpers.ConnectHelper / flash.file_programmer.FileProgrammer /
    core.exceptions.Error / target 目标表 / pack 器件包。

    ``packs``：.pack 路径 → 包里的器件名列表（假 CmsisPack 按路径查这张表，查不到就报打不开）；
    ``bundled``：当作随包分发的 vendor/cmsis_pack/*.pack。
    """
    packs = {os.path.normcase(os.path.abspath(path)): parts for path, parts in (packs or {}).items()}
    bundled = list(bundled or [])
    monkeypatch.setattr(pyocd_backend, "bundled_pack_files", lambda: list(bundled))

    class Error(Exception):
        pass

    class TargetSupportError(Error):
        pass

    exceptions = types.ModuleType("pyocd.core.exceptions")
    exceptions.Error = Error  # type: ignore[attr-defined]
    exceptions.TargetSupportError = TargetSupportError  # type: ignore[attr-defined]

    target = types.ModuleType("pyocd.target")
    registry: dict[str, Any] = {name: types.SimpleNamespace(part_number=name)
                                for name in ("stm32f103rc", "lpc1768", "cortex_m")}

    def normalise(name: str) -> str:
        return re.sub(r"[^0-9A-Za-z_]+", "_", name).lower()

    class ConnectHelper:
        @staticmethod
        def session_with_chosen_probe(**kwargs: Any):
            if session is not None:
                session.kwargs = kwargs
            return session

    helpers = types.ModuleType("pyocd.core.helpers")
    helpers.ConnectHelper = ConnectHelper  # type: ignore[attr-defined]

    file_programmer = types.ModuleType("pyocd.flash.file_programmer")

    class FileProgrammer:
        def __init__(self, session: Any, progress: Any = None, chip_erase: Any = None, smart_flash: bool = True):
            program_calls.append(("init", chip_erase, smart_flash))

        def program(self, path: str, **kwargs: Any) -> None:
            program_calls.append(("program", path, kwargs))

    file_programmer.FileProgrammer = FileProgrammer  # type: ignore[attr-defined]

    class CmsisPackDevice:
        def __init__(self, part_number: str):
            self.part_number = part_number

    class MalformedCmsisPackError(Exception):
        pass

    class CmsisPack:
        def __init__(self, path: str):
            self.path = path

        @property
        def devices(self) -> list[CmsisPackDevice]:
            parts = packs.get(os.path.normcase(os.path.abspath(self.path)))
            if parts is None:
                raise FileNotFoundError(self.path)
            return [CmsisPackDevice(part) for part in parts]

    cmsis_pack = types.ModuleType("pyocd.target.pack.cmsis_pack")
    cmsis_pack.CmsisPack = CmsisPack  # type: ignore[attr-defined]
    cmsis_pack.MalformedCmsisPackError = MalformedCmsisPackError  # type: ignore[attr-defined]

    class PackTargets:
        @staticmethod
        def populate_device(device: Any) -> None:
            registry.setdefault(normalise(device.part_number), device)

    pack_target = types.ModuleType("pyocd.target.pack.pack_target")
    pack_target.PackTargets = PackTargets  # type: ignore[attr-defined]

    target.TARGET = registry  # type: ignore[attr-defined]
    target.normalise_target_type_name = normalise  # type: ignore[attr-defined]
    pack = types.ModuleType("pyocd.target.pack")
    pack.cmsis_pack = cmsis_pack  # type: ignore[attr-defined]
    pack.pack_target = pack_target  # type: ignore[attr-defined]
    core = types.ModuleType("pyocd.core")
    core.exceptions = exceptions  # type: ignore[attr-defined]
    flash = types.ModuleType("pyocd.flash")
    flash.file_programmer = file_programmer  # type: ignore[attr-defined]
    root = types.ModuleType("pyocd")
    root.__spec__ = types.SimpleNamespace(name="pyocd")  # type: ignore[attr-defined]
    root.core = core  # type: ignore[attr-defined]
    root.flash = flash  # type: ignore[attr-defined]
    root.target = target  # type: ignore[attr-defined]
    for name, module in (
        ("pyocd", root), ("pyocd.core", core), ("pyocd.core.exceptions", exceptions),
        ("pyocd.core.helpers", helpers), ("pyocd.flash", flash), ("pyocd.flash.file_programmer", file_programmer),
        ("pyocd.target", target), ("pyocd.target.pack", pack), ("pyocd.target.pack.cmsis_pack", cmsis_pack),
        ("pyocd.target.pack.pack_target", pack_target),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return registry


def flash_bin(flasher: PyOCDFlasher, **options: Any) -> dict[str, Any]:
    return flasher.flash({"firmware": "mcu_v1.2.0.bin", "sn": "", "options": options})


def test_full_flash_flow(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    program_calls: list[Any] = []
    install_fake_pyocd(monkeypatch, session, program_calls)

    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    result = flasher.flash({"firmware": "mcu_v1.2.0.bin", "sn": "SN200", "options": {}})

    assert result["ok"] is True
    assert result["details"]["target"] == "stm32f103rc"
    assert result["details"]["target_source"] == "builtin"
    assert result["details"]["verified"] is True
    assert result["details"]["verified_bytes"] == len(firmware_repo)
    assert session.opened == 1
    assert session.target.reset_called is True  # reset=True 默认复位运行
    assert session.closed >= 1
    assert session.kwargs["options"]["target_override"] == "stm32f103rc"
    init, program = program_calls[0], program_calls[1]
    assert init[0] == "init"
    assert program[2] == {"base_address": 0x08000000}
    assert "（未校验）" not in result["message"]


def test_verify_off_reports_unverified(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    install_fake_pyocd(monkeypatch, session, [])
    options = {"verify": False}  # 关掉文件校验：如实标未校验，也不回读
    result = flash_bin(PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"}), **options)
    assert result["ok"] is True
    assert result["details"]["verified"] is False
    assert result["message"].endswith("（未校验）")
    assert session.target.read_addresses == []


def test_probe_not_found(firmware_repo, monkeypatch):
    install_fake_pyocd(monkeypatch, None, [])
    flasher = PyOCDFlasher({"target": "lpc1768"})
    with pytest.raises(FlashError, match="未找到 pyOCD 调试探针"):
        flash_bin(flasher)


def test_verify_mismatch(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo, verify_ok=False)
    install_fake_pyocd(monkeypatch, session, [])
    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    with pytest.raises(FlashError, match="回读校验失败：偏移 0x8000000"):
        flash_bin(flasher)


def test_base_address_rejected_for_hex(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    install_fake_pyocd(monkeypatch, session, [])
    source = Path(os.environ["TESTSYSTEM_DATA_DIR"]) / "mcu.hex"  # 复用字节内容，但文件名改成 .hex 触发格式分支
    source.write_bytes(firmware_repo)
    register_firmware(source, version="1.2.0")
    flasher = PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"})
    with pytest.raises(FlashError, match="base_address 仅对 .bin"):
        flasher.flash({"firmware": "mcu.hex", "sn": "", "options": {}})
    assert session.opened == 0  # 参数错误在连探针之前就拦住


def test_missing_target_rejected():
    assert PyOCDFlasher({}).probe()["ok"] is False
    flasher = PyOCDFlasher({"target": "stm32f103rc"})
    assert flasher.resource_keys() == ["pyocd:default"]
    assert PyOCDFlasher({"target": "lpc1768", "probe_serial": "S3"}).resource_keys() == ["pyocd:S3"]


# ---------- 器件解析：内置 / CMSIS Pack ----------


@pytest.fixture()
def pack_repo(tmp_path):
    """假的随包器件目录（vendor/cmsis_pack）里一份 .pack + 一份外部 .pack（按路径报器件名）。"""
    bundled_dir = tmp_path / "vendor" / "cmsis_pack"
    bundled_dir.mkdir(parents=True)
    bundled_pack = bundled_dir / "Keil.STM32G4xx_DFP.9.9.9.pack"
    bundled_pack.write_bytes(b"fake pack")
    external_dir = tmp_path / "extra"
    external_dir.mkdir()
    external_pack = external_dir / "Vendor.Other_DFP.1.0.0.pack"
    external_pack.write_bytes(b"fake pack")
    packs = {
        str(bundled_pack): ["STM32G431CBTx", "STM32G431VBTx"],
        str(external_pack): ["LPC55S69JBD100", "lpc55s66"],
    }
    return bundled_pack, external_pack, external_dir, packs


def test_pack_target_resolves_before_touching_probe(firmware_repo, monkeypatch, pack_repo):
    bundled_pack, _, _, packs = pack_repo
    session = FakeSession(firmware_repo)
    registry = install_fake_pyocd(monkeypatch, session, [], packs, bundled=[bundled_pack])

    flasher = PyOCDFlasher({"target": "STM32G431VBTx", "base_address": "0x08000000"})  # 照 Keil 名填，大小写不敏感
    assert flasher.probe() == {"ok": True, "message": f"pyOCD 可用（目标 STM32G431VBTx，CMSIS Pack {bundled_pack.name}）"}
    result = flash_bin(flasher)

    assert result["details"]["target"] == "STM32G431VBTx"
    assert result["details"]["target_part"] == "STM32G431VBTx"
    assert result["details"]["target_source"] == f"pack:{bundled_pack.name}"
    assert result["details"]["verified"] is True
    assert set(registry) == {"stm32f103rc", "lpc1768", "cortex_m", "stm32g431vbtx"}  # 只注册命中的那一个器件
    assert session.kwargs["options"]["target_override"] == "STM32G431VBTx"
    assert "pack" not in session.kwargs["options"]  # 器件已进目标表，不用再把整包交给会话


def test_builtin_target_wins_over_pack(firmware_repo, monkeypatch, pack_repo):
    _, _, _, packs = pack_repo
    install_fake_pyocd(monkeypatch, FakeSession(firmware_repo), [], packs)
    assert PyOCDFlasher({"target": "LPC1768"}).probe()["message"] == "pyOCD 可用（目标 LPC1768，内置支持）"


@pytest.mark.parametrize("target, close", [
    ("STM32G431VBX", "STM32G431VBTx"),  # 打错一个字母：给出相近的可用器件
    ("STM32", "stm32f103rc"),  # 只写了系列名
])
def test_unknown_target_lists_close_matches(firmware_repo, monkeypatch, pack_repo, target, close):
    bundled_pack, _, _, packs = pack_repo
    session = FakeSession(firmware_repo)
    install_fake_pyocd(monkeypatch, session, [], packs, bundled=[bundled_pack])

    probe = PyOCDFlasher({"target": target}).probe()
    assert probe["ok"] is False
    assert f"pyOCD 不认识目标器件「{target}」" in probe["message"]
    assert close in probe["message"]
    assert f"vendor/{pyocd_backend.PACK_DIRECTORY}/" in probe["message"]

    with pytest.raises(FlashError) as info:
        flash_bin(PyOCDFlasher({"target": target, "base_address": "0x08000000"}))
    assert close in str(info.value)
    assert session.opened == 0  # 器件不认识就不碰硬件


def test_explicit_pack_file_or_directory(firmware_repo, monkeypatch, pack_repo):
    _, external_pack, external_dir, packs = pack_repo
    install_fake_pyocd(monkeypatch, FakeSession(firmware_repo), [], packs)

    from_file = PyOCDFlasher({"target": "lpc55s69jbd100", "pack": str(external_pack)}).probe()
    assert from_file["ok"] is True and from_file["message"].endswith(f"CMSIS Pack {external_pack.name}）")
    from_dir = PyOCDFlasher({"target": "LPC55S66", "pack": str(external_dir)}).probe()
    assert from_dir["ok"] is True and from_dir["message"].endswith(f"CMSIS Pack {external_pack.name}）")


def test_explicit_pack_path_problems(firmware_repo, monkeypatch, pack_repo):
    _, external_pack, _, packs = pack_repo
    install_fake_pyocd(monkeypatch, FakeSession(firmware_repo), [], packs)
    empty_dir = external_pack.parent / "empty"
    empty_dir.mkdir()

    missing = PyOCDFlasher({"target": "lpc1768", "pack": str(external_pack.parent / "nope.pack")}).probe()
    assert "CMSIS Pack 不存在" in missing["message"]
    no_packs = PyOCDFlasher({"target": "lpc1768", "pack": str(empty_dir)}).probe()
    assert "没有 .pack 文件" in no_packs["message"]
    with pytest.raises(FlashError, match="CMSIS Pack 无法解析"):  # 路径在、内容打不开
        target_support("lpc55s66", [external_pack.parent / "nope.pack"])


def test_runtime_error_gets_field_hint(firmware_repo, monkeypatch):
    session = FakeSession(firmware_repo)
    install_fake_pyocd(monkeypatch, session, [])
    session.open_error = sys.modules["pyocd.core.exceptions"].Error(
        "Target not detected. Check connection to target. Potentially reduce debug clock.")

    with pytest.raises(FlashError) as info:
        flash_bin(PyOCDFlasher({"target": "stm32f103rc", "base_address": "0x08000000"}))
    assert str(info.value).startswith("pyOCD 烧录失败：Target not detected")
    assert "SWD 上读不到目标芯片" in str(info.value)


# ---------- 回读校验：.hex / .elf 按文件内各段地址 ----------


def _hex_text(segments: list[tuple[int, bytes]]) -> str:
    intelhex = pytest.importorskip("intelhex")
    hex_object = intelhex.IntelHex()
    for address, data in segments:
        for index, value in enumerate(data):
            hex_object[address + index] = value
    buffer = io.StringIO()
    hex_object.write_hex_file(buffer)
    return buffer.getvalue()


def _minimal_elf(load_address: int, payload: bytes) -> bytes:
    """手拼一个只带单个 PT_LOAD 段的 ELF32 小端文件（pyOCD 按 p_paddr 烧）。"""
    ident = b"\x7fELF" + bytes([1, 1, 1, 0]) + b"\0" * 8
    data_offset = 52 + 32
    header = struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, load_address, 52, 0, 0, 52, 32, 1, 40, 0, 0)
    program = struct.pack("<IIIIIIII", 1, data_offset, load_address, load_address, len(payload), len(payload), 5, 4)
    return ident + header + program + payload


@pytest.mark.parametrize("suffix", ["hex", "elf"])
def test_hex_and_elf_are_verified_by_segment(tmp_path, monkeypatch, suffix):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / f"app.{suffix}"
    if suffix == "hex":  # 两段数据，中间 0x100~0x3FF 是空洞
        expected = [(FLASH_BASE, bytes(range(256))), (FLASH_BASE + 0x400, b"\x11\x22\x33")]
        source.write_text(_hex_text(expected), encoding="ascii")
    else:
        expected = [(FLASH_BASE + 0x100, bytes((i * 7) % 256 for i in range(300)))]
        source.write_bytes(_minimal_elf(FLASH_BASE + 0x100, expected[0][1]))
    register_firmware(source, version="1.0.0")
    flash_map = FakeMemoryMap([FakeRegion(FLASH_BASE, 0x20000)])
    session = FakeSession(target=FakeTarget(regions=expected, memory_map=flash_map))
    install_fake_pyocd(monkeypatch, session, [])
    flasher = PyOCDFlasher({"target": "stm32f103rc"})  # 不填 base_address：.hex/.elf 自带地址

    result = flasher.flash({"firmware": source.name, "sn": "", "options": {}})
    assert result["ok"] is True, result["message"]
    assert result["details"]["verified"] is True
    assert result["details"]["verified_bytes"] == sum(len(data) for _, data in expected)
    assert "（未校验）" not in result["message"]
    if suffix == "hex":
        assert session.target.read_addresses == [FLASH_BASE, FLASH_BASE + 0x400]  # 空洞不读

    broken = FakeSession(target=FakeTarget(regions=expected))
    first = expected[0][0]
    broken.target.memory[first] ^= 0xFF  # 烧坏一个字节
    install_fake_pyocd(monkeypatch, broken, [])
    with pytest.raises(FlashError) as info:
        flasher.flash({"firmware": source.name, "sn": "", "options": {}})
    assert f"回读校验失败：偏移 0x{first:X}" in str(info.value)


def test_hex_data_outside_writable_region_is_skipped(tmp_path, monkeypatch):
    """.hex 里落在目标映射之外的数据段 pyOCD 写入时只告警丢弃，校验同样跳过。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "with_config.hex"
    source.write_text(_hex_text([(FLASH_BASE, b"\xAA" * 16), (0x1FFF0000, b"\x55\x55")]), encoding="ascii")
    register_firmware(source, version="1.0.0")
    flash_map = FakeMemoryMap([FakeRegion(FLASH_BASE, 0x20000)])
    target = FakeTarget(regions=[(FLASH_BASE, b"\xAA" * 16), (0x1FFF0000, b"\x00\x00")], memory_map=flash_map)
    session = FakeSession(target=target)
    install_fake_pyocd(monkeypatch, session, [])

    result = PyOCDFlasher({"target": "stm32f103rc"}).flash({"firmware": source.name, "sn": "", "options": {}})
    assert result["details"]["verified"] is True
    assert result["details"]["verified_bytes"] == 16
    assert target.read_addresses == [FLASH_BASE]


def test_bin_without_base_address_uses_boot_memory(firmware_repo, monkeypatch):
    flash_map = FakeMemoryMap([FakeRegion(FLASH_BASE, 0x20000)])
    session = FakeSession(target=FakeTarget(image=firmware_repo, memory_map=flash_map))
    install_fake_pyocd(monkeypatch, session, [])
    result = flash_bin(PyOCDFlasher({"target": "stm32f103rc"}))
    assert result["details"]["verified"] is True
    assert result["details"]["verified_bytes"] == len(firmware_repo)
    assert session.target.read_addresses[0] == FLASH_BASE


# ---------- 真 pyOCD + 随包的 STM32G4 器件包（不连硬件）----------


def test_real_bundled_pack_registers_stm32g431():
    pytest.importorskip("pyocd")
    from pyocd.target import TARGET, normalise_target_type_name

    files = pyocd_backend.bundled_pack_files()
    assert any(path.name.startswith("Keil.STM32G4xx_DFP.") for path in files), "vendor/cmsis_pack 里应有 STM32G4 器件包"

    support = target_support("STM32G431VBTx", files)
    assert support == {"part": "STM32G431VBTx", "source": "pack", "pack": files[0].name}
    assert normalise_target_type_name("STM32G431VBTx") in TARGET
    probe = PyOCDFlasher({"target": "STM32G431VBTx"}).probe()
    assert probe["ok"] is True and "CMSIS Pack" in probe["message"]

    with pytest.raises(FlashError) as info:  # 哪个包里都没有的型号：消息里给相近器件
        target_support("STM32G431VBX", files)
    assert "pyOCD 不认识目标器件" in str(info.value)
    assert "STM32G431VBTx" in str(info.value)
