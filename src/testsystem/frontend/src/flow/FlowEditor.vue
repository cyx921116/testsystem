<script setup lang="ts">
/**
 * 图形流程画布编辑器：基于 Vue Flow 渲染节点与连线，
 * 支持拖拽排序、连线重组逻辑、点选节点打开属性检查器；与步骤列表/JSON 共享同一份草稿。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { Background } from "@vue-flow/background";
import { Controls } from "@vue-flow/controls";
import { MiniMap } from "@vue-flow/minimap";
import { useVueFlow, VueFlow } from "@vue-flow/core";
import type { NodeDragEvent, NodeMouseEvent } from "@vue-flow/core";
import { buildGraph } from "./graph";
import type { PilotNodeData, PilotRfNode } from "./graph";
import FlowNode from "./FlowNode.vue";
import Inspector from "./Inspector.vue";
import { confirmDialog } from "../stores/confirm";
import {
  clone,
  createId,
  createNode,
  currentStepsPath,
  findSubflowReferences,
  getAt,
  insertNode,
  normalizeDefinition,
  pathKey,
  removeNode,
  reorderSequence,
  updateNode,
} from "./model";
import type { FlowDefinition, FlowNode as AstNode, NodeType, Path } from "./types";
import { nodeLabels } from "./types";

/**
 * 图形流程编辑器：左栏节点库（拖入/点击添加）+ 中间只读连线画布（拖动排序）+ 右栏节点检查器。
 * 受控组件：草稿由父页面持有（v-model:definition），每次编辑规范化后回写。
 */
const props = defineProps<{ definition: FlowDefinition }>();
const emit = defineEmits<{ "update:definition": [definition: FlowDefinition] }>();

const currentFlow = ref("main");
const subflowError = ref("");
const selectedPath = ref<Path | null>(null);
const nodes = ref<PilotRfNode[]>([]);
const canvasRef = ref<HTMLDivElement | null>(null);
const { fitView } = useVueFlow();

/** 显示用规范化定义：v1 步骤式草稿补 type/on_fail 等默认字段（首次编辑时才回写升级为 v2）。 */
const normalized = computed(() => normalizeDefinition(props.definition));

/**
 * 当前正在编辑的子流程：草稿里已经不存在（切换流程 / 新建 / 应用 JSON / 删除子流程）时回退主流程。
 * 不做这道保险，buildGraph 会抛“路径不存在：subflows.xxx.steps”，画布整个渲染失败。
 */
const safeFlow = computed(() => {
  const flow = currentFlow.value;
  if (flow === "main") return "main";
  return normalized.value.subflows && normalized.value.subflows[flow] ? flow : "main";
});
const layout = computed(() => buildGraph(normalized.value, safeFlow.value));

watch(layout, async (next, previous) => {
  nodes.value = next.nodes;
  // 结构变化（切换流程、增删节点、应用 JSON、导入）时 dagre 位置整体挪动：等渲染完
  // 重新 fitView，否则新节点可能整个落在视口外，画布看起来是空的（只剩背景网格）。
  // 仅内容编辑（改名/改参数）节点集合不变，保持当前视口不跳动。
  const previousIds = new Set((previous?.nodes ?? []).map((node) => node.id));
  const structureChanged =
    !previous || next.nodes.length !== previousIds.size || next.nodes.some((node) => !previousIds.has(node.id));
  if (!structureChanged) return;
  await nextTick();
  if (!canvasRef.value) return;
  requestAnimationFrame(() => fitView({ padding: 0.15, maxZoom: 1 }));
}, { immediate: true });

/** 所有编辑的统一出口：规范化 → 回写父页面草稿。 */
function updateDefinition(next: FlowDefinition) {
  emit("update:definition", normalizeDefinition(next));
}

let selectionMark: { path: string; length: number; signature: string } | null = null;

function markSelection() {
  if (!selectedPath.value) {
    selectionMark = null;
    return;
  }
  try {
    const sequence = getAt<AstNode[]>(normalized.value, selectedPath.value.slice(0, -1));
    selectionMark = {
      path: pathKey(selectedPath.value),
      length: Array.isArray(sequence) ? sequence.length : 0,
      signature: JSON.stringify(getAt<AstNode>(normalized.value, selectedPath.value)),
    };
  } catch {
    selectionMark = null;
  }
}

