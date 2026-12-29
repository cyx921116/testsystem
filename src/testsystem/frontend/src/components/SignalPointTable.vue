<script setup lang="ts">
/**
 * 通讯配置页的「设备信号（点表）」编辑器：
 * - 上半部分是协议内置信号（只读，可试读）；
 * - 下半部分是自定义信号（增删改）：发送一条指令或执行一个设备操作，再按路径/正则取值。
 *
 * 自定义信号随通讯项配置一起保存（config.signals）；信号目录接口返回内置 + 自定义，
 * 流程编排的「读取设备信号」动作与变量下拉都从这里取。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import type { SignalInfo } from "../lib/types";
import { loadCommSignals } from "../stores/commSignals";
import JsonField from "../flow/JsonField.vue";
import NumericInput from "./NumericInput.vue";

interface CustomSource {
  kind: "request" | "execute";
  command?: string;
  encoding?: "text" | "hex";
  operation?: string;
  params?: Record<string, unknown>;
  path?: string;
  regex?: string;
  group?: number;
}

interface CustomSignal {
  key: string;
  label: string;
  group: string;
  unit: string;
  type: "auto" | "number" | "text";
  description: string;
  source: CustomSource;
}

const props = defineProps<{
  name: string;
  protocol: string;
  signals: CustomSignal[];
  configProvider: () => Record<string, any>;
}>();
const emit = defineEmits<{ "update:signals": [signals: CustomSignal[]] }>();

const builtins = ref<SignalInfo[]>([]);
const loading = ref(false);
const loadError = ref("");
const expanded = ref<number | null>(null);

const rows = computed(() => props.signals || []);
const builtinGroups = computed(() => {
  const grouped = new Map<string, SignalInfo[]>();
  builtins.value.forEach((item) => {
    const list = grouped.get(item.group || "其它") || [];
    list.push(item);
    grouped.set(item.group || "其它", list);
  });
  return [...grouped.entries()];
});

async function loadCatalog() {
  loading.value = true;
  loadError.value = "";
  try {
    const items = await loadCommSignals(props.name, true);
    builtins.value = items.filter((item) => item.builtin);
  } catch (error) {
    builtins.value = [];
    loadError.value = (error as Error).message;
  } finally {
    loading.value = false;
  }
}

onMounted(loadCatalog);
watch(() => props.name, loadCatalog);

// ---------- 自定义信号编辑 ----------

function defaultSignal(): CustomSignal {
  return {
    key: "", label: "", group: "自定义", unit: "", type: "auto", description: "",
    source: { kind: "request", command: "", encoding: "text" },
  };
}

function emitRows(next: CustomSignal[]) {
  emit("update:signals", next);
}

function updateRow(index: number, patch: Partial<CustomSignal>) {
  const next = rows.value.map((row, i) => (i === index ? { ...row, ...patch } : row));
  emitRows(next);
}

function updateSource(index: number, patch: Partial<CustomSource>) {
  const row = rows.value[index];
  updateRow(index, { source: { ...row.source, ...patch } });
}

function addSignal() {
  const next = [...rows.value, defaultSignal()];
  emitRows(next);
  expanded.value = next.length - 1;
}

function removeSignal(index: number) {
  emitRows(rows.value.filter((_, i) => i !== index));
  if (expanded.value !== null && expanded.value >= index) {
    expanded.value = expanded.value > 0 ? expanded.value - 1 : null;
  }
}

function toggle(index: number) {
  expanded.value = expanded.value === index ? null : index;
}

function sourceKind(index: number): "request" | "execute" {
  return rows.value[index].source?.kind === "execute" ? "execute" : "request";
}

function extractionMode(index: number): "" | "path" | "regex" {
  const source = rows.value[index].source || {};
  // 编辑中的空字符串也是“已选这种取值方式”，不能用真假判断（否则刚切过去就被折叠回“整个响应”）
  if (source.path !== undefined && source.path !== null) return "path";
  if (source.regex !== undefined && source.regex !== null) return "regex";
  return "";
}

/** 切换取值方式：清掉另一种取值字段，避免“路径和正则同时存在”保存失败。 */
function setExtraction(index: number, mode: "" | "path" | "regex") {
  const patch: Partial<CustomSource> = { path: undefined, regex: undefined, group: undefined };
  if (mode === "path") patch.path = "";
  if (mode === "regex") {
    patch.regex = "";
    patch.group = 1;
  }
  updateSource(index, patch);
}

/** 切换请求/操作：保留展示字段，清掉另一类来源参数。 */
function setKind(index: number, kind: "request" | "execute") {
  updateRow(index, {
    source: kind === "request"
      ? { kind, command: "", encoding: "text" }
      : { kind, operation: "", params: {} },
  });
}

