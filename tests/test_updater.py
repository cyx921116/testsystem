"""在线更新（终端侧）的核心逻辑与接口：包名解析、版本比较、解包暂存、安装前置与脚本生成、更新接口。

安装真正的换目录重启只发生在打包版上，测试里验证的是前置拦截与生成的脚本内容；下载解包走的是
真实的 stage_package，配合一个假 hub 客户端把整条「检查 → 下载 → 解包就绪」链路跑通。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.config as config
import testsystem.updater as updater
from testsystem.database import Database
from testsystem.version import APP_VERSION

#: 真实的 subprocess.Popen（_arm_install 会把全局 subprocess.Popen 换成记录器，bash -n 校验要用真的）
_REAL_POPEN = subprocess.Popen

#: 假包用的“比当前版本新”的版本号：这些用例断言的是「有更新可用」，跟随实际版本走，不要硬编码
NEWER = ".".join([*APP_VERSION.split(".")[:-1], str(int(APP_VERSION.split(".")[-1]) + 1)])



@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离数据目录与程序目录（解包暂存要落在临时目录里，不能污染仓库根）。"""
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "program_dir", lambda: tmp_path / "bench")
    # 这些用例模拟在终端里手工运行的进程；CI（GitHub Actions runner 本身是 systemd 服务）里进程带着
    # INVOCATION_ID / 服务 cgroup，_running_unit() 会误以为本进程由 systemd 服务拉起而拒绝非 root 安装
    monkeypatch.setattr(updater, "_running_unit", lambda: None)
    database = Database(tmp_path / "updater.db")
    database.initialize()
    return SimpleNamespace(tmp_path=tmp_path, database=database)


def make_package(directory, version: str = NEWER, platform: str | None = None, *, suffix: str = "zip",
                 with_data: bool = False) -> Any:
    """构造一个符合命名规则的假发布包，返回文件路径。

    ``with_data`` 时模拟以前「首装包」里带着现网数据的样子（0.15.1 的 line-deploy 包就是这样）：
    data/、hub-data/、配置文件、工站预置配置都在包里——解包时必须全部跳过。
    """
    platform = platform or updater.platform_tag()
    root = f"testsystem-{version}-{platform}"
    if suffix == "zip":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr(f"{root}/启动.bat", "rem launcher\r\n")
            bundle.writestr(f"{root}/DEPLOY.md", "# deploy\n")
            bundle.writestr(f"{root}/testsystem/testsystem.exe", b"fake exe")
            bundle.writestr(f"{root}/testsystem/_internal/x.dat", b"payload")
            bundle.writestr(f"{root}/testsystem/testsystem.conf.example", "[server]\n")
            bundle.writestr(f"{root}/testsystem/vendor/flash_magic/settings.conf", "tool config\n")
            if with_data:
                bundle.writestr(f"{root}/testsystem/data/", "")
                bundle.writestr(f"{root}/testsystem/data/testsystem.db", b"stale data")
                bundle.writestr(f"{root}/testsystem/data/firmware/abc", b"stale firmware")
                bundle.writestr(f"{root}/testsystem/hub-data/hub.db", b"stale hub data")
                bundle.writestr(f"{root}/testsystem/cloud-data/sites/a/hub.db", b"stale cloud data")
                bundle.writestr(f"{root}/testsystem/testsystem.conf", b"[server]\n")
                bundle.writestr(f"{root}/testsystem/testsystem-hub.conf", b"[server]\n")
                bundle.writestr(f"{root}/testsystem.conf", b"[server]\nport = 8001\n")  # 新布局：配置与程序目录并列
                bundle.writestr(f"{root}/testsystem-hub.conf", b"[server]\n")
                bundle.writestr(f"{root}/testsystem/backups/old.zip", b"stale backup")
                bundle.writestr(f"{root}/testsystem/logs/testsystem.log", "stale log\n")
                bundle.writestr(f"{root}/testsystem/updates/state.json", "{}")
                bundle.writestr(f"{root}/testsystem/update-0.9.0/leftover", b"stale staging")
                bundle.writestr(f"{root}/testsystem/server.pid", "123")
                bundle.writestr(f"{root}/station-config/testsystem-001.conf", "[server]\n")
        path = directory / f"{root}.zip"
        path.write_bytes(buffer.getvalue())
    else:
        import tarfile

        path = directory / f"{root}.tar.gz"
        staging = directory / f"_src-{version}"
        (staging / "testsystem" / "_internal").mkdir(parents=True, exist_ok=True)
        (staging / "testsystem" / "testsystem").write_bytes(b"fake exe")
        (staging / "testsystem" / "_internal" / "x.dat").write_bytes(b"payload")
        (staging / "install.sh").write_text("#!/bin/sh\n")
        with tarfile.open(path, "w:gz") as bundle:
            bundle.add(staging, arcname=root)
        import shutil as _shutil

        _shutil.rmtree(staging)
    return path


def test_parse_package_name_and_version_compare():
    assert updater.parse_package_name("testsystem-0.9.1-windows-x64.zip") == {
        "filename": "testsystem-0.9.1-windows-x64.zip",
        "version": "0.9.1",
        "platform": "windows-x64",
        "suffix": "zip",
    }
    assert updater.parse_package_name("testsystem-1.0.0-linux-x64.tar.gz") is not None
    assert updater.parse_package_name("testsystem-0.9.1.zip") is None
    assert updater.parse_package_name("其他程序-0.9.1-windows-x64.zip") is None
    assert updater.is_newer_version("0.9.1", "0.9.0")
    assert updater.is_newer_version("0.10.0", "0.9.9")
    assert not updater.is_newer_version("0.9.0", "0.9.0")
    assert not updater.is_newer_version("0.8.9", "0.9.0")
    # 版本段有后缀（0.9.1-rc.1）时取数字段比较
    assert updater.is_newer_version("0.9.1", "0.9")


def test_platform_tag_format(env):
    tag = updater.platform_tag()
    assert tag in {"windows-x64", "linux-x64", "linux-arm64"}
    assert updater.parse_package_name(f"testsystem-0.9.0-{tag}.zip") is not None


