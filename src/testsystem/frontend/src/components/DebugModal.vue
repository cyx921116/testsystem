<script setup lang="ts">
/** 单步调试弹窗：按测试项或按动作逐步执行流程，实时展示每步结果、当前测试项的动作列表、打印的变量值与变量快照，便于排错。 */
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatDuration, parseStepProgress, type StepProgress } from "../lib/format";
import type { DebugState, RunItem, TestRun } from "../lib/types";
import { revealRow } from "../lib/scrollFollow";
import { collectDebugTestNodes, debugActionKey } from "../flow/model";
import { actionSentence } from "../flow/sentence";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import AppModal from "../components/AppModal.vue";
import NavIcon from "../components/NavIcon.vue";
import ItemChartModal from "./ItemChartModal.vue";
import { extractItemCharts, visibleItemPrints, type ResolvedItemChart } from "../lib/itemCharts";
import InteractionModal from "../components/InteractionModal.vue";
import CameraLiveModal from "../components/CameraLiveModal.vue";
import StatusBadge from "../components/StatusBadge.vue";
import VarSnapshot from "../components/VarSnapshot.vue";

/** 流程单步调试：选择执行范围 → 开始（不生成报告、不计复测次数）。
 *  - 断点单步：从流程开头执行，在勾选的测试项 / 动作前暂停，用「单步 / 单步（动作）/ 继续」控制；
 *  - 只执行选中这一步：跳过前后所有步骤，只执行选中的测试项；
 *  - 从选中步骤开始往后跑：跳过它前面的测试项，从它开始按正常流程执行到结束。
 *  单步粒度：「单步」执行下一个测试项（整项跑完才停），「单步（动作）」只执行下一个动作。
 *  停在测试项边界时，这两个按钮都在第 1 个动作之前——所以进入测试项内部不会多停一次。
 *  v1 步骤式与 v2 控制流都支持：v2 的断点/目标按测试节点 ID 匹配，嵌套在条件/循环/分支/子任务里的
 *  测试项同样可用；暂停位置（paused_at）是节点 ID，运行明细里则用 node_id 对应。 */
const props = defineProps<{ open: boolean; draftId: number | null; draft: any; copyId?: number }>();
const emit = defineEmits<{ close: [] }>();

type DebugMode = "breakpoint" | "only" | "from";
type DebugCommand = "continue" | "step" | "step_action" | "stop";

const sn = ref("");
/** 执行范围：断点单步（默认）/ 只执行选中步骤 / 从选中步骤开始 */
const startMode = ref<DebugMode>("breakpoint");
/** only/from 选中的测试节点 ID */
const target = ref("");
const breakpoints = ref<string[]>([]);
/** 断点模式下的动作断点（节点ID#动作序号）：「继续」运行到这些动作前暂停 */
const actionBreakpoints = ref<string[]>([]);
/** 断点列表里展开了动作的测试项 */
const expandedNodes = ref<Set<string>>(new Set());
/** 只执行 / 从选中步骤开始：勾选后在每个动作前暂停（默认没有暂停点，执行完自动结束） */
const stepByAction = ref(false);
const run = ref<TestRun | null>(null);
const active = ref(false);
/** 失败信息默认折叠成 3 行，点“展开全部”才完整显示（按测试项记录展开状态） */
const expanded = ref<Set<string>>(new Set());
let timer = 0;
// 会话序号：关闭弹窗/重新开始后，迟到的 stop 响应与轮询响应不再写回 run
let sessionSeq = 0;
let pollSeq = 0;
let pollInFlightTicket = 0;
let commandBusy = false;

/** 候选测试项：v1 是全部步骤；v2 递归展开控制节点里的测试项（带层级说明）。 */
const testNodes = computed(() => collectDebugTestNodes(props.draft));

const inSession = computed(() => !!run.value);
/** 打开弹窗时正在查找有没有未结束的调试运行：查完之前不许开始新的（否则会在它后面排队，界面却一直显示“运行中”） */
const restoring = ref(false);
/** 「开始调试」请求在途：请求返回前关闭/卸载弹窗时，返回后要立即中止这次运行，避免它暂停后一直占着工位 */
const starting = ref(false);
/** 当前生效的执行范围：会话中取后端记录（找回调试运行时也能正确显示），否则取本次选择 */
const activeMode = computed<DebugMode>(() => (run.value?.debug?.start_mode as DebugMode) || startMode.value);
const directMode = computed(() => activeMode.value === "only" || activeMode.value === "from");
/** 选中/目标测试项的名字（会话恢复时用后端返回的 target 反查流程定义） */
const targetName = computed(() => {
  const id = run.value?.debug?.target || target.value;
  return testNodes.value.find((node) => node.id === id)?.name || id || "";
});

/** 执行方式的一行提示：怎么驱动 / 注意什么；完整说明收进下方折叠的「详细说明」里 */
const modeHint = computed(() => {
  if (startMode.value === "only") return "注意：只执行这一项，前序步骤设置的变量不存在，依赖它们的动作会失败（这正是要排查的信息）。";
  if (startMode.value === "from") return "注意：它前面的测试项不执行，前序变量不存在；条件 / 循环 / 子任务照常生效。";
  return "开始后停在第一个测试项前：单步＝下一个测试项整项跑完；单步（动作）＝只执行下一个动作；继续＝跑到下一个断点或结束。";
});

function toggleNodeExpand(nodeId: string) {
  const next = new Set(expandedNodes.value);
  if (next.has(nodeId)) next.delete(nodeId);
  else next.add(nodeId);
  expandedNodes.value = next;
}

/**
 * 后台中止一次调试运行：stop 运行中随时受理（动作边界/sleep 分段间立即生效），
 * 发送后轮询到运行结束为止（最多约 6 秒；正常一两轮内就结束）。
 */
async function abortRun(runId: string) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    try {
      const result = await api<TestRun>(`/api/test-runs/${runId}/debug`, { method: "POST", body: { command: "stop" } });
      if (result.status !== "RUNNING") return;
    } catch {
      // 运行已结束（调试会话被收尾）时后端回 409：轮询结果即可
    }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
}

/**
 * 打开弹窗时先找回未结束的调试运行：调试暂停多久由调试的人决定，页面刷新或切走再回来后
 * 运行 ID 就没了，而它还占着工位（正式测试开始不了）。有就接着显示那个会话，没有才进入“选断点”界面。
 */