// ---------- 试读 ----------

const testResults = reactive<Record<string, { kind: "pending" | "ok" | "error"; text: string }>>({});

function formatValue(value: unknown): string {
  if (value === null || typeof value === "object") return JSON.stringify(value);
  return String(value);
}

async function testSignal(key: string, custom?: CustomSignal) {
  if (!key.trim()) {
    testResults[key] = { kind: "error", text: "先填写信号键名" };
    return;
  }
  testResults[key] = { kind: "pending", text: "正在连接设备试读…" };
  let config: Record<string, any>;
  try {
    config = { ...props.configProvider() };
  } catch (error) {
    testResults[key] = { kind: "error", text: (error as Error).message };
    return;
  }
  // 只提交当前这一条自定义信号，避免旁边还没填完的行把整张点表校验拦下
  if (custom) config.signals = [custom];
  else delete config.signals;
  try {
    const data = await api<{ values: Record<string, unknown> }>(`/api/protocols/${encodeURIComponent(props.name)}/signals/test`, {
      method: "POST",
      body: { config, keys: [key] },
    });
    const value = data.values?.[key];
    testResults[key] = { kind: "ok", text: `读到 ${formatValue(value)}` };
  } catch (error) {
    testResults[key] = { kind: "error", text: (error as Error).message };
  }
}
</script>

