"""SQLite 数据访问层：表结构定义、初始化/轻量迁移、事务与常用查询封装。

设计要点：
- 单文件 SQLite（WAL 模式），随 Python 自带，适合单工位工作站离线运行；
- 所有表在 ``SCHEMA`` 中 ``CREATE TABLE IF NOT EXISTS`` 定义，``initialize()`` 启动时执行，
  并对老库做列级迁移（ALTER TABLE 补列、reports 表重建等），保证老数据文件可直接升级；
- 唯一索引兜底关键业务规则：SN 报告幂等、单工站活动运行唯一、控制流路径唯一；
- 默认配置（协议、工位策略、MES、烧录后端）在初始化时写入 settings 表，可页面化修改。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import config
from .compiler import DEFAULT_SCRIPT, compile_script
from .flasher import DEFAULT_FIRMWARE_COMPONENTS
from .protocol_definitions import DEFAULT_PROTOCOL_CONFIGS, PRESET_COMM_ITEMS
from .utils import json_dumps, new_id, utc_now


def merge_protocol_config(defaults: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """通讯项配置与类型默认值合并：已保存的值优先，新增字段自动获得默认值。

    并兼容旧字段名 response_format → receive_format（仅当新字段名不存在时）。
    """
    merged = {**defaults, **stored}
    if "receive_format" not in stored and "response_format" in stored:
        merged["receive_format"] = stored["response_format"]
    return merged


# 全量建表脚本。各表用途：
#   products        SN 登记表：证明“先扫码后测试”，记录 SN 与产品型号的绑定
#   scripts         测试流程（低代码 JSON 定义，含版本与启停；station_code 为绑定工站）
#   mes_products / mes_stations  MES 主数据本地缓存（产品/工站，source 区分 MES 同步与本地添加）
#   protocol_configs 通讯项（内置协议项各一行；自定义通讯项按名字追加，protocol 指明协议类型）
#   settings        键值配置（工位策略、MES、烧录后端、登录密钥等，value 为 JSON）
#   users           登录账号（角色、加盐口令哈希、会话版本号）
#   test_runs       测试运行（一次扫码测试一条，含脚本快照，保证报告可复现）
#   test_items      运行内的逐项结果（含控制流展开后的节点路径与迭代次数）
#   control_events  条件/循环/并行/子流程等控制节点的执行轨迹
#   reports         正式报告（每次测试一份，含完整报告 JSON 与 MES 上传状态）
#   mes_upload_logs MES 上传日志（每次尝试一条，含请求与响应原文）
#   flash_records   固件烧录记录（固件、校验和、后端、结果）
#   flash_jobs      烧录台任务（多工位并行手动烧录：通道、固件、进度、状态）
#   aging_jobs      老化任务（流程快照 + 老化参数：循环间隔、时长、失败处理等）
#   aging_channels  老化任务的通道（SN、流程选择快照、通讯项映射、状态、轮次统计、监控变量统计）
#   aging_cycles    老化逐轮记录（每通道每轮一条：状态、耗时、监控变量数值；失败轮次含测试项明细）
#   scan_events     扫码预检记录（每次扫码的放行 / 拦截结果与原因；批量上传主数据服务端，终端只留最近 90 天）
#   audit_logs      操作日志（谁在什么时候做了什么：登录、配置变更、启停老化、删除报告…）
SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    sn TEXT PRIMARY KEY,
    product_model TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_tested_at TEXT
);

CREATE TABLE IF NOT EXISTS scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    product_model TEXT NOT NULL,
    station_code TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    definition_json TEXT NOT NULL,
    -- 顶层测试项/节点数：流程列表接口只发摘要（不带 definition_json），流程库显示“N 项”用它
    step_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    -- 主数据同步：uid 是跨终端稳定标识；hub_revision 是最后一次从 Hub 应用的 revision；
    -- sync_state 为 local（从未同步）/pending（有改动待推送）/synced/conflict
    uid TEXT,
    hub_revision INTEGER NOT NULL DEFAULT 0,
    sync_state TEXT NOT NULL DEFAULT 'local',
    content_hash TEXT NOT NULL DEFAULT ''
);

-- 调试副本：终端上对某条已发布流程的本地编辑副本（每流程一份），单步调试跑副本内容；
-- 提交后作为草稿写到 Hub 的 flow_drafts（由 Hub 侧发布），不直接改变生产脚本与全厂下发。
CREATE TABLE IF NOT EXISTS script_debug_copies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_uid TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    base_version INTEGER NOT NULL DEFAULT 0,
    base_hub_revision INTEGER NOT NULL DEFAULT 0,
    definition_json TEXT NOT NULL,
    step_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_script_copies_flow ON script_debug_copies(flow_uid);

CREATE TABLE IF NOT EXISTS mes_products (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    spec TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'local' CHECK(source IN ('mes', 'local')),
    enabled INTEGER NOT NULL DEFAULT 1,
    raw_json TEXT NOT NULL DEFAULT '{}',
    sync_mode TEXT NOT NULL DEFAULT '',
    synced_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- 主数据同步：从 Hub 应用的行保持 source='local'（可继续编辑）、sync_mode='hub'；
    -- hub_revision 是并发基线，sync_state 含义同 scripts
    hub_revision INTEGER NOT NULL DEFAULT 0,
    sync_state TEXT NOT NULL DEFAULT 'local'
);

CREATE TABLE IF NOT EXISTS mes_stations (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    line TEXT NOT NULL DEFAULT '',
    station_type TEXT NOT NULL DEFAULT '',
    product_model TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'local' CHECK(source IN ('mes', 'local')),
    enabled INTEGER NOT NULL DEFAULT 1,
    raw_json TEXT NOT NULL DEFAULT '{}',
    sync_mode TEXT NOT NULL DEFAULT '',
    synced_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    hub_revision INTEGER NOT NULL DEFAULT 0,
    sync_state TEXT NOT NULL DEFAULT 'local'
);

-- 通讯项：内置项的名字就是协议类型（serial、can…）；自定义通讯项（如 serial_2）由 protocol
-- 指明协议类型、label 为显示名，配置从该类型的默认值开始——同一个流程可以引用多个串口/CAN 通道
CREATE TABLE IF NOT EXISTS protocol_configs (
    name TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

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

CREATE INDEX IF NOT EXISTS idx_users_role ON users(role, enabled);

CREATE TABLE IF NOT EXISTS test_runs (
    id TEXT PRIMARY KEY,
    sn TEXT NOT NULL,
    product_model TEXT NOT NULL,
    script_id INTEGER NOT NULL,
    script_version INTEGER NOT NULL,
    script_snapshot_json TEXT NOT NULL,
    station TEXT NOT NULL,
    operator TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('RUNNING', 'PASS', 'FAIL')),
    current_item TEXT,
    error TEXT,
    debug INTEGER NOT NULL DEFAULT 0,
    ask_on_fail INTEGER NOT NULL DEFAULT 0,
    run_kind TEXT NOT NULL DEFAULT 'FULL',
    chain_root_run_id TEXT,
    chain_seq INTEGER NOT NULL DEFAULT 1,
    scope_json TEXT,
    chain_closed_at TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY(sn) REFERENCES products(sn),
    FOREIGN KEY(script_id) REFERENCES scripts(id)
);

-- 同一工站最多一条 RUNNING：数据库层防止两个产品同时争用同一套硬件
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_station
ON test_runs(station) WHERE status = 'RUNNING';
CREATE INDEX IF NOT EXISTS idx_runs_sn ON test_runs(sn);
CREATE INDEX IF NOT EXISTS idx_runs_started ON test_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS test_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    node_id TEXT,
    path TEXT,
    iteration INTEGER,
    item_name TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING', 'RUNNING', 'PASS', 'FAIL')),
    expected TEXT,
    actual TEXT,
    message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '[]',
    prints_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    -- 流程里把该测试项设为屏蔽（disabled）时置 1：没有执行，也不计入报告的通过/失败
    skipped INTEGER NOT NULL DEFAULT 0,
    context_json TEXT NOT NULL DEFAULT '{}',
    carried_forward INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(run_id) REFERENCES test_runs(id) ON DELETE CASCADE,
    UNIQUE(run_id, item_id)
);

CREATE TABLE IF NOT EXISTS control_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    node_name TEXT NOT NULL,
    node_type TEXT NOT NULL,
    path TEXT NOT NULL,
    status TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY(run_id) REFERENCES test_runs(id) ON DELETE CASCADE,
    UNIQUE(run_id, path)
);

CREATE INDEX IF NOT EXISTS idx_control_events_run ON control_events(run_id, id);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    report_no TEXT NOT NULL UNIQUE,
    -- 一个 SN 允许保留多份报告：每次测试（含每次失败复测）各存一份，失败数据永不清除
    sn TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    product_model TEXT NOT NULL,
    station TEXT NOT NULL,
    operator TEXT NOT NULL,
    script_name TEXT NOT NULL,
    script_version INTEGER NOT NULL,
    -- 流程 ID：合格 / 复测按「SN + 流程」判定（一个工站可以绑定多个流程，同一台产品先后过几个流程互不影响）；
    -- 早于这一列的报告由迁移从 report_json 的 script.id 回填
    script_id INTEGER,
    status TEXT NOT NULL CHECK(status IN ('PASS', 'FAIL')),
    summary_json TEXT NOT NULL,
    -- 失败测试项的名字（JSON 数组，同名重复出现按原样保留）：看板的失败项排行只读这个小字段，
    -- 不用把每份十几 KB 的 report_json 拖出来逐份解析（看板每次进生产页都要调）
    fail_names_json TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    mes_status TEXT NOT NULL DEFAULT 'PENDING' CHECK(mes_status IN ('PENDING', 'UPLOADING', 'SUCCESS', 'FAILED')),
    mes_attempts INTEGER NOT NULL DEFAULT 0,
    mes_response TEXT,
    uploaded_at TEXT,
    -- 回收站：管理员删除报告只做标记（deleted_at 为删除时刻，deleted_by 为删除人），可恢复；
    -- 已删除的报告不计入复测次数、看板统计与 MES 预览，彻底删除后才真正移除
    deleted_at TEXT,
    deleted_by TEXT,
    report_kind TEXT NOT NULL DEFAULT 'FULL',
    chain_root_run_id TEXT,
    scope_json TEXT,
    FOREIGN KEY(sn) REFERENCES products(sn),
    FOREIGN KEY(run_id) REFERENCES test_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_reports_finished ON reports(finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_reports_mes ON reports(mes_status);
CREATE INDEX IF NOT EXISTS idx_reports_sn ON reports(sn);
-- idx_reports_sn_script（sn, script_id）与 idx_reports_deleted_finished（看板统计用）在 initialize()
-- 的补列迁移之后创建：老库的 reports 起初没有 script_id / deleted_at 列

CREATE TABLE IF NOT EXISTS mes_upload_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    request_json TEXT NOT NULL,
    success INTEGER NOT NULL,
    response TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(report_id) REFERENCES reports(id) ON DELETE CASCADE
);

-- 无线探针地址分配台账（probe_alloc 动作）：一台 SN 固定一个地址，R 后 7 位批次+序列派生分配时避开其它 SN 已占用地址
-- 其它机器已占用的地址，防止相邻工位的接收端/探针同址串扰。本机库各自记账，跨终端不共享。
CREATE TABLE IF NOT EXISTS probe_addresses (
    sn TEXT PRIMARY KEY,
    address INTEGER NOT NULL,
    sn_tail TEXT NOT NULL DEFAULT '',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    shared_with TEXT,
    station TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flash_auto_numbers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flash_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    item_path TEXT,
    sn TEXT NOT NULL,
    station TEXT,
    operator TEXT,
    firmware_name TEXT,
    firmware_version TEXT,
    firmware_sha256 TEXT,
    backend TEXT,
    ok INTEGER NOT NULL,
    message TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}',
    finished_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES test_runs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_flash_records_run ON flash_records(run_id, id);
CREATE INDEX IF NOT EXISTS idx_flash_records_sn ON flash_records(sn, id);

CREATE TABLE IF NOT EXISTS flash_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    backend TEXT NOT NULL,
    -- 1 = 烧录台行内手动任务（backend + config 直接下发）；0 = 按命名通道提交
    manual INTEGER NOT NULL DEFAULT 0,
    -- 手动任务的完整连接参数（含当次选择的串口）；按通道提交的任务为空
    config_json TEXT NOT NULL DEFAULT '{}',
    -- 任务级烧录选项（erase/verify/reset/timeout_ms，提交时已与默认值合并规范化）；
    -- 空 = 全走后端默认
    options_json TEXT NOT NULL DEFAULT '{}',
    firmware_name TEXT NOT NULL,
    -- 提交时钉住的固件版本条目 ID（老任务为空，执行时按名称回退解析）
    firmware_id TEXT NOT NULL DEFAULT '',
    firmware_version TEXT NOT NULL DEFAULT '',
    firmware_sha256 TEXT NOT NULL DEFAULT '',
    sn TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    station TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('QUEUED', 'RUNNING', 'OK', 'FAIL', 'CANCELLED')),
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_flash_jobs_status ON flash_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_flash_jobs_created ON flash_jobs(created_at DESC);

CREATE TABLE IF NOT EXISTS aging_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    product_model TEXT NOT NULL,
    script_id INTEGER NOT NULL,
    script_version INTEGER NOT NULL,
    script_name TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    variables_json TEXT NOT NULL DEFAULT '{}',
    config_json TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS aging_channels (
    job_id TEXT NOT NULL,
    channel_no INTEGER NOT NULL,
    sn TEXT,
    comm_json TEXT NOT NULL DEFAULT '{}',
    endpoint_json TEXT NOT NULL DEFAULT '{}',
    script_id INTEGER,
    script_name TEXT,
    script_version INTEGER,
    flow_json TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'IDLE',
    pid INTEGER,
    cycle_count INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    first_fail_at TEXT,
    first_fail_cycle INTEGER,
    last_cycle_at TEXT,
    last_message TEXT,
    last_values_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    steps_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT,
    finished_at TEXT,
    elapsed_s REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, channel_no),
    FOREIGN KEY(job_id) REFERENCES aging_jobs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS aging_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    channel_no INTEGER NOT NULL,
    cycle_no INTEGER NOT NULL,
    sn TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    message TEXT,
    values_json TEXT NOT NULL DEFAULT '{}',
    steps_json TEXT,
    FOREIGN KEY(job_id, channel_no) REFERENCES aging_channels(job_id, channel_no) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_aging_cycles_ch ON aging_cycles(job_id, channel_no, id);
CREATE INDEX IF NOT EXISTS idx_aging_cycles_sn ON aging_cycles(sn, id);

-- 操作日志：登录、配置变更、流程/通讯项维护、老化启停、报告删除等关键操作留痕（只增不改）
-- 扫码预检留痕：主数据服务端据此统计拦截率与拦截原因分布。只增不改，按 id 游标批量上传，
-- 上传之后仍在终端保留一段时间（maintenance 按 SCAN_KEEP_DAYS 清理）
CREATE TABLE IF NOT EXISTS scan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sn TEXT NOT NULL,
    product_model TEXT NOT NULL DEFAULT '',
    -- 流程的稳定标识与名称：流程之后被改名 / 删除也不影响历史记录归到哪个流程
    flow_uid TEXT NOT NULL DEFAULT '',
    script_name TEXT NOT NULL DEFAULT '',
    station TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    can_start INTEGER NOT NULL,
    -- 拦截原因：ok / binding（SN 已绑定别的型号）/ passed（已合格）/ max_attempts（复测次数用完）/
    -- busy（工位在测）/ debug_busy（工位被单步调试占用）/ sn_busy（SN 在别的工位测试）/
    -- resource（串口等被老化、手动控制占用）/ parallel（达到并行上限）
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scan_events_time ON scan_events(created_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    ip TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(created_at DESC);

-- 设备身份：首次启用主数据同步时生成，之后不变（Hub 侧按 token 绑定它，防止 token 被复制到多台机器）
CREATE TABLE IF NOT EXISTS device_profile (
    device_id TEXT PRIMARY KEY,
    station_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 同步发件箱：所有需要上行的数据先与业务写入同事务入队，后台线程负责推送与重试
--   kind：master.flow / master.product / master.station / run / report.state / aging.cycle
--   主数据小载荷放 payload_json；运行包等大载荷写文件后用 payload_path 引用
--   claimed_at：已被发送线程领取但尚未确认；部分唯一索引只约束未领取的待发行，
--   这样发送期间的新改动可以再排一行，不会被误确认
CREATE TABLE IF NOT EXISTS sync_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    op TEXT NOT NULL DEFAULT 'upsert',
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_path TEXT,
    -- 依赖的另一条待发记录（目前用于报告状态：必须等对应的运行包先送达）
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

-- 同步状态：master_cursor（已应用的主数据 revision）、last_success_at、last_error、
-- audit_cursor（审计日志补传游标）等，键值均为 JSON
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

-- 冲突：推送/拉取发现本地待发改动与 Hub 版本不一致时保存双方载荷，页面人工处理
CREATE TABLE IF NOT EXISTS sync_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    local_json TEXT NOT NULL DEFAULT '{}',
    remote_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sync_conflicts_open ON sync_conflicts(resolved_at, id);

-- 应用远端变更失败（例如流程引用的通讯项无法自动创建）：保留原始载荷供页面重试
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

-- 主服务端下发、还没落到本机固件仓的固件变更（一条固件最多一行）：下载 / 校验 / 登记失败时留在这里按退避重试，
-- 不阻塞后面的主数据变更
CREATE TABLE IF NOT EXISTS sync_firmware (
    name TEXT PRIMARY KEY,
    op TEXT NOT NULL DEFAULT 'upsert',
    revision INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 等固件到位的流程变更：引用了还在下载 / 重试的固件（needs_json），先记在这里，固件到位后再应用——
-- 流程不会因为固件还没下完而被停用，也不会拿着旧固件去跑新流程。同一个流程只留最新的一条
CREATE TABLE IF NOT EXISTS sync_waiting (
    entity TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    op TEXT NOT NULL DEFAULT 'upsert',
    revision INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    needs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (entity, entity_key)
);

-- 维修登记（主服务端上登记，随主数据变更下发，本机只读）
CREATE TABLE IF NOT EXISTS repair_records (
    id INTEGER PRIMARY KEY,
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
    updated_at TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_repair_records_sn ON repair_records(sn);
"""

