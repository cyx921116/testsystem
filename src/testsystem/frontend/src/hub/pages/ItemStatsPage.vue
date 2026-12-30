<script setup lang="ts">
/**
 * 测试项分析：不选测试项时是全部测试项的通过率 / 耗时 / 重试率 / SPC 能力排行；
 * 点一个测试项看它的明细——每个规格序列的样本图（规格限、±3σ 带）、均值趋势、失败原因、失败分布。
 */
import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { fmtInt, fmtMs, fmtNum, fmtPct, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { ItemStats } from "../types";
import HBarList from "../components/HBarList.vue";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import LineBandChart from "../components/LineBandChart.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

const { range, product, station, key: scopeKey } = useScope();
const route = useRoute();
const router = useRouter();
/** 选中的测试项（空 = 看全部测试项）；记在地址栏里，刷新 / 分享链接后还在 */
const item = ref(String(route.query.item || ""));
watch(() => route.query.item, (value) => {
  const next = String(value || "");
  if (next !== item.value) item.value = next;
});

const { data, loading, busy, error, updatedAt, refresh } = usePolling<ItemStats>(
  () => api<ItemStats>(`/api/hub/stats/items${buildQuery({ range: range.value, product: product.value, station: station.value, item: item.value, site: siteParam() })}`),
  30000, () => [...scopeKey(), item.value],
);

const d = computed(() => data.value);
const detail = computed(() => d.value?.item ?? null);
const detailMatchesCurrent = computed(() => !!detail.value && detail.value.item === item.value);

/** 切换测试项：地址栏里的 item 换掉，其余筛选条件（useScope 写进去的）原样留着 */
function show(name: string) {
  item.value = name;
  void router.replace({ query: { ...route.query, range: range.value, product: product.value || undefined, station: station.value || undefined, item: name || undefined } });
}

/** 404：区间内没有这个测试项的记录（换了时间范围之后） */
const missing = computed(() => Boolean(item.value) && error.value.includes("没有测试项"));

const points = computed(() => d.value?.trend.points ?? []);
const trendBars = computed(() => [
  { key: "pass", name: "通过", color: "var(--c-green)", values: points.value.map((point) => point.pass) },
  { key: "fail", name: "失败", color: "var(--c-rose)", values: points.value.map((point) => point.fail) },
]);

/** 能力指数的颜色：≥1.33 合格、≥1.0 勉强、再低要整改 */
function cpkTone(value: number | null): string {
  if (value === null) return "";
  return value >= 1.33 ? "text-pass" : value >= 1 ? "text-warn" : "text-fail";
}

const messages = computed(() =>
  (detail.value?.messages ?? []).map((entry) => ({ name: entry.message || "（没有原因）", count: entry.count, sub: entry.example, tone: "var(--c-rose)" })));
const failProducts = computed(() => (detail.value?.fail_products ?? []).map((entry) => ({ name: entry.product_model || "（未填）", count: entry.count, tone: "var(--c-amber)" })));
const failStations = computed(() => (detail.value?.fail_stations ?? []).map((entry) => ({ name: entry.station_code || "（未填）", count: entry.count, tone: "var(--c-amber)" })));

/** 均值趋势：只画有样本的点；±3σ 带逐点变化 */
const meanPoints = computed(() => (detail.value?.points ?? []).filter((point) => point.n > 0));
const meanChart = computed(() => ({
  labels: meanPoints.value.map((point) => point.label),
  values: meanPoints.value.map((point) => ({ value: point.mean })),
  lower: meanPoints.value.map((point) => point.lower),
  upper: meanPoints.value.map((point) => point.upper),
  lsl: meanPoints.value.find((point) => point.lsl !== null)?.lsl ?? null,
  usl: meanPoints.value.find((point) => point.usl !== null)?.usl ?? null,
}));
const seriesList = computed(() => detail.value?.series ?? []);
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="30" />
        <span v-if="d">{{ periodText(d.period.since, d.period.until) }}</span>
        <span v-if="item" class="filter-chip">测试项：{{ item }}<button type="button" title="回到全部测试项" @click="show('')"><Icon name="close" /></button></span>
      </div>
      <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" />
    </div>

    <div class="kpi-grid">
      <template v-if="item && detail && !error && detailMatchesCurrent">
        <KpiCard label="执行次数" :value="detail.tests" unit="次" accent="var(--c-cyan)" :sub="`通过 ${fmtInt(detail.pass)} · 失败 ${fmtInt(detail.fail)} · 跳过 ${fmtInt(detail.skipped)}`" />
        <KpiCard label="通过率" :value="detail.pass_rate" :digits="1" unit="%" accent="var(--c-green)" sub="通过的次数 / 执行次数" />
        <KpiCard label="重试率" :value="detail.retry_rate" :digits="1" unit="%" accent="var(--c-amber)" :sub="`重试 ${fmtInt(detail.retries)} 次`" />
        <KpiCard label="Cpk / Cp" :text="`${fmtNum(detail.cpk, 2)} / ${fmtNum(detail.cp, 2)}`" accent="var(--c-violet)" :sub="seriesList[0] ? `规格 ${seriesList[0].label} · ≥ 1.33 合格` : '没有规格限，算不出能力指数'" />
        <KpiCard label="均值 ± σ" :text="seriesList[0] ? `${fmtNum(seriesList[0].mean, 4)} ± ${fmtNum(seriesList[0].sigma, 4)}` : '—'" accent="var(--c-blue)" :sub="seriesList[0] ? `样本 ${fmtInt(seriesList[0].n)} · ${fmtNum(seriesList[0].min, 4)} ~ ${fmtNum(seriesList[0].max, 4)}` : '没有测量值'" />
        <KpiCard label="平均耗时" :text="fmtMs(detail.avg_duration_ms)" accent="var(--c-cyan)" sub="单次执行" />
      </template>
      <template v-else-if="!item && !error">
        <KpiCard label="测试项" :value="d?.summary.items" unit="个" :loading="loading" accent="var(--c-cyan)" :sub="d ? `带规格限、能算能力指数的 ${fmtInt(d.summary.spc_items)} 个` : ''" />
        <KpiCard label="执行次数" :value="d?.summary.tests" unit="次" :loading="loading" accent="var(--c-blue)" :sub="d ? `通过 ${fmtInt(d.summary.pass)} · 失败 ${fmtInt(d.summary.fail)} · 跳过 ${fmtInt(d.summary.skipped)}` : ''" />
        <KpiCard label="通过率" :value="d?.summary.pass_rate" :digits="1" unit="%" :loading="loading" accent="var(--c-green)" sub="通过的次数 / 执行次数" />
        <KpiCard label="重试率" :value="d?.summary.retry_rate" :digits="1" unit="%" :loading="loading" accent="var(--c-amber)" :sub="d ? `重试 ${fmtInt(d.summary.retries)} 次` : ''" />
        <KpiCard label="平均耗时" :text="d ? fmtMs(d.summary.avg_duration_ms) : '—'" :loading="loading" accent="var(--c-violet)" sub="单个测试项单次执行" />
      </template>
    </div>

    <div v-if="item && error" class="notice" :class="missing ? 'warning' : 'danger'">
      <template v-if="missing">统计区间内没有测试项「{{ item }}」的执行记录（可能是换了时间范围或筛选条件）。</template>
      <template v-else>测试项「{{ item }}」的数据加载失败：{{ error }}</template>
      <button class="text-button" type="button" @click="show('')">回到全部测试项</button>
    </div>
    <div v-else-if="item && !detailMatchesCurrent" class="notice warning">
      {{ loading ? `正在读取测试项「${item}」的数据…` : `测试项「${item}」暂无可显示的数据。` }}
      <button class="text-button" type="button" @click="show('')">回到全部测试项</button>
    </div>

    <!-- 全部测试项 -->
    <template v-if="!item">
      <div class="grid">
        <Panel class="span-4" eyebrow="TREND" title="测试项执行趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
          <template v-if="d">
            <TrendChart v-if="points.some((point) => point.total > 0)" :labels="d.trend.labels" :bars="trendBars" :height="300" />
            <div v-else class="panel-state state-empty"><b>统计区间内没有测试项执行记录</b></div>
          </template>
        </Panel>
        <Panel class="span-8" eyebrow="ITEMS" title="全部测试项" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
          <template #tools><span class="panel-note">按失败次数从多到少 · 点一行看明细</span></template>
          <template v-if="d">
            <div v-if="d.items.length" class="table-wrap scroll-big">
              <table class="data-table">
                <thead><tr><th>测试项</th><th class="num">执行</th><th class="num">失败</th><th class="num">通过率</th><th>通过率</th><th class="num">重试</th><th class="num">平均耗时</th><th>规格</th><th class="num">Cpk</th></tr></thead>
                <tbody>
                  <tr v-for="row in d.items" :key="row.item" class="clickable" @click="show(row.item)">
                    <td><button class="text-button" type="button" :title="row.messages[0] ? `失败最多：${row.messages[0].message}` : undefined">{{ row.item }}</button></td>
                    <td class="num">{{ fmtInt(row.tests) }}</td>
                    <td class="num" :class="{ 'text-fail': row.fail > 0 }">{{ fmtInt(row.fail) }}</td>
                    <td class="num">{{ fmtPct(row.pass_rate) }}</td>
                    <td><span class="rate-bar"><span class="progress" :class="{ bad: row.pass_rate !== null && row.pass_rate < 95 }"><i :style="{ width: `${row.pass_rate ?? 0}%` }" /></span></span></td>
                    <td class="num">{{ row.retries ? `${fmtInt(row.retries)}（${fmtPct(row.retry_rate)}）` : "—" }}</td>
                    <td class="num">{{ row.tests ? fmtMs(row.avg_duration_ms) : "—" }}</td>
                    <td class="mono spec">{{ row.measure || "—" }}</td>
                    <td class="num" :class="cpkTone(row.cpk)">{{ fmtNum(row.cpk, 2) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-else class="panel-state state-empty"><b>统计区间内没有测试项执行记录</b></div>
          </template>
        </Panel>
      </div>
    </template>

    <!-- 单个测试项明细：仅在无错误且返回明细属于当前 item 时渲染，避免旧筛选结果残留 -->
    <template v-else-if="!error && detailMatchesCurrent">
      <div class="grid">
        <Panel class="span-8" eyebrow="SPC" :title="`样本序列 · ${item}`" :loading="loading" :error="error" :keep-content="false" :busy="busy" @retry="refresh">
          <template #tools><span class="panel-note">红虚线：规格限 · 青色带：均值 ±3σ · 红点：超规格</span></template>
          <template v-if="detail && detailMatchesCurrent">
            <div v-if="seriesList.length" class="series-list">
              <article v-for="series in seriesList" :key="series.label" class="series">
                <header class="series-head">
                  <h4>规格 {{ series.label }}<span v-if="series.nominal !== null"> · 名义 {{ fmtNum(series.nominal, 4) }}</span></h4>
                  <dl class="dl series-stats">
                    <dt>样本</dt><dd>{{ fmtInt(series.n) }}</dd>
                    <dt>均值</dt><dd>{{ fmtNum(series.mean, 4) }}</dd>
                    <dt>σ</dt><dd>{{ fmtNum(series.sigma, 4) }}</dd>
                    <dt>Cp</dt><dd>{{ fmtNum(series.cp, 2) }}</dd>
                    <dt>Cpk</dt><dd :class="cpkTone(series.cpk)">{{ fmtNum(series.cpk, 2) }}</dd>
                  </dl>
                </header>
                <LineBandChart :points="series.samples" :lsl="series.lsl" :usl="series.usl" :nominal="series.nominal" :mean="series.n > 1 ? series.mean : null" :sigma="series.n > 1 ? series.sigma : null" :height="220" />
              </article>
            </div>
            <div v-else class="panel-state state-empty"><b>这个测试项没有记录测量值</b><span>动作里填了规格（如 4.9 ~ 5.1）并通过测量动作取值后，这里会出现曲线和能力指数</span></div>
          </template>
        </Panel>
        <Panel class="span-4" eyebrow="MEAN TREND" title="均值趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
          <template #tools><span class="panel-note">每个点的均值与 ±3σ</span></template>
          <template v-if="detail && detailMatchesCurrent">
            <LineBandChart
              v-if="meanChart.values.length > 1" :points="meanChart.values" :labels="meanChart.labels" :lsl="meanChart.lsl" :usl="meanChart.usl"
              :bands="[{ lower: meanChart.lower, upper: meanChart.upper }]" :height="300"
            />
            <div v-else class="panel-state state-empty"><b>均值趋势至少要两个时间点</b></div>
          </template>
        </Panel>
      </div>

      <div class="grid">
        <Panel class="span-4" eyebrow="FAIL MESSAGES" title="失败原因" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
          <template v-if="detail">
            <HBarList v-if="messages.length" :items="messages" />
            <div v-else class="panel-state state-empty"><b>没有失败记录</b></div>
          </template>
        </Panel>
        <Panel class="span-4" eyebrow="FAIL BY PRODUCT" title="失败按产品" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
          <template v-if="detail">
            <HBarList v-if="failProducts.length" :items="failProducts" @select="(name) => product = product === name ? '' : name" />
            <div v-else class="panel-state state-empty"><b>没有失败记录</b></div>
          </template>
        </Panel>
        <Panel class="span-4" eyebrow="FAIL BY STATION" title="失败按工站" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
          <template v-if="detail">
            <HBarList v-if="failStations.length" :items="failStations" @select="(name) => station = station === name ? '' : name" />
            <div v-else class="panel-state state-empty"><b>没有失败记录</b></div>
          </template>
        </Panel>
      </div>
    </template>
  </div>
</template>

<style scoped>
.series-list { display: flex; flex-direction: column; gap: 14px; }
.series { min-width: 0; }
.series + .series { padding-top: 12px; border-top: 1px solid var(--border); }
.series-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 12px; margin-bottom: 6px; }
.series-head h4 { color: var(--text); font-size: 13.5px; font-weight: 600; overflow-wrap: anywhere; }
.series-head h4 span { color: var(--text-3); font-weight: 400; }
.series-stats { flex: 1; grid-template-columns: repeat(5, auto minmax(0, auto)); gap: 2px 10px; font-size: 12px; }
.series-stats dd { text-align: right; }
.rate-bar { display: inline-block; width: 110px; }
.spec { color: var(--text-2); font-size: 12px; white-space: nowrap; }
.scroll-big { max-height: 560px; overflow-y: auto; }
.notice .text-button { margin-left: 8px; }
@media (max-width: 900px) {
  .series-stats { flex: 1 1 100%; grid-template-columns: repeat(3, auto minmax(0, 1fr)); }
}
</style>
