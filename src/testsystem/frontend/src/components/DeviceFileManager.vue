<script setup lang="ts">
/**
 * 设备文件管理：手动控制页「文件」标签顶部，浏览机器 SD 卡目录、新建文件夹、从本机上传文件。
 * 版式对齐 Makera Studio「文件存储」页：路径面包屑 + 名称 / 修改日期 / 大小 三列。
 *
 * - 列目录用 GET /api/manual/carvera/files：只用当前手动连接，没连接不建连；
 * - 上传用 POST /api/manual/carvera/files/upload：请求体是文件原始字节，多个文件排队逐个传；
 *   传完刷新目录并核对文件确实出现在列表里（文件名不被机器支持时，设备可能把它存成别的名字）；
 * - 新建文件夹复用 mkdir 指令；点文件行把路径带给下方的下载 / 删除 / 重命名指令卡（只回填，不执行）。
 */
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { ApiError, api } from "../lib/api";
import { formatFileSize } from "../lib/format";
import type { CarveraFileEntry } from "../lib/types";
import { connected, connection, currentOp, executeOp, isNotConnected, markDisconnected, sessionBusy } from "../stores/carveraConnection";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";

const FILES_API = "/api/manual/carvera/files";
const DEFAULT_DIR = "/sd/gcodes";
/** 机器不收的文件名字符（与后端上传校验一致） */
const BAD_NAME_CHARS = /[/\\:<>"|?*\u0000-\u001f\u007f]/;

type SortKey = "name" | "date" | "size";
type UploadState = "pending" | "uploading" | "done" | "error" | "skipped";
interface UploadTask { id: number; name: string; size: number; state: UploadState; message: string; startedAt: number }

const props = defineProps<{ active: boolean }>();
const emit = defineEmits<{ (event: "log", text: string, kind: string): void; (event: "select", path: string): void }>();

// ---------- 目录列表 ----------
const path = ref(DEFAULT_DIR);
const entries = ref<CarveraFileEntry[]>([]);
const loading = ref(false);
const error = ref("");
const selectedPath = ref("");
const sortKey = ref<SortKey>("name");
const sortDir = ref<1 | -1>(1);

// 请求序号：快速切换目录时，迟到的旧响应不得覆盖当前目录列表
let loadSeq = 0;

function describeError(err: unknown): string {
  if (isNotConnected(err)) {
    markDisconnected();
    return "设备未连接：请先连接设备";
  }
  // 服务端还是旧版本（前端已更新、后端没重启）：给出明确指引，不显示成一句看不懂的 404
  if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
    return "服务端还没加载文件管理接口：请重启服务后刷新页面";
  }
  return (err as Error).message || "读取目录失败";
}

