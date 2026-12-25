"""容器镜像（packaging/docker/）的静态检查与健康检查脚本。

本机没有 Docker：Dockerfile、排除规则、compose 文件只核对结构和关键约定（非 root 运行、数据卷、角色参数、
换行符），``docker build`` 本身要在有 Docker 的机器上跑过一次才算真正验证过。
健康检查脚本是普通 Python：这里对着真实的本机服务跑（HTTP、自带 HTTPS、服务报错、没人应答）。
"""
from __future__ import annotations

import datetime
import fnmatch
import importlib.util
import json
import re
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKER = ROOT / "packaging" / "docker"


def _dockerfile_steps(text: str) -> list[tuple[str, str]]:
    """Dockerfile → (指令名, 参数) 列表：续行并成一行，注释和空行去掉。"""
    steps = []
    for line in text.replace("\\\n", " ").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            name, _, value = stripped.partition(" ")
            steps.append((name.upper(), value.strip()))
    return steps


def _env_map(steps: list[tuple[str, str]]) -> dict[str, str]:
    """最终镜像里的环境变量：ENV 按“一个 KEY=value 接一个 KEY=value”拆开，后面覆盖前面。"""
    values: dict[str, str] = {}
    for name, value in steps:
        if name == "ENV":
            for item in value.split():
                key, _, item_value = item.partition("=")
                values[key] = item_value.strip('"')
    return values


def test_dockerfile_keeps_the_deployment_contract() -> None:
    raw = (DOCKER / "Dockerfile").read_bytes()
    assert b"\r" not in raw, "Dockerfile 必须是 LF：CRLF 会让 Linux 上的构建报错"
    steps = _dockerfile_steps(raw.decode("utf-8"))
    names = [name for name, _ in steps]
    last = dict(steps)
    args = {value.partition("=")[0]: value.partition("=")[2] for name, value in steps if name == "ARG"}

    # 最终镜像：先建专用用户 → 再切过去 → 之后才是入口；程序不以 root 运行
    user = names.index("USER")
    assert steps[user][1] != "root"
    assert any("useradd" in value and steps[user][1] in value for name, value in steps[:user] if name == "RUN")
    assert names.index("VOLUME") < user < names.index("ENTRYPOINT")

    # 数据目录挂卷；监听所有网卡（缺省只听 127.0.0.1，端口映射不进来）
    assert ("VOLUME", "/data") in steps
    environment = _env_map(steps)
    assert environment["TESTSYSTEM_DATA_DIR"] == "/data"
    assert environment["TESTSYSTEM_HOST"] == "0.0.0.0"
    assert any(name == "RUN" and "mkdir -p /data" in value and "chown" in value for name, value in steps)

    # 同一个镜像靠启动参数分角色：不带参数是主数据服务端，--cloud 是云端汇总
    assert json.loads(last["ENTRYPOINT"]) == ["testsystem"]
    assert json.loads(last["CMD"]) == ["--hub"]
    assert "testsystem-healthcheck.py" in last["HEALTHCHECK"]
    assert ("COPY", "packaging/docker/healthcheck.py /usr/local/bin/testsystem-healthcheck.py") in steps
    assert (DOCKER / "healthcheck.py").is_file()

    # 基础镜像与 uv 版本是构建参数（docker build --build-arg 可覆盖）；uv 版本号要写全
    assert args["PYTHON_IMAGE"] == "python:3.12-slim"
    assert re.fullmatch(r"\d+\.\d+\.\d+", args["UV_VERSION"])
    assert any(name == "FROM" and value.startswith("${PYTHON_IMAGE} ") for name, value in steps)

    # 前端构建产物缺了就让构建失败，而不是打出一个首页空白的镜像
    assert ("COPY", "src ./src") in steps
    assert any(name == "RUN" and "hub.html" in value and "index.html" in value for name, value in steps)


def _path_suffixes(path: str) -> list[str]:
    """path 本身和它在各级目录下的相对形式：a/b/c → a/b/c、b/c、c。"""
    parts = path.split("/")
    return ["/".join(parts[index:]) for index in range(len(parts))]


def _dockerignore_excludes(patterns: list[str], path: str) -> bool:
    """按 Docker 的规则近似判断路径是否被排除：模式匹配到路径本身或它的任一级上级目录即排除。
    不带斜杠的模式只相对仓库根目录；带 ``**/`` 的在任意深度都算。"""
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
        prefix = "/".join(parts[:depth])
        for pattern in patterns:
            pattern = pattern.strip()
            if not pattern or pattern.startswith("#"):
                continue
            pattern = pattern.strip("/")
            if pattern.startswith("**/"):
                if any(fnmatch.fnmatchcase(tail, pattern[3:]) for tail in _path_suffixes(prefix)):
                    return True
            elif fnmatch.fnmatchcase(prefix, pattern):
                return True
    return False


