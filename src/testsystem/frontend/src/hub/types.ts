/** 主服务端控制台用到的接口类型（与 hub/ 各路由的输出一一对应；比率都是百分比数值，分母为 0 时为 null）。 */

export type Role = "hub" | "cloud";

export interface MeResponse {
  user: { username: string; display_name: string; role: string; features?: string[] };
}

export interface Health {
  status: string;
  service: string;
  role: Role;
  version: string;
}

/** 统计口径的一段计数 + 由它算出的比率（看板、趋势、各分组行共用）。 */
export interface Rates {
  tests: number;
  passed: number;
  failed: number;
  retests: number;
  /** 产出：统计期内首次测试的「SN + 流程」数 */
  units: number;
  /** 良率（%） */
  yield: number | null;
  /** 一次通过率（%） */
  fpy: number | null;
  avg_duration_ms: number;
}

export type RangeKey = "today" | "24h" | "7d" | "30d";

export interface Trend<T> {
  granularity: string;
  labels: string[];
  points: T[];
}

export interface Counts {
  [key: string]: number | null;
}

export interface Activity {
  online_s: number | null;
  busy_s: number | null;
  utilization: number | null;
  testing_s: number | null;
  debug_s: number | null;
  aging_s: number | null;
  flash_s: number | null;
  online_hours: number | null;
  busy_hours: number | null;
}

export interface StationRow extends Rates, Activity {
  station_code: string;
  name: string;
  line: string;
  station_type: string;
  site: string;
  run_time_s: number;
}

export interface ProductRow extends Rates {
  product_model: string;
  name: string;
  site: string;
}

export interface OperatorRow extends Rates {
  operator: string;
  debug_runs: number;
}

export interface FlowRow extends Rates {
  flow_uid: string;
  name: string;
  debug_runs: number;
}

export interface Ranked {
  name: string;
  count: number;
}

export interface LatestResult {
  report_no: string;
  sn: string;
  product_model: string;
  station_code: string;
  status: string;
  finished_at: string;
  flow_uid: string;
  site: string;
}

export interface Dashboard {
  range: RangeKey;
  product: string;
  station: string;
  offset_minutes: number;
  generated_at: string;
  period: { since: string; until: string };
  site: string;
  cache_age_s: number;
  /** 算这份看板时的统计数据代数（有测试数据落库才变）；和 Live.data_revision 不一致说明有新数据刚到 */
  data_revision: number;
  kpis: Rates & {
    uph: number;
    daily_target: number | null;
    achievement: number | null;
    aborted: number;
    abnormal: number;
  };
  previous: { tests: number; yield: number | null; fpy: number | null; units: number };
  trend: Trend<Rates>;
  by_station: StationRow[];
  by_product: ProductRow[];
  by_operator: OperatorRow[];
  by_flow: FlowRow[];
  fail_ranking: { name: string; count: number; products: string[] }[];
  repairs: {
    auto: { rework: number; fixed: number; unfixed: number; fix_rate: number | null };
    manual: {
      total: number;
      fixed: number;
      scrap: number;
      pending: number;
      fix_rate: number | null;
      avg_minutes: number;
      defects: { code: string; name: string; count: number }[];
    };
  };
  latest: LatestResult[];
  aborted: number;
  abnormal: number;
  mes: {
    reports: number;
    success: number;
    failed: number;
    pending: number;
    retries: number;
    attempts: number;
    pass_not_uploaded: number;
    rate: number | null;
    used: boolean;
    by_station: { station_code: string; reports: number; success: number; failed: number; retries: number; pass_not_uploaded: number; rate: number | null }[];
  };
  scans: {
    total: number;
    allowed: number;
    blocked: number;
    block_rate: number | null;
    reasons: { reason: string; label: string; count: number }[];
    by_station: { station_code: string; total: number; blocked: number; block_rate: number | null }[];
  };
  debug: {
    runs: number;
    total_ms: number;
    avg_duration_ms: number;
    by_flow: { key: string; name: string; runs: number; total_ms: number; avg_duration_ms: number }[];
    by_operator: { key: string; name: string; runs: number; total_ms: number; avg_duration_ms: number }[];
    by_station: { key: string; name: string; runs: number; duration_sum: number; station_code: string }[];
  };
  flash: {
    total: number;
    ok: number;
    fail: number;
    rate: number | null;
    avg_duration_ms: number;
    jobs: number;
    jobs_ok: number;
    jobs_fail: number;
    jobs_cancelled: number;
    jobs_active: number;
    avg_job_duration_ms: number;
  };
  aging: {
    cycles: number;
    cycles_pass: number;
    cycles_fail: number;
    cycle_rate: number | null;
    units: number;
    units_pass: number;
    units_fail: number;
    units_stopped: number;
    pass_rate: number | null;
    hours: number;
    running_jobs: number;
    running_channels: number;
    running_units: number;
  };
  hourly: { hour: number; tests: number; passed: number; units: number }[];
}

