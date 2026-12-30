<script setup lang="ts">
import { askChangeNote } from "../lib/changeNote";
/** 固件管理页：固件仓（一行并排两列卡片，版本历史收进右侧抽屉）+ 烧录通道两个页签；登记走弹窗。 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { api } from "../lib/api";
import { formatTime } from "../lib/format";
import type { FirmwareItem } from "../lib/types";
import { data, loadFirmware } from "../stores/data";
import { unifiedProductOptions } from "../lib/products";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import { modalStack, openLocalFilePicker } from "../stores/modals";
import AppModal from "../components/AppModal.vue";
import Pager from "../components/Pager.vue";
import FlashChannelsCard from "../components/FlashChannelsCard.vue";

const route = useRoute();

const tab = ref<"repo" | "channels">("repo");
const guideOpen = ref(false);

// ---------- 固件仓：一行并排两列卡片 ----------

const search = ref("");
/** 产品筛选："" = 全部，"(通用)" = 未指定产品型号的固件，其余为具体产品型号（按当前版本的登记信息匹配）。 */
const productFilter = ref("");
const componentFilter = ref("");
const page = ref(0);
const pageSize = 20;

const modelOptions = computed<string[]>(() => unifiedProductOptions({ firmware: data.firmware }));

interface FirmwareRow { name: string; current: FirmwareItem; versions: FirmwareItem[] }

/** 按名称分组：同名条目 = 版本历史；当前版本（active）排最前，其余按登记时间倒序。 */
const firmwareRows = computed<FirmwareRow[]>(() => {
  const groups = new Map<string, FirmwareItem[]>();
  for (const item of data.firmware) {
    const bucket = groups.get(item.name);
    if (bucket) bucket.push(item);
    else groups.set(item.name, [item]);
  }
  return [...groups.entries()]
    .map(([name, items]) => {
      const versions = [...items].sort((a, b) => {
        if (!!a.active !== !!b.active) return a.active ? -1 : 1;
        return String(b.registered_at || "").localeCompare(String(a.registered_at || ""));
      });
      return { name, current: versions[0], versions };
    })
    .sort((a, b) => a.name.localeCompare(b.name));
});

/** 搜索命中名称或任意版本的版本号/说明/SHA/产品/部件（与 Hub 固件仓库的搜索口径一致）；
 *  产品与部件筛选作用在当前版本上（与行里展示的一致）。 */
const filteredRows = computed<FirmwareRow[]>(() => {
  const keyword = search.value.trim().toLowerCase();
  return firmwareRows.value.filter((row) => {
    if (keyword) {
      const hit = row.name.toLowerCase().includes(keyword)
        || row.versions.some((item) =>
          String(item.version || "").toLowerCase().includes(keyword)
          || String(item.description || "").toLowerCase().includes(keyword)
          || String(item.sha256 || "").toLowerCase().includes(keyword)
          || String(item.product_model || "").toLowerCase().includes(keyword)
          || String(item.component || "").toLowerCase().includes(keyword));
      if (!hit) return false;
    }
    const model = (row.current.product_model || "").trim();
    if (productFilter.value && (productFilter.value === "(通用)" ? Boolean(model) : model !== productFilter.value)) return false;
    const component = (row.current.component || "").trim();
    if (componentFilter.value && (componentFilter.value === "(通用)" ? Boolean(component) : component !== componentFilter.value)) return false;
    return true;
  });
});

const pagedRows = computed(() => filteredRows.value.slice(page.value * pageSize, (page.value + 1) * pageSize));

watch([search, productFilter, componentFilter], () => { page.value = 0; });

function countByModel(model: string): number {
  return firmwareRows.value.filter((row) => ((row.current.product_model || "").trim() || "(通用)") === model).length;
}

/** 固件角色（LPC 约定）：引导程序从 0x0 起且不超过 16KB，应用从 0x4000 起；.bin 无地址信息。 */
function firmwareRole(item: FirmwareItem): "" | "引导程序" | "应用程序" | "整片镜像" {
  const start = item.start_address;
  const end = item.end_address;
  if (start == null || end == null) return "";
  if (start >= 0x100000) return "";  // 高位地址（如 STM32 0x08000000）不是 LPC 布局，不做角色标注
  if (start === 0) return end <= 0x4000 ? "引导程序" : "整片镜像";
  if (start >= 0x4000) return "应用程序";
  return "";
}

