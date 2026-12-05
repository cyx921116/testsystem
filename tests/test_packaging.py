"""发布包构建脚本（packaging/build.py）里不依赖 PyInstaller 的部分：平台标识、构建前检查、发布包组装与压缩。

PyInstaller 那一步要装 PyInstaller、跑几分钟，不在这里测；这里用假的程序目录把「组装 + 压缩」对 Windows 和 Linux
两个平台都走一遍——Linux 包没法在 Windows 上真实构建，压缩包里的权限和换行符靠这些测试保证。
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
WINDOWS_SCRIPTS = ("启动.bat", "安装开机自启.bat", "取消开机自启.bat")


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
    """把 dist 目录指到临时目录，并放一个假的 PyInstaller 程序目录。"""
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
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

    index = static / "index.html"
    page, edited = source / "App.vue", source / "Page.vue"
    index.write_text("<html></html>", encoding="utf-8")
    page.write_text("<template>1</template>", encoding="utf-8")
    # 刚构建完时两者时间几乎相同：源码略新不算“忘了构建”
    build.check_frontend(False)

    stale = time.time() - build.STALE_TOLERANCE_SECONDS - 5 * 60
    edited.write_text("<template>2</template>", encoding="utf-8")
    os.utime(index, (stale, stale))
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
    assert (release / "DEPLOY.md").is_file()
    assert (release / "testsystem" / "testsystem").is_file()
    assert not list(release.glob("*.bat")), "Linux 包里不该有 Windows 脚本"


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
    assert not any((release / name).exists() for name in LINUX_SCRIPTS), "Windows 包里不该有 Linux 脚本"

    target = build.archive(release, "windows-x64")
    assert target.name == "testsystem-9.9.9-windows-x64.zip"
    with zipfile.ZipFile(target) as bundle:
        names = bundle.namelist()
    assert "testsystem-9.9.9-windows-x64/启动.bat" in names
    assert "testsystem-9.9.9-windows-x64/testsystem/testsystem.exe" in names
    assert all(name.startswith("testsystem-9.9.9-windows-x64/") for name in names)


def test_assemble_needs_pyinstaller_output_and_deploy_doc(build: ModuleType, workspace: Path) -> None:
    with pytest.raises(SystemExit, match="找不到"):
        build.assemble("9.9.9", "windows-x64")
    fake_program(workspace, "windows-x64")
    (workspace / "testsystem" / "testsystem.exe").unlink()
    with pytest.raises(SystemExit, match="PyInstaller 没有产出"):
        build.assemble("9.9.9", "windows-x64")


def test_size_text(build: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "big.bin"
    path.write_bytes(b"\0" * (3 * 1024 * 1024 + 512 * 1024))
    assert build.size_text(path) == "3.5 MB"