def test_dockerignore_keeps_build_inputs() -> None:
    raw = (DOCKER / "Dockerfile.dockerignore").read_bytes()
    assert b"\r" not in raw, "排除规则文件必须是 LF：行尾的 \\r 会让规则匹配不上"
    patterns = raw.decode("utf-8").splitlines()
    # 镜像要用到的：少了 docker build 就失败，或者打出来的是没有页面的程序
    for path in (
        "pyproject.toml", "uv.lock", "README.md", "src/testsystem/__init__.py",
        "src/testsystem/static/index.html", "src/testsystem/static/hub.html",
        "src/testsystem/static/assets/app.js", "src/testsystem/hub/static/index.html",
        "packaging/docker/healthcheck.py",
    ):
        assert not _dockerignore_excludes(patterns, path), f"{path} 被排除了，镜像会缺东西"
    for path in (
        ".git/config", ".github/workflows/ci.yml", "node_modules/vue/package.json", ".venv/pyvenv.cfg",
        "build/x/y", "dist/a.zip", "data/testsystem.db", "hub-data/hub.db", "tests/test_docker_image.py",
        "vendor/forge_writer/FTMcuForgeWriter.exe", "src/testsystem/frontend/src/App.vue",
        "src/testsystem/__pycache__/app.cpython-312.pyc", "job.log", "src/x/y.db", "src/x/.env",
    ):
        assert _dockerignore_excludes(patterns, path), f"{path} 没被排除，白送进构建上下文"

    # 这几个文件在 Linux 上被读取：必须固定按 LF 检出，换一台机器检出成 CRLF 就坏了
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    for rule in ("Dockerfile text eol=lf", "Dockerfile.dockerignore text eol=lf", "docker-compose*.yml text eol=lf"):
        assert rule in attributes, rule
    for name in ("Dockerfile.dockerignore", "docker-compose.yml", "docker-compose.two-tier.yml", "healthcheck.py"):
        assert b"\r" not in (DOCKER / name).read_bytes(), f"{name} 必须是 LF"


def test_compose_files_persist_data_and_split_roles() -> None:
    """单机（只有 Hub）与两级（Hub + 云端）两份 compose：数据都挂卷、两个角色不共用数据、启动参数分角色。"""
    yaml = pytest.importorskip("yaml", reason="解析 compose 文件需要 PyYAML（随 hardware 可选依赖安装）")
    hub_only = yaml.safe_load((DOCKER / "docker-compose.yml").read_text(encoding="utf-8"))
    two_tier = yaml.safe_load((DOCKER / "docker-compose.two-tier.yml").read_text(encoding="utf-8"))

    assert list(hub_only["services"]) == ["hub"]
    hub = hub_only["services"]["hub"]
    # UDP 8100 是终端自动发现主服务端的探测端口（与网页端口同号）；云端没有终端，不开
    hub_ports = ["8100:8100", "8100:8100/udp"]
    assert hub["command"] == ["--hub"] and hub["ports"] == hub_ports
    assert hub["environment"]["TESTSYSTEM_DATA_DIR"] == "/data"
    assert hub["environment"]["TESTSYSTEM_HOST"] == "0.0.0.0"
    assert hub["environment"]["TESTSYSTEM_PORT"] == "8100"
    # 登录页的初始账号提示必须关闭（系统缺省已关，容器环境变量再显式锁定为 false）
    assert hub["environment"]["TESTSYSTEM_LOGIN_HINTS"] == "false"
    assert hub["restart"] == "unless-stopped"
    # 构建上下文是仓库根目录：Dockerfile 里的 COPY pyproject.toml / COPY src 都从那里取
    assert (DOCKER / hub["build"]["context"] / "pyproject.toml").is_file()
    assert (DOCKER / hub["build"]["context"] / hub["build"]["dockerfile"]).is_file()
    data_volumes = [volume.split(":", 1)[0] for volume in hub["volumes"] if volume.endswith(":/data")]
    assert data_volumes == ["testsystem-hub"] and "testsystem-hub" in hub_only["volumes"]

    assert set(two_tier["services"]) == {"hub", "cloud"}
    cloud = two_tier["services"]["cloud"]
    assert cloud["command"] == ["--cloud"] and cloud["ports"] == ["8200:8200"]
    assert cloud["environment"]["TESTSYSTEM_DATA_DIR"] == "/data"
    assert cloud["environment"]["TESTSYSTEM_PORT"] == "8200"
    # 两级用同一个镜像（hub 段构建）；两个角色各用各的数据卷，共用会把中心库搅在一起
    assert cloud["image"] == two_tier["services"]["hub"]["image"] == hub["image"]
    assert two_tier["services"]["hub"]["ports"] == hub_ports
    assert "build" not in cloud
    hub_volume = next(volume for volume in two_tier["services"]["hub"]["volumes"] if volume.endswith(":/data"))
    cloud_volume = next(volume for volume in cloud["volumes"] if volume.endswith(":/data"))
    assert hub_volume != cloud_volume
    assert {hub_volume.split(":")[0], cloud_volume.split(":")[0]} == set(two_tier["volumes"])


