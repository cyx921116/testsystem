<script setup lang="ts">
/** 本地文件选择器弹窗：浏览工作站（服务端）本地目录，选择文件后回填路径。 */
import { watch } from "vue";
import { api } from "../lib/api";
import { formatFileSize } from "../lib/format";
import type { LocalFileListing } from "../lib/types";
import { closeLocalFilePicker, localFilePicker, parentDirOf } from "../stores/modals";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";

/** 工作站文件浏览弹窗：open 模式点选文件，save 模式进入目标文件夹后确认文件名。 */
watch(() => localFilePicker.open, (open) => {
  if (open) loadLocalFiles(parentDirOf(localFilePicker.current));
});

// 请求序号：快速切换目录时，迟到的旧响应不得覆盖当前目录列表
let loadSeq = 0;

async function loadLocalFiles(path: string) {
  const seq = ++loadSeq;
  try {
    const data = await api<LocalFileListing>(`/api/local-files?path=${encodeURIComponent(path || "")}`);
    if (seq !== loadSeq) return;
    localFilePicker.data = data;
  } catch (error) {
    if (seq !== loadSeq) return;
    toast((error as Error).message, "error");
    if (path) loadLocalFiles(""); // 目录不可用时回退到盘符列表
  }
}

function handleEntry(path: string, directory: boolean, name: string) {
  if (directory) {
    loadLocalFiles(path);
    return;
  }
  if (localFilePicker.mode === "open") {
    pick(path);
  } else {
    localFilePicker.fileName = name;
  }
}

/** save 模式确认：当前文件夹 + 文件名拼成完整保存路径。 */
function pickSaveDir() {
  const name = localFilePicker.fileName.trim();
  const base = localFilePicker.data?.path || "";
  if (!base) { toast("请先进入目标文件夹", "error"); return; }
  if (!name) { toast("请输入保存文件名", "error"); return; }
  const separator = base.includes("\\") ? "\\" : "/";
  pick(base.endsWith(separator) ? base + name : base + separator + name);
}

function pick(path: string) {
  localFilePicker.onPick?.(path);
  closeLocalFilePicker();
}
</script>

<template>
  <AppModal :open="localFilePicker.open" width="560px" @close="closeLocalFilePicker">
    <div class="card-header">
      <div>
        <span class="eyebrow">WORKSTATION FILES</span>
        <h2>{{ localFilePicker.mode === "save" ? "选择保存位置" : "选择文件" }}</h2>
      </div>
      <button class="modal-close" aria-label="关闭" @click="closeLocalFilePicker">×</button>
    </div>
    <div class="local-file-bar">
      <button class="btn btn-small btn-secondary" :disabled="!localFilePicker.data?.path" @click="loadLocalFiles(localFilePicker.data?.parent ?? '')">上级目录</button>
      <span class="local-file-path">{{ localFilePicker.data?.path || "此电脑" }}</span>
    </div>
    <div class="local-file-list">
      <button
        v-for="entry in localFilePicker.data?.entries || []"
        :key="entry.path"
        type="button"
        class="local-file-entry"
        :class="{ dir: entry.directory }"
        @click="handleEntry(entry.path, entry.directory, entry.name)"
      >
        <span class="local-file-kind">{{ entry.directory ? "文件夹" : "文件" }}</span>
        <span class="local-file-entry-name">{{ entry.name }}</span>
        <small>{{ entry.directory ? "" : formatFileSize(entry.size) }}</small>
      </button>
      <p v-if="localFilePicker.data && !localFilePicker.data.entries.length" class="empty-row">空文件夹</p>
    </div>
    <div v-if="localFilePicker.mode === 'save'" class="local-file-save-row">
      <input v-model="localFilePicker.fileName" class="input" placeholder="保存文件名" spellcheck="false">
      <button class="btn btn-primary" @click="pickSaveDir">保存到此文件夹</button>
    </div>
    <p class="local-file-tip">{{ localFilePicker.mode === "save" ? "进入目标文件夹，确认文件名后点「保存到此文件夹」。" : "点击文件夹进入，点击文件即选中。" }}</p>
  </AppModal>
</template>

<style scoped>
.local-file-bar { display: flex; align-items: center; gap: 10px; padding: 12px 18px 0; }
.local-file-path { color: var(--text-2); font-size: 12.5px; font-family: var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.local-file-list { max-height: 320px; overflow-y: auto; padding: 12px 18px; display: flex; flex-direction: column; gap: 4px; }
.local-file-entry {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 10px;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--surface);
  text-align: left;
  font-size: 13px;
}
.local-file-entry:hover { border-color: var(--primary); background: var(--primary-soft); }
.local-file-kind { flex: none; width: 44px; color: var(--text-3); font-size: 11px; }
.local-file-entry.dir .local-file-kind { color: var(--primary); font-weight: 700; }
.local-file-entry-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.local-file-entry small { color: var(--text-3); font-size: 11px; }
.local-file-save-row { display: flex; gap: 10px; padding: 0 18px 4px; }
.local-file-tip { padding: 10px 18px 16px; color: var(--text-3); font-size: 12px; }
</style>
