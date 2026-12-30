<script setup lang="ts">
/**
 * 报告详情弹窗：按报告 ID 拉取完整报告，展示测试项明细、快照与 MES 上传记录，可打印、下载。
 * 管理员可在这里删除报告（进回收站）或恢复回收站里的报告；改动通过 changed 事件通知列表刷新。
 */
import { computed, ref, watch } from "vue";
import { api, apiDownload } from "../lib/api";
import { formatDuration, formatTime, mesStatusText } from "../lib/format";
import { formatItemExpected, formatReportActual } from "../lib/reportItemView";
import type { ReportDetail, RunItem } from "../lib/types";
import { confirmDialog } from "../stores/confirm";
import { closeReport, modals } from "../stores/modals";
import { hasFeature, session } from "../stores/session";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";
import StatusBadge from "./StatusBadge.vue";
import NavIcon from "./NavIcon.vue";
import ItemChartModal from "./ItemChartModal.vue";
import ReportItemDetails from "./ReportItemDetails.vue";
import { extractItemCharts, type ResolvedItemChart } from "../lib/itemCharts";

const report = ref<ReportDetail | null>(null);
const logs = ref<unknown[]>([]);
const loading = ref(false);
const loadError = ref("");
const busy = ref<"" | "upload" | "delete" | "restore">("");
const emit = defineEmits<{ changed: [] }>();

const isAdmin = computed(() => session.user?.role === "admin");
const canUpload = computed(() =>
  hasFeature("mes") && !!report.value && !report.value.deleted_at
  && report.value.mes_status !== "SUCCESS" && report.value.mes_status !== "UPLOADING");
const showUploading = computed(() =>
  hasFeature("mes") && !!report.value && !report.value.deleted_at && report.value.mes_status === "UPLOADING");

// 请求序号：弹窗快速切换报告时，迟到的旧响应不得覆盖当前报告
let loadSeq = 0;

async function fetchReport(id: string): Promise<[ReportDetail, unknown[]]> {
  const [detail, uploadLogs] = await Promise.all([
    api<ReportDetail>(`/api/reports/${id}`),
    api<unknown[]>(`/api/reports/${id}/upload-logs`),
  ]);
  return [detail, uploadLogs];
}

watch(() => modals.reportId, async (id) => {
  const seq = ++loadSeq;
  busy.value = "";
  if (!id) { report.value = null; logs.value = []; loading.value = false; loadError.value = ""; return; }
  loading.value = true;
  loadError.value = "";
  report.value = null;
  try {
    const [detail, uploadLogs] = await fetchReport(id);
    if (seq !== loadSeq || modals.reportId !== id) return;
    report.value = detail;
    logs.value = uploadLogs;
  } catch (error) {
    if (seq !== loadSeq || modals.reportId !== id) return;
    loadError.value = (error as Error).message;
  } finally {
    if (seq === loadSeq && modals.reportId === id) loading.value = false;
  }
});

async function refreshAfterMutation(id: string): Promise<void> {
  const seq = ++loadSeq;
  const [detail, uploadLogs] = await fetchReport(id);
  if (seq !== loadSeq || modals.reportId !== id) return;
  report.value = detail;
  logs.value = uploadLogs;
}

function summaryFields(r: ReportDetail): [string, string][] {
  return [
    ["产品 SN", r.sn],
    ["产品型号", r.product_model],
    ["工位 / 操作员", `${r.station} / ${r.operator}`],
    ["流程版本", `${r.script.name} · v${r.script.version}`],
    ["开始时间", formatTime(r.started_at)],
    ["完成时间", formatTime(r.finished_at)],
    ["总耗时", formatDuration(r.duration_ms)],
    ["结果统计", `${r.summary.passed} PASS / ${r.summary.failed} FAIL${r.summary.skipped ? ` / ${r.summary.skipped} SKIP` : ""}`],
  ];
}

const chartModalState = ref<{ title: string; charts: ResolvedItemChart[] } | null>(null);
const itemChartMap = computed(() => {
  const map = new Map<RunItem, ResolvedItemChart[]>();
  for (const item of report.value?.items || []) map.set(item, extractItemCharts(item));
  return map;
});
function chartsOf(item: RunItem): ResolvedItemChart[] {
  return itemChartMap.value.get(item) ?? [];
}
function openItemCharts(item: RunItem) {
  chartModalState.value = { title: `${item.name}${report.value?.sn ? ` · SN ${report.value.sn}` : ""}`, charts: chartsOf(item) };
}

/** 上传/重试上传报告到 MES，成功后刷新并通知列表。 */
async function upload() {
  if (!report.value || busy.value) return;
  const id = report.value.id;
  busy.value = "upload";
  try {
    await api(`/api/reports/${id}/upload`, { method: "POST" });
    emit("changed");
    // 弹窗已经切到别的报告时结果不再写回：迟到的响应不能把 A 的内容盖到 B 上
    if (modals.reportId !== id) return;
    toast("报告已成功上传 MES", "success");
    await refreshAfterMutation(id);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    if (modals.reportId === id) busy.value = "";
  }
}

