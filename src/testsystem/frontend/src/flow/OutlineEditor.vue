<script setup lang="ts">
/**
 * 大纲树编辑器：递归流程树（测试项/条件/并行/循环/子流程）渲染为可折叠缩进大纲，
 * 点选节点在右侧详情面板（Inspector）编辑，拖拽行排序或移入容器内部。
 * 替代旧 Vue Flow 画布与步骤列表：同一份 FlowDefinition 草稿，编辑仍是不可变路径更新；
 * 每次编辑只做一遍 O(n) 行扁平化遍历（无整树拷贝、无自动布局），大流程下每键流畅。
 * v1（步骤式）草稿可直接编辑且保持 v1——只有引入控制节点时才升级为 v2。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from "vue";
import Inspector from "./Inspector.vue";
import OutlineActionList from "./OutlineActionList.vue";
import TypeAdder from "./TypeAdder.vue";
import ClipboardPasteButton from "./ClipboardPasteButton.vue";
import { copyNodeToClipboard, flowClipboard } from "./clipboard";
import { protocolLabel } from "../lib/constants";
import { DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS } from "../lib/deviceDiagnostics";
import { commItems } from "../stores/commItems";
import { confirmDialog } from "../stores/confirm";
import { modalStack } from "../stores/modals";
import { toast } from "../stores/toast";
import {
  clone,
  collectNodeEntries,
  createId,
  createNode,
  currentStepsPath,
  duplicateFlowNode,
  findSubflowReferences,
  getAt,
  insertNode,
  insertNodeCopy,
  moveNode,
  pathId,
  pathKey,
  prepareNodeForInsert,
  removeNode,
  reorderSequence,
  updateNode,
} from "./model";
import type { NodeEntry } from "./model";
import type { FlowDefinition, FlowNode as AstNode, NodeType, Path } from "./types";
import { nodeLabels, operatorLabels } from "./types";
import { actionSummary, actionTitle } from "./actionText";
import { nodeSentence } from "./sentence";
import { STEP_TEMPLATES } from "./templates";
import type { StepTemplate } from "./templates";
import StepTemplateWizard from "./StepTemplateWizard.vue";
import { outlineCollapsed as collapsed, outlineExpandedSteps as expandedSteps } from "./outlineState";
import { openTypeMenu } from "./typeMenu";

const props = defineProps<{ draft: any; flowKey?: number | null }>();
const emit = defineEmits<{ change: [draft: any] }>();

function emitChange(next: FlowDefinition) {
  emit("change", next);
}

const isV1 = computed(() => Number(props.draft?.schema_version || 1) === 1);

/** 简易 / 专家模式（仅 V2 控制流生效；V1 步骤式保持原样）。简易模式隐藏 ID 与未改动的高级项，诊断参数始终显示。 */
const SIMPLE_STORAGE_KEY = "testsystem.flowV2SimpleMode";
const simpleMode = ref(true);
try {
  if (globalThis.localStorage?.getItem(SIMPLE_STORAGE_KEY) === "0") simpleMode.value = false;
} catch {
  /* 本地存储不可用时用默认值 */
}
function setSimpleMode(value: boolean) {
  simpleMode.value = value;
  try {
    globalThis.localStorage?.setItem(SIMPLE_STORAGE_KEY, value ? "1" : "0");
  } catch {
    /* 忽略 */
  }
}
const v2Simple = computed(() => !isV1.value && simpleMode.value);

// ---------- 添加节点菜单（一个「＋ 添加节点」下拉，替代「类型下拉 + 按钮」两个控件） ----------
const addMenuOpen = ref(false);
const templateMenuOpen = ref(false);
/** 工具行「⋯」菜单：展开/收起与键盘快捷键说明，收进一个轻菜单，工具行更干净。 */
const moreMenuOpen = ref(false);
const addMenuHints: Record<NodeType, string> = {
  test: "一次请求/动作 + 判定",
  condition: "TRUE / FALSE 两个分支",
  parallel: "多分支同时执行",
  loop: "按次数或条件重复",
  subflow: "复用另一段流程",
};

function closeToolbarMenus() {
  addMenuOpen.value = false;
  templateMenuOpen.value = false;
  moreMenuOpen.value = false;
}
onMounted(() => {
  document.addEventListener("click", closeToolbarMenus);
  document.addEventListener("keydown", onKeydown);
});
onBeforeUnmount(() => {
  document.removeEventListener("click", closeToolbarMenus);
  document.removeEventListener("keydown", onKeydown);
});

// ---------- 当前编辑的流程（主流程或某个子任务） ----------
const currentFlow = ref("main");
// 变量下拉据此收集当前子任务里的流程变量与已读取信号（主流程/子任务作用域不同）
provide("flowScope", currentFlow);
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
  subflowError.value = "";
  searchQuery.value = "";
  summaryOpen.value = false;
  renamingPath.value = null;
  closeToolbarMenus();
});

/** 结构性操作（删除/移动/复制/拖放）后选中与折叠状态的下标都失效：
 *  路径仍然“能找到节点”，但已经是另一个节点了——继续在 Inspector 里编辑会改错对象。
 *  统一清空选中与折叠状态，让用户重新点选。 */
function resetSelectionAfterRestructure() {
  selectedPath.value = null;
  collapsed.value = new Set();
  expandedSteps.value = new Set();
}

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

/** 行间插入线：任意序列边界都能插入节点（含空序列与组内）。 */
interface OutlineInsertRow {
  kind: "insert";
  key: string;
  /** 插入目标序列的路径 */
  sequencePath: Path;
  /** 插入到该序列的下标 */
  index: number;
  depth: number;
}

type OutlineRow = OutlineNodeRow | OutlineGroupRow | OutlineInsertRow;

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
  if (row.kind !== "node") return;
  const next = new Set(collapsed.value);
  if (next.has(row.key)) next.delete(row.key);
  else next.add(row.key);
  collapsed.value = next;
}

// ---------- v1 步骤列表：动作明细就地展开（步骤式流程没有容器，展开/收起作用在这里） ----------

function hasActions(node: AstNode): boolean {
  return (node.actions || []).length > 0;
}

function toggleStepActions(row: OutlineRow) {
  if (row.kind !== "node") return;
  const next = new Set(expandedSteps.value);
  if (next.has(row.key)) next.delete(row.key);
  else next.add(row.key);
  expandedSteps.value = next;
}

/** 一条动作的一行摘要（步骤列表展开后每行显示：类型 + 关键参数）。 */

/** 展开/收起对有内容可折叠的流程才有意义：v1 看步骤的动作明细，v2 看容器节点与测试项动作。 */
const canFold = computed(() => (visibleRows.value as OutlineNodeRow[]).some((row) => {
  if (row.kind !== "node") return false;
  if (isV1.value) return hasActions(row.node);
  return row.expandable || (row.type === "test" && hasActions(row.node));
}));

function expandAll() {
  const rows = visibleRows.value as OutlineNodeRow[];
  if (isV1.value) {
    expandedSteps.value = new Set(rows
      .filter((row) => row.kind === "node" && hasActions(row.node))
      .map((row) => row.key));
    return;
  }
  collapsed.value = new Set();
  // v2 的测试项也能展开动作明细：一次把容器与测试项都展开
  expandedSteps.value = new Set(rows
    .filter((row) => row.kind === "node" && row.type === "test" && hasActions(row.node))
    .map((row) => row.key));
}