/** 外部草稿替换（打开流程/列表编辑/JSON 应用）后校验选中路径仍有效。 */
watch(() => props.definition, () => {
  // 正在编辑的子流程在新草稿里已经不存在：回到主流程，别让画布停在失效视图上
  if (currentFlow.value !== "main" && !(normalized.value.subflows || {})[currentFlow.value]) {
    currentFlow.value = "main";
    selectedPath.value = normalized.value.steps.length ? ["steps", 0] : null;
  }
  const previous = selectionMark;
  if (selectedPath.value) {
    let valid = true;
    let length = 0;
    let signature = "";
    try {
      const sequence = getAt<AstNode[]>(normalized.value, selectedPath.value.slice(0, -1));
      if (!Array.isArray(sequence)) valid = false;
      else {
        length = sequence.length;
        signature = JSON.stringify(getAt<AstNode>(normalized.value, selectedPath.value));
      }
    } catch {
      valid = false;
    }
    // 所在序列变短且该位置已不是原来选中的节点：选中项本身或它前面的节点在步骤列表里被删除
    if (valid && previous && previous.path === pathKey(selectedPath.value)
      && length < previous.length && signature !== previous.signature) valid = false;
    if (!valid) selectedPath.value = normalized.value.steps.length ? ["steps", 0] : null;
  } else if (normalized.value.steps.length && !selectedPath.value) {
    selectedPath.value = ["steps", 0];
  }
  markSelection();
}, { deep: false });

watch(selectedPath, markSelection);

const selectedNode = computed<AstNode | null>(() => {
  if (!selectedPath.value) return null;
  try {
    return getAt<AstNode>(normalized.value, selectedPath.value);
  } catch {
    return null;
  }
});

/** 添加节点：默认追加到当前流程末尾；首个子流程节点会自动补一个示例子流程。 */
function addNode(type: NodeType, sequencePath?: Path, index?: number) {
  let next = normalized.value;
  if (type === "subflow" && !Object.keys(next.subflows).length) {
    next = clone(next);
    next.subflows.self_check = { name: "产品自检子流程", steps: [createNode("test")] };
  }
  const path = sequencePath || currentStepsPath(safeFlow.value);
  const sequence = getAt<AstNode[]>(next, path);
  const target = index ?? sequence.length;
  const node = createNode(type);
  if (type === "subflow") node.subflow = Object.keys(next.subflows)[0];
  next = insertNode(next, path, target, node);
  updateDefinition(next);
  selectedPath.value = [...path, target];
}

/** 节点库点击添加：落在选中节点的内部（条件/循环/并行）或其后；选中路径已失效时按未选中处理。 */
function addFromPalette(type: NodeType) {
  if (!selectedPath.value || !selectedNode.value) {
    addNode(type);
    return;
  }
  const path = selectedPath.value;
  const selected = selectedNode.value;
  if (selected.type === "condition") {
    addNode(type, [...path, "then"]);
  } else if (selected.type === "loop") {
    addNode(type, [...path, "steps"]);
  } else if (selected.type === "parallel") {
    addNode(type, [...path, "branches", 0, "steps"]);
  } else {
    const sequencePath = path.slice(0, -1);
    addNode(type, sequencePath, Number(path[path.length - 1]) + 1);
  }
}

/** 拖动结束：按画布纵坐标重排同层节点顺序（只影响同序列，不改变嵌套归属）。 */
function onNodeDragStop(event: NodeDragEvent) {
  const dragged = event.node;
  const data = dragged.data as PilotNodeData;
  if (!data?.sequencePath || data.index === undefined) return;
  const key = pathKey(data.sequencePath);
  // 用简单结构断言，避免 Vue Flow 深度泛型导致的 TS2589
  const siblings = (nodes.value as unknown as { position: { x: number; y: number }; data: PilotNodeData }[])
    .filter((item) => item.data?.kind === "flow" && item.data.sequencePath && pathKey(item.data.sequencePath) === key)
    .sort((a, b) => a.position.y - b.position.y);
  const order = siblings.map((item) => item.data.index!);
  updateDefinition(reorderSequence(normalized.value, data.sequencePath, order));
  selectedPath.value = null;
}