/** 管理员删除报告：进回收站（二次确认），弹窗留在原地并提示可恢复。 */
async function deleteReport() {
  if (!report.value || busy.value) return;
  const current = report.value;
  const ok = await confirmDialog({
    title: "删除测试报告",
    message: `将报告 ${current.report_no}（SN：${current.sn}）移入回收站。删除后这份报告不再计入复测次数与看板统计；`
      + `${current.mes_status === "SUCCESS" ? "已上传到 MES 的数据不会被删除。" : ""}可以在「报告中心 → 回收站」里恢复或彻底删除。`,
    confirmLabel: "移入回收站",
    danger: true,
  });
  if (!ok || modals.reportId !== current.id) return;
  busy.value = "delete";
  try {
    toast((await api<{ message: string }>(`/api/reports/${current.id}`, { method: "DELETE" })).message, "success");
    emit("changed");
    if (modals.reportId !== current.id) return;
    await refreshAfterMutation(current.id);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    if (modals.reportId === current.id) busy.value = "";
  }
}

async function restoreReport() {
  if (!report.value || busy.value) return;
  const current = report.value;
  busy.value = "restore";
  try {
    toast((await api<{ message: string }>(`/api/reports/${current.id}/restore`, { method: "POST" })).message, "success");
    emit("changed");
    if (modals.reportId !== current.id) return;
    await refreshAfterMutation(current.id);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    if (modals.reportId === current.id) busy.value = "";
  }
}