// ---------- 实时状态 ----------

export type TerminalState = "offline" | "testing" | "aging" | "debug" | "flash" | "idle";

export interface LiveRun {
  run_id: string;
  sn: string;
  product_model: string;
  flow_uid: string;
  flow_name: string;
  started_at: string;
  current_item: string;
  elapsed_ms: number;
  total: number;
  done: number;
  passed: number;
  failed: number;
  skipped: number;
  progress: number | null;
}

export interface AgingChannelLive {
  channel_no: number;
  sn: string;
  status: string;
  cycle: number;
  cycles: number;
}

export interface AgingLive {
  job_id: string;
  name: string;
  started_at: string;
  channels: AgingChannelLive[];
  running: number;
  failed: number;
}

export interface Terminal {
  device_pk: number;
  station_code: string;
  name: string;
  site_code: string;
  device_id: string;
  app_version: string;
  enabled: boolean;
  online: boolean;
  state: TerminalState;
  last_seen_at: string;
  last_seen_s: number | null;
  master_cursor: number;
  latest_revision: number;
  synced: boolean;
  run: LiveRun | null;
  debug: boolean;
  flash: number;
  queue: number;
  aging: AgingLive | null;
}

export interface Live {
  supported: boolean;
  server_time: string;
  offline_after_s: number;
  latest_revision: number;
  /** 统计数据的代数：每有一批测试数据落库就变（心跳不算），看板据此立刻刷新 */
  data_revision: number;
  terminals: Terminal[];
  summary: {
    total: number;
    enabled: number;
    online: number;
    offline: number;
    testing: number;
    aging: number;
    debug: number;
    flash: number;
    idle: number;
    synced: number;
  };
  testing: (LiveRun & { station_code: string; station_name: string })[];
  aging: (AgingLive & { station_code: string; station_name: string })[];
}

// ---------- 统计页 ----------

export interface Scope {
  range: string;
  product: string;
  station: string;
  site: string;
  generated_at: string;
  period: { since: string; until: string };
  cache_age_s: number;
}

/** 老化的一个分组（任务 / 产品 / 工站）的计数 */
export type AgingUnitRow = {
  units: number;
  pass: number;
  fail: number;
  stopped: number;
  cycles: number;
  cycles_pass: number;
  cycles_fail: number;
  pass_rate: number | null;
  cycle_fail_rate: number | null;
  hours: number;
  site: string;
};

/** 原因排行的一条：次数 + 一条示例 */
export interface ReasonRow {
  message: string;
  count: number;
  example: string;
}

export interface AgingStats extends Scope {
  summary: {
    jobs: number;
    running_jobs: number;
    channels: number;
    running_channels: number;
    units: number;
    units_pass: number;
    units_fail: number;
    units_stopped: number;
    pass_rate: number | null;
    cycles: number;
    cycles_pass: number;
    cycles_fail: number;
    cycle_pass_rate: number | null;
    elapsed_hours: number;
    avg_cycles: number | null;
    avg_first_fail_cycle: number | null;
  };
  trend: Trend<{ cycles: number; pass: number; fail: number }>;
  by_job: (AgingUnitRow & {
    station_code: string;
    station_name: string;
    job_id: string;
    name: string;
    product_model: string;
    script_name: string;
    created_at: string;
    ended_at: string | null;
    channels: number;
    running: number;
    bound: number;
  })[];
  by_product: (AgingUnitRow & { product_model: string })[];
  by_station: (AgingUnitRow & { station_code: string; station_name: string })[];
  fail_reasons: ReasonRow[];
  first_fail: { bucket: string; count: number }[];
}

