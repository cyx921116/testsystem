<script setup lang="ts">
/** 流程编排页：流程库 + 流程时间线 / JSON 双模式编辑、编译校验与版本发布。 */
import { computed, nextTick, onBeforeUnmount, onMounted, onUnmounted, provide, ref, watch, watchEffect } from "vue";
import { onBeforeRouteLeave } from "vue-router";
import { ApiError, api, apiBlob } from "../lib/api";
import { clone, downloadBlob, downloadText, fileTimestamp } from "../lib/format";
import { canApplyAsyncDraft, decideSaveWriteback, draftStampOf } from "../lib/flowChangeState";
import type { MasterItem, ScriptCopyInfo, ScriptInfo, TestRun } from "../lib/types";
import { createAction, createNode, defaultExecuteParams, firstCarveraComm, retryAskStats, setAllRetryAsk } from "../flow/model";
import { actionTitle } from "../flow/actionText";
import type { Action } from "../flow/types";
import { flowClipboard, clearFlowClipboard } from "../flow/clipboard";
import FlowTimelineEditor from "../flow/FlowTimelineEditor.vue";
import FinishActionsEditor from "../flow/FinishActionsEditor.vue";
import StepListEditor from "../flow/StepListEditor.vue";
import OutlineEditor from "../flow/OutlineEditor.vue";
import FlowWorkbench from "../flow/FlowWorkbench.vue";
import JsonFlowEditor from "../flow/JsonFlowEditor.vue";
import AppModal from "../components/AppModal.vue";
import DebugModal from "../components/DebugModal.vue";
import ScriptImportModal from "../components/ScriptImportModal.vue";
import { loadCommItems } from "../stores/commItems";
import { confirmDialog } from "../stores/confirm";
import { modalStack } from "../stores/modals";
import { data, loadFlasherProfiles, loadFirmware, loadMasterData, loadScripts } from "../stores/data";
import { hubMode } from "../stores/hubMode";
import { toast } from "../stores/toast";

/**
 * 流程编排页：单卡片编辑台——头栏（流程库开关 / 名称 / 版本 / 操作）+ 元信息行（产品 / 工站 / 复测 / 简易专家 / 模式），
 * 主体左侧流程库（按产品分组，可搜索/筛选，可整栏收起）+ 右侧流程时间线 / JSON（共享同一份草稿，保存时后端编译固化版本）。
 */

// 主服务端控制台的「脚本库」表格视图接管了流程库：外层传 hideLibrary 时本页只当编辑工作台（流程库整栏收起、开关隐藏），
// 流程的选择由外层设置 hubMode.flowId，这里通过下面的 watch 打开对应流程。
const props = defineProps<{ hideLibrary?: boolean }>();

const draft = ref<any>(null);
// 变量下拉（VariablePicker）从草稿收集流程变量与已读取信号；子组件通过 inject 读取
provide("flowDefinition", draft);
const draftId = ref<number | null>(null);
const draftVersion = ref<number | null>(null);
/** 服务端上这份草稿的保存时间：保存时带回去，别人在这期间存过就被拒（主服务端上多人可能同时改同一份流程） */
const draftSavedAt = ref("");
/** 编辑器实例标识：每次打开/新建/复制/导入草稿递增。新建草稿的 draftId 是 null，光靠 draftId 区分不开，大纲/列表的折叠与展开状态要按它复位。 */
const draftKey = ref(0);
/** 流程库概况（页头右侧）：总条数与启用条数 */
const librarySummary = computed(() => {
  const total = data.scripts.length;
  const enabled = data.scripts.filter((script) => script.enabled).length;
  return `共 ${total} 条流程 · ${enabled} 条启用`;
});
const mode = ref<"list" | "outline" | "timeline" | "json" | "blocks">("timeline");
const validation = ref<{ valid: boolean; message?: string; errors?: string[]; warnings?: string[] } | null>(null);