async function download() {
  const current = report.value;
  if (!current) return;
  try {
    await apiDownload(`/api/reports/${current.id}/download`, `${current.report_no || current.id}.json`);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function printReport() {
  window.print();
}
</script>

<template>
  <AppModal
    :open="!!modals.reportId"
    width="960px"
    :title="report ? '生产测试报告' : '测试报告'"
    :eyebrow="report?.report_no"
    printable
    @close="closeReport"
  >
    <div v-if="loading" class="report-loading">正在读取报告…</div>
    <div v-else-if="loadError" class="report-loading">
      <p>{{ loadError }}</p>
      <button class="btn btn-secondary" @click="closeReport">关闭</button>
    </div>
    <template v-else-if="report">
      <div v-if="report.deleted_at" class="notice warning trash-notice">
        <span>这份报告在回收站里（{{ report.deleted_by || "—" }} 于 {{ formatTime(report.deleted_at) }} 删除），不再计入复测次数与看板统计。</span>
        <button v-if="isAdmin" class="text-button" :disabled="!!busy" @click="restoreReport">
          {{ busy === "restore" ? "恢复中…" : "恢复报告" }}
        </button>
      </div>

      <div class="report-verdict">
        <StatusBadge :status="report.status" />
        <strong :class="report.status === 'PASS' ? 'pass' : 'fail'">{{ report.status === "PASS" ? "合格" : "不合格" }}</strong>
        <span>共 {{ report.summary.total }} 项参与判定：{{ report.summary.passed }} 项通过，{{ report.summary.failed }} 项失败<template v-if="report.summary.skipped">；另有 {{ report.summary.skipped }} 项已屏蔽（不参与判定）</template></span>
      </div>

      <div class="report-summary">
        <div v-for="[label, value] in summaryFields(report)" :key="label">
          <span>{{ label }}</span><strong>{{ value }}</strong>
        </div>
      </div>

      <h3 class="report-section-title">测试项与判定明细</h3>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>#</th><th>测试项</th><th>实测 / 期望</th><th>重试</th><th>耗时</th><th>结果</th></tr></thead>
          <tbody>
            <tr v-for="(item, index) in report.items" :key="index">
              <td>{{ index + 1 }}</td>
              <td>
                <span class="sn-primary">{{ item.name }}</span>
                <button
                  v-if="chartsOf(item).length"
                  type="button"
                  class="lead-chart-btn"
                  title="查看测试项变量曲线折线图"
                  @click="openItemCharts(item)"
                ><NavIcon name="chart" /><span>曲线</span></button>
                <span v-if="item.message" class="sn-secondary">{{ item.message }}</span>
                <ReportItemDetails :item="item" />
              </td>
              <td>
                <span class="sn-primary report-actual">{{ formatReportActual(item.actual) }}</span>
                <span v-if="formatItemExpected(item)" class="sn-secondary">期望 {{ formatItemExpected(item) }}</span>
              </td>
              <td>{{ item.attempts || 0 }}</td>
              <td>{{ item.status === "SKIP" ? "—" : formatDuration(item.duration_ms) }}</td>
              <td><StatusBadge :status="item.status" /></td>
            </tr>
          </tbody>
        </table>
      </div>

      <template v-if="report.controls?.length">
        <h3 class="report-section-title">控制流执行记录</h3>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>节点</th><th>类型</th><th>路径</th><th>结果</th><th>明细</th></tr></thead>
            <tbody>
              <tr v-for="(control, index) in report.controls" :key="index">
                <td>{{ control.name }}</td>
                <td>{{ control.type }}</td>
                <td><span class="sn-secondary">{{ control.path }}</span></td>
                <td><StatusBadge :status="control.status" /></td>
                <td>
                  <details>
                    <summary class="text-button">查看</summary>
                    <pre class="assertion-detail">{{ JSON.stringify(control.details, null, 2) }}</pre>
                  </details>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <template v-if="report.flash_records?.length">
        <h3 class="report-section-title">固件烧录记录</h3>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>固件</th><th>版本</th><th>后端</th><th>结果</th><th>耗时</th><th>完成时间</th></tr></thead>
            <tbody>
              <tr v-for="(record, index) in report.flash_records" :key="index">
                <td>
                  <span class="sn-primary">{{ record.firmware?.name || "" }}</span>
                  <span class="sn-secondary mono" :title="record.firmware?.sha256 || ''">{{ String(record.firmware?.sha256 || "").slice(0, 16) }}…</span>
                </td>
                <td>{{ record.firmware?.version || "" }}</td>
                <td>{{ record.backend }}</td>
                <td>
                  <StatusBadge :status="record.ok ? 'PASS' : 'FAIL'" />
                  <span class="sn-secondary">{{ record.message || "" }}</span>
                </td>
                <td>{{ formatDuration(record.duration_ms) }}</td>
                <td>{{ formatTime(record.finished_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <div class="report-mes-info">
        <strong>MES：{{ mesStatusText(report.mes_status) }}</strong> · 已尝试 {{ report.mes_attempts }} 次
        <template v-if="report.uploaded_at"> · {{ formatTime(report.uploaded_at) }}</template>
        <br v-if="report.mes_response">
        <template v-if="report.mes_response">响应：{{ report.mes_response }}</template>
      </div>

      <details v-if="logs.length" class="advanced-editor">
        <summary>MES 上传日志 <span>{{ logs.length }} 条</span></summary>
        <pre class="json-preview">{{ JSON.stringify(logs, null, 2) }}</pre>
      </details>
    </template>

    <template v-if="report && !loading && !loadError" #footer>
      <!-- 危险操作放最左、与其它按钮拉开距离；主操作（上传/关闭）在最右 -->
      <div class="left">
        <button v-if="isAdmin && !report.deleted_at" class="btn btn-danger-ghost" type="button" :disabled="!!busy || report.mes_status === 'UPLOADING'" @click="deleteReport">
          {{ busy === "delete" ? "删除中…" : "删除报告" }}
        </button>
      </div>
      <button class="btn btn-ghost" type="button" @click="printReport">打印报告</button>
      <button class="btn btn-secondary" type="button" @click="download">下载 JSON</button>
      <button v-if="canUpload || showUploading" class="btn btn-primary" type="button" :disabled="!!busy || showUploading" @click="upload">
        {{ busy === "upload" || showUploading ? "上传中…" : report.mes_status === "FAILED" ? "重试上传" : "上传 MES" }}
      </button>
      <button class="btn" :class="canUpload || showUploading ? 'btn-ghost' : 'btn-primary'" type="button" @click="closeReport">关闭</button>
    </template>
  </AppModal>
  <ItemChartModal
    :open="!!chartModalState"
    :title="chartModalState?.title"
    :charts="chartModalState?.charts || []"
    @close="chartModalState = null"
  />
</template>

<style scoped>
.report-loading { padding: 40px; text-align: center; color: var(--text-2); }
.report-loading p { margin-bottom: 14px; }
.trash-notice { margin-bottom: 14px; align-items: center; justify-content: space-between; }
.report-verdict { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; margin-bottom: 12px; }
.report-verdict strong { font-size: 20px; font-weight: 700; letter-spacing: .02em; }
.report-verdict strong.pass { color: var(--pass); }
.report-verdict strong.fail { color: var(--fail); }
.report-verdict span { color: var(--text-3); font-size: 12.5px; }
.report-summary {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  margin-bottom: 18px;
}
.report-summary > div { padding: 9px 11px; background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--radius); }
.report-summary span { display: block; color: var(--text-3); font-size: 11.5px; }
.report-summary strong { display: block; margin-top: 2px; font-size: 12.5px; font-weight: 600; word-break: break-all; }
.report-section-title { margin: 18px 0 10px; font-size: 13.5px; }
.report-mes-info { margin-top: 16px; padding: 11px 13px; background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--radius); font-size: 12.5px; color: var(--text-2); }
.assertion-detail { max-height: 200px; overflow: auto; margin: 6px 0 0; padding: 8px; background: var(--surface-3); border-radius: 6px; font: 11px/1.5 var(--font-mono); }
.report-actual { white-space: normal; word-break: break-word; }
.lead-chart-btn { display: inline-flex; align-items: center; gap: 3px; margin-left: 8px; padding: 1px 7px; border: 1px solid rgba(34, 197, 94, .45); border-radius: 5px; background: rgba(34, 197, 94, .1); color: #22c55e; font-size: 11px; line-height: 1.5; cursor: pointer; vertical-align: middle; }
.lead-chart-btn:hover { background: rgba(34, 197, 94, .2); }
.lead-chart-btn :deep(svg) { width: 13px; height: 13px; }
@media (max-width: 800px) { .report-summary { grid-template-columns: repeat(2, 1fr); } }
</style>
