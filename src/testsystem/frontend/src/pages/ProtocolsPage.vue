<script setup lang="ts">
/**
 * 通讯配置页：通讯项的参数表单/JSON 编辑、保存与“测试连接”验证。
 * 通讯项按协议类型分组：每组的内置项（名字即类型）+ 用户新建的自定义项（如“串口-主板”，同类型可建多个）。
 * 地址支持 ?name=通讯项名字（直接选中）与 ?new=协议类型（直接弹出新建）。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { onBeforeRouteLeave, useRoute, useRouter } from "vue-router";
import { api } from "../lib/api";
import { downloadText, fileTimestamp, parseJsonField } from "../lib/format";
import { protocolSymbols } from "../lib/constants";
import type { CommLogEntry, ProtocolInfo } from "../lib/types";
import NavIcon from "../components/NavIcon.vue";
import NumericInput from "../components/NumericInput.vue";
import SignalPointTable from "../components/SignalPointTable.vue";
import { confirmDialog } from "../stores/confirm";
import { invalidateCommSignals } from "../stores/commSignals";
import { loadCommItems, openCommItemCreator } from "../stores/commItems";
import { toast } from "../stores/toast";

/** 通讯配置页：左侧通讯项导航（按协议类型分组）+ 右侧按分组的动态参数表单（字段元数据来自后端），页底 Carvera 通讯日志。 */
const protocols = ref<ProtocolInfo[]>([]);
const selectedName = ref("simulator");
const formValues = reactive<Record<string, any>>({});
/** 自定义信号点表：与动态字段一起并入 config.signals 保存（通讯配置页下方的「设备信号」区编辑）。 */
const customSignals = ref<any[]>([]);
const protocolJson = ref("");
const testResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });
const saving = ref(false);
/** 本机自动识别到的 MakeraZ1 串口（通讯配置页只用于提示；实际连接时后端会再识别一次） */
const detectedSerial = ref<{
  makera: string | null;
  auto_port: string | null;
  usb_devices: { name: string; device_id: string; service: string }[];
} | null>(null);
const route = useRoute();
const router = useRouter();

const protocol = computed(() => protocols.value.find((item) => item.name === selectedName.value));

/** 左侧导航：按协议类型分组，组内内置项在前、自定义项按创建顺序。 */
const protocolGroups = computed(() => {
  const byProtocol: Record<string, ProtocolInfo[]> = {};
  protocols.value.forEach((item) => (byProtocol[item.protocol] ||= []).push(item));
  return Object.entries(byProtocol).map(([type, items]) => ({
    type,
    label: items[0].protocol_label || type,
    driverAvailable: items.some((item) => item.driver_available),
    items,
  }));
});

const groups = computed(() => {
  const result: Record<string, any[]> = { connection: [], downlink: [], uplink: [] };
  (protocol.value?.fields || []).forEach((field) => (result[field.group || "connection"] ||= []).push(field));
  return result;
});

const groupMeta: Record<string, [string, string]> = {
  connection: ["连接参数", "硬件地址、通讯速率与驱动参数"],
  downlink: ["下发编码", "低代码页面输入十进制数值，这里决定实际写入设备的字节"],
  uplink: ["响应解析", "把设备返回的字节转换为断言可直接使用的数值或文本"],
};

/** 字段初始值：已保存配置 → receive_format 兼容 → 字段默认值。 */
function fieldValue(field: any) {
  const config = protocol.value?.config || {};
  let value = config[field.key] ?? (field.key === "receive_format" ? config.response_format : undefined) ?? field.default;
  if (field.type === "number" && typeof value === "string" && /^0x[0-9a-f]+$/i.test(value)) value = Number.parseInt(value, 16);
  return value;
}

