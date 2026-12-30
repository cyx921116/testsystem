<script setup lang="ts">
/**
 * 工站效率：每台终端的在线 / 有活时长、利用率、在测 / 调试 / 老化 / 烧录时长、测试量、良率与节拍。
 * 活动时长来自终端心跳，只有厂内主服务端上有（云端不转发心跳，只列测试相关的列）。
 */
import { computed } from "vue";
import { api } from "../../lib/api";
import { fmtAgo, fmtHoursShort, fmtInt, fmtPct, fmtSeconds, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { StationStats } from "../types";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

const { range, product, station, key } = useScope();
const { data, loading, busy, error, updatedAt, refresh } = usePolling<StationStats>(
  () => api<StationStats>(`/api/hub/stats/stations${buildQuery({ range: range.value, product: product.value, station: station.value, site: siteParam() })}`),
  30000, key,
);

const d = computed(() => data.value);
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);
/** 有活动数据的工站里利用率最高的（明细表里的“最高利用率”）；无心跳利用率数据时为 null 显示 “—” */
const best = computed(() => {
  if (!d.value?.activity_supported) return null;
  let max: number | null = null;
  for (const item of d.value.stations || []) {
    if (typeof item.utilization !== "number" || !Number.isFinite(item.utilization)) continue;
    if (max === null || item.utilization > max) max = item.utilization;
  }
  return max;
});

/** 分布：今日 / 近 24 小时按小时出点（字段 hour），更长的区间按天（字段 day） */
const points = computed(() => d.value?.distribution.points ?? []);
const hourly = computed(() => d.value?.distribution.granularity === "hour");
const labels = computed(() => points.value.map((point) => point.hour ?? (point.day ?? "").slice(5)));
const barUnit = computed(() => (hourly.value ? "分钟" : "小时"));
const scale = computed(() => (hourly.value ? 60 : 3600));
const dayBars = computed(() => [
  { key: "idle", name: "在线但空闲", color: "var(--c-slate)", values: points.value.map((point) => Math.max(point.online_s - point.busy_s, 0) / scale.value) },
  { key: "busy", name: "有活（在测 / 调试 / 老化 / 烧录）", color: "var(--c-cyan)", values: points.value.map((point) => point.busy_s / scale.value) },
]);
const dayLines = computed(() => [
  { key: "util", name: "利用率", color: "var(--c-amber)", values: points.value.map((point) => point.utilization) },
]);

