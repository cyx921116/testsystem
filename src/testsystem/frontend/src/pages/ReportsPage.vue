<script setup lang="ts">
/** 报告页：按 SN/结果/MES 状态筛选查询报告，支持查看详情、下载与手动上传 MES。 */
import { onMounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatDuration, formatTime, mesStatusText } from "../lib/format";
import type { ReportSummary } from "../lib/types";
import StatusBadge from "../components/StatusBadge.vue";
import { data } from "../stores/data";
import { openReport } from "../stores/modals";
import { session } from "../stores/session";
import { toast } from "../stores/toast";

/** 测试报告中心：SN 模糊 + 结果 + MES 状态筛选，详情走全局报告弹窗。 */
const filters = reactive({ sn: "", status: "", mes: "" });
const reports = ref<ReportSummary[]>([]);
const total = ref(0);
const uploading = ref("");

async function loadReports() {
  try {
    const params = new URLSearchParams();
    if (filters.sn.trim()) params.set("sn", filters.sn.trim());
    if (filters.status) params.set("status", filters.status);
    if (filters.mes) params.set("mes_status", filters.mes);
    params.set("limit", "100");
    const result = await api<{ items: ReportSummary[]; total: number }>(`/api/reports?${params}`);
    reports.value = result.items;
    total.value = result.total;
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 上传/重试上传报告到 MES。 */
async function upload(reportId: string) {
  uploading.value = reportId;
  try {
    await api(`/api/reports/${reportId}/upload`, { method: "POST" });
    toast("报告已成功上传 MES", "success");
    await loadReports();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    uploading.value = "";
  }
}

function download(reportId: string) {
  window.location.href = `/api/reports/${reportId}/download`;
}

/** 执行台有运行完成时自动刷新列表。 */
watch(() => data.reportsVersion, () => loadReports());

onMounted(loadReports);
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>测试报告中心</h2>
        <p>每份报告仅对应一个 SN，保留测试快照与完整 MES 上传记录。</p>
      </div>
    </div>

    <article class="card">
      <!-- 筛选区：SN 模糊搜索 + 结果 + MES 状态（管理员可见） -->
      <form class="report-filters" @submit.prevent="loadReports">
        <div class="field search-field">
          <label for="report-sn">SN 搜索</label>
          <input id="report-sn" v-model="filters.sn" placeholder="输入完整或部分 SN">
        </div>
        <div class="field">
          <label for="report-status">测试结果</label>
          <select id="report-status" v-model="filters.status">
            <option value="">全部结果</option>
            <option value="PASS">PASS</option>
            <option value="FAIL">FAIL</option>
          </select>
        </div>
        <div v-if="session.user?.role === 'admin'" class="field">
          <label for="report-mes">MES 状态</label>
          <select id="report-mes" v-model="filters.mes">
            <option value="">全部状态</option>
            <option value="PENDING">待上传</option>
            <option value="SUCCESS">上传成功</option>
            <option value="FAILED">上传失败</option>
          </select>
        </div>
        <button class="btn btn-secondary" type="submit">查询报告</button>
      </form>

      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>报告编号</th><th>SN / 产品型号</th><th>脚本</th><th>完成时间</th><th>测试结果</th><th>MES 状态</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="report in reports" :key="report.id">
              <td>
                <span class="sn-primary">{{ report.report_no }}</span>
                <span class="sn-secondary">{{ report.station }} · {{ report.operator }}</span>
              </td>
              <td>
                <span class="sn-primary">{{ report.sn }}</span>
                <span class="sn-secondary">{{ report.product_model }}</span>
              </td>
              <td>
                {{ report.script_name }}
                <span class="sn-secondary">版本 v{{ report.script_version }}</span>
              </td>
              <td>
                {{ formatTime(report.finished_at) }}
                <span class="sn-secondary">{{ formatDuration(report.duration_ms) }}</span>
              </td>
              <td>
                <StatusBadge :status="report.status" />
                <span class="sn-secondary">{{ report.summary.passed }}/{{ report.summary.total }} 项通过</span>
              </td>
              <td>
                <StatusBadge :status="report.mes_status" />
                <span class="sn-secondary">{{ mesStatusText(report.mes_status) }} · {{ report.mes_attempts }} 次</span>
              </td>
              <td>
                <div class="table-actions">
                  <button class="btn btn-small btn-secondary" @click="openReport(report.id)">详情</button>
                  <button
                    v-if="session.user?.role === 'admin' && report.mes_status !== 'SUCCESS'"
                    class="btn btn-small btn-ghost"
                    :disabled="uploading === report.id"
                    @click="upload(report.id)"
                  >上传</button>
                  <button class="text-button" @click="download(report.id)">下载</button>
                </div>
              </td>
            </tr>
            <tr v-if="!reports.length"><td colspan="7" class="empty-row">未找到符合条件的报告</td></tr>
          </tbody>
        </table>
      </div>
      <div class="table-footer">共 {{ total }} 份报告{{ total > reports.length ? `，当前显示前 ${reports.length} 份` : "" }}</div>
    </article>
  </div>
</template>

<style scoped>
/* 筛选条：贴卡片顶部，字段底对齐；SN 搜索框弹性占宽 */
.report-filters { display: flex; align-items: flex-end; gap: 12px; padding: 14px 18px; border-bottom: 1px solid var(--border); }
.report-filters .field { min-width: 160px; }
.report-filters .search-field { flex: 1; max-width: 320px; }
</style>
