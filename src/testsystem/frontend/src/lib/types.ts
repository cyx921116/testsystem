/** 后端 API 实体类型：与 app.py / auth.py / mes_master.py 的响应结构对应。 */

import type { DiagnosticSnapshot } from "./deviceDiagnostics";

export interface User {
  username: string;
  display_name: string;
  role: string;
  features?: string[];
  enabled?: boolean;
  /** 能否删除：只有已停用的非内置账号可删（账号页据此显示“删除”） */
  deletable?: boolean;
  updated_at?: string;
  /** 仅在登录响应里出现：这个账号还在用初始密码（顶栏提醒尽快修改） */
  default_password?: boolean;
}

export interface ScriptInfo {
  uid?: string;
  id: number;
  name: string;
  product_model: string;
  station_code: string;
  version: number;
  enabled: boolean;
  /** 顶层测试项/节点数：列表摘要就带（流程库显示“N 项”） */
  step_count?: number;
  /** 完整定义：列表摘要不带（大流程库时列表接口只发元数据），GET /api/scripts/{id} 详情才有 */
  definition?: any;
  /** 以下是主服务端控制台上的流程才带的：草稿 / 发布状态与下发进度（终端上没有这些字段） */
  /** 发布过至少一次 */
  published?: boolean;
  /** 服务端上有待发布的草稿 */
  has_draft?: boolean;
  draft_saved_at?: string;
  /** 草稿起草之后正式版本被更新过（发布时要先确认覆盖） */
  draft_outdated?: boolean;
  /** 已下发到几台终端 */
  distribution?: { total: number; synced: number };
  site?: string;
  /** 主数据版本号：终端拉取到的版本不小于它就算已下发 */
  revision?: number;
  /** draft = 还没发布过；pending = 有待发布的草稿；synced = 与正式版本一致 */
  sync_state?: string;
  /** 正式版本最近一次更新的时间 */
  updated_at?: string;
  draft?: { definition: unknown; saved_by: string; saved_at: string; base_revision: number; step_count: number } | null;
}

/** 调试副本（终端）：某条已发布流程的本地编辑副本（每流程一份），提交后为 Hub 草稿 */
export interface ScriptCopyInfo {
  id: number;
  flow_uid: string;
  name: string;
  base_version: number;
  base_hub_revision: number;
  step_count?: number;
  created_at: string;
  updated_at: string;
  submitted_at?: string;
  state: 'editing' | 'submitted';
  definition?: any;
}

