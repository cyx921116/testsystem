"""Hub 各路由共用的上下文：账号/设备库、按站点取数据与制品目录、固件仓库、变更通知。

厂内 Hub 只有一个库：账号、设备、主数据、执行数据都在 ``hub-data/hub.db``。
云端汇总服务是「中心库 + 每个站点一个库」：

- 中心库（identity）：管理员账号、站点注册表、各站点的接入账号（token 只存哈希）；
- 站点库：与厂内 Hub 结构相同的数据库，放在 ``cloud-data/sites/<站点>/hub.db``，
  报告制品在旁边的 ``artifacts/``。

路由不直接持有某个库，而是通过上下文按请求解析出的站点去取：厂内 Hub 恒返回那一个库，
云端按站点路由。这样主数据、上行、管理查询这套代码两种角色原样共用。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .config import valid_site_code
from .config import firmware_dir as default_firmware_dir
from .config import sites_dir as default_sites_dir
from .config import update_dir as default_update_dir
from .database import HubDatabase
from .firmware import FirmwareStore, firmware_resolver
from .notify import ChangeNotifier
from .storage import ArtifactStorage


class SiteStore:
    """按站点取数据库与制品目录。

    ``root`` 为 None 是单站模式（厂内 Hub）：永远返回传进来的那一个库。
    给了 ``root`` 是云端模式：站点库在 ``root/<站点编号>/`` 下，第一次用到时建好并初始化。
    """

    def __init__(self, single: HubDatabase, single_storage: ArtifactStorage, root: Path | None = None):
        self.single = single
        self.single_storage = single_storage
        self.root = root
        self._lock = threading.Lock()
        self._sites: dict[str, tuple[HubDatabase, ArtifactStorage]] = {}

    @property
    def cloud(self) -> bool:
        """是否按站点分库（云端）。"""
        return self.root is not None

    def site_dir(self, site_code: str) -> Path:
        """站点的数据目录；编号不合法时 404（编号来自中心库的注册表，正常不会走到）。"""
        if not valid_site_code(site_code):
            raise HTTPException(404, f"站点编号不合法：{site_code!r}")
        return self.root / site_code  # type: ignore[union-attr]  # 仅云端调用

    def pair_for(self, site_code: str = "") -> tuple[HubDatabase, ArtifactStorage]:
        """（数据库，制品目录）：单站模式忽略站点参数；云端按需打开站点库。"""
        if not self.cloud:
            return self.single, self.single_storage
        with self._lock:
            pair = self._sites.get(site_code)
            if pair is None:
                directory = self.site_dir(site_code)
                directory.mkdir(parents=True, exist_ok=True)
                database = HubDatabase(directory / "hub.db")
                # 站点库里不建任何账号：账号与接入账号都在中心库
                database.initialize(accounts=())
                pair = (database, ArtifactStorage(directory / "artifacts"))
                self._sites[site_code] = pair
            return pair


class HubContext:
    """一次部署里各路由共用的对象。"""

    def __init__(
        self,
        identity: HubDatabase,
        storage: ArtifactStorage,
        *,
        role: str = "hub",
        sites_dir: Path | None = None,
        firmware_root: Path | None = None,
        update_root: Path | None = None,
    ):
        if role not in ("hub", "cloud"):
            raise ValueError(f"未知的运行角色：{role!r}（只能是 hub 或 cloud）")
        self.role = role
        self.identity = identity
        # 云端默认把站点库放在数据目录的 sites/ 下（测试可传入临时目录）。
        # 站点库的根目录只有云端用得到：厂内 Hub 恒为单站模式，传了 sites_dir 也不按站点分库——
        # 否则“按站点取库”会走云端分支，而 role 仍是 hub，一半单站一半分站
        root = (sites_dir if sites_dir is not None else default_sites_dir()) if role == "cloud" else None
        self.store = SiteStore(identity, storage, root)
        # 云端上报（仅厂内 Hub）：应用启动时由 UplinkManager 挂上来；云端恒为 None
        self.journal: Any = None
        self.uplink: Any = None
        # 主数据有新版本时唤醒长轮询中的终端（进程内通知）
        self.notifier = ChangeNotifier()
        # 终端自动发现服务端的 UDP 应答（仅厂内 Hub）：应用启动时挂上来，见 hub/discovery.py
        self.discovery: Any = None
        # 固件仓库：只有厂内 Hub 会往里写；云端不保存固件文件
        self.firmware = FirmwareStore(firmware_root if firmware_root is not None else default_firmware_dir())
        # 更新包仓库（在线更新）：厂内 Hub 发给终端，hub / 云端自己也从里面挑包自更新
        self.updates = FirmwareStore(update_root if update_root is not None else default_update_dir())

    @property
    def cloud(self) -> bool:
        return self.role == "cloud"

    def data_for(self, site_code: str = "") -> HubDatabase:
        """当前请求对应的站点数据库。"""
        return self.store.pair_for(site_code)[0]

    def storage_for(self, site_code: str = "") -> ArtifactStorage:
        """当前请求对应的站点制品目录。"""
        return self.store.pair_for(site_code)[1]

    def site_codes(self) -> list[str]:
        """云端已登记的站点编号；厂内 Hub 没有站点概念，返回空列表。"""
        if not self.cloud:
            return []
        return [str(row["code"]) for row in self.identity.all("SELECT code FROM sites ORDER BY code")]

    def targets(self, site: str = "") -> list[tuple[str, HubDatabase, ArtifactStorage]]:
        """管理查询要扫的站点：厂内 Hub 一个；云端指定了站点就一个，不指定为全部站点。"""
        if not self.cloud:
            return [("", self.identity, self.store.single_storage)]
        registered = self.site_codes()
        if site:
            if site not in registered:
                raise HTTPException(404, f"站点 {site} 不存在")
            codes = [site]
        else:
            codes = registered
        return [(code, *self.store.pair_for(code)) for code in codes]

    def pick(self, site: str = "") -> tuple[str, HubDatabase, ArtifactStorage]:
        """只对一个站点操作的查询（握手、下载单份报告）：云端不指定站点时取第一个站点。"""
        targets = self.targets(site)
        if not targets:
            raise HTTPException(404, "还没有登记任何站点")
        return targets[0]

    def apply(
        self,
        db: HubDatabase,
        entity: str,
        key: str,
        op: str = "upsert",
        payload: dict[str, Any] | None = None,
        base_revision: int = 0,
        *,
        actor: str = "",
        merge_latest: bool = False,
        publish_draft_at: str | None = None,
        move_draft_at: str | None = None,
    ) -> dict[str, Any]:
        """写一条主数据变更（统一入口 ``master.apply_change``），带上本部署的固件仓库与长轮询通知。"""
        from .master import apply_change  # 延迟导入：master 为了类型标注导入本模块

        return apply_change(
            db,
            entity,
            key,
            op,
            payload,
            base_revision,
            actor=actor,
            firmware=firmware_resolver(db, self.firmware),
            store=self.firmware,
            notifier=self.notifier,
            merge_latest=merge_latest,
            publish_draft_at=publish_draft_at,
            move_draft_at=move_draft_at,
        )

    def apply_activate_firmware(self, db: HubDatabase, entry_id: str, *, actor: str = "") -> dict[str, Any]:
        """把固件的一个历史版本设回当前版本（``master.activate_firmware_version``），带长轮询通知。"""
        from .master import activate_firmware_version  # 延迟导入：master 为了类型标注导入本模块

        return activate_firmware_version(db, entry_id, actor=actor, notifier=self.notifier)
