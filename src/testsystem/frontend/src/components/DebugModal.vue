<script setup lang="ts">
/** 单步调试弹窗：逐条执行流程步骤，实时展示每步结果与设备返回，便于排错。 */
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import type { DebugState, TestRun } from "../lib/types";
import { toast } from "../stores/toast";
import AppModal from "../components/AppModal.vue";
import StatusBadge from "../components/StatusBadge.vue";

/** 流程单步调试：断点勾选 → 开始（不生成报告、不计复测次数）→ 单步/继续/中止。 */
const props = defineProps<{ open: boolean; draftId: number | null; draft: any }>();
const emit = defineEmits<{ close: [] }>();

const sn = ref("");
const breakpoints = ref<string[]>([]);
const run = ref<TestRun | null>(null);
const active = ref(false);
let timer = 0;
// 会话序号：关闭弹窗/重新开始后，迟到的 stop 响应与轮询响应不再写回 run
let sessionSeq = 0;

const inSession = computed(() => !!run.value);

watch(() => props.open, (open) => {
  if (!open) return;
  sessionSeq += 1;
  sn.value = `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  breakpoints.value = [];
  run.value = null;
  active.value = false;
});

const debug = computed<DebugState>(() => run.value?.debug ?? { paused: false });
const paused = computed(() => run.value?.status === "RUNNING" && debug.value.paused);

const banner = computed(() => {
  if (!run.value) return { text: "—", className: "" };
  if (run.value.status !== "RUNNING") {
    return { text: `调试结束：${run.value.status}${run.value.error ? `（${run.value.error}）` : ""} · 调试运行不生成报告`, className: run.value.status === "PASS" ? "pass" : "fail" };
  }
  if (paused.value) {
    const step = run.value.items.find((item) => item.item_id === debug.value.paused_at);
    return { text: `已暂停：${step ? step.name : debug.value.paused_at}（${debug.value.mode === "step" ? "单步模式" : "断点"}）`, className: "paused" };
  }
  return { text: "运行中…", className: "" };
});

async function start() {
  const value = sn.value.trim() || `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  const seq = ++sessionSeq;
  try {
    const created = await api<TestRun>("/api/test-runs", {
      method: "POST",
      body: { sn: value, script_id: props.draftId, debug: { breakpoints: breakpoints.value } },
    });
    if (seq !== sessionSeq) return;
    run.value = created;
    active.value = true;
    stopPolling();
    timer = window.setInterval(poll, 500);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function poll() {
  if (!run.value) return;
  const seq = sessionSeq;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}`);
    if (seq !== sessionSeq) return;
    run.value = result;
    if (result.status !== "RUNNING") {
      active.value = false;
      stopPolling();
    }
  } catch (error) {
    if (seq !== sessionSeq) return;
    stopPolling();
    toast((error as Error).message, "error");
  }
}

function stopPolling() {
  window.clearInterval(timer);
  timer = 0;
}

/** 下发调试命令（继续/单步/中止）；silent 用于关闭弹窗时的静默中止。 */
async function command(cmd: "continue" | "step" | "stop", silent = false) {
  if (!run.value) return;
  const seq = sessionSeq;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}/debug`, { method: "POST", body: { command: cmd } });
    if (seq === sessionSeq) run.value = result;
  } catch (error) {
    if (!silent && seq === sessionSeq) toast((error as Error).message, "error");
  }
}

function close() {
  if (run.value && active.value && run.value.status === "RUNNING") {
    if (!window.confirm("调试尚未结束，关闭将中止本次调试运行。确定中止并关闭吗？")) return;
    command("stop", true);
  }
  stopPolling();
  sessionSeq += 1; // 中止命令的响应与在途轮询不再回写，避免已关闭的会话“复活”
  run.value = null;
  active.value = false;
  emit("close");
}

onUnmounted(stopPolling);
</script>