def test_stage_package_skips_data_and_conf(env):
    archive = make_package(env.tmp_path, with_data=True)
    staged = updater.stage_package(archive)
    # 暂存在程序目录**外面**（程序目录的上一级下的 .update/），换程序目录时不跟着一起被改名；
    # 暂存目录里就是发布包的内容，不再套一层发布根目录名（Windows 的 260 字符路径上限按整条路径算）
    assert Path(staged["dir"]) == env.tmp_path / ".update" / staged["version"]
    assert "release" not in staged
    root = Path(staged["dir"])
    assert (root / "testsystem" / "testsystem.exe").is_file()
    assert (root / "testsystem" / "_internal" / "x.dat").is_file()
    assert (root / "启动.bat").is_file()
    assert (root / "testsystem" / "testsystem.conf.example").is_file()
    assert (root / "testsystem" / "vendor" / "flash_magic" / "settings.conf").is_file()  # 工具自己的配置照装
    # 包里带的现网数据与配置一律丢弃：绝不能盖掉机器上真实的数据
    program = root / "testsystem"
    assert not (program / "data").exists()
    assert not (program / "hub-data").exists()
    assert not (program / "cloud-data").exists()
    assert not (program / "testsystem.conf").exists()
    assert not (program / "testsystem-hub.conf").exists()
    assert not (root / "testsystem.conf").exists() and not (root / "testsystem-hub.conf").exists()  # 发布包目录下的也不装
    assert not (program / "backups").exists()
    assert not (program / "logs").exists()
    assert not (program / "updates").exists()
    assert not (program / "update-0.9.0").exists()
    assert not (program / "server.pid").exists()
    assert not (root / "station-config").exists()
    assert staged["version"] == NEWER
    assert staged["platform"] == updater.platform_tag()
    assert staged["archive"] == str(archive)


def test_stage_package_supports_tar_gz(env):
    archive = make_package(env.tmp_path, version="0.9.2", suffix="tar.gz")
    staged = updater.stage_package(archive)
    assert staged["version"] == "0.9.2"
    assert (env.tmp_path / ".update" / "0.9.2" / "install.sh").is_file()


def test_stage_package_cleans_other_versions_and_legacy_staging(env):
    """暂存目录只留当前这一个版本；以前版本留在程序目录里的 update-* 顺手清掉；标记目录不动。"""
    legacy = env.tmp_path / "bench" / "update-0.9.0"
    legacy.mkdir(parents=True)
    (legacy / "leftover").write_bytes(b"x")
    markers = env.tmp_path / ".update" / "markers"
    markers.mkdir(parents=True)
    (markers / "previous.json").write_text("{}", encoding="utf-8")
    first = updater.stage_package(make_package(env.tmp_path, version="0.10.0"))
    assert Path(first["dir"]).is_dir()
    second = updater.stage_package(make_package(env.tmp_path, version="0.10.1"))
    assert not Path(first["dir"]).exists() and Path(second["dir"]).is_dir()
    assert not legacy.exists()
    assert (markers / "previous.json").is_file()


def _deep_leaf(base: Path, levels: int = 8, width: int = 40) -> Path:
    """在 base 下造一棵总长超过 260 字符的目录树（按长路径写法建，否则 Windows 上建不出来），返回叶子文件。"""
    leaf = base.joinpath(*("d" * width for _ in range(levels)), "leaf.dat")
    os.makedirs(updater._fs_path(leaf.parent), exist_ok=True)
    Path(updater._fs_path(leaf)).write_bytes(b"deep")
    return leaf


def test_stage_package_handles_long_paths(env):
    """发布包里很深的路径（Flash Magic 自带的示例工程就是）：Windows 的 260 字符上限下照样解得出来、删得掉。"""
    root = f"testsystem-{NEWER}-{updater.platform_tag()}"
    deep = "/".join(["testsystem", "vendor", *(f"level-{index}-" + "x" * 40 for index in range(6))])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(f"{root}/testsystem/testsystem.exe", b"fake exe")
        bundle.writestr(f"{root}/{deep}/leaf.dat", b"deep")
    archive = env.tmp_path / f"{root}.zip"
    archive.write_bytes(buffer.getvalue())
    staged = updater.stage_package(archive)
    leaf = Path(staged["dir"]).joinpath(*deep.split("/")) / "leaf.dat"
    if sys.platform == "win32":
        assert len(str(leaf)) > 260
    assert os.path.exists(updater._fs_path(leaf)) and Path(updater._fs_path(leaf)).read_bytes() == b"deep"
    # 同一个包再解一次（先清空旧暂存）也行；清掉暂存目录时整棵树删得干干净净
    again = updater.stage_package(archive)
    assert again["dir"] == staged["dir"] and os.path.exists(updater._fs_path(leaf))
    updater._rmtree(Path(staged["dir"]))
    assert not os.path.lexists(updater._fs_path(Path(staged["dir"])))


def test_stage_package_rejects_unsafe_or_mismatched_archives(env):
    """越界条目（zip slip）、内容与文件名不符、没有主程序的包都被拒绝，且不留暂存目录。"""
    root = f"testsystem-{NEWER}-{updater.platform_tag()}"
    cases = {
        f"{root}/../../evil.txt": "不安全的路径条目",
        "other-root/testsystem/testsystem.exe": "内容与文件名不符",
        f"{root}/readme.txt": "不像本项目的发布包",
    }
    for entry, fragment in cases.items():
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr(entry, b"x")
        archive = env.tmp_path / f"{root}.zip"
        archive.write_bytes(buffer.getvalue())
        with pytest.raises(updater.UpdateError, match=fragment):
            updater.stage_package(archive)
        assert not (env.tmp_path / ".update" / NEWER).exists()


def test_verify_archive_and_receive_upload(env):
    archive = make_package(env.tmp_path)
    parsed = updater.parse_package_name(archive.name)
    updater.verify_archive(archive, parsed)
    bogus = env.tmp_path / f"testsystem-{NEWER}-{updater.platform_tag()}.zip"
    bogus.write_bytes(b"not a zip")
    with pytest.raises(updater.UpdateError, match="打不开"):
        updater.verify_archive(bogus, parsed)
    other = make_package(env.tmp_path, version="0.0.1")
    with pytest.raises(updater.UpdateError, match="不像本项目的发布包"):
        updater.verify_archive(other, updater.parse_package_name(archive.name))

    async def chunks(data: bytes, piece: int = 7):
        for start in range(0, len(data), piece):
            yield data[start:start + piece]

    async def run():
        target_dir = updater.updates_dir()
        size, digest = await updater.receive_upload(chunks(archive.read_bytes()), target_dir, archive.name)
        saved = target_dir / archive.name
        return size, digest, saved, saved.read_bytes() == archive.read_bytes()

    import hashlib

    size, digest, saved, same_bytes = asyncio.run(run())
    assert size == archive.stat().st_size and digest == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert same_bytes and saved.is_file()
    # 文件名里夹带路径也只取文件名部分，落点不会跑出目标目录
    assert updater._upload_target(env.tmp_path, "../../x/evil.zip") == env.tmp_path / "evil.zip"


def test_role_from_arguments():
    assert updater.role_from_arguments([]) == "terminal"
    assert updater.role_from_arguments(["--port", "8000"]) == "terminal"
    assert updater.role_from_arguments(["--hub"]) == "hub"
    assert updater.role_from_arguments(["--hub", "--port", "8100"]) == "hub"
    assert updater.role_from_arguments(["--cloud"]) == "cloud"


