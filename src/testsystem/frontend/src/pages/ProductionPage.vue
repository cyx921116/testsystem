<script setup lang="ts">
/** 生产执行台：扫码开工、运行状态轮询与逐项结果展示的主操作页。 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatDuration, formatTime, mesStatusText, parseStepProgress, type StepProgress } from "../lib/format";
import { formatItemExpected, formatReportActual } from "../lib/reportItemView";
import { playFail, playPass, playTick } from "../lib/sound";
import { useScrollFollow } from "../lib/scrollFollow";
import type { ChainInfo, ChainItem, DashboardData, RunItem, ScanResult, ScriptInfo, TestRun } from "../lib/types";
import { previewRunTestEntries } from "../flow/preview";
import { defaultFocusItemId, fromNonSkipCount, rowIdentity, type PartialTargetOption } from "../lib/partialRetest";
import InteractionModal from "../components/InteractionModal.vue";
import CameraLiveModal from "../components/CameraLiveModal.vue";
import ItemChartModal from "../components/ItemChartModal.vue";
import PartialRetestModal from "../components/PartialRetestModal.vue";
import ChainRecordsModal from "../components/ChainRecordsModal.vue";
import { extractItemCharts, visibleItemPrints, type ResolvedItemChart } from "../lib/itemCharts";
import StatusBadge from "../components/StatusBadge.vue";
import NavIcon from "../components/NavIcon.vue";
import { data, loadMasterData, loadScripts, loadStationSettings, rememberFlow, rememberStation, savedFlow, savedStation } from "../stores/data";
import { modalStack, openReport } from "../stores/modals";
import { confirmDialog } from "../stores/confirm";
import { toast, toastOnce } from "../stores/toast";

/**
 * 生产测试执行台：产品/工站/流程三级索引 → 扫码绑定 → 开始测试 → 轮询结果。
 * 候选流程为全部启用流程；工站候选来自主数据（含“不限工站”）；产品 + 工站精确匹配出候选流程。
 * 一个工站可以绑定多个流程：候选有多条时默认选这台电脑上次在这个「产品 + 工站」下用的那条
 * （savedFlow/rememberFlow），没有记忆才是第一条；流程下拉高亮提示，扫码前确认选对了。
 *
 * 操作动线：扫码框和“开始测试”在同一排，光标始终停在扫码框里；测完一台的结果用通栏大字横幅显示，
 * 焦点自动回到扫码框——直接扫下一台就行（扫到新 SN 会先把上一台的结果清掉）。
 */

const dashboard = ref<DashboardData | null>(null);
const chartModalState = ref<{ title: string; charts: ResolvedItemChart[] } | null>(null);
const run = ref<TestRun | null>(null);
const chain = ref<ChainInfo | null>(null);
const focusItemId = ref("");
let focusManual = false;
const partialModalOpen = ref(false);
const partialModalMode = ref<"from" | "only" | "selected">("from");
const partialModalItemId = ref("");
const chainModalOpen = ref(false);
const autoChartShown = new Set<string>();
function itemChartsOf(item: RunItem): ResolvedItemChart[] {
  return extractItemCharts(item);
}
function openItemCharts(item: RunItem) {
  chartModalState.value = { title: `${item.name}（${item.status || ""}）`, charts: extractItemCharts(item) };
}

watch(() => run.value?.items, (items) => {
  const currentRun = run.value;
  if (!currentRun || !items?.length || chartModalState.value) return;
  for (const item of items) {
    if (!["PASS", "FAIL"].includes(item.status || "")) continue;
    const charts = extractItemCharts(item);
    const autoCharts = charts.filter((c) => c.auto_open);
    if (!autoCharts.length) continue;
    const sig = autoCharts.map((c) => `${c.title}:${c.series.map((s) => s.points.join(",")).join("|")}`).join("~");
    const key = `${currentRun.id}:${item.item_id || item.name}:${sig}`;
    if (autoChartShown.has(key)) continue;
    autoChartShown.add(key);
    chartModalState.value = { title: `${item.name} · 补偿后曲线`, charts: autoCharts };
    break;
  }
}, { deep: true });
const selectedProduct = ref<string | null>(null);
const selectedStation = ref("");
const selectedScriptId = ref<number | null>(null);
const sn = ref("");
const scan = ref<ScanResult | null>(null);
const scanFeedback = ref<{ kind: "" | "success" | "error"; message: string; reportId?: string }>({ kind: "", message: "" });
// 清空、编辑、切换流程、离开页面或再次扫码均使在途预检失效。
let scanSeq = 0;
let initSeq = 0;
let userInteracted = false;
/** 停止已受理、运行还没落库：按钮转为「正在停止」，页面刷新后从运行详情的 aborting 恢复这个状态 */
const stopping = ref(false);
const snInput = ref<HTMLInputElement | null>(null);
let pollTimer = 0;
// 轮询令牌：清空执行台/离开页面时递增，使在途请求与已排队的下一次轮询全部作废
let pollToken = 0;
// 开始测试的提交锁：双击/F2 连按只发一次 POST，避免第二个请求被 409 误报为“工位忙”
const starting = ref(false);

// 工位记忆（多工位并行）：选中工位变化即记住，下次打开这台电脑自动选中；
// savedStation/rememberStation 在 stores/data 里（响应式镜像 + localStorage 持久化）。
// 初始化确定三级选择期间（priming）不记：那段时间工位只是随数据到达的先后临时回退，不是操作员的选择，
// 记下来会把这台电脑的工位记忆冲掉。
let priming = true;
watch(selectedStation, (value) => {
  if (!priming) rememberStation(value || "");
});

/**
 * 默认工站：主服务端指派（station_id_source=hub）时锁定指派工站，不再沿用本机记忆；
 * 操作员仍可临时切换（rememberStation 只在本机，重启/重开回默认）。没有指派时走原三级回退。
 */
function defaultStation(): string {
  const settings = data.settings as Record<string, unknown> | undefined;
  if (settings?.station_id_source === "hub" && settings.station_id) return String(settings.station_id);
  return savedStation() || data.settings?.station_id || "";
}

// ---------- 操作员自助更新（P4）：有新版本出横幅，空闲时一键更新并重启 ----------
const updateAvailable = ref<{ version: string } | null>(null);
const updateBusy = ref(false);
const updateNote = ref("");

async function checkUpdateBanner() {
  try {
    const status = await api<{ available: { version: string } | null }>("/api/update/status");
    updateAvailable.value = status.available ? { version: String(status.available.version) } : null;
  } catch {
    // 没有软件更新功能（接口 403）或服务未运行：不出横幅
    updateAvailable.value = null;
  }
}

async function installNow() {
  if (updateBusy.value || !updateAvailable.value) return;
  const ok = await confirmDialog({
    title: `更新到 v${updateAvailable.value.version}？`,
    message: "安装会重启终端服务（约 2 分钟；安装前自动快照，失败自动回滚）。\n测试 / 烧录 / 老化进行中时会被拒绝——请等它们结束再点。",
    confirmLabel: "立即更新并重启",
    danger: true,
  });
  if (!ok) return;
  updateBusy.value = true;
  updateNote.value = "正在安装…服务将自动重启，完成后本页自动恢复";
  try {
    await api("/api/update/install", { method: "POST" });
    updateNote.value = "安装完成：服务重启后这里会恢复，无需手动操作";
    toast("更新安装已启动，服务重启后自动恢复", "success");
  } catch (error) {
    updateNote.value = "";
    toast((error as Error).message, "error");
  } finally {
    updateBusy.value = false;
  }
}

void checkUpdateBanner();
const updateBannerTimer = window.setInterval(() => {
  if (!document.hidden) void checkUpdateBanner();
}, 60000);
onUnmounted(() => window.clearInterval(updateBannerTimer));

// ---------- 索引候选 ----------

const candidates = computed(() => data.scripts.filter((script) => script.enabled));

/** 产品候选：启用主数据产品在前，已有启用流程但不在主数据的型号附加在末尾。 */
const productOptions = computed(() => {
  const enabled = data.master.products.filter((item) => item.enabled);
  const options = enabled.map((item) => ({ code: item.code, label: `${item.code} · ${item.name}` }));
  candidates.value.forEach((script) => {
    if (!options.some((option) => option.code === script.product_model)) {
      const known = data.master.products.find((item) => item.code === script.product_model);
      const suffix = data.master.products.length ? (known ? "（已停用）" : " · 不在主数据") : "";
      options.push({ code: script.product_model, label: `${script.product_model}${suffix}` });
    }
  });
  return options;
});

/** 工站候选：当前产品的主数据启用工站（含通用工站 product_model 为空）+ “不限工站”（产品有未绑定工站的流程时）+ 流程绑定的主数据外工站。 */
const stationOptions = computed(() => {
  const product = selectedProduct.value;
  const productScripts = product
    ? candidates.value.filter((script) => script.product_model === product)
    : [];
  // 只带出当前产品的工站：工站归属了其他产品时不进入候选；空 product_model = 通用工站，所有产品可用
  const enabledStations = product
    ? data.master.stations.filter((item) => item.enabled && (!item.product_model || item.product_model === product))
    : [];
  if (!enabledStations.length) {
    // 没有可用主数据工站时退回流程绑定的工站，但同样排除明确归属其他产品的工站
    const foreign = new Set(data.master.stations
      .filter((item) => item.product_model && item.product_model !== product)
      .map((item) => item.code));
    return [...new Set(productScripts.map((script) => script.station_code || "").filter((code) => !code || !foreign.has(code)))];
  }
  const stations = enabledStations.map((item) => item.code);
  if (productScripts.some((script) => !(script.station_code || ""))) stations.unshift("");
  productScripts.forEach((script) => {
    const code = script.station_code || "";
    const stationProduct = data.master.stations.find((item) => item.code === code)?.product_model || "";
    if (code && (!stationProduct || stationProduct === product) && !stations.includes(code)) stations.push(code);
  });
  return stations;
});

function stationLabel(code: string): string {
  if (!code) return "不限工站";
  const known = data.master.stations.find((item) => item.enabled && item.code === code);
  return known ? `${code} · ${known.name}` : code;
}

const matches = computed(() =>
  candidates.value.filter((script) =>
    script.product_model === selectedProduct.value && (script.station_code || "") === (selectedStation.value || "")));

const currentScript = computed<ScriptInfo | null>(() =>
  data.scripts.find((script) => script.id === selectedScriptId.value) || null);