<template>
  <AppModal :open="open" width="640px" @close="close">
    <div class="card-header">
      <div><span class="eyebrow">STEP DEBUG</span><h2>单步调试</h2></div>
      <button class="modal-close" aria-label="关闭" @click="close">×</button>
    </div>

    <div v-if="!inSession" class="debug-setup">
      <p class="debug-tip">调试以当前<b>已保存</b>的流程版本运行：不生成报告、不计复测次数。勾选断点测试项；开始后流程先停在第一个测试项前，用「单步 / 继续 / 中止」控制执行。</p>
      <div class="field"><label for="debug-sn">调试 SN</label><input id="debug-sn" v-model="sn" placeholder="DEBUG-001" maxlength="128"></div>
      <div class="debug-breakpoints">
        <label>断点测试项（在执行到该项前暂停）</label>
        <div class="debug-breakpoint-list">
          <label v-for="step in draft?.steps || []" :key="step.id" class="debug-breakpoint-item">
            <input v-model="breakpoints" type="checkbox" :value="step.id">
            <span class="debug-bp-dot" />{{ step.name }}<small>{{ step.id }}</small>
          </label>
          <p v-if="!(draft?.steps || []).length" class="empty-row">流程中没有测试项</p>
        </div>
      </div>
      <div class="form-actions">
        <button class="btn btn-primary" @click="start">开始调试</button>
        <button class="btn btn-ghost" @click="close">取消</button>
      </div>
    </div>

    <div v-else class="debug-session">
      <div class="debug-banner" :class="banner.className">{{ banner.text }}</div>
      <ol class="debug-steps">
        <li v-for="item in run?.items || []" :key="item.item_id" :class="{ paused: item.item_id === debug.paused_at && paused }">
          <span class="debug-bp-dot" :class="{ on: debug.breakpoints?.includes(item.item_id!) }" />
          <span class="debug-step-name">{{ item.name }}</span>
          <StatusBadge :status="item.status" />
          <small>{{ item.message || "" }}</small>
        </li>
      </ol>
      <div class="debug-vars">
        <label>变量快照（暂停时更新）</label>
        <pre class="code-view">{{ JSON.stringify(paused ? debug.variables || {} : {}, null, 2) }}</pre>
      </div>
      <div class="form-actions">
        <button class="btn btn-primary" :disabled="!paused" @click="command('continue')">继续</button>
        <button class="btn btn-secondary" :disabled="!paused" @click="command('step')">单步</button>
        <button class="btn btn-ghost" :disabled="!paused" @click="command('stop')">中止</button>
        <button v-if="run?.status !== 'RUNNING'" class="btn btn-ghost" @click="close">关闭</button>
      </div>
    </div>
  </AppModal>
</template>

<style scoped>
.debug-setup, .debug-session { padding: 16px 18px 18px; }
.debug-tip { margin-bottom: 14px; color: var(--text-2); font-size: 12.5px; line-height: 1.7; }
.debug-setup .field { margin-bottom: 14px; }
.debug-breakpoints > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-breakpoint-list { max-height: 220px; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); padding: 6px; }
.debug-breakpoint-item { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; font-size: 13px; cursor: pointer; }
.debug-breakpoint-item:hover { background: var(--surface-2); }
.debug-breakpoint-item small { color: var(--text-3); font-size: 11px; font-family: var(--mono); }
.debug-breakpoint-item input { accent-color: var(--primary); }
.debug-bp-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--border-strong); flex: none; }
.debug-bp-dot.on { background: var(--fail); }
.debug-banner { padding: 10px 13px; border-radius: var(--radius); background: var(--running-soft); color: var(--running); font-size: 13px; font-weight: 600; margin-bottom: 12px; }
.debug-banner.paused { background: var(--warning-soft); color: var(--warning); }
.debug-banner.pass { background: var(--pass-soft); color: var(--pass); }
.debug-banner.fail { background: var(--fail-soft); color: var(--fail); }
.debug-steps { margin: 0 0 12px; padding: 0; list-style: none; max-height: 260px; overflow-y: auto; }
.debug-steps li { display: flex; align-items: center; gap: 9px; padding: 7px 9px; border-bottom: 1px solid var(--border); font-size: 13px; }
.debug-steps li.paused { background: var(--warning-soft); }
.debug-steps li small { color: var(--text-3); font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.debug-step-name { flex: none; font-weight: 600; }
.debug-vars label { display: block; margin-bottom: 5px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-vars .code-view { max-height: 180px; }
</style>
