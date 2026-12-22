<script setup lang="ts">
/** 系统更新页：看当前版本，检查 / 自动接收主服务端下发的新版本，一键安装并重启。
 *
 * 检查与下载是后台自动的（每 30 分钟一轮，这里显示进度）；「安装并重启」由管理员触发：
 * 服务优雅停机后由更新脚本换目录（保留数据与配置）并拉起新版本，页面轮询健康检查等它回来，
 * 版本切过来后强制刷新一次（index.html 有强缓存，带时间戳参数绕开）。源码运行不支持安装。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { api } from "../lib/api";
import { formatFileSize, formatTime } from "../lib/format";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";

interface UpdatePackage {
  version: string;
  platform: string;
  size: number;
  sha256: string;
  notes: string;
  published_at: string;
}

interface UpdateStatus {
  version: string;
  platform: string;
  frozen: boolean;
  auto_check: boolean;
  phase: "idle" | "downloading" | "extracting" | "ready" | "installing";
  error: string;
  last_check_at: string;
  available: UpdatePackage | null;
  staged: { version: string; dir: string; release: string; staged_at: string } | null;
  last_install: { status: "ok" | "failed"; target: string; reason: string; at: string } | null;
}

const status = ref<UpdateStatus | null>(null);
const loading = ref(true);
const loadError = ref("");
const busy = ref("");
/** 安装已触发，正在等新版本起来 */
const waiting = ref(false);
const waitingNote = ref("");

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

const failureReasons: Record<string, string> = {
  "old-process-still-running": "旧服务进程没有按预期退出，未做改动",
  "swap-failed": "换目录失败（文件被占用？），已回滚",
  "swap-failed-rolled-back": "换目录失败，旧版本已恢复",
  "health-check-failed-rolled-back": "新版本没能正常启动，已自动回滚到旧版本",
  "health-check-wrong-version": "新版本起了但版本不对，需要人工检查（服务仍在运行）",
  interrupted: "安装过程被打断（断电/关机？），请重新安装",
  "version-mismatch": "重启后的版本与安装目标不一致，请重新检查更新",
};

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
    const result = await api<{ available: UpdatePackage | null; message: string }>("/api/update/check", { method: "POST" });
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

/** 等服务重启完成：轮询公开的健康检查，直到版本切到目标（或超时提示人工确认） */
async function waitForRestart(target: string): Promise<void> {
  waiting.value = true;
  waitingNote.value = "服务正在重启，页面马上会自动恢复…";
  const started = Date.now();
  const deadline = started + 4 * 60 * 1000;
  while (Date.now() < deadline) {
    await new Promise((resolve) => window.setTimeout(resolve, 2000));
    try {
      const response = await fetch(`/api/health?t=${Date.now()}`);
      if (response.ok) {
        const payload = await response.json();
        if (payload.version === target) {
          waitingNote.value = `已更新到 v${target}，正在刷新页面…`;
          window.setTimeout(() => {
            window.location.href = `/?v=${Date.now()}#/update`;
          }, 1200);
          return;
        }
        waitingNote.value = `服务已恢复（v${payload.version}），但还不是目标版本 ${target}：可能已自动回滚，稍后刷新查看失败原因`;
      }
    } catch {
      // 服务还没起来，继续等
    }
  }
  waitingNote.value = "等了 4 分钟还没看到新版本：服务可能在自动回滚，请稍后刷新本页查看安装结果";
}

async function install(): Promise<void> {
  const target = status.value?.staged?.version || status.value?.available?.version || "";
  const confirmed = await confirmDialog({
    title: "安装系统更新",
    message: `将安装 v${target} 并自动重启服务（通常一两分钟）。重启期间这台终端的页面会短暂断开并自动恢复；`
      + "请确认没有测试在执行、烧录台没有任务、老化通道已停止。确定继续？",
    confirmLabel: "安装并重启",
  });
  if (!confirmed) return;
  busy.value = "install";
  try {
    const result = await api<{ message: string; target_version: string }>("/api/update/install", { method: "POST" });
    toast(result.message || "正在安装", "success");
    busy.value = "";
    await waitForRestart(result.target_version);
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
    busy.value = "";
  }
}

let timer: number | undefined;
onMounted(async () => {
  await loadAll();
  timer = window.setInterval(() => {
    // 等重启期间不轮询状态（服务不在，轮询只会报连接失败）
    if (!waiting.value) void loadStatus();
  }, 5000);
});
onBeforeUnmount(() => {
  if (timer !== undefined) window.clearInterval(timer);
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <span class="eyebrow">SYSTEM UPDATE</span>
        <h2>系统更新</h2>
        <p>自动接收主服务端发布的新版本：后台下载校验，管理员确认后安装并重启。</p>
      </div>
      <div class="toolbar-actions">
        <span v-if="status" class="badge" :class="phaseBadge">{{ phaseLabels[status.phase] || status.phase }}</span>
        <button class="btn btn-ghost" :disabled="busy !== '' || waiting" @click="loadAll">刷新</button>
        <button class="btn" :disabled="busy !== '' || waiting" @click="checkNow">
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
          上次安装成功：已更新到 v{{ status.last_install.target }}（{{ formatTime(status.last_install.at) }}）。
        </template>
        <template v-else>
          上次安装失败（目标 v{{ status.last_install.target }}，{{ formatTime(status.last_install.at) }}）：
          {{ failureReasons[status.last_install.reason] || status.last_install.reason || "原因未知" }}。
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
            {{ status.available ? formatFileSize(status.available.size) : "主服务端没有发布更新" }}
          </span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status.last_check_at ? formatTime(status.last_check_at) : "—" }}</span>
          <span class="metric-label">上次检查</span>
          <span class="metric-sub">
            <label class="check-inline">
              <input
                type="checkbox"
                :checked="status.auto_check"
                :disabled="busy !== ''"
                @change="toggleAutoCheck"
              />
              自动检查（每 30 分钟）
            </label>
          </span>
        </div>
      </div>

      <div v-if="status.error" class="notice danger">
        <strong>下载/解包失败：</strong>{{ status.error }}（下一轮检查会自动重试，也可以再点「检查更新」）
      </div>

      <div v-if="status.available" class="card">
        <div class="card-head">
          <h3>可用更新 v{{ status.available.version }}</h3>
          <span class="badge" :class="phaseBadge">{{ phaseLabels[status.phase] || status.phase }}</span>
        </div>
        <div class="card-body">
          <p v-if="status.available.notes" class="pre-wrap">{{ status.available.notes }}</p>
          <p class="muted">
            发布于 {{ formatTime(status.available.published_at) }} · {{ formatFileSize(status.available.size) }}
            · SHA-256 <code>{{ status.available.sha256.slice(0, 16) }}…</code>
          </p>
          <p v-if="status.phase === 'downloading' || status.phase === 'extracting'" class="muted">
            正在后台下载并校验，完成后这里会出现「安装」按钮。
          </p>
          <div class="toolbar-actions">
            <button
              class="btn btn-primary"
              :disabled="busy !== '' || waiting || installBlocked !== ''"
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
        已是最新版本。主服务端发布新版本后，这里会在 30 分钟内自动出现（或点「检查更新」立即查看）。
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
.muted { color: var(--text-3); font-size: 12.5px; }
@media (max-width: 720px) {
  .card-head { padding: 12px 14px; }
  .metric-grid { grid-template-columns: 1fr; }
}
</style>