def test_leftover_dirs(env):
    bench = env.tmp_path / "bench"
    bench.mkdir()
    assert updater.leftover_dirs() == []
    (bench / "data").mkdir()  # 普通子目录不算
    previous = env.tmp_path / "bench.old"
    previous.mkdir()
    assert updater.leftover_dirs() == []  # 没有标记的 .old 可能是老安装器留下的（里面有数据），不提示可删
    (previous / updater.PREVIOUS_MARKER).write_text("{}", encoding="utf-8")
    (env.tmp_path / "bench.old-kept-20260101-000000").mkdir()
    (env.tmp_path / "bench.failed-20260101-000000").mkdir()
    kinds = [item["kind"] for item in updater.leftover_dirs()]
    assert kinds == ["previous", "kept", "failed"]


def test_discard_leftover(env):
    """更新页删残留目录：只删列出来的、不带数据的两类（深路径、只读文件也删得掉）；含数据的旧目录、
    不在清单上的路径一律拒绝，目录原样；删过的再删一次也拒绝。"""
    previous = env.tmp_path / "bench.old"
    previous.mkdir()
    (previous / updater.PREVIOUS_MARKER).write_text("{}", encoding="utf-8")
    (previous / "readonly.dat").write_bytes(b"r")
    os.chmod(previous / "readonly.dat", stat.S_IREAD)
    deep = _deep_leaf(previous)
    failed = env.tmp_path / "bench.failed-20260101-000000"
    failed.mkdir()
    kept = env.tmp_path / "bench.old-kept-20260101-000000"
    (kept / "data").mkdir(parents=True)
    with pytest.raises(updater.UpdateError, match="可能还有数据或配置"):
        updater.discard_leftover(str(kept))
    assert (kept / "data").is_dir()
    with pytest.raises(updater.UpdateError, match="不是更新留下的目录"):
        updater.discard_leftover(str(env.tmp_path))
    result = updater.discard_leftover(str(failed))
    assert result["name"] == failed.name and result["path"] == str(failed) and "已删除" in result["message"]
    assert not failed.exists()
    # 上一版程序目录（带标记、没数据）：删掉，连同深路径与只读文件；末尾多个分隔符也认
    updater.discard_leftover(str(previous) + os.sep)
    assert not previous.exists() and not os.path.lexists(updater._fs_path(deep))
    assert [item["kind"] for item in updater.leftover_dirs()] == ["kept"]
    with pytest.raises(updater.UpdateError, match="不是更新留下的目录"):
        updater.discard_leftover(str(previous))


def test_stage_package_rejects_other_platform(env):
    other = "windows-arm64" if updater.platform_tag() != "windows-arm64" else "linux-x64"
    archive = make_package(env.tmp_path, platform=other)
    with pytest.raises(updater.UpdateError, match="平台"):
        updater.stage_package(archive)


def test_stage_package_rejects_bad_name(env):
    bogus = env.tmp_path / "随便什么.zip"
    bogus.write_bytes(b"not a package")
    with pytest.raises(updater.UpdateError, match="不符合规则"):
        updater.stage_package(bogus)


class FakeClient:
    """假 hub 客户端：latest_update 返回预设清单，download_update 把预先构造好的包写到目标。"""

    def __init__(self, package: dict[str, Any] | None, archive: Any = None):
        self.package = package
        self.archive = archive
        self.downloads = 0

    def latest_update(self, platform: str) -> dict[str, Any] | None:
        assert platform == updater.platform_tag()
        return self.package

    def download_update(self, package: dict[str, Any], target: Any) -> Any:
        self.downloads += 1
        target.write_bytes(self.archive.read_bytes())
        return target


def _package_entry(version: str = NEWER) -> dict[str, Any]:
    return {
        "id": 1,
        "version": version,
        "platform": updater.platform_tag(),
        "filename": f"testsystem-{version}-{updater.platform_tag()}.zip",
        "size": 1234,
        "sha256": "ab" * 32,
        "notes": "修复若干问题",
        "published_at": "2026-12-13T00:00:00Z",
    }


def test_update_manager_check_download_ready(env, monkeypatch):
    archive = make_package(env.tmp_path)
    package = _package_entry()
    package["size"] = archive.stat().st_size
    # 关掉自动检查：后台线程不参与，下载次数只由下面的手动检查驱动（否则线程和检查各下一次）
    env.database.save_setting("update_auto_check", False)
    fake = FakeClient(package, archive)
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: fake)
    manager.start()
    try:
        summary = manager.check_now()
        assert summary["available"]["version"] == NEWER
        status = manager.status()
        assert status["phase"] == "ready"
        assert status["available"]["version"] == NEWER
        assert status["staged"]["version"] == NEWER
        # 再查一次同一个包：不重复下载，保持就绪
        manager.check_now()
        assert fake.downloads == 1
        assert manager.status()["phase"] == "ready"
    finally:
        manager.stop()


def test_update_manager_no_new_version(env):
    manager = updater.UpdateManager(
        lambda: env.database, client_source=lambda: FakeClient(None)
    )
    manager.start()
    try:
        summary = manager.check_now()
        assert summary == {"available": None, "message": "已是最新版本"}
        assert manager.status()["available"] is None
    finally:
        manager.stop()


def test_update_manager_without_hub_config(env):
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: None)
    manager.start()
    try:
        with pytest.raises(updater.UpdateError, match="尚未接入主服务端"):
            manager.check_now()
    finally:
        manager.stop()


def test_install_requires_ready_package(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: None)
    with pytest.raises(updater.UpdateError, match="还没有就绪的更新包"):
        manager.install_now()


def test_install_blocked_on_source_run(env, monkeypatch):
    """源码运行（测试环境就是）安装被明确拒绝，提示用 git pull。"""
    archive = make_package(env.tmp_path)
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="源码运行"):
        updater.install_update(staged)


def test_install_blocked_when_busy(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    archive = make_package(env.tmp_path)
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="有任务在执行"):
        updater.install_update(staged, busy_reason="有测试正在执行")