export interface AgingMetrics {
  station_code: string;
  job: { id: string; name: string; product_model: string; script_name: string; config: Record<string, unknown> };
  channel_no: number | null;
  channel: Record<string, unknown> | null;
  cycles: number;
  metrics: {
    name: string;
    n: number;
    min: number;
    max: number;
    mean: number;
    sigma: number;
    last: number;
    points: { cycle: number; channel_no: number; sn: string; at: string; value: number; status: string }[];
    /** 停机条件里针对这个变量的规则（画限值线用）：含 “<” 的是上限，含 “>” 的是下限 */
    limits: { operator: string; value: number }[];
  }[];
  site: string;
  generated_at: string;
}

/** 烧录的一个分组（固件 / 后端 / 目标 / 产品 / 工站 / 操作员）的计数 */
export type FlashGroup = {
  records: number;
  ok: number;
  fail: number;
  rate: number | null;
  avg_duration_ms: number;
  jobs: number;
  jobs_ok: number;
  jobs_fail: number;
  jobs_cancelled: number;
  job_rate: number | null;
  avg_queue_ms: number;
  avg_run_ms: number;
  site: string;
};

export interface FlashStats extends Scope {
  summary: {
    records: number;
    ok: number;
    fail: number;
    rate: number | null;
    avg_duration_ms: number;
    jobs: number;
    jobs_ok: number;
    jobs_fail: number;
    jobs_cancelled: number;
    job_rate: number | null;
    avg_queue_ms: number;
    avg_run_ms: number;
    active: number;
    manual_jobs: number;
    auto_jobs: number;
  };
  active_jobs: {
    site: string;
    station_code: string;
    sn: string;
    firmware_name: string;
    firmware_version: string;
    backend: string;
    product_model: string;
    status: string;
    progress: number;
    message: string;
    operator: string;
    created_at: string;
    started_at: string | null;
  }[];
  trend: Trend<{ records: number; records_ok: number; jobs_ok: number; jobs_fail: number; fail: number; rate: number | null }>;
  by_firmware: (FlashGroup & { firmware_name: string; firmware_version: string; firmware_sha256: string })[];
  by_backend: (FlashGroup & { backend: string })[];
  by_target: (FlashGroup & { target: string })[];
  by_product: (FlashGroup & { product_model: string })[];
  by_station: (FlashGroup & { station_code: string; station_name: string })[];
  by_operator: (FlashGroup & { operator: string })[];
  by_status: { status: string; count: number }[];
  reasons: ReasonRow[];
  job_reasons: (ReasonRow & { status: string })[];
}

export interface ItemRow {
  item: string;
  tests: number;
  pass: number;
  fail: number;
  skipped: number;
  pass_rate: number | null;
  retries: number;
  retry_rate: number | null;
  total_ms: number;
  avg_duration_ms: number;
  measure: string;
  mean: number | null;
  sigma: number | null;
  cp: number | null;
  cpk: number | null;
  messages: { message: string; count: number; example: string }[];
}

export interface ItemStats extends Scope {
  summary: {
    tests: number;
    pass: number;
    fail: number;
    skipped: number;
    pass_rate: number | null;
    retries: number;
    retry_rate: number | null;
    total_ms: number;
    avg_duration_ms: number;
    items: number;
    spc_items: number;
  };
  items: ItemRow[];
  trend: Trend<{ total: number; pass: number; fail: number; skipped: number }>;
  item?: {
    item: string;
    tests: number;
    pass: number;
    fail: number;
    skipped: number;
    pass_rate: number | null;
    retries: number;
    retry_rate: number | null;
    total_ms: number;
    avg_duration_ms: number;
    cp: number | null;
    cpk: number | null;
    series: {
      label: string;
      lsl: number;
      usl: number;
      nominal: number | null;
      n: number;
      mean: number;
      sigma: number;
      min: number;
      max: number;
      cp: number | null;
      cpk: number | null;
      samples: { at: string; value: number }[];
    }[];
    points: {
      label: string;
      tests: number;
      pass: number;
      fail: number;
      rate: number | null;
      n: number;
      mean: number;
      lower: number;
      upper: number;
      lsl: number | null;
      usl: number | null;
    }[];
    messages: ReasonRow[];
    fail_products: { product_model: string; count: number }[];
    fail_stations: { station_code: string; count: number }[];
  };
}