watch(() => props.open, async (open) => {
  if (!open) return;
  sessionSeq += 1;
  const seq = sessionSeq;
  sn.value = `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  startMode.value = "breakpoint";
  target.value = "";
  breakpoints.value = [];
  actionBreakpoints.value = [];
  expandedNodes.value = new Set();
  stepByAction.value = false;
  run.value = null;
  active.value = false;
  expanded.value = new Set();
  restoring.value = true;
  try {
    const existing = await api<TestRun | null>("/api/test-runs/debug-active");
    if (seq !== sessionSeq) return;
    if (existing) {
      run.value = existing;
      active.value = existing.status === "RUNNING";
      stopPolling();
      if (active.value) timer = window.setInterval(poll, 500);
      toast(existing.status === "RUNNING" && existing.debug?.paused ? "已找回暂停中的调试会话" : "已找回未结束的调试会话");
    }
  } catch (error) {
    if (seq === sessionSeq) toast((error as Error).message, "error");
  } finally {
    if (seq === sessionSeq) restoring.value = false;
  }
});

const debug = computed<DebugState>(() => run.value?.debug ?? { paused: false });
const paused = computed(() => run.value?.status === "RUNNING" && debug.value.paused);
/** 已受理中止但执行线程还在执行收尾清理：重复点「中止」是幂等的，界面显示“正在打断并收尾” */
const aborting = computed(() => run.value?.status === "RUNNING" && !!debug.value.aborting);
/** 这次调试有没有暂停点：断点模式恒有；直接执行模式默认没有（执行完自动结束），以逐动作暂停启动时才有。
 *  没有暂停点的调试关掉窗口后会在后台跑完；有暂停点的关窗口要中止，否则一直占着工位。 */
const pausable = computed(() => !directMode.value || debug.value.pausable === true);

/** 运行明细对应的节点键：v1 的 item_id 就是节点 ID，v2 的 item_id 是执行路径（循环/子流程里唯一），node_id 才是节点 ID。 */
function itemNodeKey(item: RunItem): string {
  return item.node_id || item.item_id || "";
}

function isBreakpoint(item: RunItem): boolean {
  return !!debug.value.breakpoints?.includes(itemNodeKey(item));
}

/** 暂停中的那一项：v1 在开始前就登记为 PENDING；v2 在执行时才登记，暂停时还没有这一行。 */
function isPausedItem(item: RunItem): boolean {
  const at = debug.value.paused_at;
  if (!at || (item.status !== "PENDING" && item.status !== "RUNNING")) return false;
  return item.item_id === at || item.node_id === at;
}

const pausedItem = computed<RunItem | null>(() => (run.value?.items || []).find(isPausedItem) || null);
const stepsEl = ref<HTMLElement | null>(null);

/**
 * 光标所在的步骤：暂停时是停下的那一项（v2 在执行时才登记明细，起步即暂停 / 循环下一轮时列表里还没有这一行，
 * 落在末尾补的“即将执行”行）；运行中是正在执行的那一项。
 */
const cursorIndex = computed(() => {
  const items = run.value?.items;
  if (!items) return -1;
  const index = items.findIndex(paused.value ? isPausedItem : (item: RunItem) => item.status === "RUNNING");
  return index >= 0 ? index : (paused.value ? items.length : -1);
});

// 光标换行时把它滚进视野：流程长（几十项）时，停在哪一步 / 跑到哪一步一眼能看到，不用每走一步手动滚一次列表
watch([() => run.value?.id, cursorIndex], () => {
  const list = stepsEl.value;
  const row = list?.children[cursorIndex.value];
  if (list && row instanceof HTMLElement) revealRow(list, row);
}, { flush: "post" });

/** 暂停位置的名字：优先取运行明细，还没登记（v2 起步即暂停/循环下一轮）时回查流程定义。 */
const pausedName = computed(() => {
  const at = debug.value.paused_at;
  if (!at) return "";
  if (pausedItem.value) return pausedItem.value.name;
  const node = testNodes.value.find((item) => item.id === at);
  if (!node) return at;
  // 循环里暂停时把当前迭代次数带上，和运行明细里“（第 N 次）”的命名对齐
  const iteration = debug.value.variables?.iteration;
  const suffix = iteration === undefined || iteration === null ? "" : ` · 第 ${iteration} 次`;
  return `${node.name}（${node.scope}${suffix}）`;
});

/** 动作列表标题里的测试项名字：先找运行明细里正在执行 / 还没执行的那一行（循环里同一节点每轮一行），再回查流程定义。 */
function nodeNameWithIteration(nodeId: string): string {
  const items = run.value?.items || [];
  const item = items.find((entry) => itemNodeKey(entry) === nodeId && entry.status === "RUNNING")
    || items.find((entry) => itemNodeKey(entry) === nodeId && entry.status === "PENDING");
  if (item) return item.name;
  const node = testNodes.value.find((entry) => entry.id === nodeId);
  if (!node) return nodeId;
  // 循环里暂停时把当前迭代次数带上，和运行明细里“（第 N 次）”的命名对齐
  const iteration = debug.value.variables?.iteration;
  return iteration === undefined || iteration === null ? node.name : `${node.name}（第 ${iteration} 次）`;
}

// ---- 当前测试项的动作列表：后端随调试状态带回这一项的动作（取自调试运行的流程版本，不是编辑中的草稿） ----

const currentActions = computed<Record<string, any>[]>(() => debug.value.actions || []);
/** 动作列表所属的测试节点：暂停时就是停着的这一项，运行中是最近进入的那一项 */
const actionNodeId = computed(() => debug.value.paused_at || debug.value.actions_at || "");
const actionItemName = computed(() => (actionNodeId.value ? nodeNameWithIteration(actionNodeId.value) : ""));

/** 动作列表里的光标：暂停时指向即将执行的动作。停在测试项边界时是第 1 个没屏蔽的动作；没暂停时为 -1。 */
const actionCursor = computed(() => {
  if (!paused.value) return -1;
  const actions = currentActions.value;
  const at = debug.value.paused_action;
  if (at === null || at === undefined) return actions.findIndex((action) => action?.disabled !== true);
  return Math.min(at, actions.length - 1);
});

/** 动作在列表里的状态：已屏蔽 / 已执行 / 即将执行 / 未执行。 */
function actionState(index: number, action: Record<string, any>): "disabled" | "done" | "current" | "pending" {
  if (action?.disabled === true) return "disabled";
  if (actionCursor.value < 0 || index > actionCursor.value) return "pending";
  return index === actionCursor.value ? "current" : "done";
}

/** 已执行动作的结果摘要（后端按动作产出 / 设备应答整理）；只在这几次暂停所在的尝试里有值。 */
function actionResult(index: number): string {
  return debug.value.action_results?.[String(index)] || "";
}

function isActionBreakpoint(index: number): boolean {
  const key = debugActionKey(actionNodeId.value, index);
  return !!debug.value.action_breakpoints?.includes(key);
}

/** 动作输出区固定显示的动作序号：null = 跟随最近执行完的那个动作；点动作列表里已执行的行可固定回看某一条的输出 */
const selectedAction = ref<number | null>(null);
/** 底部页签：变量快照 / 打印输出 */
const bottomTab = ref<"vars" | "prints">("vars");

/** 最近一个有输出的动作序号；还没有任何输出时为 -1 */
const latestResultIndex = computed(() => {
  const results = debug.value.action_results || {};
  let latest = -1;
  for (const key of Object.keys(results)) {
    const index = Number(key);
    if (Number.isInteger(index) && results[key]) latest = Math.max(latest, index);
  }
  return latest;
});

// 换了测试项 / 换了运行：输出区回到“跟随最新”
watch([actionNodeId, () => run.value?.id], () => { selectedAction.value = null; });

/** 输出区当前显示的内容：固定选中的那条，否则跟随最新；没有可显示的动作为 null */
const outputEntry = computed(() => {
  const actions = currentActions.value;
  const index = selectedAction.value !== null && selectedAction.value < actions.length
    ? selectedAction.value
    : latestResultIndex.value;
  if (index < 0 || index >= actions.length) return null;
  return { index, action: actions[index], result: debug.value.action_results?.[String(index)] || "" };
});

/** 点动作行：固定 / 取消固定这条动作的输出（只有已执行、有输出的行可以固定） */
function selectAction(index: number) {
  if (!actionResult(index) && selectedAction.value !== index) return;
  selectedAction.value = selectedAction.value === index ? null : index;
}

// ---- 底部分析区（变量快照 / 打印输出）：固定高度、可拖拽调高，调试时始终贴在弹窗底部可见 ----

/** 默认高度与拖拽上下限：上限按视口算，矮屏（如 1366×768）不会把中间的列表挤没 */
const BOTTOM_DEFAULT_HEIGHT = 260;
function bottomMaxHeight(): number {
  return Math.max(220, Math.round(window.innerHeight * 0.42));
}
const bottomHeight = ref(BOTTOM_DEFAULT_HEIGHT);

/** 拖拽调高：move/up 挂在 window 上，不依赖指针捕获——光标快速划过中间列表甚至移出弹窗也不会丢拖拽 */
function startResize(event: PointerEvent) {
  event.preventDefault();
  const startY = event.clientY;
  const startHeight = bottomHeight.value;
  const onMove = (move: PointerEvent) => {
    const delta = startY - move.clientY;
    bottomHeight.value = Math.round(Math.min(bottomMaxHeight(), Math.max(150, startHeight + delta)));
  };
  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
  };
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  window.addEventListener("pointercancel", onUp);
}

function resetResize() {
  bottomHeight.value = Math.min(BOTTOM_DEFAULT_HEIGHT, bottomMaxHeight());
}

const actionsEl = ref<HTMLElement | null>(null);

// 光标换到别的动作时把它滚进视野：动作多的测试项（十几个动作）逐个走时，即将执行的那个始终看得到
watch([() => run.value?.id, actionNodeId, actionCursor, paused], () => {
  const list = actionsEl.value;
  const row = list?.children[actionCursor.value];
  if (list && row instanceof HTMLElement && paused.value) revealRow(list, row);
}, { flush: "post" });

const actionsTitle = computed(() => (actionItemName.value
  ? `「${actionItemName.value}」的动作（${currentActions.value.length} 个）`
  : `动作（${currentActions.value.length} 个）`));

/** 正在执行的测试项里长操作的进度（机器升级 / TF 卡上传 / 烧录）：执行器把「<标签> 45%：<阶段>」写进测试项 message，
 *  与生产页同一份数据；不是这个格式（或这一项没在执行）返回 null。 */
function runningProgress(item: RunItem): StepProgress | null {
  return item.status === "RUNNING" ? parseStepProgress(item.message) : null;
}

/** 状态条上的进度摘要：正在执行的那一项有进度时带上「标签 百分比%」，不用翻测试项列表也能看到走到哪了；
 *  完整阶段说明（TF 卡阶段是整条文件路径，很长）只放在悬停提示和测试项行里，状态条保持一行 */
const runningProgressNow = computed<StepProgress | null>(() => (run.value?.items || []).map(runningProgress).find(Boolean) || null);

const banner = computed<{ text: string; className: string; title?: string }>(() => {
  if (!run.value) return { text: "—", className: "" };
  const scope = directMode.value
    ? activeMode.value === "only"
      ? `（只执行「${targetName.value}」）`
      : `（从「${targetName.value}」开始执行）`
    : "";
  if (run.value.status !== "RUNNING") {
    return { text: `调试结束：${run.value.status}${run.value.error ? `（${run.value.error}）` : ""}${scope} · 调试运行不生成报告`, className: run.value.status === "PASS" ? "pass" : "fail" };
  }
  if (paused.value) {
    const how = debug.value.mode === "step" ? "单步模式" : "断点";
    // 停在某个动作前：把位置说清楚（第几个 / 共几个）；这一项的动作列表没带回来时（没有流程编排权限）只说停在哪一项
    const at = actionCursor.value >= 0
      ? ` · 第 ${actionCursor.value + 1}/${currentActions.value.length} 个动作执行前`
      : "";
    return { text: `已暂停：${pausedName.value}${at}（${how}）`, className: "paused" };
  }
  if (aborting.value) {
    return { text: `已受理中止：正在立即打断当前设备通讯并执行收尾清理后结束${scope}…`, className: "paused" };
  }
  const current = runningProgressNow.value;
  const progress = current ? ` · ${current.label} ${current.percent}%` : "";
  const title = current ? `${current.label} ${current.percent}% · ${current.detail}` : "";
  if (directMode.value) return { text: `运行中…${progress}${scope}`, className: "", title };
  return { text: `运行中…${progress}`, className: "", title };
});

const hasVariables = computed(() => Object.keys(debug.value.variables || {}).length > 0);

/** 打印输出面板的文本：每行一条，前面标明所属测试项。 */
const printLog = computed(() => visibleItemPrints(debug.value.prints || [])
  .map((entry) => `[${entry.step || "打印"}] ${entry.label} = ${entry.value}`)
  .join("\n"));

const chartModalState = ref<{ title: string; charts: ResolvedItemChart[] } | null>(null);
const autoChartShown = new Set<string>();
function openItemCharts(item: RunItem) {
  chartModalState.value = { title: item.name, charts: extractItemCharts(item) };
}

watch(() => run.value?.items, (items) => {
  const currentRun = run.value;
  if (!props.open || !currentRun || !items?.length || chartModalState.value) return;
  for (const item of items) {
    if (!["PASS", "FAIL"].includes(item.status || "")) continue;
    const charts = extractItemCharts(item).filter((c) => c.auto_open);
    if (!charts.length) continue;
    const sig = charts.map((c) => `${c.title}:${c.series.map((s) => s.points.join(",")).join("|")}`).join("~");
    const key = `${currentRun.id}:${item.item_id || item.name}:${sig}`;
    if (autoChartShown.has(key)) continue;
    autoChartShown.add(key);
    chartModalState.value = { title: `${item.name} · 曲线`, charts };
    break;
  }
}, { deep: true });

function toggleExpand(itemKey: string) {
  const next = new Set(expanded.value);
  if (next.has(itemKey)) next.delete(itemKey);
  else next.add(itemKey);
  expanded.value = next;
}

/** 后端把实际值/期望值存成文本：对象/数组的 JSON 缩进展示，标量原样显示（避免 "12.0" 被解析成 12）。 */
function readable(value: unknown): unknown {
  if (typeof value !== "string" || !/^[[{]/.test(value.trim())) return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

/** 测试项完整数据：实际值、期望值、断言明细——失败信息里被省略的内容在这里看全。 */
function itemDetail(item: RunItem): string {
  return JSON.stringify({
    实际值: readable(item.actual),
    期望值: readable(item.expected),
    断言: item.assertions,
    打印: item.prints?.length ? item.prints : undefined,
  }, null, 2);
}

async function start() {
  if (startMode.value !== "breakpoint" && !target.value) {
    toast("请选择要执行的测试项", "error");
    return;
  }
  const value = sn.value.trim() || `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  const seq = ++sessionSeq;
  starting.value = true;
  const breakpointMode = startMode.value === "breakpoint";
  try {
    const created = await api<TestRun>("/api/test-runs", {
      method: "POST",
      body: {
        sn: value,
        script_id: props.draftId,
        copy_id: props.copyId || 0,
        debug: {
          mode: startMode.value,
          target: breakpointMode ? undefined : target.value,
          breakpoints: breakpointMode ? breakpoints.value : [],
          action_breakpoints: breakpointMode ? actionBreakpoints.value : [],
          // 只执行 / 从选中步骤开始默认没有暂停点（执行完自动结束）；勾了逐动作暂停才在每个动作前停
          step_unit: !breakpointMode && stepByAction.value ? "action" : "item",
        },
      },
    });
    if (seq !== sessionSeq) {
      // 请求返回前弹窗已被关闭/重新打开：这个运行不再被本弹窗跟踪，立即中止，别让它占着工位
      void abortRun(created.id);
      return;
    }
    run.value = created;
    active.value = true;
    stopPolling();
    timer = window.setInterval(poll, 500);
  } catch (error) {
    if (seq === sessionSeq) toast((error as Error).message, "error");
  } finally {
    if (seq === sessionSeq) starting.value = false;
  }
}

async function poll() {
  if (!run.value || pollInFlightTicket || commandBusy) return;
  const seq = sessionSeq;
  const ticket = ++pollSeq;
  const runId = run.value.id;
  pollInFlightTicket = ticket;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}`);
    if (seq !== sessionSeq || ticket !== pollSeq) return;
    run.value = result;
    if (result.status !== "RUNNING") {
      active.value = false;
      stopPolling();
    }
  } catch (error) {
    if (seq !== sessionSeq || ticket !== pollSeq) return;
    stopPolling();
    toast((error as Error).message, "error");
  } finally {
    if (pollInFlightTicket === ticket) pollInFlightTicket = 0;
  }
}

function stopPolling() {
  pollSeq += 1;
  window.clearInterval(timer);
  timer = 0;
}

/** 下发调试命令（继续 / 单步 / 单步（动作）/ 中止）；silent 用于关闭弹窗时的静默中止。 */
async function command(cmd: DebugCommand, silent = false) {
  if (!run.value || commandBusy) return;
  const seq = sessionSeq;
  const runId = run.value.id;
  commandBusy = true;
  pollSeq += 1;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}/debug`, { method: "POST", body: { command: cmd } });
    pollSeq += 1;
    if (seq === sessionSeq && run.value?.id === runId) run.value = result;
  } catch (error) {
    pollSeq += 1;
    if (!silent && seq === sessionSeq) toast((error as Error).message, "error");
  } finally {
    commandBusy = false;
  }
}