function firmwareRange(item: FirmwareItem): string {
  if (item.start_address == null || item.end_address == null) return "—";
  return `0x${item.start_address.toString(16).toUpperCase()}–0x${item.end_address.toString(16).toUpperCase()}`;
}

function formatSize(size: number): string {
  return `${(Number(size || 0) / 1024).toFixed(1)} KB`;
}

async function copySha(sha: string) {
  try {
    await navigator.clipboard.writeText(sha);
  } catch {
    // 剪贴板接口不可用（局域网 http 非安全上下文）：退回临时 textarea + execCommand
    const field = document.createElement("textarea");
    field.value = sha;
    field.style.position = "fixed";
    field.style.opacity = "0";
    document.body.appendChild(field);
    field.select();
    document.execCommand("copy");
    field.remove();
  }
  toast("SHA-256 已复制", "success");
}

// ---------- 版本历史抽屉 ----------

const drawerName = ref<string | null>(null);
const compareOn = ref(false);

const drawerVersions = computed<FirmwareItem[]>(() =>
  drawerName.value ? firmwareRows.value.find((row) => row.name === drawerName.value)?.versions || [] : []);

/** 对比取登记时间最近的两版（与是否当前无关）。 */
const comparePair = computed<FirmwareItem[]>(() =>
  [...drawerVersions.value]
    .sort((a, b) => String(b.registered_at || "").localeCompare(String(a.registered_at || "")))
    .slice(0, 2));

function openDrawer(name: string) {
  compareOn.value = false;
  drawerName.value = name;
}

function closeDrawer() {
  drawerName.value = null;
}

// 抽屉登记进全局弹窗栈：上面再开确认框/登记弹窗时 Escape 先关它们
const drawerId = Symbol("firmware-drawer");
function onDrawerKeydown(event: KeyboardEvent) {
  if (event.key !== "Escape" || modalStack[modalStack.length - 1] !== drawerId) return;
  event.preventDefault();
  closeDrawer();
}
watch(drawerName, (name, previous) => {
  if (name && !previous) {
    modalStack.push(drawerId);
    window.addEventListener("keydown", onDrawerKeydown);
  } else if (!name && previous) {
    const index = modalStack.indexOf(drawerId);
    if (index >= 0) modalStack.splice(index, 1);
    window.removeEventListener("keydown", onDrawerKeydown);
  }
});
onUnmounted(() => {
  const index = modalStack.indexOf(drawerId);
  if (index >= 0) modalStack.splice(index, 1);
  window.removeEventListener("keydown", onDrawerKeydown);
});

// ---------- 版本操作 ----------

const verifying = ref("");
const activating = ref("");

/** 校验固件版本的 SHA-256 与登记一致（按条目 ID 定位，历史版本也能校验）。 */
async function verify(item: FirmwareItem) {
  verifying.value = item.id;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    verifying.value = "";
  }
}

/** 把一个历史版本设回当前版本（回滚）：流程与烧录台里没钉版本的引用从此烧这一版。 */
async function activate(item: FirmwareItem) {
  activating.value = item.id;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/activate`, { method: "POST", changeTarget: item.name + " · " + item.version });
    toast(result.message, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    activating.value = "";
  }
}

/** 删除一个固件版本（清单条目 + 仓里文件）；被启用流程钉住或排队任务占用时后端会拒绝并说明原因。 */
async function removeFirmware(item: FirmwareItem) {
  const ok = await confirmDialog({
    title: "删除固件版本？",
    message: `固件 ${item.name} 的版本 v${item.version} 将从固件仓删除（清单条目与文件），已产生的烧录记录与报告不受影响。${item.active ? "它是当前版本：删除后当前版本会自动切到剩余最新的一版。" : "历史版本删除不影响当前版本。"}`,
    confirmLabel: "删除版本",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}`, { method: "DELETE" });
    toast(result.message, "success");
    await loadFirmware();
    if (drawerName.value && !data.firmware.some((entry) => entry.name === drawerName.value)) closeDrawer();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 登记固件（弹窗） ----------

const registerOpen = ref(false);
const registerMode = ref<"upload" | "path">("upload");
const registerForm = reactive({ source: "", version: "", model: "", component: "", description: "", setActive: true });
const firmwareFile = ref<File | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);
const dragOver = ref(false);
const registering = ref(false);
const uploadProgress = ref<number | null>(null);

function onFileChange(event: Event) {
  firmwareFile.value = (event.target as HTMLInputElement).files?.[0] || null;
}

function onDrop(event: DragEvent) {
  dragOver.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (file) firmwareFile.value = file;
}

