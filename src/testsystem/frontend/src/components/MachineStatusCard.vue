<script setup lang="ts">
/** 机器状态卡：运行状态 + 加工进度 + 刀具/主轴/进给/激光/探针参数行 + 原始 JSON。
 *  手动控制与设备诊断标签都在用；与手动控制共享同一连接与状态轮询（carveraConnection）。 */
import { computed, ref } from "vue";
import { connected, status, statusError, updatedAt } from "../stores/carveraConnection";

const rawOpen = ref(false);
const stateClass = computed(() => (status.value?.state === "Alarm" ? "fail" : status.value?.state === "Run" ? "run" : "idle"));
const stateGlyph = computed(() => (stateClass.value === "fail" ? "⚠" : stateClass.value === "run" ? "▶" : "◦"));
const progress = computed(() => Math.max(0, Math.min(100, Number(status.value?.progress?.percent ?? 0))));
const paramRows = computed(() => {
  const s = status.value;
  if (!s) return [];
  return [
    { key: "T", color: "var(--accent)", label: "刀具", value: `T${s.tool?.number ?? "—"}`, note: "当前刀号" },
    { key: "S", color: "var(--running)", label: "主轴", value: `${s.spindle?.current ?? 0} rpm`, note: `倍率 ${s.spindle?.override ?? 100}%` },
    { key: "F", color: "var(--pass)", label: "进给", value: `${s.feed?.override ?? 100}%`, note: "进给倍率" },
    { key: "L", color: "var(--warning)", label: "激光", value: s.laser?.mode ? (s.laser?.on ? "输出中" : "模式开") : "关", note: "激光状态" },
    { key: "P", color: "var(--primary)", label: "探针", value: `${s.probe_voltage ?? "—"} V`, note: "探针电压" },
  ];
});
</script>

<template>
  <article class="card manual-status-card">
    <div class="card-header">
      <div><span class="eyebrow">STATUS</span><h2>机器状态</h2></div>
      <span class="manual-updated">{{ updatedAt }}</span>
    </div>
    <div class="manual-status">
      <p v-if="!connected" class="empty-row manual-disconnected">设备未连接：请先在「手动控制」标签选择连接方式（串口 / USB / WiFi）并点击「连接」，连接后这里实时显示运行状态与参数。</p>
      <p v-else-if="statusError" class="empty-row">{{ statusError }}</p>
      <template v-else-if="status">
        <div class="dro-row state-row" :class="stateClass">
          <span class="dro-ax state-ax">{{ stateGlyph }}</span>
          <span class="dro-cell state-cell"><i>状态</i><b class="dro-val state-val">{{ status.state || "—" }}</b></span>
          <span class="dro-sub">加工进度 {{ progress }}% · 第 {{ status.progress?.line ?? 0 }} 行 · 预计剩余 {{ status.progress?.remaining_s ?? 0 }} s</span>
          <span class="dro-bar"><i :style="{ width: `${progress}%` }" /></span>
        </div>
        <div v-for="row in paramRows" :key="row.key" class="dro-row">
          <span class="dro-ax" :style="{ color: row.color, borderColor: row.color }">{{ row.key }}</span>
          <span class="dro-cell"><i>{{ row.label }}</i><b class="mono dro-val">{{ row.value }}</b></span>
          <span class="dro-sub">{{ row.note }}</span>
        </div>
        <details class="manual-raw" :open="rawOpen" @toggle="rawOpen = ($event.target as HTMLDetailsElement).open">
          <summary class="text-button">原始状态 JSON</summary>
          <pre class="code-view">{{ JSON.stringify(status, null, 2) }}</pre>
        </details>
      </template>
      <p v-else class="empty-row">尚未查询：点击“刷新状态”或执行任意指令后自动更新。</p>
    </div>
  </article>
</template>

<style scoped>
.manual-status-card { margin-bottom: 16px; }
.manual-updated { color: var(--text-3); font-size: 11.5px; }
.manual-status { padding: 14px 18px 0; }
.manual-disconnected { line-height: 1.7; }
.manual-raw { margin-top: 10px; }
.manual-raw .code-view { max-height: 240px; margin-top: 6px; }
</style>