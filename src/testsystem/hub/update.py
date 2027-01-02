"""在线更新包仓库与分发（hub / 云端侧）：控制台上传或从 GitHub Releases 拉包，终端来拉清单与文件。

更新包就是 CI 发布的整包（``testsystem-<版本>-<平台>.zip`` / ``.tar.gz``）。仓库按内容哈希存文件
（复用固件仓的 ``FirmwareStore``），清单在 ``update_packages`` 表里——每个平台只留一份当前发布的包，
重新上传即替换。终端通过 ``GET /api/v1/update/latest`` 与 ``.../download`` 拉清单与文件（设备 token，
仿固件下发）；hub / 云端自己也从这份清单里挑比自己新的包自更新（``POST /api/update/install-self``）。

特意不走主数据变更流：更新包动辄几百 MB，没必要让它跟着中继到云端，终端按自己的节奏轮询。
GitHub 拉取用于有外网的主服务端 / 云端：私仓资产要先取 302 的签名地址再不带凭据下载，下载支持断点续传——
直连 GitHub 的网络每几 MB 可能掐一次连接。发布包里只有程序、不带数据，所以拉下来的包直接就能装。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import updater
from ..utils import utc_now
from ..version import APP_VERSION
from .devices import device_dependency
from .firmware import FirmwareStore

if TYPE_CHECKING:
    from .context import HubContext

logger = logging.getLogger("testsystem")

#: 与构建产物命名一致的更新包文件名（版本最多四段数字，平台 <系统>-<架构>）
PACKAGE_NAME_PATTERN = re.compile(
    r"^testsystem-(\d+(?:\.\d+){0,3})-([a-z]+-[a-z0-9]+)\.(zip|tar\.gz)$", re.IGNORECASE
)
#: 单个更新包的大小上限（Windows 包带烧录工具，几百 MB 是常态，2GB 从容）
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
#: GitHub 拉取下载的分块与重试参数（网络不稳，断了从断点接着收）
_CHUNK = 1024 * 1024
_RESUME_ATTEMPTS = 40
#: 配置在 settings 表里的键；token 只写不读（与同步配置的 SECRET_KEYS 一个惯例）
GITHUB_CONFIG_KEY = "update_github"


class GitHubPullPayload(BaseModel):
    """GitHub 拉取参数：不填 tag 拉最新发布；平台缺省为本机平台（要给另一种平台的终端发包再拉一次）。"""

    tag: str = Field(default="", max_length=64)
    platform: str = Field(default="", max_length=32)


def valid_package_name(filename: str) -> dict[str, str] | None:
    """解析更新包文件名；不符合命名规则返回 None。"""
    match = PACKAGE_NAME_PATTERN.fullmatch(str(filename or "").strip())
    if match is None:
        return None
    return {
        "filename": match.group(0),
        "version": match.group(1),
        "platform": match.group(2).lower(),
        "suffix": match.group(3).lower(),
    }


def _entry(row: Any) -> dict[str, Any]:
    """update_packages 行 → 接口输出。"""
    return {
        "id": int(row["id"]),
        "platform": row["platform"],
        "version": row["version"],
        "filename": row["filename"],
        "size": int(row["size"]),
        "sha256": row["sha256"],
        "notes": row["notes"],
        "published_by": row["published_by"],
        "published_at": row["published_at"],
    }


def _verify_archive_root(path: Path, parsed: dict[str, str]) -> None:
    """压缩包里确实有以 ``testsystem-<版本>-<平台>/`` 开头的条目（防止拿错文件冒充更新包）。

    校验逻辑与终端的本地上传共用 updater 里的同一份；这里只把业务错误转成接口错误。
    """
    try:
        updater.verify_archive(path, parsed)
    except updater.UpdateError as exc:
        raise HTTPException(422, str(exc)) from exc


def sweep_missing_packages(db: Any, store: FirmwareStore) -> list[str]:
    """清单里文件已经不在仓库的更新包直接撤销（恢复旧备份后常见：库回到了快照，包文件没回来）。

    留着清单的话终端会去下载一个 410，怎么重试都没用。返回被撤销的平台。
    """
    removed: list[str] = []
    for row in db.all("SELECT platform, sha256 FROM update_packages"):
        if not store.has(str(row["sha256"])):
            db.execute("DELETE FROM update_packages WHERE platform = ?", (row["platform"],))
            removed.append(str(row["platform"]))
    if removed:
        logger.warning("更新包文件不在仓库里，已撤销这些平台的发布（要分发请在控制台重新上传）：%s", "、".join(removed))
    return removed


def _replace_package(db: Any, store: FirmwareStore, parsed: dict[str, str], sha256: str, size: int,
                     notes: str, actor: str) -> dict[str, Any]:
    """把一份已入库的包登记为该平台的当前更新包：同一平台旧的记录与孤儿文件一并清掉。"""
    now = utc_now()
    with db.transaction() as connection:
        old = connection.execute("SELECT * FROM update_packages WHERE platform = ?", (parsed["platform"],)).fetchone()
        connection.execute("DELETE FROM update_packages WHERE platform = ?", (parsed["platform"],))
        connection.execute(
            "INSERT INTO update_packages(platform, version, filename, size, sha256, notes, published_by, published_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (parsed["platform"], parsed["version"], parsed["filename"], size, sha256, notes, actor, now),
        )
    if old is not None and str(old["sha256"]) != sha256:
        # 旧文件没有别的平台还引用时才删（内容去重下两个平台可能是同一个文件）
        others = db.one("SELECT 1 AS hit FROM update_packages WHERE sha256 = ? LIMIT 1", (str(old["sha256"]),))
        if others is None:
            store.discard(str(old["sha256"]))
    row = db.one("SELECT * FROM update_packages WHERE platform = ?", (parsed["platform"],))
    return _entry(row)


# ---------- GitHub Releases 拉取（先取 302 签名地址，再断点续传） ----------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝跟随重定向：资产下载要先拿到 302 的签名地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102 - 与标准库签名一致
        return None


def _opener(proxy: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    return urllib.request.build_opener(*handlers)


def _api(opener: Any, token: str, method: str, url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """调一次 GitHub API；非 2xx 抛 HTTPException（带响应里的提示）。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"testsystem/{APP_VERSION}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with opener.open(request, timeout=90) as response:
            body = response.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", errors="replace")
        raise HTTPException(502, f"GitHub API 返回 HTTP {exc.code}：{detail[:300]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HTTPException(502, f"连不上 GitHub API：{exc}") from exc
    try:
        return json.loads(body) if body else {}
    except json.JSONDecodeError as exc:
        raise HTTPException(502, "GitHub API 返回的不是 JSON") from exc


def _asset_download_url(opener: Any, token: str, asset_api_url: str, proxy: str) -> str:
    """私仓资产下载：先取 302 的签名地址，再不带凭据去下载（带 Authorization 会 403）。"""
    no_redirect = urllib.request.build_opener(
        _NoRedirect(), urllib.request.ProxyHandler({"https": proxy, "http": proxy}) if proxy else None
    )
    request = urllib.request.Request(
        asset_api_url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/octet-stream", "User-Agent": f"testsystem/{APP_VERSION}"},
    )
    try:
        no_redirect.open(request, timeout=60)
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location")
        if exc.code in (301, 302, 303, 307, 308) and location:
            return location
        raise HTTPException(502, f"GitHub 资产接口返回 HTTP {exc.code}，没有给出下载地址") from exc
    raise HTTPException(502, "GitHub 资产接口没有返回重定向地址")


def _download_with_resume(opener: Any, url: str, target: Path, expected_size: int) -> None:
    """断点续传下载到 target：这个网络每几 MB 会掐一次连接，普通整包重试凑不齐几百 MB。"""
    attempt = 0
    while attempt < _RESUME_ATTEMPTS:
        attempt += 1
        done = target.stat().st_size if target.exists() else 0
        if done >= expected_size:
            break
        headers = {"User-Agent": f"testsystem/{APP_VERSION}"}
        if done:
            headers["Range"] = f"bytes={done}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(request, timeout=120) as response:
                mode = "ab" if done and getattr(response, "status", 200) == 206 else "wb"
                if mode == "wb":
                    done = 0
                with open(target, mode) as handle:
                    while True:
                        chunk = response.read(_CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            time.sleep(1.5)
            continue
        if target.stat().st_size >= expected_size:
            break
        time.sleep(1.0)
    if not target.exists() or target.stat().st_size != expected_size:
        raise HTTPException(
            502,
            f"更新包下载不完整（{target.stat().st_size if target.exists() else 0}/{expected_size} 字节，"
            f"重试 {_RESUME_ATTEMPTS} 次仍失败）：请检查外网与代理配置后再试",
        )


def _load_github_config(db: Any) -> dict[str, Any]:
    stored = db.setting(GITHUB_CONFIG_KEY, None)
    config_map = {**{"repo": "", "token": "", "proxy": ""}, **(stored if isinstance(stored, dict) else {})}
    config_map["repo"] = str(config_map.get("repo") or "").strip().strip("/")
    config_map["token"] = str(config_map.get("token") or "").strip()
    config_map["proxy"] = str(config_map.get("proxy") or "").strip()
    return config_map


# ---------- 路由：设备侧（仅厂内 Hub）与控制台侧（hub / 云端都注册） ----------


def create_update_device_router(ctx: HubContext) -> APIRouter:
    """构建设备侧的更新分发路由（``/api/v1/update/*``，设备 token；只有厂内 Hub 有）。"""
    router = APIRouter(prefix="/api/v1", tags=["Hub 更新分发"])
    require_device = device_dependency(ctx.identity)

    @router.get("/update/latest")
    def latest(platform: str = Query(min_length=1, max_length=32), device: Any = Depends(require_device)) -> dict[str, Any]:
        """当前发布给指定平台的更新包清单；没有发布过时 ``package`` 为 null（终端当作已是最新）。"""
        db = ctx.data_for(device["site_code"])
        row = db.one("SELECT * FROM update_packages WHERE platform = ?", (str(platform).strip().lower(),))
        return {"package": _entry(row) if row is not None else None}

    @router.get("/update/download/{package_id}")
    def download(package_id: int, device: Any = Depends(require_device)) -> FileResponse:
        """下载一份已发布的更新包（流式返回）；响应头带 sha256 与大小，终端据此校验。"""
        db = ctx.data_for(device["site_code"])
        row = db.one("SELECT * FROM update_packages WHERE id = ?", (package_id,))
        if row is None:
            raise HTTPException(404, "更新包没有发布到服务器（可能已被替换，请重新检查更新）")
        try:
            path = ctx.updates.open_path(str(row["sha256"]))
        except FileNotFoundError as exc:
            raise HTTPException(410, f"更新包文件丢失，请在控制台重新上传：{exc}") from exc
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename=str(row["filename"]),
            headers={
                # 响应头只能是 ASCII，只放哈希与大小；名字与版本终端从清单里拿
                "X-Update-Sha256": str(row["sha256"]),
                "X-Update-Size": str(int(row["size"])),
                "Cache-Control": "private, no-cache",
            },
        )

    return router


def create_update_console_router(ctx: HubContext) -> APIRouter:
    """构建控制台的更新管理路由（``/api/update``；浏览器用户，需 ``update`` 功能，由中间件裁决）。"""
    router = APIRouter(prefix="/api/update", tags=["更新管理"])
    store = ctx.updates

    def own_db() -> Any:
        """本机的库：厂内 Hub 就是那一个库；云端用中心库——更新包是服务端给自己的，不按站点分库。"""
        return ctx.identity if ctx.cloud else ctx.data_for("")

    def live_row(platform: str) -> Any:
        row = own_db().one("SELECT * FROM update_packages WHERE platform = ?", (platform,))
        if row is None:
            raise HTTPException(404, f"平台 {platform} 没有发布过更新包")
        return row

    @router.get("")
    def overview() -> dict[str, Any]:
        """更新总览：当前版本、各平台已发布的包、本机可安装的包、GitHub 拉取配置（token 不回显）。"""
        db = own_db()
        github = _load_github_config(db)
        packages = [_entry(row) for row in db.all("SELECT * FROM update_packages ORDER BY platform")]
        platform = updater.platform_tag()
        installable = next(
            (
                entry
                for entry in packages
                if entry["platform"] == platform and updater.is_newer_version(entry["version"], APP_VERSION)
            ),
            None,
        )
        return {
            "version": APP_VERSION,
            "platform": platform,
            "frozen": updater.config.is_frozen(),
            "packages": packages,
            "installable": installable,
            "github": {"repo": github["repo"], "proxy": github["proxy"], "has_token": bool(github["token"])},
            # 安装前会先在这里留一份数据快照；更新留下的旧程序目录列出来提醒清理
            "data_dir": str(updater.config.data_dir()),
            "leftovers": updater.leftover_dirs(),
            "last_install": updater.load_last_install(),
        }

    @router.post("/upload", status_code=201)
    async def upload_package(
        request: Request,
        name: str = Query(min_length=1, max_length=255),
        notes: str = Query(default="", max_length=2000),
    ) -> dict[str, Any]:
        """上传并发布更新包：请求体是包的原始字节，元信息走查询参数（与固件上传同形）。

        文件边收边落到仓库的临时文件（不整包读进内存，与终端本地上传共用同一套接收代码），收完算哈希、
        按内容归档，并校验压缩包里的目录名与文件名一致；同一平台重新上传 = 发布新版本，旧包随之替换，
        各终端下次检查时更新。
        """
        filename = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
        parsed = valid_package_name(filename)
        if parsed is None:
            raise HTTPException(
                422, f"更新包名 {filename!r} 不符合命名规则（应为 testsystem-<版本>-<平台>.zip 或 .tar.gz）"
            )
        db = own_db()
        store.root.mkdir(parents=True, exist_ok=True)
        staging = store.root / f".staging-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        try:
            await updater.receive_upload(request.stream(), store.root, staging.name)
            _verify_archive_root(staging, parsed)
            with staging.open("rb") as handle:
                sha256, stored = await run_in_threadpool(store.save_stream, handle)
        except updater.UpdateError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            staging.unlink(missing_ok=True)
        entry = _replace_package(db, store, parsed, sha256, stored, notes.strip(),
                                 str(request.state.user.get("username") or ""))
        return {
            "message": f"更新包 {filename}（v{entry['version']}）已发布，各终端下次检查更新时会自动下载",
            "package": entry,
        }

    @router.delete("/leftovers")
    def discard_leftover_dir(path: str = Query(min_length=1, max_length=1000)) -> dict[str, Any]:
        """删除一个更新留下的目录（需 ``update`` 功能）：``path`` 要与总览列出的残留目录一致。

        只删不带现网数据的两类——上一版程序目录（.old）与启动失败已回滚的那一版（.failed-*）；
        含数据或配置的旧目录（.old-kept-*）不在这里删，要人核对过数据再手工删。
        （要放在 ``/{platform}`` 前面：否则 ``leftovers`` 会被当成平台名。）
        """
        try:
            return updater.discard_leftover(path)
        except updater.UpdateError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.delete("/{platform}")
    def delete_package(platform: str, request: Request) -> dict[str, Any]:
        """撤销某个平台的更新包：终端下次检查会回到「已是最新」；已下载未安装的包留在终端上不动。"""
        row = live_row(platform)
        entry = _entry(row)
        db = own_db()
        db.execute("DELETE FROM update_packages WHERE platform = ?", (platform,))
        others = db.one("SELECT 1 AS hit FROM update_packages WHERE sha256 = ? LIMIT 1", (entry["sha256"],))
        if others is None:
            store.discard(entry["sha256"])
        return {"ok": True, "message": f"已撤销平台 {platform} 的更新包（v{entry['version']}）", "package": entry}

    @router.get("/github/config")
    def get_github_config() -> dict[str, Any]:
        """GitHub 拉取配置：repo、代理与是否已配 token（token 只写不读）。"""
        github = _load_github_config(own_db())
        return {"repo": github["repo"], "proxy": github["proxy"], "has_token": bool(github["token"])}

    @router.put("/github/config")
    def save_github_config(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """保存 GitHub 拉取配置：repo（owner/name）、可选的访问 token 与代理地址；token 没传表示保留原值。"""
        db = own_db()
        current = _load_github_config(db)
        repo = str(payload.get("repo", current["repo"])).strip().strip("/")
        if repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise HTTPException(422, f"仓库要写成 owner/name 的形式，现在是 {repo!r}")
        proxy = str(payload.get("proxy", current["proxy"])).strip()
        if proxy and not proxy.startswith(("http://", "https://")):
            raise HTTPException(422, "代理地址要以 http:// 或 https:// 开头")
        token = payload.get("token")
        # token 没传（None）= 保留原值；传了（含空串）= 改成新值或清除
        if token is not None and not str(token).strip() and current["token"]:
            token = ""
        current.update({"repo": repo, "proxy": proxy, "token": str(token).strip() if token is not None else current["token"]})
        db.save_setting(GITHUB_CONFIG_KEY, current)
        return {"ok": True, "repo": repo, "proxy": proxy, "has_token": bool(current["token"])}

    @router.post("/github/pull")
    async def pull_from_github(payload: GitHubPullPayload, request: Request) -> dict[str, Any]:
        """从 GitHub Releases 拉一个更新包进仓库并发布（要求配置好 repo 与 token）。"""
        db = own_db()
        github = _load_github_config(db)
        if not github["repo"] or not github["token"]:
            raise HTTPException(409, "请先配置 GitHub 仓库地址与访问 token（私仓的 Release 资产下载需要 token）")
        platform = (payload.platform or updater.platform_tag()).strip().lower()
        proxy = github["proxy"]
        opener = _opener(proxy)
        actor = str(request.state.user.get("username") or "")

        def do_pull() -> dict[str, Any]:
            base = f"https://api.github.com/repos/{github['repo']}"
            if payload.tag.strip():
                release = _api(opener, github["token"], "GET", f"{base}/releases/tags/{payload.tag.strip()}")
            else:
                release = _api(opener, github["token"], "GET", f"{base}/releases/latest")
            assets = release.get("assets") or []
            wanted = None
            for asset in assets:
                parsed = valid_package_name(str(asset.get("name") or ""))
                if parsed is not None and parsed["platform"] == platform and int(asset.get("size") or 0) <= MAX_PACKAGE_BYTES:
                    wanted = (parsed, asset)
                    break
            if wanted is None:
                raise HTTPException(
                    404,
                    f"发布 {release.get('tag_name') or payload.tag or '(latest)'} 上没有平台 {platform} 的更新包"
                    f"（可用的资产：{'、'.join(str(a.get('name')) for a in assets) or '无'}）",
                )
            parsed, asset = wanted
            store.root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="testsystem-github-") as folder:
                target = Path(folder) / parsed["filename"]
                url = _asset_download_url(opener, github["token"], str(asset.get("url")), proxy)
                _download_with_resume(opener, url, target, int(asset.get("size") or 0))
                _verify_archive_root(target, parsed)
                with open(target, "rb") as handle:
                    sha256, stored = store.save_stream(handle)
            return _replace_package(db, store, parsed, sha256, stored,
                                    str(release.get("body") or "")[:2000], actor)

        entry = await run_in_threadpool(do_pull)
        return {
            "message": f"已从 GitHub 拉取并发布 {entry['filename']}（v{entry['version']}）",
            "package": entry,
        }

    @router.post("/install-self")
    def install_self(request: Request) -> dict[str, Any]:
        """用本平台已发布的更新包安装本机（hub / 云端自更新）：与终端相同的换目录重启流程。

        安装前会先留一份数据快照（hub.db + 数据目录下的全部现网数据，见 backup.py）；备份不了就不装。
        """
        platform = updater.platform_tag()
        row = live_row(platform)
        if not updater.is_newer_version(str(row["version"]), APP_VERSION):
            raise HTTPException(409, f"已发布的包（v{row['version']}）不比当前版本（v{APP_VERSION}）新，无需安装")
        if not updater.config.is_frozen():
            # 源码环境没有可替换的发布目录，禁止先往项目上级目录解包再拒绝安装。
            raise HTTPException(409, "当前是源码运行，不支持在线安装更新，请更新代码后重启服务")
        source = store.open_path(str(row["sha256"]))
        archive = updater.updates_dir() / str(row["filename"])
        try:
            archive.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, archive)
            staged = updater.stage_package(archive)
        except updater.UpdateError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(409, f"读取更新包失败：{exc}") from exc
        try:
            # 云端没有备份管理器（多站点各自一个库），快照只在 hub 上留
            return updater.install_update(staged, backups=getattr(ctx, "backups", None))
        except updater.UpdateError as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