// 流程库视图记忆（sessionStorage，按标签页保存）：离开本页再回来恢复上次的分组展开、滚动位置、选中流程与筛选
interface LibraryViewState {
  expanded: string[];
  selectedId: number | null;
  scrollTop: number;
  search: string;
  statusFilter: "all" | "enabled" | "disabled";
}
const LIBRARY_VIEW_KEY = hubMode.enabled ? "pilot.scriptLibraryView.hub" : "pilot.scriptLibraryView.local";
function readLibraryViewState(): LibraryViewState | null {
  try {
    const raw = sessionStorage.getItem(LIBRARY_VIEW_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<LibraryViewState>;
    return {
      expanded: Array.isArray(parsed.expanded) ? parsed.expanded.filter((x): x is string => typeof x === "string") : [],
      selectedId: typeof parsed.selectedId === "number" ? parsed.selectedId : null,
      scrollTop: typeof parsed.scrollTop === "number" ? parsed.scrollTop : 0,
      search: typeof parsed.search === "string" ? parsed.search : "",
      statusFilter: parsed.statusFilter === "enabled" || parsed.statusFilter === "disabled" ? parsed.statusFilter : "all",
    };
  } catch {
    return null;
  }
}
const initialLibraryView = readLibraryViewState();
let libraryScrollTop = initialLibraryView?.scrollTop ?? 0;
let suspendGroupWatch = true;

const librarySearch = ref(initialLibraryView?.search ?? "");
const statusFilter = ref<"all" | "enabled" | "disabled">(initialLibraryView?.statusFilter ?? "all");
const debugOpen = ref(false);
const saving = ref(false);
const importOpen = ref(false);
const timelineRef = ref<InstanceType<typeof FlowTimelineEditor> | null>(null);
const jsonEditorRef = ref<InstanceType<typeof JsonFlowEditor> | null>(null);
let disposed = false;

// ---------- 未保存更改跟踪 ----------
// 修订号计数：任何编辑（草稿引用替换 / 元信息原地修改）递增 draftRevision，保存后 markSaved 对齐。
// 不再用 JSON.stringify 逐字节对比（过去每次按键都整树序列化两次，大流程下明显拖慢输入）；
// 保存防串写等需要精确对比的场景仍在那一刻单独 stringify。
const draftRevision = ref(0);
const savedRevision = ref(0);
/** 已保存草稿的引用：撤销/重做回到这个引用时内容与已保存版本一致，不应再显示“未保存”。 */
let savedSnapshot: any = null;
/** JSON 编辑器里有还没解析回草稿的输入（防抖窗口内或 JSON 非法）：也算未保存，离开前要拦。 */
const jsonDirty = ref(false);
const isDirty = computed(() => !!draft.value
  && ((draft.value !== savedSnapshot && draftRevision.value !== savedRevision.value) || jsonDirty.value));

watch(draft, () => {
  draftRevision.value += 1;
}, { flush: "sync" }); // 同步递增：openScript/saveScript 里“先替换再 markSaved()”的顺序才能对齐基线

/** 保存/打开/新建成功后调用：当前修订视为已保存基线。 */
function markSaved() {
  savedRevision.value = draftRevision.value;
  savedSnapshot = draft.value;
  jsonDirty.value = false;
}

// ---------- 撤销 / 重做（草稿级历史） ----------
// 历史保存的是草稿引用：编辑器全部走不可变更新（setAt/updateNode 逐层浅拷贝），
// 旧引用不会被后续编辑改掉，存引用比每次 JSON 深拷贝便宜得多。
// 连续输入按 400ms 合并为一步，避免一个字符一条撤销记录。
const HISTORY_LIMIT = 100;
const undoStack = ref<any[]>([]);
const redoStack = ref<any[]>([]);
/** 当前输入“爆发”开始前的草稿：合并窗口结束后才压入撤销栈。 */
const pendingHistory = ref<any>(null);
let historyTimer: ReturnType<typeof setTimeout> | null = null;
/** 静默替换草稿（打开/保存/撤销本身）不应再生成历史记录。 */
let applyingHistory = false;

function clearHistory() {
  undoStack.value = [];
  redoStack.value = [];
  pendingHistory.value = null;
  if (historyTimer) {
    clearTimeout(historyTimer);
    historyTimer = null;
  }
}

function pushHistory(snapshot: any) {
  if (snapshot === undefined || snapshot === null) return;
  const next = [...undoStack.value, snapshot];
  undoStack.value = next.length > HISTORY_LIMIT ? next.slice(next.length - HISTORY_LIMIT) : next;
}

function flushHistory() {
  if (historyTimer) {
    clearTimeout(historyTimer);
    historyTimer = null;
  }
  if (pendingHistory.value !== null) {
    pushHistory(pendingHistory.value);
    pendingHistory.value = null;
  }
}

/** 打开流程 / 保存回写 / 撤销重做时替换草稿：不产生新的撤销记录。 */
function replaceDraftSilently(next: any) {
  applyingHistory = true;
  draft.value = next;
  applyingHistory = false;
}

watch(draft, (_next, previous) => {
  if (applyingHistory) return;
  redoStack.value = [];
  if (pendingHistory.value === null) pendingHistory.value = previous ?? null;
  if (historyTimer) clearTimeout(historyTimer);
  historyTimer = setTimeout(() => {
    historyTimer = null;
    flushHistory();
  }, 400);
}, { flush: "sync" });

const canUndo = computed(() => !!draft.value && mode.value !== "json" && !jsonDirty.value
  && (undoStack.value.length > 0 || pendingHistory.value !== null));
const canRedo = computed(() => !!draft.value && mode.value !== "json" && !jsonDirty.value && redoStack.value.length > 0);

function undoDraft() {
  if (!canUndo.value) return;
  flushHistory();
  const previous = undoStack.value[undoStack.value.length - 1];
  if (previous === undefined) return;
  undoStack.value = undoStack.value.slice(0, -1);
  redoStack.value = [...redoStack.value, draft.value];
  replaceDraftSilently(previous);
}

function redoDraft() {
  if (!canRedo.value) return;
  flushHistory();
  const next = redoStack.value[redoStack.value.length - 1];
  if (next === undefined) return;
  redoStack.value = redoStack.value.slice(0, -1);
  pushHistory(draft.value);
  replaceDraftSilently(next);
}

/** 有未保存更改时先确认；返回是否可以继续切换/新建/离开本页。 */
async function confirmDiscard(): Promise<boolean> {
  if (!isDirty.value) return true;
  return confirmDialog({
    title: "放弃未保存的修改？",
    message: "当前流程有未保存的更改，继续操作将丢失这些更改。",
    confirmLabel: "放弃修改",
    danger: true,
  });
}

/** 切到别的页面（侧边栏导航、通讯项选择器的跳转）前走同一套未保存确认。 */
onBeforeRouteLeave(() => confirmDiscard());

/** 刷新/关闭标签页：浏览器自带的离开提示（这里的文案浏览器不允许自定义）。 */
function onBeforeUnload(event: BeforeUnloadEvent) {
  if (!isDirty.value) return;
  event.preventDefault();
  event.returnValue = "";
}

/** 步骤式（v1）流程：直接编辑测试项保持 v1，引入控制节点才升级 v2。 */
const isV1 = computed(() => !!draft.value && Number(draft.value.schema_version || 1) === 1);

/** 用户手动选过编辑模式后，切到另一条流程时不再强行拉回默认。 */
const modePicked = ref(false);
watch(draftId, () => {
  if (!draft.value || modePicked.value) return;
  mode.value = isV1.value ? "list" : "outline";
});
watch(isV1, (v1) => {
  // v1 引入控制节点升级成 v2（或 JSON 里改回 v1）时跟随格式切换默认模式；用户选过就尊重用户
  if (modePicked.value) return;
  if (v1 && mode.value === "outline") mode.value = "list";
  if (!v1 && mode.value === "list") mode.value = "outline";
});

/** 列表 / 大纲 / 流程图 / JSON 切换：从 JSON 切走时还有没解析回草稿的输入要先确认，避免静默丢掉。 */
async function pickMode(next: "list" | "outline" | "timeline" | "json" | "blocks") {
  if (next !== mode.value && jsonDirty.value) {
    const ok = await confirmDialog({
      title: "JSON 还有未生效的修改",
      message: "JSON 里还有无法解析或尚未生效的内容，切换后会丢失。要继续吗？",
      confirmLabel: "丢弃并切换",
      danger: true,
    });
    if (!ok) return;
    jsonDirty.value = false;
  }
  modePicked.value = true;
  mode.value = next;
}

/** localStorage 读失败（隐私模式/禁用存储）不能让整页 setup 失败。 */
function storedFlag(key: string): boolean {
  try {
    return localStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

function storeFlag(key: string, value: boolean) {
  try {
    localStorage.setItem(key, value ? "1" : "0");
  } catch {
    /* 存不进去就算了：只失去“下次记住”的便利 */
  }
}

// ---------- 简易 / 专家（元信息行开关，记忆在 localStorage） ----------
const SIMPLE_STORAGE_KEY = "testsystem.flowV2SimpleMode";
const simpleMode = ref(true);
try {
  if (localStorage.getItem(SIMPLE_STORAGE_KEY) === "0") simpleMode.value = false;
} catch {
  /* 本地存储不可用时用默认值 */
}
function setSimpleMode(value: boolean) {
  simpleMode.value = value;
  storeFlag(SIMPLE_STORAGE_KEY, value);
}

// ---------- 流程库折叠 ----------
// 头栏「流程库」按钮整栏收起 / 展开，给编辑器让出宽度；状态记忆在 localStorage。
// Hub 表格视图（hideLibrary）下强制收起且不显示开关。
const libraryCollapsed = ref(storedFlag("pilot.scriptLibraryCollapsed") || !!props.hideLibrary);
watch(() => props.hideLibrary, (hide) => {
  if (hide) libraryCollapsed.value = true;
});

function toggleLibrary() {
  libraryCollapsed.value = !libraryCollapsed.value;
  storeFlag("pilot.scriptLibraryCollapsed", libraryCollapsed.value);
}

// ---------- 流程库（按产品分组 + 搜索 + 折叠） ----------

interface ScriptGroup {
  code: string;
  name: string;
  scripts: ScriptInfo[];
}

const groups = computed<ScriptGroup[]>(() => {  const byProduct = new Map<string, ScriptInfo[]>();
  data.scripts.forEach((script) => {
    const key = script.product_model || "";
    if (!byProduct.has(key)) byProduct.set(key, []);
    byProduct.get(key)!.push(script);
  });
  const result: ScriptGroup[] = data.master.products
    .filter((item) => item.enabled)
    .map((item) => {
      const scripts = byProduct.get(item.code) || [];
      byProduct.delete(item.code);
      return { code: item.code, name: item.name, scripts };
    });
  const masterLoaded = data.master.products.length > 0;
  byProduct.forEach((scripts, code) => {
    const known = data.master.products.find((item) => item.code === code);
    result.push({ code, name: known ? `${known.name}（已停用）` : (masterLoaded ? "不在主数据" : ""), scripts });
  });
  return result;
});

/** 搜索 + 状态筛选：匹配产品编号/名称时保留整组；否则按流程名/工站过滤组内流程。 */
const stationFilter = ref("*");
const libraryOrder = ref("recent");
const pendingOnly = ref(false);
const availableStations = computed(() => [...new Set(data.scripts.map(s => s.station_code || ""))].sort());
const filteredGroups = computed<ScriptGroup[]>(() => {
  const words = librarySearch.value.trim().toLowerCase().split(/\s+/);
  return groups.value.map(group => {
    const scripts = group.scripts.filter(script => {
      if (statusFilter.value !== "all" && (statusFilter.value === "enabled") !== script.enabled) return false;
      if (stationFilter.value !== "*" && (script.station_code || "") !== stationFilter.value) return false;
      if (pendingOnly.value && !script.has_draft && !(script.distribution && script.distribution.synced < script.distribution.total)) return false;
      const text = [group.code, group.name, script.name, script.station_code, script.uid, "v" + script.version].join(" ").toLowerCase();
      return words.every(w => text.includes(w));
    });
    if (libraryOrder.value === "name") scripts.sort((a,b) => a.name.localeCompare(b.name, "zh-CN", { numeric: true }));
    if (libraryOrder.value === "size") scripts.sort((a,b) => (b.step_count || 0) - (a.step_count || 0));
    if (libraryOrder.value === "recent") scripts.sort((a,b) => (b.updated_at || "").localeCompare(a.updated_at || ""));
    return { ...group, scripts };
  }).filter(g => g.scripts.length || (!pendingOnly.value && stationFilter.value === "*" && statusFilter.value === "all"
    && words.every(w => (g.code + " " + g.name).toLowerCase().includes(w))));
});
const matchesCount = computed(() => filteredGroups.value.reduce((sum,g) => sum + g.scripts.length, 0));
function resetFilters() {
  librarySearch.value = "";
  stationFilter.value = "*";
  statusFilter.value = "all";
  pendingOnly.value = false;
}

/** 展开的组：可同时展开多个产品组方便对照；打开流程只补展开其所在组，不挤掉已展开的分组。 */
const expandedGroups = ref<Set<string>>(new Set(initialLibraryView?.expanded ?? []));
const scriptListEl = ref<HTMLElement | null>(null);

watch([librarySearch, stationFilter, statusFilter, pendingOnly], () => {
  if (librarySearch.value.trim() || stationFilter.value !== "*" || pendingOnly.value || statusFilter.value !== "all") {
    expandedGroups.value = new Set(filteredGroups.value.map(g => g.code));
  }
});
function isExpanded(group: ScriptGroup): boolean {
  return expandedGroups.value.has(group.code);
}

function toggleGroup(group: ScriptGroup) {
  const next = new Set(expandedGroups.value);
  if (next.has(group.code)) next.delete(group.code);
  else next.add(group.code);
  expandedGroups.value = next;
}

function collapseAllGroups() {
  expandedGroups.value = new Set();
}

function expandDraftGroup() {
  if (!draft.value) return;
  const code = draft.value.product_model || "";
  if (!expandedGroups.value.has(code)) {
    const next = new Set(expandedGroups.value);
    next.add(code);
    expandedGroups.value = next;
  }
}

/** 搜索时自动展开命中的分组；用户仍可通过组头或“全部收起”手动折叠 */
watch(librarySearch, (keyword) => {
  if (!keyword.trim() || !suspendGroupWatch) return;
  expandedGroups.value = new Set(filteredGroups.value.map((group) => group.code));
});

function saveLibraryView() {
  try {
    const view: LibraryViewState = {
      expanded: [...expandedGroups.value],
      selectedId: draftId.value,
      scrollTop: scriptListEl.value?.scrollTop ?? libraryScrollTop,
      search: librarySearch.value,
      statusFilter: statusFilter.value,
    };
    sessionStorage.setItem(LIBRARY_VIEW_KEY, JSON.stringify(view));
  } catch {
    /* 存不进去只失去切页记忆，不影响编辑 */
  }
}

function onLibraryScroll() {
  if (scriptListEl.value) libraryScrollTop = scriptListEl.value.scrollTop;
  saveLibraryView();
}

watch(expandedGroups, saveLibraryView, { deep: true });
watch([librarySearch, statusFilter], saveLibraryView);
watch(draftId, () => {
  if (!suspendGroupWatch) expandDraftGroup();
  saveLibraryView();
});

// ---------- 主服务端控制台（Hub 模式）----------
// 这套页面在主服务端上行为略有不同：保存 = 存草稿（不升版本、不下发），发布由外层的发布条做；
// 没有单步调试。当前打开哪个流程、有没有未保存的修改交给外层，外层发布 / 放弃草稿后让这里重新取一遍。
/** 云端汇总是只读的：不能新建 / 保存 / 启停 / 删除，只能看 */
// ---------- 调试副本（终端）：编辑/单步调试都跑副本，生产脚本只读 ----------
// 每流程一份副本；「新建调试副本」后编辑器绑定副本内容，保存/提交都走副本接口。
const copyInfo = ref<ScriptCopyInfo | null>(null);
const copyLoading = ref(false);
/** 终端上：没有打开调试副本时生产脚本只读（Hub 云端只读维持原样） */
const readonly = computed(() => (hubMode.enabled && hubMode.cloud) || (!hubMode.enabled && copyInfo.value === null));

watch([draftId, isDirty, draftSavedAt], ([id, dirty, stamp]) => {
  hubMode.draftSavedAt = stamp;
  hubMode.flowId = id;
  hubMode.flowDirty = dirty;
}, { flush: "sync" });
watch(() => hubMode.flowReload, () => {
  if (hubMode.flowId !== null) void openScript(hubMode.flowId, true);
  else if (hubMode.enabled) resetRemovedDraft();
});
// Hub 脚本库表格（外层）选中流程时从外部打开：丢弃未保存修改的确认由外层做过，这里直接打开目标
watch(() => hubMode.flowId, (id) => {
  if (hubMode.enabled && id !== null && id !== draftId.value && !disposed) void openScript(id, false, true);
});

// ---------- 草稿打开/新建/复制/启停 ----------

/** ``force``：外层（发布 / 放弃草稿后）要求重新取当前流程，哪怕编辑器里打开的就是它。
 *  ``skipConfirm``：调用方已经确认过要丢弃当前修改（比如“别人刚保存过，重新打开”）。 */
let openSequence = 0;
async function openScript(scriptId: number, force = false, skipConfirm = false) {
  closeFloatingMenus();
  const seq = ++openSequence;
  const previousKey = draftKey.value;
  const previousRevision = draftRevision.value;
  if (scriptId === draftId.value && !force) return;
  if (saving.value) { toast("正在保存流程，请等保存完成后再切换", "error"); return; }
  if (!skipConfirm && !(await confirmDiscard())) return;
  const summary = data.scripts.find((item) => item.id === scriptId);
  if (!summary) return;
  // 列表接口只发摘要（大流程库时全量定义是几十 MB 的传输）：打开哪个流程再取哪份定义
  let full: ScriptInfo;
  try {
    full = await api<ScriptInfo>(`/api/scripts/${scriptId}`);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (seq !== openSequence || previousKey !== draftKey.value || previousRevision !== draftRevision.value) return;
  draftId.value = full.id;
  draftVersion.value = full.version;
  draftSavedAt.value = full.draft?.saved_at ?? "";
  draft.value = clone(full.definition);
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
  // 终端：打开已同步流程后挂上它的调试副本（如有）
  if (!hubMode.enabled) {
    if (full.uid) void loadCopyFor(full.uid);
    else copyInfo.value = null;
  }
}

function resetRemovedDraft() {
  draftId.value = null;
  draftVersion.value = 0;
  draftSavedAt.value = "";
  draft.value = newScriptDraft();
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
  copyInfo.value = null;
}

function newScriptDraft(productCode = ""): any {
  const firstProduct = data.master.products.find((item) => item.enabled);
  return {
    schema_version: 1,
    name: "新产品测试流程",
    product_model: productCode || (firstProduct ? firstProduct.code : ""),
    station_code: "",
    variables: {},
    steps: [createNode("test")],
  };
}

// ---------- 新建流程弹窗（名称 / 产品 / 工站 / 格式） ----------
const newFlowOpen = ref(false);
const newFlowName = ref("");
const newFlowProduct = ref("");
const newFlowStation = ref("");
const newFlowSchema = ref<1 | 2>(2);

function openNewFlow(productCode = "") {
  if (readonly.value) return;
  closeFloatingMenus();
  const firstProduct = data.master.products.find((item) => item.enabled);
  newFlowName.value = "";
  newFlowProduct.value = productCode || (firstProduct ? firstProduct.code : "");
  newFlowStation.value = "";
  newFlowSchema.value = 2;
  newFlowOpen.value = true;
}

const newFlowProductOptions = computed(() => masterOptions(data.master.products, newFlowProduct.value, "请选择产品"));
const newFlowStationOptions = computed(() => {
  const product = newFlowProduct.value;
  const compatible = data.master.stations.filter((item) => !product || !item.product_model || item.product_model === product);
  return masterOptions(compatible, newFlowStation.value, "不限工站", data.master.stations);
});
watch(newFlowProduct, (product) => {
  const station = data.master.stations.find((item) => item.code === newFlowStation.value);
  if (station?.product_model && station.product_model !== product) newFlowStation.value = "";
});

async function createFromModal() {
  if (readonly.value) return;
  if (saving.value) { toast("正在保存流程，请等保存完成后再新建", "error"); return; }
  if (!(await confirmDiscard())) return;
  draftId.value = null;
  draftVersion.value = null;
  draftSavedAt.value = "";
  const base = newScriptDraft(newFlowProduct.value);
  base.name = newFlowName.value.trim() || "新产品测试流程";
  base.station_code = newFlowStation.value;
  base.schema_version = newFlowSchema.value;
  draft.value = base;
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
  copyInfo.value = null;
  newFlowOpen.value = false;
}

/** 复制流程为新草稿（未保存状态，保存后成为独立流程）。 */
async function duplicateScript(script: ScriptInfo) {
  if (readonly.value) return;
  if (!(await confirmDiscard())) return;
  if (disposed) return;
  const startKey = draftKey.value;
  const startDraftId = draftId.value;
  const startRevision = draftRevision.value;
  const startOpenSeq = openSequence;
  let full: ScriptInfo;
  try {
    full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (disposed) return;
  if (draftKey.value !== startKey || draftId.value !== startDraftId || draftRevision.value !== startRevision
    || openSequence !== startOpenSeq || jsonDirty.value) {
    toast("草稿已切换或期间有新编辑，已放弃复制覆盖当前草稿", "error");
    return;
  }
  closeFloatingMenus();
  draftId.value = null;
  draftVersion.value = null;
  draftSavedAt.value = "";
  const copy = clone(full.definition);
  copy.name = `${script.name}（副本）`;
  draft.value = copy;
  jsonDirty.value = false;
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
  savedRevision.value = -1; // 副本尚未落库，立即视为未保存更改
  toast("已复制为新草稿，保存后生效", "success");
}

// ---------- 移动流程到其他产品 / 工站（菜单 + 拖拽到产品分组） ----------
const moveOpen = ref(false);
const moveTargetScript = ref<ScriptInfo | null>(null);
const moveProduct = ref("");
const moveStation = ref("");
const moving = ref(false);
const dragScriptId = ref<number | null>(null);
const dropGroupCode = ref<string | null>(null);

const moveProductOptions = computed(() => masterOptions(data.master.products, moveProduct.value, "请选择产品"));
const moveStationOptions = computed(() => {
  const product = moveProduct.value;
  const compatible = data.master.stations.filter((item) => !product || !item.product_model || item.product_model === product);
  return masterOptions(compatible, moveStation.value, "不限工站", data.master.stations);
});
watch(moveProduct, (product) => {
  const station = data.master.stations.find((item) => item.code === moveStation.value);
  if (station?.product_model && station.product_model !== product) moveStation.value = "";
});

const moveTargetIsPublished = computed(() => {
  const target = moveTargetScript.value;
  return !!target && (hubMode.enabled ? target.published !== false && Number(target.version) > 0 : true);
});

function stationCompatibleWith(stationCode: string, productCode: string): string {
  if (!stationCode) return "";
  const known = data.master.stations.find((item) => item.code === stationCode);
  return !known?.product_model || known.product_model === productCode ? stationCode : "";
}

function openMoveScript(script: ScriptInfo, targetProduct?: string) {
  if (readonly.value) return;
  scriptMenuId.value = null;
  const product = targetProduct ?? script.product_model ?? "";
  moveTargetScript.value = script;
  moveProduct.value = product;
  moveStation.value = stationCompatibleWith(script.station_code || "", product);
  moveOpen.value = true;
}

async function confirmMoveScript() {
  const target = moveTargetScript.value;
  if (!target || moving.value) return;
  const product = moveProduct.value.trim();
  const station = moveStation.value.trim();
  if (!product) {
    toast("请选择目标产品型号", "error");
    return;
  }
  if (product === (target.product_model || "") && station === (target.station_code || "")) {
    moveOpen.value = false;
    toast("流程归属未变化");
    return;
  }
  if (draftId.value === target.id && isDirty.value) {
    const ok = await confirmDialog({
      title: "移动前放弃当前未保存的修改？",
      message: "流程移动直接作用于服务端已保存的内容。移动完成后编辑器会重新载入移动后的流程，当前编辑器里未保存的修改会丢失。\n\n如想保留这些修改，请先取消并保存，再执行移动。",
      confirmLabel: "放弃修改并移动",
      cancelLabel: "先去保存",
      danger: true,
    });
    if (!ok) return;
  }
  moving.value = true;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${target.id}/move`, {
      method: "POST",
      body: {
        product_model: product, station_code: station,
        expected_version: target.version,
        expected_draft_at: hubMode.enabled ? target.draft_saved_at ?? target.draft?.saved_at ?? "" : undefined,
      },
    });
    moveOpen.value = false;
    toast(result.message, "success");
    await loadScripts();
    if (!expandedGroups.value.has(product)) {
      expandedGroups.value = new Set([...expandedGroups.value, product]);
    }
    if (draftId.value === target.id) {
      await openScript(target.id, true, true);
    }
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    moving.value = false;
  }
}

function onScriptDragStart(event: DragEvent, script: ScriptInfo) {
  if (readonly.value) {
    event.preventDefault();
    return;
  }
  closeFloatingMenus();
  dragScriptId.value = script.id;
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("application/x-testsystem-script-id", String(script.id));
    event.dataTransfer.setData("text/plain", script.name);
  }
}

function onScriptDragEnd() {
  dragScriptId.value = null;
  dropGroupCode.value = null;
}

function onGroupDragOver(event: DragEvent, group: ScriptGroup) {
  if (readonly.value || dragScriptId.value === null) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
  dropGroupCode.value = group.code;
}

function onGroupDragLeave(event: DragEvent, group: ScriptGroup) {
  if (dropGroupCode.value !== group.code) return;
  const current = event.currentTarget as HTMLElement | null;
  if (current && event.relatedTarget && current.contains(event.relatedTarget as Node)) return;
  dropGroupCode.value = null;
}

function onGroupDrop(event: DragEvent, group: ScriptGroup) {
  if (readonly.value) return;
  event.preventDefault();
  const rawId = event.dataTransfer?.getData("application/x-testsystem-script-id");
  const scriptId = Number(rawId) || dragScriptId.value;
  dragScriptId.value = null;
  dropGroupCode.value = null;
  const script = data.scripts.find((item) => item.id === scriptId);
  if (!script) return;
  if ((script.product_model || "") === group.code) return;
  if (!group.code) {
    toast("不能把流程拖到未关联产品的分组，请用「移动到产品/工站…」选择具体产品", "error");
    return;
  }
  openMoveScript(script, group.code);
}

/** 停用/重新启用流程：停用后执行台不再索引；启用走保存通道（版本 +1）。
 *  主服务端上启用直接作用于正式版本（不升版本），和停用一样立即下发到各终端。 */
async function toggleScriptEnabled(script: ScriptInfo) {
  try {
    if (script.enabled) {
      await api(`/api/scripts/${script.id}/disable`, { method: "POST" });
      toast(`流程「${script.name}」已停用，历史报告保留快照`, "success");
    } else if (hubMode.enabled) {
      await api(`/api/scripts/${script.id}/enable`, { method: "POST" });
      toast(`流程「${script.name}」已重新启用，正在下发到各终端`, "success");
    } else {
      // 重新启用走保存通道，需要完整定义：列表里只有摘要，先取这一个的详情
      const full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
      const saved = await api<ScriptInfo>(`/api/scripts/${script.id}`, { method: "PUT", body: { definition: full.definition } });
      if (draftId.value === script.id) draftVersion.value = saved.version;
      toast(`流程「${script.name}」已重新启用（v${saved.version}）`, "success");
    }
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除流程：从流程库移除（历史运行与报告保留快照）；正被进行中的老化任务引用时后端拒绝。 */
async function deleteScript(script: ScriptInfo) {
  if (readonly.value) return;
  const productCode = script.product_model || "";
  const ok = await confirmDialog({
    title: "删除测试流程？",
    message: `所属产品：${productCode || "未关联产品"}\n流程名称：${script.name}\n`
      + "删除后将从流程库移除，执行台/老化无法再选用它（历史运行与报告保留脚本快照，不受影响）。此操作不可撤销。",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${script.id}`, { method: "DELETE" });
    toast(result.message, "success");
    const wasOpen = draftId.value === script.id;
    await loadScripts();
    if (wasOpen) {
      // 只留在被删脚本所属的产品分组内：优先切到同组下一条可见流程，组内空了则新建该产品的空草稿，绝不跨组跳转
      const visible = (item: ScriptInfo) =>
        (item.product_model || "") === productCode
        && (statusFilter.value === "all" || (statusFilter.value === "enabled") === item.enabled);
      const sibling = data.scripts.find(visible);
      const fresh = sibling ? null : newScriptDraft(productCode);
      const keepCode = sibling ? productCode : (fresh.product_model || "");
      const nextExpanded = new Set(expandedGroups.value);
      nextExpanded.add(keepCode);
      expandedGroups.value = nextExpanded;
      if (sibling) {
        await openScript(sibling.id, false, true);
      } else {
        draft.value = fresh;
        draftId.value = null;
        draftVersion.value = null;
        draftSavedAt.value = "";
        draftKey.value += 1;
        validation.value = null;
        clearHistory();
        markSaved();
      }
    }
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 元信息字段 ----------

// 全部测试项「失败后询问是否重测」全局一键勾选：勾=全部设 true，取消=全部清除；部分勾选显示半选状态
const retryAskState = computed(() => (draft.value ? retryAskStats(draft.value) : { total: 0, enabled: 0 }));
const allRetryAsk = computed(() => retryAskState.value.total > 0 && retryAskState.value.enabled === retryAskState.value.total);
const partialRetryAsk = computed(() => retryAskState.value.enabled > 0 && retryAskState.value.enabled < retryAskState.value.total);
const retryAllCheckbox = ref<HTMLInputElement | null>(null);
watchEffect(() => {
  if (retryAllCheckbox.value) retryAllCheckbox.value.indeterminate = partialRetryAsk.value;
});
function toggleAllRetryAsk(event: Event) {
  if (!draft.value || readonly.value) return;
  const input = event.target as HTMLInputElement;
  if (jsonDirty.value) {
    input.checked = allRetryAsk.value;
    toast("JSON 里还有无法解析的内容，请先修正或切回流程图编辑再全局勾选", "error");
    return;
  }
  // 半选状态下点击统一勾选全部；已全选点击则全部取消
  const enable = partialRetryAsk.value ? true : input.checked;
  draft.value = setAllRetryAsk(draft.value, enable);
  input.checked = enable;
  toast(enable
    ? `已为全部 ${retryAskState.value.total} 个测试项勾选「失败后询问是否重测」`
    : "已取消全部测试项的「失败后询问是否重测」", "success");
}

function onMetaInput(key: string, event: Event) {
  if (!draft.value) return;
  const value = (event.target as HTMLInputElement).value;
  // 不可变替换：撤销历史保存的是草稿引用，原地改字段会把历史里的旧状态一起改掉
  const next = { ...draft.value };
  if (key === "max_retests") {
    if (value === "") delete next.max_retests;
    else next.max_retests = Number(value);
  } else {
    next[key] = value;
  }
  if (key === "product_model") {
    // 换产品时清掉归属于其他产品的工站绑定，避免下拉里残留别的产品的工站
    const station = String(next.station_code || "");
    const known = data.master.stations.find((item) => item.code === station);
    if (station && known?.product_model && known.product_model !== value) next.station_code = "";
  }
  draft.value = next;
}

// ---------- 运行收尾动作（finish_actions） ----------
// 整场运行结束后执行的动作，三档：默认（不写该字段）= 流程含 Carvera 测试项时关主轴 / 退出激光模式 / 关外部输出；
// 自定义 = 逐条编辑（切过来时先带出默认三件套再改）；不执行 = 空数组。与后端 resolve_finish_actions 同一口径。
const DEFAULT_FINISH_OPERATIONS = ["spindle_off", "laser_exit", "ext_out_off"];
const finishMode = computed<"default" | "custom" | "none">(() => {
  const value = draft.value?.finish_actions;
  if (value === undefined || value === null) return "default";
  return Array.isArray(value) && value.length ? "custom" : "none";
});
/** 运行收尾默认用的通讯项：流程里第一个 Carvera 测试项的通讯项；空串 = 流程里没有 Carvera 测试项（默认档什么都不执行）。 */
const finishDefaultComm = computed(() => (draft.value ? firstCarveraComm(draft.value) : ""));
const finishReadonlyText = computed(() => ({
  default: finishDefaultComm.value ? "默认（关主轴 / 退出激光模式 / 关外部输出）" : "默认（无 Carvera 测试项，不执行）",
  custom: `自定义 ${((draft.value?.finish_actions as unknown[]) || []).length} 个动作`,
  none: "不执行",
})[finishMode.value]);

function onFinishModeChange(event: Event) {
  if (!draft.value || readonly.value) return;
  if (jsonDirty.value) {
    toast("JSON 里还有无法解析的内容，请先修正或切回流程图编辑再切换运行收尾", "error");
    return;
  }
  const value = (event.target as HTMLSelectElement).value;
  // 不可变替换：撤销历史保存的是草稿引用
  const next = { ...draft.value };
  if (value === "default") delete next.finish_actions;
  else if (value === "none") next.finish_actions = [];
  else {
    next.finish_actions = DEFAULT_FINISH_OPERATIONS.map((operation) => ({
      ...createAction("execute", "carvera"), operation, params: defaultExecuteParams(operation, "carvera"),
    }));
  }
  draft.value = next;
}

function setFinishActions(actions: Action[]) {
  if (!draft.value || readonly.value) return;
  draft.value = { ...draft.value, finish_actions: actions };
}

/** 主数据下拉选项：启用行 + 当前值兜底（已停用/不适用于当前产品/不在主数据时保留并标注）。 */
function masterOptions(
  items: MasterItem[],
  currentValue: string,
  placeholder: string,
  allItems: MasterItem[] = items,
) {
  const enabled = items.filter((item) => item.enabled);
  const options = [{ value: "", label: placeholder }];
  options.push(...enabled.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  if (currentValue && !enabled.some((item) => item.code === currentValue)) {
    const known = allItems.find((item) => item.code === currentValue);
    const reason = !known ? "不在主数据" : known.enabled ? "不适用于当前产品" : "已停用";
    options.push({ value: currentValue, label: `${currentValue} · ${known ? `${known.name}（${reason}）` : reason}` });
  }
  return options;
}

const productOptions = computed(() => masterOptions(
  data.master.products,
  draft.value?.product_model || "",
  data.master.products.some((item) => item.enabled) ? "请选择产品"
    : hubMode.enabled ? "暂无产品，请先在「产品与工站」页添加" : "暂无产品，请先在 MES 页同步或添加",
));
// 工站候选只带出当前产品可用的主数据工站（通用工站 product_model 为空 + 归属当前产品的）
const stationOptions = computed(() => {
  const product = draft.value?.product_model || "";
  const compatible = data.master.stations.filter((item) => !product || !item.product_model || item.product_model === product);
  return masterOptions(compatible, draft.value?.station_code || "", "不限工站", data.master.stations);
});

/** 校验错误点击定位：支持「节点名」与 steps[0].then[1] 路径两种后端错误文案。 */
async function locateError(error: string) {
  const named = error.match(/「([^」]+)」/);
  if (named) {
    if (mode.value !== "timeline") await pickMode("timeline");
    await nextTick();
    if (await timelineRef.value?.locate(named[1])) return;
  }
  const head = error.match(/^(?:subflows\.([\w-]+)\.)?steps/);
  if (!head) return;
  const flow = head[1] || "main";
  const path: (string | number)[] = flow === "main" ? ["steps"] : ["subflows", flow, "steps"];
  let rest = error.slice(head[0].length);
  const stepRe = /^\[(\d+)\](?:\.(then|else|steps|branches\[(\d+)\]\.steps))?/;
  let matched = false;
  let m: RegExpMatchArray | null;
  while ((m = rest.match(stepRe))) {
    path.push(Number(m[1]));
    matched = true;
    rest = rest.slice(m[0].length);
    if (!m[2]) break;
    if (m[3] !== undefined) path.push("branches", Number(m[3]), "steps");
    else path.push(m[2]);
  }
  if (!matched) return;
  if (mode.value !== "timeline") await pickMode("timeline");
  await nextTick();
  timelineRef.value?.locatePath(flow, path);
}

// ---------- 校验 / 保存 ----------

/** 编译校验草稿并展示结果；返回是否通过。可传入要校验的定义（保存时校验提交快照，而不是此刻的草稿）。 */
async function validateScript(showSuccess = true, target?: unknown): Promise<boolean> {
  try {
    const result = await api<{ valid: boolean; message?: string; errors?: string[]; warnings?: string[] }>("/api/scripts/validate", {
      method: "POST",
      body: { definition: target ?? draft.value },
    });
    validation.value = result;
    // warnings（编译提醒）不阻断保存：动作类指令后紧跟读状态、中间没有等待动作之类的隐患，列在结果区供人判断
    if (showSuccess && result.valid) {
      toast(result.warnings?.length ? `脚本编译校验通过（有 ${result.warnings.length} 条提醒，见下方）` : "脚本编译校验通过", "success");
    }
    return result.valid;
  } catch (error) {
    validation.value = { valid: false, errors: [(error as Error).message] };
    return false;
  }
}

/** 保存流程：先编译校验，再按 draftId 决定新建/更新；保存后刷新版本与列表。 */
async function saveScript() {
  if (readonly.value || saving.value) return;
  // 终端：生产脚本只读，保存一律落到调试副本（提交后由 Hub 发布）
  if (!hubMode.enabled && copyInfo.value) return saveCopy();
  if (!hubMode.enabled) {
    toast("生产脚本只读：请新建调试副本后编辑（副本可提交为 Hub 草稿，由主服务端发布）", "error");
    return;
  }
  // JSON 模式先把 300ms 防抖窗口内的合法输入立即结算：只有真正解析失败才拦截保存
  if (mode.value === "json" && jsonEditorRef.value && !jsonEditorRef.value.flushNow()) {
    toast("JSON 无法解析，请先修正 JSON 语法或结构错误再保存", "error");
    return;
  }
  if (jsonDirty.value) { toast("JSON 里还有无法解析的内容，请先修正（或切回流程图编辑）再保存", "error"); return; }
  saving.value = true;
  /** 保存被拒且用户选择「重新打开」时：等保存状态复位后重新取这份流程 */
  let reopenId: number | null = null;
  try {
    // 目标与内容在进入时就固定：校验/请求往返期间切换流程不会把 A 的内容写进 B
    const targetId = draftId.value;
    const startKey = draftKey.value;
    const startRevision = draftRevision.value;
    const startEditorVersion = jsonEditorRef.value?.getEditVersion() ?? 0;
    const expectedVersion = draftVersion.value;
    const expectedDraftAt = draftSavedAt.value;
    const submitted = JSON.stringify(draft.value);
    // 终端保存正式版本必须先编译通过；Hub 草稿允许不完整内容先落草稿，发布接口再完整校验
    if (!hubMode.enabled && !(await validateScript(false, JSON.parse(submitted)))) { toast("请先修正脚本校验错误", "error"); return; }
    const saved = await api<ScriptInfo>(targetId ? `/api/scripts/${targetId}` : "/api/scripts", {
      method: targetId ? "PUT" : "POST",
      body: {
        definition: JSON.parse(submitted),
        // 主服务端上带着打开时的草稿保存时间：别人在这期间存过同一份草稿时服务端拒绝，不悄悄盖掉对方的修改
        expected_version: targetId ? expectedVersion ?? undefined : undefined,
        expected_draft_at: hubMode.enabled && targetId ? expectedDraftAt : undefined,
      },
    });
    if (disposed) return;
    const writeback = decideSaveWriteback({
      disposed,
      startDraftId: targetId,
      currentDraftId: draftId.value,
      startKey,
      currentKey: draftKey.value,
      startRevision,
      currentRevision: draftRevision.value,
      jsonDirty: jsonDirty.value,
      editorPending: mode.value === "json" && (jsonEditorRef.value?.isDirtyPending() ?? false),
      startEditorVersion,
      currentEditorVersion: jsonEditorRef.value?.getEditVersion() ?? startEditorVersion,
      contentChanged: JSON.stringify(draft.value) !== submitted,
    });
    if (writeback === "draft-switched") {
      // 保存往返期间用户已切到别的流程：目标流程保存成功，但不打扰当前正在编辑的草稿
      toast(hubMode.enabled
        ? `「${saved.name}」的草稿已保存（保存期间切换了流程，当前编辑未受影响）`
        : `「${saved.name}」已保存为 v${saved.version}（保存期间切换了流程，当前编辑未受影响）`, "success");
      await loadScripts();
      return;
    }
    // 无论期间是否有新输入，服务端已落盘的基线时间戳/版本都要跟上，下一次保存才不会与自己的保存撞 409
    draftId.value = saved.id;
    draftVersion.value = saved.version;
    draftSavedAt.value = draftStampOf(saved);
    if (writeback === "apply-server") {
      // 保存往返期间草稿没有被继续编辑：用服务端规范化结果覆盖并清除脏标记
      replaceDraftSilently(clone(saved.definition));
      markSaved();
      toast(hubMode.enabled ? "草稿已保存：还没发布，终端看不到" : `流程已保存为 v${saved.version}`, "success");
    } else {
      // 保存期间大纲/JSON 仍有新输入（含 JSON 防抖未结算/非法输入）：不 markSaved、不覆盖编辑器当前文本
      toast(hubMode.enabled
        ? "已提交当时的草稿；保存期间的新输入尚未保存，请再次保存"
        : `已保存提交时的内容（v${saved.version}）；保存期间的新输入尚未保存，请再次保存`, "error");
    }
    await loadScripts();
  } catch (error) {
    // 主服务端上：这份草稿在你打开之后被别人保存过（服务端 409 并带回对方的草稿）
    const takenOver = hubMode.enabled && error instanceof ApiError && error.status === 409
      && typeof error.detail === "object" && error.detail !== null && "draft" in error.detail;
    if (takenOver && await confirmDraftTakenOver()) reopenId = draftId.value;
    else toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
  if (reopenId !== null) void openScript(reopenId, true, true);
}

/**
 * 保存被拒（草稿被别人保存过）：确认要不要重新打开、载入对方的草稿。
 * 留在编辑器时保留并发校验标记，禁止下次保存时静默覆盖。
 */
async function confirmDraftTakenOver(): Promise<boolean> {
  const reopen = await confirmDialog({
    title: "草稿刚被别人保存过",
    message: "这份流程的草稿在你打开之后被别人保存过，对方的修改已经在服务端上。\n\n"
      + "「重新打开」会丢掉你当前未保存的修改，载入对方保存的草稿；\n"
      + "「继续编辑」留在本页，请先导出本地修改，再重新打开对照合并。",
    confirmLabel: "重新打开",
    cancelLabel: "继续编辑",
    danger: true,
  });
  return reopen;
}

// ---------- 下载 / 导出 / 导入 ----------

/** 文件名里不能出现的字符换成下划线（Windows 的 \ / : * ? " < > |）。 */
function safeFileName(name: string) {
  return name.replace(/[\\/:*?"<>|]/g, "_").trim() || "flow";
}

/** 流程条目的「更多」操作菜单：同一时刻只开一个，点其他地方 / 切流程时关掉。 */
const scriptMenuId = ref<number | null>(null);
function toggleScriptMenu(scriptId: number) {
  scriptMenuId.value = scriptMenuId.value === scriptId ? null : scriptId;
}
function closeFloatingMenus() {
  scriptMenuId.value = null;
}

const exportingExcel = ref(false);

/** 导出当前编辑器里的 v1 流程（含未保存修改）为 Excel 表格，可线下编辑后再导入。 */
async function exportCurrentExcel() {
  if (!draft.value || exportingExcel.value) return;
  if (!isV1.value) {
    toast("只有 v1 步骤式流程支持导出 Excel；v2 控制流请使用 JSON 导出", "error");
    return;
  }
  exportingExcel.value = true;
  try {
    const blob = await apiBlob("/api/scripts/export-table", { method: "POST", body: { definition: draft.value } });
    downloadBlob(`${safeFileName(draft.value.name || "flow")}.xlsx`, blob);
    toast("已导出 Excel 表格", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    exportingExcel.value = false;
  }
}

/** 从流程库导出某个已保存流程为 Excel（仅 v1；v2 由后端返回明确提示，改用 JSON）。 */
async function exportScriptExcel(script: ScriptInfo) {
  scriptMenuId.value = null;
  if (exportingExcel.value) return;
  exportingExcel.value = true;
  try {
    const blob = await apiBlob(`/api/scripts/${script.id}/export-table`);
    downloadBlob(`${safeFileName(script.name)}-v${script.version}.xlsx`, blob);
    toast("已导出 Excel 表格", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    exportingExcel.value = false;
  }
}

/** 下载单个流程：文件内容就是流程定义 JSON（与 JSON 模式里看到的完全一致），可以用「导入流程」原样导回。 */
async function downloadScript(script: ScriptInfo) {
  try {
    const full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
    downloadText(`${safeFileName(script.name)}-v${full.version}.json`, JSON.stringify(full.definition, null, 2));
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 导出流程库里全部启用中的流程（一个文件多个流程），用于整体备份或搬到另一台机器。 */
async function exportAllScripts() {
  const count = data.scripts.filter((script) => script.enabled).length;
  if (!count) { toast("流程库里没有启用中的流程", "error"); return; }
  let scripts: ScriptInfo[];
  try {
    // 完整定义按需取：列表接口只发摘要，导出是显式的重操作，用 include=definition 一次拿全
    scripts = (await api<ScriptInfo[]>("/api/scripts?include=definition")).filter((script) => script.enabled);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  const bundle = {
    format: "testsystem-flows",
    exported_at: new Date().toISOString(),
    scripts: scripts.map((script) => script.definition),
  };
  downloadText(`testsystem-flows-${fileTimestamp()}.json`, JSON.stringify(bundle, null, 2));
  toast(`已导出 ${scripts.length} 个流程`, "success");
}

/** 导入成功：关弹窗、刷新流程库；导入的是单个流程时在编辑器里打开它。 */
function currentAsyncDraftContext() {
  return { disposed, draftId: draftId.value, draftKey: draftKey.value, draftRevision: draftRevision.value, isDirty: isDirty.value || jsonDirty.value };
}

async function onImported(script: ScriptInfo) {
  importOpen.value = false;
  const startDraftId = draftId.value;
  const startKey = draftKey.value;
  const startRevision = draftRevision.value;
  try {
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (disposed || draftId.value !== startDraftId || draftKey.value !== startKey) return;
  if (script.id !== draftId.value) {
    await openScript(script.id);
    return;
  }
  // 替换的就是编辑器里正打开的流程：确认后用新版本刷新草稿（确认前后都复核 draftId/revision 未变）
  if (!canApplyAsyncDraft(currentAsyncDraftContext(), { targetId: startDraftId, draftKey: startKey, draftRevision: startRevision, allowDirty: true })) return;
  if (!(await confirmDiscard())) return;
  if (!canApplyAsyncDraft(currentAsyncDraftContext(), { targetId: startDraftId, draftKey: startKey, draftRevision: startRevision, allowDirty: true })) {
    if (!disposed) toast("当前草稿已切换或期间有新修改，未覆盖编辑器内容", "error");
    return;
  }
  draft.value = clone(script.definition);
  draftVersion.value = script.version;
  draftSavedAt.value = draftStampOf(script);
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
}

/** 全部流程导入后刷新流程库；编辑器里正打开的流程被替换时，没有未保存修改就直接换成新版本。 */
async function onScriptsChanged() {
  const targetId = draftId.value;
  const startKey = draftKey.value;
  const startRevision = draftRevision.value;
  try {
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (disposed || draftId.value !== targetId || draftKey.value !== startKey) return;
  const current = data.scripts.find((script) => script.id === targetId);
  // Hub 批量导入写入的是草稿（不升 version），不能用 version 相等判断“没变化”
  if (!current || (!hubMode.enabled && current.version === draftVersion.value)) return;
  if (isDirty.value || jsonDirty.value) {
    toast("编辑器里打开的流程已被导入的新版本替换；当前草稿有未保存的修改，再保存会覆盖新版本", "error");
    return;
  }
  let full: ScriptInfo;
  try {
    full = await api<ScriptInfo>(`/api/scripts/${targetId}`);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  // 详情迟到时绝不能装进另一个 draftId 或已有新编辑的草稿（否则 Ctrl+S 会把 A 内容写进 B）
  if (!canApplyAsyncDraft(currentAsyncDraftContext(), { targetId, draftKey: startKey, draftRevision: startRevision })) {
    if (!disposed && draftId.value === targetId) toast("当前草稿已有新修改，未用导入的新版本覆盖编辑器内容", "error");
    return;
  }
  draft.value = clone(full.definition);
  draftVersion.value = full.version;
  draftSavedAt.value = draftStampOf(full);
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
}

// ---------- 调试副本：创建 / 保存 / 提交 / 放弃 ----------

async function loadCopyFor(flowUid: string) {
  copyLoading.value = true;
  try {
    const copies = await api<ScriptCopyInfo[]>(`/api/script-copies?flow_uid=${encodeURIComponent(flowUid)}`);
    copyInfo.value = copies[0] ?? null;
  } catch {
    copyInfo.value = null;
  } finally {
    copyLoading.value = false;
  }
}

/** 从当前已发布流程创建调试副本（每流程一份），并把编辑器绑到副本内容上。 */
async function createCopy() {
  if (!draftId.value || !draft.value || copyLoading.value) return;
  if (isDirty.value) {
    toast("编辑器里有未保存的修改：先 Ctrl+S 保存，再创建调试副本", "error");
    return;
  }
  copyLoading.value = true;
  try {
    const saved = await api<ScriptCopyInfo>("/api/script-copies", { method: "POST", body: { script_id: draftId.value } });
    copyInfo.value = saved;
    draft.value = clone(saved.definition);
    draftKey.value += 1;
    validation.value = null;
    clearHistory();
    markSaved();
    toast(`已创建调试副本（基于 v${saved.base_version}）：现在可以编辑，单步调试跑这份副本`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    copyLoading.value = false;
  }
}

/** 保存调试副本：编译校验后写副本行，不升版本、不推送、不影响生产脚本。 */
async function saveCopy() {
  if (!copyInfo.value || saving.value) return;
  saving.value = true;
  try {
    const saved = await api<ScriptCopyInfo>(`/api/script-copies/${copyInfo.value.id}`, {
      method: "PUT",
      body: { definition: JSON.parse(JSON.stringify(draft.value)) },
    });
    copyInfo.value = { ...saved, definition: undefined };
    markSaved();
    toast("调试副本已保存（不影响生产脚本与全厂下发）", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

/** 提交调试副本为 Hub 草稿（saved_by=本终端），发布由主服务端控制台完成。 */
async function submitCopy() {
  if (!copyInfo.value || saving.value) return;
  saving.value = true;
  try {
    const result = await api<{ ok: boolean; message: string }>(`/api/script-copies/${copyInfo.value.id}/submit`, { method: "POST" });
    copyInfo.value = { ...copyInfo.value, state: "submitted", submitted_at: new Date().toISOString() };
    toast(result.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

/** 放弃调试副本（已提交的会同步撤回 Hub 草稿），编辑器回到已发布版本。 */
async function discardCopy() {
  if (!copyInfo.value || saving.value) return;
  const submittedNote = copyInfo.value.state === "submitted" ? "\n已提交到 Hub 的草稿会一并撤回。" : "";
  const ok = await confirmDialog({
    title: "放弃调试副本？",
    message: `副本里未提交的修改会丢失。${submittedNote}\n生产脚本不受影响。此操作不可撤销。`,
    confirmLabel: "放弃副本",
    danger: true,
  });
  if (!ok) return;
  saving.value = true;
  try {
    if (draftId.value !== null) await openScript(draftId.value, true, true);
    toast("已放弃调试副本，编辑器回到已发布版本", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

// ---------- 单步调试 ----------

function openDebug() {
  if (!draft.value) return toast("请先从流程库打开一个流程", "error");
  if (!draftId.value) return toast("请先保存流程，再开始调试", "error");
  debugOpen.value = true;
}

/**
 * 未结束的调试运行：它一直占着工位（正式测试开始不了），而页面刷新后调试窗口里的运行 ID 就没了。
 * 页面顶部用提示条给出“继续调试 / 中止”的入口，不让它变成一张找不到的工位锁。
 */
const activeDebug = ref<TestRun | null>(null);

async function loadActiveDebug() {
  try {
    activeDebug.value = await api<TestRun | null>("/api/test-runs/debug-active");
  } catch {
    // 没有流程编排权限的人查不到调试会话，也就不需要提示
    activeDebug.value = null;
  }
}

/** 调试窗口关闭后刷新提示条：中止命令刚发出时运行还要几十毫秒才收尾，所以最多等 3 秒 */
async function refreshActiveDebug() {
  for (let round = 0; round < 15; round += 1) {
    await loadActiveDebug();
    if (!activeDebug.value) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}

/** 提示条上的“中止”：停掉调试运行、释放工位。调试运行不生成报告，中止不影响统计。 */
async function stopActiveDebug() {
  const target = activeDebug.value;
  if (!target) return;
  const ok = await confirmDialog({
    title: "中止调试运行？",
    message: `将中止 ${target.sn} 的调试运行并释放工位 ${target.station}。调试运行不生成报告，中止不影响任何统计。确定中止吗？`,
    confirmLabel: "中止调试",
    danger: true,
  });
  if (!ok) return;
  try {
    // 中止只在暂停中受理；它正在执行测试项时后端返回 409，提示等它暂停后再试
    await api<TestRun>(`/api/test-runs/${target.id}/debug`, { method: "POST", body: { command: "stop" } });
    for (let round = 0; round < 50; round += 1) {
      const current = await api<TestRun>(`/api/test-runs/${target.id}`);
      if (current.status !== "RUNNING") break;
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
    toast("调试运行已中止，工位已释放", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
  await loadActiveDebug();
}

onMounted(async () => {
  window.addEventListener("keydown", onSaveShortcut);
  window.addEventListener("beforeunload", onBeforeUnload);
  document.addEventListener("click", closeFloatingMenus);
  document.addEventListener("keydown", guardReadOnlyDocumentKey, true);
  await Promise.all([
    loadMasterData(),
    // 云端汇总服务不保存固件（没有这个接口）；主服务端控制台上没有单步调试
    hubMode.cloud ? Promise.resolve() : loadFirmware(),
    // 烧录通道配置是终端本机的设置：主服务端控制台没有 /api/flasher/profiles，不去请求（烧录步骤的通道下拉留空）
    hubMode.enabled ? Promise.resolve() : loadFlasherProfiles(),
    loadScripts().catch((error) => toast((error as Error).message, "error")),
    loadCommItems(),
    hubMode.enabled ? Promise.resolve() : loadActiveDebug(),
  ]);
  // 切页回来优先恢复上次打开的流程与分组展开状态；第一次进页面才默认打开第一条并展开其分组
  const wantedId = initialLibraryView?.selectedId;
  const targetId = wantedId && data.scripts.some((item) => item.id === wantedId) ? wantedId : data.scripts[0]?.id;
  if (!draft.value && targetId) await openScript(targetId, false, true);
  if (!draft.value) {
    draft.value = newScriptDraft();
    draftKey.value += 1;
    clearHistory();
    markSaved();
  }
  if (!initialLibraryView) expandDraftGroup();
  await nextTick();
  if (initialLibraryView && scriptListEl.value) scriptListEl.value.scrollTop = libraryScrollTop;
  suspendGroupWatch = false;
});
onBeforeUnmount(() => {
  disposed = true;
  saveLibraryView();
});
onUnmounted(() => {
  disposed = true;
  window.removeEventListener("keydown", onSaveShortcut);
  window.removeEventListener("beforeunload", onBeforeUnload);
  document.removeEventListener("click", closeFloatingMenus);
  document.removeEventListener("keydown", guardReadOnlyDocumentKey, true);
  // 控制台的发布条跟着这个实例走：实例没了就不再指向任何流程
  hubMode.flowId = null;
  hubMode.flowDirty = false;
});

// ---------- 只读（云端汇总服务只能看）----------
// 不能用 inert：它连滚轮一起禁掉，长流程就看不完了。这里只拦“会改内容”的操作，展开 / 收起 / 选中 / 搜索 / 滚轮照常。

/** 只读时也要能用的按钮和输入框：展开卡片 / 切换子任务 / 节点定位搜索 / 流程库搜索筛选 */
const READONLY_USABLE = ".workbench aside, .library-extra, .flw-h, .flw-caret, .flw-search, .flw-flow-select, .flw-head, .library-search, .library-filter, .library-tools .btn-ghost, .script-group-summary, .script-list-item, .script-more-btn, .step-caret, .step-link, .outline-toggle, .outline-toolbar .outline-link:not(.danger), .outline-help .outline-icon-btn, .outline-subflows select, .outline-search-wrap, .outline-search-menu, .outline-mode-seg button, .outline-summary-card .outline-link, .outline-detail-close, .action-copy-cross, .action-clip-copy-btn, .node-copy-cross";
/** 只读可用的区域里照样要拦的：上移 / 下移 / 复制 / 删除 / 插入 / 添加分支 / 子任务增删 */
const READONLY_MUTATING = ".flw-ops, .flw-add, .flw-lane-add, .flw-branch-add, .flw-pal, .flw-toolbar .flw-tool, .flw-empty-main button, .script-item-menu";
/** 会改内容的控件 */
const READONLY_CONTROL = "button, input, select, textarea, label, [contenteditable], [role='button'], [role='menuitem'], [role='option'], [role='combobox'], [role='textbox'], a[href]";

/** 这次操作落在会改内容的控件上吗（只读时才有意义） */
function hitsReadOnlyControl(target: EventTarget | null): boolean {
  const element = target as Element | null;
  if (!element?.closest) return false;
  if (element.closest(READONLY_MUTATING)) return true;
  if (element.closest(READONLY_USABLE)) return false;
  return Boolean(element.closest(READONLY_CONTROL));
}

function guardReadOnlyControl(event: Event) {
  if (readonly.value && hitsReadOnlyControl(event.target)) {
    event.preventDefault();
    event.stopPropagation();
  }
}

/** 拖拽、双击重命名、粘贴、内容变化：只读时一律拦下 */
function guardReadOnlyAlways(event: Event) {
  if (!readonly.value) return;
  event.preventDefault();
  event.stopPropagation();
}

/** 编辑区里的按键：只读时只放行翻看用的方向键 / 翻页 / Esc，和搜索框里的输入 */
function guardReadOnlyKey(event: KeyboardEvent) {
  if (!readonly.value) return;
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "c") return;
  const element = event.target as Element | null;
  if (element?.closest?.(".flw-search, .library-search")) return;
  if (/^(ArrowUp|ArrowDown|ArrowLeft|ArrowRight|PageUp|PageDown|Home|End|Escape)$/.test(event.key)) return;
  event.preventDefault();
  event.stopPropagation();
}

/** 只读时焦点不进编辑区（用 Tab 键绕进来也改不了）：搜索框除外 */
function guardReadOnlyFocus(event: FocusEvent) {
  if (!readonly.value) return;
  const element = event.target as HTMLElement | null;
  if (element?.closest?.(".flw-search, .library-search")) return;
  element?.blur?.();
}

/** 大纲编辑器在 document 上监听按键：选中节点后 Delete / Enter / Ctrl+D 会直接改草稿。只读时在捕获阶段先拦下。 */
function guardReadOnlyDocumentKey(event: KeyboardEvent) {
  if (!readonly.value) return;
  const target = event.target as HTMLElement | null;
  // 焦点在按钮 / 输入框上时它本来就不接管
  if (target?.closest?.("button, a, input, textarea, select, [contenteditable], [role='button'], [role='menuitem']")) return;
  const key = event.key;
  const mutating = key === "Delete" || key === "Backspace" || key === "Enter" || key === "F2"
    || ((event.ctrlKey || event.metaKey) && /^(d|z|y|v)$/i.test(key))
    || (event.altKey && (key === "ArrowUp" || key === "ArrowDown"));
  if (!mutating) return;
  event.preventDefault();
  event.stopImmediatePropagation();
}

/** Ctrl/Cmd+S 保存、Ctrl/Cmd+Z 撤销、Ctrl/Cmd+Shift+Z / Ctrl+Y 重做（编辑器内任意焦点生效）。 */
function onSaveShortcut(event: KeyboardEvent) {
  if (readonly.value || !(event.ctrlKey || event.metaKey) || modalStack.length > 0) return;
  const key = event.key.toLowerCase();
  if (key === "s") {
    event.preventDefault();
    if (draft.value) saveScript();
    return;
  }
  // JSON 模式交给 CodeMirror 自己的撤销历史；输入框里保留原生文本撤销
  if (mode.value === "json") return;
  const target = event.target as HTMLElement | null;
  if (target?.closest("input, textarea, select, [contenteditable='true']")) return;
  if (key === "z") {
    event.preventDefault();
    if (event.shiftKey) redoDraft();
    else undoDraft();
  } else if (key === "y") {
    event.preventDefault();
    redoDraft();
  }
}
</script>

<template>
  <div>
    <!-- 页头：与站内其他页面一致（标题 + 一句说明 + 右侧概况）；主服务端控制台的顶栏已经有标题，页头由发布条代替 -->
    <div v-if="!hubMode.enabled" class="page-toolbar">
      <div>
        <h2>流程编排</h2>
        <p>管理测试流程：选择或新建流程，编辑步骤、校验并保存版本。</p>
      </div>
      <span class="library-summary">{{ librarySummary }}</span>
    </div>

    <div v-if="activeDebug" class="notice warning debug-notice">
      <span>
        有一个调试运行尚未结束：<b>{{ activeDebug.sn }}</b>（工位 {{ activeDebug.station }} · {{ activeDebug.operator }}），{{ activeDebug.debug?.paused ? "正暂停着，一直占着工位，正式测试无法开始" : "正在执行测试项" }}。
      </span>
      <button class="btn btn-secondary" type="button" @click="debugOpen = true">继续调试</button>
      <button class="btn btn-ghost" type="button" @click="stopActiveDebug">中止</button>
    </div>

    <!-- 单卡片编辑台：头栏（流程库开关 / 名称 / 版本 / 操作）+ 元信息行 + 主体（流程库 + 流程图/JSON） -->
    <article class="script-editor-card">
      <template v-if="draft">
        <header class="editor-head">
          <div class="editor-head-row">
            <button v-if="!hideLibrary" class="lib-toggle" :class="{ active: !libraryCollapsed }" type="button" :title="libraryCollapsed ? '展开流程库' : '收起流程库，给编辑器让出宽度'" @click="toggleLibrary">
              流程库 <span class="count-badge">{{ data.scripts.length }}</span>
            </button>
            <input class="editor-title" :value="draft.name || ''" placeholder="流程名称" aria-label="流程名称" spellcheck="false" @input="onMetaInput('name', $event)">
            <span class="schema-chip" :class="isV1 ? 'v1' : 'v2'" :title="isV1 ? '步骤式（v1）：按顺序执行，可直接单步调试；添加条件/并行/循环等控制节点会升级为 v2' : '控制流（v2）：支持条件/并行/循环/子流程'">{{ isV1 ? "v1 步骤式" : "v2 控制流" }}</span>
            <span class="version-chip" :class="{ dirty: isDirty }" :title="isDirty ? '有未保存的修改，Ctrl+S 保存' : '与已保存版本一致'">
              {{ draftVersion ? `版本 ${draftVersion}` : hubMode.enabled ? "未发布" : "未保存" }}<em v-if="isDirty">● {{ hubMode.enabled ? "未保存的草稿" : "未保存" }}</em>
            </span>
            <div class="head-actions">
              <div v-if="!readonly" class="history-actions">
                <button class="btn btn-ghost btn-small" type="button" title="撤销（Ctrl+Z）" aria-label="撤销" :disabled="!canUndo" @click="undoDraft">↶</button>
                <button class="btn btn-ghost btn-small" type="button" title="重做（Ctrl+Shift+Z / Ctrl+Y）" aria-label="重做" :disabled="!canRedo" @click="redoDraft">↷</button>
              </div>
              <button class="editor-tool-btn" type="button" title="编译校验当前草稿，检查字段与引用错误" @click="validateScript()">编译校验</button>
              <button v-if="!hubMode.enabled" class="editor-tool-btn" type="button" title="对已保存版本单步调试（v1/v2 均支持）" @click="openDebug">单步调试</button>
              <button
                v-if="isV1 && !readonly"
                class="editor-tool-btn accent"
                type="button"
                :disabled="exportingExcel"
                title="把当前 v1 流程（含未保存修改）导出为 Excel 表格，可线下编辑后再导入"
                @click="exportCurrentExcel"
              >{{ exportingExcel ? "正在导出…" : "导出 Excel" }}</button>
              <button v-if="!readonly" class="btn btn-primary btn-small" type="button" :title="hubMode.enabled ? 'Ctrl+S：只存草稿，不升版本、不下发；发布用上方的「发布并下发」' : 'Ctrl+S'" :class="{ 'btn-attention': isDirty }" :disabled="saving" @click="saveScript">
                {{ hubMode.enabled ? "保存草稿" : "保存新版本" }}<kbd>Ctrl S</kbd>
              </button>
            </div>
          </div>
          <div class="editor-meta">
            <template v-if="!readonly">
              <div class="param-group">
                <span class="pg-title">流程归属</span>
                <div class="pg-field">
                  <span>产品</span>
                  <select class="pg-product" :value="draft.product_model || ''" aria-label="产品型号" @change="onMetaInput('product_model', $event)">
                    <option v-for="option in productOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                  </select>
                </div>
                <div class="pg-field">
                  <span>工站</span>
                  <select class="pg-station" :value="draft.station_code || ''" aria-label="绑定工站" @change="onMetaInput('station_code', $event)">
                    <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                  </select>
                </div>
              </div>
              <div class="param-group">
                <span class="pg-title">复测</span>
                <div class="pg-field">
                  <span>上限</span>
                  <input
                    class="pg-num"
                    type="number"
                    min="0"
                    max="20"
                    step="1"
                    placeholder="策略"
                    aria-label="失败复测上限"
                    :value="draft.max_retests ?? ''"
                    @input="onMetaInput('max_retests', $event)"
                  >
                </div>
                <label class="pg-check" :title="`一键设置本流程全部测试项（含条件/并行/循环与子任务内测试项，共 ${retryAskState.total} 项）失败后是否弹窗询问操作员重测`">
                  <input
                    ref="retryAllCheckbox"
                    type="checkbox"
                    :checked="allRetryAsk"
                    :disabled="retryAskState.total === 0"
                    @change="toggleAllRetryAsk"
                  >
                  <span>全部项询问</span>
                  <small v-if="retryAskState.total">{{ allRetryAsk ? retryAskState.total : partialRetryAsk ? `${retryAskState.enabled}/${retryAskState.total}` : "" }}</small>
                </label>
              </div>
              <div class="param-group">
                <span class="pg-title">运行收尾</span>
                <div class="pg-field">
                  <span>整场结束</span>
                  <select
                    class="pg-finish"
                    :value="finishMode"
                    aria-label="运行收尾动作"
                    :title="finishMode === 'custom' ? '整场运行结束后按下方列表逐条执行收尾动作' : '整场运行结束后（通过 / 失败 / 终止）先等设备把在执行的指令做完，再关主轴 / 退出激光模式 / 关外部输出；测试项自己的收尾清理漏写或没生效时兜底'"
                    @change="onFinishModeChange($event)"
                  >
                    <option value="default">{{ finishDefaultComm ? "默认：关主轴 · 退出激光模式 · 关外部输出" : "默认（无 Carvera 测试项，不执行）" }}</option>
                    <option value="custom">自定义动作</option>
                    <option value="none">不执行</option>
                  </select>
                </div>
              </div>
            </template>
            <div v-else class="param-group is-readonly">
              <span class="pg-title">流程归属</span>
              <span class="pg-static">产品：{{ draft.product_model || "未绑定" }}</span>
              <span class="pg-static">工站：{{ draft.station_code || "不限工站" }}</span>
              <span class="pg-static">运行收尾：{{ finishReadonlyText }}</span>
            </div>
            <button
              v-if="mode === 'timeline'"
              type="button"
              class="ed-switch"
              :class="{ on: !simpleMode }"
              role="switch"
              :aria-checked="!simpleMode"
              :title="simpleMode ? '当前简易模式：隐藏 ID 与未改动的高级项，点击切换专家模式' : '当前专家模式：显示全部字段，点击切换简易模式'"
              @click="setSimpleMode(!simpleMode)"
            ><i /><span>{{ simpleMode ? "简易模式" : "专家模式" }}</span></button>
            <span class="meta-sp" />
            <div class="mode-switch" role="group" aria-label="编辑模式">
              <button :class="{ active: mode === 'list' }" title="步骤列表：v1 逐条编辑测试项；v2 列出顶层节点，控制节点请到大纲或流程图编辑" @click="pickMode('list')">列表</button>
              <button :class="{ active: mode === 'outline' }" title="大纲：一行一个节点，控制流（条件/并行/循环/子任务）结构一目了然" @click="pickMode('outline')">大纲</button>
              <button :class="{ active: mode === 'timeline' }" title="流程时间线：垂直流程图，点击卡片就地编辑，分支泳道常显" @click="pickMode('timeline')">流程图</button>
              <button :class="{ active: mode === 'blocks' }" title="检索深层节点、编辑局部 JSON 和批量替换" @click="pickMode('blocks')">分块编辑</button>
              <button :class="{ active: mode === 'json' }" title="JSON：直接编辑定义，适合批量调整与粘贴" @click="pickMode('json')">JSON</button>
            </div>
          </div>
        </header>

        <!-- 调试副本条（终端）：编辑/单步调试都跑副本，生产脚本只读 -->
        <div v-if="!hubMode.enabled" class="copy-bar" :class="{ active: !!copyInfo }">
          <template v-if="copyInfo">
            <span class="copy-badge" :class="copyInfo.state === 'submitted' ? 'submitted' : 'editing'">调试副本</span>
            <span class="copy-text">
              基于 <b>v{{ copyInfo.base_version }}</b> 的本地副本 ·
              <b>{{ copyInfo.state === "submitted" ? "已提交 Hub，等待发布" : "编辑中（未提交）" }}</b>
              <small class="mono">hub_revision {{ copyInfo.base_hub_revision }}</small>
            </span>
            <span class="copy-actions">
              <button class="btn btn-small" type="button" :disabled="saving" @click="saveCopy">{{ saving ? "保存中…" : "保存副本" }}</button>
              <button
                class="btn btn-primary btn-small"
                type="button"
                :disabled="saving || copyInfo.state === 'submitted'"
                :title="copyInfo.state === 'submitted' ? '已提交，等主服务端发布；发布后可放弃副本重建' : '把副本提交为主服务端的草稿，发布后全厂生效'"
                @click="submitCopy"
              >{{ copyInfo.state === "submitted" ? "已提交（等待发布）" : "提交到 Hub" }}</button>
              <button class="btn btn-danger-ghost btn-small" type="button" :disabled="saving" @click="discardCopy">放弃副本</button>
            </span>
          </template>
          <template v-else>
            <span class="copy-badge muted">生产只读</span>
            <span class="copy-text">
              终端上不直接修改生产脚本：新建调试副本后编辑，单步调试跑副本，满意后提交为主服务端草稿
            </span>
            <span class="copy-actions">
              <button class="btn btn-secondary btn-small" type="button" :disabled="!draftId || copyLoading" @click="createCopy">
                ＋ 新建调试副本（基于 v{{ draftVersion ?? "…" }}）
              </button>
            </span>
          </template>
        </div>

        <div v-if="validation" class="validation-area">
          <div v-if="validation.valid" class="validation success">{{ validation.message }}，脚本可保存并由后端执行。</div>
          <div v-else class="validation error">
            <strong>脚本校验未通过</strong>
            <ul>
              <li v-for="(error, index) in validation.errors || []" :key="index">
                <button type="button" class="validation-locate" title="点击在流程图中定位该节点" @click="locateError(error)">{{ error }}</button>
              </li>
            </ul>
          </div>
          <div v-if="validation.warnings?.length" class="validation warn">
            <strong>编译提醒 {{ validation.warnings.length }} 条（不影响保存，点条目定位到动作所在的测试项）</strong>
            <ul>
              <li v-for="(warning, index) in validation.warnings" :key="index">
                <button type="button" class="validation-locate" title="点击在流程图中定位该测试项" @click="locateError(warning)">{{ warning }}</button>
              </li>
            </ul>
          </div>
        </div>

        <!-- 运行收尾动作（自定义档）：整场运行结束后执行的动作列表，通讯项默认跟随流程里第一个 Carvera 测试项 -->
        <div v-if="draft && finishMode === 'custom'" class="finish-panel">
          <FinishActionsEditor :actions="draft.finish_actions || []" :default-comm="finishDefaultComm" :simple="simpleMode" @change="setFinishActions" />
        </div>

        <!-- 跨脚本剪贴板（单个动作 / 整个步骤或节点）：切流程不清空 -->
        <div v-if="flowClipboard" class="action-clipboard-bar">
          <span class="action-clipboard-tag">{{ flowClipboard.kind === 'node' ? '节点剪贴板' : '动作剪贴板' }}</span>
          <span v-if="flowClipboard.kind === 'node'" class="action-clipboard-text" :title="`来自「${flowClipboard.scriptName}」的完整步骤/节点（含配置、动作与分支）`">
            已复制整个步骤/节点：<b>{{ flowClipboard.nodeName }}</b>
            <small>来自「{{ flowClipboard.scriptName }}」{{ flowClipboard.protocol ? ` · 协议 ${flowClipboard.protocol}` : '' }}</small>
          </span>
          <span v-else class="action-clipboard-text" :title="`来自「${flowClipboard.scriptName} / ${flowClipboard.nodeName}」`">
            已复制单个动作：<b>{{ flowClipboard.action ? actionTitle(flowClipboard.action) : '' }}</b>
            <small>来自「{{ flowClipboard.scriptName }} / {{ flowClipboard.nodeName }}」</small>
          </span>
          <span v-if="flowClipboard.kind === 'node'" class="action-clipboard-hint">
            切到任意脚本 → 点顶部/工具栏「粘贴步骤/节点」，或悬停步骤/节点间隙点「粘贴」（大纲也可 Ctrl+C / Ctrl+V）
          </span>
          <span v-else class="action-clipboard-hint">打开任意脚本 → 展开测试项 → 点「粘贴动作」或悬停动作间隙点「粘贴」</span>
          <button type="button" class="btn btn-ghost btn-small" @click="clearFlowClipboard">清空</button>
        </div>

        <div
          class="editor-body" :class="{ 'is-readonly': readonly }"
          @pointerdown.capture="guardReadOnlyControl" @click.capture="guardReadOnlyControl" @keydown.capture="guardReadOnlyKey"
          @focusin.capture="guardReadOnlyFocus" @input.capture="guardReadOnlyAlways" @change.capture="guardReadOnlyAlways"
          @dragstart.capture="guardReadOnlyAlways" @drop.capture="guardReadOnlyAlways" @dblclick.capture="guardReadOnlyAlways"
        >
          <!-- 流程库：按产品分组，支持搜索/状态筛选；头栏按钮可整栏收起 -->
          <aside v-if="!libraryCollapsed" class="ed-lib">
            <div class="library-tools">
              <button v-if="!readonly" class="btn btn-primary btn-small library-create" type="button" @click="openNewFlow()">＋ 新建</button>
              <button v-if="!readonly" class="btn btn-secondary btn-small" type="button" title="导入流程文件（.json）或 Excel 表格（.xlsx）" @click="importOpen = true">导入</button>
              <button class="btn btn-ghost btn-small" type="button" title="把流程库里全部启用中的流程导出成一个 JSON 文件" @click="exportAllScripts">导出全部</button>
              <button class="btn btn-ghost btn-small library-collapse" type="button" title="收起全部产品分组" aria-label="收起全部产品分组" @click="collapseAllGroups">
                <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M4.5 7.5L8 4l3.5 3.5" />
                  <path d="M3 10.5h10" />
                  <path d="M5 13h6" />
                </svg>
              </button>
            </div>
            <div class="library-search">
              <input v-model="librarySearch" class="input" placeholder="产品、工站、名称、UID 或版本…" spellcheck="false" aria-label="搜索流程">
              <div class="library-extra">
                <select v-model="stationFilter" aria-label="按工站筛选">
                  <option value="*">全部工站</option>
                  <option v-for="code in availableStations" :key="code" :value="code">{{ code || "不限工站" }}</option>
                </select>
                <select v-model="libraryOrder" aria-label="流程排序">
                  <option value="recent">最近修改</option><option value="name">名称排序</option><option value="size">步骤最多</option>
                </select>
                <label v-if="hubMode.enabled"><input type="checkbox" v-model="pendingOnly" /> 待处理</label>
                <span>{{ matchesCount }} 条</span>
                <button type="button" @click="resetFilters">重置筛选</button>
              </div>
              <div class="library-filter" role="group" aria-label="流程状态筛选">
                <button
                  v-for="option in [['all', '全部'], ['enabled', '启用'], ['disabled', '停用']] as const"
                  :key="option[0]"
                  :class="{ active: statusFilter === option[0] }"
                  @click="statusFilter = option[0]"
                >{{ option[1] }}</button>
              </div>
            </div>
            <div ref="scriptListEl" class="script-list" @scroll.passive="onLibraryScroll">
              <div v-for="group in filteredGroups" :key="group.code" class="script-group">
                <div
                  class="script-group-head"
                  :class="{ 'drop-target': dropGroupCode === group.code && dragScriptId !== null }"
                  @dragover="onGroupDragOver($event, group)"
                  @dragleave="onGroupDragLeave($event, group)"
                  @drop="onGroupDrop($event, group)"
                >
                  <button type="button" class="script-group-summary" @click="toggleGroup(group)">
                    <span class="script-group-chevron" :class="{ open: isExpanded(group) }">▸</span>
                    <span class="script-group-glyph">▤</span>
                    <span class="script-group-code">{{ group.code || "未关联产品" }}</span>
                    <small v-if="group.name">{{ group.name }}</small>
                    <span class="count-badge group-count">{{ group.scripts.length }}</span>
                  </button>
                  <button v-if="!readonly" class="script-group-add" type="button" title="为该产品新建流程" aria-label="为该产品新建流程" @click.stop="openNewFlow(group.code)">＋</button>
                </div>
                <div v-show="isExpanded(group)" class="script-group-items">
                  <div
                    v-for="script in group.scripts"
                    :key="script.id"
                    class="script-list-item"
                    :class="{ active: script.id === draftId, disabled: !script.enabled, 'menu-open': scriptMenuId === script.id, 'is-dragging': dragScriptId === script.id }"
                    :draggable="!readonly"
                    :title="`${group.code || '未关联产品'} · ${script.name}${script.enabled ? '' : '（已停用）'}${readonly ? '' : '（可拖拽到目标产品分组移动）'}`"
                    @click="openScript(script.id)"
                    @dragstart="onScriptDragStart($event, script)"
                    @dragend="onScriptDragEnd"
                  >
                    <div class="script-item-main">
                      <strong>{{ script.name }}</strong>
                      <span>
                        {{ script.station_code || "不限工站" }} · {{ script.step_count ?? "…" }} 项 ·
                        <template v-if="hubMode.enabled && script.published === false">未发布</template>
                        <template v-else>版本 {{ script.version }}</template>
                        <template v-if="hubMode.enabled && script.has_draft"> · 有草稿</template>
                        <template v-if="hubMode.enabled && script.draft_outdated"> · 正式版本已更新</template>
                        <template v-if="hubMode.enabled && script.distribution?.total"> · 已下发 {{ script.distribution.synced }}/{{ script.distribution.total }}</template>
                        <template v-if="!script.enabled && !(hubMode.enabled && script.published === false)"> · 已停用</template>
                      </span>
                    </div>
                    <button
                      class="script-more-btn"
                      type="button"
                      title="更多操作"
                      aria-label="更多操作"
                      @click.stop="toggleScriptMenu(script.id)"
                    >⋯</button>
                    <div v-if="scriptMenuId === script.id" class="script-item-menu" @click.stop>
                      <button type="button" @click="scriptMenuId = null; downloadScript(script)">下载 JSON</button>
                      <button type="button" @click="exportScriptExcel(script)">导出 Excel</button>
                      <button v-if="!readonly" type="button" @click="scriptMenuId = null; duplicateScript(script)">复制为新流程</button>
                      <button v-if="!readonly" type="button" title="把这条流程移动到别的产品或工站下" @click="openMoveScript(script)">移动到产品/工站…</button>
                      <template v-if="!readonly">
                        <span class="menu-divider" />
                        <button type="button" @click="scriptMenuId = null; toggleScriptEnabled(script)">{{ script.enabled ? "停用" : "启用" }}</button>
                        <button type="button" class="danger" @click="scriptMenuId = null; deleteScript(script)">删除</button>
                      </template>
                    </div>
                  </div>
                  <div v-if="!group.scripts.length" class="script-group-empty">该产品暂无流程</div>
                </div>
              </div>
              <div v-if="!filteredGroups.length" class="empty-row">没有匹配的流程，可重置筛选或新建</div>
            </div>
          </aside>

          <!-- 列表 / 大纲 / 流程图 / JSON 四种编辑模式：共享同一份草稿 -->
          <div class="ed-flow">
            <StepListEditor v-if="mode === 'list'" :draft="draft" :flow-key="draftKey" @change="(next) => (draft = next)" @open-outline="pickMode('outline')" />
            <OutlineEditor v-else-if="mode === 'outline'" :draft="draft" :flow-key="draftKey" @change="(next) => (draft = next)" />
            <FlowTimelineEditor v-else-if="mode === 'timeline'" ref="timelineRef" :draft="draft" :flow-key="draftKey" :simple="simpleMode" @change="(next) => (draft = next)" />
            <FlowWorkbench v-else-if="mode === 'blocks'" :key="draftKey" :draft="draft" :readonly="readonly" @change="(next) => (draft = next)" @dirty="(value) => (jsonDirty = value)" />
            <JsonFlowEditor v-else ref="jsonEditorRef" :key="draftKey" :readonly="readonly" :draft="draft" @change="(next) => (draft = next)" @dirty="(value) => (jsonDirty = value)" />
          </div>
        </div>
      </template>
      <div v-else class="empty-row" style="padding: 60px 0">正在加载流程…</div>
    </article>

    <AppModal :open="newFlowOpen" title="新建测试流程" width="440px" @close="newFlowOpen = false">
      <div class="new-flow-form">
        <label class="settings-field">
          <span>流程名称</span>
          <input v-model="newFlowName" class="input" placeholder="例如：A1S 整机功能测试" spellcheck="false" @keydown.enter="createFromModal">
        </label>
        <label class="settings-field">
          <span>产品型号</span>
          <select v-model="newFlowProduct" aria-label="产品型号">
            <option v-for="option in newFlowProductOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label class="settings-field">
          <span>绑定工站</span>
          <select v-model="newFlowStation" aria-label="绑定工站">
            <option v-for="option in newFlowStationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <div class="settings-field">
          <span>流程格式</span>
          <div class="mode-switch new-flow-schema" role="group" aria-label="流程格式">
            <button type="button" :class="{ active: newFlowSchema === 1 }" @click="newFlowSchema = 1">v1 步骤式</button>
            <button type="button" :class="{ active: newFlowSchema === 2 }" @click="newFlowSchema = 2">v2 控制流</button>
          </div>
          <small class="new-flow-hint">{{ newFlowSchema === 1 ? "按顺序执行测试项，可导出 Excel 线下编辑后再导入" : "支持条件 / 并行 / 循环 / 子任务，流程时间线编辑" }}</small>
        </div>
      </div>
      <template #footer>
        <button class="btn btn-secondary" type="button" @click="newFlowOpen = false">取消</button>
        <button class="btn btn-primary" type="button" @click="createFromModal">创建草稿</button>
      </template>
    </AppModal>

    <AppModal :open="moveOpen" title="移动流程到产品 / 工站" width="460px" @close="moveOpen = false">
      <div v-if="moveTargetScript" class="new-flow-form">
        <p class="move-current-info">
          正在移动：<b>{{ moveTargetScript.name }}</b><br>
          <span>当前归属：{{ moveTargetScript.product_model || "未绑定" }} / {{ moveTargetScript.station_code || "不限工站" }}</span>
        </p>
        <label class="settings-field">
          <span>目标产品型号</span>
          <select v-model="moveProduct" aria-label="移动目标产品型号">
            <option v-for="option in moveProductOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label class="settings-field">
          <span>目标工站</span>
          <select v-model="moveStation" aria-label="移动目标工站">
            <option v-for="option in moveStationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <small class="new-flow-hint">
          <template v-if="hubMode.enabled">
            <template v-if="moveTargetIsPublished">已发布流程移动后立即生成新版本并下发到各终端，保留原启用/停用状态；若有草稿，草稿归属同步更新且不会丢失草稿里的其他修改。</template>
            <template v-else>这份流程还未发布：移动只更新草稿归属（立即归入目标产品分组），发布后下发到终端。</template>
          </template>
          <template v-else>移动只修改流程归属的产品与工站，不改动测试步骤内容；版本号 +1，保留原启用/停用状态。目标产品或专属工站必须启用且归属一致。</template>
        </small>
      </div>
      <template #footer>
        <button class="btn btn-secondary" type="button" :disabled="moving" @click="moveOpen = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="moving" @click="confirmMoveScript">{{ moving ? "正在移动…" : "确认移动" }}</button>
      </template>
    </AppModal>

    <DebugModal v-if="!hubMode.enabled" :open="debugOpen" :draft-id="draftId" :draft="draft" :copy-id="copyInfo?.id ?? 0" @close="debugOpen = false; refreshActiveDebug()" />
    <ScriptImportModal :open="importOpen" @close="importOpen = false" @imported="onImported" @changed="onScriptsChanged" />
  </div>
</template>

<style scoped>
.library-extra { display:flex; flex-wrap:wrap; align-items:center; gap:6px; font-size:12px; color:var(--text-2); }
.library-extra select { flex:1 1 42%; min-width:0; padding:5px; border-radius:6px; background:var(--surface); color:inherit; border:1px solid var(--border); }
.library-extra button { margin-left:auto; padding:2px; background:none; border:0; cursor:pointer; color:var(--primary,#2563eb); }
.library-extra label { display:flex; align-items:center; gap:4px; }

/* 页头右侧概况 */
.library-summary { color: var(--text-3); font-size: 12px; max-width: 100%; overflow-wrap: anywhere; }

/* 单卡片编辑台：头栏 + 元信息行 + 主体（流程库 + 流程图/JSON） */
.script-editor-card { display: flex; flex-direction: column; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden; }

/* 流程库（主体左栏）：独立小面板，内部滚动 */
.ed-lib { display: flex; flex-direction: column; flex: 0 0 232px; min-height: 0; padding: 10px 8px 8px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); overflow: hidden; }

/* 工具行：新建（主按钮）+ 导入 / 导出全部 */
.library-tools { display: flex; align-items: center; gap: 6px; padding: 0 2px 9px; }
.library-tools .btn { min-width: 0; }
.library-tools .library-create { flex: 1 1 auto; }
.library-tools .btn-ghost { padding: 0 6px; font-size: 11px; color: var(--text-3); }
.library-tools .library-collapse { flex: none; display: grid; place-items: center; width: 22px; padding: 0; line-height: 1; }
.library-tools .btn-ghost:hover { color: var(--text); }

/* 搜索框 + 状态筛选 */
.library-search { padding: 0 2px 9px; border-bottom: 1px solid var(--border); }
.library-search .input { height: 30px; padding: 4px 9px; font-size: 12px; }
.library-filter { display: flex; gap: 2px; margin-top: 7px; padding: 2px; background: var(--surface-3); border-radius: 7px; }
.library-filter button { flex: 1; padding: 3px 0; border-radius: 5px; color: var(--text-3); font-size: 11px; transition: background .12s, color .12s; }
.library-filter button.active { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: 0 1px 2px rgba(0, 0, 0, .18); }

/* 列表：产品组（浅色底块粘性组头）→ 树形干支线 → 紧凑流程条目，两级层级一眼可辨 */
.script-list { flex: 1; min-height: 0; overflow-y: auto; padding: 2px 4px 10px; }
.script-group { margin-bottom: 1px; }
/* 粘性组头：底色块与下方无底色条目形成层级对比；滚动子项时父产品保持可见 */
.script-group-head { position: sticky; top: 0; z-index: 6; display: flex; align-items: center; gap: 2px; margin: 0 -2px 2px; padding: 1px 3px 1px 1px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; }
.script-group-summary { display: flex; align-items: center; gap: 4px; flex: 1; min-width: 0; padding: 3px 4px; border-radius: 5px; text-align: left; font-size: 11px; }
.script-group-summary:hover { background: var(--surface-3); }
.script-group-glyph { flex: none; color: var(--primary-strong); font-size: 10px; }
.script-group-chevron { flex: none; width: 9px; color: var(--text-2); font-size: 10px; text-align: center; transition: transform .12s; }
.script-group-chevron.open { transform: rotate(90deg); }
.script-group-code { flex: none; font-weight: 700; font-family: var(--mono); font-size: 11px; color: var(--text); letter-spacing: .01em; }
.script-group-summary small { flex: 0 1 auto; min-width: 0; color: var(--text-3); font-size: 10px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.script-group-summary .group-count { margin-left: auto; min-width: 16px; height: 15px; padding: 0 4px; font-size: 9.5px; line-height: 1; }
.script-group-add { flex: none; display: grid; place-items: center; width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 12px; visibility: hidden; }
.script-group-head:hover .script-group-add, .script-group-add:focus-visible { visibility: visible; }
.script-group-add:hover { background: var(--primary-soft); color: var(--primary-strong); }
.script-group-head.drop-target { background: var(--primary-soft); border-color: var(--primary); box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 30%, transparent); }
.script-list-item[draggable="true"] { cursor: grab; }
.script-list-item.is-dragging { opacity: .45; }

/* 树形干支线：左侧竖干 + 每条流程的横向短枝，缩进明确挂在所属产品下 */
.script-group-items { margin: 0 0 5px 11px; padding-left: 7px; border-left: 1px solid var(--border-strong); }
.script-list-item { position: relative; display: flex; align-items: center; gap: 3px; width: 100%; margin-bottom: 1px; padding: 4px 5px 4px 7px; border: none; border-radius: 5px; background: transparent; cursor: pointer; transition: background .12s; }
.script-list-item::before { content: ""; position: absolute; left: -8px; top: 11px; width: 8px; height: 1px; background: var(--border-strong); pointer-events: none; }
.script-list-item:hover { background: var(--surface-2); }
.script-list-item.active { background: var(--primary-soft); box-shadow: inset 2px 0 0 var(--primary); }
.script-list-item.active strong { color: var(--primary-strong); font-weight: 600; }
.script-list-item.disabled .script-item-main { opacity: .58; }
.script-item-main { flex: 1; min-width: 0; }
.script-item-main strong { display: block; overflow: hidden; font-size: 11.5px; font-weight: 500; line-height: 1.35; text-overflow: ellipsis; white-space: nowrap; }
.script-item-main span { display: block; margin-top: 1px; overflow: hidden; color: var(--text-3); font-size: 10px; line-height: 1.3; text-overflow: ellipsis; white-space: nowrap; }
.script-more-btn { flex: none; display: grid; place-items: center; width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 13px; line-height: 1; opacity: 0; transition: opacity .12s, background .12s; }
.script-list-item:hover .script-more-btn, .script-list-item.active .script-more-btn, .script-list-item.menu-open .script-more-btn, .script-more-btn:focus-visible { opacity: 1; }
.script-more-btn:hover, .script-list-item.menu-open .script-more-btn { background: var(--surface-3); color: var(--text); }
.script-item-menu { position: absolute; top: 26px; right: 4px; z-index: 40; display: grid; min-width: 128px; padding: 4px; border: 1px solid var(--border-strong); border-radius: 8px; background: var(--surface); box-shadow: var(--shadow); }
.script-item-menu button { width: 100%; padding: 5px 9px; border: none; border-radius: 5px; background: transparent; color: var(--text-2); font-size: 11.5px; text-align: left; white-space: nowrap; }
.script-item-menu button:hover { background: var(--surface-2); color: var(--text); }
.script-item-menu button.danger:hover { background: var(--fail-soft); color: var(--fail); }
.menu-divider { display: block; height: 1px; margin: 3px; background: var(--border); }
.script-group-empty { padding: 2px 8px 5px; color: var(--text-3); font-size: 10.5px; }

/* 编辑器头栏：流程库开关 + 标题 + 状态芯片 + 操作；第二行元信息（产品/工站/复测/简易专家/模式） */
.editor-head { border-bottom: 1px solid var(--border); background: var(--surface); }
.editor-head-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 10px 14px; }
.lib-toggle { display: inline-flex; align-items: center; gap: 6px; flex: none; padding: 5px 10px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface-2); color: var(--text-2); font-size: 12px; font-weight: 600; transition: background .12s, border-color .12s, color .12s; }
.lib-toggle:hover { border-color: var(--primary-border); color: var(--text); }
.lib-toggle.active { background: var(--primary-soft); border-color: var(--primary-border); color: var(--primary-strong); }
.editor-title { flex: 1 1 200px; min-width: 120px; padding: 4px 7px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text); font-size: 14px; font-weight: 600; }
.editor-title:hover { border-color: var(--border); background: var(--surface-2); }
.editor-title:focus { border-color: var(--primary); background: var(--input-bg); outline: none; }
.schema-chip { flex: none; padding: 2px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 700; white-space: nowrap; }
.schema-chip.v2 { color: var(--pass); background: var(--pass-soft); }
.schema-chip.v1 { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
.version-chip { flex: none; padding: 2px 7px; border: 1px dashed var(--border-strong); border-radius: 999px; color: var(--text-3); font-family: var(--mono); font-size: 10.5px; white-space: nowrap; }
.version-chip em { margin-left: 4px; color: var(--warning); font-size: 10px; font-style: normal; }
.version-chip.dirty { border-color: var(--warning); color: var(--text-2); }
.head-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 4px; margin-left: auto; }
.history-actions { display: flex; gap: 1px; }
.history-actions .btn { padding: 4px 8px; font-size: 13px; line-height: 1; }
.history-actions .btn:disabled { opacity: .3; pointer-events: none; }
.head-actions .btn kbd { margin-left: 6px; opacity: .75; font-size: 9.5px; }
.btn-attention { box-shadow: 0 0 0 3px color-mix(in srgb, var(--warning) 30%, transparent); }

/* 视图条：流程设置（浮层）+ 简易专家开关 + 模式切换；元信息字段收进浮层，头栏不再拥挤 */
/* 调试副本条（终端）：编辑/单步调试跑副本，生产脚本只读 */
.copy-bar {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
  padding: 8px 14px; border-bottom: 1px solid var(--border); background: var(--surface-2);
}
.copy-bar.active { background: color-mix(in srgb, var(--warning) 8%, var(--surface-2)); }
.copy-badge {
  flex: none; display: inline-flex; align-items: center; height: 22px; padding: 0 10px;
  border-radius: 6px; font-size: 11px; font-weight: 700;
}
.copy-badge.editing { background: rgba(245, 185, 75, .14); color: var(--primary-strong); }
.copy-badge.submitted { background: rgba(63, 210, 127, .14); color: #6ee7b7; }
.copy-badge.muted { background: var(--surface-3); color: var(--text-3); }
.copy-text { flex: 1 1 260px; min-width: 0; color: var(--text-2); font-size: 12px; line-height: 1.5; }
.copy-text small { color: var(--text-4); margin-left: 6px; }
.copy-actions { display: flex; align-items: center; gap: 6px; flex: none; }
.editor-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 7px 10px; padding: 6px 14px; border-top: 1px solid var(--border); background: var(--surface-2); }
.editor-tool-btn.framed { display: inline-flex; align-items: center; gap: 7px; padding: 4px 9px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface); }
.editor-tool-btn.framed:hover:not(:disabled) { border-color: var(--primary-border); background: var(--surface-3); }
/* 方案 B：流程归属 / 复测 两个分组参数盒，全部平铺不藏弹层；控件统一 11.5px / 25px */
.param-group { display: inline-flex; align-items: center; gap: 2px; padding: 2px 4px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
.param-group.is-readonly { gap: 12px; padding: 3px 10px; }
.pg-title { padding: 0 6px 0 4px; color: var(--text-4); font-size: 10.5px; letter-spacing: .02em; white-space: nowrap; }
.pg-field { display: inline-flex; align-items: center; gap: 5px; height: 25px; padding: 0 5px; color: var(--text-3); font-size: 11.5px; white-space: nowrap; }
.pg-field + .pg-field { margin-left: 2px; padding-left: 9px; border-left: 1px solid var(--border); }
.pg-field select, .pg-field input { height: 23px; padding: 0; border: none; border-radius: 4px; background: transparent; box-shadow: none; color: var(--text); font-size: 11.5px; outline: none; }
.pg-field select:hover, .pg-field input:hover { background: var(--surface-2); }
.pg-field select:focus, .pg-field input:focus { background: var(--surface-2); }
.pg-field select.pg-product { max-width: 215px; }
.pg-field select.pg-station { max-width: 235px; }
.pg-field select.pg-finish { max-width: 268px; }
.pg-field input.pg-num { width: 42px; text-align: center; }
.pg-field select option { background: var(--surface-2); color: var(--text); }
.pg-static { color: var(--text-2); font-size: 11.5px; white-space: nowrap; }
.pg-check { display: inline-flex; align-items: center; gap: 5px; height: 25px; margin-left: 2px; padding: 0 7px 0 9px; border-left: 1px solid var(--border); color: var(--text-2); font-size: 11.5px; white-space: nowrap; cursor: pointer; }
.pg-check input { width: 13px; height: 13px; margin: 0; accent-color: var(--primary); }
.pg-check small { color: var(--text-3); font-size: 10px; font-variant-numeric: tabular-nums; }
.meta-sp { flex: 1; }
.ed-switch { display: inline-flex; align-items: center; gap: 6px; padding: 3px 8px 3px 4px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface); color: var(--text-3); font-size: 11px; font-weight: 600; }
.ed-switch i { position: relative; width: 26px; height: 14px; border-radius: 999px; background: var(--surface-3); border: 1px solid var(--border-strong); transition: background .15s, border-color .15s; }
.ed-switch i::after { content: ""; position: absolute; left: 1px; top: 1px; width: 10px; height: 10px; border-radius: 50%; background: var(--text-3); transition: transform .15s, background .15s; }
.ed-switch.on { color: var(--primary-strong); border-color: var(--primary-border); }
.ed-switch.on i { background: var(--primary-soft); border-color: var(--primary-border); }
.ed-switch.on i::after { transform: translateX(12px); background: var(--primary); }
.mode-switch { display: flex; padding: 2px; background: var(--surface-3); border-radius: 8px; }
.mode-switch button { padding: 3px 10px; border-radius: 6px; color: var(--text-3); font-size: 12px; transition: background .12s, color .12s; }
.mode-switch button:disabled { opacity: .3; }
.mode-switch button.active { background: var(--surface); color: var(--text); font-weight: 700; box-shadow: 0 1px 2px rgba(0, 0, 0, .16); }
.editor-tool-btn { padding: 4px 7px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-2); font-size: 11.5px; }
.editor-tool-btn:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }
.editor-tool-btn:disabled { opacity: .45; cursor: wait; }
.editor-tool-btn.accent { color: var(--primary-strong); }
.editor-tool-btn.accent:hover:not(:disabled) { background: var(--primary-soft); }

/* 未结束的调试运行提示条：占着工位时给出继续调试 / 中止的入口 */
.debug-notice { margin-bottom: 16px; align-items: center; flex-wrap: wrap; }
.debug-notice span { flex: 1; min-width: 260px; }

/* 编译校验结果条：错误可点击，在流程图中定位对应节点 */
.validation-area { padding: 10px 16px 0; }
.finish-panel { padding: 0 16px 12px; border-top: 1px solid transparent; }
.validation { padding: 11px 14px; border-radius: var(--radius); font-size: 12.5px; }
.validation.success { background: var(--pass-soft); border: 1px solid color-mix(in srgb, var(--pass) 40%, transparent); color: var(--pass); }
.validation.error { background: var(--fail-soft); border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent); color: var(--fail); }
.validation.error ul { margin: 6px 0 0; padding-left: 18px; }
.validation + .validation { margin-top: 8px; }
/* 编译提醒：黄色警示条（不是错误，不阻断保存） */
.validation.warn { background: var(--warning-soft); border: 1px solid color-mix(in srgb, var(--warning) 45%, transparent); color: var(--text); }
.validation.warn ul { margin: 6px 0 0; padding-left: 18px; }
.validation.warn .validation-locate { max-width: 100%; line-height: 1.55; white-space: normal; }
.validation-locate { padding: 0; border: none; background: transparent; color: inherit; font-size: inherit; text-align: left; cursor: pointer; }
.validation-locate:hover { text-decoration: underline; }

/* 跨脚本动作剪贴板提示条 */
.action-clipboard-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; margin: 10px 14px 0; padding: 7px 12px; border: 1px solid color-mix(in srgb, var(--primary) 35%, var(--border)); border-radius: 8px; background: var(--primary-soft); font-size: 11.5px; color: var(--text-2); }
.action-clipboard-tag { flex: none; padding: 1px 7px; border-radius: 999px; background: var(--surface); color: var(--primary-strong); font-size: 10.5px; font-weight: 700; }
.action-clipboard-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.action-clipboard-text b { color: var(--text); font-weight: 600; }
.action-clipboard-text small { margin-left: 6px; color: var(--text-3); font-size: 10.5px; }
.action-clipboard-hint { flex: 1 1 200px; color: var(--text-3); font-size: 11px; }

/* 新建 / 移动流程弹窗 */
.new-flow-form { display: grid; gap: 12px; }
.move-current-info { margin: 0; padding: 9px 11px; border-radius: 7px; background: var(--surface-2); color: var(--text-2); font-size: 12px; line-height: 1.6; }
.move-current-info span { color: var(--text-3); font-size: 11px; }
.settings-field { display: grid; gap: 4px; color: var(--text-3); font-size: 10.5px; }
.settings-field select, .settings-field input { width: 100%; height: 32px; padding: 3px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 12.5px; }
.settings-field select:focus, .settings-field input:focus { border-color: var(--primary); background: var(--input-bg); outline: none; }
.new-flow-schema { width: max-content; }
.new-flow-hint { color: var(--text-4); font-size: 10.5px; line-height: 1.5; }

/* 编辑器主体：左流程库 + 右流程图/JSON，内部滚动（随窗口高度伸缩） */
.editor-body { display: flex; align-items: stretch; gap: 12px; height: calc(100vh - 250px); min-height: 420px; padding: 12px 14px 14px; border-top: 1px solid var(--border); overflow: hidden; background: var(--surface); }
.ed-flow { display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; }
.ed-flow > * { flex: 1; min-height: 0; }
/* 只读（云端）：会改内容的控件压暗（它们点不动），添加 / 插入 / 移动 / 删除这类入口直接收起来 */
.editor-body.is-readonly :deep(button),
.editor-body.is-readonly :deep(input),
.editor-body.is-readonly :deep(select),
.editor-body.is-readonly :deep(textarea) { opacity: .5; }
.editor-body.is-readonly :deep(.flw-h),
.editor-body.is-readonly :deep(.flw-caret),
.editor-body.is-readonly :deep(.flw-search),
.editor-body.is-readonly :deep(.flw-flow-select),
.editor-body.is-readonly :deep(.library-search),
.editor-body.is-readonly :deep(.library-search *),
.editor-body.is-readonly :deep(.library-filter button),
.editor-body.is-readonly :deep(.library-tools .btn-ghost),
.editor-body.is-readonly :deep(.script-group-summary),
.editor-body.is-readonly :deep(.script-list-item),
.editor-body.is-readonly :deep(.script-more-btn) { opacity: 1; }
.editor-body.is-readonly :deep(.flw-ops),
.editor-body.is-readonly :deep(.flw-add),
.editor-body.is-readonly :deep(.flw-lane-add),
.editor-body.is-readonly :deep(.flw-branch-add),
.editor-body.is-readonly :deep(.flw-toolbar .flw-tool),
.editor-body.is-readonly :deep(.flw-empty-main button),
.editor-body.is-readonly :deep(.script-group-add) { display: none; }

/* 窄屏：流程库堆到编辑器上方 */
@media (max-width: 1100px) {
  .editor-body { flex-wrap: wrap; height: auto; overflow: visible; }
  .ed-lib { flex: 1 1 100%; max-height: 260px; }
  .ed-flow { flex: 1 1 100%; height: 520px; }
}
@media (max-width: 760px) {
  .editor-head-row { padding: 10px 12px; }
  .editor-meta { padding: 6px 12px; }
  .validation-area { padding: 8px 12px 0; }
  .finish-panel { padding: 0 12px 10px; }
  .editor-body { padding: 10px 10px 12px; }
}
</style>