/** 选择收敛：数据源或选择变化后，保证三级选择都落在合法候选上。 */
function ensureSelection() {
  const products = productOptions.value.map((option) => option.code);
  if (products.length && !products.includes(selectedProduct.value ?? "")) {
    selectedProduct.value = products[0];
    selectedStation.value = "";
    selectedScriptId.value = null;
  }
  const stations = stationOptions.value;
  if (!stations.includes(selectedStation.value || "")) {
    // 工位记忆优先：这台电脑上次用的工位，其次才是工位策略的终端默认工站
    const preferred = defaultStation();
    selectedStation.value = stations.includes(preferred) ? preferred : (stations[0] || "");
    selectedScriptId.value = null;
  }
  if (!matches.value.some((item) => item.id === selectedScriptId.value)) {
    // 这台电脑在这个「产品 + 工站」下上次用的流程优先，其次候选里的第一条
    const remembered = savedFlow(selectedProduct.value || "", selectedStation.value || "");
    const preferred = matches.value.some((item) => item.id === remembered)
      ? remembered
      : (matches.value[0]?.id ?? null);
    selectedScriptId.value = preferred;
  }
}

watch([productOptions, stationOptions, matches], ensureSelection);

function onProductChange() {
  const stations = stationOptions.value;
  const preferredStation = defaultStation();
  const preferred = preferredStation && stations.includes(preferredStation) ? preferredStation : stations[0] || "";
  if (!stations.includes(selectedStation.value)) selectedStation.value = preferred;
  ensureSelection();
  resetConsole();
}

function onStationChange() {
  ensureSelection();
  resetConsole();
}

function onFlowChange() {
  ensureSelection();
  // 操作员明确选了流程：记住，下次在这个「产品 + 工站」下还是它（一个工站可以绑定多个流程）
  if (selectedScriptId.value !== null) {
    rememberFlow(selectedProduct.value || "", selectedStation.value || "", selectedScriptId.value);
  }
  resetConsole();
}

// ---------- 执行台状态 ----------

const running = computed(() => run.value?.status === "RUNNING");
const pickersDisabled = computed(() => running.value || starting.value);

/** 当前流程的完整定义：列表接口只发摘要（大流程库时全量定义是几十 MB），选中哪个流程再取哪份定义。 */
const currentDefinition = ref<any>(null);
// 恢复活动运行时以运行的流程为准。切换后旧请求不能覆盖当前预览。
watch(() => run.value?.script_id ?? currentScript.value?.id, async (scriptId, _, onCleanup) => {
  currentDefinition.value = null;
  if (scriptId == null) return;
  let stale = false;
  onCleanup(() => { stale = true; });
  try {
    const full = await api<ScriptInfo>(`/api/scripts/${scriptId}`);
    if (!stale) currentDefinition.value = full.definition ?? null;
  } catch {
    /* 拿不到就先按执行记录显示 */
  }
}, { immediate: true });

const chainViewActive = computed(() => Boolean(chain.value && (chain.value.partial_count > 0 || run.value?.run_kind === "PARTIAL")));
const chainMap = computed(() => {
  const map = new Map<string, ChainItem>();
  for (const item of chain.value?.items || []) map.set(item.item_id, item);
  return map;
});

function chainItemStatus(item: ChainItem): string {
  return item.status === "SKIP" ? "SKIP" : item.untested ? "PENDING" : item.status;
}

function chainItemToRunItem(item: ChainItem): RunItem {
  return {
    item_id: item.item_id,
    node_id: item.node_id,
    path: item.path || item.item_id,
    name: item.name,
    status: chainItemStatus(item),
    actual: item.actual,
    expected: item.expected,
    message: item.message || (item.untested && item.status !== "SKIP" ? "尚未执行（从未在本次运行或补测链中执行）" : undefined),
    duration_ms: item.duration_ms,
    assertions: item.assertions,
    prints: item.prints,
    iteration: item.iteration ?? undefined,
  };
}

/** 测试项列表：普通运行把执行记录按 item_id/path 优先、名字兜底叠到流程定义上；
 *  局部补测链视图直接使用链上最新有效快照，保留每项原结果并补齐未测范围。 */
const tableItems = computed<RunItem[]>(() => {
  if (chainViewActive.value && chain.value?.items.length) return chain.value.items.map(chainItemToRunItem);
  if (!currentDefinition.value) return run.value?.items ?? [];
  const isV1 = Number(currentDefinition.value?.schema_version || 1) === 1;
  const entries = previewRunTestEntries(currentDefinition.value, run.value?.controls);
  const pendingItem = (
    step: { id: string; name: string; disabled?: boolean; actions?: { type: string; expected?: any }[] },
    path: string,
  ): RunItem => ({
    item_id: isV1 ? step.id : path,
    node_id: step.id,
    path,
    name: step.name,
    status: step.disabled ? "SKIP" : "PENDING",
    message: step.disabled ? "已屏蔽（流程设置）" : undefined,
    expected: step.actions?.find((action) => action.type === "assert")?.expected,
  });
  if (!run.value) return entries.map((entry) => pendingItem(entry.node, entry.path));
  const remaining = [...run.value.items];
  const takeMatch = (index: number): RunItem | null => index >= 0 ? (remaining.splice(index, 1)[0] ?? null) : null;
  const rows = entries.map((entry) => {
    const expectedId = isV1 ? entry.node.id : entry.path;
    let index = remaining.findIndex((item) => Boolean(item.item_id) && item.item_id === expectedId);
    if (index === -1) index = remaining.findIndex((item) => Boolean(item.path) && item.path === entry.path);
    if (index === -1) index = remaining.findIndex((item) => Boolean(item.item_id) && item.item_id === entry.path);
    if (index === -1) index = remaining.findIndex((item) => item.name === entry.node.name);
    return takeMatch(index) || pendingItem(entry.node, entry.path);
  });
  return [...rows, ...remaining];
});

const canPartialRetest = computed(() => {
  const current = run.value;
  if (!current || current.status === "RUNNING") return false;
  if (chain.value) return chain.value.effective_status !== "PASS";
  if (current.status === "PASS") return false;
  return current.status === "FAIL" || tableItems.value.some((item) => item.status === "PENDING");
});

const partialMode = computed(() => Boolean(
  run.value && (run.value.run_kind === "PARTIAL" || (chain.value && chain.value.partial_count > 0)),
));

type PartialBannerKind = "partial-running" | "partial-pass" | "partial-incomplete" | "partial-fail";
const partialBannerKind = computed<PartialBannerKind | null>(() => {
  const current = run.value;
  if (!current || !partialMode.value) return null;
  if (current.status === "RUNNING") return "partial-running";
  if (chain.value?.effective_status === "PASS") return "partial-pass";
  if (chain.value?.effective_status === "INCOMPLETE" && current.status === "PASS") return "partial-incomplete";
  return "partial-fail";
});

const rootReportId = computed(() =>
  chain.value?.root_report_id || chain.value?.runs.find((entry) => entry.report_id)?.report_id || "");

const focusRowIndex = computed(() => tableItems.value.findIndex((item) => rowIdentity(item) === focusItemId.value));
const effectiveFocusIndex = computed(() => focusRowIndex.value >= 0 ? focusRowIndex.value : 0);
const focusItem = computed(() => tableItems.value[effectiveFocusIndex.value] || null);
const focusSeqLabel = computed(() => String(effectiveFocusIndex.value + 1).padStart(2, "0"));
const focusFromCount = computed(() => fromNonSkipCount(tableItems.value, effectiveFocusIndex.value));

const firstUntestedIndex = computed(() => tableItems.value.findIndex((item) => {
  const chainItem = chainMap.value.get(rowIdentity(item));
  return chainItem ? chainItem.untested && chainItem.status !== "SKIP" : item.status === "PENDING";
}));
const untestedTargetIndex = computed(() => firstUntestedIndex.value >= 0 ? firstUntestedIndex.value : effectiveFocusIndex.value);
const untestedSeqLabel = computed(() => String(untestedTargetIndex.value + 1).padStart(2, "0"));
const untestedFromCount = computed(() => fromNonSkipCount(tableItems.value, untestedTargetIndex.value));
const untestedTargetItemId = computed(() => {
  const item = tableItems.value[untestedTargetIndex.value];
  return item ? rowIdentity(item) : focusItemId.value;
});

const currentScopeIds = computed(() => {
  const ids = new Set<string>();
  const resolved = run.value?.scope?.resolved_item_ids;
  if (resolved?.length) {
    for (const id of resolved) ids.add(id);
    return ids;
  }
  for (const item of chain.value?.items || []) {
    if (item.in_scope_current) ids.add(item.item_id);
  }
  if (ids.size) return ids;
  for (const item of run.value?.items || []) ids.add(item.item_id || rowIdentity(item));
  return ids;
});
const partialScopeCount = computed(() => currentScopeIds.value.size || run.value?.items.length || 0);

function isRowOutOfScope(item: RunItem): boolean {
  if (run.value?.status !== "RUNNING" || run.value.run_kind !== "PARTIAL") return false;
  return !currentScopeIds.value.has(rowIdentity(item));
}

function partialSourceLabel(item: RunItem): string {
  const chainItem = chainMap.value.get(rowIdentity(item));
  if (!chainItem || chainItem.source_run_kind !== "PARTIAL") return "";
  return `补测更新 · 第 ${chainItem.source_chain_seq || chainItem.execution_count || 1} 次`;
}

function onRowClick(event: MouseEvent, item: RunItem) {
  const target = event.target as HTMLElement | null;
  if (target?.closest("button, a, details, summary, input, select, textarea")) return;
  focusManual = true;
  focusItemId.value = rowIdentity(item);
}

function openPartialModal(nextMode: "from" | "only" | "selected", itemId: string) {
  if (!run.value) return;
  partialModalMode.value = nextMode;
  partialModalItemId.value = itemId || (focusItem.value ? rowIdentity(focusItem.value) : "");
  partialModalOpen.value = true;
}

function openPartialFromFocus() {
  if (!focusItem.value) return;
  openPartialModal("from", rowIdentity(focusItem.value));
}

function openPartialOnlyFocus() {
  if (!focusItem.value) return;
  openPartialModal("only", rowIdentity(focusItem.value));
}

function openChainRecords() {
  chainModalOpen.value = true;
}

const chainModalRunId = computed(() => run.value?.id || chain.value?.root_run_id || "");
const partialTargetOptions = computed<PartialTargetOption[]>(() => {
  const source = chain.value?.items?.length
    ? chain.value.items.map((item) => ({
      item_id: item.item_id,
      node_id: item.node_id,
      name: item.name,
      status: chainItemStatus(item),
    }))
    : tableItems.value.map((item) => ({
      item_id: rowIdentity(item),
      node_id: item.node_id,
      name: item.name,
      status: item.status,
    }));
  return source.map((option, index) => ({ ...option, index }));
});

