<script setup lang="ts">
/**
 * 步骤列表编辑模式（v1 步骤式流程）：以卡片列表逐条编辑测试项与动作。
 * 每行默认只显示摘要（序号 / 名称 / 协议 / 动作数），点开就地编辑字段与动作——
 * 长流程先看全貌，需要时再展开；「展开全部 / 收起全部」一次控制。
 * 与大纲、JSON 共享同一份草稿，所有编辑为不可变更新，保持 v1（可单步调试）。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { protocolLabel, protocolLabels, protocolTypes } from "../lib/constants";
import { actionLabels } from "./types";
import type { Action, FlowNode } from "./types";
import { createAction, createNode, insertAction, insertNode, moveStep, removeAction, removeStep, updateNode } from "./model";
import ActionFields from "./ActionFields.vue";
import CommItemPicker from "./CommItemPicker.vue";
import TypeAdder from "./TypeAdder.vue";
import { actionTitle, actionSummary } from "./actionText";

const props = defineProps<{ draft: any; flowKey?: number | null }>();
const emit = defineEmits<{ change: [draft: any] }>();

const steps = computed<any[]>(() => props.draft?.steps || []);
const protocolOptions = protocolTypes;

/** 展开了编辑表单的步骤序号：默认全部收起，列表先给人全貌；换流程时复位。 */
const expanded = ref<Set<number>>(new Set());
watch(() => props.flowKey, () => {
  expanded.value = new Set();
  activeAction.value = null;
});

/**
 * 正在编辑的动作（同一时刻只渲染一个 ActionFields 表单）。
 * 动作列表默认只显示一行摘要——「展开全部」时 63 步 × 十几个动作若全部渲染编辑表单，
 * 会瞬间创建几百个表单组件、上千个输入框，输入和滚动都会卡。
 */
const activeAction = ref<{ step: number; action: number } | null>(null);

function isEditing(si: number, ai: number): boolean {
  return activeAction.value?.step === si && activeAction.value?.action === ai;
}

function activateAction(si: number, ai: number) {
  const current = activeAction.value;
  activeAction.value = current && current.step === si && current.action === ai ? null : { step: si, action: ai };
}

function toggle(index: number) {
  const next = new Set(expanded.value);
  if (next.has(index)) next.delete(index);
  else next.add(index);
  expanded.value = next;
}

const canExpand = computed(() => steps.value.length > 0);

/**
 * 展开全部：一次创建 63 张卡片（500+ 输入框）会有一帧 200ms 左右的长任务，
 * 按帧分批展开，界面保持可响应；用户点完能看到逐步铺开。
 * 句柄存起来：点「收起全部」或卸载组件时取消，别让旧的分批任务继续铺卡片。
 */
let expandFrame = 0;

function stopExpand() {
  if (expandFrame) cancelAnimationFrame(expandFrame);
  expandFrame = 0;
}

function expandAll() {
  stopExpand();
  const total = steps.value.length;
  const next = new Set(expanded.value);
  let index = 0;
  const grow = () => {
    expandFrame = 0;
    const end = Math.min(index + 4, total);
    for (; index < end; index += 1) next.add(index);
    expanded.value = new Set(next);
    if (index < total) expandFrame = requestAnimationFrame(grow);
  };
  grow();
}

function collapseAll() {
  stopExpand();
  expanded.value = new Set();
  activeAction.value = null;
}

/** 这一行当前展开的是哪个动作（-1 = 没有），给 v-memo 用：只有变化的行才重新渲染。 */
function editingActionOf(si: number): number {
  return activeAction.value?.step === si ? activeAction.value.action : -1;
}

function inputValue(event: Event): string {
  return (event.target as HTMLInputElement).value;
}

function updateStep(si: number, updater: (step: FlowNode) => FlowNode) {
  emit("change", updateNode(props.draft, ["steps", si], updater));
}

function updateStepField(si: number, key: string, value: unknown) {
  updateStep(si, (step) => ({ ...step, [key]: value }));
}

/** 切换通讯协议：原来选的通讯项是别的类型，不再适用，回到“默认”。 */
function onProtocolChange(si: number, event: Event) {
  const protocol = inputValue(event);
  updateStep(si, (step) => ({ ...step, protocol, ...(step.comm ? { comm: "" } : {}) }));
}

function updateAction(si: number, ai: number, updated: Action) {
  updateStep(si, (step) => {
    const actions = [...(step.actions || [])];
    actions[ai] = updated;
    return { ...step, actions };
  });
}

function addAction(si: number, type: string) {
  const protocol = props.draft.steps?.[si]?.protocol;
  const index = (props.draft.steps?.[si]?.actions || []).length;
  emit("change", insertAction(props.draft, si, createAction(type, protocol)));
  activeAction.value = { step: si, action: index };
}

function removeActionAt(si: number, ai: number) {
  emit("change", removeAction(props.draft, si, ai));
  // 删掉的是正在编辑的动作（或它前面的动作让下标整体前移）：直接收起编辑表单，
  // 否则原来的下标会落到“下一条动作”上，看起来像在编辑另一条
  const active = activeAction.value;
  if (active && active.step === si && active.action >= ai) activeAction.value = null;
}

