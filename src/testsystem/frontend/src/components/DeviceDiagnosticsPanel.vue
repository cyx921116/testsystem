<script setup lang="ts">
/** 人工交互弹窗只展示流程已勾选的诊断参数名称与实时状态值。 */
import { computed } from "vue";
import { DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS, diagMonitorState } from "../lib/deviceDiagnostics";
import type { DiagnosticSnapshot, DiagControlDef, DiagMonitorDef, DiagInfoDef } from "../lib/deviceDiagnostics";

const props = defineProps<{
  diagnostics: DiagnosticSnapshot;
  params?: string[] | null;
}>();

interface DiagnosticValue {
  key: string;
  label: string;
  value: string;
  tone: "on" | "off" | "danger" | "unknown";
}

const configuredKeys = computed(() => new Set(
  (Array.isArray(props.params) ? props.params : []).filter((key): key is string => typeof key === "string" && key.length > 0),
));

function controlState(def: DiagControlDef): "on" | "off" | "unknown" {
  const value = def.state(props.diagnostics);
  if (value === undefined || value === null) return "unknown";
  return Boolean(value) ? "on" : "off";
}

function controlValue(def: DiagControlDef): DiagnosticValue {
  const state = controlState(def);
  const live = def.live?.(props.diagnostics);
  const stateText = state === "unknown" ? "—" : state === "on" ? "开" : "关";
  const liveText = live === undefined || live === null ? "" : ` · ${live}${def.unit || ""}`;
  return { key: `control:${def.key}`, label: def.label, value: `${stateText}${liveText}`, tone: state };
}

function monitorValue(def: DiagMonitorDef): DiagnosticValue {
  const state = diagMonitorState(def.value(props.diagnostics));
  const value = state === "unknown" ? "—" : state === "on"
    ? def.danger ? "已触发" : "触发"
    : def.danger ? "正常" : "未触发";
  return {
    key: `monitor:${def.key}`,
    label: def.label,
    value,
    tone: state === "on" && def.danger ? "danger" : state,
  };
}

function infoValue(def: DiagInfoDef): DiagnosticValue {
  const raw = def.value(props.diagnostics);
  const missing = raw === undefined || raw === null || raw === "";
  return {
    key: `info:${def.key}`,
    label: def.label,
    value: missing ? "—" : `${raw}${def.unit}`,
    tone: missing ? "unknown" : "on",
  };
}

const items = computed<DiagnosticValue[]>(() => [
  ...DIAG_CONTROLS.filter((item) => configuredKeys.value.has(`control:${item.key}`)).map(controlValue),
  ...DIAG_MONITORS.filter((item) => configuredKeys.value.has(`monitor:${item.key}`)).map(monitorValue),
  ...DIAG_INFOS.filter((item) => configuredKeys.value.has(`info:${item.key}`)).map(infoValue),
]);
</script>

<template>
  <section v-if="items.length" class="diag-values" aria-label="已勾选参数状态">
    <div v-for="item in items" :key="item.key" class="diag-value" :class="item.tone">
      <span class="diag-value-label">{{ item.label }}</span>
      <strong class="diag-value-number">{{ item.value }}</strong>
    </div>
  </section>
</template>

<style scoped>
.diag-values { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(230px, 100%), 1fr)); gap: 10px; margin-top: 14px; }
.diag-value {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-width: 0;
  min-height: 76px;
  padding: 12px 16px;
  border: 1px solid var(--primary);
  border-left-width: 4px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--primary) 13%, var(--input-bg));
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 16%, transparent), 0 0 20px color-mix(in srgb, var(--primary) 10%, transparent);
}
.diag-value-label { color: var(--primary-strong); font-size: 16px; font-weight: 700; overflow-wrap: anywhere; }
.diag-value-number {
  flex: none;
  color: var(--primary-strong);
  font: 750 28px/1.2 var(--font-mono);
  letter-spacing: .02em;
  white-space: nowrap;
  text-shadow: 0 0 14px color-mix(in srgb, var(--primary) 28%, transparent);
}
.diag-value.on { border-color: var(--pass); background: color-mix(in srgb, var(--pass) 12%, var(--input-bg)); box-shadow: 0 0 0 2px color-mix(in srgb, var(--pass) 15%, transparent); }
.diag-value.on .diag-value-label, .diag-value.on .diag-value-number { color: var(--pass); }
.diag-value.danger { border-color: var(--fail); background: var(--fail-soft); box-shadow: 0 0 0 2px color-mix(in srgb, var(--fail) 18%, transparent); }
.diag-value.danger .diag-value-label, .diag-value.danger .diag-value-number { color: var(--fail); }
.diag-value.unknown .diag-value-number { color: var(--text-3); text-shadow: none; }
@media (max-width: 480px) {
  .diag-value { min-height: 64px; padding: 10px 12px; }
  .diag-value-label { font-size: 14px; }
  .diag-value-number { font-size: 23px; }
}
</style>
