<script setup lang="ts">
/**
 * 烧录台：多工位并行手动烧录。
 * 一次提交多行（烧录通道 + 固件 + 可选 SN），每行一个任务独立执行；进行中的任务
 * 以卡片展示实时进度（后端逐块上报，页面 700ms 轮询），只能取消还在排队的任务。
 * 烧录完成的任务与流程烧录共用 flash_records 追溯，报告中心按 SN 可查。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatTime } from "../lib/format";
import type { FirmwareItem, FlashJob, FlashRecordItem, FlasherInfo, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles, loadFirmware, loadMasterData } from "../stores/data";
import { productLabel, unifiedProductOptions } from "../lib/products";
import { hasFeature } from "../stores/session";
import { toast } from "../stores/toast";
import { confirmDialog } from "../stores/confirm";
import StatusBadge from "../components/StatusBadge.vue";
import AppModal from "../components/AppModal.vue";
import FlashBackendFields from "../components/FlashBackendFields.vue";
import { BACKEND_FIELDS, PRIMARY_FIELDS, backendDefaults, backendLabels } from "../lib/flashBackends";
import type { BackendField } from "../lib/flashBackends";

interface JobRow {
  /** 烧录方式（后端名，如 flashmagic / esptool / forge_writer） */
  backend: string;
  /** 主连接参数：串口类为 COMx，pyocd 为目标器件，峰岹为芯片索引，jlink 为器件名 */
  param: string;
  /** 产品型号索引："" = 全部产品；选中后固件下拉只显示该产品（含通用固件） */
  product: string;
  firmware: string;
  sn: string;
  target: string;
  /** 本行显式设置的连接参数（波特率、器件名、工具路径、校验开关等），提交时写入同名通道 */
  config: Record<string, any>;
}

const rows = reactive<JobRow[]>([emptyRow()]);
/** 正在提交的行下标（各行互不影响：一行在提交，其他行照样能点烧录）。 */
const submittingRows = ref<number[]>([]);

function isRowSubmitting(index: number): boolean {
  return submittingRows.value.includes(index);
}

function setRowSubmitting(index: number, value: boolean): void {
  const rest = submittingRows.value.filter((item) => item !== index);
  submittingRows.value = value ? [...rest, index] : rest;
}

/** 记住上次提交的行内容（通道/固件/SN/槽位），下次打开自动回填；与工位记忆同一套 localStorage 模式。 */
const ROWS_MEMORY_KEY = "pilot.flash.rows";

function saveRowsMemory() {
  try {
    window.localStorage.setItem(ROWS_MEMORY_KEY, JSON.stringify(rows));
  } catch {
    /* 存不进去就算了 */
  }
}

/** 由记忆/旧通道还原一行：config 里只放“这行显式设置过”的参数，
 * 没设置过的项在提交时由 backendDefaults / 同名通道里的旧值补齐。 */
function rowFromMemory(memory: any): JobRow {
  const backend = memory?.backend && BACKEND_FIELDS[memory.backend] ? String(memory.backend) : "flashmagic";
  const config = { ...(memory?.config || {}) };
  const primary = PRIMARY_FIELDS[backend];
  let param = String(memory?.param ?? "");
  if (primary?.key) {
    if (!param) {
      const value = config[primary.key] ?? backendDefaults(backend)[primary.key];
      param = value == null ? "" : String(value);
    }
    // 主参数由行里的选择负责，不重复存进 config
    if (primary.key in config) delete config[primary.key];
  }
  return {
    backend,
    param,
    // 记忆里的产品可能已从固件仓消失：onMounted 同步时清不到的选择由下拉兜底显示
    product: String(memory?.product ?? ""),
    firmware: String(memory?.firmware ?? ""),
    sn: String(memory?.sn ?? ""),
    target: String(memory?.target ?? ""),
    config,
  };
}