<template>
  <section class="config-section signal-point-section">
    <div class="config-section-title">
      <h3>设备信号（点表）</h3>
      <p>
        把设备对外可读的数据定义成信号：流程里用「读取设备信号」动作勾选，值写入 <code>${signals.键名}</code>。
        内置信号随协议提供；自定义信号可以发送一条指令或执行一个设备操作，再按路径或正则取值。
      </p>
    </div>

    <!-- 内置信号 -->
    <div class="signal-builtin">
      <div class="signal-block-head">
        <strong>内置信号</strong>
        <small v-if="loading">加载中…</small>
        <small v-else>共 {{ builtins.length }} 个{{ protocol === "carvera" ? "（Carvera 状态/诊断）" : "" }}</small>
        <button v-if="loadError" type="button" class="text-button" @click="loadCatalog">重试</button>
      </div>
      <p v-if="loadError" class="signal-block-error">内置信号加载失败：{{ loadError }}</p>
      <p v-else-if="!loading && !builtins.length" class="signal-block-empty">该协议没有内置信号，全部通过下面的自定义点表定义。</p>
      <details v-else class="signal-builtin-details">
        <summary>展开内置信号清单（只读）</summary>
        <div v-for="[group, list] in builtinGroups" :key="group" class="signal-builtin-group">
          <h4>{{ group }} <small>{{ list.length }}</small></h4>
          <div class="signal-builtin-items">
            <div v-for="item in list" :key="item.key" class="signal-builtin-item">
              <span class="signal-builtin-label">{{ item.label }}</span>
              <code>{{ item.key }}</code>
              <small v-if="item.unit">{{ item.unit }}</small>
              <button type="button" class="signal-test-button" :disabled="testResults[item.key]?.kind === 'pending'" @click="testSignal(item.key)">
                试读
              </button>
              <span v-if="testResults[item.key]" class="signal-test-result" :class="testResults[item.key].kind">{{ testResults[item.key].text }}</span>
            </div>
          </div>
        </div>
      </details>
    </div>

    <!-- 自定义点表 -->
    <div class="signal-custom">
      <div class="signal-block-head">
        <strong>自定义信号</strong>
        <small>已定义 {{ rows.length }} 个</small>
        <button type="button" class="btn btn-small btn-secondary" @click="addSignal">＋ 添加信号</button>
      </div>
      <p v-if="!rows.length" class="signal-block-empty">
        还没有自定义信号。点「添加信号」按设备的实际应答格式定义；保存配置后流程里就能勾选。
      </p>

      <div v-for="(row, index) in rows" :key="index" class="signal-row" :class="{ expanded: expanded === index }">
        <div class="signal-row-head" @click="toggle(index)">
          <span class="signal-row-caret">{{ expanded === index ? "▾" : "▸" }}</span>
          <strong>{{ row.label || row.key || "未命名信号" }}</strong>
          <code>{{ row.key || "未填键名" }}</code>
          <small>{{ row.group || "自定义" }} · {{ row.type || "auto" }}</small>
          <span class="signal-row-actions" @click.stop>
            <button type="button" class="signal-test-button" :disabled="testResults[row.key]?.kind === 'pending'" @click="testSignal(row.key, row)">试读</button>
            <button type="button" class="signal-row-delete" title="删除这个信号" @click="removeSignal(index)">×</button>
          </span>
        </div>
        <div v-if="testResults[row.key]" class="signal-test-result inline" :class="testResults[row.key].kind">{{ testResults[row.key].text }}</div>

        <div v-if="expanded === index" class="signal-row-form">
          <div class="signal-form-grid">
            <label class="signal-field">
              <span>键名 *</span>
              <input :value="row.key" placeholder="battery_voltage" spellcheck="false" @input="updateRow(index, { key: ($event.target as HTMLInputElement).value.trim() })">
              <small>流程里写作 <code>${signals.{{ row.key || "键名" }}}</code>；字母/下划线开头，不能与内置重名。</small>
            </label>
            <label class="signal-field">
              <span>显示名 *</span>
              <input :value="row.label" placeholder="电池电压" @input="updateRow(index, { label: ($event.target as HTMLInputElement).value })">
            </label>
            <label class="signal-field">
              <span>分组</span>
              <input :value="row.group" placeholder="自定义" @input="updateRow(index, { group: ($event.target as HTMLInputElement).value })">
            </label>
            <label class="signal-field">
              <span>单位</span>
              <input :value="row.unit" placeholder="V" @input="updateRow(index, { unit: ($event.target as HTMLInputElement).value })">
            </label>
            <label class="signal-field">
              <span>值类型</span>
              <select :value="row.type" @change="updateRow(index, { type: ($event.target as HTMLSelectElement).value as CustomSignal['type'] })">
                <option value="auto">自动（是数字就转数值）</option>
                <option value="number">数值（不是数字判失败）</option>
                <option value="text">文本（保持原样）</option>
              </select>
            </label>
            <label class="signal-field span-2">
              <span>说明（可选）</span>
              <input :value="row.description" placeholder="给流程作者看的备注" @input="updateRow(index, { description: ($event.target as HTMLInputElement).value })">
            </label>
          </div>

          <div class="signal-form-grid">
            <label class="signal-field">
              <span>取值方式</span>
              <select :value="sourceKind(index)" @change="setKind(index, ($event.target as HTMLSelectElement).value as 'request' | 'execute')">
                <option value="request">发送请求（由通讯项下发指令）</option>
                <option value="execute">设备操作（execute，如 Modbus 读寄存器）</option>
              </select>
            </label>
            <template v-if="sourceKind(index) === 'request'">
              <label class="signal-field">
                <span>请求指令 *</span>
                <input :value="row.source.command || ''" placeholder="AT+V?" spellcheck="false" @input="updateSource(index, { command: ($event.target as HTMLInputElement).value })">
              </label>
              <label class="signal-field">
                <span>发送格式</span>
                <select :value="row.source.encoding || 'text'" @change="updateSource(index, { encoding: ($event.target as HTMLSelectElement).value as 'text' | 'hex' })">
                  <option value="text">文本</option>
                  <option value="hex">HEX（二进制协议）</option>
                </select>
              </label>
            </template>
            <template v-else>
              <label class="signal-field">
                <span>设备操作名 *</span>
                <input :value="row.source.operation || ''" placeholder="read_holding_registers" spellcheck="false" @input="updateSource(index, { operation: ($event.target as HTMLInputElement).value })">
              </label>
              <label class="signal-field span-2">
                <span>操作参数（JSON 对象）</span>
                <JsonField :value="row.source.params || {}" @change="(value) => updateSource(index, { params: value as Record<string, unknown> })" />
              </label>
            </template>
          </div>

          <div class="signal-form-grid">
            <label class="signal-field">
              <span>从响应里取值</span>
              <select :value="extractionMode(index)" @change="setExtraction(index, ($event.target as HTMLSelectElement).value as '' | 'path' | 'regex')">
                <option value="">整个响应</option>
                <option value="path">按路径（JSON / 列表下标）</option>
                <option value="regex">按正则（文本）</option>
              </select>
            </label>
            <template v-if="extractionMode(index) === 'path'">
              <label class="signal-field">
                <span>取值路径</span>
                <input :value="row.source.path || ''" placeholder="mpos.0 或 spindle.current" spellcheck="false" @input="updateSource(index, { path: ($event.target as HTMLInputElement).value })">
              </label>
            </template>
            <template v-else-if="extractionMode(index) === 'regex'">
              <label class="signal-field">
                <span>正则表达式</span>
                <input :value="row.source.regex || ''" placeholder="V([\d.]+)" spellcheck="false" @input="updateSource(index, { regex: ($event.target as HTMLInputElement).value })">
              </label>
              <label class="signal-field">
                <span>捕获组</span>
                <NumericInput
                  integer min="0"
                  :value="row.source.group ?? ''"
                  @input="(value: number | '') => updateSource(index, { group: value === '' ? undefined : value })"
                />
                <small>0 = 整个匹配；留空按第 1 个捕获组。</small>
              </label>
            </template>
          </div>

          <div class="signal-row-footer">
            <small>试读会按当前表单内容（未保存也生效）临时连接设备；返回的值只用于核对该条信号。</small>
            <button type="button" class="btn btn-small btn-secondary" :disabled="testResults[row.key]?.kind === 'pending'" @click="testSignal(row.key, row)">试读这个信号</button>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.signal-point-section { margin-top: 6px; }
