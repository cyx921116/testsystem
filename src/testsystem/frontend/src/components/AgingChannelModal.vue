<script setup lang="ts">
/**
 * 老化通道详情弹窗：最近一轮各测试项结果、监控变量的趋势曲线与统计、逐轮记录（失败/停止的轮次可展开看明细）、
 * 导出本通道 CSV。通道运行时曲线和记录跟着轮询刷新。
 */
import { computed, onUnmounted, reactive, ref, watch } from "vue";
import { api, apiDownload } from "../lib/api";
import { metricColors } from "../lib/constants";
import { displayValue, formatDuration, formatTime } from "../lib/format";
import type { AgingCycle, AgingCycleDetail, AgingChannel, AgingJob, AgingStepResult, TrendSeries } from "../lib/types";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";
import Pager from "./Pager.vue";
import StatusBadge from "./StatusBadge.vue";
import TrendChart from "./TrendChart.vue";

const props = defineProps<{ channel: AgingChannel; job: AgingJob }>();
const emit = defineEmits<{ close: [] }>();

/** 轮次记录表每页条数；趋势图最多取最近多少轮 */
const PAGE_SIZE = 50;
const CHART_LIMIT = 1500;
/** 最多同时叠加几条曲线（多了看不清） */
const MAX_SERIES = 6;

const selectedMetrics = ref<string[]>([]);
const filter = ref<"" | "FAIL" | "STOPPED">("");
const offset = ref(0);
const rows = ref<AgingCycle[]>([]);
const total = ref(0);
const failedTotal = ref(0);
const chartRows = ref<AgingCycle[]>([]);
const expanded = ref<number | null>(null);
const details = reactive<Record<number, AgingStepResult[] | null>>({});
let timer: number | undefined;
let chartSeq = 0;
let rowsSeq = 0;
let disposed = false;