function collapseAll() {
  if (isV1.value) {
    expandedSteps.value = new Set();
    return;
  }
  expandedSteps.value = new Set();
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

const visibleRows = computed<OutlineRow[]>(() => {
  const rows: OutlineRow[] = [];
  function insertRow(sequencePath: Path, index: number, depth: number): OutlineInsertRow {
    return { kind: "insert", key: `insert:${pathKey(sequencePath)}:${index}`, sequencePath, index, depth };
  }
  function walk(sequence: AstNode[], sequencePath: Path, depth: number, groupLabel?: string, groupTone?: ChildGroup["tone"]) {
    const list = sequence || [];
    // 序列最前面（含空序列）也有一个插入点：可以在第一项之前插入
    rows.push(insertRow(sequencePath, 0, depth));
    list.forEach((node, index) => {
      const path = [...sequencePath, index];
      const type = (node.type || "test") as NodeType;
      const key = pathKey(path);
      const groups = childGroups(node, path);
      const expanded = groups.length > 0 && !collapsed.value.has(key);
      rows.push({ kind: "node", key, path, node, type, depth, expandable: groups.length > 0, expanded, groupLabel, groupTone });
      if (expanded) {
        for (const group of groups) {
          rows.push({
            kind: "group",
            key: `${key}>${pathKey(group.stepsPath)}`,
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
      }
      // 每一项后面都是一个插入点：插到这项之后（容器展开时在它最后一个子组之后）
      rows.push(insertRow(sequencePath, index + 1, depth));
    });
  }
  // 步骤/子任务结构异常（JSON 手改坏了）时不要整页崩：按空序列处理，用户仍能切回 JSON 修
  let root: AstNode[] = [];
  try {
    const value = getAt<AstNode[]>(props.draft, rootStepsPath.value);
    root = Array.isArray(value) ? value : [];
  } catch {
    root = [];
  }
  walk(root, rootStepsPath.value, 0);
  return rows;
});

/** 当前流程是否已有节点（空流程只剩插入线，空状态提示按它显示）。 */
const hasNodes = computed(() => visibleRows.value.some((row) => row.kind === "node"));

// ---------- 摘要与操作 ----------

const DIAG_TOTAL = DIAG_CONTROLS.length + DIAG_MONITORS.length + DIAG_INFOS.length;

/** 诊断弹窗配置摘要：选了整个诊断状态显示「整」个，否则显示勾选数量；没配不显示。 */
function diagParamSummary(node: AstNode): string {
  const count = Array.isArray(node.diagnostic_params) ? node.diagnostic_params.length : 0;
  if (!count) return "";
  return count >= DIAG_TOTAL ? "诊断弹窗：整个" : `诊断弹窗：${count} 项`;
}

function summaryOf(node: AstNode, type: NodeType): string {
  if (type === "test") {
    const comm = node.comm ? commItems.items.find((item) => item.name === node.comm)?.label || node.comm : "";
    return [protocolLabel(node.protocol), comm, `${(node.actions || []).length} 动作`, diagParamSummary(node)].filter(Boolean).join(" · ");
  }
  if (type === "condition") {
    const condition = node.condition;
    const expression = condition
      ? `${String(condition.actual)} ${operatorLabels[condition.operator] || condition.operator || ""} ${String(condition.expected)}`.trim()
      : "";
    return [expression, `TRUE ${(node.then || []).length} · FALSE ${(node.else || []).length}`].filter(Boolean).join(" · ");
  }
  if (type === "parallel") return `${(node.branches || []).length} 路并行 · 最多 ${node.max_workers ?? 2} 线程`;
  if (type === "loop") return node.mode === "count" ? `固定 ${node.count} 次 · 上限 ${node.max_iterations}` : `WHILE · 上限 ${node.max_iterations}`;
  if (type === "subflow") return `调用 ${node.subflow || "?"}`;
  return "";
}

function isFirstSibling(row: OutlineRow): boolean {
  if (row.kind !== "node") return true;
  return Number(row.path[row.path.length - 1]) === 0;
}

function isLastSibling(row: OutlineRow): boolean {
  if (row.kind !== "node") return true;
  try {
    const sequence = getAt<AstNode[]>(props.draft, row.path.slice(0, -1));
    return Number(row.path[row.path.length - 1]) === sequence.length - 1;
  } catch {
    return true;
  }
}

function moveSibling(row: OutlineRow, direction: -1 | 1) {
  if (row.kind !== "node") return;
  const sequencePath = row.path.slice(0, -1);
  const index = Number(row.path[row.path.length - 1]);
  const sequence = getAt<AstNode[]>(props.draft, sequencePath);
  const target = index + direction;
  if (target < 0 || target >= sequence.length) return;
  const order = sequence.map((_, i) => i);
  [order[index], order[target]] = [order[target], order[index]];
  emitChange(reorderSequence(props.draft, sequencePath, order));
  resetSelectionAfterRestructure();
  // 移动后选中跟着节点走：连续按 Alt+↑/↓ 可以一路移动，不用重新点选
  selectedPath.value = [...sequencePath, target];
}

function removeAt(path: Path) {
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]);
  let remaining = 0;
  let nextIndex = 0;
  try {
    const sequence = getAt<AstNode[]>(props.draft, sequencePath);
    remaining = Math.max(0, sequence.length - 1);
    nextIndex = index < sequence.length - 1 ? index : Math.max(0, index - 1);
  } catch {
    remaining = 0;
  }
  emitChange(removeNode(props.draft, path));
  resetSelectionAfterRestructure();
  // 删除后选中原位置的下一个节点（删的是最后一个就选前一个）：可以连续按 Delete 清理
  if (remaining > 0) selectedPath.value = [...sequencePath, Math.min(nextIndex, remaining - 1)];
}

/** 复制节点（递归重生成内部 ID），插到原节点之后；容器节点也能整体复制。 */
function duplicateAt(path: Path) {
  const original = getAt<AstNode>(props.draft, path);
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]) + 1;
  const copy = duplicateFlowNode(original);
  emitChange(insertNode(props.draft, sequencePath, index, copy));
  // 插入点后面的容器下标都变了：折叠状态先清掉，选中落到副本上
  resetSelectionAfterRestructure();
  selectedPath.value = [...sequencePath, index];
}

/** 复制整个步骤/节点（含动作、分支、引用子任务）到跨脚本剪贴板。 */
function copyCrossScriptNode(node: AstNode) {
  copyNodeToClipboard(node, { scriptName: props.draft?.name, definition: props.draft });
}

/** 把剪贴板里的整步骤/节点粘贴到指定序列与下标（保留原名、重生成内部 ID、子任务冲突自动改名）。 */
function pasteClipboardNodeAt(sequencePath: Path, index: number) {
  const item = flowClipboard.value;
  if (!item || item.kind !== "node" || !item.node) return;
  let seq: AstNode[] = [];
  try {
    seq = getAt<AstNode[]>(props.draft, sequencePath) || [];
  } catch {
    seq = [];
  }
  const target = Math.min(Math.max(index, 0), seq.length);
  const next = insertNodeCopy(props.draft, sequencePath, target, item.node, item.subflows || {});
  emitChange(next);
  resetSelectionAfterRestructure();
  selectedPath.value = [...sequencePath, target];
}

function pasteClipboardNodeAtEnd() {
  let len = 0;
  try {
    len = (getAt<AstNode[]>(props.draft, rootStepsPath.value) || []).length;
  } catch {
    len = 0;
  }
  pasteClipboardNodeAt(rootStepsPath.value, len);
}

// ---------- 自然语言流程摘要 / 测试项模板向导（V2 友好体验） ----------

