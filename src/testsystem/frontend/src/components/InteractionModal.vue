<script setup lang="ts">
/**
 * 人工交互弹窗：流程里的「人工确认」/「人工输入数值」动作运行到这里时，
 * 执行线程阻塞等员工操作；运行详情轮询返回的 interactions 非空时弹出。
 * 测试项失败时也复用这个弹窗：retry_ask（失败后询问是否重测）与 continue_ask
 * （on_fail=stop 时询问是否继续后续测试）都可以让操作员选择「继续后续测试」。
 *
 * 必须操作才能继续：没有关闭按钮，Escape / 点遮罩也不关（AppModal 的 mandatory 模式）。
 * 「确认继续」不自动获得焦点：回车、扫码枪的换行都不会替员工把“我看到了”点掉。
 * 数值范围前端先拦一道，后端受理接口会再校验一次（422 的提示显示在弹窗里，改了重提）。
 * 是非题（按 lib/inputMode 判断）不显示输入框，改成「是 / 否」两个按钮：「是」提交 1、「否」提交 0，
 * 与员工手输 1 / 0 完全等价，后面的断言照常判断这个变量。
 * 生产执行台与单步调试弹窗共用：两边都把各自轮询到的运行详情传进来。
 */
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import AppModal from "./AppModal.vue";
import DeviceDiagnosticsPanel from "./DeviceDiagnosticsPanel.vue";
import ManualJogPanel from "./ManualJogPanel.vue";
import { ApiError, api } from "../lib/api";
import { resolveInputMode } from "../lib/inputMode";
import { formatPromptSegments } from "../lib/promptFormat";
import { playAttention } from "../lib/sound";
import type { RunInteraction, TestRun } from "../lib/types";
import { confirmDialog } from "../stores/confirm";

const props = defineProps<{ run: TestRun | null }>();
/** 员工的操作已受理（或已被别处处理）：页面立刻刷新一次运行状态，不等下一次轮询 */
const emit = defineEmits<{ done: [] }>();

/** 待处理的交互；并行分支可能同时有几个，逐个处理。运行结束就不再弹。
 *  摄像头实时画面（camera_view）由 CameraLiveModal 接管，这里跳过。 */
const interaction = computed<RunInteraction | null>(() => {
  const run = props.run;
  if (!run || run.status !== "RUNNING") return null;
  return run.interactions?.find((item) => item.kind !== "camera_view") ?? null;
});
/** 排在后面还没处理的弹窗数（弹窗上提示一句，免得员工以为确认完就该结束了） */
const queuedCount = computed(() => Math.max(0, (props.run?.interactions || [])
  .filter((item) => item.kind !== "camera_view").length - 1));
const messageSegments = computed(() => formatPromptSegments(interaction.value?.message));
const detailSegments = computed(() => formatPromptSegments(interaction.value?.detail));
/** 弹窗是否展示设备诊断区：必须同时有诊断快照且测试项勾选了诊断参数；未勾选不显示（也不按“全部”兜底） */
const diagnosticsParams = computed(() => (interaction.value?.diagnostics_params || [])
  .filter((key): key is string => typeof key === "string" && key.length > 0));
const showDiagnostics = computed(() => !!interaction.value?.diagnostics && diagnosticsParams.value.length > 0);
const isInput = computed(() => interaction.value?.kind === "input");
/** 数值弹窗显示成「是 / 否」两个按钮（是=1、否=0）：显式配置优先，否则按范围 / 单位 / 提示文字自动判断 */
const isYesNo = computed(() => isInput.value && resolveInputMode(interaction.value || {}) === "yes_no");
const isText = computed(() => isInput.value && resolveInputMode(interaction.value || {}) === "text");
/** 失败后询问是否重测（测试项勾了「失败后询问是否重测」时，断言/执行失败会弹这个） */
const isRetryAsk = computed(() => interaction.value?.kind === "retry_ask");
/** 失败后询问是否继续后续测试（on_fail=stop 且生产执行台发起、未勾重测询问的测试项失败时） */
const isContinueAsk = computed(() => interaction.value?.kind === "continue_ask");
const isManualJog = computed(() => interaction.value?.kind === "manual_jog");
const isFailureAsk = computed(() => isRetryAsk.value || isContinueAsk.value);
/** retry_ask 里 on_fail=continue 时「不重测，继续」本来就会继续，不再重复显示「继续后续测试」 */
const showContinue = computed(() => isContinueAsk.value || (isRetryAsk.value && interaction.value?.on_fail !== "continue"));
const modalTitle = computed(() => {
  if (isManualJog.value) return "手动点动调节：调好后点右下角绿色按钮";
  if (isRetryAsk.value) return "测试项失败，是否重测？";
  if (isContinueAsk.value) return "测试项失败，是否继续后续测试？";
  if (isYesNo.value) return "请选择是或否";
  if (isText.value) return "请输入文本内容";
  return isInput.value ? "请输入数值" : "请确认后继续";
});
const modalEyebrow = computed(() => (
  isManualJog.value ? "手动控制" : isFailureAsk.value ? "失败处理" : isYesNo.value ? "人工判断" : isText.value ? "人工输入文本" : isInput.value ? "人工输入数值" : "人工确认"
));
const skipLabel = computed(() => {
  if (isContinueAsk.value) return "停止后续测试";
  return interaction.value?.on_fail === "continue" ? "不重测，继续" : "不重测，停止后续";
});
const itemName = computed(() => {
  const path = interaction.value?.item_path;
  return path ? props.run?.items.find((item) => item.path === path)?.name ?? "" : "";
});
/** 允许范围提示：至少填了一边才显示（是 / 否 按钮只有 0 和 1 两个选项，不需要提示范围） */
const rangeText = computed(() => {
  if (isYesNo.value || isText.value) return "";
  const { min, max } = interaction.value || {};
  if (min == null && max == null) return "";
  if (min != null && max != null) return `允许范围：${min} ~ ${max}`;
  return min != null ? `允许范围：不小于 ${min}` : `允许范围：不大于 ${max}`;
});

