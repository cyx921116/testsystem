<script setup lang="ts">
/** 命名烧录通道管理（流程里的“固件烧录”动作按通道名执行）。
 *
 * 放在固件烧录页：这是工程配置页，流程作者在这里维护多工位的串口/探针参数；
 * 烧录台每行的「参数」弹窗复用同一份后端字段定义做临时调整。
 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { parseJsonField } from "../lib/format";
import type { FlasherInfo, FlasherProfile, FlasherProfiles, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles } from "../stores/data";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import { BACKEND_FIELDS, backendLabels } from "../lib/flashBackends";
import type { BackendField } from "../lib/flashBackends";
import FlashBackendFields from "./FlashBackendFields.vue";

const flashers = ref<FlasherInfo[]>([]);
const serialPorts = ref<SerialPortInfo[]>([]);
const profiles = computed<FlasherProfile[]>(() => data.flashProfiles?.profiles ?? []);
const defaultProfile = computed(() => data.flashProfiles?.default ?? "");
const editing = ref(false);
const editName = ref("");
const editBackend = ref("simulator");
const editForm = reactive<Record<string, any>>({});
const editFormInitial = reactive<Record<string, any>>({});
const editJson = ref("{}");
const editJsonDirty = ref(false);
const editOriginalName = ref("");
const savingProfiles = ref(false);
const testingChannel = ref(false);
const showAdvanced = ref(false);
const channelResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });

/** 通道表单不显示串口字段：串口只在烧录台/流程烧录动作里按当次连接选择。 */
const editFields = computed(() => (BACKEND_FIELDS[editBackend.value] ?? []).filter((field) => !field.serialPort));
const hidesSerialPort = computed(() => (BACKEND_FIELDS[editBackend.value] ?? []).some((field) => field.serialPort));
const hasAdvancedFields = computed(() => editFields.value.some((field) => field.advanced));
const driverAvailable = computed(() => {
  const map: Record<string, boolean> = {};
  flashers.value.forEach((item) => (map[item.name] = item.driver_available));
  return map;
});

const LAST_BACKEND_KEY = "pilot.flash.lastBackend";

function rememberedBackend(): string {
  try {
    const saved = window.localStorage.getItem(LAST_BACKEND_KEY);
    if (saved && BACKEND_FIELDS[saved]) return saved;
  } catch {
    /* 忽略 */
  }
  return "simulator";
}

function rememberBackend(backend: string) {
  try {
    window.localStorage.setItem(LAST_BACKEND_KEY, backend);
  } catch {
    /* 忽略 */
  }
}

function profileSummary(profile: FlasherProfile): string {
  const config = profile.config || {};
  const parts: string[] = [];
  // 老通道里可能还存着串口：标成“旧串口”，新通道不再配置串口
  const port = config.serialport || config.port;
  if (port) parts.push(`旧串口 ${port}`);
  if (config.baudrate) parts.push(String(config.baudrate));
  if (config.target) parts.push(String(config.target));
  return parts.join(" · ") || `${Object.keys(config).length} 项参数`;
}

