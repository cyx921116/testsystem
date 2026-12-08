<script setup lang="ts">
/** 命名烧录通道管理（流程里的“固件烧录”动作按通道名执行）。
 *
 * 从固件烧录页搬到这里：烧录台默认行内直接选“烧录方式 + 串口”即可，命名通道属于
 * 高级用法（多工位/流程复用），折叠在烧录台里维护。
 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { parseJsonField } from "../lib/format";
import type { FlasherInfo, FlasherProfile, FlasherProfiles, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles } from "../stores/data";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import { BACKEND_FIELDS, backendLabels } from "../lib/flashBackends";

const flashers = ref<FlasherInfo[]>([]);
const serialPorts = ref<SerialPortInfo[]>([]);
const profiles = computed<FlasherProfile[]>(() => data.flashProfiles?.profiles ?? []);
const defaultProfile = computed(() => data.flashProfiles?.default ?? "");
const editing = ref(false);
const editName = ref("");
const editBackend = ref("simulator");
const editForm = reactive<Record<string, any>>({});
const editJson = ref("{}");
const editOriginalName = ref("");
const savingProfiles = ref(false);
const testingChannel = ref(false);
const showAdvanced = ref(false);
const channelResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });

const hasAdvancedFields = computed(() =>
  (BACKEND_FIELDS[editBackend.value] ?? []).some((field) => field.advanced),
);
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
  const port = config.serialport || config.port;
  if (port) parts.push(String(port));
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
  (BACKEND_FIELDS[editBackend.value] ?? []).forEach((field) => {
    const value = config[field.key] ?? field.default;
    editForm[field.key] = field.type === "checkbox" ? Boolean(value) : value ?? "";
  });
  editJson.value = JSON.stringify(config ?? {}, null, 2);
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

function collectChannelConfig(): Record<string, unknown> {
  const config = parseJsonField(editJson.value || "{}", "通道参数");
  if (!config || Array.isArray(config) || typeof config !== "object") throw new Error("通道参数必须是 JSON 对象");
  (BACKEND_FIELDS[editBackend.value] ?? []).forEach((field) => {
    const value = editForm[field.key];
    if (field.type === "checkbox") config[field.key] = Boolean(value);
    else if (field.type === "number") {
      if (value === "" || value == null) return;
      config[field.key] = Number(value);
    } else if (value !== "" && value != null) config[field.key] = value;
    else delete config[field.key];
  });
  return config;
}

async function saveProfiles(next: FlasherProfiles) {
  const saved = await api<FlasherProfiles>("/api/flasher/profiles", { method: "PUT", body: next });
  data.flashProfiles = saved;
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
  const list = profiles.value.map((entry) => ({ ...entry }));
  const existing = list.findIndex((entry) => entry.name === (editOriginalName.value || name));
  if (existing >= 0 && list.some((entry, index) => index !== existing && entry.name === name)) {
    toast(`通道名字重复：${name}`, "error");
    return;
  }
  const entry = { name, backend: editBackend.value, config };
  if (existing >= 0) list[existing] = entry;
  else list.push(entry);
  savingProfiles.value = true;
  try {
    await saveProfiles({ default: defaultProfile.value || name, profiles: list });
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
    await saveProfiles({ default: name, profiles: profiles.value.map((entry) => ({ ...entry })) });
    toast(`默认通道已切换为「${name}」`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function removeChannel(name: string) {
  if (profiles.value.length <= 1) {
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
  const list = profiles.value.filter((entry) => entry.name !== name);
  try {
    await saveProfiles({ default: defaultProfile.value === name ? list[0].name : defaultProfile.value, profiles: list });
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
  <article class="card">
    <div class="card-header">
      <div><span class="eyebrow">FLASHER PROFILES</span><h2>命名通道（流程烧录用）</h2></div>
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
      <small class="channel-hint">测试流程里的“固件烧录”动作按通道名执行；烧录台行内直接选的“烧录方式 + 串口”会自动生成通道，不用在这里手工配。</small>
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
      <div class="backend-fields" :class="{ 'show-advanced': showAdvanced }">
        <template v-for="field in BACKEND_FIELDS[editBackend] || []" :key="field.key">
          <div v-if="field.type === 'checkbox'" class="checkbox-field" :class="{ advanced: field.advanced }">
            <input :id="`profile-${field.key}`" v-model="editForm[field.key]" type="checkbox">
            <label :for="`profile-${field.key}`">{{ field.label }}</label>
            <small v-if="field.help">{{ field.help }}</small>
          </div>
          <div v-else class="field" :class="{ advanced: field.advanced }">
            <label :for="`profile-${field.key}`">{{ field.label }}{{ field.required ? " *" : "" }}</label>
            <select v-if="field.serialPort" :id="`profile-${field.key}`" v-model="editForm[field.key]">
              <option value="" disabled>选择本机串口</option>
              <option v-if="editForm[field.key] && !serialPorts.some((port) => port.device === editForm[field.key])" :value="editForm[field.key]">
                {{ editForm[field.key] }}（当前未检测到）
              </option>
              <option v-for="port in serialPorts" :key="port.device" :value="port.device">
                {{ port.device }}{{ port.description ? ` · ${port.description}` : "" }}
              </option>
            </select>
            <select v-else-if="field.type === 'select'" :id="`profile-${field.key}`" v-model="editForm[field.key]">
              <option v-for="option in field.options" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <input
              v-else
              :id="`profile-${field.key}`"
              v-model="editForm[field.key]"
              :type="field.type === 'number' ? 'number' : 'text'"
              :placeholder="field.placeholder || ''"
            >
            <button
              v-if="field.serialPort"
              class="btn btn-small btn-ghost serial-refresh"
              type="button"
              @click="refreshSerialPorts"
            >刷新串口列表（{{ serialPorts.length }} 个）</button>
            <small v-if="field.help">{{ field.help }}</small>
          </div>
        </template>
      </div>
      <button
        v-if="hasAdvancedFields"
        class="btn btn-small btn-ghost advanced-toggle"
        type="button"
        @click="showAdvanced = !showAdvanced"
      >{{ showAdvanced ? "收起高级参数" : "显示高级参数（工具路径 / 超时）" }}</button>
      <details class="advanced-editor">
        <summary>完整 JSON 参数 <span>可填写后端特定的扩展参数</span></summary>
        <textarea v-model="editJson" class="code-input" rows="5" spellcheck="false" />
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
.channel-form { display: flex; flex-direction: column; gap: 12px; }
.backend-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px 16px; }
.backend-fields .advanced { display: none; }
.backend-fields.show-advanced .advanced { display: block; }
.advanced-toggle { align-self: flex-start; }
.serial-refresh { align-self: flex-start; padding-left: 0; }
.default-badge { display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px; background: var(--accent-soft, rgba(59, 130, 246, 0.14)); color: var(--accent, #3b82f6); font-size: 10.5px; }
.driver-warn { display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px; background: var(--warning-soft); color: var(--warning, #b45309); font-size: 10.5px; }
.row-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.channel-hint { display: block; margin-top: 10px; color: var(--text-3); font-size: 11px; line-height: 1.6; }
</style>
