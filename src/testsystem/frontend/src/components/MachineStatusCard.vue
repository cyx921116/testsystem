<script setup lang="ts">
/** 统一机器状态面板（手动控制顶部与设备诊断共用）：运行状态/加工进度 + 刀具、主轴、进给、激光、探针（手动页附温度），
 *  连接与轮询共享 carveraConnection。手动页可通过 #connection / #footer 插槽接入连接按钮与设备操作，不另起重复状态块。 */
import { computed, ref } from "vue";
import { connected, status, statusError, updatedAt } from "../stores/carveraConnection";
import { PROBE_ZERO_HINT } from "../lib/constants";

const props = withDefaults(defineProps<{ showTemperature?: boolean }>(), { showTemperature: false });

const rawOpen = ref(false);
const hasLive = computed(() => connected.value && !!status.value);
const stateClass = computed(() => {
  if (!hasLive.value) return "";
  const s = String(status.value?.state ?? "");
  return /alarm|error|halt/i.test(s) ? "fail" : /run|jog|home/i.test(s) ? "run" : "idle";
});
const stateText = computed(() => {
  if (!connected.value) return "—";
  return String(status.value?.state ?? "").trim() || (status.value ? "—" : "查询中…");
});
const stateGlyph = computed(() => (stateClass.value === "fail" ? "⚠" : stateClass.value === "run" ? "▶" : "◦"));
const progress = computed(() => Math.max(0, Math.min(100, Number(status.value?.progress?.percent ?? 0))));

const paramRows = computed(() => {
  const s = hasLive.value ? status.value : null;
  const volt = Number(s?.probe_voltage);
  const noProbe = s?.probe_voltage != null && volt === 0;
  const toolNo = Number(s?.tool?.number ?? 0);
  const toolVal = !s ? "—" : toolNo === 8888 ? "激光 T8888" : toolNo === 9999 ? "探针 T9999" : toolNo > 0 ? `T${toolNo}` : "空刀";
  const spTemp = s?.spindle?.temp;
  const cabTemp = s?.spindle?.cabinet_temp;
  const tempVal = spTemp == null && cabTemp == null ? "—" : `${spTemp == null ? "—" : `${Number(spTemp).toFixed(0)}`} / ${cabTemp == null ? "—" : `${Number(cabTemp).toFixed(0)} ℃`}`;
  return [
    { key: "T", color: "var(--accent)", value: toolVal, note: "刀具", title: "当前刀号（T8888 激光 / T9999 探针）" },
    { key: "S", color: "var(--running)", value: s ? `${Math.round(Number(s.spindle?.current ?? 0))} rpm` : "—", note: `主轴倍率 ${s?.spindle?.override ?? 100}%`, title: "主轴实时转速与倍率" },
    { key: "F", color: "var(--pass)", value: s ? `${Math.round(Number(s.feed?.override ?? 100))}%` : "—", note: s ? `进给 F ${Math.round(Number(s.feed?.current ?? s.feed?.target ?? 0))}` : "进给倍率", title: "进给倍率与当前进给速度（mm/min）" },
    {
      key: "℃", color: "var(--primary-strong)", value: tempVal, note: "主轴 / 柜内", title: "主轴温度 / 电柜温度",
      temp: true,
    },
    { key: "L", color: "var(--warning)", value: s ? (s.laser?.mode ? (s.laser?.on ? "输出中" : "模式开") : "关") : "—", note: "激光", title: "激光状态" },
    {
      key: "P", color: "var(--primary)", value: !s || s.probe_voltage == null ? "—" : noProbe ? "无数据" : `${volt.toFixed(2)} V`, note: "探针电压", muted: noProbe,
      title: noProbe ? PROBE_ZERO_HINT : "无线探针电池电压（机器状态 W 字段）",
    },
  ].filter((row) => props.showTemperature || row.key !== "℃");
});
</script>

