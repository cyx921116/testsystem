<script setup lang="ts">
/**
 * 大纲树编辑器：递归流程树（测试项/条件/并行/循环/子流程）渲染为可折叠缩进大纲，
 * 点选节点在右侧详情面板（Inspector）编辑，拖拽行排序或移入容器内部。
 * 替代旧 Vue Flow 画布与步骤列表：同一份 FlowDefinition 草稿，编辑仍是不可变路径更新；
 * 每次编辑只做一遍 O(n) 行扁平化遍历（无整树拷贝、无自动布局），大流程下每键流畅。
 * v1（步骤式）草稿可直接编辑且保持 v1——只有引入控制节点时才升级为 v2。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import Inspector from "./Inspector.vue";
import { protocolLabel } from "../lib/constants";
import { commItems } from "../stores/commItems";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import {
  clone,
  createId,
  createNode,
  currentStepsPath,
  findSubflowReferences,
  getAt,
  insertNode,
  moveNode,
  normalizeDefinition,
  pathKey,
  removeNode,
  reorderSequence,
  updateNode,
} from "./model";
import type { FlowDefinition, FlowNode as AstNode, NodeType, Path } from "./types";
import { actionLabels, nodeLabels, operatorLabels } from "./types";
import { outlineCollapsed as collapsed, outlineExpandedSteps as expandedSteps } from "./outlineState";

const props = defineProps<{ draft: any; flowKey?: number | null }>();
const emit = defineEmits<{ change: [draft: any] }>();

function emitChange(next: FlowDefinition) {
  emit("change", next);
}

const isV1 = computed(() => Number(props.draft?.schema_version || 1) === 1);

// ---------- 添加节点菜单（一个「＋ 添加节点」下拉，替代「类型下拉 + 按钮」两个控件） ----------
const addMenuOpen = ref(false);
const addMenuHints: Record<NodeType, string> = {
  test: "一次请求/动作 + 判定",
  condition: "TRUE / FALSE 两个分支",
  parallel: "多分支同时执行",
  loop: "按次数或条件重复",
  subflow: "复用另一段流程",
};

function closeAddMenu() {
  addMenuOpen.value = false;
}
onMounted(() => document.addEventListener("click", closeAddMenu));
onBeforeUnmount(() => document.removeEventListener("click", closeAddMenu));

// ---------- 当前编辑的流程（主流程或某个子任务） ----------
const currentFlow = ref("main");
const subflowError = ref("");

const rootStepsPath = computed<Path>(() => currentStepsPath(currentFlow.value));

/** 切换流程/应用 JSON/删除子任务后，正在编辑的子任务已不存在：回主流程并清选中。 */
watch(() => props.draft, (next) => {
  if (currentFlow.value !== "main" && !(next?.subflows || {})[currentFlow.value]) {
    currentFlow.value = "main";
    selectedPath.value = null;
  }
  if (selectedPath.value) {
    try {
      getAt(next, selectedPath.value);
    } catch {
      selectedPath.value = null; // 选中的节点（或其祖先）被删除：取消选中
    }
  }
});

/** 切换流程（flowKey 变化）：折叠与动作展开状态属于上一条流程，复位。 */
watch(() => props.flowKey, () => {
  collapsed.value = new Set();
  expandedSteps.value = new Set();
  selectedPath.value = null;
});

// ---------- 行扁平化：按折叠状态把嵌套树摊平成可见行 ----------

interface ChildGroup {
  label: string;
  tone: "true" | "false" | "branch" | "loop";
  stepsPath: Path;
  steps: AstNode[];
}

interface OutlineNodeRow {
  kind: "node";
  key: string;
  path: Path;
  node: AstNode;
  type: NodeType;
  depth: number;
  expandable: boolean;
  expanded: boolean;
  /** 所属的组标签（TRUE/FALSE/分支名/循环体） */
  groupLabel?: string;
  groupTone?: ChildGroup["tone"];
}

interface OutlineGroupRow {
  kind: "group";
  key: string;
  /** 所属节点路径 */
  path: Path;
  /** 该组的序列路径（drop 目标） */
  stepsPath: Path;
  type: "group";
  depth: number;
  label: string;
  count: number;
  tone: ChildGroup["tone"];
}

type OutlineRow = OutlineNodeRow | OutlineGroupRow;