const summaryOpen = ref(false);
watch(simpleMode, (value) => {
  // 专家模式专注字段编辑：关掉自然语言摘要，避免占版面
  if (!value) summaryOpen.value = false;
});
const summaryEntries = computed<NodeEntry[]>(() => collectNodeEntries(
  props.draft,
  rootStepsPath.value,
  currentFlow.value === "main" ? "主流程" : "子任务",
));

const wizardOpen = ref(false);
const wizardTemplate = ref<StepTemplate | null>(null);
const wizardProtocol = ref("simulator");
const wizardComm = ref<string | undefined>(undefined);

/** 新测试项默认沿用当前流程里最后一个测试项的协议/通讯项。 */
function inheritedTestConfig(): { protocol: string; comm?: string } {
  let entries: NodeEntry[] = [];
  try {
    entries = collectNodeEntries(props.draft, rootStepsPath.value, "");
  } catch {
    entries = [];
  }
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const node = entries[i].node;
    if ((node.type || "test") === "test" && node.protocol) {
      return { protocol: node.protocol, comm: node.comm };
    }
  }
  return { protocol: "simulator", comm: undefined };
}

function openTemplate(templateId: string) {
  const template = STEP_TEMPLATES.find((item) => item.id === templateId);
  if (!template) return;
  const inherited = inheritedTestConfig();
  wizardProtocol.value = inherited.protocol;
  wizardComm.value = inherited.comm;
  wizardTemplate.value = template;
  wizardOpen.value = true;
  templateMenuOpen.value = false;
}

function submitTemplate(node: AstNode) {
  let sequence: AstNode[] = [];
  try {
    sequence = getAt<AstNode[]>(props.draft, rootStepsPath.value) || [];
  } catch {
    sequence = [];
  }
  const at = sequence.length;
  emitChange(insertNode(props.draft, rootStepsPath.value, at, node));
  resetSelectionAfterRestructure();
  selectedPath.value = [...rootStepsPath.value, at];
  wizardOpen.value = false;
  wizardTemplate.value = null;
}

/** 添加节点：v1 草稿引入控制节点时升级为 v2；首个子流程节点自动补一个示例子任务。
 *  index 省略时追加到序列末尾；autoRename 用于行间插入 / 键盘插入后直接改名。 */
function addNodeAt(type: NodeType, sequencePath: Path, index?: number, autoRename = false) {
  const prepared = prepareNodeForInsert(props.draft, type);
  const base: FlowDefinition = prepared.base;
  let sequence: AstNode[] = [];
  try {
    sequence = getAt<AstNode[]>(base, sequencePath);
  } catch {
    sequence = [];
  }
  const target = index ?? sequence.length;
  const node = prepared.node;
  emitChange(insertNode(base, sequencePath, target, node));
  // 插入点后面的容器下标都变了：折叠状态清掉，选中落到新节点
  resetSelectionAfterRestructure();
  selectedPath.value = [...sequencePath, target];
  if (autoRename && type === "test") {
    nextTick(() => beginRenameAt([...sequencePath, target], node.name));
  }
}

// ---------- 就地重命名 ----------

const renamingPath = ref<Path | null>(null);
const renameDraft = ref("");

function beginRenameAt(path: Path, name: string) {
  renamingPath.value = [...path];
  renameDraft.value = name || "";
  nextTick(() => {
    const input = document.getElementById("outline-rename") as HTMLInputElement | null;
    input?.focus();
    input?.select();
  });
}

function beginRename(row: OutlineRow) {
  if (row.kind !== "node") return;
  beginRenameAt(row.path, row.node.name || "");
}

function commitRename() {
  const path = renamingPath.value;
  if (!path) return;
  const name = renameDraft.value.trim();
  renamingPath.value = null;
  if (!name) return;
  emitChange(updateNode(props.draft, path, (node) => ({ ...node, name })));
}

function cancelRename() {
  renamingPath.value = null;
}

// ---------- 搜索跳转：长流程里按名称 / 动作内容定位节点 ----------

const searchQuery = ref("");

function searchTextOf(node: AstNode): string {
  const type = (node.type || "test") as NodeType;
  const condition = node.condition;
  const parts = [
    node.name || "",
    nodeLabels[type] || "",
    type === "subflow" ? String(node.subflow || "") : "",
    condition ? [condition.actual, condition.operator, condition.expected].map((value) => value === undefined ? "" : String(value)).join(" ") : "",
    ...(node.actions || []).map((action) => `${actionTitle(action)} ${actionSummary(action)}`),
  ];
  return parts.join(" ").toLowerCase();
}

const searchMatches = computed<NodeEntry[]>(() => {
  const query = searchQuery.value.trim().toLowerCase();
  if (!query) return [];
  return collectNodeEntries(
    props.draft,
    rootStepsPath.value,
    currentFlow.value === "main" ? "主流程" : "子任务",
  ).filter((entry) => searchTextOf(entry.node).includes(query));
});

const searchPreview = computed(() => searchMatches.value.slice(0, 12));

/** 搜索结果的第二行：名称命中显示位置，动作命中显示那条动作。 */
function searchHint(entry: NodeEntry): string {
  const query = searchQuery.value.trim().toLowerCase();
  if ((entry.node.name || "").toLowerCase().includes(query)) return entry.scope;
  const action = (entry.node.actions || []).find((item) => `${actionTitle(item)} ${actionSummary(item)}`.toLowerCase().includes(query));
  if (action) return `动作：${actionTitle(action)} · ${actionSummary(action)}`;
  if (entry.node.type === "condition") return "条件判断";
  if (entry.node.type === "subflow") return `子任务：${entry.node.subflow || "?"}`;
  return entry.scope;
}

function jumpTo(entry?: NodeEntry) {
  if (!entry) return;
  // 匹配点可能藏在折叠的容器里：先全部展开，再滚动到节点
  collapsed.value = new Set();
  if ((entry.node.actions || []).length) {
    expandedSteps.value = new Set([...expandedSteps.value, pathKey(entry.path)]);
  }
  selectedPath.value = entry.path;
  searchQuery.value = "";
  nextTick(() => document.getElementById(pathId(entry.path))?.scrollIntoView({ block: "center" }));
}

function onSearchKeydown(event: KeyboardEvent) {
  if (event.key === "Enter") {
    event.preventDefault();
    jumpTo(searchPreview.value[0]);
  } else if (event.key === "Escape") {
    event.preventDefault();
    searchQuery.value = "";
  }
}

// ---------- 选中行与键盘快捷键 ----------

const selectedRow = computed<OutlineNodeRow | null>(() => {
  if (!selectedPath.value) return null;
  return (visibleRows.value as OutlineRow[])
    .find((row): row is OutlineNodeRow => row.kind === "node" && row.key === selectedKey.value) || null;
});

function moveSelection(direction: -1 | 1) {
  const rows = (visibleRows.value as OutlineRow[]).filter((row): row is OutlineNodeRow => row.kind === "node");
  const index = rows.findIndex((row) => row.key === selectedKey.value);
  const target = rows[index + direction];
  if (!target) return;
  selectedPath.value = target.path;
  nextTick(() => document.getElementById(pathId(target.path))?.scrollIntoView({ block: "nearest" }));
}

function insertAfterSelected(type: NodeType) {
  const row = selectedRow.value;
  if (!row) return;
  addNodeAt(type, row.path.slice(0, -1), Number(row.path[row.path.length - 1]) + 1, type === "test");
}

function insertIntoSelectedContainer(type: NodeType) {
  const row = selectedRow.value;
  if (!row) return;
  const groups = childGroups(row.node, row.path);
  if (!groups.length) {
    insertAfterSelected(type);
    return;
  }
  // Ctrl+Enter：插到容器的第一个子组（TRUE / 分支 A / 循环体）开头
  addNodeAt(type, groups[0].stepsPath, 0, type === "test");
}

function isEditableTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  return !!element?.closest("input, textarea, select, [contenteditable='true']");
}

function isInteractiveTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  return !!element?.closest("button, a");
}

function onKeydown(event: KeyboardEvent) {
  // 弹窗 / 类型菜单 / 输入框里不接管按键：让弹窗、原生撤销和表单输入正常工作
  if (modalStack.length > 0 || openTypeMenu.value !== null) return;
  if (isEditableTarget(event.target)) return;
  const ctrl = event.ctrlKey || event.metaKey;
  if (ctrl && event.key.toLowerCase() === "c" && selectedRow.value && !window.getSelection()?.toString()) {
    event.preventDefault();
    copyCrossScriptNode(selectedRow.value.node);
    return;
  }
  if (ctrl && event.key.toLowerCase() === "v") {
    const item = flowClipboard.value;
    if (!item || item.kind !== "node" || !item.node) return;
    event.preventDefault();
    if (selectedRow.value) {
      const seqPath = selectedRow.value.path.slice(0, -1);
      const idx = Number(selectedRow.value.path[selectedRow.value.path.length - 1]) + 1;
      pasteClipboardNodeAt(seqPath, idx);
    } else {
      pasteClipboardNodeAtEnd();
    }
    return;
  }
  if (isInteractiveTarget(event.target)) return;
  if (event.key === "F2") {
    const row = selectedRow.value;
    if (!row) return;
    event.preventDefault();
    beginRename(row);
    return;
  }
  if (event.key === "Escape") {
    if (selectedPath.value) {
      event.preventDefault();
      selectedPath.value = null;
    }
    return;
  }
  if (!selectedRow.value) return;
  const key = event.key;
  if ((event.ctrlKey || event.metaKey) && key.toLowerCase() === "d") {
    event.preventDefault();
    if (selectedPath.value) duplicateAt(selectedPath.value);
    return;
  }
  if (key === "Delete" || key === "Backspace") {
    if (event.repeat) return;
    event.preventDefault();
    if (selectedPath.value) removeAt(selectedPath.value);
    return;
  }
  if (key === "Enter") {
    event.preventDefault();
    if (event.ctrlKey || event.metaKey) insertIntoSelectedContainer("test");
    else if (!event.altKey && !event.shiftKey) insertAfterSelected("test");
    return;
  }
  if (event.altKey && (key === "ArrowUp" || key === "ArrowDown")) {
    event.preventDefault();
    if (selectedRow.value) moveSibling(selectedRow.value, key === "ArrowUp" ? -1 : 1);
    return;
  }
  if (!event.ctrlKey && !event.metaKey && !event.altKey && (key === "ArrowUp" || key === "ArrowDown")) {
    event.preventDefault();
    moveSelection(key === "ArrowUp" ? -1 : 1);
  }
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
  if (pressedOnControl || row.kind !== "node") {
    event.preventDefault();
    return;
  }
  draggingPath.value = row.path;
  event.dataTransfer?.setData("text/pilot-outline", row.key);
  if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
}