/** 列出设备目录；返回是否成功。 */
async function load(target: string = path.value): Promise<boolean> {
  if (!connected.value) {
    entries.value = [];
    error.value = "";
    return false;
  }
  const seq = ++loadSeq;
  loading.value = true;
  error.value = "";
  try {
    const data = await api<{ path: string; entries: CarveraFileEntry[] }>(`${FILES_API}?path=${encodeURIComponent(target)}`);
    if (seq !== loadSeq) return false;
    path.value = data.path || target;
    entries.value = Array.isArray(data.entries) ? data.entries : [];
    selectedPath.value = "";
    return true;
  } catch (err) {
    if (seq !== loadSeq) return false;
    entries.value = [];
    selectedPath.value = "";
    error.value = describeError(err);
    return false;
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

function openDir(target: string) {
  if (locked.value || !connected.value || target === path.value) return;
  path.value = target;
  selectedPath.value = "";
  void load(target);
}

/** /sd/gcodes/Examples → [SD › gcodes › Examples]；最后一段是当前目录。 */
const crumbs = computed(() => {
  let current = "";
  const parts = path.value.split("/").filter(Boolean);
  return parts.map((part, index) => {
    current += `/${part}`;
    return { label: index === 0 ? part.toUpperCase() : part, path: current, last: index === parts.length - 1 };
  });
});
const parentPath = computed(() => {
  const index = path.value.lastIndexOf("/");
  return index > 0 ? path.value.slice(0, index) : "";
});

/** ls -s 的日期是 YYYYMMDDhhmmss；列表里显示到分钟，对不上的格式原样显示。 */
function formatDate(raw: unknown): string {
  const text = String(raw ?? "").trim();
  const match = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$/.exec(text);
  if (!match) return text || "—";
  return `${match[1]}-${match[2]}-${match[3]} ${match[4]}:${match[5]}`;
}
function fullDate(raw: unknown): string {
  const text = String(raw ?? "").trim();
  const match = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$/.exec(text);
  return match ? `${match[1]}-${match[2]}-${match[3]} ${match[4]}:${match[5]}:${match[6]}` : text;
}

function toggleSort(key: SortKey) {
  if (sortKey.value === key) sortDir.value = sortDir.value === 1 ? -1 : 1;
  else {
    sortKey.value = key;
    sortDir.value = 1;
  }
}

const sortedEntries = computed(() => {
  const key = sortKey.value;
  const dir = sortDir.value;
  return [...entries.value].sort((a, b) => {
    // 文件夹永远排在文件前面，不参与倒序
    if (a.directory !== b.directory) return a.directory ? -1 : 1;
    let compared = 0;
    if (key === "size") compared = (a.size || 0) - (b.size || 0);
    else if (key === "date") compared = String(a.date || "").localeCompare(String(b.date || ""));
    if (compared === 0) compared = a.name.localeCompare(b.name, "zh-CN", { numeric: true, sensitivity: "base" });
    return compared * dir;
  });
});
const countText = computed(() => {
  if (!connected.value || loading.value || error.value) return "";
  const folders = entries.value.filter((entry) => entry.directory).length;
  return `${folders} 个文件夹 · ${entries.value.length - folders} 个文件`;
});

function onEntryClick(entry: CarveraFileEntry) {
  if (!connected.value) return;
  if (entry.directory) {
    openDir(entry.path.replace(/\/+$/, "")); // 要列目录：openDir 里判断设备是否被传输占用
    return;
  }
  // 选中文件只是回填路径、不碰设备：传输进行中也允许
  selectedPath.value = entry.path;
  emit("select", entry.path);
}

// ---------- 新建文件夹 ----------
const creating = ref(false);
const newName = ref("");
const createBusy = ref(false);
const newInput = ref<HTMLInputElement | null>(null);

function startCreate() {
  if (locked.value || !connected.value) return;
  creating.value = true;
  newName.value = "";
  void nextTick(() => newInput.value?.focus());
}

/** 文件夹名校验：返回不通过的原因，通过返回空串。 */
function folderNameProblem(name: string): string {
  if (!name) return "请输入文件夹名称";
  if (name.startsWith(".")) return "文件夹名不能以点开头（机器的目录列表不显示点开头的名字）";
  if (/\s/.test(name)) return "文件夹名不能带空格（机器的 mkdir 指令按空格分隔参数）";
  if (BAD_NAME_CHARS.test(name)) return '文件夹名不能包含 / \\ : < > " | ? * 等字符';
  const lower = name.toLowerCase();
  if (entries.value.some((entry) => entry.name.replace(/\/+$/, "").toLowerCase() === lower)) return "当前目录下已有同名的文件或文件夹";
  return "";
}

async function confirmCreate() {
  const name = newName.value.trim();
  const problem = folderNameProblem(name);
  if (problem) {
    toast(problem, "error");
    return;
  }
  const target = `${path.value}/${name}`;
  createBusy.value = true;
  const outcome = await executeOp("mkdir", { path: target });
  createBusy.value = false;
  if (!outcome.ok) {
    emit("log", `新建文件夹 ${target}\n→ 失败：${outcome.message}`, "error");
    toast(`新建文件夹失败：${outcome.message}`, "error");
    return;
  }
  creating.value = false;
  emit("log", `新建文件夹 ${target} → ok`, "ok");
  toast(`已创建文件夹 ${name}`, "success");
  await load();
}

// ---------- 上传：本机选中的文件排队逐个传到当前目录 ----------
const tasks = ref<UploadTask[]>([]);
const fileInput = ref<HTMLInputElement | null>(null);
const uploading = computed(() => tasks.value.some((task) => task.state === "pending" || task.state === "uploading"));
/** 设备正在做文件传输（从这里发起的、或下方指令卡发起的都算）：传输期间固件不处理普通指令，目录请求得等它结束 */
const transferring = computed(() => sessionBusy.value && (currentOp.value === "upload_file" || currentOp.value === "download_file"));
/** 上传 / 新建 / 设备传输进行中：导航、刷新、再次新建都先停住，避免目录请求撞上正在占用设备的文件传输 */
const locked = computed(() => uploading.value || createBusy.value || transferring.value);

const now = ref(Date.now());
let clock = 0;
watch(uploading, (busy) => {
  window.clearInterval(clock);
  if (busy) clock = window.setInterval(() => { now.value = Date.now(); }, 500);
});
onUnmounted(() => window.clearInterval(clock));

function elapsedText(task: UploadTask): string {
  return task.startedAt ? `${Math.max(0, (now.value - task.startedAt) / 1000).toFixed(1)} s` : "";
}

function pickFiles() {
  if (locked.value || !connected.value) return;
  fileInput.value?.click();
}

function onFilesPicked(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  input.value = ""; // 清掉选择：下次选同一个文件也会触发 change
  if (files.length) void uploadFiles(files);
}

async function uploadFiles(files: File[]) {
  if (locked.value || !connected.value) return;
  const directory = path.value;
  // 设备上的同名文件会被直接覆盖：先问一次，取消则跳过这些文件
  const existing = new Set(entries.value.filter((entry) => !entry.directory).map((entry) => entry.name.toLowerCase()));
  const clashing = files.filter((file) => existing.has(file.name.toLowerCase()));
  let allowed = files;
  if (clashing.length) {
    const ok = await confirmDialog({
      title: "覆盖同名文件？",
      message: `设备上已有同名文件，上传会直接覆盖：${clashing.map((file) => file.name).join("、")}`,
      confirmLabel: "覆盖上传",
      danger: true,
    });
    if (!ok) allowed = files.filter((file) => !clashing.includes(file));
  }
  if (!connected.value || path.value !== directory) return; // 确认框开着的时候连接或目录变了
  tasks.value = files.map((file, index) => ({
    id: index,
    name: file.name,
    size: file.size,
    state: allowed.includes(file) ? "pending" : "skipped",
    message: allowed.includes(file) ? "" : "已跳过（未覆盖同名文件）",
    startedAt: 0,
  }));
  let done = 0;
  let failed = 0;
  for (const task of tasks.value) {
    if (task.state !== "pending") continue;
    const file = files[task.id];
    task.state = "uploading";
    task.startedAt = now.value = Date.now();
    try {
      await api(`${FILES_API}/upload?path=${encodeURIComponent(directory)}&name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        body: file,
      });
      task.state = "done";
      task.message = "已上传";
      done += 1;
      emit("log", `上传 ${file.name} → ${directory}/${file.name}（${formatFileSize(file.size)}）`, "ok");
    } catch (err) {
      const message = describeError(err);
      task.state = "error";
      task.message = message;
      failed += 1;
      emit("log", `上传 ${file.name}\n→ 失败：${message}`, "error");
      if (isNotConnected(err)) {
        // 连接断了：后面排队的不再传
        for (const rest of tasks.value) {
          if (rest.state === "pending") {
            rest.state = "error";
            rest.message = "连接已断开，未上传";
            failed += 1;
          }
        }
        break;
      }
    }
  }
  // 连接断了：后面排队的不再传，页面已回到未连接状态
  if (!connected.value) {
    toast("连接已断开，上传已中断", "error");
    return;
  }
  // 传完刷新目录，并核对每个「成功」的文件真的出现在设备目录里
  const listed = await load();
  if (listed && path.value === directory) {
    const onDevice = new Set(entries.value.filter((entry) => !entry.directory).map((entry) => entry.name.toLowerCase()));
    for (const task of tasks.value) {
      if (task.state === "done" && !onDevice.has(task.name.toLowerCase())) {
        task.state = "error";
        task.message = "设备目录里没有找到这个文件（文件名可能不被机器支持）";
        done -= 1;
        failed += 1;
      }
    }
  }
  if (failed) toast(`上传完成：${done} 个成功，${failed} 个未成功`, "error");
  else if (done) toast(`已上传 ${done} 个文件到 ${directory}`, "success");
}

function taskText(task: UploadTask): string {
  if (task.state === "uploading") return `上传中 · ${elapsedText(task)}`;
  return task.message;
}

// 进入「文件」标签、连上或换了设备时列出当前目录；断开后清空。
// 放在最后：immediate 回调会同步执行，上面用到的状态必须都已建好。
let lastConnection = "";
watch([() => props.active, connected, () => connection.value.connected_at], ([active, isConnected]) => {
  if (!isConnected) {
    entries.value = [];
    selectedPath.value = "";
    tasks.value = [];
    error.value = "";
    path.value = DEFAULT_DIR;
    lastConnection = "";
    return;
  }
  const key = String(connection.value.connected_at || "");
  if (key !== lastConnection) {
    // 新连上（或直接换了另一台设备）：回到默认目录，上台设备的路径与上传任务不带过来
    lastConnection = key;
    path.value = DEFAULT_DIR;
    tasks.value = [];
  }
  if (active && !locked.value) void load();
}, { immediate: true });

// 下方指令卡发起的文件传输结束后（进标签时它还在传、当时没法列目录）：补一次列目录
watch(transferring, (busy) => {
  if (!busy && props.active && connected.value && !uploading.value) void load();
});
</script>

<template>
  <div class="fm">
    <input ref="fileInput" type="file" multiple class="fm-file-input" aria-hidden="true" tabindex="-1" @change="onFilesPicked">
    <div class="fm-bar">
      <nav class="fm-crumbs" aria-label="当前目录">
        <template v-for="crumb in crumbs" :key="crumb.path">
          <span v-if="crumb.path !== '/sd'" class="fm-sep">›</span>
          <button type="button" class="fm-crumb" :class="{ cur: crumb.last }" :disabled="locked || crumb.last" :title="crumb.path" @click="openDir(crumb.path)">{{ crumb.label }}</button>
        </template>
      </nav>
      <button type="button" class="fm-icon" title="上级目录" :disabled="locked || !parentPath" @click="openDir(parentPath)">↑</button>
      <button type="button" class="fm-icon" title="刷新" :disabled="locked || loading" @click="load()">⟳</button>
    </div>
    <div class="fm-tools">
      <button type="button" class="btn btn-secondary btn-small" :disabled="!connected || locked" @click="startCreate">新建文件夹</button>
      <button type="button" class="btn btn-secondary btn-small" :disabled="!connected || locked" @click="pickFiles">上传</button>
      <span class="fm-count">{{ countText }}</span>
    </div>
    <div class="fm-head" role="row">
      <button type="button" :class="{ on: sortKey === 'name' }" @click="toggleSort('name')">名称<i v-if="sortKey === 'name'">{{ sortDir > 0 ? "▲" : "▼" }}</i></button>
      <button type="button" :class="{ on: sortKey === 'date' }" @click="toggleSort('date')">修改日期<i v-if="sortKey === 'date'">{{ sortDir > 0 ? "▲" : "▼" }}</i></button>
      <button type="button" :class="{ on: sortKey === 'size' }" @click="toggleSort('size')">大小<i v-if="sortKey === 'size'">{{ sortDir > 0 ? "▲" : "▼" }}</i></button>
    </div>
    <div class="fm-list">
      <form v-if="creating" class="fm-new" @submit.prevent="confirmCreate">
        <input ref="newInput" v-model="newName" class="fm-input" placeholder="文件夹名称" maxlength="64" spellcheck="false" aria-label="新建文件夹名称" @keydown.esc.prevent="creating = false">
        <button type="submit" class="btn btn-primary btn-small" :disabled="createBusy || !newName.trim()">创建</button>
        <button type="button" class="btn btn-secondary btn-small" :disabled="createBusy" @click="creating = false">取消</button>
      </form>
      <button
        v-for="entry in sortedEntries"
        :key="entry.path"
        type="button"
        class="fm-row"
        :class="{ dir: entry.directory, sel: selectedPath === entry.path }"
        :title="entry.directory ? `打开文件夹 ${entry.path}` : `选中 ${entry.path}`"
        :disabled="!connected || (entry.directory && locked)"
        @click="onEntryClick(entry)"
      >
        <span class="fm-name">
          <svg v-if="entry.directory" class="fm-ico" viewBox="0 0 16 14" aria-hidden="true"><path d="M1 2.5A1.5 1.5 0 0 1 2.5 1h3.6c.4 0 .8.2 1.1.5L8.5 2.7h5A1.5 1.5 0 0 1 15 4.2v7.3a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 1 11.5z" /></svg>
          <svg v-else class="fm-ico" viewBox="0 0 12 14" aria-hidden="true"><path d="M2 1h4.6L11 5.4v7.1a.5.5 0 0 1-.5.5h-8a.5.5 0 0 1-.5-.5V1.5a.5.5 0 0 1 .5-.5z" /></svg>
          <span class="fm-name-text">{{ entry.directory ? entry.name.replace(/\/+$/, "") : entry.name }}</span>
        </span>
        <span class="fm-date" :title="fullDate(entry.date)">{{ formatDate(entry.date) }}</span>
        <span class="fm-size">{{ formatFileSize(entry.size || 0) }}</span>
      </button>
      <p v-if="loading" class="fm-empty">读取目录…</p>
      <p v-else-if="error" class="fm-empty bad">{{ error }}</p>
      <p v-else-if="!connected" class="fm-empty">连接设备后可浏览和上传文件</p>
      <p v-else-if="!sortedEntries.length" class="fm-empty">空文件夹</p>
    </div>
    <div v-if="tasks.length" class="fm-tasks">
      <div class="fm-tasks-head">
        <span>传输任务</span>
        <button v-if="!uploading" type="button" class="fm-link" @click="tasks = []">清除</button>
      </div>
      <div v-for="task in tasks" :key="task.id" class="fm-task" :class="task.state" :title="task.message || task.name">
        <span class="fm-task-name">{{ task.name }}</span>
        <span class="fm-task-size">{{ formatFileSize(task.size) }}</span>
        <span class="fm-task-state">{{ taskText(task) }}</span>
      </div>
    </div>
    <p class="fm-tip">{{ selectedPath ? `已选 ${selectedPath.split("/").pop()} · 路径已带入下方下载 / 删除 / 重命名指令卡` : "点文件夹进入 · 点文件把路径带到下方指令卡" }}</p>
  </div>
</template>

<style scoped>
.fm { display: flex; flex-direction: column; flex: none; margin-bottom: 10px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); min-width: 0; }
.fm-file-input { display: none; }

/* 路径行：面包屑 + 上级 / 刷新 */
.fm-bar { display: flex; align-items: center; gap: 3px; padding: 6px 8px 0; min-width: 0; }
.fm-crumbs { display: flex; align-items: center; flex-wrap: wrap; gap: 1px; min-width: 0; flex: 1; font: 600 12px var(--mono); }
.fm-crumb { height: 22px; padding: 0 5px; border-radius: 5px; color: var(--primary-strong); white-space: nowrap; }
.fm-crumb:hover:not(:disabled):not(.cur) { background: var(--surface-3); }
.fm-crumb.cur { color: var(--text); cursor: default; }
.fm-sep { color: var(--text-4); }
.fm-icon { flex: none; width: 24px; height: 24px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--text-2); font-size: 12px; line-height: 1; }
.fm-icon:hover:not(:disabled) { border-color: var(--text-3); color: var(--text); }
.fm-icon:disabled { opacity: .4; cursor: not-allowed; }

.fm-tools { display: flex; align-items: center; gap: 6px; padding: 6px 8px; }
.fm-count { margin-left: auto; color: var(--text-3); font-size: 11px; white-space: nowrap; }

/* 表头与行：名称自适应，日期（2026-06-01 12:00）/ 大小定宽 */
.fm-head, .fm-row { display: grid; grid-template-columns: minmax(0, 1fr) 106px 48px; align-items: center; column-gap: 6px; padding: 0 8px; }
.fm-head { height: 24px; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); }
.fm-head button { display: flex; align-items: center; gap: 3px; height: 100%; color: var(--text-3); font-size: 11px; font-weight: 600; white-space: nowrap; }
.fm-head button:last-child { justify-content: flex-end; }
.fm-head button.on { color: var(--text); }
.fm-head button i { color: var(--primary); font-size: 8px; font-style: normal; }
.fm-list { max-height: 232px; overflow-y: auto; padding: 4px 0; scrollbar-width: thin; }
.fm-row { width: 100%; height: 28px; color: var(--text); font-size: 12px; text-align: left; }
.fm-row:hover:not(:disabled) { background: var(--surface-3); }
.fm-row.sel { background: var(--primary-soft); box-shadow: inset 2px 0 0 var(--primary); }
.fm-row:disabled { cursor: default; }
.fm-name { display: flex; align-items: center; gap: 6px; min-width: 0; }
.fm-name-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fm-row.dir .fm-name { color: var(--primary-strong); font-weight: 600; }
.fm-ico { flex: none; width: 14px; height: 14px; fill: var(--text-3); }
.fm-row.dir .fm-ico { fill: var(--primary); }
.fm-date, .fm-size { color: var(--text-3); font: 11px var(--mono); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.fm-size { text-align: right; font-variant-numeric: tabular-nums; }

/* 新建文件夹：列表顶部一行就地输入 */
.fm-new { display: flex; align-items: center; gap: 6px; padding: 2px 6px 6px; }
.fm-input { flex: 1; min-width: 0; height: 28px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12px; outline: none; transition: border-color .12s, box-shadow .12s; }
.fm-input::placeholder { color: var(--text-4); }
.fm-input:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }

.fm-empty { margin: 0; padding: 18px 10px; color: var(--text-3); font-size: 12px; text-align: center; }
.fm-empty.bad { color: var(--fail); word-break: break-all; }

/* 传输任务 */
.fm-tasks { border-top: 1px solid var(--border); padding: 5px 8px 2px; }
.fm-tasks-head { display: flex; align-items: center; justify-content: space-between; color: var(--text-3); font-size: 11px; font-weight: 600; }
.fm-link { color: var(--primary-strong); font-size: 11.5px; padding: 1px 6px; border-radius: 5px; }
.fm-link:hover { background: var(--surface-3); }
.fm-task { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; align-items: center; column-gap: 8px; padding: 3px 0; font-size: 11.5px; }
.fm-task-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-2); }
.fm-task-size, .fm-task-state { white-space: nowrap; color: var(--text-3); font: 11px var(--mono); }
.fm-task.done .fm-task-state { color: var(--pass); }
.fm-task.uploading .fm-task-state { color: var(--running); }
.fm-task.error .fm-task-state { color: var(--fail); }

.fm-tip { margin: 0; padding: 5px 8px 7px; border-top: 1px dashed var(--border); color: var(--text-3); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