/** 容器节点的子组：条件的 TRUE/FALSE、并行的各分支、循环体。 */
function childGroups(node: AstNode, path: Path): ChildGroup[] {
  const type = (node.type || "test") as NodeType;
  if (type === "condition") {
    return [
      { label: "TRUE", tone: "true", stepsPath: [...path, "then"], steps: node.then || [] },
      { label: "FALSE", tone: "false", stepsPath: [...path, "else"], steps: node.else || [] },
    ];
  }
  if (type === "parallel") {
    return (node.branches || []).map((branch, index) => ({
      label: branch.name || `分支 ${index + 1}`,
      tone: "branch" as const,
      stepsPath: [...path, "branches", index, "steps"],
      steps: branch.steps || [],
    }));
  }
  if (type === "loop") {
    return [{ label: "循环体", tone: "loop", stepsPath: [...path, "steps"], steps: node.steps || [] }];
  }
  return [];
}

function toggleCollapse(row: OutlineRow) {
  const next = new Set(collapsed.value);
  if (next.has(row.key)) next.delete(row.key);
  else next.add(row.key);
  collapsed.value = next;
}

const hasContainers = computed(() => visibleRows.value.some((row) => row.kind === "node" && row.expandable));

// ---------- v1 步骤列表：动作明细就地展开（步骤式流程没有容器，展开/收起作用在这里） ----------

function hasActions(node: AstNode): boolean {
  return (node.actions || []).length > 0;
}

function toggleStepActions(row: OutlineRow) {
  const next = new Set(expandedSteps.value);
  if (next.has(row.key)) next.delete(row.key);
  else next.add(row.key);
  expandedSteps.value = next;
}

/** 一条动作的一行摘要（步骤列表展开后每行显示：类型 + 关键参数）。 */
function actionSummary(action: Record<string, any>): string {
  const text = (value: unknown, max = 48) => (value === undefined || value === null ? "" : String(value).slice(0, max));
  switch (action.type) {
    case "request":
    case "send":
    case "receive":
      return [text(action.comm), text(action.data ?? action.command)].filter(Boolean).join(" · ");
    case "execute":
      return text(action.operation);
    case "set":
      return [text(action.variable), "=", text(action.value)].filter(Boolean).join(" ");
    case "extract":
      return `${text(action.source)} → ${text(action.variable)}`;
    case "assert":
      return `${text(action.actual)} ${operatorLabels[action.operator] || action.operator || ""} ${text(action.expected)}`.trim();
    case "sleep":
      return `${text(action.ms ?? action.timeout_ms)} ms`;
    case "flash":
      return text(action.firmware);
    case "print":
      return text(action.value);
    case "confirm":
    case "input":
    case "camera_view":
      return text(action.message);
    default:
      return text(action.data ?? action.value ?? action.message);
  }
}

/** 展开/收起对有内容可折叠的流程才有意义：v1 看步骤的动作明细，v2 看容器节点。 */
const canFold = computed(() => (isV1.value
  ? (visibleRows.value as OutlineNodeRow[]).some((row) => row.kind === "node" && hasActions(row.node))
  : hasContainers.value));

function expandAll() {
  if (isV1.value) {
    expandedSteps.value = new Set((visibleRows.value as OutlineNodeRow[])
      .filter((row) => row.kind === "node" && hasActions(row.node))
      .map((row) => row.key));
    return;
  }
  collapsed.value = new Set();
}

function collapseAll() {
  if (isV1.value) {
    expandedSteps.value = new Set();
    return;
  }
  const next = new Set<string>();
  function collect(sequence: AstNode[], sequencePath: Path) {
    (sequence || []).forEach((node, index) => {
      const path = [...sequencePath, index];
      if (childGroups(node, path).length) next.add(pathKey(path));
      for (const group of childGroups(node, path)) collect(group.steps, group.stepsPath);
    });
  }
  collect(getAt<AstNode[]>(props.draft, rootStepsPath.value), rootStepsPath.value);
  collapsed.value = next;
}

/** 移动/添加之后把目标路径上的祖先容器全部展开，保证结果可见。 */
function expandTo(sequencePath: Path) {
  const next = new Set(collapsed.value);
  for (let end = 2; end <= sequencePath.length; end += 1) {
    const prefix = sequencePath.slice(0, end);
    if (prefix.length % 2 === 0) next.delete(pathKey(prefix));
  }
  collapsed.value = next;
}