async function close() {
  if (run.value && active.value && run.value.status === "RUNNING") {
    if (!pausable.value) {
      // 没有暂停点的直接执行模式：关窗口不等于中止，说清楚它会继续跑完，免得以为已经停了
      const ok = await confirmDialog({
        title: "关闭调试窗口？",
        message: "当前是直接执行模式（没有逐动作暂停），不能在中途暂停：关闭窗口后流程会在后台继续跑完并自动释放工位。还在跑时可以从流程编排页顶部的提示条找回进度。",
        confirmLabel: "关闭窗口",
      });
      if (!ok) return;
    } else {
      const ok = await confirmDialog({
        title: "中止调试？",
        message: "调试尚未结束，关闭将中止本次调试运行。确定中止并关闭吗？",
        confirmLabel: "中止并关闭",
        danger: true,
      });
      if (!ok) return;
      // stop 运行中随时受理；中断里还有在途响应时由 abortRun 轮询到运行结束为止
      void abortRun(run.value.id);
    }
  }
  stopPolling();
  sessionSeq += 1; // 中止命令的响应与在途轮询不再回写，避免已关闭的会话“复活”
  run.value = null;
  active.value = false;
  emit("close");
}

onUnmounted(() => {
  stopPolling();
  // 离开页面（路由切换/组件卸载）时调试可能还暂停着：后台把它停掉并释放工位，
  // 否则这个运行既不在执行台、也没有窗口可操作，正式测试一直被拦。
  // 没有暂停点的直接执行模式会自己跑完，不在这里打断。
  if (run.value && run.value.status === "RUNNING" && pausable.value) void abortRun(run.value.id);
  sessionSeq += 1;
});
</script>