<template>
  <article class="card manual-status-card" :class="{ 'with-temp': showTemperature }">
    <div class="card-header">
      <div class="status-heading">
        <div><span class="eyebrow">STATUS</span><h2>机器状态</h2></div>
        <slot name="connection" />
      </div>
      <div class="status-tools">
        <span v-if="updatedAt" class="manual-updated">{{ updatedAt }}</span>
        <button type="button" class="text-button" :class="{ on: rawOpen }" @click="rawOpen = !rawOpen">{{ rawOpen ? "收起 JSON" : "原始状态 JSON" }}</button>
      </div>
    </div>
    <div class="manual-status">
      <p v-if="connected && statusError" class="status-error-line">{{ statusError }}</p>
      <div class="status-strip" :class="{ 'with-temp': showTemperature }">
        <div class="st-state" :class="stateClass" aria-live="polite">
          <span class="st-glyph">{{ stateGlyph }}</span>
          <div class="st-state-main">
            <div class="st-state-line">
              <b>{{ stateText }}</b>
              <span v-if="hasLive" class="st-prog">加工进度 {{ progress }}% · 第 {{ status?.progress?.line ?? 0 }} 行 · 预计剩余 {{ status?.progress?.remaining_s ?? 0 }} s</span>
              <span v-else class="st-prog">{{ connected ? "正在读取状态…" : "未连接设备 · 连接后实时显示运行状态与进度" }}</span>
            </div>
          </div>
          <span class="st-bar"><i :style="{ width: `${hasLive ? progress : 0}%` }" /></span>
        </div>
        <div v-for="row in paramRows" :key="row.key" class="st-cell" :title="row.title">
          <span class="st-key" :style="{ color: row.color, borderColor: row.color }">{{ row.key }}</span>
          <b class="mono" :class="{ muted: row.muted || !hasLive }">{{ row.value }}</b>
          <small>{{ row.note }}</small>
        </div>
      </div>
      <pre v-if="rawOpen" class="code-view">{{ JSON.stringify(status, null, 2) }}</pre>
    </div>
    <div v-if="$slots.footer" class="status-footer">
      <slot name="footer" />
    </div>
  </article>
</template>

<style scoped>
.manual-status-card { container-type: inline-size; margin-bottom: 16px; }
.manual-status-card .card-header { padding: 11px 18px; }
.status-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 14px; min-width: 0; }
.status-tools { display: flex; align-items: center; gap: 12px; }
.manual-updated { color: var(--text-3); font-size: 11.5px; }
.text-button.on { color: var(--text); }
.manual-status { padding: 14px 18px; }
.manual-status .code-view { max-height: 260px; margin-top: 12px; }
.status-error-line { margin: 0 0 10px; padding: 6px 10px; border-radius: 8px; background: var(--fail-soft); color: var(--fail); font-size: 12px; line-height: 1.4; }

/* 状态条：单格统一高度与内边距；超宽屏一整行，中宽屏「状态占2格 + 参数整格对齐」恰好两行，窄屏两列 */
.status-strip { display: grid; grid-template-columns: minmax(290px, 1.8fr) repeat(5, minmax(165px, 1fr)); gap: 10px; }
.status-strip.with-temp { grid-template-columns: minmax(290px, 1.8fr) repeat(6, minmax(165px, 1fr)); }
.st-state { position: relative; display: flex; align-items: center; gap: 11px; min-width: 0; min-height: 62px; padding: 10px 14px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2); overflow: hidden; }
.st-state.run { border-color: color-mix(in srgb, var(--running) 45%, transparent); background: var(--running-soft); }
.st-state.fail { border-color: color-mix(in srgb, var(--fail) 45%, transparent); background: var(--fail-soft); }
.st-glyph { flex: none; width: 32px; height: 32px; border-radius: 8px; border: 1px solid var(--border-strong); display: grid; place-items: center; font-size: 13px; color: var(--text-2); background: var(--surface); }
.st-state.run .st-glyph { color: var(--running); border-color: var(--running); }
.st-state.fail .st-glyph { color: var(--fail); border-color: var(--fail); }
.st-state-main { flex: 1; min-width: 0; }
.st-state-line { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 12px; }
.st-state b { font: 700 17px var(--mono); color: var(--text); white-space: nowrap; }
.st-state.run b { color: var(--running); }
.st-state.fail b { color: var(--fail); }
.st-prog { font-size: 11.5px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.st-bar { position: absolute; left: 0; right: 0; bottom: 0; height: 3px; background: var(--surface-3); }
.st-bar i { display: block; height: 100%; background: var(--grad-primary); transition: width .3s; }

.st-cell { display: grid; grid-template-columns: 32px minmax(0, 1fr); grid-template-areas: "key val" "key note"; column-gap: 10px; row-gap: 2px; align-items: center; min-width: 0; min-height: 62px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2); }
.st-key { grid-area: key; width: 32px; height: 32px; border-radius: 8px; border: 1px solid; display: grid; place-items: center; font: 700 12.5px var(--mono); background: var(--surface); }
.st-cell b { grid-area: val; min-width: 0; font-size: 15px; font-weight: 600; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.st-cell b.muted { color: var(--text-3); font-size: 13.5px; }
.st-cell small { grid-area: note; font-size: 11px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.status-footer { display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between; gap: 8px 14px; padding: 10px 18px; border-top: 1px solid var(--border); background: color-mix(in srgb, var(--surface-2) 45%, transparent); border-radius: 0 0 var(--radius-lg) var(--radius-lg); }

@container (max-width: 1380px) {
  .status-strip, .status-strip.with-temp { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .status-strip .st-state { grid-column: span 2; }
}
@container (max-width: 780px) {
  .status-strip, .status-strip.with-temp { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .status-strip .st-state { grid-column: 1 / -1; }
}
</style>