const visibleRows = computed<OutlineRow[]>(() => {
  const rows: OutlineRow[] = [];
  function walk(sequence: AstNode[], sequencePath: Path, depth: number, groupLabel?: string, groupTone?: ChildGroup["tone"]) {
    (sequence || []).forEach((node, index) => {
      const path = [...sequencePath, index];
      const type = (node.type || "test") as NodeType;
      const key = pathKey(path);
      const groups = childGroups(node, path);
      const expanded = groups.length > 0 && !collapsed.value.has(key);
      rows.push({ kind: "node", key, path, node, type, depth, expandable: groups.length > 0, expanded, groupLabel, groupTone });
      if (!expanded) return;
      for (const group of groups) {
        rows.push({
          kind: "group",
          key: `${key}>${group.label}`,
          path,
          stepsPath: group.stepsPath,
          type: "group",
          depth: depth + 1,
          label: group.label,
          count: (group.steps || []).length,
          tone: group.tone,
        });
        walk(group.steps, group.stepsPath, depth + 1);
      }

    });
  }
  walk(getAt<AstNode[]>(props.draft, rootStepsPath.value), rootStepsPath.value, 0);
  return rows;
});

// ---------- 摘要与操作 ----------

function summaryOf(node: AstNode, type: NodeType): string {
  if (type === "test") {
    const comm = node.comm ? commItems.items.find((item) => item.name === node.comm)?.label || node.comm : "";
    return [protocolLabel(node.protocol), comm, `${(node.actions || []).length} 动作`].filter(Boolean).join(" · ");
  }
  if (type === "condition") {
    const condition = node.condition;
    const expression = condition ? `${String(condition.actual)} ${condition.operator} ${String(condition.expected)}` : "";
    return [expression, `TRUE ${(node.then || []).length} · FALSE ${(node.else || []).length}`].filter(Boolean).join(" · ");
  }
  if (type === "parallel") return `${(node.branches || []).length} 路并行 · 最多 ${node.max_workers ?? 2} 线程`;
  if (type === "loop") return node.mode === "count" ? `固定 ${node.count} 次 · 上限 ${node.max_iterations}` : `WHILE · 上限 ${node.max_iterations}`;
  if (type === "subflow") return `调用 ${node.subflow || "?"}`;
  return "";
}

function isFirstSibling(row: OutlineRow): boolean {
  return Number(row.path[row.path.length - 1]) === 0;
}

function isLastSibling(row: OutlineRow): boolean {
  try {
    const sequence = getAt<AstNode[]>(props.draft, row.path.slice(0, -1));
    return Number(row.path[row.path.length - 1]) === sequence.length - 1;
  } catch {
    return true;
  }
}

function moveSibling(row: OutlineRow, direction: -1 | 1) {
  const sequencePath = row.path.slice(0, -1);
  const index = Number(row.path[row.path.length - 1]);
  const sequence = getAt<AstNode[]>(props.draft, sequencePath);
  const target = index + direction;
  if (target < 0 || target >= sequence.length) return;
  const order = sequence.map((_, i) => i);
  [order[index], order[target]] = [order[target], order[index]];
  emitChange(reorderSequence(props.draft, sequencePath, order));
}

function removeAt(path: Path) {
  emitChange(removeNode(props.draft, path));
  if (selectedPath.value && pathKey(selectedPath.value).startsWith(pathKey(path))) selectedPath.value = null;
}

/** 复制测试项（新 ID + “副本”名称），插到原节点之后。 */
function duplicateAt(path: Path) {
  const original = getAt<AstNode>(props.draft, path);
  if ((original.type || "test") !== "test") return;
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]) + 1;
  const copy = { ...clone(original), id: createId("test"), name: `${original.name} 副本` } as AstNode;
  emitChange(insertNode(props.draft, sequencePath, index, copy));
  selectedPath.value = [...sequencePath, index];
}

/** 添加节点：v1 草稿引入控制节点时升级为 v2；首个子流程节点自动补一个示例子任务。 */
function addNodeAt(type: NodeType, sequencePath: Path, index?: number) {
  let base: FlowDefinition = props.draft;
  if (type !== "test" && Number(base.schema_version || 1) === 1) {
    base = normalizeDefinition(base);
  }
  const sequence = getAt<AstNode[]>(base, sequencePath);
  const target = index ?? sequence.length;
  let node = createNode(type);
  if (type === "subflow" && !Object.keys(base.subflows || {}).length) {
    base = { ...base, subflows: { ...(base.subflows || {}), self_check: { name: "产品自检子流程", steps: [createNode("test")] } } };
    node = { ...node, subflow: "self_check" };
  }
  emitChange(insertNode(base, sequencePath, target, node));
  selectedPath.value = [...sequencePath, target];
  expandTo([...sequencePath, target]);
}

