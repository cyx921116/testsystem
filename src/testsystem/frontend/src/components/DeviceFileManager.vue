<script setup lang="ts">
/** 一体化设备文件管理：目录浏览、新建、上传/拖放上传、选中后的加工 / 下载 / 重命名 / 删除都在本面板完成。 */
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { ApiError, api, apiUpload } from "../lib/api";
import { formatFileSize } from "../lib/format";
import type { CarveraFileEntry } from "../lib/types";
import { connected, connection, currentOp, currentOpProgress, executeOp, isNotConnected, markDisconnected, sessionBusy } from "../stores/carveraConnection";
import { confirmDialog } from "../stores/confirm";
import { openLocalFilePicker } from "../stores/modals";
import { toast } from "../stores/toast";

const FILES_API = "/api/manual/carvera/files";
const DEFAULT_DIR = "/sd/gcodes";
const BAD_NAME_CHARS = /[/\\:<>"|?*\u0000-\u001f\u007f]/;

type SortKey = "name" | "date" | "size";
type UploadState = "pending" | "uploading" | "done" | "error" | "skipped";
type EditMode = "" | "rename" | "download";
/** sent：浏览器 → 测试终端已发送的百分比；staleMessage：本任务开传时会话里残留的上一条进度说明（用来忽略它）；
 *  note：进行中的附加说明（设备忙、自动等待重试） */
interface UploadTask { id: number; name: string; size: number; state: UploadState; message: string; startedAt: number; sent: number; staleMessage: string; note: string }

const props = withDefaults(defineProps<{ active: boolean; query?: string }>(), { query: "" });
const emit = defineEmits<{
  (event: "log", text: string, kind: string): void;
  (event: "result", value: { label: string; text: string; kind: string }): void;
}>();

const path = ref(DEFAULT_DIR);
const entries = ref<CarveraFileEntry[]>([]);
const loading = ref(false);
const error = ref("");
const selectedPath = ref("");
const sortKey = ref<SortKey>("name");
const sortDir = ref<1 | -1>(1);
let loadSeq = 0;

const creating = ref(false);
const newName = ref("");
const createBusy = ref(false);
const newInput = ref<HTMLInputElement | null>(null);

const tasks = ref<UploadTask[]>([]);
const fileInput = ref<HTMLInputElement | null>(null);
const dragOver = ref(false);
const batchActive = ref(false);
const cancelRequested = ref(false);
const uploading = computed(() => batchActive.value || tasks.value.some((task) => task.state === "pending" || task.state === "uploading"));
let uploadController: AbortController | null = null;
let uploadBatchSeq = 0;
let unmounted = false;
const MAX_UPLOAD_BYTES = 64 * 1024 * 1024;
const transferring = computed(() => sessionBusy.value && (currentOp.value === "upload_file" || currentOp.value === "download_file"));
/** 上传前的准备（刷新目录、等覆盖确认）：这期间不能再发起一次上传或切目录 */
const preparing = ref(false);
const locked = computed(() => uploading.value || createBusy.value || transferring.value || preparing.value);

const mode = ref<EditMode>("");
const renameName = ref("");
const downloadLocal = ref("");
const actionBusy = ref("");
const feedback = ref<{ text: string; kind: string } | null>(null);
const now = ref(Date.now());
let clock = 0;

const selectedEntry = computed(() => entries.value.find((entry) => !entry.directory && entry.path === selectedPath.value) || null);
const selectedName = computed(() => selectedPath.value.split("/").pop() || "");
const renameTarget = computed(() => {
  const name = renameName.value.trim();
  if (!name) return "";
  if (name.includes("/")) return name;
  return `${path.value.replace(/\/+$/, "")}/${name}`;
});

function describeError(err: unknown): string {
  if (isNotConnected(err)) {
    markDisconnected();
    return "设备未连接：请先连接设备";
  }
  if (err instanceof ApiError && (err.status === 404 || err.status === 405)) return "服务端未加载文件接口，请重启服务后刷新";
  return (err as Error).message || "操作失败";
}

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
    if (selectedPath.value && !entries.value.some((entry) => entry.path === selectedPath.value)) clearSelection();
    return true;
  } catch (err) {
    if (seq !== loadSeq) return false;
    entries.value = [];
    clearSelection();
    error.value = describeError(err);
    return false;
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

function clearSelection() {
  selectedPath.value = "";
  mode.value = "";
}

function openDir(target: string) {
  if (locked.value || !connected.value || !target) return;
  const clean = target.replace(/\/+$/, "") || "/sd";
  if (clean === path.value) return;
  path.value = clean;
  clearSelection();
  void load(clean);
}

const crumbs = computed(() => {
  let current = "";
  return path.value.split("/").filter(Boolean).map((part, index) => {
    current += `/${part}`;
    return { label: index === 0 ? part.toUpperCase() : part, path: current, last: index === path.value.split("/").filter(Boolean).length - 1 };
  });
});
const parentPath = computed(() => {
  const index = path.value.lastIndexOf("/");
  return index > 0 ? path.value.slice(0, index) : "";
});

function formatDate(raw: unknown): string {
  const text = String(raw ?? "").trim();
  const m = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$/.exec(text);
  return m ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}` : text || "—";
}

function toggleSort(key: SortKey) {
  if (sortKey.value === key) sortDir.value = sortDir.value === 1 ? -1 : 1;
  else { sortKey.value = key; sortDir.value = 1; }
}

const sortedEntries = computed(() => {
  const kw = props.query.trim().toLowerCase();
  const key = sortKey.value;
  const dir = sortDir.value;
  return entries.value
    .filter((entry) => !kw || entry.name.toLowerCase().includes(kw) || entry.path.toLowerCase().includes(kw))
    .sort((a, b) => {
      if (a.directory !== b.directory) return a.directory ? -1 : 1;
      let compared = 0;
      if (key === "size") compared = (a.size || 0) - (b.size || 0);
      else if (key === "date") compared = String(a.date || "").localeCompare(String(b.date || ""));
      if (compared === 0) compared = a.name.localeCompare(b.name, "zh-CN", { numeric: true, sensitivity: "base" });
      return compared * dir;
    });
});

const countText = computed(() => {
  if (!connected.value || error.value) return "";
  if (props.query.trim()) return `匹配 ${sortedEntries.value.length} / ${entries.value.length}`;
  if (loading.value) return "读取中…";
  const folders = entries.value.filter((entry) => entry.directory).length;
  return `${folders} 个文件夹 · ${entries.value.length - folders} 个文件`;
});

function onEntryClick(entry: CarveraFileEntry) {
  if (!connected.value) return;
  if (entry.directory) {
    openDir(entry.path.replace(/\/+$/, ""));
    return;
  }
  selectedPath.value = selectedPath.value === entry.path ? "" : entry.path;
  mode.value = "";
  feedback.value = null;
}

function startCreate() {
  if (locked.value || !connected.value) return;
  clearSelection();
  creating.value = true;
  newName.value = "";
  void nextTick(() => newInput.value?.focus());
}

function validateName(name: string, isFolder: boolean): string {
  if (!name) return `请输入${isFolder ? "文件夹" : "文件"}名称`;
  if (name === "." || name === "..") return "名称不能是 . 或 ..";
  if (name.startsWith(".")) return "名称不能以点开头（机器列表不显示点开头的项目）";
  if (!name.includes("/") && /\s/.test(name)) return "名称不能带空格（设备指令按空格分隔参数）";
  if (BAD_NAME_CHARS.test(name)) return '名称不能包含 / \\ : < > " | ? * 等字符';
  return "";
}

async function confirmCreate() {
  const name = newName.value.trim();
  const problem = validateName(name, true);
  if (problem) { toast(problem, "error"); return; }
  const target = `${path.value.replace(/\/+$/, "")}/${name}`;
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

function pickFiles() {
  if (locked.value || !connected.value) return;
  fileInput.value?.click();
}

function onFilesPicked(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  input.value = "";
  if (files.length) void uploadFiles(files);
}

function onDrop(event: DragEvent) {
  dragOver.value = false;
  const files = Array.from(event.dataTransfer?.files || []);
  if (files.length && !locked.value && connected.value) void uploadFiles(files);
}

/** 设备名单与本地文件名比对的键：去首尾空白、不分大小写（SD 卡是 FAT，同名即同一个文件）。 */
function nameKey(name: string): string {
  return name.trim().toLowerCase();
}

/** 当前目录里的文件（不含文件夹），按比对键索引。 */
function deviceFiles(): Map<string, CarveraFileEntry> {
  return new Map(entries.value.filter((entry) => !entry.directory).map((entry) => [nameKey(entry.name), entry]));
}

/** 设备会话被别的指令占着（机器配置页在后台逐键读配置、点动等）时后端直接拒收上传：等一会儿自动重试。
 *  被拒时什么都还没发给设备，重试是安全的；最长等 BUSY_RETRIES × BUSY_RETRY_MS。 */
const BUSY_RETRY_MS = 500;
const BUSY_RETRIES = 20;
function isBusyError(err: unknown): boolean {
  return err instanceof ApiError && /^(设备忙|设备正在传输文件)/.test(err.message);
}
function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(done, ms);
    function done() {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    signal?.addEventListener("abort", done, { once: true });
    if (signal?.aborted) done();
  });
}

function cancelUpload() {
  cancelRequested.value = true;
  uploadController?.abort();
  for (const task of tasks.value) {
    if (task.state === "pending" || task.state === "uploading") {
      task.state = "skipped";
      task.message = "已取消上传";
    }
  }
}

async function uploadFiles(selectedFiles: File[]) {
  if (locked.value || !connected.value) return;
  const rejected: string[] = [];
  const files = selectedFiles.filter((file) => {
    if (file.size === 0) { rejected.push(`${file.name}（空文件）`); return false; }
    if (file.size > MAX_UPLOAD_BYTES) { rejected.push(`${file.name}（超过 64 MiB 上限）`); return false; }
    return true;
  });
  if (rejected.length) toast(`已拒绝上传：${rejected.slice(0, 4).join("、")}${rejected.length > 4 ? ` 等 ${rejected.length} 个文件` : ""}；文件须非空且不超过 64 MiB`, "error");
  if (!files.length) return;

  const batchId = ++uploadBatchSeq;
  const controller = new AbortController();
  uploadController = controller;
  cancelRequested.value = false;
  batchActive.value = true;
  try {
    const cancelled = () => controller.signal.aborted || cancelRequested.value || uploadBatchSeq !== batchId || unmounted;
    const directory = path.value;
    preparing.value = true;
    let allowed = files;
    try {
      // 覆盖提示以设备上此刻的名单为准：先刷新一次目录（页面上的列表可能是上次留下的，或设备被别的客户端改过）。
      // 刷新失败就退回用刷新前的列表判断，不因为一次 ls 失败挡住上传
      const shown = deviceFiles();
      const existing = (await load(directory)) ? deviceFiles() : shown;
      if (cancelled() || !connected.value || path.value !== directory) return;
      const clashing = files.filter((file) => existing.has(nameKey(file.name)));
      if (clashing.length) {
        const lines = clashing.map((file) => {
          const entry = existing.get(nameKey(file.name));
          if (!entry) return file.name;
          const sameSize = (entry.size || 0) === file.size;
          return `${file.name}（设备上 ${formatFileSize(entry.size || 0)}${entry.date ? `，修改于 ${formatDate(entry.date)}` : ""}${sameSize ? "，大小与本次上传相同" : ""}）`;
        });
        const ok = await confirmDialog({
          title: "覆盖同名文件？",
          message: [
            `设备上已有 ${clashing.length} 个同名文件，继续上传会直接覆盖：`,
            ...lines,
            `点「跳过」则不上传这些文件${files.length > clashing.length ? "，其余文件照常上传" : ""}。`,
          ].join("\n"),
          confirmLabel: "覆盖上传",
          cancelLabel: "跳过同名文件",
          danger: true,
        });
        if (cancelled()) return;
        if (!ok) allowed = files.filter((file) => !clashing.includes(file));
      }
  } finally {
    if (uploadBatchSeq === batchId) preparing.value = false;
  }
  if (cancelled() || !connected.value || path.value !== directory) {
    if (uploadBatchSeq === batchId) batchActive.value = false;
    return;
  }
  const batchTasks: UploadTask[] = files.map((file, index) => ({
    id: index,
    name: file.name,
    size: file.size,
    state: allowed.includes(file) ? "pending" : "skipped",
    message: allowed.includes(file) ? "" : "已跳过（未覆盖同名文件）",
    startedAt: 0,
    sent: 0,
    staleMessage: "",
    note: "",
  }));
  tasks.value = batchTasks;
  let done = 0;
  let failed = 0;
  for (const task of batchTasks) {
    if (cancelled()) break;
    if (task.state !== "pending") continue;
    const file = files[task.id];
    task.state = "uploading";
    task.startedAt = now.value = Date.now();
    // 会话里可能还残留上一个文件的进度（轮询有半秒延迟）：记下来，和它一样的进度不算本文件的
    task.staleMessage = deviceProgress()?.message ?? "";
    for (let attempt = 1; ; attempt += 1) {
      try {
        await apiUpload(
          `${FILES_API}/upload?path=${encodeURIComponent(directory)}&name=${encodeURIComponent(file.name)}`,
          file,
          (percent) => { if (!cancelled()) { task.sent = percent; task.note = ""; } },
          { signal: controller.signal },
        );
        if (cancelled()) { task.state = "skipped"; task.message = "已取消上传"; break; }
        task.state = "done";
        task.message = "已上传";
        done += 1;
        emit("log", `上传 ${file.name} → ${directory}/${file.name}（${formatFileSize(file.size)}）`, "ok");
        break;
      } catch (err) {
        if (cancelled() || (err as { name?: string })?.name === "AbortError") {
          task.state = "skipped";
          task.message = "已取消上传";
          break;
        }
        if (isBusyError(err) && attempt < BUSY_RETRIES) {
          task.sent = 0;
          task.note = `设备忙，${BUSY_RETRY_MS / 1000} 秒后自动重试（${attempt}/${BUSY_RETRIES - 1}）`;
          if (attempt === 1) emit("log", `上传 ${file.name}\n→ 设备忙，自动等待重试：${(err as Error).message}`, "error");
          await sleep(BUSY_RETRY_MS, controller.signal);
          if (cancelled()) break;
          if (connected.value) {
            task.staleMessage = deviceProgress()?.message ?? "";
            continue;
          }
        }
        if (cancelled()) break;
        const message = connected.value ? describeError(err) : "连接已断开，未上传";
        task.state = "error";
        task.message = message;
        failed += 1;
        emit("log", `上传 ${file.name}\n→ 失败：${message}`, "error");
        if (isNotConnected(err) || !connected.value) {
          for (const rest of batchTasks) {
            if (rest.state === "pending") { rest.state = "error"; rest.message = "连接已断开，未上传"; failed += 1; }
          }
        }
        break;
      }
    }
    if (cancelled()) break;
  }
  if (cancelled()) {
    if (uploadBatchSeq === batchId) batchActive.value = false;
    return;
  }
  if (!done && !failed) { toast(`已跳过 ${batchTasks.length} 个同名文件，未上传`); batchActive.value = false; return; }
  if (!connected.value) { toast("连接已断开，上传已中断", "error"); batchActive.value = false; return; }
  // 回读目录核对。后端会等设备回 upload success（文件真正落盘）才返回，正常一次就能看到；
  // 个别设备落盘慢时再试两次，不要急着判「目录里未找到」
  let onDevice: Map<string, CarveraFileEntry> | null = null;
  for (let attempt = 0; attempt < 3 && !cancelled(); attempt += 1) {
    if (attempt) await sleep(400, controller.signal);
    if (cancelled() || !connected.value || path.value !== directory) { onDevice = null; break; }
    if (!(await load())) break;
    const listedNow = deviceFiles();
    onDevice = listedNow;
    if (batchTasks.every((task) => task.state !== "done" || listedNow.has(nameKey(task.name)))) break;
  }
  if (cancelled()) { batchActive.value = false; return; }
  if (onDevice) {
    for (const task of batchTasks) {
      if (task.state === "done" && !onDevice.has(nameKey(task.name))) {
        task.state = "error";
        task.message = "设备已确认接收，但目录里未找到该文件（文件名可能不被机器支持，或 SD 卡仍在写入），请刷新确认";
        done -= 1;
        failed += 1;
      }
    }
  }
  toast(failed ? `上传完成：${done} 个成功，${failed} 个未成功` : `已上传 ${done} 个文件`, failed ? "error" : "success");
  } finally {
    if (uploadBatchSeq === batchId) {
      batchActive.value = false;
      preparing.value = false;
      if (uploadController === controller) uploadController = null;
    }
  }
}

function elapsedText(task: UploadTask): string {
  return task.startedAt ? `${Math.max(0, (now.value - task.startedAt) / 1000).toFixed(1)} s` : "";
}

/** 测试终端 → SD 卡这一段的进度：会话状态 500ms 轮询一次，后端在操作进行中才报、结束后清空。 */
function deviceProgress(): { percent: number; message: string } | null {
  return currentOp.value === "upload_file" ? currentOpProgress.value : null;
}

/** 本任务「写入 SD 卡」那一段的进度；浏览器还没把文件发完、或会话里只有上一个文件的残留进度时为 null。 */
function writeProgress(task: UploadTask): { percent: number; message: string } | null {
  if (task.sent < 100) return null;
  const device = deviceProgress();
  return device && device.message !== task.staleMessage ? device : null;
}

/** 整体进度：浏览器 → 测试终端占前 30%，测试终端 → SD 卡占后 70%。 */
const SEND_SHARE = 0.3;
function uploadPercent(task: UploadTask): number {
  if (task.state !== "uploading") return task.state === "done" ? 100 : 0;
  const write = writeProgress(task);
  // 数据帧发完（100%）后设备还要 fclose 落盘、回 upload success 才算上传完成：进行中最多显示 99%
  if (write) return Math.min(99, Math.round(SEND_SHARE * 100 + write.percent * (1 - SEND_SHARE)));
  return Math.min(99, Math.round(task.sent * SEND_SHARE));
}
function taskText(task: UploadTask): string {
  if (task.state !== "uploading") return task.message;
  if (task.note) return `${task.note} · ${elapsedText(task)}`;
  const write = writeProgress(task);
  const stage = !write
    ? task.sent >= 100 ? "已发到测试终端，等待写入 SD 卡…" : `发送到测试终端 ${task.sent}%`
    : write.percent >= 100 ? "设备正在保存到 SD 卡…" : `写入 SD 卡 ${write.percent}%`;
  return `${stage} · ${elapsedText(task)}`;
}

watch(uploading, (busy) => {
  window.clearInterval(clock);
  if (busy) clock = window.setInterval(() => { now.value = Date.now(); }, 500);
});
onUnmounted(() => {
  unmounted = true;
  uploadBatchSeq += 1;
  cancelUpload();
  batchActive.value = false;
  window.clearInterval(clock);
});

function setFeedback(text: string, kind: string, label: string) {
  feedback.value = { text, kind };
  emit("result", { label, text, kind });
}

async function runPlay() {
  if (!selectedEntry.value || actionBusy.value || !connected.value) return;
  const target = selectedPath.value;
  const ok = await confirmDialog({
    title: "执行设备上的加工文件？",
    message: `将在设备上运行：\n${target}\n\n请确认已回零、台面无障碍物。`,
    confirmLabel: "开始加工",
  });
  if (!ok) return;
  actionBusy.value = "play";
  const outcome = await executeOp("play", { path: target });
  actionBusy.value = "";
  const text = outcome.ok ? `已开始加工 ${selectedName.value}` : (outcome.message || "执行失败");
  setFeedback(text, outcome.ok ? "ok" : "error", "加工文件");
  emit("log", `加工文件 ${target}\n→ ${outcome.ok ? "已下发并开始执行" : `失败：${text}`}`, outcome.ok ? "ok" : "error");
  if (outcome.ok) toast(text, "success"); else toast(text, "error");
}

function startRename() {
  if (!selectedEntry.value) return;
  mode.value = mode.value === "rename" ? "" : "rename";
  renameName.value = selectedName.value;
  feedback.value = null;
  void nextTick(() => document.querySelector<HTMLInputElement>(".fm-rename-input")?.select());
}

function startDownload() {
  if (!selectedEntry.value) return;
  mode.value = mode.value === "download" ? "" : "download";
  if (!downloadLocal.value) {
    try { downloadLocal.value = localStorage.getItem("pilot.manual.lastDownload") || ""; } catch { /* ignore */ }
  }
  feedback.value = null;
}

function browseDownload() {
  openLocalFilePicker({
    mode: "save",
    current: downloadLocal.value,
    fileName: selectedName.value || "download.nc",
    onPick: (value) => { downloadLocal.value = value; },
  });
}

async function confirmRename() {
  const dst = renameTarget.value;
  const problem = dst.includes("/sd/") && renameName.value.includes("/") ? (renameName.value.startsWith("/sd/") ? "" : "完整路径需以 /sd/ 开头") : validateName(renameName.value.trim(), true);
  if (problem) { toast(problem, "error"); return; }
  if (dst === selectedPath.value) { mode.value = ""; return; }
  actionBusy.value = "rename";
  const from = selectedPath.value;
  const outcome = await executeOp("rename", { src: from, dst });
  actionBusy.value = "";
  const text = outcome.ok ? `已重命名为 ${dst}` : (outcome.message || "重命名失败");
  setFeedback(text, outcome.ok ? "ok" : "error", "重命名");
  emit("log", `重命名 ${from} → ${dst}\n→ ${outcome.ok ? "ok" : `失败：${text}`}`, outcome.ok ? "ok" : "error");
  if (outcome.ok) { mode.value = ""; await load(); }
}

async function confirmRemove() {
  if (!selectedEntry.value || actionBusy.value) return;
  const target = selectedPath.value;
  const ok = await confirmDialog({
    title: "删除设备文件？",
    message: `将从 SD 卡删除文件：\n${target}\n\n此操作不可恢复。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  actionBusy.value = "remove";
  const outcome = await executeOp("remove", { path: target });
  actionBusy.value = "";
  const text = outcome.ok ? `已删除 ${selectedName.value}` : (outcome.message || "删除失败");
  setFeedback(text, outcome.ok ? "ok" : "error", "删除文件");
  emit("log", `删除 ${target}\n→ ${outcome.ok ? "ok" : `失败：${text}`}`, outcome.ok ? "ok" : "error");
  if (outcome.ok) { clearSelection(); await load(); }
}