<template>
  <AppModal :open="open" width="940px" @close="close">
    <div class="card-header">
      <div><span class="eyebrow">STEP DEBUG</span><h2>单步调试</h2></div>
      <button class="modal-close" aria-label="关闭" @click="close">×</button>
    </div>

    <div v-if="!inSession" class="debug-setup">
      <p class="debug-tip debug-tip-lead">{{ props.copyId ? "以<b>调试副本</b>运行 · 不生成报告、不计复测次数；" : "以当前<b>已保存</b>的流程版本运行 · 不生成报告、不计复测次数；" }}v2 控制流里嵌套的测试项同样可用。</p>
      <div class="debug-setup-grid">
        <div class="debug-setup-left">
          <div class="field"><label for="debug-sn">调试 SN</label><input id="debug-sn" v-model="sn" placeholder="DEBUG-001" maxlength="128"></div>
          <div class="debug-modes">
            <label>执行方式</label>
            <div class="debug-mode-options">
              <label class="debug-mode-item" :class="{ active: startMode === 'breakpoint' }">
                <input v-model="startMode" type="radio" value="breakpoint">
                <span><b>从头单步（断点）</b><small>从头执行，在勾选的测试项 / 动作前暂停，用「单步 / 单步（动作）/ 继续」控制</small></span>
              </label>
              <label class="debug-mode-item" :class="{ active: startMode === 'only' }">
                <input v-model="startMode" type="radio" value="only">
                <span><b>只执行选中这一步</b><small>跳过前后所有步骤，只执行选中的一个测试项</small></span>
              </label>
              <label class="debug-mode-item" :class="{ active: startMode === 'from' }">
                <input v-model="startMode" type="radio" value="from">
                <span><b>从选中步骤开始往后跑</b><small>跳过它前面的测试项，从它开始执行到流程结束</small></span>
              </label>
            </div>
          </div>
          <p class="debug-tip">{{ modeHint }}</p>
          <label v-if="startMode !== 'breakpoint'" class="debug-step-options">
            <input v-model="stepByAction" type="checkbox">
            <span>
              <b>逐动作暂停</b>
              <small>在每个动作执行前暂停：用「单步（动作）」一个动作一个动作地执行。不勾选则直接执行完自动结束（中途不能暂停）。</small>
            </span>
          </label>
          <details class="debug-help">
            <summary>怎么看变量值 · 详细说明</summary>
            <p class="debug-tip">想看某个变量的值：在测试项里加一个「打印变量」动作，填 ${变量名}，放在断言<b>之前</b>。执行时结果会显示在“打印输出”里；逐动作执行时每个动作执行完，完整输出显示在“动作输出”区；全部变量在“变量快照”里查看。</p>
            <p v-if="startMode === 'only'" class="debug-tip">只执行选中的测试项：前后步骤都不执行。变量只有流程初始变量与 SN/工站/操作员，依赖前序步骤变量的动作会失败（这正是要排查的信息）。目标在条件/循环里时也直接执行，不看条件真假。</p>
            <p v-else-if="startMode === 'from'" class="debug-tip">从选中的测试项开始执行到流程结束：它前面的测试项不执行，前序步骤设置的变量不存在；条件/循环/子任务照常生效，目标被前置条件跳过时会给出说明。</p>
          </details>
        </div>
        <div v-if="startMode === 'breakpoint'" class="debug-breakpoints">
          <label>断点（运行到勾选的测试项 / 动作前暂停；点 ▸ 展开单个动作设断点）</label>
          <div class="debug-breakpoint-list">
            <template v-for="node in testNodes" :key="node.id">
              <label class="debug-breakpoint-item" :style="{ paddingLeft: `${8 + node.depth * 14}px` }">
                <button
                  v-if="node.actions.length"
                  type="button"
                  class="debug-node-toggle"
                  :aria-label="expandedNodes.has(node.id) ? '收起这个测试项的动作' : '展开这个测试项的动作'"
                  @click.prevent="toggleNodeExpand(node.id)"
                >{{ expandedNodes.has(node.id) ? "▾" : "▸" }}</button>
                <span v-else class="debug-node-toggle debug-node-toggle-empty">▸</span>
                <input v-model="breakpoints" type="checkbox" :value="node.id">
                <span class="debug-bp-dot" />{{ node.name }}<small>{{ node.scope }} · {{ node.id }}</small>
              </label>
              <template v-if="expandedNodes.has(node.id)">
                <label
                  v-for="(action, index) in node.actions"
                  :key="`${node.id}-${index}`"
                  class="debug-breakpoint-item debug-action-bp"
                  :class="{ disabled: action?.disabled === true }"
                  :style="{ paddingLeft: `${8 + node.depth * 14 + 30}px` }"
                >
                  <span class="debug-node-toggle debug-node-toggle-empty">▸</span>
                  <input v-model="actionBreakpoints" type="checkbox" :value="debugActionKey(node.id, index)">
                  <span class="debug-bp-dot" />{{ index + 1 }}. {{ actionSentence(action) }}<small v-if="action?.disabled === true">（已屏蔽，不会执行）</small>
                </label>
              </template>
            </template>
            <p v-if="!testNodes.length" class="empty-row">流程中没有测试项</p>
          </div>
        </div>
        <div v-else class="debug-breakpoints">
          <label>{{ startMode === "only" ? "选择要执行的测试项" : "选择起始测试项" }}</label>
          <div class="debug-breakpoint-list">
            <label
              v-for="node in testNodes"
              :key="node.id"
              class="debug-breakpoint-item"
              :class="{ active: target === node.id }"
              :style="{ paddingLeft: `${8 + node.depth * 14}px` }"
            >
              <input v-model="target" type="radio" :value="node.id">
              <span class="debug-bp-dot" :class="{ on: target === node.id }" />{{ node.name }}<small>{{ node.scope }} · {{ node.id }}</small>
            </label>
            <p v-if="!testNodes.length" class="empty-row">流程中没有测试项</p>
          </div>
        </div>
      </div>
      <div class="form-actions">
        <button class="btn btn-ghost" type="button" @click="close">取消</button>
        <button class="btn btn-primary" type="button" :disabled="restoring || starting || (startMode !== 'breakpoint' && !target)" @click="start">{{ restoring || starting ? "请稍候…" : "开始调试" }}</button>
      </div>
    </div>

    <div v-else class="debug-session">
      <!-- 状态条 + 调试按钮同行置顶：不管列表多长，控制按钮都始终可见 -->
      <div class="debug-topbar">
        <div class="debug-banner" :class="banner.className" :title="banner.title">{{ banner.text }}</div>
        <div class="debug-controls">
          <template v-if="pausable">
            <button class="btn btn-primary" :disabled="!paused" @click="command('continue')">继续</button>
            <button class="btn btn-secondary" :disabled="!paused" title="执行下一个测试项（整项跑完）后暂停" @click="command('step')">单步</button>
            <button
              class="btn btn-secondary"
              :disabled="!paused"
              title="只执行下一个动作后暂停：进入测试项内部一个动作一个动作地执行"
              @click="command('step_action')"
            >单步（动作）</button>
            <!-- 中止运行中随时可点：后端在动作边界与 sleep 分段之间立即生效，不必等测试项跑完；
                 受理后按钮变“停止中…”（重复点击幂等，不会报错） -->
            <button class="btn btn-ghost" :disabled="run?.status !== 'RUNNING'" @click="command('stop')">{{ aborting ? "停止中…" : "中止" }}</button>
          </template>
          <button v-else-if="run?.status === 'RUNNING'" class="btn btn-ghost" @click="command('stop')">{{ aborting ? "停止中…" : "中止" }}</button>
          <button v-if="run?.status !== 'RUNNING'" class="btn btn-ghost" @click="close">关闭</button>
        </div>
      </div>
      <small v-if="!pausable && run?.status === 'RUNNING'" class="debug-hint debug-direct-hint">直接执行模式（没有逐动作暂停）：执行完自动结束。「中止」立即受理，实时打断在途设备通讯并执行收尾清理后结束，重复点击不会报错。</small>

      <div class="debug-columns">
        <!-- 左列：测试项进度。光标跟着停下的 / 正在执行的步骤走，列表自动滚到它 -->
        <div class="debug-panel debug-steps-panel">
          <label>测试项进度</label>
          <ol ref="stepsEl" class="debug-steps">
            <li
              v-for="(item, index) in run?.items || []"
              :key="item.item_id"
              :class="{ paused: paused && isPausedItem(item), running: item.status === 'RUNNING', current: index === cursorIndex }"
            >
              <span class="debug-bp-dot" :class="{ on: isBreakpoint(item) }" />
              <div class="debug-step-body">
                <div class="debug-step-head">
                  <span class="debug-step-name">{{ item.name }}</span>
                  <button
                    v-if="extractItemCharts(item).length"
                    type="button"
                    class="lead-chart-btn"
                    title="查看测试项变量曲线折线图"
                    @click.stop="openItemCharts(item)"
                  ><NavIcon name="chart" /><span>曲线</span></button>
                  <StatusBadge :status="item.status" />
                  <small v-if="item.duration_ms">{{ formatDuration(item.duration_ms) }}</small>
                </div>
                <!-- 长操作进度（机器升级 / TF 卡上传 / 烧录）：与生产页测试项行同款的细进度条 + 「标签 百分比% · 阶段」 -->
                <span v-if="runningProgress(item)" class="debug-progress">
                  <span class="debug-progress-track" role="progressbar" aria-label="当前测试项进度" :aria-valuenow="runningProgress(item)!.percent" aria-valuemin="0" aria-valuemax="100"><i :style="{ width: `${runningProgress(item)!.percent}%` }" /></span>
                  <span class="debug-step-message debug-progress-text">{{ runningProgress(item)!.label }} {{ runningProgress(item)!.percent }}% · {{ runningProgress(item)!.detail }}</span>
                </span>
                <p
                  v-else-if="item.message"
                  class="debug-step-message"
                  :class="{ fail: item.status === 'FAIL', clamped: !expanded.has(item.item_id || '') && item.message.length > 160 }"
                >{{ item.message }}</p>
                <button
                  v-if="item.message && item.message.length > 160"
                  type="button"
                  class="text-button debug-expand"
                  @click="toggleExpand(item.item_id || '')"
                >{{ expanded.has(item.item_id || '') ? "收起" : "展开全部" }}</button>
                <ul v-if="visibleItemPrints(item.prints).length" class="debug-prints">
                  <li v-for="(entry, index) in visibleItemPrints(item.prints)" :key="index">
                    <span class="debug-print-label">{{ entry.label }}</span> = <span class="debug-print-value">{{ entry.value }}</span>
                    <small v-if="(item.attempts || 0) > 1 && entry.attempt">第 {{ entry.attempt }} 次</small>
                  </li>
                </ul>
                <details v-if="['PASS', 'FAIL'].includes(item.status) && (item.assertions?.length || item.actual || item.expected)" class="debug-detail">
                  <summary class="text-button">完整数据（实际值 / 期望值 / 断言）</summary>
                  <pre class="code-view">{{ itemDetail(item) }}</pre>
                </details>
              </div>
            </li>
            <!-- v2 控制流在执行测试项时才登记明细：起步即暂停/循环下一轮时列表里还没有这一行，补一行“即将执行” -->
            <li v-if="paused && !pausedItem" class="paused current debug-step-pending">
              <span class="debug-bp-dot on" />
              <div class="debug-step-body">
                <div class="debug-step-head">
                  <span class="debug-step-name">{{ pausedName }}</span>
                  <StatusBadge status="PENDING" />
                </div>
                <p class="debug-step-message">即将执行（暂停在{{ debug.mode === "step" ? "单步" : "断点" }}）</p>
              </div>
            </li>
          </ol>
        </div>

        <!-- 右列：当前测试项的动作列表 + 动作输出。点已执行的动作行，在输出区看完整输出 -->
        <div class="debug-main">
          <div v-if="currentActions.length" class="debug-panel">
            <label>{{ actionsTitle }}</label>
            <ol ref="actionsEl" class="debug-actions">
              <li
                v-for="(action, index) in currentActions"
                :key="index"
                :class="[actionState(index, action), { pinned: selectedAction === index, selectable: !!actionResult(index) }]"
                @click="selectAction(index)"
              >
                <span class="debug-action-index">{{ index + 1 }}</span>
                <span class="debug-bp-dot" :class="{ on: isActionBreakpoint(index) }" />
                <div class="debug-action-body">
                  <div class="debug-action-line">
                    <span class="debug-action-text">{{ actionSentence(action) }}</span>
                    <small v-if="actionState(index, action) === 'current'" class="debug-action-flag">即将执行</small>
                  </div>
                  <small v-if="actionState(index, action) !== 'current' && actionResult(index)" class="debug-action-result" :title="actionResult(index)">→ {{ actionResult(index) }}</small>
                </div>
              </li>
            </ol>
          </div>

          <!-- 动作输出：完整结果单独一块等宽显示，不再挤在动作行里；默认跟随最新，点动作行可回看 -->
          <div class="debug-output">
            <div class="debug-output-head">
              <label>动作输出</label>
              <span v-if="outputEntry" class="debug-output-src">第 {{ outputEntry.index + 1 }} 个动作 · {{ actionSentence(outputEntry.action) }}</span>
              <button v-if="selectedAction !== null && selectedAction !== latestResultIndex" type="button" class="text-button" @click="selectedAction = null">回到最新</button>
            </div>
            <pre v-if="outputEntry?.result" class="code-view debug-output-text">{{ outputEntry.result }}</pre>
            <p v-else-if="outputEntry" class="debug-empty">这个动作还没有输出。</p>
            <p v-else class="debug-empty">还没有动作输出：点「单步（动作）」执行一个动作后，它的完整结果显示在这里；点动作列表里已执行的行可以回看那条的输出。</p>
          </div>
        </div>
      </div>

      <!-- 底部分析区：变量快照 / 打印输出。固定高度贴在弹窗底部（可拖上边条调高，双击恢复默认），
           不再随整窗滚出屏幕——调试时变量和打印始终可见，中间列表自己滚动 -->
      <div class="debug-bottom" :style="{ height: `${bottomHeight}px` }">
        <button
          type="button"
          class="debug-resize"
          title="拖拽调整高度（双击恢复默认）"
          aria-label="调整面板高度"
          @pointerdown="startResize"
          @dblclick="resetResize"
        />
        <div class="debug-tabs">
          <button type="button" class="debug-tab" :class="{ active: bottomTab === 'vars' }" @click="bottomTab = 'vars'">变量快照</button>
          <button type="button" class="debug-tab" :class="{ active: bottomTab === 'prints' }" @click="bottomTab = 'prints'">打印输出{{ debug.prints?.length ? `（${debug.prints.length}）` : "" }}</button>
        </div>
        <div class="debug-bottom-body">
          <template v-if="bottomTab === 'vars'">
            <VarSnapshot v-if="hasVariables" :variables="debug.variables || {}" />
            <p v-else class="debug-empty">暂无变量</p>
            <small class="debug-hint">取值方法：设备操作 / 收发动作的「结果保存为」会把结果存成变量；最近一次设备结果固定是 last_response，取某个字段写 ${last_response.state} 这样的路径。</small>
          </template>
          <template v-else>
            <pre v-if="debug.prints?.length" class="code-view debug-print-log">{{ printLog }}</pre>
            <p v-else class="debug-empty">还没有打印输出：在测试项的断言之前加一个「打印变量」动作，填 ${变量名}</p>
          </template>
        </div>
      </div>
    </div>
  </AppModal>
  <ItemChartModal
    :open="!!chartModalState"
    :title="chartModalState?.title"
    :charts="chartModalState?.charts || []"
    @close="chartModalState = null"
  />
  <!-- 调试运行走到人工确认/人工输入动作：同样弹窗等操作（叠在调试窗口上面），处理完立刻刷新一次 -->
  <InteractionModal :run="run" @done="poll" />
  <!-- 调试运行走到摄像头实时画面动作：弹窗显示设备摄像头实时画面，确认后立刻刷新一次 -->
  <CameraLiveModal :run="run" @done="poll" />
