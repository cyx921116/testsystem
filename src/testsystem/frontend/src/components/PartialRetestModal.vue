<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatReportActual } from "../lib/reportItemView";
import { nonPassIdsFrom, type PartialTargetOption } from "../lib/partialRetest";
import type { PartialInheritCandidate, PartialPlan, PartialPlanMode, TestRun } from "../lib/types";
import AppModal from "./AppModal.vue";

const props = defineProps<{
  open: boolean;
  run: TestRun | null;
  initialMode: "from" | "only" | "selected";
  initialItemId: string;
  targetOptions: PartialTargetOption[];
}>();

const emit = defineEmits<{
  close: [];
  started: [run: TestRun];
}>();

const mode = ref<PartialPlanMode>("from");
const targetItemId = ref("");
const selectedIds = ref<string[]>([]);
const includePrerequisites = ref(false);
const inheritVariables = ref<string[]>([]);
const inheritAck = ref(false);
const confirmHardware = ref(false);
const reason = ref("");

const plan = ref<PartialPlan | null>(null);
const loading = ref(false);
const starting = ref(false);
const planError = ref("");
const submitError = ref("");

let planSeq = 0;
let debounceTimer: ReturnType<typeof setTimeout> | null = null;

const baseRunId = computed(() => props.run?.chain_root_run_id || props.run?.id || "");
const selectableOptions = computed(() => props.targetOptions.filter((option) => option.status !== "SKIP"));
const selectableItemIds = computed(() => new Set(selectableOptions.value.map((option) => option.item_id)));
const validTargetItemId = computed(() => selectableItemIds.value.has(targetItemId.value));

const targetIndex = computed(() => {
  const index = props.targetOptions.findIndex((option) => option.item_id === targetItemId.value);
  return index >= 0 ? index : 0;
});
const fromCount = computed(() =>
  props.targetOptions.length
    ? props.targetOptions.slice(targetIndex.value).filter((option) => option.status !== "SKIP").length
    : 0,
);
const retainedCount = computed(() =>
  plan.value ? Math.max(0, selectableOptions.value.length - plan.value.items.length) : 0,
);

const inheritChoices = ref<Array<{ variable: string; candidate: PartialInheritCandidate }>>([]);

function mergeInheritChoices(nextPlan: PartialPlan) {
  const merged = new Map(inheritChoices.value.map((choice) => [choice.variable, choice]));
  for (const missing of nextPlan.missing_variables) {
    const candidate = nextPlan.inherit_candidates.find((entry) => entry.variable === missing.variable);
    if (candidate) merged.set(missing.variable, { variable: missing.variable, candidate });
  }
  inheritChoices.value = [...merged.values()];
}

function clearDebounce() {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer);
    debounceTimer = null;
  }
}

async function fetchPlan() {
  clearDebounce();
  const runId = baseRunId.value;
  if (!runId) return;
  const seq = ++planSeq;
  loading.value = true;
  planError.value = "";
  const body = {
    mode: mode.value,
    target_item_id: targetItemId.value || null,
    item_ids: mode.value === "selected" ? [...selectedIds.value] : [],
    include_prerequisites: includePrerequisites.value,
    inherit_variables: [...inheritVariables.value],
  };
  try {
    const result = await api<PartialPlan>(`/api/test-runs/${runId}/partial-plan`, { method: "POST", body });
    if (seq !== planSeq || !props.open) return;
    plan.value = result;
    mergeInheritChoices(result);
  } catch (error) {
    if (seq !== planSeq || !props.open) return;
    planError.value = (error as Error).message || "预检请求失败";
  } finally {
    if (seq === planSeq) loading.value = false;
  }
}

function schedulePlan() {
  clearDebounce();
  if (!props.open) return;
  debounceTimer = setTimeout(() => {
    debounceTimer = null;
    void fetchPlan();
  }, 250);
}

function onModeChange() {
  if (mode.value === "selected" && !selectedIds.value.length && validTargetItemId.value) {
    selectedIds.value = [targetItemId.value];
  }
  schedulePlan();
}

function onInheritChange() {
  inheritAck.value = false;
  schedulePlan();
}

