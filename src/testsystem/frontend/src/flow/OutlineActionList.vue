<script setup lang="ts">
/**
 * 大纲里的执行动作列表：默认一行摘要，点开就地展开 ActionFields（同一时刻只渲染一个表单）。
 * 每个动作前/末尾都有插入线，可在任意位置插入动作；同时提供复制、删除、上下移动。
 * 编辑结果通过 change 事件回写完整定义，父组件继续用不可变路径更新。
 */
import { computed, ref, watch } from "vue";
import ActionFields from "./ActionFields.vue";
import TypeAdder from "./TypeAdder.vue";
import { actionSummary, actionTitle } from "./actionText";
import { clone, createAction, insertActionAt, updateNode } from "./model";
import { actionLabels } from "./types";
import type { Action, FlowDefinition, FlowNode, Path } from "./types";

const props = defineProps<{ definition: FlowDefinition; node: FlowNode; nodePath: Path; simple?: boolean }>();
const emit = defineEmits<{ change: [definition: FlowDefinition]; select: [] }>();

const actions = computed<Action[]>(() => props.node.actions || []);
/** 正在编辑的动作下标：只渲染一个 ActionFields，避免长流程一次挂载几百个表单。 */
const active = ref<number | null>(null);

// 选中节点变化时收起编辑表单；同一个动作列表增删后把下标夹回合法范围
watch(() => props.nodePath.join("."), () => { active.value = null; });
watch(actions, (list) => {
  if (active.value !== null && active.value >= list.length) active.value = list.length ? list.length - 1 : null;
});

function updateAt(index: number, updated: Action) {
  emit("change", updateNode(props.definition, props.nodePath, (node) => {
    const next = [...(node.actions || [])];
    next[index] = updated;
    return { ...node, actions: next };
  }));
}

function insertAt(index: number, type: string) {
  emit("change", insertActionAt(props.definition, props.nodePath, createAction(type, props.node.protocol), index));
  active.value = index;
}

function duplicateAt(index: number) {
  const action = actions.value[index];
  if (!action) return;
  emit("change", insertActionAt(props.definition, props.nodePath, clone(action), index + 1));
  active.value = index + 1;
}

function removeAt(index: number) {
  emit("change", updateNode(props.definition, props.nodePath, (node) => {
    const next = [...(node.actions || [])];
    next.splice(index, 1);
    return { ...node, actions: next };
  }));
  if (active.value !== null && active.value >= index) active.value = null;
}

function move(index: number, direction: -1 | 1) {
  const target = index + direction;
  if (target < 0 || target >= actions.value.length) return;
  emit("change", updateNode(props.definition, props.nodePath, (node) => {
    const next = [...(node.actions || [])];
    [next[index], next[target]] = [next[target], next[index]];
    return { ...node, actions: next };
  }));
  active.value = target;
}

function toggle(index: number) {
  emit("select");
  active.value = active.value === index ? null : index;
}

/** 屏蔽/恢复单个动作：屏蔽的动作执行时跳过（不执行、不占通讯与超时预算），行内胶囊标出。 */
function toggleDisabled(index: number) {
  const action = actions.value[index];
  if (!action) return;
  const next = clone(action);
  if (next.disabled === true) delete next.disabled;
  else next.disabled = true;
  updateAt(index, next);
}
</script>