const numberText = ref("");
const error = ref("");
const submitting = ref(false);
/** manual_jog 面板内有指令正在下发/运动时置真，禁止中途点「完成调整」或「终止」 */
const jogBusy = ref(false);
const remainingSeconds = ref<number | null>(null);
const inputEl = ref<HTMLInputElement | null>(null);
const messageEl = ref<HTMLElement | null>(null);

/** 换了一个新的待处理弹窗：清掉上一个的输入与报错，提示音喊人，焦点落进弹窗 */
watch(() => interaction.value?.id, async (id, previous) => {
  if (!id) return;
  numberText.value = "";
  error.value = "";
  if (id !== previous) playAttention();
  await nextTick();
  // 数值弹窗：光标直接进输入框；确认 / 是非弹窗：焦点落在提示文字上（回车不会误触「确认继续」或替员工选是 / 否）
  if (isInput.value && !isYesNo.value) inputEl.value?.focus();
  else messageEl.value?.focus();
});

function tickCountdown() {
  const current = interaction.value;
  if (!current?.timeout_ms || !current.created_at) {
    remainingSeconds.value = null;
    return;
  }
  // 后端是超时的裁判，这里只是把剩余时间显示出来：按登记时刻 + 超时算截止时间
  const deadline = Date.parse(current.created_at) + current.timeout_ms;
  remainingSeconds.value = Number.isNaN(deadline) ? null : Math.max(0, Math.round((deadline - Date.now()) / 1000));
}
const countdownTimer = window.setInterval(tickCountdown, 500);
watch(() => interaction.value?.id, tickCountdown, { immediate: true });

/** 操作员切回这个页面时（窗口重新获得焦点）：数值弹窗的输入框拿回焦点，直接就能输入。 */
function focusNumberInput() {
  if (isInput.value && !isYesNo.value && interaction.value && document.activeElement !== inputEl.value) inputEl.value?.focus();
}
window.addEventListener("focus", focusNumberInput);
onUnmounted(() => {
  window.clearInterval(countdownTimer);
  window.removeEventListener("focus", focusNumberInput);
});

const remainingText = computed(() => {
  const total = remainingSeconds.value;
  if (total == null) return "";
  return `剩余 ${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}，超时未操作本测试项按失败处理`;
});

