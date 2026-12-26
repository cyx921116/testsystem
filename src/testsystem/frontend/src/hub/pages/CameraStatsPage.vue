<script setup lang="ts">
/**
 * 摄像头专项统计：整组最终通过率 / 一次通过率 FPY / 失败率、各步通过率与耗时对比、
 * Pillow 画质指标分布（只统计不判卡）、工站/操作员/产品拆解，以及失败抓图墙。
 */
import { computed, reactive, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { formatTime } from "../../lib/format";
import { hasFeature, session } from "../../stores/session";
import { fmtInt, fmtMs, fmtNum, fmtPct, periodText } from "../format";
import { usePolling } from "../composables/usePolling";
import { useScope } from "../composables/useScope";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions } from "../stores/options";
import type { CameraFailureItem, CameraMetricStat, CameraStats } from "../types";
import HubReportModal from "../components/HubReportModal.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import RangeFilter from "../components/RangeFilter.vue";
import Stamp from "../components/Stamp.vue";
import TrendChart from "../components/TrendChart.vue";

const METRICS: { key: string; label: string; digits: number }[] = [
  { key: "sharpness", label: "清晰度（拉普拉斯方差）", digits: 1 },
  { key: "brightness", label: "平均亮度（0~255）", digits: 1 },
  { key: "uniformity", label: "均匀度（中心/四角）", digits: 3 },
  { key: "contrast", label: "对比度（灰度 σ）", digits: 1 },
  { key: "red_green", label: "R/G 比值", digits: 3 },
  { key: "blue_green", label: "B/G 比值", digits: 3 },
];

const { range, product, station, key: scopeKey } = useScope();
const route = useRoute();
const router = useRouter();
const prefixInput = ref(String(route.query.prefix || "摄像头测试"));
const appliedPrefix = ref(prefixInput.value.trim() || "摄像头测试");
const selectedItem = ref("");

const { data, loading, busy, error, updatedAt, refresh } = usePolling<CameraStats>(
  () => api<CameraStats>(`/api/hub/stats/camera${buildQuery({
    range: range.value, product: product.value, station: station.value, site: siteParam(),
    prefix: appliedPrefix.value, failure_limit: 60,
  })}`),
  30000, () => [...scopeKey(), appliedPrefix.value],
);

const summary = computed(() => data.value?.summary ?? null);
const steps = computed(() => data.value?.steps ?? []);
const isAdmin = computed(() => session.user?.role === "admin");
const canRepair = computed(() => !hubConsole.cloud && hasFeature("reports"));
const modal = reactive({ open: false, no: "", site: "" });

function applyPrefix() {
  const next = prefixInput.value.trim() || "摄像头测试";
  prefixInput.value = next;
  appliedPrefix.value = next;
  selectedItem.value = "";
  void router.replace({ query: { ...route.query, prefix: next === "摄像头测试" ? undefined : next } });
}

function toggleItem(name: string) {
  selectedItem.value = selectedItem.value === name ? "" : name;
}

const selectedStepInfo = computed(() => steps.value.find((s) => s.item === selectedItem.value) ?? null);

const filteredFailures = computed(() => {
  const list = data.value?.failures ?? [];
  return selectedItem.value ? list.filter((entry) => entry.item_name === selectedItem.value) : list;
});

const trendLines = computed(() => [
  { key: "pass", name: "最终通过率", color: "var(--c-green)", values: data.value?.trend.pass_rate ?? [] },
  { key: "fpy", name: "一次通过率 FPY", color: "var(--c-cyan)", values: data.value?.trend.fpy_rate ?? [] },
]);
const trendBars = computed(() => [
  { key: "runs", name: "测试台数", color: "var(--c-slate, #64748b)", values: data.value?.trend.runs ?? [] },
]);

function imageUrl(entry: CameraFailureItem, filename: string): string {
  return `/api/reports/${encodeURIComponent(entry.report_no)}/images/${encodeURIComponent(filename)}${buildQuery({ site: entry.site || undefined })}`;
}

const qualityColumns = computed(() => {
  const baseKeys = new Set(METRICS.map((m) => m.key));
  const extra: { key: string; label: string; digits: number }[] = [];
  const seen = new Set<string>();
  for (const step of steps.value) {
    for (const key of Object.keys(step.quality || {})) {
      if (!baseKeys.has(key) && !seen.has(key)) {
        seen.add(key);
        extra.push({ key, label: data.value?.quality_labels?.[key] || key, digits: 2 });
      }
    }
  }
  return [...METRICS, ...extra];
});

function metricOf(stepQuality: Record<string, CameraMetricStat>, key: string): CameraMetricStat | undefined {
  return stepQuality[key];
}

