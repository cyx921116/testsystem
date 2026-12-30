<script setup lang="ts">
/**
 * SN 追溯：一颗 SN 的扫码、测试、烧录、老化、维修、调试全过程。
 * 左边是按时间倒序的时间线，右边是各类明细；云端不选站点时每个站点各出一块。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { mesStatusText } from "../../lib/format";
import { REPAIR_RESULT_TEXT, statusText } from "../format";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import type { Trace, TraceEntry, TraceSite } from "../types";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";
import RecordTable, { type RecordColumn } from "../components/RecordTable.vue";

const route = useRoute();
const router = useRouter();
const HISTORY_KEY = "pilot.hub.traceHistory";

const sn = ref(String(route.query.sn || "").trim());
const result = ref<Trace | null>(null);
const searching = ref(false);
const error = ref("");
const searchedAt = ref(0);
const tab = ref("tests");
const history = ref<string[]>(readHistory());

function readHistory(): string[] {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]");
    return Array.isArray(parsed) ? parsed.filter((item) => typeof item === "string").slice(0, 8) : [];
  } catch {
    return [];
  }
}

function remember(value: string) {
  history.value = [value, ...history.value.filter((item) => item !== value)].slice(0, 8);
  try {
    window.localStorage.setItem(HISTORY_KEY, JSON.stringify(history.value));
  } catch {
    // 存不进去就只在本次会话里留着
  }
}

let searchSeq = 0;
let disposed = false;
onUnmounted(() => { disposed = true; });

async function search(number = sn.value) {
  const target = number.trim();
  if (!target) return;
  const seq = ++searchSeq;
  sn.value = target;
  searching.value = true;
  error.value = "";
  tab.value = "tests";
  try {
    const data = await api<Trace>(`/api/hub/sn/${encodeURIComponent(target)}${buildQuery({ site: siteParam() })}`);
    if (disposed || seq !== searchSeq || route.path !== "/trace") return;
    result.value = data;
    searchedAt.value = Date.now();
    remember(target);
    void router.replace({ path: route.path, query: { ...route.query, sn: target } });
  } catch (failure) {
    if (disposed || seq !== searchSeq || route.path !== "/trace") return;
    result.value = null;
    error.value = (failure as Error).message || "查询失败";
  } finally {
    if (!disposed && seq === searchSeq) searching.value = false;
  }
}

onMounted(() => { if (sn.value) void search(); });
// 云端换了站点：当前这个 SN 重新查一遍
watch(() => hubConsole.site, () => { if (sn.value) void search(); });

const siteName = (code: string) => (code ? hubConsole.sites.find((item) => item.code === code)?.name || code : "");

// ---------- 时间线 ----------

const TYPE_TEXT: Record<string, string> = {
  test: "测试", repair: "维修", scan: "扫码", flash: "烧录", aging: "老化", debug: "调试", mes: "MES",
};
const TYPE_ICON: Record<string, string> = {
  test: "check-circle", repair: "wrench", scan: "search", flash: "chip", aging: "clock", debug: "trend-items", mes: "cloud-up",
};
const TYPE_TONE: Record<string, string> = {
  test: "var(--c-cyan)", repair: "var(--c-amber)", scan: "var(--c-blue)", flash: "var(--c-violet)", aging: "var(--c-green)", debug: "var(--text-3)", mes: "var(--c-blue)",
};

function toneOf(entry: TraceEntry): string {
  if (entry.type === "test" || entry.type === "scan" || entry.type === "flash" || entry.type === "aging") {
    return /FAIL|ERROR|BLOCKED|DENIED/i.test(entry.status) ? "bad" : /PASS|OK|ALLOWED|SUCCESS/i.test(entry.status) ? "good" : "";
  }
  if (entry.type === "repair") return entry.status === "SCRAP" ? "bad" : entry.status === "FIXED" ? "good" : "";
  return "";
}

/** 时间线上的结果标签：维修用“已修复 / 报废 / 处理中”，其余按状态代码翻译 */
function labelOf(entry: TraceEntry): string {
  return entry.type === "repair" ? REPAIR_RESULT_TEXT[entry.status] ?? statusText(entry.status) : statusText(entry.status);
}