async function confirmDownload() {
  if (!selectedEntry.value || !downloadLocal.value.trim() || actionBusy.value) return;
  const local = downloadLocal.value.trim();
  actionBusy.value = "download";
  const outcome = await executeOp("download_file", { path: selectedPath.value, local_path: local, timeout_ms: 30000 });
  actionBusy.value = "";
  const saved = outcome.ok ? String(outcome.result?.local_path || local) : "";
  if (saved) {
    try { localStorage.setItem("pilot.manual.lastDownload", saved); } catch { /* ignore */ }
  }
  const text = outcome.ok ? `已下载到 ${saved}` : (outcome.message || "下载失败");
  setFeedback(text, outcome.ok ? "ok" : "error", "下载文件");
  emit("log", `下载 ${selectedPath.value} → ${local}\n→ ${outcome.ok ? saved : `失败：${text}`}`, outcome.ok ? "ok" : "error");
  if (outcome.ok) mode.value = "";
}

let lastConnection = "";
watch([() => props.active, connected, () => connection.value.connected_at], ([active, isConnected]) => {
  if (!isConnected) {
    cancelUpload();
    batchActive.value = false;
    entries.value = [];
    clearSelection();
    tasks.value = [];
    error.value = "";
    path.value = DEFAULT_DIR;
    lastConnection = "";
    return;
  }
  const key = String(connection.value.connected_at || "");
  if (key !== lastConnection) {
    cancelUpload();
    batchActive.value = false;
    lastConnection = key;
    path.value = DEFAULT_DIR;
    tasks.value = [];
    clearSelection();
  }
  if (active && !locked.value) void load();
}, { immediate: true });