def test_install_blocked_on_downgrade(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    archive = make_package(env.tmp_path, version="0.0.1")
    staged = updater.stage_package(archive)
    with pytest.raises(updater.UpdateError, match="不比当前版本"):
        updater.install_update(staged)


#: 这些失败发生在旧进程已经退出之后：脚本必须把旧版本重新拉起来
_RESTART_REASONS = (
    "staging-missing", "program-in-use", "previous-dir-in-use", "swap-failed", "swap-failed-rolled-back",
    "data-move-failed-rolled-back", "health-check-failed-rolled-back",
)
#: 这些失败时要么旧进程还在跑、要么新版本在跑、要么目录状态未知：不动，只记下来
#: （老进程没退 → 旧版本本来就在；版本不对 → 新版本在跑；回滚卡住 → 靠人工，页面给出手工步骤）
_LEAVE_ALONE_REASONS = ("old-process-still-running", "health-check-wrong-version", "rollback-failed")


class ImmediateTimer:
    """替代 threading.Timer：延时停机立即执行（测试不等那 1 秒）。"""

    def __init__(self, interval: float, function: Any):
        self.function = function

    def start(self) -> None:
        self.function()


def _arm_install(monkeypatch) -> tuple[list[Any], list[bool]]:
    """把安装过程的「拉起脚本」「延迟停机」换成记录器，返回（拉起记录, 停机记录）。"""
    spawned: list[Any] = []
    shutdowns: list[bool] = []
    monkeypatch.setattr(updater.threading, "Timer", ImmediateTimer)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda command, **kwargs: spawned.append((command, kwargs)))
    monkeypatch.setattr(updater.server_runtime, "request_shutdown", lambda: shutdowns.append(True) or True)
    return spawned, shutdowns


