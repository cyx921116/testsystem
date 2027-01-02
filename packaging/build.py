"""构建发布包：PyInstaller 目录式打包 + 各平台的部署脚本，产出一个压缩包。

版本号策略（X.Y.Z = 大版本.次版本(小迭代).修订号）：
- 本地非 CI 环境每次打包默认自动升修订号 Z（patch），且若 dist 下已存在同版本包会再往上加，保证每次包名不重复不覆盖；
- 小版本迭代升 Y：加 --bump minor（如 0.17.3 → 0.18.0）；大版本迭代升 X：加 --bump major（如 0.17.3 → 1.0.0）；
- 不升号重打：加 --no-bump（CI/GitHub Actions 环境默认不自动升号，保证 tag 版本与包名严格一致）。
- 自动升号在 PyInstaller 打包前写入 version.py、pyproject.toml 并同步 uv.lock 中本项目版本，exe 内版本与压缩包名一致。

用法（在 PythonPro-test 目录下；PyInstaller 不写进项目依赖，用 uv 的临时环境带上）：
    uv run --extra hardware --with pyinstaller python packaging/build.py                       # 本地默认自动升 Z
    uv run --extra hardware --with pyinstaller python packaging/build.py --bump minor          # 小版本迭代升 Y
    uv run --extra hardware --with pyinstaller python packaging/build.py --bump major          # 大版本迭代升 X
    uv run --extra hardware --with pyinstaller python packaging/build.py --no-bump             # 不升版本号重打同版本
    uv run --extra hardware --with pyinstaller python packaging/build.py --allow-stale-frontend   # 前端源码比构建产物新时也照常打包
    uv run --extra hardware --with pyinstaller python packaging/build.py --skip-build --no-bump   # 不重新 PyInstaller，只组装发布包

--extra hardware 不能省：发布包要带上全部硬件驱动（串口、CAN、Modbus、蓝牙、MQTT、J-Link），缺了构建脚本会直接报错。
先构建前端（仓库根目录 npm run build），再运行本脚本。

**发布包不带任何现网数据与配置**（数据库、固件仓、账号、testsystem.conf 都不进包，构建脚本也不再提供
带数据打包 / 往包里注入数据的选项）：解压后第一次启动自己建空库，终端的流程 / 产品 / 工站 / 固件从
Hub 同步下来，Hub 的数据用 Hub 备份恢复。现网数据只属于部署现场——终端备份自己的，Hub 备份所有
终端的汇总数据，迁移与重装都以 Hub 端的备份为准。组装完的发布包会过最后一道闸
（check_release_is_clean），混进数据或现网配置就中止。

产物（dist/ 下）：
    Windows：testsystem-<版本>-windows-x64.zip
    Linux：  testsystem-<版本>-linux-x64.tar.gz
PyInstaller 不能交叉打包：在哪个系统上构建，得到的就用哪个系统的包。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

# 脚本输出全是中文：Windows 控制台缺省编码（cp1252/GBK 之外的老码页）编不了时会直接
# UnicodeEncodeError 中断打包（CI 的 Windows runner 实测过）。这里强制 stdout/stderr 走 UTF-8，
# 不依赖调用方设置 PYTHONUTF8。
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
DIST = ROOT / "dist"
STATIC = ROOT / "src" / "testsystem" / "static"
FRONTEND_SRC = ROOT / "src" / "testsystem" / "frontend" / "src"
#: 前端源码比构建产物新出这么多秒才认定“忘了重新构建”（刚 git checkout 完时两者时间几乎相同，不算）
STALE_TOLERANCE_SECONDS = 60
#: 随 Windows 发布包分发的启动脚本——只有终端的。Hub 已迁到 NAS（Docker，见 packaging/docker/），
#: 云端同理：发布包不再带 Hub / 云端的任何启动脚本（启动主服务端*.bat、启动云端服务.bat、
#: 安装/取消Hub开机自启.bat、配置Hub防火墙端口.bat 已从仓库删除），以后打包也不要再加回来。
WINDOWS_SCRIPTS = ("启动.bat", "安装开机自启.bat", "取消开机自启.bat", "选择本机工站.bat")
LINUX_FILES = ("install.sh", "uninstall.sh", "testsystem.service")


def app_version() -> str:
    source = (ROOT / "src" / "testsystem" / "version.py").read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION = "([^"]+)"', source, re.M)
    if not match:
        raise SystemExit("读不到 src/testsystem/version.py 里的 APP_VERSION")
    version = match.group(1)
    # 版本号有两处手写（这里和 pyproject.toml 的项目版本）：发布包按 version.py 命名、程序里显示的也是它，不一致就拦下
    declared = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    if declared and declared.group(1) != version:
        raise SystemExit(
            f"版本号不一致：src/testsystem/version.py 是 {version}，pyproject.toml 是 {declared.group(1)}。请改成一致后再打包"
        )
    return version


def platform_tag() -> str:
    system = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if system is None:
        raise SystemExit(f"不支持的构建系统：{sys.platform}（目前支持在 Windows 和 Linux 上构建）")
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower(), platform.machine().lower())
    return f"{system}-{arch}"


BUMP_PARTS = ("major", "minor", "patch")


def bump_version(version: str, part: str) -> str:
    """按 X.Y.Z 升号：major 升第一位 X（大版本迭代），minor 升第二位 Y（小版本迭代），patch 升第三位 Z。"""
    if part not in BUMP_PARTS:
        raise ValueError(f"不支持的升号级别 {part!r}，只能是 {BUMP_PARTS}")
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(version).strip())
    if not m:
        raise ValueError(f"版本号 {version!r} 不是 X.Y.Z 格式，无法自动升号")
    x, y, z = (int(g) for g in m.groups())
    if part == "major":
        return f"{x + 1}.0.0"
    if part == "minor":
        return f"{x}.{y + 1}.0"
    return f"{x}.{y}.{z + 1}"


def _archive_exists(dist_dir: Path, version: str, tag: str) -> bool:
    return (dist_dir / f"testsystem-{version}-{tag}.zip").exists() or (
        dist_dir / f"testsystem-{version}-{tag}.tar.gz"
    ).exists()


def _write_project_version(version: str) -> None:
    vp = ROOT / "src" / "testsystem" / "version.py"
    text = vp.read_text(encoding="utf-8")
    new_text, count = re.subn(r'(?m)^APP_VERSION = "[^"]+"', f'APP_VERSION = "{version}"', text, count=1)
    if count != 1:
        raise SystemExit(f"写入版本号失败：{vp} 里找不到 APP_VERSION 行")
    vp.write_text(new_text, encoding="utf-8")

    pp = ROOT / "pyproject.toml"
    ptext = pp.read_text(encoding="utf-8")
    new_ptext, pcount = re.subn(r'(?m)^version\s*=\s*"[^"]+"', f'version = "{version}"', ptext, count=1)
    if pcount != 1:
        raise SystemExit(f"写入版本号失败：{pp} 里找不到 version 行")
    pp.write_text(new_ptext, encoding="utf-8")

    lock = ROOT / "uv.lock"
    if lock.is_file():
        ltext = lock.read_text(encoding="utf-8")
        lnew, lcount = re.subn(
            r'(?ms)(name = "testsystem"\n)version = "[^"]+"',
            lambda m: f'{m.group(1)}version = "{version}"',
            ltext,
            count=1,
        )
        if lcount:
            lock.write_text(lnew, encoding="utf-8")


def prepare_version_for_build(
    bump: str | None = None,
    *,
    no_bump: bool = False,
    in_ci: bool | None = None,
    write: bool = True,
) -> tuple[str, str | None]:
    """计算本次打包用的版本号并按需写入版本文件，返回 ``(目标版本, 原版本或None)``。

    - CI 环境（``GITHUB_ACTIONS=true`` 或 ``CI=true``）默认不升号，除非显式传 ``--bump``；
    - 本地环境默认升 ``patch``（修订号 Z），显式 ``--bump major/minor`` 升大/小版本；
    - 本地升号时若 ``dist`` 下已存在同版本包名，继续往上加 patch 直到不重名（即使本地版本文件被 git 还原也不会覆盖旧 zip）。
    """
    current = app_version()
    if no_bump and bump:
        raise SystemExit("--no-bump 与 --bump 不能同时指定")
    if in_ci is None:
        in_ci = os.environ.get("GITHUB_ACTIONS", "").lower() == "true" or os.environ.get("CI", "").lower() == "true"

    if no_bump or (bump is None and in_ci):
        return current, None

    part = bump or "patch"
    try:
        candidate = bump_version(current, part)
        if not in_ci:
            tag = platform_tag()
            while _archive_exists(DIST, candidate, tag):
                candidate = bump_version(candidate, "patch")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    if write:
        _write_project_version(candidate)
        verified = app_version()
        if verified != candidate:
            raise SystemExit(f"版本文件写入校验失败：期望 {candidate}，读到 {verified}")
    return candidate, current


def newest_mtime(directory: Path) -> float:
    return max((path.stat().st_mtime for path in directory.rglob("*") if path.is_file()), default=0.0)


#: 前端的两套构建产物（同一次 npm run build 产出）：index.html 是终端界面，hub.html 是主数据服务端 / 云端的控制台
FRONTEND_ENTRIES = ("index.html", "hub.html")


def check_frontend(allow_stale: bool) -> None:
    missing = [name for name in FRONTEND_ENTRIES if not (STATIC / name).is_file()]
    if missing:
        raise SystemExit(
            f"找不到前端构建产物（{STATIC} 下缺 {'、'.join(missing)}）：请先构建前端（在仓库根目录执行 npm run build），再打包。"
        )
    # 以旧的那个为准：任何一个忘了重新构建，打进包里的都会是旧页面
    built = min((STATIC / name).stat().st_mtime for name in FRONTEND_ENTRIES)
    stale = newest_mtime(FRONTEND_SRC) - built
    if stale > STALE_TOLERANCE_SECONDS and not allow_stale:
        raise SystemExit(
            f"前端源码比构建产物新 {int(stale)} 秒：打进包里的会是旧页面。\n"
            "请先在仓库根目录执行 npm run build 再打包；确认前端是最新的话可以加 --allow-stale-frontend。"
        )


#: 发布包必须带上的库：Excel 导入（基础依赖）和 pyproject 里 hardware 可选依赖的全部驱动。
#: 构建环境里缺了，PyInstaller 只会打一行警告，出来的包就没有对应驱动——所以构建前先拦下。
REQUIRED_MODULES = {
    "openpyxl": "openpyxl（基础依赖）", "reportlab": "reportlab（基础依赖，报告 PDF 归档）",
    "PIL": "pillow（基础依赖，抓图画质指标）",
    "numpy": "numpy（基础依赖，摄像头图像算法）",
    "cv2": "opencv-python-headless（基础依赖，摄像头图像算法，勿换成带 Qt 的 opencv-python）",
    "serial": "pyserial", "can": "python-can", "pymodbus": "pymodbus",
    "bleak": "bleak", "paho.mqtt.client": "paho-mqtt", "pylink": "pylink-square",
    "esptool": "esptool", "pyocd": "pyOCD",
}


def check_build_env() -> None:
    missing = sorted({package for module, package in REQUIRED_MODULES.items() if importlib.util.find_spec(module) is None})
    if missing:
        raise SystemExit(
            "构建环境里缺少下面的依赖，打出来的发布包会没有对应的硬件驱动：\n    " + "\n    ".join(missing)
            + "\n请带上 hardware 可选依赖再构建：\n    uv run --extra hardware --with pyinstaller python packaging/build.py"
        )


def run_pyinstaller(tag: str) -> None:
    if importlib.util.find_spec("PyInstaller") is None:
        raise SystemExit(
            "当前的 Python 环境里没有 PyInstaller。请用下面的命令构建（不把 PyInstaller 写进项目依赖）：\n"
            "    uv run --extra hardware --with pyinstaller python packaging/build.py"
        )
    check_build_env()
    print(f"==> PyInstaller 目录式打包（{tag}）", flush=True)
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(PACKAGING / "testsystem.spec")],
        cwd=ROOT, check=True,
    )


def copy_text(source: Path, target: Path, eol: str, encoding: str = "utf-8") -> None:
    """按指定的换行符和编码复制脚本文本。

    .bat 必须 CRLF（cmd 读 LF 批处理会出怪问题）并且用 GBK：cmd 在 chcp 65001 下读含中文的批处理会算错文件位置，
    把半行当成命令执行，所以 Windows 脚本不能用 UTF-8 + 65001 的写法。.sh / .service 必须 LF。
    """
    text = source.read_text(encoding="utf-8").replace("\r\n", "\n")
    try:
        payload = text.replace("\n", eol).encode(encoding)
    except UnicodeEncodeError as exc:
        raise SystemExit(f"{source.name} 里有 {encoding} 表示不了的字符（{exc.object[exc.start:exc.end]!r}）：Windows 批处理只能用中文 Windows 的 GBK 字符") from exc
    target.write_bytes(payload)


#: 峰岹 ForgeWriter 工具目录（随 Windows 发布包分发；tool_path 留空时运行时默认用它）
VENDOR_TOOL = ROOT / "vendor" / "forge_writer"

#: 外部烧录工具的安装器目录（J-Link 软件、ST-Link 驱动）：随 Windows 发布包带上的是
#: “安装器”，部署工位双击装一次（各自带 USB 驱动）；缺失只告警不拦构建。
#: TI SmartRF 已升级为运行时工具目录（见 VENDOR_TOOLS_REQUIRED），安装器也随目录一起带。
VENDOR_INSTALLERS = {
    "jlink": (ROOT / "vendor" / "jlink", "JLink_Windows_*.exe", "SEGGER J-Link 软件"),
    "st_link": (ROOT / "vendor" / "st_link", "*ST-LINK*setup.exe", "ST-Link 探针驱动（ST-LINK Utility）"),
}


def _clear_readonly(root: Path) -> None:
    """去掉目录里全部文件的只读属性：厂商工具（ForgeWriter 的 Runner.exe 等）带着只读位，
    copytree 会原样带进发布包，下次构建 rmtree 清旧目录时就删不动（WinError 5）。

    注意 Python 的 os.stat 在 Windows 上不会把只读位反映到 S_IWRITE（要用
    st_file_attributes 才看得到），所以这里无条件补一次写位——非只读文件是无操作。"""
    for path in root.rglob("*"):
        if path.is_file():
            path.chmod(path.stat().st_mode | stat.S_IWRITE)


def _rmtree_force(directory: Path) -> None:
    """rmtree 遇只读文件先清只读位再删（Windows 上 os.unlink 对只读文件报拒绝访问）。"""
    shutil.rmtree(directory, onexc=lambda func, path, _exc: (os.chmod(path, stat.S_IWRITE), func(path)))


#: 随发布包硬必需分发的烧录工具目录：名字 → （仓库源目录, 目录内必须存在的关键文件）
VENDOR_TOOLS_REQUIRED = {
    "forge_writer": (VENDOR_TOOL, "FTMcuForgeWriter.exe", "峰岹 ForgeWriter 烧录工具"),
    "flash_magic": (ROOT / "vendor" / "flash_magic", "fm.exe", "Flash Magic 烧录工具"),
    "cc_tool": (
        ROOT / "vendor" / "cc_tool",
        "smartrf_flash_programmer/bin/SmartRFProgConsole.exe",
        "TI SmartRF Flash Programmer（CC2530）",
    ),
    "cmsis_pack": (
        ROOT / "vendor" / "cmsis_pack",
        "Keil.STM32G4xx_DFP.2.2.0.pack",
        "pyOCD STM32G4 CMSIS 器件包",
    ),
}


def copy_vendor_tool(release: Path, tag: str) -> None:
    """把烧录工具目录（峰岹 ForgeWriter、Flash Magic、TI SmartRF、CMSIS 器件包）整目录拷进 Windows 发布包。

    烧录通道的 tool_path 留空时运行时默认用它们（config.vendor_dir）。工具只在 Windows
    上能跑，Linux 包不带；仓库里缺文件直接报错，不让"静默少带"流到产线。
    """
    if not tag.startswith("windows"):
        return
    for name, (source, key_file, label) in VENDOR_TOOLS_REQUIRED.items():
        if not (source / key_file).is_file():
            raise SystemExit(
                f"找不到 {source / key_file}：{label}要随 Windows 发布包分发"
                f"（vendor/{name}/ 整目录在仓库里），不要从打包环境里省略"
            )
        target = release / "testsystem" / "vendor" / name
        shutil.copytree(source, target)
        _clear_readonly(target)


def copy_vendor_installers(release: Path, tag: str) -> None:
    """把外部烧录工具的安装器（J-Link、ST-Link）拷进 Windows 发布包。

    这些是“装一次”的安装器（自带 USB 驱动），不是运行时依赖：仓库里有就带上、
    缺了只告警——部署的人也可以从 SEGGER/TI 官网下载（见 vendor 各目录的 README）。
    """
    if not tag.startswith("windows"):
        return
    for name, (source, pattern, label) in VENDOR_INSTALLERS.items():
        if not source.is_dir():
            print(f"==> 警告：{label} 安装器不在 {source}，发布包将不带它（部署工位需从官网下载，见目录 README）", flush=True)
            continue
        if not list(source.glob(pattern)):
            print(f"==> 警告：{source} 里没有 {pattern}，发布包将不带 {label} 安装器（部署工位需从官网下载）", flush=True)
            continue
        print(f"==> 打进发布包：{label}（{source}）", flush=True)
        target = release / "testsystem" / "vendor" / name
        shutil.copytree(source, target)
        _clear_readonly(target)


#: 工站预置配置（Hub 地址、工站编号）：随 Windows 发布包放在 station-config/ 下，「选择本机工站.bat」
#: 把选中的那份复制成发布包目录下的 testsystem.conf。只是配置模板，不含任何数据。
STATION_CONFIG_SOURCE = PACKAGING / "line-config"
STATION_CONFIG_NAME = "station-config"

#: 发布包的前两层里绝不允许出现的东西。现网数据与配置只属于部署现场：发布包与在线更新包一律不带，
#: 混进来就直接中止构建（以前「把开发环境的数据打进包」的做法已经取消，见模块说明）。
FORBIDDEN_RELEASE_DIRS = frozenset({"data", "hub-data", "cloud-data", "backups", "logs", "updates", "sync-outbox"})
FORBIDDEN_RELEASE_FILES = (".db", ".db-wal", ".db-shm", ".db-journal", ".pid")


def copy_station_presets(release: Path) -> None:
    """把工站预置配置拷进发布包的 station-config/（Windows 包专用）。"""
    presets = sorted(STATION_CONFIG_SOURCE.glob("testsystem-0*.conf"))
    if not presets:
        raise SystemExit(f"找不到工站预置配置：{STATION_CONFIG_SOURCE}/testsystem-0*.conf（「选择本机工站.bat」要用）")
    target = release / STATION_CONFIG_NAME
    target.mkdir(exist_ok=True)
    for source in presets:
        copy_text(source, target / source.name, "\n")


def check_release_is_clean(release: Path) -> None:
    """发布包组装完的最后一道闸：前两层里不许有数据目录、数据库、运行期文件和现网配置（样例只能是 .conf.example）。

    只查发布包的前两层（发布包目录与其下的 testsystem/）——数据与配置只可能被放到这两层；再往里是
    PyInstaller 的 _internal 与厂商工具自带的文件，里面同名的东西与本项目无关。
    """
    problems: list[str] = []
    for path in sorted(release.rglob("*")):
        relative = path.relative_to(release)
        if len(relative.parts) > 2 or relative.parts[0] == STATION_CONFIG_NAME:
            continue  # 工站预置配置只是模板（「选择本机工站.bat」复制它才生效），不是现网配置
        name = relative.name.lower()
        if path.is_dir():
            if name in FORBIDDEN_RELEASE_DIRS:
                problems.append(f"{relative.as_posix()}/（数据目录）")
        elif name.endswith(FORBIDDEN_RELEASE_FILES):
            problems.append(f"{relative.as_posix()}（数据库 / 运行期文件）")
        elif name.endswith(".conf"):
            problems.append(f"{relative.as_posix()}（现网配置；样例只能是 .conf.example）")
    if problems:
        raise SystemExit(
            "发布包里混进了现网数据或配置，已中止：\n    " + "\n    ".join(problems)
            + "\n发布包只含程序与配置样例：现网数据由终端 / Hub 自己备份与恢复，不随包分发。"
        )


def assemble(version: str, tag: str) -> Path:
    """把 PyInstaller 的输出和部署脚本组装成 dist/testsystem-<版本>-<平台>/，返回这个目录。

    布局：程序在 ``testsystem/``（配置样例 ``*.conf.example`` 随程序走，在线更新时会刷新），启动脚本与
    说明文档在发布包目录下。运行后的 ``testsystem.conf``、``data/`` 等也落在发布包目录下、与程序并列，
    所以换掉程序目录不会碰到它们。
    """
    program = DIST / "testsystem"
    built_executable = program / ("testsystem.exe" if tag.startswith("windows") else "testsystem")
    if not built_executable.is_file():
        raise SystemExit(f"找不到 {built_executable}：PyInstaller 没有产出程序目录，请看上面的打包输出")
    # 随包附带的说明只有终端部署步骤（DEPLOY）：Hub / 云端已迁到 NAS 容器部署，相关说明（HUB_DEPLOY、HUB_CONSOLE、
    # CLOUD_HUB）与启动脚本、配置样例一样不再进包
    bundled_docs = ("DEPLOY.md",)
    for name in bundled_docs:
        if not (ROOT / "docs" / name).is_file():
            raise SystemExit(f"找不到 docs/{name}：发布包里要附带部署说明")

    release = DIST / f"testsystem-{version}-{tag}"
    if release.exists():
        # 上次包里的 vendor 工具可能带只读属性（厂商文件原样拷贝）：遇到删不动的先清只读位再删
        _rmtree_force(release)
    shutil.copytree(program, release / "testsystem")
    # 配置样例随程序走：用的时候复制到发布包目录下（与 testsystem 文件夹并列），改名为 testsystem.conf 才生效。
    # Hub / 云端的配置样例不进包（NAS 容器部署时从仓库 packaging/ 目录取）
    for name in ("testsystem.conf.example",):
        copy_text(PACKAGING / name, release / "testsystem" / name, "\n")
    for name in bundled_docs:
        shutil.copy2(ROOT / "docs" / name, release / name)
    copy_vendor_tool(release, tag)
    copy_vendor_installers(release, tag)
    if tag.startswith("windows"):
        for name in WINDOWS_SCRIPTS:
            copy_text(PACKAGING / "windows" / name, release / name, "\r\n", encoding="gbk")
        copy_station_presets(release)
    else:
        for name in LINUX_FILES:
            copy_text(PACKAGING / "linux" / name, release / name, "\n")
            # 只有 shell 脚本可执行；systemd 单元文件带可执行位是权限过宽（CI 的打包测试会拦）
            (release / name).chmod(0o755 if name.endswith(".sh") else 0o644)
        (release / "testsystem" / "testsystem").chmod(0o755)
    return release


def archive(release: Path, tag: str) -> Path:
    if tag.startswith("windows"):
        target = Path(f"{release}.zip")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(release.rglob("*")):
                if path.is_file():
                    bundle.write(path, path.relative_to(DIST).as_posix())
        return target

    target = Path(f"{release}.tar.gz")

    def normalize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        # 压缩包里的权限与构建机器无关：目录和可执行文件 755，其余 644；属主统一为 root。
        # .service 单元文件固定 644：构建机的磁盘执行位（哪怕误设）不许带进包里
        service = info.name.endswith(".service")
        executable = info.name.endswith("/testsystem/testsystem") or info.name.endswith(".sh")
        if service:
            info.mode = 0o644
        else:
            info.mode = 0o755 if (info.isdir() or executable or info.mode & 0o111) else 0o644
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        return info

    with tarfile.open(target, "w:gz") as bundle:
        bundle.add(release, arcname=release.name, filter=normalize)
    return target


def size_text(path: Path) -> str:
    size = path.stat().st_size
    return f"{size / 1024 / 1024:.1f} MB"


def verify_bundled_algorithms(release: Path, tag: str) -> None:
    """打包后硬校验离线算法运行库已收进程序目录，并实跑内置程序的 ``--check`` 自检。

    产线电脑离线无法 pip 安装 numpy / OpenCV：这里既查 PyInstaller 产物里的 cv2/numpy 二进制文件与
    内置 profile JSON，又在隔离临时目录里运行刚打出来的可执行程序 ``--check``（它会实际 import cv2/numpy
    并加载默认 profile）。缺 DLL / 漏收数据文件在 CI 打包阶段就报错，不会流到现场。
    """
    import socket
    import tempfile

    program = release / "testsystem"
    internal = program / "_internal" if (program / "_internal").is_dir() else program
    if not (internal / "numpy").is_dir():
        raise SystemExit(f"发布包缺少内置 numpy 包目录：{internal / 'numpy'}（检查 pyproject.toml 依赖与 PyInstaller numpy hook）")
    cv2_dir = internal / "cv2"
    cv2_bins = list(cv2_dir.glob("*.pyd")) + list(cv2_dir.glob("*.so*")) + list(internal.glob("cv2*.pyd")) + list(internal.glob("cv2*.so*"))
    if not cv2_dir.is_dir() or not cv2_bins:
        raise SystemExit(f"发布包缺少内置 OpenCV（cv2）原生二进制：{cv2_dir}（检查 opencv-python-headless 依赖是否装进构建环境）")
    profiles_dir = internal / "testsystem" / "camera_profiles"
    if not (profiles_dir / "a1s_cam_1_clear.json").is_file():
        raise SystemExit(f"发布包缺少内置算法 profile JSON：{profiles_dir}（检查 testsystem.spec 的 datas 收集项）")

    exe = program / ("testsystem.exe" if tag.startswith("windows") else "testsystem")
    tmp_dir = tempfile.mkdtemp(prefix="ts_pkg_check_")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = int(sock.getsockname()[1])
        env = {k: v for k, v in os.environ.items() if not k.startswith("TESTSYSTEM_")}
        completed = subprocess.run(
            [str(exe), "--check", "--data-dir", tmp_dir, "--port", str(free_port)],
            env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=120,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if completed.returncode != 0:
        tail = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()[-3000:]
        raise SystemExit(f"打包后的程序执行 --check 自检未通过（离线运行库或内置资源不全）：\n{tail}")
    print("==> 离线算法库打包自检通过：内置 numpy / OpenCV / 默认 profile 均可正常加载", flush=True)


def verify_bundled_nc_files(release: Path) -> None:
    """确认发布包内置了全部 NC 刀路文件（供流程里 ``nc/<文件名>`` 相对路径在全新电脑上解析到）。

    源目录取已入 git 的 ``src/data/nc``（与仓库 ``data/nc`` 的 9 个文件内容一致，CI 检出同样齐全）。
    """
    program = release / "testsystem"
    internal = program / "_internal" if (program / "_internal").is_dir() else program
    source_nc = ROOT / "src" / "data" / "nc"
    expected = sorted(p.name for p in source_nc.glob("*.nc"))
    target_nc = internal / "testsystem" / "nc"
    missing = [name for name in expected if not (target_nc / name).is_file()]
    if not expected or missing or not (target_nc / "led-fatigue-test-a1s.nc").is_file():
        raise SystemExit(
            f"发布包缺少内置 NC 刀路文件（目录 {target_nc}，缺失 {missing}）：请检查 testsystem.spec 的 datas 是否包含 src/data/nc"
        )
    print(f"==> 内置 NC 刀路文件齐全（{len(expected)} 个，含 led-fatigue-test-a1s.nc）", flush=True)


def verify_bundled_machine_files(release: Path) -> None:
    """确认发布包内置 machine_files 目录（TF 卡 A1SATC/A1S 全部源文件与机器聚合固件包）齐全且字节一致。"""
    import hashlib

    program = release / "testsystem"
    internal = program / "_internal" if (program / "_internal").is_dir() else program
    source_root = ROOT / "machine_files"
    target_root = internal / "testsystem" / "machine_files"
    if not source_root.is_dir():
        raise SystemExit(f"仓库根目录缺少 machine_files 机器文件目录：{source_root}")
    expected = [p for p in source_root.rglob("*") if p.is_file()]
    bad = []
    for p in expected:
        rel = p.relative_to(source_root)
        t = target_root / rel
        if not t.is_file() or hashlib.md5(t.read_bytes()).digest() != hashlib.md5(p.read_bytes()).digest():
            bad.append(rel.as_posix())
    agg = target_root / "firmware-v0.0.14.0.0.10.bin"
    for sub in ("A1SATC", "A1S"):
        if not (target_root / sub).is_dir():
            bad.append(f"{sub}/（目录缺失）")
    if bad or not agg.is_file():
        raise SystemExit(
            f"发布包缺少内置 machine_files 机器文件（目录 {target_root}，异常 {bad[:10]}，聚合包存在={agg.is_file()}）："
            "请检查 testsystem.spec 的 datas 是否包含 machine_files"
        )
    print(f"==> 内置 machine_files 机器文件齐全（{len(expected)} 个文件，含 A1SATC/A1S 与聚合固件包）", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Pilot 生产测试系统的发布包")
    parser.add_argument("--allow-stale-frontend", action="store_true", help="前端源码比构建产物新时也照常打包")
    parser.add_argument("--skip-build", action="store_true", help="不运行 PyInstaller，只把已有的 dist/testsystem 组装成发布包")
    parser.add_argument(
        "--bump", choices=BUMP_PARTS, default=None,
        help="手动指定升号级别：major=大版本 X、minor=小版本 Y、patch=修订号 Z（本地默认 patch，CI 默认不升号）",
    )
    parser.add_argument("--no-bump", action="store_true", help="本次打包不修改版本号（重打同版本或正式 tag 对齐时用）")
    arguments = parser.parse_args()

    try:
        resolved_version, old_version = prepare_version_for_build(arguments.bump, no_bump=arguments.no_bump)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if old_version and old_version != resolved_version:
        print(f"==> 版本号已升级：{old_version} → {resolved_version}（已同步写入 version.py / pyproject.toml / uv.lock）", flush=True)
    else:
        print(f"==> 本次打包版本号保持不变：{resolved_version}", flush=True)

    version, tag = app_version(), platform_tag()
    check_frontend(arguments.allow_stale_frontend)
    DIST.mkdir(exist_ok=True)
    if not arguments.skip_build:
        run_pyinstaller(tag)
    release = assemble(version, tag)
    check_release_is_clean(release)
    verify_bundled_algorithms(release, tag)
    verify_bundled_nc_files(release)
    verify_bundled_machine_files(release)
    target = archive(release, tag)
    # 中间目录占空间：发布包目录和压缩包已经有了，PyInstaller 的原始输出不再保留
    shutil.rmtree(DIST / "testsystem", ignore_errors=True)
    print()
    print(f"发布包：{target}（{size_text(target)}）")
    print(f"解压后的目录：{release.name}/")
    print("发布包不含现网数据与配置（内置 NC 与 machine_files 机器文件目录随包分发）：首次启动自己建空库，终端从 Hub 同步流程 / 产品 / 固件登记，或导入包内更新流程 JSON。")
    if tag.startswith("windows"):
        print("Windows：解压后双击「启动.bat」运行；需要开机自启就再运行「安装开机自启.bat」。")
        print("        配置文件放在解压目录下（与 testsystem 文件夹并列）：把 testsystem\\testsystem.conf.example 复制过去、改名为 testsystem.conf。")
    else:
        print("Linux：解压后执行 sudo ./install.sh 安装成 systemd 服务。")
    print("注意：PyInstaller 不能交叉打包，这个包只能在构建它的系统类型上运行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