.signal-point-section code { color: var(--text-2); font-size: 11px; }
.signal-builtin, .signal-custom { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); }
.signal-block-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.signal-block-head strong { color: var(--text-2); font-size: 12px; }
.signal-block-head small { flex: 1; color: var(--text-3); font-size: 10.5px; }
.signal-block-head .btn { margin-left: auto; }
.signal-block-empty { margin: 4px 0; color: var(--text-3); font-size: 11px; line-height: 1.7; }
.signal-block-error { margin: 4px 0; color: var(--fail); font-size: 11px; }
.signal-builtin-details summary { cursor: pointer; color: var(--text-3); font-size: 11px; }
.signal-builtin-group { margin-top: 8px; }
.signal-builtin-group h4 { margin: 0 0 3px; color: var(--text-3); font-size: 10.5px; }
.signal-builtin-group h4 small { font-weight: 400; }
.signal-builtin-items { display: grid; grid-template-columns: 1fr 1fr; gap: 1px 10px; }
.signal-builtin-item { display: flex; align-items: center; gap: 6px; padding: 2px 3px; border-radius: 4px; font-size: 11px; }
.signal-builtin-item:hover { background: var(--surface-3); }
.signal-builtin-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-2); }
.signal-builtin-item code { color: var(--text-3); font-size: 9.5px; }
.signal-builtin-item small { color: var(--text-3); font-size: 9.5px; }
.signal-test-button { flex: none; padding: 2px 6px; border: 1px solid var(--border-strong); border-radius: 4px; background: transparent; color: var(--text-3); font-size: 9.5px; cursor: pointer; }
.signal-test-button:hover { color: var(--primary-strong); border-color: var(--primary); }
.signal-test-button:disabled { opacity: .5; cursor: wait; }
.signal-test-result { margin-left: 6px; font-size: 10px; word-break: break-all; }
.signal-test-result.ok { color: var(--pass); }
.signal-test-result.error { color: var(--fail); }
.signal-test-result.pending { color: var(--running); }
.signal-test-result.inline { margin: 0 0 4px 22px; }
.signal-row { margin-top: 6px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); }
.signal-row.expanded { border-color: var(--border-strong); }
.signal-row-head { display: flex; align-items: center; gap: 8px; padding: 6px 8px; cursor: pointer; font-size: 11.5px; }
.signal-row-caret { color: var(--text-3); font-size: 10px; }
.signal-row-head strong { flex: none; max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.signal-row-head code { color: var(--text-3); font-size: 10px; }
.signal-row-head > small { flex: 1; color: var(--text-3); font-size: 10px; }
.signal-row-actions { display: flex; align-items: center; gap: 3px; }
.signal-row-delete { width: 20px; height: 20px; padding: 0; border: none; border-radius: 4px; background: transparent; color: var(--text-3); font-size: 13px; cursor: pointer; }
.signal-row-delete:hover { color: var(--fail); background: var(--fail-soft); }
.signal-row-form { padding: 4px 10px 10px; border-top: 1px dashed var(--border); }
.signal-form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 12px; margin-top: 8px; }
.signal-form-grid .span-2 { grid-column: span 2; }
@media (max-width: 600px) {
  .signal-builtin-items, .signal-form-grid { grid-template-columns: 1fr; }
  .signal-form-grid .span-2 { grid-column: auto; }
  .signal-block-head, .signal-row-head { flex-wrap: wrap; }
}
.signal-field { display: block; }
.signal-field > span { display: block; margin-bottom: 3px; color: var(--text-2); font-size: 10.5px; font-weight: 600; }
.signal-field input, .signal-field select, .signal-field textarea { width: 100%; padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 5px; background: var(--input-bg); color: var(--text); font-size: 11.5px; outline: none; }
.signal-field input:focus, .signal-field select:focus { border-color: var(--primary); }
.signal-field small { display: block; margin-top: 3px; color: var(--text-3); font-size: 9.5px; line-height: 1.5; }
.signal-row-footer { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; }
.signal-row-footer small { color: var(--text-3); font-size: 10px; line-height: 1.5; }
</style>