/** 行的 drop 语义：插入线 → 该位置；组头 → 追加进组；容器节点 → 进第一个子组；叶子 → 插到它后面。 */
function dropTargetOf(row: OutlineRow): { sequencePath: Path; index: number } | null {
  if (row.kind === "insert") {
    return { sequencePath: row.sequencePath, index: row.index };
  }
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
    // 移动后所有下标都可能变：折叠与选中先清空（清空即全部展开，目标位置可见）
    resetSelectionAfterRestructure();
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
    resetSelectionAfterRestructure();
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
              <div class="outline-add-hint">追加到当前流程末尾；行间 ＋ 可插入任意位置</div>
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
          <!-- 测试项模板向导（仅 V2）：选常用场景模板，填关键输入生成测试项 -->
          <div v-if="!isV1" class="outline-add" @click.stop>
            <button
              type="button"
              class="outline-tool outline-add-trigger"
              :class="{ open: templateMenuOpen }"
              title="用常用测试项模板快速添加测试项"
              @click="templateMenuOpen = !templateMenuOpen; addMenuOpen = false"
            >＋ 测试项模板 <span class="outline-add-caret">▾</span></button>
            <div v-if="templateMenuOpen" class="outline-add-menu outline-template-menu">
              <div class="outline-add-hint">选一个常用场景，填两三个关键输入即可生成测试项</div>
              <button
                v-for="template in STEP_TEMPLATES"
                :key="template.id"
                type="button"
                class="outline-add-item"
                @click="openTemplate(template.id)"
              >
                <span class="outline-add-text">
                  <strong>{{ template.name }}</strong>
                  <small>{{ template.description }}</small>
                </span>
              </button>
            </div>
          </div>
          <div class="outline-node-paste-wrap" @click.stop>
            <ClipboardPasteButton kind="node" label="粘贴步骤/节点" class="outline-node-paste-btn" @paste="pasteClipboardNodeAtEnd" />
          </div>
          <!-- 搜索跳转：长流程按名称 / 动作内容定位节点 -->
          <div class="outline-search-wrap">
            <input
              v-model="searchQuery"
              class="outline-search"
              placeholder="搜索节点 / 动作…"
              spellcheck="false"
              @keydown="onSearchKeydown"
            >
            <button v-if="searchQuery" type="button" class="outline-search-clear" title="清空搜索" @click="searchQuery = ''">×</button>
            <div v-if="searchQuery" class="outline-search-menu">
              <button
                v-for="entry in searchPreview"
                :key="entry.path.join('.')"
                type="button"
                class="outline-search-item"
                @click="jumpTo(entry)"
              >
                <span class="outline-dot" :class="`dot-${(entry.node.type || 'test')}`" />
                <span class="outline-search-text">
                  <strong>{{ entry.node.name || "（未命名）" }}</strong>
                  <small>{{ searchHint(entry) }}</small>
                </span>
              </button>
              <div v-if="!searchMatches.length" class="outline-search-empty">没有匹配的节点或动作</div>
              <div v-else-if="searchMatches.length > searchPreview.length" class="outline-search-more">
                还有 {{ searchMatches.length - searchPreview.length }} 项，继续输入缩小范围
              </div>
            </div>
          </div>
        </div>
        <div class="outline-toolbar-right">
          <div v-if="!isV1" class="outline-subflows" @click.stop>
            <select
              :value="currentFlow"
              aria-label="选择子任务"
              title="要编辑主流程还是某个子任务"
              @change="subflowError = ''; currentFlow = ($event.target as HTMLSelectElement).value; selectedPath = null"
            >
              <option value="main">主流程</option>
              <option v-for="(subflow, id) in draft.subflows" :key="id" :value="id">{{ subflow.name }} · {{ id }}</option>
            </select>
            <button type="button" class="outline-icon-btn" title="新建子任务" aria-label="新建子任务" @click="addSubflow">＋</button>
            <button v-if="currentFlow !== 'main'" type="button" class="outline-icon-btn danger" title="删除当前子任务" aria-label="删除当前子任务" @click="deleteCurrentSubflow">×</button>
          </div>
          <button
            v-if="v2Simple"
            type="button"
            class="outline-link"
            :class="{ active: summaryOpen }"
            :disabled="!hasNodes"
            title="用自然语言查看整条流程，点击条目跳到对应节点"
            @click="summaryOpen = !summaryOpen"
          >流程摘要</button>
          <div v-if="!isV1" class="outline-mode-seg" role="group" aria-label="编辑模式">
            <button
              type="button"
              :class="{ active: simpleMode }"
              title="简易模式：显示常用字段与自然语言摘要"
              @click="setSimpleMode(true)"
            >简易</button>
            <button
              type="button"
              :class="{ active: !simpleMode }"
              title="专家模式：显示全部字段，不显示流程摘要，版面更紧凑"
              @click="setSimpleMode(false)"
            >专家</button>
          </div>
          <div class="outline-help" @click.stop>
            <button
              type="button"
              class="outline-icon-btn"
              :class="{ active: moreMenuOpen }"
              title="更多工具：展开 / 收起 / 快捷键"
              aria-label="更多工具"
              @click="moreMenuOpen = !moreMenuOpen"
            >⋯</button>
            <div v-if="moreMenuOpen" class="outline-more-menu">
              <button type="button" class="outline-link" :disabled="!canFold" @click="expandAll(); moreMenuOpen = false">展开全部</button>
              <button type="button" class="outline-link" :disabled="!canFold" @click="collapseAll(); moreMenuOpen = false">收起全部</button>
              <div class="outline-shortcuts">
                <strong>键盘快捷键</strong>
                <dl>
                  <div><dt>Enter</dt><dd>在选中节点下方插入测试项</dd></div>
                  <div><dt>Ctrl + Enter</dt><dd>插入到选中容器的第一个子组</dd></div>
                  <div><dt>Ctrl + D</dt><dd>在本流程内复制选中节点</dd></div>
                  <div><dt>Ctrl + C</dt><dd>复制整个节点到其他脚本剪贴板</dd></div>
                  <div><dt>Ctrl + V</dt><dd>粘贴剪贴板里的节点/步骤（跨脚本可用）</dd></div>
                  <div><dt>Delete</dt><dd>删除选中节点</dd></div>
                  <div><dt>Alt + ↑ / ↓</dt><dd>同层上移 / 下移</dd></div>
                  <div><dt>↑ / ↓</dt><dd>切换选中节点</dd></div>
                  <div><dt>F2</dt><dd>重命名选中节点</dd></div>
                  <div><dt>Ctrl + Z</dt><dd>撤销</dd></div>
                  <div><dt>Ctrl + Shift + Z</dt><dd>重做</dd></div>
                  <div><dt>Esc</dt><dd>取消选择</dd></div>
                </dl>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div v-if="subflowError" class="outline-error">{{ subflowError }}</div>

      <!-- 自然语言流程摘要卡片：仅 V2 简易模式显示，整条流程按执行顺序翻译成中文，点条目定位 -->
      <section v-if="v2Simple && summaryOpen" class="outline-summary-card">
        <header>
          <div><strong>自然语言流程摘要</strong><span>{{ summaryEntries.length }} 个节点</span></div>
          <button type="button" class="outline-link" @click="summaryOpen = false">收起</button>
        </header>
        <ol v-if="summaryEntries.length">
          <li v-for="(entry, index) in summaryEntries" :key="entry.path.join('.')" @click="jumpTo(entry)">
            <span class="outline-summary-index">{{ index + 1 }}</span>
            <div class="outline-summary-body">
              <div class="outline-summary-title">
                <strong>{{ entry.node.name || "（未命名）" }}</strong>
                <small>{{ entry.scope }}</small>
              </div>
              <p>{{ nodeSentence(entry.node) }}</p>
            </div>
          </li>
        </ol>
        <p v-else class="outline-summary-empty">流程里还没有节点</p>
      </section>

      <div class="outline-rows" @dragover.prevent @drop="onContainerDrop">
        <template v-for="row in visibleRows" :key="row.key">
          <!-- 行间插入线：任意序列边界都能插入；＋ 直接插测试项，▾ 选节点类型；也可把拖拽的行放到这里 -->
          <div
            v-if="row.kind === 'insert'"
            class="outline-insert"
            :class="{ droppable: dropKey === row.key }"
            :style="{ '--indent': `${10 + row.depth * 20}px` }"
            @dragover.stop.prevent="dropKey = row.key"
            @dragend="dropKey = ''; draggingPath = null"
            @drop.stop="onDropAt(row)"
          >
            <button
              type="button"
              class="outline-insert-btn"
              title="在此插入测试项（选中节点后按 Enter 也可以）"
              @click.stop="addNodeAt('test', row.sequencePath, row.index, true)"
            >＋</button>
            <TypeAdder
              :options="nodeLabels"
              label="▾"
              compact
              title="选择要插入的节点类型"
              @add="(type) => addNodeAt(type as NodeType, row.sequencePath, row.index, type === 'test')"
            />
            <ClipboardPasteButton kind="node" compact label="粘贴" @paste="pasteClipboardNodeAt(row.sequencePath, row.index)" />
            <span class="outline-insert-line" />
          </div>
          <!-- 组头行：条件的 TRUE/FALSE、并行分支、循环体（drop 目标，不可选中） -->
          <div
            v-else-if="row.kind === 'group'"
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
              :id="pathId(row.path)"
              class="outline-row step-row"
              :class="{ selected: row.key === selectedKey, droppable: dropKey === row.key, 'disabled-node': row.node.disabled }"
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
              <input
                v-if="renamingPath && pathKey(renamingPath) === row.key"
                id="outline-rename"
                v-model="renameDraft"
                class="outline-rename-input"
                spellcheck="false"
                @click.stop
                @dblclick.stop
                @keydown.enter.prevent.stop="commitRename"
                @keydown.esc.prevent.stop="cancelRename"
                @blur="commitRename"
              >
              <strong v-else class="outline-name" title="双击重命名" @dblclick.stop="beginRename(row)">{{ row.node.name || "（未命名）" }}</strong>
              <span v-if="row.node.disabled" class="outline-disabled-chip" title="执行时跳过此项；在右侧详情取消屏蔽">已屏蔽</span>
              <span class="outline-summary">{{ summaryOf(row.node, "test") }}</span>
              <span class="outline-row-actions" @click.stop>
                <button type="button" title="上移" :disabled="isFirstSibling(row)" @click.stop="moveSibling(row, -1)">↑</button>
                <button type="button" title="下移" :disabled="isLastSibling(row)" @click.stop="moveSibling(row, 1)">↓</button>
                <button type="button" title="在本流程内复制节点（含分支内容）" @click.stop="duplicateAt(row.path)">⧉</button>
                <button type="button" class="node-copy-cross" title="复制整个步骤/节点到其他脚本" aria-label="复制整个步骤/节点到其他脚本" @click.stop="copyCrossScriptNode(row.node)">
                  <svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="1.5" y="3" width="8" height="10" rx="1.5"/><path d="M12 8h2.5M12.5 6l2 2-2 2"/></svg>
                </button>
                <button type="button" class="danger" title="删除节点" @click.stop="removeAt(row.path)">×</button>
              </span>
            </div>
            <div v-if="expandedSteps.has(row.key)" class="step-actions">
              <OutlineActionList
                :definition="draft"
                :node="row.node"
                :node-path="row.path"
                @change="emitChange"
                @select="selectedPath = row.path"
              />
            </div>
          </template>
          <!-- v2 节点行（测试项可展开动作明细，容器节点可折叠子组） -->
          <template v-else>
            <div
              :id="pathId(row.path)"
              class="outline-row"
              :class="[`outline-${row.type}`, { selected: row.key === selectedKey, droppable: dropKey === row.key, 'disabled-node': row.node.disabled }]"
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
              <button
                v-else-if="row.type === 'test' && hasActions(row.node)"
                type="button"
                class="outline-toggle"
                :title="expandedSteps.has(row.key) ? '收起动作明细' : '展开动作明细'"
                @click.stop="toggleStepActions(row)"
              >{{ expandedSteps.has(row.key) ? "▾" : "▸" }}</button>
              <span v-else class="outline-toggle outline-toggle-leaf"></span>
              <span v-if="row.groupLabel" class="outline-group-chip" :class="`outline-group-${row.groupTone}`">{{ row.groupLabel }}</span>
              <!-- 类型用色点表示（测试项满屏都是，不再逐行重复文字）；控制节点少见，保留文字标签 -->
              <span class="outline-dot" :class="`dot-${row.type}`" :title="nodeLabels[row.type]" />
              <span v-if="row.type !== 'test'" class="outline-type-chip">{{ nodeLabels[row.type] }}</span>
              <input
                v-if="renamingPath && pathKey(renamingPath) === row.key"
                id="outline-rename"
                v-model="renameDraft"
                class="outline-rename-input"
                spellcheck="false"
                @click.stop
                @dblclick.stop
                @keydown.enter.prevent.stop="commitRename"
                @keydown.esc.prevent.stop="cancelRename"
                @blur="commitRename"
              >
              <strong v-else class="outline-name" title="双击重命名" @dblclick.stop="beginRename(row)">{{ row.node.name || "（未命名）" }}</strong>
              <span v-if="row.node.disabled" class="outline-disabled-chip" title="执行时跳过此项；在右侧详情取消屏蔽">已屏蔽</span>
              <span v-if="!v2Simple" class="outline-summary">{{ summaryOf(row.node, row.type) }}</span>
              <span class="outline-row-actions" @click.stop>
                <button type="button" title="上移" :disabled="isFirstSibling(row)" @click.stop="moveSibling(row, -1)">↑</button>
                <button type="button" title="下移" :disabled="isLastSibling(row)" @click.stop="moveSibling(row, 1)">↓</button>
                <button type="button" title="在本流程内复制节点（含分支内容）" @click.stop="duplicateAt(row.path)">⧉</button>
                <button type="button" class="node-copy-cross" title="复制整个步骤/节点到其他脚本" aria-label="复制整个步骤/节点到其他脚本" @click.stop="copyCrossScriptNode(row.node)">
                  <svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="1.5" y="3" width="8" height="10" rx="1.5"/><path d="M12 8h2.5M12.5 6l2 2-2 2"/></svg>
                </button>
                <button type="button" class="danger" title="删除节点" @click.stop="removeAt(row.path)">×</button>
              </span>
            </div>
            <div
              v-if="v2Simple"
              class="outline-sentence"
              :class="{ full: row.key === selectedKey || (row.type === 'test' && expandedSteps.has(row.key)) }"
              :style="{ paddingLeft: `${35 + row.depth * 20}px` }"
              :title="nodeSentence(row.node)"
              @click="selectedPath = row.path"
            >
              <span class="outline-sentence-text">{{ nodeSentence(row.node) }}</span>
            </div>
            <div
              v-if="row.type === 'test' && expandedSteps.has(row.key)"
              class="step-actions"
              :style="{ marginLeft: `${44 + row.depth * 20}px` }"
            >
              <OutlineActionList
                :definition="draft"
                :node="row.node"
                :node-path="row.path"
                :simple="v2Simple"
                @change="emitChange"
                @select="selectedPath = row.path"
              />
            </div>
          </template>
        </template>
        <div v-if="!hasNodes" class="outline-empty">
          <strong>流程还是空的</strong>
          <p>用上方「＋ 添加节点」加测试项或控制节点；也可以用「＋ 测试项模板」按常用场景快速生成。</p>
          <button type="button" class="outline-tool" @click="addNodeAt('test', rootStepsPath, undefined, true)">＋ 添加第一个测试项</button>
        </div>
      </div>
      <div v-if="hasNodes && !selectedViewNode" class="outline-select-hint">点击节点在右侧编辑属性 · 双击名称改名 · 拖动可排序</div>
    </div>

    <aside v-if="selectedViewNode && selectedPath" class="outline-detail">
      <div class="outline-detail-head">
        <span>节点属性</span>
        <button type="button" class="outline-detail-close" title="关闭属性面板（Esc）" aria-label="关闭属性面板" @click="selectedPath = null">×</button>
      </div>
      <Inspector
        :definition="draft"
        :node="selectedViewNode"
        :path="selectedPath"
        :current-flow="currentFlow"
        :simple="v2Simple"
        @update="onInspectorUpdate"
        @delete="onInspectorDelete"
        @duplicate="onInspectorDuplicate"
        @add-nested="(path, type) => addNodeAt(type, path)"
        @edit-subflow="editSubflow"
        @update-definition="emitChange"
      />
    </aside>
  </div>
  <StepTemplateWizard
    :open="wizardOpen"
    :template="wizardTemplate"
    :protocol="wizardProtocol"
    :comm="wizardComm"
    @close="wizardOpen = false; wizardTemplate = null"
    @submit="submitTemplate"
  />
</template>

<style scoped>
/* 大纲编辑器：默认只有树（整宽）；选中节点后在右侧展开属性面板 */
.outline-editor {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  width: 100%;
  height: 100%;
  min-height: 0;
}
.outline-editor.has-selection { grid-template-columns: minmax(0, 1fr) minmax(300px, 340px); }
.outline-main { display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--surface); }
.outline-editor.has-selection .outline-main { border-right: 1px solid var(--border); }
.outline-toolbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 5px 8px; padding: 7px 10px; border-bottom: 1px solid var(--border); background: var(--surface); }
.outline-toolbar-left { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; }
.outline-toolbar-right { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 6px; margin-left: auto; }
.outline-tool { padding: 4px 7px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface); font-size: 11.5px; font-weight: 600; transition: background .12s, border-color .12s; }
.outline-node-paste-wrap { display: inline-flex; flex: none; }
.outline-node-paste-wrap .flow-clip-paste { padding: 4px 8px; font-size: 11.5px; font-weight: 600; }
.outline-tool:hover, .outline-tool.open { background: var(--primary-soft); border-color: var(--primary); }
.outline-tool:disabled { opacity: .4; pointer-events: none; }
/* 添加节点：触发器 + 下拉菜单（各类型的用途一句话说明） */
.outline-add { position: relative; }
.outline-add-caret { margin-left: 3px; opacity: .6; font-size: 9px; }
.outline-add-menu { position: absolute; top: calc(100% + 5px); left: 0; z-index: 20; width: min(236px, calc(100vw - 32px)); padding: 4px; border: 1px solid var(--border-strong); border-radius: 9px; background: var(--surface); box-shadow: var(--shadow); }
.outline-template-menu { width: min(320px, calc(100vw - 32px)); }
.outline-add-item { display: flex; align-items: flex-start; gap: 9px; width: 100%; padding: 7px 9px; border-radius: 6px; text-align: left; }
.outline-add-item:hover { background: var(--surface-2); }
.outline-add-item .outline-dot { margin-top: 5px; }
.outline-add-text strong { display: block; font-size: 12px; font-weight: 600; }
.outline-add-text small { display: block; margin-top: 1px; color: var(--text-3); font-size: 10.5px; }
.outline-add-hint { padding: 5px 9px 6px; margin-bottom: 2px; border-bottom: 1px solid var(--border); color: var(--text-3); font-size: 10.5px; }
/* 搜索跳转：输入框 + 结果浮层（长流程按名称 / 动作内容定位） */
.outline-search-wrap { position: relative; }
.outline-search {
  width: 150px;
  padding: 4px 20px 4px 7px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text);
  font-size: 11.5px;
}
.outline-search:focus { width: 180px; border-color: var(--primary); outline: none; }
.outline-search-clear { position: absolute; top: 50%; right: 5px; transform: translateY(-50%); width: 16px; height: 16px; padding: 0; border: none; border-radius: 50%; background: var(--surface-3); color: var(--text-3); font-size: 11px; line-height: 16px; }
.outline-search-clear:hover { color: var(--fail); }
.outline-search-menu {
  position: absolute;
  top: calc(100% + 5px);
  left: 0;
  z-index: 26;
  width: min(286px, calc(100vw - 32px));
  max-height: 330px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  background: var(--surface);
  box-shadow: var(--shadow);
}
.outline-search-item { display: flex; align-items: flex-start; gap: 8px; width: 100%; padding: 6px 8px; border-radius: 6px; text-align: left; }
.outline-search-item:hover { background: var(--surface-2); }
.outline-search-item .outline-dot { margin-top: 5px; }
.outline-search-text { min-width: 0; }
.outline-search-text strong { display: block; overflow: hidden; font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.outline-search-text small { display: block; margin-top: 1px; overflow: hidden; color: var(--text-3); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.outline-search-empty, .outline-search-more { padding: 7px 9px; color: var(--text-3); font-size: 10.5px; }
/* 工具行里的「⋯」菜单：展开 / 收起 + 键盘快捷键说明 */
.outline-help { position: relative; }
.outline-link.active { color: var(--primary-strong); border-color: var(--primary); background: var(--primary-soft); }
.outline-more-menu {
  position: absolute;
  top: calc(100% + 5px);
  right: 0;
  z-index: 26;
  display: grid;
  gap: 3px;
  width: min(272px, calc(100vw - 32px));
  padding: 8px;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  background: var(--surface);
  box-shadow: var(--shadow);
}
.outline-more-menu > .outline-link { width: 100%; text-align: left; }
.outline-shortcuts { margin-top: 4px; padding-top: 8px; border-top: 1px solid var(--border); }
.outline-shortcuts > strong { display: block; margin-bottom: 5px; color: var(--text-2); font-size: 11px; }
.outline-shortcuts dl { display: grid; gap: 3px; margin: 0; }
.outline-shortcuts dl > div { display: flex; align-items: baseline; gap: 8px; }
.outline-shortcuts dt { flex: 0 0 104px; color: var(--text-2); font-family: var(--mono); font-size: 10px; white-space: nowrap; }
.outline-shortcuts dd { margin: 0; color: var(--text-3); font-size: 10px; }
/* 工具行轻量按钮：次要操作用无边框图标按钮/幽灵按钮，减少一屏小方块 */
.outline-link { padding: 4px 7px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-2); font-size: 11.5px; }
.outline-link:hover { color: var(--primary-strong); background: var(--primary-soft); }
.outline-link.active { border-color: var(--primary); }
.outline-link:disabled { opacity: .35; pointer-events: none; }
.outline-link.danger:hover { color: var(--fail); background: var(--fail-soft); }
.outline-icon-btn { display: grid; place-items: center; width: 25px; height: 25px; padding: 0; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-3); font-size: 14px; line-height: 1; }
.outline-icon-btn:hover { background: var(--surface-3); color: var(--text); }
.outline-icon-btn.danger:hover { background: var(--fail-soft); color: var(--fail); }
.outline-icon-btn.active { background: var(--surface-3); color: var(--primary-strong); }
.outline-subflows { display: flex; align-items: center; gap: 2px; color: var(--text-2); font-size: 11px; }
.outline-subflows select { max-width: 118px; height: 26px; padding: 2px 5px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 11px; }
.outline-error { margin: 8px 12px 0; padding: 8px 10px; border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11.5px; overflow-wrap: anywhere; }
.outline-mode-seg { display: inline-flex; align-items: center; padding: 2px; border-radius: 7px; overflow: hidden; background: var(--surface-3); }
.outline-mode-seg button { padding: 2px 7px; border: none; border-radius: 5px; background: transparent; color: var(--text-3); font-size: 11px; }
.outline-mode-seg button.active { background: var(--surface); color: var(--primary-strong); font-weight: 600; box-shadow: 0 1px 2px rgba(0, 0, 0, .16); }