export interface StationStats extends Scope {
  /** 活动时长来自终端心跳，只有厂内主服务端上有 */
  activity_supported: boolean;
  /** 区间内有没有收到过心跳；没有时各项时长为空（不是“没开机”） */
  summary: {
    stations: number;
    with_activity: boolean;
    online_hours: number | null;
    busy_hours: number | null;
    utilization: number | null;
    testing_hours: number | null;
    debug_hours: number | null;
    aging_hours: number | null;
    flash_hours: number | null;
    idle_hours: number | null;
    tests: number;
    units: number;
    yield: number | null;
    fpy: number | null;
    /** 节拍（秒）：有活时长 / 产出台数 */
    avg_cycle_s: number | null;
  };
  stations: (Activity & Rates & {
    station_code: string;
    site: string;
    name: string;
    enabled: boolean;
    last_seen_at: string;
    idle_s: number | null;
    cycle_s: number | null;
  })[];
  /** 今日 / 近 24 小时按小时出点（``hour``，同一个小时加在一起），更长的区间按天（``day``） */
  distribution: {
    granularity: "hour" | "day";
    points: { day?: string; hour?: string; online_s: number; busy_s: number; testing_s: number; aging_s: number; utilization: number | null }[];
  };
}

export interface AuditStats extends Scope {
  summary: { events: number; failed: number; users: number; actions: number; stations: number };
  by_action: { action: string; count: number; failed: number }[];
  by_user: { username: string; count: number; failed: number }[];
  by_station: { station_code: string; count: number; failed: number }[];
  /** 被拒绝的操作（越权 / 没有功能权限）：按操作 + 账号汇总，带一条操作对象示例 */
  failures: { action: string; username: string; count: number; example: string }[];
  trend: Trend<{ total: number; failed: number }>;
  events: {
    source: string;
    site: string;
    created_at: string;
    username: string;
    role: string;
    action: string;
    target: string;
    ip: string;
    station_code: string;
    status_code: number;
    detail: Record<string, unknown>;
    success: boolean;
  }[];
  users: string[];
  actions: string[];
  source: string;
  logins: boolean;
  username: string;
  action: string;
  q: string;
}

// ---------- SN 追溯 ----------

export interface TraceEntry {
  at: string;
  type: string;
  station_code: string;
  status: string;
  title: string;
  detail: string;
  ref: string;
  deleted?: boolean;
  mes_status?: string;
}

export interface TraceSite {
  site: string;
  product_model: string;
  product_name: string;
  first_seen_at: string;
  last_seen_at: string;
  summary: {
    tests: number;
    passed: number;
    failed: number;
    first_status: string;
    last_status: string;
    first_pass: boolean;
    rework: boolean;
    fixed: boolean;
    scans: number;
    scans_blocked: number;
    flash: number;
    flash_failed: number;
    aging_units: number;
    aging_failed: number;
    aging_cycles: number;
    repairs: number;
    repair_result: string;
    debug_runs: number;
  };
  tests: {
    report_no: string;
    run_id: string;
    station_code: string;
    station_name: string;
    product_model: string;
    flow_name: string;
    flow_version: number;
    status: string;
    started_at: string;
    finished_at: string;
    duration_ms: number;
    mes_status: string;
    deleted: boolean;
  }[];
  failed_items: { item_name: string; status: string; expected: unknown; actual: unknown; message: string; attempts: number }[];
  scans: Record<string, unknown>[];
  flash: { records: Record<string, unknown>[]; jobs: Record<string, unknown>[] };
  aging: { units: Record<string, unknown>[]; cycles: Record<string, unknown>[]; recent: Record<string, unknown>[] };
  repairs: Record<string, unknown>[];
  debug_runs: Record<string, unknown>[];
  timeline: TraceEntry[];
}

