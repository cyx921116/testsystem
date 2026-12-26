"""构建发布包：PyInstaller 目录式打包 + 各平台的部署脚本，产出一个压缩包。

用法（在 PythonPro-test 目录下；PyInstaller 不写进项目依赖，用 uv 的临时环境带上）：
    uv run --extra hardware --with pyinstaller python packaging/build.py
    uv run --extra hardware --with pyinstaller python packaging/build.py --allow-stale-frontend   # 前端源码比构建产物新时也照常打包
    uv run --extra hardware --with pyinstaller python packaging/build.py --skip-build             # 不重新打包，只把已有的 dist/testsystem 组装成发布包
    uv run --extra hardware --with pyinstaller python packaging/build.py --with-data              # 把 src/data（数据库+固件仓）装进发布包
    uv run --extra hardware --with pyinstaller python packaging/build.py --data-dir D:/path/data      # 指定现网数据目录（隐含 --with-data）
    python packaging/build.py --inject-data dist/testsystem-0.8.0-windows-x64.zip      # 把现网数据注进 CI 已打好的发布包（zip / tar.gz 都行）

--extra hardware 不能省：发布包要带上全部硬件驱动（串口、CAN、Modbus、蓝牙、MQTT、J-Link），缺了构建脚本会直接报错。
先构建前端（仓库根目录 npm run build），再运行本脚本。

产物（dist/ 下）：
    Windows：testsystem-<版本>-windows-x64.zip
    Linux：  testsystem-<版本>-linux-x64.tar.gz
PyInstaller 不能交叉打包：在哪个系统上构建，得到的就用哪个系统的包。
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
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
WINDOWS_SCRIPTS = (
    "启动.bat", "启动主服务端.bat", "启动云端服务.bat", "安装开机自启.bat", "取消开机自启.bat",
    "启动主服务端常驻.bat", "安装Hub开机自启.bat", "取消Hub开机自启.bat", "配置Hub防火墙端口.bat", "选择本机工站.bat",
)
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


#: 数据目录里不进发布包的运行期文件（SQLite 日志/共享内存、进程 pid）
_DATA_RUNTIME_FILES = {"testsystem.db-wal", "testsystem.db-shm", "testsystem.pid"}


#: 发版包脱敏时清掉的设置键：会话签名密钥（服务每次启动都会重新生成，包里那份留着也是纯风险）
_SANITIZED_SETTINGS = ("auth_secret",)


def _stage_data_dir(source: Path, sanitize: bool = False) -> Path:
    """把现网数据目录做成一致性快照，返回快照目录。

    数据库用 SQLite 的 backup API 做一致性快照——服务可能正开着，直接拷文件可能拿到
    半截事务（WAL 里已提交的内容不一定在主文件里）。固件仓 firmware/、backups/、logs/
    原样拷贝；跳过 pid 与 SQLite 运行期文件。装进发布包（copy_data_dir）和往 CI 出的
    发布包里补数据（inject_data）共用这一步。

    sanitize=True 时在快照上做发版脱敏：清空 users 表（密码哈希不随包分发）与会话
    签名密钥。服务启动时 initialize() 会用 INSERT OR IGNORE 重建默认账号
    （admin/admin123、operator/operator123，可用 TESTSYSTEM_ADMIN_PASSWORD /
    TESTSYSTEM_OPERATOR_PASSWORD 环境变量覆盖初始密码）并重新生成会话密钥——
    解压首启等于全新库的状态，只带了流程、固件登记等业务数据。
    """
    if not source.is_dir():
        raise SystemExit(f"找不到数据目录：{source}（用 --data-dir 指定现网 data 目录）")
    staging = Path(tempfile.mkdtemp(prefix="testsystem-data-"))
    target = staging / "data"
    target.mkdir()
    db_source = source / "testsystem.db"
    if db_source.is_file():
        source_conn = sqlite3.connect(str(db_source))
        target_conn = sqlite3.connect(str(target / "testsystem.db"))
        try:
            with target_conn:
                source_conn.backup(target_conn)  # 一致性快照：服务在跑也能拿到完整的事务边界
            if sanitize:
                tables = {row[0] for row in target_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                with target_conn:
                    if "users" in tables:
                        target_conn.execute("DELETE FROM users")
                    if "settings" in tables:
                        for key in _SANITIZED_SETTINGS:
                            target_conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        finally:
            source_conn.close()
            target_conn.close()
    for item in source.iterdir():
        if item.name in _DATA_RUNTIME_FILES or item.name == "testsystem.db":
            continue
        if item.is_dir():
            shutil.copytree(item, target / item.name)
        else:
            shutil.copy2(item, target / item.name)
    if sanitize:
        print("==> 已脱敏：账号（含密码哈希）与会话签名密钥不进包；首启自动重建 admin/operator 默认账号")
    return target


def copy_data_dir(release: Path, source: Path) -> None:
    """把现网数据目录（数据库 + 固件仓 + 备份等）装进发布包，开箱即用带着当前配置。"""
    staged = _stage_data_dir(source)
    target = release / "testsystem" / "data"
    if target.exists():
        _rmtree_force(target)
    shutil.copytree(staged, target)
    shutil.rmtree(staged.parent, ignore_errors=True)
    print(f"==> 已带入数据目录：{source} → {target.relative_to(release)}")
    print("    注意：数据里有账号密码哈希、MES 密钥等敏感配置，这个包不要外发。")


def _top_dir_of(archive: Path) -> str:
    """发布包的顶层目录名（testsystem-<版本>-<平台>）：zip 看第一个条目，tar 看第一个成员。"""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
            if not names:
                raise SystemExit(f"发布包是空的：{archive}")
            return names[0].split("/")[0]
    with tarfile.open(archive, "r:*") as bundle:
        for member in bundle:
            return member.name.split("/")[0]
    raise SystemExit(f"发布包是空的：{archive}")


def _inject_zip(archive: Path, data_prefix: str, staged: Path) -> None:
    """zip 版注入：剥掉包里已有的 testsystem/data/ 条目，补上快照，重写回原文件。"""
    temp = archive.with_name(archive.name + ".tmp")
    with zipfile.ZipFile(archive) as original, zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as bundle:
        for info in original.infolist():
            if info.filename.startswith(data_prefix):
                continue
            bundle.writestr(info, original.read(info.filename))
        for path in sorted(staged.rglob("*")):
            if path.is_file():
                bundle.write(path, data_prefix + path.relative_to(staged).as_posix())
    temp.replace(archive)


def _inject_tar(archive: Path, data_prefix: str, staged: Path) -> None:
    """tar.gz 版注入：同 zip，新条目按 archive() 的口径归一化（目录 755 / 文件 644，属主 root）。"""
    temp = archive.with_name(archive.name + ".tmp")
    with tarfile.open(archive, "r:gz") as original, tarfile.open(temp, "w:gz") as bundle:
        for member in original:
            if member.name.startswith(data_prefix):
                continue
            bundle.addfile(member, original.extractfile(member) if member.isfile() else None)
        for path in sorted(staged.rglob("*")):
            arcname = data_prefix + path.relative_to(staged).as_posix()
            info = tarfile.TarInfo(arcname + ("/" if path.is_dir() else ""))
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = int(path.stat().st_mtime)
            if path.is_dir():
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                bundle.addfile(info)
            else:
                info.size = path.stat().st_size
                info.mode = 0o644
                with path.open("rb") as handle:
                    bundle.addfile(info, handle)
    temp.replace(archive)


def inject_data(archive: Path, source: Path, *, sanitize: bool = True) -> Path:
    """把现网数据目录注进一个已打好的发布包（CI 出的 zip / tar.gz），原包覆盖后返回。

    包内 testsystem/data/ 整目录替换为一致性快照（数据库 + 固件仓 + 备份 + 日志）——
    打包版主程序启动时默认就用程序目录下的 data/，解压即带着现网数据开箱启动。
    CI 的 runner 上没有现网数据，发版流程是：CI 出基础包挂 Release → 本地跑本函数注入 →
    把注入后的包传回 Release（见 docs/CI_CD.md 发版步骤）。

    默认 sanitize=True：账号（含密码哈希）与会话签名密钥不进包，首启重建默认账号；
    --keep-credentials 关掉（比如内部分发、想连账号一起带）。
    """
    if not archive.is_file():
        raise SystemExit(f"找不到发布包：{archive}（--inject-data 要指向已打好的 zip / tar.gz）")
    if archive.suffix == ".zip":
        top, injector = _top_dir_of(archive), _inject_zip
    elif archive.name.endswith(".tar.gz"):
        top, injector = _top_dir_of(archive), _inject_tar
    else:
        raise SystemExit(f"不认识的发布包格式：{archive.name}（要 .zip 或 .tar.gz）")
    data_prefix = f"{top}/testsystem/data/"
    program_prefix = f"{top}/testsystem/"
    staged = _stage_data_dir(source, sanitize=sanitize)
    try:
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as probe:
                if not any(name.startswith(program_prefix) for name in probe.namelist()):
                    raise SystemExit(f"{archive.name} 里没有 {program_prefix}，不像本项目的发布包")
        else:
            with tarfile.open(archive, "r:*") as probe:
                if not any(member.name.startswith(program_prefix) for member in probe):
                    raise SystemExit(f"{archive.name} 里没有 {program_prefix}，不像本项目的发布包")
        injector(archive, data_prefix, staged)
    finally:
        shutil.rmtree(staged.parent, ignore_errors=True)
    print(f"==> 已把数据目录注进发布包：{source} → {archive.name} 的 {data_prefix}")
    print("    注意：数据里有账号密码哈希、MES 密钥等敏感配置，注入后的包不要外发。")
    return archive


def _build_clean_hub_bundle(
    term_db_path: Path, term_fw_dir: Path | None = None
) -> tuple[bytes, dict[str, bytes], dict[str, dict[str, int]]]:
    """从终端种子库生成干净 Hub 主库、Hub 固件 blob 映射与主数据 Hub revision 对照。

    - 主数据：启用的产品/工站与未删除流程 + 终端固件清单里的固件版本（写文件进 Hub 固件仓再 apply 元数据）；
    - 开启开放自助接入与自动发现；不写 Hub users / auth_secret（首启 initialize 重建控制台账号与密钥）；
    - 终端登录账号 ``terminal_accounts`` 由 ``initialize`` 预置 admin/operator（revision=0，不占主数据变更号）。
    """
    src_dir = str(ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    import hashlib
    import json as _json

    from testsystem.flasher import DEFAULT_FIRMWARE_COMPONENTS
    from testsystem.hub import enrollment
    from testsystem.hub.context import HubContext
    from testsystem.hub.database import HubDatabase
    from testsystem.hub.storage import ArtifactStorage
    from testsystem.hubsync import master as hm

    staging = Path(tempfile.mkdtemp(prefix="hub-clean-seed-"))
    try:
        hub_db = staging / "hub.db"
        hdb = HubDatabase(hub_db)
        hdb.initialize()
        hdb.save_setting("firmware_components", list(DEFAULT_FIRMWARE_COMPONENTS))
        ctx = HubContext(
            hdb, ArtifactStorage(staging / "artifacts"), role="hub",
            firmware_root=staging / "firmware", update_root=staging / "updates",
        )
        term = sqlite3.connect(f"file:{term_db_path.resolve()}?mode=ro", uri=True)
        term.row_factory = sqlite3.Row
        try:
            products = term.execute("SELECT * FROM mes_products WHERE enabled = 1 ORDER BY code").fetchall()
            stations = term.execute("SELECT * FROM mes_stations WHERE enabled = 1 ORDER BY code").fetchall()
            flows = term.execute("SELECT * FROM scripts WHERE deleted_at IS NULL ORDER BY id").fetchall()
        finally:
            term.close()
        for row in products:
            ctx.apply(hdb, "product", row["code"], "upsert", hm._product_payload(row), base_revision=0, actor="release-seed")
        for row in stations:
            ctx.apply(hdb, "station", row["code"], "upsert", hm._station_payload(row), base_revision=0, actor="release-seed")
        for row in flows:
            ctx.apply(hdb, "flow", row["uid"], "upsert", hm._flow_payload(row), base_revision=0, actor="release-seed")

        hub_blobs: dict[str, bytes] = {}
        fw_dir = Path(term_fw_dir) if term_fw_dir is not None else None
        if fw_dir is not None and (fw_dir / "firmware.json").is_file():
            manifest = _json.loads((fw_dir / "firmware.json").read_text(encoding="utf-8"))
            if isinstance(manifest, list):
                items = sorted(manifest, key=lambda item: (1 if item.get("active") else 0, str(item.get("name") or "")))
                for item in items:
                    if not isinstance(item, dict) or not item.get("name") or not item.get("stored_name"):
                        continue
                    blob_src = fw_dir / "blobs" / str(item["stored_name"])
                    if not blob_src.is_file():
                        continue
                    blob_bytes = blob_src.read_bytes()
                    sha256 = str(item.get("sha256") or hashlib.sha256(blob_bytes).hexdigest()).lower()
                    if hashlib.sha256(blob_bytes).hexdigest() != sha256:
                        continue
                    store_path = ctx.firmware.path_for(sha256)
                    store_path.parent.mkdir(parents=True, exist_ok=True)
                    if not store_path.exists():
                        store_path.write_bytes(blob_bytes)
                    hub_blobs[sha256] = blob_bytes
                    name = str(item["name"])
                    cur = hdb.one("SELECT COALESCE(MAX(revision), 0) AS r FROM firmware WHERE name = ?", (name,))
                    ctx.apply(
                        hdb, "firmware", name, "upsert",
                        {
                            "version": str(item.get("version") or ""),
                            "product_model": str(item.get("product_model") or ""),
                            "component": str(item.get("component") or ""),
                            "description": str(item.get("description") or ""),
                            "size": len(blob_bytes),
                            "sha256": sha256,
                            "set_active": bool(item.get("active", True)),
                            "updated_at": str(item.get("registered_at") or ""),
                        },
                        int(cur["r"]),
                        actor="release-seed",
                    )
        hdb.save_setting("firmware_components", list(DEFAULT_FIRMWARE_COMPONENTS))
        enrollment.save_settings(hdb, mode="open", discovery=True)
        hdb.execute("DELETE FROM users")
        hdb.execute("DELETE FROM settings WHERE key = 'auth_secret'")

        rev_maps = {
            "flow": {str(r["uid"]): int(r["revision"]) for r in hdb.all("SELECT uid, revision FROM flows WHERE deleted_at IS NULL")},
            "product": {str(r["code"]): int(r["revision"]) for r in hdb.all("SELECT code, revision FROM products WHERE deleted_at IS NULL")},
            "station": {str(r["code"]): int(r["revision"]) for r in hdb.all("SELECT code, revision FROM stations WHERE deleted_at IS NULL")},
        }

        raw = sqlite3.connect(str(hub_db))
        try:
            raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            raw.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(hub_db) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        data = hub_db.read_bytes()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return data, hub_blobs, rev_maps


def _align_terminal_seed_for_hub(term_db_copy: Path, rev_maps: dict[str, dict[str, int]]) -> bytes:
    """把包内终端种子库与预置 Hub 对齐：清旧发件箱与同步游标、本地行标记 synced 并对齐 hub_revision。

    终端首次接上 Hub 时从游标 0 拉全量 changes 与账号快照做幂等覆盖对齐，但不会拿种子库的旧
    sync_outbox 快照去反向覆盖 Hub 主数据。
    """
    conn = sqlite3.connect(str(term_db_copy))
    try:
        with conn:
            for table, key_col, mapping in (
                ("scripts", "uid", rev_maps.get("flow") or {}),
                ("mes_products", "code", rev_maps.get("product") or {}),
                ("mes_stations", "code", rev_maps.get("station") or {}),
            ):
                cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if "hub_revision" not in cols:
                    continue
                for key, rev in mapping.items():
                    conn.execute(
                        f"UPDATE {table} SET hub_revision = ?, sync_state = 'synced' WHERE {key_col} = ?",
                        (int(rev), key),
                    )
            for table in ("sync_outbox", "sync_conflicts", "sync_errors", "sync_state", "sync_firmware", "sync_waiting"):
                exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                if exists:
                    conn.execute(f"DELETE FROM {table}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        Path(str(term_db_copy) + suffix).unlink(missing_ok=True)
    return term_db_copy.read_bytes()


def _build_clean_hub_db_bytes(term_db_path: Path) -> bytes:
    """兼容包装：只取干净 hub.db 字节（实现见 ``_build_clean_hub_bundle``）。"""
    data, _blobs, _revs = _build_clean_hub_bundle(term_db_path, Path(term_db_path).parent / "firmware")
    return data


def _lf_bytes(path: Path) -> bytes:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")


def inject_line_deploy(archive: Path, config_dir: Path | None = None, *, term_db_path: Path | None = None) -> Path:
    """给已打好/注入过终端数据的发布包（.zip / .tar.gz）补入干净 Hub 主库、Hub 固件仓与产线预置配置。

    默认从目标压缩包内已注入的终端库与终端固件仓提取，保证 Hub 与终端开箱同源；同时把包内终端库
    的 hub_revision 对齐并清空旧 sync_outbox / 同步游标，避免首连反推旧快照。幂等可重复执行。
    """
    archive = archive.expanduser().resolve()
    cfg = config_dir or (ROOT / "packaging" / "line-config")
    if not archive.is_file():
        raise SystemExit(f"找不到发布包：{archive}")
    if not cfg.is_dir():
        raise SystemExit(f"找不到产线配置目录：{cfg}")
    top = _top_dir_of(archive)
    hub_prefix = f"{top}/testsystem/hub-data/"
    hub_bytes: bytes
    hub_blobs: dict[str, bytes]
    rev_maps: dict[str, dict[str, int]]
    extra_term_files: dict[str, bytes] = {}

    if term_db_path is not None:
        fw_dir = Path(term_db_path).parent / "firmware"
        hub_bytes, hub_blobs, rev_maps = _build_clean_hub_bundle(Path(term_db_path), fw_dir)
    else:
        member_name = f"{top}/testsystem/data/testsystem.db"
        fw_arc_prefix = f"{top}/testsystem/data/firmware/"
        staging_root = Path(tempfile.mkdtemp(prefix="hub-term-src-"))
        try:
            staging_data = staging_root / "data"
            (staging_data / "firmware" / "blobs").mkdir(parents=True, exist_ok=True)
            if archive.suffix == ".zip":
                with zipfile.ZipFile(archive) as original:
                    staging_term = staging_data / "testsystem.db"
                    staging_term.write_bytes(original.read(member_name))
                    for name in original.namelist():
                        if name.startswith(fw_arc_prefix) and not name.endswith("/"):
                            rel = name[len(fw_arc_prefix):]
                            if ".." in rel.split("/"):
                                continue
                            target = staging_data / "firmware" / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(original.read(name))
            else:
                with tarfile.open(archive, "r:*") as original:
                    staging_term = staging_data / "testsystem.db"
                    staging_term.write_bytes(original.extractfile(member_name).read())
                    for m in original.getmembers():
                        mname = m.name.rstrip("/")
                        if m.isfile() and mname.startswith(fw_arc_prefix):
                            rel = mname[len(fw_arc_prefix):]
                            if ".." in rel.split("/"):
                                continue
                            target = staging_data / "firmware" / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            src_f = original.extractfile(m)
                            target.write_bytes(src_f.read() if src_f is not None else b"")
            fw_dir = staging_data / "firmware"
            hub_bytes, hub_blobs, rev_maps = _build_clean_hub_bundle(staging_term, fw_dir)
            aligned_bytes = _align_terminal_seed_for_hub(staging_term, rev_maps)
            extra_term_files[f"{top}/testsystem/data/testsystem.db"] = aligned_bytes
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    files: dict[str, bytes] = {
        f"{top}/testsystem/hub-data/hub.db": hub_bytes,
        f"{top}/testsystem/testsystem-hub.conf": _lf_bytes(cfg / "testsystem-hub.conf"),
        f"{top}/testsystem/testsystem.conf": _lf_bytes(cfg / "testsystem-001.conf"),
        **extra_term_files,
    }
    for path in sorted(cfg.glob("testsystem-*.conf")):
        if path.name != "testsystem-hub.conf":
            files[f"{top}/station-config/{path.name}"] = _lf_bytes(path)
    for sha256 in sorted(hub_blobs):
        files[f"{hub_prefix}firmware/{sha256}"] = hub_blobs[sha256]

    temp = archive.with_name(archive.name + ".tmp")
    try:
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as original, zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as bundle:
                for info in original.infolist():
                    name = info.filename
                    if name in files or name.startswith(hub_prefix):
                        continue
                    bundle.writestr(info, original.read(info.filename))
                for arcname, data in files.items():
                    zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
                    zi.external_attr = (0o644 & 0xFFFF) << 16
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    bundle.writestr(zi, data)
        elif archive.name.endswith(".tar.gz"):
            with tarfile.open(archive, "r:*") as original, tarfile.open(temp, "w:gz") as bundle:
                for member in original.getmembers():
                    name = member.name.rstrip("/")
                    if name in files or name.startswith(hub_prefix):
                        continue
                    bundle.addfile(member, original.extractfile(member) if member.isfile() else None)
                for arcname, data in files.items():
                    info = tarfile.TarInfo(arcname)
                    info.size = len(data)
                    info.mode = 0o644
                    info.mtime = 0
                    bundle.addfile(info, io.BytesIO(data))
        else:
            raise SystemExit(f"不支持的发布包格式：{archive}")
        temp.replace(archive)
    finally:
        temp.unlink(missing_ok=True)
    print(f"==> 已注入干净 Hub 主数据库与产线预置配置 → {archive.name}")
    return archive


def assemble(version: str, tag: str) -> Path:
    """把 PyInstaller 的输出和部署脚本组装成 dist/testsystem-<版本>-<平台>/，返回这个目录。"""
    program = DIST / "testsystem"
    built_executable = program / ("testsystem.exe" if tag.startswith("windows") else "testsystem")
    if not built_executable.is_file():
        raise SystemExit(f"找不到 {built_executable}：PyInstaller 没有产出程序目录，请看上面的打包输出")
    # 随包附带的说明：终端部署步骤（DEPLOY）、主数据服务端的部署与操作（HUB_DEPLOY、HUB_CONSOLE）、云端汇总（CLOUD_HUB）
    bundled_docs = ("DEPLOY.md", "HUB_DEPLOY.md", "CLOUD_HUB.md", "HUB_CONSOLE.md")
    for name in bundled_docs:
        if not (ROOT / "docs" / name).is_file():
            raise SystemExit(f"找不到 docs/{name}：发布包里要附带部署说明")

    release = DIST / f"testsystem-{version}-{tag}"
    if release.exists():
        # 上次包里的 vendor 工具可能带只读属性（厂商文件原样拷贝）：遇到删不动的先清只读位再删
        _rmtree_force(release)
    shutil.copytree(program, release / "testsystem")
    # 配置示例放在程序旁边：改名为 testsystem.conf / testsystem-hub.conf / testsystem-cloud.conf 就会生效
    for name in ("testsystem.conf.example", "testsystem-hub.conf.example", "testsystem-cloud.conf.example"):
        copy_text(PACKAGING / name, release / "testsystem" / name, "\n")
    for name in bundled_docs:
        shutil.copy2(ROOT / "docs" / name, release / name)
    copy_vendor_tool(release, tag)
    copy_vendor_installers(release, tag)
    if tag.startswith("windows"):
        for name in WINDOWS_SCRIPTS:
            copy_text(PACKAGING / "windows" / name, release / name, "\r\n", encoding="gbk")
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


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Pilot 生产测试系统的发布包")
    parser.add_argument("--allow-stale-frontend", action="store_true", help="前端源码比构建产物新时也照常打包")
    parser.add_argument("--skip-build", action="store_true", help="不运行 PyInstaller，只把已有的 dist/testsystem 组装成发布包")
    parser.add_argument("--with-data", action="store_true",
                        help="把现网数据目录（默认 src/data：数据库、固件仓、备份、日志）装进发布包")
    parser.add_argument("--data-dir", default="",
                        help="现网数据目录（默认 src/data；指定后隐含 --with-data）")
    parser.add_argument("--inject-data", default="",
                        help="把现网数据目录注进一个已打好的发布包（zip / tar.gz，CI 出的包），原包覆盖；不重新打包。"
                             "默认脱敏：账号（密码哈希）与会话密钥不进包，首启自动重建默认账号")
    parser.add_argument("--keep-credentials", action="store_true",
                        help="--inject-data 时保留账号与会话密钥（默认脱敏；仅限确实要连账号一起分发的场合）")
    parser.add_argument("--line-deploy", default="",
                        help="给已打好/注入过数据的发布包（zip / tar.gz）补入干净 Hub 主库 hub.db 与产线预置配置文件")
    parser.add_argument("--line-config-dir", default="",
                        help="--line-deploy 的配置目录（默认 packaging/line-config）")
    arguments = parser.parse_args()

    if arguments.line_deploy:
        cfg_dir = Path(arguments.line_config_dir).expanduser() if arguments.line_config_dir else None
        target = inject_line_deploy(Path(arguments.line_deploy).expanduser(), cfg_dir)
        print(f"产线配置已就绪：{target}（{size_text(target)}）")
        return 0

    # 注入模式：不重新打包、不看前端新鲜度，把现网数据补进 CI 出的基础包就结束
    if arguments.inject_data:
        source_data = Path(arguments.data_dir).expanduser() if arguments.data_dir else ROOT / "src" / "data"
        if not source_data.is_absolute():
            source_data = (ROOT / source_data).resolve()
        target = inject_data(Path(arguments.inject_data).expanduser(), source_data,
                             sanitize=not arguments.keep_credentials)
        print()
        print(f"发布包（已注入数据）：{target}（{size_text(target)}）")
        print("包内数据位置：testsystem/data/（打包版主程序启动时默认的数据目录），解压即带着现网数据启动。")
        if arguments.keep_credentials:
            print("注意：账号（密码哈希）与会话密钥按 --keep-credentials 保留在包里，这个包不要外发。")
        return 0

    version, tag = app_version(), platform_tag()
    check_frontend(arguments.allow_stale_frontend)
    DIST.mkdir(exist_ok=True)
    if not arguments.skip_build:
        run_pyinstaller(tag)
    release = assemble(version, tag)
    if arguments.with_data or arguments.data_dir:
        source_data = Path(arguments.data_dir).expanduser() if arguments.data_dir else ROOT / "src" / "data"
        if not source_data.is_absolute():
            source_data = (ROOT / source_data).resolve()
        copy_data_dir(release, source_data)
    target = archive(release, tag)
    # 中间目录占空间：发布包目录和压缩包已经有了，PyInstaller 的原始输出不再保留
    shutil.rmtree(DIST / "testsystem", ignore_errors=True)
    print()
    print(f"发布包：{target}（{size_text(target)}）")
    print(f"解压后的目录：{release.name}/")
    if arguments.with_data or arguments.data_dir:
        print(f"数据目录：{release.name}/testsystem/data/（直接双击启动即可带着当前配置）")
    if tag.startswith("windows"):
        print("Windows：解压后双击「启动.bat」运行；需要开机自启就再运行「安装开机自启.bat」。")
    else:
        print("Linux：解压后执行 sudo ./install.sh 安装成 systemd 服务。")
    print("注意：PyInstaller 不能交叉打包，这个包只能在构建它的系统类型上运行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
