<script setup lang="ts">
/** 报告详情弹窗：按报告 ID 拉取完整报告，展示测试项明细、快照与 MES 上传记录。 */
import { ref, watch } from "vue";
import { api } from "../lib/api";
import { displayValue, formatDuration, formatTime, mesStatusText } from "../lib/format";
import type { ReportDetail, RunItem } from "../lib/types";
import { closeReport, modals } from "../stores/modals";
import { session } from "../stores/session";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";
import StatusBadge from "./StatusBadge.vue";

/** 报告详情弹窗：汇总信息、测试项明细、控制流记录、烧录记录、MES 上传信息与日志。 */
const report = ref<ReportDetail | null>(null);
const logs = ref<unknown[]>([]);
const loading = ref(false);
const loadError = ref("");
const uploading = ref(false);
const emit = defineEmits<{ uploaded: [] }>();

// 请求序号：弹窗快速切换报告时，迟到的旧响应不得覆盖当前报告
let loadSeq = 0;

watch(() => modals.reportId, async (id) => {
  const seq = ++loadSeq;
  if (!id) { report.value = null; logs.value = []; return; }
  loading.value = true;
  loadError.value = "";
  report.value = null;
  try {
    const [detail, uploadLogs] = await Promise.all([
      api<ReportDetail>(`/api/reports/${id}`),
      api<unknown[]>(`/api/reports/${id}/upload-logs`),
    ]);
    if (seq !== loadSeq) return;
    report.value = detail;
    logs.value = uploadLogs;
  } catch (error) {
    if (seq !== loadSeq) return;
    loadError.value = (error as Error).message;
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
});

function summaryFields(r: ReportDetail): [string, string][] {
  return [
    ["产品 SN", r.sn],
    ["产品型号", r.product_model],
    ["工位 / 操作员", `${r.station} / ${r.operator}`],
    ["脚本版本", `${r.script.name} · v${r.script.version}`],
    ["开始时间", formatTime(r.started_at)],
    ["完成时间", formatTime(r.finished_at)],
    ["总耗时", formatDuration(r.duration_ms)],
    ["结果统计", `${r.summary.passed} PASS / ${r.summary.failed} FAIL`],
  ];
}

/** “打印变量”动作的输出：一行一条“显示名 = 值”，重试时注明第几次。 */
function printLines(item: RunItem): string {
  return (item.prints || [])
    .map((entry) => `${entry.label} = ${entry.value}${(item.attempts || 0) > 1 && entry.attempt ? `（第 ${entry.attempt} 次）` : ""}`)
    .join("\n");
}

/** 上传/重试上传报告到 MES，成功后刷新并通知父页面。 */
async function upload() {
  if (!report.value) return;
  uploading.value = true;
  const id = report.value.id;
  try {
    await api(`/api/reports/${id}/upload`, { method: "POST" });
    toast("报告已成功上传 MES", "success");
    emit("uploaded");
    [report.value, logs.value] = await Promise.all([
      api<ReportDetail>(`/api/reports/${id}`),
      api<unknown[]>(`/api/reports/${id}/upload-logs`),
    ]);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    uploading.value = false;
  }
}

function download() {
  if (report.value) window.location.href = `/api/reports/${report.value.id}/download`;
}

function printReport() {
  window.print();
}
</script>

<template>
  <AppModal :open="!!modals.reportId" width="920px" @close="closeReport">
    <div v-if="loading" class="report-loading">正在读取报告…</div>
    <div v-else-if="loadError" class="report-loading">
      <p>{{ loadError }}</p>
      <button class="btn btn-secondary" @click="closeReport">关闭</button>
    </div>
    <template v-else-if="report">
      <div class="report-head">
        <div>
          <h2>生产测试报告</h2>
          <p>{{ report.report_no }} · 唯一绑定 {{ report.sn }}</p>
        </div>
        <div class="report-head-actions">
          <StatusBadge :status="report.status" />
          <button class="modal-close" aria-label="关闭" @click="closeReport">×</button>
        </div>
      </div>
      <div class="report-body">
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
                  <span class="sn-secondary">{{ item.message || "" }}</span>
                  <details v-if="item.prints?.length">
                    <summary class="text-button">打印内容（{{ item.prints.length }} 条）</summary>
                    <pre class="assertion-detail">{{ printLines(item) }}</pre>
                  </details>
                  <details v-if="item.assertions?.length">
                    <summary class="text-button">断言明细</summary>
                    <pre class="assertion-detail">{{ JSON.stringify(item.assertions, null, 2) }}</pre>
                  </details>
                </td>
                <td>
                  <span class="sn-primary">{{ displayValue(item.actual) }}</span>
                  <span class="sn-secondary">期望 {{ displayValue(item.expected) }}</span>
                </td>
                <td>{{ item.attempts || 0 }}</td>
                <td>{{ formatDuration(item.duration_ms) }}</td>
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
      </div>
      <div class="report-footer">
        <button class="btn btn-ghost" @click="printReport">打印报告</button>
        <button class="btn btn-secondary" @click="download">下载 JSON</button>
        <button
          v-if="session.user?.role === 'admin' && report.mes_status !== 'SUCCESS'"
          class="btn btn-primary"
          :disabled="uploading"
          @click="upload"
        >{{ report.mes_status === "FAILED" ? "重试上传" : "上传 MES" }}</button>
        <button class="btn btn-ghost" @click="closeReport">关闭</button>
      </div>
    </template>
  </AppModal>
</template>

<script lang="ts">
export default { name: "ReportModal" };
</script>

<style scoped>
.report-loading { padding: 40px; text-align: center; color: var(--text-2); }
.report-loading p { margin-bottom: 14px; }
.report-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--border);
}
.report-head h2 { font-size: 17px; }
.report-head p { color: var(--text-3); font-size: 12px; margin-top: 2px; }
.report-head-actions { display: flex; align-items: center; gap: 12px; }
.report-body { padding: 16px 20px; max-height: 62vh; overflow-y: auto; }
.report-summary {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 10px;
  margin-bottom: 18px;
}
.report-summary > div { padding: 9px 11px; background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--radius); }
.report-summary span { display: block; color: var(--text-3); font-size: 11px; }
.report-summary strong { display: block; margin-top: 2px; font-size: 12.5px; word-break: break-all; }
.report-section-title { margin: 18px 0 10px; font-size: 13.5px; }
.report-mes-info { margin-top: 16px; padding: 11px 13px; background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--radius); font-size: 12.5px; color: var(--text-2); }
.assertion-detail { max-height: 200px; overflow: auto; margin: 6px 0 0; padding: 8px; background: var(--surface-3); border-radius: 6px; font: 11px/1.5 var(--mono); }
.report-footer { display: flex; justify-content: flex-end; gap: 10px; padding: 14px 20px; border-top: 1px solid var(--border); }
@media (max-width: 800px) { .report-summary { grid-template-columns: repeat(2, 1fr); } }
</style>
