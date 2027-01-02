<script setup lang="ts">
/**
 * 整机时长统计：区间内测完全部测试项的 SN 机器的整机耗时——顶部时长指标、时长分布、
 * 按流程汇总与按（站点, SN, 流程）的明细表，点 SN 可跳到「SN 追溯」看这台机器的完整测试过程。
 */
import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { fmtInt, fmtMs, fmtPct, fmtTime, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { SnDurationStats } from "../types";
import HBarList from "../components/HBarList.vue";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";

const { range, product, station, key: scopeKey } = useScope();
const route = useRoute();
const router = useRouter();

/** 选中的流程 uid（空 = 全部流程）；记在地址栏里方便分享 */
const flowUid = ref(String(route.query.flow_uid || ""));
watch(() => route.query.flow_uid, (value) => {
  const next = String(value || "");
  if (next !== flowUid.value) flowUid.value = next;
});

function pickFlow(value: string) {
  flowUid.value = value;
  void router.replace({
    query: { ...route.query, range: range.value, product: product.value || undefined, station: station.value || undefined, flow_uid: value || undefined },
  });
}

const { data, loading, busy, error, updatedAt, refresh } = usePolling<SnDurationStats>(
  () => api<SnDurationStats>(`/api/hub/stats/sn-duration${buildQuery({ range: range.value, product: product.value, station: station.value, flow_uid: flowUid.value, site: siteParam() })}`),
  30000, () => [...scopeKey(), flowUid.value],
);

const d = computed(() => data.value);
const summary = computed(() => d.value?.summary);
const selectedFlowName = computed(() =>
  (d.value?.flow_options ?? []).find((option) => option.flow_uid === flowUid.value)?.flow_name || flowUid.value,
);
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);

const histogramItems = computed(() => (d.value?.histogram ?? []).map((bucket) => ({
  name: bucket.name, count: bucket.count,
})));

const q = ref("");
const sortBy = ref<"avg" | "last" | "runs" | "sn">("avg");
const snRows = computed(() => {
  const needle = q.value.trim().toLowerCase();
  const rows = (d.value?.sns ?? []).filter((row) => !needle || [row.sn, row.flow_name, row.product_model, row.station_code]
    .some((field) => field.toLowerCase().includes(needle)));
  return [...rows].sort((a, b) => {
    if (sortBy.value === "sn") return a.sn.localeCompare(b.sn);
    if (sortBy.value === "runs") return b.runs - a.runs || (b.avg_ms ?? 0) - (a.avg_ms ?? 0);
    if (sortBy.value === "last") return b.last_finished_at.localeCompare(a.last_finished_at);
    return (b.avg_ms ?? 0) - (a.avg_ms ?? 0);
  });
});

