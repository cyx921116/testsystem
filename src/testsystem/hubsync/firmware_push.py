"""本地固件变更推送到 Hub 固件仓（与 Hub → 本机的 ``firmware_sync`` 配合实现双向同步）。

同步策略（「两边都能改、以最新版本为准」）：
- 本机固件仓 ``firmware.json`` 里每个固件名维护一个内容签名水位（``settings.fw_push_watermarks``）：
  本机页面/接口登记、上传、切当前版、删除都会改变签名，与水位不同即被识别为本地改动并推给 Hub；
- Hub 下发的固件由 ``firmware_sync`` 安装/删除后调用 ``mark_synced_name`` 把水位对齐到本机最新签名，
  避免「刚从 Hub 拉下来又被推回 Hub」的回环；
- 上传顺序：先把 Hub 缺失的版本文件传上去，最后把本机当前 active 版本在 Hub 上激活，
  保证 Hub 最终发布的当前版本就是本机最后选择的版本。Hub 落库后照常走 ``changes`` 广播到其它终端。
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from .. import flasher
from ..utils import json_dumps, sha256_json
from .client import HubClient, HubError, HubResponseError

WATERMARK_KEY = "fw_push_watermarks"


def _entries_by_name() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in flasher.load_firmware_index():
        name = str(item.get("name") or "").strip()
        if name:
            grouped[name].append(item)
    return grouped


def _sig(entries: list[dict[str, Any]]) -> str:
    rows = sorted(
        (
            str(item.get("version") or ""),
            str(item.get("sha256") or ""),
            str(item.get("product_model") or ""),
            str(item.get("component") or ""),
            str(item.get("description") or ""),
            1 if item.get("active") else 0,
        )
        for item in entries
    )
    return sha256_json(rows)


def _watermarks(db: Any) -> dict[str, str]:
    stored = db.setting(WATERMARK_KEY, {})
    return dict(stored) if isinstance(stored, dict) else {}


def _save_watermarks(db: Any, state: dict[str, str]) -> None:
    db.save_setting(WATERMARK_KEY, state)


def mark_synced_name(db: Any, name: str) -> None:
    """Hub 下发的固件变更已落到本机固件仓后调用：把水位对齐到当前本机内容，不再回推。"""
    state = _watermarks(db)
    entries = _entries_by_name().get(name)
    if entries:
        state[name] = _sig(entries)
    else:
        state.pop(name, None)
    _save_watermarks(db, state)


def _local_blob_bytes(entry: dict[str, Any]) -> bytes:
    stored_name = str(entry.get("stored_name") or "")
    path = flasher.firmware_dir() / "blobs" / stored_name
    if not path.is_file():
        raise HubError(f"本地固件文件缺失：{entry.get('name')} ({stored_name})")
    return path.read_bytes()


def run_firmware_push(db: Any, client: HubClient, *, max_names: int = 4) -> int:
    """把本机有改动而水位未对齐的固件名推给 Hub，返回本次推送的固件名个数。"""
    if not hasattr(client, "upload_firmware_bytes"):
        return 0
    grouped = _entries_by_name()
    watermarks = _watermarks(db)
    dirty: list[str] = []
    for name, entries in sorted(grouped.items()):
        if watermarks.get(name) != _sig(entries):
            dirty.append(name)
    for name in sorted(set(watermarks) - set(grouped)):
        dirty.append(name)
    if not dirty:
        return 0

    pushed = 0
    for name in dirty[: max(1, int(max_names))]:
        entries = grouped.get(name) or []
        if not entries:
            try:
                client.delete_firmware_remote(name)
            except HubResponseError as exc:
                if exc.status == 404:
                    pass
                elif exc.status == 409:
                    # Hub 上仍被流程引用：保留水位差异，稍后重试
                    continue
                else:
                    raise
            watermarks.pop(name, None)
            _save_watermarks(db, watermarks)
            pushed += 1
            continue

        ordered = sorted(entries, key=lambda item: (1 if item.get("active") else 0, str(item.get("version") or "")))
        for entry in ordered:
            version = str(entry.get("version") or "").strip()
            meta: dict[str, Any] | None
            try:
                meta = client.get_firmware_manifest(name, version)
            except HubResponseError as exc:
                if exc.status == 404:
                    meta = None
                else:
                    raise
            if meta is None:
                blob_path = flasher.firmware_dir() / "blobs" / str(entry.get("stored_name") or "")
                if not blob_path.is_file():
                    # 本机历史遗留的无文件登记项没法上传：跳过这一版，别卡住其它固件与流程同步
                    continue
                client.upload_firmware_bytes(
                    name,
                    blob_path.read_bytes(),
                    version=version,
                    product_model=str(entry.get("product_model") or ""),
                    component=str(entry.get("component") or ""),
                    description=str(entry.get("description") or ""),
                    set_active=False,
                )
                pushed += 1

        active_entry = next((item for item in entries if item.get("active")), ordered[-1])
        active_blob = flasher.firmware_dir() / "blobs" / str(active_entry.get("stored_name") or "")
        if not active_blob.is_file():
            watermarks[name] = _sig(_entries_by_name().get(name) or entries)
            _save_watermarks(db, watermarks)
            continue
        try:
            current = client.get_firmware_manifest(name)
        except HubResponseError as exc:
            if exc.status != 404:
                raise
            current = None
        if current is None or str(current.get("sha256") or "").lower() != str(active_entry.get("sha256") or "").lower():
            client.activate_firmware_sha(name, str(active_entry["sha256"]))
            pushed += 1

        # 本地当前内容对应的 active 指针与上面推上去的 active_entry 一致；若本地在推送期间又改了，
        # 重新计算一次签名保证下一轮还会按最新内容再推
        latest_entries = _entries_by_name().get(name) or entries
        watermarks[name] = _sig(latest_entries)
        _save_watermarks(db, watermarks)
    return pushed
