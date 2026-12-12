"""主数据服务端（Hub）与云端汇总服务（Cloud）包。

三种角色共用同一个可执行文件：

- ``testsystem``        测试终端；
- ``testsystem --hub``  厂内主数据服务端：testsystem-hub.conf、hub-data/、默认 8100 端口；
- ``testsystem --cloud`` 云端汇总服务：testsystem-cloud.conf、cloud-data/、默认 8200 端口，
  按站点分库，接收各厂 Hub 的上报（见 docs/CLOUD_HUB.md）。

它们与终端即使误用同一个数据目录，也不会互相覆盖 PID 文件；同一台电脑可以同时运行。

``testsystem-hub`` / ``testsystem-cloud`` 控制台入口只是给 ``--hub`` / ``--cloud`` 起了别名，
便于在源码/云环境直接 ``uv run testsystem-hub``。
"""
from __future__ import annotations

import os
import sys

from .. import config as root_config
from ..version import APP_VERSION

ROLE_LABELS = {"hub": "主数据服务端（Hub）", "cloud": "云端汇总服务（Cloud）"}


def main(argv: list[str] | None = None) -> None:
    """``testsystem-hub`` 入口：补齐 ``--hub`` 后交给统一启动器。"""
    _run_as("--hub", argv)


def main_cloud(argv: list[str] | None = None) -> None:
    """``testsystem-cloud`` 入口：补齐 ``--cloud`` 后交给统一启动器。"""
    _run_as("--cloud", argv)


def _run_as(flag: str, argv: list[str] | None) -> None:
    from .. import main as service_main  # 局部导入：避免包初始化时循环依赖

    arguments = list(sys.argv[1:] if argv is None else argv)
    if flag not in arguments:
        arguments.insert(0, flag)
    service_main(arguments)


def cloud_security_warnings(settings: root_config.Settings) -> list[str]:
    """云端对公网开放时的配置隐患（启动时打印、自检时提示）；没有问题返回空列表。"""
    warnings: list[str] = []
    if not settings.tls:
        warnings.append(
            "没有配置 HTTPS：账号密码与站点 token 会以明文经公网传输。正式环境请在 [server] 里配置 "
            "ssl_certfile / ssl_keyfile，或在前面放一个 HTTPS 反向代理。"
        )
    if settings.login_hints:
        warnings.append(
            "登录页的初始账号提示是开着的：公网上任何人都能看到 admin 的初始密码。"
            "请在 testsystem-cloud.conf 的 [security] 里设 login_hints = false。"
        )
    if settings.tls and not settings.secure_cookie:
        warnings.append("已启用 HTTPS 但会话 Cookie 没带 Secure 标记：建议在 [security] 里设 secure_cookie = true。")
    return warnings


def check_main(settings: root_config.Settings, role: str = "hub") -> int:
    """Hub / 云端自检：配置、数据目录、静态页与端口。返回 0 表示通过。"""
    from .. import _port_available, _probe_running_service

    from .config import console_dir, hub_static_dir  # 局部导入：这里会设置 testsystem.hub.config 包属性

    if role not in ROLE_LABELS:
        raise ValueError(f"未知的运行角色：{role!r}")
    cloud = role == "cloud"
    problems = 0
    print(f"Pilot {ROLE_LABELS[role]}自检", flush=True)
    print(f"  版本：{APP_VERSION}", flush=True)
    for line in root_config.describe(settings):
        print(f"  {line}", flush=True)
    print("检查项目", flush=True)

    def ok(message: str) -> None:
        print(f"  [通过] {message}", flush=True)

    def fail(message: str) -> None:
        nonlocal problems
        problems += 1
        print(f"  [问题] {message}", flush=True)

    def note(message: str) -> None:
        print(f"  [提示] {message}", flush=True)

    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.data_dir / f".write-check-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        ok(f"数据目录可读写：{settings.data_dir}")
    except OSError as exc:
        fail(f"数据目录不可读写：{settings.data_dir}（{exc}）")

    index_page = hub_static_dir() / "index.html"
    if index_page.is_file():
        ok(f"管理页文件 {index_page}")
    else:
        fail(f"找不到管理页文件 {index_page}：请检查安装包是否完整")

    console_page = console_dir() / "hub.html"
    if console_page.is_file():
        ok(f"控制台页面 {console_page}")
    else:
        note(f"没有找到控制台页面 {console_page}：首页会显示旧版轻量管理页，看板 / 流程编排需要前端构建产物")

    if settings.tls:
        for path in (settings.ssl_certfile, settings.ssl_keyfile):
            if path is None or not path.is_file():
                fail(f"HTTPS 证书文件不存在：{path}")
        if not problems:
            ok(f"HTTPS 证书：{settings.ssl_certfile}")
        elif not settings.secure_cookie:
            note("已启用 HTTPS，建议在 [security] 里设 secure_cookie = true")
    if cloud:
        print(f"  数据库：{settings.data_dir / 'hub.db'}（账号与站点）", flush=True)
        print(f"  站点目录：{settings.data_dir / 'sites'}", flush=True)
        for warning in cloud_security_warnings(settings):
            note(warning)
    else:
        print(f"  数据库：{settings.data_dir / 'hub.db'}", flush=True)

    if _port_available(settings.host, settings.port):
        ok(f"端口 {settings.port} 空闲，可以启动服务")
    elif _probe_running_service(settings.host, settings.port, services=("hub",), tls=settings.tls):
        note(f"端口 {settings.port} 上是本系统正在运行的服务")
    else:
        fail(f"端口 {settings.port} 已被其他程序占用，启动服务会失败")

    print("自检通过，没有发现问题。" if not problems else f"自检发现 {problems} 项问题，请按上面的提示处理。", flush=True)
    return 1 if problems else 0


__all__ = ["main", "main_cloud", "check_main", "cloud_security_warnings"]
