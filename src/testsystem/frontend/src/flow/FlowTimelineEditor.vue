<script setup lang="ts">
/**
 * 流程时间线编辑器（默认 v2 编辑方式）：垂直时间线替代树/画布——
 * 开始/结束端帽、编号卡片、类型色轨、连接线 ＋ 任意位置插入、条件/并行/循环泳道常显，
 * 点击卡片内嵌 Inspector 就地编辑（复用大纲的全部字段编辑器，编译产物与后端 v2 JSON 一致）。
 * 与大纲编辑器同一份草稿、同一套不可变路径更新（model.ts），撤销/重做/校验/保存不受影响。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, provide, reactive, ref, watch } from "vue";
import TimelineNode from "./TimelineNode.vue";
import TimelineInsert from "./TimelineInsert.vue";
import ClipboardPasteButton from "./ClipboardPasteButton.vue";
import { flowClipboard } from "./clipboard";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import { modalStack } from "../stores/modals";
import {
  clone,
  createId,
  createNode,
  currentStepsPath,
  duplicateFlowNode,
  findSubflowReferences,
  getAt,
  insertNode,
  insertNodeCopy,
  moveNode,
  pathKey,
  prepareNodeForInsert,
  removeNode,
  reorderSequence,
  updateNode,
} from "./model";
import type { FlowDefinition, FlowNode, NodeType, Path } from "./types";
import { timelineCtlKey } from "./timelineCtl";
import type { TimelineCtl } from "./timelineCtl";

const props = defineProps<{ draft: any; flowKey?: number | null; simple?: boolean }>();
const emit = defineEmits<{ change: [draft: any] }>();

function emitChange(next: FlowDefinition) {
  emit("change", next);
}

// ---------- 当前流程（主流程 / 子任务） ----------
const currentFlow = ref("main");
provide("flowScope", currentFlow);
const subflowError = ref("");
const rootStepsPath = computed<Path>(() => currentStepsPath(currentFlow.value));

const steps = computed<FlowNode[]>(() => {
  try {
    return getAt<FlowNode[]>(props.draft, rootStepsPath.value) || [];
  } catch {
    return [];
  }
});

const isV1 = computed(() => Number(props.draft?.schema_version || 1) === 1);

// ---------- 展开 / 插入调色板 / 拖拽 / 节点定位 ----------
const expandedKey = ref<string | null>(null);
const paletteKey = ref<string | null>(null);
const dragPath = ref<Path | null>(null);
const nodeQuery = ref("");

watch(() => props.draft, (next) => {
  if (currentFlow.value !== "main" && !(next?.subflows || {})[currentFlow.value]) {
    currentFlow.value = "main";
    expandedKey.value = null;
  }
  if (expandedKey.value) {
    try {
      getAt(next, keyToPath(expandedKey.value));
    } catch {
      expandedKey.value = null;
    }
  }
});

watch(() => props.flowKey, () => {
  currentFlow.value = "main";
  expandedKey.value = null;
  paletteKey.value = null;
  dragPath.value = null;
  subflowError.value = "";
  nodeQuery.value = "";
});

/** 展开路径字符串还原为 Path（下标段转数字）。 */
function keyToPath(key: string): Path {
  return key.split(".").map((s) => (/^\d+$/.test(s) ? Number(s) : s));
}

function toggle(path: Path) {
  const key = pathKey(path);
  expandedKey.value = expandedKey.value === key ? null : key;
  paletteKey.value = null;
}

function togglePalette(key: string) {
  paletteKey.value = paletteKey.value === key ? null : key;
}

function addNodeAt(type: NodeType, sequencePath: Path, index?: number) {
  const prepared = prepareNodeForInsert(props.draft, type);
  const base: FlowDefinition = prepared.base;
  if (isV1.value && Number(base.schema_version || 1) !== 1) {
    toast("已引入控制节点，流程升级为 v2 控制流", "success");
  }
  let sequence: FlowNode[] = [];
  try {
    sequence = getAt<FlowNode[]>(base, sequencePath) || [];
  } catch {
    sequence = [];
  }
  const target = index ?? sequence.length;
  emitChange(insertNode(base, sequencePath, target, prepared.node));
  expandedKey.value = pathKey([...sequencePath, target]);
  paletteKey.value = null;
}