// ---------- 明细表的列 ----------

const time = (key: string, label = "时间"): RecordColumn => ({ key, label, kind: "time" });
const text = (key: string, label: string): RecordColumn => ({ key, label });
const badge = (key: string, label: string, format?: (value: unknown) => string): RecordColumn => ({ key, label, kind: "badge", format });
const code = (value: unknown) => statusText(typeof value === "string" ? value : "");

function liveTests(site: TraceSite) {
  return (site.tests || []).filter((row) => !row.deleted);
}
function liveRepairs(site: TraceSite) {
  return (site.repairs || []).filter((row) => row?.deleted !== true);
}
function testsTabLabel(site: TraceSite): string {
  const list = liveTests(site);
  const extra = (site as TraceSite & { tests_total?: number }).tests_total ?? (site.summary as { tests_total?: number }).tests_total;
  if (typeof extra === "number" && Number.isFinite(extra) && extra > list.length) return `测试（最近 ${list.length} / 共 ${extra} 次）`;
  return `测试（${list.length}）`;
}

const TABS: { key: string; label: (site: TraceSite) => string; columns: RecordColumn[] }[] = [
  { key: "tests", label: testsTabLabel, columns: [
    time("started_at", "开始时间"), text("station_name", "工站"), text("flow_name", "流程"), text("flow_version", "版本"),
    badge("status", "结果", code), { key: "duration_ms", label: "耗时", kind: "ms" }, badge("mes_status", "MES", (value) => mesStatusText(typeof value === "string" ? value : undefined)), text("report_no", "报告号"),
  ] },
  { key: "failed_items", label: (site) => `失败项（${site.failed_items.length}）`, columns: [
    text("item_name", "测试项"), badge("status", "结果", code), text("expected", "期望"), text("actual", "实际"), text("message", "信息"), text("attempts", "尝试"),
  ] },
  { key: "repairs", label: (site) => `维修（${liveRepairs(site).length}）`, columns: [
    time("created_at", "登记时间"), text("defect_name", "不良代码"), text("phenomenon", "现象"), text("cause", "原因"), text("action", "措施"),
    text("parts", "更换物料"), text("operator", "维修人"), badge("result", "结果", (value) => (typeof value === "string" ? REPAIR_RESULT_TEXT[value] : undefined) ?? code(value)), text("minutes", "工时(分)"),
  ] },
  { key: "scans", label: (site) => `扫码（${site.scans.length}）`, columns: [] },
  { key: "flash", label: (site) => `烧录（${site.flash.records.length + site.flash.jobs.length}）`, columns: [] },
  { key: "aging", label: (site) => `老化（${site.aging.units.length + site.aging.cycles.length}）`, columns: [] },
  { key: "debug_runs", label: (site) => `调试（${site.debug_runs.length}）`, columns: [] },
];

function rowsOf(site: TraceSite, key: string): Record<string, unknown>[] {
  switch (key) {
    case "tests": return liveTests(site);
    case "failed_items": return site.failed_items;
    case "repairs": return liveRepairs(site);
    case "scans": return site.scans;
    case "flash": return [...site.flash.records, ...site.flash.jobs].sort((left, right) => String(right.finished_at ?? right.started_at ?? "").localeCompare(String(left.finished_at ?? left.started_at ?? "")));
    case "aging": return [...site.aging.units, ...site.aging.cycles];
    default: return site.debug_runs;
  }
}

/** 概况里的一组数字 */
const summaryOf = (site: TraceSite) => [
  { label: "测试", value: String(site.summary.tests) },
  { label: "首测", value: site.summary.first_pass ? "通过" : "失败", tone: site.summary.first_pass ? "good" : "bad" },
  { label: "返修", value: site.summary.rework ? "是" : "否" },
  { label: "复测结果", value: site.summary.fixed ? "已修复" : site.summary.rework ? "未修复" : "—", tone: site.summary.fixed ? "good" : site.summary.rework ? "bad" : "" },
  { label: "扫码 / 拦截", value: `${site.summary.scans} / ${site.summary.scans_blocked}` },
  { label: "烧录 / 失败", value: `${site.summary.flash} / ${site.summary.flash_failed}` },
  { label: "老化台数 / 轮次", value: `${site.summary.aging_units} / ${site.summary.aging_cycles}` },
  { label: "维修登记", value: site.summary.repairs ? `${site.summary.repairs} · ${REPAIR_RESULT_TEXT[site.summary.repair_result] || site.summary.repair_result}` : "无" },
  { label: "调试运行", value: String(site.summary.debug_runs) },
];