/* 自然语言流程摘要卡片 */
.outline-summary-card { margin: 8px 12px 0; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); overflow: hidden; }
.outline-summary-card > header { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 12px; border-bottom: 1px solid var(--border); background: var(--surface); }
.outline-summary-card > header strong { font-size: 12.5px; }
.outline-summary-card > header span { margin-left: 8px; color: var(--text-3); font-size: 10.5px; }
.outline-summary-card ol { max-height: 240px; overflow-y: auto; margin: 0; padding: 4px 6px; list-style: none; }
.outline-summary-card li { display: flex; gap: 8px; padding: 6px 6px; border-radius: 6px; cursor: pointer; }
.outline-summary-card li:hover { background: var(--surface-3); }
.outline-summary-index { flex: none; display: grid; place-items: center; width: 20px; height: 20px; margin-top: 1px; border-radius: 50%; background: var(--surface-3); color: var(--text-2); font-family: var(--mono); font-size: 9.5px; font-weight: 700; }
.outline-summary-body { min-width: 0; flex: 1; }
.outline-summary-title { display: flex; align-items: baseline; gap: 8px; }
.outline-summary-title strong { font-size: 12px; }
.outline-summary-title small { color: var(--text-3); font-size: 10px; }
.outline-summary-body p { margin: 2px 0 0; color: var(--text-2); font-size: 11.5px; line-height: 1.5; overflow-wrap: anywhere; }
.outline-summary-empty { padding: 12px; color: var(--text-3); font-size: 12px; }

