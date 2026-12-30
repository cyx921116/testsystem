<script setup lang="ts">
/**
 * 测试报告：全部终端上传的报告——筛选、详情、下载、登记维修；管理员另有回收站（恢复 / 彻底删除 / 清空）。
 * 默认每 10 秒自动刷新（挂着看新报告），可以暂停。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { mesStatusText } from "../../lib/format";
import { confirmDialog } from "../../stores/confirm";
import { hasFeature, session } from "../../stores/session";
import { toast } from "../../stores/toast";
import { fmtMs, fmtTime } from "../format";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions, loadOptions } from "../stores/options";
import type { HubReport } from "../types";
import HubReportModal from "../components/HubReportModal.vue";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";
import Stamp from "../components/Stamp.vue";

const LIMIT = 50;
const MES_BADGE: Record<string, string> = { SUCCESS: "badge-pass", FAILED: "badge-fail", UPLOADING: "badge-running", PENDING: "badge-pending" };

type FilterKey = "sn" | "status" | "mes_status" | "product_model" | "station" | "date_from" | "date_to";
const FILTER_KEYS: FilterKey[] = ["sn", "status", "mes_status", "product_model", "station", "date_from", "date_to"];
const QUERY_FILTER_KEYS = [...FILTER_KEYS, "product"];
const QUERY_CHOICES: Partial<Record<FilterKey, readonly string[]>> = {
  status: ["PASS", "FAIL"],
  mes_status: ["PENDING", "UPLOADING", "SUCCESS", "FAILED"],
};

function readQueryString(query: Record<string, unknown>, key: string): string {
  const raw = query[key];
  if (typeof raw === "string") return raw.trim().slice(0, 64);
  if (Array.isArray(raw) && typeof raw[0] === "string") return raw[0].trim().slice(0, 64);
  return "";
}

function filtersFromQuery(query: Record<string, unknown>): Record<FilterKey, string> {
  const next: Record<FilterKey, string> = {
    sn: "", status: "", mes_status: "", product_model: "", station: "", date_from: "", date_to: "",
  };
  for (const key of FILTER_KEYS) {
    let value = readQueryString(query, key);
    if (key === "product_model" && !value) value = readQueryString(query, "product");
    const choices = QUERY_CHOICES[key];
    if (choices ? !choices.includes(value) : !value) continue;
    if (key.startsWith("date_") && !/^\d{4}-\d{2}-\d{2}$/.test(value)) continue;
    next[key] = value;
  }
  return next;
}

function hasQueryFilters(query: Record<string, unknown>): boolean {
  return QUERY_FILTER_KEYS.some((key) => readQueryString(query, key) !== "");
}

function cleanedQuery(query: Record<string, unknown>): Record<string, unknown> {
  const next: Record<string, unknown> = { ...query };
  for (const key of QUERY_FILTER_KEYS) next[key] = undefined;
  return next;
}

const route = useRoute();
const router = useRouter();
const view = ref<"active" | "trash">("active");
const filters = reactive(filtersFromQuery(route.query));
const page = ref(0);
const total = ref(0);
const items = ref<HubReport[]>([]);
const loading = ref(true);
const error = ref("");
const updatedAt = ref(0);
const auto = ref(true);
const isAdmin = computed(() => session.user?.role === "admin");
const hasFilters = computed(() => Object.values(filters).some(Boolean));
const clearing = ref(false);
const trashRevision = ref("");
const canEmpty = computed(() => isAdmin.value && !hubConsole.cloud && view.value === "trash"
  && total.value > 0 && !!trashRevision.value && !hasFilters.value && !loading.value && !error.value && !clearing.value);
const canRepair = computed(() => !hubConsole.cloud && hasFeature("reports"));
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);
const pages = computed(() => Math.max(1, Math.ceil(total.value / LIMIT)));
/** 这一页里通过 / 失败各多少（只统计当前筛选结果里已加载的这一页） */
const tally = computed(() => ({
  pass: items.value.filter((item) => item.status === "PASS").length,
  fail: items.value.filter((item) => item.status === "FAIL").length,
}));

let sequence = 0;
async function load(silent = false, allowRetry = true): Promise<void> {
  const ticket = ++sequence;
  const offsetPage = page.value;
  if (!silent) loading.value = true;
  try {
    const result = await api<{ total: number; items: HubReport[]; trash_revision?: string }>(`/api/reports${buildQuery({
      include_revision: view.value === "trash" && !hubConsole.cloud && !hasFilters.value ? "true" : "",
      ...filters, deleted: view.value === "trash" ? "true" : "", site: siteParam(), limit: LIMIT, offset: offsetPage * LIMIT,
    })}`);
    if (ticket !== sequence) return;
    if (!result.items.length && result.total > 0) {
      const target = Math.max(0, Math.ceil(result.total / LIMIT) - 1);
      items.value = [];
      total.value = result.total;
      trashRevision.value = result.trash_revision || "";
      if (target !== page.value) {
        page.value = target;
        schedule();
        return;
      }
      if (allowRetry) {
        await load(silent, false);
        return;
      }
    }
    items.value = result.items;
    trashRevision.value = result.trash_revision || "";
    total.value = result.total;
    error.value = "";
    updatedAt.value = Date.now();
  } catch (failure) {
    if (ticket !== sequence) return;
    error.value = (failure as Error).message;
  } finally {
    if (ticket === sequence) loading.value = false;
  }
}

