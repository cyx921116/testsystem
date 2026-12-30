<script setup lang="ts">
/**
 * 操作日志：终端上报的与控制台上的操作——次数、按操作 / 账号 / 工站、被拒绝的操作、趋势和事件明细。
 * 可按来源（终端 / 控制台）、账号、操作名、关键字筛选；登录成功的记录默认不计。
 */
import { computed, ref, watch } from "vue";
import { api } from "../../lib/api";
import { fmtTime, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { AuditStats } from "../types";
import HBarList from "../components/HBarList.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

type Source = "all" | "terminal" | "console";
const SOURCES: { key: Source; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "terminal", label: "终端" },
  { key: "console", label: "控制台" },
];
const ROLES: Record<string, string> = { admin: "管理员", engineer: "工程师", operator: "操作工" };

const { range, product, station } = useScope();
const source = ref<Source>("all");
const username = ref("");
const action = ref("");
const keyword = ref("");
const logins = ref(false);

const { data, loading, busy, error, updatedAt, refresh } = usePolling<AuditStats>(
  () => api<AuditStats>(`/api/hub/stats/audit${buildQuery({
    range: range.value, source: source.value, username: username.value, action: action.value, q: keyword.value, logins: logins.value ? "true" : "", limit: 200, site: siteParam(),
  })}`),
  30000, () => [range.value, siteParam(), hubConsole.scope, source.value, username.value, action.value, keyword.value, logins.value],
);

const d = computed(() => data.value);
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);
const utcOffset = computed(() => {
  const raw = d.value as (AuditStats & { utc_offset_minutes?: unknown; meta?: { utc_offset_minutes?: unknown } }) | null;
  const value = raw?.utc_offset_minutes ?? raw?.meta?.utc_offset_minutes;
  return typeof value === "number" && Number.isFinite(value) ? value : null;
});
const siteName = (code: string) => (code ? hubConsole.sites.find((item) => item.code === code)?.name || code : "—");
const points = computed(() => d.value?.trend.points ?? []);
const trendBars = computed(() => [
  { key: "ok", name: "成功", color: "var(--c-cyan)", values: points.value.map((point) => Math.max(point.total - point.failed, 0)) },
  { key: "failed", name: "被拒绝", color: "var(--c-rose)", values: points.value.map((point) => point.failed) },
]);
const byAction = computed(() => (d.value?.by_action ?? []).map((item) => ({
  name: item.action, count: item.count, tone: "var(--c-blue)", sub: item.failed ? `被拒绝 ${item.failed}` : "",
})));
const failures = computed(() => (d.value?.failures ?? []).map((item) => ({
  name: `${item.action} · ${item.username}`, count: item.count, sub: item.example, tone: "var(--c-rose)",
})));
const events = computed(() => d.value?.events ?? []);

/** 明细里适合直接显示的短字段（跳过请求参数这类大块） */
function brief(detail: Record<string, unknown>): string {
  const parts = Object.entries(detail ?? {})
    .filter(([key, value]) => key !== "params" && value !== "" && value !== null && typeof value !== "object")
    .map(([key, value]) => `${key}=${String(value).slice(0, 40)}`);
  return parts.join("  ");
}

