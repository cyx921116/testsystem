<script setup lang="ts">
/**
 * 生产看板：指标卡、测试趋势与质量指标、工站实时拓扑、失效排行、产品分布、分时产出、
 * 工站利用率、在测产品、维修、各环节概况（MES / 扫码 / 调试 / 烧录 / 老化）、实时结果。
 *
 * 看板数据每 10 秒刷新，实时状态每 4 秒；有新数据到达时（实时状态带回的数据代数变了）看板立刻再拉一次，
 * 测试一结束指标就更新。切到后台暂停，也可以手动暂停（挂着看的时候不跳动）。
 * 筛选条件写进地址栏，发给别人打开就是同一组条件。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { api } from "../../lib/api";
import { deltaTone, fmtClock, fmtHours, fmtInt, fmtMs, fmtPct, fmtSeconds, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { Dashboard, Live } from "../types";
import DonutChart from "../components/DonutChart.vue";
import GaugeChart from "../components/GaugeChart.vue";
import HBarList from "../components/HBarList.vue";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import StationTopology from "../components/StationTopology.vue";
import TrendChart from "../components/TrendChart.vue";

const router = useRouter();
const { range, product, station, key: scope } = useScope();
const paused = ref(false);
/** 云端不转发终端心跳：实时相关的内容都不取、不显示 */
const liveSupported = computed(() => !hubConsole.cloud);

const { data, loading, busy, error, updatedAt, refresh } = usePolling<Dashboard>(
  () => api<Dashboard>(`/api/hub/dashboard${buildQuery({ range: range.value, product: product.value, station: station.value, site: siteParam() })}`),
  10000, scope, () => paused.value,
);
const { data: liveData, loading: liveLoading, busy: liveBusy, error: liveError, refresh: liveRefresh } = usePolling<Live>(
  () => api<Live>("/api/hub/live"), 4000, () => [hubConsole.scope], () => paused.value || !liveSupported.value,
);

const d = computed(() => data.value);
const liveNow = computed(() => (liveSupported.value ? liveData.value : null));
const unsynced = computed(() => (liveNow.value?.terminals ?? []).filter((item) => item.online && !item.synced).length);
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);

/** 新数据引起的额外刷新与上一次看板请求至少隔这么久：连着到达的数据合并成一次，产线忙时不会一直重算 */
const DATA_REFRESH_MIN_GAP_MS = 2500;
let dataTimer = 0;

/**
 * 新数据一到就看板立刻刷新，不等 10 秒的周期。实时状态每 4 秒带回服务端的数据代数（有测试数据落库才变，
 * 心跳不算）：代数变了、又比手里这份看板的代数新，就再拉一次。两边一致说明看板已经是最新，不重复拉
 * （切回前台、恢复刷新之后的那一次就不会多拉）。云端不取实时状态，仍按 10 秒的周期刷新。
 */
watch(() => liveNow.value?.data_revision, (revision) => {
  if (revision === undefined || !data.value || paused.value) return;
  if (revision === data.value.data_revision) return;
  window.clearTimeout(dataTimer);
  dataTimer = window.setTimeout(() => { void refresh(); }, Math.max(0, DATA_REFRESH_MIN_GAP_MS - (Date.now() - updatedAt.value)));
});
onBeforeUnmount(() => window.clearTimeout(dataTimer));

const productLabel = computed(() => {
  const found = hubOptions.products.find((item) => item.code === product.value);
  return found?.name ? `${found.code} · ${found.name}` : product.value;
});
const stationLabel = computed(() => {
  const found = hubOptions.stations.find((item) => item.code === station.value);
  return found?.name ? `${found.code} · ${found.name}` : station.value;
});
const siteLabel = computed(() => {
  if (!hubConsole.cloud) return "";
  const found = hubConsole.sites.find((item) => item.code === hubConsole.site);
  return found ? `站点：${found.name || found.code}` : "";
});

const points = computed(() => d.value?.trend.points ?? []);
const hasTrend = computed(() => points.value.some((point) => point.tests > 0));
const trendBars = computed(() => [
  { key: "passed", name: "通过", color: "var(--c-green)", values: points.value.map((point) => point.passed) },
  { key: "failed", name: "失败", color: "var(--c-rose)", values: points.value.map((point) => point.failed) },
]);
const trendLines = computed(() => [
  { key: "yield", name: "良率", color: "var(--c-cyan)", values: points.value.map((point) => point.yield) },
  { key: "fpy", name: "一次通过率", color: "var(--c-violet)", values: points.value.map((point) => point.fpy) },
]);