</template>

<style scoped>
.debug-setup, .debug-session { padding: 16px 18px 18px; }
/* 会话视图撑满弹窗可用高度（86vh 减掉 card-header 约 51px，留 3px 余量）：
   整窗不再滚动，顶部控制条与底部的变量快照/打印输出始终可见，滚动只发生在各列表内部 */
.debug-session { display: flex; flex-direction: column; max-height: calc(86vh - 54px); }
.debug-topbar { flex: none; }
.debug-tip { margin-bottom: 10px; color: var(--text-2); font-size: 12.5px; line-height: 1.7; }
.debug-tip b { color: var(--text-1); }
.debug-setup .field { margin-bottom: 14px; }
/* 设置界面两栏：左边执行方式与说明，右边测试项列表——列表不再被长说明挤扁 */
.debug-setup-grid { display: grid; grid-template-columns: minmax(300px, 360px) minmax(0, 1fr); gap: 4px 18px; align-items: start; }
.debug-setup-left { min-width: 0; }
.debug-tip-lead { margin-bottom: 12px; }
.debug-help { margin-top: 2px; }
.debug-help > summary { color: var(--text-2); font-size: 12px; font-weight: 600; cursor: pointer; user-select: none; }
.debug-help > summary:hover { color: var(--text-1); }
.debug-help > p { margin-top: 8px; margin-bottom: 0; }
@media (max-width: 820px) { .debug-setup-grid { grid-template-columns: minmax(0, 1fr); } }
.debug-modes { margin-bottom: 12px; }
.debug-modes > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-mode-options { display: grid; gap: 6px; }
.debug-mode-item { display: flex; align-items: flex-start; gap: 9px; padding: 8px 10px; border: 1px solid var(--border); border-radius: var(--radius); cursor: pointer; }
.debug-mode-item:hover { background: var(--surface-2); }
.debug-mode-item.active { border-color: var(--primary); background: var(--primary-soft); }
.debug-mode-item input { margin-top: 3px; accent-color: var(--primary); }
.debug-mode-item span { display: flex; flex-direction: column; gap: 2px; }
.debug-mode-item b { font-size: 13px; font-weight: 600; }
.debug-mode-item small { color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
.debug-step-options { display: flex; align-items: flex-start; gap: 9px; margin-bottom: 12px; padding: 8px 10px; border: 1px solid var(--border); border-radius: var(--radius); cursor: pointer; }
.debug-step-options:hover { background: var(--surface-2); }
.debug-step-options input { margin-top: 3px; accent-color: var(--primary); }
.debug-step-options span { display: flex; flex-direction: column; gap: 2px; }
.debug-step-options b { font-size: 13px; font-weight: 600; }
.debug-step-options small { color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
.debug-direct-hint { margin: 0 0 10px; }
.debug-breakpoints { margin-top: 14px; }
.debug-breakpoints > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-breakpoint-list { max-height: min(48vh, 430px); overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); padding: 6px; }
.debug-breakpoint-item { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; font-size: 13px; cursor: pointer; }
.debug-breakpoint-item:hover { background: var(--surface-2); }
.debug-breakpoint-item.active { background: var(--primary-soft); }
.debug-breakpoint-item small { color: var(--text-3); font-size: 11px; font-family: var(--mono); }
.debug-breakpoint-item input { accent-color: var(--primary); }
.debug-breakpoint-list .debug-action-bp { font-size: 12.5px; }
.debug-breakpoint-list .debug-action-bp > small { font-family: inherit; }
.debug-breakpoint-list .debug-action-bp.disabled > :not(input) { color: var(--text-3); }
.debug-node-toggle { flex: none; width: 18px; height: 18px; padding: 0; border: 0; border-radius: 4px; background: none; color: var(--text-3); font-size: 12px; line-height: 18px; text-align: center; cursor: pointer; }
.debug-node-toggle:hover { background: var(--surface); color: var(--text-1); }
/* 没有动作可展开的行留一个同样宽的占位，让名称与别的行对齐 */
.debug-node-toggle-empty { visibility: hidden; }
.debug-bp-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--border-strong); flex: none; }
.debug-bp-dot.on { background: var(--fail); }
/* 会话顶栏：状态条 + 调试按钮同一行，按钮不再沉在页面最底部 */
.debug-topbar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; margin-bottom: 12px; }
.debug-banner { flex: 1 1 320px; min-width: 0; padding: 10px 13px; border-radius: var(--radius); background: var(--running-soft); color: var(--running); font-size: 13px; font-weight: 600; }
.debug-controls { display: flex; flex: none; gap: 8px; }
.debug-banner.paused { background: var(--warning-soft); color: var(--warning); }
.debug-banner.pass { background: var(--pass-soft); color: var(--pass); }
.debug-banner.fail { background: var(--fail-soft); color: var(--fail); }

