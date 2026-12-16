<script setup lang="ts">
/**
 * 人工交互弹窗里的「设备诊断状态」面板：把「设备操控 → 设备诊断」页的所有变量当前状态
 * 集中展示在弹窗里，由操作员对照判断后决定确认 / 输入 / 重测 / 终止。
 *
 * 数据来自后端随交互描述下发的 diagnostics 快照（弹窗等待期间每秒刷新一次）：
 * 基本控制 8 项（开关 + 滑条实时值）、状态监测 8 项（限位 / 探针 / 急停 / 上盖）、
 * 设备信息 3 项（温度 / 信号强度）。变量定义与设备诊断页共用 lib/deviceDiagnostics.ts。
 */
import { computed, ref, watch } from "vue";
import {
  DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS, diagMonitorState,
} from "../lib/deviceDiagnostics";
import type { DiagnosticSnapshot, DiagControlDef, DiagMonitorDef, DiagInfoDef } from "../lib/deviceDiagnostics";

const props = defineProps<{
  diagnostics: DiagnosticSnapshot;
  /** 测试项编辑时选中的诊断参数 key（control:xxx / monitor:xxx / info:xxx）；空 = 显示全部 */
  params?: string[] | null;
}>();

/** 当前选中的诊断参数（按“分组:key”记，快照每秒刷新时选中项保持不变）。 */
const selectedKey = ref("");

function isSelected(group: "control" | "monitor" | "info", key: string): boolean {
  return selectedKey.value === `${group}:${key}`;
}

function select(group: "control" | "monitor" | "info", key: string): void {
  selectedKey.value = `${group}:${key}`;
}

/** 测试项里配置的诊断参数集合（无效/已删除的 key 自动忽略）。 */
const configuredKeys = computed(() => new Set(
  (Array.isArray(props.params) ? props.params : []).filter((key): key is string => typeof key === "string" && key.length > 0),
));

const matchedCount = computed(() => (
  DIAG_CONTROLS.filter((item) => configuredKeys.value.has(`control:${item.key}`)).length
  + DIAG_MONITORS.filter((item) => configuredKeys.value.has(`monitor:${item.key}`)).length
  + DIAG_INFOS.filter((item) => configuredKeys.value.has(`info:${item.key}`)).length
));

/** 没有配置任何参数（或配置的 key 全都不认识）时显示全部诊断参数，保持老流程行为。 */
const showAll = computed(() => configuredKeys.value.size === 0 || matchedCount.value === 0);
const isConfiguredMode = computed(() => !showAll.value);

const allParamKeys = [
  ...DIAG_CONTROLS.map((item) => `control:${item.key}`),
  ...DIAG_MONITORS.map((item) => `monitor:${item.key}`),
  ...DIAG_INFOS.map((item) => `info:${item.key}`),
];
/** 测试项勾选了「整个设备诊断状态」（全部参数）时，完整且醒目地显示整个面板。 */
const wholeConfigured = computed(() => (
  isConfiguredMode.value && allParamKeys.every((key) => configuredKeys.value.has(key))
));

function isConfigured(group: "control" | "monitor" | "info", key: string): boolean {
  return isConfiguredMode.value && configuredKeys.value.has(`${group}:${key}`);
}

function isHighlighted(group: "control" | "monitor" | "info", key: string): boolean {
  return isConfigured(group, key) || isSelected(group, key);
}

const controls = computed(() => (
  showAll.value ? DIAG_CONTROLS : DIAG_CONTROLS.filter((item) => configuredKeys.value.has(`control:${item.key}`))
));
const monitors = computed(() => (
  showAll.value ? DIAG_MONITORS : DIAG_MONITORS.filter((item) => configuredKeys.value.has(`monitor:${item.key}`))
));
const infos = computed(() => (
  showAll.value ? DIAG_INFOS : DIAG_INFOS.filter((item) => configuredKeys.value.has(`info:${item.key}`))
));
const visibleKeys = computed(() => [
  ...controls.value.map((item) => `control:${item.key}`),
  ...monitors.value.map((item) => `monitor:${item.key}`),
  ...infos.value.map((item) => `info:${item.key}`),
]);

// 测试项编辑里已选参数：默认高亮并显示第一个的提示，操作员点其他参数可切换提示
watch(configuredKeys, () => {
  if (isConfiguredMode.value && !visibleKeys.value.includes(selectedKey.value) && visibleKeys.value.length) {
    selectedKey.value = visibleKeys.value[0];
  }
}, { immediate: true });