function onlyUnpassedFromTarget() {
  if (!targetItemId.value) return;
  mode.value = "selected";
  selectedIds.value = nonPassIdsFrom(props.targetOptions, targetItemId.value);
  void fetchPlan();
}

function setQuickReason(text: string) {
  reason.value = text;
}

function initDraft() {
  planSeq += 1;
  clearDebounce();
  mode.value = props.initialMode || "from";
  const candidates = selectableOptions.value;
  const preferred = props.initialItemId && candidates.some((option) => option.item_id === props.initialItemId)
    ? props.initialItemId
    : (candidates[0]?.item_id || "");
  targetItemId.value = preferred;
  selectedIds.value = mode.value === "selected" && preferred ? [preferred] : [];
  includePrerequisites.value = false;
  inheritVariables.value = [];
  inheritChoices.value = [];
  inheritAck.value = false;
  confirmHardware.value = false;
  reason.value = "";
  plan.value = null;
  planError.value = "";
  submitError.value = "";
  loading.value = false;
  starting.value = false;
  void fetchPlan();
}

watch(() => props.open, (open) => {
  if (open) initDraft();
  else {
    planSeq += 1;
    clearDebounce();
    loading.value = false;
    starting.value = false;
  }
}, { immediate: true });

onUnmounted(() => {
  planSeq += 1;
  clearDebounce();
});

function handleClose() {
  if (starting.value) return;
  emit("close");
}

const localBlockers = computed(() => {
  const reasons: string[] = [];
  if (!props.run) reasons.push("当前没有可关联的运行");
  if ((mode.value === "only" || mode.value === "from") && !validTargetItemId.value) reasons.push("请选择起始/目标测试项");
  if (mode.value === "selected" && !selectedIds.value.length) reasons.push("自定义选择至少需要勾选 1 个测试项");
  if (!plan.value) reasons.push(loading.value ? "正在加载预检结果…" : "预检结果尚未就绪");
  if (plan.value?.missing_variables.length && !includePrerequisites.value) {
    const unhandled = plan.value.missing_variables.filter((item) => !inheritVariables.value.includes(item.variable));
    if (unhandled.length) reasons.push("仍有缺失变量未补齐前置项或选择继承");
  }
  if (inheritVariables.value.length && !inheritAck.value) reasons.push("请确认了解继承值来自历史运行");
  if (!confirmHardware.value) reasons.push("请确认工装夹持与设备周边安全");
  return reasons;
});

const footerNote = computed(() => {
  if (submitError.value) return submitError.value;
  const planReasons = plan.value?.block_reasons || [];
  const merged = [...new Set([...planReasons, ...localBlockers.value])];
  return merged.length ? merged.join("；") : "预检通过，确认后立即开始局部补测";
});

const canSubmit = computed(() => Boolean(
  plan.value?.can_start
  && confirmHardware.value
  && (!inheritVariables.value.length || inheritAck.value)
  && (mode.value !== "selected" || selectedIds.value.length > 0)
  && !loading.value
  && !starting.value,
));

async function startPartial() {
  if (!canSubmit.value || !props.run || !baseRunId.value) return;
  submitError.value = "";
  starting.value = true;
  try {
    const created = await api<TestRun>(`/api/test-runs/${baseRunId.value}/partial`, {
      method: "POST",
      body: {
        mode: mode.value,
        target_item_id: targetItemId.value || null,
        item_ids: mode.value === "selected" ? [...selectedIds.value] : [],
        include_prerequisites: includePrerequisites.value,
        inherit_variables: [...inheritVariables.value],
        confirm_hardware: true,
        reason: reason.value.trim(),
      },
    });
    emit("started", created);
    emit("close");
  } catch (error) {
    submitError.value = (error as Error).message || "启动局部补测失败";
    starting.value = false;
  }
}
</script>

