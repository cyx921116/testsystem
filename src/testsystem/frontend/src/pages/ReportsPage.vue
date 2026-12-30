<script setup lang="ts">
/**
 * 报告中心：按 SN / 结果 / MES 状态 / 型号 / 工位 / 日期筛选，分页查看，导出 CSV，手动上传 MES。
 * 管理员可删除报告：先进回收站（可恢复），在回收站里才能彻底删除。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { api, apiDownload } from "../lib/api";
import { formatDuration, formatTime, mesStatusText } from "../lib/format";
import type { ReportFilters, ReportListResponse, ReportSummary } from "../lib/types";
import Pager from "../components/Pager.vue";
import StatusBadge from "../components/StatusBadge.vue";
import { confirmDialog } from "../stores/confirm";
import { data, loadMasterData } from "../stores/data";
import { openReport } from "../stores/modals";
import { hasFeature, session } from "../stores/session";
import { toast, toastOnce } from "../stores/toast";

const isAdmin = computed(() => session.user?.role === "admin");
const PAGE_SIZE = 50;

type ReportView = "active" | "trash";
const view = ref<ReportView>("active");
const filters = reactive<ReportFilters>({
  sn: "", status: "", mes_status: "", product_model: "", station: "", date_from: "", date_to: "",
});
const reports = ref<ReportSummary[]>([]);
const total = ref(0);
const trashTotal = ref(0);
const trashRevision = ref("");
const page = ref(0);
const loading = ref(false);
const uploading = reactive(new Set<string>());
/** 行操作进行中的报告 id：同一行避免重复点击 */
const busyId = ref("");
// 请求序号：快速翻页/改筛选时，迟到的旧响应不得覆盖当前列表
let loadSeq = 0;

const hasFilters = computed(() => Object.values(filters).some((value) => value.trim()));

/** 当前筛选条件 → 查询参数（列表与 CSV 导出共用同一组条件）。 */
function queryParams(): URLSearchParams {
  const params = new URLSearchParams();
  (Object.keys(filters) as (keyof ReportFilters)[]).forEach((key) => {
    const value = filters[key].trim();
    if (value) params.set(key, value);
  });
  return params;
}

const csvUrl = computed(() => `/api/reports/export.csv?${queryParams()}`);

function datesValid(): boolean {
  if (filters.date_from && filters.date_to && filters.date_from > filters.date_to) {
    toast("开始日期不能晚于结束日期", "error");
    return false;
  }
  return true;
}