export interface Trace {
  sn: string;
  generated_at: string;
  sites: TraceSite[];
}

// ---------- 流程 ----------

/** 一份流程下发到各终端的进度：终端拉取到的主数据版本不小于流程的版本，就算已经拿到。 */
export interface Distribution {
  published: boolean;
  flow_revision: number;
  total: number;
  synced: number;
  devices: {
    station_code: string;
    name: string;
    enabled: boolean;
    online: boolean;
    last_seen_at: string;
    app_version: string;
    master_cursor: number;
    synced: boolean;
  }[];
}

export interface HubFlow {
  id: number;
  uid: string;
  name: string;
  product_model: string;
  station_code: string;
  version: number;
  enabled: boolean;
  step_count: number;
  sync_state: string;
  created_at: string;
  updated_at: string;
  site: string;
  revision: number;
  published: boolean;
  has_draft: boolean;
  draft_outdated: boolean;
  distribution: { total: number; synced: number };
  definition?: unknown;
  draft?: { definition: unknown; saved_by: string; saved_at: string; base_revision: number; step_count: number } | null;
}

// ---------- 主数据 / 固件 / 通讯项 ----------

export interface HubProduct {
  code: string;
  name: string;
  spec: string;
  description: string;
  enabled: boolean;
  revision: number;
  source: string;
  updated_at: string;
  site: string;
}

export interface HubStation {
  code: string;
  name: string;
  line: string;
  station_type: string;
  product_model: string;
  enabled: boolean;
  revision: number;
  source: string;
  updated_at: string;
  site: string;
}

export interface HubFirmware {
  /** 版本行 ID：校验 / 激活 / 单版本删除按它精确定位 */
  id: string;
  /** 固件名（= 文件名）：同名多行 = 版本历史 */
  name: string;
  /** 是否当前版本（同名恰一行 active；终端下载的就是它） */
  active: boolean;
  version: string;
  product_model: string;
  component: string;
  description: string;
  size: number;
  sha256: string;
  released_by: string;
  revision: number;
  created_at: string;
  updated_at: string;
  used_by: string[];
  file_ok: boolean;
}

export interface CommItem {
  name: string;
  protocol: string;
  label: string;
  builtin: boolean;
  managed: boolean;
  used_by: number;
  sites: string[];
}

// ---------- 维修 ----------

export interface Repair {
  id: number;
  sn: string;
  product_model: string;
  station_code: string;
  flow_uid: string;
  report_no: string;
  defect_code: string;
  phenomenon: string;
  cause: string;
  action: string;
  parts: string;
  operator: string;
  result: string;
  minutes: number;
  note: string;
  created_by: string;
  created_at: string;
  revision: number;
  defect_name: string;
  product_name: string;
  station_name: string;
  flow_name: string;
  updated_at: string;
  site: string;
}

export interface RepairCode {
  code: string;
  name: string;
  category: string;
  sort: number;
  updated_at: string;
  in_use: number;
}

// ---------- 报告 ----------

export interface HubReport {
  device_id?: string;
  flow_uid?: string;
  id: string;
  report_no: string;
  run_id: string;
  site: string;
  sn: string;
  product_model: string;
  station: string;
  station_code: string;
  script_name: string;
  script_version: number;
  status: string;
  summary: Record<string, unknown>;
  started_at: string;
  finished_at: string;
  duration_ms: number;
  mes_status: string;
  mes_attempts: number;
  mes_response: string | null;
  uploaded_at: string | null;
  deleted_at: string | null;
  deleted_by: string | null;
}

export interface HubReportAttachment {
  filename: string;
  name: string;
  item_id?: string;
  bytes?: number;
}

/** 报告详情：列表字段 + 完整报告 JSON（测试项、控制流、烧录记录） */
export interface HubReportImage {
  filename: string;
  name: string;
  item_id?: string;
  bytes?: number;
}

