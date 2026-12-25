"""发布包构建脚本（packaging/build.py）里不依赖 PyInstaller 的部分：平台标识、构建前检查、发布包组装与压缩。

PyInstaller 那一步要装 PyInstaller、跑几分钟，不在这里测；这里用假的程序目录把「组装 + 压缩」对 Windows 和 Linux
两个平台都走一遍——Linux 包没法在 Windows 上真实构建，压缩包里的权限和换行符靠这些测试保证。
容器镜像（packaging/docker/）的检查在 tests/test_docker_image.py。
"""
from __future__ import annotations

import importlib.util
import os
import re
import tarfile
import time
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINUX_SCRIPTS = ("install.sh", "uninstall.sh", "testsystem.service")
WINDOWS_SCRIPTS = (
    "启动.bat", "启动主服务端.bat", "启动云端服务.bat", "安装开机自启.bat", "取消开机自启.bat",
    "启动主服务端常驻.bat", "安装Hub开机自启.bat", "取消Hub开机自启.bat", "配置Hub防火墙端口.bat", "选择本机工站.bat",
)
#: 发布包根目录附带的说明文档（build.py 缺一份就报错）
BUNDLED_DOCS = ("DEPLOY.md", "HUB_DEPLOY.md", "CLOUD_HUB.md", "HUB_CONSOLE.md")