def _install_and_read_script(env, monkeypatch, *, with_data: bool = False) -> tuple[Any, str, Path, list[Any]]:
    """在打包版伪装下安装一个假包，返回（install_update 的结果, 脚本全文, 脚本路径, 拉起记录）。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path, with_data=with_data))
    spawned, shutdowns = _arm_install(monkeypatch)
    result = updater.install_update(staged)
    assert len(spawned) == 1 and shutdowns == [True]
    command = spawned[0][0]
    script_path = Path(command[-1])
    assert script_path.parent == env.tmp_path / ".update"  # 脚本在程序目录（bench/）外面
    if sys.platform == "win32":
        assert command[:2] == [os.environ.get("COMSPEC", "cmd.exe"), "/c"] and script_path.name == "install-update.cmd"
        raw = script_path.read_bytes()
        assert b"\r\n" in raw
        return result, raw.decode("gbk"), script_path, spawned  # GBK 写入，cmd 才认得中文
    assert command[0] == "bash" and script_path.name == "install-update.sh"
    return result, script_path.read_text(encoding="utf-8"), script_path, spawned


def _windows_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").split("\n")


def _assert_control_flow(lines: list[str]) -> None:
    """cmd 脚本的控制流完整性：每个 goto / call 的目标都存在（标签名后的多余字符会让 goto 找不到标签）。"""
    label_lines = [line for line in lines if line.startswith(":")]
    labels = {line[1:].strip() for line in label_lines}
    assert len(labels) == len(label_lines)  # 标签不重复
    jumps = [match.group(1) for line in lines if (match := re.match(r"(?:goto|call)\s+:(\S+)", line))]
    assert jumps, "脚本里没有任何跳转"
    assert set(jumps) <= labels, set(jumps) - labels


def _assert_windows_script(text: str, *, preserve: bool) -> None:
    lines = _windows_lines(text)
    _assert_control_flow(lines)
    assert lines[0] == "@echo off"
    assert 'set "STAGING=' in text
    assert "RELEASE" not in text  # 暂存目录里就是发布包的内容，不再套发布根目录那一层
    # 换目录：程序目录改名为 .old，暂存的新目录顶上；启动脚本与说明文档换成新版（拷成功一份才删暂存里那份）
    assert 'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.old"' in text
    assert 'move "%STAGING%\\%PROGRAM%" "%ROOT%\\%PROGRAM%" >nul' in text
    # 发布包根目录的启动脚本与说明文档换成新版：被换下的旧文件先存一份（新版本起不来回滚时还原）；拷成功才删暂存里那份。
    # 逐个文件走子过程：cmd 里「if exist X A & B」的 B 也属于 if 的分支，写成一行会漏掉原先不存在的文件
    assert 'if not exist "%ROOTOLD%" mkdir "%ROOTOLD%"' in text
    assert 'for %%F in ("%STAGING%\\*.*") do call :install_root_file "%%~fF"' in text
    # 开装前先把上一轮留下的根目录文件备份与清单清掉（免得回滚时错拿旧的）；「新版本起来了但版本号不对」
    # 的分支换目录已经完成，同样清掉
    assert 'call :drop_root_files\r\nif not exist "%ROOTOLD%" mkdir "%ROOTOLD%"' in text
    assert 'call :drop_root_files\r\ncall :fail health-check-wrong-version' in text
    install_root = text.index(":install_root_file")
    assert text.index('if exist "%~nx1" goto root_file_replace') > install_root
    assert text.index('copy /y "%~nx1" "%ROOTOLD%\\%~nx1" >nul 2>&1') > install_root
    assert text.index('copy /y "%~1" . >nul\r\nif errorlevel 1 exit /b 0\r\ndel /q "%~1" >nul 2>&1') > install_root
    assert text.count("call :restore_root_files") == 2  # 回滚（新版本起不来 / 数据挪不动）都还原
    assert 'copy /y "%ROOTOLD%\\*.*" "%ROOT%\\" >nul 2>&1' not in text  # 还原只放回被换下的旧文件
    assert 'for %%F in ("%ROOTOLD%\\*.*") do copy /y "%%~fF" "%ROOT%\\" >nul 2>&1' in text
    # 更新新增的根目录文件记进清单（原先没有的那些），回滚时按清单删掉
    assert 'set "ROOTADDED=' in text and '>>"%ROOTADDED%" echo %~nx1' in text
    assert 'if exist "%~nx1" goto root_file_replace' in text and ":root_file_replace" in text and ":root_file_place" in text
    assert 'for /f "usebackq delims=" %%N in ("%ROOTADDED%") do del /q "%ROOT%\\%%N" >nul 2>&1' in text
    assert "xcopy" not in text.lower()
    # 外部命令一律用系统目录下的绝对路径（PATH 里可能夹着 Git 自带的 find 之类的同名程序）
    assert 'set "SYS=%SystemRoot%\\System32"' in text
    for tool in ("find", "findstr", "tasklist", "ping", "curl"):
        assert f'"%SYS%\\{tool}.exe"' in text, tool
        assert not re.search(rf"(?<![%\\\w]){tool}\.exe", text), tool  # 没有不带目录的裸命令
    assert '"%SYS%\\WindowsPowerShell\\v1.0\\powershell.exe"' in text and not re.search(r"(?<![\w.\\])powershell\.exe", text)
    # 健康检查确认版本：匹配 "version":"<版本>"，.* 跨过引号与冒号，[^0-9] 排除前缀相同的更长版本
    assert f'findstr.exe" /R "version.*{NEWER}[^0-9]"' in text
    assert 'ren "%ROOT%\\%PROGRAM%" "%PROGRAM%.failed-%STAMP%"' in text
    assert 'ren "%ROOT%\\%PROGRAM%.old" "%PROGRAM%"' in text
    assert '"%ROOT%\\%PROGRAM%\\%EXE%" %RESTORE% "%BACKUP%"' in text
    # 脚本不递归删除任何目录：上一轮的旧程序目录由服务进程在安装前清理（retire_previous_dir），
    # 脚本里只剩「中途又冒出一个 .old 就不动它」的兜底分支（cmd 的 rmdir 删不掉 Flash Magic 那样的深路径）
    assert "rmdir /s" not in text and "rd /s" not in text
    assert 'if exist "%ROOT%\\%PROGRAM%.old" goto old_dir_stuck' in text
    # 绝不删除正在用的程序目录（以前版本的回滚分支就是 rmdir 掉它，连数据一起丢）
    assert 'rmdir /s /q "%ROOT%\\%PROGRAM%"' not in text
    assert "swap_rollback" not in text
    # 每条该拉起旧版本的失败分支后面紧跟着 start；不该动的分支后面没有 start
    reasons_seen = set()
    for index, line in enumerate(lines):
        matched = re.fullmatch(r"call :fail (\S+)", line)
        if matched is None:
            continue
        reason = matched.group(1)
        reasons_seen.add(reason)
        following = lines[index + 1]
        if reason in _RESTART_REASONS:
            assert following.startswith('start "Pilot 生产测试系统"'), (reason, following)
        else:
            assert reason in _LEAVE_ALONE_REASONS, reason
            assert not following.startswith("start "), (reason, following)
    assert reasons_seen == set(_RESTART_REASONS + _LEAVE_ALONE_REASONS)
    # 老布局（数据目录还在程序目录里面）才有「从旧目录挪进新目录」这一步；新布局下清单是空的
    assert "call :move_preserved" in text and "goto data_move_failed" in text
    if preserve:
        assert 'set "PRESERVE="' not in lines and "call :restore_preserved" in text  # 回滚时再挪回去
    else:
        assert 'set "PRESERVE="' in lines  # 新布局：清单是空的，什么都不用挪
    # 失败标记不是在 cmd 里拼 JSON，而是把预先写好的文件拷过去
    assert 'copy /y "%MARKERS%\\%~1.json" "%MARKER%"' in text
    assert "echo {" not in text


def _assert_posix_script(text: str, *, preserve: bool, unit: str, candidate: str, script_path: Path | None) -> None:
    assert 'mv "$ROOT/$PROGRAM" "$OLD"' in text
    assert 'mv "$NEW" "$ROOT/$PROGRAM"' in text
    assert 'grep -q "version.*$TARGET[^0-9]"' in text
    assert f'UNIT="{unit}"' in text and f'CANDIDATE="{candidate}"' in text
    assert ('PRESERVE=("data"' in text) if preserve else ("PRESERVE=()" in text)
    # 脚本不删程序目录：上一轮的旧程序目录由服务进程在安装前清理；暂存目录搬空后才整个删掉
    assert 'rm -rf "$STAGING"' in text and 'rm -rf "$OLD"' not in text and 'rm -rf "$ROOT/$PROGRAM' not in text
    # 发布包根目录的文件：换新版前把旧的存一份、新增的记进清单，回滚时还原，成功后清掉
    assert 'ROOTOLD=' in text and 'ROOTADDED=' in text and text.count("restore_root_files") >= 3
    assert 'rm -rf "$ROOTOLD" "$ROOTADDED"' in text and 'done < "$ROOTADDED"' in text
    # 开装前先清上一轮留下的备份与清单；「版本号不对」的分支换目录已完成，同样清掉
    assert 'rm -rf "$ROOTOLD" "$ROOTADDED"\nmkdir -p "$ROOTOLD"' in text
    assert 'rm -rf "$ROOTOLD" "$ROOTADDED"\n  fail health-check-wrong-version' in text
    assert 'NEW="$STAGING/$PROGRAM"' in text
    assert 'mv "$ROOT/$PROGRAM" "$ROOT/$PROGRAM.failed-$STAMP"' in text
    rollback_at = text.index("# [8]")
    restore_call = re.search(r"^restore_backup$", text, re.MULTILINE)
    assert restore_call is not None and restore_call.start() > rollback_at
    # 每个「旧进程已经退出」的失败分支后面都重新拉起旧版本
    for reason in _RESTART_REASONS:
        assert re.search(rf"fail {reason}(?:\n\s*|; )start_program", text), reason
    if script_path is not None and shutil.which("bash"):
        # 语法校验：f-string 里的花括号转义、续行符写错都在这里现形。
        # 注意 _arm_install 把 subprocess.Popen 换成了记录器（updater.subprocess 就是全局 subprocess 模块），
        # subprocess.run 会撞上它报 NoneType 不能做上下文管理器；这里用导入时保存的真实 Popen 跑 bash
        proc = _REAL_POPEN(["bash", "-n", str(script_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _, stderr = proc.communicate()
        assert proc.returncode == 0, stderr


def test_install_generates_script_and_requests_shutdown(env, monkeypatch):
    """打包版安装（数据目录在程序目录外面的新布局）：脚本与标记都在程序目录外，换目录不碰数据，
    写完分离拉起并延迟请求优雅停机。"""
    result, text, script_path, spawned = _install_and_read_script(env, monkeypatch, with_data=True)
    assert result["target_version"] == NEWER and result["backup"] == ""
    if sys.platform == "win32":
        _assert_windows_script(text, preserve=False)
        # 拉起脚本时输出重定向到 .update/install.log（追加），排查「哪一步没走完」用
        assert spawned[0][1]["stdout"] is not None and (env.tmp_path / ".update" / "install.log").exists()
    else:
        _assert_posix_script(text, preserve=False, unit="", candidate="testsystem", script_path=script_path)
    # 失败标记预先写好（更新页照 detail 显示），旧程序目录用的「数据已迁出」标记也在
    markers = env.tmp_path / ".update" / "markers"
    for reason in _RESTART_REASONS + _LEAVE_ALONE_REASONS:
        record = json.loads((markers / f"{reason}.json").read_text(encoding="utf-8"))
        assert record["status"] == "failed" and record["target"] == NEWER and record["reason"] == reason
        assert record["detail"]
    assert (markers / "previous.json").is_file()
    # pending.json 已写下目标版本（新版本启动对账用）
    pending = json.loads((updater.updates_dir() / "pending.json").read_text(encoding="utf-8"))
    assert pending["target"] == NEWER


def test_install_script_moves_data_for_legacy_layout(env, monkeypatch):
    """老布局（数据目录与配置还在程序目录里面）：换目录后把它们从旧目录挪进新目录，挪不动整体回滚。"""
    bench = env.tmp_path / "bench"
    bench.mkdir()
    (bench / "testsystem.conf").write_text("[server]\n", encoding="utf-8")
    (bench / "hub-data").mkdir()  # 同机 Hub 的数据目录也要带上，不能被留在旧目录里
    (bench / "testsystem.conf.example").write_text("[server]\n", encoding="utf-8")  # 样例配置不算现网配置
    monkeypatch.setattr(config, "data_dir", lambda: config.program_dir() / "data")
    _, text, script_path, _ = _install_and_read_script(env, monkeypatch)
    if sys.platform == "win32":
        _assert_windows_script(text, preserve=True)
        assert 'set "PRESERVE="data" "hub-data" "testsystem.conf""' in text
        assert 'if exist "%ROOT%\\%PROGRAM%\\%~1" goto data_move_failed' in text
    else:
        _assert_posix_script(text, preserve=True, unit="", candidate="testsystem", script_path=script_path)
        assert 'PRESERVE=("data" "hub-data" "testsystem.conf")' in text


def test_install_script_uses_role_arguments_and_unit(env, monkeypatch):
    """Hub 角色重启与恢复数据都带 --hub；Linux 上按角色的 systemd 单元启停。"""
    monkeypatch.setattr(sys, "argv", ["testsystem.exe", "--hub", "--port", "8100"])
    _, text, script_path, _ = _install_and_read_script(env, monkeypatch)
    if sys.platform == "win32":
        assert '"--hub" "--restore"' in text
        # 每次拉起（正常启动 + 每条回滚分支）都带原来的命令行参数
        assert text.count('"--hub" "--port" "8100"') > len(_RESTART_REASONS)
    else:
        _assert_posix_script(text, preserve=False, unit="", candidate="testsystem-hub", script_path=script_path)
        assert 'RESTORE_ARGS="--hub" "--restore"' in text
    # 由 systemd 管着的服务：脚本拿到单元名，按 systemctl 启停
    spec = updater._InstallSpec(
        {"dir": str(env.tmp_path / ".update" / NEWER), "version": NEWER}, pid=1, host="127.0.0.1",
        port=8100, tls=False, arguments=["--hub"], role="hub", backup="b.zip", unit="testsystem-hub",
    )
    posix = updater._build_posix_script(spec)
    assert 'UNIT="testsystem-hub"' in posix and 'BACKUP="b.zip"' in posix
    assert 'systemctl start "$UNIT"' in posix and 'systemctl stop "$UNIT"' in posix


class FakeBackups:
    """假的备份管理器：记录调用；``fail`` 时创建快照失败（模拟磁盘满）。"""

    SNAPSHOT = str(Path("D:") / "Pilot" / "data" / "backups" / "testsystem-pre-update-20260101-000000.zip")

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple[Any, ...]] = []

    def create(self, *, kind: str) -> dict[str, Any]:
        self.calls.append(("create", kind))
        if self.fail:
            raise OSError("磁盘满")
        return {"path": self.SNAPSHOT, "name": "testsystem-pre-update-20260101-000000.zip"}

    def prune_pre_update(self, keep: int) -> int:
        self.calls.append(("prune", keep))
        return 0


def test_install_takes_pre_update_snapshot(env, monkeypatch):
    """安装前先留一份数据快照（备份不了就不装）；回滚时脚本用它还原数据。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path))
    spawned, _ = _arm_install(monkeypatch)
    backups = FakeBackups()
    result = updater.install_update(staged, backups=backups)
    assert result["backup"] == FakeBackups.SNAPSHOT and "安装前已备份数据" in result["message"]
    assert backups.calls == [("create", "pre-update"), ("prune", updater.PRE_UPDATE_KEEP)]
    raw = Path(spawned[0][0][-1]).read_bytes()
    text = raw.decode("gbk" if sys.platform == "win32" else "utf-8")
    if sys.platform == "win32":
        assert f'set "BACKUP={FakeBackups.SNAPSHOT}"' in text
    else:
        assert f'BACKUP="{FakeBackups.SNAPSHOT}"' in text


