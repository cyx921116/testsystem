# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包说明（Windows / Linux 共用）：目录式打包，整个程序目录一起发布。

为什么用目录式而不是单文件：老化通道每个通道是一个子进程，单文件版每次拉起子进程都要先把程序
解压到临时目录（慢，也容易被杀软拦）；目录式直接启动。构建脚本 packaging/build.py 会调用本文件。

用法（在 PythonPro-test 目录下，先构建前端）：
    uv run --extra hardware --with pyinstaller python packaging/build.py
PyInstaller 不能交叉打包：Windows 包要在 Windows 上构建，Linux 包要在 Linux 上构建。
"""
import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve().parent
STATIC = ROOT / "src" / "testsystem" / "static"
if not (STATIC / "index.html").is_file():
    raise SystemExit(f"找不到前端构建产物 {STATIC / 'index.html'}：请先构建前端（npm run build）")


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
    # Excel 模板在函数里导入的子模块；--check 自检按名字导入的驱动
    "openpyxl.styles", "openpyxl.utils", "openpyxl.worksheet.datavalidation", "et_xmlfile",
    "serial", "can", "pymodbus", "bleak", "paho.mqtt.client", "pylink",
    # 烧录后端：esptool / pyOCD 在烧录动作里才 import，顶层名要先收进来
    "esptool", "pyocd",
    # 整机 MakeraZ1 (USB)：pyusb + libusb_package（DLL 走下面的 collect_data_files）
    "usb", "usb.core", "usb.util", "usb.backend.libusb1", "libusb_package",
    # 烧录后端子包：flasher.py 的 LAZY_FLASHERS 注册表按字符串名字导入，
    # PyInstaller 静态分析看不到，缺了的话打包版 /api/flashers 直接 500
    "testsystem.flashers.esp", "testsystem.flashers.pyocd",
    "testsystem.flashers.forge_writer", "testsystem.flashers.flashmagic",
    "testsystem.flashers.cc2530",
]
# 下面这些包在运行时按名字动态加载子模块（uvicorn 按 "auto" 这类配置名选实现，
# python-can 和 bleak 选各厂商后端，esptool/pyocd 按芯片型号与探针类型挑子模块）：
# 构建机器上有什么就收什么（Windows 上没有 bluez，Linux 上没有 winrt）
for _package in (
    "uvicorn.loops", "uvicorn.protocols", "uvicorn.lifespan", "can.interfaces", "bleak.backends",
    "esptool.targets", "pyocd.probe", "pyocd.target.builtin",
):
    hiddenimports += submodule_names(_package)

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=[
        (str(STATIC), "testsystem/static"),
        # 这两个包里的 DLL / 固件等不是 Python 扩展，静态分析发现不了，按数据文件收
        *collect_data_files("can", include_py_files=False),
        *collect_data_files("pylink", include_py_files=False),
        # libusb-1.0.dll：整机 USB（MakeraZ1）用的 libusb 后端，不能依赖系统安装
        *collect_data_files("libusb_package", include_py_files=False),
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
