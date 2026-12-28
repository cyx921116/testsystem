<script setup lang="ts">
/** 通用手动点动面板（manual_jog 动作弹窗内嵌）：点动轴、实时机械/工作坐标与状态、恢复/回零/解锁/暂停。
 *  指令走执行器为本次运行开放的 /api/test-runs/{run_id}/jog 通道（用运行自己的连接，不占手动页串口）。 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { ApiError, api } from "../lib/api";
import { confirmDialog } from "../stores/confirm";
import type { RunInteraction, TestRun } from "../lib/types";

const props = defineProps<{ run: TestRun; interaction: RunInteraction }>();

interface StatusSnap {
  state?: string;
  mpos?: number[];
  wpos?: number[];
  spindle?: { current?: number };
}

const AXES_INDEX: Record<string, number> = { X: 0, Y: 1, Z: 2, A: 3 };
const STEP_CHOICES = [10, 1, 0.1, 0.05];

const status = ref<StatusSnap | null>(null);
const busy = ref(false);
const statusInflight = ref(false);
const jogError = ref("");
const step = ref(Number(props.interaction.step) > 0 ? Number(props.interaction.step) : 1);
const feed = ref(Number(props.interaction.feed) > 0 ? Number(props.interaction.feed) : 600);

const axes = computed(() => {
  const raw = props.interaction.axes;
  const list = Array.isArray(raw) && raw.length ? raw : ["X", "Y", "Z"];
  return list.filter((a): a is string => typeof a === "string" && ["X", "Y", "Z", "A"].includes(a)).slice(0, 4);
});

let timer: ReturnType<typeof setInterval> | null = null;

async function pollStatus() {
  if (statusInflight.value || document.hidden || !props.run) return;
  statusInflight.value = true;
  try {
    const res = await api<{ ok: boolean; status?: StatusSnap }>(`/api/test-runs/${props.run.id}/jog`, {
      method: "POST",
      body: { interaction_id: props.interaction.id, command: "status", params: {} },
    });
    if (res.status) status.value = res.status;
  } catch (err) {
    if (err instanceof ApiError && (err.status === 409 || err.status === 422)) {
      // 弹窗已被处理或关闭时静默，由 InteractionModal 轮询收窗
    } else {
      jogError.value = (err as Error).message;
    }
  } finally {
    statusInflight.value = false;
  }
}

async function sendCmd(command: "move" | "unlock" | "home" | "resume" | "hold", params: Record<string, unknown> = {}) {
  if (busy.value || !props.run) return;
  jogError.value = "";
  busy.value = true;
  try {
    const res = await api<{ ok: boolean; status?: StatusSnap }>(`/api/test-runs/${props.run.id}/jog`, {
      method: "POST",
      body: { interaction_id: props.interaction.id, command, params },
    });
    if (res.status) status.value = res.status;
  } catch (err) {
    jogError.value = (err as Error).message;
    await pollStatus();
  } finally {
    busy.value = false;
  }
}

function doJog(axis: string, sign: number) {
  const s = Number(step.value);
  if (!Number.isFinite(s) || s <= 0 || s > 50) {
    jogError.value = "点动步距必须在 (0, 50] mm 之间";
    return;
  }
  const f = Number(feed.value);
  if (!Number.isFinite(f) || f < 1 || f > 6000) {
    jogError.value = "点动进给必须在 1~6000 mm/min 之间";
    return;
  }
  void sendCmd("move", { axis, distance: Number((sign * s).toFixed(4)), feed: f });
}

async function doHome() {
  const ok = await confirmDialog({
    title: "确认手动回零",
    message: "手动回零会驱动三轴（含 A 轴按机型）寻找零点开关并回间隙位。确认当前工装、点动位置与行程无干涉后继续？",
    confirmLabel: "确认回零",
  });
  if (ok) void sendCmd("home");
}

function fmtPos(v: unknown): string {
  return typeof v === "number" && Number.isFinite(v) ? v.toFixed(3) : "—";
}

function axisVal(field: "mpos" | "wpos", axis: string): unknown {
  const arr = status.value?.[field];
  return Array.isArray(arr) ? arr[AXES_INDEX[axis]] : undefined;
}

const stateText = computed(() => String(status.value?.state || "读取中…"));
const stateClass = computed(() => {
  const s = stateText.value.toUpperCase();
  if (s === "IDLE") return "st-idle";
  if (s === "ALARM") return "st-alarm";
  if (s === "HOLD") return "st-hold";
  return "st-run";
});

onMounted(() => {
  void pollStatus();
  timer = setInterval(() => void pollStatus(), 1000);
});
onUnmounted(() => {
  if (timer) clearInterval(timer);
});
</script>

<template>
  <div class="mj-panel">
    <div class="mj-status-bar">
      <span class="mj-st-badge" :class="stateClass">设备状态：{{ stateText }}</span>
      <span class="mj-sub">主轴转速：{{ fmtPos(status?.spindle?.current) }} rpm</span>
      <span class="mj-sub" v-if="busy">指令执行中…</span>
      <button type="button" class="mj-mini-btn" :disabled="busy || statusInflight" @click="pollStatus">刷新坐标</button>
    </div>

    <div class="mj-axis-cards">
      <div v-for="ax in axes" :key="ax" class="mj-axis-card">
        <div class="mj-axis-title">{{ ax }} 轴</div>
        <div class="mj-coord-row"><span>机械 MPos</span><b class="mono">{{ fmtPos(axisVal('mpos', ax)) }}</b></div>
        <div class="mj-coord-row"><span>工作 WPos</span><b class="mono">{{ fmtPos(axisVal('wpos', ax)) }}</b></div>
      </div>
    </div>

    <div class="mj-config-row">
      <div class="mj-step-chips">
        <span>步距(mm)：</span>
        <button
          v-for="s in STEP_CHOICES"
          :key="s"
          type="button"
          class="mj-step-chip"
          :class="{ active: Number(step) === s }"
          :disabled="busy"
          @click="step = s"
        >{{ s }}</button>
        <input
          class="mj-num-input"
          type="number"
          step="any"
          min="0.01"
          max="50"
          title="自定义步距 mm（0.01~50）"
          :value="String(step)"
          @input="step = Number(($event.target as HTMLInputElement).value)"
        >
      </div>
      <label class="mj-feed-label">
        进给 F：
        <input class="mj-feed-input" type="number" min="1" max="6000" :value="String(feed)" @input="feed = Number(($event.target as HTMLInputElement).value)" />
      </label>
    </div>

    <div class="mj-jog-rows">
      <div v-for="ax in axes" :key="`jog-${ax}`" class="mj-jog-row">
        <strong class="mj-jog-label">{{ ax }} 轴</strong>
        <button type="button" class="btn btn-secondary mj-jog-btn" :disabled="busy" @click="doJog(ax, -1)">− {{ step }} mm</button>
        <span class="mono mj-jog-pos">{{ fmtPos(axisVal('mpos', ax)) }} mm</span>
        <button type="button" class="btn btn-secondary mj-jog-btn" :disabled="busy" @click="doJog(ax, 1)">＋ {{ step }} mm</button>
      </div>
    </div>

    <div class="mj-tools-row">
      <button type="button" class="btn btn-secondary mj-tool-btn" :disabled="busy" @click="sendCmd('resume')">恢复</button>
      <button type="button" class="btn btn-secondary mj-tool-btn" :disabled="busy" @click="doHome">回零</button>
      <button type="button" class="btn btn-secondary mj-tool-btn" :disabled="busy" @click="sendCmd('unlock')">解锁</button>
      <button type="button" class="btn btn-secondary mj-tool-btn mj-hold-btn" :disabled="busy" @click="sendCmd('hold')">暂停</button>
    </div>

    <p v-if="jogError" class="mj-error" role="alert">{{ jogError }}</p>
    <p class="mj-tip">恢复＝解除 Hold 暂停；回零＝重新 HOME；解锁＝$X 解除 Alarm 锁定；暂停＝! 进给保持。单次点动超软限位会被自动拦截。</p>
  </div>
</template>

<style scoped>
.mj-panel { margin-top: 12px; display: grid; gap: 10px; }
.mj-status-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; font-size: 12px; }
.mj-st-badge { padding: 3px 10px; border-radius: 12px; font-weight: 600; font-family: var(--mono); }
.st-idle { background: rgba(63, 210, 127, .15); color: #3fd27f; }
.st-alarm { background: rgba(244, 100, 106, .18); color: #f4646a; }
.st-hold { background: rgba(245, 192, 68, .18); color: #f5c044; }
.st-run { background: rgba(88, 181, 232, .18); color: #58b5e8; }
.mj-sub { color: var(--text-3, #8c8981); }
.mj-mini-btn { margin-left: auto; border: 1px solid var(--border-strong, #363c46); background: var(--surface-3, #1f232a); color: var(--text-2); border-radius: 5px; font-size: 11.5px; padding: 3px 9px; cursor: pointer; }
.mj-axis-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; min-width: 0; }
.mj-axis-card { border: 1px solid var(--border, #262a31); border-radius: 8px; background: var(--surface, #121418); padding: 8px 10px; display: grid; gap: 4px; }
.mj-axis-title { font-weight: 600; font-size: 13px; color: var(--primary-strong, #ffd27a); }
.mj-coord-row { display: flex; justify-content: space-between; font-size: 12px; color: var(--text-3); }
.mj-coord-row b { color: var(--text, #f1efe9); font-size: 13px; }
.mj-config-row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; font-size: 12px; color: var(--text-2); }
.mj-step-chips { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; }
.mj-step-chip { min-width: 34px; padding: 4px 7px; border: 1px solid var(--border-strong, #363c46); border-radius: 5px; background: var(--surface-2); color: var(--text-2); cursor: pointer; font-family: var(--mono); font-size: 12px; }
.mj-step-chip.active { background: var(--primary-soft); color: var(--primary-strong); border-color: var(--primary-border); font-weight: 700; }
.mj-num-input { width: 66px; height: 28px; padding: 2px 6px; background: var(--surface-3); color: var(--text); border: 1px solid var(--border-strong); border-radius: 5px; }
.mj-feed-label { display: inline-flex; align-items: center; gap: 4px; }
.mj-feed-input { width: 72px; height: 28px; padding: 2px 6px; background: var(--surface-3); color: var(--text); border: 1px solid var(--border-strong); border-radius: 5px; }
.mj-jog-rows { display: grid; gap: 6px; }
.mj-jog-row { display: grid; grid-template-columns: 40px minmax(0, 1fr) minmax(0, 1.1fr) minmax(0, 1fr); align-items: center; gap: 8px; min-width: 0; }
.mj-jog-label { font-size: 13px; }
.mj-jog-btn { min-height: 40px; font-size: 14px; font-weight: 600; }
.mj-jog-pos { text-align: center; font-size: 13px; color: var(--text-2); }
.mj-tools-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
.mj-tool-btn { min-height: 36px; font-size: 13px; }
.mj-hold-btn { color: var(--warning, #f5c044); }
.mj-error { margin: 0; padding: 7px 10px; border-radius: 6px; background: var(--fail-soft); color: var(--fail); font-size: 12px; line-height: 1.5; }
.mj-tip { margin: 0; color: var(--text-3); font-size: 11px; line-height: 1.5; }
</style>
