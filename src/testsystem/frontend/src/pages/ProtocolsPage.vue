<script setup lang="ts">
/** 通讯配置页：各协议的参数表单/JSON 编辑、保存与“测试连接”验证。 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { downloadText, fileTimestamp, parseJsonField } from "../lib/format";
import { protocolSymbols } from "../lib/constants";
import type { CommLogEntry, ProtocolInfo } from "../lib/types";
import { toast } from "../stores/toast";

/** 通讯配置页：左侧协议导航 + 右侧按分组的动态参数表单（字段元数据来自后端），页底 Carvera 通讯日志。 */
const protocols = ref<ProtocolInfo[]>([]);
const selectedName = ref("simulator");
const formValues = reactive<Record<string, any>>({});
const protocolJson = ref("");
const testResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });
const saving = ref(false);

const protocol = computed(() => protocols.value.find((item) => item.name === selectedName.value));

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
  protocolJson.value = JSON.stringify(protocol.value?.config || {}, null, 2);
  testResult.kind = "";
  testResult.text = "";
}

function selectProtocol(name: string) {
  selectedName.value = name;
  loadFormValues();
}

/** 协议表单字段联动：depends_on 不满足时隐藏字段。 */
function fieldVisible(field: any): boolean {
  if (!field.depends_on?.key) return true;
  return String(formValues[field.depends_on.key]) === String(field.depends_on.value);
}

async function loadProtocols() {
  try {
    protocols.value = await api<ProtocolInfo[]>("/api/protocols");
    if (!protocols.value.some((item) => item.name === selectedName.value)) {
      selectedName.value = protocols.value[0]?.name || "simulator";
    }
    loadFormValues();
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
    else if (field.type === "number") config[field.key] = Number(value);
    else if (field.type === "json") config[field.key] = parseJsonField(value || "{}", field.key);
    else config[field.key] = value;
  });
  return config;
}