# MES 默认配置：报告上传（endpoint/映射模板）+ 主数据同步（master_data 段）。
# 模拟器模式使用内置示例主数据；HTTP 模式按 url/items_path/field_map 拉取真实 MES。
DEFAULT_MES_CONFIG = {
    "endpoint": "http://127.0.0.1:9000/api/mes/test-reports",
    "method": "POST",
    "timeout_seconds": 10,
    "headers": {"Content-Type": "application/json"},
    "idempotency_header": "Idempotency-Key",
    "payload_mode": "mapped",
    "payload_mapping": {
        "event": "production_test.completed",
        "idempotencyKey": "${report_no}",
        "data": "${report}",
    },
    # 合格 / 复测限制开关：开启时同一 SN 在同一流程上合格后禁止重复测试、正式报告数达到 1 + 复测上限禁止再测
    # （按「SN + 流程」判定）；关闭后任何 SN 都可以用任意流程反复测试，不管之前是 PASS 还是 FAIL
    "repeat_test_guard": {"enabled": True},
    "master_data": {
        "mode": "simulator",
        "simulator_enabled": True,
        "products": {
            "url": "",
            "method": "GET",
            "headers": {},
            "items_path": "data.list",
            "field_map": {"code": "itemCode", "name": "itemName", "spec": "specification"},
            "enabled": True,
        },
        "stations": {
            "url": "",
            "method": "GET",
            "headers": {},
            "items_path": "data.list",
            "field_map": {
                "code": "stationCode",
                "name": "stationName",
                "line": "lineCode",
                "station_type": "stationType",
            },
            "enabled": True,
        },
    },
}

