<script setup lang="ts">
/** foreach 循环体的子动作列表编辑（不含嵌套 foreach）：与 Inspector 测试动作列表同款交互。 */
import { computed, ref } from "vue";
import ActionFields from "./ActionFields.vue";
import TypeAdder from "./TypeAdder.vue";
import { actionSummary, actionTitle } from "./actionText";
import { clone, createAction } from "./model";
import { actionLabels } from "./types";
import type { Action } from "./types";

const props = defineProps<{ actions: Action[]; protocol?: string; comm?: string; simple?: boolean }>();
const emit = defineEmits<{ change: [actions: Action[]] }>();

const activeIndex = ref<number | null>(0);
const subOptions = computed(() => {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(actionLabels)) if (k !== "foreach") out[k] = v;
  return out;
});

function commit(next: Action[]) {
  emit("change", next);
}
function insertAt(index: number, type: string) {
  const next = props.actions.slice();
  next.splice(index, 0, createAction(type, props.protocol));
  commit(next);
  activeIndex.value = index;
}
function removeAt(index: number) {
  const next = props.actions.filter((_, i) => i !== index);
  commit(next);
  activeIndex.value = next.length ? Math.min(index, next.length - 1) : null;
}
function move(index: number, delta: number) {
  const to = index + delta;
  if (to < 0 || to >= props.actions.length) return;
  const next = props.actions.slice();
  const [item] = next.splice(index, 1);
  next.splice(to, 0, item);
  commit(next);
  activeIndex.value = to;
}
function duplicateAt(index: number) {
  const next = props.actions.slice();
  next.splice(index + 1, 0, clone(props.actions[index]));
  commit(next);
  activeIndex.value = index + 1;
}
</script>

<template>
  <div class="fa-wrap">
    <div v-if="!actions.length" class="fa-empty">循环体为空：请在下方添加循环内执行的动作（如走位、读光栅、计算、追加数组）。</div>
    <div v-for="(a, index) in actions" :key="index" class="fa-item" :class="{ on: activeIndex === index }">
      <div class="fa-bar" @click="activeIndex = activeIndex === index ? null : index">
        <span class="fa-sum"><i>{{ index + 1 }}</i><strong>{{ actionTitle(a) }}</strong><small>{{ actionSummary(a) }}</small></span>
        <div class="fa-ops" @click.stop>
          <button type="button" title="上移" :disabled="index === 0" @click="move(index, -1)">↑</button>
          <button type="button" title="下移" :disabled="index >= actions.length - 1" @click="move(index, 1)">↓</button>
          <button type="button" title="复制" @click="duplicateAt(index)">⧉</button>
          <button type="button" title="删除" @click="removeAt(index)">×</button>
        </div>
      </div>
      <div v-if="activeIndex === index" class="fa-body">
        <ActionFields
          :action="a"
          :protocol="protocol"
          :comm="comm"
          :simple="simple"
          :sub="true"
          @change="(updated) => { const next = actions.slice(); next[index] = updated; commit(next); }"
        />
      </div>
    </div>
    <TypeAdder :options="subOptions" label="＋ 添加循环内动作" @add="(type) => insertAt(actions.length, type)" />
  </div>
</template>

<style scoped>
.fa-wrap { display: grid; grid-template-columns: minmax(0, 1fr); gap: 5px; padding: 6px; border: 1px dashed var(--border); border-radius: 6px; background: var(--surface-2); min-width: 0; max-width: 100%; box-sizing: border-box; }
.fa-empty { font-size: 11.5px; color: var(--text-3); padding: 4px 2px; }
.fa-item { border: 1px solid var(--border); border-radius: 5px; background: var(--surface-2); min-width: 0; }
.fa-item.on { border-color: var(--primary, #3b82f6); }
.fa-bar { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 5px 7px; cursor: pointer; min-width: 0; }
.fa-sum { display: flex; align-items: center; gap: 5px; min-width: 0; font-size: 11.5px; flex: 1 1 0; }
.fa-sum i { flex: none; font-style: normal; font-family: var(--mono); color: var(--text-3); font-size: 10.5px; }
.fa-sum strong { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fa-sum small { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fa-ops { flex: none; display: flex; gap: 3px; }
.fa-ops button { border: 1px solid var(--border); background: transparent; color: var(--text-3); border-radius: 4px; font-size: 11px; padding: 0 5px; cursor: pointer; }
.fa-body { padding: 6px; border-top: 1px solid var(--border); display: grid; gap: 6px; min-width: 0; }
</style>
