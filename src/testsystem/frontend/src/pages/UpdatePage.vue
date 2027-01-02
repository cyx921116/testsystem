<script setup lang="ts">
/** 系统更新页：看当前版本，检查 / 自动接收主服务端下发的新版本（或上传本地的包），一键安装并重启。
 *
 * 检查与下载是后台自动的（每 30 分钟一轮，这里显示进度）；「安装并重启」由管理员触发：
 * 安装前先把数据整体备份一份，服务优雅停机后由更新脚本换掉程序目录（数据目录与配置文件在程序目录
 * 旁边，不动）并拉起新版本，页面轮询健康检查等它回来，版本切过来后强制刷新一次（index.html 有强缓存，
 * 带时间戳参数绕开）。新版本起不来时脚本自动回滚并用安装前的快照还原数据，这里显示失败原因。
 * 源码运行不支持安装。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { api, apiUpload } from "../lib/api";
import { formatFileSize, formatTime } from "../lib/format";
import {
  discardUpdateLeftover,
  leftoverDeletable,
  leftoverKindLabels,
  updateFailureText,
  waitForUpdatedService,
  type LastInstall,
  type UpdateLeftover,
  type UpdatePackageSummary,
  type UpdateStaged,
} from "../lib/update";
import { confirmDialog } from "../stores/confirm";
import { session } from "../stores/session";
import { toast } from "../stores/toast";

interface UpdateStatus {
  version: string;
  platform: string;
  frozen: boolean;
  auto_check: boolean;
  phase: "idle" | "downloading" | "extracting" | "ready" | "installing";
  error: string;
  last_check_at: string;
  available: UpdatePackageSummary | null;
  staged: UpdateStaged | null;
  last_install: LastInstall | null;
  program_dir: string;
  data_dir: string;
  leftovers: UpdateLeftover[];
}

const status = ref<UpdateStatus | null>(null);
const loading = ref(true);
const loadError = ref("");
/** 正在做的事：check / install / upload / leftover；空串 = 空闲 */
const busy = ref("");
/** 安装已触发，正在等新版本起来 */
const waiting = ref(false);
const waitingNote = ref("");
const route = useRoute();
let disposed = false;
let waitController: AbortController | null = null;

const lockUi = computed(() => busy.value !== "" || waiting.value);
/** 现成就绪的包是不是本地上传的（这类包可以丢掉） */
const isLocal = computed(() => status.value?.available?.source === "local");

const phaseLabels: Record<string, string> = {
  idle: "空闲",
  downloading: "正在下载更新包",
  extracting: "正在解包校验",
  ready: "已就绪，可以安装",
  installing: "正在安装",
};

const phaseBadge = computed(() => {
  const phase = status.value?.phase;
  if (phase === "ready") return "badge-success";
  if (phase === "downloading" || phase === "extracting" || phase === "installing") return "badge-pending";
  return "badge-muted";
});

const installBlocked = computed(() => {
  if (!status.value) return "";
  if (status.value.phase !== "ready") return "还没有就绪的更新包";
  if (!status.value.frozen) return "当前是源码运行，不支持在线安装（开发机请用 git pull 更新代码）";
  return "";
});

async function loadStatus(): Promise<void> {
  try {
    status.value = await api<UpdateStatus>("/api/update/status");
    loadError.value = "";
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : String(error);
  }
}

async function loadAll(): Promise<void> {
  loading.value = true;
  await loadStatus();
  loading.value = false;
}

