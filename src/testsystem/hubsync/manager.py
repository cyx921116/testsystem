"""终端同步管理器：后台线程负责主数据推送 / 拉取、测试数据上行、实时心跳与查找主服务端。

线程模型：
- master 线程：串行处理 master.* outbox（依赖顺序：产品/工站先于流程），只管把本地改动推上去；
- pull 线程：长轮询等主服务端下发的变更，拿到就应用；排队的固件也在这里下载、校验、登记；
- ingest 线程：处理 run / report.state / flash / aging 等发件箱数据，队列空时补传审计日志与扫码记录；
- status 线程：发心跳（在测 / 调试 / 老化 / 烧录时 3 秒一次，空闲 30 秒一次，状态一变立刻发），
  让主服务端的实时看板看到本机的在测产品与进度；
- discovery 线程：没有地址、或填的地址连续 5 分钟连不上时，每 30 秒在局域网里找一次主服务端（自动查找）；
- 前四个线程只在配置启用且地址齐全时工作，断网时退避重试，不影响测试执行。

设备 token 不必由人填：手里没有 token（新装的终端），或握手时服务端说 token 失效了（管理员重置、被另一台终端顶替），
就凭接入码（服务端开放接入时不用码）自助登记换一个新的，见 ``_connect`` / ``_enroll``。

页面通过 ``status()`` 读取状态，通过 ``wake()`` 立即触发一轮同步。报告落库这类拿不到管理器的地方用
``wake_ingest_active()``：上传线程的空闲等待用的是自己的事件（``_wake_ingest``），不会被别的线程先一步
“抢走”唤醒——测试一结束运行包就发出去，实时看板不用等它下一轮巡检（最长 10 秒）。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import data_dir
from ..utils import json_dumps, new_id, utc_now, log_exception
from . import discovery, firmware as firmware_sync
from . import firmware_push, hub_settings, ingest, machine_files, master, outbox, status
from . import sn_guard as sn_guard_sync
from .client import HubClient, HubError, HubResponseError, HubUnreachable

import logging

logger = logging.getLogger(__name__)

#: 握手缓存时间：Hub 用 last_seen_at 判断在线，60 秒刷新一次足够
HANDSHAKE_TTL_S = 60.0
#: 断网/服务端错误时的最短重试间隔
RETRY_S = 10.0
#: 自助接入被服务端拒绝后，过多久再去问（期间直接沿用上次的原因，不发请求）。管理员在服务端上处理完
#: （重置 token、放行）之后，终端最迟这么久就自己接回去
ENROLL_RETRY_S = 60.0
#: 填了地址却连不上多久，开始在局域网里找主服务端
DISCOVERY_AFTER_S = 300.0
#: 自动查找的间隔，以及查找线程多久看一次条件
DISCOVERY_INTERVAL_S = 30.0
DISCOVERY_TICK_S = 5.0
#: 长轮询在服务端的挂起秒数：有变更立即返回，没有就等到超时再发下一次（不超过页面配置的同步间隔）
LONG_POLL_S = 25.0
#: 有固件在排队（下载 / 重试）时长轮询改短，好及时处理到期的固件
FIRMWARE_POLL_S = 5.0
#: 心跳间隔：有活在跑（在测 / 调试 / 老化 / 烧录）/ 空闲
HEARTBEAT_BUSY_S = 3.0
HEARTBEAT_IDLE_S = 30.0
#: 状态线程多久看一次本机有没有活在跑
HEARTBEAT_TICK_S = 1.0
#: 本进程里正在运行的同步管理器：执行器收尾、补传历史这些地方拿不到 app 里的 sync_manager，靠它唤醒上传线程
_active: list["SyncManager"] = []


def wake_ingest_active() -> int:
    """叫醒本进程所有在跑的上传线程，立刻发送刚排进发件箱的数据；返回叫醒了几个。没启用同步时什么也不做。"""
    woken = 0
    for manager in list(_active):
        manager.wake_ingest()
        woken += 1
    return woken


class SyncManager:
    """同步后台任务与状态查询。"""

    def __init__(self, source: Any):
        # 数据库对象或返回它的函数：与 AuditLog/BackupManager 一样，测试替换全局 database 后自动跟随
        self._source = source
        self._stop = threading.Event()
        self._wake = threading.Event()
        # 上传线程专用：只被“有新数据要发”置位，四个线程共用一个事件时这条唤醒可能被正巧在睡的别的线程消耗掉
        self._wake_ingest = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_handshake = 0.0
        # 上次握手用的是哪组地址 + token：换过 token（Hub 重置后重新填入）或地址，缓存就不能再复用（见 _handshake_cached）
        self._handshake_for: tuple[str, str] = ("", "")
        self._last_purge = 0.0
        # 握手 / 自助接入同一时刻只让一个线程做：四个线程同时去登记会互相把对方刚拿到的 token 作废
        self._connect_lock = threading.Lock()
        self._handshake_info: dict[str, Any] = {}
        # 自助接入刚被拒：到 _auth_retry_after 之前不再去问服务端，直接报 _auth_error
        self._auth_retry_after = 0.0
        self._auth_error = ""
        # 自动查找主服务端：地址从什么时候开始连不上、上一次查找是什么时候
        self._unreachable_since = 0.0
        self._last_discovery = 0.0

    @property
    def db(self) -> Any:
        return self._source() if callable(self._source) else self._source

    # ---------- 生命周期 ----------

    def start(self) -> None:
        """启动 master / pull / ingest / status / discovery 五个后台线程（幂等）。"""
        if any(thread.is_alive() for thread in self._threads):
            return
        self._stop.clear()
        outbox.release_stale_claims(self.db, 10)
        outbox.purge_acked(self.db, 7)
        for name, target in (
            ("hub-sync-master", self._master_loop),
            ("hub-sync-pull", self._pull_loop),
            ("hub-sync-ingest", self._ingest_loop),
            ("hub-sync-status", self._status_loop),
            ("hub-sync-discovery", self._discovery_loop),
        ):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        if self not in _active:
            _active.append(self)

    def stop(self) -> None:
        """停止后台线程（总共最多等 5 秒）。正卡在网络请求里的线程不再等：它们是守护线程，随进程退出。"""
        self._stop.set()
        self._wake.set()
        self._wake_ingest.set()
        deadline = time.monotonic() + 5.0
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(max(0.1, deadline - time.monotonic()))
        self._threads = []
        if self in _active:
            _active.remove(self)

    def wake(self) -> None:
        """让后台线程立即跑一轮（页面点“立即同步”）。"""
        self._wake.set()
        self._wake_ingest.set()

    def wake_ingest(self) -> None:
        """只叫醒上传线程：有新数据排进了发件箱。"""
        self._wake_ingest.set()

    def config_changed(self) -> None:
        """页面上改了同步配置：忘掉刚被拒的事（可能正是因为没填接入码），立刻重试。"""
        self._auth_retry_after = 0.0
        self._auth_error = ""
        self.wake()

    # ---------- 配置与连接 ----------

    def _client(self, config: dict[str, Any]) -> HubClient | None:
        """按配置构造客户端；未启用或缺少地址/token 时返回 None（token 由 ``_connect`` 负责拿到）。"""
        if not config.get("enabled") or not config.get("url") or not config.get("token"):
            return None
        return HubClient(
            str(config["url"]),
            str(config["token"]),
            timeout=float(config.get("timeout_seconds") or 15),
            verify_tls=bool(config.get("verify_tls", True)),
            ca_cert=str(config.get("ca_cert") or "") or None,
        )

    def _debug_mode(self) -> bool:
        """终端「调试模式」开关（系统设置 debug_mode）：开着时同步与自动查找一律视为停用。

        挡住的是后台推拉与自动发现（这里和 ``_discovery_active``）；运行不进发件箱由
        executor 收尾处的入队判断负责——两条都断，调试期间的数据才真正出不去。
        """
        return bool(self.db.setting("debug_mode", False))

    def _apply_heartbeat_identity(self, reply: dict) -> None:
        """Hub 指派的本机身份（绑定工站 / 下发范围）与本地不一致时，按指派更新本地。

        工位默认值（settings.station_id）只在操作员没在本机显式设置过（source != local）时跟随指派；
        显式设置过的视为本机覆盖。接入配置里的工站编号同步更新（下次握手即一致，不再 409）。
        """
        identity = reply.get("identity")
        if not isinstance(identity, dict):
            return
        assigned_station = str(identity.get("station_code") or "")
        flow_scope = str(identity.get("flow_scope") or "all")
        if not assigned_station:
            return
        changed: list[str] = []
        try:
            config = hub_settings.load_config(self.db)
            if str(config.get("station_code") or "") != assigned_station:
                config["station_code"] = assigned_station
                hub_settings.save_config(self.db, config)
                changed.append(f"接入工站 {assigned_station}")
        except Exception:  # noqa: BLE001 - 配置文件托管（managed keys）时改不动：跳过，握手仍以 Hub 为准
            logger.info("接入配置由配置文件托管，跳过更新接入工站编号")
        if str(self.db.setting("station_id_source") or "") != "local" and str(self.db.setting("station_id") or "") != assigned_station:
            self.db.save_setting("station_id", assigned_station)
            self.db.save_setting("station_id_source", "hub")
            changed.append(f"默认工站 {assigned_station}")
        if flow_scope != str(self.db.setting("device_flow_scope") or "all"):
            self.db.save_setting("device_flow_scope", flow_scope)
            self.db.save_setting("device_flow_scope_source", "hub")
            changed.append("脚本下发范围=" + ("仅本工站" if flow_scope == "station" else "全部流程"))
        if changed:
            logger.info("已按主服务端指派更新本机：%s", "、".join(changed))

    def _apply_policy_template(self, reply: dict) -> None:
        """全局策略模板：revision 比本地新时把模板值写入设置（来源=hub，不再覆盖本机显式值）。"""
        revision = int(reply.get("policy_revision") or 0)
        template = reply.get("policy_template")
        if not isinstance(template, dict) or not template:
            return
        if revision <= int(self.db.setting("hub_policy_revision") or 0):
            return
        applied: list[str] = []
        for key, value in template.items():
            source = str(self.db.setting(f"policy_source_{key}") or "")
            if source == "local":
                continue
            self.db.save_setting(key, value)
            self.db.save_setting(f"policy_source_{key}", "hub")
            applied.append(key)
        self.db.save_setting("hub_policy_revision", revision)
        if applied:
            logger.info("已同步主服务端策略模板：%s（本机覆盖的项不受影响）", "、".join(applied))

    def _prepare(self, *, force_handshake: bool = False) -> HubClient | None:
        """读取配置并（按需）握手；返回可用客户端，没启用或没填地址时返回 None。

        手里没有 token、或服务端说 token 失效了，会先自助接入（``_connect``）。
        调试模式开着时一律返回 None：四个后台线程全部空转（见 ``_debug_mode``）。
        """
        if self._debug_mode():
            return None
        config = hub_settings.load_config(self.db)
        if not config.get("enabled") or not config.get("url"):
            return None
        now = time.monotonic()
        if self._handshake_cached(config, now, force_handshake=force_handshake):
            return self._client(config)
        return self._connect(force_handshake=force_handshake)[0]

    def _handshake_cached(self, config: dict[str, Any], now: float, *, force_handshake: bool = False) -> bool:
        """握手结果能不能直接复用：握过手、还在有效期里，而且握的就是手里这组地址 + token。

        Hub 重置 token 后设备是「已解绑」状态，要靠握手重新绑定 device_id。管理员把新 token 填进来的那一刻
        上一轮握手往往还没过期——不复核的话后台线程会拿着新 token 直接推数据，Hub 只能按设备行号（row-N）
        记这些行，等重新握手绑定后再补传同一条就成了另一条（审计重复计数）。
        """
        return (
            bool(config.get("token")) and not force_handshake
            and now - self._last_handshake <= HANDSHAKE_TTL_S
            and self._handshake_for == (str(config.get("url") or "").strip().rstrip("/"), str(config.get("token") or "").strip())
        )

    def _connect(self, *, force_handshake: bool = False) -> tuple[HubClient, dict[str, Any], bool]:
        """拿到一个握过手的客户端：（客户端, 握手返回, 这次是不是重新接入过）。

        同一时刻只让一个线程握手 / 接入：进到锁里再读一次配置，等锁的时候别的线程可能已经换好了 token。
        token 失效（401）就重新接入——管理员重置、被另一台终端凭专属接入码顶替、服务端重装过都会这样，
        终端自己就能接回去，不用再去每台终端上重填。
        """
        with self._connect_lock:
            config = hub_settings.load_config(self.db)
            now = time.monotonic()
            if self._handshake_cached(config, now, force_handshake=force_handshake):
                return self._client(config), self._handshake_info, False  # type: ignore[return-value]  # 配置里有 token
            station = hub_settings.effective_station(self.db, config)
            device_id = hub_settings.device_id(self.db)
            if now < self._auth_retry_after:
                # 刚被服务端拒过：一分钟内不再去问，直接把上次的原因报出来
                raise HubError(self._auth_error)
            client = HubClient(
                str(config["url"]),
                str(config.get("token") or ""),
                timeout=float(config.get("timeout_seconds") or 15),
                verify_tls=bool(config.get("verify_tls", True)),
                ca_cert=str(config.get("ca_cert") or "") or None,
            )
            if client.token:
                try:
                    return client, self._shake(client, device_id, station), False
                except HubResponseError as exc:
                    if exc.status != 401:
                        raise
            token = self._enroll(config, device_id, station)
            client = self._client({**config, "token": token})
            return client, self._shake(client, device_id, station), True  # type: ignore[union-attr]  # 刚拿到 token

    def _shake(self, client: HubClient, device_id: str, station: str) -> dict[str, Any]:
        """握手并记下结果。网络不通时记下“从什么时候开始连不上”（自动查找要看它）。"""
        try:
            info = client.handshake(device_id, station)
        except HubUnreachable:
            self._unreachable_since = self._unreachable_since or time.monotonic()
            raise
        reported = str(info.get("station_code") or "")
        if reported and reported != station:
            raise HubError(
                f"工站编号不一致：终端配置为 {station}，Hub 上这个 token 属于 {reported}。"
                "请把「数据同步」页的工站编号改成一致，或在 Hub 重置该设备 token。"
            )
        now = time.monotonic()
        self._last_handshake = now
        self._handshake_for = (client.base_url, client.token)
        self._handshake_info = info
        self._unreachable_since = 0.0
        self._auth_retry_after = 0.0
        self._auth_error = ""
        # 握手成功 = 连接和凭据都没问题：之前记的“连不上 / token 失效 / 自动接入被拒”不再成立。
        # 不清的话，重置 token 后终端明明自己接回来了，页面上还一直挂着那条 401
        self._clear_error()
        hub_settings.record_handshake(self.db, str(info.get("station_code") or station), str(info.get("site_code") or "default"))
        master.set_state(self.db, "hub_version", info.get("hub_version") or "")
        master.set_state(self.db, "site_code", info.get("site_code") or "default")
        master.set_state(self.db, "hub_server_time", info.get("server_time") or "")
        if info.get("hub_id"):
            # 记住这台服务端：以后自动查找时只认它，不会悄悄连到局域网里的另一台
            master.set_state(self.db, "hub_id", str(info["hub_id"]))
        return info

    def _enroll(self, config: dict[str, Any], device_id: str, station: str) -> str:
        """向主服务端自助登记，把拿到的 token 存进配置；被拒（403 / 409 / 429…）后一分钟内不再重试。

        网络不通（``HubUnreachable``）不算被拒：照常退避重试。
        """
        try:
            client = HubClient(
                str(config["url"]),
                "",
                timeout=float(config.get("timeout_seconds") or 15),
                verify_tls=bool(config.get("verify_tls", True)),
                ca_cert=str(config.get("ca_cert") or "") or None,
            )
            result = client.enroll(device_id, station, str(config.get("enroll_code") or ""), computer_name())
        except HubResponseError as exc:
            self._last_handshake = 0.0
            self._auth_retry_after = time.monotonic() + ENROLL_RETRY_S
            self._auth_error = f"自动接入主服务端被拒：{exc}"
            raise
        token = str((result or {}).get("token") or "")
        if not token:
            raise HubError("主服务端没有返回设备 token")
        hub_settings.save_config(self.db, {"token": token}, respect_managed=False)
        if result.get("hub_id"):
            master.set_state(self.db, "hub_id", str(result["hub_id"]))
        master.set_state(self.db, "enrolled_at", utc_now())
        return token

    def test_connection(self) -> dict[str, Any]:
        """页面“测试连接”：强制握手并返回 Hub 信息；需要时先自助接入。配置缺失时抛 ValueError。"""
        if self._debug_mode():
            raise HubError("调试模式运行中：数据同步已停用，切回正式模式后再测试连接")
        config = hub_settings.load_config(self.db)
        if not config.get("enabled") or not config.get("url"):
            raise ValueError("请先填写主服务端地址，并启用同步")
        # 页面上刚改过配置（比如填了接入码）：忘掉上次被拒的事，这次一定要去问
        self._auth_retry_after = 0.0
        _client, info, enrolled = self._connect(force_handshake=True)
        master.set_state(self.db, "last_success_at", utc_now())
        master.set_state(self.db, "last_error", "")
        master.set_state(self.db, "last_error_kind", "")
        return {**info, "enrolled": enrolled}

    # ---------- 主数据 ----------

    def run_master_once(self) -> str:
        """推送一条主数据 outbox；返回 ok/conflict/error/retry/idle/disabled。"""
        client = self._prepare()
        if client is None:
            return "disabled"
        row = outbox.claim_next(self.db, master.MASTER_KINDS, strict=True)
        if row is None:
            try:
                sent = firmware_push.run_firmware_push(self.db, client)
                return "ok" if sent else "idle"
            except (HubError, OSError, ValueError) as exc:
                self._mark_error(f"固件同步到 Hub 待重试：{exc}")
                return "retry"
        return master.push_outbox_row(self.db, client, row)

    def pull_once(self, client: HubClient, *, wait: float = 0.0) -> int:
        """拉取并应用主数据变更（最多 5 批），随后处理到期的固件；返回应用的变更条数。

        ``wait`` 只作用于第一批：没有变更时在服务端挂起；有变更时后续几批立即取完。
        """
        total = 0
        for _ in range(5):
            count = master.pull_and_apply(self.db, client, wait=wait if total == 0 else 0.0)
            total += count
            if count == 0:
                break
        self.sync_firmware(client)
        if hasattr(client, "get_machine_files_manifest"):
            try:
                machine_files.apply_snapshot(self.db, client, Path(data_dir()) / "machine_files")
            except (HubError, OSError, ValueError) as exc:
                # 机器文件不是流程等待链的一环：失败只记日志，下一轮同步再试
                logger.info("机器文件库同步暂缓：%.120s", exc)
        # 正常返回（哪怕没有变更）也说明连接是通的：之前“连不上”的提示不再成立。
        # 只在拉到东西时才清的话，主服务端恢复后空闲的终端会一直挂着旧错误
        self._clear_error()
        return total

    def sync_firmware(self, client: HubClient) -> int:
        """处理到期的固件变更（下载 → 校验 → 登记 / 删除），再放行等着固件的流程；返回放行的流程条数。"""
        firmware_sync.run_due(self.db, client)
        return master.release_waiting(self.db)

    def _long_poll_seconds(self) -> float:
        """这一轮长轮询挂多久：默认 25 秒，有固件在排队时缩短；都不超过页面配置的同步间隔。"""
        interval = float(hub_settings.load_config(self.db).get("interval_seconds") or 30)
        wait = FIRMWARE_POLL_S if firmware_sync.has_pending(self.db) else LONG_POLL_S
        return max(1.0, min(wait, interval))

    def run_ingest_once(self) -> str:
        """发送一条测试数据 outbox；队列空时补传一批审计日志。"""
        client = self._prepare()
        if client is None:
            return "disabled"
        row = outbox.claim_next(self.db, ingest.INGEST_KINDS)
        if row is not None:
            return ingest.push_outbox_row(self.db, client, row, self.db.path.parent)
        config = hub_settings.load_config(self.db)
        station = hub_settings.effective_station(self.db, config)
        sent = 0
        # 两类游标补传互不拖累：审计那批被拒（4xx）不能把扫码记录也一直卡住，反过来也一样
        for flush in (ingest.flush_scan, ingest.flush_audit):
            try:
                sent += flush(self.db, client, station)
            except (HubResponseError, HubUnreachable) as exc:
                self._mark_error(str(exc))
        return "ok" if sent else "idle"

    # ---------- 线程循环 ----------

    def _master_loop(self) -> None:
        """主数据循环：有积压时连续推送（严格顺序）；空闲时按间隔轮询。拉取由 pull 线程负责。"""
        while not self._stop.is_set():
            interval = 30.0
            processed = 0
            try:
                outbox.release_stale_claims(self.db, 10)
                if time.monotonic() - self._last_purge > 3600:
                    outbox.purge_acked(self.db, 7)
                    self._last_purge = time.monotonic()
                config = hub_settings.load_config(self.db)
                interval = float(config.get("interval_seconds") or 30)
                client = self._prepare()
                if client is None:
                    self._sleep(5.0)
                    continue
                while processed < 200 and not self._stop.is_set():
                    outcome = self.run_master_once()
                    if outcome in {"idle", "disabled", "retry"}:
                        # retry 的原因 _retry_later 已经记过（含类别）；这里只兜底没有消息的情况
                        if outcome == "retry" and not self._last_error():
                            self._mark_error("同步失败，稍后重试")
                        break
                    processed += 1
                if processed:
                    master.set_state(self.db, "last_success_at", utc_now())
                    master.set_state(self.db, "last_error", "")
            except HubUnreachable as exc:
                self._mark_error(str(exc), "unreachable")
                self._sleep(RETRY_S)
                continue
            except HubResponseError as exc:
                self._rejected(exc)
                self._sleep(RETRY_S)
                continue
            except HubError as exc:
                # 配置/工站不一致等可预期错误：记录并等下一轮，不打印堆栈
                self._mark_error(str(exc))
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
            self._sleep(interval)

    def _pull_loop(self) -> None:
        """拉取循环：长轮询等主服务端下发的变更——服务端一提交就返回并应用；断网退避重试。"""
        while not self._stop.is_set():
            try:
                client = self._prepare()
                if client is None:
                    self._sleep(5.0)
                    continue
                wait = self._long_poll_seconds()
                pulled = self.pull_once(client, wait=wait)
                if self._stop.is_set():
                    break
                if pulled:
                    master.set_state(self.db, "last_success_at", utc_now())
            except HubUnreachable as exc:
                self._mark_error(str(exc), "unreachable")
                self._sleep(RETRY_S)
                continue
            except HubResponseError as exc:
                self._rejected(exc)
                self._sleep(RETRY_S)
                continue
            except HubError as exc:
                # 配置/工站不一致等可预期错误：记录并等下一轮，不打印堆栈
                self._mark_error(str(exc))
                self._sleep(RETRY_S)
                continue
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
            self._sleep(1.0)

    def _status_loop(self) -> None:
        """心跳循环：在测 / 调试 / 老化 / 烧录时 3 秒一次、空闲 30 秒一次，状态一变立刻发。

        心跳带回服务端当前的主数据版本，比本机新就唤醒拉取线程（长轮询之外的第二条路）。
        """
        last_sent = 0.0
        last_lease_renew = 0.0
        was_busy: bool | None = None
        while not self._stop.is_set():
            try:
                payload = status.build_status(self.db)
                busy = status.is_busy(payload)
                interval = HEARTBEAT_BUSY_S if busy else HEARTBEAT_IDLE_S
                # 忙闲一变马上发一次：实时看板和工位时长都按“这一次心跳报的状态”算，不能等下一个间隔
                due = was_busy is not None and busy != was_busy
                if due or time.monotonic() - last_sent >= interval:
                    client = self._prepare()
                    if client is None:
                        self._sleep(5.0)
                        continue
                    reply = client.send_status(payload) or {}
                    now_mono = time.monotonic()
                    if now_mono - last_lease_renew >= 15.0:
                        running_ids = [
                            str(r["id"])
                            for r in self.db.all("SELECT id FROM test_runs WHERE status = 'RUNNING' AND debug = 0")
                        ]
                        if running_ids:
                            sn_guard_sync.remote_renew(self.db, running_ids, client=client)
                        last_lease_renew = now_mono
                    last_sent = time.monotonic()
                    was_busy = busy
                    latest = int(reply.get("latest_revision") or 0)
                    if latest > int(payload["master_cursor"]):
                        self.wake()
                    # Hub 指派身份与全局策略模板随心跳捎带：不一致时按指派更新本地（P3/P4b）
                    self._apply_heartbeat_identity(reply)
                    self._apply_policy_template(reply)
            except HubUnreachable as exc:
                self._mark_error(str(exc), "unreachable")
                self._sleep(RETRY_S)
                continue
            except HubResponseError as exc:
                self._rejected(exc)
                self._sleep(RETRY_S)
                continue
            except HubError as exc:
                # 配置/工站不一致等可预期错误：记录并等下一轮，不打印堆栈
                self._mark_error(str(exc))
                self._sleep(RETRY_S)
                continue
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
                self._sleep(RETRY_S)
                continue
            self._sleep(HEARTBEAT_TICK_S)

    def _ingest_loop(self) -> None:
        """测试数据循环：有积压时连续发送（每轮最多 20 条），空闲时低频轮询并补传审计。"""
        while not self._stop.is_set():
            interval = 30.0
            processed = 0
            try:
                outbox.release_stale_claims(self.db, 10)
                config = hub_settings.load_config(self.db)
                interval = float(config.get("interval_seconds") or 30)
                client = self._prepare()
                if client is None:
                    self._sleep(5.0)
                    continue
                while processed < 20 and not self._stop.is_set():
                    outcome = self.run_ingest_once()
                    if outcome in {"idle", "disabled", "retry"}:
                        break
                    processed += 1
                if processed:
                    master.set_state(self.db, "last_success_at", utc_now())
                    master.set_state(self.db, "last_error", "")
            except HubUnreachable as exc:
                self._mark_error(str(exc), "unreachable")
                self._sleep(RETRY_S)
                continue
            except HubResponseError as exc:
                self._rejected(exc)
                self._sleep(RETRY_S)
                continue
            except HubError as exc:
                # 配置/工站不一致等可预期错误：记录并等下一轮，不打印堆栈
                self._mark_error(str(exc))
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
            # 等在自己的事件上：报告落库后的唤醒一定落在这个线程，不会被正巧在睡的别的线程消耗掉
            self._sleep(1.0 if processed else min(interval, 10.0), self._wake_ingest)

    def _discovery_loop(self) -> None:
        """自动查找主服务端：没有地址、或填的地址连续 5 分钟连不上时，每 30 秒在局域网里找一次。"""
        while not self._stop.is_set():
            try:
                self.discover_once()
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次异常退出
                log_exception()
                self._mark_error(str(exc))
            self._sleep(DISCOVERY_TICK_S)

    def _discovery_active(self, config: dict[str, Any], now: float | None = None) -> bool:
        """现在要不要在局域网里找主服务端：开着自动查找，并且没有地址，或填的地址已经连不上 5 分钟。
        调试模式开着时一律不找（防止调试终端自动连上产线里的生产 Hub）。"""
        if self._debug_mode() or not config.get("enabled") or not config.get("discovery"):
            return False
        if not config.get("url"):
            return True
        # 地址是配置文件里写死的：管理员指定了连哪一台，不替他改
        if "url" in hub_settings.managed_keys(self.db):
            return False
        started = self._unreachable_since
        return bool(started) and (time.monotonic() if now is None else now) - started >= DISCOVERY_AFTER_S

    def discover_once(self, *, now: float | None = None) -> dict[str, Any] | None:
        """到点的话在局域网里找一次主服务端；找到了就填上地址并唤醒同步。返回找到的那台（没找 / 不到点为 None）。"""
        config = hub_settings.load_config(self.db)
        if not self._discovery_active(config, now):
            return None
        now = time.monotonic() if now is None else now
        if now - self._last_discovery < DISCOVERY_INTERVAL_S:
            return None
        self._last_discovery = now
        # 探测的端口：配置里的查找端口，加上现在填的地址的端口（服务端的网页端口不是默认值时也能找到）
        ports = {int(config.get("discovery_port") or hub_settings.DEFAULT_DISCOVERY_PORT)}
        if config.get("url"):
            port = urlparse(str(config["url"])).port
            if port:
                ports.add(port)
        remembered = str(master.get_state(self.db, "hub_id", "") or "")
        found = discovery.find(sorted(ports), hub_id=remembered)
        if found.ambiguous:
            listing = "、".join(f"{hub['url']}（站点 {hub['site_code'] or '未设置'}）" for hub in found.candidates)
            self._mark_error(
                f"局域网里找到多台主服务端：{listing}。请在「数据同步」页填写要连接的那一台的地址，或关掉「自动查找主服务端」",
                "error",
            )
            return None
        hub = found.hub
        if hub is None:
            return None
        reason = discovery.unreachable_reason(hub["url"])
        if reason:
            # 找到了却连不上（服务端只监听了别的地址、防火墙拦了…）：不把这个地址存下来，不然会抱着它等 5 分钟才再找
            self._mark_error(
                f"找到了主服务端（{hub['url']}），但是连不上它：{reason}。"
                "请确认服务端的网页服务监听着这个地址、防火墙放行了它的端口；或者把能访问的地址填进「数据同步」页",
                "unreachable",
            )
            return None
        master.set_state(self.db, "discovered_at", utc_now())
        if hub["url"] != str(config.get("url") or ""):
            hub_settings.save_config(self.db, {"url": hub["url"]}, respect_managed=False)
            master.set_state(self.db, "last_error", "")
            master.set_state(self.db, "last_error_kind", "")
        self._unreachable_since = 0.0
        self._auth_retry_after = 0.0
        self.wake()
        return hub

    def _sleep(self, seconds: float, event: threading.Event | None = None) -> None:
        """可被 wake()/stop() 打断的等待；``event`` 指定时只等这一个事件（仍会被 stop() 置位）。"""
        waiter = event or self._wake
        waiter.wait(timeout=max(0.5, seconds))
        waiter.clear()

    def _mark_error(self, message: str, kind: str = "error") -> None:
        """记录最近一次同步错误（状态页显示）并持久化。

        ``kind`` 区分失败性质：unreachable=连不上主服务端（页面显示「连接异常」）、
        rejected=主服务端拒绝了推送（「同步被拒」）、其他=「同步错误」。
        """
        master.set_state(self.db, "last_error", str(message)[:500])
        master.set_state(self.db, "last_error_kind", kind)
        master.set_state(self.db, "last_error_at", utc_now())

    def _clear_error(self) -> None:
        """和主服务端这一轮沟通成功：之前的失败提示不再成立。"""
        if self._last_error():
            master.set_state(self.db, "last_error", "")
            master.set_state(self.db, "last_error_kind", "")

    def _rejected(self, exc: HubResponseError) -> None:
        """请求被服务端拒了。401 说明手里的 token 已经不管用：作废握手缓存，下一轮重新接入。"""
        self._mark_error(str(exc), "rejected")
        if exc.status == 401:
            self._last_handshake = 0.0

    def _last_error(self) -> str:
        return str(master.get_state(self.db, "last_error", "") or "")

    # ---------- 状态与人工处理 ----------

    def status(self) -> dict[str, Any]:
        """状态页数据：配置、连接、游标、队列、冲突与错误。"""
        config = hub_settings.load_config(self.db)
        pending = outbox.pending_counts(self.db)
        conflicts = self.db.one(
            "SELECT COUNT(*) AS count FROM sync_conflicts WHERE resolved_at IS NULL"
        )["count"]
        errors = self.db.one("SELECT COUNT(*) AS count FROM sync_errors WHERE resolved_at IS NULL")["count"]
        return {
            "config": hub_settings.public_config(config, hub_settings.managed_keys(self.db)),
            # 调试模式开着时同步被强制停用，页面据此显示提示（比“未启用”更能说明原因）
            "debug_mode": self._debug_mode(),
            "device_id": hub_settings.device_id(self.db),
            "station_code": hub_settings.effective_station(self.db, config),
            "hub_version": master.get_state(self.db, "hub_version", ""),
            "site_code": master.get_state(self.db, "site_code", ""),
            # 记住的主服务端标识（自动查找时只认它）、上一次自助接入的时间
            "hub_id": master.get_state(self.db, "hub_id", ""),
            "enrolled_at": master.get_state(self.db, "enrolled_at", ""),
            # 正在局域网里找主服务端（页面上显示“正在查找…”）
            "discovering": self._discovery_active(config),
            "master_cursor": int(master.get_state(self.db, "master_cursor", 0)),
            "latest_revision": int(master.get_state(self.db, "latest_revision", 0) or 0),
            "last_success_at": master.get_state(self.db, "last_success_at", ""),
            "last_error": master.get_state(self.db, "last_error", ""),
            # 失败性质：unreachable=连不上（连接异常）、rejected=被主服务端拒绝（同步被拒）、其他=同步错误
            "last_error_kind": master.get_state(self.db, "last_error_kind", ""),
            "oldest_pending": outbox.oldest_pending(self.db),
            "pending": pending,
            "pending_total": sum(pending.values()),
            "firmware_pending": firmware_sync.pending(self.db),
            "conflicts": int(conflicts),
            "errors": int(errors),
        }

    def list_conflicts(self, limit: int = 100) -> list[dict[str, Any]]:
        """未解决的冲突列表。"""
        rows = self.db.all(
            "SELECT id, entity, entity_key, local_json, remote_json, created_at FROM sync_conflicts "
            "WHERE resolved_at IS NULL ORDER BY id DESC LIMIT ?",
            (max(1, min(500, limit)),),
        )
        return [
            {
                "id": row["id"],
                "entity": row["entity"],
                "key": row["entity_key"],
                "local": _loads(row["local_json"]),
                "remote": _loads(row["remote_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def resolve_conflict(self, conflict_id: int, action: str) -> None:
        """处理冲突：discard=放弃本地改动；fork=把本地载荷另存为本地副本。"""
        row = self.db.one("SELECT * FROM sync_conflicts WHERE id = ? AND resolved_at IS NULL", (conflict_id,))
        if row is None:
            raise LookupError("冲突不存在或已处理")
        if action == "fork":
            self._fork_conflict(str(row["entity"]), str(row["entity_key"]), _loads(row["local_json"]))
        elif action != "discard":
            raise ValueError("未知的冲突处理方式")
        self.db.execute(
            "UPDATE sync_conflicts SET resolved_at = ?, resolution = ? WHERE id = ?",
            (utc_now(), action, conflict_id),
        )

    def _fork_conflict(self, entity: str, key: str, local: dict[str, Any]) -> None:
        """把冲突里的本地载荷另存为副本：流程新 uid、产品/工站新 code 后缀。"""
        now = utc_now()
        if entity == "flow":
            definition = local.get("definition") or {}
            step_count = len(definition.get("steps") or []) if isinstance(definition, dict) else 0
            with self.db.transaction() as connection:
                uid = new_id("flow")
                connection.execute(
                    "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, "
                    "step_count, created_at, updated_at, hub_revision, sync_state, content_hash) "
                    "VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?, 0, 'local', '')",
                    (
                        uid,
                        f"{local.get('name') or key}（冲突副本）",
                        str(local.get("product_model") or ""),
                        str(local.get("station_code") or ""),
                        json_dumps(definition),
                        step_count,
                        now,
                        now,
                    ),
                )
            return
        if entity == "product":
            with self.db.transaction() as connection:
                code = _unique_code(connection, "mes_products", key)
                connection.execute(
                    "INSERT INTO mes_products(code, name, spec, description, source, enabled, created_at, updated_at, "
                    "sync_state) VALUES (?, ?, ?, ?, 'local', 1, ?, ?, 'local')",
                    (code, str(local.get("name") or code), str(local.get("spec") or ""), str(local.get("description") or ""), now, now),
                )
            return
        if entity == "station":
            with self.db.transaction() as connection:
                code = _unique_code(connection, "mes_stations", key)
                connection.execute(
                    "INSERT INTO mes_stations(code, name, line, station_type, product_model, source, enabled, "
                    "created_at, updated_at, sync_state) VALUES (?, ?, ?, ?, ?, 'local', 1, ?, ?, 'local')",
                    (
                        code,
                        str(local.get("name") or code),
                        str(local.get("line") or ""),
                        str(local.get("station_type") or ""),
                        str(local.get("product_model") or ""),
                        now,
                        now,
                    ),
                )

    def list_errors(self, limit: int = 100) -> list[dict[str, Any]]:
        """未解决的应用失败列表。"""
        rows = self.db.all(
            "SELECT id, entity, entity_key, revision, message, created_at FROM sync_errors "
            "WHERE resolved_at IS NULL ORDER BY id DESC LIMIT ?",
            (max(1, min(500, limit)),),
        )
        return [dict(row) for row in rows]

    def retry_error(self, error_id: int) -> None:
        """重试一条失败：拉取失败（有远端 revision）重新应用远端，推送失败重新入队本地内容。"""
        row = self.db.one("SELECT * FROM sync_errors WHERE id = ? AND resolved_at IS NULL", (error_id,))
        if row is None:
            raise LookupError("失败记录不存在或已处理")
        entity = str(row["entity"])
        key = str(row["entity_key"])
        revision = int(row["revision"] or 0)
        payload = _loads(row["payload_json"])
        if revision > 0 and payload:
            # 远端变更应用失败（例如当时缺少通讯项）：按原载荷再应用一次
            master.apply_single(self.db, entity, key, payload, revision, "upsert")
            self.db.execute("UPDATE sync_errors SET resolved_at = ? WHERE id = ?", (utc_now(), error_id))
        else:
            with self.db.transaction() as connection:
                if entity == "flow":
                    script = connection.execute("SELECT id FROM scripts WHERE uid = ?", (key,)).fetchone()
                    if script is not None:
                        master.enqueue_flow(connection, int(script["id"]))
                elif entity == "product":
                    master.enqueue_product(connection, key)
                elif entity == "station":
                    master.enqueue_station(connection, key)
                elif not ingest.reenqueue(connection, entity, key, payload):
                    raise ValueError("这条失败没有可重发的数据（原内容已不在本机），请放弃它")
                connection.execute("UPDATE sync_errors SET resolved_at = ? WHERE id = ?", (utc_now(), error_id))
        self.wake()

    def discard_error(self, error_id: int) -> None:
        """放弃一条失败：不再重试；运行包连同它的 bundle 文件一起清掉。"""
        row = self.db.one("SELECT * FROM sync_errors WHERE id = ? AND resolved_at IS NULL", (error_id,))
        if row is None:
            raise LookupError("失败记录不存在或已处理")
        entity = str(row["entity"])
        if entity == "run":
            relative = str(_loads(row["payload_json"]).get("payload_path") or "")
            if relative:
                ingest.drop_bundle(self.db.path.parent, relative)
        self.db.execute("UPDATE sync_errors SET resolved_at = ? WHERE id = ?", (utc_now(), error_id))


def computer_name() -> str:
    """本机电脑名：自助接入后这台终端在主服务端上显示的名字。"""
    try:
        return str(socket.gethostname() or "").strip()[:120]
    except OSError:
        return ""


def _loads(value: Any) -> dict[str, Any]:
    try:
        data = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _unique_code(connection: Any, table: str, base: str) -> str:
    """给冲突副本生成一个不重复的 code：{base}-FORK2、-FORK3…"""
    for index in range(2, 1000):
        candidate = f"{base}-FORK{index}"
        if connection.execute(f"SELECT 1 FROM {table} WHERE code = ?", (candidate,)).fetchone() is None:
            return candidate
    return f"{base}-FORK{int(time.time())}"