async function loadAll() {
  await loadFlasherProfiles(false);
  try {
    const [flasherList, ports] = await Promise.all([
      api<FlasherInfo[]>("/api/flashers"),
      api<SerialPortInfo[]>("/api/serial-ports").catch(() => [] as SerialPortInfo[]),
    ]);
    flashers.value = flasherList;
    serialPorts.value = ports;
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function refreshSerialPorts() {
  try {
    serialPorts.value = await api<SerialPortInfo[]>("/api/serial-ports");
    toast(`已刷新串口：${serialPorts.value.length} 个`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function loadEditForm(config: Record<string, any>) {
  Object.keys(editForm).forEach((key) => delete editForm[key]);
  Object.keys(editFormInitial).forEach((key) => delete editFormInitial[key]);
  editFields.value.forEach((field) => {
    const value = config[field.key] ?? field.default;
    const initial = field.type === "checkbox" ? Boolean(value) : value ?? "";
    editForm[field.key] = initial;
    editFormInitial[field.key] = initial;
  });
  editJson.value = JSON.stringify(config ?? {}, null, 2);
  editJsonDirty.value = false;
}

function startAdd() {
  editing.value = true;
  showAdvanced.value = false;
  editOriginalName.value = "";
  editName.value = "";
  editBackend.value = rememberedBackend();
  loadEditForm({});
  channelResult.kind = "";
  channelResult.text = "";
}

function startEdit(profile: FlasherProfile) {
  editing.value = true;
  showAdvanced.value = false;
  editOriginalName.value = profile.name;
  editName.value = profile.name;
  editBackend.value = profile.backend;
  loadEditForm(profile.config || {});
  channelResult.kind = "";
  channelResult.text = "";
}

function cancelEdit() {
  editing.value = false;
}

function onBackendChange() {
  loadEditForm({});
}

/** 比较表单值是否变化：复选框按真假、数字/文本统一成字符串（输入框编辑后会变成字符串）。 */
function formValueKey(field: BackendField, value: unknown): string {
  if (field.type === "checkbox") return Boolean(value) ? "1" : "0";
  if (value === "" || value == null) return "";
  return String(value);
}

/**
 * 表单值 + 完整 JSON 合并成要保存的通道参数。
 *
 * 规则：表单里改过的字段优先；没改过的字段保留 JSON 里的当前值（所以直接编辑
 * 「完整 JSON 参数」再保存也能生效，不会被表单的旧值覆盖回去）；JSON 里删掉的
 * 键也不再被表单默认值偷偷补回。JSON 没动过时，缺失的字段照旧补上表单默认值。
 */
function collectChannelConfig(): Record<string, unknown> {
  const config = parseJsonField(editJson.value || "{}", "通道参数");
  if (!config || Array.isArray(config) || typeof config !== "object") throw new Error("通道参数必须是 JSON 对象");
  editFields.value.forEach((field) => {
    const value = editForm[field.key];
    const changed = formValueKey(field, value) !== formValueKey(field, editFormInitial[field.key]);
    const keyPresent = Object.prototype.hasOwnProperty.call(config, field.key);
    if (!changed && (keyPresent || editJsonDirty.value)) return;
    if (field.type === "checkbox") config[field.key] = Boolean(value);
    else if (field.type === "number") {
      if (value === "" || value == null) {
        delete config[field.key];
        return;
      }
      const numeric = Number(value);
      if (!Number.isNaN(numeric)) config[field.key] = numeric;
    } else if (value !== "" && value != null) config[field.key] = value;
    else delete config[field.key];
  });
  return config;
}

async function saveProfiles(next: FlasherProfiles) {
  const saved = await api<FlasherProfiles>("/api/flasher/profiles", { method: "PUT", body: next });
  data.flashProfiles = saved;
}

/** 保存前重新取一次最新列表：接口是“全量覆盖”，用页面打开时的旧列表保存，
 * 会把另一个窗口/另一台机器刚加的通道冲掉（CC2530 这类通道消失的常见原因）。 */
async function freshProfiles(): Promise<FlasherProfiles> {
  const latest = await api<FlasherProfiles>("/api/flasher/profiles");
  data.flashProfiles = latest;
  return latest;
}

async function saveChannel() {
  if (savingProfiles.value) return;
  const name = editName.value.trim();
  if (!name) {
    toast("请填写通道名字（如：工位1-STM32串口）", "error");
    return;
  }
  let config: Record<string, unknown>;
  try {
    config = collectChannelConfig();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  savingProfiles.value = true;
  try {
    const latest = await freshProfiles();
    const list = latest.profiles.map((entry) => ({ ...entry }));
    const existing = list.findIndex((entry) => entry.name === (editOriginalName.value || name));
    if (existing >= 0 && list.some((entry, index) => index !== existing && entry.name === name)) {
      toast(`通道名字重复：${name}`, "error");
      return;
    }
    const entry = { name, backend: editBackend.value, config };
    if (existing >= 0) list[existing] = entry;
    else list.push(entry);
    await saveProfiles({ default: latest.default || name, profiles: list });
    rememberBackend(editBackend.value);
    editing.value = false;
    toast(`通道「${name}」已保存`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    savingProfiles.value = false;
  }
}

async function makeDefault(name: string) {
  try {
    const latest = await freshProfiles();
    await saveProfiles({ default: name, profiles: latest.profiles.map((entry) => ({ ...entry })) });
    toast(`默认通道已切换为「${name}」`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function removeChannel(name: string) {
  let latest: FlasherProfiles;
  try {
    latest = await freshProfiles();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  if (latest.profiles.length <= 1) {
    toast("至少保留一条通道", "error");
    return;
  }
  const ok = await confirmDialog({
    title: "删除烧录通道？",
    message: `通道「${name}」删除后，引用它的测试流程会在运行时失败，请先改流程。`,
    confirmLabel: "删除通道",
    danger: true,
  });
  if (!ok) return;
  const list = latest.profiles.filter((entry) => entry.name !== name);
  try {
    await saveProfiles({ default: latest.default === name ? list[0].name : latest.default, profiles: list });
    toast(`通道「${name}」已删除`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function testChannel() {
  if (testingChannel.value) return;
  let config: Record<string, unknown>;
  try {
    config = collectChannelConfig();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  const serialField = (BACKEND_FIELDS[editBackend.value] ?? []).find((field) => field.serialPort);
  if (serialField && !String(config[serialField.key] ?? "").trim()) {
    channelResult.kind = "error";
    channelResult.text = "串口不在通道里配置（到烧录台对应行选择）。保存后可在烧录台这一行的「参数」里测试连接。";
    return;
  }
  testingChannel.value = true;
  channelResult.kind = "";
  channelResult.text = "正在检查…";
  try {
    const response = await api<{ ok: boolean; message: string }>("/api/flasher/test", {
      method: "POST",
      body: { backend: editBackend.value, config },
    });
    channelResult.kind = response.ok ? "success" : "error";
    channelResult.text = response.message;
  } catch (error) {
    channelResult.kind = "error";
    channelResult.text = (error as Error).message;
  } finally {
    testingChannel.value = false;
  }
}

onMounted(loadAll);
</script>

<template>
  <article id="flash-channels" class="card">
    <div class="card-header">
      <div><span class="eyebrow">FLASHER PROFILES</span><h2>烧录通道（烧录方式预设）</h2></div>
      <button v-if="!editing" class="btn btn-small btn-primary" @click="startAdd">＋ 新增通道</button>
    </div>

    <div v-if="!editing" class="card-body">
      <table class="data-table">
        <thead><tr><th>通道</th><th>后端</th><th>参数</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="profile in profiles" :key="profile.name">
            <td>
              <span class="sn-primary">{{ profile.name }}</span>
              <span v-if="profile.name === defaultProfile" class="default-badge">默认</span>
              <span v-if="driverAvailable[profile.backend] === false" class="driver-warn">驱动缺失</span>
            </td>
            <td>{{ backendLabels[profile.backend] || profile.backend }}</td>
            <td><span class="sn-secondary" :title="JSON.stringify(profile.config)">{{ profileSummary(profile) }}</span></td>
            <td class="row-actions">
              <button v-if="profile.name !== defaultProfile" class="btn btn-small btn-ghost" @click="makeDefault(profile.name)">设为默认</button>
              <button class="btn btn-small btn-secondary" @click="startEdit(profile)">编辑</button>
              <button class="btn btn-small btn-ghost" @click="removeChannel(profile.name)">删除</button>
            </td>
          </tr>
          <tr v-if="!profiles.length"><td colspan="4" class="empty-row">还没有命名通道，点右上角「新增通道」创建</td></tr>
        </tbody>
      </table>
      <small class="channel-hint">测试流程里的“固件烧录”动作按通道名执行，通道只保存烧录方式与器件参数；串口在烧录台每行（或流程动作的“串口”字段）按当次连接选择，不写进通道配置。</small>
    </div>

    <form v-else class="card-body channel-form" @submit.prevent="saveChannel">
      <div class="config-grid">
        <div class="field">
          <label for="profile-name">通道名字</label>
          <input id="profile-name" v-model="editName" maxlength="40" placeholder="如：工位1-STM32串口" required>
        </div>
        <div class="field">
          <label for="profile-backend">后端类型</label>
          <select id="profile-backend" v-model="editBackend" @change="onBackendChange">
            <option v-for="item in flashers" :key="item.name" :value="item.name">
              {{ backendLabels[item.name] || item.name }}{{ item.driver_available ? "" : "（驱动缺失）" }}
            </option>
          </select>
        </div>
      </div>
      <p v-if="hidesSerialPort" class="channel-hint serial-hint">
        串口不在通道里配置：烧录台每一行按当次连接的板子选择；测试流程里的「固件烧录」动作也可以在动作参数里指定本机串口。
      </p>
      <FlashBackendFields
        :fields="editFields"
        :form="editForm"
        :serial-ports="serialPorts"
        :show-advanced="showAdvanced"
        id-prefix="profile"
        @refresh-ports="refreshSerialPorts"
      />
      <button
        v-if="hasAdvancedFields"
        class="btn btn-small btn-ghost advanced-toggle"
        type="button"
        @click="showAdvanced = !showAdvanced"
      >{{ showAdvanced ? "收起高级参数" : "显示高级参数（工具路径 / 超时）" }}</button>
      <details class="advanced-editor">
        <summary>完整 JSON 参数 <span>可填写后端特定的扩展参数</span></summary>
        <textarea v-model="editJson" class="code-input" rows="5" spellcheck="false" @input="editJsonDirty = true" />
      </details>
      <div class="form-actions">
        <span v-if="channelResult.text" :class="channelResult.kind">{{ testingChannel ? "" : channelResult.text }}</span>
        <button class="btn btn-secondary" type="button" :disabled="testingChannel" @click="testChannel">{{ testingChannel ? "检查中…" : "测试连接" }}</button>
        <button class="btn btn-ghost" type="button" @click="cancelEdit">取消</button>
        <button class="btn btn-primary" type="submit" :disabled="savingProfiles">{{ savingProfiles ? "保存中…" : "保存通道" }}</button>
      </div>
    </form>
  </article>
</template>

<style scoped>
/* 从烧录台跳转过来时卡片滚到顶部，避开吸顶工具条 */
#flash-channels { scroll-margin-top: calc(var(--topbar-h) + 12px); }
.channel-form { display: flex; flex-direction: column; gap: 12px; }
.advanced-toggle { align-self: flex-start; }
.default-badge { display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px; background: var(--accent-soft, rgba(59, 130, 246, 0.14)); color: var(--accent, #3b82f6); font-size: 10.5px; }
.driver-warn { display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px; background: var(--warning-soft); color: var(--warning, #b45309); font-size: 10.5px; }
.row-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.channel-hint { display: block; margin-top: 10px; color: var(--text-3); font-size: 11px; line-height: 1.6; }
.serial-hint { margin: 0; padding: 8px 10px; border: 1px dashed var(--border-strong); border-radius: var(--radius); background: var(--surface-2); }
</style>