export interface HubReportDetail extends HubReport {
  summary: { total?: number; passed?: number; failed?: number; skipped?: number } & Record<string, unknown>;
  images?: HubReportImage[];
  attachments?: HubReportAttachment[];
  items: {
    item_id?: string;
    name: string;
    message?: string;
    actual: unknown;
    expected: unknown;
    attempts?: number;
    duration_ms?: number;
    status: string;
    prints?: unknown[];
    assertions?: unknown[];
  }[];
  controls?: { name: string; type: string; path?: string; status: string; details?: unknown }[];
  flash_records?: {
    firmware?: { name?: string; version?: string; sha256?: string };
    backend?: string;
    ok?: boolean;
    message?: string;
    duration_ms?: number;
    finished_at?: string;
  }[];
  operator?: string;
}

// ---------- 终端 / 站点 / 云端上报 / 系统概览 ----------

export interface Device {
  id: number;
  station_code: string;
  site_code: string;
  name: string;
  device_id: string;
  app_version: string;
  last_seen_at: string | null;
  enabled: boolean;
  created_at: string;
  /** 脚本下发范围：all=全量 / station=仅本工站 */
  flow_scope?: string;
}

/** 终端自助接入的接入方式：关闭（只能手动登记）/ 开放接入（不用码）/ 接入码 */
export type EnrollmentMode = "off" | "open" | "code";

/** 一个接入码的状态（接口里不含明文：明文只在生成时返回一次） */
export interface EnrollmentCode {
  id: number;
  scope: "global" | "station";
  station_code: string;
  note: string;
  /** 现在能不能用（没作废、没过期） */
  enabled: boolean;
  expired: boolean;
  expires_at: string | null;
  uses: number;
  /** 专属接入码第一次被谁使用就归谁（设备标识） */
  device_id: string;
  created_by: string;
  created_at: string;
  last_used_at: string | null;
}

/** 终端自助接入的全貌：接入方式、自动发现开关、通用接入码与专属接入码 */
export interface EnrollmentSettings {
  mode: EnrollmentMode;
  /** 允许终端自动发现本服务端（没填地址的终端在局域网里自己找到它） */
  discovery: boolean;
  /** UDP 应答是否真的在监听：开关开着却为 false，是端口被占或被防火墙拦了 */
  discovery_listening: boolean;
  discovery_port: number;
  discovery_error: string;
  /** 网页服务只监听本机地址：只有同一台电脑上的终端能发现并连上，局域网里的终端不行 */
  discovery_local_only: boolean;
  /** 配置里写死的对外网址（[hub] advertise_url，Docker 部署用）；没配是空串 */
  discovery_url: string;
  updated_at: string;
  global_code: EnrollmentCode | null;
  station_codes: EnrollmentCode[];
}

export interface Site {
  code: string;
  name: string;
  created_at: string;
  device_id: string;
  app_version: string;
  last_seen_at: string | null;
  enabled: boolean;
  online: boolean;
}

/** 一个站点（厂内 Hub 就是它自己）的数据量 */
export interface SiteMetrics {
  master: { products: number; stations: number; flows: number; latest_revision: number };
  reports: { count: number; bytes: number; recent: number; recent_pass: number };
  runs: number;
  flash_records: number;
  aging_cycles: number;
  audit_logs: number;
}

/** 系统概览：厂内 Hub 把自己的数据量平铺在顶层；云端另有站点清单、各站点数据量与合计 */
export type Overview = {
  role: Role;
  hub_version: string;
  site_code: string;
  devices?: { total: number; online: number };
  sites?: Site[];
  by_site?: Record<string, SiteMetrics>;
  totals?: {
    sites: number;
    online: number;
    master: SiteMetrics["master"];
    reports: number;
    reports_bytes: number;
    reports_recent: number;
    reports_recent_pass: number;
    runs: number;
    flash_records: number;
    aging_cycles: number;
    audit_logs: number;
  };
} & Partial<SiteMetrics>;

export interface Batch {
  site: string;
  station_code: string;
  batch_id: string;
  kind: string;
  event_count: number;
  received_at: string;
}

export interface UplinkStatus {
  config: {
    enabled: boolean;
    url: string;
    interval_seconds: number;
    timeout_seconds: number;
    verify_tls: boolean;
    has_token: boolean;
  };
  device_id: string;
  cloud_version: string;
  site_code: string;
  master_cursor: number;
  master_latest: number;
  last_success_at: string;
  last_error: string;
  last_error_at: string;
  oldest_pending: string | null;
  pending: Record<string, number>;
  pending_total: number;
  reports_unsynced: number;
  errors: number;
}

