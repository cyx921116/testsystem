"""发布包构建脚本（packaging/build.py）里不依赖 PyInstaller 的部分：平台标识、构建前检查、发布包组装与压缩。

PyInstaller 那一步要装 PyInstaller、跑几分钟，不在这里测；这里用假的程序目录把「组装 + 压缩」对 Windows 和 Linux
两个平台都走一遍——Linux 包没法在 Windows 上真实构建，压缩包里的权限和换行符靠这些测试保证。
发布包不带任何现网数据与配置（数据由终端 / Hub 自己备份恢复），组装完的最后一道闸在这里验证。
容器镜像（packaging/docker/）的检查在 tests/test_docker_image.py。
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import tarfile
import time
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINUX_SCRIPTS = ("install.sh", "uninstall.sh", "testsystem.service")
#: 发布包只带终端的启动脚本（Hub 已迁到 NAS 容器部署，云端同理）：这 4 个之外一个都不许再进包
WINDOWS_SCRIPTS = ("启动.bat", "安装开机自启.bat", "取消开机自启.bat", "选择本机工站.bat")
HUB_CLOUD_SCRIPTS = (
    "启动主服务端.bat", "启动主服务端常驻.bat", "启动云端服务.bat",
    "安装Hub开机自启.bat", "取消Hub开机自启.bat", "配置Hub防火墙端口.bat",
)
#: 发布包根目录附带的说明文档（build.py 缺一份就报错）：只有终端部署步骤，Hub / 云端文档不进包
BUNDLED_DOCS = ("DEPLOY.md",)
HUB_CLOUD_DOCS = ("HUB_DEPLOY.md", "CLOUD_HUB.md", "HUB_CONSOLE.md")
#: 随程序走的配置样例：只有终端的；Hub / 云端的配置样例留给 NAS 容器部署从仓库取
BUNDLED_CONF_EXAMPLES = ("testsystem.conf.example",)
HUB_CLOUD_CONF_EXAMPLES = ("testsystem-hub.conf.example", "testsystem-cloud.conf.example")
#: 随 Windows 包分发的工站预置配置（只是配置模板：Hub 地址、工站编号）
STATION_PRESETS = tuple(f"testsystem-00{index}.conf" for index in range(1, 5))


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


def assert_release_is_terminal_only(release: Path) -> None:
    """发布包只有终端的东西：Hub 已迁到 NAS 容器部署，Hub / 云端的启动脚本、配置样例、说明文档一个都不进包。"""
    names = {path.relative_to(release).as_posix() for path in release.rglob("*") if path.is_file()}
    for script in HUB_CLOUD_SCRIPTS:
        assert script not in names, f"Hub / 云端启动脚本 {script} 不应进包"
    for name in HUB_CLOUD_CONF_EXAMPLES:
        assert f"testsystem/{name}" not in names, f"Hub / 云端配置样例 {name} 不应进包"
    for doc in HUB_CLOUD_DOCS:
        assert doc not in names, f"Hub / 云端说明 {doc} 不应进包"


# ---------- 版本与平台 ----------


def test_app_version_is_the_single_source(build: ModuleType) -> None:
    assert build.app_version() == build.re.search(
        r'^APP_VERSION = "([^"]+)"', (build.ROOT / "src" / "testsystem" / "version.py").read_text(encoding="utf-8"), build.re.M
    ).group(1)


def test_app_version_rejects_mismatch(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_root = tmp_path / "repo"
    (fake_root / "src" / "testsystem").mkdir(parents=True)
    (fake_root / "src" / "testsystem" / "version.py").write_text('APP_VERSION = "9.9.9"\n', encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", fake_root)
    (fake_root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.9.9"\n', encoding="utf-8")
    assert build.app_version() == "9.9.9"
    (fake_root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.9.8"\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="版本号不一致"):
        build.app_version()


def test_platform_tag(build: ModuleType) -> None:
    assert build.platform_tag() in {"windows-x64", "linux-x64", "linux-arm64", "windows-arm64"}


def test_unsupported_build_system_is_rejected(build: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="不支持的构建系统"):
        build.platform_tag()


def test_frontend_check(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    source = tmp_path / "frontend-src"
    source.mkdir()
    (source / "App.vue").write_text("<template/>\n", encoding="utf-8")
    monkeypatch.setattr(build, "STATIC", static)
    monkeypatch.setattr(build, "FRONTEND_SRC", source)
    with pytest.raises(SystemExit, match="找不到前端构建产物"):
        build.check_frontend(False)
    for name in build.FRONTEND_ENTRIES:
        (static / name).write_text("<html></html>\n", encoding="utf-8")
    future = time.time() + build.STALE_TOLERANCE_SECONDS + 5
    os.utime(static / "index.html", (future, future))
    os.utime(static / "hub.html", (future, future))
    build.check_frontend(False)
    # 只重建了终端界面（index.html）、忘了控制台（hub.html）：以旧的那个为准，照样拦
    os.utime(source / "App.vue", (future + build.STALE_TOLERANCE_SECONDS + 5,) * 2)
    os.utime(static / "index.html", (future + build.STALE_TOLERANCE_SECONDS + 30,) * 2)
    with pytest.raises(SystemExit, match="忘了重新构建|前端源码比构建产物新"):
        build.check_frontend(False)
    build.check_frontend(True)


def test_build_env_requires_hardware_drivers(build: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    real = build.importlib.util.find_spec
    monkeypatch.setattr(build.importlib.util, "find_spec", lambda name: None if name == "pylink" else real(name))
    with pytest.raises(SystemExit, match="pylink-square"):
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
    """发布包只带终端启动脚本：启动.bat 不带 --hub / --cloud；Hub / 云端的启动脚本已从仓库删除，不许再回到包里。"""
    packaging = ROOT / "packaging" / "windows"
    terminal = (packaging / "启动.bat").read_text(encoding="utf-8")
    assert "--hub" not in terminal and "--cloud" not in terminal
    for name in HUB_CLOUD_SCRIPTS:
        assert not (packaging / name).exists(), f"{name} 是 Hub / 云端的启动脚本，Hub 已迁到 NAS，不应再随包分发"
    assert set(WINDOWS_SCRIPTS) == {path.name for path in packaging.glob("*.bat")}


def test_windows_launchers_keep_config_next_to_the_package_root() -> None:
    """配置文件与数据目录在发布包目录下（与 testsystem 文件夹并列），不在程序目录里面：换程序目录不会碰到它们。"""
    packaging = ROOT / "packaging" / "windows"
    selector = (packaging / "选择本机工站.bat").read_text(encoding="utf-8")
    assert 'copy /y "%CFG_DIR%\\testsystem-%STATION%.conf" "%~dp0testsystem.conf"' in selector
    assert "testsystem\\testsystem.conf" not in selector
    launcher = (packaging / "启动.bat").read_text(encoding="utf-8")
    assert "与 testsystem 文件夹并列" in launcher  # 样例复制到发布包目录下才生效
    assert "testsystem\\testsystem-hub.conf" not in launcher and "testsystem\\testsystem-cloud.conf" not in launcher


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


def test_copy_text_rejects_characters_outside_gbk(build: ModuleType, tmp_path: Path) -> None:
    source = tmp_path / "源.bat"
    source.write_text("echo \U0001f680 火箭\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="gbk"):
        build.copy_text(source, tmp_path / "out.bat", "\r\n", encoding="gbk")


# ---------- 组装与压缩 ----------


def test_assemble_linux_release(build: ModuleType, workspace: Path) -> None:
    fake_program(workspace, "linux-x64")
    release = build.assemble("9.9.9", "linux-x64")
    for name in LINUX_SCRIPTS:
        payload = (release / name).read_bytes()
        assert b"\r" not in payload, f"{name} 必须是 LF"
        assert payload.startswith(b"#!/usr/bin/env bash") or name.endswith(".service")
    conf = (release / "testsystem" / "testsystem.conf.example").read_bytes()
    assert b"\r" not in conf and b"data_dir" in conf
    for name in BUNDLED_DOCS:
        assert (release / name).is_file(), f"发布包里要附带 {name}"
    assert_release_is_terminal_only(release)
    assert (release / "testsystem" / "testsystem").is_file()
    assert not list(release.glob("*.bat")), "Linux 包里不该有 Windows 脚本"
    assert not (release / "testsystem" / "vendor").exists(), "Linux 包不带峰岹烧录工具（仅 Windows 可跑）"
    assert not (release / "station-config").exists(), "工站预置配置只给 Windows 的「选择本机工站.bat」用"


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
    for name in BUNDLED_CONF_EXAMPLES:
        assert (release / "testsystem" / name).is_file(), name
    for name in BUNDLED_DOCS:
        assert (release / name).is_file(), f"发布包里要附带 {name}"
    assert_release_is_terminal_only(release)
    assert not any((release / name).exists() for name in LINUX_SCRIPTS), "Windows 包里不该有 Linux 脚本"
    # 工站预置配置随包（只是配置模板），「选择本机工站.bat」把它复制成发布包目录下的 testsystem.conf
    assert tuple(sorted(path.name for path in (release / "station-config").glob("*.conf"))) == STATION_PRESETS
    assert b"\r" not in (release / "station-config" / "testsystem-001.conf").read_bytes()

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
    assert "testsystem-9.9.9-windows-x64/安装开机自启.bat" in names
    assert not any(name.rsplit("/", 1)[-1] in HUB_CLOUD_SCRIPTS for name in names), "Hub / 云端启动脚本不进包"
    assert "testsystem-9.9.9-windows-x64/testsystem/testsystem.exe" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/vendor/jlink/JLink_Windows_V9999_x86_64.exe" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/vendor/st_link/STM32_ST-LINK_Utility_v4.6.0_setup.exe" in names
    assert "testsystem-9.9.9-windows-x64/station-config/testsystem-004.conf" in names
    assert all(name.startswith("testsystem-9.9.9-windows-x64/") for name in names)


def test_release_carries_no_live_data_or_config(build: ModuleType, workspace: Path) -> None:
    """发布包只含程序与配置样例：数据库、数据目录、现网配置一个都不进包；混进来就中止构建。"""
    fake_program(workspace, "windows-x64")
    release = build.assemble("9.9.9", "windows-x64")
    build.check_release_is_clean(release)  # 刚组装好的包是干净的
    assert not (release / "data").exists() and not (release / "testsystem" / "data").exists()
    assert not list(release.glob("*.conf")) and not list((release / "testsystem").glob("*.conf"))
    assert not any(name.endswith((".db", ".pid")) for name in zipfile.ZipFile(build.archive(release, "windows-x64")).namelist())
    # （相对路径, 闸里报的说明, 核对完要清掉的东西——目录类用例整个目录一起清，别留给下一条）
    planted = (
        ("testsystem/data/testsystem.db", "testsystem/data/（数据目录）", "testsystem/data"),
        ("testsystem/hub-data/hub.db", "testsystem/hub-data/（数据目录）", "testsystem/hub-data"),
        ("data/firmware/a.bin", "data/（数据目录）", "data"),
        ("testsystem/backups/old.zip", "testsystem/backups/（数据目录）", "testsystem/backups"),
        ("testsystem/logs/testsystem.log", "testsystem/logs/（数据目录）", "testsystem/logs"),
        ("testsystem/testsystem.db-wal", "testsystem/testsystem.db-wal（数据库 / 运行期文件）", "testsystem/testsystem.db-wal"),
        ("testsystem/testsystem.pid", "testsystem/testsystem.pid（数据库 / 运行期文件）", "testsystem/testsystem.pid"),
        ("testsystem/testsystem.conf", "testsystem/testsystem.conf（现网配置", "testsystem/testsystem.conf"),
        ("testsystem/testsystem-hub.conf", "testsystem/testsystem-hub.conf（现网配置", "testsystem/testsystem-hub.conf"),
        ("testsystem.conf", "testsystem.conf（现网配置", "testsystem.conf"),
    )
    for relative, message, cleanup in planted:
        path = release / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"planted")
        with pytest.raises(SystemExit, match=re.escape(message)):
            build.check_release_is_clean(release)
        target = release / cleanup
        shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink(missing_ok=True)
    # 程序自带的东西（PyInstaller 的 _internal、厂商工具）里同名的东西与现网数据无关，不拦
    (release / "testsystem" / "_internal" / "certifi" / "data").mkdir(parents=True)
    (release / "testsystem" / "_internal" / "something.db").write_bytes(b"bundled")
    (release / "testsystem" / "vendor" / "flash_magic" / "data").mkdir()
    (release / "testsystem" / "vendor" / "flash_magic" / "tool.conf").write_bytes(b"tool")
    build.check_release_is_clean(release)


def test_assemble_needs_station_presets(build: ModuleType, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """工站预置配置不在仓库里：Windows 打包直接报错（「选择本机工站.bat」靠它）。"""
    fake_program(workspace, "windows-x64")
    monkeypatch.setattr(build, "STATION_CONFIG_SOURCE", workspace.parent / "no-such-line-config")
    with pytest.raises(SystemExit, match="工站预置配置"):
        build.assemble("9.9.9", "windows-x64")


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
    """随包的说明缺一份就拦下，不让缺说明的包流出去（现在只有终端的 DEPLOY.md；Hub / 云端文档不进包）。"""
    fake_program(workspace, "windows-x64")
    docs = workspace.parent / "docs"
    docs.mkdir()
    for name in BUNDLED_DOCS[:-1]:
        (docs / name).write_text("# 说明\n", encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", workspace.parent)
    with pytest.raises(SystemExit, match=f"docs/{BUNDLED_DOCS[-1]}"):
        build.assemble("9.9.9", "windows-x64")
    (docs / BUNDLED_DOCS[-1]).write_text("# 部署\n", encoding="utf-8")
    release = build.assemble("9.9.9", "windows-x64")
    assert (release / BUNDLED_DOCS[-1]).read_text(encoding="utf-8") == "# 部署\n"
    assert_release_is_terminal_only(release)


def test_size_text(build: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "big.bin"
    path.write_bytes(b"\0" * (3 * 1024 * 1024 + 512 * 1024))
    assert build.size_text(path) == "3.5 MB"


def test_verify_bundled_nc_files_and_spec_datas(build: ModuleType) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        release = Path(tmp) / "pkg"
        internal = release / "testsystem" / "_internal"
        target_nc = internal / "testsystem" / "nc"
        target_nc.mkdir(parents=True)
        expected = sorted(p.name for p in (ROOT / "src" / "data" / "nc").glob("*.nc"))
        assert len(expected) >= 1
        for name in expected:
            (target_nc / name).write_text("G21\n", encoding="utf-8")
        build.verify_bundled_nc_files(release)

        (target_nc / "led-fatigue-test-a1s.nc").unlink()
        with pytest.raises(SystemExit, match="内置 NC"):
            build.verify_bundled_nc_files(release)

    spec_text = (ROOT / "packaging" / "testsystem.spec").read_text(encoding="utf-8")
    assert '"testsystem/nc"' in spec_text and "src" in spec_text and '"data" / "nc"' in spec_text



def _fake_version_repo(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str = "0.17.2") -> Path:
    fake_root = tmp_path / "repo"
    (fake_root / "src" / "testsystem").mkdir(parents=True)
    (fake_root / "src" / "testsystem" / "version.py").write_text(f'APP_VERSION = "{version}"\n', encoding="utf-8")
    (fake_root / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8")
    (fake_root / "uv.lock").write_text(
        f'[[package]]\nname = "testsystem"\nversion = "{version}"\nsource = {{ editable = "." }}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(build, "ROOT", fake_root)
    fake_dist = tmp_path / "dist"
    fake_dist.mkdir(exist_ok=True)
    monkeypatch.setattr(build, "DIST", fake_dist)
    return fake_dist


def test_version_bump_pure_and_three_files_sync(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert build.bump_version("0.17.2", "patch") == "0.17.3"
    assert build.bump_version("0.17.2", "minor") == "0.18.0"
    assert build.bump_version("0.17.2", "major") == "1.0.0"
    with pytest.raises(ValueError):
        build.bump_version("1.2", "patch")
    with pytest.raises(ValueError):
        build.bump_version("0.17.2", "other")

    fake_dist = _fake_version_repo(build, tmp_path, monkeypatch, "0.17.2")
    monkeypatch.setattr(build, "platform_tag", lambda: "windows-x64")
    v, old = build.prepare_version_for_build("minor", in_ci=False)
    assert (old, v) == ("0.17.2", "0.18.0")
    assert build.app_version() == "0.18.0"
    assert 'version = "0.18.0"' in (fake_dist.parent / "repo" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.18.0"' in (fake_dist.parent / "repo" / "uv.lock").read_text(encoding="utf-8")


def test_version_bump_default_policy_ci_local_collision_and_no_bump(build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_dist = _fake_version_repo(build, tmp_path, monkeypatch, "0.17.2")
    monkeypatch.setattr(build, "platform_tag", lambda: "windows-x64")

    # CI 默认不升号
    v_ci, old_ci = build.prepare_version_for_build(None, in_ci=True)
    assert v_ci == "0.17.2" and old_ci is None

    # 本地默认升 patch；若 dist 已有同名 zip（哪怕版本文件被还原）自动继续往上加
    (fake_dist / "testsystem-0.17.3-windows-x64.zip").write_bytes(b"old zip")
    (fake_dist / "testsystem-0.17.4-windows-x64.zip").write_bytes(b"old zip")
    v_local, old_local = build.prepare_version_for_build(None, in_ci=False)
    assert (old_local, v_local) == ("0.17.2", "0.17.5")

    # --no-bump 不改文件
    v_nb, old_nb = build.prepare_version_for_build(None, no_bump=True, in_ci=False)
    assert v_nb == "0.17.5" and old_nb is None
    assert build.app_version() == "0.17.5"

    # 冲突参数拒绝
    with pytest.raises(SystemExit):
        build.prepare_version_for_build("minor", no_bump=True, in_ci=False)
