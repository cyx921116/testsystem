<script setup lang="ts">
/** 机器状态卡（设备诊断标签）：运行状态 + 加工进度 + 刀具/主轴/进给/激光/探针并成**一行**紧凑状态条，
 *  不再一项一行占满半屏；原始 JSON 收在右上角按钮里。与手动控制共享同一连接与状态轮询（carveraConnection）。 */
import { computed, ref } from "vue";
import { connected, status, statusError, updatedAt } from "../stores/carveraConnection";
import { PROBE_ZERO_HINT } from "../lib/constants";

const rawOpen = ref(false);
const stateClass = computed(() => (status.value?.state === "Alarm" ? "fail" : status.value?.state === "Run" ? "run" : "idle"));
const stateGlyph = computed(() => (stateClass.value === "fail" ? "⚠" : stateClass.value === "run" ? "▶" : "◦"));
const progress = computed(() => Math.max(0, Math.min(100, Number(status.value?.progress?.percent ?? 0))));
const paramRows = computed(() => {
  const s = status.value;
  if (!s) return [];
  const volt = Number(s.probe_voltage);
  // 探针电压 0 = 机器上报 W:0.00（控制器没收到无线探针的电压上报），不是「测到 0 V」；原因与自查步骤见 PROBE_ZERO_HINT
  const noProbe = s.probe_voltage != null && volt === 0;
  return [
    { key: "T", color: "var(--accent)", value: `T${s.tool?.number ?? "—"}`, note: "刀具", title: "当前刀号" },
    { key: "S", color: "var(--running)", value: `${s.spindle?.current ?? 0} rpm`, note: `主轴 · 倍率 ${s.spindle?.override ?? 100}%`, title: "主轴实时转速与倍率" },
    { key: "F", color: "var(--pass)", value: `${s.feed?.override ?? 100}%`, note: "进给倍率", title: "进给倍率" },
    { key: "L", color: "var(--warning)", value: s.laser?.mode ? (s.laser?.on ? "输出中" : "模式开") : "关", note: "激光", title: "激光状态" },
    {
      key: "P", color: "var(--primary)", value: s.probe_voltage == null ? "—" : noProbe ? "无数据" : `${volt.toFixed(2)} V`, note: "探针电压", muted: noProbe,
      title: noProbe ? PROBE_ZERO_HINT : "无线探针电池电压（机器状态 W 字段）",
    },
  ];
});
</script>

<template>
  <article class="card manual-status-card">
    <div class="card-header">
      <div><span class="eyebrow">STATUS</span><h2>机器状态</h2></div>
      <div class="status-tools">
        <span class="manual-updated">{{ updatedAt }}</span>
        <button type="button" class="text-button" :class="{ on: rawOpen }" @click="rawOpen = !rawOpen">{{ rawOpen ? "收起 JSON" : "原始状态 JSON" }}</button>
      </div>
    </div>
    <div class="manual-status">
      <p v-if="!connected" class="empty-row manual-disconnected">设备未连接：请先在「手动控制」标签选择连接方式（串口 / USB / WiFi）并点击「连接」，连接后这里实时显示运行状态与参数。</p>
      <p v-else-if="statusError" class="empty-row">{{ statusError }}</p>
      <!-- 一行：状态 + 进度（占两格宽）｜T｜S｜F｜L｜P -->
      <div v-else-if="status" class="status-strip">
        <div class="st-state" :class="stateClass">
          <span class="st-glyph">{{ stateGlyph }}</span>
          <b>{{ status.state || "—" }}</b>
          <span class="st-prog">加工进度 {{ progress }}% · 第 {{ status.progress?.line ?? 0 }} 行 · 预计剩余 {{ status.progress?.remaining_s ?? 0 }} s</span>
          <span class="st-bar"><i :style="{ width: `${progress}%` }" /></span>
        </div>
        <div v-for="row in paramRows" :key="row.key" class="st-cell" :title="row.title">
          <span class="st-key" :style="{ color: row.color, borderColor: row.color }">{{ row.key }}</span>
          <b class="mono" :class="{ muted: row.muted }">{{ row.value }}</b>
          <small>{{ row.note }}</small>
        </div>
      </div>
      <p v-else class="empty-row">尚未查询：点击“刷新状态”或执行任意指令后自动更新。</p>
      <pre v-if="rawOpen" class="code-view">{{ JSON.stringify(status, null, 2) }}</pre>
    </div>
  </article>
</template>

<style scoped>
.manual-status-card { margin-bottom: 16px; }
.manual-status-card .card-header { padding-top: 10px; padding-bottom: 10px; }
.status-tools { display: flex; align-items: center; gap: 10px; }
.manual-updated { color: var(--text-3); font-size: 11.5px; }
.text-button.on { color: var(--text); }
.manual-status { padding: 10px 18px 12px; }
.manual-disconnected { line-height: 1.7; }
.manual-status .code-view { max-height: 260px; margin-top: 10px; }

/* 一行状态条：状态格占两份宽，参数格各一份；窄屏自动换行 */
.status-strip { display: flex; flex-wrap: wrap; gap: 8px; align-items: stretch; }
.st-state { flex: 1.5 1 300px; min-width: 260px; position: relative; display: flex; align-items: center; gap: 10px; padding: 8px 14px 11px 10px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2); overflow: hidden; }
.st-state.run { border-color: color-mix(in srgb, var(--running) 45%, transparent); background: var(--running-soft); }
.st-state.fail { border-color: color-mix(in srgb, var(--fail) 45%, transparent); background: var(--fail-soft); }
.st-glyph { flex: none; width: 28px; height: 28px; border-radius: 7px; border: 1px solid var(--border-strong); display: grid; place-items: center; font-size: 12px; color: var(--text-2); }
.st-state.run .st-glyph { color: var(--running); border-color: var(--running); }
.st-state.fail .st-glyph { color: var(--fail); border-color: var(--fail); }
.st-state b { font: 700 16px var(--mono); color: var(--text); white-space: nowrap; }
.st-state.run b { color: var(--running); }
.st-state.fail b { color: var(--fail); }
.st-prog { min-width: 0; font-size: 12px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.st-bar { position: absolute; left: 0; right: 0; bottom: 0; height: 3px; background: var(--surface-3); }
.st-bar i { display: block; height: 100%; background: var(--grad-primary); transition: width .3s; }
.st-cell { flex: 1 1 150px; min-width: 132px; display: grid; grid-template-columns: auto minmax(0, 1fr); grid-template-areas: "key val" "key note"; column-gap: 9px; row-gap: 1px; align-items: center; padding: 6px 12px 6px 8px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2); }
.st-key { grid-area: key; width: 28px; height: 28px; border-radius: 7px; border: 1px solid; display: grid; place-items: center; font: 700 12px var(--mono); }
.st-cell b { grid-area: val; min-width: 0; font-size: 14.5px; font-weight: 600; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.st-cell b.muted { color: var(--text-3); font-size: 13px; }
.st-cell small { grid-area: note; font-size: 10.5px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
@media (max-width: 1100px) {
  .st-state { flex-basis: 100%; }
}
</style>