# 工位策略默认值：终端工站、默认操作员、SN 正则、报告自动上传开关、失败复测上限
DEFAULT_SETTINGS = {
    "station_id": "STATION-01",
    "operator": "OP-001",
    "sn_pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$",
    # SN 集中防重：连上 Hub 时已测 SN（合格/复测次数）与同时在测由 Hub 统一判定；
    # sn_offline_policy 决定未接上 Hub 时的终端策略（local=按本机本地规则 / allow=断网放行联网补传 / forbid=必须连 Hub）
    "sn_hub_guard": True,
    "sn_offline_policy": "local",
    "auto_upload": False,
    # 测试报告本地归档目录：每次正式测试结束自动把报告存成 PDF 文件（合格与不合格都保存），
    # 按「产品型号_SN_完成时间」命名，分 PASS / FAIL 子目录存放；相对路径按数据目录解析，空 = 关闭
    "report_save_dir": "reports",
    "max_retests": 3,
    "partial_retest_limit": 10,
    # 多工位并行上限：全部工位同时 RUNNING 的运行总数（含调试）。
    # 不同工位的测试并行执行、互不阻塞；同一工位同时仍只有一台在测
    "max_parallel_tests": 8,
    # 扫码即测：扫码预检通过后直接开始测试，不用再点“开始测试”或按 F2
    "auto_start": False,
    # 烧录台并行上限：同时执行的手动烧录任务数（多工位并行烧录）
    "flash_job_parallel": 4,
    # 烧录卡死判定：连续这么多秒没有进度回调就断开烧录器并把任务判失败（防厂商工具挂死）
    "flash_stall_timeout_s": 180,
    # 老化“通过”轮次记录的保留天数（0 = 不清理）；失败/停止的轮次一直保留到删除任务
    "aging_keep_days": 30,
    # 自动备份：服务启动时距上次自动备份超过这些小时就备一次，只保留最近 backup_keep 份
    "auto_backup": True,
    "backup_interval_hours": 24,
    "backup_keep": 7,
    # 操作日志保留天数（0 = 不清理）
    "audit_keep_days": 365,
    # 调试模式：测试工程师调试这台终端时打开——数据同步与自动查找强制停用、运行不进同步发包队列、
    # 页面顶部常显调试横幅；切回正式模式也不会把调试期间攒下的数据推上去（见 docs/DEV_DEBUG.md）
    "debug_mode": False,
    # 在线更新：后台自动向主服务端检查新版本（发现后自动下载，安装仍由管理员在「系统更新」页触发）
    "update_auto_check": True,
    # 固件部件名单（固件管理页「部件管理」可增删改；种子值见 flasher.DEFAULT_FIRMWARE_COMPONENTS）
    "firmware_components": list(DEFAULT_FIRMWARE_COMPONENTS),
}