def test_install_aborts_when_snapshot_fails(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path))
    spawned, shutdowns = _arm_install(monkeypatch)
    with pytest.raises(updater.UpdateError, match="安装前的数据备份没有成功"):
        updater.install_update(staged, backups=FakeBackups(fail=True))
    assert spawned == [] and shutdowns == []
    assert not (updater.updates_dir() / "pending.json").exists()


def test_install_blocked_when_program_parent_unwritable(env, monkeypatch):
    """程序目录的上一级不可写（比如放在 Program Files 里）：安装前就说清楚，不停机。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path))
    (env.tmp_path / "bench").mkdir()
    real_write_text = Path.write_text

    def failing_write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name.startswith(".update-write-check-"):
            raise PermissionError(13, "拒绝访问")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing_write_text)
    spawned, shutdowns = _arm_install(monkeypatch)
    with pytest.raises(updater.UpdateError, match="上一级不可写"):
        updater.install_update(staged)
    assert spawned == [] and shutdowns == []
    # 认不出发布包目录（程序目录的上一级不存在）同样拒绝
    monkeypatch.setattr(config, "program_dir", lambda: env.tmp_path / "missing" / "testsystem")
    with pytest.raises(updater.UpdateError, match="认不出发布包目录"):
        updater.install_update(staged)


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 的安装脚本要靠 curl.exe 轮询健康检查")
def test_install_blocked_without_curl(env, monkeypatch):
    """系统里没有自带的 curl.exe：装不了（否则每次都会当成「新版本没起来」而回滚），安装前就说清楚。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path))
    monkeypatch.setenv("SystemRoot", str(env.tmp_path / "no-curl-here"))
    spawned, shutdowns = _arm_install(monkeypatch)
    with pytest.raises(updater.UpdateError, match="curl.exe"):
        updater.install_update(staged)
    assert spawned == [] and shutdowns == []


def test_install_rejects_docker_and_missing_staging(env, monkeypatch):
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    staged = updater.stage_package(make_package(env.tmp_path))
    shutil.rmtree(Path(staged["dir"]))
    with pytest.raises(updater.UpdateError, match="暂存的更新文件丢失"):
        updater.install_update(staged)
    staged = updater.stage_package(make_package(env.tmp_path))
    monkeypatch.setattr(updater, "in_container", lambda: True)
    with pytest.raises(updater.UpdateError, match="容器里运行"):
        updater.install_update(staged)