export interface AuditEntry {
  id: number;
  created_at: string;
  username: string;
  role: string;
  action: string;
  target: string;
  detail: Record<string, unknown>;
  ip: string;
  success: boolean;
}

export interface AuditQuery {
  total: number;
  actions: string[];
  items: AuditEntry[];
}

export interface HubBackup {
  name: string;
  size: number;
  created_at: string;
  auto: boolean;
  db_bytes: number;
  firmware_files: number;
  broken?: boolean;
}

export interface MaintenanceResult {
  cycles: number;
  logs: number;
  backup: HubBackup | null;
  errors: string[];
}

export interface CameraMetricStat {
  n: number;
  mean: number;
  std: number;
  min: number;
  p10: number | null;
  p50: number | null;
  p90: number | null;
  max: number;
}

export interface CameraStepStat {
  item: string;
  tests: number;
  pass: number;
  fail: number;
  skipped: number;
  pass_rate: number | null;
  fail_rate: number | null;
  first_pass: number;
  first_pass_rate: number | null;
  retries: number;
  retry_rate: number | null;
  avg_duration_ms: number;
  p95_duration_ms: number;
  quality: Record<string, CameraMetricStat>;
  fail_messages: { message: string; count: number }[];
}

export interface CameraGroupStat {
  runs: number;
  pass_rate: number | null;
  fpy_rate: number | null;
  avg_duration_ms: number;
}

export interface CameraFailureImage {
  filename: string;
  name: string;
  bytes?: number;
}

export interface CameraFailureItem {
  report_no: string;
  site: string;
  item_id: string;
  item_name: string;
  sn: string;
  station: string;
  finished_at: string;
  message: string;
  status: string;
  images: CameraFailureImage[];
  quality?: Record<string, number>;
}

export interface CameraStats {
  prefix: string;
  quality_labels?: Record<string, string>;
  summary: {
    runs: number;
    pass_runs: number;
    fail_runs: number;
    fpy_runs: number;
    pass_rate: number | null;
    fail_rate: number | null;
    fpy_rate: number | null;
    avg_duration_ms: number;
    p95_duration_ms: number;
  };
  steps: CameraStepStat[];
  trend: {
    granularity: string;
    labels: string[];
    runs: number[];
    pass_rate: (number | null)[];
    fpy_rate: (number | null)[];
  };
  by_station: (CameraGroupStat & { station: string })[];
  by_operator: (CameraGroupStat & { operator: string })[];
  by_product: (CameraGroupStat & { product_model: string })[];
  failures: CameraFailureItem[];
  period: { since: string; until: string };
  generated_at: string;
}

/** 整机时长统计：区间内完整跑完全部测试项的 SN 机器的整机耗时与汇总 */
export interface SnDurationStats extends Scope {
  summary: {
    runs: number;
    sns: number;
    flows: number;
    pass: number;
    pass_rate: number | null;
    avg_ms: number | null;
    p50_ms: number | null;
    p90_ms: number | null;
    min_ms: number | null;
    max_ms: number | null;
  };
  histogram: { name: string; count: number; sub: string; from_ms: number; to_ms: number }[];
  flow_options: { flow_uid: string; flow_name: string }[];
  flows: {
    flow_uid: string;
    flow_name: string;
    sns: number;
    runs: number;
    pass: number;
    pass_rate: number | null;
    avg_ms: number | null;
    p50_ms: number | null;
    min_ms: number | null;
    max_ms: number | null;
  }[];
  sns: {
    sn: string;
    site: string;
    flow_uid: string;
    flow_name: string;
    product_model: string;
    station_code: string;
    last_ms: number;
    last_status: string;
    last_finished_at: string;
    last_report_no: string;
    runs: number;
    pass: number;
    pass_rate: number | null;
    avg_ms: number | null;
    p50_ms: number | null;
    min_ms: number | null;
    max_ms: number | null;
  }[];
  sn_total: number;
  truncated: boolean;
}