async function remove(path: Path) {
  let node: FlowNode | null = null;
  try {
    node = getAt<FlowNode>(props.draft, path);
  } catch {
    return;
  }
  if (!node) return;
  const childCount = (node.then?.length || 0) + (node.else?.length || 0)
    + (node.branches || []).reduce((sum, b) => sum + (b.steps?.length || 0), 0)
    + (node.steps?.length || 0);
  const ok = await confirmDialog({
    title: "删除节点",
    message: childCount > 0
      ? `「${node.name}」包含 ${childCount} 个分支子节点，将一并删除。确定删除吗？`
      : `确定删除「${node.name}」吗？`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  emitChange(removeNode(props.draft, path));
  expandedKey.value = null;
  paletteKey.value = null;
}

function move(path: Path, direction: -1 | 1) {
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]);
  let sequence: FlowNode[] = [];
  try {
    sequence = getAt<FlowNode[]>(props.draft, sequencePath);
  } catch {
    return;
  }
  const target = index + direction;
  if (target < 0 || target >= sequence.length) return;
  const order = sequence.map((_, i) => i);
  [order[index], order[target]] = [order[target], order[index]];
  emitChange(reorderSequence(props.draft, sequencePath, order));
  paletteKey.value = null;
  if (expandedKey.value === pathKey(path)) expandedKey.value = pathKey([...sequencePath, target]);
}

function duplicate(path: Path) {
  let original: FlowNode;
  try {
    original = getAt<FlowNode>(props.draft, path);
  } catch {
    return;
  }
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]) + 1;
  emitChange(insertNode(props.draft, sequencePath, index, duplicateFlowNode(original)));
  expandedKey.value = pathKey([...sequencePath, index]);
  paletteKey.value = null;
}

function pasteNode(sequencePath: Path, index: number) {
  const item = flowClipboard.value;
  if (!item || item.kind !== "node" || !item.node) return;
  let sequence: FlowNode[] = [];
  try {
    sequence = getAt<FlowNode[]>(props.draft, sequencePath) || [];
  } catch {
    sequence = [];
  }
  const target = Math.min(Math.max(index, 0), sequence.length);
  emitChange(insertNodeCopy(props.draft, sequencePath, target, item.node, item.subflows || {}));
  expandedKey.value = pathKey([...sequencePath, target]);
  paletteKey.value = null;
}

function dragStart(path: Path) {
  dragPath.value = [...path];
  paletteKey.value = null;
}

function dragEnd() {
  dragPath.value = null;
}

function dropAt(sequencePath: Path, index: number) {
  const source = dragPath.value;
  dragPath.value = null;
  if (!source) return;
  if (pathKey(source) === pathKey([...sequencePath, index])) return;
  try {
    emitChange(moveNode(props.draft, source, sequencePath, index));
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  // 结构变化后下标失效：收起展开卡，避免继续编辑改错对象
  expandedKey.value = null;
  paletteKey.value = null;
}

function inspectorUpdate(path: Path, updater: (node: FlowNode) => FlowNode) {
  emitChange(updateNode(props.draft, path, updater));
}

function editSubflow(id: string) {
  subflowError.value = "";
  currentFlow.value = id;
  expandedKey.value = null;
  paletteKey.value = null;
}

// ---------- 子任务管理 ----------
function addSubflow() {
  const id = createId("subflow");
  const next = clone(props.draft) as FlowDefinition;
  next.subflows = next.subflows || {};
  next.subflows[id] = { name: "新子任务", steps: [createNode("test")] };
  emitChange(next);
  subflowError.value = "";
  currentFlow.value = id;
  expandedKey.value = null;
}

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
  const next = clone(props.draft) as FlowDefinition;
  delete next.subflows[currentFlow.value];
  emitChange(next);
  subflowError.value = "";
  currentFlow.value = "main";
  expandedKey.value = null;
}

function switchFlow(event: Event) {
  subflowError.value = "";
  currentFlow.value = (event.target as HTMLSelectElement).value;
  expandedKey.value = null;
  paletteKey.value = null;
}

// ---------- 校验错误定位：按名称找到节点并展开 ----------
function findByName(basePath: Path, name: string): Path | null {
  let sequence: FlowNode[] = [];
  try {
    sequence = getAt<FlowNode[]>(props.draft, basePath) || [];
  } catch {
    return null;
  }
  for (let i = 0; i < sequence.length; i += 1) {
    const node = sequence[i];
    const path = [...basePath, i];
    if ((node.name || "").includes(name)) return path;
    const childSequences: Path[] = [];
    if (node.then) childSequences.push([...path, "then"]);
    if (node.else) childSequences.push([...path, "else"]);
    (node.branches || []).forEach((_, bi) => childSequences.push([...path, "branches", bi, "steps"]));
    if (node.steps) childSequences.push([...path, "steps"]);
    for (const childPath of childSequences) {
      const found = findByName(childPath, name);
      if (found) return found;
    }
  }
  return null;
}