watch(transferring, (busy) => {
  if (!busy && props.active && connected.value && !uploading.value) void load();
});
</script>

<template>
  <div class="fm">
    <input ref="fileInput" type="file" multiple class="fm-file-input" aria-hidden="true" tabindex="-1" @change="onFilesPicked">

    <div class="fm-bar">
      <button type="button" class="fm-icon" title="上级目录" aria-label="上级目录" :disabled="locked || !parentPath" @click="openDir(parentPath)">↑</button>
      <nav class="fm-crumbs" aria-label="当前目录">
        <template v-for="(crumb, index) in crumbs" :key="crumb.path">
          <span v-if="index > 0" class="fm-sep">›</span>
          <button type="button" class="fm-crumb" :class="{ cur: crumb.last }" :disabled="locked || crumb.last" :title="crumb.path" @click="openDir(crumb.path)">{{ crumb.label }}</button>
        </template>
      </nav>
      <button type="button" class="fm-icon" title="刷新当前目录" aria-label="刷新当前目录" :disabled="locked || loading" @click="load()">
        <span :class="{ spin: loading }">⟳</span>
      </button>
    </div>

    <div class="fm-tools">
      <button type="button" class="btn btn-secondary btn-small" :disabled="!connected || locked" @click="startCreate">新建文件夹</button>
      <button type="button" class="btn btn-secondary btn-small" :disabled="!connected || locked" @click="pickFiles">上传文件</button>
      <button v-if="batchActive" type="button" class="btn btn-danger-ghost btn-small" :disabled="cancelRequested" @click="cancelUpload">{{ cancelRequested ? "正在取消…" : "取消上传" }}</button>
      <span class="fm-count">{{ countText }}</span>
    </div>

    <form v-if="creating" class="fm-new" @submit.prevent="confirmCreate">
      <input ref="newInput" v-model="newName" class="mk-ctl" placeholder="新文件夹名称" maxlength="64" spellcheck="false" aria-label="新建文件夹名称" @keydown.esc.prevent="creating = false">
      <button type="submit" class="btn btn-primary btn-small" :disabled="createBusy || !newName.trim()">创建</button>
      <button type="button" class="btn btn-ghost btn-small" :disabled="createBusy" @click="creating = false">取消</button>
    </form>

    <div class="fm-table-wrap" :class="{ drop: dragOver }" @dragover.prevent="dragOver = true" @dragleave.prevent="dragOver = false" @drop.prevent="onDrop">
      <div class="fm-head" role="row">
        <button type="button" :class="{ on: sortKey === 'name' }" @click="toggleSort('name')">名称<i v-if="sortKey === 'name'">{{ sortDir > 0 ? "▲" : "▼" }}</i></button>
        <button type="button" :class="{ on: sortKey === 'size' }" @click="toggleSort('size')">大小<i v-if="sortKey === 'size'">{{ sortDir > 0 ? "▲" : "▼" }}</i></button>
      </div>
      <div class="fm-list" role="listbox" aria-label="设备文件列表">
        <button
          v-for="entry in sortedEntries"
          :key="entry.path"
          type="button"
          role="option"
          class="fm-row"
          :class="{ dir: entry.directory, sel: selectedPath === entry.path }"
          :aria-selected="selectedPath === entry.path"
          :title="`${entry.path}\n修改：${formatDate(entry.date)}${entry.directory ? '\n双击或单击进入目录' : ''}`"
          :disabled="!connected || (entry.directory && locked)"
          @click="onEntryClick(entry)"
        >
          <span class="fm-name">
            <svg v-if="entry.directory" class="fm-ico dir-ico" viewBox="0 0 16 14" aria-hidden="true"><path d="M1 2.5A1.5 1.5 0 0 1 2.5 1h3.6c.4 0 .8.2 1.1.5L8.5 2.7h5A1.5 1.5 0 0 1 15 4.2v7.3a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 1 11.5z" /></svg>
            <svg v-else class="fm-ico" viewBox="0 0 12 14" aria-hidden="true"><path d="M2 1h4.6L11 5.4v7.1a.5.5 0 0 1-.5.5h-8a.5.5 0 0 1-.5-.5V1.5a.5.5 0 0 1 .5-.5z" /></svg>
            <span class="fm-name-text">{{ entry.directory ? entry.name.replace(/\/+$/, "") : entry.name }}</span>
          </span>
          <span class="fm-size">{{ entry.directory ? "—" : formatFileSize(entry.size || 0) }}</span>
        </button>
        <p v-if="loading && !entries.length" class="fm-empty">读取目录…</p>
        <p v-else-if="error" class="fm-empty bad">{{ error }}</p>
        <p v-else-if="!connected" class="fm-empty">连接设备后可浏览和管理 SD 卡文件</p>
        <p v-else-if="!sortedEntries.length" class="fm-empty">{{ query.trim() ? "没有匹配的文件" : "空文件夹" }}</p>
      </div>
      <div v-if="dragOver" class="fm-drop-hint">松开鼠标上传到 {{ path }}</div>
    </div>
    <p class="fm-hint">单击文件夹进入 · 单击文件后在下方操作 · 也可直接拖入本机文件上传</p>

    <div v-if="selectedEntry" class="fm-selected">
      <div class="fm-sel-head" :title="selectedPath">
        <span class="fm-sel-dot" />
        <b>{{ selectedName }}</b>
        <span class="fm-sel-size">{{ formatFileSize(selectedEntry.size || 0) }}</span>
        <button type="button" class="fm-close" title="取消选择" aria-label="取消选择" @click="clearSelection">×</button>
      </div>
      <div class="fm-sel-actions">
        <button type="button" class="btn btn-primary btn-small" :disabled="!connected || !!actionBusy || sessionBusy" @click="runPlay">{{ actionBusy === "play" ? "下发中…" : "执行加工" }}</button>
        <button type="button" class="btn btn-secondary btn-small" :class="{ on: mode === 'download' }" :disabled="!connected || !!actionBusy" @click="startDownload">下载</button>
        <button type="button" class="btn btn-secondary btn-small" :class="{ on: mode === 'rename' }" :disabled="!connected || !!actionBusy || locked" @click="startRename">重命名</button>
        <button type="button" class="btn btn-danger btn-small" :disabled="!connected || !!actionBusy || locked" @click="confirmRemove">删除</button>
      </div>
      <form v-if="mode === 'rename'" class="fm-editor" @submit.prevent="confirmRename">
        <label>新名称（或 /sd/ 开头的完整路径）</label>
        <input v-model="renameName" class="mk-ctl fm-rename-input" spellcheck="false" aria-label="新文件名" @keydown.esc.prevent="mode = ''">
        <small v-if="renameTarget" :title="renameTarget">目标：{{ renameTarget }}</small>
        <div class="fm-editor-btns">
          <button type="submit" class="btn btn-primary btn-small" :disabled="actionBusy === 'rename' || !renameName.trim()">{{ actionBusy === "rename" ? "处理中…" : "确定重命名" }}</button>
          <button type="button" class="btn btn-ghost btn-small" @click="mode = ''">取消</button>
        </div>
      </form>
      <form v-if="mode === 'download'" class="fm-editor" @submit.prevent="confirmDownload">
        <label>保存到工作站</label>
        <div class="fm-local-pick">
          <input v-model="downloadLocal" class="mk-ctl" placeholder="本地目录或完整保存路径" spellcheck="false" aria-label="本地下载保存路径">
          <button type="button" class="btn btn-secondary btn-small" @click="browseDownload">浏览…</button>
        </div>
        <div class="fm-editor-btns">
          <button type="submit" class="btn btn-primary btn-small" :disabled="actionBusy === 'download' || !downloadLocal.trim()">{{ actionBusy === "download" ? "下载中…" : "开始下载" }}</button>
          <button type="button" class="btn btn-ghost btn-small" @click="mode = ''">取消</button>
        </div>
      </form>
    </div>

    <div v-if="tasks.length" class="fm-tasks">
      <div class="fm-tasks-head">
        <span>上传任务（{{ tasks.filter((t) => t.state === 'done').length }}/{{ tasks.length }}）</span>
        <button v-if="!uploading" type="button" class="fm-link" @click="tasks = []">清除</button>
      </div>
      <div v-for="task in tasks" :key="task.id" class="fm-task" :class="task.state" :title="task.message || task.name">
        <span class="fm-task-name">{{ task.name }}</span>
        <span class="fm-task-state">{{ taskText(task) }}</span>
        <span
          v-if="task.state === 'uploading'"
          class="fm-task-bar"
          role="progressbar"
          aria-label="上传进度"
          :aria-valuenow="uploadPercent(task)"
          aria-valuemin="0"
          aria-valuemax="100"
        ><i :style="{ width: `${uploadPercent(task)}%` }" /></span>
      </div>
    </div>

    <div v-if="feedback" class="fm-feedback" :class="feedback.kind" role="status">
      <span>{{ feedback.text }}</span>
      <button type="button" aria-label="关闭提示" @click="feedback = null">×</button>
    </div>
  </div>