# 烧录后端默认配置：仿真器后端（无硬件时可完整演示烧录流程）
DEFAULT_FLASHER_CONFIG = {
    "backend": "simulator",
    "config": {"step_delay_ms": 50},
}


# 旧版本 reports.sn 带 UNIQUE 约束（一个 SN 只保留一份报告，复测会覆盖删除失败报告）。
# 现要求失败数据全部留档，每次测试各存一份报告，因此需要重建表去掉该约束。
_REPORTS_REBUILD_SCRIPT = """
BEGIN IMMEDIATE;
CREATE TABLE reports_rebuilt (
    id TEXT PRIMARY KEY,
    report_no TEXT NOT NULL UNIQUE,
    sn TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    product_model TEXT NOT NULL,
    station TEXT NOT NULL,
    operator TEXT NOT NULL,
    script_name TEXT NOT NULL,
    script_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PASS', 'FAIL')),
    summary_json TEXT NOT NULL,
    -- 失败测试项的名字（JSON 数组，同名重复出现按原样保留）：看板的失败项排行只读这个小字段，
    -- 不用把每份十几 KB 的 report_json 拖出来逐份解析（看板每次进生产页都要调）
    fail_names_json TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    mes_status TEXT NOT NULL DEFAULT 'PENDING' CHECK(mes_status IN ('PENDING', 'UPLOADING', 'SUCCESS', 'FAILED')),
    mes_attempts INTEGER NOT NULL DEFAULT 0,
    mes_response TEXT,
    uploaded_at TEXT,
    FOREIGN KEY(sn) REFERENCES products(sn),
    FOREIGN KEY(run_id) REFERENCES test_runs(id)
);
INSERT INTO reports_rebuilt
    SELECT id, report_no, sn, run_id, product_model, station, operator, script_name, script_version,
           status, summary_json, '', report_json, started_at, finished_at, duration_ms,
           mes_status, mes_attempts, mes_response, uploaded_at
    FROM reports;
DROP TABLE reports;
ALTER TABLE reports_rebuilt RENAME TO reports;
CREATE INDEX IF NOT EXISTS idx_reports_finished ON reports(finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_reports_mes ON reports(mes_status);
CREATE INDEX IF NOT EXISTS idx_reports_sn ON reports(sn);
COMMIT;
"""


def _reports_sn_is_unique(connection: sqlite3.Connection) -> bool:
    """检测 reports.sn 是否仍带旧版唯一索引（逐列比对，兼容 sqlite_autoindex 命名）。"""
    for index in connection.execute("PRAGMA index_list(reports)").fetchall():
        if not index["unique"]:
            continue
        columns = [
            row["name"]
            for row in connection.execute(f"PRAGMA index_info({index['name']})").fetchall()
        ]
        if columns == ["sn"]:
            return True
    return False