async function locate(name: string): Promise<boolean> {
  const scopes: Array<[string, Path]> = [["main", currentStepsPath("main")]];
  for (const id of Object.keys(props.draft?.subflows || {})) scopes.push([id, currentStepsPath(id)]);
  for (const [flow, basePath] of scopes) {
    const found = findByName(basePath, name);
    if (!found) continue;
    currentFlow.value = flow;
    paletteKey.value = null;
    expandedKey.value = pathKey(found);
    await nextTick();
    document.querySelector(".flw-card.on")?.scrollIntoView({ block: "center", behavior: "smooth" });
    return true;
  }
  return false;
}

defineExpose({ locate, locatePath });

/** 按路径定位（校验错误里的 steps[0].then[1] 形式）：切到对应流程并展开该节点。 */
async function locatePath(flow: string, path: Path): Promise<boolean> {
  try {
    getAt(props.draft, path);
  } catch {
    return false;
  }
  currentFlow.value = flow;
  paletteKey.value = null;
  expandedKey.value = pathKey(path);
  await nextTick();
  document.querySelector(".flw-card.on")?.scrollIntoView({ block: "center", behavior: "smooth" });
  return true;
}

// ---------- 全局交互：点空白收调色板，Esc 收起 ----------
function onDocumentClick() {
  paletteKey.value = null;
}
function onKeydown(event: KeyboardEvent) {
  if (event.key !== "Escape" || modalStack.length > 0) return;
  if (paletteKey.value) paletteKey.value = null;
  else expandedKey.value = null;
}
onMounted(() => {
  document.addEventListener("click", onDocumentClick);
  document.addEventListener("keydown", onKeydown);
});
onBeforeUnmount(() => {
  document.removeEventListener("click", onDocumentClick);
  document.removeEventListener("keydown", onKeydown);
});

const ctl: TimelineCtl = reactive({
  get draft() {
    return props.draft as FlowDefinition;
  },
  get expandedKey() {
    return expandedKey.value;
  },
  set expandedKey(value: string | null) {
    expandedKey.value = value;
  },
  get paletteKey() {
    return paletteKey.value;
  },
  set paletteKey(value: string | null) {
    paletteKey.value = value;
  },
  get dragKey() {
    return dragPath.value ? pathKey(dragPath.value) : null;
  },
  get simple() {
    return !isV1.value && (props.simple ?? true);
  },
  get currentFlow() {
    return currentFlow.value;
  },
  get nodeQuery() {
    return nodeQuery.value;
  },
  set nodeQuery(value: string) {
    nodeQuery.value = value;
  },
  toggle,
  togglePalette,
  pick: (type, sequencePath, index) => addNodeAt(type, sequencePath, index),
  remove,
  move,
  duplicate,
  pasteNode,
  dragStart,
  dragEnd,
  dropAt,
  inspectorUpdate,
  addNested: (sequencePath, type) => addNodeAt(type, sequencePath),
  editSubflow,
  updateDefinition: emitChange,
}) as TimelineCtl;
provide(timelineCtlKey, ctl);

const subflowName = computed(() =>
  currentFlow.value === "main" ? "主流程" : props.draft?.subflows?.[currentFlow.value]?.name || currentFlow.value);
</script>