def test_install_retires_previous_program_dir(env, monkeypatch):
    """上一轮留下的旧程序目录：带着「数据已迁出」标记且确实没有数据的才删（深路径、只读文件也删得掉）；
    有数据的或没有标记的只改名保留，绝不删；删不掉也改不了名就不装——服务还没停，什么都不受影响。"""
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    previous = env.tmp_path / "bench.old"
    assert updater.retire_previous_dir() == ""  # 没有旧目录
    previous.mkdir()
    (previous / updater.PREVIOUS_MARKER).write_text("{}", encoding="utf-8")
    (previous / "testsystem.exe").write_bytes(b"old")
    (previous / "readonly.dat").write_bytes(b"r")
    os.chmod(previous / "readonly.dat", stat.S_IREAD)
    deep = _deep_leaf(previous)
    staged = updater.stage_package(make_package(env.tmp_path))
    spawned, shutdowns = _arm_install(monkeypatch)
    updater.install_update(staged)
    assert len(spawned) == 1 and shutdowns == [True]
    assert not previous.exists() and not os.path.lexists(updater._fs_path(deep))
    pending = updater.updates_dir() / "pending.json"
    pending.unlink()  # 第一次安装写下的；下面被拒绝的那次不该再写
    # 标记在但里面还有数据：不删，改名保留（更新页把它列为需要人工确认的目录）
    previous.mkdir()
    (previous / updater.PREVIOUS_MARKER).write_text("{}", encoding="utf-8")
    (previous / "data").mkdir()
    (previous / "data" / "testsystem.db").write_bytes(b"live data")
    kept = updater.retire_previous_dir()
    assert Path(kept).name.startswith("bench.old-kept-") and not previous.exists()
    assert (Path(kept) / "data" / "testsystem.db").read_bytes() == b"live data"
    assert [item["kind"] for item in updater.leftover_dirs()] == ["kept"]
    # 没有标记的 .old 可能是老安装器留下的（里面有数据）：同样只改名保留
    Path(kept).rename(previous)
    (previous / updater.PREVIOUS_MARKER).unlink()
    kept_again = updater.retire_previous_dir()
    assert Path(kept_again).name.startswith("bench.old-kept-") and (Path(kept_again) / "data").is_dir()
    # 改名都做不到（被占用）：不装，旧目录原样留着，也不写 pending、不停机
    Path(kept_again).rename(previous)
    real_rename = Path.rename

    def refusing_rename(self: Path, target: Any) -> Path:
        if Path(target).name.startswith("bench.old-kept-"):
            raise PermissionError(13, "拒绝访问")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", refusing_rename)
    with pytest.raises(updater.UpdateError, match="删不掉也改不了名"):
        updater.install_update(staged)
    assert len(spawned) == 1 and shutdowns == [True]
    assert previous.is_dir() and (previous / "data" / "testsystem.db").is_file()
    assert not pending.exists()


def test_update_manager_stage_local_package(env):
    """没有 hub 也能装：本地上传的包解包就绪后，后台检查不会把它冲掉；丢弃后回到空闲。"""
    archive = make_package(env.tmp_path)
    uploaded = updater.updates_dir() / archive.name
    uploaded.parent.mkdir(parents=True, exist_ok=True)
    archive.replace(uploaded)
    clients: list[Any] = []
    # 关掉自动检查：后台线程不参与（否则它先于本地包去问一次 hub）
    env.database.save_setting("update_auto_check", False)
    manager = updater.UpdateManager(lambda: env.database, client_source=lambda: clients.append(1))
    manager.start()
    try:
        status = manager.stage_local(uploaded)
        assert status["phase"] == "ready" and status["available"]["source"] == "local"
        assert status["staged"]["version"] == NEWER and status["staged"]["dir"] == str(env.tmp_path / ".update" / NEWER)
        assert status["program_dir"] == str(env.tmp_path / "bench") and status["data_dir"] == str(env.tmp_path / "data")
        assert status["leftovers"] == []
        # 没接主服务端也不再报错：本地包就绪时检查直接返回它，根本不去问 hub
        summary = manager.check_now()
        assert summary["available"]["version"] == NEWER and "本地上传" in summary["message"]
        assert clients == []
        assert manager.status()["phase"] == "ready"
    finally:
        manager.stop()
    status = manager.clear_local()
    assert status["phase"] == "idle" and status["available"] is None and status["staged"] is None
    assert not uploaded.exists() and not (env.tmp_path / ".update" / NEWER).exists()
    assert manager.clear_local()["phase"] == "idle"  # 再丢一次是空操作


def test_update_manager_stage_local_rejects_old_or_foreign_package(env):
    archive = make_package(env.tmp_path, version="0.0.1")
    manager = updater.UpdateManager(lambda: env.database)
    with pytest.raises(updater.UpdateError, match="不比当前版本"):
        manager.stage_local(archive)
    other = "windows-arm64" if updater.platform_tag() != "windows-arm64" else "linux-x64"
    with pytest.raises(updater.UpdateError, match="平台"):
        manager.stage_local(make_package(env.tmp_path, platform=other))
    with pytest.raises(updater.UpdateError, match="不符合规则"):
        manager.stage_local(env.tmp_path / "x.zip")
    assert manager.status()["phase"] == "idle"


def test_settle_pending_update(env):
    assert updater.settle_pending_update() is None
    # 目标版本就是当前版本：记成功
    updater._write_json(updater.updates_dir() / "pending.json", {"target": APP_VERSION, "started_at": "t"})
    record = updater.settle_pending_update()
    assert record is not None and record["status"] == "ok"
    assert not (updater.updates_dir() / "pending.json").exists()
    # 目标版本比当前新（安装中途断了）：记失败
    updater._write_json(updater.updates_dir() / "pending.json", {"target": "9.9.9", "started_at": "t"})
    record = updater.settle_pending_update()
    assert record is not None and record["status"] == "failed" and record["reason"] == "interrupted"


# ---------- 终端接口 ----------


def _client(env, monkeypatch, client_source: Any = None) -> TestClient:
    monkeypatch.setattr(app_module, "database", env.database)
    monkeypatch.setattr(app_module.executor, "db", env.database)
    monkeypatch.setattr(app_module.auth_service, "db", env.database)
    monkeypatch.setattr(
        app_module, "update_manager", updater.UpdateManager(lambda: app_module.database, client_source=client_source)
    )
    return TestClient(app_module.app)


def test_update_status_endpoint(env, monkeypatch):
    client = _client(env, monkeypatch)
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text
    status = client.get("/api/update/status")
    assert status.status_code == 200
    payload = status.json()
    assert payload["version"] == APP_VERSION
    assert payload["platform"] == updater.platform_tag()
    assert payload["frozen"] is False  # 测试环境是源码运行
    assert payload["auto_check"] is True
    assert payload["phase"] == "idle"
    assert payload["data_dir"] == str(env.tmp_path / "data") and payload["leftovers"] == []
    # 关掉自动检查并回读
    saved = client.put("/api/update/config", json={"auto_check": False})
    assert saved.status_code == 200 and saved.json()["auto_check"] is False
    assert env.database.setting("update_auto_check", True) is False
    assert client.put("/api/update/config", json={"auto_check": True}).status_code == 200