const currentTab = computed(() => TABS.find((item) => item.key === tab.value) ?? TABS[0]);
const sites = computed(() => result.value?.sites ?? []);
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <span v-if="result" class="stamp"><i />查询于 {{ new Date(searchedAt).toLocaleTimeString("zh-CN", { hour12: false }) }}</span>
        <span v-else>输入完整的 SN（不支持模糊匹配）</span>
      </div>
      <form class="toolbar-actions" @submit.prevent="search()">
        <input v-model="sn" class="input sn-input" aria-label="SN" placeholder="输入 SN 后回车" autocapitalize="off" spellcheck="false" />
        <button class="btn btn-primary btn-small" type="submit" :disabled="searching || !sn.trim()"><Icon name="search" />{{ searching ? "查询中…" : "追溯" }}</button>
      </form>
    </div>

    <div v-if="history.length && !result" class="history">
      <span class="panel-note">最近查过：</span>
      <button v-for="item in history" :key="item" class="history-item mono" type="button" @click="search(item)">{{ item }}</button>
    </div>

    <div v-if="error" class="notice danger" role="alert">
      {{ error }}
      <button v-if="sn" class="text-button" type="button" @click="search()">重试</button>
    </div>

    <div v-else-if="!result && !searching" class="panel state-hint">
      <div class="panel-state state-empty">
        <b>查一颗 SN 的全过程</b>
        <span>这颗 SN 在哪个工站测过、哪一项失败、烧没烧录、老化了几轮、修过什么，按时间排开。</span>
      </div>
    </div>

    <div v-for="site in sites" :key="site.site || '_'" class="site-block">
      <div class="site-head">
        <span class="site-title mono">{{ result?.sn }}</span>
        <template v-if="site.product_model"><span class="site-chip">{{ site.product_model }}<template v-if="site.product_name"> · {{ site.product_name }}</template></span></template>
        <span v-if="site.site" class="site-chip">站点：{{ siteName(site.site) }}</span>
        <span class="site-chip" :class="site.summary.first_pass ? 'good' : 'bad'">{{ site.summary.first_pass ? "首测通过" : site.summary.first_status ? "首测失败" : "没有测试记录" }}</span>
        <span v-if="site.summary.rework" class="site-chip">{{ site.summary.fixed ? "返修后通过" : "返修未通过" }}</span>
      </div>
      <div class="summary-strip">
        <span v-for="item in summaryOf(site)" :key="item.label" class="summary-item">{{ item.label }}<b class="num" :class="item.tone">{{ item.value }}</b></span>
      </div>

      <div class="grid">
        <Panel class="span-5" eyebrow="TIMELINE" title="全过程时间线" :pad="false">
          <ol v-if="site.timeline.length" class="timeline">
            <li v-for="(entry, index) in site.timeline" :key="index" class="event" :class="[toneOf(entry), { deleted: entry.deleted }]" :style="{ '--tone': TYPE_TONE[entry.type] || 'var(--text-3)' }">
              <span class="event-dot"><Icon :name="TYPE_ICON[entry.type] || 'info'" /></span>
              <div class="event-body">
                <div class="event-head">
                  <b>{{ entry.title || TYPE_TEXT[entry.type] || entry.type }}</b>
                  <span class="event-type">{{ TYPE_TEXT[entry.type] || entry.type }}</span>
                  <span v-if="entry.status" class="badge" :class="toneOf(entry) === 'bad' ? 'badge-fail' : toneOf(entry) === 'good' ? 'badge-pass' : 'badge-pending'">{{ labelOf(entry) }}</span>
                  <span v-if="entry.deleted" class="badge badge-warning">已删除</span>
                </div>
                <div class="event-detail">{{ entry.detail }}</div>
                <div class="event-meta">
                  <span>{{ entry.at ? new Date(entry.at).toLocaleString("zh-CN", { hour12: false }) : "—" }}</span>
                  <span v-if="entry.station_code">{{ entry.station_code }}</span>
                  <span v-if="entry.mes_status">MES {{ mesStatusText(entry.mes_status) }}</span>
                </div>
              </div>
            </li>
          </ol>
          <div v-else class="panel-state state-empty"><b>没有记录</b></div>
        </Panel>

        <Panel class="span-7" eyebrow="DETAILS" :title="currentTab.label(site)" :pad="false">
          <template #tools>
            <div class="seg">
              <button v-for="item in TABS" :key="item.key" type="button" :class="{ active: tab === item.key }" @click="tab = item.key">{{ item.label(site) }}</button>
            </div>
          </template>
          <div class="scroll-big">
            <RecordTable :rows="rowsOf(site, currentTab.key)" :columns="currentTab.columns" empty="这一类没有记录" />
          </div>
        </Panel>
      </div>
    </div>
  </div>