function move(si: number, direction: -1 | 1) {
  const target = si + direction;
  emit("change", moveStep(props.draft, si, direction === 1 ? target + 1 : target));
  // 序号是位置：移动后展开状态与正在编辑的动作都跟错行，统一收掉
  expanded.value = new Set();
  activeAction.value = null;
}

function removeStepAt(si: number) {
  emit("change", removeStep(props.draft, si));
  expanded.value = new Set();
  activeAction.value = null;
}

onBeforeUnmount(stopExpand);

/** 在末尾添加一个测试项并直接展开它。 */
function addStep() {
  const index = steps.value.length;
  emit("change", insertNode(props.draft, ["steps"], index, createNode("test")));
  expanded.value = new Set([...expanded.value, index]);
}

function actionsOf(step: any): any[] {
  return step.actions || [];
}
</script>

<template>
  <div class="steps-container">
    <div class="steps-toolbar">
      <button type="button" class="step-add" @click="addStep">＋ 添加测试项</button>
      <button type="button" class="step-link" :disabled="!canExpand" @click="expandAll">展开全部</button>
      <button type="button" class="step-link" :disabled="!expanded.size" @click="collapseAll">收起全部</button>
      <span class="steps-hint">步骤式流程按顺序执行；点一行展开字段与动作</span>
    </div>

    <div class="steps-list">
      <section
        v-for="(step, si) in steps"
        :key="si"
        v-memo="[step, expanded.has(si), editingActionOf(si), si, steps.length]"
        class="step-item"
        :class="{ open: expanded.has(si) }"
      >
        <div class="step-summary" @click="toggle(si)">
          <button
            type="button"
            class="step-caret"
            :title="expanded.has(si) ? '收起' : '展开编辑'"
            @click.stop="toggle(si)"
          >{{ expanded.has(si) ? "▾" : "▸" }}</button>
          <span class="step-number">{{ si + 1 }}</span>
          <strong>{{ step.name || "（未命名）" }}</strong>
          <span class="step-meta" :title="protocolLabel(step.protocol)">{{ actionsOf(step).length }} 动作</span>
          <div class="step-order" @click.stop>
            <button type="button" title="上移" :disabled="si === 0" @click="move(si, -1)">↑</button>
            <button type="button" title="下移" :disabled="si === steps.length - 1" @click="move(si, 1)">↓</button>
            <button type="button" class="danger" title="删除测试项" @click="removeStepAt(si)">×</button>
          </div>
        </div>

        <div v-if="expanded.has(si)" class="step-body">
          <div class="step-fields">
            <div class="field"><label>步骤 ID</label><input :value="step.id" @input="updateStepField(si, 'id', inputValue($event))"></div>
            <div class="field"><label>测试项名称</label><input :value="step.name" @input="updateStepField(si, 'name', inputValue($event))"></div>
            <div class="field">
              <label>通讯协议</label>
              <select :value="step.protocol" @change="onProtocolChange(si, $event)">
                <option v-for="protocol in protocolOptions" :key="protocol" :value="protocol">{{ protocolLabels[protocol] }}</option>
              </select>
            </div>
            <div class="field"><label>超时 ms</label><input type="number" :value="step.timeout_ms" @input="updateStepField(si, 'timeout_ms', Number(inputValue($event)))"></div>
            <div class="field"><label>失败重试</label><input type="number" min="0" max="10" :value="step.retries" @input="updateStepField(si, 'retries', Number(inputValue($event)))"></div>
            <div class="field">
              <label>失败策略</label>
              <select :value="step.on_fail" @change="updateStepField(si, 'on_fail', inputValue($event))">
                <option value="stop">停止后续</option><option value="continue">继续测试</option>
              </select>
            </div>
          </div>
          <div class="step-comm">
            <CommItemPicker :protocol="step.protocol" :comm="step.comm" @change="(comm) => updateStepField(si, 'comm', comm)" />
          </div>
          <div class="actions-label"><strong>逻辑动作（依次执行）</strong></div>
          <div class="action-list">
            <div v-for="(action, ai) in actionsOf(step)" :key="ai" class="action-row" :class="{ editing: isEditing(si, ai) }">
              <div class="action-summary-row" :title="isEditing(si, ai) ? '收起编辑' : '点击编辑这个动作'" @click="activateAction(si, ai)">
                <span class="action-index">{{ ai + 1 }}</span>
                <span class="action-type">{{ actionTitle(action) }}</span>
                <span class="action-text">{{ actionSummary(action) }}</span>
                <button type="button" class="action-delete" title="删除动作" @click.stop="removeActionAt(si, ai)">×</button>
              </div>
              <div v-if="isEditing(si, ai)" class="action-editor">
                <ActionFields :action="action" :protocol="step.protocol" @change="(updated) => updateAction(si, ai, updated)" />
              </div>
            </div>
            <TypeAdder :options="actionLabels" label="+ 添加动作" @add="(type) => addAction(si, type)" />
          </div>
        </div>
      </section>

      <div v-if="!steps.length" class="steps-empty">尚无测试项，点上方「＋ 添加测试项」开始。</div>
    </div>
  </div>
