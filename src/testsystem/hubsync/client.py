"""终端 → Hub 的 HTTP 客户端（urllib，无额外依赖）。

- 只允许 http/https；拒绝跟随 3xx（防止 POST 被改写成无请求体的 GET）；
- 统一 JSON 编解码、Bearer token、超时与错误分类；
- 409 由调用方按“冲突”处理，其余非 2xx 视为失败并带出服务端 detail，便于页面显示。

同一个客户端被推送、拉取、数据上行、心跳几个线程共用（每次请求各建一条连接，不共享连接状态）。
token 可以是空的：还没接入的终端用它调 ``enroll`` 自助登记（见 hubsync/manager.py）。
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import shutil
import ssl
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, urlencode, urljoin

from ..utils import json_dumps
from ..version import APP_VERSION

#: 单次 JSON 响应的读取上限（上行包最大 64 MB）
MAX_BODY_BYTES = 64 * 1024 * 1024
#: 长轮询最长挂起秒数（与 Hub 的上限一致）
MAX_WAIT_S = 60.0
#: 固件下载：每次从网络读多少、套接字超时放宽到多少（大文件在慢网络上要传很久）
_DOWNLOAD_CHUNK = 1024 * 1024
_DOWNLOAD_TIMEOUT_S = 60.0
#: 清单没登记大小时的下载上限（与 Hub 的单文件上限一致）
MAX_FIRMWARE_BYTES = 512 * 1024 * 1024
#: 更新包下载上限（与 Hub 侧上传上限一致：Windows 包带烧录工具，几百 MB 是常态）
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024


class HubError(RuntimeError):
    """Hub 客户端错误基类。"""


class HubUnreachable(HubError):
    """网络不通、超时、DNS 失败等：可以重试。"""


class HubResponseError(HubError):
    """Hub 返回了非 2xx：保留状态码与响应体，409 由调用方处理。"""

    def __init__(self, status: int, message: str, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class FirmwareChecksumError(HubError):
    """下载到的固件与清单对不上（sha256 或大小不一致）：不能用，等下一次重试。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝跟随重定向：urllib 跟随 301/302 时会把 POST 变成无请求体 GET。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102 - 与标准库签名一致
        return None


def _normalize_base(url: str) -> str:
    """校验并规范化 Hub 地址：只允许 http/https，去掉末尾斜杠。"""
    value = str(url or "").strip().rstrip("/")
    if not value:
        raise HubError("Hub 地址为空")
    if not (value.startswith("http://") or value.startswith("https://")):
        raise HubError("Hub 地址必须以 http:// 或 https:// 开头")
    return value


