<script setup lang="ts">
/** 流程编排页：测试流程的创建与编辑（大纲树/JSON 双模式）、编译校验与版本发布。 */
import { computed, onMounted, onUnmounted, provide, ref, watch, watchEffect } from "vue";
import { onBeforeRouteLeave } from "vue-router";
import { ApiError, api, apiBlob } from "../lib/api";
import { clone, downloadBlob, downloadText, fileTimestamp } from "../lib/format";
import type { MasterItem, ScriptInfo, TestRun } from "../lib/types";
import { createNode, retryAskStats, setAllRetryAsk } from "../flow/model";
import StepListEditor from "../flow/StepListEditor.vue";
import OutlineEditor from "../flow/OutlineEditor.vue";
import JsonFlowEditor from "../flow/JsonFlowEditor.vue";
import DebugModal from "../components/DebugModal.vue";
import ScriptImportModal from "../components/ScriptImportModal.vue";
import { loadCommItems } from "../stores/commItems";
import { confirmDialog } from "../stores/confirm";
import { modalStack } from "../stores/modals";
import { data, loadFlasherProfiles, loadFirmware, loadMasterData, loadScripts } from "../stores/data";
import { hubMode } from "../stores/hubMode";
import { toast } from "../stores/toast";

/**
 * 流程编排页：左侧流程库（按产品分组，可搜索/筛选，编辑时可整栏折叠），
 * 右侧草稿编辑器（大纲树 / JSON 两种编辑模式共享同一份草稿，保存时后端编译固化版本）。
 */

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
const mode = ref<"list" | "outline" | "json">("list");
const validation = ref<{ valid: boolean; message?: string; errors?: string[] } | null>(null);
const librarySearch = ref("");
const statusFilter = ref<"all" | "enabled" | "disabled">("all");
const debugOpen = ref(false);
const saving = ref(false);
const importOpen = ref(false);
/** 流程设置浮层：把产品 / 工站 / 失败复测 / 全部项询问复测收进头栏的「流程设置」按钮，页面更清爽。 */
const settingsOpen = ref(false);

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

