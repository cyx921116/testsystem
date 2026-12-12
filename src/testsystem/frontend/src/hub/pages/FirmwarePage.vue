<script setup lang="ts">
/**
 * 固件仓库：上传固件并释放到全部终端（上传即下发，各终端几秒内下载并校验 SHA-256），
 * 查看版本、大小、校验和与被哪些流程引用，校验文件完整性，删除。
 * 同名固件重新上传 = 换一个版本：内容变了会产生新的主数据版本，各终端随之重新下载。
 */
import { computed, reactive, ref } from "vue";
import { api } from "../../lib/api";
import { FIRMWARE_COMPONENTS } from "../../lib/constants";
import { confirmDialog } from "../../stores/confirm";
import { hasFeature } from "../../stores/session";
import { toast } from "../../stores/toast";
import { clip, fmtBytes, fmtTime } from "../format";
import { hubOptions, loadOptions } from "../stores/options";
import type { HubFirmware } from "../types";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";

/** 单个固件的大小上限（与后端一致） */
const MAX_BYTES = 512 * 1024 * 1024;

const list = ref<HubFirmware[]>([]);
const loading = ref(true);
const error = ref("");
const keyword = ref("");
const writable = computed(() => hasFeature("firmware"));

async function load() {
  try {
    list.value = await api<HubFirmware[]>("/api/firmware");
    error.value = "";
  } catch (failure) {
    error.value = (failure as Error).message;
  } finally {
    loading.value = false;
  }
}
void load();
void loadOptions(true);

const visible = computed(() => {
  const text = keyword.value.trim().toLowerCase();
  return text ? list.value.filter((item) => [item.name, item.version, item.product_model, item.component, ...item.used_by].some((value) => value.toLowerCase().includes(text))) : list.value;
});
const broken = computed(() => list.value.filter((item) => !item.file_ok).length);

// ---------- 上传 ----------

const form = reactive({ file: null as File | null, version: "", product_model: "", component: "", description: "" });
const uploading = reactive({ active: false, percent: 0, name: "" });
const fileField = ref<HTMLInputElement | null>(null);
const existing = computed(() => (form.file ? list.value.find((item) => item.name === form.file?.name) : undefined));

function pick(event: Event) {
  form.file = (event.target as HTMLInputElement).files?.[0] ?? null;
}

function reset() {
  form.file = null;
  form.version = "";
  form.description = "";
  if (fileField.value) fileField.value.value = "";
}

/** 带进度条的上传：请求体是固件原始字节，元信息走查询参数（与终端的上传接口同形） */
function uploadFirmware(
  file: File, meta: typeof form, onProgress: (percent: number) => void,
): Promise<{ message: string }> {
  const query = new URLSearchParams({
    name: file.name, version: meta.version.trim(), product_model: meta.product_model, component: meta.component, description: meta.description.trim(),
  });
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", `/api/firmware/upload?${query.toString()}`);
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
        resolve({ message: payload?.message || "固件已释放" });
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

async function upload() {
  const file = form.file;
  if (!file || !form.version.trim()) return;
  if (file.size > MAX_BYTES) {
    toast(`固件文件超过 ${MAX_BYTES / 1024 / 1024} MB 上限`, "error");
    return;
  }
  uploading.active = true;
  uploading.percent = 0;
  uploading.name = file.name;
  try {
    const result = await uploadFirmware(file, form, (percent) => { uploading.percent = percent; });
    toast(result.message, "success");
    reset();
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    uploading.active = false;
  }
}

// ---------- 校验 / 删除 ----------

async function verify(item: HubFirmware) {
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.name)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
  await load();
}