// ---------- 拖拽：行拖起 → 落到组头（追加进组）/ 容器行（进第一个子组）/ 叶子行（其后） ----------

const draggingPath = ref<Path | null>(null);
const dropKey = ref("");

/** 指针是不是按在行内的按钮 / 输入框上：整行 draggable 时，从控件上按下后的轻微位移会被浏览器当成拖动。 */
let pressedOnControl = false;

function onRowPointerDown(event: PointerEvent) {
  pressedOnControl = !!(event.target as Element | null)?.closest("button, input, select, textarea, a");
}

function onRowDragStart(event: DragEvent, row: OutlineRow) {
  if (pressedOnControl) {
    event.preventDefault();
    return;
  }
  draggingPath.value = row.path;
  event.dataTransfer?.setData("text/pilot-outline", row.key);
  if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
}

/** 行的 drop 语义：组头 → 追加进组；容器节点 → 进第一个子组；叶子 → 插到它后面。 */
function dropTargetOf(row: OutlineRow): { sequencePath: Path; index: number } | null {
  if (row.kind === "group") {
    return { sequencePath: row.stepsPath, index: row.count };
  }
  if (row.type === "condition" || row.type === "parallel" || row.type === "loop") {
    const groups = childGroups(row.node, row.path);
    if (groups.length) return { sequencePath: groups[0].stepsPath, index: (groups[0].steps || []).length };
    return null;
  }
  return { sequencePath: row.path.slice(0, -1), index: Number(row.path[row.path.length - 1]) + 1 };
}