function onNodeClick(event: NodeMouseEvent) {
  const data = event.node.data as PilotNodeData;
  if (data?.path) selectedPath.value = data.path;
}

/** 从节点库拖拽落点添加：落在容器节点内部，或目标节点的其后。 */
function onDrop(event: DragEvent) {
  event.preventDefault();
  const type = event.dataTransfer?.getData("application/pilot-node") as NodeType;
  if (!type) return;
  const element = document.elementFromPoint(event.clientX, event.clientY)?.closest(".vue-flow__node");
  const targetId = element?.getAttribute("data-id");
  // 用简单结构断言，避免 Vue Flow 深度泛型导致的 TS2589
  const target = (nodes.value as unknown as { id: string; data: PilotNodeData }[]).find((node) => node.id === targetId);
  const data = target?.data;
  if (data?.path && data.ast) {
    if (data.ast.type === "condition") addNode(type, [...data.path, "then"]);
    else if (data.ast.type === "loop") addNode(type, [...data.path, "steps"]);
    else if (data.ast.type === "parallel") addNode(type, [...data.path, "branches", 0, "steps"]);
    else addNode(type, data.sequencePath, (data.index ?? -1) + 1);
  } else {
    addNode(type);
  }
}

function onDragOver(event: DragEvent) {
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
}

function onPaletteDragStart(event: DragEvent, type: NodeType) {
  event.dataTransfer?.setData("application/pilot-node", type);
  if (event.dataTransfer) event.dataTransfer.effectAllowed = "copy";
}

/** 新建子流程并切换到它。 */
function addSubflow() {
  const id = createId("subflow");
  const next = clone(normalized.value);
  next.subflows[id] = { name: "新子任务", steps: [createNode("test")] };
  updateDefinition(next);
  subflowError.value = "";
  currentFlow.value = id;
  selectedPath.value = null;
}

function editSubflow(id: string) {
  subflowError.value = "";
  currentFlow.value = id;
  selectedPath.value = null;
}