async function refreshChain(runId: string): Promise<void> {
  try {
    const info = await api<ChainInfo>(`/api/test-runs/${runId}/chain`);
    const current = run.value;
    if (!current) return;
    if (current.id === runId || info.runs.some((entry) => entry.run_id === current.id)) {
      chain.value = info;
      if (!focusManual) focusItemId.value = currentDefaultFocus();
    }
  } catch {
    /* 链信息暂不可用时保留当前执行记录视图 */
  }
}

function onPartialStarted(created: TestRun) {
  partialModalOpen.value = false;
  stopPolling();
  run.value = created;
  scan.value = null;
  stopping.value = false;
  focusManual = false;
  if (created.chain) chain.value = created.chain;
  scanFeedback.value = { kind: "", message: `正在局部补测 ${created.sn}，请勿断开产品连接` };
  focusItemId.value = currentDefaultFocus();
  void refreshChain(created.id);
  void pollRun();
}



const progress = computed(() => {
  if (!run.value) return 0;
  if (run.value.run_kind === "PARTIAL" && chain.value?.items.length) {
    const scoped = chain.value.items.filter((item) => currentScopeIds.value.has(item.item_id));
    if (scoped.length) {
      const completed = scoped.filter((item) => !item.untested && ["PASS", "FAIL", "SKIP"].includes(item.status)).length;
      return (completed / scoped.length) * 100;
    }
  }
  // SKIP 也是“这一项已经处理完”（屏蔽项不执行），进度条不能停在半截
  const completed = run.value.items.filter((item) => ["PASS", "FAIL", "SKIP"].includes(item.status)).length;
  return run.value.items.length ? (completed / run.value.items.length) * 100 : 0;
});

const overallBadge = computed(() => {
  if (run.value) return run.value.status;
  return scan.value ? "BOUND" : "READY";
});

/** 结果横幅的状态：等待扫码 / 已绑定可开始 / 已绑定但不能开始 / 测试中 / 合格 / 不合格 / 补测未闭环。 */
const resultState = computed(() => {
  if (partialBannerKind.value === "partial-running") return "running";
  if (partialBannerKind.value === "partial-pass") return "pass";
  if (partialBannerKind.value === "partial-incomplete") return "incomplete";
  if (partialBannerKind.value === "partial-fail") return "fail";
  if (run.value) return run.value.status === "RUNNING" ? "running" : run.value.status.toLowerCase();
  if (scan.value) return scan.value.can_start ? "ready" : "blocked";
  return "idle";
});

const bannerIcon = computed(() => {
  if (partialBannerKind.value === "partial-running") return "refresh";
  if (resultState.value === "pass") return "check-circle";
  if (resultState.value === "fail" || resultState.value === "blocked" || resultState.value === "incomplete") return "alert";
  return "scan";
});

/** 正在执行的测试项（横幅里显示当前走到哪一步）。 */
const currentItem = computed(() => run.value?.items.find((item) => item.status === "RUNNING") || null);
/** 正在执行的测试项里长操作的进度（烧录、机器固件升级、SD 卡上传由执行器写进 message）；没有就 null。 */
function runningProgress(item: { status?: string; message?: string } | null | undefined): StepProgress | null {
  return item && item.status === "RUNNING" ? parseStepProgress(item.message) : null;
}
const currentStepProgress = computed(() => runningProgress(currentItem.value));

/** 第一条自己失败的测试项（“前序测试失败，本项未执行”的不算）：横幅里直接告诉操作员坏在哪。 */
const firstFailure = computed(() =>
  run.value?.items.find((item) => item.status === "FAIL" && !String(item.message || "").includes("未执行")) || null);

function currentDefaultFocus(): string {
  return defaultFocusItemId({
    firstFailureId: firstFailure.value ? rowIdentity(firstFailure.value) : "",
    chainItems: chainViewActive.value ? chain.value?.items : null,
    fallbackIdentities: tableItems.value.map((item) => rowIdentity(item)),
  });
}

watch(() => run.value?.id, (id, previousId) => {
  if (id && id !== previousId) {
    focusManual = false;
    focusItemId.value = currentDefaultFocus();
  }
});
watch(tableItems, (rows) => {
  if (!rows.length) return;
  if (!focusItemId.value || !rows.some((item) => rowIdentity(item) === focusItemId.value)) {
    focusItemId.value = currentDefaultFocus();
  }
});

/** 失败 / 异常的测试项数：表头直接给操作员一个数，不用逐行找。 */
const failedCount = computed(() =>
  run.value?.items.filter((item) => item.status === "FAIL" || item.status === "ERROR").length ?? 0);

// ---------- 光标跟随：明细表滚到正在执行的测试项 ----------

const tableWrap = ref<HTMLElement | null>(null);
/** 明细表可视高度上限（px）；实际高度始终按当前视口剩余空间收缩。 */
const TABLE_MAX_HEIGHT = 900;
const tableMaxHeight = ref(TABLE_MAX_HEIGHT);

/**
 * 光标所在的行：运行中指向正在执行的测试项（两项之间指向下一项 / 刚测完的那项），
 * 测完不合格停在第一条自己失败的项上——直接看到坏在哪。
 */
const cursorIndex = computed(() => {
  const items = run.value?.items;
  if (!items?.length) return -1;
  if (run.value?.status === "RUNNING") {
    const running = items.findIndex((item) => item.status === "RUNNING");
    if (running >= 0) return running;
    // v1 开测时就把全部测试项预建为 PENDING：指向下一项；v2 执行到才登记：指向刚测完的那一项
    const pending = items.findIndex((item) => item.status === "PENDING");
    return pending >= 0 ? pending : items.length - 1;
  }
  return run.value?.status === "FAIL" && firstFailure.value ? items.indexOf(firstFailure.value) : -1;
});

function findCursorRow(): HTMLElement | null {
  if (cursorIndex.value < 0) return null;
  return tableWrap.value?.querySelector<HTMLElement>(`[data-test-item-index="${cursorIndex.value}"]`) ?? null;
}

/** 吸顶表头的高度：表头底下那一行不算看得见。 */
function stickyHeaderHeight(): number {
  return tableWrap.value?.querySelector("thead")?.getBoundingClientRect().height ?? 0;
}

const { following, reveal, resume, reset, onWheel, onTouchMove, onPointerDown, onScroll } =
  useScrollFollow(tableWrap, findCursorRow, stickyHeaderHeight);

/**
 * 明细表高度按屏幕算：底边留在屏幕内，光标跟随才不会滚出屏幕——
 * 产线常见的 768 高屏幕上按视口剩余空间分配（最矮 96px），运行中收起配置后自动把空间分给表格。
 * 表格上方的内容变了（换流程、开始/结束测试、窗口缩放、横幅变高）要重算。
 */
function fitTable() {
  const wrap = tableWrap.value;
  if (!wrap) return;
  const top = wrap.getBoundingClientRect().top;
  tableMaxHeight.value = Math.round(Math.min(TABLE_MAX_HEIGHT, Math.max(280, window.innerHeight - top - 16)));
}

/** 对准光标（跟随没暂停才会真的滚）；先等新的表格高度渲染，再判断当前行是否可见。 */
function revealCursor() {
  fitTable();
  void nextTick(reveal);
}

// 光标换行、开始/结束测试、换了一台产品时对准；新一台总是从头跟随，不沿用上一台的暂停状态
watch([() => run.value?.id, cursorIndex, running], ([id], [previousId]) => {
  if (id !== previousId) reset();
  revealCursor();
}, { flush: "post" });

const runDuration = computed(() => {
  if (!run.value?.started_at) return "—";
  const end = run.value.finished_at ? new Date(run.value.finished_at).getTime() : Date.now();
  return formatDuration(Math.max(0, end - new Date(run.value.started_at).getTime()));
});

const autoStart = computed(() => Boolean(data.settings?.auto_start));

const todayYield = computed(() => {
  if (dashboard.value?.today_yield !== undefined && dashboard.value?.today_yield !== null) return `${dashboard.value.today_yield}%`;
  return "—";
});

// ---------- 数据加载与运行控制 ----------

async function loadDashboard() {
  try {
    dashboard.value = await api<DashboardData>("/api/dashboard");
  } catch (error) {
    toastOnce("production-dashboard", `看板数据加载失败：${(error as Error).message}`, "error");
  }
}

/**
 * 加载流程列表并确定默认选中项：这台电脑的工位（记忆 > 工位策略的终端默认工站）下，
 * 这台电脑上次用的流程优先，其次该工站绑定的第一条，最后第一条启用流程。
 * 工位策略要先到（settingsReady），否则终端默认工站还看不到。
 *
 * 默认选择只在这里定，不“保留当前选中”：流程列表比主数据先回来时，ensureSelection 已经被触发过一次，
 * 那次只是按列表顺序收敛出“第一个产品 + 不限工站 + 第一条流程”的临时值，不是谁选的；
 * 当成已选中的流程保留下来，终端工站绑定的流程就永远轮不到。
 */
async function initScripts(settingsReady: Promise<unknown> = Promise.resolve(), token = ++initSeq) {
  try {
    await Promise.all([loadScripts(), settingsReady]);
    if (token !== initSeq || userInteracted) return;
    const list = candidates.value;
    const station = defaultStation();
    // 没有终端工站（station 为空）时，“绑定的”就是不限工站的流程
    const bound = list.filter((item) => (item.station_code || "") === station);
    // 终端工站绑定了多个流程时，按「产品 + 工站」记住的那条认领，不按列表顺序随手取第一条
    const script = bound.find((item) => savedFlow(item.product_model, station) === item.id)
      || bound[0]
      || list[0]
      || undefined;
    selectedScriptId.value = script ? script.id : null;
    selectedProduct.value = script ? script.product_model : null;
    selectedStation.value = script ? (script.station_code || "") : "";
    ensureSelection();
  } finally {
    // 工位 watch 是异步 flush：等它跑完再关掉 priming，否则初始化选的终端工站会被当成“操作员的选择”记下来；
    // loadScripts 失败也要走到这里，不能因此让整场会话都不再记工位
    await nextTick();
    priming = false;
  }
}

/** 把光标放回扫码框并选中已有内容：扫码枪打进来的字符直接替换掉上一台的 SN。 */
function focusSn() {
  if (modalStack.length > 0) return;
  const input = snInput.value;
  if (!input) return;
  input.focus();
  input.select();
}