function loadFormValues() {
  Object.keys(formValues).forEach((key) => delete formValues[key]);
  (protocol.value?.fields || []).forEach((field) => {
    const value = fieldValue(field);
    // json 类型字段在表单中以格式化文本编辑，保存时再解析（见 collectConfig）
    formValues[field.key] = field.type === "json" ? JSON.stringify(value || {}, null, 2) : value;
  });
  const storedSignals = protocol.value?.config?.signals;
  customSignals.value = Array.isArray(storedSignals) ? JSON.parse(JSON.stringify(storedSignals)) : [];
  protocolJson.value = JSON.stringify(protocol.value?.config || {}, null, 2);
  testResult.kind = "";
  testResult.text = "";
  savedFingerprint.value = fingerprint();
}

/** 表单当前内容的指纹（JSON 写坏了返回 null）：和已保存的指纹不一致就是“有未保存的修改”。 */
function fingerprint(): string | null {
  try {
    return JSON.stringify(collectConfig());
  } catch {
    return null;
  }
}
const savedFingerprint = ref<string | null>(null);
const dirty = computed(() => fingerprint() !== savedFingerprint.value);
const testing = ref(false);

/** 选中通讯项并把名字写进地址栏（?name=xxx），刷新或分享链接后仍是这一项。 */
function selectProtocol(name: string, syncAddress = true) {
  selectedName.value = name;
  renaming.value = false;
  loadFormValues();
  if (syncAddress && route.query.name !== name) router.replace({ query: { ...route.query, name } });
}

/** 用户点左侧导航切换通讯项：当前项有未保存的修改时先确认（程序内部的切换走 selectProtocol）。 */
async function switchProtocol(name: string) {
  if (name === selectedName.value) return;
  if (dirty.value) {
    const ok = await confirmDialog({
      title: "放弃未保存的修改？",
      message: `通讯项「${protocol.value?.label || ""}」的修改还没有保存，切换到别的通讯项后会丢失。`,
      confirmLabel: "放弃修改",
      danger: true,
    });
    if (!ok) return;
  }
  selectProtocol(name);
}

/** 切到别的页面（侧边栏导航）：同样先确认，避免未保存的连接参数悄悄丢掉。 */
onBeforeRouteLeave(async () => {
  if (!dirty.value) return true;
  return confirmDialog({
    title: "放弃未保存的修改？",
    message: `通讯项「${protocol.value?.label || ""}」的修改还没有保存，离开本页后会丢失。`,
    confirmLabel: "放弃修改",
    danger: true,
  });
});

/** 协议表单字段联动：depends_on 不满足时隐藏字段（支持单值 value 或多值 values）。 */
function fieldVisible(field: any): boolean {
  const dep = field.depends_on;
  if (!dep?.key) return true;
  const current = String(formValues[dep.key]);
  if (Array.isArray(dep.values)) return dep.values.map((item: any) => String(item)).includes(current);
  return current === String(dep.value);
}