const hasData = computed(() => props.diagnostics.status != null || props.diagnostics.diag != null);

const updatedText = computed(() => {
  const raw = props.diagnostics.updated_at;
  if (!raw) return "";
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? raw : date.toLocaleTimeString("zh-CN", { hour12: false });
});

function controlState(c: DiagControlDef): "on" | "off" | "unknown" {
  const value = c.state(props.diagnostics);
  if (value === undefined || value === null) return "unknown";
  return Boolean(value) ? "on" : "off";
}

function controlText(c: DiagControlDef): string {
  const state = controlState(c);
  if (state === "unknown") return "—";
  return state === "on" ? "开" : "关";
}

function controlLive(c: DiagControlDef): string {
  const value = c.live?.(props.diagnostics);
  return value === undefined || value === null ? "" : `${value}${c.unit || ""}`;
}

function monitorState(m: DiagMonitorDef): "on" | "off" | "unknown" {
  return diagMonitorState(m.value(props.diagnostics));
}

function monitorText(m: DiagMonitorDef): string {
  const state = monitorState(m);
  if (state === "unknown") return "—";
  if (state === "on") return m.danger ? "已触发" : "触发";
  return m.danger ? "正常" : "未触发";
}

function infoText(info: DiagInfoDef): string {
  const value = info.value(props.diagnostics);
  return value === undefined || value === null || value === "" ? "—" : `${value}${info.unit}`;
}

/** 选中参数的完整提示信息：名称、所属分组、当前值与提示（对应规约字段/指令）。 */
const selected = computed<{ groupLabel: string; label: string; value: string; hint: string } | null>(() => {
  const [group, key] = selectedKey.value.split(":");
  if (!group || !key) return null;
  if (group === "control") {
    const def = DIAG_CONTROLS.find((item) => item.key === key);
    if (!def) return null;
    const live = controlLive(def);
    return { groupLabel: "基本控制", label: def.label, value: `${controlText(def)}${live ? ` · ${live}` : ""}`, hint: def.hint };
  }
  if (group === "monitor") {
    const def = DIAG_MONITORS.find((item) => item.key === key);
    if (!def) return null;
    return { groupLabel: "状态监测", label: def.label, value: monitorText(def), hint: def.hint };
  }
  if (group === "info") {
    const def = DIAG_INFOS.find((item) => item.key === key);
    if (!def) return null;
    return { groupLabel: "设备信息", label: def.label, value: infoText(def), hint: def.hint };
  }
  return null;
});
</script>