</template>

<style scoped>
/* 步骤列表：工具条 + 可折叠的步骤行（展开后在该行内编辑字段与动作） */
.steps-container { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.steps-toolbar { display: flex; align-items: center; gap: 6px; padding: 8px 12px; border-bottom: 1px solid var(--border); background: var(--surface); }
.step-add { padding: 5px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface); font-size: 11.5px; }
.step-add:hover { border-color: var(--primary); background: var(--primary-soft); }
.step-link { padding: 4px 9px; border: 1px solid var(--border); border-radius: 6px; color: var(--text-2); background: var(--surface); font-size: 11.5px; }
.step-link:hover { color: var(--primary-strong); border-color: var(--primary); background: var(--primary-soft); }
.step-link:disabled { opacity: .35; pointer-events: none; }
.steps-hint { margin-left: auto; color: var(--text-3); font-size: 11px; }

.steps-list { flex: 1; min-height: 0; overflow-y: auto; padding: 6px 10px 24px; }
.step-item {
  border-radius: 6px;
  /* 屏幕外的卡片跳过渲染与布局：63 张卡片展开后滚动和输入都不再为看不见的内容付代价 */
  content-visibility: auto;
  contain-intrinsic-size: auto 40px;
}
.step-item.open { contain-intrinsic-size: auto 320px; }
.step-item.open { margin-bottom: 4px; background: var(--surface-2); }
.step-summary { display: flex; align-items: center; gap: 8px; min-height: 34px; padding: 0 8px; border-radius: 6px; cursor: pointer; }
.step-summary:hover { background: var(--surface-2); }
.step-item.open .step-summary:hover { background: transparent; }
.step-caret { flex: none; width: 18px; padding: 0; border: none; background: none; color: var(--text-3); font-size: 10px; }
.step-caret:hover { color: var(--text); }
.step-number {
  flex: none;
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  border: 1px solid var(--border-strong);
  border-radius: 50%;
  background: var(--surface);
  color: var(--text-2);
  font-family: var(--mono);
  font-size: 9.5px;
  font-weight: 700;
}
.step-item.open .step-number { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); }
.step-summary strong { flex: 1 1 auto; overflow: hidden; font-size: 12.5px; text-overflow: ellipsis; white-space: nowrap; }
.step-meta { flex: none; color: var(--text-3); font-size: 10.5px; }
.step-summary:hover .step-meta, .step-item.open .step-meta { display: none; }
.step-order { display: none; flex: none; gap: 1px; }
.step-summary:hover .step-order, .step-item.open .step-order { display: flex; }
.step-order button { width: 21px; height: 21px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 11px; }
.step-order button:hover { background: var(--surface-3); color: var(--text); }
.step-order button:disabled { opacity: .25; }
.step-order button.danger:hover { color: var(--fail); background: var(--fail-soft); }

.step-body { padding: 2px 12px 12px 38px; border-top: 1px solid var(--border); }
.step-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px 12px; padding: 10px 0; }
.step-fields .field label { display: block; margin-bottom: 3px; color: var(--text-3); font-size: 10.5px; }
.step-fields input, .step-fields select { width: 100%; padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--text); font-size: 12px; }
.step-fields input:focus, .step-fields select:focus { border-color: var(--primary); outline: none; }
.step-comm { padding-bottom: 4px; }
.step-comm :deep(.comm-picker) { max-width: 520px; }
.actions-label { padding: 4px 0 6px; }
.actions-label strong { color: var(--text-2); font-size: 11.5px; }
/* 动作：默认一行摘要（点击展开编辑表单），同一时刻只渲染一个编辑表单 */
.action-list { display: flex; flex-direction: column; gap: 2px; }
.action-row { border-radius: 6px; }
.action-row.editing { margin-bottom: 4px; background: var(--surface); box-shadow: inset 0 0 0 1px var(--border); }
.action-summary-row { display: flex; align-items: center; gap: 8px; padding: 4px 8px; border-radius: 6px; cursor: pointer; }
.action-summary-row:hover { background: var(--surface-2); }
.action-row.editing .action-summary-row:hover { background: transparent; }
.action-index { flex: none; width: 16px; color: var(--text-3); font-family: var(--mono); font-size: 10px; text-align: right; }
.action-type { flex: none; min-width: 96px; color: var(--text-2); font-size: 11px; }
.action-text { flex: 1 1 auto; overflow: hidden; color: var(--text-3); font-family: var(--mono); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.action-delete { flex: none; width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 11px; visibility: hidden; }
.action-summary-row:hover .action-delete { visibility: visible; }
.action-delete:hover { color: var(--fail); background: var(--fail-soft); }
.action-editor { padding: 4px 10px 10px; }
.steps-empty { padding: 48px 16px; color: var(--text-3); text-align: center; font-size: 12px; }
@media (max-width: 1100px) { .step-fields { grid-template-columns: repeat(2, 1fr); } }
</style>