/** 活动时长（秒）：没有心跳数据时显示 “—” */
function duration(seconds: number | null | undefined): string {
  return seconds === null || seconds === undefined ? "—" : fmtSeconds(seconds);
}
function toneOf(value: number | null): string {
  if (value === null) return "";
  return value >= 70 ? "var(--c-green)" : value >= 40 ? "var(--c-cyan)" : "var(--c-amber)";
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="30" />
        <span v-if="d">{{ periodText(d.period.since, d.period.until) }}</span>
      </div>
      <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" />
    </div>

    <div v-if="d && !d.activity_supported" class="notice warning">
      云端不转发终端心跳，在线时长与利用率请到各厂的主服务端上看；这里只有测试相关的数字。
    </div>

    <div class="kpi-grid">
      <KpiCard label="有测试的工站" :value="d?.summary.stations" unit="台" :loading="loading" accent="var(--c-cyan)" :sub="d ? `最高利用率 ${fmtPct(best)}` : ''" />
      <KpiCard v-if="d?.activity_supported" label="综合利用率" :value="d.summary.utilization" :digits="1" unit="%" :loading="loading" accent="var(--c-green)" sub="有活时长 / 在线时长（各工站合计）" />
      <KpiCard v-if="d?.activity_supported" label="在线 / 有活" :text="d ? `${fmtHoursShort(d.summary.online_hours)} / ${fmtHoursShort(d.summary.busy_hours)}` : '—'" :loading="loading" accent="var(--c-blue)" sub="各工站合计" />
      <KpiCard v-if="d?.activity_supported" label="在测 / 调试" :text="d ? `${fmtHoursShort(d.summary.testing_hours)} / ${fmtHoursShort(d.summary.debug_hours)}` : '—'" :loading="loading" accent="var(--c-violet)" sub="各工站合计" />
      <KpiCard v-if="d?.activity_supported" label="老化 / 烧录" :text="d ? `${fmtHoursShort(d.summary.aging_hours)} / ${fmtHoursShort(d.summary.flash_hours)}` : '—'" :loading="loading" accent="var(--c-amber)" sub="各工站合计" />
      <KpiCard label="测试次数" :value="d?.summary.tests" unit="次" :loading="loading" accent="var(--c-cyan)" :sub="d ? `产出 ${fmtInt(d.summary.units)} 台` : ''" />
      <KpiCard label="良率 / 一次通过率" :text="d ? `${fmtPct(d.summary.yield)} / ${fmtPct(d.summary.fpy)}` : '—'" :loading="loading" accent="var(--c-green)" sub="全部工站合计" />
      <KpiCard label="平均节拍" :text="d && d.summary.avg_cycle_s !== null ? fmtSeconds(d.summary.avg_cycle_s) : '—'" :loading="loading" accent="var(--c-blue)" sub="有活时长 / 产出台数" />
    </div>

    <div v-if="d?.activity_supported" class="grid">
      <Panel class="span-12" eyebrow="ONLINE & BUSY" :title="hourly ? '各小时的在线与有活时长' : '每日在线与有活时长'" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">柱：{{ barUnit }} · 线：利用率</span></template>
        <template v-if="d">
          <TrendChart v-if="points.some((point) => point.online_s > 0)" :labels="labels" :bars="dayBars" :lines="dayLines" :height="226" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有工站在线记录</b><span>终端连上主服务端并发送心跳后，这里会出现在线与有活时长</span></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="STATIONS" title="工站明细" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <div v-if="d.stations.length" class="table-wrap">
            <table class="data-table">
              <thead><tr>
                <th v-if="showSite">站点</th><th>工站</th><th class="num">测试</th><th class="num">产出</th><th class="num">良率</th><th class="num">一次通过率</th><th class="num">平均节拍</th>
                <template v-if="d.activity_supported">
                  <th>最近在线</th><th class="num">在线</th><th class="num">有活</th><th>利用率</th><th class="num">在测</th><th class="num">调试</th><th class="num">老化</th><th class="num">烧录</th><th class="num">空闲</th>
                </template>
              </tr></thead>
              <tbody>
                <tr v-for="item in d.stations" :key="`${item.site}-${item.station_code}`">
                  <td v-if="showSite">{{ item.site }}</td>
                  <td>
                    <span class="cell-main">{{ item.name || item.station_code }}<i v-if="!item.enabled" class="off" title="已停用">停用</i></span>
                    <span class="cell-sub mono">{{ item.station_code }}</span>
                  </td>
                  <td class="num">{{ fmtInt(item.tests) }}</td>
                  <td class="num">{{ fmtInt(item.units) }}</td>
                  <td class="num">{{ fmtPct(item.yield) }}</td>
                  <td class="num">{{ fmtPct(item.fpy) }}</td>
                  <td class="num">{{ item.tests ? fmtSeconds(item.cycle_s) : "—" }}</td>
                  <template v-if="d.activity_supported">
                    <td :class="{ 'text-warn': !item.last_seen_at }">{{ item.last_seen_at ? fmtAgo(Math.max(0, (Date.now() - new Date(item.last_seen_at).getTime()) / 1000)) : "从未" }}</td>
                    <td class="num">{{ duration(item.online_s) }}</td>
                    <td class="num">{{ duration(item.busy_s) }}</td>
                    <td>
                      <span class="util"><span class="progress"><i :style="{ width: `${item.utilization ?? 0}%`, background: toneOf(item.utilization) }" /></span>{{ fmtPct(item.utilization) }}</span>
                    </td>
                    <td class="num">{{ duration(item.testing_s) }}</td>
                    <td class="num">{{ duration(item.debug_s) }}</td>
                    <td class="num">{{ duration(item.aging_s) }}</td>
                    <td class="num">{{ duration(item.flash_s) }}</td>
                    <td class="num">{{ duration(item.idle_s) }}</td>
                  </template>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>统计区间内没有工站测试记录</b></div>
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.off { margin-left: 6px; padding: 0 4px; border-radius: 3px; background: var(--pending-soft); color: var(--text-3); font-size: 10.5px; font-style: normal; }
.util { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }
.util .progress { width: 64px; }
.notice { margin-bottom: 12px; }
</style>