/** answer：「是 / 否」按钮点的那一个（是=1、否=0）；不传表示数值弹窗，取输入框里的数 */
async function submit(
  action: "confirm" | "input" | "manual_jog" | "abort" | "retry" | "retry_ask" | "skip" | "continue",
  answer?: number,
) {
  const current = interaction.value;
  if (!current || submitting.value || (action === "manual_jog" && jogBusy.value)) return;
  let value: number | string | undefined;
  if (action === "input" && answer !== undefined) {
    value = answer;
  } else if (action === "input" && isText.value) {
    const text = numberText.value.trim();
    if (text === "") {
      error.value = "请输入内容（不能为空）";
      return;
    }
    value = text;
  } else if (action === "input") {
    const text = numberText.value.trim();
    if (text === "") {
      error.value = "请输入数值";
      return;
    }
    value = Number(text);
    if (!Number.isFinite(value)) {
      error.value = "请输入有效数字";
      return;
    }
    if (current.min != null && value < current.min) {
      error.value = `输入值不能小于 ${current.min}`;
      return;
    }
    if (current.max != null && value > current.max) {
      error.value = `输入值不能大于 ${current.max}`;
      return;
    }
  }
  if (action === "abort") {
    // 终止整个测试是重操作：二次确认防手滑（确认框叠在本弹窗上面）
    const ok = await confirmDialog({
      title: "终止测试",
      message: "确定终止本次测试吗？将立即停止当前设备指令并执行收尾清理（关灯/停补发），本次运行按不合格处理，后面的测试项不再执行。",
      confirmLabel: "终止",
      danger: true,
    });
    // 确认框开着的那几秒里，这个弹窗可能已经被处理（超时、别处点了确认）：不再对它发终止
    if (!ok || interaction.value?.id !== current.id) return;
  }
  if (action === "retry") {
    // 重新测试此测试项：本次尝试按失败收场、整项从头重跑（弹窗会再次弹出），二次确认防手滑
    const ok = await confirmDialog({
      title: "重新测试此测试项",
      message: "确定本项人工确认失败并重新测试吗？当前尝试按失败记录，测试将从本项的第一个动作重新开始。",
      confirmLabel: "重新测试",
      danger: true,
    });
    if (!ok || interaction.value?.id !== current.id) return;
  }
  submitting.value = true;
  error.value = "";
  try {
    await api(`/api/test-runs/${current.run_id}/interaction`, {
      method: "POST",
      body: { interaction_id: current.id, action, value },
    });
  } catch (err) {
    // 409：这次交互已经处理过了（比如另一台电脑先点了，或者已经超时）——弹窗随刷新收起，不算错误
    if (!(err instanceof ApiError && err.status === 409)) error.value = (err as Error).message;
  } finally {
    submitting.value = false;
  }
  emit("done");
}
</script>

<template>
  <AppModal
    :open="!!interaction"
    :title="modalTitle"
    :eyebrow="modalEyebrow"
    :width="isManualJog ? '820px' : (showDiagnostics ? '640px' : '480px')"
    mandatory
  >
    <p v-if="itemName" class="interaction-item">
      测试项：{{ itemName }}<template v-if="queuedCount"> · 另有 {{ queuedCount }} 个弹窗待处理</template>
    </p>
    <!-- tabindex=-1：确认弹窗的焦点落在这里，键盘焦点不出弹窗，回车也不会误触确认 -->
    <p ref="messageEl" class="interaction-message" tabindex="-1">
      <span v-for="(seg, i) in messageSegments" :key="i" :style="seg.style">{{ seg.text }}</span>
    </p>
    <details v-if="interaction?.detail" :key="interaction.id" class="interaction-detail">
      <summary>查看详细说明</summary>
      <p class="interaction-detail-body">
        <span v-for="(seg, i) in detailSegments" :key="i" :style="seg.style">{{ seg.text }}</span>
      </p>
    </details>
    <DeviceDiagnosticsPanel
      v-if="showDiagnostics && interaction?.diagnostics"
      :key="interaction.id"
      :diagnostics="interaction.diagnostics!"
      :params="diagnosticsParams"
    />
    <ManualJogPanel
      v-if="isManualJog && interaction && run"
      :key="interaction.id"
      :run="run"
      :interaction="interaction"
      @update:busy="jogBusy = $event"
    />
    <form v-if="isInput && !isYesNo" class="interaction-input-row" @submit.prevent="submit('input')">
      <input
        ref="inputEl"
        class="input"
        :value="numberText"
        type="text"
        :inputmode="isText ? 'text' : 'decimal'"
        autocomplete="off"
        :placeholder="isText ? '请输入编号/文本（支持字母和数字）' : '请输入数值'"
        :min="isText ? undefined : interaction?.min ?? undefined"
        :max="isText ? undefined : interaction?.max ?? undefined"
        :disabled="submitting"
        :aria-label="isText ? '文本内容' : '数值'"
        @input="numberText = ($event.target as HTMLInputElement).value"
      >
      <span v-if="interaction?.unit" class="interaction-unit">{{ interaction.unit }}</span>
    </form>
    <p v-if="rangeText" class="interaction-range">{{ rangeText }}</p>
    <p v-if="error" class="interaction-error" role="alert">{{ error }}</p>
    <p v-if="remainingText" class="interaction-countdown">{{ remainingText }}</p>

    <template #footer>
      <template v-if="isManualJog">
        <div class="mj-fj-left">
          <button class="btn btn-ghost interaction-abort" type="button" :disabled="submitting" @click="submit('abort')">终止测试</button>
        </div>
        <span class="note mj-fj-hint">{{ jogBusy ? "指令执行中仍可暂停运动或终止测试" : "起点已调好后点右侧按钮 →" }}</span>
        <button class="btn mj-finish-btn" type="button" :disabled="submitting || jogBusy" @click="submit('manual_jog')">
          {{ submitting ? "正在关闭…" : jogBusy ? "指令执行中…" : "完成调整，继续测试" }}
        </button>
      </template>
      <template v-else>
      <div class="left">
        <button v-if="isRetryAsk" class="btn btn-primary" type="button" :disabled="submitting" @click="submit('retry_ask')">
          {{ submitting ? "请稍候…" : "重新测试此测试项" }}
        </button>
        <button v-if="isContinueAsk" class="btn btn-primary" type="button" :disabled="submitting" @click="submit('continue')">
          {{ submitting ? "请稍候…" : "继续后续测试" }}
        </button>
        <button v-else-if="showContinue" class="btn btn-secondary" type="button" :disabled="submitting" @click="submit('continue')">
          继续后续测试
        </button>
        <button v-if="isFailureAsk" class="btn btn-secondary" type="button" :disabled="submitting" @click="submit('skip')">
          {{ skipLabel }}
        </button>
        <button class="btn btn-ghost interaction-abort" type="button" :disabled="submitting" @click="submit('abort')">终止测试</button>
      </div>
      <!-- 是非题：点哪个就提交哪个值（是=1、否=0）；两个按钮都不自动获焦，回车 / 扫码枪的换行不会替员工选 -->
      <template v-if="isInput && isYesNo">
        <button class="btn btn-secondary interaction-choice" type="button" :disabled="submitting" @click="submit('input', 0)">否</button>
        <button class="btn btn-primary interaction-choice" type="button" :disabled="submitting" @click="submit('input', 1)">是</button>
      </template>
      <button v-else-if="isInput" class="btn btn-primary" type="button" :disabled="submitting" @click="submit('input')">
        {{ submitting ? "提交中…" : (isText ? "提交并记录" : "提交数值") }}
      </button>
      <button v-else-if="!isFailureAsk" class="btn btn-primary" type="button" :disabled="submitting" @click="submit('confirm')">
        {{ submitting ? "请稍候…" : "确认继续" }}
      </button>
      </template>
    </template>
  </AppModal>
