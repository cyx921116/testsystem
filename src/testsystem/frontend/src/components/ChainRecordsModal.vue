<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatDuration, formatTime } from "../lib/format";
import { formatItemExpected, formatReportActual } from "../lib/reportItemView";
import type { ChainInfo, ChainItem, ChainRunSummary, TestRun } from "../lib/types";
import { openReport } from "../stores/modals";
import AppModal from "./AppModal.vue";
import StatusBadge from "./StatusBadge.vue";

const props = defineProps<{
  open: boolean;
  runId: string;
  currentRunId?: string;
}>();

const emit = defineEmits<{ close: [] }>();

const chain = ref<ChainInfo | null>(null);
const loading = ref(false);
const error = ref("");
const view = ref<"effective" | "single">("effective");
const selectedRunId = ref("");
const selectedRun = ref<TestRun | null>(null);
const singleLoading = ref(false);
const singleError = ref("");

const detailCache = new Map<string, TestRun>();
let chainReqSeq = 0;
let singleReqSeq = 0;

const sortedRuns = computed(() => [...(chain.value?.runs || [])].sort((a, b) => a.chain_seq - b.chain_seq));

const chainStatusMeta = computed(() => {
  const status = chain.value?.effective_status || chain.value?.latest_run_status || "";
  if (status === "PASS") return { cls: "pass", label: "整机合格 PASS" };
  if (status === "FAIL") return { cls: "fail", label: "整机不合格 FAIL" };
  if (status === "INCOMPLETE") return { cls: "incomplete", label: "尚未闭环 INCOMPLETE" };
  return { cls: "running", label: "局部补测中" };
});

async function loadChain(forceDetail = false) {
  const runId = props.runId;
  if (!runId) return;
  const seq = ++chainReqSeq;
  loading.value = true;
  error.value = "";
  try {
    const result = await api<ChainInfo>(`/api/test-runs/${runId}/chain`);
    if (seq !== chainReqSeq || !props.open) return;
    chain.value = result;
    const runs = [...result.runs].sort((a, b) => a.chain_seq - b.chain_seq);
    if (!runs.some((run) => run.run_id === selectedRunId.value)) {
      const preferred = props.currentRunId && runs.some((run) => run.run_id === props.currentRunId)
        ? props.currentRunId
        : (runs[runs.length - 1]?.run_id || "");
      selectedRunId.value = preferred;
    }
    if (view.value === "single" && selectedRunId.value) {
      if (forceDetail) detailCache.delete(selectedRunId.value);
      await loadSingle(selectedRunId.value);
    }
  } catch (err) {
    if (seq !== chainReqSeq || !props.open) return;
    error.value = (err as Error).message || "加载补测链失败";
  } finally {
    if (seq === chainReqSeq) loading.value = false;
  }
}

async function loadSingle(runId: string) {
  const seq = ++singleReqSeq;
  selectedRunId.value = runId;
  singleError.value = "";
  if (detailCache.has(runId)) {
    selectedRun.value = detailCache.get(runId) || null;
    singleLoading.value = false;
    return;
  }
  singleLoading.value = true;
  try {
    const detail = await api<TestRun>(`/api/test-runs/${runId}`);
    if (seq !== singleReqSeq || !props.open) return;
    detailCache.set(runId, detail);
    selectedRun.value = detail;
  } catch (err) {
    if (seq !== singleReqSeq || !props.open) return;
    selectedRun.value = null;
    singleError.value = (err as Error).message || "加载单次运行明细失败";
  } finally {
    if (seq === singleReqSeq) singleLoading.value = false;
  }
}

function showSingle(run: ChainRunSummary) {
  view.value = "single";
  void loadSingle(run.run_id);
}

function onSelectRunChange() {
  if (selectedRunId.value) void loadSingle(selectedRunId.value);
}

function switchView(next: "effective" | "single") {
  view.value = next;
  if (next === "single" && selectedRunId.value && selectedRun.value?.id !== selectedRunId.value) void loadSingle(selectedRunId.value);
}

function refreshAll() {
  if (selectedRunId.value) detailCache.delete(selectedRunId.value);
  void loadChain(true);
}

function runKindLabel(run: ChainRunSummary): string {
  if (run.run_kind === "FULL" || run.chain_seq === 1) return "首轮正式测试";
  return "局部补测";
}

function itemSourceLabel(item: ChainItem): string {
  if (item.source_run_kind === "PARTIAL" || Number(item.source_chain_seq || 0) > 1) {
    return `补测 #${item.source_chain_seq || "—"}`;
  }
  return "首轮报告";
}

watch([() => props.open, () => props.runId], ([open, runId], [wasOpen, oldRunId]) => {
  if (!open || !runId) return;
  if (!wasOpen || runId !== oldRunId) {
    chain.value = null;
    error.value = "";
    view.value = "effective";
    selectedRun.value = null;
    selectedRunId.value = "";
    detailCache.clear();
    chainReqSeq += 1;
    singleReqSeq += 1;
  }
  void loadChain();
}, { immediate: true });
</script>