async function saveProtocol(showToast = true) {
  const config = collectConfig();
  await api(`/api/protocols/${selectedName.value}`, { method: "PUT", body: { config } });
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

/** 测试连接：先保存配置再调用后端探测。 */
async function testProtocol() {
  testResult.kind = "";
  testResult.text = "正在连接…";
  try {
    const config = await saveProtocol(false);
    const response = await api<{ message: string }>(`/api/protocols/${selectedName.value}/test`, { method: "POST", body: { config } });
    testResult.kind = "success";
    testResult.text = response.message;
    toast(response.message, "success");
  } catch (error) {
    testResult.kind = "error";
    testResult.text = (error as Error).message;
    toast((error as Error).message, "error");
  }
}

// ---------- Carvera 通讯日志（2 秒轮询，折叠时暂停） ----------

const commLog = ref("");
const commCollapsed = ref(false);
let commTimer = 0;

async function loadCommLog() {
  try {
    const data = await api<{ entries: CommLogEntry[] }>("/api/manual/carvera/comm-log?limit=200");
    const lines = data.entries.slice().reverse().map((entry) => {
      const head = `[${entry.time}] ${String(entry.direction).padEnd(3)} ${entry.summary}`;
      return entry.detail ? `${head}\n      ${entry.detail}` : head;
    });
    commLog.value = lines.join("\n") || "暂无通讯记录：手动控制页执行指令或此处「测试连接」后，显示收发的帧与事件。";
  } catch {
    // 面板刷新失败静默处理，不打断操作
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
    loadCommLog();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

onMounted(() => {
  loadProtocols();
  loadCommLog();
  commTimer = window.setInterval(() => { if (!commCollapsed.value) loadCommLog(); }, 2000);
});
onUnmounted(() => window.clearInterval(commTimer));
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>产品通讯配置</h2>
        <p>统一配置硬件连接，测试流程按测试项引用协议。硬件驱动为可选依赖。</p>
      </div>
    </div>

    <div class="protocol-layout">
      <aside class="card protocol-nav">
        <button
          v-for="item in protocols"
          :key="item.name"
          class="protocol-tab"
          :class="{ active: item.name === selectedName }"
          @click="selectProtocol(item.name)"
        >
          <span class="protocol-symbol">{{ protocolSymbols[item.name] }}</span>
          <span>
            <strong>{{ item.label }}</strong>
            <small>{{ item.driver_available ? "驱动可用" : "需安装硬件依赖" }}</small>
          </span>
        </button>
      </aside>

      <article v-if="protocol" class="card protocol-editor">
        <div class="card-header">
          <div><span class="eyebrow">CONNECTION PROFILE</span><h2>{{ protocol.label }}</h2></div>
          <span class="badge" :class="protocol.driver_available ? 'badge-pass' : 'badge-pending'">{{ protocol.driver_available ? "DRIVER READY" : "DRIVER MISSING" }}</span>
        </div>
        <p class="protocol-description">{{ protocol.description }}</p>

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
                  <input
                    v-model="formValues[field.key]"
                    :type="['number', 'password'].includes(field.type) ? field.type : 'text'"
                    :step="field.type === 'number' ? 'any' : undefined"
                    :inputmode="field.type === 'number' ? 'decimal' : undefined"
                    :placeholder="field.placeholder || ''"
                  >
                  <small v-if="field.help">{{ field.help }}</small>
                </div>
              </template>
            </div>
          </section>
        </form>

        <details class="advanced-editor">
          <summary>完整 JSON 配置 <span>可填写驱动特定的扩展参数</span></summary>
          <textarea v-model="protocolJson" spellcheck="false" />
        </details>

        <div class="form-actions">
          <button class="btn btn-primary" :disabled="saving" @click="onSave">保存配置</button>
          <button class="btn btn-secondary" @click="testProtocol">测试连接</button>
          <span :class="testResult.kind">{{ testResult.text }}</span>
        </div>
      </article>
    </div>

    <article class="card manual-log-card" :class="{ collapsed: commCollapsed }">
      <div class="card-header">
        <div><span class="eyebrow">COMM DEBUG</span><h2>Carvera 通讯日志</h2></div>
        <div class="manual-log-actions">
          <button class="text-button" @click="loadCommLog">刷新</button>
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
.protocol-nav { padding: 10px; display: flex; flex-direction: column; gap: 4px; }

/* 协议类型页签：符号方块 + 名称/说明；激活项高亮 */
.protocol-tab {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 9px 10px;
  border-radius: 8px;
  text-align: left;
  transition: background .12s;
}
.protocol-tab:hover { background: var(--surface-2); }
/* 激活页签：金→橙渐变底，与设计令牌联动 */
.protocol-tab.active { background: linear-gradient(90deg, color-mix(in srgb, var(--primary) 15%, transparent), color-mix(in srgb, var(--accent) 7%, transparent)); }
.protocol-symbol {
  display: grid;
  place-items: center;
  width: 40px;
  height: 30px;
  border-radius: 7px;
  background: var(--surface-3);
  color: var(--text-2);
  font: 700 10.5px var(--mono);
  flex: none;
  transition: background .12s, color .12s;
}
.protocol-tab.active .protocol-symbol { background: var(--grad-primary); color: var(--on-primary); }
.protocol-tab strong { display: block; font-size: 13px; }
.protocol-tab small { display: block; color: var(--text-3); font-size: 11px; }

/* 配置编辑区：描述文字 + 双列字段栅格 */
.protocol-description { padding: 12px 18px 0; color: var(--text-2); font-size: 12.5px; }
.protocol-form { padding: 6px 18px 0; }
.config-section { margin-top: 14px; }
.config-section-title h3 { font-size: 13px; }
.config-section-title p { color: var(--text-3); font-size: 11.5px; margin: 2px 0 10px; }
.config-section-fields { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 16px; }
.protocol-editor .advanced-editor { margin: 14px 18px 0; }
.protocol-editor .form-actions { padding: 0 18px 18px; }
.protocol-editor .form-actions span { font-size: 12.5px; }
.protocol-editor .form-actions span.success { color: var(--pass); }
.protocol-editor .form-actions span.error { color: var(--fail); }

/* 页底 Carvera 通讯日志：可折叠，等宽字体滚动区 */
.manual-log-card.collapsed { opacity: .85; }
.manual-log-actions { display: flex; gap: 14px; }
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
@media (max-width: 1000px) { .protocol-layout { grid-template-columns: 1fr; } .protocol-nav { flex-direction: row; flex-wrap: wrap; } }
</style>