/* 每行节点下方的自然语言摘要：收起单行省略，选中/展开后完整换行显示 */
.outline-sentence { display: flex; align-items: flex-start; padding: 0 8px 4px 0; color: var(--text-3); font-size: 11px; line-height: 1.5; cursor: pointer; }
.outline-sentence:hover { color: var(--text-2); }
.outline-sentence-text { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.outline-sentence.full .outline-sentence-text { white-space: normal; overflow: visible; overflow-wrap: anywhere; color: var(--text-2); }

/* 行列表：无边框列表式（63 项长流程不再像 63 个卡片），hover/选中才出底色，左侧色点表示类型 */
.outline-rows { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 12px 30px; }
.outline-row, .outline-group {
  display: flex;
  align-items: center;
  gap: 7px;
  min-height: 34px;
  margin: 0;
  padding-right: 8px;
  border: 1px solid transparent;
  border-radius: 7px;
  background: transparent;
}
.outline-row { position: relative; cursor: pointer; transition: background .12s; }
.outline-row:hover { background: var(--surface-2); }
.outline-row.selected { background: var(--primary-soft); box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--primary) 38%, transparent); }
.outline-row.selected::before { content: ""; position: absolute; left: 0; top: 6px; bottom: 6px; width: 2px; border-radius: 2px; background: var(--primary); }
/* 控制节点左侧用语义色细细标出类型，在长列表里更容易一眼分辨 */
.outline-row.outline-condition { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--warning) 70%, transparent); }
.outline-row.outline-parallel { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--running) 70%, transparent); }
.outline-row.outline-loop { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--accent) 75%, transparent); }
.outline-row.outline-subflow { box-shadow: inset 2px 0 0 color-mix(in srgb, var(--pass) 70%, transparent); }
.outline-row.selected.outline-condition,
.outline-row.selected.outline-parallel,
.outline-row.selected.outline-loop,
.outline-row.selected.outline-subflow { box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--primary) 38%, transparent), inset 2px 0 0 var(--primary); }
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
/* 组头（TRUE / FALSE / 分支 / 循环体）：轻底色条 + 右侧淡线，长流程里分组边界更清楚 */
.outline-group { min-height: 26px; margin-top: 4px; color: var(--text-2); font-size: 10.5px; letter-spacing: .3px; background: var(--surface-2); }
.outline-group::after { content: ""; flex: 1; height: 1px; margin-left: 4px; background: var(--border); }
.outline-group-chip { flex: none; padding: 1px 6px; border-radius: 4px; font-weight: 700; }
.outline-group-true { background: color-mix(in srgb, var(--pass) 7%, transparent); }
.outline-group-true .outline-group-chip { color: var(--pass); background: color-mix(in srgb, var(--pass) 12%, transparent); }
.outline-group-false { background: color-mix(in srgb, var(--warning) 7%, transparent); }
.outline-group-false .outline-group-chip { color: var(--warning); background: color-mix(in srgb, var(--warning) 13%, transparent); }
.outline-group-branch { background: color-mix(in srgb, var(--running) 7%, transparent); }
.outline-group-branch .outline-group-chip { color: var(--running); background: color-mix(in srgb, var(--running) 13%, transparent); }
.outline-group-loop { background: color-mix(in srgb, var(--accent) 7%, transparent); }
.outline-group-loop .outline-group-chip { color: var(--accent); background: color-mix(in srgb, var(--accent) 13%, transparent); }
/* 控制节点的文字标签（测试项不显示，避免满屏重复） */
.outline-type-chip { flex: none; padding: 1px 5px; border-radius: 4px; background: var(--surface-3); color: var(--text-2); font-size: 10px; font-weight: 600; }
.outline-name { flex: 1 1 auto; min-width: 0; overflow: hidden; color: var(--text); font-size: 12.5px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
/* 已屏蔽：执行时跳过，行内用胶囊标出来，名称淡化避免和正常项混淆 */
.outline-disabled-chip { flex: none; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
.outline-row.disabled-node .outline-name { color: var(--text-3); }
.outline-summary { flex: 0 1 auto; max-width: 42%; overflow: hidden; color: var(--text-3); font-size: 10.5px; text-align: right; text-overflow: ellipsis; white-space: nowrap; }
/* 行内操作：绝对定位覆盖在行尾，平时不占宽度（给节点名让路），hover / 选中时浮出 */
.outline-row-actions {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  gap: 1px;
  padding: 1px 3px;
  border-radius: 5px;
  background: var(--surface-2);
  opacity: 0;
  pointer-events: none;
  transition: opacity .12s;
}
.outline-row:hover .outline-row-actions, .outline-row.selected .outline-row-actions, .outline-row:focus-within .outline-row-actions { opacity: 1; pointer-events: auto; }
.outline-row:hover .outline-row-actions, .outline-row.selected .outline-row-actions { box-shadow: 0 0 0 1px var(--border); }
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
.step-row .outline-summary { flex: 0 1 auto; max-width: 42%; }
.step-actions { margin: 1px 0 4px 44px; padding: 4px 0 4px 10px; border-left: 1px solid var(--border); }
/* 行间插入线：只占 4px 的细条，＋ / ▾ 浮在边界上，hover 时才出现；不会把长流程撑高 */
.outline-insert { position: relative; z-index: 2; height: 4px; border-radius: 4px; }
.outline-insert.droppable { background: var(--primary-soft); box-shadow: inset 0 0 0 1px var(--primary); }
.outline-insert > .outline-insert-btn,
.outline-insert > .type-adder { position: absolute; top: -5px; opacity: 0; }
.outline-insert > .outline-insert-btn { left: var(--indent); pointer-events: none; }
.outline-insert > .type-adder { left: calc(var(--indent) + 17px); pointer-events: none; }
.outline-insert > .outline-insert-line { position: absolute; top: 2px; left: calc(var(--indent) + 36px); right: 8px; height: 1px; background: var(--border); opacity: .35; }
.outline-insert > .flow-clip-paste.compact { position: absolute; left: calc(var(--indent) + 33px); top: -5px; z-index: 3; opacity: 0; pointer-events: none; transition: opacity .12s; }
.outline-insert:hover > .flow-clip-paste.compact,
.outline-row:hover + .outline-insert > .flow-clip-paste.compact,
.outline-group:hover + .outline-insert > .flow-clip-paste.compact,
.outline-insert:focus-within > .flow-clip-paste.compact { opacity: 1; pointer-events: auto; }
.outline-insert:hover > .outline-insert-btn,
.outline-insert:hover > .type-adder,
.outline-row:hover + .outline-insert > .outline-insert-btn,
.outline-row:hover + .outline-insert > .type-adder,
.outline-group:hover + .outline-insert > .outline-insert-btn,
.outline-group:hover + .outline-insert > .type-adder,
.outline-insert.droppable > .outline-insert-btn,
.outline-insert.droppable > .type-adder { opacity: 1; pointer-events: auto; }
.outline-insert:hover > .outline-insert-line,
.outline-row:hover + .outline-insert > .outline-insert-line,
.outline-group:hover + .outline-insert > .outline-insert-line,
.outline-insert.droppable > .outline-insert-line { background: var(--primary); opacity: 1; }
.outline-insert-btn { display: grid; place-items: center; width: 14px; height: 14px; padding: 0; border: 1px solid var(--border-strong); border-radius: 50%; background: var(--surface); color: var(--text-3); font-size: 10px; line-height: 1; }
.outline-insert-btn:hover { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); }
/* 双击名称就地改名：占住名称的位置，Enter 提交 / Esc 取消 */
.outline-rename-input { flex: 1 1 auto; min-width: 90px; max-width: 340px; padding: 2px 6px; border: 1px solid var(--primary); border-radius: 5px; background: var(--input-bg); color: var(--text); font-size: 12.5px; font-weight: 700; outline: none; }
.outline-empty { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 48px 16px; color: var(--text-3); text-align: center; font-size: 12px; }
.outline-empty strong { color: var(--text-2); font-size: 13px; }
.outline-empty p { margin: 0; max-width: 420px; line-height: 1.7; }

.outline-select-hint { padding: 6px 12px; border-top: 1px solid var(--border); color: var(--text-3); font-size: 10.5px; text-align: center; background: var(--surface); }
.outline-detail { display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden; background: var(--surface); }
.outline-detail-head { display: flex; align-items: center; justify-content: space-between; flex: none; height: 32px; padding: 0 8px 0 12px; border-bottom: 1px solid var(--border); color: var(--text-3); font-size: 11px; }
.outline-detail-close { display: grid; place-items: center; width: 22px; height: 22px; padding: 0; border: none; border-radius: 5px; background: transparent; color: var(--text-3); font-size: 15px; line-height: 1; }
.outline-detail-close:hover { background: var(--surface-3); color: var(--text); }
.outline-detail :deep(.pilot-inspector-content) { flex: 1; min-width: 0; max-width: 100%; min-height: 0; overflow-y: auto; overflow-x: hidden; box-sizing: border-box; padding: 12px 14px 16px; }
@media (max-width: 700px) {
  .outline-search { width: 120px; }
  .outline-search:focus { width: 100%; }
  .outline-more-menu { right: 0; }
}
@media (max-width: 1100px) {
  .outline-editor.has-selection { grid-template-columns: minmax(0, 1fr); grid-template-rows: minmax(0, 1fr) auto; }
  .outline-editor.has-selection .outline-main { border-right: none; border-bottom: 1px solid var(--border); }
  .outline-detail { max-height: 340px; }
}
</style>
