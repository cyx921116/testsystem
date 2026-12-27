<script setup lang="ts">
/**
 * 摄像头实时画面弹窗：流程里的「摄像头实时画面」动作运行到这里时，执行线程暂停等员工看画面；
 * 运行详情轮询返回的 kind=camera_view 交互非空时弹出。
 *
 * 画面来源按后端解析结果分三种：
 * - device：内嵌 CameraLiveView 直连设备摄像头通道拉实时流；
 * - simulator：通讯项是内置仿真（没有真实摄像头），显示占位动画，不假装有画面；
 * - unavailable：取不到设备 IP（设备没联网 WiFi 或广播不可达），提示改人工目视。
 *
 * 必须操作才能继续：没有关闭按钮，Escape / 点遮罩也不关（AppModal 的 mandatory 模式）；
 * 「确认」= 画面已检查；「终止测试」走二次确认。超时由后端判定，这里只显示剩余时间。
 */
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import AppModal from "./AppModal.vue";
import CameraLiveView from "./CameraLiveView.vue";
import { ApiError, api } from "../lib/api";
import { playAttention } from "../lib/sound";
import type { CameraAdviceResult, RunInteraction, TestRun } from "../lib/types";
import { confirmDialog } from "../stores/confirm";

const props = defineProps<{ run: TestRun | null }>();
/** 员工的操作已受理（或已被别处处理）：页面立刻刷新一次运行状态，不等下一次轮询 */
const emit = defineEmits<{ done: [] }>();

/** 待处理的摄像头画面交互（人工确认/输入弹窗由 InteractionModal 负责，两者互不接管） */
const interaction = computed<RunInteraction | null>(() => {
  const run = props.run;
  if (!run || run.status !== "RUNNING") return null;
  return run.interactions?.find((item) => item.kind === "camera_view") ?? null;
});
const itemName = computed(() => {
  const path = interaction.value?.item_path;
  return path ? props.run?.items.find((item) => item.path === path)?.name ?? "" : "";
});

const error = ref("");
const submitting = ref(false);
const remainingSeconds = ref<number | null>(null);
const streamVisible = ref(true);
const liveView = ref<{ stopStream: () => void; getLiveInfo?: () => { blob: Blob | null; seq: number; fps: number } } | null>(null);

const advice = ref<CameraAdviceResult | null>(null);
const adviceError = ref("");
const liveFps = ref(0);
const adviceBusy = ref(false);
let lastAnalyzedSeq = -1;
let firstAdviceTimeout = 0;