<template>
  <AppModal
    :open="open"
    width="880px"
    title="确认局部补测"
    eyebrow="PARTIAL RETEST"
    :mandatory="starting"
    @close="handleClose"
  >
    <div class="partial-retest">
      <p class="subtitle">正式补测 · 关联原报告，原 FAIL 报告保留</p>
      <div class="run-meta">
        <span>产品 SN：<strong class="mono">{{ run?.sn || "—" }}</strong></span>
        <span>基准运行：<span class="mono">{{ run?.id || "—" }}</span></span>
      </div>

      <fieldset class="mode-fieldset">
        <legend>补测范围</legend>
        <div class="mode-cards">
          <label class="mode-card" :class="{ active: mode === 'only' }">
            <input v-model="mode" type="radio" name="partial-retest-mode" value="only" :disabled="starting" @change="onModeChange">
            <span class="mode-copy"><strong>只测选中项</strong><small>仅 1 项，精确定位单项异常</small></span>
          </label>
          <label class="mode-card" :class="{ active: mode === 'from' }">
            <input v-model="mode" type="radio" name="partial-retest-mode" value="from" :disabled="starting" @change="onModeChange">
            <span class="mode-copy"><strong>从选中项往后测</strong><small>从目标起约 {{ fromCount }} 项（含可执行前置）</small></span>
          </label>
          <label class="mode-card" :class="{ active: mode === 'selected' }">
            <input v-model="mode" type="radio" name="partial-retest-mode" value="selected" :disabled="starting" @change="onModeChange">
            <span class="mode-copy"><strong>自定义选择</strong><small>已勾选 {{ selectedIds.length }} 项</small></span>
          </label>
        </div>

        <div v-if="mode === 'only' || mode === 'from'" class="field target-field">
          <label for="partial-target-select">起始/目标测试项</label>
          <select id="partial-target-select" v-model="targetItemId" :disabled="starting" @change="schedulePlan">
            <option v-if="!selectableOptions.length" value="" disabled>无可选测试项</option>
            <option v-for="(option, index) in selectableOptions" :key="option.item_id" :value="option.item_id">
              第 {{ String(index + 1).padStart(2, "0") }} 项 · {{ option.name }}（{{ option.status || "PENDING" }}）
            </option>
          </select>
        </div>

        <div v-else class="selected-list-wrap">
          <span class="list-label">选择测试项（已屏蔽项不参与补测）</span>
          <div class="selected-list">
            <div v-for="(option, index) in selectableOptions" :key="option.item_id" class="selected-option">
              <input
                :id="`partial-item-${index}`"
                v-model="selectedIds"
                type="checkbox"
                :value="option.item_id"
                :disabled="starting"
                @change="schedulePlan"
              >
              <label :for="`partial-item-${index}`">
                <span class="num seq">{{ String((option.index ?? index) + 1).padStart(2, "0") }}</span>
                <span class="name">{{ option.name }}</span>
                <small>{{ option.status || "PENDING" }}</small>
              </label>
            </div>
            <p v-if="!selectableOptions.length" class="empty-tip">暂无可选测试项</p>
          </div>
        </div>
      </fieldset>

      <div class="plan-status" aria-live="polite">
        <span v-if="loading" class="loading-text">正在计算补测预检…</span>
        <span v-else-if="planError" class="error-text">预检失败：{{ planError }} <button type="button" class="text-button" :disabled="starting" @click="fetchPlan">重新预检</button></span>
        <span v-else-if="plan">本次将执行 <strong>{{ plan.items.length }}</strong> 项 · 范围外保留原结果 <strong>{{ retainedCount }}</strong> 项</span>
      </div>

      <section v-if="plan" class="scope-section" aria-label="本次执行清单">
        <div class="chips-box">
          <span v-for="(item, index) in plan.items" :key="item.item_id" class="item-chip" :class="{ prereq: item.origin === 'prerequisite' || plan.prerequisite_item_ids.includes(item.item_id) }">
            <b class="num">{{ String(index + 1).padStart(2, "0") }}</b>
            <span>{{ item.name }}</span>
            <em v-if="item.origin === 'prerequisite' || plan.prerequisite_item_ids.includes(item.item_id)">前置</em>
          </span>
          <span v-if="!plan.items.length" class="empty-tip">当前条件下没有可执行的测试项</span>
        </div>
        <div v-if="plan.prerequisite_names.length" class="prereq-line">前置项：{{ plan.prerequisite_names.join("、") }}</div>
      </section>

      <div v-if="plan && plan.passed_rerun_count > 0" class="notice warning rerun-notice">
        <span>本次“往后测”将连同重跑其中 {{ plan.passed_rerun_count }} 项已 PASS 的测试项</span>
        <button type="button" class="btn btn-secondary btn-small" :disabled="starting || loading" @click="onlyUnpassedFromTarget">只测范围内未通过/未测项</button>
      </div>

      <template v-if="plan">
        <section class="precheck-card">
          <h4>1. 变量与上下文</h4>
          <div v-if="!plan.missing_variables.length" class="check-ok">
            上下文变量检查通过
            <small v-if="includePrerequisites && plan.prerequisite_names.length">已自动补齐前置项：{{ plan.prerequisite_names.join("、") }}</small>
            <small v-if="plan.inherited_variables.length">本次使用继承变量：{{ plan.inherited_variables.join("、") }}</small>
          </div>
          <ul v-else class="missing-list">
            <li v-for="(missing, index) in plan.missing_variables" :key="`${missing.variable}-${index}`">
              <strong>{{ missing.variable }}</strong>
              <span>来源项「{{ missing.producer_name }}」：{{ missing.message }}</span>
            </li>
          </ul>
          <label v-if="plan.missing_variables.length || includePrerequisites" class="check-line" for="partial-include-prereq">
            <input id="partial-include-prereq" v-model="includePrerequisites" type="checkbox" :disabled="starting" @change="schedulePlan">
            <span>把缺失变量的前置项加入本次范围（推荐）</span>
          </label>
          <div v-if="inheritChoices.length" class="inherit-group">
            <label v-for="(choice, index) in inheritChoices" :key="`${choice.candidate.source_run_id}-${choice.variable}`" class="check-line inherit-line" :for="`inherit-${index}`">
              <input
                :id="`inherit-${index}`"
                v-model="inheritVariables"
                type="checkbox"
                :value="choice.variable"
                :disabled="starting"
                @change="onInheritChange"
              >
              <span>继承上次值 {{ choice.candidate.variable }} = {{ formatReportActual(choice.candidate.value) }}（来自 {{ choice.candidate.source_item_id }}，{{ choice.candidate.source_time }}）</span>
            </label>
          </div>
          <label v-if="inheritVariables.length" class="check-line ack-line" for="partial-inherit-ack">
            <input id="partial-inherit-ack" v-model="inheritAck" type="checkbox" :disabled="starting">
            <span>我了解继承值来自历史运行，确认本次使用</span>
          </label>
        </section>

        <section class="precheck-card">
          <h4>2. 设备与前置状态</h4>
          <ul v-if="plan.hardware_checks.length" class="hardware-list">
            <li v-for="(check, index) in plan.hardware_checks" :key="`${check.code}-${index}`" :class="check.ok === true ? 'ok' : check.ok === false ? 'bad' : 'unknown'">
              <i class="status-dot" aria-hidden="true" />
              <span class="hw-state">{{ check.ok === true ? "正常" : check.ok === false ? "异常" : "待确认" }}</span>
              <span class="hw-msg">{{ check.message }}<em v-if="check.blocking" class="blocking-tag">阻断项</em></span>
            </li>
          </ul>
          <p v-else class="muted-line">后端未返回额外硬件检查项，将按开跑前只读检查把关。</p>
          <p class="muted-line">系统不会自动回零或解锁；开跑前会再次做只读状态检查</p>
          <label class="check-line confirm-line" for="partial-confirm-hardware">
            <input id="partial-confirm-hardware" v-model="confirmHardware" type="checkbox" :disabled="starting">
            <span>我已确认工装夹持、刀具/主轴周边安全，允许直接执行上述补测范围</span>
          </label>
        </section>

        <section class="precheck-card">
          <h4>3. 结果记录规则</h4>
          <p class="rule-text">新建补测子运行并关联原报告；原报告保留不改；整台有效结论按每项最新真实结果汇总。只测部分项即使全部通过，只要仍有应测项从未执行，整机仍显示尚未闭环，不会误报 PASS。</p>
          <div class="summary-compare">
            <span>{{ plan.before_summary.pass }} 通过 / {{ plan.before_summary.fail }} 失败 / {{ plan.before_summary.untested }} 未测</span>
            <b aria-hidden="true">→</b>
            <strong v-if="plan.after_if_pass.status === 'PASS' || plan.after_if_pass.untested === 0">全通过后 {{ plan.after_if_pass.pass }} 通过</strong>
            <strong v-else class="warn-text">全通过后仍剩 {{ plan.after_if_pass.untested }} 项未测</strong>
          </div>
          <p v-if="plan.closing_item_missing" class="warn-line">提示：收尾/闭环测试项不在当前范围内，全部通过后整机可能仍需补测收尾项才能闭环。</p>
          <ul v-if="plan.warnings.length" class="warn-list">
            <li v-for="(warning, index) in plan.warnings" :key="`${warning.code}-${index}`">{{ warning.message }}</li>
          </ul>
        </section>
      </template>

      <div class="field reason-field">
        <label for="partial-reason">补测备注（可选）</label>
        <input id="partial-reason" v-model="reason" type="text" maxlength="500" placeholder="填写本次局部补测原因，便于追溯" :disabled="starting">
        <div class="quick-reasons">
          <button type="button" class="btn btn-secondary btn-small" :disabled="starting" @click="setQuickReason('振动复测')">振动复测</button>
          <button type="button" class="btn btn-secondary btn-small" :disabled="starting" @click="setQuickReason('紧固后复测')">紧固后复测</button>
          <button type="button" class="btn btn-secondary btn-small" :disabled="starting" @click="setQuickReason('参数调整后复测')">参数调整后复测</button>
        </div>
      </div>

      <p v-if="submitError" class="submit-error" role="alert">{{ submitError }}</p>
    </div>

    <template #footer>
      <span class="note footer-note" :class="{ error: Boolean(submitError) }">{{ footerNote }}</span>
      <button type="button" class="btn btn-secondary" :disabled="starting" @click="handleClose">取消</button>
      <button type="button" class="btn btn-primary" :disabled="!canSubmit" @click="startPartial">
        {{ starting ? "正在启动…" : "开始局部补测" }}
      </button>
    </template>
  </AppModal>
