# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包说明（Windows / Linux 共用）：目录式打包，整个程序目录一起发布。

为什么用目录式而不是单文件：老化通道每个通道是一个子进程，单文件版每次拉起子进程都要先把程序
解压到临时目录（慢，也容易被杀软拦）；目录式直接启动。构建脚本 packaging/build.py 会调用本文件。

用法（在 PythonPro-test 目录下，先构建前端）：
    uv run --extra hardware --with pyinstaller python packaging/build.py
PyInstaller 不能交叉打包：Windows 包要在 Windows 上构建，Linux 包要在 Linux 上构建。
"""
import importlib.util
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

ROOT = Path(SPECPATH).resolve().parent
STATIC = ROOT / "src" / "testsystem" / "static"
# 两套前端构建产物都要有：index.html 是终端界面，hub.html 是主数据服务端 / 云端汇总服务的控制台
if any(not (STATIC / _name).is_file() for _name in ("index.html", "hub.html")):
    raise SystemExit(f"找不到前端构建产物（{STATIC} 下要有 index.html 和 hub.html）：请先构建前端（npm run build）")


def submodule_names(package: str) -> list[str]:
    """列出包目录下的全部子模块名，给运行时按名字动态加载的库用。

    只看磁盘上的 .py 文件、不导入这些模块：有的厂商后端（比如 python-can 的 ETAS 接口）
    一导入就去加载本机的驱动 DLL，构建机器上没装就会直接报错。
    """
    locations = importlib.util.find_spec(package).submodule_search_locations or ()
    names = set()
    for location in locations:
        for path in Path(location).rglob("*.py"):
            if path.name.startswith("__"):
                continue
            names.add(".".join([package, *path.relative_to(location).parent.parts, path.stem]))
    return sorted(names)


# 运行时按名字动态导入、静态分析找不到的模块，要显式收进来
hiddenimports = [
    # 摄像头图像算法（核心依赖，离线发布包必须内置 numpy 与 OpenCV headless 二进制）
    "numpy", "cv2",
    # Excel 模板在函数里导入的子模块；--check 自检按名字导入的驱动
    "openpyxl.styles", "openpyxl.utils", "openpyxl.worksheet.datavalidation", "et_xmlfile",
    "serial", "can", "pymodbus", "bleak", "paho.mqtt.client", "pylink",
    # 烧录后端：esptool / pyOCD 在烧录动作里才 import，顶层名要先收进来
    "esptool", "pyocd",
    # pyOCD 的 CMSIS Pack 器件支持（vendor/cmsis_pack/*.pack 里的 STM32G4 等）：pack_target 动态
    # 引用 target.family，pack 解析用 intelhex（.hex 回读校验）/ elftools（.elf 回读校验）；
    # pack_target 导入 cmsis_pack_manager（其 Python 子模块经 cffi 加载随包 .dll）
    "pyocd.target.pack", "pyocd.target.family", "intelhex", "elftools.elf.elffile",
    "cmsis_pack_manager", "cmsis_pack_manager.cmsis_pack_manager", "appdirs",
    # 整机 MakeraZ1 (USB)：pyusb + libusb_package（DLL 走下面的 collect_data_files）
    "usb", "usb.core", "usb.util", "usb.backend.libusb1", "libusb_package",
    # 烧录后端子包：flasher.py 的 LAZY_FLASHERS 注册表按字符串名字导入，
    # PyInstaller 静态分析看不到，缺了的话打包版 /api/flashers 直接 500
    "testsystem.flashers.esp", "testsystem.flashers.pyocd",
    "testsystem.flashers.forge_writer", "testsystem.flashers.flashmagic",
    "testsystem.flashers.cc2530",
    # 主数据服务端 / 云端汇总服务与终端同步：--hub、--cloud 的应用在启动器函数里才导入，
    # 静态分析看不到。两个包本身列在这里，包里的每个子模块在下面按磁盘文件自动收集
    "testsystem.hub", "testsystem.hubsync",
]
# 构建环境里 testsystem 不一定装进了解释器（比如直接用系统 Python 跑 PyInstaller）：按源码目录找包
sys.path.insert(0, str(ROOT / "src"))
for _package in ("testsystem.hub", "testsystem.hubsync"):
    # 新增模块自动带上，不用再改这个文件
    hiddenimports += submodule_names(_package)
# 下面这些包在运行时按名字动态加载子模块（uvicorn 按 "auto" 这类配置名选实现，
# python-can 和 bleak 选各厂商后端，esptool/pyocd 按芯片型号与探针类型挑子模块）：
# 构建机器上有什么就收什么（Windows 上没有 bluez，Linux 上没有 winrt）
for _package in (
    "uvicorn.loops", "uvicorn.protocols", "uvicorn.lifespan", "can.interfaces", "bleak.backends",
    "esptool.targets", "pyocd.probe", "pyocd.target.builtin", "pyocd.target.pack", "pyocd.target.family",
):
    hiddenimports += submodule_names(_package)

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT / "src")],
    # cmsis_pack_manager 经 cffi 按包目录相对路径 dlopen cmsis_pack_manager.dll（非 .pyd 扩展），
    # 默认静态分析不会收，漏收时打包版 pyOCD 认任何器件（含 STM32G4）都会在 import pack_target 时报 0x7e
    binaries=[*collect_dynamic_libs("cmsis_pack_manager")],
    datas=[
        (str(STATIC), "testsystem/static"),
        # 主数据服务端的管理页（testsystem --hub）：纯静态文件，不需要二次构建
        (str(ROOT / "src" / "testsystem" / "hub" / "static"), "testsystem/hub/static"),
        # 摄像头图像算法内置默认 profile（JSON 判据配置）：现场覆盖放在数据目录 camera_profiles/
        (str(ROOT / "src" / "testsystem" / "camera_profiles"), "testsystem/camera_profiles"),
        # 内置 NC 刀路文件：src/data/nc 与 data/nc 内容一致且 9 个全部已入 git（CI 检出也有），放 _internal 下避开发布包禁带 data 目录闸
        (str(ROOT / "src" / "data" / "nc"), "testsystem/nc"),
        # 机器文件目录（TF 卡源文件 A1SATC/A1S 与聚合固件包）：随发布包与每次在线更新包一起分发，安装后在程序内置目录读取上传
        (str(ROOT / "machine_files"), "testsystem/machine_files"),
        # 这两个包里的 DLL / 固件等不是 Python 扩展，静态分析发现不了，按数据文件收
        *collect_data_files("can", include_py_files=False),
        *collect_data_files("pylink", include_py_files=False),
        # libusb-1.0.dll：整机 USB（MakeraZ1）用的 libusb 后端，不能依赖系统安装
        *collect_data_files("libusb_package", include_py_files=False),
        # esptool 的 stub JSON（targets/stub_flasher/*/*.json）：detect_chip 只需要 Python 代码，
        # 但 run_stub 会从包目录读 JSON 上传到芯片 RAM——漏收会报 Flasher stub data is missing，
        # 表现为刚识别出 ESP32-S3 就失败；pyocd 的调试序列/SVD 数据同理作为非 .py 数据收齐
        *collect_data_files("esptool", include_py_files=False),
        *collect_data_files("pyocd", include_py_files=False),
        # reportlab 的字体与 CMap 数据（报告 PDF 归档：中文 TTF 按系统路径取，但包内置
        # 字体/度量数据被 rl_config 按包目录查找，漏收会在打包版渲染 PDF 时报错）
        *collect_data_files("reportlab", include_py_files=False),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest", "_pytest", "httpx"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="testsystem",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="testsystem",
)