async function loadReports() {
  if (!datesValid()) return;
  const seq = ++loadSeq;
  const params = queryParams();
  if (view.value === "trash") params.set("deleted", "true");
  if (view.value === "trash" && !hasFilters.value) params.set("include_revision", "true");
  trashRevision.value = "";
  params.set("limit", String(PAGE_SIZE));
  params.set("offset", String(page.value * PAGE_SIZE));
  loading.value = true;
  try {
    const result = await api<ReportListResponse>(`/api/reports?${params}`);
    if (seq !== loadSeq) return;
    // 删掉/恢复掉本页最后一条后页码可能越界：退回到最后一页重取
    if (!result.items.length && result.total && page.value > 0) {
      page.value = Math.floor((result.total - 1) / PAGE_SIZE);
      await loadReports();
      return;
    }
    reports.value = result.items;
    trashRevision.value = result.trash_revision || "";
    if (trashRevision.value) trashTotal.value = result.total;
    total.value = result.total;
  } catch (error) {
    if (seq !== loadSeq) return;
    toastOnce("reports-load", (error as Error).message, "error");
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
  if (isAdmin.value && !trashRevision.value) {
    try {
      const trash = await api<ReportListResponse>("/api/reports?deleted=true&limit=1");
      if (seq === loadSeq) trashTotal.value = trash.total;
    } catch {
      // 回收站数量只是角标，取不到不影响列表
    }
  }
}

function search() {
  page.value = 0;
  void loadReports();
}

function resetFilters() {
  Object.assign(filters, { sn: "", status: "", mes_status: "", product_model: "", station: "", date_from: "", date_to: "" });
  search();
}

function switchView(next: ReportView) {
  if (view.value === next || !datesValid()) return;
  view.value = next;
  page.value = 0;
  reports.value = [];
  total.value = 0;
  void loadReports();
}

// 型号/工位候选：主数据里的编号 + 当前列表里出现过的值（报告里的型号可能是主数据之外的文本）
function optionsFrom(master: string[], seen: string[], current: string): string[] {
  return Array.from(new Set([...master, ...seen, current].filter(Boolean))).sort();
}
const modelOptions = computed(() =>
  optionsFrom(data.master.products.map((item) => item.code), reports.value.map((item) => item.product_model), filters.product_model));
const stationOptions = computed(() =>
  optionsFrom(data.master.stations.map((item) => item.code), reports.value.map((item) => item.station), filters.station));

// ---------- 行操作 ----------

/** 上传/重试上传报告到 MES。 */
async function upload(report: ReportSummary) {
  if (uploading.has(report.id)) return;
  uploading.add(report.id);
  try {
    await api(`/api/reports/${report.id}/upload`, { method: "POST" });
    toast("报告已成功上传 MES", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    uploading.delete(report.id);
    await loadReports();
  }
}

async function download(report: ReportSummary) {
  try {
    await apiDownload(`/api/reports/${report.id}/download`, `${report.report_no}.json`);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function exportCsv() {
  try {
    await apiDownload(csvUrl.value);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 发请求 → 提示 → 刷新列表；busyId 挡住同一行的重复点击。 */
async function runRowAction(report: ReportSummary, url: string, method: "POST" | "DELETE") {
  if (busyId.value) return;
  busyId.value = report.id;
  try {
    toast((await api<{ message: string }>(url, { method })).message, "success");
    await loadReports();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    busyId.value = "";
  }
}

/** 删除报告 → 进回收站（二次确认）。 */
async function removeReport(report: ReportSummary) {
  const ok = await confirmDialog({
    title: "删除测试报告",
    message: `将报告 ${report.report_no}（SN：${report.sn}）移入回收站。删除后这份报告不再计入复测次数与看板统计；`
      + `${report.mes_status === "SUCCESS" ? "已上传到 MES 的数据不会被删除。" : ""}可以在「回收站」里恢复或彻底删除。`,
    confirmLabel: "移入回收站",
    danger: true,
  });
  if (ok) await runRowAction(report, `/api/reports/${report.id}`, "DELETE");
}

function restore(report: ReportSummary) {
  return runRowAction(report, `/api/reports/${report.id}/restore`, "POST");
}

/** 彻底删除回收站里的报告（二次确认，不可恢复）。 */
async function purgeReport(report: ReportSummary) {
  const ok = await confirmDialog({
    title: "彻底删除测试报告",
    message: `彻底删除报告 ${report.report_no}（SN：${report.sn}）及其逐项测试结果。此操作无法恢复。`,
    confirmLabel: "彻底删除",
    danger: true,
  });
  if (ok) await runRowAction(report, `/api/reports/${report.id}/purge`, "DELETE");
}

async function emptyTrash() {
  const count = total.value;
  const revision = trashRevision.value;
  if (!count || !revision || hasFilters.value || loading.value || busyId.value) return;
  const ok = await confirmDialog({
    title: "清空回收站",
    message: `彻底删除回收站里的全部 ${count} 份报告。此操作无法恢复。`,
    confirmLabel: "清空回收站",
    danger: true,
  });
  if (!ok || busyId.value) return;
  busyId.value = "all";
  try {
    const url = `/api/reports/empty-trash?expected_count=${count}&expected_revision=${revision}`;
    toast((await api<{ message: string }>(url, { method: "POST" })).message, "success");
    page.value = 0;
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    busyId.value = "";
    await loadReports();
  }
}

/** 执行台跑完测试或报告弹窗里做了删除/恢复时刷新列表。 */
watch(() => data.reportsVersion, () => loadReports());

// ---------- 从地址栏带入筛选条件（执行台「查失败报告」等入口直达） ----------
const route = useRoute();
/** 下拉类筛选只认这些值；不认识的当作没填，免得地址栏里随手拼的词被原样发给接口 */
const QUERY_CHOICES: Partial<Record<keyof ReportFilters, readonly string[]>> = {
  status: ["PASS", "FAIL"],
  mes_status: ["PENDING", "UPLOADING", "SUCCESS", "FAILED"],
};

function filtersFromQuery(): ReportFilters {
  const next: ReportFilters = {
    sn: "", status: "", mes_status: "", product_model: "", station: "", date_from: "", date_to: "",
  };
  (Object.keys(next) as (keyof ReportFilters)[]).forEach((key) => {
    const raw = route.query[key];
    if (typeof raw !== "string") return;
    const value = raw.trim().slice(0, 64);
    const choices = QUERY_CHOICES[key];
    if (choices ? !choices.includes(value) : !value) return;
    if (key.startsWith("date_") && !/^\d{4}-\d{2}-\d{2}$/.test(value)) return;
    next[key] = value;
  });
  return next;
}

onMounted(() => {
  Object.assign(filters, filtersFromQuery());
  void loadReports();
  void loadMasterData();
});

// 页面开着时地址栏参数变了（浏览器前进/后退到带条件的地址）：套用新的条件重新查。
// 离开本页的那次路由变化不处理——组件马上卸载，没必要再发一次列表请求
// （navItems 生成的路由没有 name，只能按 path 判断）
watch(() => route.query, () => {
  if (route.path !== "/reports") return;
  Object.assign(filters, filtersFromQuery());
  search();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>测试报告中心</h2>
        <p>每次测试各有一份报告，保留测试快照与完整 MES 上传记录；管理员删除的报告先进回收站。</p>
      </div>
      <div class="toolbar-actions">
        <button v-if="view === 'active'" type="button" class="btn btn-secondary" @click="exportCsv">导出 CSV</button>
        <button
          v-if="isAdmin && view === 'trash' && trashTotal"
          class="btn btn-danger-ghost"
          type="button"
          :disabled="!!busyId || hasFilters || loading || !total || !trashRevision"
          :title="hasFilters ? '清除筛选条件后才能清空整个回收站' : undefined"
          @click="emptyTrash"
        >清空回收站</button>
      </div>
    </div>

    <div v-if="isAdmin" class="section-tabs" role="tablist">
      <button role="tab" type="button" :aria-selected="view === 'active'" :class="{ active: view === 'active' }" @click="switchView('active')">报告列表</button>
      <button role="tab" type="button" :aria-selected="view === 'trash'" :class="{ active: view === 'trash' }" @click="switchView('trash')">
        回收站<span v-if="trashTotal" class="count-badge">{{ trashTotal }}</span>
      </button>
    </div>

    <article class="card">
      <!-- 筛选条：条件 + 查询；右侧是当前结果数 -->
      <form class="report-filters" @submit.prevent="search">
        <div class="filter-bar">
          <div class="field wide">
            <label for="report-sn">SN 搜索</label>
            <input id="report-sn" v-model="filters.sn" placeholder="输入完整或部分 SN" spellcheck="false">
          </div>
          <div class="field">
            <label for="report-status">测试结果</label>
            <select id="report-status" v-model="filters.status">
              <option value="">全部结果</option>
              <option value="PASS">PASS</option>
              <option value="FAIL">FAIL</option>
            </select>
          </div>
          <div class="field">
            <label for="report-mes">MES 状态</label>
            <select id="report-mes" v-model="filters.mes_status">
              <option value="">全部状态</option>
              <option value="PENDING">待上传</option>
              <option value="SUCCESS">上传成功</option>
              <option value="FAILED">上传失败</option>
            </select>
          </div>
          <div class="field">
            <label for="report-model">产品型号</label>
            <select id="report-model" v-model="filters.product_model">
              <option value="">全部型号</option>
              <option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option>
            </select>
          </div>
          <div class="field">
            <label for="report-station">工位</label>
            <select id="report-station" v-model="filters.station">
              <option value="">全部工位</option>
              <option v-for="station in stationOptions" :key="station" :value="station">{{ station }}</option>
            </select>
          </div>
          <div class="field date-field">
            <label for="report-from">开始日期</label>
            <input id="report-from" v-model="filters.date_from" type="date">
          </div>
          <div class="field date-field">
            <label for="report-to">结束日期</label>
            <input id="report-to" v-model="filters.date_to" type="date">
          </div>
          <button class="btn btn-secondary" type="submit">查询</button>
          <button v-if="hasFilters" class="btn btn-ghost" type="button" @click="resetFilters">清空条件</button>
          <div class="spacer" />
          <b>{{ loading ? "查询中…" : `共 ${total} 份` }}</b>
        </div>
      </form>

      <div class="table-wrap">
        <table v-if="reports.length || loading" class="data-table">
          <thead>
            <tr v-if="view === 'active'">
              <th>报告编号</th><th>SN / 产品型号</th><th>测试流程</th><th>完成时间</th><th>测试结果</th><th>MES 状态</th><th>操作</th>
            </tr>
            <tr v-else>
              <th>报告编号</th><th>SN / 产品型号</th><th>测试流程</th><th>完成时间</th><th>测试结果</th><th>删除信息</th><th>操作</th>
            </tr>
          </thead>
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
                <span class="num">{{ formatTime(report.finished_at) }}</span>
                <span class="sn-secondary">{{ formatDuration(report.duration_ms) }}</span>
              </td>
              <td>
                <StatusBadge :status="report.status" />
                <span class="sn-secondary">{{ report.summary.passed }}/{{ report.summary.total }} 项通过<template v-if="report.summary.skipped"> · 屏蔽 {{ report.summary.skipped }} 项</template></span>
              </td>
              <td v-if="view === 'active'">
                <StatusBadge :status="report.mes_status" />
                <span class="sn-secondary">{{ mesStatusText(report.mes_status) }} · {{ report.mes_attempts }} 次</span>
              </td>
              <td v-else>
                <span class="sn-primary">{{ report.deleted_by || "—" }}</span>
                <span class="sn-secondary">{{ formatTime(report.deleted_at) }}</span>
              </td>
              <td>
                <div class="table-actions">
                  <button class="btn btn-small btn-secondary" @click="openReport(report.id)">详情</button>
                  <button v-if="view === 'active'" class="text-button" @click="download(report)">下载</button>
                  <button
                    v-if="view === 'active' && hasFeature('mes') && report.mes_status !== 'SUCCESS'"
                    class="text-button"
                    :disabled="uploading.has(report.id) || report.mes_status === 'UPLOADING' || busyId === report.id"
                    @click="upload(report)"
                  >{{ uploading.has(report.id) || report.mes_status === 'UPLOADING' ? "上传中…" : "上传" }}</button>
                  <button
                    v-if="view === 'trash'"
                    class="text-button"
                    :disabled="!!busyId"
                    @click="restore(report)"
                  >{{ busyId === report.id ? "处理中…" : "恢复" }}</button>
                  <button
                    v-if="isAdmin"
                    class="text-button danger"
                    :disabled="!!busyId || uploading.has(report.id) || report.mes_status === 'UPLOADING'"
                    @click="view === 'trash' ? purgeReport(report) : removeReport(report)"
                  >{{ view === "trash" ? "彻底删除" : "删除" }}</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-if="loading && !reports.length" class="skeleton">正在读取报告…</div>
        <div v-else-if="!reports.length" class="empty-state">
          <b>{{ view === "trash" && !hasFilters ? "回收站是空的" : "没有符合条件的报告" }}</b>
          {{ view === "trash" ? "删除的报告会先放在这里，可以随时恢复" : "换一组筛选条件，或清空条件后再查" }}
        </div>
      </div>
      <div class="table-footer">
        <span v-if="view === 'trash'">回收站里的报告可以恢复；彻底删除后无法找回，操作人会记在操作日志里。</span>
        <span v-else-if="isAdmin">删除的报告进入回收站，不再计入复测次数；已上传到 MES 的数据不受影响。</span>
        <span v-else>如需删除报告，请联系管理员。</span>
        <Pager :page="page" :page-size="PAGE_SIZE" :total="total" @change="(next) => { page = next; loadReports(); }" />
      </div>
    </article>
  </div>
</template>

<style scoped>
.report-filters { padding: 14px 18px; border-bottom: 1px solid var(--border); }
.report-filters .date-field { flex: 0 0 150px; }
.section-tabs .count-badge { margin-left: 6px; vertical-align: 1px; }
@media (max-width: 720px) {
  .report-filters { padding: 12px 14px; }
  .report-filters .date-field { flex: 1 1 100%; }
}
</style>