/* 会话主体两栏：左列测试项进度，右列动作列表 + 动作输出。占据顶栏与底部分析区之间的全部空间，
   列表超出时在各自内部滚动（grid 行 minmax(0,1fr) 让列高跟随中段可用高度） */
.debug-columns {
  flex: 1 1 auto;
  min-height: 120px;
  display: grid;
  grid-template-columns: minmax(260px, 330px) minmax(0, 1fr);
  grid-template-rows: minmax(0, 1fr);
  gap: 14px;
}
.debug-steps-panel, .debug-main { min-width: 0; min-height: 0; }
.debug-steps-panel { display: flex; flex-direction: column; }
.debug-steps-panel > label { flex: none; }
.debug-main { display: flex; flex-direction: column; gap: 10px; }
.debug-main > .debug-panel { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; margin-bottom: 0; }
.debug-main > .debug-panel > label { flex: none; }

/* 测试项列表：名称 + 状态 + 完整结果信息（长信息默认 3 行，可展开）+ 打印值 + 可展开的完整数据 */
.debug-steps { margin: 0; padding: 0; list-style: none; flex: 1 1 auto; min-height: 0; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); }
.debug-steps > li { display: flex; align-items: flex-start; gap: 9px; padding: 8px 9px; border-bottom: 1px solid var(--border); font-size: 13px; position: relative; }
.debug-steps > li:last-child { border-bottom: 0; }
.debug-steps > li.paused { background: var(--warning-soft); }
.debug-steps > li.running { background: var(--running-soft); }
.debug-steps > li > .debug-bp-dot { margin-top: 6px; }
/* 光标：停下的 / 正在执行的步骤行首一个箭头（暂停琥珀色、执行中蓝色），与行首的断点圆点同高 */
.debug-steps > li.current::before {
  content: "";
  position: absolute;
  left: 0;
  top: 14px;
  width: 5px;
  height: 8px;
  background: var(--running);
  clip-path: polygon(0 0, 100% 50%, 0 100%);
}
.debug-steps > li.current.paused::before { background: var(--warning); }
.debug-step-body { flex: 1; min-width: 0; }
.debug-step-head { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 9px; }
.debug-step-head small { margin-left: auto; color: var(--text-3); font-size: 11px; }
.debug-step-name { flex: none; font-weight: 600; }
.debug-step-message { margin: 4px 0 0; color: var(--text-3); font-size: 12px; line-height: 1.55; white-space: pre-wrap; word-break: break-all; }
.debug-step-message.fail { color: var(--fail); }
.debug-step-message.clamped { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; }
/* 长操作进度（机器升级 / TF 卡上传 / 烧录）：细条与生产页测试项行同款；阶段说明沿用本列表的消息字体，可换行不截断 */
.debug-progress { display: block; }
.debug-progress-track { display: block; margin-top: 7px; height: 3px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
.debug-progress-track i { display: block; height: 100%; background: var(--primary); border-radius: 2px; transition: width .25s; }
.debug-progress-text { display: block; margin-top: 2px; line-height: 1.4; }
.debug-expand { margin-top: 2px; font-size: 11.5px; }
.debug-prints { margin: 6px 0 0; padding: 0; list-style: none; }
.debug-prints li { padding: 3px 8px; border-radius: 5px; background: var(--surface-2); font: 11.5px/1.5 var(--mono); word-break: break-all; }
.debug-prints li + li { margin-top: 3px; }
.debug-prints li small { margin-left: 8px; color: var(--text-3); font-size: 11px; }
.debug-print-label { color: var(--text-2); }
.debug-print-value { color: var(--primary-strong); }
.debug-detail { margin-top: 5px; }
.debug-detail .code-view { max-height: 260px; margin-top: 4px; overflow: auto; }

/* 当前测试项的动作列表：序号 + 动作说明 + 单行结果摘要（完整输出在下方“动作输出”区）；
   光标（即将执行的动作）行首琥珀色箭头；已执行的行可点，点中后左缘蓝色条标记“输出区显示的是这条” */
.debug-actions { margin: 0; padding: 0; list-style: none; flex: 1 1 auto; min-height: 0; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); }
.debug-actions > li { display: flex; align-items: flex-start; gap: 8px; padding: 6px 10px; border-bottom: 1px solid var(--border); font-size: 12.5px; line-height: 1.55; position: relative; }
.debug-actions > li:last-child { border-bottom: 0; }
.debug-actions > li.current { background: var(--warning-soft); }
.debug-actions > li.selectable { cursor: pointer; }
.debug-actions > li.selectable:hover { background: var(--surface-2); }
.debug-actions > li.pinned { box-shadow: inset 3px 0 0 var(--primary); }
.debug-actions > li.current::before {
  content: "";
  position: absolute;
  left: 0;
  top: 10px;
  width: 5px;
  height: 8px;
  background: var(--warning);
  clip-path: polygon(0 0, 100% 50%, 0 100%);
}
.debug-actions > li.done { color: var(--text-2); }
.debug-actions > li.disabled { color: var(--text-3); }
.debug-actions > li.disabled .debug-action-text { text-decoration: line-through; }
.debug-actions > li > .debug-bp-dot { margin-top: 6px; }
.debug-action-index { flex: none; width: 18px; color: var(--text-3); font: 11.5px/1.7 var(--mono); text-align: right; }
.debug-action-body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.debug-action-line { display: flex; align-items: baseline; gap: 8px; }
.debug-action-text { word-break: break-all; }
.debug-action-flag { flex: none; color: var(--warning); font-size: 11.5px; font-weight: 600; }
.debug-action-result { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--primary-strong); font: 11.5px/1.55 var(--mono); }

