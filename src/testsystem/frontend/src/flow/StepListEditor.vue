<script setup lang="ts">
/**
 * 步骤列表编辑模式：以卡片列表逐条编辑测试项与动作。
 * v1 步骤式流程全部步骤都是测试项；v2 控制流也允许用列表看顶层节点：
 * 测试项照常展开编辑，控制节点（条件/并行/循环/子任务）显示摘要并引导到大纲编辑。
 * 任意位置都能插入任意节点类型（「＋ / ▾」插入线或上方「＋ 添加节点」菜单，含并行执行）；
 * v1 引入控制节点时自动升级为 v2，普通测试项编辑仍保持 v1（可单步调试）。
 * 每行默认只显示摘要（序号 / 名称 / 协议 / 动作数），点开就地编辑字段与动作——
 * 长流程先看全貌，需要时再展开；「展开全部 / 收起全部」一次控制。
 * 与大纲、JSON 共享同一份草稿，所有编辑为不可变更新。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { protocolLabel, protocolLabels, protocolTypes } from "../lib/constants";
import { actionLabels, nodeLabels } from "./types";
import type { Action, FlowNode, NodeType } from "./types";
import { clone, createAction, duplicateFlowNode, insertActionAt, insertNode, insertNodeCopy, moveStep, prepareNodeForInsert, removeAction, removeStep, updateNode } from "./model";
import ActionFields from "./ActionFields.vue";
import NumericInput from "../components/NumericInput.vue";
import CommItemPicker from "./CommItemPicker.vue";
import DiagnosticParamsPicker from "./DiagnosticParamsPicker.vue";
import TypeAdder from "./TypeAdder.vue";
import ClipboardPasteButton from "./ClipboardPasteButton.vue";
import { flowClipboard, copyActionToClipboard, copyNodeToClipboard, takeClipboardAction } from "./clipboard";
import { actionTitle, actionSummary } from "./actionText";
import { DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS } from "../lib/deviceDiagnostics";

const props = defineProps<{ draft: any; flowKey?: number | null }>();
const emit = defineEmits<{ change: [draft: any]; openOutline: [] }>();

const steps = computed<any[]>(() => props.draft?.steps || []);
const protocolOptions = protocolTypes;
const isV1 = computed(() => Number(props.draft?.schema_version || 1) === 1);

/** 节点类型：v1 步骤没有 type 字段，按测试项处理。 */
function nodeTypeOf(step: any): NodeType {
  return (step?.type || "test") as NodeType;
}

function isTestNode(step: any): boolean {
  return nodeTypeOf(step) === "test";
}

/** 控制节点的一行摘要（测试项详情在大纲/Inspector 里编辑，这里只提示结构）。 */
function controlSummary(step: any): string {
  switch (nodeTypeOf(step)) {
    case "condition":
      return `TRUE ${(step.then || []).length} · FALSE ${(step.else || []).length}`;
    case "parallel":
      return `${(step.branches || []).length} 路并行`;
    case "loop":
      return step.mode === "count" ? `固定 ${step.count} 次` : `WHILE · 上限 ${step.max_iterations}`;
    case "subflow":
      return `调用 ${step.subflow || "?"}`;
    default:
      return "";
  }
}

/** 可以展开编辑的测试项下标：控制节点没有卡片表单，展开全部时跳过。 */
const expandableIndexes = computed(() =>
  steps.value.reduce<number[]>((indexes, step, index) => {
    if (isTestNode(step)) indexes.push(index);
    return indexes;
  }, []),
);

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

const canExpand = computed(() => expandableIndexes.value.length > 0);

/** 控制节点没有列表内表单：点击行直接切到大纲继续编辑。 */
function openOutline() {
  emit("openOutline");
}

