#!/usr/bin/env python
"""给已发布的 Release 补注产线数据（发版标准步骤，0.8.0 起每次发版都要做）。

CI runner 拿不到仓库外的现网数据（src/data 被 gitignore），所以发版分两步：
CI 打基础包并挂 Release → 本地用本脚本把 src/data 注入两个平台的包、替换 Release 上的旧资产。

用法：
    python packaging/inject_release.py --tag v0.9.0
    python packaging/inject_release.py --tag v0.9.0 --only windows
    python packaging/inject_release.py --tag v0.9.0 --keep-credentials   # 确实要连账号分发时

默认行为（与 build.py --inject-data 一致）：**脱敏**——users 表（密码哈希）与会话签名密钥不进包，
解压首启由 initialize() 重建 admin/operator 默认账号（TESTSYSTEM_ADMIN_PASSWORD /
TESTSYSTEM_OPERATOR_PASSWORD 可覆盖）。

网络不稳：下载支持断点续传；上传整包重试。token 用 `git credential fill` 读取，不落盘、不打印。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build import inject_data  # noqa: E402  （同一目录的打包入口，复用注入逻辑）

PROXY = os.environ.get("TESTSYSTEM_GITHUB_PROXY", "http://127.0.0.1:7897")
CHUNK = 1024 * 1024


def github_token() -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    out = subprocess.run(
        ["git", "credential", "fill"],
        cwd=REPO_ROOT,
        input=b"protocol=https\nhost=github.com\n\n",
        capture_output=True,
        env=env,
        check=True,
    ).stdout.decode("utf-8", "replace")
    token = next((line[len("password="):].strip() for line in out.splitlines() if line.startswith("password=")), "")
    if not token:
        raise SystemExit("没取到 GitHub 凭据（git credential fill 没返回 password）")
    return token


def opener_for(proxy: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    return urllib.request.build_opener(*handlers)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def api(opener, token: str, method: str, url: str, payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "testsystem-release-inject",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with opener.open(request, timeout=90) as response:
        body = response.read().decode("utf-8")
        return response.status, (json.loads(body) if body else {})


def asset_download_url(opener, token: str, asset_api_url: str) -> str:
    """私有仓资产下载：先取 302 的签名地址，再不带凭据去下载（带 Authorization 会 403）。"""
    request = urllib.request.Request(
        asset_api_url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/octet-stream", "User-Agent": "testsystem-release-inject"},
    )
    no_redirect = urllib.request.build_opener(urllib.request.ProxyHandler({"https": PROXY, "http": PROXY}), _NoRedirect)
    try:
        no_redirect.open(request, timeout=60)
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location")
        if exc.code in (301, 302, 303, 307, 308) and location:
            return location
        raise
    raise SystemExit("资产下载接口没有返回重定向地址")


def download(opener, url: str, target: Path, expected_size: int) -> Path:
    """断点续传下载：这个网络每几 MB 会掐一次连接，普通整包重试凑不齐 200MB。"""
    if target.exists() and target.stat().st_size == expected_size:
        print(f"  已有完整文件，跳过下载：{target.name}")
        return target
    attempt = 0
    while attempt < 40:
        attempt += 1
        done = target.stat().st_size if target.exists() else 0
        if done >= expected_size:
            break
        headers = {"User-Agent": "testsystem-release-inject"}
        if done:
            headers["Range"] = f"bytes={done}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(request, timeout=120) as response:
                mode = "ab" if done and response.status == 206 else "wb"
                if mode == "wb":
                    done = 0
                with open(target, mode) as handle:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            print(f"  下载中断（第 {attempt} 次）：{exc}；已收 {target.stat().st_size if target.exists() else 0}/{expected_size}")
            time.sleep(1.5)
            continue
        if target.stat().st_size >= expected_size:
            break
        time.sleep(1.0)
    if not target.exists() or target.stat().st_size != expected_size:
        raise SystemExit(f"下载不完整：{target}（{target.stat().st_size if target.exists() else 0}/{expected_size}）")
    return target


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload(opener, token: str, upload_url: str, path: Path) -> dict:
    size = path.stat().st_size
    attempt = 0
    while attempt < 6:
        attempt += 1
        with open(path, "rb") as handle:
            request = urllib.request.Request(
                upload_url,
                data=handle,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    "User-Agent": "testsystem-release-inject",
                },
                method="POST",
            )
            try:
                with opener.open(request, timeout=1800) as response:
                    return json.loads(response.read().decode("utf-8") or "{}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                print(f"  上传中断（第 {attempt} 次）：{exc}")
                time.sleep(3)
    raise SystemExit(f"上传失败：{path.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="给 Release 补注产线数据（每次发版的标准步骤）")
    parser.add_argument("--tag", required=True, help="已发布的 tag，如 v0.9.0")
    parser.add_argument("--repo", default="cyx921116/testsystem")
    parser.add_argument("--data-dir", default=str(REPO_ROOT / "src" / "data"), help="现网数据目录（默认 src/data）")
    parser.add_argument("--work-dir", default="", help="下载/注入的工作目录（默认系统临时目录下 release-inject-<tag>）")
    parser.add_argument("--only", choices=["windows", "linux"], default="", help="只处理某个平台的包")
    parser.add_argument("--keep-credentials", action="store_true",
                        help="保留 users 表与会话密钥（默认脱敏；仅限确实要连账号分发的场合）")
    parser.add_argument("--skip-upload", action="store_true", help="只下载并注入，不上传（排查用）")
    arguments = parser.parse_args()

    data_dir = Path(arguments.data_dir)
    if not data_dir.is_dir():
        raise SystemExit(f"找不到产线数据目录：{data_dir}")
    work_dir = Path(arguments.work_dir) if arguments.work_dir else Path(tempfile.gettempdir()) / f"release-inject-{arguments.tag}"
    work_dir.mkdir(parents=True, exist_ok=True)

    token = github_token()
    api_opener = opener_for(PROXY)
    print(f"Release: {arguments.repo}@{arguments.tag}  数据: {data_dir}  工作目录: {work_dir}")

    status, release = api(api_opener, token, "GET", f"https://api.github.com/repos/{arguments.repo}/releases/tags/{arguments.tag}")
    if status != 200:
        raise SystemExit(f"取 Release 失败：{status} {release}")
    release_id = release["id"]
    assets = [asset for asset in release["assets"]
              if asset["name"].endswith((".zip", ".tar.gz"))
              and (not arguments.only or arguments.only in asset["name"])]
    if not assets:
        raise SystemExit("Release 上没有找到 zip / tar.gz 资产")

    for asset in assets:
        name = asset["name"]
        print(f"\n== {name}（{asset['size'] / 1024 / 1024:.1f} MB）==")
        target = work_dir / name
        marker = target.with_name(target.name + ".injected")
        if marker.exists() and target.exists():
            # 注入后包会变大，不能再拿 asset["size"] 判断“下载完整”：用标记文件跳过重复下载/注入
            print("  已注入过（存在 .injected 标记），跳过下载与注入；要重做就删掉标记文件")
        else:
            if not (target.exists() and target.stat().st_size == asset["size"]):
                url = asset_download_url(api_opener, token, asset["url"])
                print("  下载中（支持断点续传）…")
                download(api_opener, url, target, asset["size"])
            print(f"  注入产线数据{'（脱敏）' if not arguments.keep_credentials else '（保留账号）'}…")
            inject_data(target, data_dir, sanitize=not arguments.keep_credentials)
            marker.write_text("injected", encoding="utf-8")
        digest = sha256_of(target)
        print(f"  注入完成：{target.name} sha256={digest[:16]}… size={target.stat().st_size / 1024 / 1024:.1f} MB")

        if arguments.skip_upload:
            print("  --skip-upload：不上传")
            continue
        print("  删除 Release 上的旧资产…")
        status, payload = api(api_opener, token, "DELETE", asset["url"])
        if status not in (200, 204, 404):
            # 404 = 上一次跑到一半已经删掉了（上传失败重跑时常见），可以继续上传
            raise SystemExit(f"删除旧资产失败：{status} {payload}")
        print("  上传新资产…")
        uploaded = upload(api_opener, token, f"https://uploads.github.com/repos/{arguments.repo}/releases/{release_id}/assets?name={name}", target)
        remote_digest = str(uploaded.get("digest") or "")
        if remote_digest and remote_digest != f"sha256:{digest}":
            raise SystemExit(f"上传后 digest 不一致：远端 {remote_digest} / 本地 sha256:{digest}")
        print(f"  已替换：{uploaded.get('name')}（{uploaded.get('state')}，{uploaded.get('size', 0) / 1024 / 1024:.1f} MB）")

    print("\n完成。发布页：https://github.com/%s/releases/tag/%s" % (arguments.repo, arguments.tag))


if __name__ == "__main__":
    main()