</template>

<style scoped>
.partial-retest { display: flex; flex-direction: column; gap: 12px; font-size: 13px; color: var(--text); }
.subtitle { margin: 0; color: var(--text-2); font-size: 12.5px; }
.run-meta { display: flex; flex-wrap: wrap; gap: 8px 24px; color: var(--text-3); font-size: 12px; }
.mono { font-family: var(--mono); color: var(--text-2); }
.mode-fieldset { margin: 0; padding: 10px 12px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); }
.mode-fieldset legend { padding: 0 6px; color: var(--text-2); font-size: 12.5px; font-weight: 600; }
.mode-cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.mode-card { display: flex; align-items: flex-start; gap: 8px; padding: 9px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); cursor: pointer; }
.mode-card.active { border-color: var(--primary); background: color-mix(in srgb, var(--primary) 10%, var(--surface-2)); }
.mode-card input { margin-top: 3px; flex: none; }
.mode-copy { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.mode-copy strong { font-size: 13px; }
.mode-copy small { color: var(--text-3); font-size: 11.5px; }
.target-field { margin-top: 10px; display: flex; flex-direction: column; gap: 5px; }
.target-field label, .list-label { color: var(--text-2); font-size: 12px; font-weight: 600; }
.target-field select { width: 100%; }
.selected-list-wrap { margin-top: 10px; display: flex; flex-direction: column; gap: 6px; }
.selected-list { max-height: 170px; overflow-y: auto; display: flex; flex-direction: column; gap: 3px; padding: 4px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); }
.selected-option { display: flex; align-items: center; border-radius: 5px; }
.selected-option:hover { background: var(--surface-3); }
.selected-option.disabled { opacity: .6; }
.selected-option label { display: flex; align-items: center; gap: 8px; flex: 1; padding: 5px 6px; cursor: pointer; }
.selected-option .seq { color: var(--text-3); font-size: 12px; }
.selected-option .name { flex: 1; min-width: 0; }
.selected-option small { color: var(--text-3); font-size: 11px; }
.plan-status { min-height: 22px; color: var(--text-2); font-size: 13px; }
.loading-text { color: var(--running); }
.error-text, .submit-error { color: var(--fail); }
.scope-section { display: flex; flex-direction: column; gap: 6px; }
.chips-box { display: flex; flex-wrap: wrap; gap: 6px; max-height: 120px; overflow-y: auto; padding: 8px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
.item-chip { display: inline-flex; align-items: center; gap: 5px; max-width: 100%; padding: 3px 8px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface-2); font-size: 12px; }
.item-chip b { color: var(--text-3); font-size: 11px; }
.item-chip.prereq { border-color: color-mix(in srgb, var(--warning) 45%, transparent); }
.item-chip em { font-style: normal; padding: 0 5px; border-radius: 4px; background: var(--warning-soft); color: var(--warning); font-size: 10.5px; font-weight: 700; }
.prereq-line { color: var(--text-3); font-size: 11.5px; }
.rerun-notice { justify-content: space-between; align-items: center; flex-wrap: wrap; }
.precheck-card { padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); display: flex; flex-direction: column; gap: 8px; }
.precheck-card h4 { margin: 0; font-size: 13px; color: var(--text); }
.check-ok { color: var(--pass); display: flex; flex-direction: column; gap: 3px; }
.check-ok small { color: var(--text-2); font-size: 12px; }
.missing-list, .warn-list { margin: 0; padding-left: 18px; color: var(--fail); display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; }
.missing-list span { color: var(--text-2); margin-left: 6px; }
.check-line { display: flex; align-items: flex-start; gap: 8px; cursor: pointer; color: var(--text); line-height: 1.5; }
.check-line input { margin-top: 3px; flex: none; }
.inherit-group { display: flex; flex-direction: column; gap: 4px; }
.inherit-line { color: var(--text-2); font-size: 12px; padding-left: 8px; }
.ack-line { color: var(--warning); font-weight: 600; }
.hardware-list { margin: 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 5px; }
.hardware-list li { display: flex; align-items: baseline; gap: 8px; }
.status-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; align-self: center; }
.hardware-list li.ok .status-dot { background: var(--pass); }
.hardware-list li.bad .status-dot { background: var(--fail); }
.hardware-list li.unknown .status-dot { background: var(--text-3); }
.hw-state { flex: none; width: 40px; font-weight: 600; font-size: 12px; }
.hardware-list li.ok .hw-state { color: var(--pass); }
.hardware-list li.bad .hw-state { color: var(--fail); }
.hardware-list li.unknown .hw-state { color: var(--text-3); }
.hw-msg { color: var(--text-2); font-size: 12.5px; }
.blocking-tag { font-style: normal; margin-left: 6px; padding: 0 5px; border-radius: 4px; background: var(--fail-soft); color: var(--fail); font-size: 11px; }
.muted-line { margin: 0; color: var(--text-3); font-size: 12px; }
.confirm-line { padding-top: 4px; border-top: 1px dashed var(--border); font-weight: 600; }
.rule-text { margin: 0; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.summary-compare { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 7px 10px; border-radius: 8px; background: var(--surface-2); font-size: 12.5px; }
.summary-compare strong { color: var(--pass); }
.summary-compare .warn-text { color: var(--warning); }
.warn-line { margin: 0; color: var(--warning); font-size: 12px; }
.warn-list { color: var(--warning); }
.reason-field { display: flex; flex-direction: column; gap: 6px; }
.reason-field label { color: var(--text-2); font-size: 12.5px; font-weight: 600; }
.reason-field input { width: 100%; }
.quick-reasons { display: flex; flex-wrap: wrap; gap: 6px; }
.submit-error { margin: 0; padding: 8px 10px; border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent); border-radius: 8px; background: var(--fail-soft); font-size: 12.5px; }
.footer-note { max-width: 60%; line-height: 1.4; }
.footer-note.error { color: var(--fail); }
.empty-tip { margin: 0; color: var(--text-3); font-size: 12px; }
@media (max-width: 680px) {
  .mode-cards { grid-template-columns: 1fr; }
  .footer-note { max-width: 100%; flex-basis: 100%; }
}
</style>