/** 在指定位置插入任意类型节点：测试项展开编辑，控制节点（并行/条件/循环/子任务）引导到大纲。 */
function addNodeAt(index: number, type: NodeType) {
  const { base, node } = prepareNodeForInsert(props.draft, type);
  const sequence = base.steps || [];
  const at = Math.min(Math.max(index, 0), sequence.length);
  emit("change", insertNode(base, ["steps"], at, node));
  expanded.value = type === "test" ? new Set([at]) : new Set();
  activeAction.value = null;
}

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
  const targets = expandableIndexes.value;
  const next = new Set(expanded.value);
  let cursor = 0;
  const grow = () => {
    expandFrame = 0;
    const end = Math.min(cursor + 4, targets.length);
    for (; cursor < end; cursor += 1) next.add(targets[cursor]);
    expanded.value = new Set(next);
    if (cursor < targets.length) expandFrame = requestAnimationFrame(grow);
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

/** 屏蔽/恢复单个动作：屏蔽的动作执行时跳过（不执行、不占通讯与超时预算），行内胶囊标出。 */
function toggleActionDisabled(si: number, ai: number) {
  const action = props.draft.steps?.[si]?.actions?.[ai];
  if (!action) return;
  const next = clone(action);
  if (next.disabled === true) delete next.disabled;
  else next.disabled = true;
  updateAction(si, ai, next);
}

function addAction(si: number, type: string) {
  const protocol = props.draft.steps?.[si]?.protocol;
  const index = (props.draft.steps?.[si]?.actions || []).length;
  addActionAt(si, index, type, protocol);
}

/** 在动作序列的指定位置插入动作（动作之间的插入线用）。 */
function addActionAt(si: number, ai: number, type: string, protocol?: string) {
  const currentProtocol = protocol ?? props.draft.steps?.[si]?.protocol;
  emit("change", insertActionAt(props.draft, ["steps", si], createAction(type, currentProtocol), ai));
  activeAction.value = { step: si, action: ai };
}

/** 复制动作到原动作下方，并直接展开副本。 */
function duplicateActionAt(si: number, ai: number) {
  const action = props.draft.steps?.[si]?.actions?.[ai];
  if (!action) return;
  emit("change", insertActionAt(props.draft, ["steps", si], clone(action), ai + 1));
  activeAction.value = { step: si, action: ai + 1 };
}

/** 复制动作到跨脚本剪贴板：不改动本流程，切到任意脚本后粘贴。 */
function copyCrossScript(si: number, ai: number) {
  const step = props.draft.steps?.[si];
  const action = step?.actions?.[ai];
  if (!action) return;
  copyActionToClipboard(action, {
    scriptName: props.draft?.name, nodeName: step.name, protocol: step.protocol,
  });
}

function pasteActionAt(si: number, ai: number, action: Action) {
  emit("change", insertActionAt(props.draft, ["steps", si], action, ai));
  activeAction.value = { step: si, action: ai };
}

function pasteActionFromClipboard(si: number, ai: number) {
  const action = takeClipboardAction();
  if (action) pasteActionAt(si, ai, action);
}

/** 复制整个步骤 / 顶层节点（含协议、通讯项、全部动作与配置）到其他脚本。 */
function copyStepCrossScript(si: number) {
  const step = steps.value[si];
  if (!step) return;
  copyNodeToClipboard(step, { scriptName: props.draft?.name, definition: props.draft });
}

function pasteStepAtIndex(index: number) {
  const item = flowClipboard.value;
  if (!item || item.kind !== "node" || !item.node) return;
  const next = insertNodeCopy(props.draft, ["steps"], index, item.node, item.subflows || {});
  emit("change", next);
  const insertedIndex = Math.min(Math.max(index, 0), (next.steps || []).length - 1);
  expanded.value = new Set(insertedIndex >= 0 ? [insertedIndex] : []);
  activeAction.value = null;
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

/** 在指定位置插入一个测试项并展开它（步骤卡片之间的插入线用）。 */
function insertStepAt(index: number) {
  addNodeAt(index, "test");
}

/** 复制节点（容器节点连分支一起递归复制），插到原节点下方并展开。 */
function duplicateStep(si: number) {
  const step = steps.value[si];
  if (!step) return;
  emit("change", insertNode(props.draft, ["steps"], si + 1, duplicateFlowNode(step)));
  expanded.value = new Set([si + 1]);
  activeAction.value = null;
}

onBeforeUnmount(stopExpand);

function actionsOf(step: any): any[] {
  return step.actions || [];
}

const DIAG_TOTAL = DIAG_CONTROLS.length + DIAG_MONITORS.length + DIAG_INFOS.length;

/** 步骤摘要里的诊断弹窗配置提示：没配返回空（保持原摘要），配了显示「整个」或「N 项」。 */
function diagSummary(step: any): string {
  const count = Array.isArray(step.diagnostic_params) ? step.diagnostic_params.length : 0;
  if (!count) return "";
  return count >= DIAG_TOTAL ? "整个诊断" : `诊断 ${count} 项`;
}
</script>

<template>
  <div class="steps-container">
    <div class="steps-toolbar">
      <TypeAdder
        :options="nodeLabels"
        label="＋ 添加节点"
        title="添加测试项、条件判断、并行执行、循环或子任务"
        @add="(type) => addNodeAt(steps.length, type as NodeType)"
      />
      <span
        class="steps-info"
        :title="isV1 ? '步骤式流程按顺序执行；点击一行展开字段与动作；添加条件/并行/循环等控制节点会升级为 v2 控制流' : 'v2 控制流：这里编辑顶层测试项；并行/条件/循环的结构在「大纲」模式编辑'"
      >ⓘ</span>
      <div class="steps-toolbar-right">
        <ClipboardPasteButton kind="node" label="粘贴步骤/节点" @paste="pasteStepAtIndex(steps.length)" />
        <button type="button" class="step-link" :disabled="!canExpand" title="展开全部步骤" @click="expandAll">展开</button>
        <button type="button" class="step-link" :disabled="!expanded.size" title="收起全部步骤" @click="collapseAll">收起</button>
      </div>
    </div>

    <div class="steps-list">
      <template v-for="(step, si) in steps" :key="`step-${si}`">
        <!-- 步骤间插入线：＋ 插入测试项，▾ 选择任意节点类型（含并行/条件/循环/子任务） -->
        <div v-if="si === 0" class="step-insert">
          <button type="button" title="在此插入测试项" @click="insertStepAt(0)">＋</button>
          <TypeAdder
            :options="nodeLabels"
            label="▾"
            compact
            title="选择节点类型并插入（含并行/条件/循环/子任务）"
            @add="(type) => addNodeAt(0, type as NodeType)"
          />
          <ClipboardPasteButton kind="node" compact label="粘贴" @paste="pasteStepAtIndex(0)" />
          <span class="step-insert-line" />
        </div>
        <section
          v-memo="[step, expanded.has(si), editingActionOf(si), si, steps.length, flowClipboard?.copiedAt]"
          class="step-item"
          :class="{ open: expanded.has(si) && isTestNode(step), control: !isTestNode(step), 'disabled-node': isTestNode(step) && step.disabled }"
        >
        <div class="step-summary" @click="isTestNode(step) ? toggle(si) : openOutline()">
          <button
            v-if="isTestNode(step)"
            type="button"
            class="step-caret"
            :title="expanded.has(si) ? '收起' : '展开编辑'"
            @click.stop="toggle(si)"
          >{{ expanded.has(si) ? "▾" : "▸" }}</button>
          <span v-else class="step-caret step-caret-leaf" title="控制节点在大纲模式编辑（点击切到大纲）">◆</span>
          <span class="step-number">{{ si + 1 }}</span>
          <strong>{{ step.name || "（未命名）" }}</strong>
          <span v-if="isTestNode(step) && step.disabled" class="step-disabled-chip" title="执行时跳过此项；展开后可取消屏蔽">已屏蔽</span>
          <span v-if="!isTestNode(step)" class="step-type-chip">{{ nodeLabels[nodeTypeOf(step)] }}</span>
          <span v-if="isTestNode(step)" class="step-meta">{{ protocolLabel(step.protocol) }} · {{ actionsOf(step).length }} 动作</span>
          <span v-if="isTestNode(step) && step.protocol === 'carvera' && step.diagnostic_params?.length" class="step-diag-chip" title="人工弹窗只显示并醒目高亮所勾选的设备诊断参数">{{ diagSummary(step) }}</span>
          <span v-else-if="!isTestNode(step)" class="step-meta control-summary">{{ controlSummary(step) }} · 在大纲编辑</span>
          <div class="step-order" @click.stop>
            <button type="button" title="上移" :disabled="si === 0" @click="move(si, -1)">↑</button>
            <button type="button" title="下移" :disabled="si === steps.length - 1" @click="move(si, 1)">↓</button>
            <button type="button" title="在本流程内复制节点（含分支内容）" @click="duplicateStep(si)">⧉</button>
            <button type="button" class="node-copy-cross" title="复制整个步骤/节点到其他脚本" aria-label="复制整个步骤/节点到其他脚本" @click="copyStepCrossScript(si)">
              <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="1.5" y="3" width="8" height="10" rx="1.5"/><path d="M12 8h2.5M12.5 6l2 2-2 2"/></svg>
            </button>
            <button type="button" class="danger" title="删除节点" @click="removeStepAt(si)">×</button>
          </div>
        </div>

        <div v-if="isTestNode(step) && expanded.has(si)" class="step-body">
          <div class="step-fields">
            <div class="field"><label>步骤 ID</label><input :value="step.id" @input="updateStepField(si, 'id', inputValue($event))"></div>
            <div class="field"><label>测试项名称</label><input :value="step.name" @input="updateStepField(si, 'name', inputValue($event))"></div>
            <div class="field">
              <label>通讯协议</label>
              <select :value="step.protocol" @change="onProtocolChange(si, $event)">
                <option v-for="protocol in protocolOptions" :key="protocol" :value="protocol">{{ protocolLabels[protocol] }}</option>
              </select>
            </div>
            <div class="field"><label>超时 ms</label><NumericInput integer placeholder="5000" :value="step.timeout_ms" @input="updateStepField(si, 'timeout_ms', $event === '' ? undefined : $event)" /></div>
            <div class="field"><label>失败重试</label><NumericInput integer placeholder="0" :value="step.retries" @input="updateStepField(si, 'retries', $event === '' ? undefined : $event)" /></div>
            <div class="field">
              <label>失败策略</label>
              <select :value="step.on_fail" @change="updateStepField(si, 'on_fail', inputValue($event))">
                <option value="stop">停止后续</option><option value="continue">继续测试</option>
              </select>
            </div>
          </div>
          <label class="step-disabled-row" title="断言/执行失败时弹窗让操作员决定：重测=整项从头重跑且次数不限，不重测=按失败收场；勾选后自动重试不再生效，老化流程不支持">
            <input
              type="checkbox"
              :checked="step.retry_ask === true"
              @change="updateStepField(si, 'retry_ask', ($event.target as HTMLInputElement).checked)"
            >
            失败后询问是否重测（弹窗由操作员决定是否重跑整项）
          </label>
          <label class="step-disabled-row" title="执行时跳过此项、不占用通讯/烧录资源，报告显示 SKIP">
            <input
              type="checkbox"
              :checked="step.disabled === true"
              @change="updateStepField(si, 'disabled', ($event.target as HTMLInputElement).checked)"
            >
            屏蔽此项（执行时跳过，报告显示 SKIP）
          </label>
          <div class="step-comm">
            <CommItemPicker :protocol="step.protocol" :comm="step.comm" @change="(comm) => updateStepField(si, 'comm', comm)" />
          </div>
          <div v-if="step.protocol === 'carvera'" class="step-diagnostics">
            <DiagnosticParamsPicker
              :value="step.diagnostic_params || []"
              @change="(value) => updateStepField(si, 'diagnostic_params', value)"
            />
          </div>
          <div class="actions-label"><strong>执行动作（依次执行）</strong><span>{{ actionsOf(step).length }} 个</span></div>
          <div class="action-list">
            <template v-for="(action, ai) in actionsOf(step)" :key="ai">
              <div class="action-insert">
                <TypeAdder :options="actionLabels" label="＋" compact title="在此插入动作" @add="(type) => addActionAt(si, ai, type)" />
                <ClipboardPasteButton kind="action" compact :target-protocol="step.protocol" @paste="pasteActionFromClipboard(si, ai)" />
              </div>
              <div class="action-row" :class="{ editing: isEditing(si, ai) }">
                <div class="action-summary-row" :class="{ masked: action.disabled === true }" :title="isEditing(si, ai) ? '收起编辑' : '点击编辑这个动作'" @click="activateAction(si, ai)">
                  <span class="action-index">{{ ai + 1 }}</span>
                  <span class="action-type">{{ actionTitle(action) }}</span>
                  <span class="action-text">{{ actionSummary(action) }}</span>
                  <span v-if="action.disabled === true" class="action-disabled-chip" title="执行时跳过这个动作；点右侧 ⊘ 恢复">已屏蔽</span>
                  <button type="button" class="action-duplicate" :title="action.disabled === true ? '恢复执行这个动作' : '屏蔽这个动作（执行时跳过）'" @click.stop="toggleActionDisabled(si, ai)">⊘</button>
                  <button type="button" class="action-duplicate" title="在本项内复制动作" @click.stop="duplicateActionAt(si, ai)">⧉</button>
                  <button type="button" class="action-duplicate action-copy-cross" title="复制到其他脚本（复制后打开任意脚本粘贴）" aria-label="复制到其他脚本" @click.stop="copyCrossScript(si, ai)">
                    <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="5" y="5" width="8" height="8" rx="1.5"/><path d="M11 5V3.5A1.5 1.5 0 0 0 9.5 2h-6A1.5 1.5 0 0 0 2 3.5v6A1.5 1.5 0 0 0 3.5 11H5"/></svg>
                  </button>
                  <button type="button" class="action-delete" title="删除动作" @click.stop="removeActionAt(si, ai)">×</button>
                </div>
                <div v-if="isEditing(si, ai)" class="action-editor">
                  <ActionFields :action="action" :protocol="step.protocol" :comm="step.comm" @change="(updated) => updateAction(si, ai, updated)" />
                </div>
              </div>
            </template>
            <div class="action-tail-bar">
              <TypeAdder :options="actionLabels" label="＋ 添加动作" @add="(type) => addAction(si, type)" />
              <ClipboardPasteButton kind="action" :target-protocol="step.protocol" @paste="pasteActionFromClipboard(si, actionsOf(step).length)" />
            </div>
          </div>
        </div>
        </section>
        <div class="step-insert">
          <button type="button" title="在此插入测试项" @click="insertStepAt(si + 1)">＋</button>
          <TypeAdder
            :options="nodeLabels"
            label="▾"
            compact
            title="选择节点类型并插入（含并行/条件/循环/子任务）"
            @add="(type) => addNodeAt(si + 1, type as NodeType)"
          />
          <ClipboardPasteButton kind="node" compact label="粘贴" @paste="pasteStepAtIndex(si + 1)" />
          <span class="step-insert-line" />
        </div>
      </template>

      <div v-if="!steps.length" class="steps-empty">尚无节点，点上方「＋ 添加节点」开始。</div>
    </div>
  </div>
</template>

<style scoped>
/* 步骤列表：工具条 + 可折叠的步骤行（展开后在该行内编辑字段与动作） */
.steps-container { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.steps-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 6px; padding: 7px 10px; border-bottom: 1px solid var(--border); background: var(--surface); }
.steps-toolbar :deep(.type-adder-trigger) { padding: 5px 10px; font-size: 11.5px; }
.steps-info { display: inline-grid; place-items: center; width: 20px; height: 20px; border-radius: 50%; color: var(--text-3); font-size: 11px; cursor: help; }
.steps-info:hover { color: var(--text-2); background: var(--surface-3); }
.steps-toolbar-right { display: flex; align-items: center; gap: 2px; margin-left: auto; }
.step-add { padding: 5px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface); font-size: 11.5px; }
.step-add:hover { border-color: var(--primary); background: var(--primary-soft); }
.step-link { padding: 4px 8px; border: 1px solid transparent; border-radius: 6px; color: var(--text-2); background: transparent; font-size: 11.5px; }
.step-link:hover { color: var(--primary-strong); background: var(--primary-soft); }
.step-link:disabled { opacity: .35; pointer-events: none; }

.steps-list { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 12px 24px; }
/* 步骤卡片之间的插入线：3px 细条，＋ 浮在边界上，悬停相邻卡片时出现 */
.step-insert { position: relative; z-index: 2; height: 3px; }
.step-insert > button { position: absolute; left: 24px; top: -5px; opacity: 0; pointer-events: none; flex: none; display: grid; place-items: center; width: 14px; height: 14px; padding: 0; border: 1px solid var(--border-strong); border-radius: 50%; background: var(--surface); color: var(--text-3); font-size: 10px; line-height: 1; }
.step-insert :deep(.type-adder) { position: absolute; left: 40px; top: -5px; opacity: 0; pointer-events: none; }
.step-insert-line { position: absolute; left: 58px; right: 6px; top: 1px; height: 1px; background: var(--border); opacity: .3; }
.step-item:hover + .step-insert > button,
.step-item:hover + .step-insert :deep(.type-adder),
.step-insert:hover > button,
.step-insert:hover :deep(.type-adder) { opacity: 1; pointer-events: auto; }
.step-item:hover + .step-insert .step-insert-line,
.step-insert:hover .step-insert-line { background: var(--primary); opacity: 1; }
.step-insert button:hover { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); }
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
/* 控制节点（v2）：没有展开表单，用小菱形提示“这行要去大纲编辑” */
.step-caret-leaf { color: var(--text-3); text-align: center; cursor: pointer; }
.step-type-chip { flex: none; padding: 1px 6px; border-radius: 4px; background: var(--surface-3); color: var(--text-2); font-size: 10px; font-weight: 600; }
/* 已屏蔽：执行时跳过，摘要行用胶囊标出，名称淡化 */
.step-disabled-chip { flex: none; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
.step-item.disabled-node .step-summary > strong { color: var(--text-3); }
.step-disabled-row { display: flex; align-items: center; gap: 6px; margin: 0 0 5px; padding: 4px 2px; color: var(--text-2); font-size: 11px; line-height: 1.5; cursor: pointer; }
.step-disabled-row input { width: 14px; height: 14px; margin: 0; flex: none; accent-color: var(--warning); }
.control-summary { color: var(--link); }
.step-item.control .step-number { border-style: dashed; }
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
.step-diag-chip {
  flex: none; padding: 1px 7px; border-radius: 999px;
  background: var(--primary-soft); color: var(--primary-strong);
  font-size: 10.5px; font-weight: 600; white-space: nowrap;
}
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
.step-diagnostics { padding-bottom: 6px; }
.step-comm :deep(.comm-picker) { max-width: 520px; }
.actions-label { display: flex; align-items: baseline; gap: 6px; padding: 8px 0 5px; }
.actions-label strong { color: var(--text-2); font-size: 11.5px; }
.actions-label span { color: var(--text-3); font-size: 10.5px; }
/* 动作：默认一行摘要（点击展开编辑表单），同一时刻只渲染一个编辑表单 */
.action-list { display: flex; flex-direction: column; gap: 2px; }
/* 动作插入线：3px 细条，＋ 浮在边界上，悬停相邻动作时出现 */
.action-insert { position: relative; z-index: 2; height: 3px; }
.action-insert > .type-adder { position: absolute; left: 26px; top: -4px; opacity: 0; pointer-events: none; }
.action-insert::before { content: ""; position: absolute; left: 44px; right: 12px; top: 1px; height: 1px; background: var(--border); opacity: .3; }
.action-row:hover + .action-insert > .type-adder,
.action-insert:hover > .type-adder { opacity: 1; pointer-events: auto; }
.action-insert:hover::before { background: var(--primary); opacity: 1; }
.action-insert > .flow-clip-paste { position: absolute; left: 44px; top: -5px; z-index: 3; opacity: 0; pointer-events: none; transition: opacity .12s; }
.action-row:hover + .action-insert > .flow-clip-paste,
.action-insert:hover > .flow-clip-paste,
.action-insert:focus-within > .flow-clip-paste { opacity: 1; pointer-events: auto; }
.steps-container .step-insert > .flow-clip-paste.compact { left: 62px; top: -5px; width: auto; height: 14px; padding: 0 5px; font-size: 10px; line-height: 14px; z-index: 3; }
.action-tail-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.action-row { border-radius: 6px; }
.action-row.editing { margin-bottom: 4px; background: var(--surface); box-shadow: inset 0 0 0 1px var(--border); }
.action-summary-row { display: flex; align-items: center; gap: 8px; padding: 4px 8px; border-radius: 6px; cursor: pointer; }
.action-summary-row:hover { background: var(--surface-2); }
.action-row.editing .action-summary-row:hover { background: transparent; }
.action-index { flex: none; width: 16px; color: var(--text-3); font-family: var(--mono); font-size: 10px; text-align: right; }
.action-type { flex: none; min-width: 96px; color: var(--text-2); font-size: 11px; }
.action-text { flex: 1 1 auto; overflow: hidden; color: var(--text-3); font-family: var(--mono); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
/* 已屏蔽的动作：摘要淡化加删除线，胶囊与测试项级屏蔽同一套观感 */
.action-summary-row.masked .action-text { opacity: .55; text-decoration: line-through; }
.action-disabled-chip { flex: none; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
.action-delete { flex: none; width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 11px; visibility: hidden; }
.action-summary-row:hover .action-delete { visibility: visible; }
.action-delete:hover { color: var(--fail); background: var(--fail-soft); }
.action-duplicate { flex: none; width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 11px; visibility: hidden; }
.action-summary-row:hover .action-duplicate { visibility: visible; }
.action-duplicate:hover { color: var(--primary-strong); background: var(--primary-soft); }
.action-editor { padding: 4px 10px 10px; }
.steps-empty { padding: 48px 16px; color: var(--text-3); text-align: center; font-size: 12px; }
@media (max-width: 1100px) { .step-fields { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 700px) {
  .step-fields { grid-template-columns: 1fr; }
  .action-type { min-width: 72px; }
}
</style>
