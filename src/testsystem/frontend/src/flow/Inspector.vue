<script setup lang="ts">
/** 属性检查器：画布右侧滑出面板，编辑选中节点/动作的全部属性。 */
import { protocolLabels, protocolTypes } from "../lib/constants";
import { actionLabels, nodeLabels } from "./types";
import type { FlowDefinition, FlowNode, NodeType, Path } from "./types";
import { clone, createAction, createId, createNode } from "./model";
import ActionFields from "./ActionFields.vue";
import AssertionFields from "./AssertionFields.vue";
import CommItemPicker from "./CommItemPicker.vue";
import JsonField from "./JsonField.vue";
import TypeAdder from "./TypeAdder.vue";

/** 右侧节点检查器：按节点类型渲染属性表单（测试项动作列表、条件分支、并行分支、循环、子流程）。 */
const props = defineProps<{
  definition: FlowDefinition;
  node: FlowNode;
  path: Path;
  currentFlow: string;
}>();
const emit = defineEmits<{
  update: [updater: (node: FlowNode) => FlowNode];
  delete: [];
  duplicate: [];
  addNested: [path: Path, type: NodeType];
  editSubflow: [id: string];
  updateDefinition: [definition: FlowDefinition];
}>();

function update(patch: Partial<FlowNode>) {
  emit("update", (current) => ({ ...current, ...patch }));
}

function inputValue(event: Event): string {
  return (event.target as HTMLInputElement).value;
}

function mutate(updater: (next: FlowNode) => void) {
  emit("update", (current) => {
    const next = clone(current);
    updater(next);
    return next;
  });
}

function moveAction(index: number, direction: -1 | 1) {
  mutate((next) => {
    const actions = next.actions!;
    [actions[index + direction], actions[index]] = [actions[index], actions[index + direction]];
  });
}

function removeActionAt(index: number) {
  mutate((next) => { next.actions!.splice(index, 1); });
}

function moveBranch(index: number, direction: -1 | 1) {
  mutate((next) => {
    const branches = next.branches!;
    [branches[index + direction], branches[index]] = [branches[index], branches[index + direction]];
  });
}

function removeBranch(index: number) {
  mutate((next) => {
    next.branches!.splice(index, 1);
    next.max_workers = Math.min(next.max_workers || 2, next.branches!.length);
  });
}

function addBranch() {
  mutate((next) => {
    next.branches!.push({ id: createId("branch"), name: `分支 ${next.branches!.length + 1}`, steps: [createNode("test")] });
  });
}

function onLoopModeChange(event: Event) {
  const mode = inputValue(event) as "count" | "while";
  update({ mode, ...(mode === "while" && !props.node.condition ? { condition: { actual: "${iteration}", operator: "lte", expected: 2 } } : {}) });
}

function onSubflowNameInput(event: Event) {
  if (!props.definition.subflows[props.currentFlow]) return;
  const next = clone(props.definition);
  next.subflows[props.currentFlow].name = inputValue(event);
  emit("updateDefinition", next);
}

const protocolOptions = protocolTypes;

/** 切换通讯协议：原来选的通讯项是别的类型，不再适用，回到“默认”。 */
function onProtocolChange(event: Event) {
  const protocol = inputValue(event);
  update({ protocol, ...(props.node.comm ? { comm: "" } : {}) });
}
</script>

