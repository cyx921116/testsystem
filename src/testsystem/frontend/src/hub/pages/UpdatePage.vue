<script setup lang="ts">
/**
 * 系统更新（仅管理员）：上传发布更新包给终端、从 GitHub Releases 拉取、用已发布的包安装本机。
 *
 * 更新包就是 CI 发布的整包（testsystem-<版本>-<平台>.zip|.tar.gz），里面只有程序、不带任何数据或配置；
 * 每个平台只留一份当前发布的包，重新上传即替换。终端后台自动检查下载、管理员在终端上确认安装；
 * 这里看的是发布侧和本机自更新（安装前先留一份数据快照；只替换程序目录，数据目录与配置不动；
 * 起不来自动回滚）。更新留下的旧程序目录列在这里，确认用不着了再删。
 * 「终端版本」列出每台终端握手时上报的程序版本，谁还在旧版一目了然（仅厂内主服务端）。
 */
import { computed, reactive, ref, watch } from "vue";
import { api } from "../../lib/api";
import {
  discardUpdateLeftover,
  leftoverDeletable,
  leftoverKindLabels,
  updateFailureText,
  waitForUpdatedService,
  type LastInstall,
  type UpdateLeftover,
} from "../../lib/update";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import { clip, fmtBytes, fmtTime } from "../format";
import { usePolling } from "../composables/usePolling";
import { hubConsole } from "../stores/console";
import Panel from "../components/Panel.vue";
import PasswordInput from "../../components/PasswordInput.vue";

interface UpdatePackage {
  id: number;
  platform: string;
  version: string;
  filename: string;
  size: number;
  sha256: string;
  notes: string;
  published_by: string;
  published_at: string;
}

interface UpdateOverview {
  version: string;
  platform: string;
  frozen: boolean;
  packages: UpdatePackage[];
  installable: UpdatePackage | null;
  github: { repo: string; proxy: string; has_token: boolean };
  /** 数据目录：更新只换程序目录，这里的东西不动 */
  data_dir: string;
  /** 更新留下的目录（上一版程序、含数据的旧目录、起不来已回滚的那一版） */
  leftovers: UpdateLeftover[];
  last_install: LastInstall | null;
}

interface HubDeviceRow {
  station_code: string;
  name: string;
  device_id: string;
  app_version: string;
  enabled: boolean;
  last_seen_at: string;
}

/** 版本比较：按点分段取数字（与后端一致），装不了非数字段的语义 */
function versionKey(version: string): number[] {
  return String(version || "").replace(/^v/i, "").split(".").map((part) => {
    const digits = /^\d+/.exec(part.trim());
    return digits ? Number(digits[0]) : 0;
  });
}

function isNewer(candidate: string, current: string): boolean {
  const a = versionKey(candidate);
  const b = versionKey(current);
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    const left = a[index] ?? 0;
    const right = b[index] ?? 0;
    if (left !== right) return left > right;
  }
  return false;
}

const { data, loading, busy, error, refresh } = usePolling<UpdateOverview>(() => api<UpdateOverview>("/api/update"), 5000, () => []);

// ---------- 终端版本（仅厂内主服务端） ----------

const devices = ref<HubDeviceRow[]>([]);

async function loadTerminals() {
  if (hubConsole.cloud) return;
  try {
    devices.value = await api<HubDeviceRow[]>("/api/hub/devices");
  } catch {
    // 列表失败不阻塞主面板
  }
}

const windowsPackage = computed(() => data.value?.packages.find((item) => item.platform === "windows-x64") ?? null);

const deviceRows = computed(() => devices.value.map((device) => {
  const target = windowsPackage.value?.version ?? "";
  const own = device.app_version || "";
  let state = "—";
  if (own && target) {
    if (own === target) state = "已是最新";
    else if (isNewer(target, own)) state = "版本过旧";
    else state = "比已发布包还新";
  }
  return { ...device, update_state: state, stale: state === "版本过旧" };
}));

void loadTerminals();

// ---------- 上传 ----------

const form = reactive({ file: null as File | null, notes: "" });
const fileField = ref<HTMLInputElement | null>(null);
const uploadPercent = ref(0);
const uploading = ref(false);

function pick(event: Event) {
  form.file = (event.target as HTMLInputElement).files?.[0] ?? null;
}

function resetFile() {
  form.file = null;
  form.notes = "";
  uploadPercent.value = 0;
  if (fileField.value) fileField.value.value = "";
}