</template>

<style scoped>
.interaction-item { margin: 0 0 8px; color: var(--text-3); font-size: 12.5px; }
.interaction-message { margin: 0; color: var(--text); font-size: 16px; font-weight: 600; line-height: 1.7; white-space: pre-wrap; word-break: break-word; }
.interaction-message:focus { outline: none; }
.interaction-detail { margin: 8px 0 0; font-size: 12.5px; color: var(--text-3); }
.interaction-detail summary { cursor: pointer; user-select: none; color: var(--text-3); width: fit-content; }
.interaction-detail summary:hover { color: var(--text-2); }
.interaction-detail-body { margin: 6px 0 0; color: var(--text-2); font-size: 13px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.interaction-input-row { display: flex; align-items: center; gap: 8px; margin-top: 14px; }
/* 沿用全局 .input 的深色底与聚焦描边；数值用等宽字体放大，产线上看得清 */
.interaction-input-row .input { flex: 1; min-width: 0; height: 42px; font: 600 18px/1.3 var(--font-mono); color-scheme: dark; }
.interaction-unit { flex: none; color: var(--text-2); font-size: 13px; }
.interaction-input-row .input { appearance: textfield; }
/* 是 / 否 两个按钮加宽一点，产线上好点 */
.interaction-choice { min-width: 96px; }
.interaction-range { margin: 6px 0 0; color: var(--text-3); font-size: 12.5px; }
.interaction-error { margin: 8px 0 0; color: var(--fail); font-size: 12.5px; }
.interaction-countdown { margin: 10px 0 0; color: var(--warning); font-size: 12.5px; }
.interaction-abort { color: var(--fail); }
.interaction-abort:hover:not(:disabled) { background: var(--fail-soft); }
.mj-fj-left { margin-right: auto; display: flex; align-items: center; }
.mj-fj-hint { margin-right: 12px; font-size: 13px; color: var(--text-2); font-weight: 600; }
.mj-finish-btn {
  min-width: 236px; min-height: 48px; font-size: 16px; font-weight: 800; letter-spacing: .5px;
  background: #16a34a; border-color: #16a34a; color: #fff; box-shadow: 0 4px 14px rgba(22, 163, 74, .3);
}
.mj-finish-btn:hover:not(:disabled) { background: #15803d; border-color: #15803d; }
.mj-finish-btn:disabled { opacity: .55; cursor: not-allowed; }
</style>
