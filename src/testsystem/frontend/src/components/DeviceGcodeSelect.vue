<script setup lang="ts">
/** 加工文件选择：一次性递归列出 SD 卡上的文件（G 代码优先分组），支持手动输入与刷新。 */
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import type { CarveraFileEntry } from "../lib/types";
import { connected, connection, sessionBusy } from "../stores/carveraConnection";

const props = withDefaults(defineProps<{ modelValue: string; disabled?: boolean; active?: boolean }>(), { disabled: false, active: true });
const emit = defineEmits<{ (event: "update:modelValue", value: string): void }>();

interface FileItem { path: string; name: string; rel: string; size: number; gcode: boolean }

const FILES_API = "/api/manual/carvera/files";
const GCODE_EXT = /\.(?:nc|gcode|ngc|tap|cnc)$/i;
const SKIP_DIR = /^(?:\.|System Volume Information)/i;

const items = ref<FileItem[]>([]);
const loading = ref(false);
const error = ref("");
const manualMode = ref(false);
const loadedKey = ref("");
let loadSeq = 0;

const isConnected = computed(() => connected.value);

function toItem(entry: CarveraFileEntry): FileItem {
  const path = entry.path.replace(/\/+$/, "");
  const rel = path.replace(/^\/sd\//i, "");
  return { path, name: entry.name, rel, size: entry.size || 0, gcode: GCODE_EXT.test(entry.name) };
}

const gcodeItems = computed(() => items.value.filter((item) => item.gcode));
const otherItems = computed(() => items.value.filter((item) => !item.gcode));
const currentListed = computed(() => items.value.some((item) => item.path === props.modelValue));

async function listDir(dir: string): Promise<CarveraFileEntry[]> {
  const data = await api<{ entries: CarveraFileEntry[] }>(`${FILES_API}?path=${encodeURIComponent(dir)}`);
  return Array.isArray(data.entries) ? data.entries : [];
}

async function loadAll(force = false) {
  const key = String(connection.value.connected_at || "");
  if (!connected.value) {
    items.value = [];
    error.value = "";
    loadedKey.value = "";
    return;
  }
  if (!force && loading.value) return;
  if (!force && loadedKey.value === key && items.value.length) return;
  const seq = ++loadSeq;
  loading.value = true;
  error.value = "";
  const found = new Map<string, FileItem>();
  const queue: { dir: string; depth: number }[] = [{ dir: "/sd", depth: 0 }];
  let dirsRead = 0;
  const maxDirs = 80;

  const worker = async () => {
    while (queue.length && dirsRead < maxDirs && seq === loadSeq && connected.value) {
      const next = queue.shift();
      if (!next) break;
      dirsRead += 1;
      try {
        const entries = await listDir(next.dir);
        if (seq !== loadSeq) return;
        for (const entry of entries) {
          const cleanName = entry.name.replace(/\/+$/, "");
          if (!cleanName || cleanName.startsWith(".")) continue;
          if (entry.directory) {
            if (next.depth < 4 && dirsRead + queue.length < maxDirs && !SKIP_DIR.test(cleanName)) {
              queue.push({ dir: `${next.dir.replace(/\/+$/, "")}/${cleanName}`, depth: next.depth + 1 });
            }
          } else {
            const item = toItem(entry);
            found.set(item.path, item);
          }
        }
        items.value = [...found.values()].sort((a, b) => (a.gcode !== b.gcode ? (a.gcode ? -1 : 1) : a.rel.localeCompare(b.rel, "zh-CN", { numeric: true })));
      } catch (err) {
        if (next.dir !== "/sd" || next.depth > 0) continue;
        if (seq === loadSeq) error.value = (err as Error).message || "读取设备文件失败";
      }
    }
  };
  await Promise.all([worker(), worker(), worker()]);
  if (seq !== loadSeq) return;
  loading.value = false;
  if (!error.value) loadedKey.value = key;
}

watch([connected, () => connection.value.connected_at, () => props.active], ([isConnected, , active]) => {
  if (isConnected && active) void loadAll(false);
  if (!isConnected) {
    ++loadSeq;
    loading.value = false;
    items.value = [];
    loadedKey.value = "";
  }
}, { immediate: true });

onUnmounted(() => { ++loadSeq; });
</script>

<template>
  <div class="gc-picker">
    <div v-if="!manualMode" class="gc-row">
      <select
        class="mk-ctl gc-select"
        :value="modelValue"
        :disabled="disabled || !isConnected"
        aria-label="设备加工文件"
        @change="emit('update:modelValue', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">{{ loading && !items.length ? '正在列出设备文件…' : `选择加工文件（已列出 ${items.length} 个）` }}</option>
        <option v-if="modelValue && !currentListed" :value="modelValue">{{ modelValue }}（当前指定）</option>
        <optgroup v-if="gcodeItems.length" label="G 代码文件">
          <option v-for="item in gcodeItems" :key="item.path" :value="item.path">{{ item.rel }}</option>
        </optgroup>
        <optgroup v-if="otherItems.length" label="其他文件">
          <option v-for="item in otherItems" :key="item.path" :value="item.path">{{ item.rel }}</option>
        </optgroup>
      </select>
      <button type="button" class="gc-icon" :disabled="disabled || !isConnected || loading || sessionBusy" title="重新列出设备上的全部文件" aria-label="刷新设备文件列表" @click="loadAll(true)">
        <span :class="{ spin: loading }">⟳</span>
      </button>
    </div>
    <div v-else class="gc-row">
      <input
        class="mk-ctl"
        :value="modelValue"
        type="text"
        placeholder="/sd/gcodes/example.nc"
        spellcheck="false"
        aria-label="手动输入加工文件路径"
        :disabled="disabled || !isConnected"
        @input="emit('update:modelValue', ($event.target as HTMLInputElement).value)"
      >
    </div>
    <div class="gc-meta">
      <span v-if="error" class="gc-err">{{ error }}</span>
      <span v-else-if="loading">正在扫描设备目录，已找到 {{ items.length }} 个文件…</span>
      <span v-else-if="!isConnected">连接设备后自动列出文件</span>
      <span v-else>已列出 {{ items.length }} 个文件<template v-if="gcodeItems.length">（G 代码 {{ gcodeItems.length }}）</template></span>
      <button type="button" class="gc-link" @click="manualMode = !manualMode">{{ manualMode ? "返回列表" : "手动输入" }}</button>
    </div>
  </div>
</template>

<style scoped>
.gc-picker { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.gc-row { display: flex; align-items: center; gap: 6px; min-width: 0; }
.gc-picker .mk-ctl { min-width: 0; width: 100%; height: 30px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12px; font-family: inherit; color-scheme: dark; outline: none; transition: border-color .12s, box-shadow .12s; }
.gc-picker .mk-ctl:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }
.gc-picker .mk-ctl:disabled { opacity: .55; cursor: not-allowed; }
.gc-select { flex: 1; height: 32px; font-size: 12px; cursor: pointer; }
.gc-icon { flex: none; width: 30px; height: 32px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface); color: var(--text-2); font-size: 14px; line-height: 1; }
.gc-icon:hover:not(:disabled) { border-color: var(--text-3); color: var(--text); }
.gc-icon:disabled { opacity: .45; cursor: not-allowed; }
.gc-icon .spin { display: inline-block; animation: gc-rot .9s linear infinite; }
@keyframes gc-rot { to { transform: rotate(360deg); } }
.gc-meta { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 16px; font-size: 10.5px; color: var(--text-3); }
.gc-err { color: var(--fail); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.gc-link { flex: none; color: var(--primary-strong); font-size: 11px; padding: 0 2px; }
.gc-link:hover { text-decoration: underline; }
@media (prefers-reduced-motion: reduce) { .gc-icon .spin { animation: none; } }
</style>
