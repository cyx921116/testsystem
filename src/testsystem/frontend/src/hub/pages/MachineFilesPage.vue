<script setup lang="ts">
/**
 * 机器文件库（主服务端控制台）：出厂 TF 卡源文件集按机型分库管理。
 * 左侧机型库列表（新建=直接在右栏输入机型名上传），右栏文件清单表 + 上传（多文件保留相对路径 / zip 解包）
 * + 单文件删除 / 整库删除。终端同步循环按 sha256 差异拉取到本机 machine_files/<机型>/（只增改不删）。
 */
import { computed, onMounted, ref } from "vue";
import { api } from "../../lib/api";
import { fmtBytes } from "../format";
import { toast } from "../../stores/toast";
import Panel from "../components/Panel.vue";

interface ManifestFile {
  path: string;
  sha256: string;
  bytes: number;
}
interface MachineCollection {
  model: string;
  revision: number;
  updated_at: string;
  files: ManifestFile[];
}

const collections = ref<MachineCollection[]>([]);
const currentModel = ref("");
const newModel = ref("");
const uploading = ref(false);
const uploadingZip = ref(false);
const fileInput = ref<HTMLInputElement | undefined>();
const zipInput = ref<HTMLInputElement | undefined>();

const current = computed(() => collections.value.find((item) => item.model === currentModel.value));
const totalBytes = computed(() => current.value?.files.reduce((sum, entry) => sum + entry.bytes, 0) ?? 0);

async function loadCollections() {
  collections.value = await api<MachineCollection[]>("/api/hub/machine-files");
  if (!collections.value.some((item) => item.model === currentModel.value)) {
    currentModel.value = collections.value[0]?.model ?? "";
  }
}

onMounted(() => {
  void loadCollections();
});

function requireModel(): string | null {
  const model = (currentModel.value || newModel.value).trim();
  if (!model) {
    toast("先选择机型库，或在上面输入要新建的机型名", "error");
    return null;
  }
  return model;
}

async function pickFiles(event: Event) {
  const input = event.target as HTMLInputElement;
  const picked = Array.from(input.files ?? []);
  input.value = "";
  const model = requireModel();
  if (!model || !picked.length) return;
  uploading.value = true;
  try {
    let done = 0;
    for (const file of picked) {
      // 保留浏览器目录上传时的相对路径（webkitRelativePath），纯选文件时就是文件名
      const relative = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
      const url = `/api/hub/machine-files/${encodeURIComponent(model)}/file?path=${encodeURIComponent(relative)}`;
      await api(url, { method: "PUT", body: file });
      done += 1;
    }
    currentModel.value = model;
    newModel.value = "";
    await loadCollections();
    toast(`已上传 ${done} 个文件到 ${model}`, "success");
  } finally {
    uploading.value = false;
  }
}

async function pickZip(event: Event) {
  const input = event.target as HTMLInputElement;
  const picked = input.files?.[0];
  input.value = "";
  const model = requireModel();
  if (!model || !picked) return;
  uploadingZip.value = true;
  try {
    await api(`/api/hub/machine-files/${encodeURIComponent(model)}/zip`, { method: "POST", body: picked });
    currentModel.value = model;
    newModel.value = "";
    await loadCollections();
    toast(`压缩包已解包进 ${model}`, "success");
  } finally {
    uploadingZip.value = false;
  }
}

async function removeFile(entry: ManifestFile) {
  const model = currentModel.value;
  if (!model || !window.confirm(`从 ${model} 删除 ${entry.path}？（终端本机已拉取的副本会保留）`)) return;
  await api(`/api/hub/machine-files/${encodeURIComponent(model)}/file?path=${encodeURIComponent(entry.path)}`, { method: "DELETE" });
  await loadCollections();
}

async function removeModel() {
  const model = currentModel.value;
  if (!model || !window.confirm(`删除整个机型库 ${model}？（共 ${current.value?.files.length ?? 0} 个文件）`)) return;
  await api(`/api/hub/machine-files/${encodeURIComponent(model)}`, { method: "DELETE" });
  currentModel.value = "";
  await loadCollections();
}

const shortSha = (value: string) => value.slice(0, 12);
</script>

