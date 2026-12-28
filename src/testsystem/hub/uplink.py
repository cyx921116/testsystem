"""厂内 Hub → 云端汇总服务的上报（Uplink）。

淮北这类厂内网络没有公网 IP：Hub 不能被异地访问，所以反过来由 Hub **主动出站**把数据送到云端。
本模块分两部分：

- ``UplinkJournal``（上行日志）：Hub 每接收一批终端数据，在写自己数据库的同一个事务里把
  **原始载荷**记进 ``sync_outbox``（复用终端那套发件箱），运行包写成
  ``hub-data/sync-outbox/<run_id>.json.gz``。只有启用了云端上报才记，避免永远用不上云端的 Hub 白占磁盘。
- ``UplinkManager``（上报线程）：每一轮「先把主数据追平，再发测试数据」——
  主数据按 Hub 自己的变更日志（changes）做游标，云端只应用更新的版本；
  测试数据按发件箱顺序原样转发到云端的 /api/v1/ingest/*，云端确认后才删除。
  断网、云端重启都不影响厂内测试，恢复后从断点自动补传。

启用之前就已经在 Hub 里的历史报告用 ``backfill`` 从 Hub 的表和报告制品重新拼成运行包补传。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..utils import json_dumps, log_exception, new_id, utc_now, utc_time_before_days
from ..hubsync import ingest as edge_ingest
from ..hubsync import outbox
from ..hubsync.client import HubClient, HubError, HubResponseError, HubUnreachable
from . import master

#: 发件箱里由本模块负责转发的 kind（与终端 → Hub 的 kind 同名，外加审计 / 扫码批量）
UPLINK_KINDS = ("run", "report.state", "flash.batch", "aging.batch", "audit.batch", "scan.batch")

CONFIG_KEY = "uplink"
STATE_KEY = "uplink_state"
DEVICE_KEY = "uplink_device_id"

DEFAULT_UPLINK_CONFIG: dict[str, Any] = {
    "enabled": False,
    "url": "",
    "token": "",
    "interval_seconds": 15,
    "timeout_seconds": 60,
    "verify_tls": True,
}

logger = logging.getLogger("testsystem")

#: 握手缓存时间：云端用 last_seen_at 判断站点在线，60 秒刷新一次足够
HANDSHAKE_TTL_S = 60.0
#: 连不上云端时的重试间隔
RETRY_S = 10.0
#: 一轮里最多连发多少条测试数据
DATA_BATCH = 20
#: 主数据一个上报请求的上限：条数与字节数（流程定义一条可达几十 KB，必须按字节截断）
MASTER_MAX_ITEMS = 500
MASTER_MAX_BYTES = 8 * 1024 * 1024


# ---------- 配置与状态（存在 Hub 库的 settings 表里） ----------


def load_config(db: Any) -> dict[str, Any]:
    """读取云端上报配置：默认值 + 已保存值。"""
    stored = db.setting(CONFIG_KEY, None)
    if not isinstance(stored, dict):
        stored = {}
    config = {**DEFAULT_UPLINK_CONFIG, **stored}
    config["interval_seconds"] = max(5, min(600, int(config.get("interval_seconds") or 15)))
    config["timeout_seconds"] = max(3, min(300, int(config.get("timeout_seconds") or 60)))
    return config


def save_config(db: Any, updates: dict[str, Any]) -> dict[str, Any]:
    """保存配置：token 没传（None）表示保留原值，传空字符串表示清除。"""
    current = load_config(db)
    for key, value in updates.items():
        if key not in DEFAULT_UPLINK_CONFIG:
            continue
        if key == "token" and value is None:
            continue
        current[key] = value
    current["enabled"] = bool(current.get("enabled"))
    current["url"] = str(current.get("url") or "").strip().rstrip("/")
    current["token"] = str(current.get("token") or "").strip()
    current["interval_seconds"] = max(5, min(600, int(current.get("interval_seconds") or 15)))
    current["timeout_seconds"] = max(3, min(300, int(current.get("timeout_seconds") or 60)))
    current["verify_tls"] = bool(current.get("verify_tls", True))
    if current["enabled"]:
        if not current["url"]:
            raise ValueError("请先填写云端地址")
        if not current["token"]:
            raise ValueError("请先填写站点 token")
        HubClient(current["url"], current["token"], timeout=5, verify_tls=current["verify_tls"])  # 只做地址校验
    db.save_setting(CONFIG_KEY, current)
    return current


def public_config(config: dict[str, Any]) -> dict[str, Any]:
    """给页面的配置：不返回 token 明文，只告诉页面是否已设置。"""
    return {
        "enabled": bool(config.get("enabled")),
        "url": config.get("url") or "",
        "interval_seconds": int(config.get("interval_seconds") or 15),
        "timeout_seconds": int(config.get("timeout_seconds") or 60),
        "verify_tls": bool(config.get("verify_tls", True)),
        "has_token": bool(config.get("token")),
    }


def get_state(db: Any) -> dict[str, Any]:
    """上报状态（游标、最近成功/失败等）。"""
    stored = db.setting(STATE_KEY, None)
    return dict(stored) if isinstance(stored, dict) else {}


def set_state(db: Any, **values: Any) -> None:
    """更新部分状态字段。"""
    state = get_state(db)
    state.update(values)
    db.save_setting(STATE_KEY, state)


def device_id(db: Any) -> str:
    """本台 Hub 的设备 ID：首次调用时生成并持久化（云端用它把 token 绑定到这一台 Hub）。"""
    value = str(db.setting(DEVICE_KEY, "") or "")
    if value:
        return value
    value = new_id("hub")
    db.save_setting(DEVICE_KEY, value)
    return value


# ---------- 上行日志 ----------


class UplinkJournal:
    """把 Hub 收到的终端数据原样记进发件箱（调用方在写库的事务里调用）。"""

    def __init__(self, db: Any, data_dir: str | Path, on_enqueue: Any = None):
        self.db = db
        self.data_dir = Path(data_dir)
        self.on_enqueue = on_enqueue
        #: 是否记日志：等于「云端上报已启用」。停用期间收到的数据不记（历史报告可以之后补传）
        self.active = False

    def prepare_run(self, run_id: str, payload: dict[str, Any]) -> str:
        """运行包太大，先写成文件再在事务里记路径；写文件在事务之外，不占数据库写锁。"""
        return edge_ingest.write_bundle(self.data_dir, run_id, payload)

    def record_run(self, connection: sqlite3.Connection, run_id: str, relative: str) -> None:
        """运行包入队（调用方负责事务）；相对路径由 prepare_run 得到。"""
        outbox.enqueue_bundle(connection, "run", run_id, relative)
        self._notify()

    def record(
        self,
        connection: sqlite3.Connection,
        kind: str,
        entity_key: str,
        payload: dict[str, Any],
        *,
        depends_on: str | None = None,
    ) -> None:
        """小载荷（报告状态、烧录/老化/审计批量）入队（调用方负责事务）。"""
        outbox.enqueue_master(connection, kind, entity_key, payload, depends_on=depends_on)
        self._notify()

    def _notify(self) -> None:
        if self.on_enqueue is not None:
            self.on_enqueue()


# ---------- 主数据：从变更日志取待上报的变更 ----------


def pending_relay(
    db: Any, since: int, *, max_items: int = MASTER_MAX_ITEMS, max_bytes: int = MASTER_MAX_BYTES
) -> tuple[list[dict[str, Any]], int, int]:
    """读取游标之后的主数据变更，返回（待上报条目、新的游标、Hub 当前最新版本）。

    日志里同一实体的多次修改只报最新的一条（内容取实体当前状态），首次全量同步不会因为
    历史修改次数多而变大。条目按最新版本升序累加，超过字节上限就截断；游标只推进到最后一条
    已报出的实体版本，没报到的实体留到下一轮。

    固件不参与上报（云端不保存固件文件）：在 SQL 里就排除掉，不让它们占条数名额或卡住游标。
    """
    rows = db.all(
        "SELECT revision, entity, key, changed_at FROM changes WHERE revision > ? AND entity NOT IN ('firmware', 'user') "
        "ORDER BY revision LIMIT ?",
        (int(since), max(1, int(max_items))),
    )
    latest_row = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")
    latest = int(latest_row["revision"] if latest_row else 0)
    if not rows:
        return [], int(since), latest
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        signature = (str(row["entity"]), str(row["key"]))
        if signature not in newest or int(row["revision"]) > int(newest[signature]["revision"]):
            newest[signature] = dict(row)
    items: list[dict[str, Any]] = []
    used = 0
    cursor = int(since)
    for signature in sorted(newest, key=lambda name: int(newest[name]["revision"])):
        row = newest[signature]
        entity, key = signature
        revision = int(row["revision"])
        current = master.load_entity(db, entity, key)
        if current is None:
            item: dict[str, Any] = {
                "revision": revision,
                "entity": entity,
                "key": key,
                "op": "delete",
                "changed_at": row["changed_at"],
                "payload": {"deleted": True},
            }
        else:
            item = {
                "revision": revision,
                "entity": entity,
                "key": key,
                "op": "delete" if current["deleted_at"] else "upsert",
                "changed_at": row["changed_at"],
                "payload": master.entity_payload(entity, current),
            }
        size = len(json_dumps(item))
        if items and used + size > max_bytes:
            break
        items.append(item)
        used += size
        cursor = revision
    return items, cursor, latest


# ---------- 上报线程 ----------


class UplinkManager:
    """云端上报的后台任务、状态查询与人工操作入口。"""

    def __init__(self, db: Any, data_dir: str | Path, storage: Any = None):
        """``storage`` 是 Hub 的报告制品目录：补传历史报告时要从里面读回报告 JSON。"""
        self.db = db
        self.data_dir = Path(data_dir)
        self.storage = storage
        self.journal = UplinkJournal(db, data_dir, on_enqueue=self.wake)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_handshake = 0.0
        self._master_retry_at = 0.0
        self._last_purge = 0.0

    # ---------- 生命周期 ----------

    def reload(self) -> None:
        """从数据库重新读启用开关（服务启动、以及页面保存配置后调用）。"""
        self.journal.active = bool(load_config(self.db).get("enabled"))

    def start(self) -> None:
        """启动上报线程（幂等）；停用状态下线程只是低频等待，改配置后立即生效。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.reload()
        try:
            outbox.release_stale_claims(self.db, 10)
            outbox.purge_acked(self.db, 7)
        except sqlite3.Error:
            log_exception()
        self._thread = threading.Thread(target=self._loop, name="hub-uplink", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止上报线程（最多等 5 秒）。"""
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(5)
        self._thread = None

    def wake(self) -> None:
        """让上报线程立即跑一轮（页面点「立即上报」、或发件箱里进了新数据）。"""
        self._wake.set()

    # ---------- 配置与连接 ----------

    def _client(self, config: dict[str, Any], *, require_enabled: bool = True) -> HubClient | None:
        """按配置构造云端客户端；未启用（``require_enabled``）或缺少地址/token 时返回 None。"""
        if (require_enabled and not config.get("enabled")) or not config.get("url") or not config.get("token"):
            return None
        return HubClient(
            str(config["url"]),
            str(config["token"]),
            timeout=float(config.get("timeout_seconds") or 60),
            verify_tls=bool(config.get("verify_tls", True)),
        )

    def _prepare(self, *, force_handshake: bool = False) -> HubClient | None:
        """读取配置并（按需）握手；返回可用客户端，没有配置时返回 None。"""
        config = load_config(self.db)
        client = self._client(config)
        if client is None:
            return None
        now = time.monotonic()
        if force_handshake or now - self._last_handshake > HANDSHAKE_TTL_S:
            self._handshake(client)
            self._last_handshake = now
        return client

    def _handshake(self, client: HubClient) -> dict[str, Any]:
        """和云端握手：绑定本机设备 ID，记下云端版本与所属站点；成功即认为之前的连接类错误已恢复。"""
        info = client.handshake(device_id(self.db), "")
        set_state(
            self.db,
            cloud_version=str(info.get("hub_version") or ""),
            site_code=str(info.get("site_code") or ""),
            cloud_server_time=str(info.get("server_time") or ""),
            last_success_at=utc_now(),
            last_error="",
        )
        return info

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """页面保存配置：落库、刷新启用开关并立刻跑一轮。"""
        config = save_config(self.db, updates)
        self.reload()
        self.wake()
        return public_config(config)

    def test_connection(self) -> dict[str, Any]:
        """页面「测试连接」：强制握手并返回云端信息；地址或 token 没填时抛 ValueError。

        不要求先打开「启用」：填完地址和站点 token 就能先验证连不连得上、token 对不对，再决定启用。
        """
        config = load_config(self.db)
        client = self._client(config, require_enabled=False)
        if client is None:
            raise ValueError("请先填写云端地址和站点 token")
        info = self._handshake(client)
        self._last_handshake = time.monotonic()
        return info

    # ---------- 一轮上报 ----------

    def run_once(self) -> str:
        """跑一轮：先推一批主数据，主数据追平后再发一条测试数据。

        返回 master / ok / idle / retry / disabled；网络错误向上抛（HubUnreachable），由循环统一退避。
        """
        client = self._prepare()
        if client is None:
            return "disabled"
        if self._relay_master(client):
            return "master"
        row = outbox.claim_next(self.db, UPLINK_KINDS)
        if row is None:
            return "idle"
        outcome = edge_ingest.push_outbox_row(self.db, client, row, self.data_dir)
        if outcome == "retry":
            # 发件箱已按退避安排重试；把原因同步到状态里，页面上能看到为什么在等
            latest = self.db.one("SELECT last_error FROM sync_outbox WHERE id = ?", (row["id"],))
            self._mark_error(str((latest["last_error"] if latest else "") or "云端暂时不可用，稍后重试"))
            return "retry"
        if outcome == "error":
            return "error"
        if str(row["kind"]) == "run":
            # 记下“这份报告已经在云端”：补传历史报告按它筛选，不会重复报
            self.db.execute(
                "UPDATE reports SET cloud_synced_at = ? WHERE run_id = ? AND cloud_synced_at IS NULL",
                (utc_now(), str(row["entity_key"])),
            )
        set_state(self.db, last_success_at=utc_now(), last_error="")
        return "ok"

    def _relay_master(self, client: HubClient) -> bool:
        """推一批主数据变更；返回这一轮是否真的发了（发了就让下一轮接着追）。"""
        if time.monotonic() < self._master_retry_at:
            return False
        state = get_state(self.db)
        cursor = int(state.get("master_cursor") or 0)
        changes, next_cursor, latest = pending_relay(self.db, cursor)
        if not changes:
            return False
        try:
            result = client.push_uplink_master({"since": cursor, "latest": latest, "changes": changes})
        except HubResponseError as exc:
            self._master_retry_at = time.monotonic() + RETRY_S
            self._mark_error(f"云端拒绝了主数据上报：{exc}")
            if exc.status in (401, 403):
                # 凭据问题（token 被重置、站点接入被停用）：不推进游标，修好 token 后这一批原样重发
                return False
            # 云端明确拒绝这一批内容（请求不合法等）：重试没有意义。记下原因并越过这一批，
            # 否则一条坏数据会永远堵住后面的主数据；测试数据照常上报
            self._record_error("master", f"revision {cursor + 1}~{next_cursor}", str(exc))
            set_state(self.db, master_cursor=next_cursor, master_latest=latest)
            return False
        except HubUnreachable:
            self._master_retry_at = time.monotonic() + RETRY_S
            raise
        rejected = (result.get("failed") if isinstance(result, dict) else None) or []
        for item in rejected:
            # 云端收下了整批，但其中几条内容有问题被单独拒绝：记下来给页面看，其余的照常生效
            self._record_error(
                f"master.{item.get('entity')}", str(item.get("key") or ""), str(item.get("message") or "云端拒绝了这条主数据")
            )
        if rejected:
            self._mark_error(f"有 {len(rejected)} 条主数据被云端拒绝，详见「上报失败」列表")
        set_state(self.db, master_cursor=next_cursor, master_latest=latest)
        return True

    def _loop(self) -> None:
        """上报循环：有积压时连发（每轮最多 20 条），空闲时按间隔轮询；出站连不上时退避。"""
        while not self._stop.is_set():
            interval = 15.0
            processed = 0
            try:
                outbox.release_stale_claims(self.db, 10)
                if time.monotonic() - self._last_purge > 3600:
                    outbox.purge_acked(self.db, 7)
                    self._last_purge = time.monotonic()
                config = load_config(self.db)
                self.journal.active = bool(config.get("enabled"))
                interval = float(config.get("interval_seconds") or 15)
                if not config.get("enabled"):
                    self._sleep(5.0)
                    continue
                while processed < DATA_BATCH and not self._stop.is_set():
                    outcome = self.run_once()
                    if outcome in {"idle", "retry", "disabled"}:
                        break
                    processed += 1
            except HubUnreachable as exc:
                self._mark_error(str(exc))
                self._sleep(RETRY_S)
                continue
            except HubError as exc:
                # token 失效、设备被停用等可预期错误：记录并等下一轮，不打印堆栈
                self._mark_error(str(exc))
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
            self._sleep(1.0 if processed else interval)

    def _sleep(self, seconds: float) -> None:
        """可被 wake()/stop() 打断的等待。"""
        self._wake.wait(timeout=max(0.5, seconds))
        self._wake.clear()

    def _mark_error(self, message: str) -> None:
        """记录最近一次上报错误（状态页显示）并持久化。

        ``HubClient`` 是终端和 Hub 共用的，它的连接错误写的是“连接 Hub 失败”；这里对端是云端，换个说法，
        免得在 Hub 的「云端上报」页面上让人以为是厂内 Hub 连不上。
        """
        message = str(message).replace("连接 Hub 失败", "连接云端失败")
        set_state(self.db, last_error=message[:500], last_error_at=utc_now())

    def _record_error(self, entity: str, key: str, message: str) -> None:
        self.db.execute(
            "INSERT INTO sync_errors(entity, entity_key, revision, message, payload_json, created_at) "
            "VALUES (?, ?, 0, ?, '{}', ?)",
            (entity, str(key)[:200], str(message)[:1000], utc_now()),
        )

    # ---------- 补传历史报告 ----------

    def backfill(self, days: int = 0, limit: int = 5000) -> dict[str, Any]:
        """把还没有云端确认标记的报告重新拼成运行包加入上报队列。

        ``days`` 为 0 表示全部；只处理 ``cloud_synced_at`` 为空的报告，所以可以重复执行、随时中断。
        在回收站里的报告会连带补一条「移入回收站」的状态事件，保证云端状态与厂内一致。
        """
        where = ["cloud_synced_at IS NULL"]
        params: list[Any] = []
        if days and days > 0:
            where.append("finished_at >= ?")
            params.append(utc_time_before_days(days))
        params.append(max(1, min(20000, int(limit))))
        limit_used = int(params[-1])
        rows = self.db.all(
            f"SELECT report_no, run_id, deleted_at FROM reports WHERE {' AND '.join(where)} "
            f"ORDER BY finished_at LIMIT ?",
            tuple(params),
        )
        queued = skipped = failed = 0
        for row in rows:
            run_id = str(row["run_id"])
            if self.db.one(
                "SELECT 1 FROM sync_outbox WHERE kind = 'run' AND entity_key = ? AND acked_at IS NULL", (run_id,)
            ):
                skipped += 1  # 已经在队列里（含正在发送的）
                continue
            try:
                bundle = rebuild_run_bundle(self.db, self.storage, run_id)
                relative = edge_ingest.write_bundle(self.data_dir, run_id, bundle)
            except (OSError, ValueError, EOFError, json.JSONDecodeError, sqlite3.Error) as exc:
                # 报告文件丢失、制品损坏等：这一份补不了，记日志后继续下一份
                logger.warning("历史报告 %s 无法加入上报队列：%s", row["report_no"], exc)
                failed += 1
                continue
            try:
                with self.db.transaction() as connection:
                    outbox.enqueue_bundle(connection, "run", run_id, relative)
                    if row["report_no"] and row["deleted_at"]:
                        edge_ingest.enqueue_report_state(connection, str(row["report_no"]), "delete", run_id)
            except sqlite3.Error:
                edge_ingest.drop_bundle(self.data_dir, relative)
                failed += 1
                continue
            queued += 1
        self.wake()
        return {
            "queued": queued,
            "skipped": skipped,
            "failed": failed,
            "total": len(rows),
            "more": len(rows) >= limit_used,
        }

    # ---------- 状态与人工处理 ----------

    def status(self) -> dict[str, Any]:
        """状态页数据：配置、连接、主数据游标、队列与失败记录数。"""
        config = load_config(self.db)
        state = get_state(self.db)
        pending = outbox.pending_counts(self.db)
        # 「最新版本」与 pending_relay 同口径：固件、终端账号不上报，不计入（过滤条件改动时两处一起改）。
        # 按全部变更取最大值的话，最后几条恰好是固件/账号时游标永远追不上，页面会一直标着「落后」
        latest_row = self.db.one(
            "SELECT COALESCE(MAX(revision), 0) AS revision FROM changes WHERE entity NOT IN ('firmware', 'user')"
        )
        unsynced = self.db.one("SELECT COUNT(*) AS count FROM reports WHERE cloud_synced_at IS NULL")["count"]
        errors = self.db.one("SELECT COUNT(*) AS count FROM sync_errors WHERE resolved_at IS NULL")["count"]
        return {
            "config": public_config(config),
            "device_id": device_id(self.db),
            "cloud_version": state.get("cloud_version") or "",
            "site_code": state.get("site_code") or "",
            "master_cursor": int(state.get("master_cursor") or 0),
            "master_latest": int(latest_row["revision"] if latest_row else 0),
            "last_success_at": state.get("last_success_at") or "",
            "last_error": state.get("last_error") or "",
            "last_error_at": state.get("last_error_at") or "",
            "oldest_pending": outbox.oldest_pending(self.db),
            "pending": pending,
            "pending_total": sum(pending.values()),
            "reports_unsynced": int(unsynced),
            "errors": int(errors),
        }

    def list_errors(self, limit: int = 100) -> list[dict[str, Any]]:
        """未忽略的上报失败记录。"""
        rows = self.db.all(
            "SELECT id, entity, entity_key, message, created_at FROM sync_errors "
            "WHERE resolved_at IS NULL ORDER BY id DESC LIMIT ?",
            (max(1, min(500, limit)),),
        )
        return [dict(row) for row in rows]

    def dismiss_error(self, error_id: int) -> bool:
        """忽略一条失败记录（只是不在页面显示；对应的报告仍可用「上传历史报告」重新补传）。

        返回是否真的改到一行：记录不存在时是 False，接口据此回 404 而不是假装成功。
        """
        return (
            self.db.execute("UPDATE sync_errors SET resolved_at = ? WHERE id = ?", (utc_now(), int(error_id))) > 0
        )


def rebuild_run_bundle(db: Any, storage: Any, run_id: str) -> dict[str, Any]:
    """从 Hub 自己的表和报告制品重新拼出一个运行包（与终端上传的结构一致）。

    用于补传启用云端上报之前就已经在 Hub 里的历史报告——那时没有记上行日志，原始包已经不在了。
    报告 JSON 从制品目录原样读回，内容哈希与首次上传时一致，云端按报告号去重不会产生重复。
    """
    report = db.one("SELECT * FROM reports WHERE run_id = ?", (run_id,))
    run = db.one("SELECT * FROM test_runs WHERE id = ?", (run_id,))
    if report is None or run is None:
        raise ValueError(f"运行不存在：{run_id}")
    if storage is None:
        raise ValueError("未配置报告制品目录")
    items = [dict(row) for row in db.all("SELECT * FROM test_items WHERE run_id = ? ORDER BY sequence, item_id", (run_id,))]
    controls = [dict(row) for row in db.all("SELECT * FROM control_events WHERE run_id = ? ORDER BY path", (run_id,))]
    flashes = [
        dict(row) for row in db.all("SELECT * FROM flash_records WHERE run_id = ? ORDER BY local_id", (run_id,))
    ]
    snapshot: dict[str, Any] = {}
    if run["flow_snapshot_hash"]:
        snapshot_row = db.one(
            "SELECT definition_json FROM flow_snapshots WHERE hash = ?", (run["flow_snapshot_hash"],)
        )
        if snapshot_row is not None:
            snapshot = json.loads(snapshot_row["definition_json"] or "{}")
    report_json = storage.load_json(storage.read_report(report["artifact_path"]))
    return {
        "device": {"device_id": run["device_id"] or ""},
        "run": {
            "id": run["id"],
            "station": run["station_code"],
            "sn": run["sn"],
            "product_model": run["product_model"],
            "flow_uid": run["flow_uid"] or "",
            "flow_version": int(run["flow_version"] or 0),
            "flow_hash": run["flow_hash"] or "",
            "flow_snapshot_hash": run["flow_snapshot_hash"] or "",
            "script_snapshot": snapshot,
            "operator": run["operator"],
            "status": run["status"],
            "error": run["error"],
            "debug": int(run["debug"] or 0),
            "started_at": run["started_at"],
            "finished_at": run["finished_at"],
            "duration_ms": int(run["duration_ms"] or 0),
            "clock_skew_ms": int(run["clock_skew_ms"] or 0),
        },
        "items": items,
        "images": storage.read_report_images(report["artifact_path"]),
        "attachments": storage.read_report_attachments(report["artifact_path"]),
        "controls": controls,
        "flash_records": flashes,
        "report": {
            "report_no": report["report_no"],
            "status": report["status"],
            "summary": json.loads(report["summary_json"] or "{}"),
            "report_json": report_json,
            "started_at": report["started_at"],
            "finished_at": report["finished_at"],
            "duration_ms": int(report["duration_ms"] or 0),
            "mes_status": report["mes_status"] or "",
        },
    }