<template>
  <div class="flw-editor">
    <div class="flw-toolbar" @click.stop>
      <div class="flw-toolbar-left">
        <select class="flw-flow-select" :value="currentFlow" title="切换主流程 / 子任务" @change="switchFlow">
          <option value="main">主流程</option>
          <option v-for="(sf, id) in draft.subflows || {}" :key="id" :value="id">子任务 · {{ sf.name }}</option>
        </select>
        <button type="button" class="flw-tool" @click="addSubflow">＋ 子任务</button>
        <button v-if="currentFlow !== 'main'" type="button" class="flw-tool danger" @click="deleteCurrentSubflow">删除子任务</button>
        <span v-if="subflowError" class="flw-subflow-err">{{ subflowError }}</span>
      </div>
      <div class="flw-toolbar-right">
        <ClipboardPasteButton kind="node" label="粘贴步骤/节点" class="flw-paste-node-btn" @paste="pasteNode(rootStepsPath, steps.length)" />
        <span class="flw-hint">拖动 ⠿ 排序 · ＋ 任意位置插入</span>
      </div>
    </div>

    <div class="flw-scroll">
      <div class="flw-wrap">
        <div class="flw-head">
          <b>流程步骤</b>
          <span class="flw-head-sub">{{ steps.length }} 个顶层步骤 · 点卡片展开编辑 · 拖拽排序</span>
          <span class="flw-head-sp" />
          <input v-model="nodeQuery" class="flw-search" type="search" placeholder="定位节点…" title="按名称 / 摘要高亮节点" />
        </div>
        <div class="flw-cap start">
          <template v-if="currentFlow === 'main'">▶ 开始 · 扫描 SN 触发</template>
          <template v-else>▶ 子任务入口 · {{ subflowName }}</template>
        </div>

        <template v-for="(node, i) in steps" :key="node.id || i">
          <TimelineNode :node="node" :path="[...rootStepsPath, i]" :index="i" :top="true" />
          <TimelineInsert v-if="i < steps.length - 1" :sequence-path="rootStepsPath" :index="i + 1" />
        </template>
        <TimelineInsert :sequence-path="rootStepsPath" :index="steps.length" />

        <div v-if="!steps.length" class="flw-empty-main">
          <p>流程为空，从添加第一个测试项开始</p>
          <button type="button" class="flw-tool primary" @click.stop="addNodeAt('test', rootStepsPath)">＋ 添加第一个测试项</button>
        </div>

        <div class="flw-cap end">
          <template v-if="currentFlow === 'main'">■ 结束 · 生成测试报告</template>
          <template v-else>■ 返回主流程</template>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.flw-editor { display: flex; flex-direction: column; width: 100%; height: 100%; min-height: 0; background: var(--surface); }
.flw-toolbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 5px 8px; padding: 7px 10px; border-bottom: 1px solid var(--border); }
.flw-toolbar-left, .flw-toolbar-right { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; }
.flw-toolbar-right .flw-paste-node-btn { padding: 3px 9px; font-size: 11.5px; }
.flw-flow-select { max-width: 220px; padding: 4px 7px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 11.5px; font-weight: 600; }
.flw-tool { padding: 4px 9px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--primary-strong); background: var(--surface); font-size: 11.5px; font-weight: 600; transition: background .12s, border-color .12s; }
.flw-tool:hover { background: var(--primary-soft); border-color: var(--primary); }
.flw-tool.primary { background: var(--grad-primary); border-color: transparent; color: var(--on-primary); }
.flw-tool.primary:hover { filter: brightness(1.06); }
.flw-tool.danger { color: var(--fail); }
.flw-tool.danger:hover { background: var(--fail-soft); border-color: rgba(244, 100, 106, .5); }
.flw-hint { color: var(--text-4); font-size: 10.5px; margin-right: 4px; }
.flw-subflow-err { color: var(--fail); font-size: 11px; }
.flw-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.flw-head b { font-size: 13px; font-weight: 700; }
.flw-head-sub { color: var(--text-3); font-size: 11px; }
.flw-head-sp { flex: 1; }
.flw-search { width: 170px; max-width: 100%; padding: 4px 9px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface-2); color: var(--text); font-size: 11.5px; }
.flw-search:focus { outline: none; border-color: var(--primary-border); }
.flw-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 14px 14px 26px; }
.flw-wrap { max-width: 820px; margin: 0 auto; }
.flw-cap { display: flex; align-items: center; justify-content: center; gap: 8px; margin: 0 auto; width: max-content; max-width: 100%; padding: 5px 18px; border-radius: 999px; font-size: 11.5px; font-weight: 600; letter-spacing: .05em; }
.flw-cap.start { color: var(--pass); border: 1px solid rgba(63, 210, 127, .4); background: rgba(63, 210, 127, .08); }
.flw-cap.end { color: var(--text-2); border: 1px solid var(--border-strong); background: var(--surface-2); }
.flw-empty-main { padding: 26px 0; text-align: center; }
.flw-empty-main p { margin: 0 0 12px; color: var(--text-3); font-size: 12px; }
@media (max-width: 700px) {
  .flw-hint { display: none; }
  .flw-scroll { padding: 10px 8px 20px; }
}
</style>