let debounce = 0;
function schedule() {
  // 防抖窗口内也要拒绝上个站点/视图/筛选条件的响应。
  sequence++;
  loading.value = true;
  items.value = [];
  total.value = 0;
  window.clearTimeout(debounce);
  debounce = window.setTimeout(() => { void load(); }, 200);
}
/** 改筛选条件、切换回收站或换了站点：回到第一页再查；只是翻页时直接重新查 */
function resetAndLoad() {
  if (page.value !== 0) page.value = 0;
  else schedule();
}
watch(() => ({ ...filters }), resetAndLoad);
watch([view, () => hubConsole.site], resetAndLoad);
watch(page, schedule);

// 自动刷新：页面在后台时不刷（回来时立刻补刷一次）
function onResume() { if (!document.hidden && auto.value) void load(true); }
let timer = 0;
watch(auto, (enabled) => {
  window.clearInterval(timer);
  if (enabled) timer = window.setInterval(() => { if (!document.hidden) void load(true); }, 10000);
}, { immediate: true });
document.addEventListener("visibilitychange", onResume);
onBeforeUnmount(() => {
  sequence++;
  window.clearTimeout(debounce);
  window.clearInterval(timer);
  document.removeEventListener("visibilitychange", onResume);
});

void load();
void loadOptions(true);
// 从别的页面带着筛选条件进来（看板 SN / 全部报告链接等）：套用后把已消费参数清出地址栏
let cleaningQuery = false;
async function cleanConsumedQuery() {
  if (!hasQueryFilters(route.query)) return;
  cleaningQuery = true;
  try {
    await router.replace({ query: cleanedQuery(route.query) as typeof route.query });
  } finally {
    cleaningQuery = false;
  }
}
void cleanConsumedQuery();
watch(() => route.query, (query) => {
  if (route.path !== "/reports" || cleaningQuery || !hasQueryFilters(query as Record<string, unknown>)) return;
  Object.assign(filters, filtersFromQuery(query as Record<string, unknown>));
  void cleanConsumedQuery();
});

const modal = reactive<{ open: boolean; no: string; site: string; summary: Record<string, any> | null }>({
  open: false, no: "", site: "", summary: null,
});
function open(item: HubReport) {
  modal.no = item.report_no;
  modal.site = item.site;
  modal.summary = { ...item };
  modal.open = true;
}

function repair(item: HubReport) {
  void router.push({ path: "/repairs", query: { sn: item.sn, report: item.report_no } });
}

async function emptyTrash() {
  if (!canEmpty.value) return;
  const count = total.value;
  const revision = trashRevision.value;
  const ok = await confirmDialog({
    title: "清空回收站",
    message: `确定彻底删除回收站里的全部 ${count} 份报告吗？\n连同报告文件一起删除，不可恢复。`,
    confirmLabel: "全部彻底删除",
    danger: true,
  });
  if (!ok || !canEmpty.value) return;
  clearing.value = true;
  try {
    const url = `/api/reports/empty-trash?expected_count=${count}&expected_revision=${revision}`;
    const result = await api<{ message: string }>(url, { method: "POST" });
    toast(result.message, "success");
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    clearing.value = false;
    await load();
  }
}