<template>
  <section
    class="diag-status"
    :class="{ configured: isConfiguredMode, whole: wholeConfigured }"
    aria-label="设备诊断状态"
  >
    <div class="diag-status-head">
      <div class="diag-status-head-left">
        <strong>设备诊断状态</strong>
        <span v-if="isConfiguredMode" class="diag-status-focus-tag">
          {{ wholeConfigured ? "重点 · 整个诊断状态" : `重点参数 · ${matchedCount} 项` }}
        </span>
      </div>
      <span v-if="updatedText" class="diag-status-time">更新于 {{ updatedText }}</span>
    </div>
    <p v-if="diagnostics.error" class="diag-status-error">{{ diagnostics.error }}</p>
    <!-- 选中参数后的明确提示条：显示已选参数名称、当前值与提示（对应规约字段/指令） -->
    <div class="diag-status-prompt" :class="{ active: selected || wholeConfigured, whole: wholeConfigured }" role="status" aria-live="polite">
      <template v-if="wholeConfigured">
        <div class="diag-status-prompt-head">
          <span class="diag-status-prompt-tag">重点查看</span>
          <strong class="diag-status-prompt-label">整个设备诊断状态</strong>
          <span class="diag-status-prompt-group">基本控制 / 状态监测 / 设备信息</span>
          <span class="diag-status-prompt-value">全部 {{ matchedCount }} 项</span>
        </div>
        <p class="diag-status-prompt-hint"><b>说明</b>流程已勾选整个设备诊断状态，下方完整、醒目显示全部诊断参数；点击任意参数可切换查看其提示。</p>
      </template>
      <template v-else-if="selected">
        <div class="diag-status-prompt-head">
          <span class="diag-status-prompt-tag">{{ isConfiguredMode ? "重点参数" : "已选参数" }}</span>
          <strong class="diag-status-prompt-label">{{ selected.label }}</strong>
          <span class="diag-status-prompt-group">{{ selected.groupLabel }}</span>
          <span class="diag-status-prompt-value">{{ selected.value }}</span>
        </div>
        <p class="diag-status-prompt-hint"><b>提示</b>{{ selected.hint }}</p>
      </template>
      <p v-else class="diag-status-prompt-empty">点击下方任意参数可选中，高亮查看当前值与提示</p>
    </div>
    <template v-if="hasData">
      <div v-if="controls.length" class="diag-status-group">
        <span class="diag-status-title">基本控制</span>
        <div class="diag-status-grid">
          <button
            v-for="c in controls"
            :key="c.key"
            type="button"
            class="diag-status-item"
            :class="{ selected: isHighlighted('control', c.key) }"
            :aria-pressed="isHighlighted('control', c.key)"
            :title="c.hint"
            @click="select('control', c.key)"
          >
            <span class="diag-status-label">{{ c.label }}</span>
            <span class="diag-status-value">
              <small class="diag-status-state" :class="{ on: controlState(c) === 'on' }">
                <i class="diag-status-dot" />{{ controlText(c) }}
              </small>
              <strong v-if="controlLive(c)" class="diag-status-live">{{ controlLive(c) }}</strong>
            </span>
            <span v-if="isConfigured('control', c.key)" class="diag-status-hint">{{ c.hint }}</span>
          </button>
        </div>
      </div>
      <div v-if="monitors.length" class="diag-status-group">
        <span class="diag-status-title">状态监测</span>
        <div class="diag-status-grid">
          <button
            v-for="m in monitors"
            :key="m.key"
            type="button"
            class="diag-status-item"
            :class="{ selected: isHighlighted('monitor', m.key) }"
            :aria-pressed="isHighlighted('monitor', m.key)"
            :title="m.hint"
            @click="select('monitor', m.key)"
          >
            <span class="diag-status-label">{{ m.label }}</span>
            <small
              class="diag-status-state"
              :class="{ on: monitorState(m) === 'on', danger: m.danger && monitorState(m) === 'on' }"
            >
              <i class="diag-status-dot" />{{ monitorText(m) }}
            </small>
            <span v-if="isConfigured('monitor', m.key)" class="diag-status-hint">{{ m.hint }}</span>
          </button>
        </div>
      </div>
      <div v-if="infos.length" class="diag-status-group">
        <span class="diag-status-title">设备信息</span>
        <div class="diag-status-grid">
          <button
            v-for="info in infos"
            :key="info.key"
            type="button"
            class="diag-status-item"
            :class="{ selected: isHighlighted('info', info.key) }"
            :aria-pressed="isHighlighted('info', info.key)"
            :title="info.hint"
            @click="select('info', info.key)"
          >
            <span class="diag-status-label">{{ info.label }}</span>
            <strong class="diag-status-live">{{ infoText(info) }}</strong>
            <span v-if="isConfigured('info', info.key)" class="diag-status-hint">{{ info.hint }}</span>
          </button>
        </div>
      </div>
    </template>
    <p v-else-if="!diagnostics.error" class="diag-status-empty">正在读取设备诊断状态…</p>
  </section>
</template>

