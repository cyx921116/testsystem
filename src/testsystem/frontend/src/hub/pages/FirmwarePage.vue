<script setup lang="ts">
import { askChangeNote } from "../../lib/changeNote";
/**
 * 固件仓库：上传固件并释放到全部终端（上传即下发，各终端几秒内下载并校验 SHA-256），
 * 查看版本历史、大小、校验和与被哪些流程引用，校验文件完整性，删除版本或整个固件。
 * 同名固件重新上传 = 登记一个新版本并设为当前：旧版本的行与文件保留在历史里，随时可回滚。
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
import AppModal from "../../components/AppModal.vue";
import Panel from "../components/Panel.vue";

/** 单个固件的大小上限（与后端一致） */
const MAX_BYTES = 512 * 1024 * 1024;

const list = ref<HubFirmware[]>([]);
const loading = ref(true);
const error = ref("");
const keyword = ref("");
/** 产品 / 部件筛选（与终端固件仓一致）："" = 全部，"(通用)" = 未指定 */
const productFilter = ref("");
const componentFilter = ref("");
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
void loadComponents();

const visible = computed(() => {
  const text = keyword.value.trim().toLowerCase();
  const filtered = text
    ? list.value.filter((item) => [item.name, item.version, item.product_model, item.component, item.description, item.sha256, ...item.used_by]
        .some((value) => String(value ?? "").toLowerCase().includes(text)))
    : list.value;
  const rows = productFilter.value || componentFilter.value
    ? filtered.filter((item) => {
        const model = (item.product_model || "").trim();
        if (productFilter.value && (productFilter.value === "(通用)" ? Boolean(model) : model !== productFilter.value)) return false;
        const component = (item.component || "").trim();
        if (componentFilter.value && (componentFilter.value === "(通用)" ? Boolean(component) : component !== componentFilter.value)) return false;
        return true;
      })
    : filtered;
  // 排序：同名聚在一起，当前版本排最前，历史版本按更新时间倒序跟上
  return [...rows].sort((a, b) => {
    if (a.name !== b.name) return a.name.localeCompare(b.name);
    if (a.active !== b.active) return a.active ? -1 : 1;
    return String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
  });
});
const broken = computed(() => list.value.filter((item) => !item.file_ok).length);
/** 部件名单与引用数：来自主服务端（控制台「部件管理」维护），接口暂时不可用时退回种子默认（与终端同款兜底） */
const componentList = ref<string[]>([...FIRMWARE_COMPONENTS]);
const componentUsageMap = ref<Record<string, number>>({});

async function loadComponents() {
  try {
    const result = await api<{ components: string[]; usage: Record<string, number> }>("/api/firmware/components");
    componentList.value = result.components?.length ? result.components : [...FIRMWARE_COMPONENTS];
    componentUsageMap.value = result.usage || {};
  } catch {
    // 接口暂时不可用：保留现有名单（或种子默认），上传与筛选仍可用
  }
}

/** 产品筛选选项：仓里出现过的产品型号；「（通用）」口径在模板里单独给一项 */
const productOptions = computed<string[]>(() =>
  [...new Set(list.value.map((item) => (item.product_model || "").trim()).filter(Boolean))].sort((a, b) => a.localeCompare(b)));

function productCount(model: string): number {
  return list.value.filter((item) => ((item.product_model || "").trim() || "(通用)") === model).length;
}

function componentCount(name: string): number {
  return list.value.filter((item) => ((item.component || "").trim() || "(通用)") === name).length;
}

/** 上传表单的部件下拉：名单在「部件管理」里维护（与终端一致，不再是常量+仓里收集） */
const componentOptions = computed<string[]>(() => componentList.value);
/** 同名固件的版本数（组头提示用） */
const versionCounts = computed<Map<string, number>>(() => {
  const counts = new Map<string, number>();
  for (const item of list.value) counts.set(item.name, (counts.get(item.name) ?? 0) + 1);
  return counts;
});

// ---------- 上传 ----------

const form = reactive({ file: null as File | null, version: "", product_model: "", component: "", description: "", set_active: true });
const uploading = reactive({ active: false, percent: 0, name: "" });
const fileField = ref<HTMLInputElement | null>(null);
const dragOver = ref(false);
const existing = computed(() => (form.file ? list.value.find((item) => item.name === form.file?.name && item.active) : undefined));

