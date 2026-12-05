<script setup lang="ts">
/** 步骤列表编辑模式：以表单列表逐条编辑测试项/动作，适合不熟悉画布的操作。 */
import { computed } from "vue";
import { protocolLabel, protocolLabels, protocolTypes } from "../lib/constants";
import { actionLabels } from "./types";
import type { Action, FlowNode } from "./types";
import { createAction, insertAction, moveStep, removeAction, removeStep, updateNode } from "./model";
import ActionFields from "./ActionFields.vue";
import CommItemPicker from "./CommItemPicker.vue";
import TypeAdder from "./TypeAdder.vue";

/** 步骤列表编辑器：与图形画布共享同一份草稿，所有编辑为不可变更新。 */
const props = defineProps<{ draft: any }>();
const emit = defineEmits<{ change: [draft: any] }>();

const steps = computed<any[]>(() => props.draft?.steps || []);

const protocolOptions = protocolTypes;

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
  emit("change", insertAction(props.draft, si, createAction(type, protocol)));
}

function removeActionAt(si: number, ai: number) {
  emit("change", removeAction(props.draft, si, ai));
}

function move(si: number, direction: -1 | 1) {
  const target = si + direction;
  emit("change", moveStep(props.draft, si, direction === 1 ? target + 1 : target));
}

function removeStepAt(si: number) {
  emit("change", removeStep(props.draft, si));
}

function actionsOf(step: any): any[] {
  return step.actions || [];
}
</script>

<template>
  <div class="steps-container">
    <section v-for="(step, si) in steps" :key="si" class="step-card">
      <div class="step-header">
        <span class="step-number">{{ si + 1 }}</span>
        <strong>{{ step.name }}</strong>
        <span class="step-protocol-label">{{ protocolLabel(step.protocol) }}</span>
        <div class="step-order">
          <button class="icon-button" title="上移" :disabled="si === 0" @click="move(si, -1)">↑</button>
          <button class="icon-button" title="下移" :disabled="si === steps.length - 1" @click="move(si, 1)">↓</button>
          <button class="icon-button danger" title="删除测试项" @click="removeStepAt(si)">×</button>
        </div>
      </div>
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
      <div class="actions-label">
        <strong>逻辑动作（依次执行）</strong>
      </div>
      <div class="action-list">
        <div v-for="(action, ai) in actionsOf(step)" :key="ai" class="action-row-card">
          <div class="action-row-toolbar">
            <span>动作 {{ ai + 1 }}</span>
            <button class="icon-button danger" title="删除动作" @click="removeActionAt(si, ai)">×</button>
          </div>
          <ActionFields :action="action" :protocol="step.protocol" @change="(updated) => updateAction(si, ai, updated)" />
        </div>
        <TypeAdder :options="actionLabels" label="+ 添加动作" @add="(type) => addAction(si, type)" />
      </div>
    </section>
    <div v-if="!steps.length" class="validation error">尚无测试项，请点击“添加测试项”。</div>
  </div>
</template>

<style scoped>
.steps-container { display: flex; flex-direction: column; gap: 14px; }
.step-card { border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface-2); overflow: hidden; }
.step-header { display: flex; align-items: center; gap: 10px; padding: 10px 14px; background: var(--surface); border-bottom: 1px solid var(--border); }
.step-number { display: grid; place-items: center; width: 24px; height: 24px; border-radius: 6px; background: var(--primary-soft); color: var(--primary-strong); font-size: 12px; font-weight: 800; }
.step-header strong { flex: 1; font-size: 13.5px; }
.step-protocol-label { padding: 2px 8px; border-radius: 5px; background: var(--surface-3); color: var(--text-2); font: 11px var(--mono); }
.step-order { display: flex; gap: 4px; }
.step-fields { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 10px; padding: 12px 14px; }
.step-comm { padding: 0 14px 4px; }
.step-comm .comm-picker { max-width: 520px; }
.actions-label { padding: 0 14px 8px; }
.actions-label strong { font-size: 12px; color: var(--text-2); }
.action-list { display: flex; flex-direction: column; gap: 10px; padding: 0 14px 14px; }
.action-row-card { padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.action-row-toolbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.action-row-toolbar span { font-size: 12px; font-weight: 700; color: var(--text-2); }
.validation.error { padding: 12px 14px; border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent); border-radius: var(--radius); background: var(--fail-soft); color: var(--fail); font-size: 12.5px; }
@media (max-width: 1100px) { .step-fields { grid-template-columns: repeat(3, 1fr); } }
</style>
