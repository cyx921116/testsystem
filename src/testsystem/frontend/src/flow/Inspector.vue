<script setup lang="ts">
/** 属性检查器：大纲编辑器右侧详情面板，编辑选中节点/动作的全部属性。 */
import { computed, ref, watch } from "vue";
import { protocolLabels, protocolTypes } from "../lib/constants";
import { actionLabels, nodeLabels } from "./types";
import type { Action, FlowDefinition, FlowNode, NodeType, Path } from "./types";
import { clone, createAction, createId, createNode, setAt } from "./model";
import NumericInput from "../components/NumericInput.vue";
import ActionFields from "./ActionFields.vue";
import AssertionFields from "./AssertionFields.vue";
import CommItemPicker from "./CommItemPicker.vue";
import DiagnosticParamsPicker from "./DiagnosticParamsPicker.vue";
import ChartsConfigEditor from "./ChartsConfigEditor.vue";
import JsonField from "./JsonField.vue";
import TypeAdder from "./TypeAdder.vue";
import ClipboardPasteButton from "./ClipboardPasteButton.vue";
import { copyActionToClipboard, copyNodeToClipboard, takeClipboardAction } from "./clipboard";
import { actionSummary, actionTitle } from "./actionText";

/** 右侧节点检查器：按节点类型渲染属性表单（测试项动作列表、条件分支、并行分支、循环、子流程）。 */
const props = defineProps<{
  definition: FlowDefinition;
  node: FlowNode;
  path: Path;
  currentFlow: string;
  /** 简易模式：隐藏节点 ID 等高级项；诊断参数、已修改的超时/重试与动作设置照常显示 */
  simple?: boolean;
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

/** 把内部路径翻译成好读的位置说明（如“主流程 / 第 1 项”“TRUE 分支 / 第 2 项”）。 */
const pathText = computed(() => {
  const parts: string[] = [];
  props.path.forEach((segment, index) => {
    if (segment === "steps") parts.push(index === 0 ? "主流程" : "步骤");
    else if (typeof segment === "number") parts.push(`第 ${segment + 1} 项`);
    else if (segment === "then") parts.push("TRUE 分支");
    else if (segment === "else") parts.push("FALSE 分支");
    else if (segment === "branches") parts.push("并行分支");
    else if (segment === "subflows") parts.push("子任务");
    else if (segment !== "steps") parts.push(String(segment));
  });
  return parts.filter((part) => !/^(then|else|branches|subflows)$/.test(part)).join(" / ");
});

/** 简易模式默认收起的高级字段：一旦填了非默认值就照常显示，避免已有配置被隐藏。 */
const showTiming = computed(() => !props.simple
  || Number(props.node.timeout_ms ?? 5000) !== 5000
  || Number(props.node.retries ?? 0) !== 0);
const showMaxIterations = computed(() => !props.simple
  || props.node.mode === "while"
  || Number(props.node.max_iterations ?? 20) !== 20);
const showSubflowInputs = computed(() => !props.simple
  || Object.keys(props.node.inputs || {}).length > 0);
/** 分支 ID 默认（branch_…）在简易模式隐藏；流程里已自定义过就照常显示。 */
function showBranchId(branch: { id?: string }): boolean {
  return !props.simple || Boolean(branch.id && !/^branch_/.test(branch.id));
}

function mutate(updater: (next: FlowNode) => void) {
  emit("update", (current) => {
    const next = clone(current);
    updater(next);
    return next;
  });
}

function moveAction(index: number, direction: -1 | 1) {
  const target = index + direction;
  mutate((next) => {
    const actions = next.actions!;
    [actions[index], actions[target]] = [actions[target], actions[index]];
  });
  activeAction.value = target;
}

function removeActionAt(index: number) {
  mutate((next) => { next.actions!.splice(index, 1); });
  if (activeAction.value !== null && activeAction.value >= index) {
    activeAction.value = activeAction.value > 0 ? activeAction.value - 1 : null;
  }
}

// ---------- 动作折叠 / 任意位置插入 / 复制 ----------
// 一个测试项可能有几十个动作：默认全部收起，点标题才展开一个 ActionFields，
// 既好找字段也不会一次挂载几百个表单。切换节点时也回到全收起状态。
const activeAction = ref<number | null>(null);
const actionCount = computed(() => (props.node.actions || []).length);

watch(() => props.path.join("."), () => {
  activeAction.value = null;
  activeCleanup.value = null;
});

// 收尾清理动作：禁放交互弹窗（清理在中止/终止/重测/失败时自动执行，弹窗会卡住收尾）
const activeCleanup = ref<number | null>(null);
const cleanupActionLabels = Object.fromEntries(
  Object.entries(actionLabels).filter(([key]) => !["confirm", "input", "camera_view", "manual_jog", "foreach", "flash", "ble_provision"].includes(key)),
);

function cleanupActions(node: FlowNode): Action[] {
  return node.cleanup_actions || [];
}

function insertCleanupAt(index: number, type: string) {
  const list = [...cleanupActions(props.node)];
  list.splice(index, 0, createAction(type, props.node.protocol));
  update({ cleanup_actions: list });
  activeCleanup.value = index;
}

function removeCleanupAt(index: number) {
  const list = cleanupActions(props.node).slice();
  list.splice(index, 1);
  update({ cleanup_actions: list });
  if (activeCleanup.value !== null && activeCleanup.value >= index) {
    activeCleanup.value = activeCleanup.value > 0 ? activeCleanup.value - 1 : null;
  }
}

function moveCleanup(index: number, direction: -1 | 1) {
  const list = cleanupActions(props.node).slice();
  const target = index + direction;
  if (target < 0 || target >= list.length) return;
  [list[index], list[target]] = [list[target], list[index]];
  update({ cleanup_actions: list });
  activeCleanup.value = target;
}

function duplicateCleanupAt(index: number) {
  const list = cleanupActions(props.node).slice();
  const source = list[index];
  if (!source) return;
  list.splice(index + 1, 0, clone(source));
  update({ cleanup_actions: list });
  activeCleanup.value = index + 1;
}

function toggleCleanupDisabled(index: number) {
  const list = cleanupActions(props.node).slice();
  const item = clone(list[index]);
  if (item.disabled === true) delete item.disabled;
  else item.disabled = true;
  list[index] = item;
  update({ cleanup_actions: list });
}
watch(actionCount, (count) => {
  if (activeAction.value !== null && activeAction.value >= count) activeAction.value = null;
});

function toggleAction(index: number) {
  activeAction.value = activeAction.value === index ? null : index;
}

function insertActionAt(index: number, type: string) {
  const actions = [...(props.node.actions || [])];
  actions.splice(index, 0, createAction(type, props.node.protocol));
  update({ actions });
  activeAction.value = index;
}

function duplicateAction(index: number) {
  const actions = [...(props.node.actions || [])];
  const source = actions[index];
  if (!source) return;
  actions.splice(index + 1, 0, clone(source));
  update({ actions });
  activeAction.value = index + 1;
}

function copyCrossScript(index: number) {
  const action = (props.node.actions || [])[index];
  if (!action) return;
  copyActionToClipboard(action, {
    scriptName: props.definition.name, nodeName: props.node.name, protocol: props.node.protocol,
  });
}

function pasteActionAt(index: number) {
  const action = takeClipboardAction();
  if (!action) return;
  const actions = [...(props.node.actions || [])];
  actions.splice(index, 0, action);
  update({ actions });
  activeAction.value = index;
}

function copyWholeNodeCrossScript() {
  copyNodeToClipboard(props.node, { scriptName: props.definition.name, definition: props.definition });
}

/** 屏蔽/恢复单个动作：屏蔽的动作执行时跳过（不执行、不占通讯与超时预算），行内胶囊标出。
 *  流程图编辑器（以及之前的大纲编辑器）的动作行都在这个面板里，⊘ 开关必须在这里。 */
function toggleActionDisabled(index: number) {
  mutate((next) => {
    const action = next.actions![index];
    if (!action) return;
    if (action.disabled === true) delete action.disabled;
    else action.disabled = true;
  });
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
  if (!props.definition.subflows?.[props.currentFlow]) return;
  // setAt 沿路径浅拷贝，不再整树 clone（输入每个字符都会触发一次）
  const next = setAt(props.definition, ["subflows", props.currentFlow, "name"], () => inputValue(event)) as FlowDefinition;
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
      <small>{{ pathText }}</small>
    </div>
    <p v-if="simple" class="pilot-simple-note">简易模式：隐藏节点 ID 等高级项；诊断参数、已修改的超时/重试与动作设置照常显示。切到「专家」可编辑全部项。</p>
    <label class="pilot-field"><span>节点名称</span><input :value="node.name" @input="update({ name: inputValue($event) })"></label>
    <label v-if="!simple" class="pilot-field"><span>节点 ID</span><input :value="node.id" @input="update({ id: inputValue($event) })"></label>
    <label class="pilot-field">
      <span>失败策略</span>
      <select :value="node.on_fail" @change="update({ on_fail: inputValue($event) as 'stop' | 'continue' })">
        <option value="stop">停止后续</option><option value="continue">继续</option>
      </select>
    </label>

    <template v-if="node.type === 'test'">
      <label class="pilot-checkbox pilot-disabled-toggle">
        <input
          type="checkbox"
          :checked="node.disabled === true"
          @change="update({ disabled: ($event.target as HTMLInputElement).checked })"
        >
        屏蔽此项测试（执行时跳过，不计入判定）
      </label>
      <p class="pilot-inspector-note pilot-disabled-note">
        屏蔽后动作不执行、不占用通讯/烧录资源，报告里显示 SKIP；取消勾选即恢复。
      </p>
      <label class="pilot-field">
        <span>通讯协议</span>
        <select :value="node.protocol" @change="onProtocolChange">
          <option v-for="protocol in protocolOptions" :key="protocol" :value="protocol">{{ protocolLabels[protocol] }}</option>
        </select>
      </label>
      <CommItemPicker :protocol="node.protocol || ''" :comm="node.comm" @change="(comm) => update({ comm })" />
      <DiagnosticParamsPicker
        v-if="node.protocol === 'carvera'"
        :value="node.diagnostic_params || []"
        @change="(diagnostic_params) => update({ diagnostic_params })"
      />
      <ChartsConfigEditor :charts="node.charts" @change="(charts) => update({ charts })" />
      <div v-if="showTiming" class="pilot-field-grid">
        <label class="pilot-field"><span>超时 ms</span><NumericInput integer placeholder="5000" :value="node.timeout_ms" @input="update({ timeout_ms: $event === '' ? undefined : $event })" /></label>
        <label class="pilot-field"><span>重试</span><NumericInput integer placeholder="0" :value="node.retries" @input="update({ retries: $event === '' ? undefined : $event })" /></label>
      </div>
      <label class="pilot-checkbox pilot-disabled-toggle">
        <input
          type="checkbox"
          :checked="node.retry_ask === true"
          @change="update({ retry_ask: ($event.target as HTMLInputElement).checked })"
        >
        失败后询问是否重测（弹窗让操作员决定）
      </label>
      <p class="pilot-inspector-note pilot-disabled-note">
        断言/执行失败时弹窗询问操作员：重测=整项从第一个动作重跑（次数不限），不重测=按失败收场走「失败策略」；勾选后自动重试不再生效。老化流程不支持。
      </p>
      <div class="pilot-inspector-section">
        <div class="pilot-section-title"><strong>执行动作</strong><span>点标题展开字段 · 行间 ＋ 可插入</span></div>
        <div v-if="!(node.actions || []).length" class="pilot-action-empty">还没有动作，点下方按钮添加。</div>
        <template v-for="(action, index) in node.actions || []" :key="index">
          <div class="pilot-action-insert">
            <TypeAdder :options="actionLabels" label="＋" compact title="在此插入动作" @add="(type) => insertActionAt(index, type)" />
            <ClipboardPasteButton kind="action" compact :target-protocol="node.protocol" @paste="pasteActionAt(index)" />
          </div>
          <div class="pilot-action-editor" :class="{ expanded: activeAction === index, masked: action.disabled === true }">
            <div class="pilot-action-toolbar" :title="activeAction === index ? '收起字段' : '展开字段'" @click="toggleAction(index)">
              <span class="pilot-action-summary">
                <i>{{ index + 1 }}</i>
                <span class="pilot-action-caret">{{ activeAction === index ? "▾" : "▸" }}</span>
                <strong>{{ actionTitle(action) }}</strong>
                <small>{{ actionSummary(action) }}</small>
                <span v-if="action.disabled === true" class="pilot-action-masked-chip" title="执行时跳过这个动作；点右侧 ⊘ 恢复">已屏蔽</span>
              </span>
              <div @click.stop>
                <button type="button" class="pilot-action-mask" :class="{ on: action.disabled === true }" :title="action.disabled === true ? '恢复执行这个动作' : '屏蔽这个动作（执行时跳过）'" @click="toggleActionDisabled(index)">⊘</button>
                <button type="button" title="上移动作" :disabled="index === 0" @click="moveAction(index, -1)">↑</button>
                <button type="button" title="下移动作" :disabled="index === node.actions!.length - 1" @click="moveAction(index, 1)">↓</button>
                <button type="button" title="在本项内复制副本" @click="duplicateAction(index)">⧉</button>
                <button type="button" class="action-clip-copy-btn" title="复制到其他脚本（复制后打开任意脚本粘贴）" aria-label="复制到其他脚本" @click="copyCrossScript(index)">
                  <svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true" style="vertical-align: -1px"><rect x="5" y="5" width="8" height="8" rx="1.5"/><path d="M11 5V3.5A1.5 1.5 0 0 0 9.5 2h-6A1.5 1.5 0 0 0 2 3.5v6A1.5 1.5 0 0 0 3.5 11H5"/></svg>
                </button>
                <button type="button" title="删除动作" @click="removeActionAt(index)">×</button>
              </div>
            </div>
            <ActionFields v-if="activeAction === index" :action="action" :protocol="node.protocol" :comm="node.comm" :simple="simple" @change="(updated) => mutate((next) => { next.actions![index] = updated; })" />
          </div>
        </template>
        <div class="pilot-action-insert end">
          <TypeAdder :options="actionLabels" label="＋ 添加动作" @add="(type) => insertActionAt((node.actions || []).length, type)" />
          <ClipboardPasteButton kind="action" :target-protocol="node.protocol" @paste="pasteActionAt((node.actions || []).length)" />
        </div>
        <p class="pilot-inspector-note">先采集数据，再添加断言。动作结果用变量连接，无需手工编写编码或执行代码。</p>
      </div>

      <div class="pilot-inspector-section">
        <div class="pilot-section-title"><strong>收尾清理动作</strong><span>通过/失败/重测/终止都会执行</span></div>
        <p class="pilot-inspector-note">
          每次尝试结束（含终止测试、调试中止、点重测、断言失败与超时）都会自动执行这里的动作，如关探针激光 M832、停止无线激光补发 M494.2。
          清理期间忽略中止标记、单条最长 10 秒且单条失败不影响后续清理；不支持交互弹窗动作。
        </p>
        <div v-if="!(node.cleanup_actions || []).length" class="pilot-action-empty">未配置收尾清理动作（按需添加关灯/停补发指令）。</div>
        <template v-for="(action, index) in cleanupActions(node)" :key="`cleanup-${index}`">
          <div class="pilot-action-editor" :class="{ expanded: activeCleanup === index, masked: action.disabled === true }">
            <div class="pilot-action-toolbar" @click="activeCleanup = activeCleanup === index ? null : index">
              <span class="pilot-action-summary">
                <i>{{ index + 1 }}</i>
                <strong>{{ actionTitle(action) }}</strong>
                <small>{{ actionSummary(action) }}</small>
              </span>
              <div @click.stop>
                <button type="button" title="屏蔽/恢复" @click="toggleCleanupDisabled(index)">⊘</button>
                <button type="button" title="上移" :disabled="index === 0" @click="moveCleanup(index, -1)">↑</button>
                <button type="button" title="下移" :disabled="index === cleanupActions(node).length - 1" @click="moveCleanup(index, 1)">↓</button>
                <button type="button" title="复制" @click="duplicateCleanupAt(index)">⧉</button>
                <button type="button" title="删除" @click="removeCleanupAt(index)">×</button>
              </div>
            </div>
            <ActionFields v-if="activeCleanup === index" :action="action" :protocol="node.protocol" :comm="node.comm" :simple="simple" @change="(updated) => { const list = cleanupActions(node).slice(); list[index] = updated; update({ cleanup_actions: list }); }" />
          </div>
        </template>
        <div class="pilot-action-insert end">
          <TypeAdder :options="cleanupActionLabels" label="＋ 添加收尾清理动作" @add="(type) => insertCleanupAt(cleanupActions(node).length, type)" />
        </div>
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
      <label class="pilot-field"><span>最大并行工作线程</span><NumericInput integer placeholder="2" :value="node.max_workers" @input="update({ max_workers: $event === '' ? undefined : $event })" /></label>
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
          <label v-if="showBranchId(branch)" class="pilot-field"><span>分支 ID</span><input :value="branch.id" @input="mutate((next) => { next.branches![index].id = inputValue($event); })"></label>
          <small v-if="showBranchId(branch)">{{ branch.steps.length }} 个节点 · 输出路径 <code>${branches.{{ branch.id }}.变量名}</code></small>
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
      <label v-if="node.mode === 'count'" class="pilot-field"><span>循环次数</span><NumericInput integer placeholder="1" :value="node.count" @input="update({ count: $event === '' ? undefined : $event })" /></label>
      <AssertionFields v-else :value="node.condition!" @change="(condition) => update({ condition })" />
      <label v-if="showMaxIterations" class="pilot-field"><span>最大迭代次数</span><NumericInput integer placeholder="20" :value="node.max_iterations" @input="update({ max_iterations: $event === '' ? undefined : $event })" /></label>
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
      <button type="button" class="pilot-secondary-button" :disabled="!node.subflow || !definition.subflows?.[node.subflow]" @click="emit('editSubflow', node.subflow!)">编辑此子任务</button>
      <label v-if="showSubflowInputs" class="pilot-field">
        <span>输入变量 JSON</span>
        <JsonField :value="node.inputs || {}" @change="(inputs) => update({ inputs: inputs as Record<string, unknown> })" />
      </label>
      <p class="pilot-inspector-note">输入可使用 ${sn} 等父流程变量；输出通过 <code>${subflows.{{ node.id }}.变量名}</code> 访问。子任务使用独立变量作用域。</p>
    </template>

    <label v-if="currentFlow !== 'main' && definition.subflows?.[currentFlow]" class="pilot-field">
      <span>当前子任务显示名称</span>
      <input :value="definition.subflows?.[currentFlow]?.name" @input="onSubflowNameInput">
    </label>
    <button type="button" class="pilot-duplicate-button node-copy-cross" @click="copyWholeNodeCrossScript">复制整个节点到其他脚本（含配置、动作与分支）</button>
    <button type="button" class="pilot-duplicate-button" @click="emit('duplicate')">在本流程内复制此节点（含分支内容）</button>
    <button type="button" class="pilot-delete-button" @click="emit('delete')">删除此节点</button>
  </div>
</template>

<style>
/* 详情面板及其内部动作/断言/帧编辑器的公共样式。
   不 scoped：ActionFields 等子组件渲染在各自组件树里，pilot-* 前缀避免与页面样式冲突
   （原挂在画布 FlowEditor 的全局样式块里，画布移除后迁到这里）。 */
.pilot-inspector-content { min-width: 0; max-width: 100%; box-sizing: border-box; container-type: inline-size; }
.pilot-inspector-title { padding-bottom: 12px; margin-bottom: 13px; border-bottom: 1px solid var(--border); }
.pilot-inspector-title > span { display: inline-block; margin-bottom: 6px; padding: 3px 7px; border-radius: 4px; color: var(--primary-strong); background: var(--primary-soft); font-size: 10px; font-weight: 700; }
.pilot-inspector-title strong { display: block; font-size: 13.5px; }
.pilot-inspector-title small { display: block; margin-top: 4px; color: var(--text-3); font: 10px var(--mono); overflow-wrap: anywhere; }
.pilot-simple-note { margin: 0 0 12px; padding: 8px 10px; border: 1px dashed var(--border-strong); border-radius: 6px; color: var(--text-3); background: var(--surface-2); font-size: 10.5px; line-height: 1.6; }
.pilot-field { display: block; margin-bottom: 10px; min-width: 0; }
.pilot-field > span { display: block; margin-bottom: 4px; color: var(--text-2); font-size: 11.5px; font-weight: 600; overflow-wrap: anywhere; }
.pilot-field input, .pilot-field select, .pilot-field textarea, .pilot-branch-editor input { width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; font-size: 12.5px; background: var(--surface-2); color: var(--text); outline: none; }
.pilot-field input:focus, .pilot-field select:focus, .pilot-field textarea:focus { border-color: var(--primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--primary) 18%, transparent); }
.pilot-field textarea { font-family: var(--mono); font-size: 12px; line-height: 1.5; }
.pilot-field textarea.invalid, .pilot-field input.invalid { border-color: var(--fail); background: var(--fail-soft); }
/* 变量下拉：输入框右侧浮一个「＋变量」，不占纵向空间；文本框留出按钮宽度 */
.pilot-token-wrap { position: relative; display: block; }
.pilot-token-wrap > input, .pilot-token-wrap > textarea { padding-right: 68px; }
.pilot-token-wrap > .variable-picker-trigger { position: absolute; right: 4px; top: 4px; z-index: 1; }
.pilot-token-wrap > textarea + .variable-picker-trigger { top: 4px; }
.pilot-field-hint { display: block; margin-top: 4px; color: var(--text-3); font-size: 10.5px; font-weight: 400; line-height: 1.5; }
.pilot-field-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; min-width: 0; }
@media (max-width: 700px) { .pilot-field-grid { grid-template-columns: minmax(0, 1fr); } }
@container (max-width: 280px) { .pilot-field-grid { grid-template-columns: minmax(0, 1fr); } }
.pilot-inspector-section { padding-top: 12px; margin-top: 13px; border-top: 1px dashed var(--border); }
.pilot-inspector-section > strong { display: block; margin-bottom: 10px; font-size: 12px; }
.pilot-secondary-button { display: inline-block; margin: 0 5px 7px 0; padding: 6px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface-2); font-size: 11.5px; }
.pilot-secondary-button:hover { background: var(--primary-soft); border-color: var(--primary); }
.pilot-secondary-button.danger { color: var(--fail); border-color: rgba(248, 113, 113, .4); }
.pilot-delete-button { width: 100%; margin-top: 16px; padding: 8px; border: 1px solid rgba(248, 113, 113, .4); border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11.5px; }
.pilot-duplicate-button { width: 100%; margin-top: 12px; padding: 8px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface-2); font-size: 11.5px; }
.pilot-duplicate-button:hover { background: var(--primary-soft); }
.pilot-action-editor { margin-bottom: 9px; padding: 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); }
.pilot-action-editor.expanded { background: var(--surface-2); }
.pilot-action-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 9px; cursor: pointer; }
.pilot-action-editor:not(.expanded) .pilot-action-toolbar { margin-bottom: 0; }
.pilot-action-toolbar > span { display: flex; align-items: center; gap: 7px; min-width: 0; font-size: 12px; font-weight: 700; }
.pilot-action-toolbar > span i { flex: none; display: grid; place-items: center; width: 19px; height: 19px; border-radius: 5px; color: var(--primary-strong); background: var(--primary-soft); font-size: 10.5px; font-style: normal; }
.pilot-action-caret { flex: none; color: var(--text-3); font-size: 9px; }
.pilot-action-summary strong { flex: none; font-size: 12px; }
.pilot-action-summary small { min-width: 0; overflow: hidden; color: var(--text-3); font-size: 10.5px; font-weight: 400; text-overflow: ellipsis; white-space: nowrap; }
/* 已屏蔽的动作：摘要划线淡化 + 胶囊；⊘ 保持高亮，一眼看得出再点一下就恢复 */
.pilot-action-editor.masked .pilot-action-summary strong,
.pilot-action-editor.masked .pilot-action-summary small { opacity: .55; text-decoration: line-through; }
.pilot-action-masked-chip { flex: none; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
.pilot-action-toolbar button.pilot-action-mask.on { border-color: rgba(245, 192, 68, .5); color: var(--warning); background: var(--warning-soft); }
/* 动作之间的插入线：3px 细条，＋ 浮在边界上，悬停相邻卡片时出现 */
.pilot-action-insert { position: relative; z-index: 2; height: 3px; }
.pilot-action-insert.end { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; height: auto; padding: 6px 0 2px 14px; }
.pilot-action-insert > .flow-clip-paste.compact { position: absolute; left: 34px; top: -5px; z-index: 3; opacity: 0; pointer-events: none; transition: opacity .12s; }
.pilot-action-editor:hover + .pilot-action-insert > .flow-clip-paste.compact,
.pilot-action-insert:hover > .flow-clip-paste.compact,
.pilot-action-insert:focus-within > .flow-clip-paste.compact { opacity: 1; pointer-events: auto; }
.pilot-action-insert:not(.end) > .type-adder { position: absolute; left: 14px; top: -4px; opacity: 0; pointer-events: none; }
.pilot-action-insert:not(.end)::before { content: ""; position: absolute; left: 32px; right: 2px; top: 1px; height: 1px; background: var(--border); opacity: .3; }
.pilot-action-editor:hover + .pilot-action-insert > .type-adder,
.pilot-action-insert:hover > .type-adder { opacity: 1; pointer-events: auto; }
.pilot-action-insert:hover::before { background: var(--primary); opacity: 1; }
.pilot-action-empty { padding: 6px 8px; color: var(--text-3); font-size: 11px; }
.pilot-action-toolbar > div { flex: none; white-space: nowrap; }
.pilot-action-toolbar button { width: 23px; height: 23px; margin-left: 3px; padding: 0; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-3); color: var(--text-2); }
.pilot-action-toolbar button:disabled { opacity: .3; }
.pilot-section-title { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 8px; margin-bottom: 10px; min-width: 0; }
.pilot-section-title strong { font-size: 12px; }
.pilot-section-title span { color: var(--text-3); font-size: 10.5px; overflow-wrap: anywhere; }
.pilot-nested-adder { display: flex; align-items: center; gap: 6px; margin: 7px 0; }
.pilot-nested-adder select { flex: 1; min-width: 0; padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 6px; font-size: 11.5px; background: var(--surface-2); color: var(--text); }
.pilot-nested-adder .pilot-secondary-button { flex: 0 0 auto; margin: 0; }
.pilot-branch-editor { margin-bottom: 8px; padding: 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); }
.pilot-branch-editor small { display: block; margin: 6px 0; color: var(--text-3); font-size: 10.5px; }
.pilot-branch-editor > small code { font-size: 10px; overflow-wrap: anywhere; }
.pilot-branch-order { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
.pilot-branch-order > strong { font-size: 11.5px; }
.pilot-branch-order button { width: 25px; height: 24px; margin-left: 4px; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-3); color: var(--text-2); }
.pilot-control-branch { margin-bottom: 8px; padding: 9px; border: 1px solid var(--border); border-left: 3px solid var(--pass); border-radius: 7px; background: var(--surface-2); }
.pilot-control-branch.false { border-left-color: var(--warning); }
.pilot-control-branch > div { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 5px; }
.pilot-control-branch strong { font-size: 11.5px; }
.pilot-control-branch span { color: var(--text-3); font-size: 10.5px; }
.pilot-checkbox { display: flex; align-items: center; gap: 7px; margin: 12px 0; color: var(--text-2); font-size: 12px; }
.pilot-checkbox input { width: 15px; height: 15px; accent-color: var(--primary); }
/* 屏蔽开关：虚线框强调“这是流程级开关”，勾选后该项执行时跳过 */
.pilot-disabled-toggle { margin: 2px 0 7px; padding: 8px 9px; border: 1px dashed var(--border-strong); border-radius: 6px; background: var(--surface-3); cursor: pointer; }
.pilot-disabled-toggle input { accent-color: var(--warning); }
.pilot-disabled-note { margin-bottom: 10px; }
.pilot-inspector-note { padding: 9px; color: var(--text-2); background: var(--surface-3); border-radius: 6px; font-size: 10.5px; line-height: 1.6; overflow-wrap: anywhere; }
.pilot-inspector-note code { font-size: 10px; }
.local-pick-wrap { display: flex; gap: 6px; }
.local-pick-wrap input { flex: 1; min-width: 0; }
.local-pick-btn { flex: none; margin: 0; white-space: nowrap; }
</style>