<template>
  <div class="machine-files-page">
    <div class="page-grid">
      <div class="model-list">
        <Panel eyebrow="LIBRARY" title="机型库">
          <button
            v-for="item in collections"
            :key="item.model"
            type="button"
            class="model-card"
            :class="{ active: currentModel === item.model }"
            @click="currentModel = item.model"
          >
            <b>{{ item.model }}</b>
            <span>{{ item.files.length }} 个文件 · r{{ item.revision }}</span>
          </button>
          <div v-if="!collections.length" class="empty-row">还没有机型库：右侧输入机型名并上传第一个文件</div>
        </Panel>
      </div>

      <div class="main-col">
        <Panel eyebrow="TARGET" title="上传目标机型">
          <div class="target-row">
            <input v-model="newModel" class="input model-input" placeholder="机型名（如 A1SATC），留空则上传到当前选中的库">
            <button class="btn" type="button" :disabled="uploading" @click="fileInput?.click()">
              {{ uploading ? "上传中…" : "上传文件（可多选）" }}
            </button>
            <button class="btn" type="button" :disabled="uploadingZip" @click="zipInput?.click()">
              {{ uploadingZip ? "解包中…" : "上传 zip 包" }}
            </button>
            <input ref="fileInput" type="file" multiple hidden @change="pickFiles">
            <input ref="zipInput" type="file" accept=".zip" hidden @change="pickZip">
          </div>
          <p class="target-note">文件按原始相对路径入库（目录多选保留目录结构）；zip 自动解包。终端按 sha256 差异拉取，只增改不删。</p>
        </Panel>

        <Panel v-if="current" :eyebrow="`MODEL · ${current.model}`" :title="`${current.model} 的文件清单`">
          <template #tools>
            <button class="btn btn-danger btn-small" type="button" @click="removeModel">删除整个机型库</button>
          </template>
          <div class="meta-row">
            <span>清单 revision r{{ current.revision }}</span>
            <span>{{ current.files.length }} 个文件 · 共 {{ fmtBytes(totalBytes) }}</span>
            <span>更新于 {{ current.updated_at || "—" }}</span>
          </div>
          <table class="file-table">
            <thead>
              <tr><th>相对路径</th><th>大小</th><th>sha256</th><th /></tr>
            </thead>
            <tbody>
              <tr v-for="entry in current.files" :key="entry.path">
                <td class="path-cell">{{ entry.path }}</td>
                <td class="num-cell">{{ fmtBytes(entry.bytes) }}</td>
                <td class="sha-cell" :title="entry.sha256">{{ shortSha(entry.sha256) }}…</td>
                <td class="op-cell">
                  <button class="btn btn-small btn-danger" type="button" @click="removeFile(entry)">删除</button>
                </td>
              </tr>
            </tbody>
          </table>
        </Panel>
        <Panel v-else eyebrow="MODEL" title="文件清单" :keep-content="collections.length > 0">
          <div class="empty-row">左侧选择机型库，或在上面输入机型名上传文件</div>
        </Panel>
      </div>
    </div>
  </div>
</template>

<style scoped>
.machine-files-page { display: flex; flex-direction: column; }
.page-grid { display: grid; grid-template-columns: minmax(220px, 300px) minmax(0, 1fr); gap: 12px; align-items: start; }
@media (max-width: 1100px) { .page-grid { grid-template-columns: 1fr; } }
.model-list { display: flex; flex-direction: column; }
.model-card {
  display: flex; flex-direction: column; gap: 2px; text-align: left; cursor: pointer; width: 100%;
  padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 8px;
  background: var(--panel-bg, var(--surface)); color: var(--text);
}
.model-card:hover { border-color: var(--border-strong); }
.model-card.active { border-color: var(--primary-border); background: linear-gradient(90deg, var(--primary-soft), transparent); }
.model-card b { font-size: 13px; }
.model-card span { font-size: 11px; color: var(--text-3); }
.empty-row { padding: 20px 12px; text-align: center; color: var(--text-4); font-size: 12.5px; }
.main-col { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.target-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.model-input { width: 280px; max-width: 100%; }
.target-note { margin: 8px 0 0; font-size: 11.5px; color: var(--text-4); line-height: 1.6; }
.meta-row { display: flex; gap: 16px; flex-wrap: wrap; font-size: 11.5px; color: var(--text-3); margin-bottom: 10px; }
.file-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.file-table th { text-align: left; color: var(--text-4); font-weight: 600; font-size: 11px; padding: 6px 8px; border-bottom: 1px solid var(--border); }
.file-table td { padding: 7px 8px; border-bottom: 1px solid var(--border); }
.path-cell { font-family: var(--font-mono, monospace); font-size: 11.5px; overflow-wrap: anywhere; }
.num-cell { white-space: nowrap; color: var(--text-2); }
.sha-cell { font-family: var(--font-mono, monospace); color: var(--text-4); }
.op-cell { text-align: right; white-space: nowrap; }
</style>