<template>
  <AppModal :open="open" width="960px" title="补测链与闭环记录" eyebrow="RETEST CHAIN" @close="emit('close')">
    <div class="chain-records">
      <div v-if="loading && !chain" class="state-tip" aria-live="polite">正在加载补测链…</div>
      <div v-else-if="error && !chain" class="notice danger" role="alert">
        <span>加载失败：{{ error }}</span>
        <button type="button" class="btn btn-secondary btn-small" @click="loadChain()">重试</button>
      </div>

      <template v-if="chain">
        <section class="chain-card" :class="chainStatusMeta.cls">
          <div class="chain-card-main">
            <div class="chain-title-row">
              <span class="chain-pill" :class="chainStatusMeta.cls">{{ chainStatusMeta.label }}</span>
              <strong class="mono">{{ chain.sn }}</strong>
              <span class="muted">{{ chain.script_name }} · v{{ chain.script_version }}</span>
            </div>
            <div class="chain-stats">通过 {{ chain.passed }} · 失败 {{ chain.failed }} · 未测 {{ chain.untested }} · 补测 {{ chain.partial_count }} 次</div>
            <p class="chain-desc">原报告不可变；有效结果按补测链中每项最新真实执行结果计算，一次通过率仍按首轮报告统计。</p>
          </div>
          <div class="chain-card-actions">
            <button type="button" class="btn btn-secondary btn-small" :disabled="loading" @click="refreshAll">刷新</button>
            <button v-if="chain.root_report_id" type="button" class="btn btn-primary btn-small" @click="openReport(chain.root_report_id!)">打开首轮报告</button>
          </div>
        </section>

        <section class="timeline-section" aria-label="补测链时间线">
          <h4>补测链时间线（{{ sortedRuns.length }} 次运行）</h4>
          <div class="run-cards">
            <div
              v-for="run in sortedRuns"
              :key="run.run_id"
              class="run-card"
              :class="{ selected: view === 'single' && selectedRunId === run.run_id, current: currentRunId === run.run_id }"
            >
              <div class="run-card-head">
                <strong class="mono">#{{ run.chain_seq }}</strong>
                <span class="run-kind">{{ runKindLabel(run) }}</span>
                <span class="mono run-kind-code">{{ run.run_kind }}</span>
                <span v-if="run.scope_label" class="scope-label">{{ run.scope_label }}</span>
                <StatusBadge :status="run.status" />
              </div>
              <div class="run-card-body">
                <span>报告编号：<b class="mono">{{ run.report_no || (run.run_kind === "PARTIAL" ? "补测报告生成中/无" : "报告生成中/无") }}</b></span>
                <span>执行 {{ run.executed_count }} 项 · 通过 {{ run.passed_count }} · 失败 {{ run.failed_count }}</span>
                <span v-if="run.reason" class="reason">备注：{{ run.reason }}</span>
                <span class="muted">开始：{{ formatTime(run.started_at) }} · 用时：{{ formatDuration(run.duration_ms) }}</span>
              </div>
              <div class="run-card-actions">
                <button v-if="run.report_id" type="button" class="btn btn-secondary btn-small" @click="openReport(run.report_id!)">原始报告</button>
                <button type="button" class="btn btn-secondary btn-small" @click="showSingle(run)">查看本次明细</button>
              </div>
            </div>
          </div>
        </section>

        <div class="view-bar">
          <div class="view-tabs" role="tablist" aria-label="结果视图切换">
            <button type="button" class="btn btn-small" :class="view === 'effective' ? 'btn-primary' : 'btn-secondary'" role="tab" :aria-selected="view === 'effective'" @click="switchView('effective')">整机有效结果</button>
            <button type="button" class="btn btn-small" :class="view === 'single' ? 'btn-primary' : 'btn-secondary'" role="tab" :aria-selected="view === 'single'" @click="switchView('single')">单次运行明细</button>
          </div>
          <button type="button" class="btn btn-secondary btn-small" :disabled="loading" @click="refreshAll">{{ loading ? "刷新中…" : "刷新" }}</button>
        </div>

        <div v-if="view === 'effective'" class="table-wrap">
          <table class="data-table chain-table">
            <thead><tr><th>#</th><th>测试项</th><th>实测值</th><th>结果</th><th>来源</th></tr></thead>
            <tbody>
              <tr v-for="(item, index) in chain.items" :key="item.item_id">
                <td class="num">{{ String(index + 1).padStart(2, "0") }}</td>
                <td>
                  {{ item.name }}
                  <small v-if="item.untested && item.message" class="row-sub">{{ item.message }}</small>
                </td>
                <td class="mono">{{ formatReportActual(item.actual) }}</td>
                <td>
                  <div class="badge-stack">
                    <StatusBadge :status="item.untested ? 'PENDING' : item.status" />
                    <small v-if="item.untested" class="untested-note">未执行</small>
                  </div>
                </td>
                <td>{{ itemSourceLabel(item) }}</td>
              </tr>
              <tr v-if="!chain.items.length"><td colspan="5" class="empty-row">暂无测试项记录</td></tr>
            </tbody>
          </table>
        </div>

        <div v-else class="single-detail">
          <div class="single-bar">
            <label for="chain-single-run">选择单次运行</label>
            <select id="chain-single-run" v-model="selectedRunId" @change="onSelectRunChange">
              <option v-for="run in sortedRuns" :key="run.run_id" :value="run.run_id">
                #{{ run.chain_seq }} · {{ runKindLabel(run) }} · {{ run.status }}（{{ run.run_id }}）
              </option>
            </select>
            <span class="raw-tag">单次运行原始记录</span>
          </div>
          <p v-if="singleLoading" class="state-tip" aria-live="polite">正在加载单次明细…</p>
          <p v-else-if="singleError" class="error-text" role="alert">{{ singleError }}</p>
          <div v-else class="table-wrap">
            <table class="data-table chain-table">
              <thead><tr><th>序号</th><th>名称</th><th>实测值</th><th>判定条件</th><th>结果</th></tr></thead>
              <tbody>
                <tr v-for="(item, index) in selectedRun?.items || []" :key="item.item_id || index">
                  <td class="num">{{ String(index + 1).padStart(2, "0") }}</td>
                  <td>{{ item.name }}</td>
                  <td class="mono">{{ formatReportActual(item.actual) }}</td>
                  <td>{{ formatItemExpected(item) || "—" }}</td>
                  <td><StatusBadge :status="item.status" /></td>
                </tr>
                <tr v-if="!selectedRun?.items.length"><td colspan="5" class="empty-row">该次运行暂无测试项明细</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <p v-if="error" class="error-text" role="alert">刷新失败：{{ error }}</p>

        <p class="mes-note">局部范围补测（PARTIAL）报告不单独自动上传 MES；当补测链全部闭环为 PASS 时，最后一次补运行生成完整合并报告（CHAIN）并按现有 auto_upload 设置上传 MES、同步 Hub。</p>
      </template>
    </div>
  </AppModal>