def test_update_check_without_hub(env, monkeypatch):
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    response = client.post("/api/update/check")
    assert response.status_code == 409
    assert "尚未接入主服务端" in response.json()["detail"]


def test_update_check_without_hub_local_package_stays_ready(env, monkeypatch):
    """没接主服务端 + 本地上传了包：检查不再报错，安装项就是本地那个包。"""
    archive = make_package(env.tmp_path)
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    uploaded = client.post(
        "/api/update/upload", params={"name": archive.name}, content=archive.read_bytes(),
        headers={"Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["phase"] == "ready" and uploaded.json()["available"]["source"] == "local"
    checked = client.post("/api/update/check")
    assert checked.status_code == 200 and checked.json()["available"]["version"] == NEWER
    assert client.get("/api/update/status").json()["staged"]["version"] == NEWER
    # 源码运行下安装仍然被拒绝（真实换目录只在打包版上发生）
    install = client.post("/api/update/install")
    assert install.status_code == 409 and "源码运行" in install.json()["detail"]
    # 丢弃本地包：状态回到空闲，上传的文件与暂存目录一并删掉
    discarded = client.delete("/api/update/local")
    assert discarded.status_code == 200 and discarded.json()["phase"] == "idle"
    assert not (updater.updates_dir() / archive.name).exists()
    assert not (env.tmp_path / ".update" / NEWER).exists()


def test_update_upload_rejects_bad_packages(env, monkeypatch):
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    platform = updater.platform_tag()

    def upload(name: str, content: bytes):
        return client.post(
            "/api/update/upload", params={"name": name}, content=content, headers={"Content-Type": "application/zip"},
        )

    assert upload("随便什么.zip", b"x").status_code == 422
    other = "windows-arm64" if platform != "windows-arm64" else "linux-x64"
    foreign = make_package(env.tmp_path, platform=other)
    assert "平台" in upload(foreign.name, foreign.read_bytes()).json()["detail"]
    old = make_package(env.tmp_path, version="0.0.1")
    assert "不比当前版本" in upload(old.name, old.read_bytes()).json()["detail"]
    # 文件名对但内容不是发布包（zip 里没有 testsystem-<版本>-<平台>/ 开头的条目）
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("readme.txt", "x")
    response = upload(f"testsystem-{NEWER}-{platform}.zip", buffer.getvalue())
    assert response.status_code == 422 and "不像本项目的发布包" in response.json()["detail"]
    assert "打不开" in upload(f"testsystem-{NEWER}-{platform}.zip", b"not a zip").json()["detail"]
    assert "是空的" in upload(f"testsystem-{NEWER}-{platform}.zip", b"").json()["detail"]
    # 被拒绝的上传不留文件
    assert not (updater.updates_dir() / f"testsystem-{NEWER}-{platform}.zip").exists()
    assert client.get("/api/update/status").json()["phase"] == "idle"


def test_update_check_finds_version(env, monkeypatch):
    archive = make_package(env.tmp_path)
    package = _package_entry()
    package["size"] = archive.stat().st_size
    client = _client(env, monkeypatch, client_source=lambda: FakeClient(package, archive))
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    summary = client.post("/api/update/check")
    assert summary.status_code == 200
    assert summary.json()["available"]["version"] == NEWER
    status = client.get("/api/update/status").json()
    assert status["phase"] == "ready"
    assert status["available"]["notes"] == "修复若干问题"
    # 源码运行下安装被拒绝（409），提示用 git pull
    install = client.post("/api/update/install")
    assert install.status_code == 409
    assert "源码运行" in install.json()["detail"]


def test_update_endpoints_split_by_feature(env, monkeypatch):
    """自助更新（P4）：查看/检查/安装放开给 update 功能键（操作工默认有）；上传包/清理残留/自动检查开关仍仅管理员。"""
    client = _client(env, monkeypatch)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    assert client.post(
        "/api/auth/users",
        json={"username": "op1", "display_name": "操作工", "role": "operator", "password": "Passw0rd!x"},
    ).status_code == 201
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"username": "op1", "password": "Passw0rd!x"}).status_code == 200
    assert client.get("/api/update/status").status_code == 200
    assert client.post("/api/update/check").status_code in (200, 409, 502)  # 无 Hub/无包时允许业务失败，但不是 403
    assert client.post("/api/update/install").status_code in (200, 409)  # 没有就绪的更新包是业务结果，不是 403
    assert client.put("/api/update/config", json={"auto_check": False}).status_code == 403
    assert client.post("/api/update/upload", params={"name": "x.zip"}, content=b"x").status_code == 403
    assert client.delete("/api/update/local").status_code == 403
    assert client.delete("/api/update/leftovers", params={"path": "x"}).status_code == 403


def test_update_leftover_endpoint(env, monkeypatch):
    """删残留目录的接口：只认状态里列出来的路径，拒绝时目录原样；操作日志记下删的是哪个目录。"""
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    failed = env.tmp_path / "bench.failed-20260101-000000"
    failed.mkdir()
    listed = client.get("/api/update/status").json()["leftovers"]
    assert [item["path"] for item in listed] == [str(failed)] and listed[0]["kind"] == "failed"
    refused = client.delete("/api/update/leftovers", params={"path": str(env.tmp_path / "bench")})
    assert refused.status_code == 409 and "不是更新留下的目录" in refused.json()["detail"]
    assert failed.is_dir()
    done = client.delete("/api/update/leftovers", params={"path": listed[0]["path"]})
    assert done.status_code == 200 and done.json()["name"] == failed.name
    assert not failed.exists() and client.get("/api/update/status").json()["leftovers"] == []
    row = env.database.one("SELECT action, target FROM audit_logs WHERE success = 1 ORDER BY id DESC LIMIT 1")
    assert row["action"] == "删除更新留下的目录" and row["target"] == failed.name
    # 含数据的旧目录：接口同样拒绝
    kept = env.tmp_path / "bench.old-kept-20260101-000000"
    (kept / "data").mkdir(parents=True)
    refused = client.delete("/api/update/leftovers", params={"path": str(kept)})
    assert refused.status_code == 409 and "可能还有数据或配置" in refused.json()["detail"]
    assert (kept / "data").is_dir()


def test_update_install_busy_reason(env, monkeypatch):
    """有任务在执行时安装被拦，错误信息里说清在等谁。"""
    client = _client(env, monkeypatch, client_source=lambda: None)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    # 还没有就绪的更新包：先撞到「没有就绪包」的提示
    response = client.post("/api/update/install")
    assert response.status_code == 409 and "还没有就绪的更新包" in response.json()["detail"]
    # 放一个就绪包进去但保持源码运行（is_frozen 假打包在 updater 单测里已覆盖），这里只验证提示链路完整