// 默认编辑方式跟随流程格式：步骤式用步骤列表，控制流用大纲树。
// 列表模式对 v2 也开放（顶层节点可编辑，控制节点引导去大纲），所以只决定“默认”打开哪个，
// 用户手动选过模式（列表/大纲/JSON）之后，切到另一条流程时不再强行拉回默认。
// 不能只 watch(isV1)：刷新后先加载 v2 流程时 isV1 一直是 false，watch 不触发，mode 会停在初始的列表。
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
/** 用户主动选过模式（大纲/JSON/列表）：切到另一条流程时不再强行拉回默认。 */
async function pickMode(next: "list" | "outline" | "json") {
  // 从 JSON 切走时还有没解析回草稿的输入：先确认，避免静默丢掉
  if (mode.value === "json" && next !== "json" && jsonDirty.value) {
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

// ---------- 流程库折叠 ----------
// 编辑（大纲/JSON）时把流程库整栏收起，给编辑器让出宽度；状态记忆在 localStorage。
const libraryCollapsed = ref(storedFlag("pilot.scriptLibraryCollapsed"));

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
const filteredGroups = computed<ScriptGroup[]>(() => {
  const keyword = librarySearch.value.trim().toLowerCase();
  const byStatus = (scripts: ScriptInfo[]) => scripts.filter((script) =>
    statusFilter.value === "all" || (statusFilter.value === "enabled") === script.enabled);
  if (!keyword) {
    return groups.value
      .map((group) => ({ ...group, scripts: byStatus(group.scripts) }))
      .filter((group) => statusFilter.value === "all" || group.scripts.length);
  }
  return groups.value
    .map((group) => {
      const matched = group.code.toLowerCase().includes(keyword) || group.name.toLowerCase().includes(keyword);
      const scripts = byStatus(matched ? group.scripts : group.scripts.filter((script) =>
        script.name.toLowerCase().includes(keyword) || (script.station_code || "").toLowerCase().includes(keyword)));
      return { ...group, scripts };
    })
    .filter((group) => group.scripts.length || (statusFilter.value === "all" && (group.code.toLowerCase().includes(keyword) || group.name.toLowerCase().includes(keyword))));
});

/** 展开的组：默认只展开当前草稿所在组；搜索时全部展开。 */
const expandedGroups = ref<Set<string>>(new Set());

function isExpanded(group: ScriptGroup): boolean {
  if (librarySearch.value.trim()) return true;
  return expandedGroups.value.has(group.code);
}

function toggleGroup(group: ScriptGroup) {
  const next = new Set(expandedGroups.value);
  if (next.has(group.code)) next.delete(group.code);
  else next.add(group.code);
  expandedGroups.value = next;
}

function expandDraftGroup() {
  if (!draft.value) return;
  const code = draft.value.product_model || "";
  if (!expandedGroups.value.has(code)) {
    expandedGroups.value = new Set([...expandedGroups.value, code]);
  }
}

watch(draftId, expandDraftGroup);

// ---------- 主服务端控制台（Hub 模式）----------
// 这套页面在主服务端上行为略有不同：保存 = 存草稿（不升版本、不下发），发布由外层的发布条做；
// 没有单步调试。当前打开哪个流程、有没有未保存的修改交给外层，外层发布 / 放弃草稿后让这里重新取一遍。
/** 云端汇总是只读的：不能新建 / 保存 / 启停 / 删除，只能看 */
const readonly = computed(() => hubMode.enabled && hubMode.cloud);

watch([draftId, isDirty], ([id, dirty]) => {
  hubMode.flowId = id;
  hubMode.flowDirty = dirty;
}, { flush: "sync" });
watch(() => hubMode.flowReload, () => {
  if (hubMode.flowId !== null) void openScript(hubMode.flowId, true);
});

// ---------- 草稿打开/新建/复制/启停 ----------

/** ``force``：外层（发布 / 放弃草稿后）要求重新取当前流程，哪怕编辑器里打开的就是它。
 *  ``skipConfirm``：调用方已经确认过要丢弃当前修改（比如“别人刚保存过，重新打开”）。 */
async function openScript(scriptId: number, force = false, skipConfirm = false) {
  closeFloatingMenus();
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
  draftId.value = full.id;
  draftVersion.value = full.version;
  draftSavedAt.value = full.draft?.saved_at ?? "";
  draft.value = clone(full.definition);
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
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

async function createNewScript(productCode = "") {
  if (readonly.value) return;
  if (saving.value) { toast("正在保存流程，请等保存完成后再新建", "error"); return; }
  if (!(await confirmDiscard())) return;
  closeFloatingMenus();
  draftId.value = null;
  draftVersion.value = null;
  draftSavedAt.value = "";
  draft.value = newScriptDraft(productCode);
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  markSaved();
}

/** 复制流程为新草稿（未保存状态，保存后成为独立流程）。 */
async function duplicateScript(script: ScriptInfo) {
  if (readonly.value) return;
  if (!(await confirmDiscard())) return;
  let full: ScriptInfo;
  try {
    full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  closeFloatingMenus();
  draftId.value = null;
  draftVersion.value = null;
  draftSavedAt.value = "";
  const copy = clone(full.definition);
  copy.name = `${script.name}（副本）`;
  draft.value = copy;
  draftKey.value += 1;
  validation.value = null;
  clearHistory();
  savedRevision.value = -1; // 副本尚未落库，立即视为未保存更改
  toast("已复制为新草稿，保存后生效", "success");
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
  const ok = await confirmDialog({
    title: "删除测试流程？",
    message: `流程「${script.name}」将从流程库移除。历史运行与报告保留脚本快照，不受影响；`
      + "但执行台/老化将无法再选用它，进行中的老化任务需先停止。此操作不可撤销。",
    confirmLabel: "删除流程",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${script.id}`, { method: "DELETE" });
    toast(result.message, "success");
    const wasOpen = draftId.value === script.id;
    await loadScripts();
    if (wasOpen) {
      // 删掉的是当前打开的流程：编辑器切走，避免对着已删除的草稿保存
      draftId.value = null;
      draftVersion.value = 0;
      draftSavedAt.value = "";
      draft.value = null;
      clearHistory();
      if (data.scripts.length) openScript(data.scripts[0].id);
      else {
        draft.value = newScriptDraft();
        draftKey.value += 1;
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
  if (mode.value === "json" && jsonDirty.value) {
    input.checked = allRetryAsk.value;
    toast("JSON 里还有无法解析的内容，请先修正或切回大纲编辑再全局勾选", "error");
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

// ---------- 校验 / 保存 ----------

/** 编译校验草稿并展示结果；返回是否通过。可传入要校验的定义（保存时校验提交快照，而不是此刻的草稿）。 */
async function validateScript(showSuccess = true, target?: unknown): Promise<boolean> {
  try {
    const result = await api<{ valid: boolean; message?: string; errors?: string[] }>("/api/scripts/validate", {
      method: "POST",
      body: { definition: target ?? draft.value },
    });
    validation.value = result;
    if (showSuccess && result.valid) toast("脚本编译校验通过", "success");
    return result.valid;
  } catch (error) {
    validation.value = { valid: false, errors: [(error as Error).message] };
    return false;
  }
}

/** 保存流程：先编译校验，再按 draftId 决定新建/更新；保存后刷新版本与列表。 */
async function saveScript() {
  if (readonly.value || saving.value) return;
  // JSON 里还有无法解析/尚未生效的内容：此刻的草稿是旧内容，保存等于把旧版本当新版本提交
  if (jsonDirty.value) { toast("JSON 里还有无法解析的内容，请先修正（或切回大纲编辑）再保存", "error"); return; }
  saving.value = true;
  /** 保存被拒且用户选择「重新打开」时：等保存状态复位后重新取这份流程 */
  let reopenId: number | null = null;
  try {
    // 目标与内容在进入时就固定：校验/请求往返期间切换流程不会把 A 的内容写进 B
    const targetId = draftId.value;
    const submitted = JSON.stringify(draft.value);
    if (!await validateScript(false, JSON.parse(submitted))) { toast("请先修正脚本校验错误", "error"); return; }
    const saved = await api<ScriptInfo>(targetId ? `/api/scripts/${targetId}` : "/api/scripts", {
      method: targetId ? "PUT" : "POST",
      body: {
        definition: JSON.parse(submitted),
        // 主服务端上带着打开时的草稿保存时间：别人在这期间存过同一份草稿时服务端拒绝，不悄悄盖掉对方的修改
        expected_draft_at: hubMode.enabled && draftSavedAt.value ? draftSavedAt.value : undefined,
      },
    });
    if (draftId.value !== targetId) {
      // 保存往返期间用户已切到别的流程：目标流程保存成功，但不打扰当前正在编辑的草稿
      toast(hubMode.enabled
        ? `「${saved.name}」的草稿已保存（保存期间切换了流程，当前编辑未受影响）`
        : `「${saved.name}」已保存为 v${saved.version}（保存期间切换了流程，当前编辑未受影响）`, "success");
      await loadScripts();
      return;
    }
    draftId.value = saved.id;
    draftVersion.value = saved.version;
    draftSavedAt.value = saved.draft?.saved_at ?? "";
    if (JSON.stringify(draft.value) === submitted) {
      // 保存往返期间草稿没有被继续编辑：用服务端规范化结果覆盖并清除脏标记
      replaceDraftSilently(clone(saved.definition));
      markSaved();
      toast(hubMode.enabled ? "草稿已保存：还没发布，终端看不到" : `流程已保存为 v${saved.version}`, "success");
    } else {
      // 保存期间大纲/JSON 仍有新编辑：保留当前草稿（仍为未保存状态），不被服务端结果覆盖
      toast(hubMode.enabled
        ? "已保存提交时的草稿；保存期间的新编辑尚未保存，请再次保存"
        : `已保存提交时的内容（v${saved.version}）；保存期间的新编辑尚未保存，请再次保存`, "error");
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
 * 留在编辑器时清掉记着的草稿时间：下次保存以这次的为准，覆盖对方的草稿。
 */
async function confirmDraftTakenOver(): Promise<boolean> {
  const reopen = await confirmDialog({
    title: "草稿刚被别人保存过",
    message: "这份流程的草稿在你打开之后被别人保存过，对方的修改已经在服务端上。\n\n"
      + "「重新打开」会丢掉你当前未保存的修改，载入对方保存的草稿；\n"
      + "「继续编辑」留在本页，下次保存会以你的修改为准（覆盖对方的草稿）。",
    confirmLabel: "重新打开",
    cancelLabel: "继续编辑",
    danger: true,
  });
  if (!reopen) draftSavedAt.value = "";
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
  settingsOpen.value = false;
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
async function onImported(script: ScriptInfo) {
  importOpen.value = false;
  try {
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (script.id !== draftId.value) {
    await openScript(script.id);
    return;
  }
  // 替换的就是编辑器里正打开的流程：确认后用新版本刷新草稿
  if (!(await confirmDiscard())) return;
  draft.value = clone(script.definition);
  draftVersion.value = script.version;
  draftSavedAt.value = script.draft?.saved_at ?? "";
  validation.value = null;
  clearHistory();
  markSaved();
}

/** 全部流程导入后刷新流程库；编辑器里正打开的流程被替换时，没有未保存修改就直接换成新版本。 */
async function onScriptsChanged() {
  try {
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  const current = data.scripts.find((script) => script.id === draftId.value);
  if (!current || current.version === draftVersion.value) return;
  if (isDirty.value) {
    toast("编辑器里打开的流程已被导入的新版本替换；当前草稿有未保存的修改，再保存会覆盖新版本", "error");
    return;
  }
  let full: ScriptInfo;
  try {
    full = await api<ScriptInfo>(`/api/scripts/${current.id}`);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  draft.value = clone(full.definition);
  draftVersion.value = current.version;
  draftSavedAt.value = full.draft?.saved_at ?? "";
  validation.value = null;
  clearHistory();
  markSaved();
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
    loadFlasherProfiles(),
    loadScripts().catch((error) => toast((error as Error).message, "error")),
    loadCommItems(),
    hubMode.enabled ? Promise.resolve() : loadActiveDebug(),
  ]);
  if (!draft.value && data.scripts.length) openScript(data.scripts[0].id);
  if (!draft.value) {
    draft.value = newScriptDraft();
    draftKey.value += 1;
    clearHistory();
    markSaved();
  }
  expandDraftGroup();
});
onUnmounted(() => {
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

/** 只读时也要能用的按钮和输入框：展开箭头、“展开 / 收起”、流程图摘要、节点属性面板关闭、大纲的搜索与子任务切换 */
const READONLY_USABLE = ".step-caret, .step-link, .outline-toggle, .outline-toolbar .outline-link:not(.danger), .outline-help .outline-icon-btn, .outline-subflows select, .outline-search-wrap, .outline-search-menu, .outline-mode-seg button, .outline-summary-card .outline-link, .outline-detail-close";
/** 只读可用的区域里照样要拦的：上移 / 下移 / 复制 / 删除 / 新建子任务 */
const READONLY_MUTATING = ".step-order, .outline-row-actions, .action-duplicate, .action-delete, .outline-subflows button";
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

/** 编辑区里的按键：只读时只放行翻看用的方向键 / 翻页 / Esc，和大纲搜索框里的输入 */
function guardReadOnlyKey(event: KeyboardEvent) {
  if (!readonly.value) return;
  const element = event.target as Element | null;
  if (element?.closest?.(".outline-search-wrap")) return;
  if (/^(ArrowUp|ArrowDown|ArrowLeft|ArrowRight|PageUp|PageDown|Home|End|Escape)$/.test(event.key)) return;
  event.preventDefault();
  event.stopPropagation();
}

/** 只读时焦点不进编辑区（用 Tab 键绕进来也改不了）：搜索框除外 */
function guardReadOnlyFocus(event: FocusEvent) {
  if (!readonly.value) return;
  const element = event.target as HTMLElement | null;
  if (element?.closest?.(".outline-search-wrap")) return;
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

    <div class="script-layout" :class="{ 'library-collapsed': libraryCollapsed }">
      <!-- 流程库：按产品分组，支持搜索/状态筛选；编辑时可整栏折叠 -->
      <aside v-if="!libraryCollapsed" class="script-list-card">
        <div class="library-head">
          <div class="library-title">
            <h3>流程库</h3>
            <span class="count-badge">{{ data.scripts.length }}</span>
          </div>
          <button class="library-icon-btn" type="button" title="收起流程库，给编辑器让出宽度" aria-label="收起流程库" @click="toggleLibrary">«</button>
        </div>
        <div class="library-tools">
          <button v-if="!readonly" class="btn btn-primary btn-small library-create" type="button" @click="createNewScript()">＋ 新建流程</button>
          <button v-if="!readonly" class="btn btn-secondary btn-small" type="button" title="导入流程文件（.json）或 Excel 表格（.xlsx）" @click="importOpen = true">导入</button>
          <button class="btn btn-ghost btn-small" type="button" title="把流程库里全部启用中的流程导出成一个 JSON 文件" @click="exportAllScripts">导出全部</button>
        </div>
        <div class="library-search">
          <input v-model="librarySearch" class="input" placeholder="搜索流程 / 工站 / 产品…" spellcheck="false" aria-label="搜索流程">
          <div class="library-filter" role="group" aria-label="流程状态筛选">
            <button
              v-for="option in [['all', '全部'], ['enabled', '启用'], ['disabled', '停用']] as const"
              :key="option[0]"
              :class="{ active: statusFilter === option[0] }"
              @click="statusFilter = option[0]"
            >{{ option[1] }}</button>
          </div>
        </div>
        <div class="script-list">
          <div v-for="group in filteredGroups" :key="group.code" class="script-group">
            <div class="script-group-head">
              <button type="button" class="script-group-summary" @click="toggleGroup(group)">
                <span class="script-group-chevron" :class="{ open: isExpanded(group) }">▸</span>
                <span class="script-group-code">{{ group.code || "未关联产品" }}</span>
                <small v-if="group.name">{{ group.name }}</small>
                <span class="count-badge">{{ group.scripts.length }}</span>
              </button>
              <button v-if="!readonly" class="script-group-add" type="button" title="为该产品新建流程" aria-label="为该产品新建流程" @click.stop="createNewScript(group.code)">＋</button>
            </div>
            <div v-show="isExpanded(group)" class="script-group-items">
              <div
                v-for="script in group.scripts"
                :key="script.id"
                class="script-list-item"
                :class="{ active: script.id === draftId, disabled: !script.enabled, 'menu-open': scriptMenuId === script.id }"
                @click="openScript(script.id)"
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
          <div v-if="!filteredGroups.length" class="empty-row">暂无流程，请新建</div>
        </div>
      </aside>

      <!-- 流程库折叠后的窄把手：点一下展开 -->
      <button v-if="libraryCollapsed" class="library-handle" type="button" title="展开流程库" @click="toggleLibrary">
        <span class="library-handle-arrow">»</span>
        <span class="library-handle-text">流程库</span>
      </button>

      <!-- 草稿编辑器：头栏（名称/主数据/版本/模式/操作）+ 横幅区 + 大纲树/JSON -->
      <article class="script-editor-card">
        <template v-if="draft">
          <header class="editor-head">
            <div class="editor-head-row">
              <div class="editor-title-group">
                <input class="editor-title" :value="draft.name || ''" placeholder="流程名称" aria-label="流程名称" spellcheck="false" @input="onMetaInput('name', $event)">
                <span class="schema-chip" :class="isV1 ? 'v1' : 'v2'" :title="isV1 ? '步骤式（v1）：按顺序执行，可直接单步调试；添加条件/并行/循环等控制节点会升级为 v2' : '控制流（v2）：支持条件/并行/循环/子流程'">{{ isV1 ? "v1 步骤式" : "v2 控制流" }}</span>
                <span class="version-chip" :class="{ dirty: isDirty }" :title="isDirty ? '有未保存的修改，Ctrl+S 保存' : '与已保存版本一致'">
                  {{ draftVersion ? `版本 ${draftVersion}` : hubMode.enabled ? "未发布" : "未保存" }}<em v-if="isDirty">● {{ hubMode.enabled ? "未保存的草稿" : "未保存" }}</em>
                </span>
              </div>
              <div class="head-actions">
                <div v-if="!readonly" class="history-actions">
                  <button class="btn btn-ghost btn-small" type="button" title="撤销（Ctrl+Z）" aria-label="撤销" :disabled="!canUndo" @click="undoDraft">↶</button>
                  <button class="btn btn-ghost btn-small" type="button" title="重做（Ctrl+Shift+Z / Ctrl+Y）" aria-label="重做" :disabled="!canRedo" @click="redoDraft">↷</button>
                </div>
                <button v-if="!readonly" class="btn btn-primary btn-small" type="button" :title="hubMode.enabled ? 'Ctrl+S：只存草稿，不升版本、不下发；发布用上方的「发布并下发」' : 'Ctrl+S'" :class="{ 'btn-attention': isDirty }" :disabled="saving" @click="saveScript">
                  {{ hubMode.enabled ? "保存草稿" : "保存新版本" }}<kbd>Ctrl S</kbd>
                </button>
              </div>
            </div>
            <div class="editor-toolbar-row">
              <div class="mode-switch" role="group" aria-label="编辑模式">
                <button :class="{ active: mode === 'list' }" title="步骤列表：v1 逐条编辑测试项；v2 列出顶层节点，控制节点请到大纲编辑" @click="pickMode('list')">列表</button>
                <button :class="{ active: mode === 'outline' }" @click="pickMode('outline')">大纲</button>
                <button :class="{ active: mode === 'json' }" @click="pickMode('json')">JSON</button>
              </div>
              <span class="toolbar-sep" />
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
              <div class="editor-settings" @click.stop>
                <button
                  type="button"
                  class="editor-tool-btn settings-trigger"
                  :class="{ open: settingsOpen }"
                  aria-label="流程设置"
                  :aria-expanded="settingsOpen"
                  title="流程设置：产品型号、绑定工站、失败复测次数、全部项失败后询问复测"
                  @click="settingsOpen = !settingsOpen"
                >
                  <span>流程设置</span>
                  <small>{{ draft.product_model || "未选产品" }} · {{ draft.station_code || "不限工站" }}</small>
                </button>
                <div v-if="settingsOpen" class="editor-settings-panel" :inert="readonly">
                  <strong>流程设置</strong>
                  <label class="settings-field">
                    <span>产品型号</span>
                    <select :value="draft.product_model || ''" aria-label="产品型号" @change="onMetaInput('product_model', $event)">
                      <option v-for="option in productOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                    </select>
                  </label>
                  <label class="settings-field">
                    <span>绑定工站</span>
                    <select :value="draft.station_code || ''" aria-label="绑定工站" @change="onMetaInput('station_code', $event)">
                      <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                    </select>
                  </label>
                  <label class="settings-field">
                    <span>失败复测次数</span>
                    <input type="number" min="0" max="20" step="1" placeholder="跟随工位策略" aria-label="失败复测次数" :value="draft.max_retests ?? ''" @input="onMetaInput('max_retests', $event)">
                  </label>
                  <label class="meta-check settings-check" :title="`一键设置本流程全部测试项（含条件/并行/循环与子任务内测试项，共 ${retryAskState.total} 项）失败后是否弹窗询问操作员重测`">
                    <input
                      ref="retryAllCheckbox"
                      type="checkbox"
                      :checked="allRetryAsk"
                      :disabled="retryAskState.total === 0 || readonly"
                      @change="toggleAllRetryAsk"
                    >
                    <span>全部项失败后询问复测</span>
                    <small v-if="retryAskState.total">{{ allRetryAsk ? retryAskState.total : partialRetryAsk ? `${retryAskState.enabled}/${retryAskState.total}` : "" }}</small>
                  </label>
                </div>
              </div>
            </div>
          </header>

          <div v-if="validation" class="validation-area">
            <div v-if="validation.valid" class="validation success">{{ validation.message }}，脚本可保存并由后端执行。</div>
            <div v-else class="validation error">
              <strong>脚本校验未通过</strong>
              <ul><li v-for="(error, index) in validation.errors || []" :key="index">{{ error }}</li></ul>
            </div>
          </div>

          <div
            class="editor-body" :class="{ 'is-readonly': readonly }"
            @pointerdown.capture="guardReadOnlyControl" @click.capture="guardReadOnlyControl" @keydown.capture="guardReadOnlyKey"
            @focusin.capture="guardReadOnlyFocus" @input.capture="guardReadOnlyAlways" @change.capture="guardReadOnlyAlways"
            @dragstart.capture="guardReadOnlyAlways" @drop.capture="guardReadOnlyAlways" @dblclick.capture="guardReadOnlyAlways"
          >
            <!-- 列表模式：v1 逐条编辑；v2 列出顶层节点（测试项可编辑，控制节点引导去大纲） -->
            <StepListEditor v-if="mode === 'list'" :draft="draft" :flow-key="draftKey" @change="(next) => (draft = next)" @open-outline="pickMode('outline')" />
            <JsonFlowEditor v-else-if="mode === 'json'" :key="draftId ?? 'new'" :draft="draft" @change="(next) => (draft = next)" @dirty="(value) => (jsonDirty = value)" />
            <OutlineEditor v-else :draft="draft" :flow-key="draftKey" @change="(next) => (draft = next)" />
          </div>
        </template>
        <div v-else class="empty-row" style="padding: 60px 0">正在加载流程…</div>
      </article>
    </div>

    <DebugModal v-if="!hubMode.enabled" :open="debugOpen" :draft-id="draftId" :draft="draft" @close="debugOpen = false; refreshActiveDebug()" />
    <ScriptImportModal :open="importOpen" @close="importOpen = false" @imported="onImported" @changed="onScriptsChanged" />
  </div>
</template>

<style scoped>
/* 页头右侧概况 */
.library-summary { color: var(--text-3); font-size: 12px; max-width: 100%; overflow-wrap: anywhere; }

/* 工作台：一层面板里左右分栏（左侧流程库 + 右侧编辑器），用一条分隔线分开 */
.script-layout {
  display: grid;
  grid-template-columns: 252px minmax(0, 1fr);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  overflow: hidden;
}
.script-layout > * { min-width: 0; }
.script-layout.library-collapsed { grid-template-columns: 34px minmax(0, 1fr); }
.script-list-card { display: flex; flex-direction: column; min-height: 0; border-right: 1px solid var(--border); background: var(--surface); }

/* 流程库折叠后的窄把手（竖排文字，点击展开） */
.library-handle {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  margin: 10px auto;
  height: 180px;
  padding: 10px 0;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface-2);
  color: var(--text-2);
  font-size: 12px;
  align-self: start;
}
.library-handle:hover { border-color: var(--primary); color: var(--primary-strong); }
.library-handle-text { writing-mode: vertical-rl; letter-spacing: 3px; }

/* 流程库头部：标题 + 收起按钮 */
.library-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 12px 12px 8px; }
.library-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.library-title h3 { font-size: 14px; font-weight: 700; }
.library-icon-btn { display: grid; place-items: center; width: 24px; height: 24px; padding: 0; border: none; border-radius: 6px; background: transparent; color: var(--text-3); font-size: 15px; line-height: 1; }
.library-icon-btn:hover { background: var(--surface-3); color: var(--text); }

/* 工具行：新建（主按钮）+ 导入 / 导出全部 */
.library-tools { display: flex; align-items: center; gap: 6px; padding: 0 10px 9px; }
.library-tools .btn { min-width: 0; }
.library-tools .library-create { flex: 1 1 auto; }
.library-tools .btn-ghost { padding: 0 6px; font-size: 11px; color: var(--text-3); }
.library-tools .btn-ghost:hover { color: var(--text); }

/* 搜索框 + 状态筛选 */
.library-search { padding: 0 10px 9px; border-bottom: 1px solid var(--border); }
.library-search .input { height: 30px; padding: 4px 9px; font-size: 12px; }
.library-filter { display: flex; gap: 2px; margin-top: 7px; padding: 2px; background: var(--surface-3); border-radius: 7px; }
.library-filter button { flex: 1; padding: 3px 0; border-radius: 5px; color: var(--text-3); font-size: 11px; transition: background .12s, color .12s; }
.library-filter button.active { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: 0 1px 2px rgba(0, 0, 0, .18); }

/* 列表：无边框条目，名称占满整行；操作收进「⋯」菜单 */
.script-list { flex: 1; min-height: 0; overflow-y: auto; padding: 6px 6px 12px; }
.script-group { margin-bottom: 4px; }
.script-group-head { display: flex; align-items: center; gap: 2px; padding-right: 2px; }
.script-group-summary { display: flex; align-items: center; gap: 6px; flex: 1; min-width: 0; padding: 7px 6px; border-radius: 7px; text-align: left; font-size: 12.5px; }
.script-group-summary:hover { background: var(--surface-2); }
.script-group-chevron { color: var(--text-3); font-size: 10px; transition: transform .12s; }
.script-group-chevron.open { transform: rotate(90deg); }
.script-group-code { font-weight: 700; font-family: var(--mono); font-size: 12px; }
.script-group-summary small { flex: 1; color: var(--text-3); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.script-group-add { flex: none; display: grid; place-items: center; width: 22px; height: 22px; padding: 0; border: none; border-radius: 5px; background: transparent; color: var(--text-3); font-size: 14px; visibility: hidden; }
.script-group-head:hover .script-group-add { visibility: visible; }
.script-group-add:hover { background: var(--primary-soft); color: var(--primary-strong); }

.script-group-items { padding: 1px 0 5px 10px; }
.script-list-item { position: relative; display: flex; align-items: center; gap: 4px; width: 100%; margin-bottom: 1px; padding: 7px 6px 7px 9px; border: none; border-radius: 7px; background: transparent; cursor: pointer; transition: background .12s; }
.script-list-item:hover { background: var(--surface-2); }
.script-list-item.active { background: var(--primary-soft); }
.script-list-item.active::before { content: ""; position: absolute; left: 0; top: 7px; bottom: 7px; width: 2px; border-radius: 2px; background: var(--primary); }
.script-list-item.disabled .script-item-main { opacity: .6; }
.script-item-main { flex: 1; min-width: 0; }
.script-item-main strong { display: block; overflow: hidden; font-size: 12.5px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.script-item-main span { display: block; margin-top: 2px; overflow: hidden; color: var(--text-3); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.script-more-btn { flex: none; display: grid; place-items: center; width: 24px; height: 24px; padding: 0; border: none; border-radius: 6px; background: transparent; color: var(--text-3); font-size: 15px; line-height: 1; opacity: 0; transition: opacity .12s, background .12s; }
.script-list-item:hover .script-more-btn, .script-list-item.active .script-more-btn, .script-list-item.menu-open .script-more-btn { opacity: 1; }
.script-more-btn:hover, .script-list-item.menu-open .script-more-btn { background: var(--surface-3); color: var(--text); }
.script-item-menu { position: absolute; top: 30px; right: 4px; z-index: 40; display: grid; min-width: 132px; padding: 4px; border: 1px solid var(--border-strong); border-radius: 9px; background: var(--surface); box-shadow: var(--shadow); }
.script-item-menu button { width: 100%; padding: 6px 9px; border: none; border-radius: 5px; background: transparent; color: var(--text-2); font-size: 12px; text-align: left; white-space: nowrap; }
.script-item-menu button:hover { background: var(--surface-2); color: var(--text); }
.script-item-menu button.danger:hover { background: var(--fail-soft); color: var(--fail); }
.menu-divider { display: block; height: 1px; margin: 4px 3px; background: var(--border); }
.script-group-empty { padding: 6px 10px; color: var(--text-3); font-size: 11.5px; }

/* 编辑器头栏：标题 + 状态芯片 + 保存；第二行编辑模式与工具；第三行流程属性（紧凑内联） */
.script-editor-card { display: flex; flex-direction: column; background: var(--surface); }
.editor-head { padding: 11px 16px 9px; border-bottom: 1px solid var(--border); background: var(--surface); }
.editor-head-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
.editor-title-group { display: flex; align-items: center; gap: 7px; flex: 0 1 auto; min-width: 0; }
.editor-title { flex: 0 1 auto; width: clamp(190px, 25vw, 400px); min-width: 120px; margin-left: -7px; padding: 4px 7px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text); font-size: 17px; font-weight: 800; }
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

.editor-toolbar-row { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 6px; padding-top: 8px; }
.editor-settings { position: relative; margin-left: auto; }
.settings-trigger { display: inline-flex; align-items: center; gap: 6px; max-width: min(320px, 100%); }
.settings-trigger small { max-width: 170px; overflow: hidden; color: var(--text-3); font-size: 10.5px; font-weight: 400; text-overflow: ellipsis; white-space: nowrap; }
.settings-trigger.open { background: var(--surface-3); color: var(--text); }
.editor-settings-panel {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 35;
  display: grid;
  gap: 9px;
  width: min(328px, calc(100vw - 32px));
  padding: 12px;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  background: var(--surface);
  box-shadow: var(--shadow);
}
.editor-settings-panel > strong { font-size: 12px; }
.settings-field { display: grid; gap: 4px; color: var(--text-3); font-size: 10.5px; }
.settings-field select, .settings-field input { width: 100%; height: 30px; padding: 3px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 12px; }
.settings-field select:focus, .settings-field input:focus { border-color: var(--primary); background: var(--input-bg); outline: none; }
.settings-check { white-space: normal; line-height: 1.5; font-size: 11px; }
.mode-switch { display: flex; padding: 2px; background: var(--surface-3); border-radius: 8px; }
.mode-switch button { padding: 3px 10px; border-radius: 6px; color: var(--text-3); font-size: 12px; transition: background .12s, color .12s; }
.mode-switch button:disabled { opacity: .3; }
.mode-switch button.active { background: var(--surface); color: var(--text); font-weight: 700; box-shadow: 0 1px 2px rgba(0, 0, 0, .16); }
.toolbar-sep { width: 1px; height: 16px; margin: 0 2px; background: var(--border); }
.editor-tool-btn { padding: 4px 7px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-2); font-size: 11.5px; }
.editor-tool-btn:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }
.editor-tool-btn:disabled { opacity: .45; cursor: wait; }
.editor-tool-btn.accent { color: var(--primary-strong); }
.editor-tool-btn.accent:hover:not(:disabled) { background: var(--primary-soft); }

.meta-check { display: inline-flex; align-items: center; gap: 5px; color: var(--text-3); font-size: 11px; cursor: pointer; white-space: nowrap; }
.meta-check input { width: 14px; height: 14px; margin: 0; accent-color: var(--primary); }
.meta-check small { color: var(--text-3); font-size: 10.5px; font-variant-numeric: tabular-nums; }

/* 未结束的调试运行提示条：占着工位时给出继续调试 / 中止的入口 */
.debug-notice { margin-bottom: 16px; align-items: center; flex-wrap: wrap; }
.debug-notice span { flex: 1; min-width: 260px; }

/* 编译校验结果条 */
.validation-area { padding: 10px 16px 0; }
.validation { padding: 11px 14px; border-radius: var(--radius); font-size: 12.5px; }
.validation.success { background: var(--pass-soft); border: 1px solid color-mix(in srgb, var(--pass) 40%, transparent); color: var(--pass); }
.validation.error { background: var(--fail-soft); border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent); color: var(--fail); }
.validation.error ul { margin: 6px 0 0; padding-left: 18px; }

/* 编辑器主体：大纲树 / 步骤列表 / JSON，内部滚动（随窗口高度伸缩；页头与头栏占掉的部分已扣除） */
.editor-body { height: clamp(420px, calc(100vh - 290px), 820px); margin: 0; border-top: 1px solid var(--border); overflow: hidden; background: var(--surface); }
/* 只读（云端）：会改内容的控件压暗（它们点不动），添加 / 插入 / 移动 / 删除这类入口直接收起来 */
.editor-body.is-readonly :deep(button),
.editor-body.is-readonly :deep(input),
.editor-body.is-readonly :deep(select),
.editor-body.is-readonly :deep(textarea) { opacity: .5; }
.editor-body.is-readonly :deep(.step-caret),
.editor-body.is-readonly :deep(.step-link),
.editor-body.is-readonly :deep(.outline-toggle),
.editor-body.is-readonly :deep(.outline-link),
.editor-body.is-readonly :deep(.outline-search-wrap),
.editor-body.is-readonly :deep(.outline-search-wrap *),
.editor-body.is-readonly :deep(.outline-subflows select),
.editor-body.is-readonly :deep(.outline-mode-seg button) { opacity: 1; }
.editor-body.is-readonly :deep(.step-add),
.editor-body.is-readonly :deep(.step-insert),
.editor-body.is-readonly :deep(.action-insert),
.editor-body.is-readonly :deep(.type-adder),
.editor-body.is-readonly :deep(.outline-add),
.editor-body.is-readonly :deep(.step-order),
.editor-body.is-readonly :deep(.action-duplicate),
.editor-body.is-readonly :deep(.action-delete),
.editor-body.is-readonly :deep(.outline-insert),
.editor-body.is-readonly :deep(.outline-row-actions),
.editor-body.is-readonly :deep(.outline-subflows .outline-icon-btn) { display: none; }

/* 窄屏：单栏堆叠 */
@media (max-width: 1100px) {
  .script-layout, .script-layout.library-collapsed { grid-template-columns: minmax(0, 1fr); }
  .script-list-card { max-height: 320px; border-right: none; border-bottom: 1px solid var(--border); }
  .library-handle { display: none; }
  .editor-body { height: 520px; }
}
@media (max-width: 760px) {
  .editor-head { padding: 10px 12px; }
  .editor-title-group { flex: 1 1 100%; }
  .editor-title { width: auto; flex: 1 1 auto; }
  .editor-settings { margin-left: auto; }
  .validation-area { padding: 8px 12px 0; }
  .library-search { padding: 0 10px 8px; }
}
</style>
