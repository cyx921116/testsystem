<script setup lang="ts">
/**
 * 流程编排（主服务端控制台）：复用终端的流程编排页，上面加一条发布条。
 * 编辑器里改完先「保存草稿」（只存到服务端，不升版本、终端看不到）；发布条上「发布并下发」才升版本，
 * 几秒内推到各终端。发布条同时显示：流程库概况、当前流程的草稿 / 发布状态、下发到哪几台终端了。
 * 起草期间正式版本被别人更新过时，发布前弹出对比，由发布人决定覆盖还是放弃草稿。
 * 云端汇总是只读的：按站点查看各厂已发布的流程。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { ApiError, api } from "../../lib/api";
import { askChangeNote } from "../../lib/changeNote";
import { downloadText, fileTimestamp } from "../../lib/format";
import { draftStampOf, draftTokenFromError, overwriteFailureMessage, overwriteWithRebase } from "../../lib/flowChangeState";
import type { ScriptInfo } from "../../lib/types";
import { confirmDialog } from "../../stores/confirm";
import { data, loadScripts } from "../../stores/data";
import { hubMode } from "../../stores/hubMode";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import ScriptImportModal from "../../components/ScriptImportModal.vue";
import ScriptsPage from "../../pages/ScriptsPage.vue";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";
import ScriptLibraryTable from "../components/ScriptLibraryTable.vue";
import { usePolling } from "../composables/usePolling";
import { clip, fmtAgo, fmtTime } from "../format";
import { hubConsole, setSite } from "../stores/console";
import type { Distribution } from "../types";

const readonly = computed(() => hubMode.cloud);
const siteName = computed(() => hubConsole.sites.find((item) => item.code === hubConsole.site)?.name || hubConsole.site);

/** 编辑器当前打开的流程（列表摘要）；新建还没保存的流程不在列表里 */
const current = computed(() => (hubMode.flowId === null ? null : data.scripts.find((item) => item.id === hubMode.flowId) ?? null));

const library = computed(() => ({
  total: data.scripts.length,
  enabled: data.scripts.filter((item) => item.enabled).length,
  pending: data.scripts.filter((item) => item.has_draft).length,
  unpublished: data.scripts.filter((item) => item.published === false).length,
}));

// ---------- 库视图 / 编辑器视图 ----------
// 库视图（表格化管理）与编辑器视图在同一页切换：编辑器保持挂载，来回切换不丢未保存的草稿。

const view = ref<"library" | "editor">("library");
const importOpen = ref(false);
const exportAllBusy = ref(false);

/** 表格里点「编辑」：有未保存修改时先确认（编辑器保持挂载其实丢不了，但切到别人的流程还是问一声）。 */
async function openFromLibrary(script: ScriptInfo) {
  if (hubMode.flowDirty && hubMode.flowId !== script.id) {
    const ok = await confirmDialog({
      title: "切换到别的流程？",
      message: `编辑器里有未保存的草稿修改。\n\n打开「${script.name}」后这些修改仍在编辑器里保留，但会被标记为未保存状态，注意别把 A 的内容存进 B。`,
      confirmLabel: "打开",
    });
    if (!ok) return;
  }
  hubMode.flowId = script.id;
  view.value = "editor";
}

function backToLibrary() {
  view.value = "library";
}

/** 新建流程：清空为一份空白草稿（v2），产品/工站/名称在编辑器头栏里填，保存后进入脚本库。 */
async function newFlow() {
  if (hubMode.flowDirty) {
    const ok = await confirmDialog({
      title: "放弃当前未保存的修改？",
      message: "编辑器里有未保存的草稿修改，新建流程会丢弃它们。\n此操作不可撤销。",
      confirmLabel: "放弃并新建",
      danger: true,
    });
    if (!ok) return;
  }
  hubMode.flowId = null;
  hubMode.flowReload += 1;
  view.value = "editor";
}

/** 导出全部启用中的流程为一个 JSON 文件（整体备份 / 搬到另一台机器）。 */
async function exportAllScripts() {
  const count = data.scripts.filter((script) => script.enabled).length;
  if (!count) {
    toast("流程库里没有启用中的流程", "error");
    return;
  }
  exportAllBusy.value = true;
  try {
    const scripts = (await api<ScriptInfo[]>("/api/scripts?include=definition")).filter((script) => script.enabled);
    const bundle = {
      format: "testsystem-flows",
      exported_at: new Date().toISOString(),
      scripts: scripts.map((script) => script.definition),
    };
    downloadText(`testsystem-flows-${fileTimestamp()}.json`, JSON.stringify(bundle, null, 2));
    toast(`已导出 ${scripts.length} 个流程`, "success");
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    exportAllBusy.value = false;
  }
}

