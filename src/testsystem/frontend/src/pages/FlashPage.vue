<script setup lang="ts">
/**
 * 烧录台：多工位并行手动烧录。
 * 工位与任务绑定保存在跨路由存活的共享 store 中；卡片进度优先按任务 ID 精确解析，
 * 本地缓存与服务端乐观锁快照双重恢复，切页、刷新、重启后结果不会被静默清掉。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { ApiError, api, apiDownload } from "../lib/api";
import { formatTime } from "../lib/format";
import type { FirmwareItem, FlashJob, FlashRecordItem, FlasherInfo, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles, loadFirmware, loadMasterData } from "../stores/data";
import { productLabel, unifiedProductOptions } from "../lib/products";
import { hasFeature } from "../stores/session";
import { clearToastKey, toast, toastOnce } from "../stores/toast";
import { playFail, playPass } from "../lib/sound";
import { confirmDialog } from "../stores/confirm";
import StatusBadge from "../components/StatusBadge.vue";
import AppModal from "../components/AppModal.vue";
import FlashBackendFields from "../components/FlashBackendFields.vue";
import { BACKEND_FIELDS, PRIMARY_FIELDS, backendDefaults, backendLabels } from "../lib/flashBackends";
import type { BackendField } from "../lib/flashBackends";
import {
  SingleFlightPoller,
  missingBoundJobIds,
  retainActiveBindings,
  shouldClearSnOnJobOk,
} from "../lib/flashBenchState";
import {
  benchFreshJobIds,
  benchJobStatus,
  benchSubmittedSn,
  createEmptyBenchRow,
  ensureFlashBenchLoaded,
  flashBench,
  persistFlashBenchNow,
  rememberBoundJob,
  rememberBoundJobs,
  releaseBoundJobBinding,
  retryFlashBenchSync,
} from "../stores/flashBench";
import type { JobRow } from "../stores/flashBench";

const tab = ref<"bench" | "records">("bench");
const guideOpen = ref(false);
const rows = flashBench.rows;
const rowJobIds = computed(() => flashBench.rowJobIds);
const benchReady = ref(false);
const infoOpen = reactive<Record<string, boolean>>({});
const submittingRowUids = ref<string[]>([]);
const snRefs: (HTMLInputElement | null)[] = [];

function isInfoOpen(index: number): boolean {
  const row = rows[index];
  return row ? infoOpen[row.uid] ?? true : true;
}

function toggleInfo(index: number): void {
  const row = rows[index];
  if (row) infoOpen[row.uid] = !isInfoOpen(index);
}

function isRowSubmitting(index: number): boolean {
  const uid = rows[index]?.uid;
  return uid ? submittingRowUids.value.includes(uid) : false;
}

function setRowSubmittingByUid(uid: string, value: boolean): void {
  const rest = submittingRowUids.value.filter((item) => item !== uid);
  submittingRowUids.value = value ? [...rest, uid] : rest;
}

function isRowActiveOrQueued(index: number): boolean {
  const status = boundJob(index)?.status;
  return status === "RUNNING" || status === "QUEUED";
}

function canRemoveRow(index: number): boolean {
  return benchReady.value && rows.length > 1 && !isRowSubmitting(index) && !isRowActiveOrQueued(index);
}

function removeRowHint(index: number): string {
  if (isRowActiveOrQueued(index)) return "该工位任务正在排队或烧录，结束并收起后才能移除工位";
  if (rows.length <= 1) return "烧录台至少保留一个工位";
  return "移除这个工位（不影响其他工位）";
}
const availableBackends = computed(() => flasherList.value.filter((item) => item.name !== "external_tool" || hasFeature("firmware")));
const activeJobs = ref<FlashJob[]>([]);
const history = ref<FlashJob[]>([]);

/** 本工位绑定的任务：进行中在 active 里，结束后优先取精确查询/本地快照，历史列表只作展示补充。 */
function boundJob(index: number): FlashJob | null {
  const id = rowJobIds.value[index];
  if (id == null) return null;
  return activeJobs.value.find((job) => job.id === id)
    || flashBench.boundJobs[id]
    || history.value.find((job) => job.id === id)
    || null;
}

/** 没绑定到任何工位的进行中任务（如刷新页面后仍在跑的任务）：单独一块卡片展示，不丢进度。 */
const unboundActive = computed(() => activeJobs.value.filter((job) => !rowJobIds.value.includes(job.id)));

function dismissResult(index: number) {
  releaseBoundJobBinding(index);
  void persistFlashBenchNow();
}

function focusSn(index: number) {
  void nextTick(() => snRefs[index]?.focus());
}

/** SN 扫码枪回车 = 直接烧录（进行中/排队中不重复提交）。 */
function onSnEnter(index: number) {
  const job = boundJob(index);
  if (job && (job.status === "RUNNING" || job.status === "QUEUED")) return;
  void flashRow(index);
}

// ---------- 烧录记录（flash_records 追溯） ----------
const records = ref<FlashRecordItem[]>([]);
const recordTotal = ref(0);
const recordsLoading = ref(false);
const recordError = ref("");
const printOpen = ref(false);
const recordQuery = reactive({ sn: "", ok: "", product: "", date_from: "", date_to: "" });
const RECORD_QUERY_KEY = "pilot.flash.records.query";

function saveRecordQuery() {
  try {
    window.localStorage.setItem(RECORD_QUERY_KEY, JSON.stringify(recordQuery));
  } catch {
    /* 存不进去就算了 */
  }
}

function restoreRecordQuery() {
  try {
    const raw = window.localStorage.getItem(RECORD_QUERY_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw) as Partial<typeof recordQuery>;
    recordQuery.sn = String(parsed.sn ?? "");
    recordQuery.product = String(parsed.product ?? "");
    recordQuery.ok = String(parsed.ok ?? "");
    recordQuery.date_from = String(parsed.date_from ?? "");
    recordQuery.date_to = String(parsed.date_to ?? "");
  } catch {
    /* 忽略坏数据 */
  }
}
let previousActive = 0;

function recordSearchParams(): string {
  const params = new URLSearchParams();
  if (recordQuery.sn.trim()) params.set("sn", recordQuery.sn.trim());
  if (recordQuery.product) params.set("product", recordQuery.product === "__general__" ? "-" : recordQuery.product);
  if (recordQuery.ok) params.set("ok", recordQuery.ok);
  if (recordQuery.date_from) params.set("date_from", recordQuery.date_from);
  if (recordQuery.date_to) params.set("date_to", recordQuery.date_to);
  return params.toString();
}

const exportUrl = computed(() => `/api/flash-records/export.csv?${recordSearchParams()}`);
let recordQuerySeq = 0;

async function loadRecords() {
  const ticket = ++recordQuerySeq;
  recordsLoading.value = true;
  try {
    const query = recordSearchParams();
    const result = await api<{ total: number; items: FlashRecordItem[] }>(
      `/api/flash-records?limit=100${query ? `&${query}` : ""}`,
    );
    if (disposed || ticket !== recordQuerySeq) return;
    records.value = result.items;
    recordTotal.value = result.total;
    recordError.value = "";
  } catch (error) {
    if (disposed || ticket !== recordQuerySeq) return;
    recordError.value = `烧录记录加载失败：${(error as Error).message}（服务没重启到新版本时没有这个接口）`;
    toast((error as Error).message, "error");
  } finally {
    if (ticket === recordQuerySeq) recordsLoading.value = false;
  }
}

