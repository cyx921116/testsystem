<script setup lang="ts">
/**
 * 数据导出中心（主服务端控制台）：报告包 / 正式报告 PDF / 测试项明细 / 校准数据表 / 图像 / 烧录老化汇总。
 * 左侧选导出类型，中间筛条件（时间区间 / SN / 产品 / 工站 / 判定 / 含调试），提交后走后台任务；
 * 任务列表轮询进度，完成后下载（文件保留 7 天自动清理）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { api } from "../../lib/api";
import { fmtBytes, fmtTime } from "../format";
import Panel from "../components/Panel.vue";

type ExportType = "report-zip" | "report-pdf" | "items" | "calibration" | "images" | "flash" | "aging";

interface ExportTask {
  id: string;
  type: string;
  type_label: string;
  format: string;
  requested_by: string;
  created_at: string;
  finished_at: string;
  status: "queued" | "running" | "done" | "failed" | "expired";
  progress: number;
  result: string;
  filename: string;
  bytes: number;
}

const TYPES: { id: ExportType; name: string; desc: string; zipOnly?: boolean }[] = [
  { id: "report-zip", name: "测试报告包", desc: "每份报告的完整数据包（zip：报告 JSON + 测试项明细 + 图像 + Excel 附件）", zipOnly: true },
  { id: "report-pdf", name: "正式报告 PDF", desc: "逐份报告生成正式检测报告单（表头/结论/测试项表），打包 zip；汇报/交付/存档用", zipOnly: true },
  { id: "items", name: "测试项明细表", desc: "一行一个测试项的大表：SN / 产品 / 工站 / 流程 / 项名 / 标准 / 实测 / 判定 / 耗时" },
  { id: "calibration", name: "校准数据表", desc: "校准 / 丝杆 / 标定类流程的测量值，按流程分 sheet（xlsx）" },
  { id: "images", name: "图像资料", desc: "报告内嵌图像与抓拍，按 日期/工站/SN 归档打包 zip", zipOnly: true },
  { id: "flash", name: "烧录记录汇总", desc: "烧录记录：SN / 工位 / 固件 / 版本 / 结果 / 耗时" },
  { id: "aging", name: "老化记录汇总", desc: "老化通道逐通道记录：循环 / 通过 / 失败 / 耗时 / 最近消息" },
];

const exportType = ref<ExportType>("items");
const dateFrom = ref("");
const dateTo = ref("");
const datePreset = ref<"7d" | "30d" | "all" | "custom">("7d");
const sn = ref("");
const status = ref<"all" | "PASS" | "FAIL">("all");
const includeDebug = ref(false);
const format = ref<"xlsx" | "csv" | "zip">("xlsx");
const creating = ref(false);
const tasks = ref<ExportTask[]>([]);

const currentType = computed(() => TYPES.find((item) => item.id === exportType.value) ?? TYPES[0]);

async function loadTasks() {
  try {
    tasks.value = await api<ExportTask[]>("/api/exports");
  } catch {
    // 列表刷新失败不打断页面（错误由顶栏连通提示）
  }
}

let timer: number | undefined;
onMounted(() => {
  void loadTasks();
  timer = window.setInterval(() => {
    if (!document.hidden) void loadTasks();
  }, 3000);
});
onBeforeUnmount(() => window.clearInterval(timer));

function setType(id: ExportType) {
  exportType.value = id;
  const zipOnly = !!TYPES.find((item) => item.id === id)?.zipOnly;
  if (zipOnly) format.value = "zip";
  else if (format.value === "zip") format.value = "xlsx";
}

function presetRange(preset: "7d" | "30d" | "all" | "custom") {
  datePreset.value = preset;
  const today = new Date();
  const iso = (date: Date) => date.toISOString().slice(0, 10);
  if (preset === "7d") {
    dateFrom.value = iso(new Date(today.getTime() - 6 * 86400000));
    dateTo.value = iso(today);
  } else if (preset === "30d") {
    dateFrom.value = iso(new Date(today.getTime() - 29 * 86400000));
    dateTo.value = iso(today);
  } else if (preset === "all") {
    dateFrom.value = "";
    dateTo.value = "";
  }
}

async function createTask() {
  if (creating.value) return;
  creating.value = true;
  try {
    await api("/api/exports", {
      method: "POST",
      body: {
        type: exportType.value,
        filters: {
          date_from: datePreset.value === "all" ? "" : dateFrom.value,
          date_to: datePreset.value === "all" ? "" : dateTo.value,
          sn: sn.value.trim(),
          status: status.value,
          include_debug: includeDebug.value,
          format: format.value,
        },
      },
    });
    await loadTasks();
  } finally {
    creating.value = false;
  }
}

function downloadTask(task: ExportTask) {
  window.open(`/api/exports/${task.id}/download`, "_blank");
}

const statusBadge = (task: ExportTask) =>
  task.status === "done" ? "badge-pass" : task.status === "failed" ? "badge-fail" : task.status === "running" || task.status === "queued" ? "badge-running" : "badge-pending";
const statusText = (task: ExportTask) =>
  ({ queued: "排队中", running: `生成中 ${task.progress}%`, done: "完成", failed: "失败", expired: "已过期" })[task.status] ?? task.status;
</script>

<template>
  <div class="export-page">
    <div class="page-grid">
      <div class="type-list">
        <button
          v-for="item in TYPES"
          :key="item.id"
          type="button"
          class="type-card"
          :class="{ active: exportType === item.id }"
          @click="setType(item.id)"
        >
          <b>{{ item.name }}</b>
          <span>{{ item.desc }}</span>
        </button>
      </div>

      <div class="main-col">
        <Panel eyebrow="FILTERS" title="筛选条件">
          <div class="filter-grid">
            <div class="field span-2">
              <label>时间范围</label>
              <div class="range-row">
                <label class="range-opt"><input v-model="datePreset" type="radio" value="7d" @change="presetRange('7d')">近 7 天</label>
                <label class="range-opt"><input v-model="datePreset" type="radio" value="30d" @change="presetRange('30d')">近 30 天</label>
                <label class="range-opt"><input v-model="datePreset" type="radio" value="all" @change="presetRange('all')">全部</label>
                <label class="range-opt"><input v-model="datePreset" type="radio" value="custom" @change="presetRange('custom')">自定义</label>
                <input v-model="dateFrom" type="date" class="input" :disabled="datePreset !== 'custom'">
                <span class="range-sep">→</span>
                <input v-model="dateTo" type="date" class="input" :disabled="datePreset !== 'custom'">
              </div>
            </div>
            <div class="field"><label>SN（可前缀）</label><input v-model="sn" class="input" placeholder="如 A1S2412"></div>
            <div class="field"><label>判定</label>
              <select v-model="status" class="input">
                <option value="all">全部</option><option value="PASS">仅合格</option><option value="FAIL">仅不合格</option>
              </select>
            </div>
            <div class="field"><label>输出格式</label>
              <select v-model="format" class="input" :disabled="currentType.zipOnly">
                <option value="xlsx">Excel (xlsx)</option>
                <option value="csv" :disabled="currentType.zipOnly || exportType === 'calibration'">CSV</option>
                <option value="zip" :disabled="!currentType.zipOnly">ZIP 数据包</option>
              </select>
            </div>
            <div class="field"><label>包含调试运行</label>
              <label class="check-opt"><input v-model="includeDebug" type="checkbox">包含（默认排除调试与未完成链）</label>
            </div>
          </div>
          <div class="create-row">
            <button class="btn btn-primary" type="button" :disabled="creating" @click="createTask">
              {{ creating ? "创建中…" : "生成导出任务" }}
            </button>
            <span class="create-note">大批量自动转后台任务，不阻塞页面；文件保留 7 天自动清理</span>
          </div>
        </Panel>

        <Panel eyebrow="TASKS" title="导出任务" :keep-content="tasks.length > 0">
          <div v-if="!tasks.length" class="empty-row">还没有导出任务：选好类型与筛选后点「生成导出任务」</div>
          <div v-for="task in tasks" :key="task.id" class="task-row">
            <span class="badge" :class="statusBadge(task)">{{ statusText(task) }}</span>
            <div class="task-main">
              <b>{{ task.type_label }} · {{ task.format.toUpperCase() }}</b>
              <small>{{ fmtTime(task.created_at) }} · {{ task.requested_by || "—" }}<template v-if="task.bytes"> · {{ fmtBytes(task.bytes) }}</template></small>
              <div v-if="task.status === 'running' || task.status === 'queued'" class="progress"><i :style="{ width: `${task.progress}%` }" /></div>
              <small v-if="task.result" class="task-result">{{ task.result }}</small>
            </div>
            <button v-if="task.status === 'done'" class="btn btn-small" type="button" @click="downloadTask(task)">下载</button>
          </div>
        </Panel>
      </div>
    </div>
  </div>
</template>

<style scoped>
.export-page { display: flex; flex-direction: column; }
.page-grid { display: grid; grid-template-columns: minmax(260px, 340px) minmax(0, 1fr); gap: 12px; align-items: start; }
@media (max-width: 1100px) { .page-grid { grid-template-columns: 1fr; } }
.type-list { display: flex; flex-direction: column; gap: 8px; }
.type-card {
  display: flex; flex-direction: column; gap: 4px; text-align: left; cursor: pointer;
  padding: 11px 14px; border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--panel-bg, var(--surface)); color: var(--text);
}
.type-card:hover { border-color: var(--border-strong); }
.type-card.active { border-color: var(--primary-border); background: linear-gradient(90deg, var(--primary-soft), transparent); }
.type-card b { font-size: 13px; }
.type-card span { font-size: 11.5px; color: var(--text-3); line-height: 1.5; }
.main-col { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.filter-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px 14px; }
.filter-grid .span-2 { grid-column: 1 / -1; }
.field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.field label { font-size: 12px; color: var(--text-2); font-weight: 600; }
.range-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.range-opt { display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: var(--text-2); cursor: pointer; }
.range-opt input { accent-color: var(--primary); }
.range-sep { color: var(--text-4); }
.check-opt { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-2); cursor: pointer; }
.check-opt input { accent-color: var(--primary); }
.create-row { display: flex; align-items: center; gap: 12px; margin-top: 4px; flex-wrap: wrap; }
.create-note { font-size: 11.5px; color: var(--text-4); }
.empty-row { padding: 24px 12px; text-align: center; color: var(--text-4); font-size: 12.5px; }
.task-row { display: flex; align-items: center; gap: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 8px; }
.task-main { flex: 1; min-width: 0; }
.task-main b { font-size: 12.5px; display: block; overflow-wrap: anywhere; }
.task-main small { color: var(--text-4); font-size: 10.5px; }
.task-result { display: block; color: var(--text-3); }
.progress { height: 4px; border-radius: 3px; background: rgba(96, 156, 255, .14); overflow: hidden; margin-top: 4px; }
.progress i { display: block; height: 100%; background: linear-gradient(90deg, var(--primary), var(--accent)); }
.badge { display: inline-flex; align-items: center; height: 20px; padding: 0 8px; border-radius: 6px; font-size: 11px; font-weight: 700; flex: none; }
.badge-pass { background: rgba(52, 211, 153, .13); color: #6ee7b7; }
.badge-fail { background: rgba(251, 113, 133, .13); color: #fda4af; }
.badge-running { background: rgba(56, 189, 248, .13); color: #7dd3fc; }
.badge-pending { background: var(--surface-3); color: var(--text-3); }
</style>
