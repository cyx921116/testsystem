<script setup lang="ts">
/** 通用手动点动面板（manual_jog 动作弹窗内嵌，eyebrow 为「手动控制」）。
 *  UI 分区防误点：① 正常操作区（点动调起点 + 光栅读数）→ ② 异常处理区（解锁/回零/重启MCU/暂停/恢复）→ 底部完成按钮。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { ApiError, api } from "../lib/api";
import { confirmDialog } from "../stores/confirm";
import type { RunInteraction, TestRun } from "../lib/types";
import NumericInput from "./NumericInput.vue";

const props = defineProps<{ run: TestRun; interaction: RunInteraction }>();
const emit = defineEmits<{ "update:busy": [value: boolean] }>();

interface StatusSnap {
  busy_cached?: boolean;
  state?: string;
  mpos?: number[];
  wpos?: number[];
  spindle?: { current?: number };
  grating_x?: number;
  grating_value?: number;
  grating_axis?: string;
  grating_error?: string;
}

const AXES_INDEX: Record<string, number> = { X: 0, Y: 1, Z: 2, A: 3 };
const STEP_CHOICES = [10, 1, 0.1, 0.05];

const status = ref<StatusSnap | null>(null);
const busy = ref(false);
const holdBusy = ref(false);
const statusInflight = ref(false);
const jogError = ref("");
const actionTip = ref("");
const gratingComm = computed(() => String(props.interaction.grating_comm || "").trim());
const gratingAxis = computed(() => {
  const raw = String(props.interaction.grating_axis || status.value?.grating_axis || "X").trim().toUpperCase();
  return raw || "X";
});
const step = ref<number | "">(Number(props.interaction.step) > 0 ? Number(props.interaction.step) : 1);
const feed = ref<number | "">(Number(props.interaction.feed) > 0 ? Number(props.interaction.feed) : 600);

watch(busy, (v) => emit("update:busy", v), { immediate: true });

const axes = computed(() => {
  const raw = props.interaction.axes;
  const list = Array.isArray(raw) && raw.length ? raw : ["X", "Y", "Z"];
  return list.filter((a): a is string => typeof a === "string" && ["X", "Y", "Z", "A"].includes(a)).slice(0, 4);
});

let timer: ReturnType<typeof setInterval> | null = null;
let statusSeq = 0;
let commandStatusSeq = 0;
let disposed = false;

async function pollStatus() {
  if (statusInflight.value || document.hidden || !props.run || disposed) return;
  const ticket = ++statusSeq;
  statusInflight.value = true;
  try {
    const res = await api<{ ok: boolean; status?: StatusSnap }>(`/api/test-runs/${props.run.id}/jog`, {
      method: "POST",
      body: { interaction_id: props.interaction.id, command: "status", params: {} },
    });
    if (disposed || ticket < commandStatusSeq || !res.status) return;
    if (!busy.value || res.status.busy_cached) status.value = res.status;
  } catch (err) {
    if (disposed || ticket < commandStatusSeq) return;
    if (err instanceof ApiError && (err.status === 409 || err.status === 422)) {
      // 弹窗已被处理或关闭时静默
    } else {
      jogError.value = (err as Error).message;
    }
  } finally {
    statusInflight.value = false;
  }
}

async function sendCmd(command: "move" | "unlock" | "home" | "reset_mcu" | "resume" | "hold" | "grating_clear", params: Record<string, unknown> = {}) {
  const isHold = command === "hold";
  if ((isHold ? holdBusy.value : busy.value) || !props.run) return;
  jogError.value = "";
  actionTip.value = "";
  if (isHold) holdBusy.value = true;
  else busy.value = true;
  try {
    const res = await api<{ ok: boolean; status?: StatusSnap }>(`/api/test-runs/${props.run.id}/jog`, {
      method: "POST",
      body: { interaction_id: props.interaction.id, command, params },
    });
    commandStatusSeq = ++statusSeq;
    if (!disposed && res.status) status.value = res.status;
    if (disposed) return;
    if (command === "grating_clear") actionTip.value = `光栅 ${gratingAxis.value} 通道已手动清零并通过回读校验`;
    if (command === "reset_mcu") actionTip.value = "MCU 已重启并回到 Idle，重启后请点【回零】找回原点，调好后再点右下角绿色按钮";
    if (command === "home") actionTip.value = "回零已完成，请继续把起点调到要求位置后点右下角绿色按钮";
    if (command === "unlock") actionTip.value = "已发送 $X 解锁，请确认上方设备状态已恢复 Idle 后再点动";
  } catch (err) {
    if (!disposed) jogError.value = (err as Error).message;
  } finally {
    if (isHold) holdBusy.value = false;
    else {
      busy.value = false;
      void pollStatus();
    }
  }
}

function doJog(axis: string, sign: number) {
  if (busy.value) return;
  const s = step.value === "" ? NaN : Number(step.value);
  if (!Number.isFinite(s) || s <= 0 || s > 50) {
    jogError.value = "点动步距必须在 (0, 50] mm 之间";
    return;
  }
  const f = feed.value === "" ? NaN : Number(feed.value);
  if (!Number.isFinite(f) || f < 1 || f > 6000) {
    jogError.value = "点动进给必须在 1~6000 mm/min 之间";
    return;
  }
  void sendCmd("move", { axis, distance: Number((sign * s).toFixed(4)), feed: f });
}

async function doHome() {
  const ok = await confirmDialog({
    title: "确认手动回零（HOME）",
    message: "回零会驱动各轴寻找零点开关并移动。确认当前工装已装好或已拆除到安全位置、回零路径无干涉后再继续？",
    confirmLabel: "确认回零",
  });
  if (ok) void sendCmd("home");
}

async function doResetMcu() {
  const ok = await confirmDialog({
    title: "确认重启 MCU",
    message: "重启 MCU 会立即复位控制器并重启机器（约 4~5 秒恢复），重启后必须重新回零才能继续自动走位。仅用于机器卡死或报警清不掉的场景。确认现在重启？",
    confirmLabel: "确认重启 MCU",
  });
  if (ok) void sendCmd("reset_mcu");
}

function fmtPos(v: unknown): string {
  return typeof v === "number" && Number.isFinite(v) ? v.toFixed(3) : "—";
}

function axisVal(field: "mpos" | "wpos", axis: string): unknown {
  const arr = status.value?.[field];
  return Array.isArray(arr) ? arr[AXES_INDEX[axis]] : undefined;
}

const stateRaw = computed(() => String(status.value?.state || "").toUpperCase());
const stateText = computed(() => {
  const map: Record<string, string> = {
    IDLE: "空闲 Idle（可点动）",
    ALARM: "报警锁定 Alarm",
    HOLD: "暂停中 Hold",
    RUN: "运动中 Run",
  };
  return status.value ? (map[stateRaw.value] || `状态 ${status.value.state}`) : "读取状态中…";
});
const stateClass = computed(() => {
  if (stateRaw.value === "IDLE") return "st-idle";
  if (stateRaw.value === "ALARM") return "st-alarm";
  if (stateRaw.value === "HOLD") return "st-hold";
  return "st-run";
});
const stepText = computed(() => (step.value === "" ? "—" : String(step.value)));

onMounted(() => {
  void pollStatus();
  timer = setInterval(() => void pollStatus(), 1000);
});
onUnmounted(() => {
  disposed = true;
  statusSeq += 1;
  if (timer) clearInterval(timer);
});
</script>

<template>
  <div class="mj-panel">
    <!-- 顶部操作路线指引：一眼看清该干什么、最后点哪里 -->
    <div class="mj-steps-bar" aria-label="操作步骤指引">
      <div class="mj-step-node active">
        <b>① 调起点</b><span>用下方 ± 按钮点动到要求位置</span>
      </div>
      <span class="mj-step-arrow">→</span>
      <div class="mj-step-node">
        <b>② 核对读数</b><span>看机器坐标与光栅数值</span>
      </div>
      <span class="mj-step-arrow">→</span>
      <div class="mj-step-node finish">
        <b>③ 完成继续</b><span>点右下角绿色按钮</span>
      </div>
    </div>

    <div class="mj-status-bar">
      <span class="mj-st-badge" :class="stateClass">{{ stateText }}</span>
      <span v-if="busy" class="mj-busy-note">正在执行指令，请稍候…</span>
      <button type="button" class="mj-mini-btn" :disabled="statusInflight" @click="pollStatus">刷新坐标</button>
    </div>

    <!-- ① 正常操作区 -->
    <section class="mj-section mj-daily">
      <div class="mj-sec-head">
        <span class="mj-sec-num">1</span>
        <div>
          <div class="mj-sec-title">点动调起点（正常操作只点这里）</div>
          <div class="mj-sec-sub">先选每次移动多少 mm（步距），再点对应轴的蓝色 − / ＋ 大按钮</div>
        </div>
      </div>

      <div class="mj-config-row">
        <div class="mj-step-chips">
          <span class="mj-cfg-label">单次步距：</span>
          <button
            v-for="s in STEP_CHOICES"
            :key="s"
            type="button"
            class="mj-step-chip"
            :class="{ active: Number(step) === s }"
            :disabled="busy"
            @click="step = s"
          >{{ s }} mm</button>
          <NumericInput
            class="mj-num-input"
            :value="step"
            step="any"
            max="50"
            title="自定义步距 mm（(0, 50]）"
            aria-label="自定义点动步距"
            :disabled="busy"
            @input="step = $event"
          />
        </div>
        <label class="mj-feed-label">
          手动点动速度 F：
          <NumericInput
            class="mj-feed-input"
            :value="feed"
            step="any"
            min="1"
            max="6000"
            title="点动进给 mm/min（1~6000）"
            aria-label="点动进给"
            :disabled="busy"
            @input="feed = $event"
          />
          <span class="mj-cfg-unit">mm/min</span>
        </label>
      </div>

      <div class="mj-jog-rows">
        <div v-for="ax in axes" :key="`jog-${ax}`" class="mj-jog-row">
          <span class="mj-jog-axis">{{ ax }} 轴</span>
          <button type="button" class="mj-jog-btn neg" :disabled="busy" :title="`${ax} 轴向负方向移动 ${stepText} mm`" @click="doJog(ax, -1)">
            − {{ stepText }} <small>mm</small>
          </button>
          <div class="mj-jog-coord">
            <b class="mono">{{ fmtPos(axisVal('mpos', ax)) }}</b>
            <span>mm · MPos</span>
          </div>
          <button type="button" class="mj-jog-btn pos" :disabled="busy" :title="`${ax} 轴向正方向移动 ${stepText} mm`" @click="doJog(ax, 1)">
            ＋ {{ stepText }} <small>mm</small>
          </button>
        </div>
      </div>

      <div v-if="gratingComm" class="mj-grating-card">
        <div class="mj-grating-info">
          <span class="mj-grating-title">光栅尺实时读数（{{ gratingAxis }} 通道 · {{ gratingComm }}）</span>
          <b class="mono mj-grating-val">{{ fmtPos(status?.grating_value ?? status?.grating_x) }} <small>mm</small></b>
          <span v-if="status?.grating_error" class="mj-grating-err">读数刷新偶发超时（显示上次有效值）：{{ status.grating_error }}</span>
          <span v-else class="mj-grating-hint">提示：关窗后脚本会自动清零并实测基准，一般不用手动点清零</span>
        </div>
        <button
          type="button"
          class="btn btn-secondary mj-grating-clear-btn"
          :disabled="busy || stateRaw !== 'IDLE'"
          :title="`手动清零光栅 ${gratingAxis} 通道（0x42，带线回读校验）`"
          @click="sendCmd('grating_clear')"
        >手动清零 {{ gratingAxis }} 通道</button>
      </div>

      <p v-if="actionTip" class="mj-ok-tip" role="status">{{ actionTip }}</p>
      <p v-if="jogError" class="mj-error" role="alert">{{ jogError }}</p>
    </section>

    <!-- ② 异常处理区（明确隔离，避免误点） -->
    <section class="mj-section mj-emergency">
      <div class="mj-sec-head">
        <span class="mj-sec-num warn">!</span>
        <div>
          <div class="mj-sec-title warn-title">异常处理区（正常调起点请勿点这里）</div>
          <div class="mj-sec-sub">只有报警锁定、需要重新回零、机器卡死或暂停时，才点对应的专用按钮</div>
        </div>
      </div>

      <div class="mj-em-grid">
        <button type="button" class="mj-em-card unlock" :disabled="busy" @click="sendCmd('unlock')">
          <b>解锁（清报警）</b>
          <span>Alarm 报警锁定时点（$X）</span>
        </button>
        <button type="button" class="mj-em-card home" :disabled="busy" @click="doHome">
          <b>回零（HOME）</b>
          <span>重新找机械原点（弹窗确认）</span>
        </button>
        <button type="button" class="mj-em-card reset" :disabled="busy" title="复位并重启控制器 MCU，重启后需重新回零" @click="doResetMcu">
          <b>重启 MCU</b>
          <span>卡死/报警清不掉时重启控制器</span>
        </button>
      </div>
      <div class="mj-hold-row">
        <button type="button" class="mj-hold-btn" :disabled="holdBusy" title="进给保持（暂停当前运动，运动中也可下发）" @click="sendCmd('hold')">暂停运动（Hold）</button>
        <button type="button" class="mj-hold-btn" :disabled="busy" title="解除暂停恢复运动" @click="sendCmd('resume')">恢复运动（Resume）</button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.mj-panel { margin-top: 10px; display: grid; gap: 12px; }

.mj-steps-bar {
  display: grid; grid-template-columns: 1fr auto 1fr auto 1.05fr; align-items: center; gap: 8px;
  padding: 8px 10px; border-radius: 8px; background: var(--surface-2, #171a20); border: 1px solid var(--border, #262a31);
}
.mj-step-node { display: grid; gap: 2px; padding: 4px 8px; border-radius: 6px; }
.mj-step-node b { font-size: 13px; color: var(--text-2); }
.mj-step-node span { font-size: 11.5px; color: var(--text-3, #8c8981); }
.mj-step-node.active { background: rgba(88, 181, 232, .12); border: 1px solid rgba(88, 181, 232, .4); }
.mj-step-node.active b { color: #58b5e8; }
.mj-step-node.finish { background: rgba(63, 210, 127, .12); border: 1px solid rgba(63, 210, 127, .45); }
.mj-step-node.finish b { color: #3fd27f; }
.mj-step-node.finish span { color: var(--text-2); }
.mj-step-arrow { color: var(--text-3, #8c8981); font-weight: 700; }

.mj-status-bar { display: flex; align-items: center; gap: 10px; font-size: 12.5px; }
.mj-st-badge { padding: 4px 12px; border-radius: 12px; font-weight: 700; }
.st-idle { background: rgba(63, 210, 127, .15); color: #3fd27f; }
.st-alarm { background: rgba(244, 100, 106, .2); color: #f4646a; }
.st-hold { background: rgba(245, 192, 68, .18); color: #f5c044; }
.st-run { background: rgba(88, 181, 232, .18); color: #58b5e8; }
.mj-busy-note { color: var(--warning, #f5c044); font-weight: 600; }
.mj-mini-btn { margin-left: auto; border: 1px solid var(--border-strong, #363c46); background: var(--surface-3, #1f232a); color: var(--text-2); border-radius: 5px; font-size: 12px; padding: 4px 10px; cursor: pointer; }

.mj-section { border-radius: 10px; padding: 12px; display: grid; gap: 11px; }
.mj-daily { border: 1px solid var(--primary-border, rgba(88, 181, 232, .35)); background: rgba(88, 181, 232, .04); }
.mj-sec-head { display: flex; align-items: flex-start; gap: 10px; }
.mj-sec-num {
  flex: none; width: 26px; height: 26px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
  background: #3b82f6; color: #fff; font-weight: 800; font-size: 14px;
}
.mj-sec-num.warn { background: #d97706; }
.mj-sec-title { font-size: 14.5px; font-weight: 700; color: var(--text); }
.mj-sec-sub { margin-top: 2px; font-size: 12px; color: var(--text-3, #8c8981); }

.mj-config-row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; font-size: 12.5px; color: var(--text-2); }
.mj-step-chips { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.mj-cfg-label { font-weight: 600; margin-right: 2px; }
.mj-step-chip { min-width: 52px; padding: 5px 8px; border: 1px solid var(--border-strong, #363c46); border-radius: 6px; background: var(--surface-2); color: var(--text-2); cursor: pointer; font-size: 12.5px; font-weight: 600; }
.mj-step-chip.active { background: rgba(59, 130, 246, .22); color: #93c5fd; border-color: #3b82f6; font-weight: 700; }
.mj-num-input { width: 68px; height: 30px; padding: 2px 6px; background: var(--surface-3); color: var(--text); border: 1px solid var(--border-strong); border-radius: 5px; }
.mj-feed-label { display: inline-flex; align-items: center; gap: 5px; }
.mj-feed-input { width: 76px; height: 30px; padding: 2px 6px; background: var(--surface-3); color: var(--text); border: 1px solid var(--border-strong); border-radius: 5px; }
.mj-cfg-unit { color: var(--text-3, #8c8981); font-size: 11.5px; }

.mj-jog-rows { display: grid; gap: 8px; }
.mj-jog-row {
  display: grid; grid-template-columns: 58px minmax(0, 1fr) minmax(0, 1.2fr) minmax(0, 1fr); align-items: center; gap: 10px;
  padding: 7px 10px; border: 1px solid var(--border, #262a31); border-radius: 8px; background: var(--surface, #121418);
}
.mj-jog-axis { font-size: 16px; font-weight: 800; color: var(--text); }
.mj-jog-btn {
  min-height: 46px; border-radius: 8px; border: 1px solid rgba(59, 130, 246, .45); cursor: pointer;
  font-size: 17px; font-weight: 800; font-family: inherit; color: #e0edff; background: rgba(37, 99, 235, .28);
}
.mj-jog-btn small { font-size: 12px; font-weight: 600; opacity: .85; }
.mj-jog-btn:hover:not(:disabled) { background: rgba(37, 99, 235, .45); border-color: #3b82f6; }
.mj-jog-btn:disabled { opacity: .45; cursor: not-allowed; }
.mj-jog-btn.neg { border-color: rgba(96, 165, 250, .35); background: rgba(30, 64, 175, .22); }
.mj-jog-coord { display: grid; justify-items: center; gap: 1px; }
.mj-jog-coord b { font-size: 21px; color: var(--text); font-variant-numeric: tabular-nums; }
.mj-jog-coord span { font-size: 11px; color: var(--text-3, #8c8981); }

.mj-grating-card {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 10px 12px; border: 1px solid var(--primary-border, #5c4b28); border-radius: 8px; background: var(--primary-soft, rgba(255, 210, 122, .08));
}
.mj-grating-info { display: grid; gap: 3px; min-width: 240px; flex: 1; }
.mj-grating-title { font-size: 12.5px; font-weight: 600; color: var(--text-2); }
.mj-grating-val { font-size: 26px; color: var(--primary-strong, #ffd27a); font-variant-numeric: tabular-nums; }
.mj-grating-val small { font-size: 14px; font-weight: 600; }
.mj-grating-err { font-size: 11px; color: var(--fail, #f4646a); }
.mj-grating-hint { font-size: 11.5px; color: var(--text-3, #8c8981); }
.mj-grating-clear-btn { min-width: 138px; min-height: 36px; font-weight: 600; font-size: 12.5px; }

.mj-ok-tip { margin: 0; padding: 7px 10px; border-radius: 6px; background: rgba(63, 210, 127, .12); color: #3fd27f; font-size: 12.5px; font-weight: 600; }
.mj-error { margin: 0; padding: 8px 10px; border-radius: 6px; background: var(--fail-soft); color: var(--fail); font-size: 12.5px; line-height: 1.5; }

.mj-emergency { border: 1px dashed rgba(217, 119, 6, .55); background: rgba(217, 119, 6, .04); }
.warn-title { color: #f5b74a; }
.mj-em-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.mj-em-card {
  display: grid; gap: 4px; justify-items: start; text-align: left; padding: 9px 11px; border-radius: 8px; cursor: pointer;
  background: var(--surface, #121418); border: 1px solid var(--border-strong, #363c46); font-family: inherit; color: var(--text);
}
.mj-em-card b { font-size: 14px; font-weight: 700; }
.mj-em-card span { font-size: 11px; color: var(--text-3, #8c8981); line-height: 1.4; }
.mj-em-card.unlock { border-color: rgba(88, 181, 232, .45); }
.mj-em-card.unlock b { color: #58b5e8; }
.mj-em-card.home { border-color: rgba(245, 183, 74, .5); }
.mj-em-card.home b { color: #f5b74a; }
.mj-em-card.reset { border-color: rgba(244, 100, 106, .55); }
.mj-em-card.reset b { color: #f4646a; }
.mj-em-card:hover:not(:disabled) { background: var(--surface-2, #1b1f26); }
.mj-em-card:disabled { opacity: .45; cursor: not-allowed; }

.mj-hold-row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.mj-hold-btn {
  min-height: 34px; border-radius: 6px; border: 1px solid var(--border-strong, #363c46);
  background: var(--surface-2, #171a20); color: var(--text-2); font-size: 12.5px; cursor: pointer;
}
.mj-hold-btn:disabled { opacity: .45; cursor: not-allowed; }

@media (max-width: 700px) {
  .mj-em-grid { grid-template-columns: 1fr; }
  .mj-steps-bar { grid-template-columns: 1fr; }
  .mj-step-arrow { display: none; }
}
</style>