function resetConsole() {
  userInteracted = true;
  initSeq += 1;
  scanSeq++;
  stopPolling();
  run.value = null;
  chain.value = null;
  focusItemId.value = "";
  focusManual = false;
  partialModalOpen.value = false;
  scan.value = null;
  sn.value = "";
  stopping.value = false;
  scanFeedback.value = { kind: "", message: "" };
  void nextTick(focusSn);
}

function editSn() {
  userInteracted = true;
  initSeq += 1;
  scanSeq++;
  if (!scan.value && !run.value) scanFeedback.value = { kind: "", message: "" };
}

// 扫码预检只对扫进去的那个 SN 有效：手工改了 SN（还没重新扫码）就作废预检结果，
// 防止界面显示 SN B、实际却把扫码时的 A 拿去测试（追溯错位）
watch(sn, (value) => {
  if (scan.value && value.trim() !== scan.value.sn) {
    scan.value = null;
    scanFeedback.value = { kind: "error", message: "SN 与扫码预检结果不一致，请重新扫码" };
  }
});

/** 扫码预检：提交 SN、流程与所选工站，展示能否开始及原因；有活动运行时恢复该运行。 */
async function scanSn() {
  userInteracted = true;
  initSeq += 1;
  if (running.value || starting.value) return;
  const value = sn.value.trim();
  const script = currentScript.value;
  const station = selectedStation.value;
  const seq = ++scanSeq;
  const current = () => seq === scanSeq && value === sn.value.trim()
    && script?.id === currentScript.value?.id && station === selectedStation.value;
  scan.value = null;
  if (!value) { toast("请先扫描或输入 SN", "error"); return; }
  if (!script) { toast("没有可用的测试流程", "error"); return; }
  scanFeedback.value = { kind: "", message: "正在校验 SN…" };
  try {
    const result = await api<ScanResult>("/api/test-runs/scan", {
      method: "POST",
      body: { sn: value, script_id: script.id, station: selectedStation.value || undefined },
    });
    if (!current()) return;
    if (result.active_run_id) {
      await resumeRun(result.active_run_id, seq);
      return;
    }
    // 上一台已经测完：扫到新 SN 就先把它的结果清掉，别让表格和横幅还停在上一台上
    if (run.value) stopPolling();
    run.value = null;
    chain.value = null;
    focusItemId.value = "";
    focusManual = false;
    scan.value = result;
    sn.value = result.sn;
    scanFeedback.value = result.can_start
      ? { kind: "success", message: result.message, reportId: result.report?.id }
      : { kind: "error", message: result.message, reportId: result.report?.id };
    if (result.can_start) {
      playTick();
      // 扫码即测：预检通过直接开测，不用再点“开始测试”
      if (autoStart.value) await startTest();
    } else {
      playFail();
      focusSn();
    }
  } catch (error) {
    if (!current()) return;
    scan.value = null;
    scanFeedback.value = { kind: "error", message: (error as Error).message };
    playFail();
    focusSn();
  }
}

/** 开始测试：创建运行（携带所选工站）、锁定选择器并开始轮询。 */
async function startTest() {
  if (!scan.value?.can_start || running.value || starting.value) return;
  const script = currentScript.value;
  if (!script) return;
  starting.value = true;
  try {
    const token = pollToken;
    const created = await api<TestRun>("/api/test-runs", {
      method: "POST",
      // ask_on_fail：测试项失败且 on_fail=stop 时弹窗让操作员选择「继续后续测试 / 停止」
      body: { sn: scan.value.sn, script_id: script.id, station: selectedStation.value || undefined, ask_on_fail: true },
    });
    if (token !== pollToken) return; // 请求期间执行台已被清空
    chain.value = null;
    focusItemId.value = "";
    focusManual = false;
    run.value = created;
    scanFeedback.value = { kind: "", message: `正在测试 ${created.sn}，请勿断开产品连接` };
    pollRun();
  } catch (error) {
    toast((error as Error).message, "error");
    focusSn();
  } finally {
    starting.value = false;
  }
}

/** 停止轮询并作废在途响应：清空执行台、离开页面、恢复其他运行时调用。 */
function stopPolling() {
  pollToken += 1;
  window.clearTimeout(pollTimer);
}

/** 停止测试：设备动作异常 / 测试项卡住时操作员手动终止（人工弹窗没开着时的唯一停止入口）。
 *  受理后立即打断在途设备指令并执行收尾清理（cleanup_actions），随后按人为终止落库。 */
async function stopTest() {
  if (!run.value || run.value.status !== "RUNNING" || stopping.value) return;
  const runId = run.value.id;
  const token = pollToken;
  const stillRunning = () => token === pollToken && run.value?.id === runId && running.value;
  const isPartial = run.value.run_kind === "PARTIAL" || partialMode.value;
  const ok = await confirmDialog({
    title: isPartial ? "停止局部补测" : "停止测试",
    message: isPartial
      ? `确定停止 ${run.value.sn} 的本次局部补测？将立即停止当前设备指令并执行收尾清理，本次局部补测按人为终止记为失败，补测链已确认的原结果仍保留。`
      : `确定停止 ${run.value.sn} 的本次测试？将立即停止当前设备指令并执行收尾清理（关灯/停补发），本次测试按人为终止记为不合格。`,
    confirmLabel: isPartial ? "停止补测" : "停止测试",
    danger: true,
  });
  if (!ok || !stillRunning()) return;
  stopping.value = true;
  try {
    await api<TestRun>(`/api/test-runs/${runId}/stop`, { method: "POST" });
    // 停止响应可能晚于完成轮询或下一台扫码。终态只由轮询处理，避免回退到旧的运行。
    if (stillRunning()) refreshRun();
  } catch (error) {
    if (!stillRunning()) return;
    stopping.value = false;
    toastOnce("production-stop", `停止失败：${(error as Error).message}`, "error");
  }
}

/** 员工处理了人工确认/输入弹窗：立刻刷新一次运行状态（不等下一次轮询），弹窗随之收起或换成下一个。 */
function refreshRun() {
  if (!run.value || run.value.status !== "RUNNING") return;
  stopPolling();
  void pollRun();
}