/** 换了一个新的待处理弹窗：清掉报错与上一次算法建议，提示音喊人 */
watch(() => interaction.value?.id, (id) => {
  streamVisible.value = Boolean(id);
  advice.value = null;
  adviceError.value = "";
  liveFps.value = 0;
  lastAnalyzedSeq = -1;
  if (firstAdviceTimeout) window.clearTimeout(firstAdviceTimeout);
  if (!id) {
    liveView.value?.stopStream();
    return;
  }
  error.value = "";
  playAttention();
  tickCountdown();
  firstAdviceTimeout = window.setTimeout(() => { void tickAdvice(); }, 700);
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

const remainingText = computed(() => {
  const total = remainingSeconds.value;
  if (total == null) return "";
  return `剩余 ${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}，超时未确认本测试项按失败处理`;
});

onUnmounted(() => {
  window.clearInterval(countdownTimer);
  window.clearInterval(adviceTimer);
  if (firstAdviceTimeout) window.clearTimeout(firstAdviceTimeout);
});

const fpsText = computed(() => liveFps.value > 0 ? `${liveFps.value.toFixed(1)} fps` : "统计中");

async function blobToBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  return btoa(binary);
}

/** 直接把弹窗已经收到的当前 JPEG 帧发给终端本地分析：不另开 WebSocket，不抢摄像头唯一观众位。 */
async function tickAdvice() {
  const current = interaction.value;
  if (!current || current.mode !== "device" || !current.inspect || submitting.value || !streamVisible.value) return;
  const lv = liveView.value;
  if (!lv?.getLiveInfo) return;
  const info = lv.getLiveInfo();
  liveFps.value = info.fps;
  if (!info.blob || info.seq === lastAnalyzedSeq || adviceBusy.value) return;
  const reqId = current.id;
  const profileSpec = current.inspect;
  const seq = info.seq;
  adviceBusy.value = true;
  try {
    const imageBase64 = await blobToBase64(info.blob);
    if (interaction.value?.id !== reqId) return;
    const result = await api<CameraAdviceResult>("/api/camera-inspect-frame", {
      method: "POST",
      body: { profile: profileSpec, image_base64: imageBase64 },
    });
    if (interaction.value?.id !== reqId) return;
    advice.value = result;
    adviceError.value = "";
    lastAnalyzedSeq = seq;
  } catch (err) {
    if (interaction.value?.id === reqId) {
      adviceError.value = (err as Error).message || "算法分析失败";
      lastAnalyzedSeq = seq;
    }
  } finally {
    adviceBusy.value = false;
  }
}
const adviceTimer = window.setInterval(() => { void tickAdvice(); }, 2000);

async function submit(action: "camera_view" | "abort") {
  const current = interaction.value;
  if (!current || submitting.value) return;
  if (action === "abort") {
    // 终止整个测试是重操作：二次确认防手滑（确认框叠在本弹窗上面）
    const ok = await confirmDialog({
      title: "终止测试",
      message: "确定终止本次测试吗？本次运行将按不合格处理，后面的测试项不再执行。",
      confirmLabel: "终止",
      danger: true,
    });
    // 确认框开着的那几秒里，这个弹窗可能已经被处理（超时、别处点了确认）：不再对它发终止
    if (!ok || interaction.value?.id !== current.id) return;
  }
  submitting.value = true;
  error.value = "";
  const closedStream = streamVisible.value;
  if (closedStream) {
    // 先关弹窗实时流（并阻止 2 秒自动重连）再通知后端继续：摄像头同一时刻只服务一个观众，
    // 否则后端抓帧会和还没卸载的浏览器拉流互抢，抓帧失败丢照片。确认与终止都先停流。
    streamVisible.value = false;
    liveView.value?.stopStream();
    await nextTick();
    if (action === "camera_view" && current.mode === "device") {
      // 给设备摄像头服务端留出释放旧会话的时间，再唤醒后端自动抓帧
      await new Promise((resolve) => window.setTimeout(resolve, 500));
      if (interaction.value?.id !== current.id) {
        submitting.value = false;
        return;
      }
    }
  }
  try {
    await api(`/api/test-runs/${current.run_id}/interaction`, {
      method: "POST",
      body: { interaction_id: current.id, action, value: null },
    });
  } catch (err) {
    // 409：这次交互已经处理过了（比如另一台电脑先点了，或者已经超时）——弹窗随刷新收起，不算错误
    if (!(err instanceof ApiError && err.status === 409)) {
      error.value = (err as Error).message;
      // 网络抖动导致确认没送达：恢复实时流让员工继续看画面重试
      if (closedStream) streamVisible.value = true;
    }
  } finally {
    submitting.value = false;
  }
  emit("done");
}
</script>

<template>
  <AppModal
    :open="!!interaction"
    title="摄像头实时画面"
    eyebrow="摄像头实时画面"
    :width="interaction?.mode === 'device' && interaction?.inspect ? '820px' : '660px'"
    mandatory
  >
    <p v-if="itemName" class="cam-item">测试项：{{ itemName }}</p>
    <p class="cam-message" :class="{ 'cam-message-compact': interaction?.mode === 'device' && interaction?.inspect }">{{ interaction?.message }}</p>

    <div class="cam-stage" :class="{ 'cam-stage-with-advice': interaction?.mode === 'device' && interaction?.inspect }">
      <CameraLiveView
        v-if="streamVisible && interaction?.mode === 'device'"
        ref="liveView"
        :host="interaction.host || ''"
        :port="interaction.port || 82"
      />
      <div v-else-if="interaction?.mode === 'device'" class="cam-placeholder cam-unavailable">
        <p>实时画面已关闭，正在保存本张抓图并继续测试…</p>
      </div>
      <!-- 仿真通讯项没有真实摄像头：占位动画演示弹窗链路，角标说明不装假 -->
      <div v-else-if="interaction?.mode === 'simulator'" class="cam-placeholder">
        <div class="cam-sim-pattern">
          <span class="cam-sim-cross" />
        </div>
        <span class="cam-sim-badge">仿真模式 · 无真实摄像头画面</span>
      </div>
      <!-- 取不到设备 IP（设备没联网 WiFi）：明确说明，不卡流程 -->
      <div v-else class="cam-placeholder cam-unavailable">
        <p>未能获取设备 IP，无法显示摄像头画面。</p>
        <p>摄像头画面走设备的 WiFi 通道：确认设备已联网、本机与设备在同一网络，或到「手动控制」页扫描/填写设备 IP。</p>
        <p>也可以直接目视判定画面质量后点「确认」。</p>
      </div>
    </div>

    <div v-if="interaction?.mode === 'device' && interaction?.inspect" class="cam-advice" :class="advice ? (advice.pass ? 'advice-ok' : 'advice-ng') : 'advice-pending'">
      <div class="cam-advice-head">
        <span class="cam-advice-title">算法判定建议（实时参考）</span>
        <span class="cam-advice-fps">帧率 {{ fpsText }}<span v-if="adviceBusy"> · 刷新中…</span></span>
        <span v-if="advice" class="cam-advice-badge" :class="advice.pass ? 'badge-ok' : 'badge-ng'">
          {{ advice.verdict_label }}（{{ advice.passed_count }}/{{ advice.total_count }} 项达标）
        </span>
        <span v-else class="cam-advice-badge badge-pending">{{ adviceBusy ? "算法分析中…" : "等待画面帧" }}</span>
      </div>
      <p v-if="advice" class="cam-advice-summary">{{ advice.summary }}</p>
      <ul v-if="advice?.checks.length" class="cam-advice-list">
        <li v-for="item in advice.checks" :key="item.name" :class="{ 'row-ng': !item.pass && !item.skipped, 'row-ok': item.pass || item.skipped }">
          <span class="cam-check-mark">{{ item.skipped ? "—" : item.pass ? "✓" : "✕" }}</span>
          <span class="cam-check-label">{{ item.label }}</span>
          <span class="cam-check-text">{{ item.text }}</span>
        </li>
      </ul>
      <p v-if="adviceError" class="cam-advice-error" role="status">{{ advice ? "最近一次刷新未成功：" : "" }}{{ adviceError }}</p>
      <p class="cam-advice-note">建议仅供参考，不改变本流程判定方式（卡顿请结合实时画面与上方帧率判断）。</p>
    </div>

    <p v-if="error" class="cam-error" role="alert">{{ error }}</p>
    <p v-if="remainingText" class="cam-countdown">{{ remainingText }}</p>

    <template #footer>
      <div class="left">
        <button class="btn btn-ghost cam-abort" type="button" :disabled="submitting" @click="submit('abort')">终止测试</button>
      </div>
      <button class="btn btn-primary" type="button" :disabled="submitting" @click="submit('camera_view')">
        {{ submitting ? "请稍候…" : "确认（画面已检查）" }}
      </button>
    </template>
  </AppModal>
</template>

<style scoped>
.cam-item { margin: 0 0 8px; color: var(--text-3); font-size: 12.5px; }
.cam-message { margin: 0; color: var(--text); font-size: 16px; font-weight: 600; line-height: 1.7; white-space: pre-wrap; word-break: break-word; }
.cam-message-compact { font-size: 14px; line-height: 1.45; }
.cam-stage { margin-top: 14px; }
.cam-stage-with-advice { margin-top: 8px; }
.cam-stage-with-advice :deep(.camera-stage) { min-height: 180px; }
.cam-stage-with-advice :deep(.camera-frame) { max-height: 195px; }
.cam-error { margin: 8px 0 0; color: var(--fail); font-size: 12.5px; }
.cam-countdown { margin: 10px 0 0; color: var(--warning); font-size: 12.5px; }
.cam-abort { color: var(--fail); }
.cam-abort:hover:not(:disabled) { background: var(--fail-soft); }

/* 仿真占位：静态测试图卡 + 移动十字线，演示弹窗链路在动 */
.cam-placeholder { position: relative; background: #000; border-radius: var(--radius); overflow: hidden; min-height: 240px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; }
.cam-sim-pattern {
  position: relative; width: min(320px, 100%); aspect-ratio: 16 / 9; border-radius: 6px; overflow: hidden;
  background:
    repeating-linear-gradient(0deg, rgba(255, 255, 255, 0.08) 0 1px, transparent 1px 24px),
    repeating-linear-gradient(90deg, rgba(255, 255, 255, 0.08) 0 1px, transparent 1px 24px),
    linear-gradient(135deg, #12303c 0%, #0c1f27 100%);
}
.cam-sim-cross { position: absolute; top: 50%; left: 50%; width: 34px; height: 34px; margin: -17px 0 0 -17px; animation: cam-sim-drift 6s ease-in-out infinite alternate; }
.cam-sim-cross::before, .cam-sim-cross::after { content: ""; position: absolute; background: var(--pass); }
.cam-sim-cross::before { left: 50%; top: 0; width: 2px; height: 100%; margin-left: -1px; }
.cam-sim-cross::after { top: 50%; left: 0; height: 2px; width: 100%; margin-top: -1px; }
@keyframes cam-sim-drift {
  0% { transform: translate(-70px, -30px); }
  40% { transform: translate(60px, 20px); }
  100% { transform: translate(-30px, 35px); }
}
.cam-sim-badge { padding: 3px 10px; border-radius: 999px; background: var(--warning-soft); color: var(--warning); font-size: 11.5px; font-weight: 600; }
.cam-unavailable p { margin: 2px 0; color: var(--text-2); font-size: 13px; line-height: 1.7; text-align: center; max-width: 420px; }
.cam-unavailable p:first-child { color: var(--text); font-weight: 600; }

.cam-advice { margin-top: 8px; padding: 7px 10px; border-radius: var(--radius); border: 1px solid var(--border, rgba(127, 127, 127, 0.25)); background: var(--surface-2, rgba(127, 127, 127, 0.05)); }
.cam-advice.advice-ok { border-color: var(--pass); background: var(--pass-soft); }
.cam-advice.advice-ng { border-color: var(--fail); background: var(--fail-soft); }
.cam-advice-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.cam-advice-title { font-size: 12.5px; font-weight: 700; color: var(--text); }
.cam-advice-badge { font-size: 11.5px; font-weight: 700; padding: 1px 8px; border-radius: 999px; }
.badge-ok { color: var(--pass); background: var(--surface, #fff); border: 1px solid var(--pass); }
.badge-ng { color: var(--fail); background: var(--surface, #fff); border: 1px solid var(--fail); }
.badge-pending { color: var(--text-3); background: transparent; border: 1px solid var(--border, rgba(127, 127, 127, 0.3)); }
.cam-advice-fps { margin: 0; font-size: 11.5px; color: var(--text-2); }
.cam-advice-summary { margin: 4px 0 0; font-size: 12px; font-weight: 600; color: var(--text); line-height: 1.4; }
.cam-advice-list { list-style: none; margin: 5px 0 0; padding: 0; max-height: 108px; overflow-y: auto; display: flex; flex-direction: column; gap: 3px; }
.cam-advice-list li { display: flex; gap: 6px; align-items: baseline; font-size: 12px; line-height: 1.35; flex-wrap: wrap; }
.row-ok { color: var(--text); }
.row-ng { color: var(--fail); }
.cam-check-mark { font-weight: 800; width: 14px; flex: none; }
.row-ok .cam-check-mark { color: var(--pass); }
.cam-check-label { font-weight: 600; flex: none; }
.cam-check-text { color: inherit; opacity: 0.9; word-break: break-word; }
.cam-advice-error { margin: 4px 0 0; font-size: 12px; color: var(--warning); line-height: 1.35; }
.cam-advice-note { margin: 5px 0 0; font-size: 11px; color: var(--text-3); }
</style>
