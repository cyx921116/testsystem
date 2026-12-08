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
import type { FirmwareItem, FlashJob, FlashRecordItem, FlasherInfo, FlasherProfiles, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles, loadFirmware } from "../stores/data";
import { toast } from "../stores/toast";
import { confirmDialog } from "../stores/confirm";
import StatusBadge from "../components/StatusBadge.vue";
import AppModal from "../components/AppModal.vue";
import FlashChannelsCard from "../components/FlashChannelsCard.vue";
import { BACKEND_FIELDS, PRIMARY_FIELDS, backendDefaults, backendLabels } from "../lib/flashBackends";

interface JobRow {
  /** 烧录方式（后端名，如 flashmagic / esptool / forge_writer） */
  backend: string;
  /** 主连接参数：串口类为 COMx，pyocd 为目标器件，峰岹为芯片索引，jlink 为器件名 */
  param: string;
  firmware: string;
  sn: string;
  target: string;
}

const rows = reactive<JobRow[]>([emptyRow()]);
const submitting = ref(false);

/** 记住上次提交的行内容（通道/固件/SN/槽位），下次打开自动回填；与工位记忆同一套 localStorage 模式。 */
const ROWS_MEMORY_KEY = "pilot.flash.rows";

function saveRowsMemory() {
  try {
    window.localStorage.setItem(ROWS_MEMORY_KEY, JSON.stringify(rows));
  } catch {
    /* 存不进去就算了 */
  }
}