/* 动作输出区：完整输出单独一块等宽显示，不再挤在动作行里 */
.debug-output { flex: none; }
.debug-output-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 5px; }
.debug-output-head > label { display: block; margin-bottom: 0; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-output-src { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-3); font-size: 11.5px; }
.debug-output-text { max-height: 150px; }

/* 底部分析区（变量快照 / 打印输出页签）：固定高度贴在弹窗底部，上边条可拖拽调高 */
.debug-bottom {
  position: relative;
  flex: none;
  margin-top: 14px;
  display: flex;
  flex-direction: column;
  padding: 8px 10px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
}
.debug-resize {
  position: absolute;
  top: -7px;
  left: 0;
  right: 0;
  height: 14px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: none;
  cursor: row-resize;
  touch-action: none;
  z-index: 2;
}
.debug-resize:hover, .debug-resize:active { background: var(--primary-soft); }
.debug-resize:focus-visible { outline: 2px solid var(--primary); }
.debug-bottom-body { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; }
.debug-bottom-body .debug-empty { flex: none; }
.debug-print-log { flex: 1 1 auto; min-height: 0; white-space: pre-wrap; word-break: break-all; }
.debug-bottom-body > .debug-hint { flex: none; margin-top: 6px; margin-bottom: 0; }

/* 变量快照与打印输出面板（页签切换，减少纵向堆叠） */
.debug-panel { margin-bottom: 12px; }
.debug-panel > label { display: block; margin-bottom: 5px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-panel .code-view { max-height: 180px; overflow: auto; }
.debug-tabs { display: flex; gap: 6px; margin-bottom: 8px; }
.debug-tab { padding: 4px 12px; border: 1px solid var(--border); border-radius: 999px; background: none; color: var(--text-2); font-size: 12px; cursor: pointer; }
.debug-tab:hover { color: var(--text-1); }
.debug-tab.active { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); font-weight: 600; }
.debug-empty { margin: 0; padding: 10px 12px; border: 1px dashed var(--border-strong); border-radius: var(--radius); color: var(--text-3); font-size: 12px; line-height: 1.6; }
.debug-hint { display: block; margin-top: 6px; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
.lead-chart-btn { display: inline-flex; align-items: center; gap: 3px; padding: 1px 6px; border: 1px solid rgba(34, 197, 94, .45); border-radius: 5px; background: rgba(34, 197, 94, .1); color: #22c55e; font-size: 10.5px; line-height: 1.4; cursor: pointer; }
.lead-chart-btn:hover { background: rgba(34, 197, 94, .2); }
.lead-chart-btn :deep(svg) { width: 12px; height: 12px; }
</style>