class HubClient:
    """一个终端对 Hub 的最小客户端：握手、主数据推拉、数据上行、心跳、固件下载。"""

    def __init__(self, base_url: str, token: str, *, timeout: float = 15.0, verify_tls: bool = True,
                 ca_cert: str | None = None):
        self.base_url = _normalize_base(base_url)
        self.token = str(token or "").strip()
        self.timeout = max(3.0, float(timeout))
        self.verify_tls = bool(verify_tls)
        self.ca_cert = str(ca_cert or "").strip()
        self._opener = urllib.request.build_opener(_NoRedirect)
        if self.base_url.startswith("https://"):
            if not self.verify_tls:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                self._opener = urllib.request.build_opener(
                    _NoRedirect, urllib.request.HTTPSHandler(context=context)
                )
            elif self.ca_cert:
                # 自定义企业 CA 根证书固定（比直接关掉 verify_tls 安全：仍校验证书链与主机名）
                context = ssl.create_default_context(cafile=self.ca_cert)
                self._opener = urllib.request.build_opener(
                    _NoRedirect, urllib.request.HTTPSHandler(context=context)
                )

    def _open(self, request: urllib.request.Request, timeout: float) -> Any:
        """发请求并返回打开的响应；网络错误抛 HubUnreachable，非 2xx 抛 HubResponseError。"""
        try:
            return self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            text = exc.read(1024 * 1024).decode("utf-8", errors="replace")
            try:
                body = json.loads(text) if text else None
            except json.JSONDecodeError:
                body = text
            # FastAPI 的错误统一包在 {"detail": ...} 里；把内层 detail 作为 payload 交给调用方
            payload = body.get("detail") if isinstance(body, dict) and "detail" in body else body
            if isinstance(payload, dict):
                message = payload.get("message") or json_dumps(payload)
            else:
                message = str(payload or exc.reason)
            raise HubResponseError(exc.code, message, payload) from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise HubUnreachable(f"连接 Hub 失败：{exc}") from exc

    def _send(self, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
        """发一次请求，返回（状态码、解析后的响应体）；网络错误抛 HubUnreachable。"""
        url = urljoin(f"{self.base_url}/", path.lstrip("/"))
        body = None
        headers = {"Accept": "application/json", "User-Agent": f"testsystem/{APP_VERSION}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if payload is not None:
            body = json_dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        with self._open(request, self.timeout) as response:
            raw = response.read(MAX_BODY_BYTES)
            text = raw.decode("utf-8", errors="replace")
            return response.status, (json.loads(text) if text else None)

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        """发请求并返回 JSON；非 2xx 抛 HubResponseError。"""
        status, data = self._send(method, path, payload)
        if status < 200 or status >= 300:
            raise HubResponseError(status, f"Hub 返回 HTTP {status}", data)
        return data

    def with_timeout(self, timeout: float) -> HubClient:
        """同一个连接配置、换一个套接字超时的客户端（长轮询这种要在服务端挂很久的请求用）。"""
        client = copy.copy(self)
        client.timeout = float(timeout)
        return client

    def handshake(self, device_id: str, station_code: str) -> dict[str, Any]:
        """握手：返回 Hub 版本、站点、当前主数据 revision。"""
        return self.request(
            "POST",
            "/api/v1/handshake",
            {"device_id": device_id, "app_version": APP_VERSION, "station_code": station_code},
        )

    def enroll(self, device_id: str, station_code: str, code: str = "", name: str = "") -> dict[str, Any]:
        """终端自助接入：不需要 token，凭接入码（服务端是开放接入时不用码）登记，返回这台终端的设备 token。

        被拒时抛 ``HubResponseError``：``payload`` 是服务端的 ``{message, code, …}``，其中 ``code``
        例如 ``station_taken``（工站编号已被另一台终端占用）。
        """
        return self.request(
            "POST",
            "/api/v1/enroll",
            {
                "station_code": station_code,
                "device_id": device_id,
                "code": str(code or ""),
                "app_version": APP_VERSION,
                "name": str(name or "")[:120],
            },
        )

    def push_master(self, body: dict[str, Any]) -> dict[str, Any]:
        """推送一条主数据变更；409 由调用方捕获。"""
        return self.request("POST", "/api/v1/master/push", body)

    def push_uplink_master(self, body: dict[str, Any]) -> dict[str, Any]:
        """厂内 Hub 把主数据变更日志上报给云端汇总服务（站点权威写入，不做冲突判定）。"""
        return self.request("POST", "/api/v1/uplink/master", body)

    def pull_changes(self, since: int, limit: int = 200, wait: float = 0.0) -> dict[str, Any]:
        """拉取 since 之后的主数据变更。

        ``wait`` > 0 时是长轮询：没有新变更就在服务端挂起这么多秒（最长 60），期间有变更立即返回。
        请求超时相应放宽到“挂起时间 + 10 秒”，否则长轮询自己会先超时。
        """
        wait = max(0.0, min(float(wait), MAX_WAIT_S))
        return self.with_timeout(max(self.timeout, wait + 10.0)).request(
            "GET", f"/api/v1/master/changes?since={int(since)}&limit={int(limit)}&wait={wait:g}"
        )

    def send_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        """心跳：上报在测运行、老化、队列长度与已拉取到的主数据版本；返回服务端当前的主数据版本。"""
        return self.request("POST", "/api/v1/status", payload)

    def send_run(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """上传一个运行包。"""
        return self.request("POST", "/api/v1/ingest/run", bundle)

    def send_batch(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """上传一批执行数据（flash / aging / audit）。"""
        return self.request("POST", f"/api/v1/ingest/{kind}", payload)

    @contextmanager
    def download_firmware(self, name: str, sha256: str, size: int) -> Iterator[Path]:
        """把 Hub 上的一份固件下载到临时目录，校验通过后交出文件路径；用完自动清理临时目录。

        边收边算哈希写进临时文件，收完核对 sha256 与大小都和清单一致。临时文件就用固件名命名，
        调用方可以直接交给 ``flasher.register_firmware``（它按源文件名登记）。

        网络错误抛 HubUnreachable，服务端拒绝抛 HubResponseError，校验不过抛 FirmwareChecksumError；
        三种情况都会先清掉临时目录。
        """
        with self._download_firmware_stream(name, sha256, size) as path:
            yield path

    def get_terminal_user_snapshot(self) -> dict[str, Any]:
        """拉取 Hub 管理的终端账号全量快照（设备 token 认证）。"""
        return self.request("GET", "/api/v1/master/terminal-users")

    def sn_guard_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/sn-guard/check", payload)

    def sn_guard_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/sn-guard/claim", payload)

    def sn_guard_release(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/sn-guard/release", payload)

    def sn_guard_renew(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/api/v1/sn-guard/renew", payload)

    def upload_firmware_bytes(
        self,
        name: str,
        content: bytes,
        *,
        version: str,
        product_model: str = "",
        component: str = "",
        description: str = "",
        set_active: bool = False,
    ) -> dict[str, Any]:
        """把本地固件原始字节上传到 Hub 固件仓（设备 token 认证，元信息走查询参数）。"""
        query = urlencode({
            "name": name,
            "version": version,
            "product_model": product_model,
            "component": component,
            "description": description,
            "set_active": "true" if set_active else "false",
        })
        url = urljoin(f"{self.base_url}/", f"api/v1/firmware/upload?{query}")
        headers = {"Accept": "application/json", "Content-Type": "application/octet-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=bytes(content), headers=headers, method="POST")
        with self._open(request, max(self.timeout, 60.0)) as response:
            raw = response.read(MAX_BODY_BYTES)
            text = raw.decode("utf-8", errors="replace")
            return json.loads(text) if text else {}

    def activate_firmware_sha(self, name: str, sha256: str) -> dict[str, Any]:
        return self.request("POST", "/api/v1/firmware/activate-sha", {"name": name, "sha256": sha256})

    def delete_firmware_remote(self, name: str) -> dict[str, Any]:
        return self.request("DELETE", f"/api/v1/firmware/{quote(str(name), safe='')}")

    def get_firmware_manifest(self, name: str, version: str = "") -> dict[str, Any]:
        """读取设备侧固件清单（版本号、sha256、大小）：补拉当前版或按需核对指定版本用。"""
        suffix = f"?{urlencode({'version': version})}" if version else ""
        return self.request("GET", f"/api/v1/firmware/{quote(str(name), safe='')}/manifest{suffix}")

    @contextmanager
    def download_firmware_version(self, name: str, version: str) -> Iterator[Path]:
        """按版本号下载固件（流程钉住 ``名称@版本`` 的历史版本，即使它不是当前发布版）。

        内容哈希与大小取服务端同一响应头 ``X-Firmware-Sha256 / X-Firmware-Size`` 校验。
        """
        with self._download_firmware_stream(name, "", 0, version=str(version)) as path:
            yield path

    @contextmanager
    def _download_firmware_stream(
        self, name: str, sha256: str, size: int, version: str = ""
    ) -> Iterator[Path]:
        expected_sha = str(sha256 or "").strip().lower()
        expected_size = max(0, int(size or 0))
        folder = Path(tempfile.mkdtemp(prefix="testsystem-firmware-"))
        try:
            target = folder / str(name)
            suffix = f"?{urlencode({'version': version})}" if version else ""
            url = urljoin(f"{self.base_url}/", f"/api/v1/firmware/{quote(str(name), safe='')}/download{suffix}")
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/octet-stream",
                    "User-Agent": f"testsystem/{APP_VERSION}",
                    **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
                },
                method="GET",
            )
            digest = hashlib.sha256()
            received = 0
            with self._open(request, max(self.timeout, _DOWNLOAD_TIMEOUT_S)) as response:
                if not expected_sha:
                    expected_sha = str(response.headers.get("X-Firmware-Sha256") or "").strip().lower()
                if expected_size <= 0:
                    try:
                        expected_size = max(0, int(response.headers.get("X-Firmware-Size") or 0))
                    except (TypeError, ValueError):
                        expected_size = 0
                if not expected_sha or expected_size <= 0:
                    raise FirmwareChecksumError(f"固件 {name} 服务端响应缺少 sha256 / size 清单头")
                limit = expected_size
                with open(target, "wb") as handle:
                    while True:
                        chunk = response.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > limit:
                            raise FirmwareChecksumError(
                                f"固件 {name} 下载到的内容比清单登记的大（已超过 {limit} 字节）"
                            )
                        digest.update(chunk)
                        handle.write(chunk)
            actual = digest.hexdigest()
            if received != expected_size or actual != expected_sha:
                raise FirmwareChecksumError(
                    f"固件 {name} 校验不一致：清单登记 {expected_size} 字节 / {expected_sha[:12]}…，"
                    f"实际收到 {received} 字节 / {actual[:12]}…"
                )
            yield target
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def push_flow_draft(self, flow_uid: str, definition: dict[str, Any], base_revision: int, saved_by: str) -> dict[str, Any]:
        """把调试副本提交为 Hub 草稿：写 flow_drafts（不进 changes 流，不影响生产版本与全厂下发）。"""
        return self.request(
            "POST",
            f"/api/v1/flows/{quote(flow_uid, safe='')}/draft",
            {"definition": definition, "base_revision": int(base_revision), "saved_by": saved_by},
        )

    def discard_flow_draft(self, flow_uid: str) -> dict[str, Any]:
        """撤回已提交的调试草稿（放弃已提交副本时调用）。"""
        return self.request("DELETE", f"/api/v1/flows/{quote(flow_uid, safe='')}/draft")

    @staticmethod
    def _checked_rel_path(raw: str) -> str:
        """把机器文件相对路径清洗成 ``a/b.txt`` 形式：拒绝精确的当前/上级段、盘符与反斜杠（点开头文件名如 .md5 允许）。"""
        parts = [part for part in str(raw or "").replace("\\", "/").split("/") if part]
        if not parts or any(part in {".", ".."} for part in parts) or any(":" in part for part in parts):
            raise ValueError(f"机器文件路径不合法：{raw}")
        return "/".join(parts)

    def get_machine_files_manifest(self) -> dict[str, Any]:
        """拉取清单（设备 token 认证）：终端按 sha256 比对只拉缺失或不一致的文件。"""
        return self.request("GET", "/api/v1/machine-files/manifest")

    @contextmanager
    def download_machine_file(self, model: str, path: str, sha256: str, size: int) -> Iterator[Path]:
        """下载库内一个文件到临时目录，校验通过交出路径，用完自动清理（同固件下载的边收边算哈希）。"""
        expected_sha = str(sha256 or "").strip().lower()
        expected_size = max(0, int(size or 0))
        safe_model = self._checked_rel_path(model)
        safe_path = self._checked_rel_path(path)
        folder = Path(tempfile.mkdtemp(prefix="testsystem-machine-file-"))
        try:
            # 临时目录扁平名：斜杠替换成下划线；resolve + 父目录校验确保落在临时目录内
            flat = str(safe_path).replace("/", "_").replace("\\", "_")
            target = (folder / flat).resolve()
            if folder.resolve() not in target.parents:
                raise FirmwareChecksumError("机器文件临时路径越界")
            suffix = f"?{urlencode({'model': safe_model, 'path': safe_path})}"
            url = urljoin(f"{self.base_url}/", f"/api/v1/machine-files/file{suffix}")
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/octet-stream",
                    "User-Agent": f"testsystem/{APP_VERSION}",
                    **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
                },
                method="GET",
            )
            digest = hashlib.sha256()
            received = 0
            with self._open(request, max(self.timeout, _DOWNLOAD_TIMEOUT_S)) as response:
                if not expected_sha:
                    expected_sha = str(response.headers.get("X-Machine-File-Sha256") or "").strip().lower()
                if expected_size <= 0:
                    try:
                        expected_size = max(0, int(response.headers.get("X-Machine-File-Size") or 0))
                    except (TypeError, ValueError):
                        expected_size = 0
                if not expected_sha or expected_size <= 0:
                    raise FirmwareChecksumError(f"机器文件 {safe_model}/{safe_path} 服务端响应缺少 sha256 / size 清单头")
                with target.open("wb") as handle:
                    while True:
                        chunk = response.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > expected_size:
                            raise FirmwareChecksumError(f"机器文件 {safe_model}/{safe_path} 收到的内容比清单登记的大")
                        digest.update(chunk)
                        handle.write(chunk)
            actual = digest.hexdigest()
            if received != expected_size or actual != expected_sha:
                raise FirmwareChecksumError(
                    f"机器文件 {safe_model}/{safe_path} 校验不一致：清单登记 {expected_size} 字节 / {expected_sha[:12]}…，"
                    f"实际收到 {received} 字节 / {actual[:12]}…"
                )
            yield target
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def latest_update(self, platform: str) -> dict[str, Any] | None:
        """询问 Hub 当前发布给指定平台的更新包；没有发布过返回 None。

        返回的清单含版本号、大小、sha256 与说明，与 ``download_update`` 配套使用。
        """
        data = self.request("GET", f"/api/v1/update/latest?platform={quote(platform, safe='')}")
        package = (data or {}).get("package") if isinstance(data, dict) else None
        return package if isinstance(package, dict) and package.get("version") else None

    def download_update(self, package: dict[str, Any], target: Path) -> Path:
        """把 Hub 上的更新包下载到 ``target``（先写 .part 临时文件，校验通过后改名）。

        边收边算 sha256，收完与清单核对大小与校验和；不一致删掉临时文件抛 ``FirmwareChecksumError``。
        """
        expected_sha = str(package.get("sha256") or "").strip().lower()
        expected_size = max(0, int(package.get("size") or 0))
        url = urljoin(f"{self.base_url}/", f"/api/v1/update/download/{quote(str(package.get('id') or ''), safe='')}")
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/octet-stream",
                "User-Agent": f"testsystem/{APP_VERSION}",
                **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            },
            method="GET",
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(target.suffix + ".part")
        digest = hashlib.sha256()
        received = 0
        try:
            with self._open(request, max(self.timeout, _DOWNLOAD_TIMEOUT_S)) as response:
                with open(partial, "wb") as handle:
                    while True:
                        chunk = response.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > MAX_PACKAGE_BYTES:
                            raise FirmwareChecksumError(
                                f"更新包下载超过 {MAX_PACKAGE_BYTES // (1024 * 1024)} MB 上限，已中止"
                            )
                        digest.update(chunk)
                        handle.write(chunk)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        actual = digest.hexdigest()
        if received != expected_size or actual != expected_sha:
            partial.unlink(missing_ok=True)
            raise FirmwareChecksumError(
                f"更新包校验不一致：清单登记 {expected_size} 字节 / {expected_sha[:12]}…，"
                f"实际收到 {received} 字节 / {actual[:12]}…"
            )
        os.replace(partial, target)
        return target
