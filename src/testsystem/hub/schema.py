"""Hub 数据库结构：主数据、变更日志、设备、执行数据与制品索引。

所有表用 ``CREATE TABLE IF NOT EXISTS`` 建；新增列由 ``hub.database.HubDatabase.initialize()``
里的轻量迁移补齐。时间统一用 UTC ISO-8601 字符串（与终端一致，按字符串即可排序/比较）。

同一套结构用在两处：厂内 Hub 的 ``hub-data/hub.db``，以及云端每个站点目录下的 ``sites/<站点>/hub.db``
（站点库里账号表与设备表为空，账号和站点接入账号都在云端的中心库里）。
"""
from __future__ import annotations

#: Hub 库结构版本：后续加列/加表时递增，并在 HubDatabase._migrate 里补迁移。
#: v2：云端上报（站点、上报队列）；v3：控制台与全量数据——流程数字 id 与草稿、固件仓库、维修登记、
#: 终端心跳活动时长、报告的 MES 结果 / 回收站信息、老化 / 烧录台 / 调试 / 扫码明细；
#: v4：终端自助接入——接入码（enroll_codes）；v5：在线更新包（update_packages）；
#: v6：固件仓版本化——firmware 表 name 主键改 id、加 active（同名固件多版本并存，见 _migrate）
#: v7：一个业务工站允许多台终端同时接入（devices.station_code 不再唯一），实时状态/活动时长/
#: 审计/扫码按设备维度区分主键；新增 Hub 统一管理的终端账号表与 SN 测试预占租约表
SCHEMA_VERSION = 8