export interface MasterItem {
  code: string;
  name: string;
  spec?: string;
  /** 产品说明（产品主索引实体的描述字段；本地维护/MES 同步均可带） */
  description?: string;
  /** 工站所属产品型号（仅 stations；产品行该字段为空） */
  product_model?: string;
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

/** 系统设置：工位策略（终端工站、默认操作员、SN 正则、自动上传、复测上限）+ 扫码即测 + 记录保留 + 自动备份。 */
export interface StationSettings {
  station_id: string;
  operator: string;
  sn_pattern: string;
  max_retests: number;
  /** 连上 Hub 时已测 SN 与在测占用由 Hub 全局统一判定（默认开启） */
  sn_hub_guard?: boolean;
  /** 未接 Hub 时的 SN 策略：local 按本机规则 / allow 断网放行联网补传 / forbid 必须连 Hub */
  sn_offline_policy?: string;
  /** 调试模式：同步与自动上报停用、运行不进同步队列，页面顶部常显调试横幅（仅管理员可切） */
  debug_mode?: boolean;
  /** 多工位并行上限：全部工位同时 RUNNING 的运行总数（含调试），超出时新测试拒绝开始 */
  max_parallel_tests?: number;
  /** 烧录台并行上限：同时执行的手动烧录任务数 */
  flash_job_parallel?: number;
  /** 烧录卡死判定：连续多少秒没有进度就断开烧录器并判失败 */
  flash_stall_timeout_s?: number;
  auto_upload: boolean;
  /** 测试报告本地归档目录：测试结束自动存 PDF 文件（合格/不合格都保存）；相对路径基于数据目录，空 = 关闭 */
  report_save_dir?: string;
  /** 扫码即测：扫码预检通过后自动开始测试 */
  auto_start?: boolean;
  /** 老化“通过”轮次记录保留天数（0 = 不清理） */
  aging_keep_days?: number;
  auto_backup?: boolean;
  backup_interval_hours?: number;
  backup_keep?: number;
  audit_keep_days?: number;
}

/** 失败项排行的一项：最近多少天内失败最多的测试项。 */
export interface FailRankingEntry {
  name: string;
  count: number;
  products: string[];
}

export interface DashboardData {
  today: number;
  total: number;
  failed: number;
  passed?: number;
  today_passed: number;
  today_failed?: number;
  today_yield?: number | null;
  yield?: number;
  /** 工位上正在执行的测试（单步调试不算） */
  active_run_id?: string | null;
  recent_reports: ReportSummary[];
  fail_ranking?: FailRankingEntry[];
  fail_ranking_days?: number;
}

export interface ReportSummary {
  id: string;
  report_no: string;
  run_id?: string;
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
  summary: { passed: number; failed: number; total: number; skipped?: number };
  /** 回收站：进了回收站的报告带删除时间与删除人 */
  deleted_at?: string | null;
  deleted_by?: string | null;
}

export interface ReportListResponse {
  trash_revision?: string;
  total: number;
  items: ReportSummary[];
}

/** 报告列表的筛选条件（列表与 CSV 导出共用）。 */
export interface ReportFilters {
  sn: string;
  status: string;
  mes_status: string;
  product_model: string;
  station: string;
  date_from: string;
  date_to: string;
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
  /** 流程里屏蔽的测试项：没有执行，status 为 SKIP。 */
  skipped?: boolean;
}

export interface DebugState {
  paused: boolean;
  paused_at?: string;
  /** 暂停在测试项的哪个动作前（动作在测试项里的序号，从 0 起）；null = 停在测试项边界（第 1 个动作之前） */
  paused_action?: number | null;
  mode?: string;
  /** 「单步」的粒度：item 按测试项（执行完整个测试项才停）/ action 按动作（每个动作前都停） */
  step_unit?: "item" | "action";
  /** 执行范围：breakpoint 断点单步（默认）/ only 只执行选中步骤 / from 从选中步骤开始往后跑 */
  start_mode?: "breakpoint" | "only" | "from";
  /** only/from 的目标测试节点 ID */
  target?: string | null;
  /** 目标是否已执行（only/from 用来判断是否真的走到了） */
  target_done?: boolean;
  /** 这次调试有没有暂停点：断点模式恒有；only/from 默认没有（执行完自动结束），逐动作暂停启动时才有 */
  pausable?: boolean;
  breakpoints?: string[];
  /** 动作断点（“节点ID#动作序号”）：「继续」运行到这些动作前暂停 */
  action_breakpoints?: string[];
  /** 最近一次变量快照：暂停时为该测试项执行前的变量，测试项执行后刷新为执行后的值 */
  variables?: Record<string, unknown>;
  /** “打印变量”动作的累计输出 */
  prints?: RunPrint[];
  /** 最近进入的测试项节点 ID 及其动作列表（取自调试运行的流程版本；没有流程编排权限时为空） */
  actions_at?: string | null;
  actions?: Record<string, any>[];
  /** 暂停所在尝试里已执行动作的结果摘要（动作序号 → 文本） */
  action_results?: Record<string, string>;
  /** 已受理中止但执行线程还在收尾（卡在设备通讯里时等它返回/超时后退出） */
  aborting?: boolean;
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
  /** 终止已受理、还没落库收尾（「停止测试」点过、当前动作还没返回） */
  aborting?: boolean;
  debug?: DebugState;
  /** 待处理的人工交互（confirm/input/camera_view 动作弹窗）：非空时执行台弹窗等员工操作 */
  interactions?: RunInteraction[];
  /** v2 控制节点执行事件（生产页据此隐藏条件未命中分支的预览行） */
  controls?: Array<{
    node_id: string;
    type: string;
    path: string;
    status?: string;
    details?: { branch?: string; [key: string]: unknown } | null;
    finished_at?: string | null;
  }>;
  run_kind?: "FULL" | "PARTIAL" | string;
  chain_root_run_id?: string | null;
  chain_seq?: number;
  scope?: {
    mode?: string;
    target_item_id?: string | null;
    resolved_item_ids?: string[];
    resolved_node_ids?: string[];
    prerequisite_item_ids?: string[];
    reason?: string;
    [key: string]: unknown;
  } | null;
  chain?: ChainInfo | null;
}

export interface ChainRunSummary {
  run_id: string;
  chain_seq: number;
  run_kind: "FULL" | "PARTIAL" | string;
  status: string;
  report_id?: string | null;
  report_no?: string | null;
  report_kind?: string | null;
  report_status?: string | null;
  mes_status?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  scope_label?: string;
  executed_count: number;
  passed_count: number;
  failed_count: number;
  reason?: string;
}

export interface ChainItem {
  item_id: string;
  node_id: string;
  path?: string;
  iteration?: number | null;
  name: string;
  sequence: number;
  status: string;
  untested: boolean;
  in_scope_current: boolean;
  actual?: unknown;
  expected?: unknown;
  message?: string;
  duration_ms?: number;
  assertions?: RunItem["assertions"];
  prints?: RunItem["prints"];
  source_run_id?: string;
  source_run_kind?: string;
  source_chain_seq?: number;
  source_report_id?: string | null;
  execution_count?: number;
  attempts?: number;
}

export interface ChainInfo {
  root_run_id: string;
  chain_root_run_id: string;
  sn: string;
  station: string;
  operator: string;
  script_id: number;
  script_name: string;
  script_version: number;
  root_status: string;
  root_report_id?: string | null;
  root_report_no?: string | null;
  closed_at?: string | null;
  effective_status: "PASS" | "FAIL" | "INCOMPLETE" | "RUNNING" | string;
  latest_run_status: string;
  latest_run_kind: string;
  active_run_id?: string | null;
  partial_count: number;
  total_required: number;
  passed: number;
  failed: number;
  untested: number;
  skipped: number;
  runs: ChainRunSummary[];
  items: ChainItem[];
}

export type PartialPlanMode = "only" | "from" | "selected";

export interface PartialPlanItem {
  item_id: string;
  node_id: string;
  name: string;
  sequence: number;
  index: number;
  origin: "target" | "range" | "selected" | "prerequisite";
  effective_status: string;
}

export interface PartialMissingVariable {
  variable: string;
  producer_item_id: string;
  producer_item_ids: string[];
  producer_name: string;
  message: string;
}

export interface PartialInheritCandidate {
  variable: string;
  value: unknown;
  source_run_id: string;
  source_item_id: string;
  source_time: string;
}

export interface PartialPlan {
  chain_root_run_id: string;
  mode: string;
  target_item_id: string | null;
  target_node_id: string | null;
  target_name: string;
  target_index: number;
  items: PartialPlanItem[];
  resolved_item_ids: string[];
  resolved_node_ids: string[];
  prerequisite_item_ids: string[];
  prerequisite_names: string[];
  skipped_count: number;
  missing_variables: PartialMissingVariable[];
  inherit_candidates: PartialInheritCandidate[];
  inherited_variables: string[];
  passed_rerun_count: number;
  out_of_scope_untested_count: number;
  closing_item_missing: boolean;
  warnings: Array<{ code: string; message: string }>;
  hardware_checks: Array<{ code: string; ok: boolean | null; blocking: boolean; message: string }>;
  before_summary: { pass: number; fail: number; untested: number; skipped: number };
  after_if_pass: { pass: number; fail: number; untested: number; skipped: number; status: string };
  can_start: boolean;
  block_reasons: string[];
}

/** 一次人工交互的弹窗描述：kind=confirm 只等确认；kind=input 要输入数值（可选范围校验）；
 *  kind=camera_view 弹窗显示设备摄像头实时画面（mode=device 时带直连设备拉流用的地址）。 */
export interface RunInteraction {
  id: string;
  run_id: string;
  /** retry_ask：测试项勾了「失败后询问是否重测」，断言/执行失败后弹窗让操作员决定重测与否；
   *  continue_ask：测试项 on_fail=stop 且生产执行台开启失败询问，失败后弹窗让操作员决定是否继续后续测试 */
  kind: "confirm" | "input" | "camera_view" | "manual_jog" | "retry_ask" | "continue_ask";
  message: string;
  /** manual_jog 才有：允许点动的轴列表、默认步距与进给 */
  axes?: string[];
  step?: number;
  feed?: number;
  /** manual_jog 配置了光栅尺通讯项（如 sad350）时，弹窗显示光栅对应通道读数与清零按钮 */
  grating_comm?: string;
  /** manual_jog 光栅读数通道（X/Y/Z/U/W，缺省 X） */
  grating_axis?: string;
  /** 可选详细说明：弹窗里默认折叠在「查看详细说明」下，员工点开才看 */
  detail?: string;
  item_path: string;
  /** 失败询问弹窗（retry_ask / continue_ask）才有：本测试项配置的失败策略，用于按钮文案 */
  on_fail?: "stop" | "continue";
  unit?: string;
  min?: number | null;
  max?: number | null;
  /** input 才有：流程里显式配置的弹窗形式（yes_no=是/否按钮、number=数值输入框、text=文本输入框）；
   *  null / 缺省 = 自动判断（范围 0~1、无单位、提示以问号结尾 → 是/否按钮），规则见 lib/inputMode */
  input_mode?: "yes_no" | "number" | "text" | null;
  /** 可选超时 ms：配置后员工超时未操作，该测试项按失败处理 */
  timeout_ms?: number | null;
  /** camera_view 才有：画面来源（device=直连设备拉流；simulator=仿真占位画面；unavailable=取不到设备 IP） */
  mode?: "device" | "simulator" | "unavailable";
  /** camera_view 且 mode=device：设备 IP 与摄像头流端口（ws://host:port/ws_video） */
  host?: string;
  port?: number;
  /** camera_view 配了 inspect 时：算法 profile 名称或内联对象，实时画面弹窗据此调 /api/camera-inspect-frame 算参考建议 */
  inspect?: string | Record<string, unknown>;
  /** 人工确认 / 输入 / 重测询问弹窗期间：Carvera 设备诊断状态快照（等待时定时刷新，供人工判断状态） */
  diagnostics?: DiagnosticSnapshot | null;
  /** 测试项编辑时勾选的诊断参数 key 列表；未勾选时不带该字段且不下发 diagnostics（弹窗不显示诊断区） */
  diagnostics_params?: string[];
  created_at: string;
}

/** 实时画面弹窗下方展示的算法判定建议与逐项依据（仅供参考，不改变原流程判定） */
export interface CameraAdviceCheck {
  name: string;
  label: string;
  pass: boolean;
  skipped?: boolean;
  value?: number | null;
  expected_text?: string;
  text: string;
  brief?: string;
}

export interface CameraAdviceResult {
  pass: boolean;
  suggest: number;
  judge: number;
  verdict: string;
  verdict_label: string;
  summary: string;
  profile?: string;
  profile_hash?: string;
  passed_count: number;
  total_count: number;
  checks: CameraAdviceCheck[];
  note?: string;
  width?: number;
  height?: number;
}

export interface ScanResult {
  sn: string;
  can_start: boolean;
  message: string;
  active_run_id?: string;
  report?: { id: string; report_no?: string; status?: string } | null;
  /** 这是该 SN 的第几次测试 / 最多允许几次 */
  attempt?: number;
  max_attempts?: number;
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
  depends_on?: { key: string; value?: string; values?: string[] };
}

/** 通讯项摘要：连接参数、下发转换、响应解析各一句话（不使用通用编解码的协议后两句为空串）。 */
export interface CommSummary {
  connection: string;
  send: string;
  receive: string;
}

/** 通讯项（通讯配置页）：内置项名字即协议类型，自定义项（如 serial_2）由 protocol 指明类型。 */
export interface ProtocolInfo {
  name: string;
  /** 协议类型（serial、can…）：驱动与字段定义按它取。 */
  protocol: string;
  /** 协议类型的中文名（串口 Serial…）。 */
  protocol_label: string;
  /** 显示名：内置项即类型名，自定义项由用户起（如“串口-主板”）。 */
  label: string;
  builtin: boolean;
  description: string;
  driver_available: boolean;
  fields: ProtocolField[];
  config: Record<string, any>;
  summary: CommSummary;
}

/** 设备信号的取值来源：内置信号用 execute + path；自定义点表可用 request 或 execute + path/regex。 */
export interface SignalSource {
  kind: "request" | "execute";
  /** execute 的设备操作名（如 status、diagnose、read_holding_registers）。 */
  operation?: string;
  /** request 的指令内容。 */
  command?: string;
  /** request 的发送格式：text / hex。 */
  encoding?: "text" | "hex";
  /** execute 的操作参数。 */
  params?: Record<string, unknown>;
  /** 取值路径（点路径，列表下标用数字）。 */
  path?: string;
  /** 取值正则（与 path 二选一）。 */
  regex?: string;
  /** 正则捕获组（0 = 整个匹配）。 */
  group?: number;
}

/** 设备信号（内置 Carvera 信号或通讯项的自定义点表）。 */
export interface SignalInfo {
  key: string;
  label: string;
  group: string;
  unit: string;
  type: "auto" | "number" | "text";
  description: string;
  builtin: boolean;
  source: SignalSource;
}

/** 通讯项摘要条目（流程编辑器用）：不含原始配置，避免带出密码。 */
export interface CommItem {
  name: string;
  label: string;
  protocol: string;
  protocol_label: string;
  builtin: boolean;
  driver_available: boolean;
  summary: CommSummary;
}

/** 结构化帧里的一个字段（下发）：数值类型 / HEX / 自动校验 / 自动长度。 */
export interface FrameField {
  type: string;
  value?: unknown;
  byte_order?: string;
  scale?: number | string;
  /** checksum / length：从第几个字节开始算（默认 0）。 */
  from?: number | string;
  algorithm?: string;
}

export interface FrameSpec {
  fields: FrameField[];
}

/** “按字段拆分”的响应解析规则。 */
export interface ParseSpec {
  header?: string;
  checksum?: { algorithm: string; offset?: number; from?: number | string; byte_order?: string } | null;
  fields: { name: string; type: string; offset?: number | string; byte_order?: string; scale?: number | string }[];
}

export interface FirmwareItem {
  /** 条目 ID：提交烧录任务 / 校验 / 激活用它精确定位到某一个版本 */
  id: string;
  /** 固件名（= 文件名）：同名条目构成这个固件的版本历史 */
  name: string;
  version: string;
  /** 是否当前版本（同名固件恰有一条 active；流程和烧录台里没钉版本的引用烧它） */
  active?: boolean;
  product_model?: string;
  /** 固件所属整机部件（名单终端可配，见 /api/firmware/components），空 = 通用 */
  component?: string;
  description?: string;
  size: number;
  sha256: string;
  registered_at: string;
  /** Intel HEX 的地址范围（.bin 没有）；LPC：引导程序 0x0 起、应用 0x4000 起 */
  start_address?: number;
  end_address?: number;
}

/** 烧录追溯记录（GET /api/flash-records）：按 SN 可查、可导出、可下载工具日志。 */
export interface FlashRecordItem {
  id: number;
  run_id?: string | null;
  item_path?: string | null;
  sn: string;
  station: string;
  operator: string;
  /** 产品型号（产品主索引）：烧录台行选产品随任务留痕，老数据为空 = 通用 */
  product_model: string;
  firmware_name: string;
  firmware_version: string;
  firmware_sha256: string;
  backend: string;
  ok: boolean;
  message: string;
  duration_ms: number;
  finished_at: string;
  log_file: string;
  has_log: boolean;
}

export interface FlasherInfo {
  name: string;
  description: string;
  driver_available: boolean;
}

/** 一条烧录通道：名字 + 后端 + 该后端的连接参数（串口/探针/器件名/基地址等）。 */
export interface FlasherProfile {
  name: string;
  backend: string;
  config: Record<string, any>;
}

/** 烧录通道配置整体：default 为默认通道名。 */
export interface FlasherProfiles {
  default: string;
  profiles: FlasherProfile[];
}

/** 本机串口（GET /api/serial-ports）：烧录通道与通讯配置的串口下拉用。 */
export interface SerialPortInfo {
  device: string;
  description: string;
  hwid: string;
}

/** 烧录台任务：QUEUED 排队中 → RUNNING 执行 → OK / FAIL / CANCELLED。 */
export interface FlashJob {
  id: number;
  profile: string;
  backend: string;
  firmware_name: string;
  firmware_version: string;
  firmware_sha256: string;
  sn: string;
  target: string;
  station: string;
  operator: string;
  /** 产品型号（产品主索引）：烧录台行选产品随任务留痕，老数据为空 = 通用 */
  product_model: string;
  status: "QUEUED" | "RUNNING" | "OK" | "FAIL" | "CANCELLED";
  progress: number;
  message: string;
  details?: Record<string, any>;
  created_at: string;
  updated_at: string;
  finished_at?: string | null;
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
  /** 目录的 name 带末尾 /（与设备 ls 输出一致）；path 是拼好的完整设备路径 */
  path: string;
  directory: boolean;
  size: number;
  /** 修改日期，设备 ls -s 给的 YYYYMMDDhhmmss（不带 -s 的列表没有这个字段） */
  date?: string;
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
  transport?: "serial" | "usb" | "tcp" | "simulator";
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

/** 老化通道状态：未开始 / 运行中（含启动中）/ 通过 / 失败 / 已停止 / 异常（进程崩溃、失联）/ 已中断（服务重启）。 */
export type AgingChannelStatus = "IDLE" | "RUNNING" | "PASS" | "FAIL" | "STOPPED" | "ERROR" | "INTERRUPTED";

/** 一条停止规则：监控变量达到阈值（gte = 升到及以上，lte = 降到及以下）。 */
export interface AgingStopRule {
  variable: string;
  operator: "gte" | "lte";
  value: number;
}

/** 按变量值停止：任一/全部规则满足且连续 cycles 轮，通道正常结束（rules 为空 = 不启用）。 */
export interface AgingStopConditions {
  mode: "any" | "all";
  cycles: number;
  rules: AgingStopRule[];
}

/** 老化任务参数：循环间隔、运行时长（分钟）与循环次数（0 = 不限）、失败处理、监控变量、停止条件。 */
export interface AgingConfig {
  scan_mode: boolean;
  interval_s: number;
  duration_minutes: number;
  max_cycles: number;
  fail_policy: "stop" | "continue";
  fail_limit: number;
  metrics: string[];
  stop_conditions: AgingStopConditions;
}

/** 老化一轮里一个测试项的结果（与功能测试的逐项结果对应，外加打印输出）。 */
export interface AgingStepResult {
  id: string;
  name: string;
  status: string;
  actual: string;
  expected: string;
  message: string;
  duration_ms: number;
  attempts: number;
  assertions: any[];
  prints: { label: string; value: string; attempt: number }[];
}

/** 监控变量的累计统计（整个老化期间）。 */
export interface AgingStat {
  min: number | null;
  max: number | null;
  avg: number | null;
  count: number;
}

/** 通道的流程选择：custom=false 表示跟随任务的默认流程（script_* 为空）。 */
export interface AgingChannelFlow {
  script_id: number | null;
  script_name: string | null;
  script_version: number | null;
  custom: boolean;
}

/** 通道级连接方式：usb=USB 直连（WinUSB）、serial=串口 COM、tcp=IP；mode 为空表示跟随流程自带。 */
export type AgingChannelEndpointMode = "" | "usb" | "serial" | "tcp";

export interface AgingChannelEndpoint {
  mode: AgingChannelEndpointMode;
  port?: string;
  host?: string;
  tcp_port?: number;
  baudrate?: number;
  usb_serial?: string;
}

/** 老化通道：一台产品一个通道，各自一个子进程循环执行流程。 */
export interface AgingChannel {
  channel_no: number;
  sn: string | null;
  status: AgingChannelStatus;
  pid: number | null;
  cycle_count: number;
  pass_count: number;
  fail_count: number;
  first_fail_at: string | null;
  first_fail_cycle: number | null;
  last_cycle_at: string | null;
  last_message: string | null;
  started_at: string | null;
  finished_at: string | null;
  elapsed_s: number;
  /** 流程里的通讯项 → 本通道实际使用的通讯项（没映射的用流程自己的） */
  comm: Record<string, string>;
  /** 本通道选的物理连接方式与地址（优先于通讯项映射，不改变共用的流程快照） */
  endpoint: AgingChannelEndpoint;
  /** 本通道生效的流程：跟随任务，或自己另选的（设置时固化了快照） */
  flow: AgingChannelFlow;
  /** 本通道另选了流程时的通讯项列表（含可替换项）；跟随任务时为 null，用 job.flow_comms */
  flow_comms: AgingFlowComm[] | null;
  /** 最近一轮各监控变量的数值与累计统计 */
  values: Record<string, number>;
  stats: Record<string, AgingStat>;
  /** 最近一轮各测试项的结果 */
  steps: AgingStepResult[];
  running: boolean;
  pending: boolean;
  current_step: string | null;
  current_step_name: string | null;
  stopping: boolean;
}

/** 流程里用到的一个通讯项，以及同类型下可以替换成的通讯项。 */
export interface AgingFlowComm {
  name: string;
  protocol: string;
  label: string;
  options: { name: string; label: string }[];
}

export interface AgingSummary {
  total: number;
  running: number;
  idle: number;
  pass: number;
  fail: number;
  stopped: number;
}

/** 老化任务（详情：含通道实时状态，页面轮询）。 */
export interface AgingJob {
  id: string;
  name: string;
  product_model: string;
  script_id: number;
  script_version: number;
  script_name: string;
  operator: string;
  created_at: string;
  script: { id: number; name: string; version: number };
  config: AgingConfig;
  steps: { id: string; name: string; protocol: string; comm?: string | null }[];
  flow_comms: AgingFlowComm[];
  channels: AgingChannel[];
  summary: AgingSummary;
  status: "IDLE" | "RUNNING" | "FINISHED";
}

/** 老化任务（列表项）。 */
export interface AgingJobSummary {
  id: string;
  name: string;
  product_model: string;
  script: { id: number; name: string; version: number };
  config: AgingConfig;
  operator: string;
  created_at: string;
  summary: AgingSummary;
  cycles: number;
  fails: number;
  status: "IDLE" | "RUNNING" | "FINISHED";
}

/** 一轮老化记录。 */
export interface AgingCycle {
  id: number;
  cycle_no: number;
  sn: string | null;
  status: string;
  started_at: string;
  duration_ms: number;
  message: string | null;
  values: Record<string, number>;
}

/** 一轮的明细（失败/停止的轮次带各测试项结果）。 */
export interface AgingCycleDetail extends AgingCycle {
  channel_no: number;
  steps: AgingStepResult[] | null;
}

/** 流程能否用于老化，以及用到的通讯项与可作监控变量的变量名。 */
export interface AgingFlowPreview {
  script_id: number;
  name: string;
  version: number;
  enabled: boolean;
  supported: boolean;
  message: string;
  steps?: { id: string; name: string; protocol: string; comm?: string | null }[];
  comms?: { name: string; protocol: string; label: string }[];
  variables?: string[];
}

/** 趋势图的一条曲线：按轮次先后排列的数值，取不到数值的位置用 NaN 占位（折线断开）。 */
export interface TrendSeries {
  name: string;
  points: number[];
  color: string;
}

/** 一份备份文件（数据目录 backups/ 下的 zip）。 */
export interface BackupInfo {
  name: string;
  size: number;
  created_at: string;
  auto: boolean;
  db_bytes?: number;
  firmware_files?: number;
  broken?: boolean;
}

/** 操作日志的一条记录：谁在什么时候做了什么（只增不改）。 */
export interface AuditLogEntry {
  id: number;
  created_at: string;
  username: string;
  role: string;
  action: string;
  target: string;
  ip: string;
  status_code: number;
  success: boolean;
  detail: Record<string, unknown>;
}

export interface AuditLogResponse {
  total: number;
  actions: string[];
  items: AuditLogEntry[];
}

/** 一轮维护的结果：清掉的老化轮次记录数、操作日志条数、是否做了自动备份。 */
export interface MaintenanceResult {
  cycles: number;
  logs: number;
  backup: BackupInfo | null;
  errors: string[];
}

/** 登录页的初始账号提示：只有还在用初始密码的账号才会出现（改过密码后自动消失）。 */
export interface LoginHints {
  quick_fill: boolean;
  accounts: { username: string; password: string; role: string; display_name: string }[];
}

/** 数据同步配置（token 与接入码不在接口里返回，只给 has_token / has_enroll_code）。 */
export interface HubSyncConfig {
  enabled: boolean;
  url: string;
  station_code: string;
  interval_seconds: number;
  timeout_seconds: number;
  verify_tls: boolean;
  has_token: boolean;
  /** 是否填了接入码：终端凭它在主服务端上自助登记，换回自己的 token */
  has_enroll_code: boolean;
  /** 自动查找主服务端：没有地址、或填的地址连不上 5 分钟后，在局域网里找 */
  discovery: boolean;
  discovery_port: number;
  /** 由配置文件 testsystem.conf 的 [hub] 段（或环境变量）预置的项：页面上锁定 */
  managed: string[];
}

/** 数据同步状态：连接、游标、队列、冲突与错误数量。 */
export interface HubSyncStatus {
  config: HubSyncConfig;
  device_id: string;
  station_code: string;
  hub_version: string;
  site_code: string;
  /** 记住的主服务端标识（自动查找时只认它）；上一次自助接入的时间 */
  hub_id?: string;
  enrolled_at?: string;
  /** 正在局域网里找主服务端 */
  discovering?: boolean;
  /** 终端调试模式开着：同步与自动查找被强制停用（页面上显示提示） */
  debug_mode?: boolean;
  master_cursor: number;
  /** 服务端当前的主数据版本：比 master_cursor 大说明还有变更没拉到 */
  latest_revision?: number;
  last_success_at: string;
  last_error: string;
  /** 失败性质：unreachable=连不上主服务端、rejected=被主服务端拒绝、其他=同步错误 */
  last_error_kind?: string;
  oldest_pending: string | null;
  pending: Record<string, number>;
  pending_total: number;
  /** 还没落到本机固件仓的固件（下载 / 校验 / 重试中） */
  firmware_pending?: HubFirmwarePending[];
  conflicts: number;
  errors: number;
}

/** 一份还没到位的固件：主服务端释放了，本机还在下载、校验或等烧录任务结束后重试。 */
export interface HubFirmwarePending {
  name: string;
  op: string;
  version: string;
  revision: number;
  attempts: number;
  next_attempt_at: string | null;
  last_error: string;
  updated_at: string;
}

/** 主数据冲突：本地与远端载荷都保留，页面选择放弃或另存副本。 */
export interface SyncConflict {
  id: number;
  entity: "flow" | "product" | "station";
  key: string;
  local: Record<string, unknown>;
  remote: Record<string, unknown>;
  created_at: string;
}

/** 同步失败（例如远端流程校验不通过）。 */
export interface SyncError {
  id: number;
  entity: string;
  entity_key: string;
  revision: number;
  message: string;
  created_at: string;
}