function clearFile() {
  firmwareFile.value = null;
  if (fileInput.value) fileInput.value.value = "";
}

function browseSource() {
  openLocalFilePicker({ mode: "open", current: registerForm.source, onPick: (path) => { registerForm.source = path; } });
}

/** 文件上传走 XHR 以显示真实进度；错误消息提取与 api() 一致。 */
async function uploadFirmware(file: File, query: URLSearchParams): Promise<FirmwareItem> {
  const note = await askChangeNote("上传固件", file.name + " · " + query.get("version"));
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/firmware/upload?${query}`);
    xhr.setRequestHeader("X-Change-Note", note);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) uploadProgress.value = Math.round((event.loaded / event.total) * 100);
    };
    xhr.onload = () => {
      let payload: any = null;
      try { payload = JSON.parse(xhr.responseText); } catch { payload = xhr.responseText; }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload as FirmwareItem);
        return;
      }
      let message = payload?.detail || payload?.message || `请求失败（HTTP ${xhr.status}）`;
      if (typeof message === "object") message = message.message || JSON.stringify(message);
      reject(new Error(message));
    };
    xhr.onerror = () => reject(new Error("无法连接后端服务：服务可能已重启或停止，请刷新页面重试"));
    xhr.send(file);
  });
}

/** 登记固件：上传模式传选择的文件，路径模式按工作站本地路径入仓。
 *  同名固件登记为版本历史里的一条；同名同版本号、不同内容会被后端拒绝（版本号唯一）。 */
async function register() {
  if (registering.value) return;
  registering.value = true;
  uploadProgress.value = null;
  try {
    const meta = {
      version: registerForm.version.trim(),
      product_model: registerForm.model.trim(),
      component: registerForm.component,
      description: registerForm.description.trim(),
    };
    let entry: FirmwareItem;
    if (registerMode.value === "upload") {
      if (!firmwareFile.value) throw new Error("请选择要上传的固件文件（拖入或点击选择）");
      const query = new URLSearchParams({ name: firmwareFile.value.name, ...meta, set_active: registerForm.setActive ? "true" : "false" });
      entry = await uploadFirmware(firmwareFile.value, query);
    } else {
      const source = registerForm.source.trim();
      if (!source) throw new Error("请填写工作站本地的固件文件路径，或点「浏览」选择");
      entry = await api<FirmwareItem>("/api/firmware", { method: "POST", body: { source, ...meta, set_active: registerForm.setActive } });
    }
    Object.assign(registerForm, { source: "", version: "", model: "", component: "", description: "", setActive: true });
    clearFile();
    registerOpen.value = false;
    search.value = "";
    productFilter.value = "";
    componentFilter.value = "";
    page.value = 0;
    const activeNote = entry.active ? "已设为当前版本" : "已入库（当前版本不变）";
    const role = firmwareRole(entry);
    toast(`固件 ${entry.name}（v${entry.version}，${activeNote}）登记成功${role ? `，识别为${role}（${firmwareRange(entry)}）` : ""}`, "success");
    await loadFirmware();
    openDrawer(entry.name);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    registering.value = false;
    uploadProgress.value = null;
  }
}

function closeRegister() {
  if (!registering.value) registerOpen.value = false;
}

// ---------- 部件管理（弹窗） ----------

const componentsOpen = ref(false);
const newComponent = ref("");
const componentBusy = ref(false);
/** 行内改名：renamingComponent = 原部件名（null = 没有行在改名），renameDraft = 输入框当前值 */
const renamingComponent = ref<string | null>(null);
const renameDraft = ref("");

/** 某部件在固件仓里被多少个版本引用（0 = 可删除）。 */
function componentUsage(name: string): number {
  return data.componentUsage[name] || 0;
}

async function refreshComponents() {
  await loadFirmware(true);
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
  } catch (error) {
    toast((error as Error).message, "error");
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

/** 部件改名：固件仓里引用该部件的版本条目由后端一并更新。 */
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
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    componentBusy.value = false;
  }
}

/** 删除部件：仍有固件引用时后端会拒绝（409），确认框先讲清楚。 */
async function removeComponent(name: string) {
  if (componentBusy.value) return;
  const usage = componentUsage(name);
  const ok = await confirmDialog({
    title: "删除固件部件？",
    message: usage
      ? `部件「${name}」正被 ${usage} 个固件版本引用，删除会被拒绝；请先在固件仓里修改这些固件的部件（或删除固件）。`
      : `部件「${name}」将从名单移除；之后登记固件不再可选，已删部件无法恢复。`,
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
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    componentBusy.value = false;
  }
}

onMounted(async () => {
  await loadFirmware();
  // 从烧录台「烧录通道配置」跳过来时直接落在通道页签（?focus=channels）
  if (route.query.focus === "channels") {
    tab.value = "channels";
    await nextTick();
    document.getElementById("flash-channels")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>固件管理</h2>
        <p>登记固件版本、维护「当前版本」指针，并配置流程引用的烧录通道；烧录操作在「烧录台」进行。</p>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-ghost" type="button" :aria-expanded="guideOpen" @click="guideOpen = !guideOpen">{{ guideOpen ? "收起指引" : "使用指引" }}</button>
        <button v-if="tab === 'repo'" class="btn btn-primary" type="button" @click="registerOpen = true">登记固件</button>
      </div>
    </div>

    <article v-if="guideOpen" class="card guide-card">
      <div class="card-body">
        <ol class="guide-steps">
          <li><strong>登记固件</strong>：填适用产品型号，自动识别引导程序 / 应用与地址范围；同名固件重复登记会保留为版本历史，登记即设为当前版本，可随时回滚。同名同版本号、不同内容会被拒绝——版本号唯一，改版请换新版本号。</li>
          <li><strong>配置烧录通道</strong>：烧录方式、波特率、器件等，流程里按通道名引用；串口不写进通道，烧录时现选。</li>
          <li><strong>到「烧录台」烧录</strong>：按产品索引固件、选烧录方式和串口直接烧录，默认按扇区擦、互不清除。</li>
        </ol>
        <small class="guide-hint">流程和烧录台里没钉版本的引用烧「当前版本」，需要锁版本时用 名称@版本（在流程编辑器里填）。LPC1768：引导程序从 0x0 起（≤16KB），应用从 0x4000 起，登记 HEX 时自动识别；烧录台选引导程序就只烧引导程序、选应用就只烧应用，默认按扇区擦除、互不清除。</small>
      </div>
    </article>

    <div class="section-tabs" role="tablist">
      <button role="tab" type="button" :aria-selected="tab === 'repo'" :class="{ active: tab === 'repo' }" @click="tab = 'repo'">
        固件仓<span class="count-badge">{{ firmwareRows.length }}</span>
      </button>
      <button role="tab" type="button" :aria-selected="tab === 'channels'" :class="{ active: tab === 'channels' }" @click="tab = 'channels'">烧录通道</button>
    </div>

    <!-- 固件仓：一个固件一行，版本历史在右侧抽屉 -->
    <article v-if="tab === 'repo'" class="card">
      <div class="card-header">
        <div><span class="eyebrow">FIRMWARE REPOSITORY</span><h2>固件仓</h2></div>
        <div class="repo-filters">
          <input v-model="search" class="input repo-search" type="search" placeholder="搜索名称 / 版本 / 说明 / SHA" aria-label="搜索固件">
          <select v-model="productFilter" aria-label="按产品筛选固件">
            <option value="">全部产品</option>
            <option v-for="model in modelOptions" :key="model" :value="model">{{ model }}（{{ countByModel(model) }}）</option>
            <option value="(通用)">通用（未指定产品）（{{ countByModel("(通用)") }}）</option>
          </select>
          <select v-model="componentFilter" aria-label="按部件筛选固件">
            <option value="">全部部件</option>
            <option v-for="component in data.firmwareComponents" :key="component" :value="component">{{ component }}</option>
            <option value="(通用)">通用（未指定部件）</option>
          </select>
          <button class="btn btn-small btn-secondary" type="button" @click="componentsOpen = true">部件管理</button>
        </div>
      </div>
      <!-- 固件仓：一行并排两列卡片，版本历史在右侧抽屉 -->
      <div class="fw-grid">
        <article v-for="row in pagedRows" :key="row.name" class="fw-card" title="点击查看版本历史" @click="openDrawer(row.name)">
          <div class="fw-card-h">
            <b class="mono">{{ row.name }}</b>
            <span class="badge-current ver">v{{ row.current.version }} · 当前</span>
            <span class="sp" />
            <span class="fw-count">{{ row.versions.length }} 版本</span>
          </div>
          <div class="fw-meta">
            <span><em>产品</em>{{ row.current.product_model || "通用" }}</span>
            <span><em>部件</em>{{ row.current.component || "通用" }}</span>
            <span><em>角色</em>{{ firmwareRole(row.current) || "—" }}</span>
            <span class="mono"><em>地址</em>{{ firmwareRange(row.current) }}</span>
          </div>
          <div class="fw-cur">
            <div class="fw-cur-row">
              <span class="fw-sub">大小</span>
              <span class="mono">{{ formatSize(row.current.size) }}</span>
              <span class="fw-sub">SHA</span>
              <button class="sha-btn mono" type="button" :title="`点击复制完整 SHA-256：${row.current.sha256}`" @click.stop="copySha(row.current.sha256)">{{ String(row.current.sha256 || "").slice(0, 12) }}…</button>
            </div>
            <div class="fw-cur-sub">{{ formatTime(row.current.registered_at) }}{{ row.current.description ? ` · ${row.current.description}` : "" }}</div>
          </div>
          <div class="fw-card-f">
            <button class="fw-link" type="button" @click.stop="openDrawer(row.name)">版本历史 →</button>
            <button class="btn btn-small btn-secondary" :disabled="verifying === row.current.id" @click.stop="verify(row.current)">校验</button>
            <span class="sp" />
            <span class="fw-sub">当前 v{{ row.current.version }}</span>
          </div>
        </article>
        <p v-if="!filteredRows.length" class="empty-row fw-empty">{{ data.firmware.length ? "当前筛选下没有固件" : "固件仓为空，点右上角「登记固件」入仓第一份固件" }}</p>
      </div>
      <div v-if="filteredRows.length" class="card-body">
        <Pager :page="page" :page-size="pageSize" :total="filteredRows.length" @change="page = $event" />
      </div>
    </article>

    <!-- 烧录通道：串口/探针参数，流程里的“固件烧录”动作按通道名引用 -->
    <FlashChannelsCard v-if="tab === 'channels'" />

    <!-- 版本历史抽屉 -->
    <Teleport to="body">
      <div v-if="drawerName" class="drawer-backdrop" @click.self="closeDrawer">
        <aside class="drawer" role="dialog" aria-modal="true" :aria-label="`${drawerName} 版本历史`">
          <div class="drawer-header">
            <div>
              <span class="eyebrow">VERSION HISTORY</span>
              <h3>{{ drawerName }}</h3>
              <span class="sn-secondary">{{ drawerVersions[0]?.product_model || "通用" }} · {{ drawerVersions[0]?.component || "部件未指定" }} · {{ drawerVersions.length }} 个版本</span>
            </div>
            <button class="modal-close" type="button" aria-label="关闭" @click="closeDrawer">×</button>
          </div>
          <div class="drawer-body">
            <small class="drawer-note">流程与烧录台里没钉版本的引用烧「当前版本」；「设为当前」即刻生效，需要锁版本请在流程里用 名称@版本。</small>
            <button v-if="drawerVersions.length >= 2" class="btn btn-small btn-ghost" type="button" @click="compareOn = !compareOn">{{ compareOn ? "收起对比" : "对比最近两版" }}</button>
            <table v-if="compareOn && comparePair.length === 2" class="data-table compare-table">
              <thead><tr><th></th><th>v{{ comparePair[0].version }}</th><th>v{{ comparePair[1].version }}</th></tr></thead>
              <tbody>
                <tr><td>大小</td><td>{{ formatSize(comparePair[0].size) }}</td><td>{{ formatSize(comparePair[1].size) }}</td></tr>
                <tr><td>SHA-256</td><td class="mono">{{ String(comparePair[0].sha256 || "").slice(0, 12) }}…</td><td class="mono">{{ String(comparePair[1].sha256 || "").slice(0, 12) }}…</td></tr>
                <tr><td>登记时间</td><td>{{ formatTime(comparePair[0].registered_at) }}</td><td>{{ formatTime(comparePair[1].registered_at) }}</td></tr>
                <tr><td>说明</td><td>{{ comparePair[0].description || "—" }}</td><td>{{ comparePair[1].description || "—" }}</td></tr>
              </tbody>
            </table>
            <div v-for="item in drawerVersions" :key="item.id" class="version-card" :class="{ current: item.active }">
              <div class="version-head">
                <span class="sn-primary">v{{ item.version }}<span v-if="item.active" class="badge-current">当前</span></span>
                <span class="sn-secondary">{{ formatTime(item.registered_at) }}</span>
              </div>
              <div v-if="item.description" class="version-desc">{{ item.description }}</div>
              <div class="version-meta">
                <span>{{ formatSize(item.size) }}</span>
                <span v-if="firmwareRole(item)">{{ firmwareRole(item) }}</span>
                <span class="mono">{{ firmwareRange(item) }}</span>
                <button class="sha-btn mono" type="button" :title="`点击复制完整 SHA-256：${item.sha256}`" @click="copySha(item.sha256)">{{ String(item.sha256 || "").slice(0, 12) }}…</button>
              </div>
              <div class="version-actions">
                <button v-if="!item.active" class="btn btn-small btn-secondary" :disabled="activating === item.id" @click="activate(item)">设为当前</button>
                <button class="btn btn-small btn-secondary" :disabled="verifying === item.id" @click="verify(item)">校验</button>
                <button class="btn btn-small btn-ghost danger-text" @click="removeFirmware(item)">删除</button>
              </div>
            </div>
          </div>
        </aside>
      </div>
    </Teleport>

    <!-- 登记固件弹窗 -->
    <AppModal :open="registerOpen" title="登记固件" eyebrow="REGISTER" width="560px" :close-on-backdrop="!registering" @close="closeRegister">
      <form id="firmware-register-form" class="register-form" @submit.prevent="register">
        <div class="register-seg" role="tablist" aria-label="固件来源">
          <button role="tab" type="button" :aria-selected="registerMode === 'upload'" :class="{ active: registerMode === 'upload' }" @click="registerMode = 'upload'">本机文件上传</button>
          <button role="tab" type="button" :aria-selected="registerMode === 'path'" :class="{ active: registerMode === 'path' }" @click="registerMode = 'path'">工作站本地路径</button>
        </div>

        <div v-if="registerMode === 'upload'" class="field">
          <input ref="fileInput" type="file" hidden @change="onFileChange">
          <div
            class="dropzone"
            :class="{ over: dragOver, filled: !!firmwareFile }"
            role="button"
            tabindex="0"
            @click="fileInput?.click()"
            @keydown.enter.prevent="fileInput?.click()"
            @dragover.prevent="dragOver = true"
            @dragleave="dragOver = false"
            @drop.prevent="onDrop"
          >
            <template v-if="firmwareFile">
              <span class="sn-primary">{{ firmwareFile.name }}</span>
              <span class="sn-secondary">{{ formatSize(firmwareFile.size) }} · 点击可重新选择</span>
            </template>
            <template v-else>
              <span class="sn-primary">拖入固件文件，或点击选择</span>
              <span class="sn-secondary">.hex / .bin，登记时上传入仓</span>
            </template>
          </div>
        </div>
        <div v-else class="field">
          <label for="firmware-source">固件文件路径（工作站本地）</label>
          <div class="source-row">
            <input id="firmware-source" v-model="registerForm.source" placeholder="D:\firmware\app_v1.2.0.bin">
            <button class="btn btn-secondary" type="button" @click="browseSource">浏览…</button>
          </div>
        </div>

        <div class="field"><label for="firmware-version">固件版本</label><input id="firmware-version" v-model="registerForm.version" placeholder="1.2.0" required></div>
        <div class="field">
          <label for="firmware-model">适用产品</label>
          <select id="firmware-model" v-model="registerForm.model">
            <option value="">通用（未指定产品）</option>
            <option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option>
          </select>
          <small>下拉来自「产品与工站主数据」里已建立的产品（新产品先到 MES 集成页添加）</small>
        </div>
        <div class="field">
          <label for="firmware-component">固件部件</label>
          <select id="firmware-component" v-model="registerForm.component">
            <option value="">通用</option>
            <option v-for="component in data.firmwareComponents" :key="component" :value="component">{{ component }}</option>
          </select>
          <small>部件名单在固件仓筛选旁的「部件管理」里维护</small>
        </div>
        <div class="field"><label for="firmware-description">说明（可选）</label><input id="firmware-description" v-model="registerForm.description" placeholder="量产固件"></div>
        <div class="field">
          <label class="check-label"><input v-model="registerForm.setActive" type="checkbox"> 登记后设为当前版本</label>
          <small>勾选 = 流程与烧录台里没钉版本的引用从此烧这一版；旧版本保留在版本历史里，随时可回滚</small>
        </div>
        <small class="register-hint">同名固件重复登记 = 版本历史新增一条；同名同版本号、不同内容会被拒绝（版本号唯一），改版请换新版本号。</small>
        <div v-if="uploadProgress !== null" class="upload-progress" role="progressbar" :aria-valuenow="uploadProgress" aria-valuemin="0" aria-valuemax="100">
          <div class="upload-progress-bar" :style="{ width: `${uploadProgress}%` }"></div>
          <span class="upload-progress-text">{{ uploadProgress }}%</span>
        </div>
      </form>
      <template #footer>
        <button class="btn btn-secondary" type="button" :disabled="registering" @click="closeRegister">取消</button>
        <button class="btn btn-primary" type="submit" form="firmware-register-form" :disabled="registering">{{ registering ? "登记中…" : "登记入仓" }}</button>
      </template>
    </AppModal>

    <!-- 部件管理弹窗：固件部件名单的增删改；引用数来自固件仓，被引用的部件删不掉 -->
    <AppModal :open="componentsOpen" title="固件部件" eyebrow="COMPONENTS" width="480px" @close="componentsOpen = false">
      <div class="component-mgr">
        <p class="component-mgr-note">部件用于按整机部位归类固件（产品下的二级索引）；被固件引用的部件不能删除，改名时引用它的固件会一并更新。</p>
        <form class="component-add-row" @submit.prevent="addComponent">
          <input v-model="newComponent" class="input" placeholder="新部件名，如：视觉模块" aria-label="新部件名" maxlength="64">
          <button class="btn btn-primary" type="submit" :disabled="!newComponent.trim() || componentBusy">添加</button>
        </form>
        <ul class="component-list">
          <li v-for="component in data.firmwareComponents" :key="component" class="component-row">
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
          <li v-if="!data.firmwareComponents.length" class="component-empty">部件名单为空：登记固件时只能选「通用」，先在上面添加部件</li>
        </ul>
      </div>
      <template #footer>
        <button class="btn btn-secondary" type="button" @click="componentsOpen = false">完成</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.toolbar-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; min-width: 0; max-width: 100%; }
/* 使用指引：默认收起，长文案不再常驻页面 */
.guide-card { margin-bottom: 14px; }
.guide-steps { margin: 0; padding-left: 18px; display: grid; gap: 8px; color: var(--text-2); font-size: 12.5px; line-height: 1.7; }
.guide-steps strong { color: var(--text); }
.guide-hint { display: block; margin-top: 10px; color: var(--text-3); font-size: 11px; line-height: 1.6; }
/* 固件仓筛选 */
.repo-filters { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; min-width: 0; max-width: 100%; }
.repo-search { width: 220px; max-width: 100%; flex: 1 1 180px; height: 30px; }
.repo-filters select { max-width: 100%; height: 30px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--input-bg); color: var(--text); font-size: 12.5px; }
/* 部件管理与旁边的搜索框/下拉同高同款描边同款底色（input-bg），整排筛选控件视觉一致 */
.repo-filters .btn { height: 30px; background: var(--input-bg); }
/* 固件仓：一行并排两列卡片，整卡可点开版本历史 */
.fw-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; padding: 14px 18px 6px; }
.fw-card { display: flex; flex-direction: column; padding: 12px 14px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2); cursor: pointer; transition: border-color .18s, transform .18s; }
.fw-card:hover { border-color: var(--primary-border); transform: translateY(-1px); }
.fw-card-h { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.fw-card-h b { font-size: 13px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fw-card-h .sp, .fw-card-f .sp { flex: 1; }
.fw-count { flex: none; font-size: 10.5px; color: var(--text-3); background: var(--surface-3); border-radius: 8px; padding: 1px 8px; }
.fw-meta { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 12px; margin-bottom: 10px; }
.fw-meta span { font-size: 12px; color: var(--text-2); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fw-meta em { margin-right: 6px; color: var(--text-3); font-size: 10.5px; font-style: normal; }
.fw-cur { background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 11px; display: grid; gap: 4px; }
.fw-cur-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.fw-cur-row .mono { font-size: 11.5px; color: var(--text); }
.fw-sub { color: var(--text-3); font-size: 10.5px; }
.fw-cur-sub { color: var(--text-3); font-size: 10.5px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fw-card-f { margin-top: 10px; padding-top: 9px; border-top: 1px solid var(--border); display: flex; align-items: center; gap: 10px; }
.fw-link { padding: 0; border: none; background: transparent; color: var(--link); font-size: 11.5px; font-weight: 600; cursor: pointer; }
.fw-link:hover { color: var(--primary-strong); }
.fw-empty { grid-column: 1 / -1; }
@media (max-width: 900px) { .fw-grid { grid-template-columns: 1fr; } }
/* SHA 点击复制 */
.sha-btn { padding: 0; color: var(--text-3); font-size: 11.5px; cursor: copy; }
.sha-btn:hover { color: var(--text); }
.badge-current { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 999px; background: var(--primary-soft); color: var(--primary-strong); font-size: 10.5px; line-height: 18px; vertical-align: 1px; }
.badge-current.ver { flex: none; margin-left: 0; font-weight: 600; white-space: nowrap; }
/* 版本历史抽屉：右侧滑出，层级低于 AppModal（确认框/登记弹窗叠在上面） */
.drawer-backdrop { position: fixed; inset: 0; z-index: 90; background: rgba(0, 0, 0, .5); display: flex; justify-content: flex-end; }
.drawer { width: min(440px, 92vw); height: 100%; background: var(--surface); border-left: 1px solid var(--border-strong); display: flex; flex-direction: column; box-shadow: -12px 0 32px rgba(0, 0, 0, .35); }
.drawer-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; padding: 16px 18px 12px; border-bottom: 1px solid var(--border); }
.drawer-header h3 { margin: 2px 0 4px; font-size: 16px; word-break: break-all; }
.drawer-body { flex: 1; overflow-y: auto; padding: 14px 18px 20px; display: grid; gap: 10px; align-content: start; }
.drawer-note { color: var(--text-3); font-size: 11px; line-height: 1.6; }
.compare-table { font-size: 12px; }
.compare-table td:first-child { color: var(--text-3); white-space: nowrap; }
.version-card { border: 1px solid var(--border); border-radius: 12px; padding: 12px; background: var(--surface-2); display: grid; gap: 8px; }
.version-card.current { border-color: var(--primary-border); background: var(--primary-soft); }
.version-head { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 4px 8px; }
.version-desc { color: var(--text-2); font-size: 12px; }
.version-meta { display: flex; flex-wrap: wrap; gap: 6px 12px; color: var(--text-3); font-size: 11.5px; }
.version-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.danger-text { color: var(--fail); }
/* 登记弹窗 */
.register-form { display: grid; gap: 12px; }
.register-seg { display: inline-flex; flex-wrap: wrap; align-self: start; max-width: 100%; gap: 3px; padding: 3px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.register-seg button { padding: 6px 16px; border-radius: 7px; color: var(--text-2); font-size: 12.5px; font-weight: 600; transition: background .12s, color .12s; }
.register-seg button.active { background: var(--surface); color: var(--primary-strong); box-shadow: 0 1px 4px rgba(0, 0, 0, .18); }
.dropzone { display: grid; gap: 4px; justify-items: center; padding: 22px 14px; border: 1.5px dashed var(--border-strong); border-radius: 12px; background: var(--input-bg); cursor: pointer; text-align: center; transition: border-color .12s, background .12s; }
.dropzone:hover, .dropzone.over { border-color: var(--primary-border); background: var(--primary-soft); }
.dropzone.filled { border-style: solid; }
.source-row { display: flex; flex-wrap: wrap; gap: 8px; }
.source-row input { flex: 1 1 180px; min-width: 0; }
.check-label { display: flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text); }
.check-label input { width: 14px; height: 14px; }
.register-hint { color: var(--text-3); font-size: 11px; line-height: 1.6; }
.upload-progress { position: relative; height: 18px; border-radius: 999px; background: var(--surface-3); overflow: hidden; }
.upload-progress-bar { height: 100%; background: var(--primary); transition: width .15s; }
.upload-progress-text { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 10.5px; color: var(--text); }
/* 部件管理弹窗 */
.component-mgr { display: grid; gap: 12px; }
.component-mgr-note { margin: 0; color: var(--text-3); font-size: 11px; line-height: 1.6; }
.component-add-row { display: flex; gap: 8px; }
.component-add-row input { flex: 1; min-width: 0; }
.component-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.component-row { display: flex; align-items: center; gap: 10px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.component-rename-input { flex: 1; min-width: 0; }
.component-name { font-size: 13px; color: var(--text); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.component-usage { flex: none; margin-left: auto; font-size: 10.5px; color: var(--text-2); background: var(--surface-3); border-radius: 8px; padding: 1px 8px; white-space: nowrap; }
.component-usage.free { color: var(--text-3); }
.component-actions { flex: none; display: flex; gap: 12px; }
.component-empty { padding: 12px; color: var(--text-3); font-size: 12px; text-align: center; border: 1px dashed var(--border-strong); border-radius: 9px; }
</style>