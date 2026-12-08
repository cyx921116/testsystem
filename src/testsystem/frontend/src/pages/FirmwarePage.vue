<script setup lang="ts">
/** 固件管理页：固件登记与列表、烧录通道（多工位并行烧录的串口/探针配置）与烧录记录查询。 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { formatTime, parseJsonField } from "../lib/format";
import type { FirmwareItem, FlasherInfo, FlasherProfile, FlasherProfiles, SerialPortInfo } from "../lib/types";
import { data, loadFlasherProfiles, loadFirmware } from "../stores/data";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";

const flashers = ref<FlasherInfo[]>([]);
const serialPorts = ref<SerialPortInfo[]>([]);
const verifying = ref("");
const registerForm = reactive({ source: "", version: "", model: "", description: "" });
const firmwareFile = ref<File | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);

// ---------- 烧录通道 ----------

/** 烧录后端 → 中文名（与后端 flasher_catalog 的描述对应）。 */
const backendLabels: Record<string, string> = {
  simulator: "内置仿真器", esptool: "ESP32（esptool）", pyocd: "SWD（pyOCD）",
  forge_writer: "峰岹 ForgeWriter", flashmagic: "Flash Magic（LPC 系列）",
  jlink: "SEGGER J-Link", external_tool: "外部命令行工具",
};

/** 各后端的连接参数表单：串口类后端的 port 用 datalist 从本机串口里选。 */
interface BackendField {
  key: string;
  label: string;
  type: "text" | "number" | "checkbox" | "select";
  default?: any;
  options?: { value: string; label: string }[];
  placeholder?: string;
  help?: string;
  required?: boolean;
  serialPort?: boolean;
  /** 收进「高级参数」：默认收起，少占版面 */
  advanced?: boolean;
}