const siteName = (code: string) => (code ? hubConsole.sites.find((item) => item.code === code)?.name || code : "");
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="auto ? 10 : 0" :paused="!auto" />
        <span>共 <b class="num">{{ total }}</b> 份<template v-if="view === 'active'"> · 本页通过 <b class="num pass">{{ tally.pass }}</b> · 失败 <b class="num fail">{{ tally.fail }}</b></template></span>
      </div>
      <div class="toolbar-actions">
        <div class="seg" role="group" aria-label="视图">
          <button type="button" :class="{ active: view === 'active' }" @click="view = 'active'">报告</button>
          <button v-if="isAdmin" type="button" :class="{ active: view === 'trash' }" @click="view = 'trash'">回收站</button>
        </div>
        <button class="btn btn-secondary btn-small" type="button" :class="{ active: auto }" :title="auto ? '暂停自动刷新' : '开启自动刷新（每 10 秒）'" @click="auto = !auto">
          <Icon :name="auto ? 'pause' : 'play'" />{{ auto ? "自动刷新中" : "已暂停" }}
        </button>
        <button v-if="isAdmin && !hubConsole.cloud && view === 'trash'" class="btn btn-danger-ghost btn-small"
          type="button" :disabled="!canEmpty" :title="hasFilters ? '清除筛选条件后才能清空整个回收站' : undefined"
          @click="emptyTrash"><Icon name="trash" />清空回收站</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-12" :eyebrow="view === 'trash' ? 'RECYCLE BIN' : 'REPORTS'" :title="view === 'trash' ? '回收站' : '测试报告'" :loading="loading" :error="error" :keep-content="!!items.length" @retry="load()" :pad="false">
        <template #tools>
          <div class="toolbar-actions">
            <input v-model="filters.sn" class="input" aria-label="SN" placeholder="SN（模糊）" />
            <select v-model="filters.status" class="input" aria-label="结果"><option value="">全部结果</option><option value="PASS">通过</option><option value="FAIL">失败</option></select>
            <select v-model="filters.mes_status" class="input" aria-label="MES 状态"><option value="">全部 MES 状态</option><option value="SUCCESS">上传成功</option><option value="FAILED">上传失败</option><option value="PENDING">待上传</option></select>
            <select v-model="filters.product_model" class="input" aria-label="产品"><option value="">全部产品</option><option v-for="item in hubOptions.products" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option></select>
            <select v-model="filters.station" class="input" aria-label="工站"><option value="">全部工站</option><option v-for="item in hubOptions.stations" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option></select>
            <input v-model="filters.date_from" class="input" type="date" aria-label="完成日期从" title="完成日期从" />
            <input v-model="filters.date_to" class="input" type="date" aria-label="完成日期到" title="完成日期到" />
          </div>
        </template>
        <div v-if="items.length" class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>完成时间</th><th>报告号</th><th>SN</th><th v-if="showSite">站点</th><th>产品</th><th>工站</th><th>流程</th><th>结果</th><th class="num">耗时</th><th>MES</th><th v-if="view === 'trash'">删除</th><th class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in items" :key="`${item.site}-${item.report_no}`" class="clickable" @click="open(item)">
                <td class="mono">{{ fmtTime(item.finished_at) }}</td>
                <td class="mono">{{ item.report_no }}</td>
                <td class="mono">{{ item.sn }}</td>
                <td v-if="showSite">{{ siteName(item.site) }}</td>
                <td>{{ item.product_model || "—" }}</td>
                <td>
                  <span class="cell-main">{{ item.station_code || item.station }}</span>
                  <span v-if="item.device_id" class="cell-sub mono" :title="item.device_id">终端 {{ item.device_id.slice(-8) }}</span>
                </td>
                <td><span class="cell-main">{{ item.script_name || "—" }}</span><span v-if="item.script_version" class="cell-sub">v{{ item.script_version }}</span></td>
                <td><span class="badge" :class="item.status === 'PASS' ? 'badge-pass' : 'badge-fail'">{{ item.status === "PASS" ? "通过" : "失败" }}</span></td>
                <td class="num">{{ fmtMs(item.duration_ms) }}</td>
                <td><span class="badge" :class="MES_BADGE[item.mes_status] || 'badge-pending'">{{ mesStatusText(item.mes_status) }}</span></td>
                <td v-if="view === 'trash'"><span class="cell-main">{{ item.deleted_by || "—" }}</span><span class="cell-sub mono">{{ fmtTime(item.deleted_at) }}</span></td>
                <td class="num actions" @click.stop>
                  <button class="text-button" type="button" @click="open(item)">查看</button>
                  <button v-if="canRepair && item.status === 'FAIL' && view === 'active'" class="text-button" type="button" @click="repair(item)">登记维修</button>
                </td>
              </tr>
            </tbody>
          </table>
          <div class="table-foot">
            <span>第 {{ page + 1 }} / {{ pages }} 页 · 每页 {{ LIMIT }} 条</span>
            <span class="pager">
              <button class="btn btn-secondary btn-small" type="button" :disabled="page <= 0" @click="page -= 1">上一页</button>
              <button class="btn btn-secondary btn-small" type="button" :disabled="page + 1 >= pages" @click="page += 1">下一页</button>
            </span>
          </div>
        </div>
        <div v-else class="panel-state state-empty">
          <b>{{ view === "trash" && !hasFilters ? "回收站是空的" : "没有符合条件的报告" }}</b>
          <span>{{ view === "trash" ? "删除的报告会先放在这里，可以恢复" : "换个筛选条件，或等终端完成测试后上传" }}</span>
        </div>
      </Panel>
    </div>

    <HubReportModal
      :open="modal.open" :report-no="modal.no" :site="modal.site" :is-admin="isAdmin" :can-repair="canRepair" :summary-item="modal.summary"
      @close="modal.open = false" @changed="load(true)"
    />
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.stat-meta b.pass { color: var(--pass); }
.stat-meta b.fail { color: var(--fail); }
.panel .toolbar-actions .input { height: 28px; font-size: 12px; }
td.actions { white-space: nowrap; }
.pager { display: inline-flex; gap: 6px; }
.btn.active { border-color: var(--primary-border); color: var(--primary-strong); }
</style>
