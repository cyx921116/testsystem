<script setup lang="ts">
/**
 * 测试项编辑里的「设备诊断参数」选择：勾选该测试项的人工弹窗要显示的诊断变量。
 * 变量目录与「设备操控 → 设备诊断」页、人工弹窗共用 lib/deviceDiagnostics.ts，
 * 新增/改名诊断变量只需改那一份。不选 = 弹窗显示全部诊断参数（兼容老流程）。
 */
import { computed } from "vue";
import { DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS } from "../lib/deviceDiagnostics";

const props = defineProps<{ value?: string[] }>();
const emit = defineEmits<{ change: [value: string[]] }>();

const groups = [
  {
    key: "control",
    label: "基本控制",
    items: DIAG_CONTROLS.map((item) => ({ key: `control:${item.key}`, label: item.label, hint: item.hint })),
  },
  {
    key: "monitor",
    label: "状态监测",
    items: DIAG_MONITORS.map((item) => ({ key: `monitor:${item.key}`, label: item.label, hint: item.hint })),
  },
  {
    key: "info",
    label: "设备信息",
    items: DIAG_INFOS.map((item) => ({ key: `info:${item.key}`, label: item.label, hint: item.hint })),
  },
];

const knownKeys = new Set(groups.flatMap((group) => group.items.map((item) => item.key)));
const chosen = computed(() => new Set((props.value || []).filter((key) => knownKeys.has(key))));
const chosenCount = computed(() => chosen.value.size);

function toggle(key: string) {
  const next = new Set(chosen.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  emit("change", [...next]);
}

function selectAll() {
  emit("change", [...knownKeys]);
}

function clear() {
  emit("change", []);
}
</script>

<template>
  <details class="diag-param-picker">
    <summary>
      <span class="diag-param-title">设备诊断参数（人工弹窗显示）</span>
      <span class="diag-param-count">{{ chosenCount ? `已选 ${chosenCount} 项` : "未选 · 显示全部" }}</span>
    </summary>
    <div class="diag-param-body">
      <div class="diag-param-actions">
        <span class="diag-param-note">仅 Carvera 通讯项生效；勾选的参数会在人工弹窗里高亮并显示提示。不选 = 显示全部诊断参数。</span>
        <span class="diag-param-spacer" />
        <button type="button" class="text-button" @click.prevent="selectAll">全选</button>
        <button type="button" class="text-button" :disabled="!chosenCount" @click.prevent="clear">清空</button>
      </div>
      <div v-for="group in groups" :key="group.key" class="diag-param-group">
        <span class="diag-param-group-label">{{ group.label }}</span>
        <div class="diag-param-grid">
          <label
            v-for="item in group.items"
            :key="item.key"
            class="diag-param-option"
            :class="{ selected: chosen.has(item.key) }"
            :title="`${item.label}：${item.hint}`"
          >
            <input type="checkbox" :checked="chosen.has(item.key)" @change="toggle(item.key)">
            <span>{{ item.label }}</span>
          </label>
        </div>
      </div>
    </div>
  </details>
</template>

<style scoped>
.diag-param-picker {
  margin: 0 0 8px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface-2);
  font-size: 12px;
}
.diag-param-picker > summary {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 9px;
  cursor: pointer;
  list-style: none;
  user-select: none;
}
.diag-param-picker > summary::-webkit-details-marker { display: none; }
.diag-param-picker > summary::before { content: "▸"; flex: none; color: var(--text-3); font-size: 10px; }
.diag-param-picker[open] > summary::before { content: "▾"; }
.diag-param-title { color: var(--text-2); font-size: 11.5px; font-weight: 600; }
.diag-param-count {
  padding: 1px 7px; border-radius: 999px;
  background: var(--surface-3); color: var(--text-3);
  font-size: 10.5px; white-space: nowrap;
}
.diag-param-body { display: grid; gap: 7px; padding: 0 9px 9px; border-top: 1px solid var(--border); }
.diag-param-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; padding-top: 7px; }
.diag-param-note { color: var(--text-3); font-size: 10.5px; line-height: 1.5; }
.diag-param-spacer { flex: 1; }
.diag-param-actions .text-button { font-size: 11.5px; padding: 1px 4px; }
.diag-param-actions .text-button:disabled { color: var(--text-4); cursor: not-allowed; }
.diag-param-group { display: grid; gap: 4px; }
.diag-param-group-label { color: var(--text-3); font-size: 10.5px; font-weight: 600; letter-spacing: .04em; }
.diag-param-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 4px 6px; }
.diag-param-option {
  display: flex; align-items: center; gap: 5px; min-width: 0;
  padding: 3px 6px; border: 1px solid var(--border); border-radius: 5px;
  background: var(--surface); color: var(--text-2); font-size: 11px;
  cursor: pointer; transition: border-color .12s, background .12s, color .12s;
}
.diag-param-option:hover { border-color: var(--border-strong); color: var(--text); }
.diag-param-option.selected { border-color: var(--primary); background: var(--primary-soft); color: var(--primary-strong); font-weight: 600; }
.diag-param-option input { flex: none; width: 13px; height: 13px; margin: 0; accent-color: var(--primary); }
.diag-param-option span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