const BACKEND_FIELDS: Record<string, BackendField[]> = {
  simulator: [
    { key: "step_delay_ms", label: "每阶段仿真延迟 ms", type: "number", default: 50 },
    { key: "fail_at_stage", label: "注入失败的阶段（测试用）", type: "text", placeholder: "如：写入固件" },
  ],
  flashmagic: [
    { key: "serialport", label: "串口号", type: "text", default: "COM3", required: true, serialPort: true },
    { key: "baudrate", label: "波特率", type: "number", default: 57600,
      help: "LPC1768 实测只在 57600 下 autobaud 可靠（115200/9600/38400 均失败）" },
    { key: "device", label: "器件名", type: "text", default: "LPC1768",
      help: "Flash Magic 器件名，如 LPC1768 / LPC1769（--device 参数）" },
    { key: "tool_path", label: "fm.exe 路径（可选）", type: "text", advanced: true,
      placeholder: "留空 = 用程序自带的 vendor/flash_magic 工具" },
    { key: "verify_device", label: "烧录后读回向量表校验（设备级）", type: "checkbox", default: true, advanced: true,
      help: "文件校验后再读回 0x0 的向量表：引导程序缺失/空片/复位向量异常会判失败，避免「显示成功但板子不启动」" },
    { key: "full_erase", label: "整片擦除（--erasedevice）", type: "checkbox", default: false, advanced: true,
      help: "默认只擦固件覆盖的扇区：烧应用保留引导程序、烧引导程序保留应用，两者可以分别选、分别烧。勾选后整片擦除（两半都清空，之后要按顺序分别烧）" },
    { key: "timeout_ms", label: "超时 ms（整片擦除+烧录+校验）", type: "number", default: 300000, advanced: true },
  ],
  esptool: [
    { key: "port", label: "串口号", type: "text", default: "COM3", required: true, serialPort: true },
    { key: "baudrate", label: "波特率", type: "number", default: 921600 },
    { key: "base_address", label: "烧录基地址", type: "text", default: "0x0", help: "merge-bin 整包烧 0x0；只烧应用镜像填 0x10000" },
    { key: "connect_mode", label: "进下载模式", type: "select", default: "default_reset", options: [
      { value: "default_reset", label: "default_reset · DTR/RTS 自动复位" }, { value: "no_reset", label: "no_reset · 手动进 boot" },
    ] },
    { key: "no_stub", label: "不走 stub（慢速兼容模式）", type: "checkbox", default: false },
    { key: "erase_guard", label: "Flash 加密/安全启动时拒绝擦除", type: "checkbox", default: true },
  ],
  pyocd: [
    { key: "target", label: "目标器件", type: "text", default: "", required: true, placeholder: "如 stm32f103rc / lpc1768" },
    { key: "probe_serial", label: "探针序列号（多探针时填）", type: "text" },
    { key: "frequency", label: "SWD 频率 Hz", type: "number", default: 4000000 },
    { key: "base_address", label: "基地址（.bin）", type: "text", placeholder: "留空 = Flash 起始" },
    { key: "pack", label: "CMSIS Pack 路径（可选）", type: "text", placeholder: "内置支持 STM32F1/LPC1768 等，无需 Pack" },
    { key: "chip_erase", label: "擦除方式", type: "select", default: "auto", options: [
      { value: "auto", label: "auto · 自动选最快" }, { value: "sector", label: "sector · 按扇区" }, { value: "chip", label: "chip · 整片" },
    ] },
  ],
  forge_writer: [
    { key: "chip_index", label: "芯片型号索引（-F）", type: "number", default: 7,
      help: "对照工具界面 Chip Type 下拉顺序（文档：F0=FU68XX、F1=FU6812、F2=FU6813…）；本台架 FU6861L 实测 7" },
    { key: "timeout_ms", label: "单次调用超时 ms", type: "number", default: 120000, advanced: true },
    { key: "usb_vid", label: "烧录器 USB VID", type: "text", default: "1B3F", advanced: true,
      help: "USB Debug Adapter 的 VID（默认 1B3F）；烧录期间每秒检查，设备被拔掉/掉线立即判失败" },
    { key: "tool_stall_s", label: "工具无活动超时（秒，0=关）", type: "number", default: 60, advanced: true,
      help: "工具连续这么久没有任何日志/弹窗活动就判定通讯中断并结束烧录" },
  ],
  jlink: [
    { key: "chip_name", label: "器件名", type: "text", default: "Cortex-M4", required: true },
    { key: "interface", label: "接口", type: "select", default: "SWD", options: [{ value: "SWD", label: "SWD" }, { value: "JTAG", label: "JTAG" }] },
    { key: "speed_khz", label: "速度 kHz", type: "number", default: 4000 },
    { key: "base_address", label: "基地址", type: "text", default: "0x0" },
  ],
  external_tool: [
    { key: "command", label: "命令模板", type: "text", required: true, placeholder: "如 STM32_Programmer_CLI -c port=COM7 -w ${firmware} -v -rst", help: "支持 ${firmware} ${sn} ${target} 变量" },
    { key: "timeout_ms", label: "超时 ms", type: "number", default: 120000 },
    { key: "success_text", label: "成功关键字（可选）", type: "text", help: "返回码 0 且输出包含该文本才算成功" },
  ],
};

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

/** 新增通道时默认沿用上次选的后端类型（下拉不要每次都跳回第一个）。 */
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

/** 高级参数默认收起：通道表单只占一屏，避免一堆工具路径/超时把页面拉得很长。 */
const showAdvanced = ref(false);
const hasAdvancedFields = computed(() =>
  (BACKEND_FIELDS[editBackend.value] ?? []).some((field) => field.advanced),
);

/** 通道列表的参数摘要：串口/波特率/目标/引导程序，比“N 项参数”直观。 */
function profileSummary(profile: FlasherProfile): string {
  const config = profile.config || {};
  const parts: string[] = [];
  const port = config.serialport || config.port;
  if (port) parts.push(String(port));
  if (config.baudrate) parts.push(String(config.baudrate));
  if (config.target) parts.push(String(config.target));
  return parts.join(" · ") || `${Object.keys(config).length} 项参数`;
}

const profiles = computed<FlasherProfile[]>(() => data.flashProfiles?.profiles ?? []);
const defaultProfile = computed(() => data.flashProfiles?.default ?? "");
const editing = ref(false);
const editName = ref("");
const editBackend = ref("simulator");
const editForm = reactive<Record<string, any>>({});
const editJson = ref("{}");
const editOriginalName = ref(""); // 编辑已有通道时记录原名（改名用）
const savingProfiles = ref(false);
const testingChannel = ref(false);
const channelResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });

const driverAvailable = computed(() => {
  const map: Record<string, boolean> = {};
  flashers.value.forEach((item) => (map[item.name] = item.driver_available));
  return map;
});

async function loadAll() {
  await loadFirmware();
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

/** 重新枚举本机串口（插拔 USB 转串口后点一下）。 */
async function refreshSerialPorts() {
  try {
    serialPorts.value = await api<SerialPortInfo[]>("/api/serial-ports");
    toast(`已刷新串口：${serialPorts.value.length} 个`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 表单字段初始值：已存配置 → 字段默认值。 */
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

/** 收集编辑表单为通道配置：表单字段覆盖 JSON 里的同名键。 */
function collectChannelConfig(): Record<string, unknown> {
  const config = parseJsonField(editJson.value || "{}", "通道参数");
  if (!config || Array.isArray(config) || typeof config !== "object") throw new Error("通道参数必须是 JSON 对象");
  (BACKEND_FIELDS[editBackend.value] ?? []).forEach((field) => {
    const value = editForm[field.key];
    if (field.type === "checkbox") config[field.key] = Boolean(value);
    else if (field.type === "number") {
      if (value === "" || value == null) return; // 留空 = 用后端默认值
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

/** 用当前表单参数探测后端可用性（不保存）。 */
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

// ---------- 固件登记 ----------

function onFileChange(event: Event) {
  firmwareFile.value = (event.target as HTMLInputElement).files?.[0] || null;
}

/** 登记固件：优先上传选择的文件，否则按工作站本地路径入仓。 */
async function register() {
  try {
    const meta = {
      version: registerForm.version.trim(),
      product_model: registerForm.model.trim(),
      description: registerForm.description.trim(),
    };
    let entry: any;
    if (firmwareFile.value) {
      const query = new URLSearchParams({ name: firmwareFile.value.name, ...meta });
      entry = await api(`/api/firmware/upload?${query}`, { method: "POST", body: firmwareFile.value });
    } else {
      const source = registerForm.source.trim();
      if (!source) throw new Error("请填写固件文件路径，或打开文件夹选择固件文件");
      entry = await api("/api/firmware", { method: "POST", body: { source, ...meta } });
    }
    Object.assign(registerForm, { source: "", version: "", model: "", description: "" });
    firmwareFile.value = null;
    if (fileInput.value) fileInput.value.value = "";
    const role = firmwareRole(entry as FirmwareItem);
    toast(`固件 ${entry.name} v${entry.version} 已登记${role ? `，识别为${role}（${firmwareRange(entry as FirmwareItem)}）` : ""}`, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 校验固件 SHA-256 与登记一致。 */
async function verify(name: string) {
  verifying.value = name;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(name)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    verifying.value = "";
  }
}

/** 删除固件（清单条目 + 仓里文件）；被启用中的流程引用时后端会拒绝并说明是谁在引用。 */
async function removeFirmware(name: string) {
  const ok = await confirmDialog({
    title: "删除固件？",
    message: `固件 ${name} 将从固件仓删除（清单条目与文件），已产生的烧录记录与报告不受影响。删除后引用它的流程在烧录时会失败。`,
    confirmLabel: "删除固件",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(name)}`, { method: "DELETE" });
    toast(result.message, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

onMounted(() => {
  loadAll();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>固件烧录管理</h2>
        <p>① 登记固件（自动识别引导程序 / 应用与地址范围）→ ② 烧录通道配一次串口 → ③ 烧录台选哪个固件就烧哪个，默认按扇区擦、互不清除。</p>
      </div>
    </div>

    <div class="firmware-page">
      <!-- 左列：固件仓清单 -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">FIRMWARE REPOSITORY</span><h2>固件仓清单</h2></div>
          <span class="count-badge">{{ data.firmware.length }}</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>固件</th><th>版本 / 型号</th><th>类型 / 地址</th><th>大小</th><th>SHA-256</th><th>登记时间</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="item in data.firmware" :key="item.name">
                <td>
                  <span class="sn-primary">{{ item.name }}</span>
                  <span class="sn-secondary">{{ item.description || "" }}</span>
                </td>
                <td>
                  <span class="sn-primary">v{{ item.version }}</span>
                  <span class="sn-secondary">{{ item.product_model || "通用" }}</span>
                </td>
                <td>
                  <span v-if="firmwareRole(item)" class="sn-primary">{{ firmwareRole(item) }}</span>
                  <span class="sn-secondary mono">{{ firmwareRange(item) }}</span>
                </td>
                <td>{{ (Number(item.size || 0) / 1024).toFixed(1) }} KB</td>
                <td><span class="sn-secondary mono" :title="item.sha256">{{ String(item.sha256 || "").slice(0, 16) }}…</span></td>
                <td>{{ formatTime(item.registered_at) }}</td>
                <td>
                  <button class="btn btn-small btn-secondary" :disabled="verifying === item.name" @click="verify(item.name)">校验</button>
                  <button class="btn btn-small btn-ghost" @click="removeFirmware(item.name)">删除</button>
                </td>
              </tr>
              <tr v-if="!data.firmware.length"><td colspan="7" class="empty-row">固件仓为空，请先登记固件</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card-body">
          <small class="channel-hint">LPC1768：引导程序从 0x0 起（≤16KB），应用从 0x4000 起，登记 HEX 时自动识别。烧录台选引导程序就只烧引导程序、选应用就只烧应用；默认按扇区擦除，两者互不清除。</small>
        </div>
      </article>

      <!-- 右列：登记固件 + 烧录通道 -->
      <div class="lower-grid">
        <article class="card config-card">
          <div class="card-header"><div><span class="eyebrow">REGISTER</span><h2>登记固件</h2></div></div>
          <form class="config-grid single card-body" @submit.prevent="register">
            <div class="field">
              <label for="firmware-source">固件文件路径（工作站本地）</label>
              <input id="firmware-source" v-model="registerForm.source" placeholder="D:\firmware\app_v1.2.0.bin">
            </div>
            <div class="field">
              <label>或从本机选择文件</label>
              <input id="firmware-file" ref="fileInput" type="file" hidden @change="onFileChange">
              <button type="button" class="btn btn-secondary" @click="fileInput?.click()">打开文件夹选择固件…</button>
              <small>{{ firmwareFile ? `已选择：${firmwareFile.name}（${(firmwareFile.size / 1024).toFixed(1)} KB），登记时上传入仓` : "未选择文件；选择后将以上传方式入仓，优先于路径" }}</small>
            </div>
            <div class="field"><label for="firmware-version">固件版本</label><input id="firmware-version" v-model="registerForm.version" placeholder="1.2.0" required></div>
            <div class="field"><label for="firmware-model">适用产品型号（可选）</label><input id="firmware-model" v-model="registerForm.model" placeholder="DEMO-100"></div>
            <div class="field"><label for="firmware-description">说明（可选）</label><input id="firmware-description" v-model="registerForm.description" placeholder="量产固件"></div>
            <button class="btn btn-primary btn-block" type="submit">登记入仓</button>
          </form>
        </article>

        <!-- 烧录通道：多工位并行烧录的通道配置（名字 + 后端 + 串口/探针参数） -->
        <article class="card config-card">
          <div class="card-header">
            <div><span class="eyebrow">FLASHER PROFILES</span><h2>烧录通道</h2></div>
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
                <tr v-if="!profiles.length"><td colspan="4" class="empty-row">还没有烧录通道，点右上角「新增通道」创建</td></tr>
              </tbody>
            </table>
            <small class="channel-hint">流程“固件烧录”动作与烧录台按通道名执行；同一通道同一时刻只跑一个任务，不同通道（不同串口/探针）并行。</small>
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
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 整页：固件清单全宽在上，登记与通道并排在下——不再把右侧表单挤成一条长列 */
.firmware-page { display: grid; gap: 16px; }
.lower-grid { display: grid; grid-template-columns: minmax(0, 0.95fr) minmax(0, 1.25fr); gap: 16px; align-items: start; }
/* 通道表单：字段两列自适应；工具路径/超时这类不常改的收进“高级参数” */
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
@media (max-width: 1100px) { .lower-grid { grid-template-columns: 1fr; } }
</style>
