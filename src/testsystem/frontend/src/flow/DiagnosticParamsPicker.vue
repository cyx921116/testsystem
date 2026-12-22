<script setup lang="ts">
/**
 * 测试项编辑里的「设备诊断参数」选择：勾选该测试项的人工弹窗要显示的诊断变量。
 * 支持勾选「整个设备诊断状态」、勾选某个分组整体（基本控制 / 状态监测 / 设备信息），
 * 或只勾选单个参数；执行时人工弹窗只显示所选部分并醒目高亮。
 * 变量目录与「设备操控 → 设备诊断」页、人工弹窗共用 lib/deviceDiagnostics.ts，
 * 新增/改名诊断变量只需改那一份。不勾选 = 弹窗不显示设备诊断区（也不查询设备）。
 */
import { computed, ref, watchEffect } from "vue";
import { DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS } from "../lib/deviceDiagnostics";

const props = defineProps<{ value?: string[] }>();
const emit = defineEmits<{ change: [value: string[]] }>();

interface PickerItem { key: string; label: string; hint: string }
interface PickerGroup { key: string; label: string; items: PickerItem[] }

const groups: PickerGroup[] = [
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

const allKeys = groups.flatMap((group) => group.items.map((item) => item.key));
const knownKeys = new Set(allKeys);
const labelByKey = new Map(groups.flatMap((group) => group.items.map((item) => [item.key, item.label] as const)));
const chosen = computed(() => new Set((props.value || []).filter((key) => knownKeys.has(key))));
const chosenCount = computed(() => chosen.value.size);
const allSelected = computed(() => allKeys.length > 0 && allKeys.every((key) => chosen.value.has(key)));
const partialSelected = computed(() => chosenCount.value > 0 && !allSelected.value);
const chosenSummary = computed(() => {
  if (allSelected.value) return `整个诊断状态（${allKeys.length} 项）`;
  if (!chosenCount.value) return "";
  const labels = allKeys.filter((key) => chosen.value.has(key)).map((key) => labelByKey.get(key) || key);
  return labels.length <= 3 ? labels.join("、") : `${labels.slice(0, 3).join("、")} 等 ${labels.length} 项`;
});

const wholeEl = ref<HTMLInputElement | null>(null);
const groupEls = ref<Record<string, HTMLInputElement | null>>({});

function setGroupEl(key: string, el: unknown) {
  groupEls.value[key] = el instanceof HTMLInputElement ? el : null;
}

function groupKeys(group: PickerGroup): string[] {
  return group.items.map((item) => item.key);
}

function groupCount(group: PickerGroup): number {
  return groupKeys(group).filter((key) => chosen.value.has(key)).length;
}

function groupChecked(group: PickerGroup): boolean {
  const keys = groupKeys(group);
  return keys.length > 0 && keys.every((key) => chosen.value.has(key));
}

function groupPartial(group: PickerGroup): boolean {
  const count = groupCount(group);
  return count > 0 && count < group.items.length;
}

watchEffect(() => {
  if (wholeEl.value) wholeEl.value.indeterminate = partialSelected.value;
  for (const group of groups) {
    const el = groupEls.value[group.key];
    if (el) el.indeterminate = groupPartial(group);
  }
});

/** 按目录顺序输出选中的 key，避免勾选顺序不同导致保存的数组顺序飘忽。 */
function emitChosen(next: Set<string>) {
  emit("change", allKeys.filter((key) => next.has(key)));
}

function toggle(key: string) {
  const next = new Set(chosen.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  emitChosen(next);
}

/** 整个诊断状态：已全选则清空；未全选（含半选）则勾选全部参数。 */
function toggleWhole() {
  emitChosen(allSelected.value ? new Set() : new Set(allKeys));
}

/** 整个分组：已全选则清空该组；否则勾选该组全部参数（不动其它分组）。 */
function toggleGroup(group: PickerGroup) {
  const keys = groupKeys(group);
  const next = new Set(chosen.value);
  if (keys.every((key) => next.has(key))) keys.forEach((key) => next.delete(key));
  else keys.forEach((key) => next.add(key));
  emitChosen(next);
}

function clear() {
  emit("change", []);
}
</script>

<template>
  <!-- 默认展开：勾选整个 / 分组 / 单个参数一眼可见，不再藏在折叠面板里 -->
  <details class="diag-param-picker" :class="{ active: chosenCount > 0 }" open>
    <summary>
      <span class="diag-param-title">人工弹窗显示哪些设备诊断参数</span>
      <span class="diag-param-count" :class="{ on: chosenCount > 0 }">
        {{ allSelected ? "已选整个诊断状态" : chosenCount ? `已选 ${chosenCount} 项` : "未选 · 弹窗不显示诊断" }}
      </span>
    </summary>
    <div class="diag-param-body">
      <div class="diag-param-actions">
        <span class="diag-param-note">
          仅 Carvera 通讯项生效。勾选后测试执行时，人工弹窗<b>只显示</b>所勾选的内容并醒目高亮；<b>不勾选则弹窗不显示设备诊断区</b>（也不查询设备诊断）。
        </span>
        <span class="diag-param-spacer" />
        <button type="button" class="text-button" :disabled="!chosenCount" @click.prevent="clear">清空勾选</button>
      </div>
      <label class="diag-param-whole" :class="{ selected: allSelected, partial: partialSelected }">
        <input
          ref="wholeEl"
          type="checkbox"
          :checked="allSelected"
          @change="toggleWhole"
        >
        <span class="diag-param-whole-text">
          <strong>整个设备诊断状态</strong>
          <small>勾选整个：弹窗完整、醒目显示全部 {{ allKeys.length }} 项（基本控制 / 状态监测 / 设备信息）</small>
        </span>
        <span class="diag-param-level">整个</span>
      </label>
      <div v-for="group in groups" :key="group.key" class="diag-param-group">
        <label
          class="diag-param-group-all"
          :class="{ selected: groupChecked(group), partial: groupPartial(group) }"
          :title="`勾选整个「${group.label}」分组（${group.items.length} 项）`"
        >
          <input
            :ref="(el) => setGroupEl(group.key, el)"
            type="checkbox"
            :checked="groupChecked(group)"
            @change="toggleGroup(group)"
          >
          <span class="diag-param-group-label">整个「{{ group.label }}」分组</span>
          <small class="diag-param-group-count">
            {{ groupChecked(group) ? `已选整个分组 · ${group.items.length} 项` : `${groupCount(group)}/${group.items.length}` }}
          </small>
        </label>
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
      <p v-if="chosenSummary" class="diag-param-selected-line">
        <b>当前已勾选</b>{{ chosenSummary }}
      </p>
    </div>
  </details>
</template>

<style scoped>
.diag-param-picker {
  margin: 0 0 8px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface-2);
  font-size: 12px;
}
.diag-param-picker.active {
  border-color: var(--primary);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 18%, transparent);
}
.diag-param-picker > summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 11px;
  cursor: pointer;
  list-style: none;
  user-select: none;
}
.diag-param-picker > summary::-webkit-details-marker { display: none; }
.diag-param-picker > summary::before {
  content: "▾";
  flex: none;
  color: var(--primary-strong);
  font-size: 11px;
}
.diag-param-picker:not([open]) > summary::before { content: "▸"; }
.diag-param-title { flex: 1; color: var(--text); font-size: 12.5px; font-weight: 700; }
.diag-param-count {
  padding: 2px 9px; border-radius: 999px;
  background: var(--surface-3); color: var(--text-2);
  font-size: 11px; white-space: nowrap;
}
.diag-param-count.on { background: var(--primary); color: var(--on-primary); font-weight: 700; }
.diag-param-body { display: grid; gap: 9px; padding: 0 11px 11px; border-top: 1px solid var(--border); }
.diag-param-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; padding-top: 8px; }
.diag-param-note { color: var(--text-2); font-size: 11px; line-height: 1.55; }
.diag-param-note b { color: var(--primary-strong); }
.diag-param-spacer { flex: 1; }
.diag-param-actions .text-button { font-size: 12px; padding: 1px 5px; }
.diag-param-actions .text-button:disabled { color: var(--text-4); cursor: not-allowed; }
.diag-param-whole {
  display: flex; align-items: center; gap: 9px;
  padding: 9px 10px; border: 1.5px solid var(--border-strong); border-radius: 7px;
  background: var(--surface); cursor: pointer;
  transition: border-color .12s, background .12s, box-shadow .12s;
}
.diag-param-whole:hover { border-color: var(--primary); }
.diag-param-whole.selected {
  border-color: var(--primary);
  background: var(--primary-soft);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 20%, transparent);
}
.diag-param-whole.partial { border-color: var(--primary); border-style: dashed; }
.diag-param-whole input { flex: none; width: 18px; height: 18px; margin: 0; accent-color: var(--primary); cursor: pointer; }
.diag-param-whole-text { display: grid; gap: 2px; min-width: 0; flex: 1; }
.diag-param-whole-text strong { color: var(--text); font-size: 13px; }
.diag-param-whole.selected .diag-param-whole-text strong { color: var(--primary-strong); }
.diag-param-whole-text small { color: var(--text-3); font-size: 11px; line-height: 1.45; }
.diag-param-level {
  flex: none; padding: 1px 7px; border-radius: 4px;
  background: var(--surface-3); color: var(--text-2);
  font-size: 10.5px; font-weight: 700;
}
.diag-param-whole.selected .diag-param-level { background: var(--primary); color: var(--on-primary); }
.diag-param-group { display: grid; gap: 5px; }
.diag-param-group-all {
  display: flex; align-items: center; gap: 7px;
  width: fit-content; padding: 4px 7px; border: 1px solid var(--border); border-radius: 6px;
  background: var(--surface); cursor: pointer; user-select: none;
  transition: border-color .12s, background .12s;
}
.diag-param-group-all:hover { border-color: var(--primary); }
.diag-param-group-all.selected { border-color: var(--primary); background: var(--primary-soft); }
.diag-param-group-all input { flex: none; width: 16px; height: 16px; margin: 0; accent-color: var(--primary); cursor: pointer; }
.diag-param-group-label { color: var(--text-2); font-size: 12px; font-weight: 700; letter-spacing: .02em; }
.diag-param-group-all.selected .diag-param-group-label { color: var(--primary-strong); }
.diag-param-group-count { color: var(--text-3); font-size: 10.5px; font-weight: 400; }
.diag-param-group-all.selected .diag-param-group-count { color: var(--primary-strong); font-weight: 600; }
.diag-param-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(124px, 1fr)); gap: 5px 7px; }
.diag-param-option {
  display: flex; align-items: center; gap: 6px; min-width: 0;
  padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px;
  background: var(--surface); color: var(--text-2); font-size: 12px;
  cursor: pointer; transition: border-color .12s, background .12s, color .12s;
}
.diag-param-option:hover { border-color: var(--primary); color: var(--text); }
.diag-param-option.selected { border-color: var(--primary); background: var(--primary-soft); color: var(--primary-strong); font-weight: 700; }
.diag-param-option input { flex: none; width: 15px; height: 15px; margin: 0; accent-color: var(--primary); cursor: pointer; }
.diag-param-option span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.diag-param-selected-line {
  margin: 0; padding: 6px 8px; border-radius: 6px;
  background: var(--primary-soft); color: var(--primary-strong);
  font-size: 11.5px; line-height: 1.5; overflow-wrap: anywhere;
}
.diag-param-selected-line b {
  margin-right: 6px; padding: 1px 5px; border-radius: 4px;
  background: var(--primary); color: var(--on-primary);
  font-size: 10px;
}
</style>