function openReport(entry: CameraFailureItem) {
  modal.no = entry.report_no;
  modal.site = entry.site;
  modal.open = true;
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="30" />
        <span v-if="data">{{ periodText(data.period.since, data.period.until) }}</span>
        <form class="prefix-form" @submit.prevent="applyPrefix">
          <label>测试项前缀</label>
          <input v-model="prefixInput" class="input" type="text" maxlength="64" placeholder="摄像头测试">
          <button class="btn btn-secondary btn-small" type="submit">应用</button>
        </form>
        <span v-if="selectedItem" class="filter-chip">
          已选：{{ selectedItem }}
          <button type="button" title="取消筛选" @click="selectedItem = ''">×</button>
        </span>
      </div>
      <RangeFilter v-model:range="range" v-model:product="product" v-model:station="station" :products="hubOptions.products" :stations="hubOptions.stations" />
    </div>

    <div class="notice note-line">
      默认按「摄像头测试」前缀匹配这 6 个测试项。一次通过率（FPY）要求全部项第一次尝试就 PASS；重试后通过只计入最终通过率。画质指标由 <b>Hub 对上传抓图</b>用 Pillow 自动计算，<b>只记录统计、暂不参与合格判定，也不改动测试脚本里的人工判定</b>，可先观察 P10~P90 分布再定阈值。
    </div>

    <div class="kpi-grid">
      <KpiCard label="参与统计台数" :value="summary?.runs" unit="台" accent="var(--c-cyan)" :loading="loading" :sub="summary ? `最终全过 ${fmtInt(summary.pass_runs)} · 未全过 ${fmtInt(summary.fail_runs)}` : '按报告合并整组摄像头项'" />
      <KpiCard label="最终通过率" :value="summary?.pass_rate" :digits="1" unit="%" accent="var(--c-green)" :loading="loading" :sub="`失败率 ${fmtPct(summary?.fail_rate)}`" />
      <KpiCard label="一次通过率 FPY" :value="summary?.fpy_rate" :digits="1" unit="%" accent="var(--c-blue)" :loading="loading" :sub="summary ? `一次全过 ${fmtInt(summary.fpy_runs)} 台` : '全部项首次尝试即通过'" />
      <KpiCard label="失败率" :value="summary?.fail_rate" :digits="1" unit="%" accent="var(--c-rose)" :loading="loading" :sub="summary ? `失败/未全过 ${fmtInt(summary.fail_runs)} 台` : ''" />
      <KpiCard label="单台平均耗时" :text="fmtMs(summary?.avg_duration_ms)" accent="var(--c-violet)" :loading="loading" :sub="summary ? `P95 ${fmtMs(summary.p95_duration_ms)}（不含弹窗等待）` : '摄像头项耗时合计'" />
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="STEPS" title="各步测试项通过率 / 失败率 / 耗时" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh">
        <div class="table-wrap">
          <table class="data-table steps-table">
            <thead>
              <tr>
                <th>测试项（点选可过滤失败图）</th><th class="num">执行</th><th class="num">通过</th><th class="num">失败</th>
                <th class="num">失败率</th><th class="num">通过率</th><th class="num">一次通过率</th><th class="num">重试率</th>
                <th class="num">平均耗时</th><th class="num">P95 耗时</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in steps" :key="row.item" class="clickable-row" :class="{ selected: row.item === selectedItem }" @click="toggleItem(row.item)">
                <td :title="row.item"><span class="sn-primary">{{ row.item }}</span></td>
                <td class="num">{{ fmtInt(row.tests) }}</td>
                <td class="num pass-text">{{ fmtInt(row.pass) }}</td>
                <td class="num fail-text">{{ fmtInt(row.fail) }}</td>
                <td class="num" :class="{ 'fail-text': (row.fail_rate ?? 0) > 0 }"><b>{{ fmtPct(row.fail_rate) }}</b></td>
                <td class="num">{{ fmtPct(row.pass_rate) }}</td>
                <td class="num">{{ fmtPct(row.first_pass_rate) }}</td>
                <td class="num">{{ fmtPct(row.retry_rate) }}</td>
                <td class="num">{{ fmtMs(row.avg_duration_ms) }}</td>
                <td class="num">{{ fmtMs(row.p95_duration_ms) }}</td>
              </tr>
              <tr v-if="!steps.length && !loading"><td colspan="10" class="empty-cell">区间内没有匹配「{{ data?.prefix || appliedPrefix }}」的测试项记录。可调整测试项前缀或时间范围。</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel class="span-12" eyebrow="IMAGE QUALITY" title="画质指标分布（客观自动计算，暂未硬卡）" :loading="loading" :error="error" :keep-content="!!data">
        <div class="table-wrap">
          <table class="data-table quality-table">
            <thead>
              <tr><th>测试项</th><th v-for="m in qualityColumns" :key="m.key">{{ m.label }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="row in steps" :key="row.item">
                <td>{{ row.item }}</td>
                <td v-for="m in qualityColumns" :key="m.key">
                  <template v-if="metricOf(row.quality, m.key)">
                    <strong class="mono">{{ fmtNum(metricOf(row.quality, m.key)!.mean, m.digits) }}</strong>
                    <span class="sn-secondary">P10 {{ fmtNum(metricOf(row.quality, m.key)!.p10, m.digits) }} / P90 {{ fmtNum(metricOf(row.quality, m.key)!.p90, m.digits) }}</span>
                    <span class="sn-secondary">n={{ metricOf(row.quality, m.key)!.n }} · 极值 {{ fmtNum(metricOf(row.quality, m.key)!.min, m.digits) }}~{{ fmtNum(metricOf(row.quality, m.key)!.max, m.digits) }}</span>
                  </template>
                  <span v-else class="muted">—</span>
                </td>
              </tr>
              <tr v-if="!steps.length && !loading"><td :colspan="qualityColumns.length + 1" class="empty-cell">暂无画质指标样本（需对应步骤的抓图已随报告上传到 Hub，例如「下载图像核对」项）。</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel class="span-7" eyebrow="TREND" title="整组通过率与一次通过率趋势" :loading="loading" :error="error" :keep-content="!!data">
        <TrendChart :labels="data?.trend.labels ?? []" :bars="trendBars" :lines="trendLines" :height="220" />
      </Panel>

      <Panel class="span-5" eyebrow="FAIL MESSAGES" :title="selectedStepInfo ? `失败信息 · ${selectedStepInfo.item}` : '失败信息 Top（全部匹配项）'" :keep-content="!!data">
        <template v-if="selectedStepInfo">
          <ul v-if="selectedStepInfo.fail_messages.length" class="msg-list">
            <li v-for="msg in selectedStepInfo.fail_messages" :key="msg.message"><span>{{ msg.message || '（无失败信息）' }}</span><b>{{ msg.count }} 次</b></li>
          </ul>
          <p v-else class="muted">该测试项区间内没有失败记录。</p>
        </template>
        <ul v-else class="msg-list">
          <li v-for="row in steps.filter((s) => s.fail > 0).slice(0, 8)" :key="row.item">
            <span>{{ row.item }}<small class="sn-secondary">通过率 {{ fmtPct(row.pass_rate) }} · 一次通过 {{ fmtPct(row.first_pass_rate) }}</small></span><b>{{ row.fail }} 败</b>
          </li>
          <li v-if="!steps.some((s) => s.fail > 0)" class="muted-line">区间内没有失败项。</li>
        </ul>
      </Panel>

      <Panel class="span-4" eyebrow="BY STATION" title="按工站对比" :keep-content="!!data">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>工站</th><th class="num">台数</th><th class="num">通过率</th><th class="num">FPY</th></tr></thead>
            <tbody>
              <tr v-for="g in data?.by_station ?? []" :key="g.station"><td>{{ g.station || '—' }}</td><td class="num">{{ g.runs }}</td><td class="num">{{ fmtPct(g.pass_rate) }}</td><td class="num">{{ fmtPct(g.fpy_rate) }}</td></tr>
              <tr v-if="!(data?.by_station.length)"><td colspan="4" class="empty-cell">暂无数据</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel class="span-4" eyebrow="BY OPERATOR" title="按操作员对比" :keep-content="!!data">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>操作员</th><th class="num">台数</th><th class="num">通过率</th><th class="num">FPY</th></tr></thead>
            <tbody>
              <tr v-for="g in data?.by_operator ?? []" :key="g.operator"><td>{{ g.operator || '—' }}</td><td class="num">{{ g.runs }}</td><td class="num">{{ fmtPct(g.pass_rate) }}</td><td class="num">{{ fmtPct(g.fpy_rate) }}</td></tr>
              <tr v-if="!(data?.by_operator.length)"><td colspan="4" class="empty-cell">暂无数据</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel class="span-4" eyebrow="BY PRODUCT" title="按产品型号对比" :keep-content="!!data">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>型号</th><th class="num">台数</th><th class="num">通过率</th><th class="num">FPY</th></tr></thead>
            <tbody>
              <tr v-for="g in data?.by_product ?? []" :key="g.product_model"><td>{{ g.product_model || '—' }}</td><td class="num">{{ g.runs }}</td><td class="num">{{ fmtPct(g.pass_rate) }}</td><td class="num">{{ fmtPct(g.fpy_rate) }}</td></tr>
              <tr v-if="!(data?.by_product.length)"><td colspan="4" class="empty-cell">暂无数据</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel class="span-12" eyebrow="FAILURE GALLERY" :title="`失败抓图墙（${filteredFailures.length}${selectedItem ? ' · 已按所选测试项过滤' : ''}）`" :keep-content="!!data">
        <div v-if="filteredFailures.length" class="fail-gallery">
          <article v-for="(entry, idx) in filteredFailures" :key="`${entry.report_no}-${entry.item_id}-${idx}`" class="fail-card">
            <div v-if="entry.images.length" class="fail-thumbs">
              <a v-for="img in entry.images" :key="img.filename" :href="imageUrl(entry, img.filename)" target="_blank" rel="noopener" :title="`打开原图：${img.name}`">
                <img :src="imageUrl(entry, img.filename)" :alt="img.name" loading="lazy">
              </a>
            </div>
            <div v-else class="fail-noimg">无对应抓图文件（旧报告或抓图未保存）</div>
            <div class="fail-body">
              <div class="fail-head"><b class="mono">{{ entry.sn || '—' }}</b><span class="badge-fail">{{ entry.status === 'FAIL' ? 'FAIL' : entry.status }}</span></div>
              <div class="sn-primary">{{ entry.item_name }}</div>
              <div class="sn-secondary">工站 {{ entry.station || '—' }} · {{ formatTime(entry.finished_at) }}</div>
              <div v-if="entry.quality && typeof entry.quality.sharpness === 'number'" class="sn-secondary">清晰度 {{ fmtNum(entry.quality.sharpness, 1) }} · 亮度 {{ fmtNum(entry.quality.brightness, 1) }}</div>
              <div v-if="entry.message" class="fail-msg" :title="entry.message">{{ entry.message }}</div>
              <div class="fail-actions">
                <a v-if="entry.images.length" class="text-button" :href="imageUrl(entry, entry.images[0].filename)" target="_blank" rel="noopener">看大图</a>
                <button class="text-button" type="button" @click="openReport(entry)">查看报告详情</button>
              </div>
            </div>
          </article>
        </div>
        <p v-else class="muted-line">区间内暂无失败的摄像头测试项（或所选过滤条件下没有失败记录）。</p>
      </Panel>
    </div>

    <HubReportModal
      :open="modal.open" :report-no="modal.no" :site="modal.site" :is-admin="isAdmin" :can-repair="canRepair"
      @close="modal.open = false" @changed="refresh"
    />
  </div>
</template>

<style scoped>
.note-line { margin-bottom: 12px; font-size: 12.5px; }
.prefix-form { display: inline-flex; align-items: center; gap: 6px; }
.prefix-form .input { width: 130px; height: 30px; padding: 0 8px; font-size: 12.5px; }
.steps-table tbody tr.clickable-row { cursor: pointer; }
.steps-table tbody tr.selected { background: var(--surface-3); outline: 1px solid var(--c-cyan); }
.pass-text { color: var(--pass); }
.fail-text { color: var(--fail); }
.muted { color: var(--text-3); }
.quality-table th, .quality-table td { min-width: 135px; }
.quality-table th:first-child, .quality-table td:first-child { min-width: 210px; }
.msg-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.msg-list li { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; font-size: 12.5px; padding-bottom: 8px; border-bottom: 1px dashed var(--border); }
.msg-list li b { white-space: nowrap; }
.muted-line { color: var(--text-3); font-size: 12.5px; margin: 4px 0; }
.empty-cell { text-align: center; color: var(--text-3); padding: 18px !important; }
.fail-gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 12px; }
.fail-card { border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; background: var(--surface-2); display: flex; flex-direction: column; }
.fail-thumbs { display: flex; gap: 6px; padding: 8px; background: #000; flex-wrap: wrap; }
.fail-thumbs a { flex: 1 1 110px; height: 110px; display: flex; align-items: center; justify-content: center; }
.fail-thumbs img { width: 100%; height: 110px; object-fit: contain; }
.fail-noimg { height: 80px; display: flex; align-items: center; justify-content: center; color: var(--text-3); font-size: 12px; background: var(--surface-3); }
.fail-body { padding: 10px 12px; display: flex; flex-direction: column; gap: 4px; }
.fail-head { display: flex; justify-content: space-between; align-items: center; }
.badge-fail { color: var(--fail); font-size: 11px; font-weight: 700; }
.fail-msg { color: var(--fail); font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fail-actions { display: flex; gap: 14px; margin-top: 6px; }
</style>
