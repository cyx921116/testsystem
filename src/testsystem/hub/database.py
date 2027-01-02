"""Hub 数据库入口：复用终端的连接/事务能力，只替换建表与初始化流程。

- 数据库文件固定在数据目录下的 hub.db（云端是中心库 hub.db + 每个站点目录下各一个 hub.db）；
- 单进程写、WAL、BEGIN IMMEDIATE 与终端一致；
- 初始化时建 Hub 自己的表，并调用 AuthService 写入管理员账号与登录密钥。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from ..database import Database
from ..utils import utc_now, utc_time_before_days
from .schema import SCHEMA, SCHEMA_VERSION

#: 预置的不良代码（编码, 名称, 类别, 排序）：维修登记时选，控制台上可以增改。
#: 编码是稳定标识（历史记录按它统计），名称只是显示，所以预置项只用 INSERT OR IGNORE 补齐
DEFAULT_REPAIR_CODES: tuple[tuple[str, str, str, int], ...] = (
    ("APPEARANCE", "外观不良", "外观", 10),
    ("ELECTRICAL", "电气不良", "电气", 20),
    ("MOTION", "运动异常", "功能", 30),
    ("SPINDLE", "主轴异常", "功能", 40),
    ("TOOL", "打刀 / 换刀异常", "功能", 50),
    ("PROBE", "探针异常", "功能", 60),
    ("COMM", "通讯异常", "功能", 70),
    ("FIRMWARE", "程序 / 固件问题", "软件", 80),
    ("PARTS", "物料损坏", "物料", 90),
    ("ASSEMBLY", "装配问题", "工艺", 100),
    ("ACCESSORY", "包装 / 附件问题", "包装", 110),
    ("OTHER", "其他", "其他", 900),
)

#: 老化任务墓碑的保留天数：要盖过终端断网积压后补传的时间
TOMBSTONE_KEEP_DAYS = 30


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_columns(connection: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """给已存在的表补列（表不存在说明是全新库，SCHEMA 已经带上了这些列）。"""
    present = _columns(connection, table)
    if not present:
        return
    for name, definition in columns.items():
        if name not in present:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _table_create_sql(table: str) -> str:
    match = re.search(rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\s*\(.*?\n\);", SCHEMA, re.S)
    assert match is not None, f"missing DDL for {table}"
    return match.group(0).rstrip(";")


def _table_index_sqls(table: str) -> list[str]:
    return [
        m.group(0).rstrip(";")
        for m in re.finditer(
            rf"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS \w+ ON {re.escape(table)}\([^)]*\)(?:\s+WHERE[^\n;]+)?;",
            SCHEMA,
        )
    ]


def _pk_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    rows = [r for r in connection.execute(f"PRAGMA table_info({table})").fetchall() if int(r["pk"]) > 0]
    rows.sort(key=lambda r: int(r["pk"]))
    return [str(r["name"]) for r in rows]


class HubDatabase(Database):
    """Hub 的 SQLite 访问入口（与终端 Database 共用连接、事务和 settings 读写）。"""

    def __init__(self, path: str | Path | None = None):
        """默认使用数据目录下的 hub.db；测试可传入临时路径。"""
        if path is None:
            from .config import hub_db_path

            path = hub_db_path()
        super().__init__(path)

    def initialize(self, accounts: Sequence[str] | None = None) -> None:
        """建表 + 记录结构版本 + 初始化管理员账号；服务启动时调用一次。

        ``accounts`` 是要创建的默认账号（用户名，None 表示全部）：
        云端中心库只建 admin（公网服务上不该留一个带公开密码的 operator 账号），
        云端的站点数据库传空元组——账号和接入账号都在中心库，站点库里不建任何账号。
        """
        with self.session() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            codes_fresh = not _columns(connection, "repair_codes")
            connection.executescript(SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            self._migrate(connection)
            if codes_fresh:
                # 只在第一次建表时预置不良代码：之后管理员删掉/改过的条目不会被启动时改回去
                connection.executemany(
                    "INSERT OR IGNORE INTO repair_codes(code, name, category, sort, updated_at) VALUES (?, ?, ?, ?, ?)",
                    [(code, name, category, sort, utc_now()) for code, name, category, sort in DEFAULT_REPAIR_CODES],
                )
            connection.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
        if accounts is None:
            from .terminal_accounts import seed_terminal_accounts

            seed_terminal_accounts(self)
        if accounts is None or accounts:
            from ..auth import AuthService

            # 复用终端账号体系：默认 admin/operator、PBKDF2 口令、签名会话 Cookie
            AuthService(self).initialize(only=accounts)

    def _migrate(self, connection: sqlite3.Connection) -> None:
        """旧库升级：只向前迁移，每一步都先看现状再动手，重复执行是空操作。

        新表由 ``CREATE TABLE IF NOT EXISTS`` 直接补上；这里只处理已有表加列的情况。
        """
        # v2：reports 补 cloud_synced_at（运行包被云端确认的时间，补传历史报告按它筛选）
        report_columns = _columns(connection, "reports")
        if report_columns and "cloud_synced_at" not in report_columns:
            connection.execute("ALTER TABLE reports ADD COLUMN cloud_synced_at TEXT")
        # reports 补 deleted_by（在控制台上移入回收站的操作人）
        if report_columns and "deleted_by" not in report_columns:
            connection.execute("ALTER TABLE reports ADD COLUMN deleted_by TEXT")
        # flows 补数字 id（控制台按 id 引用流程，与终端 scripts 表同形）。旧行用 rowid 回填——
        # rowid 本来就是唯一正整数，之后的流程从最大值往后分配，不会撞号
        flow_columns = _columns(connection, "flows")
        if flow_columns and "id" not in flow_columns:
            connection.execute("ALTER TABLE flows ADD COLUMN id INTEGER")
        if flow_columns:
            connection.execute("UPDATE flows SET id = rowid WHERE id IS NULL")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_hub_flows_id ON flows(id)")
        # flows 补 step_count（测试项个数，控制台列表页显示用）。旧行在补列的这一次按定义回填，
        # 之后由发布时的写入维护
        if flow_columns and "step_count" not in flow_columns:
            from .master import flow_step_count

            connection.execute("ALTER TABLE flows ADD COLUMN step_count INTEGER NOT NULL DEFAULT 0")
            for row in connection.execute("SELECT uid, definition_json FROM flows").fetchall():
                try:
                    count = flow_step_count(json.loads(row["definition_json"] or "{}"))
                except ValueError:
                    count = 0
                connection.execute("UPDATE flows SET step_count = ? WHERE uid = ?", (count, row["uid"]))
        # devices 补 flow_scope（脚本下发范围：all=全量 / station=仅本工站）
        device_columns = _columns(connection, "devices")
        if device_columns and "flow_scope" not in device_columns:
            connection.execute("ALTER TABLE devices ADD COLUMN flow_scope TEXT NOT NULL DEFAULT 'all'")
        # v3：全量数据上行补的列（新表由 SCHEMA 直接建，这里只给已有表加列）
        #   reports：MES 上传结果（尝试次数 / 成功时间 / 响应摘要）
        _add_columns(
            connection,
            "reports",
            {
                "mes_attempts": "INTEGER NOT NULL DEFAULT 0",
                "uploaded_at": "TEXT",
                "mes_response": "TEXT",
                "mes_seq": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        #   aging_jobs：终端删除任务后留的墓碑
        _add_columns(connection, "aging_jobs", {
            "deleted_at": "TEXT", "seq": "INTEGER NOT NULL DEFAULT 0", "complete_seq": "INTEGER NOT NULL DEFAULT 0",
        })
        #   aging_channels：通道的流程、起止时间、监控变量统计与最近数值
        _add_columns(
            connection,
            "aging_channels",
            {
                "script_name": "TEXT",
                "script_version": "INTEGER",
                "started_at": "TEXT",
                "finished_at": "TEXT",
                "stats_json": "TEXT NOT NULL DEFAULT '{}'",
                "values_json": "TEXT NOT NULL DEFAULT '{}'",
                "seq": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        #   aging_cycles：这一轮实际跑的流程（通道另选了流程时与任务流程不同）
        _add_columns(connection, "aging_cycles", {"script_name": "TEXT", "script_version": "INTEGER"})
        # v6：固件仓版本化。老表 name 是主键（同名只能一行，重新上传即覆盖），版本化要同名多行
        # 并存，主键约束去不掉只能整表重建；存量行（每个名字一行）按当前版本迁入，active=1。
        # 下面的建表语句与 schema.py 里 firmware 的定义保持一致
        firmware_columns = _columns(connection, "firmware")
        if firmware_columns and "id" not in firmware_columns:
            connection.execute("DROP INDEX IF EXISTS idx_hub_firmware_product")
            connection.execute("ALTER TABLE firmware RENAME TO firmware_legacy")
            connection.execute(
                "CREATE TABLE firmware ("
                "id TEXT PRIMARY KEY,"
                "name TEXT NOT NULL,"
                "active INTEGER NOT NULL DEFAULT 1,"
                "version TEXT NOT NULL DEFAULT '',"
                "product_model TEXT NOT NULL DEFAULT '',"
                "component TEXT NOT NULL DEFAULT '',"
                "description TEXT NOT NULL DEFAULT '',"
                "size INTEGER NOT NULL DEFAULT 0,"
                "sha256 TEXT NOT NULL,"
                "released_by TEXT NOT NULL DEFAULT '',"
                "revision INTEGER NOT NULL DEFAULT 0,"
                "created_at TEXT NOT NULL,"
                "updated_at TEXT NOT NULL,"
                "deleted_at TEXT)"
            )
            connection.execute(
                "INSERT INTO firmware(id, name, active, version, product_model, component, description, size, "
                "sha256, released_by, revision, created_at, updated_at, deleted_at) "
                "SELECT 'fw_' || lower(hex(randomblob(16))), name, 1, version, product_model, component, "
                "description, size, sha256, released_by, revision, created_at, updated_at, deleted_at "
                "FROM firmware_legacy"
            )
            connection.execute("DROP TABLE firmware_legacy")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_hub_firmware_name ON firmware(name)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_hub_firmware_product ON firmware(product_model, deleted_at)")

        # v7：同一业务工站允许多台终端同时接入；编辑时间基线列、设备维度主键重建与终端账号表
        for table in ("products", "stations", "flows"):
            if table in {r["name"] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
                _add_columns(connection, table, {"client_updated_at": "TEXT NOT NULL DEFAULT ''"})
                connection.execute(f"UPDATE {table} SET client_updated_at = updated_at WHERE client_updated_at = ''")

        if _columns(connection, "devices"):
            connection.execute("DROP INDEX IF EXISTS idx_hub_devices_site")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_hub_devices_site ON devices(site_code, station_code)")

        rebuild_specs = [
            (
                "device_activity",
                ["site_code", "device_pk", "bucket"],
                ["site_code", "device_pk", "station_code", "bucket", "online_s", "busy_s", "testing_s",
                 "debug_s", "aging_s", "flash_s", "heartbeats"],
                (
                    "legacy.site_code, COALESCE((SELECT d.id FROM devices d WHERE d.site_code = legacy.site_code "
                    "AND d.station_code = legacy.station_code LIMIT 1), -legacy.rowid), legacy.station_code, "
                    "legacy.bucket, legacy.online_s, legacy.busy_s, legacy.testing_s, legacy.debug_s, "
                    "legacy.aging_s, legacy.flash_s, legacy.heartbeats"
                ),
            ),
            (
                "device_status",
                ["site_code", "device_pk"],
                ["site_code", "device_pk", "station_code", "device_id", "app_version", "master_cursor",
                 "status_json", "reported_at"],
                (
                    "legacy.site_code, COALESCE((SELECT d.id FROM devices d WHERE d.site_code = legacy.site_code "
                    "AND d.station_code = legacy.station_code AND COALESCE(d.device_id, '') = COALESCE(legacy.device_id, '') LIMIT 1), "
                    "-legacy.rowid), legacy.station_code, legacy.device_id, legacy.app_version, legacy.master_cursor, "
                    "legacy.status_json, legacy.reported_at"
                ),
            ),
            (
                "audit_logs",
                ["station_code", "device_key", "local_id"],
                ["station_code", "device_key", "local_id", "created_at", "username", "role", "action", "target",
                 "detail_json", "ip", "status_code", "success", "received_at"],
                (
                    "legacy.station_code, '', legacy.local_id, legacy.created_at, legacy.username, legacy.role, "
                    "legacy.action, legacy.target, legacy.detail_json, legacy.ip, legacy.status_code, "
                    "legacy.success, legacy.received_at"
                ),
            ),
            (
                "scan_events",
                ["station_code", "device_key", "local_id"],
                ["station_code", "device_key", "local_id", "sn", "product_model", "flow_uid", "script_name",
                 "username", "can_start", "reason", "created_at", "received_at"],
                (
                    "legacy.station_code, '', legacy.local_id, legacy.sn, legacy.product_model, legacy.flow_uid, "
                    "legacy.script_name, legacy.username, legacy.can_start, legacy.reason, legacy.created_at, "
                    "legacy.received_at"
                ),
            ),
        ]
        for table, expected_pk, columns, select_expr in rebuild_specs:
            present_pk = _pk_columns(connection, table)
            if not present_pk or present_pk == expected_pk:
                continue
            legacy = f"{table}_legacy_v7"
            connection.execute(f"DROP TABLE IF EXISTS {legacy}")
            connection.execute(f"ALTER TABLE {table} RENAME TO {legacy}")
            connection.execute(_table_create_sql(table))
            connection.execute(
                f"INSERT OR IGNORE INTO {table}({', '.join(columns)}) SELECT {select_expr} FROM {legacy} AS legacy"
            )
            connection.execute(f"DROP TABLE {legacy}")
            for index_sql in _table_index_sqls(table):
                connection.execute(index_sql)

        # v8: 同站各终端独立计数。旧数据无可靠设备标识时保留空来源，禁止猜测归属。
        for table in ("flash_records", "flash_jobs", "aging_cycles"):
            if _pk_columns(connection, table) != ["station_code", "local_id"]:
                continue
            legacy = f"{table}_before_v8"
            connection.execute(f"ALTER TABLE {table} RENAME TO {legacy}")
            connection.execute(_table_create_sql(table))
            fields = ", ".join(sorted(set(_columns(connection, legacy)) & set(_columns(connection, table))))
            connection.execute(f"INSERT INTO {table}({fields}) SELECT {fields} FROM {legacy}")
            connection.execute(f"DROP TABLE {legacy}")
            for index_sql in _table_index_sqls(table):
                connection.execute(index_sql)

    def prune_tombstones(self, days: int = TOMBSTONE_KEEP_DAYS) -> int:
        """清掉过了保留期的老化任务墓碑（任务连同通道、台档案、轮次一起删），返回删除的任务数。

        终端删除老化任务时服务器只打墓碑、不立刻清数据：断网期间积压的轮次包可能晚到，
        有墓碑在才会被拒收。任务 ID 不会复用，过了保留期再物理删除是安全的。
        """
        cutoff = utc_time_before_days(max(1, days))
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT station_code, job_id FROM aging_jobs WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                (cutoff,),
            ).fetchall()
            for row in rows:
                for table in ("aging_cycles", "aging_segments", "aging_channels", "aging_jobs"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE station_code = ? AND job_id = ?",
                        (row["station_code"], row["job_id"]),
                    )
        return len(rows)


def _add_columns(connection: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """给已存在的表补列（表不存在说明是全新库，SCHEMA 已经带上了这些列）。"""
    present = _columns(connection, table)
    if not present:
        return
    for name, definition in columns.items():
        if name not in present:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