<style scoped>
.diag-status { margin-top: 14px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); }
.diag-status.configured {
  border-color: color-mix(in srgb, var(--primary) 55%, var(--border));
  background: color-mix(in srgb, var(--primary) 4%, var(--input-bg));
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--primary) 18%, transparent);
}
.diag-status-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.diag-status-head-left { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 7px; min-width: 0; }
.diag-status-head strong { color: var(--text-2); font-size: 12.5px; }
.diag-status.configured .diag-status-head strong { color: var(--primary-strong); }
.diag-status-focus-tag {
  padding: 1px 7px; border-radius: 999px;
  background: var(--primary); color: var(--on-primary);
  font-size: 10px; font-weight: 700; white-space: nowrap;
}
.diag-status-time { color: var(--text-3); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.diag-status-error { margin: 0 0 8px; color: var(--warning); font-size: 11.5px; line-height: 1.5; word-break: break-word; }
.diag-status-empty { margin: 0; color: var(--text-3); font-size: 11.5px; }

/* 选中参数提示条：未选中时给出操作提示；选中后高亮显示名称、当前值与提示 */
.diag-status-prompt {
  margin-bottom: 9px; padding: 7px 9px;
  border: 1px dashed var(--border-strong); border-radius: 6px;
  background: rgba(255, 255, 255, .025);
}
.diag-status-prompt.active { border-style: solid; border-color: var(--primary); background: var(--primary-soft); }
.diag-status-prompt.active:not(.whole) {
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 22%, transparent);
}
.diag-status-prompt.active .diag-status-prompt-value { font-size: 13px; font-weight: 700; }
.diag-status-prompt.whole { border-width: 1.5px; }
.diag-status-prompt.whole .diag-status-prompt-value { margin-left: auto; }
.diag-status-prompt-empty { margin: 0; color: var(--text-3); font-size: 11px; line-height: 1.5; }
.diag-status-prompt-head { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; }
.diag-status-prompt-tag {
  flex: none; padding: 1px 6px; border-radius: 4px;
  background: var(--primary); color: var(--on-primary);
  font-size: 10px; font-weight: 700;
}
.diag-status-prompt-label { color: var(--primary-strong); font-size: 12.5px; }
.diag-status-prompt-group { color: var(--text-3); font-size: 10.5px; }
.diag-status-prompt-value { margin-left: auto; color: var(--text); font-family: var(--font-mono); font-size: 11.5px; font-weight: 600; }
.diag-status-prompt-hint { margin: 5px 0 0; color: var(--text); font-size: 11.5px; line-height: 1.55; overflow-wrap: anywhere; }
.diag-status-prompt-hint b { margin-right: 6px; padding: 1px 5px; border-radius: 4px; background: var(--surface-3); color: var(--text-2); font-size: 10px; font-weight: 700; }

.diag-status-group + .diag-status-group { margin-top: 9px; padding-top: 8px; border-top: 1px dashed var(--border); }
.diag-status-title { display: block; margin-bottom: 5px; color: var(--text-3); font-size: 10.5px; letter-spacing: .04em; }
.diag-status-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(150px, 100%), 1fr)); gap: 5px 8px; }
.diag-status-item {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 4px 6px;
  min-width: 0; width: 100%;
  padding: 4px 6px; border: 1px solid transparent; border-radius: 5px;
  background: rgba(255, 255, 255, .025); color: inherit; font: inherit;
  font-size: 11.5px; text-align: left; cursor: pointer;
  transition: border-color .12s, background .12s, box-shadow .12s;
}
.diag-status-item:hover { border-color: var(--border-strong); background: rgba(255, 255, 255, .055); }
.diag-status-item.selected {
  border-color: var(--primary);
  background: var(--primary-soft);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 22%, transparent);
}
.diag-status-item.selected .diag-status-label { color: var(--primary-strong); font-weight: 700; }
/* 流程里勾选的参数（或整个诊断状态）：比普通选中更醒目，执行弹窗里一眼看到重点 */
.diag-status.configured .diag-status-item.selected {
  border-color: var(--primary);
  border-left: 3px solid var(--primary);
  background: color-mix(in srgb, var(--primary) 17%, transparent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 26%, transparent);
}
.diag-status.configured .diag-status-item.selected .diag-status-label { font-size: 12.5px; }
.diag-status.configured .diag-status-item.selected .diag-status-live,
.diag-status.configured .diag-status-item.selected .diag-status-state { font-size: 12px; }
.diag-status.configured .diag-status-item.selected .diag-status-hint {
  padding-top: 3px; border-top: 1px dashed color-mix(in srgb, var(--primary) 32%, transparent);
  color: var(--text);
}
.diag-status.configured .diag-status-item:not(.selected) { opacity: .72; }
.diag-status-label { color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.diag-status-value { display: inline-flex; align-items: center; gap: 5px; flex: none; }
.diag-status-state { display: inline-flex; align-items: center; gap: 4px; color: var(--text-3); font-size: 11px; white-space: nowrap; }
.diag-status-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--border-strong); }
.diag-status-state.on { color: var(--primary-strong); }
.diag-status-state.on .diag-status-dot { background: var(--primary); }
.diag-status-state.on.danger { color: var(--fail); }
.diag-status-state.on.danger .diag-status-dot { background: var(--fail); }
.diag-status-live { color: var(--text); font-family: var(--font-mono); font-size: 11px; font-weight: 600; white-space: nowrap; }
.diag-status-hint { flex: 1 1 100%; color: var(--text-2); font-size: 10.5px; font-weight: 400; line-height: 1.45; overflow-wrap: anywhere; }
</style>