function restoreRowsMemory(): JobRow[] | null {
  try {
    const raw = window.localStorage.getItem(ROWS_MEMORY_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as any[];
    if (!Array.isArray(parsed) || !parsed.length) return null;
    return parsed.map((row) => {
      if (row.backend) {
        return {
          backend: String(row.backend),
          param: String(row.param ?? ""),
          firmware: String(row.firmware ?? ""),
          sn: String(row.sn ?? ""),
          target: String(row.target ?? ""),
        };
      }
      // 旧版记忆存的是通道名：按通道配置还原成“烧录方式 + 主参数”
      const profile = (data.flashProfiles?.profiles ?? []).find((entry) => entry.name === row.profile);
      if (profile) {
        const primary = PRIMARY_FIELDS[profile.backend];
        const value = primary?.key ? profile.config?.[primary.key] : "";
        return {
          backend: profile.backend,
          param: value == null ? "" : String(value),
          firmware: String(row.firmware ?? ""),
          sn: String(row.sn ?? ""),
          target: String(row.target ?? ""),
        };
      }
      return {
        backend: "flashmagic",
        param: "",
        firmware: String(row.firmware ?? ""),
        sn: String(row.sn ?? ""),
        target: String(row.target ?? ""),
      };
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
const recordQuery = reactive({ sn: "", ok: "", date_from: "", date_to: "" });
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

function emptyRow(): JobRow {
  const backend = "flashmagic";
  return { backend, param: defaultParam(backend), firmware: "", sn: "", target: "" };
}

function primaryOf(backend: string) {
  return PRIMARY_FIELDS[backend] ?? { key: "", label: "", kind: "text" as const };
}

function onRowBackendChange(row: JobRow) {
  row.param = defaultParam(row.backend);
}

async function refreshSerialPorts() {
  try {
    serialPorts.value = await api<SerialPortInfo[]>("/api/serial-ports");
    toast(`已刷新串口：${serialPorts.value.length} 个`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 行内“烧录方式 + 主参数” → 自动维护一条命名通道（流程也能复用）。 */
function quickProfileName(backend: string, param: string): string {
  const safe = (param || "默认").replace(/[\\/\s]+/g, "-").slice(0, 24);
  return `烧录台-${backend}-${safe}`.slice(0, 40);
}

function quickProfileConfig(backend: string, param: string): Record<string, any> {
  const config = backendDefaults(backend);
  const primary = PRIMARY_FIELDS[backend];
  if (primary?.key && String(param ?? "").trim() !== "") {
    config[primary.key] = primary.kind === "number" ? Number(param) : param;
  }
  return config;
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

function firmwareRoleByName(name: string): string {
  const item = data.firmware.find((entry) => entry.name === name);
  return item ? firmwareRole(item) : "";
}

function firmwareOptionLabel(item: FirmwareItem): string {
  const role = firmwareRole(item);
  return `v${item.version} · ${item.name}${role ? `（${role}）` : ""}`;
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
    }
  });
  restoreRecordQuery();
  await Promise.all([refresh(), loadRecords()]);
});

watch(rows, saveRowsMemory, { deep: true });
watch(recordQuery, saveRecordQuery, { deep: true });

onUnmounted(() => {
  if (timer !== null) window.clearTimeout(timer);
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
  rows.splice(index, 1);
  if (!rows.length) rows.push(emptyRow());
}

async function submit() {
  if (submitting.value) return;
  const picked = rows
    .map((row, index) => ({ row, index }))
    .filter(({ row }) => row.backend || row.firmware || row.sn || row.target);
  if (!picked.length) {
    toast("至少填写一行烧录任务（烧录方式 + 固件）", "error");
    return;
  }
  for (const { row, index } of picked) {
    if (!row.backend) {
      toast(`第 ${index + 1} 行没有选择烧录方式`, "error");
      return;
    }
    const primary = primaryOf(row.backend);
    if (primary.kind === "serialPort" && !row.param) {
      toast(`第 ${index + 1} 行请选择烧录串口`, "error");
      return;
    }
    const requiredField = (BACKEND_FIELDS[row.backend] ?? []).find((field) => field.required && field.key === primary.key);
    if (requiredField && !String(row.param ?? "").trim()) {
      toast(`第 ${index + 1} 行请填写${primary.label}`, "error");
      return;
    }
    if (!row.firmware) {
      toast(`第 ${index + 1} 行没有选择固件`, "error");
      return;
    }
  }

  submitting.value = true;
  try {
    // 先按行内选择自动维护命名通道（同名覆盖配置），流程里也能直接引用
    const current = data.flashProfiles ?? { default: "", profiles: [] };
    const profiles = current.profiles.map((entry) => ({ ...entry, config: { ...entry.config } }));
    const names: string[] = [];
    for (const { row } of picked) {
      const name = quickProfileName(row.backend, row.param);
      names.push(name);
      const entry = { name, backend: row.backend, config: quickProfileConfig(row.backend, row.param) };
      const existing = profiles.findIndex((item) => item.name === name);
      if (existing >= 0) profiles[existing] = entry;
      else profiles.push(entry);
    }
    const saved = await api<FlasherProfiles>("/api/flasher/profiles", {
      method: "PUT",
      body: { default: current.default || names[0], profiles },
    });
    data.flashProfiles = saved;

    const items = picked.map(({ row }, index) => ({
      profile: names[index],
      firmware: row.firmware.trim(),
      sn: row.sn.trim(),
      target: row.target.trim(),
    }));
    const created = await api<FlashJob[]>("/api/flash-jobs", { method: "POST", body: { items } });
    toast(`已提交 ${created.length} 个烧录任务`, "success");
    // 保留行内选择（烧录方式/串口/固件/SN/槽位），重复烧同一工位不用重选
    saveRowsMemory();
    await refresh();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    submitting.value = false;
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
        <p>每行直接选烧录方式和串口（峰岹选芯片索引、SWD 填目标器件）+ 固件，点开始烧录；同一串口一次只烧一台，不同串口/探针可并行。</p>
      </div>
      <span class="count-badge">执行中 {{ busyCount }} / 排队 {{ activeJobs.length - busyCount }}</span>
    </div>

    <div class="flash-layout">
      <div class="stacked-cards">
        <!-- 提交区 -->
        <article class="card">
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
              <select v-model="row.backend" class="row-backend" :aria-label="`第 ${index + 1} 行烧录方式`" @change="onRowBackendChange(row)">
                <option v-for="item in flasherList" :key="item.name" :value="item.name">
                  {{ backendLabels[item.name] || item.name }}{{ item.driver_available ? "" : "（驱动缺失）" }}
                </option>
              </select>
              <select v-if="primaryOf(row.backend).kind === 'serialPort'" v-model="row.param" class="row-port" :aria-label="`第 ${index + 1} 行烧录串口`">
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
                <option v-for="item in data.firmware" :key="item.name" :value="item.name">{{ firmwareOptionLabel(item) }}</option>
              </select>
              <input v-model="row.sn" class="row-sn" placeholder="SN（可选）" :aria-label="`第 ${index + 1} 行 SN`">
              <input v-model="row.target" class="row-target" placeholder="槽位（可选）" :aria-label="`第 ${index + 1} 行槽位`">
              <button class="btn btn-small btn-ghost" type="button" :disabled="rows.length <= 1" @click="removeRow(index)">删除</button>
              <div v-if="row.firmware && roleHint(row.firmware)" class="row-boot">
                {{ roleHint(row.firmware) }}
              </div>
            </div>
            <div class="form-actions submit-actions">
              <span v-if="!flasherList.length" class="error">没有可用的烧录后端（检查驱动是否安装）</span>
              <button class="btn btn-primary" type="button" :disabled="submitting || !flasherList.length || !data.firmware.length" @click="submit">
                {{ submitting ? "提交中…" : "开始烧录" }}
              </button>
            </div>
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
              <div class="progress-track" role="progressbar" :aria-valuenow="job.progress" aria-valuemin="0" aria-valuemax="100" :class="{ 'progress-stalled': staleSeconds(job) >= 5 }">
                <div class="progress-fill" :style="{ width: `${job.progress}%` }" />
              </div>
              <div class="job-timer">
                <span>{{ job.status === "RUNNING" ? "烧录中" : job.status === "QUEUED" ? "排队中" : statusText(job.status) }}</span>
                <span>已 {{ elapsedText(job) }}</span>
              </div>
              <div v-if="staleSeconds(job) >= 5" class="job-stale">
                {{ staleSeconds(job) }} 秒没有新进度：设备可能没响应，烧录器仍在等待（超过卡死阈值会自动判失败）
              </div>
              <div class="job-message" :title="job.message">{{ job.status === "QUEUED" ? "排队等待空闲通道…" : `${job.progress}% · ${job.message || "…"}` }}</div>
              <button v-if="job.status === 'QUEUED'" class="btn btn-small btn-ghost" @click="cancel(job)">取消</button>
            </div>
            <p v-if="!activeJobs.length" class="empty-note">没有进行中的任务。提交后这里会显示每个工位的实时进度。</p>
          </div>
        </article>
      </div>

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
            <thead><tr><th>#</th><th>通道</th><th>固件</th><th>SN</th><th>状态</th><th>结果</th><th>完成时间</th><th></th></tr></thead>
            <tbody>
              <tr v-for="job in history" :key="job.id">
                <td>{{ job.id }}</td>
                <td>{{ job.profile }}</td>
                <td><span class="sn-primary">{{ job.firmware_name }}</span><span class="sn-secondary">v{{ job.firmware_version || "?" }}</span></td>
                <td>{{ job.sn || "—" }}</td>
                <td><StatusBadge :status="badgeStatus(job)" /></td>
                <td class="result-cell">
                  <span class="result-text" :title="job.message || statusText(job.status)">{{ job.message || statusText(job.status) }}</span>
                  <button v-if="hasDetail(job)" class="btn btn-small btn-ghost result-detail" @click="detailJob = job">详情</button>
                </td>
                <td>
                  <span>{{ formatTime(job.finished_at || job.updated_at) }}</span>
                  <span v-if="job.details?.duration_ms != null" class="sn-secondary">耗时 {{ durationText(job.details.duration_ms) }}</span>
                </td>
                <td><button class="btn btn-small btn-ghost history-delete" title="从历史移除（追溯保留）" @click="removeHistoryRow(job)">删除</button></td>
              </tr>
              <tr v-if="!history.length"><td colspan="8" class="empty-row">还没有完成的烧录任务</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card-body history-note">
          <small>烧录记录同时写入烧录追溯（flash_records）：报告中心按 SN 可查每次烧录的固件版本与校验和。</small>
        </div>
      </article>
    </div>

    <details class="channel-admin">
      <summary>高级：命名通道（测试流程里的“固件烧录”动作用）</summary>
      <FlashChannelsCard />
    </details>

    <!-- 烧录记录（flash_records）：按 SN 追溯、导出 CSV、下载工具日志、打印 -->
    <article class="card records-card">
      <div class="card-header">
        <div><span class="eyebrow">TRACEABILITY</span><h2>烧录记录</h2></div>
        <div class="records-actions">
          <a class="btn btn-small btn-secondary" :href="exportUrl">导出 CSV</a>
          <button class="btn btn-small btn-ghost" type="button" :disabled="!records.length" @click="printRecords">打印</button>
        </div>
      </div>
      <div class="card-body records-filters">
        <input v-model="recordQuery.sn" placeholder="SN（含自动编号 AUTO-000001）" @keyup.enter="loadRecords">
        <input v-model="recordQuery.date_from" type="date" aria-label="开始日期">
        <input v-model="recordQuery.date_to" type="date" aria-label="结束日期">
        <select v-model="recordQuery.ok">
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
          <thead><tr><th>时间</th><th>SN</th><th>固件</th><th>后端</th><th>结果</th><th>耗时</th><th>消息</th><th>日志</th></tr></thead>
          <tbody>
            <tr v-for="record in records" :key="record.id">
              <td>{{ formatTime(record.finished_at) }}</td>
              <td><span class="sn-primary">{{ record.sn }}</span></td>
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
              </td>
            </tr>
            <tr v-if="!records.length"><td colspan="8" class="empty-row">没有符合条件的烧录记录</td></tr>
          </tbody>
        </table>
      </div>
    </article>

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
          <div><span class="detail-label">通道</span>{{ detailJob.profile }}（{{ detailJob.backend }}）</div>
          <div><span class="detail-label">SN</span>{{ detailJob.sn || "—" }}<template v-if="detailJob.target"> · {{ detailJob.target }}</template></div>
          <div><span class="detail-label">完成时间</span>{{ formatTime(detailJob.finished_at || detailJob.updated_at) }}</div>
          <div v-if="detailJob.details?.duration_ms != null"><span class="detail-label">耗时</span>{{ durationText(detailJob.details.duration_ms) }}</div>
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
        <thead><tr><th>时间</th><th>SN</th><th>固件</th><th>版本</th><th>后端</th><th>结果</th><th>耗时</th><th>消息</th></tr></thead>
        <tbody>
          <tr v-for="record in records" :key="record.id">
            <td>{{ formatTime(record.finished_at) }}</td>
            <td>{{ record.sn }}</td>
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
.flash-layout { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(360px, 1fr); gap: 16px; align-items: start; }
.stacked-cards { display: flex; flex-direction: column; gap: 16px; }
.submit-body { display: flex; flex-direction: column; gap: 10px; }
.submit-row { display: grid; grid-template-columns: 28px minmax(150px, 1.05fr) minmax(110px, 0.8fr) minmax(160px, 1.25fr) minmax(110px, 0.9fr) minmax(90px, 0.7fr) auto; gap: 8px; align-items: center; }
.submit-head-actions { display: flex; gap: 8px; align-items: center; }
.row-param.placeholder { display: block; }
.channel-admin { margin-top: 16px; }
.channel-admin > summary { cursor: pointer; color: var(--text-2); font-size: 12.5px; padding: 8px 2px; }
.channel-admin[open] > summary { margin-bottom: 10px; }
.row-index { color: var(--text-3); font-size: 12px; text-align: center; }
.row-boot { grid-column: 2 / -1; margin-top: -2px; color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
.submit-actions { justify-content: flex-end; }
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
/* 历史结果列：只露两行摘要（长文本换行会把整张表撑高撑宽），完整内容点「详情」 */
.result-cell { max-width: 260px; }
.result-text { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; font-size: 12px; line-height: 1.45; }
.result-detail { margin-top: 2px; padding-left: 0; }
.detail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px 16px; margin-bottom: 8px; }
.detail-label { display: block; color: var(--text-3); font-size: 11px; letter-spacing: 0.04em; text-transform: uppercase; margin-bottom: 2px; }
.detail-heading { margin: 14px 0 6px; font-size: 13px; color: var(--text-2); }
.detail-message { margin: 0; color: var(--text-1); word-break: break-word; line-height: 1.6; }
.log-tail { margin: 0; padding: 10px 12px; background: rgba(127, 127, 127, 0.1); border: 1px solid var(--border); border-radius: 8px; font-family: var(--mono, ui-monospace, SFMono-Regular, Consolas, monospace); font-size: 11.5px; line-height: 1.55; max-height: 320px; overflow: auto; white-space: pre-wrap; word-break: break-word; }
.records-card { margin-top: 16px; }
.records-actions { display: flex; gap: 8px; }
.records-filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.records-filters input, .records-filters select { min-width: 150px; }
.print-meta { margin: 0 0 10px; color: var(--text-2); font-size: 12px; }
@media (max-width: 1100px) { .flash-layout { grid-template-columns: 1fr; } }
</style>
