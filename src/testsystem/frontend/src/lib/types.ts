/** 后端 API 实体类型：与 app.py / auth.py / mes_master.py 的响应结构对应。 */

export interface User {
  username: string;
  display_name: string;
  role: string;
  features?: string[];
  enabled?: boolean;
  updated_at?: string;
}

export interface ScriptInfo {
  id: number;
  name: string;
  product_model: string;
  station_code: string;
  version: number;
  enabled: boolean;
  definition: any;
}

export interface MasterItem {
  code: string;
  name: string;
  spec?: string;
  line?: string;
  station_type?: string;
  source: string;
  enabled: boolean;
}

export interface MasterSyncInfo {
  items: MasterItem[];
  last_sync: string | null;
  mode?: string;
}

export interface StationSettings {
  station_id: string;
  operator: string;
  sn_pattern: string;
  max_retests: number;
  auto_upload: boolean;
}

export interface DashboardData {
  today: number;
  total: number;
  failed: number;
  today_passed: number;
  recent_reports: ReportSummary[];
}

export interface ReportSummary {
  id: string;
  report_no: string;
  sn: string;
  product_model: string;
  station: string;
  operator: string;
  script_name: string;
  script_version: number;
  status: string;
  mes_status: string;
  mes_attempts: number;
  started_at?: string;
  finished_at: string;
  duration_ms: number;
  summary: { passed: number; failed: number; total: number };
}

/** “打印变量”动作的输出（随测试项保存，进入报告）：label 为显示名或表达式原文，value 为执行到该动作时的值。 */
export interface RunPrint {
  label: string;
  value: string;
  attempt?: number;
  /** 仅调试状态里带：打印所属的测试项名称 */
  step?: string;
}

export interface RunItem {
  item_id?: string;
  node_id?: string;
  name: string;
  status: string;
  actual?: unknown;
  expected?: unknown;
  message?: string;
  duration_ms?: number;
  attempts?: number;
  assertions?: unknown[];
  prints?: RunPrint[];
  path?: string;
  iteration?: number;
}

export interface DebugState {
  paused: boolean;
  paused_at?: string;
  mode?: string;
  breakpoints?: string[];
  /** 最近一次变量快照：暂停时为该测试项执行前的变量，测试项执行后刷新为执行后的值 */
  variables?: Record<string, unknown>;
  /** “打印变量”动作的累计输出 */
  prints?: RunPrint[];
  /** 调试运行已结束（快照与打印输出仍保留，可继续查看） */
  finished?: boolean;
}

export interface TestRun {
  id: string;
  sn: string;
  status: string;
  items: RunItem[];
  product_model: string;
  station: string;
  script_id: number;
  script_version: number;
  operator: string;
  started_at: string;
  finished_at?: string;
  report_id?: string;
  report_no?: string;
  mes_status?: string;
  error?: string;
  debug_run?: boolean;
  debug?: DebugState;
}

export interface ScanResult {
  sn: string;
  can_start: boolean;
  message: string;
  active_run_id?: string;
  report?: { id: string } | null;
}

export interface ProtocolField {
  key: string;
  label: string;
  type: string;
  group?: string;
  default?: unknown;
  required?: boolean;
  placeholder?: string;
  help?: string;
  options?: { value: string; label: string }[];
  depends_on?: { key: string; value: string };
}

export interface ProtocolInfo {
  name: string;
  label: string;
  description: string;
  driver_available: boolean;
  fields: ProtocolField[];
  config: Record<string, any>;
}

export interface FirmwareItem {
  name: string;
  version: string;
  product_model?: string;
  description?: string;
  size: number;
  sha256: string;
  registered_at: string;
}

export interface FlasherInfo {
  name: string;
  description: string;
  driver_available: boolean;
}

export interface CommLogEntry {
  time: string;
  direction: string;
  summary: string;
  detail?: string;
}

export interface LocalFileEntry {
  name: string;
  path: string;
  directory: boolean;
  size: number;
}

export interface LocalFileListing {
  path: string;
  parent: string | null;
  entries: LocalFileEntry[];
}

export interface CarveraFileEntry {
  name: string;
  path: string;
  directory: boolean;
  size: number;
}

/** 手动控制页的串口选项（GET /api/manual/carvera/ports）。 */
export interface CarveraSerialPort {
  device: string;
  description: string;
  hwid: string;
}

/** UDP 3333 广播发现的设备（GET /api/manual/carvera/discover）；Carvera 固件 1.0.9 没有运行状态字段。 */
export interface CarveraDiscoveredDevice {
  name: string;
  ip: string;
  port: number;
  busy: boolean;
  state?: string;
}

/** 手动控制连接状态（GET /api/manual/carvera/connection）；未连接时只有 connected=false。 */
export interface CarveraConnection {
  connected: boolean;
  transport?: "serial" | "tcp" | "simulator";
  port?: string;
  baudrate?: number;
  host?: string;
  tcp_port?: number;
  connected_at?: string;
}

export interface ReportDetail extends ReportSummary {
  started_at: string;
  script: { name: string; version: number; definition?: any };
  items: RunItem[];
  controls?: { name: string; type: string; path: string; status: string; details: unknown }[];
  flash_records?: {
    firmware?: { name?: string; version?: string; sha256?: string };
    backend: string;
    ok: boolean;
    message?: string;
    duration_ms: number;
    finished_at: string;
  }[];
  uploaded_at?: string;
  mes_response?: string;
}