function goTrace(sn: string) {
  void router.push({ path: "/trace", query: { sn } });
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="30" />
        <span v-if="d">{{ periodText(d.period.since, d.period.until) }}</span>
        <span v-if="flowUid" class="filter-chip">
          流程：{{ selectedFlowName }}<button type="button" title="查看全部流程" @click="pickFlow('')"><Icon name="close" /></button>
        </span>
      </div>
      <div class="toolbar-actions">
        <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" />
        <select class="input" aria-label="测试流程" :value="flowUid" @change="pickFlow(($event.target as HTMLSelectElement).value)">
          <option value="">全部流程</option>
          <option v-for="option in d?.flow_options ?? []" :key="option.flow_uid" :value="option.flow_uid">{{ option.flow_name }}</option>
        </select>
      </div>
    </div>

    <p class="scope-note">
      只统计区间内未删除的正式报告：至少执行了 1 个测试项，且没有“未执行”或尚未结束的测试项、运行没有中断/异常记录；
      流程里主动屏蔽的项不算漏测。时长取报告整机运行时长（开始测试到整机收尾）。
    </p>

    <div class="kpi-grid">
      <KpiCard label="完成测试 SN 数" :value="summary?.sns" unit="台" :loading="loading" accent="var(--c-cyan)" :sub="summary ? `覆盖 ${fmtInt(summary.flows)} 个测试流程` : ''" />
      <KpiCard label="完整测试台次" :value="summary?.runs" unit="次" :loading="loading" accent="var(--c-blue)" :sub="summary ? `全部项 PASS 的占 ${fmtPct(summary.pass_rate)}` : ''" />
      <KpiCard label="平均整机时长" :text="fmtMs(summary?.avg_ms)" :loading="loading" accent="var(--c-violet)" sub="按完整测试台次求平均" />
      <KpiCard label="中位时长 P50" :text="fmtMs(summary?.p50_ms)" :loading="loading" accent="var(--c-green)" sub="一半的完整测试快于此时长" />
      <KpiCard label="P90 时长" :text="fmtMs(summary?.p90_ms)" :loading="loading" accent="var(--c-amber)" sub="90% 的完整测试不超过此时长" />
      <KpiCard label="最长整机时长" :text="fmtMs(summary?.max_ms)" :loading="loading" accent="var(--c-rose)" :sub="summary ? `最短 ${fmtMs(summary.min_ms)}` : ''" />
    </div>

    <div v-if="d?.truncated || (d && d.sn_total > d.sns.length)" class="notice warning">
      <template v-if="d?.truncated">区间内完整运行记录较多，本次只取了最近一部分明细参与汇总；建议缩小时间范围或按流程筛选。</template>
      <template v-else>SN 明细行数较多，表格最多展示 {{ fmtInt(d.sns.length) }} 行（共 {{ fmtInt(d.sn_total) }} 行），上方统计与流程汇总仍按全部行计算。</template>
    </div>

    <div class="grid">
      <Panel class="span-4" eyebrow="DISTRIBUTION" title="整机时长分布" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <template #tools><span class="panel-note">按整机耗时区间分桶</span></template>
        <template v-if="d">
          <HBarList v-if="histogramItems.length" :items="histogramItems" />
          <div v-else class="panel-state state-empty"><b>区间内没有完整测完全部测试项的记录</b><span>中途停止、含未执行项或回收站里的报告不计入</span></div>
        </template>
      </Panel>
      <Panel class="span-8" eyebrow="BY FLOW" title="按流程汇总" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template #tools><span class="panel-note">按完整测试台次从多到少 · 点一行只看这套流程</span></template>
        <template v-if="d">
          <div v-if="d.flows.length" class="table-wrap flow-scroll">
            <table class="data-table">
              <thead><tr><th>测试流程</th><th class="num">完整台次</th><th class="num">SN 数</th><th class="num">通过率</th><th class="num">平均时长</th><th class="num">P50</th><th class="num">最短 ~ 最长</th></tr></thead>
              <tbody>
                <tr v-for="row in d.flows" :key="row.flow_uid || row.flow_name" class="clickable" :class="{ selected: flowUid && row.flow_uid === flowUid }" @click="pickFlow(row.flow_uid === flowUid ? '' : row.flow_uid)">
                  <td>{{ row.flow_name }}</td>
                  <td class="num">{{ fmtInt(row.runs) }}</td>
                  <td class="num">{{ fmtInt(row.sns) }}</td>
                  <td class="num">{{ fmtPct(row.pass_rate) }}</td>
                  <td class="num">{{ fmtMs(row.avg_ms) }}</td>
                  <td class="num">{{ fmtMs(row.p50_ms) }}</td>
                  <td class="num">{{ fmtMs(row.min_ms) }} ~ {{ fmtMs(row.max_ms) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>暂无按流程汇总数据</b></div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="BY SN" title="SN 整机时长明细" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template #tools>
          <div class="table-tools">
            <input v-model="q" class="input search-input" type="search" placeholder="搜索 SN / 流程 / 产品 / 工站" aria-label="搜索 SN 明细" />
            <select v-model="sortBy" class="input sort-select" aria-label="排序方式">
              <option value="avg">按平均时长（从长到短）</option>
              <option value="last">按最近完成时间（从新到旧）</option>
              <option value="runs">按完整测试次数（从多到少）</option>
              <option value="sn">按 SN 排序</option>
            </select>
            <span class="panel-note">{{ q.trim() ? `筛选出 ${fmtInt(snRows.length)} / ${fmtInt(d?.sns.length ?? 0)} 行` : `共 ${fmtInt(d?.sn_total ?? 0)} 行` }}</span>
          </div>
        </template>
        <template v-if="d">
          <div v-if="snRows.length" class="table-wrap sn-scroll">
            <table class="data-table">
              <thead><tr>
                <th>SN</th><th v-if="showSite">站点</th><th>测试流程</th><th>产品</th><th>最近工站</th>
                <th class="num">完整次数</th><th class="num">通过率</th><th class="num">平均时长</th><th class="num">最短</th><th class="num">最长</th>
                <th class="num">最近一次</th><th>最近完成时间</th><th>操作</th>
              </tr></thead>
              <tbody>
                <tr v-for="row in snRows" :key="`${row.site}-${row.sn}-${row.flow_uid || row.flow_name}`">
                  <td class="mono"><button class="text-button mono-link" type="button" title="查看该 SN 的完整追溯记录" @click="goTrace(row.sn)">{{ row.sn }}</button></td>
                  <td v-if="showSite">{{ row.site }}</td>
                  <td>{{ row.flow_name }}</td>
                  <td class="mono">{{ row.product_model || "—" }}</td>
                  <td class="mono">{{ row.station_code || "—" }}</td>
                  <td class="num">{{ fmtInt(row.runs) }}</td>
                  <td class="num">{{ fmtPct(row.pass_rate) }}</td>
                  <td class="num">{{ fmtMs(row.avg_ms) }}</td>
                  <td class="num">{{ fmtMs(row.min_ms) }}</td>
                  <td class="num">{{ fmtMs(row.max_ms) }}</td>
                  <td class="num" :class="row.last_status === 'PASS' ? 'text-pass' : 'text-fail'">{{ fmtMs(row.last_ms) }}</td>
                  <td class="mono">{{ fmtTime(row.last_finished_at) }}</td>
                  <td><button class="text-button" type="button" @click="goTrace(row.sn)">追溯 SN</button></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>{{ d.sns.length ? "没有匹配搜索条件的 SN" : "区间内没有完整测完全部测试项的机器" }}</b><span v-if="d.sns.length">换个关键词或清空搜索框试试</span></div>
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.scope-note { margin: -4px 0 12px; color: var(--text-3); font-size: 12px; line-height: 1.6; }
.notice { margin-bottom: 12px; }
.table-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.search-input { width: 230px; height: 28px; font-size: 12px; }
.sort-select { width: 190px; height: 28px; font-size: 12px; }
.flow-scroll { max-height: 380px; overflow-y: auto; }
.sn-scroll { max-height: 640px; overflow: auto; }
.data-table tr.selected td { background: var(--primary-soft); color: var(--primary-strong); }
.mono-link { font-family: inherit; font-weight: 600; }
</style>