</template>

<style scoped>
.chain-records { display: flex; flex-direction: column; gap: 14px; font-size: 13px; color: var(--text); }
.state-tip { padding: 16px; text-align: center; color: var(--text-2); }
.chain-card { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 12px 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); }
.chain-card.pass { border-color: color-mix(in srgb, var(--pass) 50%, transparent); background: var(--pass-soft); }
.chain-card.fail { border-color: color-mix(in srgb, var(--fail) 50%, transparent); background: var(--fail-soft); }
.chain-card.incomplete { border-color: color-mix(in srgb, var(--warning) 50%, transparent); background: var(--warning-soft); }
.chain-card.running { border-color: color-mix(in srgb, var(--running) 50%, transparent); background: var(--running-soft); }
.chain-card-main { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.chain-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.chain-pill { padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 700; background: var(--surface-2); }
.chain-pill.pass { color: var(--pass); }
.chain-pill.fail { color: var(--fail); }
.chain-pill.incomplete { color: var(--warning); }
.chain-pill.running { color: var(--running); }
.chain-stats { font-size: 14px; font-weight: 600; }
.chain-desc { margin: 0; color: var(--text-2); font-size: 12px; }
.chain-card-actions { display: flex; gap: 8px; flex: none; }
.muted { color: var(--text-3); font-size: 12px; }
.mono { font-family: var(--mono); }
.timeline-section h4 { margin: 0 0 8px; font-size: 13px; }
.run-cards { display: flex; flex-direction: column; gap: 8px; max-height: 260px; overflow-y: auto; }
.run-card { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
.run-card.selected { border-color: var(--primary); }
.run-card.current { box-shadow: inset 3px 0 0 var(--primary); }
.run-card-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
.run-kind { font-weight: 600; }
.run-kind-code { color: var(--text-3); font-size: 11px; }
.scope-label { color: var(--text-2); font-size: 12px; }
.run-card-body { display: flex; flex-wrap: wrap; gap: 4px 18px; color: var(--text-2); font-size: 12px; }
.run-card-body .reason { flex-basis: 100%; color: var(--text); }
.run-card-actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 8px; }
.view-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.view-tabs { display: flex; gap: 6px; }
.table-wrap { max-height: 320px; overflow: auto; border: 1px solid var(--border); border-radius: 8px; }
.chain-table { min-width: 640px; }
.chain-table thead th { position: sticky; top: 0; z-index: 1; }
.chain-table td { font-size: 12.5px; vertical-align: top; }
.row-sub { display: block; margin-top: 3px; color: var(--text-3); font-size: 11.5px; }
.badge-stack { display: flex; flex-direction: column; align-items: flex-start; gap: 3px; }
.badge-stack .badge { margin-left: 0; }
.untested-note { color: var(--warning); font-size: 11px; }
.single-detail { display: flex; flex-direction: column; gap: 8px; }
.single-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.single-bar label { color: var(--text-2); font-size: 12px; font-weight: 600; }
.single-bar select { flex: 1; min-width: 220px; }
.raw-tag { padding: 2px 8px; border-radius: 5px; background: var(--surface-3); color: var(--text-2); font-size: 11.5px; }
.error-text { margin: 0; color: var(--fail); font-size: 12.5px; }
.mes-note { margin: 0; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text-2); font-size: 12px; line-height: 1.6; }
</style>