/** 带进度条的上传：请求体是包的原始字节，元信息走查询参数（与固件上传同形） */
function uploadPackage(file: File, notes: string, onProgress: (percent: number) => void): Promise<{ message: string }> {
  const query = new URLSearchParams({ name: file.name, notes });
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", `/api/update/upload?${query.toString()}`);
    request.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100));
    };
    request.onerror = () => reject(new Error("上传中断：网络断开或服务重启，请重新上传"));
    request.onload = () => {
      let payload: { message?: string; detail?: unknown } | null = null;
      try {
        payload = JSON.parse(request.responseText);
      } catch {
        payload = null;
      }
      if (request.status >= 200 && request.status < 300) {
        resolve({ message: payload?.message || "更新包已发布" });
        return;
      }
      if (request.status === 401) {
        reject(new Error("登录已失效：请重新登录后再上传"));
        return;
      }
      const detail = payload?.detail;
      reject(new Error(
        typeof detail === "string" ? detail
          : Array.isArray(detail) ? detail.map((item: { msg?: string }) => item.msg ?? "").join("；")
            : `上传失败（HTTP ${request.status}）`,
      ));
    };
    request.send(file);
  });
}

async function submitUpload() {
  const file = form.file;
  if (!file) {
    toast("先选择更新包文件（testsystem-<版本>-<平台>.zip / .tar.gz）");
    return;
  }
  uploading.value = true;
  uploadPercent.value = 0;
  try {
    const result = await uploadPackage(file, form.notes.trim(), (percent) => {
      uploadPercent.value = percent;
    });
    toast(result.message, "success");
    resetFile();
    await refresh();
    void loadTerminals();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    uploading.value = false;
  }
}