// 换了筛选条件后下拉里的选项可能消失（比如按账号筛完，别的账号不在结果里）：留着当前选中的值
watch(() => d.value?.users, (users) => { if (users?.length && username.value && !users.includes(username.value)) username.value = ""; });
watch(() => d.value?.actions, (actions) => { if (actions?.length && action.value && !actions.includes(action.value)) action.value = ""; });
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="30" />
        <span v-if="d">{{ periodText(d.period.since, d.period.until) }}</span>
      </div>
      <div class="toolbar-actions">
        <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" :show-product="false" :show-station="false" />
        <div class="seg" role="group" aria-label="来源">
          <button v-for="item in SOURCES" :key="item.key" type="button" :class="{ active: source === item.key }" @click="source = item.key">{{ item.label }}</button>
        </div>
        <select v-model="username" class="input" aria-label="账号">
          <option value="">全部账号</option>
          <option v-for="name in d?.users ?? []" :key="name" :value="name">{{ name }}</option>
        </select>
        <select v-model="action" class="input" aria-label="操作">
          <option value="">全部操作</option>
          <option v-for="name in d?.actions ?? []" :key="name" :value="name">{{ name }}</option>
        </select>
        <input v-model="keyword" class="input search" aria-label="关键字" placeholder="操作对象 / 账号 / 工站" />
        <label class="check"><input v-model="logins" type="checkbox" />含登录成功</label>
      </div>
    </div>

    <div class="kpi-grid">
      <KpiCard label="操作事件" :value="d?.summary.events" unit="条" :loading="loading" accent="var(--c-cyan)" :sub="d ? `${source === 'console' ? '控制台' : source === 'terminal' ? '终端' : '终端 + 控制台'}${logins ? ' · 含登录成功' : ''}` : ''" />
      <KpiCard label="被拒绝" :value="d?.summary.failed" unit="条" :loading="loading" accent="var(--c-rose)" sub="越权或没有功能权限的操作（已拦下）" />
      <KpiCard label="涉及账号" :value="d?.summary.users" unit="个" :loading="loading" accent="var(--c-blue)" sub="区间内操作过的账号" />
      <KpiCard label="操作种类" :value="d?.summary.actions" unit="种" :loading="loading" accent="var(--c-violet)" sub="发布流程、上传报告、修改主数据…" />
      <KpiCard label="涉及工站" :value="d?.summary.stations" unit="台" :loading="loading" accent="var(--c-amber)" sub="终端上报的操作所属工站" />
    </div>

    <div class="grid">
      <Panel class="span-6" eyebrow="TREND" title="操作趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <TrendChart v-if="points.some((point) => point.total > 0)" :labels="d.trend.labels" :bars="trendBars" :height="220" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有操作记录</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="BY ACTION" title="按操作" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="byAction.length" :items="byAction.slice(0, 12)" @select="(name) => action = action === name ? '' : name" />
          <div v-else class="panel-state state-empty"><b>没有记录</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="DENIED" title="被拒绝的操作" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="failures.length" :items="failures.slice(0, 10)" />
          <div v-else class="panel-state state-empty"><b>没有被拒绝的操作</b></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="EVENTS" :title="`操作明细（最近 ${events.length} 条）`" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <div v-if="events.length" class="table-wrap scroll-big">
            <table class="data-table">
              <thead><tr><th v-if="showSite">站点</th><th>时间</th><th>来源</th><th>账号</th><th>操作</th><th>对象</th><th>工站</th><th>来源地址</th><th>明细</th><th>结果</th></tr></thead>
              <tbody>
                <tr v-for="(event, index) in events" :key="index">
                  <td v-if="showSite">{{ siteName(event.site || String((event as Record<string, unknown>).site_id || "")) }}</td>
                  <td class="mono">{{ fmtTime(event.created_at, utcOffset) }}</td>
                  <td><span class="src" :class="event.source">{{ event.source === "console" ? "控制台" : "终端" }}</span></td>
                  <td><span class="cell-main">{{ event.username || "—" }}</span><span class="cell-sub">{{ ROLES[event.role] || event.role }}</span></td>
                  <td>{{ event.action }}</td>
                  <td><span class="cell-main" :title="event.target">{{ event.target || "—" }}</span></td>
                  <td>{{ event.station_code || "—" }}</td>
                  <td class="mono">{{ event.ip }}</td>
                  <td><span class="cell-main detail" :title="brief(event.detail)">{{ event.detail?.change_note || brief(event.detail) || "—" }}</span></td>
                  <td><span class="badge" :class="event.success ? 'badge-pass' : 'badge-fail'">{{ event.success ? "成功" : "被拒绝" }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>没有符合条件的操作记录</b><span>换个时间范围或去掉筛选条件试试</span></div>
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.toolbar-actions .search { width: 180px; max-width: 100%; }
.check { display: inline-flex; align-items: center; gap: 6px; height: 30px; color: var(--text-2); font-size: 12.5px; white-space: nowrap; cursor: pointer; }
.src { padding: 0 6px; border: 1px solid var(--border); border-radius: 4px; color: var(--text-2); font-size: 11.5px; white-space: nowrap; }
.src.console { border-color: color-mix(in srgb, var(--c-violet) 45%, transparent); color: #c4b5fd; }
.src.terminal { border-color: var(--primary-border); color: var(--primary-strong); }
td.detail { max-width: 380px; }
.scroll-big { max-height: 620px; overflow-y: auto; }
</style>