<template>
  <div class="outline-action-list">
    <div v-if="!actions.length" class="step-action-empty">这条步骤还没有动作，点下方按钮添加。</div>
    <template v-for="(action, index) in actions" :key="index">
      <div class="step-action-insert">
        <TypeAdder :options="actionLabels" label="＋" compact title="在此插入动作" @add="(type) => insertAt(index, type)" />
      </div>
      <div class="step-action-row" :class="{ editing: active === index }">
        <div class="step-action" :class="{ masked: action.disabled === true }" :title="active === index ? '收起动作字段' : '点击编辑这个动作'" @click="toggle(index)">
          <span class="step-action-index">{{ index + 1 }}</span>
          <span class="step-action-type">{{ actionTitle(action) }}</span>
          <span class="step-action-text">{{ actionSummary(action) }}</span>
          <span v-if="action.disabled === true" class="step-action-masked-chip" title="执行时跳过这个动作；点右侧 ⊘ 恢复">已屏蔽</span>
          <span class="step-action-tools" @click.stop>
            <button type="button" :title="action.disabled === true ? '恢复执行这个动作' : '屏蔽这个动作（执行时跳过）'" @click="toggleDisabled(index)">⊘</button>
            <button type="button" title="上移动作" :disabled="index === 0" @click="move(index, -1)">↑</button>
            <button type="button" title="下移动作" :disabled="index === actions.length - 1" @click="move(index, 1)">↓</button>
            <button type="button" title="复制动作" @click="duplicateAt(index)">⧉</button>
            <button type="button" class="danger" title="删除动作" @click="removeAt(index)">×</button>
          </span>
        </div>
        <div v-if="active === index" class="step-action-editor">
          <ActionFields :action="action" :protocol="node.protocol" :comm="node.comm" :simple="simple" @change="(updated) => updateAt(index, updated)" />
        </div>
      </div>
    </template>
    <div class="step-action-insert end">
      <TypeAdder :options="actionLabels" label="＋ 添加动作" compact title="在末尾添加动作" @add="(type) => insertAt(actions.length, type)" />
    </div>
  </div>
</template>

<style scoped>
.outline-action-list { display: flex; flex-direction: column; gap: 1px; }
/* 动作插入线：3px 细条，＋ 浮在边界上，悬停相邻动作时出现，不占纵向空间 */
.step-action-insert { position: relative; z-index: 2; height: 3px; }
.step-action-insert.end { height: auto; padding: 5px 0 2px 16px; }
.step-action-insert:not(.end) > .type-adder { position: absolute; left: 16px; top: -4px; opacity: 0; pointer-events: none; }
.step-action-insert:not(.end)::before { content: ""; position: absolute; left: 34px; right: 6px; top: 1px; height: 1px; background: var(--border); opacity: .3; }
.step-action-row:hover + .step-action-insert > .type-adder,
.step-action-insert:hover > .type-adder { opacity: 1; pointer-events: auto; }
.step-action-insert:hover::before { background: var(--primary); opacity: 1; }
.step-action-row { border-radius: 6px; }
.step-action-row.editing { margin-bottom: 3px; background: var(--surface); box-shadow: inset 0 0 0 1px var(--border); }
.step-action { display: flex; align-items: center; gap: 8px; padding: 4px 8px; border-radius: 5px; color: var(--text-2); font-size: 11px; cursor: pointer; }
.step-action:hover { background: var(--surface-2); color: var(--text); }
.step-action-row.editing .step-action:hover { background: transparent; }
.step-action-index { flex: none; width: 16px; color: var(--text-3); font-family: var(--mono); font-size: 10px; text-align: right; }
.step-action-type { flex: none; min-width: 92px; color: var(--text-2); }
@media (max-width: 700px) { .step-action-type { min-width: 70px; } }
.step-action-text { flex: 1 1 auto; overflow: hidden; color: var(--text-3); font-family: var(--mono); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
/* 已屏蔽的动作：摘要淡化加删除线，胶囊与测试项级屏蔽同一套观感 */
.step-action.masked .step-action-text { opacity: .55; text-decoration: line-through; }
.step-action-masked-chip { flex: none; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
/* 行尾操作按钮：hover 或展开时才出现 */
.step-action-tools { display: none; flex: none; gap: 1px; }
.step-action:hover .step-action-tools, .step-action-row.editing .step-action-tools { display: flex; }
.step-action-tools button { width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 10.5px; }
.step-action-tools button:hover { background: var(--surface-3); color: var(--text); }
.step-action-tools button:disabled { opacity: .25; }
.step-action-tools button.danger:hover { color: var(--fail); background: var(--fail-soft); }
.step-action-editor { padding: 2px 10px 10px 24px; }
.step-action-empty { padding: 4px 8px; color: var(--text-3); font-size: 11px; }
</style>