async function removePackage(item: UpdatePackage) {
  const ok = await confirmDialog({
    title: "撤销更新包",
    message: `撤销平台 ${item.platform} 的 v${item.version}？各终端下次检查会回到「已是最新」，已下载未安装的包留在终端上不受影响。`,
    confirmLabel: "撤销",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/update/${encodeURIComponent(item.platform)}`, { method: "DELETE" });
    toast("已撤销", "success");
    await refresh();
    void loadTerminals();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

// ---------- GitHub 拉取 ----------

const github = reactive({ repo: "", token: "", proxy: "", tag: "", platform: "" });
const githubSaving = ref(false);
const pulling = ref(false);
const githubDirty = ref(false);

// 第一次拿到配置时填进表单（之后不覆盖用户在填的内容）
watch(data, (value) => {
  if (!value || githubDirty.value) return;
  github.repo = value.github.repo;
  github.proxy = value.github.proxy;
}, { immediate: true });

function markDirty() {
  githubDirty.value = true;
}

async function saveGithub() {
  githubSaving.value = true;
  try {
    const body: Record<string, unknown> = { repo: github.repo.trim(), proxy: github.proxy.trim() };
    if (github.token.trim()) body.token = github.token.trim();
    const result = await api<{ repo: string; proxy: string; has_token: boolean }>("/api/update/github/config", { method: "PUT", body });
    github.repo = result.repo;
    github.proxy = result.proxy;
    github.token = "";
    githubDirty.value = false;
    toast("GitHub 拉取配置已保存", "success");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    githubSaving.value = false;
  }
}

async function pullFromGithub() {
  pulling.value = true;
  try {
    const body: Record<string, unknown> = {};
    if (github.tag.trim()) body.tag = github.tag.trim();
    if (github.platform.trim()) body.platform = github.platform.trim();
    const result = await api<{ message: string }>("/api/update/github/pull", { method: "POST", body });
    toast(result.message, "success");
    github.tag = "";
    await refresh();
    void loadTerminals();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    pulling.value = false;
  }
}

// ---------- 本机自更新 ----------

const waiting = ref(false);
const waitingNote = ref("");

const installBlocked = computed(() => {
  const value = data.value;
  if (!value) return "";
  if (!value.installable) return "没有比自己新的更新包";
  if (!value.frozen) return "当前是源码运行（或容器），不支持在线自更新";
  return "";
});

async function installSelf() {
  const target = data.value?.installable?.version ?? "";
  const ok = await confirmDialog({
    title: "安装本机更新",
    message: `将把这台服务端更新到 v${target} 并自动重启（通常一两分钟），期间控制台与终端的同步会短暂中断并自动恢复。\n`
      + "安装前会先把数据整体备份一份（备份数据库与数据目录下的全部现网数据；备份不了就不会安装）。"
      + "更新只替换程序目录，数据目录与配置文件原样保留；新版本起不来会自动回滚，并用这份备份还原数据。确定继续？",
    confirmLabel: "安装并重启",
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string; target_version: string }>("/api/update/install-self", { method: "POST" });
    toast(result.message, "success");
    waiting.value = true;
    // 自动回滚了就不再干等：拿到失败记录直接显示原因
    const failed = await waitForUpdatedService({
      target: result.target_version,
      note: (text) => {
        waitingNote.value = text;
      },
      lastInstall: async () => {
        try {
          return (await api<UpdateOverview>("/api/update")).last_install;
        } catch {
          return null;
        }
      },
    });
    waiting.value = false;
    if (failed) toast(`安装没有成功：${updateFailureText(failed)}`, "error");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
    waiting.value = false;
  }
}

// ---------- 更新留下的目录 ----------

const removing = ref("");

async function removeLeftover(item: UpdateLeftover) {
  const ok = await confirmDialog({
    title: "删除这个目录？",
    message: `${item.path}\n${item.note}。\n删除后无法恢复。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  removing.value = item.path;
  try {
    const result = await discardUpdateLeftover(item);
    toast(result.message || "已删除", "success");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    removing.value = "";
  }
}
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h2>系统更新</h2>
        <p>上传或从 GitHub 拉取新版本的更新包发布给终端；本机也可以用已发布的包自更新。</p>
      </div>
    </div>

    <div class="grid">
      <Panel title="本机版本与自更新" :loading="loading" :error="error" :busy="busy" :keep-content="!!data" class="span-2">
        <template #default>
          <!-- 服务重启那几秒轮询会失败：有旧数据时内容照旧显示（等重启的提示不能被错误态顶掉） -->
          <div v-if="waiting" class="callout warn">{{ waitingNote }}</div>
          <div v-if="data?.last_install" class="callout" :class="data.last_install.status === 'ok' ? 'ok' : 'fail'">
            <template v-if="data.last_install.status === 'ok'">
              上次自更新成功：已更新到 v{{ data.last_install.target }}（{{ fmtTime(data.last_install.at) }}）。
            </template>
            <template v-else>
              上次自更新失败（目标 v{{ data.last_install.target }}，{{ fmtTime(data.last_install.at) }}）：{{ updateFailureText(data.last_install) }}
              <template v-if="data.last_install.backup">。安装前留的数据快照：<code class="wrap">{{ data.last_install.backup }}</code></template>
            </template>
          </div>
          <div v-if="data" class="version-row">
            <div class="version-box">
              <span class="version-label">当前版本</span>
              <strong>v{{ data.version }}</strong>
              <span class="muted">{{ data.platform }} · {{ data.frozen ? "打包版" : "源码 / 容器" }}</span>
            </div>
            <div class="version-box">
              <span class="version-label">本机可安装</span>
              <strong>{{ data.installable ? `v${data.installable.version}` : "无" }}</strong>
              <span v-if="data.installable" class="muted">{{ fmtBytes(data.installable.size) }}</span>
              <span v-else class="muted">没有比自己新的更新包</span>
            </div>
          </div>
          <div v-if="data?.installable" class="actions">
            <button class="primary" :disabled="waiting" :title="installBlocked" @click="installSelf">安装本机更新并重启</button>
            <span v-if="installBlocked" class="muted">{{ installBlocked }}</span>
          </div>
          <p v-if="data && !data.frozen" class="muted">
            源码 / 容器里跑的服务端不支持自更新：源码用 git pull，容器拉新镜像重建。
          </p>
          <div v-if="data?.frozen" class="stack info-block">
            <p class="muted">
              数据目录：<code class="wrap">{{ data.data_dir }}</code>。自更新只替换程序目录，这里的数据与配置文件不动；
              安装前会先把数据整体备份一份到它的 backups 里（备份不了就不装），新版本起不来自动回滚。
            </p>
            <div v-if="data.leftovers.length" class="leftovers">
              <span class="muted">更新留下的目录（在程序目录旁边，确认用不着了再删）：</span>
              <ul class="leftover-list">
                <li v-for="item in data.leftovers" :key="item.path" class="leftover">
                  <div class="leftover-main">
                    <div class="leftover-title">
                      <span class="badge" :class="item.kind === 'kept' ? 'badge-warning' : 'badge-pending'">{{ leftoverKindLabels[item.kind] || item.kind }}</span>
                      <code class="wrap">{{ item.path }}</code>
                    </div>
                    <span class="muted">{{ item.note }}</span>
                  </div>
                  <button
                    v-if="leftoverDeletable(item)"
                    class="btn btn-danger-ghost btn-small"
                    type="button"
                    :disabled="removing !== ''"
                    @click="removeLeftover(item)"
                  >
                    删除
                  </button>
                </li>
              </ul>
            </div>
          </div>
        </template>
      </Panel>

      <Panel title="从 GitHub Releases 拉取" :loading="loading" :error="error" :busy="busy">
        <template #default>
          <div v-if="data" class="stack">
            <label class="field">
              <span>仓库（owner/name）</span>
              <input v-model="github.repo" placeholder="cyx921116/PythonPro-test" @input="markDirty" />
            </label>
            <label class="field">
              <span>访问 token（私仓下载用{{ data.github.has_token ? "；已配置，留空保持不变" : "" }}）</span>
              <PasswordInput v-model="github.token" placeholder="留空保持不变" @input="markDirty" />
            </label>
            <label class="field">
              <span>代理（可选，http://…）</span>
              <input v-model="github.proxy" placeholder="http://127.0.0.1:7897" @input="markDirty" />
            </label>
            <div class="actions">
              <button class="ghost" :disabled="githubSaving" @click="saveGithub">{{ githubSaving ? "保存中…" : "保存配置" }}</button>
            </div>
            <hr class="rule" />
            <div class="row">
              <label class="field grow">
                <span>发布 tag（留空 = 最新发布）</span>
                <input v-model="github.tag" placeholder="v0.10.0" />
              </label>
              <label class="field grow">
                <span>平台（留空 = 本机平台{{ data.platform }}）</span>
                <input v-model="github.platform" placeholder="windows-x64 / linux-x64" />
              </label>
            </div>
            <div class="actions">
              <button class="primary" :disabled="pulling" @click="pullFromGithub">
                {{ pulling ? "正在拉取（可能要几分钟）…" : "拉取并发布" }}
              </button>
            </div>
          </div>
        </template>
      </Panel>

      <Panel title="上传更新包" :loading="false" class="span-2">
        <template #default>
          <div class="stack">
            <div class="row">
              <input ref="fileField" type="file" accept=".zip,.tar.gz,.gz" @change="pick" />
              <label class="field grow">
                <span>发布说明（可选，终端更新页可见）</span>
                <input v-model="form.notes" placeholder="本次更新内容" />
              </label>
            </div>
            <div class="actions">
              <button class="primary" :disabled="uploading || !form.file" @click="submitUpload">
                {{ uploading ? `上传中 ${uploadPercent}%` : "上传并发布" }}
              </button>
              <button v-if="form.file" class="ghost" :disabled="uploading" @click="resetFile">重新选择</button>
            </div>
            <p class="muted">
              命名必须是 testsystem-&lt;版本&gt;-&lt;平台&gt;.zip（或 .tar.gz，Linux 包），比如
              <code>testsystem-0.16.0-windows-x64.zip</code>；每个平台只留一份当前发布的包，重新上传即替换。
              包里只有程序，不带任何数据或配置：终端升级后接着用自己数据目录里的数据，流程、固件这些主数据以这里为准下发。
            </p>
          </div>
        </template>
      </Panel>

      <Panel title="已发布的更新包" :loading="loading" :error="error" :busy="busy" class="span-2">
        <template #default>
          <div v-if="data?.packages?.length" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>平台</th>
                <th>版本</th>
                <th>大小</th>
                <th>发布</th>
                <th>说明</th>
                <th />
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in data.packages" :key="item.id">
                <td><code>{{ item.platform }}</code></td>
                <td>v{{ item.version }}</td>
                <td>{{ fmtBytes(item.size) }}</td>
                <td>
                  {{ fmtTime(item.published_at) }}
                  <span v-if="item.published_by" class="muted">（{{ clip(item.published_by, 12) }}）</span>
                </td>
                <td class="wrap">{{ clip(item.notes || "—", 80) }}</td>
                <td class="right">
                  <button class="danger" :disabled="waiting" @click="removePackage(item)">撤销</button>
                </td>
              </tr>
            </tbody>
          </table>
          </div>
          <p v-else class="muted">还没有发布过更新包。上传一个或从 GitHub 拉取，各终端就会开始自动下载。</p>
        </template>
      </Panel>

      <Panel v-if="!hubConsole.cloud" title="终端版本" :loading="loading" class="span-2">
        <template #default>
          <div v-if="deviceRows.length" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>工站</th>
                <th>程序版本</th>
                <th>状态</th>
                <th>最近在线</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="device in deviceRows" :key="device.station_code">
                <td>{{ device.station_code }}<span v-if="device.name" class="muted">（{{ clip(device.name, 16) }}）</span></td>
                <td><code>{{ device.app_version || "未接入" }}</code></td>
                <td>
                  <span v-if="device.stale" class="warn-text">版本过旧</span>
                  <span v-else-if="device.update_state === '已是最新'" class="ok-text">已是最新</span>
                  <span v-else class="muted">{{ device.update_state }}</span>
                </td>
                <td>{{ device.last_seen_at ? fmtTime(device.last_seen_at) : "从未上线" }}</td>
              </tr>
            </tbody>
          </table>
          </div>
          <p v-else class="muted">还没有终端接入。终端接入后这里显示每台的程序版本（windows 平台的已发布包作为对照）。</p>
        </template>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.page-head h2 {
  margin: 0;
}
.grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
/* 全局 .grid > * 在 <=860 会强制 span 12；这里本页是独立的两栏网格，显式覆盖避免隐式列把卡片挤扁 */
.grid > * { min-width: 0; grid-column: auto; }
.span-2 {
  grid-column: 1 / -1;
}
/* 本机版本两块信息：独立命名，避免和全局指标卡 .kpi（container-type）冲突被压成窄条 */
.version-row {
  display: flex;
  gap: 12px 20px;
  flex-wrap: wrap;
}
.version-box {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 1 1 220px;
  min-width: 0;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: rgba(11, 20, 38, .55);
}
.version-label {
  font-size: 12px;
  color: var(--text-3, #888);
}
.version-box strong {
  font-size: 22px;
  font-family: var(--font-mono);
  line-height: 1.25;
  overflow-wrap: anywhere;
}
.stack {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.row {
  display: flex;
  gap: 10px;
  align-items: flex-end;
  flex-wrap: wrap;
}
.grow {
  flex: 1 1 180px;
  min-width: 0;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
}
.field span {
  color: var(--text-3, #888);
}
.actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.rule {
  border: none;
  border-top: 1px solid var(--line-2, #ddd);
}
.table {
  width: 100%;
  min-width: 560px;
  border-collapse: collapse;
  font-size: 13px;
}
.table th,
.table td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--line-2, #e3e3e3);
  vertical-align: top;
}
.table th {
  color: var(--text-3, #888);
  font-weight: 500;
}
.right {
  text-align: right;
}
.wrap {
  white-space: pre-wrap;
  word-break: break-all;
}
.muted {
  color: var(--text-3, #888);
  font-size: 12.5px;
}
.warn-text {
  color: var(--warn, #b26a00);
  font-weight: 600;
}
.ok-text {
  color: var(--pass, #2c8a4b);
  font-weight: 600;
}
.callout {
  padding: 8px 12px;
  border-radius: 8px;
  margin-bottom: 10px;
}
.callout.warn {
  background: var(--warning-soft, #fff4e0);
  color: var(--warning, #8a5a00);
}
.callout.ok {
  background: var(--pass-soft, rgba(52, 211, 153, .13));
  color: var(--pass, #2c8a4b);
}
.callout.fail {
  background: var(--fail-soft, rgba(251, 113, 133, .12));
  color: var(--fail, #c0392b);
}
.callout code {
  color: inherit;
}
.info-block {
  margin-top: 10px;
}
.leftovers {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.leftover-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.leftover {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.leftover-main {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.leftover-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}
button.primary,
button.ghost,
button.danger {
  cursor: pointer;
  border-radius: 8px;
  padding: 7px 14px;
  font-size: 13px;
  border: 1px solid var(--line-2, #ccc);
  background: var(--surface, #fff);
}
button.primary {
  background: var(--accent, #2f6fed);
  border-color: var(--accent, #2f6fed);
  color: #fff;
}
button.primary:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
button.danger {
  color: var(--fail, #c0392b);
  border-color: var(--fail-soft, #f3c3bd);
}
@media (max-width: 1000px) {
  .grid { grid-template-columns: 1fr; }
  .grid > *, .span-2 { grid-column: auto; }
}
@media (max-width: 720px) {
  .row > * { flex: 1 1 100%; min-width: 0; }
  .actions .btn { flex: 1 1 auto; }
}
</style>