/** 轮询运行状态：执行中每 450ms 一次；完成时提示结果并刷新看板；失败退避到 1500ms。 */
async function pollRun() {
  if (!run.value || run.value.status !== "RUNNING") return;
  const token = pollToken;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}`);
    if (token !== pollToken) return;
    run.value = result;
    if (result.chain) chain.value = result.chain;
    if (result.status === "RUNNING") {
      // 停止受理后 run.aborting 会带过来：本地 stopping 与它对齐（页面刷新恢复后也一致）
      stopping.value = Boolean(result.aborting);
      scanFeedback.value = {
        kind: "",
        message: result.run_kind === "PARTIAL" ? `正在局部补测 ${result.sn}，请勿断开产品连接` : `正在测试 ${result.sn}，请勿断开产品连接`,
      };
      pollTimer = window.setTimeout(pollRun, 450);
    } else {
      // 一台测完：清掉扫码预检，开始按钮回到不可用——下一台要重新扫码，不能凭旧预检直接开测
      stopping.value = false;
      scan.value = null;
      const isPartialRun = result.run_kind === "PARTIAL" || Boolean(partialMode.value);
      const effectiveStatus = result.chain?.effective_status || chain.value?.effective_status || "";
      scanFeedback.value = {
        kind: isPartialRun ? (effectiveStatus === "PASS" ? "success" : "error") : (result.status === "PASS" ? "success" : "error"),
        message: isPartialRun && effectiveStatus !== "PASS" && result.status === "PASS"
          ? "本次局部补测通过，整机仍有未测项尚未闭环"
          : (result.report_no ? `报告 ${result.report_no} 已生成` : (isPartialRun ? "局部补测结束" : "测试结束，报告尚未生成")),
        reportId: result.report_id || undefined,
      };
      if (isPartialRun) {
        if (effectiveStatus === "PASS") playPass();
        else if (result.status === "PASS") playTick();
        else playFail();
        await refreshChain(result.id);
        if (token !== pollToken) return;
        focusItemId.value = currentDefaultFocus();
        void nextTick(revealCursor);
      } else {
        if (result.status === "PASS") playPass();
        else playFail();
        focusItemId.value = currentDefaultFocus();
      }
      data.reportsVersion += 1;
      loadDashboard();
      // 等界面更新完再聚焦：此刻扫码框还是禁用状态（测试中禁用），同步调用 focus() 不会生效
      void nextTick(focusSn);
    }
  } catch (error) {
    if (token !== pollToken) return;
    toastOnce("production-poll", `状态刷新失败：${(error as Error).message}`, "error");
    pollTimer = window.setTimeout(pollRun, 1500);
  }
}

/** 恢复运行：页面刷新或扫码发现活动运行时，重建选中项与轮询。 */
async function resumeRun(runId: string, seq: number) {
  stopPolling();
  const token = pollToken;
  const result = await api<TestRun>(`/api/test-runs/${runId}`);
  if (token !== pollToken || seq !== scanSeq) return;
  run.value = result;
  chain.value = result.chain || null;
  focusManual = false;
  focusItemId.value = "";
  stopping.value = Boolean(result.aborting);
  selectedScriptId.value = result.script_id;
  const boundScript = data.scripts.find((item) => item.id === result.script_id);
  selectedProduct.value = boundScript ? boundScript.product_model : result.product_model;
  // 运行实际记录的工站优先：不限工站的流程在 STATION-02 上跑，恢复后应仍显示 STATION-02 而不是空
  selectedStation.value = result.station || "";
  ensureSelection();
  sn.value = result.sn;
  scan.value = { sn: result.sn, can_start: false, message: "", report: null } as ScanResult;
  scanFeedback.value = result.status === "RUNNING"
    ? { kind: "", message: result.run_kind === "PARTIAL" ? `正在局部补测 ${result.sn}，请勿断开产品连接` : `正在测试 ${result.sn}，请勿断开产品连接` }
    : { kind: result.status === "PASS" ? "success" : "error", message: `报告 ${result.report_no || ""} 已与 ${result.sn} 绑定`, reportId: result.report_id || undefined };
  if (result.run_kind === "PARTIAL" || result.chain || result.status !== "RUNNING") await refreshChain(result.id);
  if (token !== pollToken || seq !== scanSeq || run.value?.id !== result.id) return;
  if (result.status === "RUNNING") pollRun();
}

/** 快捷键：F2 开始测试；任何弹窗开着的时候都不响应（免得在弹窗里按 F2 把测试开起来）。 */
function onKeydown(event: KeyboardEvent) {
  if (event.key !== "F2" || modalStack.length > 0) return;
  event.preventDefault();
  startTest();
}

onMounted(async () => {
  window.addEventListener("keydown", onKeydown);
  window.addEventListener("resize", fitTable);
  // 先同步清空执行台再加载数据：避免加载期间操作员已扫码的 SN 被 resetConsole 覆盖
  stopPolling();
  // 工位策略先于默认选择就绪：终端默认工站以它为准，不能看哪个请求先回来
  const settingsReady = loadStationSettings().catch((error) => toast((error as Error).message, "error"));
  const initPromise = initScripts(settingsReady).catch((error) => toast((error as Error).message, "error"));
  const mountTicket = initSeq;
  await Promise.all([settingsReady, loadMasterData(), initPromise]);
  loadDashboard();
  if (mountTicket === initSeq && !userInteracted) {
    // 恢复这台电脑上次用的工位：要在恢复活动运行之前做，恢复过滤按当前选中的工位来
    const assigned = (data.settings as Record<string, unknown> | undefined)?.station_id_source === "hub"
      ? String((data.settings as Record<string, unknown> | undefined)?.station_id || "")
      : "";
    if (assigned && stationOptions.value.includes(assigned)) {
      // 主服务端指派的工站：默认锁定（本机记忆只算临时切换）
      selectedStation.value = assigned;
    } else {
      const saved = savedStation();
      if (saved && stationOptions.value.includes(saved)) {
        selectedStation.value = saved;
      }
    }
    const seq = scanSeq;
    try {
      // 多工位并行后活动运行是列表：只恢复当前选中工位的那一台，别的工位的运行与这台电脑无关
      const activeList = await api<TestRun[]>("/api/test-runs/active");
      const effectiveStation = selectedStation.value || String(data.settings?.station_id || "");
      const mine = activeList.find((item) => (item.station || "") === effectiveStation);
      if (mine && seq === scanSeq && mountTicket === initSeq && !userInteracted && !starting.value && !running.value) await resumeRun(mine.id, seq);
    } catch { /* 无活动运行或探测失败均可忽略 */ }
  }
  // 三级索引、流程提示都渲染完再量明细表的位置
  await nextTick();
  fitTable();
  focusSn();
});

onUnmounted(() => {
  scanSeq++;
  window.removeEventListener("keydown", onKeydown);
  window.removeEventListener("resize", fitTable);
  stopPolling();
});
</script>

<template>
  <div class="production-page">
    <!-- 软件更新横幅（操作员自助更新）：主服务端发布新包后出现，空闲时可一键更新 -->
    <div v-if="updateAvailable" class="update-banner">
      <span class="ub-ico">⭮</span>
      <span class="ub-text">
        终端软件可更新：<b>v{{ updateAvailable.version }}</b> · 约 2 分钟，安装时自动重启
        <small v-if="updateNote">{{ updateNote }}</small>
      </span>
      <button class="btn btn-primary btn-small" type="button" :disabled="updateBusy" @click="installNow">立即更新</button>
    </div>
    <!-- 页头：标题说明 + 今日/累计数字（一行，不占首屏） -->
    <div class="page-toolbar">
      <div>
        <h2>生产测试</h2>
        <p>选好产品与流程，扫描 SN 后开始测试；每次测试生成一份报告。</p>
      </div>
      <div class="stat-strip">
        <span class="stat">今日 <b>{{ dashboard?.today ?? 0 }}</b></span>
        <span class="stat pass">通过 <b>{{ dashboard?.today_passed ?? 0 }}</b></span>
        <span class="stat fail">不合格 <b>{{ dashboard?.today_failed ?? 0 }}</b></span>
        <span class="stat">一次通过率 <b>{{ todayYield }}</b></span>
        <span class="stat">累计 <b>{{ dashboard?.total ?? 0 }}</b></span>
      </div>
    </div>

    <article class="card console" :class="{ testing: running }">
      <!-- 运行中只保留一行任务摘要，把垂直空间留给测试项目 -->
      <div v-if="running" class="run-context">
        <span class="run-context-label">当前任务</span>
        <strong>{{ selectedProduct }}</strong>
        <span>{{ stationLabel(selectedStation) }}</span>
        <span class="run-flow" :title="currentScript?.name">{{ currentScript?.name }} · v{{ currentScript?.version }}</span>
      </div>
      <!-- 三级索引：产品型号 / 测试工站 / 测试流程 -->
      <div v-else class="pickers">
        <div class="field">
          <label for="production-product">产品型号</label>
          <select id="production-product" v-model="selectedProduct" :disabled="pickersDisabled" @change="onProductChange">
            <option v-if="!productOptions.length" value="">无可用产品</option>
            <option v-for="option in productOptions" :key="option.code" :value="option.code">{{ option.label }}</option>
          </select>
        </div>
        <div class="field">
          <label for="production-station">测试工站</label>
          <select id="production-station" v-model="selectedStation" :disabled="pickersDisabled" @change="onStationChange">
            <option v-if="!stationOptions.length" value="">—</option>
            <option v-for="code in stationOptions" :key="code" :value="code">{{ stationLabel(code) }}</option>
          </select>
        </div>
        <div v-if="matches.length" class="field flow-pick" :class="{ 'flow-pick-multi': matches.length > 1 }">
          <label for="production-flow">
            测试流程
            <span v-if="matches.length > 1" class="flow-count">{{ matches.length }} 选 1</span>
          </label>
          <select id="production-flow" v-model="selectedScriptId" :disabled="pickersDisabled" @change="onFlowChange">
            <option v-for="script in matches" :key="script.id" :value="script.id">{{ script.name }} · v{{ script.version }}</option>
          </select>
          <small v-if="matches.length > 1">这个工站可跑 {{ matches.length }} 个流程，扫码前确认选对了</small>
        </div>
      </div>

      <!-- 结果横幅：通栏大字，隔几米也看得出合格 / 不合格 -->
      <div class="result-banner" :class="resultState" aria-live="polite">
        <span class="banner-icon">
          <NavIcon :name="bannerIcon" />
        </span>
        <div class="banner-text">
          <template v-if="partialBannerKind === 'partial-running'">
            <strong>局部补测中 <small>{{ run?.sn }}</small></strong>
            <span v-if="stopping">正在立即停止设备指令并执行收尾清理…</span>
            <span v-else>正在执行：{{ currentItem?.name || "准备中" }} · 本次范围 {{ partialScopeCount }} 项</span>
          </template>
          <template v-else-if="partialBannerKind === 'partial-pass'">
            <strong class="verdict">合格 <small>PASS</small></strong>
            <span>经局部补测闭环 · 原报告保留 · 整台有效结果已全部合格</span>
          </template>
          <template v-else-if="partialBannerKind === 'partial-incomplete'">
            <strong class="incomplete-title">本次补测通过 · 整机尚未闭环</strong>
            <span>仍有 {{ chain?.untested ?? 0 }} 项从未执行，不能判定整机合格</span>
          </template>
          <template v-else-if="partialBannerKind === 'partial-fail'">
            <strong class="verdict">不合格 <small>FAIL</small></strong>
            <span>局部补测未通过：{{ firstFailure ? `${firstFailure.name}：${firstFailure.message || "判定失败"}` : (chain?.failed ? `当前仍有 ${chain.failed} 项不合格` : "请查看下方失败项") }}</span>
          </template>
          <template v-else-if="resultState === 'idle'">
            <strong>等待扫码</strong>
            <span>{{ currentScript ? `当前流程：${currentScript.name}（v${currentScript.version}）` : "该产品在当前工站下没有绑定的测试流程" }}</span>
          </template>
          <template v-else-if="resultState === 'running'">
            <strong>测试中 <small>{{ run?.sn }}</small></strong>
            <span v-if="stopping">正在立即停止设备指令并执行收尾清理…</span>
            <span v-else>正在执行：{{ currentItem?.name || "准备中" }}<template v-if="currentStepProgress"> · {{ currentStepProgress.label }} {{ currentStepProgress.percent }}%</template> · 已用时 {{ runDuration }}</span>
          </template>
          <template v-else-if="resultState === 'pass'">
            <strong class="verdict">合格 <small>PASS</small></strong>
            <span>{{ run?.sn }} · 用时 {{ runDuration }} · MES {{ run?.report_id ? mesStatusText(run.mes_status) : "报告生成中" }}</span>
          </template>
          <template v-else-if="resultState === 'fail'">
            <strong class="verdict">不合格 <small>FAIL</small></strong>
            <span>{{ run?.sn }} · {{ firstFailure ? `${firstFailure.name}：${firstFailure.message}` : "请查看下方失败项" }}</span>
          </template>
          <template v-else-if="resultState === 'ready'">
            <strong>已绑定 <small>{{ scan?.sn }}</small></strong>
            <span>{{ scan?.attempt && scan?.max_attempts ? `第 ${scan.attempt}/${scan.max_attempts} 次 · ` : "" }}可以开始测试{{ autoStart ? "（扫码即测已开启）" : "" }}</span>
          </template>
          <template v-else>
            <strong>不能开始测试 <small>{{ scan?.sn }}</small></strong>
            <span>{{ scanFeedback.message }}</span>
          </template>
        </div>
        <div class="banner-actions">
          <template v-if="partialBannerKind === 'partial-running'">
            <button class="btn btn-danger btn-small" type="button" :disabled="stopping" @click="stopTest">
              {{ stopping ? "正在停止…" : "停止补测" }}
            </button>
          </template>
          <template v-else-if="partialBannerKind === 'partial-pass'">
            <button type="button" class="btn btn-primary btn-small" @click="openChainRecords">补测记录 ({{ chain?.partial_count || 0 }})</button>
            <button type="button" class="btn btn-secondary btn-small" @click="run?.report_id ? openReport(run.report_id) : openChainRecords()">查看闭环报告</button>
            <button type="button" class="btn btn-secondary btn-small" @click="resetConsole">下一台</button>
          </template>
          <template v-else-if="partialBannerKind === 'partial-incomplete'">
            <button type="button" class="btn btn-primary btn-small" @click="openPartialModal('from', untestedTargetItemId)">从未测首项继续（第 {{ untestedSeqLabel }} 项 · {{ untestedFromCount }} 项）</button>
            <button type="button" class="btn btn-secondary btn-small" @click="openChainRecords">补测记录</button>
            <button type="button" class="btn btn-secondary btn-small" @click="resetConsole">下一台</button>
          </template>
          <template v-else-if="partialBannerKind === 'partial-fail'">
            <button type="button" class="btn btn-primary btn-small" @click="openPartialFromFocus">从当前项继续（第 {{ focusSeqLabel }} 项起 · {{ focusFromCount }} 项）</button>
            <button type="button" class="btn btn-secondary btn-small" @click="openChainRecords">补测记录</button>
            <button v-if="rootReportId || run?.report_id" type="button" class="btn btn-secondary btn-small" @click="openReport(rootReportId || run!.report_id!)">查看原报告</button>
            <button type="button" class="btn btn-secondary btn-small" @click="resetConsole">下一台</button>
          </template>
          <template v-else>
            <button v-if="running" class="btn btn-danger btn-small" type="button" :disabled="stopping" @click="stopTest">
              {{ stopping ? "正在停止…" : "停止测试" }}
            </button>
            <button v-if="canPartialRetest" class="btn btn-primary btn-small" type="button" @click="openPartialFromFocus">从当前项继续（第 {{ focusSeqLabel }} 项起 · {{ focusFromCount }} 项）</button>
            <button v-if="scanFeedback.reportId" class="btn btn-secondary btn-small" type="button" @click="openReport(scanFeedback.reportId!)">查看报告</button>
            <button v-if="resultState === 'pass' || resultState === 'fail'" class="btn btn-secondary btn-small" type="button" @click="resetConsole">下一台</button>
          </template>
        </div>
      </div>

      <!-- 扫码 + 开始：同一排，光标始终在扫码框 -->
      <form v-if="!running" class="scan-row" @submit.prevent="scanSn">
        <label class="sr-only" for="sn-input">产品序列号（SN）</label>
        <span class="scan-icon" aria-hidden="true"><NavIcon name="scan" /></span>
        <input
          id="sn-input"
          ref="snInput"
          v-model="sn"
          @input="editSn"
          class="sn-input"
          autocomplete="off"
          spellcheck="false"
          placeholder="扫描或输入 SN，按 Enter 确认"
          maxlength="128"
          :disabled="pickersDisabled"
        >
        <button
          class="btn btn-primary btn-large start-button"
          type="button"
          :disabled="!scan?.can_start || running || starting"
          @click="startTest"
        >
          <span>开始测试</span><kbd>F2</kbd>
        </button>
        <button class="btn btn-ghost" type="button" :disabled="pickersDisabled" title="清空当前结果，换下一台" @click="resetConsole">清空</button>
        <!-- 隐形的提交按钮：保证在 SN 框里按 Enter 一定触发扫码预检 -->
        <button type="submit" tabindex="-1" aria-hidden="true" style="position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)">绑定 SN</button>
      </form>
      <p v-if="!running && scanFeedback.message" class="scan-feedback" :class="scanFeedback.kind">
        {{ scanFeedback.message }}
        <button v-if="scanFeedback.reportId && resultState !== 'pass' && resultState !== 'fail'" class="text-button" type="button" @click="openReport(scanFeedback.reportId!)">查看已有报告</button>
      </p>

      <div v-if="canPartialRetest" class="focus-toolbar">
        <div class="focus-toolbar-text">
          <strong>当前项：第 {{ focusSeqLabel }} 项「{{ focusItem?.name || "—" }}」</strong>
          <small>点击任意行切换目标，不随自动滚动改变</small>
        </div>
        <div class="focus-toolbar-actions">
          <button
            type="button"
            class="btn btn-secondary btn-small"
            :disabled="!focusItem || focusItem.status === 'SKIP'"
            :title="focusItem?.status === 'SKIP' ? '流程已屏蔽项不参与补测' : ''"
            @click="openPartialOnlyFocus"
          >只测当前项</button>
          <button type="button" class="btn btn-primary btn-small" :disabled="!focusItem" @click="openPartialFromFocus">从当前项往后测</button>
        </div>
      </div>

      <!-- 测试项明细：光标跟着正在执行的测试项走，列表自动滚到它 -->
      <div class="table-head">
        <div :title="run?.id">
          <h3>测试项目</h3>
          <span class="mono">{{ run ? `${run.sn} · ${run.station} · ${run.operator}` : (scan ? `${scan.sn} · 已绑定当前流程` : "等待扫描产品") }}</span>
        </div>
        <div class="table-head-side">
          <span v-if="failedCount" class="item-total fail-total">失败 {{ failedCount }}</span>
          <span class="item-total">共 {{ tableItems.length }} 项</span>
          <span v-if="running" class="follow-state" :class="{ paused: !following }"><i />{{ following ? "跟随当前项" : "跟随已暂停" }}</span>
          <!-- 手动滚动明细表会暂停跟随（不跟人抢滚动条），点这里回到光标所在行并恢复 -->
          <button v-if="!following && cursorIndex >= 0" class="text-button" type="button" @click="resume">{{ running ? "回到当前项" : "定位到失败项" }}</button>
          <StatusBadge :status="overallBadge" />
        </div>
      </div>
      <div class="progress-track"><i :style="{ width: `${progress}%` }" :class="{ failed: run?.status === 'FAIL' }" /></div>
      <!-- 测试项明细：运行中固定高度（底部报告栏不随行数跳动），光标跟随当前项，可自由滚动 -->
      <div
        ref="tableWrap"
        class="table-wrap test-table-wrap"
        :style="running ? { height: `${tableMaxHeight}px` } : { maxHeight: `${tableMaxHeight}px` }"
        @scroll.passive="onScroll"
        @wheel.passive="onWheel"
        @touchmove.passive="onTouchMove"
        @pointerdown="onPointerDown"
      >
        <table class="data-table test-table">
          <thead><tr><th>#</th><th>测试项</th><th>实测值</th><th>判定条件</th><th>耗时</th><th>结果</th><th v-if="canPartialRetest">操作</th></tr></thead>
          <tbody>
            <tr
              v-for="(item, index) in tableItems"
              :key="`${rowIdentity(item)}-${index}`"
              :data-test-item-index="index"
              :class="[`row-${(item.status || 'PENDING').toLowerCase()}`, { 'row-current': index === cursorIndex, 'row-focused': Boolean(focusItemId) && rowIdentity(item) === focusItemId, 'row-out-of-scope': isRowOutOfScope(item) }]"
              @click="onRowClick($event, item)"
            >
              <td class="num">{{ String(index + 1).padStart(2, "0") }}</td>
              <td>
                {{ item.name }}
                <span v-if="focusItemId && rowIdentity(item) === focusItemId" class="focus-pill">当前项</span>
                <button
                  v-if="itemChartsOf(item).length"
                  type="button"
                  class="lead-chart-btn"
                  title="查看配置的变量曲线折线图"
                  @click.stop="openItemCharts(item)"
                ><NavIcon name="chart" /><span>曲线</span></button>
                <span v-if="isRowOutOfScope(item)" class="out-of-scope-note">本次范围外 · 保留原结果</span>
                <!-- 长操作进行中：进度条 + 阶段说明（执行器把进度写在 message 里，形如「机器升级 45%：…」） -->
                <span v-if="runningProgress(item)" class="item-progress">
                  <span class="item-progress-track" role="progressbar" aria-label="当前测试项进度" :aria-valuenow="runningProgress(item)!.percent" aria-valuemin="0" aria-valuemax="100"><i :style="{ width: `${runningProgress(item)!.percent}%` }" /></span>
                  <span class="item-progress-text" :title="`${runningProgress(item)!.label} ${runningProgress(item)!.percent}% · ${runningProgress(item)!.detail}`">{{ runningProgress(item)!.label }} {{ runningProgress(item)!.percent }}% · {{ runningProgress(item)!.detail }}</span>
                </span>
                <span v-else-if="item.message && !['测试通过', '正在测试'].includes(item.message)" class="item-message" :class="{ 'skip-message': item.status === 'SKIP', 'pending-message': item.status === 'PENDING' }">{{ item.message }}</span>
                <details v-if="visibleItemPrints(item.prints).length" class="item-prints" @click.stop>
                  <summary class="text-button">打印（{{ visibleItemPrints(item.prints).length }} 条）</summary>
                  <pre>{{ visibleItemPrints(item.prints).map((entry) => `${entry.label} = ${entry.value}`).join("\n") }}</pre>
                </details>
              </td>
              <td class="mono" style="white-space: normal; word-break: break-word" :title="formatReportActual(item.actual)">{{ formatReportActual(item.actual) }}</td>
              <td style="white-space: normal; word-break: break-word">{{ formatItemExpected(item) || "—" }}</td>
              <td class="num">{{ ["PENDING", "SKIP"].includes(item.status) ? "—" : formatDuration(item.duration_ms) }}</td>
              <td class="result-cell">
                <StatusBadge :status="item.status" />
                <small v-if="partialSourceLabel(item)" class="partial-source-note">{{ partialSourceLabel(item) }}</small>
              </td>
              <td v-if="canPartialRetest" class="row-action-cell" @click.stop>
                <div class="row-action-btns">
                  <button
                    type="button"
                    class="btn btn-secondary btn-small"
                    :disabled="item.status === 'SKIP'"
                    :title="item.status === 'SKIP' ? '流程已屏蔽项不参与补测' : '从该项往后补测'"
                    @click.stop="openPartialModal('from', rowIdentity(item))"
                  >往后测</button>
                  <button
                    type="button"
                    class="btn btn-secondary btn-small"
                    :disabled="item.status === 'SKIP'"
                    :title="item.status === 'SKIP' ? '流程已屏蔽项不参与补测' : '只补测这一项'"
                    @click.stop="openPartialModal('only', rowIdentity(item))"
                  >只测此项</button>
                </div>
              </td>
            </tr>
            <tr v-if="!tableItems.length"><td :colspan="canPartialRetest ? 7 : 6" class="empty-row">请选择测试流程</td></tr>
          </tbody>
        </table>
      </div>
    </article>

    <details class="bottom-details">
      <summary><strong>测试辅助信息</strong><span>最近测试报告 · 失败项排行</span><small>点击展开 / 收起</small></summary>
      <div class="bottom-grid">
      <!-- 最近测试报告：点击直接打开报告详情弹窗 -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">TRACEABILITY</span><h2>最近测试报告</h2></div>
          <RouterLink class="text-button" to="/reports">查看全部报告 →</RouterLink>
        </div>
        <div class="recent-list">
          <button
            v-for="report in (dashboard?.recent_reports || []).slice(0, 6)"
            :key="report.id"
            class="recent-item"
            :class="report.status.toLowerCase()"
            type="button"
            @click="openReport(report.id)"
          >
            <span class="chip-dot" aria-hidden="true" />
            <strong class="mono">{{ report.sn }}</strong>
            <span>{{ report.product_model }}</span>
            <small>{{ formatTime(report.finished_at) }}</small>
            <em>{{ report.status === "PASS" ? "合格" : "不合格" }}</em>
          </button>
          <p v-if="!dashboard?.recent_reports?.length" class="recent-empty">暂无报告，扫描 SN 开始第一台产品测试</p>
        </div>
      </article>

      <!-- 失败项排行：最近 7 天哪些测试项失败得最多，分析质量问题时先看这里 -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">TOP FAILURES</span><h2>失败项排行 · 近 {{ dashboard?.fail_ranking_days || 7 }} 天</h2></div>
          <RouterLink class="text-button" to="/reports?status=FAIL">查失败报告 →</RouterLink>
        </div>
        <ol v-if="dashboard?.fail_ranking?.length" class="ranking">
          <li v-for="(entry, index) in dashboard.fail_ranking" :key="entry.name">
            <span class="rank num">{{ index + 1 }}</span>
            <div class="rank-body">
              <div class="rank-line"><strong>{{ entry.name }}</strong><b class="num">{{ entry.count }} 次</b></div>
              <div class="rank-bar"><i :style="{ width: `${(entry.count / (dashboard.fail_ranking?.[0]?.count || 1)) * 100}%` }" /></div>
              <small v-if="entry.products.length">{{ entry.products.join("、") }}</small>
            </div>
          </li>
        </ol>
        <p v-else class="recent-empty">这段时间没有失败记录</p>
      </article>
      </div>
    </details>
    <!-- 流程里的人工确认/人工输入动作：运行停在这类动作上时弹窗等员工操作（必须操作才继续） -->
    <InteractionModal :run="run" @done="refreshRun" />
    <!-- 流程里的摄像头实时画面动作：运行停在这类动作上时弹窗显示设备摄像头实时画面 -->
    <CameraLiveModal :run="run" @done="refreshRun" />
    <!-- 通用测试项曲线弹窗（节点 charts 配置驱动） -->
    <ItemChartModal
      :open="!!chartModalState"
      :title="chartModalState?.title"
      :charts="chartModalState?.charts || []"
      @close="chartModalState = null"
    />
    <PartialRetestModal
      :open="partialModalOpen"
      :run="run"
      :initial-mode="partialModalMode"
      :initial-item-id="partialModalItemId"
      :target-options="partialTargetOptions"
      @close="partialModalOpen = false"
      @started="onPartialStarted"
    />
    <ChainRecordsModal
      :open="chainModalOpen"
      :run-id="chainModalRunId"
      :current-run-id="run?.id"
      @close="chainModalOpen = false"
    />
  </div>
</template>

<style scoped>
/* 顶部统计只保留一行小卡片，主要首屏空间留给测试流程明细 */
.page-toolbar { align-items: center; margin-bottom: 12px; }
.page-toolbar .stat-strip { gap: 8px; flex-wrap: nowrap; }
.page-toolbar .stat {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 0;
  min-width: 82px;
  padding: 5px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface);
  color: var(--text-3);
  font-size: 11px;
}
.page-toolbar .stat b { font-size: 19px; line-height: 1.15; }

.run-context { display: flex; align-items: center; gap: 12px; min-height: 38px; padding: 6px 14px; border-bottom: 1px solid var(--border); color: var(--text-3); font-size: 12px; }
.run-context strong { color: var(--text); font-size: 12.5px; }
.run-context-label { padding: 1px 7px; border-radius: 5px; background: var(--running-soft); color: var(--running); font-size: 10.5px; font-weight: 700; white-space: nowrap; }
.run-flow { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; text-align: right; color: var(--text-2); }
.console.testing .result-banner { min-height: 40px; margin: 0; padding: 5px 14px; gap: 10px; border: 0; border-bottom: 1px solid color-mix(in srgb, var(--running) 40%, transparent); border-radius: 0; }
.console.testing .banner-icon { width: 28px; height: 28px; border-radius: 7px; }
.console.testing .banner-icon svg { width: 16px; height: 16px; }
.console.testing .banner-text { display: flex; align-items: center; gap: 12px; }
.console.testing .banner-text strong { flex: none; font-size: 13px; }
.console.testing .banner-text strong small { font-size: 12px; }
.console.testing .banner-text span { margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.console.testing .table-head { padding: 8px 14px 5px; }
.follow-state { display: inline-flex; align-items: center; gap: 5px; margin-left: 0 !important; color: var(--running) !important; font-size: 11px !important; white-space: nowrap; }
.item-total.fail-total { color: var(--fail) !important; border-color: color-mix(in srgb, var(--fail) 45%, transparent); }
.follow-state i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.follow-state.paused { color: var(--warning) !important; }

/* 结果横幅 + 扫码排之间留白；三级索引一行排开 */
.pickers { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; padding: 10px 14px; }
.pickers .field { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: center; gap: 8px; }
.pickers .field > label { white-space: nowrap; }
.pickers .field > small { display: none; }
/* 一个工站绑定多个流程：标签带“N 选 1”计数、下拉带提示描边，扫码前确认选对了 */
.flow-pick label { display: flex; align-items: center; gap: 8px; }
.flow-count { padding: 1px 7px; border-radius: 999px; color: var(--warning); background: var(--warning-soft); font-size: 10.5px; font-weight: 700; }
.flow-pick-multi select { border-color: color-mix(in srgb, var(--warning) 55%, transparent); }

/* 结果横幅：状态决定底色与图标；合格/不合格时左侧大字 */
.result-banner {
  display: flex;
  align-items: center;
  gap: 14px;
  min-height: 44px;
  margin: 0 14px 8px;
  padding: 6px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface-2);
}
.banner-icon {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 7px;
  background: var(--surface-3);
  color: var(--text-3);
  flex: none;
}
.banner-icon svg { width: 18px; height: 18px; }
.banner-text { flex: 1; min-width: 0; }
.banner-text strong { display: block; font-size: 14px; font-weight: 600; line-height: 1.3; }
.banner-text strong small { margin-left: 8px; font-family: var(--mono); font-size: 14px; font-weight: 600; opacity: .85; }
.banner-text span { display: block; margin-top: 2px; color: var(--text-2); font-size: 12px; line-height: 1.4; overflow-wrap: anywhere; }
.result-banner.idle .banner-text span { display: none; }
.result-banner.pass, .result-banner.fail { min-height: 68px; }
.banner-text .verdict { font-size: 28px; font-weight: 700; letter-spacing: 3px; line-height: 1.1; }
.banner-text .verdict small { font-size: 16px; letter-spacing: 2px; }
.banner-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; flex: none; }

.result-banner.ready { background: var(--running-soft); border-color: color-mix(in srgb, var(--running) 40%, transparent); }
.result-banner.ready .banner-icon { background: color-mix(in srgb, var(--running) 18%, transparent); color: var(--running); }
.result-banner.running { background: var(--running-soft); border-color: color-mix(in srgb, var(--running) 55%, transparent); }
.result-banner.running .banner-icon { background: color-mix(in srgb, var(--running) 20%, transparent); color: var(--running); animation: pulse 1.2s ease-in-out infinite; }
.result-banner.pass { background: var(--pass-soft); border-color: color-mix(in srgb, var(--pass) 55%, transparent); }
.result-banner.pass .verdict { color: var(--pass); }
.result-banner.pass .banner-icon { background: color-mix(in srgb, var(--pass) 18%, transparent); color: var(--pass); }
.result-banner.fail { background: var(--fail-soft); border-color: color-mix(in srgb, var(--fail) 55%, transparent); }
.result-banner.fail .verdict { color: var(--fail); }
.result-banner.fail .banner-icon { background: color-mix(in srgb, var(--fail) 18%, transparent); color: var(--fail); }
.result-banner.blocked, .result-banner.incomplete { background: var(--warning-soft); border-color: color-mix(in srgb, var(--warning) 55%, transparent); }
.result-banner.blocked .banner-icon, .result-banner.incomplete .banner-icon { background: color-mix(in srgb, var(--warning) 18%, transparent); color: var(--warning); }
.result-banner.incomplete { min-height: 68px; }
.banner-text .incomplete-title { color: var(--warning); font-size: 22px; font-weight: 700; letter-spacing: 1px; }
@keyframes pulse { 50% { opacity: .45; } }

/* 扫码排：图标 + SN 输入框 + 开始（主操作）+ 清空 */
.scan-row { display: flex; align-items: stretch; gap: 8px; padding: 0 14px 8px; }
.scan-icon {
  display: grid;
  place-items: center;
  width: 40px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--surface-2);
  color: var(--text-3);
  flex: none;
}
.scan-row:focus-within .scan-icon { border-color: var(--primary); color: var(--primary); }
.scan-icon svg { width: 20px; height: 20px; }
.sn-input {
  flex: 1;
  min-width: 0;
  height: 42px;
  padding: 0 14px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--input-bg);
  color: var(--text);
  font: 600 17px var(--mono);
  letter-spacing: .5px;
  outline: none;
  transition: border-color .15s, box-shadow .15s;
}
.sn-input:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }
.sn-input::placeholder { font: 400 14px var(--font-sans); letter-spacing: 0; }
.start-button { height: 42px; padding: 0 18px; flex: none; }
.scan-row .btn-ghost { flex: none; }
.scan-feedback { min-height: 16px; margin: 5px 18px 0; font-size: 12.5px; color: var(--text-3); }
.scan-feedback.success { color: var(--text-2); }
.scan-feedback.error { color: var(--fail); }
.scan-feedback .text-button { margin-left: 8px; }

.item-total { flex: none; padding: 1px 7px; border: 1px solid var(--border); border-radius: 999px; color: var(--text-2) !important; font-size: 10.5px !important; white-space: nowrap; }

/* 测试项明细：序号 / 名称 / 实测值 / 判定条件 / 耗时 / 结果 */
.test-table { min-width: 560px; }
.table-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 12px; padding: 8px 14px 5px; }
.table-head > div:first-child { display: flex; align-items: center; gap: 8px; min-width: 0; }
.table-head h3 { font-size: 14px; font-weight: 600; flex: none; }
.table-head span { margin-left: 0; color: var(--text-3); font-size: 11.5px; }
/* 右侧：「回到当前项」+ 整体状态；徽标自己的左边距在这里由 gap 管 */
.table-head-side { display: flex; align-items: center; gap: 10px; flex: none; }
.table-head-side .badge { margin-left: 0; }
.progress-track { height: 4px; margin: 0 14px 6px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
.progress-track i { display: block; height: 100%; background: var(--primary); border-radius: 2px; transition: width .3s; }
.progress-track i.failed { background: var(--fail); }
.test-table-wrap { max-height: 900px; overflow-y: auto; }
.test-table { border-collapse: separate; border-spacing: 0; }
.test-table td { font-size: 13px; }
/* 表头吸顶：列表跟着光标滚到后面几项时列名还在。吸顶要用 separate——collapse 模式下边框不跟着表头走 */
.test-table thead th { position: sticky; top: 0; z-index: 1; }
.test-table td:nth-child(3) { max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.item-message { display: block; margin-top: 2px; color: var(--fail); font-size: 12px; }
.item-message.skip-message { color: var(--warning); }
.item-message.pending-message { color: var(--text-2); }
.out-of-scope-note { display: block; margin-top: 3px; color: var(--text-2); font-size: 11.5px; }
.partial-source-note { display: block; margin-top: 3px; color: var(--running); font-size: 11px; white-space: nowrap; }
.result-cell .badge { margin-left: 0; }
.test-table tbody tr.row-out-of-scope { opacity: .55; }
.test-table tbody tr.row-out-of-scope.row-focused { opacity: .85; }

.focus-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 14px;
  margin: 0 14px 6px;
  padding: 8px 12px;
  border: 1px solid color-mix(in srgb, var(--primary) 35%, var(--border));
  border-radius: 8px;
  background: color-mix(in srgb, var(--primary) 7%, var(--surface));
}
.focus-toolbar-text { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 12px; min-width: 0; }
.focus-toolbar-text strong { font-size: 13px; color: var(--text); }
.focus-toolbar-text small { color: var(--text-3); font-size: 11.5px; }
.focus-toolbar-actions { display: flex; gap: 8px; flex: none; }
.focus-pill {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--primary) 20%, transparent);
  color: var(--primary);
  font-size: 10.5px;
  font-weight: 700;
  vertical-align: middle;
}
.row-action-btns { display: flex; flex-wrap: nowrap; gap: 5px; white-space: nowrap; }
.row-action-btns .btn-small { padding-left: 8px; padding-right: 8px; }
.item-progress { display: block; max-width: 600px; margin-top: 4px; }
.item-progress-track { display: block; height: 3px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
.item-progress-track i { display: block; height: 100%; background: var(--primary); border-radius: 2px; transition: width .25s; }
.item-progress-text { display: block; margin-top: 2px; color: var(--text-3); font-size: 12px; line-height: 1.3; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* “打印变量”动作的输出：默认收起，点开看每条“显示名 = 值” */
.item-prints pre { max-height: 160px; overflow: auto; margin: 6px 0 2px; padding: 6px 8px; background: var(--surface-3); border-radius: 6px; font: 12px/1.5 var(--mono); white-space: pre-wrap; word-break: break-all; }
.lead-chart-btn { display: inline-flex; align-items: center; gap: 3px; margin-left: 6px; padding: 1px 7px; border: 1px solid rgba(34, 197, 94, .45); border-radius: 5px; background: rgba(34, 197, 94, .1); color: #22c55e; font-size: 11px; line-height: 1.5; cursor: pointer; vertical-align: middle; }
.lead-chart-btn:hover { background: rgba(34, 197, 94, .2); }
.lead-chart-btn :deep(svg) { width: 13px; height: 13px; }
/* 测试项行底色：结果语义色的淡淡一层 */
.row-pass { background: color-mix(in srgb, var(--pass) 7%, transparent); }
.row-skip { background: color-mix(in srgb, var(--warning) 6%, transparent); }
.row-fail { background: color-mix(in srgb, var(--fail) 8%, transparent); }
/* 正在执行的测试项（并行分支里可能同时有几行）：蓝色比别的结果色深一档，鼠标扫过也不被 hover 底色盖掉 */
.test-table tbody tr.row-running { background: color-mix(in srgb, var(--running) 16%, transparent); }
/* 光标：正在执行的测试项（两项之间是下一项）行首一个箭头、名字加粗 */
.test-table td:first-child { position: relative; }
.test-table tbody tr.row-current { background: color-mix(in srgb, var(--running) 16%, transparent); }
.test-table tbody tr.row-current td:first-child::before {
  content: "";
  position: absolute;
  left: 4px;
  top: 50%;
  width: 7px;
  height: 9px;
  margin-top: -4.5px;
  background: var(--running);
  clip-path: polygon(0 0, 100% 50%, 0 100%);
}
.test-table tbody tr.row-current td:nth-child(2) { font-weight: 600; }
/* 测完不合格：光标停在第一条失败项上，箭头与底色换成红色 */
.test-table tbody tr.row-current.row-fail { background: color-mix(in srgb, var(--fail) 12%, transparent); }
.test-table tbody tr.row-current.row-fail td:first-child::before { background: var(--fail); }
/* 操作员选定的补测焦点：左侧竖条高亮，与自动滚动光标 row-current 区分 */
.test-table tbody tr.row-focused { box-shadow: inset 3px 0 0 var(--primary); }
.test-table tbody tr.row-focused.row-fail { box-shadow: inset 3px 0 0 var(--primary); }

/* 底部辅助信息默认折叠，需要查报告或失败统计时再展开 */
/* 页面纵向 flex：撑满 main-content，「测试辅助信息」不足一屏时也贴到页面最底 */
/* 软件更新横幅（操作员自助更新） */
.update-banner {
  display: flex; align-items: center; gap: 10px;
  margin-bottom: 12px; padding: 9px 14px;
  border: 1px solid rgba(63, 210, 127, .35); border-radius: var(--radius-lg);
  background: rgba(63, 210, 127, .08); color: #6ee7b7; font-size: 12.5px;
}
.update-banner .ub-ico { flex: none; font-size: 15px; }
.update-banner .ub-text { flex: 1; min-width: 0; line-height: 1.5; }
.update-banner .ub-text small { display: block; color: var(--text-3); }

.production-page { flex: 1; display: flex; flex-direction: column; }
.bottom-details { margin-top: auto; position: sticky; bottom: 0; z-index: 20; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface); box-shadow: 0 -6px 18px rgba(0, 0, 0, .35); }
.bottom-details > summary { display: flex; align-items: center; gap: 10px; min-height: 42px; padding: 8px 14px; cursor: pointer; color: var(--text-2); list-style: none; }
.bottom-details > summary::-webkit-details-marker { display: none; }
.bottom-details > summary::before { content: ""; width: 7px; height: 7px; border-right: 1.5px solid var(--text-3); border-bottom: 1.5px solid var(--text-3); transform: rotate(-45deg); transition: transform .12s; }
.bottom-details[open] > summary::before { transform: rotate(45deg); }
.bottom-details > summary strong { color: var(--text); font-size: 13px; }
.bottom-details > summary span { color: var(--text-3); font-size: 12px; }
.bottom-details > summary small { margin-left: auto; color: var(--text-3); font-size: 11px; }
.bottom-details[open] > summary { border-bottom: 1px solid var(--border); }
.bottom-details .bottom-grid { margin-top: 0; padding: 12px; }

/* 底部两栏：最近报告 + 失败项排行 */
.bottom-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr); gap: 16px; margin-top: 16px; align-items: start; }
.recent-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px; padding: 14px 18px; }
.recent-item {
  display: grid;
  grid-template-columns: auto auto 1fr;
  align-items: center;
  gap: 4px 8px;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface-2);
  text-align: left;
  font-size: 13px;
  transition: border-color .12s, background .12s;
}
.recent-item:hover { border-color: var(--border-strong); background: var(--surface-3); }
.recent-item .chip-dot { width: 7px; height: 7px; border-radius: 50%; grid-row: span 2; align-self: center; }
.recent-item.pass .chip-dot { background: var(--pass); }
.recent-item.fail .chip-dot { background: var(--fail); }
.recent-item strong { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.recent-item em { font-style: normal; font-weight: 600; }
.recent-item.pass em { color: var(--pass); }
.recent-item.fail em { color: var(--fail); }
.recent-item span { grid-column: 2; color: var(--text-2); }
.recent-item small { grid-column: 2; color: var(--text-3); font-size: 12px; }
.recent-empty { padding: 6px 2px; color: var(--text-3); font-size: 13px; }
.ranking { margin: 0; padding: 10px 18px 14px; list-style: none; }
.ranking li { display: flex; gap: 12px; padding: 9px 0; border-bottom: 1px solid var(--border); }
.ranking li:last-child { border-bottom: 0; }
.rank { display: grid; place-items: center; width: 22px; height: 22px; border-radius: 6px; background: var(--surface-3); color: var(--text-2); font-size: 12px; font-weight: 700; flex: none; }
.ranking li:first-child .rank { background: var(--fail-soft); color: var(--fail); }
.rank-body { flex: 1; min-width: 0; }
.rank-line { display: flex; justify-content: space-between; gap: 10px; font-size: 13px; }
.rank-line b { color: var(--text-2); font-weight: 600; }
.rank-bar { height: 4px; margin: 6px 0 4px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
.rank-bar i { display: block; height: 100%; background: var(--fail); border-radius: 2px; opacity: .75; }
.rank-body small { color: var(--text-3); font-size: 12px; }

.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }

/* 窄屏：底部两栏堆叠，索引选择器竖排 */
@media (max-width: 1100px) {
  .bottom-grid { grid-template-columns: 1fr; }
}
@media (max-width: 760px) {
  .pickers { grid-template-columns: 1fr; }
  .banner-text .verdict { font-size: 24px; letter-spacing: 2px; }
  .result-banner { flex-wrap: wrap; }
  .banner-actions { width: 100%; justify-content: flex-end; }
}
@media (max-width: 600px) {
  .page-toolbar .stat-strip { flex-wrap: wrap; }
  .page-toolbar .stat { flex: 1 1 70px; min-width: 70px; }
  .pickers .field { grid-template-columns: 76px minmax(0, 1fr); }
  .scan-row { flex-wrap: nowrap; }
  .scan-icon { display: none; }
  .sn-input { flex: 1 1 120px; }
  .start-button { flex: none; padding: 0 12px; }
}
@media (max-width: 400px) {
  .scan-row { flex-wrap: wrap; }
  .sn-input { flex: 1 1 100%; }
}
</style>