/** 可选的监控变量：任务指定的 + 运行中记录到的 */
const metricOptions = computed(() => {
  const names = [...props.job.config.metrics, ...Object.keys(props.channel.stats), ...Object.keys(props.channel.values)];
  return [...new Set(names)];
});
const clock = computed(() => {
  const totalSeconds = Math.max(0, Math.floor(props.channel.elapsed_s));
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(Math.floor(totalSeconds / 3600))}:${pad(Math.floor((totalSeconds % 3600) / 60))}:${pad(totalSeconds % 60)}`;
});

// 默认画前三个变量；变量列表变了（换了通道）就去掉已经不存在的
watch(metricOptions, (options) => {
  const kept = selectedMetrics.value.filter((name) => options.includes(name));
  selectedMetrics.value = kept.length ? kept.slice(0, MAX_SERIES) : options.slice(0, 3);
}, { immediate: true });

function timeOnly(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleTimeString("zh-CN", { hour12: false });
}

function metricText(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? String(Number(value.toPrecision(5))) : "—";
}

/** 曲线：接口返回的是新的在前，画图要按轮次先后排 */
const ordered = computed(() => [...chartRows.value].reverse());
const chartSeries = computed<TrendSeries[]>(() =>
  selectedMetrics.value.map((name, index) => ({
    name,
    color: metricColors[index % metricColors.length],
    points: ordered.value.map((item) => (typeof item.values[name] === "number" ? item.values[name] : NaN)),
  })),
);
const chartLabels = computed(() => ordered.value.map((item) => timeOnly(item.started_at)));

async function loadChart() {
  const ticket = ++chartSeq;
  try {
    const data = await api<{ items: AgingCycle[] }>(`/api/aging/jobs/${props.job.id}/channels/${props.channel.channel_no}/cycles?limit=${CHART_LIMIT}`);
    if (disposed || ticket !== chartSeq) return;
    chartRows.value = data.items;
  } catch { /* 轮询失败不打扰：下一轮再取 */ }
}

/** 拉一页轮次记录。轮询刷新（keepExpanded）时保留正在看的那一行；它翻出了本页才收起。 */
async function loadRows(keepExpanded = false) {
  const ticket = ++rowsSeq;
  const query = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset.value) });
  if (filter.value) query.set("status", filter.value);
  try {
    const data = await api<{ items: AgingCycle[]; total: number; failed: number }>(
      `/api/aging/jobs/${props.job.id}/channels/${props.channel.channel_no}/cycles?${query}`,
    );
    if (disposed || ticket !== rowsSeq) return;
    rows.value = data.items;
    total.value = data.total;
    failedTotal.value = data.failed;
    if (!keepExpanded || !rows.value.some((row) => row.id === expanded.value)) expanded.value = null;
  } catch (error) {
    if (!disposed && ticket === rowsSeq) toast((error as Error).message, "error");
  }
}

async function toggleRow(row: AgingCycle) {
  if (row.status === "PASS") return;
  if (expanded.value === row.id) {
    expanded.value = null;
    return;
  }
  expanded.value = row.id;
  if (!(row.id in details)) {
    try {
      const detail = await api<AgingCycleDetail>(`/api/aging/jobs/${props.job.id}/cycles/${row.id}`);
      details[row.id] = detail.steps;
    } catch (error) {
      details[row.id] = null;
      toast((error as Error).message, "error");
    }
  }
}

function setFilter(value: "" | "FAIL" | "STOPPED") {
  filter.value = value;
  offset.value = 0;
  expanded.value = null;
  loadRows();
}

function turnPage(page: number) {
  offset.value = page * PAGE_SIZE;
  expanded.value = null;
  loadRows();
}

async function exportChannel() {
  const name = `aging-channel${props.channel.channel_no}${props.channel.sn ? `-${props.channel.sn}` : ""}.csv`;
  try {
    await apiDownload(`/api/aging/jobs/${props.job.id}/export?channel_no=${props.channel.channel_no}`, name);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function reset() {
  chartSeq += 1;
  rowsSeq += 1;
  filter.value = "";
  offset.value = 0;
  expanded.value = null;
  Object.keys(details).forEach((key) => delete details[Number(key)]);
  loadChart();
  loadRows();
}

// 只在换了通道/任务时重置。注意要写成多来源数组：写成“返回数组的 getter”的话，父页面每 2 秒刷新通道数据
// 都会得到一个新数组，watch 每次都判定“变了”，筛选、页码和展开的轮次就会被不停地重置。
watch([() => props.channel.channel_no, () => props.job.id], reset, { immediate: true });
// 通道刚停下来：补拉一次，停机前最后一轮的记录和曲线终点才不会缺
watch(() => props.channel.running, (running, was) => {
  if (was && !running) {
    loadChart();
    loadRows(true);
  }
});
// 运行中每 4 秒刷新曲线与第一页记录
timer = window.setInterval(() => {
  if (props.channel.running) loadChart();
  if (props.channel.running && offset.value === 0) loadRows(true);
}, 4000);
onUnmounted(() => {
  disposed = true;
  chartSeq += 1;
  rowsSeq += 1;
  window.clearInterval(timer);
});
</script>

<template>
  <AppModal
    :open="true"
    width="920px"
    :title="`通道 ${channel.channel_no} · ${channel.sn || '未绑定 SN'}`"
    :eyebrow="`CHANNEL ${String(channel.channel_no).padStart(2, '0')}`"
    @close="emit('close')"
  >
    <div class="detail-body">
      <div class="detail-facts">
        <div><span>状态</span><strong><StatusBadge :status="channel.status" />{{ channel.pending ? "（启动中）" : "" }}</strong></div>
        <div><span>轮次</span><strong>{{ channel.cycle_count }}</strong></div>
        <div><span>通过 / 失败</span><strong>{{ channel.pass_count }} / <b :class="{ bad: channel.fail_count > 0 }">{{ channel.fail_count }}</b></strong></div>
        <div><span>运行时长</span><strong>{{ clock }}</strong></div>
        <div class="wide"><span>首次失败</span><strong>{{ channel.first_fail_cycle ? `第 ${channel.first_fail_cycle} 轮 · ${formatTime(channel.first_fail_at)}` : "—" }}</strong></div>
      </div>
      <p class="detail-now" :class="{ live: channel.running }">
        <template v-if="channel.pending">正在启动通道进程…</template>
        <template v-else-if="channel.running">正在执行：<b>{{ channel.current_step_name || "等待下一轮" }}</b>（第 {{ channel.cycle_count + 1 }} 轮）</template>
        <template v-else>{{ channel.last_message || "尚未启动" }}</template>
      </p>

      <section>
        <h3>最近一轮各测试项</h3>
        <div v-if="channel.steps.length" class="table-wrap">
          <table class="data-table detail-table">
            <thead><tr><th>测试项</th><th>实测值</th><th>期望值</th><th>耗时</th><th>结果</th><th>说明</th></tr></thead>
            <tbody>
              <tr v-for="item in channel.steps" :key="item.id">
                <td>{{ item.name }}</td>
                <td :title="item.actual">{{ displayValue(item.actual) }}</td>
                <td :title="item.expected">{{ displayValue(item.expected) }}</td>
                <td>{{ formatDuration(item.duration_ms) }}</td>
                <td><StatusBadge :status="item.status" /></td>
                <td class="detail-message">
                  {{ item.message }}
                  <details v-if="item.prints?.length">
                    <summary class="text-button">打印（{{ item.prints.length }} 条）</summary>
                    <pre class="assertion-detail">{{ item.prints.map((entry) => `${entry.label} = ${entry.value}`).join("\n") }}</pre>
                  </details>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="detail-empty">还没有完成的轮次。</p>
      </section>

      <section>
        <div class="detail-section-head">
          <h3>趋势</h3>
          <div class="metric-picker">
            <label v-for="name in metricOptions" :key="name" :class="{ locked: selectedMetrics.length >= MAX_SERIES && !selectedMetrics.includes(name) }">
              <input v-model="selectedMetrics" type="checkbox" :value="name">{{ name }}
            </label>
          </div>
        </div>
        <TrendChart :series="chartSeries" :labels="chartLabels" :height="230" />
        <div v-if="selectedMetrics.length" class="table-wrap">
          <table class="data-table stat-table">
            <thead><tr><th>变量</th><th v-for="name in selectedMetrics" :key="name">{{ name }}</th></tr></thead>
            <tbody>
              <tr><td>最小</td><td v-for="name in selectedMetrics" :key="name">{{ metricText(channel.stats[name]?.min) }}</td></tr>
              <tr><td>平均</td><td v-for="name in selectedMetrics" :key="name">{{ metricText(channel.stats[name]?.avg) }}</td></tr>
              <tr><td>最大</td><td v-for="name in selectedMetrics" :key="name">{{ metricText(channel.stats[name]?.max) }}</td></tr>
              <tr><td>记录次数</td><td v-for="name in selectedMetrics" :key="name">{{ channel.stats[name]?.count ?? 0 }}</td></tr>
            </tbody>
          </table>
        </div>
        <p v-else class="detail-empty">还没有记录到监控变量：请在任务的“监控变量”里选几个，或等通道跑完一轮。</p>
      </section>

      <section>
        <div class="detail-section-head">
          <h3>轮次记录</h3>
          <div class="log-tools">
            <div class="segmented">
              <button type="button" :class="{ active: filter === '' }" @click="setFilter('')">全部</button>
              <button type="button" :class="{ active: filter === 'FAIL' }" @click="setFilter('FAIL')">失败 {{ failedTotal }}</button>
              <button type="button" :class="{ active: filter === 'STOPPED' }" @click="setFilter('STOPPED')">已停止</button>
            </div>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table detail-table log-table">
            <thead>
              <tr><th>轮次</th><th>结果</th><th>开始时间</th><th>耗时</th><th>说明</th><th v-for="name in selectedMetrics" :key="name">{{ name }}</th></tr>
            </thead>
            <tbody>
              <template v-for="row in rows" :key="row.id">
                <tr :class="{ expandable: row.status !== 'PASS' }" @click="toggleRow(row)">
                  <td>{{ row.cycle_no }}</td>
                  <td><StatusBadge :status="row.status" /></td>
                  <td>{{ formatTime(row.started_at) }}</td>
                  <td>{{ formatDuration(row.duration_ms) }}</td>
                  <td class="detail-message">{{ row.message || "—" }}</td>
                  <td v-for="name in selectedMetrics" :key="name">{{ metricText(row.values[name]) }}</td>
                </tr>
                <tr v-if="expanded === row.id" class="detail-row" @click.stop>
                  <td :colspan="5 + selectedMetrics.length">
                    <p v-if="details[row.id] === null" class="detail-empty">这一轮没有保存明细。</p>
                    <table v-else-if="details[row.id]" class="data-table inner-table">
                      <thead><tr><th>测试项</th><th>实测值</th><th>期望值</th><th>尝试</th><th>结果</th><th>说明</th></tr></thead>
                      <tbody>
                        <tr v-for="item in details[row.id]!" :key="item.id">
                          <td>{{ item.name }}</td>
                          <td :title="item.actual">{{ displayValue(item.actual) }}</td>
                          <td :title="item.expected">{{ displayValue(item.expected) }}</td>
                          <td>{{ item.attempts }}</td>
                          <td><StatusBadge :status="item.status" /></td>
                          <td class="detail-message">{{ item.message }}</td>
                        </tr>
                      </tbody>
                    </table>
                    <p v-else class="detail-empty">正在读取明细…</p>
                  </td>
                </tr>
              </template>
              <tr v-if="!rows.length"><td :colspan="5 + selectedMetrics.length" class="empty-row">没有符合条件的记录</td></tr>
            </tbody>
          </table>
        </div>
        <div class="log-pager">
          <Pager
            :page="Math.floor(offset / PAGE_SIZE)"
            :page-size="PAGE_SIZE"
            :total="total"
            @change="turnPage"
          />
        </div>
      </section>
    </div>
    <template #footer>
      <button class="btn btn-secondary" type="button" @click="exportChannel">导出本通道 CSV</button>
      <button class="btn btn-primary" type="button" @click="emit('close')">关闭</button>
    </template>
  </AppModal>
</template>

<style scoped>
.detail-body { display: flex; flex-direction: column; gap: 16px; }
.detail-facts { display: grid; grid-template-columns: 1fr 1fr 1fr 1fr 2fr; gap: 8px; }
.detail-facts > div { display: grid; gap: 4px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-3); }
.detail-facts span { color: var(--text-3); font-size: 11px; }
.detail-facts strong { font-family: var(--mono); font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.detail-facts .bad { color: var(--fail); }
.detail-now { margin: -6px 0 0; color: var(--text-2); font-size: 12.5px; }
.detail-now.live { color: var(--running); }
section h3 { margin: 0 0 8px; font-size: 13.5px; }
.detail-section-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 8px; }
.detail-section-head h3 { margin: 0; }
.detail-table { table-layout: auto; }
.detail-table td { max-width: 260px; overflow-wrap: anywhere; }
.detail-message { color: var(--text-2); font-size: 12px; }
.detail-message .assertion-detail { max-height: none; margin: 6px 0 0; }
.detail-empty { margin: 0; padding: 14px; border: 1px dashed var(--border); border-radius: var(--radius); color: var(--text-3); font-size: 12px; text-align: center; }
.metric-picker { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 12px; }
.metric-picker label { display: inline-flex; align-items: center; gap: 6px; font-family: var(--mono); cursor: pointer; }
.metric-picker label.locked { opacity: .45; }
.stat-table { font-size: 12px; margin-top: 10px; max-width: 640px; }
.stat-table td:first-child { color: var(--text-3); width: 90px; }
.stat-table td { font-family: var(--mono); }
.log-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
.segmented { display: inline-flex; flex-wrap: wrap; max-width: 100%; border: 1px solid var(--border-strong); border-radius: 8px; overflow: hidden; }
.segmented button { padding: 5px 11px; background: transparent; color: var(--text-2); font-size: 12px; border: 0; cursor: pointer; }
.segmented button.active { background: var(--primary-soft); color: var(--primary-strong); }
.log-table tbody tr.expandable { cursor: pointer; }
.log-table .detail-row td { padding: 8px 12px 12px 32px; background: var(--surface-2); }
.inner-table { font-size: 12px; }
.log-pager { margin-top: 10px; }
@media (max-width: 860px) { .detail-facts { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 520px) { .detail-facts { grid-template-columns: 1fr; } }
</style>