async function exportRecords() {
  try {
    await apiDownload(exportUrl.value, "flash-records.csv");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function downloadRecordLog(record: FlashRecordItem) {
  try {
    await apiDownload(`/api/flash-records/${record.id}/log`, `flash-record-${record.id}.log`);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 打印当前筛选出的记录（打印样式只保留弹窗内容）。 */
async function printRecords() {
  printOpen.value = true;
  await nextTick();
  window.print();
}
/** 历史/进行中任务的「详情」弹窗（查看完整消息与工具原始输出尾部）。 */
const detailJob = ref<FlashJob | null>(null);
let poller: SingleFlightPoller | null = null;

const flasherList = ref<FlasherInfo[]>([]);
const serialPorts = ref<SerialPortInfo[]>([]);

function defaultParam(backend: string): string {
  const primary = PRIMARY_FIELDS[backend];
  if (!primary?.key) return "";
  const value = backendDefaults(backend)[primary.key];
  return value == null ? "" : String(value);
}

function emptyRow(backend = "flashmagic"): JobRow {
  return createEmptyBenchRow(backend);
}

function primaryOf(backend: string) {
  return PRIMARY_FIELDS[backend] ?? { key: "", label: "", kind: "text" as const };
}

function onRowBackendChange(row: JobRow) {
  row.param = defaultParam(row.backend);
  row.config = {};
}

/** 只更新串口下拉选项，绝不清空已选串口：烧录器复位/USB 重枚举时 COM 口会短暂消失。 */
function applySerialPorts(ports: SerialPortInfo[]): void {
  serialPorts.value = ports;
}

let portSyncSeq = 0;

async function syncSerialPorts(): Promise<void> {
  const seq = ++portSyncSeq;
  try {
    const ports = await api<SerialPortInfo[]>("/api/serial-ports");
    if (!disposed && seq === portSyncSeq) applySerialPorts(ports);
  } catch {
    /* 下一次轮询再试 */
  }
}

async function refreshSerialPorts() {
  const seq = ++portSyncSeq;
  try {
    const ports = await api<SerialPortInfo[]>("/api/serial-ports");
    if (seq === portSyncSeq) applySerialPorts(ports);
    toast(`已刷新串口：${ports.length} 个`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

let portTimer: number | null = null;
let disposed = false;
function schedulePortSync(): void {
  if (disposed) return;
  portTimer = window.setTimeout(async () => {
    if (disposed) return;
    if (!document.hidden) await syncSerialPorts();
    schedulePortSync();
  }, 1500);
}

/** 行内设置 + 后端默认值 → 本次任务实际使用的配置（串口随任务下发，不写进通道）。 */
function effectiveConfig(row: JobRow): Record<string, any> {
  const config: Record<string, any> = { ...backendDefaults(row.backend), ...(row.config || {}) };
  const primary = PRIMARY_FIELDS[row.backend];
  if (primary?.key && String(row.param ?? "").trim() !== "") {
    config[primary.key] = primary.kind === "number" ? Number(row.param) : row.param;
  }
  return config;
}

/** 行 options → 提交载荷：擦除/校验/复位原样带上（后端与默认值合并），超时只在填了正数时带。 */
function rowOptionsPayload(row: JobRow): Record<string, any> {
  const source = row.options || {};
  const options: Record<string, any> = {
    erase: source.erase !== false,
    verify: source.verify !== false,
    reset: source.reset !== false,
  };
  const timeout = Number(source.timeout_ms);
  if (Number.isFinite(timeout) && timeout > 0) options.timeout_ms = Math.round(timeout);
  return options;
}

// ---------- 行内烧录参数（串口/波特率/探针等） ----------
const paramRowUid = ref<string | null>(null);
const paramForm = reactive<Record<string, any>>({});
const paramShowAdvanced = ref(false);
const paramTesting = ref(false);
const paramResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });
/** 本行的任务级烧录选项（与连接参数分开保存）：全默认时提交等价于不传 options。 */
const paramOptions = reactive({ erase: true, verify: true, reset: true, timeout_ms: "" });
let paramSessionSeq = 0;

const paramRow = computed(() => (paramRowUid.value === null ? null : rows.find((row) => row.uid === paramRowUid.value) ?? null));
const paramFields = computed<BackendField[]>(() => BACKEND_FIELDS[paramRow.value?.backend ?? ""] ?? []);
const paramRowNumber = computed(() => Math.max(0, rows.findIndex((row) => row.uid === paramRowUid.value)) + 1);
const paramHasAdvanced = computed(() => paramFields.value.some((field) => field.advanced));
/** 打开某一行的“参数”弹窗：值从行内 config 取，主参数以行里当前选择为准。 */
function closeRowParams() {
  paramSessionSeq += 1;
  paramRowUid.value = null;
  paramTesting.value = false;
  paramResult.kind = "";
  paramResult.text = "";
}

function openRowParams(index: number) {
  const row = rows[index];
  if (!row) return;
  paramSessionSeq += 1;
  paramTesting.value = false;
  paramRowUid.value = row.uid;
  Object.keys(paramForm).forEach((key) => delete paramForm[key]);
  const source = { ...backendDefaults(row.backend), ...(row.config || {}) };
  (BACKEND_FIELDS[row.backend] ?? []).forEach((field) => {
    const value = source[field.key] ?? field.default;
    paramForm[field.key] = field.type === "checkbox" ? Boolean(value) : value ?? "";
  });
  const primary = PRIMARY_FIELDS[row.backend];
  if (primary?.key) paramForm[primary.key] = row.param;
  const options = row.options || {};
  paramOptions.erase = options.erase !== false;
  paramOptions.verify = options.verify !== false;
  paramOptions.reset = options.reset !== false;
  paramOptions.timeout_ms = options.timeout_ms != null ? String(options.timeout_ms) : "";
  paramShowAdvanced.value = false;
  paramResult.kind = "";
  paramResult.text = "";
}

/** 表单值 → 通道参数：显式保存表单里显示的全部有效值（复选框含 false），
 * 留空的文本/数字项不写入——同名通道里手工填的高级参数（如工具路径）因此能保留。 */
function collectParamConfig(): Record<string, any> {
  const config: Record<string, any> = {};
  (BACKEND_FIELDS[paramRow.value?.backend ?? ""] ?? []).forEach((field) => {
    const value = paramForm[field.key];
    if (field.type === "checkbox") config[field.key] = Boolean(value);
    else if (field.type === "number") {
      if (value === "" || value == null) return;
      const numeric = Number(value);
      if (!Number.isNaN(numeric)) config[field.key] = numeric;
    } else if (value !== "" && value != null) config[field.key] = value;
  });
  return config;
}

function saveRowParams() {
  const row = paramRow.value;
  if (!row) return;
  const config = collectParamConfig();
  // 表单里没有对应字段的参数（手工写进 config 的后端扩展项，如 app_base_address / extra_args）原样保留，
  // 不能在打开一次参数弹窗保存后悄悄丢掉
  const fieldKeys = new Set((BACKEND_FIELDS[row.backend] ?? []).map((field) => field.key));
  Object.entries(row.config || {}).forEach(([key, value]) => {
    if (!fieldKeys.has(key)) config[key] = value;
  });
  const primary = PRIMARY_FIELDS[row.backend];
  if (primary?.key) {
    row.param = paramForm[primary.key] == null ? "" : String(paramForm[primary.key]);
    delete config[primary.key];
  }
  row.config = config;
  row.options = collectRowOptions();
  closeRowParams();
  toast("本工位烧录参数已保存，提交时随任务下发", "success");
}

/** 任务烧录选项表单 → 行 options：超时留空不写（执行时按固件大小自动估算）。 */
function collectRowOptions(): Record<string, any> {
  const options: Record<string, any> = {
    erase: Boolean(paramOptions.erase),
    verify: Boolean(paramOptions.verify),
    reset: Boolean(paramOptions.reset),
  };
  const timeout = Number(paramOptions.timeout_ms);
  if (paramOptions.timeout_ms !== "" && Number.isFinite(timeout) && timeout > 0) {
    options.timeout_ms = Math.round(timeout);
  }
  return options;
}

async function testRowParams() {
  const row = paramRow.value;
  if (!row || paramTesting.value) return;
  const uid = row.uid;
  const session = paramSessionSeq;
  const current = () => !disposed && paramSessionSeq === session && paramRowUid.value === uid;
  paramTesting.value = true;
  paramResult.kind = "";
  paramResult.text = "正在检查…";
  try {
    const response = await api<{ ok: boolean; message: string }>("/api/flasher/test", {
      method: "POST",
      body: { backend: row.backend, config: { ...(row.config || {}), ...collectParamConfig() } },
    });
    if (!current()) return;
    paramResult.kind = response.ok ? "success" : "error";
    paramResult.text = response.message;
  } catch (error) {
    if (!current()) return;
    paramResult.kind = "error";
    paramResult.text = (error as Error).message;
  } finally {
    if (current()) paramTesting.value = false;
  }
}

const busyCount = computed(() => activeJobs.value.filter((job) => job.status === "RUNNING").length);
const queuedCount = computed(() => activeJobs.value.length - busyCount.value);

/** 固件角色（LPC 约定）：引导程序从 0x0 起且不超过 16KB，应用从 0x4000 起。 */
function firmwareRole(item: FirmwareItem): "" | "引导程序" | "应用程序" | "整片镜像" {
  const start = item.start_address;
  const end = item.end_address;
  if (start == null || end == null) return "";
  if (start >= 0x100000) return "";  // 高位地址（如 STM32 0x08000000）不是 LPC 布局，不做角色标注
  if (start === 0) return end <= 0x4000 ? "引导程序" : "整片镜像";
  if (start >= 0x4000) return "应用程序";
  return "";
}

/** 行内固件选择的定位：值是条目 ID（提交即钉住这一版）；旧记忆里存的固件名也认（按名跟当前版本）。 */
function firmwareByIdOrRef(ref: string): FirmwareItem | undefined {
  return data.firmware.find((entry) => entry.id === ref)
    || data.firmware.find((entry) => entry.name === ref && entry.active)
    || data.firmware.find((entry) => entry.name === ref);
}

function firmwareRoleByName(name: string): string {
  const item = firmwareByIdOrRef(name);
  return item ? firmwareRole(item) : "";
}

function firmwareOptionLabel(item: FirmwareItem, withComponent = false): string {
  const role = firmwareRole(item);
  const component = (item.component || "").trim();
  const prefix = withComponent && component ? `[${component}] ` : "";
  const marker = item.active ? "" : "（历史）";
  return `${prefix}v${item.version} · ${item.name}${role ? `（${role}）` : ""}${marker}`;
}

/** 当前工位所选固件所属的整机部件（空串 = 通用）；未选/未登记时也返回空串。 */
function rowComponent(row: JobRow): string {
  if (!row.firmware) return "";
  return (firmwareByIdOrRef(row.firmware)?.component || "").trim();
}

/** 槽位旁展示的部件名称：没选固件提示未选，固件没填部件显示「通用」。 */
function rowComponentLabel(row: JobRow): string {
  if (!row.firmware) return "未选固件";
  return rowComponent(row) || "通用";
}

/** 收起配置时的一行摘要：连接方式 + 主参数（串口/器件名等）。 */
function rowBackendSummary(row: JobRow): string {
  const label = backendLabels[row.backend] || row.backend || "未选烧录方式";
  return row.param ? `${label} · ${row.param}` : label;
}

/** 收起配置时的一行摘要：产品（选了才显示）+ 固件名 + 版本 + 角色。 */
function rowFirmwareSummary(row: JobRow): string {
  if (!row.firmware) return "未选择固件";
  const item = firmwareByIdOrRef(row.firmware);
  if (!item) return `${row.firmware}（未登记）`;
  const role = firmwareRole(item);
  const component = (item.component || "").trim();
  const product = row.product ? `${row.product} · ` : "";
  return `${product}${component ? `[${component}] ` : ""}${item.name} v${item.version}${role ? `（${role}）` : ""}`;
}

/** 工位卡片底部进度条的百分比：完成固定 100%，其余取任务真实进度并夹在 0~100。 */
function jobProgress(index: number): number {
  const job = boundJob(index);
  if (!job) return 0;
  if (job.status === "OK") return 100;
  const value = Number(job.progress);
  return Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : 0;
}

/** 进度条上方的状态文案。 */
function jobStateText(index: number): string {
  const job = boundJob(index);
  if (!job) return "空闲 · 等待烧录";
  if (job.status === "QUEUED") return "排队中";
  if (job.status === "RUNNING") return "烧录中";
  if (job.status === "OK") return "PASS · 烧录完成";
  if (job.status === "FAIL") return "FAIL · 烧录失败";
  return statusText(job.status);
}

/** 进度条下方的一行当前进展文案。 */
function progressMessage(index: number): string {
  const job = boundJob(index);
  if (!job) return "扫描 SN 后回车或点「烧录」开始";
  if (job.status === "QUEUED") return job.message || `${job.profile} 排队等待执行…`;
  if (job.status === "RUNNING") return job.message || "…";
  if (job.status === "OK") return `${job.sn || "—"} 烧录成功 · 耗时 ${durationText(job.details?.duration_ms)} · 可扫下一台`;
  if (job.status === "FAIL") return `${job.sn || "—"} 烧录失败：${job.message || "请查看详情"}`;
  return job.message || statusText(job.status);
}

function isStalled(index: number): boolean {
  const job = boundJob(index);
  return Boolean(job && job.status === "RUNNING" && staleSeconds(job) >= staleExpected(job));
}

/** 固件仓里登记过的产品型号（去重排序）：烧录台行内产品索引下拉的选项。 */
const productOptions = computed<string[]>(() => unifiedProductOptions({ firmware: data.firmware }));

interface FirmwareGroup {
  label: string;
  items: FirmwareItem[];
}

/** 行内固件下拉按产品分组：选了产品只显示该产品 + 通用（未指定产品）的固件；"" 显示全部。
 *  每个固件名的当前版本排在该组最前（默认选它），历史版本跟在后面（label 带「历史」）。 */
function rowFirmwareGroups(row: JobRow): FirmwareGroup[] {
  const wanted = row.product.trim();
  const list = (wanted
    ? data.firmware.filter((item) => {
        const model = (item.product_model || "").trim();
        return !model || model === wanted;
      })
    : data.firmware
  )
    .slice()
    .sort((a, b) => {
      if (a.name !== b.name) return a.name.localeCompare(b.name);
      if (!!a.active !== !!b.active) return a.active ? -1 : 1;
      return String(b.registered_at || "").localeCompare(String(a.registered_at || ""));
    });
  // 分组口径：选了产品 → 按部件分组（部件名单见固件管理页「部件管理」，部件即产品下的二级索引）；
  // 全部产品 → 按产品分组（选项文本带部件，见 firmwareOptionLabel）
  const byComponent = Boolean(wanted);
  const groups = new Map<string, FirmwareItem[]>();
  for (const item of list) {
    const label = byComponent
      ? (item.component || "").trim() || "通用部件"
      : (item.product_model || "").trim() || "通用（未指定产品）";
    const bucket = groups.get(label);
    if (bucket) bucket.push(item);
    else groups.set(label, [item]);
  }
  // 部件顺序跟部件名单（固件管理页可维护）走，通用兜底排最后
  const order = byComponent ? [...data.firmwareComponents, "通用部件"] : [];
  const sorted = [...groups.entries()].sort((a, b) => {
    // 按部件：走固定部件顺序，通用最后；按产品：选中产品组最前，通用最后
    if (byComponent) {
      const ia = order.indexOf(a[0]);
      const ib = order.indexOf(b[0]);
      return (ia < 0 ? order.length : ia) - (ib < 0 ? order.length : ib);
    }
    if (a[0] === "通用（未指定产品）") return 1;
    if (b[0] === "通用（未指定产品）") return -1;
    return a[0].localeCompare(b[0]);
  });
  return sorted.map(([label, items]) => ({ label, items }));
}

/** 切换行内产品索引：当前固件不在新索引里就清掉，避免选了别的产品还带着旧固件提交。 */
function onRowProductChange(row: JobRow) {
  const wanted = row.product.trim();
  if (!row.firmware) return;
  const match = firmwareByIdOrRef(row.firmware);
  const model = (match?.product_model || "").trim();
  if (wanted && model && model !== wanted) {
    row.firmware = "";
  }
}

/** 毫秒 → 「1分25秒」；不足一分钟显示秒。 */
function durationText(ms?: number | null): string {
  const total = Math.max(0, Math.round(Number(ms || 0) / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return minutes ? `${minutes}分${String(seconds).padStart(2, "0")}秒` : `${seconds}秒`;
}

/** 距离上一次进度更新过了多少秒：长时间不更新说明设备可能没响应（进度条不动但时间在走）。 */
function staleSeconds(job: FlashJob): number {
  if (job.status !== "RUNNING") return 0;
  const updated = Date.parse(job.updated_at || job.created_at);
  if (Number.isNaN(updated)) return 0;
  return Math.max(0, Math.round((Date.now() - updated) / 1000));
}

/** 当前阶段声明的预期静默时长（消息里带「最长 N 秒」，如 MD5 校验/结束确认）：窗口内不算卡死。 */
function staleExpected(job: FlashJob): number {
  const match = /（最长 (\d+) 秒）/.exec(job.message || "");
  return match ? Math.max(5, Number(match[1])) : 5;
}

/** 校验结论文案（details.verified：true 回读一致 / false 未校验 / 缺省=该方式未上报）。 */
function verifyText(job: FlashJob): string {
  const details = (job.details ?? {}) as Record<string, any>;
  if (details.verified === true) return "通过（Flash 内容与固件一致）";
  if (details.verified === false) return details.verify_note ? `未校验：${details.verify_note}` : "未通过/未开启回读校验";
  return "";
}

/** 任务已用时：从提交时间算到完成（或现在），页面轮询刷新时自动走秒。 */
function elapsedText(job: FlashJob): string {
  const start = Date.parse(job.finished_at || job.updated_at || job.created_at);
  const submitted = Date.parse(job.created_at);
  const from = job.finished_at ? start : Date.now();
  const base = Number.isNaN(submitted) ? from : submitted;
  return durationText(from - base);
}

/** 选中的固件类型说明：只烧这一半、按扇区擦除，不会清掉另一部分。 */
function roleHint(name: string): string {
  const role = firmwareRoleByName(name);
  if (role === "引导程序") return "只烧引导程序（按扇区擦除，保留应用程序）";
  if (role === "应用程序") return "只烧应用程序（按扇区擦除，保留引导程序）";
  if (role === "整片镜像") return "整片镜像：包含引导程序与应用，按扇区擦除后整片烧录";
  return "";
}

onMounted(async () => {
  disposed = false;
  await Promise.all([loadFlasherProfiles(false), loadFirmware()]);
  if (disposed) return;
  void loadMasterData().catch(() => undefined);
  try {
    const [flashers, ports] = await Promise.all([
      api<FlasherInfo[]>("/api/flashers"),
      api<SerialPortInfo[]>("/api/serial-ports").catch(() => [] as SerialPortInfo[]),
    ]);
    if (disposed) return;
    flasherList.value = flashers;
    serialPorts.value = ports;
  } catch (error) {
    if (!disposed) toast((error as Error).message, "error");
  }
  await ensureFlashBenchLoaded();
  if (disposed) return;
  rows.forEach((row, index) => {
    if (!(row.uid in infoOpen)) infoOpen[row.uid] = Boolean(rowValidationError(row, index));
  });
  restoreRecordQuery();
  schedulePortSync();
  poller = new SingleFlightPoller(refreshSnapshot, () => (activeJobs.value.length ? 700 : 5000), {
    onError: handlePollError,
  });
  poller.start();
  await poller.whenIdle();
  if (disposed) return;
  benchReady.value = true;
  void loadRecords();
});

watch(recordQuery, saveRecordQuery, { deep: true });

onUnmounted(() => {
  disposed = true;
  recordQuerySeq += 1;
  paramSessionSeq += 1;
  poller?.stop();
  poller = null;
  if (portTimer !== null) {
    window.clearTimeout(portTimer);
    portTimer = null;
  }
});

function handlePollError(error: unknown): boolean {
  if (disposed) return false;
  const status = error instanceof ApiError ? error.status : undefined;
  if (status === 401 || status === 403) {
    poller?.stop();
    if (status === 403) toastOnce("flash-bench-poll-403", (error as Error).message || "没有烧录台访问权限", "error");
    return false;
  }
  toastOnce("flash-bench-poll", (error as Error).message || "烧录任务刷新失败", "error");
  return true;
}

async function refreshSnapshot(): Promise<void> {
  const [active, past] = await Promise.all([
    api<FlashJob[]>("/api/flash-jobs/active"),
    api<FlashJob[]>("/api/flash-jobs?limit=30"),
  ]);
  if (disposed) return;
  clearToastKey("flash-bench-poll");
  activeJobs.value = active;
  history.value = past;
  const initialIds = flashBench.rowJobIds.slice();
  const boundSet = new Set(initialIds.filter((id): id is number => id != null));
  rememberBoundJobs(active.filter((job) => boundSet.has(job.id)).concat(past.filter((job) => boundSet.has(job.id))));

  const missingIds = missingBoundJobIds(initialIds, active, past).filter((id) => {
    const cached = flashBench.boundJobs[id];
    return !cached || cached.status === "QUEUED" || cached.status === "RUNNING";
  });
  const fetched = new Map<number, FlashJob>();
  const notFound = new Set<number>();
  if (missingIds.length) {
    const results = await Promise.all(missingIds.map(async (id) => {
      try {
        const job = await api<FlashJob>(`/api/flash-jobs/${id}`);
        return { id, job, found: true };
      } catch (error) {
        return { id, job: null, found: false, notFound: error instanceof ApiError && error.status === 404 };
      }
    }));
    results.forEach((item) => {
      if (item.job) fetched.set(item.id, item.job);
      else if (item.notFound) notFound.add(item.id);
    });
    if (fetched.size) rememberBoundJobs([...fetched.values()]);
  }
  if (disposed) return;

  const entries = rows.map((row, index) => ({ uid: row.uid, jobId: flashBench.rowJobIds[index] }));
  let completedChanged = false;
  // 本轮轮询里刚结束的任务：响一声提示音（操作员常不看屏幕）。多个工位同一轮完成只响一声，
  // 且失败优先于成功——错误比成功更需要被听见。只在真正"看着它跑完"时响，与 toast 的守卫一致。
  // （断言成联合类型：TS 不会因为 forEach 回调里的赋值而放宽 let 的字面量收窄）
  let finishedSound = "" as "pass" | "fail" | "";
  entries.forEach((entry) => {
    const jobId = entry.jobId;
    if (jobId == null) return;
    const index = rows.findIndex((row) => row.uid === entry.uid);
    if (index < 0 || flashBench.rowJobIds[index] !== jobId) return;
    const job = active.find((job) => job.id === jobId)
      || fetched.get(jobId)
      || past.find((job) => job.id === jobId)
      || null;
    const row = rows[index];
    if (!job) {
      if (notFound.has(jobId) && !flashBench.boundJobs[jobId]) releaseBoundJobBinding(index);
      return;
    }
    const hadStatus = benchJobStatus.has(job.id);
    const freshSubmitted = benchFreshJobIds.has(job.id);
    const previous = hadStatus ? benchJobStatus.get(job.id) : (freshSubmitted ? "QUEUED" : undefined);
    benchJobStatus.set(job.id, job.status);
    benchFreshJobIds.delete(job.id);
    if (job.status === "OK" && previous !== "OK") {
      completedChanged = true;
      if (hadStatus || freshSubmitted) {
        if (!finishedSound) finishedSound = "pass";
        const clearSn = shouldClearSnOnJobOk(row.sn, job.sn, benchSubmittedSn.get(job.id));
        if (clearSn) row.sn = "";
        toast(
          clearSn
            ? `工位 ${index + 1} 烧录成功（${durationText(job.details?.duration_ms)}）—— SN 已清空，请扫码下一台`
            : `工位 ${index + 1} 烧录成功（${durationText(job.details?.duration_ms)}），工位中预输入的新 SN 已保留`,
          "success",
        );
        if (clearSn) focusSn(index);
      }
    } else if (job.status === "FAIL" && previous !== "FAIL") {
      completedChanged = true;
      if (hadStatus || freshSubmitted) {
        finishedSound = "fail";
        toast(`工位 ${index + 1} 烧录失败：${job.message || "详情见工位卡片"}`, "error");
      }
    } else if (job.status === "CANCELLED" && previous !== "CANCELLED") {
      completedChanged = true;
      if (hadStatus || freshSubmitted) toast(`工位 ${index + 1} 排队任务已取消`, "");
    }
  });
  if (finishedSound === "fail") playFail();
  else if (finishedSound === "pass") playPass();
  if ((previousActive > 0 && active.length === 0) || completedChanged) void loadRecords();
  previousActive = active.length;
}

async function refresh(): Promise<void> {
  if (poller) {
    await poller.trigger();
  } else {
    try {
      await refreshSnapshot();
    } catch (error) {
      handlePollError(error);
    }
  }
}

function addRow() {
  if (!benchReady.value) return;
  if (rows.length >= 64) {
    toast("烧录台最多支持 64 个工位", "error");
    return;
  }
  const row = emptyRow();
  rows.push(row);
  flashBench.rowJobIds.push(null);
  infoOpen[row.uid] = true;
}

function removeRow(index: number) {
  const row = rows[index];
  if (!row || !canRemoveRow(index)) return;
  rows.splice(index, 1);
  flashBench.rowJobIds.splice(index, 1);
  delete infoOpen[row.uid];
  snRefs.splice(index, 1);
  if (paramRowUid.value === row.uid) closeRowParams();
}

/** 校验单行并返回错误消息；通过返回空串。 */
function rowValidationError(row: JobRow, index: number): string {
  if (!row.backend) return `工位 ${index + 1} 没有选择烧录方式`;
  if (row.backend === "external_tool" && !hasFeature("firmware")) return `工位 ${index + 1} 自定义外部命令烧录需要固件管理权限，请换烧录方式`;
  if (flasherList.value.length && !flasherList.value.some((item) => item.name === row.backend)) {
    return `工位 ${index + 1} 的烧录方式 ${row.backend} 当前不可用`;
  }
  const primary = primaryOf(row.backend);
  if (primary.kind === "serialPort" && !row.param) return `工位 ${index + 1} 请选择烧录串口`;
  const requiredField = (BACKEND_FIELDS[row.backend] ?? []).find((field) => field.required && field.key === primary.key);
  if (requiredField && !String(row.param ?? "").trim()) return `工位 ${index + 1} 请填写${primary.label}`;
  if (!row.firmware) return `工位 ${index + 1} 没有选择固件`;
  if (data.firmware.length && !firmwareByIdOrRef(row.firmware)) {
    return `工位 ${index + 1} 选择的固件已不在固件仓，请重新选择`;
  }
  if (row.sn.trim().length > 64) return `工位 ${index + 1} SN 不能超过 64 个字符`;
  if (row.target.trim().length > 64) return `工位 ${index + 1} 槽位不能超过 64 个字符`;
  if (row.product.trim().length > 64) return `工位 ${index + 1} 产品型号不能超过 64 个字符`;
  return "";
}

/** 烧录单个工位：按 uid 定位工位，提交期间其他工位增删也不会把任务绑到错卡片。 */
async function flashRow(index: number) {
  if (!benchReady.value) return;
  const row = rows[index];
  if (!row || isRowSubmitting(index)) return;
  const rowUid = row.uid;
  const problem = rowValidationError(row, index);
  if (problem) {
    infoOpen[row.uid] = true;
    toast(problem, "error");
    return;
  }
  infoOpen[row.uid] = false;
  setRowSubmittingByUid(rowUid, true);
  try {
    const inputSn = row.sn.trim();
    const item = {
      backend: row.backend,
      config: effectiveConfig(row),
      firmware: row.firmware.trim(),
      sn: inputSn,
      target: row.target.trim(),
      product_model: row.product.trim(),
      options: rowOptionsPayload(row),
    };
    const created = await api<FlashJob[]>("/api/flash-jobs", { method: "POST", body: { items: [item] } });
    const job = created[0];
    if (job) {
      const currentIndex = rows.findIndex((entry) => entry.uid === rowUid);
      if (currentIndex >= 0) flashBench.rowJobIds[currentIndex] = job.id;
      benchSubmittedSn.set(job.id, inputSn);
      benchFreshJobIds.add(job.id);
      rememberBoundJob(job);
      toast(`工位 ${index + 1} 已提交（任务 #${job.id}）`, "success");
      void persistFlashBenchNow();
      await refresh();
    }
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    setRowSubmittingByUid(rowUid, false);
  }
}

async function cancel(job: FlashJob) {
  try {
    await api(`/api/flash-jobs/${job.id}/cancel`, { method: "POST" });
    toast(`任务 #${job.id} 已取消`, "success");
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 清空烧录台历史（已结束的任务行）；flash_records 的 SN 追溯保留。 */
async function clearHistory() {
  const ok = await confirmDialog({
    title: "清除烧录历史？",
    message: `将移除 ${history.value.length} 条已结束的任务记录。烧录追溯（flash_records）保留：报告中心按 SN 仍可查每次烧录。`,
    confirmLabel: "清除历史",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ cleared: number; message: string }>("/api/flash-jobs", { method: "DELETE" });
    toast(result.message || `已清除 ${result.cleared} 条历史任务`, "success");
    const retained = retainActiveBindings(flashBench.rowJobIds, flashBench.boundJobs, activeJobs.value);
    flashBench.rowJobIds.splice(0, flashBench.rowJobIds.length, ...retained.rowJobIds);
    retained.removeJobIds.forEach((id) => {
      delete flashBench.boundJobs[id];
      benchFreshJobIds.delete(id);
      benchSubmittedSn.delete(id);
    });
    await persistFlashBenchNow();
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除单条历史任务行（追溯保留）；若该任务正钉在工位卡片上，卡片保留结果直到点「收起」。 */
async function removeHistoryRow(job: FlashJob) {
  const ok = await confirmDialog({
    title: "删除这条历史任务？",
    message: `任务 #${job.id}（${job.firmware_name}）将从烧录台历史移除，烧录追溯保留。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/flash-jobs/${job.id}`, { method: "DELETE" });
    toast(`任务 #${job.id} 已删除`, "success");
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除单条烧录记录（只删终端本地；已同步到主服务端的副本保留）。 */
async function removeRecord(record: FlashRecordItem) {
  const ok = await confirmDialog({
    title: "删除这条烧录记录？",
    message: `记录 #${record.id}（${record.sn}）将从本机删除，已同步到主服务端的副本不会被删除。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/flash-records/${record.id}`, { method: "DELETE" });
    toast(result.message || `记录 #${record.id} 已删除`, "success");
    await loadRecords();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 清空当前筛选条件下的全部烧录记录（含未显示在页内的旧记录；只删终端本地）。 */
async function clearFilteredRecords() {
  const ok = await confirmDialog({
    title: "清空筛选结果？",
    message: `将删除当前筛选条件下的全部 ${recordTotal.value} 条烧录记录（不止页面显示的 ${records.value.length} 条），已同步到主服务端的副本不会被删除。`,
    confirmLabel: "全部删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const query = recordSearchParams();
    const result = await api<{ cleared: number; message: string }>(
      `/api/flash-records${query ? `?${query}` : ""}`,
      { method: "DELETE" },
    );
    toast(result.message || `已删除 ${result.cleared} 条烧录记录`, "success");
    await loadRecords();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function badgeStatus(job: FlashJob): string {
  if (job.status === "OK") return "PASS";
  if (job.status === "FAIL") return "FAIL";
  return job.status;
}

function statusText(status: string): string {
  return { QUEUED: "排队中", RUNNING: "烧录中", OK: "完成", FAIL: "失败", CANCELLED: "已取消" }[status] || status;
}

/** 有可展开的详情：后端附带了工具输出尾部，或消息本身较长。 */
function hasDetail(job: FlashJob): boolean {
  const details = job.details || {};
  return Boolean(details.log_tail || details.output_tail || (job.message || "").length > 60);
}

/** 工具原始输出（flashmagic 是 log_tail，external_tool 是 output_tail）。 */
function toolOutput(job: FlashJob): string {
  const details = job.details || {};
  return String(details.log_tail || details.output_tail || "");
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>烧录台</h2>
        <p>每个工位一张卡片：选连接 → 选固件 → 扫 SN，点「烧录」；进度和结果直接显示在本工位卡片里。</p>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-ghost" type="button" :aria-expanded="guideOpen" @click="guideOpen = !guideOpen">{{ guideOpen ? "收起指引" : "使用指引" }}</button>
        <RouterLink v-if="hasFeature('firmware')" class="btn btn-secondary" to="/firmware?focus=channels">烧录通道配置</RouterLink>
      </div>
    </div>

    <article v-if="guideOpen" class="card guide-card">
      <div class="card-body">
        <ol class="guide-steps">
          <li><strong>连接</strong>：选烧录方式与串口（峰岹选芯片索引、SWD 填目标器件）；波特率等点「参数」调整，可先「测试连接」。</li>
          <li><strong>固件</strong>：先选产品索引，固件下拉只出该产品与通用固件；选引导程序只烧引导程序、选应用只烧应用，按扇区擦除互不清除。</li>
          <li><strong>身份</strong>：扫码枪扫 SN（可留空自动编号），回车或点「烧录」。成功后 SN 自动清空并聚焦，直接扫下一台；失败保留 SN 便于重试。</li>
        </ol>
        <small class="guide-hint">同一串口一次只烧一台（重复提交自动排队），不同串口/探针可并行；每次烧录都写入追溯记录，报告中心按 SN 可查。测试流程要复用同一套参数，到「固件管理 → 烧录通道」维护通道。</small>
      </div>
    </article>

    <div class="section-tabs" role="tablist">
      <button role="tab" type="button" :aria-selected="tab === 'bench'" :class="{ active: tab === 'bench' }" @click="tab = 'bench'">
        烧录工作台<span v-if="busyCount || queuedCount" class="count-badge">执行中 {{ busyCount }} · 排队 {{ queuedCount }}</span>
      </button>
      <button role="tab" type="button" :aria-selected="tab === 'records'" :class="{ active: tab === 'records' }" @click="tab = 'records'">
        烧录记录<span class="count-badge">{{ recordTotal }}</span>
      </button>
    </div>

    <template v-if="tab === 'bench'">
      <div class="bench-toolbar">
        <span class="port-chip"><span class="port-dot" />已检测 {{ serialPorts.length }} 个串口</span>
        <button class="btn btn-small btn-ghost" type="button" @click="refreshSerialPorts">刷新串口</button>
        <span class="spacer" />
        <button class="btn btn-secondary" type="button" :disabled="!benchReady" @click="addRow">＋ 添加工位</button>
      </div>
      <p v-if="!flasherList.length" class="empty-note error">没有可用的烧录后端（检查驱动是否安装）</p>
      <p v-if="flashBench.serverLoadError" class="bench-state-warning" role="status">
        <span>{{ flashBench.serverLoadError }}</span>
        <button class="btn btn-small btn-secondary" type="button" @click="retryFlashBenchSync">重试同步</button>
      </p>
      <p v-if="flashBench.saveError" class="bench-state-warning" role="alert">
        <span>{{ flashBench.saveError }}</span>
        <button class="btn btn-small btn-secondary" type="button" @click="persistFlashBenchNow">立即重试</button>
      </p>

      <p v-if="!flashBench.loaded" class="empty-note">正在恢复烧录台工位…</p>

      <!-- 工位卡片：三步分组 + 卡片内进度/结果 -->
      <div class="stations">
        <article
          v-for="(row, index) in rows"
          :key="row.uid"
          class="station"
          :class="{
            running: boundJob(index)?.status === 'RUNNING',
            ok: boundJob(index)?.status === 'OK',
            fail: boundJob(index)?.status === 'FAIL',
          }"
        >
          <div class="station-head">
            <b>工位 {{ index + 1 }}</b>
            <StatusBadge v-if="boundJob(index)?.status === 'RUNNING'" status="RUNNING" />
            <StatusBadge v-if="boundJob(index)?.status === 'QUEUED'" status="QUEUED" />
            <span class="spacer" />
            <button
              class="link-btn"
              type="button"
              :aria-expanded="isInfoOpen(index)"
              :title="isInfoOpen(index) ? '收起连接与固件配置，突出烧录进度' : '展开连接与固件配置'"
              @click="toggleInfo(index)"
            >{{ isInfoOpen(index) ? "收起烧录信息 ▴" : "烧录信息 ▾" }}</button>
            <button class="link-btn" type="button" :disabled="!benchReady" :aria-label="`工位 ${index + 1} 烧录参数`" @click="openRowParams(index)">参数</button>
            <button class="link-btn muted" type="button" :disabled="!canRemoveRow(index)" :title="removeRowHint(index)" @click="removeRow(index)">移除</button>
          </div>

          <!-- 收起后的一行摘要：连接方式/串口 + 当前固件，展开时看到完整下拉 -->
          <div v-if="!isInfoOpen(index)" class="station-summary">
            <span class="summary-item" :title="rowBackendSummary(row)"><span class="summary-key">连接</span>{{ rowBackendSummary(row) }}</span>
            <span class="summary-item" :title="rowFirmwareSummary(row)"><span class="summary-key">固件</span>{{ rowFirmwareSummary(row) }}</span>
          </div>

          <fieldset class="station-body bench-fieldset" :disabled="!benchReady">
            <div v-show="isInfoOpen(index)" class="station-info">
              <div class="step">
                <span class="step-no">1</span>
                <div class="step-c">
                  <div class="step-l">连接</div>
                  <div class="step-row">
                    <select v-model="row.backend" :aria-label="`工位 ${index + 1} 烧录方式`" @change="onRowBackendChange(row)">
                      <option value="" disabled>选择烧录方式</option>
                      <option v-if="row.backend && !availableBackends.some((item) => item.name === row.backend)" :value="row.backend">
                        {{ backendLabels[row.backend] || row.backend }}（当前不可用）
                      </option>
                      <option v-for="item in availableBackends" :key="item.name" :value="item.name">
                        {{ backendLabels[item.name] || item.name }}{{ item.driver_available ? "" : "（驱动缺失）" }}
                      </option>
                    </select>
                    <select
                      v-if="primaryOf(row.backend).kind === 'serialPort'"
                      v-model="row.param"
                      :aria-label="`工位 ${index + 1} 烧录串口`"
                    >
                      <option value="" disabled>选择串口</option>
                      <option v-if="row.param && !serialPorts.some((port) => port.device === row.param)" :value="row.param">
                        {{ row.param }}（当前未检测到）
                      </option>
                      <option v-for="port in serialPorts" :key="port.device" :value="port.device">
                        {{ port.device }}{{ port.description ? ` · ${port.description}` : "" }}
                      </option>
                    </select>
                    <input
                      v-else-if="primaryOf(row.backend).key"
                      v-model="row.param"
                      :type="primaryOf(row.backend).kind === 'number' ? 'number' : 'text'"
                      :placeholder="primaryOf(row.backend).label"
                      :aria-label="`工位 ${index + 1} ${primaryOf(row.backend).label}`"
                    >
                  </div>
                </div>
              </div>

              <div class="step">
                <span class="step-no">2</span>
                <div class="step-c">
                  <div class="step-l">固件</div>
                  <div class="step-row">
                    <select v-model="row.product" class="step-product" :aria-label="`工位 ${index + 1} 产品`" @change="onRowProductChange(row)">
                      <option value="">全部产品</option>
                      <option v-if="row.product && !productOptions.includes(row.product)" :value="row.product">
                        {{ row.product }}（固件仓已无该产品）
                      </option>
                      <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
                    </select>
                    <select v-model="row.firmware" class="step-firmware" :aria-label="`工位 ${index + 1} 固件`">
                      <option value="" disabled>选择固件</option>
                      <option v-if="row.firmware && !data.firmware.some((item) => item.id === row.firmware || item.name === row.firmware)" :value="row.firmware">
                        {{ row.firmware }}（当前未登记）
                      </option>
                      <optgroup
                        v-for="group in rowFirmwareGroups(row)"
                        :key="group.label"
                        :label="`${group.label}（${group.items.length}）`"
                      >
                        <!-- 选项值 = 条目 ID：提交即钉住这一版，登记新版本/切换当前版本不影响已提交任务 -->
                        <option v-for="item in group.items" :key="item.id" :value="item.id">{{ firmwareOptionLabel(item, !row.product) }}</option>
                      </optgroup>
                    </select>
                  </div>
                  <div v-if="row.firmware && roleHint(row.firmware)" class="role-hint">{{ roleHint(row.firmware) }}</div>
                </div>
              </div>
            </div>

            <div class="step">
              <span class="step-no">3</span>
              <div class="step-c">
                <div class="step-l">产品身份（扫码枪扫入，可留空自动编号）</div>
                <div class="step-row">
                  <input
                    :ref="(el) => { snRefs[index] = el as HTMLInputElement | null; }"
                    v-model="row.sn"
                    class="step-sn"
                    placeholder="扫描或输入 SN"
                    :aria-label="`工位 ${index + 1} SN`"
                    @keyup.enter="onSnEnter(index)"
                  >
                  <!-- 槽位旁直接显示所选固件所属部件（运控/主控/主轴电机…），没选固件或通用也会明确标出 -->
                  <div class="slot-field">
                    <span
                      class="slot-component"
                      :class="{ empty: !rowComponent(row) }"
                      :title="row.firmware ? `所选固件的部件：${rowComponentLabel(row)}` : '选择固件后这里显示固件所属部件'"
                    ><i>部件</i>{{ rowComponentLabel(row) }}</span>
                    <input v-model="row.target" class="step-target" placeholder="槽位（可选）" :aria-label="`工位 ${index + 1} 槽位`">
                  </div>
                </div>
              </div>
            </div>
          </fieldset>

          <div class="station-foot">
            <span class="scan-hint">{{ boundJob(index)?.status === "OK" ? "✓ 扫下一台的 SN 即可连续作业" : "SN 回车 = 直接烧录" }}</span>
            <span class="spacer" />
            <button
              class="btn btn-primary btn-flash"
              type="button"
              title="只烧录这个工位；其他工位互不影响（同串口一次只烧一台，不同串口可并行）"
              :aria-label="`工位 ${index + 1} 开始烧录`"
              :disabled="!benchReady || isRowSubmitting(index) || !flasherList.length || !data.firmware.length || boundJob(index)?.status === 'RUNNING' || boundJob(index)?.status === 'QUEUED'"
              @click="flashRow(index)"
            >
              {{ isRowSubmitting(index) ? "提交中…" : boundJob(index)?.status === "RUNNING" ? "烧录中…" : boundJob(index)?.status === "QUEUED" ? "排队中…" : boundJob(index)?.status === "FAIL" ? "重新烧录" : "烧 录" }}
            </button>
          </div>

          <!-- 每个通道底部常驻烧录进度：空闲也显示条与状态；详细任务信息折叠在「烧录信息」里 -->
          <div
            class="station-progress"
            :class="{
              'state-idle': !boundJob(index),
              'state-queued': boundJob(index)?.status === 'QUEUED',
              'state-running': boundJob(index)?.status === 'RUNNING',
              'state-ok': boundJob(index)?.status === 'OK',
              'state-fail': boundJob(index)?.status === 'FAIL',
              'state-cancelled': boundJob(index)?.status === 'CANCELLED',
              'progress-stalled': isStalled(index),
            }"
          >
            <div class="progress-head">
              <span class="progress-state">{{ jobStateText(index) }}</span>
              <strong class="progress-pct">{{ jobProgress(index) }}%</strong>
              <span v-if="boundJob(index)?.status === 'RUNNING'" class="progress-elapsed">已 {{ elapsedText(boundJob(index)!) }}</span>
              <span class="spacer" />
              <button v-if="boundJob(index)?.status === 'QUEUED'" class="btn btn-small btn-secondary" @click="cancel(boundJob(index)!)">取消排队</button>
              <button v-if="boundJob(index)?.status === 'OK' || boundJob(index)?.status === 'FAIL' || boundJob(index)?.status === 'CANCELLED'" class="btn btn-small btn-secondary" @click="detailJob = boundJob(index)">详情</button>
              <button v-if="boundJob(index)?.status === 'OK' || boundJob(index)?.status === 'FAIL' || boundJob(index)?.status === 'CANCELLED'" class="btn btn-small btn-ghost" @click="dismissResult(index)">收起</button>
            </div>
            <div class="progress-track station-progress-track" role="progressbar" :aria-valuenow="jobProgress(index)" aria-valuemin="0" aria-valuemax="100">
              <div class="progress-fill" :style="{ width: `${jobProgress(index)}%` }" />
            </div>
            <div class="progress-message">{{ progressMessage(index) }}</div>
            <div v-if="isStalled(index)" class="job-stale">
              <template v-if="staleExpected(boundJob(index)!) > 5">{{ staleSeconds(boundJob(index)!) }} 秒没有新进度：{{ boundJob(index)?.message }} —— 已超出该阶段预期时长，超过卡死阈值会自动判失败</template>
              <template v-else>{{ staleSeconds(boundJob(index)!) }} 秒没有新进度：设备可能没响应，烧录器仍在等待（超过卡死阈值会自动判失败）</template>
            </div>
            <details v-if="boundJob(index)" class="progress-detail">
              <summary>烧录信息</summary>
              <div class="progress-detail-body">
                <span>通道 / 方式：{{ boundJob(index)?.profile }}（{{ boundJob(index)?.backend }}）</span>
                <span>
                  固件：{{ boundJob(index)?.firmware_name }} v{{ boundJob(index)?.firmware_version || "?" }}
                  <template v-if="boundJob(index)?.sn || boundJob(index)?.target"> · SN {{ boundJob(index)?.sn || "—" }}<template v-if="boundJob(index)?.target"> / 槽位 {{ boundJob(index)?.target }}</template></template>
                </span>
                <span v-if="boundJob(index)?.status === 'OK' || boundJob(index)?.status === 'FAIL'">耗时：{{ durationText(boundJob(index)?.details?.duration_ms) }}</span>
                <span v-if="verifyText(boundJob(index)!)">回读校验：{{ verifyText(boundJob(index)!) }}</span>
              </div>
            </details>
          </div>
        </article>
      </div>

      <!-- 未绑定到工位的进行中任务（如刷新页面后仍在跑的任务） -->
      <article v-if="unboundActive.length" class="card unbound-card">
        <div class="card-header">
          <div><span class="eyebrow">ACTIVE</span><h2>其他进行中任务</h2></div>
          <span class="count-badge">{{ unboundActive.length }}</span>
        </div>
        <div class="card-body active-grid">
          <div v-for="job in unboundActive" :key="job.id" class="job-card" :class="{ 'job-running': job.status === 'RUNNING' }">
            <div class="job-head">
              <span class="sn-primary">#{{ job.id }} {{ job.profile }}</span>
              <StatusBadge :status="badgeStatus(job)" />
            </div>
            <div class="job-meta">{{ job.firmware_name }} v{{ job.firmware_version || "?" }}</div>
            <div v-if="job.sn || job.target" class="job-meta">{{ [job.sn, job.target].filter(Boolean).join(" · ") }}</div>
            <div class="progress-track" role="progressbar" :aria-valuenow="job.progress" aria-valuemin="0" aria-valuemax="100" :class="{ 'progress-stalled': staleSeconds(job) >= staleExpected(job) }">
              <div class="progress-fill" :style="{ width: `${job.progress}%` }" />
            </div>
            <div class="job-timer">
              <span>{{ statusText(job.status) }}</span>
              <span>已 {{ elapsedText(job) }}</span>
            </div>
            <div class="job-message" :title="job.message">{{ job.status === "QUEUED" ? "排队等待空闲通道…" : `${job.progress}% · ${job.message || "…"}` }}</div>
            <button v-if="job.status === 'QUEUED'" class="btn btn-small btn-ghost" @click="cancel(job)">取消</button>
          </div>
        </div>
      </article>

      <!-- 最近任务：本工位提交的任务速览；完整追溯在「烧录记录」页签 -->
      <article class="card recent-card">
        <div class="card-header">
          <div><span class="eyebrow">RECENT</span><h2>最近任务</h2></div>
          <div class="recent-actions">
            <button class="btn btn-small btn-ghost" :disabled="!history.length" title="移除全部已结束的任务行（烧录追溯保留）" @click="clearHistory">清除历史</button>
            <button class="btn btn-small btn-secondary" type="button" @click="tab = 'records'">查看全部记录 →</button>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>时间</th><th>SN</th><th>固件</th><th>结果</th><th>耗时</th><th></th></tr></thead>
            <tbody>
              <tr v-for="job in history.slice(0, 8)" :key="job.id">
                <td>{{ formatTime(job.finished_at || job.updated_at) }}</td>
                <td><span class="mono">{{ job.sn || "—" }}</span></td>
                <td>
                  <span class="sn-primary">{{ job.firmware_name }}</span>
                  <span class="sn-secondary">v{{ job.firmware_version || "?" }} · {{ job.profile }}</span>
                </td>
                <td><StatusBadge :status="badgeStatus(job)" /></td>
                <td>{{ job.details?.duration_ms != null ? durationText(job.details.duration_ms) : "—" }}</td>
                <td>
                  <button v-if="hasDetail(job)" class="btn btn-small btn-ghost" @click="detailJob = job">详情</button>
                  <button class="btn btn-small btn-ghost history-delete" title="从历史移除（追溯保留）" @click="removeHistoryRow(job)">删除</button>
                </td>
              </tr>
              <tr v-if="!history.length"><td colspan="6" class="empty-row">还没有完成的烧录任务</td></tr>
            </tbody>
          </table>
        </div>
      </article>
    </template>

    <!-- 烧录记录（flash_records）：按 SN 追溯、导出 CSV、下载工具日志、打印 -->
    <article v-if="tab === 'records'" class="card records-card">
      <div class="card-header">
        <div><span class="eyebrow">TRACEABILITY</span><h2>烧录记录</h2></div>
        <div class="records-actions">
          <button class="btn btn-small btn-secondary" type="button" @click="exportRecords">导出 CSV</button>
          <button class="btn btn-small btn-ghost" type="button" :disabled="!records.length" @click="printRecords">打印</button>
          <button
            class="btn btn-small btn-ghost"
            type="button"
            title="删除当前筛选条件下的全部记录（含未显示在页内的旧记录）"
            :disabled="!recordTotal || recordsLoading"
            @click="clearFilteredRecords"
          >清空筛选结果</button>
        </div>
      </div>
      <div class="card-body records-filters">
        <input v-model="recordQuery.sn" class="input" placeholder="SN（含自动编号 AUTO-000001）" @keyup.enter="loadRecords">
        <select v-model="recordQuery.product" class="input" aria-label="按产品筛选烧录记录" @change="loadRecords">
          <option value="">全部产品</option>
          <option v-for="model in productOptions" :key="model" :value="model">{{ productLabel(model) }}</option>
          <option value="__general__">通用（未指定产品）</option>
        </select>
        <input v-model="recordQuery.date_from" class="input" type="date" aria-label="开始日期">
        <input v-model="recordQuery.date_to" class="input" type="date" aria-label="结束日期">
        <select v-model="recordQuery.ok" class="input">
          <option value="">全部结果</option>
          <option value="1">成功</option>
          <option value="0">失败</option>
        </select>
        <button class="btn btn-small btn-primary" type="button" :disabled="recordsLoading" @click="loadRecords">
          {{ recordsLoading ? "查询中…" : "查询" }}
        </button>
        <span class="sn-secondary">共 {{ recordTotal }} 条</span>
        <span v-if="recordError" class="error">{{ recordError }}</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>时间</th><th>SN</th><th>产品</th><th>固件</th><th>后端</th><th>结果</th><th>耗时</th><th>消息</th><th>日志</th></tr></thead>
          <tbody>
            <tr v-for="record in records" :key="record.id">
              <td>{{ formatTime(record.finished_at) }}</td>
              <td><span class="sn-primary">{{ record.sn }}</span></td>
              <td>{{ record.product_model || "通用" }}</td>
              <td>
                <span class="sn-primary">{{ record.firmware_name }}</span>
                <span class="sn-secondary">v{{ record.firmware_version || "?" }}</span>
              </td>
              <td>{{ record.backend }}</td>
              <td><StatusBadge :status="record.ok ? 'PASS' : 'FAIL'" /></td>
              <td>{{ durationText(record.duration_ms) }}</td>
              <td class="result-cell">
                <span class="result-text" :title="record.message">{{ record.message }}</span>
              </td>
              <td>
                <button v-if="record.has_log" type="button" class="btn btn-small btn-ghost" @click="downloadRecordLog(record)">下载日志</button>
                <span v-else class="sn-secondary">—</span>
                <button
                  class="btn btn-small btn-ghost history-delete"
                  type="button"
                  title="删除这条记录（已同步到主服务端的副本保留）"
                  @click="removeRecord(record)"
                >删除</button>
              </td>
            </tr>
            <tr v-if="!records.length"><td colspan="9" class="empty-row">没有符合条件的烧录记录</td></tr>
          </tbody>
        </table>
      </div>
      <div class="card-body history-note">
        <small>烧录记录与流程烧录共用追溯（flash_records）：报告中心按 SN 可查每次烧录的固件版本与校验和。</small>
      </div>
    </article>

    <!-- 工位烧录参数：波特率/器件名/工具路径/校验开关等，随任务下发 -->
    <AppModal
      :open="paramRowUid !== null"
      :title="paramRow ? `工位 ${paramRowNumber} · ${backendLabels[paramRow.backend] || paramRow.backend}` : ''"
      eyebrow="STATION PARAMETERS"
      width="720px"
      @close="closeRowParams"
    >
      <template v-if="paramRow">
        <p class="param-hint">
          这些参数只作用于本工位，提交时随烧录任务一起下发；串口也在这里（本工位）选择，烧录通道配置不再绑定串口。
          测试流程里要复用同一套参数，请到「固件管理」页维护通道，并在流程的烧录动作里指定串口。
        </p>
        <FlashBackendFields
          :fields="paramFields"
          :form="paramForm"
          :serial-ports="serialPorts"
          :show-advanced="paramShowAdvanced"
          id-prefix="row-param"
          @refresh-ports="refreshSerialPorts"
        />
        <button
          v-if="paramHasAdvanced"
          class="btn btn-small btn-ghost advanced-toggle"
          type="button"
          @click="paramShowAdvanced = !paramShowAdvanced"
        >{{ paramShowAdvanced ? "收起高级参数" : "显示高级参数（工具路径 / 超时）" }}</button>
        <div class="row-options">
          <h4 class="row-options-title">任务烧录选项（本工位）</h4>
          <div class="row-options-grid">
            <label class="row-option-check"><input v-model="paramOptions.erase" type="checkbox">烧录前擦除</label>
            <label class="row-option-check"><input v-model="paramOptions.verify" type="checkbox">烧录后校验</label>
            <label class="row-option-check"><input v-model="paramOptions.reset" type="checkbox">烧录后复位</label>
            <label class="row-option-timeout">总超时 ms<input v-model="paramOptions.timeout_ms" type="number" min="1" placeholder="留空 = 按固件大小自动估算"></label>
          </div>
          <p class="param-hint">管这一单任务的擦除 / 回读校验 / 复位与总超时，和上面连接参数里的器件级校验开关相互独立；不勾校验可提速，但失败件风险自负。</p>
        </div>
        <p v-if="paramResult.text" class="param-result" :class="paramResult.kind">{{ paramResult.text }}</p>
      </template>
      <template #footer>
        <button class="btn btn-secondary" type="button" :disabled="paramTesting" @click="testRowParams">
          {{ paramTesting ? "检查中…" : "测试连接" }}
        </button>
        <button class="btn btn-ghost" type="button" @click="closeRowParams">取消</button>
        <button class="btn btn-primary" type="button" @click="saveRowParams">保存参数</button>
      </template>
    </AppModal>

    <!-- 任务详情：完整消息 + 厂商工具输出尾部（历史表格里只显示一行摘要） -->
    <AppModal
      :open="!!detailJob"
      :title="detailJob ? `任务 #${detailJob.id} · ${detailJob.profile}` : ''"
      eyebrow="FLASH JOB"
      width="720px"
      @close="detailJob = null"
    >
      <template v-if="detailJob">
        <div class="detail-grid">
          <div><span class="detail-label">状态</span><StatusBadge :status="badgeStatus(detailJob)" /></div>
          <div><span class="detail-label">固件</span>{{ detailJob.firmware_name }} <span class="sn-secondary">v{{ detailJob.firmware_version || "?" }}</span></div>
          <div><span class="detail-label">通道 / 方式</span>{{ detailJob.profile }}（{{ detailJob.backend }}）</div>
          <div><span class="detail-label">SN</span>{{ detailJob.sn || "—" }}<template v-if="detailJob.target"> · {{ detailJob.target }}</template></div>
          <div><span class="detail-label">完成时间</span>{{ formatTime(detailJob.finished_at || detailJob.updated_at) }}</div>
          <div v-if="detailJob.details?.duration_ms != null"><span class="detail-label">耗时</span>{{ durationText(detailJob.details.duration_ms) }}</div>
          <div v-if="verifyText(detailJob)"><span class="detail-label">回读校验</span>{{ verifyText(detailJob) }}</div>
          <div v-if="detailJob.details?.log_file"><span class="detail-label">运行日志</span>{{ detailJob.details.log_file }}<template v-if="detailJob.details?.tool_log_file"> · 工具日志 {{ detailJob.details.tool_log_file }}</template></div>
        </div>
        <h4 class="detail-heading">结果</h4>
        <p class="detail-message">{{ detailJob.message || statusText(detailJob.status) }}</p>
        <template v-if="toolOutput(detailJob)">
          <h4 class="detail-heading">工具输出（尾部）</h4>
          <pre class="log-tail">{{ toolOutput(detailJob) }}</pre>
        </template>
      </template>
    </AppModal>

    <!-- 打印视图：只打印当前筛选出的记录 -->
    <AppModal :open="printOpen" title="烧录记录" eyebrow="FLASH RECORDS" width="900px" printable @close="printOpen = false">
      <p class="print-meta">
        SN：{{ recordQuery.sn || "全部" }} · 结果：{{ recordQuery.ok === "1" ? "成功" : recordQuery.ok === "0" ? "失败" : "全部" }}
        <template v-if="recordQuery.date_from || recordQuery.date_to"> · 日期：{{ recordQuery.date_from || "…" }} ~ {{ recordQuery.date_to || "…" }}</template>
        · 共 {{ records.length }} 条
      </p>
      <table class="data-table">
        <thead><tr><th>时间</th><th>SN</th><th>产品</th><th>固件</th><th>版本</th><th>后端</th><th>结果</th><th>耗时</th><th>消息</th></tr></thead>
        <tbody>
          <tr v-for="record in records" :key="record.id">
            <td>{{ formatTime(record.finished_at) }}</td>
            <td>{{ record.sn }}</td>
            <td>{{ record.product_model || "通用" }}</td>
            <td>{{ record.firmware_name }}</td>
            <td>{{ record.firmware_version }}</td>
            <td>{{ record.backend }}</td>
            <td>{{ record.ok ? "成功" : "失败" }}</td>
            <td>{{ durationText(record.duration_ms) }}</td>
            <td>{{ record.message }}</td>
          </tr>
        </tbody>
      </table>
    </AppModal>
  </div>
</template>

<style scoped>
.spacer { flex: 1; }
.error { color: var(--fail); }

/* ---------- 使用指引 ---------- */
.guide-card { margin-bottom: 16px; }
.guide-steps { margin: 0; padding-left: 20px; display: grid; gap: 6px; font-size: 13px; color: var(--text-2); }
.guide-steps strong { color: var(--text); }
.guide-hint { display: block; margin-top: 10px; color: var(--text-3); font-size: 12px; line-height: 1.6; }

/* ---------- 工作台工具条 ---------- */
.bench-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }
.port-chip {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 5px 12px; border: 1px solid var(--border); border-radius: 999px;
  background: var(--surface); color: var(--text-2); font-size: 12.5px;
}
.port-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--pass); }
.empty-note { margin: 0 0 12px; font-size: 13px; }

/* ---------- 工位卡片 ---------- */
.stations { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(430px, 100%), 1fr)); gap: 14px; margin-bottom: 16px; }
@media (max-width: 520px) { .stations { grid-template-columns: 1fr; } }
.station {
  display: flex; flex-direction: column;
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  overflow: hidden; transition: border-color .2s;
}
.station.running { border-color: rgba(88, 181, 232, .55); }
.station.ok { border-color: rgba(63, 210, 127, .55); }
.station.fail { border-color: rgba(244, 100, 106, .6); }
.station-head {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px;
  padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface-2);
}
.station-head b { font-size: 14px; }
.link-btn {
  border: none; background: none; padding: 2px 4px; cursor: pointer;
  color: var(--link); font-size: 12.5px; border-radius: 4px;
}
.link-btn:hover { text-decoration: underline; }
.link-btn.muted { color: var(--text-3); }
.link-btn:disabled { opacity: .4; cursor: not-allowed; text-decoration: none; }

/* 收起后的烧录信息摘要：一行看全连接与固件，展开才显示完整配置 */
.station-summary {
  display: flex; flex-wrap: wrap; gap: 6px 8px;
  padding: 8px 14px; border-bottom: 1px dashed var(--border);
  background: var(--surface-2);
}
.summary-item {
  position: relative;
  display: inline-block; max-width: 100%; min-width: 0;
  padding: 4px 9px 4px 23px; border: 1px solid var(--border); border-radius: 7px;
  background: var(--surface); color: var(--text-2); font-size: 12px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; vertical-align: middle;
  transition: color .18s, border-color .18s, background .18s, box-shadow .18s;
}
.summary-item::before { content: ""; position: absolute; left: 9px; top: 50%; width: 6px; height: 6px; margin-top: -3px; border-radius: 50%; background: var(--text-4); }
.summary-key { margin-right: 6px; color: var(--text-3); font-size: 10.5px; font-weight: 600; }
.station.running .summary-item {
  border-color: color-mix(in srgb, var(--running) 72%, transparent);
  background: color-mix(in srgb, var(--running) 14%, var(--surface));
  color: #d9f5ff;
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--running) 16%, transparent), 0 0 18px color-mix(in srgb, var(--running) 15%, transparent);
  animation: station-config-pulse 1.6s ease-in-out infinite;
}
.station.running .summary-item::before { background: var(--running); box-shadow: 0 0 8px var(--running); }
.station.running .summary-key { color: var(--running); }
.station.running .station-info .step { padding: 10px; border: 1px solid color-mix(in srgb, var(--running) 55%, transparent); border-radius: 9px; background: var(--running-soft); box-shadow: 0 0 16px color-mix(in srgb, var(--running) 10%, transparent); }
.station.ok .summary-item { border-color: color-mix(in srgb, var(--pass) 55%, transparent); background: var(--pass-soft); color: var(--pass); }
.station.ok .summary-item::before { background: var(--pass); }
.station.fail .summary-item { border-color: color-mix(in srgb, var(--fail) 55%, transparent); background: var(--fail-soft); color: var(--fail); }
.station.fail .summary-item::before { background: var(--fail); }
@keyframes station-config-pulse { 50% { border-color: var(--running); box-shadow: 0 0 0 2px color-mix(in srgb, var(--running) 15%, transparent), 0 0 24px color-mix(in srgb, var(--running) 24%, transparent); } }

.station-body { padding: 12px 14px; display: grid; gap: 12px; }
.bench-fieldset { margin: 0; border: 0; min-width: 0; }
.bench-state-warning {
  display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px;
  margin: 0 0 12px; padding: 9px 12px; border: 1px solid var(--warning); border-radius: 8px;
  background: color-mix(in srgb, var(--warning) 10%, var(--surface)); color: var(--text-2); font-size: 12.5px;
}
.station-info { display: grid; gap: 12px; }
.step { display: flex; gap: 10px; }
.step-no {
  flex: none; width: 20px; height: 20px; margin-top: 1px;
  display: inline-flex; align-items: center; justify-content: center;
  border-radius: 50%; background: var(--surface-3); color: var(--text-2);
  font-size: 11.5px; font-weight: 600;
}
.step-c { flex: 1; min-width: 0; }
.step-l { color: var(--text-3); font-size: 11.5px; margin-bottom: 5px; letter-spacing: .04em; }
.step-row { display: flex; flex-wrap: wrap; gap: 8px; }
.step-row select, .step-row input {
  flex: 1 1 140px; min-width: 0; height: 34px; padding: 0 10px;
  background: var(--input-bg); color: var(--text);
  border: 1px solid var(--border-strong); border-radius: 7px; font-size: 13px;
}
.step-row select:focus, .step-row input:focus { outline: none; border-color: var(--primary-border); }
.step-product { max-width: 150px; }
.step-firmware { min-width: 0; }
.step-sn { flex: 1 1 160px; font-family: var(--font-mono); font-size: 15px !important; height: 40px !important; letter-spacing: .5px; }
.step-sn::placeholder { font-family: inherit; letter-spacing: 0; color: var(--text-3); }
.step-target { max-width: 110px; flex: none !important; width: 110px; }
/* 槽位字段：固件所属部件名称 + 槽位输入并排，直观区分这一路烧的是哪个部件 */
.slot-field { display: flex; align-items: center; gap: 6px; flex: none; max-width: 100%; }
.slot-component {
  display: inline-block; max-width: 180px; height: 34px; line-height: 32px; padding: 0 9px;
  border: 1px solid var(--primary-border); border-radius: 7px;
  background: var(--primary-soft); color: var(--primary-strong);
  font-size: 12px; font-weight: 600; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; vertical-align: middle;
}
.slot-component i { margin-right: 5px; color: var(--text-3); font-size: 10px; font-style: normal; font-weight: 400; }
.slot-component.empty { border-style: dashed; border-color: var(--border); background: var(--surface-2); color: var(--text-3); font-weight: 400; }
.role-hint { margin-top: 5px; color: var(--text-3); font-size: 11.5px; }

.station-foot {
  display: flex; align-items: center; flex-wrap: wrap; gap: 10px;
  padding: 10px 14px; border-top: 1px solid var(--border);
}
.scan-hint { color: var(--text-3); font-size: 12px; }
.btn-flash { height: 40px; padding: 0 26px; font-size: 15px; font-weight: 600; letter-spacing: 2px; }

/* ---------- 每个通道底部常驻进度：空闲 / 排队 / 烧录中 / 结果 ---------- */
.station-progress {
  display: grid; gap: 7px;
  padding: 11px 14px 12px;
  border-top: 1px solid var(--border);
  background: var(--surface-2);
}
.progress-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
.progress-state { color: var(--text-2); font-size: 12.5px; font-weight: 700; }
.progress-pct { color: var(--text); font-family: var(--mono); font-size: 20px; font-weight: 700; line-height: 1.1; }
.progress-elapsed { color: var(--text-3); font-size: 11.5px; }
.station-progress .station-progress-track { height: 12px; border-radius: 6px; }
.station-progress .station-progress-track .progress-fill { border-radius: 6px; }
.progress-message { color: var(--text-2); font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
.progress-detail { border-top: 1px dashed var(--border); padding-top: 6px; }
.progress-detail > summary { cursor: pointer; color: var(--text-3); font-size: 11.5px; }
.progress-detail-body { display: grid; gap: 3px; margin-top: 5px; color: var(--text-3); font-size: 11.5px; line-height: 1.55; overflow-wrap: anywhere; }
.station-progress.state-idle .progress-state { color: var(--text-3); font-weight: 600; }
.station-progress.state-idle .progress-pct { color: var(--text-3); }
.station-progress.state-idle .progress-fill { background: var(--border-strong); }
.station-progress.state-queued .progress-state { color: var(--warning); }
.station-progress.state-queued .progress-fill { background: var(--warning); }
.station-progress.state-running .progress-state { color: var(--running); }
.station-progress.state-running .progress-pct { color: var(--running); }
.station-progress.state-ok .progress-state,
.station-progress.state-ok .progress-pct { color: var(--pass); }
.station-progress.state-ok .progress-fill { background: var(--pass); }
.station-progress.state-fail .progress-state,
.station-progress.state-fail .progress-pct { color: var(--fail); }
.station-progress.state-fail .progress-fill { background: var(--fail); }
.station-progress.state-cancelled .progress-state, .station-progress.state-cancelled .progress-pct { color: var(--warning); }
.station-progress.progress-stalled .progress-state,
.station-progress.progress-stalled .progress-pct { color: var(--warning); }
.station-progress.progress-stalled .progress-fill { background: var(--warning); animation: flash-pulse 1.2s ease-in-out infinite; }
.job-stale { color: var(--warning); font-size: 12px; line-height: 1.5; }

.progress-track { height: 5px; background: var(--surface-3); border-radius: 3px; overflow: hidden; }
.progress-fill { height: 100%; background: var(--running); border-radius: 3px; transition: width .5s ease; }
.progress-stalled .progress-fill,
.progress-track.progress-stalled .progress-fill { background: var(--warning); animation: flash-pulse 1.2s ease-in-out infinite; }
@keyframes flash-pulse { 50% { opacity: .45; } }

/* ---------- 未绑定工位的进行中任务 ---------- */
.unbound-card { margin-bottom: 16px; }
.active-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(260px, 100%), 1fr)); gap: 12px; }
.job-card {
  border: 1px solid var(--border); border-radius: 10px; padding: 12px;
  background: var(--surface-2); display: grid; gap: 7px;
}
.job-card.job-running { border-color: rgba(88, 181, 232, .45); }
.job-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.job-meta { color: var(--text-2); font-size: 12.5px; }
.job-timer { display: flex; justify-content: space-between; color: var(--text-3); font-size: 12px; }
.job-message {
  color: var(--text-2); font-size: 12px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}

/* ---------- 最近任务 / 烧录记录 ---------- */
.recent-card, .records-card { margin-bottom: 16px; }
.recent-actions, .records-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.records-filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.records-filters .input { width: auto; min-width: 130px; max-width: 100%; }
.result-cell { max-width: 260px; }
.result-text { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: 12.5px; }
.history-note { padding-top: 10px; color: var(--text-3); }
.history-delete { color: var(--text-3); }
.history-delete:hover { color: var(--fail); }

/* ---------- 参数弹窗 ---------- */
.param-hint { color: var(--text-3); font-size: 12.5px; line-height: 1.6; margin-bottom: 14px; }
.advanced-toggle { margin-top: 10px; }
.row-options { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
.row-options-title { margin: 0 0 8px; font-size: 12.5px; font-weight: 700; color: var(--text-2); }
.row-options-grid { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 18px; margin-bottom: 8px; }
.row-option-check { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); font-size: 12.5px; cursor: pointer; white-space: nowrap; }
.row-option-check input { width: 14px; height: 14px; margin: 0; accent-color: var(--primary); }
.row-option-timeout { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); font-size: 12.5px; white-space: nowrap; }
.row-option-timeout input { width: 150px; padding: 4px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 12.5px; }
.row-option-timeout input:focus { border-color: var(--primary); outline: none; }
.param-result { margin-top: 12px; font-size: 13px; }
.param-result.success { color: var(--pass); }
.param-result.error { color: var(--fail); }

/* ---------- 详情弹窗 ---------- */
.detail-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; font-size: 13px; }
.detail-grid > * { min-width: 0; overflow-wrap: anywhere; }
@media (max-width: 600px) {
  .detail-grid { grid-template-columns: 1fr; }
  .summary-item { white-space: normal; overflow-wrap: anywhere; text-overflow: clip; }
  .step-product { max-width: none; }
  .slot-field { flex: 1 1 100%; }
  .slot-component { max-width: 100%; flex: 0 1 auto; min-width: 0; }
  .slot-field .step-target { max-width: none; width: auto; flex: 1 1 120px !important; }
}
.detail-label { display: block; color: var(--text-3); font-size: 11.5px; margin-bottom: 2px; }
.detail-heading { margin: 16px 0 6px; font-size: 13px; color: var(--text-2); }
.detail-message { font-size: 13px; line-height: 1.6; white-space: pre-wrap; word-break: break-all; }
.log-tail {
  margin: 0; padding: 10px 12px; max-height: 260px; overflow: auto;
  background: var(--input-bg); border: 1px solid var(--border); border-radius: 8px;
  font-family: var(--font-mono); font-size: 12px; line-height: 1.55;
  white-space: pre-wrap; word-break: break-all; color: var(--text-2);
}

/* ---------- 打印 ---------- */
.print-meta { color: var(--text-2); font-size: 12.5px; margin-bottom: 12px; }
</style>