function pick(event: Event) {
  form.file = (event.target as HTMLInputElement).files?.[0] ?? null;
}

/** 拖放入仓：与点「选择文件」同一条路径（换同名文件时原生框的 change 不触发，先清空） */
function onDrop(event: DragEvent) {
  dragOver.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (!file) return;
  form.file = file;
  if (fileField.value) fileField.value.value = "";
}

function reset() {
  form.file = null;
  form.version = "";
  form.description = "";
  form.set_active = true;
  if (fileField.value) fileField.value.value = "";
}

/** 带进度条的上传：请求体是固件原始字节，元信息走查询参数（与终端的上传接口同形） */
async function uploadFirmware(
  file: File, meta: typeof form, onProgress: (percent: number) => void,
): Promise<{ message: string }> {
  const query = new URLSearchParams({
    name: file.name, version: meta.version.trim(), product_model: meta.product_model, component: meta.component, description: meta.description.trim(),
    set_active: meta.set_active ? "true" : "false",
  });
  const note = await askChangeNote("上传固件", file.name + " · " + query.get("version"));
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", `/api/firmware/upload?${query.toString()}`);
    request.setRequestHeader("X-Change-Note", note);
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

// ---------- 校验 / 激活 / 删除 ----------

async function verify(item: HubFirmware) {
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
  await load();
}

/** 把一个历史版本设回当前版本（回滚）：进变更日志，各终端随之把这一版重新下载为当前版本。 */
async function activate(item: HubFirmware) {
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/activate`, { method: "POST", changeTarget: item.name + " · " + item.version });
    toast(result.message, "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

/** 删除：当前版本行 = 删整个固件（全部版本一起，下发墓碑各终端同步移除）；
 *  历史版本行 = 只删这一版（本地清理，当前版本与终端不受影响）。 */
async function remove(item: HubFirmware) {
  const whole = item.active;
  const ok = await confirmDialog({
    title: whole ? "删除整个固件？" : "删除这个历史版本？",
    message: whole
      ? `确定删除固件「${item.name}」的全部 ${versionCounts.value.get(item.name) ?? 1} 个版本吗？\n各终端会同步移除；被未删除的流程引用时会拒绝删除。历史烧录记录保存的是名称 / 版本 / 校验和快照，不受影响。`
      : `确定删除「${item.name}」的历史版本 v${item.version} 吗？\n只删除这一版（当前版本 v${list.value.find((entry) => entry.name === item.name && entry.active)?.version ?? "?"} 不变，终端不受影响）；被流程用 名称@版本 钉住时会拒绝删除。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  const target = encodeURIComponent(whole ? item.name : item.id);
  try {
    const result = await api<{ message: string }>(`/api/firmware/${target}`, { method: "DELETE" });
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

// ---------- 部件管理（弹窗，与终端固件管理页同款交互） ----------

const componentsOpen = ref(false);
const newComponent = ref("");
const componentBusy = ref(false);
/** 行内改名：renamingComponent = 原部件名（null = 没有行在改名），renameDraft = 输入框当前值 */
const renamingComponent = ref<string | null>(null);
const renameDraft = ref("");

function componentUsage(name: string): number {
  return componentUsageMap.value[name] || 0;
}

async function refreshComponents() {
  await Promise.all([load(), loadComponents()]);
}

/** 新增部件：后端会拦重复名与「通用」保留字，409/422 走 toast。 */
async function addComponent() {
  const name = newComponent.value.trim();
  if (!name || componentBusy.value) return;
  componentBusy.value = true;
  try {
    const result = await api<{ message: string }>("/api/firmware/components", { method: "POST", body: { name } });
    toast(result.message, "success");
    newComponent.value = "";
    await refreshComponents();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    componentBusy.value = false;
  }
}

function startRename(name: string) {
  renamingComponent.value = name;
  renameDraft.value = name;
}

function cancelRename() {
  renamingComponent.value = null;
  renameDraft.value = "";
}

/** 部件改名：仓库里引用该部件的固件版本由后端一并更新。 */
async function submitRename(original: string) {
  const name = renameDraft.value.trim();
  if (!name || name === original || componentBusy.value) return;
  componentBusy.value = true;
  try {
    const result = await api<{ message: string }>(`/api/firmware/components/${encodeURIComponent(original)}`, {
      method: "PUT",
      body: { name },
    });
    toast(result.message, "success");
    cancelRename();
    if (componentFilter.value === original) componentFilter.value = name;
    await refreshComponents();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    componentBusy.value = false;
  }
}

/** 删除部件：仍有固件版本引用时后端会拒绝（409），确认框先讲清楚。 */
async function removeComponent(name: string) {
  if (componentBusy.value) return;
  const usage = componentUsage(name);
  const ok = await confirmDialog({
    title: "删除固件部件？",
    message: usage
      ? `部件「${name}」正被 ${usage} 个固件版本引用，删除会被拒绝；请先修改这些固件的部件（或删除固件）。`
      : `部件「${name}」将从名单移除；之后上传固件不再可选，已删部件无法恢复。`,
    confirmLabel: "删除部件",
    danger: true,
  });
  if (!ok) return;
  componentBusy.value = true;
  try {
    const result = await api<{ message: string }>(`/api/firmware/components/${encodeURIComponent(name)}`, { method: "DELETE" });
    toast(result.message, "success");
    if (componentFilter.value === name) componentFilter.value = "";
    await refreshComponents();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    componentBusy.value = false;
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
        <input v-model="keyword" class="input search" aria-label="搜索固件" placeholder="搜索名称 / 版本 / 说明 / SHA" />
        <button class="btn btn-secondary btn-small" type="button" @click="load"><Icon name="refresh" />刷新</button>
      </div>
    </div>

    <div v-if="writable" class="grid">
      <Panel class="span-12" eyebrow="RELEASE" title="上传并释放固件">
        <template #tools><span class="panel-note">同名固件重新上传 = 登记新版本并设为当前，旧版本保留可回滚</span></template>
        <form class="release" @submit.prevent="upload">
          <!-- ① 文件行：整行投放目标（点击 / 拖放都行） -->
          <div
            class="file-drop"
            :class="{ drag: dragOver, filled: form.file }"
            role="button"
            tabindex="0"
            @click="fileField?.click()"
            @keydown.enter.prevent="fileField?.click()"
            @keydown.space.prevent="fileField?.click()"
            @dragover.prevent="dragOver = true"
            @dragleave.prevent="dragOver = false"
            @drop.prevent="onDrop"
          >
            <span class="icon-wrap"><Icon name="upload" /></span>
            <span class="file-main">
              <span class="file-title" :class="{ empty: !form.file }">{{ form.file ? `${form.file.name} · ${fmtBytes(form.file.size)}` : "点击选择固件文件，或把文件拖到这里" }}</span>
              <span class="file-sub">{{ form.file ? "上传后自动计算 SHA-256，各终端下载后逐字节校验" : "支持 .bin / .hex / .elf / .zip 等，单份最大 512 MB；上传后自动计算 SHA-256" }}</span>
            </span>
            <button class="btn btn-secondary btn-small pick-btn" type="button" @click.stop="fileField?.click()"><Icon name="file-text" />选择文件</button>
            <input ref="fileField" class="file-native" type="file" aria-label="固件文件" @change="pick" />
          </div>
          <div v-if="existing" class="warn-strip">
            ⚠ 同名固件已在仓库里（当前 v{{ existing.version }}）：这次上传会新增一个版本{{ form.set_active ? "并设为当前，各终端重新下载" : "（暂不发布）" }}，旧版本保留在历史里
          </div>

          <!-- ② 信息行：等高对齐的四列 -->
          <div class="meta-grid">
            <label class="field">
              <span>版本 <i class="req">*</i></span>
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
              <select v-model="form.component" class="input" title="部件在各终端按其部件名单过滤：名单里的原样入库，名单外的按通用入库">
                <option value="">（通用）</option>
                <option v-for="component in componentOptions" :key="component" :value="component">{{ component }}</option>
              </select>
              <small>终端按各自部件名单过滤入库</small>
            </label>
            <label class="field">
              <span>说明</span>
              <input v-model="form.description" class="input" maxlength="500" placeholder="改了什么" />
            </label>
          </div>

          <!-- ③ 发布行：发布方式卡片 + 动作 -->
          <div class="publish-row">
            <div class="mode-cards">
              <label class="mode-card" :class="{ on: form.set_active }">
                <input v-model="form.set_active" type="radio" name="release-mode" :value="true" />
                <span class="radio" />
                <span class="mode-text"><b>上传后设为当前版本</b><small>各终端下载这一版用于烧录；历史版本随时可回滚</small></span>
              </label>
              <label class="mode-card" :class="{ on: !form.set_active }">
                <input v-model="form.set_active" type="radio" name="release-mode" :value="false" />
                <span class="radio" />
                <span class="mode-text"><b>只进仓库，暂不发布</b><small>先存进来不动当前版本，之后在清单里「设为当前」</small></span>
              </label>
            </div>
            <div class="release-action">
              <span v-if="form.file" class="hint mono" :title="`${form.file.name} · ${fmtBytes(form.file.size)}`">{{ form.file.name }} · {{ fmtBytes(form.file.size) }}</span>
              <button class="btn btn-primary" type="submit" :disabled="!form.file || !form.version.trim() || uploading.active">
                <Icon name="upload" />{{ uploading.active ? `上传中 ${uploading.percent}%` : form.set_active ? "上传并释放到全部终端" : "上传到仓库（暂不发布）" }}
              </button>
            </div>
          </div>
          <div v-if="uploading.active" class="release-progress"><span class="progress"><i :style="{ width: `${uploading.percent}%` }" /></span></div>
        </form>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="FIRMWARE" title="固件清单" :loading="loading" :error="error" :keep-content="!!list.length" @retry="load" :pad="false">
        <template #tools>
          <span class="panel-note num">{{ visible.length }} 份</span>
          <select v-model="productFilter" class="input filter-select" aria-label="按产品筛选固件">
            <option value="">全部产品</option>
            <option v-for="model in productOptions" :key="model" :value="model">{{ model }}（{{ productCount(model) }}）</option>
            <option value="(通用)">通用（未指定产品）（{{ productCount("(通用)") }}）</option>
          </select>
          <select v-model="componentFilter" class="input filter-select" aria-label="按部件筛选固件">
            <option value="">全部部件</option>
            <option v-for="component in componentOptions" :key="component" :value="component">{{ component }}（{{ componentCount(component) }}）</option>
            <option value="(通用)">通用（未指定部件）（{{ componentCount("(通用)") }}）</option>
          </select>
          <button v-if="writable" class="btn btn-secondary btn-small" type="button" @click="componentsOpen = true">部件管理</button>
        </template>
        <div v-if="list.length" class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>固件</th><th>版本</th><th>适用产品</th><th>部件</th><th class="num">大小</th><th>SHA-256</th><th>引用它的流程</th><th>文件</th><th>发布</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in visible" :key="item.id">
                <td>
                  <span class="cell-main">{{ item.name }}</span>
                  <span class="cell-sub" :title="item.description">{{ item.description || "—" }}</span>
                  <span v-if="(versionCounts.get(item.name) ?? 0) > 1" class="cell-sub">{{ versionCounts.get(item.name) }} 个版本</span>
                </td>
                <td class="mono">v{{ item.version }}<span v-if="item.active" class="badge badge-pass badge-current">当前</span></td>
                <td class="mono">{{ item.product_model || "通用" }}</td>
                <td>{{ item.component || "通用" }}</td>
                <td class="num">{{ fmtBytes(item.size) }}</td>
                <td><button class="text-button mono sha" type="button" title="点击复制完整的 SHA-256" @click="copySha(item)">{{ clip(item.sha256, 20) }}</button></td>
                <td><span class="cell-main" :title="item.used_by.join('、')">{{ item.used_by.length ? clip(item.used_by.join("、"), 40) : "—" }}</span></td>
                <td><span class="badge" :class="item.file_ok ? 'badge-pass' : 'badge-fail'">{{ item.file_ok ? "完好" : "文件缺失" }}</span></td>
                <td><span class="cell-main">{{ item.released_by || "—" }}</span><span class="cell-sub mono">{{ fmtTime(item.updated_at) }}</span></td>
                <td v-if="writable" class="num actions">
                  <button class="text-button" type="button" @click="verify(item)">校验</button>
                  <button v-if="!item.active" class="text-button" type="button" @click="activate(item)">设为当前</button>
                  <button class="text-button danger" type="button" @click="remove(item)">{{ item.active ? "删除固件" : "删除版本" }}</button>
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

    <!-- 部件管理弹窗：固件部件名单的增删改；引用数来自固件仓，被引用的部件删不掉 -->
    <AppModal :open="componentsOpen" title="固件部件" eyebrow="COMPONENTS" width="480px" @close="componentsOpen = false">
      <div class="component-mgr">
        <p class="component-mgr-note">部件用于按整机部位归类固件（产品下的二级索引）；被固件引用的部件不能删除，改名时引用它的固件版本会一并更新。</p>
        <form class="component-add-row" @submit.prevent="addComponent">
          <input v-model="newComponent" class="input" placeholder="新部件名，如：视觉模块" aria-label="新部件名" maxlength="64">
          <button class="btn btn-primary" type="submit" :disabled="!newComponent.trim() || componentBusy">添加</button>
        </form>
        <ul class="component-list">
          <li v-for="component in componentList" :key="component" class="component-row">
            <template v-if="renamingComponent === component">
              <input v-model="renameDraft" class="input component-rename-input" aria-label="新部件名" maxlength="64" @keyup.enter="submitRename(component)" @keyup.esc="cancelRename">
              <button class="btn btn-small btn-primary" type="button" :disabled="componentBusy || !renameDraft.trim() || renameDraft.trim() === component" @click="submitRename(component)">保存</button>
              <button class="btn btn-small btn-ghost" type="button" @click="cancelRename">取消</button>
            </template>
            <template v-else>
              <span class="component-name">{{ component }}</span>
              <span class="component-usage" :class="{ free: !componentUsage(component) }">{{ componentUsage(component) ? `${componentUsage(component)} 个固件` : "未使用" }}</span>
              <span class="component-actions">
                <button class="fw-link" type="button" @click="startRename(component)">重命名</button>
                <button class="fw-link danger-text" type="button" @click="removeComponent(component)">删除</button>
              </span>
            </template>
          </li>
          <li v-if="!componentList.length" class="component-empty">部件名单为空：上传固件时只能选「通用」，先在上面添加部件</li>
        </ul>
      </div>
      <template #footer>
        <button class="btn btn-secondary" type="button" @click="componentsOpen = false">完成</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.search { width: 240px; max-width: 100%; }

/* ---------- 上传区：文件行 → 信息行 → 发布行 三段式 ---------- */
.release { display: flex; flex-direction: column; gap: 12px; }

/* ① 文件行：整行投放目标，点击 / 拖放都行 */
.file-drop {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 14px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: rgba(2, 6, 16, .35);
  cursor: pointer;
  transition: border-color .12s, background .12s;
}
.file-drop:hover, .file-drop.drag { border-color: var(--primary); background: var(--primary-soft); }
.file-drop.filled { border-style: solid; }
.file-drop:focus-visible { outline: none; border-color: var(--primary); box-shadow: var(--glow-primary); }
.icon-wrap { display: flex; align-items: center; justify-content: center; width: 36px; height: 36px; border-radius: 8px; background: var(--surface-3); color: var(--primary); flex: none; }
.icon-wrap svg { width: 17px; height: 17px; }
.file-main { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 1px; }
.file-title { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.file-title.empty { color: var(--text-3); font-weight: 400; }
.file-sub { color: var(--text-3); font-size: 11.5px; }
/* 原生文件框在深色主题里很突兀：藏起来，用文件行 + 「选择文件」按钮代替 */
.file-native { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.warn-strip { padding: 7px 12px; border: 1px solid rgba(251, 191, 36, .3); border-radius: var(--radius); background: var(--warning-soft); color: var(--warning); font-size: 12px; }
.req { color: var(--fail); font-style: normal; }

/* ② 信息行：等高对齐的四列（窄屏 2 列 / 1 列） */
.meta-grid { display: grid; grid-template-columns: minmax(140px, 180px) minmax(170px, 1fr) minmax(170px, 1fr) minmax(220px, 1.6fr); gap: 12px 14px; }
.meta-grid .field small { display: block; margin-top: 3px; color: var(--text-3); font-size: 11px; line-height: 1.5; }

/* ③ 发布行：左边发布方式卡片，右边动作 */
.publish-row { display: flex; align-items: stretch; justify-content: space-between; flex-wrap: wrap; gap: 12px 16px; padding-top: 12px; border-top: 1px solid var(--border); }
.mode-cards { display: flex; gap: 10px; flex-wrap: wrap; }
.mode-card {
  position: relative;
  display: flex;
  gap: 9px;
  align-items: flex-start;
  width: 252px;
  max-width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-lg);
  background: rgba(2, 6, 16, .35);
  cursor: pointer;
  transition: border-color .12s, background .12s;
}
.mode-card:hover { border-color: var(--text-4); }
.mode-card input { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.mode-card .radio { width: 14px; height: 14px; margin-top: 2.5px; border-radius: 50%; border: 1.5px solid var(--text-3); flex: none; position: relative; }
.mode-card.on { border-color: var(--primary-border); background: var(--primary-soft); }
.mode-card.on .radio { border-color: var(--primary); }
.mode-card.on .radio::after { content: ""; position: absolute; inset: 2.5px; border-radius: 50%; background: var(--primary); }
.mode-card b { display: block; font-size: 12.5px; font-weight: 600; }
.mode-card.on b { color: var(--primary-strong); }
.mode-card small { display: block; margin-top: 1px; color: var(--text-3); font-size: 11px; line-height: 1.45; }
.release-action { display: flex; align-items: center; gap: 12px; margin-left: auto; min-width: 0; }
.release-action .hint { color: var(--text-3); font-size: 11.5px; max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.release-progress { width: 100%; }
.release-progress .progress { display: block; width: 100%; height: 4px; }
/* 窄屏：四列 → 两列 → 一列；发布行上下堆叠 */
@media (max-width: 1100px) {
  .meta-grid { grid-template-columns: 1fr 1fr; }
}
@media (max-width: 640px) {
  .meta-grid { grid-template-columns: 1fr; }
  .publish-row { flex-direction: column; }
  .mode-cards { width: 100%; }
  .mode-card { flex: 1 1 240px; width: auto; }
  .release-action { margin-left: 0; width: 100%; }
  .release-action .btn { flex: 1; }
}

/* ---------- 固件清单 ---------- */
td.actions { white-space: nowrap; }
.sha { font-size: 12px; }
/* 当前版本徽标 */
.badge-current { margin-left: 6px; font-size: 10.5px; }
/* 窄屏：清单列多，横向滚动而不是把列压扁 */
.table-wrap .data-table { min-width: 920px; }

/* ---------- 面板头筛选与部件管理 ---------- */
.filter-select { height: 30px; width: auto; min-width: 104px; max-width: 160px; padding-top: 0; padding-bottom: 0; font-size: 12.5px; }
/* 部件管理与旁边的下拉同高同款描边同款底色（input-bg），整排筛选控件视觉一致（与终端固件仓同款） */
.panel-tools > .btn { height: 30px; background: var(--input-bg); }
.fw-link { padding: 0; border: none; background: transparent; color: var(--link); font-size: 12px; font-weight: 600; cursor: pointer; font-family: inherit; }
.fw-link:hover { color: var(--primary-strong); text-decoration: underline; }
.danger-text { color: var(--fail); }

/* ---------- 部件管理弹窗 ---------- */
.component-mgr { display: grid; gap: 12px; }
.component-mgr-note { margin: 0; color: var(--text-3); font-size: 12px; line-height: 1.6; }
.component-add-row { display: flex; gap: 8px; }
.component-add-row input { flex: 1; min-width: 0; }
.component-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.component-row { display: flex; align-items: center; gap: 10px; padding: 8px 12px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--input-bg); }
.component-rename-input { flex: 1; min-width: 0; height: 30px; }
.component-name { font-size: 13px; color: var(--text); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.component-usage { flex: none; margin-left: auto; font-size: 11px; color: var(--text-2); background: var(--surface-3); border-radius: 8px; padding: 1px 8px; white-space: nowrap; }
.component-usage.free { color: var(--text-3); }
.component-actions { flex: none; display: flex; gap: 12px; }
.component-empty { padding: 12px; color: var(--text-3); font-size: 12px; text-align: center; border: 1px dashed var(--border-strong); border-radius: var(--radius-lg); }
</style>
