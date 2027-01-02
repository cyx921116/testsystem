"""终端侧机器文件库同步（P8）：把 Hub 机型库按 sha256 差异拉到本机运行数据目录；只增改不删，revision 未变跳过。"""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from . import master

logger = logging.getLogger("testsystem")

#: sync_state 状态键：上次成功应用到的各机型清单 revision
_STATE_KEY = "machine_files_sync"
#: 派生索引文件名，不参与比对
_MANIFEST_NAME = "manifest.json"
#: 清单路径清洗：只拒绝精确的当前/上级段与盘符段
_DANGER = {".", ".."}


def _checked_rel(raw: str) -> str | None:
    parts = [part for part in str(raw or "").replace("\\", "/").split("/") if part]
    if not parts or any(part in _DANGER for part in parts) or any(":" in part for part in parts):
        return None
    return "/".join(parts)


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _local_sha_map(root: Path) -> dict[str, str]:
    """本机机型目录的 ``相对路径 → sha256``（目录不存在时为空；派生索引不参与比对）。"""
    result: dict[str, str] = {}
    if not root.is_dir():
        return result
    for path in root.rglob("*"):
        if path.is_file() and path.name != _MANIFEST_NAME:
            result[path.relative_to(root).as_posix()] = _sha256_of(path)
    return result


def apply_snapshot(db: Any, client: Any, machine_root: Path) -> int:
    """一轮同步：取清单、哈希本机、下载差异；返回下载文件数。

    ``client`` 是 HubClient（或测试替身），需提供 ``get_machine_files_manifest`` 与
    ``download_machine_file``；``machine_root`` 是本机 machine_files 根目录。
    清单 GET 每轮都做（便宜）；各机型 revision 与上次一致时跳过文件哈希与下载（贵的那部分）。
    """
    state = master.get_state(db, _STATE_KEY, {}) or {}
    previous = {str(key): int(value or 0) for key, value in dict(state.get("revisions") or {}).items()}
    reply = client.get_machine_files_manifest()
    collections = [dict(item) for item in (reply.get("collections") or [])]
    revisions = {str(item.get("model") or "").strip(): int(item.get("revision") or 0) for item in collections}
    if previous and revisions == previous:
        # 清单没变：不做文件哈希与下载
        return 0
    downloaded = 0
    for item in collections:
        model = str(item.get("model") or "").strip()
        rel_model = _checked_rel(model)
        if rel_model is None or "/" in rel_model:
            continue
        model_root = machine_root / rel_model
        local = _local_sha_map(model_root)
        for entry in [dict(entry) for entry in (item.get("files") or [])]:
            rel = _checked_rel(str(entry.get("path") or ""))
            sha = str(entry.get("sha256") or "").strip().lower()
            size = max(0, int(entry.get("bytes") or 0))
            if not rel or not sha:
                continue
            if local.get(rel) == sha:
                continue
            with client.download_machine_file(model, rel, sha, size) as temp_path:
                target = model_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic = target.with_name(f".{target.name}.tmp")
                atomic.write_bytes(temp_path.read_bytes())
                os.replace(atomic, target)
            downloaded += 1
            logger.info("机器文件 %s/%s 已从主服务端更新（清单 revision %s）", model, rel, item.get("revision"))
    master.set_state(db, _STATE_KEY, {"revisions": revisions})
    return downloaded