/** 上传弹窗导入单个流程成功：打开进编辑器继续完善。 */
async function onImported(script: ScriptInfo) {
  importOpen.value = false;
  try {
    await loadScripts();
  } catch (failure) {
    toast((failure as Error).message, "error");
    return;
  }
  hubMode.flowId = script.id;
  view.value = "editor";
}

/** 批量导入 / 上传后刷新流程库摘要（留在库视图里看结果）。 */
async function onLibraryChanged() {
  try {
    await loadScripts();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

type Tone = "ok" | "warn" | "fail" | "muted";
const TONE_COLOR: Record<Tone, string> = { ok: "var(--pass)", warn: "var(--warning)", fail: "var(--fail)", muted: "var(--text-4)" };

/** 发布条上的状态：先说能不能发布，再说这份流程现在是什么状态 */
const state = computed<{ text: string; hint: string; tone: Tone }>(() => {
  const flow = current.value;
  if (hubMode.flowId === null) return { text: readonly.value ? "选择一个流程查看" : "新流程：编辑后先保存草稿", hint: "", tone: "muted" };
  if (!flow) return { text: "正在读取…", hint: "", tone: "muted" };
  if (hubMode.flowDirty) return { text: "有未保存的修改", hint: "Ctrl+S 保存草稿", tone: "warn" };
  if (!flow.published) return { text: flow.has_draft ? "草稿待首次发布" : "还没有内容", hint: "", tone: "warn" };
  if (flow.draft_outdated) return { text: "正式版本已被更新", hint: "发布前会先让你对比", tone: "fail" };
  if (flow.has_draft) return { text: "有草稿待发布", hint: "终端还在用正式版本", tone: "warn" };
  if (!flow.enabled) return { text: `已停用 · 正式版本 v${flow.version}`, hint: "", tone: "muted" };
  return { text: `已发布 · 正式版本 v${flow.version}`, hint: "各终端正在使用", tone: "ok" };
});

const canPublish = computed(() => !readonly.value && !!current.value?.has_draft && !hubMode.flowDirty);
const publishHint = computed(() => {
  if (readonly.value) return "云端汇总服务是只读的：请到该厂的主服务端上发布";
  if (hubMode.flowId === null) return "新建的流程先保存草稿（Ctrl+S）才能发布";
  if (hubMode.flowDirty) return "编辑器里有未保存的修改：先保存草稿（Ctrl+S）";
  if (!current.value?.has_draft) return current.value?.published ? "没有待发布的修改：正式版本就是最新的" : "这份流程还没有草稿";
  return current.value.draft_outdated ? "正式版本被更新过：发布前会先让你对比" : "校验通过后升版本，几秒内下发到全部终端";
});

// ---------- 草稿信息（谁、什么时候存的） ----------
// 列表摘要不带这些，按需取一次详情：换流程、草稿状态变了、刚保存过之后

const draftMeta = ref<{ savedBy: string; savedAt: string; stepCount: number } | null>(null);
let detailTicket = 0;

async function loadDraftMeta() {
  const id = hubMode.flowId;
  const ticket = ++detailTicket;
  if (id === null || !current.value) {
    draftMeta.value = null;
    return;
  }
  try {
    const detail = await api<ScriptInfo>(`/api/scripts/${id}`);
    if (ticket !== detailTicket) return;
    draftMeta.value = detail.draft
      ? { savedBy: detail.draft.saved_by, savedAt: detail.draft.saved_at, stepCount: detail.draft.step_count }
      : null;
  } catch {
    // 读不到就不显示；发布时服务端还会再校验一遍
  }
}

/** 列表摘要里与草稿有关的字段：别人发布 / 放弃草稿之后跟着变 */
const flowSig = computed(() => {
  const flow = current.value;
  return flow ? `${hubMode.flowId}|${flow.has_draft}|${flow.step_count}|${flow.version}` : "";
});
watch(flowSig, () => { void loadDraftMeta(); }, { immediate: true });
// 编辑器从“有未保存修改”回到“已保存” = 这边刚存过草稿（测试项数可能没变，单靠摘要发现不了）
watch(() => hubMode.flowDirty, (dirty, was) => { if (was && !dirty) void loadDraftMeta(); });

const draftText = computed(() => {
  const meta = draftMeta.value;
  if (!meta) return "";
  return `${meta.stepCount} 项 · ${meta.savedBy || "—"} ${fmtTime(meta.savedAt)} 保存`;
});

// ---------- 下发进度 ----------

const distOpen = ref(false);
const dist = usePolling<Distribution | null>(
  () => (hubMode.flowId === null || !current.value?.published
    ? Promise.resolve(null)
    : api<Distribution>(`/api/scripts/${hubMode.flowId}/distribution`)),
  3000,
  () => [hubMode.flowId, current.value?.published, hubConsole.scope],
);
const distNow = computed(() => dist.data.value);
const distPct = computed(() => (distNow.value?.total ? Math.round((distNow.value.synced / distNow.value.total) * 100) : 0));
const barStyle = computed(() => ({ width: `${distPct.value}%` }));
/** 还有没拿到的终端，而且它们全都不在线：不是下发卡住，是终端离线 */
const distWaitingOffline = computed(() => {
  const value = distNow.value;
  return !!value && value.devices.some((device) => !device.synced) && value.devices.filter((device) => !device.synced).every((device) => !device.online);
});

function deviceState(device: Distribution["devices"][number]): { text: string; badge: string; note: string } {
  if (device.synced) return { text: "已同步", badge: "badge-pass", note: device.app_version ? `v${device.app_version}` : "" };
  if (device.online) return { text: "待拉取", badge: "badge-running", note: "在线，几秒内自动拉取" };
  return {
    text: "离线", badge: "badge-warning",
    note: device.last_seen_at ? `${fmtAgo(Math.round((Date.now() - new Date(device.last_seen_at).getTime()) / 1000))}在线过，上线后自动补齐` : "还没连上过，连上后自动拉取",
  };
}

// ---------- 发布 / 放弃草稿 ----------

const busy = ref(false);

/** 发布、放弃草稿之后：刷新流程库，编辑器重新取当前流程（草稿没了，换成新的正式版本） */
async function afterWrite(id: number) {
  try {
    await loadScripts();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
  if (!data.scripts.some((item) => item.id === id)) {
    if (hubMode.flowId === id) {
      hubMode.flowId = null;
      hubMode.flowReload += 1;
    }
    dist.refresh();
    return;
  }
  if (hubMode.flowId === id) hubMode.flowReload += 1;
  dist.refresh();
}

async function publish() {
  const id = hubMode.flowId;
  if (id === null || busy.value) return;
  busy.value = true;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${id}/publish?expected_draft_at=${encodeURIComponent(hubMode.draftSavedAt)}`, { method: "POST", changeTarget: current.value?.name });
    toast(result.message, "success");
    distOpen.value = true;
    await afterWrite(id);
  } catch (failure) {
    if (failure instanceof ApiError && failure.status === 409) await onPublishConflict(id, failure);
    else toast((failure as Error).message, "error");
  } finally {
    busy.value = false;
  }
}

async function refreshLatestDraftStamp(id: number): Promise<void> {
  try {
    const full = await api<ScriptInfo>(`/api/scripts/${id}`);
    const stamp = draftStampOf(full);
    if (stamp && hubMode.flowId === id) hubMode.draftSavedAt = stamp;
    if (stamp && conflict.id === id) {
      conflict.draftAtToken = stamp;
      conflict.draftAt = stamp;
    }
    await loadDraftMeta();
  } catch {
    // 拉取失败时保留现有提示，连通性由全局回调处理
  }
}

async function discard(expectedDraftAt?: string, fromConflict = false): Promise<boolean> {
  if (busy.value || (fromConflict && conflict.busy)) return false;
  const id = fromConflict ? conflict.id : hubMode.flowId;
  if (id === null || id === undefined) return false;
  const flow = data.scripts.find((item) => item.id === id) ?? null;
  const reviewedAt = typeof expectedDraftAt === "string" ? expectedDraftAt : hubMode.draftSavedAt;
  const unpublished = !flow || !flow.published || !Number(flow.version);
  const ok = await confirmDialog({
    title: unpublished ? "移除这份未发布草稿？" : "放弃这份草稿？",
    message: unpublished
      ? `流程「${flow?.name ?? ""}」还没有发布过，移除后将从流程库删除这份草稿（各终端上本来就没有它）。\n此操作不可撤销。`
      : `流程「${flow?.name ?? ""}」的草稿会被删除，正式版本（v${flow?.version ?? 0}）不受影响，各终端继续使用正式版本。\n草稿里没发布的修改会丢，此操作不可撤销。`,
    confirmLabel: unpublished ? "移除草稿" : "放弃草稿",
    danger: true,
  });
  if (!ok || busy.value) return false;
  busy.value = true;
  if (fromConflict) conflict.busy = true;
  try {
    await api(`/api/scripts/${id}/draft/discard?expected_draft_at=${encodeURIComponent(reviewedAt)}`, { method: "POST" });
    toast(unpublished ? "未发布草稿已移除" : "草稿已放弃，正式版本不受影响", "success");
    await afterWrite(id);
    if (fromConflict) conflict.open = false;
    return true;
  } catch (failure) {
    toast((failure as Error).message, "error");
    if (failure instanceof ApiError && failure.status === 409) {
      // 草稿时间戳已被别人推进：重新同步列表、编辑器 draftSavedAt 与冲突框 token，避免下次还拿旧值撞 409
      await afterWrite(id);
      const token = draftTokenFromError(failure);
      if (token && conflict.id === id) { conflict.draftAtToken = token; conflict.draftAt = token; }
      await refreshLatestDraftStamp(id);
    }
    return false;
  } finally {
    busy.value = false;
    if (fromConflict) conflict.busy = false;
  }
}

// ---------- 冲突：起草之后正式版本被更新过 ----------

interface DiffRow { path: string; kind: "added" | "removed" | "changed"; before: string; after: string }
const DIFF_LIMIT = 80;
const DIFF_KIND_TEXT: Record<DiffRow["kind"], string> = { added: "新增", removed: "删除", changed: "修改" };

const conflict = reactive({
  open: false, busy: false, id: 0, rebased: false,
  remoteVersion: 0, remoteName: "", remoteUpdatedAt: "",
  draftBy: "", draftAt: "", draftAtToken: "",
  publishedDefinition: null as unknown, draftDefinition: null as unknown,
  rows: [] as DiffRow[],
});

function showValue(value: unknown): string {
  if (value === undefined) return "—";
  if (value === "") return "（空）";
  return clip(typeof value === "string" ? value : JSON.stringify(value), 64);
}

const isBranch = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** 逐层比较两份流程定义，列出不一样的地方（位置 + 两边各是什么）；最多 DIFF_LIMIT 条。 */
function diffJson(before: unknown, after: unknown, path = "$", rows: DiffRow[] = []): DiffRow[] {
  if (rows.length >= DIFF_LIMIT || Object.is(before, after)) return rows;
  if (before === undefined || after === undefined || before === null || after === null) {
    rows.push({ path, kind: before === undefined ? "added" : after === undefined ? "removed" : "changed", before: showValue(before), after: showValue(after) });
    return rows;
  }
  if (isBranch(before) && isBranch(after)) {
    for (const key of Array.from(new Set([...Object.keys(before), ...Object.keys(after)]))) {
      diffJson(before[key], after[key], `${path}.${key}`, rows);
      if (rows.length >= DIFF_LIMIT) break;
    }
    return rows;
  }
  if (Array.isArray(before) && Array.isArray(after)) {
    const count = Math.max(before.length, after.length);
    for (let index = 0; index < count; index += 1) {
      diffJson(before[index], after[index], `${path}[${index}]`, rows);
      if (rows.length >= DIFF_LIMIT) break;
    }
    return rows;
  }
  rows.push({ path, kind: "changed", before: showValue(before), after: showValue(after) });
  return rows;
}

/**
 * 发布被拒（409）：正式版本被更新过时弹对比；其余原因（没有待发布的修改等）直接提示并让编辑器重取。
 * 两种 409 靠 detail 里有没有 ``remote``（正式版本的信息）区分。
 */
async function onPublishConflict(id: number, failure: ApiError) {
  const detail = failure.detail as { remote?: unknown } | undefined;
  if (!detail?.remote) {
    toast(failure.message, "error");
    await afterWrite(id);
    return;
  }
  let pair: [ScriptInfo, ScriptInfo];
  try {
    pair = await Promise.all([
      api<ScriptInfo>(`/api/scripts/${id}`),
      api<ScriptInfo>(`/api/scripts/${id}?view=published`),
    ]);
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  const [currentFlow, published] = pair;
  if (!currentFlow.draft) {
    // 取详情的这几百毫秒里草稿没了（别人刚发布 / 放弃）：按没有待发布的修改处理
    toast("这份流程已经没有待发布的草稿", "error");
    await afterWrite(id);
    return;
  }
  Object.assign(conflict, {
    id, rebased: false,
    remoteVersion: currentFlow.version, remoteName: published.name || currentFlow.name, remoteUpdatedAt: currentFlow.updated_at,
    draftBy: currentFlow.draft.saved_by, draftAt: currentFlow.draft.saved_at, draftAtToken: currentFlow.draft.saved_at,
    publishedDefinition: published.definition, draftDefinition: currentFlow.draft.definition,
    rows: diffJson(published.definition, currentFlow.draft.definition),
  });
  conflict.open = true;
}

/** 「用草稿覆盖并发布」：askChangeNote 只问一次，PUT rebase 与 publish 共用同一 note；PUT 后立刻回写新 token。 */
async function overwrite() {
  if (conflict.busy || busy.value) return;
  conflict.busy = true;
  let note: string;
  try {
    note = await askChangeNote("用草稿覆盖并发布", conflict.remoteName || String(conflict.id));
  } catch (failure) {
    conflict.busy = false;
    toast((failure as Error).message, "error");
    return;
  }
  try {
    const result = await overwriteWithRebase(conflict, note, {
      put: (url, body, changeNote) => api<ScriptInfo>(url, { method: "PUT", body, changeNote, changeTarget: conflict.remoteName }),
      publish: (url, changeNote, targetName) => api<{ message: string }>(url, {
        method: "POST", changeNote, changeTarget: targetName || conflict.remoteName,
      }),
      onToken: (token) => {
        conflict.draftAtToken = token;
        conflict.draftAt = token;
        if (hubMode.flowId === conflict.id) hubMode.draftSavedAt = token;
        const summary = data.scripts.find((item) => item.id === conflict.id);
        if (summary) { summary.has_draft = true; summary.draft_saved_at = token; }
      },
    });
    toast(result.message, "success");
    conflict.open = false;
    distOpen.value = true;
    await afterWrite(conflict.id);
  } catch (failure) {
    toast(overwriteFailureMessage(conflict.rebased, failure), "error");
    if (conflict.rebased) {
      // PUT 已落盘：保留对比框供直接重试发布（跳过重复 PUT），同时刷新本地列表与草稿信息
      if (hubMode.flowId === conflict.id && conflict.draftAtToken) hubMode.draftSavedAt = conflict.draftAtToken;
      await loadScripts().catch(() => undefined);
      await loadDraftMeta();
    }
  } finally {
    conflict.busy = false;
  }
}

/** 冲突框里选「放弃草稿」：放弃成功后才关对比框；失败保留冲突上下文并同步最新草稿时间戳。 */
async function discardFromConflict() {
  if (busy.value || conflict.busy) return;
  await discard(conflict.draftAtToken, true);
}

function downloadPublished() {
  const name = (conflict.remoteName || "flow").replace(/[\\/:*?"<>|]/g, "_");
  downloadText(`${name}-v${conflict.remoteVersion}-正式版本.json`, JSON.stringify(conflict.publishedDefinition, null, 2));
}

function pickSite(event: Event) {
  setSite((event.target as HTMLSelectElement).value);
}

// 别人发布 / 放弃草稿时这边的列表也要跟上：页面可见时每 20 秒刷新一次流程库
const LIST_REFRESH_MS = 20000;
const listTimer = window.setInterval(() => {
  if (!document.hidden) loadScripts().catch(() => { /* 连通状态由顶栏提示 */ });
}, LIST_REFRESH_MS);
onBeforeUnmount(() => window.clearInterval(listTimer));
</script>

<template>
  <div class="flows-page">
    <Panel v-if="readonly && !hubConsole.site" eyebrow="FLOWS" title="选择站点">
      <div class="panel-state state-empty pick-site">
        <b>云端汇总服务按站点保存流程</b>
        <span>选一个站点，查看那个厂的流程库与已发布的版本</span>
        <select v-if="hubConsole.sites.length" class="input pick-select" value="" aria-label="选择站点" @change="pickSite">
          <option value="" disabled>选择站点…</option>
          <option v-for="site in hubConsole.sites" :key="site.code" :value="site.code">{{ site.name || site.code }}</option>
        </select>
        <span v-else>还没有站点：先到「站点管理」里新增工厂</span>
      </div>
    </Panel>

    <template v-else-if="readonly">
      <div class="readonly-bar">
        <Icon name="info" />
        <span>这里是只读的：查看「{{ siteName }}」已发布到各终端的流程。要修改，请到该厂的主服务端上编辑并发布。</span>
      </div>
      <ScriptsPage :key="hubConsole.scope" />
    </template>

    <template v-else>
      <!-- 库视图：表格化管理（编辑点「编辑」进入下方编辑器工作台） -->
      <div v-show="view === 'library'" class="library-view">
        <div class="lib-head-row">
          <div class="bar-block bar-library" :title="`${library.unpublished} 条还没发布过，${library.pending} 条有草稿待发布`">
            <span class="bar-label">脚本库</span>
            <span class="bar-figure"><b class="num">{{ library.total }}</b> 条 · 启用 <b class="num">{{ library.enabled }}</b></span>
            <span v-if="library.pending" class="badge badge-warning">{{ library.pending }} 条草稿待发布</span>
            <span v-if="library.unpublished" class="badge badge-pending">{{ library.unpublished }} 条未发布</span>
          </div>
          <div class="bar-actions">
            <button class="btn btn-primary btn-small" type="button" @click="importOpen = true">
              <Icon name="upload" />上传脚本
            </button>
            <button class="btn btn-secondary btn-small" type="button" @click="newFlow">
              <Icon name="plus" />新建流程
            </button>
            <button class="btn btn-ghost btn-small" type="button" :disabled="exportAllBusy" title="把流程库里全部启用中的流程导出成一个 JSON 文件" @click="exportAllScripts">
              <Icon name="download" />{{ exportAllBusy ? "正在导出…" : "导出全部" }}
            </button>
          </div>
        </div>
        <ScriptLibraryTable @open="openFromLibrary" />
      </div>

      <!-- 编辑器视图：发布条 + 编辑工作台（库视图切换间保持挂载，未保存草稿不丢） -->
      <div v-show="view === 'editor'" class="editor-view">
        <div class="editor-nav-row">
          <button class="text-button back-lib" type="button" @click="backToLibrary">← 返回脚本库</button>
          <span class="editor-nav-note">编辑改动先「保存草稿」，发布用右侧「发布并下发」；返回脚本库不会丢失未保存的修改</span>
        </div>
        <div class="publish-bar">
          <div class="bar-block bar-state">
            <span class="dot" :class="{ pulse: state.tone === 'warn' }" :style="{ '--dot': TONE_COLOR[state.tone] }" />
            <div class="bar-flow">
              <span class="bar-title">{{ current?.name ?? (hubMode.flowId === null ? "新流程" : "…") }}</span>
              <span class="bar-sub">
                {{ state.text }}<template v-if="state.hint"> · {{ state.hint }}</template>
                <template v-if="draftText && current?.has_draft && !hubMode.flowDirty"> · 草稿 {{ draftText }}</template>
              </span>
            </div>
          </div>
          <template v-if="current?.published">
            <span class="bar-sep" />
            <div class="bar-block bar-dist">
              <template v-if="distNow">
                <template v-if="distNow.total">
                  <span class="bar-label">已下发</span>
                  <span class="bar-figure"><b class="num">{{ distNow.synced }}</b> / {{ distNow.total }} 台</span>
                  <span class="progress" :class="{ bad: distWaitingOffline }"><i :style="barStyle" /></span>
                  <span v-if="distWaitingOffline" class="bar-note">未同步的终端离线中</span>
                  <button class="text-button" type="button" @click="distOpen = !distOpen">{{ distOpen ? "收起" : "明细" }}</button>
                </template>
                <span v-else class="bar-note">还没有登记终端</span>
              </template>
              <span v-else-if="dist.error.value" class="bar-note text-fail">{{ dist.error.value }}</span>
            </div>
          </template>
          <div class="bar-actions">
            <button v-if="current?.published && current.has_draft" class="btn btn-ghost btn-small" type="button" :disabled="busy || conflict.busy" @click="discard()">
              <Icon name="trash" />放弃草稿
            </button>
            <button class="btn btn-primary btn-small" type="button" :disabled="!canPublish || busy || conflict.busy" :title="publishHint" @click="publish">
              <Icon name="cloud-up" />{{ busy ? "处理中…" : "发布并下发" }}
            </button>
          </div>
        </div>

        <div v-if="distOpen && distNow?.devices.length" class="dist-devices">
          <div v-for="device in distNow.devices" :key="device.station_code" class="dist-device">
            <span class="dot" :style="{ '--dot': device.synced ? 'var(--pass)' : device.online ? 'var(--running)' : 'var(--warning)' }" />
            <span class="mono dist-code">{{ device.station_code }}</span>
            <span class="dist-name">{{ device.name || "—" }}</span>
            <span class="badge" :class="deviceState(device).badge">{{ deviceState(device).text }}</span>
            <span class="bar-note">{{ deviceState(device).note }}</span>
          </div>
        </div>

        <ScriptsPage :key="hubConsole.scope" hide-library />
      </div>

      <ScriptImportModal :open="importOpen" @close="importOpen = false" @imported="onImported" @changed="onLibraryChanged" />
    </template>

    <AppModal :open="conflict.open" title="正式版本被更新过" eyebrow="CONFLICT" width="820px" @close="!conflict.busy && (conflict.open = false)">
      <div class="conflict-body">
        <p class="conflict-intro">
          你起草之后，这份流程的正式版本被更新过（有人发布了新版本，或有终端推送了新版本）。各终端现在用的是正式版本。
          请先对比两边，再决定用哪一份。
        </p>
        <div class="conflict-cards">
          <div class="conflict-card remote">
            <span class="card-eyebrow">正式版本 · 终端正在用</span>
            <strong>{{ conflict.remoteName }}</strong>
            <span>v{{ conflict.remoteVersion }} · {{ fmtTime(conflict.remoteUpdatedAt) }}</span>
          </div>
          <div class="conflict-card draft">
            <span class="card-eyebrow">你的草稿</span>
            <strong>还没发布</strong>
            <span>{{ conflict.draftBy || "—" }} · {{ fmtTime(conflict.draftAt) }}</span>
          </div>
        </div>
        <div class="conflict-table scroll-y">
          <table class="data-table">
            <thead><tr><th>改动</th><th>位置</th><th>正式版本</th><th>你的草稿</th></tr></thead>
            <tbody>
              <tr v-for="row in conflict.rows" :key="row.path" :class="row.kind">
                <td><span class="badge" :class="row.kind === 'added' ? 'badge-running' : row.kind === 'removed' ? 'badge-warning' : 'badge-pending'">{{ DIFF_KIND_TEXT[row.kind] }}</span></td>
                <td class="mono diff-path" :title="row.path">{{ row.path }}</td>
                <td :class="{ muted: row.kind === 'added' }"><span class="diff-value" :title="row.before">{{ row.before }}</span></td>
                <td :class="{ muted: row.kind === 'removed' }"><span class="diff-value diff-after" :title="row.after">{{ row.after }}</span></td>
              </tr>
              <tr v-if="!conflict.rows.length"><td colspan="4" class="muted diff-none">两边内容一致，只是版本信息不同</td></tr>
            </tbody>
          </table>
          <div v-if="conflict.rows.length >= DIFF_LIMIT" class="diff-more">只列出前 {{ DIFF_LIMIT }} 处不同；完整内容可以下载正式版本对照</div>
        </div>
        <p class="conflict-note">「用草稿覆盖并发布」会把正式版本换成你的草稿（版本号接着 v{{ conflict.remoteVersion }} 往上加）并下发到全部终端；对方改过的地方会丢。</p>
      </div>
      <template #footer>
        <button class="btn btn-ghost" type="button" :disabled="conflict.busy" @click="downloadPublished"><Icon name="download" />下载正式版本</button>
        <span class="footer-gap" />
        <button class="btn btn-ghost" type="button" :disabled="conflict.busy" @click="conflict.open = false">继续编辑</button>
        <button class="btn btn-danger-ghost" type="button" :disabled="conflict.busy" @click="discardFromConflict">放弃草稿</button>
        <button class="btn btn-danger" type="button" :disabled="conflict.busy" @click="overwrite">{{ conflict.busy ? "发布中…" : "用草稿覆盖并发布" }}</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
/* 只读提示条（云端） */
.readonly-bar { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; padding: 9px 14px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-bg, var(--surface)); color: var(--text-2); font-size: 12.5px; }
.readonly-bar svg { flex: none; width: 16px; height: 16px; color: var(--c-blue); }
.readonly-bar > span { min-width: 0; }

/* 发布条：流程库概况 | 当前流程状态 | 下发进度 …… 操作 */
.publish-bar {
  display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px;
  margin-bottom: 12px; padding: 10px 14px;
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--panel-bg, var(--surface));
}
.bar-block { display: flex; align-items: center; gap: 8px; min-width: 0; }
.bar-sep { flex: none; width: 1px; height: 24px; background: var(--border); }
.bar-label { color: var(--text-3); font-size: 11.5px; letter-spacing: .08em; white-space: nowrap; }
.bar-figure { color: var(--text-2); font-size: 12.5px; white-space: nowrap; }
.bar-figure b { color: var(--text); font-size: 15px; font-weight: 700; }
.bar-note { color: var(--text-3); font-size: 11.5px; white-space: nowrap; }
.bar-state { flex: 1 1 260px; }
.bar-state .dot { width: 8px; height: 8px; }
.bar-flow { min-width: 0; }
.bar-title { display: block; color: var(--text); font-size: 13.5px; font-weight: 700; overflow-wrap: anywhere; }
.bar-sub { display: block; color: var(--text-3); font-size: 11.5px; line-height: 1.5; overflow-wrap: anywhere; }
.publish-bar .progress { width: 110px; }
.bar-actions { display: flex; flex: none; align-items: center; gap: 8px; margin-left: auto; }
.bar-actions .btn svg { margin-right: 4px; }

/* 下发明细：每台终端一行（列宽按“编号 + 名称 + 状态 + 说明”放得下为准，窄屏才减列） */
.dist-devices {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(min(430px, 100%), 1fr)); gap: 6px 20px;
  margin: -4px 0 12px; padding: 8px 14px;
  border: 1px dashed var(--border); border-radius: var(--radius);
  background: rgba(34, 211, 238, .03);
}
.dist-device { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; min-width: 0; font-size: 12px; }
.dist-code { flex: none; color: var(--text); white-space: nowrap; }
.dist-name { flex: 1 1 120px; min-width: 0; color: var(--text-2); overflow-wrap: anywhere; }
.dist-device .badge { flex: none; }
.dist-device .bar-note { flex: 1 1 auto; margin-left: auto; white-space: normal; }

/* 选站点 */
.pick-site { gap: 12px; }
.pick-select { width: auto; min-width: 240px; margin-top: 4px; }

/* 冲突对比 */
.conflict-body { display: flex; flex-direction: column; gap: 12px; }
.conflict-intro { color: var(--text-2); font-size: 13px; line-height: 1.7; }
.conflict-cards { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.conflict-card { display: flex; flex-direction: column; gap: 3px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); }
.conflict-card .card-eyebrow { color: var(--text-3); font-size: 11px; letter-spacing: .08em; }
.conflict-card strong { color: var(--text); font-size: 14px; overflow-wrap: anywhere; }
.conflict-card span { color: var(--text-2); font-size: 12px; }
.conflict-card.remote { border-color: color-mix(in srgb, var(--c-blue) 45%, transparent); }
.conflict-card.draft { border-color: color-mix(in srgb, var(--warning) 50%, transparent); }
.conflict-table { max-height: 320px; overflow: auto; border: 1px solid var(--border); border-radius: var(--radius); }
.conflict-table table { width: 100%; }
.conflict-table td { max-width: 260px; }
.diff-path { color: var(--text-2); font-size: 11.5px; white-space: nowrap; }
.diff-value { display: block; overflow: hidden; font-family: var(--font-mono); font-size: 11.5px; text-overflow: ellipsis; white-space: nowrap; }
.diff-after { color: var(--warning); }
tr.removed .diff-path, tr.added .diff-path { color: var(--text-2); }
td.muted { color: var(--text-4); }
.diff-none { padding: 22px 12px; text-align: center; }
.diff-more { padding: 6px 12px; border-top: 1px solid var(--border); color: var(--text-3); font-size: 11.5px; }
.conflict-note { color: var(--text-3); font-size: 12px; line-height: 1.7; }
.footer-gap { flex: 1; }
.btn svg { margin-right: 4px; }

@media (max-width: 900px) {
  .conflict-cards { grid-template-columns: 1fr; }
  .bar-actions { width: 100%; margin-left: 0; }
  .bar-actions .btn-primary { flex: 1; }
}

/* 库视图 / 编辑器视图切换 */
.library-view { display: flex; flex-direction: column; gap: 12px; }
.lib-head-row {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--panel-bg, var(--surface));
}
.lib-head-row .bar-actions { margin-left: auto; }
.editor-view { display: flex; flex-direction: column; }
.editor-nav-row { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
.back-lib { font-size: 12.5px; }
.editor-nav-note { color: var(--text-4); font-size: 11.5px; }
</style>