</template>

<style scoped>
.fm { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.fm-file-input { display: none; }
.fm-bar { display: flex; align-items: center; gap: 4px; padding: 4px 6px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); min-width: 0; }
.fm-crumbs { display: flex; align-items: center; flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; flex: 1; min-width: 0; font: 600 12px var(--mono); }
.fm-crumbs::-webkit-scrollbar { display: none; }
.fm-crumb { height: 24px; padding: 0 5px; border-radius: 5px; color: var(--primary-strong); white-space: nowrap; }
.fm-crumb:hover:not(:disabled):not(.cur) { background: var(--surface-3); }
.fm-crumb.cur { color: var(--text); cursor: default; }
.fm-sep { color: var(--text-4); flex: none; }
.fm-icon { flex: none; width: 25px; height: 25px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--text-2); font-size: 13px; line-height: 1; }
.fm-icon:hover:not(:disabled) { border-color: var(--text-3); color: var(--text); }
.fm-icon:disabled { opacity: .4; cursor: not-allowed; }
.fm-icon .spin { display: inline-block; animation: fm-rot .9s linear infinite; }
@keyframes fm-rot { to { transform: rotate(360deg); } }

.fm-tools { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.fm-count { margin-left: auto; color: var(--text-3); font-size: 10.5px; white-space: nowrap; }
.fm-new { display: flex; align-items: center; gap: 5px; padding: 6px; border: 1px solid var(--primary-border); border-radius: 8px; background: var(--primary-soft); }
.fm-new .mk-ctl { height: 28px; flex: 1; }

.fm-table-wrap { position: relative; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); overflow: hidden; }
.fm-table-wrap.drop { border-color: var(--primary); box-shadow: var(--glow-primary); }
.fm-head { display: grid; grid-template-columns: minmax(0, 1fr) 62px; align-items: center; column-gap: 6px; height: 26px; padding: 0 8px; border-bottom: 1px solid var(--border); background: var(--surface); }
.fm-head button { display: flex; align-items: center; gap: 3px; height: 100%; color: var(--text-3); font-size: 11px; font-weight: 600; text-align: left; }
.fm-head button:last-child { justify-content: flex-end; }
.fm-head button.on { color: var(--text); }
.fm-head button i { color: var(--primary); font-size: 8px; font-style: normal; }
.fm-list { max-height: 290px; min-height: 96px; overflow-y: auto; padding: 3px; scrollbar-width: thin; }
.fm-row { display: grid; grid-template-columns: minmax(0, 1fr) 56px; align-items: center; column-gap: 6px; width: 100%; height: 30px; padding: 0 6px; border-radius: 6px; color: var(--text); font-size: 12px; text-align: left; }
.fm-row:hover:not(:disabled) { background: var(--surface-3); }
.fm-row.sel { background: var(--primary-soft); box-shadow: inset 2px 0 0 var(--primary); }
.fm-row:disabled { cursor: default; }
.fm-name { display: flex; align-items: center; gap: 7px; min-width: 0; }
.fm-name-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fm-row.dir .fm-name { color: var(--primary-strong); font-weight: 600; }
.fm-ico { flex: none; width: 13px; height: 13px; fill: var(--text-3); }
.fm-row.dir .dir-ico { fill: var(--primary); }
.fm-size { color: var(--text-3); font: 11px var(--mono); text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
.fm-empty { margin: 0; padding: 22px 10px; color: var(--text-3); font-size: 12px; text-align: center; }
.fm-empty.bad { color: var(--fail); word-break: break-all; }
.fm-drop-hint { position: absolute; inset: 0; display: grid; place-items: center; background: color-mix(in srgb, var(--surface) 88%, transparent); color: var(--primary-strong); font-size: 12px; font-weight: 700; pointer-events: none; }
.fm-hint { margin: -1px 2px 0; color: var(--text-4); font-size: 10.5px; line-height: 1.4; }

.fm-selected { display: flex; flex-direction: column; gap: 7px; padding: 8px; border: 1px solid var(--primary-border); border-radius: 9px; background: var(--surface-2); }
.fm-sel-head { display: flex; align-items: center; gap: 6px; min-width: 0; }
.fm-sel-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--primary); }
.fm-sel-head b { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.fm-sel-size { color: var(--text-3); font: 10.5px var(--mono); }
.fm-close { width: 20px; height: 20px; border-radius: 5px; color: var(--text-3); font-size: 14px; }
.fm-close:hover { background: var(--surface-3); color: var(--text); }
.fm-sel-actions { display: grid; grid-template-columns: 1.35fr 1fr 1fr 1fr; gap: 5px; }
.fm-sel-actions .btn { padding: 0 6px; height: 29px; font-size: 11.5px; }
.fm-sel-actions .btn-secondary.on { border-color: var(--primary-border); color: var(--primary-strong); background: var(--primary-soft); }
.fm-editor { display: flex; flex-direction: column; gap: 5px; padding-top: 6px; border-top: 1px dashed var(--border); }
.fm-editor label { font-size: 11px; color: var(--text-3); }
.fm-editor .mk-ctl { height: 29px; font-size: 12px; }
.fm-editor small { font-size: 10.5px; color: var(--text-3); word-break: break-all; }
.fm-editor-btns { display: flex; gap: 6px; justify-content: flex-end; }
.fm-local-pick { display: flex; gap: 5px; align-items: center; }
.fm-local-pick .mk-ctl { flex: 1; }

.fm-tasks { border: 1px solid var(--border); border-radius: 8px; padding: 5px 8px; background: var(--surface-2); }
.fm-tasks-head { display: flex; align-items: center; justify-content: space-between; color: var(--text-3); font-size: 11px; font-weight: 600; margin-bottom: 2px; }
.fm-link { color: var(--primary-strong); font-size: 11px; padding: 1px 4px; border-radius: 4px; }
.fm-task { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 2px 8px; padding: 2px 0; font-size: 11px; }
.fm-task-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-2); }
.fm-task-state { flex: none; color: var(--text-3); }
.fm-task-bar { flex: 0 0 100%; display: block; height: 3px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
.fm-task-bar i { display: block; height: 100%; background: var(--running); border-radius: 2px; transition: width .25s; }
.fm-task.done .fm-task-state { color: var(--pass); }
.fm-task.uploading .fm-task-state { color: var(--running); }
.fm-task.error .fm-task-state { color: var(--fail); }

.fm-feedback { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; padding: 6px 8px; border-radius: 7px; font-size: 11.5px; line-height: 1.45; word-break: break-all; }
.fm-feedback.ok { background: var(--pass-soft); color: var(--pass); }
.fm-feedback.error { background: var(--fail-soft); color: var(--fail); }
.fm-feedback button { flex: none; color: inherit; font-size: 13px; opacity: .75; }
@media (prefers-reduced-motion: reduce) { .fm-icon .spin { animation: none; } }
</style>
