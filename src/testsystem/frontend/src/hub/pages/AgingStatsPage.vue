<script setup lang="ts">
/**
 * 老化统计：任务与台数、台数良率、轮次通过率、趋势、失败原因、首次失败轮次分布、按任务 / 产品 / 工站。
 * 点一个任务可以看它的监控变量：每个变量一张序列图（停机条件的阈值画成限值线，失败的轮次标红）。
 */
import { computed, ref } from "vue";
import { api } from "../../lib/api";
import { fmtHours, fmtInt, fmtNum, fmtPct, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { AgingMetrics, AgingStats } from "../types";
import AgingUnitTable from "../components/AgingUnitTable.vue";
import HBarList from "../components/HBarList.vue";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import LineBandChart from "../components/LineBandChart.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

const { range, product, station, key } = useScope();
const { data, loading, busy, error, updatedAt, refresh } = usePolling<AgingStats>(
  () => api<AgingStats>(`/api/hub/stats/aging${buildQuery({ range: range.value, product: product.value, station: station.value, site: siteParam() })}`),
  30000, key,
);

const d = computed(() => data.value);
const trendBars = computed(() => [
  { key: "pass", name: "通过轮次", color: "var(--c-green)", values: (d.value?.trend.points ?? []).map((point) => point.pass) },
  { key: "fail", name: "失败轮次", color: "var(--c-rose)", values: (d.value?.trend.points ?? []).map((point) => point.fail) },
]);
const reasons = computed(() =>
  (d.value?.fail_reasons ?? []).map((item) => ({ name: item.message || "（没有原因）", count: item.count, sub: item.example, tone: "var(--c-rose)" })));
const firstFailBars = computed(() => [
  { key: "first", name: "台数", color: "var(--c-amber)", values: (d.value?.first_fail ?? []).map((item) => item.count) },
]);
const firstFailLabels = computed(() => (d.value?.first_fail ?? []).map((item) => item.bucket));
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);

// ---------- 监控变量：点任务后看 ----------

