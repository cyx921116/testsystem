<script setup lang="ts">
/**
 * 烧录统计：烧录记录与烧录台任务的成功率、耗时、排队时长，趋势，失败原因，进行中的任务，
 * 按固件 / 后端 / 目标 / 产品 / 工站 / 操作员 / 状态。
 */
import { computed, ref } from "vue";
import { api } from "../../lib/api";
import { fmtInt, fmtMs, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { FlashGroup, FlashStats } from "../types";
import FlashGroupTable from "../components/FlashGroupTable.vue";
import HBarList from "../components/HBarList.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

const { range, product, station, key } = useScope();
const { data, loading, busy, error, updatedAt, refresh } = usePolling<FlashStats>(
  () => api<FlashStats>(`/api/hub/stats/flash${buildQuery({ range: range.value, product: product.value, station: station.value, site: siteParam() })}`),
  30000, key,
);

const d = computed(() => data.value);
const points = computed(() => d.value?.trend.points ?? []);
const trendBars = computed(() => [
  { key: "ok", name: "成功记录", color: "var(--c-green)", values: points.value.map((point) => point.records_ok) },
  { key: "fail", name: "失败记录", color: "var(--c-rose)", values: points.value.map((point) => point.fail) },
]);
const trendLines = computed(() => [
  { key: "rate", name: "成功率", color: "var(--c-cyan)", values: points.value.map((point) => point.rate) },
]);
const reasons = computed(() =>
  (d.value?.reasons ?? []).map((item) => ({ name: item.message || "（没有原因）", count: item.count, sub: item.example, tone: "var(--c-rose)" })));
const jobReasons = computed(() =>
  (d.value?.job_reasons ?? []).map((item) => ({ name: item.message || "（没有原因）", count: item.count, sub: `${item.status} · ${item.example}`, tone: "var(--c-amber)" })));
const statusRows = computed(() =>
  (d.value?.by_status ?? []).map((item) => ({
    name: item.status, count: item.count, tone: item.status === "OK" ? "var(--c-green)" : item.status === "FAIL" ? "var(--c-rose)" : "var(--c-amber)",
  })));

const showSite = computed(() => hubConsole.cloud && !hubConsole.site);
const GROUPS = [
  { key: "by_backend", label: "按烧录后端", nameKey: "backend", title: "烧录后端" },
  { key: "by_target", label: "按目标器件", nameKey: "target", title: "目标器件" },
  { key: "by_product", label: "按产品", nameKey: "product_model", title: "产品型号" },
  { key: "by_station", label: "按工站", nameKey: "station_name", title: "工站" },
  { key: "by_operator", label: "按操作员", nameKey: "operator", title: "操作员" },
] as const;
type GroupKey = (typeof GROUPS)[number]["key"];
const group = ref<GroupKey>("by_backend");
const groupDef = computed(() => GROUPS.find((item) => item.key === group.value) ?? GROUPS[0]);
/** 当前分组的数据行（各个分组表的行结构相同，只是名称字段不同） */
type GroupRow = FlashGroup & Record<string, string | number | null>;
const groupRows = computed(() => (d.value ? (d.value[group.value] as GroupRow[]) : []));

const JOB_STATUS: Record<string, string> = { QUEUED: "排队中", RUNNING: "烧录中", OK: "成功", FAIL: "失败", CANCELLED: "已取消" };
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
      <KpiCard label="烧录记录" :value="d?.summary.records" unit="条" :loading="loading" accent="var(--c-cyan)" :sub="d ? `成功 ${fmtInt(d.summary.ok)} · 失败 ${fmtInt(d.summary.fail)}` : ''" />
      <KpiCard label="烧录成功率" :value="d?.summary.rate" :digits="1" unit="%" :loading="loading" accent="var(--c-green)" sub="成功的烧录记录 / 全部烧录记录" />
      <KpiCard label="平均烧录耗时" :text="d ? fmtMs(d.summary.avg_duration_ms) : '—'" :loading="loading" accent="var(--c-blue)" sub="单条烧录记录" />
      <KpiCard label="烧录台任务" :value="d?.summary.jobs" unit="个" :loading="loading" accent="var(--c-violet)" :sub="d ? `进行中 ${fmtInt(d.summary.active)} · 手动 ${fmtInt(d.summary.manual_jobs)} · 流程触发 ${fmtInt(d.summary.auto_jobs)}` : ''" />
      <KpiCard label="任务成功率" :value="d?.summary.job_rate" :digits="1" unit="%" :loading="loading" accent="var(--c-green)" :sub="d ? `成功 ${fmtInt(d.summary.jobs_ok)} · 失败 ${fmtInt(d.summary.jobs_fail)} · 取消 ${fmtInt(d.summary.jobs_cancelled)}` : ''" />
      <KpiCard label="排队 / 运行" :text="d ? `${d.summary.jobs ? fmtMs(d.summary.avg_queue_ms) : '—'} / ${d.summary.jobs ? fmtMs(d.summary.avg_run_ms) : '—'}` : '—'" :loading="loading" accent="var(--c-amber)" sub="烧录台任务平均排队时长 / 运行时长" />
    </div>

    <div class="grid">
      <Panel class="span-6" eyebrow="TREND" title="烧录趋势" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">柱：烧录记录 · 线：成功率</span></template>
        <template v-if="d">
          <TrendChart v-if="points.some((point) => point.records > 0)" :labels="d.trend.labels" :bars="trendBars" :lines="trendLines" :height="226" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有烧录记录</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="RECORD FAILURES" title="烧录失败原因" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="reasons.length" :items="reasons" />
          <div v-else class="panel-state state-empty"><b>没有失败的烧录记录</b></div>
        </template>
      </Panel>
      <Panel class="span-3" eyebrow="JOB FAILURES" title="烧录台任务失败原因" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="jobReasons.length" :items="jobReasons" />
          <div v-else class="panel-state state-empty"><b>没有失败的烧录台任务</b></div>
        </template>
      </Panel>
    </div>

    <div v-if="d?.active_jobs.length" class="grid">
      <Panel class="span-12" eyebrow="ACTIVE" :title="`进行中的烧录任务（${d.active_jobs.length}）`" :error="error" :keep-content="!!data" :busy="busy" :pad="false">
        <template v-if="d">
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th v-if="showSite">站点</th><th>工站</th><th>SN</th><th>固件</th><th>产品</th><th>后端</th><th>状态</th><th class="num">进度</th><th>信息</th><th>操作员</th></tr></thead>
              <tbody>
                <tr v-for="(job, index) in d.active_jobs" :key="`${job.site}-${job.station_code}-${index}`">
                  <td v-if="showSite">{{ job.site }}</td>
                  <td>{{ job.station_code }}</td>
                  <td class="mono">{{ job.sn || "—" }}</td>
                  <td><span class="cell-main">{{ job.firmware_name || "—" }}</span><span class="cell-sub mono">{{ job.firmware_version }}</span></td>
                  <td>{{ job.product_model || "—" }}</td>
                  <td>{{ job.backend || "—" }}</td>
                  <td><span class="badge" :class="job.status === 'RUNNING' ? 'badge-running' : 'badge-pending'">{{ JOB_STATUS[job.status] || job.status }}</span></td>
                  <td class="num"><span class="progress"><i :style="{ width: `${Math.min(100, Math.max(0, job.progress))}%` }" /></span> {{ job.progress }}%</td>
                  <td><span class="cell-main" :title="job.message">{{ job.message || "—" }}</span></td>
                  <td>{{ job.operator || "—" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-7" eyebrow="BY FIRMWARE" title="按固件" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <FlashGroupTable :rows="d.by_firmware" name-key="firmware_name" name-title="固件" sub-key="firmware_version" sub-title="版本" :site="showSite" empty="统计区间内没有烧录记录" />
        </template>
      </Panel>
      <Panel class="span-5" eyebrow="BY STATUS" title="烧录台任务状态" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template v-if="d">
          <HBarList v-if="statusRows.length" :items="statusRows" />
          <div v-else class="panel-state state-empty"><b>统计区间内没有烧录台任务</b></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" :eyebrow="groupDef.label.toUpperCase()" :title="groupDef.label" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template #tools>
          <div class="seg">
            <button v-for="item in GROUPS" :key="item.key" type="button" :class="{ active: group === item.key }" @click="group = item.key">{{ item.label }}</button>
          </div>
        </template>
        <template v-if="d">
          <FlashGroupTable :rows="groupRows" :name-key="groupDef.nameKey" :name-title="groupDef.title" :site="showSite" :empty="`统计区间内没有${groupDef.label.slice(1)}的烧录数据`" />
        </template>
      </Panel>
    </div>
  </div>
</template>