<template>
  <div class="pilot-inspector-content">
    <div class="pilot-inspector-title">
      <span>{{ nodeLabels[node.type] }}</span>
      <strong>{{ node.name }}</strong>
      <small>{{ path.join(" / ") }}</small>
    </div>
    <label class="pilot-field"><span>节点名称</span><input :value="node.name" @input="update({ name: inputValue($event) })"></label>
    <label class="pilot-field"><span>节点 ID</span><input :value="node.id" @input="update({ id: inputValue($event) })"></label>
    <label class="pilot-field">
      <span>失败策略</span>
      <select :value="node.on_fail" @change="update({ on_fail: inputValue($event) as 'stop' | 'continue' })">
        <option value="stop">停止后续</option><option value="continue">继续</option>
      </select>
    </label>

    <template v-if="node.type === 'test'">
      <label class="pilot-field">
        <span>通讯协议</span>
        <select :value="node.protocol" @change="onProtocolChange">
          <option v-for="protocol in protocolOptions" :key="protocol" :value="protocol">{{ protocolLabels[protocol] }}</option>
        </select>
      </label>
      <CommItemPicker :protocol="node.protocol || ''" :comm="node.comm" @change="(comm) => update({ comm })" />
      <div class="pilot-field-grid">
        <label class="pilot-field"><span>超时 ms</span><input type="number" :value="node.timeout_ms" @input="update({ timeout_ms: Number(inputValue($event)) })"></label>
        <label class="pilot-field"><span>重试</span><input type="number" :value="node.retries" @input="update({ retries: Number(inputValue($event)) })"></label>
      </div>
      <div class="pilot-inspector-section">
        <div class="pilot-section-title"><strong>执行动作</strong><span>从上到下依次执行</span></div>
        <div v-for="(action, index) in node.actions || []" :key="index" class="pilot-action-editor">
          <div class="pilot-action-toolbar">
            <span><i>{{ index + 1 }}</i>{{ actionLabels[action.type] }}</span>
            <div>
              <button type="button" title="上移动作" :disabled="index === 0" @click="moveAction(index, -1)">↑</button>
              <button type="button" title="下移动作" :disabled="index === node.actions!.length - 1" @click="moveAction(index, 1)">↓</button>
              <button type="button" title="删除动作" @click="removeActionAt(index)">×</button>
            </div>
          </div>
          <ActionFields :action="action" :protocol="node.protocol" @change="(updated) => mutate((next) => { next.actions![index] = updated; })" />
        </div>
        <TypeAdder :options="actionLabels" label="+ 添加动作" @add="(type) => update({ actions: [...(node.actions || []), createAction(type, node.protocol)] })" />
        <p class="pilot-inspector-note">先采集数据，再添加断言。动作结果用变量连接，无需手工编写编码或执行代码。</p>
      </div>
    </template>

    <template v-if="node.type === 'condition'">
      <AssertionFields :value="node.condition!" @change="(condition) => update({ condition })" />
      <div class="pilot-inspector-section">
        <strong>分支内容</strong>
        <div class="pilot-control-branch true">
          <div><strong>TRUE 分支</strong><span>{{ node.then?.length || 0 }} 个节点</span></div>
          <TypeAdder :options="nodeLabels" label="+ 添加" @add="(type) => emit('addNested', [...path, 'then'], type as NodeType)" />
        </div>
        <div class="pilot-control-branch false">
          <div><strong>FALSE 分支</strong><span>{{ node.else?.length || 0 }} 个节点</span></div>
          <TypeAdder :options="nodeLabels" label="+ 添加" @add="(type) => emit('addNested', [...path, 'else'], type as NodeType)" />
        </div>
        <p class="pilot-inspector-note">条件为 FALSE 是正常分支，不代表测试失败。分支内还可以嵌套条件、循环和子任务。</p>
      </div>
    </template>

    <template v-if="node.type === 'parallel'">
      <label class="pilot-field"><span>最大并行工作线程</span><input type="number" min="1" max="8" :value="node.max_workers" @input="update({ max_workers: Number(inputValue($event)) })"></label>
      <div class="pilot-inspector-section">
        <strong>并行分支</strong>
        <div v-for="(branch, index) in node.branches" :key="index" class="pilot-branch-editor">
          <div class="pilot-branch-order">
            <strong>分支 {{ index + 1 }}</strong>
            <div>
              <button type="button" title="上移分支" :disabled="index === 0" @click="moveBranch(index, -1)">↑</button>
              <button type="button" title="下移分支" :disabled="index === node.branches!.length - 1" @click="moveBranch(index, 1)">↓</button>
            </div>
          </div>
          <label class="pilot-field"><span>分支名称</span><input :value="branch.name" @input="mutate((next) => { next.branches![index].name = inputValue($event); })"></label>
          <label class="pilot-field"><span>分支 ID</span><input :value="branch.id" @input="mutate((next) => { next.branches![index].id = inputValue($event); })"></label>
          <small>{{ branch.steps.length }} 个节点 · 输出路径 <code>${branches.{{ branch.id }}.变量名}</code></small>
          <TypeAdder :options="nodeLabels" label="+ 添加" @add="(type) => emit('addNested', [...path, 'branches', index, 'steps'], type as NodeType)" />
          <button type="button" class="pilot-delete-button" :disabled="node.branches!.length <= 2" @click="removeBranch(index)">删除此分支</button>
        </div>
        <button type="button" class="pilot-secondary-button" @click="addBranch">+ 添加并行分支</button>
        <p class="pilot-inspector-note">排序只影响展示，各分支仍并发执行。共享串口、CAN 或 J-Link 时不要并行占用。</p>
      </div>
    </template>

    <template v-if="node.type === 'loop'">
      <label class="pilot-field">
        <span>循环模式</span>
        <select :value="node.mode" @change="onLoopModeChange">
          <option value="count">固定次数</option><option value="while">条件 while</option>
        </select>
      </label>
      <label v-if="node.mode === 'count'" class="pilot-field"><span>循环次数</span><input type="number" min="1" max="100" :value="node.count" @input="update({ count: Number(inputValue($event)) })"></label>
      <AssertionFields v-else :value="node.condition!" @change="(condition) => update({ condition })" />
      <label class="pilot-field"><span>最大迭代次数</span><input type="number" min="1" max="100" :value="node.max_iterations" @input="update({ max_iterations: Number(inputValue($event)) })"></label>
      <label class="pilot-checkbox"><input type="checkbox" :checked="node.break_on_fail" @change="update({ break_on_fail: ($event.target as HTMLInputElement).checked })">失败时中断循环</label>
      <div class="pilot-inspector-section">
        <strong>循环体</strong>
        <TypeAdder :options="nodeLabels" label="+ 添加" @add="(type) => emit('addNested', [...path, 'steps'], type as NodeType)" />
        <p class="pilot-inspector-note">当前次数使用 ${iteration}，从 0 开始的下标使用 ${iteration0}。循环体可以包含条件、并行或子任务。</p>
      </div>
    </template>

    <template v-if="node.type === 'subflow'">
      <label class="pilot-field">
        <span>复用子任务</span>
        <select :value="node.subflow" @change="update({ subflow: inputValue($event) })">
          <option v-for="(subflow, id) in definition.subflows" :key="id" :value="id">{{ subflow.name }} · {{ id }}</option>
        </select>
      </label>
      <button type="button" class="pilot-secondary-button" :disabled="!node.subflow || !definition.subflows[node.subflow]" @click="emit('editSubflow', node.subflow!)">编辑此子任务</button>
      <label class="pilot-field">
        <span>输入变量 JSON</span>
        <JsonField :value="node.inputs || {}" @change="(inputs) => update({ inputs: inputs as Record<string, unknown> })" />
      </label>
      <p class="pilot-inspector-note">输入可使用 ${sn} 等父流程变量；输出通过 <code>${subflows.{{ node.id }}.变量名}</code> 访问。子任务使用独立变量作用域。</p>
    </template>

    <label v-if="currentFlow !== 'main' && definition.subflows[currentFlow]" class="pilot-field">
      <span>当前子任务显示名称</span>
      <input :value="definition.subflows[currentFlow].name" @input="onSubflowNameInput">
    </label>
    <button v-if="node.type === 'test'" type="button" class="pilot-duplicate-button" @click="emit('duplicate')">复制此测试项</button>
    <button type="button" class="pilot-delete-button" @click="emit('delete')">删除此节点</button>
  </div>
</template>