@pytest.fixture(scope="module")
def healthcheck() -> ModuleType:
    """按文件路径导入容器健康检查脚本：它装在镜像的 /usr/local/bin 下，不是一个包。"""
    spec = importlib.util.spec_from_file_location("ts_healthcheck", DOCKER / "healthcheck.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _serve(status: int, tls: ssl.SSLContext | None = None) -> tuple[ThreadingHTTPServer, list[str]]:
    """起一个只应答 /api/health 的本机服务；``tls`` 给了就说 HTTPS。返回服务和它收到的路径。"""
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        # 握手放到各连接工作线程里做（do_handshake_on_connect=False），避免健康检查先发的明文 HTTP 探测
        # 在 serve_forever 的 accept 里阻塞握手、拖慢随后的 HTTPS 回退；明文探测导致的握手报错静默忽略
        server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        server.handle_error = lambda _request, _addr: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def _self_signed(tmp_path: Path) -> ssl.SSLContext:
    """临时自签证书的 TLS 服务端配置（模拟“程序自带 HTTPS”的部署）。"""
    x509 = pytest.importorskip("cryptography.x509", reason="生成自签证书需要 cryptography（随 esptool 安装）")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "localhost")])
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(moment)
        .not_valid_after(moment + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_file), str(key_file))
    return context


def test_healthcheck_port_follows_env_then_role(healthcheck: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TESTSYSTEM_PORT", raising=False)
    monkeypatch.setattr(healthcheck, "_cloud_role", lambda: False)
    assert healthcheck._port() == 8100, "没给端口、也不是云端角色：按主数据服务端的默认端口"
    monkeypatch.setattr(healthcheck, "_cloud_role", lambda: True)
    assert healthcheck._port() == 8200
    monkeypatch.setenv("TESTSYSTEM_PORT", "9000")
    assert healthcheck._port() == 9000
    monkeypatch.setenv("TESTSYSTEM_PORT", "abc")
    assert healthcheck._port() == 8200, "环境变量不是数字：退回角色的默认端口"


def test_healthcheck_probes_http_service(healthcheck: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """对着真实服务跑：正常 → 0；没人应答 → 1；服务报错 → 1。"""
    server, seen = _serve(200)
    try:
        monkeypatch.setenv("TESTSYSTEM_PORT", str(server.server_address[1]))
        # 给了端口就不该再去翻进程列表认角色
        monkeypatch.setattr(healthcheck, "_cloud_role", lambda: pytest.fail("有 TESTSYSTEM_PORT 时不该判断角色"))
        assert healthcheck.main() == 0
        assert seen == ["/api/health"]
    finally:
        server.shutdown()
        server.server_close()
    assert healthcheck.main() == 1
    assert "没有应答" in capsys.readouterr().err

    broken, _seen = _serve(503)
    try:
        monkeypatch.setenv("TESTSYSTEM_PORT", str(broken.server_address[1]))
        assert healthcheck.main() == 1
        assert "HTTP 503" in capsys.readouterr().err
    finally:
        broken.shutdown()
        broken.server_close()


def test_healthcheck_falls_back_to_https(healthcheck: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """程序自带 HTTPS 时同一个端口说的是 TLS：按 HTTP 连不上要再按 HTTPS 试，而不是直接判成不健康。"""
    server, seen = _serve(200, tls=_self_signed(tmp_path))
    try:
        # 测试本机 TLS 服务给足超时预算（Windows CI 高负载下回环握手偶发超过生产 healthcheck 的 2s）
        monkeypatch.setattr(healthcheck, "_TIMEOUT_SECONDS", 10)
        monkeypatch.setenv("TESTSYSTEM_PORT", str(server.server_address[1]))
        assert healthcheck.main() == 0
        assert "/api/health" in seen
    finally:
        server.shutdown()
        server.server_close()