const selected = ref<{ station: string; job: string; name: string } | null>(null);
const metrics = usePolling<AgingMetrics>(
  () => api<AgingMetrics>(`/api/hub/stats/aging/metrics${buildQuery({ station: selected.value?.station, job: selected.value?.job, site: siteParam() })}`),
  30000, () => [selected.value?.station, selected.value?.job, hubConsole.scope], () => !selected.value,
);
const detail = computed(() => metrics.data.value);
/** 停机条件里针对这个变量的阈值：含 “<” 的当上限、含 “>” 的当下限 */
function limitsOf(metric: { limits: { operator: string; value: number }[] }): { lsl: number | null; usl: number | null } {
  let lsl: number | null = null;
  let usl: number | null = null;
  for (const limit of metric.limits ?? []) {
    if (limit.operator.includes("<")) usl = usl === null ? limit.value : Math.min(usl, limit.value);
    else if (limit.operator.includes(">")) lsl = lsl === null ? limit.value : Math.max(lsl, limit.value);
  }
  return { lsl, usl };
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

    <div class="kpi-grid">
      <KpiCard label="老化任务" :value="d?.summary.jobs" unit="个" :loading="loading" accent="var(--c-green)" :sub="d ? `进行中 ${fmtInt(d.summary.running_jobs)} 个 · ${fmtInt(d.summary.running_channels)} 个通道在跑` : ''" />
      <KpiCard label="老化台数" :value="d?.summary.units" unit="台" :loading="loading" accent="var(--c-cyan)" :sub="d ? `通过 ${fmtInt(d.summary.units_pass)} · 失败 ${fmtInt(d.summary.units_fail)} · 中止 ${fmtInt(d.summary.units_stopped)}` : ''" />
      <KpiCard label="台数良率" :value="d?.summary.pass_rate" :digits="1" unit="%" :loading="loading" accent="var(--c-green)" sub="通过 /（通过 + 失败），中止的不计" />
      <KpiCard label="轮次通过率" :value="d?.summary.cycle_pass_rate" :digits="1" unit="%" :loading="loading" accent="var(--c-blue)" :sub="d ? `共 ${fmtInt(d.summary.cycles)} 轮 · 失败 ${fmtInt(d.summary.cycles_fail)} 轮` : ''" />
      <KpiCard label="累计老化时长" :text="d ? fmtHours(d.summary.elapsed_hours) : '—'" :loading="loading" accent="var(--c-violet)" sub="各台老化时间合计" />
      <KpiCard label="平均完成 / 首次失败" :text="d ? `${d.summary.avg_cycles === null ? '—' : d.summary.avg_cycles} / ${d.summary.avg_first_fail_cycle === null ? '—' : d.summary.avg_first_fail_cycle} 轮` : '—'" :loading="loading" accent="var(--c-amber)" sub="走完的台数平均轮次 / 失败台数首次失败轮次" />
    </div>

    <div class="grid">
      <Panel class="span-6" eyebrow="CYCLES" title="老化轮次趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <TrendChart v-if="d.trend.points.some((point) => point.cycles > 0)" :labels="d.trend.labels" :bars="trendBars" :height="226" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有老化轮次</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="FAIL REASONS" title="失败原因" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="reasons.length" :items="reasons" />
          <div v-else class="panel-state state-empty"><b>没有失败记录</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="FIRST FAIL" title="首次失败轮次分布" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">失败台数在第几轮首次失败</span></template>
        <template v-if="d">
          <TrendChart v-if="d.first_fail.some((item) => item.count > 0)" :labels="firstFailLabels" :bars="firstFailBars" :height="226" />
          <div v-else class="panel-state state-empty"><b>没有失败台数</b></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="JOBS" :title="selected ? `监控变量 · ${selected.name || selected.job}` : '老化任务'" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template #tools>
          <template v-if="selected">
            <span class="panel-note">{{ selected.station }} · 共 {{ detail?.cycles ?? "…" }} 轮</span>
            <button class="btn btn-secondary btn-small" type="button" @click="selected = null"><Icon name="close" />收起</button>
          </template>
          <span v-else class="panel-note">点一行看这个任务的监控变量</span>
        </template>
        <template v-if="d">
          <div v-if="d.by_job.length" class="table-wrap scroll-y-big">
            <table class="data-table">
              <thead><tr>
                <th v-if="showSite">站点</th><th>任务</th><th>工站</th><th>产品</th><th class="num">台数</th><th class="num">通过 / 失败 / 中止</th>
                <th class="num">台数良率</th><th class="num">轮次</th><th class="num">轮次失败率</th><th class="num">时长</th><th>开始</th>
              </tr></thead>
              <tbody>
                <tr v-for="job in d.by_job" :key="`${job.site}-${job.station_code}-${job.job_id}`" class="clickable" :class="{ 'row-selected': selected?.job === job.job_id && selected?.station === job.station_code }" @click="selected = { station: job.station_code, job: job.job_id, name: job.name }">
                  <td v-if="showSite">{{ job.site }}</td>
                  <td><span class="cell-main">{{ job.name || job.job_id }}</span><span class="cell-sub">{{ job.script_name || "—" }}<template v-if="job.running"> · {{ job.running }} 通道在跑</template></span></td>
                  <td><span class="cell-main">{{ job.station_name || job.station_code }}</span><span class="cell-sub mono">{{ job.station_code }}</span></td>
                  <td>{{ job.product_model || "—" }}</td>
                  <td class="num">{{ fmtInt(job.units) }}</td>
                  <td class="num"><span class="text-pass">{{ job.pass }}</span> / <span class="text-fail">{{ job.fail }}</span> / {{ job.stopped }}</td>
                  <td class="num">{{ fmtPct(job.pass_rate) }}</td>
                  <td class="num">{{ fmtInt(job.cycles) }}</td>
                  <td class="num">{{ fmtPct(job.cycle_fail_rate) }}</td>
                  <td class="num">{{ fmtNum(job.hours, 1) }} h</td>
                  <td class="num">{{ job.created_at ? new Date(job.created_at).toLocaleString("zh-CN", { hour12: false }) : "—" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>统计区间内没有老化任务</b></div>
        </template>
      </Panel>
    </div>

    <div v-if="selected" class="grid">
      <Panel class="span-12" eyebrow="MONITOR VARIABLES" title="监控变量趋势" :loading="metrics.loading.value" :error="metrics.error.value" :keep-content="!!detail" :busy="metrics.busy.value" @retry="metrics.refresh()">
        <template #tools><span class="panel-note">红点：超出停机阈值或该轮失败 · 虚线：停机条件阈值</span></template>
        <template v-if="detail">
          <div v-if="detail.metrics.length" class="metric-list">
            <article v-for="metric in detail.metrics" :key="metric.name" class="metric">
              <header class="metric-head">
                <h4>{{ metric.name }}</h4>
                <dl class="dl metric-stats">
                  <dt>样本</dt><dd>{{ fmtInt(metric.n) }}</dd>
                  <dt>最新</dt><dd>{{ fmtNum(metric.last, 3) }}</dd>
                  <dt>均值</dt><dd>{{ fmtNum(metric.mean, 3) }}</dd>
                  <dt>σ</dt><dd>{{ fmtNum(metric.sigma, 3) }}</dd>
                  <dt>范围</dt><dd>{{ fmtNum(metric.min, 3) }} ~ {{ fmtNum(metric.max, 3) }}</dd>
                </dl>
              </header>
              <LineBandChart :points="metric.points" v-bind="limitsOf(metric)" :mean="metric.n > 1 ? metric.mean : null" :sigma="metric.n > 1 ? metric.sigma : null" :height="180" />
            </article>
          </div>
          <div v-else class="panel-state state-empty"><b>这个任务的轮次里没有记录监控变量</b><span>流程里的测量类动作勾选“记入老化监控”后，这里会出现曲线</span></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-6" eyebrow="BY PRODUCT" title="按产品" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <AgingUnitTable :rows="d.by_product" name-key="product_model" :site="showSite" empty="统计区间内没有按产品的老化数据" />
        </template>
      </Panel>
      <Panel class="span-6" eyebrow="BY STATION" title="按工站" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <AgingUnitTable :rows="d.by_station" name-key="station_code" :site="showSite" empty="统计区间内没有按工站的老化数据" />
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.metric-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(460px, 100%), 1fr)); gap: 12px; }
.metric { min-width: 0; padding: 10px 12px; border: 1px solid var(--border); border-radius: 5px; background: rgba(11, 20, 38, .55); }
.metric-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 12px; margin-bottom: 6px; }
.metric-head h4 { color: var(--text); font-size: 13.5px; font-weight: 600; overflow-wrap: anywhere; }
.metric-stats { flex: 1; grid-template-columns: auto auto auto auto auto auto; justify-content: end; gap: 2px 12px; font-size: 12px; }
.metric-stats dd { text-align: right; }
tr.row-selected td { background: var(--primary-soft); }
.scroll-y-big { max-height: 520px; overflow-y: auto; }
@media (max-width: 1280px) { .metric-list { grid-template-columns: 1fr; } }
@media (max-width: 900px) {
  .metric-stats { flex: 1 1 100%; grid-template-columns: repeat(3, auto minmax(0, 1fr)); justify-content: start; }
}
</style>