async function remove(item: HubFirmware) {
  const ok = await confirmDialog({
    title: "删除固件",
    message: `确定删除固件「${item.name}」（v${item.version}）吗？\n各终端会同步移除；被未删除的流程引用时会拒绝删除。历史烧录记录保存的是名称 / 版本 / 校验和快照，不受影响。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.name)}`, { method: "DELETE" });
    toast(result.message, "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function copySha(item: HubFirmware) {
  try {
    await navigator.clipboard.writeText(item.sha256);
    toast("SHA-256 已复制", "success");
  } catch {
    toast(`SHA-256：${item.sha256}`, "");
  }
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <span>固件 <b class="num">{{ list.length }}</b> 份</span>
        <span v-if="broken" class="text-warn">{{ broken }} 份文件缺失</span>
        <span class="panel-note">上传即释放到全部终端，终端下载后校验 SHA-256</span>
      </div>
      <div class="toolbar-actions">
        <input v-model="keyword" class="input search" aria-label="搜索固件" placeholder="搜索名称 / 版本 / 引用它的流程" />
        <button class="btn btn-secondary btn-small" type="button" @click="load"><Icon name="refresh" />刷新</button>
      </div>
    </div>

    <div v-if="writable" class="grid">
      <Panel class="span-12" eyebrow="RELEASE" title="上传并释放固件">
        <form class="release" @submit.prevent="upload">
          <div class="field file-field">
            <span>固件文件</span>
            <div class="file-pick">
              <button class="btn btn-secondary btn-small" type="button" @click="fileField?.click()"><Icon name="file-text" />选择文件</button>
              <span class="file-name" :class="{ empty: !form.file }">{{ form.file ? `${form.file.name} · ${fmtBytes(form.file.size)}` : "还没有选择文件" }}</span>
              <input ref="fileField" class="file-native" type="file" aria-label="固件文件" @change="pick" />
            </div>
            <small v-if="existing" class="warn-note">同名固件已在仓库里（v{{ existing.version }}）：这次上传会换成下面填的版本，各终端重新下载</small>
          </div>
          <label class="field">
            <span>版本</span>
            <input v-model="form.version" class="input mono" maxlength="64" required placeholder="如 1.2.3" />
          </label>
          <label class="field">
            <span>适用产品</span>
            <select v-model="form.product_model" class="input">
              <option value="">（通用）</option>
              <option v-for="item in hubOptions.products" :key="item.code" :value="item.code">{{ item.code }}{{ item.name ? ` · ${item.name}` : "" }}</option>
            </select>
          </label>
          <label class="field">
            <span>部件</span>
            <select v-model="form.component" class="input">
              <option value="">（通用）</option>
              <option v-for="component in FIRMWARE_COMPONENTS" :key="component" :value="component">{{ component }}</option>
            </select>
          </label>
          <label class="field grow">
            <span>说明</span>
            <input v-model="form.description" class="input" maxlength="500" placeholder="改了什么" />
          </label>
          <div class="release-action">
            <button class="btn btn-primary" type="submit" :disabled="!form.file || !form.version.trim() || uploading.active">
              <Icon name="upload" />{{ uploading.active ? `上传中 ${uploading.percent}%` : "上传并释放到全部终端" }}
            </button>
            <small v-if="form.file">{{ form.file.name }} · {{ fmtBytes(form.file.size) }}</small>
          </div>
          <div v-if="uploading.active" class="release-progress"><span class="progress"><i :style="{ width: `${uploading.percent}%` }" /></span></div>
        </form>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="FIRMWARE" title="固件清单" :loading="loading" :error="error" :keep-content="!!list.length" @retry="load" :pad="false">
        <template #tools><span class="panel-note">{{ visible.length }} 份</span></template>
        <div v-if="list.length" class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>固件</th><th>版本</th><th>适用产品</th><th>部件</th><th class="num">大小</th><th>SHA-256</th><th>引用它的流程</th><th>文件</th><th>发布</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in visible" :key="item.name">
                <td><span class="cell-main">{{ item.name }}</span><span class="cell-sub" :title="item.description">{{ item.description || "—" }}</span></td>
                <td class="mono">v{{ item.version }}</td>
                <td class="mono">{{ item.product_model || "通用" }}</td>
                <td>{{ item.component || "通用" }}</td>
                <td class="num">{{ fmtBytes(item.size) }}</td>
                <td><button class="text-button mono sha" type="button" title="点击复制完整的 SHA-256" @click="copySha(item)">{{ clip(item.sha256, 20) }}</button></td>
                <td><span class="cell-main" :title="item.used_by.join('、')">{{ item.used_by.length ? clip(item.used_by.join("、"), 40) : "—" }}</span></td>
                <td><span class="badge" :class="item.file_ok ? 'badge-pass' : 'badge-fail'">{{ item.file_ok ? "完好" : "文件缺失" }}</span></td>
                <td><span class="cell-main">{{ item.released_by || "—" }}</span><span class="cell-sub mono">{{ fmtTime(item.updated_at) }}</span></td>
                <td v-if="writable" class="num actions">
                  <button class="text-button" type="button" @click="verify(item)">校验</button>
                  <button class="text-button danger" type="button" @click="remove(item)">删除</button>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="!visible.length" class="panel-empty">没有匹配「{{ keyword }}」的固件</div>
        </div>
        <div v-else class="panel-state state-empty">
          <b>固件仓库是空的</b>
          <span>{{ writable ? "在上方上传第一份固件：带烧录步骤的流程发布前，要先把它引用的固件释放到仓库" : "请有固件管理权限的同事上传" }}</span>
        </div>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.search { width: 240px; }
.release { display: flex; align-items: end; flex-wrap: wrap; gap: 12px 14px; }
.release .field { flex: 0 1 150px; min-width: 130px; }
.release .field.grow { flex: 1 1 200px; }
.file-field { flex: 1 1 260px !important; }
/* 原生文件框在深色主题里很突兀：藏起来，用“选择文件”按钮 + 文件名代替 */
.file-pick { position: relative; display: flex; align-items: center; gap: 10px; min-width: 0; height: 30px; padding: 0 10px 0 5px; border: 1px solid var(--border); border-radius: 6px; background: rgba(11, 20, 38, .55); }
.file-pick:hover, .file-pick:focus-within { border-color: var(--border-strong, var(--c-cyan)); }
.file-native { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.file-name { overflow: hidden; font-size: 12.5px; text-overflow: ellipsis; white-space: nowrap; }
.file-name.empty { color: var(--text-4); }
.warn-note { color: var(--warning); }
.release-action { display: flex; flex-direction: column; gap: 4px; align-items: stretch; }
.release-action small { color: var(--text-3); font-size: 11.5px; text-align: center; }
.release-progress { flex-basis: 100%; }
.release-progress .progress { display: block; width: 100%; height: 4px; }
td.actions { white-space: nowrap; }
.sha { font-size: 12px; }
</style>