async function loadProtocols() {
  try {
    protocols.value = await api<ProtocolInfo[]>("/api/protocols");
    const wanted = String(route.query.name || "");
    if (wanted && protocols.value.some((item) => item.name === wanted)) selectedName.value = wanted;
    else if (!protocols.value.some((item) => item.name === selectedName.value)) {
      selectedName.value = protocols.value[0]?.name || "simulator";
    }
    loadFormValues();
    // 地址带 ?new=协议类型（流程编辑器的“+ 新建通讯项”跳转过来）：直接弹出新建
    const preset = String(route.query.new || "");
    if (preset && route.path === "/protocols") {
      openCreator(preset);
      await router.replace({ path: "/protocols", query: { ...route.query, new: undefined } });
    }
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 页面已打开时地址栏参数再变化（?name= 选中某项、?new= 弹出新建）也要生效：路由复用同一页面实例，不会重新挂载。 */
watch([() => route.query.name, () => route.query.new], ([name, preset]) => {
  const wanted = String(name || "");
  if (wanted && wanted !== selectedName.value && protocols.value.some((item) => item.name === wanted)) {
    selectProtocol(wanted, false);
  }
  if (String(preset || "")) openCreator(String(preset));
});

/** 新建通讯项：创建成功后刷新左侧列表并选中新项，方便马上改连接参数。 */
function openCreator(type?: string) {
  openCommItemCreator({
    protocol: type,
    onCreated: async (item) => {
      protocols.value = await api<ProtocolInfo[]>("/api/protocols");
      selectProtocol(item.name);
    },
  });
}

// 自定义通讯项改显示名：在标题处就地编辑（不用 window.prompt——内嵌浏览器不支持它）
const renaming = ref(false);
const renameDraft = ref("");
const renameInput = ref<HTMLInputElement | null>(null);
const renamingBusy = ref(false);

function startRename() {
  if (!protocol.value || protocol.value.builtin) return;
  renameDraft.value = protocol.value.label;
  renaming.value = true;
  nextTick(() => renameInput.value?.focus());
}

/** 提交显示名：只更新列表里的这一项，不动正在编辑的表单。 */
async function commitRename() {
  const current = protocol.value;
  const label = renameDraft.value.trim();
  if (!current || current.builtin || renamingBusy.value) return;
  if (!label) { toast("显示名不能为空", "error"); return; }
  if (label === current.label) { renaming.value = false; return; }
  renamingBusy.value = true;
  try {
    const updated = await api<ProtocolInfo>(`/api/protocols/${current.name}`, { method: "PATCH", body: { label } });
    protocols.value = protocols.value.map((item) => (item.name === updated.name ? updated : item));
    renaming.value = false;
    loadCommItems();
    toast("显示名已更新", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    renamingBusy.value = false;
  }
}

/** 删除自定义通讯项：被启用中的流程引用时后端会拒绝并说明是哪些流程。 */
async function removeItem() {
  const current = protocol.value;
  if (!current || current.builtin) return;
  const ok = await confirmDialog({
    title: "删除通讯项",
    message: `确定删除通讯项「${current.label}」吗？引用它的流程需要先改用其他通讯项；被启用中的流程引用时无法删除。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/protocols/${current.name}`, { method: "DELETE" });
    toast("通讯项已删除", "success");
    selectProtocol(current.protocol);
    await Promise.all([loadProtocols(), loadCommItems()]);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 收集协议表单 + 高级 JSON 为最终配置对象（表单字段覆盖 JSON 同名键）。 */
function collectConfig(): Record<string, any> {
  const config = parseJsonField(protocolJson.value, "通讯配置");
  if (!config || Array.isArray(config) || typeof config !== "object") throw new Error("通讯配置根节点必须是 JSON 对象");
  (protocol.value?.fields || []).forEach((field) => {
    const value = formValues[field.key];
    if (field.type === "checkbox") config[field.key] = Boolean(value);
    else if (field.type === "number") {
      if (value === "" || value === null || value === undefined || (typeof value === "string" && !value.trim())) {
        delete config[field.key];
        if (field.required && (field.default === undefined || field.default === null || field.default === "")) {
          throw new Error(`${field.label}不能为空`);
        }
      } else {
        const numeric = Number(value);
        if (!Number.isFinite(numeric)) throw new Error(`${field.label}必须是有效数字`);
        config[field.key] = numeric;
      }
    }
    else if (field.type === "json") config[field.key] = parseJsonField(value || "{}", field.key);
    else config[field.key] = value;
  });
  // 自定义信号点表以结构化编辑器为准（完整 JSON 里的 signals 被它覆盖）
  if (customSignals.value.length) config.signals = JSON.parse(JSON.stringify(customSignals.value));
  else delete config.signals;
  return config;
}

async function saveProtocol(showToast = true) {
  const config = collectConfig();
  await api(`/api/protocols/${selectedName.value}`, { method: "PUT", body: { config } });
  // 点表可能变了：流程编排的「读取设备信号」下拉下次重新拉取目录
  invalidateCommSignals(selectedName.value);
  savedFingerprint.value = JSON.stringify(config);
  if (protocol.value) protocol.value.config = config;
  protocolJson.value = JSON.stringify(config, null, 2);
  if (showToast) toast("通讯配置已保存", "success");
  return config;
}

async function onSave() {
  if (saving.value) return;
  saving.value = true;
  try { await saveProtocol(); } catch (error) { toast((error as Error).message, "error"); }
  finally { saving.value = false; }
}

/** 测试连接：用表单里的当前内容直接探测（不落库）；通过后再点“保存配置”才会生效。 */
async function testProtocol() {
  if (testing.value) return;
  let config: Record<string, any>;
  try {
    config = collectConfig();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  testing.value = true;
  testResult.kind = "";
  testResult.text = "正在连接…";
  try {
    const response = await api<{ message: string }>(`/api/protocols/${selectedName.value}/test`, { method: "POST", body: { config } });
    testResult.kind = "success";
    testResult.text = dirty.value ? `${response.message}（配置尚未保存）` : response.message;
  } catch (error) {
    testResult.kind = "error";
    testResult.text = (error as Error).message;
  } finally {
    testing.value = false;
  }
}

// ---------- Carvera 通讯日志（2 秒轮询，折叠时暂停） ----------

const commLog = ref("");
const commCollapsed = ref(false);
let commTimer = 0;
let commSeq = 0;
let commInflight = false;
let commDisposed = false;

async function loadCommLog(force = false) {
  if (commInflight && !force) return;
  const ticket = ++commSeq;
  commInflight = true;
  try {
    const data = await api<{ entries: CommLogEntry[] }>("/api/manual/carvera/comm-log?limit=200");
    if (commDisposed || ticket !== commSeq) return;
    const lines = data.entries.slice().reverse().map((entry) => {
      const head = `[${entry.time}] ${String(entry.direction).padEnd(3)} ${entry.summary}`;
      return entry.detail ? `${head}\n      ${entry.detail}` : head;
    });
    commLog.value = lines.join("\n") || "暂无通讯记录：手动控制页执行指令或此处「测试连接」后，显示收发的帧与事件。";
  } catch {
    // 面板刷新失败静默处理，不打断操作
  } finally {
    if (ticket === commSeq) commInflight = false;
  }
}

async function downloadCommLog() {
  try {
    const data = await api<{ entries: CommLogEntry[] }>("/api/manual/carvera/comm-log?limit=500");
    const text = data.entries.map((entry) =>
      `[${entry.time}] ${entry.direction} ${entry.summary}${entry.detail ? `\n      ${entry.detail}` : ""}`).join("\n");
    downloadText(`carvera-comm-${fileTimestamp()}.log`, text);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function clearCommLog() {
  try {
    await api("/api/manual/carvera/comm-log", { method: "DELETE" });
    commSeq += 1;
    await loadCommLog(true);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 读一次本机串口识别结果：Carvera 的「串口号」旁提示“已识别 MakeraZ1：COMx”。 */
async function loadSerialDetection() {
  try {
    const data = await api<{
      makera?: string | null;
      auto_port?: string | null;
      usb_devices?: { name: string; device_id: string; service: string }[];
    }>("/api/manual/carvera/ports");
    detectedSerial.value = {
      makera: data.makera || null,
      auto_port: data.auto_port || null,
      usb_devices: data.usb_devices || [],
    };
  } catch {
    detectedSerial.value = null;  // 枚举失败（没装 pyserial 等）：不提示，不影响配置
  }
}

onMounted(() => {
  commDisposed = false;
  loadProtocols();
  loadSerialDetection();
  void loadCommLog();
  commTimer = window.setInterval(() => { if (!commCollapsed.value) void loadCommLog(); }, 2000);
});
onUnmounted(() => {
  commDisposed = true;
  commSeq += 1;
  window.clearInterval(commTimer);
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>产品通讯配置</h2>
        <p>统一配置硬件连接，测试流程的测试项按通讯项引用。同一种协议可以建多个通讯项（如两个串口）。硬件驱动为可选依赖。</p>
      </div>
      <button class="btn btn-secondary" type="button" @click="openCreator()"><NavIcon name="plus" />新建通讯项</button>
    </div>

    <div class="protocol-layout">
      <aside class="card protocol-nav">
        <section v-for="group in protocolGroups" :key="group.type" class="protocol-group">
          <header class="protocol-group-head">
            <span class="protocol-symbol">{{ protocolSymbols[group.type] || group.type.slice(0, 4).toUpperCase() }}</span>
            <strong>{{ group.label }}</strong>
            <button class="protocol-add" :title="`新建${group.label}通讯项`" @click="openCreator(group.type)">＋</button>
          </header>
          <button
            v-for="item in group.items"
            :key="item.name"
            class="protocol-tab"
            :class="{ active: item.name === selectedName }"
            :title="item.summary?.connection || item.label"
            @click="switchProtocol(item.name)"
          >
            <span class="protocol-tab-text">
              <strong>{{ item.label }}</strong>
              <small>{{ item.builtin ? "内置通讯项" : item.name }}</small>
            </span>
          </button>
          <small class="protocol-group-driver">{{ group.driverAvailable ? "驱动可用" : "需安装硬件依赖" }}</small>
        </section>
      </aside>

      <article v-if="protocol" class="card protocol-editor">
        <div class="card-header">
          <div>
            <span class="eyebrow">CONNECTION PROFILE</span>
            <h2 v-if="!renaming">{{ protocol.label }}</h2>
            <div v-else class="comm-item-rename">
              <input ref="renameInput" v-model="renameDraft" maxlength="40" aria-label="通讯项显示名" @keyup.enter="commitRename" @keyup.esc="renaming = false">
              <button class="btn btn-primary" :disabled="renamingBusy" @click="commitRename">保存名称</button>
              <button class="btn btn-ghost" @click="renaming = false">取消</button>
            </div>
          </div>
          <div class="toolbar-actions">
            <span v-if="dirty" class="badge badge-warning">有未保存的修改</span>
            <template v-if="!protocol.builtin">
              <button class="btn btn-small btn-ghost" type="button" title="修改显示名" @click="startRename">改名</button>
              <button class="btn btn-small btn-danger-ghost" type="button" title="删除这个自定义通讯项" @click="removeItem">删除</button>
            </template>
            <span class="badge" :class="protocol.driver_available ? 'badge-pass' : 'badge-pending'">{{ protocol.driver_available ? "驱动可用" : "驱动未安装" }}</span>
          </div>
        </div>
        <p class="protocol-description">
          <template v-if="!protocol.builtin">{{ protocol.protocol_label }} · 内部名字 <code>{{ protocol.name }}</code>（流程里按它引用） · </template>{{ protocol.description }}
        </p>

        <form class="protocol-form" @submit.prevent>
          <section v-for="(fields, group) in groups" v-show="fields.length" :key="group" class="config-section">
            <div class="config-section-title">
              <h3>{{ groupMeta[group][0] }}</h3>
              <p>{{ groupMeta[group][1] }}</p>
            </div>
            <div class="config-section-fields">
              <template v-for="field in fields" :key="field.key">
                <div v-if="field.type === 'checkbox'" v-show="fieldVisible(field)" class="checkbox-field">
                  <input :id="`config-${field.key}`" v-model="formValues[field.key]" type="checkbox">
                  <label :for="`config-${field.key}`">{{ field.label }}</label>
                </div>
                <div v-else-if="field.type === 'select'" v-show="fieldVisible(field)" class="field">
                  <label>{{ field.label }}</label>
                  <select v-model="formValues[field.key]">
                    <option v-for="option in field.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                  </select>
                  <small v-if="field.help">{{ field.help }}</small>
                </div>
                <div v-else-if="field.type === 'json'" v-show="fieldVisible(field)" class="field span-2">
                  <label>{{ field.label }}</label>
                  <textarea v-model="formValues[field.key]" class="code-input" rows="5" spellcheck="false" />
                  <small v-if="field.help">{{ field.help }}</small>
                </div>
                <div v-else v-show="fieldVisible(field)" class="field">
                  <label>{{ field.label }}{{ field.required ? " *" : "" }}</label>
                  <NumericInput
                    v-if="field.type === 'number'"
                    :value="formValues[field.key] ?? ''"
                    step="any"
                    :placeholder="field.placeholder || ''"
                    :aria-label="field.label"
                    @input="formValues[field.key] = $event"
                  />
                  <input
                    v-else
                    v-model="formValues[field.key]"
                    :type="field.type === 'password' ? 'password' : 'text'"
                    :placeholder="field.placeholder || ''"
                  >
                  <small v-if="field.help">{{ field.help }}</small>
                  <small
                    v-if="protocol?.protocol === 'carvera' && field.key === 'port' && fieldVisible(field) && detectedSerial"
                    class="serial-detected"
                    :class="{ ok: detectedSerial.makera, warn: !detectedSerial.makera && detectedSerial.usb_devices.length }"
                  >
                    <template v-if="detectedSerial.makera">已识别 MakeraZ1：{{ detectedSerial.makera }}（串口号留空即用它，换 USB 口也不用改）</template>
                    <template v-else-if="detectedSerial.usb_devices.length">
                      检测到 {{ detectedSerial.usb_devices.map((item) => item.name).join("、") }}，但它不是串口（WinUSB/厂商自定义）——
                      系统不能用串口连接：整机请把连接方式改成「USB 直连」，或在设备管理器「端口 (COM 和 LPT)」下确认是否有 COM 口
                    </template>
                    <template v-else>未识别到 MakeraZ1：请确认设备已插好，或填写实际串口号</template>
                  </small>
                </div>
              </template>
            </div>
          </section>
        </form>

        <SignalPointTable
          :name="selectedName"
          :protocol="protocol.protocol"
          :signals="customSignals"
          :config-provider="collectConfig"
          @update:signals="customSignals = $event"
        />

        <details class="advanced-editor">
          <summary>完整 JSON 配置 <span>可填写驱动特定的扩展参数</span></summary>
          <textarea v-model="protocolJson" spellcheck="false" />
        </details>

        <div class="form-actions">
          <span v-if="testResult.text" :class="testResult.kind">{{ testing ? "" : testResult.text }}</span>
          <button class="btn btn-secondary" type="button" :disabled="testing" @click="testProtocol">{{ testing ? "连接中…" : "测试连接" }}</button>
          <button class="btn btn-primary" type="button" :disabled="saving || !dirty" @click="onSave">{{ saving ? "保存中…" : "保存配置" }}</button>
        </div>
      </article>
    </div>

    <article class="card manual-log-card" :class="{ collapsed: commCollapsed }">
      <div class="card-header">
        <div><span class="eyebrow">COMM DEBUG</span><h2>Carvera 通讯日志</h2></div>
        <div class="manual-log-actions">
          <button class="text-button" @click="loadCommLog(true)">刷新</button>
          <button class="text-button" @click="downloadCommLog">下载</button>
          <button class="text-button" @click="clearCommLog">清空</button>
          <button class="text-button" @click="commCollapsed = !commCollapsed">{{ commCollapsed ? "展开" : "收起" }}</button>
        </div>
      </div>
      <pre v-show="!commCollapsed" class="manual-log">{{ commLog }}</pre>
    </article>
  </div>
</template>

<style scoped>
/* 双栏布局：左侧协议类型导航（sticky）+ 右侧配置编辑区 */
.protocol-layout { display: grid; grid-template-columns: 250px minmax(0, 1fr); gap: 16px; align-items: start; margin-bottom: 16px; }
/* 左侧导航：按协议类型分组——组头（符号 + 类型名 + 新建按钮 + 驱动状态），组内为各通讯项 */
.protocol-nav { padding: 10px; display: flex; flex-direction: column; gap: 10px; }
.protocol-group { display: flex; flex-direction: column; gap: 3px; }
.protocol-group-head { display: flex; align-items: center; gap: 8px; padding: 0 4px 2px; }
.protocol-group-head strong { flex: 1; font-size: 12px; color: var(--text-2); }
.protocol-group-driver { padding: 0 4px; color: var(--text-3); font-size: 10.5px; }
.protocol-add {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  border: 1px solid var(--border);
  color: var(--text-2);
  background: var(--surface-2);
  font-size: 13px;
  line-height: 1;
}
.protocol-add:hover { color: var(--text); background: var(--surface-3); border-color: var(--border-strong); }

/* 通讯项页签：显示名 + 内置标记 / 内部名字；激活项高亮 */
.protocol-tab {
  display: flex;
  align-items: center;
  width: 100%;
  padding: 8px 10px 8px 12px;
  border-left: 2px solid transparent;
  border-radius: 8px;
  text-align: left;
  transition: background .12s;
}
.protocol-tab:hover { background: var(--surface-2); }
/* 激活页签：与侧边栏当前项一致的淡金底 + 左侧金条 */
.protocol-tab.active { background: var(--primary-soft); border-left-color: var(--primary); }
.protocol-tab.active strong { color: var(--primary-strong); }
.protocol-symbol {
  display: grid;
  place-items: center;
  width: 40px;
  height: 26px;
  border-radius: 7px;
  background: var(--surface-3);
  color: var(--text-2);
  font: 700 10.5px var(--mono);
  flex: none;
}
.protocol-tab-text strong { display: block; font-size: 13px; }
.protocol-tab-text small { display: block; color: var(--text-3); font: 10.5px var(--mono); }
.protocol-description code { padding: 1px 6px; border: 1px solid var(--border); border-radius: 5px; background: var(--surface-2); font-size: 11.5px; color: var(--text); overflow-wrap: anywhere; }
.page-toolbar .btn { align-self: center; }
.page-toolbar .btn :deep(svg) { width: 15px; height: 15px; }
/* 标题处的就地改名：输入框 + 保存 / 取消 */
.comm-item-rename { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.comm-item-rename input { width: min(260px, 100%); padding: 7px 10px; border: 1px solid var(--border-strong); border-radius: 6px; color: var(--text); background: var(--surface-2); font-size: 14px; outline: none; }
.comm-item-rename input:focus { border-color: var(--primary); }
.comm-item-rename .btn { padding: 6px 12px; font-size: 12px; }

/* 配置编辑区：描述文字 + 双列字段栅格 */
.protocol-description { padding: 12px 18px 0; color: var(--text-2); font-size: 12.5px; }
.protocol-form { padding: 6px 18px 0; }
/* 串口号旁的自动识别结果：识别到用绿色，没识别到用次要色提醒 */
.serial-detected { color: var(--text-3); }
.serial-detected.ok { color: var(--pass); }
/* 检测到 Makera 的 USB 设备但它不是串口：用警示色，避免被当成“没插好” */
.serial-detected.warn { color: var(--warning); }
.config-section { margin-top: 14px; }
.config-section-title h3 { font-size: 13px; }
.config-section-title p { color: var(--text-3); font-size: 11.5px; margin: 2px 0 10px; }
.config-section-fields { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 16px; }
.config-section-fields > * { min-width: 0; }
.protocol-description { overflow-wrap: anywhere; }
.protocol-editor .advanced-editor { margin: 14px 18px 0; }
.protocol-editor .form-actions { padding: 0 18px 18px; }
.protocol-editor .form-actions span { font-size: 12.5px; }
.protocol-editor .form-actions span.success { color: var(--pass); }
.protocol-editor .form-actions span.error { color: var(--fail); }

/* 页底 Carvera 通讯日志：可折叠，等宽字体滚动区 */
.manual-log-card.collapsed { opacity: .85; }
.manual-log-actions { display: flex; flex-wrap: wrap; gap: 8px 14px; }
.manual-log {
  margin: 0;
  padding: 14px 18px;
  max-height: 320px;
  overflow: auto;
  font: 11.5px/1.65 var(--mono);
  color: var(--text-2);
  white-space: pre-wrap;
  word-break: break-all;
}
@media (max-width: 1000px) {
  .protocol-layout { grid-template-columns: 1fr; }
  .protocol-nav { flex-direction: row; flex-wrap: wrap; }
  .protocol-group { flex: 1 1 220px; min-width: 0; }
}
@media (max-width: 760px) {
  .config-section-fields { grid-template-columns: 1fr; }
}
</style>