/** 删除当前子流程：仍被引用时拒绝并列出引用位置。 */
async function deleteCurrentSubflow() {
  if (currentFlow.value === "main") return;
  const references = findSubflowReferences(normalized.value, currentFlow.value);
  if (references.length) {
    subflowError.value = `无法删除：仍被 ${references.join("、")} 引用`;
    return;
  }
  const ok = await confirmDialog({
    title: "删除子流程",
    message: `确定删除未被引用的子流程「${normalized.value.subflows[currentFlow.value]?.name || currentFlow.value}」吗？`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  const next = clone(normalized.value);
  delete next.subflows[currentFlow.value];
  updateDefinition(next);
  subflowError.value = "";
  currentFlow.value = "main";
  selectedPath.value = null;
}

/** 复制选中的测试项（新 ID + “副本”名称），插到原节点之后。 */
function duplicateSelected() {
  if (!selectedPath.value) return;
  const original = selectedNode.value;
  if (!original || original.type !== "test") return;
  const sequencePath = selectedPath.value.slice(0, -1);
  const index = Number(selectedPath.value[selectedPath.value.length - 1]) + 1;
  const copy = { ...clone(original), id: createId("test"), name: `${original.name} 副本` };
  updateDefinition(insertNode(normalized.value, sequencePath, index, copy));
  selectedPath.value = [...sequencePath, index];
}

const nodeDescriptions: Record<NodeType, string> = {
  test: "通讯、采集与结果判定",
  condition: "按结果选择执行分支",
  parallel: "同时执行多个独立任务",
  loop: "重复执行一组测试",
  subflow: "复用已有测试任务",
};

/** 画布从隐藏变为可见（切换编辑模式）时自动 fitView，避免节点渲染在视口外。 */
let observer: ResizeObserver | null = null;
let resizeFrame = 0;
onMounted(() => {
  const element = canvasRef.value;
  if (!element) return;
  let width = 0;
  let height = 0;
  observer = new ResizeObserver(([entry]) => {
    const next = entry.contentRect;
    const becameVisible = next.width > 0 && next.height > 0 && (width === 0 || height === 0);
    width = next.width;
    height = next.height;
    if (becameVisible) {
      cancelAnimationFrame(resizeFrame);
      resizeFrame = requestAnimationFrame(() => fitView({ padding: 0.15, maxZoom: 1 }));
    }
  });
  observer.observe(element);
});
onUnmounted(() => {
  cancelAnimationFrame(resizeFrame);
  observer?.disconnect();
});

watch(currentFlow, () => {
  requestAnimationFrame(() => fitView({ padding: 0.15, maxZoom: 1 }));
});
</script>

<template>
  <div class="pilot-flow-editor">
    <aside class="pilot-flow-palette">
      <div class="pilot-flow-panel-title"><span>NODE LIBRARY</span><strong>控制节点</strong></div>
      <button
        v-for="type in ['test', 'condition', 'parallel', 'loop', 'subflow'] as NodeType[]"
        :key="type"
        type="button"
        class="pilot-library-node"
        :class="`pilot-library-${type}`"
        draggable="true"
        @dragstart="onPaletteDragStart($event, type)"
        @click="addFromPalette(type)"
      >
        <span>{{ nodeLabels[type] }}</span>
        <small>{{ nodeDescriptions[type] }}</small>
      </button>
      <p>拖到画布或节点上添加。拖动已有节点可重排同一层级。</p>
      <label class="pilot-subflow-label">子任务 / 子流程</label>
      <select :value="currentFlow" @change="subflowError = ''; currentFlow = ($event.target as HTMLSelectElement).value; selectedPath = null">
        <option value="main">主流程</option>
        <option v-for="(subflow, id) in normalized.subflows" :key="id" :value="id">{{ subflow.name }} · {{ id }}</option>
      </select>
      <button type="button" class="pilot-secondary-button" @click="addSubflow">+ 新建子任务</button>
      <button v-if="currentFlow !== 'main'" type="button" class="pilot-secondary-button danger" @click="deleteCurrentSubflow">删除当前子任务</button>
      <p v-if="subflowError" class="pilot-subflow-error">{{ subflowError }}</p>
    </aside>

    <div ref="canvasRef" class="pilot-flow-canvas" @drop="onDrop" @dragover="onDragOver">
      <div class="pilot-canvas-banner">
        <strong>{{ currentFlow === "main" ? "主流程" : normalized.subflows[currentFlow]?.name }}</strong>
        <span>点击节点配置 · 拖动排序 · 从左侧添加</span>
      </div>
      <VueFlow
        v-model:nodes="nodes"
        :edges="layout.edges"
        :nodes-connectable="false"
        :delete-key-code="null"
        :fit-view-on-init="true"
        :fit-view-options="{ padding: 0.15, maxZoom: 1 }"
        :min-zoom="0.25"
        :max-zoom="1.6"
        @node-drag-stop="onNodeDragStop"
        @node-click="onNodeClick"
      >
        <template #node-pilot="nodeProps">
          <FlowNode v-bind="nodeProps" />
        </template>
        <Background :gap="18" :size="1" pattern-color="rgba(240, 182, 74, .13)" />
        <Controls />
        <MiniMap pannable zoomable />
      </VueFlow>
    </div>

    <aside class="pilot-flow-inspector">
      <Inspector
        v-if="selectedNode && selectedPath"
        :definition="normalized"
        :node="selectedNode"
        :path="selectedPath"
        :current-flow="currentFlow"
        @update="(updater) => updateDefinition(updateNode(normalized, selectedPath!, updater))"
        @delete="updateDefinition(removeNode(normalized, selectedPath!)); selectedPath = null"
        @duplicate="duplicateSelected"
        @add-nested="(path, type) => addNode(type, path)"
        @edit-subflow="editSubflow"
        @update-definition="updateDefinition"
      />
      <div v-else class="pilot-inspector-empty">
        <strong>选择一个节点</strong>
        <p>点击节点编辑参数，或从左侧拖入条件、并行、循环和子流程。</p>
      </div>
    </aside>
  </div>
</template>

<style>
/* 编辑器三栏布局与面板样式（画布内部元素由 Vue Flow 渲染，不能用 scoped） */
.pilot-flow-editor { display: grid; grid-template-columns: 180px minmax(360px, 1fr) 330px; width: 100%; height: 100%; }
.pilot-flow-palette { padding: 14px 12px; overflow-y: auto; border-right: 1px solid var(--border); background: var(--surface-2); }
.pilot-flow-panel-title { padding: 0 3px 12px; margin-bottom: 12px; border-bottom: 1px solid var(--border); }
.pilot-flow-panel-title span { display: block; margin-bottom: 4px; color: var(--text-3); font-size: 10px; font-weight: 700; letter-spacing: 1.2px; }
.pilot-flow-panel-title strong { font-size: 13px; }
.pilot-library-node { display: block; width: 100%; margin-bottom: 8px; padding: 10px 11px; border: 1px solid var(--border); border-left-width: 3px; border-radius: 7px; background: var(--surface); color: var(--text); text-align: left; cursor: grab; }
.pilot-library-node:hover { border-color: var(--primary); box-shadow: var(--shadow); }
.pilot-library-node span { display: block; font-size: 12.5px; font-weight: 700; }
.pilot-library-node small { display: block; margin-top: 3px; color: var(--text-3); font-size: 10.5px; }
.pilot-library-test { border-left-color: var(--primary); }
.pilot-library-condition { border-left-color: var(--warning); }
.pilot-library-parallel { border-left-color: var(--running); }
.pilot-library-loop { border-left-color: var(--accent); }
.pilot-library-subflow { border-left-color: var(--pass); }
.pilot-flow-palette > p { margin: 12px 3px; color: var(--text-3); font-size: 11px; line-height: 1.6; }
.pilot-flow-palette select { width: 100%; margin-bottom: 8px; padding: 7px 8px; border: 1px solid var(--border-strong); border-radius: 6px; font-size: 12px; background: var(--surface-2); color: var(--text); }
.pilot-subflow-label { display: block; margin: 12px 3px 6px; color: var(--text-2); font-size: 11px; font-weight: 600; }
.pilot-flow-canvas { position: relative; min-width: 0; min-height: 0; background: #0b0d11; }
.pilot-canvas-banner { position: absolute; z-index: 5; top: 12px; left: 50%; display: flex; align-items: center; gap: 12px; max-width: calc(100% - 190px); padding: 7px 12px; border: 1px solid var(--border); border-radius: 7px; background: color-mix(in srgb, var(--surface-2) 92%, transparent); box-shadow: var(--shadow); transform: translateX(-50%); pointer-events: none; white-space: nowrap; }
.pilot-canvas-banner strong { color: var(--text); font-size: 11.5px; }
.pilot-canvas-banner span { color: var(--text-3); font-size: 10.5px; }
.pilot-flow-inspector { min-width: 0; padding: 14px; overflow-y: auto; border-left: 1px solid var(--border); background: var(--surface); }
.pilot-inspector-title { padding-bottom: 12px; margin-bottom: 13px; border-bottom: 1px solid var(--border); }
.pilot-inspector-title > span { display: inline-block; margin-bottom: 6px; padding: 3px 7px; border-radius: 4px; color: var(--primary-strong); background: var(--primary-soft); font-size: 10px; font-weight: 700; }
.pilot-inspector-title strong { display: block; font-size: 13.5px; }
.pilot-inspector-title small { display: block; margin-top: 4px; color: var(--text-3); font: 10px var(--mono); overflow-wrap: anywhere; }
.pilot-field { display: block; margin-bottom: 10px; }
.pilot-field > span { display: block; margin-bottom: 4px; color: var(--text-2); font-size: 11.5px; font-weight: 600; }
.pilot-field input, .pilot-field select, .pilot-field textarea, .pilot-branch-editor input { width: 100%; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; font-size: 12.5px; background: var(--surface-2); color: var(--text); outline: none; }
.pilot-field input:focus, .pilot-field select:focus, .pilot-field textarea:focus { border-color: var(--primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--primary) 18%, transparent); }
.pilot-field textarea { font-family: var(--mono); font-size: 12px; line-height: 1.5; }
.pilot-field textarea.invalid, .pilot-field input.invalid { border-color: var(--fail); background: var(--fail-soft); }
.pilot-field-hint { display: block; margin-top: 4px; color: var(--text-3); font-size: 10.5px; font-weight: 400; line-height: 1.5; }
.pilot-field-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.pilot-inspector-section { padding-top: 12px; margin-top: 13px; border-top: 1px dashed var(--border); }
.pilot-inspector-section > strong { display: block; margin-bottom: 10px; font-size: 12px; }
.pilot-secondary-button { display: inline-block; margin: 0 5px 7px 0; padding: 6px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface-2); font-size: 11.5px; }
.pilot-secondary-button:hover { background: var(--primary-soft); border-color: var(--primary); }
.pilot-secondary-button.danger { color: var(--fail); border-color: rgba(248, 113, 113, .4); }
.pilot-delete-button { width: 100%; margin-top: 16px; padding: 8px; border: 1px solid rgba(248, 113, 113, .4); border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11.5px; }
.pilot-duplicate-button { width: 100%; margin-top: 12px; padding: 8px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface-2); font-size: 11.5px; }
.pilot-duplicate-button:hover { background: var(--primary-soft); }
.pilot-action-editor { margin-bottom: 9px; padding: 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); }
.pilot-action-toolbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
.pilot-action-toolbar > span { display: flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 700; }
.pilot-action-toolbar > span i { display: grid; place-items: center; width: 19px; height: 19px; border-radius: 5px; color: var(--primary-strong); background: var(--primary-soft); font-size: 10.5px; font-style: normal; }
.pilot-action-toolbar button { width: 23px; height: 23px; margin-left: 3px; padding: 0; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-3); color: var(--text-2); }
.pilot-action-toolbar button:disabled { opacity: .3; }
.pilot-section-title { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
.pilot-section-title strong { font-size: 12px; }
.pilot-section-title span { color: var(--text-3); font-size: 10.5px; }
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
.pilot-inspector-note { padding: 9px; color: var(--text-2); background: var(--surface-3); border-radius: 6px; font-size: 10.5px; line-height: 1.6; overflow-wrap: anywhere; }
.pilot-inspector-note code { font-size: 10px; }
.pilot-inspector-empty { padding: 40px 10px; color: var(--text-3); text-align: center; }
.pilot-inspector-empty strong { color: var(--text-2); font-size: 12.5px; }
.pilot-inspector-empty p { margin-top: 10px; font-size: 11.5px; line-height: 1.7; }
.pilot-subflow-error { padding: 8px; border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11px; overflow-wrap: anywhere; }
.local-pick-wrap { display: flex; gap: 6px; }
.local-pick-wrap input { flex: 1; min-width: 0; }
.local-pick-btn { flex: none; margin: 0; white-space: nowrap; }
.pilot-flow-canvas .vue-flow__handle { width: 7px; height: 7px; background: var(--primary); }
.pilot-flow-canvas .vue-flow__edge-text { fill: var(--text-2); font-size: 10px; }
.pilot-flow-canvas .vue-flow__edge-textbg { fill: var(--surface); }
.pilot-flow-canvas .vue-flow__edge-path { stroke: var(--border-strong); stroke-width: 1.4; }
.pilot-flow-canvas .vue-flow__minimap { width: 110px; height: 75px; background: var(--surface); border: 1px solid var(--border); }
.pilot-flow-canvas .vue-flow__minimap-mask { fill: rgba(8, 9, 11, .72); }
.pilot-flow-canvas .vue-flow__minimap-node { fill: var(--surface-3); }
.pilot-flow-canvas .vue-flow__controls { box-shadow: var(--shadow); border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
.pilot-flow-canvas .vue-flow__controls-button { background: var(--surface-2); border-bottom: 1px solid var(--border); color: var(--text-2); fill: var(--text-2); }
.pilot-flow-canvas .vue-flow__controls-button:hover { background: var(--surface-3); color: var(--text); }
.pilot-flow-canvas .vue-flow__controls-button svg { fill: currentColor; }
@media (max-width: 1200px) {
  .pilot-flow-editor { grid-template-columns: 155px minmax(300px, 1fr) 290px; }
  .pilot-canvas-banner span { display: none; }
}
</style>