async function checkNow(): Promise<void> {
  busy.value = "check";
  try {
    const result = await api<{ available: UpdatePackageSummary | null; message: string }>("/api/update/check", { method: "POST" });
    toast(result.message || "已是最新版本", result.available ? "success" : "");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function toggleAutoCheck(): Promise<void> {
  if (!status.value) return;
  busy.value = "config";
  try {
    status.value = await api<UpdateStatus>("/api/update/config", {
      method: "PUT",
      body: { auto_check: !status.value.auto_check },
    });
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

// ---------- 安装并重启 ----------

async function install(): Promise<void> {
  const target = status.value?.staged?.version || status.value?.available?.version || "";
  const confirmed = await confirmDialog({
    title: "安装系统更新",
    message: `将安装 v${target} 并自动重启服务（通常一两分钟）。\n`
      + "安装前会先把这台终端的数据整体备份一份（数据库、固件仓、报告、备份；备份不了就不会安装）。重启期间页面会短暂断开并自动恢复；"
      + "新版本起不来会自动回滚到当前版本，并用这份备份还原数据。\n"
      + "请确认没有测试在执行、烧录台没有任务、老化通道已停止。确定继续？",
    confirmLabel: "安装并重启",
  });
  if (!confirmed) return;
  busy.value = "install";
  try {
    const result = await api<{ message: string; target_version: string; backup: string }>("/api/update/install", { method: "POST" });
    toast(result.message || "正在安装", "success");
    busy.value = "";
    waiting.value = true;
    // 自动回滚了就不再干等：拿到失败记录直接显示原因
    const controller = new AbortController();
    waitController = controller;
    const failed = await waitForUpdatedService({
      target: result.target_version,
      signal: controller.signal,
      canReload: () => !disposed && route.path === "/update",
      note: (text) => {
        waitingNote.value = text;
        if (disposed && text.includes("已更新到")) toast(text, "success");
      },
      lastInstall: async () => {
        try {
          const latest = await api<UpdateStatus>("/api/update/status");
          if (!disposed) status.value = latest;
          return latest.last_install;
        } catch {
          return null;
        }
      },
    });
    if (disposed || controller.signal.aborted) return;
    waiting.value = false;
    if (waitController === controller) waitController = null;
    if (failed) toast(`安装没有成功：${updateFailureText(failed)}`, "error");
    await loadStatus();
  } catch (error) {
    if (disposed || waitController?.signal.aborted) return;
    toast(error instanceof Error ? error.message : String(error), "error");
    busy.value = "";
    waiting.value = false;
  }
}

// ---------- 本地上传更新包（没有接入主服务端时用） ----------

const file = ref<File | null>(null);
const fileField = ref<HTMLInputElement | null>(null);
// 非管理员（操作员自助更新）：隐藏本地上传包 / 残留清理 / 自动检查开关这些管理动作
const isAdmin = computed(() => session.user?.role === "admin");
const uploadPercent = ref<number | null>(null);

function pickFile(event: Event): void {
  file.value = (event.target as HTMLInputElement).files?.[0] ?? null;
}

function resetFile(): void {
  file.value = null;
  if (fileField.value) fileField.value.value = "";
}

async function uploadLocal(): Promise<void> {
  const chosen = file.value;
  if (!chosen) return;
  busy.value = "upload";
  uploadPercent.value = 0;
  try {
    // 请求体是包的原始字节，文件名走查询参数；发完（100%）后后端还要校验、解包
    const latest = await apiUpload<UpdateStatus>(
      `/api/update/upload?name=${encodeURIComponent(chosen.name)}`,
      chosen,
      (percent) => {
        uploadPercent.value = percent;
      },
    );
    status.value = latest;
    resetFile();
    toast(`更新包已解包就绪（v${latest.available?.version ?? ""}），点「安装并重启」切换过去`, "success");
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
    uploadPercent.value = null;
  }
}

async function discardLocal(): Promise<void> {
  const confirmed = await confirmDialog({
    title: "丢掉这个更新包？",
    message: "将删除本地上传的更新包和它解出来的暂存目录，回到「已是最新版本」。\n主服务端分发的更新不受影响。",
    confirmLabel: "丢掉",
    danger: true,
  });
  if (!confirmed) return;
  busy.value = "upload";
  try {
    status.value = await api<UpdateStatus>("/api/update/local", { method: "DELETE" });
    toast("已丢掉", "success");
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

// ---------- 更新留下的目录 ----------

async function removeLeftover(item: UpdateLeftover): Promise<void> {
  const confirmed = await confirmDialog({
    title: "删除这个目录？",
    message: `${item.path}\n${item.note}。\n删除后无法恢复。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!confirmed) return;
  busy.value = "leftover";
  try {
    const result = await discardUpdateLeftover(item);
    toast(result.message || "已删除", "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

let timer: number | undefined;
onMounted(async () => {
  disposed = false;
  await loadAll();
  if (disposed) return;
  timer = window.setInterval(() => {
    // 等重启期间不轮询状态（服务不在，轮询只会报连接失败）
    if (!waiting.value) void loadStatus();
  }, 5000);
});
onBeforeUnmount(() => {
  disposed = true;
  waitController?.abort();
  waitController = null;
  if (timer !== undefined) window.clearInterval(timer);
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <span class="eyebrow">SYSTEM UPDATE</span>
        <h2>系统更新</h2>
        <p>自动接收主服务端发布的新版本（或上传本地的包）：后台下载校验，管理员确认后安装并重启。</p>
      </div>
      <div class="toolbar-actions">
        <span v-if="status" class="badge" :class="phaseBadge">{{ phaseLabels[status.phase] || status.phase }}</span>
        <button class="btn btn-ghost" :disabled="lockUi" @click="loadAll">刷新</button>
        <button class="btn" :disabled="lockUi" @click="checkNow">
          {{ busy === "check" ? "检查中…" : "检查更新" }}
        </button>
      </div>
    </div>

    <div v-if="loading" class="card skeleton">正在读取更新状态…</div>
    <div v-else-if="loadError" class="notice danger">
      <span>{{ loadError }}</span>
      <button class="text-button" @click="loadAll">重试</button>
    </div>

    <template v-else-if="status">
      <div v-if="waiting" class="notice warning">
        <strong>{{ waitingNote }}</strong>
      </div>

      <div v-if="status.last_install && !waiting" class="notice" :class="status.last_install.status === 'ok' ? 'success' : 'danger'">
        <template v-if="status.last_install.status === 'ok'">
          <span>上次安装成功：已更新到 v{{ status.last_install.target }}（{{ formatTime(status.last_install.at) }}）。</span>
        </template>
        <template v-else>
          <span>
            上次安装失败（目标 v{{ status.last_install.target }}，{{ formatTime(status.last_install.at) }}）：{{ updateFailureText(status.last_install) }}。
            <template v-if="status.last_install.backup">安装前留的数据快照：<code class="path">{{ status.last_install.backup }}</code></template>
          </span>
        </template>
      </div>

      <div class="metric-grid">
        <div class="card metric-card">
          <span class="metric-value">v{{ status.version }}</span>
          <span class="metric-label">当前版本</span>
          <span class="metric-sub">{{ status.platform }} · {{ status.frozen ? "打包版" : "源码运行" }}</span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status.available ? `v${status.available.version}` : "无" }}</span>
          <span class="metric-label">可用新版本</span>
          <span class="metric-sub">
            {{ status.available ? (isLocal ? "本地上传的更新包" : "主服务端发布") : "主服务端没有发布更新" }}
          </span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status.last_check_at ? formatTime(status.last_check_at) : "—" }}</span>
          <span class="metric-label">上次检查</span>
          <span class="metric-sub">
            <label class="check-inline">
              <input
                v-if="isAdmin"
                type="checkbox"
                :checked="status.auto_check"
                :disabled="lockUi"
                @change="toggleAutoCheck"
              />
              <template v-if="isAdmin">自动检查（每 30 分钟）</template>
            </label>
          </span>
        </div>
      </div>

      <div v-if="status.error" class="notice danger">
        <span><strong>下载/解包失败：</strong>{{ status.error }}（下一轮检查会自动重试，也可以再点「检查更新」）</span>
      </div>

      <div class="card">
        <div class="card-head">
          <h3>程序与数据的位置</h3>
          <span class="muted">更新只换程序目录，数据与配置不动</span>
        </div>
        <div class="card-body">
          <dl class="path-list">
            <dt>程序目录</dt>
            <dd><code class="path">{{ status.program_dir }}</code></dd>
            <dt>数据目录</dt>
            <dd><code class="path">{{ status.data_dir }}</code></dd>
          </dl>
          <p class="muted card-note">
            数据库、固件仓、报告、备份与收下来的更新包都在数据目录，配置文件（testsystem.conf）在程序目录旁边；
            升级不会动它们。安装前还会把数据整体再备份一份到数据目录的 backups 里，备份不了就不装。
          </p>
        </div>
      </div>

      <div v-if="status.available" class="card">
        <div class="card-head">
          <h3>可用更新 v{{ status.available.version }}</h3>
          <div class="head-badges">
            <span class="badge" :class="isLocal ? 'badge-pending' : 'badge-muted'">{{ isLocal ? "本地上传" : "主服务端发布" }}</span>
            <span class="badge" :class="phaseBadge">{{ phaseLabels[status.phase] || status.phase }}</span>
          </div>
        </div>
        <div class="card-body">
          <p v-if="status.available.notes" class="pre-wrap">{{ status.available.notes }}</p>
          <p class="muted">
            <template v-if="status.available.published_at">发布于 {{ formatTime(status.available.published_at) }} · </template>
            <template v-if="status.available.size">{{ formatFileSize(status.available.size) }}</template>
            <template v-if="status.available.sha256"> · SHA-256 <code>{{ status.available.sha256.slice(0, 16) }}…</code></template>
          </p>
          <p v-if="status.phase === 'downloading' || status.phase === 'extracting'" class="muted">
            正在后台下载并校验，完成后这里会出现「安装」按钮。
          </p>
          <div class="toolbar-actions">
            <button
              class="btn btn-primary"
              :disabled="lockUi || installBlocked !== ''"
              :title="installBlocked || ''"
              @click="install"
            >
              {{ busy === "install" ? "正在安装…" : "安装并重启" }}
            </button>
            <span v-if="installBlocked" class="muted">{{ installBlocked }}</span>
          </div>
        </div>
      </div>
      <div v-else class="card empty-hint">
        已是最新版本。主服务端发布新版本后，这里会在 30 分钟内自动出现（或点「检查更新」立即查看）；
        没有接入主服务端时，在下面「本地上传更新包」。
      </div>

      <div v-if="status.frozen && isAdmin" class="card">
        <div class="card-head">
          <h3>本地上传更新包</h3>
          <span class="badge" :class="isLocal ? 'badge-success' : 'badge-muted'">{{ isLocal ? "已上传，可以安装" : "可选" }}</span>
        </div>
        <div class="card-body">
          <p v-if="isLocal" class="local-ready">
            <span>已上传 <code class="path">{{ status.staged?.filename || status.available?.version }}</code>，用上面的「安装并重启」切换过去。</span>
            <button class="text-button danger" type="button" :disabled="lockUi" @click="discardLocal">丢掉这个包</button>
          </p>
          <input ref="fileField" type="file" accept=".zip,.tar.gz,.gz" hidden @change="pickFile" />
          <div class="upload-row">
            <button class="btn btn-secondary" type="button" :disabled="lockUi" :title="file?.name || ''" @click="fileField?.click()">
              <span class="file-name">{{ file ? file.name : "选择更新包文件" }}</span>
            </button>
            <button class="btn" type="button" :disabled="lockUi || !file" @click="uploadLocal">
              {{ busy === "upload" ? (uploadPercent === 100 ? "校验解包中…" : `上传中 ${uploadPercent ?? 0}%`) : "上传并解包" }}
            </button>
            <button v-if="file" class="btn btn-ghost" type="button" :disabled="lockUi" @click="resetFile">重新选择</button>
          </div>
          <div
            v-if="busy === 'upload' && uploadPercent !== null"
            class="upload-progress"
            role="progressbar"
            :aria-valuenow="uploadPercent"
            aria-valuemin="0"
            aria-valuemax="100"
          >
            <div class="upload-progress-bar" :style="{ width: `${uploadPercent}%` }"></div>
            <span class="upload-progress-text">{{ uploadPercent === 100 ? "校验解包中…" : `${uploadPercent}%` }}</span>
          </div>
          <p class="muted card-note">
            没有接入主服务端时用：选 CI 发布的整包 testsystem-&lt;版本&gt;-&lt;平台&gt;.zip（或 .tar.gz），
            比如 testsystem-0.16.0-windows-x64.zip。上传后自动校验并解包到程序目录外面；包里只有程序，不带任何数据或配置。
            文件名要符合规则、平台与本机一致、版本要比当前新。
          </p>
        </div>
      </div>

      <div v-if="isAdmin && status.leftovers.length" class="card">
        <div class="card-head">
          <h3>更新留下的目录</h3>
          <span class="muted">在程序目录旁边，确认用不着了再删</span>
        </div>
        <div class="card-body">
          <ul class="leftover-list">
            <li v-for="item in status.leftovers" :key="item.path" class="leftover">
              <div class="leftover-main">
                <div class="leftover-title">
                  <span class="badge" :class="item.kind === 'kept' ? 'badge-warning' : 'badge-pending'">{{ leftoverKindLabels[item.kind] || item.kind }}</span>
                  <code class="path">{{ item.path }}</code>
                </div>
                <span class="muted">{{ item.note }}</span>
              </div>
              <button
                v-if="leftoverDeletable(item)"
                class="btn btn-danger-ghost btn-small"
                type="button"
                :disabled="lockUi"
                @click="removeLeftover(item)"
              >
                删除
              </button>
            </li>
          </ul>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.pre-wrap {
  white-space: pre-wrap;
}
.check-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}
.badge-muted {
  background: var(--surface-muted, #eee);
  color: var(--text-muted, #666);
}
.empty-hint {
  color: var(--text-muted, #666);
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 12px 18px;
  border-bottom: 1px solid var(--border);
}
.card-head h3 { font-size: 14px; font-weight: 600; }
.head-badges { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.muted { color: var(--text-3); font-size: 12.5px; }
.path {
  font-family: var(--font-mono);
  font-size: 12.5px;
  overflow-wrap: anywhere;
  word-break: break-all;
}
.card-note { margin: 12px 0 0; line-height: 1.6; }
.path-list {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 6px 14px;
  margin: 0;
  align-items: baseline;
}
.path-list dt { color: var(--text-3); font-size: 12.5px; white-space: nowrap; }
.path-list dd { margin: 0; min-width: 0; }
.local-ready {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin: 0 0 12px;
  font-size: 13px;
}
.upload-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.file-name {
  display: inline-block;
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.upload-progress { position: relative; height: 18px; border-radius: 999px; background: var(--surface-3); overflow: hidden; margin-top: 10px; }
.upload-progress-bar { height: 100%; background: var(--primary); transition: width .15s; }
.upload-progress-text { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 10.5px; color: var(--text); }
.leftover-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.leftover {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.leftover-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.leftover-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
@media (max-width: 720px) {
  .card-head { padding: 12px 14px; }
  .metric-grid { grid-template-columns: 1fr; }
  .path-list { grid-template-columns: 1fr; }
  .file-name { max-width: 200px; }
}
</style>