# 旧版 users 表角色 CHECK 仅 admin/operator 且无 features 列。CHECK 约束无法 ALTER，
# 重建表以扩展工程师角色并补功能分配列；features 为 NULL 时按角色默认功能生效。
_USERS_REBUILD_SCRIPT = """
BEGIN IMMEDIATE;
CREATE TABLE users_rebuilt (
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
INSERT INTO users_rebuilt
    SELECT username, display_name, role, NULL, password_salt, password_hash,
           enabled, session_version, created_at, updated_at
    FROM users;
DROP TABLE users;
ALTER TABLE users_rebuilt RENAME TO users;
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role, enabled);
COMMIT;
"""


class Database:
    """SQLite 访问入口：负责连接管理、初始化迁移、事务与 settings 读写。

    每个操作使用独立短连接（sqlite3 连接非线程安全，执行器在线程池中运行），
    WAL 模式保证读写不互斥；写事务统一走 ``BEGIN IMMEDIATE`` 提前拿写锁，
    避免并发请求在提交时才冲突。
    """

    def __init__(self, path: str | Path | None = None):
        """确定数据库文件路径（默认在数据目录下，见 config.data_dir()）并确保目录存在。"""
        if path is None:
            # 未显式指定路径：数据目录由“启动配置 > TESTSYSTEM_DATA_DIR > testsystem.conf > 默认位置”决定
            data_dir = config.data_dir()
            data_dir.mkdir(parents=True, exist_ok=True)
            path = data_dir / "testsystem.db"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        """新建连接：Row 工厂按列名取值，开启外键约束与 15s 忙等待（配合 WAL）。"""
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """普通会话：自动提交/回滚并关闭连接，供只读或单语句写入使用。"""
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        """建表 + 轻量迁移 + 写入默认配置与演示流程；服务启动时调用一次。

        迁移内容：reports 表重建（去掉 SN 唯一约束）、users 表重建（工程师角色 +
        features 功能分配列）、test_items/scripts/test_runs 补列、
        协议配置与 MES 配置按“默认值 + 已存值”合并（老配置自动获得新增字段）。
        """
        with self.session() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)
            if _reports_sn_is_unique(connection):
                # 重建 reports 表前关闭外键检查，避免 DROP 父表时级联清空 mes_upload_logs；
                # PRAGMA foreign_keys 仅在事务外生效，重建脚本自身用 BEGIN/COMMIT 保证原子性。
                connection.execute("PRAGMA foreign_keys = OFF")
                try:
                    connection.executescript(_REPORTS_REBUILD_SCRIPT)
                finally:
                    connection.execute("PRAGMA foreign_keys = ON")
            # test_items 为控制流版本补 node_id/path/iteration 列，并用 item_id 回填历史数据；
            # 后续新增列（打印变量动作的输出 prints_json）同样按需补齐；
            # skipped 为“流程里屏蔽的测试项”标记（老库补默认 0，历史数据行为不变）
            item_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(test_items)").fetchall()
            }
            for name, definition in {
                "node_id": "TEXT",
                "path": "TEXT",
                "iteration": "INTEGER",
                "prints_json": "TEXT NOT NULL DEFAULT '[]'",
                "skipped": "INTEGER NOT NULL DEFAULT 0",
                "context_json": "TEXT NOT NULL DEFAULT '{}'",
                "carried_forward": "INTEGER NOT NULL DEFAULT 0",
            }.items():
                if name not in item_columns:
                    connection.execute(f"ALTER TABLE test_items ADD COLUMN {name} {definition}")
            # 只回填还为空的行（老库升级时补过一次之后，平时这里是空操作，不再整表重写）
            connection.execute(
                "UPDATE test_items SET node_id = COALESCE(node_id, item_id), path = COALESCE(path, item_id) "
                "WHERE node_id IS NULL OR path IS NULL"
            )
            # reports 为回收站补 deleted_at / deleted_by 列
            report_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(reports)").fetchall()
            }
            for name in ("deleted_at", "deleted_by"):
                if name not in report_columns:
                    connection.execute(f"ALTER TABLE reports ADD COLUMN {name} TEXT")
            # 失败项排行用的小字段：老库报告没有它，排行按需解析 report_json 后回填（见 app._fail_ranking）
            if "fail_names_json" not in report_columns:
                connection.execute("ALTER TABLE reports ADD COLUMN fail_names_json TEXT NOT NULL DEFAULT ''")
            for name, definition in {
                "report_kind": "TEXT NOT NULL DEFAULT 'FULL'",
                "chain_root_run_id": "TEXT",
                "scope_json": "TEXT",
            }.items():
                if name not in report_columns:
                    connection.execute(f"ALTER TABLE reports ADD COLUMN {name} {definition}")
            connection.execute(
                "UPDATE reports SET chain_root_run_id = COALESCE(("
                "  SELECT r.id FROM test_runs r WHERE r.id = reports.run_id"
                "), run_id) WHERE chain_root_run_id IS NULL OR chain_root_run_id = ''"
            )
            # reports 补 script_id：合格 / 复测按「SN + 流程」判定，报告要能稳定归到流程上。
            # 老数据从 test_runs.script_id 回填（同一次运行写入的就是它；快照里没有流程 ID 的老报告留空，
            # 不计入任何流程）。回填每次启动都做：列存在但仍有 NULL（升级后跑过旧版本、异常中断等）也能补上；
            # 用一条 UPDATE 关联而不是读 report_json——单份报告 JSON 可达几十 KB，历史量大时不该整表读进内存。
            if "script_id" not in report_columns:
                connection.execute("ALTER TABLE reports ADD COLUMN script_id INTEGER")
            connection.execute(
                "UPDATE reports SET script_id = ("
                "  SELECT r.script_id FROM test_runs r WHERE r.id = reports.run_id"
                ") WHERE script_id IS NULL AND EXISTS ("
                "  SELECT 1 FROM test_runs r WHERE r.id = reports.run_id AND r.script_id IS NOT NULL"
                ")"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_reports_sn_script ON reports(sn, script_id)")
            # 看板统计专用覆盖索引：累计/今日的 COUNT/SUM（deleted_at IS NULL [AND finished_at BETWEEN]）
            # 与失败项排行（deleted_at IS NULL AND status='FAIL' AND finished_at>=?）都走它，不扫全表。
            # 三列的顺序是验证过的：两列版 (deleted_at, status) 会被规划器拿去跑今日统计（要回表读
            # finished_at），反而更慢。放在补列之后：老库的 reports 起初没有 deleted_at 列
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_reports_deleted_finished ON reports(deleted_at, finished_at, status)"
            )
            # scripts 为工站绑定补 station_code 列；删除功能补 deleted_at 列（删除即隐藏，
            # 历史运行/报告引用的脚本 id 仍指向这一行，快照保证可复现）
            script_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(scripts)").fetchall()
            }
            if "station_code" not in script_columns:
                connection.execute("ALTER TABLE scripts ADD COLUMN station_code TEXT NOT NULL DEFAULT ''")
            if "deleted_at" not in script_columns:
                connection.execute("ALTER TABLE scripts ADD COLUMN deleted_at TEXT")
            # 主数据同步：uid 是跨终端稳定标识；hub_revision 是最后一次应用的 Hub revision；
            # sync_state 为 local/pending/synced/conflict；content_hash 用于推送时的内容一致性判断
            for name, definition in {
                "uid": "TEXT",
                "hub_revision": "INTEGER NOT NULL DEFAULT 0",
                "sync_state": "TEXT NOT NULL DEFAULT 'local'",
                "content_hash": "TEXT NOT NULL DEFAULT ''",
                # 列表接口的摘要字段：顶层测试项/节点数（流程库显示“N 项”）
                "step_count": "INTEGER NOT NULL DEFAULT 0",
            }.items():
                if name not in script_columns:
                    connection.execute(f"ALTER TABLE scripts ADD COLUMN {name} {definition}")
            # 老流程补 uid（逐行生成，避免随机碰撞导致唯一索引建不出来）
            for row in connection.execute("SELECT id FROM scripts WHERE uid IS NULL OR uid = ''").fetchall():
                connection.execute("UPDATE scripts SET uid = ? WHERE id = ?", (new_id("flow"), row["id"]))
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_scripts_uid ON scripts(uid) WHERE uid IS NOT NULL"
            )
            # sync_outbox 补 depends_on：报告状态要等对应的运行包先发出去
            outbox_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(sync_outbox)").fetchall()
            }
            if outbox_columns and "depends_on" not in outbox_columns:
                connection.execute("ALTER TABLE sync_outbox ADD COLUMN depends_on TEXT")
            # test_runs 为单步调试补 debug 列（调试运行不生成报告、不计入复测次数）
            run_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(test_runs)").fetchall()
            }
            if "debug" not in run_columns:
                connection.execute("ALTER TABLE test_runs ADD COLUMN debug INTEGER NOT NULL DEFAULT 0")
            # test_runs 补 ask_on_fail 列：生产执行台发起的运行在失败时弹窗询问是否继续后续测试
            if "ask_on_fail" not in run_columns:
                connection.execute(
                    "ALTER TABLE test_runs ADD COLUMN ask_on_fail INTEGER NOT NULL DEFAULT 0"
                )
            for name, definition in {
                "run_kind": "TEXT NOT NULL DEFAULT 'FULL'",
                "chain_root_run_id": "TEXT",
                "chain_seq": "INTEGER NOT NULL DEFAULT 1",
                "scope_json": "TEXT",
                "chain_closed_at": "TEXT",
            }.items():
                if name not in run_columns:
                    connection.execute(f"ALTER TABLE test_runs ADD COLUMN {name} {definition}")
            connection.execute(
                "UPDATE test_runs SET chain_root_run_id = id WHERE chain_root_run_id IS NULL OR chain_root_run_id = ''"
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_active_chain "
                "ON test_runs(chain_root_run_id) WHERE status = 'RUNNING'"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_test_runs_chain_seq "
                "ON test_runs(chain_root_run_id, chain_seq)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_reports_chain_root ON reports(chain_root_run_id)"
            )
            # flash_jobs 为烧录台“串口只在提交时选”补 config_json 列：手动任务的连接参数
            # 随任务保存，通道配置本身不再绑定串口（老任务该列为空，仍按通道名解析）
            job_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(flash_jobs)").fetchall()
            }
            if "config_json" not in job_columns:
                connection.execute(
                    "ALTER TABLE flash_jobs ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "manual" not in job_columns:
                connection.execute(
                    "ALTER TABLE flash_jobs ADD COLUMN manual INTEGER NOT NULL DEFAULT 0"
                )
            # flash_jobs 补 options_json 列：任务级烧录选项（擦除/校验/复位/超时）随任务留痕
            if "options_json" not in job_columns:
                connection.execute(
                    "ALTER TABLE flash_jobs ADD COLUMN options_json TEXT NOT NULL DEFAULT '{}'"
                )
            # aging_channels 为“每个通道独立选流程”补列（老库的通道都跟随任务流程，补默认空值即可）
            channel_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(aging_channels)").fetchall()
            }
            for name, definition in {
                "script_id": "INTEGER",
                "script_name": "TEXT",
                "script_version": "INTEGER",
                "flow_json": "TEXT NOT NULL DEFAULT ''",
                "endpoint_json": "TEXT NOT NULL DEFAULT '{}'",
            }.items():
                if name not in channel_columns:
                    connection.execute(f"ALTER TABLE aging_channels ADD COLUMN {name} {definition}")
            # mes_products / mes_stations 补 sync_mode 列：记录每行来自哪种主数据模式（simulator/http），
            # 关闭模拟数据时按它清掉模拟器同步的行（老数据空值按“当前模式”兜底，见 MESMasterData）
            # 以及主数据同步的 hub_revision / sync_state（从 Hub 应用的行 sync_mode='hub'、source 仍为 local）
            for table in ("mes_products", "mes_stations"):
                columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
                if "sync_mode" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN sync_mode TEXT NOT NULL DEFAULT ''")
                if "hub_revision" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN hub_revision INTEGER NOT NULL DEFAULT 0")
                if "sync_state" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN sync_state TEXT NOT NULL DEFAULT 'local'")
            # mes_products 补 description：产品是全系统主索引实体（code 即产品型号），说明随实体存放
            product_columns = {row["name"] for row in connection.execute("PRAGMA table_info(mes_products)").fetchall()}
            if "description" not in product_columns:
                connection.execute("ALTER TABLE mes_products ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            # mes_stations 补 product_model：工站按产品索引（建工站时从已建产品下拉选择，空 = 通用工站）
            station_columns = {row["name"] for row in connection.execute("PRAGMA table_info(mes_stations)").fetchall()}
            if "product_model" not in station_columns:
                connection.execute("ALTER TABLE mes_stations ADD COLUMN product_model TEXT NOT NULL DEFAULT ''")
            # 烧录任务与追溯记录补 product_model：烧录台行选的产品随任务/记录留痕
            # （老数据留空 = 通用/未知，不做固件名反查回填）
            for table in ("flash_jobs", "flash_records"):
                columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
                if "product_model" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN product_model TEXT NOT NULL DEFAULT ''")
            # 烧录任务补 firmware_id：固件仓版本化后提交时钉住具体版本条目，
            # 登记新版本/切换当前版本不再影响已提交任务的执行内容（老任务留空按名称回退）
            job_columns = {row["name"] for row in connection.execute("PRAGMA table_info(flash_jobs)").fetchall()}
            if "firmware_id" not in job_columns:
                connection.execute("ALTER TABLE flash_jobs ADD COLUMN firmware_id TEXT NOT NULL DEFAULT ''")
            # 产品主索引查询索引：流程/烧录任务/追溯记录/测试运行按产品筛选走索引
            connection.execute("CREATE INDEX IF NOT EXISTS idx_scripts_product ON scripts(product_model)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_flash_jobs_product ON flash_jobs(product_model)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_flash_records_product ON flash_records(product_model)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_test_runs_product ON test_runs(product_model)")
            # users 为工程师角色与功能分配重建（角色 CHECK 扩展 engineer + 补 features 列）
            user_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "features" not in user_columns:
                connection.execute("PRAGMA foreign_keys = OFF")
                try:
                    connection.executescript(_USERS_REBUILD_SCRIPT)
                finally:
                    connection.execute("PRAGMA foreign_keys = ON")
            user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
            if "hub_revision" not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN hub_revision INTEGER NOT NULL DEFAULT 0")
            # protocol_configs 为“多个通讯项”补 label / protocol 列；内置项的协议类型就是它的名字
            protocol_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(protocol_configs)").fetchall()
            }
            for name, definition in {"label": "TEXT NOT NULL DEFAULT ''", "protocol": "TEXT NOT NULL DEFAULT ''"}.items():
                if name not in protocol_columns:
                    connection.execute(f"ALTER TABLE protocol_configs ADD COLUMN {name} {definition}")
            builtin_names = list(DEFAULT_PROTOCOL_CONFIGS)
            connection.execute(
                f"UPDATE protocol_configs SET protocol = name WHERE protocol = '' "
                f"AND name IN ({','.join('?' * len(builtin_names))})",
                builtin_names,
            )
            now = utc_now()
            # 协议配置：缺失的协议补默认配置；已有配置与默认值合并（新增字段自动获得默认值），
            # 并兼容旧字段名 response_format → receive_format
            for name, config in DEFAULT_PROTOCOL_CONFIGS.items():
                connection.execute(
                    "INSERT OR IGNORE INTO protocol_configs(name, config_json, updated_at, protocol) VALUES (?, ?, ?, ?)",
                    (name, json_dumps(config), now, name),
                )
                row = connection.execute("SELECT config_json FROM protocol_configs WHERE name = ?", (name,)).fetchone()
                stored = json.loads(row["config_json"])
                merged = merge_protocol_config(config, stored)
                if merged != stored:
                    connection.execute(
                        "UPDATE protocol_configs SET config_json = ? WHERE name = ?",
                        (json_dumps(merged), name),
                    )
            # 预置通讯项（如 Modbus 协议下的“光栅尺通讯”）：缺失时补建；已有配置保留，空显示名补默认名
            for name, preset in PRESET_COMM_ITEMS.items():
                connection.execute(
                    "INSERT OR IGNORE INTO protocol_configs(name, config_json, updated_at, label, protocol) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (name, json_dumps(preset["config"]), now, preset["label"], preset["protocol"]),
                )
                connection.execute(
                    "UPDATE protocol_configs SET label = ? WHERE name = ? AND (label IS NULL OR label = '')",
                    (preset["label"], name),
                )
            # 软件更新（P4 自助更新，存量迁移）：操作员/工程师账号的显式功能列表补 update；
            # features 为 NULL 的账号走角色默认（默认列表里已含 update），不用动
            for user_row in connection.execute("SELECT username, role, features FROM users").fetchall():
                if user_row["role"] not in ("operator", "engineer") or not user_row["features"]:
                    continue
                try:
                    granted = json.loads(user_row["features"])
                except ValueError:
                    continue
                if isinstance(granted, list) and granted and "update" not in granted:
                    granted.append("update")
                    connection.execute(
                        "UPDATE users SET features = ? WHERE username = ?",
                        (json.dumps(granted), user_row["username"]),
                    )
            # 自定义通讯项：按各自的协议类型与默认值合并（新增字段同样自动获得默认值）
            for row in connection.execute(
                f"SELECT name, protocol, config_json FROM protocol_configs WHERE name NOT IN ({','.join('?' * len(builtin_names))})",
                builtin_names,
            ).fetchall():
                defaults = DEFAULT_PROTOCOL_CONFIGS.get(row["protocol"])
                if defaults is None:
                    continue
                stored = json.loads(row["config_json"])
                merged = merge_protocol_config(defaults, stored)
                if merged != stored:
                    connection.execute(
                        "UPDATE protocol_configs SET config_json = ? WHERE name = ?",
                        (json_dumps(merged), row["name"]),
                    )
            # 键值配置：工位策略、MES、烧录后端，缺失时写默认值
            for key, value in {**DEFAULT_SETTINGS, "mes": DEFAULT_MES_CONFIG, "flasher": DEFAULT_FLASHER_CONFIG}.items():
                connection.execute(
                    "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key, json_dumps(value), now),
                )
            # 烧录通道：旧部署只有单个全局烧录配置（flasher 键），没有通道键时按它生成
            # 名为 default 的通道——多工位并行烧录、流程 flash 动作按名字选通道都从这起步
            if connection.execute("SELECT 1 FROM settings WHERE key = 'flasher_profiles'").fetchone() is None:
                legacy = json.loads(
                    connection.execute("SELECT value_json FROM settings WHERE key = 'flasher'").fetchone()["value_json"]
                )
                profiles = {
                    "default": "default",
                    "profiles": [{
                        "name": "default",
                        "backend": str(legacy.get("backend") or "simulator"),
                        "config": legacy.get("config") if isinstance(legacy.get("config"), dict) else {},
                    }],
                }
                connection.execute(
                    "INSERT INTO settings(key, value_json, updated_at) VALUES ('flasher_profiles', ?, ?)",
                    (json_dumps(profiles), now),
                )
            # MES 配置合并：老配置缺 master_data 段或段内字段时按默认值补齐
            stored_mes = json.loads(
                connection.execute("SELECT value_json FROM settings WHERE key = 'mes'").fetchone()["value_json"]
            )
            merged_mes = {**DEFAULT_MES_CONFIG, **stored_mes}
            stored_master = stored_mes.get("master_data") if isinstance(stored_mes.get("master_data"), dict) else {}
            merged_master = {**DEFAULT_MES_CONFIG["master_data"], **stored_master}
            for entity in ("products", "stations"):
                stored_entity = stored_master.get(entity) if isinstance(stored_master.get(entity), dict) else {}
                merged_master[entity] = {**DEFAULT_MES_CONFIG["master_data"][entity], **stored_entity}
            merged_mes["master_data"] = merged_master
            if merged_mes != stored_mes:
                connection.execute(
                    "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = 'mes'",
                    (json_dumps(merged_mes), now),
                )
            # 空库时写入演示流程，保证首次启动即可完整走通扫码测试
            if connection.execute("SELECT COUNT(*) FROM scripts").fetchone()[0] == 0:
                definition = compile_script(DEFAULT_SCRIPT)
                connection.execute(
                    "INSERT INTO scripts(uid, name, product_model, definition_json, step_count, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id("flow"), definition["name"], definition["product_model"], json_dumps(definition),
                        len(definition.get("steps") or []), now, now,
                    ),
                )
            # 流程补 step_count（顶层测试项/节点数）：只处理还是 0 的行——列刚补上的老库、
            # 以及绕过接口直接写库的流程（脚本注入等）；解析失败的行留 0，下次启动再试
            stale_rows = connection.execute(
                "SELECT id, definition_json FROM scripts WHERE step_count = 0"
            ).fetchall()
            backfill = []
            for row in stale_rows:
                try:
                    parsed = json.loads(row["definition_json"])
                except ValueError:
                    continue
                count = len(parsed.get("steps") or []) if isinstance(parsed, dict) else 0
                if count:
                    backfill.append((count, row["id"]))
            if backfill:
                connection.executemany("UPDATE scripts SET step_count = ? WHERE id = ?", backfill)
        from .auth import AuthService

        # 初始化账号体系（默认 admin/operator 账号与登录密钥）；局部导入避免循环依赖
        AuthService(self).initialize()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务：BEGIN IMMEDIATE 提前获取写锁，异常回滚，保证多步写入原子性。"""
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        """查询单行；无结果返回 None。"""
        with self.session() as connection:
            return connection.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """查询多行，返回 Row 列表（可按列名访问）。"""
        with self.session() as connection:
            return connection.execute(sql, params).fetchall()

    def iter_rows(self, sql: str, params: tuple[Any, ...] = ()) -> Iterator[sqlite3.Row]:
        """逐行查询（游标取完之前连接保持打开）：大批量导出时用，不把全部行读进内存。"""
        with self.session() as connection:
            yield from connection.execute(sql, params)

    def backup_to(self, target: Path) -> int:
        """把数据库在线备份到另一个文件（SQLite backup API，读写不中断）；返回目标文件字节数。"""
        target.parent.mkdir(parents=True, exist_ok=True)
        source = self.connect()
        try:
            destination = sqlite3.connect(target)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        return target.stat().st_size

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """执行单条写语句，返回受影响行数。"""
        with self.session() as connection:
            cursor = connection.execute(sql, params)
            return cursor.rowcount

    def insert(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """执行 INSERT 并返回自增主键（lastrowid）；必须用同一连接取，跨连接会拿到别人的号。"""
        with self.session() as connection:
            cursor = connection.execute(sql, params)
            return int(cursor.lastrowid or 0)

    def setting(self, key: str, default: Any = None) -> Any:
        """读取 settings 表中的 JSON 配置；不存在时返回 default。"""
        row = self.one("SELECT value_json FROM settings WHERE key = ?", (key,))
        return json.loads(row["value_json"]) if row else default

    def save_setting(self, key: str, value: Any) -> None:
        """写入 settings 表（存在则覆盖），value 序列化为 JSON。"""
        self.execute(
            "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            (key, json_dumps(value), utc_now()),
        )

    def firmware_components(self) -> list[str]:
        """固件部件名单（settings 键 firmware_components，固件管理页可增删改）。

        老库缺键时 initialize() 会按 DEFAULT_FIRMWARE_COMPONENTS 补种；这里仍做兜底——
        键缺失或值坏了（不是字符串列表）就回退默认名单，保证登记/筛选永远有口径可用。
        """
        stored = self.setting("firmware_components")
        if not isinstance(stored, list):
            return list(DEFAULT_FIRMWARE_COMPONENTS)
        seen: set[str] = set()
        components: list[str] = []
        for item in stored:
            name = str(item or "").strip()
            if name and name not in seen:
                seen.add(name)
                components.append(name)
        return components or list(DEFAULT_FIRMWARE_COMPONENTS)

    def recover_interrupted_runs(self) -> None:
        """启动时收尾中断的运行：服务重启把 RUNNING 运行与其未完成项标记为失败。

        保证“单工站活动运行唯一”索引不会被崩溃残留占住，页面上也能看到明确的中断原因。
        """
        now = utc_now()
        with self.transaction() as connection:
            # 上传中途服务退出：UPLOADING 残留会让报告永远无法再次上传，按失败收尾
            connection.execute(
                "UPDATE reports SET mes_status = 'FAILED', mes_response = ? WHERE mes_status = 'UPLOADING'",
                ("服务重启导致上传中断，请重试",),
            )
            running = connection.execute("SELECT id FROM test_runs WHERE status = 'RUNNING'").fetchall()
            for run in running:
                connection.execute(
                    "UPDATE test_items SET status = 'FAIL', message = ?, finished_at = ? "
                    "WHERE run_id = ? AND status IN ('PENDING', 'RUNNING') AND skipped = 0",
                    ("服务重启导致测试中断，可重新扫码测试", now, run["id"]),
                )
                connection.execute(
                    "UPDATE control_events SET status = 'INTERRUPTED', finished_at = ? "
                    "WHERE run_id = ? AND status = 'RUNNING'",
                    (now, run["id"]),
                )
                connection.execute(
                    "UPDATE test_runs SET status = 'FAIL', error = ?, finished_at = ? WHERE id = ?",
                    ("服务重启导致测试中断", now, run["id"]),
                )