@pytest.fixture(scope="module")
def build() -> ModuleType:
    """按文件路径导入 packaging/build.py：packaging 不是包，导入时也不该发生任何构建动作。"""
    spec = importlib.util.spec_from_file_location("ts_build", ROOT / "packaging" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def workspace(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 dist 目录指到临时目录，并放一个假的 PyInstaller 程序目录；vendor 各目录也换成假货（不拷真的几十 MB）。"""
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
    fake_vendor = tmp_path / "vendor" / "forge_writer"
    fake_vendor.mkdir(parents=True)
    (fake_vendor / "FTMcuForgeWriter.exe").write_bytes(b"MZ fake forge writer")
    (fake_vendor / "FTechUsbDownloadDllU.dll").write_bytes(b"fake dll")
    monkeypatch.setattr(build, "VENDOR_TOOL", fake_vendor)
    fake_fm = tmp_path / "vendor" / "flash_magic"
    fake_fm.mkdir(parents=True)
    (fake_fm / "fm.exe").write_bytes(b"MZ fake flash magic")
    # TI SmartRF：运行时工具目录（CC2530 后端 tool_path 留空时用），安装器也随目录一起带
    cc_dir = tmp_path / "vendor" / "cc_tool"
    (cc_dir / "smartrf_flash_programmer" / "bin").mkdir(parents=True)
    (cc_dir / "smartrf_flash_programmer" / "bin" / "SmartRFProgConsole.exe").write_bytes(b"MZ fake smartrf")
    (cc_dir / "smartrf_flash_programmer" / "bin" / "MSP430.dll").write_bytes(b"fake dll")
    (cc_dir / "Setup_SmartRF_Flash_Programmer-1.12.8.exe").write_bytes(b"MZ fake flash programmer")
    # pyOCD 的 CMSIS 器件包目录（STM32G4 等）：至少一个 .pack 在，后端才能认这些型号
    pack_dir = tmp_path / "vendor" / "cmsis_pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "Keil.STM32G4xx_DFP.2.2.0.pack").write_bytes(b"PK fake cmsis pack")
    (pack_dir / "README.txt").write_text("fake readme", encoding="utf-8")
    monkeypatch.setattr(build, "VENDOR_TOOLS_REQUIRED", {
        "forge_writer": (fake_vendor, "FTMcuForgeWriter.exe", "峰岹 ForgeWriter 烧录工具"),
        "flash_magic": (fake_fm, "fm.exe", "Flash Magic 烧录工具"),
        "cc_tool": (cc_dir, "smartrf_flash_programmer/bin/SmartRFProgConsole.exe", "TI SmartRF Flash Programmer（CC2530）"),
        "cmsis_pack": (pack_dir, "Keil.STM32G4xx_DFP.2.2.0.pack", "pyOCD STM32G4 CMSIS 器件包"),
    })
    # 外部烧录工具的安装器（jlink / st_link）：假的 exe/zip 即可，只验证“有就带、缺就告警”
    jlink_dir = tmp_path / "vendor" / "jlink"
    jlink_dir.mkdir(parents=True)
    (jlink_dir / "JLink_Windows_V9999_x86_64.exe").write_bytes(b"MZ fake jlink installer")
    st_dir = tmp_path / "vendor" / "st_link"
    st_dir.mkdir(parents=True)
    (st_dir / "STM32_ST-LINK_Utility_v4.6.0_setup.exe").write_bytes(b"MZ fake st-link setup")
    monkeypatch.setattr(build, "VENDOR_INSTALLERS", {
        "jlink": (jlink_dir, "JLink_Windows_*.exe", "SEGGER J-Link 软件"),
        "st_link": (st_dir, "*ST-LINK*setup.exe", "ST-Link 探针驱动（ST-LINK Utility）"),
    })
    return tmp_path / "dist"


def fake_program(dist: Path, tag: str) -> None:
    program = dist / "testsystem"
    program.mkdir(parents=True)
    name = "testsystem.exe" if tag.startswith("windows") else "testsystem"
    (program / name).write_bytes(b"MZ fake executable")
    (program / "_internal").mkdir()
    (program / "_internal" / "python312.dll").write_bytes(b"\0\0")


# ---------- 版本与平台 ----------


def test_app_version_is_the_single_source(build: ModuleType) -> None:
    version = build.app_version()
    source = (ROOT / "src" / "testsystem" / "version.py").read_text(encoding="utf-8")
    assert f'APP_VERSION = "{version}"' in source
    # pyproject.toml 里的项目版本必须与它一致（build.py 发现不一致会直接报错）
    declared = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    assert declared is not None and declared.group(1) == version


def test_app_version_rejects_mismatch(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "src" / "testsystem").mkdir(parents=True)
    (tmp_path / "src" / "testsystem" / "version.py").write_text('APP_VERSION = "9.9.9"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "testsystem"\nversion = "1.0.0"\n', encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="版本号不一致"):
        build.app_version()


def test_platform_tag(build: ModuleType) -> None:
    system, _, arch = build.platform_tag().partition("-")
    assert system in {"windows", "linux"}
    assert arch


def test_unsupported_build_system_is_rejected(build: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="不支持的构建系统"):
        build.platform_tag()


# ---------- 构建前检查 ----------


def test_frontend_check(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static, source = tmp_path / "static", tmp_path / "frontend" / "src"
    static.mkdir()
    source.mkdir(parents=True)
    monkeypatch.setattr(build, "STATIC", static)
    monkeypatch.setattr(build, "FRONTEND_SRC", source)
    with pytest.raises(SystemExit, match="找不到前端构建产物"):
        build.check_frontend(False)

    index, console = static / "index.html", static / "hub.html"
    page, edited = source / "App.vue", source / "Page.vue"
    index.write_text("<html></html>", encoding="utf-8")
    page.write_text("<template>1</template>", encoding="utf-8")
    # 只构建了终端界面、缺控制台入口（hub.html）：--hub / --cloud 打开首页会是空的
    with pytest.raises(SystemExit, match="hub.html"):
        build.check_frontend(False)
    console.write_text("<html></html>", encoding="utf-8")
    # 刚构建完时两者时间几乎相同：源码略新不算“忘了构建”
    build.check_frontend(False)

    stale = time.time() - build.STALE_TOLERANCE_SECONDS - 5 * 60
    edited.write_text("<template>2</template>", encoding="utf-8")
    # 两个入口里只忘了重新构建控制台：以旧的那个为准
    os.utime(console, (stale, stale))
    with pytest.raises(SystemExit, match="前端源码比构建产物新"):
        build.check_frontend(False)
    build.check_frontend(True)


def test_build_env_requires_hardware_drivers(build: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.util.find_spec
    missing = [module for module in build.REQUIRED_MODULES if real(module) is None]
    if missing:
        pytest.skip(f"当前环境没装 {', '.join(sorted({build.REQUIRED_MODULES[module] for module in missing}))}，跳过正向检查")
    monkeypatch.setattr(build.importlib.util, "find_spec", lambda name: None if name == "can" else real(name))
    with pytest.raises(SystemExit, match="python-can"):
        build.check_build_env()
    monkeypatch.setattr(build.importlib.util, "find_spec", real)
    build.check_build_env()  # 装齐了 hardware 可选依赖的环境不该报错


def test_windows_scripts_are_gbk_with_crlf(build: ModuleType, tmp_path: Path) -> None:
    for name in WINDOWS_SCRIPTS:
        target = tmp_path / name
        build.copy_text(build.PACKAGING / "windows" / name, target, "\r\n", encoding="gbk")
        payload = target.read_bytes()
        assert b"\n" not in payload.replace(b"\r\n", b""), f"{name} 里有裸 LF"
        # cmd 在 chcp 65001 下读含中文的批处理会把半行当成命令执行：发布包里的脚本必须是 GBK，代码页用 936
        with pytest.raises(UnicodeDecodeError):
            payload.decode("utf-8")
        text = payload.decode("gbk")
        assert "chcp 936 >nul" in text and not re.search(r"(?m)^\s*chcp\s+65001", text), name
    assert "关闭本窗口即停止服务" in (tmp_path / "启动.bat").read_bytes().decode("gbk")


def test_role_launchers_pass_their_flag() -> None:
    """三种角色共用一个 exe：启动脚本之间的区别只有启动参数。"""
    packaging = ROOT / "packaging" / "windows"
    assert b"--hub" in (packaging / "启动主服务端.bat").read_bytes()
    assert b"--cloud" in (packaging / "启动云端服务.bat").read_bytes()
    terminal = (packaging / "启动.bat").read_text(encoding="utf-8")
    assert "--hub" not in terminal and "--cloud" not in terminal


def test_spec_collects_hub_modules_automatically() -> None:
    """--hub / --cloud 的应用在启动器函数里才导入，PyInstaller 静态分析看不到。
    spec 按磁盘文件自动收集 hub 与 hubsync 下的全部子模块，新增模块不用再改 spec。"""
    spec = (ROOT / "packaging" / "testsystem.spec").read_text(encoding="utf-8")
    assert '"testsystem.hub", "testsystem.hubsync"' in spec, "两个包本身要列进 hiddenimports"
    assert 'for _package in ("testsystem.hub", "testsystem.hubsync")' in spec and "submodule_names(_package)" in spec
    assert "testsystem/hub/static" in spec, "管理页是静态文件，要作为数据文件收进包"
    # 控制台（看板 / 流程编排）是 hub.html 入口：只构建了终端界面时打包直接报错，不然 --hub 打开首页是空的
    assert '"index.html", "hub.html"' in spec



def test_spec_collects_esptool_stub_and_pyocd_data() -> None:
    """esptool 的 stub JSON 和 pyocd 的数据文件不是 .py，PyInstaller 不会自动收：
    漏了 esptool 的 stub 会在打包版上识别出 ESP32-S3 后立刻报 stub data is missing。"""
    spec = (ROOT / "packaging" / "testsystem.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("esptool"' in spec
    assert 'collect_data_files("pyocd"' in spec


def test_spec_collects_cmsis_pack_manager_dll_and_tools(build: ModuleType) -> None:
    """pyOCD 认 STM32G4 必须经 cmsis_pack_manager 的 cffi .dll：非 .pyd 不会被静态分析收进包，必须在 spec 里显式带 binaries。"""
    spec = (ROOT / "packaging" / "testsystem.spec").read_text(encoding="utf-8")
    assert 'collect_dynamic_libs("cmsis_pack_manager")' in spec
    assert 'binaries=[*collect_dynamic_libs("cmsis_pack_manager")]' in spec
    assert '"cmsis_pack_manager"' in spec and '"appdirs"' in spec
    assert build.WINDOWS_SCRIPTS and set(WINDOWS_SCRIPTS) <= set(build.WINDOWS_SCRIPTS)

def _make_fake_release_archive(path: Path, top: str, term_db_bytes: bytes) -> Path:
    import io
    import sqlite3

    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(f"{top}/testsystem/data/testsystem.db", term_db_bytes)
            bundle.writestr(f"{top}/testsystem/testsystem.exe", b"MZ fake")
            bundle.writestr(f"{top}/testsystem/hub-data/old-junk.log", b"junk")
    else:
        with tarfile.open(path, "w:gz") as bundle:
            for name, data in (
                (f"{top}/testsystem/data/testsystem.db", term_db_bytes),
                (f"{top}/testsystem/testsystem", b"ELF fake"),
                (f"{top}/testsystem/hub-data/old-junk.log", b"junk"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
    return path


def _check_clean_hub_db(path: Path, expected: tuple[int, int, int]) -> None:
    import json
    import sqlite3

    conn = sqlite3.connect(str(path))
    try:
        counts = (
            conn.execute("SELECT COUNT(*) FROM flows WHERE deleted_at IS NULL").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM products WHERE deleted_at IS NULL").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM stations WHERE deleted_at IS NULL").fetchone()[0],
        )
        assert counts == expected, (counts, expected)
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0] == 0
        assert conn.execute("SELECT value_json FROM settings WHERE key='auth_secret'").fetchone() is None
        enroll = json.loads(conn.execute("SELECT value_json FROM settings WHERE key='enrollment'").fetchone()[0])
        assert enroll["mode"] == "open" and enroll["discovery"] is True
    finally:
        conn.close()


def test_inject_line_deploy_uses_archive_bundled_db_not_external(tmp_path: Path, build: ModuleType) -> None:
    """不传 term_db_path 时，Hub 主库内容必须来自目标包内的 testsystem/data/testsystem.db，而非外部工作区库。"""
    import sqlite3

    seed = (ROOT / "src" / "data" / "testsystem.db").read_bytes()
    # 构造一个与外部 src/data 明显不同的包内库：删掉一半启用脚本（如只保留 2 个）
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        mod_db = Path(td) / "mod.db"
        mod_db.write_bytes(seed)
        conn = sqlite3.connect(str(mod_db))
        keep_ids = [r[0] for r in conn.execute("SELECT id FROM scripts WHERE deleted_at IS NULL ORDER BY id LIMIT 2")]
        conn.execute(f"DELETE FROM scripts WHERE id NOT IN ({','.join('?' for _ in keep_ids)})", keep_ids)
        conn.commit()
        c = sqlite3.connect(str(mod_db))
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        mod_bytes = mod_db.read_bytes()
        expected_flows = 2

        zp = _make_fake_release_archive(tmp_path / "inpkg.zip", "testsystem-9.9.9-windows-x64", mod_bytes)
        build.inject_line_deploy(zp, ROOT / "packaging" / "line-config")
        with zipfile.ZipFile(zp) as bundle:
            hub_out = Path(td) / "hub_from_zip.db"
            hub_out.write_bytes(bundle.read("testsystem-9.9.9-windows-x64/testsystem/hub-data/hub.db"))
        _check_clean_hub_db(hub_out, (expected_flows, 5, 4))

        tp = tmp_path / "inpkg.tar.gz"
        _make_fake_release_archive(tp, "testsystem-9.9.9-linux-x64", mod_bytes)
        build.inject_line_deploy(tp, ROOT / "packaging" / "line-config")
        with tarfile.open(tp, "r:*") as bundle:
            hub_out2 = Path(td) / "hub_from_tar.db"
            hub_out2.write_bytes(bundle.extractfile("testsystem-9.9.9-linux-x64/testsystem/hub-data/hub.db").read())
        _check_clean_hub_db(hub_out2, (expected_flows, 5, 4))


def test_inject_line_deploy_zip_and_tar_idempotent(build: ModuleType, tmp_path: Path) -> None:
    import sqlite3
    import tomllib

    seed_db = ROOT / "src" / "data" / "testsystem.db"
    if not seed_db.is_file():
        pytest.skip("本机没有 src/data/testsystem.db 种子库")
    seed_bytes = seed_db.read_bytes()
    probe = tmp_path / "probe.db"
    probe.write_bytes(seed_bytes)
    c = sqlite3.connect(str(probe))
    expected = (
        c.execute("SELECT COUNT(*) FROM scripts WHERE deleted_at IS NULL").fetchone()[0],
        c.execute("SELECT COUNT(*) FROM mes_products WHERE enabled=1").fetchone()[0],
        c.execute("SELECT COUNT(*) FROM mes_stations WHERE enabled=1").fetchone()[0],
    )
    c.close()
    cfg = ROOT / "packaging" / "line-config"

    for archive_path, top in (
        (tmp_path / "release.zip", "testsystem-9.9.9-windows-x64"),
        (tmp_path / "release.tar.gz", "testsystem-9.9.9-linux-x64"),
    ):
        _make_fake_release_archive(archive_path, top, seed_bytes)
        build.inject_line_deploy(archive_path, cfg, term_db_path=probe)
        build.inject_line_deploy(archive_path, cfg, term_db_path=probe)  # 幂等：第二次不增加重复条目

        hub_out = tmp_path / ("hub_" + archive_path.suffix.replace(".", "_") + ".db")
        if archive_path.suffix == ".zip":
            with zipfile.ZipFile(archive_path) as bundle:
                names = bundle.namelist()
                assert len(names) == len(set(names)), "zip 内出现重复条目"
                hub_entries = [n for n in names if n.startswith(f"{top}/testsystem/hub-data/")]
                assert hub_entries == [f"{top}/testsystem/hub-data/hub.db"]
                hub_out.write_bytes(bundle.read(f"{top}/testsystem/hub-data/hub.db"))
                tconf = tomllib.loads(bundle.read(f"{top}/testsystem/testsystem.conf").decode("utf-8"))
                hconf = tomllib.loads(bundle.read(f"{top}/testsystem/testsystem-hub.conf").decode("utf-8"))
                for i in range(1, 5):
                    assert f"{top}/station-config/testsystem-00{i}.conf" in names
        else:
            with tarfile.open(archive_path, "r:*") as bundle:
                names = [m.name for m in bundle.getmembers()]
                assert len(names) == len(set(names)), "tar 内出现重复条目"
                hub_entries = [n for n in names if n.startswith(f"{top}/testsystem/hub-data/")]
                assert hub_entries == [f"{top}/testsystem/hub-data/hub.db"]
                hub_out.write_bytes(bundle.extractfile(f"{top}/testsystem/hub-data/hub.db").read())
                tconf = tomllib.loads(bundle.extractfile(f"{top}/testsystem/testsystem.conf").read().decode("utf-8"))
                hconf = tomllib.loads(bundle.extractfile(f"{top}/testsystem/testsystem-hub.conf").read().decode("utf-8"))
                for member in bundle.getmembers():
                    assert member.mode == 0o644 or member.isdir(), member.name
        _check_clean_hub_db(hub_out, expected)
        assert tconf["hub"]["station_code"] == "001" and hconf["server"]["port"] == 8100
        hub_out.unlink()


def test_copy_text_rejects_characters_outside_gbk(build: ModuleType, tmp_path: Path) -> None:
    source = tmp_path / "源.bat"
    source.write_text("echo \U0001f680 火箭\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="gbk"):
        build.copy_text(source, tmp_path / "out.bat", "\r\n", encoding="gbk")


# ---------- 组装与压缩 ----------


def test_assemble_linux_release(build: ModuleType, workspace: Path) -> None:
    fake_program(workspace, "linux-x64")
    release = build.assemble("9.9.9", "linux-x64")
    assert release == workspace / "testsystem-9.9.9-linux-x64"
    for name in LINUX_SCRIPTS:
        payload = (release / name).read_bytes()
        assert b"\r" not in payload, f"{name} 必须是 LF"
        assert payload.startswith(b"#!/usr/bin/env bash") or name.endswith(".service")
    conf = (release / "testsystem" / "testsystem.conf.example").read_bytes()
    assert b"\r" not in conf and b"data_dir" in conf
    assert (release / "testsystem" / "testsystem-hub.conf.example").is_file()
    assert (release / "testsystem" / "testsystem-cloud.conf.example").is_file()
    for name in BUNDLED_DOCS:
        assert (release / name).is_file(), f"发布包里要附带 {name}"
    assert (release / "testsystem" / "testsystem").is_file()
    assert not list(release.glob("*.bat")), "Linux 包里不该有 Windows 脚本"
    assert not (release / "testsystem" / "vendor").exists(), "Linux 包不带峰岹烧录工具（仅 Windows 可跑）"


def test_linux_archive_has_normalized_modes(build: ModuleType, workspace: Path) -> None:
    fake_program(workspace, "linux-x64")
    release = build.assemble("9.9.9", "linux-x64")
    target = build.archive(release, "linux-x64")
    assert target.name == "testsystem-9.9.9-linux-x64.tar.gz" and target.is_file()
    with tarfile.open(target) as bundle:
        members = {member.name: member for member in bundle.getmembers()}
    prefix = "testsystem-9.9.9-linux-x64"
    for name, member in members.items():
        assert name.startswith(prefix)
        assert (member.uid, member.gid, member.uname, member.gname) == (0, 0, "root", "root"), name
        if member.isdir() or name.endswith((".sh", "/testsystem/testsystem")):
            assert member.mode == 0o755, name
        else:
            assert member.mode == 0o644, name
    assert f"{prefix}/install.sh" in members and f"{prefix}/testsystem/testsystem" in members


def test_assemble_windows_release(build: ModuleType, workspace: Path) -> None:
    fake_program(workspace, "windows-x64")
    release = build.assemble("9.9.9", "windows-x64")
    for name in WINDOWS_SCRIPTS:
        payload = (release / name).read_bytes()
        assert b"\n" not in payload.replace(b"\r\n", b""), f"{name} 必须是 CRLF"
        assert "chcp 936" in payload.decode("gbk")
        with pytest.raises(UnicodeDecodeError):
            payload.decode("utf-8")
    assert (release / "testsystem" / "testsystem.exe").is_file()
    assert (release / "testsystem" / "testsystem.conf.example").is_file()
    assert (release / "testsystem" / "testsystem-hub.conf.example").is_file()
    assert (release / "testsystem" / "testsystem-cloud.conf.example").is_file()
    for name in BUNDLED_DOCS:
        assert (release / name).is_file(), f"发布包里要附带 {name}"
    assert not any((release / name).exists() for name in LINUX_SCRIPTS), "Windows 包里不该有 Linux 脚本"

    # 外部烧录工具安装器（J-Link / TI Flash Programmer / ST-Link 驱动）随包分发
    assert (release / "testsystem" / "vendor" / "flash_magic" / "fm.exe").is_file()
    assert (release / "testsystem" / "vendor" / "jlink" / "JLink_Windows_V9999_x86_64.exe").is_file()
    assert (release / "testsystem" / "vendor" / "cc_tool" / "Setup_SmartRF_Flash_Programmer-1.12.8.exe").is_file()
    assert (release / "testsystem" / "vendor" / "cc_tool" / "smartrf_flash_programmer" / "bin" / "SmartRFProgConsole.exe").is_file()
    assert (release / "testsystem" / "vendor" / "st_link" / "STM32_ST-LINK_Utility_v4.6.0_setup.exe").is_file()
    # pyOCD 的 STM32G4 器件包随包分发（不联网也能认 STM32G431VBTx）
    assert (release / "testsystem" / "vendor" / "cmsis_pack" / "Keil.STM32G4xx_DFP.2.2.0.pack").is_file()

    target = build.archive(release, "windows-x64")
    assert target.name == "testsystem-9.9.9-windows-x64.zip"
    with zipfile.ZipFile(target) as bundle:
        names = bundle.namelist()
    assert "testsystem-9.9.9-windows-x64/启动.bat" in names
    assert "testsystem-9.9.9-windows-x64/启动云端服务.bat" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/testsystem.exe" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/vendor/jlink/JLink_Windows_V9999_x86_64.exe" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/vendor/st_link/STM32_ST-LINK_Utility_v4.6.0_setup.exe" in names
    assert all(name.startswith("testsystem-9.9.9-windows-x64/") for name in names)


def test_assemble_windows_release_warns_without_installers(build: ModuleType, workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """jlink/st_link 安装器缺失：不拦构建，打印告警让部署的人从官网下载。"""
    fake_program(workspace, "windows-x64")
    monkeypatch.setattr(build, "VENDOR_INSTALLERS", {"jlink": (workspace.parent / "no-such-jlink", "JLink_*.exe", "SEGGER J-Link 软件")})
    release = build.assemble("9.9.9", "windows-x64")
    assert "警告" in capsys.readouterr().out
    assert not (release / "testsystem" / "vendor" / "jlink").exists()


def test_assemble_windows_release_bundles_forge_writer(build: ModuleType, workspace: Path) -> None:
    """峰岹 ForgeWriter 工具整目录随 Windows 发布包分发（通道 tool_path 留空时运行时默认用它）。"""
    fake_program(workspace, "windows-x64")
    release = build.assemble("9.9.9", "windows-x64")
    bundled = release / "testsystem" / "vendor" / "forge_writer"
    assert (bundled / "FTMcuForgeWriter.exe").is_file()
    assert (bundled / "FTechUsbDownloadDllU.dll").is_file()

    target = build.archive(release, "windows-x64")
    with zipfile.ZipFile(target) as bundle:
        assert "testsystem-9.9.9-windows-x64/testsystem/vendor/forge_writer/FTMcuForgeWriter.exe" in bundle.namelist()


def test_assemble_windows_release_needs_forge_writer(build: ModuleType, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """仓库里缺峰岹工具：Windows 打包直接报错，不让静默少带的包流到产线。"""
    fake_program(workspace, "windows-x64")
    monkeypatch.setattr(build, "VENDOR_TOOLS_REQUIRED", {
        "forge_writer": (workspace.parent / "no-such-vendor" / "forge_writer", "FTMcuForgeWriter.exe", "峰岹 ForgeWriter 烧录工具"),
    })
    with pytest.raises(SystemExit, match="峰岹 ForgeWriter 烧录工具"):
        build.assemble("9.9.9", "windows-x64")


def test_assemble_windows_release_needs_smartrf(build: ModuleType, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """仓库里缺 SmartRF 工具：Windows 打包直接报错（CC2530 后端依赖自带的工具目录）。"""
    fake_program(workspace, "windows-x64")
    monkeypatch.setattr(build, "VENDOR_TOOLS_REQUIRED", {
        "cc_tool": (
            workspace.parent / "no-such-vendor" / "cc_tool",
            "smartrf_flash_programmer/bin/SmartRFProgConsole.exe",
            "TI SmartRF Flash Programmer（CC2530）",
        ),
    })
    with pytest.raises(SystemExit, match="TI SmartRF Flash Programmer"):
        build.assemble("9.9.9", "windows-x64")


def test_assemble_needs_pyinstaller_output_and_deploy_doc(build: ModuleType, workspace: Path) -> None:
    with pytest.raises(SystemExit, match="找不到"):
        build.assemble("9.9.9", "windows-x64")
    fake_program(workspace, "windows-x64")
    (workspace / "testsystem" / "testsystem.exe").unlink()
    with pytest.raises(SystemExit, match="PyInstaller 没有产出"):
        build.assemble("9.9.9", "windows-x64")


def test_assemble_needs_every_bundled_doc(build: ModuleType, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """随包的说明少一份（比如新写了 HUB_CONSOLE.md 却没建文件）就拦下，不让缺说明的包流出去。"""
    fake_program(workspace, "windows-x64")
    docs = workspace.parent / "docs"
    docs.mkdir()
    for name in BUNDLED_DOCS[:-1]:
        (docs / name).write_text("# 说明\n", encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", workspace.parent)
    with pytest.raises(SystemExit, match=f"docs/{BUNDLED_DOCS[-1]}"):
        build.assemble("9.9.9", "windows-x64")
    (docs / BUNDLED_DOCS[-1]).write_text("# 控制台\n", encoding="utf-8")
    release = build.assemble("9.9.9", "windows-x64")
    assert (release / BUNDLED_DOCS[-1]).read_text(encoding="utf-8") == "# 控制台\n"


def test_size_text(build: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "big.bin"
    path.write_bytes(b"\0" * (3 * 1024 * 1024 + 512 * 1024))
    assert build.size_text(path) == "3.5 MB"


def test_copy_data_dir_snapshots_database_and_skips_runtime_files(build: ModuleType, tmp_path: Path):
    """--with-data：数据库用 backup API 做一致性快照，固件仓原样带，pid/WAL 运行期文件不进包。"""
    import sqlite3

    source = tmp_path / "srcdata"
    source.mkdir()
    source_db = source / "testsystem.db"
    conn = sqlite3.connect(source_db)
    conn.execute("CREATE TABLE demo(value TEXT)")
    conn.execute("INSERT INTO demo VALUES ('带数据的库')")
    conn.commit()
    conn.close()
    (source / "testsystem.db-wal").write_bytes(b"wal")
    (source / "testsystem.db-shm").write_bytes(b"shm")
    (source / "testsystem.pid").write_text("12345", encoding="utf-8")
    firmware = source / "firmware"
    firmware.mkdir()
    (firmware / "firmware.json").write_text("[]", encoding="utf-8")

    release = tmp_path / "release"
    (release / "testsystem").mkdir(parents=True)
    build.copy_data_dir(release, source)

    data = release / "testsystem" / "data"
    assert (data / "firmware" / "firmware.json").is_file()
    assert not (data / "testsystem.db-wal").exists()
    assert not (data / "testsystem.db-shm").exists()
    assert not (data / "testsystem.pid").exists()
    copied = sqlite3.connect(data / "testsystem.db")
    try:
        assert copied.execute("SELECT value FROM demo").fetchone()[0] == "带数据的库"
    finally:
        copied.close()


def test_copy_data_dir_missing_source_fails(build: ModuleType, tmp_path: Path):
    release = tmp_path / "release"
    (release / "testsystem").mkdir(parents=True)
    with pytest.raises(SystemExit, match="找不到数据目录"):
        build.copy_data_dir(release, tmp_path / "no-such-data")


def _data_source(tmp_path: Path) -> Path:
    """现网数据目录假货：数据库（含账号与会话密钥）+ 固件仓 + 运行期文件（WAL/pid 注入后不进包）。"""
    import sqlite3

    source = tmp_path / "srcdata"
    source.mkdir()
    conn = sqlite3.connect(source / "testsystem.db")
    conn.execute("CREATE TABLE demo(value TEXT)")
    conn.execute("INSERT INTO demo VALUES ('现网库')")
    conn.execute("CREATE TABLE users(username TEXT PRIMARY KEY, password_salt TEXT, password_hash TEXT)")
    conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [("admin", "salt-a", "hash-a"), ("operator", "salt-b", "hash-b")])
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value_json TEXT)")
    conn.executemany("INSERT INTO settings VALUES (?, ?)", [("auth_secret", "签名密钥"), ("station_id", '"001"')])
    conn.commit()
    conn.close()
    (source / "firmware").mkdir()
    (source / "firmware" / "fw.json").write_text("[]", encoding="utf-8")
    (source / "testsystem.db-wal").write_bytes(b"wal")
    (source / "testsystem.pid").write_text("12345", encoding="utf-8")
    return source


def _seeded_db_rows(archive: Path, member: str, tag: str) -> tuple[int, set[str]]:
    """注入后包内 testsystem/data/testsystem.db 的用户数与 settings 键集合（zip/tar.gz 各自取）。"""
    import sqlite3

    if tag == "zip":
        with zipfile.ZipFile(archive) as bundle:
            payload = bundle.read(member)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            payload = bundle.extractfile(member).read()
    seeded = Path(str(archive) + ".check.db")
    seeded.write_bytes(payload)
    conn = sqlite3.connect(seeded)
    try:
        users = conn.execute("SELECT count(*) FROM users").fetchone()[0]
        keys = {row[0] for row in conn.execute("SELECT key FROM settings")}
    finally:
        conn.close()
    seeded.unlink()
    return users, keys


def _fake_release(tmp_path: Path, tag: str) -> tuple[Path, Path]:
    """假发布目录（testsystem-9.9.9-<tag>/testsystem/程序 + 一个旧的 data 条目），返回 (目录, 程序目录)。"""
    release = tmp_path / f"testsystem-9.9.9-{tag}"
    program = release / "testsystem"
    program.mkdir(parents=True)
    (program / ("testsystem.exe" if "windows" in tag else "testsystem")).write_bytes(b"MZ fake program")
    (program / "data").mkdir()
    (program / "data" / "stale.txt").write_text("旧数据", encoding="utf-8")
    return release, program


def test_inject_data_replaces_data_dir_in_zip(build: ModuleType, tmp_path: Path):
    """--inject-data（zip）：CI 出的基础包里 testsystem/data/ 整目录换成现网快照，程序条目保留。"""
    import sqlite3
    import zipfile

    source = _data_source(tmp_path)
    release, _program = _fake_release(tmp_path, "windows-x64")
    archive = tmp_path / "testsystem-9.9.9-windows-x64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(release.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(tmp_path).as_posix())

    assert build.inject_data(archive, source) == archive

    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        assert "testsystem-9.9.9-windows-x64/testsystem/testsystem.exe" in names
        assert "testsystem-9.9.9-windows-x64/testsystem/data/stale.txt" not in names
        assert "testsystem-9.9.9-windows-x64/testsystem/data/firmware/fw.json" in names
        assert not any(name.endswith(("testsystem.db-wal", "testsystem.pid")) for name in names)
        seeded = tmp_path / "seeded.db"
        seeded.write_bytes(bundle.read("testsystem-9.9.9-windows-x64/testsystem/data/testsystem.db"))
    copied = sqlite3.connect(seeded)
    try:
        assert copied.execute("SELECT value FROM demo").fetchone()[0] == "现网库"
    finally:
        copied.close()
    # 默认脱敏：账号与会话密钥不进包，业务设置键与业务数据保留——首启 initialize() 重建默认账号
    users, keys = _seeded_db_rows(archive, "testsystem-9.9.9-windows-x64/testsystem/data/testsystem.db", "zip")
    assert users == 0
    assert "auth_secret" not in keys and "station_id" in keys
    copied = sqlite3.connect(seeded)
    try:
        assert copied.execute("SELECT value FROM demo").fetchone()[0] == "现网库"
    finally:
        copied.close()


def test_inject_data_keep_credentials_preserves_accounts(build: ModuleType, tmp_path: Path):
    """--keep-credentials（sanitize=False）：连账号一起带的分发场合，users 与 auth_secret 原样进包。"""
    source = _data_source(tmp_path)
    release, _program = _fake_release(tmp_path, "windows-x64")
    archive = tmp_path / "testsystem-9.9.9-windows-x64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(release.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(tmp_path).as_posix())
    build.inject_data(archive, source, sanitize=False)
    users, keys = _seeded_db_rows(archive, "testsystem-9.9.9-windows-x64/testsystem/data/testsystem.db", "zip")
    assert users == 2
    assert "auth_secret" in keys


def test_inject_data_replaces_data_dir_in_tar_gz(build: ModuleType, tmp_path: Path):
    """--inject-data（tar.gz）：新条目按发布口径归一化（目录 755 / 文件 644、属主 root），旧 data 条目剥掉。"""
    import sqlite3
    import tarfile

    source = _data_source(tmp_path)
    release, _program = _fake_release(tmp_path, "linux-x64")
    archive = tmp_path / "testsystem-9.9.9-linux-x64.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(release, arcname=release.name)

    build.inject_data(archive, source)

    with tarfile.open(archive, "r:gz") as bundle:
        members = {member.name: member for member in bundle.getmembers()}
        assert "testsystem-9.9.9-linux-x64/testsystem/testsystem" in members
        assert "testsystem-9.9.9-linux-x64/testsystem/data/stale.txt" not in members
        directory = members["testsystem-9.9.9-linux-x64/testsystem/data/firmware"]
        assert directory.isdir() and directory.mode == 0o755 and directory.uid == 0
        payload = members["testsystem-9.9.9-linux-x64/testsystem/data/firmware/fw.json"]
        assert payload.isfile() and payload.mode == 0o644 and payload.uname == "root"
        extracted = tmp_path / "seeded.db"
        extracted.write_bytes(bundle.extractfile("testsystem-9.9.9-linux-x64/testsystem/data/testsystem.db").read())
    copied = sqlite3.connect(extracted)
    try:
        assert copied.execute("SELECT value FROM demo").fetchone()[0] == "现网库"
    finally:
        copied.close()
    users, keys = _seeded_db_rows(archive, "testsystem-9.9.9-linux-x64/testsystem/data/testsystem.db", "tar")
    assert users == 0 and "auth_secret" not in keys


def test_inject_data_rejects_missing_archive_and_bad_format(build: ModuleType, tmp_path: Path):
    source = _data_source(tmp_path)
    with pytest.raises(SystemExit, match="找不到发布包"):
        build.inject_data(tmp_path / "no-such.zip", source)
    junk = tmp_path / "not-a-package.rar"
    junk.write_bytes(b"junk")
    with pytest.raises(SystemExit, match="不认识的发布包格式"):
        build.inject_data(junk, source)