</template>

<style scoped>
.sn-input { width: 280px; max-width: 100%; flex: 1 1 200px; height: 30px; }
.history { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
.history-item { height: 26px; padding: 0 10px; border: 1px solid var(--border); border-radius: 999px; color: var(--text-2); font-size: 12px; }
.history-item:hover { border-color: var(--primary-border); color: var(--primary-strong); }
.state-hint { margin-top: 24px; }
.site-block + .site-block { margin-top: 20px; }
.site-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.site-title { color: var(--text); font-size: 22px; font-weight: 700; letter-spacing: .02em; }
.site-chip { padding: 3px 10px; border: 1px solid var(--border); border-radius: 999px; color: var(--text-2); font-size: 12.5px; }
.site-chip.good { border-color: color-mix(in srgb, var(--pass) 45%, transparent); background: var(--pass-soft); color: var(--pass); }
.site-chip.bad { border-color: color-mix(in srgb, var(--fail) 45%, transparent); background: var(--fail-soft); color: var(--fail); }
.summary-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: 1px;
  margin-bottom: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--border);
  overflow: hidden;
}
.summary-item { display: flex; flex-direction: column; gap: 2px; padding: 9px 12px; background: var(--panel-bg); color: var(--text-3); font-size: 12px; }
.summary-item b { color: var(--text); font-size: 16px; font-weight: 600; }
b.good { color: var(--pass) !important; }
b.bad { color: var(--fail) !important; }
.timeline { margin: 0; padding: 6px 0; list-style: none; }
.event { position: relative; display: grid; grid-template-columns: 28px minmax(0, 1fr); gap: 10px; padding: 8px 14px; }
.event::before { content: ""; position: absolute; top: 0; bottom: 0; left: 27px; width: 1px; background: var(--border); }
.event:first-child::before { top: 16px; }
.event:last-child::before { bottom: calc(100% - 16px); }
.event-dot {
  position: relative;
  z-index: 1;
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border: 1px solid var(--tone);
  border-radius: 50%;
  background: var(--surface);
  color: var(--tone);
}
.event-dot svg { width: 14px; height: 14px; }
.event.bad .event-dot { border-color: var(--fail); color: var(--fail); }
.event.good .event-dot { border-color: var(--pass); color: var(--pass); box-shadow: 0 0 0 3px var(--pass-soft); }
.event.deleted { opacity: .6; }
.event-body { min-width: 0; padding: 3px 0 10px; }
.event-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.event-head b { color: var(--text); font-size: 13.5px; font-weight: 600; }
.event-type { padding: 0 6px; border: 1px solid var(--tone); border-radius: 3px; color: var(--tone); font-size: 10.5px; }
.event-detail { margin-top: 2px; color: var(--text-2); font-size: 12.5px; line-height: 1.55; overflow-wrap: anywhere; }
.event-meta { display: flex; flex-wrap: wrap; gap: 2px 12px; color: var(--text-4); font-size: 11.5px; }
.panel .seg { flex-wrap: wrap; }
.scroll-big { max-height: 560px; overflow: auto; }
</style>