const hourly = computed(() => d.value?.hourly ?? []);
const hourlyBars = computed(() => [
  { key: "passed", name: "通过", color: "var(--c-cyan)", values: hourly.value.map((item) => item.passed) },
  { key: "failed", name: "失败", color: "var(--c-rose)", values: hourly.value.map((item) => Math.max(item.tests - item.passed, 0)) },
]);
const hourlyLabels = computed(() => hourly.value.map((item) => String(item.hour).padStart(2, "0")));

const failRanking = computed(() =>
  (d.value?.fail_ranking ?? []).map((item) => ({
    name: item.name, count: item.count, tone: "var(--c-rose)", sub: item.products.join("、"),
  })));

const stationLoad = computed(() =>
  (d.value?.by_station ?? []).map((item) => ({
    name: item.name || item.station_code,
    count: item.utilization ?? 0,
    tone: item.utilization === null ? "var(--c-slate)" : item.utilization >= 70 ? "var(--c-green)" : item.utilization >= 40 ? "var(--c-cyan)" : "var(--c-amber)",
    sub: `测试 ${item.tests} 次 · 良率 ${fmtPct(item.yield)} · 有活 ${fmtHours(item.busy_hours)}`,
  })));

const productShare = computed(() =>
  (d.value?.by_product ?? []).filter((item) => item.units > 0).map((item) => ({ name: item.name || item.product_model, value: item.units, key: item.product_model })));

function onProduct(key: string) {
  product.value = product.value === key ? "" : key;
}

function onStation(name: string) {
  station.value = station.value === name ? "" : name;
}

function openItem(name: string) {
  void router.push({ path: "/stats/items", query: { range: range.value, product: product.value || undefined, station: station.value || undefined, item: name } });
}

function siteName(code: string): string {
  if (!code) return "（本厂）";
  return hubConsole.sites.find((item) => item.code === code)?.name || code;
}

function progressOf(run: { progress: number | null; done: number; total: number }): string {
  const percent = run.progress ?? (run.total ? (run.done / run.total) * 100 : 0);
  return `${Math.min(100, Math.max(0, percent))}%`;
}

function openSn(sn: string) {
  void router.push({ path: "/trace", query: { sn, site: hubConsole.site || undefined } });
}

/** 各环节概况：每个小格一个大数字 + 两行明细，点标题进对应的统计页 */
const stages = computed(() => {
  const value = d.value;
  if (!value) return [];
  const { mes, scans, debug, flash, aging } = value;
  const topScan = scans.reasons[0];
  const topDebug = debug.by_flow[0];
  return [
    {
      key: "mes", title: "MES 上传", to: "/reports", tone: "var(--c-blue)",
      main: mes.used ? fmtPct(mes.rate) : "未启用", note: mes.used ? "上传成功率" : "没有报告启用 MES 上传",
      lines: mes.used ? [`成功 ${mes.success} · 失败 ${mes.failed} · 待上传 ${mes.pending}`, `重试 ${mes.retries} 次`] : [],
      alert: mes.pass_not_uploaded > 0 ? `${mes.pass_not_uploaded} 份合格报告还没传到 MES` : "",
    },
    {
      key: "scan", title: "扫码放行", to: "/trace", tone: "var(--c-cyan)",
      main: scans.total ? fmtPct(100 - (scans.block_rate ?? 0)) : "—", note: scans.total ? `扫码 ${scans.total} 次` : "区间内没有扫码记录",
      lines: [`放行 ${scans.allowed} · 拦截 ${scans.blocked}`, topScan ? `拦截最多：${topScan.label || topScan.reason}（${topScan.count}）` : ""],
      alert: "",
    },
    {
      key: "debug", title: "调试运行", to: "/stats/audit", tone: "var(--c-amber)",
      main: debug.runs ? `${fmtInt(debug.runs)} 次` : "—", note: debug.runs ? `合计 ${fmtSeconds(debug.total_ms / 1000)} · 平均 ${fmtMs(debug.avg_duration_ms)}` : "区间内没有调试运行",
      lines: [topDebug ? `最多：${topDebug.name || topDebug.key}（${topDebug.runs} 次）` : ""], alert: "",
    },
    {
      key: "flash", title: "固件烧录", to: "/stats/flash", tone: "var(--c-violet)",
      main: flash.total ? fmtPct(flash.rate) : "—", note: flash.total ? `烧录记录 ${flash.total} 条` : "区间内没有烧录记录",
      lines: [`成功 ${flash.ok} · 失败 ${flash.fail} · 平均 ${flash.total ? fmtMs(flash.avg_duration_ms) : "—"}`,
        `烧录台任务 ${flash.jobs} · 成功 ${flash.jobs_ok} · 失败 ${flash.jobs_fail} · 进行中 ${flash.jobs_active}`],
      alert: flash.fail > 0 ? `${flash.fail} 条烧录记录失败` : "",
    },
    {
      key: "aging", title: "老化测试", to: "/stats/aging", tone: "var(--c-green)",
      main: aging.units ? fmtPct(aging.pass_rate) : aging.cycles ? `${fmtInt(aging.cycles)} 轮` : "—",
      note: aging.units ? `老化台数良率（${aging.units} 台）` : aging.cycles ? "老化轮次（还没有走完的台数）" : "区间内没有老化数据",
      lines: [`台数 ${aging.units} · 通过 ${aging.units_pass} · 失败 ${aging.units_fail} · 中止 ${aging.units_stopped}`,
        `轮次 ${aging.cycles} · 轮次通过率 ${fmtPct(aging.cycle_rate)} · 累计 ${fmtHours(aging.hours)}`],
      alert: aging.units_fail + aging.units_stopped > 0 ? `${aging.units_fail + aging.units_stopped} 台老化未通过` : "",
    },
  ];
});