function restoreRowsMemory(): JobRow[] | null {
  try {
    const raw = window.localStorage.getItem(ROWS_MEMORY_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as any[];
    if (!Array.isArray(parsed) || !parsed.length) return null;
    return parsed.map((row) => {
      if (row.backend) return rowFromMemory(row);
      // 旧版记忆存的是通道名：按通道配置还原成“烧录方式 + 主参数”
      const profile = (data.flashProfiles?.profiles ?? []).find((entry) => entry.name === row.profile);
      if (profile) {
        return rowFromMemory({
          backend: profile.backend,
          config: profile.config,
          firmware: row.firmware,
          sn: row.sn,
          target: row.target,
        });
      }
      return rowFromMemory(row);
    });
  } catch {
    return null;
  }
}

const activeJobs = ref<FlashJob[]>([]);
const history = ref<FlashJob[]>([]);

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

async function loadRecords() {
  recordsLoading.value = true;
  try {
    const query = recordSearchParams();
    const result = await api<{ total: number; items: FlashRecordItem[] }>(
      `/api/flash-records?limit=100${query ? `&${query}` : ""}`,
    );
    records.value = result.items;
    recordTotal.value = result.total;
    recordError.value = "";
  } catch (error) {
    recordError.value = `烧录记录加载失败：${(error as Error).message}（服务没重启到新版本时没有这个接口）`;
    toast((error as Error).message, "error");
  } finally {
    recordsLoading.value = false;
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
let timer: number | null = null;

const flasherList = ref<FlasherInfo[]>([]);
const serialPorts = ref<SerialPortInfo[]>([]);

function defaultParam(backend: string): string {
  const primary = PRIMARY_FIELDS[backend];
  if (!primary?.key) return "";
  const value = backendDefaults(backend)[primary.key];
  return value == null ? "" : String(value);
}

function emptyRow(backend = "flashmagic"): JobRow {
  return {
    backend,
    param: defaultParam(backend),
    product: "",
    firmware: "",
    sn: "",
    target: "",
    // 只存用户改过的参数；默认值提交时由 backendDefaults 补齐
    config: {},
  };
}

function primaryOf(backend: string) {
  return PRIMARY_FIELDS[backend] ?? { key: "", label: "", kind: "text" as const };
}

function onRowBackendChange(row: JobRow) {
  row.param = defaultParam(row.backend);
  row.config = {};
}

/** 把最新串口列表应用到下拉，并清掉已经拔掉的串口选择（避免停留在上一台设备的状态）。 */
function applySerialPorts(ports: SerialPortInfo[]): void {
  serialPorts.value = ports;
  const available = new Set(ports.map((port) => port.device));
  rows.forEach((row) => {
    if (primaryOf(row.backend).kind === "serialPort" && row.param && !available.has(row.param)) {
      row.param = "";
    }
  });
  // 行参数弹窗里正在编辑的串口字段也要跟着清
  const primary = PRIMARY_FIELDS[paramRow.value?.backend ?? ""];
  if (primary?.kind === "serialPort" && primary.key) {
    const current = String(paramForm[primary.key] ?? "");
    if (current && !available.has(current)) paramForm[primary.key] = "";
  }
}

/** 后台轮询用：拉取失败（服务抖动）时保留现有列表，下一次再试，不能误清选择。 */
async function syncSerialPorts(): Promise<void> {
  try {
    applySerialPorts(await api<SerialPortInfo[]>("/api/serial-ports"));
  } catch {
    /* 下一次轮询再试 */
  }
}

async function refreshSerialPorts() {
  try {
    const ports = await api<SerialPortInfo[]>("/api/serial-ports");
    applySerialPorts(ports);
    toast(`已刷新串口：${ports.length} 个`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 串口实时刷新：每 1.5 秒同步一次本机串口（页面隐藏时跳过，回来后的下一次轮询立即补上）。 */
let portTimer: number | null = null;
function schedulePortSync(): void {
  portTimer = window.setTimeout(async () => {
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

// ---------- 行内烧录参数（串口/波特率/探针等） ----------
const paramRowIndex = ref<number | null>(null);
const paramForm = reactive<Record<string, any>>({});
const paramShowAdvanced = ref(false);
const paramTesting = ref(false);
const paramResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });

const paramRow = computed(() => (paramRowIndex.value === null ? null : rows[paramRowIndex.value] ?? null));
const paramFields = computed<BackendField[]>(() => BACKEND_FIELDS[paramRow.value?.backend ?? ""] ?? []);
const paramRowNumber = computed(() => (paramRowIndex.value ?? 0) + 1);
const paramHasAdvanced = computed(() => paramFields.value.some((field) => field.advanced));
/** 打开某一行的“参数”弹窗：值从行内 config 取，主参数以行里当前选择为准。 */
function openRowParams(index: number) {
  const row = rows[index];
  if (!row) return;
  paramRowIndex.value = index;
  Object.keys(paramForm).forEach((key) => delete paramForm[key]);
  const source = { ...backendDefaults(row.backend), ...(row.config || {}) };
  (BACKEND_FIELDS[row.backend] ?? []).forEach((field) => {
    const value = source[field.key] ?? field.default;
    paramForm[field.key] = field.type === "checkbox" ? Boolean(value) : value ?? "";
  });
  const primary = PRIMARY_FIELDS[row.backend];
  if (primary?.key) paramForm[primary.key] = row.param;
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
  row.config = collectParamConfig();
  const primary = PRIMARY_FIELDS[row.backend];
  if (primary?.key) row.param = paramForm[primary.key] == null ? "" : String(paramForm[primary.key]);
  paramRowIndex.value = null;
  toast("本行烧录参数已保存，提交时写入同名通道", "success");
}

async function testRowParams() {
  const row = paramRow.value;
  if (!row || paramTesting.value) return;
  paramTesting.value = true;
  paramResult.kind = "";
  paramResult.text = "正在检查…";
  try {
    const response = await api<{ ok: boolean; message: string }>("/api/flasher/test", {
      method: "POST",
      body: { backend: row.backend, config: collectParamConfig() },
    });
    paramResult.kind = response.ok ? "success" : "error";
    paramResult.text = response.message;
  } catch (error) {
    paramResult.kind = "error";
    paramResult.text = (error as Error).message;
  } finally {
    paramTesting.value = false;
  }
}

const busyCount = computed(() => activeJobs.value.filter((job) => job.status === "RUNNING").length);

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
  return data.firmware.find((entry) => entry.id === ref || entry.name === ref);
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
  // 分组口径：选了产品 → 按部件分组（运控/主控/…，部件即产品下的二级索引）；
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
  const order = byComponent ? ["运控", "主控", "主轴电机", "打刀电机", "3D探针无线通讯模块", "通用部件"] : [];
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
  await Promise.all([loadFlasherProfiles(false), loadFirmware()]);
  // 产品主数据（本地 + MES 云端）作为产品索引来源之一；没权限/没配置时静默跳过
  void loadMasterData().catch(() => undefined);
  try {
    const [flashers, ports] = await Promise.all([
      api<FlasherInfo[]>("/api/flashers"),
      api<SerialPortInfo[]>("/api/serial-ports").catch(() => [] as SerialPortInfo[]),
    ]);
    flasherList.value = flashers;
    serialPorts.value = ports;
  } catch (error) {
    toast((error as Error).message, "error");
  }
  const remembered = restoreRowsMemory();
  if (remembered) {
    rows.splice(0, rows.length, ...remembered);
  } else {
    rows.splice(0, rows.length, emptyRow());
  }
  // 后端目录加载后兜底：记忆里的后端不存在（比如驱动没装/版本变化）就换成第一个可用后端
  const available = new Set(flasherList.value.map((item) => item.name));
  rows.forEach((row) => {
    if (!row.backend || !available.has(row.backend)) {
      row.backend = flasherList.value[0]?.name || "";
      row.param = defaultParam(row.backend);
      row.config = {};
    }
  });
  // 记忆里的串口可能已经不在了：先同步一次，再开始实时刷新
  await syncSerialPorts();
  schedulePortSync();
  restoreRecordQuery();
  await Promise.all([refresh(), loadRecords()]);
});

watch(rows, saveRowsMemory, { deep: true });
watch(recordQuery, saveRecordQuery, { deep: true });

onUnmounted(() => {
  if (timer !== null) window.clearTimeout(timer);
  if (portTimer !== null) window.clearTimeout(portTimer);
});

/** 轮询：有任务在跑 700ms 一查，空闲时放缓到 5s（页面只是不活跃，历史仍会刷新）。 */
async function refresh() {
  try {
    const [active, past] = await Promise.all([
      api<FlashJob[]>("/api/flash-jobs/active"),
      api<FlashJob[]>("/api/flash-jobs?limit=30"),
    ]);
    activeJobs.value = active;
    history.value = past;
    if (previousActive > 0 && active.length === 0) void loadRecords();
    previousActive = active.length;
  } catch (error) {
    toast((error as Error).message, "error");
  }
  timer = window.setTimeout(refresh, activeJobs.value.length ? 700 : 5000);
}

function addRow() {
  rows.push(emptyRow());
}

function removeRow(index: number) {
  if (isRowSubmitting(index)) return;
  rows.splice(index, 1);
  // 下标整体前移：正在提交的标记跟着挪一位
  submittingRows.value = submittingRows.value
    .filter((item) => item !== index)
    .map((item) => (item > index ? item - 1 : item));
  if (!rows.length) rows.push(emptyRow());
}

/** 校验单行并返回错误消息；通过返回空串。 */
function rowValidationError(row: JobRow, index: number): string {
  if (!row.backend) return `第 ${index + 1} 行没有选择烧录方式`;
  const primary = primaryOf(row.backend);
  if (primary.kind === "serialPort" && !row.param) return `第 ${index + 1} 行请选择烧录串口`;
  const requiredField = (BACKEND_FIELDS[row.backend] ?? []).find((field) => field.required && field.key === primary.key);
  if (requiredField && !String(row.param ?? "").trim()) return `第 ${index + 1} 行请填写${primary.label}`;
  if (!row.firmware) return `第 ${index + 1} 行没有选择固件`;
  return "";
}

/** 烧录单行：只提交这一行的任务，其他行不受影响（并行上限与串口互斥由后台把关）。 */
async function flashRow(index: number) {
  const row = rows[index];
  if (!row || isRowSubmitting(index)) return;
  const problem = rowValidationError(row, index);
  if (problem) {
    toast(problem, "error");
    return;
  }
  setRowSubmitting(index, true);
  try {
    // 串口等参数随任务下发：烧录通道是流程用的预设，不再为这一行生成 / 改写通道
    const item = {
      backend: row.backend,
      config: effectiveConfig(row),
      firmware: row.firmware.trim(),
      sn: row.sn.trim(),
      target: row.target.trim(),
      product_model: row.product.trim(),
    };
    const created = await api<FlashJob[]>("/api/flash-jobs", { method: "POST", body: { items: [item] } });
    const job = created[0];
    toast(`第 ${index + 1} 行已提交（任务 #${job?.id ?? "?"}）`, "success");
    // 保留行内选择（烧录方式/串口/固件/SN/槽位），重复烧同一工位不用重选
    saveRowsMemory();
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    setRowSubmitting(index, false);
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
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除单条历史任务行（追溯保留）。 */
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
        <p>每行选烧录方式和串口（峰岹选芯片索引、SWD 填目标器件），按产品索引固件（行内选产品，固件下拉只出该产品与通用固件），点本行「烧录」单独提交；各行互不影响，同一串口一次只烧一台，不同串口/探针可并行。</p>
      </div>
      <div class="toolbar-actions">
        <RouterLink v-if="hasFeature('firmware')" class="btn btn-small btn-secondary" to="/firmware?focus=channels">烧录通道配置</RouterLink>
        <span class="count-badge">执行中 {{ busyCount }} / 排队 {{ activeJobs.length - busyCount }}</span>
      </div>
    </div>

    <div class="flash-layout">
      <!-- 提交区：占满整行，给多列任务行留出宽度 -->
      <article class="card submit-card">
          <div class="card-header">
            <div><span class="eyebrow">SUBMIT</span><h2>提交烧录</h2></div>
            <div class="submit-head-actions">
              <button class="btn btn-small btn-ghost" type="button" @click="refreshSerialPorts">刷新串口（{{ serialPorts.length }}）</button>
              <button class="btn btn-small btn-secondary" @click="addRow">＋ 加一行</button>
            </div>
          </div>
          <div class="card-body submit-body">
            <div v-for="(row, index) in rows" :key="index" class="submit-row">
              <span class="row-index">{{ index + 1 }}</span>
              <select v-model="row.product" class="row-product" :aria-label="`第 ${index + 1} 行产品`" @change="onRowProductChange(row)">
                <option value="">全部产品</option>
                <option v-if="row.product && !productOptions.includes(row.product)" :value="row.product">
                  {{ row.product }}（固件仓已无该产品）
                </option>
                <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
              </select>
              <select v-model="row.backend" class="row-backend" :aria-label="`第 ${index + 1} 行烧录方式`" @change="onRowBackendChange(row)">
                <option v-for="item in flasherList" :key="item.name" :value="item.name">
                  {{ backendLabels[item.name] || item.name }}{{ item.driver_available ? "" : "（驱动缺失）" }}
                </option>
              </select>
              <select
                v-if="primaryOf(row.backend).kind === 'serialPort'"
                v-model="row.param"
                class="row-port"
                :aria-label="`第 ${index + 1} 行烧录串口`"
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
                class="row-param"
                :type="primaryOf(row.backend).kind === 'number' ? 'number' : 'text'"
                :placeholder="primaryOf(row.backend).label"
                :aria-label="`第 ${index + 1} 行${primaryOf(row.backend).label}`"
              >
              <span v-else class="row-param placeholder"></span>
              <select v-model="row.firmware" class="row-firmware" :aria-label="`第 ${index + 1} 行固件`">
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
              <input v-model="row.sn" class="row-sn" placeholder="SN（可选）" :aria-label="`第 ${index + 1} 行 SN`">
              <input v-model="row.target" class="row-target" placeholder="槽位（可选）" :aria-label="`第 ${index + 1} 行槽位`">
              <button
                class="btn btn-small btn-ghost row-params"
                type="button"
                title="调整本行连接参数：波特率、器件名、工具路径、校验开关等（提交时写入同名烧录通道）"
                :aria-label="`第 ${index + 1} 行烧录参数`"
                @click="openRowParams(index)"
              >参数</button>
              <button class="btn btn-small btn-ghost" type="button" :disabled="rows.length <= 1 || isRowSubmitting(index)" @click="removeRow(index)">删除</button>
              <button
                class="btn btn-small btn-primary row-flash"
                type="button"
                title="只烧录这一行；其他行互不影响（同串口一次只烧一台，不同串口可并行）"
                :aria-label="`第 ${index + 1} 行开始烧录`"
                :disabled="isRowSubmitting(index) || !flasherList.length || !data.firmware.length"
                @click="flashRow(index)"
              >
                {{ isRowSubmitting(index) ? "提交中…" : "烧录" }}
              </button>
              <div v-if="row.firmware && roleHint(row.firmware)" class="row-boot">
                {{ roleHint(row.firmware) }}
              </div>
            </div>
            <p v-if="!flasherList.length" class="empty-note error">没有可用的烧录后端（检查驱动是否安装）</p>
          </div>
        </article>

        <!-- 进行中 -->
        <article class="card">
          <div class="card-header">
            <div><span class="eyebrow">ACTIVE</span><h2>进行中</h2></div>
            <span class="count-badge">{{ activeJobs.length }}</span>
          </div>
          <div class="card-body active-grid">
            <div v-for="job in activeJobs" :key="job.id" class="job-card" :class="{ 'job-running': job.status === 'RUNNING' }">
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
                <span>{{ job.status === "RUNNING" ? "烧录中" : job.status === "QUEUED" ? "排队中" : statusText(job.status) }}</span>
                <span>已 {{ elapsedText(job) }}</span>
              </div>
              <div v-if="staleSeconds(job) >= staleExpected(job)" class="job-stale">
                <template v-if="staleExpected(job) > 5">{{ staleSeconds(job) }} 秒没有新进度：{{ job.message }} —— 已超出该阶段预期时长，超过卡死阈值会自动判失败</template>
                <template v-else>{{ staleSeconds(job) }} 秒没有新进度：设备可能没响应，烧录器仍在等待（超过卡死阈值会自动判失败）</template>
              </div>
              <div class="job-message" :title="job.message">{{ job.status === "QUEUED" ? "排队等待空闲通道…" : `${job.progress}% · ${job.message || "…"}` }}</div>
              <button v-if="job.status === 'QUEUED'" class="btn btn-small btn-ghost" @click="cancel(job)">取消</button>
            </div>
            <p v-if="!activeJobs.length" class="empty-note">没有进行中的任务。提交后这里会显示每个工位的实时进度。</p>
          </div>
        </article>

      <!-- 历史 -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">HISTORY</span><h2>最近任务</h2></div>
          <button
            class="btn btn-small btn-ghost"
            :disabled="!history.length"
            title="移除全部已结束的任务行（烧录追溯保留）"
            @click="clearHistory"
          >清除历史</button>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>#</th><th>固件 / 方式</th><th>SN</th><th>结果</th><th>完成时间</th><th></th></tr></thead>
            <tbody>
              <tr v-for="job in history" :key="job.id">
                <td>{{ job.id }}</td>
                <td>
                  <span class="sn-primary">{{ job.firmware_name }}</span>
                  <span class="sn-secondary history-channel" :title="job.profile">{{ job.profile }} · v{{ job.firmware_version || "?" }}</span>
                </td>
                <td>{{ job.sn || "—" }}</td>
                <td class="result-cell">
                  <div class="result-line">
                    <StatusBadge :status="badgeStatus(job)" />
                    <span class="result-text" :title="job.message || statusText(job.status)">{{ job.message || statusText(job.status) }}</span>
                  </div>
                  <button v-if="hasDetail(job)" class="btn btn-small btn-ghost result-detail" @click="detailJob = job">详情</button>
                </td>
                <td>
                  <span>{{ formatTime(job.finished_at || job.updated_at) }}</span>
                  <span v-if="job.details?.duration_ms != null" class="sn-secondary">耗时 {{ durationText(job.details.duration_ms) }}</span>
                </td>
                <td><button class="btn btn-small btn-ghost history-delete" title="从历史移除（追溯保留）" @click="removeHistoryRow(job)">删除</button></td>
              </tr>
              <tr v-if="!history.length"><td colspan="6" class="empty-row">还没有完成的烧录任务</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card-body history-note">
          <small>烧录记录同时写入烧录追溯（flash_records）：报告中心按 SN 可查每次烧录的固件版本与校验和。</small>
        </div>
      </article>
    </div>

    <!-- 烧录记录（flash_records）：按 SN 追溯、导出 CSV、下载工具日志、打印 -->
    <article class="card records-card">
      <div class="card-header">
        <div><span class="eyebrow">TRACEABILITY</span><h2>烧录记录</h2></div>
        <div class="records-actions">
          <a class="btn btn-small btn-secondary" :href="exportUrl">导出 CSV</a>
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
                <a v-if="record.has_log" class="btn btn-small btn-ghost" :href="`/api/flash-records/${record.id}/log`">下载日志</a>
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
    </article>

    <!-- 行内烧录参数：波特率/器件名/工具路径/校验开关等，提交时写入同名通道 -->
    <AppModal
      :open="paramRowIndex !== null"
      :title="paramRow ? `第 ${paramRowNumber} 行 · ${backendLabels[paramRow.backend] || paramRow.backend}` : ''"
      eyebrow="ROW PARAMETERS"
      width="720px"
      @close="paramRowIndex = null"
    >
      <template v-if="paramRow">
        <p class="param-hint">
          这些参数只作用于本行，提交时随烧录任务一起下发；串口也在这里（本行）选择，烧录通道配置不再绑定串口。
          测试流程里要复用同一套参数，请到「固件烧录」页维护通道，并在流程的烧录动作里指定串口。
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
        <p v-if="paramResult.text" class="param-result" :class="paramResult.kind">{{ paramResult.text }}</p>
      </template>
      <template #footer>
        <button class="btn btn-secondary" type="button" :disabled="paramTesting" @click="testRowParams">
          {{ paramTesting ? "检查中…" : "测试连接" }}
        </button>
        <button class="btn btn-ghost" type="button" @click="paramRowIndex = null">取消</button>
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
/* 提交卡占满整行（行内字段多，缩在左半栏会横向溢出压到历史卡）；
   下面「进行中」和「最近任务」两栏，窄屏时自动堆叠 */
/* 默认单栏堆叠（历史表需要整行宽度）；超宽屏才把「进行中」和「最近任务」并排 */
.flash-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; align-items: start; }
.flash-layout > * { min-width: 0; }
.submit-card { grid-column: 1 / -1; }
.submit-body { display: flex; flex-direction: column; gap: 10px; }
.submit-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface-2);
}
.submit-row select,
.submit-row input {
  height: 34px;
  min-width: 0;
  padding: 0 10px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--input-bg);
  color: var(--text);
  font-size: 13px;
  outline: none;
  transition: border-color .12s, box-shadow .12s, background .12s;
}
.submit-row select { padding-right: 24px; }
.submit-row select:hover, .submit-row input:hover { border-color: var(--text-4); }
.submit-row select:focus, .submit-row input:focus { border-color: var(--primary); background: rgba(0, 0, 0, .42); box-shadow: var(--glow-primary); }
/* 大屏上不把单个下拉/输入拉到整行那么宽（保留操作区留白），窄屏仍可收缩/换行 */
.row-backend { flex: 1 1 150px; max-width: 250px; }
.row-port, .row-param { flex: 1 1 130px; max-width: 220px; }
.row-product { flex: 0 0 160px; max-width: 160px; font-weight: 600; }
.row-firmware { flex: 1.4 1 200px; max-width: 400px; }
.row-sn { flex: 1 1 130px; max-width: 260px; }
.row-target { flex: 0.8 1 104px; max-width: 200px; }
.submit-row .btn { flex: none; }
.row-params { color: var(--link); }
.submit-head-actions { display: flex; gap: 8px; align-items: center; }
.row-param.placeholder { display: block; }
.row-index { flex: 0 0 18px; color: var(--text-3); font-size: 12px; text-align: center; }
.row-boot { flex-basis: 100%; padding-left: 26px; margin-top: -2px; color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
/* 行内烧录按钮：固定宽度避免「提交中…」把行挤动 */
.row-flash { min-width: 72px; }
.param-hint { margin: 0 0 14px; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.param-hint code { padding: 1px 5px; border-radius: 4px; background: var(--surface-3); font-family: var(--font-mono); font-size: 11.5px; }
.param-result { margin: 12px 0 0; font-size: 12.5px; line-height: 1.6; }
.param-result.success { color: var(--pass); }
.param-result.error { color: var(--fail); }
.advanced-toggle { display: block; margin-top: 12px; padding-left: 0; }
.active-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; }
.job-card { border: 1px solid var(--border); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 6px; }
.job-running { border-color: var(--running, #2563eb); }
.job-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.job-meta { color: var(--text-2); font-size: 12px; }
.progress-track { height: 7px; border-radius: 999px; background: var(--track, rgba(127, 127, 127, 0.18)); overflow: hidden; }
.progress-fill { height: 100%; border-radius: 999px; background: var(--running, #2563eb); transition: width 0.4s ease; }
.job-timer { display: flex; justify-content: space-between; gap: 8px; color: var(--text-2); font-size: 11.5px; font-variant-numeric: tabular-nums; }
.job-stale { color: var(--warn, #b45309); font-size: 11px; line-height: 1.5; }
.progress-stalled .progress-fill { animation: progress-pulse 1.2s ease-in-out infinite; }
@keyframes progress-pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.45; } }
.job-message { color: var(--text-3); font-size: 11.5px; line-height: 1.5; min-height: 17px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; }
.empty-note { margin: 4px 0; color: var(--text-3); font-size: 12.5px; }
.history-note { padding-top: 8px; }
.history-delete { color: var(--text-2); }
.history-delete:hover { color: var(--fail); }
/* 历史结果列：状态徽标 + 两行摘要（长文本换行会把整张表撑高撑宽），完整内容点「详情」 */
.result-cell { max-width: 300px; }
.result-line { display: flex; align-items: flex-start; gap: 8px; }
.result-line .badge { flex: none; margin-top: 1px; }
.result-line .result-text { flex: 1; min-width: 0; }
.result-text { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; font-size: 12px; line-height: 1.45; }
.history-channel { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 260px; }
.result-detail { margin-top: 2px; padding-left: 0; }
.detail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px 16px; margin-bottom: 8px; }
.detail-label { display: block; color: var(--text-3); font-size: 11px; letter-spacing: 0.04em; text-transform: uppercase; margin-bottom: 2px; }
.detail-heading { margin: 14px 0 6px; font-size: 13px; color: var(--text-2); }
.detail-message { margin: 0; color: var(--text-1); word-break: break-word; line-height: 1.6; }
.log-tail { margin: 0; padding: 10px 12px; background: rgba(127, 127, 127, 0.1); border: 1px solid var(--border); border-radius: 8px; font-family: var(--mono, ui-monospace, SFMono-Regular, Consolas, monospace); font-size: 11.5px; line-height: 1.55; max-height: 320px; overflow: auto; white-space: pre-wrap; word-break: break-word; }
.records-card { margin-top: 16px; }
.records-actions { display: flex; gap: 8px; }
.records-filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
/* .input 默认 width:100%，筛选条里要按内容宽度排一行，超出再换行 */
.records-filters input, .records-filters select { width: auto; min-width: 150px; }
.print-meta { margin: 0 0 10px; color: var(--text-2); font-size: 12px; }
/* 大屏：进行中与历史并排；历史列保证 780px（表格 6 列 + 结果摘要不挤成竖排） */
@media (min-width: 1500px) {
  .flash-layout { grid-template-columns: minmax(0, 1fr) minmax(780px, 1fr); }
}
</style>