SCHEMA = r"""
-- 认证与键值配置：复用终端的 AuthService（users 表结构与终端保持一致）
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'engineer', 'operator')),
    features TEXT,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hub_users_role ON users(role, enabled);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 站点注册表（只有云端使用）：一个站点对应一台厂内 Hub；站点编号同时是站点数据目录的名字
CREATE TABLE IF NOT EXISTS sites (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 设备注册表：
--   厂内 Hub —— 管理员为每个工站创建设备并生成一次性 token，或者终端凭接入码自助登记（见 enroll_codes）；
--                终端首次握手时绑定 device_id；
--   云端     —— 每个站点一个接入账号，station_code 固定为 '*'（见 devices.SITE_WIDE），数据按 site_code 隔离。
-- 同一站点的同一工站可登记多台终端，设备身份按 device_id 区分。
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_code TEXT NOT NULL,
    site_code TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL DEFAULT '',
    device_id TEXT,
    token_hash TEXT NOT NULL UNIQUE,
    app_version TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    -- 脚本下发范围：all=全量（默认）/ station=仅落地绑定本工站的流程（P4b 双模式）
    flow_scope TEXT NOT NULL DEFAULT 'all'
);

CREATE INDEX IF NOT EXISTS idx_hub_devices_site ON devices(site_code, station_code);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hub_devices_device ON devices(device_id) WHERE device_id IS NOT NULL;

-- 终端自助接入用的接入码（只有厂内 Hub 使用）。只存哈希，明文只在生成时返回一次：
--   scope='global'  通用接入码：全厂共用，任何工位编号都能用，同一时间只有一行有效；
--   scope='station' 专属接入码：只能用于 station_code 这一个工站，一码只给一台终端——第一次被谁使用
--                   就记下它的 device_id，之后只有它还能用这个码重新接入。过期时间按字符串比较（UTC）。
CREATE TABLE IF NOT EXISTS enroll_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL CHECK(scope IN ('global', 'station')),
    station_code TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    device_id TEXT,
    uses INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- 主数据：产品与工站以 code 为自然键；revision 是最后一次变更的全局 revision（并发基线）
CREATE TABLE IF NOT EXISTS products (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    spec TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    client_updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS stations (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    line TEXT NOT NULL DEFAULT '',
    station_type TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    client_updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT
);

-- 流程：uid 是跨终端稳定标识；version 只在流程内容变化时递增；revision 用于并发基线。
-- id 是 Hub 自己分配的数字编号（控制台的 /api/scripts/{id} 用它，与终端 scripts 表同形）；
-- 唯一索引在 HubDatabase._migrate 里建——旧库要先补列才能建。
-- version = 0 的行是控制台上建了、还没发布过的流程（不在变更日志里，终端看不到）；
-- step_count 是测试项个数，发布时算好落库，列表页不用逐个解析流程定义
CREATE TABLE IF NOT EXISTS flows (
    uid TEXT PRIMARY KEY,
    id INTEGER,
    name TEXT NOT NULL,
    product_model TEXT NOT NULL,
    station_code TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    definition_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    step_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    client_updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_hub_flows_product ON flows(product_model, deleted_at);

-- 流程草稿：在控制台上编辑、还没有发布的内容。发布时才写进 flows 与变更日志；
-- base_revision 是起草时基于的正式版本，发布时发现正式版本已经被别人改过就提示冲突
CREATE TABLE IF NOT EXISTS flow_drafts (
    uid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    product_model TEXT NOT NULL DEFAULT '',
    station_code TEXT NOT NULL DEFAULT '',
    definition_json TEXT NOT NULL,
    base_revision INTEGER NOT NULL DEFAULT 0,
    saved_by TEXT NOT NULL DEFAULT '',
    saved_at TEXT NOT NULL
);

-- 通讯项目录：名称 → 协议类型与显示名。不含端口等本机配置（每个工站接的口不一样），
-- 终端同步到之后按协议类型补一份默认配置，端口由工程师在通讯配置页填
CREATE TABLE IF NOT EXISTS comm_items (
    name TEXT PRIMARY KEY,
    protocol TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- 固件仓库（只有厂内 Hub 有内容）：流程里的烧录步骤按文件名引用固件，固件名就是文件名，
-- 同一个名字的多条行 = 它的版本历史（active = 当前版本，同名恰有一条 live 的 active 行）。
-- 文件本体按内容哈希存在 hub-data/firmware/<sha256>，这里只有清单；云端不保存固件
CREATE TABLE IF NOT EXISTS firmware (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    version TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    component TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    released_by TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_hub_firmware_name ON firmware(name);
CREATE INDEX IF NOT EXISTS idx_hub_firmware_product ON firmware(product_model, deleted_at);

-- 在线更新包：每个平台只留一份当前发布的包（重新上传即替换）。
-- 文件本体按内容哈希存在数据目录 updates/<sha256>，这里只有清单；厂内 Hub 发给终端，
-- hub / 云端自己也从这份清单里挑比自己新的包自更新。不走主数据变更流：更新包不用中继到云端
CREATE TABLE IF NOT EXISTS update_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL UNIQUE,
    version TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    published_by TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL
);

-- 维修登记：不良代码、故障现象、原因、措施、更换物料、维修人与结果。
-- 作为主数据实体同步到各终端库，并随变更日志上报云端
CREATE TABLE IF NOT EXISTS repairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sn TEXT NOT NULL,
    product_model TEXT NOT NULL DEFAULT '',
    station_code TEXT NOT NULL DEFAULT '',
    flow_uid TEXT NOT NULL DEFAULT '',
    report_no TEXT NOT NULL DEFAULT '',
    defect_code TEXT NOT NULL DEFAULT '',
    phenomenon TEXT NOT NULL DEFAULT '',
    cause TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    parts TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    minutes INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    revision INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_hub_repairs_sn ON repairs(sn, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_repairs_created ON repairs(created_at DESC);

-- 不良代码字典：初始化时预置一批，控制台上可以增改
CREATE TABLE IF NOT EXISTS repair_codes (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    sort INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- 终端工站活动时长：按小时累计每台终端“在线 / 在测 / 调试 / 老化 / 烧录”了多少秒，
-- 由心跳的间隔折算而来（两次心跳之间的这段时间算作在线，状态取这次心跳报的状态）。
-- 利用率、节拍、在线时长这些“时间类”指标都从这里算；云端不转发心跳，站点库里这张表为空
CREATE TABLE IF NOT EXISTS device_activity (
    site_code TEXT NOT NULL,
    device_pk INTEGER NOT NULL DEFAULT 0,
    station_code TEXT NOT NULL,
    bucket TEXT NOT NULL,
    online_s REAL NOT NULL DEFAULT 0,
    -- 有活干的时间（在测 / 调试 / 老化 / 烧录任一发生）：这四样可能同时进行， busy_s 记的是“至少有一样”的时长
    busy_s REAL NOT NULL DEFAULT 0,
    testing_s REAL NOT NULL DEFAULT 0,
    debug_s REAL NOT NULL DEFAULT 0,
    aging_s REAL NOT NULL DEFAULT 0,
    flash_s REAL NOT NULL DEFAULT 0,
    heartbeats INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site_code, device_pk, bucket)
);

-- 终端实时状态：心跳上报的在测运行、进度、老化概况，以及这台终端已经拉取到的主数据版本
-- （master_cursor，用来展示“流程已下发到几台”）。只是“最近一次心跳”的快照，
-- 所以按（站点, device_pk 设备行主键）每台终端一行覆盖写（同工站多台终端各自一行）；云端不转发实时状态，站点库里这张表为空
CREATE TABLE IF NOT EXISTS device_status (
    site_code TEXT NOT NULL,
    device_pk INTEGER NOT NULL DEFAULT 0,
    station_code TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT '',
    app_version TEXT NOT NULL DEFAULT '',
    master_cursor INTEGER NOT NULL DEFAULT 0,
    status_json TEXT NOT NULL DEFAULT '{}',
    reported_at TEXT NOT NULL,
    PRIMARY KEY (site_code, device_pk)
);

CREATE TABLE IF NOT EXISTS flow_versions (
    uid TEXT NOT NULL,
    version INTEGER NOT NULL,
    definition_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (uid, version)
);

-- 运行包里带的流程快照：同一份定义只存一次（按内容哈希去重），避免每次运行重复存几十 KB
CREATE TABLE IF NOT EXISTS flow_snapshots (
    hash TEXT PRIMARY KEY,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 主数据变更日志：终端按 revision 增量拉取；实体自己的 revision 就是最后一次变更的日志版本。
-- 只增不改——Hub 上报云端也按它做游标，所以不能清理历史行
CREATE TABLE IF NOT EXISTS changes (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    key TEXT NOT NULL,
    op TEXT NOT NULL,
    changed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hub_changes_entity ON changes(entity, key);

-- 测试运行（终端生成的 run_xxx id 全局唯一）
CREATE TABLE IF NOT EXISTS test_runs (
    id TEXT PRIMARY KEY,
    station_code TEXT NOT NULL,
    device_id TEXT,
    sn TEXT NOT NULL,
    product_model TEXT NOT NULL,
    flow_uid TEXT,
    flow_version INTEGER,
    flow_hash TEXT,
    flow_snapshot_hash TEXT,
    operator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error TEXT,
    debug INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    clock_skew_ms INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hub_runs_station ON test_runs(station_code, finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_runs_sn ON test_runs(sn, finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_runs_finished ON test_runs(finished_at DESC);

CREATE TABLE IF NOT EXISTS test_items (
    run_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    node_id TEXT,
    path TEXT,
    iteration INTEGER,
    item_name TEXT NOT NULL,
    sequence INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    expected TEXT,
    actual TEXT,
    message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '[]',
    prints_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, item_id),
    FOREIGN KEY(run_id) REFERENCES test_runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS control_events (
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    node_name TEXT NOT NULL DEFAULT '',
    node_type TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    status TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (run_id, path),
    FOREIGN KEY(run_id) REFERENCES test_runs(id) ON DELETE CASCADE
);

-- 报告：完整 JSON 在 artifacts/ 下，这里只存索引、摘要与校验值。
-- cloud_synced_at（厂内 Hub）：该运行包已被云端确认的时间；为空表示还没到云端（补传历史报告按它筛选）
-- deleted_by：把报告移入回收站的操作人——控制台上是登录的账号，终端上报的回收站事件带的是终端上
--   点删除的人（老版本终端不带，记上报的终端）
CREATE TABLE IF NOT EXISTS reports (
    report_no TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    station_code TEXT NOT NULL,
    sn TEXT NOT NULL,
    product_model TEXT NOT NULL,
    flow_uid TEXT,
    flow_version INTEGER,
    status TEXT NOT NULL,
    summary_json TEXT NOT NULL DEFAULT '{}',
    artifact_path TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    artifact_bytes INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    mes_status TEXT NOT NULL DEFAULT '',
    -- MES 上传结果（随 report.mes 事件更新）：尝试次数、成功时间、最近一次响应摘要
    mes_attempts INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT,
    mes_response TEXT,
    -- 最近一次 MES 状态事件的 seq（终端发件箱行号）：晚到的旧事件按它丢弃
    mes_seq INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    deleted_by TEXT,
    received_at TEXT NOT NULL,
    cloud_synced_at TEXT,
    FOREIGN KEY(run_id) REFERENCES test_runs(id)
);

-- MES 上传留痕：每次上传（无论成败）一条。request_json（发给 MES 的报文）不上传——报告本身就在制品目录里
CREATE TABLE IF NOT EXISTS mes_upload_logs (
    station_code TEXT NOT NULL,
    report_no TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    success INTEGER NOT NULL,
    response TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, report_no, attempt)
);

-- 扫码预检：每次扫码的放行 / 拦截结果与原因。拦截原因分布、扫码到开测的转化率从这里算
CREATE TABLE IF NOT EXISTS scan_events (
    station_code TEXT NOT NULL,
    device_key TEXT NOT NULL DEFAULT '',
    local_id INTEGER NOT NULL,
    sn TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    flow_uid TEXT NOT NULL DEFAULT '',
    script_name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    can_start INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, device_key, local_id)
);

CREATE INDEX IF NOT EXISTS idx_hub_scans_time ON scan_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_scans_sn ON scan_events(sn, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_hub_reports_station ON reports(station_code, finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_reports_sn ON reports(sn, finished_at DESC);
-- 看板按「SN + 流程」判断首测与复测：同一台产品的全部测试记录要能一次查全
CREATE INDEX IF NOT EXISTS idx_hub_reports_sn_flow ON reports(sn, flow_uid, station_code);
CREATE INDEX IF NOT EXISTS idx_hub_reports_finished ON reports(finished_at DESC);

CREATE TABLE IF NOT EXISTS flash_records (
    station_code TEXT NOT NULL,
    device_key TEXT NOT NULL DEFAULT '',
    local_id INTEGER NOT NULL,
    run_id TEXT,
    item_path TEXT,
    sn TEXT NOT NULL,
    operator TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    firmware_name TEXT NOT NULL DEFAULT '',
    firmware_version TEXT NOT NULL DEFAULT '',
    firmware_sha256 TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}',
    finished_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, device_key, local_id)
);

CREATE INDEX IF NOT EXISTS idx_hub_flash_sn ON flash_records(sn, finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_flash_time ON flash_records(finished_at DESC);

-- 烧录台任务（终端 flash_jobs 表的留痕）：排队 / 执行 / 成功 / 失败 / 取消都同步过来，
-- 所以“提交了多少、取消多少、资源占用失败多少”在服务器上都统计得到（烧录记录只有真正烧过的才有）
CREATE TABLE IF NOT EXISTS flash_jobs (
    station_code TEXT NOT NULL,
    device_key TEXT NOT NULL DEFAULT '',
    local_id INTEGER NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL DEFAULT '',
    manual INTEGER NOT NULL DEFAULT 0,
    firmware_name TEXT NOT NULL DEFAULT '',
    firmware_version TEXT NOT NULL DEFAULT '',
    firmware_sha256 TEXT NOT NULL DEFAULT '',
    sn TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    seq INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, device_key, local_id)
);

CREATE INDEX IF NOT EXISTS idx_hub_flash_jobs_time ON flash_jobs(finished_at DESC);

-- 老化任务 / 通道 / 轮次。通道行是“这个通道当前这一台产品”的状态（终端清空通道、换绑 SN 后会被覆盖），
-- 换绑前那一台的最终结果归档进 aging_segments——老化良率按“台”统计要用它，通道行只有当前这台。
-- deleted_at：终端删除任务后留的墓碑，防止断网期间积压的轮次包晚到把已删任务又写回来
CREATE TABLE IF NOT EXISTS aging_jobs (
    station_code TEXT NOT NULL,
    job_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    script_name TEXT NOT NULL DEFAULT '',
    script_version INTEGER NOT NULL DEFAULT 0,
    operator TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    ended_at TEXT,
    -- 任务 / 通道快照的 seq（终端发件箱行号）：晚到的旧快照按它丢弃
    seq INTEGER NOT NULL DEFAULT 0,
    -- 完整通道列表的版本。后续单通道快照不能抹掉已删除通道的版本边界。
    complete_seq INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY (station_code, job_id)
);

CREATE TABLE IF NOT EXISTS aging_channels (
    station_code TEXT NOT NULL,
    job_id TEXT NOT NULL,
    channel_no INTEGER NOT NULL,
    sn TEXT,
    status TEXT NOT NULL DEFAULT '',
    cycle_count INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    first_fail_at TEXT,
    first_fail_cycle INTEGER,
    last_cycle_at TEXT,
    last_message TEXT,
    elapsed_s REAL NOT NULL DEFAULT 0,
    -- 通道单独另选的流程（为空 = 跟随任务流程）、起止时间、监控变量的累计统计与最近一次数值
    script_name TEXT,
    script_version INTEGER,
    started_at TEXT,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    values_json TEXT NOT NULL DEFAULT '{}',
    seq INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, job_id, channel_no)
);

-- 老化“台”档案：一个通道上的一台产品（两次清空 / 换绑之间）的最终结果。
-- 老化良率、平均循环数、首个失败轮次按它算；逐轮明细以后即使清理也不影响这些数
CREATE TABLE IF NOT EXISTS aging_segments (
    station_code TEXT NOT NULL,
    job_id TEXT NOT NULL,
    channel_no INTEGER NOT NULL,
    sn TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    cycle_count INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    first_fail_at TEXT,
    first_fail_cycle INTEGER,
    last_cycle_at TEXT,
    last_message TEXT,
    elapsed_s REAL NOT NULL DEFAULT 0,
    script_name TEXT,
    script_version INTEGER,
    started_at TEXT,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    archived_at TEXT NOT NULL,
    PRIMARY KEY (station_code, job_id, channel_no, sn)
);

CREATE INDEX IF NOT EXISTS idx_hub_aging_segments_sn ON aging_segments(sn);

CREATE TABLE IF NOT EXISTS aging_cycles (
    station_code TEXT NOT NULL,
    device_key TEXT NOT NULL DEFAULT '',
    local_id INTEGER NOT NULL,
    job_id TEXT NOT NULL,
    channel_no INTEGER NOT NULL,
    cycle_no INTEGER NOT NULL,
    sn TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    values_json TEXT NOT NULL DEFAULT '{}',
    steps_json TEXT,
    -- 这一轮实际跑的流程：通道另选了流程时与任务流程不同；老数据为空 = 跟随任务流程
    script_name TEXT,
    script_version INTEGER,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, device_key, local_id)
);

CREATE INDEX IF NOT EXISTS idx_hub_cycles_job ON aging_cycles(station_code, job_id, channel_no, cycle_no);
CREATE INDEX IF NOT EXISTS idx_hub_cycles_sn ON aging_cycles(sn, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_hub_cycles_time ON aging_cycles(started_at DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    station_code TEXT NOT NULL,
    device_key TEXT NOT NULL DEFAULT '',
    local_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    ip TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 1,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, device_key, local_id)
);

CREATE INDEX IF NOT EXISTS idx_hub_audit_time ON audit_logs(created_at DESC);

-- SN 谱系：由各终端的运行包与扫码事件合并
CREATE TABLE IF NOT EXISTS sn_registry (
    sn TEXT PRIMARY KEY,
    product_model TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_station_code TEXT NOT NULL DEFAULT ''
);

-- 上行批次幂等/追溯
CREATE TABLE IF NOT EXISTS ingest_batches (
    station_code TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    event_count INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    PRIMARY KEY (station_code, batch_id)
);

-- 以下两张表与终端库里的同名表结构完全一致（tests 里有列一致性检查）：
-- 厂内 Hub 把收到的终端数据原样记进发件箱，再由上行线程转发给云端，直接复用 hubsync 的发件箱实现。
--   kind：run / report.state / flash.batch / aging.batch / audit.batch
--   运行包写 payload_path 指向 hub-data/sync-outbox/<run_id>.json.gz，其余载荷放 payload_json
CREATE TABLE IF NOT EXISTS sync_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    op TEXT NOT NULL DEFAULT 'upsert',
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_path TEXT,
    -- 依赖的另一条待发记录（报告状态：必须等对应的运行包先送达）
    depends_on TEXT,
    base_revision INTEGER NOT NULL DEFAULT 0,
    edit_seq INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    claimed_at TEXT,
    acked_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_outbox_pending
ON sync_outbox(kind, entity_key) WHERE acked_at IS NULL AND claimed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_sync_outbox_due
ON sync_outbox(acked_at, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS idx_sync_outbox_acked
ON sync_outbox(acked_at) WHERE acked_at IS NOT NULL;

-- 上报云端时被云端拒绝（4xx）的记录：保留原因供页面排查，不阻塞后续数据
CREATE TABLE IF NOT EXISTS sync_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sync_errors_open ON sync_errors(resolved_at, id);

-- 控制台操作日志：谁在主服务端上改了什么（流程发布、固件释放、产品 / 工站、维修、越权尝试…）。
-- 终端上报的操作日志在 audit_logs 里，两边分开存；启动时清掉超过保留期的记录
CREATE TABLE IF NOT EXISTS console_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    ip TEXT NOT NULL DEFAULT '',
    success INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_hub_console_audit_time ON console_audit(created_at DESC);

-- 终端登录账号（与 Hub 控制台自身 users 分开）：结构与终端 users 对齐，支持终端离线用缓存口令哈希登录。
-- client_updated_at 是编辑方最后修改时间（UTC ISO），双向同步冲突时以它最新的一份为最终版本
CREATE TABLE IF NOT EXISTS terminal_accounts (
    username TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'engineer', 'operator')),
    features TEXT,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    client_updated_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_hub_terminal_accounts_role ON terminal_accounts(role, enabled);

-- SN 测试预占租约：开测前在 Hub 原子抢占（同工站/跨工站同一 SN 同时只能一台在测），
-- 运行记录上传到 Hub 时自动释放；终端死机断网靠 expires_at 到期兜底，测试期间由终端定期续约
CREATE TABLE IF NOT EXISTS sn_test_leases (
    sn TEXT PRIMARY KEY,
    flow_uid TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    station_code TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sn_leases_run ON sn_test_leases(run_id);
"""