const testingRows = computed(() => liveNow.value?.testing ?? []);
const agingRows = computed(() => liveNow.value?.aging ?? []);
const latest = computed(() => (d.value?.latest ?? []).slice(0, 30));
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="10" :paused="paused" />
        <span v-if="d">{{ periodText(d.period.since, d.period.until) }}</span>
        <template v-if="liveNow">
          <span class="live-chip" :title="`${liveNow.summary.offline} 台离线或未接入`">
            <i class="dot" :style="{ '--dot': liveNow.summary.offline ? 'var(--c-amber)' : 'var(--c-green)' }" />
            在线 <b>{{ liveNow.summary.online }}</b> / {{ liveNow.summary.enabled }} 台
          </span>
          <span v-if="liveNow.summary.testing" class="live-chip">在测 <b>{{ liveNow.summary.testing }}</b></span>
          <span v-if="liveNow.summary.aging" class="live-chip">老化 <b>{{ liveNow.summary.aging }}</b></span>
          <span v-if="liveNow.summary.flash" class="live-chip">烧录 <b>{{ liveNow.summary.flash }}</b></span>
          <span v-if="liveNow.summary.debug" class="live-chip">调试 <b>{{ liveNow.summary.debug }}</b></span>
          <span v-if="unsynced" class="live-chip warn" title="这些终端的主数据版本落后于服务端：离线，或流程 / 固件还没拉完">主数据待同步 <b>{{ unsynced }}</b> 台</span>
        </template>
      </div>
      <div class="toolbar-actions">
        <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" />
        <button class="btn btn-secondary btn-small" type="button" :title="paused ? '恢复自动刷新' : '暂停自动刷新（挂着看的时候数字不跳动）'" @click="paused = !paused">
          <Icon :name="paused ? 'play' : 'pause'" />{{ paused ? "恢复刷新" : "暂停" }}
        </button>
      </div>
    </div>

    <div v-if="product || station || siteLabel" class="chips-row">
      <span v-if="siteLabel" class="filter-chip">{{ siteLabel }}</span>
      <span v-if="product" class="filter-chip">产品：{{ productLabel }}<button type="button" title="清除产品筛选" @click="product = ''"><Icon name="close" /></button></span>
      <span v-if="station" class="filter-chip">工站：{{ stationLabel }}<button type="button" title="清除工站筛选" @click="station = ''"><Icon name="close" /></button></span>
    </div>

    <!-- 指标卡 -->
    <div class="kpi-grid">
      <KpiCard label="测试次数" :value="d?.kpis.tests" unit="次" accent="var(--c-cyan)" :loading="loading"
               :sub="d ? `通过 ${fmtInt(d.kpis.passed)} · 失败 ${fmtInt(d.kpis.failed)}` : ''"
               v-bind="d ? deltaTone(d.kpis.tests, d.previous.tests) : {}" />
      <KpiCard label="良率" :value="d?.kpis.yield" :digits="1" unit="%" accent="var(--c-green)" :loading="loading"
               :sub="d ? `通过 ${fmtInt(d.kpis.passed)} / ${fmtInt(d.kpis.tests)} 次` : ''"
               v-bind="d ? deltaTone(d.kpis.yield, d.previous.yield, true) : {}" />
      <KpiCard label="一次通过率" :value="d?.kpis.fpy" :digits="1" unit="%" accent="var(--c-blue)" :loading="loading"
               :sub="d ? `复测 ${fmtInt(d.kpis.retests)} 次` : ''"
               v-bind="d ? deltaTone(d.kpis.fpy, d.previous.fpy, true) : {}" />
      <KpiCard label="产出" :value="d?.kpis.units" unit="台" accent="var(--c-violet)" :loading="loading"
               :sub="d ? `UPH ${fmtInt(d.kpis.uph)} 台 / 小时` : ''"
               v-bind="d ? deltaTone(d.kpis.units, d.previous.units) : {}" />
      <KpiCard v-if="d?.kpis.daily_target" label="日目标达成" :value="d.kpis.achievement" :digits="1" unit="%" accent="var(--c-amber)"
               :sub="`目标 ${fmtInt(d.kpis.daily_target)} 台`" />
      <KpiCard v-else-if="d?.mes.used" label="MES 上传成功率" :value="d.mes.rate" :digits="1" unit="%" accent="var(--c-blue)"
               :sub="`成功 ${fmtInt(d.mes.success)} · 失败 ${fmtInt(d.mes.failed)} · 待传 ${fmtInt(d.mes.pending)}`" />
      <KpiCard label="返修台数" :value="d?.repairs.auto.rework" unit="台" accent="var(--c-amber)" :loading="loading"
               :sub="d ? `复测通过 ${fmtInt(d.repairs.auto.fixed)} · 最终不良 ${fmtInt(d.repairs.auto.unfixed)}` : ''" />
      <KpiCard label="维修登记" :value="d?.repairs.manual.total" unit="条" accent="var(--c-rose)" :loading="loading"
               :sub="d ? `修复率 ${fmtPct(d.repairs.manual.fix_rate)} · 平均 ${d.repairs.manual.avg_minutes} 分钟` : ''" />
      <KpiCard label="平均节拍" :text="d ? fmtMs(d.kpis.avg_duration_ms) : '—'" accent="var(--c-cyan)" :loading="loading" sub="单次测试耗时" />
      <KpiCard v-if="liveNow" label="在测产品" :value="liveNow.summary.testing" unit="台" accent="var(--running)" sub="此刻正在测试的 SN" />
    </div>

    <!-- 趋势与质量 -->
    <div class="grid">
      <Panel class="span-8" eyebrow="OUTPUT & QUALITY" title="测试趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">柱：测试次数 · 线：比率</span></template>
        <template v-if="d">
          <TrendChart v-if="hasTrend" :labels="d.trend.labels" :bars="trendBars" :lines="trendLines" :height="238" />
          <div v-else class="panel-state state-empty"><b>统计区间内还没有测试记录</b><span>终端完成测试并上传后，这里会出现趋势</span></div>
        </template>
      </Panel>
      <Panel class="span-4" eyebrow="QUALITY" title="质量指标" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <div class="gauge-row">
            <GaugeChart :value="d.kpis.yield" label="良率" :sub="`通过 ${fmtInt(d.kpis.passed)} / ${fmtInt(d.kpis.tests)}`" :size="132" />
            <GaugeChart :value="d.kpis.fpy" label="一次通过率" :sub="`复测 ${fmtInt(d.kpis.retests)} 次`" :size="132" />
          </div>
          <dl class="dl quality-dl">
            <dt>复测次数</dt><dd>{{ fmtInt(d.kpis.retests) }}</dd>
            <dt>中止 / 异常结束</dt><dd>{{ fmtInt(d.kpis.aborted) }} / {{ fmtInt(d.kpis.abnormal) }}</dd>
            <dt>返修后复测通过</dt><dd>{{ fmtInt(d.repairs.auto.fixed) }} 台</dd>
            <dt>较上一周期测试量</dt><dd>{{ deltaTone(d.kpis.tests, d.previous.tests).delta || "—" }}</dd>
          </dl>
        </template>
      </Panel>
    </div>

    <!-- 工站实时状态 -->
    <div class="grid">
      <Panel class="span-12" eyebrow="STATION TOPOLOGY" title="工站实时状态" :pad="false"
             :loading="liveSupported && liveLoading" :error="liveSupported ? liveError : ''"
             :keep-content="!!liveData" :busy="liveBusy" @retry="liveRefresh()">
        <template #tools>
          <span v-if="liveSupported" class="panel-note"><i class="dot pulse" style="--dot: var(--c-green)" />每 4 秒刷新 · 点工站卡片只看它</span>
          <span v-else class="panel-note">云端不转发终端心跳：实时状态请在各厂的主服务端上看，这里只列工站</span>
        </template>
        <StationTopology :stations="hubOptions.stations" :terminals="liveNow?.terminals ?? null" :selected="station" @select="onStation" />
      </Panel>
    </div>

    <!-- 排行与分布 -->
    <div class="grid">
      <Panel class="span-4" eyebrow="TOP FAILURES" title="失效项排行" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><RouterLink class="text-button" :to="{ path: '/stats/items', query: { range } }">测试项分析</RouterLink></template>
        <template v-if="d">
          <HBarList v-if="failRanking.length" :items="failRanking" @select="openItem" />
          <div v-else class="panel-state state-empty"><b>没有失效记录</b></div>
        </template>
      </Panel>
      <Panel class="span-4" eyebrow="PRODUCT MIX" title="产品分布" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">按产出台数</span></template>
        <template v-if="d">
          <DonutChart v-if="productShare.length" :items="productShare" center-label="产出 / 台" :size="156" @select="onProduct" />
          <div v-else class="panel-state state-empty"><b>统计区间内还没有产出</b></div>
        </template>
      </Panel>
      <Panel class="span-4" eyebrow="HOURLY OUTPUT" :title="d?.range === 'today' ? '今日分时测试量' : '分时测试量'" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">横轴：小时（统计口径时区）</span></template>
        <template v-if="d">
          <TrendChart v-if="hourly.some((item) => item.tests > 0)" :labels="hourlyLabels" :bars="hourlyBars" :height="196" />
          <div v-else class="panel-state state-empty"><b>还没有测试记录</b></div>
        </template>
      </Panel>
    </div>

    <!-- 工站利用率与在测 -->
    <div class="grid">
      <Panel class="span-4" eyebrow="UTILIZATION" title="工站利用率" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><RouterLink class="text-button" :to="{ path: '/stats/stations', query: { range } }">工站效率</RouterLink></template>
        <template v-if="d">
          <HBarList v-if="stationLoad.length" :items="stationLoad" :digits="1" suffix="%" @select="onStation" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有工站数据</b></div>
        </template>
      </Panel>
      <Panel class="span-8" :eyebrow="liveSupported ? 'LIVE' : 'BY STATION'" :title="liveSupported ? '在测产品' : '各工站表现'"
             :loading="liveSupported ? liveLoading : loading" :error="liveSupported ? liveError : error"
             :keep-content="liveSupported ? !!liveData : !!data" :busy="liveSupported ? liveBusy : busy" @retry="liveSupported ? liveRefresh() : refresh()" :pad="false">
        <template v-if="liveSupported">
          <div v-if="testingRows.length || agingRows.length" class="table-wrap">
            <table class="data-table">
              <thead><tr><th>工站</th><th>SN</th><th>产品</th><th>流程 / 当前项</th><th class="num">进度</th><th class="num">已用</th><th class="num">不良</th></tr></thead>
              <tbody>
                <tr v-for="run in testingRows" :key="run.run_id">
                  <td><span class="cell-main">{{ run.station_name || run.station_code }}</span><span class="cell-sub mono">{{ run.station_code }}</span></td>
                  <td><button class="text-button mono" type="button" title="追溯这个 SN" @click="openSn(run.sn)">{{ run.sn || "—" }}</button></td>
                  <td>{{ run.product_model || "—" }}</td>
                  <td><span class="cell-main">{{ run.flow_name || run.flow_uid || "—" }}</span><span class="cell-sub">{{ run.current_item || "等待开始" }}</span></td>
                  <td class="num"><span class="progress-cell"><span class="progress"><i :style="{ width: progressOf(run) }" /></span>{{ run.done }}/{{ run.total }}</span></td>
                  <td class="num">{{ fmtMs(run.elapsed_ms) }}</td>
                  <td class="num" :class="{ 'text-fail': run.failed > 0 }">{{ run.failed }}</td>
                </tr>
                <tr v-for="job in agingRows" :key="job.job_id">
                  <td><span class="cell-main">{{ job.station_name || job.station_code }}</span><span class="cell-sub mono">{{ job.station_code }}</span></td>
                  <td><span class="badge badge-running">老化</span></td>
                  <td colspan="2"><span class="cell-main">{{ job.name || job.job_id }}</span><span class="cell-sub">{{ job.channels.map((item) => `CH${item.channel_no} ${item.sn || "空"} ${item.cycles ? `${item.cycle}/${item.cycles} 轮` : ""}`).join(" · ") }}</span></td>
                  <td class="num">{{ job.running }} 通道</td>
                  <td class="num">—</td>
                  <td class="num" :class="{ 'text-fail': job.failed > 0 }">{{ job.failed }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else-if="liveNow" class="panel-state state-empty"><b>此刻没有在测的产品</b><span>终端开始测试后几秒内出现在这里</span></div>
        </template>
        <template v-else-if="d">
          <div v-if="d.by_station.length" class="table-wrap">
            <table class="data-table">
              <thead><tr><th v-if="showSite">站点</th><th>工站</th><th class="num">测试</th><th class="num">良率</th><th class="num">一次通过率</th><th class="num">产出</th><th class="num">平均节拍</th></tr></thead>
              <tbody>
                <tr v-for="item in d.by_station" :key="`${item.site}-${item.station_code}`">
                  <td v-if="showSite">{{ siteName(item.site) }}</td>
                  <td><span class="cell-main">{{ item.name || item.station_code }}</span><span class="cell-sub mono">{{ item.station_code }}</span></td>
                  <td class="num">{{ fmtInt(item.tests) }}</td>
                  <td class="num">{{ fmtPct(item.yield) }}</td>
                  <td class="num">{{ fmtPct(item.fpy) }}</td>
                  <td class="num">{{ fmtInt(item.units) }}</td>
                  <td class="num">{{ item.tests ? fmtMs(item.avg_duration_ms) : "—" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>统计区间内没有工站数据</b></div>
        </template>
      </Panel>
    </div>

    <!-- 维修与各环节 -->
    <div class="grid">
      <Panel class="span-4" eyebrow="REPAIR" title="维修" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><RouterLink class="text-button" to="/repairs">维修登记</RouterLink></template>
        <template v-if="d">
          <div class="subhead">由复测自动统计</div>
          <dl class="dl">
            <dt>返修台数</dt><dd>{{ fmtInt(d.repairs.auto.rework) }}</dd>
            <dt>复测通过</dt><dd>{{ fmtInt(d.repairs.auto.fixed) }}</dd>
            <dt>最终不良</dt><dd :class="{ 'text-fail': d.repairs.auto.unfixed > 0 }">{{ fmtInt(d.repairs.auto.unfixed) }}</dd>
            <dt>修复率</dt><dd>{{ fmtPct(d.repairs.auto.fix_rate) }}</dd>
          </dl>
          <div class="subhead">维修登记</div>
          <dl class="dl">
            <dt>登记 / 已修复</dt><dd>{{ fmtInt(d.repairs.manual.total) }} / {{ fmtInt(d.repairs.manual.fixed) }}</dd>
            <dt>处理中 / 报废</dt><dd>{{ fmtInt(d.repairs.manual.pending) }} / {{ fmtInt(d.repairs.manual.scrap) }}</dd>
            <dt>不良代码 TOP</dt>
            <dd class="wrap">
              <template v-if="d.repairs.manual.defects.length">
                <span v-for="item in d.repairs.manual.defects.slice(0, 3)" :key="item.code" class="inline-tag">{{ item.name || item.code }} <b>{{ item.count }}</b></span>
              </template>
              <template v-else>—</template>
            </dd>
          </dl>
        </template>
      </Panel>
      <Panel class="span-8" eyebrow="PROCESS STAGES" title="各环节概况" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <div class="stage-grid">
            <RouterLink v-for="stage in stages" :key="stage.key" class="stage" :to="stage.to" :style="{ '--tone': stage.tone }">
              <span class="stage-title">{{ stage.title }}<Icon name="arrow-right" /></span>
              <strong class="num">{{ stage.main }}</strong>
              <span class="stage-note">{{ stage.note }}</span>
              <span v-for="(line, index) in stage.lines" :key="index" class="stage-line">{{ line }}</span>
              <span v-if="stage.alert" class="stage-alert"><Icon name="alert" />{{ stage.alert }}</span>
            </RouterLink>
          </div>
        </template>
      </Panel>
    </div>

    <!-- 最近结果 -->
    <div class="grid">
      <Panel class="span-12" eyebrow="LATEST RESULTS" title="最近测试结果" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template #tools><RouterLink class="text-button" :to="{ path: '/reports', query: { product_model: product || undefined, station: station || undefined } }">全部报告</RouterLink></template>
        <template v-if="d">
          <div v-if="latest.length" class="table-wrap">
            <table class="data-table">
              <thead><tr><th>完成时间</th><th>报告号</th><th>SN</th><th>产品</th><th v-if="showSite">站点</th><th>工站</th><th>结果</th></tr></thead>
              <tbody>
                <tr v-for="item in latest" :key="`${item.site}-${item.report_no}`">
                  <td class="num">{{ fmtClock(item.finished_at) }}</td>
                  <td class="mono">{{ item.report_no }}</td>
                  <td><button class="text-button mono" type="button" title="追溯这个 SN" @click="openSn(item.sn)">{{ item.sn }}</button></td>
                  <td>{{ item.product_model || "—" }}</td>
                  <td v-if="showSite">{{ siteName(item.site) }}</td>
                  <td>{{ item.station_code }}</td>
                  <td><span class="badge" :class="item.status === 'PASS' ? 'badge-pass' : 'badge-fail'">{{ item.status === "PASS" ? "通过" : "失败" }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>还没有测试结果</b></div>
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.live-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--text-2);
  font-size: 12px;
  white-space: nowrap;
}
.live-chip b { color: var(--text); font-family: var(--font-mono); font-weight: 600; }
.live-chip.warn { border-color: color-mix(in srgb, var(--warning) 45%, transparent); background: var(--warning-soft); color: var(--warning); }
.live-chip.warn b { color: var(--warning); }
.gauge-row { display: flex; justify-content: space-around; flex-wrap: wrap; gap: 8px; padding-top: 4px; }
.quality-dl { margin-top: 8px; padding-top: 10px; border-top: 1px solid var(--border); }
.subhead { margin: 12px 0 6px; padding-bottom: 4px; border-bottom: 1px solid var(--border); color: var(--primary); opacity: .8; font-size: 11px; font-weight: 600; letter-spacing: .1em; }
.subhead:first-child { margin-top: 0; }
.dl dd.wrap { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; white-space: normal; }
.inline-tag { padding: 0 6px; border: 1px solid var(--border); border-radius: 4px; color: var(--text-2); font-size: 11.5px; }
.inline-tag b { color: var(--text); font-family: var(--font-mono); }
.progress-cell { display: inline-flex; align-items: center; gap: 8px; }
.progress { display: inline-block; width: 76px; height: 4px; border-radius: 2px; background: rgba(96, 156, 255, .14); overflow: hidden; }
.progress i { display: block; height: 100%; border-radius: 2px; background: linear-gradient(90deg, var(--c-cyan), var(--c-blue)); }
.text-fail { color: var(--fail); font-weight: 600; }
.stage-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.stage {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 10px 12px 10px 14px;
  border: 1px solid var(--border);
  border-left: 2px solid var(--tone);
  border-radius: 5px;
  background: rgba(11, 20, 38, .6);
  transition: border-color .12s, background .12s;
}
.stage:hover { border-color: var(--border-strong); background: var(--surface-2); }
.stage-title { display: flex; align-items: center; gap: 5px; color: var(--text-3); font-size: 12px; }
.stage-title svg { width: 12px; height: 12px; opacity: 0; transition: opacity .12s; }
.stage:hover .stage-title svg { opacity: .8; }
.stage strong { color: var(--tone); font-size: 24px; font-weight: 700; line-height: 1.2; }
.stage-note, .stage-line { color: var(--text-3); font-size: 11.5px; line-height: 1.5; overflow-wrap: anywhere; }
.stage-alert { display: flex; align-items: center; gap: 5px; margin-top: 4px; color: var(--warning); font-size: 11.5px; }
.stage-alert svg { width: 13px; height: 13px; flex: none; }
@media (max-width: 1280px) { .stage-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 860px) { .stage-grid { grid-template-columns: 1fr; } }
</style>