function onDropAt(row: OutlineRow) {
  const source = draggingPath.value;
  const target = dropTargetOf(row);
  draggingPath.value = null;
  dropKey.value = "";
  if (!source || !target) return;
  // 放回自己这一行不算移动；组头行的 path 是所属节点的路径，不能用它判定（那是“移进自己内部”，由 moveNode 拒绝并提示）
  if (row.kind === "node" && pathKey(source) === pathKey(row.path)) return;
  try {
    emitChange(moveNode(props.draft, source, target.sequencePath, target.index));
    expandTo(target.sequencePath);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 拖到空白处：追加到当前流程末尾。 */
function onContainerDrop() {
  const source = draggingPath.value;
  draggingPath.value = null;
  dropKey.value = "";
  if (!source) return;
  try {
    const sequence = getAt<AstNode[]>(props.draft, rootStepsPath.value);
    emitChange(moveNode(props.draft, source, rootStepsPath.value, sequence.length));
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 子任务管理 ----------

function editSubflow(id: string) {
  subflowError.value = "";
  currentFlow.value = id;
  selectedPath.value = null;
}

function addSubflow() {
  const id = createId("subflow");
  const next = clone(props.draft);
  next.subflows = next.subflows || {};
  next.subflows[id] = { name: "新子任务", steps: [createNode("test")] };
  emitChange(next);
  subflowError.value = "";
  currentFlow.value = id;
  selectedPath.value = null;
}

/** 删除当前子任务：仍被引用时拒绝并列出引用位置。 */
async function deleteCurrentSubflow() {
  if (currentFlow.value === "main") return;
  const references = findSubflowReferences(props.draft, currentFlow.value);
  if (references.length) {
    subflowError.value = `无法删除：仍被 ${references.join("、")} 引用`;
    return;
  }
  const name = props.draft.subflows[currentFlow.value]?.name || currentFlow.value;
  const ok = await confirmDialog({
    title: "删除子任务",
    message: `确定删除未被引用的子任务「${name}」吗？`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  const next = clone(props.draft);
  delete next.subflows[currentFlow.value];
  emitChange(next);
  subflowError.value = "";
  currentFlow.value = "main";
  selectedPath.value = null;
}

// ---------- 选中与详情面板 ----------

const selectedPath = ref<Path | null>(null);
const selectedKey = computed(() => (selectedPath.value ? pathKey(selectedPath.value) : ""));

const selectedNode = computed<AstNode | null>(() => {
  if (!selectedPath.value) return null;
  try {
    return getAt<AstNode>(props.draft, selectedPath.value);
  } catch {
    return null;
  }
});

/** v1 步骤没有 type 字段：给 Inspector 合成一个 test 视图节点（写回仍作用于原始节点，保持 v1）。 */
const selectedViewNode = computed<AstNode | null>(() => {
  const node = selectedNode.value;
  if (!node) return null;
  return node.type ? node : { ...node, type: "test" };
});

function onInspectorUpdate(updater: (node: AstNode) => AstNode) {
  if (!selectedPath.value) return;
  emitChange(updateNode(props.draft, selectedPath.value, updater));
}

function onInspectorDelete() {
  if (selectedPath.value) removeAt(selectedPath.value);
}

function onInspectorDuplicate() {
  if (selectedPath.value) duplicateAt(selectedPath.value);
}
</script>

<template>
  <div class="outline-editor" :class="{ 'has-selection': !!selectedViewNode }">
    <div class="outline-main">
      <div class="outline-toolbar">
        <div class="outline-toolbar-left">
          <!-- 添加节点：一个下拉菜单，省掉“先选类型再点按钮”的两步 -->
          <div class="outline-add" @click.stop>
            <button
              type="button"
              class="outline-tool outline-add-trigger"
              :class="{ open: addMenuOpen }"
              @click="addMenuOpen = !addMenuOpen"
            >＋ 添加节点 <span class="outline-add-caret">▾</span></button>
            <div v-if="addMenuOpen" class="outline-add-menu">
              <button
                v-for="(label, type) in nodeLabels"
                :key="type"
                type="button"
                class="outline-add-item"
                @click="addNodeAt(type as NodeType, rootStepsPath); addMenuOpen = false"
              >
                <span class="outline-dot" :class="`dot-${type}`" />
                <span class="outline-add-text">
                  <strong>{{ label }}</strong>
                  <small>{{ addMenuHints[type as NodeType] }}</small>
                </span>
              </button>
            </div>
          </div>
          <button type="button" class="outline-link" :disabled="!canFold" @click="expandAll">展开全部</button>
          <button type="button" class="outline-link" :disabled="!canFold" @click="collapseAll">收起全部</button>
        </div>
        <div v-if="!isV1" class="outline-subflows">
          <span class="outline-subflows-label">子任务</span>
          <select
            :value="currentFlow"
            @change="subflowError = ''; currentFlow = ($event.target as HTMLSelectElement).value; selectedPath = null"
          >
            <option value="main">主流程</option>
            <option v-for="(subflow, id) in draft.subflows" :key="id" :value="id">{{ subflow.name }} · {{ id }}</option>
          </select>
          <button type="button" class="outline-link" @click="addSubflow">＋ 新建</button>
          <button v-if="currentFlow !== 'main'" type="button" class="outline-link danger" @click="deleteCurrentSubflow">删除</button>
        </div>
      </div>
      <div v-if="subflowError" class="outline-error">{{ subflowError }}</div>

      <div class="outline-rows" @dragover.prevent @drop="onContainerDrop">
        <template v-for="row in visibleRows" :key="row.key">
          <!-- 组头行：条件的 TRUE/FALSE、并行分支、循环体（drop 目标，不可选中） -->
          <div
            v-if="row.kind === 'group'"
            class="outline-group"
            :class="[`outline-group-${row.tone}`, { droppable: dropKey === row.key }]"
            :style="{ paddingLeft: `${10 + (row.depth - 1) * 20}px` }"
            @dragover.stop.prevent="dropKey = row.key"
            @dragend="dropKey = ''; draggingPath = null"
            @drop.stop="onDropAt(row)"
          >
            <span class="outline-group-chip">{{ row.label }}</span>
            <span>{{ row.count }} 项</span>
          </div>
          <!-- v1 步骤列表：序号 + 名称 + 摘要，点箭头就地展开这条步骤的动作明细 -->
          <template v-else-if="isV1">
            <div
              class="outline-row step-row"
              :class="{ selected: row.key === selectedKey, droppable: dropKey === row.key }"
              :style="{ paddingLeft: `${10 + row.depth * 20}px` }"
              draggable="true"
              @pointerdown="onRowPointerDown"
              @dragstart="onRowDragStart($event, row)"
              @dragover.stop.prevent="dropKey = row.key"
              @dragend="dropKey = ''; draggingPath = null"
              @drop.stop="onDropAt(row)"
              @click="selectedPath = row.path"
            >
              <button
                v-if="hasActions(row.node)"
                type="button"
                class="outline-toggle"
                :title="expandedSteps.has(row.key) ? '收起动作明细' : '展开动作明细'"
                @click.stop="toggleStepActions(row)"
              >{{ expandedSteps.has(row.key) ? "▾" : "▸" }}</button>
              <span v-else class="outline-toggle outline-toggle-leaf"></span>
              <span class="step-index">{{ String(Number(row.path[row.path.length - 1]) + 1).padStart(2, "0") }}</span>
              <strong class="outline-name">{{ row.node.name || "（未命名）" }}</strong>
              <span class="outline-summary">{{ summaryOf(row.node, "test") }}</span>
              <span class="outline-row-actions" @click.stop>
                <button type="button" title="上移" :disabled="isFirstSibling(row)" @click.stop="moveSibling(row, -1)">↑</button>
                <button type="button" title="下移" :disabled="isLastSibling(row)" @click.stop="moveSibling(row, 1)">↓</button>
                <button type="button" title="复制测试项" @click.stop="duplicateAt(row.path)">⧉</button>
                <button type="button" class="danger" title="删除测试项" @click.stop="removeAt(row.path)">×</button>
              </span>
            </div>
            <div v-if="expandedSteps.has(row.key)" class="step-actions">
              <div
                v-for="(action, actionIndex) in row.node.actions"
                :key="actionIndex"
                class="step-action"
                @click="selectedPath = row.path"
              >
                <span class="step-action-index">{{ actionIndex + 1 }}</span>
                <span class="step-action-type">{{ actionLabels[action.type] || action.type }}</span>
                <span class="step-action-text">{{ actionSummary(action) }}</span>
              </div>
              <div v-if="!hasActions(row.node)" class="step-action-empty">这条步骤没有动作</div>
            </div>
          </template>
          <!-- v2 节点行 -->
          <div
            v-else
            class="outline-row"
            :class="[`outline-${row.type}`, { selected: row.key === selectedKey, droppable: dropKey === row.key }]"
            :style="{ paddingLeft: `${10 + row.depth * 20}px` }"
            draggable="true"
            @pointerdown="onRowPointerDown"
            @dragstart="onRowDragStart($event, row)"
            @dragover.stop.prevent="dropKey = row.key"
            @dragend="dropKey = ''; draggingPath = null"
            @drop.stop="onDropAt(row)"
            @click="selectedPath = row.path"
          >
            <button
              v-if="row.expandable"
              type="button"
              class="outline-toggle"
              :title="row.expanded ? '折叠' : '展开'"
              @click.stop="toggleCollapse(row)"
            >{{ row.expanded ? "▾" : "▸" }}</button>
            <span v-else class="outline-toggle outline-toggle-leaf"></span>
            <span v-if="row.groupLabel" class="outline-group-chip" :class="`outline-group-${row.groupTone}`">{{ row.groupLabel }}</span>
            <!-- 类型用色点表示（测试项满屏都是，不再逐行重复文字）；控制节点少见，保留文字标签 -->
            <span class="outline-dot" :class="`dot-${row.type}`" :title="nodeLabels[row.type]" />
            <span v-if="row.type !== 'test'" class="outline-type-chip">{{ nodeLabels[row.type] }}</span>
            <strong class="outline-name">{{ row.node.name || "（未命名）" }}</strong>
            <span class="outline-summary">{{ summaryOf(row.node, row.type) }}</span>
            <span class="outline-row-actions" @click.stop>
              <button type="button" title="上移" :disabled="isFirstSibling(row)" @click.stop="moveSibling(row, -1)">↑</button>
              <button type="button" title="下移" :disabled="isLastSibling(row)" @click.stop="moveSibling(row, 1)">↓</button>
              <button v-if="row.type === 'test'" type="button" title="复制测试项" @click.stop="duplicateAt(row.path)">⧉</button>
              <button type="button" class="danger" title="删除节点" @click.stop="removeAt(row.path)">×</button>
            </span>
          </div>
        </template>
        <div v-if="!visibleRows.length" class="outline-empty">尚无节点，点击上方「＋ 添加节点」开始编排。</div>
      </div>
    </div>

    <aside class="outline-detail">
      <Inspector
        v-if="selectedViewNode && selectedPath"
        :definition="draft"
        :node="selectedViewNode"
        :path="selectedPath"
        :current-flow="currentFlow"
        @update="onInspectorUpdate"
        @delete="onInspectorDelete"
        @duplicate="onInspectorDuplicate"
        @add-nested="(path, type) => addNodeAt(type, path)"
        @edit-subflow="editSubflow"
        @update-definition="emitChange"
      />
      <div v-else class="outline-detail-empty">
        <strong>选择一个节点</strong>
        <p>点击左侧任意节点编辑属性与动作；拖拽行可排序，拖到组头或容器行上可移入其内部。</p>
      </div>
    </aside>
  </div>
</template>

<style scoped>
/* 大纲编辑器：左树右详情两栏；树内部滚动，页面高度由 ScriptsPage 的编辑器主体给定 */
.outline-editor {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(300px, 360px);
  width: 100%;
  height: 100%;
  min-height: 0;
}
.outline-main { display: flex; flex-direction: column; min-width: 0; min-height: 0; border-right: 1px solid var(--border); }
.outline-toolbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 12px; padding: 8px 12px; border-bottom: 1px solid var(--border); background: var(--surface); }
.outline-toolbar-left { display: flex; align-items: center; gap: 4px; }
.outline-tool { padding: 5px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface); font-size: 11.5px; }
.outline-tool:hover, .outline-tool.open { background: var(--primary-soft); border-color: var(--primary); }
.outline-tool:disabled { opacity: .4; pointer-events: none; }
/* 添加节点：触发器 + 下拉菜单（各类型的用途一句话说明） */
.outline-add { position: relative; }
.outline-add-caret { margin-left: 3px; opacity: .6; font-size: 9px; }
.outline-add-menu { position: absolute; top: calc(100% + 5px); left: 0; z-index: 20; width: 236px; padding: 4px; border: 1px solid var(--border-strong); border-radius: 9px; background: var(--surface); box-shadow: var(--shadow); }
.outline-add-item { display: flex; align-items: flex-start; gap: 9px; width: 100%; padding: 7px 9px; border-radius: 6px; text-align: left; }
.outline-add-item:hover { background: var(--surface-2); }
.outline-add-item .outline-dot { margin-top: 5px; }
.outline-add-text strong { display: block; font-size: 12px; font-weight: 600; }
.outline-add-text small { display: block; margin-top: 1px; color: var(--text-3); font-size: 10.5px; }
/* 工具行里的轻量按钮（展开/收起、新建/删除子任务）：有边框才看得出可点 */
.outline-link { padding: 4px 9px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--text-2); font-size: 11.5px; }
.outline-link:hover { color: var(--primary-strong); border-color: var(--primary); background: var(--primary-soft); }
.outline-link:disabled { opacity: .35; pointer-events: none; }
.outline-link.danger:hover { color: var(--fail); border-color: var(--fail); background: var(--fail-soft); }
.outline-subflows { display: flex; align-items: center; gap: 4px; color: var(--text-2); font-size: 11.5px; }
.outline-subflows-label { color: var(--text-3); }
.outline-subflows select { max-width: 190px; padding: 4px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 11.5px; }
.outline-error { margin: 8px 12px 0; padding: 8px 10px; border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11.5px; overflow-wrap: anywhere; }

/* 行列表：无边框列表式（63 项长流程不再像 63 个卡片），hover/选中才出底色，左侧色点表示类型 */
.outline-rows { flex: 1; min-height: 0; overflow-y: auto; padding: 6px 10px 28px; }
.outline-row, .outline-group {
  display: flex;
  align-items: center;
  gap: 7px;
  min-height: 32px;
  margin: 0;
  padding-right: 8px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
}
.outline-row { position: relative; cursor: pointer; }
.outline-row:hover { background: var(--surface-2); }
.outline-row.selected { background: var(--primary-soft); }
.outline-row.selected::before { content: ""; position: absolute; left: 0; top: 6px; bottom: 6px; width: 2px; border-radius: 2px; background: var(--primary); }
.outline-row.droppable, .outline-group.droppable { background: var(--primary-soft); box-shadow: inset 0 0 0 1px var(--primary); }
.outline-toggle { flex: none; width: 18px; height: 20px; padding: 0; border: none; background: none; color: var(--text-3); font-size: 10px; }
.outline-toggle:hover { color: var(--text); }
.outline-toggle-leaf { width: 18px; height: 20px; }
/* 类型色点：测试项用主题色，控制节点各用状态色（颜色只在需要辨识的地方出现） */
.outline-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: var(--text-3); }
.dot-test { background: color-mix(in srgb, var(--primary-strong) 60%, transparent); }
.dot-condition { background: var(--warning); }
.dot-parallel { background: var(--running); }
.dot-loop { background: var(--accent); }
.dot-subflow { background: var(--pass); }
/* 组头（TRUE / FALSE / 分支 / 循环体）：小标题式，右侧一条淡线把分组隔开 */
.outline-group { min-height: 24px; margin-top: 2px; color: var(--text-3); font-size: 10.5px; letter-spacing: .3px; }
.outline-group::after { content: ""; flex: 1; height: 1px; margin-left: 4px; background: var(--border); }
.outline-group-chip { flex: none; font-weight: 700; }
.outline-group-true .outline-group-chip { color: var(--pass); }
.outline-group-false .outline-group-chip { color: var(--warning); }
.outline-group-branch .outline-group-chip { color: var(--running); }
.outline-group-loop .outline-group-chip { color: var(--accent); }
/* 控制节点的文字标签（测试项不显示，避免满屏重复） */
.outline-type-chip { flex: none; padding: 1px 5px; border-radius: 4px; background: var(--surface-3); color: var(--text-2); font-size: 10px; font-weight: 600; }
.outline-name { flex: 0 1 auto; overflow: hidden; color: var(--text); font-size: 12.5px; text-overflow: ellipsis; white-space: nowrap; }
.outline-summary { flex: 1 1 auto; overflow: hidden; color: var(--text-3); font-size: 10.5px; text-align: right; text-overflow: ellipsis; white-space: nowrap; }
/* hover / 选中时行尾长出一排操作按钮：给摘要让出位置，避免把摘要挤成半截 */
.outline-row:hover .outline-summary, .outline-row.selected .outline-summary { padding-right: 86px; }
/* 行内操作：hover 或选中才出现，图标式无边框 */
.outline-row-actions { display: none; flex: none; gap: 1px; }
.outline-row:hover .outline-row-actions, .outline-row.selected .outline-row-actions { display: flex; }
.outline-row-actions button { width: 21px; height: 21px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 11px; }
.outline-row-actions button:hover { background: var(--surface-3); color: var(--text); }
.outline-row-actions button:disabled { opacity: .25; }
.outline-row-actions button.danger:hover { color: var(--fail); background: var(--fail-soft); }
/* v1 步骤列表：序号做成圆点（像工序清单），可展开这条步骤的动作明细 */
.step-index {
  flex: none;
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border: 1px solid var(--border-strong);
  border-radius: 50%;
  background: var(--surface);
  color: var(--text-2);
  font-family: var(--mono);
  font-size: 9.5px;
  font-weight: 700;
}
.step-row.selected .step-index, .step-row:hover .step-index { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); }
.step-row .outline-name { flex: 1 1 auto; }
.step-row .outline-summary { flex: 0 1 auto; max-width: 46%; }
.step-actions { margin: 1px 0 4px 44px; padding: 4px 0 4px 10px; border-left: 1px solid var(--border); }
.step-action { display: flex; align-items: center; gap: 8px; padding: 4px 8px; border-radius: 5px; color: var(--text-2); font-size: 11px; cursor: pointer; }
.step-action:hover { background: var(--surface-2); color: var(--text); }
.step-action-index { flex: none; width: 16px; color: var(--text-3); font-family: var(--mono); font-size: 10px; text-align: right; }
.step-action-type { flex: none; min-width: 92px; color: var(--text-2); }
.step-action-text { flex: 1 1 auto; overflow: hidden; color: var(--text-3); font-family: var(--mono); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.step-action-empty { padding: 4px 8px; color: var(--text-3); font-size: 11px; }
.outline-empty { padding: 48px 16px; color: var(--text-3); text-align: center; font-size: 12px; }

.outline-detail { min-width: 0; padding: 14px; overflow-y: auto; background: var(--surface); }
.outline-detail-empty { padding: 40px 12px; color: var(--text-3); text-align: center; }
.outline-detail-empty strong { display: block; color: var(--text-2); font-size: 12.5px; }
.outline-detail-empty p { margin-top: 10px; font-size: 11.5px; line-height: 1.7; }
@media (max-width: 1100px) {
  .outline-editor { grid-template-columns: minmax(0, 1fr); grid-template-rows: minmax(0, 1fr) auto; }
  .outline-main { border-right: none; border-bottom: 1px solid var(--border); }
  .outline-detail { max-height: 320px; }
}
</style>
